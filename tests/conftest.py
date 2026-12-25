"""A pretend server: the real supervisor and the real rsync, behind a stand-in for ssh, in a temporary folder."""
import json
import os
from pathlib import Path
import shutil
import subprocess as sp
import sys
import time

import pytest

HOME = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HOME))
from offload.config import env_name  # noqa: E402

FAKE_SSH = '''#!/bin/bash
# fake-ssh <options> <address> <command...>: the address names a login folder beside this file; "down" does not answer
while [[ $1 == -* ]]; do
  [[ $1 == -N ]] && tunnel=1
  [[ $1 == -R ]] && port=${2##*:} && shift
  shift
done
[ -z "$tunnel" ] || { echo "Allocated port $port for remote forward to 127.0.0.1:$port" >&2; exec sleep 1000; }
[ "$1" != down ] || exit 255
cd "$(dirname "$0")/$1" || exit 255
shift
exec sh -c "$*"
'''

START = '''
import sys
sys.path.insert(0, {home!r})
import offload.config as config
config.SSH = [{ssh!r}]
config.servers = lambda: {servers!r}
import offload.job as job
job.CODE = job.CODE.replace('SILENT = 300', 'SILENT = {silent}')
'''


def until(condition, seconds=20):
    """Wait for something no process will tell us about."""
    end = time.monotonic() + seconds
    while not (value := condition()):
        assert time.monotonic() < end, 'did not happen in time'
        time.sleep(.02)
    return value


class World:
    def __init__(self, folder):
        self.folder, self.silent = folder, 300
        self.ssh = folder / 'ssh'
        self.ssh.write_text(FAKE_SSH)
        self.ssh.chmod(0o755)
        self.servers = {}
        self.tree = folder / 'tree'
        (self.tree / 'sub').mkdir(parents=True)
        self.git('init', '-q')
        (self.tree / '.gitignore').write_text('.env\nout/\n')
        (self.tree / '.env').write_text('KEY=secret')
        (self.tree / 'sub/new.txt').write_text('untracked')

    def git(self, *args):
        return sp.check_output(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', *args], cwd=self.tree, text=True)

    def server(self, name, jobs, keep=0, disk=0, ready=True, down=False):
        login = self.folder / name
        root = login / 'work'
        for part in ('env', 'omp', 'queue', 'j', 'cache', 'kept'):
            (root / part).mkdir(parents=True)
        self.tools(root, env_name(), ready)
        self.servers[name] = dict(ssh='down' if down else name, dir='work', arch='x', jobs=jobs, keep=keep, disk=disk)
        return root

    def tools(self, root, env, ready=True):
        tools = root / 'env' / env / '.pixi/envs/default/bin'
        tools.mkdir(parents=True)
        for program in ('git', 'git-receive-pack', 'rsync'):
            (tools / program).symlink_to(shutil.which(program))
        (tools / 'python3').symlink_to(sys.executable)
        (root / 'env' / env / 'env.json').write_text(json.dumps({'PATH': f'{tools}:/usr/bin:/bin'}))
        if ready:
            (root / 'env' / env / 'ready.json').write_text('{}')

    def start(self, *args, cwd=None, code='from offload.cli import main; sys.exit(main())', **kwargs):
        begin = START.format(home=str(HOME), ssh=str(self.ssh), servers=self.servers, silent=self.silent)
        return sp.Popen([sys.executable, '-c', begin + code, *map(str, args)], cwd=cwd or self.tree, stdout=sp.PIPE, stderr=sp.PIPE, **kwargs)

    def run(self, *args, **kwargs):
        child = self.start(*args, **kwargs)
        out, err = child.communicate(timeout=60)
        return child.returncode, out, err.decode()

    def python(self, code):
        return self.run(code=code)

    def fifo(self, name):
        path = self.folder / name
        os.mkfifo(path)
        return path


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)
