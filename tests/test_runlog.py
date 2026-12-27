"""Exercise the sender, not a log assembled by the test."""
from collections import Counter
import json
import os
from itertools import product
import signal
import subprocess as sp
import sys
import time

import pytest

from conftest import HOME
from offload import runlog
from test_job import started, supervisor
from test_omp import TALK, home, omp


def rows():
    return [json.loads(line) for file in sorted(runlog.directory().glob('*.jsonl')) for line in file.read_bytes().splitlines()]


def summary(days=7):
    return sp.check_output([sys.executable, '-I', HOME / 'bin/offload', 'summary', '--days', str(days)], text=True)


def test_no_arguments_paths_or_errors_in_run_log(world):
    secret = 'sk-fictional_Wxyz37-Opaque'
    world.server(secret, {'run': 1})
    world.tree = world.tree.rename(world.folder / ('project-' + secret))
    code, out, err = world.run('run', '--get', secret, '--', 'sh', '-c', 'echo "$0"; exit 7', secret)
    assert (code, out) == (125, (secret + '\n').encode()) and secret in err
    data = rows()
    assert secret not in json.dumps(data) and str(world.folder) not in json.dumps(data)
    assert len({r['id'] for r in data}) == 1 and data[0]['state'] == 'start'
    end = data[-1]
    assert (end['state'], end['kind'], end['code'], end['exit']) == ('end', 'run', 7, 125)
    assert set(end['ms']) == {'wait', 'send', 'prepare', 'execute', 'fetch'} and end['bytes'] > 0
    assert 'calls 1  ended 1  handoff 0  unconfirmed 0' in summary()


@pytest.mark.parametrize('sign', [signal.SIGINT, signal.SIGKILL, None])
def test_interrupted_or_lost_is_not_a_command_failure(world, sign):
    root = world.server('chopin16', {'run': 1})
    child, pipe, job = started(world)
    if sign:
        child.send_signal(sign)
    else:
        os.kill(supervisor(root, job), signal.SIGKILL)
    child.communicate(timeout=20)
    assert pipe.read() == ''
    last = rows()[-1]
    assert last['target'] == 'chopin16' and 'code' not in last
    if sign == signal.SIGKILL:
        assert last['state'] == 'progress' and 'exit' not in last
    else:
        assert last['exit'] == child.returncode == (130 if sign else 125)
    text = summary()
    assert 'calls 1  ended 0  handoff 0  unconfirmed 1' in text
    assert ('no end yet 1' if sign == signal.SIGKILL else 'result missing 1') in text


def test_cancel_wait_does_not_claim_a_seat_or_execution(world):
    world.server('chopin16', {'run': 1})
    first, pipe, _ = started(world)
    try:
        child = world.start('run', '--', 'true')
        assert b'waiting;' in child.stderr.readline()
        assert 'no end yet 2' in summary()
        child.terminate()
        child.communicate(timeout=20)
        last = rows()[-1]
        assert last['exit'] == 143 and last['target'] == 'pending'
        assert set(last['ms']) == {'seat', 'wait'} and last['bytes'] == 0 and 'code' not in last
    finally:
        first.terminate()
        first.communicate(timeout=20)
        pipe.close()


def test_local_omp_is_a_handoff_not_an_unknown(home):
    prompt = 'fake-private-prompt-Xyz-97'
    args = [word for word in TALK if word != '--no-lsp']
    assert omp(home, *args, prompt, stdin=prompt.encode())[0] == 9
    assert prompt not in json.dumps(rows())
    last = rows()[-1]
    assert (last['attempt'], last['state'], last['target'], last['reason']) == (1, 'handoff', 'local', 'lsp')
    text = summary()
    assert 'calls 1  ended 0  handoff 1  unconfirmed 0' in text and 'lsp 1' in text


def test_retry_after_install_then_return_here(home):
    marker = home.root / 'omp/1.2.3/ready'
    marker.unlink()
    home.does('exit 137')
    install = f'import pathlib; offload.omp.install = lambda version: not pathlib.Path({str(marker)!r}).touch(); '
    assert omp(home, *TALK, 'fictional-prompt', begin=install)[0] == 9
    data = rows()
    assert 'fictional-prompt' not in json.dumps(data) and 'the-pass' not in json.dumps(data)
    assert len({r['id'] for r in data}) == 1
    ends = [r for r in data if r['state'] in ('end', 'handoff')]
    assert [(r['attempt'], r['target'], r.get('code')) for r in ends] == [
        (1, 'pending', None), (2, 'other', 137), (3, 'local', None)]
    assert 'prepare' in ends[0]['ms'] and ends[1]['bytes'] > 0 and ends[2]['reason'] == 'killed'
    assert 'attempts 3  ended 2  handoff 1  unconfirmed 0' in summary()


def test_concurrent_writers_keep_whole_records_and_exit_codes(world):
    jobs = [world.start('run', '--', 'true') for _ in range(20)]
    for job in jobs:
        job.communicate(timeout=20)
        assert job.returncode == 125
    data = rows()
    assert Counter(r['state'] for r in data) == {'start': 20, 'end': 20}
    assert list(Counter(r['id'] for r in data).values()) == [2] * 20
    assert all(r['exit'] == 125 and 'code' not in r for r in data if r['state'] == 'end')


def test_disabled_or_unwritable_log_changes_neither_stream_nor_exit(world, monkeypatch):
    def run(prefix=''):
        return world.run('run', '--', 'true', code=prefix + 'from offload.cli import main; sys.exit(main())')
    monkeypatch.setenv('OFFLOAD_LOG', '0')
    expected = run()
    assert not rows() and expected[0] == 125 and expected[2]
    monkeypatch.delenv('OFFLOAD_LOG')
    assert run() == expected and len(rows()) == 2
    for number in (13, 28):
        failure = f'import os\ndef fail(fd, data): raise OSError({number}, "write failed")\nos.write = fail\n'
        assert run(failure) == expected and len(rows()) == 2
    runlog.directory().chmod(0o500)
    try:
        next(runlog.directory().iterdir()).chmod(0o400)
        assert run() == expected and len(rows()) == 2
    finally:
        runlog.directory().chmod(0o700)


def test_expiry_size_and_partial_lines(world):
    day = int(time.time()) // 86400
    folder = runlog.directory()
    folder.mkdir(parents=True)
    old = folder / f'{day - 30}.jsonl'
    old.touch()
    current = folder / f'{day}.jsonl'
    current.write_bytes(b' ' * (runlog.LIMIT - 8) + b'{')
    assert world.run('run', '--', 'true')[0] == 125
    assert not old.exists() and current.stat().st_size == runlog.LIMIT - 7
    assert 'calls 0' in summary()



def test_period_samples_and_nearest_rank(world):
    day = int(time.time()) // 86400
    folder = runlog.directory()
    folder.mkdir(parents=True)
    for offset in range(2):
        with (folder / f'{day-offset}.jsonl').open('w') as stream:
            for value in range(1, 11):
                row = dict(id=f'{offset*10+value:032x}', at=(day-offset)*86400, attempt=1, seq=2,
                           kind='run', target='chopin16', state='end', bytes=0, ms={'execute': value})
                print(json.dumps(row), file=stream)
                print(json.dumps(dict(row, target='private-string', seq=3)), file=stream)
    text = summary(1)
    assert 'private-string' not in text and 'calls 10 ' in text and 'calls 20 ' in summary(2)
    assert next(line.split() for line in text.splitlines() if line.startswith('execute')) == ['execute', '10', '5.5', '9']


def test_latest_observation_per_attempt_even_when_repeated_or_reversed():
    from offload.summary import attempts
    day = int(time.time()) // 86400
    folder = runlog.directory()
    folder.mkdir(parents=True)
    path = folder / f'{day}.jsonl'
    states = ('start', 'progress', 'end', 'unknown', 'handoff')
    for a, b, reverse in product(states, states, (True, False)):
        data = []
        for number, state in enumerate((a, b), 1):
            start = dict(id='a'*32, at=day*86400, attempt=number, seq=1, state='start',
                         kind='omp', target='pending', bytes=0, ms={})
            end = dict(start, seq=2, state=state)
            data.extend([start, end, end])
        if reverse:
            data.reverse()
        path.write_text(''.join(json.dumps(r) + '\n' for r in data))
        assert {r['attempt']: r['state'] for r in attempts(day, day)} == {1: a, 2: b}


def test_enabled_and_disabled_remote_command_have_identical_output(world, monkeypatch):
    world.server('chopin16', {'run': 1})
    command = ('run', '--', 'sh', '-c', 'printf stdout; printf stderr >&2; exit 19')
    # The only variable diagnostic is the server's own random work directory.
    def observed():
        code, out, err = world.run(*command)
        notice, rest = err.split('\n', 1)
        prefix, job, suffix = notice.rsplit('/', 1)[0], *notice.rsplit('/', 1)[1].split(' ', 1)
        assert job
        return code, out, prefix, suffix, rest
    before = observed()
    assert before[:2] == (19, b'stdout') and before[-1] == 'stderr'
    monkeypatch.setenv('OFFLOAD_LOG', '0')
    assert observed() == before
    assert [r['code'] for r in rows() if r['state'] == 'end'] == [19]



def test_sent_bytes_include_frame_lengths_and_terminators(world):
    world.server('one', {'run': 1})
    world.ssh.write_text(world.ssh.read_text().replace('exec sh -c', 'tee wire | sh -c'))
    assert world.run('run', '--', 'true')[0] == 0
    # Only file frames and go, not the initial seat request. No heartbeat on this short command.
    payload = (world.folder / 'one/wire').read_bytes().partition(b'\n')[2]
    assert rows()[-1]['bytes'] == len(payload)


def test_a_program_that_never_started_does_not_have_an_exit_code(world):
    world.server('one', {'run': 1})
    for args in (('no-such-program',), ('sh', '-c', 'exit 127')):
        assert world.run('run', '--', *args)[0] == 127
    assert [(r['exit'], r.get('code'), 'execute' in r['ms']) for r in rows() if r['state'] == 'end'] == [
        (127, None, False), (127, 127, True)]


def test_waiting_has_a_reason_but_no_duration_until_observed(world):
    world.server('one', {'run': 1})
    first, pipe, _ = started(world)
    try:
        child = world.start('run', '--', 'true')
        assert b'waiting;' in child.stderr.readline()
        child.kill()
        child.communicate(timeout=20)
        assert next(line.split() for line in summary().splitlines() if line.startswith('seat ')) == ['seat', '0', '-', '-']
        assert rows()[-1]['waiting'] == ['seat']
    finally:
        first.terminate()
        first.communicate(timeout=20)
        pipe.close()
