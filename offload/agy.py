"""Run agy so that builds and tests it starts go to a server. `agy-run task` and `review` keep agy in a sandbox without
network: for those a folder with the shims and a socket is made, and requests are served from outside the sandbox. No
path, shell or environment comes from a request.

Also imported, as a copy, by shim.py inside the sandbox: standard library and routing.py only at the top.
"""
import fcntl
import json
import os
from pathlib import Path
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

HERE = Path(__file__).resolve().parent


def newest():
    """This package through the link that ./install moves: an agy run can outlast the version it started with."""
    current = HERE.parent.parent / 'current'
    return current if (current / 'bin/offload').exists() else HERE.parent


def request(channel, args):
    with socket.socket(socket.AF_UNIX) as conn:
        conn.connect(str(channel))
        socket.send_fds(conn, [json.dumps(args).encode() + b'\n'], [1, 2])
        try:
            code = conn.recv(1)
            if not code:
                raise OSError('the agy test channel closed without a result')
        except OSError as error:
            # After send_fds the outside launcher owns the record, even if the reply is lost.
            print(f'offload: {error}', file=sys.stderr)
            return 125
        return code[0]


def workspace(conn, launcher):
    pid, uid, _ = struct.unpack('3i', conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if uid != os.getuid():
        raise ValueError('wrong account')
    cwd = Path(os.readlink(f'/proc/{pid}/cwd'))
    # agy-run starts the real CLI in the exact task or review folder. Check the ancestry too: another session must not
    # be able to borrow this channel.
    inside = False
    while pid > 1 and pid != launcher:
        proc = Path('/proc') / str(pid)
        if (proc / 'comm').read_text().strip() == 'agy':
            root = Path(os.readlink(proc / 'cwd'))
            inside = cwd.is_relative_to(root)
        pid = int((proc / 'stat').read_text().rsplit(')', 1)[1].split()[1])
    if pid != launcher or not inside:
        raise ValueError('not a workspace of this agy session')
    return root, cwd


def serve(conn, launcher, stop):
    from .routing import options, validate
    from .runlog import RunLog
    fds = []
    child = None
    with conn:
        try:
            conn.settimeout(10)
            data, fds, flags, _ = socket.recv_fds(conn, 32768, 2)
            if flags or len(fds) != 2 or not data.endswith(b'\n'):
                raise ValueError('invalid request')
            args = validate(json.loads(data))
            root, cwd = workspace(conn, launcher)
            # TERM when this thread ends, also with a killed process: then nobody waits for the result.
            child = subprocess.Popen(['setpriv', '--pdeathsig', 'TERM', newest() / 'bin/offload', 'run', *options(args), '--', *args], cwd=cwd,
                                     env=dict(os.environ, OFFLOAD_WORKSPACE=str(root), _OFFLOAD_SHIM='1'),
                                     stdin=subprocess.DEVNULL, stdout=fds[0], stderr=fds[1])
            try:
                while child.poll() is None:
                    if stop.is_set() or select.select([conn], [], [], .2)[0]:
                        return
                code = child.returncode
                conn.sendall(bytes([code if code >= 0 else 128 - code]))
            finally:
                if child.poll() is None:
                    child.terminate()
                    child.wait()
        except (OSError, ValueError) as error:
            if child is None and len(fds) == 2:
                RunLog('shim').finish(125)
            print(f'[offload] agy request failed: {error}', file=sys.stderr)
        finally:
            for fd in fds:
                os.close(fd)


def folder(share):
    """A new folder and the lock that shows its owner lives. Folders of runs that were killed are removed."""
    from .login import locked
    share /= 'offload-agy'   # nothing else is in there
    with locked('agy'):
        share.mkdir(exist_ok=True)
        for old in share.iterdir():
            lock = os.open(old, os.O_RDONLY)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                shutil.rmtree(old)
            except BlockingIOError:
                pass
            finally:
                os.close(lock)
        new = tempfile.mkdtemp(dir=share)
        lock = os.open(new, os.O_RDONLY)
        fcntl.flock(lock, fcntl.LOCK_EX)
    return new, lock


def main(argv, log):
    if Path(argv[0]).name != 'agy-run' or argv[1:2] not in (['task'], ['review']):
        os.environ['PATH'] = f"{newest() / 'shims'}:{os.environ['PATH']}"
        log.local('launcher')
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)   # Python ignores it, and that would be inherited
        try:
            os.execvp(argv[0], argv)
        except OSError as error:   # its name may be a value put in the wrong place
            raise ValueError(f'{error.strerror}: the program that was to be run') from None
    from .routing import SHIMS
    log.local('launcher', handoff=False)
    # agy's sandbox shows ~/.local/bin, but not links into other folders.
    place, lock = folder(Path.home() / '.local/bin')
    try:
        for file in ('shim.py', 'routing.py', 'agy.py', 'runlog.py'):
            shutil.copy(HERE / file, place)
        for name in SHIMS:
            (Path(place) / name).symlink_to('shim.py')
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(place + '/channel')
            listener.listen()
            listener.settimeout(.4)
            stop, workers = threading.Event(), []
            started = time.monotonic_ns()
            launcher = subprocess.Popen(argv, env=dict(os.environ, PATH=f"{place}:{os.environ['PATH']}"))

            def interrupt(sig, _):
                launcher.send_signal(sig)
                stop.set()
            for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                signal.signal(sig, interrupt)
            try:
                while launcher.poll() is None:
                    try:
                        conn, _ = listener.accept()
                    except TimeoutError:
                        continue
                    worker = threading.Thread(target=serve, args=(conn, launcher.pid, stop))
                    workers.append(worker)
                    worker.start()
                log.add('execute', time.monotonic_ns() - started)
                log.code = launcher.returncode if launcher.returncode >= 0 else 128 - launcher.returncode
                return log.code
            finally:
                stop.set()
                for worker in workers:
                    worker.join()
    finally:
        shutil.rmtree(place)
        os.close(lock)
