"""One-shot model runs (`omp -p`). Decides from the arguments alone whether a run can happen on a server, and sends it.

Logins never leave this machine: omp on the server sends its model requests back through an SSH tunnel to the gateway
here (see login.py). A run that does not fit goes on exactly as before, on this machine.
"""
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess as sp
import sys
import tempfile
import urllib.request

from . import history, login, tree
from .config import MEMORY, SSH, servers
from .job import Job, Unavailable, lay, note, send
from .prepare import prepare_omp

LOCAL = Path.home() / '.local/opt/omp-current/omp'
WRAPPER = Path.home() / '.local/opt/omp-run/omp'
DEV = Path.home() / 'dev'
LOOSE = (DEV / 'scratch', DEV / 'reports')   # files outside Git that may be sent when a task names them
PROVIDERS = ('anthropic/', 'openai-codex/')
READING = {'read', 'grep', 'glob', 'find', 'bash'}
VALUES = {'--mode', '--model', '--tools', '--thinking', '--system-prompt', '--append-system-prompt', '--session-dir', '--cwd', '--max-time'}
WITHOUT = {'--no-tools', '--no-skills', '--no-context-files', '--no-extensions', '--no-lsp', '--no-rules'}
SWITCHES = WITHOUT | {'-p', '--print', '--no-title', '--no-session'}
FILES, MEGABYTES = 5000, 200
HERE = '\0job\0'   # stands for the job's folder until it is known

NOTE = '''This run works on a copy on another machine. What the task calls {dev}/... is at {here}/fs{dev}/... here; paths in the
task text are already changed, paths inside files are not. Only the files the task names were copied. If one you need is
missing, say so with its path in the first line of your answer.'''


class Stay(Exception):
    """This run belongs on this machine; the message says why."""


def local_version():
    return sp.check_output([LOCAL, '--version'], text=True).strip().removeprefix('omp/')


def parse(argv):
    """(options, messages); Stay for anything this file does not know."""
    options, messages, rest = {}, [], list(argv)
    while rest:
        word = rest.pop(0)
        name, equals, value = word.partition('=')
        if name in VALUES:
            if not equals and not rest:
                raise Stay(f'{name} has no value')
            if name in options:
                raise Stay(f'{name} is given twice')
            options[name] = value if equals else rest.pop(0)
        elif word in SWITCHES:
            options[word] = True
        elif word.startswith(('-', '@')):
            raise Stay(f'argument {word[:40]}')
        else:
            messages.append(word)
    if not options.get('--model', '').startswith(PROVIDERS):
        raise Stay('the model is not one the gateway serves')
    if missing := sorted(WITHOUT - options.keys()):
        raise Stay(f'without {missing[0]} it uses files of this machine')
    if '--no-session' not in options and '--session-dir' not in options:
        raise Stay('its session record belongs in the default folder')
    for name in ('--system-prompt', '--append-system-prompt'):
        if len(options.get(name, '')) < 4096 and os.path.exists(options.get(name, '')):
            raise Stay(f'{name} names a file')
    if not set(filter(None, options.get('--tools', '').split(','))) <= READING:
        raise Stay('its tools can change files')
    return options, messages


def named_paths(text):
    """Existing files and folders of this account that a text names."""
    home = str(Path.home())
    found = set()
    for word in re.findall(rf"(?:{re.escape(home)}|(?<![\w/])~)/[^\s'\"`<>|;,()\[\]{{}}]+", text):
        word = home + word[1:] if word[0] == '~' else word
        word = word.partition('*')[0].rpartition('/')[0] if '*' in word else word
        # Text runs on after a path without a space: a full stop, a line number, a Korean particle.
        for end in (word, word.rstrip('.:!?'), re.sub(r':\d[\d:,-]*\D*$', '', word), re.sub(r'[^\x00-\x7f]+$', '', word).rstrip('.:')):
            if os.path.lexists(end):
                found.add(Path(end))
                break
    return found


class Parcel:
    """The files to send, each at its own absolute path under fs/, and the repositories whose history goes along."""

    def __init__(self):
        self.files, self.repos, self.loose = set(), set(), set()

    def add(self, path):
        if path.resolve() != path:
            raise Stay(f'{path} is a link')
        home = next((loose for loose in LOOSE if path != loose and path.is_relative_to(loose)), None)
        root = tree.checkout(path)
        if root and root != Path.home():
            if sp.run(['git', 'check-ignore', '-q', '--', path], cwd=root, env=tree.git_env()).returncode == 0:
                raise Stay(f'Git ignores {path}')
            self.repo(root)
        elif not home:
            raise Stay(f'{path} is not sent anywhere')
        if home:
            # A review follows names it finds in the files around: send the whole folder of that piece of work.
            whole = home / path.relative_to(home).parts[0]
            if whole not in self.loose and not self.folder(whole) and not (root or self.folder(path)):
                raise Stay(f'{path} is too large to send')

    def repo(self, root):
        self.repos.add(root)
        self.files.update(os.fsencode(root) + b'/' + n for n in tree.manifest(root))

    def folder(self, path):
        """Add everything below; False, adding nothing, when it is over the limits. Git trees in it go by Git's list."""
        names, repos, size = set(), set(), 0
        for folder, folders, files in os.walk(path) if path.is_dir() else [(path.parent, [], [path.name])]:
            if '.git' in folders or '.git' in files:
                folders.clear()
                repos.add(Path(folder))
                continue
            for name in files:
                full = os.path.join(folder, name)
                if os.path.isfile(full) or os.path.islink(full):
                    names.add(os.fsencode(full))
                    size += os.lstat(full).st_size
            if len(names) > FILES or size > MEGABYTES << 20:
                return False
        self.files |= names
        self.loose.add(path)
        for root in repos - self.repos:
            self.repo(root)
        return True

    def has(self, path):
        """Would someone who opens this path on the server find what is here?"""
        name = os.fsencode(path)
        return (name in self.files or any(path == r / '.git' or path.is_relative_to(r / '.git') for r in self.repos)
                or path.is_dir() and any(f.startswith(name + b'/') for f in self.files))

    def check(self):
        """No value from this machine's own secret files may be in what is sent."""
        words = secrets()
        if not words or not self.files:
            return
        patterns = os.memfd_create('patterns')  # not in an argument list, not on disk
        os.write(patterns, b'\n'.join(words) + b'\n')
        names = b'\0'.join(sorted(self.files))
        found = sp.run(['xargs', '-0', 'grep', '-lsF', '-f', f'/proc/{os.getpid()}/fd/{patterns}', '--'], input=names, stdout=sp.PIPE).stdout
        os.close(patterns)
        if found:
            raise Stay(f'{os.fsdecode(found.splitlines()[0])} holds a secret')


def secrets():
    """Key and password values from this account's own settings. Only exact values are looked for."""
    words = set()
    for path in (*DEV.glob('*/.env'), *DEV.glob('*/*/.env'), *DEV.glob('*/*/*/.env'), Path.home() / '.omp19/agent/models.yml'):
        try:
            text = path.read_text()
        except OSError:
            continue
        for name, value in re.findall(r'^[\s#-]*(?:export )?(\w+)\s*[=:]\s*["\']?([^\s"\']{16,})', text, re.M):
            if re.search('KEY|SECRET|TOKEN|PASS', name.upper()) or re.search('://[^/]*@', value):
                words.add(value.encode())
    return words


def opened(record, cwd):
    """Files and folders of this machine that the tool calls of a session record asked for."""
    found = set()
    for line in record.read_text(errors='replace').splitlines():
        message = json.loads(line).get('message') or {}
        for part in message.get('content') or [] if message.get('role') == 'assistant' else []:
            if isinstance(part, dict) and part.get('type') == 'toolCall':
                args = part.get('arguments') or {}
                words = [re.sub(r':[-\d,+]*(:raw)?$', '', w.strip()) for w in str(args.get('path') or '').split(';')]
                words += re.findall(r'[\w./@+-]+', str(args.get('command') or ''))
                found |= named_paths('\n'.join(map(str, args.values())))
                found |= {Path(p) for w in words if w and '://' not in w
                          for p in [os.path.normpath(os.path.join(cwd, w.partition('*')[0]))] if os.path.lexists(p)}
    home = Path.home()
    return {p for p in found if p.is_relative_to(home) and p not in (home, DEV, *LOOSE)}


def plan(argv, stdin):
    """The job for these arguments, or Stay."""
    options, messages = parse(argv)
    tools = options.get('--tools')
    job = Job('omp', 1536 if tools else MEMORY['omp'], f"omp {options['--model']}", [], 'fs')
    job.omp, job.limit = local_version(), 3 * 3600
    cwd = Path(os.path.normpath(Path(options.pop('--cwd', '.')).absolute()))
    sessions = options.pop('--session-dir', None)
    job.sessions = sessions and Path(sessions).absolute()
    texts = [*messages, stdin.decode(errors='surrogateescape'), options.get('--system-prompt', ''), options.get('--append-system-prompt', '')]
    job.parcel, job.home = None, cwd
    if tools:
        job.parcel = parcel = Parcel()
        for path in sorted({cwd, *(p for text in texts for p in named_paths(text))}):
            parcel.add(path)
        parcel.check()
        job.trees = [(Path('/'), sorted(n[1:] for n in parcel.files), 'fs')]
        job.size = tree.size(Path('/'), job.trees[0][1])
        job.git = history.collect(parcel.repos, texts)
        job.cwd, job.paths = f'fs{cwd}', 'fs'
        job.watch = [f'fs{path}' for path in sorted(parcel.loose)]

        def move(text):
            return re.sub(rf'(?:{re.escape(str(DEV))}|(?<![\w/])~/dev)(?![\w.-])', lambda _: f'{HERE}/fs{DEV}', text)
        messages = [move(m) for m in messages]
        stdin = move(stdin.decode(errors='surrogateescape')).encode(errors='surrogateescape')
        for name in ('--system-prompt', '--append-system-prompt'):
            if name in options:
                options[name] = move(options[name])
        about = NOTE.format(dev=DEV, here=HERE)
        options['--append-system-prompt'] = '\n\n'.join(filter(None, (options.get('--append-system-prompt'), about)))
        # `find` needs a judging model that the gateway does not serve; omp refuses to start when it is named.
        options['--tools'] = ','.join(t for t in tools.split(',') if t != 'find')
        options.pop('--no-session', None)   # its tool calls are checked afterwards
    if sessions or tools:
        options['--session-dir'] = f'{HERE}/out'
        job.fetch, job.homeward = [('out', [b'.'], 'out')], 'out'
    job.stdin = stdin
    job.argv = [f'{HERE}/../../omp/{job.omp}/omp', '-p']
    for name, value in options.items():
        if name not in ('-p', '--print'):
            job.argv += [name] if value is True else [name, value]
    job.argv += messages
    return job


def run(job):
    """Send it; nothing reaches the caller's folders or output before a run with tools has seen all it asked for."""
    with tempfile.TemporaryDirectory(prefix='offload-omp-') as staging:
        job.staging = Path(staging)
        if job.parcel:
            job.sink = io.BytesIO()
        code = send(job, tell=False)
        records = sorted((job.staging / 'out').rglob('*.jsonl'))
        if job.parcel:
            if code == 125 or not records:
                raise Stay('the run on the server did not finish')
            missed = sorted(p for r in records for p in opened(r, job.home) if not job.parcel.has(p))
            if missed:
                raise Stay(f'it asked for {missed[0]}, which was not sent')
            lay(job.staging / 'fs', Path('/'))
        if job.sessions and records:
            lay(job.staging / 'out', job.sessions)
        if job.parcel:
            sys.stdout.buffer.write(job.sink.getvalue())
            sys.stdout.buffer.flush()
        return code


class Tunnel:
    """A port on the server's loopback that leads to the gateway here, for as long as this object is open."""

    def __init__(self, address):
        self.child = sp.Popen([*SSH, '-N', '-oExitOnForwardFailure=yes', '-R', f'0:127.0.0.1:{login.GATEWAY}', address],
                              stdin=sp.DEVNULL, stderr=sp.PIPE, start_new_session=True)
        for line in self.child.stderr:
            if match := re.match(rb'Allocated port (\d+) for remote forward', line):
                self.port = int(match[1])
                return
        raise ValueError(f'no way back from {address} (ssh exit {self.child.wait()})')

    def close(self):
        self.child.terminate()
        self.child.wait()


def gateway_answers():
    try:
        urllib.request.urlopen(f'http://127.0.0.1:{login.GATEWAY}/healthz', timeout=5).close()
    except OSError:
        raise Stay('the login gateway is not running') from None


def install(version):
    """After an omp update here, bring every server that runs models to it. One caller works, the others wait."""
    with login.locked('omp-install'):
        return [name for name, server in servers().items() if 'omp' in server['jobs'] and prepare_omp(name, version) == 0]


def main(argv):
    stdin = b'' if sys.stdin is None or sys.stdin.isatty() else sys.stdin.buffer.read()
    tunnel = None
    try:
        job = plan(argv, stdin)
        gateway_answers()

        def before(server, seat, go):
            nonlocal tunnel
            tunnel = Tunnel(server['ssh'])

            def here(text):
                return text.replace(HERE, seat['dir'])
            go['argv'] = [here(a) for a in go['argv']]
            go['stdin'] = login.encode(here(job.stdin.decode(errors='surrogateescape')).encode(errors='surrogateescape'))
            go['files'] = {'home/.omp/agent/models.yml': login.models(PROVIDERS, tunnel.port)}
            go['env'] = {'OFFLOAD_GATEWAY_TOKEN': login.token(), 'PI_NATIVES_DIR': f"{seat['dir']}/../../omp/{job.omp}/natives"}
        job.before = before
        try:
            return run(job)
        except Unavailable as error:
            if 'is not installed' not in str(error) or not install(job.omp):
                raise
            return run(job)
    except (Stay, Unavailable) as error:
        note(f'runs here: {error}')
    finally:
        if tunnel:
            tunnel.close()
    back = os.memfd_create('stdin')
    os.write(back, stdin)
    os.lseek(back, 0, os.SEEK_SET)
    if not (sys.stdin and sys.stdin.isatty()):
        os.dup2(back, 0)
    os.environ['OFFLOAD_LOCAL'] = '1'
    os.execv(WRAPPER, [str(WRAPPER), *argv])
