"""Channel wiring (layout validation b3): frame-generic block code for the ``channel`` wiring family (wiring.STRATEGIES).

Every coordinate comes from the device model (pcells.geometry: bbox, terminal boxes, the shapes a frame declares) and
the PDK rules (metal widths / spacings, via cuts and enclosures, local wiring levels); nothing is fitted to one PDK.
Conventions (canonical orientations as the fitted blocks: x = 0 the VCO axis):

* Device terminals on level t are joined by **drops**: vertical rects on level t + 1 over the terminal box (a via
  array between them), running to a band or track. A MOS body tie B (a guard-ring strip) is extended past the bbox
  edge it touches and stacked there, outside the pcell, then dropped like the others.
* **Tracks** are horizontal rects in a channel band below the devices of a bank bit (rails on metal1, low tracks on
  level t, net tracks on level t + 2 <= local_top); a drop lands on its own track with a stack and crosses the others
  on its own level only.
* RF straps (gm drain / gate bands) use the gm registry layers (roles top-1 / top-2) and land on the legs (role leg).
* Capacitors with both terminals on the leg layer (frame mim_top_pair) never run under a leg: they sit outside the
  legs (bank) or between them (fixed caps), PLUS joined on the top layer, MINUS taken down to local_top where the
  MINUS terminal overlaps the bottom-plate shape above the MIM body.
"""
import math

from . import layers as _layers, params, pcells, wiring
from .ctx import dev, mos_params, mim_params, res_params
from .geom import Port, union
from .pcells import snap


# ------------------------------------------------------------------------------------------------ rules helpers
def _r(rules=None):
    return rules if rules is not None else (_layers.active_rules() or {})


def L(rules, use):
    return _layers.layer(rules, use)


def idx(rules, use):
    """0-based stack index of a layer (metal1 = 0)."""
    return rules['metals'].index(L(rules, use))


def above(rules, use, n=1):
    return rules['metals'][idx(rules, use) + n]


def local_levels(rules):
    return _layers.layers(rules, 'local_wiring')


def minw(rules, use):
    return rules['metal'][L(rules, use)]['min_width']


def space(rules, use, width=0.0):
    """Spacing next to a shape of ``width`` on a layer: min_space, raised by the layer's own wide_space table, else the
    rules' common one (metal1 .. top-1)."""
    lay = L(rules, use)
    m = rules['metal'][lay]
    sp = m['min_space']
    tab = m.get('wide_space')
    if tab is None and lay != rules['metals'][-1]:
        tab = rules['metal'].get('wide_space') or []
    for thr, v in tab or []:
        if width > thr:
            sp = max(sp, v)
    return sp


def land(rules, lo, hi):
    """Smallest square box a stack lo..hi fits in (every via: one cut + enclosure), and the metal minimum widths."""
    m = rules['metals']
    a, b = sorted((idx(rules, lo), idx(rules, hi)))
    s = max(rules['metal'][m[k]]['min_width'] for k in range(a, b + 1))
    between = _layers.via_between(rules)
    for k in range(a, b):
        v = rules['vias'][between[(m[k], m[k + 1])]]
        s = max(s, v['cut'] + 2 * max(v['enc_lower'], v['enc_upper']))
    return snap(math.ceil(s / 0.01 - 1e-9) * 0.01)


def _ceil(v):
    return snap(math.ceil(v / 0.005 - 1e-6) * 0.005)


# ------------------------------------------------------------------------------------------------ devices
def mos_geo(d, nf=None, rules=None):
    role = wiring.mos_role(d['kind'], rules)
    return role, pcells.geometry(role, {'w': d['w'], 'nf': int(nf or d['nf']), 'l': d['l']}, rules)


def cap_geo(d, rules=None):
    role = wiring.cap_role(d, rules)
    return role, pcells.geometry(role, {'l': d['lt'], 'w': d['wt']}, rules)


def res_geo(d, rules=None):
    return 'res_hi', pcells.geometry('res_hi', {'l': d['l'], 'w': d['w']}, rules)


def xbox(b, ox, oy, orient):
    """Box of a device placed at (ox, oy) R0 / MY / MX / R180."""
    x1, y1, x2, y2 = b
    if orient in ('MY', 'R180'):
        x1, x2 = -x2, -x1
    if orient in ('MX', 'R180'):
        y1, y2 = -y2, -y1
    return (snap(ox + x1), snap(oy + y1), snap(ox + x2), snap(oy + y2))


def origin(bbox, xs, ys, orient='R0'):
    """Origin placing a device's bbox with its lower-left corner at (xs, ys)."""
    if orient in ('MY', 'R180'):
        ox = xs + bbox[2]
    else:
        ox = xs - bbox[0]
    if orient in ('MX', 'R180'):
        oy = ys + bbox[3]
    else:
        oy = ys - bbox[1]
    return snap(ox), snap(oy)


def terms(g, ox, oy, orient):
    return {t: (lay, xbox(b, ox, oy, orient)) for t, (lay, b) in g['terms'].items()}


def _free(span, used, sp):
    """Largest free segment of ``span`` (x1, x2) outside the ``used`` x ranges grown by sp."""
    segs = [tuple(span)]
    for a, b in used:
        out = []
        for s1, s2 in segs:
            if b + sp <= s1 or a - sp >= s2:
                out.append((s1, s2))
                continue
            if a - sp > s1:
                out.append((s1, a - sp))
            if b + sp < s2:
                out.append((b + sp, s2))
        segs = out
    return max(segs, key=lambda s: (round(s[1] - s[0], 6), -s[0])) if segs else None


def body_tie(rules, g, drops=('G', 'S', 'D'), tie='B'):
    """Where a MOS body tie leaves the device (R0 coordinates): the bbox edge the tie strip touches, the free x / y
    segment of the strip outside the drop terminals, the extension rect on the tie layer and the stack box beyond the
    bbox. {'side', 'ext': box, 'stack': box, 'drop_x': (x1, x2)}"""
    bb = g['bbox']
    lay, b = g['terms'][tie]
    # the strip leaves across its long side: a horizontal strip at the top / bottom, a vertical one left / right
    dist = {'T': bb[3] - b[3], 'B': b[1] - bb[1]} if b[2] - b[0] >= b[3] - b[1] else {'L': b[0] - bb[0], 'R': bb[2] - b[2]}
    side = min(sorted(dist), key=lambda k: dist[k])
    dl = above(rules, g['terms'][drops[0]][0])
    s = land(rules, lay, dl)
    sp = space(rules, dl)
    if side in ('T', 'B'):
        seg = _free((b[0], b[2]), [(g['terms'][t][1][0], g['terms'][t][1][2]) for t in drops], sp)
        if seg is None or seg[1] - seg[0] < s:
            raise pcells.DeviceFrameError('body tie %s: no free %.2f um of the strip outside the terminals' % (tie, s))
        x1 = snap(seg[0] + (seg[1] - seg[0] - min(seg[1] - seg[0], 2 * s)) / 2.0)
        x2 = snap(x1 + min(seg[1] - seg[0], 2 * s))
        if side == 'T':
            ext = (x1, b[1], x2, snap(bb[3] + s))
            stk = (x1, bb[3], x2, snap(bb[3] + s))
        else:
            ext = (x1, snap(bb[1] - s), x2, b[3])
            stk = (x1, snap(bb[1] - s), x2, bb[1])
        return {'side': side, 'ext': ext, 'stack': stk, 'drop_x': (x1, x2), 'layer': lay}
    raise pcells.DeviceFrameError('body tie %s on the %s side: the channel wiring takes a tie above or below the device' % (tie, side))


# ------------------------------------------------------------------------------------------------ gm pair
def pair_plan(phys, inst, leg_gap, leg_w, left_net=None, gate_strap_width=None, aligned_drains=False, rules=None):
    """Geometry of a cross-coupled pair (channel wiring); shared by the estimate and the drawing."""
    from . import gm as _gm
    rules = _r(rules)
    P = params.scope('gm', inst)
    devs = sorted(phys['devices'], key=lambda d: d['name'])
    if len(devs) != 2:
        raise ValueError('%s: expected two devices' % inst)
    Ln, Rn = _gm.drain_nets(phys, left_net)
    a = next(d for d in devs if d['nodes']['d'] == Ln)
    b = next(d for d in devs if d['nodes']['d'] == Rn)
    if a['m'] != b['m']:
        raise ValueError('%s: A/B multiplicity differs' % inst)
    role, g = mos_geo(a, rules=rules)
    bb = g['bbox']
    wbox = snap(bb[2] - bb[0])
    gap = _gm.GAP_of(a['kind'], inst)
    halves = a['m']
    if halves % 2 == 0:
        h = halves // 2
        order = [('A', a)] * h + [('B', b)] * h + [('B', b)] * h + [('A', a)] * h
    else:
        order = [('A', a)] * halves + [('B', b)] * halves
    n = len(order)
    total = n * wbox + (n - 1) * gap
    tl = g['terms']['G'][0]
    if {g['terms'][t][0] for t in ('G', 'S', 'D')} != {tl}:
        raise pcells.DeviceFrameError('%s: channel pair needs G, S, D on one layer' % inst)
    dl = above(rules, tl)
    tie = body_tie(rules, g)
    hrf = P('strap_width')
    hgate = _gm.gate_width(gate_strap_width, hrf)
    sg, hb = P('strap_gap'), P('bus_width') / 2.0
    xi, xo = leg_gap / 2.0, leg_gap / 2.0 + leg_w
    top_res = tie['stack'][3] if tie['side'] == 'T' else bb[3]
    bot_res = tie['stack'][1] if tie['side'] == 'B' else bb[1]
    y_dn = snap(bot_res - sg - hrf / 2)
    y_dp = _gm.drain_row(y_dn, hrf, sg, halves, aligned_drains)
    y_bus = snap(y_dp - hrf / 2 - P('bus_gap') - hb)
    src, bulk = a['nodes']['s'], a['nodes']['b']
    split = src != bulk
    y_bulk = snap(y_bus - 2 * hb - _gm.bus_riser_gap(rules, 2 * hb)) if split else y_bus
    y_gn = snap(top_res + sg + hgate / 2)
    y_gp = snap(y_gn + hgate + P('gate_band_gap'))
    dls, gls = [L(rules, x) for x in P('drain_strap_layers')], [L(rules, x) for x in P('gate_strap_layers')]
    nloc = len(local_levels(rules))
    bus_hi = above(rules, dl) if idx(rules, dl) + 1 < nloc else dl
    slots = []
    x = -total / 2.0
    for k, (tag, d) in enumerate(order):
        orient = 'MY' if k < n // 2 else 'R0'
        ox, oy = origin(bb, snap(x), 0.0 + bb[1], orient)
        slots.append((tag, d, orient, ox, 0.0))
        x += wbox + gap
    return {'a': a, 'b': b, 'role': role, 'g': g, 'order': slots, 'n': n, 'total': total, 'halves': halves, 'wbox': wbox,
            'gap': gap, 'tl': tl, 'dl': dl, 'tie': tie, 'hrf': hrf, 'hgate': hgate, 'hb': hb, 'xi': xi, 'xo': xo,
            'y_dn': y_dn, 'y_dp': y_dp, 'y_bus': y_bus, 'y_bulk': y_bulk, 'y_gn': y_gn, 'y_gp': y_gp,
            'straps': {('D', Rn): (dls[1], y_dn), ('D', Ln): (dls[0], y_dp), ('G', Rn): (gls[1], y_gn),
                       ('G', Ln): (gls[0], y_gp)},
            'nets': (Ln, Rn), 'src': src, 'bulk': bulk, 'split': split, 'bus_lo': dl, 'bus_hi': bus_hi,
            'y_top': snap(y_gp + hgate / 2), 'y_bot': snap(y_bulk - hb), 'y_dp_bot': snap(y_dp - hrf / 2),
            'style': 'ABBA' if halves % 2 == 0 else 'AB'}


def pair_ports(pl, layer_of):
    """Ports of the pair plan (layer_of: use -> layer name)."""
    Ln, Rn = pl['nets']
    xi, xo, hb = pl['xi'], pl['xo'], pl['hb']
    ytop, ybot = pl['y_top'], pl['y_dp_bot']
    xb = (-pl['total'] / 2.0, pl['total'] / 2.0)
    ports = {Ln: Port(Ln, layer_of('leg'), (-xo, ybot, -xi, ytop), role='tank'),
             Rn: Port(Rn, layer_of('leg'), (xi, ybot, xo, ytop), role='tank')}
    if pl['split']:
        ports[pl['src']] = Port(pl['src'], pl['bus_hi'], (xb[0], pl['y_bus'] - hb, xb[0] + 1.0, pl['y_bus'] + hb), role='dc')
        ports[pl['bulk']] = Port(pl['bulk'], pl['bus_lo'], (xb[1] - 1.0, pl['y_bulk'] - hb, xb[1], pl['y_bulk'] + hb), role='dc')
    else:
        ports[pl['src']] = Port(pl['src'], pl['bus_hi'], (xb[0], pl['y_bus'] - hb, xb[0] + 1.0, pl['y_bus'] + hb), role='dc')
    for p in ports.values():
        p.rect = tuple(snap(v) for v in p.rect)
    return ports


def pair_cell(ctx, phys, suffix, leg_gap, leg_w, style='AB', left_net=None, gate_strap_width=None, aligned_drains=False):
    """Cross-coupled pair between two legs (channel wiring), the same ports / notes as gm.pair_cell.

    Devices on one row (left half MY, right half R0: on a side-gate frame the drains face the legs), drops on the level
    above the terminals: G up to the gate bands, D down to the drain bands, S down to the source bus, the body tie
    (strip extended past the bbox) down to the bulk bus; bands -> leg pads as gm.pair_cell."""
    rules = ctx.rules
    pl = pair_plan(phys, suffix, leg_gap, leg_w, left_net, gate_strap_width, aligned_drains, rules)
    a, Ln, Rn = pl['a'], pl['nets'][0], pl['nets'][1]
    if style == 'ABBA' and pl['halves'] % 2:
        ctx.limit('%s: ABBA needs the schematic split m=2,nf/2 (graph has m=%d); AB used' % (suffix, pl['halves']))
    if aligned_drains and pl['y_dn'] != pl['y_dp']:
        ctx.limit('%s: aligned_drains needs a single A|B pair (m = %d): drain bands staggered' % (suffix, pl['halves']))
    xi, xo = pl['xi'], pl['xo']
    if pl['total'] / 2.0 + 0.5 > xi:
        ctx.limit('%s width %.2f exceeds the leg gap %.2f' % (suffix, pl['total'], leg_gap))
        raise ValueError('%s does not fit between the legs (%.2f > %.2f)' % (suffix, pl['total'], leg_gap))
    c = ctx.new(ctx.cellname(suffix))
    cellname = pcells.cell(pl['role'])
    tl, dl, hb = pl['tl'], pl['dl'], pl['hb']
    sp = space(rules, dl)
    gin = params.get('gm.gate_band_inset', suffix)
    xs = {k: [] for k in pl['straps']}
    cnt = {}
    src, bulk = pl['src'], pl['bulk']
    for tag, d, orient, ox, oy in pl['order']:
        cnt[d['name']] = cnt.get(d['name'], -1) + 1
        name = d['name'] if pl['halves'] == 1 else '%s_%d' % (d['name'], cnt[d['name']])
        c.pcell(name, cellname, mos_params(d, d['nf']), ox, oy, orient)
        T = terms(pl['g'], ox, oy, orient)
        # gate: drop up to its band
        lay, yy = pl['straps'][('G', d['nodes']['g'])]
        G = T['G'][1]
        c.via(_layers.via(rules, tl, dl), G)
        c.rect(dl, (G[0], G[1], G[2], snap(yy + pl['hgate'] / 2 - gin)))
        c.stack(dl, lay, (G[0], snap(yy - pl['hgate'] / 2 + gin), G[2], snap(yy + pl['hgate'] / 2 - gin)))
        xs[('G', d['nodes']['g'])] += [G[0], G[2]]
        # drain: drop down to its band
        lay, yy = pl['straps'][('D', d['nodes']['d'])]
        D = T['D'][1]
        c.via(_layers.via(rules, tl, dl), D)
        c.rect(dl, (D[0], snap(yy - pl['hrf'] / 2 + gin), D[2], D[3]))
        c.stack(dl, lay, (D[0], snap(yy - pl['hrf'] / 2 + gin), D[2], snap(yy + pl['hrf'] / 2 - gin)))
        xs[('D', d['nodes']['d'])] += [D[0], D[2]]
        # source: drop down to the source bus
        S = T['S'][1]
        c.via(_layers.via(rules, tl, dl), S)
        c.rect(dl, (S[0], snap(pl['y_bus'] - hb), S[2], S[3]), net=src)
        # body tie: strip extended past the bbox, stacked there, dropped to the bulk bus
        t = pl['tie']
        ext, stk = xbox(t['ext'], ox, oy, orient), xbox(t['stack'], ox, oy, orient)
        c.rect(t['layer'], ext)
        c.stack(t['layer'], dl, stk)
        c.rect(dl, (stk[0], snap(pl['y_bulk'] - hb), stk[2], stk[3]), net=bulk)
    # straps and leg landings
    pads = []
    for (t, net), (lay, yy) in pl['straps'].items():
        width = pl['hgate'] if t == 'G' else pl['hrf']
        left = net == Ln
        xl = -xo if left else snap(min(xs[(t, net)]) - 0.3)
        xr = xo if not left else snap(max(xs[(t, net)]) + 0.3)
        c.rect(lay, (xl, yy - width / 2, xr, yy + width / 2))
        pad = (-xo, yy - width / 2, -xi, yy + width / 2) if left else (xi, yy - width / 2, xo, yy + width / 2)
        c.stack(lay, 'leg', pad)
        pads.append({'net': net, 'band': t, 'layer': lay, 'box': pad})
    xb = (-pl['total'] / 2.0, pl['total'] / 2.0)
    yb = pl['y_bus']
    if pl['split']:
        c.rect(pl['bus_hi'], (xb[0], yb - hb, xb[1], yb + hb), net=src)
        for tag, d, orient, ox, oy in pl['order']:
            S = terms(pl['g'], ox, oy, orient)['S'][1]
            c.stack(dl, pl['bus_hi'], (S[0], yb - hb, S[2], yb + hb))
        c.rect(pl['bus_lo'], (xb[0], pl['y_bulk'] - hb, xb[1], pl['y_bulk'] + hb), net=bulk)
    else:
        c.rect(pl['bus_lo'], (xb[0], yb - hb, xb[1], yb + hb), net=src)
        if pl['bus_hi'] != pl['bus_lo']:
            c.stack(pl['bus_lo'], pl['bus_hi'], (xb[0], yb - hb, xb[1], yb + hb))
    for p in pair_ports(pl, c.layer).values():
        c.port(p.name, p.layer, p.rect)
    ytop, ybot = pl['y_top'], pl['y_dp_bot']
    c.rect('leg', (-xo, ybot, -xi, ytop))
    c.rect('leg', (xi, ybot, xo, ytop))
    c.notes.update(y_dp_bot=ybot, y_bot=pl['y_bot'], y_top=ytop, y_bus=yb, width=pl['total'], src=src, bulk=bulk,
                   style=pl['style'], nets=(Ln, Rn), bus_half=hb, leg_pads=pads, strap_width=pl['hrf'], wiring='channel')
    _ = sp
    return c


def pair_estimate(blk, design, nets=None):
    """GM.estimate of a channel pair (blocks.gm)."""
    from .blocks.base import Footprint
    phys = blk.phys_cell(design)
    pl = pair_plan(phys, blk.inst, blk.opts['leg_gap'], blk.opts['leg_w'], blk._left(nets), blk.opts.get('gate_strap_width'),
                   blk.opts.get('aligned_drains', False))
    ports = pair_ports(pl, blk.layer)
    dims = {'width': pl['total'], 'y_top': pl['y_top'], 'y_bot': pl['y_bot'], 'y_bus': pl['y_bus'], 'y_dp_bot': pl['y_dp_bot'],
            'style': pl['style'], 'nets': pl['nets'], 'src': pl['src'], 'bulk': pl['bulk']}
    return Footprint((-pl['xo'], pl['y_bot'], pl['xo'], pl['y_top']), ports, dims,
                     {'est': blk._est(design, pl['total'], pl['hrf'], pl['xi'])})


def pair_width(phys, inst=None):
    """Device row width of a pair (any frame: n model bboxes + gaps)."""
    from . import gm as _gm
    a = sorted(phys['devices'], key=lambda d: d['nodes']['d'] != 'OUTP')[0]
    _, g = mos_geo(a)
    n = 2 * a['m']
    return n * (g['bbox'][2] - g['bbox'][0]) + (n - 1) * _gm.GAP_of(a['kind'], inst)


# ------------------------------------------------------------------------------------------------ bank (per-bit)
TRACKS = ('VSS', 'VDD', 'GATE', 'NET1', 'NET2', 'SW')      # channel band, bottom to top


def _bp(name, inst):
    return params.get('sca.' + name, inst)


def cap_access(rules, g):
    """mim_top_pair access boxes (R0): PLUS bar y range (top layer), MINUS box (MINUS terminal x bottom plate above the
    MIM shape, for a top-1 -> local_top stack: no via under the top plate), the top-metal x extent."""
    pl, mi = g['terms']['PLUS'][1], g['terms']['MINUS'][1]
    top = g['terms']['PLUS'][0]
    try:
        mim = g['shapes']['mim'][0][1]
        bp = g['shapes']['bottom_plate'][0][1]
    except (KeyError, IndexError):
        raise pcells.DeviceFrameError('mim_top_pair wiring needs the shapes mim and bottom_plate in the device geometry')
    wm = mi[2] - mi[0]
    sp = space(rules, top, wm)
    bar = (pl[1], min(pl[3], snap(mi[1] - sp)))
    if bar[1] - bar[0] < minw(rules, top) - 1e-9:
        raise pcells.DeviceFrameError('mim_top_pair: PLUS bar %.3f um tall below the %s minimum width' % (bar[1] - bar[0], top))
    s1 = space(rules, 'top-1')
    mb = (snap(max(mi[0], bp[0])), snap(max(mi[1], mim[3] + s1)), snap(min(mi[2], bp[2])), snap(min(mi[3], bp[3])))
    xm = (min(pl[0], mi[0]), max(pl[2], mi[2]))
    return {'bar': bar, 'minus': mb, 'metal_x': xm, 'wide': wm, 'top': top}


def bank_plan(design, top, bank='CT_MAIN', leg_gap=40.0, leg_w=12.0, record=False, rules=None):
    """Per-bit differential bank in channel wiring (one plan for estimate and drawing). Canonical orientation as
    bitbank: x = 0 the axis, y = 0 the bank bottom, MSB on top, control zone left:

        [bit buses][VDD VSS rails][INV][RBN][RBP] ctrl_gap [P caps .. col1 col0] [leg] [MSW] [leg] [col0 col1 .. N caps]

    Each bit: a channel band at its bottom (tracks VSS VDD GATE NET1 NET2 SW), devices / caps above it. Caps never sit
    under a leg (their terminals are on the leg layer): P caps outside the left leg, N caps outside the right leg;
    PLUS joined per row on the top layer into the leg, MINUS per row on local_top to a joiner under the leg that drops
    to NET2 (P) / NET1 (N)."""
    from . import bitbank
    rules = _r(rules)
    P = lambda n: _bp(n, bank)
    xi, xo = leg_gap / 2.0, leg_gap / 2.0 + leg_w
    bits = bitbank.bits_of(design, top, bank)
    cells = design['cells']
    loc = local_levels(rules)
    # levels: terminal layer of the switch, drop above it, net tracks above the drop (<= local_top)
    msw0 = dev(cells[bits[0][1]], 'MSW')
    _, g0 = mos_geo(msw0, rules=rules)
    tl = g0['terms']['G'][0]
    dl = above(rules, tl)
    if idx(rules, dl) + 1 >= len(loc):
        raise pcells.DeviceFrameError('%s: channel bank needs a track level above %s within the local levels (%s)'
                                      % (rules.get('pdk'), dl, '-'.join((loc[0], loc[-1]))))
    trk = above(rules, dl)
    ltop = loc[-1]
    lay = {'VSS': loc[0], 'VDD': loc[0], 'GATE': tl, 'NET1': trk, 'NET2': trk, 'SW': tl}
    tw = land(rules, loc[0], trk)                # one cut of every via a drop lands with
    tsp = max(space(rules, l_) for l_ in set(lay.values()))
    ty = {}
    for k, t in enumerate(TRACKS):
        ty[t] = (snap(tsp + k * (tw + tsp)), snap(tsp + k * (tw + tsp) + tw))
    Hc = snap(tsp + len(TRACKS) * (tw + tsp))
    yc = snap(Hc + tsp)                         # device / cap bboxes start here (bit coordinates)
    jw = land(rules, dl, ltop)
    jm = space(rules, dl)                       # joiner under the leg, a drop-level spacing inside its outer edge
    jx = {'P': (snap(-xo + jm), snap(-xo + jm + jw)), 'N': (snap(xo - jm - jw), snap(xo - jm))}
    # caps: one geometry for the whole bank (bits share the columns)
    cps = [dev(cells[name], 'CP') for _, name, _ in bits]
    cp0 = cps[0]
    if any((d['lt'], d['wt']) != (cp0['lt'], cp0['wt']) for d in cps):
        raise ValueError('%s: channel bank draws one capacitor geometry for every bit' % bank)
    crole, gc = cap_geo(cp0, rules)
    acc = cap_access(rules, gc)
    cb = gc['bbox']
    cw, chh = snap(cb[2] - cb[0]), snap(cb[3] - cb[1])
    cgap = P('cbm_gap')
    lsp = space(rules, acc['top'], acc['wide'])
    gap_cl = _ceil(max(P('switch_mim_gap'), lsp - (cb[2] - acc['metal_x'][1])))
    m_max = max(d['m'] for d in cps)
    C = P('cap_columns')
    auto = C == 'auto'
    if auto:
        hw = P('array_half_width_max')
        C = 1
        while C * 2 <= m_max and 2 * C * cw + (2 * C - 1) * cgap <= hw + 1e-9:
            C *= 2
        if record:
            params.current().set_auto('sca.cap_columns', C, inst=bank)
    C = max(1, min(int(C), m_max))
    col_left = {j: snap(-xo - gap_cl - (j + 1) * cw - j * cgap) for j in range(C)}       # P side, R0 bbox left
    cap_left = col_left[C - 1]
    pitch_r = snap(chh + cgap)
    # switch slot (between the legs), INV, resistors per bit
    out = {'bits': {}, 'xi': xi, 'xo': xo, 'C': C, 'tl': tl, 'dl': dl, 'trk': trk, 'ltop': ltop, 'lay': lay, 'ty': ty,
           'tw': tw, 'Hc': Hc, 'yc': yc, 'jx': jx, 'crole': crole, 'gc': gc, 'acc': acc, 'cw': cw, 'ch': chh,
           'cgap': cgap, 'gap_cl': gap_cl, 'col_left': col_left, 'cap_left': cap_left, 'pitch_r': pitch_r,
           'kind': 'mim', 'shift': 0.0, 'single': False}
    sgap = P('dnw_gap')
    x_ctrl = snap(cap_left - P('ctrl_gap'))
    sw_need = 0.0
    lefts = []
    y = 0.0
    for k, name, sub in bits:
        u = cells[name]
        msw, cp = dev(u, 'MSW'), dev(u, 'CP')
        rbp, rbn = dev(u, 'RBP'), dev(u, 'RBN')
        inv_sub = next(s for s in u['subs'] if s['name'] == 'INV')
        inv = cells[inv_sub['cell']]
        srole, gs = mos_geo(msw, rules=rules)
        sbb = gs['bbox']
        sw_w = snap(msw['m'] * (sbb[2] - sbb[0]) + (msw['m'] - 1) * sgap)
        sw_need = max(sw_need, sw_w)
        tie_s = body_tie(rules, gs)
        sw_h = snap((tie_s['stack'][3] if tie_s['side'] == 'T' else sbb[3]) - sbb[1])
        # resistors (copies side by side), RBP right, RBN left of it
        _, gr = res_geo(rbp, rules)
        rb = gr['bbox']
        rdrop = snap(land(rules, loc[0], dl) + 2 * space(rules, dl) + P('rpo_gap'))
        rpitch = snap(rb[2] - rb[0] + rdrop)
        xr = {}
        x = x_ctrl
        for nm, d in (('RBP', rbp), ('RBN', rbn)):
            for j in range(d['m']):
                x = snap(x - rpitch)
                xr[(nm, j)] = x                 # slot left edge (drop room on the left of the bbox)
        x_inv_r = snap(x - P('inverter_gap'))
        mn, mp = dev(inv, 'MN'), dev(inv, 'MP')
        _, gn = mos_geo(mn, rules=rules)
        _, gp = mos_geo(mp, rules=rules)
        iw = snap((gn['bbox'][2] - gn['bbox'][0]) + sgap + (gp['bbox'][2] - gp['bbox'][0]))
        x_inv = snap(x_inv_r - iw)
        lefts.append(snap(x_inv - P('strip_margin')))
        tie_n = body_tie(rules, gn)
        inv_h = max(snap((tie_n['stack'][3] if tie_n['side'] == 'T' else gn['bbox'][3]) - gn['bbox'][1]),
                    snap(body_tie(rules, gp)['stack'][3] - gp['bbox'][1]))
        rows = int(math.ceil(cp['m'] / float(C)))
        caps_h = snap(rows * chh + (rows - 1) * cgap)
        res_h = snap(rb[3] - rb[1] + land(rules, loc[0], dl))
        H = _ceil(yc + max(caps_h, sw_h, inv_h, res_h) + cgap)
        out['bits'][k] = {'name': name, 'sub': sub, 'msw': msw, 'cp': cp, 'cn': dev(u, 'CN'), 'rbp': rbp, 'rbn': rbn,
                          'inv': inv, 'inv_cell': inv_sub['cell'], 'mn': mn, 'mp': mp, 'gs': gs, 'srole': srole,
                          'sw_w': sw_w, 'xr': xr, 'gr': gr, 'x_inv': x_inv, 'iw': iw, 'rows': rows, 'm': cp['m'],
                          'H': H, 'y': None}
        y = snap(y + H)
    height = y
    yy = 0.0
    for k in sorted(out['bits']):
        out['bits'][k]['y'] = yy
        yy = snap(yy + out['bits'][k]['H'])
    x_L = min(lefts)
    xv = {}
    o, w_, s_ = P('supply_rail_offset'), max(P('supply_rail_width'), land(rules, loc[0], ltop)), P('supply_rail_space')
    s_ = max(s_, space(rules, ltop))
    xv['VSS'] = (snap(x_L - o - w_), snap(x_L - o))
    xv['VDD'] = (snap(xv['VSS'][0] - s_ - w_), snap(xv['VSS'][0] - s_))
    bw = max(P('bitbus_width'), land(rules, tl, ltop))
    bpitch = max(P('bitbus_pitch'), snap(bw + space(rules, ltop)))
    keys = ['B%d' % k for k in sorted(out['bits'])]
    xb0 = snap(xv['VDD'][0] - P('bitbus_offset'))
    xbus = {b: snap(xb0 - bpitch * j) for j, b in enumerate(keys)}
    x_left = snap(min(xbus.values()) - bw / 2.0)
    x_right = snap(-cap_left)
    out.update(height=height, x_L=x_L, xv=xv, xbus=xbus, bw=bw, x_left=x_left, x_right=x_right, sw_need=sw_need,
               leg_gap_min=snap(sw_need + 1.0), core_left=cap_left, x_ctrl=x_ctrl, rail_w=w_)
    out['bbox'] = (x_left, 0.0, x_right, height)
    return out


def bank_gap_min(design, top, bank='CT_MAIN', rules=None):
    """Leg-gap lower bound of a channel bank: the widest switch slot + 0.5 um each side (caps sit outside the legs)."""
    from . import bitbank
    rules = _r(rules)
    cells = design['cells']
    sgap = _bp('dnw_gap', bank)
    need = 0.0
    for _, name, _ in bitbank.bits_of(design, top, bank):
        msw = dev(cells[name], 'MSW')
        _, g = mos_geo(msw, rules=rules)
        need = max(need, msw['m'] * (g['bbox'][2] - g['bbox'][0]) + (msw['m'] - 1) * sgap)
    return snap(need + 1.0)


def _drop(c, rules, tl, dl, tbox, y_to, net=None):
    """Via tl -> dl over a terminal box and a drop on dl from the box to y_to."""
    c.via(_layers.via(rules, tl, dl), tbox)
    c.rect(dl, (tbox[0], min(tbox[1], y_to), tbox[2], max(tbox[3], y_to)), net=net)


def _land(c, rules, dl, layer, x, ty):
    """Drop (x range on dl) lands on a track (layer, y range ty)."""
    c.stack(dl, layer, (x[0], ty[0], x[1], ty[1]))


def _mos_drops(c, rules, pl, g, ox, oy, orient, to):
    """Drops of one MOS (channel wiring) to its tracks: to = {'G': track, 'S': track, 'D': track, 'B': track}.
    Returns {terminal: drop x range}."""
    tl, dl, ty, lay = pl['tl'], pl['dl'], pl['ty'], pl['lay']
    T = terms(g, ox, oy, orient)
    xs = {}
    for t in ('G', 'S', 'D'):
        b = T[t][1]
        y_to = ty[to[t]][0]
        _drop(c, rules, tl, dl, b, y_to)
        _land(c, rules, dl, lay[to[t]], (b[0], b[2]), ty[to[t]])
        xs[t] = (b[0], b[2])
    tie = body_tie(rules, g)
    ext, stk = xbox(tie['ext'], ox, oy, orient), xbox(tie['stack'], ox, oy, orient)
    c.rect(tie['layer'], ext)
    c.stack(tie['layer'], dl, stk)
    tb = ty[to['B']]
    c.rect(dl, (stk[0], tb[0], stk[2], stk[3]))
    _land(c, rules, dl, lay[to['B']], (stk[0], stk[2]), tb)
    xs['B'] = (stk[0], stk[2])
    return xs


def inv_cell(ctx, pl, b, suffix):
    """INV of a channel bank bit (local x = 0 the left bbox edge of MN, y = the bit coordinates): MN | MP, drops to the
    bit's tracks; ports IN (SW track), OUT (GATE track), VSS / VDD (rails)."""
    name = ctx.cellname(suffix)
    if name in ctx.cells:
        return ctx.cells[name]
    rules = ctx.rules
    c = ctx.new(name)
    mn, mp = b['mn'], b['mp']
    rn, gn = mos_geo(mn, rules=rules)
    rp, gp = mos_geo(mp, rules=rules)
    yc = pl['yc']
    oxn, oyn = origin(gn['bbox'], 0.0, yc)
    xp = snap(gn['bbox'][2] - gn['bbox'][0] + _bp('dnw_gap', 'CT_MAIN'))
    oxp, oyp = origin(gp['bbox'], xp, yc)
    c.pcell('MN', pcells.cell(rn), mos_params(mn), oxn, oyn)
    c.pcell('MP', pcells.cell(rp), mos_params(mp), oxp, oyp)
    xn = _mos_drops(c, rules, pl, gn, oxn, oyn, 'R0', {'G': 'SW', 'D': 'GATE', 'S': 'VSS', 'B': 'VSS'})
    xq = _mos_drops(c, rules, pl, gp, oxp, oyp, 'R0', {'G': 'SW', 'D': 'GATE', 'S': 'VDD', 'B': 'VDD'})
    ty, lay = pl['ty'], pl['lay']
    x1 = snap(min(v[0] for v in list(xn.values()) + list(xq.values())))
    x2 = snap(max(v[1] for v in list(xn.values()) + list(xq.values())))
    pieces = {'SW': (xn['G'], xq['G']), 'GATE': (xn['D'], xq['D']), 'VSS': (xn['S'], xn['B']), 'VDD': (xq['S'], xq['B'])}
    for t, (a, bb) in pieces.items():
        c.rect(lay[t], (min(a[0], bb[0]), ty[t][0], max(a[1], bb[1]), ty[t][1]))
    c.port('IN', lay['SW'], (min(xn['G'][0], xq['G'][0]), ty['SW'][0], max(xn['G'][1], xq['G'][1]), ty['SW'][1]))
    c.port('OUT', lay['GATE'], (min(xn['D'][0], xq['D'][0]), ty['GATE'][0], max(xn['D'][1], xq['D'][1]), ty['GATE'][1]))
    c.port('VSS', lay['VSS'], (min(xn['S'][0], xn['B'][0]), ty['VSS'][0], max(xn['S'][1], xn['B'][1]), ty['VSS'][1]))
    c.port('VDD', lay['VDD'], (min(xq['S'][0], xq['B'][0]), ty['VDD'][0], max(xq['S'][1], xq['B'][1]), ty['VDD'][1]))
    c.notes.update(x_left=x1, x_right=x2, drops={'MN': xn, 'MP': xq})
    return c


def _names(d, m):
    return [d['name'] if m == 1 else '%s_%d' % (d['name'], i) for i in range(m)]


def ctb_cell(ctx, pl, k, bank='CT_MAIN'):
    """One bit cell (channel wiring) drawn from the bank plan."""
    rules = ctx.rules
    b = pl['bits'][k]
    sfx = b['name'][len(ctx.top) + 1:]
    c = ctx.new(ctx.cellname(sfx))
    tl, dl, trk, ltop, ty, lay = pl['tl'], pl['dl'], pl['trk'], pl['ltop'], pl['ty'], pl['lay']
    yc, xi, xo = pl['yc'], pl['xi'], pl['xo']
    ext = {t: [] for t in TRACKS}           # x ranges each track must cover
    # -------- switch copies, centred between the legs
    gs, msw = b['gs'], b['msw']
    sbb = gs['bbox']
    sgap = _bp('dnw_gap', bank)
    x = snap(-b['sw_w'] / 2.0)
    for j, nm in enumerate(_names(msw, msw['m'])):
        ox, oy = origin(sbb, x, yc)
        c.pcell(nm, pcells.cell(b['srole']), mos_params(msw), ox, oy)
        xs = _mos_drops(c, rules, pl, gs, ox, oy, 'R0', {'G': 'GATE', 'S': 'NET2', 'D': 'NET1', 'B': 'VSS'})
        for t, tr in (('G', 'GATE'), ('S', 'NET2'), ('D', 'NET1'), ('B', 'VSS')):
            ext[tr].append(xs[t])
        x = snap(x + sbb[2] - sbb[0] + sgap)
    # -------- caps: P (R0) outside the left leg, N (MY) outside the right leg
    gc, acc = pl['gc'], pl['acc']
    cb = gc['bbox']
    C, m, rows = pl['C'], b['m'], b['rows']
    slots = [(r, j) for r in range(rows) for j in range(C)][:m]
    nP, nN = _names(b['cp'], m), _names(b['cn'], m)
    cpar = mim_params(b['cp'])
    ccell = pcells.cell(pl['crole'])
    row_x = {}
    for i, (r, j) in enumerate(slots):
        ys = snap(yc + r * pl['pitch_r'])
        xl = pl['col_left'][j]
        ox, oy = origin(cb, xl, ys)
        c.pcell(nP[i], ccell, cpar, ox, oy, 'R0')
        oxn, oyn = origin(cb, snap(-xl - pl['cw']), ys, 'MY')
        c.pcell(nN[i], ccell, mim_params(b['cn']), oxn, oyn, 'MY')
        row_x.setdefault(r, []).append((xbox(acc['minus'], ox, oy, 'R0'), xbox(acc['minus'], oxn, oyn, 'MY'),
                                        xbox(gc['terms']['PLUS'][1], ox, oy, 'R0'), oy))
    jx = pl['jx']
    ytop_j = {}
    for r, lst in row_x.items():
        oy = lst[0][3]
        bar = (snap(oy + acc['bar'][0]), snap(oy + acc['bar'][1]))
        pmin = min(e[2][0] for e in lst)
        c.rect(acc['top'], (pmin, bar[0], -xi, bar[1]))                  # P: PLUS bar into the left leg
        c.rect(acc['top'], (xi, bar[0], snap(-pmin), bar[1]))            # N: mirrored
        mbP = [e[0] for e in lst]
        mbN = [e[1] for e in lst]
        yb = (mbP[0][1], mbP[0][3])
        for bx in mbP + mbN:
            c.stack('top-1', ltop, bx)
        c.rect(ltop, (min(bx[0] for bx in mbP), yb[0], jx['P'][1], yb[1]))
        c.rect(ltop, (jx['N'][0], yb[0], max(bx[2] for bx in mbN), yb[1]))
        for s in ('P', 'N'):
            c.stack(dl, ltop, (jx[s][0], yb[0], jx[s][1], yb[1]))
            ytop_j[s] = max(ytop_j.get(s, yb[1]), yb[1])
    for s, tr in (('P', 'NET2'), ('N', 'NET1')):
        c.rect(dl, (jx[s][0], ty[tr][0], jx[s][1], ytop_j[s]))
        _land(c, rules, dl, lay[tr], jx[s], ty[tr])
        ext[tr].append(jx[s])
    # -------- bias resistors (vertical, copies side by side): PLUS tab down to SW, MINUS extended left, dropped
    rrole = 'res_hi'
    gr = b['gr']
    rbb = gr['bbox']
    lres = gr['terms']['PLUS'][0]
    s_l = land(rules, lres, dl)
    for nm, d, tr in (('RBP', b['rbp'], 'NET2'), ('RBN', b['rbn'], 'NET1')):
        for j in range(d['m']):
            label = d['name'] + '_P%d' % (j + 1) if j else d['name']
            xs = b['xr'][(nm, j)]
            ox, oy = origin(rbb, snap(xs + s_l + 2 * space(rules, dl)), yc)
            inst = c.pcell(label, pcells.cell(rrole), res_params(d), ox, oy)
            if j:
                inst.parallel_of = d['name']
            T = terms(gr, ox, oy, 'R0')
            pb, mb = T['PLUS'][1], T['MINUS'][1]
            cx = snap((pb[0] + pb[2]) / 2.0)
            tab = (snap(cx - s_l / 2.0), ty['SW'][0], snap(cx + s_l / 2.0), pb[3])
            c.rect(lres, tab)
            c.stack(lres, lay['SW'], (tab[0], ty['SW'][0], tab[2], ty['SW'][1]))
            ext['SW'].append((tab[0], tab[2]))
            dx = (snap(ox + rbb[0] - space(rules, dl) - s_l), snap(ox + rbb[0] - space(rules, dl)))
            c.rect(lres, (dx[0], mb[1], mb[2], mb[3]))
            stk = (dx[0], mb[1], dx[1], snap(mb[1] + s_l))
            c.rect(lres, stk)
            c.stack(lres, dl, stk)
            c.rect(dl, (dx[0], ty[tr][0], dx[1], stk[3]))
            _land(c, rules, dl, lay[tr], dx, ty[tr])
            ext[tr].append(dx)
    # -------- inverter
    icell = inv_cell(ctx, pl, b, b['inv_cell'][len(ctx.top) + 1:])
    c.inst('INV', icell, b['x_inv'], 0.0)
    for p_, tr in (('IN', 'SW'), ('OUT', 'GATE'), ('VSS', 'VSS'), ('VDD', 'VDD')):
        bx = icell.ports[p_][1]
        ext[tr].append((snap(bx[0] + b['x_inv']), snap(bx[2] + b['x_inv'])))
    # -------- tracks: bus / rail ends from the bank plan
    hb = pl['bw'] / 2.0
    xbk = pl['xbus']['B%d' % k]
    ext['SW'].append((snap(xbk - hb), snap(xbk + hb)))
    ext['VSS'].append(pl['xv']['VSS'])
    ext['VDD'].append(pl['xv']['VDD'])
    for t in TRACKS:
        if ext[t]:
            c.rect(lay[t], (min(a for a, _ in ext[t]), ty[t][0], max(bb for _, bb in ext[t]), ty[t][1]))
    c.port('SW', lay['SW'], (snap(xbk - hb), ty['SW'][0], snap(xbk + hb), ty['SW'][1]))
    c.port('VSS', lay['VSS'], (pl['xv']['VSS'][0], ty['VSS'][0], pl['xv']['VSS'][1], ty['VSS'][1]))
    c.port('VDD', lay['VDD'], (pl['xv']['VDD'][0], ty['VDD'][0], pl['xv']['VDD'][1], ty['VDD'][1]))
    c.notes.update(H=b['H'], rows=rows, cols=min(C, m), mims=m, switch_copies=msw['m'], x_L=pl['x_L'], wiring='channel')
    return c


def build_bank(ctx, leg_gap, leg_w, bank='CT_MAIN'):
    """Bit cells and the bank cell of a channel bank; returns (bank cell, report) like bitbank.build_bank."""
    pl = bank_plan(ctx.phys, ctx.top, bank, leg_gap, leg_w, record=True, rules=ctx.rules)
    rules = ctx.rules
    c = ctx.new(ctx.cellname(bank))
    ltop, tl, ty = pl['ltop'], pl['tl'], pl['ty']
    rail = pl['lay']['VSS']
    hb = pl['bw'] / 2.0
    for k in sorted(pl['bits']):
        b = pl['bits'][k]
        cell = ctb_cell(ctx, pl, k, bank)
        y = b['y']
        c.inst(b['sub']['name'], cell, 0.0, y)
        xb = pl['xbus']['B%d' % k]
        c.stack(tl, ltop, (snap(xb - hb), snap(y + ty['SW'][0]), snap(xb + hb), snap(y + ty['SW'][1])))
        for net in ('VSS', 'VDD'):
            a, bb = pl['xv'][net]
            c.stack(rail, ltop, (a, snap(y + ty[net][0]), bb, snap(y + ty[net][1])))
    H = pl['height']
    for bname, x in pl['xbus'].items():
        k = int(bname[1:])
        ytop = snap(pl['bits'][k]['y'] + ty['SW'][1])
        c.rect(ltop, (snap(x - hb), 0.0, snap(x + hb), ytop))
        c.port(bname, ltop, (snap(x - hb), 0.0, snap(x + hb), 0.3))
    for net, (a, bb) in pl['xv'].items():
        c.rect(ltop, (a, 0.0, bb, H))
        c.port(net, ltop, (a, 0.0, bb, 0.3))
    xi, xo = pl['xi'], pl['xo']
    c.rect('leg', (-xo, 0.0, -xi, H))
    c.port('P', 'leg', (-xo, 0.0, -xi, H), role='tank')
    c.rect('leg', (xi, 0.0, xo, H))
    c.port('N', 'leg', (xi, 0.0, xo, H), role='tank')
    c.notes.update(H=None, n=len(pl['bits']), height=H, x_left=pl['x_left'], xbus=pl['xbus'], xi=xi, xo=xo, x_L=pl['x_L'],
                   x_right=pl['x_right'], core_left=pl['core_left'], shift=0.0,
                   bit_heights={'B%d' % k: b['H'] for k, b in pl['bits'].items()}, wiring='channel')
    rep = {'style': ctx.report.get('bank_style', 'per-bit'), 'wiring': 'channel',
           'bits': {('B%d' % k): {'height_um': b['H'], 'rows': b['rows'], 'cols': min(pl['C'], b['m']),
                                  'mims_per_side': b['m'], 'switch_copies': b['msw']['m']} for k, b in pl['bits'].items()},
           'height_um': round(H, 3), 'cap_columns': pl['C'], 'capacitor_kind': pl['kind'], 'core_left_um': pl['core_left'],
           'levels': {'tracks': dict(pl['lay']), 'drop': pl['dl'], 'cap_minus': pl['ltop'], 'cap_plus': pl['acc']['top']},
           'control_zone_um': round(pl['x_ctrl'] - pl['x_left'], 3)}
    return c, rep


def bank_estimate(blk, design, s, leg_gap, leg_w, nets=None):
    """SCA estimate of a channel bank (ports and dims as SCA._estimate_bits)."""
    from .blocks.base import Footprint
    pl = bank_plan(design, design['top'], blk.inst, leg_gap, leg_w)
    hb = pl['bw'] / 2.0
    H = pl['height']
    ltop = pl['ltop']
    ports = {'P': Port('P', blk.layer('leg'), (-pl['xo'], 0.0, -pl['xi'], H), role='tank'),
             'N': Port('N', blk.layer('leg'), (pl['xi'], 0.0, pl['xo'], H), role='tank')}
    for b, x in pl['xbus'].items():
        ports[b] = Port(b, ltop, (snap(x - hb), 0.0, snap(x + hb), 0.3), role='ctrl')
    for net, (a, bb) in pl['xv'].items():
        ports[net] = Port(net, ltop, (a, 0.0, bb, 0.3), role='dc')
    for p in ports.values():
        if nets and p.name in nets:
            p.net = nets[p.name]
    dims = {'shift': 0.0, 'bit_heights': {'B%d' % k: b['H'] for k, b in pl['bits'].items()}, 'cap_columns': pl['C'],
            'core_left': pl['core_left'], 'rows': len(pl['bits']), 'height': H, 'x_L': pl['x_L'], 'x_L_own': pl['x_L'],
            'x_left': pl['x_left'], 'xbus': pl['xbus'], 'xi': pl['xi'], 'xo': pl['xo'], 'x_right': pl['x_right'], 'spec': s,
            'leg_gap_min': pl['leg_gap_min'], 'wiring': 'channel'}
    return Footprint(pl['bbox'], ports, dims)


# ------------------------------------------------------------------------------------------------ fixed caps
def fixed_cap_width(d, rules=None):
    """Leg gap a fixed capacitor between the legs needs (channel wiring): the cap bbox, and its top-layer metal kept the
    (wide) spacing away from the leg of the other net."""
    rules = _r(rules)
    _, g = cap_geo(d, rules)
    acc = cap_access(rules, g)
    cb = g['bbox']
    half_m = max(abs(acc['metal_x'][0] - (cb[0] + cb[2]) / 2.0), abs(acc['metal_x'][1] - (cb[0] + cb[2]) / 2.0))
    return snap(max(cb[2] - cb[0], 2 * (half_m + space(rules, acc['top'], acc['wide']))))


def fixed_caps_plan(devs, y_top, xi, xo, left_net='OUTP', rules=None):
    """Fixed capacitors across the legs, stacked downwards from y_top (channel wiring): the cap centred on the axis
    (R0 when its PLUS is the left-leg net, else MY), PLUS strap on the top layer at the PLUS bar height into its leg,
    MINUS strap at the MINUS terminal height into the other leg (both terminals are on the leg layer)."""
    rules = _r(rules)
    y = y_top
    out = []
    boxes = []
    for d in devs:
        role, g = cap_geo(d, rules)
        acc = cap_access(rules, g)
        cb = g['bbox']
        cw = cb[2] - cb[0]
        lp = d['nodes']['p'] == left_net
        orient = 'R0' if lp else 'MY'
        ys = snap(y - (cb[3] - cb[1]))
        ox, oy = origin(cb, snap(-cw / 2.0), ys, orient)
        pl = xbox(g['terms']['PLUS'][1], ox, oy, orient)
        mi = xbox(g['terms']['MINUS'][1], ox, oy, orient)
        bar = (snap(oy + acc['bar'][0]), snap(oy + acc['bar'][1]))
        if lp:
            sp_, sm_ = (-xo, bar[0], pl[2], bar[1]), (mi[0], mi[1], xo, mi[3])
        else:
            sp_, sm_ = (pl[0], bar[0], xo, bar[1]), (-xo, mi[1], mi[2], mi[3])
        out.append({'d': d, 'role': role, 'orient': orient, 'ox': ox, 'oy': oy, 'plus': sp_, 'minus': sm_, 'layer': acc['top']})
        boxes += [xbox(cb, ox, oy, orient), sp_, sm_]
        y = snap(ys - params.get('fixed_caps.row_gap'))
    return {'caps': out, 'boxes': boxes, 'y_next': y}


def fixed_caps(c, devs, y_top, xi, xo, left_net='OUTP'):
    pl = fixed_caps_plan(devs, y_top, xi, xo, left_net, c.rules)
    for e in pl['caps']:
        d = e['d']
        c.pcell(d['name'], pcells.cell(e['role']), mim_params(d), e['ox'], e['oy'], e['orient'])
        c.rect(e['layer'], e['plus'])
        c.rect(e['layer'], e['minus'])
    return pl['y_next']


# ------------------------------------------------------------------------------------------------ DECAP column
def decap_column_plan(kind, unit, rows, rules=None):
    """passive.decap_column_plan for a channel MIM (both terminals on the top layer): rows of units R0, a VDD strap left
    (PLUS pieces at the PLUS bar height), a VSS strap right (MINUS pieces at the MINUS terminal height), both on the top
    layer, kept the (wide) top-layer spacing from the other terminal's metal; ports on top-1 at the top (VDD) and
    bottom (VSS) bands as the fitted column (engine/frame.decap joins them)."""
    rules = _r(rules)
    hb, gb = params.get('decap.bar_width'), 2.0
    yu0 = hb + gb
    d = {'lt': unit['lt'], 'wt': unit['wt']}
    role, g = cap_geo(d, rules)
    acc = cap_access(rules, g)
    cb = g['bbox']
    top = acc['top']
    sp = space(rules, top, acc['wide'])
    vw = max(params.get('decap.vdd_strap_width'), minw(rules, top))
    sw = max(params.get('decap.vss_strap_extra'), minw(rules, top))
    xv = (snap(acc['metal_x'][0] - sp - vw), snap(acc['metal_x'][0] - sp))
    xs = (snap(acc['metal_x'][1] + sp), snap(acc['metal_x'][1] + sp + sw))
    hm = snap(cb[3] - cb[1])
    pitch = snap(hm + params.get('decap.row_gap'))
    P = {'kind': kind, 'unit': dict(unit), 'rows': int(rows), 'hb': hb, 'gb': gb, 'yu0': yu0, 'hm': hm, 'pitch': pitch,
         'x0': min(xv[0], cb[0]), 'x1': max(xs[1], cb[2]), 'xv': xv, 'xs': xs, 'bb': cb, 'role': role, 'acc': acc,
         'wiring': 'channel'}
    yu1 = snap(yu0 + (int(rows) - 1) * pitch + hm)
    H = snap(yu1 + gb + hb)
    P.update(yu1=yu1, H=H, w=snap(P['x1'] - P['x0']), ys=[snap(yu0 + k * pitch) for k in range(int(rows))],
             vport=(xv[0], snap(H - hb), xv[1], H), sport=(xs[0], 0.0, xs[1], hb))
    boxes = [(xv[0], yu0, xv[1], H), (xs[0], 0.0, xs[1], yu1)]
    for y in P['ys']:
        boxes.append((cb[0], y, cb[2], y + hm))
    P['bbox'] = union(boxes)
    return P


def decap_column(ctx, name, plan):
    """Draw a channel DECAP column (:func:`decap_column_plan`); device names C0.. bottom-up."""
    c = ctx.new(name)
    cb, acc, top = plan['bb'], plan['acc'], plan['acc']['top']
    g = pcells.geometry(plan['role'], {'l': plan['unit']['lt'], 'w': plan['unit']['wt']})
    xv, xs = plan['xv'], plan['xs']
    for k, ys in enumerate(plan['ys']):
        dd = dict(plan['unit'], name='C%d' % k)
        ox, oy = origin(cb, cb[0], ys)
        c.pcell(dd['name'], pcells.cell(plan['role']), mim_params(dd), ox, oy, 'R0')
        T = terms(g, ox, oy, 'R0')
        c.rect(top, (xv[0], snap(oy + acc['bar'][0]), T['PLUS'][1][2], snap(oy + acc['bar'][1])))
        mi = T['MINUS'][1]
        c.rect(top, (mi[0], mi[1], xs[1], mi[3]))
    c.rect(top, (xv[0], plan['yu0'], xv[1], plan['H']))
    c.rect(top, (xs[0], 0.0, xs[1], plan['yu1']))
    c.stack(top, 'top-1', plan['vport'])
    c.stack(top, 'top-1', plan['sport'])
    c.port('VDD', 'top-1', plan['vport'])
    c.port('VSS', 'top-1', plan['sport'])
    c.notes.update(height=plan['H'], width=plan['w'], x_left=plan['x0'], x_right=plan['x1'], rows=plan['rows'], kind=plan['kind'],
                   wiring='channel')
    return c


# ------------------------------------------------------------------------------------------------ source rows
def src_row_plan(d, x0, y0, copies=None, rules=None):
    """Current-source row (channel wiring): m pcells R0 from bbox left x0, device origin y0; D drops down to the D bus
    (track level), S and body-tie drops past it to the S bus (drop level), G drops up to the G bus (track level)."""
    from . import passive as _p
    rules = _r(rules)
    if d['nodes']['b'] != d['nodes']['s']:
        raise ValueError('%s: source rows assume B == S' % d['name'])
    P = params.scope('src_row', d['name'])
    role, g = mos_geo(d, rules=rules)
    bb = g['bbox']
    tl = g['terms']['G'][0]
    dl = above(rules, tl)
    trk = above(rules, dl) if idx(rules, dl) + 1 < len(local_levels(rules)) else dl
    tie = body_tie(rules, g)
    hb, bg, hg = P('bus_width') / 2.0, P('bus_gap'), P('gate_bus_width') / 2.0
    top_res = tie['stack'][3] if tie['side'] == 'T' else bb[3]
    bot_res = tie['stack'][1] if tie['side'] == 'B' else bb[1]
    y_d = snap(y0 + bot_res - bg - hb)
    y_s = snap(y_d - hb - bg - hb)
    y_g = snap(y0 + top_res + bg + hg)
    gap = _p.row_gap(d['kind'], d['name'])
    wbox = bb[2] - bb[0]
    slots = []
    x = x0
    for k in _p.copy_range(d, copies):
        ox, oy = origin(bb, snap(x), snap(y0 + bb[1]))
        slots.append((k, ox, oy))
        x += wbox + gap
    xl = slots[0][1] + bb[0]
    xr = slots[-1][1] + bb[2]
    return {'role': role, 'g': g, 'tl': tl, 'dl': dl, 'trk': trk, 'tie': tie, 'hb': hb, 'hg': hg, 'y_d': y_d, 'y_s': y_s,
            'y_g': y_g, 'slots': slots, 'xl': snap(xl), 'xr': snap(xr),
            'ports': {'D': (trk, (snap(xl), y_d - hb, snap(xr), y_d + hb)), 'S': (dl, (snap(xl), y_s - hb, snap(xr), y_s + hb)),
                      'G': (trk, (snap(xl), y_g - hg, snap(xr), y_g + hg))},
            'box': (snap(xl), snap(y_s - hb), snap(xr), snap(y_g + hg))}


def src_row(c, d, x0, y0, names=None, copies=None):
    """passive.src_row in channel wiring (:func:`src_row_plan`); returns the same dict (ports, box, y_d, y_s, y_g)."""
    rules = c.rules
    pl = src_row_plan(d, x0, y0, copies, rules)
    g, tl, dl, trk = pl['g'], pl['tl'], pl['dl'], pl['trk']
    hb, hg = pl['hb'], pl['hg']
    for k, ox, oy in pl['slots']:
        name = d['name'] if d['m'] == 1 else '%s_%d' % (d['name'], k)
        c.pcell(name, pcells.cell(pl['role']), mos_params(d), ox, oy, 'R0')
        T = terms(g, ox, oy, 'R0')
        D, G, S = T['D'][1], T['G'][1], T['S'][1]
        _drop(c, rules, tl, dl, D, pl['y_d'] - hb)
        c.stack(dl, trk, (D[0], pl['y_d'] - hb, D[2], pl['y_d'] + hb))
        _drop(c, rules, tl, dl, G, pl['y_g'] + hg)
        c.stack(dl, trk, (G[0], pl['y_g'] - hg, G[2], pl['y_g'] + hg))
        _drop(c, rules, tl, dl, S, pl['y_s'] - hb)
        t = pl['tie']
        ext, stk = xbox(t['ext'], ox, oy, 'R0'), xbox(t['stack'], ox, oy, 'R0')
        c.rect(t['layer'], ext)
        c.stack(t['layer'], dl, stk)
        c.rect(dl, (stk[0], pl['y_s'] - hb, stk[2], stk[3]))
    out = {}
    for k, (lay, b) in pl['ports'].items():
        c.rect(lay, b)
        out[k] = (c.layer(lay), b)
    return {'ports': out, 'box': pl['box'], 'y_d': pl['y_d'], 'y_s': pl['y_s'], 'y_g': pl['y_g'], 'wiring': 'channel'}


def src_row_below_height(d, rules=None):
    """Height a channel source row needs above its device origin (the tie stack, bus gap and G bus)."""
    rules = _r(rules)
    P = params.scope('src_row', d['name'])
    _, g = mos_geo(d, rules=rules)
    tie = body_tie(rules, g)
    top_res = tie['stack'][3] if tie['side'] == 'T' else g['bbox'][3]
    return top_res + P('bus_gap') + P('gate_bus_width')


# ------------------------------------------------------------------------------------------------ source-row links
def row_channel(eng, row):
    """True when the source row ``row`` (a placed SourceRow) uses the channel wiring."""
    d = eng.placed[row].block._dev(eng.phys)
    return wiring.channel([wiring.mos_role(d['kind'], eng.rules)], eng.rules, 'source row')


def _strap_layer(rules, bus_layer):
    """Strap level of the source-row links: the level above a bus (demo_a M4 -> M5), the bus itself at the top."""
    return above(rules, bus_layer) if idx(rules, bus_layer) + 1 < len(rules['metals']) - 1 else bus_layer


def tail_link(eng, spec, ports, box):
    """src_row.tail_link in channel wiring: the pair source bus and the row D bus (both on their track level) joined by
    straps one level up: one along each bus (stacked onto it), two vertical ones outside the pair and the row."""
    top, rules = eng.top, eng.rules
    g = eng.placed[spec['gm']]
    db = ports['D']
    net = g.dims['src']
    yb = g.t.y + g.dims['y_bus']
    hw = g.dims['width'] / 2.0
    blay = eng.placed[spec['gm']].fp.ports[net].layer if net in eng.placed[spec['gm']].fp.ports else L(rules, 'top-2')
    dlay = eng.placed[spec['row']].fp.ports['D'].layer
    sl = _strap_layer(rules, blay)
    hb = params.get('gm.bus_width', spec['gm']) / 2.0
    xe = snap(max(hw, -db[0], db[2]) + params.get('route.S.tail_strap_gap'))
    ov = params.get('route.S.tail_strap_overhang')
    ts = max(params.get('assembly.tail_strap_width') - 0.5, minw(rules, sl))
    top.rect(sl, (-xe - ov, yb - hb, xe + ov, yb + hb), net=net)
    top.stack(blay, sl, (snap(g.t.x - hw), yb - hb, snap(g.t.x + hw), yb + hb))
    top.rect(sl, (-xe - ov, db[1], xe + ov, db[3]), net=net)
    top.stack(dlay, sl, db)
    for x in (-xe, xe):
        top.rect(sl, (x - 0.5 if x > 0 else x - ts, db[1], x + ts if x > 0 else x + 0.5, yb + hb), net=net)
    return {'net': net, 'strap_x': [round(-xe, 3), round(xe, 3)], 'wiring': 'channel', 'layer': sl}


def head_link(eng, spec, ports, box):
    """src_row.head_link in channel wiring: the pair (GM_P) source bus -> the side row's D bus on a strap one level
    above the bus (stacked onto both); the pair bulk bus -> the row S bus on the same level at the bulk bus height."""
    top, rules = eng.top, eng.rules
    g = eng.placed[spec['gm']]
    db, sb = ports['D'], ports['S']
    net = g.dims['src']
    n = g.dims
    yb = g.t.y + n['y_bus']
    right = (box[0] + box[2]) / 2.0 > g.t.x
    sg = 1.0 if right else -1.0
    gp = eng.placed[spec['gm']].fp.ports
    blay = gp[net].layer
    sl = _strap_layer(rules, blay)
    hb = params.get('gm.bus_width', spec['gm']) / 2.0
    x0_ = g.t.x + sg * (n['width'] / 2.0 - 1.0)
    xd_ = db[0] + 1.0 if right else db[2] - 1.0
    lo_hi = lambda a, b: (min(a, b), max(a, b))
    xa, xb = lo_hi(x0_, xd_)
    top.rect(sl, (xa, yb - hb, xb, yb + hb), net=net)
    top.stack(blay, sl, (min(x0_, x0_ - sg), yb - hb, max(x0_, x0_ - sg), yb + hb))
    yd = (min(db[1], yb - hb), max(db[3], yb + hb))
    top.rect(sl, (xd_ - 1.0 if right else xd_, yd[0], xd_ if right else xd_ + 1.0, yd[1]), net=net)
    top.stack(eng.placed[spec['row']].fp.ports['D'].layer, sl, (xd_ - 1.0 if right else xd_, db[1], xd_ if right else xd_ + 1.0, db[3]))
    bulk = n['bulk']
    out = {'net': net, 'bulk': bulk, 'side': 'right' if right else 'left', 'wiring': 'channel', 'layer': sl}
    if spec.get('bulk', True) and bulk != net and bulk in gp:
        bp = gp[bulk]
        br = g.box(bp.rect)
        yk = (br[1] + br[3]) / 2.0
        hk = (br[3] - br[1]) / 2.0
        xs_ = sb[0] + 1.0 if right else sb[2] - 1.0
        xb0 = g.t.x + sg * (n['width'] / 2.0 - 1.0)
        # one level below the pair's bulk bus (the terminal level: free outside the device bboxes; the channel routes
        # between the rows use the drop / track levels): out of the pair at the bulk bus height, down / up just outside
        # the pair edge to the row's S bus height, along it onto the S bus end
        bl = rules['metals'][max(0, idx(rules, bp.layer) - 1)]
        pe = g.t.x + sg * n['width'] / 2.0                       # pair edge facing the row
        w2 = max(minw(rules, bl), hk)
        xg = snap(pe + sg * (space(rules, bl) + w2 / 2.0))
        xa, xb = lo_hi(xb0, xg)
        top.rect(bl, (xa, yk - hk, xb, yk + hk), net=bulk)
        top.stack(bp.layer, bl, (min(xb0, xb0 - sg), yk - hk, max(xb0, xb0 - sg), yk + hk))
        ysb = (sb[1] + sb[3]) / 2.0
        top.rect(bl, (xg - w2 / 2.0, min(ysb, yk) - hk, xg + w2 / 2.0, max(ysb, yk) + hk), net=bulk)
        xc = (xs_ - 1.0, xs_) if right else (xs_, xs_ + 1.0)
        xa, xb = lo_hi(xg, xs_)
        top.rect(bl, (min(xa, xc[0]), sb[1], max(xb, xc[1]), sb[3]), net=bulk)
        top.stack(eng.placed[spec['row']].fp.ports['S'].layer, bl, (xc[0], sb[1], xc[1], sb[3]))
    return out


# ------------------------------------------------------------------------------------------------ bias resistor
def draw_resistor(cell, d, x, y, orient='R0', name=None, vertical_sign=1, first_copy=0):
    """ctx.draw_resistor for a res_vertical frame: the graph multiplicity as parallel pcells side by side along x
    (bbox width + sca.rpo_gap apart; ``vertical_sign`` -1 places the copies leftwards), the first body's lower-left
    corner at (x, y); m > 1: two bars on the terminal layer join the PLUS (bottom) and MINUS (top) terminals."""
    rules = cell.rules
    name = name or d['name']
    role, g = res_geo(d, rules)
    bb = g['bbox']
    pitch = snap(bb[2] - bb[0] + params.get('sca.rpo_gap'))
    tp, tm = g['terms']['PLUS'], g['terms']['MINUS']
    ends = {'PLUS': [], 'MINUS': []}
    for row in range(d['m']):
        index = first_copy + row
        label = name + '_P%d' % (index + 1) if index else name
        ox = snap(x + row * pitch * vertical_sign)
        placed = cell.pcell(label, pcells.cell(role), res_params(d), ox, y, orient)
        if index:
            placed.parallel_of = name
        ends['PLUS'].append(placed.box(tp[1]))
        ends['MINUS'].append(placed.box(tm[1]))
    if d['m'] > 1:
        for t, lay in (('PLUS', tp[0]), ('MINUS', tm[0])):
            bs = ends[t]
            cell.rect(lay, (min(b[0] for b in bs), min(b[1] for b in bs), max(b[2] for b in bs), max(b[3] for b in bs)))
    return ends
