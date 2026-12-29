"""Real jobs on the pretend server. A job tells the test it has started through a FIFO, and holds that FIFO open in
every process it leaves behind: end of file means that all of them are gone."""
import fcntl
import json
import os
import signal
import subprocess as sp
import sys

import pytest

from conftest import until

from offload.config import env_name

HOLD = 'exec 5>{fifo}; echo $OFFLOAD_JOB >&5; setsid sleep 1000 & sleep 1000'


def test_output_exit_code_and_what_is_copied(world):
    root = world.server('one', {'run': 1})
    script = 'pwd; cat new.txt; ls -A ..; printf "\\0a\\0offload:\\377"; echo $HOME; exit 7'
    code, out, err = world.run('run', '--', 'bash', '-c', script, cwd=world.tree / 'sub')
    assert code == 7, err
    assert out.startswith(str(root / 'j').encode()) and b'/src/sub\nuntracked.gitignore\nsub\n\0a\0offload:\xff' in out
    assert out.endswith(b'/home\n') and str(root).encode() in out.splitlines()[-1]
    assert list((root / 'j').iterdir()) == [] and list((root / 'queue').iterdir()) == []


@pytest.mark.parametrize('command, code', [('exit 0', 0), ('exit 125', 125), ('exit 255', 255), ('kill -9 $$', 137)])
def test_exit_codes_are_the_commands_own(world, command, code):
    world.server('one', {'run': 1})
    got, _, err = world.run('run', '--', 'bash', '-c', command)
    assert got == code and 'lost' not in err


def test_unknown_command(world):
    world.server('one', {'run': 1})
    assert world.run('run', '--', 'no-such-program')[0] == 127


@pytest.mark.skipif(os.getuid() == 0, reason='root reads everything')
def test_nothing_runs_without_all_of_its_files(world):
    world.server('one', {'run': 1})
    (world.tree / 'test_hard.py').write_text('assert False')
    (world.tree / 'test_hard.py').chmod(0)
    code, out, err = world.run('run', '--', 'echo', 'passed')
    assert code == 125 and out == b'' and 'nothing was run' in err and 'test_hard.py: Permission denied' in err


def results(folder):
    got, = (p for p in (folder / 'offload-results').iterdir() if p.is_dir())
    return got


def test_results_come_back(world):
    world.server('one', {'run': 1})
    command = 'mkdir -p out/deep; echo 1 >out/deep/a; echo 2 >b; echo 3 >c; exit 3'
    code, _, err = world.run('run', '--get', 'out', '--get', 'b', '--', 'bash', '-c', command, cwd=world.tree / 'sub')
    assert code == 3, err
    got = results(world.tree / 'sub')
    assert (got / 'out/deep/a').read_text() == '1\n' and (got / 'b').read_text() == '2\n' and not (got / 'c').exists()
    assert f'results: offload-results/{got.name}/' in err and 'offload-results' not in world.git('status', '--porcelain', '-uall')


def test_a_missing_result_is_an_error(world):
    world.server('one', {'run': 1})
    code, _, err = world.run('run', '--get', 'nothing', '--', 'true')
    assert code == 125 and 'not brought back: nothing: No such file' in err and 'ended with 0' in err
    assert [p.name for p in (world.tree / 'offload-results').iterdir()] == ['.gitignore']


def test_ignore_rules_that_are_here_stay(world):
    world.server('one', {'run': 1})
    (world.tree / 'offload-results').mkdir()
    (world.tree / 'offload-results/.gitignore').write_text('old/\n')
    world.run('run', '--get', 'b', '--', 'touch', 'b')
    assert (world.tree / 'offload-results/.gitignore').read_text() == 'old/\n'


@pytest.mark.parametrize('path', ['/etc/x', '../x', ''])
def test_results_stay_inside_the_folder(world, path):
    assert world.run('run', '--get', path, '--', 'true')[0] == 2


def started(world, *options, name='fifo', command=HOLD):
    fifo = world.fifo(name)
    child = world.start('run', *options, '--', 'bash', '-c', command.format(fifo=fifo))
    pipe = open(fifo)
    return child, pipe, pipe.readline().strip()


@pytest.mark.parametrize('sign', [signal.SIGTERM, signal.SIGKILL])
def test_a_sender_that_ends_takes_its_job_along(world, sign):
    root = world.server('one', {'run': 1})
    child, pipe, job = started(world)
    assert (root / 'j' / job).is_dir()
    child.send_signal(sign)
    assert pipe.read() == ''
    until(lambda: not (root / 'j' / job).exists())
    child.communicate()


def supervisor(root, job):
    """The process that holds the job's lock."""
    inode = os.stat(root / 'j' / job / 'lock').st_ino
    for line in open('/proc/locks'):
        fields = line.split()
        if fields[1] == 'FLOCK' and fields[5].endswith(f':{inode}'):
            return int(fields[4])


def test_a_killed_supervisor_takes_its_job_along(world):
    root = world.server('one', {'run': 1})
    child, pipe, job = started(world)
    os.kill(supervisor(root, job), signal.SIGKILL)
    _, err = child.communicate(timeout=20)
    assert child.returncode == 125 and b'result is unknown' in err
    assert pipe.read() == '' and list((root / 'j').iterdir()) == []


def test_what_a_lost_login_left_is_removed_by_the_next_job(world):
    """Killed together with the shell that started it, as when the whole login session is killed."""
    root = world.server('one', {'run': 1})
    child, pipe, job = started(world)
    line = [supervisor(root, job)]
    while line[0] != child.pid:  # the supervisor, below setsid, the shell and the sender
        line.insert(0, int(open(f'/proc/{line[0]}/stat').read().rsplit(')', 1)[1].split()[1]))
    for pid in line:
        os.kill(pid, signal.SIGKILL)
    child.wait()
    assert (root / 'j' / job).is_dir()
    code, out, _ = world.run('run', '--', 'echo', 'next')
    assert (code, out) == (0, b'next\n')
    assert pipe.read() == '' and list((root / 'j').iterdir()) == []


def test_a_silent_line_ends_the_job(world):
    world.silent = 1
    root = world.server('one', {'run': 1})
    child, pipe, job = started(world)
    child.send_signal(signal.SIGSTOP)
    assert pipe.read() == ''
    until(lambda: not (root / 'j' / job).exists())
    child.send_signal(signal.SIGCONT)
    _, err = child.communicate(timeout=20)
    assert child.returncode == 125 and b'result is unknown' in err


def test_jobs_queue_for_a_seat_and_leave_the_queue_when_cancelled(world):
    root = world.server('one', {'run': 1})
    first, pipe, _ = started(world)
    second = world.start('run', '--', 'echo', 'second')
    assert b'seats are taken' in second.stderr.readline()
    third = world.start('run', '--', 'echo', 'third')
    assert b'waiting' in third.stderr.readline()
    third.terminate()
    third.communicate(timeout=20)
    assert third.returncode == 128 + signal.SIGTERM
    first.terminate()
    first.communicate(timeout=20)
    out, _ = second.communicate(timeout=20)
    assert (second.returncode, out) == (0, b'second\n')
    assert list((root / 'queue').iterdir()) == []


def test_waiting_jobs_start_in_order(world):
    world.server('one', {'run': 1})
    first, _, _ = started(world)
    log = world.folder / 'log'
    later = []
    for n in range(3):
        later.append(world.start('run', '--', 'bash', '-c', f'echo {n} >>{log}'))
        assert b'waiting' in later[-1].stderr.readline()
    first.terminate()
    for child in (first, *later):
        child.communicate(timeout=30)
    assert log.read_text().split() == ['0', '1', '2']


@pytest.mark.parametrize('first', [dict(ready=False), dict(down=True), dict(disk=10**9)])
def test_the_next_server_takes_over(world, first):
    one, two = world.server('one', {'run': 1}, **first), world.server('two', {'run': 1})
    code, out, _ = world.run('run', '--', 'pwd')
    assert code == 0 and out.startswith(str(two).encode())


def test_a_full_first_server_does_not_keep_the_job_waiting(world):
    world.server('one', {'run': 1})
    two = world.server('two', {'run': 1})
    first, _, _ = started(world, '--server', 'one')
    code, out, _ = world.run('run', '--', 'pwd')
    assert code == 0 and out.startswith(str(two).encode())
    first.terminate()
    first.communicate()


@pytest.mark.parametrize('settings, why', [(dict(ready=False), 'not prepared'), (dict(down=True), 'ssh exit 255'),
                                           (dict(disk=10**9), 'disk'), (dict(keep=10**9), 'memory')])
def test_no_server_can_take_it(world, settings, why):
    world.server('one', {'run': 1}, **settings)
    code, out, err = world.run('run', '--', 'echo', 'x')
    assert (code, out) == (125, b'') and 'nothing was run' in err and why in err


def test_files_that_come_back_are_readable_by_others(world, monkeypatch):
    world.server('one', {'run': 1})
    world.run('run', '--get', 'out', '--', 'bash', '-c', 'umask 000; mkdir out; echo x >out/page.html')
    assert [oct(p.stat().st_mode & 0o777) for p in (results(world.tree) / 'out', results(world.tree) / 'out/page.html')] == ['0o755', '0o644']


def test_an_impossible_leftover_holds_nobody_up(world):
    """A dead job whose folder cannot be removed neither keeps its seat nor traps the jobs after it."""
    root = world.server('one', {'run': 1})
    for name in ('dead0001', 'dead0002'):
        (root / 'j' / name).mkdir()
        (root / 'j' / name / 'lock').touch()
        (root / 'j' / name / 'job.json').write_text(json.dumps(dict(kind='run', mem=1, env=env_name(), omp=None, what='x')))
    chmod = root / 'env' / env_name() / '.pixi/envs/default/bin/chmod'
    chmod.write_text('#!/bin/sh\ncase "$*" in *dead0002*) exit 1;; esac\nexec /bin/chmod "$@"\n')
    chmod.chmod(0o755)
    world.path = f'{chmod.parent}:{os.environ["PATH"]}'
    code, out, err = world.run('run', '--', 'echo', 'x', env={**os.environ, 'PATH': world.path})
    assert (code, out) == (0, b'x\n') and 'could not remove' in err
    assert [p.name for p in (root / 'j').iterdir()] == ['dead0002']


def test_a_job_folder_that_vanishes_is_not_an_error(world):
    root = world.server('one', {'run': 1})
    (root / 'j/goinggone').mkdir()   # its owner has removed everything but the folder itself
    assert world.run('run', '--', 'echo', 'x')[:2] == (0, b'x\n')
    assert list((root / 'j').iterdir()) == []


def test_a_failed_copy_gives_the_seat_back(world):
    root = world.server('one', {'run': 1})
    code, _, err = world.python("import offload.pack as p; job.CODE = job.CODE.replace('tar.extract(info, top,', 'raise OSError(28, \"No space\"); (', 1); "
                                "sys.argv = ['', 'run', '--', 'echo', 'x']; from offload.cli import main; sys.exit(main())")
    assert code == 125 and 'nothing was run' in err and 'No space' in err
    assert list((root / 'j').iterdir()) == []


def test_the_kernel_takes_the_job_first(world):
    world.server('one', {'run': 1})
    assert world.run('run', '--', 'cat', '/proc/self/oom_score_adj')[1] == b'1000\n'


def test_keep(world):
    root = world.server('one', {'run': 1})
    assert world.run('run', '--keep', '--', 'touch', 'made')[0] == 0
    kept, = (root / 'kept').iterdir()
    assert (kept / 'src/made').exists() and list((root / 'j').iterdir()) == []


def test_what_git_would_let_through_but_does_not_go(world):
    """Settings files by their name, tracked or not, and links that lead out of the tree. The command's own words are in no message."""
    world.server('one', {'run': 1})
    for name in ('sub/.env.production', '.envrc', '.envs/a', '.env.example', 'sub/.env.test.example', 'my.env'):
        (world.tree / name).parent.mkdir(exist_ok=True)
        (world.tree / name).write_text('A=1')
    for name, target in {'sub/up': '../my.env', 'sub/out': '../../x', 'abs': str(world.tree / 'my.env'), 'gone': 'none'}.items():
        (world.tree / name).symlink_to(target)
    world.git('add', '-f', '.env', 'sub/.env.production', 'abs')
    code, out, err = world.run('run', '--', 'bash', '-c', 'find . ! -type d; : WORDS')
    assert code == 0 and set(out.decode().split()) == {'./.gitignore', './my.env', './.env.example', './sub/.env.test.example', './sub/new.txt', './sub/up', './gone'}
    assert '[offload] not sent: .env, .envrc, .envs/a, sub/.env.production, abs, sub/out\n' in err and 'WORDS' not in err


def test_what_goes_is_what_is_there_after_the_wait(world):
    """While a job queues files come and go, and a link that stayed inside may lead out."""
    root = world.server('one', {'run': 1})
    (world.tree / 'latest').symlink_to('sub')
    (world.tree / 'old').touch()
    first, pipe, job = started(world)
    waiting = world.start('run', '--', 'sh', '-c', 'ls')
    assert b'waiting' in waiting.stderr.readline()
    (world.tree / 'latest').unlink()
    (world.tree / 'latest').symlink_to('../../outside')
    (world.tree / 'old').unlink()
    (world.tree / 'new').touch()
    os.kill(supervisor(root, job), signal.SIGTERM)
    first.communicate(timeout=20)
    out, err = waiting.communicate(timeout=30)
    assert (waiting.returncode, out) == (0, b'new\nsub\n') and b'not sent: latest' in err


@pytest.mark.parametrize('argv', [['cargo', 'test'], ['env', 'A=1', 'cargo', 'test'], ['timeout', '600', 'npm', 'test'], ['bash', '-c', 'cargo test'], ['pytest'], ['./x']])
def test_nothing_depends_on_what_the_command_is(argv, world, monkeypatch):
    """What is reserved and installed first is what the options say; the command is only passed on."""
    import offload.cli as cli
    sent = []
    monkeypatch.setattr(cli, 'send', lambda job, *_: sent.append(job) or 0)
    monkeypatch.chdir(world.tree)
    monkeypatch.setattr(sys, 'argv', ['offload', 'run', '--', *argv])
    assert cli.main() == 0
    monkeypatch.setattr(sys, 'argv', ['offload', 'run', '--install', '--mem', '1', '--', *argv])
    assert cli.main() == 0
    assert [(job.kind, job.mem, job.install, job.what, job.argv) for job in sent] == [('run', 4096, False, 'tree', argv), ('run', 1024, True, 'tree', argv)]


@pytest.mark.parametrize('here, install', [
    (['package-lock.json'], 'npm ci'), (['npm-shrinkwrap.json', 'bun.lock'], 'npm ci'), (['bun.lock'], 'bun install --frozen-lockfile'), (['bun.lockb'], 'bun install --frozen-lockfile'), ([], 'npm install'), (None, None)])
def test_the_lock_file_says_how_packages_are_installed(world, here, install):
    root = world.server('one', {'run': 1})
    for name in ('npm', 'bun'):
        tool = root / 'env' / env_name() / '.pixi/envs/default/bin' / name
        tool.write_text(f'#!/bin/sh\necho {name} "$@" >>installed\n')
        tool.chmod(0o755)
    for name in [] if here is None else ['package.json', *here]:
        (world.tree / name).write_text('{"scripts": {"postinstall": "true"}}')
    out = world.run('run', '--install', '--', 'sh', '-c', 'cat installed || echo none')[1].decode()
    assert out.strip().removesuffix(' --no-audit --no-fund') == (install or 'none')


def test_a_sender_killed_while_copying_leaves_nothing(world):
    root = world.server('one', {'run': 1})
    fifo = world.fifo('fifo')
    code = f"""import offload.job as j; real = j.pack
def pack(out, *args, **more): out.write(b'x' * 10); out.flush = None; open({str(fifo)!r}, 'w').write('half'); import time; time.sleep(1000)
j.pack = pack; from offload.cli import main; sys.exit(main())"""
    child = world.start('run', '--', 'true', code=code)
    assert open(fifo).read(4) == 'half' and list((root / 'j').iterdir())
    child.kill()
    child.wait()
    until(lambda: not list((root / 'j').iterdir()))


def test_dead_jobs_are_removed_although_there_are_free_seats(world):
    root = world.server('one', {'run': 12})
    for name in ('dead0001', 'dead0002'):
        (root / 'j' / name).mkdir()
        (root / 'j' / name / 'lock').touch()
    # It cleared its environment, so only the folder it works in tells whose it is.
    left = sp.Popen(['env', '-i', 'sleep', '1000'], cwd=root / 'j/dead0001')
    until(lambda: open(f'/proc/{left.pid}/comm').read() == 'sleep\n')
    assert world.run('run', '--', 'echo', 'x')[:2] == (0, b'x\n')
    assert left.wait(5) == -signal.SIGKILL and list((root / 'j').iterdir()) == []


@pytest.mark.parametrize('here', ['file', 'symlink', 'hardlink', 'folder', 'link to a folder', 'nothing'])
def test_what_is_here_is_never_touched_by_results(world, here):
    """Also when it is as large and as old as the new one."""
    world.server('one', {'run': 1})
    source, out = world.tree / 'source', world.tree / 'out'
    source.write_text('OLD')
    (world.tree / 'other').mkdir()
    if here == 'link to a folder':
        out.symlink_to('other')
    elif here != 'nothing':
        out.mkdir()
        {'file': lambda p: p.write_text('OLD'), 'symlink': lambda p: p.symlink_to('../source'), 'hardlink': lambda p: p.hardlink_to(source),
         'folder': lambda p: p.mkdir()}[here](out / 'r')
        os.utime(source, (10**9, 10**9))
    def tree():
        return {str(p): (p.lstat().st_mode, p.lstat().st_mtime_ns, p.is_file() and p.read_text()) for p in world.tree.rglob('*') if '.git' not in p.parts and 'offload-results' not in p.parts}
    before = tree()
    code, _, err = world.run('run', '--get', 'out', '--', 'bash', '-c', 'rm -rf out; mkdir out; printf NEW >out/r; touch -d @1000000000 out/r')
    assert code == 0, err
    assert tree() == before and (results(world.tree) / 'out/r').read_text() == 'NEW'


@pytest.mark.parametrize('command, options, why', [
    (['npm', 'run', 'build'], ['--install'], 'npm install --no-audit --no-fund failed (3); the command was not started'),
    (['sleep', '1000'], ['--hours', '0.0001'], 'stopped after 0.0001 hours')])
def test_what_is_not_the_commands_own_end_is_125_with_a_reason(world, command, options, why):
    root = world.server('one', {'run': 1})
    npm = root / 'env' / env_name() / '.pixi/envs/default/bin/npm'
    npm.write_text('#!/bin/sh\n[ $1 = run ] || exit 3\n')
    npm.chmod(0o755)
    (world.tree / 'package.json').write_text('{"dependencies": {"x": "1"}}')
    code, _, err = world.run('run', *options, '--', *command)
    assert code == 125 and why in err


def test_a_server_that_does_not_answer_is_passed_over(world):
    one, two = world.server('one', {'run': 1}), world.server('two', {'run': 1})
    with open(one / 'state.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        child = world.start(code="import offload.job as j; j.ANSWER = 1; sys.argv = ['', 'run', '--', 'pwd']; from offload.cli import main; sys.exit(main())")
        assert child.stdout.readline().startswith(str(two).encode())
    assert child.wait(20) == 0


def test_shared_memory_counts_once(world):
    """Eight processes that share 40 MB hold 40 MB and not 320."""
    root = world.server('one', {'run': 2})
    fifo = world.fifo('fifo')
    child = world.start('run', '--', sys.executable, '-c', "import os, time; x = bytearray(b'1') * (40 << 20)\nfor _ in range(7):\n  if not os.fork(): time.sleep(1000)\n"
                        f"open({str(fifo)!r}, 'w').write(os.environ['OFFLOAD_JOB']); time.sleep(1000)")
    job = open(fifo).read()
    code = f"import os; os.chdir({str(root)!r}); space = {{'__name__': 'x'}}; exec(job.CODE, space); print(space['used']([dict(id={job!r}, mem=9999)]))"
    held = int(world.python(code)[1])
    assert 40 <= held < 120
    child.terminate()
    child.communicate()


def test_a_server_that_answers_too_late_takes_no_seat(world):
    """Its connection ends when the time is up, not when another server has a seat."""
    world.server('full', {'run': 1})
    first, pipe, job = started(world)
    gate = world.server('late', {'run': 1}).parent / 'gate'
    os.mkfifo(gate)
    waiting = world.start('run', '--', 'true', code='import offload.job; offload.job.ANSWER = 1; from offload.cli import main; sys.exit(main())')

    def read_by_nobody():
        try:
            os.close(os.open(gate, os.O_WRONLY | os.O_NONBLOCK))
        except OSError:
            return True
    until(lambda: not read_by_nobody())
    until(read_by_nobody)
    assert waiting.poll() is None
    for child in (waiting, first):
        child.terminate()
        child.communicate(timeout=20)


@pytest.mark.parametrize('options, package, code, hint', [([], True, 1, True), ([], True, 0, False), ([], False, 1, False), (['--get', 'x'], True, 1, True), (['--install'], True, 1, False)])
def test_a_failure_without_the_packages_says_how_to_get_them(world, options, package, code, hint):
    npm = world.server('one', {'run': 1}) / 'env' / env_name() / '.pixi/envs/default/bin/npm'
    npm.write_text('#!/bin/sh\n')
    npm.chmod(0o755)
    if package:
        (world.tree / 'package.json').write_text('{}')
    result = world.run('run', *options, '--', 'sh', '-c', f'touch x; exit {code}')
    assert result[0] == code and ('add --install before --' in str(result[2])) == hint


def test_files_added_during_the_wait_do_not_take_the_disk_that_must_stay_free(world):
    root = world.server('one', {'run': 1}, disk=98)
    first, pipe, job = started(world)
    # A disk of 100 MB with only the files of jobs on it.
    code = """import offload.job as j; j.CODE = j.CODE.replace("def disk():\\n", "def disk():\\n    return 100 - (sum(p.stat().st_size for p in JOBS.glob('*/src/*') if p.is_file()) >> 20)\\n")
from offload.cli import main; sys.exit(main())"""
    waiting = world.start('run', '--', 'echo', 'ran', code=code)
    assert b'waiting' in waiting.stderr.readline()
    (world.tree / 'added').write_bytes(os.urandom(5 << 20))
    first.terminate()
    first.communicate(timeout=20)
    out, err = waiting.communicate(timeout=30)
    assert (waiting.returncode, out) == (125, b'') and b'disk: ' in err and b'98 MB must stay free' in err and list((root / 'j').iterdir()) == []


def test_a_folder_git_cannot_read_stops_the_run(world):
    world.server('one', {'run': 1})
    (world.tree / 'closed').mkdir()
    (world.tree / 'closed').chmod(0)
    code, out, err = world.run('run', '--', 'echo', 'ran')
    assert (code, out) == (125, b'') and 'nothing was run' in err and 'closed' in err
    (world.tree / '.gitignore').write_text('closed/\n')
    assert world.run('run', '--', 'echo', 'ran')[:2] == (0, b'ran\n')


def test_results_do_not_go_through_a_link(world):
    world.server('one', {'run': 1})
    (world.folder / 'other').mkdir()
    (world.tree / 'offload-results').symlink_to('../other')
    code, out, err = world.run('run', '--get', 'x', '--', 'touch', 'x')
    assert code == 125 and 'is a link' in err and list((world.folder / 'other').iterdir()) == []


def test_a_link_is_judged_by_where_it_ends(world):
    world.server('one', {'run': 1})
    (world.folder / 'outside').write_text('WORDS')
    (world.tree / '..odd').mkdir()
    for name, to in {'a': '.', 'b': 'a/../outside', 'c': 'b', 'd': '..odd', 'e': 'missing', 'sub/f': '../sub/new.txt', 'g': '/etc/hostname', 'i': '../tree/sub', 'h': 'h'}.items():
        (world.tree / name).symlink_to(to)
    code, out, err = world.run('run', '--', 'find', '.', '-type', 'l')
    assert code == 0 and sorted(out.decode().split()) == ['./a', './d', './e', './h', './sub/f'] and 'not sent: b, c, g, i\n' in err


def test_a_reader_that_goes_away_ends_the_command(world):
    root = world.server('one', {'run': 1})
    child = world.start('run', '--', 'yes')
    child.stdout.read(10)
    child.stdout.close()
    assert child.wait(20) == 141 and list((root / 'j').iterdir()) == []


def test_a_value_in_the_place_of_the_program_is_in_no_message(world):
    world.server('one', {'run': 1})
    (world.tree / 'words').write_text('')
    for word, ends in {'KEY=words': 127, 'KEY=' + 'words' * 60: 125, './words': 125, 'words/x': 125, 'none/words': 127}.items():
        code, _, err = world.run('run', '--', word, 'cargo', 'test')
        assert code == ends and 'words' not in err and 'the program that was to be run' in err
    for word in ('KEY=words', 'KEY=' + 'words' * 60):
        code, _, err = world.run('agy', word, 'x')
        assert code == 125 and 'words' not in err
