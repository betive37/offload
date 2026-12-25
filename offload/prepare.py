"""Make a server usable: pinned tools, a short check, and only then the mark that jobs look for."""
import json
from pathlib import Path
import shlex
import subprocess as sp
import tempfile

from .config import HOME, SSH, env_name, servers
from .job import CODE, command, note

PIXI = '0.87.0'
PIXI_SHA256 = {'x86_64': '8b101f60fcd7a3792e5788f92477f9e5d77ab7aa57f30ab25e244fbf7bac6aa7',
               'aarch64': 'd30d089b12d00802d01cb5c87a5a74b2259feee045b4fef75956249910c08f34'}

INSTALL = r'''
set -euo pipefail
umask 077
[ "$(uname -m)" = "$arch" ] || { echo "the list says $arch, the server is $(uname -m)" >&2; exit 1; }
mkdir -p "$dir"; cd "$dir"
mkdir -p env omp queue j cache kept pixi
exec 9>prepare.lock
flock -n 9 || { echo "another prepare is running there" >&2; exit 1; }
if [ "$(pixi/pixi --version 2>/dev/null)" != "pixi $pixi" ]; then
  curl -fsSL --retry 5 --connect-timeout 20 --speed-limit 50000 --speed-time 20 -o pixi/new.tar.gz "https://github.com/prefix-dev/pixi/releases/download/v$pixi/pixi-$arch-unknown-linux-musl.tar.gz"
  echo "$sha  pixi/new.tar.gz" | sha256sum -c - >/dev/null
  tar -xzf pixi/new.tar.gz -C pixi; rm pixi/new.tar.gz
fi
export PIXI_CACHE_DIR="$PWD/cache/pixi" PIXI_HOME="$PWD/pixi/home" PIXI_NO_PROGRESS=true TMPDIR="$PWD/cache/tmp"
mkdir -p "$TMPDIR"
pixi="$PWD/pixi/pixi"
mkdir -p "env/$env"; cd "env/$env"
[ ! -f ready.json ] || exit 0
[ ! -d .pixi ] || chmod -R u+w .pixi
printf %s "$toml" >pixi.toml; printf %s "$lock" >pixi.lock
for try in 1 2 3; do   # packages that arrived stay in the cache
  nice -n 15 "$pixi" install --frozen >&2 && break
  [ $try -lt 3 ]
done
"$pixi" shell-hook --frozen --json >hook.json
chmod -R a-w .pixi   # jobs share it
'''

CHECKS = {
    'python': 'python --version; python -c "import numpy, scipy.signal, sklearn, librosa, fastapi, psycopg, pytest, zoneinfo; '
              "assert str(zoneinfo.ZoneInfo('Asia/Seoul')) == 'Asia/Seoul'\"; python --version",
    'node': """node -e 'require("fs").writeFileSync("n", "ok")'; npm --version >/dev/null; node --version""",
    'bun': "echo 'console.log(6 * 7)' >a.ts; [ $(bun a.ts) = 42 ]; bun --version",
    'c': "cmake --version >/dev/null; make --version >/dev/null; echo 'int main(){return 0;}' >a.c; cc a.c -o a; ./a; cc --version | head -1",
    'rust': "echo 'fn main(){println!(\"ok\");}' >b.rs; rustc b.rs; [ $(./b) = ok ]; cargo clippy --version >/dev/null; rustfmt --version >/dev/null; cargo --version",
    'git': 'git init -q g; cd g; git commit -q --allow-empty -m x; git --version',
    'sqlite': "[ $(sqlite3 :memory: 'select 6*7') = 42 ]; sqlite3 --version | cut -c1-6",
    'audio': 'ffmpeg -v error -f lavfi -i sine=d=0.1 a.wav; file a.wav | grep -q WAVE; ffmpeg -version | head -1 | cut -c1-20',
    'files': 'jq --version >/dev/null; rg --version >/dev/null; pdftotext -v 2>/dev/null; redis-server --version >/dev/null; '
             'zip -q z.zip a.c; unzip -tq z.zip >/dev/null; lsof -v 2>/dev/null; rsync --version | head -1',
}

RELEASES = 'https://github.com/can1357/oh-my-pi/releases/download'
SIGNER = 'Stencil Labs, Inc.'


def ask(server, line, request, show=None):
    """Run one non-job request on the server; returns its answers."""
    child = sp.Popen([*SSH, server['ssh'], line], stdin=sp.PIPE, stdout=sp.PIPE)
    with child:
        child.stdin.write(json.dumps(request).encode() + b'\n')
        child.stdin.flush()
        answers = []
        for text in child.stdout:
            if text.startswith(b'offload '):
                answers.append(json.loads(text[8:]))
                if show:
                    show(answers[-1])
    return child.returncode, answers


def show(answer):
    if 'check' in answer:
        note(f"  {'ok  ' if answer['ok'] else 'FAIL'} {answer['check']:<8} {answer['text']}")
    else:
        note(' ', answer.get('done') or answer.get('why'))


def prepare(name, keep_old=False):
    server, env = servers()[name], env_name()
    note(f'{name}: tools {env}')
    values = dict(dir=server['dir'], arch=server['arch'], env=env, pixi=PIXI, sha=PIXI_SHA256[server['arch']],
                  toml=(HOME / 'pixi.toml').read_text(), lock=(HOME / 'pixi.lock').read_text())
    script = ''.join(f'{k}={shlex.quote(v)}\n' for k, v in values.items()) + INSTALL
    if sp.run([*SSH, server['ssh'], 'bash -s'], input=script.encode()).returncode:
        note(f'{name}: install failed')
        return 1
    line = f"cd {shlex.quote(server['dir'])} && exec env/{env}/.pixi/envs/default/bin/python3 -Iu -c {shlex.quote(CODE)}"
    code, _ = ask(server, line, dict(do='ready', env=env, checks=CHECKS, keep_old=keep_old), show)
    if code:
        note(f'{name}: the check failed; it stays unusable')
        return 1
    if 'omp' in server['jobs']:
        from .omp import local_version  # omp.py imports this file
        if code := prepare_omp(name, local_version()):
            return code
    note(f'{name}: ready')
    return 0


def signed_hash(version, asset):
    """The asset's SHA-256 from the release's list, after checking the publisher's signature on that list."""
    with tempfile.TemporaryDirectory() as folder:
        sums, sig, cert = (str(Path(folder) / n) for n in ('sums', 'sig', 'cert'))
        for path, name in ((sums, 'SHA256SUMS.txt'), (sig, 'SHA256SUMS.txt.p7s')):
            sp.run(['curl', '-fsSL', '--retry', '3', '-o', path, f'{RELEASES}/v{version}/{name}'], check=True)
        sp.run(['openssl', 'cms', '-verify', '-inform', 'DER', '-in', sig, '-content', sums, '-binary', '-purpose', 'any',
                '-CApath', '/etc/ssl/certs', '-signer', cert, '-out', '/dev/null'], check=True, stderr=sp.DEVNULL)
        about = sp.check_output(['openssl', 'x509', '-in', cert, '-noout', '-subject', '-nameopt', 'multiline', '-ext', 'extendedKeyUsage'], text=True)
        if not any(l.split('=', 1)[-1].strip() == SIGNER for l in about.splitlines() if 'organizationName' in l) or 'Code Signing' not in about:
            raise ValueError(f'omp {version}: the hash list is not signed by {SIGNER}')
        for line in Path(sums).read_text().splitlines():
            digest, _, name = line.partition(' ')
            if name.strip().lstrip('*') == asset:
                return digest
    raise ValueError(f'omp {version}: no {asset} in the release')


def prepare_omp(name, version):
    server = servers()[name]
    asset = {'x86_64': 'omp-linux-x64', 'aarch64': 'omp-linux-arm64'}[server['arch']]
    request = dict(do='omp', omp=version, url=f'{RELEASES}/v{version}/{asset}', sha256=signed_hash(version, asset))
    code, _ = ask(server, command(server, env_name()), request, show)
    if code:
        note(f'{name}: omp {version} could not be installed')
    return code


def status():
    env = env_name()
    for name, server in servers().items():
        try:
            code, answers = ask(server, command(server, env), dict(do='status'))
        except OSError as error:
            code, answers = 1, [dict(why=str(error))]
        if not answers or 'running' not in answers[0]:
            print(f"{name}: not usable: {answers[0]['why'] if answers else f'ssh exit {code}'}")
            continue
        a = answers[0]
        kinds = [r['kind'] for r in a['running']]
        seats = ', '.join(f"{k} {kinds.count(k)}/{n}" + (f" (+{a['waiting'].count(k)} waiting)" if k in a['waiting'] else '')
                          for k, n in server['jobs'].items())
        print(f"{name}: ready; {seats}; memory {a['memory'][1] >> 10} of {a['memory'][0] >> 10} GB free, disk {a['disk'] >> 10} GB free")
        for r in a['running']:
            print(f"  {r['kind']}: {r['what']}")
    return 0
