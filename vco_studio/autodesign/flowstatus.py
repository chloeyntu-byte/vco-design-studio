"""status.json of a design-flow run (`launch run`, `launch step run`, `launch autosize`): tool contract v1.5, schema
``vco.tool.status.v1`` (vco_studio/kernel/toolstatus.py writes it: heartbeat, cancel file, final state).

``stages[]`` are the stages of the flow table (vco_studio/autodesign/flowtable.py) in the chain of the run; each stage lists its
steps with their state, verdict, the candidate and PVT round they last ran for, how often they ran and their solver
processes:

    {"id": "qualify", "label": "约束达标", "label_en": "Constraints", "kind": "sim", "state": "running",
     "steps": [{"id": "gain", "label": "起振增益", "state": "done", "verdict": "pass", "runs": 1, "n": 7,
                "candidate": "base", "round": 0, "next": "pvt", "solver_processes": 12}, ...]}

A stage is ``running`` while one of its steps runs, ``done`` once one of its steps ran (a loop can enter it again: the
``runs`` of its steps count), ``skipped`` when every step that reached it was skipped, ``failed`` when its last step
failed or is blocked. ``current`` names the running step; ``flow`` carries the chain, the next step, the skip list and
the strategy overrides. A cancel (``<run_dir>/control/cancel`` or SIGTERM to the process group) stops the solver
children, leaves the design state at the start of the interrupted step (`launch run` continues from it) and ends the
command with exit code 3.
"""
from __future__ import annotations

import json
from pathlib import Path

from . import flowtable as T

POLL_S = 5.0          # heartbeat and cancel-file poll period (toolstatus.HEARTBEAT_S)
STATE_OF = {'ok': 'done', 'skipped': 'skipped', 'failed': 'failed', 'blocked': 'failed', 'interrupted': 'cancelled'}


def _records(root):
    d = Path(root) / 'steps'
    out = []
    for p in sorted(d.glob('*/step.json')) if d.is_dir() else []:
        try:
            r = json.loads(p.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if not r.get('superseded'):
            out.append(r)
    return out


class Tracker:
    """``with Tracker(run_dir, 'run', flow) as tr: flow.tracker = tr`` — the flow calls :meth:`started` and
    :meth:`finished` around every step record."""

    def __init__(self, run_dir, command, flow, poll_s=None):
        from ..kernel.toolstatus import Run
        self.flow = flow
        chain = flow._chain_name()
        from .describe import version
        self.run = Run(run_dir, command, tool='autodesign', tool_version=version(), stages=[(s['id'], s['zh'], 'sim', s['role']) for s in T.stages(chain)],
                       poll_s=poll_s or POLL_S)
        self.cancel_path = self.run.cancel_path
        for row, s in zip(self.run.doc['stages'], T.stages(chain)):
            row.update(label_en=s['en'], steps=[{'id': n, 'label': T.row(n)['label']['zh'], 'label_en': T.row(n)['label']['en'],
                                                 'state': 'pending', 'runs': 0, 'skippable': T.skippable(n)}
                                                for n in s['steps']])
        self._steps = {x['id']: x for row in self.run.doc['stages'] for x in row['steps']}
        self._last = None                  # the last finished step id
        for r in _records(flow.root):      # a continued run: what the records on disk say
            self._apply(r)
        self._refresh(None)

    # ------------------------------------------------------------------ context manager (toolstatus.Run)
    def __enter__(self):
        self.run.__enter__()
        self._flow_fields()
        self.run.output(state=self.flow.root / 'state.json', steps=self.flow.root / 'steps')
        return self

    def __exit__(self, kind, exc, tb):
        if exc is None and self.run._final is None:
            st = self.flow.st
            self._flow_fields(write=False)
            if st.get('blocked'):
                self.run.finish('failed', error='blocked at %s: %s' % (st['blocked'].get('step'), st['blocked'].get('reason')),
                                message='Blocked at step %s' % st['blocked'].get('step'), exit_code=1)
            elif self._failed:
                self.run.finish('failed', error=self._failed, message='Step failed', exit_code=1)
            else:
                msg = ('Flow finished (%s)' % st.get('status')) if st.get('done') else 'Stopped before step %s' % st.get('next')
                self.run.finish('done', message=msg)
        if exc is not None:
            from ..kernel.toolstatus import cancelled
            with self.run._lock:
                for s in self._steps.values():
                    if s['state'] == 'running':
                        s['state'] = 'cancelled' if cancelled(exc) else 'failed'
        ret = self.run.__exit__(kind, exc, tb)
        if not self.flow.st.get('done'):
            self._refresh(None)            # a run that stopped before the end of the flow: the progress of the flow
        return ret

    _failed = None

    def fail(self, error, code=1):
        """The command will end failed with this exit code although no step failed (autosize: a cell that does not
        pass)."""
        self.run.finish('failed', error=error, message=error, exit_code=code)

    # ------------------------------------------------------------------ step events
    def started(self, rec):
        name = rec.get('step')
        s = self._steps.get(name)
        ctx = rec.get('context') or {}
        cur = (self.flow.st.get('cur') or {}) if ctx.get('stage') == 'candidate' else {}
        with self.run._lock:
            if s is not None:
                s.update(state='running', n=rec.get('n'), candidate=ctx.get('tag'), round=cur.get('pvt_round'))
                s.pop('verdict', None)
            where = ', candidate %s' % ctx['tag'] if ctx.get('tag') else ''
            if cur.get('pvt_round'):
                where += ' round %s' % cur['pvt_round']
            self.run.doc['message'] = 'Stage %s: step %s (%d)%s' % (T.ROWS[name]['stage'] if name in T.ROWS else '-', name,
                                                                   rec.get('n') or 0, where)
            self.run.doc['current'] = {'stage': T.ROWS[name]['stage'] if name in T.ROWS else None, 'step': name,
                                       'n': rec.get('n'), 'candidate': ctx.get('tag'), 'round': cur.get('pvt_round'),
                                       'executor': rec.get('executor')}
        self._refresh(name)

    def finished(self, rec):
        self._apply(rec)
        if rec.get('status') in ('failed', 'blocked'):
            error = rec.get('error') or {}
            self._failed = '%s %s: %s' % (rec.get('step'), rec.get('status'), (error.get('message') or '')[:300])
            # kind retryable: the same command continues at this step (a scheduler may run it once more)
            with self.run._lock:
                self.run.doc['last_failure'] = {'kind': error.get('kind') or rec['status'], 'step': rec.get('step'), 'error': self._failed}
        else:
            self._failed = None
        with self.run._lock:
            if not self._failed:
                self.run.doc.pop('last_failure', None)
            self.run.doc['current'] = None
        self._flow_fields(write=False)
        self._refresh(None)

    def _apply(self, rec):
        s = self._steps.get(rec.get('step'))
        if s is None:
            return
        ctx = rec.get('context') or {}
        with self.run._lock:
            s.update(state=STATE_OF.get(rec.get('status'), 'done'), verdict=rec.get('verdict'), n=rec.get('n'),
                     runs=int(s.get('runs') or 0) + 1, candidate=ctx.get('tag'), next=rec.get('next'))
            if rec.get('solver_processes') is not None:
                s['solver_processes'] = int(s.get('solver_processes') or 0) + int(rec['solver_processes'])
            if rec.get('skipped'):
                s['skipped'] = rec['skipped']
            else:
                s.pop('skipped', None)
        self._last = rec.get('step')

    # ------------------------------------------------------------------ document
    def _flow_fields(self, write=True):
        st = self.flow.st
        cell = st.get('cell') or {}
        with self.run._lock:
            self.run.doc['flow'] = {'chain': self.flow._chain_name(), 'mode': st.get('mode', 'unmanaged'), 'next': st.get('next'),
                                    'done': bool(st.get('done')), 'status': st.get('status'), 'steps_run': st.get('n', 0),
                                    'skip': sorted(st.get('skip') or {}), 'use': {k: v.get('name') for k, v in (st.get('use') or {}).items()},
                                    'structure': ('%s/%s' % (cell.get('family'), cell.get('variant'))) if cell else None}
            outputs = self.run.doc['outputs']
            for key, p in (('autosize', self.flow.workdir / 'autosize.json'), ('diagnosis', self.flow.workdir / 'diagnosis.json')):
                if p.is_file():
                    outputs[key] = str(p.resolve())
        if write:
            self.run.write()

    def _refresh(self, running):
        """Stage states and the progress from the step states."""
        with self.run._lock:
            total = done = 0
            for row in self.run.doc['stages']:
                states = [x['state'] for x in row['steps']]
                ran = [x for x in row['steps'] if x['state'] != 'pending']
                total += len(states)
                done += sum(x in ('done', 'skipped') for x in states)
                if any(x == 'running' for x in states):
                    state = 'running'
                elif not ran:
                    state = 'pending'
                else:
                    last = max(ran, key=lambda x: x.get('n') or 0)
                    state = ('failed' if last['state'] in ('failed', 'cancelled') else
                             'skipped' if all(x['state'] == 'skipped' for x in ran) else 'done')
                if state != row.get('state'):
                    from ..kernel.toolstatus import _now
                    if state == 'running':
                        row.setdefault('started', _now())
                    elif state in ('done', 'failed', 'skipped'):
                        row['ended'] = _now()
                row['state'] = state
                row['progress'] = round(sum(x in ('done', 'skipped') for x in states) / max(1, len(states)), 3)
            self.run.doc['progress'] = round(done / max(1, total), 3)
        self.run.write()
