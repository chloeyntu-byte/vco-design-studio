"""Cell-scoped, cross-process solver admission and accounting.

The environment carries only a ledger path into lock/launch children. The ledger
is locked at admission, before Popen. Every reservation (also failed/interrupted
launches) is charged; no refunds and no dependence on a successful measurement.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import threading
import time

from .common import write_json

ENV = 'VCO_SOLVER_BUDGET'
DEFAULT_TOTAL = 512
HB = {'hb_pn', 'hb_z2', 'hb_phase'}
KINDS = ('hb_pn', 'hb_z2', 'hb_phase', 'dc_ac', 'probe')

class BudgetExhausted(RuntimeError):
    pass

class SolverBudget:
    def __init__(self, path, hb_limit=64, total_limit=DEFAULT_TOTAL):
        self.path = Path(path).resolve()
        if hb_limit < 0 or total_limit < 0:
            raise ValueError('solver budgets must be nonnegative')
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._locked() as data:
            if not data:
                data.update(schema='vco.solver.budget.v1', hb_limit=int(hb_limit), total_limit=int(total_limit),
                            counts={k: 0 for k in KINDS}, reservations=[], denied=0)

    @contextmanager
    def _locked(self):
        with os.fdopen(os.open(str(self.path), os.O_CREAT | os.O_RDWR, 0o600), 'r+') as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                f.seek(0); raw=f.read(); data=json.loads(raw) if raw else {}
                yield data
                f.seek(0); json.dump(data, f, indent=2); f.truncate(); f.flush()
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def snapshot(self):
        with self._locked() as d:
            out = dict(d)
            out['counts'] = dict(d['counts'])
        out['hb_used'] = sum(out['counts'][k] for k in HB)
        out['total'] = sum(out['counts'].values())
        return out

    def hb_limit(self, limit):
        with self._locked() as d: d['hb_limit'] = int(limit)

    def reserve(self, kind, cwd, command):
        if kind not in KINDS: raise ValueError('unknown solver class: '+kind)
        receipt = dict(schema='vco.solver.process.v1', kind=kind, cwd=str(Path(cwd).resolve()),
                       argv=[str(c) for c in command], reserved_epoch=time.time(), ledger=str(self.path))
        denied = False
        with self._locked() as d:
            hb_used=sum(d['counts'][k] for k in HB)
            if sum(d['counts'].values()) >= d['total_limit'] or (kind in HB and hb_used >= d['hb_limit']):
                d['denied'] += 1; denied=True
                receipt.update(state='denied', stop_reason='budget_exhausted')
            else:
                d['counts'][kind] += 1
                receipt.update(state='reserved', reservation=len(d['reservations'])+1)
                d['reservations'].append(dict(receipt))
        write_json(Path(cwd)/'solver-process.json', receipt)
        if denied: raise BudgetExhausted('cell solver budget exhausted (%s)' % kind)
        return receipt

    def settle(self, receipt):
        """Persist terminal state as well as the charge; receipts remain the raw run source."""
        number = receipt.get('reservation')
        if number:
            with self._locked() as d:
                d['reservations'][number - 1].update(receipt)


@contextmanager
def scope(budget):
    old = os.environ.get(ENV)
    os.environ[ENV] = str(budget.path)
    try: yield budget
    finally:
        if old is None: os.environ.pop(ENV, None)
        else: os.environ[ENV] = old

_TLS = threading.local()


def current_path():
    """Ledger path of the calling thread: a worker thread's own scope (thread_scope), else the process environment."""
    return getattr(_TLS, 'path', None) or os.environ.get(ENV)


def current():
    path=current_path()
    return SolverBudget(path) if path else None


@contextmanager
def thread_scope(path):
    """Ledger of a worker thread (parallel solver launches, autosize.Executor.prefetch): the process environment is
    shared by every thread and changes with the main thread's scope(), so a worker keeps its ledger thread-locally."""
    old = getattr(_TLS, 'path', None)
    _TLS.path = str(path) if path else None
    try: yield
    finally: _TLS.path = old


def child_env(path=None, base=None):
    """Environment of a solver child launched from any thread: the ledger is passed explicitly."""
    env = dict(os.environ if base is None else base)
    path = path or current_path()
    if path: env[ENV] = str(path)
    else: env.pop(ENV, None)
    return env


def propagate(fn):
    """fn bound to the caller's ledger, for a function run in another thread."""
    path = current_path()
    def run(*a, **k):
        with thread_scope(path):
            return fn(*a, **k)
    return run

def executor_scope(fn):
    """Also supports direct helper calls outside autosize, sharing the executor ledger."""
    from functools import wraps
    @wraps(fn)
    def wrapped(ex, *args, **kw):
        budget=getattr(ex, 'solver_budget', None)
        if budget is None: return fn(ex, *args, **kw)  # offline test executors
        limit = getattr(ex, 'ledger_hb_limit', None)
        budget.hb_limit(limit() if callable(limit) else ex.budget)
        with scope(budget): return fn(ex, *args, **kw)
    return wrapped
