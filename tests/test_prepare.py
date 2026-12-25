"""Which old tool sets are removed."""
import json

from conftest import until
from test_job import started

from offload.config import env_name

OLD, UNUSED = 'aaaaaaaaaaaa', 'bbbbbbbbbbbb'


PREPARE = '''from offload.prepare import ask, show; import shlex
line = "cd work && exec {place}/.pixi/envs/default/bin/python3 -Iu -c " + shlex.quote(job.CODE)
sys.exit(ask(config.servers()["one"], line, dict(do="ready", env={env!r}, checks={checks!r}, keep_old={keep_old}), show)[0])'''


def prepare(world, root, checks, keep_old=False):
    """The last step of `offload prepare`, on the pretend server."""
    place = root / 'env' / env_name()
    (place / 'hook.json').write_text(json.dumps({'environment_variables': {}}))
    return world.python(PREPARE.format(place=place, env=env_name(), checks=checks, keep_old=keep_old))


def test_unused_tool_sets_go_and_used_ones_stay(world):
    root = world.server('one', {'run': 2})
    for name in (OLD, UNUSED):
        world.tools(root, name)
    (root / 'env/notes').mkdir()  # not ours to remove
    child, _, job = started(world)
    info = root / 'j' / job / 'job.json'
    info.write_text(json.dumps({**json.loads(info.read_text()), 'env': OLD}))
    assert prepare(world, root, {'x': 'true'}, keep_old=True)[0] == 0
    assert {p.name for p in (root / 'env').iterdir()} == {env_name(), OLD, UNUSED, 'notes'}
    assert prepare(world, root, {'x': 'true'})[0] == 0
    assert {p.name for p in (root / 'env').iterdir()} == {env_name(), OLD, 'notes'}
    child.terminate()
    child.communicate(timeout=20)
    assert prepare(world, root, {'x': 'true'})[0] == 0
    assert {p.name for p in (root / 'env').iterdir()} == {env_name(), 'notes'}


def test_preparing_again_does_not_refuse_jobs_meanwhile(world):
    root = world.server('one', {'run': 1})
    fifo = world.fifo('go')
    code = PREPARE.format(place=root / 'env' / env_name(), env=env_name(), checks={'x': f'read x <{fifo}'}, keep_old=True)
    (root / 'env' / env_name() / 'hook.json').write_text(json.dumps({'environment_variables': {}}))
    again = world.start(code=code)
    with open(fifo, 'w') as go:   # opens once the check is running
        assert world.run('run', '--', 'true')[0] == 0
        go.write('\n')
    assert again.wait(20) == 0


def test_a_failed_check_leaves_the_server_unusable_and_removes_nothing(world):
    root = world.server('one', {'run': 1})
    world.tools(root, OLD)
    code, _, err = prepare(world, root, {'good': 'true', 'bad': 'echo broken; false'})
    assert code == 1 and 'FAIL bad      broken' in err
    assert not (root / 'env' / env_name() / 'ready.json').exists() and (root / 'env' / OLD).is_dir()
    assert 'not prepared' in world.run('run', '--', 'true')[2]
    until(lambda: not list((root / 'j').iterdir()))
