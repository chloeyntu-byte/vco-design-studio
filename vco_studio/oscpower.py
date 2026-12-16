"""Oscillating-power model of self-biased CMOS cores: predicts the HB (oscillating) supply power of a design from its
tank scan (DC power, startup margin, Rp, terminal gm) so that the presize sizes the core for the delivered power instead
of the DC power (docs/METHODS.md).

Physics. A tail-less CMOS pair draws more current once it oscillates. Two limits:
  current-limited (strong/moderate inversion, soft start):  P_cl   = P_dc * (1 + beta * (1 - 1/m))
  supply-limited (the swing reaches the rails):             P_rail = y_rail * VDD^2 / Rp
with m the small-signal startup margin and Rp the differential tank resistance (both at the band-center code). beta grows
towards weak inversion, where the exponential I-V makes the start hard: once the core starts, the swing goes to the
rails, so the oscillating power is set by the tank (P_rail, independent of the core width). The inversion level comes
from the scan: r = (gm/I_D per side) * n*U_T (1 = weak inversion). The two limits are joined by a smooth minimum.

Calibration. The growth law beta = beta0 / (1 - r)^beta_p and the smoothing exponent are empirical: they have to be
fitted by the user on their own PDK (HB oscillating power against the DC tank scan of the same designs) and stated in
the binding (docs/BINDINGS.md "Calibration")::

    "calibration": {"osc_power": {"beta0": ..., "beta_p": ..., "smooth": ..., "beta_scale": 1.0, "conflict_tol": 0.1}}

Without that section the model is off (`calibration` returns None): the presize steers on the DC power of the scan and
the HB measurement decides, as for a structure without a rail coefficient. Per structure only the rail coefficient
y_rail differs (pack design_recipe.osc_power.y_rail).
"""
from __future__ import annotations

import math

N_UT = 1.3 * 0.025852          # n * kT/q at 27 C (V): weak-inversion gm/I_D = 1/(n U_T)
R_MAX = 0.995                  # inversion indicator clamp (r >= 1 is weak inversion)
M_START = 1.0                  # lowest-code margin at which the core starts (small signal)
M_ACCEPT = 1.5                 # lowest-code margin of an acceptable design (loop gain gm*Z21 3, docs/RULES.md)
M_HARD_MAX = 2.5               # supply-limited core: wider than this margin only adds device C, not power or gain
HARD_ELASTICITY = 0.3          # d ln P / d ln W below this: the power does not follow the core width (supply-limited)
CONFLICT_TOL = 0.10            # tolerance before a power/startup conflict is called: a method parameter, set by the user
                               # calibration (calibration.osc_power.conflict_tol)
CAL_KEYS = ('beta0', 'beta_p', 'smooth')   # required fit constants of calibration.osc_power
HINT = ('oscillating-power model off: the binding has no calibration.osc_power {beta0, beta_p, smooth} '
        '(fit them on your PDK, docs/BINDINGS.md "Calibration"); the presize steers on the scan DC power')


def calibration(binding):
    """The binding's oscillating-power fit {beta0, beta_p, smooth, beta_scale, conflict_tol}, None when the binding
    states no complete calibration.osc_power (then the model is off). beta_scale (default 1) is the PDK hardness of the
    current-limited growth; a legacy top-level binding osc_power.beta_scale is still read."""
    b = binding or {}
    sec = ((b.get('calibration') or {}).get('osc_power')) or {}
    try:
        cal = {k: float(sec[k]) for k in CAL_KEYS}
    except (KeyError, TypeError, ValueError):
        return None
    if not (cal['smooth'] > 0 and cal['beta0'] >= 0):
        return None
    try:
        cal['beta_scale'] = float(sec.get('beta_scale') or (b.get('osc_power') or {}).get('beta_scale') or 1.0)
    except (TypeError, ValueError):
        cal['beta_scale'] = 1.0
    try:
        cal['conflict_tol'] = float(sec.get('conflict_tol', CONFLICT_TOL))
    except (TypeError, ValueError):
        cal['conflict_tol'] = CONFLICT_TOL
    return cal


def y_rail(recipe):
    """The structure's rail coefficient (design_recipe.osc_power.y_rail), None if the model does not apply."""
    op = (recipe or {}).get('osc_power') or {}
    v = op.get('y_rail')
    return float(v) if v else None


def _geo(a, b, t):
    return math.exp((1 - t) * math.log(a) + t * math.log(b))


def inversion(gm_s, p_dc_mw, vdd):
    """r = (gm/I_D per side) * n U_T from the scan (terminal gm of one side, total DC current): ~1 weak inversion."""
    return 2.0 * float(gm_s) * float(vdd) / (float(p_dc_mw) * 1e-3) * N_UT


def point(p_dc_mw, m_mid, rp_mid_ohm, vdd, r, yr, cal):
    """Oscillating power (mW) and its two limits for one design point (cal: calibration())."""
    if not cal:
        raise ValueError(HINT)
    beta = float(cal.get('beta_scale', 1.0)) * cal['beta0'] / (1.0 - min(max(r, 0.0), R_MAX)) ** cal['beta_p']
    p_cl = p_dc_mw * (1.0 + beta * (1.0 - 1.0 / max(m_mid, 1.05)))
    p_rail = yr * vdd ** 2 / rp_mid_ohm * 1e3
    sm = cal['smooth']
    p = (p_cl ** -sm + p_rail ** -sm) ** (-1.0 / sm)
    return p, p_cl, p_rail


def core_share(rec):
    """phi = G_core_load / G_loss of one tank-scan record (Tank Scan Lab breakdown): the share of the differential tank
    conductance that the core devices themselves load (it grows with the core width), None without the breakdown."""
    t = (rec or {}).get('tsl') or {}
    try:
        g_core, g_loss = float(t['G_core_load_S']), float(t['G_loss_S'])
    except (KeyError, TypeError, ValueError):
        return None
    if not (g_loss > 0 and 0 <= g_core < g_loss):
        return None
    return g_core / g_loss


def zeta(x, s):
    """Rp(s)/Rp(1) of a core width scaled by s: 1/Rp = G_t*kappa(s) + s*G_d
    with the core share phi = G_d/(G_t + G_d) at s = 1 (x['phi'], 0 = Rp held) and kappa(s) = 1 +
    x['kc']*(s - 1) when L is re-solved for the tuning range (kc = core C per unit width / fixed tank C; 0 = L held)."""
    phi = float(x.get('phi') or 0.0)
    kc = float(x.get('kc') or 0.0)
    return 1.0 / ((1.0 - phi) * max(1.0 + kc * (s - 1.0), 1e-3) + phi * s)


def from_scan(lo, hi, vdd, yr, top, mid=None, cal=None):
    """Model inputs at the band-center code from the lowest/highest code scans; None when a quantity is missing or the
    binding has no calibration (cal None). The core share phi of the tank conductance (mean of both codes, Tank Scan Lab
    breakdown) makes Rp follow the core width (with Rp held, a wider core's oscillating power is under-predicted)."""
    try:
        m_lo, m_hi = float(lo['margin']), float(hi['margin'])
        rp_lo, rp_hi = float(lo['Rp_diff_ohm']), float(hi['Rp_diff_ohm'])
        p_dc = float(lo['dc_power_mw'])
        gm = float(lo.get('gm_sum_ext_S') or 0)
    except (KeyError, TypeError, ValueError):
        return None
    if min(m_lo, m_hi, rp_lo, rp_hi, p_dc, gm) <= 0 or not yr or not cal:
        return None
    mid = (top + 1) // 2 if mid is None else mid
    t = mid / float(top) if top else 0.5
    shares = [x for x in (core_share(lo), core_share(hi)) if x is not None]
    return {'p_dc_mw': p_dc, 'm_lo': m_lo, 'm_mid': _geo(m_lo, m_hi, t), 'rp_mid_ohm': _geo(rp_lo, rp_hi, t),
            'vdd': float(vdd), 'r_inv': inversion(gm, p_dc, vdd), 'y_rail': yr, 'cal': dict(cal),
            'phi': round(sum(shares) / len(shares), 6) if shares else 0.0}


def predict(x, s=1.0):
    """Predicted oscillating power when the core width is scaled by s: DC power ~ width, Rp(s) = Rp * zeta(s) and the
    margin ~ s * zeta(s) (zeta = 1 when x has no core share phi: Rp held)."""
    z = zeta(x, s)
    return point(x['p_dc_mw'] * s, x['m_mid'] * s * z, x['rp_mid_ohm'] * z, x['vdd'], x['r_inv'], x['y_rail'], x.get('cal'))


def margin_at(x, s, key='m_lo'):
    """Startup margin of the core width s (margin ~ gm * Rp = s * zeta(s))."""
    return x[key] * s * zeta(x, s)


def scale_for_margin(x, m, s_max=64.0, key='m_lo'):
    """Smallest width scale whose margin (margin_at) reaches m; None when the margin saturates below m (the core loads
    its own tank: margin -> m_lo / phi as s grows) within s_max."""
    if margin_at(x, s_max, key) < m:
        return None
    lo, hi = 1e-4, s_max
    if margin_at(x, lo, key) >= m:
        return lo
    for _ in range(80):
        mid = (lo * hi) ** 0.5
        if margin_at(x, mid, key) >= m:
            hi = mid
        else:
            lo = mid
    return hi


def elasticity(x, s=1.0):
    """d ln P_osc / d ln W at width scale s: ~1 current-limited, ~0 supply-limited."""
    return math.log(predict(x, s * 1.1)[0] / predict(x, s)[0]) / math.log(1.1)


def scale_for(x, p_target_mw, s_min=0.0):
    """Width scale (>= s_min) whose predicted oscillating power is the target (P rises monotonically with the width);
    the largest scale tried (64) when the target is above every prediction."""
    lo, hi = max(s_min, 1e-3), max(s_min, 1.0)
    while predict(x, hi)[0] < p_target_mw and hi < 64:
        hi *= 1.5
    if predict(x, lo)[0] > p_target_mw:
        return lo
    for _ in range(60):
        mid = (lo + hi) / 2
        if predict(x, mid)[0] > p_target_mw:
            hi = mid
        else:
            lo = mid
    return lo


def plan(x, p_target_mw, p_cap_mw, m_accept=M_ACCEPT, m_start=M_START):
    """Width plan of one scanned state: the core width scale s that meets the target oscillating power, never below the
    acceptance margin; a conflict when even that width needs more than the cap (then a supply-limited core keeps the
    acceptance width, a current-limited one the width of the target power). Returns the record kept in the presize
    steps (the early stops use p_min_*)."""
    p0, p_cl, p_rail = predict(x)
    s_acc, s_start = scale_for_margin(x, m_accept), scale_for_margin(x, m_start)
    unreachable = s_acc is None
    # a margin the width cannot reach (the core's own loading saturates it): the widest core the model allows is the
    # estimate, flagged; it is a conflict (the presize then solves TR for the largest L)
    s_acc = 64.0 if s_acc is None else s_acc
    s_start = 64.0 if s_start is None else s_start
    p_acc, p_start = predict(x, s_acc)[0], predict(x, s_start)[0]
    el = elasticity(x)
    hard = elasticity(x, s_acc) < HARD_ELASTICITY
    conflict = unreachable or p_acc > p_cap_mw * (1 + float((x.get('cal') or {}).get('conflict_tol', CONFLICT_TOL)))
    s_hi = (scale_for_margin(x, M_HARD_MAX) or 64.0) if hard else float('inf')
    if conflict and hard:
        s = s_acc               # narrowing a supply-limited core does not lower the power: keep the acceptance gain
    elif conflict:
        s = scale_for(x, p_target_mw)   # current-limited: the power cap binds; the gain shortfall is recorded
    elif hard and predict(x, s_hi)[0] <= p_target_mw:
        s = max(s_hi, s_acc)
    else:
        s = min(scale_for(x, p_target_mw, s_acc), s_hi)
    p_plan = predict(x, s)[0]
    out = {'model': 'self_biased_cmos', 'p_osc_pred_mw': round(p0, 4), 'p_cl_mw': round(p_cl, 4), 'p_rail_mw': round(p_rail, 4),
           'ratio_osc_dc': round(p0 / x['p_dc_mw'], 3), 'r_inv': round(x['r_inv'], 3), 'elasticity': round(el, 3),
           'regime': 'supply-limited' if hard else 'current-limited', 'm_lo': round(x['m_lo'], 3), 'm_mid': round(x['m_mid'], 3),
           'rp_mid_ohm': round(x['rp_mid_ohm'], 2), 'vdd': x['vdd'], 'p_dc_mw': round(x['p_dc_mw'], 4),
           'width_scale': round(s, 4), 'p_osc_plan_mw': round(p_plan, 4), 'm_lo_plan': round(margin_at(x, s), 3),
           'width_scale_power': round(scale_for(x, p_target_mw), 4),
           'p_min_start_mw': round(p_start, 4), 'p_min_accept_mw': round(p_acc, 4), 'p_target_mw': round(p_target_mw, 4),
           'p_cap_mw': p_cap_mw, 'conflict': bool(conflict), 'y_rail': x['y_rail'], 'cal': x.get('cal'),
           'phi': x.get('phi', 0.0)}
    if unreachable:
        out['accept_unreachable'] = True
    if hard:
        # supply-limited: P ~ y VDD^2 / Rp; the cap needs Rp >= y VDD^2 / P_cap (or a lower swing / supply)
        out['rp_needed_ohm'] = round(x['y_rail'] * x['vdd'] ** 2 / p_cap_mw * 1e3, 1)
    return out
