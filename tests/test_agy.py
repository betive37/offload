"""The stand-in commands and the channel out of agy's sandbox. `offload run` itself is replaced by an echo."""
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess as sp
import sys
import tempfile

import pytest

from conftest import HOME, until
from offload.runlog import directory

ECHO = '#!/bin/sh\necho "SENT $OFFLOAD_WORKSPACE|$PWD|$*"\nexit 5\n'


@pytest.fixture
def copy(monkeypatch):
    tmp_path = Path(tempfile.mkdtemp())  # short enough for a socket
    package = tmp_path / 'package'
    for part in ('offload', 'shims'):
        shutil.copytree(HOME / part, package / part, symlinks=True)
    real = tmp_path / 'real'
    for path, text in {package / 'bin/offload': ECHO, real / 'python': '#!/bin/sh\necho "LOCAL $*"\n', real / 'cargo': '#!/bin/sh\necho "LOCAL $*"\n',
                       real / 'agy': '#!/bin/bash\ncd "$1"; shift; bash -c "$*"; exit $?\n',
                       real / 'agy-run': '#!/bin/bash\nshift; cd "$1"; agy "$@"\nexit $?\n'}.items():
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
        path.chmod(0o755)
    (tmp_path / '.local/bin').mkdir(parents=True)
    (tmp_path / '.config').mkdir()
    (tmp_path / 'work/sub').mkdir(parents=True)
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('PATH', f"{real}:/usr/bin:/bin:{os.environ['PATH']}")
    monkeypatch.chdir(tmp_path)
    yield tmp_path
    shutil.rmtree(tmp_path)


def agy(copy, *args, **kwargs):
    code = f'import sys; sys.path.insert(0, {str(copy / "package")!r}); from offload.cli import main; sys.exit(main())'
    return sp.Popen([sys.executable, '-c', code, 'agy', *map(str, args)], stdout=sp.PIPE, stderr=sp.PIPE, text=True, **kwargs)


@pytest.mark.parametrize('line, out, code', [
    ('python3 -m pytest -q tests', 'SENT |{cwd}|run -- python -m pytest -q tests', 5),
    ('cargo test --locked', 'SENT |{cwd}|run -- cargo test --locked', 5),
    ('npm run build', 'SENT |{cwd}|run --install -- npm run build', 5),
    ('python x.py', 'LOCAL x.py', 0),
    ('cargo --version', 'LOCAL --version', 0),
    ('pytest /etc', '', 125),
])
def test_stand_ins_on_the_path(copy, line, out, code):
    child = agy(copy, 'bash', '-c', line)
    assert child.communicate()[0].strip() == out.format(cwd=copy) and child.returncode == code


def test_the_channel_of_an_agy_run(copy):
    child = agy(copy, 'agy-run', 'task', copy / 'work', 'cd sub && pytest -q; echo $?; python x.py; cd /etc && pytest -q; echo $?')
    out, err = child.communicate(timeout=30)
    work = copy / 'work'
    assert out.splitlines() == [f'SENT {work}|{work}/sub|run -- pytest -q', '5', 'LOCAL x.py', '125']
    assert 'not a workspace' in err and list((copy / '.local/bin/offload-agy').iterdir()) == []
    rows = [json.loads(line) for path in directory().glob('*.jsonl') for line in path.read_text().splitlines()]
    assert [r['exit'] for r in rows if r['kind'] == 'shim' and r['state'] == 'end'] == [125]


def test_the_folder_of_a_killed_run_is_removed_and_a_live_one_kept(copy):
    share = copy / '.local/bin/offload-agy'
    killed = agy(copy, 'agy-run', 'task', copy / 'work', 'sleep 1000 & echo $!; wait', start_new_session=True)
    sleeper = int(killed.stdout.readline())
    live = agy(copy, 'agy-run', 'task', copy / 'work', 'echo ready; read x', stdin=sp.PIPE)
    assert live.stdout.readline() == 'ready\n' and len(list(share.iterdir())) == 2
    killed.kill()
    killed.wait()
    os.killpg(killed.pid, signal.SIGKILL)
    until(lambda: not Path(f'/proc/{sleeper}').exists())
    assert agy(copy, 'agy-run', 'task', copy / 'work', 'true').wait(30) == 0
    assert len(list(share.iterdir())) == 1
    live.communicate('x\n', timeout=30)
    assert list(share.iterdir()) == []
    (share.parent / 'offload-agy-backup').mkdir()   # somebody else's
    assert agy(copy, 'agy-run', 'task', copy / 'work', 'true').wait(30) == 0 and (share.parent / 'offload-agy-backup').exists()


def test_a_killed_run_ends_what_it_sent(copy):
    offload = copy / 'package/bin/offload'
    offload.write_text(f'#!/bin/bash\ntrap "echo ended >{copy}/said; exit" TERM\nsleep 1000 & echo $! >{copy}/begun\nwait\n')
    os.mkfifo(copy / 'begun')
    os.mkfifo(copy / 'said')
    killed = agy(copy, 'agy-run', 'task', copy / 'work', 'pytest -q', start_new_session=True)
    sleeper = int((copy / 'begun').open().readline())
    killed.kill()
    assert (copy / 'said').open().read() == 'ended\n'
    os.kill(sleeper, signal.SIGKILL)
    os.killpg(killed.pid, signal.SIGKILL)
    killed.wait()


@pytest.mark.parametrize('line, where', [('pytest --foo=WORDS', '(word 2)'), ('pytest -q -k "WORDS;"', '-k (word 4)'), ('cargo test /WORDS', '(word 3)'), ('cargo test -jWORDS x', '(word 3)'), ('pytest --k-WORDS', '(word 2)')])
def test_a_refusal_names_no_value(copy, line, where):
    child = agy(copy, 'bash', '-c', line)
    err = child.communicate()[1]
    assert child.returncode == 125 and f'unsupported argument {where}\n' in err and 'WORDS' not in err


@pytest.mark.parametrize('sandbox', [False, True])
def test_nested_shims_each_have_their_own_call(copy, sandbox):
    # Continue through the real CLI with no eligible server, not the echo used for argument tests.
    (copy / 'package/bin/offload').write_text(f'''#!{sys.executable}
import sys
sys.path.insert(0, {str(HOME)!r})
import offload.config
offload.config.servers = lambda: {{}}
from offload.cli import main
sys.exit(main())
''')
    sp.run(['git', 'init', '-q'], cwd=copy / 'work', check=True)
    (copy / 'work/a').touch()
    args = ['agy-run', 'task', copy / 'work'] if sandbox else ['bash', '-c']
    child = agy(copy, *args, f'cd {copy}/work; python x.py; pytest -q')
    out, err = child.communicate(timeout=20)
    assert 'LOCAL x.py' in out and 'no server' in err and child.returncode == 125
    rows = [json.loads(line) for path in directory().glob('*.jsonl') for line in path.read_text().splitlines()]
    assert len({r['id'] for r in rows}) == 3
    assert sorted((r['kind'], r['state']) for r in rows if r['state'] in ('handoff', 'end')) == [
        ('agy', 'end' if sandbox else 'handoff'), ('shim', 'end'), ('shim', 'handoff')]
