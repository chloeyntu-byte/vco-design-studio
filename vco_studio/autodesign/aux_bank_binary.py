"""The binary aux bank of the structures that tune their 2f return per main code (`aux_bank.binary`): the built-in
strategy of the slot `component:aux_bank`.

Per-code selection by the CM test and measured phase noise, the range check that re-sizes the bank, tracking of the main
code where the bank sits on the tank (docs/METHODS.md). The 2f strategy `aux_per_code` (strategies.py) decides when they
run and what is adopted."""
from __future__ import annotations

import copy

from ..kernel.runner import SolverInterrupted
from ..kernel.solver_budget import BudgetExhausted
from . import autosize as A
from . import components as C
from . import strategies


def _keep_aux_switch(project, before):
    """The pre-tune measures and tunes the main bank only; bank_switch_scale also scales the aux bank's switches, so the
    aux switch is compensated (aux_switch_scale = before x s0/s) and keeps its starting width per capacitance (otherwise a
    narrower main switch also lowers the aux bank's Q and the scan gain at the same TR)."""
    par = project['parameters']
    main, own = C.knob(project, C.BANK, 'switch_width'), C.knob(project, C.AUX, 'switch_width')
    s0, s = float(before.get(main, 1.0)), float(par.get(main, 1.0))
    if s > 0 and abs(s / s0 - 1) > 1e-9:
        par[own] = round(float(before.get(own, 1.0)) * s0 / s, 6)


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


def _aux_size(ex, project, cell, codes):
    """Aux bank range check at the band ends by the CM test; when alignment is out of range, try aux_cap_scale
    factors (AC only, base HB calibration reused) and return the one with the least shortfall."""
    amax = C.codes(C.register(project, C.AUX))[-1]
    ends = [c for c in (min(codes), max(codes)) if A._ok(codes.get(c))]
    tabs = {c: A._cm_table(ex, codes[c], 'm%d' % c) for c in ends}
    if not ends or any(_aux_bracket(t, amax) is None for t in tabs.values()):
        return {'skipped': 'cm-test unavailable', 'cm_error': 'passive and HB-verified selected views required'}
    base = sum(A._shortness(tabs[c]) for c in ends)
    info = {'shortfall_deg': round(base, 1), 'ends': {str(c): (tabs[c].get('recommend') or {}) for c in ends}, 'chosen_factor': 1.0}
    if base <= 0:
        return info
    best = (base, 1.0)
    trials = {}
    for f in SIZE_FACTORS:
        trial = copy.deepcopy(project)
        applied = A._scale_param_legal(trial, C.knob(project, C.AUX, 'capacitance'), f)
        if abs(applied - 1) < 0.02 or str(round(applied, 3)) in trials:
            continue
        try:
            sh = sum(A._shortness(A._trial_table(ex, trial, c, codes[c], tabs[c], 'aux%.3f' % applied)) for c in ends)
        except (BudgetExhausted, SolverInterrupted):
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


def _aux_tracks_tank(project):
    """The structure's aux bank is single-ended on the differential tank (generator.aux_on_tank)."""
    from ..kernel.generator import make_graph, aux_on_tank
    try:
        return aux_on_tank(make_graph(copy.deepcopy(project))[0])
    except (ValueError, KeyError, OSError):
        return False


def _tracked_aux(project, main_code):
    """The aux code that follows a main code: the same share of its range."""
    main, aux = (C.codes(C.register(project, role))[-1] for role in (C.BANK, C.AUX))
    return main_code if main == aux else int(round(main_code * aux / main))


def _aux_calibrate(ex, project, cell, ev, codes, quick=False, prev_aux=None, judge=None):
    """Per-code aux (2f return) selection by measured PN: for every evaluated main code
    an independent coarse sweep (0, 1/3, 2/3, max of the aux range, plus the current value) refined to +-1/+-2 around
    the best, scored by the mean FoM over the four offsets; power must stay within the acceptance. quick=True (variants)
    searches +-3 around the previous per-code optimum. Returns (ev, project, codes, info)."""
    main_reg, aux_reg = C.name(project, C.BANK), C.name(project, C.AUX)
    own = C.conf(project, C.AUX)
    amax = C.codes(C.register(project, C.AUX))[-1]
    cap = cell['p_cap_mw'] * (1 + cell.get('p_tol', 0.10)) + 1e-9
    prev_map = prev_aux if isinstance(prev_aux, dict) else {}
    keys = sorted(codes)
    center_code = keys[len(keys) // 2] if keys else None

    def score(r):
        # power is a spec at the band center only (docs/RULES.md Power)
        if not (A._ok(r) and 'fom_10000_db' in r['metrics']):
            return -1e9
        code = C.value(r, main_reg)
        if code == center_code and r['metrics']['power_mw'] > cap:
            return -1e9
        return A._fom_score(r)
    new_codes, search, cands = {}, {}, {}
    budget_skipped = {}
    cm_errors = {}

    def first_wave(code, base, cm):
        """The first aux codes the search below measures at this main code (before any refinement)."""
        a_cur = C.value(base, aux_reg, own['value']) if A._ok(base) else own['value']
        bracket = _aux_bracket(cm, amax) if cm else None
        if bracket:
            first = list(bracket['candidates'])
        elif quick:
            p0 = prev_map.get(str(code), prev_map.get(code, a_cur))
            first = [p0 - 3, p0, p0 + 3]
        else:
            first = sorted({0, round(amax / 3), round(2 * amax / 3), amax})
        skip = {a_cur} if A._ok(base) else set()
        out = []
        for a in first:
            if a not in skip and 0 <= a <= amax:
                skip.add(a)
                out.append(a)
        return out

    def requests(code, base, auxes):
        f_guess = base['metrics']['frequency_hz'] if A._ok(base) else None
        return [(A._set_code(project, main=code, aux=a, guess_hz=f_guess), 'aux%d-m%d' % (a, code), True) for a in auxes]

    # Parallel plan: with headroom for the whole search (CM tables, first waves and refinements of every
    # code), the CM tables of all codes run together and then every code's first wave; refinement pairs run together.
    # The loop below still consumes every result in the sequential order (same decisions).
    ordered = sorted(codes.items())
    per_code_max = 2 + max(9, 4 + 4)          # CM HB runs + bracket (<= 7 + 2) or coarse (<= 4 + 2 x 2) runs
    whole = getattr(ex, 'parallel_ok', lambda: False)() and ex.headroom(per_code_max * len(ordered), reserve=3,
                                                                          processes=12 * len(ordered))
    if whole:
        A.prefetch_cm(ex, [(base, 'm%d' % code) for code, base in ordered if A._ok(base)])
    waves_started = False
    waved = set()
    for code, base in ordered:
        a_cur = C.value(base, aux_reg, own['value']) if A._ok(base) else own['value']
        tried = {a_cur: base} if A._ok(base) else {}
        f_guess = base['metrics']['frequency_hz'] if A._ok(base) else None

        def run(a):
            if a in tried or not 0 <= a <= amax:
                return
            if ex.budget - ex.used < 2:
                budget_skipped.setdefault(str(code), set()).add(a)
                return
            tried[a] = ex.measure(A._set_code(project, main=code, aux=a, guess_hz=f_guess), 'aux%d-m%d' % (a, code))

        def run_pair(pair):
            A._prefetch(ex, requests(code, base, [a for a in pair if a not in tried and 0 <= a <= amax]), reserve=2)
            for a in pair:
                run(a)
        cm = A._cm_table(ex, base, 'm%d' % code) if A._ok(base) else None
        bracket = _aux_bracket(cm, amax) if cm else None
        if whole and not waves_started:
            # the CM tables ran together: the first waves of every code whose table is known start together
            waves_started = True
            reqs, batch = requests(code, base, first_wave(code, base, cm)), [code]
            for c2, b2 in ordered:
                if c2 > code:
                    known, cm2 = A.peek_cm(ex, b2) if A._ok(b2) else (True, None)
                    if known:
                        reqs += requests(c2, b2, first_wave(c2, b2, cm2))
                        batch.append(c2)
            if A._prefetch(ex, reqs, reserve=3):
                waved.update(batch)
        if code not in waved:
            A._prefetch(ex, requests(code, base, first_wave(code, base, cm)), reserve=2)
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
    ev2 = A._evaluate(new_codes, cell)
    floor = A._tr_floor(ev)             # the design misses its TR target: the aux choice keeps the TR it has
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
                e = A._evaluate(trial, cell)
                if A._better_floor(e, ev2, floor):
                    ev2, new_codes = e, trial
    info = {'cm_error': cm_errors, 'budget_limited': bool(budget_skipped),
            'budget_skipped': {code: sorted(values) for code, values in budget_skipped.items()},
            'search': search, 'score': 'mean FoM over 10k/100k/1M/10M (declared lookup score), chosen jointly under the band constraints',
            'aux_map': {str(c): C.value(r, aux_reg) for c, r in new_codes.items()}}
    ev2['aux_map'] = info['aux_map']
    if floor is not None:
        info['tr_floor_pct'] = round(100 * floor, 3)
    if judge and ev2['status'] != 'failed':
        judge(ev2, new_codes)
        judge(ev, codes)
    ok, why = A._better_floor_decide(ev2, ev, floor)
    info['decision'] = A._decision(ok, why, 'per-code aux selection', 'design before the 2f step')
    if ok:
        p2 = copy.deepcopy(project)
        mid = strategies.bank(project).codes(project)[1]
        new = p2['registers'][aux_reg]
        new['value'] = C.value(new_codes.get(mid), aux_reg, own['value'])
        if own.get('track'):
            # tracking aux (split tank): the per-code optima set one offset to the tracked code (median), kept for every
            # later re-shape; the measured per-code map stays the evaluation's aux_map
            d = sorted(C.value(r, aux_reg, 0) - _tracked_aux(project, c) for c, r in new_codes.items())
            new['offset'] = int(d[len(d) // 2]) if d else int(own.get('offset', 0))
            info['track_offset'] = new['offset']
        return ev2, p2, new_codes, info
    return ev, project, codes, info


def _aux_loads_tank(project):
    """True when the aux bank loads the differential tank: single-ended on a main-bank node (Murphy: aux_on_tank) or
    differential between two non-ground nodes (Lim: drain winding DP/DN). False for a bank on a common-mode node only
    (Hegazi tail S)."""
    from ..kernel.generator import make_graph, aux_on_tank
    try:
        g, _ = make_graph(copy.deepcopy(project))
    except Exception:
        return False
    if aux_on_tank(g):
        return True
    gnd = {'VSS', '0', 'GND', 'gnd'}
    for x in g['instances']:
        if str(x.get('master', '')).startswith('CT_R3_' + C.name(project, C.AUX)):
            p, n = x['nodes'].get('P'), x['nodes'].get('N')
            if p not in gnd and n not in gnd:
                return True
    return False


class BinaryAuxBank(strategies.AuxBank):
    name = 'aux_bank.binary'
    doc = ('binary aux bank: its code selected per main code by the CM test and measured PN, its size by the range the '
           'alignment needs; a bank on the tank nodes follows the main code')

    def track(self, project, cell):
        if not _aux_tracks_tank(project):
            return None
        # single-ended aux bank on the tank nodes (Murphy): the aux share of the tank C follows the main code (fixed
        # k fixes the single-ended/differential C ratio that places 2f), so every scan and HB endpoint tunes both
        # banks together; the 2f step sets the tracking offset and the aux size
        main, own = C.name(project, C.BANK), C.conf(project, C.AUX)
        own.update(track=main, offset=int(cell.get('aux_track_offset', 0)), split=True)
        return {'track': main, 'offset': own['offset']}

    def follow_pretune(self, project, before):
        _keep_aux_switch(project, before)

    def calibrate(self, ex, project, cell, ev, codes, quick=False, prev_aux=None, judge=None):
        return _aux_calibrate(ex, project, cell, ev, codes, quick=quick, prev_aux=prev_aux, judge=judge)

    def bracket(self, project, table):
        return _aux_bracket(table, C.codes(C.register(project, C.AUX))[-1])

    def size(self, ex, project, cell, codes):
        return _aux_size(ex, project, cell, codes)

    def other_codes(self, project, code=None):
        # an independent aux can recover a failed end code; a tracking aux is never detached or retried
        own = C.conf(project, C.AUX)
        if own.get('track'):
            return []
        top = C.codes(C.register(project, C.AUX))[-1]
        now = own['value'] if code is None else code
        return [a for a in (0, top // 2, top) if a != now]

    def loads_tank(self, project):
        return _aux_loads_tank(project)


strategies.register('component:aux_bank', BinaryAuxBank())
