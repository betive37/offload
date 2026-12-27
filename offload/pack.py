"""Files as one compressed tar stream inside a connection, both ways. Sent to the server with remote.py, so standard
library only. What is written is what was read, and nothing outlives the connection."""
import gzip
import io
import json
import os
from pathlib import PurePath
import tarfile

CHUNK = 1 << 20
END = b'Z'       # type of the last entry: what could not be packed, and that nothing is missing after it


def results(top, names, left):
    """(name, path) of these files and of all that is in those that are folders, each once. A link among the names stands
    for what it leads to; those found in a folder stay links."""
    seen = set()
    names = {os.path.normpath(name) for name in names}
    # A named file below a link that is in a named folder: that link has to be a folder there, so it counts as named.
    names |= {str(above) for name in names for above in PurePath(name).parents
              if os.path.islink(os.path.join(top, above)) and any(above.is_relative_to(other) for other in names)}
    for name in sorted(names, key=lambda name: name.count('/') if name != '.' else -1, reverse=True):   # what was named goes before its folder
        path = os.path.realpath(os.path.join(top, name))
        here = lambda p: os.path.normpath(os.path.join(name, os.path.relpath(p, path)))
        new = lambda folder, entries: [e for e in entries if here(os.path.join(folder, e)) not in seen]
        if name not in seen:
            seen.add(name)
            yield name, path
        for folder, folders, files in os.walk(path, onerror=lambda e: left.append((here(e.filename), e.strerror))) if os.path.isdir(path) else ():
            folders[:] = new(folder, folders)
            for entry in folders + new(folder, files):
                entry = os.path.join(folder, entry)
                seen.add(here(entry))
                yield here(entry), entry


def pack(out, files, left=None, kept=None, top=None):
    """Write these (name, path) to `out`, a folder without what is in it; return [(name, why)] of what could not be.
    With a list as `kept`, links that lead out of `top`, as written or in the end, do not go but are added to it."""
    left = [] if left is None else left
    with gzip.GzipFile(fileobj=out, mode='wb', compresslevel=1, mtime=0) as packed, \
            tarfile.open(fileobj=packed, mode='w|', bufsize=CHUNK, format=tarfile.GNU_FORMAT, copybufsize=CHUNK) as tar:
        for name, path in files:
            file = None
            try:
                info = tar.gettarinfo(path, name)
                tar.inodes.clear()   # a second name of the same file is sent as a file of its own
                if info is None or not (info.isreg() or info.isdir() or info.issym()):
                    left.append((name, 'it is not a file'))
                    continue
                if kept is not None and info.issym() and (
                        os.path.normpath(os.path.join(os.path.dirname(name), info.linkname)).split('/')[0] in ('', '..')   # as written
                        or not PurePath(os.path.realpath(os.path.join(os.path.dirname(path), info.linkname))).is_relative_to(top)):
                    kept.append(name)
                    continue
                if info.isreg():
                    file = open(path, 'rb')
            except OSError as error:
                left.append((name, error.strerror))
                continue
            if file:
                with file:
                    tar.addfile(info, file)
            else:
                tar.addfile(info)
        data = json.dumps(left).encode()
        info = tarfile.TarInfo('end')
        info.type, info.size = END, len(data)
        tar.addfile(info, io.BytesIO(data))
    return left


def unpack(stream, top):
    """Read such a stream to its end into a folder where nothing has these names; the folder itself stays as it is.
    Returns [(name, why)] of what the other side left out."""
    left = None
    with gzip.GzipFile(fileobj=stream) as packed:
        with tarfile.open(fileobj=packed, mode='r|', bufsize=CHUNK) as tar:
            for info in tar:
                if info.type == END:
                    left = json.loads(tar.extractfile(info).read())
                    break
                if info.name == '.':
                    continue
                mode = info.mode & 0o755 | (0o700 if info.isdir() else 0o600)   # a folder still has to be written to
                tar.extract(info, top, filter=lambda info, _: info.replace(mode=mode, deep=False))
        while packed.read(CHUNK):   # to the checksum
            pass
    if left is None:
        raise EOFError('the files ended too early')
    return left
