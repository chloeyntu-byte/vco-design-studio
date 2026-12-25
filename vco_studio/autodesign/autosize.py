"""Template-driven bounded design of one lookup cell (`launch autosize`), the common flow of every structure
(`launch recipe` prints it from the structure recipes; methods in docs/METHODS.md, rules in docs/RULES.md).

  1. Template or warm seed; legal geometry (bank units below the PDK domain become series stacks, the bank switch
     follows its capacitor); magnetic Q at the target; core channel length at the PDK minimum.
  2. Tank scan (_presize, DC/AC, every structure, multi-cores merged by the recipe ic_rule, a split-tank aux tracking
     the main code) at the target power: band, TR (presize_tr_factor x TR_min: 1.05 x the design TR), L/bank by two-point identification, governing
     startup margin; the best scanned state is returned.
  3. Realize the mid code by HB (center f0, band-center power with the power knob; start/no-start bracket; the best
     centered oscillating state is kept).
  4. vdc structures: per-code bias table equalizing the loop gain (_equalize; power is a band-center spec); an end
     code that does not start gets more bias.
  5. Three codes HB+hbnoise; TR repair; re-center.
  6. The structure's 2f step (aux_per_code / ratio / cmr_z11 / none); every adoption ranked with the loop gain.
  7. Loop gain gm*Z21 at every evaluated code, minimum >= 3 (fail closed), design target 4.
  2-7 are the base design. Recipe `base_candidates` (Murphy NMOS, Guo only): a design that does not pass after its
     gain recovery (8) is redone with the next candidate (lower VDD; Guo gate winding x4); the best by the ranking is kept.
  8. Gain recovery (also for a code that does not start): TR-margin and L-up probes (recipe knobs if any) screened by the tank
     scan, the best two verified by HB; a probe may not worsen center/TR/power; own HB pool; 2f on the chosen probe;
     kept if it ranks better.
  9. Variants of an accepted design (excess gain, low swing).
Delivery (all main codes, convergence, freeze) runs in the flow commands. Ranking (_better): status, failed non-gain
constraints, gain shortfall, worst-code four-offset mean FoM (the declared research objective). Factors and thresholds
are bounded search probes, not physical laws. Product acceptance inherits the spec strictly. Every solver run takes the
site sim_lock_command (a user-configured lock wrapper, if any) and is charged to the cell's solver ledger.
"""
from __future__ import annotations

import copy
import fcntl
import re
import json
import math
import os
import shutil
import subprocess
import time
import traceback
from pathlib import Path

from ..kernel.common import ROOT, read_json, write_json
from .coefficients import ANY_PDK, CoefficientTable

def _recipe(family, variant):
    from .recipes import recipe
    return recipe(family, variant)


def uses_vdc_knob(family, variant):
    """Is the structure's power knob the bias voltage (bias strategy current_source, vco_studio/autodesign/strategies.py)? Kept
    for callers outside the design flow; the flow asks the bias strategy."""
    return _recipe(family, variant)['power_knob']['param'] == 'vdc'


from ..kernel.solver_budget import BudgetExhausted, SolverBudget, DEFAULT_TOTAL, executor_scope
from ..measure.tankscan_lab import scan_engine


class InfrastructureError(RuntimeError):
    """The simulator could not be reached (lock wait expired, launch failure) twice in a row: not a design result.
    The cell stops with status 'infrastructure_error' instead of recording a design failure (four
    shared slots held for 15 h by another task turned every run into 'no result.json')."""


class DesignInvalid(ValueError):
    pass


def _launch():
    return str(ROOT / 'launch')


MEASURE_KEY = 'measure-key.json'
_RUNTIME = None


def sim_parallel():
    """Solver runs one cell may have in flight at once: $VCO_SIM_PARALLEL, else site sim_parallel (default 3, the
    simulator slot share of one design); 1 = strictly sequential."""
    v = os.environ.get('VCO_SIM_PARALLEL')
    if v is None:
        from ..kernel import site
        v = site.load().get('sim_parallel', 3)
    try:
        return max(1, int(v))
    except (TypeError, ValueError):
        return 1


class _Runtime:
    """Process-local state of an Executor that is never serialized with the design state (cellflow stores
    Executor.__dict__): the worker pool, the in-flight prefetches and the measurement index."""

    def __init__(self, ex):
        import threading
        self.mutex = threading.RLock()
        self.parallel = sim_parallel()
        self.pool = None
        self.cancel = threading.Event()
        self.pending = {}       # measurement key -> {'future', 'dest', 'label'} (HB runs started ahead)
        self.side = {}          # 'cm:<dir>' / 'lg:<dir>' -> future (CM tables, loop gains started ahead)
        self.excluded = {}      # directory -> count: reservations under it are not charged to ex.used until consumed
        self.index = None       # measurement key -> generated dir of a measured result (lazy, from disk)
        self.tsl = None         # tank-scan cache: scan key hash -> {'codes', 'lo', 'hi', 'label'} (lazy, from disk; _tsl_cache)
        self.designs = None     # sizing digest -> {'design': d###-<label>, 'circuit', 'models'} (measure_entry osc; lazy, from disk)
        if self.parallel > 1:
            from ..kernel.runner import set_parallel
            set_parallel(self.parallel)

    def submit(self, fn, *a, **k):
        from concurrent.futures import ThreadPoolExecutor
        from ..kernel.solver_budget import propagate
        with self.mutex:
            if self.pool is None:
                self.pool = ThreadPoolExecutor(max_workers=self.parallel, thread_name_prefix='vco-sim')
                _register_shutdown(self)
            work = propagate(fn)

            def guarded():
                try:
                    return ('ok', work(*a, **k))
                except BaseException as exc:            # re-raised in the consuming (sequential) call
                    return ('exc', exc)
            return self.pool.submit(guarded)

    def exclude(self, d):
        with self.mutex:
            d = str(Path(d).resolve())
            self.excluded[d] = self.excluded.get(d, 0) + 1

    def include(self, d):
        with self.mutex:
            d = str(Path(d).resolve())
            if self.excluded.get(d, 0) <= 1:
                self.excluded.pop(d, None)
            else:
                self.excluded[d] -= 1


def _register_shutdown(rt):
    """Kill unconsumed prefetches when the process ends (they are never part of a result)."""
    import threading
    hook = getattr(threading, '_register_atexit', None)
    def stop():
        rt.cancel.set()
    if hook:
        try:
            hook(stop)
            return
        except RuntimeError:
            pass
    import atexit
    atexit.register(stop)


def _outcome(fut):
    kind, value = fut.result()
    if kind == 'exc':
        raise value
    return value


def _measure_key(dest, timeout_s):
    """Identity of one HB/hbnoise measurement: the exact solver input (tb.scs, circuit.scs, models.scs), the
    generated project (controls, numerics, bias table) and the timeout. Equal keys are the same Spectre run."""
    import hashlib
    h = hashlib.sha256()
    for name in ('tb.scs', 'circuit.scs', 'models.scs'):
        h.update(name.encode() + b'\0' + (Path(dest) / name).read_bytes() + b'\0')
    project = read_json(Path(dest) / 'project.json')
    if project.get('tail_r'):
        # the tail table enters the netlist only as the code of the generated main code (tb TAIL_CODE): a table that
        # gives the same code is the same solver input (the tail stage's measured codes are reused by its verification)
        from ..kernel import tailres
        try:
            cfg = tailres.config(project)
            main = int(project['registers']['main']['value'])
            project = dict(project, tail_r=dict({k: v for k, v in project['tail_r'].items() if k not in ('table', 'code')},
                                                code=tailres.code_at(cfg, main)))
        except (ValueError, KeyError, TypeError):
            pass
    h.update(json.dumps(project, sort_keys=True, default=str).encode())
    h.update(b'\0timeout=%r' % float(timeout_s))
    return h.hexdigest()


class Executor:
    """Generate + simulate one design point; counts solver runs against a budget.

    Throughput: a measured result is reused for an identical later request (same solver input,
    _measure_key; across steps, candidates and resumed runs of the cell work directory), and requests the sequential
    design code is certain to make next can be started ahead in parallel (prefetch, prefetch_cm, prefetch_gain; at
    most sim_parallel() at once, each under the sim lock). The design code still consumes every result in its own
    order, so decisions, logs, evidence and budget checks are those of the sequential run: ex.used counts a
    prefetched run only when it is consumed.

    With the cell option measure_entry naming `osc` (flowopts.py) a measurement is a point of the OSC_PN / OSC_HB test
    of the measure-layer entry (measure.tb.run_tests) instead of a `launch simulate` child (_measure_entry): every
    request still gets its generated directory d###-<label> (the record of the measured state: project, result, CM
    table, loop gain), but the states of one sizing point are measured on one design directory (the first generated
    one of that sizing) as points with their codes, aux codes and per-code bias, and the result of a point lives in
    the point cache of the entry below that directory (<design>/measure). prefetch() is then one run_tests call per
    design with all its points; the sequential request finds each point in the cache."""

    def __init__(self, workdir, budget, timeout_s=300, lock_command=None, log=None, solver_budget=DEFAULT_TOTAL):
        self.workdir = Path(workdir).resolve()
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.budget = int(budget)
        self.solver_budget = SolverBudget(self.workdir / 'solver-budget.json', budget, solver_budget)
        self._used = 0
        self.timeout_s = timeout_s
        from ..kernel import site
        self.lock_command = lock_command if lock_command is not None else site.load().get('sim_lock_command')
        self.log = log or (lambda *a: None)
        self.history = []
        self.lg_used = 0

    def _rt(self):
        global _RUNTIME
        import weakref
        if _RUNTIME is None:
            _RUNTIME = weakref.WeakKeyDictionary()
        rt = _RUNTIME.get(self)
        if rt is None:
            rt = _RUNTIME[self] = _Runtime(self)
        return rt

    def _in_flight_hb(self, data):
        rt = _RUNTIME.get(self) if _RUNTIME is not None else None
        if rt is None or not rt.excluded:
            return 0
        with rt.mutex:
            roots = [d.rstrip('/') + '/' for d in rt.excluded]
        return sum(1 for r in data.get('reservations') or [] if r.get('kind') in ('hb_pn', 'hb_z2', 'hb_phase')
                   and any((str(r.get('cwd', '')) + '/').startswith(d) for d in roots))

    @property
    def used(self):
        data = self.solver_budget.snapshot()
        return self._used + data['hb_used'] - self._in_flight_hb(data)

    def ledger_hb_limit(self):
        """The HB limit of the cell ledger that matches ex.budget. ex.used leaves out the
        prefetched runs nobody consumed yet (they are charged when measure() takes them, so prefetching never changes
        a decision); the ledger counts every run. A prefetch the sequential code never takes (an end code re-measured
        with a raised bias is another solver input) stays excluded for the rest of the process, so the plain ex.budget
        as ledger limit would be short by those runs (and deny later measurements in the simulate child). The limit is ex.budget + the excluded runs."""
        data = self.solver_budget.snapshot()
        return int(self.budget) + self._in_flight_hb(data)

    @used.setter
    def used(self, value):
        # Synthetic executors may charge without launching a process.
        data = self.solver_budget.snapshot()
        self._used = int(value) - data['hb_used'] + self._in_flight_hb(data)

    def before_run(self):
        data = self.solver_budget.snapshot()
        if data['total'] >= data['total_limit']:
            raise BudgetExhausted('cell total solver-process budget exhausted')

    # ------------------------------------------------------------------ parallel and reuse
    def parallel_ok(self):
        """Prefetching applies to the real solver path only (a test that replaces measure keeps it sequential)."""
        return (getattr(type(self).measure, '_vco_real', False) and self._rt().parallel > 1
                and not os.environ.get('VCO_NO_PREFETCH'))

    def headroom(self, hb_runs, reserve=0, processes=None):
        """True when hb_runs more HB runs (and `processes` solver processes) fit the cell budgets with `reserve`
        to spare, so starting them ahead cannot change which runs the sequential code makes."""
        data = self.solver_budget.snapshot()
        used = self._used + data['hb_used'] - self._in_flight_hb(data)
        if self.budget - used - hb_runs < reserve:
            return False
        if data['hb_used'] + hb_runs + reserve > data['hb_limit']:
            return False
        procs = hb_runs if processes is None else processes
        return data['total_limit'] - data['total'] - procs >= max(reserve, 1)

    def _alloc(self, label):
        n = len(list(self.workdir.glob('d[0-9][0-9][0-9]*'))) + 1
        return self.workdir / ('d%03d-%s' % (n, label))

    def _generate(self, project, label, keep_failed=True):
        from ..kernel.generator import generate
        dest = self._alloc(label)
        try:
            generate(project, dest)
        except (ValueError, FileNotFoundError) as exc:
            if not keep_failed:
                shutil.rmtree(dest, ignore_errors=True)
            raise DesignInvalid(str(exc))
        return dest

    def _index(self):
        rt = self._rt()
        with rt.mutex:
            if rt.index is None:
                rt.index = {}
                for f in sorted(self.workdir.glob('d[0-9][0-9][0-9]*/' + MEASURE_KEY)):
                    try:
                        k = read_json(f)['key']
                        measured = read_json(f.parent / 'sim' / 'result.json').get('status') == 'measured'
                    except (OSError, ValueError, KeyError):
                        continue
                    if measured:
                        rt.index.setdefault(k, str(f.parent))
            return rt.index

    def _reusable(self, key):
        """The generated dir of an earlier measured run with this key, or None."""
        gen = self._index().get(key)
        if not gen:
            return None
        try:
            r = read_json(Path(gen) / 'sim' / 'result.json')
        except (OSError, ValueError):
            return None
        return gen if r.get('status') == 'measured' else None

    def _remember(self, key, dest, result):
        if result.get('status') == 'measured':
            with self._rt().mutex:
                if self._reusable(key) is None:
                    self._index()[key] = str(dest)

    def _solve(self, project, dest, cancel=None):
        """The solver part of one measurement (any thread): returns (result, denied)."""
        out = dest / 'sim'
        if self.lock_command:
            from ..kernel.runner import run_bounded
            from ..kernel.solver_budget import child_env
            cmd = list(self.lock_command) + [_launch(), 'simulate', str(dest), '--output', str(out), '--timeout', str(self.timeout_s)]
            env = child_env(self.solver_budget.path)
            env['PYTHONDONTWRITEBYTECODE'] = '1'
            # bounded: an interrupted campaign terminates the lock holder, which terminates simulate -> spectre
            run_bounded(cmd, dest, self.timeout_s + 7200, dest / 'lock.log', cancel_event=cancel, env=env)
            try:
                result = read_json(out / 'result.json')
            except (OSError, ValueError):
                result = {'status': 'failed', 'error': 'no result.json (lock or launch failure)', 'failure_class': 'infrastructure', 'path': str(out)}
        else:
            from ..kernel.simulator import run
            result = run(dest, out, self.timeout_s, cancel_event=cancel)
        try:
            denied = read_json(out / 'solver-process.json').get('state') == 'denied'
        except (OSError, ValueError):
            denied = False
        return result, denied

    def prefetch(self, requests, reserve=1):
        """Start measurements the sequential code will request next, in parallel: requests = [(project, label,
        noise), ...] (a fourth element: the `condition` of measure()). All or nothing: only when every one fits the
        budgets (headroom); a request already in flight or already measured is skipped. Returns the number started.
        measure() consumes them in its own order."""
        if not requests or not self.parallel_ok():
            return 0
        if not self.headroom(len(requests), reserve):
            return 0
        if any(self._by_entry(r[3] if len(r) > 3 else None) for r in requests):
            return self._prefetch_entry(requests)
        rt = self._rt()
        started = []
        for project, label, noise in (r[:3] for r in requests):
            if not noise:
                project = copy.deepcopy(project)
                project['simulation'] = dict(project.get('simulation') or {}, noise=False)
            try:
                dest = self._generate(project, label, keep_failed=False)
            except DesignInvalid:
                continue            # the sequential request raises it itself
            key = _measure_key(dest, self.timeout_s)
            if key in rt.pending or self._reusable(key):
                shutil.rmtree(dest, ignore_errors=True)
                continue
            write_json(dest / MEASURE_KEY, {'key': key, 'label': label, 'prefetched': True})
            rt.exclude(dest)
            rt.pending[key] = {'future': rt.submit(self._solve, project, dest, rt.cancel), 'dest': dest, 'label': label}
            started.append(label)
        if started:
            self.log('parallel: started %s' % ', '.join(started))
        return len(started)

    def take_side(self, tag, directory):
        """Consume a parallel CM/loop-gain run started for `directory` (None if there is none)."""
        rt = _RUNTIME.get(self) if _RUNTIME is not None else None
        if rt is None:
            return None
        fut = rt.side.pop('%s:%s' % (tag, Path(directory).resolve()), None)
        if fut is None:
            return None
        try:
            kind, value = fut.result()
        finally:
            rt.include(directory)
        return kind, value

    def start_side(self, tag, directory, fn, *a, **k):
        rt = self._rt()
        key = '%s:%s' % (tag, Path(directory).resolve())
        if key in rt.side:
            return False
        rt.exclude(directory)
        rt.side[key] = rt.submit(fn, *a, **k)
        return True

    @executor_scope
    def measure(self, project, label, noise=True, condition=None):
        """One HB (noise=False) or HB + hbnoise measurement of a project. `condition` (only with the cell option
        measure_entry naming `pvt`): the project is a PVT condition of the design `condition['base']` (pvtcond.condition)
        and is measured as a condition point of that design (_measure_entry)."""
        if not noise:
            project = copy.deepcopy(project)
            project['simulation'] = dict(project.get('simulation') or {}, noise=False)
        if self.used >= self.budget:
            raise BudgetExhausted('cell budget of %d solver runs exhausted' % self.budget)
        if self._by_entry(condition):
            return self._measure_entry(project, label, noise, condition)
        dest = self._generate(project, label)
        key = _measure_key(dest, self.timeout_s)
        rt = self._rt()
        job = rt.pending.pop(key, None)
        if job is None:
            src = self._reusable(key)
            if src is not None:
                # the same solver input was measured before in this cell: reuse it (the CM table and loop gain of
                # that generated dir are reused with it)
                shutil.rmtree(dest, ignore_errors=True)
                result = read_json(Path(src) / 'sim' / 'result.json')
                result['_generated'] = src
                result['_label'] = label
                summ = _summ(result, project)
                summ['reused'] = Path(src).name
                self.history.append(summ)
                self.log('%s %s [reused %s]' % (label, _line(result), Path(src).name))
                return result
            write_json(dest / MEASURE_KEY, {'key': key, 'label': label})
            os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
            result, denied = self._solve(project, dest)
        else:
            shutil.rmtree(dest, ignore_errors=True)
            dest = job['dest']
            try:
                result, denied = _outcome(job['future'])
            finally:
                rt.include(dest)
        out = dest / 'sim'
        if denied:
            raise BudgetExhausted('solver budget denied in simulate child')
        if self.lock_command:
            if result.get('failure_class') == 'infrastructure':
                self._infra = getattr(self, '_infra', 0) + 1
                if self._infra >= 2:
                    raise InfrastructureError('simulator unreachable twice in a row (%s): %s' % (label, result.get('error')))
            else:
                self._infra = 0
        if (result.get('status') != 'measured' and result.get('failure_class') == 'solver_error'
                and (project.get('simulation') or {}).get('oscic', 'lin') == 'lin' and _lin_ic_start_failure(out)):
            # the linear-IC start state can be too hard for tstab (Newton failure in the first femtoseconds): retry once
            # with the transient start from the mode-matched IC kick
            self.log('%s linear-IC start failed in tstab; retry with oscic=default' % label)
            retry = copy.deepcopy(project)
            retry['simulation'] = dict(retry.get('simulation') or {}, oscic='default')
            return self.measure(retry, label + '-tran', noise=noise)
        if result.get('status') != 'measured':
            try:
                from ..kernel.simulator import dc_power_mw, is_guess_failure
                result['dc_power_mw'] = dc_power_mw(out, project)
                result['guess_failure'] = is_guess_failure(result)
            except Exception:
                pass
        _compact(out)
        self._remember(key, dest, result)
        result['_generated'] = str(dest)
        result['_label'] = label
        _evidence(self, 'add_hb', project, result, label=label, iteration=_label_parts(label)[0], step=_label_parts(label)[1])
        self.history.append(_summ(result, project))
        self.log('%s %s' % (label, _line(result)))
        return result


    # ------------------------------------------------------------------ measure_entry osc / pvt: through measure.tb
    def _by_entry(self, condition=None):
        """Does a measurement of this executor go through the measure-layer entry? Cell option measure_entry: `osc`
        (every HB / PN measurement), or `pvt` for a PVT condition point (`condition` given)."""
        return _entry_on(self, 'osc') or (condition is not None and _entry_on(self, 'pvt'))

    def _osc_designs(self):
        rt = self._rt()
        with rt.mutex:
            if rt.designs is None:
                rt.designs = {}
                for f in sorted(self.workdir.glob('d[0-9][0-9][0-9]*/' + MEASURE_KEY)):
                    try:
                        e = read_json(f).get('entry') or {}
                    except (OSError, ValueError):
                        continue
                    if e.get('sizing') and e.get('design') and e.get('circuit'):
                        rt.designs.setdefault(e['sizing'], {'design': e['design'], 'circuit': e['circuit'], 'models': e.get('models')})
            return rt.designs

    def _osc_design(self, project, dest, models=True, label=None, sizing=None):
        """The design directory of the sizing point of `project`: the first generated directory of that sizing in this
        work directory (kept by name in the measure-key record of every request, so a resumed cell finds it), which
        becomes `dest` when there is none yet (dest None: one is generated, label `label`). A directory whose circuit
        (or, models=True, model includes) is not that of `dest` does not stand for it: then `dest` is its own design
        (a code that changes the circuit, not only testbench parameters). `sizing`: the digest of the project taken
        before it was generated (generating resolves a project in place). Returns (directory, sizing digest, files)."""
        sizing = sizing or _osc_sizing(project)
        with self._rt().mutex:
            table = self._osc_designs()
            own = _generated_files(dest) if dest is not None else None
            hit = table.get(sizing)
            if hit is not None and not (self.workdir / hit['design'] / 'manifest.json').is_file():
                hit = None                                   # the directory is gone: the next one takes its place
                table.pop(sizing, None)
            if hit is None:
                if dest is None:
                    dest = self._generate(project, label or 'design')
                    own = _generated_files(dest)
                hit = table[sizing] = {'design': Path(dest).name, 'circuit': own['circuit'], 'models': own['models']}
            elif own is not None and (own['circuit'] != hit['circuit'] or (models and own['models'] != hit['models'])):
                return Path(dest), None, own
            return self.workdir / hit['design'], sizing, hit

    def _osc_request(self, project, dest, noise, condition=None, sizing=None):
        """What the entry is asked for one request: the test (OSC_PN with noise, OSC_HB without), the design directory
        of the sizing point, the point (the state `dest` netlists, stated in full: codes, bias, supplies, temperature,
        frequency guess), the fidelity and analysis settings of the project, and the key of the request (the cache
        key of the point in the entry + the time limit: equal keys are the same solver run, as _measure_key).
        With `condition` ({'base': the design at the same code, 'corner', 'name'}) the design directory is the one of
        the base design and the point carries the condition: the model sections of the corner go to the entry as
        `pvt`, temperature, supplies and the mirrored bias are the point's (they are what `dest` netlists)."""
        from ..measure import compat as MC, points as MP, tb as MT
        dest = Path(dest)
        point = MP.own_point(MP.design_facts(dest))
        fidelity, analysis = MC.osc_settings(project)
        pvt = None
        if condition is not None:
            design, sizing, files = self._osc_design(condition['base'], None, label='%s-design' % (condition.get('name') or 'pvt'))
            if _generated_files(dest)['circuit'] != files['circuit']:
                # the condition changes the circuit netlist itself: the condition project is its own design
                design, sizing, files = self._osc_design(project, dest, sizing=sizing)
            else:
                corner = str(condition.get('corner') or 'tt').lower()
                point['condition'].update(process=corner, corner=str(condition.get('name') or ''))
                if corner != 'tt':
                    pvt = {'process': {corner: _model_rows(read_json(dest / 'binding.json'))}}
        else:
            design, sizing, files = self._osc_design(project, dest, sizing=sizing)
        test = 'OSC_PN' if noise else 'OSC_HB'
        out = Path(design) / OSC_ENTRY_DIR
        planned = MT.plan(design, test, [point], out_dir=out, fidelity=fidelity, analysis=analysis, pvt=pvt)[0]
        import hashlib
        key = hashlib.sha256(('%s\0timeout=%r' % (planned['key'], float(self.timeout_s))).encode()).hexdigest()
        from ..kernel.simulator import keep_psf
        return {'key': key, 'test': test, 'design': str(design), 'out': str(out), 'point': point, 'fidelity': fidelity,
                'analysis': analysis, 'pvt': pvt, 'folder': planned['folder'], 'keep_raw': keep_psf(project),
                'known': bool(planned.get('cached')),       # the entry has a result of the point: no solver run
                'record': {'entry': 'measure.tb', 'test': test, 'design': Path(design).name, 'sizing': sizing,
                           'circuit': files['circuit'], 'models': files['models'], 'point_key': planned['key'],
                           'folder': str(Path(planned['folder']).relative_to(self.workdir)) if str(planned['folder']).startswith(str(self.workdir) + os.sep) else planned['folder'],
                           'condition': None if condition is None else {k: condition.get(k) for k in ('corner', 'name')}}}

    def _osc_run(self, req, points=None, cancel=None, parallel=1, pvt=None):
        """run_tests of one request (or of several points of its design): lock, time limit and cell ledger of the
        executor. A spent budget raises BudgetExhausted (the refused point leaves nothing behind)."""
        from ..measure import tb as MT
        return MT.run_tests(req['design'], req['test'], points or [req['point']], out_dir=req['out'], fidelity=req['fidelity'],
                            analysis=req['analysis'], pvt=pvt if pvt is not None else req['pvt'], lock=self.lock_command or False,
                            parallel=parallel, timeout_s=self.timeout_s, keep_raw=req['keep_raw'], cancel_event=cancel,
                            **_entry_hooks(self))

    def _osc_group(self, reqs, pvt, cancel, parallel):
        """The points of one design started ahead (prefetch): one run_tests call; what it returns is not read (measure()
        asks for each point again and finds it in the cache of the entry)."""
        self._osc_run(reqs[0], points=[r['point'] for r in reqs], cancel=cancel, parallel=parallel, pvt=pvt)

    def _prefetch_entry(self, requests):
        """prefetch() through the measure-layer entry: the requests are grouped by design directory (and test and
        analysis settings) and every group is one run_tests call with its points in parallel. The directory of each
        point in the cache of the entry is left out of ex.used until measure() takes the point (_in_flight_hb)."""
        rt = self._rt()
        groups, started = {}, []
        for item in requests:
            project, label, noise = item[:3]
            condition = item[3] if len(item) > 3 else None
            if not noise:
                project = copy.deepcopy(project)
                project['simulation'] = dict(project.get('simulation') or {}, noise=False)
            sizing = _osc_sizing(project)
            try:
                dest = self._generate(project, label, keep_failed=False)
            except DesignInvalid:
                continue            # the sequential request raises it itself
            req = self._osc_request(project, dest, noise, condition, sizing)
            key = req['key']
            if key in rt.pending or self._reusable(key) or req['known']:
                # in flight, measured before, or known to the entry (a failure of the design it keeps): nothing to
                # start; the sequential request deals with it
                shutil.rmtree(dest, ignore_errors=True)
                continue
            write_json(dest / MEASURE_KEY, {'key': key, 'label': label, 'prefetched': True, 'entry': req['record']})
            name = json.dumps([req['design'], req['test'], req['fidelity'], req['analysis']], sort_keys=True)
            group = next((g for g in groups.setdefault(name, []) if _pvt_merge(g['pvt'], req['pvt']) is not False), None)
            if group is None:
                group = {'pvt': None, 'reqs': [], 'jobs': []}
                groups[name].append(group)
            group['pvt'] = _pvt_merge(group['pvt'], req['pvt'])
            group['reqs'].append(req)
            group['jobs'].append((key, dest, label, req['folder']))
        flat = [g for gs in groups.values() for g in gs]
        for group in flat:
            for _key, _dest, _label, folder in group['jobs']:
                rt.exclude(folder)
            share = rt.parallel if len(flat) == 1 else max(1, rt.parallel // len(flat))
            future = rt.submit(self._osc_group, group['reqs'], group['pvt'], rt.cancel, min(share, len(group['reqs'])))
            for key, dest, label, folder in group['jobs']:
                rt.pending[key] = {'future': future, 'dest': dest, 'label': label, 'folder': folder}
                started.append(label)
        if started:
            self.log('parallel: started %s (%d run_tests call(s) of the measure entry)' % (', '.join(started), len(flat)))
        return len(started)

    def _measure_entry(self, project, label, noise, condition=None):
        """measure() through the measure-layer entry (cell option measure_entry `osc`, or `pvt` for a condition point):
        the same record as the `launch simulate` child gave (measure.compat.osc_result, written to
        <generated>/sim/result.json), the same reuse of an identical request, the same accounting. The policies of the
        earlier measurement stay here: the retry with oscic=default after a linear-IC start failure, the phase-noise
        plausibility recheck (_osc_pn_recheck), the infrastructure counter."""
        from ..measure import compat as MC, tb as MT
        _entry_tools('osc')
        sizing = _osc_sizing(project)
        dest = self._generate(project, label)
        req = self._osc_request(project, dest, noise, condition, sizing)
        key = req['key']
        rt = self._rt()
        job = rt.pending.pop(key, None)
        if job is None:
            src = self._reusable(key)
            if src is not None:
                shutil.rmtree(dest, ignore_errors=True)
                result = read_json(Path(src) / 'sim' / 'result.json')
                result['_generated'] = src
                result['_label'] = label
                summ = _summ(result, project)
                summ['reused'] = Path(src).name
                self.history.append(summ)
                self.log('%s %s [reused %s]' % (label, _line(result), Path(src).name))
                return result
            write_json(dest / MEASURE_KEY, {'key': key, 'label': label, 'entry': req['record']})
        else:
            # started ahead (prefetch): the run_tests call of its group has ended when the future has; the point is
            # asked for again below and comes from the cache of the entry (a point the group did not reach, or that
            # was refused there, runs or is refused now)
            shutil.rmtree(dest, ignore_errors=True)
            dest = job['dest']
            try:
                job['future'].result()
            finally:
                rt.include(job['folder'])
        out_dir = dest / 'sim'
        known = False
        table = None
        try:
            out = self._osc_run(req)
            result = MC.osc_result(out, dest, noise=noise, timeout_s=self.timeout_s)
            table = _table(out, result)
            if job is None and req['known'] and out['points'][0].get('cached') and OSC_CHARGE_KNOWN_POINT:
                # the point cache of the entry had the result before this request and answered without a solver run:
                # a point that failed before for a reason of the design (the entry keeps such a result; this executor
                # never reuses a failed one), or a measured one whose record directory is gone. The earlier path
                # simulated such a request again; it is charged as the HB run it replaces, so both paths spend the
                # run budget at the same requests (prefetch never starts such a point: it is always dealt with here)
                self._used += 1
                known = True
        except MT.MeasureError as exc:
            result = {'status': 'failed', 'error': 'measure entry: %s' % str(exc)[:300], 'failure_class': 'infrastructure'}
        out_dir.mkdir(parents=True, exist_ok=True)
        result['path'] = str(out_dir)
        result['receipt'] = {'schema': MC.OSC_RESULT, 'generated_dir': str(dest), 'graph_hash': result.get('graph_hash'),
                             'entry': 'measure.tb.run_tests', 'test': req['test'], 'design_dir': req['design'],
                             'point': req['point'], 'fidelity': req['fidelity'], 'analysis': req['analysis'],
                             'timeout_s': float(self.timeout_s), 'key': key,
                             'entry_receipt': (result.get('entry') or {}).get('receipt')}
        _osc_link(out_dir, result)
        if result.get('status') == 'measured' and noise:
            self._osc_pn_recheck(result, req, dest, label, table)
        write_json(out_dir / 'result.json', result)
        if self.lock_command:
            if result.get('failure_class') == 'infrastructure':
                self._infra = getattr(self, '_infra', 0) + 1
                if self._infra >= 2:
                    raise InfrastructureError('simulator unreachable twice in a row (%s): %s' % (label, result.get('error')))
            else:
                self._infra = 0
        if (result.get('status') != 'measured' and result.get('failure_class') == 'solver_error'
                and (project.get('simulation') or {}).get('oscic', 'lin') == 'lin' and _lin_ic_start_failure(out_dir)):
            self.log('%s linear-IC start failed in tstab; retry with oscic=default' % label)
            retry = copy.deepcopy(project)
            retry['simulation'] = dict(retry.get('simulation') or {}, oscic='default')
            return self.measure(retry, label + '-tran', noise=noise, **({'condition': condition} if condition is not None else {}))
        if result.get('status') != 'measured':
            # the DC power of the state is measured when a caller asks for it (dc_power, one tank scan): the test has
            # no DC operating point of its own to read it from, as the earlier run had
            result['guess_failure'] = MC.guess_failure(result)
        self._remember(key, dest, result)
        result['_generated'] = str(dest)
        result['_label'] = label
        # the rows of the entry go to the long table of the cell (<workdir>/evidence/results.csv); hb.csv is formed from them
        _evidence(self, 'add_hb', project, result, label=label, iteration=_label_parts(label)[0], step=_label_parts(label)[1],
                  table=table)
        self.history.append(_summ(result, project))
        self.log('%s %s%s' % (label, _line(result), ' [known to the measure entry: not simulated again]' if known else ''))
        return result

    def _osc_pn_recheck(self, result, req, dest, label, table=None):
        """The phase-noise plausibility policy of the earlier measurement on a result of the entry
        (measure.osc.pn_recheck: an inconsistent curve is measured once more with the frequency guess at the measured
        carrier, another point of the same design: one more hb_pn process). `table`: the long-table rows of the
        request; the rows of the recheck are added to them."""
        from ..measure import compat as MC, osc as MO

        def again(f_hz):
            out = self._osc_run(dict(req, point=dict(req['point'], f_hz=f_hz)))
            if out['points'][0].get('cached') and OSC_CHARGE_KNOWN_POINT:
                self._used += 1          # the recheck of a request asked again: known to the entry, charged as its run
            second = MC.osc_result(out, dest, noise=True, timeout_s=self.timeout_s)
            if table is not None:
                extra = _table(out, second)
                table['rows'] += extra['rows']
                table['supply_roles'].update(extra['supply_roles'])
                table['fixtures'].update(extra['fixtures'])
            return second, out['points'][0].get('run_dir')

        MO.pn_recheck(result, again, log=lambda message: self.log('%s %s' % (label, message)))

    def dc_power(self, r):
        """DC power (mW, the design rule) of the state of a failed measurement `r`: what the earlier run read from its
        own DC operating point (result `dc_power_mw`). A result of the measure-layer entry has none (the OSC tests
        save no DC operating point), so it is measured here when a caller needs it: one tank scan of the state
        (measure.scan, its `power_dc`; charged to the cell ledger as dc_ac), kept in the result. None when the scan
        gives none or the budget is spent."""
        if 'dc_power_mw' in r or not r.get('entry') or not r.get('_generated'):
            return r.get('dc_power_mw')
        from ..measure import compat as MC, scan as MS
        gen = Path(r['_generated'])
        value = None
        try:
            _entry_tools('scan')
            project = read_json(gen / 'project.json')
            guess = float(project['parameters'].get('frequency_guess_ghz') or 0) * 1e9 or None
            res = MS.scan(gen, [int(project['registers']['main']['value'])], out_dir=gen / 'dc' / 'measure',
                          lock=self.lock_command or False, f_hint=guess, timeout_s=300, **_entry_hooks(self))
            value = MC.dc_power_mw(res['codes'][0])
            if r.get('path'):
                # the scan goes to the long table; its power_dc row completes the hb.csv row of the failed point
                from . import evidence_pack
                _evidence(self, 'add_hb_dc_power', str(Path(r['path']) / 'result.json'), value, table=evidence_pack.table_of(res))
        except BudgetExhausted:
            value = None
        except Exception as exc:  # noqa: BLE001 - as the earlier fallback: no DC power, never a failed measurement
            self.log('%s DC power of the failed point not measured: %s' % (r.get('_label'), str(exc)[:160]))
        r['dc_power_mw'] = value
        return value


Executor.measure._vco_real = True
OSC_ENTRY_DIR = 'measure'          # <design directory>/measure: the point cache of the entry for the states of a sizing point
# A request the point cache of the entry answers without a solver run (a failure of the design asked again) is charged
# to the run budget of the executor as the earlier path charged the run it made for it. The ledger counts solver
# processes and has none for it.
OSC_CHARGE_KNOWN_POINT = True


def _table(out, result=None):
    """The rows of an entry result for the long table of the cell (evidence_pack.table_of). For a point the test did
    not qualify only for SPCRTRF-15311 and the flow reads as measured (compat.unsteady), the power of the design rule
    and the figures of merit the record computed are added as rows of the same point (the test leaves them out of a
    failed point), flagged like its other rows (`warned unsteady`): the table then holds every number the flow read."""
    from . import evidence_pack
    from ..measure import compat as MC, results as R
    table = evidence_pack.table_of(out)
    try:
        point = out['points'][0]
        if result is None or result.get('status') != 'measured' or not MC.unsteady(point):
            return table
        base = next((r for r in table['rows'] if r['metric'] == 'f0' and r.get('value') is not None), None)
        have = {(r['metric'], json.dumps(r.get('qual') or {}, sort_keys=True)) for r in table['rows'] if r.get('value') is not None}
        if base is None:
            return table
        keep = {k: base[k] for k in R.COLUMNS if k not in ('metric', 'qual', 'module', 'kind', 'value', 'unit', 'attachment')}
        m = result['metrics']
        extra = [('power', {}, m['power_mw'] * 1e-3)]
        extra += [('fom', {'offset_hz': float(o)}, m.get('fom_%d_db' % o)) for o in MC.OSC_OFFSETS]
        for metric, qual, value in extra:
            if value is not None and (metric, json.dumps(qual, sort_keys=True)) not in have:
                table['rows'].append(R.row(metric=metric, qual=qual, value=value, **keep))
    except Exception:  # noqa: BLE001 - the table never fails a measurement
        pass
    return table


def _osc_sizing(project):
    """Digest of what a design is apart from the state it is generated at: the project without its register values,
    frequency guess and analysis settings (they are the point and the analysis of the entry request) and without the
    tail-resistor table and code (the table enters the netlist only as the code of the generated main code: the
    point states it, as _measure_key reads it)."""
    import hashlib
    p = copy.deepcopy(project)
    for reg in (p.get('registers') or {}).values():
        if isinstance(reg, dict):
            reg.pop('value', None)
    (p.get('parameters') or {}).pop('frequency_guess_ghz', None)
    p.pop('simulation', None)
    if isinstance(p.get('tail_r'), dict):
        p['tail_r'] = {k: v for k, v in p['tail_r'].items() if k not in ('table', 'code')}
    return hashlib.sha256(json.dumps(p, sort_keys=True, default=str).encode()).hexdigest()


def _generated_files(gen):
    files = read_json(Path(gen) / 'manifest.json').get('files') or {}
    return {'circuit': files.get('circuit.scs'), 'models': files.get('models.scs')}


def _model_rows(binding):
    """The model includes of a (resolved) binding as the entries take them in `pvt.process`: [{path, section}]."""
    rows = []
    for item in binding.get('model_includes', []):
        item = {'path': item} if isinstance(item, str) else item
        row = {'path': str(item['path']).replace('@repo', str(ROOT))}
        if isinstance(item.get('section'), str) and item['section']:
            row['section'] = item['section']
        rows.append(row)
    return rows


def _pvt_merge(a, b):
    """The `pvt` sections of two requests of one run_tests call as one ({'process': {corner: rows}}); False when a
    corner has different model rows in the two (they cannot share a call)."""
    if not a or not b:
        return a or b
    out = {'process': dict(a.get('process') or {})}
    for corner, rows in (b.get('process') or {}).items():
        if corner in out['process'] and out['process'][corner] != rows:
            return False
        out['process'][corner] = rows
    return out


def _osc_link(out_dir, result):
    """The solver log and netlist of an entry measurement under the names the earlier run directory had
    (<generated>/sim/spectre.log, input.scs): what reads the log of a result (the linear-IC retry, the time-limit and
    crash diagnosis) keeps reading it there (measure.osc.link_files, shared with the delivery chain)."""
    from ..measure import osc as MO
    MO.link_files(out_dir, result)


def _lin_ic_start_failure(run_dir):
    try:
        log = (Path(run_dir) / 'spectre.log').read_text(errors='replace')
    except OSError:
        return False
    return 'Linear IC: estimated frequency' in log and 'No convergence achieved with the minimum time step' in log


def _compact(run_dir):
    """Campaign disk hygiene: drop the AHDL cache, gzip the operating-point dump (neither is hashed evidence)."""
    import gzip
    import shutil
    shutil.rmtree(Path(run_dir) / 'tb.ahdlSimDB', ignore_errors=True)
    op = Path(run_dir) / 'psf' / 'dcOpInfo.info'
    if op.is_file():
        with open(op, 'rb') as fi, gzip.open(str(op) + '.gz', 'wb', 6) as fo:
            shutil.copyfileobj(fi, fo)
        op.unlink()


@executor_scope
def _probe(ex, generated_dir, label):
    """Short transient (counts as one solver run) to find the free-running frequency. With the cell option
    measure_entry naming `osc`: the OSC_START test of the measure-layer entry (_probe_entry)."""
    if _entry_on(ex, 'osc'):
        r = _probe_entry(ex, generated_dir)
        ex.log('%s probe %s' % (label, ('f=%.4fG amp=%.3f' % (r['frequency_hz'] / 1e9, r['amplitude_v'])) if r.get('status') == 'measured' else r.get('error')))
        return r
    from ..kernel.simulator import probe_frequency
    out = Path(generated_dir) / 'probe'
    if ex.lock_command:
        import json as _json
        from ..kernel.runner import run_bounded
        code = ('import sys,json;sys.path.insert(0,%r);from vco_studio.simulator import probe_frequency;'
                'r=probe_frequency(%r,%r);print(json.dumps({k:r.get(k) for k in (\'status\',\'frequency_hz\',\'amplitude_v\',\'error\')}))') % (str(ROOT), str(generated_dir), str(out))
        from ..kernel import site
        run_bounded(list(ex.lock_command) + [site.python(), '-c', code], generated_dir, 600, Path(generated_dir) / 'probe-lock.log')
        try:
            r = read_json(out / 'probe.json')
        except (OSError, ValueError):
            r = {'status': 'failed', 'error': 'probe produced no result'}
    else:
        r = probe_frequency(generated_dir, out)
    ex.log('%s probe %s' % (label, ('f=%.4fG amp=%.3f' % (r['frequency_hz'] / 1e9, r['amplitude_v'])) if r.get('status') == 'measured' else r.get('error')))
    return r


PROBE_STOP_NS = 30        # the window of the start-up probe (simulator.probe_frequency)
PROBE_TIMEOUT_S = 120     # its time limit


def _probe_entry(ex, generated_dir):
    """The start-up probe through the measure-layer entry: the OSC_START test of the generated design at its own state
    (the transient of the earlier probe: 30 ns, the time step from the frequency guess), one `probe` process of the
    cell ledger; the record of simulator.probe_frequency (measure.compat.probe_record), also written to
    <generated>/probe/probe.json. A probe of the same directory asked again comes from the cache of the entry.
    (measure.osc.probe, shared with the recovery of `launch flow-measure`.)"""
    from ..measure import osc as MO
    _entry_tools('osc')
    return MO.probe(generated_dir, lock=ex.lock_command or False, stop_ns=PROBE_STOP_NS, timeout_s=PROBE_TIMEOUT_S,
                    on_rows=lambda rows, out, req: _table_keep(ex, out), **_entry_hooks(ex))


def _failed_dc_power(ex, r):
    """DC power (mW) of a measurement that did not give an oscillation: the earlier run states it in the result; a
    result of the measure-layer entry gets it from the executor on request (Executor.dc_power: one tank scan)."""
    if 'dc_power_mw' in r or not r.get('entry') or not hasattr(ex, 'dc_power'):
        return r.get('dc_power_mw')
    return ex.dc_power(r)


def _summ(r, project):
    m = r.get('metrics', {})
    return {'label': r.get('_label'), 'status': r.get('status'), 'error': r.get('error'), 'failure_class': r.get('failure_class'),
            # the codes the solver ran (a tracking register resolves to its tracked code; the result carries them)
            'controls': {k: v['value'] for k, v in (r.get('registers') or project['registers']).items()},
            'params': {k: project['parameters'][k] for k in ('L_scale', 'bank_cap_scale', 'aux_cap_scale', 'core_width_scale', 'core_length_scale', 'loss_scale', 'vdc') if k in project['parameters']},
            'f_hz': m.get('frequency_hz'), 'p_mw': m.get('power_mw'), 'pn_1m': m.get('pn_1000000_dbc_hz'),
            'fom_1m': m.get('fom_1000000_db'), 'result': str(Path(r.get('path', '')) / 'result.json') if r.get('path') else None}


def _line(r):
    if r.get('status') != 'measured':
        return 'FAILED %s' % (r.get('error') or '')[:120]
    m = r['metrics']
    if 'pn_1000000_dbc_hz' not in m:
        return 'f=%.4fG P=%.3fmW amp=%.3f (HB only)' % (m['frequency_hz'] / 1e9, m['power_mw'], m['amplitude_diff_peak_v'])
    return 'f=%.4fG P=%.3fmW PN1M=%.2f FoM=%.2f amp=%.3f' % (m['frequency_hz'] / 1e9, m['power_mw'], m['pn_1000000_dbc_hz'], m['fom_1000000_db'], m['amplitude_diff_peak_v'])


def cell_spec(cell):
    f0 = cell['f0_hz']
    tr = cell.get('tr_min', 0.30)
    from ..kernel.spec import validate
    spec, _ = validate({'pdk': cell['pdk'], 'frequency_band_hz': [f0 * (1 - tr / 2), f0 * (1 + tr / 2)],
                        'power_max_mw': cell['p_cap_mw'], 'temp_c': 27, 'main_bits': cell.get('main_bits', 4)})
    return spec


def _project(cell, params=None, regs=None):
    from ..kernel.catalog import default_project
    p = default_project(cell['family'], cell['variant'], cell['pdk'], spec=cell_spec(cell))
    # lookup cells reproduce measured records: a record without bank_style was simulated with the replicate bank, so
    # the project stays without the key (read as replicate by generator.resolve_project; project dict, checkpoints and
    # graph_hash as before the default changed)
    if cell.get('bank_style'):
        p['bank_style'] = cell['bank_style']
    else:
        p.pop('bank_style', None)
    # the same for the capacitor kind: a record without it was simulated with MIM (legacy reading, graph_hash kept);
    # a new design cell states it (cellflow._setup: fabrication.DESIGN_CAPACITOR)
    if cell.get('capacitor'):
        p['capacitor'] = cell['capacitor']
    else:
        p.pop('capacitor', None)
    # the DECAP of a new design cell (cellflow._setup: fabrication.DESIGN_DECAP); a cell without
    # the key keeps the default DECAP (graph_hash kept)
    if cell.get('decap'):
        p.setdefault('layout', {})['decap'] = dict(cell['decap'])
    if params:
        p['parameters'].update(params)
    if regs:
        for k, v in regs.items():
            if k in p['registers']:
                p['registers'][k].update(v)
    p['parameters']['frequency_guess_ghz'] = round(cell['f0_hz'] / 1e9, 6)
    p['simulation'] = dict(p.get('simulation', {}), timeout_s=300)
    return p


def _set_code(project, main=None, aux=None, guess_hz=None):
    p = copy.deepcopy(project)
    from ..kernel.generator import set_codes
    if main is not None:
        p['registers']['main']['value'] = int(main)
    if aux is not None and 'aux' in p['registers']:
        # an explicit aux code detaches a split-tank tracking aux for this measurement (per-code 2f search)
        set_codes(p, {'aux': int(aux)})
    if guess_hz:
        p['parameters']['frequency_guess_ghz'] = round(guess_hz / 1e9, 6)
    return p


def _apply_q(project, cell):
    """Scale loss so the max magnetic-mode Q at f0 equals q_target."""
    from ..kernel.generator import make_graph
    from ..kernel.magnetics import loss_scale_for_q
    graph, _ = make_graph(copy.deepcopy(project))
    from ..kernel.magnetics import q_limit
    target = min(float(cell.get('q_target', 20)), q_limit(graph)[0])
    loss, q_before = loss_scale_for_q(graph, cell['f0_hz'], project['parameters'].get('loss_scale', 1), target)
    project['parameters']['loss_scale'] = round(loss, 6)
    graph, _ = make_graph(copy.deepcopy(project))
    from ..kernel.magnetics import magnetic_q
    q_after, detail = magnetic_q(graph, cell['f0_hz'])
    return q_before, q_after


def _lc_scale(project, ratio, split):
    """Multiply the L*C product by ratio: L by ratio**split, banks by ratio**(1-split).
    If the bank change would violate PDK geometry limits, the remainder goes to L."""
    p = project['parameters']
    c_factor = ratio ** (1 - split)
    applied = _scale_param_legal(project, 'bank_cap_scale', c_factor, also=('aux_cap_scale',)) if abs(c_factor - 1) > 1e-9 else 1.0
    p['L_scale'] = round(float(p['L_scale']) * ratio / applied, 6)


def _bias(knob):
    """The bias strategy of a power knob (vco_studio/autodesign/strategies.py slot `bias`)."""
    from . import strategies
    return strategies.bias_of_knob(knob)


class PowerKnob:
    """The power knob of one design: the parameter the structure's bias strategy names (vco_studio/autodesign/strategies.py slot
    `bias`), the measured (knob, power) points and the secant step. What depends on the kind of bias (range, step
    sizes, limits) is the strategy's."""

    def __init__(self, cell, project):
        from . import strategies
        rec = _recipe(cell['family'], cell['variant'])
        pk = rec['power_knob']
        b = strategies.of('bias', rec)
        self.strategy = b.name
        self.kind = pk['param']
        self.direction = int(pk.get('sign', 1))
        self.vdd = float(project['parameters']['vdd'])
        self.vmax = self.vdd
        self.points = []
        self.local_fit = bool(cell.get('local_power_fit', True))
        self.power_mode = None
        self.network = None
        self.window = None
        b.knob_init(self, cell, pk)          # the knob's range (and a width window) by the bias strategy

    @property
    def bias(self):
        """The bias strategy of this knob (a knob of a state written before the strategies: by its parameter)."""
        return _bias(self)

    def get(self, project):
        return float(project['parameters'][self.kind])

    def record(self, value, power, project=None, mode='hb'):
        # DC power before startup and periodic average power are different response curves.
        # In particular a transformer core can draw far more current once oscillating.
        if mode != self.power_mode:
            self.points = []
            self.power_mode = mode
        if self.local_fit and project is not None:
            parameters = {key: val for key, val in project['parameters'].items()
                          if key not in (self.kind, 'frequency_guess_ghz')}
            network = json.dumps([parameters, project['registers'], project.get('overrides', {})], sort_keys=True)
            if network != self.network:
                self.points = []
                self.network = network
        self.points = [pt for pt in self.points if abs(pt[0] - value) > 1e-9] + [(value, power)]

    def step(self, project, power, target, failed=False):
        """Return the next knob value; secant on (knob, P) when two points exist."""
        b = self.bias
        x = self.get(project)
        if failed:
            new = b.step_failed(self, x)
        elif len(self.points) >= 2:
            (x1, p1), (x2, p2) = sorted(self.points, key=lambda t: abs(t[1] - target))[:2]
            if abs(p2 - p1) < 1e-6:
                new = b.step_flat(self, x, power, target)
            else:
                new = x1 + (target - p1) * (x2 - x1) / (p2 - p1)
        else:
            new = b.step_point(self, x, power, target)
        # A stale/nonmonotonic secant must not move against the recipe's measured
        # power direction. Fall back to the bounded one-point step in that case.
        if not failed and (new - x) * self.direction * (target - power) <= 0:
            new = b.step_point(self, x, power, target)
        new = b.clamp(self, x, new, failed)      # the knob's range and the largest move of one step
        project['parameters'][self.kind] = round(new, 6)
        return new


def _ok(r):
    return r is not None and r.get('status') == 'measured'


REALIZE_LADDER_MAX = 3          # no-start ladder steps in _realize (L x1.5 each, at most x3.4); cell realize_ladder_max
REALIZE_LADDER_F_TOL = 0.03     # center tolerance of a realized design after a ladder step (cell ladder_f_tol)
LADDER_BANK_MIN = 0.3           # smallest bank factor of one ladder step
# TR guard of a measured ladder step: a step whose trial tank scan leaves the TR (lowest/highest main
# code resonances) below this floor is refused and the no-start stands; default (None) = the cell's spec TR tr_min_spec.
# A step with a small bank share can collapse the TT TR, and such a design fails its PVT band. Cell ladder_tr_floor
# (absolute fraction; 0 disables).
LADDER_TR_FLOOR = None


def _ladder_tr_floor(cell):
    v = cell.get('ladder_tr_floor', LADDER_TR_FLOOR)
    if v is None:
        v = cell.get('tr_min_spec')
    return float(v) if v else None


def _scan_tr(ex, project, f_hint, label):
    """TR of a design from the tank scans of its lowest and highest main code (served from the all-code Tank Scan Lab run
    of the same design when there is one); None when either is missing."""
    top = 2 ** int(project['registers']['main']['bits']) - 1
    try:
        lo = _scan(ex, project, 0, f_hint, '%s-c0' % label)
        hi = _scan(ex, project, top, f_hint, '%s-c%d' % (label, top))
    except DesignInvalid:
        return None
    fl, fh = (lo or {}).get('f_hz'), (hi or {}).get('f_hz')
    if not fl or not fh:
        return None
    fl, fh = float(fl), float(fh)
    return abs(fh - fl) / ((fh + fl) / 2)


def _share_key(project):
    """Identity of the tank apart from the presize unknowns (L, bank, aux, core width, bias, f guess)."""
    par = {k: v for k, v in project['parameters'].items()
           if k not in ('L_scale', 'bank_cap_scale', 'aux_cap_scale', 'core_width_scale', 'vdc', 'frequency_guess_ghz')}
    return json.dumps([project.get('family'), project.get('variant'), par,
                       {k: (v or {}).get('bits') for k, v in project.get('registers', {}).items()}], sort_keys=True, default=str)


def _share_now(project, cell):
    """Bank share of the tank C at the band-center code for the current bank scale (from the presize scan of the same
    tank, cell '_bank_share'): beta' = beta k / (1 - beta + beta k), k = bank scale / scanned bank scale; None unknown."""
    b = cell.get('_bank_share') or {}
    beta, s0 = b.get('share'), b.get('bank_cap_scale')
    if beta is None or not s0 or b.get('key') != _share_key(project):
        return None
    k = float(project['parameters']['bank_cap_scale']) / float(s0)
    return beta * k / (1 - beta + beta * k)


def _ladder_step(project, cell, k=1.5, ex=None, label='ladder'):
    """One no-start ladder step: L x k at the same f0. With an executor the bank share is measured
    on the current state (_ladder_measured: two small-signal tank scans of the band-center code), else it comes from the
    presize scan (bank factor c with 1 - beta + beta c = 1/k, at least LADDER_BANK_MIN, L by what the applied bank change
    frees); without either, the old step (bank / k, L x the applied factor) and realize re-centers afterwards. None when
    L cannot rise by 5 % at f0."""
    if ex is not None and getattr(ex, 'workdir', None) is not None:
        try:
            out = _ladder_measured(ex, project, cell, k, label)
        except DesignInvalid:
            out = False
        if out is not False:
            return out
    par = project['parameters']
    beta = _share_now(project, cell)
    before = copy.deepcopy(par)
    if beta is None:
        applied = _scale_param_legal(project, 'bank_cap_scale', 1 / k, also=('aux_cap_scale',))
        par['L_scale'] = round(float(par['L_scale']) / applied, 6)
        return {'L': 1 / applied, 'bank': applied, 'share': None, 'source': 'none'}
    c = max((1.0 / k - (1.0 - beta)) / beta, LADDER_BANK_MIN)
    if 1.0 / (1.0 - beta + beta * c) < 1.05:
        return None
    applied = _scale_param_legal(project, 'bank_cap_scale', c, also=('aux_cap_scale',))
    lf = 1.0 / (1.0 - beta + beta * applied)
    if lf < 1.05:
        project['parameters'] = before
        return None
    par['L_scale'] = round(float(par['L_scale']) * lf, 6)
    return {'L': lf, 'bank': applied, 'share': beta, 'source': 'presize'}


def _ladder_measured(ex, project, cell, k, label, f_tol=0.005, max_scans=3):
    """Measured bank share of a ladder step (docs/RULES.md Stopping rule "Realize no-start ladder"):
    the band-center code is scanned (small-signal tank scan, no oscillation needed) on the current state (X0 = 1/f^2) and
    on trial states with L x k and the arrays x c; r(c) = X(c) / (k X0) = C(c) / C(1) must reach 1/k to hold the
    frequency. The first trial takes the presize share, then secant steps on the measured r(c) (C(c) is not linear in c:
    the switch parasitics do not scale with bank_cap_scale), until the scan frequency is within f_tol of the state's (at
    most max_scans trials). The presize share can over-estimate the scalable share (switch parasitics). Returns the step record, None (L cannot rise 5 %), or False (a scan
    failed: the caller falls back)."""
    regs = project['registers']['main']
    mid = 2 ** (int(regs['bits']) - 1)
    f0 = float(cell['f0_hz'])
    s0 = _scan(ex, project, mid, f0, '%s-share0' % label)
    if not s0 or not s0.get('f_hz'):
        return False
    x0 = 1.0 / float(s0['f_hz']) ** 2
    beta_p = _share_now(project, cell) or bank_share_mid(s0, s0) or 0.6
    target = 1.0 / k
    pts = [(1.0, 1.0)]
    c = max((target - (1.0 - beta_p)) / beta_p, LADDER_BANK_MIN)
    best = None
    scans = []
    for i in range(max_scans):
        trial = copy.deepcopy(project)
        a = _scale_param_legal(trial, 'bank_cap_scale', c, also=('aux_cap_scale',))
        if abs(a - 1) < 0.02:
            return None
        trial['parameters']['L_scale'] = round(float(trial['parameters']['L_scale']) * k, 6)
        s1 = _scan(ex, trial, mid, f0, '%s-share%d' % (label, i + 1))
        if not s1 or not s1.get('f_hz'):
            if best is None:
                return False
            break
        r = 1.0 / float(s1['f_hz']) ** 2 / (k * x0)
        scans.append({'bank': round(a, 5), 'f_hz': s1['f_hz'], 'C_ratio': round(r, 5)})
        err = abs(math.sqrt(r / target) - 1)               # relative frequency error of this trial
        if best is None or err < best[2]:
            best = (a, trial, err, r)
        if err <= f_tol:
            break
        # secant on the two latest points towards r = 1/k
        (ca, ra), cb, rb = pts[-1], a, r
        pts.append((cb, rb))
        if abs(rb - ra) < 1e-9:
            break
        c = cb + (target - rb) * (cb - ca) / (rb - ra)
        if c < LADDER_BANK_MIN:
            c = LADDER_BANK_MIN
            if abs(cb - c) < 1e-6:
                break
    a, trial, err, r = best
    share = (r - 1.0) / (a - 1.0) if abs(a - 1.0) > 1e-9 else None
    floor = _ladder_tr_floor(cell)
    if floor:
        # TR guard: the trial is still at the scanned L (TR does not depend on the common L factor)
        tr_trial = _scan_tr(ex, trial, f0, '%s-trtrial' % label)
        if tr_trial is not None and tr_trial < floor:
            tr_state = _scan_tr(ex, project, f0, '%s-trstate' % label)
            return {'refused': 'tr', 'tr_trial': round(tr_trial, 5), 'tr_state': None if tr_state is None else round(tr_state, 5),
                    'tr_floor': round(floor, 5), 'bank': a, 'L': round(1.0 / r, 5),
                    'share': None if share is None else round(share, 4), 'source': 'measured'}
    # L x 1/r holds the scanned frequency exactly at the chosen arrays (X ~ L at a fixed C): the step's L is what the
    # measured capacitance change pays for (k when the secant reached it, less when the arrays hit their minimum)
    lf = 1.0 / r
    trial['parameters']['L_scale'] = round(float(project['parameters']['L_scale']) * lf, 6)
    if lf < 1.05:
        return None
    project['parameters'] = trial['parameters']
    return {'L': round(lf, 5), 'bank': a, 'share': None if share is None else round(share, 4), 'share_presize': round(beta_p, 4),
            'source': 'measured', 'f_state_hz': s0['f_hz'], 'scans': scans, 'f_err': round(err, 5)}


def _lc_scale_share(project, ratio, split, beta):
    """_lc_scale with a known bank share: the L*C product x ratio with L x ratio**split and the tank C x ratio**(1-split),
    the bank moving by 1 + (ratio**(1-split) - 1)/beta (bounded 0.3..3); what the PDK limits leave goes to L."""
    want = 1.0 + (ratio ** (1 - split) - 1.0) / max(beta, 0.05)
    want = min(max(want, 0.3), 3.0)
    applied = _scale_param_legal(project, 'bank_cap_scale', want, also=('aux_cap_scale',)) if abs(want - 1) > 1e-9 else 1.0
    c_tot = 1.0 - beta + beta * applied
    p = project['parameters']
    p['L_scale'] = round(float(p['L_scale']) * ratio / c_tot, 6)


def _realize_noise(cell, knob, prev):
    """Flow option hb_dedupe (vco_studio/autodesign/flowopts.py): does this realize HB also run the noise analysis? The realize HB
    that converges is the mid code of the three-code evaluation, which measured the same design again with hbnoise
    (`<label>-pn`); with the option the HB that can be the last one (the first, and every one after an oscillating
    result: 45 % of the realize sequences of the 42-cell regression converge at the first HB) carries the noise analysis
    and the repeat is not needed (autosize._with_noise keeps a result that has its PN). Not for a structure with a
    per-code bias table (bias strategy `equalized`): the table is part of the design identity, so its mid code is
    measured on the table design.
    prev: the previous iteration's result, None at the first."""
    from . import flowopts
    if not flowopts.on(cell, 'hb_dedupe'):
        return False
    if knob is not None and _bias(knob).equalized and cell.get('equalize', True):
        return False
    return prev is None or _ok(prev)


def _realize_first(project, cell, knob, label):
    """The first measurement _realize makes for this design: (project at the mid code, label, noise). The gain recovery
    starts it ahead for its second verified probe (flow option recover_prune)."""
    prj = project
    if prj.get('bias_table'):
        prj = copy.deepcopy(prj)
        prj.pop('bias_table')
    mid = 2 ** (prj['registers']['main']['bits'] - 1)
    return _set_code(prj, main=mid, guess_hz=cell['f0_hz']), '%s-i%d' % (label, 0), _realize_noise(cell, knob, None)


def _realize(ex, project, cell, knob, split=0.5, max_iter=5, label='mid', p_frac=1.0):
    """Center f0 and hit the power target at the mid code. Returns (result, project).
    A per-code bias table is dropped: realize re-tunes the power knob; _equalize rebuilds the table afterwards."""
    if project.get('bias_table'):
        project = copy.deepcopy(project)
        project.pop('bias_table')
    f0 = cell['f0_hz']
    cap = cell['p_cap_mw'] * p_frac
    target = cell.get('p_target_frac', 0.92) * cap
    bits = project['registers']['main']['bits']
    mid = 2 ** (bits - 1)
    last = None
    last_project = None
    fails = 0
    nosc = 0
    widen = 0
    seen = set()
    # start/no-start bracket on the power knob: the nearest oscillating value whose power is above the cap and the
    # nearest value that did not start. A class-C core (Guo) draws far more power once oscillating than at DC, so
    # the power step can overshoot into no-start; the bracket is bisected instead of stepping back and forth
    osc_hi = None
    no_start_at = None
    accept = cell['p_cap_mw'] * p_frac * (1 + cell.get('p_tol', 0.10))
    good = []        # oscillating, centered states measured on the way (never lost to a later no-start)
    loose = []       # oscillating states off center after a ladder step (last resort)
    ladder = 0       # no-start ladder steps taken (at most realize_ladder_max, f0 held)
    ladder_max = int(cell.get('realize_ladder_max', REALIZE_LADDER_MAX))
    l_start = float(project['parameters']['L_scale'])
    prev = None      # the previous iteration's result (hb_dedupe: _realize_noise)

    def f_tol():
        # after a ladder step the design must be re-centered (tighter ladder_f_tol: several steps can drift the mid
        # code close to the general tolerance)
        t = float(cell.get('f_tol', 0.15))
        return min(t, float(cell.get('ladder_f_tol', REALIZE_LADDER_F_TOL))) if ladder else t

    def fallback(r, prj):
        # a later step that did not start must not discard a usable oscillating state measured earlier
        if not good:
            if loose:
                g = min(loose, key=lambda g: abs(g[0]['metrics']['frequency_hz'] / f0 - 1))
                ex.log('%s: no centered state after the ladder; the nearest oscillating one (%.4g GHz) is kept'
                       % (label, g[0]['metrics']['frequency_hz'] / 1e9))
                return g
            return r, prj
        within = [g for g in good if g[0]['metrics']['power_mw'] <= accept]
        if within:
            return min(within, key=lambda g: abs(g[0]['metrics']['power_mw'] - target))
        return min(good, key=lambda g: g[0]['metrics']['power_mw'])
    for it in range(max_iter + 5):
        if it >= max_iter + (3 if nosc else 0) + (2 if ladder else 0):
            break
        p = _set_code(project, main=mid, guess_hz=(last['metrics']['frequency_hz'] if _ok(last) else f0))
        measured_project = copy.deepcopy(project)
        sig = json.dumps(project['parameters'], sort_keys=True) + json.dumps(project['registers'], sort_keys=True)
        if sig in seen:
            break          # the previous step changed nothing: never simulate the same design twice
        seen.add(sig)
        with_noise = _realize_noise(cell, knob, prev)
        r = ex.measure(p, '%s-i%d' % (label, it), noise=with_noise)
        if with_noise and not _ok(r) and r.get('failure_class') not in NO_START + ('model_range',):
            # hb_dedupe: a failure that is not a no-start may come from the noise analysis; the realize decision is taken
            # on the HB alone, as before
            r = ex.measure(p, '%s-i%d-hb' % (label, it), noise=False)
        prev = r
        if not _ok(r) and r.get('failure_class') == 'model_range':
            # device outside the model's valid range: this direction is closed
            if last is not None:
                return last, last_project
            raise DesignInvalid('device geometry outside the PDK model range: %s' % (r.get('error') or '')[:160])
        if not _ok(r):
            fails += 1
            err = (r.get('error') or '').lower()
            no_start = r.get('failure_class') in ('no_oscillation', 'no_growing_mode')
            nosc += 1 if no_start else 0
            if fails > (6 if no_start else 3):
                return fallback(r, project)
            pdc = _failed_dc_power(ex, r)
            low_current = pdc is not None and pdc < 0.6 * target
            if no_start and osc_hi is not None:
                x = knob.get(project)
                no_start_at = x
                mid_x = (x + osc_hi) / 2
                if abs(mid_x - x) > _bias(knob).min_move(x):
                    project['parameters'][knob.kind] = round(mid_x, 6)
                    last = None
                    continue
            if low_current or no_start or 'oscillation' in err:
                # raise the gain without exceeding the power cap:
                # 1) power while there is headroom, 2) wider core at the same current (bias-voltage families),
                # 3) L x1.5 at the same f0 (gain -> Rp -> L; costs tuning range)
                before = knob.get(project)
                headroom = pdc is None or pdc < 0.85 * cap
                if low_current:
                    knob.record(before, pdc, project=project, mode='dc')
                    knob.step(project, pdc, target)
                elif headroom:
                    knob.step(project, None, target, failed=True)
                moved = abs(knob.get(project) - before) > 1e-6
                if not moved and _bias(knob).widen_for_gain and widen < 2:
                    widen += 1
                    _scale_param_legal(project, 'core_width_scale', 1.4)
                elif not moved:
                    # no-start ladder: L x1.5 at the same f0 (bank down by what the tank's bank share allows)
                    ladder += 1
                    if ladder > ladder_max:
                        ex.log('%s: no start after %d ladder steps (L x%.2f); realize stops (cell realize_ladder_max)'
                               % (label, ladder - 1, float(project['parameters']['L_scale']) / l_start))
                        return fallback(r, project)
                    stp = _ladder_step(project, cell, ex=ex if cell.get('ladder_measured_share', True) else None,
                                       label='%s-ladder%d' % (label, ladder))
                    if stp is None:
                        ex.log('%s: no start; the bank share left cannot raise L at the same f0; realize stops' % label)
                        return fallback(r, project)
                    if stp.get('refused'):
                        # the step would collapse the tuning range: the no-start stands
                        ex.log('%s: no start; ladder step %d refused: the trial tank scan TR %.1f %% (state %s) is below the '
                               'floor %.1f %% (L x%.3g, bank x%.3g, share %s): the step would collapse the tuning range; '
                               'realize stops' % (label, ladder, 100 * stp['tr_trial'],
                                                  'n/a' if stp.get('tr_state') is None else '%.1f %%' % (100 * stp['tr_state']),
                                                  100 * stp['tr_floor'], stp['L'], stp['bank'], stp.get('share')))
                        ex.__dict__.setdefault('ladder_refused', []).append(dict(stp, label=label, step=ladder))
                        return fallback(r, project)
                    ex.log('%s: no start, ladder step %d: L x%.3g, bank x%.3g (bank share %s, %s, f0 held)' % (
                        label, ladder, stp['L'], stp['bank'], 'unknown' if stp['share'] is None else '%.2f' % stp['share'],
                        stp.get('source')))
            elif r.get('guess_failure') and r.get('_generated'):
                pr = _probe(ex, r['_generated'], '%s-i%d' % (label, it))
                if pr.get('status') == 'measured':
                    fp = pr['frequency_hz']
                    project['parameters']['frequency_guess_ghz'] = round(fp / 1e9, 6)
                    if abs(fp / f0 - 1) > 0.01:
                        _lc_scale(project, (fp / f0) ** 2, split)
                        project['parameters']['frequency_guess_ghz'] = round(f0 / 1e9, 6)
                else:
                    knob.step(project, None, target, failed=True)
            else:
                project['parameters']['frequency_guess_ghz'] = round(f0 / 1e9 * (0.85 if fails == 1 else 1.15), 6)
            last = None
            continue
        last, last_project = r, measured_project
        m = r['metrics']
        f, pw = m['frequency_hz'], m['power_mw']
        knob.record(knob.get(project), pw, project=project)
        f_ok = abs(f / f0 - 1) <= f_tol()
        if f_ok:
            good.append((r, measured_project))
        elif ladder and abs(f / f0 - 1) <= cell.get('f_tol', 0.15):
            loose.append((r, measured_project))
        p_ok = cell.get('p_floor_frac', 0.85) * cap <= pw <= cap
        if f_ok and p_ok:
            return r, project
        if not p_ok:
            before = knob.get(project)
            if pw > cap:
                osc_hi = before
            knob.step(project, pw, target)
            if no_start_at is not None and (knob.get(project) - no_start_at) * knob.direction <= 0:
                # do not step back into the no-start region: bisect the start/no-start bracket
                project['parameters'][knob.kind] = round((before + no_start_at) / 2, 6)
            if abs(knob.get(project) - before) < 1e-6:
                # knob at its limit (e.g. vdc = VDD): power cannot move further; do not repeat the same design
                project['parameters'][knob.kind] = before
                if f_ok:
                    return r, measured_project
                p_ok = True
        if not f_ok:
            if ladder and _share_now(project, cell) is not None:
                _lc_scale_share(project, (f / f0) ** 2, split, _share_now(project, cell))
            else:
                _lc_scale(project, (f / f0) ** 2, split)
    if last is not None:
        # never pair a result with parameters changed after it was measured
        if (good or loose) and (last['metrics']['power_mw'] > accept or abs(last['metrics']['frequency_hz'] / f0 - 1) > f_tol()):
            return fallback(last, last_project)
        return last, last_project
    return fallback(r, project)


def _entry_on(ex, name, cell=None):
    """Does the measurement `name` of this cell go through the measure-layer entries (flow option measure_entry,
    flowopts.py; default: no)?"""
    from . import flowopts
    if cell is None:
        cell = getattr(ex, 'cell', None)
    # an executor without cell options (a helper called outside the cell flow, a stand-in of a test): the default
    return flowopts.measure_on(cell if isinstance(cell, dict) else {}, name)


def _entry_tools(name):
    """Refuse a measurement through the measure-layer entries when an executing tool is too old for it (the ledger
    callback and the time limit need VCO TB Generator 1.5.4 / Tank Scan Lab API 1.3): a clear error before the step
    measures anything, instead of a measurement that fails inside the step and is taken for a failed solver run."""
    from ..measure import scan as MS, tb as MT, tools
    what = 'the cell option measure_entry (%s)' % name
    if name in ('scan', 'gain'):
        tools.require('caplab', MS.TSL_CONTROL, what)
    else:
        tools.require('tbgen', MT.TBGEN_CONTROL, what)


def _entry_admit(ex=None):
    """The `before_run(kind, cwd)` of a measure-layer entry call: every solver process the entry starts is admitted
    by and charged to the cell ledger in effect (kernel.solver_budget, as run_bounded does for the earlier measurement
    code); a spent budget raises BudgetExhausted and the process does not start. The ledger is the one in scope, else
    the executor's own (a measurement started ahead in a worker thread, prefetch_gain, is outside every scope: the
    earlier loopgain child got the executor's ledger explicitly). Without a ledger nothing is charged."""
    from ..kernel import solver_budget as SB
    path = SB.current_path() or getattr(getattr(ex, 'solver_budget', None), 'path', None)

    def admit(kind, cwd):
        if path:
            SB.SolverBudget(path).reserve(kind, cwd, ['measure-entry', kind])
    return admit


# how a loop gain was measured (gain record `method`, PVT point `gain_method`; docs/RULES.md Startup gain)
GAIN_METHODS = {
    'loopgain': 'loopgain two-step (DC operating point + AC, terminal gm) at the HB frequency',
    'loopgain_peak': 'loopgain two-step at the Re Z21 peak of its sweep (no oscillation)',
    'tsl_f': 'Tank Scan Lab through measure.scan at a given frequency (the HB frequency)',
    'tsl_resonance': 'Tank Scan Lab through measure.scan at the tank resonance (no oscillation)'}


def _gain_by_entry(ex, project, cell=None):
    """Is the loop gain of this design measured through the measure-layer entry (measure.scan at the HB frequency)?
    Flow option measure_entry name `gain`, and the structure is not one whose loop gain keeps the earlier measurement
    (coefficient `gain_measure`, gainmodel.gain_measure: a per-structure fact of the gm definition, not a switch)."""
    if not _entry_on(ex, 'gain', cell):
        return False
    from . import gainmodel
    return gainmodel.gain_measure(project) == 'tsl'


def _entry_settle(ex=None):
    """The `after_run(kind, cwd, record)` of a measure-layer entry call, the pair of _entry_admit: the receipt the
    admission wrote into the run directory of the process (solver-process.json, state `reserved`) gets its terminal
    state (state, exit_code, stop_reason, start_epoch, elapsed_s, pid as far as the tool states it) and the ledger entry
    of the reservation is settled with it, as kernel.runner.run_bounded does for the earlier measurement code (METHODS,
    Cell solver accounting). A process without a reservation (no ledger in effect, a refused one) is left alone."""
    from ..kernel import solver_budget as SB

    def settle(kind, cwd, record):
        path = Path(cwd) / 'solver-process.json'
        try:
            receipt = read_json(path)
        except (OSError, ValueError):
            return
        if receipt.get('state') != 'reserved' or not receipt.get('reservation'):
            return
        receipt.update({k: record.get(k) for k in ('pid', 'exit_code', 'start_epoch', 'elapsed_s')})
        receipt.update(state=record.get('state') or 'finished', stop_reason=record.get('stop_reason'))
        if record.get('state') == 'failed':
            receipt['error'] = record.get('error') or 'the measure-layer call was interrupted'
        write_json(path, receipt)
        ledger = receipt.get('ledger')
        if ledger and Path(ledger).is_file():
            SB.SolverBudget(ledger).settle(receipt)
    return settle


def _entry_hooks(ex=None):
    """before_run / after_run of a measure-layer entry call: admission by and settlement in the cell ledger."""
    return {'before_run': _entry_admit(ex), 'after_run': _entry_settle(ex)}


def _scan_entry(ex, project, dest, codes, f_hint):
    """The tank scan of the given main codes through the measure-layer entry (measure.scan.scan on the design's own
    testbench), returned as tankscan_lab.scan returns it: {'codes': {code: vco.loopgain.v3 record}, 'processes',
    'runtime_s'}; the records also go to <dest>/code<c>/loopgain.json and a summary to <dest>/tankscan_lab.json. A scan
    that failed as a whole (solver crash, time limit, no solver) raises tankscan_lab.ScanError like the earlier scan."""
    from ..kernel.generator import generate
    from ..measure import compat as MC, scan as MS, tankscan_lab
    t0 = time.time()
    dest = Path(dest).resolve()
    if dest.exists() and any(dest.iterdir()):
        raise FileExistsError('output exists and is not empty: %s' % dest)
    dest.mkdir(parents=True, exist_ok=True)
    codes = [int(c) for c in codes]
    p0 = copy.deepcopy(project)
    p0['registers']['main']['value'] = codes[0]
    generate(p0, dest / 'design')
    try:
        out = MS.scan(dest / 'design', codes, out_dir=dest / 'measure', lock=ex.lock_command or False, f_hint=f_hint,
                      timeout_s=300, **_entry_hooks(ex))
    except MS.MeasureError as exc:
        raise tankscan_lab.ScanError(str(exc))
    broken = [c for c in out['codes'] if c['status'] != 'measured' and c['failure_class'] in MS.NOT_CACHED + ('cancelled',)]
    if broken:
        raise tankscan_lab.ScanError('tank scan failed (%s) in %s' % (broken[0]['failure_class'], broken[0].get('run_dir') or dest))
    records = MC.scan_records(out, dest / 'design')
    for c, rec in records.items():
        write_json(dest / ('code%d' % c) / 'loopgain.json', rec)
    runtime = time.time() - t0
    write_json(dest / 'tankscan_lab.json', {
        'schema': tankscan_lab.SCHEMA, 'entry': 'measure.scan', 'engine': out['tool'],
        'codes': {str(c): {k: v for k, v in rec.items() if k != 'devices'} for c, rec in records.items()},
        'grid': MS.sweep_options({}, f_hint), 'hints': out.get('hints'), 'run_dir': out.get('run_dir'),
        'measure': str(dest / 'measure'), 'processes': out['processes'], 'runtime_s': runtime})
    from . import evidence_pack
    return {'codes': records, 'processes': out['processes'], 'runtime_s': runtime, 'path': str(dest / 'tankscan_lab.json'),
            'table': evidence_pack.table_of(out)}


def _scan_key(project):
    p = copy.deepcopy(project)
    p['registers']['main'].pop('value', None)
    p['parameters'].pop('frequency_guess_ghz', None)
    return json.dumps(p, sort_keys=True, default=str)


TSL_CACHE_ENTRY = 'tsl-cache.json'     # per scan directory: the cache entry of that scan (the on-disk index of the cache)


def _tsl_key(project):
    import hashlib
    return hashlib.sha256(_scan_key(project).encode('utf-8')).hexdigest()


def _tsl_cache(ex):
    """Tank-scan cache of a cell (scan key hash -> {'codes': {code: record}, 'lo', 'hi', 'label'}): process-local, never
    part of the design state (state.json and every step's state_in carried it before: 18 MB per state of a real cell). It
    is rebuilt lazily from the entries the scans leave on disk (<workdir>/s###-<label>/scan/tsl-cache.json), so a resumed
    cell is served like the running one; a missing or unreadable entry only means that scan runs again."""
    rt = ex._rt() if hasattr(ex, '_rt') else None
    if rt is None:
        return ex.__dict__.setdefault('_tsl_local', {})       # a synthetic executor (tests)
    with rt.mutex:
        if rt.tsl is None:
            rt.tsl = {}
            for f in sorted(Path(ex.workdir).glob('s[0-9][0-9][0-9]*/scan/' + TSL_CACHE_ENTRY)):
                try:
                    d = read_json(f)
                    rt.tsl[d['key']] = {'codes': {int(c): r for c, r in d['codes'].items()}, 'lo': float(d['lo']),
                                        'hi': float(d['hi']), 'label': d['label']}
                except (OSError, ValueError, KeyError, TypeError):
                    continue
        return rt.tsl


def _tsl_store(ex, scan_dir, key, entry):
    """Write one cache entry next to its scan (the disk index _tsl_cache reads); never fails the flow."""
    try:
        write_json(Path(scan_dir) / TSL_CACHE_ENTRY, {'schema': 'vco.tsl.cache.v1', 'key': key, 'label': entry['label'],
                                                     'lo': entry['lo'], 'hi': entry['hi'],
                                                     'codes': {str(c): r for c, r in entry['codes'].items()}})
    except (OSError, TypeError, ValueError) as exc:
        try:
            ex.log('tank-scan cache entry not written: %s' % str(exc)[:120])
        except Exception:  # noqa: BLE001
            pass


def tsl_cache_adopt(ex, legacy):
    """Entries of a design state written before the cache left it (Executor._tsl_cache keyed by the full scan key):
    taken into the process-local cache so that such a cell resumes without re-scanning."""
    import hashlib
    cache = _tsl_cache(ex)
    for k, v in (legacy or {}).items():
        try:
            cache.setdefault(hashlib.sha256(str(k).encode('utf-8')).hexdigest(), v)
        except (TypeError, ValueError):
            continue


def _evidence(ex, fn, *a, **k):
    """Append to the cell's evidence pack (<workdir>/evidence); never fails the flow."""
    try:
        from . import evidence_pack
        getattr(evidence_pack, fn)(Path(ex.workdir) / 'evidence', *a, **k)
    except Exception as exc:          # pragma: no cover - evidence must not stop sizing
        try:
            ex.log('evidence pack: %s failed: %s' % (fn, str(exc)[:120]))
        except Exception:
            pass


def _label_parts(label):
    import re as _re
    m = _re.match(r'^(\D*?)(\d+)', label or '')
    return (int(m.group(2)) if m else None), (label.split('-')[0] if label else None)


@executor_scope
def _scan(ex, project, code, f_hint, label, gm_given=None, off_only=False):
    """Small-signal tank scan of one bank code: resonance, Rp and startup gain/margin there, at the
    DC operating point. Seconds instead of an HB run; never needs oscillation. With the Tank Scan Lab engine one
    Spectre process scans the requested code together with every main code (end codes only with cell
    scan_all_codes=False or $VCO_SCAN_ALL_CODES=0); the
    other codes of the same design are served from that run (gm_given/off_only are not needed: every record carries
    gm, Z21 and margin). Every scanned code goes to the evidence pack."""
    if scan_engine(ex) == 'tank-scan-lab':
        r = _scan_tsl(ex, project, code, f_hint, label)
        if r is not False:
            return r
    from ..kernel.generator import generate
    from ..measure import loopgain
    n = len(list(ex.workdir.glob('s[0-9][0-9][0-9]*'))) + 1
    dest = ex.workdir / ('s%03d-%s' % (n, label))
    try:
        generate(_set_code(project, main=code, guess_hz=f_hint), dest)
    except (ValueError, FileNotFoundError) as exc:
        raise DesignInvalid(str(exc))
    loopgain.LOCK = ex.lock_command
    ex.lg_used += 1
    try:
        r = loopgain.run(dest, dest / 'scan', f_hz=f_hint, timeout_s=300, span=4.0, points=300, at_peak=True, merge_rule=True,
                         gm_given=gm_given, off_only=off_only)
    except (KeyboardInterrupt, SystemExit):
        raise
    except BudgetExhausted:
        raise
    except Exception as exc:          # a scan failure must not stop sizing; HB takes over
        from ..kernel.runner import SolverInterrupted
        if isinstance(exc, SolverInterrupted):
            raise
        ex.log('%s scan failed: %s' % (label, str(exc)[:160]))
        return None
    finally:
        loopgain.LOCK = None
    r = dict(r, engine='legacy', _path=str(dest / 'scan' / 'loopgain.json'))
    it, step = _label_parts(label)
    _evidence(ex, 'add_tank', _set_code(project, main=code), {code: r}, label=label, iteration=it, step=step, f_hint=f_hint)
    return r


def _scan_tsl(ex, project, code, f_hint, label):
    """Tank Scan Lab engine for _scan; False = not applicable (fall back to legacy), None = scan failed."""
    from ..measure import tankscan_lab
    if _entry_on(ex, 'scan'):
        _entry_tools('scan')
    cache = _tsl_cache(ex)
    key = _tsl_key(project)
    hit = cache.get(key)
    if hit is not None and code in hit['codes'] and hit['lo'] <= f_hint <= hit['hi']:
        r = hit['codes'][code]
        ex.log('%s scan: served by %s (same design, one Spectre run for its codes)' % (label, hit['label']))
        return r
    top = 2 ** int(project['registers']['main']['bits']) - 1
    cell = getattr(ex, 'cell', None) or {}
    # every main code by default: one process scans all codes (a modest cost over the end codes alone and less than
    # the legacy end-code scan), so a failed design keeps its per-code gm/Rp/loss split
    all_codes = cell.get('scan_all_codes', os.environ.get('VCO_SCAN_ALL_CODES', '1') not in ('0', 'false', 'no'))
    codes = list(range(top + 1)) if all_codes else sorted({0, top, int(code)})
    if int(code) != codes[0]:
        codes.remove(int(code))
        codes.insert(0, int(code))
    n = len(list(ex.workdir.glob('s[0-9][0-9][0-9]*'))) + 1
    dest = ex.workdir / ('s%03d-%s' % (n, label))
    tankscan_lab.LOCK = ex.lock_command
    ex.lg_used += 1
    lo, hi = f_hint / 1.5, f_hint * 1.5
    try:
        if _entry_on(ex, 'scan'):
            # flow option measure_entry: the same scan through the measure-layer entry (same window: f_hint / 6 .. x 6)
            out = _scan_entry(ex, _set_code(project, main=code, guess_hz=f_hint), dest / 'scan', codes, f_hint)
        else:
            out = tankscan_lab.scan(_set_code(project, main=code, guess_hz=f_hint), dest / 'scan', codes, lo, hi, timeout_s=300)
    except (KeyboardInterrupt, SystemExit, BudgetExhausted):
        raise
    except tankscan_lab.ScanError as exc:
        if 'legacy' in str(exc) or 'changes the circuit' in str(exc):  # structure outside the engine's scope
            ex.log('%s scan: Tank Scan Lab engine not applicable (%s); legacy scan' % (label, str(exc)[:120]))
            import shutil as _sh
            _sh.rmtree(dest, ignore_errors=True)
            return False
        ex.log('%s scan failed: %s' % (label, str(exc)[:160]))
        return None
    except (ValueError, FileNotFoundError) as exc:
        if 'Design validation' in str(exc) or isinstance(exc, FileNotFoundError):
            raise DesignInvalid(str(exc))
        ex.log('%s scan failed: %s' % (label, str(exc)[:160]))
        return None
    except Exception as exc:
        from ..kernel.runner import SolverInterrupted
        if isinstance(exc, SolverInterrupted):
            raise
        ex.log('%s scan failed: %s' % (label, str(exc)[:160]))
        return None
    finally:
        tankscan_lab.LOCK = None
    recs = {}
    for c, r in out['codes'].items():
        r = dict(r, _path=str(dest / 'scan' / ('code%d' % c) / 'loopgain.json'))
        recs[c] = r if r.get('valid') or r.get('f_hz') else None
    write_json(dest / 'scan' / 'loopgain.json', out['codes'][int(code)])   # the requested code, legacy location
    cache[key] = {'codes': recs, 'lo': lo / 4 * 1.5, 'hi': hi * 4 / 1.5, 'label': label}
    _tsl_store(ex, dest / 'scan', key, cache[key])
    it, step = _label_parts(label)
    # a scan of the measure-layer entry: its rows go to the long table of the cell and the three files are formed from them
    _evidence(ex, 'add_tank', project, out['codes'], label=label, iteration=it, step=step, f_hint=f_hint, table=out.get('table'))
    ex.log('%s scan (Tank Scan Lab%s, codes %s, %d process(es), %.0f s)' % (
        label, ' through the measure entry' if _entry_on(ex, 'scan') else '', ','.join(map(str, codes)), out['processes'],
        out['runtime_s']))
    return recs.get(int(code))


def _higher_vdds(project):
    """Supplies above the design's VDD for a structure that does not start: the PDK nominal core
    supply and its +10 % maximum (binding vdd_nominal / vdd_max), ascending; empty if the binding states neither."""
    from ..kernel.generator import resolve_project
    try:
        b = resolve_project(copy.deepcopy(project)).get('binding') or {}
    except Exception:
        return []
    v0 = float(project['parameters']['vdd'])
    vals = [b.get('vdd_nominal'), b.get('vdd_max')]
    return sorted({round(float(v), 4) for v in vals if v is not None and float(v) > v0 + 1e-6})


def _stop_supplies(project, cell):
    """The supplies above the design's own that the flow may still try (estimated on a presize conflict, required by the
    early power stop): none when VDD is fixed, the design levels above it when VDD is free (binding vdd_design), else the
    PDK's higher supplies (docs/RULES.md Supply)."""
    from .cellflow import _supply_up
    return _supply_up(project, cell or {})


PRESIZE_TR_FACTOR = 1.2          # presize TR target / TR_min when TR_min is the spec itself (no design margin)
PRESIZE_TR_FACTOR_MARGIN = 1.05  # ... when TR_min already carries the design margin (cellflow._setup, tr_min_spec)


def presize_tr_factor(cell):
    """Presize TR target / TR_min: the cell's tr_target_factor, else 1.05 when TR_min already is the design target
    (tr_min_spec with a positive tr_design_margin, docs/RULES.md Tuning range), else 1.2. 1.2 on top of the design margin
    aims the tank scan far above the spec TR; at high frequency such a bank takes most of the tank C, the L falls
    several-fold and the base design may not start."""
    if cell.get('tr_target_factor') is not None:
        return float(cell['tr_target_factor'])
    margin = float(cell.get('tr_design_margin') or 0.0) if cell.get('tr_min_spec') is not None else 0.0
    return PRESIZE_TR_FACTOR_MARGIN if margin > 0 else PRESIZE_TR_FACTOR


def presize_tr_target(cell):
    """The TR the tank scan (presize) aims at, before the scan-to-HB offset."""
    return float(cell.get('tr_min', 0.30)) * presize_tr_factor(cell)


def _keep_aux_switch(project, s0, a0):
    """The pre-tune measures and tunes the main bank only; bank_switch_scale also scales the aux bank's switches, so the
    aux switch is compensated (aux_switch_scale = a0 x s0/s) and keeps its starting width per capacitance (otherwise a
    narrower main switch also lowers the aux bank's Q and the scan gain at the same TR)."""
    par = project['parameters']
    if 'aux' not in project.get('registers', {}):
        return
    s = float(par.get('bank_switch_scale', 1.0))
    if s > 0 and abs(s / float(s0) - 1) > 1e-9:
        par['aux_switch_scale'] = round(float(a0) * float(s0) / s, 6)


@executor_scope
def _bank_pretune(ex, project, cell, tag):
    """Bank pre-tune before the tank scan (vco_studio/measure/bankpre.py, docs/METHODS.md): the main bank alone, bank-ac at
    f0 over its end codes, searches switch width and bias resistance; sets bank_switch_scale/bank_bias_r_scale of
    project in place and records every trial in absolute device terms (evidence/bank_tune.csv). Cached per bank logic
    level and starting point; a failed measurement keeps the starting values."""
    from ..measure import bankpre
    from ..kernel.generator import generate, bank_logic_vdd, resolve_project, make_graph
    from ..measure.characterize import bank_ac
    if not bankpre.enabled(cell) or 'main' not in project['registers']:
        return None
    if _entry_on(ex, 'bank', cell):
        _entry_tools('bank')
    par = project['parameters']
    s0, r0 = float(par.get('bank_switch_scale', 1.0)), float(par.get('bank_bias_r_scale', 1.0))
    a0 = float(par.get('aux_switch_scale', 1.0))
    try:
        vb = bank_logic_vdd(resolve_project(copy.deepcopy(project)))
    except Exception:
        vb = float(par['vdd'])
    cache = ex.__dict__.setdefault('_bank_pretune_cache', {})
    # objective: the tank Rp the bank allows at the TR the tank scan will aim at (presize target) with the
    # inductor Q of the cell (bankpre.rp_rel)
    tr_model = presize_tr_target(cell)
    q_l = float(cell.get('q_target', 20.0))
    key = json.dumps([round(vb, 4), s0, r0, cell['f0_hz'], round(tr_model, 6), q_l])   # the bank sees only its logic level
    if key in cache:
        par['bank_switch_scale'], par['bank_bias_r_scale'] = cache[key]['switch'], cache[key]['r']
        _keep_aux_switch(project, s0, a0)
        return dict(cache[key]['info'], cached=True)
    bits = int(project['registers']['main']['bits'])
    top = 2 ** bits - 1
    f0 = float(cell['f0_hz'])
    target = bankpre.ratio_target(cell.get('tr_min', 0.3))
    rows, trials_abs = [], []
    # flow option redesign_warm: one bank-ac measurement per bank setting (s, r, codes) of the cell. A PVT TR redesign
    # searches the same bank against another C-ratio window; the settings it visits again are not measured again
    from . import flowopts
    mcache = ex.__dict__.setdefault('_bank_ac_cache', {}) if flowopts.on(cell, 'redesign_warm') else None

    def measure(s, r, codes=(0, top)):
        n = len(list(ex.workdir.glob('b[0-9][0-9][0-9]*'))) + 1
        d = ex.workdir / ('b%03d-%s-bank-s%.3g-r%.3g' % (n, tag, s, r))
        prj = copy.deepcopy(project)
        prj['parameters'].update(bank_switch_scale=round(s, 6), bank_bias_r_scale=round(r, 6))
        prj['registers']['main']['value'] = top // 2
        row = {'label': d.name, 'bank': 'main', 'bits': bits, 'f0_hz': f0, 'vdd': par['vdd'], 'vdd_bank': vb,
               'c_ratio_target': round(target, 3), 'c_ratio_window_max': round(bankpre.window_max(target), 3), 'tr_model': round(tr_model, 4), 'q_inductor_model': q_l,
               'p_bank_switch_scale': round(s, 6), 'p_bank_bias_r_scale': round(r, 6),
               'p_bank_cap_scale': par.get('bank_cap_scale'), 'chosen': 0}
        mkey = None
        if mcache is not None:
            import hashlib
            mkey = hashlib.sha256(json.dumps([_scan_key(prj), list(codes), f0], sort_keys=True, default=str).encode()).hexdigest()
            hit = mcache.get(mkey)
            if hit is not None:
                summ = copy.deepcopy(hit['summ'])
                row.update(hit['row'], label=hit['label'], reused=1)
                rel = bankpre.rp_rel(summ, tr_model, q_l)
                row['rp_rel'] = round(rel, 4) if rel is not None else None
                rows.append(row)
                ex.log('%s bank pre-tune s=%.3g r=%.3g: reused %s (C ratio %s, Q %s..%s, Rp/ideal %s at TR %.1f %%)' % (
                    tag, s, r, hit['label'], row.get('c_ratio'), row.get('q_min'), row.get('q_max'), row.get('rp_rel'), 100 * tr_model))
                return summ
        try:
            generate(prj, d / 'gen')
            graph = read_json(d / 'gen' / 'graph.json')
            row.update(bankpre.unit_summary(graph, read_json(d / 'gen' / 'binding.json')))
            ex.lg_used += 1
            if _entry_on(ex, 'bank', cell):
                # flow option measure_entry: the BANK_AC test of the testbench, every code in one AC run per frequency
                from ..measure import compat as MC, tb as MT
                out = MT.run_tests(d / 'gen', 'BANK_AC', [{'f_hz': f} for f in (0.9 * f0, f0, 1.1 * f0)], out_dir=d / 'measure',
                                   lock=ex.lock_command or False, timeout_s=180, **_entry_hooks(ex))
                _table_keep(ex, out)
                res = {'rows': MC.bank_rows(out, 'main', codes)}
            else:
                res = bank_ac(d / 'gen', d / 'bankac', bank='main', codes=list(codes), frequencies_hz=[0.9 * f0, f0, 1.1 * f0],
                              timeout_s=180, lock_command=ex.lock_command)
            summ = bankpre.summarize(res.get('rows') or [], 'main', bits, f0)
        except (KeyboardInterrupt, SystemExit, BudgetExhausted):
            raise
        except Exception as exc:
            row['error'] = str(exc)[:200]
            rows.append(row)
            ex.log('%s bank pre-tune s=%.3g r=%.3g failed: %s' % (tag, s, r, str(exc)[:120]))
            return None
        finally:
            for sub in (d / 'bankac').glob('code_*') if (d / 'bankac').exists() else []:
                shutil.rmtree(sub / 'psf', ignore_errors=True)
        if summ:
            q = summ['q']
            row.update({k: (round(v, 4) if isinstance(v, float) else v) for k, v in summ.items() if k in (
                'cmax_ff', 'cmin_ff', 'c_ratio', 'dc_lsb_ff', 'q_min', 'q_max', 'q_ratio')})
            row.update(q_code0=round(q.get(0), 3) if q.get(0) else None, q_top=round(q.get(top), 3) if q.get(top) else None,
                       q_mid=round(q.get(top // 2), 3) if q.get(top // 2) else None)
            rel = bankpre.rp_rel(summ, tr_model, q_l)
            row['rp_rel'] = round(rel, 4) if rel is not None else None
            if mkey is not None:
                # the measured part of the row (unit devices, C, Q); the target columns are those of the asking search
                keep = {k: v for k, v in row.items() if k not in ('label', 'c_ratio_target', 'c_ratio_window_max', 'tr_model',
                                                                 'q_inductor_model', 'rp_rel', 'chosen', 'vdd')}
                mcache[mkey] = {'summ': copy.deepcopy(summ), 'row': keep, 'label': d.name}
        rows.append(row)
        ex.log('%s bank pre-tune s=%.3g r=%.3g: C ratio %s, Q %s..%s, Rp/ideal %s at TR %.1f %%' % (
            tag, s, r, row.get('c_ratio'), row.get('q_min'), row.get('q_max'), row.get('rp_rel'), 100 * tr_model))
        return summ
    # the bias resistance is searched in ohm on an absolute grid (bankpre.search_r): the unit's resistance at the
    # start parameter r0 gives the ohm per unit of bank_bias_r_scale; PDK overrides binding bank_tuning
    # bias_r_min_ohm / bias_r_max_ohm
    r_base, r_lim = None, {}
    try:
        g0, q0 = make_graph(copy.deepcopy(project))
        r_now = bankpre.unit_summary(g0, q0['binding']).get('bias_r_ohm')
        r_base = float(r_now) / r0 if r_now and r0 > 0 else None
        bt = (q0['binding'].get('bank_tuning') or {}) if isinstance(q0.get('binding'), dict) else {}
        r_lim = {k: float(bt['bias_' + k]) for k in ('r_min_ohm', 'r_max_ohm') if bt.get('bias_' + k)}
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception as exc:
        ex.log('%s bank pre-tune: bias resistance of the unit not resolved (%s); r in units of %.0f ohm' % (
            tag, str(exc)[:80], bankpre.R_GRID_OHM))
    try:
        best, trials = bankpre.search(measure, s0, r0, target, tr=tr_model, q_l=q_l, r_base_ohm=r_base, **r_lim)
    except BudgetExhausted:
        raise
    info = {'target_c_ratio': round(target, 3), 'c_ratio_window_max': round(bankpre.window_max(target), 3), 'tr_model': round(tr_model, 4), 'q_inductor_model': q_l,
            'start': {'bank_switch_scale': s0, 'bank_bias_r_scale': r0,
                      'bias_r_ohm': round(r_base * r0, 1) if r_base else None}, 'trials': len(rows)}
    if best and best[2]:
        s, r, summ = best
        # the chosen setting with the mid code too: the Q flatness over the codes is recorded on three codes
        full = measure(s, r, codes=(0, top // 2, top)) or summ
        par['bank_switch_scale'], par['bank_bias_r_scale'] = round(s, 6), round(r, 6)
        _keep_aux_switch(project, s0, a0)
        rows[-1]['chosen'] = 1
        info.update(chosen={'bank_switch_scale': par['bank_switch_scale'], 'bank_bias_r_scale': par['bank_bias_r_scale'],
                            'aux_switch_scale': par.get('aux_switch_scale'), 'bias_r_ohm': rows[-1].get('bias_r_ohm')},
                    unit={k: rows[-1].get(k) for k in ('switch_model', 'switch_l_um', 'switch_w_finger_um', 'switch_nf',
                                                         'switch_m', 'switch_w_total_um', 'bias_r_ohm', 'cap_model',
                                                         'cap_geometry', 'cap_series', 'dc_lsb_ff')},
                    c_ratio=full.get('c_ratio'), q_min=full.get('q_min'), q_max=full.get('q_max'), q_ratio=full.get('q_ratio'),
                    rp_rel=bankpre.rp_rel(full, tr_model, q_l),
                    meets={'c_ratio': bool(full.get('c_ratio') and full['c_ratio'] >= target),
                           'q_flat': bool(full.get('q_ratio') and full['q_ratio'] <= bankpre.Q_RATIO_MAX)})
    else:
        info['error'] = 'no bank measurement; starting values kept'
    try:
        bankpre.write_rows(Path(ex.workdir) / 'evidence' / 'bank_tune.csv', rows)
    except OSError:
        pass
    cache[key] = {'switch': par.get('bank_switch_scale', s0), 'r': par.get('bank_bias_r_scale', r0), 'info': info}
    return info


PRESIZE_START_MARGIN = 1.0      # scan margin G_neg/G_loss at which the core starts (oscpower.M_START): below it no HB start
PRESIZE_TR_NEAR = 0.01          # a TR this close below TR_min (absolute) counts as met in the ranking (TR repair closes it)


def presize_rank(c5, p_feas, tr_eff, tr_min, margin):
    """Rank of a scanned presize state (larger is better), lexicographic:
    centered (5 %), power feasible, startup credible (margin >= PRESIZE_START_MARGIN), TR met within PRESIZE_TR_NEAR,
    then a score: the margin when the TR is met; else the normalized TR (+ margin) when the start is credible; else the
    margin. Before: 'feasible' (centered, power, TR met) came first and ranked by margin, so a state that met the TR
    with a margin of 0.37 (loop gain 0.75, no start) beat a centered state with margin 1.24 and TR 39 %; an
    off-center state outranked a centered power-conflict one."""
    credible = margin >= PRESIZE_START_MARGIN
    tr_near = tr_eff >= tr_min - PRESIZE_TR_NEAR
    if credible and tr_near:
        score = margin
    elif credible:
        score = min(tr_eff / tr_min, 1) + min(margin / 2, 1)
    else:
        score = margin
    return (bool(c5), bool(p_feas), bool(credible), bool(tr_near), round(float(score), 6))


def bank_share_mid(lo, hi):
    """Share of the switched arrays (main + aux, both scale with bank_cap_scale) in the tank C at the band-center code,
    from the lowest/highest-code scans (Tank Scan Lab breakdown C, C_eff): (C_arr,lo + C_arr,hi) / (C_lo + C_hi)."""
    def parts(r):
        t = (r or {}).get('tsl') or {}
        c = t.get('C_eff_F')
        arr = [b.get('C_F') for k, b in ((r or {}).get('breakdown') or {}).items() if k.startswith('array') and isinstance(b, dict)]
        arr = [float(x) for x in arr if isinstance(x, (int, float))]
        return (sum(arr), float(c)) if arr and isinstance(c, (int, float)) and c > 0 else (None, None)
    a1, c1 = parts(lo)
    a2, c2 = parts(hi)
    if a1 is None or a2 is None:
        return None
    return round(min(max((a1 + a2) / (c1 + c2), 0.0), 0.99), 4)


def _presize(ex, project, cell, max_scans=8, knob=None):
    """Design flow before any HB, solved from tank scans of the lowest and highest code.
    Model per code: 1/(L f^2) ~ C(code) = c + s*b(code), s = bank_cap_scale, c = fixed C (C0, devices, parasitics).
    Two scans at different s identify (c, b) for both codes; then L and s are solved so that the band center is f0 and
    TR = presize_tr_factor(cell)*tr_min (1.05 x the design TR; 1.2 without a design margin). Every scan is taken at the target power (DC power of the scan, steered with the structure's power
    knob first), so the startup margin is the one of the delivered power (a margin found at a much higher power is lost
    when HB cuts the power to the target). The governing margin (target 2 = loop gain 4) is the lowest code's; for vdc structures the
    per-code bias table later equalizes the codes to the mid gain, so the mean of the lowest/highest code margins
    governs. A low margin is raised with a wider core at the same power (vdc structures); width-power structures have
    no free gain knob here (the gain recovery tries L/winding). HB re-tunes the power for the oscillating state."""
    f0 = cell['f0_hz']
    tr_min = cell.get('tr_min', 0.30)
    # scan TR can read low against HB: a measured offset (HB - scan, from the base
    # design) corrects the target and the feasibility test; 0 before any HB
    tr_off = float(cell.get('tr_scan_offset', 0.0))
    tr_t = max(tr_min * 0.8, tr_min * presize_tr_factor(cell) - tr_off)   # 1.03 in the gain recovery
    top = 2 ** project['registers']['main']['bits'] - 1
    steps, pts = [], []
    seen = set()
    snaps = []              # (rank, it, parameters) of every scanned state: the best one is returned
    hold_L = bool(cell.get('presize_hold_L'))
    converged = False
    # oscillating-power model (self-biased CMOS, design_recipe.osc_power): size the core for the predicted HB power, not
    # the DC power of the scan (several times the DC power for a hard-starting core)
    yr, bscale = None, None
    if knob is not None and _bias(knob).osc_power and cell.get('osc_power_model', True):
        from . import oscpower
        yr, bscale = _osc_model(project)
        if _osc_model_hint(project):
            ex.log('presize: ' + oscpower.HINT)
    for it in range(max_scans):
        key = tuple(round(float(project['parameters'].get(k, 0)), 6) for k in ('L_scale', 'bank_cap_scale', 'aux_cap_scale', 'core_width_scale', 'vdc'))
        if key in seen:
            # the last update was clipped to the same legal point (e.g. bank at the PDK minimum): a repeat scan adds
            # no information; stop and leave the rest to HB
            ex.log('presize %d: parameters unchanged by the last update (PDK/legal limit); stop' % it)
            steps.append({'it': it, 'stopped': 'parameters unchanged (legal limit)'})
            break
        seen.add(key)
        lo = _scan(ex, project, 0, f0 * (1 - tr_min / 2), 'pre%d-lo' % it)
        if not lo or not lo.get('Rp_diff_ohm'):
            break
        hi = _scan(ex, project, top, f0 * (1 + tr_min / 2), 'pre%d-hi' % it, gm_given=lo.get('terminal_gm'))
        if not hi:
            break
        f_lo, f_hi = lo['f_hz'], hi['f_hz']
        if f_hi <= f_lo:
            ex.log('presize %d: highest code resonates below the lowest (%.3f <= %.3f GHz); left to HB' % (it, f_hi / 1e9, f_lo / 1e9))
            break
        center = (f_lo + f_hi) / 2
        tr = (f_hi - f_lo) / center
        margin = lo.get('margin') or 0
        if knob is not None and _bias(knob).equalized and hi.get('margin'):
            margin = (margin + hi['margin']) / 2          # equalized by the per-code bias table (_equalize)
        pdc = lo.get('dc_power_mw')
        p_target = cell.get('p_target_frac', 0.92) * cell['p_cap_mw']
        p_ok = pdc is None or knob is None or abs(pdc / p_target - 1) <= 0.15
        p_feas = p_ok
        osc = None
        if yr and pdc:
            x = oscpower.from_scan(lo, hi, project['parameters']['vdd'], yr, top, cal=bscale)
            osc = oscpower.plan(x, p_target, cell['p_cap_mw']) if x else None
        if osc is not None:
            # centered (Rp settled): the width is where the plan puts it (target oscillating power, never below the
            # acceptance margin); off center the supply-limited power still moves with L, so only a current-limited core
            # is steered (by its predicted oscillating power)
            osc['centered'] = abs(center / f0 - 1) < 0.10
            if osc['centered']:
                p_ok = abs(osc['width_scale'] - 1) <= 0.08
            else:
                p_ok = osc['regime'] == 'supply-limited' or abs(osc['p_osc_pred_mw'] / p_target - 1) <= 0.15
            p_feas = p_ok and not osc['conflict'] and osc['p_osc_plan_mw'] <= 1.15 * p_target
        L = float(project['parameters']['L_scale'])
        s = float(project['parameters']['bank_cap_scale'])
        pts.append((L, s, 1 / (L * f_lo ** 2), 1 / (L * f_hi ** 2)))
        steps.append({'it': it, 'f_lo_ghz': round(f_lo / 1e9, 4), 'f_hi_ghz': round(f_hi / 1e9, 4), 'tr_pct': round(100 * tr, 1),
                      'margin_governing': round(margin, 3), 'margin_lowest': round(lo.get('margin') or 0, 3),
                      'gm_rp_lowest': lo.get('gm_Rp_ext'), 'gm_z21_lowest': lo.get('gm_Z21_ext'), 'gm_z21_highest': hi.get('gm_Z21_ext'),
                      'rp_lowest_ohm': lo.get('Rp_diff_ohm'), 'dc_power_mw': pdc, 'power_target_mw': p_target,
                      'params': {k: project['parameters'].get(k) for k in ('L_scale', 'bank_cap_scale', 'core_width_scale', 'vdc')}})
        if osc is not None:
            steps[-1].update(p_osc_pred_mw=osc['p_osc_pred_mw'], osc_power=osc)
            ex.log('presize %d: predicted oscillating power %.2f mW (%s, %.1f x DC), plan width x%.2f, min power to start %.2f / '
                   'accept %.2f mW%s' % (it, osc['p_osc_pred_mw'], osc['regime'], osc['ratio_osc_dc'], osc['width_scale'],
                                         osc['p_min_start_mw'], osc['p_min_accept_mw'], ' CONFLICT' if osc['conflict'] else ''))
        ex.log('presize %d: band %.3f-%.3f GHz TR %.1f %% margin %.2f gm*Z21@lowest %.2f P_dc %.2f mW' % (
            it, f_lo / 1e9, f_hi / 1e9, 100 * tr, margin, lo.get('gm_Z21_ext') or -1, pdc or -1))
        c5 = abs(center / f0 - 1) < 0.05
        steps[-1]['p_feasible'] = bool(p_feas)
        if ((lo.get('tsl') or {}).get('C_eff_F') and (hi.get('tsl') or {}).get('C_eff_F')):
            steps[-1]['bank_share_mid'] = bank_share_mid(lo, hi)
        snaps.append((presize_rank(c5, p_feas, tr + tr_off, tr_min, margin), it, copy.deepcopy(project['parameters'])))
        if len(snaps) >= 2 and not hold_L:
            prev = steps[-2]
            if ('margin_governing' in prev and tr * 100 - prev['tr_pct'] < 1.0 and prev['tr_pct'] < 100 * tr_min
                    and margin < 0.8 * prev['margin_governing'] and p_ok):
                # the bank grew but TR hardly moved while the margin fell: the TR target is out of reach of this tank
                ex.log('presize %d: TR %.1f %% barely moves while the margin falls; stop' % (it, 100 * tr))
                steps.append({'it': it, 'stopped': 'TR saturated (fixed C), margin falling'})
                break
        if not p_ok and osc is not None:
            # the core width from the oscillating-power plan (centered) or the predicted power (off center, current-limited)
            before = knob.get(project)
            knob.record(before, pdc, project=project, mode='dc')
            f = osc['width_scale'] if osc['centered'] else osc['width_scale_power']
            project['parameters'][knob.kind] = round(min(max(before * f, before * 0.4, 0.05), before * 2.5), 6)
            if abs(knob.get(project) - before) > 1e-6:
                pts = []
                continue
        elif not p_ok:
            # power first: the margin and (for width-power structures) the device capacitance depend on it. A vdc step
            # barely moves the tank, so the band step below is taken in the same iteration; a width step changes the
            # device capacitance: re-identify with the next scan.
            before = knob.get(project)
            knob.record(before, pdc, project=project, mode='dc')
            knob.step(project, pdc, p_target)
            if abs(knob.get(project) - before) > 1e-6 and _bias(knob).rescan_after_power_step:
                pts = []
                continue
        if hold_L:
            # a probe that holds its L (L-up gain probe): only the power is steered here; HB re-centers with the bank
            if p_ok:
                converged = True
                break
            continue
        c_ok = abs(center / f0 - 1) < 0.03
        tf = presize_tr_factor(cell)
        # default: any TR in [1.05, 1.6] x TR_min is kept; an explicit lower target (the gain recovery's TR-margin probe)
        # is solved to that target, otherwise a base TR of 36 % would leave L unchanged
        tr_ok = (tr_min * 1.05 <= tr <= tr_min * 1.6) if tf >= 1.2 else (abs(tr / tr_t - 1) <= 0.04)
        if osc is not None and osc['conflict'] and tf >= 1.2:
            # power/startup conflict: the minimum power falls with Rp, so the TR target is solved (largest L the tuning
            # range allows) instead of accepting any TR up to 1.6 x TR_min (otherwise a design can stop far above the TR target)
            tr_ok = abs(tr / tr_t - 1) <= 0.04
        g_ok = margin >= 2.0
        if c_ok and tr_ok and g_ok and p_ok:
            converged = True
            break
        if c_ok and tr_ok and not g_ok and p_ok:
            if knob is not None and _bias(knob).widen_for_gain and float(project['parameters'].get('core_width_scale', 1)) < 8:
                # wider core at the same power (the next scan re-steers the bias): higher gm/Id
                _scale_param_legal(project, 'core_width_scale', min(max((2.0 / max(margin, 0.3)) ** 0.5, 1.15), 1.6))
                pts = []                     # device capacitance changed: re-identify c
                continue
            # no free gain knob before HB (gain recovery). Not 'converged': the best scanned state is returned, which may
            # be an earlier one with more margin (a later scan can end below the start margin of an earlier one)
            break
        if c_ok and tr_ok:
            continue                         # only the power moved (vdc): re-scan
        svals = sorted({round(p[1], 9) for p in pts})
        if len(svals) < 2:
            # identification step: move the bank alone (towards the TR target); a bank held at the PDK minimum cannot
            # identify b, so then re-center with L alone (keeps the C ratio, hence TR) and try again (a template far
            # below f0 with the bank at its minimum)
            applied = _scale_param_legal(project, 'bank_cap_scale', min(max(tr_t / max(tr, 1e-3), 0.6), 1.6), also=('aux_cap_scale',))
            if abs(applied - 1) < 0.02 and not c_ok:
                project['parameters']['L_scale'] = round(float(project['parameters']['L_scale']) * (center / f0) ** 2, 6)
                pts = []
            continue
        # least squares per code on the points measured with the current core: y = c + s*b
        def fit(idx):
            n = len(pts)
            sx = sum(p[1] for p in pts); sy = sum(p[idx] for p in pts)
            sxx = sum(p[1] ** 2 for p in pts); sxy = sum(p[1] * p[idx] for p in pts)
            den = n * sxx - sx * sx
            b = (n * sxy - sx * sy) / den
            return (sy - b * sx) / n, b
        c_lo, b_lo = fit(2)
        c_hi, b_hi = fit(3)
        fl_t, fh_t = f0 * (1 - tr_t / 2), f0 * (1 + tr_t / 2)
        R = (fh_t / fl_t) ** 2                      # X_lo / X_hi target ratio
        if b_lo - R * b_hi <= 0:
            if abs(center / f0 - 1) < 0.10:
                # growing the bank only shrinks L and Rp; stop, HB/TR repair decide
                ex.log('presize: bank cannot reach TR %.0f %% (fixed C dominates); stop' % (100 * tr_t))
                steps.append({'it': it, 'stopped': 'TR target out of reach (fixed C dominates)'})
                break
            # far from f0 the two-point fit is not trusted: re-center with L alone
            # (keeps the C ratio, hence TR) and identify again
            ex.log('presize: fit unusable %.0f %% off f0; re-center with L' % (100 * (center / f0 - 1)))
            project['parameters']['L_scale'] = round(float(project['parameters']['L_scale']) * (center / f0) ** 2, 6)
            pts = []
            continue
        else:
            s_new = (R * c_hi - c_lo) / (b_lo - R * b_hi)
        s_new = min(max(s_new, s * 0.3), s * 3.0)
        s_before = s
        applied = _scale_param_legal(project, 'bank_cap_scale', s_new / s_before, also=('aux_cap_scale',))
        s_eff = s_before * applied
        x_lo = c_lo + s_eff * b_lo                  # 1/(L f^2) at the lowest code
        L_new = 1 / (x_lo * fl_t ** 2)
        project['parameters']['L_scale'] = round(min(max(L_new, L * 0.3), L * 3.0), 6)
    if snaps and not converged:
        rank, it_best, params = max(snaps, key=lambda t: (t[0], t[1]))   # equal rank: the later (more solved) scan
        if params != project['parameters']:
            # the last update is unscanned or a scanned state is better: return the best scanned state
            project['parameters'] = params
            steps.append({'it': it_best, 'restored': 'best scanned state', 'feasible': all(rank[:4]), 'tier': list(rank[:4]),
                          'score': round(rank[4], 3)})
            ex.log('presize: returns scanned state %d (centered %s, power %s, start credible %s, TR within %g point %s, '
                   'score %.3f)' % (it_best, rank[0], rank[1], rank[2], 100 * PRESIZE_TR_NEAR, rank[3], rank[4]))
    state = _presize_state(steps)
    if state is not None and state.get('bank_share_mid') is not None:
        # bank share of the tank C at the returned state (realize keeps f0 on its no-start ladder with it)
        cell['_bank_share'] = {'share': state['bank_share_mid'], 'bank_cap_scale': state['params'].get('bank_cap_scale'),
                               'L_scale': state['params'].get('L_scale'), 'key': _share_key(project)}
    else:
        cell.pop('_bank_share', None)
    if yr:
        _startup_power(ex, project, cell, knob, steps, top)
    return steps


HB_TIMEOUT_MAX = 900             # s, per HB run at the 10 GHz/f0 scaling (before the structure's scale)


def hb_timeout(family, variant, f0_hz, base=300):
    """Per-run HB/hbnoise time limit of a cell: the given limit, raised to
    300 s x 10 GHz/f0 (at most HB_TIMEOUT_MAX: more periods to the 10 kHz offset, longer tstab at low f0), times the
    structure's recipe `hb.timeout_scale` (the tstab cost of the circuit: some structures need several times the simulator time per
    simulated ns of others, so a fixed limit times out). Not a blanket increase: a structure without the recipe entry keeps the old limit."""
    try:
        scale = float((_recipe(family, variant).get('hb') or {}).get('timeout_scale') or 1.0)
    except (KeyError, ValueError, OSError, TypeError):
        scale = 1.0
    t = max(int(base), int(min(HB_TIMEOUT_MAX, 300 * 10e9 / float(f0_hz))))
    return int(round(t * max(scale, 1.0)))


def _osc_model(project):
    """(y_rail, calibration) of the oscillating-power model for this design: the structure's rail coefficient (recipe
    osc_power) and the binding's fit (binding calibration.osc_power, oscpower.calibration). (None, None) = model off:
    the structure has no rail coefficient or the binding no calibration."""
    from . import oscpower
    try:
        yr = oscpower.y_rail(_recipe(project['family'], project['variant']))
    except (KeyError, ValueError, OSError):
        return None, None
    if not yr:
        return None, None
    from ..kernel.generator import resolve_project
    try:
        b = resolve_project(copy.deepcopy(project)).get('binding') or {}
    except Exception:
        b = {}
    cal = oscpower.calibration(b)
    return (yr, cal) if cal else (None, None)


def _osc_model_hint(project):
    """True when the structure has an oscillating-power rail coefficient but the binding no calibration (the model is
    then off; the caller logs oscpower.HINT)."""
    from . import oscpower
    try:
        yr = oscpower.y_rail(_recipe(project['family'], project['variant']))
    except (KeyError, ValueError, OSError):
        return False
    return bool(yr) and _osc_model(project)[1] is None


def _startup_power(ex, project, cell, knob, steps, top):
    """Startup/power summary of the state _presize returned (oscillating-power model): appended to the presize steps as
    {'startup_power': ...} (predicted HB power, minimum power to start / to reach the acceptance gain at this supply, a
    conflict flag; the early stop uses it) and the core-width window for the HB power steering (cell 'width_window', read
    by PowerKnob; supply-limited cores only: a current-limited core meets the power cap with its width). On a conflict the PDK's higher core supplies are scanned once at the same design (one tank-scan process
    each) and their minimum powers recorded (vdd_estimates); the cell flow orders its supply candidates by them."""
    from . import oscpower
    state = _presize_state(steps)
    osc = dict((state or {}).get('osc_power') or {})
    vdd = float(project['parameters']['vdd'])
    if not osc or not osc.get('centered'):
        cell.pop('width_window', None)
        if knob is not None:
            knob.window = None
        if state is not None:
            steps.append({'startup_power': {'model': 'self_biased_cmos', 'skipped': 'no centered scanned state'}})
        return
    w = float(project['parameters']['core_width_scale'])
    hard = osc['regime'] == 'supply-limited'
    window = None
    if hard:
        xm = {'m_lo': osc['m_lo'], 'phi': osc.get('phi') or 0.0}     # margin ~ s * Rp(s) (oscpower.zeta)
        lo_w = w * (oscpower.scale_for_margin(xm, oscpower.M_ACCEPT) or 64.0)
        hi_w = max(w, w * (oscpower.scale_for_margin(xm, oscpower.M_HARD_MAX) or 64.0)) if hard and not osc['conflict'] else None
        window = {'vdd': vdd, 'min': round(min(lo_w, w), 6), 'max': round(hi_w, 6) if hi_w else None,
                  'regime': osc['regime'], 'conflict': osc['conflict']}
        cell['width_window'] = window
    else:
        cell.pop('width_window', None)
    if knob is not None:
        knob.window = (window['min'], window['max']) if window else None
    out = dict(osc, it=state.get('it'), width_window=window)
    if osc['conflict'] and cell.get('osc_power_vdd_scan', True):
        yr = osc['y_rail']
        est = []
        for v in _stop_supplies(project, cell):
            trial = copy.deepcopy(project)
            trial['parameters']['vdd'] = v
            f0 = cell['f0_hz']
            tr_min = cell.get('tr_min', 0.30)
            try:
                lo = _scan(ex, trial, 0, f0 * (1 - tr_min / 2), 'pre-vdd%g-lo' % v)
                hi = _scan(ex, trial, top, f0 * (1 + tr_min / 2), 'pre-vdd%g-hi' % v) if lo else None
            except DesignInvalid as exc:
                est.append({'vdd': v, 'error': str(exc)[:160]})
                continue
            x = oscpower.from_scan(lo, hi, v, yr, top, cal=osc.get('cal')) if lo and hi else None
            if x is None:
                est.append({'vdd': v, 'error': 'scan gave no usable point'})
                continue
            pl = oscpower.plan(x, osc['p_target_mw'], osc['p_cap_mw'])
            est.append({k: pl[k] for k in ('vdd', 'regime', 'r_inv', 'm_lo', 'p_dc_mw', 'p_osc_pred_mw', 'width_scale',
                                            'p_min_start_mw', 'p_min_accept_mw', 'conflict', 'm_mid', 'rp_mid_ohm',
                                            'y_rail', 'cal', 'phi')})
            ex.log('presize: at VDD %g V the predicted minimum power is %.2f mW to start, %.2f mW for the acceptance gain (%s)'
                   % (v, pl['p_min_start_mw'], pl['p_min_accept_mw'], pl['regime']))
        out['vdd_estimates'] = est
        ok = [e for e in est if 'p_min_accept_mw' in e]
        best = min(ok + [dict(vdd=vdd, p_min_accept_mw=osc['p_min_accept_mw'])], key=lambda e: e['p_min_accept_mw'])
        out['vdd_best'] = best['vdd']
    steps.append({'startup_power': out})


def _startup_summary(steps):
    """The oscillating-power summary of a presize record ({'startup_power': ...} entry), None without one."""
    if not isinstance(steps, list):
        return None
    return next((x['startup_power'] for x in reversed(steps) if isinstance(x, dict) and 'startup_power' in x), None)


INFEASIBLE_POWER_RATIO = 2.0      # early stop: best supply's p_min_accept >= this x cap (cell infeasible_power_ratio)
INFEASIBLE_TR_TOL = 0.06          # the returned presize state's TR at most this much above the target: largest L taken
INFEASIBLE_CENTER_TOL = 0.05      # ... and its band center within 5 % of f0 (Rp representative of the design)


class CellInfeasible(RuntimeError):
    """The presize predicts the power cap below the minimum power of an acceptable design at every supply (early stop)."""

    def __init__(self, info):
        super().__init__('infeasible: the power cap %.3g mW is below %.2f x of the predicted minimum %.3g mW for the acceptance '
                         'gain at every supply' % (info['p_cap_mw'], info['ratio'], info['p_min_accept_mw']))
        self.info = info


def infeasible_power(steps, cell, vdd_up=()):
    """Early stop of a cell: the template presize state with a power/startup
    conflict, centered (5 %) and TR-solved (at most INFEASIBLE_TR_TOL above the presize TR target, i.e. the largest L the
    tuning range allows), whose predicted minimum power for the acceptance gain (oscpower p_min_accept_mw) is at least
    `infeasible_power_ratio` x the cap at the template supply and at every higher supply the flow would try (`vdd_up`, each
    with an estimate from the presize supply scan). Returns the decision record or None (no stop). Unknown is not
    infeasible: a missing estimate, an off-center or TR-unsolved state, a skipped model never stops the cell.
    The threshold is conservative by design: p_min_* is the estimate at the presize tank, and the gain recovery's L-up
    and the 2f step raise Rp later, so the delivered design can need less power than the presize estimate."""
    k = cell.get('infeasible_power_ratio', INFEASIBLE_POWER_RATIO)
    try:
        k = float(k) if k is not None else 0.0
    except (TypeError, ValueError):
        k = 0.0
    if k <= 0:
        return None
    sp = _startup_summary(steps)
    if not sp or sp.get('skipped') or not sp.get('conflict') or sp.get('p_min_accept_mw') is None:
        return None
    state = _presize_state(steps)
    if not state or not state.get('f_lo_ghz') or not state.get('f_hi_ghz'):
        return None
    cap = float(cell['p_cap_mw'])
    center = (state['f_lo_ghz'] + state['f_hi_ghz']) / 2 * 1e9
    tr_t = max(0.8 * float(cell.get('tr_min', 0.30)), presize_tr_target(cell) - float(cell.get('tr_scan_offset', 0.0)))
    tr = float(state.get('tr_pct') or 0) / 100
    if abs(center / float(cell['f0_hz']) - 1) > INFEASIBLE_CENTER_TOL or tr > tr_t * (1 + INFEASIBLE_TR_TOL):
        return None
    per = [{'vdd': sp.get('vdd'), 'p_min_start_mw': sp.get('p_min_start_mw'), 'p_min_accept_mw': sp['p_min_accept_mw'],
            'regime': sp.get('regime'), 'source': 'presize state'}]
    est = {round(float(x['vdd']), 4): x for x in sp.get('vdd_estimates') or [] if x.get('p_min_accept_mw') is not None}
    for v in vdd_up or ():
        x = est.get(round(float(v), 4))
        if x is None:
            return None                      # a supply the flow would try has no estimate: not proven
        per.append({'vdd': x['vdd'], 'p_min_start_mw': x.get('p_min_start_mw'), 'p_min_accept_mw': x['p_min_accept_mw'],
                    'regime': x.get('regime'), 'source': 'presize supply scan'})
    best = min(per, key=lambda x: x['p_min_accept_mw'])
    ratio = best['p_min_accept_mw'] / cap
    if ratio < k:
        return None
    rp = sp.get('rp_mid_ohm')
    return {'verdict': 'infeasible', 'p_cap_mw': cap, 'threshold': k, 'ratio': round(ratio, 3),
            'p_min_accept_mw': best['p_min_accept_mw'], 'p_min_start_mw': min(x['p_min_start_mw'] for x in per if x.get('p_min_start_mw') is not None)
            if any(x.get('p_min_start_mw') is not None for x in per) else None,
            'vdd_best': best['vdd'], 'per_supply': per, 'regime': sp.get('regime'), 'rp_mid_ohm': rp,
            # P_min ~ 1/Rp in both regimes (supply-limited: y VDD^2/Rp; current-limited: gm ~ 1/Rp at a fixed inversion)
            'rp_needed_ohm': round(rp * best['p_min_accept_mw'] / cap, 1) if rp else None,
            'state': {'it': state.get('it'), 'tr_pct': state.get('tr_pct'), 'tr_target_pct': round(100 * tr_t, 2),
                      'center_ghz': round(center / 1e9, 4), 'params': state.get('params')},
            'basis': 'oscpower p_min_accept_mw (lowest-code margin 1.5 = loop gain 3) at the TR-solved presize tank; '
                     'stop threshold %g x cap (docs/METHODS.md, docs/RULES.md Stopping rule)' % k}


def _supply_candidates(vdd_up, steps, no_start, pvt_vdd_max=None, plan_order=None):
    """Higher-supply candidates of a template that does not pass: on a no-start, or on a presize power/startup conflict
    (oscillating-power model). With presize estimates at those supplies, they are tried in the order of their predicted
    minimum power for the acceptance gain (none is dropped); without
    estimates every supply is tried in ascending order (no-start only). pvt_vdd_max (a number when the H1 PVT loop gain is
    short after the gain recovery, docs/RULES.md PVT design points): the supplies up to that value, ascending."""
    sp = _startup_summary(steps) or {}
    conflict = bool(sp.get('conflict'))
    if plan_order:
        # VDD a design variable with a supply plan (vco_studio/gainmodel.plan_supply): the alternatives in the plan's
        # order (predicted minimum power for the acceptance gain), on any of the three triggers
        if not (no_start or conflict or pvt_vdd_max is not None):
            return [], None
        keep = [v for v in plan_order if any(abs(float(v) - float(u)) < 1e-9 for u in vdd_up)]
        return (keep, 'supply plan') if keep else ([], None)
    if not (no_start or conflict):
        if pvt_vdd_max is not None:
            ups = sorted(v for v in vdd_up if float(v) <= float(pvt_vdd_max) + 1e-9)
            return (ups, 'pvt gain') if ups else ([], None)
        return [], None
    est = {round(float(e['vdd']), 4): e for e in sp.get('vdd_estimates') or [] if 'p_min_accept_mw' in e}
    if not est:
        return (list(vdd_up), 'no-start') if no_start else ([], None)
    # every higher supply is tried; the estimate only orders them (the higher-supply estimate rests on
    # few calibration points and can be far off, so it must not drop one)
    keep = sorted(vdd_up, key=lambda v: est.get(round(float(v), 4), {}).get('p_min_accept_mw', float('inf')))
    return keep, 'presize estimate'


def presize_state_solved(steps, cell):
    """The presize state is centered (5 %) and TR-solved (at most INFEASIBLE_TR_TOL above the presize TR target): its Rp
    is the one the tuning range allows (the precondition of both early stops)."""
    state = _presize_state(steps)
    if not state or not state.get('f_lo_ghz') or not state.get('f_hi_ghz'):
        return False
    center = (state['f_lo_ghz'] + state['f_hi_ghz']) / 2 * 1e9
    tr_t = max(0.8 * float(cell.get('tr_min', 0.30)), presize_tr_target(cell) - float(cell.get('tr_scan_offset', 0.0)))
    tr = float(state.get('tr_pct') or 0) / 100
    return abs(center / float(cell['f0_hz']) - 1) <= INFEASIBLE_CENTER_TOL and tr <= tr_t * (1 + INFEASIBLE_TR_TOL)


def _presize_state(steps):
    """The scan record of the state _presize returned: the restored best state if any, else the last scanned one."""
    scanned = [x for x in (steps or []) if 'margin_governing' in x]
    restored = next((x for x in reversed(steps or []) if 'restored' in x), None)
    if restored is not None:
        return next((x for x in scanned if x['it'] == restored['it']), scanned[-1] if scanned else None)
    return scanned[-1] if scanned else None


def _equalize(ex, project, cell, knob, mid):
    """The equalize step: what the structure's bias strategy does for the codes away from the band center
    (vco_studio/autodesign/strategies.py: current_source builds the per-code bias table, _bias_table; self_biased nothing).
    Returns (project, info); info None when nothing was done."""
    return _bias(knob).equalize(ex, project, cell, knob, mid)


def _bias_table(ex, project, cell, knob, mid):
    """Per-code bias table of a bias-voltage structure (bias strategy current_source): the power spec holds at
    the band center only, so vdc of the other evaluated codes is set to give the mid code's loop gain gm*Z21 (as constant
    as the bias allows; the lowest code, usually the weakest, gets more bias, the highest less). From DC tank scans,
    no HB: the mid code at its vdc and at vdc + 0.05 give gm(vdc) (the operating point does not depend on the bank code),
    gm-given scans give Z21 at the end codes; the lowest code is checked once more and corrected by a secant step.
    Returns (project with bias_table, info)."""
    bits = project['registers']['main']['bits']
    top, midc = 2 ** bits - 1, 2 ** (bits - 1)
    f0, tr = cell['f0_hz'], cell.get('tr_min', 0.30)
    base = copy.deepcopy(project)
    base.pop('bias_table', None)
    v_mid = knob.get(base)
    info = {'v_mid': v_mid}
    try:
        s_mid = _scan(ex, base, midc, mid['metrics']['frequency_hz'], 'eq-mid')
        if not s_mid or not s_mid.get('gm_Z21_ext') or not s_mid.get('gm_sum_ext_S') or not s_mid.get('Z21_ohm'):
            info['skipped'] = 'mid-code scan failed'
            return project, info
        g_t, gm_mid = s_mid['gm_Z21_ext'], s_mid['gm_sum_ext_S']
        v2 = min(max(v_mid + 0.05 * knob.direction, 0.2), knob.vmax)
        if abs(v2 - v_mid) < 1e-3:
            v2 = v_mid - 0.05 * knob.direction
        p2 = copy.deepcopy(base)
        p2['parameters']['vdc'] = round(v2, 6)
        s2 = _scan(ex, p2, midc, mid['metrics']['frequency_hz'], 'eq-mid-v2')
        if not s2 or not s2.get('gm_sum_ext_S') or abs(s2['gm_sum_ext_S'] - gm_mid) < 1e-9:
            info['skipped'] = 'gm(vdc) not measurable'
            return project, info
        slope = (s2['gm_sum_ext_S'] - gm_mid) / (v2 - v_mid)
        lo_v, hi_v = max(0.2, v_mid - 0.3), min(knob.vmax, v_mid + 0.3)
        points, per = {str(midc): round(v_mid, 6)}, {str(midc): round(g_t, 3)}
        for code, f_hint in ((0, f0 * (1 - tr / 2)), (top, f0 * (1 + tr / 2))):
            sc = _scan(ex, base, code, f_hint, 'eq-m%d' % code, gm_given=s_mid.get('terminal_gm'), off_only=True)
            if not sc or not sc.get('Z21_ohm') or sc['Z21_ohm'] <= 0:
                points[str(code)] = round(v_mid, 6)
                continue
            g0 = gm_mid * sc['Z21_ohm']
            v = min(max(v_mid + (g_t / sc['Z21_ohm'] - gm_mid) / slope, lo_v), hi_v)
            if code == 0 and abs(v - v_mid) > 0.01:
                # the lowest code governs the startup: one measured correction (gm(vdc) is not linear in weak inversion)
                pc = copy.deepcopy(base)
                pc['parameters']['vdc'] = round(v, 6)
                chk = _scan(ex, pc, code, sc.get('f_hz') or f_hint, 'eq-m%d-chk' % code)
                if chk and chk.get('gm_Z21_ext') and abs(chk['gm_Z21_ext'] - g0) > 1e-9:
                    v = min(max(v_mid + (g_t - g0) * (v - v_mid) / (chk['gm_Z21_ext'] - g0), lo_v), hi_v)
                    per['%d_checked' % code] = round(chk['gm_Z21_ext'], 3)
            points[str(code)] = round(v, 6)
            per['%d_at_vmid' % code] = round(g0, 3)
        info.update(points=points, target_gm_z21=round(g_t, 3), scan_gain=per, slope_s_per_v=slope)
    except DesignInvalid as exc:
        info['skipped'] = str(exc)[:160]
        return project, info
    out = copy.deepcopy(base)
    out['bias_table'] = {'param': 'vdc', 'register': 'main', 'points': points}
    ex.log('equalize: vdc %s for gm*Z21 %.2f' % (points, g_t))
    return out, info


def _with_noise(ex, project, r, label):
    """PN is simulated only on the evaluated codes: re-measure an HB-only mid-code result with hbnoise."""
    if not _ok(r) or 'pn_1000000_dbc_hz' in r['metrics']:
        return r
    bits = project['registers']['main']['bits']
    r2 = ex.measure(_set_code(project, main=2 ** (bits - 1), guess_hz=r['metrics']['frequency_hz']), label + '-pn')
    if not _ok(r2) and r2.get('failure_class') in ('solver_error', 'infrastructure', None) and ex.budget - ex.used >= 1:
        # one retry after a solver crash
        r2 = ex.measure(_set_code(project, main=2 ** (bits - 1), guess_hz=r['metrics']['frequency_hz']), label + '-pn2')
    # without PN the code cannot be evaluated: report the failed noise run, never the HB-only result
    return r2


def _endpoint_requests(project, cell, aux=None):
    """The end-code measurements of _endpoints: [(code, project, label)]."""
    top = 2 ** project['registers']['main']['bits'] - 1
    f0 = cell['f0_hz']
    tr = cell.get('tr_min', 0.30)
    return [(code, _set_code(project, main=code, aux=aux, guess_hz=guess), 'code%d' % code)
            for code, guess in ((0, f0 * (1 - tr * 0.6)), (top, f0 * (1 + tr * 0.6)))]


def _endpoints(ex, project, cell, aux=None, mid_result=None):
    bits = project['registers']['main']['bits']
    top = 2 ** bits - 1
    f0 = cell['f0_hz']
    tr = cell.get('tr_min', 0.30)
    guess_lo = f0 * (1 - tr * 0.6)
    guess_hi = f0 * (1 + tr * 0.6)
    out = {}
    # both end codes are always measured: in parallel (a retry below stays sequential)
    _prefetch(ex, [(p, lab, True) for _, p, lab in _endpoint_requests(project, cell, aux)], reserve=1)
    seen = {}
    def measure(p, label):
        from ..kernel.generator import make_graph
        graph, resolved = make_graph(copy.deepcopy(p))
        key = json.dumps([graph, resolved.get('parameters'), resolved.get('binding'),
                          resolved.get('registers'), resolved.get('simulation')], sort_keys=True)
        if key not in seen: seen[key] = ex.measure(p, label)
        return seen[key]
    for code, guess in ((0, guess_lo), (top, guess_hi)):
        r = measure(_set_code(project, main=code, aux=aux, guess_hz=guess), 'code%d' % code)
        if (not _ok(r) and r.get('failure_class') in ('no_oscillation', 'no_growing_mode')
                and 'aux' in project['registers'] and not project['registers']['aux'].get('track') and ex.budget - ex.used >= 3):
            # Independent aux can recover a failed endpoint; tracking aux is never detached or retried.
            amax = 2 ** project['registers']['aux']['bits'] - 1
            cur = aux if aux is not None else project['registers']['aux']['value']
            for a in [x for x in (0, amax // 2, amax) if x != cur]:
                r2 = measure(_set_code(project, main=code, aux=a, guess_hz=guess), 'code%d-aux%d' % (code, a))
                if _ok(r2):
                    r = r2
                    break
        if (not _ok(r) and r.get('failure_class') in NO_START and project.get('bias_table')
                and ex.budget - ex.used >= 2):
            # the power spec holds at the band center only: an end code that does not start gets more bias in the
            # per-code table (the minimum-power mid bias need not start the end codes); the values to try are the bias
            # strategy's (none when the bias is not per code)
            from . import strategies
            rec_b = _recipe(project['family'], project['variant'])
            for v in strategies.of('bias', rec_b).end_code_bias(project, code, rec_b['power_knob']):
                trial = copy.deepcopy(project)
                trial['bias_table']['points'][str(code)] = v
                r2 = measure(_set_code(trial, main=code, aux=aux, guess_hz=guess), 'code%d-bias%.2f' % (code, v))
                if _ok(r2):
                    project['bias_table']['points'][str(code)] = v       # in place: the caller's design
                    out['_bias_raised'] = dict(out.get('_bias_raised') or {}, **{str(code): v})
                    r = r2
                    break
        out[code] = r
    raised = out.pop('_bias_raised', None)
    if mid_result is not None:
        out[2 ** (bits - 1)] = mid_result
    if raised:
        out['_bias_raised'] = raised
    return out


def _retable_endpoints(ex, prj, cds, raised, lab):
    """After an end code's bias was raised in the table, the other end code measured before the raise is on the old
    table (another physical identity): re-measure it on the final table (otherwise: 'codes come from different physical
    designs' and the cell fails)."""
    bits = prj['registers']['main']['bits']
    for c in (0, 2 ** bits - 1):
        r = cds.get(c)
        if str(c) in raised or not _ok(r):
            continue
        aux = None
        ra = ((r.get('registers') or {}).get('aux') or {}).get('value')
        pa = prj['registers'].get('aux') or {}
        if ra is not None and pa and not pa.get('track') and ra != pa.get('value'):
            aux = ra                                   # the end code's own aux (endpoint aux retry)
        cds[c] = ex.measure(_set_code(prj, main=c, aux=aux, guess_hz=r['metrics']['frequency_hz']), '%s-code%d-table' % (lab, c))


def _evaluate(codes, cell):
    ids = {r.get('physical_identity') for r in codes.values() if _ok(r)}
    if len(ids) > 1:
        return {'status': 'failed', 'reason': 'codes come from different physical designs', 'rows': []}
    rows = []
    for code, r in sorted(codes.items()):
        if not _ok(r):
            return {'status': 'failed', 'reason': 'code %d: %s' % (code, (r.get('error') or '')[:160]), 'rows': rows,
                    'failure_class': r.get('failure_class'), 'failed_code': code}
        m = r['metrics']
        if any('pn_%d_dbc_hz' % o not in m or 'fom_%d_db' % o not in m for o in (10000, 100000, 1000000, 10000000)):
            return {'status': 'failed', 'reason': 'code %d: phase noise unavailable (HB only)' % code, 'rows': rows,
                    'failure_class': 'noise_unavailable', 'failed_code': code}
        rows.append({'code': code, 'controls': {k: v.get('value') for k, v in (r.get('registers') or {}).items()},
                     'f_hz': m['frequency_hz'], 'p_mw': m['power_mw'], 'amp_v': m['amplitude_diff_peak_v'],
                     'pn': {str(o): m['pn_%d_dbc_hz' % o] for o in (10000, 100000, 1000000, 10000000)},
                     'fom': {str(o): m['fom_%d_db' % o] for o in (10000, 100000, 1000000, 10000000)},
                     'warnings': r.get('warnings', []), 'result': str(Path(r['path']) / 'result.json')})
    fs = [x['f_hz'] for x in rows]
    lo, hi = min(fs), max(fs)
    center = (lo + hi) / 2
    tr = (hi - lo) / center
    pmax = max(x['p_mw'] for x in rows)
    # the power spec applies at the band center only (docs/RULES.md Power): the middle
    # evaluated code; the other codes may draw more or less (e.g. a per-code bias table that equalizes the loop gain)
    pcenter = rows[len(rows) // 2]['p_mw']
    worst_pn = max(x['pn']['1000000'] for x in rows)
    worst_fom = min(x['fom']['1000000'] for x in rows)
    checks = {'center': abs(center / cell['f0_hz'] - 1) <= cell.get('f_tol', 0.15) + 1e-9, 'tr': tr >= cell.get('tr_min', 0.30) * 0.999,
              'power': pcenter <= cell['p_cap_mw'] * (1 + cell.get('p_tol', 0.10)) + 1e-9}
    out = {'status': 'pass' if all(checks.values()) else 'constraint_fail', 'checks': checks, 'rows': rows,
            'center_hz': center, 'f_lo_hz': lo, 'f_hi_hz': hi, 'tr_pct': tr * 100, 'p_max_mw': pmax, 'p_center_mw': pcenter,
            'power_code': rows[len(rows) // 2]['code'],
            'pn_1m_worst': worst_pn, 'fom_1m_worst': worst_fom,
            'pn_worst': {o: max(x['pn'][o] for x in rows) for o in ('10000', '100000', '1000000', '10000000')},
            'fom_worst': {o: min(x['fom'][o] for x in rows) for o in ('10000', '100000', '1000000', '10000000')},
            'fom_score_worst': min(sum(x['fom'][o] for o in ('10000', '100000', '1000000', '10000000')) / 4 for x in rows),
            'codes_evaluated': [x['code'] for x in rows],
            'steady_warnings': sum(1 for x in rows if any('steady' in w.lower() for w in x['warnings']))}
    # a code whose PN is far from the other codes of the same design (pn_check.cross_code, diagnostic only; the curve
    # check with its recheck runs on every measurement, simulator.run)
    from ..kernel.pn_check import cross_code
    suspect = cross_code(rows)
    if suspect:
        out['pn_suspect'] = suspect
    return out


def _better(a, b):
    """Is evaluation a better than b? pass beats constraint_fail beats failed; at the same status a smaller startup-gain
    shortfall below the acceptance wins when both are measured (_gain_check sets gain_shortfall); then the worst code's
    mean FoM over the four offsets (fom_score_worst), falling back to the worst FoM@1MHz for older records."""
    return _better_decide(a, b)[0]


def _better_decide(a, b):
    """_better with the criterion that decided: (a ranks above b, text). The text is what a step record shows when a
    changed design is not adopted (key `decision`), so that the record says who decided and on which numbers."""
    from . import pvtdesign
    rank = {'pass': 2, 'constraint_fail': 1, 'failed': 0}
    if b is None:
        return True, 'nothing to compare with'
    sta, cka = _rank_view(a, b)
    stb, ckb = _rank_view(b, a)
    # when only one of the two carries PVT points of its own design both are ranked on their TT checks (_rank_view).
    # That is the answer the ranking gives once the other design has passing points too: the non-gain checks are the
    # same ones, the gain is ranked by the TT shortfall in either view, and the FoM does not depend on the points; only
    # a design whose own H1 gain or PVT band fails differs, which is what the PVT re-check after a changed design is for
    # (cellflow._recheck; tests/test_flowopts.Adoption checks the equivalence case by case)
    view = '' if pvtdesign.valid(a) == pvtdesign.valid(b) else ' (ranked on the TT checks of both: only one has its PVT points)'
    ra, rb = rank.get(sta, 0), rank.get(stb, 0)
    if ra != rb:
        return ra > rb, 'status %s vs %s%s' % (sta, stb, view)
    # same status: fewer failed non-gain constraints first (an L-up probe that met the gain at TR 2.9 % or a
    # core at 7x the power cap must not beat a design that only lacks gain), then the gain shortfall, then the FoM
    na = sum(1 for k, v in cka.items() if k != 'gain' and not v)
    nb = sum(1 for k, v in ckb.items() if k != 'gain' and not v)
    if na != nb:
        return na < nb, 'failed non-gain constraints %s vs %s%s' % (
            sorted(k for k, v in cka.items() if k != 'gain' and not v), sorted(k for k, v in ckb.items() if k != 'gain' and not v), view)
    # a design whose loop gain could not be measured (fail closed, gain_unchecked) never outranks one with a measured
    # gain at the same status
    ua, ub = bool(a.get('gain_unchecked')), bool(b.get('gain_unchecked'))
    if ua != ub:
        return ub, 'loop gain not measured for %s%s' % ('the new design' if ua else 'the other design', view)
    sa, sb = a.get('gain_shortfall'), b.get('gain_shortfall')
    if isinstance(sa, (int, float)) and isinstance(sb, (int, float)) and abs(sa - sb) > 1e-9:
        return sa < sb, 'gain shortfall below the acceptance %.4g vs %.4g%s' % (sa, sb, view)
    def fom(e):
        return e['fom_score_worst'] if e.get('fom_score_worst') is not None else e.get('fom_1m_worst', -1e9)
    return fom(a) > fom(b), 'worst-code FoM (mean of the 10 k / 100 k / 1 M / 10 MHz offsets) %.2f vs %.2f dB%s' % (fom(a), fom(b), view)


def _decision(adopted, why, new='new design', old='design before'):
    """Text of an adoption decision for a record (key `decision`): '<new> vs <old>: <criterion> -> adopted / not adopted'."""
    return '%s vs %s: %s -> %s' % (new, old, why, 'adopted' if adopted else 'not adopted')


# A 2f step (aux per code, aux re-size, ratio) of a design that misses its TR target may not trade the TR it has for FoM
# (when every aux combination is short of the target, a joint choice ranked by FoM alone could give up a large part of
# the TR and move the band center).
TR_FLOOR_GIVE = 0.005           # absolute TR a 2f step may give up below the design's own TR when that misses the target


def _tr_floor(ev):
    """The TR (fraction) a 2f step must keep when ev misses its TR target: ev's own TR - TR_FLOOR_GIVE; None when ev meets
    the target (the target itself is the floor then) or has no TR."""
    if not ev or ev.get('status') == 'failed' or ev.get('tr_pct') is None or (ev.get('checks') or {}).get('tr', True):
        return None
    return max(0.0, float(ev['tr_pct']) / 100 - TR_FLOOR_GIVE)


def _tr_view(e, tr_min):
    """A copy of evaluation e judged against the TR tr_min (checks.tr and the status); e unchanged."""
    if not e or e.get('status') == 'failed' or 'checks' not in e or e.get('tr_pct') is None:
        return e
    v = dict(e)
    v['checks'] = dict(e['checks'], tr=float(e['tr_pct']) / 100 >= tr_min * 0.999)
    v['status'] = 'pass' if all(v['checks'].values()) else 'constraint_fail'
    return v


def _better_floor(a, b, floor):
    """_better with the TR check at floor (a _tr_floor value) when given: a design that keeps the TR beats one that
    gives it up, whatever their FoM."""
    return _better_floor_decide(a, b, floor)[0]


def _better_floor_decide(a, b, floor):
    """_better_floor with the criterion that decided (_better_decide)."""
    if floor is None:
        return _better_decide(a, b)
    ok, why = _better_decide(_tr_view(a, floor), _tr_view(b, floor))
    return ok, why + ' (TR judged at the floor %.2f %%)' % (100 * floor)


def _legal(project):
    """Cheap legality check (graph + declared PDK limits), no simulation."""
    from ..kernel.generator import make_graph, validate_graph
    try:
        g, pp = make_graph(copy.deepcopy(project))
        return validate_graph(g, pp['binding'])['valid']
    except (ValueError, KeyError):
        return False


def _scale_param_legal(project, key, factor, also=()):
    """Multiply parameters[key] by factor and the keys in `also` (aux bank following the main bank) by the same factor
    as far as each of them is legal on its own; if key itself is illegal, use the factor closest to the request that is
    still legal (bisection toward 1). Returns the factor applied to key. An `also` key at its own limit no longer blocks
    key (an aux unit at the capacitor minimum would otherwise hold the main bank far above its legal area)."""
    base = {k: float(project['parameters'][k]) for k in (key,) + tuple(also) if k in project['parameters']}

    def apply(k, f):
        project['parameters'][k] = round(base[k] * f, 6)

    def own_errors(k):
        sub = _BANK_KEYS.get(k)
        errs = _errors(project)
        return [e for e in errs if sub and e.startswith(sub + '/')] if sub else errs

    for k in base:
        apply(k, factor)
    for k in [x for x in also if x in base]:
        if own_errors(k):
            lo, hi = factor, 1.0
            for _ in range(12):
                mid = (lo * hi) ** 0.5 if lo > 0 and hi > 0 else (lo + hi) / 2
                apply(k, mid)
                if own_errors(k):
                    lo = mid
                else:
                    hi = mid
            apply(k, hi)
    if _legal(project):
        return factor
    lo, hi = factor, 1.0          # hi is assumed legal (current design)
    for _ in range(12):
        mid = (lo * hi) ** 0.5 if lo > 0 and hi > 0 else (lo + hi) / 2
        apply(key, mid)
        if _legal(project):
            hi = mid
        else:
            lo = mid
    apply(key, hi)
    return hi


def _errors(project):
    from ..kernel.generator import make_graph, validate_graph
    try:
        g, pp = make_graph(copy.deepcopy(project))
        return validate_graph(g, pp['binding'])['errors']
    except (ValueError, KeyError) as exc:
        return [str(exc)]


_BANK_KEYS = {'bank_cap_scale': 'CT_R3U_main', 'aux_cap_scale': 'CT_R3U_aux'}


def _legalize(project):
    """Move an illegal starting design (e.g. a warm seed rescaled to another f0) back inside the PDK limits.
    Each bank scale is raised to the smallest value that clears *its own* subcircuit errors; the main bank's
    change is compensated in L (same L*C). Device-width limits are handled by the generator (nf/m)."""
    notes = []
    for key, sub in _BANK_KEYS.items():
        if key not in project['parameters']:
            continue
        def bad(value):
            trial = dict(project, parameters=dict(project['parameters'], **{key: value}))
            # replicate unit CT_R3U_<bank>, or the per-bit cells CT_R3B<k>_<bank> of the other bank styles
            bit_cells = re.compile(r'CT_R3B\d+_' + sub.split('_', 2)[2] + '/')
            return any(e.startswith(sub + '/') or bit_cells.match(e) for e in _errors(trial))
        before = float(project['parameters'][key])
        if not bad(before):
            continue
        hi = max(before, 1.0)
        while bad(hi) and hi < 16:
            hi *= 1.5
        if bad(hi):
            continue
        lo = before
        for _ in range(14):
            mid = (lo * hi) ** 0.5
            if bad(mid):
                lo = mid
            else:
                hi = mid
        project['parameters'][key] = round(hi, 6)
        if key == 'bank_cap_scale':
            project['parameters']['L_scale'] = round(float(project['parameters']['L_scale']) * before / hi, 6)
        notes.append('%s %.4g -> %.4g (PDK minimum geometry)' % (key, before, hi))
    return notes


SHAPE_PHASES = ('realize', 'equalize', 'codes')     # the design steps inside _shape


def _shape(ex, project, cell, knob, split, label, p_frac=1.0, tr_shrink=True):
    """realize -> per-code bias table (vdc structures) -> three codes HB+PN with TR repair and re-centering: the phases
    realize / equalize / codes run in order on one shape state (_shape_begin), each also callable alone as a design step
    (vco_studio/autodesign/cellflow.py). A budget stop keeps what was measured: the best complete three-code
    design so far, or, before one exists, a failed evaluation carrying the last measured failure class (so that a code
    that did not start still enters the gain recovery) and the realized project. ex.phase_hook (the step conductor of
    the base design) is told after every phase."""
    sh = _shape_begin(project, split, label, p_frac, tr_shrink)
    try:
        for phase in SHAPE_PHASES:
            _shape_phase(ex, sh, phase, cell, knob)
            hook = getattr(ex, 'phase_hook', None)
            if hook is not None:
                hook(phase, sh)
            if sh['result'] is not None:
                break
        return sh['result']
    except BudgetExhausted as exc:
        return _shape_stopped(ex, sh, exc)


def _shape_begin(project, split, label, p_frac=1.0, tr_shrink=True):
    """Shape state: serializable, carried between the realize / equalize / codes phases."""
    return {'label': label, 'split': split, 'p_frac': p_frac, 'tr_shrink': tr_shrink, 'project': project,
            'hold': {'project': project}, 'mid': None, 'eq': None, 'result': None, 'done': []}


def _shape_stopped(ex, sh, exc):
    """The budget stop of _shape: the best complete design so far, else a failed evaluation with the realized project."""
    hold, label = sh['hold'], sh['label']
    if hold.get('best'):
        ev, prj, cds = hold['best']
        ev['budget_stopped'] = str(exc)[:160]
        return ev, prj, cds
    last = (getattr(ex, 'history', None) or [{}])[-1]
    return ({'status': 'failed', 'rows': [], 'budget_stopped': str(exc)[:160], 'failure_class': last.get('failure_class'),
             'reason': 'budget reached in %s; last measurement: %s' % (label, (last.get('error') or last.get('status') or '')[:140])},
            hold['project'], {})


def _shape_phase(ex, sh, phase, cell, knob):
    """One phase of _shape on the shape state sh; sets sh['result'] = (ev, project, codes) when the shape is decided.
    realize: mid code center/power (_realize); equalize: per-code bias table (_equalize, vdc structures); codes: three
    codes HB+PN, TR repair (re-realizes), re-centering (_shape_codes)."""
    if phase == 'realize':
        mid, project = _realize(ex, sh['project'], cell, knob, split=sh['split'], label=sh['label'], p_frac=sh['p_frac'])
        sh['hold']['project'] = project
        sh['project'], sh['mid'] = project, mid
        if not _ok(mid):
            sh['result'] = ({'status': 'failed', 'reason': 'mid code: ' + (mid.get('error') or '')[:200], 'rows': [],
                             'failure_class': mid.get('failure_class')}, project, {})
    elif phase == 'equalize':
        sh['project'], sh['eq'] = _equalize(ex, sh['project'], cell, knob, sh['mid'])
    elif phase == 'codes':
        sh['result'] = _shape_codes(ex, sh, cell, knob)
    else:
        raise ValueError('unknown shape phase %r' % phase)
    sh['done'].append(phase)
    return sh


def _prefetch(ex, requests, reserve=1):
    prefetch = getattr(ex, 'prefetch', None)
    return prefetch(requests, reserve=reserve) if prefetch else 0


def _codes_rest(ex, cell, mid, prj, eq, lab):
    """Three-code evaluation of a realized (and equalized) design: PN on the mid code, end codes, evaluation."""
    if _ok(mid) and 'pn_1000000_dbc_hz' not in mid['metrics']:
        # the mid-code hbnoise run and both end codes are independent: started together
        bits = prj['registers']['main']['bits']
        _prefetch(ex, [(_set_code(prj, main=2 ** (bits - 1), guess_hz=mid['metrics']['frequency_hz']), lab + '-pn', True)]
                  + [(p, l, True) for _, p, l in _endpoint_requests(prj, cell)], reserve=1)
    mid = _with_noise(ex, prj, mid, lab)
    cds = _endpoints(ex, prj, cell, mid_result=mid)
    raised = cds.pop('_bias_raised', None)
    if raised and _ok(mid):
        # an end-code bias was raised: the mid code is re-measured on the same physical design (same table)
        midc = 2 ** (prj['registers']['main']['bits'] - 1)
        cds[midc] = ex.measure(_set_code(prj, main=midc, guess_hz=mid['metrics']['frequency_hz']), lab + '-mid')
        _retable_endpoints(ex, prj, cds, raised, lab)
        if eq is not None:
            eq = dict(eq, raised_for_start=raised)
    e = _evaluate(cds, cell)
    if eq:
        e['equalize'] = eq
    return e, prj, cds


def _shape_codes(ex, sh, cell, knob):
    """Phase codes of _shape: three codes HB+PN -> fix TR (widen or shrink the bank, re-realize) -> re-center on the
    band center. The power spec holds at the band center only (docs/RULES.md), so there is no worst-code power step.
    Keeps the best (ev, project, codes) seen, so a failed adjustment never replaces a working design."""
    tr_min = cell.get('tr_min', 0.30)
    label, split, p_frac, tr_shrink, hold = sh['label'], sh['split'], sh['p_frac'], sh['tr_shrink'], sh['hold']
    mid, project = sh['mid'], sh['project']

    def codes_of(mid, prj, lab):
        prj, eq = _equalize(ex, prj, cell, knob, mid)
        return _codes_rest(ex, cell, mid, prj, eq, lab)

    ev0, project, codes = _codes_rest(ex, cell, mid, project, sh['eq'], label)
    best = (ev0, copy.deepcopy(project), codes)
    if ev0['status'] != 'failed':
        hold['best'] = best
    for step in range(int(cell.get('tr_repair_steps', 2))):
        ev = best[0]
        if ev['status'] == 'failed' or ex.budget - ex.used < 5:
            break
        tr = ev['tr_pct'] / 100
        if tr < tr_min:
            # repair target: presize_tr_factor x TR_min by default (1.05 x the design TR); the gain recovery asks for just above the minimum so an L-up probe
            # keeps the L it trades the TR margin for (a larger target would re-center L below the base)
            factor = min(3.0, (tr_min * cell.get('tr_repair_margin', presize_tr_factor(cell)) / max(tr, 1e-3)))
        elif tr > 1.6 * tr_min and tr_shrink:
            factor = max(0.25, tr_min * 1.25 / tr)
        else:
            break
        trial = copy.deepcopy(best[1])
        applied = _scale_param_legal(trial, 'bank_cap_scale', factor, also=('aux_cap_scale',))
        if abs(applied - 1.0) < 0.02:
            regs = trial['registers']['main']
            if factor < 1 and regs['bits'] > 3 and tr > 2.0 * tr_min:
                # bank at the PDK minimum and TR far wider than needed: one bit fewer halves the bank
                regs['bits'] -= 1
                regs['value'] = 2 ** (regs['bits'] - 1)
                ex.log('%s: bank at PDK minimum (TR %.1f %%), main bits -> %d' % (label, tr * 100, regs['bits']))
            else:
                break   # keep the current TR
        if not _legal(trial):
            break
        mid, trial = _realize(ex, trial, cell, knob, split=1.0, label='%s-tr%d' % (label, step), p_frac=p_frac)
        if not _ok(mid):
            break
        tev, trial, tcodes = codes_of(mid, trial, '%s-tr%d' % (label, step))
        b0 = best[0]
        tr_gain = (tev['status'] != 'failed' and not b0['checks']['tr'] and tev['tr_pct'] > b0['tr_pct'] + 0.5
                   and all(tev['checks'][k] or not b0['checks'][k] for k in ('center', 'power')))
        # a repair that raises a missing TR is kept even when TR_min is still not reached (it must not be discarded on
        # FoM alone)
        if _better(tev, b0) or tr_gain:
            best = (tev, copy.deepcopy(trial), tcodes)
            hold['best'] = best
        else:
            break
    ev, project, codes = best
    if ev['status'] != 'failed' and not ev['checks']['center'] and ex.budget - ex.used >= 3:
        trial = copy.deepcopy(project)
        _lc_scale(trial, (ev['center_hz'] / cell['f0_hz']) ** 2, split)
        mid = ex.measure(_set_code(trial, main=2 ** (trial['registers']['main']['bits'] - 1)), label + '-recenter')
        if _ok(mid):
            tcodes = _endpoints(ex, trial, cell, mid_result=mid)
            raised_rc = tcodes.pop('_bias_raised', None)
            if raised_rc:
                midc = 2 ** (trial['registers']['main']['bits'] - 1)
                tcodes[midc] = ex.measure(_set_code(trial, main=midc, guess_hz=mid['metrics']['frequency_hz']), label + '-recenter-mid')
                _retable_endpoints(ex, trial, tcodes, raised_rc, label + '-recenter')
            tev = _evaluate(tcodes, cell)
            if ev.get('equalize'):
                tev['equalize'] = ev['equalize']
            if _better(tev, ev):
                ev, project, codes = tev, trial, tcodes
    return ev, project, codes




def _fom_score(r):
    """Mean FoM over 10 k / 100 k / 1 M / 10 MHz of one measured code (docs/METHODS.md: near offsets count;
    the 2f alignment shows mostly at 10 k/100 k)."""
    m = r['metrics']
    return sum(m['fom_%d_db' % o] for o in (10000, 100000, 1000000, 10000000)) / 4


CM_TIMEOUT_S = 600        # one solver process of a CM table (the time limit of the earlier scans)


def _cm_source(ex, gen, out, f_hz, **kw):
    """Who measures a CM table of this cell: with the flow option measure_entry name `cm` the measure-layer entry
    (cmtest.EntrySource: CM2F_AC + OSC_HB of the design's testbench, charged to and settled in the cell ledger), else
    {} (the module's own netlists, as before). Returned as the keyword of cmtest.code_table."""
    if not _entry_on(ex, 'cm'):
        return {}
    from ..measure.cmtest import EntrySource
    _entry_tools('cm')
    return {'source': EntrySource(gen, out, f_hz, lock=ex.lock_command, hooks=_entry_hooks(ex), timeout_s=CM_TIMEOUT_S, **kw)}


def _cm_run(ex, gen, out, f_hz, aux, hb, cal):
    from ..measure.cmtest import code_table
    source = _cm_source(ex, gen, out, f_hz)
    try:
        return code_table(gen, out, f_hz, aux, hb=hb and cal is None, lock=ex.lock_command, cal=cal,
                          before_run=ex.before_run, passive_only=not hb, **source)
    finally:
        for done in (getattr(source.get('source'), 'outs', None) or []):
            _table_keep(ex, done)          # the rows of the CM2F_AC / OSC_HB runs of the entry


def _table_keep(ex, out):
    """The rows of an entry result into the long table of the cell (<workdir>/evidence/results.csv); a stand-in
    executor without a work directory keeps none."""
    if getattr(ex, 'workdir', None) is None or not (out or {}).get('rows'):
        return
    _evidence(ex, 'table_add', out.get('rows'), out.get('supply_roles'), out.get('fixtures'))


def _dm_resonance(ex, gen, f0):
    """Passive differential tank resonance of a generated design near f0 (the 2f ratio design follows the fundamental
    of a trial with it): a DM sweep 0.5 .. 2 x f0 at 200 points per decade. With the flow option measure_entry name
    `cm` it is the differential excitation of the CM2F_AC test on that sweep (TB Generator 1.5.6; an older one has no
    differential excitation without a swept register: then the earlier DM scan, logged once per executor)."""
    from ..measure import cmtest
    if _entry_on(ex, 'cm'):
        from ..measure import tools
        if tools.at_least(tools.identity('tbgen').get('version'), cmtest.EntrySource.DM_WITHOUT_SWEEP):
            src = _cm_source(ex, gen, Path(gen) / 'dm', f0, dm=True, analysis={'cm2f_lo': 0.5, 'cm2f_hi': 2.0})['source']
            try:
                return cmtest.dm_resonance(src.curves(None)['passive']['dm'][None], f0)
            finally:
                for done in src.outs:
                    _table_keep(ex, done)
        if not getattr(ex, '_dm_fallback_logged', False):
            ex._dm_fallback_logged = True
            ex.log('2f ratio design: VCO TB Generator below %s has no differential excitation without a swept register; '
                   'the DM resonance uses the earlier scan' % cmtest.EntrySource.DM_WITHOUT_SWEEP)
    d = cmtest.scan(gen, Path(gen) / 'dm', f0 * 0.5, f0 * 2, 'passive', [cmtest.DM_MODE], None, lock=ex.lock_command,
                    before_run=ex.before_run)['dm'][None]
    return cmtest.dm_resonance(d, f0)


def prefetch_cm(ex, items):
    """Start the (default: all aux, HB-calibrated) CM tables of measured designs in parallel: items = [(r, label)].
    _cm_table consumes each one where the sequential code asks for it (log, evidence and counts unchanged)."""
    if not (getattr(ex, 'parallel_ok', lambda: False)() and getattr(_cm_table, '_vco_real', False)):
        return 0
    n = 0
    for r, _label in items:
        if not r or not r.get('_generated') or not Path(r['_generated'], 'tb.scs').exists():
            continue
        gen = Path(r['_generated'])
        out = gen / 'cmtest'
        if (out / 'cmtable.json').exists():
            continue
        n += ex.start_side('cm', out, _cm_run, ex, gen, out, r['metrics']['frequency_hz'], 'all', True, None)
    return n


def peek_cm(ex, r):
    """(known, table) of the default CM table of r without consuming it: known when it is measured, failed, or
    running in parallel (then this waits for it); table as _cm_table would return it."""
    if not r or not r.get('_generated') or not Path(r['_generated'], 'tb.scs').exists():
        return True, None
    out = Path(r['_generated']) / 'cmtest'
    rt = _RUNTIME.get(ex) if _RUNTIME is not None else None
    fut = rt.side.get('cm:%s' % out.resolve()) if rt is not None else None
    if fut is not None:
        kind, value = fut.result()
        return True, (value if kind == 'ok' else None)
    if (out / 'cmtable.json').exists():
        return True, read_json(out / 'cmtable.json')
    return False, None


@executor_scope
def _cm_table(ex, r, label, aux='all', cal=None, hb=True):
    """CM views share the cell ledger; passive ratio tables explicitly skip HB and active AC."""
    if not r or not r.get('_generated') or not Path(r['_generated'], 'tb.scs').exists():
        return None
    gen = Path(r['_generated'])
    out = gen / ('cmtest' if hb else 'cmtest-passive')
    side = ex.take_side('cm', out) if (hb and cal is None and aux == 'all' and hasattr(ex, 'take_side')) else None
    if side is None and (out / 'cmtable.json').exists() and cal is None:
        return read_json(out / 'cmtable.json')
    ex.cm_used = getattr(ex, 'cm_used', 0) + 1
    try:
        if side is not None:
            kind, value = side
            if kind == 'exc':
                raise value
            t = value
        else:
            t = _cm_run(ex, gen, out, r['metrics']['frequency_hz'], aux, hb, cal)
    except BudgetExhausted:
        raise
    except Exception as exc:     # a failed CM test falls back to the PN-only search
        ex.log('%s cm-test failed: %s' % (label, str(exc)[:160]))
        return None
    try:
        facts = None
        if _entry_on(ex, 'cm'):
            from ..measure import points as MP
            facts = MP.design_facts(gen)
        _evidence(ex, 'add_cm', read_json(gen / 'project.json'), t, label=label, path=str(out / 'cmtable.json'), facts=facts)
    except (OSError, ValueError):
        pass
    rec = t.get('recommend') or {}
    ex.log('%s cm-test: passive aux %s (%+.0f deg), selected %s aux %s, view errors %s' % (
        label, (rec.get('passive') or {}).get('aux'), (rec.get('passive') or {}).get('phase_deg', 0),
        t.get('view'), (rec.get('selected') or {}).get('aux'), {k: round(v, 1) for k, v in (t.get('view_error') or {}).items()}))
    return t


_cm_table._vco_real = True


def _aux_bracket(t, amax):
    """Candidate aux codes from a CM table: between the passive phase-zero code (classic CM test) and the code the
    HB-verified calibrated view aligns, widened by 1; capped at 7 codes."""
    rec = (t or {}).get('recommend') or {}
    if not (rec.get('passive') and rec.get('selected') and (t or {}).get('view')
            and (t or {}).get('hb_check', {}).get('z2')):
        return None
    picks = [rec[v]['aux'] for v in ('passive', 'selected')]
    if not picks:
        return None
    lo, hi = max(0, min(picks) - 1), min(amax, max(picks) + 1)
    cands = list(range(lo, hi + 1))
    if len(cands) > 7:
        cands = sorted({c for p in picks for c in (p - 1, p, p + 1) if 0 <= c <= amax} | {(picks[0] + picks[-1]) // 2})
    short = [v for v in ('passive', 'selected') if (rec.get(v) or {}).get('range_short')]
    return {'candidates': cands, 'passive': rec.get('passive', {}).get('aux'), 'selected': (rec.get('selected') or {}).get('aux'),
            'view': (t or {}).get('view'), 'range_short': short}


SIZE_FACTORS = (0.6, 0.75, 0.9, 1.15, 1.35, 1.7)   # aux_cap_scale trials (probes; the CM test decides)



def _trial_dir(ex, project, tag):
    import hashlib
    digest = hashlib.sha256(json.dumps(project, sort_keys=True).encode()).hexdigest()[:10]
    base = ex.workdir / 'cm-trials'
    base.mkdir(parents=True, exist_ok=True)
    i = 1
    while True:
        dest = base / ('%s-%s-%04d' % (tag, digest, i))
        try:
            dest.mkdir()
            return dest
        except FileExistsError:
            i += 1


@executor_scope
def _trial_table(ex, trial, code, r, tab, tag, aux='all', f0=None, generated=None):
    """CM table of a modified design at one main code (no HB): the base design's HB calibration is reused."""
    from ..measure.cmtest import code_table
    from ..kernel.generator import generate
    p = _set_code(trial, main=code, aux=((r.get('registers') or {}).get('aux') or {}).get('value'))
    g = Path(generated) if generated else _trial_dir(ex, p, '%s-m%d' % (tag, code))
    if not generated: generate(p, g)
    cal = dict((tab or {}).get('cal') or {}, view=(tab or {}).get('view'))
    ex.cm_trials = getattr(ex, 'cm_trials', 0) + 1
    f_hz = f0 or r['metrics']['frequency_hz']
    return code_table(g, g / 'cm', f_hz, aux, hb=False, lock=ex.lock_command, cal=cal,
                      before_run=ex.before_run, passive_only=aux is None, **_cm_source(ex, g, g / 'cm', f_hz))


def _shortness(tab):
    """Degrees by which the aux range misses alignment at its ends (0 = alignment reachable), in the HB-selected
    view (the classic passive view only when no HB check exists)."""
    from ..measure.cmtest import ALIGN_TOL_DEG
    rec = (tab or {}).get('recommend') or {}
    r = rec.get('selected') or rec.get('passive')       # the view verified by the second HB point governs
    return max(0.0, abs(r['phase_deg']) - ALIGN_TOL_DEG) if (r and r.get('range_short')) else 0.0


def _aux_size(ex, project, cell, codes):
    """Aux bank range check at the band ends by the CM test; when alignment is out of range, try aux_cap_scale
    factors (AC only, base HB calibration reused) and return the one with the least shortfall."""
    ends = [c for c in (min(codes), max(codes)) if _ok(codes.get(c))]
    tabs = {c: _cm_table(ex, codes[c], 'm%d' % c) for c in ends}
    if not ends or any(_aux_bracket(t, 2 ** project['registers']['aux']['bits'] - 1) is None for t in tabs.values()):
        return {'skipped': 'cm-test unavailable', 'cm_error': 'passive and HB-verified selected views required'}
    base = sum(_shortness(tabs[c]) for c in ends)
    info = {'shortfall_deg': round(base, 1), 'ends': {str(c): (tabs[c].get('recommend') or {}) for c in ends}, 'chosen_factor': 1.0}
    if base <= 0:
        return info
    best = (base, 1.0)
    trials = {}
    for f in SIZE_FACTORS:
        trial = copy.deepcopy(project)
        applied = _scale_param_legal(trial, 'aux_cap_scale', f)
        if abs(applied - 1) < 0.02 or str(round(applied, 3)) in trials:
            continue
        try:
            sh = sum(_shortness(_trial_table(ex, trial, c, codes[c], tabs[c], 'aux%.3f' % applied)) for c in ends)
        except BudgetExhausted:
            raise
        except Exception as exc:
            ex.log('aux size trial x%.2f failed: %s' % (applied, str(exc)[:120]))
            continue
        trials[str(round(applied, 3))] = round(sh, 1)
        if sh < best[0] - 1:
            best = (sh, applied)
    info.update(trials=trials, chosen_factor=best[1], shortfall_after_deg=round(best[0], 1))
    ex.log('aux size: shortfall %.0f deg at x1 -> %.0f deg at x%.2f' % (base, best[0], best[1]))
    return info


def _detune(tab, f0):
    """2f alignment of a CM table in the classic passive view: relative offset of the mode resonance nearest to 2 f0
    (peaks above 1.3 f0) from 2 f0. None if no such resonance."""
    pk = [p for p in tab['rows'][0]['passive']['peaks'] if p[0] > 1.3 * f0]
    if not pk:
        return None
    f = min(pk, key=lambda p: abs(math.log(p[0] / (2 * f0))))[0]
    return f / (2 * f0) - 1


RATIO_GRID = ((0.6, 0.75, 0.9, 1.0, 1.15, 1.35, 1.7), (0.9, 1.0, 1.1))   # factors of the (drift knob, level knob)
RATIO_ALIGNED = 0.05      # worst |f_2f/(2 f0) - 1| that counts as aligned: about half of what one level-knob step moves
RATIO_EXTEND = 2          # rounds the grid may be continued past its edge (cell two_f_ratio_extend)


def _ratio_extend(cell):
    """Rounds the ratio grid may be continued past its edge: the cell's `two_f_ratio_extend`, else RATIO_EXTEND with
    the flow option checks_first (vco_studio/autodesign/flowopts.py), else 0 (the flow before R1: the fixed grid only)."""
    v = (cell or {}).get('two_f_ratio_extend')
    if v is not None:
        return max(0, int(v))
    from . import flowopts
    return RATIO_EXTEND if flowopts.on(cell, 'checks_first') else 0


def _ratio_worst(d):
    return max(abs(v) for v in d.values()) if d and all(v is not None for v in d.values()) else 9.9


def _ratio_search(trial, worst_base, extend=0, grid=RATIO_GRID, aligned=RATIO_ALIGNED):
    """Search of the 2f ratio design: the joint grid (the knobs are not separable: k also moves the codes
    differently), then, fix1 2026-12-23, while the best trial sits on an edge of the factors tried and its worst detune
    is still above `aligned`, the grid continues past that edge with its own step (at most `extend` rounds; a round
    tries the best point's outward neighbours, 1-3 trials). An optimum on the edge of a grid is the grid's limit, not
    the network's: the half-aligned design it leaves can measure worse than the unaligned one and is then rejected,
    so the alignment was never tried (Lim 10 GHz / 5 mW). trial(factors) -> worst detune or None (failed trial).
    Returns ((worst, factors), [extension rounds])."""
    best = (worst_base, (1.0, 1.0))

    def take(fac):
        nonlocal best
        w = trial(fac)
        if w is not None and w < best[0] - 0.002:
            best = (w, fac)
        return w
    for f1 in grid[0]:
        for f2 in grid[1]:
            if (f1, f2) != (1.0, 1.0):
                take((f1, f2))
    tried = [sorted(grid[0]), sorted(grid[1])]
    rounds = []
    for _ in range(int(extend or 0)):
        if best[0] <= aligned:
            break
        nxt = []
        for axis, b in zip(tried, best[1]):
            if len(axis) > 1 and b >= axis[-1]:
                nxt.append(round(b * axis[-1] / axis[-2], 4))
            elif len(axis) > 1 and b <= axis[0]:
                nxt.append(round(b * axis[0] / axis[1], 4))
            else:
                nxt.append(None)
        if nxt[0] is None and nxt[1] is None:
            break
        start = best
        cands = [(a, b) for a in (best[1][0], nxt[0]) if a is not None for b in (best[1][1], nxt[1]) if b is not None][1:]
        got = {'x'.join('%g' % x for x in fac): take(fac) for fac in cands}
        for axis, x in zip(tried, nxt):
            if x is not None:
                axis.append(x)
                axis.sort()
        rounds.append({'from': list(start[1]), 'worst_from': round(start[0], 4), 'trials': {k: (round(v, 4) if v is not None else None) for k, v in got.items()},
                       'best': list(best[1]), 'worst': round(best[0], 4)})
        if best is start:
            break
    return best, rounds


@executor_scope
def _ratio_design(ex, project, cell, codes, knobs, grid=None, keep_aligned=None):
    """Design of a 2f network that is not tuned per code (Lim: drain bank tracking the gate bank; Du: shared mode with
    CC). knobs = (drift knob, level knob): a ratio parameter that equalizes the 2f alignment over the codes (fixed vs
    switched capacitance) and one that moves all codes together (coupling k, the Lim xi-k / Du k_eff condition).
    Joint grid with AC only (classic passive CM test, f0 of a trial from the passive DM resonance), continued past its
    edge while the best trial is on the edge and not aligned (_ratio_search); objective = worst |f_2f/(2 f0) - 1| over
    the evaluated codes. grid: the factor grid of the two knobs (default RATIO_GRID; a 2f strategy may give its own,
    vco_studio/autodesign/strategies.py Ratio). keep_aligned: a bound on the worst detune at the design's own factors below which
    they are kept without a grid search (a variant of a design that was aligned, flow option variant_2f_quick).
    Returns the chosen factors; measured PN decides adoption."""
    from ..kernel.generator import generate
    project = copy.deepcopy(project)
    for k in knobs:
        project['parameters'].setdefault(k, 1.0)
    ok = [c for c in sorted(codes) if _ok(codes.get(c))]
    tabs = {c: _cm_table(ex, codes[c], 'm%d' % c, aux=None, hb=False) for c in ok}
    if not ok or any(t is None for t in tabs.values()):
        return {'skipped': 'cm-test unavailable'}

    def fdm(gen, f0):
        return _dm_resonance(ex, gen, f0)
    fd0 = {c: fdm(codes[c]['_generated'], codes[c]['metrics']['frequency_hz']) for c in ok}
    base = {c: _detune(tabs[c], codes[c]['metrics']['frequency_hz']) for c in ok}
    if any(v is None for v in base.values()):
        return {'skipped': 'no 2f resonance found', 'detune': base}
    if keep_aligned is not None and _ratio_worst(base) <= keep_aligned:
        ex.log('2f ratio design %s: worst detune %.1f%% at the inherited factors is within %.0f%%: kept, no grid search'
               % (knobs, 100 * _ratio_worst(base), 100 * keep_aligned))
        return {'trial_directories': [], 'knobs': list(knobs), 'detune_base': {str(c): round(v, 4) for c, v in base.items()},
                'worst_base': round(_ratio_worst(base), 4), 'chosen_factors': [1.0] * len(knobs),
                'worst_after': round(_ratio_worst(base), 4),
                'kept': 'aligned at the inherited factors (worst detune %.1f %% <= %.0f %%): no grid search'
                        % (100 * _ratio_worst(base), 100 * keep_aligned)}
    seen = {(1.0, 1.0): base}
    trial_paths = []

    def evaluate(fac):
        key = tuple(round(x, 4) for x in fac)
        if key in seen:
            return seen[key]
        trial = copy.deepcopy(project)
        for k, x in zip(knobs, fac):
            trial['parameters'][k] = round(float(project['parameters'][k]) * x, 6)
        if not _legal(trial):
            seen[key] = None
            return None
        out = {}
        tag = 'r' + '-'.join('%.3f' % x for x in fac)
        for c in ok:
            g = _trial_dir(ex, _set_code(trial, main=c), '%s-m%d' % (tag, c))
            generate(_set_code(trial, main=c), g)
            trial_paths.append(str(g))
            f0 = codes[c]['metrics']['frequency_hz'] * fdm(g, codes[c]['metrics']['frequency_hz']) / fd0[c]
            t = _trial_table(ex, trial, c, codes[c], tabs[c], tag, aux=None, f0=f0, generated=g)
            out[c] = _detune(t, f0)
        seen[key] = out
        return out

    def trial(fac):
        try:
            return _ratio_worst(evaluate(fac))
        except BudgetExhausted:
            raise
        except Exception as exc:
            ex.log('ratio trial %s failed: %s' % (fac, str(exc)[:120]))
            return None
    worst = _ratio_worst
    best, extended = _ratio_search(trial, worst(base), _ratio_extend(cell), **({'grid': grid} if grid else {}))
    info = {'trial_directories': trial_paths, 'knobs': list(knobs), 'detune_base': {str(c): round(v, 4) for c, v in base.items()},
            'worst_base': round(worst(base), 4), 'chosen_factors': list(best[1]), 'worst_after': round(best[0], 4),
            'detune_after': {str(c): (round(v, 4) if v is not None else None) for c, v in (seen.get(tuple(round(x, 4) for x in best[1])) or {}).items()},
            'trials': {'x'.join('%.3f' % x for x in k): ({str(c): (round(v, 4) if v is not None else None) for c, v in d.items()} if d else None) for k, d in seen.items()}}
    if extended:
        info['extended'] = extended
    ex.log('2f ratio design %s: worst detune %.1f%% -> %.1f%% at %s%s' % (knobs, 100 * worst(base), 100 * best[0], best[1],
                                                                       ' (grid extended %d time(s) past its edge)' % len(extended) if extended else ''))
    return info


@executor_scope
def _cmr(ex, project, cell, knob, ev, codes, judge=None, p_frac=1.0):
    """CMR network design (vco_studio/measure/cmr_z11.py) on the mid code for the measured band, applied as overrides.
    p_frac: the power target fraction the changed design is re-shaped at (an explore variant keeps its own)."""
    from . import flowopts
    from ..measure.cmr_z11 import design
    mid = 2 ** (project['registers']['main']['bits'] - 1)
    r = codes.get(mid) if _ok(codes.get(mid)) else next((x for x in codes.values() if _ok(x)), None)
    if not r or not r.get('_generated'):
        return {'skipped': 'no measured design'}
    band = (2 * ev['f_lo_hz'], 2 * ev['f_hi_hz'])
    ex.cmr_used = getattr(ex, 'cmr_used', 0) + 1
    run_dir = _trial_dir(ex, project, 'cmr')
    try:
        # flow option cmr_device_caps (off: the design as before 2026-12-24, which fails with KeyError 'c' on a design
        # whose network capacitor is a PDK device)
        kw = {} if flowopts.on(cell, 'cmr_device_caps') else {'device_caps': False}
        if _entry_on(ex, 'cm'):
            # flow option measure_entry `cm`: the passive CM curve and the HB Z2 of the design come from the testbench
            # (CM2F_AC on the range the fit reads, OSC_HB)
            from ..measure.cmr_z11 import sweep_range
            f0 = float(r['metrics']['frequency_hz'])
            lo, hi = sweep_range(band)
            kw.update(_cm_source(ex, r['_generated'], run_dir, f0, analysis={'cm2f_lo': lo / f0, 'cm2f_hi': hi / f0}))
        d = design(r['_generated'], run_dir, band, lock=ex.lock_command, **kw)
    except BudgetExhausted:
        raise
    except Exception as exc:
        ex.log('cmr design failed: %s' % str(exc)[:160])
        return {'run_directory': str(run_dir), 'error': str(exc)[:200]}
    info = {'run_directory': str(run_dir), **{k: d[k] for k in ('band_hz', 'fit', 'hb_check', 'base', 'chosen', 'overrides', 'targets', 'complete')}}
    ex.log('cmr: base band phase %+.0f..%+.0f deg |Z| %.0f..%.0f -> chosen phase +-%.0f deg |Z| %.0f..%.0f peaks %s' % (
        d['base']['phase_min_deg'], d['base']['phase_max_deg'], d['base']['band_min_ohm'], d['base']['band_max_ohm'],
        d['chosen']['stats']['phase_max_abs_deg'], d['chosen']['stats']['band_min_ohm'], d['chosen']['stats']['band_max_ohm'], d['chosen']['stats']['peaks']))
    trial = copy.deepcopy(project)
    trial.setdefault('overrides', {}).update(d['overrides'])
    knob.points = []
    try:
        ev2, p2, codes2 = _shape(ex, trial, cell, knob, 0.0, 'cmr', **({} if p_frac == 1.0 else {'p_frac': p_frac}))
    except DesignInvalid as exc:
        info['reshaped'] = {'status': 'failed', 'reason': str(exc)[:200]}
        return info
    if judge:
        judge(ev2, codes2, 'cmr')
        judge(ev, codes, 'base')
    info['reshaped'] = {'status': ev2['status'], 'fom_worst': ev2.get('fom_worst'), 'fom_score_worst': ev2.get('fom_score_worst')}
    info['base_eval'] = {'status': ev['status'], 'fom_worst': ev.get('fom_worst'), 'fom_score_worst': ev.get('fom_score_worst')}
    ok, why = _better_decide(ev2, ev)
    info['decision'] = _decision(ok, why, 'CMR network design', 'design before the 2f step')
    if ok:
        ev2['variant'] = 'base'
        info['adopted'] = True
        info['_adopted'] = (ev2, p2, codes2)
    return info


def _loop(g):
    """Loop gain value of a gain record: gm*Z21 (gm_loop), older records gm*Rp."""
    return g.get('gm_loop') if g.get('gm_loop') is not None else g.get('gm_rp')


def _gain_min(ex, codes, label):
    """Startup gain at every evaluated code; the minimum gm*Z21 governs (the lowest-frequency code is usually, not always,
    the lowest-gain point). Returns the minimum's record with the per-code values."""
    per = {}
    stopped = None
    prefetch_gain(ex, [r for c, r in sorted(codes.items())])
    for c, r in sorted(codes.items()):
        if _ok(r):
            try:
                per[c] = _gain(ex, r, '%s-m%d' % (label, c))
            except BudgetExhausted as exc:
                # keep what was measured (fail closed: the missing codes make the record invalid)
                stopped = str(exc)[:120]
                per[c] = {'error': 'budget: ' + stopped}
                break
    valid = {c: g for c, g in per.items() if g and not g.get('error') and g.get('valid') and isinstance(_loop(g), (int, float)) and math.isfinite(_loop(g))}
    if not valid:
        first = next((g for g in per.values() if g), None)
        out = dict(first or {'error': 'no gain measurement'}, per_code={str(c): (g or {}).get('gm_rp') for c, g in per.items()})
        if stopped:
            out.update(valid=False, budget_stopped=stopped)     # every return path keeps the budget stop
        return out
    c = min(valid, key=lambda k: _loop(valid[k]))
    result = dict(valid[c], code=c, per_code={str(k): _loop(g or {}) for k, g in per.items()})
    if len(valid) != len(codes):
        result.update(valid=False, error='startup gain unavailable at some evaluated codes')
    if stopped:
        result['budget_stopped'] = stopped
    return result


def _design_2f(ex, project, cell, knob, ev, codes, rec, label, prev_aux=None, gain=True, p_frac=1.0, inherited=False):
    """The structure's 2f step (design_recipe.two_f, `launch recipe`), the same for the base design and every variant.
    p_frac: the power target fraction a design the step changes is re-shaped at (default: the cell's; an explore
    variant with its own power target passes it, flow option variant_power_keep). inherited: the design starts from
    one whose 2f step reported it aligned (an explore variant, flow option variant_2f_quick): the strategy may keep
    what it inherits when its own check still holds.
    aux_per_code: per-code selection, then a range-driven aux re-size compared after its own selection;
    ratio/cmr_z11: constraint status first, then worst-code four-offset mean FoM (_better).
    Every adoption compares designs with their loop gain measured (gain=True): a 2f change is a FoM step and may not
    cost startup gain unnoticed (an aux re-size can lower the loop gain). Re-centering after a 2f change
    moves the bank, not L (split 0): L is the gain lever."""
    from . import strategies
    s2f = strategies.harmonic(rec)
    step = rec['two_f']['step']
    info = {'step': step}
    if s2f.name != step:
        info['strategy'] = s2f.name          # a strategy that is a form of the step (a pack's own, an override)
    if ev['status'] == 'failed' or not s2f.applies:
        return ev, project, codes, info

    def judge(e, cds, lab):
        if gain and e.get('status') != 'failed' and 'gain' not in e and cds:
            e['gain'] = _gain_min(ex, cds, lab)
            _gain_check(e, cell)
            if e['gain'].get('budget_stopped'):
                # an incomplete gain is invalid (fail closed): the comparison keeps the other design; recorded
                info['gain_remeasure'] = 'budget exhausted: ' + e['gain']['budget_stopped']
        return e
    if s2f.min_budget and ex.budget - ex.used < s2f.min_budget:
        info['skipped'] = 'budget'
        return ev, project, codes, info
    more = {}
    if p_frac != 1.0:
        more['p_frac'] = p_frac
    if inherited:
        more['inherited'] = True
    e2, p2, c2 = s2f.design(ex, project, cell, knob, ev, codes, rec, label, info, judge, prev=prev_aux, **more)
    return e2, p2, c2, info


def _aux_tracks_tank(project):
    """The structure's aux bank is single-ended on the differential tank (generator.aux_on_tank)."""
    from ..kernel.generator import make_graph, aux_on_tank
    try:
        return 'aux' in project['registers'] and aux_on_tank(make_graph(copy.deepcopy(project))[0])
    except (ValueError, KeyError, OSError):
        return False


def _tracked_aux(regs, main_code):
    sb, db = int(regs['main']['bits']), int(regs['aux']['bits'])
    return main_code if sb == db else int(round(main_code * (2 ** db - 1) / (2 ** sb - 1)))


def _aux_calibrate(ex, project, cell, ev, codes, quick=False, prev_aux=None, judge=None):
    """Per-code aux (2f return) selection by measured PN: for every evaluated main code
    an independent coarse sweep (0, 1/3, 2/3, max of the aux range, plus the current value) refined to +-1/+-2 around
    the best, scored by the mean FoM over the four offsets; power must stay within the acceptance. quick=True (variants)
    searches +-3 around the previous per-code optimum. Returns (ev, project, codes, info)."""
    regs = project['registers']
    amax = 2 ** regs['aux']['bits'] - 1
    cap = cell['p_cap_mw'] * (1 + cell.get('p_tol', 0.10)) + 1e-9
    prev_map = prev_aux if isinstance(prev_aux, dict) else {}
    keys = sorted(codes)
    center_code = keys[len(keys) // 2] if keys else None

    def score(r):
        # power is a spec at the band center only (docs/RULES.md Power)
        if not (_ok(r) and 'fom_10000_db' in r['metrics']):
            return -1e9
        code = ((r.get('registers') or {}).get('main') or {}).get('value')
        if code == center_code and r['metrics']['power_mw'] > cap:
            return -1e9
        return _fom_score(r)
    new_codes, search, cands = {}, {}, {}
    budget_skipped = {}
    cm_errors = {}

    def first_wave(code, base, cm):
        """The first aux codes the search below measures at this main code (before any refinement)."""
        a_cur = ((base or {}).get('registers') or {}).get('aux', {}).get('value', regs['aux']['value']) if _ok(base) else regs['aux']['value']
        bracket = _aux_bracket(cm, amax) if cm else None
        if bracket:
            first = list(bracket['candidates'])
        elif quick:
            p0 = prev_map.get(str(code), prev_map.get(code, a_cur))
            first = [p0 - 3, p0, p0 + 3]
        else:
            first = sorted({0, round(amax / 3), round(2 * amax / 3), amax})
        skip = {a_cur} if _ok(base) else set()
        out = []
        for a in first:
            if a not in skip and 0 <= a <= amax:
                skip.add(a)
                out.append(a)
        return out

    def requests(code, base, auxes):
        f_guess = base['metrics']['frequency_hz'] if _ok(base) else None
        return [(_set_code(project, main=code, aux=a, guess_hz=f_guess), 'aux%d-m%d' % (a, code), True) for a in auxes]

    # Parallel plan: with headroom for the whole search (CM tables, first waves and refinements of every
    # code), the CM tables of all codes run together and then every code's first wave; refinement pairs run together.
    # The loop below still consumes every result in the sequential order (same decisions).
    ordered = sorted(codes.items())
    per_code_max = 2 + max(9, 4 + 4)          # CM HB runs + bracket (<= 7 + 2) or coarse (<= 4 + 2 x 2) runs
    whole = getattr(ex, 'parallel_ok', lambda: False)() and ex.headroom(per_code_max * len(ordered), reserve=3,
                                                                          processes=12 * len(ordered))
    if whole:
        prefetch_cm(ex, [(base, 'm%d' % code) for code, base in ordered if _ok(base)])
    waves_started = False
    waved = set()
    for code, base in ordered:
        a_cur = ((base or {}).get('registers') or {}).get('aux', {}).get('value', regs['aux']['value']) if _ok(base) else regs['aux']['value']
        tried = {a_cur: base} if _ok(base) else {}
        f_guess = base['metrics']['frequency_hz'] if _ok(base) else None

        def run(a):
            if a in tried or not 0 <= a <= amax:
                return
            if ex.budget - ex.used < 2:
                budget_skipped.setdefault(str(code), set()).add(a)
                return
            tried[a] = ex.measure(_set_code(project, main=code, aux=a, guess_hz=f_guess), 'aux%d-m%d' % (a, code))

        def run_pair(pair):
            _prefetch(ex, requests(code, base, [a for a in pair if a not in tried and 0 <= a <= amax]), reserve=2)
            for a in pair:
                run(a)
        cm = _cm_table(ex, base, 'm%d' % code) if _ok(base) else None
        bracket = _aux_bracket(cm, amax) if cm else None
        if whole and not waves_started:
            # the CM tables ran together: the first waves of every code whose table is known start together
            waves_started = True
            reqs, batch = requests(code, base, first_wave(code, base, cm)), [code]
            for c2, b2 in ordered:
                if c2 > code:
                    known, cm2 = peek_cm(ex, b2) if _ok(b2) else (True, None)
                    if known:
                        reqs += requests(c2, b2, first_wave(c2, b2, cm2))
                        batch.append(c2)
            if _prefetch(ex, reqs, reserve=3):
                waved.update(batch)
        if code not in waved:
            _prefetch(ex, requests(code, base, first_wave(code, base, cm)), reserve=2)
        if bracket is None:
            cm_errors[str(code)] = 'CM needs passive and second-HB-verified selected view; PN fallback'
        if bracket:
            # CM test (passive + active AC, HB-calibrated) brackets the optimum: the classic passive phase-zero code and
            # the operating-calibrated one, +-1; measured PN decides inside
            for a in bracket['candidates']:
                run(a)
            best = max(tried, key=lambda a: score(tried[a])) if tried else None
            if best is not None and best in (min(bracket['candidates']), max(bracket['candidates'])):
                run_pair((best - 1, best + 1))
        else:
            if quick:
                p0 = prev_map.get(str(code), prev_map.get(code, a_cur))
                first = [p0 - 3, p0, p0 + 3]
            else:
                first = sorted({0, round(amax / 3), round(2 * amax / 3), amax})
            for a in first:
                run(a)
            for step in (2, 1):
                if not tried:
                    break
                best = max(tried, key=lambda a: score(tried[a]))
                run_pair((best - step, best + step))
        if not tried:
            return ev, project, codes, {'skipped': 'budget', 'budget_limited': True, 'cm_error': cm_errors,
                                       'budget_skipped': {k: sorted(v) for k,v in budget_skipped.items()}}
        best = max(tried, key=lambda a: score(tried[a]))
        new_codes[code] = tried[best]
        cands[code] = [r for a, r in tried.items() if score(r) > -1e8] or [tried[best]]
        search[str(code)] = {str(a): (round(score(r), 2) if score(r) > -1e8 else None) for a, r in sorted(tried.items())}
        if bracket:
            search[str(code)]['cm'] = dict(bracket, measured_best=best)
    ev2 = _evaluate(new_codes, cell)
    floor = _tr_floor(ev)             # the design misses its TR target: the aux choice keeps the TR it has
    if ev2['status'] != 'pass':
        # the per-code optima can move the end codes so far that the band no longer meets TR/center (aux shifts f0 in
        # Lim/Murphy): choose jointly among the measured candidates -- every combination is checked against the band
        # constraints and ranked like designs (_better); no extra simulation
        import itertools
        keys = sorted(cands)
        n_comb = 1
        for k in keys:
            n_comb *= len(cands[k])
        if n_comb <= 5000:
            for combo in itertools.product(*(cands[k] for k in keys)):
                trial = dict(zip(keys, combo))
                e = _evaluate(trial, cell)
                if _better_floor(e, ev2, floor):
                    ev2, new_codes = e, trial
    info = {'cm_error': cm_errors, 'budget_limited': bool(budget_skipped),
            'budget_skipped': {code: sorted(values) for code, values in budget_skipped.items()},
            'search': search, 'score': 'mean FoM over 10k/100k/1M/10M (declared lookup score), chosen jointly under the band constraints',
            'aux_map': {str(c): (r.get('registers') or {}).get('aux', {}).get('value') for c, r in new_codes.items()}}
    ev2['aux_map'] = info['aux_map']
    if floor is not None:
        info['tr_floor_pct'] = round(100 * floor, 3)
    if judge and ev2['status'] != 'failed':
        judge(ev2, new_codes)
        judge(ev, codes)
    ok, why = _better_floor_decide(ev2, ev, floor)
    info['decision'] = _decision(ok, why, 'per-code aux selection', 'design before the 2f step')
    if ok:
        p2 = copy.deepcopy(project)
        mid = 2 ** (regs['main']['bits'] - 1)
        p2['registers']['aux']['value'] = (new_codes.get(mid, {}).get('registers') or {}).get('aux', {}).get('value', regs['aux']['value'])
        if regs['aux'].get('track'):
            # tracking aux (split tank): the per-code optima set one offset to the tracked code (median), kept for every
            # later re-shape; the measured per-code map stays the evaluation's aux_map
            d = sorted((((r.get('registers') or {}).get('aux') or {}).get('value', 0) - _tracked_aux(regs, c)) for c, r in new_codes.items())
            p2['registers']['aux']['offset'] = int(d[len(d) // 2]) if d else int(regs['aux'].get('offset', 0))
            info['track_offset'] = p2['registers']['aux']['offset']
        return ev2, p2, new_codes, info
    return ev, project, codes, info


def _loopgain_cmd(ex, gen, out, r):
    cmd = [_launch(), 'loopgain', str(gen), '--output', str(out), '--f-ghz', '%.6f' % (r['metrics']['frequency_hz'] / 1e9)]
    return list(ex.lock_command) + cmd if ex.lock_command else cmd


def _denied_under(d):
    """A solver reservation under directory d was refused by the cell ledger."""
    for f in Path(d).rglob('solver-process.json'):
        try:
            if read_json(f).get('state') == 'denied':
                return True
        except (OSError, ValueError):
            continue
    return False


def _loopgain_child(ex, gen, out, r, cancel):
    from ..kernel.runner import run_bounded
    from ..kernel.solver_budget import child_env
    env = child_env(ex.solver_budget.path)
    run_bounded(_loopgain_cmd(ex, gen, out, r), gen, 3600, gen / 'loopgain-lock.log', cancel_event=cancel, env=env)
    return _denied_under(out)


def prefetch_gain(ex, results):
    """Start the first loop-gain run of every measured design without a valid record, in parallel (each code is one
    `launch loopgain` child under the sim lock); _gain consumes them in the sequential order."""
    if not (getattr(ex, 'parallel_ok', lambda: False)() and getattr(_gain, '_vco_real', False)):
        return 0
    todo = []
    for r in results:
        if not _ok(r) or not r.get('_generated'):
            continue
        gen = Path(r['_generated'])
        if _entry_on(ex, 'gain') and _gain_by_entry(ex, read_json(gen / 'project.json')):
            if (gen / GAIN_ENTRY_DIR).exists():
                continue
        else:
            out = gen / 'loopgain'
            if any(_valid_record(d) for d in (gen / 'loopgain', gen / 'loopgain-retry')) or out.exists():
                continue
        if any(Path(x['_generated']) == gen for x in todo):
            continue
        todo.append(r)
    if len(todo) < 2 or not ex.headroom(len(todo), reserve=1, processes=8 * len(todo)):
        return 0
    rt = ex._rt()
    for r in todo:
        gen = Path(r['_generated'])
        if _entry_on(ex, 'gain') and _gain_by_entry(ex, read_json(gen / 'project.json')):
            ex.start_side('lg', gen / GAIN_ENTRY_DIR, _gain_entry_run, ex, gen, r['metrics']['frequency_hz'], _entry_hooks(ex))
        else:
            ex.start_side('lg', gen / 'loopgain', _loopgain_child, ex, gen, gen / 'loopgain', r, rt.cancel)
    ex.log('parallel: loop gain of %d designs' % len(todo))
    return len(todo)


def _valid_record(d):
    try:
        return read_json(Path(d) / 'loopgain.json').get('gm_Z21_ext') is not None
    except (OSError, ValueError):
        return False


@executor_scope
def _gain(ex, r, label):
    """Startup gain of a measured design (launch loopgain, docs/METHODS.md). Every DC/AC and phase HB uses the
    common solver ledger (ex.lg_used counts aggregate calls). Returns None when there is nothing to measure, a dict with 'error' on failure."""
    if not _ok(r) or not r.get('_generated'):
        return None
    gen = Path(r['_generated'])
    if _entry_on(ex, 'gain') and _gain_by_entry(ex, read_json(gen / 'project.json')):
        return _gain_entry(ex, r, label)
    out = gen / 'loopgain'
    cached = {}
    side = ex.take_side('lg', out) if hasattr(ex, 'take_side') else None
    if side is not None:
        # the first run was started in parallel (prefetch_gain): it counts here, in the sequential order
        ex.lg_used += 1
        if side[0] == 'exc':
            raise side[1]
        if side[1]:
            raise BudgetExhausted('solver budget denied in loopgain child')
    for d in (gen / 'loopgain', gen / 'loopgain-retry'):
        # a valid record of the first run or of its retry is reused
        try:
            c = read_json(d / 'loopgain.json')
        except (OSError, ValueError):
            continue
        if c.get('gm_Z21_ext') is not None:
            cached, out = c, d
            break
    if cached.get('gm_Z21_ext') is None and side is None:
        cmd = _loopgain_cmd(ex, gen, out, r)
        from ..kernel.runner import run_bounded
        ledger = getattr(ex, 'solver_budget', None)
        denied = ledger.snapshot()['denied'] if ledger else 0
        ex.lg_used += 1
        run_bounded(cmd, gen, 3600, gen / 'loopgain-lock.log')
        if ledger and ledger.snapshot()['denied'] > denied:
            raise BudgetExhausted('solver budget denied in loopgain child')
    try:
        lg = read_json(out / 'loopgain.json')
    except (OSError, ValueError):
        lg = None
    if lg is None and not (gen / 'loopgain-retry').exists():
        # one retry in a fresh directory: a solver crash (e.g. a segmentation fault while flattening a PDK device in
        # the terminal-gm run) must not fail a design closed; a second failure does
        from ..kernel.runner import run_bounded
        ledger = getattr(ex, 'solver_budget', None)
        denied = ledger.snapshot()['denied'] if ledger else 0
        cmd = [_launch(), 'loopgain', str(gen), '--output', str(gen / 'loopgain-retry'), '--f-ghz', '%.6f' % (r['metrics']['frequency_hz'] / 1e9)]
        if ex.lock_command:
            cmd = list(ex.lock_command) + cmd
        ex.lg_used += 1
        ex.log('%s gain: loopgain failed, one retry' % label)
        run_bounded(cmd, gen, 3600, gen / 'loopgain-retry-lock.log')
        if ledger and ledger.snapshot()['denied'] > denied:
            raise BudgetExhausted('solver budget denied in loopgain child')
        try:
            lg = read_json(gen / 'loopgain-retry' / 'loopgain.json')
            out = gen / 'loopgain-retry'
        except (OSError, ValueError):
            lg = None
    if lg is None:
        ex.log('%s gain: loopgain failed (see %s)' % (label, gen / 'loopgain-lock.log'))
        return {'error': 'loopgain failed', 'log': str(gen / 'loopgain-lock.log')}
    return _gain_record(ex, r, gen, lg, out, label, 'loopgain')


def _gain_record(ex, r, gen, lg, out, label, method):
    """The gain record of a measured design from its vco.loopgain.v3 record `lg` (<out>/loopgain.json): the same for
    the earlier loopgain and for the measure-layer entry (measure.compat.gain_record); `method` (GAIN_METHODS) says
    which of them measured it."""
    from .sizing import gain_class
    # the acceptance uses the loop gain gm*Z21 (drain current -> gate voltage); equal to gm*Rp_drain when the gates sit on
    # the opposite drains, and including the transformer for drain-gate coupled cores (Guo, Lim)
    loop = lg.get('gm_Z21_ext')
    n = lg.get('gate_drain_ratio')
    # name the metric by the structure: one port (gates on the opposite drains, n = 1) -> gm*Rp; a drain-gate
    # transformer -> gm*Z21 with its feedback ratio n (the value and the acceptance are the same loop gain)
    mlabel = 'gm*Rp' if (n is None or abs(float(n) - 1) < 0.02) else 'gm*Z21 (n=%.2f)' % float(n)
    g = {'gm_loop': loop, 'gain_label': mlabel, 'n': n, 'gm_z21': lg.get('gm_Z21_ext'), 'z21_ohm': lg.get('Z21_ohm'),
         'gm_rp': lg.get('gm_Rp_ext'), 'gm_rp_op': lg.get('gm_Rp_op'), 'margin': lg.get('margin'), 'rp_ohm': lg.get('Rp_diff_ohm'),
         'valid': bool(lg.get('valid') and loop is not None), 'port': lg.get('port'), 'merged': [(m['node'], m['to']) for m in lg.get('merged', [])],
         'class': gain_class(loop), 'path': str(out / 'loopgain.json'), 'method': GAIN_METHODS[method]}
    if loop is None:
        g['error'] = 'loopgain did not measure gm_Z21_ext'
    try:
        _evidence(ex, 'add_loopgain', read_json(gen / 'project.json'), g, f_hz=r['metrics']['frequency_hz'], label=label,
                  slices=lg.get('results_rows'))
    except (OSError, ValueError):
        pass
    ex.log('%s gain: %s %.2f margin %.2f Rp %.0f ohm [%s]' % (label, g['gain_label'], g['gm_loop'] or -1, g['margin'] or -1, g['rp_ohm'] or -1, g['class']))
    return g


_gain._vco_real = True

GAIN_ENTRY_DIR = 'gain'                 # <generated>/gain: the loop gain through the measure-layer entry at the HB frequency
GAIN_RESONANCE_DIR = 'gain-resonance'   # ... at the tank resonance (a design point that does not oscillate)
GAIN_TIMEOUT_S = 300                    # one Spectre process of the scan (the time limit of the earlier loopgain)


def _gain_entry_run(ex, gen, f_hz, hooks, f_hint=None):
    """The loop gain of a generated design through the measure-layer entry: measure.scan.scan of its own state (the
    codes and bias it netlists), evaluated at `f_hz` (the HB frequency); `f_hz` None: at the tank resonance the scan
    finds in its window around `f_hint`. Writes and returns the vco.loopgain.v3 record (<gen>/gain/loopgain.json, or
    <gen>/gain-resonance/loopgain.json), None when the scan has no value there (the reason is in <dir>/failure.json).
    Runs in any thread (prefetch_gain); a spent budget raises BudgetExhausted."""
    from ..measure import compat as MC, scan as MS
    gen = Path(gen)
    out = gen / (GAIN_ENTRY_DIR if f_hz is not None else GAIN_RESONANCE_DIR)
    try:
        cached = read_json(out / 'loopgain.json')
        if cached.get('gm_Z21_ext') is not None:
            return cached
    except (OSError, ValueError):
        pass
    project = read_json(gen / 'project.json')
    code = int(project['registers']['main']['value'])
    out.mkdir(parents=True, exist_ok=True)
    try:
        res = MS.scan(gen, [code], f_eval=f_hz, out_dir=out / 'measure', lock=ex.lock_command or False,
                      f_hint=f_hz if f_hz is not None else f_hint, timeout_s=GAIN_TIMEOUT_S, **hooks)
    except MS.MeasureError as exc:
        write_json(out / 'failure.json', {'error': str(exc)[:400]})
        return None
    entry = res['codes'][0]
    lg = MC.gain_record(entry, gen)
    if entry['status'] != 'measured' or lg.get('gm_Z21_ext') is None:
        write_json(out / 'failure.json', {'status': entry['status'], 'failure_class': entry.get('failure_class'),
                                          'run_dir': entry.get('run_dir'), 'warning': lg.get('warning')})
        return None
    try:
        # the rows of the scan go to the long table of the cell; the record keeps where they are (loopgain.csv is
        # formed from them)
        from . import evidence_pack
        ref = evidence_pack.table_add(Path(ex.workdir) / 'evidence', res.get('rows'), res.get('supply_roles'), res.get('fixtures'))
        if ref:
            lg['results_rows'] = [ref]
    except Exception as exc:  # noqa: BLE001 - the table never fails a measurement
        ex.log('evidence pack: long table of the loop gain failed: %s' % str(exc)[:120])
    write_json(out / 'loopgain.json', lg)
    return lg


def _gain_entry(ex, r, label, resonance=False, f_hint=None):
    """_gain through the measure-layer entry (flow option measure_entry `gain`): the gain record of the design from
    measure.scan at its HB frequency; resonance=True (a design point that does not oscillate, docs/RULES.md Startup
    gain): at the tank resonance of the scan around `f_hint`. ex.lg_used counts the scans that ran."""
    gen = Path(r['_generated'])
    out = gen / (GAIN_RESONANCE_DIR if resonance else GAIN_ENTRY_DIR)
    f_hz = None if resonance else float(r['metrics']['frequency_hz'])
    lg = None
    side = ex.take_side('lg', out) if (hasattr(ex, 'take_side') and not resonance) else None
    if side is not None:
        # started in parallel (prefetch_gain): it counts here, in the sequential order
        ex.lg_used += 1
        if side[0] == 'exc':
            raise side[1]
        lg = side[1]
    else:
        try:
            lg = read_json(out / 'loopgain.json')
        except (OSError, ValueError):
            lg = None
        if lg is None or lg.get('gm_Z21_ext') is None:
            ex.lg_used += 1
            lg = _gain_entry_run(ex, gen, f_hz, _entry_hooks(ex), f_hint=f_hint)
    if lg is None:
        ex.log('%s gain: the tank scan gave no loop gain (see %s)' % (label, out / 'failure.json'))
        return {'error': 'loop gain through the measure entry failed', 'log': str(out / 'failure.json'),
                'method': GAIN_METHODS['tsl_resonance' if resonance else 'tsl_f']}
    if resonance:
        # the record is of the resonance the scan found, not of the estimate that centred its window
        r = dict(r, metrics=dict(r.get('metrics') or {}, frequency_hz=lg.get('f_hz') or f_hint))
    g = _gain_record(ex, r, gen, lg, out, label, 'tsl_resonance' if resonance else 'tsl_f')
    if resonance:
        g.update(f_hz=lg.get('f_hz'), f_estimate_hz=f_hint, evaluated_at=lg.get('evaluated_at'))
    return g


def design_summary(generated_dir):
    """Device-level summary of a generated design for the lookup table (reuse as a reference next time)."""
    g = read_json(Path(generated_dir) / 'graph.json')
    proj = read_json(Path(generated_dir) / 'project.json')
    by = {i['name']: i for i in g['instances']}
    devs, bias, inds, caps, ks = [], [], [], [], []
    for i in g['instances']:
        q = i['parameters']
        if i['role'] in ('nmos', 'pmos'):
            d = {'name': i['name'], 'type': i['role'], 'w_finger_um': round(q.get('w', 0) * 1e6, 4), 'l_um': round(q.get('l', 0) * 1e6, 4),
                 'nf': int(q.get('nf', 1)), 'm': int(q.get('m', 1)), 'w_total_um': round(q.get('w', 0) * q.get('nf', 1) * q.get('m', 1) * 1e6, 3)}
            (bias if i['name'].startswith('MB') else devs).append(d)
        elif i['role'] == 'ind':
            inds.append({'name': i['name'], 'l_nh': round(q['l'] * 1e9, 5), 'rs_ohm': round(by.get('RS' + i['name'], {}).get('parameters', {}).get('r', 0), 4)})
        elif i['role'] == 'cap':
            from ..kernel.fabrication import fixed_cap_value
            cv = fixed_cap_value(i)
            caps.append(dict({'name': i['name'], 'c_ff': round(cv * 1e15, 3) if cv is not None else None},
                             **({'l_um': round(q['l'] * 1e6, 4), 'w_um': round(q['w'] * 1e6, 4), 'mimflag': q.get('mimflag')} if 'c' not in q and 'l' in q else
                                {k: q[k] for k in ('nv', 'nh', 'stm', 'spm') if k in q} if 'c' not in q else {})))
        elif i['role'] == 'mutual':
            ks.append({'pair': [q['ind1'], q['ind2']], 'k': q['coupling']})
    banks = {}
    for sc in g.get('subcircuits', []):
        if sc['name'].startswith('CT_') and 'U_' in sc['name']:
            banks[sc['name']] = [dict({'name': i['name'], 'role': i['role']},
                                      **{k: (round(v * 1e6, 4) if k in ('w', 'l') else v) for k, v in i['parameters'].items()
                                         if k in ('w', 'l', 'nf', 'm', 'c', 'r', 'layer')})
                                 for i in sc['instances'] if i['role'] in ('cap', 'nmos', 'pmos', 'res')]
    # w/l in um for devices, resistors and MIM/MOM caps; 'c' (F) only for ideal capacitors
    p = proj['parameters']
    return {'core_devices': devs, 'bias_devices': bias, 'inductors': inds, 'couplings': ks, 'fixed_caps': caps, 'bank_unit_cells': banks,
            'registers': {k: {'bits': v['bits'], 'value': v['value']} for k, v in proj['registers'].items()},
            'parameters': {k: p.get(k) for k in ('vdd', 'vdc', 'L_scale', 'bank_cap_scale', 'aux_cap_scale', 'core_width_scale', 'core_length_scale', 'loss_scale') if k in p},
            'generated_dir': str(generated_dir)}


def _gain_check(ev, cell):
    """Startup gain is part of the acceptance (docs/RULES.md Startup gain): the minimum loop gain gm*Z21
    over the evaluated codes >= cell['gain_min'] (default GAIN_ACCEPT = 3; the design target 4 is pursued by the gain
    recovery and kept only if it ranks better). Not measurable -> not accepted."""
    from .sizing import GAIN_ACCEPT
    if not ev or ev.get('status') == 'failed' or 'checks' not in ev:
        return ev
    g = ev.get('gain') or {}
    gm_rp = _loop(g) if (not g.get('error') and g.get('valid')) else None
    if not isinstance(gm_rp, (int, float)) or not math.isfinite(gm_rp):
        # fail closed: a design without a valid startup-gain measurement is not accepted (it is reported as such)
        ev['checks']['gain'] = False
        ev['gain_unchecked'] = True
        ev.pop('gain_shortfall', None)
        ev['status'] = 'constraint_fail'
        return ev
    ev.pop('gain_unchecked', None)
    ev['checks']['gain'] = gm_rp >= float(cell.get('gain_min', GAIN_ACCEPT)) - 1e-9
    tail_eq = _tail_equivalent(ev, cell)
    # the TT check (with PVT points: the TT equivalent of the H1 acceptance) is kept for comparisons with a design
    # whose PVT points are not measured (_rank_view)
    from . import pvtdesign
    if pvtdesign.enabled(cell):
        ev['gain_tt_ok'] = ev['checks']['gain']
    ev['gain_shortfall'] = round(max(0.0, float(cell.get('gain_min', GAIN_ACCEPT)) - gm_rp), 6)
    if tail_eq is not None:
        # a tail-table design: its TT gains are lowered on purpose per code; the TT-equivalent acceptance is the H1 gain
        # each code's TT gain predicts with that code's measured H1 / TT ratio (docs/RULES.md Tail resistor array)
        ev['checks']['gain'] = tail_eq['ok']
        if pvtdesign.enabled(cell):
            ev['gain_tt_ok'] = tail_eq['ok']
        ev['gain_shortfall'] = tail_eq['shortfall']
        ev['gain_tt_equivalent'] = tail_eq
    # PVT design points measured for this design (docs/RULES.md PVT design points): the acceptance is the H1 loop gain
    # (replacing the TT minimum >= 3) and the PVT band
    pvtdesign.apply_checks(ev, cell)
    ev['status'] = 'pass' if all(ev['checks'].values()) else 'constraint_fail'
    return ev


def _tail_equivalent(ev, cell):
    """TT-equivalent gain check of a tail-table design (ev['h1_ratio_codes'] from its PVT points): per code the TT loop
    gain x its H1 / TT ratio against the H1 acceptance; None for other designs."""
    from . import pvtdesign
    rc = ev.get('h1_ratio_codes')
    per = (ev.get('gain') or {}).get('per_code') or {}
    if not rc or not per:
        return None
    est = {}
    for c, r in rc.items():
        t = per.get(str(c), per.get(c))
        if isinstance(t, (int, float)) and isinstance(r, (int, float)):
            est[str(c)] = round(t * r, 4)
    if not est or len(est) < len(rc):
        return None
    gmin = float(pvtdesign.opt(cell, 'pvt_gain_min'))
    low = min(est.values())
    r0 = rc.get('0', rc.get(0)) or min(rc.values())
    return {'h1_est': est, 'ok': low >= gmin - 1e-9, 'shortfall': round(max(0.0, gmin - low) / (r0 if r0 > 0 else 1.0), 6)}


def _rank_view(e, other):
    """(status, checks) of e for a comparison with other: when only one of them carries PVT points of its own design, it
    is ranked on its TT checks (pvt_band dropped, the gain by its TT / TT-equivalent check), so a design whose PVT points
    are not measured yet (recovery probe, explore variant before its points) is compared like for like."""
    from . import pvtdesign
    checks = dict(e.get('checks') or {})
    if e.get('status') == 'failed' or pvtdesign.valid(e) == pvtdesign.valid(other) or not pvtdesign.valid(e):
        return e.get('status'), checks
    checks.pop('pvt_band', None)
    if 'gain_tt_ok' in e:
        checks['gain'] = bool(e['gain_tt_ok'])
    return ('pass' if all(checks.values()) else 'constraint_fail'), checks


SWING_EXPLORE = 0.7   # swing/limit below this also explores L up
NO_START = ('no_oscillation', 'no_growing_mode')
GAIN_PROBE_L = (1.4,)   # L-up gain probe factor(s)
GAIN_PROBE_BANK_RATIO = (0.7,)   # bank C-ratio probe: switch width per capacitance factor(s)
GAIN_PROBE_AUX_Q = (2.5,)        # aux-bank Q probe: aux switch width per capacitance factor(s)
TR_TRIM_ABOVE = 1.08             # TR trim after the probes: HB TR above this x TR_min goes back to L
TR_TRIM_CENTER_TOL = 0.03        # ... and a band center more than this above f0 (re-centered with L)


def _aux_loads_tank(project):
    """True when an aux bank loads the differential tank: single-ended on a main-bank node (Murphy: aux_on_tank) or
    differential between two non-ground nodes (Lim: drain winding DP/DN). False for a bank on a common-mode node only
    (Hegazi tail S) or without an aux bank."""
    from ..kernel.generator import make_graph, aux_on_tank
    if 'aux' not in project.get('registers', {}):
        return False
    try:
        g, _ = make_graph(copy.deepcopy(project))
    except Exception:
        return False
    if aux_on_tank(g):
        return True
    gnd = {'VSS', '0', 'GND', 'gnd'}
    for x in g['instances']:
        if str(x.get('master', '')).startswith('CT_R3_aux'):
            p, n = x['nodes'].get('P'), x['nodes'].get('N')
            if p not in gnd and n not in gnd:
                return True
    return False


def _bank_switch_total(project, bank='main'):
    """Total LSB switch width (um) of a bank as generated (no simulation), None if it cannot be built."""
    from ..kernel.generator import make_graph
    from ..measure import bankpre
    try:
        g, q = make_graph(copy.deepcopy(project))
        return bankpre.unit_summary(g, q.get('binding'), bank).get('switch_w_total_um')
    except Exception:
        return None


def _no_start(ev):
    """A failed evaluation whose cause is a code that does not oscillate (startup gain too low), not a solver problem."""
    if not ev or ev.get('status') != 'failed':
        return False
    return ev.get('failure_class') in NO_START or 'no oscillation' in (ev.get('reason') or '').lower()


def _gain_probes(rec, ctx=None):
    """Gain-recovery probes: every knob of the registry (vco_studio/autodesign/gainmodel.py), the structure's recipe knobs first, then bias (vdc structures: the shape re-steers VDC; self-biased cores
    with VDD as a design variable: the next supply level of the supply plan), width (total core width with the
    multiplier m at the same power, bias-voltage cores), and the Rp knobs of every structure (TR margin, bank C ratio,
    aux Q, L up). The channel length stays at the PDK minimum. Returns dicts {param, kind, name,
    factors, note, knob, skipped}."""
    from . import strategies
    return strategies.gain_knobs(rec).probes(rec, ctx)       # the structure's gain_knobs strategy (default: registry)


_LEGACY_KIND = {'tr_margin': 'tr_margin', 'bank_ratio': 'bank_ratio', 'aux_q': 'aux_q', 'L': 'L', 'width': 'width',
                'bias:vdd': 'bias', 'tail_r.table': 'tail_r'}


def _probe_key(e, cell=None):
    """Ranking of recovery probes before their 2f step: status, then the H1 loop gain when the PVT points are measured
    (the acceptance; probes and the input design all carry them, _probe_pvt; capped at the cell's H1 acceptance
    pvt_gain_min), then the TT gain shortfall, then the minimum loop gain."""
    from . import pvtdesign as P
    rank = {'pass': 2, 'constraint_fail': 1, 'failed': 0}.get(e.get('status'), 0)
    loop = _valid_loop(e.get('gain'))
    loop = -1.0 if loop is None else loop
    short = e.get('gain_shortfall')
    pv = (e.get('pvt') or {}) if P.valid(e) else {}
    h1 = pv.get('gain_h1')
    if pv.get('gain_h1_codes') and isinstance(h1, (int, float)) and isinstance(pv.get('ratio'), (int, float)) and pv['ratio'] > 0:
        # a tail-table design lowers its TT loop gain on purpose: its loop-gain term is the worst-code H1 in TT units
        loop = h1 / pv['ratio']
    h1 = min(float(h1), float(P.opt(cell or {}, 'pvt_gain_min'))) if isinstance(h1, (int, float)) and math.isfinite(h1) else -1.0
    return (rank, h1, -short if isinstance(short, (int, float)) else -1e9, loop)


def _gain_recover(ex, project, cell, ev, codes, rec):
    """Bounded gain repair, also for a design whose code does not oscillate.

    Every probe starts from the input design and is shaped at the same center power and frequency (_shape, with the
    per-code bias table of vdc structures); its loop gain is measured at the three codes. Gain first, 2f after: the
    probes are ranked by status, gain shortfall below the acceptance and loop gain; only the best probe runs the
    structure's 2f step, and it replaces the input when it ranks better (_better: status, gain shortfall, then the
    four-offset FoM). The design target 4 is pursued even when the acceptance 3 is met; an incomplete 2f step is
    recorded, not a veto.
    """
    from .sizing import GAIN_TARGET
    info = {'attempts': [], 'adopted': False, 'before': copy.deepcopy(ev)}
    best, best_project, best_codes = ev, project, codes
    g = ev.get('gain') or {}
    target = float(cell.get('gain_target', GAIN_TARGET))
    failed = ev['status'] == 'failed'
    base_gain = None if failed else _valid_loop(g)
    if failed and not _no_start(ev):
        info['skipped'] = 'base failed for a reason other than startup (%s)' % (ev.get('reason') or '')[:120]
        return best, best_project, best_codes, info
    if not failed and base_gain is None:
        info['skipped'] = 'startup gain unavailable'
        return best, best_project, best_codes, info
    if base_gain is not None and base_gain >= target - 1e-9:
        info['skipped'] = 'gain target already met'
        return best, best_project, best_codes, info
    info['entry'] = 'no-start' if failed else 'gain below target'
    original_budget = ex.budget
    start = ex.used
    # the recovery has its own HB pool on top of the base design's budget (a reserve cut from the base
    # budget ran out inside the first probe); the cell's total solver-process cap still applies
    limit = max(0, int(cell.get('gain_budget', 48)))
    ex.budget = start + limit
    info['budget'] = limit
    try:
        best, best_project, best_codes = _recover_probes(ex, project, cell, ev, codes, rec, info, target, failed, base_gain)
    finally:
        # one exit for every path: the executor budget is always restored
        info['sims_used'] = ex.used - start
        ex.budget = original_budget
    return best, best_project, best_codes, info


def _deficits(e, cell):
    """Normalized shortfall of the non-gain lookup constraints (0 when met): center error beyond its tolerance, TR
    below TR_min, band-center power above the cap (relative)."""
    tol = cell.get('f_tol', 0.15)
    center = abs(e['center_hz'] / cell['f0_hz'] - 1)
    tr_min = cell.get('tr_min', 0.30)
    cap = cell['p_cap_mw'] * (1 + cell.get('p_tol', 0.10))
    pc = e.get('p_center_mw', e.get('p_max_mw'))
    return {'center': max(0.0, center - tol) / tol, 'tr': max(0.0, tr_min - e['tr_pct'] / 100) / tr_min,
            'power': max(0.0, pc / cap - 1) if pc is not None else 0.0}


def _tr_scan_offset(ex, project, cell, ev):
    """HB TR minus tank-scan TR of the same design (the end codes scanned once, no HB), bounded to [-5, +8] points:
    the TR-margin probe aims its scan at the HB target (the scan TR can differ from the HB TR by a few points)."""
    try:
        top = 2 ** project['registers']['main']['bits'] - 1
        f0, tr_min = cell['f0_hz'], cell.get('tr_min', 0.30)
        lo = _scan(ex, _set_code(project, main=0), 0, f0 * (1 - tr_min / 2), 'trofs-lo')
        hi = _scan(ex, _set_code(project, main=top), top, f0 * (1 + tr_min / 2), 'trofs-hi', gm_given=(lo or {}).get('terminal_gm'))
        if not lo or not hi or not lo.get('f_hz') or not hi.get('f_hz') or ev.get('tr_pct') is None:
            return 0.0
        tr_scan = (hi['f_hz'] - lo['f_hz']) / ((hi['f_hz'] + lo['f_hz']) / 2)
        return round(min(0.08, max(-0.05, ev['tr_pct'] / 100 - tr_scan)), 4)
    except (DesignInvalid, KeyError, TypeError, ZeroDivisionError):
        return 0.0


def _same_value(a, b):
    try:
        return a is not None and abs(float(a) - float(b)) <= 1e-9 * max(1.0, abs(float(b)))
    except (TypeError, ValueError):
        return a == b


def _valid_loop(g):
    """The loop gain of a gain record if it is a valid finite measurement, else None."""
    g = g or {}
    v = _loop(g) if (g.get('valid') and not g.get('error')) else None
    return v if isinstance(v, (int, float)) and math.isfinite(v) else None


RECOVER_TIER2 = ('width', 'bias:vdd', 'L', 'aux_q')   # knobs tried only when the first tier (recipe knobs, tr_margin,
#                                                       bank_ratio and the tail-code stage) does not reach the acceptance:
#                                                       adopted 1/34, 0/19, 1/83, 1/83 in the 42-cell regression
#                                                       (first tier: tail table 11/24, bank ratio 13/83, TR margin 10/83)
RECOVER_PRUNE_MARGIN = 0.25    # a value is dropped before its scan when its model prediction x (1 + this) misses the acceptance
RECOVER_PRUNE_PLAN_MARGIN = 0.5   # ... for a supply-plan prediction (the margin of the plan's early gain stop)


def _probe_tiers(probes, rec=None):
    """Flow option recover_prune: the recovery knobs in two tiers, by the structure's gain_knobs strategy
    (vco_studio/autodesign/strategies.py; default: the recipe knobs, tr_margin, bank_ratio, any knob registered from outside and
    the stage knob tail_r.table first; RECOVER_TIER2 in that order second)."""
    from . import strategies
    return strategies.gain_knobs(rec).tiers(probes, rec)


def _prediction_prunes(probe, pred, ctx, cell, ev, base_gain):
    """Flow option recover_prune: the reason a knob value is not screened because its prediction misses the gain
    acceptance even with the margin, else None (no prediction, an untrusted model, or a no-start input: screened as
    before). A unified-model prediction (width at the same bias, an upper bound; L) is carried to the measured loop
    gain of the lowest code by the model's own ratio and compared with the TT acceptance of the cell (gain_min, the
    TT equivalent of the H1 acceptance); a supply-plan prediction (bias:vdd) is the plan's acceptance-point gain and is
    compared with that acceptance."""
    from .sizing import GAIN_ACCEPT
    from . import pvtdesign as P
    if not pred:
        return None
    if probe['name'] == 'bias:vdd':
        g = pred.get('gain')
        need = float(P.opt(cell, 'pvt_gain_min')) if P.enabled(cell) else float(cell.get('gain_min', GAIN_ACCEPT))
        margin = float(cell.get('recover_prune_plan_margin', RECOVER_PRUNE_PLAN_MARGIN))
        if isinstance(g, (int, float)) and math.isfinite(g) and g > 0 and g * (1 + margin) < need:
            return 'predicted acceptance gain %.3g x %.2f below %.3g (supply plan)' % (g, 1 + margin, need)
        return None
    m = ctx.get('model') or {}
    g = pred.get('gain', pred.get('gain_same_bias'))
    ref = m.get('g_ref')
    per = ((ev or {}).get('gain') or {}).get('per_code') or {}
    b0 = per.get('0', per.get(0))
    if not isinstance(b0, (int, float)) or not math.isfinite(b0):
        b0 = base_gain
    if not m.get('trusted') or not all(isinstance(x, (int, float)) and math.isfinite(x) and x > 0 for x in (g, ref, b0)):
        return None
    need = float(cell.get('gain_min', GAIN_ACCEPT))
    margin = float(cell.get('recover_prune_margin', RECOVER_PRUNE_MARGIN))
    est = b0 * g / ref
    if est * (1 + margin) < need:
        return 'predicted loop gain %.3g (measured %.3g x model %.3g) x %.2f below the acceptance %.3g' % (
            est, b0, g / ref, 1 + margin, need)
    return None


def _verify_prefetch(ex, new, nver, info, target):
    """Flow option recover_prune: the first realize HB of the two probes about to be verified starts together (the
    executor's prefetch: the sequential code consumes both in its own order, nothing else changes). The second probe is
    verified unless the first meets the gain target, so nothing is started ahead when the first probe's screen already
    predicts that (2 x its governing margin >= target), nor without room in the recovery pool."""
    if len(new) < 2 or nver < 2 or not getattr(ex, 'parallel_ok', lambda: False)():
        return 0
    if 2.0 * float(new[0][0].get('margin_governing') or 0.0) >= target or ex.budget - ex.used < 18:
        return 0
    reqs = []
    for _, trial, pcell, attempt in new[:2]:
        label = 'gain-recover-%d' % (info['attempts'].index(attempt) + 1)
        reqs.append(_realize_first(trial, pcell, PowerKnob(pcell, trial), label))
    return _prefetch(ex, reqs, reserve=9)


def _recover_probes(ex, project, cell, ev, codes, rec, info, target, failed, base_gain):
    """Screen every probe with the general tank scan (_presize: DC/AC only, no HB), verify the best-screened probes with
    HB+hbnoise and the loop gain, then the structure's 2f step on the chosen one. A probe is a gain repair only if it
    keeps center, TR and band-center power at least as well as the input design (absolute for a no-start input)."""
    from .sizing import GAIN_ACCEPT
    best, best_project, best_codes = ev, project, codes
    off = _tr_scan_offset(ex, project, cell, ev) if not failed else 0.0
    info['tr_scan_offset'] = off
    cell = dict(cell, tr_scan_offset=off)
    # TR repair inside a probe: just above TR_min (keeps the L the probe trades for), a second step only when the first
    # falls short (one step can stop just below TR_min)
    recovery_cell = dict(cell, p_target_frac=0.97, local_power_fit=True, tr_repair_margin=1.03, tr_repair_steps=2)
    info['acceptance'] = {'f_tol': cell.get('f_tol', 0.15), 'p_target_frac': 0.97, 'p_cap_mw': cell['p_cap_mw'],
                          'power_at': 'band center', 'gain_min': cell.get('gain_min', GAIN_ACCEPT), 'gain_target': target}
    seen = {json.dumps([project['parameters'], project['registers'], project.get('overrides', {})], sort_keys=True)}
    screened = []
    # 1. screen (tank scans): the governing startup margin at the target power, TR and band of each probe
    unified = cell.get('gain_unified', True) is not False
    ctx = {'project': project, 'cell': cell, 'rec': rec, 'seen': seen, 'plan': cell.get('_vdd_plan'), 'legacy': not unified,
           'model': _recovery_model(ex, project, cell) if unified and not failed else None}
    if ctx['model']:
        info['model'] = {k: ctx['model'].get(k) for k in ('source', 'gm1', 'G_t', 'G_d', 'phi', 'kc', 'g_ref', 'trusted')}
    # flow option recover_prune (vco_studio/autodesign/flowopts.py): the knobs in two tiers by their hit rate (the second only when
    # the first does not reach the gain acceptance), model predictions drop hopeless values before their tank scan, the
    # first HB of the two verified probes starts together. Off: one tier with every knob, as before.
    from . import flowopts
    prune = flowopts.on(cell, 'recover_prune')
    probes = _gain_probes(rec, ctx)
    tiers = _probe_tiers(probes, rec) if prune else [probes]
    nver = int(cell.get('recovery_verify', 2))
    # rank: TR at least TR_min first, then the governing margin (startup gain / 2 at the target power)
    tr_min_pct = 100 * cell.get('tr_min', 0.30)
    off_pct = 100 * float(cell.get('tr_scan_offset', 0.0))

    def screen(tier):
        """Tank-scan screen of one tier's probes; returns them ranked (best first)."""
        new = []
        for probe in tier:
            if probe.get('skipped'):
                info.setdefault('knobs_not_applicable', []).append({'name': probe['name'], 'reason': probe['skipped']})
                continue
            if probe.get('mode') == 'stage':
                # measured as its own stage after the screened probes (_tail_stage)
                info.setdefault('stage_knobs', []).append(probe['name'])
                continue
            for factor in probe['factors']:
                attempt = {'param': probe['param'], 'kind': probe['kind'], 'knob': probe['name'], 'knob_kind': probe['knob_kind'],
                           'factor': factor, 'adopted': False}
                info['attempts'].append(attempt)
                trial = copy.deepcopy(project)
                trial.pop('bias_table', None)
                pcell = dict(recovery_cell)
                ctx['attempt'] = attempt
                pred = probe['knob'].predict(ctx, factor)
                if pred:
                    attempt['predicted'] = pred
                if prune:
                    gone = _prediction_prunes(probe, pred, ctx, cell, ev, base_gain)
                    if gone:
                        attempt.update(status='skipped', reason=gone, pruned=True)
                        continue
                why = probe['knob'].apply(trial, pcell, factor, ctx)
                if why:
                    attempt.update(status='skipped', reason=why)
                    continue
                if not _legal(trial):
                    attempt.update(status='skipped', reason='outside PDK geometry limits')
                    continue
                try:
                    _apply_q(trial, cell)
                    steps = _presize(ex, trial, pcell, knob=PowerKnob(pcell, trial))
                except DesignInvalid as exc:
                    attempt.update(status='skipped', reason=str(exc)[:200])
                    continue
                except BudgetExhausted:
                    attempt.update(status='skipped', reason='solver budget exhausted while screening')
                    break
                last = _presize_state(steps)
                if last is None:
                    attempt.update(status='skipped', reason='tank scan gave no result')
                    continue
                attempt['screen'] = {k: last.get(k) for k in ('margin_governing', 'tr_pct', 'f_lo_ghz', 'f_hi_ghz', 'dc_power_mw')}
                twin = next((a for _, _, _, a in screened if a['screen'] == attempt['screen']), None) if probe['kind'] in ('bank_ratio', 'aux_q') else None
                if twin is not None:
                    # the bank C-ratio probe gave the same tank as an earlier probe (the switch change was absorbed by the
                    # PDK device limits): no new information, so it does not take a verification slot
                    attempt.update(status='skipped', reason='same tank scan as the %s probe' % twin['kind'])
                    continue
                screened.append((last, trial, pcell, attempt))
                new.append((last, trial, pcell, attempt))
        new.sort(key=lambda t: (t[0]['tr_pct'] + off_pct >= tr_min_pct * 0.999, t[0]['margin_governing']), reverse=True)
        for i, (_, _, _, attempt) in enumerate(new):
            attempt['status'] = 'screened'
            if i >= nver:
                attempt['reason'] = 'screened below the verified probes'
        return new
    # 2. verify with HB the best-screened probes, while the recovery pool lasts
    cand = None
    broken = None        # a verified probe rejected only for its band-center power (the tail stage may cut it back)

    def verify(trial, pcell, attempt, split=0.0):
        nonlocal cand, broken
        label = 'gain-recover-%d' % (info['attempts'].index(attempt) + 1)
        used = ex.used
        try:
            knob = PowerKnob(pcell, trial)
            e2, p2, c2 = _shape(ex, trial, pcell, knob, split, label, tr_shrink=False)
            if e2['status'] != 'failed' and pcell.get('f_tol', 0.15) != cell.get('f_tol', 0.15):
                # shaped with a tighter centering (TR trim): judged with the cell's own tolerances
                again = _evaluate(c2, cell)
                if again.get('checks'):
                    e2.update(checks=again['checks'], status=again['status'])
            if e2['status'] != 'failed':
                e2['gain'] = _gain_min(ex, c2, label)
                _gain_check(e2, cell)
                _probe_pvt(ex, p2, cell, e2, c2, label, attempt)
            g2 = _valid_loop(e2.get('gain'))
            d2 = _deficits(e2, cell) if e2['status'] != 'failed' else None
            d0 = None if failed else _deficits(ev, cell)
            worse = [] if d2 is None else [k for k in d2 if d2[k] > (d0[k] if d0 else 0.0) + 0.01]
            kept = e2['status'] != 'failed' and not worse
            attempt.update(status=e2['status'], gain_min=g2, checks=e2.get('checks'), tr_pct=e2.get('tr_pct'),
                           p_center_mw=e2.get('p_center_mw'), parameters=copy.deepcopy(p2['parameters']),
                           bias_table=p2.get('bias_table'), partial=bool(e2.get('budget_stopped') or (e2.get('gain') or {}).get('budget_stopped')))
            if e2.get('pvt'):
                attempt['pvt'] = {k: e2['pvt'].get(k) for k in ('gain_h1', 'ratio', 'gain_ok')}
            if e2['status'] == 'failed':
                attempt['reason'] = (e2.get('reason') or '')[:160]
            elif not kept:
                attempt['reason'] = 'breaks %s (not a gain repair)' % ', '.join(worse)
                from . import pvtdesign as P
                if worse == ['power'] and P.valid(e2) and (broken is None or _probe_key(e2, cell) > _probe_key(broken[0], cell)):
                    broken = (e2, p2, c2, label)
            elif g2 is None:
                attempt['reason'] = 'loop gain not measurable (fail closed)'
            ref = cand[0] if cand else best
            improves = failed or cand is not None or (g2 is not None and base_gain is not None and g2 > base_gain)
            if kept and _probe_key(e2, cell) > _probe_key(ref, cell) and improves:
                cand = (e2, p2, c2, label, attempt)
                attempt['reason'] = attempt.get('reason') or 'best verified probe'
            elif kept and not attempt.get('reason'):
                attempt['reason'] = 'gain did not improve'
        except DesignInvalid as exc:
            attempt.update(status='skipped', reason=str(exc)[:200])
        finally:
            attempt['sims_used'] = ex.used - used

    def met():
        return cand and cand[0]['status'] == 'pass' and (_valid_loop(cand[0].get('gain')) or 0) >= target - 1e-9
    def reached():
        """recover_prune: the best verified design (else the input) meets the gain acceptance (the H1 loop gain with PVT
        points, else the TT minimum): the second tier is not tried."""
        e0 = cand[0] if cand else (None if failed else ev)
        return bool(e0) and e0.get('status') != 'failed' and bool((e0.get('checks') or {}).get('gain'))
    runner = None
    for ti, tier in enumerate(tiers):
        if ti:
            names = [q['name'] for q in tier if not q.get('skipped') and q.get('mode') != 'stage']
            if reached() or info.get('stopped') == 'budget' or not names:
                info['tier2'] = {'knobs': names, 'screened': False,
                                 'reason': 'recovery budget' if info.get('stopped') == 'budget' else
                                           'the first tier reached the gain acceptance' if reached() else 'no applicable knob'}
                break
            info['tier2'] = {'knobs': names, 'screened': True, 'reason': 'the first tier did not reach the gain acceptance'}
        cand_in, broken_in = cand, broken
        new = screen(tier)
        todo = new[:nver]
        if ti:
            # the second tier does not get verification slots of its own: a probe of it is verified when its screen
            # ranks among the best `recovery_verify` of every probe screened in this recovery (both tiers), i.e. when
            # the one-tier recovery would have verified it. Otherwise a hard cell verified four probes instead of two
            # and the pool was gone before the 2f step of the chosen probe (Guo 20 GHz / 10 mW, 8-cell comparison)
            order = sorted(screened, key=lambda t: (t[0]['tr_pct'] + off_pct >= tr_min_pct * 0.999, t[0]['margin_governing']), reverse=True)
            top = [t[3] for t in order[:nver]]
            todo = [t for t in new if any(t[3] is a for a in top)]
            for t in new:
                if t not in todo:
                    t[3]['reason'] = 'screened below the verified probes (both tiers)'
            info['tier2']['verified'] = [t[3].get('knob') for t in todo]
        try:
            if prune:
                _verify_prefetch(ex, todo, nver, info, target)
            for last, trial, pcell, attempt in todo:
                if ex.budget - ex.used < 9:
                    attempt['reason'] = 'gain recovery budget'
                    info['stopped'] = 'budget'
                    break
                verify(trial, pcell, attempt)
                if met():
                    info['stopped'] = 'gain target met'
                    break
            if ti == 0:
                # TR trim: the verified design (best probe, else the input) whose HB TR is well above the design TR gives
                # the excess back to L: bank (and aux) down to about 1.03 x TR_min, re-centered with L alone, TR repair to
                # 1.03 x TR_min if it undershoots. The tank scan cannot aim this: the HB TR of width-power structures moves with
                # the core width the oscillating power needs
                src = (cand[0], cand[1]) if cand else ((ev, project) if not failed else (None, None))
                if not met() and src[0] is not None and src[0].get('tr_pct') is not None and info.get('stopped') != 'budget':
                    tr_hb = src[0]['tr_pct'] / 100
                    tr_min = float(cell.get('tr_min', 0.30))
                    gsrc = _valid_loop(src[0].get('gain'))
                    # a trim that does not run is recorded in info['tr_trim'] only (the attempts list holds what was tried)
                    high = (src[0].get('center_hz') or cell['f0_hz']) / cell['f0_hz'] - 1
                    if tr_hb <= tr_min * TR_TRIM_ABOVE and high <= TR_TRIM_CENTER_TOL:
                        info['tr_trim'] = 'HB TR %.1f %% is within %.2f x TR_min and the band center within %.0f %% above f0' % (
                            100 * tr_hb, TR_TRIM_ABOVE, 100 * TR_TRIM_CENTER_TOL)
                    elif gsrc is not None and gsrc >= target - 1e-9:
                        info['tr_trim'] = 'gain target already met'
                    elif ex.budget - ex.used < 9:
                        info['tr_trim'] = 'gain recovery budget'
                    else:
                        trial, pcell, applied, why = tr_trim_trial(src[0], src[1], recovery_cell)
                        if why:
                            info['tr_trim'] = why
                        else:
                            attempt = {'param': 'bank_cap_scale', 'kind': 'tr_trim', 'factor': round(applied, 4), 'adopted': False,
                                       'tr_hb_before': round(100 * tr_hb, 2), 'from': cand[3] if cand else 'input design'}
                            info['attempts'].append(attempt)
                            info['tr_trim'] = 'tried'
                            verify(trial, pcell, attempt, split=1.0)
        except BudgetExhausted:
            info['stopped'] = 'budget'
        # tail-code stage (a 'stage' knob of the registry): on the best verified design or a probe that broke only the
        # power. It also runs when a screened probe met the TT gain target: that probe still has to pass its 2f step and
        # _better, and a tail design of the input can still win on FoM at lower power. After the second tier only when
        # that tier changed the best verified probe or the power-broken one
        again = ti > 0 and ((cand is not cand_in and cand is not None) or broken is not broken_in)
        if 'stage_knobs' in info and info.get('stopped') != 'budget' and (ti == 0 or again):
            earlier = info.get('tail_r') if ti else None
            src = cand[:4] if cand else (None if failed else (ev, project, codes, 'input design'))
            tail = _tail_stage(ex, project, cell, ev, codes, rec, info, ctx, src, broken, recovery_cell, failed)
            if earlier is not None:
                info['tail_r']['first_tier'] = earlier
            if tail is not None:
                ref = cand[0] if cand else (None if failed else ev)
                if ref is None or _probe_key(tail[0], cell) > _probe_key(ref, cell):
                    cand = tail
                    tail[4]['reason'] = 'best verified probe'
                else:
                    tail[4]['reason'] = 'ranks below the %s (status, H1, TT shortfall, loop gain)' % (
                        'best verified probe' if cand else 'input design')
                    if runner is None or _probe_key(tail[0], cell) > _probe_key(runner[0], cell):
                        runner = tail
                info['tail_r']['ranked'] = {'key': list(_probe_key(tail[0], cell)), 'against': list(_probe_key(ref, cell)) if ref else None,
                                            'chosen': cand is tail}
    if cand is None:
        return _runner_up(runner, best, best_project, best_codes, info, cell)
    # 3. the structure's 2f step on the chosen probe, then the design ranking
    e2, p2, c2, label, attempt = cand
    final = (e2, p2, c2)
    try:
        knob = PowerKnob(recovery_cell, p2)
        e3, p3, c3, two_f = _design_2f(ex, p2, cell, knob, e2, c2, rec, label, prev_aux=ev.get('aux_map'))
        info['two_f'] = two_f
        if e3 is not e2:
            if 'gain' not in e3:
                e3['gain'] = _gain_min(ex, c3, label + '-2f')
            if e2.get('h1_ratio_codes'):
                # the same tail table: its per-code H1 / TT ratios carry the TT-equivalent acceptance (_gain_check)
                e3.setdefault('h1_ratio_codes', e2['h1_ratio_codes'])
            _gain_check(e3, cell)
            from . import pvtdesign as P3
            if (flowopts.on(cell, 'checks_first') and e3['status'] != 'failed' and P3.valid(e2) and not P3.valid(e3)
                    and not (e3.get('gain') or {}).get('budget_stopped')):
                # flow option checks_first: the verified probe carries its PVT points; the 2f result (other aux codes
                # or sizes) gets its own before the two are ranked, so they are compared on the same footing (the pvt
                # step after the recovery is then served from the executor's cache)
                _probe_pvt(ex, p3, cell, e3, c3, label + '-2f', attempt)
                two_f['pvt_recheck'] = {'status': e3.get('status'), 'pvt': P3.brief(e3.get('pvt')) if P3.valid(e3) else None}
            d3 = _deficits(e3, cell) if e3['status'] != 'failed' else None
            d0 = None if failed else _deficits(ev, cell)
            worse = [] if d3 is None else [k for k in d3 if d3[k] > (d0[k] if d0 else 0.0) + 0.01]
            if (e3.get('gain') or {}).get('budget_stopped'):
                # the gain of the 2f result is incomplete: compare the complete verified probe instead
                two_f['gain_remeasure'] = 'budget exhausted: ' + e3['gain']['budget_stopped']
                info['stopped'] = 'budget'
            elif e3['status'] == 'failed' or worse:
                # the 2f result must keep the constraints like any gain repair; otherwise the verified probe stays
                two_f['rejected'] = 'failed' if e3['status'] == 'failed' else 'worsens %s' % ', '.join(worse)
            elif _better(e2, e3):
                # ranked with the gain: a 2f result that costs startup gain (or status) does not replace the probe
                two_f['rejected'] = 'ranks below the verified probe (gain shortfall / status)'
                two_f['decision'] = _decision(False, _better_decide(e3, e2)[1], '2f result', 'verified probe')
            else:
                final = (e3, p3, c3)
        else:
            final = (e3, p3, c3)
        # one receipt for what is carried forward: the 2f result or the verified probe without its 2f change
        if final[0] is e3 and e3 is not e2:
            two_f['final_design'] = '2f result'
        elif e3 is not e2 or two_f.get('gain_remeasure'):
            two_f['final_design'] = 'verified probe (2f result not used)'
        else:
            two_f['final_design'] = 'verified probe (the 2f step kept it)'
        two_f['complete'] = final[0] is e3 and not any(two_f.get(k) for k in ('skipped', 'error', 'budget_limited', 'gain_remeasure'))
        if two_f.get('gain_remeasure'):
            info['stopped'] = 'budget'
    except BudgetExhausted:
        info['stopped'] = 'budget'
        info['two_f'] = {'step': rec['two_f']['step'], 'skipped': 'budget exhausted during the 2f step of the chosen probe'}
    attempt['final'] = {'status': final[0]['status'], 'gain_min': _valid_loop(final[0].get('gain')),
                        'fom_score_worst': final[0].get('fom_score_worst')}
    ok, why = _better_decide(final[0], best)
    attempt['decision'] = _decision(ok, why, 'recovered design', 'input design')
    if ok:
        best, best_project, best_codes = final
        best['variant'] = label
        info['adopted'] = attempt['adopted'] = True
        _strip_probe_pvt(best, cell)
    else:
        attempt['reason'] = 'rejected by _better after its 2f step'
        return _runner_up(runner, best, best_project, best_codes, info, cell)
    return best, best_project, best_codes


def _runner_up(runner, best, best_project, best_codes, info, cell):
    """The verified tail design that ranked below the chosen probe gets its turn when that probe was not adopted:
    adopted when _better ranks it above the current design (it is verified with its PVT points and keeps the source's
    aux codes; no second 2f step)."""
    if runner is None:
        return best, best_project, best_codes
    e2, p2, c2, label, attempt = runner
    ok, why = _better_decide(e2, best)
    attempt['decision'] = _decision(ok, why, 'tail-table design (runner-up)', 'input design')
    if ok:
        e2['variant'] = label
        info['adopted'] = attempt['adopted'] = True
        attempt['reason'] = 'runner-up: adopted after the best verified probe was not (ranks above the input by _better)'
        info.setdefault('tail_r', {})['adopted_as'] = 'runner-up'
        _strip_probe_pvt(e2, cell)
        return e2, p2, c2
    attempt['reason'] = (attempt.get('reason') or '') + '; runner-up rejected by _better'
    return best, best_project, best_codes


# ------------------------------------------------------------------------------------------------ tail-code stage
# The tail-resistor code as a gain-recovery knob (rule docs/RULES.md "Tail resistor array", method
# docs/METHODS.md). A 'stage' knob of the registry (gainmodel.tail_knob): after the screened probes
# are verified, on the best verified design (or a verified probe that bought H1 gain with power beyond the cap):
#   plan     a wider realization (power target x) when the gain at the worst code is short and the center code has
#            excess gain the array can trade back for power (a-priori exponents below; x = 1: no re-shape)
#   measure  per evaluated main code the H1 loop gain (HB + loop gain at the H1 frequency) at the tail codes
#            tailsel.MEASURE_TAILS, the TT band-center power at the same two (with PN when a PN limit applies)
#   select   tailsel.fit / choose (every code H1 >= need_at x (1 + RESERVE 5 %), band-center TT
#            power <= spec x tail_r_p_frac; per code the best predicted FoM, else the largest feasible tail code; LSB:
#            worst-code FoM, then lower band-center power), apply_table (the project's opt-in key tail_r)
#   verify   the three codes TT HB + PN, loop gains, PVT design points (H1 at every evaluated code with its tail code);
#            one correction (tailsel.correct) when a code's H1 stays short
# The verified result is ranked with the verified probes by _probe_key (status, H1, TT shortfall, loop gain).
TAIL_X_STEP = 0.05       # grid of the power-target factors x of a wider realization the plan considers (1, 1.05, ...
                         # up to the calibrated x_max; without calibration only x = 1: no re-shape)
TAIL_EXP_GENERIC = 0.5   # band-center H1 ~ (TT power)^this along the array when nothing is calibrated: square-law
                         # gm ~ sqrt(I) at a fixed width (generic textbook form, used for the cut and the balance prior)
TAIL_EXP_FAMILY = CoefficientTable('tail_exp', pdk=ANY_PDK)   # per family (structure packs, coefficients.json
                         # `tail_exp`, PDK '*'): {family: {width, array}}; overrides the binding's calibration
TAIL_CAL_KEYS = ('exp_width', 'exp_array', 'exp_balance', 'x_max', 'p_frac')
TAIL_CAL_HINT = ('tail stage uncalibrated: no binding calibration.tail_stage {exp_width, x_max} (docs/BINDINGS.md '
                 '"Calibration"); no wider realization is planned (x = 1), the array exponents use the square-law form '
                 'and the measured tail points decide')
TAIL_BUDGET = 32         # HB runs of the stage on top of the recovery pool (the cell's solver-process cap still applies)
TAIL_P_FRAC = 1.0        # the band-center TT power the selection allows: spec x this (tunable: a calibration p_frac
                         # below 1 keeps room for your model's prediction error)


def _tail_view(e):
    """Per-code H1 loop gain of a verified design ({code: gain}; measured per code for a table design, else the
    lowest code's H1 measured and the other codes from the TT loop gains x the H1/TT ratio), its band-center power and
    power code. None without PVT points."""
    from . import pvtdesign as P
    if not e or e.get('status') == 'failed' or not P.valid(e):
        return None
    pv = e['pvt']
    codes = [int(c) for c in e.get('codes_evaluated') or [r['code'] for r in e.get('rows') or []]]
    if pv.get('gain_h1_codes'):
        h1 = {int(c): v for c, v in pv['gain_h1_codes'].items() if isinstance(v, (int, float))}
    else:
        per = (e.get('gain') or {}).get('per_code') or {}
        r = pv.get('ratio')
        h1 = {}
        for c in codes:
            t = per.get(str(c), per.get(c))
            if isinstance(r, (int, float)) and isinstance(t, (int, float)):
                h1[c] = r * t
        if isinstance(pv.get('gain_h1'), (int, float)):
            h1[min(codes) if codes else 0] = pv['gain_h1']
    if not h1 or e.get('p_center_mw') is None:
        return None
    return {'h1': h1, 'p_center_mw': e['p_center_mw'], 'power_code': e.get('power_code'), 'codes': codes}


def _tail_calibration(project):
    """Calibration of the tail-stage plan for a design: binding calibration.tail_stage {exp_width, exp_array,
    exp_balance, x_max, p_frac}, the family's pack coefficients `tail_exp` {width, array} on top. Returns
    {'xs', 'exp_width', 'exp_array', 'exp_balance', 'p_frac', 'calibrated'}: without exp_width and x_max only x = 1 is
    planned; a missing array exponent takes the square-law TAIL_EXP_GENERIC."""
    from ..kernel.generator import resolve_project
    try:
        b = resolve_project(copy.deepcopy(project)).get('binding') or {}
    except Exception:
        b = {}
    raw = dict(((b.get('calibration') or {}).get('tail_stage')) or {})
    fam = TAIL_EXP_FAMILY.get((project or {}).get('family'), {}) or {}
    if fam.get('width') is not None:
        raw['exp_width'] = fam['width']
    if fam.get('array') is not None:
        raw['exp_array'] = fam['array']
    cal = {}
    for k in TAIL_CAL_KEYS:
        try:
            if raw.get(k) is not None:
                cal[k] = float(raw[k])
        except (TypeError, ValueError):
            pass
    widen = cal.get('exp_width') is not None and cal.get('x_max', 1.0) > 1.0
    n = int(round((cal.get('x_max', 1.0) - 1.0) / TAIL_X_STEP)) if widen else 0
    return {'xs': tuple(round(1.0 + TAIL_X_STEP * k, 4) for k in range(n + 1)),
            'exp_width': cal.get('exp_width', 0.0), 'exp_array': cal.get('exp_array', TAIL_EXP_GENERIC),
            'exp_balance': cal.get('exp_balance', cal.get('exp_array', TAIL_EXP_GENERIC)),
            'p_frac': cal.get('p_frac', TAIL_P_FRAC), 'calibrated': widen}


def _tail_plan(view, p_spec, need, target, xs=(1.0,), exp_width=0.0, exp_array=TAIL_EXP_GENERIC):
    """Predicted worst-code H1 after the array returns the band-center power to p_spec, per power-target factor x of a
    wider realization: the center code's H1 x x^exp_width x (p_spec / (P x))^exp_array (only when P x is over
    p_spec), the other codes at tail code 0 x x^exp_width (the calibration of _tail_calibration). Chooses the smallest
    x reaching target, else the x with
    the best prediction (smaller x on a tie). Returns {'x', 'rows', 'pred', 'base'}."""
    h1, pc, code = view['h1'], float(view['p_center_mw']), view['power_code']
    rows = []
    for x in xs:
        hw = {c: h * x ** exp_width for c, h in h1.items()}
        cut = min(1.0, p_spec / (pc * x))
        center = hw.get(code, min(hw.values())) * cut ** exp_array
        pred = min([center] + [v for c, v in hw.items() if c != code])
        rows.append({'x': x, 'h1_min_pred': round(pred, 4), 'center_cut': round(cut, 4), 'p_center_pred_mw': round(pc * x * cut, 4)})
    reach = [r for r in rows if r['h1_min_pred'] >= target]
    pick = reach[0] if reach else max(rows, key=lambda r: (round(r['h1_min_pred'], 3), -r['x']))
    return {'x': pick['x'], 'rows': rows, 'pred': pick['h1_min_pred'], 'base': round(min(h1.values()), 4), 'need': round(need, 4),
            'target': round(target, 4), 'cut': pick['center_cut'], 'exp_width': exp_width, 'exp_array': exp_array}


def _tail_points(ex, proj, e, cds, cell, codes, tails, power_code, label, mirror, pn):
    """Measure the tail-stage points of one design: H1 at every (code, tail) and TT at the power code for every tail.
    Returns the rows (tailsel.fit input plus status, frequency, label)."""
    from . import pvtdesign as P
    h1c = dict(P.POINTS)['H1']
    reqs = []
    aux_map = (e or {}).get('aux_map')
    for c in codes:
        for t in tails:
            pt = copy.deepcopy(proj)
            pt['tail_r'] = dict({k: v for k, v in pt['tail_r'].items() if k not in ('table', 'code')}, code=int(t))
            pc, _ = P._code_project(_self(), pt, c, (cds or {}).get(c), aux_map)
            ph = P.condition(pc, h1c['corner'], h1c['temp_c'], h1c['vdd_pct'], mirror=mirror)
            # measure_entry `pvt`: the H1 point as a condition point of the design at this code and tail code
            reqs.append(('H1', c, t, ph, '%s-c%d-t%d-H1' % (label, c, t), False, P.entry_condition(ex, _self(), pc, h1c['corner'], 'H1')))
            if c == power_code or (pn and c in codes):
                reqs.append(('TT', c, t, pc, '%s-c%d-t%d-TT' % (label, c, t), bool(pn), None))
    _prefetch(ex, [(p, lab, noise) + ((at,) if at else ()) for _, _, _, p, lab, noise, at in reqs], reserve=0)
    res = []
    for cond, c, t, p, lab, noise, at in reqs:
        res.append((cond, c, t, ex.measure(p, lab, noise=noise, **({'condition': at} if at else {})), lab))
    # loop gains of the H1 points: the oscillating ones first (their H1 / TT frequency shift centres the Z21 sweep of a
    # point that does not oscillate)
    ref = {}
    for cond, c, t, r, lab in res:
        if cond == 'H1' and _ok(r):
            f_tt = (((cds or {}).get(c) or {}).get('metrics') or {}).get('frequency_hz')
            if f_tt:
                ref.setdefault(c, (r['metrics']['frequency_hz'], f_tt))
                ref.setdefault('any', (r['metrics']['frequency_hz'], f_tt))
    rows = []
    for cond, c, t, r, lab in sorted(res, key=lambda x: (not _ok(x[3]), x[1], x[2])):
        row = {'main': c, 'tail': t, 'cond': cond, 'status': r.get('status'), 'label': lab,
               'f_hz': (r.get('metrics') or {}).get('frequency_hz') if _ok(r) else None,
               'p_mw': (r.get('metrics') or {}).get('power_mw') if _ok(r) else None,
               'pn1m': (r.get('metrics') or {}).get('pn_1000000_dbc_hz') if _ok(r) else None}
        if cond == 'H1':
            f_tt = (((cds or {}).get(c) or {}).get('metrics') or {}).get('frequency_hz')
            rf = ref.get(c) or ref.get('any')
            pt_row = {'f_tt_hz': f_tt}
            points = {'H1': {'f_hz': rf[0], 'f_tt_hz': rf[1]}} if rf else {}
            row['gain'] = P._h1_gain(ex, _self(), r, pt_row, points, lab)
            row['gain_f_source'] = pt_row.get('gain_f_source')
            if not _ok(r):
                row['p_mw'] = None
        rows.append(row)
    return rows


def _self():
    import sys
    return sys.modules[__name__]


def _tail_stage(ex, project, cell, ev, codes, rec, info, ctx, src, broken, recovery_cell, failed):
    """The tail-code stage of the gain recovery (block comment above). src = (e, project, codes, origin) of the best
    verified design, broken = a verified probe rejected only for its band-center power (or None). Returns the
    verified (e, project, codes, label, attempt) or None; the record goes to info['tail_r']."""
    from . import gainmodel as G, tailsel, pvtdesign as P
    from ..kernel import tailres
    from .sizing import GAIN_TARGET, GAIN_ACCEPT
    knob = next((k for k in G.REGISTRY if k.name == G.TAIL_KNOB), None)
    out = info['tail_r'] = {'knob': G.TAIL_KNOB}
    if knob is None:
        out['skipped'] = 'knob not registered'
        return None
    why = knob.applicable(ctx)
    if why:
        out['skipped'] = why
        return None
    if info.get('stopped') == 'budget':
        out['skipped'] = 'gain recovery budget'
        return None
    gmin = float(P.opt(cell, 'pvt_gain_min'))
    margin = float(cell.get('tail_r_gain_margin', tailsel.GAIN_MARGIN))
    need = gmin * (1 + margin)
    target = max(need, gmin * GAIN_TARGET / GAIN_ACCEPT)
    tcal = _tail_calibration(project)
    out['calibration'] = dict(tcal, xs=list(tcal['xs']))
    if not tcal['calibrated']:
        ex.log('tail: ' + TAIL_CAL_HINT)
    p_frac = float(cell.get('tail_r_p_frac', tcal['p_frac']))
    p_spec = float(cell['p_cap_mw']) * p_frac
    cap = float(cell['p_cap_mw']) * (1 + float(cell.get('p_tol', 0.10)))
    # the sources: the best verified design, and a verified probe whose H1 gain was bought with power beyond the cap
    # the input design is a source too when a probe was chosen: a probe that already meets the H1 design target has
    # nothing to win from the array, the input may
    sources = [src, broken]
    if not failed and src is not None and src[0] is not ev:
        sources.append((ev, project, codes, 'input design'))
    options = []
    for item in sources:
        if not item:
            continue
        view = _tail_view(item[0])
        if view is None:
            continue
        over = view['p_center_mw'] > cap + 1e-9
        ical = _tail_calibration(item[1]) if item[1] is not project else tcal
        plan = _tail_plan(view, p_spec, need, target, xs=(1.0,) if over else ical['xs'],
                          exp_width=ical['exp_width'], exp_array=ical['exp_array'])
        plan['calibrated'] = ical['calibrated']
        plan['exp_balance'] = ical['exp_balance']
        # a plan that predicts nothing to win (within the cap and not 3 % above the source's worst-code H1) or stays
        # below 2.5 x (1 + margin) is not a usable start
        plan['usable'] = plan['pred'] >= need and (over or plan['pred'] >= plan['base'] * 1.03)
        options.append((plan, item, view, over))
    if not options:
        out['skipped'] = 'no verified design with PVT points to start from'
        return None
    out['options'] = [{'origin': it[3], 'p_center_mw': v['p_center_mw'], 'h1': {str(c): round(h, 4) for c, h in v['h1'].items()},
                       'plan': pl} for pl, it, v, _ in options]
    plan, item, view, over = max(options, key=lambda o: (o[0]['usable'], round(o[0]['pred'], 3), o[1] is src))
    out['source'] = item[3]
    out['plan'] = plan
    if plan['pred'] < need:
        out['skipped'] = 'predicted worst-code H1 %.2f below %.2f at every planned width' % (plan['pred'], need)
        return None
    if not over and plan['pred'] < plan['base'] * 1.03:
        out['skipped'] = ('no predicted gain from the array: worst-code H1 %.2f -> %.2f (the band-center code is the '
                          'worst or has no excess to trade)' % (plan['base'], plan['pred']))
        return None
    e0, p0, c0 = item[0], item[1], item[2]
    sides, _ = tailres.attachment(p0['family'], p0['variant'])
    vdd = float(p0['parameters']['vdd'])
    x = plan['x']
    p_meas = view['p_center_mw'] * x
    need_cut = max(1.0, p_meas / p_spec)
    r0 = tailsel.r_lsb_prior(vdd, p_meas, len(sides))
    # the LSB the cut needs: the a-priori top-code drop gives ~24 % less power; a larger cut is placed near code 5 of 7
    if math.log(need_cut) > 0.75 * 0.27:
        r0 = round(r0 * math.log(need_cut) / (0.75 * 0.27) / 0.05) * 0.05
    # the measured span must reach the balanced table (the code with the most H1 gain at the top
    # code, tighter codes lower): the a-priori LSB at which the richest code's H1 just reaches 2.5 x (1 + margin) at
    # code 7, when larger (a small drop-based LSB can leave every code at 7 with its excess untraded)
    g_rich = max(view['h1'].values()) * (x ** plan.get('exp_width', 0.0) if x > 1.0 else 1.0)
    # (the richest code at need x (1 + RESERVE): the selection's gain constraint)
    r_bal = tailsel.r_lsb_balance(vdd, p_meas, len(sides), g_rich,
                                  need * (1 + float(cell.get('tail_r_reserve', tailsel.RESERVE))),
                                  exp_array=plan.get('exp_balance', TAIL_EXP_GENERIC))
    out['r_lsb_balance_ohm'] = r_bal
    if r_bal is not None and r_bal > r0:
        r0 = r_bal
    tail_cfg = {'r_lsb_ohm': r0, 'r_lsb_ohm_p': r0}
    ctx = dict(ctx, tail_cfg=tail_cfg)
    out['r_lsb_prior_ohm'] = r0
    attempt = {'param': knob.param, 'kind': 'tail_r', 'knob': knob.name, 'knob_kind': knob.kind, 'factor': x,
               'source': item[3], 'adopted': False}
    info['attempts'].append(attempt)
    label = 'gain-recover-%d' % len(info['attempts'])
    old_budget = ex.budget
    ex.budget = max(ex.budget, ex.used) + int(cell.get('tail_r_budget', TAIL_BUDGET))
    used = ex.used
    try:
        # 1. the design that carries the array: the source at tail code 0, re-shaped at x times the power target when
        #    the plan widens it
        base = copy.deepcopy(p0)
        if x > 1.0:
            base.pop('bias_table', None)
        if knob.apply(base, None, 0, ctx):
            out['skipped'] = 'array not applicable to the design'
            return None
        if x > 1.0:
            pcell = dict(recovery_cell)
            e_s, p_s, c_s = _shape(ex, base, pcell, PowerKnob(pcell, base), 0.0, label + '-w', p_frac=x, tr_shrink=False)
            out['widened'] = {'x': x, 'status': e_s.get('status'), 'p_center_mw': e_s.get('p_center_mw'), 'tr_pct': e_s.get('tr_pct'),
                              'center_hz': e_s.get('center_hz'), 'parameters': {k: p_s['parameters'].get(k) for k in ('core_total_scale', 'core_width_scale', 'vdc', 'L_scale', 'bank_cap_scale')}}
            if e_s['status'] == 'failed':
                attempt.update(status='failed', reason='wider realization failed: ' + (e_s.get('reason') or '')[:140])
                return None
            src_e, src_p, src_c = e_s, p_s, c_s
        else:
            src_e, src_p, src_c = e0, base, c0
        meas_codes = sorted(int(c) for c in src_c)
        power_code = src_e.get('power_code', meas_codes[len(meas_codes) // 2])
        # bias through a current mirror: the mirror of the PVT condition, replica with the array (pvtdesign.Mirror)
        mirror = None
        from . import strategies
        if strategies.bias(src_p).mirror:
            try:
                gen = ex._generate(_set_code(src_p, main=0), label + '-mirror')
                mirror = P.mirror_for(ex, src_p, gen)
            except (ValueError, OSError, KeyError, DesignInvalid) as exc:
                out['mirror'] = 'fixed VDC (mirror unavailable: %s)' % str(exc)[:120]
        pn = cell.get('tail_r_pn_max')
        # 2. measure: H1 at two tail codes per evaluated main code, TT at the power code
        rows = _tail_points(ex, src_p, src_e, src_c, cell, meas_codes, tailsel.MEASURE_TAILS, power_code, label, mirror, pn)
        out['measured'] = rows
        cfg = dict(tailres.config(src_p), sides=sides, pdk=src_p.get('pdk'))
        good = [r for r in rows if (r['cond'] == 'H1' and r.get('gain') is not None) or (r['cond'] == 'TT' and r.get('p_mw') is not None)]
        model = tailsel.fit(good, cfg)
        h1m = (model['cond'].get('H1') or {})
        ttm = (model['cond'].get('TT') or {})
        out['model'] = {'shape': model.get('shape'), 'kG_h1': h1m.get('kG'), 'kP_tt': ttm.get('kP'), 'kPN_tt': ttm.get('kPN'),
                        'hP_h1': h1m.get('hP'), 'hG_h1': h1m.get('hG'), 'bG_h1': h1m.get('bG'), 'hP_tt': ttm.get('hP'),
                        'G0_h1': h1m.get('G0'), 'P0_tt': ttm.get('P0'), 'r_span_h1': h1m.get('r_span'),
                        'r_lsb_ohm': r0, 'sides': sides}
        if not isinstance(h1m.get('kG'), (int, float)) or not isinstance(ttm.get('kP'), (int, float)):
            attempt.update(status='skipped', reason='tail model not identified (an H1 gain or the TT power missing)')
            return None
        # 3. select: LSB and table
        # objective (tailsel.choose / select_fom): every code H1 >= need_at x (1 + RESERVE), the
        # band-center TT power within spec; per code the best predicted FoM, else the largest feasible tail code
        sel = tailsel.choose(model, meas_codes, cfg, gain_min=gmin, gain_margin=margin, p_spec_mw=p_spec,
                             power_code=power_code, pn_max=pn,
                             reserve=float(cell.get('tail_r_reserve', tailsel.RESERVE)))
        out['selection'] = {k: sel.get(k) for k in ('table', 'conflicts', 'r_lsb_ohm', 'r_lsb_ohm_p', 'factor', 'p_center_pred_mw',
                                                     'extrapolated', 'clipped', 'gain_min', 'gain_margin', 'p_spec_mw', 'power_code',
                                                     'margins', 'need', 'reserve', 'fom_pred', 'fom_worst',
                                                     'objective', 'candidates', 'candidates_evaluated')}
        out['selection']['h1_pred'] = {str(c): round(tailsel.predict(model, c, int(sel['table'][str(c)]), 'H1',
                                                                     {'r_lsb_ohm': sel['r_lsb_ohm'], 'r_lsb_ohm_p': sel['r_lsb_ohm_p']})['gain'] or 0, 4)
                                       for c in meas_codes}
        ex.log('%s tail: LSB %.2f ohm, table %s, H1 predicted %s (margins %s, reserve %s), band-center TT power %.3g mW '
               '(spec x %.2f = %.3g)' % (label, sel['r_lsb_ohm'], sel['table'], out['selection']['h1_pred'], sel.get('margins'),
                                         sel.get('reserve'), sel.get('p_center_pred_mw') or -1,
                                         p_frac, p_spec))
        if any(c['main'] == power_code for c in sel['conflicts']) and not over:
            attempt.update(status='skipped', reason='no tail code meets the H1 gain and the band-center power: %s' % sel['conflicts'][:2])
            return None
        ctx['tail_cfg'] = {'r_lsb_ohm': sel['r_lsb_ohm'], 'r_lsb_ohm_p': sel['r_lsb_ohm_p']}
        table = sel['table']
        result = None
        for round_ in range(2):
            trial = copy.deepcopy(src_p)
            knob.apply(trial, None, table, ctx)
            e2, c2 = _tail_verify(ex, trial, cell, src_e, src_c, meas_codes, '%s-v%d' % (label, round_), attempt)
            vrec = {'table': dict(table), 'status': e2.get('status'), 'p_center_mw': e2.get('p_center_mw'), 'tr_pct': e2.get('tr_pct'),
                    'fom_score_worst': e2.get('fom_score_worst'), 'gain_min_tt': _valid_loop(e2.get('gain')),
                    'h1': (e2.get('pvt') or {}).get('gain_h1_codes'), 'pvt_band_ok': ((e2.get('pvt') or {}).get('band') or {}).get('ok')}
            out.setdefault('verification', []).append(vrec)
            if e2['status'] == 'failed':
                attempt.update(status='failed', reason=(e2.get('reason') or '')[:160])
                break
            result = (e2, trial, c2)
            h1 = (e2.get('pvt') or {}).get('gain_h1_codes') or {}
            short = {c: g for c, g in h1.items() if isinstance(g, (int, float)) and g < gmin - 1e-9}
            if not short or round_ or ex.budget - ex.used < 6:
                break
            table, changes = tailsel.correct(table, h1, model, dict(cfg, **ctx['tail_cfg']), gmin * (1 + margin),
                                             power_code=power_code, p_spec_mw=p_spec, p_meas_mw=e2.get('p_center_mw'))
            vrec['correction'] = changes
            if not any('from' in ch for ch in changes):
                break
            ex.log('%s tail: H1 short at %s: table corrected to %s' % (label, sorted(short), table))
        if result is None:
            return None
        e2, trial, c2 = result
        d2 = _deficits(e2, cell)
        d0 = None if failed else _deficits(ev, cell)
        worse = [k for k in d2 if d2[k] > (d0[k] if d0 else 0.0) + 0.01]
        attempt.update(status=e2['status'], gain_min=_valid_loop(e2.get('gain')), checks=e2.get('checks'), tr_pct=e2.get('tr_pct'),
                       p_center_mw=e2.get('p_center_mw'), parameters=copy.deepcopy(trial['parameters']),
                       tail_r=tailres.summary(trial), pvt={k: (e2.get('pvt') or {}).get(k) for k in ('gain_h1', 'gain_h1_codes', 'ratio', 'gain_ok', 'tail_codes')})
        out['result'] = {'status': e2['status'], 'tail_r': tailres.summary(trial), 'p_center_mw': e2.get('p_center_mw'),
                         'h1': (e2.get('pvt') or {}).get('gain_h1_codes'), 'worse': worse}
        if worse:
            attempt['reason'] = 'breaks %s (not a gain repair)' % ', '.join(worse)
            return None
        return e2, trial, c2, label, attempt
    except BudgetExhausted:
        attempt.update(status=attempt.get('status', 'skipped'), reason='solver budget exhausted in the tail stage')
        info['stopped'] = 'budget'
        return None
    except DesignInvalid as exc:
        attempt.update(status='skipped', reason=str(exc)[:200])
        return None
    finally:
        attempt['sims_used'] = ex.used - used
        out['sims_used'] = ex.used - used
        # the stage's runs come from its own allowance, not from the recovery pool
        ex.budget = old_budget + min(ex.used - used, int(cell.get('tail_r_budget', TAIL_BUDGET)))


def _tail_verify(ex, trial, cell, src_e, src_c, meas_codes, label, attempt):
    """The table design as it is (no re-realization: the table is the change): TT HB + PN at the evaluated codes with
    the TT aux of the source, loop gains, PVT design points (H1 at every evaluated code)."""
    from . import pvtdesign as P
    aux_map = src_e.get('aux_map')
    reqs = []
    for c in meas_codes:
        pc, _ = P._code_project(_self(), trial, c, (src_c or {}).get(c), aux_map)
        reqs.append((c, pc, '%s-c%d' % (label, c)))
    _prefetch(ex, [(p, lab, True) for _, p, lab in reqs], reserve=0)
    cds = {c: ex.measure(p, lab) for c, p, lab in reqs}
    e = _evaluate(cds, cell)
    if e['status'] == 'failed':
        return e, cds
    if aux_map:
        e['aux_map'] = dict(aux_map)
    e['gain'] = _gain_min(ex, cds, label)
    _gain_check(e, cell)
    _probe_pvt(ex, trial, cell, e, cds, label, attempt)
    return e, cds


def _probe_pvt(ex, project, cell, e, cds, label, attempt):
    """The PVT design points of a verified recovery probe: the probes are ranked by the PVT
    judgement (H1 loop gain, PVT band) like the candidates, not by the TT gain alone (the H1/TT ratio moves with the
    supply and the width). Identical solver inputs are reused when the pvt step measures the adopted
    design again."""
    from . import pvtdesign as P
    if cell.get('gain_unified', True) is False or not P.enabled(cell) or e.get('status') == 'failed' or _valid_loop(e.get('gain')) is None:
        return
    if not callable(getattr(ex, 'measure', None)):
        return                       # offline executor (tests): no solver, no points
    try:
        e['pvt'] = P.measure(ex, project, cell, e, cds, label + '-pvt', tr_target=cell.get('tr_min'))
        e['pvt_probe'] = True
        _gain_check(e, cell)
    except BudgetExhausted:
        raise
    except (ValueError, RuntimeError, OSError, KeyError) as exc:
        attempt['pvt_error'] = str(exc)[:160]


def _strip_probe_pvt(e, cell):
    """The adopted probe leaves the recovery without its probe PVT record: the pvt step measures it again (served from
    the executor's cache) and runs its TR-target rounds on it."""
    if not e or not e.pop('pvt_probe', None):
        return
    e.pop('pvt', None)
    e.pop('pvt_checked', None)
    (e.get('checks') or {}).pop('pvt_band', None)
    _gain_check(e, cell)


def _recovery_model(ex, project, cell):
    """Unified gain model of the recovery's input design (vco_studio/autodesign/gainmodel.py): lowest code at the current width
    (u = 1) and at twice the total width (core_total_scale x2, same bias), the highest code for the TR correction. The
    scans of the input design are usually served from the tank-scan cache. None when a scan is missing."""
    from . import gainmodel as G
    try:
        top = 2 ** project['registers']['main']['bits'] - 1
        f0, tr_min = cell['f0_hz'], cell.get('tr_min', 0.30)
        b = copy.deepcopy(project)
        b.pop('bias_table', None)
        a = copy.deepcopy(b)
        b['parameters']['core_total_scale'] = round(2 * float(a['parameters'].get('core_total_scale', 1.0)), 6)
        lo = _scan(ex, a, 0, f0 * (1 - tr_min / 2), 'gmodel-u1-lo')
        hi = _scan(ex, a, top, f0 * (1 + tr_min / 2), 'gmodel-u1-hi') if lo else None
        lo2 = _scan(ex, b, 0, f0 * (1 - tr_min / 2), 'gmodel-u2-lo') if lo else None
    except BudgetExhausted:
        raise
    except (DesignInvalid, KeyError, TypeError, ValueError, AttributeError, OSError):
        return None
    m = G.fit(lo, lo2) if lo and lo2 else (G.from_single(lo) if lo else None)
    if m is not None and hi:
        G.tr_correction(m, lo, hi)
    return m


def tr_trim_trial(src_e, src_p, recovery_cell):
    """The TR-trim trial of a verified design: bank and aux x (1.03 TR_min / TR_hb)^1.3 (>= 0.4), shaped with the
    mid code re-centered within TR_TRIM_CENTER_TOL by L alone (split 1.0 in _shape), so the TR the HB measured above
    the design target and the band-center offset the 15 % tolerance allows both go to L (a trim that keeps L and the
    center gains nothing). Returns (trial, pcell, applied
    factor, reason it cannot run or None)."""
    tr_min = float(recovery_cell.get('tr_min', 0.30))
    tr_hb = src_e['tr_pct'] / 100
    trial = copy.deepcopy(src_p)
    trial.pop('bias_table', None)
    applied = 1.0
    if tr_hb > tr_min * TR_TRIM_ABOVE:
        factor = max(0.4, (tr_min * 1.03 / tr_hb) ** 1.3)
        applied = _scale_param_legal(trial, 'bank_cap_scale', factor, also=('aux_cap_scale',))
    high = (src_e.get('center_hz') or recovery_cell['f0_hz']) / float(recovery_cell['f0_hz']) - 1
    if abs(applied - 1) < 0.02 and high <= TR_TRIM_CENTER_TOL:
        return trial, None, applied, 'bank at the PDK minimum'
    if not _legal(trial):
        return trial, None, applied, 'outside PDK geometry limits'
    if src_e.get('center_hz') and high > 0:
        # the band-center offset above f0 back to L first (the realize step then only has to correct the bank change)
        trial['parameters']['L_scale'] = round(float(trial['parameters']['L_scale']) * (src_e['center_hz'] / float(recovery_cell['f0_hz'])) ** 2, 6)
    pcell = dict(recovery_cell, f_tol=min(float(recovery_cell.get('f_tol', 0.15)), TR_TRIM_CENTER_TOL))
    return trial, pcell, applied, None


def _gain_variants(knob, g, swing=None):
    """Exploration variants (name, kind, factor) of a design that meets the startup acceptance; a low gain is the gain
    recovery's job (L up is one of its probes). Excess gain: the variant of the bias strategy (current_source: a smaller
    core at the same current; self_biased: lower power). Low swing (any structure, docs/RULES.md Swing): L up, a larger
    Rp at the same current."""
    from .sizing import GAIN_EXCESS, GAIN_ACCEPT
    gm = _loop(g) if (g and not g.get('error') and g.get('valid')) else None
    if not isinstance(gm, (int, float)) or not math.isfinite(gm) or gm < GAIN_ACCEPT:
        return []
    out = []
    if gm > GAIN_EXCESS:
        out.append(_bias(knob).excess_gain_variant())
    sw = (swing or {}).get('min_amp_v'), (swing or {}).get('limit_v')
    if sw[0] and sw[1] and sw[0] / sw[1] < SWING_EXPLORE:
        out.append(('swing_L', 'L', 1.4))
    return out


def _swing(ev, ctype, vdd):
    from .sizing import swing_limit_v
    if not ev or not ev.get('rows'):
        return
    limit = swing_limit_v(ctype, vdd)
    amax = max(x['amp_v'] for x in ev['rows'])
    amin = min(x['amp_v'] for x in ev['rows'])
    ev['swing'] = {'core_type': ctype, 'limit_v': limit, 'max_amp_v': amax, 'min_amp_v': amin, 'max_over_limit': amax / limit}


def autosize(cell, workdir, budget=64, seed=None, log=None, timeout_s=300, lock_command=None, gain=True, presize=True, solver_budget=DEFAULT_TOTAL,
             skip=None, use=None, status_dir=None):
    """Size one cell. cell: {pdk, family, variant, f0_hz, p_cap_mw, tr_min, main_bits, q_target}.
    The default policy over the design steps (vco_studio/autodesign/cellflow.py, docs/METHODS.md): seed -> bank ->
    presize -> realize -> equalize -> codes -> [multistart] -> twof -> gain -> [recover] -> alternatives (per base candidate) ->
    [recover] -> explore, in this process (executor 'program'); the state and one record per step are written under
    <workdir>/design, so a stopped cell can be continued step by step (`launch run --design <workdir>/design`)."""
    from .cellflow import conduct_cell
    more = {k: v for k, v in (('skip', skip), ('use', use), ('status_dir', status_dir)) if v}
    return conduct_cell(cell, workdir, budget=budget, seed=seed, log=log, timeout_s=timeout_s, lock_command=lock_command,
                        gain=gain, presize=presize, solver_budget=solver_budget, **more)


# ------------------------------------------------------------------------------------------ campaign
def _cells(grid):
    out = []
    order = [(10, 5), (10, 10), (10, 1), (5, 5), (5, 10), (5, 1), (20, 5), (20, 10), (20, 1)]
    for pdk in grid['pdks']:
        for fam in grid['families']:
            family, variant = fam.split('/')
            fs = grid['freqs_ghz']
            ps = grid['powers_mw']
            pairs = [(f, p) for f, p in order if f in fs and p in ps] + [(f, p) for f in fs for p in ps if (f, p) not in order]
            for f, p in pairs:
                out.append({'pdk': pdk, 'family': family, 'variant': variant, 'f0_hz': f * 1e9, 'p_cap_mw': float(p),
                            'tr_min': grid.get('tr_min', 0.30), 'main_bits': grid.get('main_bits', 4),
                            'q_target': grid.get('q_target', 20),
                            **({'capacitor': grid['capacitor']} if grid.get('capacitor') else {}),
                            **({'scan_all_codes': bool(grid['scan_all_codes'])} if 'scan_all_codes' in grid else {})})
    return out


def cell_key(c):
    return '%s_%s_%s_f%g_p%g' % (c['pdk'], c['family'], c['variant'], c['f0_hz'] / 1e9, c['p_cap_mw'])


def _append(path, record):
    with open(path, 'a', encoding='utf-8') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + '\n')
        fcntl.flock(f, fcntl.LOCK_UN)


def load_results(path):
    rows = []
    p = Path(path)
    if p.is_file():
        for line in p.read_text(encoding='utf-8').splitlines():
            if line.strip():
                rows.append(json.loads(line))
    return rows


def _warm_seed(done, cell):
    """Nearest finished cell of the same pdk/family/variant: copy its design, rescale for f0 and power."""
    same = [r for r in done if r['cell']['pdk'] == cell['pdk'] and r['cell']['family'] == cell['family']
            and r['cell']['variant'] == cell['variant'] and r.get('design', {}).get('parameters')
            and r.get('status') in ('pass', 'constraint_fail')]
    # seed from passing cells; a constraint_fail cell only if it met power and center (a degenerate design would
    # propagate, e.g. a core width that doubles from cell to cell)
    good = [r for r in same if r['status'] == 'pass']
    same = good or [r for r in same if (r.get('evaluation') or {}).get('checks', {}).get('power') and (r.get('evaluation') or {}).get('checks', {}).get('center')]
    if not same:
        return None
    best = min(same, key=lambda r: abs(math.log(r['cell']['f0_hz'] / cell['f0_hz'])) + 0.5 * abs(math.log(r['cell']['p_cap_mw'] / cell['p_cap_mw'])))
    params = copy.deepcopy(best['design']['parameters'])
    ratio = (best['cell']['f0_hz'] / cell['f0_hz']) ** 2
    params['L_scale'] = round(params['L_scale'] * ratio ** 0.5, 6)
    for k in ('bank_cap_scale', 'aux_cap_scale'):
        params[k] = round(params[k] * ratio ** 0.5, 6)
    from . import strategies
    strategies.bias(cell['family'], cell['variant']).rescale_seed(params, cell['p_cap_mw'] / best['cell']['p_cap_mw'])
    return {'parameters': params, 'registers': {k: {'value': v['value']} for k, v in best['design']['registers'].items() if k == 'aux'},
            'source': cell_key(best['cell'])}


def run_worker(grid_file, outdir, worker_key, budget, solver_budget=DEFAULT_TOTAL):
    grid = read_json(grid_file)
    outdir = Path(outdir)
    results = outdir / 'results.jsonl'
    cells = [c for c in _cells(grid) if '%s|%s/%s' % (c['pdk'], c['family'], c['variant']) == worker_key]
    for cell in cells:
        done = load_results(results)
        if any(cell_key(r['cell']) == cell_key(cell) for r in done):
            continue
        logf = outdir / 'logs' / (cell_key(cell) + '.log')
        logf.parent.mkdir(parents=True, exist_ok=True)
        def log(msg, _f=logf):
            with open(_f, 'a') as fh:
                fh.write(time.strftime('%H:%M:%S ') + msg + '\n')
        seed = _warm_seed(done, cell) if grid.get('warm_start', True) else None
        log('start %s seed=%s' % (cell_key(cell), seed and seed['source']))
        rec = autosize(cell, outdir / 'cells' / cell_key(cell), budget=budget, seed=seed, log=log,
                       timeout_s=grid.get('timeout_s', 300), lock_command=grid.get('lock_command'), solver_budget=solver_budget)
        rec['key'] = cell_key(cell)
        rec['autosize_json'] = str(outdir / 'cells' / cell_key(cell) / 'autosize.json')
        rec.pop('history', None)        # per-run history stays in autosize.json; the table row stays compact
        _append(results, rec)
        log('done status=%s sims=%s' % (rec['status'], rec.get('sims_used')))


def campaign(grid_file, outdir, budget=64, workers=None, solver_budget=DEFAULT_TOTAL):
    """Run all cells; one worker process per (pdk, family/variant), each warm-starting its own cells."""
    grid = read_json(grid_file)
    from . import recipes
    for family, variant in sorted({(c['family'], c['variant']) for c in _cells(grid)}):
        recipes.require(family, variant)          # before a folder or a worker process exists
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    write_json(outdir / 'grid.json', grid)
    keys = sorted({'%s|%s/%s' % (c['pdk'], c['family'], c['variant']) for c in _cells(grid)})
    procs = []
    for key in keys[: workers or len(keys)]:
        cmd = [_launch(), 'campaign-worker', str(outdir / 'grid.json'), '--outdir', str(outdir), '--key', key, '--budget', str(budget), '--solver-budget', str(solver_budget)]
        logf = open(outdir / ('worker-%s.log' % key.replace('|', '_').replace('/', '_')), 'a')
        procs.append(subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT, start_new_session=True))
    write_json(outdir / 'workers.json', {'pids': [p.pid for p in procs], 'keys': keys, 'started': time.time()})
    return {'outdir': str(outdir), 'workers': len(procs), 'cells': len(_cells(grid)), 'pids': [p.pid for p in procs]}


# ------------------------------------------------------------------------------------------ CLI
def cli_register(sub):
    c = sub.add_parser('autosize', help='automatically size one topology for one (pdk, f0, power cap) cell with real HB/PN runs',
                       description='automatically size one topology for one (pdk, f0, power cap) cell with real HB/PN runs')
    c.add_argument('--pdk', required=True)
    c.add_argument('--family', required=True)
    c.add_argument('--variant')
    c.add_argument('--f0-ghz', type=float, required=True)
    c.add_argument('--power-mw', type=float, required=True, help='power cap (all codes)')
    c.add_argument('--tr', type=float, default=0.30, help='minimum tuning range as a fraction (default 0.30)')
    c.add_argument('--bits', type=int, default=4)
    c.add_argument('--q', type=float, default=20, help='max magnetic-mode Q at f0 (rule: <= 30)')
    c.add_argument('--budget', type=int, default=64, help='all HB processes, including Z2 and phase HB')
    c.add_argument('--solver-budget', type=int, default=DEFAULT_TOTAL, help='total solver-process cap per cell (HB + DC/AC + probe)')
    c.add_argument('--gain-budget', type=int, default=48, help='HB pool of the gain recovery, on top of the cell budget')
    c.add_argument('--param', action='append', default=[], metavar='KEY=VALUE',
                   help='fixed design parameter for this cell (e.g. vdd=0.8, gate_L_scale=6); recorded in the cell')
    c.add_argument('--vdd', type=float, default=None,
                   help='core supply as a requirement (V): fixed, never changed by the design (docs/RULES.md Supply); '
                        'omitted: VDD is a design variable chosen within the PDK levels (binding vdd_design)')
    c.add_argument('--infeasible-power-ratio', type=float, default=None,
                   help='early stop after the template presize when the predicted minimum power for loop gain 3 is at least '
                        'this x the cap at every supply (default %g, docs/RULES.md Stopping rule; 0 disables)' % INFEASIBLE_POWER_RATIO)
    c.add_argument('--infeasible-gain-ratio', type=float, default=None,
                   help='early stop when the supply plan predicts, at every level, a worst-case (H1) loop gain at the power '
                        'target that stays below the acceptance even x this (default: gainmodel.INFEASIBLE_GAIN_RATIO, '
                        'docs/RULES.md Stopping rule; 0 disables)')
    c.add_argument('--infeasible-measured-ratio', type=float, default=None,
                   help='measured gain stop after a candidate gain recovery: best measured H1 x the plan level ratio x this '
                        'below the acceptance ends the cell (default: gainmodel.INFEASIBLE_MEASURED_RATIO, docs/RULES.md '
                        'Stopping rule; 0 disables)')
    c.add_argument('--no-pvt', action='store_true', help='no PVT design points (H1/H2/H3, docs/RULES.md PVT design points); '
                   'the old TT acceptance applies')
    c.add_argument('--no-tail-r', action='store_true', help='the gain recovery does not use the tail-resistor code '
                   '(docs/RULES.md Tail resistor array; default: on for structures that declare the attachment)')
    c.add_argument('--flow-opt', action='append', default=[], metavar='NAME=VALUE',
                   help='flow option of the cell design, all on by default (vco_studio/autodesign/flowopts.py): pvt_prior, checks_first, '
                        'recover_prune, redesign_warm, hb_dedupe, cmr_device_caps, variant_power_keep, variant_2f_quick; '
                        'e.g. --flow-opt checks_first=false. Also measure_entry=NAME[,NAME...] (default none): the '
                        'measurements that go through the measure-layer entries (bank, bias, scan, cm, gain)')
    c.add_argument('--skip', metavar='STEP[,STEP...]',
                   help='cell steps to skip (flow table: skippable steps only, `launch step list`), e.g. --skip twof,multistart; '
                        'each is recorded (status skipped) and the flow continues as if it had produced nothing')
    c.add_argument('--use', action='append', default=[], metavar='SLOT=STRATEGY',
                   help="use this strategy in a slot instead of the structure pack's choice (vco_studio/autodesign/strategies.py): "
                        'bias=..., harmonic_2f=none|aux_per_code|ratio|cmr_z11, gain_knobs=..., candidates=recipe_list|none')
    c.add_argument('--seed-from', help='lookup-table results.jsonl to warm start from (default: shipped table)')
    c.add_argument('--no-seed', action='store_true')
    c.add_argument('--capacitor', help='capacitor kind (docs/SCHEMATIC.md "Capacitor kind"): mom | mim or JSON '
                   '{"array": k, "fixed": k, "decap": k}; default: arrays MOM, fixed caps and DECAP MIM')
    c.add_argument('--output', required=True)
    c = sub.add_parser('campaign', help='run a grid of autosize cells in background workers (lookup-table builder)',
                       description='run a grid of autosize cells in background workers (lookup-table builder)')
    c.add_argument('grid', help='grid JSON: {pdks, families:["hegazi/tail",...], freqs_ghz, powers_mw, tr_min, main_bits, q_target[, capacitor]}')
    c.add_argument('--outdir', required=True)
    c.add_argument('--budget', type=int, default=64, help='all HB processes, including Z2 and phase HB')
    c.add_argument('--solver-budget', type=int, default=DEFAULT_TOTAL, help='total solver-process cap per cell (HB + DC/AC + probe)')
    h = '2f ratio design (structures not tuned per code: Lim drain/gate bank ratio + k, Du CC + k) on measured designs, AC only'
    c = sub.add_parser('ratio-design', help=h, description=h)
    c.add_argument('generated', nargs='+', help='generated dirs of the evaluated codes, each with sim/result.json')
    c.add_argument('--output', required=True)
    c.add_argument('--solver-budget', type=int, default=DEFAULT_TOTAL, help='total solver-process cap for this ratio search')
    c.add_argument('--knobs', help='drift,level parameter names (default: the structure recipe)')
    c = sub.add_parser('campaign-worker', help=argparse_suppress())
    c.add_argument('grid')
    c.add_argument('--outdir', required=True)
    c.add_argument('--key', required=True)
    c.add_argument('--budget', type=int, default=64, help='all HB processes, including Z2 and phase HB')
    c.add_argument('--solver-budget', type=int, default=DEFAULT_TOTAL, help='total solver-process cap per cell (HB + DC/AC + probe)')


def argparse_suppress():
    import argparse
    return argparse.SUPPRESS


def cli_dispatch(args):
    from ..kernel.cliutil import EXIT_OK, EXIT_MEASURE_FAILED
    if args.command == 'ratio-design':
        from ..kernel import site
        if not args.knobs:
            # the knobs come from the structure's design recipe: without one, stop before anything is written
            from . import recipes
            first = read_json(Path(args.generated[0]) / 'project.json')
            recipes.require(first['family'], first.get('variant'))
        Path(args.output).mkdir(parents=True, exist_ok=True)
        info = ratio_design_cli(args.generated, args.output, args.knobs.split(',') if args.knobs else None, lock=site.load().get('sim_lock_command'), solver_budget=args.solver_budget)
        return {k: v for k, v in info.items() if k != 'trials'}, EXIT_OK
    if args.command == 'autosize':
        from ..kernel.catalog import get_variant
        from ..kernel.spec import canonical_pdk
        v = get_variant(args.family, args.variant)
        cell = {'pdk': canonical_pdk(args.pdk), 'family': args.family, 'variant': v['id'], 'f0_hz': args.f0_ghz * 1e9,
                'p_cap_mw': args.power_mw, 'tr_min': args.tr, 'main_bits': args.bits, 'q_target': args.q,
                'gain_budget': args.gain_budget}
        if args.infeasible_power_ratio is not None:
            cell['infeasible_power_ratio'] = args.infeasible_power_ratio
        if args.infeasible_gain_ratio is not None:
            cell['infeasible_gain_ratio'] = args.infeasible_gain_ratio
        if args.infeasible_measured_ratio is not None:
            cell['infeasible_measured_ratio'] = args.infeasible_measured_ratio
        if args.capacitor:
            from ..kernel.fabrication import capacitor_kinds
            cap = json.loads(args.capacitor) if args.capacitor.strip().startswith('{') else args.capacitor.strip()
            capacitor_kinds({'capacitor': cap})          # validates (ValueError names the allowed values)
            cell['capacitor'] = cap
        if getattr(args, 'flow_opt', None):
            from . import flowopts
            cell.update(flowopts.parse(args.flow_opt))
        if getattr(args, 'no_pvt', False):
            cell['pvt'] = False
        if getattr(args, 'no_tail_r', False):
            cell['tail_r'] = False
        if args.gain_budget < 0:
            raise ValueError('--gain-budget must be non-negative')
        if args.param:
            cell['params'] = {}
            for kv in args.param:
                k, _, val = kv.partition('=')
                if not k or not val:
                    raise ValueError('--param needs KEY=VALUE, got %r' % kv)
                cell['params'][k.strip()] = float(val)
        if args.vdd is not None:
            if not args.vdd > 0:
                raise ValueError('--vdd must be positive')
            cell.setdefault('params', {})['vdd'] = float(args.vdd)
        # VDD fixed when the command states it (--vdd or --param vdd=), else a design variable (docs/RULES.md Supply)
        cell['vdd_fixed'] = 'vdd' in (cell.get('params') or {})
        if not 0 < args.q <= 60:
            raise ValueError('--q must be positive; it is capped per design at 30*(1+|k|) (stage rule)')
        seed = None
        if not args.no_seed:
            from .select import table_results
            seed = _warm_seed(table_results(args.seed_from), cell)
        if Path(args.output).exists() and any(Path(args.output).iterdir()):
            raise FileExistsError('output exists and is not empty: ' + args.output)
        skip = None
        if getattr(args, 'skip', None):
            from .steps import skip_setting
            skip = skip_setting(args.skip, source='launch autosize --skip')
        # <output>/status.json (contract v1.5): stages and steps of the flow table, heartbeat, control/cancel -> exit 3
        use = None
        if getattr(args, 'use', None):
            from . import strategies
            use = strategies.merge_use({}, strategies.parse_use(args.use, source='launch autosize --use'))
            strategies.validate_use(cell['family'], cell['variant'], use)
        rec = autosize(cell, args.output, budget=args.budget, seed=seed, solver_budget=args.solver_budget, skip=skip,
                       use=use, status_dir=args.output)
        rec.pop('history', None)
        return rec, (EXIT_OK if rec['status'] == 'pass' else EXIT_MEASURE_FAILED)
    if args.command == 'campaign':
        return campaign(args.grid, args.outdir, budget=args.budget, solver_budget=args.solver_budget), EXIT_OK
    if args.command == 'campaign-worker':
        run_worker(args.grid, args.outdir, args.key, args.budget, solver_budget=args.solver_budget)
        return {'worker': args.key, 'status': 'finished'}, EXIT_OK
    return None


def ratio_design_cli(generated_dirs, output, knobs=None, lock=None, solver_budget=DEFAULT_TOTAL):
    """`launch ratio-design`: the 2f ratio step on already measured designs (one generated dir per evaluated code,
    each with sim/result.json), AC only. Returns the chosen factors and writes the project with them applied."""
    from .recipes import recipe
    codes = {}
    project = None
    for g in generated_dirs:
        r = read_json(Path(g) / 'sim' / 'result.json')
        r['_generated'] = str(Path(g).resolve())
        p = read_json(Path(g) / 'project.json')
        codes[int(p['registers']['main']['value'])] = r
        project = project or p
    knobs = tuple(knobs or recipe(project['family'], project.get('variant'))['two_f'].get('knobs') or ())
    if len(knobs) != 2:
        raise ValueError('the structure has no ratio step (design_recipe.two_f); give --knobs drift,level')
    ex = Executor(output, 0, lock_command=lock, solver_budget=solver_budget)
    info = _ratio_design(ex, project, {'family': project['family']}, codes, knobs)
    out = copy.deepcopy(project)
    for k, x in zip(knobs, info.get('chosen_factors') or (1.0, 1.0)):
        out['parameters'][k] = round(float(out['parameters'].get(k, 1.0)) * x, 6)
    write_json(Path(output) / 'project_ratio.json', out)
    info['project_output'] = str(Path(output) / 'project_ratio.json')
    info['solver_usage'] = ex.solver_budget.snapshot()
    write_json(Path(output) / 'ratio_design.json', info)
    return info
