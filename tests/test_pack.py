"""What comes over in one stream: every kind of thing, asked for by its name or with the folder it is in."""
import io
from itertools import permutations, product
import os
import tarfile

import pytest

from offload.pack import pack, results, unpack

KINDS = {
    'file': lambda p: p.write_text('text'), 'empty': lambda p: p.touch(), 'program': lambda p: (p.touch(), p.chmod(0o755)),
    'folder': lambda p: ((p / 'a/b').mkdir(parents=True), (p / 'a/f').write_text('text')),
    'closed folder': lambda p: (p.mkdir(), (p / 'f').write_text('text'), p.chmod(0o500)),
    'link to file': lambda p: (p.with_name('x').write_text('text'), p.symlink_to('x')),
    'link to folder': lambda p: (p.with_name('y').mkdir(), (p.with_name('y') / 'f').write_text('text'), p.symlink_to('y')),
    'link out': lambda p: p.symlink_to('/etc/hostname'), 'dangling link': lambda p: p.symlink_to('gone'),
    'second name': lambda p: (p.with_name('z').write_text('text'), p.hardlink_to(p.with_name('z'))),
    'unreadable file': lambda p: (p.write_text('text'), p.chmod(0)), 'unreadable folder': lambda p: (p.mkdir(), (p / 'f').touch(), p.chmod(0)),
    'fifo': lambda p: os.mkfifo(p), 'missing': lambda p: None}


def shape(path):
    """A tree as nested values."""
    if path.is_symlink():
        return 'link to ' + os.readlink(path)
    if path.is_dir():
        return {p.name: shape(p) for p in path.iterdir()}
    return (path.read_text(), bool(path.stat().st_mode & 0o100)) if path.exists() else None


def table(kind, asked):
    """(what is there afterwards, is something reported)"""
    text, by_name = ('text', False), asked == 'by name'
    return {
        'file': (text, False), 'empty': (('', False), False), 'program': (('', True), False), 'second name': (text, False),
        'folder': ({'a': {'b': {}, 'f': text}}, False), 'closed folder': ({'f': text}, False),
        'link to file': (text if by_name else 'link to x', False), 'link to folder': ({'f': text} if by_name else 'link to y', False),
        'link out': ((open('/etc/hostname').read(), False) if by_name else 'link to /etc/hostname', False),
        'dangling link': (None, True) if by_name else ('link to gone', False),
        'unreadable file': (None, True), 'unreadable folder': ({}, True), 'fifo': (None, True), 'missing': (None, by_name)}[kind]


@pytest.mark.skipif(os.getuid() == 0, reason='root reads everything')
@pytest.mark.parametrize('kind, asked', list(product(KINDS, ['by name', 'with its folder'])))
def test_every_kind_of_result(tmp_path, kind, asked):
    there, here = tmp_path / 'there', tmp_path / 'here'
    (there / 'out').mkdir(parents=True)
    here.mkdir()
    KINDS[kind](there / 'out/it')
    stream = io.BytesIO()
    left = []
    pack(stream, results(there, ['out/it' if asked == 'by name' else 'out'], left), left=left)
    stream.seek(0)
    left = unpack(stream, here)
    expected, reported = table(kind, asked)
    assert shape(here / 'out/it') == expected and [name for name, _ in left] == ['out/it'] * reported
    if (there / 'out/it').is_dir() and not (there / 'out/it').is_symlink():
        (there / 'out/it').chmod(0o700)


def test_a_stream_that_was_cut_is_noticed_wherever_that_was(tmp_path):
    (tmp_path / 'f').write_bytes(os.urandom(3000))
    stream = io.BytesIO()
    pack(stream, [('f', tmp_path / 'f')])
    whole = stream.getvalue()
    for cut in range(0, len(whole), 97):
        with pytest.raises((OSError, EOFError, tarfile.TarError)):   # what the callers expect
            unpack(io.BytesIO(whole[:cut]), tmp_path / 'new')
    assert unpack(io.BytesIO(whole), tmp_path / 'new') == []


def test_a_file_that_shrinks_meanwhile_is_no_short_file(tmp_path):
    (tmp_path / 'f').write_bytes(os.urandom(3 << 20))

    class Out(io.BytesIO):
        def write(self, data):
            if len(data) > 1000:   # the first piece of it, not a header
                os.truncate(tmp_path / 'f', 10)
            return super().write(data)
    with pytest.raises(OSError):
        pack(Out(), [('f', tmp_path / 'f')])


def test_each_thing_comes_once_and_what_was_named_wins(tmp_path):
    """Every set of names, in every order: a link that was named is what it leads to, also when its folder was named."""
    there = tmp_path / 'there'
    (there / 'out/1').mkdir(parents=True)
    (there / 'out/1/f').write_text('text')
    (there / 'out/latest').symlink_to('1')
    for number, names in enumerate(names for size in range(1, 5) for names in permutations(['.', 'out', 'out/latest', 'out/1/f', 'out/latest/f', 'out/'], size)):
        listed = [name for name, _ in results(there, names, [])]
        assert len(listed) == len(set(listed)), names
        stream = io.BytesIO()
        pack(stream, results(there, names, []))
        stream.seek(0)
        assert unpack(stream, tmp_path / str(number)) == []
        got = shape(tmp_path / str(number) / 'out')
        whole = {'.', 'out', 'out/'} & set(names)
        assert got.get('latest') == ({'f': ('text', False)} if {'out/latest', 'out/latest/f'} & set(names) else 'link to 1' if whole else None), names
        assert ('1' in got) == bool(whole or 'out/1/f' in names), names


def test_the_folder_it_goes_to_stays_as_it_is(tmp_path):
    there, here = tmp_path / 'there', tmp_path / 'here'
    (there / 'private').mkdir(parents=True)
    (there / 'private').chmod(0o700)
    here.mkdir(mode=0o700)
    os.utime(here, (1, 1))
    stream = io.BytesIO()
    pack(stream, results(there, ['.'], []))
    stream.seek(0)
    unpack(stream, here)
    assert here.stat().st_mode & 0o777 == 0o700 == (here / 'private').stat().st_mode & 0o777
