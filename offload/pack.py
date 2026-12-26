"""Files as one compressed tar stream inside a connection, both ways. Sent to the server with remote.py, so standard
library only. What is written is what was read, and nothing outlives the connection."""
import contextlib
import gzip
import io
import os
import tarfile

CHUNK = 1 << 20


def below(top, names):
    """These files, and folders with all that is in them, as names relative to top."""
    for name in names:
        yield name
        path = os.path.join(top, name)
        if os.path.isdir(path) and not os.path.islink(path):
            for folder, folders, files in os.walk(path):
                for entry in folders + files:
                    yield os.path.relpath(os.path.join(folder, entry), top)


def pack(out, top, names, check=None):
    """Write them to `out` and return how many. Left out: links that lead out of top, sockets and the like, and what has
    gone away meanwhile. check(name, data) may raise before that file is written."""
    count = 0
    with gzip.GzipFile(fileobj=out, mode='wb', compresslevel=1, mtime=0) as packed, \
            tarfile.open(fileobj=packed, mode='w|', bufsize=CHUNK, format=tarfile.GNU_FORMAT) as tar:
        for name in names:
            path, data = os.path.join(top, name), b''
            with contextlib.suppress(FileNotFoundError):
                info = tar.gettarinfo(path, name)
                tar.inodes.clear()   # a second name of the same file is sent as a file of its own
                if info is None or not (info.isreg() or info.isdir() or info.issym()):
                    continue
                if info.issym() and (os.path.isabs(info.linkname) or
                                     os.path.normpath(os.path.join(os.path.dirname(name), info.linkname)).split('/')[0] == '..'):
                    continue
                if info.isreg():
                    with open(path, 'rb') as file:
                        data = file.read()
                    info.size = len(data)
                    if check:
                        check(name, data)
                tar.addfile(info, io.BytesIO(data))
                count += 1
    return count


def unpack(stream, top, trust):
    """Read such a stream to its end. Returns (how many arrived, names refused because they would lead out of top)."""
    count, refused = 0, []
    with gzip.GzipFile(fileobj=stream) as packed:
        with tarfile.open(fileobj=packed, mode='r|', bufsize=CHUNK) as tar:
            for info in tar:
                count += 1
                try:
                    tar.extract(info, top, filter='tar' if trust else 'data')
                except tarfile.FilterError:
                    refused.append(info.name)
        while packed.read(CHUNK):   # to the checksum: a stream that was cut raises here at the latest
            pass
    return count, refused
