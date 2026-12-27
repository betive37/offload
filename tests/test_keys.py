"""Which values count as keys: every form in every place of the list in the design, and what does not."""
from itertools import product
import os

import pytest

from offload import tree

LONG, SHORT = 'sk-Ab3/x+9=_zQ71LmN0pR', 'ab12cd34ef56'
FORMS = ['API_KEY={}', 'export DB_PASSWORD="{}"', "SECRET_2='{}' # note", '# OLD_TOKEN={}', 'token: {}', '  apiKey: "{}"', '{{"access_token": "{}", "b": 1}}',
         '{{"a":1,"client_secret":"{}"}}', 'apiKey: [{}]', 'apiKey:\n    - {}', 'pass = "{}"', 'DATABASE_URL=postgres://user:{}@host/db', 'SMTP_PASSWD={}\r']
PLACES = ['dev/a/.env', 'dev/a/b/.env.production', 'dev/a/b/c/.env', 'work/deep/down/in/it/.env', '.omp19/agent/models.yml', '.config/gh/hosts.yml',
          '.codex/auth.json', '.dori/google/token-x.json', '.netrc']


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    (tmp_path / 'work/.git').mkdir(parents=True)
    os.system(f'cd {tmp_path}/work && git init -q . && echo .env >.gitignore')
    return tmp_path


def put(home, place, text):
    (home / place).parent.mkdir(parents=True, exist_ok=True)
    (home / place).write_text(text)


def test_every_form_in_every_place(home):
    for place, form, value in product(PLACES, FORMS, (LONG, SHORT)):
        if '://' in form:
            value = value.replace('/', '')
        put(home, place, 'X=1\n' + form.format(value) + '\nLAST=2\n')
        assert value.encode() in tree.keys(home / 'work'), (place, form)
        (home / place).unlink()


def test_whole_files_environment_and_private_keys(home, monkeypatch):
    put(home, '.config/x/secrets/bot', SHORT + '\n')
    put(home, '.config/offload/pass', LONG)
    monkeypatch.setenv('SOME_API_KEY', 'fromtheenvironment1')
    body = ['b3BlbnNzaC1rZXktdjEAAAAABG5vbmU' * 2, 'QyNTUxOQAAACDy' * 5, 'AAAAC3NzaC1lZDI1' * 4]
    put(home, '.ssh/id', '\n'.join(['-----BEGIN OPENSSH PRIVATE KEY-----', *body, '-----END OPENSSH PRIVATE KEY-----', '']))
    found = tree.keys(home)
    assert {SHORT.encode(), LONG.encode(), b'fromtheenvironment1', *(line.encode() for line in body[1:])} <= set(found)
    assert body[0].encode() not in found and found == sorted(found, key=len, reverse=True)


def test_a_path_that_exists_is_no_key(home, monkeypatch):
    monkeypatch.setenv('PWD', str(home / 'work'))
    monkeypatch.setenv('SSH_ASKPASS', '/bin/sh')
    monkeypatch.setenv('OTHER_KEY', '/no/such/place/a1B2')
    put(home, 'dev/a/.env', f'TLS_KEY={home}/work\nSSH_KEY=~/work/.gitignore\n')
    assert tree.keys(home / 'work') == [b'/no/such/place/a1B2']


def test_what_is_no_key(home):
    put(home, 'dev/a/.env', """MODEL=claude-opus-with-a-long-name
ACCESS_TOKEN_EXPIRE_SECONDS=360000000000
EMPTY_KEY=
NEXT=plain-value-of-the-next-line
SHORT_KEY=a1b2c3
COUNT_TOKEN=1234567890123456
SECRET_KEY=changeme
OTHER_KEY=$API_KEY_FROM_ELSEWHERE
WEB_PUBLIC_KEY=BAbcdefgh1234567890
DATABASE_URL=postgres://postgres:postgres@localhost/db
APP_SECRET=replace-this-with-your-own-value
""")
    put(home, 'dev/a/.env.example', 'APP_SECRET=replace-this-with-your-own-value\n')
    put(home, '.config/x/papers.json', '{"key": "some/plain-name-2026"}')
    assert [k for k in tree.keys(home / 'work') if k.decode() in (home / 'dev/a/.env').read_text() + 'some/plain-name-2026'] == []
