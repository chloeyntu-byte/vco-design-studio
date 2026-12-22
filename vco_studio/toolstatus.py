"""Run status of a long Studio command (tool contract v1.5, schema ``vco.tool.status.v1``).

``native export`` and ``postcal`` keep ``<output>/status.json`` while they run: the state, a heartbeat refreshed every
few seconds, the stages and the outputs. A caller cancels the run by sending SIGTERM to the process group (``pgid``)
or by creating ``<output>/control/cancel``; the command stops its solver and Virtuoso children, writes the state
``cancelled`` and exits with code 3. The file is written atomically (temporary file, then rename).
"""
from __future__ import annotations

import datetime as dt
import os
import signal
import threading
import uuid
from pathlib import Path

SCHEMA = 'vco.tool.status.v1'
HEARTBEAT_S = 5.0
CANCEL_FILE = ('control', 'cancel')


def _now():
    return dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec='seconds')


def cancelled(exc):
    """Is ``exc`` a cancellation (SIGTERM turned into KeyboardInterrupt, a cancel file, or a solver interruption)?"""
    from .runner import SolverInterrupted
    return isinstance(exc, (KeyboardInterrupt, SolverInterrupted))


class Run:
    """``with Run(run_dir, 'postcal', stages=[...]) as run:`` writes status.json, keeps its heartbeat and watches the
    cancel file. Leaving the block normally marks the run done (or the state set by :meth:`finish`); a cancellation
    marks it cancelled and any other exception failed. Exceptions are never swallowed."""

    def __init__(self, run_dir, command, stages=(), message='', poll_s=HEARTBEAT_S):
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
        self.doc = {'schema': SCHEMA, 'tool': 'ds', 'tool_version': version(), 'command': command,
                    'run_id': uuid.uuid4().hex[:12], 'run_dir': str(self.dir), 'profile': None,
                    'state': 'running', 'pid': os.getpid(), 'pgid': pgid, 'started': now, 'updated': now,
                    'heartbeat': now, 'progress': 0.0, 'message': message,
                    'stages': [{'id': sid, 'label': label, 'kind': kind, 'state': 'pending'}
                               for sid, label, kind in stages],
                    'outputs': {}, 'error': None,
                    'cancel': {'signal': 'SIGTERM', 'file': str(self.cancel_path)}}

    # ------------------------------------------------------------------ writing
    def write(self):
        with self._lock:
            self.doc['updated'] = _now()
            self.dir.mkdir(parents=True, exist_ok=True)
            from .common import write_json
            write_json(self.path, self.doc)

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
            self.doc['outputs'].update({k: str(v) for k, v in paths.items() if v is not None})
        self.write()

    def finish(self, state, error=None, message=None):
        """Set the final state (done, failed, cancelled) the block ends with."""
        self._final = (state, error, message)

    # ------------------------------------------------------------------ heartbeat / cancel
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
        if exc is not None:
            state = 'cancelled' if cancelled(exc) else 'failed'
            error = None if state == 'cancelled' else ('%s: %s' % (type(exc).__name__, exc))
            message = 'Cancelled' if state == 'cancelled' else self.doc.get('message')
        elif self._final:
            state, error, message = self._final
        else:
            state, error, message = 'done', None, None
        with self._lock:
            self.doc.update(state=state, error=error, heartbeat=_now())
            if message is not None:
                self.doc['message'] = message
            for row in self.doc['stages']:
                if row['state'] == 'running':
                    row.update(state='failed', ended=_now(), note='cancelled' if state == 'cancelled' else 'failed')
            if state == 'done':
                self.doc['progress'] = 1.0
        self.write()
        return False
