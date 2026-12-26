"""Runs on the server, one process per job, over one SSH channel. Its stdin is the job's lease: when the sender goes
away the channel closes, and this process stops the job and removes its folder.

Sent after rules.py in the same source text. The working directory is the server's offload folder.
"""
import base64
import contextlib
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

ROOT = Path.cwd()
JOBS, QUEUE, CACHE = ROOT / 'j', ROOT / 'queue', ROOT / 'cache'
SILENT = 300  # the sender writes every 20 seconds; this long without a byte means the line is dead
SIGNALS = (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)
FETCH = ['-fsSL', '--retry', '5', '--connect-timeout', '20', '--speed-limit', '50000', '--speed-time', '20']  # a stalled download starts again
CHILDREN = Path('/proc/thread-self/children')


class TimeLimit(Exception):
    pass


def say(**message):
    os.write(1, b'offload ' + json.dumps(message).encode() + b'\n')


def note(*text):
    print('[offload]', *text, file=sys.stderr, flush=True)


class Lease:
    def __init__(self):
        self.last = time.monotonic()
        self.deadline = None
        self.partial = bytearray()
        self.inbox = []

    def wait(self, seconds, *wake):
        """Sleep until something happens. Raises SystemExit when the sender is gone."""
        now = time.monotonic()
        if self.deadline is not None and now >= self.deadline:
            raise TimeLimit
        ends = [now + seconds, self.last + SILENT] + ([self.deadline] if self.deadline is not None else [])
        ready, _, _ = select.select([0, *wake], [], [], max(0, min(ends) - now))
        if 0 in ready:
            data = os.read(0, 1 << 20)
            if not data:
                raise SystemExit(130)
            self.last = time.monotonic()
            self.partial += data
            if b'\n' in data:
                *lines, rest = bytes(self.partial).split(b'\n')
                self.partial = bytearray(rest)
                self.inbox += [json.loads(line) for line in lines if line != b'.']
        elif time.monotonic() - self.last >= SILENT:
            note('no sign of the sender for', SILENT, 'seconds')
            raise SystemExit(130)
        for stream in wake:
            if stream in ready:
                stream.recv(4096)

    def message(self):
        while not self.inbox:
            self.wait(SILENT)
        return self.inbox.pop(0)


@contextlib.contextmanager
def state():
    with (ROOT / 'state.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def hold(path, mode='a'):
    """Lock a job or ticket. None when its owner is alive: the kernel drops the lock with the owner."""
    lock = path.open(mode)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return lock
    except BlockingIOError:
        lock.close()


def jobs(given_up=()):
    """Under state(). Jobs holding a seat, and (folder, lock) of those whose supervisor died."""
    running, dead = [], []
    for job in sorted(JOBS.iterdir()):
        if job in given_up:
            continue
        try:
            lock = hold(job / 'lock', 'r+')
        except FileNotFoundError:   # its owner is just removing it, or died doing so
            with contextlib.suppress(OSError):
                job.rmdir()
            continue
        if lock:
            dead.append((job, lock))
        with contextlib.suppress(OSError, ValueError):
            running.append({**json.loads((job / 'job.json').read_text()), 'id': job.name})
    return running, dead


def waiting(number):
    """Under state(). Kinds of the live waiters before this ticket, oldest first."""
    kinds = []
    for path in sorted(QUEUE.iterdir()):
        ticket, _, kind = path.name.partition('-')
        if int(ticket) >= number:
            break
        lock = hold(path)
        if lock:
            path.unlink()
            lock.close()
        else:
            kinds.append(kind)
    return kinds


def memory():
    """(total, available) in MB, within the container's own limit when it has one."""
    info = {k: int(v.split()[0]) << 10 for k, v in (line.split(':') for line in Path('/proc/meminfo').read_text().splitlines())}
    total, free = info['MemTotal'], info['MemAvailable']
    for base, limit, used, cache in (('/sys/fs/cgroup', 'memory.max', 'memory.current', 'inactive_file'),
                                     ('/sys/fs/cgroup/memory', 'memory.limit_in_bytes', 'memory.usage_in_bytes', 'total_inactive_file')):
        try:
            cap = int((Path(base) / limit).read_text())
            stat = dict(line.split() for line in (Path(base) / 'memory.stat').read_text().splitlines())
            free = min(free, cap - int((Path(base) / used).read_text()) + int(stat[cache]))
            total = min(total, cap)
        except (OSError, ValueError, KeyError):
            pass  # no such controller here, or 'max'
    return total >> 20, max(free, 0) >> 20


def used(running):
    """MB the running jobs already hold, each at most what it reserved."""
    held = dict.fromkeys((r['id'] for r in running), 0)
    for pid, job in marked():
        if job in held:
            with contextlib.suppress(OSError, ValueError):
                status = dict(line.split(':', 1) for line in Path(f'/proc/{pid}/status').read_text().splitlines())
                held[job] += sum(int(status.get(k, '0').split()[0]) for k in ('RssAnon', 'RssShmem')) >> 10
    return sum(min(r['mem'], held[r['id']]) for r in running)


def marked():
    """(pid, job) of every process that carries a job's mark, wherever it was re-parented to."""
    for proc in Path('/proc').iterdir():
        if proc.name.isdigit():
            try:
                for item in (proc / 'environ').read_bytes().split(b'\0'):
                    if item.startswith(b'OFFLOAD_JOB='):
                        yield int(proc.name), item[12:].decode()
                        break
            except OSError:
                pass


def disk():
    stat = os.statvfs(ROOT)
    return stat.f_bavail * stat.f_frsize >> 20


def missing(req):
    if not (ROOT / 'env' / req['env'] / 'ready.json').is_file():
        return 'its tools are not prepared'
    if req.get('omp') and not (ROOT / 'omp' / req['omp'] / 'ready').is_file():
        return f"omp {req['omp']} is not installed"


def seat(req, lease):
    """Queue until the job may start. Returns its folder and the held lock, or None when this server cannot take it."""
    ticket = lock = told = None
    given_up = set()   # left by dead jobs and impossible to remove
    try:
        with state():
            last = max([int(p.name.partition('-')[0]) for p in QUEUE.iterdir()], default=0)
            ticket = QUEUE / f"{last + 1:012d}-{req['kind']}"
            lock = hold(ticket)
        while True:
            with state():
                running, dead = jobs(given_up)
                ahead = waiting(last + 1)
                verdict, why = 'reject', missing(req)
                if not why:
                    total, free = memory()
                    ask = [(r['kind'], r['mem']) for r in running]
                    verdict, why = admit(req['server'], req, disk(), total, free, ask, ahead)
                    if why.startswith('memory') and verdict == 'wait':  # a closer look, only for the one whose turn it is
                        verdict, why = admit(req['server'], req, disk(), total, free + used(running), ask, ahead)
                if verdict == 'seat':
                    # Keep room for test sockets under TMPDIR (107 bytes on Linux).
                    job = Path(tempfile.mkdtemp(prefix='', dir=JOBS))
                    held = hold(job / 'lock')
                    keep = {k: req.get(k) for k in ('kind', 'mem', 'env', 'omp', 'git', 'what')}
                    (job / 'job.json').write_text(json.dumps(keep))
                    return job, held
            for job, old in dead:
                sweep(job, lease.wait)
                old.close()
                given_up.add(job)
            if verdict == 'reject':
                say(state='reject', why=why)
                return None
            if dead:
                lease.wait(0)
                continue
            if why.partition(':')[0] != told:
                told = why.partition(':')[0]
                say(state='wait', why=why)
            lease.wait(1)
    finally:
        if lock:
            ticket.unlink(missing_ok=True)
            lock.close()


def sweep(job, pause=time.sleep):
    """Finish the job of a supervisor that was killed or lost to a reboot. The caller holds its lock."""
    while pids := [pid for pid, name in marked() if name == job.name]:
        for pid in pids:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        pause(.05)
    clean(job)


def clean(job):
    """Remove a job folder; what identifies it goes last, so an interrupted removal is finished by the next job."""
    try:
        info = json.loads((job / 'job.json').read_text())
    except (OSError, ValueError):
        info = {}
    try:
        if info.get('git'):
            drop_refs(info, job)
        # Tests can leave read-only trees. GNU chmod -R does not follow nested links.
        subprocess.run(['chmod', '-R', 'u+rwX', '--', job], check=True)
        for path in sorted(job.iterdir(), key=lambda p: ('job.json', 'lock').index(p.name) if p.name in ('job.json', 'lock') else -1):
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
        job.rmdir()
    except (OSError, subprocess.CalledProcessError) as error:
        note('could not remove', job, error)


def git(repo, *args, **kwargs):
    tool = ROOT / 'env' / kwargs.pop('env') / '.pixi/envs/default/bin/git'
    return subprocess.run([tool, *args], cwd=repo, check=True, stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, **kwargs).stdout.decode(errors='surrogateescape')


def drop_refs(info, job):
    for key in info['git']:
        repo = CACHE / 'git' / key
        if not (repo / 'HEAD').is_file():
            continue   # stopped before it was made
        for ref in git(repo, 'for-each-ref', '--format=%(refname)', f'refs/offload/{job.name}/', env=info['env']).split():
            git(repo, 'update-ref', '-d', ref, env=info['env'])


def checkout(job, env, repo):
    """Give the copied tree its history, HEAD and index, so that git status, diff and log answer as they did at home."""
    tree = job / repo['path']
    git(tree, 'init', '-q', env=env)
    (tree / '.git/objects/info/alternates').write_text(f"{CACHE / 'git' / repo['key']}/objects\n")
    for name, commit in repo['refs'].items():
        git(tree, 'update-ref', name, commit, env=env)
    if repo['branch']:
        git(tree, 'symbolic-ref', 'HEAD', repo['branch'], env=env)
    else:
        git(tree, 'update-ref', '--no-deref', 'HEAD', repo['head'], env=env)
    git(tree, 'read-tree', repo['index'], env=env)
    git(tree, 'status', '--porcelain', env=env)  # refreshes the index's file times


def environment(job, req):
    home, tmp = job / 'home', job / 't'
    cargo = home / '.cargo'
    for folder in (cargo, home / '.config', home / '.cache', tmp):
        folder.mkdir(parents=True)
    cache = CACHE / 'cargo'
    for name in ('registry', 'git'):
        (cache / name).mkdir(parents=True, exist_ok=True)
    # Cargo locks its downloads via files in CARGO_HOME, not in registry/ or git/.
    for name in ('registry', 'git', '.package-cache', '.package-cache-mutate', '.global-cache'):
        (cargo / name).symlink_to(cache / name)
    tools = ROOT / 'env' / req['env'] / '.pixi/envs/default'
    env = json.loads((ROOT / 'env' / req['env'] / 'env.json').read_text())
    env.update(OFFLOAD_JOB=job.name, LANG='C.UTF-8', HOME=home, TMPDIR=tmp,
               TZDIR=tools / 'share/zoneinfo', PYTHONTZPATH=tools / 'share/zoneinfo',
               XDG_CONFIG_HOME=home / '.config', XDG_CACHE_HOME=home / '.cache',
               CARGO_HOME=cargo, CARGO_BUILD_JOBS='4', CARGO_PROFILE_TEST_DEBUG='0', CARGO_PROFILE_DEV_DEBUG='0',
               CARGO_INCREMENTAL='0', RUST_TEST_THREADS='4', OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1',
               CUDA_VISIBLE_DEVICES='', NVIDIA_VISIBLE_DEVICES='void',
               VK_DRIVER_FILES='/dev/null', VK_ICD_FILENAMES='/dev/null', OCL_ICD_VENDORS='/dev/null',
               GIT_AUTHOR_NAME='offload', GIT_COMMITTER_NAME='offload',
               GIT_AUTHOR_EMAIL='offload@localhost', GIT_COMMITTER_EMAIL='offload@localhost',
               npm_config_cache=CACHE / 'npm', npm_config_prefix=home / '.npm', BUN_INSTALL_CACHE_DIR=CACHE / 'bun',
               PYTHONDONTWRITEBYTECODE='1', PIP_CACHE_DIR=CACHE / 'pip', PIP_REQUIRE_VIRTUALENV='1')
    return {k: str(v) for k, v in env.items()}


def reap_adopted(foreground=None):
    # Linux re-parents orphaned grandchildren here, including servers that call setsid(). Only our own unreaped
    # children can appear in this file.
    while children := CHILDREN.read_text().split():
        for pid in map(int, children):
            if pid == foreground:
                continue
            if foreground is not None:
                os.waitpid(pid, os.WNOHANG)
            else:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
        if foreground is not None:
            return


def run(command, cwd, env, lease, stdin=None, stdout=None):
    lease.wait(0)
    # When memory really runs out the kernel should take this job, not the experiment next to it.
    score = Path('/proc/self/oom_score_adj')
    before = score.read_text()
    score.write_text('1000')
    try:
        child = subprocess.Popen(command, cwd=cwd, env=env, start_new_session=True,
                                 stdin=stdin or subprocess.DEVNULL, stdout=stdout, umask=0o022)
    except FileNotFoundError as error:
        note(error.strerror + ':', error.filename)
        return 127
    finally:
        score.write_text(before)
    try:
        # A restarted service may check its old PID immediately. Wake on SIGCHLD so adopted zombies don't look like
        # live owners until a poll.
        reader, writer = socket.socketpair()
        with reader, writer:
            writer.setblocking(False)
            handler = signal.signal(signal.SIGCHLD, lambda *_: None)
            old_fd = signal.set_wakeup_fd(writer.fileno(), warn_on_full_buffer=False)
            try:
                while child.poll() is None:
                    reap_adopted(child.pid)
                    lease.wait(SILENT, reader)
                    if any('stop' in message for message in lease.inbox):   # the sender has seen enough
                        return 143
            except TimeLimit:
                note('time limit reached')
                return 124
            finally:
                signal.set_wakeup_fd(old_fd)
                signal.signal(signal.SIGCHLD, handler)
        return child.returncode if child.returncode >= 0 else 128 - child.returncode
    finally:
        # A second interrupt must not cut the TERM -> KILL -> reap sequence short.
        previous = signal.pthread_sigmask(signal.SIG_BLOCK, SIGNALS)
        try:
            os.killpg(child.pid, signal.SIGTERM)
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        finally:
            child.wait()
            reap_adopted()
            signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def execute(job, req, go, lease):
    cwd = job / go['cwd']
    if not cwd.resolve().is_relative_to(job):
        raise ValueError('unsafe working directory')
    for folder in (cwd, *(job / f for f in go['folders'])):
        folder.mkdir(parents=True, exist_ok=True)
    env = environment(job, req)
    env.update(go.get('env', {}))
    env['PATH'] = f"{job}/bin:{env['PATH']}"
    for name, text in go.get('files', {}).items():
        path = job / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        if name.startswith('bin/'):
            path.chmod(0o700)
    for repo in go.get('git', ()):
        checkout(job, req['env'], repo)
    lease.deadline = time.monotonic() + go['limit']
    argv = go['argv']
    if go.get('install') and (cwd / 'package.json').is_file():
        package = json.loads((cwd / 'package.json').read_text())
        if argv[0] == 'npm':
            locked = any((cwd / name).is_file() for name in ('package-lock.json', 'npm-shrinkwrap.json'))
            install = ['npm', 'ci' if locked else 'install', '--no-audit', '--no-fund']
        else:
            locked = any((cwd / name).is_file() for name in ('bun.lock', 'bun.lockb'))
            install = ['bun', 'install'] + (['--frozen-lockfile'] if locked else [])
        if locked or any(package.get(k) for k in ('dependencies', 'devDependencies', 'optionalDependencies', 'workspaces')):
            if code := run(install, cwd, env, lease, stdout=sys.stderr):
                return code
    # subprocess looks a bare name up in our own PATH, not in the job's.
    program = shutil.which(argv[0], path=env['PATH']) if '/' not in argv[0] else argv[0]
    with tempfile.TemporaryFile(dir=job) as stdin:
        stdin.write(base64.b64decode(go.get('stdin', '')))
        stdin.seek(0)
        return run([program or argv[0], *argv[1:]], cwd, env, lease, stdin=stdin)


def made(top, since, env):
    """Files below this folder that are new, by path. None when they are too many to bring back. In a Git tree what Git
    ignores is left out, elsewhere caches that say they are."""
    found, size = [], 0
    for folder, inner, files in os.walk(top):
        if '.git' in inner or '.git' in files:
            inner.clear()
            try:
                files = git(folder, 'ls-files', '-z', '--others', '--modified', '--exclude-standard', env=env).split('\0')[:-1]
                ignored = git(folder, 'ls-files', '-z', '--others', '--ignored', '--directory', '--exclude-standard', env=env).split('\0')[:-1]
                ignored = [n for n in ignored if Path(folder, n).lstat().st_ctime_ns > since]
                if ignored:
                    note('ignored by Git and not brought back from', folder + ':', *ignored[:20])
            except subprocess.CalledProcessError:
                note('not a working Git tree, nothing is brought back from it:', folder)
                continue
        elif 'CACHEDIR.TAG' in files:
            inner.clear()
            continue
        for name in files:
            path = Path(folder, name)
            if not os.path.lexists(path):
                continue   # deleted, which `--modified` lists too
            stat = path.lstat()
            if stat.st_ctime_ns > since and path.is_file() and not path.is_symlink():
                found.append(path)
                size += stat.st_size
                if len(found) > 5000 or size > 200 << 20:
                    return None
    return found


def homeward(job, paths):
    """Text written here names files by their path here; put the sender's paths back."""
    here = f'{job}/fs/'.encode()
    for path in paths:
        data = path.read_bytes()
        if here in data:
            with contextlib.suppress(UnicodeDecodeError):
                data.decode()
                path.write_bytes(data.replace(here, b'/'))


def results(job, req, go):
    """After the command: what it left to bring back. Trouble here does not change the command's exit code."""
    if go.get('homeward'):
        homeward(job, [p for p in (job / go['homeward']).rglob('*') if p.is_file() and not p.is_symlink()])
    records = {'records': sorted(p.name for p in (job / go['homeward']).glob('*.jsonl'))} if go.get('homeward') else {}
    if not go.get('back'):
        return records
    try:
        new = made(job / go['back'], (job / 'start').stat().st_ctime_ns, req['env'])
        homeward(job, new or [])
        lost = sorted(p.name for p in (job / 'home').iterdir() if not p.name.startswith('.'))
        if lost:
            note('written to the home folder there and not brought back:', *lost[:20])
        return {**records, 'made': new and [str(p.relative_to(job / go['back'])) for p in new]}
    except OSError as error:
        note(error)
        return {**records, 'made': None}


def job_main(req):
    lease = Lease()
    found = seat(req, lease)
    if not found:
        return 0
    job, held = found
    kept = False
    try:
        for key in req['git']:  # again is harmless
            (CACHE / 'git').mkdir(exist_ok=True)
            git(CACHE / 'git', 'init', '-q', '--bare', key, env=req['env'])
        say(state='seat', job=job.name, dir=str(job))
        go = lease.message()
        end = {}
        (job / 'start').touch()
        try:
            code = execute(job, req, go, lease)
            end = results(job, req, go)
        except TimeLimit:
            code = 124
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            note(error)
            code = 125
        lease.deadline = None
        os.write(1, f"\0offload:{req['mark']}:".encode() + json.dumps({**end, 'code': code}).encode() + b'\n')
        if go.get('fetch'):
            while 'done' not in lease.message():
                pass   # a stop that came when the command had just ended
        if go.get('keep'):
            kept = True
            place = ROOT / 'kept' / job.name
            job.rename(place)
            note('kept', place)
        return 0
    finally:
        for sig in SIGNALS:
            signal.signal(sig, signal.SIG_IGN)
        if not kept:
            clean(job)
        held.close()


def retire(kind, current):
    """Remove the versions under env/ or omp/ that no live job uses. Only folders this tool names are looked at."""
    pattern = {'env': r'[0-9a-f]{12}', 'omp': r'\d+\.\d+\.\d+'}[kind]
    with state():
        running, dead = jobs()
        for _, lock in dead:
            lock.close()
        used = {current, *(r[kind] for r in running)}
        old = [p for p in (ROOT / kind).iterdir() if re.fullmatch(pattern, p.name) and p.name not in used and not p.is_symlink()]
        for path in old:  # jobs that ask for it from now on are refused
            for mark in ('ready.json', 'ready'):
                (path / mark).unlink(missing_ok=True)
    for path in old:
        subprocess.run(['chmod', '-R', 'u+rwX', '--', path], check=True)
        shutil.rmtree(path)
        say(done=f'removed {kind}/{path.name}, unused')


def ready_main(req):
    """After the install: run the checks as a job would run, and only then mark the tools usable."""
    place = ROOT / 'env' / req['env']
    ready = (place / 'ready.json').is_file()   # then jobs are using it: only check it again
    env = {k: v for k, v in json.loads((place / 'hook.json').read_text())['environment_variables'].items() if not k.startswith('PIXI_')}
    env['PATH'] = f"{place}/.pixi/envs/default/bin:/usr/bin:/bin"
    if not ready:
        (place / 'env.json').write_text(json.dumps(env))
    with state():
        job = Path(tempfile.mkdtemp(prefix='', dir=JOBS))
        held = hold(job / 'lock')
        (job / 'job.json').write_text(json.dumps(dict(kind='check', mem=0, env=req['env'], omp=None, git=[], what='check')))
    try:
        variables, failed = environment(job, req), []
        for name, line in req['checks'].items():
            result = subprocess.run(['bash', '-ec', line], cwd=job / 't', env=variables, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            text = result.stdout.decode(errors='replace').strip().splitlines() or ['']
            say(check=name, ok=result.returncode == 0, text=text[-1][:200])
            failed += [name] if result.returncode else []
    finally:
        clean(job)
        held.close()
    if failed:
        (place / 'ready.json').unlink(missing_ok=True)   # and the next prepare installs it again
        return 1
    (place / 'ready.json').touch()
    if not req['keep_old']:
        retire('env', req['env'])
    return 0


def omp_main(req):
    """Install one OMP version whose hash the sender took from the signed release list."""
    place = ROOT / 'omp' / req['omp']
    with (ROOT / 'omp' / '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not (place / 'ready').is_file():
            place.mkdir(exist_ok=True)
            subprocess.run(['curl', *FETCH, '-o', place / 'part', req['url']], check=True, stdout=sys.stderr)
            digest = hashlib.sha256()
            with (place / 'part').open('rb') as file:
                while chunk := file.read(1 << 20):
                    digest.update(chunk)
            if digest.hexdigest() != req['sha256']:
                (place / 'part').unlink()
                raise ValueError('downloaded omp does not match its signed hash')
            (place / 'part').chmod(0o700)
            (place / 'part').rename(place / 'omp')
            env = dict(PATH='/usr/bin:/bin', HOME=str(place), PI_NATIVES_DIR=str(place / 'natives'))
            version = subprocess.run([place / 'omp', '--version'], env=env, check=True, stdout=subprocess.PIPE).stdout.decode().strip()
            if version != f"omp/{req['omp']}":
                raise ValueError(f'unexpected omp version: {version}')
            (place / 'ready').touch()
        retire('omp', req['omp'])
    return 0


def stop(sig, _):
    raise SystemExit(128 + sig)


def main():
    if sys.argv[1:] == ['sweep']:
        with state():
            _, dead = jobs()
        for job, lock in dead:
            sweep(job)
            lock.close()
        return 0
    line = bytearray()
    while not line.endswith(b'\n'):  # one byte at a time: what follows belongs to the lease
        byte = os.read(0, 1)
        if not byte:
            return 130
        line += byte
    req = json.loads(line)
    os.umask(0o077)
    # PR_SET_CHILD_SUBREAPER: contain this job's children without scanning or signalling unrelated processes of the
    # same account.
    if ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) != 0:
        raise RuntimeError('cannot supervise detached processes')
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft < 8192:
        resource.setrlimit(resource.RLIMIT_NOFILE, (min(8192, hard), hard))
    for sig in SIGNALS:
        signal.signal(sig, stop)
    if req['do'] == 'job':
        return job_main(req)
    if req['do'] == 'status':
        with state():
            running, dead = jobs()
            queue = waiting(10**12)
            for _, lock in dead:
                lock.close()
        total, free = memory()
        say(running=running, lost=len(dead), waiting=queue, memory=[total, free], disk=disk())
        return 0
    return {'ready': ready_main, 'omp': omp_main}[req['do']](req)


if __name__ == '__main__':
    sys.exit(main())
