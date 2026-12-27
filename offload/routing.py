"""One command table for the shims and the agy channel."""
import re
from pathlib import PurePosixPath

CARGO = {'build', 'test', 'check', 'clippy', 'b', 't', 'c'}
PYTHON = {'python', 'python3', 'python3.11'}
JS = {'npm', 'bun'}
SHIMS = sorted({'cargo', 'pytest', 'py.test'} | PYTHON | JS)


def split(argv):
    name, *args = argv
    if name in PYTHON:
        while args:
            if re.fullmatch(r'-[uBqEsOIb]+', args[0]):
                args.pop(0)
            elif re.fullmatch(r'-[uBqEsOIb]*m(?:pytest)?', args[0]):
                if args[0].endswith('mpytest'):
                    return split(['pytest', *args[1:]])
                if args[1:2] == ['pytest']:
                    return split(['pytest', *args[2:]])
                return None
            elif args[0] == '-W' and len(args) > 1 and args[1] in ('error', 'ignore', 'default', 'always', 'module', 'once'):
                del args[:2]
            elif (args[0].startswith('-') and args[0] not in ('-', '--', '-c', '-m')
                  and '-m' in args and args[args.index('-m') + 1:][:1] == ['pytest']):
                raise ValueError('unsupported python options before -m pytest')
            else:
                break
    if name in ('pytest', 'py.test'):
        if args in (['--version'], ['-V'], ['--help'], ['-h']):
            return None
        return 'pytest', args
    if name == 'cargo':
        while args and args[0] in ('-q', '--quiet', '-v', '-vv', '--verbose', '--locked', '--offline', '--frozen'):
            args.pop(0)
        if args and args[0] in CARGO:
            return 'cargo', args[1:]
        if args and args[0].startswith(('-', '+')) and CARGO.intersection(args):
            raise ValueError('unsupported cargo global options; put build/test first')
    if name in JS:
        while args and args[0] in ('--silent', '-s'):
            args.pop(0)
        if args and args[0] in ('run', 'run-script'):
            args.pop(0)
        if args and args[0] in ('test', 't', 'build'):
            return name, args[1:]
        if args and args[0].startswith('-') and {'build', 'test', 't'}.intersection(args):
            raise ValueError('unsupported global options; cd into the package first')
    return None


FLAGS = {
    'pytest': set('-s -x -v -vv -vvv -q -qq -qqq -ra -rA -rf -rs -l --quiet --verbose --disable-warnings --no-header --no-summary --collect-only --exitfirst --showlocals --lf --ff --last-failed --failed-first --strict-markers --doctest-modules --full-trace --durations-min=0'.split()),
    'cargo': set('--workspace --all --locked --offline --frozen --release --lib --bins --tests --examples --benches --doc --no-run --all-targets --all-features --no-default-features --keep-going --no-fail-fast --quiet -q -v -vv --verbose --nocapture --show-output --exact --ignored --include-ignored --list --skip -- -D -Dwarnings --no-deps'.split()),
    'js': set('-- --silent --run --watch=false --ci --coverage --runInBand --verbose --bail --if-present --no-color'.split()),
}
VALUES = {'pytest': {'-k', '-m', '--tb', '--maxfail', '--durations', '--color', '-p', '--capture', '--ignore', '-n', '--cov', '--cov-report'},
          'cargo': {'-p', '--package', '--bin', '--test', '--example', '--features', '-F', '--color', '--test-threads', '-j', '--jobs', '--exclude', '--target'},
          'js': {'-t', '--test-name-pattern', '--timeout', '--mode'}}


def validate(argv):
    if not isinstance(argv, list) or not argv or not all(type(s) is str and 0 < len(s) <= 2048 for s in argv):
        raise ValueError('expected build/test arguments')
    route = split(argv)
    if not route:
        raise ValueError('allowed: cargo build/test/check/clippy, pytest, python -m pytest, npm/bun test/build')
    tool, args = route
    group = 'js' if tool in JS else tool
    it = iter(args)
    for arg in it:
        if group == 'pytest' and arg in ('--co', '--cov'):
            continue
        if arg in FLAGS[group] or (group == 'pytest' and re.fullmatch('-[qsxvl]+', arg)) or (group == 'cargo' and re.fullmatch('-j[1-4]', arg)):
            continue
        opt, eq, val = arg.partition('=')
        if opt in VALUES[group]:
            if not eq:
                val = next(it, '')
            if opt in ('-j', '--jobs', '--test-threads', '-n'):
                if val in ('1', '2', '3', '4'):
                    continue
            elif opt == '-p' and group == 'pytest':
                if val == 'no:cacheprovider':
                    continue
            elif opt in ('--ignore', '--cov'):
                if re.fullmatch(r'[\w.][\w./-]*', val) and '..' not in PurePosixPath(val).parts:
                    continue
            elif opt == '--cov-report':
                if val in ('term', 'term-missing', 'term:skip-covered', 'html', 'xml', 'json', 'lcov'):
                    continue
            elif opt in ('--features', '-F') and re.fullmatch(r'[\w-]+(?:/[\w-]+)?(?:[, ]+[\w-]+(?:/[\w-]+)?)*', val):
                continue
            elif re.fullmatch(r'[\w][\w.,: +()-]*', val):
                continue
        elif re.fullmatch(r'[\w./][\w./:+\[\]-]*', arg) and not arg.startswith('/') and '..' not in PurePosixPath(arg).parts:
            continue
        # Never what was written: a name from the lists above, and which word of the command.
        raise ValueError(f"unsupported argument {opt + ' ' if opt in VALUES[group] else ''}(word {len(argv) - len([*it])})")
    if argv[0] in PYTHON:
        return ['python', *argv[1:]]
    if argv[0] == 'py.test':
        return ['pytest', *argv[1:]]
    return argv


def options(argv):
    """For `offload run`: these stand-ins know what they stand for, so nobody has to ask for the packages."""
    return ['--install'] if argv[0] in JS else []
