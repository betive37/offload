"""One sender's observations. Also copied beside shim.py, so standard library only."""
import contextlib
import fcntl
import json
import os
from pathlib import Path
import secrets
import stat
import time

DAYS = 30
LIMIT = 2 << 20
KINDS = ('run', 'omp', 'agy', 'shim')
TARGETS = ('pending', 'local', 'chopin16', 'other')
REASONS = ('value', 'duplicate', 'argument', 'provider', 'skills', 'context_files', 'extensions', 'lsp',
           'rules', 'session', 'prompt_file', 'extra_tools', 'write_tools', 'tools_off', 'cwd', 'gateway',
           'unavailable', 'lost', 'helper', 'extension', 'killed', 'setup', 'launcher', 'passthrough')
STAGES = ('wait', 'send', 'prepare', 'execute', 'fetch')
WAITS = ('seat', 'memory', 'earlier')
STATES = ('start', 'progress', 'handoff', 'end', 'unknown')


def directory() -> Path:
    return Path.home() / '.local/state/offload/runs'


def append(line: bytes, first: bool) -> None:
    """A daily file; serialize the size decision with its append, not with the job."""
    day = int(time.time()) // 86400
    folder = directory()
    if first:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        for old in folder.glob('*.jsonl'):
            if old.stem.isdecimal() and int(old.stem) <= day - DAYS:
                with contextlib.suppress(OSError):
                    old.unlink()
    path = folder / f'{day}.jsonl'
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        info = os.fstat(fd)
        if stat.S_ISREG(info.st_mode) and info.st_size + len(line) <= LIMIT and len(line) < 4096:
            if os.write(fd, line) != len(line):
                # Still holding the append lock: discard only our partial line, not the next writer's.
                os.ftruncate(fd, info.st_size)
    finally:
        os.close(fd)


class RunLog:
    """Accumulates a single call; only the sender's main thread changes the attempt."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.id = secrets.token_hex(16) if os.environ.get('OFFLOAD_LOG') != '0' else ''
        self.at = int(time.time())
        self.attempt = self.seq = 0
        self.reset()

    def reset(self) -> None:
        self.attempt += 1
        self.target, self.reason = 'pending', None
        self.sent = 0
        self.times: dict[str, int] = {}
        self.code: int | None = None
        self.inflight = self.remote = False
        self.waiting: frozenset[str] = frozenset()
        self.since = time.monotonic_ns()
        self.record('start')

    def record(self, state: str, result: int | None = None) -> None:
        if not self.id:
            return
        self.seq += 1
        if (self.kind not in KINDS or self.target not in TARGETS or state not in STATES
                or self.reason is not None and self.reason not in REASONS):
            return
        row = dict(id=self.id, at=self.at, attempt=self.attempt, seq=self.seq, kind=self.kind,
                   target=self.target, state=state, bytes=self.sent)
        if self.reason:
            row['reason'] = self.reason
        for key, value in (('code', self.code), ('exit', result)):
            if type(value) is int and 0 <= value <= 255:
                row[key] = value
        row['ms'] = {k: self.times[k] // 1_000_000 for k in STAGES + WAITS if k in self.times}
        if self.waiting:
            row['waiting'] = [why for why in WAITS if why in self.waiting]
        # No free-form fields, including on the error path. Logging is never a CLI diagnostic.
        with contextlib.suppress(OSError, RuntimeError, ValueError):
            append(json.dumps(row, separators=(',', ':')).encode() + b'\n', self.seq == 1)

    def finish(self, result: int | None = None) -> None:
        self.record('unknown' if self.inflight else 'end', result)

    def another(self) -> None:
        if self.remote:
            self.finish()
            self.reset()

    def local(self, reason: str, *, handoff: bool = True) -> None:
        self.another()
        self.target, self.reason = 'local', reason
        self.record('handoff' if handoff else 'progress')

    def add(self, stage: str, elapsed: int) -> None:
        if type(elapsed) is int and 0 <= elapsed < 2**63:
            self.times[stage] = self.times.get(stage, 0) + elapsed

    @contextlib.contextmanager
    def timing(self, stage: str):
        start = time.monotonic_ns()
        try:
            yield
        finally:
            self.add(stage, time.monotonic_ns() - start)

    def waits(self, reasons: frozenset[str]) -> None:
        if reasons != self.waiting:
            now = time.monotonic_ns()
            for why in self.waiting:
                self.add(why, now - self.since)
            self.waiting, self.since = reasons, now
            if reasons:
                self.record('progress')

    def received(self, end: dict) -> None:
        self.inflight = False
        # Keep the CLI's synthetic 127 out of the command's own result.
        self.code = None if end.get('not_started') else end.get('code')
        for stage in ('prepare', 'execute'):
            if stage in end:
                self.add(stage, end[stage])
        self.record('progress')
