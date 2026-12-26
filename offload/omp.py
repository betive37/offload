"""One-shot model runs (`omp -p`). Decides from the arguments alone whether a run can happen on a server, and sends it.

Logins never leave this machine: omp on the server sends its model requests back through an SSH tunnel to the gateway
here (see login.py). A run that does not fit goes on exactly as before, on this machine.
"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess as sp
import sys
import urllib.request

from . import history, login, tree
from .config import MEMORY, SSH, servers
from .job import Held, Job, Lost, Unavailable, note, send, state
from .prepare import prepare_omp

LOCAL = Path.home() / '.local/opt/omp-current/omp'
WRAPPER = Path.home() / '.local/opt/omp-run/omp'
DEV = Path.home() / 'dev'
BRIEFS = Path.home() / '.dori/briefs'         # the lead's orders to a work session; one file at a time
BLOBS = Path.home() / '.omp19/agent/blobs'
WATCH = Path(__file__).with_name('watch.ts')
LOOSE = (DEV / 'scratch', DEV / 'reports')   # files outside Git that may be sent when a task names them
PROVIDERS = ('anthropic/', 'openai-codex/')
READING = {'read', 'grep', 'glob', 'find', 'bash'}
VALUES = {'--mode', '--model', '--tools', '--thinking', '--system-prompt', '--append-system-prompt', '--session-dir', '--cwd', '--max-time'}
WITHOUT = {'--no-tools', '--no-skills', '--no-context-files', '--no-extensions', '--no-lsp', '--no-rules'}
SWITCHES = WITHOUT | {'-p', '--print', '--no-title', '--no-session'}
FILES, MEGABYTES = 5000, 200
# These answer for this machine or use its logins. On the server their names lead to a script that reports the use.
ONLY_HERE = ('ssh', 'scp', 'sftp', 'systemctl', 'journalctl', 'crontab', 'docker', 'gh')
REPORT = '#!/bin/sh\necho "${0##*/}" >>"$OFFLOAD_NEEDS"\nsleep 60\nexit 255\n'
# `offload run [options] -- command`, when already on a server: run it in place.
IN_PLACE = '''#!/bin/sh
while [ $# -gt 0 ] && [ "$1" != -- ]; do shift; done
[ $# -gt 1 ] || { echo 'This already runs on a server; only `offload run -- <command>` works here.' >&2; exit 125; }
shift
case $1 in
  npm) [ -d node_modules ] || [ ! -f package-lock.json ] || npm ci --no-audit --no-fund >&2 || exit ;;
  bun) [ -d node_modules ] || [ ! -f bun.lock ] || bun install --frozen-lockfile >&2 || exit ;;
esac
exec "$@"
'''
GO_ON = '''This run began on a copy on another machine and goes on here, on the original one, because {why}. Everything is under its
own path now, with this machine's logins, services and programs. The last tool call was cut off or ran without what it needed:
do it again and ignore its result. Files put in $TMPDIR before are gone. Then finish the task as if nothing had happened, and
do not mention the move.'''
HERE = '\0job\0'   # stands for the job's folder until it is known

NOTE = '''This run works on a copy on another machine. What the task calls {dev}/... is at {here}/fs{dev}/... here; paths in the
task text are already changed, paths inside files are not. Files that Git ignores were not copied; ask for one by its path
if it matters. Services, timers, processes and logins of this machine are not those the task is about. Put temporary files in
$TMPDIR, not in /tmp.{withheld}'''
WITHHELD = ''' These places the task names were not copied: {paths}. Do not work around that: if the review needs one, open
it by its path.'''


class Stay(Exception):
    """This run belongs on this machine; the message says why."""


class Moved(Stay):
    """The run got as far as it could on the server; `record` is its session, to be taken up here."""

    def __init__(self, why, record):
        super().__init__(why)
        self.record = record


class Withheld(Exception):
    """This path is not sent."""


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
    """(what exists, what does not) of the files and folders a text names, except what belongs to the system."""
    home = str(Path.home())
    found, missing = set(), set()
    for word in re.findall(rf"""(?:{re.escape(home)}(?![\w-])|(?<![\w/.~-])~?/)[^\s'"`<>|;,()\[\]{{}}]*""", text):
        word = home + word[1:] if word[0] == '~' else word
        word = word.partition('*')[0].rpartition('/')[0] if '*' in word else word
        # Text runs on after a path without a space: a full stop, a line number, a Korean particle.
        ends = [word, word.rstrip('.:!?'), re.sub(r':\d[\d:,-]*\D*$', '', word), re.sub(r'[^\x00-\x7f]+$', '', word).rstrip('.:')]
        for end in filter(None, ends):
            if os.path.lexists(end):
                path = Path(os.path.normpath(end))
                if path.is_relative_to(home) or os.lstat(end).st_uid == os.getuid() and path.parts[1:2] not in (('proc',), ('dev',)):
                    found.add(path)
                break
        else:
            missing.add(Path(os.path.normpath(ends[-1] or word)))
    return found, missing


def foreign_link(path):
    return os.path.islink(path) and os.path.isabs(os.readlink(path))


class Parcel:
    """The files to send, each at its own absolute path under fs/, and the repositories whose history goes along."""

    def __init__(self):
        self.files, self.repos, self.loose = set(), set(), set()
        self.folders = set()   # named ones, made even when they are empty
        self.before = {}       # loose file -> what tells whether it changed here meanwhile

    def add(self, path):
        if path.resolve() != path:
            raise Stay(f'{path} is a link')
        home = next((loose for loose in LOOSE if path != loose and path.is_relative_to(loose)), None)
        root = tree.checkout(path)
        if root and root != Path.home():
            if sp.run(['git', 'check-ignore', '-q', '--', path], cwd=root, env=tree.git_env()).returncode == 0:
                raise Withheld
            self.repo(root)
        elif path.parent == BRIEFS and path.is_file():
            self.files.add(os.fsencode(path))
        elif not home:
            raise Withheld
        if home:
            # A review follows names it finds in the files around: send the whole folder of that piece of work.
            whole = home / path.relative_to(home).parts[0]
            if whole not in self.loose and not self.folder(whole) and not (root or self.folder(path)):
                raise Stay(f'{path} is too large to send')   # tasks that name one do open it

        if path.is_dir():
            self.folders.add(path)

    def result(self, path):
        """A named file that does not exist yet: what the run writes there has to come back."""
        if path.parts[1:2] == ('tmp',):
            raise Stay(f'{path} would not come back')
        folder = next((p for p in path.parents if p.is_dir()), Path('/'))
        root = tree.checkout(folder)
        if root and root != Path.home():
            if sp.run(['git', 'check-ignore', '-q', '--', path], cwd=root, env=tree.git_env()).returncode == 0:
                raise Stay(f'Git ignores {path}')
        elif any(folder != loose and folder.is_relative_to(loose) for loose in LOOSE):
            try:
                self.add(folder)
            except Stay:   # too large; what is new comes back all the same
                self.folders.add(folder)

    def repo(self, root):
        self.repos.add(root)
        names = [os.fsencode(root) + b'/' + n for n in tree.manifest(root)]
        self.files.update(n for n in names if not foreign_link(n))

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
                if os.path.isfile(full) and not foreign_link(full):
                    names.add(os.fsencode(full))
                    size += os.lstat(full).st_size
            if len(names) > FILES or size > MEGABYTES << 20:
                return False
        self.files |= names
        self.before.update((n, state(n)) for n in names)
        self.loose.add(path)
        for root in repos - self.repos:
            self.repo(root)
        return True

    def has(self, path):
        """Would someone who opens or searches this path on the server find all that is here? In Git trees except what
        Git ignores, which the run is told."""
        name = os.fsencode(path)
        if name in self.files or any(path.is_relative_to(r / '.git') for r in self.repos):
            return True
        # Only a folder that went as a whole counts; in others a search would quietly find less.
        return path.is_dir() and (any(path.is_relative_to(p) for p in self.repos | self.loose) and any(f.startswith(name + b'/') for f in self.files)
                                  or not any(path.iterdir()))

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
        for name, value in re.findall(r'^[ \t#-]*(?:export )?(\w+)[ \t]*[=:][ \t]*["\']?([^\s"\']{16,})', text, re.M):
            if re.search('KEY|SECRET|TOKEN|PASS', name.upper()) or re.search('://[^/]*@', value):
                words.add(value.encode())
    return words


def asked(call, cwd):
    """Files and folders of this machine that a tool call reaches for. Too many rather than too few."""
    values = [re.sub(r'\$HOME\b|\$\{HOME\}|(?<=\s)~(?=\s*(?:$|[;&|)\n]))', str(Path.home()), str(v)) for v in call.values()]
    found = set().union(*(named_paths(v)[0] for v in values))
    text = re.sub(r"""(exclude[\w-]*[= ]|-path |!)['"]?[^\s'"]+""", ' ', ' '.join(values))
    words = {w for w in re.findall(r'[\w./@+-]+', text) if not w.startswith('/')}
    # A command may change folders first, so a relative name counts from every folder the call mentions.
    folders = {cwd, *(p for p in found if p.is_dir()), *(cwd / w for w in words if (cwd / w).is_dir())}
    missing = set().union(*(named_paths(v)[1] for v in values))
    for word in words:
        for path in {Path(os.path.normpath(f / word)) for f in folders}:
            (found if os.path.lexists(path) else missing).add(path)
    # What a call is about to write belongs to the folder it goes to.
    found |= {next(p for p in path.parents if p.is_dir()) for path in missing if path.is_relative_to(Path.home())}
    found |= {p.resolve() for p in found if p.is_symlink()}
    return {p for p in found if p.is_relative_to(Path.home()) or Path.home().is_relative_to(p) or p.parts[1] != 'tmp'}


class Watched(Held):
    """What a run with tools prints, held back until its end. Ends the run at the first call for something not sent."""

    def __init__(self, parcel, cwd):
        super().__init__()
        self.place = None   # the job's folder there
        self.parcel, self.cwd, self.rest, self.answer, self.told = parcel, cwd, b'', b'', False

    def write(self, data):
        *lines, self.rest = (self.rest + data).split(b'\n')
        for line in lines:
            before, mark, program = line.partition(b'\0needs ')
            if mark:
                self.enough = self.enough or f'it runs {program.decode()}, which works only here'
                continue
            before, mark, call = line.partition(b'\0call ')
            self.answer += before if mark else line + b'\n'
            self.told |= bool(mark)
            for path in sorted(asked(json.loads(call.replace(os.fsencode(f'{self.place}/'), b'/')), self.cwd)) if mark else ():
                if not self.parcel.has(path):
                    self.enough = self.enough or f'it asks for {path}, which was not sent'


def plan(argv, stdin):
    """The job for these arguments, or Stay."""
    options, messages = parse(argv)
    tools = options.get('--tools')
    job = Job('omp', 1536 if tools else MEMORY['omp'], f"omp {options['--model']}", [], 'fs')
    job.omp, job.limit = local_version(), 3 * 3600
    cwd = Path(os.path.normpath(Path(options.pop('--cwd', '.')).absolute()))
    sessions = options.pop('--session-dir', None)
    texts = [*messages, stdin.decode(errors='surrogateescape'), options.get('--system-prompt', ''), options.get('--append-system-prompt', '')]
    if tools:
        parcel = Parcel()
        named, missing = map(set.union, *(named_paths(text) for text in texts))
        withheld = []
        for path in sorted({cwd, *named}):
            try:
                parcel.add(path)
            except Withheld:
                # Tasks name many places only to forbid them. If the run does reach for one, it moves here (Watched).
                # Not so for /tmp, whose names mean something else there.
                if path == cwd or path.parts[1:2] == ('tmp',):
                    raise Stay(f'{path} is not sent') from None
                withheld.append(str(path))
        for path in sorted(missing):
            parcel.result(path)
        parcel.check()
        job.trees = [(Path('/'), sorted(n[1:] for n in parcel.files), 'fs')]
        job.size = tree.size(Path('/'), job.trees[0][1])
        job.git = history.collect(parcel.repos, texts, secrets())
        job.cwd, job.paths = f'fs{cwd}', 'fs'
        job.back, job.unchanged = 'fs', parcel.before
        job.folders = [f'fs{path}' for path in sorted(parcel.folders)]
        job.sink = Watched(parcel, cwd)

        def move(text):
            for root, short in ((DEV, '~/dev'), (BRIEFS, '~/.dori/briefs')):
                text = re.sub(rf'(?:{re.escape(str(root))}|(?<![\w/]){short})(?![\w.-])', lambda _: f'{HERE}/fs{root}', text)
            return text
        messages = [move(m) for m in messages]
        stdin = move(stdin.decode(errors='surrogateescape')).encode(errors='surrogateescape')
        for name in ('--system-prompt', '--append-system-prompt'):
            if name in options:
                options[name] = move(options[name])
        about = NOTE.format(dev=DEV, here=HERE, withheld=WITHHELD.format(paths=', '.join(withheld)) if withheld else '')
        options['--append-system-prompt'] = '\n\n'.join(filter(None, (options.get('--append-system-prompt'), about)))
        # `find` needs a judging model that the gateway does not serve; omp refuses to start when it is named.
        options['--tools'] = ','.join(t for t in tools.split(',') if t != 'find')
        # The extension reports the tool calls; omp does not load one together with --no-tools.
        del options['--no-tools']
        options['--extension'] = f'{HERE}/watch.ts'
    if sessions:
        options['--session-dir'] = f'{HERE}/out'
        job.fetch, job.homeward = [('out', [b'.'], Path(sessions).absolute())], 'out'
    if not tools and options.get('--mode', 'text') == 'text':
        job.sink = Held()   # nothing is printed until the end, so a lost run can start again
    job.stdin = stdin
    job.argv = [f'{HERE}/../../omp/{job.omp}/omp', '-p']
    for name, value in options.items():
        if name not in ('-p', '--print'):
            job.argv += [name] if value is True else [name, value]
    job.argv += messages
    return job


def record(job):
    """The session record this run brought back, if it can be taken up here. One that cannot is removed: the run that
    begins again writes its own."""
    names = [job.fetch[0][2] / name for name in job.records] if job.fetch else []
    if len(names) == 1 and job.fetched:
        # Pictures are not in the record, only their hashes; the run here would go on without having seen them.
        pictures = set(re.findall(rb'blob:sha256:([0-9a-f]{64})', names[0].read_bytes()))
        if all((BLOBS / p.decode()).exists() for p in pictures):
            return names[0]
    for path in names:
        path.unlink(missing_ok=True)
        if path.with_suffix('').is_dir():
            shutil.rmtree(path.with_suffix(''))


def take_up(argv, moved):
    """Arguments that continue a session here instead of beginning it."""
    options, _ = parse(argv)
    options.pop('-p', options.pop('--print', None))
    return ['-p', *(part for name, value in options.items() for part in ([name] if value is True else [name, value])),
            '--resume', str(moved.record), GO_ON.format(why=moved)]


def run(job):
    code = send(job, tell=False)
    if isinstance(job.sink, Watched):
        if not job.sink.told:
            raise Stay('its tool calls were not reported')
        if job.sink.enough:
            raise Moved(job.sink.enough, record(job))
    if job.sink:
        sys.stdout.buffer.write(job.sink.answer + job.sink.rest if isinstance(job.sink, Watched) else job.sink.getvalue())
        sys.stdout.buffer.flush()
    return code


class Tunnel:
    """A port on the server's loopback that leads to the gateway here, for as long as this object is open."""

    def __init__(self, address):
        # `cat` ends with its input, so the tunnel cannot outlive this process however that ends.
        self.child = sp.Popen([*SSH, '-oExitOnForwardFailure=yes', '-R', f'0:127.0.0.1:{login.GATEWAY}', address, 'cat'],
                              stdin=sp.PIPE, stdout=sp.DEVNULL, stderr=sp.PIPE, start_new_session=True)
        for line in self.child.stderr:
            if match := re.match(rb'Allocated port (\d+) for remote forward', line):
                self.port = int(match[1])
                return
        raise ValueError(f'no way back from {address} (ssh exit {self.child.wait()})')

    def close(self):
        self.child.stdin.close()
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
            if isinstance(job.sink, Watched):
                job.sink.place = seat['dir']

            def here(text):
                return text.replace(HERE, seat['dir'])
            go['argv'] = [here(a) for a in go['argv']]
            go['stdin'] = login.encode(here(job.stdin.decode(errors='surrogateescape')).encode(errors='surrogateescape'))
            go['files'] = {'home/.omp/agent/models.yml': login.models(PROVIDERS, tunnel.port), 'watch.ts': WATCH.read_text(), 'needs': '',
                           **{f'bin/{name}': REPORT for name in ONLY_HERE}, 'bin/offload': IN_PLACE}
            go['env'] = {'OFFLOAD_NEEDS': f"{seat['dir']}/needs", 'PI_NATIVES_DIR': f"{seat['dir']}/../../omp/{job.omp}/natives"}
        job.before = before
        try:
            return run(job)
        except Unavailable as error:
            if 'is not installed' not in str(error) or not install(job.omp):
                raise
            return run(job)
    except Exception as error:   # whatever is wrong with sending it, it can still run here
        # In JSON mode a lost run may have printed events. The run here prints its own after them, as when omp tries
        # again by itself; readers take the last answer.
        note(f'runs here: {error or repr(error)}')
        if isinstance(error, Moved) and error.record:
            argv, stdin = take_up(argv, error), b''
    finally:
        if tunnel:
            tunnel.close()
        history.clean()   # nothing else would, after execv
    back = os.memfd_create('stdin')
    os.write(back, stdin)
    os.lseek(back, 0, os.SEEK_SET)
    if not (sys.stdin and sys.stdin.isatty()):
        os.dup2(back, 0)
    os.environ['OFFLOAD_LOCAL'] = '1'
    os.execv(WRAPPER, [str(WRAPPER), *argv])
