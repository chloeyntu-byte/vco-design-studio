"""Readable failure diagnosis of an autosize cell or of the current base candidate.

`diagnose(record, workdir)` turns an autosize record (autosize.json) into a structured diagnosis: where it failed, the
cause classes, the key numbers (loop gain per code, Rp, the largest loss shares of the tank scan nearest to the final
design, power and the oscillating-power estimates, HB timeouts with their tstab progress) and suggestions (the
specialist skill, parameters or candidates to try). `candidate(e, cell, presize, workdir)` does the same for one
evaluation inside the flow (managed mode: `launch step context`). Nothing here simulates; the evidence pack and the
records are read as they are.

Cause classes (CLASSES, the order is the priority of the primary cause):
  infeasible_power  an early stop: the presize/plan predicts the cap below the power the acceptance gain needs at every supply,
                    or the gain recovery measured the H1 gain short at every plan level (kind gain_measured); feasibility block
  infrastructure    simulator/lock unreachable; not a design result
  design_invalid    no legal design (PDK limits)
  hb_timeout        an HB run hit its time limit (tstab progress recorded)
  no_start          a code does not oscillate (startup gain < 1)
  startup_power     power cap and startup conflict (oscillating-power model), with gain/power misses
  gain_low          minimum loop gain gm*Z21 below the acceptance (TT 3, or its TT equivalent without PVT points)
  pvt_gain          H1 PVT loop gain (lowest code, SS / 80 C / VDD -5 %) below its acceptance 2.5 (docs/RULES.md PVT design points)
  power_high        band-center power above the cap
  tr_short          tuning range below the design target
  pvt_band          PVT band [f_lo(H3), f_hi(H2)] short of the spec band/TR (TT TR target raise exhausted or at its cap)
  center_off        band center outside the tolerance
  pn_anomaly        phase-noise result failed the consistency check twice
  solver_error      other solver failures (model range, parse, no noise)
  budget            the solver budget ended the cell
  loop_no_progress  the loop guard left a step loop that made no progress (record loop_no_progress; docs/RULES.md Stopping rule)
  program_error     an exception of the program
"""
from __future__ import annotations

import csv
import json
import math
import re
from pathlib import Path

SCHEMA = 'vco.diagnosis.v1'
CLASSES = ('infeasible_power', 'infrastructure', 'design_invalid', 'hb_timeout', 'no_start', 'startup_power', 'gain_low',
           'pvt_gain', 'power_high', 'tr_short', 'pvt_band', 'center_off', 'pn_anomaly', 'solver_error', 'budget', 'loop_no_progress',
           'program_error')
NO_START = ('no_oscillation', 'no_growing_mode')

SKILL = {'infeasible_power': 'eda-vco-architecture', 'no_start': 'eda-vco-gm-core', 'startup_power': 'eda-vco-gm-core',
         'gain_low': 'eda-vco-gm-core', 'pvt_gain': 'eda-vco-gm-core', 'pvt_band': 'eda-vco-cap-array', 'power_high': 'eda-vco-gm-core', 'tr_short': 'eda-vco-cap-array',
         'center_off': 'eda-vco-initial-sizing', 'hb_timeout': 'eda-sim-analysis-setup', 'pn_anomaly': 'eda-vco-noise-isf',
         'solver_error': 'eda-sim-analysis-setup', 'design_invalid': 'eda-vco-initial-sizing', 'infrastructure': 'cadence-eda-protection',
         'budget': 'eda-vco-design', 'loop_no_progress': 'eda-vco-design', 'program_error': 'eda-vco-design'}
MODULE_SKILL = {'array_main': 'eda-vco-cap-array', 'array_aux': 'eda-vco-cap-array', 'tank_inductor': 'eda-vco-initial-sizing',
                'core': 'eda-vco-gm-core', 'bias': 'eda-vco-gm-core', 'cm_inductor': 'eda-vco-cmr'}
MODULES = ('tank_inductor', 'array_main', 'array_aux', 'core', 'bias', 'fixed_cap', 'other', 'cm_inductor', 'merge')


def _f(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _r(x, n=3):
    v = _f(x)
    return None if v is None else round(v, n)


def _startup(presize):
    if not isinstance(presize, list):
        return None
    return next((x['startup_power'] for x in reversed(presize) if isinstance(x, dict) and 'startup_power' in x), None)


def _gain(e):
    g = (e or {}).get('gain') or {}
    if not isinstance(g, dict) or g.get('error') or not g.get('valid'):
        return None, {}
    v = _f(g.get('gm_z21', g.get('gm_loop', g.get('gm_rp'))))
    return v, {str(k): _r(x) for k, x in (g.get('per_code') or {}).items()}


# ---------------------------------------------------------------------------------------------- evidence pack
def _rows(workdir, name):
    p = Path(workdir) / 'evidence' / name if workdir else None
    if not p or not p.is_file():
        return []
    try:
        with open(p, newline='') as f:
            return list(csv.DictReader(f))
    except (OSError, csv.Error):
        return []


def loss_split(workdir, params=None, code=None):
    """The tank-scan row nearest to the design `params` (log distance over L, bank, core width at the same supply) at
    `code` (else the lowest code): its Rp, margin, gm*Z21 and the modules sorted by their share of the tank loss."""
    rows = [r for r in _rows(workdir, 'tank_scan.csv') if str(r.get('valid', '1')) in ('1', 'True', 'true')]
    if not rows:
        return None
    keys = ('L_scale', 'bank_cap_scale', 'core_width_scale')

    def dist(r):
        if not params:
            return 0.0
        d = 0.0
        for k in keys:
            a, b = _f(r.get('p_' + k)), _f(params.get(k))
            if a and b and a > 0 and b > 0:
                d += math.log(a / b) ** 2
        va, vb = _f(r.get('p_vdd')), _f(params.get('vdd'))
        if va is not None and vb is not None and abs(va - vb) > 1e-6:
            d += 10.0
        return d
    best = min(dist(r) for r in rows)
    near = [r for r in rows if dist(r) <= best + 1e-12]
    codes = sorted({int(float(r['code_main'] or 0)) for r in near})
    want = int(code) if code is not None and int(code) in codes else (codes[0] if codes else 0)
    row = [r for r in near if int(float(r['code_main'] or 0)) == want][-1]
    shares = []
    for m in MODULES:
        s = _f(row.get('share_' + m))
        if s is not None and s > 0:
            shares.append({'module': m, 'share_pct': round(s, 1), 'q': _r(row.get('q_' + m), 2)})
    shares.sort(key=lambda x: -x['share_pct'])
    return {'label': row.get('label'), 'code': want, 'distance': round(math.sqrt(best), 3), 'f0_ghz': _r(_f(row.get('f0_hz')) and _f(row['f0_hz']) / 1e9, 4),
            'rp_ohm': _r(row.get('rp_ohm'), 1), 'margin': _r(row.get('margin')), 'gm_z21': _r(row.get('gm_z21')),
            'dc_power_mw': _r(row.get('dc_power_mw')), 'q_loaded': _r(row.get('q_loaded'), 2), 'losses': shares[:4]}


def _timeouts(record, workdir):
    out = []
    for h in record.get('history') or []:
        if h.get('failure_class') != 'timeout':
            continue
        t = {'label': h.get('label'), 'result': h.get('result')}
        try:
            r = json.loads(Path(h['result']).read_text())
            info = r.get('timeout_info')
            if not info:
                # records written before the diagnosis existed: read the stopped solver log now
                from ..kernel.simulator import timeout_info
                info = timeout_info(Path(h['result']).parent / 'spectre.log', (r.get('receipt') or {}).get('timeout_s'))
            t.update(info)
        except (OSError, ValueError, KeyError, TypeError):
            pass
        out.append(t)
    return out


# ---------------------------------------------------------------------------------------------- classification
def _classes(record, e):
    status = record.get('status')
    cls = []
    if status == 'infeasible':
        cls.append('infeasible_power')
    elif status == 'infrastructure_error':
        cls.append('infrastructure')
    elif status == 'design_invalid':
        cls.append('design_invalid')
    elif status == 'error':
        cls.append('program_error')
    if e:
        fc = e.get('failure_class') or ''
        if e.get('status') == 'failed':
            if fc in NO_START or 'no oscillation' in (e.get('reason') or '').lower():
                cls.append('no_start')
            elif fc == 'timeout' or 'timeout' in (e.get('reason') or '').lower():
                cls.append('hb_timeout')
            elif fc == 'pn_anomaly':
                cls.append('pn_anomaly')
            elif fc == 'infrastructure':
                cls.append('infrastructure')
            elif fc:
                cls.append('solver_error')
        pvt = bool(e.get('pvt_checked'))
        for k, c in (('gain', 'pvt_gain' if pvt else 'gain_low'), ('power', 'power_high'), ('tr', 'tr_short'),
                     ('pvt_band', 'pvt_band'), ('center', 'center_off')):
            if (e.get('checks') or {}).get(k) is False:
                cls.append(c)
        if pvt and e.get('gain_tt_ok') is False and 'pvt_gain' not in cls:
            cls.append('gain_low')          # TT (equivalent) gain short while H1 passes
    if record.get('budget_exhausted'):
        cls.append('budget')
    if record.get('loop_no_progress'):
        cls.append('loop_no_progress')
    return cls


def _suggest(cls, nums, cell):
    """Suggestions per cause class: the skill to read and the levers with the numbers that motivate them."""
    out = []
    sp = nums.get('startup_power') or {}
    loss = (nums.get('loss') or {}).get('losses') or []
    top = loss[0] if loss else None
    cap = _f(cell.get('p_cap_mw'))
    for c in cls:
        s = {'class': c, 'skill': SKILL.get(c)}
        if c == 'infeasible_power':
            inf = nums.get('infeasible') or {}
            if inf.get('kind') == 'gain_measured':
                nd = inf.get('needs') or {}
                s['action'] = ('after the gain recovery the best measured %s gain is %.3g at %s V (best plan level x%.3g): '
                               'infeasible at this cap; the acceptance needs about %s mW at %s V (model x measured/predicted %s): '
                               'raise the power cap, another structure (launch select) or a tank with higher Rp; override with '
                               'cell.infeasible_measured_ratio=0 in managed mode'
                               % (inf.get('point'), inf.get('g_measured') or 0, inf.get('vdd_measured'), inf.get('level_ratio') or 1,
                                  nd.get('p_min_mw'), nd.get('vdd_v'), nd.get('measured_over_predicted')))
            elif inf.get('kind') == 'gain':
                s['action'] = ('the unified gain model predicts at most %s gain %.3g at the power target (best supply %s V), x %g still '
                               'below %g: raise the power cap, a structure with more gain per power (launch select), or a tank with '
                               'higher Rp; override with cell.infeasible_gain_ratio=0 in managed mode'
                               % (inf.get('point'), inf.get('g_best_pred') or 0, inf.get('vdd_best'), inf.get('threshold') or 0,
                                  inf.get('gain_required') or 0))
            else:
                s['action'] = ('the cap %.3g mW is below the predicted minimum %.3g mW for loop gain 3 at every supply (best %s V): '
                               'raise the power cap, or a structure with a lower startup power (launch select), or a tank with Rp >= '
                               '%s ohm (higher L*Q; TR permitting); override with cell.infeasible_power_ratio=0 in managed mode'
                               % (cap or 0, inf.get('p_min_accept_mw') or 0, inf.get('vdd_best'), inf.get('rp_needed_ohm')))
        elif c == 'pvt_gain':
            pv = nums.get('pvt') or {}
            s['action'] = ('H1 loop gain %s < %s at the lowest code, SS/80 C/VDD-5 %% (TT lowest code %s, ratio %s; TT-equivalent '
                           'acceptance %s): the gain recovery aims at the TT target %s; then a higher supply up to %s V; levers as '
                           'gain_low (Rp, core gm, supply)' % (pv.get('gain_h1'), pv.get('gain_min_h1'), pv.get('gain_tt0'),
                                                                pv.get('ratio'), cell.get('gain_min'), cell.get('gain_target'),
                                                                cell.get('pvt_vdd_max', 1.1)))  # 1.1: pvtdesign default; cellflow records the binding vdd_max
        elif c == 'pvt_band':
            pv = nums.get('pvt') or {}
            s['action'] = ('PVT band [%s, %s] GHz, TR %s %% (TT %s %%, spec %s %%): the TT TR target is %s %% after %d raise(s); '
                           'bank C ratio / fixed-C share (launch bank-ac at codes 0/top at the corners), capacitor kind '
                           '(MIM/MOM corner spread), or a larger cap (cell.pvt_tr_max_above_spec) / more rounds (cell.pvt_tr_rounds)'
                           % (_r((pv.get('f_lo_hz') or 0) / 1e9, 4), _r((pv.get('f_hi_hz') or 0) / 1e9, 4), pv.get('tr_pct'),
                              pv.get('tt_tr_pct'), _r(100 * float(cell.get('tr_min_spec') or cell.get('tr_min') or 0), 2),
                              _r(100 * float(cell.get('tr_min') or 0), 2), len([r for r in pv.get('rounds') or [] if r.get('action') == 'tr_raise'])))
            for u in pv.get('tr_unreachable') or []:
                k = u.get('kept') or {}
                s['action'] += ('; TR target unreachable: %s round %s, TT TR target %s %% (%s); no further raise, kept round %s '
                                '(target %s %%, TT %s %%, PVT %s %%, H1 %s): the TR this structure holds with startup at this power '
                                'is the limit (bank C ratio / fixed-C share / Rp at the TR, skill eda-vco-cap-array; or a higher power '
                                'cap / another structure)' % (u.get('candidate'), u.get('round'), u.get('target_pct'), u.get('reason'),
                                                              k.get('round'), k.get('tr_target_pct'), _r(k.get('tt_tr_pct'), 2),
                                                              k.get('pvt_tr_pct'), _r(k.get('gain_h1'))))
            for u in pv.get('round_defects') or []:
                k = u.get('kept') or {}
                s['action'] += ('; degenerate round (not a TR limit, no ceiling): %s round %s, TT TR target %s %% (%s); kept round %s '
                                '(TT %s %%, PVT %s %%): the redesign lost the tuning range (no-start ladder / bank at its minimum '
                                '/ a mode that does not tune) - a candidate defect, later candidates raise freely'
                                % (u.get('candidate'), u.get('round'), u.get('target_pct'), (u.get('defect') or {}).get('reason'),
                                   k.get('round'), _r(k.get('tt_tr_pct'), 2), k.get('pvt_tr_pct')))
        elif c in ('no_start', 'gain_low', 'startup_power') and any(x['class'] in ('no_start', 'gain_low', 'startup_power') for x in out):
            s['action'] = 'same levers as %s above' % next(x['class'] for x in out if x['class'] in ('no_start', 'gain_low', 'startup_power'))
        elif c in ('no_start', 'gain_low', 'startup_power'):
            parts = []
            if sp.get('conflict'):
                parts.append('oscillating-power model: %s, predicted minimum %.3g mW to start / %.3g mW for gain 3 at %s V (cap %.3g mW)'
                             % (sp.get('regime'), sp.get('p_min_start_mw') or 0, sp.get('p_min_accept_mw') or 0, sp.get('vdd'), cap or 0))
                if sp.get('vdd_estimates'):
                    parts.append('higher supplies: ' + ', '.join('%s V %.3g mW' % (x.get('vdd'), x.get('p_min_accept_mw') or float('nan'))
                                                               for x in sp['vdd_estimates'] if 'p_min_accept_mw' in x))
            if top:
                parts.append('largest tank loss: %s %.0f %% (Q %s) at code %s; skill %s' % (top['module'], top['share_pct'], top.get('q'),
                                                                                    (nums.get('loss') or {}).get('code'), MODULE_SKILL.get(top['module'], 'eda-vco-gm-core')))
            lr = nums.get('ladder_refused') or {}
            if lr:
                parts.append('the no-start ladder (L x1.5 at f0, bank down) was refused %d x by the TR guard: its trial tank scan '
                             'left TR %s-%s %% < %s %% (cell ladder_tr_floor; the step would trade the tuning range for the start, '
                             'such designs tend to fail their PVT band): L up is not available within the TR; the start '
                             'needs Rp at a held TR (inductor Q, bank switch Q) or gm (another supply / structure)'
                             % (lr['count'], *(lr.get('tr_trial_pct') or ['?', '?']), lr.get('tr_floor_pct')))
            parts.append('levers: Rp (L up within the TR, inductor Q, bank switch/aux Q), core gm (width/bias for vdc structures), '
                         'a higher supply candidate; width-power structures cannot raise gm/Id at a fixed self-bias')
            s['action'] = '; '.join(parts)
        elif c == 'power_high':
            s['action'] = ('band-center power %.3g mW over the cap %.3g mW: width-power (self-biased) structures draw the oscillating '
                           'power, set by Rp in the supply-limited regime (needed Rp %s ohm); raise Rp or lower the swing/supply'
                           % (nums.get('p_center_mw') or 0, cap or 0, sp.get('rp_needed_ohm')))
        elif c == 'tr_short':
            s['action'] = ('TR %.1f %% below the design target %.1f %%: bank C ratio and the fixed-C share (launch bank-ac at codes 0/top), '
                           'switch width per capacitance; the TR repair re-solves the bank with the HB offset'
                           % (nums.get('tr_pct') or 0, 100 * float(cell.get('tr_min', 0.3))))
        elif c == 'center_off':
            s['action'] = 'band center %.3g GHz vs f0 %.3g GHz: re-center L (keeps the C ratio) and check the scan-to-HB offset' % (
                (nums.get('center_hz') or 0) / 1e9, float(cell.get('f0_hz') or 0) / 1e9)
        elif c == 'hb_timeout':
            t = (nums.get('timeouts') or [{}])[0]
            s['action'] = ('HB stopped at its time limit %s s%s; a slow tstab (low startup margin, multi-core) needs more time, not '
                           'a different numerics: scale the time limit with the structure, or raise the gain first'
                           % (t.get('timeout_s', '?'), (' in tstab at %s of %s ns (%s s/ns)' % (t.get('tstab_ns_reached'), t.get('tstab_ns'), t.get('s_per_ns')))
                                                       if t.get('phase') == 'tstab' else ''))
        elif c == 'infrastructure':
            s['action'] = 'not a design result: check the simulator / host and rerun the failed step (launch run --task T)'
        elif c == 'pn_anomaly':
            s['action'] = 'phase noise inconsistent across offsets in two runs: inspect hbnoise of the result (numerical); rerun the code'
        elif c == 'budget':
            s['action'] = 'the solver budget ended the cell: the best kept design is reported; raise --solver-budget/--budget only with a reason'
        elif c == 'loop_no_progress':
            s['action'] = ('the step policy repeated a transition from an unchanged state; the loop guard booked the candidate '
                           'or ended the cell with the kept design (record loop_no_progress: transition, step numbers): '
                           'read the step records of that transition and report the policy defect to the maintainer')
        elif c == 'design_invalid':
            s['action'] = 'no legal design inside the PDK limits: check the seed/template sizes and the bank unit capacitor'
        else:
            s['action'] = 'read the failed run log (spectre.log) of the evidence; most often model range or HB convergence'
        out.append(s)
    return out


def _failed_step(cls, e, record):
    if 'infeasible_power' in cls:
        return 'recover' if (record.get('infeasible') or {}).get('kind') == 'gain_measured' else 'presize'
    if record.get('failed_in_step'):
        return record['failed_in_step']
    reason = ((e or {}).get('reason') or '').lower()
    if e and e.get('status') == 'failed':
        return 'realize' if reason.startswith('mid code') else 'codes'
    if 'pvt_gain' in cls or 'pvt_band' in cls:
        return 'pvt'
    if 'gain_low' in cls:
        return 'gain'
    if cls:
        return 'codes'
    return None


def _short_reason(reason):
    r = str(reason or '')
    if 'No oscillation' in r or 'no growing mode' in r:
        return 'no start'
    m = re.search(r'Design validation failed: (.*?)(?:;|$)', r)
    if m:
        return 'invalid design: %s' % m.group(1)[:80]
    return r[:80]


def _summary(d):
    c = d['cell']
    head = '%s %s/%s %.3g GHz / %.3g mW: %s' % (c.get('pdk'), c.get('family'), c.get('variant'), (c.get('f0_hz') or 0) / 1e9,
                                               c.get('p_cap_mw') or 0, d['status'])
    if not d['classes']:
        return head + '.'
    n = d['numbers']
    bits = ['primary cause %s (step %s)' % (d['primary'], d.get('failed_step'))]
    if n.get('gain_min') is not None:
        bits.append('min loop gain %.2f%s' % (n['gain_min'], (' per code %s' % n['gain_per_code']) if n.get('gain_per_code') else ''))
    if n.get('p_center_mw') is not None:
        bits.append('band-center power %.3g mW' % n['p_center_mw'])
    if n.get('tr_pct') is not None:
        bits.append('TR %.1f %%' % n['tr_pct'])
    pv = n.get('pvt') or {}
    if pv.get('gain_h1') is not None or pv.get('tr_pct') is not None:
        bits.append('PVT: H1 gain %s (ratio %s), band TR %s %%' % (pv.get('gain_h1'), pv.get('ratio'), pv.get('tr_pct')))
    for u in pv.get('tr_unreachable') or []:
        bits.append('TR target unreachable: TT TR target %s %% (round %s, TT %s %%, PVT %s %%), kept round %s'
                    % (u.get('target_pct'), u.get('round'), u.get('tt_tr_pct'), u.get('pvt_tr_pct'), (u.get('kept') or {}).get('round')))
    for u in pv.get('round_defects') or []:
        bits.append('degenerate PVT round: %s round %s (%s), kept round %s'
                    % (u.get('candidate'), u.get('round'), (u.get('defect') or {}).get('reason'), (u.get('kept') or {}).get('round')))
    lr = (n.get('ladder_refused') or {}) if 'no_start' in d['classes'] else {}
    if lr:
        bits.append('no-start ladder refused %d x by the TR guard (trial TR %s-%s %% < floor %s %%, state TR %s-%s %%; at %s)'
                    % (lr['count'], *(lr.get('tr_trial_pct') or ['?', '?']), lr.get('tr_floor_pct'),
                       *(lr.get('tr_state_pct') or ['?', '?']), ', '.join(dict.fromkeys(map(str, lr.get('labels') or [])))))
    cands = n.get('candidates') or []
    if cands and 'no_start' in d['classes'] and any(c.get('status') != 'pass' for c in cands):
        bits.append('supply candidates tried: %s' % ', '.join(
            '%s V %s%s' % (c.get('vdd'), c.get('status'), (' (%s)' % _short_reason(c.get('reason'))) if c.get('reason') else '')
            for c in cands))
    sp = n.get('startup_power') or {}
    inf = n.get('infeasible') or {}
    if inf.get('kind') == 'gain_measured':
        bits.append('measured best %s gain %.3g at %s V after the gain recovery (plan level ratio %.3g) x %g < %g' % (
            inf.get('point'), inf.get('g_measured') or 0, inf.get('vdd_measured'), inf.get('level_ratio') or 1,
            inf.get('threshold') or 0, inf.get('gain_required') or 0))
    elif inf.get('kind') == 'gain':
        bits.append('predicted best %s gain at the power target %.3g (supply %s V) x %g < %g' % (
            inf.get('point'), inf.get('g_best_pred') or 0, inf.get('vdd_best'), inf.get('threshold') or 0, inf.get('gain_required') or 0))
    elif inf:
        bits.append('predicted minimum power for gain 3: %.3g mW at the best supply %s V = %.2f x the cap (stop at %g x); needed Rp %s ohm '
                    '(presize %s ohm)' % (inf.get('p_min_accept_mw') or 0, inf.get('vdd_best'), inf.get('ratio') or 0,
                                          inf.get('threshold') or 0, inf.get('rp_needed_ohm'), inf.get('rp_mid_ohm')))
    elif sp.get('p_min_accept_mw') is not None:
        bits.append('predicted minimum power for gain 3: %.3g mW (%s)' % (sp['p_min_accept_mw'], sp.get('regime')))
    fe = d.get('feasibility') or {}
    if fe.get('verdict') in ('infeasible', 'not_reached'):
        nd = fe.get('needs') or {}
        need = ('needs %s %.3g mW (%.2f x the cap) at %s V' % ('at most' if nd.get('bound') == 'at_most' else 'about',
                                                              nd['p_min_mw'], nd.get('p_ratio') or 0, nd.get('vdd_v'))
                if nd.get('p_min_mw') is not None else (nd.get('note') or 'conditions unknown'))
        bits.insert(0, 'FEASIBILITY %s (%s): %s' % ('INFEASIBLE' if fe['verdict'] == 'infeasible' else 'NOT REACHED',
                                                     fe.get('kind'), need))
    loss = (n.get('loss') or {}).get('losses') or []
    if loss:
        bits.append('largest tank loss %s %.0f %%' % (loss[0]['module'], loss[0]['share_pct']))
    if n.get('timeouts'):
        bits.append('%d HB timeout(s)' % len(n['timeouts']))
    return head + ': ' + '; '.join(bits) + '.'


def _numbers(record, e, workdir, cell):
    g, per = _gain(e)
    sp = _startup(record.get('presize'))
    params = ((record.get('design') or {}).get('parameters')) or None
    if not params and isinstance(record.get('presize'), list):
        # no realized design (early stop, failed realize): the returned presize state at the template supply
        st = (record.get('infeasible') or {}).get('state') or {}
        params = dict(st.get('params') or next((x.get('params') for x in reversed(record['presize']) if isinstance(x, dict) and x.get('params')), {}) or {})
        if sp and sp.get('vdd') is not None:
            params['vdd'] = sp['vdd']
    gcode = None
    if per:
        gcode = min(per, key=lambda k: per[k] if per[k] is not None else 1e9)
    n = {'gain_min': _r(g), 'gain_per_code': per or None, 'gain_code': gcode,
         'p_center_mw': _r((e or {}).get('p_center_mw')), 'p_cap_mw': cell.get('p_cap_mw'),
         'tr_pct': _r((e or {}).get('tr_pct'), 2), 'center_hz': _f((e or {}).get('center_hz')),
         'failed_code': (e or {}).get('failed_code'), 'reason': ((e or {}).get('reason') or record.get('error') or '')[:300] or None,
         'startup_power': {k: sp.get(k) for k in ('regime', 'vdd', 'p_osc_pred_mw', 'p_min_start_mw', 'p_min_accept_mw', 'conflict',
                                                  'rp_mid_ohm', 'rp_needed_ohm', 'vdd_estimates', 'vdd_best')} if sp and not sp.get('skipped') else None,
         'loss': loss_split(workdir, params, gcode if gcode is not None else (e or {}).get('failed_code')),
         'timeouts': _timeouts(record, workdir) or None,
         'infeasible': record.get('infeasible'),
         'candidates': [{k: c.get(k) for k in ('vdd', 'overrides', 'status', 'gain_min', 'p_center_mw', 'tr_pct', 'reason')}
                        for c in ((record.get('redesign') or {}).get('candidates') or [])] or None,
         'pn_suspect': (e or {}).get('pn_suspect'),
         'pvt': _pvt_numbers(record, e),
         # the supply: fixed by the spec or selected by the design (docs/RULES.md Supply)
         'vdd': record.get('vdd'),
         # the tail-resistor array of the design and the gain recovery's tail stage (docs/RULES.md Tail resistor array)
         'tail_r': _tail_numbers(record),
         # no-start ladder steps the TR guard refused
         'ladder_refused': _ladder_numbers(record)}
    return {k: v for k, v in n.items() if v not in (None, [], {})}


def _ladder_numbers(record):
    rows = [x for x in record.get('ladder_refused') or [] if isinstance(x, dict)]
    if not rows:
        return None
    trial = [float(x['tr_trial']) for x in rows if isinstance(x.get('tr_trial'), (int, float))]
    state = [float(x['tr_state']) for x in rows if isinstance(x.get('tr_state'), (int, float))]
    return {'count': len(rows), 'labels': [x.get('label') for x in rows],
            'tr_trial_pct': [_r(100 * min(trial), 1), _r(100 * max(trial), 1)] if trial else None,
            'tr_state_pct': [_r(100 * min(state), 1), _r(100 * max(state), 1)] if state else None,
            'tr_floor_pct': _r(100 * float(rows[0]['tr_floor']), 1) if isinstance(rows[0].get('tr_floor'), (int, float)) else None,
            'L': [x.get('L') for x in rows], 'share': [x.get('share') for x in rows]}


def _tail_numbers(record):
    from . import tailsel
    stage = (record.get('gain_recovery') or {}).get('tail_r')
    out = {'design': record.get('tail_r'), 'stage': tailsel.stage_brief(stage)}
    return {k: v for k, v in out.items() if v} or None


def _pvt_numbers(record, e):
    p = (e or {}).get('pvt') if (e or {}).get('pvt_checked') else None
    if not p:
        return {'unchecked': True} if (e or {}).get('pvt_unchecked') else None
    b = p.get('band') or {}
    return {'gain_h1': _r(p.get('gain_h1')), 'gain_tt0': _r(p.get('gain_tt0')), 'ratio': _r(p.get('ratio')),
            'gain_min_h1': ((record.get('cell') or {}).get('pvt_gain_min') or 2.5), 'f_lo_hz': b.get('f_lo_hz'),
            'f_hi_hz': b.get('f_hi_hz'), 'tr_pct': _r(b.get('tr_pct'), 2), 'tt_tr_pct': _r(p.get('tt_tr_pct'), 2),
            'band_ok': b.get('ok'), 'h1_oscillates': p.get('h1_oscillates'),
            'gain_h1_codes': p.get('gain_h1_codes'), 'tail_codes': p.get('tail_codes'),
            'rounds': ((record.get('pvt') or {}).get('rounds')) or None,
            'tr_unreachable': ((record.get('pvt') or {}).get('tr_unreachable')) or None,
            'round_defects': ((record.get('pvt') or {}).get('round_defects')) or None}


def diagnose(record, workdir=None):
    """Diagnosis of a finished autosize record (dict); None for a passing cell."""
    if not record or record.get('status') == 'pass':
        return None
    cell = record.get('cell') or {}
    e = record.get('evaluation')
    cls = list(dict.fromkeys(_classes(record, e)))
    sp = _startup(record.get('presize')) or {}
    if sp.get('conflict') and 'infeasible_power' not in cls and (any(c in cls for c in ('no_start', 'gain_low', 'pvt_gain', 'power_high', 'hb_timeout'))):
        cls.insert(0, 'startup_power')
    cls = sorted(dict.fromkeys(cls), key=CLASSES.index)
    nums = _numbers(record, e, workdir, cell)
    d = {'schema': SCHEMA, 'status': record.get('status'), 'cell': {k: cell.get(k) for k in ('pdk', 'family', 'variant', 'f0_hz', 'p_cap_mw', 'tr_min', 'tr_min_spec',
                                                                                         'gain_min', 'gain_target')},
         'primary': cls[0] if cls else None, 'classes': cls, 'failed_step': _failed_step(cls, e, record), 'numbers': nums,
         'suggestions': _suggest(cls, nums, cell),
         'evidence': {k: str(Path(workdir) / v) for k, v in (('autosize_json', 'autosize.json'), ('tank_scan_csv', 'evidence/tank_scan.csv'),
                                                               ('hb_csv', 'evidence/hb.csv'), ('loopgain_csv', 'evidence/loopgain.csv'),
                                                               ('pvt_points_csv', 'evidence/pvt_points.csv'))
                      if workdir and (Path(workdir) / v).is_file()}}
    d['feasibility'] = feasibility(record, cls, nums)
    d['summary'] = _summary(d)
    return d


def feasibility(record, cls, nums):
    """The feasibility verdict of a cell that does not pass (what a structure cannot do under a
    condition is listed as "infeasible" with the conditions it would need, docs/RULES.md Stopping rule):
    'infeasible' for an early stop (presize power, plan gain/power, measured gain) or a known limit of the lookup
    (data/lookup/limits.json); 'not_reached' when the H1 gain stayed short after the supply search of a self-biased core
    with a supply plan; else 'open' (a design-flow failure, not a capability finding). `needs`: the power / supply the
    acceptance would need (plan model, scaled by the measured / predicted gain when measured)."""
    cell = record.get('cell') or {}
    inf = record.get('infeasible') or {}
    out = {'verdict': 'open'}
    try:
        from .select import known_limit
        lim = known_limit(cell.get('pdk'), cell.get('family'), cell.get('variant'), cell.get('f0_hz'), cell.get('p_cap_mw'))
    except Exception:  # noqa: BLE001 - a lookup note never changes the diagnosis
        lim = None
    if record.get('status') == 'infeasible' and inf:
        out = {'verdict': 'infeasible', 'kind': inf.get('kind') or 'power', 'needs': inf.get('needs'),
               'reason': inf.get('basis')}
    elif any(c in cls for c in ('pvt_gain', 'startup_power')) and record.get('vdd_plan'):
        plan = dict(record['vdd_plan'])
        try:
            from . import gainmodel as G
            g_meas = ((nums.get('pvt') or {}).get('gain_h1'))
            vdd = ((record.get('vdd') or {}).get('vdd_v'))
            here = next((r for r in plan.get('levels') or [] if 'error' not in r and vdd is not None
                         and abs(float(r['vdd']) - float(vdd)) < 1e-6), None)
            basis = plan.get('stop_basis') or 'state'
            # the measured / predicted gain at the design's own width (otherwise the needs keep the uncalibrated plan value)
            u_ref = float(plan.get('u_ref') or 1.0)
            u_des = ((record.get('design') or {}).get('parameters') or {}).get('core_total_scale')
            cal = G.calibration_at(plan, cell, vdd, float(u_des) / u_ref, g_meas) if u_des and g_meas else None
            if cal is not None and cal.get('scale'):
                scale = cal['scale']
            else:
                cal = None
                scale = (float(g_meas) / G._view(here, basis)['g']) if (here and g_meas and G._view(here, basis)['g']) else 1.0
            nd = G.needs(plan, cell, scale, calibration=cal)
        except Exception:  # noqa: BLE001
            nd = None
        out = {'verdict': 'not_reached', 'kind': 'gain', 'needs': nd,
               'reason': 'H1 loop gain short of the acceptance after the gain recovery and the supply levels tried'}
    if lim:
        out['known_limit'] = lim
        if out['verdict'] == 'open':
            out['verdict'] = 'infeasible'
            out['kind'] = 'known limit'
        nd = out.get('needs') or {}
        if lim.get('needs') and nd.get('p_min_mw') is None and not nd.get('note'):
            # the limit's own conditions are the needs of the cell (otherwise: "conditions unknown")
            out['needs'] = dict(lim['needs'], source='known limit %s/%s %g GHz / %g mW (%s)' % (
                lim.get('family'), lim.get('variant'), lim.get('f0_ghz') or 0, lim.get('p_cap_mw') or 0, lim.get('date')))
    return out


def candidate(e, cell, presize=None, workdir=None, params=None):
    """Diagnosis of one evaluation inside the flow (the current base candidate); None when it passes or is missing."""
    if not e or e.get('status') == 'pass':
        return None
    rec = {'status': e.get('status'), 'cell': cell, 'evaluation': e, 'presize': presize,
           'design': {'parameters': params} if params else None}
    return diagnose(rec, workdir)


def brief(d):
    """The part of a diagnosis that goes into step records and command outputs."""
    if not d:
        return None
    return {k: d.get(k) for k in ('primary', 'classes', 'failed_step', 'summary', 'feasibility')} | {
        'suggestions': [{'class': s['class'], 'skill': s['skill']} for s in d.get('suggestions') or []]}


def write(workdir, d):
    """<workdir>/diagnosis.json (removed when the cell passes)."""
    p = Path(workdir) / 'diagnosis.json'
    if d is None:
        if p.is_file():
            p.unlink()
        return None
    p.write_text(json.dumps(d, indent=1, ensure_ascii=False, default=str) + '\n', encoding='utf-8')
    return str(p)
