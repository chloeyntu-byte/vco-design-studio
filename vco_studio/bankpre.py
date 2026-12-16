"""Bank pre-tune: the capacitor array is tuned on its own, before the tank scan and the overall optimization.

The switch of every bank unit follows its capacitor (generator: total width x bank scale), so the ratio of switch width
to unit capacitance, and the bias resistance, set the bank's own C(max)/C(min) and Q over the codes independent of the
bank size. This step measures the real main bank alone (bank-ac: Spectre AC of the complete PDK bank, every unit,
static code inputs at the bank logic level) at f0 and searches the switch width (parameter bank_switch_scale) and the
bias resistance (bank_bias_r_scale). Kept constraints: C(code 0) / C(code max) >= the ratio the TR target needs
(max(2, 1.25 (1+TR/2)^2/(1-TR/2)^2)) and Q max / Q min <= 2 over the codes. Objective: the tank
parallel resistance at the worst end code the bank allows (rp_rel below), not the bank's own minimum Q: a bank whose C
ratio is close to the tank's frequency ratio squared needs a large bank and a small L for the TR, which costs
far more Rp than the switch Ron saved by a wide switch (a much wider TR from a larger bank costs a
several-fold smaller L and most of the loop gain).
Every measured setting is recorded in absolute device terms (LSB unit switch W/L/fingers, bias resistance in ohm,
unit capacitor geometry, LSB capacitance step, Cmax/Cmin and Q range) so the result is a reusable reference; the binding
value (bank_tuning) is only the starting point of the search."""
from __future__ import annotations

import copy
import csv
import json
import math
import os
from pathlib import Path

Q_RATIO_MAX = 2.0
C_RATIO_MAX = 3.0          # bank C(code 0)/C(code max) window upper end (C x2-x3)
# The window's upper end follows the ratio a higher TR target needs (docs/RULES.md "Tuning range"): it is
# max(C_RATIO_MAX, C_RATIO_WINDOW x the lower end). 1.18 = C_RATIO_MAX / ratio_target(0.35), the relative width of the
# window at the default design target (spec TR + 5 points), so that window is unchanged; a PVT-raised target moves
# the lower end above C_RATIO_MAX and would leave an empty window, so the rp_rel tier would never be reached.
# The window stays bounded: a very large C ratio (all-off Q low, PN worse at the top code) lies far outside it.
C_RATIO_WINDOW = 1.18
SWITCH_STEP = 0.7          # one search step in switch width
SWITCH_MIN, SWITCH_MAX = 0.15, 3.0
MAX_EVALS = 14             # bank-ac measurements per pre-tune (each 2 codes x 2 excitations of Spectre AC)
# Bias resistance (search_r, one procedure for every PDK, the smallest resistance that still pays
# off; a small resistor is easier to lay out and adds less noise). An absolute grid R_GRID_OHM * R_STEP^k, so every
# start reaches the same grid point.
R_STEP = 2.0
R_GRID_OHM = 12e3
R_MIN_OHM = 1.5e3          # lowest grid point tried
R_MAX_OHM = 24e3           # noise ceiling (see R_NOISE_OHM)
R_GAIN_MIN = 0.05          # a doubling must raise the noise-weighted objective by >= 5 %
# The bias resistor's own noise: its thermal noise voltage on the switch node modulates the off switch's junction
# capacitance (FM); bank-ac (small-signal C/Q) does not see it. A large R degrades PN, a small one does not. The R-phase objective is rp_rel / (1 + R / R_NOISE_OHM) (noise power ~ 1 + R/R_NOISE)
# and the resistance never exceeds R_MAX_OHM.
R_NOISE_OHM = 24e3


def enabled(cell):
    if os.environ.get('VCO_BANK_PRETUNE', '1') in ('0', 'false', 'no'):
        return False
    return bool(cell.get('bank_pretune', True))


def tr_ratio(tr):
    """(f_max/f_min)^2 of a band with tuning range tr (fraction of the band center)."""
    t = float(tr)
    return ((1 + t / 2) / (1 - t / 2)) ** 2


def rp_rel(s, tr, q_l=20.0, end=None):
    """Tank parallel resistance at the worst end code with this bank, relative to an ideal bank (lossless, infinite
    C ratio), for a tank of inductor Q q_l, the TR tr and a fixed capacitance C_f (core devices, fixed and wiring C).

    The bank (Cmax = r Cmin) holds the TR when Cmin = m C_f, m = (K - 1)/(r - K), K = (f_max/f_min)^2; the lowest code
    sets L = 1/(w_lo^2 C_f (1 + r m)). Loss conductance per (w0 C_f): code 0 (at w_lo = 1 - tr/2): (1 + r m)/q_l
    + r m/Q(code 0); top code (w_hi = 1 + tr/2): (1 + m)/q_l + m/Q(top). Rp of a code = 1/(w_code C_f S_code); the ideal
    bank gives w_lo K/q_l at code 0. The core's own loading is the same for every bank and is left out (it lowers every
    setting alike). Independent of f0 and C_f: the Q values carry the frequency. 0 when the bank cannot hold the TR
    (r <= K), None without both end codes. end='top': the top (all-off) code alone, the end the bias resistance acts on
    (search_r)."""
    if not s or s.get('c_ratio') is None or not s.get('codes'):
        return None
    t, r, K = float(tr), float(s['c_ratio']), tr_ratio(tr)
    q = s.get('q') or {}
    q0, qt = q.get(s['codes'][0]), q.get(s['codes'][-1])
    if not q0 or not qt or q0 <= 0 or qt <= 0 or not q_l or q_l <= 0:
        return None
    if r <= K * (1 + 1e-6):
        return 0.0
    m = (K - 1) / (r - K)
    lo = (1 - t / 2) * ((1 + r * m) / q_l + r * m / q0)
    hi = (1 + t / 2) * ((1 + m) / q_l + m / qt)
    if end == 'top':
        return (1 - t / 2) * K / q_l / hi
    return (1 - t / 2) * K / q_l / max(lo, hi)


def ratio_target(tr_min):
    """Bank C(code 0)/C(code max) the TR target needs, with a margin for the fixed tank capacitance."""
    t = float(tr_min or 0.3)
    k = (1 + t / 2) / (1 - t / 2)
    return max(2.0, 1.25 * k * k)


def r_ohm(inst, binding):
    """Bias resistance in ohm: ideal resistor r, else the binding's resistor model (sheet, end resistance, dW)."""
    p = inst.get('parameters', {})
    if 'r' in p:
        return float(p['r'])
    rm = ((binding or {}).get('roles', {}).get('res', {}) or {}).get('resistance_model') or {}
    if 'l' in p and 'w' in p and rm.get('sheet_ohm'):
        from .resistors import sheet_resistance
        return sheet_resistance(float(p['l']), float(p['w']), rm)
    return None


def unit_summary(graph, binding, bank='main'):
    """Absolute devices of one bank unit (CT_R3U_<bank>) of a generated graph; per-bit bank styles (replicate_mcap,
    scaled) have no unit cell, their LSB cell CT_R3B0_<bank> is the unit."""
    subs = {g['name']: g for g in graph.get('subcircuits', [])}
    sub = subs.get('CT_R3U_' + bank) or subs.get('CT_R3B0_' + bank)
    if not sub:
        return {}
    out = {'switch_model': None, 'switch_l_um': None, 'switch_w_finger_um': None, 'switch_nf': None, 'switch_m': None,
           'switch_w_total_um': None, 'bias_r_ohm': None, 'bias_r_geometry': None, 'cap_model': None, 'cap_geometry': None,
           'cap_series': 0}
    caps = []
    for i in sub['instances']:
        p = i.get('parameters', {})
        if i['role'] == 'nmos':
            model = binding.get('roles', {}).get(i.get('binding_role') or i['role'], {}).get('model')
            out.update(switch_model=i.get('model_override') or i.get('target_model') or model or i.get('source_model'),
                       switch_l_um=round(p['l'] * 1e6, 4), switch_w_finger_um=round(p['w'] * 1e6, 4),
                       switch_nf=int(p.get('nf', 1)), switch_m=int(p.get('m', 1)),
                       switch_w_total_um=round(p['w'] * p.get('nf', 1) * p.get('m', 1) * 1e6, 3))
        elif i['role'] == 'res' and out['bias_r_ohm'] is None:
            r = r_ohm(i, binding)
            out['bias_r_ohm'] = round(r, 1) if r else None
            if 'l' in p and 'w' in p:
                out['bias_r_geometry'] = 'l %.3g um x w %.3g um' % (p['l'] * 1e6, p['w'] * 1e6)
        elif i['role'] == 'cap':
            caps.append(i)
    if caps:
        c0 = caps[0]
        p = c0['parameters']
        out['cap_model'] = c0.get('target_model') or c0.get('source_model')
        if 'nv' in p and 'nh' in p:
            # MOM (finger capacitor, capacitor.array = mom): fingers, not plate sides (the MIM branch below failed on it)
            out['cap_geometry'] = 'nv %d x nh %d, m %g (M%d-M%d)' % (p['nv'], p['nh'], p.get('m', 1), p.get('stm', 0), p.get('spm', 0))
        elif 'l' in p and 'w' in p:
            out['cap_geometry'] = 'l %.4g x w %.4g um' % (p['l'] * 1e6, p['w'] * 1e6)
        elif 'l' in p:
            out['cap_geometry'] = 'l %.4g um, nf %s' % (p['l'] * 1e6, p.get('nf'))
        else:
            out['cap_geometry'] = json.dumps(p)
        sides = len([c for c in caps if not c['name'][-3:-1] == '_S'])
        out['cap_series'] = max(1, len(caps) // max(1, sides))
    return out


def summarize(rows, bank, bits, f0):
    """C and Q per code at f0 from bank-ac rows -> Cmax/Cmin, LSB step, Q range."""
    at = {}
    for r in rows:
        if abs(r['frequency_Hz'] - f0) <= 1e-6 * f0:
            at[int(r[bank + '_code'])] = r
    if not at:
        return None
    codes = sorted(at)
    C = {c: at[c]['C_F'] for c in codes}
    Q = {c: at[c]['Q'] for c in codes}
    top = 2 ** bits - 1
    cmax, cmin = C[codes[0]], C[codes[-1]]
    qs = [q for q in Q.values() if q and q > 0]
    return {'codes': codes, 'c_ff': {c: C[c] * 1e15 for c in codes}, 'q': Q,
            'cmax_ff': cmax * 1e15, 'cmin_ff': cmin * 1e15, 'c_ratio': cmax / cmin if cmin > 0 else None,
            'dc_lsb_ff': (cmax - cmin) * 1e15 / top if codes[0] == 0 and codes[-1] == top else None,
            'q_min': min(qs) if qs else None, 'q_max': max(qs) if qs else None,
            'q_ratio': (max(qs) / min(qs)) if qs else None}


def score(s, target, tr=None, q_l=20.0, c_max=C_RATIO_MAX):
    """Ranking key: meets the C ratio, C ratio inside the window (<= window_max(target): C_RATIO_MAX, or C_RATIO_WINDOW x
    the target ratio when a high TR target needs more), meets the Q flatness, then the tank Rp
    the bank allows at the TR target tr (rp_rel; without tr: the bank's minimum Q). Larger is
    better."""
    if not s or s.get('c_ratio') is None or not s.get('q_min'):
        return (-1, -1, 0.0)
    flat = 1 if s['q_ratio'] <= Q_RATIO_MAX else 0
    if s['c_ratio'] < target:
        return (0, 0, flat, s['c_ratio'])
    # inside the C-ratio window [target, window_max(target)] first (the rp_rel objective alone can run to a very large C
    # ratio with a low all-off Q and worse PN at the top code); a ratio above the window ranks after every in-window
    # setting, nearer the window better
    c_max = window_max(target, c_max)
    if c_max and s['c_ratio'] > c_max * (1 + 1e-6):
        return (1, 0, flat, -s['c_ratio'])
    v = rp_rel(s, tr, q_l) if tr is not None else s['q_min']
    return (1, 1, flat, v if v is not None else 0.0)


def window_max(target, c_max=C_RATIO_MAX):
    """Upper end of the C-ratio window for the lower end target: never below C_RATIO_WINDOW x target (a window that
    holds the TR target's own ratio), at least c_max. None/0 c_max: no window."""
    if not c_max:
        return c_max
    return max(float(c_max), C_RATIO_WINDOW * float(target or 0))


def r_grid_index(r_ohm):
    """Index k of the grid point R_GRID_OHM * R_STEP^k nearest to r_ohm (log scale)."""
    return int(round(math.log(float(r_ohm) / R_GRID_OHM, R_STEP)))


def r_grid_ohm(k):
    return R_GRID_OHM * R_STEP ** k


def r_worth(lo, hi, key, r_lo, r_hi, gain=R_GAIN_MIN, r_noise=R_NOISE_OHM, obj=None):
    """Is the larger bias resistance r_hi (summary hi) worth it over r_lo (summary lo)? A higher score tier (key()
    without its last element: C ratio met, inside the window, Q flatness) always is; in the same tier the objective
    must rise by >= gain: in the tank-Rp tier obj(summary) (search: the top-code Rp, rp_rel(end='top'); the bias
    resistance acts on the off units only, and the worst-end rp_rel would not see an off-code loss while the on-code
    end is worse) weighted by the resistor noise 1/(1 + R/r_noise), otherwise the key's last element (the C ratio
    while it is short). A failed or missing measurement is not."""
    if hi is None:
        return False
    if lo is None:
        return True
    klo, khi = key(lo), key(hi)
    if khi[:-1] != klo[:-1]:
        return khi[:-1] > klo[:-1]
    vlo, vhi = float(klo[-1]), float(khi[-1])
    if tuple(khi[:2]) == (1, 1):
        # the tank Rp tier: the off-code objective, the resistor's own noise counts against it
        if obj is not None:
            a, b = obj(lo), obj(hi)
            if a is not None and b is not None:
                vlo, vhi = float(a), float(b)
        if r_noise:
            vlo, vhi = vlo / (1 + r_lo / r_noise), vhi / (1 + r_hi / r_noise)
    return vhi - vlo > gain * abs(vlo) if vlo else vhi > 0


def search_r(ev, s, r_start_ohm, r_base_ohm, key, r_min_ohm=R_MIN_OHM, r_max_ohm=R_MAX_OHM, gain=R_GAIN_MIN,
             r_noise=R_NOISE_OHM, obj=None):
    """Bias resistance at switch parameter s: the smallest grid resistance from which one more doubling is not worth
    it (r_worth). From the grid point nearest r_start_ohm: up while the doubling is worth it, else down while the
    halving loses nothing worth keeping. With gains that shrink as R grows (the off-state loss saturates) every start
    ends on the same grid point. Bounded by [r_min_ohm, r_max_ohm]; a failed measurement (e.g. the PDK resistor has no
    legal geometry) is a ceiling. ev(s, r) takes the bias-resistance parameter r = R / r_base_ohm.
    Returns (R in ohm, summary) or (None, None) when nothing could be measured."""
    lo_k = int(math.ceil(math.log(r_min_ohm / R_GRID_OHM, R_STEP) - 1e-9))
    hi_k = int(math.floor(math.log(r_max_ohm / R_GRID_OHM, R_STEP) + 1e-9))
    if hi_k < lo_k:
        hi_k = lo_k

    def at(k):
        if k < lo_k or k > hi_k:
            return None
        return ev(s, r_grid_ohm(k) / r_base_ohm)
    k = min(max(r_grid_index(r_start_ohm), lo_k), hi_k)
    cur = at(k)
    while cur is None and k > lo_k:         # the start has no measurement (no legal geometry): lower
        k -= 1
        cur = at(k)
    if cur is None:
        return None, None
    worth = lambda a, b, ka: r_worth(a, b, key, r_grid_ohm(ka), r_grid_ohm(ka + 1), gain, r_noise, obj)
    up = at(k + 1)
    if worth(cur, up, k):
        k, cur = k + 1, up
        while True:
            nxt = at(k + 1)
            if not worth(cur, nxt, k):
                break
            k, cur = k + 1, nxt
    else:
        while k > lo_k:
            dn = at(k - 1)
            if dn is None or worth(dn, cur, k - 1):
                break
            k, cur = k - 1, dn
    return r_grid_ohm(k), cur


def _switch_search(ev, key, s0, r, target, tr):
    """Switch width at bias parameter r (from s0): too little C ratio -> narrower by SWITCH_STEP until it meets the
    target (then one step further only while it raises the score); otherwise both neighbours, then on in the better
    direction while the score improves. Returns (s, summary) of the best setting at r."""
    def same(a, b):
        # the switch is at the PDK's smallest (or a clamped) legal device: the step changes nothing
        return (a is not None and b is not None and a.get('c_ratio') is not None and b.get('c_ratio') is not None
                and abs(a['c_ratio'] - b['c_ratio']) <= 1e-4 * b['c_ratio'])
    s = s0
    cur = ev(s, r)
    if cur is None:
        return s0, None
    tried = [(s, cur)]
    if cur.get('c_ratio') is not None and cur['c_ratio'] < target:
        while s * SWITCH_STEP >= SWITCH_MIN * s0 and cur is not None and cur.get('c_ratio') is not None and cur['c_ratio'] < target:
            prev = cur
            s *= SWITCH_STEP
            cur = ev(s, r)
            if cur is not None:
                tried.append((s, cur))
            if cur is None or same(cur, prev):
                break
        if tr is not None and cur is not None and key(cur)[0] == 1 and s * SWITCH_STEP >= SWITCH_MIN * s0:
            # the ratio is met: one step further only if it raises the tank Rp the bank allows
            while s * SWITCH_STEP >= SWITCH_MIN * s0:
                nxt = ev(s * SWITCH_STEP, r)
                if nxt is not None:
                    tried.append((s * SWITCH_STEP, nxt))
                if nxt is None or same(nxt, cur) or key(nxt) <= key(cur):
                    break
                s, cur = s * SWITCH_STEP, nxt
    else:
        directions = (1 / SWITCH_STEP, SWITCH_STEP) if tr is not None else (1 / SWITCH_STEP,)
        for d in directions:
            moved = False
            while SWITCH_MIN * s0 <= s * d <= SWITCH_MAX * s0:
                nxt = ev(s * d, r)
                if nxt is not None:
                    tried.append((s * d, nxt))
                if nxt is None or same(nxt, cur) or key(nxt) <= key(cur):
                    break
                s, cur, moved = s * d, nxt, True
            if moved:
                break               # the first direction that improves is followed; the other side is worse
    return max(tried, key=lambda x: key(x[1]))


def search(measure, s0, r0, target, max_evals=MAX_EVALS, tr=None, q_l=20.0, c_max=C_RATIO_MAX, r_base_ohm=None,
           r_min_ohm=R_MIN_OHM, r_max_ohm=R_MAX_OHM, r_gain=R_GAIN_MIN, r_noise=R_NOISE_OHM):
    """Search the switch-width parameter (from s0) and the bias-resistance parameter (r0) with measure(s, r) -> summary
    (score(): C ratio met and inside the window, Q flatness, rp_rel at tr).
    1. bias resistance at s0 (search_r: absolute grid, the smallest R from which a doubling is not worth it, noise
       weighted, <= r_max_ohm), so the switch is chosen at a resistance that does not depend on the start r0;
    2. switch width at that resistance (_switch_search);
    3. bias resistance again at the chosen switch (from the step-1 value; usually two measurements).
    r_base_ohm: the bias resistance in ohm at r = 1 (autosize: from the generated unit; default R_GRID_OHM).
    Returns (best (s, r, summary), trials list); best[1] is the bias-resistance parameter."""
    trials, seen = [], {}
    key = lambda x: score(x, target, tr, q_l, c_max)
    base = float(r_base_ohm or R_GRID_OHM)

    def ev(s, r):
        k = (round(s, 4), round(r, 6))
        if k not in seen:
            if len(seen) >= max_evals:
                return None
            seen[k] = measure(s, r)
            trials.append({'switch': s, 'r': r, 'summary': seen[k]})
        return seen[k]
    # R-phase objective: the top-code (all-off) tank Rp at the TR; without a TR the all-off code's Q
    def obj(x):
        if tr is not None:
            return rp_rel(x, tr, q_l, end='top')
        q = (x or {}).get('q') or {}
        return q.get(x['codes'][-1]) if x.get('codes') else None
    rk = dict(r_min_ohm=r_min_ohm, r_max_ohm=r_max_ohm, gain=r_gain, r_noise=r_noise, obj=obj)
    # the R phase ranks without the C-ratio window: a lower R lowers the C ratio only by loading the off units (Q of
    # the all-off code down), so entering the window by a smaller R is not an improvement; the window is the switch
    # width's job (a design whose C ratio is above the window at every R would go to a very low R and a very low
    # all-off Q if the window entered the R ranking)
    rkey = lambda x: score(x, target, tr, q_l, None)
    r_a, _ = search_r(ev, s0, float(r0) * base, base, rkey, **rk)
    if r_a is None:
        return None, trials
    s, summ = _switch_search(ev, key, s0, r_a / base, target, tr)
    if summ is None:
        return None, trials
    r_c = r_a
    if abs(s / s0 - 1) > 1e-9:
        r_c, summ_c = search_r(ev, s, r_a, base, rkey, **rk)
        if r_c is None:
            r_c = r_a
        else:
            summ = summ_c
    return (s, r_c / base, summ), trials


def write_rows(path, rows):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    cols = ['label', 'bank', 'bits', 'f0_hz', 'vdd', 'vdd_bank', 'chosen', 'switch_model', 'switch_l_um', 'switch_w_finger_um',
            'switch_nf', 'switch_m', 'switch_w_total_um', 'bias_r_ohm', 'bias_r_geometry', 'cap_model', 'cap_geometry',
            'cap_series', 'dc_lsb_ff', 'cmax_ff', 'cmin_ff', 'c_ratio', 'c_ratio_target', 'c_ratio_window_max', 'q_code0', 'q_mid', 'q_top',
            'q_min', 'q_max', 'q_ratio', 'tr_model', 'q_inductor_model', 'rp_rel', 'p_bank_switch_scale', 'p_bank_bias_r_scale', 'p_bank_cap_scale', 'error']
    new = not path.exists()
    with open(path, 'a', newline='') as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction='ignore')
        if new:
            w.writeheader()
        for r in rows:
            w.writerow(r)
