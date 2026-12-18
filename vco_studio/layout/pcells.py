"""PCell frames and binding-defined geometry.

The built-in formulas describe fictional demonstration devices. A physical binding
can declare a linear terminal frame and its measured coordinates in each device role.
"""
import math

from . import layers as _layers
from . import pdkdata as _pdkdata

GRID = 0.005


def snap(v, grid=GRID):
    return round(round(v / grid) * grid, 6)


def um(value):
    """SI metres (graph) -> um on the 5 nm grid."""
    return snap(float(value) * 1e6)


def mos_dgs(kind, wr, nr, lr):
    """Geometry of the fictional demonstration terminal frame."""
    nr = int(nr)
    p = 0.30 + lr
    x2 = snap(2.70 + nr * p)
    nd = int(math.ceil(nr / 2.0))
    ns = nr // 2
    out = {
        'bbox': (-2.50, -2.80, x2, snap(wr + 2.80)),
        'terms': {
            'D': ('M2', (snap(0.15 + p - 0.30), -0.60, snap(0.15 + (2 * nd - 1) * p + 0.30), -0.40)),
            'G': ('M3', (-0.5, snap(wr + 0.09), snap(0.80 + nr * p), snap(wr + 0.30))),
            'S': ('M4', (-0.05, snap(wr / 2 - 0.30 * wr), snap(0.30 + 2 * ns * p), snap(wr / 2 + 0.30 * wr))),
            'B': ('M1', (snap(x2 - 1.80), -1.0, snap(x2 - 1.50), snap(wr + 1.0))),
        },
        'shapes': {
            'gate_ring_M3': [('M3', (-0.70, -0.30, snap(0.80 + nr * p + 0.20), snap(wr + 0.30)))],
            'inner_ring_M1': [('M1', (-0.90, -1.20, snap(x2 - 1.50), snap(wr + 1.20)))],
        },
        'pitch': p,
    }
    if kind == 'nmos':
        out['shapes']['dnw'] = [('DNW', (-1.50, -1.80, snap(x2 - 1.0), snap(wr + 1.80)))]
        out['shapes']['nw_ring'] = [('NW', out['bbox'])]
        out['shapes']['outer_ring_M1'] = [('M1', (-1.40, -1.70, snap(x2 - 1.10), snap(wr + 1.70)))]
    else:
        out['shapes']['nw'] = [('NW', (-1.10, -1.40, snap(x2 - 1.4), snap(wr + 1.40)))]
    return out


LOGIC_MOS_CELLS = ('example_logic_mos',)


def logic_mos(w, nf, l=0.10):
    """Geometry of the fictional demonstration terminal frame."""
    nf = int(nf)
    p = snap(l + 0.2)
    c = [snap(-0.1 + p * k) for k in range(nf + 1)]
    od_r = snap(p * nf - 0.03)
    S = [c[k] for k in range(0, nf + 1, 2)]
    D = [c[k] for k in range(1, nf + 1, 2)]
    gx1 = snap(p * (nf - 1) + l)
    sb = (snap(0.20 * w), snap(0.82 * w))
    tie_l, tie_r = (-0.65, -0.45), (snap(od_r + 0.25), snap(od_r + 0.40))
    x2 = snap(od_r + 0.70 + 0.35)
    return {
        'bbox': (-2.50, -2.80, x2, snap(w + 2.80)),
        'terms': {
            'D': ('M2', (snap(D[0] - 0.09), -0.70, snap(D[-1] + 0.09), -0.25)),
            'G': ('M3', (-0.2, snap(w + 0.10), gx1, snap(w + 0.45))),
            'S': ('M4', (snap(S[0] - 0.09), sb[0], snap(S[-1] + 0.09), sb[1])),
            'B': ('M1', (tie_r[0], -0.01, tie_r[1], snap(w + 0.01))),
        },
        'shapes': {},
        'pitch': p, 'logic': True, 'cell': 'example_logic_mos', 'w': w, 'nf': nf, 'l': l,
        'contacts': {'S': S, 'D': D}, 'od_right': od_r, 'ties': (tie_l, tie_r), 'gate_x': (0.0, gx1),
    }


def draw_logic_switch(c, name, d, ox, oy, rails, orient='R0'):
    """Geometry of the fictional demonstration terminal frame."""
    if orient != 'R0':
        raise ValueError('%s: example_logic_mos switch is drawn R0 only' % name)
    g = logic_mos(d['w'], d['nf'], d['l'])
    w = g['w']
    c.pcell(name, 'example_logic_mos', {'w': fmt_um(w), 'l': fmt_um(g['l']), 'fingers': str(g['nf']),
                                  'bodytie_type': 'Detached', 'bodytie_typeR': 'Detached'}, ox, oy)
    X = lambda v: snap(ox + v)
    Y = lambda v: snap(oy + v)
    # D: finger extensions, pads, VIA1, M2 bar
    for x in g['contacts']['D']:                          # two VIA1 per pad: the drain M2 merges into a > 0.3 um shape
        c.rect('M1', (X(x - 0.05), Y(-0.70), X(x + 0.05), Y(0.0)))
        c.rect('M1', (X(x - 0.09), Y(-0.70), X(x + 0.09), Y(-0.25)))
        c.via('VIA1', (X(x - 0.09), Y(-0.70), X(x + 0.09), Y(-0.25)))
    db = g['terms']['D'][1]
    c.rect('M2', (X(db[0]), Y(db[1]), X(db[2]), Y(db[3])))
    # S: widened fingers over the band, VIA1, M2..M4 plate
    sb = g['terms']['S'][1]
    for x in g['contacts']['S']:
        c.rect('M1', (X(x - 0.09), Y(sb[1]), X(x + 0.09), Y(sb[3])))
        c.via('VIA1', (X(x - 0.09), Y(sb[1]), X(x + 0.09), Y(sb[3])))
    c.stack('M2', 'M4', (X(sb[0]), Y(sb[1]), X(sb[2]), Y(sb[3])))
    # G: poly bars top / bottom, CO + M1 on the top bar, stacked to M3
    gx0, gx1 = g['gate_x']

    gx0 = min(gx0, gx1 - 0.20)
    c.rect('PO', (X(gx0), Y(w + 0.10), X(gx1), Y(w + 0.35)))
    c.rect('PO', (X(gx0), Y(-0.30), X(gx1), Y(-0.10)))
    gb = g['terms']['G'][1]

    c.rect('NP', (X(-0.30), Y(-0.45), X(g['od_right'] + 0.15), Y(w + 0.50)))   # = the pcell NP in x (no sub-width steps)
    gm = (X(gx0), Y(w + 0.10), X(gx1), Y(w + 0.35))      # contacted bar (M1 / M2 / M3)
    c.rect('M1', gm)
    c.via('CO_PO', gm)
    # Leave the poly contact in its gate bar. Extend the metal landing up when the
    # gate is too narrow for two cuts across its M2-to-M3 connection.
    via = c.rules['vias']['VIA2']
    two_cuts = 2 * via['cut'] + via['space'] + 2 * max(via['enc_lower'], via['enc_upper'])
    landing = gm
    if gm[2] - gm[0] < two_cuts - 1e-9:
        landing = (*gm[:3], max(gm[3], snap(gm[1] + two_cuts)))
    c.stack('M1', 'M3', landing)

    c.rect('M3', (X(gb[0]), Y(gb[1]), X(gb[2]), Y(gb[3])))
    # B: both ties down to the VSS rail, joined by an M1 bar, one M1..M6 stack at the left tie
    (s1, s2), _ = rails
    for t in g['ties']:
        c.rect('M1', (X(t[0]), s1, X(t[1]), Y(0.0)))
    tl, tr = g['ties']
    c.rect('M1', (X(tl[0]), s1, X(tr[1]), s2))
    c.stack('M1', 'M6', (X(tl[0] - 0.2), s1, X(tl[1]), s2))
    return g


def ring_sides(box, width):
    """Geometry of the fictional demonstration terminal frame."""
    x1, y1, x2, y2 = box
    return {'L': (x1, y1, x1 + width, y2), 'R': (x2 - width, y1, x2, y2),
            'B': (x1, y1, x2, y1 + width), 'T': (x1, y2 - width, x2, y2)}


def mim_tab(lt, wt):
    """Geometry of the fictional demonstration terminal frame."""
    h = snap(lt + 3.50)
    w = snap(wt + 3.50)
    return {
        'bbox': (-10.0, -10.0, snap(wt + 13.50), snap(lt + 13.50)),
        'terms': {
            'PLUS': ('M8', (-2.5, snap(h / 2 - 1.20), -0.80, snap(h / 2 + 1.20))),
            'MINUS': ('M8', (snap(wt + 4.30), 0.0, snap(wt + 6.00), h)),
            'BULK': ('M1', (0.5, 0.5, snap(wt + 3.00), 1.5)),
        },
        'shapes': {
            'nw': [('NW', (0.0, 0.0, w, h))],
            'body_m8': [('M8', (-2.5, 0.0, snap(wt + 6.00), h))],
            'bulk_ring_M1': [('M1', (0.5, 0.5, snap(wt + 3.00), snap(lt + 3.00)))],
        },
        'footprint': (-2.5, 0.0, snap(wt + 6.00), h),
    }


def mom(nv, nh, w=0.1, s=0.1, stm=1, spm=7):
    """Geometry of the fictional demonstration terminal frame."""
    W = snap(nv * (w + s) - s + 0.75)
    H = snap(nh * (w + s) - s + 0.75)
    ms = 'M%d' % int(stm)
    metals = ['M%d' % k for k in range(int(stm), int(spm) + 1)]
    return {
        'bbox': (-0.80, -0.15, snap(W + 0.80), snap(H + 0.15)),
        'terms': {
            'PLUS': (ms, (0.0, snap(H - 0.20), W, H)),
            'MINUS': (ms, (0.0, 0.0, W, 0.20)),
            'BULK': ('M1', (-0.65, 0.0, -0.5, H)),
        },
        'shapes': {
            'nw': [('NW', (-0.80, -0.15, snap(W + 0.80), snap(H + 0.15)))],
            'body': [(m, (0.0, 0.0, W, H)) for m in metals],
            'bulk_strips': [('M1', (-0.65, 0.0, -0.5, H)), ('M1', (snap(W + 0.5), 0.0, snap(W + 0.65), H))],
            'shield_po': [('PO', (-0.65, 0.0, snap(W + 0.65), H))],
        },
        'footprint': (-0.65, 0.0, snap(W + 0.65), H),
        'body': (W, H),
    }


def res_horizontal(l, w):
    """Geometry of the fictional demonstration terminal frame."""
    return {
        'bbox': (-0.2, -0.25, snap(l + 0.90), snap(w + 0.25)),
        'terms': {
            'MINUS': ('M1', (0.03, 0.02, 0.15, snap(w - 0.02))),
            'PLUS': ('M1', (snap(l + 0.55), 0.02, snap(l + 0.65), snap(w - 0.02))),
        },
        'shapes': {'po': [('PO', (0.0, 0.0, snap(l + 0.70), w))]},
    }


def fmt_um(v):
    """um value -> CDF string ('2.6u', '60n')."""
    v = snap(v)
    if v < 1.0 and abs(v * 1000 - round(v * 1000)) < 1e-6:
        return '%dn' % round(v * 1000)
    return ('%.3f' % v).rstrip('0').rstrip('.') + 'u'


def fmt_si(v):
    """um value -> SI metres as a float pcell parameter (demo_a: w = 5e-07)."""
    return float('%.10g' % (snap(v) * 1e-6))


# ------------------------------------------------------------------ device roles -> geometry models (layout validation b2b)
FRAME_MOS = 'mos_dgs'           # D M2 below, G M3 above, S M4 middle band, B M1 right, ring rows (pcells.mos_dgs)
FRAME_MIM = 'mim_tab'           # PLUS tab left, MINUS frame right, BULK shield ring (pcells.mim_tab)
FRAME_RES = 'res_horizontal'    # horizontal body, MINUS contact column left, PLUS right (pcells.res_horizontal)
COUNT_KEYS = ('nf', 'nv', 'nh', 'stm', 'spm', 'm', 'mimflag', 'layer')     # generic parameters that are counts


class DeviceModelError(ValueError):
    """A device role without a geometry model the generator knows (data/layout_rules/<pdk>.roles.json)."""


class DeviceFrameError(DeviceModelError):
    """The active PDK's device model has another terminal frame than the one the calling wiring code is written for."""


def _v(vals, k, default=None):
    v = vals.get(k, default)
    if v is None:
        raise DeviceModelError('geometry model: parameter %s missing' % k)
    return float(v)


def _lin(form, env):
    """One coordinate of a ``linear`` geometry: a number, {"term": coefficient} (terms: "1", a variable, or a product
    "nf*l"), or {"max": [forms]} / {"min": [forms]}."""
    if isinstance(form, (int, float)):
        return float(form)
    if 'max' in form:
        return max(_lin(f, env) for f in form['max'])
    if 'min' in form:
        return min(_lin(f, env) for f in form['min'])
    t = 0.0
    for k, c in form.items():
        if k.startswith('_'):
            continue
        f = 1.0
        if k != '1':
            for v in k.split('*'):
                f *= env[v]
        t += c * f
    return t


def linear(vals, ent, rules=None):
    """Geometry model ``linear``: every coordinate of bbox / terminals / shapes is a linear form of the generic
    parameters (w, l, nf ... in um / counts), declared in the device role's ``geometry`` block:
    {"frame", "vars", "bbox": [4 forms], "terms": {PDK terminal: [layer role, [4 forms]]}, "shapes": {key: [[layer
    role, [4 forms], probe lpp]]}, "values": {name: form}}. Layer roles resolve through the PDK's roles (layers.layer)."""
    g = ent.get('geometry') or {}
    env = {k: _v(vals, k) for k in g.get('vars', ())}
    rules = rules if rules is not None else _rules()
    box = lambda fs: tuple(snap(_lin(f, env)) for f in fs)
    out = {'bbox': box(g['bbox']),
           'terms': {t: (_layers.layer(rules, lay), box(fs)) for t, (lay, fs) in g['terms'].items()},
           'shapes': {k: [(_layers.layer(rules, e[0]), box(e[1])) for e in lst] for k, lst in (g.get('shapes') or {}).items()}}
    for k, f in (g.get('values') or {}).items():
        out[k] = snap(_lin(f, env))
    return out


def _kind(ent):
    return 'nmos' if ent.get('legacy_kind', 'nmos') == 'nmos' else 'pmos'


# name -> (function(vals, ent, rules), frame or None (= the role's geometry.frame), terminals probe.check skips)
MODELS = {
    'mos_dgs': (lambda v, e, r: mos_dgs(_kind(e), _v(v, 'w'), int(_v(v, 'nf')), _v(v, 'l')), FRAME_MOS, ()),
    'logic_mos': (lambda v, e, r: logic_mos(_v(v, 'w'), int(_v(v, 'nf')), _v(v, 'l', 0.06)), FRAME_MOS, ()),
    'mim_tab': (lambda v, e, r: mim_tab(_v(v, 'l'), _v(v, 'w')), FRAME_MIM, ('BULK',)),
    'mom': (lambda v, e, r: mom(int(_v(v, 'nv')), int(_v(v, 'nh')), _v(v, 'w'), _v(v, 's'), int(_v(v, 'stm', 1)),
                                int(_v(v, 'spm', 7))), 'mom', ()),
    'res_horizontal': (lambda v, e, r: res_horizontal(_v(v, 'l'), _v(v, 'w')), FRAME_RES, ()),
    'linear': (linear, None, ()),
}


def _rules(rules=None):
    return rules if rules is not None else (_layers.active_rules() or {'pdk': 'demo_a'})


def roles(rules=None):
    r = _layers.roles_of(_rules(rules))
    if r is None:
        raise DeviceModelError('PDK %s has no roles file (data/layout_rules/<pdk>.roles.json)' % _layers.active_pdk())
    return r


def device(role, rules=None):
    """Device role entry of the PDK (``fallback`` resolved, pdkdata.device)."""
    return _pdkdata.device(roles(rules), role)[0]


def kind_role(kind, rules=None):
    """Device role of a physical device kind (design.device: nmos, pmos, cap, res) from the roles' ``legacy_kind``."""
    for role, ent in roles(rules)['devices'].items():
        if ent.get('legacy_kind') == kind:
            return role
    raise DeviceModelError('PDK %s: no device role with legacy_kind %s' % (_rules(rules).get('pdk'), kind))


def cell(kind_or_role, rules=None):
    """PDK cell name of a device kind (nmos, pmos, cap, res) or role (rf_nmos, cap_mim, ...)."""
    r = roles(rules)
    role = kind_or_role if kind_or_role in r['devices'] else kind_role(kind_or_role, rules)
    return device(role, rules)['cell']


def model_of(ent):
    """(function, frame, unchecked terminals) of a device entry's ``geometry_model``."""
    name = ent.get('geometry_model')
    if name not in MODELS:
        raise DeviceModelError('device %s: geometry model %r is not one of %s' % (ent.get('cell'), name, ', '.join(sorted(MODELS))))
    fn, frame, unchecked = MODELS[name]
    return fn, frame or (ent.get('geometry') or {}).get('frame'), unchecked


def geometry(role, vals, rules=None):
    """R0 geometry of a device role's pcell for generic parameters ``vals`` (um / counts) on the rules' PDK."""
    ent = device(role, rules)
    return model_of(ent)[0](vals, ent, _rules(rules))


def framed(frame, role, vals, rules=None):
    """:func:`geometry` for wiring code written for ``frame``; DeviceFrameError when the PDK's model has another."""
    ent = device(role, rules)
    fn, fr, _ = model_of(ent)
    if fr != frame:
        raise DeviceFrameError('%s: device %s (%s, geometry model %s) has terminal frame %s; this block is wired for frame %s '
                               '(no wiring for %s yet)' % (_rules(rules).get('pdk'), role, ent.get('cell'),
                                                           ent.get('geometry_model'), fr, frame, fr))
    return fn(vals, ent, _rules(rules))


def mos(kind, wr, nr, lr):
    """RF MOS (kind nmos / pmos) of the active PDK in FRAME_MOS (the frame of the bank / gm / passive wiring)."""
    return framed(FRAME_MOS, kind_role(kind), {'w': wr, 'nf': nr, 'l': lr})


def mim(lt, wt):
    """MIM capacitor of the active PDK in FRAME_MIM (lt along y, wt along x)."""
    return framed(FRAME_MIM, 'cap_mim', {'l': lt, 'w': wt})


def fmt_param(value, key, ent):
    """Pcell parameter value of a generic parameter by the role's ``param_type``: cdf_string -> '2.6u' / '60n' /
    '4' (strings); float_si -> SI floats (lengths in metres, counts as floats)."""
    pt = ent.get('param_type', 'cdf_string')
    if pt == 'float_si':
        return float(int(round(value))) if key in COUNT_KEYS else fmt_si(value)
    if pt == 'cdf_string':
        return str(int(round(value))) if key in COUNT_KEYS else fmt_um(value)
    raise DeviceModelError('device %s: unknown param_type %s' % (ent.get('cell'), pt))


def pcell_params(role, vals, order, rules=None):
    """{PDK pcell parameter: value} of a device role: the generic keys in ``order`` the role maps (``params``), then its
    ``alias_params`` (pcell parameter -> generic key, e.g. demo_a binding_device sumL / sumW). Keys the PDK lacks are left out."""
    ent = device(role, rules)
    out = {}
    for k in order:
        if k in vals and k in ent['params']:
            out[ent['params'][k]] = fmt_param(vals[k], k, ent)
    for name, k in (ent.get('alias_params') or {}).items():
        out[name] = fmt_param(vals[k], k, ent)
    return out


def parse_param(value, key, ent):
    """Inverse of :func:`fmt_param` (probe / placed parameters -> um or counts)."""
    if key in COUNT_KEYS:
        return int(round(float(value)))
    if ent.get('param_type') == 'float_si':
        return snap(float(value) * 1e6)
    s = str(value)
    if s.endswith('u'):
        return float(s[:-1])
    if s.endswith('n'):
        return float(s[:-1]) / 1000.0
    return float(s)


def role_of_cell(cellname, rules=None):
    """(role, entry) of the PDK device whose pcell is ``cellname``; None when none."""
    for role, ent in roles(rules)['devices'].items():
        if ent.get('available', True) and ent.get('cell') == cellname:
            return role, ent
    return None


def model(cellname, params, rules=None):
    """Geometry of a placed pcell from its parameters (strings or floats as placed / probed) on the rules' PDK."""
    hit = role_of_cell(cellname, rules)
    if hit is None:
        raise KeyError(cellname)
    role, ent = hit
    inv = {v: k for k, v in ent['params'].items()}
    vals = {inv[k]: parse_param(v, inv[k], ent) for k, v in params.items() if k in inv}
    return model_of(ent)[0](vals, ent, _rules(rules))
