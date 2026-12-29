"""The helper that runs a remote model's tool calls here: the rule table T1-T6 of the design, over every small case."""
import base64
import http.client
from itertools import product
import json
import os
from pathlib import Path
import signal
import subprocess as sp
import sys
import time

import pytest

from conftest import HOME, until

WORD = 'open-sesame'
# Stands in for omp here: answers as native.ts does, or as `omp find` does.
OMP = '''#!/usr/bin/python3
import json, os, sys
if sys.argv[1] == 'find':
    print(sys.argv[2:]); sys.exit()
tool, args, cwd, answer = json.loads(os.environ['OFFLOAD_CALL'])
if args.get('path') != 'silent':
    text = f'{tool} {args} {cwd}'
    open(answer, 'w').write(json.dumps(dict(content=[dict(type='text', text=text)], details=dict(meta=dict(limits=dict(resultLimit=200)), shown='x'))))
os.kill(os.getpid(), 9)
'''


class Helper:
    def __init__(self, tmp_path):
        self.folder, self.tmp = tmp_path / 'work', tmp_path / 'tmp'
        self.folder.mkdir()
        self.tmp.mkdir()
        omp = tmp_path / '.local/opt/omp-run/omp'
        omp.parent.mkdir(parents=True)
        omp.write_text(OMP)
        omp.chmod(0o755)
        self.child = sp.Popen([sys.executable, '-I', HOME / 'offload/tools.py'], stdin=sp.PIPE, stdout=sp.PIPE, start_new_session=True,
                              env={**os.environ, 'HOME': str(tmp_path), 'TMPDIR': str(self.tmp)})
        self.child.stdin.write(json.dumps(dict(cwd=str(self.folder), model='m/x', word=WORD)).encode() + b'\n')
        self.child.stdin.flush()
        port, folder = self.child.stdout.readline().split()
        self.port, self.place = int(port), Path(folder.decode())

    def ask(self, tool, word=WORD, **args):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=30)
        conn.request('POST', '/', json.dumps([tool, args]), {'x-word': word})
        return conn

    def call(self, tool, **args):
        return json.loads(self.ask(tool, **args).getresponse().read())

    def text(self, tool, **args):
        return self.call(tool, **args)['content'][0]['text']

    def close(self):
        self.child.stdin.close()
        ran = self.child.stdout.read()
        assert self.child.wait(20) == 0 and list(self.tmp.iterdir()) == []
        return int(ran)


@pytest.fixture
def helper(tmp_path):
    helper = Helper(tmp_path)
    yield helper
    if helper.child.poll() is None:
        helper.close()


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


ENDS = {'zero': 'exit 0', 'three': 'exit 3', 'killed': 'kill -9 $$', 'late': 'sleep 1000', 'cancelled': 'sleep 1000'}
LEAVES = {'nothing': '', 'child': 'sleep 1000 & echo $! >{fifo};', 'daemon': "setsid bash -c 'echo $$ >{fifo}; exec sleep 1000' &"}
PRINTS = {'nothing': '', 'little': 'echo word;', 'much': 'seq 100000;'}


def table_t(end, leave, output):
    """(answered, isError, what the answer ends with, does the process left behind outlive the call)"""
    outlives = leave == 'daemon' or leave == 'child' and end not in ('late', 'cancelled')
    if end == 'cancelled':
        return False, None, None, outlives
    text = {'nothing': '(no output, exit code 0)' if end == 'zero' else '(no output)', 'little': 'word', 'much': '99999\n100000'}[output]
    note = {'zero': '', 'three': '\n\n[exit code 3]', 'killed': '\n\n[exit code 137]', 'late': '\n\n[stopped: it took longer than 1 seconds]'}[end]
    return True, end != 'zero', text + note, outlives


def test_every_way_a_command_can_end(helper):
    left = []
    for number, (end, leave, output) in enumerate(product(ENDS, LEAVES, PRINTS)):
        answered, wrong, last, outlives = table_t(end, leave, output)
        fifo, begun = helper.folder / f'fifo{number}', helper.folder / f'begun{number}'
        os.mkfifo(fifo)
        os.mkfifo(begun)
        command = PRINTS[output] + LEAVES[leave].format(fifo=fifo) + (f'echo up >{begun};' if end == 'cancelled' else '') + ENDS[end]
        conn = helper.ask('bash', command=command, **({'timeout': 1} if end == 'late' else {}))
        pid = int(open(fifo).readline()) if leave != 'nothing' else None
        if end == 'cancelled':
            assert open(begun).readline() == 'up\n'
            conn.close()
        else:
            answer = json.loads(conn.getresponse().read())
            text = answer['content'][0]['text']
            assert answer['isError'] == wrong and text.endswith(last), (end, leave, output, text[-200:])
            assert len(text) < 45000 and text.startswith('1\n2\n' if output == 'much' else last)
            if output == 'much':
                path = text.partition('bytes are in ')[2].partition(' ')[0]
                assert open(path).read().startswith('1\n2\n') and helper.text('bash', command=f'wc -l <{path}') == '100000'
        if pid and outlives:
            assert alive(pid), (end, leave, output)
            left.append(pid)
        elif pid:
            until(lambda: not alive(pid))
    assert len(left) == 12 + 3 * 1 + 9
    assert helper.close() == len(ENDS) * 9 + 12
    assert not any(map(alive, left))


def test_a_shell_goes_on_where_the_last_one_ended(helper):
    helper.call('bash', command="export A='x y'; b=(1 2); f() { echo f$1; }; cd /; set -eu; shopt -s nullglob; false; echo never")
    assert helper.text('bash', command='echo "$A ${b[1]}"; f 1; pwd; bash -c \'echo "$A"\'; echo $-; shopt nullglob; false; echo on') == \
        f'x y 2\nf1\n{helper.folder}\nx y\nhBc\nnullglob       \ton\non'
    helper.call('bash', command='A=lost; sleep 1000', timeout=1)
    assert helper.text('bash', command='echo "$A"') in ('x y', 'lost')
    assert helper.text('bash', command='if') .endswith('[exit code 2]') and helper.text('bash', command='read x; echo "$?"') == '1'


def test_aliases_and_exported_functions_are_taken_over(helper):
    helper.call('bash', command="alias mark='echo YES'; f() { echo F; }; export -f f")
    assert helper.text('bash', command='mark; bash -c f') == 'YES\nF'


@pytest.mark.parametrize('wait', ['wait', 'exit'])
def test_a_command_that_is_stopped_has_two_seconds_to_end_by_itself(helper, wait):
    """Also when the shell it was started from is gone at once."""
    trap = 'trap "wait; exit" TERM; ' if wait == 'wait' else ''
    began = time.monotonic()
    helper.call('bash', command=trap + "bash -c 'trap \"sleep .3; touch cleaned; exit\" TERM; sleep 1000 & wait' & wait", timeout=1)
    assert (helper.folder / 'cleaned').exists() and time.monotonic() - began < 2.9
    helper.call('bash', command="trap '' TERM; echo $$ >pid; while :; do sleep 1000; done", timeout=1)
    assert not alive(int((helper.folder / 'pid').read_text()))


def test_calls_run_at_the_same_time(helper):
    first, second = helper.folder / 'first', helper.folder / 'second'
    os.mkfifo(first)
    os.mkfifo(second)
    one = helper.ask('bash', command=f'read x <{first}; echo $x >{second}')
    two = helper.ask('bash', command=f'echo hello >{first}; cat {second}')
    assert b'hello' in two.getresponse().read() and one.getresponse().status == 200


def test_text_files_go_as_they_are_and_the_rest_is_read_here(helper):
    text = 'a \u00e9 \r\n \x1b[1m '.encode() + b'\xff '
    for name in ('a.txt', 'a:3', 'sub/b.txt'):
        (helper.folder / name).parent.mkdir(exist_ok=True)
        (helper.folder / name).write_bytes(text + name.encode())
    cases = {'a.txt': ('a.txt', ''), 'a.txt:1-5,9:raw': ('a.txt', ':1-5,9:raw'), 'a:3': ('a:3', ''), 'a:3:2-': ('a:3', ':2-'),
             'sub/../a.txt': ('a.txt', ''), f'{helper.folder}/sub/b.txt:raw': ('sub/b.txt', ':raw'), '~/work/a.txt:1': ('a.txt', ':1')}
    for asked, (name, rest) in cases.items():
        assert helper.call('read', path=asked) == dict(name=str(helper.folder / name), rest=rest, data=base64.b64encode(text + name.encode()).decode())
    with open(helper.folder / 'big', 'w') as big:
        for _ in range(5):
            big.write('x' * (1 << 20))
    (helper.folder / 'live.db').write_bytes(b'SQLite format 3\0')
    (helper.folder / 'p.png').write_bytes(b'\x89PNG\0')
    for asked in ('sub', '.', 'big:1-2', 'live.db:t', 'p.png', 'none.txt', 'git://status', 'https://example.com/a:80'):
        assert helper.text('read', path=asked).startswith(f"read {{'path': '{asked}'}} {helper.folder}")
    assert helper.text('grep', pattern='x', path='.').startswith("grep {'pattern': 'x'") and helper.text('glob', path='*').startswith('glob')
    assert helper.text('find', query='q', grep_keywords=['a', 'b'], path='sub').strip() == "['-q', '--keyword=a', '--keyword=b', '--', 'q', 'sub']"
    answer = helper.call('read', path='silent')
    assert answer['isError'] and 'did not answer' in answer['content'][0]['text']


def test_an_answer_of_omps_own_tools_comes_whole(helper):
    """omp says from the details that something was left out."""
    for tool, args in (('grep', dict(pattern='x')), ('glob', dict(path='*')), ('read', dict(path='.'))):
        assert helper.call(tool, **args)['details'] == dict(meta=dict(limits=dict(resultLimit=200)), shown='x')


@pytest.mark.parametrize('unit, count', [('x\n', 30000), ('\u00e9x', 9000 * 2), ('a\U0001f600', 9000), ('\uac00\ub098\ub2e4\n', 9000), ('\uac00', 40000), ('y', 700000), ('\uac00\n', 400000)])
def test_long_output_is_cut_once_and_says_so(helper, unit, count):
    """Below the 50 KB at which omp would cut again."""
    text = unit * count
    (helper.folder / 'long').write_text(text)
    shown = helper.text('bash', command='cat long')
    path = shown.partition('bytes are in ')[2].partition(' ...]')[0]
    first, last = shown.split('\n\n[... the middle is left out; all ')[0], shown.split(' ...]\n\n')[1]
    data = text.encode()
    assert len(shown.encode()) < 41000 and open(path).read() == text
    assert first == data[:20_000].decode(errors='ignore')
    assert last == data[-20_000:].decode(errors='ignore').rstrip('\n')
    assert f'all {len(data)} bytes' in shown


def test_output_is_in_no_file_that_has_a_name(helper):
    """Not even while the command runs: this process may be killed at any time."""
    fifo = helper.folder / 'fifo'
    os.mkfifo(fifo)
    conn = helper.ask('bash', command=f'echo shown; echo up >{fifo}; read x <{fifo}')
    assert open(fifo).readline() == 'up\n' and list(helper.place.iterdir()) == []
    fifo.write_text('go\n')
    assert 'shown' in conn.getresponse().read().decode() and list(helper.place.iterdir()) == []


def test_calls_leave_no_open_files(helper):
    count = lambda: len(os.listdir(f'/proc/{helper.child.pid}/fd'))
    before = count()
    for _ in range(3):
        for tool, args in (('grep', dict(pattern='x')), ('bash', dict(command='true')), ('find', dict(query='x')), ('read', dict(path='.'))):
            helper.call(tool, **args)
    until(lambda: count() <= before)


def test_only_who_has_the_word_may_ask(helper):
    for word in ('', WORD[:-1], WORD + '2', 'ö'):
        assert helper.ask('bash', word=word.encode(), command='touch asked').getresponse().status == 403
    assert not (helper.folder / 'asked').exists() and 'no tool' in helper.text('close')
    line = open(f'/proc/{helper.child.pid}/cmdline').read() + open(f'/proc/{helper.child.pid}/environ').read()
    assert WORD not in line and helper.text('bash', command=f'env | grep -c {WORD}') .startswith('0')


def test_a_helper_whose_owner_is_killed_ends_everything(tmp_path):
    fifo = tmp_path / 'fifo'
    os.mkfifo(fifo)
    code = f'''import sys; sys.path[:0] = [{str(HOME)!r}, {str(HOME / "tests")!r}]
from pathlib import Path; from test_tools import Helper
h = Helper(Path({str(tmp_path)!r})); c = h.ask('bash', command='echo $$ >{fifo}; exec 5>{fifo}; setsid sleep 1000 & sleep 1000'); sys.stdin.read()'''
    owner = sp.Popen([sys.executable, '-c', code], stdin=sp.PIPE)
    pipe = open(fifo)
    pid = int(pipe.readline())
    owner.send_signal(signal.SIGKILL)
    owner.wait()
    assert pipe.read() == '' and not alive(pid)
    until(lambda: list((tmp_path / 'tmp').iterdir()) == [])


@pytest.mark.parametrize('first', ['var=second', 'var=second; trap "echo cleaned" EXIT', 'var=second; false', 'var=second; exit 3'])
def test_what_a_call_leaves_is_there_for_the_next(tmp_path, first):
    helper = Helper(tmp_path)
    helper.call('bash', command='var=first')
    helper.call('bash', command=first)
    assert helper.text('bash', command='echo "$var"') == 'second'
    helper.close()


def test_a_command_may_open_its_output_again(helper):
    """As a pipe, not as a file that is emptied by it. What it prints is all there, whoever still holds the pipe."""
    for write in ('| tee /dev/stderr | cat', '> /dev/stdout', '>> /dev/stderr'):
        assert helper.text('bash', command=f'echo before; echo text {write}; echo after').replace('text\ntext', 'text') == 'before\ntext\nafter'
    for _ in range(20):
        assert helper.text('bash', command='seq 2000; setsid sleep 1000 & seq 1000 >/dev/stderr; seq 3000 4000; setsid sleep 1000 &').endswith('3999\n4000')
    assert helper.text('bash', command='setsid yes >/dev/null & echo $!; setsid yes & sleep .1; echo end >/dev/stderr').count('\n') > 100


def test_endless_output_is_not_all_kept(helper):
    text = helper.text('bash', command='yes 1234567 | head -c 40000000; echo the end')
    assert text.startswith('1234567\n') and text.endswith('the end') and 'more was printed than is kept; the first 16 MB' in text
    path = text.partition('last bytes are in ')[2].partition(' ...]')[0]
    kept = open(path).read()
    assert (16 << 20) < len(kept) < (16 << 20) + 50000 and kept.endswith('the end\n')
    lost = int(kept.partition('\n[... ')[2].partition(' bytes were not kept')[0])
    assert len(kept) - len(f'\n[... {lost} bytes were not kept ...]\n') + lost == 40000008
