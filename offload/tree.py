"""Which files of a Git working tree travel, and the values that never do."""
import contextlib
import os
from pathlib import Path
import re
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
            total += os.lstat(os.path.join(os.fsencode(root), name)).st_size
    return total


# Places in the home folder where programs keep logins; a file in a folder named secrets, or named like one, is one value.
ACCOUNT = ('.omp19/agent/models.yml', '.config/*/*', '.config/*/secrets/*', '.dori/env', '.dori/google/token*.json', '.dori/google/client_secret*.json', '.codex/auth.json',
           '.claude/.credentials.json', '.npmrc', '.pypirc', '.netrc', '.git-credentials', '.aws/credentials', '.docker/config.json')
SETTING = re.compile(r'''(?<![\w.-])([\w.-]*(?:KEY|SECRET|TOKEN|PASSWORD|PASSWD|PASS|PWD|CREDENTIAL)(?:_?\d+|_BASE|_VALUE)?)["']?[ \t]*[=:][ \t]*'''
                     r'''(?:\[[ \t]*|\r?\n[ \t]+-[ \t]+)?(?:"([^"\n]*)"|'([^'\n]*)'|(\S+))|://([^/\s:@]*):([^/\s@]+)@''', re.I)


def settings(text):
    """The secret values in the text of a settings file: .env, YAML, TOML or JSON."""
    for name, double, single, plain, user, word in SETTING.findall(text):
        value = double or single or plain.rstrip(',;]}') or word
        kinds = sum(bool(re.search(kind, value)) for kind in ('[a-z]', '[A-Z]', '[0-9]', '[^a-zA-Z0-9]'))
        # Not what is no secret by its form: numbers, public keys, a reference, and short plain words such as "changeme".
        if len(value) >= (8 if kinds > 1 else 16) and not value.isdigit() and value[0] not in '$<' and 'PUBLIC' not in name.upper() \
                and value != user and value.lower() not in name.lower() and name.lower() != 'key' \
                and not (value[0] in '/~' and os.path.exists(os.path.expanduser(value))):   # PWD, SSH_ASKPASS, a key's file
            yield value


def keys(*folders):
    """Key and password values from this account's own settings, from the .env files of its projects, and from those at
    any depth of the Git trees that hold these folders, except what an example file has too. Only exact values are looked for."""
    home, shown, words = Path.home(), set(), {value for name, value in os.environ.items() for value in settings(f'{name}="{value}"')}
    files = {path for places in (ACCOUNT, [f'dev/{deep}.env*' for deep in ('*/', '*/*/', '*/*/*/')]) for place in places for path in home.glob(place)}
    for root in filter(None, {checkout(Path(folder).absolute()) for folder in folders}):
        for which in (['--cached', '--others'], ['--others', '--ignored', '--directory']):   # not inside folders ignored as a whole
            found = sp.run(['git', 'ls-files', '-z', '--exclude-standard', *which], cwd=root, env=git_env(), stdout=sp.PIPE, stderr=sp.DEVNULL)
            files |= {root / os.fsdecode(name) for name in found.stdout.split(b'\0') if re.search(rb'(^|/)\.env[^/]*$', name)}
    for path in files:
        try:
            if not path.is_file() or path.stat().st_size > 1 << 20:
                continue
            text = path.read_text(errors='replace')
        except OSError:
            continue
        if re.search('example|sample|template', path.name):
            shown.update(settings(text))
            continue
        words.update(settings(text))
        if path.parent.name == 'secrets' or re.search('(token|secret|key|pass|password)$', path.name):
            words.update(line for line in [text.strip()] if len(line) >= 8 and len(line.split()) == 1)
    for path in home.glob('.ssh/*'):
        if path.is_file() and (text := path.read_text(errors='replace')).startswith('-----BEGIN'):
            words.update(line for line in text.split('\n')[2:-2] if len(line) >= 16)   # the first line is the same in every key of a kind
    return sorted((os.fsencode(word) for word in words - shown), key=len, reverse=True)
