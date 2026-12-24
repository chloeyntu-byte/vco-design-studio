"""Unified startup-gain model, supply (VDD) plan and gain-recovery knob registry (docs/METHODS.md, rules: docs/RULES.md Startup gain / Supply).

Model (every structure, no structure-specific branch). At one bias level (VDD of a self-biased core, VDC of a
bias-voltage core) the core devices scale with the relative total width u (core_total_scale, built with the multiplier
m): gm(u) = u * gm1, and the differential tank conductance seen by the core is

    1/Z21(u) = G_t * kappa(u) + u * G_d          loop gain g(u) = gm(u) * Z21(u) = u gm1 / (G_t kappa(u) + u G_d)

G_t is the tank (inductor, arrays, fixed parts), G_d the core's own loading per unit width (gds, gate loss, gm roll-off),
both identified from two tank scans of the same code at the same bias with u = 1 and u = 2 (the saturating form of a
core that loads its own tank).
kappa(u) = 1 + kc (u - 1) is the tuning-range correction: the core capacitance a wider core adds must be paid by a
smaller L when the TR is held (bank and L re-solved), and G_t ~ 1/L grows with it; kc = (core C per unit width) /
(fixed tank C) from the same scans (frequency shift between u = 1 and 2, the bank on/off capacitance of the lowest and
highest code). kappa = 1 is the model at a held L (the TR then falls instead).

The oscillating power uses the same Rp(u) (vco_studio/oscpower.zeta with phi = G_d/(G_t+G_d), kc).

Knobs (`REGISTRY`): every gain-recovery move is a registered Knob with kind (bias / width / rp), the parameter it moves,
its values, a cost note, an optional predict function (model -> gain, power) and apply (screen setup). New knobs (e.g. a
tail-resistor array code) register here and are screened, verified and ranked like the existing ones.
"""
from __future__ import annotations

import copy
import math

from .coefficients import CoefficientTable

U_MAX = 4.0               # widest relative core the supply plan considers (search bound, not a physical limit)
KAPPA_MAX = 2.0           # L at most halved by the TR re-solve in the plan (search bound)
GM_LINEAR_TOL = 0.15      # gm(2u)/gm(u) within 15 % of 2: the two scans are at the same bias (model trusted); tunable
                          # method threshold (applies to the two-scan width identification only)
INFEASIBLE_GAIN_RATIO = 1.5   # early gain stop: best predicted H1 gain at the cap x this still below the acceptance
INFEASIBLE_MEASURED_RATIO = 1.05   # measured gain stop: best measured H1 after a recovery x plan level ratio x this <
                                   # acceptance (tunable method threshold, cell infeasible_measured_ratio; 0 disables)

# scan -> HB calibration of the predicted acceptance gain:
# (1) the same design: HB loop gain / tank-scan gm*Z21 of the lowest code: no scan correction by default
#     (SCAN_HB_RATIO = 1, the neutral assumption); a structure pack may state its own ratio (key `scan_hb`).
# (2) what the plan cannot see: its scans are of the presize tank at the round-0 TR target, but the PVT TR rounds raise
#     the TT TR by the corner shrink of the bank and the H1 gain falls with the smaller L. The round-1 / round-0 H1 gain
#     ratio is too scattered across structures for a decision, so the factor only orders the supply plan's levels; the
#     early stops use the raw scan gain. Per-structure values live in the structure packs
#     (packs/schematic/<family>/coefficients.json, keys `scan_hb` and `pvt_tr_raise_gain`, per PDK id); core keeps no
#     PDK default (1.0). Both names stay {pdk: {'<family>/<variant>' | 'default': value}} mappings (live views of the
#     installed packs).
SCAN_HB_RATIO = 1.0
SCAN_HB_BY_STRUCTURE = CoefficientTable('scan_hb')
SCAN_HB_TSL_BY_STRUCTURE = CoefficientTable('scan_hb_tsl')     # the same ratio with the loop gain measured by the tank scan
GAIN_MEASURE_BY_STRUCTURE = CoefficientTable('gain_measure')   # structures whose loop gain keeps the earlier loopgain
PVT_TR_RAISE_GAIN = CoefficientTable('pvt_tr_raise_gain')


def _structure(cell):
    return '%s/%s' % ((cell or {}).get('family'), (cell or {}).get('variant'))


def gain_measure(cell):
    """How the loop gain of the structure is measured when the flow option measure_entry names `gain`: 'tsl' (the
    measure-layer entry, measure.scan at the HB frequency; the default) or 'loopgain' (the structure keeps the earlier
    two-step loopgain: its gm definition differs from the tank scan's). Per-structure data: coefficient `gain_measure`
    ({pdk | "*": {structure: 'tsl' | 'loopgain'}}); `cell` is a cell or a project (family, variant, pdk)."""
    struct, family = _structure(cell), str((cell or {}).get('family'))
    for pdk in (str((cell or {}).get('pdk')), '*'):
        by = GAIN_MEASURE_BY_STRUCTURE.get(pdk) or {}
        for key in (struct, family):
            if key in by:
                return str(by[key])
    return 'tsl'


def gain_by_scan(cell):
    """Is the loop gain of this cell the tank scan's (flow option measure_entry `gain`, structure not kept on the
    earlier loopgain)? Then the same-design HB / scan ratio is the coefficient `scan_hb_tsl`."""
    from . import flowopts
    return flowopts.measure_on(cell or {}, 'gain') and gain_measure(cell) == 'tsl'


def scan_hb(cell):
    """Same-design HB-frequency loop gain / tank-scan loop gain (at the resonance) of the structure. The ratio depends
    on how the loop gain is measured, so the table is keyed by the measurement: `scan_hb` for the earlier loopgain
    (SCAN_HB_BY_STRUCTURE, default SCAN_HB_RATIO), `scan_hb_tsl` when the loop gain is the tank scan evaluated at the
    HB frequency (SCAN_HB_TSL_BY_STRUCTURE, same default; gain_by_scan)."""
    table = SCAN_HB_TSL_BY_STRUCTURE if gain_by_scan(cell) else SCAN_HB_BY_STRUCTURE
    return float((table.get(str((cell or {}).get('pdk'))) or {}).get(_structure(cell), SCAN_HB_RATIO))


def tr_raise_gain(cell):
    """Round-1 / round-0 H1 gain of the PVT TR raise for the structure (PVT_TR_RAISE_GAIN, PDK default, else 1)."""
    t = PVT_TR_RAISE_GAIN.get(str((cell or {}).get('pdk')))
    if t is None:
        return 1.0
    if isinstance(t, (int, float)):
        return float(t)
    return float(t.get(_structure(cell), t.get('default', 1.0)))


# ------------------------------------------------------------------------------------------------ model
def terms(rec):
    """The model quantities of one tank-scan record: gm (pair, S), G = 1/Z21 (S), X = 1/f^2, DC power, loop gain."""
    if not rec:
        return None
    try:
        gm = float(rec.get('gm_sum_ext_S') or 0)
        z = float(rec.get('Z21_ohm') or rec.get('Rp_diff_ohm') or 0)
        f = float(rec.get('f_hz') or 0)
    except (TypeError, ValueError):
        return None
    if gm <= 0 or z <= 0 or f <= 0:
        return None
    t = rec.get('tsl') or {}
    out = {'gm': gm, 'G': 1.0 / z, 'X': 1.0 / f ** 2, 'f_hz': f, 'p_dc_mw': rec.get('dc_power_mw'),
           'g': rec.get('gm_Z21_ext') or gm * z, 'G_core_load': t.get('G_core_load_S')}
    arr = [b.get('C_F') for k, b in (rec.get('breakdown') or {}).items() if k.startswith('array') and isinstance(b, dict)]
    arr = [float(c) for c in arr if isinstance(c, (int, float))]
    out['C_array_F'] = sum(arr) if arr else None
    return out


def fit(a, b, u_a=1.0, u_b=2.0):
    """Model from two scans of the same code at the same bias, relative widths u_a < u_b (normalized to u = u_a = 1).
    Returns {gm1, G_t, G_d, x_d, phi, trusted, reason, ...}; None when a scan lacks a quantity."""
    ta, tb = terms(a), terms(b)
    if ta is None or tb is None or u_b <= u_a:
        return None
    k = u_b / u_a
    lin = tb['gm'] / ta['gm'] / k - 1.0
    gd = (tb['G'] - ta['G']) / (k - 1.0)          # per u (u_a = 1)
    gt = ta['G'] - gd
    x_d = (tb['X'] - ta['X']) / (k - 1.0)
    m = {'source': 'two-scan', 'u_ref': u_a, 'gm1': (ta['gm'] + tb['gm'] / k) / 2.0, 'G_t': gt, 'G_d': gd, 'x_d': x_d,
         'X_ref': ta['X'], 'f_ref_hz': ta['f_hz'], 'g_ref': ta['g'], 'g_2': tb['g'], 'gm_linearity_err': round(lin, 4),
         'p_dc_ref_mw': ta['p_dc_mw'], 'kc': 0.0}
    reasons = []
    if abs(lin) > GM_LINEAR_TOL:
        reasons.append('gm not linear in the width (%.0f %%): not the same bias' % (100 * lin))
    if gt <= 0:
        reasons.append('tank conductance G_t <= 0')
    if gd < 0:
        reasons.append('core loading G_d < 0')
    m['phi'] = max(0.0, gd) / (gt + max(0.0, gd)) if gt > 0 else None
    if ta.get('G_core_load') is not None and ta['G'] > 0:
        m['phi_single_scan'] = round(float(ta['G_core_load']) / ta['G'], 4)       # cross-check (Tank Scan Lab breakdown)
    m['trusted'] = not reasons
    m['reason'] = '; '.join(reasons) or None
    return m


def from_single(rec):
    """Model from one scan (Tank Scan Lab breakdown: G_core_load is the core's own loading); u = 1 at that scan."""
    t = terms(rec)
    if t is None or t.get('G_core_load') is None:
        return None
    gd = float(t['G_core_load'])
    gt = t['G'] - gd
    if gt <= 0 or gd < 0:
        return None
    return {'source': 'single-scan breakdown', 'u_ref': 1.0, 'gm1': t['gm'], 'G_t': gt, 'G_d': gd, 'x_d': None,
            'X_ref': t['X'], 'f_ref_hz': t['f_hz'], 'g_ref': t['g'], 'phi': gd / (gt + gd), 'kc': 0.0,
            'p_dc_ref_mw': t['p_dc_mw'], 'trusted': False, 'reason': 'single scan (no width pair)'}


def tr_correction(m, lo, hi):
    """kc of the model from the lowest/highest-code scans at u = 1 (sets m['kc'] and returns it): the fixed tank
    capacitance is X_hi - beta (X_lo - X_hi) with beta = C_off / (C_on - C_off) of the arrays (lowest code all on,
    highest all off); holding TR and f0 scales the whole tank C (hence G_t) by kappa = 1 + (u - 1) x_d / X_fixed."""
    tl, th = terms(lo), terms(hi)
    if m is None or tl is None or th is None or not m.get('x_d'):
        return None
    beta = 0.0
    if tl.get('C_array_F') and th.get('C_array_F') and tl['C_array_F'] > th['C_array_F']:
        beta = th['C_array_F'] / (tl['C_array_F'] - th['C_array_F'])
    fixed = th['X'] - beta * (tl['X'] - th['X'])
    if fixed <= 0.05 * th['X']:
        m['kc'] = None
        m['tr_note'] = 'TR not holdable: the fixed tank share is too small'
        return None
    m['kc'] = max(0.0, m['x_d'] / fixed)
    m['beta'] = round(beta, 4)
    return m['kc']


def _parts(rec):
    """Tank-scan breakdown of one record: inductor / array / other (non-core) conductance and the array capacitance."""
    bd = (rec or {}).get('breakdown') or {}
    g_ind = g_arr = g_rest = 0.0
    c_arr = 0.0
    for k, b in bd.items():
        if not isinstance(b, dict) or not isinstance(b.get('G_S'), (int, float)):
            continue
        role = b.get('role') or ''
        if role == 'gm' or k == 'core':
            continue
        if k == 'tank_inductor':
            g_ind += float(b['G_S'])
        elif k.startswith('array'):
            g_arr += float(b['G_S'])
            if isinstance(b.get('C_F'), (int, float)):
                c_arr += float(b['C_F'])
        else:
            g_rest += float(b['G_S'])
    if g_ind <= 0 or c_arr <= 0:
        return None
    return {'g_ind': g_ind, 'g_arr': g_arr, 'g_rest': g_rest, 'c_arr': c_arr}


def tr_resolve(lo, hi, f0_hz, tr_target, h1=None):
    """The tank a TR-solved presize would hold: from the
    lowest/highest-code scans of one state (u = 1, TT) the inductance L = (X_lo - X_hi) / (C_on - C_off) and the fixed tank
    capacitance (X = 1/w^2; C_on/C_off the arrays' capacitance at the end codes, Tank Scan Lab breakdown) give the
    inductor factor lam and the array factor b (switch width per capacitance kept: the arrays' C ratio holds) that put
    the band center at f0 with TR = tr_target. The tank conductance at the lowest code then scales by
    gamma = (G_ind w/(w' lam) + (G_arr b + G_rest) w'/w) / (G_ind + G_arr + G_rest) (inductor and capacitor Q held; the
    core's own loading G_d is not part of the tank). Returns {'lam', 'b', 'gamma', 'gamma_h1', 'w_ratio', 'tr_state',
    'center_state_hz'} or None (no breakdown, or the arrays' C ratio cannot reach tr_target)."""
    pl, ph = _parts(lo), _parts(hi)
    try:
        f_lo, f_hi = float(lo['f_hz']), float(hi['f_hz'])
    except (KeyError, TypeError, ValueError):
        return None
    if pl is None or ph is None or f_lo <= 0 or f_hi <= f_lo or pl['c_arr'] <= ph['c_arr']:
        return None
    x_lo, x_hi = 1.0 / (2 * math.pi * f_lo) ** 2, 1.0 / (2 * math.pi * f_hi) ** 2
    c_on, c_off = pl['c_arr'], ph['c_arr']
    L = (x_lo - x_hi) / (c_on - c_off)
    c_f = x_hi / L - c_off
    if L <= 0 or c_f <= 0:
        return None
    t = float(tr_target)
    rho = ((1 + t / 2) / (1 - t / 2)) ** 2           # (f_hi / f_lo)^2 at the target TR
    if c_on <= rho * c_off * 1.0001:
        return None                                   # the arrays' C ratio cannot reach the target
    b = c_f * (rho - 1) / (c_on - rho * c_off)
    f_lo1 = 1 / (2 * math.pi * math.sqrt(L * (c_f + b * c_on)))
    f_hi1 = 1 / (2 * math.pi * math.sqrt(L * (c_f + b * c_off)))
    lam = ((f_lo1 + f_hi1) / 2 / float(f0_hz)) ** 2
    w_ratio = f_lo1 / math.sqrt(lam) / f_lo                # w'/w at the lowest code

    def gam(p):
        den = p['g_ind'] + p['g_arr'] + p['g_rest']
        return (p['g_ind'] / (w_ratio * lam) + (p['g_arr'] * b + p['g_rest']) * w_ratio) / den

    out = {'lam': round(lam, 5), 'b': round(b, 5), 'gamma': round(gam(pl), 5), 'w_ratio': round(w_ratio, 5),
           'tr_state': round(2 * (f_hi - f_lo) / (f_hi + f_lo), 5), 'center_state_hz': (f_lo + f_hi) / 2,
           'tr_target': round(t, 5)}
    ph1 = _parts(h1) if h1 else None
    out['gamma_h1'] = round(gam(ph1), 5) if ph1 else out['gamma']
    return out


def resolved(m, gamma):
    """The model with its tank conductance scaled by gamma (tr_resolve)."""
    r = dict(m)
    r['G_t'] = m['G_t'] * gamma
    return r


def kappa(m, u):
    kc = m.get('kc')
    if kc is None:
        return float('inf') if u > 1 else 1.0
    return max(1.0 + kc * (u - 1.0), 1e-3)


def gain(m, u, resolve_l=True):
    """Loop gain gm*Z21 at relative width u (L re-solved for TR unless resolve_l is False)."""
    k = kappa(m, u) if resolve_l else 1.0
    if not math.isfinite(k):
        return 0.0
    return u * m['gm1'] / (m['G_t'] * k + u * m['G_d'])


def gain_limit(m):
    """Saturation of the loop gain with the width at a held L: gm1 / G_d (the core loads its own tank)."""
    return m['gm1'] / m['G_d'] if m.get('G_d', 0) > 0 else float('inf')


def width_for(m, target, u_max=U_MAX, resolve_l=True):
    """Smallest u in (0, u_max] with gain >= target (gain rises with u while kappa grows slower than G_d u); None."""
    us = [u_max * i / 400.0 for i in range(1, 401)]
    for u in us:
        if resolve_l and kappa(m, u) > KAPPA_MAX:
            return None
        if gain(m, u, resolve_l) >= target:
            return u
    return None


def osc_inputs(lo, hi, vdd, yr, top, osc_cal, m=None):
    """oscpower inputs at u = 1 with Rp(u) of the model (phi, kc); None without the binding's calibration."""
    from . import oscpower
    x = oscpower.from_scan(lo, hi, vdd, yr, top, cal=osc_cal)
    if x is None:
        return None
    if m is not None:
        if m.get('phi') is not None:
            x['phi'] = m['phi']
        x['kc'] = m.get('kc') or 0.0
    return x


def power(m, x, u):
    """Predicted band-center power at width u: oscillating-power model when the structure has one, else DC power ~ u."""
    from . import oscpower
    if x is not None:
        return oscpower.predict(x, u)[0]
    p = (m or {}).get('p_dc_ref_mw')
    return float(p) * u if isinstance(p, (int, float)) else None


def width_for_power(m, x, p_target, u_max=U_MAX):
    """Width whose predicted power is p_target (bounded to u_max; power rises with u)."""
    lo, hi = 0.05, u_max
    if (power(m, x, hi) or 0) <= p_target:
        return hi
    for _ in range(60):
        mid = (lo * hi) ** 0.5
        if power(m, x, mid) > p_target:
            hi = mid
        else:
            lo = mid
    return lo


def gain_calibration(cell, pvt=True):
    """Factor from the plan's scan-predicted acceptance gain to the expected HB acceptance gain of the delivered design
    (cell gain_plan_calibration overrides): SCAN_HB_RATIO x, with PVT points, the PDK's TR-raise factor. Returns
    {'factor', 'scan_hb', 'tr_raise', 'basis'}."""
    c = (cell or {}).get('gain_plan_calibration')
    if c is not None:
        return {'factor': float(c), 'scan_hb': None, 'tr_raise': None, 'basis': 'cell gain_plan_calibration'}
    tr = tr_raise_gain(cell) if pvt else 1.0
    if pvt and ((cell or {}).get('pvt_prior_applied') or {}).get('tr'):
        # flow option pvt_prior: the plan's scans are already at the TT TR target the PVT shrink needs
        tr = 1.0
    sh = scan_hb(cell)
    return {'factor': round(sh * tr, 4), 'scan_hb': sh, 'tr_raise': tr,
            'basis': 'same-design HB/scan %s x PVT TR raise H1 round1/round0 %s of %s (per structure; '
                     'orders the plan levels only, the stops use the scan gain x the same-design ratio, docs/METHODS.md)'
                     % (sh, tr, _structure(cell))}


# ------------------------------------------------------------------------------------------------ supply (VDD) semantics
def vdd_design(project):
    """The binding's design supply range {min, max, step, bank_logic_v} (None if the binding has none)."""
    from ..kernel.generator import resolve_project
    try:
        b = resolve_project(copy.deepcopy(project)).get('binding') or {}
    except Exception:
        return None
    # the explicit vdd_design block, else derived from the binding's nominal / max / step (pdkreg.supply,
    # docs/NEW_PDK.md "Supply"): a PDK without the block gets levels from its nominal upward
    from ..kernel.pdkreg import supply
    d = supply(b)['design']
    if not d:
        return None
    out = {k: v for k, v in d.items() if k not in ('derived', 'levels') and v is not None}
    if d.get('derived'):
        out['derived'] = True
    return out


def vdd_levels(project, vmax=None):
    """Supply levels of a design whose VDD is a design variable: min..max in steps (binding vdd_design), ascending."""
    d = vdd_design(project)
    if not d:
        return []
    from ..kernel.pdkreg import levels
    return levels(d, vmax)                    # one grid rule (docs/NEW_PDK.md "Supply"): top = last point <= max


def vdd_free(cell):
    """VDD is a design variable unless the spec (or the command) fixes it (docs/RULES.md Supply)."""
    return not bool((cell or {}).get('vdd_fixed'))


def spec_supply(spec, warnings=()):
    """The supply of a task spec: {'vdd_v', 'mode'}: 'fixed' (a requirement) or 'selected' (the spec left VDD open: the
    PDK default it started from, or the design's choice adopted later by chain._adopt_supply)."""
    spec = spec or {}
    open_ = any(('vdd_v defaulted' in str(w)) or ('from the chosen design' in str(w)) for w in warnings or ())
    fixed = bool(spec.get('vdd_fixed', True)) and not open_
    return {'vdd_v': spec.get('vdd_v', spec.get('vdd')), 'mode': 'fixed' if fixed else 'selected'}


def bank_logic_record(project):
    """The array logic supply of a design (docs/RULES.md Supply): net VDDB / testbench source VDDB_SRC at parameter
    vdd_bank, separate when bank_supply_separate is set or the level differs from VDD (the tail-resistor array switches
    use the same net and parameter)."""
    par = (project or {}).get('parameters') or {}
    vb = par.get('vdd_bank')
    try:
        sep = bool(float(par.get('bank_supply_separate') or 0)) or (vb not in (None, '') and abs(float(vb) - float(par.get('vdd'))) > 1e-9)
    except (TypeError, ValueError):
        sep = False
    return {'net': 'VDDB' if sep else 'VDD', 'source': 'VDDB_SRC' if sep else 'VDD_SRC', 'param': 'vdd_bank',
            'vdd_bank_v': vb, 'separate': sep, 'in_power_mw': False if sep else True}


def vdd_record(cell, project, plan=None):
    """The supply block of a cell record: mode fixed (spec) or free (selected by the design), the value and levels."""
    v = (project or {}).get('parameters', {}).get('vdd')
    out = {'mode': 'free' if vdd_free(cell) else 'fixed', 'vdd_v': v,
           'source': 'spec' if not vdd_free(cell) else 'selected by the design (spec leaves VDD open)'}
    if vdd_free(cell):
        out['levels'] = cell.get('vdd_levels')
    out['bank_logic'] = bank_logic_record(project)
    if plan:
        out['plan'] = {k: plan.get(k) for k in ('chosen', 'order', 'levels', 'trusted', 'skipped') if k in plan}
    return out


# ------------------------------------------------------------------------------------------------ supply plan (scans)
def plan_supply(ex, project, cell, levels, label='vplan'):
    """Predict for every supply level the minimum band-center power with the H1 loop gain >= pvt_gain_min (TT >= the
    acceptance without PVT points) and the TR held, from two tank scans (u = 1, 2) at TT and two at the H1 condition
    per level. Returns the plan record: per level {u_min, p_min_mw, u_target, g_h1/tt at the
    target power}, the order (feasible first by p_min, then by the gain at the target power) and the chosen level."""
    from . import autosize as A
    from . import oscpower
    from . import pvtdesign as P
    top = 2 ** int(project['registers']['main']['bits']) - 1
    f0, tr_min = float(cell['f0_hz']), float(cell.get('tr_min', 0.30))
    cap = float(cell['p_cap_mw'])
    p_target = float(cell.get('p_target_frac', 0.92)) * cap
    pvt = P.enabled(cell)
    g_req = float(P.opt(cell, 'pvt_gain_min')) if pvt else float(cell.get('gain_min', 3.0))
    cal = gain_calibration(cell, pvt)
    yr, osc_cal = A._osc_model(project)
    h1 = dict(P.POINTS)['H1']
    u0 = float(project['parameters'].get('core_total_scale', 1.0))
    # the plan needs the end codes only (H1 the lowest): one scan process per state scans them alone
    ecell = getattr(ex, 'cell', None)
    had = ecell.get('scan_all_codes', None) if isinstance(ecell, dict) else None
    if isinstance(ecell, dict):
        ecell['scan_all_codes'] = False
    try:
        rows = _plan_rows(ex, A, P, project, cell, levels, label, u0, top, f0, tr_min, p_target, pvt, g_req, yr, osc_cal, h1,
                          cal['factor'])
    finally:
        if isinstance(ecell, dict):
            if had is None:
                ecell.pop('scan_all_codes', None)
            else:
                ecell['scan_all_codes'] = had
    ok = [r for r in rows if 'error' not in r]
    feas, rest, order, tie = plan_order(rows, cap * (1 + float(cell.get('p_tol', 0.10))), float(project['parameters']['vdd']), plan_tie(cell))
    rec = {'levels': rows, 'order': order, 'gain_required': g_req, 'point': 'H1' if pvt else 'TT lowest code', 'calibration': cal,
           'p_target_mw': round(p_target, 4), 'u_ref': u0, 'trusted': bool(ok) and all(r['trusted'] for r in ok),
           'chosen': order[0] if order else None}
    if tie:
        rec['tie'] = tie
        ex.log('%s: %s V kept: its %s %.4g is within %g %% of the best level %s V (%.4g); the plan cannot tell them apart' % (
            label, tie['kept'], tie['metric'], tie['kept_value'], 100 * tie['tolerance'], tie['best'], tie['best_value']))
    if order:
        best = next(r for r in ok if r['vdd'] == order[0])
        rec['chosen_u'] = best['u_target']
        rec['chosen_core_total_scale'] = round(u0 * best['u_target'], 4)
        ex.log('%s: supply levels by predicted minimum power for %s gain %.2f (scan x %.3g calibration): %s -> %s V (core total width x%.2f)' % (
            label, rec['point'], g_req, cal['factor'], ', '.join('%s V %s mW' % (r['vdd'], r.get('p_min_mw')) for r in feas + rest),
            order[0], best['u_target']))
    return rec


PLAN_TIE = 0.03            # supply plan: a level within this (relative) of the best one is a tie with it; cell vdd_plan_tie


def plan_tie(cell):
    """Tie tolerance of the supply plan's level order (plan_order): the cell's `vdd_plan_tie`, else PLAN_TIE with the
    flow option pvt_prior and 0 (the order by the prediction alone, the flow before R1) without it."""
    v = (cell or {}).get('vdd_plan_tie')
    if v is not None:
        try:
            return max(0.0, float(v))
        except (TypeError, ValueError):
            return 0.0
    from . import flowopts
    return PLAN_TIE if flowopts.on(cell, 'pvt_prior') else 0.0


def plan_order(rows, p_accept_mw, v_start, tie=0.0):
    """Order of the supply levels of a plan. Feasible levels (predicted minimum power for the acceptance gain within
    the power acceptance) first, cheapest first; then the others by the predicted gain at the power target. The start
    supply (the PDK nominal of a new design, or the supply the candidate has) stays first when the plan cannot tell it
    from the best level: both feasible and its minimum power within `tie` of the best, or both infeasible and its gain
    at the target within `tie` of the best. A supply is changed for a predicted benefit, and a difference of a percent
    between two levels is not one: the predictions come from two-scan fits whose HB calibration alone is several percent
    (fix1 2026-12-23: with the prior TT TR target the levels of Lim 10 GHz / 5 mW differed by 0.8 %, 0.943 against
    0.951 mW, the plan moved to 0.95 V and the cell lost 1.5 dB of worst-code FoM to the 1.0 V design). Pure: the offline
    replay calls it on recorded levels. Returns (feasible rows, other rows, order, tie record or None)."""
    ok = [r for r in rows if 'error' not in r]
    feas = sorted([r for r in ok if r.get('p_min_mw') is not None and r['p_min_mw'] <= p_accept_mw], key=lambda r: r['p_min_mw'])
    rest = sorted([r for r in ok if r not in feas], key=lambda r: -(r.get('g_gain_at_target') or 0))
    order = [r['vdd'] for r in feas + rest]
    rec = None
    if tie and tie > 0 and order and abs(order[0] - v_start) > 1e-9:
        best = (feas + rest)[0]
        start = next((r for r in ok if abs(r['vdd'] - v_start) < 1e-9), None)
        if start is not None and (start in feas) == (best in feas):
            if best in feas:
                metric, a, b = 'predicted minimum power (mW)', start['p_min_mw'], best['p_min_mw']
                same = a <= b * (1 + tie)
            else:
                metric, a, b = 'predicted gain at the power target', start.get('g_gain_at_target') or 0, best.get('g_gain_at_target') or 0
                same = b > 0 and a >= b * (1 - tie)
            if same:
                order = [start['vdd']] + [v for v in order if v != start['vdd']]
                rec = {'kept': start['vdd'], 'best': best['vdd'], 'metric': metric, 'kept_value': a, 'best_value': b, 'tolerance': tie}
    return feas, rest, order, rec


def _plan_rows(ex, A, P, project, cell, levels, label, u0, top, f0, tr_min, p_target, pvt, g_req, yr, osc_cal, h1, cal=1.0):
    rows = []
    for v in levels:
        row = {'vdd': v}
        rows.append(row)
        pa = copy.deepcopy(project)
        pa['parameters']['vdd'] = v
        if 'core_total_scale' in pa['parameters'] or abs(u0 - 1) > 1e-12:
            pa['parameters']['core_total_scale'] = round(u0, 6)
        pb = copy.deepcopy(pa)
        pb['parameters']['core_total_scale'] = round(2 * u0, 6)
        try:
            lo_a = A._scan(ex, pa, 0, f0 * (1 - tr_min / 2), '%s-v%g-u1-lo' % (label, v))
            hi_a = A._scan(ex, pa, top, f0 * (1 + tr_min / 2), '%s-v%g-u1-hi' % (label, v)) if lo_a else None
            lo_b = A._scan(ex, pb, 0, f0 * (1 - tr_min / 2), '%s-v%g-u2-lo' % (label, v)) if lo_a else None
            if pvt:
                h_a = A._scan(ex, P.condition(pa, h1['corner'], h1['temp_c'], h1['vdd_pct']), 0, f0 * (1 - tr_min / 2),
                              '%s-v%g-u1-H1' % (label, v)) if lo_a else None
                h_b = A._scan(ex, P.condition(pb, h1['corner'], h1['temp_c'], h1['vdd_pct']), 0, f0 * (1 - tr_min / 2),
                              '%s-v%g-u2-H1' % (label, v)) if h_a else None
            else:
                h_a, h_b = lo_a, lo_b
        except A.DesignInvalid as exc:
            row['error'] = str(exc)[:160]
            continue
        row.update(level_row(v, lo_a, hi_a, lo_b, h_a, h_b, cell, top, f0, p_target, g_req, yr, osc_cal, cal))
    return rows


def level_row(v, lo_a, hi_a, lo_b, h_a, h_b, cell, top, f0, p_target, g_req, yr, osc_cal, cal=1.0):
    """One supply level of the plan from its five scans (TT lowest/highest code at u = 1, TT lowest at u = 2, H1-condition
    lowest at u = 1 and 2; without PVT points h_a/h_b are the TT pair). Pure: the offline replay calls it on recorded scans.

    Two predictions: 'state' on the presize state's tank as scanned, and 'resolved' on the tank a
    centered, TR-solved presize would hold (tr_resolve; within RESOLVE_LAM/RESOLVE_B of the state). The row's main fields
    (u_target, the gains at the target, u_min, p_min) are the resolved prediction when it exists, else the state's
    (`prediction`); the early stops read `stop_view`. The scan gain is scaled by the structure's same-design HB/scan ratio
    (scan_hb) everywhere; `cal` (gain_calibration) only enters the calibrated fields that order the levels."""
    m_tt = fit(lo_a, lo_b) if lo_a and lo_b else None
    m_g = fit(h_a, h_b) if h_a and h_b else None
    if m_tt is None or m_g is None:
        return {'error': 'scan gave no usable pair'}
    tr_correction(m_tt, lo_a, hi_a)
    m_g['kc'] = m_tt.get('kc')
    x = osc_inputs(lo_a, hi_a, v, yr, top, osc_cal, m_tt) if yr and hi_a else None
    sh = scan_hb(cell)
    row = {'trusted': bool(m_tt['trusted'] and m_g['trusted']), 'model_tt': _brief(m_tt), 'model_gain': _brief(m_g),
           'calibration': cal, 'scan_hb': sh, 'power_model': 'oscpower Rp(u)' if x is not None else 'DC power ~ width'}
    if not row['trusted']:
        row['reason'] = m_tt['reason'] or m_g['reason']
    state = _predict(m_tt, m_g, x, p_target, g_req, cal, sh)
    # TR-resolved prediction: the stops need the tank whose L the TR target allows; the presize state is rarely that tank
    # (its ranking puts centering, power and a credible start before the TR), so the scans' own breakdown re-solves it
    rs = tr_resolve(lo_a, hi_a, f0, stop_tr_target(cell), h1=h_a) if hi_a else None
    res = None
    if rs is not None and not (1 / RESOLVE_LAM <= rs['lam'] <= RESOLVE_LAM and 1 / RESOLVE_B <= rs['b'] <= RESOLVE_B):
        rs = dict(rs, rejected='outside the re-solve range (L x%.3g, arrays x%.3g; allowed x%.2f-%.2f / x%.2f-%.2f): the '
                               'arrays\' C ratio at that scale is not the scanned one' % (rs['lam'], rs['b'], 1 / RESOLVE_LAM,
                                                                                         RESOLVE_LAM, 1 / RESOLVE_B, RESOLVE_B))
    if rs is not None and 'rejected' not in rs:
        mt, mg = resolved(m_tt, rs['gamma']), resolved(m_g, rs['gamma_h1'])
        xr = None
        if x is not None:
            # Rp and the startup margin of the re-solved tank (u = 1): 1/Rp = gamma G_t + G_d
            k = (m_tt['G_t'] + m_tt['G_d']) / (mt['G_t'] + m_tt['G_d'])
            xr = dict(x, rp_mid_ohm=x['rp_mid_ohm'] * k, m_mid=x['m_mid'] * k, m_lo=x['m_lo'] * k)
        res = _predict(mt, mg, xr, p_target, g_req, cal, sh)
    main = res if res is not None else state
    row.update(main)
    row['prediction'] = 'resolved' if res is not None else 'state'
    row['state'] = state
    if rs is not None:
        row['tr_resolve'] = rs
    if res is not None:
        row['resolved'] = res
    return row


RESOLVE_LAM = 1.5          # the TR re-solve is trusted for L within x1/1.5 .. x1.5 of the scanned state
RESOLVE_B = 2.0            # ... and the arrays within x0.5 .. x2 (beyond, the switch parasitics change the C ratio)


def _predict(m_tt, m_g, x, p_target, g_req, cal, sh):
    """The plan quantities of one model pair: the width of the power target and the gains there (scan x sh; calibrated
    x cal), the minimum width/power for the acceptance (calibrated: orders the levels; scan: the stops)."""
    u_min = width_for(m_g, g_req / (cal or 1.0))   # the scan gain that the calibrated (HB) acceptance needs
    u_min_scan = width_for(m_g, g_req / sh)        # same-design HB/scan only: the early stops use this (gain_stop)
    u_t = _u_target(m_tt, x, p_target)
    gl = gain_limit(m_g)
    return {'power_inputs': None if x is None else dict(x),
            'u_min': None if u_min is None else round(u_min, 4),
            'p_min_mw': None if u_min is None else round(power(m_tt, x, u_min), 4),
            'p_min_scan_mw': None if u_min_scan is None else round(power(m_tt, x, u_min_scan), 4),
            'u_target': round(u_t, 4), 'p_target_mw': round(power(m_tt, x, u_t), 4),
            'g_gain_at_target': round(cal * gain(m_g, u_t), 4), 'g_gain_scan_at_target': round(sh * gain(m_g, u_t), 4),
            'g_tt_at_target': round(sh * gain(m_tt, u_t), 4),
            'g_gain_limit': round(sh * gl, 3) if math.isfinite(gl) else None}


def _u_target(m, x, p_target):
    u_t = width_for_power(m, x, p_target)
    if m.get('kc') is not None:
        while u_t > 0.05 and kappa(m, u_t) > KAPPA_MAX:
            u_t *= 0.95
    return u_t


def stop_tr_target(cell):
    """The TR the early stops' tank is re-solved for: the presize TR target less the scan offset, at least 0.8 x TR_min
    (the definition of a TR-solved presize state, autosize.presize_state_solved)."""
    from . import autosize as A
    return max(0.8 * float(cell.get('tr_min', 0.30)), A.presize_tr_target(cell) - float(cell.get('tr_scan_offset', 0.0)))


def _brief(m):
    return {k: (round(v, 6) if isinstance(v, float) else v) for k, v in m.items()
            if k in ('source', 'gm1', 'G_t', 'G_d', 'phi', 'phi_single_scan', 'kc', 'beta', 'gm_linearity_err', 'g_ref', 'g_2',
                     'trusted', 'reason', 'tr_note')}


def stop_basis(plan, state_ok):
    """Which prediction the early stops may use (docs/RULES.md Stopping rule): 'resolved' when every modelled level has
    the TR-resolved prediction (tr_resolve), else 'state' when the presize state itself is centered and TR-solved,
    else None (no stop)."""
    ok = [r for r in (plan or {}).get('levels') or [] if 'error' not in r]
    if ok and all(isinstance(r.get('resolved'), dict) for r in ok):
        return 'resolved'
    return 'state' if state_ok else None


def _view(r, basis):
    """The stop quantities of one plan level: the TR-resolved ones (basis 'resolved') or the presize state's."""
    if basis == 'resolved':
        x = r['resolved']
        return {'g': x.get('g_gain_scan_at_target') or 0.0, 'p_min': x.get('p_min_scan_mw'), 'u_target': x.get('u_target'),
                'g_limit': x.get('g_gain_limit')}
    r = r.get('state') or r
    g = r.get('g_gain_scan_at_target')
    return {'g': g if g is not None else (r.get('g_gain_at_target') or 0.0), 'p_min': r.get('p_min_scan_mw', r.get('p_min_mw')),
            'u_target': r.get('u_target'), 'g_limit': r.get('g_gain_limit')}


def gain_stop(plan, cell, state_ok):
    """Early gain stop (docs/RULES.md Stopping rule): every level's model trusted, a stop basis (stop_basis: the TR-resolved
    prediction of every level, else a centered TR-solved presize state) and the best predicted acceptance-point gain at
    the power target x INFEASIBLE_GAIN_RATIO still below the acceptance (cell infeasible_gain_ratio; 0 disables).
    Returns the decision record or None."""
    k = cell.get('infeasible_gain_ratio', INFEASIBLE_GAIN_RATIO)
    try:
        k = float(k) if k is not None else 0.0
    except (TypeError, ValueError):
        k = 0.0
    if k <= 0 or not plan or not plan.get('trusted'):
        return None
    basis = stop_basis(plan, state_ok)
    if basis is None:
        return None
    ok = [r for r in plan['levels'] if 'error' not in r]
    if not ok or len(ok) < len(plan['levels']):
        return None
    # the stops use the uncalibrated scan gain (a calibrated stop could stop designs that later pass; the TR-raise
    # factor only orders the levels)
    best = max(ok, key=lambda r: _view(r, basis)['g'])
    g = _view(best, basis)['g']
    if g * k >= plan['gain_required']:
        return power_stop(plan, cell, basis)
    return {'verdict': 'infeasible', 'kind': 'gain', 'needs': needs(dict(plan, stop_basis=basis), cell), 'threshold': k, 'gain_required': plan['gain_required'],
            'point': plan['point'], 'g_best_pred': g, 'vdd_best': best['vdd'], 'p_cap_mw': float(cell['p_cap_mw']),
            'stop_basis': basis, 'ratio': round(plan['gain_required'] / g, 3) if g > 0 else None, 'per_supply': [
                dict({k2: r.get(k2) for k2 in ('vdd', 'g_gain_at_target', 'g_gain_scan_at_target', 'g_gain_limit', 'u_target',
                                               'p_target_mw', 'p_min_mw')}, stop=_view(r, basis)) for r in ok],
            'calibration': plan.get('calibration'),
            'basis': 'unified gain model (two tank scans per supply at TT and at %s), best predicted gain at the power target '
                     '(%s, uncalibrated scan gain) x %g below %g' % (
                         plan['point'], 'TR-resolved tank' if basis == 'resolved' else 'TR-solved presize state', k,
                         plan['gain_required'])}


def power_stop(plan, cell, basis='state'):
    """Power stop from the supply plan (docs/RULES.md Stopping rule): with VDD a design variable
    the presize estimated only the levels above the start, while the plan models every level (lower VDD + wider core is
    the cheaper side for self-biased cores). Every level trusted and modelled, and the smallest predicted minimum power
    for the uncalibrated acceptance gain >= cell infeasible_power_ratio (2) x the cap -- a level whose acceptance width
    is out of the model's reach counts as infinite -- stops the cell (kind 'power'). Called by gain_stop under the same
    preconditions (plan trusted, a stop basis)."""
    from .autosize import INFEASIBLE_POWER_RATIO
    k = cell.get('infeasible_power_ratio', INFEASIBLE_POWER_RATIO)
    try:
        k = float(k) if k is not None else 0.0
    except (TypeError, ValueError):
        k = 0.0
    ok = [r for r in plan['levels'] if 'error' not in r]
    if k <= 0 or not ok:
        return None
    cap = float(cell['p_cap_mw'])
    def pmin(r):
        v = _view(r, basis)['p_min']
        return v if v is not None else float('inf')
    pm = [(pmin(r), r) for r in ok]
    p_best, best = min(pm, key=lambda t: t[0])
    if not math.isfinite(p_best) or p_best < k * cap:
        return None                      # all unreachable is the gain stop's case (its test already passed)
    return {'verdict': 'infeasible', 'kind': 'power', 'needs': needs(dict(plan, stop_basis=basis), cell), 'threshold': k, 'p_cap_mw': cap, 'ratio': round(p_best / cap, 3),
            'p_min_accept_mw': p_best, 'vdd_best': best['vdd'], 'point': plan['point'], 'gain_required': plan['gain_required'],
            'calibration': plan.get('calibration'), 'stop_basis': basis,
            'per_supply': [dict({k2: r.get(k2) for k2 in ('vdd', 'u_min', 'p_min_mw', 'p_min_scan_mw', 'g_gain_at_target')},
                                stop=_view(r, basis)) for r in ok],
            'basis': 'supply plan: smallest predicted minimum power for the %s acceptance over every design level (%s) >= %g x '
                     'the cap' % (plan['point'], 'TR-resolved tank' if basis == 'resolved' else
                                                       'TR-solved presize state', k)}


def measured_h1(e, rinfo):
    """The best H1 loop gain measured on a candidate and its gain recovery (input, every verified probe, the tail stage),
    whatever the band: every numeric 'gain_h1' in the candidate's PVT record and the recovery record."""
    vals = []

    def walk(o, depth=0):
        if depth > 8:
            return
        if isinstance(o, dict):
            for k, v in o.items():
                if k == 'gain_h1' and isinstance(v, (int, float)) and v > 0:
                    vals.append(float(v))
                elif isinstance(v, (dict, list)):
                    walk(v, depth + 1)
        elif isinstance(o, list):
            for v in o:
                walk(v, depth + 1)
    walk((e or {}).get('pvt'))
    walk(rinfo)
    return max(vals) if vals else None


def measured_stop(plan, cell, vdd, g_measured, k=INFEASIBLE_MEASURED_RATIO):
    """Measured gain stop (docs/RULES.md Stopping rule): the measured best H1 g at supply vdd is
    carried to every plan level by the plan's own predicted gain ratio (the stop view of stop_basis); the best of them
    x k below the acceptance stops the cell. None without a measurement, a plan row at vdd or a stop basis."""
    basis = plan.get('stop_basis')
    ok = [r for r in plan.get('levels') or [] if 'error' not in r]
    if not g_measured or not basis or not ok or len(ok) < len(plan['levels']):
        return None
    here = next((r for r in ok if abs(float(r['vdd']) - float(vdd)) < 1e-6), None)
    if here is None or _view(here, basis)['g'] <= 0:
        return None
    gh = _view(here, basis)['g']
    best = max(ok, key=lambda r: _view(r, basis)['g'])
    ratio = max(1.0, _view(best, basis)['g'] / gh)
    pred = g_measured * ratio
    req = float(plan.get('gain_required') or 2.5)
    if pred * k >= req:
        return None
    cap = float(cell['p_cap_mw'])
    out = {'verdict': 'infeasible', 'kind': 'gain_measured', 'threshold': k, 'gain_required': req, 'point': plan.get('point'),
           'g_measured': round(g_measured, 4), 'vdd_measured': vdd, 'level_ratio': round(ratio, 4), 'g_pred_best': round(pred, 4),
           'vdd_best': best['vdd'], 'p_cap_mw': cap, 'stop_basis': basis, 'g_best_pred': round(pred, 4),
           'ratio': round(req / pred, 3) if pred > 0 else None,
           'basis': 'best measured H1 loop gain after the gain recovery (HB, PVT point) %.3g at %s V x the plan ratio of the best '
                    'level %.3g x %g below %g' % (g_measured, vdd, ratio, k, req)}
    out['needs'] = needs(plan, cell, g_measured / gh)
    return out


U_DOMAIN_MIN = 0.25        # needs: the width model is trusted down to u = 1/4 of the scanned pair (u = 1, 2)
CALIBRATION_TRUST = 3.0    # needs: a measured / predicted gain beyond x1/3..x3 means the model does not describe the design


def level_model(r, basis, which='gain'):
    """The gain model of one plan level as the stops read it (state, or the TR-resolved tank: G_t x gamma); None when
    the record has no model (old plan)."""
    m = r.get('model_gain' if which == 'gain' else 'model_tt')
    if not isinstance(m, dict) or not all(isinstance(m.get(k), (int, float)) for k in ('gm1', 'G_t', 'G_d')):
        return None
    m = dict(m)
    rs = r.get('tr_resolve')
    if basis == 'resolved' and isinstance(r.get('resolved'), dict) and isinstance(rs, dict) and 'rejected' not in rs:
        m = resolved(m, rs['gamma_h1' if which == 'gain' else 'gamma'])
    return m


def model_domain(m):
    """Widths u where the width model is trusted: the L re-solve that holds the TR stays within x1/KAPPA_MAX..KAPPA_MAX
    (kappa = 1 + kc (u - 1); below u = 1 a kc > 0 shrinks the tank C towards zero: kappa < 0 at the
    design width gives a meaningless predicted gain) and u in [U_DOMAIN_MIN, U_MAX]."""
    kc = m.get('kc')
    lo, hi = U_DOMAIN_MIN, U_MAX
    if kc is None:
        hi = 1.0                                  # TR not holdable: only the scanned width and below
    elif kc > 0:
        lo = max(lo, 1.0 - (1.0 - 1.0 / KAPPA_MAX) / kc)
        hi = min(hi, 1.0 + (KAPPA_MAX - 1.0) / kc)
    return lo, hi


def _width_in_domain(m, target):
    """(u, where): the smallest width in the model domain with gain >= target ('ok'), the domain's lower edge when the
    gain there already reaches it ('at_most'), or (None, 'beyond') when the domain's upper edge does not."""
    lo, hi = model_domain(m)
    if lo >= hi:
        return None, 'beyond'
    if gain(m, lo) >= target:
        return lo, 'at_most'
    for i in range(1, 401):
        u = lo + (hi - lo) * i / 400.0
        if gain(m, u) >= target:
            return u, 'ok'
    return None, 'beyond'


def _level_power(r, basis, u):
    """Predicted band-center power of a plan level at width u: the oscillating-power model of the level when the record
    keeps its inputs (power_inputs), else power ~ width through the level's own target point (u_target, p_target_mw)."""
    view = (r.get('resolved') if basis == 'resolved' and isinstance(r.get('resolved'), dict) else r.get('state')) or r
    x = view.get('power_inputs') if isinstance(view, dict) else None
    if x is None and basis != 'resolved':
        x = r.get('power_inputs')
    if isinstance(x, dict):
        try:
            from . import oscpower
            return oscpower.predict(x, u)[0], 'oscpower'
        except Exception:  # noqa: BLE001 - fall back to the proportional estimate
            pass
    ut, pt = view.get('u_target'), view.get('p_target_mw')
    if not (isinstance(ut, (int, float)) and ut > 0 and isinstance(pt, (int, float)) and pt > 0):
        return None, None
    # a record without the inputs: a power law through the level's two predicted points, the power
    # target (u_target) and the plan's acceptance width (p_min_scan at the unbounded width_for), else ~ width
    m = level_model(r, basis)
    us = width_for(m, float(r.get('gain_required') or 2.5) / float(r.get('scan_hb') or SCAN_HB_RATIO)) if m else None
    ps = view.get('p_min_scan_mw')
    if us and isinstance(ps, (int, float)) and ps > 0 and abs(math.log(us / ut)) > 0.05:
        b = math.log(ps / pt) / math.log(us / ut)
        if 0.5 <= b <= 3.0:
            return pt * (u / ut) ** b, 'power law p ~ u^%.2f through the level target and the plan acceptance width (record without power inputs)' % b
    return pt * u / ut, 'proportional to the width through the level target (record without power inputs)'


def calibration_at(plan, cell, vdd, u, g_measured):
    """Measured / predicted acceptance gain at the measured design (supply vdd, relative core width u of the plan's
    u_ref): the plan level's model at that width (x the same-design HB/scan ratio). {'scale', 'predicted', 'u', 'vdd',
    'domain', 'trusted', 'reason'}; None without a level at vdd or a model."""
    basis = plan.get('stop_basis') or 'state'
    here = next((r for r in plan.get('levels') or [] if 'error' not in r and vdd is not None
                 and abs(float(r['vdd']) - float(vdd)) < 1e-6), None)
    m = level_model(here, basis) if here else None
    if m is None or not g_measured or not u:
        return None
    sh = float(here.get('scan_hb') or scan_hb(cell))
    pred = sh * gain(m, float(u))
    lo, hi = model_domain(m)
    out = {'vdd': vdd, 'u': round(float(u), 4), 'predicted': round(pred, 4), 'measured': round(float(g_measured), 4),
           'scale': round(float(g_measured) / pred, 4) if pred > 0 else None, 'domain': [round(lo, 4), round(hi, 4)]}
    reasons = []
    if not lo <= float(u) <= hi:
        reasons.append('the design width u=%.3g at %s V is outside the model domain %.3g-%.3g (L re-solve within x%.2g-%.2g,'
                       ' u >= %.2g)' % (float(u), vdd, lo, hi, 1 / KAPPA_MAX, KAPPA_MAX, U_DOMAIN_MIN))
    if out['scale'] is None or not 1 / CALIBRATION_TRUST <= out['scale'] <= CALIBRATION_TRUST:
        reasons.append('measured / predicted gain %s is outside x1/%g-%g: the model does not describe this design'
                       % (out['scale'], CALIBRATION_TRUST, CALIBRATION_TRUST))
    out['trusted'] = not reasons
    out['reason'] = '; '.join(reasons) or None
    return out


def needs(plan, cell, scale=1.0, calibration=None):
    """What the acceptance would need (docs/RULES.md Stopping rule, "infeasible = list the conditions"):
    per plan level the predicted minimum band-center power for the acceptance gain (uncalibrated scan x the same-design
    ratio, times `scale` = measured / predicted gain when a measurement exists: the width the model needs for
    acceptance / scale, its power) and the gain saturation; the cheapest level and its ratio to the cap. Only within the
    model domain: a level whose acceptance lies beyond it has no number, one that reaches it at
    the domain's lower edge gives an upper bound ('at_most'); an untrusted `calibration` (calibration_at) gives no
    number at all ("model extrapolation not trusted")."""
    basis = plan.get('stop_basis') or 'state'
    req = float(plan.get('gain_required') or 2.5)
    cap = float(cell['p_cap_mw'])
    scale = float(scale) if scale else 1.0
    per = []
    for r in plan.get('levels') or []:
        if 'error' in r:
            continue
        v = _view(r, basis)
        m = level_model(r, basis)
        r = dict(r, gain_required=req)
        row = {'vdd': r['vdd'], 'p_min_accept_mw': v.get('p_min'), 'g_limit': v.get('g_limit'), 'g_at_cap': v.get('g')}
        if m is not None:
            sh = float(r.get('scan_hb') or scan_hb(cell))
            u, where = _width_in_domain(m, req / (sh * scale))
            lo, hi = model_domain(m)
            p, how = _level_power(r, basis, u) if u is not None else (None, None)
            row.update(p_min_accept_mw=None if p is None else round(p, 4), u_accept=None if u is None else round(u, 4),
                       where=where, domain=[round(lo, 4), round(hi, 4)], power_model=how)
            if scale != 1.0 and v.get('g') is not None:
                row['g_at_cap'] = round(v['g'] * scale, 4)
        per.append(row)
    out = {'acceptance': '%s loop gain >= %g' % (plan.get('point') or 'H1', req), 'p_cap_mw': cap, 'per_supply': per,
           'measured_over_predicted': round(scale, 4) if scale else None}
    if calibration is not None:
        out['calibration'] = calibration
    if calibration is not None and not calibration.get('trusted'):
        for x in per:
            x['p_min_accept_mw'] = None
        out['trusted'] = False
        out['note'] = 'model extrapolation not trusted: %s' % calibration.get('reason')
        return out
    finite = [x for x in per if isinstance(x['p_min_accept_mw'], (int, float))]
    best = min(finite, key=lambda x: x['p_min_accept_mw']) if finite else None
    if best:
        out.update(p_min_mw=best['p_min_accept_mw'], vdd_v=best['vdd'], p_ratio=round(best['p_min_accept_mw'] / cap, 3))
        if best.get('where') == 'at_most':
            out['bound'] = 'at_most'
            out['note'] = ('the acceptance is already reached at the lower edge of the model domain (u %s): at most this power'
                           % best.get('u_accept'))
        elif scale < 1:
            out['note'] = ('the model scaled by the measured gain (%.0f %% of the prediction)' % (100 * scale))
    elif any(x.get('where') == 'beyond' for x in per):
        out['note'] = ('no level reaches the acceptance within the model domain (L re-solve x%.2g-%.2g, u %.2g-%.2g): '
                       'beyond it the model extrapolation is not trusted' % (1 / KAPPA_MAX, KAPPA_MAX, U_DOMAIN_MIN, U_MAX))
    else:
        out['note'] = 'no level reaches the acceptance within the model width range (gain saturates: Rp/structure, not power)'
    return out


# ------------------------------------------------------------------------------------------------ knob registry
class Knob:
    """One gain-recovery move. kind: 'bias' (operating point: vdc, VDD of a
    self-biased core, a tail-resistor code), 'width' (total core width at the same bias) or 'rp' (tank Rp: L, Q, bank
    switches, TR margin). values(ctx) -> the values to screen; apply(trial, pcell, value, ctx) -> None or a skip reason
    (mutates the trial project and the screen cell); predict(ctx, value) -> {'gain': ..., 'p_mw': ...} or None (screened
    by the tank scan only); applicable(ctx) -> None or the reason it does not apply; cost: what the move spends."""

    def __init__(self, name, kind, param, values, apply, cost='', predict=None, applicable=None, note='', mode='screen',
                 descriptor=None):
        assert kind in ('bias', 'width', 'rp'), kind
        assert mode in ('screen', 'stage'), mode
        self.name, self.kind, self.param = name, kind, param
        self._values, self._apply, self.cost = values, apply, cost
        self._predict, self._applicable, self.note = predict, applicable, note
        # 'screen': screened by the tank scan, the best verified by HB (autosize._recover_probes); 'stage': a measured
        # stage of its own after the screened probes (the tail code: per-main-code H1 measurements, autosize._tail_stage)
        self.mode = mode
        self.descriptor = descriptor or {}

    def values(self, ctx):
        v = self._values(ctx) if callable(self._values) else self._values
        return list(v or [])

    def applicable(self, ctx):
        return self._applicable(ctx) if self._applicable else None

    def apply(self, trial, pcell, value, ctx):
        return self._apply(trial, pcell, value, ctx)

    def predict(self, ctx, value):
        try:
            return self._predict(ctx, value) if self._predict else None
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            return None

    def describe(self):
        return {'name': self.name, 'kind': self.kind, 'param': self.param, 'cost': self.cost, 'note': self.note,
                'predicts': self._predict is not None, 'mode': self.mode}


REGISTRY = []


def register(knob, before=None):
    """Add a knob (replacing one of the same name); `before` = name of the knob it is screened ahead of."""
    global REGISTRY
    REGISTRY = [k for k in REGISTRY if k.name != knob.name]
    idx = next((i for i, k in enumerate(REGISTRY) if k.name == before), len(REGISTRY)) if before else len(REGISTRY)
    REGISTRY.insert(idx, knob)
    return knob


def knobs(ctx):
    """The registered knobs plus the structure's recipe knobs (first), as (knob, values, reason-not-applicable)."""
    out = []
    for g in (ctx.get('rec') or {}).get('gain_knobs', []):
        out.append((_recipe_knob(g), list(g.get('factors') or []), None))
    for k in REGISTRY:
        why = k.applicable(ctx)
        out.append((k, [] if why else k.values(ctx), why))
    return out


def _recipe_knob(g):
    def apply(trial, pcell, factor, ctx):
        p = g['param']
        trial['parameters'][p] = round(float(trial['parameters'].get(p, 1.0)) * factor, 6)
        import json
        sig = json.dumps([trial['parameters'], trial['registers'], trial.get('overrides', {})], sort_keys=True)
        if sig in ctx['seen'] or abs(factor - 1.0) < 1e-9:
            return 'duplicate parameters'
        ctx['seen'].add(sig)
        return None
    return Knob('recipe:' + g['param'], g.get('kind') if g.get('kind') in ('bias', 'width', 'rp') else 'rp', g['param'],
                list(g.get('factors') or []), apply, cost=g.get('cost', 'structure knob (recipe)'), note=g.get('note', ''))


# built-in knobs ------------------------------------------------------------------------------------------------
def _bias(ctx):
    """The bias strategy of the design (vco_studio/autodesign/strategies.py): which gain knobs it offers."""
    from . import strategies
    return strategies.bias(ctx['project'])


def _apply_width(trial, pcell, factor, ctx):
    p = trial['parameters']
    p['core_total_scale'] = round(float(p.get('core_total_scale', 1.0)) * factor, 6)
    return None


def _predict_width(ctx, factor):
    m = ctx.get('model')
    if not m:
        return None
    return {'gain_same_bias': round(gain(m, factor), 4), 'gain_limit': round(gain_limit(m), 3) if math.isfinite(gain_limit(m)) else None}


def _width_applicable(ctx):
    if ctx.get('legacy'):
        return 'gain model off (cell gain_unified=false)'
    if not _bias(ctx).width_knob:
        return 'self-biased core: gm/Id is set by VDD and the width by the power (the bias knob moves both)'
    return None


def _apply_bias_vdd(trial, pcell, v, ctx):
    plan = ctx.get('plan') or {}
    row = next((r for r in plan.get('levels') or [] if r.get('vdd') == v), None)
    trial['parameters']['vdd'] = v
    if row and row.get('u_target'):
        trial['parameters']['core_total_scale'] = round(float(plan.get('u_ref', 1.0)) * row['u_target'], 6)
    return None


def _bias_vdd_values(ctx):
    plan = ctx.get('plan') or {}
    cur = float(ctx['project']['parameters']['vdd'])
    return [v for v in plan.get('order') or [] if abs(v - cur) > 1e-6][:1]


def _bias_vdd_applicable(ctx):
    if ctx.get('legacy'):
        return 'gain model off (cell gain_unified=false)'
    if not _bias(ctx).supply_knob:
        return 'bias-voltage core: the bias is VDC (steered to the power by every shape)'
    if not vdd_free(ctx.get('cell')):
        return 'VDD fixed by the spec'
    if not (ctx.get('plan') or {}).get('order'):
        return 'no supply plan'
    return None


def _predict_bias_vdd(ctx, v):
    row = next((r for r in (ctx.get('plan') or {}).get('levels') or [] if r.get('vdd') == v), None)
    return None if not row else {'gain': row.get('g_gain_at_target'), 'p_mw': row.get('p_target_mw'), 'u': row.get('u_target')}


def _apply_tr_margin(trial, pcell, factor, ctx):
    pcell['tr_target_factor'] = factor
    return None


def _apply_bank_ratio(trial, pcell, factor, ctx):
    from . import autosize as A
    before = A._bank_switch_total(trial)
    trial['parameters']['bank_switch_scale'] = round(float(trial['parameters'].get('bank_switch_scale', 1.0)) * factor, 6)
    after = A._bank_switch_total(trial)
    if before is not None and after is not None and abs(after - before) <= 1e-6 * max(before, 1e-9):
        return 'bank switch already at the PDK minimum device (%.3g um)' % before
    ctx['attempt']['switch_w_total_um'] = [before, after]
    pcell['tr_target_factor'] = 1.03
    return None


def _apply_aux_q(trial, pcell, factor, ctx):
    from . import autosize as A
    if not A._aux_loads_tank(trial):
        return 'no aux bank on the differential tank'
    before = A._bank_switch_total(trial, 'aux')
    trial['parameters']['aux_switch_scale'] = round(float(trial['parameters'].get('aux_switch_scale', 1.0)) * factor, 6)
    after = A._bank_switch_total(trial, 'aux')
    if before is not None and after is not None and abs(after - before) <= 1e-6 * max(before, 1e-9):
        return 'aux switch at a PDK limit (%.3g um)' % before
    ctx['attempt']['aux_switch_w_total_um'] = [before, after]
    pcell['tr_target_factor'] = 1.03
    return None


def _apply_l(trial, pcell, factor, ctx):
    from . import autosize as A
    applied = A._scale_param_legal(trial, 'bank_cap_scale', 1 / factor, also=('aux_cap_scale',))
    if abs(applied - 1) < 0.02:
        regs = trial['registers']['main']
        if regs['bits'] <= 3:
            return 'bank at the PDK minimum with 3 bits: L cannot rise at the same f0'
        regs['bits'] -= 1
        regs['value'] = 2 ** (regs['bits'] - 1)
        ctx['attempt']['main_bits'] = regs['bits']
        applied = 1 / factor
    trial['parameters']['L_scale'] = round(float(trial['parameters']['L_scale']) / applied, 6)
    pcell['presize_hold_L'] = True
    return None


def _predict_l(ctx, factor):
    m = ctx.get('model')
    if not m:
        return None
    # L x f at the same f0: the tank conductance ~ 1/L (Q held), the core loading unchanged
    return {'gain': round(m['gm1'] / (m['G_t'] / factor + m['G_d']), 4)}


def _builtin():
    from . import autosize as A
    register(Knob('width', 'width', 'core_total_scale', [1.6], _apply_width, predict=_predict_width,
                  applicable=_width_applicable, cost='core C (TR, L re-solved) and core loading G_d; power held by the shape',
                  note='general: total core width x1.6 with the multiplier m at the same center power (bias re-steered: '
                       'higher gm/Id); the gain saturates at gm1/G_d'))
    register(Knob('bias:vdd', 'bias', 'vdd', _bias_vdd_values, _apply_bias_vdd, predict=_predict_bias_vdd,
                  applicable=_bias_vdd_applicable, cost='supply level; the width follows the power (m)',
                  note='self-biased core with VDD as a design variable: the next supply level of the supply plan with the '
                       'total width (m) of its power target'))
    register(Knob('tr_margin', 'rp', 'tr_target_factor', [1.03], _apply_tr_margin, cost='TR margin',
                  note='general: tank scan for TR = 1.03 x TR_min (scan-to-HB TR offset corrected), the TR margin goes to L'))
    register(Knob('bank_ratio', 'rp', 'bank_switch_scale', list(A.GAIN_PROBE_BANK_RATIO), _apply_bank_ratio,
                  cost='on-code bank Q',
                  note='general: narrower bank switches per capacitance (higher C ratio, lower on-code Q), tank scan '
                       're-solved for TR = 1.03 x TR_min; skipped when the switch is already the PDK minimum device'))
    register(Knob('aux_q', 'rp', 'aux_switch_scale', list(A.GAIN_PROBE_AUX_Q), _apply_aux_q, cost='aux C ratio',
                  note='general, only where the aux bank loads the differential tank (Lim, Murphy): wider aux switches '
                       'per capacitance, tank scan at TR = 1.03 x TR_min'))
    register(Knob('L', 'rp', 'L_scale', list(A.GAIN_PROBE_L), _apply_l, predict=_predict_l, cost='TR, center tolerance',
                  note='general: L up at the same f0, bank down by the same factor (Rp = Q*w*L)'))
    register(tail_knob())


_BUILT = False


def ensure_builtin():
    global _BUILT
    if not _BUILT:
        _BUILT = True
        _builtin()


# ------------------------------------------------------------------------------------------------ external descriptors
DESCRIPTOR_KINDS = {'per_main_code': 'bias', 'bias': 'bias', 'width': 'width', 'rp': 'rp'}


def from_descriptor(desc, apply=None, values=None, applicable=None, mode='screen'):
    """A registry Knob from an external knob descriptor (e.g. tailsel.knob(): {'name', 'kind': 'per_main_code',
    'range': [0, 7], 'requires': 'project.tail_r', 'fit', 'predict', 'select', 'apply', ...}). A per-main-code control is a
    bias knob (it sets the core current); its values default to the descriptor range; it applies only to a project that
    carries the required key unless `applicable(ctx)` is given. `apply(trial, pcell, value, ctx)` is the setup
    (default: the descriptor's own 'apply' is a table writer, so a single value becomes a one-code table {main: value}
    for every evaluated main code). `mode` 'stage' marks a knob run as its own measured stage (tail_knob)."""
    lo, hi = (desc.get('range') or [0, 0])[:2]
    req = str(desc.get('requires') or '')
    key = req.split('.', 1)[1] if req.startswith('project.') else None

    def default_applicable(ctx):
        if key and not (ctx.get('project') or {}).get(key):
            return 'needs %s' % req
        return None

    def default_apply(trial, pcell, value, ctx):
        writer = desc.get('apply')
        if writer is None:
            return 'descriptor without apply'
        regs = (trial.get('registers') or {}).get('main') or {}
        top = 2 ** int(regs.get('bits', 4)) - 1
        writer(trial, {str(c): int(value) for c in (0, (top + 1) // 2, top)})
        return None

    return Knob(desc['name'], DESCRIPTOR_KINDS.get(desc.get('kind'), 'bias'), desc['name'],
                values if values is not None else list(range(int(lo), int(hi) + 1)), apply or default_apply,
                cost=desc.get('effect', ''), applicable=applicable or default_applicable, mode=mode, descriptor=desc,
                note='external descriptor (%s); measure: %s; pvt: %s' % (desc.get('kind'), desc.get('measure'), desc.get('pvt')))


# ------------------------------------------------------------------------------------------------ tail-resistor code
# The tail-code knob (docs/RULES.md "Tail resistor array", docs/METHODS.md): registered from
# tailsel.knob(); it applies to a structure whose topology declares an attachment (electrical.tail_r, not refused)
# when the cell lets it (cell option tail_r, default on) and the PVT design points are on (the table is chosen from the
# H1 loop gain per main code). Applying it writes the project's opt-in key tail_r (absent = the old circuit). It is a
# 'stage' knob: autosize._tail_stage measures and selects it after the screened probes, on the best verified design
# (or a wider realization of it), and its verified result is ranked with the other verified probes.
TAIL_KNOB = 'tail_r.table'


def _tail_applicable(ctx):
    from ..kernel import tailres
    from . import tailsel, pvtdesign
    p = ctx.get('project') or {}
    if ctx.get('legacy'):
        return 'gain model off (cell gain_unified=false)'
    sides_, why = tailres.attachment(p.get('family'), p.get('variant'))
    if sides_ is None:
        return 'no tail-resistor attachment (%s)' % why
    if not tailsel.enabled(ctx.get('cell')):
        return 'cell option tail_r off'
    if not tailsel.auto_stage(p.get('family'), p.get('variant')):
        return 'the structure offers the tail array as a designer option only (design_recipe.tail_r.auto_stage false)'
    if not pvtdesign.enabled(ctx.get('cell')):
        return 'the table is chosen from the H1 loop gain per main code: needs the PVT design points'
    return None


def _tail_apply(trial, pcell, value, ctx):
    """Write the array into the trial project (the opt-in key tail_r): value = a table {main: tail} or one tail code
    for every main code; ctx['tail_cfg'] carries the LSB (and style)."""
    from ..kernel import tailres
    from . import tailsel
    cfg = dict(ctx.get('tail_cfg') or {})
    if not cfg.get('r_lsb_ohm'):
        return 'no tail LSB chosen'
    tr = {k: v for k, v in cfg.items() if k in ('r_lsb_ohm', 'r_lsb_ohm_p', 'style', 'ron_frac', 'link_c_f', 'switch_w_um', 'resistor')}
    trial['tail_r'] = tr
    if isinstance(value, dict):
        tailsel.apply_table(trial, value)
    else:
        trial['tail_r'] = dict(tr, code=int(value))
        tailres.config(trial)
    return None


def tail_knob():
    from . import tailsel
    return from_descriptor(tailsel.knob(), apply=_tail_apply, values=list(tailsel.MEASURE_TAILS),
                           applicable=_tail_applicable, mode='stage')
