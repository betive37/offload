"""The two decisions, as pure functions. Sent to the server with remote.py, so standard library only."""


def admit(server, req, disk_free, mem_total, mem_avail, running, ahead):
    """Server side: may this job start now? Sizes in MB.

    running: (kind, mem) of every job holding a seat. ahead: kinds of the live waiters with a lower ticket.
    mem_avail: what the kernel calls available, plus what the running jobs already use of their reservations.
    """
    cap = server['jobs'].get(req['kind'], 0)
    if cap < 1:
        return 'reject', f"does not take '{req['kind']}' jobs", None
    if disk_free - req['size'] < server['disk']:
        return 'reject', f"disk: {disk_free} MB free, {server['disk']} MB must stay free", None
    if req['mem'] > mem_total - server['keep']:
        return 'reject', f"memory: needs {req['mem']} MB, the server has {mem_total} MB", None
    kinds = [kind for kind, _ in running]
    if kinds.count(req['kind']) >= cap:
        return 'wait', f"all {cap} '{req['kind']}' seats are taken", 'seat'
    # Someone ahead whose own kind still has a seat is waiting for memory; do not take it from under them.
    if any(kinds.count(kind) < server['jobs'].get(kind, 0) for kind in ahead):
        return 'wait', 'an earlier job goes first', 'earlier'
    left = mem_avail - sum(mem for _, mem in running) - server['keep']
    if left < req['mem']:
        return 'wait', f"memory: needs {req['mem']} MB, {max(left, 0)} MB is free", 'memory'
    return 'seat', '', None


def choose(answers):
    """Sender side. answers, in order of preference: None (no answer yet), 'seat', 'wait', 'reject' or 'dead'.

    Returns the index to use, 'wait' or 'fail'.
    """
    for i, answer in enumerate(answers):
        if answer is None:
            return 'wait'
        if answer == 'seat':
            return i
    return 'wait' if 'wait' in answers else 'fail'
