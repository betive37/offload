import argparse
import contextlib
import os
from pathlib import Path
import re
import subprocess as sp
import sys
import tempfile
import time

from . import tree
from .config import MEMORY, servers
from .job import Job, Lost, Unavailable, note, send
from .runlog import RunLog

USAGE = """\
offload run [options] -- <command>   run a command on a server, in a copy of this Git working tree
offload omp -- <omp arguments>       run a one-shot `omp -p` on a server when it can, else here
offload agy <command>                run agy so that its builds and tests go to a server
offload servers                      what each server is doing
offload summary [--days N]           calls and timings over the last N UTC days (default 7)
offload prepare <server>             install and check the pinned tools there
offload gateway start|stop           lets model runs on servers use the logins of this machine

The copy holds what Git tracks or would add; ignored files (.env, .venv, node_modules) stay here. The exit code is the
command's own; 125 means that offload itself failed. The copy is removed afterwards.
"""


def gigabytes(text):
    if not re.fullmatch(r'\d+(\.\d+)?G?', text):
        raise argparse.ArgumentTypeError('memory in GB, like 4 or 1.5G')
    return int(float(text.rstrip('G')) * 1024)


def result_path(text):
    path = Path(text)
    if path.is_absolute() or '..' in path.parts or not path.parts:
        raise argparse.ArgumentTypeError('a path inside the current folder')
    return str(path)


def run(args, log):
    options = argparse.ArgumentParser(prog='offload run', usage='offload run [options] -- <command>')
    options.add_argument('--get', action='append', default=[], metavar='PATH', type=result_path, help='bring this file or folder back, into a new folder below offload-results/ (repeatable)')
    options.add_argument('--mem', type=gigabytes, metavar='GB', help='memory to reserve (default 4)')
    options.add_argument('--install', action='store_true', help='first install the packages of package.json here, with npm or bun as its lock file says')
    options.add_argument('--arch', help='only servers with this CPU (x86_64, aarch64)')
    options.add_argument('--server', help='only this server')
    options.add_argument('--hours', type=float, default=1, help='stop the command after this long (default 1)')
    options.add_argument('--keep', action='store_true', help='leave the copy on the server')
    if '--' not in args:
        options.parse_args(args)
        options.error('write -- before the command')
    cut = args.index('--')
    ns, argv = options.parse_args(args[:cut]), args[cut + 1:]
    if not argv:
        options.error('no command')
    cwd = Path.cwd()
    root = tree.checkout(cwd)
    if root in (None, Path('/'), Path.home(), Path.home() / 'dev'):
        raise ValueError(f'{cwd} is not in a Git working tree')
    if 'OFFLOAD_WORKSPACE' in os.environ:
        # Never broaden an agy workspace to its containing checkout.
        workspace = Path(os.environ['OFFLOAD_WORKSPACE']).resolve()
        if workspace.is_relative_to(root):
            root = workspace
    files = tree.chosen(root)[0]
    if not files:
        raise ValueError(f'Git knows no files in {root}')
    job = Job('run', ns.mem or MEMORY['run'], root.name, argv, str(Path('src') / cwd.relative_to(root)))
    job.tree = root, tree.chosen
    job.size = tree.size(root, files)
    job.limit, job.keep = ns.hours * 3600, ns.keep
    job.install = ns.install
    if ns.get:
        # Always a new folder, which Git ignores: what is here already is never touched.
        results = cwd / 'offload-results'
        if results.is_symlink():
            raise ValueError('offload-results is a link; results are not written through it')
        results.mkdir(exist_ok=True)
        with contextlib.suppress(FileExistsError), open(results / '.gitignore', 'x') as ignore:
            ignore.write('*\n')
        job.fetch, job.into = ns.get, Path(tempfile.mkdtemp(dir=results, prefix=time.strftime('%m%d-%H%M%S-')))
        job.into.chmod(0o755)
        try:
            return ended(send(job, log, ns.arch, ns.server), job, cwd)
        finally:
            if any(job.into.iterdir()):
                note(f'results: {job.into.relative_to(cwd)}/')
            else:
                job.into.rmdir()
    if 'build' in argv:
        note('build outputs are not copied back; name them with --get')
    return ended(send(job, log, ns.arch, ns.server), job, cwd)


def ended(code, job, cwd):
    if code and not job.install and (cwd / 'package.json').is_file():
        note('the packages of package.json were not installed there; if that is why it failed, add --install before --')
    return code


def main():
    name, args = sys.argv[1:2], sys.argv[2:]
    if name not in (['run'], ['omp'], ['agy']):
        return dispatch(name, args, None)
    shim = name == ['run'] and os.environ.pop('_OFFLOAD_SHIM', '') == '1'
    log = RunLog('shim' if shim else name[0])
    try:
        result = dispatch(name, args, log)
    except SystemExit as stop:
        log.finish(stop.code)
        raise
    except KeyboardInterrupt:
        log.finish()
        raise
    log.finish(result)
    return result


def dispatch(name, args, log):
    try:
        if name == ['run']:
            return run(args, log)
        if name == ['omp'] and args[:1] == ['--']:
            from .omp import main as omp
            return omp(args[1:], log)
        if name == ['agy'] and args:
            from .agy import main as agy
            return agy(args, log)
        if name == ['summary']:
            from .summary import main as summary
            return summary(args)
        if name == ['servers'] and not args:
            from .prepare import status
            return status()
        if name == ['servers'] and args == ['--names']:
            print(*servers())
            return 0
        if name == ['prepare'] and args and args[:-1] in ([], ['--keep-old']):
            from .prepare import prepare
            return prepare(args[-1], keep_old=len(args) == 2)
        if name == ['gateway'] and args in (['start'], ['stop']):
            from . import login, omp
            return login.start(omp.PROVIDERS) if args == ['start'] else login.stop()
        print(USAGE, end='', file=sys.stderr)
        return 2
    except Unavailable as error:
        note(f'nothing was run: {error}')
        return 125
    except KeyError as error:
        note(f'no such server: {error}')
        return 125
    except (Lost, OSError, ValueError, sp.SubprocessError) as error:
        note(error)
        return 125
