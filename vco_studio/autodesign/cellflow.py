"""Design steps of one cell: the autosize flow as resumable steps on a state on disk.

The flow of `launch autosize` (vco_studio/autodesign/autosize.py, `launch recipe`) is cut into the steps

    seed -> bank -> presize -> realize -> equalize -> codes -> gain -> pvt -> [multistart] -> twof -> [recover]
         -> alternatives -> (bank ... alternatives for the next base candidate)* -> [recover] -> explore

(flow option checks_first, vco_studio/autodesign/flowopts.py: gain and pvt before multistart and twof, which only a candidate that
passes gets; off: codes -> [multistart] -> twof -> gain -> pvt, the order before R1 2026-12-22.)

Each step reads the cell state, runs the same algorithm functions as before (the bank's strategy, autosize._presize, the
_shape phases, _design_2f, _gain_min/_gain_check, _gain_recover, the candidate loop, _gain_variants) and returns a
decision; the next step of the default policy is looked up in the flow table (vco_studio/autodesign/flowtable.py: step -> decision
-> next step, with an explicit return stack for a step that is called from several places, e.g. pvt). Skipping a step
is a request to the engine (`launch run --skip`, `launch step run <step> --skip`, a task setting): the step is recorded
as skipped and the flow continues as if it had produced nothing. The whole state (project, per-code results, evaluations, candidate table,
keep/checkpoint, bias table, knob points, executor counters and caches) is serialized with object identity preserved
(_encode/_decode), so a step can run in another process: `launch run` / `launch step run` reload it from
<design>/state.json. Every step invocation writes <design>/steps/NNN-<step>/step.json (+ the state it started from,
state_in.json.gz, for `run --from` and reruns).

autosize() runs this conductor in one process with the default policy (executor 'program'); the step boundaries do
not change any decision (the equivalence is checked by tests/test_steps.py against a mock executor).
"""
from __future__ import annotations

import copy
import gzip
import json
import math
import shutil
import time
import traceback
from pathlib import Path

from . import autosize as A
from . import components as C
from . import flowtable as T
from . import layout_estimate
from . import strategies as X
from ..kernel.common import optional, read_json, write_json
from ..kernel.runner import SolverInterrupted
from ..kernel.solver_budget import BudgetExhausted, DEFAULT_TOTAL

# The steps, their order and their transitions are the flow table's (vco_studio/autodesign/flowtable.py); the names below are views
# of it kept for the callers of this module.
CELL_STEPS = T.CELL
# the delivery chain G after the cell design
DELIVERY_STEPS = T.DELIVERY
# the default policy order over A-G: spec -> select -> pdk -> seed ... explore -> regress ... deliver -> learn
ALL_STEPS = T.ORDER
# steps outside the policy order: tool (managed: a local script between steps); verify (the full PVT grid) is a delivery
# step
EXTRA_STEPS = T.SIDE_STEPS
TASK_STEPS = tuple(n for n in ALL_STEPS if n not in CELL_STEPS) + EXTRA_STEPS
# chains of a task: 'full' (A-G, the default of a new task) and 'design' (spec -> select -> seed ... explore -> learn,
# the policy before the delivery chain; states written before it carry no chain and continue as 'design')
CHAINS = ('full', 'design')
EXECUTORS = ('program', 'agent-operator', 'agent-managed')
END = T.END                           # a cell step that ends the cell design early (presize: infeasible, early stop)
# loop guard (docs/RULES.md Stopping rule): a step transition A -> B repeated from an unchanged state
# (design hash, candidate, rounds, targets, chain verdicts) is a loop without progress; the flow leaves it
LOOP_REPEATS = 1                      # earlier occurrences of the same transition from the same state before the guard acts
LOOP_TRAIL = 64                       # transitions remembered in the state
STATE_SCHEMA = 'vco.design.state.v1'
STEP_SCHEMA = 'vco.design.step.v1'


class StepRefused(ValueError):
    """The request does not fit the state or the mode (exit code 2 at the CLI)."""


class StepBlocked(RuntimeError):
    """A step needs a condition outside the program (a missing PDK file, no native Virtuoso, a frozen task to resume,
    ...): the step record gets status 'blocked' with the reason, the state stays at the start of the step and `launch
    run` stops there; the operator fixes the condition (or a managed agent decides) and runs again."""

    def __init__(self, reason, verdict='blocked', output=None, diagnosis=None):
        super().__init__(reason)
        self.reason = reason
        self.verdict = verdict
        self.output = output or {}
        self.diagnosis = list(diagnosis or [])


# ------------------------------------------------------------------------------------------ state codec
def _encode(root):
    """JSON form of the state graph: shared containers keep their identity (__oid__/__ref__), tuples, int-keyed dicts,
    sets and PowerKnob objects round-trip exactly; NaN/inf are written as JSON NaN/Infinity."""
    counts = {}
    stack = set()

    def scan(x):
        if isinstance(x, (dict, list, set, A.PowerKnob)):
            i = id(x)
            counts[i] = counts.get(i, 0) + 1
            if counts[i] > 1:
                if i in stack:
                    raise ValueError('state contains a reference cycle')
                return
            stack.add(i)
            items = x.__dict__.values() if isinstance(x, A.PowerKnob) else (x.values() if isinstance(x, dict) else x)
            for y in (list(x.keys()) + list(x.values()) if isinstance(x, dict) else items):
                scan(y)
            stack.discard(i)
        elif isinstance(x, tuple):
            for y in x:
                scan(y)
    scan(root)
    oids = {}

    def enc(x):
        if x is None or isinstance(x, (bool, int, float, str)):
            return x
        if isinstance(x, Path):
            return {'__path__': str(x)}
        if isinstance(x, tuple):
            return {'__tuple__': [enc(y) for y in x]}
        i = id(x)
        if i in oids:
            return {'__ref__': oids[i]}
        shared = counts.get(i, 0) > 1
        if shared:
            oids[i] = len(oids) + 1
        tag = {'__oid__': oids[i]} if shared else {}
        if isinstance(x, A.PowerKnob):
            return dict(tag, __knob__={k: enc(v) for k, v in x.__dict__.items()})
        if isinstance(x, set):
            return dict(tag, __set__=[enc(y) for y in sorted(x, key=repr)])
        if isinstance(x, list):
            out = [enc(y) for y in x]
            return dict(tag, __list__=out) if shared else out
        if isinstance(x, dict):
            if all(isinstance(k, str) and not k.startswith('__') for k in x):
                return dict(tag, **{k: enc(v) for k, v in x.items()})
            return dict(tag, __items__=[[enc(k), enc(v)] for k, v in x.items()])
        raise TypeError('state value of type %s is not serializable' % type(x).__name__)
    return enc(root)


def _decode(data):
    objs = {}

    def dec(x):
        if isinstance(x, list):
            return [dec(y) for y in x]
        if not isinstance(x, dict):
            return x
        if '__ref__' in x:
            return objs[x['__ref__']]
        if '__path__' in x:
            return Path(x['__path__'])
        if '__tuple__' in x:
            return tuple(dec(y) for y in x['__tuple__'])
        oid = x.get('__oid__')
        if '__knob__' in x:
            k = A.PowerKnob.__new__(A.PowerKnob)
            if oid:
                objs[oid] = k
            k.__dict__.update({a: dec(v) for a, v in x['__knob__'].items()})
            return k
        if '__list__' in x:
            out = []
            if oid:
                objs[oid] = out
            out.extend(dec(y) for y in x['__list__'])
            return out
        if '__set__' in x:
            out = set(dec(y) for y in x['__set__'])
            if oid:
                objs[oid] = out
            return out
        out = {}
        if oid:
            objs[oid] = out
        if '__items__' in x:
            for k, v in x['__items__']:
                out[dec(k)] = dec(v)
        else:
            for k, v in x.items():
                if k != '__oid__':
                    out[k] = dec(v)
        return out
    return dec(data)


def _dumps(obj):
    return json.dumps(obj, ensure_ascii=False, allow_nan=True)


# ------------------------------------------------------------------------------------------ the cell flow
NO_CHAIN = 'the delivery chain (vco_studio/delivery/chain.py) is not installed'


def _delivery_chain():
    """The chain module of the delivery steps; without it they block (a task with chain=design has none of them)."""
    chain = optional('delivery.chain')
    if chain is None:
        raise StepBlocked('%s: this step needs it (chain=design ends with the cell design)' % NO_CHAIN, verdict='blocked',
                          diagnosis=['NO_DELIVERY_CHAIN'])
    return chain


class CellFlow:
    """The cell design flow on a state graph `st` (a dict of plain data) and an Executor rebuilt from it."""

    def __init__(self, root, workdir, st, ex, log):
        self.root = Path(root)               # <design>: state.json, steps/
        self.workdir = Path(workdir)         # executor workdir (runs d###/s###/b###, evidence/, checkpoint.json)
        self.st = st
        self.ex = ex
        self.log = log
        self.composite = True                # realize runs the whole _shape (realize/equalize/codes) when the policy runs
        self._open = None
        self.result = None                   # the finalized autosize record once the flow ends
        self.tracker = None                  # status.json of the running command (vco_studio/autodesign/flowstatus.py), if any

    # ---------------------------------------------------------------- creation / persistence
    @classmethod
    def create(cls, cell, workdir, root=None, budget=64, seed=None, log=None, timeout_s=300, lock_command=None, gain=True,
               presize=True, solver_budget=DEFAULT_TOTAL, extra=None):
        """The setup of autosize() before its design steps (cell defaults, per-run timeout, executor, starting project).
        Raises like autosize() did (e.g. an unknown structure)."""
        X.activate(cell.get('family'), cell.get('variant'), (extra or {}).get('use'))     # this run's strategy overrides
        st, ex, log = _setup(cell, workdir, budget, seed, log, timeout_s, lock_command, gain, presize, solver_budget)
        st.update(extra or {})
        flow = cls(root or Path(workdir) / 'design', workdir, st, ex, log)
        flow.save()
        return flow

    @classmethod
    def create_task(cls, root, task):
        """A design flow of a task directory (flow-init): the task steps spec -> select come first, the cell is set up
        by the seed step from the spec and the chosen structure; learn follows the cell steps."""
        chain = task.get('chain') or 'design'
        if chain not in CHAINS:
            raise StepRefused('chain must be one of %s' % (CHAINS,))
        st = {'stage': 'task', 'next': T.CHAINS[chain][0], 'task': task, 'done': False, 'n': 0,
              'mode': task.get('mode', 'unmanaged'), 'history': [], 'return_stack': []}
        if task.get('skip'):
            # steps the task skips (steps.init skip=...): {step: {by, source, reason}}
            st['skip'] = dict(task['skip'])
        if task.get('use'):
            # strategy overrides of the task (steps.init use=...): {slot: {name, by, source}}
            st['use'] = dict(task['use'])
        workdir = Path(root) / 'work'
        flow = cls(root, workdir, st, None, _file_log(Path(root)))
        flow.save()
        return flow

    @classmethod
    def load(cls, root, log=None, state=None):
        """Rebuild the flow from <root>/state.json (or a given state file document)."""
        root = Path(root)
        doc = state if state is not None else read_state(root)
        st = _decode(doc['graph'])
        workdir = Path(doc['workdir'])
        log = log or _file_log(workdir if 'ex' in st else root)
        ex = None
        if 'ex' in st:
            o = st['opts']
            ex = A.Executor(workdir, o['budget'], timeout_s=o['timeout_s'], log=log, lock_command=o['lock_command'],
                            solver_budget=o['total_cap'])
            saved = dict(st['ex'])
            legacy_tsl = saved.pop('_tsl_cache', None)     # states written before the tank-scan cache left the state
            ex.__dict__.update(saved)
            ex.log = log
            if legacy_tsl:
                A.tsl_cache_adopt(ex, legacy_tsl)
        _migrate(st)
        if st.get('cell'):
            X.activate(st['cell'].get('family'), st['cell'].get('variant'), st.get('use'))
        return cls(root, workdir, st, ex, log)

    def _graph(self):
        if self.ex is not None:
            # process-local parts stay out: the tank-scan cache lives in the executor runtime with its index on disk
            # (autosize._tsl_cache)
            self.st['ex'] = {k: v for k, v in self.ex.__dict__.items()
                             if k not in ('workdir', 'solver_budget', 'log', 'phase_hook', '_tsl_cache', '_tsl_local')}
        return _encode(self.st)

    def document(self):
        return {'schema': STATE_SCHEMA, 'workdir': str(self.workdir.resolve()), 'updated': time.time(),
                'mode': self.st.get('mode', 'unmanaged'), 'next': self.st.get('next'), 'done': bool(self.st.get('done')),
                'status': self.st.get('status'), 'last_failure': self.st.get('last_failure'),
                'summary': self.summary(), 'graph': self._graph()}

    def save(self):
        """Write <root>/state.json; never stops the flow (a defect is logged)."""
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            text = _dumps(self.document())
            tmp = self.root / 'state.json.tmp'
            tmp.write_text(text, encoding='utf-8')
            tmp.replace(self.root / 'state.json')
            return text
        except Exception as exc:  # noqa: BLE001 - persistence must not change the design outcome
            self.log('design state not saved: %s' % str(exc)[:200])
            return None

    def summary(self):
        """Readable part of state.json: where the flow is and what it holds (the graph is the resumable state)."""
        st = self.st
        cur, post = st.get('cur') or {}, st.get('post') or {}
        out = {'cell': {k: (st.get('cell') or {}).get(k) for k in ('pdk', 'family', 'variant', 'f0_hz', 'p_cap_mw', 'tr_min', 'tr_min_spec',
                                                                    'gain_min', 'gain_target', 'main_bits', 'q_target')},
               'stage': st.get('stage'), 'next': st.get('next'), 'mode': st.get('mode', 'unmanaged'), 'steps_run': st.get('n', 0)}
        if cur:
            out['candidate' if st.get('stage') == 'candidate' else 'last_candidate'] = {'index': cur.get('i'), 'tag': cur.get('tag'), 'overrides': cur.get('over'),
                                'parameters': _params(cur.get('prj')), 'evaluation': _ev_brief(cur.get('e')),
                                'results': _result_paths(cur.get('cds')), 'shape_phases_done': (cur.get('shape') or {}).get('done')}
        if st.get('cand_log'):
            out['candidates'] = st['cand_log']
        if st.get('pvt_rounds'):
            out['pvt_rounds'] = st['pvt_rounds']
        if post:
            out['chosen'] = {'parameters': _params(post.get('best_project')), 'bias_table': (post.get('best_project') or {}).get('bias_table'),
                             'evaluation': _ev_brief(post.get('best')), 'results': _result_paths(post.get('codes'))}
        keep = st.get('keep') or {}
        if keep.get('best'):
            out['kept'] = {'evaluation': _ev_brief(keep['best']), 'partial': keep.get('partial'), 'checkpoint': str(self.workdir / 'checkpoint.json')}
        if self.ex is not None:
            try:
                snap = self.ex.solver_budget.snapshot()
                out['budget'] = {'hb_used': self.ex.used, 'hb_limit': self.ex.budget, 'solver_total': snap['total'],
                                 'solver_total_limit': snap['total_limit']}
            except Exception:  # noqa: BLE001
                pass
        task = st.get('task') or {}
        if task:
            out['task'] = {k: task.get(k) for k in ('dir', 'family', 'variant', 'chosen')}
            out['task']['chain'] = task.get('chain') or 'design'
            cs = task.get('chain_state') or {}
            if task.get('pdk_check'):
                out['task']['pdk'] = {k: task['pdk_check'].get(k) for k in ('verdict', 'missing')}
                out['task']['pdk']['native'] = (task['pdk_check'].get('native') or {}).get('available')
            if cs:
                out['task']['chain_steps'] = {k: v.get('verdict') for k, v in cs.items()
                                              if k in ('pdk',) + DELIVERY_STEPS + EXTRA_STEPS and isinstance(v, dict) and 'verdict' in v}
                for k in ('candidate', 'adopted_file', 'delivery'):
                    if cs.get(k):
                        out['task'][k] = cs[k]
            if task.get('spec_judgement'):
                out['task']['spec_verdict'] = task['spec_judgement'].get('verdict')
            if task.get('learn'):
                out['task']['learn'] = {k: task['learn'].get(k) for k in ('applied', 'lessons_pending')}
            if task.get('chosen_project'):
                out['task']['chosen_project'] = task['chosen_project']
        if st.get('status'):
            out['status'] = st['status']
        if st.get('blocked'):
            out['blocked'] = st['blocked']
        return out

    # ---------------------------------------------------------------- step records
    def _snapshot_counts(self):
        try:
            snap = self.ex.solver_budget.snapshot()
            return {'total': snap['total'], 'hb_used': snap['hb_used'], 'counts': snap['counts']}
        except Exception:  # noqa: BLE001
            return None

    def _rundirs(self):
        try:
            return {p.name for p in self.workdir.iterdir() if p.is_dir()}
        except OSError:
            return set()

    def _evidence_mtimes(self):
        ev = self.workdir / 'evidence'
        try:
            return {p.name: p.stat().st_mtime for p in ev.iterdir()} if ev.is_dir() else {}
        except OSError:
            return {}

    def _rec_open(self, name, params, executor, state_text=None):
        self.st['n'] = int(self.st.get('n', 0)) + 1
        n = self.st['n']
        d = self.root / 'steps' / ('%03d-%s' % (n, name))
        d.mkdir(parents=True, exist_ok=True)
        try:
            text = state_text if state_text is not None else _dumps(self.document())
            with gzip.open(d / 'state_in.json.gz', 'wt', encoding='utf-8') as f:
                f.write(text)
        except Exception as exc:  # noqa: BLE001
            self.log('step %s: input state not saved: %s' % (name, str(exc)[:160]))
        cur = self.st.get('cur') or {}
        self._open = {'schema': STEP_SCHEMA, 'n': n, 'step': name, 'executor': executor, 'mode': self.st.get('mode', 'unmanaged'),
                      'stage': T.ROWS[name]['stage'] if name in T.ROWS else None,
                      'context': {'stage': self.st.get('stage'), 'candidate': cur.get('i'), 'tag': cur.get('tag')},
                      'params': params or {}, 'started': time.time(), '_dir': d, '_t0': time.time(),
                      '_solver': self._snapshot_counts(), '_hb': getattr(self.ex, 'used', None) if self.ex else None,
                      '_dirs': self._rundirs(), '_ev': self._evidence_mtimes()}
        self._track('started', self._open)
        return self._open

    def _track(self, event, rec):
        """Progress of the running command (status.json); never changes the flow."""
        if self.tracker is None or rec is None:
            return
        try:
            getattr(self.tracker, event)(rec)
        except Exception as exc:  # noqa: BLE001
            self.log('status.json not updated: %s' % str(exc)[:160])

    def _rec_close(self, status='ok', error=None, next_step=None, override=None):
        r = self._open
        if r is None:
            return {'step': None, 'status': status, 'error': error, 'next': next_step}
        self._open = None
        d = r.pop('_dir')
        out = {k: v for k, v in r.items() if not k.startswith('_')}
        out['elapsed_s'] = round(time.time() - r['_t0'], 3)
        after = self._snapshot_counts()
        if r['_solver'] and after:
            out['solver_processes'] = after['total'] - r['_solver']['total']
            out['solver_by_kind'] = {k: after['counts'][k] - r['_solver']['counts'].get(k, 0) for k in after['counts']
                                     if after['counts'][k] != r['_solver']['counts'].get(k, 0)}
        if r['_hb'] is not None and self.ex is not None:
            try:
                out['hb_runs'] = self.ex.used - r['_hb']
            except Exception:  # noqa: BLE001
                pass
        new = sorted(self._rundirs() - r['_dirs'])
        ev = self._evidence_mtimes()
        out['evidence'] = {'run_dirs': [str(self.workdir / x) for x in new],
                           'evidence_files': [str(self.workdir / 'evidence' / k) for k, t in sorted(ev.items()) if r['_ev'].get(k) != t]}
        out['status'] = status
        if error:
            out['error'] = error
        try:
            out.update(outcome(self, r['step']))
        except Exception as exc:  # noqa: BLE001
            out['outcome_error'] = str(exc)[:200]
        if override:
            out.update({k: v for k, v in override.items() if v not in (None, {}, [])})
        if status == 'skipped' and not T.ROWS.get(r['step'], {}).get('ends_cell'):
            out['verdict'] = 'skipped'
        out['next'] = next_step
        out['finished'] = time.time()
        try:
            write_json(d / 'step.json', json.loads(_dumps(_clean(out))))
        except Exception as exc:  # noqa: BLE001
            self.log('step record not written: %s' % str(exc)[:160])
        self.st.setdefault('history', []).append({'n': out['n'], 'step': out['step'], 'executor': out['executor'],
                                                  'status': status, 'verdict': out.get('verdict'), 'next': next_step})
        self._track('finished', out)
        return out

    # ---------------------------------------------------------------- running
    def run_step(self, name, params=None, executor='program'):
        """Run one step (the policy's next one); returns the step record. Exceptions end the flow like autosize did:
        budget exhausted / design invalid finalize the record; infrastructure and unexpected errors finalize it too but
        leave the state at the failed step (fix the cause, then run again)."""
        st = self.st
        if st.get('done'):
            raise StepRefused('the design flow is finished (status %s)' % st.get('status'))
        if name != st.get('next'):
            raise StepRefused('step %r is not the next step of this state (next: %r)' % (name, st.get('next')))
        if executor not in EXECUTORS:
            raise StepRefused('unknown executor %r' % executor)
        params = dict(params or {})
        self.check_params(name, params)
        if params and executor != 'agent-managed':
            raise StepRefused('unmanaged mode runs the default policy: step parameters are not accepted (%s); switch the '
                              'task to managed mode first (launch step mode --task T managed)' % ', '.join(sorted(params)))
        skip = self._skip_request(name, params)
        if not skip:
            self._check_parts(name)
        try:
            pre_text = _dumps(self.document())
        except Exception as exc:  # noqa: BLE001 - persistence must not change the design outcome
            self.log('design state not serializable: %s' % str(exc)[:200])
            pre_text = None
        try:
            self._rec_open(name, params, executor, state_text=pre_text)
        except Exception as exc:  # noqa: BLE001
            self._open = None
            self.log('step record not opened: %s' % str(exc)[:200])
        try:
            # the step returns a decision; the flow table gives the next step (call / return through the return stack)
            nxt = self._route(name, self._dispatch(name, params, skip))
        except (KeyboardInterrupt, SystemExit, SolverInterrupted):
            self._rec_close('interrupted', next_step=name)
            raise
        except StepBlocked as exc:
            return self._blocked(exc, name)
        except C.Unsupported as exc:       # a part the step met on the way (a design made inside it)
            self._blocked(StepBlocked(str(exc), diagnosis=['PART_UNSUPPORTED']), name)
            raise StepRefused(str(exc))
        except Exception as exc:  # noqa: BLE001 - mapped like autosize's outer handlers
            return self._fail(exc, name, pre_text)
        st.pop('blocked', None)
        if skip:
            self._note_skip(name, skip)
        ends_cell = T.row(name)['ends_cell']
        after = nxt
        if ends_cell:
            nxt = None                     # the last cell step: the chain continues after the cell record (below)
        loop = self._loop_seen(name, nxt)
        if loop is not None:
            nxt = self._loop_break(name, nxt, loop)
            if nxt is None:
                return self._loop_blocked(name, loop)
        if ends_cell or nxt == END:
            # the end of the cell design: autosize's record (autosize.json); a task continues with the step after the
            # cell design in its chain (after an early infeasible stop there is no design to deliver: flow table
            # EARLY_END, learn directly)
            self.result = self._finalize()
            st['status'] = self.result['status']
            if st.get('task'):
                self._handoff()
            nxt = after if nxt != END else T.EARLY_END[self._chain_name()]
        st['next'] = nxt
        st['done'] = nxt is None
        if skip:
            rec = self._rec_close('skipped', next_step=st['next'], override={'skipped': skip})
        else:
            rec = self._rec_close('ok', next_step=st['next'])
        self.save()
        if name == 'deliver':
            self._prune_snapshots()
        return rec

    def _check_parts(self, name):
        """Refuse the step before it writes anything when a part of the design it works on has an implementation no
        strategy handles (flow table `slots`, component:<role>)."""
        project = self._current_project()
        if project is None and name == 'seed':
            task = self.st.get('task') or {}
            cell = self.st.get('cell') or task.get('chosen') or task
            if cell.get('family'):
                from ..kernel.catalog import default_project
                project = default_project(cell['family'], cell.get('variant'))
        if project is not None:
            try:
                X.check_parts(project, T.row(name)['slots'])
            except C.Unsupported as exc:
                raise StepRefused('step %s: %s' % (name, exc))

    def _prune_snapshots(self):
        """Delivered: drop the step snapshots no rerun needs (steps.prune_snapshots); never changes the outcome."""
        try:
            from . import steps
            out = steps.prune_snapshots(self.root)
            self.log('step snapshots pruned: %d removed, %.1f MB freed' % (len(out['removed']), out['bytes_freed'] / 1e6))
        except Exception as exc:  # noqa: BLE001
            self.log('step snapshots not pruned: %s' % str(exc)[:160])

    # ---------------------------------------------------------------- loop guard
    def _progress_key(self):
        """Hash of what a step can change that matters for the next decision: stage, current candidate and its rounds,
        the candidate table, the current design (parameters, registers, bias/tail tables), the evaluated design and its
        PVT state, the targets and the task chain verdicts. Same key = no progress."""
        import hashlib
        from . import pvtdesign as P
        st = self.st
        cur, post, cell, task = st.get('cur') or {}, st.get('post') or {}, st.get('cell') or {}, st.get('task') or {}
        prj = self._current_project() or {}
        e = cur.get('e') if st.get('stage') == 'candidate' else post.get('best')
        doc = {'stage': st.get('stage'),
               'cand': [cur.get('i'), cur.get('tag'), cur.get('pvt_round'), bool(cur.get('booked'))],
               'tables': [len(st.get('cands') or []), len(st.get('cand_log') or []), len(st.get('pvt_rounds') or []),
                          len(st.get('variants_in') or [])],
               'design': {k: prj.get(k) for k in ('parameters', 'registers', 'bias_table', 'tail_r')},
               'eval': None if not isinstance(e, dict) else [e.get('status'), P.design_key(e), P.valid(e), self._pvt_stopped(e)],
               'targets': {k: cell.get(k) for k in ('tr_min', 'gain_min', 'gain_target', 'vdd')},
               'chain': {k: v.get('verdict') for k, v in (task.get('chain_state') or {}).items() if isinstance(v, dict)}}
        text = json.dumps(_clean(doc), sort_keys=True, default=str)
        return hashlib.sha1(text.encode('utf-8')).hexdigest()[:16]

    def _loop_seen(self, name, nxt):
        """Record the transition name -> nxt with the state key; the earlier entries of the same transition from the
        same state when there are more than LOOP_REPEATS - 1 of them (a loop without progress), else None."""
        if not nxt or nxt == END:
            return None
        try:
            key = self._progress_key()
        except Exception as exc:  # noqa: BLE001 - the guard never changes a design decision by failing
            self.log('loop guard: state key failed: %s' % str(exc)[:160])
            return None
        st = self.st
        trail = st.setdefault('progress_trail', [])
        same = [t for t in trail if t['step'] == name and t['next'] == nxt and t['key'] == key]
        trail.append({'n': st.get('n'), 'step': name, 'next': nxt, 'key': key})
        del trail[:-LOOP_TRAIL]
        if len(same) < LOOP_REPEATS:
            return None
        return {'kind': 'loop_no_progress', 'transition': [name, nxt], 'key': key, 'n': st.get('n'),
                'earlier': [t['n'] for t in same]}

    def _loop_break(self, name, nxt, loop):
        """Leave a loop without progress the way the policy leaves the stage: a base candidate is booked
        (alternatives), the chosen design goes to explore; a second loop of the same stage ends the cell design with the
        kept design and the diagnosis loop_no_progress. Returns the next step, or None (a task step: blocked)."""
        st = self.st
        stage = st.get('stage')
        cell_flow = self.ex is not None and 'record' in st and stage in ('candidate', 'final')
        if not cell_flow:
            return None
        cur = st.get('cur') or {}
        breaks = st.setdefault('loop_no_progress', [])
        scope = [stage, cur.get('i'), cur.get('tag'), cur.get('pvt_round')] if stage == 'candidate' else [stage]
        esc = T.LOOP_ESCAPE.get(stage)
        if stage == 'candidate' and not cur.get('booked') and name != esc and nxt != esc:
            escape = esc
        elif stage == 'final' and name != esc and nxt != esc:
            escape = esc
        else:
            escape = END
        st['return_stack'] = []            # a pending call belongs to the loop that is left
        if any(b.get('scope') == scope for b in breaks):
            escape = END
        loop = dict(loop, scope=scope, action='end' if escape == END else escape)
        breaks.append(loop)
        st['record'].setdefault('loop_no_progress', []).append(loop)
        self.log('loop guard: %s -> %s repeats from an unchanged state (steps %s, now %s): %s'
                 % (name, nxt, loop['earlier'], loop['n'], 'cell design ends with the kept design' if escape == END else 'next: ' + escape))
        if escape == END:
            self._record_kept('loop without progress: %s -> %s' % (name, nxt))
            st['record']['failed_in_step'] = name
        return escape

    def _loop_blocked(self, name, loop):
        """A task step (outside the cell design) loops without progress: the flow is blocked at it with the diagnosis."""
        exc = StepBlocked('loop without progress: %s -> %s repeats from an unchanged state (steps %s, now %s)'
                          % (loop['transition'][0], loop['transition'][1], loop['earlier'], loop['n']),
                          verdict='loop_no_progress', output={'loop': loop}, diagnosis=['LOOP_NO_PROGRESS'])
        self.st.setdefault('loop_no_progress', []).append(dict(loop, action='blocked'))
        return self._blocked(exc, name)

    def _blocked(self, exc, name):
        """A condition outside the program (StepBlocked): the record says why, the flow stays at this step."""
        st = self.st
        st['blocked'] = {'step': name, 'verdict': exc.verdict, 'reason': str(exc.reason)[:1000], 'at': time.time()}
        st['next'] = name
        rec = self._rec_close('blocked', error={'kind': 'blocked', 'message': str(exc.reason)[:1000]}, next_step=name,
                              override={'verdict': exc.verdict, 'diagnosis': exc.diagnosis, 'output': exc.output})
        self.save()
        return rec

    def run_side(self, name, params=None, executor='agent-managed'):
        """A step outside the policy order (verify, tool): one step record, the policy's next step is unchanged."""
        if name not in EXTRA_STEPS:
            raise StepRefused('%r is not a side step (%s)' % (name, ', '.join(EXTRA_STEPS)))
        params = dict(params or {})
        self.check_params(name, params)
        nxt = self.st.get('next')
        self._rec_open(name, params, executor)
        try:
            getattr(self, '_s_' + name)(**params)
        except StepBlocked as exc:
            rec = self._rec_close('blocked', error={'kind': 'blocked', 'message': str(exc.reason)[:1000]}, next_step=nxt,
                                  override={'verdict': exc.verdict, 'diagnosis': exc.diagnosis, 'output': exc.output})
            self.save()
            return rec
        except (KeyboardInterrupt, SystemExit, SolverInterrupted):
            self._rec_close('interrupted', next_step=nxt)
            raise
        except Exception as exc:  # noqa: BLE001 - a side step never changes the flow position
            rec = self._rec_close('failed', error={'kind': 'retryable', 'message': '%s: %s' % (type(exc).__name__, str(exc)[:300])},
                                  next_step=nxt)
            self.save()
            return rec
        rec = self._rec_close('ok', next_step=nxt)
        self.save()
        return rec

    def _fail(self, exc, name, pre_text):
        st = self.st
        if self.ex is None or 'record' not in st or name not in CELL_STEPS:
            # a task step outside the cell design (spec, select, pdk, the delivery chain, learn) or the cell setup:
            # nothing to finalize; the progress the step kept in the state stays (the step resumes from it)
            rec = self._rec_close('failed', error={'kind': 'retryable', 'message': '%s: %s' % (type(exc).__name__, str(exc)[:300])},
                                  next_step=name)
            st['last_failure'] = {'step': name, 'error': '%s: %s' % (type(exc).__name__, str(exc)[:300]), 'kind': 'retryable'}
            st['next'] = name
            self.save()
            return rec
        record = st['record']
        record['failed_in_step'] = name
        retry = False
        if isinstance(exc, BudgetExhausted):
            self._budget_exhausted(exc)
        elif isinstance(exc, A.DesignInvalid):
            record['status'] = 'design_invalid'
            record['error'] = str(exc)[:500]
        elif isinstance(exc, A.InfrastructureError):
            # not a design outcome: rerun the cell when the simulator is available
            record['status'] = 'infrastructure_error'
            record['error'] = str(exc)[:500]
            record['evaluation'] = None
            retry = True
        else:
            record['status'] = 'error'
            record['error'] = '%s: %s' % (type(exc).__name__, exc)
            record['traceback'] = traceback.format_exc()[-2000:]
            retry = True
        self.result = self._finalize()
        kind = 'retryable' if retry else 'terminal'
        rec = self._rec_close('failed', error={'kind': kind, 'status': self.result['status'], 'message': str(exc)[:300]},
                              next_step=name if retry else None)
        failure = {'step': name, 'n': rec['n'] if rec else None, 'status': self.result['status'], 'error': str(exc)[:300],
                   'kind': kind, 'autosize_json': str(self.workdir / 'autosize.json')}
        if retry and pre_text is not None:
            # the state stays at the start of the failed step (the operator fixes the cause and runs again)
            doc = json.loads(pre_text)
            doc['last_failure'] = failure
            doc['status'] = self.result['status']
            doc['summary']['status'] = self.result['status']
            g = _decode(doc['graph'])
            g['last_failure'] = failure
            g['history'] = st.get('history', [])
            g['n'] = st.get('n', 0)
            doc['graph'] = _encode(g)
            try:
                (self.root / 'state.json').write_text(_dumps(doc), encoding='utf-8')
            except OSError as e2:
                self.log('design state not saved: %s' % e2)
        else:
            st['done'] = True
            st['status'] = self.result['status']
            st['next'] = None
            st['last_failure'] = failure
            self.save()
        return rec

    def check_params(self, name, params):
        """Refuse a request before anything runs: unknown step, unknown option, unknown design parameter."""
        import inspect
        fn = getattr(self, '_s_' + name, None)
        if fn is None:
            raise StepRefused('unknown step %r (steps: %s)' % (name, ', '.join(ALL_STEPS)))
        opts = set(inspect.signature(fn).parameters)
        if T.skippable(name):
            opts.update(('skip', 'skip_reason'))   # the engine's skip request (`launch step run <step> --skip [--why]`)
        for k in params:
            if k.startswith('cell.'):
                if name in TASK_STEPS:
                    raise StepRefused('cell.* options apply to the cell steps, not %s' % name)
                from .flowopts import REMOVED
                if k[5:] in REMOVED:
                    raise StepRefused('%s: %s' % (k, REMOVED[k[5:]]))
                if k == 'cell.layout_estimate':
                    raise StepRefused('%s is taken when the design starts (launch run --set on a new task)' % k)
                continue
            if k.startswith('param.'):
                if name in TASK_STEPS:
                    raise StepRefused('param.* changes a design parameter in a design step, not in %s (the delivery chain '
                                      'takes the chosen design as it is; rerun a design step to change it)' % name)
                prj = self._current_project()
                if prj is None or k[6:] not in prj['parameters']:
                    raise StepRefused('unknown design parameter %r (known: %s)' % (k[6:], ', '.join(sorted((prj or {}).get('parameters') or {}))))
                continue
            if k not in opts:
                raise StepRefused('step %s has no option %r (options: %s; design parameters: param.<name>=v; cell settings: '
                                  'cell.<key>=v)' % (name, k, ', '.join(sorted(opts)) or 'none'))
        if name == 'alternatives' and params.get('pick') is not None:
            n = len(self.st.get('cands') or []) + 1
            if not 0 <= int(params['pick']) < n:
                raise StepRefused('pick must be a candidate index 0..%d' % (n - 1))

    def _current_project(self):
        st = self.st
        if st.get('stage') == 'candidate':
            return (st.get('cur') or {}).get('prj')
        if st.get('stage') == 'final':
            return (st.get('post') or {}).get('best_project')
        return st.get('project')

    # ---------------------------------------------------------------- the flow table (vco_studio/autodesign/flowtable.py)
    def _chain_name(self):
        """The chain of this flow in the flow table: the task's ('full' / 'design'), 'cell' for a cell alone (autosize)."""
        task = self.st.get('task')
        return (task.get('chain') or 'design') if task else 'cell'

    def _route(self, name, decision):
        """(step, decision) -> the next step, by the flow table. `decision`: a word of the step's row, or (word, data)
        where the target is a call (the data stays in the return frame). Returns a step name, END, or None (the end
        of the chain)."""
        data = None
        if isinstance(decision, tuple):
            decision, data = decision
        target = T.target(name, decision)
        frames = self.st.setdefault('return_stack', [])
        if target == T.RETURN:
            frame = self._pop_frame(name)
            return self._route(frame['step'], getattr(self, '_r_' + frame['step'])(frame))
        if frames and frames[-1].get('called') == name:
            frames.pop()                   # the called step went elsewhere (a redesign, a budget stop): the call is dropped
        if target.startswith(T.CALL):
            callee = target[len(T.CALL):]
            frames.append(dict(data or {}, step=name, called=callee))
            return callee
        if target == T.NEXT:
            return T.chain_next(self._chain_name(), name)
        return target

    def _frame(self, name):
        """The return frame of the called step `name` (who called it and where that step resumes); without one (a state
        entered at the step by hand) the caller the scope implies."""
        frames = self.st.get('return_stack') or []
        if frames and frames[-1].get('called') == name:
            return frames[-1]
        return dict(_DEFAULT_FRAME['candidate' if self.st.get('stage') == 'candidate' else 'final'], called=name)

    def _pop_frame(self, name):
        frame = self._frame(name)
        frames = self.st.get('return_stack') or []
        if frames and frames[-1] is frame:
            frames.pop()
        return frame

    # ---------------------------------------------------------------- skipping (flow table `skippable`)
    def _skip_request(self, name, params):
        """Is this call of `name` skipped? By the step option `skip` (managed: `launch step run <step> --skip`), else by
        the flow's skip list (`launch run --skip a,b`, a task setting). Returns {by, source, reason} or None; refuses a
        step the flow table does not let skip, and a skip the state cannot honour."""
        req = None
        opt = params.pop('skip', None)
        why = params.pop('skip_reason', None)
        if opt not in (None, False, 0, 'false', 'no', '0'):
            req = {'by': 'the managing agent', 'source': 'step option skip', 'reason': why or (opt if isinstance(opt, str) and opt not in ('true', 'yes', '1') else None)}
        elif name in (self.st.get('skip') or {}):
            req = dict(self.st['skip'][name])
        if req is None:
            return None
        if not T.skippable(name):
            raise StepRefused('step %s cannot be skipped (skippable: %s)' % (name, ', '.join(n for n in ALL_STEPS if T.skippable(n))))
        check = getattr(self, '_skip_ok_' + name, None)
        bad = check() if check else None
        if bad:
            raise StepRefused('step %s cannot be skipped here: %s' % (name, bad))
        return req

    def _skip(self, name, req):
        """The step is skipped: its `_skip_<step>` hook books "the step produced nothing" where the later steps look
        for its output and returns the decision (default: 'skipped')."""
        why = 'skipped by %s' % req.get('by', 'request')
        if req.get('reason'):
            why += ': %s' % req['reason']
        hook = getattr(self, '_skip_' + name, None)
        return hook(why) if hook else 'skipped'

    def _note_skip(self, name, req):
        """The skip in the cell record (autosize.json `skipped_steps`), once the cell has one."""
        record = self.st.get('record')
        if isinstance(record, dict):
            cur = self.st.get('cur') or {}
            record.setdefault('skipped_steps', []).append({'step': name, 'n': self.st.get('n'), 'by': req.get('by'),
                                                           'source': req.get('source'), 'reason': req.get('reason'),
                                                           'candidate': cur.get('tag') if self.st.get('stage') == 'candidate' else None})

    def _dispatch(self, name, params, skip=None):
        fn = getattr(self, '_s_' + name, None)
        if fn is None:
            raise StepRefused('unknown step %r' % name)
        cell_over = {k[5:]: v for k, v in params.items() if k.startswith('cell.')}
        if cell_over:
            self.st['cell'].update(cell_over)
        prm = {k: v for k, v in params.items() if not k.startswith('cell.') and not k.startswith('param.')}
        design = {k[6:]: v for k, v in params.items() if k.startswith('param.')}
        if 'vdd' in design and self.st.get('cell', {}).get('vdd_fixed'):
            cur_v = float(((self._current_project() or {}).get('parameters') or {}).get('vdd', design['vdd']))
            if abs(float(design['vdd']) - cur_v) > 1e-9:
                raise StepRefused('VDD is fixed by the spec (%g V): param.vdd cannot change it (docs/RULES.md Supply)' % cur_v)
        if design:
            self._current_project()['parameters'].update(design)
        body = (lambda: self._skip(name, skip)) if skip else (lambda: fn(**prm))
        if T.row(name)['budget'] == 'candidate' and self.st.get('stage') == 'candidate':
            # a base-design step under the candidate budget stop
            return self._inner(body)
        return body()

    # ---------------------------------------------------------------- the steps (bodies of the former autosize())
    def _s_seed(self, no_seed=None):
        if self.ex is None:
            self._setup_task_cell(no_seed)
        st, ex, cell = self.st, self.ex, self.st['cell']
        record, seed, opts = st['record'], st['opts']['seed'], st['opts']
        if st.get('skip') or st.get('use'):
            # the flow settings the cell starts with (a later change is appended by steps._flow_settings)
            record.setdefault('flow_settings', []).append({k: v for k, v in (
                ('skip', sorted(st.get('skip') or {})), ('use', {a: b.get('name') for a, b in (st.get('use') or {}).items()}),
                ('at_step', st.get('n')), ('next', 'seed')) if v not in ([], {})})
        project = st['project']
        fixes = A._legalize(project)
        if fixes:
            record['legalized'] = fixes
        if not A._legal(project) and seed:
            # a warm seed from other conditions (another campaign, Q/TR, PDK limits) can be illegal where the template
            # is not: start from the template
            record['seed_rejected'] = {'source': seed.get('source'), 'reason': 'illegal starting design with the seed'}
            record['seed'] = None
            project = A.with_models_of(A._project(cell), project)
            if cell.get('params'):
                project['parameters'].update(cell['params'])
            fixes = A._legalize(project)
            if fixes:
                record['legalized'] = fixes
        if not A._legal(project):
            raise A.DesignInvalid('no legal starting design for this cell (device or bank geometry outside PDK limits)')
        q_before, q_after = A._apply_q(project, cell)
        record['q'] = {'template_q_at_f0': q_before, 'q_at_f0': q_after, 'target': cell.get('q_target', 20)}
        # the strategies of the structure (vco_studio/autodesign/strategies.py): the pack's choice, or this run's `--use`
        rec = A._recipe(cell['family'], cell['variant'])
        bias, s2f = X.of('bias', rec), X.harmonic(rec)
        if st.get('use'):
            why = bias.check(project)
            if why:
                raise A.DesignInvalid('bias strategy %s does not fit this structure: %s' % (bias.name, why))
            record['strategies'] = X.record(rec)
        knob = bias.knob(cell, project)
        record['power_knob'] = knob.kind
        record['components'] = X.parts(project)      # the strategy of every replaceable part (slots[] of the design)
        st['keep'] = {}
        # A + B: base L/C split; then aux calibration; then one L/C-split variant (L x1.4, else x0.7)
        record['recipe'] = {'power_knob': rec['power_knob'], 'two_f': rec['two_f']['step'], 'gain_knobs': rec.get('gain_knobs', [])}
        step2f = rec['two_f']['step']
        s2f.seed(project, cell, record)          # the 2f registers of the starting design (e.g. an aux bank that tracks)
        st['project'] = project
        st['rec'] = rec
        st['step2f'] = step2f
        st['aux_info'] = []
        st['project0'] = copy.deepcopy(project)
        # base redesign candidates (recipe `base_candidates`, structure packs that declare them): the template design
        # first; when it does not pass even after its gain recovery, the whole base flow is redone with the next ordered
        # set of design choices (e.g. a lower supply or a different winding). Each candidate gets its own cell budget and
        # its own gain recovery, so candidates are compared as recovered designs (a candidate that ranks lower before
        # recovery can be the only one that passes after it) and a design that passes with the template keeps it.
        cands = X.candidates(rec).overrides(rec)     # the candidates strategy of the structure (default: the pack's list)
        st['variants_in'] = [{}] + [dict(c) for c in cands]
        from . import gainmodel as G
        dz = G.vdd_design(project)
        if dz and dz.get('derived'):
            # the recipe's candidate supplies are absolute levels: on a PDK whose supply levels are derived from its
            # nominal (e.g. a higher-voltage process, a new PDK) a candidate below them keeps its other choices and the design's VDD
            # (docs/NEW_PDK.md "Supply"), recorded
            low = [c for c in st['variants_in'][1:] if 'vdd' in c and float(c['vdd']) < float(dz['min']) - 1e-9]
            if low:
                kept = []
                for c in st['variants_in']:
                    if c in low:
                        c = {k: v for k, v in c.items() if k != 'vdd'}
                        if not c or c in kept:
                            continue
                    kept.append(c)
                st['variants_in'] = kept
                record['vdd_below_pdk_dropped'] = low
        if cell.get('vdd_fixed'):
            # VDD fixed by the spec (docs/RULES.md Supply): no candidate may change it
            dropped = [c for c in st['variants_in'][1:] if 'vdd' in c and abs(float(c['vdd']) - float(project['parameters']['vdd'])) > 1e-9]
            if dropped:
                st['variants_in'] = [c for c in st['variants_in'] if c not in dropped]
                record['vdd_fixed_dropped'] = dropped
        # a warm seed carries the choices of the candidate that won in its table cell, so the template's own choices are
        # never designed: they come last, a fallback when no seeded candidate passes (vco_studio/multistart.
        # template_candidate; right after the seed it would preempt the recipe order)
        from . import multistart as M
        if seed and record.get('seed') and cands and M.option(cell, 'seed_template_candidate'):
            tp = A.with_models_of(A._project(cell), project)
            if cell.get('params'):
                tp['parameters'].update(cell['params'])
            tc = M.template_candidate(project['parameters'], tp['parameters'], cands, cell.get('params'))
            A._legalize(tp)
            if tc and A._legal(tp):
                # the candidate starts from the template design itself (not the seed's L/bank, which belong to the seed's
                # choice, and need not start from the seed's tank)
                A._apply_q(tp, cell)
                s2f.seed(tp, cell, {})          # the same 2f register setup as the seeded start
                st['variants_in'].append(tc)
                st['template_cand'], st['project_template'] = tc, tp
                record['seed_template_candidate'] = tc
        st['multi'] = len(st['variants_in']) > 1
        st['cands'], st['cand_log'], st['cand_over'] = [], [], []
        st['recovered'] = False
        # a structure whose template does not start gets the PDK's higher core supplies as the next candidates
        # (any structure, before its own base_candidates)
        st['vdd_up'] = _supply_up(st['project0'], cell) if opts['gain'] else []
        st['startup_inserted'] = False
        st['i'] = -1
        st['stage'] = 'candidate'
        return self._advance()

    def _advance(self):
        """Start the next base candidate (or pick the best when none is left)."""
        st, cell = self.st, self.st['cell']
        project0, rec, variants_in = st['project0'], st['rec'], st['variants_in']
        while st['i'] + 1 < len(variants_in):
            st['i'] += 1
            i = st['i']
            over = variants_in[i]
            if i and all(A._same_value(project0['parameters'].get(k), v) for k, v in over.items()):
                # the template already has these choices (a warm seed can carry them):
                # the candidate would repeat the template run sim for sim
                st['cand_log'].append({'overrides': over, 'status': 'skipped', 'reason': 'same as the template design'})
                continue
            from_template = bool(i and st.get('project_template') is not None and over == st.get('template_cand'))
            prj = copy.deepcopy(st['project_template'] if from_template else project0)
            if i and st.get('vdd_choice') and 'vdd' not in over:
                # VDD a design variable: every candidate starts at the supply (and total width) the supply plan chose
                prj['parameters'].update(st['vdd_choice'])
            prj['parameters'].update(over)
            X.of('bias', rec).start_candidate(prj, rec['power_knob'])    # the bias of the start within its range
            tag = 'base' if i == 0 else 'base-' + '-'.join('%s%g' % (k.replace('_scale', ''), v) for k, v in sorted(over.items()))
            if from_template:
                tag = 'base-template'
            st['cur'] = self._new_cur(i, over, tag, i == 0, prj)
            st['stage'] = 'candidate'
            return 'candidate' if st['opts']['presize'] else 'candidate_unsized'
        return self._pick()

    def _new_cur(self, i, over, tag, first, prj, pvt_round=0):
        """A base candidate's working state; prj0 is its starting design (a PVT TR redesign restarts from it)."""
        return {'i': i, 'over': over, 'tag': tag, 'first': first, 'prj': prj, 'prj0': copy.deepcopy(prj), 'pvt_round': pvt_round,
                'kn': X.of('bias', self.st['rec']).knob(self.st['cell'], prj),
                'out': {'presize': None, 'multistart': None, 'two_f': {'step': self.st['step2f'], 'complete': False}, 'aux': None,
                        'budget_stopped': None, 'bank_pretune': None},
                'sp': 0.5, 'e': None, 'cds': {}, 'shape': None, 'booked': False}

    def _s_bank(self):
        """The capacitor array alone first (switch width, bias resistance), then the tank scan."""
        cur = self.st['cur']
        warm = cur.get('warm') or {}
        if warm.get('bank_prj') is not None:
            # flow option redesign_warm: the search runs on the candidate's starting bank (the project the earlier
            # round's pre-tune searched, so its bank-ac measurements are reused) against the new C-ratio window; the
            # result goes to the current design the round starts from
            ref = copy.deepcopy(warm['bank_prj'])
            info = X.bank(ref).pretune(self.ex, ref, self.st['cell'], cur['tag'])
            if info is not None:
                for k in sorted({p for what in ('switch_width', 'bias_resistance') for p in C.bank_knobs(ref, what).values()}):
                    if k in ref['parameters']:
                        cur['prj']['parameters'][k] = ref['parameters'][k]
                info = dict(info, warm='searched on the starting bank of the candidate, applied to the current design')
            cur['out']['bank_pretune'] = info
        else:
            cur['out']['bank_pretune'] = X.bank(cur['prj']).pretune(self.ex, cur['prj'], self.st['cell'], cur['tag'])
        return 'tuned'

    def _s_presize(self, max_scans=8):
        cur = self.st['cur']
        # the start of the presize, for the multi-start review (vco_studio/autodesign/multistart.py)
        cur['start_params'] = copy.deepcopy(cur['prj']['parameters'])
        try:
            if max_scans == 8:
                cur['out']['presize'] = A._presize(self.ex, cur['prj'], self.st['cell'], knob=cur['kn'])
            else:
                cur['out']['presize'] = A._presize(self.ex, cur['prj'], self.st['cell'], max_scans=int(max_scans), knob=cur['kn'])
            cur['sp'] = 0.0          # keep the presized L: HB re-centering moves C first
        except A.DesignInvalid as exc:
            cur['out']['presize'] = {'error': str(exc)[:200]}
        if cur['i'] == 0 and isinstance(cur['out']['presize'], list):
            # early stop: the template presize predicts the cap below the minimum power for the acceptance gain at
            # every supply the flow would try; the cell ends here with status 'infeasible' (managed: cell.infeasible_power_ratio)
            steps = cur['out']['presize']
            prec = None
            from . import pvtdesign as P
            if self._plan_applies():
                # VDD a design variable with a supply plan: the presize estimates only the levels above
                # the start, the plan every level; the power stop is taken from the plan (gainmodel.power_stop) together
                # with the gain stop, so a cheaper level below the start is never skipped (docs/RULES.md Stopping rule)
                cur['out']['power_stop'] = 'deferred to the supply plan (VDD free: every design level)'
                if not cur.get('pvt_round') and 'vdd_plan' not in self.st:
                    stop = self._supply_plan()
                    if stop is not None:
                        return self._stop_infeasible(stop)
                return 'sized'
            if P.enabled(self.st['cell'], self.st['opts']['gain']):
                # the acceptance is the H1 PVT loop gain: the minimum power is estimated for it
                steps, prec = P.presize_steps(self.ex, cur['prj'], self.st['cell'], steps, self.st.get('vdd_up') or [])
                if prec:
                    cur['out']['presize_pvt'] = prec
            info = A.infeasible_power(steps, self.st['cell'], self.st.get('vdd_up') or [])
            if info is not None:
                if prec:
                    info['pvt'] = prec
                    info['basis'] += '; acceptance = PVT H1 loop gain %g (TT margin from one H1-condition tank scan per supply)' % P.opt(self.st['cell'], 'pvt_gain_min')
                return self._stop_infeasible(info)
            if not cur.get('pvt_round') and 'vdd_plan' not in self.st:
                stop = self._supply_plan()
                if stop is not None:
                    return self._stop_infeasible(stop)
        return 'sized'

    def _plan_applies(self):
        """The supply plan will model every design level: VDD free with binding levels, gain model on, a bias strategy
        that can plan the supply (self-biased core with an oscillating-power model) and the gain flow on (the
        preconditions of _supply_plan)."""
        from . import gainmodel as G
        st, cell, cur = self.st, self.st['cell'], self.st['cur']
        if cell.get('gain_unified', True) is False or not st['opts']['gain'] or not G.vdd_free(cell):
            return False
        if not cell.get('vdd_levels') or not A._bias(cur['kn']).supply_plan(cur['prj']):
            return False
        return True

    def _supply_plan(self):
        """Supply plan of the template candidate: where the bias strategy can plan the supply (a self-biased core with
        an oscillating-power model), the unified gain model predicts per supply level (VDD a design variable: the binding's
        levels; VDD fixed: the spec supply only) the minimum power for the acceptance gain with the TR held. Fixed or free,
        a trusted prediction far below the acceptance stops the cell (early gain stop); free, the cheapest level becomes the
        candidate's supply (core total width with m from the plan, presize re-run there) and the others, in plan order,
        its supply alternatives. Returns the stop record or None."""
        from . import gainmodel as G
        st, cell, cur = self.st, self.st['cell'], self.st['cur']
        st['vdd_plan'] = None
        if cell.get('gain_unified', True) is False:
            return None
        steps = cur['out'].get('presize')
        if not st['opts']['gain'] or not isinstance(steps, list) or not A._bias(cur['kn']).supply_plan(cur['prj']):
            return None
        if not A._presize_state(steps):
            return None
        free = G.vdd_free(cell)
        levels = list(cell.get('vdd_levels') or []) if free else [float(cur['prj']['parameters']['vdd'])]
        if not levels:
            return None
        try:
            plan = G.plan_supply(self.ex, cur['prj'], cell, levels)
        except A.DesignInvalid as exc:
            st['vdd_plan'] = {'skipped': str(exc)[:200]}
            return None
        plan['mode'] = 'free' if free else 'fixed'
        st['vdd_plan'] = plan
        cur['out']['vdd_plan'] = plan
        solved = A.presize_state_solved(steps, cell)
        plan['state_solved'] = solved
        plan['stop_basis'] = G.stop_basis(plan, solved)
        stop = G.gain_stop(plan, cell, solved)
        if stop is not None:
            return dict(stop, p_min_accept_mw=None) if stop.get('kind') == 'gain' else stop
        if not free or not plan.get('order'):
            return None
        cell['_vdd_plan'] = {'order': plan['order'], 'u_ref': plan['u_ref'],
                             'levels': [{k: r.get(k) for k in ('vdd', 'u_target', 'g_gain_at_target', 'p_target_mw', 'p_min_mw')}
                                        for r in plan['levels'] if 'error' not in r]}
        rows = {r['vdd']: r for r in plan['levels'] if 'error' not in r}
        alt = int(cell.get('vdd_alternatives', 2))
        st['vdd_up'] = [v for v in plan['order'] if v != plan['chosen']][:alt]
        v = plan['chosen']
        u = float(plan.get('chosen_core_total_scale') or 1.0)
        cur_v = float(cur['prj']['parameters']['vdd'])
        cur_u = float(cur['prj']['parameters'].get('core_total_scale', 1.0))
        if abs(v - cur_v) < 1e-9 and abs(u / cur_u - 1) <= 0.10:
            return None
        choice = {'vdd': v, 'core_total_scale': round(u, 4)}
        st['vdd_choice'] = choice
        self.ex.log('supply plan: VDD %s -> %s V, core total width x%.3g (m); predicted %s gain %.2f at %.2f mW; presize again'
                    % (cur_v, v, u, plan['point'], rows[v].get('g_gain_at_target') or -1, rows[v].get('p_target_mw') or -1))
        cur['out']['presize_template'] = steps
        for prj in (cur['prj'], cur['prj0']):
            prj['parameters'].update(choice)
        cur['over'] = dict(cur['over'], **choice)
        cur['kn'] = X.of('bias', st['rec']).knob(cell, cur['prj'])
        from . import flowopts as O
        if O.on(cell, 'checks_first'):
            # the multi-start review restarts the presize from the start of the presize it reviews. That is this one, at
            # the supply and total width the plan chose; the start recorded before the plan (_s_presize) is the template
            # supply, so the alternatives were sized at another VDD than the design they are compared with. It went
            # unnoticed while nearly every cell took a PVT TR redesign round (which starts with the choice); with the
            # prior start target the first round is the final one (fix1 2026-12-23, Lim 10 GHz / 5 mW: main design at
            # 0.95 V, alternative at 1.0 V)
            cur['start_params'] = copy.deepcopy(cur['prj']['parameters'])
        try:
            cur['out']['presize'] = A._presize(self.ex, cur['prj'], cell, knob=cur['kn'])
        except A.DesignInvalid as exc:
            cur['out']['presize'] = {'error': str(exc)[:200]}
        return None

    def _stop_infeasible(self, info, quiet=False):
        st, record, cur = self.st, self.st['record'], self.st['cur']
        record['status'] = 'infeasible'
        record['infeasible'] = info
        record['presize'] = cur['out']['presize']
        record['bank_pretune'] = cur['out'].get('bank_pretune')
        record['evaluation'] = None
        cur['out']['infeasible'] = info
        if quiet:
            return 'infeasible'
        if info.get('kind') == 'gain':
            self.ex.log('presize: INFEASIBLE, predicted %s gain at the power target at most %.3g (best supply %s V) x %g < %g; the '
                        'cell stops (cell.infeasible_gain_ratio overrides)' % (info['point'], info['g_best_pred'], info['vdd_best'],
                                                                              info['threshold'], info['gain_required']))
            return 'infeasible'
        self.ex.log('presize: INFEASIBLE, predicted minimum %.3g mW for the acceptance gain (best supply %s V) = %.2f x the cap '
                    '%.3g mW >= %g x; the cell stops (cell.infeasible_power_ratio overrides)'
                    % (info['p_min_accept_mw'], info['vdd_best'], info['ratio'], info['p_cap_mw'], info['threshold']))
        return 'infeasible'

    def _inner(self, body):
        """The candidate budget stop of the base design (realize .. gain): a stop below the cell's total cap ends this
        candidate with what it measured; the executor budget is restored on every exit."""
        st, ex, cell, cur = self.st, self.ex, self.st['cell'], self.st['cur']
        budget, gain = st['opts']['budget'], st['opts']['gain']
        try:
            return body()
        except BudgetExhausted as exc:
            snap = ex.solver_budget.snapshot()
            if snap['total'] >= snap['total_limit']:
                ex.budget = budget
                raise
            cur['out']['budget_stopped'] = str(exc)[:160]
            e = cur['e']
            if e is None or e.get('status') == 'failed':
                e = e or {'status': 'failed', 'reason': 'budget reached before a base design', 'rows': []}
                cur['e'] = e
            elif gain:
                # fail closed: a candidate whose loop gain was not measured is not a pass, so it
                # cannot stop the supply search
                A._gain_check(e, cell)
            ex.budget = budget
            e['variant'] = 'base'
            return self._post_base()
        except BaseException:
            ex.budget = budget
            raise

    def _s_realize(self, split=None, p_frac=None):
        st, ex, cur = self.st, self.ex, self.st['cur']
        budget = st['opts']['budget']
        # every base candidate gets the cell budget; the gain recovery has its own pool (_gain_recover)
        ex.budget = budget if cur['first'] else ex.used + budget
        cur['e'], cur['cds'], cur['shape'] = None, {}, None
        sp = cur['sp'] if split is None else float(split)
        if self.composite:
            ex.phase_hook = self._phase_boundary
            kw = {} if p_frac is None else {'p_frac': float(p_frac)}
            try:
                try:
                    e, prj, cds = A._shape(ex, cur['prj'], st['cell'], cur['kn'], sp, cur['tag'], **kw)
                except A.DesignInvalid as exc:
                    e, prj, cds = {'status': 'failed', 'reason': 'design invalid: ' + str(exc)[:200], 'rows': []}, cur['prj'], {}
            finally:
                ex.phase_hook = None
            return self._after_shape(e, prj, cds)
        cur['shape'] = A._shape_begin(cur['prj'], sp, cur['tag'], 1.0 if p_frac is None else float(p_frac))
        return self._phase('realize')

    def _skip_ok_equalize(self):
        if not (self.st.get('cur') or {}).get('shape'):
            return 'the base design is not at its equalize phase'
        return None

    def _skip_equalize(self, why):
        self.st['cur']['shape']['done'].append('equalize')
        return 'skipped'

    def _s_equalize(self):
        return self._phase('equalize')

    def _s_codes(self, tr_shrink=None):
        cur = self.st['cur']
        if tr_shrink is not None:
            cur['shape']['tr_shrink'] = bool(tr_shrink)
        return self._phase('codes')

    def _phase(self, phase):
        """One _shape phase as its own step (the agent path, or the policy resuming in the middle of a shape)."""
        st, ex, cur = self.st, self.ex, self.st['cur']
        sh = cur['shape']
        try:
            try:
                A._shape_phase(ex, sh, phase, st['cell'], cur['kn'])
            except BudgetExhausted as exc:
                sh['result'] = A._shape_stopped(ex, sh, exc)
        except A.DesignInvalid as exc:
            return self._after_shape({'status': 'failed', 'reason': 'design invalid: ' + str(exc)[:200], 'rows': []}, cur['prj'], {})
        if sh['result'] is not None:
            return self._after_shape(*sh['result'])
        return 'phase'                     # the next phase of the shape (flow table: realize -> equalize -> codes)

    def _phase_boundary(self, phase, sh):
        """Hook of the composite realize: each finished phase closes its step record and saves a resumable state."""
        try:
            cur = self.st['cur']
            cur['shape'] = sh
            if sh['result'] is not None or phase == A.SHAPE_PHASES[-1]:
                return                     # closed by _after_shape
            nxt = A.SHAPE_PHASES[A.SHAPE_PHASES.index(phase) + 1]
            self.st['next'] = nxt
            executor = (self._open or {}).get('executor', 'program')
            self._rec_close('ok', next_step=nxt)
            text = self.save()
            self._rec_open(nxt, {}, executor, state_text=text)
        except Exception as exc:  # noqa: BLE001 - records must not change the design
            self.log('step record at phase %s failed: %s' % (phase, str(exc)[:160]))

    def _after_shape(self, e, prj, cds):
        st, cur, keep = self.st, self.st['cur'], self.st['keep']
        e['variant'] = 'base'
        if e['status'] != 'failed' and not keep.get('best'):
            # before 2f only as a placeholder: a complete candidate replaces it (partial)
            keep.update(best=e, project=copy.deepcopy(prj), codes=copy.deepcopy(cds), partial=True)
            write_json(self.workdir / 'checkpoint.json', keep)
        cur['e'], cur['prj'], cur['cds'] = e, prj, cds
        if self._checks_first():
            # flow option checks_first: gain and pvt first; multistart and twof only for a candidate that passes them
            cur['order'], cur['review'] = 'checks_first', None
            return 'evaluated'
        return 'evaluated_review' if self._multistart_due() else 'evaluated_2f'

    def _checks_first(self):
        """Flow option checks_first applies: on for the cell, the loop gain is measured, a base candidate is open."""
        from . import flowopts as O
        st = self.st
        return O.on(st['cell'], 'checks_first') and bool(st['opts']['gain']) and st.get('stage') == 'candidate'

    def _cand_passes(self, e):
        """The candidate passes its gain and PVT checks (with PVT points on: measured for this very design)."""
        from . import pvtdesign as P
        if not e or e.get('status') != 'pass':
            return False
        return P.valid(e) or not P.enabled(self.st['cell'], self.st['opts']['gain'])

    def _review_next(self):
        """checks_first, after gain (and pvt) of a base design: a candidate that passes gets the multi-start review and
        the 2f step; another one gets neither (its gain recovery runs the 2f step on the probe it adopts) and is closed."""
        st, cur = self.st, self.st['cur']
        e = cur['e']
        if cur.get('review') is None and self._cand_passes(e):
            cur['review'] = 'open'
            return 'review' if self._multistart_due() else 'review_2f'
        if cur.get('review') is None:
            why = 'checks_first: the candidate does not pass gain / PVT (%s)' % (
                (e or {}).get('status') if (e or {}).get('status') == 'failed' else
                ', '.join(k for k, v in ((e or {}).get('checks') or {}).items() if not v) or 'no PVT points')
            cur['review'] = 'skipped'
            cur['out']['two_f'] = {'step': st['step2f'], 'complete': False, 'skipped': why}
            if self._multistart_due():
                cur['out']['multistart'] = {'skipped': why}
        return self._close_base()

    def _close_base(self):
        """checks_first: the end of a candidate's base design (what the gain step did in the earlier order)."""
        st, cur = self.st, self.st['cur']
        self.ex.budget = st['opts']['budget']
        if cur.get('e'):
            cur['e']['variant'] = 'base'
        return self._post_base()

    def _recheck(self, e, prj, cds, label, ref, decide, what):
        """checks_first: a design the multi-start review or the 2f step changed is adopted only with its own loop gain
        (measured by the existing rule when missing) and its own PVT points, when `better(e, ref)` still holds against the
        design it would replace (ref, which passed with its points; `decide(e, ref)` -> (bool, criterion)). On adoption the PVT round table and the TT gain
        targets follow the new design. Returns (adopt, record)."""
        from . import pvtdesign as P
        st, ex, cell, cur = self.st, self.ex, self.st['cell'], self.st['cur']
        rec = {'what': what, 'adopted': False}
        if not e or e.get('status') == 'failed':
            rec['reason'] = 'failed design'
            return False, rec
        if 'gain' not in e and cds:
            e['gain'] = A._gain_min(ex, cds, label)
        A._gain_check(e, cell)
        pv = None
        if P.enabled(cell, st['opts']['gain']) and not P.valid(e):
            used0 = ex.used
            try:
                pv = P.measure(ex, prj, cell, e, cds, label, tr_target=cell.get('tr_min'))
            except BudgetExhausted as exc:
                if self._total_exhausted():
                    raise
                rec['reason'] = 'PVT points not measured (candidate budget: %s)' % str(exc)[:120]
                return False, rec
            finally:
                ex.budget += max(0, ex.used - used0)      # the points do not eat the candidate's own HB budget
            e['pvt'] = pv
            A._gain_check(e, cell)
            rec['pvt'] = P.brief(pv)
        rec['status'] = e.get('status')
        ok, why = decide(e, ref)
        rec['decision'] = A._decision(ok, why, 'design after the %s (with its own loop gain and PVT points)' % what, 'design before it')
        if not ok:
            rec['reason'] = 'with its PVT points it does not rank above the design before the %s' % what
            return False, rec
        rec['adopted'] = True
        if pv is not None:
            row = {'candidate': label, 'stage': 'candidate-recheck', 'after': what, 'round': cur.get('pvt_round'),
                   'base': cur.get('base_tag') or cur['tag'], 'vdd': (prj.get('parameters') or {}).get('vdd'),
                   'tr_target_pct': round(100 * float(cell.get('tr_min', 0)), 3), 'tt_tr_pct': e.get('tr_pct'),
                   'pvt_tr_pct': (pv.get('band') or {}).get('tr_pct'), 'f_lo_hz': (pv.get('band') or {}).get('f_lo_hz'),
                   'f_hi_hz': (pv.get('band') or {}).get('f_hi_hz'), 'band_ok': (pv.get('band') or {}).get('ok'),
                   'gain_h1': pv.get('gain_h1'), 'gain_tt0': pv.get('gain_tt0'), 'ratio': pv.get('ratio'),
                   'gain_ok': pv.get('gain_ok'), 'h1_oscillates': pv.get('h1_oscillates'), 'action': 'recheck'}
            gt = P.gain_targets(cell, pv.get('ratio'))
            if gt:
                row['gain_targets'] = dict(gt, before={'gain_min': cell.get('gain_min'), 'gain_target': cell.get('gain_target')})
                cell['gain_min'], cell['gain_target'] = gt['gain_min_tt'], gt['gain_target_tt']
                A._gain_check(e, cell)
            row['status'] = e['status']
            st.setdefault('pvt_rounds', []).append(row)
            ex.log('pvt %s (after %s): H1 gain %s, PVT TR %s %% (TT %s %%) -> %s' % (
                label, what, _fmt(pv.get('gain_h1')), _fmt(row['pvt_tr_pct']), _fmt(e.get('tr_pct')), e['status']))
        return True, rec

    def _multistart_due(self):
        """The multi-start review follows the three-code evaluation of a candidate whose presize ran (scanned states)."""
        from . import multistart as M
        cur = self.st.get('cur') or {}
        return (self.st.get('stage') == 'candidate' and M.enabled(self.st['cell'])
                and bool(M.scanned((cur.get('out') or {}).get('presize') if isinstance((cur.get('out') or {}).get('presize'), list) else None)))

    def _skip_multistart(self, why):
        self.st['cur']['out']['multistart'] = {'skipped': why}
        return 'skipped'

    def _s_multistart(self, restarts=None, max_alternatives=None):
        """Multi-start review (docs/METHODS.md, vco_studio/autodesign/multistart.py): the presize's best scanned state and presize
        restarts from the moved start; distinct end states get the base design and the loop gain; the best by the
        ranking continues."""
        from . import multistart as M
        st, ex, cur = self.st, self.ex, self.st['cur']
        first = cur.get('order') == 'checks_first'
        cell = dict(st['cell'])
        if restarts is not None:
            cell['multistart_restarts'] = int(restarts)
        if max_alternatives is not None:
            cell['multistart_max'] = int(max_alternatives)
        before = ex.used
        e, prj, cds, kn, info = M.review(ex, cur['prj'], cell, cur['e'], cur['cds'], cur.get('start_params'),
                                         cur['out'].get('presize'), cur['tag'], gain=st['opts']['gain'])
        # the alternatives do not eat the candidate's own HB budget (the main design keeps what it had left)
        ex.budget += max(0, ex.used - before)
        cur['out']['multistart'] = info
        if kn is not None and first:
            # checks_first: the main design passed with its PVT points; the alternative is adopted only with its own
            adopt, rec = self._recheck(e, prj, cds, cur['tag'] + '-ms', cur['e'], lambda a, b: M.ranks_decide(a, b, st['cell']),
                                       'multi-start review')
            info['pvt_recheck'] = rec
            if not adopt:
                info['chosen_before_pvt'], info['chosen'] = info['chosen'], 'main'
                kn = None
        if kn is not None:
            cur['e'], cur['prj'], cur['cds'], cur['kn'] = e, prj, cds, kn
            keep = st['keep']
            if e['status'] != 'failed' and (not keep.get('best') or keep.get('partial')):
                keep.update(best=e, project=copy.deepcopy(prj), codes=copy.deepcopy(cds), partial=True)
                write_json(self.workdir / 'checkpoint.json', keep)
            ex.log('multistart: adopted %s' % info['chosen'])
        return 'reviewed'

    def _skip_twof(self, why):
        st, cur = self.st, self.st['cur']
        cur['out']['two_f'] = {'step': st['step2f'], 'complete': False, 'skipped': why}
        return self._close_base() if cur.get('order') == 'checks_first' else 'skipped'

    def _s_twof(self):
        st, ex, cur = self.st, self.ex, self.st['cur']
        first = cur.get('order') == 'checks_first'
        # flow option redesign_warm: what the 2f strategy kept of the candidate's earlier PVT TR round starts the search
        prev_aux = (cur.get('warm') or {}).get('prev_aux')
        kw = {'prev_aux': prev_aux} if prev_aux else {}
        e, prj, cds, info2f = A._design_2f(ex, cur['prj'], st['cell'], cur['kn'], cur['e'], cur['cds'], st['rec'], cur['tag'],
                                           gain=st['opts']['gain'], **kw)
        info2f['complete'] = not any(info2f.get(k) for k in ('skipped', 'error', 'budget_limited', 'gain_remeasure'))
        if first and e is not cur['e']:
            # checks_first: the design before the 2f step passed with its PVT points; the 2f result (other aux codes or
            # sizes) is adopted only with its own
            adopt, rec = self._recheck(e, prj, cds, cur['tag'] + '-2f', cur['e'], A._better_decide, '2f step')
            info2f['pvt_recheck'] = rec
            if not adopt:
                info2f['rejected'] = rec.get('reason')
                info2f['complete'] = False
                e, prj, cds = cur['e'], cur['prj'], cur['cds']
        cur['out']['two_f'] = info2f
        search = X.harmonic(st['rec']).search_record(info2f)
        if search:
            cur['out']['aux'] = dict(search, variant=cur['tag'])
        cur['two_f_changed'] = e is not cur['e']          # for the step verdict (the design the candidate continues with)
        cur['e'], cur['prj'], cur['cds'] = e, prj, cds
        if first:
            cur['review'] = 'done'
            return self._close_base()
        return 'designed'

    def _r_gain(self, frame):
        """The pvt step it called returned: the candidate goes on to its review (checks first) or its base design ends."""
        return self._review_next() if frame.get('resume') == 'review' else self._post_base()

    def _s_gain(self):
        st, ex, cell = self.st, self.ex, self.st['cell']
        if st['stage'] != 'candidate':
            raise StepRefused('gain runs inside a base candidate (the chosen design is measured by alternatives)')
        cur = st['cur']
        e = cur['e']
        if st['opts']['gain'] and e['status'] != 'failed' and 'gain' not in e:
            e['gain'] = A._gain_min(ex, cur['cds'], cur['tag'])
        if st['opts']['gain']:
            A._gain_check(e, cell)
        from . import pvtdesign as P
        if cur.get('order') == 'checks_first':
            # before the multi-start review and the 2f step: the candidate's budget stays open for them (_close_base)
            e['variant'] = 'base'
            if P.enabled(cell, st['opts']['gain']) and e['status'] != 'failed':
                return 'points', {'resume': 'review'}
            return self._review_next()
        ex.budget = st['opts']['budget']
        e['variant'] = 'base'
        if P.enabled(cell, st['opts']['gain']) and e['status'] != 'failed':
            return 'points', {'resume': 'post_base'}
        return self._post_base()

    def _pvt_cap(self, e):
        """The supply limit of the PVT gain path (pvt_vdd_max) when the H1 loop gain of e is short, else None."""
        from . import pvtdesign as P
        if P.valid(e) and not e['pvt'].get('gain_ok'):
            return float(P.opt(self.st['cell'], 'pvt_vdd_max'))
        return None

    def _total_exhausted(self):
        try:
            snap = self.ex.solver_budget.snapshot()
        except Exception:  # noqa: BLE001 - executors without a ledger (offline tests)
            return False
        return snap['total'] >= snap['total_limit']

    def _pvt_budget_stop(self, e, tag, exc):
        """The PVT points of the current candidate design were stopped by the candidate budget: the design is marked
        (pvt_stopped, keyed by its design) so neither recover nor pvt asks for them again (docs/RULES.md Stopping rule,
        loop guard); it stays unaccepted (fail closed: no PVT points of its own)."""
        from . import pvtdesign as P
        st, ex, cell, cur = self.st, self.ex, self.st['cell'], self.st['cur']
        why = str(exc)[:160]
        e['pvt_stopped'] = {'design_key': P.design_key(e), 'reason': why}
        cur['out']['budget_stopped'] = why
        A._gain_check(e, cell)
        e['variant'] = 'base'
        ex.budget = st['opts']['budget']
        st.setdefault('pvt_stopped', []).append({'candidate': tag, 'round': cur.get('pvt_round'), 'reason': why,
                                                 'status': e.get('status')})
        ex.log('pvt %s: candidate budget stop (%s); the design stays without PVT points' % (tag, why))

    @staticmethod
    def _pvt_stopped(e):
        """The PVT points of this very design were stopped by the candidate budget (no new attempt for it)."""
        from . import pvtdesign as P
        s = (e or {}).get('pvt_stopped')
        return bool(s) and s.get('design_key') == P.design_key(e)

    def _skip_pvt(self, why):
        st = self.st
        e = st['cur']['e'] if st['stage'] == 'candidate' else st['post']['best']
        if e:
            e['pvt_skipped'] = why
        return 'skipped'

    def _s_pvt(self):
        """PVT design points H1/H2/H3 of the current design (docs/RULES.md PVT design points, docs/METHODS.md):
        acceptance with the H1 loop gain and the PVT band; the TT gain targets from the H1/TT ratio; a band short by the
        PVT shrink raises the TT TR target and redesigns the candidate from the bank step (bounded rounds)."""
        from . import pvtdesign as P
        st, ex, cell = self.st, self.ex, self.st['cell']
        cand = st['stage'] == 'candidate'
        # who called (return stack): the step ends with 'return' and the caller resumes (_r_gain, _r_recover)
        ret = self._frame('pvt').get('resume')
        if cand:
            cur = st['cur']
            e, prj, cds, tag = cur['e'], cur['prj'], cur['cds'], cur['tag']
        else:
            post = st['post']
            e, prj, cds, tag = post['best'], post['best_project'], post['codes'], 'final'
        if not e or e.get('status') == 'failed' or not P.enabled(cell, st['opts']['gain']) or P.valid(e) or self._pvt_stopped(e):
            return 'return'
        rnd = int(cur.get('pvt_round', 0)) if cand else None
        used0 = ex.used
        try:
            pv = P.measure(ex, prj, cell, e, cds, tag, tr_target=cell.get('tr_min'))
        except BudgetExhausted as exc:
            if not cand or self._total_exhausted():
                raise
            # a candidate budget stop of the PVT points keeps the step's return target (after a gain
            # recovery: alternatives); before, _inner sent it to _post_base -> recover -> pvt -> ... without end
            self._pvt_budget_stop(e, tag, exc)
            return 'return'
        if ret == 'review':
            # checks_first: the points come before the multi-start review and the 2f step, whose HB budget they do not eat
            ex.budget += max(0, ex.used - used0)
        e['pvt'] = pv
        # flow option pvt_prior: the band is met below the prior's TT TR target: the target follows the design
        relaxed = P.prior_relax(cell, e, pv) if cand else None
        row = {'candidate': tag, 'stage': st['stage'], 'round': rnd, 'vdd': (prj.get('parameters') or {}).get('vdd'),
               'tr_target_pct': round(100 * float(cell.get('tr_min', 0)), 3), 'tt_tr_pct': e.get('tr_pct'),
               'pvt_tr_pct': (pv.get('band') or {}).get('tr_pct'), 'f_lo_hz': (pv.get('band') or {}).get('f_lo_hz'),
               'f_hi_hz': (pv.get('band') or {}).get('f_hi_hz'), 'band_ok': (pv.get('band') or {}).get('ok'),
               'gain_h1': pv.get('gain_h1'), 'gain_tt0': pv.get('gain_tt0'), 'ratio': pv.get('ratio'), 'gain_ok': pv.get('gain_ok'),
               'h1_oscillates': pv.get('h1_oscillates'), 'action': 'none'}
        if relaxed:
            row['prior_relaxed'] = relaxed
            st.setdefault('pvt_prior_relaxed', []).append(dict(relaxed, candidate=tag, round=rnd))
            ex.log('pvt %s: PVT band met with TT TR %.2f %% below the prior target %.2f %%: TT TR target -> %.2f %%'
                   % (tag, relaxed['tt_tr_pct'], 100 * relaxed['from'], 100 * relaxed['to']))
        if pv.get('gain_h1_codes'):
            # tail table: H1 at every evaluated code with its tail code (docs/RULES.md Tail resistor array)
            row.update(gain_h1_codes=pv['gain_h1_codes'], tail_codes=pv.get('tail_codes'))
            ex.log('pvt %s: tail table, H1 gain per code %s (tail codes %s)' % (tag, pv['gain_h1_codes'], pv.get('tail_codes')))
        gt = P.gain_targets(cell, pv.get('ratio'))
        if gt:
            # the TT-equivalent acceptance and design target for the gain recovery (cell gain_min / gain_target)
            row['gain_targets'] = dict(gt, before={'gain_min': cell.get('gain_min'), 'gain_target': cell.get('gain_target')})
            cell['gain_min'], cell['gain_target'] = gt['gain_min_tt'], gt['gain_target_tt']
        A._gain_check(e, cell)
        row['status'] = e['status']
        if cand:
            row['base'] = cur.get('base_tag') or tag
        st.setdefault('pvt_rounds', []).append(row)
        ex.log('pvt %s: H1 gain %s (TT code0 %s, ratio %s), band [%s, %s] GHz TR %s %% (TT %s %%, target %s %%) -> %s'
               % (tag, _fmt(pv.get('gain_h1')), _fmt(pv.get('gain_tt0')), _fmt(pv.get('ratio')),
                  _fmt((row['f_lo_hz'] or 0) / 1e9), _fmt((row['f_hi_hz'] or 0) / 1e9), _fmt(row['pvt_tr_pct']),
                  _fmt(e.get('tr_pct')), row['tr_target_pct'], e['status']))
        keep = st['keep']
        stop = None
        if cand:
            prev = [r for r in st['pvt_rounds'][:-1] if r.get('base') == row['base'] and r.get('stage') == 'candidate'
                    and isinstance(r.get('round'), int) and r['round'] == rnd - 1]
            prev = prev[-1] if prev else None
            # a degenerate design (band edge missing or inverted, TT TR collapsed) is a defect of this candidate's round,
            # recorded for the diagnosis (docs/RULES.md Tuning range)
            defect = P.round_defect(cell, row, prev)
            if defect:
                row['defect'] = defect
                ex.log('pvt %s: degenerate round %s (%s)' % (tag, rnd, defect['reason']))
            if not (pv.get('band') or {}).get('ok'):
                # TR target out of reach (TT short of it, or the PVT band narrower than the previous round's): no further
                # raise, the best round of this candidate by the PVT judgement is kept (docs/RULES.md Tuning range); only
                # a valid round at a raised target sets the cell's ceiling
                stop = cur.get('pvt_tr_stop') or P.tr_unreachable(cell, row, prev)
        if stop:
            row['action'] = 'round_degenerate' if stop.get('kind') == 'degenerate' else 'tr_unreachable'
            row['tr_unreachable'] = stop
            if not cur.get('pvt_tr_stop'):
                e, prj, cds = self._pvt_tr_stop(stop, row)
        elif cand and not (pv.get('band') or {}).get('ok'):
            up = P.tr_raise(cell, pv)
            if up is None:
                b = pv.get('band') or {}
                row['action'] = ('edge_missing' if b.get('deficit') is None else 'tr_at_cap' if b['deficit'] > 0 else 'center_only')
            elif rnd >= int(P.opt(cell, 'pvt_tr_rounds')):
                row['action'] = 'rounds_exhausted'
                row['tr_raise_needed'] = up
            else:
                row['action'] = 'tr_raise'
                row['tr_raise'] = up
                # the measured design stays a candidate (a later round may rank lower)
                out = cur['out']
                out.setdefault('recovery', None)
                row['cand_index'] = len(st['cands'])
                st['cands'].append((e, prj, cds, out))
                st['cand_over'].append(dict(cur['over'], pvt_round=rnd))
                st['cand_log'].append({'overrides': cur['over'], 'pvt_round': rnd, 'vdd': prj['parameters'].get('vdd'),
                                       'status': e['status'], 'checks': e.get('checks'), 'gain_min': A._valid_loop(e.get('gain')),
                                       'p_center_mw': e.get('p_center_mw'), 'tr_pct': e.get('tr_pct'),
                                       'fom_score_worst': e.get('fom_score_worst'), 'pvt': P.brief(pv), 'recovered': False,
                                       'reason': 'PVT band short: TT TR target %.1f -> %.1f %%' % (100 * up['from'], 100 * up['to'])})
                if e['status'] != 'failed' and (not keep.get('best') or keep.get('partial') or A._better(e, keep['best'])):
                    keep.update(best=e, project=copy.deepcopy(prj), codes=copy.deepcopy(cds), partial=False)
                    write_json(self.workdir / 'checkpoint.json', keep)
                cell['tr_min'] = up['to']
                if cell.get('tr_min_spec') is not None:
                    cell['tr_design_margin'] = round(up['to'] - float(cell['tr_min_spec']), 6)
                ex.log('pvt: TT TR target %.2f -> %.2f %% (PVT shrink %.2f points), candidate %s redesigned (round %d)'
                       % (100 * up['from'], 100 * up['to'], 100 * up['shrink'], cur['tag'], rnd + 1))
                base = cur.get('base_tag') or cur['tag']
                from . import flowopts as O
                if O.on(cell, 'redesign_warm'):
                    # flow option redesign_warm: the round starts from the current design (its L, bank, core and bias
                    # are near the answer: the tank scan re-solves the bank and L for the raised TR target), not from
                    # the candidate's starting project; the bank pre-tune is searched on the starting bank (measurements
                    # reused, _s_bank); what the 2f strategy found so far starts its next search (_s_twof)
                    start = copy.deepcopy(prj)
                    start.pop('bias_table', None)
                    nc = self._new_cur(cur['i'], cur['over'], '%s-pvt%d' % (base, rnd + 1), False, start, rnd + 1)
                    nc['prj0'] = copy.deepcopy(cur['prj0'])
                    warm0 = cur.get('warm') or {}
                    nc['warm'] = {'from': cur['tag'], 'bank_prj': copy.deepcopy(warm0.get('bank_prj') or cur['prj0']),
                                  'prev_aux': copy.deepcopy(X.harmonic(st['rec']).warm_start(e) or warm0.get('prev_aux'))}
                    row['warm_start'] = cur['tag']
                else:
                    nc = self._new_cur(cur['i'], cur['over'], '%s-pvt%d' % (base, rnd + 1), False, copy.deepcopy(cur['prj0']), rnd + 1)
                nc['base_tag'] = base
                st['cur'] = nc
                return 'redesign' if st['opts']['presize'] else 'redesign_unsized'
        if e['status'] != 'failed' and keep.get('best') is not None and (keep.get('partial') or A._better(e, keep['best'])):
            keep.update(best=e, project=copy.deepcopy(prj), codes=copy.deepcopy(cds))
            write_json(self.workdir / 'checkpoint.json', keep)
        return 'return'

    def _pvt_tr_stop(self, stop, row):
        """The TT TR target of the current candidate is unreachable (pvtdesign.tr_unreachable): no further raise in this
        candidate, later candidates stay below the target (cell pvt_tr_ceiling), and the best round of the candidate by
        the PVT judgement (pvtdesign.round_key) becomes the current design again, with its TR target and gain targets.
        Returns the current (e, prj, cds)."""
        from . import pvtdesign as P
        st, ex, cell, cur = self.st, self.ex, self.st['cell'], self.st['cur']
        tgt = stop.get('target_pct')
        # the ceiling: only a valid round that saturated at a raised target sets it (stop['ceiling'];
        # a record without the key is a stop of the old rule); never below the cell's start target. A degenerate round
        # (stop kind 'degenerate': band edge missing/inverted, TT TR collapsed) or a short at the start target ends this
        # candidate's raises only.
        if isinstance(tgt, (int, float)) and stop.get('ceiling', 'kind' not in stop):
            st0 = P.start_target(cell)
            ceil = round(max(tgt / 100 - 0.01, st0 if st0 is not None else 0.0), 6)
            cell['pvt_tr_ceiling'] = min(float(cell.get('pvt_tr_ceiling', ceil)), ceil)
        cur['pvt_tr_stop'] = stop
        rows = [r for r in st['pvt_rounds'] if r.get('base') == row['base'] and r.get('stage') == 'candidate'
                and (r is row or isinstance(r.get('cand_index'), int))]
        best = max(rows, key=P.round_key)
        kept = row
        if best is not row and P.round_key(best) > P.round_key(row):
            j = best['cand_index']
            old = st['cands'][j]
            # swap: the current design takes the booked place, the best round is the current design again
            st['cands'][j] = (cur['e'], cur['prj'], cur['cds'], dict(cur['out'], recovery=cur['out'].get('recovery')))
            st['cand_over'][j] = dict(cur['over'], pvt_round=row['round'])
            st['cand_log'][j] = {'overrides': cur['over'], 'pvt_round': row['round'], 'vdd': cur['prj']['parameters'].get('vdd'),
                                 'status': cur['e']['status'], 'checks': cur['e'].get('checks'),
                                 'gain_min': A._valid_loop(cur['e'].get('gain')), 'p_center_mw': cur['e'].get('p_center_mw'),
                                 'tr_pct': cur['e'].get('tr_pct'), 'fom_score_worst': cur['e'].get('fom_score_worst'),
                                 'pvt': P.brief(cur['e'].get('pvt')), 'recovered': False,
                                 'reason': 'PVT: TT TR target %s %% unreachable (%s)' % (row.get('tr_target_pct'), stop['reason'])}
            best['cand_index'], row['cand_index'] = None, j
            cur['e'], cur['prj'], cur['cds'], cur['out'] = old[0], old[1], old[2], old[3]
            cur['restored_round'] = best.get('round')
            cur['pvt_round'] = best.get('round')            # the booked record names the kept design's round
            kept = best
            gt = best.get('gain_targets')
            if gt:
                cell['gain_min'], cell['gain_target'] = gt['gain_min_tt'], gt['gain_target_tt']
        # the other rounds of this candidate leave the final ranking (their TT checks were judged against other targets;
        # the PVT judgement chose the kept round)
        out_idx = [r['cand_index'] for r in rows if r is not kept and isinstance(r.get('cand_index'), int)]
        st.setdefault('cands_withdrawn', []).extend(out_idx)
        for j in out_idx:
            st['cand_log'][j]['withdrawn'] = 'PVT TR target unreachable: round %s kept' % kept.get('round')
        # the TT TR target of the kept design: the highest target of this candidate its TT TR reaches, else the start
        tt = cur['e'].get('tr_pct')
        reached = [float(r['tr_target_pct']) for r in rows if isinstance(r.get('tr_target_pct'), (int, float))
                   and isinstance(tt, (int, float)) and tt >= float(r['tr_target_pct']) * 0.999]
        start = min(float(r['tr_target_pct']) for r in rows if isinstance(r.get('tr_target_pct'), (int, float)))
        cell['tr_min'] = round((max(reached) if reached else start) / 100, 6)
        if cell.get('tr_min_spec') is not None:
            cell['tr_design_margin'] = round(cell['tr_min'] - float(cell['tr_min_spec']), 6)
        e = cur['e']
        if e.get('status') != 'failed' and 'checks' in e and isinstance(tt, (int, float)):
            e['checks']['tr'] = tt / 100 >= cell['tr_min'] * 0.999
            A._gain_check(e, cell)
        stop['tt_target_kept_pct'] = round(100 * cell['tr_min'], 3)
        stop['kept'] = {'candidate': kept.get('candidate'), 'round': kept.get('round'), 'tr_target_pct': kept.get('tr_target_pct'),
                        'tt_tr_pct': kept.get('tt_tr_pct'), 'pvt_tr_pct': kept.get('pvt_tr_pct'), 'gain_h1': kept.get('gain_h1'),
                        'band_ok': kept.get('band_ok'), 'gain_ok': kept.get('gain_ok')}
        stop['ceiling_pct'] = None if cell.get('pvt_tr_ceiling') is None else round(100 * float(cell['pvt_tr_ceiling']), 3)
        kept_txt = 'kept round %s (%s: target %s %%, TT %s %%, PVT %s %%, H1 %s)' % (
            kept.get('round'), kept.get('candidate'), _fmt(kept.get('tr_target_pct')), _fmt(kept.get('tt_tr_pct')),
            _fmt(kept.get('pvt_tr_pct')), _fmt(kept.get('gain_h1')))
        if stop.get('kind') == 'degenerate':
            st.setdefault('pvt_round_defects', []).append(dict(stop, candidate=row.get('candidate'), round=row.get('round')))
            ex.log('pvt: degenerate round, TT TR target %s %%: %s (%s); no further raise in this candidate, no TR ceiling '
                   'for later candidates; %s' % (_fmt(tgt), stop['reason'], (stop.get('defect') or {}).get('reason'), kept_txt))
        else:
            st.setdefault('pvt_tr_unreachable', []).append(dict(stop, candidate=row.get('candidate'), round=row.get('round')))
            ex.log('pvt: TR target unreachable, TT TR target %s %%: %s; no further raise%s, %s'
                   % (_fmt(tgt), stop['reason'], '' if stop.get('ceiling', True) else
                      ' in this candidate (start target: no ceiling)', kept_txt))
        return cur['e'], cur['prj'], cur['cds']

    def _post_base(self):
        from .sizing import GAIN_TARGET
        st, cur, cell = self.st, self.st['cur'], self.st['cell']
        if cur.get('recover_runs'):
            # the gain recovery of this candidate ran already (a later budget stop must not start it
            # again, nor drop its record): the candidate is booked
            return 'base_done'
        back = self._prior_fallback()
        if back:
            return back
        cur['out']['recovery'] = None
        e = cur['e']
        if cur['i'] == 0 and st['vdd_up'] and not st['multi'] and e['status'] != 'pass' and \
                A._supply_candidates(st['vdd_up'], cur['out'].get('presize'), A._no_start(e), self._pvt_cap(e),
                                     plan_order=(cell.get('_vdd_plan') or {}).get('order'))[0]:
            st['multi'] = True          # the template is recovered here like any candidate, then the supplies follow
        if st['multi'] and st['opts']['gain'] and (e['status'] != 'pass' or (A._valid_loop(e.get('gain')) or 0) < float(cell.get('gain_target', GAIN_TARGET)) - 1e-9):
            # like every structure: a design below the gain target 4 is pushed towards it (kept only if it ranks better)
            return 'base_short'
        return 'base_done'

    def _prior_fallback(self):
        """Flow option pvt_prior, the fallback of a prior that asks too much: the first round of a candidate at the prior TT
        TR target ends with a code that does not oscillate (the larger bank of the higher target lowers L and the loop
        gain). The round is redone from the candidate's starting project at the default start target (spec + 5 points),
        the flow before the prior, whose measured raise then sets the target; the cell stays at the default start for
        its later candidates. Once per cell; not after a budget stop. Returns the next step or None."""
        from . import pvtdesign as P
        st, cur, cell = self.st, self.st['cur'], self.st['cell']
        t = (cell.get('pvt_prior_applied') or {}).get('tr')
        e = cur.get('e')
        if not t or cur.get('pvt_round') or cur.get('booked') or st.get('pvt_prior_fallback'):
            return None
        if not e or not A._no_start(e) or e.get('budget_stopped') or cur['out'].get('budget_stopped'):
            return None
        if not P.enabled(cell, st['opts']['gain']):
            return None
        if abs(float(cell.get('tr_min', 0.0)) - float(t['to'])) > 1e-9 or float(t['to']) <= float(t['from']) + 1e-9:
            return None
        rec = {'candidate': cur['tag'], 'from': float(t['to']), 'to': float(t['from']), 'reason': (e.get('reason') or '')[:160]}
        st['pvt_prior_fallback'] = [rec]
        cell['tr_min'] = float(t['from'])
        if cell.get('tr_min_spec') is not None:
            cell['tr_design_margin'] = round(cell['tr_min'] - float(cell['tr_min_spec']), 6)
            cell['tr_margin_start'] = cell['tr_design_margin']
        self.ex.log('pvt prior: %s does not start at the prior TT TR target %.2f %% (%s); the candidate is redone at the default '
                    'start target %.2f %%' % (cur['tag'], 100 * rec['from'], rec['reason'][:80], 100 * rec['to']))
        base = cur.get('base_tag') or cur['tag']
        nc = self._new_cur(cur['i'], cur['over'], '%s-tr0' % base, False, copy.deepcopy(cur['prj0']), 0)
        nc['base_tag'] = base
        st['cur'] = nc
        return 'redo' if st['opts']['presize'] else 'redo_unsized'

    def _skip_recover(self, why):
        return 'skipped' if self.st['stage'] == 'candidate' else 'final_skipped'

    def _r_recover(self, frame):
        """The pvt step it called returned: the recovered candidate is booked / the recovered chosen design is explored."""
        return 'final' if frame.get('resume') == 'final' else 'recovered'

    def _s_recover(self):
        st, ex, cell = self.st, self.ex, self.st['cell']
        if st['stage'] == 'candidate':
            cur = st['cur']
            cur['recover_runs'] = int(cur.get('recover_runs') or 0) + 1
            e, prj, cds, rinfo = A._gain_recover(ex, cur['prj'], cell, cur['e'], cur['cds'], st['rec'])
            cur['out']['recovery'] = rinfo
            if rinfo.get('adopted') and rinfo.get('two_f') is not None:
                cur['out']['two_f'] = rinfo['two_f']
            cur['e'], cur['prj'], cur['cds'] = e, prj, cds
            stop = self._measured_stop(e, rinfo)
            if stop is not None:
                return self._stop_measured(stop)
            if self._pvt_due(e):
                return 'points', {'resume': 'candidate'}
            return 'recovered'
        post, record, keep = st['post'], st['record'], st['keep']
        # also entered when a code does not oscillate (no-start): repairing the gain is what that design needs
        best, best_project, codes, recovery = A._gain_recover(ex, post['best_project'], cell, post['best'], post['codes'], st['rec'])
        record['gain_recovery'] = recovery
        if recovery.get('adopted') and recovery.get('two_f') is not None:
            record['two_f_base'] = record.get('two_f')
            rtf = recovery['two_f'] or {}
            record['two_f'] = dict(rtf, complete=rtf.get('complete', not any(rtf.get(k) for k in ('skipped', 'error', 'budget_limited', 'rejected', 'gain_remeasure'))))
            search = X.harmonic(st['rec']).search_record(rtf)
            if search:
                st['aux_info'].append(dict(search, variant=best.get('variant')))
        if best['status'] != 'failed':
            keep.update(best=best, project=best_project, codes=codes)
            write_json(self.workdir / 'checkpoint.json', keep)
        A._swing(best, post['ctype'], post['vdd'])
        post.update(best=best, best_project=best_project, codes=codes)
        if self._pvt_due(best):
            return 'points', {'resume': 'final'}
        return 'final'

    def _measured_stop(self, e, rinfo):
        """Measured gain stop (docs/RULES.md Stopping rule): after a gain recovery of a base candidate
        (every registered knob screened, the best verified by HB with the PVT points), when no design of the cell passes
        yet, the supply plan has a stop basis and the best H1 loop gain measured on the candidate and its verified probes
        (any band), carried to the plan's best level by the plan's own gain ratio, x `infeasible_measured_ratio` (1.05)
        is still below the acceptance, the cell ends `infeasible` (kind 'gain_measured'): the later steps are not
        expected to raise the H1 gain of a recovered design. `infeasible_measured_ratio` is a tunable method threshold
        (cell option; 0 disables the stop). Returns the record or None."""
        from . import gainmodel as G
        from . import pvtdesign as P
        st, cell, cur = self.st, self.st['cell'], self.st['cur']
        try:
            k = float(cell.get('infeasible_measured_ratio', G.INFEASIBLE_MEASURED_RATIO) or 0.0)
        except (TypeError, ValueError):
            k = 0.0
        plan = st.get('vdd_plan') or {}
        if k <= 0 or not P.enabled(cell, st['opts']['gain']) or not plan.get('levels') or not plan.get('stop_basis'):
            return None
        if (e or {}).get('status') == 'pass' or any((c[0] or {}).get('status') == 'pass' for c in st['cands']):
            return None
        if not rinfo or rinfo.get('skipped') or not rinfo.get('attempts'):
            return None
        return G.measured_stop(plan, cell, float(cur['prj']['parameters']['vdd']), G.measured_h1(e, rinfo), k)

    def _stop_measured(self, info):
        """End the cell after a measured gain stop: the candidate is booked (its record stays in the candidate table) and
        the cell ends `infeasible` with the measured numbers and what the acceptance would need."""
        st, cur, record = self.st, self.st['cur'], self.st['record']
        e = cur['e']
        st['cand_log'].append({'overrides': cur['over'], 'vdd': cur['prj']['parameters'].get('vdd'), 'status': e.get('status'),
                               'checks': e.get('checks'), 'gain_min': A._valid_loop(e.get('gain')), 'p_center_mw': e.get('p_center_mw'),
                               'tr_pct': e.get('tr_pct'), 'recovered': bool((cur['out'].get('recovery') or {}).get('adopted')),
                               'pvt': _pvt_brief(e), 'reason': (e.get('reason') or '')[:160] or None})
        record['redesign'] = {'candidates': st['cand_log'], 'chosen': None}
        info = dict(info, design={'parameters': copy.deepcopy(cur['prj']['parameters']), 'p_center_mw': e.get('p_center_mw'),
                                  'tr_pct': e.get('tr_pct'), 'status': e.get('status'), 'pvt': _pvt_brief(e)})
        self.ex.log('gain recovery: INFEASIBLE (measured), best H1 loop gain %.3g at %s V, x plan level ratio %.3g x %g = %.3g < %g; '
                    'the cell stops (cell.infeasible_measured_ratio overrides)' % (info['g_measured'], info['vdd_measured'],
                                                                                   info['level_ratio'], info['threshold'],
                                                                                   info['g_pred_best'] * info['threshold'], info['gain_required']))
        return self._stop_infeasible(info, quiet=True)

    def _pvt_due(self, e):
        """The design changed (recovery) and its PVT points are not measured yet."""
        from . import pvtdesign as P
        return (bool(e) and e.get('status') != 'failed' and P.enabled(self.st['cell'], self.st['opts']['gain']) and not P.valid(e)
                and not self._pvt_stopped(e))

    def _s_alternatives(self, pick=None):
        """Book the finished base candidate; start the next one (no-start: higher supplies; recipe base_candidates) or
        choose the best of them."""
        st, cell, keep = self.st, self.st['cell'], self.st['keep']
        cur = st['cur']
        if st['stage'] != 'candidate' or cur is None or cur.get('booked'):
            raise StepRefused('alternatives books a finished base candidate; none is open')
        e, prj, cds, out = cur['e'], cur['prj'], cur['cds'], cur['out']
        i, over = cur['i'], cur['over']
        cur['booked'] = True
        st['cands'].append((e, prj, cds, out))
        st['cand_over'].append(over)
        vdds, why = A._supply_candidates(st['vdd_up'], out.get('presize'), A._no_start(e), self._pvt_cap(e),
                                         plan_order=(cell.get('_vdd_plan') or {}).get('order')) \
            if i == 0 and st['vdd_up'] and not st['startup_inserted'] and e['status'] != 'pass' else ([], None)
        if vdds:
            # no-start, or a presize power/startup conflict: the PDK's higher core supplies, ordered by the presize
            # estimate of their minimum power when it has one (vco_studio/autodesign/oscpower.py)
            st['startup_inserted'] = True
            ups = [_supply_over(v, cell) for v in vdds]
            ups = [u for u in ups if u not in st['variants_in']]
            st['variants_in'][1:1] = ups
            sp = A._startup_summary(out.get('presize')) or {}
            rec_up = {'reason': (e.get('reason') or '')[:160], 'candidates': [u['vdd'] for u in ups]}
            if why == 'supply plan':
                rec_up.update(trigger='no-start' if A._no_start(e) else 'PVT H1 loop gain short' if self._pvt_cap(e) else 'presize power/startup conflict',
                              order=why, plan_order=(cell.get('_vdd_plan') or {}).get('order'))
            if why == 'presize estimate':
                rec_up.update(trigger='no-start' if A._no_start(e) else 'presize power/startup conflict', order=why,
                              estimates=sp.get('vdd_estimates'), template_p_min_accept_mw=sp.get('p_min_accept_mw'))
            st['record']['startup_vdd'] = rec_up
            if why == 'pvt gain':
                rec_up.update(trigger='PVT H1 loop gain short after the gain recovery', limit_v=self._pvt_cap(e))
            self.ex.log('template does not start: higher supply candidates %s' % [u['vdd'] for u in ups] if why not in ('presize estimate', 'pvt gain')
                        else 'template H1 PVT gain short: higher supply candidates %s (<= %s V)' % ([u['vdd'] for u in ups], self._pvt_cap(e)) if why == 'pvt gain'
                        else 'template does not pass (%s): higher supply candidates %s by the presize estimate' % (rec_up['trigger'], [u['vdd'] for u in ups]))
        if e['status'] != 'failed' and (not keep.get('best') or keep.get('partial') or A._better(e, keep['best'])):
            # the complete candidate (2f + loop gain) is checkpointed at once: a later
            # candidate that exhausts the solver cap cannot lose it
            keep.update(best=e, project=copy.deepcopy(prj), codes=copy.deepcopy(cds), partial=False)
            write_json(self.workdir / 'checkpoint.json', keep)
        st['cand_log'].append({'overrides': over, 'vdd': prj['parameters'].get('vdd'), 'status': e['status'], 'checks': e.get('checks'),
                               'gain_min': A._valid_loop(e.get('gain')), 'p_center_mw': e.get('p_center_mw'), 'tr_pct': e.get('tr_pct'),
                               'fom_score_worst': e.get('fom_score_worst'), 'recovered': bool((out['recovery'] or {}).get('adopted')),
                               'reason': (e.get('reason') or '')[:160] or None})
        if (out.get('multistart') or {}).get('chosen'):
            st['cand_log'][-1]['multistart'] = out['multistart']['chosen']
        if cur.get('tag') == 'base-template':
            st['cand_log'][-1]['start'] = 'template (no seed)'
        if _pvt_brief(e):
            st['cand_log'][-1]['pvt'] = _pvt_brief(e)
        if cur.get('pvt_round'):
            st['cand_log'][-1]['pvt_round'] = cur['pvt_round']
        if e['status'] == 'pass' or not st['multi'] or pick is not None:
            return self._pick(pick)
        return self._advance()

    def _pick(self, force=None):
        st, ex, cell, keep, record = self.st, self.ex, self.st['cell'], self.st['keep'], self.st['record']
        cands, gain = st['cands'], st['opts']['gain']
        out_idx = set(st.get('cands_withdrawn') or [])
        live = [j for j in range(len(cands)) if j not in out_idx] or list(range(len(cands)))
        pick = live[0]
        for j in live[1:]:
            if A._better(cands[j][0], cands[pick][0]):
                pick = j
        if force is not None:
            pick = int(force)
            record['pick_forced'] = pick
        ev, project, codes, out = cands[pick]
        recovered = st['recovered']
        if st['multi']:
            record['redesign'] = {'candidates': st['cand_log'], 'chosen': st['cand_over'][pick]}
            recovered = True
            record['gain_recovery'] = out['recovery'] or {'skipped': 'candidate passed without recovery'}
        elif len(cands) > 1:
            # PVT TR rounds of the template: every measured round is a candidate
            record['redesign'] = {'candidates': st['cand_log'], 'chosen': st['cand_over'][pick]}
        st['recovered'] = recovered
        record['presize'] = out['presize']
        if out.get('multistart') is not None:
            record['multistart'] = out['multistart']
        record['bank_pretune'] = out.get('bank_pretune')
        record['two_f'] = out['two_f']
        if out['aux']:
            st['aux_info'].append(out['aux'])
        if out['budget_stopped']:
            record['base_budget_stopped'] = out['budget_stopped']
        knob = X.of('bias', st['rec']).knob(cell, project)
        split = 0.0 if st['opts']['presize'] else 0.5
        ev['variant'] = 'base'
        best, best_project = ev, copy.deepcopy(project)
        keep.update(best=best, project=best_project, codes=codes)
        write_json(self.workdir / 'checkpoint.json', keep)
        from ..kernel.generator import make_graph
        from ..kernel.magnetics import core_type
        ctype = core_type(make_graph(copy.deepcopy(best_project))[0])
        vdd = float(best_project['parameters']['vdd'])
        A._swing(best, ctype, vdd)
        st['stage'] = 'final'
        st['post'] = {'best': best, 'best_project': best_project, 'codes': codes, 'knob': knob, 'split': split,
                      'ctype': ctype, 'vdd': vdd, 'pick': pick}
        if gain and best['status'] != 'failed':
            if 'gain' not in best:            # measured already when the 2f step compared designs
                best['gain'] = A._gain_min(ex, codes, 'base')
            A._gain_check(best, cell)
        return 'chosen_short' if gain and not recovered else 'chosen'

    def _skip_explore(self, why):
        """No variants: the chosen design becomes the cell result (the step still writes the cell record)."""
        self._s_explore(variants=[])
        return 'skipped'

    def _s_explore(self, variants=None):
        st, ex, cell, keep, record = self.st, self.ex, self.st['cell'], self.st['keep'], self.st['record']
        post, rec, aux_info = st['post'], st['rec'], st['aux_info']
        best, best_project, knob, split = post['best'], post['best_project'], post['knob'], post['split']
        if variants is not None:
            variants = [tuple(v) for v in variants]
        else:
            variants = A._gain_variants(knob, best.get('gain'), best.get('swing')) if best['status'] != 'failed' else []
        tried = record['variants'] = [{'variant': best.get('variant', 'base'), 'status': best['status'], 'fom_1m_worst': best.get('fom_1m_worst'), 'gain': best.get('gain'),
                                       'swing': best.get('swing'), 'p_max_mw': best.get('p_max_mw')}]
        base_project = copy.deepcopy(best_project)
        best_eval_base = best
        prev_2f = X.harmonic(rec).warm_start(best)
        from . import flowopts as O
        # flow options of the variants (T6 2026-12-24): a variant with its own power target keeps it through its 2f
        # step; a variant of a design whose 2f strategy reports it aligned may keep what it inherits
        keep_power = O.on(cell, 'variant_power_keep')
        inherits_2f = O.on(cell, 'variant_2f_quick') and bool(X.harmonic(rec).aligned(record.get('two_f') or {}))
        for variant_name, kind, factor in variants:
            if best['status'] == 'failed' or ex.budget - ex.used < 9:
                break
            trial = copy.deepcopy(base_project)
            p_frac = 1.0
            split_v = split
            if kind == 'L':
                applied = X.bank(trial).resize(trial, 1 / factor)
                if abs(applied - 1) < 0.02:
                    tried.append({'variant': variant_name, 'kind': kind, 'factor': factor, 'status': 'skipped',
                                  'reason': 'bank at the PDK minimum: L cannot rise at the same f0'})
                    continue
                trial['parameters']['L_scale'] = round(trial['parameters']['L_scale'] / applied, 6)
                split_v = 0.0      # keep the chosen L: re-center with C
            elif kind == 'width':
                trial['parameters']['core_width_scale'] = round(float(trial['parameters']['core_width_scale']) * factor, 6)
                if not A._legal(trial):
                    tried.append({'variant': variant_name, 'kind': kind, 'factor': factor, 'status': 'skipped', 'reason': 'core width outside the PDK limits'})
                    continue
            elif kind == 'power':
                p_base = best_eval_base.get('p_center_mw') or best_eval_base.get('p_max_mw') or cell['p_cap_mw']
                p_frac = factor * p_base / cell['p_cap_mw']
            knob.points = []
            kw2f = {}
            if keep_power and p_frac != 1.0:
                kw2f['p_frac'] = p_frac          # the variant's own power target holds through its 2f step
            if inherits_2f:
                kw2f['inherited'] = True
            try:
                ev2, p2, codes2, info2f = self._variant(variant_name, trial, split_v, p_frac, kind != 'L', prev_2f, kw2f)
            except BudgetExhausted as exc:
                if best['status'] != 'pass':
                    raise
                # the design is accepted already and the step only looks for a better one: it is kept, the flow goes on
                names = [v[0] for v in variants]
                record['explore_stopped'] = {'reason': str(exc)[:300], 'not_evaluated': names[names.index(variant_name):]}
                break
            tried.append({'variant': variant_name, 'kind': kind, 'factor': factor, 'status': ev2['status'], 'two_f': info2f if ev2['status'] != 'failed' else None,
                          'fom_1m_worst': ev2.get('fom_1m_worst'), 'gain': ev2.get('gain'), 'swing': ev2.get('swing'),
                          'p_max_mw': ev2.get('p_max_mw')})
            if keep_power and kind == 'power':
                # what the variant is: its power target and what it ended at
                tried[-1].update(p_target_mw=round(p_frac * cell['p_cap_mw'], 6), p_center_mw=ev2.get('p_center_mw'))
            if _pvt_brief(ev2):
                tried[-1]['pvt'] = _pvt_brief(ev2)
            ok, why = A._better_decide(ev2, best)
            tried[-1]['decision'] = A._decision(ok, why, 'variant %s' % variant_name, 'best design so far')
            if ok:
                best, best_project = ev2, copy.deepcopy(p2)
                keep.update(best=best, project=best_project, codes=codes2)
                write_json(self.workdir / 'checkpoint.json', keep)
        post.update(best=best, best_project=best_project)
        ok = [r for r in (keep.get('codes') or {}).values() if A._ok(r)] if keep.get('codes') else []
        # lowest-frequency code (all bank cells on), the usual lowest-gain point; docs/METHODS.md
        lowest = min(ok, key=lambda r: r['metrics']['frequency_hz']) if ok else None
        if lowest is not None and lowest.get('_generated'):
            record['design_summary'] = A.design_summary(lowest['_generated'])
        record['aux_search'] = aux_info
        record['evaluation'] = best
        record['status'] = best['status'] if best else 'failed'
        record['design'] = {'parameters': best_project['parameters'] if best_project else None,
                            'registers': best_project['registers'] if best_project else None,
                            'bias_table': (best_project or {}).get('bias_table')}
        if (best_project or {}).get('tail_r'):
            # the tail-resistor array and its code table (docs/RULES.md Tail resistor array)
            from ..kernel import tailres
            record['design']['tail_r'] = best_project['tail_r']
            record['tail_r'] = tailres.summary(best_project)
        return 'finished'

    def _variant(self, name, trial, split, p_frac, tr_shrink, prev_2f, kw2f):
        """One variant of the explore step, measured like the design it is compared with: (evaluation, project, codes, 2f record)."""
        st, ex, cell = self.st, self.ex, self.st['cell']
        post, rec, gain = st['post'], st['rec'], st['opts']['gain']
        knob, info2f = post['knob'], None
        try:
            ev2, p2, codes2 = A._shape(ex, trial, cell, knob, split, name, p_frac=p_frac, tr_shrink=tr_shrink)
        except A.DesignInvalid as exc:
            ev2, p2, codes2 = {'status': 'failed', 'reason': 'design invalid: ' + str(exc)[:200], 'rows': []}, trial, {}
        ev2['variant'] = name
        if ev2['status'] != 'failed':
            # every candidate runs its structure's 2f step (L, core or power change the 2f network relation)
            ev2, p2, codes2, info2f = A._design_2f(ex, p2, cell, knob, ev2, codes2, rec, name, prev_aux=prev_2f, gain=gain, **kw2f)
            search = X.harmonic(rec).search_record(info2f)
            if search:
                st['aux_info'].append(dict(search, variant=name))
        ev2['variant'] = name
        A._swing(ev2, post['ctype'], post['vdd'])
        if gain and ev2['status'] != 'failed':
            if 'gain' not in ev2:
                ev2['gain'] = A._gain_min(ex, codes2, name)
            A._gain_check(ev2, cell)
        if self._pvt_due(ev2):
            # every compared design carries its own PVT points
            from . import pvtdesign as P
            ev2['pvt'] = P.measure(ex, p2, cell, ev2, codes2, name, tr_target=cell.get('tr_min'))
            A._gain_check(ev2, cell)
        return ev2, p2, codes2, info2f

    # ---------------------------------------------------------------- task steps (spec, select, cell setup, learn)
    def _task_spec(self):
        from ..kernel.spec import validate
        task = self.st['task']
        doc = read_json(Path(task['dir']) / 'task.json')
        spec, warnings = validate(doc['spec'])
        return spec, warnings + list(doc.get('spec_warnings') or [])

    def _s_spec(self):
        """Spec check and realism against the lookup envelope (same PDK, near frequency and power)."""
        from .step_knowledge import spec_judgement
        task = self.st['task']
        spec, warnings = self._task_spec()
        task['spec'] = spec
        task['spec_warnings'] = warnings
        task['spec_judgement'] = spec_judgement(spec, task.get('family'), task.get('variant'))
        return task['spec_judgement'].get('verdict') or 'checked'

    def _s_select(self, family=None, variant=None):
        """Structure: the given family/variant, else the top of the lookup ranking (select.rank)."""
        from ..kernel.catalog import get_variant
        from .select import rank
        task = self.st['task']
        spec = task.get('spec') or self._task_spec()[0]
        f0, tr = _band(spec)
        pn = (spec.get('pn_targets_dbc_hz') or {}).get('1000000')
        ranking = rank(spec['pdk'], f0, float(spec['power_max_mw']), pn)
        task['ranking'] = ranking[:8]
        family = family or task.get('family')
        variant = variant or task.get('variant')
        how = 'given'
        from . import recipes
        if not family:
            usable = [r for r in ranking if r.get('fom_1m_worst') is not None]
            if not usable:
                raise ValueError('no measured lookup ranking for this PDK: give the structure (launch run --task T --family F)')
            # the flow designs a structure that has a design recipe; the ranking itself lists every measured one
            designable = [r for r in usable if recipes.available(r['family'], r['variant'])]
            if not designable:
                recipes.require(usable[0]['family'], usable[0]['variant'])
            family, variant, how = designable[0]['family'], designable[0]['variant'], 'top of the lookup ranking'
        v = get_variant(family, variant)
        recipes.require(family, v['id'])
        task['chosen'] = {'family': family, 'variant': v['id'], 'how': how}
        return 'given' if how == 'given' else 'ranked'

    def _skip_ok_select(self):
        if not (self.st.get('task') or {}).get('family'):
            return 'the task gives no structure (launch run --family F [--variant V])'
        return None

    def _skip_select(self, why):
        """The structure given with the task, without the lookup ranking."""
        from ..kernel.catalog import get_variant
        task = self.st['task']
        if not task.get('spec'):
            task['spec'], task['spec_warnings'] = self._task_spec()
        v = get_variant(task['family'], task.get('variant'))
        task['chosen'] = {'family': task['family'], 'variant': v['id'], 'how': 'given (select skipped)'}
        return 'skipped'

    def _chain(self):
        return (self.st.get('task') or {}).get('chain') or 'design'

    # ---------------------------------------------------------------- A-G chain steps (vco_studio/delivery/chain.py)
    def _s_pdk(self):
        """PDK binding of the chosen structure: model files with hashes, roles, limits, bank switch, supplies, native."""
        chain = optional('delivery.chain')
        if chain is None:
            return self._no_pdk_check()
        return chain.pdk(self)

    def _no_pdk_check(self):
        """Without the delivery chain there is no binding check (the step is skippable: a missing model or native mapping
        shows up in the step that needs it)."""
        self.st['task'].setdefault('chain_state', {})['pdk'] = {
            'verdict': 'skipped', 'output': {'note': NO_CHAIN}, 'diagnosis': ['SKIPPED']}
        return 'skipped'

    def _skip_pdk(self, why):
        chain = optional('delivery.chain')
        if chain is None:
            return self._no_pdk_check()
        chain._set(self, 'pdk', 'skipped', {'note': why}, ['SKIPPED'])
        return 'skipped'

    def _s_regress(self, codes=None, evidence=None, timeout_s=300):
        return _delivery_chain().regress(self, codes=codes, evidence=evidence, timeout_s=timeout_s)

    def _s_calibrate(self, timeout_s=300, max_joint_states=200000):
        return _delivery_chain().calibrate(self, timeout_s=timeout_s, max_joint_states=max_joint_states)

    def _s_converge(self, harmonics=None, tstab_ns=120, timeout_s=300, picks=None):
        return _delivery_chain().converge(self, harmonics=harmonics, tstab_ns=tstab_ns, timeout_s=timeout_s, picks=picks)

    def _s_freeze(self, partial=None):
        return _delivery_chain().freeze(self, partial=partial)

    def _s_schematic(self, timeout_s=1800):
        return _delivery_chain().schematic(self, timeout_s=timeout_s)

    def _s_tb(self, tb_level='auto', codes='ends', offsets=None):
        return _delivery_chain().tb(self, tb_level=tb_level, codes=codes, offsets=offsets)

    def _s_maestro(self, tol_f_rel=0.005, tol_p_rel=0.05, tol_pn_db=1.0, model_check_codes='ends'):
        return _delivery_chain().maestro(self, tol_f_rel=tol_f_rel, tol_p_rel=tol_p_rel, tol_pn_db=tol_pn_db,
                             model_check_codes=model_check_codes)

    def _skip_chain(self, name):
        """A delivery step skipped: its chain function books the skip (the delivery lists the item as missing)."""
        getattr(_delivery_chain(), name)(self, skip=True)
        return 'skipped'

    def _skip_schematic(self, why):
        return self._skip_chain('schematic')

    def _skip_tb(self, why):
        return self._skip_chain('tb')

    def _skip_maestro(self, why):
        return self._skip_chain('maestro')

    def _skip_verify(self, why):
        return self._skip_chain('verify')

    def _skip_learn(self, why):
        self.st['task']['learn'] = {'skipped': why}
        return 'skipped'

    def _s_deliver(self, isf=False, ui=False):
        return _delivery_chain().deliver(self, isf=isf, ui=ui)

    def _s_verify(self, stage='pvt', codes='representative', gain='h1', timeout_s=300, max_runs=1000):
        return _delivery_chain().verify(self, stage=stage, codes=codes, gain=gain, timeout_s=timeout_s, max_runs=max_runs)

    def _s_tool(self, tool=None, argv=None, timeout_s=7200):
        return _delivery_chain().tool(self, tool=tool, argv=argv, timeout_s=timeout_s)

    def _pvt_record(self):
        """autosize.json 'pvt': the rounds (TT TR target, PVT band, H1 gain, actions) and the final targets."""
        from . import pvtdesign as P
        st, cell, record = self.st, self.st['cell'], self.st['record']
        if not P.enabled(cell, st['opts']['gain']):
            record['pvt'] = {'enabled': False}
            return
        ev = record.get('evaluation') or {}
        record['pvt'] = {'enabled': True, 'points': {k: dict(v) for k, v in P.POINTS}, 'gain_min_h1': P.opt(cell, 'pvt_gain_min'),
                         'tr_min_spec': cell.get('tr_min_spec'), 'tr_target_final': cell.get('tr_min'),
                         'tr_target_start': round(float(cell.get('tr_min_spec') or 0) + float(cell.get('tr_margin_start', cell.get('tr_design_margin') or 0)), 6)
                         if cell.get('tr_min_spec') is not None else None,
                         'gain_min_tt': cell.get('gain_min'), 'gain_target_tt': cell.get('gain_target'),
                         'rounds': st.get('pvt_rounds') or [], 'final': P.brief(ev.get('pvt')),
                         'tr_unreachable': st.get('pvt_tr_unreachable') or None, 'tr_ceiling': cell.get('pvt_tr_ceiling'),
                         'round_defects': st.get('pvt_round_defects') or None,
                         'final_points': (ev.get('pvt') or {}).get('points'), 'unchecked': bool(ev.get('pvt_unchecked')),
                         'evidence': str(self.workdir / 'evidence' / 'pvt_points.csv')}
        # the priors the cell started from and what its rounds measured (the values a later write-back of the
        # coefficient tables uses: pvt_shrink = 1 - PVT TR / TT TR, pvt_gain_ratio = H1 / TT lowest-code loop gain)
        from . import flowopts as O
        ap = cell.get('pvt_prior_applied')
        meas = []
        for r in st.get('pvt_rounds') or []:
            tt, pv, ratio = r.get('tt_tr_pct'), r.get('pvt_tr_pct'), r.get('ratio')
            if isinstance(tt, (int, float)) and tt > 0 and isinstance(pv, (int, float)):
                meas.append({'candidate': r.get('candidate'), 'stage': r.get('stage'), 'round': r.get('round'),
                             'pvt_shrink': round(1 - pv / tt, 4), 'pvt_gain_ratio': ratio, 'tt_tr_pct': tt, 'pvt_tr_pct': pv,
                             'band_ok': r.get('band_ok'), 'action': r.get('action')})
        prior = {'option': O.on(cell, 'pvt_prior'), 'used': bool(ap), 'pdk': cell.get('pdk'),
                 'structure': '%s/%s' % (cell.get('family'), cell.get('variant')), 'measured': meas,
                 'relaxed': st.get('pvt_prior_relaxed') or None, 'fallback': st.get('pvt_prior_fallback') or None}
        if ap:
            prior.update({k: ap.get(k) for k in ('pvt_shrink', 'pvt_gain_ratio', 'source', 'tr', 'gain')})
        elif O.on(cell, 'pvt_prior'):
            prior['reason'] = 'no prior for this PDK / structure, or the cell states its own TR margin and gain targets'
        if meas:
            ks = sorted(m['pvt_shrink'] for m in meas)
            rs = sorted(m['pvt_gain_ratio'] for m in meas if isinstance(m.get('pvt_gain_ratio'), (int, float)))
            prior['measured_first'] = {'pvt_shrink': meas[0]['pvt_shrink'], 'pvt_gain_ratio': meas[0].get('pvt_gain_ratio')}
            prior['measured_median'] = {'pvt_shrink': ks[len(ks) // 2], 'pvt_gain_ratio': rs[len(rs) // 2] if rs else None}
        record['pvt']['prior'] = prior

    def _setup_task_cell(self, no_seed=None):
        """The cell of a task: band center, TR, power cap and bits from the spec; the chosen structure; a warm seed
        from the lookup table (as `launch autosize`) unless no_seed."""
        st = self.st
        task = st['task']
        spec = task.get('spec') or self._task_spec()[0]
        if not task.get('chosen'):
            self._s_select()
        f0, tr = _band(spec)
        ch = task['chosen']
        cell = {'pdk': spec['pdk'], 'family': ch['family'], 'variant': ch['variant'], 'f0_hz': f0,
                'p_cap_mw': float(spec['power_max_mw']), 'tr_min': round(tr, 6), 'main_bits': int(spec.get('main_bits') or 4),
                'q_target': float(task.get('q_target') or 20), 'gain_budget': int(task.get('gain_budget', 48))}
        # the PVT band is judged with the spec's own band rule (cover / center_tr, as at freeze)
        cell['band_spec'] = {k: spec.get(k) for k in ('band_mode', 'frequency_band_hz', 'center_hz', 'center_tolerance', 'tr_min_pct')
                             if spec.get(k) is not None}
        from .gainmodel import spec_supply
        fixed = spec_supply(spec, task.get('spec_warnings') or ())['mode'] == 'fixed'
        if spec.get('vdd_v') and fixed:
            cell['params'] = {'vdd': float(spec['vdd_v'])}
        cell['vdd_fixed'] = bool(fixed and spec.get('vdd_v'))
        # cell settings given with the task (`launch run --set cell.<key>=v`, steps.init cell_options): flow options etc.
        cell.update(task.get('cell_options') or {})
        seed = None
        if not (task.get('no_seed') if no_seed is None else no_seed):
            from .select import table_results
            seed = A._warm_seed(table_results(), cell)
        X.activate(cell['family'], cell['variant'], st.get('use'))                        # this run's strategy overrides
        part, ex, log = _setup(cell, self.workdir, task.get('budget', 64), seed, None, task.get('timeout_s', 300), None,
                               True, True, task.get('solver_budget', DEFAULT_TOTAL))
        layout_estimate.attach(part['cell'], part['project'], task.get('layout_estimate'))
        layout_estimate.settle_models(part['cell'], part['project'])
        keep = {k: st[k] for k in ('task', 'mode', 'n', 'history', 'last_failure', 'return_stack', 'skip', 'use') if k in st}
        st.clear()
        st.update(part)
        st.update(keep)
        self.ex, self.log = ex, log

    def _handoff(self):
        """Task: the chosen design as a project file for the delivery chain (flow-add -> flow-sweep/calibrate -> ...)."""
        post = self.st.get('post') or {}
        prj = post.get('best_project') or (self.st.get('keep') or {}).get('project')
        if prj:
            path = self.root / 'chosen_project.json'
            write_json(path, prj)
            self.st['task']['chosen_project'] = str(path)

    def _s_learn(self, lesson=None, apply=False):
        """Evidence digest of the cell, lookup/knowledge-base records (plan; applied only on request through
        the site kb lock command), a lesson as a pending note for the maintainer."""
        from .step_knowledge import learn
        task = self.st['task']
        on_disk = (self.workdir / 'autosize.json').is_file()       # the cell record (found through cell_dir)
        task['learn'] = learn(task['dir'], autosize_record=None if on_disk else self.result, cell_dir=str(self.workdir),
                              lesson=lesson, apply=bool(apply))
        return 'applied' if task['learn'].get('applied') else 'planned'

    # ---------------------------------------------------------------- step judgements (verdict, diagnosis, output)
    # One per step, called by outcome() when the step record is closed. The words and codes are the step's row of the
    # flow table (flowtable.py `verdicts`, `diagnosis`).
    def _o_spec(self):
        task = self.st.get('task') or {}
        j = task.get('spec_judgement') or {}
        diag = ['SPEC_' + str(i.get('name')).upper() + '_' + str(i.get('verdict')).upper() for i in j.get('items') or []
                if i.get('verdict') not in ('ok', None)]
        return j.get('verdict'), diag, {'spec_judgement': j, 'spec_warnings': task.get('spec_warnings')}

    def _o_select(self):
        task = self.st.get('task') or {}
        return 'ranked' if task.get('ranking') else 'given', [], {'chosen': task.get('chosen'), 'ranking': task.get('ranking')}

    def _o_chain(self, name):
        """A step of the chain module (vco_studio/delivery/chain.py: pdk, the delivery steps, tool): what it booked."""
        c = ((self.st.get('task') or {}).get('chain_state') or {}).get(name) or {}
        more = {}
        if c.get('solver_processes') is not None:
            more['solver_processes'] = c['solver_processes']     # flow children: counted from their solver receipts
        return c.get('verdict'), list(c.get('diagnosis') or []), c.get('output') or {}, more

    def _o_learn(self):
        lr = (self.st.get('task') or {}).get('learn') or {}
        return ('skipped' if lr.get('skipped') else 'applied' if lr.get('applied') else 'planned', [],
                {k: lr.get(k) for k in ('digest', 'plan', 'applied', 'results', 'lessons_pending')})

    def _o_seed(self):
        st, record = self.st, self.st.get('record') or {}
        out = {'q': record.get('q'), 'legalized': record.get('legalized'), 'seed': record.get('seed'), 'seed_rejected': record.get('seed_rejected'),
               'power_knob': record.get('power_knob'), 'recipe': record.get('recipe'), 'candidates': st.get('variants_in'), 'start': _params(st.get('project'))}
        models = A.models_record(st.get('project'))
        if models:
            if models['applied'] and record.get('seed'):
                models['seed'] = 'the readings of the seed (lookup table) were taken without them'
            if layout_estimate.holds_contacts(st.get('cell')):
                models['why'] = 'the elements of the layout context hold the contacts against the gate already'
            out['pre_layout_models'] = models
        return 'legal', ['SEED_REJECTED'] if record.get('seed_rejected') else [], out

    def _o_bank(self):
        cur = self.st.get('cur') or {}
        diag = []
        b = (cur.get('out') or {}).get('bank_pretune')
        if not b:
            verdict = 'skipped'
        else:
            m = b.get('meets') or {}
            verdict = 'meets' if m and all(m.values()) else ('error' if b.get('error') else 'short')
            diag += ['BANK_C_RATIO_SHORT'] if m and not m.get('c_ratio') else []
            diag += ['BANK_Q_NOT_FLAT'] if m and not m.get('q_flat') else []
        return verdict, diag, {'bank_pretune': b, 'parameters': _params(cur.get('prj'))}

    def _o_presize(self):
        st, cur, record = self.st, self.st.get('cur') or {}, self.st.get('record') or {}
        diag = []
        steps = (cur.get('out') or {}).get('presize')
        last = A._presize_state(steps) if isinstance(steps, list) else None
        stopped = [x['stopped'] for x in steps or [] if isinstance(steps, list) and 'stopped' in x]
        if not isinstance(steps, list):
            verdict = 'error' if steps else 'skipped'
        elif last is None:
            verdict = 'no_scan'
            diag.append('SCAN_FAILED')
        else:
            verdict = 'margin_ok' if (last.get('margin_governing') or 0) >= 2.0 else 'margin_low'
            if (last.get('margin_governing') or 0) < 2.0:
                diag.append('MARGIN_LOW')
            if last.get('tr_pct') is not None and last['tr_pct'] < 100 * st['cell'].get('tr_min', 0.3):
                diag.append('TR_SHORT')
        out = {'scan_state': last, 'stopped': stopped, 'parameters': _params(cur.get('prj'))}
        sp = A._startup_summary(steps)
        if sp and sp.get('conflict'):
            diag.append('POWER_STARTUP_CONFLICT')
            out['startup_power'] = {k: sp.get(k) for k in ('regime', 'vdd', 'p_min_start_mw', 'p_min_accept_mw', 'p_cap_mw',
                                                           'rp_needed_ohm', 'vdd_estimates', 'vdd_best')}
        if (cur.get('out') or {}).get('infeasible'):
            verdict = 'infeasible'
            diag.append('INFEASIBLE_POWER')
            out['infeasible'] = cur['out']['infeasible']
            if record.get('diagnosis'):
                out['diagnosis'] = record['diagnosis']
        return verdict, diag, out

    def _o_shape(self, name):
        """The three phases of a base design (realize, equalize, codes): the phase's own verdict, then what the
        evaluation says once there is one."""
        cur = self.st.get('cur') or {}
        e = cur.get('e')
        out, diag, verdict = {}, [], None
        sh = cur.get('shape') or {}
        if name == 'realize':
            mid = sh.get('mid') if sh else None
            if e is not None and not sh.get('done'):
                verdict = e.get('status')          # composite run without phase records (mocked shape)
            elif mid is None:
                verdict = 'failed'
            else:
                verdict = 'oscillating' if A._ok(mid) else ('no_start' if mid.get('failure_class') in A.NO_START else 'failed')
                out['mid'] = {'f_hz': ((mid.get('metrics') or {}).get('frequency_hz')), 'p_mw': ((mid.get('metrics') or {}).get('power_mw')),
                              'failure_class': mid.get('failure_class'), 'error': (mid.get('error') or '')[:160] or None}
            if verdict == 'no_start':
                diag.append('NO_START')
        elif name == 'equalize':
            eq = sh.get('eq')
            verdict = 'table' if eq and eq.get('points') else ('skipped' if eq else 'none')
            out['equalize'] = eq
        else:
            verdict = (e or {}).get('status')
        if e is not None:
            out['evaluation'] = _ev_brief(e)
            out['results'] = _result_paths(cur.get('cds'))
            verdict = verdict if name != 'codes' else e.get('status')
            if e.get('status') == 'failed' and A._no_start(e):
                diag.append('NO_START')
            for k, v in (e.get('checks') or {}).items():
                if not v:
                    diag.append(T.CHECK_CODES.get(k, k.upper()))
            if e.get('budget_stopped'):
                diag.append('BUDGET_STOPPED')
        out['parameters'] = _params(sh.get('project') or cur.get('prj'))
        return verdict, diag, out

    def _o_realize(self):
        return self._o_shape('realize')

    def _o_equalize(self):
        return self._o_shape('equalize')

    def _o_codes(self):
        return self._o_shape('codes')

    def _o_multistart(self):
        cur = self.st.get('cur') or {}
        diag = []
        ms = (cur.get('out') or {}).get('multistart') or {}
        if ms.get('skipped'):
            verdict = 'skipped'
        elif ms.get('agree'):
            verdict = 'agree'
        else:
            verdict = 'main_kept' if ms.get('chosen') == 'main' else 'alternative_adopted'
            diag.append('PATH_DEPENDENT')
        if ms.get('budget_stopped'):
            diag.append('BUDGET_STOPPED')
        out = {'multistart': {k: ms.get(k) for k in ('chosen', 'agree', 'starts', 'evaluated', 'main_evaluation', 'dropped', 'solver_runs', 'solver_processes')},
               'evaluation': _ev_brief(cur.get('e'))}
        return verdict, diag, out

    def _o_twof(self):
        st, cur = self.st, self.st.get('cur') or {}
        tf = (cur.get('out') or {}).get('two_f') or {}
        changed = cur.get('two_f_changed')
        s2f = _strategy_2f(st, tf)
        verdict = 'skipped' if tf.get('skipped') else ('not_applicable' if not s2f.applies else
                                                        ('adopted' if (changed if changed is not None else s2f.adopted(tf)) else 'not_adopted'))
        # who decided and on which numbers: every adoption decision of the step (autosize._better_decide), the PVT
        # re-check of a changed design (flow option checks_first) last
        out = {'two_f': _brief_2f(tf), 'decisions': _decisions_2f(tf, s2f), 'aligned': s2f.aligned(tf), 'evaluation': _ev_brief(cur.get('e'))}
        return verdict, [], out

    def _o_gain(self):
        st, cur = self.st, self.st.get('cur') or {}
        e = cur.get('e')
        diag = []
        g = (e or {}).get('gain') or {}
        v = A._valid_loop(g)
        verdict = 'unchecked' if v is None else ('pass' if (e.get('checks') or {}).get('gain') else 'short')
        if verdict != 'pass':
            diag.append('GAIN_LOW' if v is not None else 'GAIN_UNCHECKED')
        out = {'gain_min': v, 'per_code': g.get('per_code'), 'evaluation': _ev_brief(e), 'next_recover': st.get('next') == 'recover'}
        return verdict, diag, out

    def _o_pvt(self):
        from . import pvtdesign as P
        st = self.st
        cur, post = st.get('cur') or {}, st.get('post') or {}
        diag = []
        ev = cur.get('e') if st.get('stage') == 'candidate' else post.get('best')
        rounds = st.get('pvt_rounds') or []
        last = rounds[-1] if rounds else {}
        if st.get('stage') == 'candidate' and cur.get('e') is None and last.get('action') == 'tr_raise':
            verdict = 'redesign'
            diag += ['PVT_BAND_SHORT', 'PVT_TR_RAISED']
        elif ev and ev.get('pvt_skipped'):
            verdict = 'skipped'
        elif self._pvt_stopped(ev) and not P.valid(ev):
            verdict = 'budget_stopped'
            diag.append('PVT_BUDGET_STOPPED')
        elif not P.valid(ev):
            verdict = 'unchecked'
        else:
            pv = ev['pvt']
            ok_b, ok_g = (pv.get('band') or {}).get('ok'), pv.get('gain_ok')
            verdict = 'pass' if ok_b and ok_g else ('band_short' if ok_g else ('gain_short' if ok_b else 'band_gain_short'))
            if not ok_b:
                diag.append('PVT_BAND_SHORT')
            if not ok_g:
                diag.append('PVT_GAIN_LOW')
            if last.get('action') in ('tr_at_cap', 'rounds_exhausted', 'edge_missing', 'tr_unreachable'):
                diag.append('PVT_TR_' + last['action'].upper())
            if last.get('defect'):
                diag.append('PVT_ROUND_DEGENERATE')
        out = {'pvt': (P.brief((ev or {}).get('pvt')) if P.valid(ev) else None), 'round': last,
               'points': ((ev or {}).get('pvt') or {}).get('points') if P.valid(ev) else None,
               'targets': {k: st['cell'].get(k) for k in ('tr_min', 'tr_min_spec', 'gain_min', 'gain_target')},
               'evaluation': _ev_brief(ev), 'next': st.get('next')}
        return verdict, diag, out

    def _o_recover(self):
        st = self.st
        cur, post, record = st.get('cur') or {}, st.get('post') or {}, st.get('record') or {}
        diag = []
        r = (cur.get('out') or {}).get('recovery') if st.get('stage') == 'candidate' else record.get('gain_recovery')
        verdict = 'skipped' if not r or r.get('skipped') else ('adopted' if r.get('adopted') else 'not_adopted')
        out = {'recovery': {k: r.get(k) for k in ('entry', 'skipped', 'adopted', 'stopped', 'sims_used', 'tr_scan_offset')} if r else None,
               'attempts': [{k: a.get(k) for k in ('kind', 'factor', 'status', 'gain_min', 'tr_pct', 'reason', 'adopted', 'decision')} for a in (r or {}).get('attempts', [])],
               'two_f': _brief_2f((r or {}).get('two_f') or {}) or None,
               'evaluation': _ev_brief(cur.get('e') if st.get('stage') == 'candidate' else post.get('best'))}
        if (cur.get('out') or {}).get('infeasible') and st.get('stage') == 'candidate':
            # measured gain stop (gainmodel.measured_stop): the cell ends infeasible with what the acceptance needs
            verdict = 'infeasible'
            diag.append('INFEASIBLE_GAIN_MEASURED')
            out['infeasible'] = cur['out']['infeasible']
            if record.get('diagnosis'):
                out['diagnosis'] = record['diagnosis']
        return verdict, diag, out

    def _o_alternatives(self):
        st = self.st
        cur, post, record = st.get('cur') or {}, st.get('post') or {}, st.get('record') or {}
        verdict = 'chosen' if st.get('stage') == 'final' else 'next_candidate'
        out = {'candidates': st.get('cand_log'), 'next_candidate': {'tag': cur.get('tag'), 'overrides': cur.get('over')} if st.get('stage') == 'candidate' else None,
               'chosen': _ev_brief(post.get('best')) if post else None, 'startup_vdd': record.get('startup_vdd')}
        return verdict, [], out

    def _o_explore(self):
        record = self.st.get('record') or {}
        diag = []
        out = {'variants': [{k: v.get(k) for k in ('variant', 'kind', 'factor', 'status', 'fom_1m_worst', 'reason', 'decision')} for v in record.get('variants') or []],
               'evaluation': _ev_brief(record.get('evaluation')), 'design': record.get('design')}
        if record.get('explore_stopped'):
            out['stopped'] = record['explore_stopped']
            diag.append('BUDGET_STOPPED')
        if record.get('diagnosis'):
            out['diagnosis'] = record['diagnosis']
            diag.append('CELL_' + str(record['diagnosis'].get('primary') or 'failed').upper())
        return record.get('status'), diag, out

    # ---------------------------------------------------------------- end of the flow
    def _budget_exhausted(self, exc):
        self.st['record']['budget_exhausted'] = True
        self._record_kept(str(exc))

    def _record_kept(self, note):
        """The kept design (checkpoint) becomes the cell's record: an early end (budget, loop guard)."""
        st, ex, cell, keep, record = self.st, self.ex, self.st['cell'], self.st['keep'], self.st['record']
        gain = st['opts']['gain']
        record['note'] = note
        if keep.get('best'):
            kb = keep['best']
            if gain and kb.get('status') != 'failed' and 'gain' not in (kb.get('checks') or {}):
                try:
                    kb['gain'] = A._gain_min(ex, keep.get('codes') or {}, 'final')
                except SolverInterrupted:
                    raise
                except Exception as e2:  # noqa: BLE001
                    kb['gain'] = {'error': str(e2)[:200]}
                A._gain_check(kb, cell)
            record['evaluation'] = kb
            record['status'] = kb['status']
            record['design'] = {'parameters': keep['project']['parameters'], 'registers': keep['project']['registers'],
                                'bias_table': keep['project'].get('bias_table')}
            if keep['project'].get('tail_r'):
                from ..kernel import tailres
                record['design']['tail_r'] = keep['project']['tail_r']
                record['tail_r'] = tailres.summary(keep['project'])
            ok = [r for r in (keep.get('codes') or {}).values() if A._ok(r) and r.get('_generated')]
            if ok:
                try:
                    record['design_summary'] = A.design_summary(min(ok, key=lambda r: r['metrics']['frequency_hz'])['_generated'])
                except (OSError, ValueError, KeyError):
                    pass
        record.setdefault('evaluation', None)

    def _finalize(self):
        """The end of autosize(): acceptance of the evaluation, solver usage, autosize.json, AHDL cache cleanup."""
        st, ex, cell, record = self.st, self.ex, self.st['cell'], self.st['record']
        if record.get('evaluation') is not None:
            A._gain_check(record['evaluation'], cell)
            from . import pvtdesign as P
            ev = record['evaluation']
            if P.enabled(cell, st['opts']['gain']) and ev.get('status') != 'failed' and 'checks' in ev and not P.valid(ev):
                # fail closed: with PVT design points on, a final design without its own points is not accepted
                ev['checks']['pvt_band'] = False
                ev['pvt_unchecked'] = True
                ev['status'] = 'constraint_fail'
            record['status'] = ev['status']
        self._pvt_record()
        # the supply: fixed by the spec or selected by the design, with the supply plan (docs/RULES.md Supply)
        from . import gainmodel as G
        final = (record.get('design') or {}) if isinstance(record.get('design'), dict) else {}
        record['vdd'] = G.vdd_record(cell, final or self._current_project() or st.get('project'), st.get('vdd_plan'))
        if st.get('vdd_plan'):
            record['vdd_plan'] = st['vdd_plan']
        if record.get('vdd_fixed_dropped'):
            record['vdd']['dropped_candidates'] = record['vdd_fixed_dropped']
        ex.solver_budget.hb_limit(ex.budget)
        record['solver_usage'] = ex.solver_budget.snapshot()
        if record['solver_usage']['denied']: record['budget_exhausted'] = True
        record['retained_results'] = [row['result'] for row in (record.get('evaluation') or {}).get('rows', [])]
        record['sims_used'] = ex.used
        record['loopgain_runs'] = ex.lg_used
        if getattr(ex, 'ladder_refused', None):
            # no-start ladder steps refused by the TR guard (docs/RULES.md Realize no-start ladder)
            record['ladder_refused'] = ex.ladder_refused
        record['cm_runs'] = {'cm_tables': getattr(ex, 'cm_used', 0), 'cm_trial_tables': getattr(ex, 'cm_trials', 0), 'cmr_designs': getattr(ex, 'cmr_used', 0)}
        record['history'] = ex.history
        record['elapsed_s'] = time.time() - record['started']
        # readable diagnosis of a cell that does not pass: <workdir>/diagnosis.json, its brief in the record
        try:
            from . import diagnosis as D
            d = D.diagnose(record, self.workdir)
            D.write(self.workdir, d)
            record['diagnosis'] = D.brief(d)
            if record['diagnosis'] is None:
                record.pop('diagnosis')
        except Exception as exc:  # noqa: BLE001 - a diagnosis never changes the design outcome
            record['diagnosis'] = {'error': str(exc)[:200]}
        from .recipes import record_provenance
        write_json(self.workdir / 'autosize.json', record_provenance(record, (record.get('cell') or {}).get('family')
                                                                        or (record.get('project') or {}).get('family')))
        # disk hygiene for the whole cell: AHDL compile caches of every sub-run (HB, loop gain, tank scan, CM test) are
        # rebuilt on demand and are not evidence (20-60 MB per sub-run was left under loopgain/cmtest/scan)
        for cache in list(Path(self.workdir).rglob('*.ahdlSimDB')):
            shutil.rmtree(cache, ignore_errors=True)
        return record


def _chain_judgement(name):
    def judge(self):
        return self._o_chain(name)
    judge.__doc__ = 'The judgement of the chain step %s (what vco_studio/delivery/chain.py booked for it).' % name
    return judge


for _n in ('pdk',) + DELIVERY_STEPS + EXTRA_STEPS:
    setattr(CellFlow, '_o_' + _n, _chain_judgement(_n))


def _setup(cell, workdir, budget=64, seed=None, log=None, timeout_s=300, lock_command=None, gain=True, presize=True,
           solver_budget=DEFAULT_TOTAL):
    t0 = time.time()
    cell = dict(cell)
    cell.setdefault('tr_min', 0.30)
    if 'tr_min_spec' not in cell:
        # design-stage TR target 5 percentage points above the spec (e.g. spec 30 % -> design
        # target 35 %), so a design that passes here also passes the strict TR >= spec check at freeze (a design just
        # below the spec TR would pass here and be refused at freeze). tr_design_margin is absolute (fraction of the band center).
        margin_given = cell.get('tr_design_margin') is not None
        m = float(cell.get('tr_design_margin', 0.05))
        cell['tr_min_spec'], cell['tr_design_margin'] = cell['tr_min'], m
        cell['tr_margin_start'] = m          # the PVT design points may raise the TT target later (tr_design_margin)
        cell['tr_min'] = round(float(cell['tr_min']) + m, 6)
        # flow option pvt_prior (vco_studio/autodesign/flowopts.py): with PVT design points the first round starts at the TT TR
        # target and the TT gain targets the structure's priors give (pvtdesign.apply_prior), instead of spec + 5 points
        # and the TT defaults that the first measured round then corrects by a whole redesign. A cell that states its
        # own margin or gain targets keeps them; without a prior for the PDK / structure nothing changes
        from . import flowopts as O, pvtdesign as P0
        if O.on(cell, 'pvt_prior') and P0.enabled(cell, gain):
            P0.apply_prior(cell, tr=not margin_given, gain=cell.get('gain_min') is None and cell.get('gain_target') is None)
    cell.setdefault('q_target', 20.0)
    cell.setdefault('main_bits', 4)
    # capacitor kind of a NEW design (default): every array MOM, fixed caps / DECAP as before; a stored
    # cell without the key (resumed design, lookup record) does not pass here and keeps its MIM banks (autosize._project)
    if cell.get('capacitor') is None:
        from ..kernel.fabrication import DESIGN_CAPACITOR
        cell['capacitor'] = dict(DESIGN_CAPACITOR)
    from ..kernel.fabrication import DESIGN_DECAP
    if cell.get('decap') is None and DESIGN_DECAP:
        # VDD-VSS DECAP of a new design: MOM, 10 pF in total
        cell['decap'] = dict(DESIGN_DECAP)
    cell.setdefault('f_tol', 0.15)      # band-center tolerance; a task may ask for less
    cell.setdefault('p_tol', 0.10)      # power acceptance: band-center code <= cap x 1.10 (docs/RULES.md Power)
    # HB+hbnoise run time grows as the frequency falls (more periods to the 10 kHz offset, longer tstab): the per-run
    # limit scales with 10 GHz / f0, at least the given value, at most 900 s
    # (and with the structure's recipe hb.timeout_scale for circuits whose tstab is slow per ns)
    timeout_s = A.hb_timeout(cell['family'], cell['variant'], cell['f0_hz'], timeout_s)
    Path(workdir).mkdir(parents=True, exist_ok=True)
    log = log or _file_log(workdir)
    try:
        rec0 = A._recipe(cell['family'], cell['variant'])
        n_cand = 1 + len(X.candidates(rec0).overrides(rec0))
    except (ValueError, KeyError, OSError):
        n_cand = 1
    # the cell's total solver-process cap covers every base candidate with its gain recovery (otherwise the template
    # candidate can use up the cap and the later candidates never run)
    # PVT TR redesign rounds rerun a candidate's base flow: each gets the same allowance
    from . import pvtdesign as P
    if P.enabled(cell, gain):
        n_cand += int(P.opt(cell, 'pvt_tr_rounds'))
    total_cap = int(solver_budget) * n_cand if isinstance(solver_budget, int) and n_cand > 1 else solver_budget
    ex = A.Executor(workdir, budget, timeout_s=timeout_s, log=log, lock_command=lock_command, solver_budget=total_cap)
    ex.cell = cell
    project = A._project(cell, (seed or {}).get('parameters'), (seed or {}).get('registers'))
    if cell.get('params'):
        project['parameters'].update(cell['params'])     # task-fixed parameters (e.g. VDD, winding ratio)
    _supply_setup(cell, project, seed)
    record = {'schema': 'vco.autosize.v2', 'cell': cell, 'seed': (seed or {}).get('source'), 'status': 'failed',
              'started': t0}
    from . import flowopts
    record['flow_options'] = flowopts.record(cell)      # the flow options the cell runs with (vco_studio/autodesign/flowopts.py)
    st = {'cell': cell, 'record': record, 'keep': {}, 'project': project, 'stage': 'setup', 'next': 'seed',
          'opts': {'budget': int(budget), 'seed': seed, 'timeout_s': timeout_s, 'lock_command': lock_command,
                   'gain': bool(gain), 'presize': bool(presize), 'solver_budget': solver_budget, 'total_cap': total_cap},
          'cur': None, 'post': None, 'done': False, 'n': 0}
    return st, ex, log


# ------------------------------------------------------------------------------------------ helpers
# the caller a called step returns to when the state has no return frame for it (entered by hand; a state written before
# the return stack that carries no return address): the scope's own
_DEFAULT_FRAME = {'candidate': {'step': 'gain', 'resume': 'post_base'}, 'final': {'step': 'recover', 'resume': 'final'}}
# states written before the flow table kept one return address of the pvt step (`pvt_return`)
_LEGACY_RETURN = {'review': {'step': 'gain', 'resume': 'review'}, 'post_base': {'step': 'gain', 'resume': 'post_base'},
                  'alternatives': {'step': 'recover', 'resume': 'candidate'}, 'explore': {'step': 'recover', 'resume': 'final'}}


def _migrate(st):
    """A state written before the flow table (2026-12-24): its one-shot return address of the pvt step becomes a frame
    of the return stack; `after_cell` is the chain's now (flow table CHAINS). In place."""
    ret = st.pop('pvt_return', None)
    frames = st.setdefault('return_stack', [])
    if ret in _LEGACY_RETURN and not frames and st.get('next') == 'pvt':
        frames.append(dict(_LEGACY_RETURN[ret], called='pvt'))
    st.pop('after_cell', None)
    return st


def _supply_setup(cell, project, seed=None):
    """VDD as a requirement or a design variable (docs/RULES.md Supply). cell['vdd_fixed']: given by the command / task
    (a fixed --vdd / --param vdd / spec vdd_v), else False (the design chooses). Free: the binding's design levels
    (vdd_design) become cell['vdd_levels'] and the PVT supply limit their maximum; a warm seed's supply is only a start.
    Every new design cell runs its bank logic at the binding's level (vdd_design.bank_logic_v), decoupled from the core VDD."""
    from . import gainmodel as G
    cell.setdefault('vdd_fixed', False)
    if cell.get('gain_unified', True) is False:
        return                       # the earlier flow (regression fingerprints): PDK higher supplies only
    d = G.vdd_design(project)
    if d and d.get('bank_logic_v') and project['parameters'].get('vdd_bank') in (None, '', 0, 0.0):
        project['parameters']['vdd_bank'] = float(d['bank_logic_v'])
    if d and d.get('bank_logic_v'):
        # its own supply net VDDB / port / testbench source VDDB_SRC even when the level equals VDD
        project['parameters']['bank_supply_separate'] = 1
    if cell['vdd_fixed']:
        cell.pop('vdd_levels', None)
        # the PVT supply raise stops at the binding's vdd_raise_max, else vdd_max (pdkreg.supply raise_max; a binding at the
        # default 1.1 V records nothing new)
        from . import pvtdesign as P
        from ..kernel.pdkreg import supply
        try:
            from ..kernel.generator import resolve_project
            rmax = supply(resolve_project(copy.deepcopy(project)).get('binding') or {})['raise_max']
        except Exception:  # noqa: BLE001 - no binding: keep the default
            rmax = None
        if rmax and cell.get('pvt_vdd_max') is None and abs(float(rmax) - float(P.DEFAULTS['pvt_vdd_max'])) > 1e-9:
            cell['pvt_vdd_max'] = float(rmax)
        return
    levels = G.vdd_levels(project)
    if levels:
        cell['vdd_levels'] = levels
        cell.setdefault('pvt_vdd_max', max(levels))


def _supply_up(project, cell):
    """Supply alternatives before the supply plan: none when VDD is fixed; the design levels above the start when VDD
    is free and the binding has levels; else the PDK's higher supplies (binding vdd_nominal / vdd_max)."""
    if cell.get('vdd_fixed'):
        return []
    v0 = float(project['parameters']['vdd'])
    levels = cell.get('vdd_levels')
    if levels:
        # the nearest levels above the start, at most vdd_alternatives (default 2): each is a whole base candidate
        return [v for v in levels if v > v0 + 1e-9][:int(cell.get('vdd_alternatives', 2))]
    return A._higher_vdds(project)


def _supply_over(v, cell):
    """Candidate overrides of a supply alternative: the VDD and, from the supply plan, the core total width (m)."""
    plan = cell.get('_vdd_plan') or {}
    row = next((r for r in plan.get('levels') or [] if r.get('vdd') == v), None)
    if row and row.get('u_target'):
        return {'vdd': v, 'core_total_scale': round(float(plan.get('u_ref', 1.0)) * row['u_target'], 4)}
    return {'vdd': v}


def _file_log(workdir):
    def log(msg, _f=Path(workdir) / 'progress.log'):
        with open(_f, 'a') as fh:
            fh.write(time.strftime('%H:%M:%S ') + msg + '\n')
    return log


def _band(spec):
    """Band center and TR (fraction) of a validated spec."""
    if spec.get('frequency_band_hz'):
        lo, hi = (float(x) for x in spec['frequency_band_hz'])
        f0 = (lo + hi) / 2
        return f0, (hi - lo) / f0
    return float(spec['center_hz']), float(spec['tr_min_pct']) / 100


def read_state(root):
    p = Path(root) / 'state.json'
    if not p.is_file():
        raise FileNotFoundError('no design state at %s (start with `launch run --task T` or `launch step run seed`)' % p)
    return json.loads(p.read_text(encoding='utf-8'))


def _clean(x):
    if isinstance(x, float) and not math.isfinite(x):
        return None
    if isinstance(x, dict):
        return {str(k): _clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_clean(v) for v in x]
    if isinstance(x, (set, Path)):
        return str(x)
    if isinstance(x, A.PowerKnob):
        return {'kind': x.kind, 'points': x.points}
    return x


def _params(prj):
    if not prj:
        return None
    p = prj.get('parameters') or {}
    return {k: p.get(k) for k in ('vdd', 'vdc', 'L_scale', 'bank_cap_scale', 'aux_cap_scale', 'core_width_scale', 'bank_switch_scale',
                                  'bank_bias_r_scale', 'loss_scale') if k in p}


def _fmt(x):
    return ('%.4g' % x) if isinstance(x, (int, float)) else str(x)


def _pvt_brief(e):
    from . import pvtdesign as P
    return P.brief((e or {}).get('pvt')) if P.valid(e) else None


def _ev_brief(e):
    if not e:
        return None
    return {k: e.get(k) for k in ('status', 'reason', 'failure_class', 'checks', 'center_hz', 'tr_pct', 'p_center_mw', 'pn_1m_worst',
                                  'fom_1m_worst', 'fom_score_worst', 'variant', 'gain_shortfall', 'budget_stopped', 'pre_layout',
                                  'layout_estimate', 'pre_layout_models') if e.get(k) is not None} | (
        {'gain_min': A._valid_loop(e.get('gain'))} if e.get('gain') is not None else {}) | (
        {'pvt': _pvt_brief(e)} if _pvt_brief(e) else {})


def _result_paths(cds):
    if not cds:
        return None
    return {str(c): (str(Path(r['path']) / 'result.json') if r.get('path') else r.get('error')) for c, r in cds.items() if isinstance(r, dict)}


def outcome(flow, name):
    """Verdict, diagnosis codes and the output summary of a step. The judgement is the step's own: its `_o_<step>`
    method of the flow (next to its `_s_<step>`), returning (verdict, diagnosis codes, output[, more record fields]);
    the verdict words and diagnosis codes a step can give are declared in its row of the flow table
    (flowtable `verdicts`, `diagnosis`). The engine only dispatches."""
    fn = getattr(flow, '_o_' + name, None)
    if fn is None:
        return {'verdict': None, 'diagnosis': [], 'output': {}}
    res = fn()
    out = {'verdict': res[0], 'diagnosis': list(dict.fromkeys(res[1])), 'output': res[2]}
    if len(res) > 3:
        out.update(res[3])
    return out


def _strategy_2f(st, tf):
    """The 2f strategy a 2f record was made by (its `strategy`, else its step, else the structure's)."""
    name = tf.get('strategy') or tf.get('step')
    if name in X.registered('harmonic_2f'):
        return X.get('harmonic_2f', name)
    return X.harmonic(st.get('rec') or {})


def _decisions_2f(tf, s2f):
    """The adoption decisions recorded in a 2f record, in the order they were taken: the strategy's own, then the PVT
    re-check of a changed design."""
    out = list(s2f.decisions(tf))
    v = tf.get('pvt_recheck')
    if isinstance(v, dict) and v.get('decision'):
        out.append('pvt_recheck: %s' % v['decision'])
    if tf.get('decision'):
        out.append(tf['decision'])
    if tf.get('rejected'):
        out.append('rejected: %s' % tf['rejected'])
    return out


def _brief_2f(tf):
    return {k: (v if not isinstance(v, dict) else {kk: vv for kk, vv in v.items() if not isinstance(vv, (list, dict))})
            for k, v in tf.items()}


# ------------------------------------------------------------------------------------------ entry points
def conduct_cell(cell, workdir, budget=64, seed=None, log=None, timeout_s=300, lock_command=None, gain=True, presize=True,
                 solver_budget=DEFAULT_TOTAL, reload=False, root=None, composite=True, skip=None, use=None, status_dir=None):
    """autosize(): the default policy over the cell steps in this process (executor 'program'). reload=True rebuilds the
    flow from disk before every step (the resumability check of tests/test_steps.py). skip: {step: {by, source, reason}}
    (steps.skip_setting), use: strategy overrides {slot: {...}}; status_dir: keep <status_dir>/status.json
    (vco_studio/autodesign/flowstatus.py)."""
    from . import recipes
    recipes.require(cell['family'], cell.get('variant'))       # no design recipe: nothing is written, no solver starts
    extra = {'return_stack': []}
    if skip:
        bad = [n for n in skip if n not in CELL_STEPS]
        if bad:
            raise StepRefused('step(s) to skip that are not cell steps: %s' % ', '.join(bad))
        extra['skip'] = dict(skip)
    if use:
        extra['use'] = dict(use)
    flow = CellFlow.create(cell, workdir, root=root, budget=budget, seed=seed, log=log, timeout_s=timeout_s,
                           lock_command=lock_command, gain=gain, presize=presize, solver_budget=solver_budget, extra=extra)
    composite = composite and 'equalize' not in (skip or {})
    flow.composite = composite
    tracker = None
    if status_dir:
        from .flowstatus import Tracker
        tracker = Tracker(status_dir, 'autosize', flow)
        tracker.__enter__()
    try:
        while not flow.st.get('done') and flow.st.get('next'):
            flow.tracker = tracker
            rec = flow.run_step(flow.st['next'])
            if rec and rec.get('status') == 'failed':
                break
            if reload and not flow.st.get('done'):
                flow = CellFlow.load(flow.root, log=log)
                flow.composite = composite
                if tracker is not None:
                    tracker.flow = flow
        if flow.result is None:
            raise RuntimeError('design flow ended without a record')
        if tracker is not None and flow.result.get('status') != 'pass':
            # `launch autosize` exits 1 for a cell that does not pass (a failed measurement, contract v1.5)
            tracker.fail('cell status %s' % flow.result.get('status'))
    except BaseException as exc:
        if tracker is not None:
            tracker.__exit__(type(exc), exc, exc.__traceback__)
            tracker = None
        raise
    finally:
        if tracker is not None:
            tracker.__exit__(None, None, None)
    return flow.result
