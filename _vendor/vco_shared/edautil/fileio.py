"""Atomic JSON writes and file hashing."""
import hashlib
import json
import os
import stat
import tempfile

CHUNK = 1024 * 1024


def _umask():
    mask = os.umask(0)
    os.umask(mask)
    return mask


def atomic_write_text(path, text, fsync=False, mode=None, encoding='utf-8'):
    """Write ``text`` to ``path`` atomically: a uniquely named temporary file in the same directory (concurrent
    writers never share a temporary name), permissions ``mode`` or 0666 & ~umask (what ``open()`` would give, not
    mkstemp's 0600), optional fsync of the file and its directory, then ``os.replace``. Returns ``path``."""
    path = os.fspath(path) if hasattr(os, 'fspath') else str(path)
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix='.%s.' % os.path.basename(path), suffix='.tmp', dir=directory)
    try:
        with os.fdopen(fd, 'w', encoding=encoding) as fh:
            fh.write(text)
            if fsync:
                fh.flush()
                os.fsync(fh.fileno())
        os.chmod(tmp, (0o666 & ~_umask()) if mode is None else mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    if fsync:
        try:
            dfd = os.open(directory, os.O_RDONLY)
        except OSError:
            return path
        try:
            os.fsync(dfd)
        except OSError:
            pass
        finally:
            os.close(dfd)
    return path


def atomic_write_json(path, obj, indent=2, sort_keys=False, fsync=False, mode=None, ensure_ascii=False,
                      default=None):
    """``json.dumps(obj)`` + newline written with :func:`atomic_write_text`. Returns ``path``."""
    text = json.dumps(obj, indent=indent, sort_keys=sort_keys, ensure_ascii=ensure_ascii, default=default)
    return atomic_write_text(path, text + '\n', fsync=fsync, mode=mode)


def sha256_file(path, nofollow=False):
    """sha256 hex digest of a file's bytes. ``nofollow=True``: the final path component must not be a symbolic link
    and must be a regular file (``O_NOFOLLOW`` + fstat; for files a tool did not write itself), else OSError."""
    flags = os.O_RDONLY
    if nofollow:
        flags |= getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(str(path), flags)
    try:
        if nofollow and not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError('%s is not a regular file' % path)
        digest = hashlib.sha256()
        with os.fdopen(fd, 'rb', closefd=False) as fh:
            for chunk in iter(lambda: fh.read(CHUNK), b''):
                digest.update(chunk)
        return digest.hexdigest()
    finally:
        os.close(fd)


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()
