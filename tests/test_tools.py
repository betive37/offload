"""The helper that runs a remote model's tool calls here: the rule table T1-T6 of the design, over every small case."""
import base64
import http.client
from itertools import product
import json
import os
import signal
import subprocess as sp
import sys

import pytest

from conftest import HOME, until

KEY, WORD = '0123456789abcdefghij', 'open-sesame'
# Stands in for omp here: answers as native.ts does, or as `omp find` does.
OMP = '''#!/usr/bin/python3
import json, os, sys
if sys.argv[1] == 'find':
    print(sys.argv[2:]); sys.exit()
tool, args, cwd, answer = json.loads(os.environ['OFFLOAD_CALL'])
if args.get('path') != 'silent':
    open(answer, 'w').write(json.dumps(dict(content=[dict(type='text', text=f'{tool} {args} {cwd} KEY')])))
os.kill(os.getpid(), 9)
'''.replace('KEY', KEY)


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
        self.child.stdin.write(json.dumps(dict(cwd=str(self.folder), model='m/x', word=WORD, keys=[KEY])).encode() + b'\n')
        self.child.stdin.flush()
        self.port = int(self.child.stdout.readline())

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
    text = {'nothing': '(no output)', 'little': 'word', 'much': '99999\n100000'}[output]
    note = {'zero': '', 'three': '\n\n[exit code 3]', 'killed': '\n\n[exit code 137]', 'late': '\n\n[stopped: it took longer than 0.7 seconds]'}[end]
    return True, end != 'zero', text + note, outlives


def test_every_way_a_command_can_end(helper):
    left = []
    for number, (end, leave, output) in enumerate(product(ENDS, LEAVES, PRINTS)):
        answered, wrong, last, outlives = table_t(end, leave, output)
        fifo, begun = helper.folder / f'fifo{number}', helper.folder / f'begun{number}'
        os.mkfifo(fifo)
        os.mkfifo(begun)
        command = PRINTS[output] + LEAVES[leave].format(fifo=fifo) + (f'echo up >{begun};' if end == 'cancelled' else '') + ENDS[end]
        conn = helper.ask('bash', command=command, **({'timeout': .7} if end == 'late' else {}))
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
    helper.call('bash', command='A=lost; sleep 1000', timeout=.2)
    assert helper.text('bash', command='echo "$A"') in ('x y', 'lost')
    assert helper.text('bash', command='if') .endswith('[exit code 2]') and helper.text('bash', command='read x; echo "$?"') == '1'


def test_calls_run_at_the_same_time(helper):
    first, second = helper.folder / 'first', helper.folder / 'second'
    os.mkfifo(first)
    os.mkfifo(second)
    one = helper.ask('bash', command=f'read x <{first}; echo $x >{second}')
    two = helper.ask('bash', command=f'echo hello >{first}; cat {second}')
    assert b'hello' in two.getresponse().read() and one.getresponse().status == 200


def test_files_go_as_they_are_and_the_rest_is_read_here(helper):
    home = helper.folder.parent
    for name in ('a.txt', 'a:3', 'sub/b.bin'):
        (helper.folder / name).parent.mkdir(exist_ok=True)
        (helper.folder / name).write_bytes(b'\xff\x00 ' + name.encode())
    cases = {'a.txt': ('a.txt', ''), 'a.txt:1-5,9:raw': ('a.txt', ':1-5,9:raw'), 'a:3': ('a:3', ''), 'a:3:2-': ('a:3', ':2-'),
             'sub/../a.txt': ('a.txt', ''), f'{helper.folder}/sub/b.bin:raw': ('sub/b.bin', ':raw'), '~/work/a.txt:1': ('a.txt', ':1')}
    for asked, (name, rest) in cases.items():
        assert helper.call('read', path=asked) == dict(name=str(helper.folder / name), rest=rest, data=base64.b64encode(b'\xff\x00 ' + name.encode()).decode())
    with open(helper.folder / 'big', 'wb') as big:
        big.truncate((20 << 20) + 1)
    for asked in ('sub', '.', 'big:1-2', 'none.txt', 'git://status', 'https://example.com/a:80'):
        assert helper.text('read', path=asked).startswith(f"read {{'path': '{asked}'}} {helper.folder}")
    assert helper.text('grep', pattern='x', path='.').startswith("grep {'pattern': 'x'") and helper.text('glob', path='*').startswith('glob')
    assert helper.text('find', query='q', grep_keywords=['a', 'b'], path='sub').strip() == "['-q', '--keyword=a', '--keyword=b', '--', 'q', 'sub']"
    answer = helper.call('read', path='silent')
    assert answer['isError'] and 'did not answer' in answer['content'][0]['text']


def test_keys_of_this_account_are_blanked(helper):
    (helper.folder / 'env').write_text(f'\u00e9 {KEY}\n')
    assert base64.b64decode(helper.call('read', path='env')['data']).decode() == f'\u00e9 {"*" * 20}\n'
    assert KEY not in helper.text('grep', pattern='x') and '*' * 20 in helper.text('grep', pattern='x')
    # Also where the middle of a long output begins and ends.
    for before in (19990, 100000):
        text = helper.text('bash', command=f"head -c {before} /dev/zero | tr '\\0' x; cat env; head -c {before} /dev/zero | tr '\\0' x")
        assert '0123' not in text and 'ghij' not in text
    assert KEY not in json.dumps(helper.call('bash', command=5, note=KEY))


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
