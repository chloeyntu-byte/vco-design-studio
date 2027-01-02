"""Run one external EDA command behind the caller's command wrapper (:mod:`command_wrapper`).

The wrapper is the caller's program (a lock client, a queue submit), so

* it runs in the **caller's environment** (``os.environ``); the environment of the command itself (``env``: Cadence
  libraries in LD_LIBRARY_PATH, HOME, TMPDIR, license ...) reaches only the command;
* the time it holds the command back is **not execution time**: ``timeout`` counts from the moment the command starts,
  ``queue_timeout`` limits the wait before that.

:func:`run` starts ``<wrapper> <python> <this file> <marker> -- <command>``: this file, run as a script behind the wrapper,
marks the start, puts the command's environment in place and becomes the command (exec). Without a wrapper the command is
started directly. The values of ``env`` travel in ``VCO_CHILD_ENV`` (environment, not the command line). The start is seen
through a file in the temporary directory: the wrapper must run the command on this host.
"""
import json
import os
import signal
import subprocess
import sys
import tempfile
import time

CARRY = 'VCO_CHILD_ENV'                 # {key: value, or null for unset}: how the command's environment differs
QUEUE_TIMEOUT = 24 * 3600.0
_POLL = 0.1
SHARED = ('cdsXvnc', 'cdsNameServer')   # one per account, used by every Cadence tool of it: never stopped with one command


class QueueTimeout(RuntimeError):
    """The wrapper did not start the command within ``queue_timeout``."""


class NotStarted(RuntimeError):
    """The wrapper ended without starting the command; ``returncode`` is the wrapper's."""

    def __init__(self, message, returncode):
        RuntimeError.__init__(self, message)
        self.returncode = returncode


def _processes():
    """{pid: (ppid, start time, name)} of the live processes (/proc)."""
    table = {}
    for name in os.listdir('/proc'):
        if name.isdigit():
            try:
                with open('/proc/%s/stat' % name) as fh:
                    text = fh.read()
            except (OSError, UnicodeDecodeError):
                continue
            end = text.rindex(')')
            fields = text[end + 2:].split()
            if fields[0] != 'Z':
                table[int(name)] = (int(fields[1]), fields[19], text[text.index('(') + 1:end])
    return table


def _tree(root, known):
    """``known`` {pid: start time} plus every live process below ``root`` or below one of them, without the display
    servers in :data:`SHARED`."""
    table = _processes()
    found = {pid: start for pid, start in known.items() if pid in table and table[pid][1] == start}
    frontier = [root] + list(found)
    while frontier:
        parent = frontier.pop()
        if parent in table and table[parent][2] not in SHARED:
            found.setdefault(parent, table[parent][1])
            frontier += [pid for pid, row in table.items() if row[0] == parent and pid not in found]
    return found


def stop(proc, grace=5.0):
    """End ``proc`` and everything it started: SIGTERM, then SIGKILL for what is left after ``grace`` seconds. The rest of
    the caller's process group is not touched."""
    tree = _tree(proc.pid, {})
    for number, seconds in ((signal.SIGTERM, grace), (signal.SIGKILL, 2.0)):
        for pid in tree:
            try:
                os.kill(pid, number)
            except (ProcessLookupError, PermissionError):
                pass
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            proc.poll()
            tree = _tree(proc.pid, tree)
            if not tree:
                break
            time.sleep(0.05)
        if not tree:
            break
    proc.wait()


def run(argv, resource, library=None, env=None, timeout=None, queue_timeout=QUEUE_TIMEOUT, spec=None, cancelled=None,
        on_start=None, **popen):
    """Exit code of ``argv`` run behind the wrapper for ``resource`` (``spec``: this wrapper instead of the configured
    one). ``env``: the command's environment (default the caller's). ``timeout``: seconds of execution, then
    subprocess.TimeoutExpired; ``queue_timeout``: seconds the wrapper may hold it back, then :class:`QueueTimeout`; a
    wrapper that ends before the command started, whatever its exit code: :class:`NotStarted`. ``cancelled``: called while waiting, a
    true value stops the command (KeyboardInterrupt); ``on_start(waited_s)``: called once when it starts. ``popen``: cwd,
    stdin, stdout, stderr ... of subprocess.Popen. The command stays in the caller's process group, so a signal to that
    group reaches it; on every exception it is stopped with all it started (:func:`stop`)."""
    from . import command_wrapper
    argv = [str(a) for a in argv]
    env = dict(os.environ if env is None else env)
    words = command_wrapper.prefix(resource, library, spec=spec)
    marker = None
    if words:
        caller = dict(os.environ)
        carry = {k: env.get(k) for k in set(caller) | set(env) if caller.get(k) != env.get(k)}
        fd, marker = tempfile.mkstemp(prefix='.vco-start-')
        os.close(fd)
        os.unlink(marker)                                   # the command's side creates it
        argv = words + [sys.executable, '-I', os.path.abspath(__file__), marker, '--'] + argv
        env = dict(caller, **{CARRY: json.dumps(carry)})
    launched = time.monotonic()
    proc = subprocess.Popen(argv, env=env, **popen)
    started = None if words else launched
    if started is not None and on_start:
        on_start(0.0)
    try:
        while True:
            code = proc.poll()
            now = time.monotonic()
            if started is None and os.path.exists(marker):
                started = now
                if on_start:
                    on_start(now - launched)
            if code is not None:
                if started is None:
                    raise NotStarted('the command wrapper ended (exit %d) without starting the command: %s' % (
                        code, ' '.join(words)), code)
                return code
            if cancelled is not None and cancelled():
                raise KeyboardInterrupt('cancelled')
            if started is None:
                if queue_timeout is not None and now - launched >= queue_timeout:
                    raise QueueTimeout('the command wrapper did not start the command within %g s: %s' % (
                        queue_timeout, ' '.join(words)))
            elif timeout is not None and now - started >= timeout:
                raise subprocess.TimeoutExpired(argv, timeout)
            try:
                proc.wait(timeout=_POLL)
            except subprocess.TimeoutExpired:
                pass
    except BaseException:
        stop(proc)
        raise
    finally:
        if marker and os.path.exists(marker):
            os.unlink(marker)


def _become(argv):
    marker, command = argv[0], argv[2:]
    env = dict(os.environ)
    for key, value in json.loads(env.pop(CARRY, '{}')).items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    with open(marker, 'w'):
        pass
    try:
        os.execvpe(command[0], command, env)
    except OSError as exc:
        sys.stderr.write('%s: %s\n' % (command[0], exc.strerror))
        sys.exit(127)


if __name__ == '__main__':
    _become(sys.argv[1:])
