"""Run status of a long Studio command (tool contract v1.7, schema ``vco.tool.status.v1``).

``native export`` and ``postcal`` keep ``<output>/status.json`` while they run: the state, a heartbeat refreshed every
few seconds, the stages and the outputs. A caller cancels the run by sending SIGTERM to the process group (``pgid``)
or by creating ``<output>/control/cancel``; the command stops its solver and Virtuoso children, writes the state
``cancelled`` and exits with code 3. A cancel file older than the process belongs to an earlier run in the directory and
is removed at the start. The status file is written atomically (temporary file, then rename).
"""
from __future__ import annotations

import datetime as dt
import os
import signal
import threading
import time
import uuid
from pathlib import Path

SCHEMA = 'vco.tool.status.v1'
HEARTBEAT_S = 5.0
CANCEL_FILE = ('control', 'cancel')


def _now():
    return dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec='seconds')


def _process_start():
    """When this process was started (epoch seconds), not when this module was imported: a caller may ask for the cancel
    while the command is still loading."""
    try:
        ticks = int(Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[19])
        up = float(Path('/proc/uptime').read_text().split()[0])
        return time.time() - (up - ticks / os.sysconf('SC_CLK_TCK'))
    except (OSError, ValueError, IndexError):
        return _LOADED


_LOADED = time.time()


def cancelled(exc):
    """Is ``exc`` a cancellation (SIGTERM turned into KeyboardInterrupt, a cancel file, or a solver interruption)?"""
    from .runner import SolverInterrupted
    return isinstance(exc, (KeyboardInterrupt, SolverInterrupted))


def _stage(sid, label, kind, role):
    from .vendored import workflow
    if role not in workflow.STAGE_ROLES:
        raise ValueError('stage %s: role %r is not one of %s' % (sid, role, ', '.join(workflow.STAGE_ROLES)))
    return {'id': sid, 'label': label, 'kind': kind, 'role': role, 'state': 'pending'}


class Run:
    """``with Run(run_dir, 'postcal', stages=[...]) as run:`` writes status.json, keeps its heartbeat and watches the
    cancel file. Leaving the block normally marks the run done (or the state set by :meth:`finish`); a cancellation
    marks it cancelled and any other exception failed. Exceptions are never swallowed.
    ``stages``: rows (id, label, kind, role), the role a word of ``workflow.STAGE_ROLES``."""

    def __init__(self, run_dir, command, stages=(), message='', poll_s=HEARTBEAT_S, tool='ds', tool_version=None):
        from .site import version
        self.dir = Path(run_dir).resolve()
        self.path = self.dir / 'status.json'
        self.cancel_path = self.dir.joinpath(*CANCEL_FILE)
        self.poll_s = poll_s
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._final = None
        self.cancel_requested = False
        try:
            pgid = os.getpgid(0)
        except OSError:
            pgid = None
        now = _now()
        self.doc = {'schema': SCHEMA, 'tool': tool, 'tool_version': tool_version or version(), 'command': command,
                    'run_id': uuid.uuid4().hex[:12], 'run_dir': str(self.dir), 'profile': None,
                    'state': 'running', 'pid': os.getpid(), 'pgid': pgid, 'started': now, 'updated': now,
                    'heartbeat': now, 'progress': 0.0, 'message': message,
                    'stages': [_stage(*row) for row in stages],
                    'outputs': {}, 'error': None, 'exit_code': None,
                    'cancel': {'signal': 'SIGTERM', 'file': str(self.cancel_path)}}

    # ------------------------------------------------------------------ writing
    def write(self):
        with self._lock:
            self.doc['updated'] = _now()
            self.dir.mkdir(parents=True, exist_ok=True)
            from .common import write_json
            write_json(self.path, self.doc)

    def plan(self, stages):
        """Set the stages of a run that learns them only after it started (rows as for the constructor)."""
        self.update(stages=[_stage(*row) for row in stages])

    def update(self, **fields):
        with self._lock:
            self.doc.update(fields)
        self.write()

    def stage(self, sid, state, **fields):
        with self._lock:
            for row in self.doc['stages']:
                if row['id'] == sid:
                    row.update(fields, state=state)
                    if state == 'running':
                        row.setdefault('started', _now())
                    elif state in ('done', 'failed', 'skipped'):
                        row['ended'] = _now()
                    break
            done = sum(r['state'] in ('done', 'skipped') for r in self.doc['stages'])
            if self.doc['stages']:
                self.doc['progress'] = round(done / len(self.doc['stages']), 3)
        self.write()

    def output(self, **paths):
        with self._lock:
            # absolute paths: a caller in another directory reads them as written
            self.doc['outputs'].update({k: str(Path(v).resolve()) for k, v in paths.items() if v is not None})
        self.write()

    def finish(self, state, error=None, message=None, exit_code=None):
        """Set the final state (done, failed, cancelled) the block ends with (``exit_code``: the process exit code,
        default 0 / 1 / 3 by state)."""
        self._final = (state, error, message)
        self._final_code = exit_code

    # ------------------------------------------------------------------ heartbeat / cancel
    def _drop_old_cancel(self):
        """Remove the cancel request of an earlier run in this directory; one made since this process started counts."""
        try:
            if self.cancel_path.stat().st_mtime < _process_start():
                self.cancel_path.unlink()
        except OSError:
            pass

    def _beat(self):
        while not self._stop.wait(self.poll_s):
            if not self.cancel_requested and self.cancel_path.exists():
                self.cancel_requested = True
                self.update(message='Cancel requested (%s)' % self.cancel_path)
                # the same path as a SIGTERM to the process group: the main thread stops its children and unwinds
                os.kill(os.getpid(), signal.SIGTERM)
                continue
            with self._lock:
                self.doc['heartbeat'] = _now()
            self.write()

    def __enter__(self):
        self._handler = None
        if (threading.current_thread() is threading.main_thread()
                and signal.getsignal(signal.SIGTERM) in (signal.SIG_DFL, None)):
            # a direct module entry (python -m ...) has no CLI handler: SIGTERM must unwind, not kill
            def _term(signum, frame):
                raise KeyboardInterrupt('SIGTERM')
            self._handler = signal.signal(signal.SIGTERM, _term)
        self._drop_old_cancel()
        self.write()
        self._thread = threading.Thread(target=self._beat, name='vco-status', daemon=True)
        self._thread.start()
        return self

    def __exit__(self, kind, exc, tb):
        self._stop.set()
        if self._handler is not None:
            signal.signal(signal.SIGTERM, self._handler)
        if self._thread is not None:
            self._thread.join(timeout=2 * self.poll_s)
        code = None
        if exc is not None:
            state = 'cancelled' if cancelled(exc) else 'failed'
            error = None if state == 'cancelled' else ('%s: %s' % (type(exc).__name__, exc))
            message = 'Cancelled' if state == 'cancelled' else self.doc.get('message')
            # the exit code the CLI returns for it (contract v1.5): invalid input 2, other failures 1, cancelled 3
            code = 3 if state == 'cancelled' else (
                2 if isinstance(exc, (ValueError, FileExistsError, FileNotFoundError, KeyError)) else 1)
        elif self._final:
            state, error, message = self._final
            code = getattr(self, '_final_code', None)
        else:
            state, error, message = 'done', None, None
        if code is None:
            code = {'done': 0, 'cancelled': 3}.get(state, 1)
        with self._lock:
            self.doc.update(state=state, error=error, heartbeat=_now(), exit_code=code)
            if message is not None:
                self.doc['message'] = message
            for row in self.doc['stages']:
                if row['state'] == 'running':
                    row.update(state='failed', ended=_now(), note='cancelled' if state == 'cancelled' else 'failed')
            if state == 'done':
                self.doc['progress'] = 1.0
        self.write()
        return False
