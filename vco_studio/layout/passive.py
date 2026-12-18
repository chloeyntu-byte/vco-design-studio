"""Top-level device groups (fixed capacitors, current-source rows) and the DECAP cell."""
from . import layers as _layers, params, pcells
from .ctx import mos_params, mim_params
from .gm import columns, riser_stack
from .pcells import snap

params.module('fixed_caps', 'Fixed capacitors across the legs (C0/C0_R, CFP, C0B ...): MIM per row, PLUS strap to its leg, '
                            'MINUS strap to the other leg (M8 + M9 pads on the legs), BULK -> M6 -> VSS trunk.')
params.module('src_row', 'Current-source rows (MB / MBP / BIAS MB): m pcells in a row, D bus M5 below, S bus M6, G bus M4 above. '
                         'Instance scope = device name (e.g. `src_row.MBP.bus_width`).')
params.module('decap', 'DECAP column: VDD-VSS MIMs, PLUS strap (VDD, M8) left, MINUS strap (VSS, M8) right.')
_D = params.declare
_D('fixed_caps.strap_width', 5.0, lo=1.0, hi=12.0, cat=('R', 'C'), doc='PLUS / MINUS M8 strap to the legs and the M9 leg pad height (= rules rf_min_width)')
_D('fixed_caps.row_gap', 2.0, lo=2.0, hi=20.0, cat=('area', 'C', 'DRC'), doc='MIM body to MIM body between rows (CBM.S.1)')
_D('src_row.device_gap_nmos', 1.5, lo=1.5, hi=20.0, cat=('area', 'DRC'), doc='bbox gap between the nmos pcells of a row')
_D('src_row.device_gap_pmos', 0.5, lo=0.5, hi=20.0, cat=('area', 'DRC'), doc='bbox gap between the pmos pcells of a row')
_D('src_row.bus_width', 2.0, lo=1.0, hi=10.0, cat=('R', 'area'), doc='D bus (M5) and S bus (M6) height')
_D('src_row.bus_gap', 0.6, lo=0.6, hi=5.0, cat=('C', 'area', 'DRC'), doc='device bbox to the D bus, D bus to S bus')
_D('src_row.gate_bus_width', 0.8, lo=0.4, hi=5.0, cat=('R', 'area'), doc='G bus (M4) height above the row')
_D('src_row.drain_riser_pitch', 2.0, lo=1.0, hi=10.0, cat=('R',), doc='one 0.4 um M2 drain riser per this much D bar')
_D('src_row.gate_riser_pitch', 2.5, lo=1.0, hi=10.0, cat=('R',), doc='one M3 gate riser per this much G bar')
_D('decap.row_gap', 3.0, lo=2.6, hi=20.0, cat=('area', 'DRC'), doc='MIM body pitch margin in the DECAP column (CBM.S.2: 2.6 um once the CTMDMY area exceeds 40000 um2)')
_D('decap.vdd_strap_width', 3.5, lo=1.0, hi=12.0, cat=('R',), doc='VDD M8 strap over the PLUS tabs')
_D('decap.vss_strap_extra', 2.0, lo=0.5, hi=10.0, cat=('R',), doc='VSS M8 strap: MINUS frame width + this much beyond')
_D('decap.mom_row_gap', 1.0, lo=0.5, hi=20.0, cat=('area', 'DRC'), doc='gap between two MOM units of a DECAP column (unit outline to outline)')


def fixed_caps(c, devs, y_top, xi, xo, hrf, vss_x, left_net='OUTP'):
    """Fixed capacitors across the legs (C0 or C0A/C0B), stacked downwards from y_top.

    A capacitor whose PLUS node is the left leg net is placed R0 (PLUS tab left), otherwise MY.
    BULK -> M6 strap to the left VSS trunk at x = vss_x. Returns the lowest y used. hrf: None = fixed_caps.strap_width."""
    if hrf is None or hrf == c.rules['spacing']['rf_min_width']:
        hrf = params.get('fixed_caps.strap_width')
    y = y_top
    for d in devs:
        if d.get('cap') == 'mom':
            y = fixed_cap_mom(c, d, y, xi, xo, vss_x, left_net)
            continue
        g = pcells.mim(d['lt'], d['wt'])
        hm = g['shapes']['nw'][0][1][3]
        wb = d['wt'] + 3.52
        left_plus = d['nodes']['p'] == left_net
        oy = snap(y - max(hm, hrf) / 2.0 - hm / 2.0)
        ox = snap(-wb / 2.0) if left_plus else snap(wb / 2.0)
        inst = c.pcell(d['name'], pcells.cell('cap'), mim_params(d), ox, oy, 'R0' if left_plus else 'MY')
        cy = oy + hm / 2.0
        pl, mi = inst.term('PLUS')[1], inst.term('MINUS')[1]
        lt, rt = (pl, mi) if left_plus else (mi, pl)
        c.rect('top-1', (-xo, cy - hrf / 2, lt[2], cy + hrf / 2))
        c.rect('top-1', (rt[0], cy - hrf / 2, xo, cy + hrf / 2))
        for x1, x2 in ((-xo, -xi), (xi, xo)):
            c.rect('leg', (x1, cy - hrf / 2, x2, cy + hrf / 2))
            c.via('via_leg', (x1, cy - hrf / 2, x2, cy + hrf / 2))
        # BULK ring bottom strip -> M6 -> left trunk
        rb = inst.box((0.6, 0.5, d['wt'] + 2.9, 1.5))
        yb = (rb[1], rb[3])
        bx = (rb[0], rb[0] + 0.9)
        c.stack('metal1', 'local6', (bx[0], yb[0], bx[1], yb[1]))
        c.rect('local6', (vss_x - 0.3, yb[0], bx[1], yb[1]))
        c.via('via_top-2', (vss_x - 0.1, yb[0], vss_x + 0.1, yb[1]))
        # next capacitor: CBM.S.1 (2.0 um) between the MIM bodies (was 1.0: one CBM.S.1 per design)
        y = snap(oy - (max(hm, hrf) - hm) / 2.0 - params.get('fixed_caps.row_gap'))
    return y


def fixed_cap_mom_plan(d, y_top, xi, xo, vss_x, left_net='OUTP'):
    """MOM fixed capacitor across the legs (round 2: capacitors through blocks.capunit, MOM default): the unit turned
    a quarter so its PLUS / MINUS pads (M7) face the legs (R90: PLUS left; R270: PLUS right), each pad VIA7 to an M8
    strap to its leg and stacked M8 -> M9 onto it (the strap is as tall as the body side); BULK (poly shield, VSS) M1 bar ->
    up past the unit -> M1..M6 stack -> M6 to the VSS rail at x = vss_x (VIA6), above the body (no other net crosses a
    MOM below M8). Returns {'orient', 'origin', 'rects', 'stacks', 'vias', 'boxes', 'y_next', 'nets'}."""
    from .blocks.capunit import cap_unit_footprint
    from .geom import xform_box
    geo = {k: d[k] for k in ('nv', 'nh', 'w', 's', 'stm', 'spm')}
    nets = {'PLUS': d['nodes']['p'], 'MINUS': d['nodes']['n'], 'BULK': d['nodes'].get('b', 'VSS')}
    w, h, terms = cap_unit_footprint('mom', geo, nets)
    lp = d['nodes']['p'] == left_net
    if h > 2 * xi - 1.0:
        raise ValueError('%s: MOM fixed cap %.2f um wide does not fit the %.2f um leg gap' % (d['name'], h, 2 * xi))
    gap_b = 2.0                                             # BULK M6 line above the unit
    yb = snap(y_top - gap_b - 1.0 - w)                      # unit y range yb .. yb + w
    orient = 'R90' if lp else 'R270'
    ox, oy = (snap(h / 2.0), yb) if lp else (snap(-h / 2.0), snap(yb + w))
    T = lambda b: tuple(snap(v) for v in xform_box(b, ox, oy, orient))
    pp, mp, bp = T(terms['PLUS'][1]), T(terms['MINUS'][1]), T(terms['BULK'][1])
    lpad, rpad = (pp, mp) if lp else (mp, pp)
    rects, stacks, vias = [], [], []
    # M8 straps (a wide M7 strap merged with the pad faces the MOM body 0.3 um away: M7.S.3): VIA7 over each pad
    stacks.append(('top-2', 'top-1', lpad))
    stacks.append(('top-2', 'top-1', rpad))
    rects.append(('top-1', (-xo, lpad[1], lpad[2], lpad[3])))
    rects.append(('top-1', (rpad[0], rpad[1], xo, rpad[3])))
    stacks.append(('top-1', 'leg', (-xo, lpad[1], -xi, lpad[3])))
    stacks.append(('top-1', 'leg', (xi, rpad[1], xo, rpad[3])))
    # BULK bar (M1, vertical after the turn) up past the unit, stack to M6, M6 to the VSS rail
    yl = snap(yb + w + 1.0)
    rects.append(('metal1', (bp[0], bp[1], bp[2], yl + 1.0)))
    bx = (min(bp[0], bp[2] - 0.4), yl, max(bp[2], bp[0] + 0.4), yl + 1.0)
    stacks.append(('metal1', 'local6', bx))
    rects.append(('local6', (min(vss_x - 0.3, bx[0]), yl, max(vss_x + 0.3, bx[2]), yl + 1.0)))
    vias.append(('via_top-2', (vss_x - 0.1, yl, vss_x + 0.1, yl + 1.0)))
    ub = T((0.0, 0.0, w, h))
    boxes = [ub] + [b for _, b in rects] + [b for _, _, b in stacks]
    L = _layers.active_layer          # the plan names the PDK's layers (roles resolved for the build in progress)
    rects = [(L(l), b) for l, b in rects]
    stacks = [(L(a), L(c), b) for a, c, b in stacks]
    vias = [(L(v), b) for v, b in vias]
    return {'orient': orient, 'origin': (ox, oy), 'rects': rects, 'stacks': stacks, 'vias': vias, 'boxes': boxes,
            'geo': geo, 'nets': nets, 'y_next': snap(yb - params.get('fixed_caps.row_gap'))}


def fixed_cap_mom(c, d, y_top, xi, xo, vss_x, left_net='OUTP'):
    from .blocks.capunit import cap_unit
    from .ctx import Ctx as _C  # noqa: F401
    P = fixed_cap_mom_plan(d, y_top, xi, xo, vss_x, left_net)

    class _K(object):                                      # cap_unit needs rules / top only
        rules = c.rules
        top = 'FIX'
    u = cap_unit(_K, 'mom', dict(P['geo'], name=d['name']), P['nets'])
    u.name = 'FIXCAP_%s_%s' % (d['name'], u.name)
    c.inst(d['name'], u, P['origin'][0], P['origin'][1], P['orient'])
    for lay, b in P['rects']:
        c.rect(lay, b)
    for lo, hi, b in P['stacks']:
        c.stack(lo, hi, b)
    for v, b in P['vias']:
        c.via(v, b)
    return P['y_next']


def copy_range(d, copies=None):
    """Copy indices of device d a source row draws: all m, or ``copies`` [k0, k1) (a row split over two sides),
    'left' (the first ceil(m / 2)) or 'right' (the rest)."""
    if copies is None:
        return list(range(d['m']))
    if copies in ('left', 'right'):
        h = (d['m'] + 1) // 2
        copies = (0, h) if copies == 'left' else (h, d['m'])
    k0, k1 = int(copies[0]), int(copies[1])
    if not (0 <= k0 <= k1 <= d['m']):
        raise ValueError('%s: copies %s outside 0..%d' % (d['name'], copies, d['m']))
    return list(range(k0, k1))


def src_row(c, d, x0, y0, names=None, copies=None):
    """Row of m pcells (R0) of one current-source device, left edge x0, device origin y0; ``copies`` [k0, k1): only
    those copies (named <dev>_k as in the full row: a device split over two rows, both halves in parallel in LVS).

    D bars -> M2 risers -> M5 D bus below; S -> M4 -> stack to M6 -> S bus (M6) further below;
    bulk ring(s) -> M6 risers to the S bus when B == S (else to a separate M6 bus -- not needed
    for the class-B sources); G -> M3 risers -> M4 G bus above. Returns port boxes."""
    if _channel_mos(d['kind']):
        from . import chan
        return chan.src_row(c, d, x0, y0, names, copies)
    kind = d['kind']
    cell = pcells.cell(kind)
    if d['nodes']['b'] != d['nodes']['s']:
        raise ValueError('%s: source rows assume B == S' % d['name'])
    P = params.scope('src_row', d['name'])
    geo = pcells.mos(kind, d['w'], d['nf'], d['l'])
    wbox = geo['bbox'][2] + 2.48
    gap = row_gap(kind, d['name'])
    wr = d['w']
    hb, bg, hg = P('bus_width') / 2.0, P('bus_gap'), P('gate_bus_width') / 2.0
    y_d = snap(y0 - 2.77 - bg - hb)
    y_s = snap(y_d - hb - bg - hb)
    y_g = snap(y0 + wr + 2.77 + bg + hg)
    xs = []
    x = x0
    for k in copy_range(d, copies):
        ox = snap(x + 2.48)
        name = d['name'] if d['m'] == 1 else '%s_%d' % (d['name'], k)
        i = c.pcell(name, cell, mos_params(d), ox, y0, 'R0')
        D, G, S = i.term('D')[1], i.term('G')[1], i.term('S')[1]
        nr = max(1, int((D[2] - D[0]) // P('drain_riser_pitch')))
        for j in range(nr):
            cx = D[0] + (j + 0.5) * (D[2] - D[0]) / nr
            c.rect('metal2', (cx - 0.2, y_d - hb, cx + 0.2, D[3]))
            c.stack('metal2', 'local5', (cx - 0.2, y_d - 0.8, cx + 0.2, y_d + 0.8))
        ng = max(1, int((G[2] - G[0]) // P('gate_riser_pitch')))
        for j in range(ng):
            cx = G[0] + (j + 0.5) * (G[2] - G[0]) / ng
            c.rect('metal3', (cx - 0.15, G[1], cx + 0.15, y_g + 0.4))
            c.rect('metal3', (cx - 0.25, y_g - 0.35, cx + 0.25, y_g + 0.35))     # 2 x 3 VIA3 under the wide G bus (VIA3.R.2/R.3)
            c.via('via3', (cx - 0.25, y_g - 0.35, cx + 0.25, y_g + 0.35))
        xsrc = (ox - 2.25, ox - 1.85)
        c.rect('metal4', (xsrc[0], S[1], S[0] + 0.3, S[3]))
        # low-R source (rc-annot lessons): M4 -> M6 stack over the whole S bar and M6 plates over the device
        # down to the S bus (above the D bus M5 and the D risers, which stop at M5); was one 0.4 um riser
        for x0, x1 in columns(xsrc[0], S[2]):      # merges the S and bulk risers (B == S): no M6 notches
            c.stack('metal4', 'local6', (x0, S[1], x1, S[3]))
            c.rect('local6', (x0, y_s - hb, x1, S[3]))
        if kind == 'nmos':
            c.stack('metal1', 'local6', (ox - 1.4, y0 - 1.74, ox - 0.3, y0 - 1.0))
        else:
            c.stack('metal1', 'local6', (ox - 1.4, y0 - 1.21, ox - 0.3, y0 - 1.0))
        c.rect('local6', (ox - 1.4, y_s - hb, ox - 0.3, y0 - 1.0))
        xs.append((ox - 2.48, ox + geo['bbox'][2]))
        x += wbox + gap
    xl, xr = xs[0][0], xs[-1][1]
    # one M6 sheet under the whole row (S bus .. ring bottoms; B == S): joins every source/bulk plate, no notches
    c.rect('local6', (xl, y_s - hb, xr, y0 - 1.0))
    ports = {'D': (c.layer('local5'), (xl, y_d - hb, xr, y_d + hb)),
             'S': (c.layer('local6'), (xl, y_s - hb, xr, y_s + hb)),
             'G': (c.layer('metal4'), (xl, y_g - hg, xr, y_g + hg))}
    for lay, b in ports.values():
        c.rect(lay, b)
    return {'ports': ports, 'box': (xl, y_s - hb, xr, y_g + hg), 'y_d': y_d, 'y_s': y_s, 'y_g': y_g}


def row_gap(kind, inst=None):
    return params.get('src_row.device_gap_nmos' if kind == 'nmos' else 'src_row.device_gap_pmos', inst)


def row_width(d):
    """Width of a source row of device d (m pcells), um (any terminal frame: the model bbox; mos_dgs x1 = -2.48)."""
    from . import chan
    bb = chan.mos_geo(d)[1]['bbox']
    w = bb[2] - bb[0]
    return d['m'] * w + (d['m'] - 1) * row_gap(d['kind'], d['name'])


def row_below_height(d):
    """Height a source row needs above its origin bottom (device origin y0 = top - this): wr + 2.77 + bus_gap + G bus."""
    if _channel_mos(d['kind']):
        from . import chan
        return chan.src_row_below_height(d)
    P = params.scope('src_row', d['name'])
    return d['w'] + 2.77 + P('bus_gap') + P('gate_bus_width')


def decap_cell(ctx, phys):
    """Column of identical VDD-VSS MIMs: PLUS tabs on a left M8 strap (VDD), MINUS frames on a
    right M8 strap (VSS), BULK rings -> M6 -> right strap."""
    devs = phys['devices']
    d0 = devs[0]
    if d0.get('cap') == 'mom':
        # v1 floorplans with a MOM DECAP (capacitor decap = mom): the round-2 column (capunit), top at y = 4 as before
        plan = decap_column_plan('mom', {k: d0[k] for k in ('nv', 'nh', 'w', 's', 'stm', 'spm')}, len(devs))
        col = decap_column(ctx, ctx.cellname('DECAP_COL'), plan)
        c = ctx.new(ctx.cellname('DECAP'))
        dy = snap(4.0 - plan['H'])
        c.inst('COL', col, 0.0, dy)
        for k, p_ in col.ports.items():
            b = p_[1]
            c.port(k, p_[0], (b[0], b[1] + dy, b[2], b[3] + dy))
        c.notes.update(height=plan['H'] - 4.0, width=plan['w'], x_left=plan['x0'], x_right=plan['x1'])
        return c
    c = ctx.new(ctx.cellname('DECAP'))
    g = pcells.mim(d0['lt'], d0['wt'])
    hm = g['shapes']['nw'][0][1][3]
    pitch = snap(hm + params.get('decap.row_gap'))
    wt = d0['wt']
    xl = (-2.5 + 0.5 - params.get('decap.vdd_strap_width'), -2.5 + 0.5)    # VDD strap overlapping the PLUS tabs
    xr = (wt + 4.36, wt + 6.02 + params.get('decap.vss_strap_extra'))     # VSS strap over the MINUS frames and beyond
    n = len(devs)
    for k, d in enumerate(devs):
        y = snap(-(k + 1) * pitch + 1.25)
        inst = c.pcell(d['name'], pcells.cell('cap'), mim_params(d), 0.0, y, 'R0')
        rb = (wt + 2.1, y + 0.6, wt + 2.95, y + hm - 0.6)
        c.stack('metal1', 'local6', rb)
        c.rect('local6', (rb[0], rb[1], xr[1], rb[3]))
        c.stack('local6', 'top-1', (xr[0] + 1.7, rb[1], xr[1], rb[3]))
    ytop, ybot = 4.0, snap(-n * pitch)          # straps run 4 um above the first capacitor: M7 feed lands there
    c.rect('top-1', (xl[0], ybot, xl[1], ytop))
    c.rect('top-1', (xr[0], ybot, xr[1], ytop))
    c.port('VDD', 'top-1', (xl[0], ytop - 3.0, xl[1], ytop))
    c.port('VSS', 'top-1', (xr[0], ybot, xr[1], ybot + 3.0))
    c.notes.update(height=-ybot, width=xr[1] - xl[0], x_left=xl[0], x_right=xr[1])
    return c


def _channel_mos(kind):
    """The PDK's MOS frame (of ``kind``) uses the channel wiring (wiring.STRATEGIES)."""
    from . import wiring
    return wiring.channel([wiring.mos_role(kind)], block='source row')


def _channel_mim():
    """The PDK's MIM frame uses the channel wiring (wiring.STRATEGIES)."""
    from . import wiring
    return wiring.channel([wiring.cap_role()], block='decap')


def decap_column_plan(kind, unit, rows):
    """Local geometry of a DECAP column (engine/frame.decap, round 2): ``rows`` equal units bottom-up between a bottom
    MINUS band and a top PLUS band (``decap.bar_width``), x from ``x0`` to ``x1``; ports VDD (top band of the PLUS
    strap) and VSS (bottom band of the MINUS strap), both M8.

    kind 'mom' (binding_device through blocks.capunit, unit {nv, nh, w, s, stm, spm} in um): M7 pads PLUS (top of each
    unit) / MINUS (bottom) -> VIA7 -> two M8 straps over the units (M8 is free above a MOM, M1-M7). kind 'mim'
    (binding_device, unit {lt, wt, mimflag}): PLUS tab on a left M8 strap, MINUS frame + BULK on a right M8 strap."""
    if kind != 'mom' and _channel_mim():
        from . import chan
        return chan.decap_column_plan(kind, unit, rows)
    hb, gb = params.get('decap.bar_width'), 2.0
    yu0 = hb + gb
    P = {'kind': kind, 'unit': dict(unit), 'rows': int(rows), 'hb': hb, 'gb': gb, 'yu0': yu0}
    if kind == 'mom':
        from .blocks.capunit import cap_unit_footprint
        w, h, terms = cap_unit_footprint('mom', unit, {'PLUS': 'VDD', 'MINUS': 'VSS', 'BULK': 'VSS'})
        pp, mp = terms['PLUS'][1], terms['MINUS'][1]
        sw = min(params.get('decap.vdd_strap_width'), (pp[2] - pp[0]) / 3.0)
        pitch = snap(h + params.get('decap.mom_row_gap'))
        P.update(hm=h, pitch=pitch, x0=0.0, x1=snap(w), xv=(pp[0], snap(pp[0] + sw)), xs=(snap(pp[2] - sw), pp[2]),
                 pad_p=pp, pad_m=mp)
    else:
        from . import pcells as _pc
        lt, wt = unit['lt'], unit['wt']
        g = _pc.mim(lt, wt)
        hm = g['shapes']['nw'][0][1][3]
        P.update(hm=hm, pitch=snap(hm + params.get('decap.row_gap')), x0=-2.0 - params.get('decap.vdd_strap_width'),
                 x1=wt + 6.02 + params.get('decap.vss_strap_extra'), bb=g['bbox'])
        P.update(xv=(P['x0'], -2.0), xs=(wt + 4.36, P['x1']))
    yu1 = snap(yu0 + (int(rows) - 1) * P['pitch'] + P['hm'])
    H = snap(yu1 + gb + hb)
    P.update(yu1=yu1, H=H, w=snap(P['x1'] - P['x0']), ys=[snap(yu0 + k * P['pitch']) for k in range(int(rows))],
             vport=(P['xv'][0], snap(H - hb), P['xv'][1], H), sport=(P['xs'][0], 0.0, P['xs'][1], hb))
    boxes = [(P['xv'][0], yu0, P['xv'][1], H), (P['xs'][0], 0.0, P['xs'][1], yu1)]
    for y in P['ys']:
        if kind == 'mom':
            boxes.append((0.0, y, P['x1'], y + P['hm']))
        else:
            bb = P['bb']
            boxes += [(bb[0], y + bb[1], bb[2], y + bb[3]), (unit['wt'] + 2.1, y + 0.6, P['x1'], y + P['hm'] - 0.6)]
    from .geom import union as _u
    P['bbox'] = _u(boxes)
    return P


def decap_column(ctx, name, plan):
    """Draw a DECAP column (:func:`decap_column_plan`); device names C0.. bottom-up."""
    if plan.get('wiring') == 'channel':
        from . import chan
        return chan.decap_column(ctx, name, plan)
    c = ctx.new(name)
    hb = plan['hb']
    if plan['kind'] == 'mom':
        from .blocks.capunit import cap_unit
        u = cap_unit(ctx, 'mom', dict(plan['unit'], name='C0'), {'PLUS': 'VDD', 'MINUS': 'VSS', 'BULK': 'VSS'})
        for k, y in enumerate(plan['ys']):
            c.inst('C%d' % k, u, 0.0, y)
            pp, mp = plan['pad_p'], plan['pad_m']
            c.stack('top-2', 'top-1', (plan['xv'][0], snap(y + pp[1]), plan['xv'][1], snap(y + pp[3])))
            c.stack('top-2', 'top-1', (plan['xs'][0], snap(y + mp[1]), plan['xs'][1], snap(y + mp[3])))
    else:
        wt, hm, xr1 = plan['unit']['wt'], plan['hm'], plan['x1']
        for k, y in enumerate(plan['ys']):
            d = dict(plan['unit'], name='C%d' % k)
            c.pcell(d['name'], pcells.cell('cap'), mim_params(d), 0.0, y, 'R0')
            rb = (wt + 2.1, y + 0.6, wt + 2.95, y + hm - 0.6)
            c.stack('metal1', 'local6', rb)
            c.rect('local6', (rb[0], rb[1], xr1, rb[3]))
            c.stack('local6', 'top-1', (plan['xs'][0] + 1.7, rb[1], xr1, rb[3]))
    c.rect('top-1', (plan['xv'][0], plan['yu0'], plan['xv'][1], plan['H']))
    c.rect('top-1', (plan['xs'][0], 0.0, plan['xs'][1], plan['yu1']))
    c.port('VDD', 'top-1', plan['vport'])
    c.port('VSS', 'top-1', plan['sport'])
    c.notes.update(height=plan['H'], width=plan['w'], x_left=plan['x0'], x_right=plan['x1'], rows=plan['rows'], kind=plan['kind'])
    return c


# ------------------------------------------------------------------------------------- capacitor rows across legs

def cross_row_plan(devs, y_top, legs, vss_xs, hrf=None, margin=2.0):
    """Capacitors hung across any two legs of a leg set, in rows under ``y_top`` (Du same side round 2: C0 / C0B, the
    cross-coupling CCA / CCB below the cores). ``legs``: {net: (x1, x2)} in the parent frame (M9 legs that run through
    the rows); ``vss_xs``: (left trunk x, right trunk x) for the BULK M6 lines (nearest side). Straps (MOM and MIM) are
    ``fixed_caps.strap_width`` tall (MOM: centred on the unit, over its pads).

    Items: a device whose PLUS and MINUS are both leg nets (MOM: every capacitor; MIM: a whole fixed cap such as C0 /
    C0_R) is one item; two MIM halves sharing their MINUS (Du split caps CCA + CCA_R, back-to-back series) are one item
    drawn in one row (each half next to its own leg, MINUS frames joined by an M8 strap under the legs in between).
    Rows: items in order, first row whose leg spans (plus ``margin``) do not overlap. A MOM is the capunit turned a
    quarter (R90: PLUS left; R270: PLUS right) centred in the first leg gap from its PLUS leg towards the other leg;
    VIA7 to M8 straps to both legs (under any leg in between), M8 -> M9 stack on each landing; BULK M1 bar up past
    the unit -> M1..M6 -> M6 line to the nearest VSS trunk (VIA6). MIM: as fixed_caps (PLUS tab / MINUS frame M8 straps,
    VIA8 + M9 pad on the leg, BULK ring strip -> M6 -> trunk).

    Returns {'rows': [...], 'draw': [(op, args)], 'boxes', 'ports': {net: box}, 'y_next'}."""
    from .blocks.capunit import cap_unit_footprint
    from .geom import xform_box
    if hrf is None:
        hrf = params.get('fixed_caps.strap_width')
    by = {d['name']: d for d in devs}
    legs = {n: (float(b[0]), float(b[1])) for n, b in legs.items()}
    items, used = [], set()
    for d in devs:
        if d['name'] in used:
            continue
        p, n = d['nodes']['p'], d['nodes']['n']
        if p in legs and n in legs:
            items.append({'kind': 'direct', 'devs': [d], 'nets': (p, n)})
            used.add(d['name'])
            continue
        if p not in legs:
            raise ValueError('%s: PLUS %s is on none of the legs %s' % (d['name'], p, sorted(legs)))
        mate = [e for e in devs if e['name'] not in used and e is not d and e['nodes']['n'] == n and e['nodes']['p'] in legs]
        if len(mate) != 1 or d.get('cap') == 'mom' or mate[0].get('cap') == 'mom':
            raise ValueError('%s: MINUS %s is no leg and has no MIM series partner' % (d['name'], n))
        items.append({'kind': 'pair', 'devs': [d, mate[0]], 'nets': (p, mate[0]['nodes']['p']), 'mid': n})
        used |= {d['name'], mate[0]['name']}
    # rows
    rows = []
    for it in items:
        a, b = it['nets']
        it['span'] = (min(legs[a][0], legs[b][0]), max(legs[a][1], legs[b][1]))
        for r in rows:
            if all(it['span'][1] + margin <= o['span'][0] or o['span'][1] + margin <= it['span'][0] for o in r):
                r.append(it)
                break
        else:
            rows.append([it])
    draw, boxes, ports = [], [], {}

    def land(net, box):
        b = ports.get(net)
        ports[net] = box if b is None else (min(b[0], box[0]), min(b[1], box[1]), max(b[2], box[2]), max(b[3], box[3]))

    def vss_of(x):
        return vss_xs[0] if x <= 0 else vss_xs[1]

    def gaps(a, b):
        """leg gaps from leg a towards leg b: [(x1, x2)] nearest first."""
        lo, hi = sorted([legs[a], legs[b]])
        inner = sorted([v for v in legs.values() if lo[1] <= v[0] and v[1] <= hi[0]])
        edges = [lo[1]] + [e for v in inner for e in v] + [hi[0]]
        gs = [(edges[2 * k], edges[2 * k + 1]) for k in range(len(edges) // 2)]
        return gs if legs[a][0] < legs[b][0] else gs[::-1]

    y = snap(y_top)
    for r in rows:
        y_next = y
        for it in r:
            if it['kind'] == 'direct' and it['devs'][0].get('cap') == 'mom':
                d = it['devs'][0]
                geo = {k: d[k] for k in ('nv', 'nh', 'w', 's', 'stm', 'spm')}
                nets = {'PLUS': d['nodes']['p'], 'MINUS': d['nodes']['n'], 'BULK': d['nodes'].get('b', 'VSS')}
                w, h, terms = cap_unit_footprint('mom', geo, nets)
                pa, pb = it['nets']
                g = next((g for g in gaps(pa, pb) if g[1] - g[0] >= h + 2.0), None)
                if g is None:
                    raise ValueError('%s: MOM %.2f um wide fits no leg gap between %s and %s' % (d['name'], h, pa, pb))
                cx = snap((g[0] + g[1]) / 2.0)
                plus_left = legs[pa][0] < legs[pb][0]
                yb = snap(y - 3.0 - max(w, hrf) / 2.0 - w / 2.0)
                orient = 'R90' if plus_left else 'R270'
                ox, oy = (snap(cx + h / 2.0), yb) if plus_left else (snap(cx - h / 2.0), snap(yb + w))
                T = lambda bb: tuple(snap(v) for v in xform_box(bb, ox, oy, orient))
                pp, mp, bp = T(terms['PLUS'][1]), T(terms['MINUS'][1]), T(terms['BULK'][1])
                lpad, rpad = (pp, mp) if plus_left else (mp, pp)
                ln, rn = (pa, pb) if plus_left else (pb, pa)
                L, R = legs[ln], legs[rn]
                draw.append(('mom', (d, geo, nets, ox, oy, orient)))
                cyu = snap(yb + w / 2.0)
                hs = max(hrf, pad_h := lpad[3] - lpad[1]) / 2.0      # strap: fixed_caps.strap_width tall (R), >= the pad
                for pad, leg, net, left in ((lpad, L, ln, True), (rpad, R, rn, False)):
                    draw.append(('stack', ('top-2', 'top-1', pad)))
                    s = (leg[0], cyu - hs, pad[2], cyu + hs) if left else (pad[0], cyu - hs, leg[1], cyu + hs)
                    draw.append(('rect', ('top-1', s)))
                    lb = (leg[0], cyu - hs, leg[1], cyu + hs)
                    draw.append(('stack', ('top-1', 'leg', lb)))
                    land(net, lb)
                    boxes.append(s)
                yl = snap(yb + w + 1.0)
                draw.append(('rect', ('metal1', (bp[0], bp[1], bp[2], yl + 1.0))))
                bx = (min(bp[0], bp[2] - 0.4), yl, max(bp[2], bp[0] + 0.4), yl + 1.0)
                draw.append(('stack', ('metal1', 'local6', bx)))
                vx = vss_of(cx)
                draw.append(('rect', ('local6', (min(vx - 0.3, bx[0]), yl, max(vx + 0.3, bx[2]), yl + 1.0))))
                draw.append(('via', ('via_top-2', (vx - 0.1, yl, vx + 0.1, yl + 1.0))))
                boxes += [T((0.0, 0.0, w, h)), (min(vx - 0.3, bx[0]), yl, max(vx + 0.3, bx[2]), yl + 1.0)]
                y_next = min(y_next, snap(min(yb, cyu - hs) - params.get('fixed_caps.row_gap')))
                continue
            # MIM: one device across two legs (direct) or two halves joined by their MINUS frames (pair)
            ds = it['devs']
            hm = max(pcells.mim(d['lt'], d['wt'])['shapes']['nw'][0][1][3] for d in ds)
            oy = snap(y - max(hm, hrf) / 2.0 - hm / 2.0)
            cy = oy + hm / 2.0
            pa, pb = it['nets']
            if it['kind'] == 'direct':
                d = ds[0]
                g = next((g for g in gaps(pa, pb) if g[1] - g[0] >= d['wt'] + 8.6 + 2.0), None)
                if g is None:
                    raise ValueError('%s: MIM fits no leg gap between %s and %s' % (d['name'], pa, pb))
                wb = d['wt'] + 3.52
                plus_left = legs[pa][0] < legs[pb][0]
                cxg = (g[0] + g[1]) / 2.0
                ox = snap(cxg - wb / 2.0) if plus_left else snap(cxg + wb / 2.0)
                places = [(d, ox, plus_left, pa, pb)]
            else:
                da, db = ds
                ga, gb = gaps(pa, pb)[0], gaps(pb, pa)[0]
                places = []
                for d, net, g, other in ((da, pa, ga, pb), (db, pb, gb, pa)):
                    plus_left = legs[net][0] < legs[other][0]
                    ox = snap(g[0] + 3.0) if plus_left else snap(g[1] - 3.0)      # PLUS tab 2.5 left of the body (R0)
                    places.append((d, ox, plus_left, net, None))
            mids = []
            for d, ox, plus_left, net, other in places:
                gm_ = pcells.mim(d['lt'], d['wt'])
                o = 'R0' if plus_left else 'MY'
                tb = lambda k: xform_box(gm_['terms'][k][1], ox, oy, o)
                pl_, mi = tb('PLUS'), tb('MINUS')
                draw.append(('mim', (d, ox, oy, o)))
                leg = legs[net]
                s = (leg[0], cy - hrf / 2, pl_[2], cy + hrf / 2) if plus_left else (pl_[0], cy - hrf / 2, leg[1], cy + hrf / 2)
                draw.append(('rect', ('top-1', s)))
                lb = (leg[0], cy - hrf / 2, leg[1], cy + hrf / 2)
                draw.append(('rect', ('leg', lb)))
                draw.append(('via', ('via_leg', lb)))
                land(net, lb)
                if other is not None:              # direct: MINUS strap to the other leg
                    lo = legs[other]
                    s2 = (lo[0], cy - hrf / 2, mi[2], cy + hrf / 2) if not plus_left else (mi[0], cy - hrf / 2, lo[1], cy + hrf / 2)
                    draw.append(('rect', ('top-1', s2)))
                    lb2 = (lo[0], cy - hrf / 2, lo[1], cy + hrf / 2)
                    draw.append(('rect', ('leg', lb2)))
                    draw.append(('via', ('via_leg', lb2)))
                    land(other, lb2)
                    boxes.append(s2)
                else:
                    mids.append(mi)
                rb = xform_box((0.6, 0.5, d['wt'] + 2.9, 1.5), ox, oy, o)
                bx = (rb[0], rb[0] + 0.9) if plus_left else (rb[2] - 0.9, rb[2])
                draw.append(('stack', ('metal1', 'local6', (bx[0], rb[1], bx[1], rb[3]))))
                vx = vss_of((bx[0] + bx[1]) / 2.0)
                mb = (min(vx - 0.3, bx[0]), rb[1], max(vx + 0.3, bx[1]), rb[3])
                draw.append(('rect', ('local6', mb)))
                draw.append(('via', ('via_top-2', (vx - 0.1, rb[1], vx + 0.1, rb[3]))))
                bb = gm_['footprint']
                boxes += [s, tuple(xform_box(bb, ox, oy, o)), mb]
            if mids:
                a_, b_ = sorted(mids, key=lambda q: q[0])
                st = (a_[0], cy - hrf / 2, b_[2], cy + hrf / 2)
                draw.append(('rect', ('top-1', st)))
                boxes.append(st)
                it['mid_box'] = st
            y_next = min(y_next, snap(oy - (max(hm, hrf) - hm) / 2.0 - params.get('fixed_caps.row_gap')))
        y = y_next
    return {'rows': [[[d['name'] for d in it['devs']] for it in r] for r in rows], 'draw': draw,
            'boxes': [tuple(snap(v) for v in b) for b in boxes], 'ports': {k: tuple(snap(v) for v in b) for k, b in ports.items()},
            'y_next': y, 'mid': {it['mid']: it.get('mid_box') for it in items if it['kind'] == 'pair'}}


def cross_row_draw(c, plan):
    """Draw a cross_row_plan into flat cell c (MOM units through blocks.capunit, MIM pcells)."""
    from .blocks.capunit import cap_unit

    class _K(object):                                      # cap_unit needs rules / top only
        rules = c.rules
        top = 'FIX'
    for op, a in plan['draw']:
        if op == 'mom':
            d, geo, nets, ox, oy, orient = a
            u = cap_unit(_K, 'mom', dict(geo, name=d['name']), nets)
            u.name = 'FIXCAP_%s_%s' % (d['name'], u.name)
            c.inst(d['name'], u, ox, oy, orient)
        elif op == 'mim':
            d, ox, oy, o = a
            c.pcell(d['name'], pcells.cell('cap'), mim_params(d), ox, oy, o)
        elif op == 'rect':
            c.rect(a[0], tuple(snap(v) for v in a[1]))
        elif op == 'stack':
            c.stack(a[0], a[1], tuple(snap(v) for v in a[2]))
        elif op == 'via':
            c.via(a[0], tuple(snap(v) for v in a[1]))
