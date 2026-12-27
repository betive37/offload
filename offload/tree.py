"""Which files of a Git working tree travel."""
import contextlib
import os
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
    git = ['git', '-c', 'core.fsmonitor=false', 'ls-files', '-z', '--cached', '--others', '--exclude-standard', '--', '.']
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
    total = 0
    for name in files:
        with contextlib.suppress(FileNotFoundError):
            total += os.lstat(os.path.join(root, name)).st_size
    return total


def chosen(root):
    """(what is sent, what Git would let through but is not): settings files by their name, and links that lead out."""
    sent, kept = [], []
    for entry in manifest(root):
        name = os.fsdecode(entry)
        settings = any(part.startswith('.env') for part in name.split('/')) and not name.endswith('.example')
        path = os.path.join(root, name)
        out = os.path.islink(path) and os.path.normpath(os.path.join(os.path.dirname(name) or '.', os.readlink(path))).startswith(('/', '..'))
        (kept if settings or out else sent).append(name)
    return sent, kept
