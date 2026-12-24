"""Plausibility check of a measured phase-noise curve (PN plausibility).

hbnoise occasionally returns a numerically wrong value at one offset of an otherwise normal curve (the same circuit
measured twice, only the HB initial frequency guess differing, can give wildly different values at one offset while
the other offsets agree). A free-running LC oscillator's PN falls with the offset between -30 dB/dec (1/f^3) and
0 dB/dec (far-out floor), and the slope magnitude does not grow with the offset (1/f^3 -> 1/f^2 -> floor). On the
decade grid 10 k / 100 k / 1 M / 10 MHz:
  * every segment slope lies in [SLOPE_MIN, SLOPE_MAX] dB/dec;
  * an interior point lies no more than CHORD_BELOW below and CHORD_ABOVE above the chord of its two neighbours
    (a 1/f^3 -> 1/f^2 corner puts it 5 dB below, 1/f^2 -> floor up to 10 dB below).
A point is anomalous when the curve fails these tests with it and passes without it (leave-one-out over the offsets; the
smallest set of removed points that makes the rest consistent, at most one of four).
`cross_code` compares the same offset across the codes of one design (PN normalised to a common carrier by 20 log f):
a code more than CROSS_DB away from the median of the others is flagged (diagnostic only).
"""
from __future__ import annotations

import math

OFFSETS = (10000, 100000, 1000000, 10000000)
SLOPE_MIN = -40.0      # dB/dec, steeper than 1/f^3 with margin
SLOPE_MAX = 3.0        # dB/dec, a rising PN is not an oscillator's
CHORD_BELOW = 12.0     # dB below the neighbours' chord (corner + floor bends)
CHORD_ABOVE = 6.0      # dB above the chord (slope magnitude growing with the offset)
FOM_MAX = 210.0        # dB: no LC VCO FoM above this at any offset (with margin over any consistent curve)
CROSS_DB = 25.0       # dB from the other codes' median at the same offset (normalised carrier); 10 kHz can differ strongly between codes


def _pts(pn):
    out = []
    for o in OFFSETS:
        v = pn.get(o, pn.get(str(o)))
        try:
            v = float(v)
        except (TypeError, ValueError):
            continue
        if math.isfinite(v):
            out.append((math.log10(o), v, o))
    return out


def _consistent(pts):
    """(ok, reasons) of a curve given as [(log10 offset, PN, offset)]."""
    why = []
    for (x0, y0, o0), (x1, y1, o1) in zip(pts, pts[1:]):
        s = (y1 - y0) / (x1 - x0)
        if not SLOPE_MIN <= s <= SLOPE_MAX:
            why.append('slope %.1f dB/dec between %g and %g Hz' % (s, o0, o1))
    for (x0, y0, _), (x1, y1, o1), (x2, y2, _) in zip(pts, pts[1:], pts[2:]):
        chord = y0 + (y2 - y0) * (x1 - x0) / (x2 - x0)
        d = y1 - chord
        if not -CHORD_BELOW <= d <= CHORD_ABOVE:
            why.append('%g Hz is %.1f dB off the chord of its neighbours' % (o1, d))
    return not why, why


def check(pn, f_hz=None, p_mw=None):
    """Check one curve {offset: dBc/Hz} (with the carrier f_hz and power p_mw also the FoM bound). Returns {'ok', 'anomalies': [{offset, value, expected, reason}], 'reasons'};
    expected = the value interpolated from the consistent points (a reference, never used as a measurement)."""
    pts = _pts(pn)
    if len(pts) < 3:
        return {'ok': True, 'anomalies': [], 'reasons': ['fewer than 3 offsets: not checked']}
    def fom(p):
        if not f_hz or not p_mw or p_mw <= 0:
            return None
        return -p[1] + 20 * math.log10(float(f_hz) / p[2]) - 10 * math.log10(float(p_mw))
    bad = [p for p in pts if p[1] > 0 or p[1] < -220 or (fom(p) or 0) > FOM_MAX]
    ok, why = _consistent(pts)
    why += ['%g Hz: %.1f dBc/Hz outside the physical range (FoM %s)' % (o, y, None if fom((x, y, o)) is None else round(fom((x, y, o)), 1))
            for x, y, o in bad]
    if ok and not bad:
        return {'ok': True, 'anomalies': [], 'reasons': []}
    # leave one out: the single point whose removal makes the rest consistent
    cands = []
    for i in range(len(pts)):
        rest = pts[:i] + pts[i + 1:]
        if _consistent(rest)[0] and not any(p in bad for p in rest):
            cands.append(i)
    if len(cands) == 1:
        i = cands[0]
        rest = pts[:i] + pts[i + 1:]
        x, y, o = pts[i]
        # expected value: linear in log offset from the nearest consistent neighbours (extrapolated at the ends)
        lo = [p for p in rest if p[0] < x]
        hi = [p for p in rest if p[0] > x]
        a, b = (lo[-1], hi[0]) if lo and hi else ((rest[-2], rest[-1]) if lo else (rest[0], rest[1]))
        exp = a[1] + (b[1] - a[1]) * (x - a[0]) / (b[0] - a[0])
        return {'ok': False, 'anomalies': [{'offset': o, 'value': round(y, 2), 'expected': round(exp, 2),
                                            'reason': '; '.join(why)}], 'reasons': why}
    # no single culprit (two bad points, or a whole curve out of range): every offset is suspect
    return {'ok': False, 'anomalies': [{'offset': o, 'value': round(y, 2), 'expected': None, 'reason': '; '.join(why)} for _, y, o in pts],
            'reasons': why}


def from_metrics(m):
    """{offset: PN} of a result's metrics (pn_<offset>_dbc_hz)."""
    return {o: m.get('pn_%d_dbc_hz' % o) for o in OFFSETS if m.get('pn_%d_dbc_hz' % o) is not None}


def cross_code(rows):
    """rows: [{'code', 'f_hz', 'pn': {offset: PN}}] of one design. Flags a code whose PN at an offset, normalised to the
    first code's carrier (PN - 20 log10(f/f_ref)), is more than CROSS_DB from the median of the other codes (3+ codes)."""
    out = []
    if len(rows) < 3:
        return out
    fref = float(rows[0]['f_hz'])
    for o in OFFSETS:
        vals = []
        for r in rows:
            v = (r.get('pn') or {}).get(str(o), (r.get('pn') or {}).get(o))
            if v is None or not r.get('f_hz'):
                continue
            vals.append((r['code'], float(v) - 20 * math.log10(float(r['f_hz']) / fref)))
        for c, v in vals:
            others = sorted(w for cc, w in vals if cc != c)
            if len(others) < 2:
                continue
            med = others[len(others) // 2] if len(others) % 2 else (others[len(others) // 2 - 1] + others[len(others) // 2]) / 2
            if abs(v - med) > CROSS_DB:
                out.append({'code': c, 'offset': o, 'deviation_db': round(v - med, 1)})
    return out
