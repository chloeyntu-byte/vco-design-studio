"""Capacitor unit: one PDK capacitor with its terminal escapes, shared by the bank generators (sca / bitbank / aux_bank),
the fixed capacitors and the DECAP module (round 2, docs/LAYOUT.md "Layout rules (round 2)", BRIEF CAP1/CAP2).

    cap_unit(ctx, kind, geo, nets) -> Cell
    cap_unit_footprint(kind, geo) -> (w, h, terms)

* ``kind``: 'mom' (demo_a binding_device, the default capacitor of new projects) | 'mim' (binding_device, option).
* ``geo``: the device geometry as the graph carries it (SI metres: MOM {nv, nh, w, s, stm, spm}, MIM {l, w, mimflag})
  or as the physical design carries it (um: MOM {nv, nh, w, s, stm, spm}, MIM {lt, wt, mimflag}); optional 'name'
  (pcell instance name, default 'C0'). The unit draws one device: m copies are placed by the caller.
* ``nets``: {'PLUS': net, 'MINUS': net, 'BULK': net}.
* The returned Cell has ports PLUS / MINUS / BULK (BULK = the MINUS port when both nets are equal: the shield is tied
  to MINUS inside the unit), ``bbox()`` = outline with its lower-left corner at (0, 0), ``keepouts`` (layer -> boxes the
  router must not cross: the capacitor body on every metal it uses, the shield / well), ``notes`` (body box, kind,
  pcell origin). ``cap_unit_footprint`` returns the same numbers without building any geometry.

MOM unit (binding_device, pcells.mom): PLUS bar (top edge of the body, start metal) extended up into an escape pad, MINUS bar
(bottom edge) down into another; each pad is a via stack from the start metal to ``port_layer`` (default M7: every
metal the capacitor uses is reachable, M8 / M9 stay with the inductor and the RF straps). The body uses M1-M7: no
other net may cross it below M8 (keepouts). BULK (poly shield, M1 strips left / right of the body): tied to the MINUS
pad when BULK == MINUS (rail capacitors, DECAP), else joined by an M1 bar under the MINUS pad (port BULK, M1).
Pad height 0.8 um (one VIA7 row when the stack reaches M8), pad-to-body gap 0.3 um (outside the pcell bbox).
"""
from ..geom import Cell, Port
from ..pcells import fmt_um, snap
from .. import layers as _lr, pcells

PAD_H = 0.8          # escape pad height (VIA7 0.36 + 2 x 0.08 fits; VIA1..6 fit from 0.18)
PAD_GAP = 0.3        # body bar edge -> pad (beyond the pcell bbox: 0.16)
BULK_BAR = 0.4       # M1 shield bar under the MINUS pad (BULK != MINUS)
DEFAULT_PORT_LAYER = 'M7'


def _mom_geo(geo):
    w, s = float(geo.get('w', 0.1)), float(geo.get('s', 0.1))
    if w < 1e-3:                       # graph parameters in metres
        w, s = w * 1e6, s * 1e6
    return {'nv': int(geo['nv']), 'nh': int(geo['nh']), 'w': round(w, 4), 's': round(s, 4),
            'stm': int(geo.get('stm', 1)), 'spm': int(geo.get('spm', 7))}


def mom_params(geo, rules=None):
    """Pcell parameters of the PDK MOM (role cap_mom; demo_a binding_device nv, nh, w, sp, StartMn, StopMn CDF strings)."""
    g = _mom_geo(geo)
    return pcells.pcell_params('cap_mom', g, ('nv', 'nh', 'w', 's', 'stm', 'spm'), rules)


def _mim_geo(geo):
    if 'lt' in geo:
        return {'lt': float(geo['lt']), 'wt': float(geo['wt']), 'mimflag': int(geo.get('mimflag', 3))}
    return {'lt': round(float(geo['l']) * 1e6, 4), 'wt': round(float(geo['w']) * 1e6, 4), 'mimflag': int(geo.get('mimflag', 3))}


def _layers(lo, hi):
    a, b = int(lo[1:]), int(hi[1:])
    return ['M%d' % k for k in range(min(a, b), max(a, b) + 1)]


def _mom_plan(geo, tied, port_layer):
    """Local geometry (pcell origin at (ox, oy)) of a MOM unit; every box in the unit frame (bbox lower-left 0, 0)."""
    port_layer = _lr.active_layer(port_layer)      # a layer role (bitbank BANK_PORT_LAYER) -> the PDK name
    g = _mom_geo(geo)
    pc = pcells.framed('mom', 'cap_mom', g)        # the PDK's MOM (a PDK without one: DeviceFrameError, not its fallback)
    W, H = pc['body']
    y_min = -PAD_GAP - PAD_H if tied else -PAD_GAP - PAD_H - PAD_GAP - BULK_BAR
    ox, oy = 0.79, snap(-y_min)
    sl = 'M%d' % g['stm']
    T = lambda b: (snap(b[0] + ox), snap(b[1] + oy), snap(b[2] + ox), snap(b[3] + oy))
    plus_pad = T((0.0, H + PAD_GAP, W, H + PAD_GAP + PAD_H))
    minus_pad = T((0.0, -PAD_GAP - PAD_H, W, -PAD_GAP))
    plan = {'g': g, 'pc': pc, 'ox': ox, 'oy': oy, 'W': W, 'H': H, 'start': sl,
            'plus_ext': T((0.0, H - 0.18, W, H + PAD_GAP + PAD_H)), 'minus_ext': T((0.0, -PAD_GAP - PAD_H, W, 0.18)),
            'plus_pad': plus_pad, 'minus_pad': minus_pad,
            'bulk_strips': [T(b) for _, b in pc['shapes']['bulk_strips']],
            'body': T((0.0, 0.0, W, H)), 'nw': T(pc['shapes']['nw'][0][1])}
    if tied:
        plan['bulk_ext'] = [T((-0.63, -PAD_GAP - PAD_H, -0.5, 0.0)), T((W + 0.5, -PAD_GAP - PAD_H, W + 0.63, 0.0))]
        plan['bulk_bar'] = T((-0.63, -PAD_GAP - PAD_H, W + 0.63, -PAD_GAP))
        plan['bulk_port'] = (port_layer, minus_pad)
    else:
        yb = -PAD_GAP - PAD_H - PAD_GAP - BULK_BAR
        plan['bulk_ext'] = [T((-0.63, yb, -0.5, 0.0)), T((W + 0.5, yb, W + 0.63, 0.0))]
        plan['bulk_bar'] = T((-0.63, yb, W + 0.63, yb + BULK_BAR))
        plan['bulk_port'] = ('M1', plan['bulk_bar'])
    top = snap(oy + H + PAD_GAP + PAD_H)
    plan['bbox'] = (0.0, 0.0, snap(ox + W + 0.79), max(top, snap(oy + H + 0.16)))
    plan['terms'] = {'PLUS': (port_layer, plus_pad), 'MINUS': (port_layer, minus_pad), 'BULK': plan['bulk_port']}
    return plan


def _mim_plan(geo):
    g = _mim_geo(geo)
    pc = pcells.mim(g['lt'], g['wt'])
    fp = pc['footprint']                       # M8 body + tabs (the CTMDMY marker is a keepout, not the outline)
    ox, oy = -fp[0], -fp[1]
    T = lambda b: (snap(b[0] + ox), snap(b[1] + oy), snap(b[2] + ox), snap(b[3] + oy))
    terms = {k: (lay, T(b)) for k, (lay, b) in pc['terms'].items()}
    return {'g': g, 'pc': pc, 'ox': ox, 'oy': oy, 'terms': terms, 'bbox': (0.0, 0.0, snap(fp[2] - fp[0]), snap(fp[3] - fp[1])),
            'marker': T(pc['bbox']), 'nw': T(pc['shapes']['nw'][0][1])}


def cap_unit_footprint(kind, geo, nets=None, port_layer=DEFAULT_PORT_LAYER):
    """(w, h, terms) of cap_unit(kind, geo, nets) without geometry: terms {PLUS|MINUS|BULK: (layer, box)} in the unit
    frame (lower-left of the outline at 0, 0). nets: only BULK == MINUS matters (default: tied, the rail case)."""
    if kind == 'mom':
        tied = nets is None or nets.get('BULK') == nets.get('MINUS')
        p = _mom_plan(geo, tied, port_layer)
    elif kind == 'mim':
        p = _mim_plan(geo)
    else:
        raise ValueError("cap_unit kind must be 'mom' or 'mim', got %r" % (kind,))
    b = p['bbox']
    return b[2] - b[0], b[3] - b[1], dict(p['terms'])


def cap_unit(ctx, kind, geo, nets, port_layer=DEFAULT_PORT_LAYER):
    """One capacitor unit as a Cell (see the module docstring). ``ctx``: the layout build context (rules, top name);
    the cell is not registered in ctx.cells: the caller instantiates it (hierarchy) or merges it (flat)."""
    rules = ctx.rules
    top = getattr(ctx, 'top', 'CAP')
    name = geo.get('name', 'C0')
    nets = dict(nets or {})
    if kind == 'mom':
        tied = nets.get('BULK') == nets.get('MINUS')
        p = _mom_plan(geo, tied, port_layer)
        g = p['g']
        c = Cell('%s_CAPU_MOM_%dx%d_%s%s' % (top, g['nv'], g['nh'], 'T' if tied else 'S', port_layer), rules)
        c.pcell(name, pcells.cell('cap_mom', rules), mom_params(g, rules), p['ox'], p['oy'], 'R0')
        sl = p['start']
        c.rect(sl, p['plus_ext'], net=nets.get('PLUS'))
        c.rect(sl, p['minus_ext'], net=nets.get('MINUS'))
        if _layers(sl, port_layer) != [sl]:
            c.stack(sl, port_layer, p['plus_pad'], net=nets.get('PLUS'))
            c.stack(sl, port_layer, p['minus_pad'], net=nets.get('MINUS'))
        for b in p['bulk_ext']:
            c.rect('M1', b, net=nets.get('BULK'))
        c.rect('M1', p['bulk_bar'], net=nets.get('BULK'))
        c.port('PLUS', port_layer, p['plus_pad'], net=nets.get('PLUS'), role='tank')
        c.port('MINUS', port_layer, p['minus_pad'], net=nets.get('MINUS'), role='tank')
        c.port('BULK', p['bulk_port'][0], p['bulk_port'][1], net=nets.get('BULK'), role='dc')
        for m in _layers(sl, 'M%d' % g['spm']):
            c.keepout(m, p['body'])
        c.keepout('NW', p['nw'])
        c.notes.update(kind='mom', body=p['body'], origin=(p['ox'], p['oy']), geo=g, tied=tied, port_layer=port_layer)
        return c
    if kind == 'mim':
        p = _mim_plan(geo)
        g = p['g']
        c = Cell('%s_CAPU_MIM_%s_%s_%d' % (top, fmt_um(g['lt']), fmt_um(g['wt']), g['mimflag']), rules)
        c.pcell(name, pcells.cell('cap', rules),
                pcells.pcell_params('cap_mim', {'l': g['lt'], 'w': g['wt'], 'mimflag': g['mimflag']}, ('l', 'w', 'mimflag'), rules),
                p['ox'], p['oy'], 'R0')
        for t, (lay, b) in p['terms'].items():
            c.port(t, lay, b, net=nets.get(t), role='tank' if t != 'BULK' else 'dc')
        # the CTMDMY marker (10 um around the body) carries the mimflag: no MIM of another flavour inside it;
        # M5-M7 under the body would turn it into mimcap_um (bitbank: M4 is allowed under a MIM)
        c.keepout('CTMDMY', p['marker'])
        for m in ('M5', 'M6', 'M7', 'M8'):
            c.keepout(m, p['nw'])
        c.notes.update(kind='mim', origin=(p['ox'], p['oy']), geo=g)
        return c
    raise ValueError("cap_unit kind must be 'mom' or 'mim', got %r" % (kind,))


_ = Port
