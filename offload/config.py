"""The server list and the names of what is pinned."""
import hashlib
from pathlib import Path
import tomllib

HOME = Path(__file__).resolve().parent.parent
SSH = ['/usr/bin/ssh', '-T', '-oBatchMode=yes', '-oConnectTimeout=15',
       '-oServerAliveInterval=15', '-oServerAliveCountMax=3', '-oForwardAgent=no']
MEMORY = {'run': 4096, 'omp': 900}  # MB reserved when the caller names none; omp with the files it keeps in memory


def servers(path=HOME / 'servers.toml'):
    """name -> settings, in the order of the file; sizes in MB."""
    table = tomllib.loads(path.read_text())['servers']
    for name, server in table.items():
        unknown = set(server) ^ {'ssh', 'dir', 'arch', 'jobs', 'keep_gb', 'disk_gb'}
        if unknown:
            raise ValueError(f'{path}: {name}: missing or unknown: {", ".join(sorted(unknown))}')
        if not server['jobs'].keys() <= MEMORY.keys():
            raise ValueError(f'{path}: {name}: jobs may be {", ".join(MEMORY)}')
        server['keep'] = int(server.pop('keep_gb') * 1024)
        server['disk'] = int(server.pop('disk_gb') * 1024)
    return table


def tools_here(path=HOME / 'servers.toml'):
    """May a model run with tools leave? If not, it runs here as if there were no offload."""
    return tomllib.loads(path.read_text())['tools_here']


def env_name():
    """The tool set these sources ask for. A server is usable once it holds this one."""
    return hashlib.sha256((HOME / 'pixi.toml').read_bytes() + b'\0' + (HOME / 'pixi.lock').read_bytes()).hexdigest()[:12]
