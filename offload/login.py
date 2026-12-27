"""The login gateway: two omp services on this machine's loopback, and the pass that servers use.

`omp auth-broker` reads this account's logins the way every omp here does; `omp auth-gateway` forwards model requests
with them. A server only ever gets the pass below: it works through the tunnel of a running job, for the listed
providers, and cannot read or change logins.
"""
import base64
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess as sp

BROKER, GATEWAY = 18765, 18764
STATE = Path.home() / '.config/offload'
UNITS = Path.home() / '.config/systemd/user'
OMP = Path.home() / '.local/opt/omp-current/omp'

UNIT = '''[Unit]
Description={about}
{after}
[Service]
Environment=PI_CONFIG_DIR=.omp19 PI_CODING_AGENT_DIR=%h/.omp19/agent PI_NATIVES_DIR=%h/.omp19/natives {env}
ExecStart=%h/.local/opt/omp-current/omp {command}
Restart=on-failure
RestartSec=5
# omp waits up to 125 s for a token refresh in flight; killing it earlier would lose the login
TimeoutStopSec=140
SuccessExitStatus=143
MemoryHigh=1G

[Install]
WantedBy=default.target
'''


def encode(data):
    return base64.b64encode(data).decode()


@contextlib.contextmanager
def locked(name):
    STATE.mkdir(mode=0o700, exist_ok=True)
    with (STATE / f'{name}.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def token():
    return (STATE / 'pass').read_text()


def models(providers, port, key):
    """`key`: the pass, or the name of an environment variable that will hold it."""
    return json.dumps({'providers': {p.rstrip('/'): dict(transport='pi-native', baseUrl=f'http://127.0.0.1:{port}', apiKey=key)
                                     for p in providers}})


def private(path, text):
    new = path.with_name(path.name + '.new')
    with open(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as file:
        file.write(text)
    new.replace(path)


def start(providers):
    STATE.mkdir(mode=0o700, exist_ok=True)
    if not (STATE / 'pass').exists():
        private(STATE / 'pass', secrets.token_urlsafe(32))
    digest = hashlib.sha256(token().encode()).hexdigest()
    private(STATE / 'clients.json', json.dumps({'servers': {'tokenSha256': digest, 'models': [p + '*' for p in providers]}}))
    (UNITS / 'offload-broker.service').write_text(UNIT.format(
        about='Logins for offloaded model runs (loopback only)', after='', env='', command=f'auth-broker serve --bind=127.0.0.1:{BROKER}'))
    (UNITS / 'offload-gateway.service').write_text(UNIT.format(
        about='Model requests of offloaded runs (loopback only)', after='Requires=offload-broker.service\nAfter=offload-broker.service\n',
        env=f'OMP_AUTH_BROKER_URL=http://127.0.0.1:{BROKER}', command=f'auth-gateway serve --bind=127.0.0.1:{GATEWAY} --clients={STATE}/clients.json'))
    sp.run(['systemctl', '--user', 'daemon-reload'], check=True)
    return sp.run(['systemctl', '--user', 'enable', '--now', 'offload-broker', 'offload-gateway']).returncode


def stop():
    return sp.run(['systemctl', '--user', 'disable', '--now', 'offload-gateway', 'offload-broker']).returncode
