"""Send one job: find a seat, copy the files, stream the output, bring results back."""
import io
import json
import os
from pathlib import Path
import re
import secrets
import selectors
import shlex
import signal
import subprocess as sp
import sys
import threading

from .config import HOME, SSH, env_name, servers
from .rules import choose

CODE = '\n'.join((HOME / 'offload' / name).read_text() for name in ('rules.py', 'remote.py'))


class Unavailable(Exception):
    """No server took the job; nothing was run."""


class Lost(Exception):
    """The connection ended before the result; whether the command finished is unknown."""


def note(*text):
    print('[offload]', *text, file=sys.stderr, flush=True)


def tools(server, env):
    return f"env/{env}/.pixi/envs/default/bin"


def command(server, env):
    """Shell line that starts remote.py under the pinned Python. Without that Python the server is not prepared."""
    refuse = "offload " + json.dumps({'state': 'reject', 'why': 'its tools are not prepared'})
    python = f"{tools(server, env)}/python3 -Iu -c \"$code\""
    # Tailscale SSH SIGKILLs the session's process group as soon as the connection drops. In a session of its own the
    # supervisor outlives that, reads EOF on its lease and still stops the job and removes its folder.
    # If the supervisor itself is killed, what it ran would keep this channel open: finish that job at once.
    return (f"cd {shlex.quote(server['dir'])} 2>/dev/null && [ -f env/{env}/ready.json ] || {{ echo {shlex.quote(refuse)}; exit 0; }}; "
            f"code={shlex.quote(CODE)}; setsid --wait nice -n 15 ionice -c 3 {python} || {{ {python} sweep; exit 1; }}")


class Channel:
    def __init__(self, name, server, request):
        self.name, self.server = name, server
        self.child = sp.Popen([*SSH, server['ssh'], command(server, request['env'])], stdin=sp.PIPE, stdout=sp.PIPE,
                              start_new_session=True)
        self.answer, self.why, self.seat, self.buffer = None, 'no answer', None, b''
        self.write(json.dumps({**request, 'server': {k: server[k] for k in ('jobs', 'keep', 'disk')}}).encode())

    def write(self, line):
        try:
            self.child.stdin.write(line + b'\n')
            self.child.stdin.flush()
        except (BrokenPipeError, ValueError):
            pass  # the reading side reports a lost connection

    def read(self):
        """One chunk of control lines while looking for a seat."""
        data = os.read(self.child.stdout.fileno(), 65536)
        if not data:
            if self.answer not in ('reject', 'seat'):
                self.answer, self.why = 'dead', f'connection ended (ssh exit {self.child.wait()})'
            return False
        *lines, self.buffer = (self.buffer + data).split(b'\n')
        for line in lines:
            if line.startswith(b'offload '):
                message = json.loads(line[8:])
                self.answer, self.why = message['state'], message.get('why', '')
                if self.answer == 'seat':
                    self.seat = message
        return self.answer not in ('reject', 'seat')

    def close(self):
        """Give up the lease and wait for the server to confirm that the folder is gone."""
        try:
            self.child.stdin.close()
        except BrokenPipeError:
            pass
        self.child.stdout.close()
        try:
            self.child.wait(timeout=12)
        except sp.TimeoutExpired:
            self.child.terminate()
            self.child.wait()
            note(f'{self.name}: cleanup unconfirmed; the next job there finishes it')


class Beat:
    """Tells every open channel that the sender is alive."""

    def __init__(self):
        self.channels, self.done, self.lock = [], threading.Event(), threading.Lock()
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        while not self.done.wait(20):
            with self.lock:
                for channel in self.channels:
                    channel.write(b'.')

    def send(self, channel, message):
        with self.lock:
            channel.write(json.dumps(message).encode())


class Output:
    """Copies a stream, replacing `old` by `new`, up to the end mark. Holds back only bytes that could begin either."""

    def __init__(self, sink, mark, old=b'', new=b''):
        self.sink, self.mark, self.old, self.new = sink, mark, old, new
        self.buffer, self.end = b'', None

    def feed(self, data):
        self.buffer += data
        if self.end is None:
            at = self.buffer.find(self.mark)
            if at >= 0:
                self.put(self.buffer[:at])
                self.buffer, self.end = self.buffer[at + len(self.mark):], b''
            else:
                keep = max(self.overlap(self.mark), self.overlap(self.old))
                cut = len(self.buffer) - keep
                self.put(self.buffer[:cut])
                self.buffer = self.buffer[cut:]
        if self.end is not None and b'\n' in self.buffer:
            self.end = self.buffer.partition(b'\n')[0]
            return True
        return False

    def overlap(self, word):
        return next((n for n in range(min(len(word) - 1, len(self.buffer)), 0, -1) if self.buffer.endswith(word[:n])), 0)

    def put(self, data):
        if data:
            self.sink.write(data.replace(self.old, self.new) if self.old else data)
            self.sink.flush()


def find_seat(names, table, request, beat, tell=True):
    """Ask every eligible server at once; keep the one the rules choose and let the others go."""
    channels = [Channel(name, table[name], request) for name in names]
    beat.channels = list(channels)
    told, chosen = None, None
    try:
        with selectors.DefaultSelector() as ready:
            for channel in channels:
                ready.register(channel.child.stdout, selectors.EVENT_READ, channel)
            while True:
                verdict = choose([c.answer for c in channels])
                if verdict == 'fail':
                    raise Unavailable('; '.join(f'{c.name}: {c.why}' for c in channels))
                if verdict != 'wait':
                    chosen = channels[verdict]
                    return chosen
                waits = [f'{c.name}: {c.why}' for c in channels if c.answer == 'wait']
                if waits and waits != told and tell:
                    told = waits
                    note('waiting;', '; '.join(waits))
                for key, _ in ready.select():
                    if not key.data.read():
                        ready.unregister(key.fileobj)
    finally:
        with beat.lock:
            beat.channels = [chosen] if chosen else []
        for channel in channels:
            if channel is not chosen:
                channel.close()


def rsync(server, env, seat, args, files, cwd, timeout=1200):
    base = ['/usr/bin/rsync', '-lptz', '--compress-choice=zstd', '--compress-level=1', '--from0', '--files-from=-', '--safe-links',
            f"--rsync-path=nice -n 15 ionice -c 3 {shlex.quote(server['dir'])}/{tools(server, env)}/rsync", '-e', shlex.join(SSH)]
    child = sp.Popen([*base, *args], cwd=cwd, stdin=sp.PIPE, start_new_session=True)
    try:
        child.communicate(b'\0'.join(files) + b'\0', timeout=timeout)
        return child.returncode
    finally:
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGTERM)
            child.wait()


class Held(io.BytesIO):
    """Output kept until the end of the run."""
    enough = None   # why the run should end now


class Job:
    """What to send, run and bring back. Paths on the server are relative to the job's folder there."""

    def __init__(self, kind, mem, what, argv, cwd):
        self.kind, self.mem, self.what, self.argv, self.cwd = kind, mem, what, argv, cwd   # what: shown in `offload servers`
        self.trees = []       # (local folder, [relative names], folder in the job)
        self.fetch = []       # (folder in the job, [relative names], local folder)
        self.records, self.fetched = [], True   # after the run: session records it left, and whether everything came
        self.back = None      # folder in the job that stands for /; files the command wrote there come back
        self.unchanged = {}   # file sent (bytes, absolute) -> its state then; only while that holds may it be replaced
        self.folders = []     # folders in the job to make
        self.sink = None      # Held: where output goes instead of our stdout
        self.limit, self.keep, self.install = 3600, False, False
        self.omp = None       # the omp version it needs
        self.git = None       # history to push: see history.py
        self.paths = None     # folder in the job that stands for / in what the job prints
        self.homeward = None  # folder in the job whose files get local paths back before they are fetched
        self.before = None    # called with (server, seat, go) between the copy and the start; may complete `go`
        self.size = 0         # bytes to copy


def state(path):
    stat = os.lstat(path)
    return stat.st_mtime_ns, stat.st_size


def eligible(table, kind, arch=None, server=None):
    if server and server not in table:
        raise ValueError(f'no such server: {server} (have: {", ".join(table)})')
    names = [n for n, s in table.items() if kind in s['jobs'] and arch in (None, s['arch']) and server in (None, n)]
    if not names:
        raise Unavailable(f"no server in the list takes '{kind}' jobs" + (f' on {arch}' if arch else ''))
    return names


def interrupt(sig, _):
    raise SystemExit(128 + sig)


def send(job, arch=None, server=None, tell=True):
    """Run the job and return the command's own exit code. Unavailable means that nothing was started."""
    table, env, mark = servers(), env_name(), secrets.token_hex(16)
    names = eligible(table, job.kind, arch, server)
    signals = {sig: signal.signal(sig, interrupt) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    beat, channel = Beat(), None
    request = dict(do='job', kind=job.kind, mem=job.mem, size=job.size >> 20, env=env, omp=job.omp, mark=mark,
                   what=job.what, git=job.git['keys'] if job.git else [])
    try:
        channel = find_seat(names, table, request, beat, tell)
        seat, target = channel.seat, table[channel.name]
        if not re.fullmatch(r'[a-z0-9_]{8}', seat['job']):
            raise ValueError('invalid job name from the server')
        if tell:
            note(f"{channel.name}:{seat['dir']} {shlex.join(job.argv)[:200]}")
        go = dict(argv=job.argv, cwd=job.cwd, limit=job.limit, keep=job.keep,
                  install=job.install, fetch=bool(job.fetch or job.back), homeward=job.homeward, back=job.back, folders=job.folders)
        try:
            if request['size'] >= 200:
                note(f"copying {request['size']} MB; if that is a build folder, ignore it in Git")
            for local, files, folder in job.trees:
                # 24: a file went away in the meantime
                if (code := rsync(target, env, seat, ['--mkpath', '--ignore-missing-args', '--', './', f"{target['ssh']}:{seat['dir']}/{folder}/"], files, local)) not in (0, 24):
                    raise ValueError(f'copying failed (rsync {code})')
            if job.git:
                go['git'] = job.git['push'](target, env, seat)
            if job.before:
                job.before(target, seat, go)
        except (OSError, ValueError, sp.SubprocessError) as error:
            raise Unavailable(f'{channel.name}: {error}') from error
        beat.send(channel, go)
        old = f"{seat['dir']}/{job.paths}/".encode() if job.paths else b''
        output = Output(job.sink or sys.stdout.buffer, f'\0offload:{mark}:'.encode(), old, b'/')
        output.feed(channel.buffer)
        stopped = False
        while data := channel.child.stdout.read1(65536):
            if output.feed(data):
                break
            if job.sink and job.sink.enough and not stopped:
                stopped = True   # end the command, then bring back what there is as usual
                beat.send(channel, {'stop': 1})
        else:
            output.put(output.buffer)
            raise Lost(f'the connection to {channel.name} was lost; the result is unknown')
        end = json.loads(output.end)
        code, made, job.records = end['code'], end.get('made', []), end.get('records', [])
        for folder, files, local in job.fetch:
            local.mkdir(parents=True, exist_ok=True)
            if failed := rsync(target, env, seat, ['-r', '--no-implied-dirs', '--', f"{target['ssh']}:{seat['dir']}/{folder}/", './'], files, local):
                note(f'bringing results back failed (rsync {failed})')
                code, job.fetched = code or 125, False
        if made is None:
            raise Lost(f'what it wrote on {channel.name} could not be brought back')
        made = [os.fsencode(p) for p in made]
        kept = [p for p in made if os.path.lexists(b'/' + p) and job.unchanged.get(b'/' + p) != state(b'/' + p)]
        for path in kept:
            note(f'/{os.fsdecode(path)} changed here meanwhile or was not to be written; the version from {channel.name} was dropped')
        if files := sorted(set(made) - set(kept)):
            args = ['--no-implied-dirs', '--no-perms', '--', f"{target['ssh']}:{seat['dir']}/{job.back}/", './']
            if failed := rsync(target, env, seat, args, files, '/'):
                raise Lost(f'bringing back what it wrote failed (rsync {failed})')
        beat.send(channel, {'done': 1})
        return code
    finally:
        for sig in signals:
            signal.signal(sig, signal.SIG_IGN)
        beat.done.set()
        if channel:
            channel.close()
        for sig, old in signals.items():
            signal.signal(sig, old)
