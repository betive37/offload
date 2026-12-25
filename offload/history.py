"""Send the part of a repository's history that a review can ask for. .git itself never travels."""
import hashlib
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess as sp
import tempfile

from . import login, tree
from .config import SSH


def git(root, *args, env=None):
    done = sp.run(['/usr/bin/git', *args], cwd=root, env={**tree.git_env(), **(env or {})}, stdout=sp.PIPE, stderr=sp.PIPE, text=True)
    if done.returncode:
        raise ValueError(f'git {args[0]} failed in {root}: {done.stderr.strip()[-300:]}')
    return done.stdout.strip()


sides = []   # temporary folders of this process


def clean():
    while sides:
        sides.pop().cleanup()


class Repo:
    """One working tree: its HEAD, its index as a commit, and the commits and branches the task text names."""

    def __init__(self, root, words):
        self.root = root
        common = git(root, 'rev-parse', '--path-format=absolute', '--git-common-dir')
        self.key = hashlib.sha256(common.encode()).hexdigest()[:12]
        self.head = git(root, 'rev-parse', 'HEAD')
        self.branch = git(root, 'rev-parse', '--symbolic-full-name', 'HEAD')
        known = dict(line.split()[::-1] for line in git(root, 'for-each-ref', '--format=%(objectname) %(refname)').splitlines())
        wanted = {'main', 'master', 'origin/main', 'origin/master', *words}
        self.refs = {ref: commit for ref, commit in known.items() if re.sub(r'^refs/(heads|remotes|tags)/', '', ref) in wanted}
        self.commits = {self.head, *self.refs.values()}
        for word in words:
            if re.fullmatch(r'[0-9a-f]{7,40}', word):
                found = sp.run(['/usr/bin/git', 'rev-parse', '-q', '--verify', f'{word}^{{commit}}'], cwd=root, env=tree.git_env(), stdout=sp.PIPE, text=True)
                if found.returncode == 0:
                    self.commits.add(found.stdout.strip())
        if self.branch.startswith('refs/heads/'):
            self.refs[self.branch] = self.head
        # The index becomes a tree in a side folder, so this repository is not written to.
        self.side = tempfile.TemporaryDirectory(prefix='offload-git-')
        sides.append(self.side)
        objects, index = Path(self.side.name, 'objects'), Path(self.side.name, 'index')
        objects.mkdir()
        shutil.copy(git(root, 'rev-parse', '--path-format=absolute', '--git-path', 'index'), index)
        self.env = dict(GIT_INDEX_FILE=str(index), GIT_OBJECT_DIRECTORY=str(objects), GIT_ALTERNATE_OBJECT_DIRECTORIES=f'{common}/objects',
                        GIT_AUTHOR_NAME='offload', GIT_COMMITTER_NAME='offload', GIT_AUTHOR_EMAIL='offload@localhost', GIT_COMMITTER_EMAIL='offload@localhost')
        self.index = git(root, 'commit-tree', '-m', 'index', '-p', self.head, git(root, 'write-tree', env=self.env), env=self.env)

    def push(self, server, env, seat):
        place = str(Path(seat['dir']).parent.parent)
        names = [f'{commit}:refs/offload/{seat["job"]}/{n}' for n, commit in enumerate(sorted({*self.commits, self.index}))]
        git(self.root, 'push', '-q', '--no-verify', f'--receive-pack={place}/env/{env}/.pixi/envs/default/bin/git-receive-pack',
            f"{server['ssh']}:{place}/cache/git/{self.key}", *names, env={**self.env, 'GIT_SSH_COMMAND': shlex.join(SSH)})
        return dict(path=f'fs{self.root}', key=self.key, head=self.head, branch=self.branch if self.branch.startswith('refs/heads/') else None,
                    refs=self.refs, index=self.index)


    def check(self, words):
        """No secret in any object that would be sent, however old. Commits that passed once are not read again."""
        if not words:
            return
        digest = hashlib.sha256(b'\0'.join(sorted(words))).hexdigest()
        with login.locked('history'):
            record = login.STATE / f'history-{self.key}'
            seen = record.read_text().split() if record.exists() else []
            old = [c for c in seen[1:] if sp.run(['/usr/bin/git', 'cat-file', '-e', c], cwd=self.root, stderr=sp.DEVNULL).returncode == 0] if seen[:1] == [digest] else []
            tips = sorted({*self.commits, self.index})
            objects = git(self.root, 'rev-list', '--objects', '--no-object-names', *tips, '--not', *old, env=self.env)
            patterns = os.memfd_create('patterns')
            os.write(patterns, b'\n'.join(sorted(words)) + b'\n')
            read = sp.Popen(['/usr/bin/git', 'cat-file', '--batch', '--buffer'], cwd=self.root, env={**tree.git_env(), **self.env}, stdin=sp.PIPE, stdout=sp.PIPE)
            found = sp.Popen(['grep', '-qaF', '-f', f'/proc/{os.getpid()}/fd/{patterns}'], stdin=read.stdout)
            read.stdout.close()
            try:
                read.communicate(objects.encode())
            except BrokenPipeError:
                pass   # grep found one and left
            result = found.wait()
            os.close(patterns)
            if result == 0:
                raise ValueError(f'the history of {self.root} holds a secret')
            if result != 1 or read.wait() != 0:
                raise ValueError(f'the history of {self.root} could not be checked')
            login.private(record, '\n'.join([digest, *sorted({*old, *self.commits})]))


def collect(roots, texts, words=()):
    named = {part for text in texts for word in re.findall(r'[\w./-]+', text) for part in (word, *re.split(r'\.\.+', word))}
    named = {w.strip('.') for w in named}
    repos = [Repo(root, named) for root in sorted(roots)]
    for repo in repos:
        repo.check(words)
    return dict(keys=[r.key for r in repos], push=lambda *where: [r.push(*where) for r in repos]) if repos else None
