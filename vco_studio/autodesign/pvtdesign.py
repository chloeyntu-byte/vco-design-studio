"""PVT design points of the cell design (acceptance rule: docs/RULES.md "PVT design points").

The design stays a TT design; three PVT points are measured on every candidate's final acceptance (3 HB without noise
and 1 loop gain), the full PVT grid (process SS/TT/FF x VDD -5/0/+5 % x -40/25/80 C) only in the final verification
(`launch verify --stage pvt`, the same condition transform `condition()`):

  H1  gain point   lowest code (all bank capacitors on), SS, 80 C, VDD -5 %: loop gain gm*Z21 >= 2.5 (the acceptance,
                   replacing the TT minimum loop gain >= 3)
  H2  high edge    highest code (all bank capacitors off), SS, 80 C, VDD -5 %: HB frequency f_hi
  H3  low edge     lowest code, FF, -40 C, VDD +5 %: HB frequency f_lo

The PVT band [f_lo(H3), f_hi(H2)] is judged with the system's band/TR rule against the spec TR (tr_min_spec). The TT TR
target starts at spec + tr_design_margin and is raised from the measured PVT shrink (TT TR - PVT TR) before a redesign
(bounded rounds and cap); the TT gain targets follow the measured H1 / TT lowest-code loop-gain ratio and go to the
existing gain recovery; a design whose H1 gain stays short gets the PDK's higher supplies up to `pvt_vdd_max` (1.1 V).

Condition transform (`condition`): the whole model section set of the binding is switched to the corner
(pvtcond.derive_corner: MOS and passives), temperature, VDD and the bank logic supply vdd_bank scale together by the VDD
percentage, and a vdc-biased structure is treated as the real current mirror: the reference current is the one the TT /
27 C design VDC draws through a diode-connected replica of the bias device, the VDC of another corner/temperature/supply
is the replica's gate voltage at that current (one DC sweep per condition, `Mirror`).
"""
from __future__ import annotations

import copy
import math
from pathlib import Path

from ..kernel.common import read_json, write_json, evaluate_expression
from ..kernel.runner import SolverInterrupted
from ..kernel.solver_budget import BudgetExhausted, executor_scope
from . import components as C
from . import layout_estimate
from .coefficients import CoefficientTable
from ..measure.bias import (MIRROR_STEP_V, Mirror as _Mirror, _device_line, _interp, _invert, _replica_array, array_cells,  # noqa: F401
                            bias_device, clip_replica, run_replica)
from ..measure.pvtcond import GRID, POINTS, condition, derive_corner, tail_code, _INVENTORY, _resolved

DEFAULTS = {
    'pvt': True,                    # PVT design points on (acceptance rule; cell option pvt=false turns them off
    'pvt_gain_min': 2.5,            # H1 loop gain acceptance
    'pvt_tr_rounds': 2,             # TT TR target raises (redesigns of a candidate) at most
    'pvt_tr_margin': 0.01,          # TT TR target = spec + measured shrink + this (absolute)
    'pvt_tr_accept_margin': 0.01,   # design-stage PVT band: TR >= spec + this (coverage: each edge by half of it); the
                                    # raise already aimed at need + pvt_tr_margin, a round-0 design had no margin at all
    'pvt_tr_max_above_spec': 0.20,  # cap of the TT TR target above the spec TR (absolute; MOM/MIM banks can lose several
                                    # points of TR over the corners, growing with the TR)
    'pvt_tr_short_tol': 0.01,       # a round whose TT TR stays more than this (absolute) below its target, or whose PVT TR
                                    # is lower than the previous round's, ends the raises: the target is unreachable
    'pvt_gain_target_max': 12.0,    # cap of the TT gain target derived from the H1 ratio (never below the TT acceptance)
    'pvt_vdd_max': 1.1,             # highest supply a short H1 gain may raise to (V)
}
HB_ALLOWANCE = 5                     # HB runs the measurement may use beyond the candidate budget (3 + lin-IC retries)
# Where the loop gain of a design point that does not oscillate is taken (docs/RULES.md, Startup gain):
#   'resonance'  the rule: the tank resonance the tank scan finds in its window around the frequency estimate
#   'z21_peak'   the Re Z21 peak of the two-step loop-gain sweep around the estimate (`launch loopgain --at-z21-peak`,
#                measure/loopgain.py); a cell asks for it with `h1_no_osc_gain: z21_peak`
# (the numbers of both readings: docs/METHODS.md, measurements through the measure layer)
NO_OSC_GAIN = 'resonance'
# Priors per PDK x structure (flow option pvt_prior, vco_studio/autodesign/flowopts.py): the relative shrink of the tuning range
# from the TT design to the guaranteed PVT band, k = 1 - PVT TR / TT TR, and the H1 / TT lowest-code loop-gain ratio.
# Both are stable per structure (42-cell regression on one 65 nm process: k 0.26-0.37, standard deviation 0.04 over all cells; ratio
# 0.65-0.89 by structure), so the first round can start at the TT TR target and TT gain targets the measurement would
# otherwise set after a whole round. Values: the coefficient tables (coefficients.table): the PDK-wide
# `default` in data/coefficients.json, the structure's own in its pack's coefficients.json; none -> no prior.
PRIOR_SHRINK = CoefficientTable('pvt_shrink')
PRIOR_GAIN_RATIO = CoefficientTable('pvt_gain_ratio')
PRIOR_KEYS = (('pvt_shrink', PRIOR_SHRINK), ('pvt_gain_ratio', PRIOR_GAIN_RATIO))


def opt(cell, key):
    v = (cell or {}).get(key)
    return DEFAULTS[key] if v is None else v


def enabled(cell, gain=True):
    """PVT design points apply: cell option pvt (default on) and the loop gain is measured."""
    v = (cell or {}).get('pvt', DEFAULTS['pvt'])
    if isinstance(v, str):
        v = v.strip().lower() not in ('0', 'false', 'no', 'off', '')
    return bool(v) and bool(gain)


# ----------------------------------------------------------------------------------------------- priors
def prior(cell):
    """The PVT priors of the cell's PDK x structure: {'pvt_shrink': k | None, 'pvt_gain_ratio': r | None, 'source':
    {key: 'structure' | 'pdk default'}}. A value outside (0, 1) (shrink: [0, 0.6]) counts as missing."""
    pdk, struct = str((cell or {}).get('pdk')), '%s/%s' % ((cell or {}).get('family'), (cell or {}).get('variant'))
    out = {'source': {}}
    for key, table in PRIOR_KEYS:
        t = table.get(pdk)
        v, src = None, None
        if isinstance(t, dict):
            if isinstance(t.get(struct), (int, float)):
                v, src = float(t[struct]), 'structure'
            elif isinstance(t.get('default'), (int, float)):
                v, src = float(t['default']), 'pdk default'
        if v is not None and not (0.0 <= v <= 0.6 if key == 'pvt_shrink' else 0.0 < v <= 1.5):
            v, src = None, None
        out[key] = v
        if src:
            out['source'][key] = src
    return out


def prior_tr_target(cell, k):
    """The TT TR target a design starts at when the PVT band shrinks the TT TR by the prior fraction k: the tr_raise
    form, T x (1 - k) = spec TR + pvt_tr_accept_margin + pvt_tr_margin, never below the default start (spec +
    tr_design_margin), at most spec + pvt_tr_max_above_spec. Returns {'to', 'from', 'uncapped', 'cap', 'capped'}."""
    spec = float(cell['tr_min_spec'])
    cur = float(cell['tr_min'])
    need = spec + float(opt(cell, 'pvt_tr_accept_margin') or 0.0)
    target = (need + float(opt(cell, 'pvt_tr_margin'))) / (1 - min(0.6, max(0.0, float(k))))
    cap = spec + float(opt(cell, 'pvt_tr_max_above_spec'))
    new = max(cur, min(cap, target))
    return {'from': round(cur, 6), 'to': round(new, 6), 'uncapped': round(target, 6), 'cap': round(cap, 6),
            'capped': target > cap + 1e-9}


def apply_prior(cell, tr=True, gain=True):
    """Flow option pvt_prior: start the cell at the targets its priors give (in place; called once by the cell setup,
    after tr_min_spec / tr_design_margin / tr_min are set). tr: the TT TR target (prior_tr_target; tr_min,
    tr_design_margin and tr_margin_start follow); gain: the TT gain acceptance and target (gain_targets with the prior
    ratio; gain_min, gain_target). The measurements still correct both (cellflow._s_pvt: tr_raise on a short band, the
    relaxed target when the band is met below it, gain_targets with the measured ratio). Returns the record kept in
    cell['pvt_prior_applied'] ({'tr': ..., 'gain': ..., 'pvt_shrink', 'pvt_gain_ratio', 'source'}), None without any
    prior."""
    pr = prior(cell)
    rec = {'pvt_shrink': pr['pvt_shrink'], 'pvt_gain_ratio': pr['pvt_gain_ratio'], 'source': pr['source']}
    if tr and pr['pvt_shrink'] is not None and cell.get('tr_min_spec') is not None:
        t = prior_tr_target(cell, pr['pvt_shrink'])
        if t['to'] > t['from'] + 1e-9:
            cell['tr_min'] = t['to']
            cell['tr_design_margin'] = round(t['to'] - float(cell['tr_min_spec']), 6)
            cell['tr_margin_start'] = cell['tr_design_margin']
        rec['tr'] = t
    if gain and pr['pvt_gain_ratio'] is not None:
        gt = gain_targets(cell, pr['pvt_gain_ratio'])
        if gt:
            cell['gain_min'], cell['gain_target'] = gt['gain_min_tt'], gt['gain_target_tt']
            rec['gain'] = gt
    if 'tr' not in rec and 'gain' not in rec:
        return None
    cell['pvt_prior_applied'] = rec
    return rec


def prior_relax(cell, e, pv):
    """A prior start target that proved higher than the band needs: the PVT band is met while the TT TR is below the
    prior TT target (the structure shrinks less than its prior). The TT target is a means to the PVT band, so it is
    lowered to the TT TR this design has (never below the default start spec + 5 points) and the design's TT TR check
    follows; without it a design with its guaranteed band met would fail on the prior alone. Only at the prior's own
    start target (a target raised from a measurement is not relaxed). Returns the record or None."""
    ap = (cell or {}).get('pvt_prior_applied') or {}
    t = ap.get('tr')
    tt = (e or {}).get('tr_pct')
    if not t or not (pv.get('band') or {}).get('ok') or not isinstance(tt, (int, float)) or 'checks' not in (e or {}):
        return None
    cur = float(cell.get('tr_min', 0.0))
    if abs(cur - float(t['to'])) > 1e-9 or tt / 100 >= cur * 0.999:
        return None
    new = round(tt / 100, 6)
    if new < float(t['from']) - 1e-9:
        return None                       # below the default start target: the TT TR check stands
    cell['tr_min'] = new
    if cell.get('tr_min_spec') is not None:
        cell['tr_design_margin'] = round(new - float(cell['tr_min_spec']), 6)
    e['checks']['tr'] = True
    return {'from': round(cur, 6), 'to': new, 'tt_tr_pct': tt, 'pvt_tr_pct': (pv.get('band') or {}).get('tr_pct'),
            'reason': 'PVT band met below the prior TT TR target'}


# ----------------------------------------------------------------------------------------------- condition transform


# ----------------------------------------------------------------------------------------------- current mirror
class Mirror(_Mirror):
    """The current mirror of the bias (measure/bias.py) with the executor of the cell: every replica sweep is a dc_ac solver
    process of its ledger, the curves are below <workdir>/pvt/mirror."""

    def __init__(self, ex, project, generated_dir, workdir=None, timeout_s=600, runner=None):
        self.ex = ex
        super().__init__(project, generated_dir, Path(workdir or getattr(ex, 'workdir', generated_dir)) / 'pvt' / 'mirror',
                         entry=self._entry, timeout_s=timeout_s, runner=runner)

    def _entry(self, gen, point, out_dir, pvt, timeout_s):
        from . import autosize as A
        out = run_replica(gen, point, out_dir, pvt, timeout_s, lock=getattr(self.ex, 'lock_command', None) or False,
                          **A._entry_hooks(self.ex))
        A._table_keep(self.ex, out)
        return out


def no_osc_gain(cell):
    """Where the loop gain of a design point without oscillation is taken for this cell: its `h1_no_osc_gain`
    ('z21_peak' | 'resonance'), else NO_OSC_GAIN."""
    value = str((cell if isinstance(cell, dict) else {}).get('h1_no_osc_gain') or NO_OSC_GAIN)
    if value not in ('z21_peak', 'resonance'):
        raise ValueError("h1_no_osc_gain is 'z21_peak' or 'resonance', got %r" % value)
    return value


def mirror_for(ex, project, generated_dir, workdir=None, runner=None):
    """A Mirror for a design whose bias follows a current mirror (bias strategy `mirror`, vco_studio/autodesign/strategies.py:
    current_source), None for another one; raises when the bias device is not found."""
    from . import strategies
    if not strategies.bias(project).mirror:
        return None
    return Mirror(ex, project, generated_dir, workdir=workdir, runner=runner)


# ----------------------------------------------------------------------------------------------- band and gain judgement
def band(f_lo, f_hi, cell):
    """PVT band [f_lo, f_hi] judged like the design/freeze band: a task band in cover mode must be covered, a center_tr
    spec needs its center tolerance and TR, a bare cell (lookup research) its center tolerance f_tol and TR >= tr_min_spec.
    The design stage adds `pvt_tr_accept_margin` (1 point; coverage: half of it beyond each edge): `ok` includes it,
    `ok_spec` is the bare spec judgement (docs/RULES.md PVT design points). Returns the record with the TR deficit
    (absolute fraction, to the margin) a TR raise would have to close."""
    spec_tr = float(cell.get('tr_min_spec', cell.get('tr_min', 0.30)))
    if not f_lo or not f_hi or f_hi <= f_lo:
        return {'ok': False, 'ok_spec': False, 'reason': 'band edge missing or inverted', 'f_lo_hz': f_lo, 'f_hi_hz': f_hi, 'deficit': None}
    m = float(opt(cell, 'pvt_tr_accept_margin') or 0.0)
    center = (f_lo + f_hi) / 2
    tr = (f_hi - f_lo) / center
    bs = cell.get('band_spec') or {}
    out = {'f_lo_hz': f_lo, 'f_hi_hz': f_hi, 'center_hz': center, 'tr_pct': round(100 * tr, 4), 'accept_margin_pct': round(100 * m, 4)}
    if bs.get('band_mode') == 'cover' and bs.get('frequency_band_hz'):
        low, high = (float(x) for x in bs['frequency_band_hz'])
        lo_m, hi_m = low - m / 2 * center, high + m / 2 * center
        out.update(mode='cover', band_hz=[low, high], covers=f_lo <= low and f_hi >= high,
                   checks={'cover': f_lo <= lo_m and f_hi >= hi_m})
        spec_checks = {'cover': f_lo <= low and f_hi >= high}
        out['deficit'] = (max(0.0, f_lo - lo_m) + max(0.0, hi_m - f_hi)) / center
    elif bs.get('band_mode') == 'center_tr' and bs.get('center_hz'):
        need = float(bs.get('tr_min_pct', 100 * spec_tr)) / 100
        tol = float(bs.get('center_tolerance', 0.02))
        c_ok = abs(center / float(bs['center_hz']) - 1) <= tol + 1e-12
        out.update(mode='center_tr', checks={'center': c_ok, 'tr': tr >= (need + m) * 0.999})
        spec_checks = {'center': c_ok, 'tr': tr >= need * 0.999}
        out['deficit'] = max(0.0, need + m - tr)
    else:
        tol = float(cell.get('f_tol', 0.15))
        c_ok = abs(center / float(cell['f0_hz']) - 1) <= tol + 1e-9
        out.update(mode='center_tr (cell)', checks={'center': c_ok, 'tr': tr >= (spec_tr + m) * 0.999})
        spec_checks = {'center': c_ok, 'tr': tr >= spec_tr * 0.999}
        out['deficit'] = max(0.0, spec_tr + m - tr)
    out['tr_spec_pct'] = round(100 * spec_tr, 4)
    out['ok'] = all(out['checks'].values())
    out['ok_spec'] = all(spec_checks.values())
    return out


def tr_raise(cell, pvt):
    """The next TT TR target from the measured PVT shrink (None: no raise possible or needed). The shrink is taken as a
    fraction of the TT TR (the corner spread of the bank capacitance grows with the bank share, i.e. with the TR): target T with T x (1 - k) = the PVT TR the band needs + pvt_tr_margin,
    k = (TT TR - PVT TR) / TT TR; never below that PVT TR + the absolute shrink + margin, at least 1 point above the
    current target, at most tr_min_spec + pvt_tr_max_above_spec."""
    b = pvt.get('band') or {}
    if b.get('ok') or b.get('deficit') is None or b['deficit'] <= 0:
        return None
    spec = float(cell.get('tr_min_spec', cell.get('tr_min', 0.30)))
    cur = float(cell.get('tr_min', spec))
    tt = pvt.get('tt_tr_pct')
    margin = float(opt(cell, 'pvt_tr_margin'))
    need_pvt = b['tr_pct'] / 100 + b['deficit']           # the PVT TR that closes the deficit (spec TR or coverage)
    shrink = max(0.0, (tt - b['tr_pct']) / 100) if tt is not None else 0.0
    k = min(0.6, shrink / (tt / 100)) if tt else 0.0
    target = max((need_pvt + margin) / (1 - k), need_pvt + shrink + margin)
    cap = spec + float(opt(cell, 'pvt_tr_max_above_spec'))
    ceiling = cell.get('pvt_tr_ceiling')
    if ceiling is not None:
        # a valid round of this cell saturated at a raised target (tr_unreachable kind 'saturated', ceiling True): later
        # raises stay below it; never below the cell's start target
        st = start_target(cell)
        cap = min(cap, max(float(ceiling), st if st is not None else 0.0))
    new = min(cap, max(target, cur + 0.01))
    if new <= cur + 1e-4:
        return None
    return {'from': round(cur, 6), 'to': round(new, 6), 'shrink': round(shrink, 6), 'shrink_rel': round(k, 4),
            'need_pvt_tr': round(need_pvt, 6), 'target_uncapped': round(target, 6), 'cap': round(cap, 6), 'capped': target > cap + 1e-9}


def start_target(cell):
    """The TT TR target a candidate of this cell starts at (fraction): spec + the starting design margin (tr_margin_start,
    else tr_design_margin); None without a spec TR."""
    spec = (cell or {}).get('tr_min_spec')
    if spec is None:
        return None
    m = cell.get('tr_margin_start', cell.get('tr_design_margin'))
    return round(float(spec) + float(m or 0.0), 6)


def round_defect(cell, row, prev=None):
    """Is this PVT round a degenerate design (docs/RULES.md Tuning range)? Its TR shortfall then says
    nothing about the TR the structure can hold, so it may end its own candidate's raises but never sets the TR ceiling of
    the cell. Kinds: 'edge_missing' (H2 or H3 did not oscillate: a gain finding), 'band_inverted' (f_lo(H3) >= f_hi(H2):
    the codes do not tune across the corner shift), 'tt_tr_collapsed' (TT TR
    below the spec TR by more than pvt_tr_short_tol, or a raised round whose TT TR fell below the previous round's: the
    redesign lost the bank, e.g. a no-start ladder step).
    Returns {'kinds': [...], 'reason': ...} or None for a valid design."""
    tol = 100 * float(opt(cell, 'pvt_tr_short_tol'))
    lo, hi, tt = row.get('f_lo_hz'), row.get('f_hi_hz'), row.get('tt_tr_pct')
    kinds, why = [], []
    if not lo or not hi:
        kinds.append('edge_missing')
        why.append('PVT band edge missing (%s did not oscillate)' % ' and '.join(
            n for n, v in (('H3', lo), ('H2', hi)) if not v))
    elif hi <= lo:
        kinds.append('band_inverted')
        why.append('PVT band inverted: f_lo(H3) %.4g GHz >= f_hi(H2) %.4g GHz' % (lo / 1e9, hi / 1e9))
    spec = (cell or {}).get('tr_min_spec')
    ptt = (prev or {}).get('tt_tr_pct')
    if not isinstance(tt, (int, float)):
        kinds.append('tt_tr_collapsed')
        why.append('TT TR not measured')
    elif spec is not None and tt < 100 * float(spec) - tol - 1e-9:
        kinds.append('tt_tr_collapsed')
        why.append('TT TR %.2f %% below the spec TR %.2f %%' % (tt, 100 * float(spec)))
    elif isinstance(ptt, (int, float)) and tt < ptt - tol - 1e-9:
        kinds.append('tt_tr_collapsed')
        why.append('TT TR %.2f %% below the previous round\'s %.2f %%' % (tt, ptt))
    if not kinds:
        return None
    return {'kinds': kinds, 'reason': '; '.join(why)}


def tr_unreachable(cell, row, prev=None):
    """Is the TT TR target of this round out of reach (no further raise)? row / prev: the PVT round records (cellflow
    _s_pvt: tr_target_pct, tt_tr_pct, pvt_tr_pct, f_lo_hz, f_hi_hz) of this round and of the previous round of the same
    candidate. A stop when the TT TR is more than pvt_tr_short_tol below the round's target, or the PVT TR is lower than
    the previous round's (a raise that made the guaranteed band narrower). Returns the finding with its numbers, else None.
    The finding's kind: 'saturated' when the round is a valid design (round_defect None), else
    'degenerate' with the defect; `ceiling` is True only for a saturated round whose target was raised above the cell's
    start target: only that sets the cell's pvt_tr_ceiling (a degenerate round or a short at the start target ends its
    own candidate's raises only)."""
    tol = float(opt(cell, 'pvt_tr_short_tol'))
    tgt, tt, pv = row.get('tr_target_pct'), row.get('tt_tr_pct'), row.get('pvt_tr_pct')
    why = []
    if isinstance(tgt, (int, float)) and isinstance(tt, (int, float)) and tt < tgt - 100 * tol - 1e-9:
        why.append('TT TR %.2f %% is %.2f points below the target %.2f %%' % (tt, tgt - tt, tgt))
    pp = (prev or {}).get('pvt_tr_pct')
    # a missing band edge (H2/H3 did not oscillate) is a gain finding, not a TR one: compared only when both are measured
    if isinstance(pp, (int, float)) and isinstance(pv, (int, float)) and pv < pp - 1e-6:
        why.append('PVT TR %.2f %% is below the previous round\'s %.2f %% (target %s %%)' % (pv, pp, prev.get('tr_target_pct')))
    if not why:
        return None
    defect = round_defect(cell, row, prev)
    st = start_target(cell)
    raised = isinstance(tgt, (int, float)) and (st is None or tgt > 100 * st + 1e-6)
    return {'target_pct': tgt, 'tt_tr_pct': None if tt is None else round(tt, 3),
            'pvt_tr_pct': pv, 'prev_pvt_tr_pct': pp, 'prev_target_pct': (prev or {}).get('tr_target_pct'),
            'reason': '; '.join(why), 'kind': 'degenerate' if defect else 'saturated', 'defect': defect,
            'ceiling': bool(not defect and raised)}


def round_key(row):
    """PVT ranking of a round record (the best round is kept when the raises stop): H1 gain and band both met first,
    then the number of the two met, the PVT TR, the H1 loop gain."""
    ok = int(bool(row.get('band_ok'))) + int(bool(row.get('gain_ok')))
    pv = row.get('pvt_tr_pct')
    g = row.get('gain_h1')
    return (ok, pv if isinstance(pv, (int, float)) else -1e9, g if isinstance(g, (int, float)) and math.isfinite(g) else -1e9)


def gain_targets(cell, ratio):
    """TT-equivalent gain acceptance and design target from the measured H1 / TT lowest-code loop-gain ratio:
    acceptance = pvt_gain_min / ratio; target = acceptance x (GAIN_TARGET / GAIN_ACCEPT) (the old 4/3 margin), at least
    the default design target, at most pvt_gain_target_max (never below the acceptance)."""
    from .sizing import GAIN_TARGET, GAIN_ACCEPT
    if not isinstance(ratio, (int, float)) or not math.isfinite(ratio) or ratio <= 0:
        return None
    acc = float(opt(cell, 'pvt_gain_min')) / ratio
    tgt = max(GAIN_TARGET, min(float(opt(cell, 'pvt_gain_target_max')), acc * GAIN_TARGET / GAIN_ACCEPT), acc)
    return {'ratio': round(ratio, 4), 'gain_min_tt': round(acc, 4), 'gain_target_tt': round(tgt, 4)}


def design_key(e):
    """Identity of the evaluated design the PVT points belong to (its three-code result files)."""
    return sorted(str(r.get('result')) for r in (e or {}).get('rows') or [])


def valid(e):
    """The evaluation carries PVT points measured for this very design."""
    p = (e or {}).get('pvt')
    return bool(p) and p.get('design_key') == design_key(e)


def apply_checks(e, cell):
    """Acceptance with the PVT points (called from autosize._gain_check after the TT checks): checks.gain = H1 loop gain
    >= pvt_gain_min, checks.pvt_band = the PVT band rule. Without points for this design nothing changes here."""
    if not valid(e) or 'checks' not in e:
        return e
    p = e['pvt']
    g = p.get('gain_h1')
    gmin = float(opt(cell, 'pvt_gain_min'))
    e['checks']['gain'] = isinstance(g, (int, float)) and math.isfinite(g) and g >= gmin - 1e-9
    e['checks']['pvt_band'] = bool((p.get('band') or {}).get('ok'))
    e['pvt_checked'] = True
    if p.get('ratio_codes'):
        e['h1_ratio_codes'] = dict(p['ratio_codes'])
    if p.get('gain_h1_codes'):
        # a tail-table design: its TT loop gain is lowered on purpose, so the shortfall is the H1 one (lowest code of
        # the table, in TT units of the lowest code's ratio), not the TT gain against the cell's TT-equivalent target
        r = p.get('ratio')
        if isinstance(g, (int, float)) and math.isfinite(g):
            e['gain_shortfall'] = round(max(0.0, gmin - g) / (r if isinstance(r, (int, float)) and r > 0 else 1.0), 6)
        e['gain_shortfall_basis'] = 'H1 per main code (tail table)'
    return e


def brief(p):
    if not p:
        return None
    b = p.get('band') or {}
    return {'gain_h1': p.get('gain_h1'), 'gain_tt0': p.get('gain_tt0'), 'ratio': p.get('ratio'), 'f_lo_hz': b.get('f_lo_hz'),
            'f_hi_hz': b.get('f_hi_hz'), 'tr_pct': b.get('tr_pct'), 'tt_tr_pct': p.get('tt_tr_pct'), 'band_ok': b.get('ok'),
            'gain_ok': p.get('gain_ok'), 'tr_target': p.get('tr_target'), **({'pre_layout': b['pre_layout']} if b.get('pre_layout') else {}),
            **({'gain_h1_codes': p['gain_h1_codes'], 'tail_codes': p.get('tail_codes')} if p.get('gain_h1_codes') else {})}


# ----------------------------------------------------------------------------------------------- measurement
def _vdc_at(p, code):
    """The bias voltage the point's code is netlisted with (per-code bias table resolved), None without vdc."""
    tab = p.get('bias_table') or {}
    if tab.get('param') == 'vdc':
        from ..kernel.generator import bias_at
        return round(float(bias_at(tab, int(code))), 6)
    v = (p.get('parameters') or {}).get('vdc')
    return float(v) if isinstance(v, (int, float)) else v


def structural_track(conf):
    """A register that follows another by structure (Lim: drain bank = gate bank): its code is not a design choice.
    A split-tank aux (Murphy NMOS/CMOS: track + split) is a design choice per main code, like an independent aux."""
    return bool((conf or {}).get('track')) and not (conf or {}).get('split')


def tt_codes(project, code, r=None, aux_map=None):
    """Codes of the non-main registers at one main code as the TT design selected them (design rule: every PVT
    condition keeps the aux code the TT design chose for that main code; no re-tuning at a corner). Source order: the TT
    result measured at that main code (its netlisted registers), the evaluation's per-code map (aux_map), else the
    project's own rule (tracked code of a split aux, the register value of an independent one). Structural tracking
    registers are left to the structure. Returns ({register: code}, {register: source})."""
    codes, src = {}, {}
    main, second = C.name(project, C.BANK), C.name(project, C.AUX)
    rr = (r or {}).get('registers') or {}
    for reg, conf in (project.get('registers') or {}).items():
        if reg == main or structural_track(conf):
            continue
        v = (rr.get(reg) or {}).get('value') if isinstance(rr.get(reg), dict) else rr.get(reg)
        if isinstance(v, (int, float)):
            codes[reg], src[reg] = int(v), 'tt_result'
            continue
        m = aux_map if reg == second else None
        v = (m or {}).get(str(code), (m or {}).get(code)) if isinstance(m, dict) else None
        if isinstance(v, (int, float)):
            codes[reg], src[reg] = int(v), 'aux_map'
    return codes, src


def _code_project(A, project, code, r, aux_map=None):
    """The design at one main code with the codes of its other registers from the TT code table (tt_codes): an
    independent or split-tank aux is set explicitly (a split aux is detached from its tracking, as in the per-code 2f
    search), so the PVT point measures the aux the TT design adopted at this main code. Returns (project, record)."""
    codes, src = tt_codes(project, code, r, aux_map)
    guess = ((r or {}).get('metrics') or {}).get('frequency_hz')
    p = A._set_code(project, main=code, guess_hz=guess)
    from ..kernel.generator import _tracked_value, set_codes
    # a code the project's own rule already gives stays as it is (same netlist, same solver input as before)
    own = {reg: (_tracked_value(p['registers'], p['registers'][reg]) if p['registers'][reg].get('track') else p['registers'][reg].get('value'))
           for reg in codes}
    explicit = {reg: v for reg, v in codes.items() if own.get(reg) != v}
    if explicit:
        set_codes(p, explicit)
    rec, main = {}, C.name(project, C.BANK)
    for reg, conf in (project.get('registers') or {}).items():
        if reg == main:
            continue
        if reg in codes:
            rec[reg] = {'value': codes[reg], 'source': src[reg]}
        else:
            regs = p['registers']
            v = _tracked_value(regs, regs[reg]) if regs[reg].get('track') else regs[reg].get('value')
            rec[reg] = {'value': v, 'source': 'structure' if structural_track(conf) else
                        ('project tracking (no TT code)' if conf.get('track') else 'project value (no TT code)')}
    return p, rec


def entry_condition(base, corner, name):
    """The `condition` of Executor.measure for a PVT point: a condition point of the design it belongs to, `base` (the TT
    project at the point's codes): the model sections of `corner` as `pvt`, temperature, supplies and the mirrored bias
    as the point. The condition project is still generated: it is the record of the point (its loop gain is scanned on
    it)."""
    return {'base': base, 'corner': corner, 'name': name}


def gain_at_z21_peak(ex, r, label):
    """Loop gain of a design that does not oscillate (PVT H1): `launch loopgain --at-z21-peak` around the estimated
    frequency r.metrics.frequency_hz, in <generated>/loopgain-z21peak (its own directory: a record at the estimate is never
    reused). Same solver accounting and lock as autosize._gain; returns its gain record shape (gm_loop, valid, path, f_hz,
    error)."""
    from . import autosize as A
    from ..kernel.runner import run_bounded
    import os
    if not r.get('_generated'):
        return None
    gen = Path(r['_generated'])
    f0 = float(r['metrics']['frequency_hz'])
    lg = None
    for name in ('loopgain-z21peak', 'loopgain-z21peak-retry'):
        out = gen / name
        try:
            lg = read_json(out / 'loopgain.json')
        except (OSError, ValueError):
            lg = None
        if lg is not None and lg.get('gm_Z21_ext') is not None:
            break
        if out.exists():
            continue
        cmd = [A._launch(), 'loopgain', str(gen), '--output', str(out), '--f-ghz', '%.6f' % (f0 / 1e9), '--at-z21-peak']
        if ex.lock_command:
            cmd = list(ex.lock_command) + cmd
        ledger = getattr(ex, 'solver_budget', None)
        denied = ledger.snapshot()['denied'] if ledger else 0
        ex.lg_used += 1
        run_bounded(cmd, gen, 3600, gen / (name + '-lock.log'))
        if ledger and ledger.snapshot()['denied'] > denied:
            raise BudgetExhausted('solver budget denied in loopgain child')
        try:
            lg = read_json(out / 'loopgain.json')
        except (OSError, ValueError):
            lg = None
        if lg is not None and lg.get('gm_Z21_ext') is not None:
            break
    if lg is None or lg.get('gm_Z21_ext') is None:
        ex.log('%s gain: loopgain at the Z21 peak failed (see %s)' % (label, gen / 'loopgain-z21peak-lock.log'))
        return {'error': 'loopgain (Z21 peak) failed', 'log': str(gen / 'loopgain-z21peak-lock.log')}
    loop = lg.get('gm_Z21_ext')
    g = {'gm_loop': loop, 'gm_z21': loop, 'z21_ohm': lg.get('Z21_ohm'), 'n': lg.get('gate_drain_ratio'),
         'gm_rp': lg.get('gm_Rp_ext'), 'margin': lg.get('margin'), 'rp_ohm': lg.get('Rp_diff_ohm'),
         'valid': bool(lg.get('valid') and loop is not None), 'f_hz': lg.get('f_hz'), 'f_estimate_hz': f0,
         'evaluated_at': lg.get('evaluated_at'), 'z21_scan': lg.get('z21_scan'), 'path': str(out / 'loopgain.json'),
         'method': A.GAIN_METHODS['loopgain_peak']}
    ex.log('%s gain: gm*Z21 %.2f at the Z21 peak %.4g GHz (estimate %.4g GHz)'
           % (label, loop, (lg.get('f_hz') or 0) / 1e9, f0 / 1e9))
    return g


@executor_scope
def measure(ex, project, cell, e, cds, label, tr_target=None, mirror_runner=None):
    """H1/H2/H3 of one evaluated TT design (3 HB without noise in parallel, then the H1 loop gain at the H1 HB
    frequency, or when H1 does not oscillate around the TT lowest-code frequency scaled by the H2/TT highest-code
    shift: _h1_gain). Every point keeps the TT code table: the other registers at its main code as the TT
    design adopted them (tt_codes; design rule).
    Identical solver inputs are reused by the executor (same design and point: no new run). Returns the record kept in
    e['pvt'] and appends evidence/pvt_points.csv."""
    from . import autosize as A
    from . import strategies
    low, mid, top = strategies.bank(project).codes(project)
    second = C.name(project, C.AUX)
    tt = {int(c): r for c, r in (cds or {}).items() if isinstance(r, dict)}
    out = {'design_key': design_key(e), 'label': label, 'tr_target': tr_target if tr_target is not None else cell.get('tr_min'),
           'points': {}, 'tt_tr_pct': (e or {}).get('tr_pct')}
    mirror = None
    by_mirror = strategies.bias(project).mirror        # the bias follows a current mirror over the PVT condition
    if by_mirror:
        gen = next((r.get('_generated') for c, r in sorted(tt.items()) if A._ok(r) and r.get('_generated')), None)
        try:
            if gen is None:
                gen = ex._generate(A._set_code(project, main=low), 'pvt-mirror-design')
            mirror = mirror_for(ex, project, gen, runner=mirror_runner)
            if mirror is not None:
                out['mirror'] = {'device': mirror.device, 'model': mirror.model}
        except (ValueError, OSError, KeyError) as exc:
            out['mirror'] = {'error': str(exc)[:200], 'bias': 'fixed VDC (mirror unavailable)'}
            mirror = None
    reqs = []
    aux_map = (e or {}).get('aux_map')
    # a tail-resistor table (docs/RULES.md "Tail resistor array"): the H1 loop gain is judged at every evaluated main
    # code, each with its own tail code; the highest code's H1 condition is H2 itself (same corner, temperature and
    # supply), the other evaluated codes get an H1 point of their own (H1c<code>)
    tail = tail_code(project) is not None and bool((project.get('tail_r') or {}).get('table'))
    points = list(POINTS)
    if tail:
        for c in sorted(tt) or [mid]:
            if c not in (low, top):
                points.append(('H1c%d' % c, dict(dict(POINTS)['H1'], code=c, what='loop gain at code %d (tail table)' % c)))
    for name, pt in points:
        code = low if pt['code'] == 'lowest' else top if pt['code'] == 'highest' else int(pt['code'])
        # the TT code table: the other registers at this main code as the TT design adopted them (no re-tuning at a corner)
        pc, regs_rec = _code_project(A, project, code, tt.get(code), aux_map)
        try:
            p = condition(pc, pt['corner'], pt['temp_c'], pt['vdd_pct'], mirror=mirror)
        except (BudgetExhausted, SolverInterrupted):
            raise
        except (ValueError, RuntimeError, OSError, KeyError) as exc:
            if mirror is None:
                raise
            out['mirror'] = dict(out.get('mirror') or {}, error=str(exc)[:200], bias='fixed VDC (mirror failed)')
            mirror = None
            p = condition(pc, pt['corner'], pt['temp_c'], pt['vdd_pct'])
        reqs.append((name, pt, code, p, regs_rec, entry_condition(pc, pt['corner'], name)))
    if mirror is not None:
        out['mirror']['map'] = mirror.log
    old = ex.budget
    ex.budget = max(old, ex.used + HB_ALLOWANCE)
    try:
        if hasattr(ex, 'prefetch'):
            ex.prefetch([(p, '%s-pvt%s' % (label, name), False, cond) for name, _, _, p, _, cond in reqs],
                        reserve=0)
        res = {}
        for name, pt, code, p, _, cond in reqs:
            res[name] = ex.measure(p, '%s-pvt%s' % (label, name), noise=False, condition=cond)     # entry_condition
        for name, pt, code, p, regs_rec, _cond in reqs:
            r = res[name]
            m = r.get('metrics') or {}
            par = p['parameters']
            aux_rec = regs_rec.get(second) or {}
            row = {'point': name, 'code': code, 'aux': aux_rec.get('value'), 'aux_source': aux_rec.get('source'),
                   'tail': tail_code(p, code),
                   'registers': regs_rec, 'corner': pt['corner'], 'temp_c': pt['temp_c'], 'vdd_pct': pt['vdd_pct'],
                   'vdd': par.get('vdd'), 'vdd_bank': par.get('vdd_bank'),
                   'vdc': _vdc_at(p, code) if by_mirror else None,
                   'bias_table': (p.get('bias_table') or {}).get('points'), 'status': r.get('status'),
                   'failure_class': r.get('failure_class'), 'f_hz': m.get('frequency_hz') if A._ok(r) else None,
                   'power_mw': m.get('power_mw') if A._ok(r) else None, 'amp_diff_peak_v': m.get('amplitude_diff_peak_v') if A._ok(r) else None,
                   'f_tt_hz': ((tt.get(code) or {}).get('metrics') or {}).get('frequency_hz'),
                   'result': str(Path(r['path']) / 'result.json') if r.get('path') else None, 'generated': r.get('_generated')}
            out['points'][name] = row
        # H1 loop gain at the H1 oscillation frequency (Re Z21 falls off resonance: a small frequency error moves it
        # noticeably, so the frequency is measured, not estimated, whenever H1 oscillates)
        _h1_gain(ex, A, res['H1'], out['points']['H1'], out['points'], '%s-pvtH1' % label)
        if tail:
            # tail table: the H1 gain of every evaluated code (H2 is the highest code's H1 condition)
            for name, pt in points:
                if name == 'H2' or name.startswith('H1c'):
                    _h1_gain(ex, A, res[name], out['points'][name], out['points'], '%s-pvt%s' % (label, name))
    finally:
        ex.budget = old
    tg = (e or {}).get('gain') or {}
    per = tg.get('per_code') or {}
    g0 = per.get(str(low), per.get(low))
    if not isinstance(g0, (int, float)):
        g0 = A._valid_loop(tg)
    out['gain_h1'] = out['points']['H1'].get('gain')
    if out['points']['H1'].get('gain_method'):
        out['gain_h1_method'] = out['points']['H1']['gain_method']      # how the judged H1 loop gain was measured
    if tail:
        # the acceptance is the lowest H1 gain over the evaluated codes (a missing one fails closed); the ratio stays the
        # lowest code's (the TT targets of the gain recovery)
        per_h1 = {str(r['code']): r.get('gain') for n, r in out['points'].items() if n == 'H1' or n == 'H2' or n.startswith('H1c')}
        out['gain_h1_codes'] = per_h1
        out['gain_h1_code0'] = out['gain_h1']
        out['tail_codes'] = {str(r['code']): r.get('tail') for r in out['points'].values()}
        vals = list(per_h1.values())
        out['gain_h1'] = min(vals) if vals and all(isinstance(v, (int, float)) for v in vals) else None
        if out['gain_h1'] is not None:
            out['gain_h1_code'] = int(min(per_h1, key=lambda k: per_h1[k]))
    out['gain_tt0'] = g0
    h1_0 = out.get('gain_h1_code0', out['gain_h1'])
    out['ratio'] = round(h1_0 / g0, 4) if isinstance(h1_0, (int, float)) and isinstance(g0, (int, float)) and g0 > 0 else None
    if tail:
        # H1 / TT loop-gain ratio per evaluated code: the TT-equivalent acceptance of the table design (autosize._gain_check)
        rc = {}
        for c, h in (out.get('gain_h1_codes') or {}).items():
            t = per.get(c, per.get(int(c)))
            if isinstance(h, (int, float)) and isinstance(t, (int, float)) and t > 0:
                rc[c] = round(h / t, 4)
        out['ratio_codes'] = rc
    out['gain_ok'] = isinstance(out['gain_h1'], (int, float)) and out['gain_h1'] >= float(opt(cell, 'pvt_gain_min')) - 1e-9
    f_lo, f_hi = (out['points'][n].get('f_hz') for n in ('H3', 'H2'))
    out['band'] = band(f_lo, f_hi, cell)
    if f_lo and f_hi:
        # judged as the layout will leave it when the cell has a layout estimate
        after, layout = layout_estimate.frequencies(cell, [(p.get('generated'), p['code'], p['f_hz'], p.get('f_tt_hz'))
                                                           for p in (out['points'][n] for n in ('H3', 'H2'))])
        if layout is not None:
            out['layout_estimate'] = layout
        if after:
            pre = out['band']
            out['band'] = dict(band(*after, cell), pre_layout={k: pre.get(k) for k in layout_estimate.BAND})
    out['h1_oscillates'] = A._ok(res['H1'])
    _evidence(ex, project, out, cell)
    return out


def _h1_gain(ex, A, r1, h1, points, label):
    """Loop gain of one H1-condition point (H1, or with a tail table H2 / H1c<code>) at its HB frequency. A point that
    does not oscillate is read around the TT frequency of its code x the H2 / TT highest-code shift: at the tank
    resonance of the tank scan (no_osc_gain: the rule), or with the cell's h1_no_osc_gain z21_peak at the Re Z21 peak of
    the two-step loop-gain sweep. Updates the point row (gain,
    gain_record, gain_error, gain_f_hz, gain_f_source, gain_method)."""
    g = None
    if A._ok(r1):
        g = A._gain(ex, r1, label)
        h1['gain_f_source'] = 'H1 HB'
    elif r1.get('_generated'):
        f0 = h1.get('f_tt_hz')
        h2 = points.get('H2') or {}
        if f0 and h2.get('f_hz') and h2.get('f_tt_hz'):
            f0 = f0 * h2['f_hz'] / h2['f_tt_hz']
        elif f0 and (points.get('H1') or {}).get('f_hz') and (points.get('H1') or {}).get('f_tt_hz'):
            f0 = f0 * points['H1']['f_hz'] / points['H1']['f_tt_hz']
        if f0 and no_osc_gain(getattr(ex, 'cell', None)) == 'resonance':
            # the rule (NO_OSC_GAIN): the estimate only centres the window of the tank scan; the loop gain is taken at the
            # resonance the scan finds
            shim = dict(r1, status='measured', metrics={'frequency_hz': f0})
            g = A._gain(ex, shim, label, resonance=True, f_hint=f0)
            h1['gain_f_estimate_hz'] = f0
            h1['gain_f_source'] = ('tank resonance of the scan (H1 condition does not oscillate): window around the TT '
                                   'frequency of the code x the H2/TT highest-code shift')
        elif f0:
            # the cell asks for it (h1_no_osc_gain z21_peak): the estimate only centres the sweep, the loop gain is taken
            # at the Re Z21 peak around it (an estimate a few percent off resonance reads a markedly lower gain)
            shim = dict(r1, status='measured', metrics={'frequency_hz': f0})
            g = gain_at_z21_peak(ex, shim, label)
            h1['gain_f_estimate_hz'] = f0
            h1['gain_f_source'] = ('Z21 peak (H1 condition does not oscillate): sweep around the TT frequency of the code x '
                                   'the H2/TT highest-code shift')
    gv = A._valid_loop(g)
    h1.update(gain=gv, gain_record=(g or {}).get('path'), gain_error=(g or {}).get('error'),
              gain_f_hz=(g or {}).get('f_hz') or (h1.get('f_hz') if A._ok(r1) else None))
    if (g or {}).get('method'):
        h1['gain_method'] = g['method']          # how this loop gain was measured (autosize.GAIN_METHODS)
    return gv


def _evidence(ex, project, out, cell):
    try:
        from . import evidence_pack
        rows = []
        for name, row in out['points'].items():
            r = dict(row, label=out['label'], tr_target=out.get('tr_target'), tt_tr_pct=out.get('tt_tr_pct'),
                     gain_tt0=out.get('gain_tt0') if name == 'H1' else None, ratio=out.get('ratio') if name == 'H1' else None,
                     band_tr_pct=(out.get('band') or {}).get('tr_pct'), band_ok=(out.get('band') or {}).get('ok'),
                     gain_min=opt(cell, 'pvt_gain_min') if name == 'H1' else None)
            rows.append(r)
        evidence_pack.add_pvt(Path(ex.workdir) / 'evidence', project, rows, table_dir=Path(ex.workdir) / 'evidence')
    except Exception as exc:  # noqa: BLE001 - evidence never stops the design
        try:
            ex.log('evidence pack: pvt_points failed: %s' % str(exc)[:160])
        except Exception:  # noqa: BLE001
            pass


# ----------------------------------------------------------------------------------------------- early stops with PVT
def presize_steps(ex, project, cell, steps, vdd_up):
    """The presize record as the early stop (autosize.infeasible_power) sees it under the PVT acceptance: the minimum
    power for the acceptance gain is re-estimated for the H1 loop gain (pvt_gain_min at SS / 80 C / VDD -5 %) instead of
    loop gain 3 at TT. One tank scan of the lowest code at the H1 condition per supply (template and every higher
    supply with a presize estimate) gives the H1 margin and the H1 core share phi; the width that reaches the calibrated
    acceptance (pvt_gain_min / gainmodel.gain_calibration / 2) follows the unified model (margin ~ s zeta(s), Rp(u),
    saturating at m/phi: unreachable -> the widest core) and the oscillating-power model with the TT Rp(u) gives its
    power (before: H1/TT ratio and Rp held). Returns (steps for the stop test,
    record) or (steps, None) when the gate cannot apply (no centered TR-solved state, no model, PVT off)."""
    from . import autosize as A
    from . import oscpower
    sp = A._startup_summary(steps)
    if not enabled(cell) or not sp or sp.get('skipped') or not sp.get('conflict') or sp.get('p_min_accept_mw') is None:
        return steps, None                       # without a conflict the presize state is not TR-solved: no stop
    state = A._presize_state(steps)
    if not state or not state.get('f_lo_ghz') or not state.get('f_hi_ghz'):
        return steps, None
    center = (state['f_lo_ghz'] + state['f_hi_ghz']) / 2 * 1e9
    tr_t = max(0.8 * float(cell.get('tr_min', 0.30)), A.presize_tr_target(cell) - float(cell.get('tr_scan_offset', 0.0)))
    if abs(center / float(cell['f0_hz']) - 1) > A.INFEASIBLE_CENTER_TOL or float(state.get('tr_pct') or 0) / 100 > tr_t * (1 + A.INFEASIBLE_TR_TOL):
        return steps, None                       # the stop cannot fire: no scan spent
    h1 = dict(POINTS)['H1']
    f0, tr_min = float(cell['f0_hz']), float(cell.get('tr_min', 0.30))
    rec = {'point': 'H1', 'gain_min': opt(cell, 'pvt_gain_min'), 'per_supply': []}
    est = {round(float(x['vdd']), 4): x for x in sp.get('vdd_estimates') or [] if x.get('p_min_accept_mw') is not None}

    from . import gainmodel as G
    cal = G.gain_calibration(cell, True)
    rec['calibration'] = dict(cal, used='not in the stop estimate (stops use the scan gain)')

    def one(vdd, x_src):
        trial = copy.deepcopy(project)
        trial['parameters']['vdd'] = vdd
        x = {k: x_src.get(k) for k in ('p_dc_mw', 'm_lo', 'm_mid', 'rp_mid_ohm', 'vdd', 'r_inv', 'y_rail', 'cal', 'phi')}
        if any(x[k] is None for k in ('p_dc_mw', 'm_lo', 'm_mid', 'rp_mid_ohm', 'r_inv', 'y_rail', 'cal')):
            return {'vdd': vdd, 'error': 'model inputs missing'}
        x['vdd'] = vdd
        x['phi'] = float(x.get('phi') or 0.0)
        x['kc'] = 0.0
        try:
            ph = condition(trial, h1['corner'], h1['temp_c'], h1['vdd_pct'])
            s = A._scan(ex, ph, 0, f0 * (1 - tr_min / 2), 'pre-pvtH1-vdd%g' % vdd)
        except A.DesignInvalid as exc:
            return {'vdd': vdd, 'error': str(exc)[:160]}
        m_h1 = (s or {}).get('margin')
        if not isinstance(m_h1, (int, float)) or m_h1 <= 0:
            return {'vdd': vdd, 'error': 'H1 scan gave no margin'}
        # unified gain model: the H1 margin grows with the width as s * zeta(s) with the H1 scan's own
        # core share phi (Rp(u), saturating at m/phi), the power with the TT Rp(u); before, the H1/TT ratio was held and
        # Rp kept (Rp held under-predicts the power of a wider core). L held (kc = 0: one scan has no
        # width pair), i.e. the lower power estimate (the stop's safe side). The acceptance is the calibrated HB gain.
        phi_h1 = oscpower.core_share(s)
        xh = {'m_lo': float(m_h1), 'phi': x['phi'] if phi_h1 is None else phi_h1, 'kc': 0.0}
        m_req = float(opt(cell, 'pvt_gain_min')) / 2      # uncalibrated: feeds the power stop (safe side, gainmodel.gain_stop)
        w = oscpower.scale_for_margin(xh, m_req)
        unreachable = w is None
        w = 64.0 if unreachable else w
        p = oscpower.predict(x, w)[0]
        out = {'vdd': vdd, 'm_lo_tt': x['m_lo'], 'm_lo_h1': round(m_h1, 4), 'ratio': round(m_h1 / float(x['m_lo']), 4),
               'phi_tt': round(x['phi'], 4), 'phi_h1': round(xh['phi'], 4), 'm_req_h1': round(m_req, 4), 'width_scale': round(w, 4),
               'm_accept_tt': round(oscpower.margin_at(x, w), 4), 'p_min_accept_tt3_mw': x_src.get('p_min_accept_mw'),
               'p_min_accept_mw': round(p, 4)}
        if unreachable:
            out['accept_unreachable'] = True
        return out

    base = one(float(sp['vdd']), sp)
    rec['per_supply'].append(base)
    if 'p_min_accept_mw' not in base:
        return steps, dict(rec, skipped=base.get('error'))
    new_est = []
    for v in vdd_up or ():
        x = est.get(round(float(v), 4))
        if x is None:
            continue
        o = one(float(v), x)
        rec['per_supply'].append(o)
        if 'p_min_accept_mw' in o:
            new_est.append(dict(x, p_min_accept_mw=o['p_min_accept_mw'], p_min_accept_tt3_mw=x['p_min_accept_mw']))
    sp2 = dict(sp, p_min_accept_mw=base['p_min_accept_mw'], p_min_accept_tt3_mw=sp['p_min_accept_mw'], vdd_estimates=new_est,
               pvt=rec)
    out = [x for x in steps if not (isinstance(x, dict) and 'startup_power' in x)] + [{'startup_power': sp2}]
    return out, rec
