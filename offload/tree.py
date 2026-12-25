"""Which files of a Git working tree travel."""
import os
from pathlib import Path
import subprocess as sp


def git_env():
    # The local Git must use the caller's global excludes (including XDG and GIT_CONFIG_GLOBAL). Do not redirect a
    # nested checkout to a parent's index.
    return {k: v for k, v in os.environ.items() if k not in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_COMMON_DIR', 'GIT_INDEX_FILE')}


def checkout(path):
    return next((p for p in (path, *path.parents) if (p / '.git').exists()), None)


def manifest(root):
    """Paths (bytes, relative to root) Git knows or would add; ignored files such as .env never appear."""
    # Git owns selection. Never turn a missing index or a failed invocation into a recursive filesystem copy.
    if checkout(root) is None:
        raise ValueError(f'not a Git working tree: {root}')
    git = ['/usr/bin/git', '-c', 'core.fsmonitor=false', 'ls-files', '-z', '--cached', '--others', '--exclude-standard', '--', '.']
    for entry in sorted(set(sp.check_output(git, cwd=root, env=git_env()).split(b'\0'))):
        if not entry or entry.endswith(b'/'):
            continue
        path = root / os.fsdecode(entry)
        # A tracked file might have been deleted or replaced by a directory. Do not let rsync recurse or follow a
        # replacement symlink.
        if path.parent.resolve() != path.parent:
            continue
        if path.is_symlink() or path.is_file():
            yield entry
        elif path.is_dir() and (path / '.git').exists():
            # A gitlink isn't a list of its contents.
            for nested in manifest(path):
                yield entry + b'/' + nested


def size(root, files):
    return sum(os.lstat(os.path.join(os.fsencode(root), name)).st_size for name in files)
