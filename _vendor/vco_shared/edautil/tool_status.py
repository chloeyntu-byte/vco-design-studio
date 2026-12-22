"""Writer of ``<run_dir>/status.json`` (schema vco.tool.status.v1, tool contract section 2 and revisions v1.1 / v1.3).

Atomic writes; ``heartbeat`` refreshed at least every ``interval`` seconds while a run is active (a reader treats a
heartbeat older than 30 s as lost); cancellation by a ``<run_dir>/control/cancel`` file (polled with
:meth:`StatusWriter.cancel_requested`) or SIGTERM to the process group (the tool's own signal handler).

    st = StatusWriter(run_dir, tool='layout-gen', tool_version='1.0.0', stages=[('plan', 'Plan')])
    st.start()                      # state running, heartbeat thread on
    st.stage('plan', 'running')
    if st.cancel_requested(): st.finish('cancelled'); ...
    st.stage('plan', 'done', receipt='plan/receipt.json')
    st.finish('done')
"""
import datetime
import os
import threading

from .fileio import atomic_write_json

SCHEMA = 'vco.tool.status.v1'
STATES = ('idle', 'queued', 'running', 'waiting_lock', 'paused', 'done', 'failed', 'cancelled')
STAGE_STATES = ('pending', 'running', 'done', 'skipped', 'failed', 'cached', 'cancelled')
FINAL = ('done', 'failed', 'cancelled')
STALE_AFTER_S = 30
EXIT_CODES = {'done': 0, 'failed': 1, 'input': 2, 'cancelled': 3}


def now():
    return datetime.datetime.now(datetime.timezone.utc).astimezone().isoformat(timespec='seconds')


class StatusWriter:
    def __init__(self, run_dir, tool, tool_version=None, run_id=None, profile=None, stages=(), interval=10.0,
                 extra=None):
        self.run_dir = os.path.abspath(str(run_dir))
        self.path = os.path.join(self.run_dir, 'status.json')
        self.cancel_file = os.path.join(self.run_dir, 'control', 'cancel')
        self.interval = interval
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        t = now()
        self.doc = {'schema': SCHEMA, 'tool': tool, 'tool_version': tool_version,
                    'run_id': run_id or os.path.basename(self.run_dir), 'run_dir': self.run_dir,
                    'profile': os.path.abspath(str(profile)) if profile else None, 'state': 'idle',
                    'pid': os.getpid(), 'pgid': os.getpgid(0), 'started': t, 'updated': t, 'heartbeat': t,
                    'progress': 0.0, 'message': '', 'stages': [], 'outputs': {}, 'error': None}
        for item in stages:
            sid, label = (item, item) if isinstance(item, str) else (item[0], item[1])
            self.doc['stages'].append({'id': sid, 'label': label, 'state': 'pending', 'progress': 0.0})
        self.doc.update(extra or {})

    # -------------------------------------------------------------------------------------------- writing
    def write(self):
        with self._lock:
            os.makedirs(self.run_dir, exist_ok=True)
            t = now()
            self.doc['updated'] = self.doc['heartbeat'] = t
            public = dict(self.doc, stages=[{k: v for k, v in row.items() if not k.startswith('_')}
                                            for row in self.doc['stages']])
            atomic_write_json(self.path, public, indent=1)
        return self.path

    def update(self, **fields):
        """Set top-level fields (state, progress, message, error, outputs ...) and write."""
        with self._lock:
            if 'state' in fields and fields['state'] not in STATES:
                raise ValueError('state must be one of %s' % ', '.join(STATES))
            if 'outputs' in fields:
                self.doc['outputs'].update(fields.pop('outputs') or {})
            self.doc.update(fields)
            return self.write()

    def stage(self, sid, state=None, **fields):
        """Update (or append) stage ``sid``; 'running' stamps ``started``, a final state ``ended`` and ``seconds``."""
        with self._lock:
            row = next((s for s in self.doc['stages'] if s['id'] == sid), None)
            if row is None:
                row = {'id': sid, 'label': fields.pop('label', sid), 'state': 'pending', 'progress': 0.0}
                self.doc['stages'].append(row)
            if state is not None:
                if state not in STAGE_STATES:
                    raise ValueError('stage state must be one of %s' % ', '.join(STAGE_STATES))
                row['state'] = state
                if state == 'running' and 'started' not in row:
                    row['started'] = now()
                    row['_t0'] = datetime.datetime.now().timestamp()
                if state in ('done', 'skipped', 'failed', 'cached', 'cancelled'):
                    row['ended'] = now()
                    if '_t0' in row:
                        row['seconds'] = round(datetime.datetime.now().timestamp() - row.pop('_t0'), 3)
                    if state in ('done', 'cached'):
                        row['progress'] = 1.0
            row.update(fields)
            done = sum(s.get('progress', 0.0) for s in self.doc['stages'])
            if self.doc['stages']:
                self.doc['progress'] = round(done / len(self.doc['stages']), 4)
            return self.write()

    # -------------------------------------------------------------------------------------------- lifecycle
    def start(self, message=''):
        self.update(state='running', message=message)
        if self.interval and self._thread is None:
            self._stop.clear()
            self._thread = threading.Thread(target=self._beat, name='status-heartbeat', daemon=True)
            self._thread.start()
        return self

    def _beat(self):
        while not self._stop.wait(self.interval):
            try:
                self.write()
            except OSError:
                pass

    def stop_heartbeat(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def finish(self, state='done', error=None, message=None):
        """Final state (done / failed / cancelled); stops the heartbeat. Returns the contract exit code."""
        if state not in FINAL:
            raise ValueError('final state must be one of %s' % ', '.join(FINAL))
        self.stop_heartbeat()
        fields = {'state': state, 'error': error}
        if message is not None:
            fields['message'] = message
        with self._lock:
            for row in self.doc['stages']:
                row.pop('_t0', None)
        self.update(**fields)
        return EXIT_CODES[state]

    def cancel_requested(self):
        return os.path.exists(self.cancel_file)

    def __enter__(self):
        return self.start()

    def __exit__(self, kind, value, tb):
        if self.doc['state'] in FINAL:
            self.stop_heartbeat()
            return False
        if kind is None:
            self.finish('done')
        elif issubclass(kind, KeyboardInterrupt):
            self.finish('cancelled', error='interrupted')
        else:
            self.finish('failed', error='%s: %s' % (kind.__name__, value))
        return False


def request_cancel(run_dir):
    """Create ``<run_dir>/control/cancel`` (what ``<tool> cancel RUN_DIR`` does besides signalling)."""
    path = os.path.join(str(run_dir), 'control', 'cancel')
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'a'):
        pass
    return path


def is_stale(doc, now_ts=None, after=STALE_AFTER_S):
    """Reader side: an active status whose heartbeat is older than ``after`` seconds."""
    if doc.get('state') in FINAL or doc.get('state') == 'idle':
        return False
    try:
        beat = datetime.datetime.strptime(doc['heartbeat'][:19], '%Y-%m-%dT%H:%M:%S')
        offset = doc['heartbeat'][19:]
        if offset:
            sign = 1 if offset[0] == '+' else -1
            hh, mm = offset[1:].split(':')
            beat = beat.replace(tzinfo=datetime.timezone(sign * datetime.timedelta(hours=int(hh), minutes=int(mm))))
        else:
            beat = beat.replace(tzinfo=datetime.timezone.utc)
    except (KeyError, ValueError, TypeError):
        return True
    ref = now_ts if now_ts is not None else datetime.datetime.now(datetime.timezone.utc).timestamp()
    return ref - beat.timestamp() > after
