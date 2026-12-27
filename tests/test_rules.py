"""Every combination of small inputs, compared with the rule tables written out as plainly as possible."""
from itertools import product

from offload.rules import admit, choose

CAPS = {'a': 1, 'b': 2}


def table_a(req, disk_free, total, avail, running, ahead):
    """Rules A1-A8 in order (A2 is a file check in remote.py)."""
    full = {kind: sum(1 for k, _ in running if k == kind) >= cap for kind, cap in CAPS.items()}
    reserved = 0
    for _, mem in running:
        reserved += mem
    rows = [
        (req['kind'] not in CAPS, 'reject'),
        (disk_free - req['size'] < 10, 'reject'),
        (req['mem'] > total - 2, 'reject'),
        (full.get(req['kind']), 'wait'),
        ([k for k in ahead if not full[k]] != [], 'wait'),
        (avail - reserved - 2 < req['mem'], 'wait'),
        (True, 'seat'),
    ]
    return next(answer for applies, answer in rows if applies)


def test_every_small_server_state():
    server = {'jobs': CAPS, 'keep': 2, 'disk': 10}
    jobs = [('a', 1), ('a', 3), ('b', 1), ('b', 3)]
    states = [r for n in range(4) for r in product(jobs, repeat=n)]
    queues = [q for n in range(4) for q in product('ab', repeat=n)]
    seen = set()
    for running, ahead, kind, mem, avail, disk_free in product(states, queues, 'abx', (1, 3, 9), (3, 5, 8, 12), (10, 11)):
        req = {'kind': kind, 'mem': mem, 'size': 1}
        got, why, cause = admit(server, req, disk_free, 10, avail, running, ahead)
        if got == 'wait':
            full = {k for k in CAPS if sum(j == k for j, _ in running) >= CAPS[k]}
            assert cause == ('seat' if kind in full else 'earlier' if set(ahead) - full else 'memory')
        else:
            assert cause is None
        assert got == table_a(req, disk_free, 10, avail, running, ahead), (running, ahead, req, avail, disk_free)
        assert bool(why) == (got != 'seat')
        seen.add((got, why.partition(':')[0].split("'")[0]))
    assert len(seen) == 8  # every row was reached ('all 1' and 'all 2' are one row)


def table_c(answers):
    seats = [i for i, a in enumerate(answers) if a == 'seat']
    if seats and None not in answers[:seats[0]]:
        return seats[0]
    if None in answers or 'wait' in answers:
        return 'wait'
    return 'fail'


def test_every_answer_of_three_servers():
    for n in range(4):
        for answers in product((None, 'seat', 'wait', 'reject', 'dead'), repeat=n):
            assert choose(list(answers)) == table_c(answers), answers


def drain(server, queue, memory):
    """Start jobs from the queue until none can; asks in every order must give the same set."""
    running, left = [], list(enumerate(queue))
    while True:
        for number, (kind, mem) in reversed(left):  # the newest asks first: order of asking must not matter
            ahead = [k for n, (k, _) in left if n < number]
            if admit(server, {'kind': kind, 'mem': mem, 'size': 0}, 99, memory, memory, running, ahead)[0] == 'seat':
                running.append((kind, mem))
                left.remove((number, (kind, mem)))
                break
        else:
            return running, left


def test_a_job_waiting_for_memory_is_not_overtaken():
    server = {'jobs': {'a': 9, 'b': 9}, 'keep': 0, 'disk': 0}
    _, left = drain(server, [('a', 4), ('a', 8), ('b', 1), ('b', 1)], 10)
    assert [n for n, _ in left] == [1, 2, 3]


def test_a_full_kind_does_not_hold_back_the_others():
    server = {'jobs': {'run': 8, 'omp': 40}, 'keep': 6, 'disk': 0}
    running, left = drain(server, [('run', 4)] * 10 + [('omp', 1)] * 9, 60)
    assert [k for k, _ in running].count('run') == 8 and [k for k, _ in running].count('omp') == 9
    assert [k for _, (k, _) in left] == ['run'] * 2
