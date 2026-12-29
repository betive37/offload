"""One-shot model runs (`omp -p`). The program runs on a server; the logins and everything its tools read or run stay here.

The server's omp sends its model requests back through an SSH tunnel to the gateway here (login.py), and its tool calls
to a helper process here (tools.py). A run that does not fit goes on exactly as before, on this machine.
"""
import contextlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import subprocess as sp
import sys
import tempfile
import threading
import urllib.request

from . import login
from .config import MEMORY, SSH, servers, tools_here
from .job import Job, Lost, Unavailable, note, put, send
from .prepare import prepare_omp
from .tools import adopt, children

LOCAL = Path.home() / '.local/opt/omp-current/omp'
WRAPPER = Path.home() / '.local/opt/omp-run/omp'
HERE = Path(__file__).parent
PROVIDERS = ('anthropic/', 'openai-codex/')
FIRST_WORD = 'PI_STREAM_FIRST_EVENT_TIMEOUT_MS'
READING = {'read', 'grep', 'glob', 'find', 'bash'}
VALUES = {'--mode', '--model', '--tools', '--thinking', '--system-prompt', '--append-system-prompt', '--session-dir', '--cwd', '--max-time'}
WITHOUT = {'--no-skills', '--no-context-files', '--no-extensions', '--no-lsp', '--no-rules'}
SWITCHES = WITHOUT | {'-p', '--print', '--no-tools', '--no-title', '--no-session'}
JOB, ROOT = '\0job\0', '\0root\0'   # stand for the job's folder and the one of this tool there until they are known

NOTE = '''Your tools work on the machine {host} in the folder {cwd}; relative paths start there. What is said elsewhere about the
workstation and the current folder is about another machine, where only this program runs.'''
AGAIN = '''An earlier attempt at this task was cut off after it had run some commands. None of them is still running, but files
they made may be there.'''


class Stay(Exception):
    """This run belongs on this machine; the message says why."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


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
                raise Stay('value', f'{name} has no value')
            if name in options:
                raise Stay('duplicate', f'{name} is given twice')
            options[name] = value if equals else rest.pop(0)
        elif word in SWITCHES:
            options['-p' if word == '--print' else word] = True
        elif word.startswith(('-', '@')):
            raise Stay('argument', f'argument {len(argv) - len(rest)} is not one it knows')   # never what was written
        else:
            messages.append(word)
    if not options.get('--model', '').startswith(PROVIDERS):
        raise Stay('provider', 'the model is not one the gateway serves')
    if missing := sorted(WITHOUT - options.keys()):
        raise Stay(missing[0][5:].replace('-', '_'), f'without {missing[0]} it uses files of this machine')
    if '--no-session' not in options and '--session-dir' not in options:
        raise Stay('session', 'its session record belongs in the default folder')
    for name in ('--system-prompt', '--append-system-prompt'):
        if len(options.get(name, '')) < 4096 and os.path.exists(options.get(name, '')):
            raise Stay('prompt_file', f'{name} names a file')
    if '--no-tools' not in options:   # then settings and plugins add to the tools it names
        raise Stay('extra_tools', 'without --no-tools it has more tools than it names')
    if not set(filter(None, options.get('--tools', '').split(','))) <= READING:
        raise Stay('write_tools', 'its tools can change files')
    return options, messages


def words(options, messages):
    """The arguments again, -p first."""
    rest = [part for name, value in options.items() if name != '-p' for part in ([name] if value is True else [name, value])]
    return ['-p', *rest, *messages]


def add(options, text):
    options['--append-system-prompt'] = '\n\n'.join(filter(None, (options.get('--append-system-prompt'), text)))


def plan(argv, stdin):
    """(job, where its tools work or None), or Stay."""
    options, messages = parse(argv)
    job = Job('omp', MEMORY['omp'], 'omp', [], 'out')
    job.omp, job.limit, job.stdin = local_version(), 24 * 3600, stdin
    cwd = os.path.abspath(options.pop('--cwd', '.'))
    if not options.get('--tools'):
        cwd = None
    elif not tools_here():
        raise Stay('tools_off', 'runs with tools are turned off in servers.toml')
    else:
        if not os.path.isdir(cwd):
            raise Stay('cwd', 'its --cwd is not a folder')
        add(options, NOTE.format(host=os.uname().nodename, cwd=cwd))
        options.pop('--no-tools', None)   # omp loads no extension together with it
        options['--extension'] = f'{JOB}/remote.ts'
    if sessions := options.pop('--session-dir', None):
        options['--session-dir'] = f'{JOB}/out'
        job.fetch, job.into = ['.'], Path(sessions).absolute()
    if options.get('--mode', 'text') == 'text':
        job.sink = io.BytesIO()   # nothing is printed until the end, so a lost run can start again
    job.argv = [f'{ROOT}/omp/{job.omp}/omp', *words(options, messages)]
    return job, cwd


def give_up(channel):
    """Let go of the job on the server: a part of the run that is here has ended."""
    with contextlib.suppress(OSError):
        channel.child.stdin.close()


class Tools:
    """The helper that runs the tool calls. It ends with this process, however that ends, and ends what it started."""

    def __init__(self, cwd, model):
        self.word = secrets.token_urlsafe(32)
        # What it runs belongs where the omp of such a run is here (see the wrapper): in the slice with the memory limit.
        bus = Path(os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}', 'bus')
        scope = ['systemd-run', '--user', '--scope', '--quiet', '--collect', '--slice=batch-omp.slice', '--'] if bus.exists() else []
        self.child = sp.Popen([*scope, sys.executable, '-I', HERE / 'tools.py'], env={**os.environ, 'XDG_RUNTIME_DIR': str(bus.parent)}, stdin=sp.PIPE, stdout=sp.PIPE, start_new_session=True)
        setup = dict(cwd=cwd, model=model, word=self.word)
        self.child.stdin.write(json.dumps(setup).encode() + b'\n')
        self.child.stdin.flush()
        port, self.folder = self.child.stdout.readline().decode().split(maxsplit=1)
        self.port, self.closing = int(port), False

    def begun(self):
        """Has omp there replaced its tools by these?"""
        return Path(self.folder.strip(), 'begun').exists()

    def watch(self, channel):
        self.child.wait()
        if not self.closing:
            give_up(channel)

    def close(self):
        """Returns how many commands were run. Call it when no other child of this process is left."""
        self.closing = True
        with contextlib.suppress(BrokenPipeError):
            self.child.stdin.close()
        ran = self.child.stdout.read()
        if self.child.wait():   # it was killed: what it had started has come to us
            while kids := children():
                for pid in kids:
                    os.kill(pid, signal.SIGKILL)
                    os.waitpid(pid, 0)
            shutil.rmtree(self.folder.strip(), ignore_errors=True)
        return int(ran or 1)


class Tunnel:
    """Ports on the server's loopback that lead to ports here, for as long as this object is open."""

    def __init__(self, address, ports, channel):
        # `cat` ends with its input, so the tunnel cannot outlive this process however that ends.
        ways = [part for port in ports for part in ('-R', f'0:127.0.0.1:{port}')]
        self.child = sp.Popen([*SSH, '-oExitOnForwardFailure=yes', *ways, address, 'cat'],
                              stdin=sp.PIPE, stdout=sp.DEVNULL, stderr=sp.PIPE, start_new_session=True)
        self.there, self.closing = {}, False
        while len(self.there) < len(ports):
            line = self.child.stderr.readline()
            if match := re.match(rb'Allocated port (\d+) for remote forward to 127.0.0.1:(\d+)', line):
                self.there[int(match[2])] = int(match[1])
            elif not line:
                raise ValueError(f'no way back from {address} (ssh exit {self.child.wait()})')
        threading.Thread(target=self.watch, args=(channel,), daemon=True).start()

    def watch(self, channel):
        self.child.stderr.read()   # to its end
        if not self.closing:
            give_up(channel)

    def close(self):
        self.closing = True
        self.child.stdin.close()
        self.child.terminate()
        self.child.wait()


def gateway_answers():
    try:
        urllib.request.urlopen(f'http://127.0.0.1:{login.GATEWAY}/healthz', timeout=5).close()
    except OSError:
        raise Stay('gateway', 'the login gateway is not running') from None


def install(version):
    """After an omp update here, bring every server that runs models to it. One caller works, the others wait."""
    with login.locked('omp-install'):
        return [name for name, server in servers().items() if 'omp' in server['jobs'] and prepare_omp(name, version) == 0]


def compaction():
    """The one setting here that changes what a run does: when a long one is summed up."""
    config = Path(os.environ.get('PI_CODING_AGENT_DIR', ''), 'config.yml')
    found = config.is_file() and re.search(r'^compaction:\n(?:[ #].*\n)*', config.read_text(), re.M)
    return found[0] if found else ''


def main(argv, log):
    stdin = b'' if sys.stdin is None or sys.stdin.isatty() else sys.stdin.buffer.read()
    tunnel = tools = None
    try:
        job, cwd = plan(argv, stdin)
        gateway_answers()

        def before(channel, server, go):
            nonlocal tunnel
            tunnel = Tunnel(server['ssh'], [login.GATEWAY, *([tools.port] if tools else [])], channel)
            root = channel.seat['root']
            go['argv'] = [a.replace(JOB, channel.seat['dir']).replace(ROOT, root) for a in go['argv']]
            go['stdin'] = login.encode(job.stdin)
            # With tools, remote.ts sets this variable once omp's tools are replaced; before that no model answers.
            key = 'OFFLOAD_PASS' if tools else login.token()
            go['files'] = {'home/.omp/agent/models.yml': login.models(PROVIDERS, tunnel.there[login.GATEWAY], key)}
            if text := compaction():
                go['files']['home/.omp/agent/config.yml'] = text
            # PI_AUTO_QA: a tool omp adds, but not to a run with --no-tools, which is what this one was here.
            go['env'] = {'PI_NATIVES_DIR': f'{root}/omp/{job.omp}/natives', 'PI_AUTO_QA': '0',
                         'PI_STREAM_IDLE_TIMEOUT_MS': '1800000'}
            # A hard question can keep a model silent for longer than omp waits for its first word.
            if (wait := os.environ.get(FIRST_WORD, '')).isdigit():
                go['env'][FIRST_WORD] = wait
            if tools:
                threading.Thread(target=tools.watch, args=(channel,), daemon=True).start()
                go['files']['remote.ts'] = (HERE / 'remote.ts').read_text()
                go['env'] |= {'OFFLOAD_TOOLS': f'{tunnel.there[tools.port]} {tools.word} {login.token()}', 'OFFLOAD_CWD': cwd}
        job.before = before

        def run():
            code = send(job, log, tell=False)
            if tools and tools.child.poll() is not None:
                raise Stay('helper', 'the helper for its tools ended early')
            if tools and not tools.begun():
                raise Stay('extension', 'omp did not take the tools of offload there')
            if code == 137:
                raise Stay('killed', 'omp was killed there')
            if job.sink:
                put(sys.stdout.buffer, job.sink.getvalue())
            return code
        try:
            adopt(bool(cwd))
            tools = Tools(cwd, parse(argv)[0]['--model']) if cwd else None
            return run()
        except Unavailable as error:
            if 'is not installed' not in str(error):
                raise
            with log.timing('prepare'):
                if not install(job.omp):
                    raise
            return run()
    except Exception as error:   # whatever is wrong with sending it, it can still run here
        # In JSON mode a lost run may have printed events. The run here prints its own after them, as when omp tries
        # again by itself; readers take the last answer.
        note(f'runs here: {error or repr(error)}')
        reason = error.reason if isinstance(error, Stay) else {Unavailable: 'unavailable', Lost: 'lost'}.get(type(error), 'setup')
        if tunnel:
            tunnel, _ = None, tunnel.close()
        if tools:
            ran, tools = tools.close(), None   # before the run here begins
            if ran:
                options, messages = parse(argv)
                add(options, AGAIN)
                argv = words(options, messages)
    finally:
        if tunnel:
            tunnel.close()
        if tools:
            tools.close()
        adopt(False)   # not for the omp that takes our place below
    back = tempfile.TemporaryFile()
    back.write(stdin)
    back.seek(0)
    if not (sys.stdin and sys.stdin.isatty()):
        os.dup2(back.fileno(), 0)
    os.environ['OFFLOAD_LOCAL'] = '1'
    log.local(reason)
    os.execv(WRAPPER, [str(WRAPPER), *argv])
