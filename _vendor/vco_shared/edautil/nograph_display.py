"""A private X display for ``virtuoso -nograph`` (and OCEAN) children.

``-nograph`` ignores ``DISPLAY``: every such Virtuoso of one account shares one Cadence-started virtual display
(``cdsXvnc :80``). That server belongs to whichever job started it and ends with it or with its last client, so an
unrelated job, or the next one in a queue, can die with ``IO Error ... on Display "<host>:80"``. Cadence reads the
display to use instead from ``CDS_NOGRAPH_DISPLAY``.

:func:`environment` returns the environment for such a child. ``CDS_NOGRAPH_DISPLAY`` already set: unchanged (the caller
decides). Else one virtual display (Xvfb or Xvnc, whichever is installed) is started for this process on first use,
shared by its children and stopped when the process ends, also when it is killed. Without an X server program, or with
``VCO_NOGRAPH_DISPLAY=shared``, the environment is returned unchanged (Cadence's own shared display).
"""
import atexit
import os
import select
import shutil
import subprocess
import threading

ENV = 'CDS_NOGRAPH_DISPLAY'
OPT_OUT = 'VCO_NOGRAPH_DISPLAY'          # 'shared': keep Cadence's shared display
START_TIMEOUT = 30.0
# stdin is a pipe held open by the owner: when the owner ends, however it ends, ``read`` returns and the server is stopped
_KEEPER = ('exec 3<&0; "$@" </dev/null 3<&- & p=$!; (read x <&3; kill $p 2>/dev/null) & w=$!; exec 3<&-; wait $p; '
           'kill $w 2>/dev/null')
_lock = threading.Lock()
_server = {}


def _command(fd):
    for name, extra in (('Xvfb', ['-screen', '0', '1280x1024x24']),
                        ('Xvnc', ['-geometry', '1280x1024', '-depth', '24', '-SecurityTypes', 'None', '-localhost'])):
        program = shutil.which(name)
        if program:
            return [program, '-displayfd', str(fd), '-nolisten', 'tcp'] + extra
    return None


def _start():
    number_read, number_write = os.pipe()
    life_read, life_write = os.pipe()
    proc = None
    try:
        # a system program: not with the libraries an EDA environment puts in front
        env = {k: v for k, v in os.environ.items() if k not in ('LD_LIBRARY_PATH', 'LD_PRELOAD')}
        command = _command(number_write)
        if not command:
            return None
        proc = subprocess.Popen(['/bin/sh', '-c', _KEEPER, 'nograph-display'] + command, stdin=life_read,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, pass_fds=(number_write,), env=env,
                                start_new_session=True)
        os.close(number_write)
        number_write = None
        ready = select.select([number_read], [], [], START_TIMEOUT)[0]
        number = os.read(number_read, 32).strip() if ready else b''
        if not number.isdigit():
            return None
        found = dict(display=':' + number.decode('ascii'), proc=proc, life=life_write, owner=os.getpid())
        proc = life_write = None
        return found
    except OSError:
        return None
    finally:
        for fd in (number_read, number_write, life_read, life_write):       # closing life_write stops a failed server
            if fd is not None:
                os.close(fd)
        if proc is not None:
            _wait(proc)


def _wait(proc):
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def display():
    """``:N`` of this process's private display (started on first use, again when it died), or None when none can be
    started."""
    with _lock:
        if _server and _server['proc'].poll() is None:
            return _server['display']
        _stop_locked()
        found = _start()
        if not found:
            return None
        _server.update(found)
        return found['display']


def _stop_locked():
    if _server and _server['owner'] == os.getpid():
        os.close(_server['life'])
        _wait(_server['proc'])
    _server.clear()


def stop():
    """Stop the private display now (else at the end of the process)."""
    with _lock:
        _stop_locked()


def environment(env=None):
    """A copy of ``env`` (default ``os.environ``) for a ``virtuoso -nograph`` / OCEAN child, see the module text."""
    out = dict(os.environ if env is None else env)
    if out.get(ENV) or out.get(OPT_OUT) == 'shared':
        return out
    found = display()
    if found:
        out[ENV] = found
    return out


atexit.register(stop)
