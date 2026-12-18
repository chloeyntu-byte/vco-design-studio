"""Cross-coupled pair (GM, GM_N, GM_P) and current-source rows.

Pair layout (local x = 0 axis, devices on one row, origin y = 0):

    G_P strap  (M7, gate = OUTP -> left leg)        above
    G_N strap  (M6, gate = OUTN -> right leg)
    [A] [B] | [B] [A]      AB (default) or ABBA (each device split in two halves)
    D_N strap  (M7, drain = OUTN -> right leg)      below
    D_P strap  (M8, drain = OUTP -> left leg)
    source bus (M5) / bulk bus (M6)

A = device with d=OUTP, g=OUTN (MN1/MP1), B = d=OUTN, g=OUTP. RF straps are rf_min_width
(5 um) wide and land on M9 leg segments drawn in the cell (ports OUTP/OUTN).
A device with m = k is drawn as k pcells; ABBA is used when m is even. Splitting a single
nf device into two nf/2 pcells does NOT pass LVS (RF pcells stay hcells and are not merged),
so interdigitation needs the schematic split m = 2, nf/2 (see docs/LAYOUT.md).
"""
from . import layers as _layers, params, pcells
from .ctx import dev, mos_params
from .geom import vbar
from .pcells import snap

params.module('gm', 'Cross-coupled pair generator (`gm.pair_cell`): NMOS/PMOS, AB/ABBA, any drain nets (left/right leg), '
              'strap layers per net, drain plate / gate plate / source plate and bus. Instance scope: `gm.GM_P.<name>`.')
_D = params.declare
_D('gm.device_gap_nmos', 2.0, lo=2.0, hi=20.0, cat=('area', 'C', 'DRC'), doc='bbox gap between neighbouring binding_device pcells (DNW.S.1 >= 2.0 with the 0.75 bbox margins)')
_D('gm.device_gap_pmos', 0.5, lo=0.5, hi=20.0, cat=('area', 'C', 'DRC'), doc='bbox gap between neighbouring binding_device pcells (same-net NW)')
_D('gm.strap_width', 5.0, lo=2.0, hi=12.0, cat=('R', 'C', 'area'), alias=None,
   doc='width of the four RF strap bands (drain L/R, gate L/R) from the devices to the M9 leg landings (= rules rf_min_width)')
_D('gm.strap_gap', 0.6, lo=0.6, hi=10.0, cat=('C', 'area', 'DRC'), doc='device bbox edge to the first strap band, and drain band to drain band')
_D('gm.gate_band_gap', 1.6, lo=1.6, hi=10.0, cat=('C', 'area', 'DRC'), doc='gap between the two gate bands (Mx.S.4 wide-metal spacing of the full-width gate plates)')
_D('gm.bus_gap', 1.6, lo=1.6, hi=10.0, cat=('C', 'area', 'DRC'), doc='lower drain band to the source bus (Mx.S.4 next to the wide drain stacks)')
_D('gm.bus_width', 2.0, lo=1.0, hi=10.0, cat=('R', 'area'), doc='source / bulk bus height (M5 + M6) below the drain bands (source != bulk: the M6 source riser starts gm.bus_riser_gap above the bulk bus, whole range LVS-clean since api 1.6.1)')
_D('gm.drain_strap_layers', ['top-1', 'top-2'], unit='layer', kind='list', cat=('R', 'C'),
   doc='[left-leg net, right-leg net] drain strap layer (different layers: the straps cross over the other net)')
_D('gm.gate_strap_layers', ['top-1', 'top-1'], unit='layer', kind='list', cat=('R', 'C'),
   doc='[left-leg net, right-leg net] gate strap layer (the two gate bands never cross: one layer is fine; M8 is the '
       'thick layer above the devices, nothing else of the pair uses it there; was M7 / M6: gate R_access -0.33 ohm, C -1.3 fF)')
_D('gm.column_max_width', 10.0, lo=2.0, hi=12.0, cat=('R', 'DRC'), doc='widest drain / gate plate column (Mx.W.3 / M8.W.2 12 um maximum)')
_D('gm.column_gap', 1.5, lo=1.5, hi=5.0, cat=('DRC',), doc='gap between plate columns')
_D('gm.drain_riser_clear', 1.55, lo=1.55, hi=5.0, cat=('DRC',), doc='drain column wider than 4.45 um: M3..M8 stack kept this far from the bulk riser (M6.S.4)')
_D('gm.gate_band_inset', 0.7, lo=0.7, hi=2.0, cat=('R', 'DRC'), doc='gate plate stack inset from its band edges (Mx.S.4 to the other band)')
_D('gm.gate_finger_pitch', 0.9, lo=0.9, hi=5.0, cat=('R', 'DRC'), doc='max pitch of the 0.45 um M4 gate fingers (VIA3 pairs) along the G bar')
_D('gm.source_plate', True, unit='bool', kind='bool', cat=('R',), doc='M5 + M6 source plate over the devices joining the A and B sources (S-to-S 1.9 -> 0.6 ohm)')
_D('gm.source_plate_top', 4.9, lo=1.0, hi=4.9, cat=('R', 'DRC'), doc='source plate top above the S bar (kept < 4.95: no wide-metal spacing class)')
_D('gm.source_riser_min', 0.6, lo=0.6, hi=5.0, cat=('R', 'DRC'), doc='minimum width of the M5/M6 source riser inside the bbox margin')


def GAP_of(kind, inst=None):
    return params.get('gm.device_gap_nmos' if kind == 'nmos' else 'gm.device_gap_pmos', inst)


class _Gap(dict):
    """Legacy ``gm.GAP[kind]`` view on the registry values."""
    def __getitem__(self, kind):
        return GAP_of(kind)


GAP = _Gap(nmos=2.0, pmos=0.5)


def riser_stack(c, lo, hi, cx, w, y1, y2):
    """Stack from a thin riser (width w) up to hi; levels from M6 up use a 0.8 um wide pad."""
    m = c.rules['metals']
    lo, hi = c.layer(lo), c.layer(hi)
    a, b = m.index(lo), m.index(hi)
    mid = min(b, m.index(c.layer('top-3')))
    if mid > a:
        c.stack(lo, m[mid], (cx - w / 2, y1, cx + w / 2, y2))
    if b > mid:
        c.stack(m[mid], hi, (cx - 0.4, y1, cx + 0.4, y2))


def plate_stack(c, lo, hi, box, min_w=0.9):
    """Stack lo -> hi over a whole box (via arrays fill it); levels above M6 (thick vias) widen the box to
    min_w around its centre when it is narrower."""
    m = c.rules['metals']
    lo, hi = c.layer(lo), c.layer(hi)
    a, b = m.index(lo), m.index(hi)
    mid = min(b, max(a, m.index(c.layer('top-3'))))
    if mid > a:
        c.stack(lo, m[mid], box)
    if b > mid:
        cx = (box[0] + box[2]) / 2.0
        hw = max(box[2] - box[0], min_w) / 2.0
        c.stack(m[mid], hi, (snap(cx - hw), box[1], snap(cx + hw), box[3]))


def columns(x0, x1, maxw=None, gap=None):
    """Split [x0, x1] into columns no wider than maxw (Mx.W.3 / M8.W.2: 12 um maximum width), gap apart."""
    import math
    maxw = params.get('gm.column_max_width') if maxw is None else maxw
    gap = params.get('gm.column_gap') if gap is None else gap
    n = max(1, int(math.ceil((x1 - x0 + gap) / (maxw + gap))))
    w = (x1 - x0 - (n - 1) * gap) / n
    return [(snap(x0 + k * (w + gap)), snap(x0 + k * (w + gap) + w)) for k in range(n)]


def _wide_space(rules, w):
    """M2-M8 spacing next to a wire of width w (rules.metal.wide_space envelope)."""
    sp = rules['metal'][_layers.layer(rules, 'metal4')]['min_space']
    for thr, v in rules['metal']['wide_space']:
        if w > thr:
            sp = v
    return sp


def bus_riser_gap(rules, bus_width):
    """M6 gap from the top edge of the bulk bus (height ``bus_width``) to the source riser above it (src != bulk):
    0.6 um, or the wide-metal spacing of the bus + 0.1 when larger (Mx.S.4: a bus wider than 4.5 um needs 1.5 um)."""
    return max(0.6, _wide_space(rules, bus_width) + 0.1)


def pair_width(phys, inst=None):
    """Width of the device row of a pair cell (both styles: 2m pcells in one row), um."""
    from . import chan       # any terminal frame: n model bboxes + gaps (mos_dgs: bbox x1 = -2.48, as before)
    return chan.pair_width(phys, inst)


def drain_nets(phys, left_net=None):
    """(left, right) drain nets of a pair: ``left_net`` (default OUTP) goes on the left leg."""
    drains = [d['nodes']['d'] for d in phys['devices']]
    left = left_net or ('OUTP' if 'OUTP' in drains else None)
    if left not in drains or len(set(drains)) != 2:
        raise ValueError('pair: drains %s, left net %s' % (drains, left))
    return left, next(n for n in drains if n != left)


def gate_width(value, strap):
    """Allow a narrower gate band while preserving the split drain landing."""
    if value is None:
        return strap
    width = float(value)
    if not 2.0 <= width <= strap or abs(width - snap(width)) > 1e-8:
        raise ValueError('gate_strap_width must be on grid and within 2 um .. strap_width')
    return width


def drain_row(y_dn, width, gap, multiplicity, aligned):
    """A single A|B pair has disjoint outward drains. Keep gate bands staggered.

    ``aligned`` (template option ``aligned_drains``) puts both drain bands on one row; it applies to a single A|B pair
    only: an interdigitated pair (m > 1, A..B|B..A) has A on both ends, so its drain bands cross and stay staggered
    (the caller records the fallback, see ``aligned_ok``)."""
    if aligned and aligned_ok(multiplicity):
        return y_dn
    return snap(y_dn - width - gap)


def aligned_ok(multiplicity):
    """aligned_drains is drawable (a single A|B pair)."""
    return multiplicity == 1


def pair_cell(ctx, phys, suffix, leg_gap, leg_w, style='AB', left_net=None, gate_strap_width=None,
              aligned_drains=False):
    """Generic cross-coupled pair between two legs.

    phys: the pair cell of the physical design (two devices A/B, any kind nmos/pmos); ``left_net`` names the
    drain net on the left leg (default OUTP), the other drain goes right; device A = drain left, B = drain right.
    Ports: the two drain nets (M9 leg segments), source (M5 or M6 bus), bulk (M6 bus). Layout variables:
    registry module ``gm`` (instance scope = suffix). The cell is drawn in its canonical orientation; the
    caller places it with any orientation (xfmr cores: R270 / MYR90)."""
    P = params.scope('gm', suffix)
    devs = sorted(phys['devices'], key=lambda d: d['name'])
    if len(devs) != 2:
        raise ValueError('%s: expected two devices' % suffix)
    L, R = drain_nets(phys, left_net)
    a = next(d for d in devs if d['nodes']['d'] == L)
    b = next(d for d in devs if d['nodes']['d'] == R)
    kind = a['kind']
    cell = pcells.cell(kind)
    src, bulk = a['nodes']['s'], a['nodes']['b']
    c = ctx.new(ctx.cellname(suffix))
    # A device with m = k is drawn as k pcells (pcell m is CDF-only). Interdigitation (ABBA)
    # therefore needs the schematic to carry the split (m = 2, nf/2): Calibre keeps RF pcells
    # as hcells and does not merge two nf/2 halves into one nf device (module LVS, 2026-11-23).
    if a['m'] != b['m']:
        raise ValueError('%s: A/B multiplicity differs' % suffix)
    halves = a['m']
    if style == 'ABBA' and halves % 2:
        ctx.limit('%s: ABBA needs the schematic split m=2,nf/2 (graph has m=%d); AB used' % (suffix, halves))
    nf = a['nf']
    geo = pcells.mos(kind, a['w'], nf, a['l'])
    X2 = geo['bbox'][2]
    wbox = X2 + 2.48
    gap = GAP_of(kind, suffix)
    if halves % 2 == 0:
        h = halves // 2
        order = [('A', a)] * h + [('B', b)] * h + [('B', b)] * h + [('A', a)] * h   # A..B..|..B..A
    else:
        order = [('A', a)] * halves + [('B', b)] * halves                            # A | B
    n = len(order)
    total = n * wbox + (n - 1) * gap
    x = -total / 2.0
    insts, cnt = [], {}
    for k, (tag, d) in enumerate(order):
        mirror = k >= n // 2
        ox = snap(x + 2.48) if not mirror else snap(x + wbox - 2.48)
        cnt[d['name']] = cnt.get(d['name'], -1) + 1
        name = d['name'] if halves == 1 else '%s_%d' % (d['name'], cnt[d['name']])
        i = c.pcell(name, cell, mos_params(d, nf), ox, 0.0, 'MY' if mirror else 'R0')
        insts.append((i, d, mirror))
        x += wbox + gap
    wr = a['w']
    hrf = P('strap_width')
    hgate = gate_width(gate_strap_width, hrf)
    sg, hb = P('strap_gap'), P('bus_width') / 2.0
    riser_gap = bus_riser_gap(ctx.rules, 2 * hb)
    xi, xo = leg_gap / 2.0, leg_gap / 2.0 + leg_w
    if total / 2.0 + 0.5 > xi:
        ctx.limit('%s width %.2f exceeds the leg gap %.2f' % (suffix, total, leg_gap))
        raise ValueError('%s does not fit between the legs (%.2f > %.2f)' % (suffix, total, leg_gap))
    yb = -2.77
    y_dn = snap(yb - sg - hrf / 2)
    if aligned_drains and not aligned_ok(halves):
        ctx.limit('%s: aligned_drains needs a single A|B pair (m = %d): drain bands staggered' % (suffix, halves))
    y_dp = drain_row(y_dn, hrf, sg, halves, aligned_drains)
    y_bus = snap(y_dp - hrf / 2 - P('bus_gap') - hb)        # bus_gap: wide drain stacks above the bus (Mx.S.4)
    yt = wr + 2.77
    y_gn = snap(yt + sg + hgate / 2)
    y_gp = snap(y_gn + hgate + P('gate_band_gap'))      # the gate stacks are full-width plates (Mx.S.4 wide-metal spacing)
    dl, gl = [c.layer(x) for x in P('drain_strap_layers')], [c.layer(x) for x in P('gate_strap_layers')]
    straps = {('D', R): (dl[1], y_dn), ('D', L): (dl[0], y_dp), ('G', R): (gl[1], y_gn), ('G', L): (gl[0], y_gp)}
    gfp, gin, rclr = P('gate_finger_pitch'), P('gate_band_inset'), P('drain_riser_clear')
    xs = {k: [] for k in straps}
    splate = []
    for i, d, mirror in insts:
        s = -1 if mirror else 1
        tb = lambda t: i.term(t)[1]
        D, G, S = tb('D'), tb('G'), tb('S')
        # drain (low series R, rc-annot lessons): the pcell D bar is a thin M2 bar under the fingers; pad it
        # with a full-width M2 plate down to its strap band and stack M2 -> strap layer over the whole band
        # crossing (via arrays fill the box). Was one 0.4 um riser per 2 um of bar + a single-column stack.
        lay, yy = straps[('D', d['nodes']['d'])]
        ox = i.x
        bx = (ox + X2 - 1.75, ox + X2 - 1.1) if not mirror else (ox - X2 + 1.1, ox - X2 + 1.75)
        for x0, x1 in columns(D[0], D[2]):
            c.rect('metal2', (x0, yy - hrf / 2, x1, D[3]))
            # the bulk riser (M6, full height) passes next to the drain column: a column wider than 4.5 um (the
            # stack box is ~4.6 um tall) needs 1.5 um to it on M3..M8 (Mx.S.4 wide-metal spacing, measured on the deck:
            # a 4.7 x 4.6 plate 0.9 um from the riser is flagged -> M6.S.4 at the GM_P centre)
            s0, s1 = x0, x1
            if s1 - s0 > 4.45:
                if not mirror and bx[0] - s1 < rclr - 0.05:
                    s1 = snap(bx[0] - rclr)
                elif mirror and s0 - bx[1] < rclr - 0.05:
                    s0 = snap(bx[1] + rclr)
            if (s0, s1) != (x0, x1):
                c.rect('metal2', (x0, yy - hrf / 2 + 0.2, x1, yy + hrf / 2 - 0.2))
                c.via('via2', (s0, yy - hrf / 2 + 0.2, s1, yy + hrf / 2 - 0.2))
                plate_stack(c, 'metal3', lay, (s0, yy - hrf / 2 + 0.2, s1, yy + hrf / 2 - 0.2))
            else:
                plate_stack(c, 'metal2', lay, (x0, yy - hrf / 2 + 0.2, x1, yy + hrf / 2 - 0.2))
        xs[('D', d['nodes']['d'])] += [D[0] + 0.3, D[2] - 0.3]
        # gate: VIA3 row on the M3 G bar -> M4 strip; M4 plate from the wide-metal spacing above the S bar
        # (M4) up to the gate band (0.3 um fingers join strip and plate); stack M4 -> strap layer over the band.
        # M4, not M3: a wide M3 plate next to the pcell's single VIA2s violates VIA2.R.4.M3.
        lay, yy = straps[('G', d['nodes']['g'])]
        gw = G[2] - G[0]
        y_pl = snap(max(G[3], S[3] + _wide_space(ctx.rules, gw)))
        nfg = max(2, int(gw // gfp) + 1)
        for k in range(nfg):        # 0.45 um M4 fingers, two VIA3 each (VIA3.R.4.M4 next to the plate; no wide M4
            cx = snap(G[0] + 0.225 + k * (gw - 0.45) / (nfg - 1))     # along the G bar: M4.S.3 to the S bar)
            c.rect('metal4', (cx - 0.225, G[1], cx + 0.225, max(y_pl, G[3])))
            c.via('via3', (cx - 0.225, G[1], cx + 0.225, G[3]))
        for x0, x1 in columns(G[0], G[2]):
            c.rect('metal4', (x0, y_pl, x1, yy + hgate / 2 - gin))
            plate_stack(c, 'metal4', lay, (x0, yy - hgate / 2 + gin, x1, yy + hgate / 2 - gin))    # gin: Mx.S.4 to the other band
        xs[('G', d['nodes']['g'])] += [G[0] + 0.3, G[2] - 0.3]
        # source: M4 bar extended to the outer side; a wide M5 riser (inside the bbox margin, 0.5 um clear of the
        # drain stacks) with a VIA4 array, down to the bus (was a 0.4 um riser: ~4-5 ohm per device)
        dgap = _wide_space(ctx.rules, max(D[2] - D[0], 1.6)) + 0.1         # to the drain stack (Mx.S.3 / S.4)
        rmin = P('source_riser_min')
        e = min(-rmin, D[0] - i.x - dgap) if not mirror else max(rmin, D[2] - i.x + dgap)
        xsrc = (ox - 2.45, ox + e) if not mirror else (ox + e, ox + 2.45)
        if not mirror:
            c.rect('metal4', (xsrc[0], S[1], S[0] + 0.3, S[3]))
        else:
            c.rect('metal4', (S[2] - 0.3, S[1], xsrc[1], S[3]))
        c.via('via_local5', (xsrc[0], S[1], xsrc[1], S[3]))
        c.rect('local5', (xsrc[0], y_bus - hb, xsrc[1], S[3]), net=src)
        if src == bulk:         # M6 is the same net down to the bus: double the riser (VIA5 array)
            c.rect('local6', (xsrc[0], y_bus - hb, xsrc[1], S[1]), net=src)
            # above the bus (its own VIA5 array, 0.4 um clear of the bus array: a bus over 2.4 um no longer overlaps
            # it, api 1.6.1: two cut grids on top of each other gave VIA5.W.1 / VIA5.S.x)
            c.via('via_local6', (xsrc[0], snap(y_bus + max(1.2, hb + 0.2)), xsrc[1], S[1]))
        else:                   # bulk bus on M6: the M6 riser stops riser_gap above its top edge, VIA5 array along it
            # (api 1.6.1: was y_bus + 1.6, i.e. 0.6 um above a 2 um bus; a bus wider than 3.2 um reached into the
            # source riser and shorted source and bulk, LVS CB_CMOS_GM_P S = VDD)
            yr = snap(y_bus + hb + riser_gap)
            c.rect('local6', (xsrc[0], yr, xsrc[1], S[1]), net=src)
            c.via('via_local6', (xsrc[0], yr, xsrc[1], S[1]))
        # source plate (M5 + M6) over the device on the S-bar height, VIA4 array along the whole S bar: the
        # sources of A and B are joined over the devices (S-to-S was riser + bus + riser, 2-5.6 ohm)
        c.via('via_local5', (S[0] + 0.3, S[1], S[2] - 0.05, S[3]) if not mirror else (S[0] + 0.05, S[1], S[2] - 0.3, S[3]))
        splate.append((min(xsrc[0], S[0]), S[1], max(xsrc[1], S[2]), S[3]))
        # bulk: inner (+ outer, tied to the same net here) ring bottom -> M6 riser to the bulk bus
        # (on the far side of the device: the source riser now fills the near-side bbox margin)
        # (overlaps the right ends of the inner ring, x2 - 1.56, and the outer ring bottoms)
        if kind == 'nmos':
            c.stack('metal1', 'local6', (bx[0], -1.74, bx[1], -1.0))
        else:
            c.stack('metal1', 'local6', (bx[0], -1.21, bx[1], -1.0))
        c.rect('local6', (bx[0], y_bus - hb, bx[1], -1.0), net=bulk)
    if splate and P('source_plate'):
        pb = (min(b[0] for b in splate), max(b[1] for b in splate), max(b[2] for b in splate), min(b[3] for b in splate))
        # metal over the whole device height (no M5/M6 in the pcell; gate bands >= 3 um above, bulk stacks end at
        # y = -1.0), kept below 4.95 um (no wide-metal spacing class); via arrays stay on the S-bar height
        y_hi = snap(min(wr + 1.2, -0.3 + P('source_plate_top')))
        for lay in ('local5', 'local6'):
            c.rect(lay, (pb[0], -0.3, pb[2], max(y_hi, pb[3])), net=src)
        for b in splate:
            c.via('via_local6', (b[0] + 0.05, pb[1] + 0.1, b[2] - 0.05, pb[3]))     # 0.1: clear of the riser arrays
        c.notes['splate'] = (pb[0], -0.3, pb[2], max(y_hi, pb[3]))
    # straps and leg landings (``leg_pads``: the stacks under each leg, for the split M8 drain bus, layout.hier G35)
    pads = []
    for (t, net), (lay, yy) in straps.items():
        width = hgate if t == 'G' else hrf
        left = net == L
        xl = -xo if left else min(xs[(t, net)]) - 0.3
        xr = xo if not left else max(xs[(t, net)]) + 0.3
        c.rect(lay, (xl, yy - width / 2, xr, yy + width / 2))
        pad = (-xo, yy - width / 2, -xi, yy + width / 2) if left else (xi, yy - width / 2, xo, yy + width / 2)
        c.stack(lay, 'leg', pad)
        pads.append({'net': net, 'band': t, 'layer': lay, 'box': pad})
    # buses
    xb = (-total / 2.0, total / 2.0)
    # tagged (NetShort registry, api 1.6.1): source bus M5, bulk bus M6 and the risers above are checked against each
    # other when the cell is drawn (an untagged bus let the S / B short above reach LVS)
    c.rect('local5', (xb[0], y_bus - hb, xb[1], y_bus + hb), net=src)
    c.rect('local6', (xb[0], y_bus - hb, xb[1], y_bus + hb), net=bulk)
    if src == bulk:
        c.via('via_local6', (xb[0] + 0.2, y_bus - hb + 0.2, xb[1] - 0.2, y_bus + hb - 0.2))
        c.port(src, 'local6', (xb[0], y_bus - hb, xb[0] + 1.0, y_bus + hb))
    else:
        c.port(src, 'local5', (xb[0], y_bus - hb, xb[0] + 1.0, y_bus + hb))
        c.port(bulk, 'local6', (xb[1] - 1.0, y_bus - hb, xb[1], y_bus + hb))
    ytop, ybot = y_gp + hgate / 2, y_dp - hrf / 2
    c.rect('leg', (-xo, ybot, -xi, ytop))
    c.rect('leg', (xi, ybot, xo, ytop))
    c.port(L, 'leg', (-xo, ybot, -xi, ytop))
    c.port(R, 'leg', (xi, ybot, xo, ytop))
    c.notes.update(y_dp_bot=y_dp - hrf / 2, y_bot=y_bus - hb, y_top=ytop, y_bus=y_bus, width=total, src=src, bulk=bulk,
                   style='ABBA' if halves % 2 == 0 else 'AB', nets=(L, R), bus_half=hb, leg_pads=pads, strap_width=hrf)
    return c
