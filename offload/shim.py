#!/usr/bin/python3 -I
"""Stands in for cargo, pytest, python, npm and bun: builds and tests go to a server, anything else to the real tool.

Runs under its own name's link in shims/, or as a copy beside routing.py in the folder agy.py makes for one agy run;
there agy's sandbox has no network, so the request goes through the socket in that folder.
"""
import os
from pathlib import Path
import shutil
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from routing import options, split, validate


def main():
    here, name = Path(sys.argv[0]).parent, Path(sys.argv[0]).name
    args = [name, *sys.argv[1:]]
    if not split(args):
        # Another set of these links may be on the PATH too. Skip them all for this lookup; children still inherit PATH.
        path = [p for p in os.get_exec_path() if (Path(p) / name).resolve().name != 'shim.py']
        local = shutil.which(name, path=os.pathsep.join(path))
        if not local:
            print(f'offload: no {name} here', file=sys.stderr)
            return 127
        os.execv(local, [local, *args[1:]])
    args = validate(args)
    if (here / 'channel').is_socket():
        from agy import request
        return request(here / 'channel', args)
    offload = Path(__file__).resolve().parent.parent / 'bin/offload'
    os.execv(offload, [str(offload), 'run', *options(args), '--', *args])


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError) as error:
        print(f'offload: {error}', file=sys.stderr)
        sys.exit(125)
