"""Files as one compressed tar stream inside a connection, both ways. Sent to the server with remote.py, so standard
library only. What is written is what was read, and nothing outlives the connection."""
import gzip
import io
import json
import os
import tarfile

CHUNK = 1 << 20
LONGEST = 8192   # bytes of the longest key
END = b'Z'       # type of the last entry: what could not be packed, and that nothing is missing after it


class Checked:
    """A file whose bytes are looked at before they go out, also where two pieces meet."""

    def __init__(self, file, look):
        self.file, self.look, self.tail = file, look, b''

    def read(self, size):
        data = self.file.read(size)
        self.look(self.tail + data)
        self.tail = (self.tail + data)[-LONGEST:]
        return data


def below(top, names, follow, left):
    """(name, path) of these files, and of all that is in those that are folders. Links stay links, except that with
    `follow` a link among the names stands for what it leads to."""
    for name in names:
        path = os.path.join(top, name)
        path = os.path.realpath(path) if follow else path
        yield name, path
        if os.path.isdir(path) and not os.path.islink(path):
            here = lambda p: os.path.normpath(os.path.join(name, os.path.relpath(p, path)))
            for folder, folders, files in os.walk(path, onerror=lambda e: left.append((here(e.filename), e.strerror))):
                for entry in folders + files:
                    yield here(os.path.join(folder, entry)), os.path.join(folder, entry)


def pack(out, top, names, look=lambda name, data: None, follow=False):
    """Write them to `out`; return [(name, why)] of what could not be. look(name, data) may raise before data goes out."""
    left = []
    with gzip.GzipFile(fileobj=out, mode='wb', compresslevel=1, mtime=0) as packed, \
            tarfile.open(fileobj=packed, mode='w|', bufsize=CHUNK, format=tarfile.GNU_FORMAT, copybufsize=CHUNK) as tar:
        for name, path in below(top, names, follow, left):
            file = None
            try:
                info = tar.gettarinfo(path, name)
                tar.inodes.clear()   # a second name of the same file is sent as a file of its own
                if info is None or not (info.isreg() or info.isdir() or info.issym()):
                    left.append((name, 'it is not a file'))
                    continue
                if info.isreg():
                    file = open(path, 'rb')
            except OSError as error:
                left.append((name, error.strerror))
                continue
            look(None, os.fsencode(name) + b'\0' + os.fsencode(info.linkname))
            if file:
                with file:
                    tar.addfile(info, Checked(file, lambda data: look(name, data)))
            else:
                tar.addfile(info)
        data = json.dumps(left).encode()
        info = tarfile.TarInfo('end')
        info.type, info.size = END, len(data)
        tar.addfile(info, io.BytesIO(data))
    return left


def unpack(stream, top):
    """Read such a stream to its end into a new folder. Returns [(name, why)] of what the other side left out."""
    left = None
    with gzip.GzipFile(fileobj=stream) as packed:
        with tarfile.open(fileobj=packed, mode='r|', bufsize=CHUNK) as tar:
            for info in tar:
                if info.type == END:
                    left = json.loads(tar.extractfile(info).read())
                    break
                mode = 0o755 if info.isdir() else info.mode & 0o755 | 0o600   # a folder still has to be written to
                tar.extract(info, top, filter=lambda info, _: info.replace(mode=mode, deep=False))
        while packed.read(CHUNK):   # to the checksum
            pass
    if left is None:
        raise EOFError('the files ended too early')
    return left
