"""Model runs: which ones leave, what goes with them, and that everything else runs here as before."""
import http.server
import json
import os
from pathlib import Path
import signal
import subprocess as sp
import tempfile
import threading

import pytest

from conftest import World, until
from test_job import supervisor

READ = ['-p', '--model', 'anthropic/claude-x:high', '--no-tools', '--no-skills', '--no-context-files', '--no-extensions', '--no-lsp', '--no-rules']
TALK = [*READ, '--no-session']
REVIEW = [*READ, '--tools', 'read,grep,glob,find,bash']

# Stands in for omp on the server: shows what a reviewing model would see there, and reports its calls as watch.ts does.
SERVER_OMP = r'''#!/bin/bash
last=${@: -1}
echo "args: $last"
echo "stdin: $(cat)"
for a; do [ "$prev" = --session-dir ] && out=$a; [ "$prev" = --extension ] && watch=$a; prev=$a; done
[ -z "$watch" ] || { [ -s "$watch" ] && printf '\0call {}\n'; }
[ -z "$out" ] || { mkdir -p "$out"; echo "{\"cwd\":\"$PWD\"}" >"$out/s.jsonl"; }
cat ~/.omp/agent/models.yml; echo
[ ! -d .git ] || { git status --porcelain; git log --format=%s; git diff; git diff --staged; }
for word in $last; do [[ $word != /* ]] || [ ! -f "$word" ] || { echo "file: $word"; cat "$word"; }; done
EXTRA
exit 4
'''


@pytest.fixture
def home(tmp_path, monkeypatch):
    world = World(tmp_path)
    world.root = world.server('one', {'omp': 2})
    monkeypatch.setenv('HOME', str(tmp_path))
    for name, text in {'.local/opt/omp-current/omp': '#!/bin/sh\necho omp/1.2.3\n',
                       '.local/opt/omp-run/omp': '#!/bin/sh\nprintf "%s\\n" "$@" >"$HOME/args"\necho "HERE $OFFLOAD_LOCAL $(cat)"\nexit 9\n'}.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True)
        path.write_text(text)
        path.chmod(0o755)
    omp = world.root / 'omp/1.2.3/omp'
    omp.parent.mkdir()
    omp.touch(0o755)
    world.does = lambda line='': omp.write_text(SERVER_OMP.replace('EXTRA', line))
    world.does()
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


def omp(home, *args, stdin=b'', port=None, begin=''):
    code = f'import offload.login, offload.omp; {begin}offload.login.GATEWAY = {port or home.port}; from offload.cli import main; sys.exit(main())'
    child = home.start('omp', '--', *args, code=code, stdin=sp.PIPE)
    out, err = child.communicate(stdin, timeout=60)
    return child.returncode, out.decode(), err.decode()


def test_a_run_without_tools_sends_only_its_text(home):
    code, out, err = omp(home, *TALK, 'a question about /home/x', stdin='긴 글'.encode())
    assert (code, err) == (4, '')
    assert out.startswith('args: a question about /home/x\nstdin: 긴 글\n')
    provider = json.loads(out.splitlines()[2])['providers']['anthropic']
    assert provider == {'transport': 'pi-native', 'baseUrl': f'http://127.0.0.1:{home.port}', 'apiKey': 'the-pass'}
    assert list((home.root / 'j').iterdir()) == []


def commit(home):
    (home.repo / '.gitignore').write_text('.env\nout/\nmade/\n')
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


def test_reviews_that_cannot_be_sent_stay_here(home):
    commit(home)
    scratch, dev = home.folder / 'dev/scratch/task', home.folder / 'dev'
    (home.folder / 'link').symlink_to(home.repo)
    (scratch / 'leak.txt').write_text('KEY is 0123456789abcdefghij!')
    (dev / 'other').mkdir()
    (dev / 'other/.env').write_text('EMPTY_KEY=\nSOME_API_KEY="0123456789abcdefghij"\nMODEL=claude-opus-with-a-long-name\n')
    (scratch / 'fine.txt').write_text('claude-opus-with-a-long-name SOME_API_KEY=')
    for cwd, text, why in ((home.repo, f'{home.folder}/link를 본다', 'is a link'), (home.repo, f'{scratch}/leak.txt:3', 'holds a secret'), (dev / 'other', 'x', 'is not sent')):
        code, _, err = omp(home, *REVIEW, '--no-session', '--cwd', str(cwd), f'see {text}')
        assert code == 9 and why in err, (text, err)
    (scratch / 'leak.txt').unlink()
    assert omp(home, *REVIEW, '--no-session', '--cwd', str(home.repo), f'see {scratch}/fine.txt')[::2] == (4, '')


def test_a_secret_in_an_old_commit_keeps_the_repository_here(home):
    commit(home)
    (home.folder / 'dev/other').mkdir()
    (home.folder / 'dev/other/.env').write_text('SOME_TOKEN=0123456789abcdefghij')
    run = lambda: omp(home, *REVIEW, '--no-session', '--cwd', str(home.repo), 'x')
    assert run()[0] == 4
    (home.repo / 'code.py').write_text('t = "0123456789abcdefghij"')
    home.git('commit', '-qam', 'oops')
    (home.repo / 'code.py').write_text('t = ""')
    home.git('commit', '-qam', 'gone')
    for _ in range(2):
        code, _, err = run()
        assert code == 9 and 'holds a secret' in err


def test_named_places_that_are_not_sent_are_told_and_move_the_run_only_when_opened(home):
    commit(home)
    big = home.folder / 'dev/scratch/big'
    for path in (home.folder / '.dori/state/x', home.folder / '.dori/briefs/a.md', home.folder / '.dori/briefs/b.md', big / '1', big / '2', big / 'part/3'):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'text of {path.name}')
    text = f'read ~/.dori/briefs/a.md and {big}/part, stay away from ~/.dori/state and {home.repo}/.env'
    show = 'echo "TREE $(cd ../../..; find . -path "*/dori/*" -o -path "*.dori/*" -o -path "*scratch/big/*" | sort | tr "\\n" " ")"; for a; do [ "$p" = --append-system-prompt ] && echo "NOTE $a"; p=$a; done; '
    def run(call):
        home.does(show + CALL.format(call=json.dumps({'command': call}), then=0))
        return omp(home, *REVIEW, '--no-session', '--cwd', str(home.repo), text, begin='offload.omp.FILES = 1; ')
    code, out, err = run('cat ~/.dori/briefs/a.md')
    assert (code, err) == (4, '')
    assert 'briefs/a.md' in out.split('TREE ')[1] and 'part/3' in out.split('TREE ')[1]
    note = out.split('NOTE ')[1]
    assert all(str(p) in note for p in (home.folder / '.dori/state', home.repo / '.env')) and 'briefs/b.md' not in out and 'big/1' not in out
    for call in ('cat ~/.dori/state/x', f'ls {big}', 'cat .env', 'cat ~/.dori/briefs/b.md'):
        assert run(call)[0] == 9, call
    text = f'read {big}'
    assert 'too large' in run('true')[2]


@pytest.mark.parametrize('line', ['ssh host true', 'bash -c "scp a b:"', 'crontab -l 2>/dev/null'])
def test_programs_that_only_work_here_move_the_run_here(home, line):
    commit(home)
    home.does(f'{line} & until [ -s "$OFFLOAD_NEEDS" ]; do sleep .05; done; printf "\\000needs %s\\n" "$(cat "$OFFLOAD_NEEDS")"; wait; echo NEVER')
    code, out, err = omp(home, *REVIEW, '--no-session', '--cwd', str(home.repo), 'x')
    assert code == 9 and 'works only here' in err and 'NEVER' not in out


def test_offload_run_inside_a_review_runs_in_place(home):
    commit(home)
    home.does("offload run --mem 3 -- sh -c 'echo IN $(pwd) $1' x 'a b'; echo code $?; offload servers 2>/dev/null; echo code $?")
    code, out, err = omp(home, *REVIEW, '--no-session', '--cwd', str(home.repo), 'x')
    assert (code, err) == (4, '') and f'IN {home.repo} a b\ncode 0\ncode 125\n' in out


def test_no_temporary_folder_is_left(home, monkeypatch):
    commit(home)
    place = home.folder / 'tmp'
    place.mkdir()
    monkeypatch.setenv('TMPDIR', str(place))
    for port in (home.port, 1):
        omp(home, *REVIEW, '--no-session', '--cwd', str(home.repo), 'x', port=port)
        assert list(place.iterdir()) == []


CALL = "printf '\\0call %s\\n' '{call}'; sleep {then}"


@pytest.mark.parametrize('command, sent', [
    ('cat {task}/deep/beside.md', True), ('cat ../project/code.py', True), ('cd .. && cat project/code.py', False), ('cat .git/HEAD', True), ('cat gone.txt', True), ('cat {home}/dev/gone', False),
    ('grep -r x . --exclude-dir=out', True), ('echo x > /tmp/y', True),
    ('ls {task}; ls ..', False), ('cd {home}/dev; grep -rn x --include=*.py .', False), ('ls {home}/dev/scratch', False),
    ('cat $HOME/dev/elsewhere/y', False), ('cat "${{HOME}}/dev/elsewhere/y"', False), ('ls ~', False), ('cat {task}/side.md', False),
    ('echo x > out/new.md', False), ('echo x > {home}/result.md', False), ('echo x > ../project/fresh/new.md', True), ('grep -rn a/b/c .', True),
    ('cat .env', False), ('cat {home}/dev/scratch/other/x.md', False), ('cat ../elsewhere/y', False), ('cd {home}/dev/second; cat log/run.txt', False),
    ('ls {home}/dev/second && cat log/run.txt', False), ('cat {task}/link.md', False)])
def test_a_run_that_asks_for_something_that_was_not_sent_moves_here_at_once(home, command, sent):
    commit(home)
    for name in ('scratch/task/named.md', 'scratch/task/deep/beside.md', 'scratch/other/x.md', 'elsewhere/y', 'second/log/run.txt', 'second/.gitignore', 'project/out/x'):
        path = home.folder / 'dev' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('log/\n')
    sp.run('git init -q; git add .; git -c user.name=t -c user.email=t@t commit -qm a', shell=True, cwd=home.folder / 'dev/second', check=True)
    task, record = home.folder / 'dev/scratch/task', home.folder / 'sessions'
    (task / 'link.md').symlink_to(task / 'named.md')
    (task / 'side.md').symlink_to('../other/x.md')
    home.does(CALL.format(call=json.dumps({'command': command.format(home=home.folder, task=task)}), then=0 if sent else 1000))
    code, out, err = omp(home, *REVIEW, '--session-dir', str(record), '--cwd', str(home.repo), f'see {task}/named.md and {home.folder}/dev/second/.gitignore')
    if sent:
        assert (code, err) == (4, '') and '\0' not in out and (record / 's.jsonl').exists()
    else:
        assert (code, out) == (9, 'HERE 1 \n') and 'was not sent' in err
        # It goes on from its own record, with its own options and without its first message.
        args = (home.folder / 'args').read_text()
        assert args.startswith('\n'.join(REVIEW)) and f'--cwd\n{home.repo}\n--resume\n{record}/s.jsonl\nThis run began' in args and 'named.md' not in args
        assert f'"cwd":"{home.repo}"' in (record / 's.jsonl').read_text()
    assert list((home.root / 'j').iterdir()) == []


@pytest.mark.parametrize('command, sent', [('ls {task}', False), ('grep -rn x {task}/', False), ('cat {task}/named.md', True), ('cat {task}/b1.md', False)])
def test_a_folder_that_went_in_part_does_not_count_as_sent(home, command, sent):
    commit(home)
    task = home.folder / 'dev/scratch/task'
    for name in ('named.md', 'b1.md', 'b2.md', 'b3.md'):
        (task / name).write_text('x')
    home.does(CALL.format(call=json.dumps({'command': command.format(task=task)}), then=0))
    code, _, err = omp(home, *REVIEW, '--no-session', '--cwd', str(home.repo), f'see {task}/named.md', begin='offload.omp.FILES = 3; ')
    assert (code, 'was not sent' in err) == ((4, False) if sent else (9, True))


def test_a_moved_run_without_a_record_begins_again_with_its_input(home):
    commit(home)
    home.does('echo new >../scratch/task/n.md; ' + CALL.format(call='{"command":"cat .env"}', then=1000))
    code, out, _ = omp(home, *REVIEW, '--no-session', '--cwd', str(home.repo), f'see {home.folder}/dev/scratch/task', stdin=b'text')
    assert (code, out) == (9, 'HERE 1 text\n') and '--resume' not in (home.folder / 'args').read_text()
    assert (home.folder / 'dev/scratch/task/n.md').read_text() == 'new\n'


@pytest.mark.parametrize('known', [True, False])
def test_a_record_with_pictures_is_taken_up_only_with_them(home, known):
    commit(home)
    seen, blobs = 'a' * 64, home.folder / '.omp19/agent/blobs'
    blobs.mkdir(parents=True)
    if known:
        (blobs / seen).touch()
    record = home.folder / 'sessions'
    home.does(f'echo "blob:sha256:{seen}" >>"$out/s.jsonl"; ' + CALL.format(call='{"command":"cat .env"}', then=1000))
    code, out, _ = omp(home, *REVIEW, '--session-dir', str(record), '--cwd', str(home.repo), 'x', stdin=b'text')
    assert code == 9 and out == ('HERE 1 \n' if known else 'HERE 1 text\n')
    assert ('--resume' in (home.folder / 'args').read_text()) == (record / 's.jsonl').exists() == known


@pytest.mark.parametrize('line', ['rm "$out/s.jsonl"', 'cp "$out/s.jsonl" "$out/t.jsonl"'])
def test_only_the_runs_own_record_is_taken_up(home, line):
    commit(home)
    record = home.folder / 'sessions'
    record.mkdir()
    (record / 'old.jsonl').write_text('another run')
    home.does(line + '; ' + CALL.format(call='{"command":"cat .env"}', then=1000))
    assert omp(home, *REVIEW, '--session-dir', str(record), '--cwd', str(home.repo), 'x', stdin=b'text')[:2] == (9, 'HERE 1 text\n')
    assert '--resume' not in (home.folder / 'args').read_text() and [p.name for p in record.iterdir()] == ['old.jsonl']


def test_a_stop_that_comes_after_the_end_does_not_cut_the_fetching_short(home):
    commit(home)
    late = """import offload.job as j, time; send, rsync = j.Beat.send, j.rsync
def slow(self, channel, message): time.sleep(.5 if 'stop' in message else 0); send(self, channel, message)
def fetch(*args, **kwargs): time.sleep(.3 if any('/out/' in a for a in args[3]) else 0); return rsync(*args, **kwargs)
j.Beat.send, j.rsync = slow, fetch"""
    home.does(CALL.format(call='{"command":"cat .env"}', then=0))
    code, _, err = omp(home, *REVIEW, '--session-dir', str(home.folder / 'sessions'), '--cwd', str(home.repo), 'x', begin=f'exec({late!r}); ')
    assert code == 9 and 'failed' not in err and '--resume' in (home.folder / 'args').read_text()


def test_a_run_whose_calls_are_not_reported_is_repeated_here(home):
    commit(home)
    (home.root / 'omp/1.2.3/omp').write_text('#!/bin/sh\necho answer\n')
    code, out, err = omp(home, *REVIEW, '--no-session', '--cwd', str(home.repo), 'x')
    assert code == 9 and 'were not reported' in err and 'answer' not in out


def test_what_a_review_writes_comes_back_and_nothing_else_changes(home):
    commit(home)
    task = home.folder / 'dev/scratch/task'
    for name in ('result.md', 'busy.md', 'unread.md'):
        (task / name).write_text('round 1')
    task.chmod(0o711)
    (home.folder / 'notes').mkdir()
    folders = (home.folder, home.folder / 'dev', home.folder / 'dev/scratch', task, home.repo, home.folder / 'notes')
    before = [p.stat().st_mode for p in folders]
    home.does(f"""cd ../scratch; echo "$OLDPWD" >task/found.md; echo round 2 >task/result.md; echo round 2 >task/busy.md
        echo edited >{task}/busy.md   # meanwhile, here
        mkdir -p new/deep task/fx/.git ../../notes; echo 1 >new/deep/a; echo 1 >task/fx/x; echo 4 >../../notes/n.md
        echo 2 >"$OLDPWD/b"; echo 3 >"$OLDPWD/.env"; echo 3 >"$OLDPWD/code.py"; echo 5 >~/lost.md; mkdir "$OLDPWD/made"; echo 5 >"$OLDPWD/made/x"; echo 6 >$'new/\\377.txt' """)
    record = home.folder / 'sessions'
    code, out, err = omp(home, *REVIEW, '--session-dir', str(record), '--cwd', str(home.repo), f'write to {task}/found.md and {home.folder}/notes/n.md')
    assert code == 4 and 'busy.md changed here meanwhile' in err and 'not a working Git tree' in err
    assert 'code.py changed here meanwhile' in err and 'not brought back: lost.md' in err and 'made/' in err
    texts = {p.name: p.read_text() for p in task.iterdir() if p.is_file()}
    assert texts == {'found.md': f'{home.repo}\n', 'result.md': 'round 2\n', 'busy.md': 'edited\n', 'unread.md': 'round 1'}
    assert (home.folder / 'dev/scratch/new/deep/a').read_text() == '1\n' and (home.repo / 'b').read_text() == '2\n'
    assert (home.folder / 'notes/n.md').read_text() == '4\n' and json.loads((record / 's.jsonl').read_text()) == {'cwd': str(home.repo)}
    assert (home.repo / '.env').read_text() == 'KEY=secret' and (home.repo / 'code.py').read_text() == 'three\n'
    assert [p.stat().st_mode for p in folders] == before


def test_too_many_new_files_repeat_the_run_here(home):
    commit(home)
    home.does('mkdir ../scratch; cd ../scratch; for i in $(seq 5001); do : >f$i; done')
    code, _, err = omp(home, *REVIEW, '--no-session', '--cwd', str(home.repo), 'x')
    assert code == 9 and 'could not be brought back' in err and not list((home.folder / 'dev/scratch').glob('f*'))


@pytest.mark.parametrize('place', ['/tmp/no-such-folder/new.md', '{repo}/out/new.md'])
def test_results_that_would_not_come_back_keep_the_run_here(home, place):
    commit(home)
    assert omp(home, *REVIEW, '--no-session', '--cwd', str(home.repo), f'write to {place.format(repo=home.repo)}')[0] == 9


def test_an_empty_named_folder_exists_there(home):
    commit(home)
    (home.folder / 'dev/scratch/task/out').mkdir()
    home.does('cd ../scratch/task/out && echo THERE')
    assert 'THERE' in omp(home, *REVIEW, '--no-session', '--cwd', str(home.repo), f'write to {home.folder}/dev/scratch/task/out')[1]


@pytest.mark.parametrize('broken', ['git init -q sub', 'mkdir sub; echo "gitdir: /nowhere/.git/worktrees/x" >sub/.git'])
def test_broken_repositories_stay_here(home, broken):
    commit(home)
    task = home.folder / 'dev/scratch/task'
    (task / 'note.md').touch()
    sp.run(broken, shell=True, cwd=task, check=True)
    assert omp(home, *REVIEW, '--no-session', '--cwd', str(home.repo), f'see {task}/note.md', stdin=b'text')[:2] == (9, 'HERE 1 text\n')


def test_a_file_outside_the_home_folder_stays_here(home):
    commit(home)
    with tempfile.NamedTemporaryFile(dir='/tmp') as file:
        code, _, err = omp(home, *REVIEW, '--no-session', '--cwd', str(home.repo), f'see {file.name}')
        assert code == 9 and 'is not sent' in err


def running(home):
    return until(lambda: [j for j in (home.root / 'j').iterdir() if (j / 'start').exists()])[0]


def tunnels(home):
    """Processes of the ssh stand-in that carry a tunnel."""
    found = []
    for proc in Path('/proc').iterdir():
        try:
            if proc.name.isdigit() and str(home.root.parent) == os.readlink(proc / 'cwd') and (proc / 'cmdline').read_bytes() == b'cat\0':
                found.append(proc.name)
        except OSError:
            pass
    return found


def begin(home, *args):
    code = f'import offload.login; offload.login.GATEWAY = {home.port}; from offload.cli import main; sys.exit(main())'
    return home.start('omp', '--', *args, code=code, stdin=sp.PIPE, start_new_session=True)


def test_nothing_is_left_when_the_caller_kills_it(home):
    home.does('sleep 1000')
    child = begin(home, *TALK, 'x')
    child.stdin.close()
    running(home)
    assert until(lambda: tunnels(home))
    os.killpg(child.pid, signal.SIGKILL)
    child.wait()
    until(lambda: not tunnels(home) and not list((home.root / 'j').iterdir()))


@pytest.mark.parametrize('mode', ['text', 'json'])
def test_a_lost_run_starts_again_here(home, mode):
    home.does('sleep 1000')
    child = begin(home, *TALK, '--mode', mode, 'x')
    child.stdin.close()
    os.kill(supervisor(home.root, running(home).name), signal.SIGKILL)
    out, err = child.stdout.read(), child.stderr.read()
    assert child.wait() == 9 and b'result is unknown' in err and out.endswith(b'HERE 1 \n')
    assert (out == b'HERE 1 \n') == (mode == 'text')


@pytest.mark.parametrize('settings', [dict(down=True), dict(ready=False)])
def test_without_a_server_it_runs_here(home, settings):
    home.servers.clear()
    home.server('two', {'omp': 1}, **settings)
    assert omp(home, *TALK, 'x', stdin=b'text')[:2] == (9, 'HERE 1 text\n')


def test_without_the_gateway_it_runs_here(home):
    code, out, err = omp(home, *TALK, 'x', port=1)
    assert code == 9 and 'gateway is not running' in err


def test_named_paths(tmp_path, monkeypatch):
    from offload import omp
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setattr(omp, 'LOOSE', (tmp_path / 'loose',))
    for name in ('a/b.md', 'a/한글.md', 'c', 'loose/x/y'):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).touch()
    text = f'{tmp_path}/a/b.md를, ({tmp_path}/a/한글.md) `~/c`. {tmp_path}/a/*.md {tmp_path}/a/b.md:12-14. {tmp_path}/none {tmp_path}/a/ {tmp_path}/loose/none {tmp_path}/loose/x/new.md /etc/hostname'
    found, missing = omp.named_paths(text)
    assert missing == {tmp_path / 'none', tmp_path / 'loose/none', tmp_path / 'loose/x/new.md'}
    assert found == {Path(os.path.join(tmp_path, n)) for n in ('a/b.md', 'a/한글.md', 'c', 'a')}
