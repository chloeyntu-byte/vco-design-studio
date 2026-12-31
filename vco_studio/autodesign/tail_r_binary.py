"""The switched tail-resistor array with binary weights (`tail_r.binary`): the built-in strategy of the slot
`component:tail_r`; the thermometer array is registered as known and not measurable.

The tail code is a knob of the gain recovery (rule docs/RULES.md "Tail resistor array", method docs/METHODS.md), run as a
stage of its own (gainmodel.tail_knob): after the screened probes are verified, on the best verified design (or a verified
probe that bought H1 gain with power beyond the cap):
  plan     a wider realization (power target x) when the gain at the worst code is short and the center code has
           excess gain the array can trade back for power (a-priori exponents below; x = 1: no re-shape)
  measure  per evaluated main code the H1 loop gain (HB + loop gain at the H1 frequency) at the tail codes
           tailsel.MEASURE_TAILS, the TT band-center power at the same two (with PN when a PN limit applies)
  select   tailsel.fit / choose (every code H1 >= need_at x (1 + RESERVE 5 %), band-center TT power <= spec x
           tail_r_p_frac; per code the best predicted FoM, else the largest feasible tail code; LSB: worst-code FoM, then
           lower band-center power), written as the project's opt-in key tail_r
  verify   the three codes TT HB + PN, loop gains, PVT design points (H1 at every evaluated code with its tail code);
           one correction (tailsel.correct) when a code's H1 stays short
The verified result is ranked with the verified probes by autosize._probe_key (status, H1, TT shortfall, loop gain).
"""
from __future__ import annotations

import copy
import math

from ..kernel.solver_budget import BudgetExhausted
from . import autosize as A
from . import strategies
from .coefficients import ANY_PDK, CoefficientTable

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
            pc, _ = P._code_project(A, pt, c, (cds or {}).get(c), aux_map)
            ph = P.condition(pc, h1c['corner'], h1c['temp_c'], h1c['vdd_pct'], mirror=mirror)
            # the H1 point as a condition point of the design at this code and tail code
            reqs.append(('H1', c, t, ph, '%s-c%d-t%d-H1' % (label, c, t), False, P.entry_condition(pc, h1c['corner'], 'H1')))
            if c == power_code or (pn and c in codes):
                reqs.append(('TT', c, t, pc, '%s-c%d-t%d-TT' % (label, c, t), bool(pn), None))
    A._prefetch(ex, [(p, lab, noise, at) for _, _, _, p, lab, noise, at in reqs], reserve=0)
    res = []
    for cond, c, t, p, lab, noise, at in reqs:
        res.append((cond, c, t, ex.measure(p, lab, noise=noise, condition=at), lab))
    # loop gains of the H1 points: the oscillating ones first (their H1 / TT frequency shift centres the Z21 sweep of a
    # point that does not oscillate)
    ref = {}
    for cond, c, t, r, lab in res:
        if cond == 'H1' and A._ok(r):
            f_tt = (((cds or {}).get(c) or {}).get('metrics') or {}).get('frequency_hz')
            if f_tt:
                ref.setdefault(c, (r['metrics']['frequency_hz'], f_tt))
                ref.setdefault('any', (r['metrics']['frequency_hz'], f_tt))
    rows = []
    for cond, c, t, r, lab in sorted(res, key=lambda x: (not A._ok(x[3]), x[1], x[2])):
        row = {'main': c, 'tail': t, 'cond': cond, 'status': r.get('status'), 'label': lab,
               'f_hz': (r.get('metrics') or {}).get('frequency_hz') if A._ok(r) else None,
               'p_mw': (r.get('metrics') or {}).get('power_mw') if A._ok(r) else None,
               'pn1m': (r.get('metrics') or {}).get('pn_1000000_dbc_hz') if A._ok(r) else None}
        if cond == 'H1':
            f_tt = (((cds or {}).get(c) or {}).get('metrics') or {}).get('frequency_hz')
            rf = ref.get(c) or ref.get('any')
            pt_row = {'f_tt_hz': f_tt}
            points = {'H1': {'f_hz': rf[0], 'f_tt_hz': rf[1]}} if rf else {}
            row['gain'] = P._h1_gain(ex, A, r, pt_row, points, lab)
            row['gain_f_source'] = pt_row.get('gain_f_source')
            if not A._ok(r):
                row['p_mw'] = None
        rows.append(row)
    return rows


def _tail_stage(part, ex, project, cell, ev, codes, rec, info, ctx, src, broken, recovery_cell, failed):
    """The tail-code stage of the gain recovery (module docstring). part: the strategy whose
    install / select / correct are used; src = (e, project, codes, origin) of the best verified design, broken = a verified
    probe rejected only for its band-center power (or None). Returns the verified (e, project, codes, label, attempt) or None; the record goes to info['tail_r']."""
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
        if part.install(base, 0, ctx['tail_cfg']):
            out['skipped'] = 'array not applicable to the design'
            return None
        if x > 1.0:
            pcell = dict(recovery_cell)
            e_s, p_s, c_s = A._shape(ex, base, pcell, A.PowerKnob(pcell, base), 0.0, label + '-w', p_frac=x, tr_shrink=False)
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
                gen = ex._generate(A._set_code(src_p, main=0), label + '-mirror')
                mirror = P.mirror_for(ex, src_p, gen)
            except (ValueError, OSError, KeyError, A.DesignInvalid) as exc:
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
        sel = part.select(model, meas_codes, cfg, gain_min=gmin, gain_margin=margin, p_spec_mw=p_spec,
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
            part.install(trial, table, ctx['tail_cfg'])
            e2, c2 = _tail_verify(ex, trial, cell, src_e, src_c, meas_codes, '%s-v%d' % (label, round_), attempt)
            vrec = {'table': dict(table), 'status': e2.get('status'), 'p_center_mw': e2.get('p_center_mw'), 'tr_pct': e2.get('tr_pct'),
                    'fom_score_worst': e2.get('fom_score_worst'), 'gain_min_tt': A._valid_loop(e2.get('gain')),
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
            table, changes = part.correct(table, h1, model, dict(cfg, **ctx['tail_cfg']), gmin * (1 + margin),
                                          power_code=power_code, p_spec_mw=p_spec, p_meas_mw=e2.get('p_center_mw'))
            vrec['correction'] = changes
            if not any('from' in ch for ch in changes):
                break
            ex.log('%s tail: H1 short at %s: table corrected to %s' % (label, sorted(short), table))
        if result is None:
            return None
        e2, trial, c2 = result
        d2 = A._deficits(e2, cell)
        d0 = None if failed else A._deficits(ev, cell)
        worse = [k for k in d2 if d2[k] > (d0[k] if d0 else 0.0) + 0.01]
        attempt.update(status=e2['status'], gain_min=A._valid_loop(e2.get('gain')), checks=e2.get('checks'), tr_pct=e2.get('tr_pct'),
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
    except A.DesignInvalid as exc:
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
        pc, _ = P._code_project(A, trial, c, (src_c or {}).get(c), aux_map)
        reqs.append((c, pc, '%s-c%d' % (label, c)))
    A._prefetch(ex, [(p, lab, True) for _, p, lab in reqs], reserve=0)
    cds = {c: ex.measure(p, lab) for c, p, lab in reqs}
    e = A._evaluate(cds, cell)
    if e['status'] == 'failed':
        return e, cds
    if aux_map:
        e['aux_map'] = dict(aux_map)
    e['gain'] = A._gain_min(ex, cds, label)
    A._gain_check(e, cell)
    A._probe_pvt(ex, trial, cell, e, cds, label, attempt)
    return e, cds


class BinaryTail(strategies.TailResistor):
    name = 'tail_r.binary'
    doc = ('3-bit binary tail-resistor array: H1 gain and TT power measured at two tail codes per main code, the code table '
           'and the unit resistance selected from the fitted model, verified and corrected once')

    def applicable(self, ctx):
        from . import pvtdesign, tailsel
        p = ctx.get('project') or {}
        if (p.get('tail_r') or {}).get('connection') == 'parallel':
            return ('the project has a parallel tail array: the fitted model (R = 0 at code 0, linear in the code) is of '
                    'the series array, so the codes stay as the designer set them')
        if (p.get('tail_r') or {}).get('bits', 3) != 3:
            return 'the project sets tail_r.bits: the automatic code selection works with 3 bits, the codes stay as set'
        if not tailsel.enabled(ctx.get('cell')):
            return 'cell option tail_r off'
        if not tailsel.auto_stage(p.get('family'), p.get('variant')):
            return 'the structure offers the tail array as a designer option only (design_recipe.tail_r.auto_stage false)'
        if not pvtdesign.enabled(ctx.get('cell')):
            return 'the table is chosen from the H1 loop gain per main code: needs the PVT design points'
        return None

    def install(self, project, value, cfg):
        """The opt-in key tail_r of the project: value is a table {main: tail} or one tail code for every main code, cfg
        carries the unit resistance (and style)."""
        from ..kernel import tailres
        from . import tailsel
        if not (cfg or {}).get('r_lsb_ohm'):
            return 'no tail LSB chosen'
        tr = {k: v for k, v in cfg.items() if k in ('r_lsb_ohm', 'r_lsb_ohm_p', 'style', 'ron_frac', 'link_c_f', 'switch_w_um', 'resistor')}
        project['tail_r'] = tr
        if isinstance(value, dict):
            tailsel.apply_table(project, value)
        else:
            project['tail_r'] = dict(tr, code=int(value))
            tailres.config(project)
        return None

    def stage(self, *args):
        return _tail_stage(self, *args)

    def select(self, model, codes, cfg, **limits):
        from . import tailsel
        return tailsel.choose(model, codes, cfg, **limits)

    def correct(self, table, h1, model, cfg, need, **limits):
        from . import tailsel
        return tailsel.correct(table, h1, model, cfg, need, **limits)


class ThermometerTail(strategies.TailResistor):
    name = 'tail_r.thermometer'
    doc = 'thermometer tail-resistor array: the netlist has it, the automatic design cannot measure it yet'
    unsupported = ('the testbench of the VCO TB Generator drives every register with the binary digits of its code, so a '
                   'thermometer array would be simulated in another state than the one asked for (it needs the register '
                   'encoding in the TB Generator); use tail_r.style=binary')


strategies.register('component:tail_r', BinaryTail())
strategies.register('component:tail_r', ThermometerTail())
