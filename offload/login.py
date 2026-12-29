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
import select
import subprocess as sp
import sys
import time

BROKER, GATEWAY = 18765, 18764
STATE = Path.home() / '.config/offload'
UNITS = Path.home() / '.config/systemd/user'
OMP = Path.home() / '.local/opt/omp-current/omp'

ENV = 'PI_CONFIG_DIR=.omp19 PI_CODING_AGENT_DIR=%h/.omp19/agent PI_NATIVES_DIR=%h/.omp19/natives'
BROKER_UNIT = f'''[Unit]
Description=Logins for offloaded model runs (loopback only)

[Service]
Environment={ENV}
ExecStart=%h/.local/opt/omp-current/omp auth-broker serve --bind=127.0.0.1:{BROKER}
Restart=on-failure
RestartSec=5
# omp waits up to 125 s for a token refresh in flight; killing it earlier would lose the login
TimeoutStopSec=140
SuccessExitStatus=143
MemoryHigh=1G

[Install]
WantedBy=default.target
'''

GATEWAY_UNIT = f'''[Unit]
Description=Model requests of offloaded runs (loopback only)
Requires=offload-broker.service
After=offload-broker.service
StartLimitIntervalSec=30min
StartLimitBurst=3
OnFailure=dori-sched-fail@%n.service

[Service]
Type=notify
NotifyAccess=all
Environment={ENV} OMP_AUTH_BROKER_URL=http://127.0.0.1:{BROKER}
Environment=PI_STREAM_IDLE_TIMEOUT_MS=1800000 PI_STREAM_FIRST_EVENT_TIMEOUT_MS=2700000
Environment=PI_CODEX_WEBSOCKET_IDLE_TIMEOUT_MS=1800000 PI_CODEX_WEBSOCKET_FIRST_EVENT_TIMEOUT_MS=2700000
ExecStart=/usr/bin/python3 -I %h/.local/opt/offload/current/offload/login.py
Restart=always
RestartMode=direct
RestartSec=5
TimeoutStartSec=90
TimeoutStopSec=10
MemoryHigh=4G
MemoryMax=6G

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
    UNITS.mkdir(parents=True, exist_ok=True)
    STATE.mkdir(mode=0o700, exist_ok=True)
    if not (STATE / 'pass').exists():
        private(STATE / 'pass', secrets.token_urlsafe(32))
    digest = hashlib.sha256(token().encode()).hexdigest()
    private(STATE / 'clients.json', json.dumps({'servers': {'tokenSha256': digest, 'models': [p + '*' for p in providers]}}))
    (UNITS / 'offload-broker.service').write_text(BROKER_UNIT)
    (UNITS / 'offload-gateway.service').write_text(GATEWAY_UNIT)
    sp.run(['systemctl', '--user', 'daemon-reload'], check=True)
    return sp.run(['systemctl', '--user', 'enable', '--now', 'offload-broker', 'offload-gateway']).returncode


def stop():
    return sp.run(['systemctl', '--user', 'disable', '--now', 'offload-gateway', 'offload-broker']).returncode


def _healthy() -> bool:
    # A total deadline, not an inactivity timeout. Never follow redirects or use a proxy.
    probe = sp.run(['/usr/bin/curl', '-q', '-fs', '--noproxy', '*', '--max-time', '5', '--max-filesize', '1024',
                    '--write-out', '%{http_code}',
                    f'http://127.0.0.1:{GATEWAY}/healthz'], stdout=sp.PIPE)
    if probe.returncode or not probe.stdout.endswith(b'200'):
        return False
    try:
        reply = json.loads(probe.stdout[:-3])
    except ValueError:
        return False
    return isinstance(reply, dict) and reply.get('ok') is True


def _gateway() -> str:
    # Only systemd restarts us. Leaving this unit also stops its omp, never the broker.
    extension = Path(__file__).resolve().with_name('gateway.ts')
    read, write = os.pipe()
    child = sp.Popen([OMP, 'auth-gateway', 'serve', f'--bind=127.0.0.1:{GATEWAY}',
                      f'--clients={STATE}/clients.json', '--extension', extension],
                     stdin=sp.PIPE, pass_fds=(write,), env=os.environ | {'OFFLOAD_READY_FD': str(write)})
    os.close(write)
    while not _healthy():
        if child.poll() is not None:
            return 'gateway exited during startup'
        time.sleep(1)
    # The registry is final only once the listener is up. Missing extensions are not fatal to omp.
    child.stdin.close()  # EOF releases the extension's registration check.
    with os.fdopen(read, 'rb') as registration:
        if not select.select([registration], [], [], 5)[0] or registration.read(1) != b'1':
            return 'offload gateway extension missing or not registered'
    sp.run(['/usr/bin/systemd-notify', '--ready'], check=True)
    failures = 0
    while True:
        try:
            return f'gateway exited with status {child.wait(timeout=10)}'
        except sp.TimeoutExpired:
            failures = 0 if _healthy() else failures + 1
            if failures == 3:
                return 'offload gateway failed three consecutive health checks'


if __name__ == '__main__':
    sys.exit(_gateway())
