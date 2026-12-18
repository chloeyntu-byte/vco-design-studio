"""Frame and power rules shared by every template v2 structure (round 2, user items 1, 2, 3, 13).

Four pieces, run by engine/core.py in this order:

* :func:`ring`        AP ground ring: symmetric about the vertical axis of the main magnetic (the shield's ``of``),
  ``assembly.ring_width`` wide (20 um), its inner edge ``assembly.ring_coil_gap`` (30 um) above and beside the coil
  outline, the bottom side below every module (the template's ``frame.ring.box`` is what the content needs; the
  sides take the larger half-width of both sides and are mirrored). Publishes the ``ring`` anchor: ``box``, ``w``,
  ``x1 y1 x2 y2``, the VSS landing strips ``bottom top left right`` (inner part of each side) and the VDD ring
  centre lines ``vdd_x1 vdd_x2 vdd_y1 vdd_y2``.
* :func:`vdd_trunks`  VDD ring right under the AP ring (outer ``assembly.vdd_ring_width`` of each side, layer
  ``assembly.vdd_ring_layer``, M9 by default: the thick metal under AP), injected as four trunks
  ``VDD.ring_top / ring_bottom / ring_left / ring_right`` of the VDD net so that template links land on it.
* :func:`stitch`      vertical shorts: every VDD wire on a lower layer that runs under the VDD ring gets via plates up
  to it (a template trunk or strap ending under the ring is joined to it without a link of its own).
* :func:`decap`       DECAP module (one column cell, ``<TOP>_DECAP``, instanced once per column) filling the free space
  beside the legs (vertical range = the leg span, columns full height, from the ring side inwards, both sides): unit
  size and count follow the free area, not the schematic. PLUS -> top M8 bar -> VDD ring, MINUS -> bottom M8 bar ->
  ring landing strip (only local wires). The configuration goes to ``report['decap']`` (layout receipt): the LVS
  source writes the DECAP subcircuit from it (lvs_cdl.write(decap=...)).
* :func:`pgs_strap`   PGS centre to the ring: low metal (M2) up the coil axis out of the coil, then (axis above
  occupied) a jog outside the coil and up / sideways to the ring; tail coils: away from their lead opening.

The VSS landing strips leave the outer part of each ring side to the VDD ring (M9 under AP): a VSS stack to AP lands
in the strip, a VDD wire under the ring reaches the VDD ring; nothing crosses the other.
"""
import copy
import math

from .. import layers as _layers, params
from ..geom import NetShort, PCell, Cell, union
from ..pcells import snap
from .expr import Box
from .router import RouteError

_D = params.declare
_D('assembly.ring_coil_gap', 30.0, lo=5.0, hi=200.0, cat=('area', 'C'),
   doc='main coil outline to the AP ring inner edge, above and on both sides (round 2 rule 1)')
_D('assembly.ring_tail_gap', 2.0, lo=0.005, hi=200.0, cat=('area', 'DRC'),
   doc='tail coil (L_TAIL*) body to the AP ring inner edge (user rule 2026-12-01: no 30 um for the tail coil, only no '
       'contact + DRC). Default = M9.S (2 um): the VSS landing strip under the inner part of the AP ring carries M9 '
       'pads up to the inner edge (landing inset may be 0), so 2 um keeps M9.S to them; to the M9 VDD ring it is then '
       '2 + landing strip + VDD ring space >= M9.S. Used by the ringfit ring (launch layout ring, plan --interface)')
_D('assembly.ring_symmetric', 1, lo=0, hi=1, kind='int', cat=('area',),
   doc='1: AP ring mirrored about the main magnetic axis (round 2 rule 1); 0: the template box as drawn')
_D('assembly.vdd_ring_width', 10.0, lo=0.0, hi=12.0, cat=('R', 'area'),
   doc='VDD ring under the outer part of the AP ring (0: no VDD ring; <= M9 max width; <= ring width - vdd_ring_space - 6 um so that one RV cut lands in the VSS strip: plan ring.landing)')
_D('assembly.vdd_ring_layer', 'supply_ring', kind='str', cat=('R',), doc='VDD ring layer: functional use / layer role / layer name (supply_ring: the thick metal under the ground ring)')
_D('assembly.vdd_ring_space', 2.0, lo=2.0, hi=10.0, cat=('DRC',), doc='VDD ring to the VSS landing strip (M9.S)')
_D('assembly.pgs_exit_gap', 4.0, lo=1.0, hi=50.0, cat=('area',), doc='PGS strap: coil outline to the jog (axis occupied)')
_D('decap.unit_sizes', '50,40,30,25,20,15,12', kind='str', cat=('C', 'area'),
   doc='DECAP unit side candidates (um, square MIM): the size giving the largest total area in the free space wins')
_D('decap.column_gap', 2.0, lo=1.0, hi=20.0, cat=('DRC', 'area'), doc='gap between two DECAP columns')
_D('decap.clearance', 3.0, lo=1.0, hi=50.0, cat=('DRC', 'area'), doc='DECAP column to any other shape (same MIM flavour)')
_D('decap.bar_width', 6.5, lo=6.0, hi=12.0, cat=('R',), doc='DECAP PLUS / MINUS collector bars (M8) to the rings')
_D('decap.kind', 'auto', kind='str', cat=('C',), auto="the design's DECAP device (capacitor decap = mom | mim)",
   doc='DECAP unit kind: mom (binding_device via blocks.capunit) | mim | auto')
_D('decap.enable', 1, lo=0, hi=1, kind='int', cat=('C',), doc='1: fill the free space with DECAP columns (design has DECAP)')


def P(path):
    return params.get(path)


# ---------------------------------------------------------------------------------------------------------- ring

def main_magnetic(eng):
    fr = eng.T.get('frame') or {}
    of = (fr.get('shield') or {}).get('of')
    if of and of in eng.placed:
        return eng.placed[of]
    return next((p for p in eng.placed.values() if p.gen == 'magnetic'), None)


def coil_box(p):
    E = p.dims.get('body_extent')
    if not E:
        return Box(p.box(p.fp.bbox))
    return Box(p.box((-E, -E, E, E)))


# hierarchy split, `launch layout ring` (layout.ringfit): the AP ring box computed from the Flux Passive_TOP outline
# (contract 15(c)); None = the template rule below. Set only for the duration of one build (cli.build ring_box=).
RING_OVERRIDE = None


def ring(eng, spec):
    """The ``ring`` anchor (see module doc)."""
    need = Box([eng.val(v) for v in spec['box']])
    pad = float(getattr(eng, 'decap_pad', 0.0) or 0.0)
    if pad:                     # frame.decap_grow: room for the DECAP target (engine.core.build), both sides alike
        need = Box((snap(need.x1 - pad), need.y1, snap(need.x2 + pad), need.y2))
    w = float(eng.val(spec.get('width', 'assembly.ring_width')))
    g = P('assembly.ring_coil_gap')
    mag = main_magnetic(eng)
    x1, y1, x2, y2 = need
    rep = {'need': [round(v, 3) for v in need]}
    if pad:
        rep['decap_grow_um'] = pad
    if mag is not None and P('assembly.ring_symmetric'):
        cb = coil_box(mag)
        cx = snap(cb.cx)
        half = max(cx - need.x1, need.x2 - cx, cb.x2 - cx + g + w)
        x1, x2 = cx - half, cx + half
        y2 = max(need.y2, cb.y2 + g + w)
        y1 = min(need.y1, cb.y1 - g - w)
        rep.update(axis_x=cx, coil=[round(v, 3) for v in cb], half_width=round(half, 3))
    if RING_OVERRIDE is not None:
        ob = [snap(v) for v in RING_OVERRIDE]
        if ob[0] > need.x1 + 1e-6 or ob[1] > need.y1 + 1e-6 or ob[2] < need.x2 - 1e-6 or ob[3] < need.y2 - 1e-6:
            raise RouteError('ring', 'ring override %s does not enclose the Active need box %s' % (ob, list(need)))
        x1, y1, x2, y2 = ob
        rep['override'] = ob
    box = Box(tuple(snap(v) for v in (x1, y1, x2, y2)))
    x1, y1, x2, y2 = box
    vw = P('assembly.vdd_ring_width')
    vs = P('assembly.vdd_ring_space')
    lw = w - vw - vs if vw > 0 else w
    land = landing_report(eng.rules, w, vw, vs, lw)
    if vw > 0 and lw < land['via_min_um'] - 1e-6:
        raise RouteError('ring', 'landing strip %.2f um (ring %.2f - VDD ring %.2f - space %.2f) < %.2f um (one %s cut): '
                         'assembly.vdd_ring_width <= %.2f um at this ring width' % (
                             lw, w, vw, vs, land['via_min_um'], land['via'], land['vdd_ring_width_max_um']))
    o = w - lw                  # outer part (VDD ring + space)
    a = {'box': box, 'w': w, 'x1': x1, 'y1': y1, 'x2': x2, 'y2': y2,
         'in_x1': x1 + w, 'in_x2': x2 - w, 'in_y1': y1 + w, 'in_y2': y2 - w, 'lw': lw, 'land_need': land['via_min_um'],
         # VSS landing strips (inner part of each side; the corners stay to the VDD ring)
         'bottom': Box((x1 + o, y1 + o, x2 - o, y1 + w)), 'top': Box((x1 + o, y2 - w, x2 - o, y2 - o)),
         'left': Box((x1 + o, y1 + o, x1 + w, y2 - o)), 'right': Box((x2 - w, y1 + o, x2 - o, y2 - o)),
         # full sides (AP drawing)
         'side_bottom': Box((x1, y1, x2, y1 + w)), 'side_top': Box((x1, y2 - w, x2, y2)),
         'side_left': Box((x1, y1, x1 + w, y2)), 'side_right': Box((x2 - w, y1, x2, y2)),
         'vdd_w': vw, 'vdd_layer': _layers.layer(eng.rules, P('assembly.vdd_ring_layer')),
         'vdd_x1': x1 + vw / 2.0, 'vdd_x2': x2 - vw / 2.0, 'vdd_y1': y1 + vw / 2.0, 'vdd_y2': y2 - vw / 2.0}
    # the ground ring as drawn: the full width, or (VDD ring on a layer above the ring layer: every stack onto the VDD
    # ring passes the ring layer) only the landing strips, the outer VDD band kept free on the ring layer (layout validation b3)
    a['draw_box'], a['draw_w'] = box, w
    rl = _layers.layer(eng.rules, 'coil_ring')
    mets = eng.rules['metals']
    if vw > 0 and a['vdd_layer'] in mets and rl in mets and mets.index(a['vdd_layer']) > mets.index(rl):
        a['draw_box'], a['draw_w'] = Box((x1 + o, y1 + o, x2 - o, y2 - o)), lw
        rep['ring_beside_vdd'] = {'box': [round(v, 3) for v in a['draw_box']], 'width': lw}
    eng.report['ring'] = dict(rep, box=[round(v, 3) for v in box], width=w, landing_strip=lw, vdd_ring_width=vw, landing=land)
    eng.anchors['ring'] = a
    return a


def landing_report(rules, w, vw, vs, lw):
    """VSS landing margins of the ring (api 1.6.1, plan ``ring.landing``): a VSS stack lands on AP through RV inside the
    landing strip (ring width - VDD ring - VDD ring space). ``via_min_um`` = one RV cut + enclosures; the router keeps
    ``route.*.landing_inset`` inside both strip edges and reduces it towards 0 only when the cut would not fit
    (``inset_used_um``). ``margin_um`` = strip - 2 x inset used - via_min (>= 0: the landing is drawn);
    ``vdd_ring_width_max_um`` = ring width - space - via_min (the largest VDD ring that still leaves one cut);
    ``vdd_ring_width_range_um`` = the legal range at this ring width (registry bounds included);
    ``vdd_ring_width_headroom_um`` = max - this VDD ring width."""
    rv = _layers.layer(rules, 'via_coil_ring')         # the via a VSS stack lands on the ring through
    v = rules['vias'][rv]
    need = round(v['cut'] + 2 * max(v.get('enc_lower', 0.0), v.get('enc_upper', 0.0)), 3)
    ins = params.get('route.*.landing_inset', 'VSS')
    used = strip_inset({'lw': lw, 'land_need': need}) if ins == 0.5 else (
        ins if lw - 2 * ins >= need - 1e-6 else max(0.0, round((lw - need) / 2.0, 3)))
    hi = params.REGISTRY['assembly.vdd_ring_width'].hi
    vmax = round(w - vs - need, 3)
    r3 = lambda x: round(x, 3) + 0.0              # no -0.0
    return {'via': rv, 'via_min_um': need, 'strip_um': r3(lw), 'inset_um': ins, 'inset_used_um': used,
            'margin_um': r3(lw - 2 * used - need), 'margin_at_inset_um': r3(lw - 2 * ins - need),
            'vdd_ring_width_max_um': vmax, 'vdd_ring_width_range_um': [0.0, r3(min(vmax, hi)) if hi is not None else vmax],
            'vdd_ring_width_headroom_um': r3(vmax - vw) if vw > 0 else None}


# ---------------------------------------------------------------------------------------------------------- VDD ring

def vdd_net(eng):
    fr = eng.T.get('frame') or {}
    return (fr.get('vdd_ring') or {}).get('net', 'VDD')


def vdd_sides(a):
    x1, y1, x2, y2, vw = a['x1'], a['y1'], a['x2'], a['y2'], a['vdd_w']
    return {'ring_bottom': (x1, y1, x2, y1 + vw), 'ring_top': (x1, y2 - vw, x2, y2),
            'ring_left': (x1, y1, x1 + vw, y2), 'ring_right': (x2 - vw, y1, x2, y2)}


def vdd_trunks(eng, connect):
    """Connect section with the VDD ring trunks first in the VDD net (a deep copy; the template is not changed)."""
    a = eng.anchors.get('ring')
    fr = eng.T.get('frame') or {}
    if not a or a['vdd_w'] <= 0 or (fr.get('vdd_ring') or {}).get('enable', True) is False:
        return connect
    net = vdd_net(eng)
    connect = copy.deepcopy(connect)
    key = next((k for k, s in connect.items() if s.get('net', k) == net and not s.get('mirror')), None)
    if key is None:
        connect[net] = {'class': 'power', 'links': []}
        key = net
    spec = connect[key]
    tr = {}
    for side, b in vdd_sides(a).items():
        vert = side in ('ring_left', 'ring_right')
        tr[side] = {'box': [snap(v) for v in b], 'from': [0, 0], 'to': [0, 1] if vert else [1, 0], 'layers': [a['vdd_layer']],
                    '_doc': 'VDD ring under the AP ring (frame.vdd_trunks)'}
    tr.update(spec.get('trunks') or {})
    spec['trunks'] = tr
    pins = spec.setdefault('pins', [])
    if not pins:
        vw = a['vdd_w']
        cx = eng.report.get('ring', {}).get('axis_x', 0.0)
        pins.append({'box': [cx - 4.0, a['y2'] - vw, cx + 4.0, a['y2']], 'layer': a['vdd_layer']})
    eng.report['vdd_ring'] = {'net': net, 'layer': a['vdd_layer'], 'width': a['vdd_w'],
                              'sides': {k: [round(v, 3) for v in b] for k, b in vdd_sides(a).items()}}
    return connect


def _ix(a, b):
    return (max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3]))


def stitch(eng):
    """Via plates from every lower-layer VDD wire that runs under the VDD ring up to the ring layer."""
    a = eng.anchors.get('ring')
    if not a or a['vdd_w'] <= 0 or eng.router is None:
        return
    net = vdd_net(eng)
    m = eng.rules['metals']
    top = a['vdd_layer']
    ti = m.index(top)
    cell, rt = eng.top, eng.router
    done = []
    sides = list(vdd_sides(a).values())
    shapes = [(l, b) for l, lst in cell.netshapes.items() for b, n in lst if n == net and l in m and m.index(l) < ti
              and m.index(l) >= m.index(_layers.layer(eng.rules, 'metal5'))]
    own = [b for b, n in cell.netshapes.get(top, ()) if n == net and tuple(b) not in {tuple(snap(v) for v in q) for q in sides}]
    for lay, b in shapes:
        if any(q[0] <= b[0] + 1e-6 and q[1] <= b[1] + 1e-6 and q[2] >= b[2] - 1e-6 and q[3] >= b[3] - 1e-6 for q in own):
            continue            # a multi-layer wire (trunk with plates up to the ring layer): already joined
        for s in sides:
            ov = _ix(b, s)
            if ov[2] - ov[0] < 1.0 - 1e-6 or ov[3] - ov[1] < 1.0 - 1e-6:
                continue
            ov = tuple(snap(v) for v in ov)
            if any(_ix(ov, d)[2] > _ix(ov, d)[0] and _ix(ov, d)[3] > _ix(ov, d)[1] for d in done):
                continue
            for piece in rt._minus_stacks(lay, top, ov):
                try:
                    rt._plates(net, lay, top, piece)
                except (NetShort, ValueError):
                    continue
                rt.stackboxes.append((lay, top, tuple(piece)))
                done.append(piece)
    eng.report.setdefault('vdd_ring', {})['stitches'] = len(done)


# ---------------------------------------------------------------------------------------------------------- obstacles

def _foot(master):
    """(footprint box, mimflags) of a cell / pcell master: metal + device footprint (pcell 'footprint', not the CTMDMY
    margin of its bbox), the MIM flavours inside."""
    if isinstance(master, PCell):
        g = master.geo
        fl = set()
        if master.cell.startswith('mimcap'):
            try:
                fl.add(int(float(master.params.get('mimflag'))))
            except (TypeError, ValueError):
                fl.add(-1)
        return tuple(g.get('footprint') or g['bbox']), fl
    memo = master.__dict__.setdefault('_frame_foot', None)
    if memo is not None:
        return memo
    boxes = [r[2] for r in master.rects]
    boxes += [(min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts))
              for _, _, pts in master.polys]
    fl = set()
    for i in master.insts:
        b, f = _foot(i.master)
        boxes.append(i.box(b))
        fl |= f
    res = (union(boxes) if boxes else (0, 0, 0, 0), fl)
    master.__dict__['_frame_foot'] = res
    return res


def obstacles(eng, flag, skip=()):
    """[(box, gap)] of everything already in the top cell: instances (footprints; a MIM of another flavour keeps
    assembly.mim_flavour_gap), drawn rects / polygons."""
    cl = P('decap.clearance')
    fg = P('assembly.mim_flavour_gap')
    out = []
    for i in eng.top.insts:
        if i.name in skip:
            continue
        mag = next((p for p in eng.placed.values() if p.gen == 'magnetic' and p.inst is i), None)
        if mag is not None:
            out.append((coil_box(mag), cl))
            out.append((Box(i.bbox()), cl))
            continue
        b, fl = _foot(i.master)
        g_ = fg if (flag is not None and fl - {flag}) else cl
        if isinstance(i.master, Cell) and i.master.rects and i.master.insts:
            # a group / module with its own wires (straps out to a trunk): its children and wires, not the union box
            for j in i.master.insts:
                jb, jf = _foot(j.master)
                out.append((i.box(j.box(jb)), fg if (flag is not None and jf - {flag}) else cl))
            for l, p_, rb in i.master.rects:
                if p_ == 'drawing':
                    out.append((i.box(rb), cl))
            continue
        out.append((i.box(b), g_))
    for l, p, b in eng.top.rects:
        if p == 'drawing':
            out.append((b, cl))
    for l, p, pts in eng.top.polys:
        if p == 'drawing':
            out.append(((min(x for x, _ in pts), min(y for _, y in pts), max(x for x, _ in pts), max(y for _, y in pts)), cl))
    return out


def _hits(box, obs):
    for b, g in obs:
        if box[0] < b[2] + g and b[0] - g < box[2] and box[1] < b[3] + g and b[1] - g < box[3]:
            return True
    return False


# ---------------------------------------------------------------------------------------------------------- decap

class _BarIndex(object):
    """Shapes on the collector-bar layers (top-1, top-3: demo_a M8, M6) with their net (None: unknown / sub-cell),
    for the DECAP bar check."""

    ROLES = ('top-1', 'top-3')

    def __init__(self, eng):
        self.LAYERS = tuple(_layers.layer(eng.rules, r) for r in self.ROLES)
        self.ring_layer = _layers.layer(eng.rules, 'coil_ring')
        self.by = {l: [] for l in self.LAYERS}
        tag = {}
        for l, lst in eng.top.netshapes.items():
            for b, n in lst:
                tag[(l, b)] = n
        for l, p, b in eng.top.rects:
            if l in self.by and p == 'drawing':
                self.by[l].append((b, tag.get((l, b))))
        for i in eng.top.insts:
            if not isinstance(i.master, Cell) or i.name.startswith('SHIELD'):
                continue
            for l, b in i.master.flat_rects(self.LAYERS):
                self.by[l].append((i.box(b), None))
            for j in i.master.insts:                    # device pcells of a module: no M6 bar over them
                if isinstance(j.master, PCell):
                    self.by[self.LAYERS[-1]].append((i.box(j.box(j.master.geo.get('footprint') or j.master.bbox())), None))

    def free(self, layer, box, net):
        sp = 1.5
        g = (box[0] - sp, box[1] - sp, box[2] + sp, box[3] + sp)
        for b, n in self.by[layer]:
            if n != net and b[0] < g[2] and g[0] < b[2] and b[1] < g[3] and g[1] < b[3]:
                return False
        return True

    def layer(self, box, net):
        """First free bar layer; never the ground-ring layer for another net (the bar crosses the ring's landing strip)."""
        return next((l for l in self.LAYERS if self.free(l, box, net) and (l != self.ring_layer or net == 'VSS')), None)


def strip_inset(a):
    """Inset (um) of a stack landing on AP inside a VSS landing strip of the ring anchor ``a``: 0.5 um from both strip
    edges, less (down to 0) only when one RV cut (``land_need``) would not fit otherwise (api 1.6.1: a VDD ring wider
    than ring width - space - 7 um left a strip below 7 um and the RV landings of the VSS rail, the DECAP MINUS bar and
    the PGS strap failed)."""
    need = a.get('land_need', 0.0)
    if a['lw'] - 1.0 >= need - 1e-6:
        return 0.5
    return max(0.0, math.floor(((a['lw'] - need) / 2.0) / 0.005 + 1e-6) * 0.005)


def _side_bars(a, side, xs, y, P):
    """Collector bars of the columns of one side (column origins ``xs``, bottom ``y``, plan ``P`` of
    passive.decap_column_plan): VDD bar along the top band to the VDD ring, VSS bar along the bottom band into the
    landing strip; port boxes; landing boxes."""
    hb = P['hb']
    vp, sp_ = P['vport'], P['sport']
    vports = [(x + vp[0], y + vp[1], x + vp[2], y + vp[3]) for x in xs]
    sports = [(x + sp_[0], y + sp_[1], x + sp_[2], y + sp_[3]) for x in xs]
    H = P['H']
    lo = min(b[0] for b in vports + sports)
    hi = max(b[2] for b in vports + sports)
    o = a['w'] - a['lw']
    vy, sy = (y + H - hb, y + H), (y, y + hb)
    # VSS landing 0.5 um inside both strip edges; less (down to 0) only when one RV cut would not fit (api 1.6.1)
    si = strip_inset(a)
    if side == 'right':
        vbar = (lo, vy[0], a['x2'] - 0.5 if a['vdd_w'] > 0 else a['x2'] - o - si, vy[1])
        sbar = (lo, sy[0], a['x2'] - o - si, sy[1])
        vland = (a['x2'] - a['vdd_w'] + 0.5, vy[0], a['x2'] - 0.5, vy[1])
        sland = (a['x2'] - a['w'] + si, sy[0], a['x2'] - o - si, sy[1])
    else:
        vbar = (a['x1'] + 0.5 if a['vdd_w'] > 0 else a['x1'] + o + si, vy[0], hi, vy[1])
        sbar = (a['x1'] + o + si, sy[0], hi, sy[1])
        vland = (a['x1'] + 0.5, vy[0], a['x1'] + a['vdd_w'] - 0.5, vy[1])
        sland = (a['x1'] + o + si, sy[0], a['x1'] + a['w'] - si, sy[1])
    r = lambda b: tuple(snap(v) for v in b)
    return {'vbar': r(vbar), 'sbar': r(sbar), 'vland': r(vland), 'sland': r(sland),
            'vports': [r(b) for b in vports], 'sports': [r(b) for b in sports]}


def _legs_span(eng):
    ys = []
    if eng.router:
        ys += [(v['box'][1], v['box'][3]) for v in eng.router.legs.values()]
    for g, ch in eng.groups.items():
        if ch.router and g in eng.placed:
            t = eng.placed[g].t
            for v in ch.router.legs.values():
                b = t.box(tuple(v['box']))
                ys.append((b[1], b[3]))
    if not ys:
        return None
    return min(y for y, _ in ys), max(y for _, y in ys)


def _design_flags(eng):
    fl = {}
    for c in eng.phys['cells'].values():
        if c.get('kind') == 'decap':
            continue
        for d in c.get('devices', []):
            if d.get('kind') == 'cap' and d.get('mimflag') is not None:
                fl[int(d['mimflag'])] = fl.get(int(d['mimflag']), 0) + 1
    return fl


def _decap_kind(eng, dev0):
    k = str(P('decap.kind'))
    if k not in ('mom', 'mim'):
        k = 'mom' if dev0.get('cap') == 'mom' else 'mim'
    if k == 'mom':
        from .. import wiring          # a PDK without MOM: the roles' fallback (cap_mom -> cap_mim) builds MIM columns
        if wiring.resolved_role('cap_mom', eng.rules) != 'cap_mom':
            return 'mim'
    return k


def _unit(kind, side_um, dev0, flag):
    """Square unit of about ``side_um``: MOM finger counts (even, w / s / metals of the design's DECAP device or the
    binding defaults) or MIM lt = wt."""
    if kind == 'mom':
        w, s_ = float(dev0.get('w', 0.1)), float(dev0.get('s', 0.1))
        n = int(round((side_um - 0.76 + s_) / (w + s_) / 2.0)) * 2
        n = max(6, min(288, n))
        return {'nv': n, 'nh': n, 'w': w, 's': s_, 'stm': int(dev0.get('stm', 1)), 'spm': int(dev0.get('spm', 7))}
    return {'lt': min(float(side_um), 30.0), 'wt': min(float(side_um), 30.0), 'mimflag': flag}


def _unit_area(kind, u):
    if kind == 'mom':
        return (u['nv'] * (u['w'] + u['s'])) * (u['nh'] * (u['w'] + u['s']))
    return u['lt'] * u['wt']


def plan_decap(eng):
    """Free-space decap configuration: {'unit': {lt, wt, mimflag}, 'rows', 'columns': [{'side', 'x', 'y'}], ...} or None."""
    a = eng.anchors.get('ring')
    cname = eng.ctx.cellname('DECAP')
    if not a or cname not in eng.phys['cells'] or not P('decap.enable'):
        return None
    span = _legs_span(eng)
    if span is None:
        c = eng.anchors['content']
        span = (c.y1, c.y2)
    y_lo, y_hi = span
    cl = P('decap.clearance')
    mid = (y_lo + y_hi) / 2.0
    for p in eng.placed.values():
        if p.gen == 'magnetic' and p.inst is not None:
            b = p.inst.bbox()
            if (b[1] + b[3]) / 2.0 > mid:           # a coil above the leg span (legs down): the columns stay below it
                y_hi = min(y_hi, b[1] - cl)
            else:                                   # a coil below (legs up): above it
                y_lo = max(y_lo, b[3] + cl) if (b[1] + b[3]) / 2.0 < y_lo else y_lo
    y_lo = max(y_lo, a['in_y1'] + 1.0)
    y_hi = min(y_hi, a['in_y2'] - 1.0)
    dev0 = eng.phys['cells'][cname]['devices'][0]
    kind = _decap_kind(eng, dev0)
    flags = _design_flags(eng)
    flag = None
    if kind == 'mim':
        flag = (eng.phys.get('meta') or {}).get('mimflag')
        if flag is None:
            flag = max(flags, key=lambda k: flags[k]) if flags else int(dev0.get('mimflag', 3))
    obs = obstacles(eng, flag)
    mag = main_magnetic(eng)
    if mag is not None:
        # keep the PGS exit band free (the strap is routed after the DECAP: axis exit above the coil, then a jog /
        # a side run at assembly.pgs_exit_gap, stack to the strip): a coil with modules on both sides (Murphy CMOS)
        cb = coil_box(mag)
        obs = list(obs) + [((a['x1'], cb.y2, a['x2'], snap(cb.y2 + P('assembly.pgs_exit_gap') + 7.0)), 0.0)]
    o = a['w'] - a['lw']
    xin = {'right': a['x2'] - o - 0.5, 'left': a['x1'] + o + 0.5}      # outer limit: under the landing strip
    axis = eng.report.get('ring', {}).get('axis_x', 0.0)
    cg = P('decap.column_gap')
    target = float((eng.T.get('frame') or {}).get('decap_target_pf', 0.0)) * 1e-12
    if target > 0.0 and kind == 'mom':
        from ...fabrication import mom_c

        def unit_cap(u):
            return mom_c(u['nv'], u['nh'], u['w'] * 1e-6, u['s'] * 1e-6, u['stm'], u['spm'])

        # Square units on the PDK's even finger grid, spanning several ways to divide the target.
        w, s = float(dev0.get('w', 0.1)), float(dev0.get('s', 0.1))
        grid = [_unit(kind, n * (w + s) + 0.76 - s, dev0, flag) for n in range(6, 289, 2)]
        caps = [(u, unit_cap(u)) for u in grid]
        units = {next((u['nv'] for u, c in caps if c * count >= target), 288)
                 for count in range(1, 25)}
        candidates = [(u, c) for u, c in caps if u['nv'] in units]
    else:
        candidates = [(_unit(kind, float(size), dev0, flag), None)
                      for size in str(P('decap.unit_sizes')).split(',')]
    best = None
    best_score = None
    bidx = _BarIndex(eng)
    sides = {'right': [(bb, g) for bb, g in obs if bb[2] + g > axis], 'left': [(bb, g) for bb, g in obs if bb[0] - g < axis]}

    def fill(side, y0, H, w):
        """Contiguous columns from the ring side inwards in the window y0 .. y0 + H: [(x_lo, x_hi)]."""
        iv = sorted((bb[0] - g, bb[2] + g) for bb, g in sides[side] if bb[1] - g < y0 + H and y0 < bb[3] + g)
        out = []
        if side == 'right':
            e = xin['right']
            while e - w > axis:
                hit = [q for q in iv if q[0] < e and e - w < q[1]]
                if hit:
                    if out:
                        break
                    e = min(q[0] for q in hit) - 0.01
                    continue
                out.append((e - w, e))
                e -= w + cg
        else:
            e = xin['left']
            while e + w < axis:
                hit = [q for q in iv if q[0] < e + w and e < q[1]]
                if hit:
                    if out:
                        break
                    e = max(q[1] for q in hit) + 0.01
                    continue
                out.append((e, e + w))
                e += w + cg
        return out

    from .. import passive
    for u, cap in candidates:
        P1 = passive.decap_column_plan(kind, u, 1)
        rmax = int(math.floor((y_hi - y_lo - P1['H']) / P1['pitch'])) + 1
        for rows in range(rmax, 0, -1):
            G = passive.decap_column_plan(kind, u, rows)
            H = G['H']
            cols = []
            for side in ('right', 'left'):
                ys = {y_hi - H, y_lo}
                for bb, g in sides[side]:
                    ys.update((bb[3] + g + 0.01, bb[1] - g - H - 0.01))
                ys = sorted({round(y) for y in ys if y_lo - 1e-6 <= y <= y_hi - H + 1e-6})
                pick = ([], None, None)
                for y in reversed(ys):
                    f = fill(side, y, H, G['w'])
                    while f and len(f) > len(pick[0]):
                        xs = [snap(lo_x - G['x0']) for lo_x, _ in f]
                        bars = _side_bars(a, side, xs, y, G)
                        lv, ls = bidx.layer(bars['vbar'], 'VDD'), bidx.layer(bars['sbar'], 'VSS')
                        if lv and ls:
                            pick = (f, y, {'vdd': lv, 'vss': ls})
                            break
                        f = f[:-1]              # the innermost column's bar end may be the blocked part
                for lo_x, hi_x in pick[0]:
                    cols.append({'side': side, 'x': snap(lo_x - G['x0']), 'y': pick[1], 'bars': pick[2],
                                 'box': [snap(v) for v in (lo_x, pick[1], hi_x, pick[1] + H)]})
            if not cols:
                continue
            if cap is not None:
                cols = cols[:max(1, math.ceil(target / (rows * cap) - 1e-12))]
            area = len(cols) * rows * _unit_area(kind, u)
            if cap is None:
                if best is not None and area <= best['area_um2'] + 1e-6:
                    continue
                total = None
            else:
                total = cap * rows * len(cols)
                score = (total < target, abs(total - target), len(cols))
                if best_score is not None and score >= best_score:
                    continue
                best_score = score
            best = {'unit': dict(u, kind=kind), 'rows': rows, 'columns': cols, 'height': H,
                    'area_um2': area, 'geo': G}
            if total is not None:
                best.update(c_total_f=total, target_f=target)
    if best is None:
        empty = {'unit': None, 'rows': 0, 'columns': [], 'count': 0, 'span': [round(y_lo, 3), round(y_hi, 3)]}
        if target > 0.0 and kind == 'mom':
            empty.update(c_total_f=0.0, target_f=target)
        return empty
    best['count'] = best['rows'] * len(best['columns'])
    best['span'] = [round(y_lo, 3), round(y_hi, 3)]
    return best


def decap(eng):
    """Plan, build and connect the DECAP columns; returns the receipt (also report['decap'])."""
    cfg = plan_decap(eng)
    if cfg is None:
        return None
    a = eng.anchors['ring']
    cname = eng.ctx.cellname('DECAP')
    rec = {'schema': 'vco.layout.decap.v1', 'cell': cname, 'rows': cfg['rows'], 'count': cfg['count'],
           'unit': cfg['unit'], 'span_um': cfg['span'], 'nodes': {'PLUS': 'VDD', 'MINUS': 'VSS', 'BULK': 'VSS'},
           'instances': [], 'source': 'layout free space (frame.decap)'}
    if 'target_f' in cfg:
        rec.update(target_f=cfg['target_f'], c_total_f=cfg['c_total_f'],
                   target_met=cfg['c_total_f'] >= cfg['target_f'],
                   reserved_area_um2=round(sum((c['box'][2] - c['box'][0]) * (c['box'][3] - c['box'][1])
                                               for c in cfg['columns']), 1))
        if not rec['target_met']:
            rec['target_shortfall_reason'] = 'Insufficient free space for MOM columns and their supply bars.'
    if not cfg['columns']:
        rec['status'] = 'no_space'
        eng.report['decap'] = rec
        eng.ctx.report['decap'] = rec
        return rec
    u = cfg['unit']
    G = cfg['geo']
    rows = cfg['rows']
    if u['kind'] == 'mom':
        geo = {k: u[k] for k in ('nv', 'nh', 'w', 's', 'stm', 'spm')}
        units = [dict(geo, name='C%d' % k, kind='cap', cap='mom', nodes={'p': 'VDD', 'n': 'VSS', 'b': 'VSS'}, m=1)
                 for k in range(rows)]
    else:
        geo = {k: u[k] for k in ('lt', 'wt', 'mimflag')}
        units = [dict(geo, name='C%d' % k, kind='cap', nodes={'p': 'VDD', 'n': 'VSS', 'b': 'VSS'}, lay=7, m=1)
                 for k in range(rows)]
    eng.phys['cells'][cname]['devices'] = units           # the LVS view of the layout (receipt below)
    from .. import blocks
    col = blocks.Decap('DECAP', kind=u['kind'], unit=geo, rows=rows).build(eng.ctx)
    net_p, net_m = 'VDD', 'VSS'
    top = eng.top
    rt = eng.router
    by_side = {}
    for k, cdef in enumerate(cfg['columns']):
        name = 'DECAP' if k == 0 else 'DECAP_%d' % k
        i = top.inst(name, col, cdef['x'], cdef['y'], 'R0')
        i.nets = {'VDD': net_p, 'VSS': net_m}
        by_side.setdefault(cdef['side'], []).append(i)
        rec['instances'].append({'name': name, 'side': cdef['side'], 'x': cdef['x'], 'y': cdef['y']})
    vl = a['vdd_layer']
    ring_l, bar_l = _layers.layer(eng.rules, 'coil_ring'), _layers.layer(eng.rules, 'top-1')
    for side, insts in by_side.items():
        cd = [c for c in cfg['columns'] if c['side'] == side]
        B = _side_bars(a, side, [c['x'] for c in cd], cd[0]['y'], G)
        layers = cd[0]['bars']
        bars = {}
        for key, bar, land, hi, net, ports in (('vdd', B['vbar'], B['vland'], vl, net_p, B['vports']),
                                               ('vss', B['sbar'], B['sland'], ring_l, net_m, B['sports'])):
            if key == 'vdd' and a['vdd_w'] <= 0:
                land = None
            lay = layers[key]
            try:
                top.rect(lay, bar, net=net)
                if lay != bar_l:
                    for pb in ports:
                        top.stack(lay, bar_l, pb, net=net)
                        rt.stackboxes.append((lay, bar_l, tuple(pb)))
                if land is not None:
                    top.stack(lay, hi, land, net=net)
                    rt.stackboxes.append((lay, hi, tuple(land)))
                    if hi == ring_l:
                        rt.landings.append((ring_l, tuple(land)))
            except NetShort as e:
                raise RouteError('decap', '%s side: %s collector bar hits another net: %s' % (side, key, e))
            rt.touched.append((lay, bar))
            bars[key] = {'layer': lay, 'box': [round(v, 3) for v in bar]}
        rec.setdefault('bars', {})[side] = bars
    rec['status'] = 'placed'
    rec['columns'] = len(cfg['columns'])
    rec['total_area_um2'] = round(cfg['area_um2'], 1)
    eng.report['decap'] = rec
    eng.ctx.report['decap'] = rec
    return rec


# ---------------------------------------------------------------------------------------------------------- PGS strap

def _clear(eng, box, layers, net='VSS', extra=0.6, skip_insts=()):
    """True when nothing of another net (top rects of ``layers``, sub-cell footprints) is within ``extra`` of box."""
    b = (box[0] - extra, box[1] - extra, box[2] + extra, box[3] + extra)
    for l, lst in eng.top.netshapes.items():
        if l not in layers:
            continue
        for bb, n in lst:
            if n != net and bb[0] < b[2] and b[0] < bb[2] and bb[1] < b[3] and b[1] < bb[3]:
                return False
    for l, p, bb in eng.top.rects:
        if l in layers and bb[0] < b[2] and b[0] < bb[2] and bb[1] < b[3] and b[1] < bb[3]:
            if not any(bb == q for q, n in eng.top.netshapes.get(l, ()) if n == net):
                return False
    for i in eng.top.insts:
        if i.name in skip_insts:
            continue
        if any(p.inst is i and p.gen == 'magnetic' for p in eng.placed.values()):
            continue
        fb, _ = _foot(i.master)
        bb = i.box(fb)
        if bb[0] < b[2] and b[0] < bb[2] and bb[1] < b[3] and b[1] < bb[3]:
            return False
    return True


def _mag_ports(eng, p, layers):
    out = []
    for pn, port in p.cell.ports.items():
        lay, b = port[0], p.inst.box(port[1])
        if lay in layers:
            out.append(b)
    return out


def pgs_strap(eng, mag, ring_a, taps_avoid=(), prior_pins=()):
    """Parent-coordinate strap of the main coil's PGS: [(layer, box)], stack (lo, hi, box), route description.

    Rule (user item 2): M2 from the PGS hub straight up the coil axis; when the column up to the ring top landing strip
    is clear, straight to it; otherwise the strap leaves the coil on the axis (``assembly.pgs_exit_gap`` above the
    outline), jogs sideways outside the coil to the first clear column and goes up to the ring; failing that, it runs
    sideways above the coil to a ring side strip. A matching top-edge interface pin takes precedence when routable."""
    cb = coil_box(mag)
    cx, cy = snap(cb.cx), snap(cb.cy)
    E = (cb.x2 - cb.x1) / 2.0
    hw = 0.5
    strip = ring_a['top']
    si = strip_inset(ring_a)
    y_exit = snap(cb.y2 + P('assembly.pgs_exit_gap'))
    from ..blocks.base import rules as _build_rules
    rules = eng.rules if eng is not None else _build_rules()
    GR, RING = _layers.layer(rules, 'ground_route'), _layers.layer(rules, 'coil_ring')
    up_layers = (GR,)
    m = rules['metals']
    stack_layers = tuple(m[min(m.index(GR), m.index(RING)):max(m.index(GR), m.index(RING)) + 1])
    port_obs = _mag_ports(eng, mag, stack_layers)

    def stack_ok(x):
        sb = (x - 4.5, strip.y1 + si, x + 4.5, strip.y2 - si)
        if any(abs(x - t) < 16.0 for t in taps_avoid):
            return None
        if not (strip.x1 + 1 < sb[0] and sb[2] < strip.x2 - 1):
            return None
        if any(sb[0] < q[2] + 2 and q[0] - 2 < sb[2] and sb[1] < q[3] + 2 and q[1] - 2 < sb[3] for q in port_obs):
            return None
        if not _clear(eng, sb, stack_layers, extra=2.0):
            return None
        return sb

    def col_ok(x, y0, y1):
        b = (x - hw, y0, x + hw, y1)
        return _clear(eng, b, up_layers, extra=0.5) and not any(
            b[0] < q[2] + 1 and q[0] - 1 < b[2] and b[1] < q[3] + 1 and q[1] - 1 < b[3] for q in _mag_ports(eng, mag, up_layers))

    def jog_up(x):
        sb = stack_ok(x)
        jog = (min(cx, x) - hw, y_exit - hw, max(cx, x) + hw, y_exit + hw)
        if sb and col_ok(x, y_exit - hw, strip.y2 - si) and _clear(eng, jog, up_layers, extra=0.5):
            return [(GR, jog), (GR, (x - hw, y_exit - hw, x + hw, strip.y2 - si))], (GR, RING, sb)
        return None

    axis = (GR, (cx - hw, cy - hw, cx + hw, y_exit + hw))
    # Use a unique, matching pin on the top edge. A moved ring or a
    # blocked landing goes through ordinary routing and EM freshness checks.
    from ..hier import PGS_PIN_LENGTH
    preferred = [snap((x0 + x1) / 2) for (x0, y0), (x1, y1) in prior_pins
                 if abs(y1 - strip.y1) < 1e-6 and abs(y1 - y0 - PGS_PIN_LENGTH) < 1e-6
                 and abs(x1 - x0 - 2 * hw) < 1e-6]
    if len(preferred) == 1 and preferred[0] != cx and col_ok(cx, cy, y_exit + hw):
        x, = preferred
        route = jog_up(x)
        if route:
            rr, stack = route
            return [axis, *rr], stack, {'route': 'axis_exit_jog', 'x': x, 'y_exit': y_exit,
                                         'length_um': round(abs(x - cx) + strip.y2 - cy, 1),
                                         'preserved_interface_pin': True}
    rects = []
    # 1) straight up the axis
    sb = stack_ok(cx)
    if sb and col_ok(cx, cy, strip.y2 - si):
        rects.append((GR, (cx - hw, cy - hw, cx + hw, strip.y2 - si)))
        return rects, (GR, RING, sb), {'route': 'axis', 'x': cx}
    # 2) out of the coil on the axis, jog, up
    if not col_ok(cx, cy, y_exit + hw):
        raise RouteError('shield', 'PGS strap: the coil axis is blocked on M2 inside the coil')
    rects.append(axis)
    cands = []          # (length, rects, stack, how): the shortest clear one wins
    for k in range(1, 400):
        for sgn in (1, -1):
            x = snap(cx + sgn * 5.0 * k)
            if not (strip.x1 + 6 < x < strip.x2 - 6):
                continue
            route = jog_up(x)
            if not route:
                continue
            rr, stack = route
            cands.append((abs(x - cx) + strip.y2 - y_exit, rr, stack,
                          {'route': 'axis_exit_jog', 'x': x, 'y_exit': y_exit}))
            break
        if cands:
            break
    # sideways above the coil to a side strip
    for sgn, key in ((1, 'right'), (-1, 'left')):
        st = ring_a[key]
        xe = st.x2 - si if sgn > 0 else st.x1 + si
        jog = (min(cx, xe), y_exit - hw, max(cx, xe), y_exit + hw)
        sbx = (st.x1 + si, y_exit - 4.5, st.x2 - si, y_exit + 4.5)
        if _clear(eng, jog, up_layers, extra=0.5) and _clear(eng, sbx, stack_layers, extra=2.0):
            cands.append((abs(xe - cx), [(GR, jog)], (GR, RING, sbx), {'route': 'axis_exit_side', 'side': key, 'y_exit': y_exit}))
    if cands:
        L, rr, st_, how = min(cands, key=lambda c: c[0])
        how['length_um'] = round(L + y_exit - cy, 1)
        return rects + rr, st_, how
    raise RouteError('shield', 'PGS strap: no clear path from the coil axis to the ring (axis, jogs and sides blocked)')


def tail_strap(eng, p, ring_a):
    """Tail coil PGS strap (user item 2): along the coil's own axis away from its lead opening, M2 to the ring strip
    on that side. Returns (rects, stack) in parent coordinates."""
    from .. import tail as _tail
    GR, RING = _layers.layer(eng.rules, 'ground_route'), _layers.layer(eng.rules, 'coil_ring')
    d = p.block.opts.get('direction', 'in')
    cb = coil_box(p)
    cx, cy = snap(cb.cx), snap(cb.cy)
    # lead direction in the coil frame (ROT): in = +x (left coil), up = +y, down = -y; seen in the parent via t
    lead = {'in': (1, 0), 'up': (0, 1), 'down': (0, -1)}[d]
    q0 = p.t.pt(0.0, 0.0)
    q1 = p.t.pt(lead[0], lead[1])
    dx, dy = round(q1[0] - q0[0]), round(q1[1] - q0[1])
    away = (-dx, -dy)
    _ = _tail
    if away[0] != 0:
        key = 'right' if away[0] > 0 else 'left'
        st = ring_a[key]
        xe = st.cx
        r = (GR, (min(cx, xe), cy - 0.5, max(cx, xe), cy + 0.5))
        sb = (st.x1 + strip_inset(ring_a), cy - 4.5, st.x2 - strip_inset(ring_a), cy + 4.5)
    else:
        key = 'top' if away[1] > 0 else 'bottom'
        st = ring_a[key]
        ye = st.cy
        r = (GR, (cx - 0.5, min(cy, ye), cx + 0.5, max(cy, ye)))
        # G45: the stack keeps TAIL_STRAP_PIN_CLEAR from the outer VSS pin column on the ring axis (+-10 um), where the
        # VSS landings meet the ring (a coil centred within 17.5 um of the axis put its M9 stack 1.8 um from them);
        # the M2 strap then runs along the strip to the shifted stack. Coils further out are unchanged.
        ax = eng.report.get('ring', {}).get('axis_x', 0.0)
        xs = cx
        if abs(cx - ax) < TAIL_STRAP_PIN_CLEAR:
            xs = snap(ax - TAIL_STRAP_PIN_CLEAR if cx <= ax else ax + TAIL_STRAP_PIN_CLEAR)
        sb = (xs - 4.5, st.y1 + strip_inset(ring_a), xs + 4.5, st.y2 - strip_inset(ring_a))
        if xs != cx:
            return [r, (GR, (min(cx, xs) - 0.5, ye - 0.5, max(cx, xs) + 0.5, ye + 0.5))], \
                (GR, RING, tuple(snap(v) for v in sb)), {'route': 'away_from_leads', 'side': key, 'direction': d,
                                                          'shifted_to_x': xs}
    return [r], (GR, RING, tuple(snap(v) for v in sb)), {'route': 'away_from_leads', 'side': key, 'direction': d}


TAIL_STRAP_PIN_CLEAR = 17.5     # stack centre to the ring axis: 10 (VSS pin half) + 4.5 (stack half) + 3
