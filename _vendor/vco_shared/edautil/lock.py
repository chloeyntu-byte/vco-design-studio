"""Advisory file lock (fcntl.flock) as a context manager. Local exclusion only (one host); queueing between
agents is the caller's business (``command_wrapper``)."""
import contextlib
import errno
import fcntl
import os
import time


class LockTimeout(OSError):
    pass


@contextlib.contextmanager
def flock_ctx(path, exclusive=True, timeout=None, poll=0.2, mode=0o666):
    """Hold a flock on ``path`` (created if missing; never deleted) for the ``with`` block.
    ``timeout``: None = wait forever, 0 = try once, > 0 seconds; LockTimeout when not acquired. Yields the fd."""
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, mode)
    op = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    try:
        if timeout is None:
            fcntl.flock(fd, op)
        else:
            end = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(fd, op | fcntl.LOCK_NB)
                    break
                except OSError as e:
                    if e.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                        raise
                    if time.monotonic() >= end:
                        raise LockTimeout('lock %s not acquired within %ss' % (path, timeout))
                    time.sleep(poll)
        try:
            yield fd
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
