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
import select
import shutil
import signal
import socket
import subprocess as sp
import sys
import tempfile
import threading
import time
import traceback

OMP = Path.home() / '.local/opt/omp-run/omp'   # the wrapper: it sets which settings omp uses; only a leading -p makes it wait
WHOLE = 4 << 20     # a larger file is read here, not sent
SHOWN = 40_000      # bytes of a command's output, half from each end; omp cuts at 50 KB
# As in omp's own shell: a call starts in the same folder every time and takes over variables, functions and aliases
# from the call that ended last.
SHELL = '''shopt -s expand_aliases; . /proc/self/fd/{old} 2>/dev/null; cd -- "$2" || exit
trap '{{ declare -p; declare -f; declare -Fx; alias; shopt -p; }} >/proc/self/fd/{new} 2>/dev/null' EXIT
eval "$1"'''
QUIET = dict(PAGER='cat', GIT_PAGER='cat', EDITOR='true', GIT_EDITOR='true', GIT_TERMINAL_PROMPT='0', TERM='dumb', NO_COLOR='1')


def adopt(yes):
    """PR_SET_CHILD_SUBREAPER: what a child leaves behind comes to this process and not to init."""
    if ctypes.CDLL(None).prctl(36, int(yes), 0, 0, 0) != 0:
        raise RuntimeError('cannot supervise detached processes')


def children():
    found = []
    for task in Path('/proc/self/task').iterdir():
        with contextlib.suppress(OSError):   # a thread that just ended hands its children on
            found += map(int, (task / 'children').read_text().split())
    return found


class Gone(Exception):
    """Nobody waits for this call any more."""


class Desk:
    def __init__(self, cwd, model, word, keys):
        self.cwd, self.model, self.word = cwd, model, word.encode()
        self.keys = [os.fsencode(key) for key in keys]   # longest first
        self.folder = Path(tempfile.mkdtemp(prefix='offload-'))
        self.lock, self.live, self.over = threading.Lock(), set(), False
        self.state, self.ran = b'', 0
        self.heavy = threading.Semaphore(2)

    def hide(self, data):
        """The same bytes, with stars for the keys of this account."""
        for key in self.keys:
            if key in data:
                data = data.replace(key, b'*' * len(key))
        return data

    def hidden(self, value):
        """The same for the strings in an answer of omp's own tools, where a long line may have been cut inside a key."""
        if isinstance(value, str):
            value = self.hide(value.encode(errors='surrogatepass'))
            for key in self.keys if b'...' in value else ():
                for n in range(len(key) - 1, 7, -1):
                    for part, stars in (key[:n] + b'...', b'*' * n + b'...'), (b'...' + key[-n:], b'...' + b'*' * n):
                        value = value.replace(part, stars)
            return value.decode(errors='surrogatepass')
        if isinstance(value, list):
            return [self.hidden(v) for v in value]
        return {k: self.hidden(v) for k, v in value.items()} if isinstance(value, dict) else value

    def file(self):
        """One without a name: what is in it may hold keys, and it is gone with this process."""
        return tempfile.TemporaryFile(dir=self.folder)

    def command(self, argv, conn, seconds, **options):
        """(exit code or None when time ran out, its output as a file). Children it leaves behind live on until the end."""
        out = self.file()
        with self.lock:
            if self.over:
                raise Gone
            child = sp.Popen(argv, cwd=self.cwd, stdin=sp.DEVNULL, stdout=out, stderr=sp.STDOUT, start_new_session=True, **options)
            self.live.add(child.pid)
        end = ctypes.CDLL(None).syscall(434, child.pid, 0)   # pidfd_open, which some builds of Python lack
        try:
            ready = select.select([end, conn], [], [], seconds)[0]
            if end not in ready:
                self.stop(child)
                if ready:
                    raise Gone
                return None, out
            return child.wait(), out
        finally:
            os.close(end)
            child.wait()
            with self.lock:
                self.live.discard(child.pid)

    def stop(self, child):
        """End the command and all it started that is still in its process group: two seconds to end by itself, then by force."""
        with contextlib.suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGTERM)
            for _ in range(40):
                time.sleep(.05)
                child.poll()   # a zombie would keep the group
                os.killpg(child.pid, 0)
            os.killpg(child.pid, signal.SIGKILL)

    def shown(self, out):
        """Its text; when it is long the two ends of it, and the path of a file with all of it."""
        out.seek(0)
        head = out.read(8 * SHOWN)
        rest = out.read(8 * SHOWN)
        text = self.hide(head + rest).decode(errors='replace')
        if len(text.encode()) <= SHOWN and not out.read(1):
            return text
        longest = len(self.keys[0]) if self.keys else 0
        size, tail = 0, b''
        out.seek(0)
        with tempfile.NamedTemporaryFile(dir=self.folder, suffix='.log', delete=False) as file:
            while data := out.read(1 << 20):
                size += len(data)
                tail = self.hide(tail + data)   # a key may lie where two pieces meet
                cut = max(0, len(tail) - max(longest, 4 * SHOWN))
                file.write(tail[:cut])
                tail = tail[cut:]
            file.write(tail)
        half = SHOWN // 2
        first = text.encode()[:half].decode(errors='ignore')
        last = tail.decode(errors='replace').encode()[-half:].decode(errors='ignore')
        return f'{first}\n\n[... the middle is left out; all {size} bytes are in {file.name} ...]\n\n{last}'

    def bash(self, args, conn):
        self.ran += 1
        seconds = 300 if args.get('timeout') is None else args['timeout']
        limit = min(max(seconds, 1), 3600) if seconds else None   # as omp's own
        with self.file() as old, self.file() as new:
            old.write(self.state)
            old.flush()
            pair = old.fileno(), new.fileno()
            code, out = self.command(['bash', '-c', SHELL.format(old=pair[0], new=pair[1]), 'bash', args['command'], self.cwd], conn,
                                     limit, env={**os.environ, **QUIET}, pass_fds=pair)
            new.seek(0)
            self.state = new.read() or self.state
        with out:
            text = self.shown(out).rstrip('\n') or '(no output, exit code 0)' * (code == 0) or '(no output)'
        if code is None:
            text += f'\n\n[stopped: it took longer than {limit:g} seconds]'
        elif code:
            text += f'\n\n[exit code {code if code > 0 else 128 - code}]'
        return dict(content=[dict(type='text', text=text)], isError=code != 0)

    def read(self, args, conn):
        """The bytes of a text file, for omp's own read tool there. Whatever else that tool can read (pictures, databases,
        folders, addresses) is read here, where all that belongs to it is."""
        path = os.path.join(self.cwd, os.path.expanduser(args['path']))
        cut = len(path)   # a name may contain colons; the longest that exists counts
        while cut > 0 and not os.path.lexists(path[:cut]):
            cut = path.rfind(':', 0, cut)
        name = path[:cut] if cut > 0 else ''
        data = Path(name).read_bytes() if os.path.isfile(name) and os.path.getsize(name) <= WHOLE else b'\0'
        if b'\0' in data:
            return self.native('read', args, conn)
        return dict(name=os.path.normpath(name), rest=path[cut:], data=base64.b64encode(self.hide(data)).decode())

    def native(self, tool, args, conn):
        """One call of omp's own tool, in an omp that ends right after it."""
        argv = [OMP, '--no-session', '-p', '--no-extensions', '--no-skills', '--no-rules', '--no-context-files', '--no-lsp', '--no-title',
                '--model', self.model, '--tools', 'read', '--extension', Path(__file__).with_name('native.ts'), 'x']
        with self.heavy, self.file() as answer:
            call = json.dumps([tool, args, self.cwd, answer.fileno()])
            _, log = self.command(argv, conn, 120, env={**os.environ, 'OFFLOAD_CALL': call}, pass_fds=[answer.fileno()])
            answer.seek(0)
            text = answer.read()
        with log:
            if not text:
                raise RuntimeError(f'{tool} did not answer: {self.shown(log)[-2000:]}')
        return self.hidden(json.loads(text))

    def grep(self, args, conn):
        return self.native('grep', args, conn)

    def glob(self, args, conn):
        return self.native('glob', args, conn)

    def find(self, args, conn):
        argv = [OMP, 'find', '-q', *(f'--keyword={word}' for word in args.get('grep_keywords', [])), '--', args['query'], *filter(None, [args.get('path')])]
        code, out = self.command(argv, conn, 300)
        with out:
            return dict(content=[dict(type='text', text=self.shown(out) or 'No results')], isError=code != 0)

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
                answer = dict(content=[dict(type='text', text=desk.hidden(f'{type(error).__name__}: {error}'))], isError=True)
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
    adopt(True)
    wake, woken = socket.socketpair()
    woken.setblocking(False)
    signal.signal(signal.SIGCHLD, lambda *_: None)
    signal.set_wakeup_fd(woken.fileno(), warn_on_full_buffer=False)
    try:
        print(serve(desk), desk.folder, flush=True)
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
