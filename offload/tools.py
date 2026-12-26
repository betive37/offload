"""Runs the tool calls of a model whose program is on a server: what it reads, searches and runs is all here.

A process of its own, on this machine's loopback, for one run. The first line of its stdin says who may ask; when stdin
closes, the run is over or its owner is gone: everything it started ends, and so does it. Standard library only.
"""
import base64
import contextlib
import ctypes
import hmac
import http.server
import json
import os
from pathlib import Path
import re
import select
import shutil
import signal
import socket
import subprocess as sp
import sys
import tempfile
import threading
import traceback

OMP = Path.home() / '.local/opt/omp-run/omp'   # the wrapper: it sets which settings omp uses; only a leading -p makes it wait
WHOLE = 20 << 20    # a larger file is read here, not sent
SHOWN = 40_000      # characters of a command's output, half from each end
# As in omp's own shell: a call starts in the same folder every time and takes over variables, functions and aliases
# from the call that ended last.
SHELL = '''. /proc/self/fd/{old} 2>/dev/null; cd -- "$2" || exit
trap '{{ declare -p; declare -f; alias; shopt -p; }} >/proc/self/fd/{new} 2>/dev/null' EXIT
eval "$1"'''
QUIET = dict(PAGER='cat', GIT_PAGER='cat', EDITOR='true', GIT_EDITOR='true', GIT_TERMINAL_PROMPT='0', TERM='dumb', NO_COLOR='1')


class Gone(Exception):
    """Nobody waits for this call any more."""


class Desk:
    def __init__(self, cwd, model, word, keys):
        self.cwd, self.model, self.word = cwd, model, word.encode()
        self.keys = re.compile('|'.join(map(re.escape, sorted(keys))) or '(?!)')
        self.folder = Path(tempfile.mkdtemp(prefix='offload-'))
        self.lock, self.live, self.over = threading.Lock(), set(), False
        self.state, self.ran = b'', 0
        self.heavy = threading.Semaphore(2)

    def hide(self, text):
        return self.keys.sub(lambda m: '*' * len(m[0]), text)

    def command(self, argv, conn, seconds, **options):
        """(exit code or None when time ran out, path of the output). Children it leaves behind live on until the end."""
        out, path = tempfile.mkstemp(dir=self.folder, suffix='.log')
        with self.lock:
            if self.over:
                raise Gone
            with os.fdopen(out) as file:
                child = sp.Popen(argv, cwd=self.cwd, stdin=sp.DEVNULL, stdout=file, stderr=sp.STDOUT, start_new_session=True, **options)
            self.live.add(child.pid)
        end = ctypes.CDLL(None).syscall(434, child.pid, 0)   # pidfd_open, which some builds of Python lack
        try:
            ready = select.select([end, conn], [], [], seconds)[0]
            if end not in ready:
                for sig in (signal.SIGTERM, signal.SIGKILL):
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(child.pid, sig)
                    select.select([end], [], [], 2)
                if ready:
                    raise Gone
                child.wait()
                return None, path
            return child.wait(), path
        finally:
            os.close(end)
            child.wait()
            with self.lock:
                self.live.discard(child.pid)

    def shown(self, path):
        with open(path, 'rb') as file:
            size = os.fstat(file.fileno()).st_size
            if size <= 8 * SHOWN:
                text = self.hide(file.read().decode(errors='replace'))
                if len(text) <= SHOWN:
                    return text
                first, last = text, text
            else:   # characters have up to four bytes
                first = self.hide(file.read(4 * SHOWN).decode(errors='replace'))
                file.seek(-4 * SHOWN, 2)
                last = self.hide(file.read().decode(errors='replace'))
        half = SHOWN // 2
        return f'{first[:half]}\n\n[... the middle is left out; all {size} bytes are in {path} ...]\n\n{last[-half:]}'

    def bash(self, args, conn):
        self.ran += 1
        seconds = 300 if args.get('timeout') is None else args['timeout']
        with tempfile.TemporaryFile(dir=self.folder) as old, tempfile.TemporaryFile(dir=self.folder) as new:
            old.write(self.state)
            old.flush()
            pair = old.fileno(), new.fileno()
            code, path = self.command(['bash', '-c', SHELL.format(old=pair[0], new=pair[1]), 'bash', args['command'], self.cwd], conn,
                                      min(seconds, 3600) or None, env={**os.environ, **QUIET}, pass_fds=pair)
            new.seek(0)
            self.state = new.read() or self.state
        text = self.shown(path).rstrip('\n') or '(no output)'
        if code is None:
            text += f'\n\n[stopped: it took longer than {seconds:g} seconds]'
        elif code:
            text += f'\n\n[exit code {code if code > 0 else 128 - code}]'
        return dict(content=[dict(type='text', text=text)], isError=code != 0)

    def read(self, args, conn):
        """The bytes of a file, for omp's own read tool there; everything else that tool can read is read here."""
        path = os.path.join(self.cwd, os.path.expanduser(args['path']))
        cut = len(path)   # a name may contain colons; the longest that exists counts
        while cut > 0 and not os.path.lexists(path[:cut]):
            cut = path.rfind(':', 0, cut)
        name = path[:cut] if cut > 0 else ''
        if not os.path.isfile(name) or os.path.getsize(name) > WHOLE:
            return self.native('read', args, conn)
        data = Path(name).read_bytes().decode('latin-1')   # every byte is a character
        return dict(name=os.path.normpath(name), rest=path[cut:], data=base64.b64encode(self.hide(data).encode('latin-1')).decode())

    def native(self, tool, args, conn):
        """One call of omp's own tool, in an omp that ends right after it."""
        answer = Path(tempfile.mkstemp(dir=self.folder, suffix='.json')[1])
        argv = [OMP, '--no-session', '-p', '--no-extensions', '--no-skills', '--no-rules', '--no-context-files', '--no-lsp', '--no-title',
                '--model', self.model, '--tools', 'read', '--extension', Path(__file__).with_name('native.ts'), 'x']
        with self.heavy:
            _, log = self.command(argv, conn, 120, env={**os.environ, 'OFFLOAD_CALL': json.dumps([tool, args, self.cwd, str(answer)])})
        if not answer.stat().st_size:
            raise RuntimeError(f'{tool} did not answer: {self.shown(log)[-2000:]}')
        return json.loads(self.hide(answer.read_text()))

    def grep(self, args, conn):
        return self.native('grep', args, conn)

    def glob(self, args, conn):
        return self.native('glob', args, conn)

    def find(self, args, conn):
        argv = [OMP, 'find', '-q', *(f'--keyword={word}' for word in args.get('grep_keywords', [])), '--', args['query'], *filter(None, [args.get('path')])]
        code, path = self.command(argv, conn, 300)
        return dict(content=[dict(type='text', text=self.shown(path) or 'No results')], isError=code != 0)

    def orphans(self, final=False):
        """Reap what ended of the processes left behind, which come to us; at the end, end them all."""
        with self.lock:
            self.over |= final
            while kids := children():
                for pid in kids:
                    with contextlib.suppress(ProcessLookupError, ChildProcessError):   # its own thread was faster
                        if final:
                            os.kill(pid, signal.SIGKILL)
                        if final or pid not in self.live:
                            os.waitpid(pid, 0 if final else os.WNOHANG)
                if not final:
                    return


def children():
    found = []
    for task in Path('/proc/self/task').iterdir():
        with contextlib.suppress(OSError):   # a thread that just ended hands its children on
            found += map(int, (task / 'children').read_text().split())
    return found


def serve(desk):
    class Call(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            if not hmac.compare_digest(self.headers.get('x-word', '').encode(), desk.word):
                return self.send_error(403)
            tool, args = json.loads(self.rfile.read(int(self.headers['content-length'])))
            try:
                if tool not in ('read', 'grep', 'glob', 'find', 'bash'):
                    raise ValueError(f'no tool {tool}')
                answer = getattr(desk, tool)(args, self.connection)
            except Gone:
                return
            except Exception as error:
                answer = dict(content=[dict(type='text', text=desk.hide(f'{type(error).__name__}: {error}'))], isError=True)
            data = json.dumps(answer).encode()
            self.send_response(200)
            self.send_header('content-length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_):
            pass
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Call)
    server.handle_error = lambda *_: None   # the other side went away
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server.server_port


def main():
    desk = Desk(**json.loads(sys.stdin.buffer.readline()))
    # PR_SET_CHILD_SUBREAPER: what a command leaves behind comes to us and not to init.
    if ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) != 0:
        raise RuntimeError('cannot supervise detached processes')
    wake, woken = socket.socketpair()
    woken.setblocking(False)
    signal.signal(signal.SIGCHLD, lambda *_: None)
    signal.set_wakeup_fd(woken.fileno(), warn_on_full_buffer=False)
    try:
        print(serve(desk), flush=True)
        while 0 not in select.select([0, wake], [], [])[0]:
            wake.recv(4096)
            desk.orphans()
    except Exception:
        traceback.print_exc()
    finally:
        desk.orphans(final=True)
        shutil.rmtree(desk.folder, ignore_errors=True)
        with contextlib.suppress(BrokenPipeError):
            os.write(1, b'%d' % desk.ran)
        os._exit(0)   # not waiting for threads whose caller is gone


if __name__ == '__main__':
    main()
