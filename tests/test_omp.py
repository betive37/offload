"""Model runs: which ones leave, that their tools work here, and that everything else runs here as before."""
import base64
import contextlib
import glob
import http.server
import json
import os
from pathlib import Path
import signal
import subprocess as sp
import threading

import pytest

from conftest import HOME, World, until
from offload.config import env_name
from test_job import supervisor

READ = ['-p', '--model', 'anthropic/claude-x:high', '--no-skills', '--no-context-files', '--no-extensions', '--no-lsp', '--no-rules']
TALK = [*READ, '--no-tools', '--no-session']
REVIEW = [*READ, '--no-tools', '--tools', 'read,grep,glob,find,bash']

# Stands in for omp on the server. `call <tool> <json>` does what remote.ts does with a tool call.
SERVER_OMP = r'''#!/bin/bash
last=${@: -1}
echo "args: $last"
echo "stdin: $(cat)"
for a; do [ "$prev" = --session-dir ] && out=$a; [ "$prev" = --append-system-prompt ] && echo "told: $a"; prev=$a; done
[ -z "$out" ] || { mkdir -p "$out"; echo record >"$out/s.jsonl"; }
cat ~/.omp/agent/models.yml; echo
read -r port word pass <<<$OFFLOAD_TOOLS
call() { curl -sS --fail-with-body -H "x-word: $word" -d "[\"$1\",$2]" "http://127.0.0.1:$port/" || kill -9 $$; echo; }
[ -z "$OFFLOAD_TOOLS" ] || START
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
    world.does = lambda line='', start='call begin {} >/dev/null': omp.write_text(SERVER_OMP.replace('START', start).replace('EXTRA', line))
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


def test_a_review_leaves_and_its_tools_work_here(home):
    record = home.folder / 'sessions'
    home.does("""call bash '{"command":"pwd; cat .env; export A=5"}'; call bash '{"command":"echo $A"}'; call bash '{"command":"cat /proc/self/cgroup"}'""")
    code, out, err = omp(home, *REVIEW, '--session-dir', str(record), '--cwd', str(home.repo), 'review it')
    assert (code, err) == (4, '')
    texts = [json.loads(line)['content'][0]['text'] for line in out.splitlines() if line.startswith('{"content"')]
    assert texts[:2] == [f'{home.repo}\nKEY=secret', '5']
    assert 'batch-omp.slice' in texts[2] or not Path(f'/run/user/{os.getuid()}/bus').exists()
    assert f'in the folder {home.repo};' in out and (record / 's.jsonl').read_text() == 'record\n'
    assert list((home.root / 'j').iterdir()) == []


def in_memory():
    return set(glob.glob('/dev/shm/offload-*'))


def test_the_files_of_a_run_are_in_memory_only_and_private(home):
    """What its tools show is in its session record. Nothing of the run may lie on the server's disk."""
    before = in_memory()
    # Search the whole server login folder, including this script, without matching the script itself.
    home.does("""call bash '{"command":"echo sh''own"}' >>"$out/s.jsonl"; pwd; stat -c %a ../; echo "$HOME $TMPDIR"; """
              + f"""grep -rl 'sh[o]wn' "$out" "{home.root.parent}" """)
    record = home.folder / 'sessions'
    code, text, err = omp(home, *REVIEW, '--session-dir', str(record), '--cwd', str(home.repo), 'x')
    assert (code, err) == (4, '')
    out = text.splitlines()
    place = next(line for line in out if line.startswith('/dev/shm/offload-')).removesuffix('/out')
    assert out[-3:] == ['700', f'{place}/home {place}/t', f'{place}/out/s.jsonl'] and 'shown' in (record / 's.jsonl').read_text()
    assert in_memory() == before and list((home.root / 'j').iterdir()) == []
    assert sp.run(['grep', '-rl', 'shown', home.root.parent]).returncode == 1


def test_a_run_that_fills_the_memory_ends_and_starts_again_here(home):
    before = in_memory()
    for then in ('sleep 1000', 'exit 0'):
        home.does(f'head -c 201M /dev/zero >"$HOME/big"; {then}')
        code, out, err = omp(home, *TALK, 'x')
        assert (code, out) == (9, 'HERE 1 \n') and 'more than 200 MB of memory' in err and in_memory() == before


def test_the_setting_for_long_runs_goes_along(home, monkeypatch):
    monkeypatch.setenv('PI_CODING_AGENT_DIR', str(home.folder))
    (home.folder / 'config.yml').write_text('theme: x\ncompaction:\n  modelThresholds:\n    anthropic/*: f200000\nother:\n  word: WORDS\n')
    home.does('cat ~/.omp/agent/config.yml')
    out = omp(home, *TALK, 'x')[1]
    assert out.endswith('compaction:\n  modelThresholds:\n    anthropic/*: f200000\n') and 'WORDS' not in out


@pytest.mark.parametrize(('here', 'there'), [('2700000', '2700000'), ('0', '0'), ('1; id', 'none'), ('', 'none')])
def test_the_wait_for_a_first_word_goes_along(home, monkeypatch, here, there):
    monkeypatch.setenv('PI_STREAM_FIRST_EVENT_TIMEOUT_MS', here)
    home.does('echo wait: ${PI_STREAM_FIRST_EVENT_TIMEOUT_MS-none}')
    assert f'wait: {there}\n' in omp(home, *TALK, 'x')[1]


def test_what_a_dead_supervisor_left_in_memory_is_removed(home):
    before = in_memory()
    left = home.root / 'j' / f'dead{os.getpid():04x}'[-8:]
    left.mkdir()
    (left / 'lock').touch()
    (left / 'job.json').write_text(json.dumps(dict(kind='omp', mem=1, env=env_name(), omp='1.2.3', what='x')))
    place = Path(f'/dev/shm/offload-{left.name}')
    (place / 'out').mkdir(parents=True)
    (place / 'out/s.jsonl').write_text('record')
    sleeper = sp.Popen(['env', '-i', 'sleep', '1000'], cwd=place)   # has cleared its environment
    assert omp(home, *TALK, 'x')[0] == 4 and sleeper.wait(5) == -signal.SIGKILL and in_memory() == before and not left.exists()


@pytest.mark.parametrize('args, why', [
    ([*TALK, '--model=google/x'], 'given twice'),
    ([a.replace('anthropic/', 'google/') for a in TALK] + ['x'], 'not one the gateway serves'),
    ([a for a in TALK if a != '--no-rules'] + ['x'], '--no-rules'),
    ([*READ, '--no-tools', 'x'], 'default folder'),
    ([*TALK, '--tools', 'read,write', 'x'], 'change files'),
    ([*TALK, '@picture.png'], 'argument 11 '),
    ([*TALK, '--resume', 'x'], 'argument 11 '),
    ([*TALK, '--system-prompt', '/etc/hostname', 'x'], 'names a file'),
    ([*READ, '--no-session', 'x'], 'without --no-tools'),
    ([*REVIEW, '--no-session', '--cwd', '/no/such', 'x'], 'not a folder'),
])
def test_other_runs_stay_here(home, args, why):
    code, out, err = omp(home, *args, stdin=b'text')
    assert (code, out) == (9, 'HERE 1 text\n') and why in err


def test_no_part_of_a_prompt_is_in_a_message(home):
    for word in ('- first point: words', '-words', '--other=words', '@words'):
        code, _, err = omp(home, *TALK, word)
        assert code == 9 and 'argument 11 is' in err and 'words' not in err


def test_with_tools_turned_off_such_runs_are_as_before(home):
    off = "import offload.omp; offload.omp.tools_here = lambda: False; "
    code, out, err = omp(home, *REVIEW, '--no-session', 'x', stdin=b'text', begin=off)
    assert (code, out) == (9, 'HERE 1 text\n') and 'turned off' in err
    assert (home.folder / 'args').read_text().splitlines() == [*REVIEW, '--no-session', 'x']
    assert omp(home, *TALK, 'x', begin=off)[0] == 4


def test_an_omp_that_did_not_take_our_tools_has_no_model_and_runs_here(home):
    home.does('grep -o "apiKey[^}]*" ~/.omp/agent/models.yml >&2', start=':')
    code, out, err = omp(home, *REVIEW, '--no-session', '--cwd', str(home.repo), 'x', stdin=b'text')
    assert (code, out) == (9, 'HERE 1 text\n') and 'did not take the tools' in err and 'apiKey": "OFFLOAD_PASS"' in err and 'the-pass' not in err
    assert (home.folder / 'args').read_text().splitlines() == [*REVIEW, '--no-session', '--cwd', str(home.repo), 'x']


@pytest.mark.parametrize('mode', ['text', 'json'])
def test_a_reader_that_goes_away_does_not_start_the_run_again(home, mode):
    go = home.fifo('go')
    home.does(f'read -r _ <{go}; echo later')
    child = begin(home, *TALK, '--mode', mode, 'x')
    with go.open('w'):
        child.stdout.close()
    assert child.wait(20) == 141 and b'runs here' not in child.stderr.read()


def running(home):
    return until(lambda: [j for j in (home.root / 'j').iterdir() if (j / 'start').exists()])[0]


def processes(fits):
    """The processes for which fits(their folder in /proc) holds."""
    found = []
    for proc in Path('/proc').iterdir():
        with contextlib.suppress(OSError):   # some end while we look
            if proc.name.isdigit() and fits(proc):
                found.append(int(proc.name))
    return found


def tunnels(home):
    """Processes of the ssh stand-in that carry a tunnel."""
    return processes(lambda p: os.readlink(p / 'cwd') == str(home.root.parent) and (p / 'cmdline').read_bytes() == b'cat\0')


def helpers(home):
    """Tool helpers of this test, which are told apart by their HOME."""
    return processes(lambda p: os.fsencode(HOME / 'offload/tools.py') in (p / 'cmdline').read_bytes().split(b'\0')
                     and f'HOME={home.folder}'.encode() in (p / 'environ').read_bytes().split(b'\0'))


def begin(home, *args):
    code = f'import offload.login; offload.login.GATEWAY = {home.port}; from offload.cli import main; sys.exit(main())'
    return home.start('omp', '--', *args, code=code, stdin=sp.DEVNULL, start_new_session=True)


def test_nothing_is_left_when_the_caller_kills_it(home):
    """Neither there nor here, where a command had just begun and another had left a server behind."""
    fifo = home.fifo('fifo')
    home.does(f"""call bash '{{"command":"exec 5>{fifo}; echo up >&5; setsid sleep 1000 & sleep 1000"}}'""")
    child = begin(home, *REVIEW, '--no-session', '--cwd', str(home.repo), 'x')
    pipe = open(fifo)
    assert pipe.readline() == 'up\n' and until(lambda: tunnels(home)) and helpers(home)
    os.killpg(child.pid, signal.SIGKILL)
    child.wait()
    assert pipe.read() == ''
    until(lambda: not tunnels(home) and not helpers(home) and not list((home.root / 'j').iterdir()))


@pytest.mark.parametrize('mode', ['text', 'json'])
def test_a_lost_run_starts_again_here(home, mode):
    home.does('sleep 1000')
    child = begin(home, *TALK, '--mode', mode, 'x')
    os.kill(supervisor(home.root, running(home).name), signal.SIGKILL)
    out, err = child.stdout.read(), child.stderr.read()
    assert child.wait() == 9 and b'result is unknown' in err and out.endswith(b'HERE 1 \n')
    assert (out == b'HERE 1 \n') == (mode == 'text')


@pytest.mark.parametrize('break_it', ['tunnel', 'helper', 'supervisor', 'omp'])
@pytest.mark.parametrize('ran', [True, False])
def test_whatever_breaks_a_review_starts_again_here_after_its_commands_ended(home, monkeypatch, break_it, ran):
    """Also when no tool call would come after that."""
    place = home.folder / 'tmp'
    place.mkdir()
    monkeypatch.setenv('TMPDIR', str(place))
    fifo = home.fifo('fifo')
    first = f"""call bash '{{"command":"exec 5>{fifo}; echo up >&5; setsid sleep 1000 & exit"}}'""" if ran else f'echo up >{fifo}'
    home.does(f'{first}; sleep 1000')
    child = begin(home, *REVIEW, '--no-session', '--cwd', str(home.repo), 'x')
    pipe = open(fifo)
    assert pipe.readline() == 'up\n'
    job = running(home).name
    victim = {'tunnel': tunnels, 'helper': helpers, 'supervisor': lambda _: [supervisor(home.root, job)],
              'omp': lambda _: processes(lambda p: (p / 'cmdline').read_bytes().startswith(b'/bin/bash\0' + os.fsencode(home.root)))}[break_it](home)[0]
    os.kill(victim, signal.SIGKILL)
    out, err = child.communicate(timeout=30)
    assert (child.returncode, out) == (9, b'HERE 1 \n'), err
    assert pipe.read() == '' and list(place.iterdir()) == []
    if break_it != 'helper':   # it alone knows whether a command ran
        assert ('An earlier attempt' in (home.folder / 'args').read_text()) == ran
    until(lambda: not list((home.root / 'j').iterdir()))


@pytest.mark.parametrize('settings', [dict(down=True), dict(ready=False)])
def test_without_a_server_it_runs_here(home, settings):
    home.servers.clear()
    home.server('two', {'omp': 1}, **settings)
    assert omp(home, *TALK, 'x', stdin=b'text')[:2] == (9, 'HERE 1 text\n')


def test_without_the_gateway_it_runs_here(home):
    code, out, err = omp(home, *TALK, 'x', port=1)
    assert code == 9 and 'gateway is not running' in err


def test_no_temporary_folder_is_left(home, monkeypatch):
    place = home.folder / 'tmp'
    place.mkdir()
    monkeypatch.setenv('TMPDIR', str(place))
    home.does("""call bash '{"command":"seq 100000"}'""")
    for port in (home.port, 1):
        omp(home, *REVIEW, '--no-session', '--cwd', str(home.repo), 'x', port=port)
        until(lambda: not list(place.iterdir()))
