"""Model runs: which ones leave, what goes with them, and that everything else runs here as before."""
import http.server
import json
import os
from pathlib import Path
import subprocess as sp
import threading

import pytest

from conftest import World

READ = ['-p', '--model', 'anthropic/claude-x:high', '--no-tools', '--no-skills', '--no-context-files', '--no-extensions', '--no-lsp', '--no-rules']
TALK = [*READ, '--no-session']
REVIEW = [*READ, '--tools', 'read,grep,glob,find,bash']

# Stands in for omp on the server: shows what a reviewing model would see there.
SERVER_OMP = r'''#!/bin/bash
echo "args: ${@: -1}"
echo "stdin: $(cat)"
for a; do [ "$prev" = --session-dir ] && out=$a; prev=$a; done
[ -z "$out" ] || { mkdir -p "$out"; echo "{\"cwd\":\"$PWD\"}" >"$out/s.jsonl"; }
[[ ${@: -1} != *OPEN\ * ]] || printf '{"message":{"role":"assistant","content":[{"type":"toolCall","name":"bash","arguments":{"command":"cat %s"}}]}}\n' "${@: -1}" >>"$out/s.jsonl"
[[ ${@: -1} != *WRITE\ * ]] || { last=${@: -1}; cd "${last##*WRITE }"; echo "seen $OLDPWD" >found.md; echo changed >old.md; }
cat ~/.omp/agent/models.yml; echo; echo "pass: $OFFLOAD_GATEWAY_TOKEN"
[ ! -d .git ] || { git status --porcelain; git log --format=%s; git diff; git diff --staged; }
for word in ${@: -1}; do [[ $word != /* ]] || [ ! -f "$word" ] || { echo "file: $word"; cat "$word"; }; done
exit 4
'''


@pytest.fixture
def home(tmp_path, monkeypatch):
    world = World(tmp_path)
    world.root = world.server('one', {'omp': 2})
    monkeypatch.setenv('HOME', str(tmp_path))
    for name, text in {'.local/opt/omp-current/omp': '#!/bin/sh\necho omp/1.2.3\n',
                       '.local/opt/omp-run/omp': '#!/bin/sh\necho "HERE $OFFLOAD_LOCAL $(cat)"\nexit 9\n'}.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True)
        path.write_text(text)
        path.chmod(0o755)
    omp = world.root / 'omp/1.2.3/omp'
    omp.parent.mkdir()
    omp.write_text(SERVER_OMP)
    omp.chmod(0o755)
    (omp.parent / 'ready').touch()
    (tmp_path / '.config/offload').mkdir(parents=True)
    (tmp_path / '.config/offload/pass').write_text('the-pass')
    world.repo = tmp_path / 'dev/project'
    world.repo.parent.mkdir()
    world.tree.rename(world.repo)
    world.tree = world.repo
    (tmp_path / 'dev/scratch/task').mkdir(parents=True)

    class Answer(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_):
            pass
    gateway = http.server.HTTPServer(('127.0.0.1', 0), Answer)
    threading.Thread(target=gateway.serve_forever, daemon=True).start()
    world.port = gateway.server_port
    yield world
    gateway.shutdown()
    gateway.server_close()


def omp(home, *args, stdin=b'', port=None):
    code = f'import offload.login; offload.login.GATEWAY = {port or home.port}; from offload.cli import main; sys.exit(main())'
    child = home.start('omp', '--', *args, code=code, stdin=sp.PIPE)
    out, err = child.communicate(stdin, timeout=60)
    return child.returncode, out.decode(), err.decode()


def test_a_run_without_tools_sends_only_its_text(home):
    code, out, err = omp(home, *TALK, 'a question about /home/x', stdin='긴 글'.encode())
    assert (code, err) == (4, '')
    assert out.startswith('args: a question about /home/x\nstdin: 긴 글\n') and 'pass: the-pass' in out
    provider = json.loads(out.splitlines()[2])['providers']['anthropic']
    assert provider == {'transport': 'pi-native', 'baseUrl': f'http://127.0.0.1:{home.port}', 'apiKey': 'OFFLOAD_GATEWAY_TOKEN'}
    assert list((home.root / 'j').iterdir()) == []


def commit(home):
    (home.repo / 'code.py').write_text('one\n')
    home.git('add', '.')
    home.git('commit', '-qm', 'first')
    (home.repo / 'code.py').write_text('two\n')
    home.git('add', 'code.py')
    (home.repo / 'code.py').write_text('three\n')


def test_a_review_sees_the_repository_and_the_named_files(home):
    commit(home)
    named = home.folder / 'dev/scratch/task/change.diff'
    named.write_text('the diff\n')
    before = {p: p.stat().st_mtime_ns for p in (home.repo / '.git').rglob('*')}
    record = home.folder / 'sessions'
    code, out, err = omp(home, *REVIEW, '--session-dir', str(record), '--cwd', str(home.repo), f'review with {named} and {home.repo}/.gitignore')
    assert (code, err) == (4, '')
    # The staged and the unstaged change, the history, and paths as they are here.
    for line in ('MM code.py', 'first', '-two', '+three', '-one', '+two', f'file: {named}', 'the diff', f'file: {home.repo}/.gitignore'):
        assert line in out.splitlines(), line
    assert 'secret' not in out and '/fs/' not in out
    assert json.loads((record / 's.jsonl').read_text()) == {'cwd': str(home.repo)}
    assert {p: p.stat().st_mtime_ns for p in (home.repo / '.git').rglob('*')} == before
    cache, = (home.root / 'cache/git').iterdir()
    assert sp.check_output(['git', 'for-each-ref'], cwd=cache) == b''


@pytest.mark.parametrize('args, why', [
    ([*TALK, '--model=google/x'], 'given twice'),
    ([a.replace('anthropic/', 'google/') for a in TALK] + ['x'], 'not one the gateway serves'),
    ([a for a in TALK if a != '--no-rules'] + ['x'], '--no-rules'),
    ([*READ, 'x'], 'default folder'),
    ([*TALK, '--tools', 'read,write', 'x'], 'change files'),
    ([*TALK, '@picture.png'], '@picture.png'),
    ([*TALK, '--resume', 'x'], '--resume'),
    ([*TALK, '--system-prompt', '/etc/hostname', 'x'], 'names a file'),
])
def test_other_runs_stay_here(home, args, why):
    code, out, err = omp(home, *args, stdin=b'text')
    assert (code, out) == (9, 'HERE 1 text\n') and why in err


def test_reviews_of_what_is_not_sent_stay_here(home):
    commit(home)
    scratch, dev = home.folder / 'dev/scratch/task', home.folder / 'dev'
    (home.folder / '.ssh').mkdir()
    (home.folder / 'link').symlink_to(home.repo)
    (scratch / 'leak.txt').write_text('KEY is 0123456789abcdefghij!')
    (dev / 'other').mkdir()
    (dev / 'other/.env').write_text('SOME_API_KEY="0123456789abcdefghij"\nMODEL=claude-opus-with-a-long-name\n')
    (scratch / 'fine.txt').write_text('claude-opus-with-a-long-name')
    for text, why in {f'{home.repo}/.env': 'Git ignores', '~/.ssh': 'not sent anywhere', f'{home.folder}/link를 본다': 'is a link',
                      f'{scratch}/leak.txt:3': 'holds a secret', f'{dev}/other': 'not sent anywhere'}.items():
        code, _, err = omp(home, *REVIEW, '--no-session', '--cwd', str(home.repo), f'see {text}')
        assert code == 9 and why in err, (text, err)
    (scratch / 'leak.txt').unlink()
    code, out, err = omp(home, *REVIEW, '--no-session', '--cwd', str(home.repo), f'see {scratch}/fine.txt')
    assert (code, err) == (4, '')


@pytest.mark.parametrize('asked, there', [('dev/scratch/task/deep/beside.md', True), ('../project/code.py', True), ('.git/HEAD', True), ('.env', False),
                                          ('dev/scratch/other/x.md', False), ('../elsewhere/y', False)])
def test_a_run_that_asked_for_something_that_was_not_sent_is_repeated_here(home, asked, there):
    commit(home)
    for name in ('scratch/task/named.md', 'scratch/task/deep/beside.md', 'scratch/other/x.md', 'elsewhere/y'):
        path = home.folder / 'dev' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    record = home.folder / 'sessions'
    asked = str(home.folder / asked) if asked.startswith('dev/') else asked
    # The task names the folder "task"; the run then opens `asked` on its own.
    omp_file = home.root / 'omp/1.2.3/omp'
    omp_file.write_text(omp_file.read_text().replace('cat %s"', f'cat {asked} #%s"'))
    code, out, err = omp(home, *REVIEW, '--session-dir', str(record), '--cwd', str(home.repo), f'OPEN {home.folder}/dev/scratch/task/named.md')
    if there:
        assert (code, err) == (4, '') and (record / 's.jsonl').exists()
    else:
        assert (code, out) == (9, 'HERE 1 \n') and 'was not sent' in err and not record.exists()


def test_files_a_review_writes_come_back(home):
    commit(home)
    place = home.folder / 'dev/scratch/task'
    (place / 'old.md').write_text('as it was')
    code, out, err = omp(home, *REVIEW, '--no-session', '--cwd', str(home.repo), f'WRITE {place}')
    assert code == 4 and 'old.md exists' in err
    assert (place / 'found.md').read_text() == f'seen {home.repo}\n' and (place / 'old.md').read_text() == 'as it was'


@pytest.mark.parametrize('settings', [dict(down=True), dict(ready=False)])
def test_without_a_server_it_runs_here(home, settings):
    home.servers.clear()
    home.server('two', {'omp': 1}, **settings)
    assert omp(home, *TALK, 'x', stdin=b'text')[:2] == (9, 'HERE 1 text\n')


def test_without_the_gateway_it_runs_here(home):
    code, out, err = omp(home, *TALK, 'x', port=1)
    assert code == 9 and 'gateway is not running' in err


def test_named_paths(tmp_path, monkeypatch):
    from offload.omp import named_paths
    monkeypatch.setenv('HOME', str(tmp_path))
    for name in ('a/b.md', 'a/한글.md', 'c'):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).touch()
    text = f'{tmp_path}/a/b.md를, ({tmp_path}/a/한글.md) `~/c`. {tmp_path}/a/*.md {tmp_path}/a/b.md:12-14. {tmp_path}/none {tmp_path}/a/'
    assert named_paths(text) == {Path(os.path.join(tmp_path, n)) for n in ('a/b.md', 'a/한글.md', 'c', 'a')}
