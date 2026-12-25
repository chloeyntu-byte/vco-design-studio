"""Delivery aux calibration: CM brackets, measured PN, spec-constrained joint LUT.

All results are ordinary flow code points, with original solver receipts. The
bounded combinatorial search never changes geometry or relaxes the task spec.
"""
from __future__ import annotations

import copy
import math
import time
from pathlib import Path

from . import flow
from ..kernel.common import read_json, write_json, sha256

OFFSETS = (10000, 100000, 1000000, 10000000)
SCORE = 'maximize worst-code four-offset mean FoM, then mean across codes; all spec constraints mandatory'


def score(result):
    m = result.get('metrics', {})
    vals = [m.get('fom_%d_db' % o) for o in OFFSETS]
    if result.get('status') != 'measured' or not all(isinstance(x, (int, float)) and math.isfinite(x) for x in vals):
        return -math.inf
    return sum(vals) / len(vals)


def point_rank(result, spec):
    """Feasible points first; failures rank by worst PN violation J, then FoM."""
    violations = flow.assess_metrics(result.get('metrics', {}), spec)
    m = result.get('metrics', {})
    j = max((m.get('pn_%s_dbc_hz' % o, math.inf) - lim
             for o, lim in spec.get('pn_targets_dbc_hz', {}).items()), default=0.)
    return (not violations and math.isfinite(score(result)), -max(0., j), score(result))


# Design code-rule reference of a delivery LUT (docs/RULES.md "Code table (LUT) against the design"): the table keeps the design's end states, is monotonic in the main code in the
# design's direction and has no adjacent step above DESIGN_STEP_FACTOR x the design table's largest step.
DESIGN_STEP_FACTOR = 1.25
DESIGN_F_RTOL = 1e-6


def _main(p):
    return int(p['registers']['main']['value'])


def _aux(p):
    a = (p.get('registers') or {}).get('aux')
    return a.get('value') if isinstance(a, dict) else a


def design_reference(points, step_factor=DESIGN_STEP_FACTOR):
    """The reference of the design's own code rule (the regress points: one measured point per main code, aux from the
    design's per-code map): end states (lowest / highest main code with their design aux and TT frequency), the
    frequency direction along the main code, the design table's largest adjacent step and the step limit of a LUT.
    None with fewer than two measured codes."""
    ok = {}
    for p in points or []:
        f = (p.get('metrics') or {}).get('frequency_hz')
        if p.get('status') == 'measured' and isinstance(f, (int, float)) and math.isfinite(f) and f > 0:
            ok[_main(p)] = p
    if len(ok) < 2:
        return None
    mains = sorted(ok)
    fs = [ok[m]['metrics']['frequency_hz'] for m in mains]
    steps = [abs(b - a) for a, b in zip(fs, fs[1:])]
    lo, hi = ok[mains[0]], ok[mains[-1]]
    direction = 1 if hi['metrics']['frequency_hz'] >= lo['metrics']['frequency_hz'] else -1
    f_lo, f_hi = min(fs), max(fs)
    return {'states': {str(m): _aux(ok[m]) for m in mains},
            'frequency_hz': {str(m): ok[m]['metrics']['frequency_hz'] for m in mains},
            'low_end': {'main': mains[0], 'aux': _aux(lo), 'frequency_hz': lo['metrics']['frequency_hz']},
            'high_end': {'main': mains[-1], 'aux': _aux(hi), 'frequency_hz': hi['metrics']['frequency_hz']},
            'direction': direction, 'frequency_range_hz': [f_lo, f_hi],
            'center_hz': (f_lo + f_hi) / 2, 'tr_pct': (f_hi - f_lo) / ((f_hi + f_lo) / 2) * 100,
            'design_max_step_hz': max(steps), 'step_factor': step_factor,
            'step_limit_hz': step_factor * max(steps),
            'rule': 'end states = design states; frequency monotonic along the main code (design direction); '
                    'adjacent step <= step_factor x the design table largest step; TT range covers the design range'}


def design_violations(points, design):
    """Violations of the design code rule (design_reference) by a table: design_endpoint, design_band, nonmonotonic,
    design_step. [] without a reference."""
    if not design or not points:
        return []
    bad = []
    by_main = {_main(p): p for p in points}
    for end in ('low_end', 'high_end'):
        e = design[end]
        p = by_main.get(int(e['main']))
        if p is None or _aux(p) != e['aux']:
            bad.append('design_endpoint')
            break
    fs = [p['metrics']['frequency_hz'] for p in points]
    lo, hi = design['frequency_range_hz']
    if min(fs) > lo * (1 + DESIGN_F_RTOL) or max(fs) < hi * (1 - DESIGN_F_RTOL):
        bad.append('design_band')
    seq = [by_main[m]['metrics']['frequency_hz'] for m in sorted(by_main)]
    d = design['direction']
    if any((b - a) * d <= 0 for a, b in zip(seq, seq[1:])):
        bad.append('nonmonotonic')
    if max((abs(b - a) for a, b in zip(seq, seq[1:])), default=0.) > design['step_limit_hz'] * (1 + DESIGN_F_RTOL):
        bad.append('design_step')
    return bad


def table_check(points, design):
    """The freeze-time code-table judgement against the design (flow-freeze --design-ref): the design code rule
    (design_violations) and, when the reference carries the design stage's PVT points (pvt_points H2 / H3: the
    {main, aux} state each was measured at), that H2 is the table's TT highest-frequency state and H3 its lowest; a
    design PVT point on another state does not describe this table (re-measure it there, or re-calibrate)."""
    out = {'violations': design_violations(points, design), 'pvt': {}}
    pv = (design or {}).get('pvt_points') or {}
    if points and pv:
        ends = {'H2': max(points, key=lambda p: p['metrics']['frequency_hz']),
                'H3': min(points, key=lambda p: p['metrics']['frequency_hz'])}
        for name, p in ends.items():
            want = pv.get(name)
            if not want:
                continue
            have = {'main': _main(p), 'aux': _aux(p)}
            same = int(want.get('main')) == have['main'] and want.get('aux') == have['aux']
            out['pvt'][name] = {'design_state': {'main': int(want.get('main')), 'aux': want.get('aux')},
                                'table_state': have, 'same': same,
                                'table_frequency_hz': p['metrics']['frequency_hz']}
            if not same:
                out['violations'].append('pvt_point_' + name.lower())
    out['pass'] = not out['violations']
    return out


def constraints(points, spec, design=None):
    """Use raw metrics and the same coverage/gap definitions as flow-freeze; with a design reference also the design
    code rule (design_violations)."""
    if not points:
        return {'spec_pass': False, 'violations': ['empty LUT']}
    bad = ['point_constraints'] if any(flow.assess_metrics(p.get('metrics', {}), spec) for p in points) else []
    if flow.center_power_violation(points, spec, lambda p: p.get('metrics', {})):
        bad.append('power_center')
    fs = sorted(p['metrics']['frequency_hz'] for p in points)
    if any(not math.isfinite(f) or f <= 0 for f in fs):
        return {'spec_pass': False, 'violations': ['invalid_frequency_hz']}
    lo, hi = fs[0], fs[-1]
    center = (lo + hi) / 2
    tr = (hi - lo) / center * 100
    gap = max((b - a for a, b in zip(fs, fs[1:])), default=0.)
    if spec.get('band_mode') == 'center_tr':
        if abs(center / spec['center_hz'] - 1) > spec.get('center_tolerance', .02):
            bad.append('center')
        if tr < spec['tr_min_pct']:
            bad.append('tr')
    elif lo > spec['frequency_band_hz'][0] or hi < spec['frequency_band_hz'][1]:
        bad.append('coverage')
    if spec.get('max_step_hz') is not None and gap > spec['max_step_hz']:
        bad.append('max_step_hz')
    mains = sorted(points, key=lambda p: p['registers']['main']['value'])
    deltas = [b['metrics']['frequency_hz'] - a['metrics']['frequency_hz'] for a, b in zip(mains, mains[1:])]
    bad += design_violations(points, design)
    return {'spec_pass': not bad, 'violations': bad, 'frequency_range_hz': [lo, hi],
            'center_hz': center, 'tr_pct': tr, 'max_step_hz': gap,
            'power_max_mw': max(p['metrics']['power_mw'] for p in points),
            'power_center_mw': (flow.center_point(points, spec, lambda p: p.get('metrics', {})) or {}).get('metrics', {}).get('power_mw'),
            'frequency_order': [p['registers']['main']['value'] for p in sorted(points, key=lambda p: p['metrics']['frequency_hz'])],
            'main_frequency_nonmonotonic': any(d > 0 for d in deltas) and any(d < 0 for d in deltas),
            'design_checked': bool(design)}


def select_lut(by_main, spec, max_states=200000, design=None):
    """Bounded branch-and-bound over measured candidates.

    First try independent optima (an exact upper bound for both score objectives).
    Otherwise explore alternatives; no feasible incumbent => no adopted LUT.
    A bounded search reports incomplete optimality, never false infeasibility.
    With a design reference (design_reference: the design's own code rule) the end main codes keep their design aux,
    the frequency is monotonic along the main code in the design direction and no adjacent step exceeds the design
    step limit (docs/RULES.md "Code table (LUT) against the design"): FoM is optimized inside the design's coverage,
    never at its expense (the FoM objective alone can take aux 0 almost everywhere and lose the top of the band).
    """
    if isinstance(max_states, bool) or not isinstance(max_states, int) or max_states < 1:
        raise ValueError('max_joint_states must be a positive integer')
    keys = sorted(by_main)
    pools = {k: sorted([p for p in by_main[k] if score(p) > -math.inf and
                        not flow.assess_metrics(p['metrics'], spec)],
                       key=lambda p: (-score(p), p['registers']['aux']['value'])) for k in keys}
    if design and keys:
        for end in ('low_end', 'high_end'):
            e = design[end]
            if int(e['main']) in pools:
                pools[int(e['main'])] = [p for p in pools[int(e['main'])] if _aux(p) == e['aux']]
    empty = [k for k in keys if not pools[k]]
    if not keys or empty:
        return {'spec_pass': False, 'selected': [], 'missing_feasible_main_codes': empty,
                'search_complete': True, 'states': 0, 'score': SCORE,
                'design_reference': bool(design),
                'reason': 'main codes without a feasible measured point%s: %s' % (
                    ' (end codes: the design aux only)' if design else '', empty)}
    step_lim = design['step_limit_hz'] * (1 + DESIGN_F_RTOL) if design else None
    direction = design['direction'] if design else 1
    f_end = design['high_end']['frequency_hz'] if design else None
    best_each = [score(pools[k][0]) for k in keys]
    best = None
    best_value = None
    states = 0
    complete = True

    def objective(combo):
        vals = [score(p) for p in combo]
        return min(vals), sum(vals) / len(vals)

    independent = [pools[k][0] for k in keys]
    if constraints(independent, spec, design)['spec_pass']:
        best, best_value = independent, objective(independent)
        states = 1
    else:
        def children(chosen, values, pool):
            if design and chosen:
                # monotonic along the main code (design direction), adjacent step within the design limit and the
                # design's high end still reachable with the remaining codes
                f0 = chosen[-1]['metrics']['frequency_hz']
                left = len(keys) - len(chosen) - 1
                pool = [p for p in pool if (p['metrics']['frequency_hz'] - f0) * direction > 0
                        and abs(p['metrics']['frequency_hz'] - f0) <= step_lim
                        and abs(f_end - p['metrics']['frequency_hz']) <= step_lim * left + 1e-9 * abs(f_end)]
            return ((chosen + [p], values + [score(p)]) for p in pool)
        # Iterators avoid Python's recursion limit for wide main registers.
        stack = [iter([([], [])])]
        while stack:
            try:
                chosen, values = next(stack[-1])
            except StopIteration:
                stack.pop()
                continue
            if states >= max_states:
                complete = False
                break
            states += 1
            n = len(chosen)
            optimistic = values + best_each[n:]
            bound = (min(optimistic), sum(optimistic) / len(keys))
            if best_value is not None and bound <= best_value:
                continue
            # Necessary coverage bounds; actual frequency sorting is checked at leaves.
            available = chosen + [p for k in keys[n:] for p in pools[k]]
            fs = [p['metrics']['frequency_hz'] for p in available]
            if spec.get('band_mode') != 'center_tr':
                low, high = spec['frequency_band_hz']
                if min(fs) > low or max(fs) < high:
                    continue
            if n == len(keys):
                if constraints(chosen, spec, design)['spec_pass']:
                    best, best_value = list(chosen), objective(chosen)
                continue
            stack.append(children(chosen, values, pools[keys[n]]))
    out = {'spec_pass': best is not None, 'selected': best or [], 'score': SCORE,
           'score_value': list(best_value) if best_value is not None else None,
           'states': states, 'search_complete': complete,
           'scope': 'measured candidate sets only; no global aux optimality claim',
           'design_reference': bool(design)}
    if best:
        out['summary'] = constraints(best, spec, design)
    else:
        out['reason'] = 'no feasible combination among measured candidates' if complete else 'joint search limit reached without a feasible LUT'
    return out


class CalibrationBudget(ValueError):
    pass


@flow._locked_mutation()
def calibrate(workspace, candidate_id, codes='all', timeout_s=300, max_joint_states=200000, design=None, measure_entry=None):
    """Per main code: the CM-test bracket of aux candidates, each measured (HB/PN), then the joint table.
    ``measure_entry`` (names of the cell option, flowopts): with `chain` every (main, aux) state is a point of the
    OSC_PN test of the measure-layer entry on the candidate directory (measure.osc; the candidates of one bracket
    are one call and run in parallel), and with `cm` as well the CM table is measured through the entry
    (cmtest.EntrySource: CM2F_AC + OSC_HB at the candidate's HB settings)."""
    from ..autodesign.recipes import recipe
    from ..kernel.generator import generate
    from ..kernel.simulator import run
    from ..measure.cmtest import code_table
    from ..autodesign.autosize import _aux_bracket

    root = Path(workspace).resolve()
    state = read_json(root / 'task.json')
    c = flow._candidate(state, candidate_id)
    base_dir = Path(c['directory'])
    base = read_json(base_dir / 'project.json')
    from ..autodesign import strategies
    if not strategies.harmonic(recipe(base['family'], base.get('variant'))).per_code:
        raise ValueError('flow-calibrate requires design_recipe.two_f.step=aux_per_code; use flow-sweep for this structure')
    regs = base['registers']
    if 'aux' not in regs or (regs['aux'].get('track') and not regs['aux'].get('split')):
        # a split-tank aux (track + split, autosize) is searched per code like an independent one
        raise ValueError('flow-calibrate requires an independent aux register')
    mains = list(range(2 ** regs['main']['bits'])) if codes == 'all' else codes
    if not isinstance(mains, list) or not mains or any(isinstance(m, bool) or not isinstance(m, int) or
                not 0 <= m < 2 ** regs['main']['bits'] for m in mains) or len(set(mains)) != len(mains):
        raise ValueError('codes must be all or a non-empty list of unique in-range main-code integers')
    if not isinstance(max_joint_states, int) or isinstance(max_joint_states, bool) or max_joint_states < 1:
        raise ValueError('max_joint_states must be a positive integer')
    flow.check_budget(state)
    flow._strict_diagnosis_gate(root, state)
    manifest = read_json(base_dir / 'manifest.json')
    for name, expected in manifest['files'].items():
        if sha256(base_dir / name) != expected:
            raise ValueError('Candidate file changed after generation: ' + name)
    ident, outdir = flow._allocate_directory(base_dir / 'calibration', 'cal_', 4)
    before = flow.budget_usage(state)
    started = time.monotonic()
    spec = state['spec']
    amax = 2 ** regs['aux']['bits'] - 1
    cache = {}
    reused = set()
    all_results = []
    reports = {}
    pools = {}
    stop = None

    def guard():
        try:
            flow.check_budget(state)
        except ValueError as exc:
            raise CalibrationBudget(str(exc)) from exc

    # Reuse only audited, same-identity, same-numerics ordinary task results.
    for file in c.get('results', []):
        try:
            r = read_json(file)
            p = read_json(Path(r['receipt']['generated_dir']) / 'project.json')
            if (r.get('status') != 'measured' or p.get('simulation', {}) != base.get('simulation', {})
                    or p.get('parameters', {}).get('frequency_guess_ghz') != base.get('parameters', {}).get('frequency_guess_ghz')):
                continue
            flow._verify_result(file, manifest['physical_identity'], sha256(base_dir / 'circuit.scs'))
            cache[(r['registers']['main']['value'], r['registers']['aux']['value'])] = (file, r)
        except (OSError, ValueError, KeyError):
            continue

    from ..autodesign import flowopts
    names = flowopts.measure_names(measure_entry)
    entry = flow.by_entry(names)
    ahead = {}

    def state_dir(main, aux):
        p = copy.deepcopy(base)
        from ..kernel.generator import set_codes
        set_codes(p, {'main': main, 'aux': aux})
        _, dest = flow._allocate_directory(base_dir / 'code_grid', 'point_', 4)
        generate(p, dest)
        return dest

    def by_entry(dests):
        try:
            return flow._entry_states(state, c, dests, timeout_s)
        except ValueError as exc:
            if 'budget exhausted' in str(exc):
                raise CalibrationBudget(str(exc)) from exc
            raise

    def together(main, auxes):
        """measure_entry `chain`: the candidates the search is about to measure one after the other, as one call of
        the entry (its points run in parallel); measure() then takes each where the search asks for it."""
        todo = [a for a in dict.fromkeys(auxes) if 0 <= a <= amax and (main, a) not in cache and (main, a) not in ahead]
        if not entry or len(todo) < 2:
            return
        guard()
        for a, r in zip(todo, by_entry([state_dir(main, a) for a in todo])):
            ahead[(main, a)] = r

    def measure(main, aux):
        key = (main, aux)
        if key in cache:
            file, r = cache[key]
            reused.add(file)
            return file, r
        guard()
        if key in ahead:
            r = ahead.pop(key)
        elif entry:
            r = by_entry([state_dir(main, aux)])[0]
        else:
            r = run(state_dir(main, aux), timeout_s=timeout_s)
        file = str(Path(r['path']) / 'result.json')
        c['results'].append(file)
        all_results.append(file)
        state['events'].append({'action': 'code_point', 'id': candidate_id, 'codes': {'main': main, 'aux': aux},
                                'result': file, 'calibration': ident, 'time': time.time()})
        write_json(root / 'task.json', state)
        cache[key] = (file, r)
        return file, r

    for main in sorted(mains):
        report = {'main': main, 'cm': None, 'cm_error': None, 'tried': {}, 'complete': False}
        reports[str(main)] = report
        tried = {}
        def test(aux):
            if 0 <= aux <= amax and aux not in tried:
                file, r = measure(main, aux)
                tried[aux] = r
                report['tried'][str(aux)] = {'result': file, 'status': r.get('status'),
                                            'score': score(r) if math.isfinite(score(r)) else None,
                                            'violations': flow.assess_metrics(r.get('metrics', {}), spec)}
        def best_aux():
            return max(tried, key=lambda a: (point_rank(tried[a], spec), -a))
        try:
            known = [a for m, a in cache if m == main and cache[(m, a)][1].get('status') == 'measured']
            anchor = max(known, key=lambda a: point_rank(cache[(main, a)][1], spec)) if known else regs['aux']['value']
            test(anchor)
            for a in known:
                test(a)
            anchor_result = tried[anchor]
            bracket = None
            try:
                if anchor_result.get('status') != 'measured':
                    raise ValueError('anchor HB/PN failed')
                g = Path(anchor_result['receipt']['generated_dir'])
                source = {}
                if entry and 'cm' in names:
                    from ..measure import compat as MC, osc as MO, tb as MT
                    from ..measure.cmtest import EntrySource
                    fidelity, analysis = MC.osc_settings(read_json(g / 'project.json'))
                    source = {'source': EntrySource(g, outdir / ('main_%d' % main), anchor_result['metrics']['frequency_hz'],
                                                    lock=MT.site_lock(), hooks=MO.process_hooks(lambda kind, cwd: guard()),
                                                    timeout_s=timeout_s, osc={'fidelity': fidelity, 'analysis': analysis})}
                cm = code_table(g, outdir / ('main_%d' % main), anchor_result['metrics']['frequency_hz'],
                                hb=True, before_run=guard, timeout_s=timeout_s, **source)
                # Require both the classic and HB-verified views; incomplete CM => PN fallback.
                if not (cm.get('recommend', {}).get('passive') and cm.get('recommend', {}).get('selected')):
                    raise ValueError('CM table lacks HB-verified calibrated view')
                bracket = _aux_bracket(cm, amax)
                report['cm'] = dict(bracket, table=str(outdir / ('main_%d' % main) / 'cmtable.json'))
            except CalibrationBudget:
                raise
            except (RuntimeError, OSError, ValueError, KeyError, ZeroDivisionError) as exc:
                report['cm_error'] = str(exc)[:400]
            if bracket:
                together(main, [a for a in bracket['candidates'] if a not in tried])
                for a in bracket['candidates']:
                    test(a)
                best = best_aux()
                if best in (min(bracket['candidates']), max(bracket['candidates'])):
                    together(main, [a for a in (best - 1, best + 1) if a not in tried])
                    for a in (best - 1, best + 1):
                        test(a)
            else:
                # Local coarse probe around this code's anchor, then refine; retain endpoints.
                radius = max(3, round(amax / 3))
                coarse = sorted({0, amax, max(0, anchor - radius), anchor, min(amax, anchor + radius)})
                together(main, [a for a in coarse if a not in tried])
                for a in coarse:
                    test(a)
                for step in (2, 1):
                    best = best_aux()
                    together(main, [a for a in (best - step, best + step) if a not in tried])
                    for a in (best - step, best + step):
                        test(a)
            best = best_aux()
            report.update(complete=True, measured_best_aux=best,
                          best_in_cm_candidates=best in bracket['candidates'] if bracket else None,
                          best_in_cm_interval=(min(bracket['candidates']) <= best <= max(bracket['candidates'])) if bracket else None)
        except CalibrationBudget as exc:
            stop = str(exc)
        pools[main] = [dict(r, _result_file=report['tried'][str(a)]['result']) for a, r in tried.items()]
        write_json(outdir / 'progress.json', {'per_code': reports, 'stop': stop})
        if stop:
            break
    complete = len(reports) == len(mains) and all(r['complete'] for r in reports.values())
    design_source = 'given (--design-ref)' if design else None
    if design is None and len(mains) >= 2 and regs['aux'].get('track'):
        # the design code rule of a split-tank aux: the tracked aux at every main code, when each is measured
        from ..kernel.generator import _tracked_value
        rule = []
        for m in sorted(mains):
            r = copy.deepcopy(regs)
            r['main']['value'] = m
            hit = cache.get((m, _tracked_value(r, r['aux'])))
            if hit is None or hit[1].get('status') != 'measured':
                rule = None
                break
            rule.append(hit[1])
        design = design_reference(rule) if rule else None
        design_source = 'tracked aux rule of the project (measured at every requested main code)' if design else None
    joint = select_lut(pools, spec, max_joint_states, design) if complete else {
        'spec_pass': False, 'selected': [], 'reason': stop or 'incomplete per-code measurement'}
    selected = joint.pop('selected')
    adopted = [p['_result_file'] for p in selected]
    adopted_file = outdir / 'adopted.json'
    if adopted:
        write_json(adopted_file, adopted)
        # Stable task path only replaced on success; consumers can always use the immutable run path.
        write_json(root / 'adopted.json', adopted)
    after = flow.budget_usage(state)
    out = {'schema': 'vco.calibration.v1', 'candidate': candidate_id, 'directory': str(outdir),
           'requested_main_codes': mains, 'main_codes_complete': len(mains) == 2 ** regs['main']['bits'] and complete,
           'measurement_complete': complete, 'spec_pass': joint['spec_pass'], 'score': SCORE,
           'joint': joint, 'per_code': reports, 'adopted_results': adopted,
           'adopted_file': str(adopted_file) if adopted else None,
           'aux_map': {str(p['registers']['main']['value']): p['registers']['aux']['value'] for p in selected},
           'design_reference': design, 'design_reference_source': design_source,
           'results': all_results, 'reused_results': sorted(reused), 'stop_reason': stop,
           'budget_before': before, 'budget_after': after,
           'simulations': {'hbnoise_new': len(all_results), 'reused': len(reused),
                           'cm_solver_processes': after['solver_processes'] - before['solver_processes'] - len(all_results),
                           'total_new': after['solver_processes'] - before['solver_processes']},
           'elapsed_s': time.monotonic() - started,
           'qualification': 'measured candidate search only; flow-converge then flow-freeze required'}
    write_json(outdir / 'calibration.json', out)
    state['events'].append({'action': 'calibration', 'id': candidate_id, 'report': str(outdir / 'calibration.json'),
                            'spec_pass': out['spec_pass'], 'main_codes_complete': out['main_codes_complete'], 'time': time.time()})
    write_json(root / 'task.json', state)
    return out


def cli_register(sub):
    from ..kernel.cliutil import _positive_float
    h = 'CM-test and measure aux candidates at every main code, then jointly select a spec-feasible LUT'
    c = sub.add_parser('flow-calibrate', help=h, description=h)
    c.add_argument('workspace')
    c.add_argument('candidate')
    c.add_argument('--codes', default='all', help='all (default), or JSON file containing a list of main-code integers')
    c.add_argument('--timeout', type=_positive_float, default=300)
    c.add_argument('--max-joint-states', type=int, default=200000, help='bounded joint search; incomplete optimality is reported')
    c.add_argument('--design-ref', default=None, help='JSON file of the design code-rule reference (calibration.design_reference; '
                   'launch run writes it from the regress step); default: the tracked aux rule of the project when measured')
    c.add_argument('--measure-entry', default=None,
                   help='names of the cell option measure_entry (autodesign/flowopts.py): chain = the (main, aux) states as '
                        'points of the measure-layer entry (OSC_PN) on the candidate directory; with cm as well the CM table '
                        'through the entry (CM2F_AC + OSC_HB); default: as before')


def cli_dispatch(args):
    if args.command != 'flow-calibrate':
        return None
    from ..kernel.cliutil import EXIT_OK, EXIT_MEASURE_FAILED
    codes = 'all' if args.codes == 'all' else read_json(args.codes)
    # the structure's design recipe decides whether it is calibrated per code: without one, stop before the task is touched
    from ..autodesign import recipes
    state = read_json(Path(args.workspace).resolve() / 'task.json')
    project = read_json(Path(flow._candidate(state, args.candidate)['directory']) / 'project.json')
    recipes.require(project['family'], project.get('variant'))
    out = calibrate(args.workspace, args.candidate, codes, args.timeout, args.max_joint_states,
                    read_json(args.design_ref) if args.design_ref else None, measure_entry=args.measure_entry)
    return out, (EXIT_OK if out.get('spec_pass') else EXIT_MEASURE_FAILED)
