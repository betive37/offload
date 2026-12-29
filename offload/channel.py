"""One job per SSH session. Reuse idle connections, never a busy session or a forwarding tunnel."""
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess as sp
from typing import Final

from .config import SSH

SLOTS: Final = 4


def _options(stack: contextlib.ExitStack, address: str) -> list[str]:
    """Reserve an idle master through cleanup, or use a fresh connection without waiting."""
    runtime = Path(os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}')
    pool = runtime / 'offload'
    identity = hashlib.sha256(os.fsencode(address)).hexdigest()[:20]
    try:
        if not runtime.is_absolute() or '%' in str(pool) or len(os.fsencode(pool)) + 23 + 17 >= 108:
            return []  # ssh also needs room for a temporary socket suffix
        if runtime.stat().st_uid != os.getuid() or runtime.stat().st_mode & 0o077:
            return []
        pool.mkdir(mode=0o700, exist_ok=True)
        if pool.is_symlink() or pool.stat().st_uid != os.getuid() or pool.stat().st_mode & 0o077:
            return []
        for index in range(SLOTS):
            path = pool / f'{identity}-{index}'
            lock = stack.enter_context(path.with_suffix('.lock').open('a'))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            return [f'-S{path}', '-oControlMaster=auto', '-oControlPersist=60']
    except OSError:
        return []  # no private writable runtime directory
    return []


FINAL = ('seat', 'files', 'reject')


class Channel:
    def __init__(self, name, server, request, script):
        self.name = name
        with contextlib.ExitStack() as stack:
            # Only independent run jobs can own a master. Helpers reap their descendants when the model ends.
            pooled = request['kind'] == 'run' and '_OFFLOAD_HELPER' not in os.environ
            options = _options(stack, server['ssh']) if pooled else []
            self.child = sp.Popen([*SSH, *options, server['ssh'], script], stdin=sp.PIPE, stdout=sp.PIPE,
                                  start_new_session=True)
            self.slot = stack.pop_all()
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

    def close(self) -> bool:
        """Give up the lease and wait for the server to confirm that the folder is gone."""
        with self.slot:
            with contextlib.suppress(BrokenPipeError):
                self.child.stdin.close()
            self.child.stdout.close()
            try:
                self.child.wait(timeout=12)
                return True
            except sp.TimeoutExpired:
                self.child.terminate()
                self.child.wait()
                return False
