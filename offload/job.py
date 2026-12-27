"""Send one job: find a seat, copy the files, stream the output, bring results back. One SSH connection carries it all."""
import json
import os
from pathlib import Path
import secrets
import selectors
import shlex
import signal
import subprocess as sp
import sys
import tarfile
import threading
import time

from .config import HOME, SSH, env_name, servers
from .pack import CHUNK, pack, unpack
from .rules import choose
from .runlog import WAITS

ANSWER = 30   # seconds a server has for its first answer

CODE = '\n'.join((HOME / 'offload' / name).read_text() for name in ('rules.py', 'pack.py', 'remote.py'))


class Unavailable(Exception):
    """No server took the job; nothing was run."""


class Lost(Exception):
    """There is no result of the command's own: the connection ended, or offload stopped it or failed around it."""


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


FINAL = ('seat', 'files', 'reject')


class Channel:
    def __init__(self, name, server, request):
        self.name, self.server = name, server
        self.child = sp.Popen([*SSH, server['ssh'], command(server, request['env'])], stdin=sp.PIPE, stdout=sp.PIPE,
                              start_new_session=True)
        self.answer, self.why, self.seat, self.buffer = None, 'no answer', None, b''
        self.cause = None
        self.write(json.dumps({**request, 'server': {k: server[k] for k in ('jobs', 'keep', 'disk')}}).encode())

    def write(self, line):
        try:
            self.child.stdin.write(line + b'\n')
            self.child.stdin.flush()
            return len(line) + 1
        except (BrokenPipeError, ValueError):
            return 0  # the reading side reports a lost connection

    def read(self):
        """One chunk of control lines, until an answer is final."""
        data = os.read(self.child.stdout.fileno(), 65536)
        if not data:
            if self.answer not in FINAL:
                self.answer, self.why = 'dead', f'connection ended (ssh exit {self.child.wait()})'
            return False
        *lines, self.buffer = (self.buffer + data).split(b'\n')
        for line in lines:
            if line.startswith(b'offload '):
                message = json.loads(line[8:])
                self.answer, self.why = message['state'], message.get('why', '')
                self.cause = message.get('cause')
                if self.answer == 'seat':
                    self.seat = message
        return self.answer not in FINAL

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

    def __init__(self, log):
        self.log = log
        self.channels, self.done, self.lock = [], threading.Event(), threading.Lock()
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        while not self.done.wait(20):
            with self.lock:
                for channel in self.channels:
                    channel.write(b'.')

    def send(self, channel, message):
        with self.lock:
            self.log.sent += channel.write(json.dumps(message).encode())

    def files(self, channel, top, choose):
        """Copy into the job what `choose` says now, not what was there before the wait for a seat. Returns when it is all there."""
        beat = self
        names, kept = choose(top)

        class Frames:
            def write(self, data):
                for at in range(0, len(data), CHUNK):
                    part = data[at:at + CHUNK]
                    with beat.lock:
                        beat.log.sent += channel.child.stdin.write(b'%d\n' % len(part) + part)
                return len(data)
        channel.answer = None
        try:
            left = pack(Frames(), [(name, os.path.join(top, name)) for name in names], kept=kept, top=os.path.realpath(top))
            if kept:
                note('not sent:', ', '.join(kept[:10]) + ', ...' * (len(kept) > 10))
            if left:   # a test that is missing there would not fail
                raise ValueError('nothing was run, because these could not be copied: ' + '; '.join(f'{name}: {why}' for name, why in left[:20]))
            self.send(channel, 0)
        except BrokenPipeError:
            pass   # the reason is in the answer
        while channel.read():
            pass
        if channel.answer != 'files':
            raise ValueError(channel.why)


def put(sink, data):
    """When nobody reads our output any more this ends like any command would, whatever else has or has not worked."""
    try:
        sink.write(data)
        sink.flush()
    except OSError as error:
        if not isinstance(error, BrokenPipeError):
            note(f'its output could not be written: {error.strerror}')
        os.dup2(os.open(os.devnull, os.O_WRONLY), 1)   # for what Python still holds
        raise SystemExit(128 + signal.SIGPIPE) from None


class Output:
    """Copies a stream up to the end mark. Holds back only bytes that could begin it."""

    def __init__(self, sink, mark):
        self.sink, self.mark = sink, mark
        self.buffer, self.end = b'', None

    def feed(self, data):
        """True once the line after the mark is complete; it is in `end`, what followed it in `buffer`."""
        self.buffer += data
        if self.end is None:
            before, found, rest = self.buffer.partition(self.mark)
            if found:
                self.put(before)
                self.buffer, self.end = rest, b''
            else:
                keep = next((n for n in range(min(len(self.mark) - 1, len(self.buffer)), 0, -1) if self.buffer.endswith(self.mark[:n])), 0)
                cut = len(self.buffer) - keep
                self.put(self.buffer[:cut])
                self.buffer = self.buffer[cut:]
        if self.end is not None and b'\n' in self.buffer:
            self.end, _, self.buffer = self.buffer.partition(b'\n')
            return True
        return False

    def put(self, data):
        if data:
            put(self.sink, data)


def find_seat(names, table, request, beat, tell=True):
    """Ask every eligible server at once; keep the one the rules choose and let the others go."""
    channels = [Channel(name, table[name], request) for name in names]
    beat.channels = list(channels)
    told, chosen, end = None, None, time.monotonic() + ANSWER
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
                beat.log.waits(frozenset(c.cause for c in channels if c.answer == 'wait' and c.cause in WAITS))
                waits = [f'{c.name}: {c.why}' for c in channels if c.answer == 'wait']
                if waits and waits != told and tell:
                    told = waits
                    note('waiting;', '; '.join(waits))
                for key, _ in ready.select(max(0, end - time.monotonic()) if None in [c.answer for c in channels] else None):
                    if not key.data.read():
                        ready.unregister(key.fileobj)
                if time.monotonic() >= end:
                    for channel in channels:
                        if channel.answer is None:
                            channel.answer, channel.why = 'dead', f'no answer in {ANSWER} seconds'
                            ready.unregister(channel.child.stdout)
                            channel.child.kill()   # or it could still take a seat there
    finally:
        beat.log.waits(frozenset())
        with beat.lock:
            beat.channels = [chosen] if chosen else []
        for channel in channels:
            if channel is not chosen:
                channel.close()


class Coming:
    """What follows the end mark, as a file."""

    def __init__(self, first, stream):
        self.first, self.stream = first, stream

    def read(self, size):
        data, self.first = self.first[:size], self.first[size:]
        return data or self.stream.read(size)


class Job:
    """What to send, run and bring back. Paths on the server are relative to the job's folder there."""

    def __init__(self, kind, mem, what, argv, cwd):
        self.kind, self.mem, self.what, self.argv, self.cwd = kind, mem, what, argv, cwd   # what: shown in `offload servers`, no part of argv
        self.tree = None      # (local folder, function that returns [names below it to copy to src/], [names that stay])
        self.fetch = []       # names below cwd to bring back
        self.into = None      # local folder for them, where nothing has their names yet
        self.sink = None      # io.BytesIO: where output goes instead of our stdout
        self.limit, self.keep, self.install = 3600, False, False
        self.omp = None       # the omp version it needs
        self.before = None    # called with (channel, server, go) between the copy and the start; may complete `go`
        self.size = 0         # bytes to copy


def eligible(table, kind, arch=None, server=None):
    if server and server not in table:
        raise ValueError(f'no such server: {server} (have: {", ".join(table)})')
    names = [n for n, s in table.items() if kind in s['jobs'] and arch in (None, s['arch']) and server in (None, n)]
    if not names:
        raise Unavailable(f"no server in the list takes '{kind}' jobs" + (f' on {arch}' if arch else ''))
    return names


def interrupt(sig, _):
    raise SystemExit(128 + sig)


def send(job, log, arch=None, server=None, tell=True):
    """Run the job and return the command's own exit code. Unavailable means that nothing was started."""
    log.another()
    log.remote = True
    table, env, mark = servers(), env_name(), secrets.token_hex(16)
    names = eligible(table, job.kind, arch, server)
    signals = {sig: signal.signal(sig, interrupt) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    beat, channel = Beat(log), None
    request = dict(do='job', kind=job.kind, mem=job.mem, size=-(-job.size >> 20), env=env, omp=job.omp, mark=mark, what=job.what,
                   files=bool(job.tree))
    try:
        with log.timing('wait'):
            channel = find_seat(names, table, request, beat, tell)
        log.target = 'chopin16' if channel.name == 'chopin16' else 'other'
        log.record('progress')
        seat, target = channel.seat, table[channel.name]
        if tell:
            note(f"{channel.name}:{seat['dir']} {job.what}")
        go = dict(argv=job.argv, cwd=job.cwd, limit=job.limit, keep=job.keep, install=job.install, fetch=job.fetch)
        try:
            if request['size'] >= 200:
                note(f"copying {request['size']} MB; if that is a build folder, ignore it in Git")
            if job.tree:
                with log.timing('send'):
                    beat.files(channel, *job.tree)
            if job.before:
                with log.timing('prepare'):
                    job.before(channel, target, go)
        except (OSError, ValueError, sp.SubprocessError) as error:
            raise Unavailable(f'{channel.name}: {error}') from error
        log.inflight = True
        with log.timing('send'):
            beat.send(channel, go)
        log.record('progress')
        output = Output(job.sink or sys.stdout.buffer, f'\0offload:{mark}:'.encode())
        output.feed(channel.buffer)
        while data := channel.child.stdout.read1(65536):
            if output.feed(data):
                break
        else:
            output.put(output.buffer)
            raise Lost(f'the connection to {channel.name} was lost; the result is unknown')
        end = json.loads(output.end)
        log.received(end)
        why = [end['why']] if 'why' in end else []
        if job.fetch:
            left = []
            try:
                job.into.mkdir(parents=True, exist_ok=True)
                with log.timing('fetch'):
                    left = unpack(Coming(output.buffer, channel.child.stdout), job.into)
            except (OSError, EOFError, tarfile.TarError) as error:
                why.append(f'bringing results back failed: {error}')
            why += [f'not brought back: {name}: {reason}' for name, reason in left[:20]] + ['...'] * (len(left) > 20)
        if why:
            if 'code' in end:
                why.append(f"the command itself ended with {end['code']}")
            raise Lost('; '.join(why))
        return end['code']
    finally:
        for sig in signals:
            signal.signal(sig, signal.SIG_IGN)
        beat.done.set()
        if channel:
            channel.close()
        for sig, old in signals.items():
            signal.signal(sig, old)
