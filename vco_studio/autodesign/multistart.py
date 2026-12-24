"""Multi-start review of a base design.

The tank-scan presize is a short threshold-driven iteration (center 3 %, TR window, margin 2, power 15 %): two starts
that differ by 1-2 % can cross a threshold at a different iteration and end in different (L, bank, core) states, and
the HB design that follows inherits the difference (two starts whose first scans agree closely can end in
different states and different FoM). The scan margin does not decide between such states reliably (the scan gm*Z21
and the HB loop gain of one design can differ markedly), so the review
decides with the measurement the flow ranks by:

  1. starts: the presize end state (the main design, already realized and evaluated), the best scanned state of the
     presize by its own feasibility/margin ranking when that is a different state, and the end states of `restarts`
     presize runs from the pre-presize start moved by +-`multistart_delta` (L up / bank down and the reverse);
  2. states within `multistart_tol` (relative, on L, bank, core width, vdc) of an already listed start are the same
     design; at most `multistart_max` alternatives (ranked like the presize ranks its scanned states) are kept;
  3. every alternative gets the base design of the main start (realize -> bias table -> three codes HB+PN, the
     shape of autosize._shape) and its loop gain at the evaluated codes; the main design's loop gain is measured too
     (the 2f and gain steps reuse it);
  4. the best by autosize._better (status, failed constraints, gain shortfall, worst-code FoM) with hysteresis
     (ranks_above: gain shortfalls within 0.1 tie, FoM must be higher by > 0.2 dB) is the design the candidate
     continues with; otherwise the main design is kept.

Cost: up to 2 x presize (DC/AC only) plus, per distinct alternative, one shape (8-15 HB) and 3 loop-gain runs; nothing
beyond the main design's loop gain when all starts agree. Off with cell `multistart: false` or $VCO_MULTISTART=0.
"""
from __future__ import annotations

import copy
import math
import os

KEYS = ('L_scale', 'bank_cap_scale', 'core_width_scale', 'vdc')
DEFAULTS = {'multistart': True, 'multistart_tol': 0.03, 'multistart_max': 2, 'multistart_delta': 0.03, 'multistart_restarts': 2,
            'multistart_gain_tol': 0.1, 'multistart_fom_tol': 0.2, 'seed_template_candidate': True}


def option(cell, key):
    v = (cell or {}).get(key)
    return DEFAULTS[key] if v is None else v


def enabled(cell):
    env = os.environ.get('VCO_MULTISTART')
    if env is not None and env.strip() != '':
        return env.strip().lower() not in ('0', 'false', 'no', 'off')
    return bool(option(cell, 'multistart'))


def distance(pa, pb):
    """Largest relative difference over the presize parameters (L, bank, core width, vdc) present in both."""
    d = 0.0
    for k in KEYS:
        a, b = (pa or {}).get(k), (pb or {}).get(k)
        try:
            a, b = float(a), float(b)
        except (TypeError, ValueError):
            continue
        if a > 0 and b > 0:
            d = max(d, abs(math.log(a / b)))
        elif a != b:
            d = max(d, abs(a - b))
    return d


def scan_rank(step, cell):
    """The ranking _presize gives its scanned states (autosize.presize_rank: centered, power, startup credible, TR met,
    score), recomputed from a presize step record."""
    f0 = cell['f0_hz']
    tr_min = cell.get('tr_min', 0.30)
    tr_off = float(cell.get('tr_scan_offset', 0.0))
    f_lo, f_hi = step['f_lo_ghz'] * 1e9, step['f_hi_ghz'] * 1e9
    center = (f_lo + f_hi) / 2
    tr = step['tr_pct'] / 100
    margin = step.get('margin_governing') or 0
    pdc, pt = step.get('dc_power_mw'), step.get('power_target_mw')
    p_ok = pdc is None or not pt or abs(pdc / pt - 1) <= 0.15
    if step.get('p_feasible') is not None:
        p_ok = bool(step['p_feasible'])         # the presize's own power test (oscillating-power plan when it has one)
    c5 = abs(center / f0 - 1) < 0.05
    from .autosize import presize_rank
    return presize_rank(c5, p_ok, tr + tr_off, tr_min, margin)


def scanned(steps):
    return [x for x in (steps or []) if isinstance(x, dict) and 'margin_governing' in x and x.get('params')]


def state_params(base_params, state):
    """Full parameter set of a scanned state: the presize records L, bank, core width and vdc; the aux bank moves with
    the main bank in the presize (also=('aux_cap_scale',)), so it keeps its ratio to the bank."""
    p = copy.deepcopy(base_params)
    for k, v in (state or {}).items():
        if k in KEYS and v is not None:
            p[k] = v
    b0, b1 = base_params.get('bank_cap_scale'), p.get('bank_cap_scale')
    if 'aux_cap_scale' in p and b0 and b1 and abs(float(b1) / float(b0) - 1) > 1e-9:
        p['aux_cap_scale'] = round(float(p['aux_cap_scale']) * float(b1) / float(b0), 6)
    return p


def end_state(steps):
    """The scan record of the state _presize returned (restored best state or the last scanned one)."""
    from .autosize import _presize_state
    return _presize_state(steps)


def best_scanned(steps, cell):
    rows = scanned(steps)
    if not rows:
        return None
    return max(rows, key=lambda x: (scan_rank(x, cell), -x['it']))


def restart_start(start_params, delta, sign):
    """A presize start moved by delta: sign +1 = L up / bank (and aux) down, -1 = the reverse."""
    p = copy.deepcopy(start_params)
    f = 1 + sign * delta
    p['L_scale'] = round(float(p['L_scale']) * f, 6)
    for k in ('bank_cap_scale', 'aux_cap_scale'):
        if k in p:
            p[k] = round(float(p[k]) / f, 6)
    return p


def choose(main, alts, cell, max_alt=None, tol=None):
    """Distinct alternatives to evaluate: alts = [{'source', 'params', 'scan'}]; keeps those farther than tol from the
    main parameters and from each other, best scan rank first, at most max_alt. Returns (chosen, dropped)."""
    tol = option(cell, 'multistart_tol') if tol is None else tol
    max_alt = int(option(cell, 'multistart_max') if max_alt is None else max_alt)
    order = sorted(alts, key=lambda a: scan_rank(a['scan'], cell) if a.get('scan') else (False, False, False, False, -1e9), reverse=True)
    chosen, dropped, seen = [], [], [main]
    for a in order:
        d = min(distance(a['params'], s) for s in seen)
        a['distance'] = round(d, 4)
        if d <= tol:
            dropped.append(dict(a, reason='same design as an earlier start (within %.0f %%)' % (100 * tol)))
        elif len(chosen) >= max_alt:
            dropped.append(dict(a, reason='more than %d alternatives' % max_alt))
        else:
            chosen.append(a)
            seen.append(a['params'])
    return chosen, dropped


def ranks_above(a, b, cell=None):
    """autosize._better with hysteresis for the review: loop-gain shortfalls within multistart_gain_tol (0.1, about the
    repeatability of a loop-gain measurement) are a tie, and a FoM (fom_score_worst) has to be higher by more than
    multistart_fom_tol (0.2 dB) to win. Without it a negligible gain difference can adopt a start with a clearly
    lower FoM and the review adds scatter instead of removing it."""
    return ranks_decide(a, b, cell)[0]


def ranks_decide(a, b, cell=None):
    """ranks_above with the criterion that decided: (a ranks above b, text)."""
    from .autosize import _better_decide
    if a is None or a.get('status') == 'failed':
        return False, 'the alternative failed'
    if b is None or b.get('status') == 'failed':
        return True, 'the main design failed'
    rank = {'pass': 2, 'constraint_fail': 1, 'failed': 0}
    if rank.get(a['status'], 0) != rank.get(b['status'], 0):
        return _better_decide(a, b)
    na = sum(1 for k, v in (a.get('checks') or {}).items() if k != 'gain' and not v)
    nb = sum(1 for k, v in (b.get('checks') or {}).items() if k != 'gain' and not v)
    if na != nb or bool(a.get('gain_unchecked')) != bool(b.get('gain_unchecked')):
        return _better_decide(a, b)
    sa, sb = a.get('gain_shortfall'), b.get('gain_shortfall')
    gtol = float(option(cell, 'multistart_gain_tol'))
    if isinstance(sa, (int, float)) and isinstance(sb, (int, float)) and abs(sa - sb) > gtol:
        return sa < sb, 'gain shortfall below the acceptance %.4g vs %.4g (tie within %g)' % (sa, sb, gtol)

    def fom(e):
        return e['fom_score_worst'] if e.get('fom_score_worst') is not None else e.get('fom_1m_worst', -1e9)
    ftol = float(option(cell, 'multistart_fom_tol'))
    return fom(a) > fom(b) + ftol, 'worst-code FoM (four-offset mean) %.2f vs %.2f dB (has to be higher by more than %g dB)' % (fom(a), fom(b), ftol)


def pick(evals, better):
    """Index of the best evaluation; index 0 (the main design) is kept unless another one ranks above it."""
    best = 0
    for j in range(1, len(evals)):
        if evals[j] is not None and better(evals[j], evals[best]):
            best = j
    return best


def brief(e):
    if not e:
        return None
    from .autosize import _valid_loop
    return {'status': e.get('status'), 'checks': e.get('checks'), 'fom_1m_worst': e.get('fom_1m_worst'),
            'fom_score_worst': e.get('fom_score_worst'), 'tr_pct': e.get('tr_pct'), 'center_ghz': (e.get('center_hz') or 0) / 1e9 or None,
            'p_center_mw': e.get('p_center_mw'), 'gain_min': _valid_loop(e.get('gain') or {}), 'reason': (e.get('reason') or '')[:160] or None}


def _processes(ex):
    """All solver processes charged to the cell so far (HB, DC/AC, probe), None for an executor without a ledger."""
    try:
        return sum((ex.solver_budget.snapshot().get('counts') or {}).values())
    except Exception:  # noqa: BLE001 - accounting only
        return None


def _delta(ex, before):
    now = _processes(ex)
    return None if now is None or before is None else now - before


def review(ex, prj, cell, e, cds, start_params, presize_steps, tag, gain=True):
    """The multi-start review of one base candidate (see the module doc). prj/e/cds: the main design after its three-code
    evaluation; start_params: the parameters the presize started from. Returns (e, prj, cds, knob, info); knob is None when
    the main design is kept."""
    from . import autosize as A
    from ..kernel.solver_budget import BudgetExhausted
    info = {'starts': [], 'dropped': [], 'evaluated': [], 'chosen': 'main', 'agree': True}
    main_params = copy.deepcopy(prj['parameters'])
    main_scan = end_state(presize_steps)
    info['main'] = {'params': {k: main_params.get(k) for k in KEYS}, 'scan': main_scan and {k: main_scan.get(k) for k in ('it', 'tr_pct', 'margin_governing', 'f_lo_ghz', 'f_hi_ghz', 'dc_power_mw')}}
    alts = []
    best = best_scanned(presize_steps, cell)
    if best is not None:
        alts.append({'source': 'best scanned state (presize it %d)' % best['it'], 'params': state_params(main_params, best['params']), 'scan': best})
    used0 = ex.used
    procs0 = _processes(ex)
    nres = int(option(cell, 'multistart_restarts'))
    delta = float(option(cell, 'multistart_delta'))
    for j, sign in enumerate((1, -1)[:max(0, nres)]):
        if start_params is None:
            break
        trial = copy.deepcopy(prj)
        trial['parameters'] = restart_start(start_params, delta, sign)
        # the realized design carries the per-code bias table (vdc structures); a presize from the start steers vdc
        # itself, and a table would pin the scanned codes' vdc (the restart's power would stay stuck)
        trial.pop('bias_table', None)
        if not A._legal(trial):
            info['dropped'].append({'source': 'restart %+d' % sign, 'reason': 'start outside the PDK limits'})
            continue
        try:
            steps = A._presize(ex, trial, cell, knob=A.PowerKnob(cell, trial))
        except A.DesignInvalid as exc:
            info['dropped'].append({'source': 'restart %+d' % sign, 'reason': 'design invalid: ' + str(exc)[:120]})
            continue
        st = end_state(steps)
        if st is None:
            info['dropped'].append({'source': 'restart %+d' % sign, 'reason': 'no scan'})
            continue
        src = 'presize restart from the start x(L %+.0f %%, bank %+.0f %%)' % (100 * sign * delta, -100 * sign * delta)
        alts.append({'source': src, 'params': copy.deepcopy(trial['parameters']), 'scan': st, 'scans': len(scanned(steps))})
        rb = best_scanned(steps, cell)
        if rb is not None and rb is not st:
            alts.append({'source': src + ', best scanned state', 'params': state_params(trial['parameters'], rb['params']), 'scan': rb})
    # starts are compared as presize end states: the main design's realized parameters moved in HB (re-centering with the
    # bank, the power knob), so its reference is its own presize end state (against the realized design the
    # same state would read as far apart)
    ref = state_params(main_params, main_scan['params']) if main_scan and main_scan.get('params') else main_params
    chosen, dropped = choose(ref, alts, cell)
    info['dropped'] += [{k: d.get(k) for k in ('source', 'distance', 'reason')} for d in dropped]
    info['starts'] = [{'source': a['source'], 'distance': a.get('distance'), 'params': {k: a['params'].get(k) for k in KEYS},
                       'scan': {k: a['scan'].get(k) for k in ('it', 'tr_pct', 'margin_governing', 'f_lo_ghz', 'f_hi_ghz', 'dc_power_mw')},
                       'scan_rank': list(scan_rank(a['scan'], cell))} for a in chosen]
    info['agree'] = not chosen
    if not chosen:
        info['solver_runs'], info['solver_processes'] = ex.used - used0, _delta(ex, procs0)
        return e, prj, cds, None, info
    # the main design's loop gain (reused by the 2f and gain steps)
    if gain and e.get('status') != 'failed' and 'gain' not in e and cds:
        e['gain'] = A._gain_min(ex, cds, tag)
        A._gain_check(e, cell)
    results = [(e, prj, cds, None)]
    for k, a in enumerate(chosen):
        lab = '%s-ms%d' % (tag, k + 1)
        trial = copy.deepcopy(prj)
        trial['parameters'] = copy.deepcopy(a['params'])
        trial.pop('bias_table', None)
        kn = A.PowerKnob(cell, trial)
        try:
            e2, p2, c2 = A._shape(ex, trial, cell, kn, 0.0, lab)
        except A.DesignInvalid as exc:
            e2, p2, c2 = {'status': 'failed', 'reason': 'design invalid: ' + str(exc)[:200], 'rows': []}, trial, {}
        except BudgetExhausted as exc:
            info['budget_stopped'] = str(exc)[:160]
            break
        if gain and e2.get('status') != 'failed' and c2:
            try:
                e2['gain'] = A._gain_min(ex, c2, lab)
            except BudgetExhausted as exc:
                e2['gain'] = {'error': 'budget: ' + str(exc)[:120]}
            A._gain_check(e2, cell)
        e2['variant'] = 'base'
        results.append((e2, p2, c2, kn))
        info['evaluated'].append(dict(brief(e2), source=a['source']))
    info['main_evaluation'] = brief(e)
    j = pick([r[0] for r in results], lambda x, y: ranks_above(x, y, cell))
    for k, row in enumerate(info['evaluated']):
        # why each alternative does or does not rank above the main design (the record of the review's choice)
        ok, why = ranks_decide(results[k + 1][0], results[0][0], cell)
        row['decision'] = 'alternative vs main design: %s -> %s' % (why, 'ranks above' if ok else 'does not rank above')
    info['chosen'] = 'main' if j == 0 else info['evaluated'][j - 1]['source']
    info['solver_runs'], info['solver_processes'] = ex.used - used0, _delta(ex, procs0)
    e, prj, cds, kn = results[j]
    return e, prj, cds, kn, info


def template_candidate(seed_params, template_params, base_candidates, fixed=None):
    """The template's own choices as a base candidate of a warm-seeded cell. A warm seed carries the parameters of the
    candidate that won in its table cell (for example a lower VDD or a winding scale), so the template candidate {} of
    the recipe already is that candidate and the template's choice is never designed (the template choice can pass without a seed while
    the table seed reaches a worse FoM). Returns {key: template value} for every key that a recipe base candidate
    sets and the seed changed (task-fixed keys excluded), or None. The cell flow appends it as the last base candidate
    (a fallback when no seeded candidate passes; placed right after the seed it preempts the recipe order and can
    lower the FoM) and starts it from the template design (`base-template`),
    not from the seed's L and bank, which were sized for the seed's choice."""
    keys = []
    for cand in base_candidates or []:
        for k in cand:
            if k not in keys:
                keys.append(k)
    out = {}
    for k in keys:
        if k in (fixed or {}) or k not in template_params or k not in seed_params:
            continue
        try:
            same = abs(float(seed_params[k]) - float(template_params[k])) <= 1e-9 * max(1.0, abs(float(template_params[k])))
        except (TypeError, ValueError):
            same = seed_params[k] == template_params[k]
        if not same:
            out[k] = template_params[k]
    return out or None
