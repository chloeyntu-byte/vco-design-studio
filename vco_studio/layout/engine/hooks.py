"""Hooks of the template v2: registered plug-ins for connections whose geometry the four router strategies do not
express (a current sheet around a source row, the tap link on the transformer axis, the tail-coil leads ...).

    "hooks": [{"hook": "src_row.tail_link", "gm": "GM", "row": "MB"}, ...]

A hook is ``fn(eng, spec)``; it runs at its ``stage`` (``after_place`` | ``before_route`` | ``after_route`` (default) |
``after_shield``), reads every dimension from the registry (its parameters are declared here, ``route.*`` /
``assembly.*`` paths) or from block Ports / dims, draws with nets (``Cell.rect(net=)``) and records what it did in
``report.engine.hooks``. No hook hard-codes a net name: nets come from the schematic (Port nets, device nodes).
"""
from .. import params
from ..gm import columns
from ..pcells import snap

REGISTRY = {}
STAGES = ('after_place', 'before_route', 'after_route', 'after_shield')


def hook(name, stage='after_route', doc=''):
    def deco(fn):
        REGISTRY[name] = {'fn': fn, 'stage': stage, 'doc': doc or (fn.__doc__ or '').strip().split('\n')[0]}
        return fn
    return deco


def run(eng, stage):
    for h in eng.T.get('hooks') or []:
        spec = {'hook': h} if isinstance(h, str) else dict(h)
        reg = REGISTRY[spec['hook']]
        if spec.get('stage', reg['stage']) != stage:
            continue
        if not eng.when(spec.get('when')):
            continue
        rec = reg['fn'](eng, spec) or {}
        eng.report['hooks'].append(dict({'hook': spec['hook'], 'stage': stage}, **rec))


def _devs(eng):
    return {d['name']: d for d in eng.phys['cells'][eng.phys['top']]['devices']}


def _row_ports(eng, name):
    """Ports of a flat SourceRow (already in parent coordinates: built at its solved x0 / y0)."""
    p = eng.placed[name]
    c = p.block.build.__self__ if False else None
    fp = type(p.block)(p.block.inst, **p.block.opts).estimate(eng.phys)
    return {k: v.rect for k, v in fp.ports.items()}, fp.dims['box']


def _d_bus_under(top, db, sb, net):
    """Source row D bus: M5 doubled in height over the S bus (M6 above the D bus is the row's S sheet), M3 / M4 under
    it; via arrays only below the row's D riser stacks (as floorplan._d_bus_under)."""
    for lay in ('metal3', 'metal4', 'metal5'):
        top.rect(lay, (db[0], sb[1], db[2], db[3]), net=net)
    vb_ = (db[0] + 0.1, sb[1], db[2] - 0.1, db[1] - 0.2)
    top.via('via3', vb_)
    top.via('via4', vb_)


params.declare('route.S.tail_strap_gap', 1.5, lo=1.0, hi=20.0, cat=('R', 'DRC'),
               doc='tail link: M5 straps this far outside the pair / source row (clear of their bulk / source stacks)')
params.declare('route.S.tail_strap_overhang', 2.5, lo=0.5, hi=20.0, cat=('R',),
               doc='tail link: horizontal M5 straps reach this far beyond the vertical straps')


@hook('src_row.tail_link', doc='pair source bus -> source row D bus below the pair: two M5 straps around both')
def tail_link(eng, spec):
    """Tail current (class_b tail): pair source bus (M5) -> two vertical M5 straps outside the pair and the row ->
    the row's D bus (M5, doubled over its S bus). Widths: route.S.tail_strap_width, route.S.tail_strap_gap /
    _overhang."""
    from .. import chan
    if chan.row_channel(eng, spec['row']):         # channel wiring of the row's device frame (wiring.STRATEGIES)
        return chan.tail_link(eng, spec, *_row_ports(eng, spec['row']))
    top = eng.top
    g = eng.placed[spec['gm']]
    ports, box = _row_ports(eng, spec['row'])
    db, sb = ports['D'], ports['S']
    gv = g.view()
    net = g.dims['src']
    yb = g.t.y + g.dims['y_bus']
    hw = g.dims['width'] / 2.0
    xe = max(hw, -db[0], db[2]) + params.get('route.S.tail_strap_gap')
    ov = params.get('route.S.tail_strap_overhang')
    top.rect('metal5', (-xe - ov, yb - 1.0, xe + ov, yb + 1.0), net=net)
    top.rect('metal5', (-xe - ov, db[1], xe + ov, db[3]), net=net)
    ts = params.get('assembly.tail_strap_width') - 0.5
    for x in (-xe, xe):
        top.rect('metal5', (x - 0.5 if x > 0 else x - ts, db[1], x + ts if x > 0 else x + 0.5, yb + 1.0), net=net)
    top.rect('metal5', (-xe - ts, db[1], xe + ts, db[3]), net=net)
    _d_bus_under(top, db, sb, net)
    _ = gv
    return {'net': net, 'strap_x': [round(-xe, 3), round(xe, 3)]}


params.declare('route.SP.side_strap_height', 4.0, lo=1.0, hi=12.0, cat=('R',),
               doc='head link: M5 strap pair source bus -> side source row D bus (height)')
params.declare('route.SP.sheet_gap', 1.6, lo=1.5, hi=10.0, cat=('DRC',), doc='head link: sheet end to the row S plates (Mx.S.4)')


@hook('src_row.head_link', doc='pair source bus -> side source row D bus: M5 strap + sheet stripes; bulk -> row S')
def head_link(eng, spec):
    """Head current (class_b cmos): the pair (GM_P) source bus -> the side source row (MBP) D bus on M5: a 4 um strap
    on the bus height, an M5 sheet in stripes (route.SP.sheet_stripe, Mx.W.3) from the pair's source plate to the row,
    rungs at both ends, the row's D bus doubled on M5 over its S bus; the pair bulk (M6 bus) -> the row S bus (VDD).
    The row may sit right or left of the pair (round 2: the head source split over both sides, one hook per row)."""
    from .. import chan
    if chan.row_channel(eng, spec['row']):         # channel wiring of the row's device frame (wiring.STRATEGIES)
        return chan.head_link(eng, spec, *_row_ports(eng, spec['row']))
    top = eng.top
    g = eng.placed[spec['gm']]
    ports, box = _row_ports(eng, spec['row'])
    db, sb = ports['D'], ports['S']
    net = g.dims['src']
    n = g.dims
    yb = g.t.y + n['y_bus']
    right = (box[0] + box[2]) / 2.0 > g.t.x
    sg = 1.0 if right else -1.0
    x0_ = g.t.x + sg * (n['width'] / 2.0 - 1.0)              # inside the pair's source bus
    xd_ = db[0] + 1.0 if right else db[2] - 1.0              # onto the row's D bus
    xs_ = sb[0] + 1.0 if right else sb[2] - 1.0              # onto the row's S bus
    lo_hi = lambda a, b: (min(a, b), max(a, b))
    hs = params.get('route.SP.side_strap_height') / 2.0
    xa, xb = lo_hi(x0_, xd_)
    top.rect('metal5', (xa, yb - hs, xb, yb + hs), net=net)
    xr_ = box[0] - params.get('route.SP.sheet_gap') if right else box[2] + params.get('route.SP.sheet_gap')
    ytop_ = g.t.y + n['splate'][3] if n.get('splate') else yb + 2.0
    stripes = 0
    if abs(xr_ - x0_) > 6.0:
        xa, xb = lo_hi(x0_, xr_)
        for ya_, yb_ in columns(yb - 2.0, ytop_, maxw=params.get('assembly.head_sheet_stripe'), gap=1.5):
            top.rect('metal5', (xa, ya_, xb, yb_), net=net)
            stripes += 1
        for xa_ in (x0_ + sg * 1.5, xr_ - sg * 2.0):
            ra, rb = lo_hi(xa_, xa_ + sg * 2.0)
            top.rect('metal5', (ra, yb - 2.0, rb, ytop_), net=net)
    _d_bus_under(top, db, sb, net)
    # bulk (M6 bus) -> row S bus
    bulk = n['bulk']
    if spec.get('bulk', True) and bulk != net:
        xa, xb = lo_hi(x0_, xs_)
        top.rect('metal6', (xa, yb - 1.0, xb, yb + 1.0), net=bulk)
        xc = sb[0] if right else sb[2] - 1.1
        top.rect('metal6', (xc, min(sb[1], yb - 1.0), xc + 1.1, max(sb[3], yb + 1.0)), net=bulk)
    return {'net': net, 'stripes': stripes, 'bulk': bulk, 'side': 'right' if right else 'left'}


def _tail_shielded(eng, spec):
    from ..inductor import flux_shielded
    return flux_shielded(eng.placed[spec['coil']].dims.get('flux'))


def tail_shield_landings(eng):
    """Reserve bottom-ring space before the main shield places its substrate taps."""
    from . import frame

    ring = eng.anchors['ring']
    for spec in eng.T.get('hooks') or []:
        if not isinstance(spec, dict) or spec['hook'] != 'tail.shield' or not eng.when(spec.get('when')):
            continue
        if not _tail_shielded(eng, spec):
            continue
        _, (_, _, landing), _ = frame.tail_strap(eng, eng.placed[spec['coil']], ring)
        yield landing


@hook('tail.shield', stage='after_shield', doc='tail coil PGS cell (rotated like the coil), M2 strap away from its leads to the ring')
def tail_shield(eng, spec):
    """Shield of a tail coil (Flux PGS of IND_TAIL, its own cell SHIELD_TAIL[_R]) with the M2 strap along the coil
    axis away from its lead opening to the ring landing strip on that side (engine/frame.tail_strap, round 2 rule 2).
    Placed with the coil's transform."""
    from .. import blocks
    from . import frame
    p = eng.placed[spec['coil']]
    if not _tail_shielded(eng, spec):
        # magnetic port revision 2: a tail coil with neither PGS nor a ground ring gets no shield cell and no strap
        return {'coil': spec['coil'], 'pgs_strap': None, 'shield': False}
    ring = eng.anchors['ring']
    left = p.t.orient == 'R0'
    rects, stack, how = frame.tail_strap(eng, p, ring)
    inv = p.t.inverse()
    strap = ([(l, tuple(inv.box(tuple(b)))) for l, b in rects], (stack[0], stack[1], tuple(inv.box(tuple(stack[2])))))
    name = spec.get('inst', 'SHIELD_TAIL' if left else 'SHIELD_TAIL_R')
    sc = blocks.Shield(name, kind='tail', flux=p.dims['flux'], direction=p.block.opts.get('direction', 'in'),
                       strap_to_x=0.0, strap=strap).build(eng.ctx)
    eng.top.inst('SHIELD_TAIL_%s' % ('L' if left else 'R'), sc, p.t.x, p.t.y, p.t.orient)
    eng.router.stackboxes.append((stack[0], stack[1], tuple(stack[2])))
    return {'coil': spec['coil'], 'pgs_strap': how}


@hook('tail.report', stage='after_route', doc='tail coil report + plan checks T2 (clearance) / T3 (coupling estimate)')
def tail_report(eng, spec):
    """Coupling estimate (filament Neumann, tail.coupling) and checks.placement_aux (T2 coil clearance, T3 |k|) of every
    tail coil, the legacy report keys (ctx.report['tail'])."""
    from .. import checks, tail as _tail
    legs = eng.anchors['legs']
    tank = next(p for p in eng.placed.values() if p.gen == 'magnetic' and p.block.opts.get('kind') == 'inductor')
    out = []
    leg_bot = min(v['box'][1] for v in eng.router.legs.values()) if eng.router and eng.router.legs else legs['lead_bot']
    for name in spec['coils']:
        p = eng.placed[name]
        Et = p.dims['body_extent']
        w = float(p.block.opts['request']['width'])
        x_c, cy = p.t.x, p.t.y
        side = 'L' if p.t.orient == 'R0' else 'R'
        r_tank = tank.dims['body_extent'] - legs['w'] / 2.0
        k = _tail.coupling(r_tank, legs['w'], legs['xi'] + legs['w'] / 2.0, leg_bot, (x_c, cy), Et - w / 2.0, w)
        t = {'side': side, 'instance': p.inst.name, 'center': (x_c, cy), 'Et': Et, 'coupling': k,
             'aux_name': spec.get('aux_instance'), 'flux': (p.dims.get('flux') or {}).get('request'),
             'dist_leg_um': round((-legs['xo'] - (x_c + Et)) if side == 'L' else ((x_c - Et) - legs['xo']), 2),
             'dist_tank_body_um': round(-(cy + Et) - tank.dims['body_extent'], 1), 'direction': p.block.opts.get('direction'),
             'n_net': p.inst.nets.get('N')}
        t.update((eng.ctx.report.get('tail_sizing') or {}).get(name, {}))
        out.append(t)
    chk = eng.ctx.report.get('checks') or {}
    lb = (('L', (-legs['xo'], leg_bot, -legs['xi'], legs['lead_top'])), ('R', (legs['xi'], leg_bot, legs['xo'], legs['lead_top'])))
    checks.placement_aux(eng.ctx, eng.top, out, list(lb), chk)
    eng.ctx.report['tail'] = [{k_: v for k_, v in t.items() if k_ not in ('Et', 'aux_name')} for t in out]
    return {'coils': spec['coils'], 'k': [t['coupling'] for t in out]}


params.declare('route.TAP.res_gap', 3.5, lo=1.0, hi=50.0, cat=('R', 'area'), doc='tap link res: lower tap pin bottom to the tap resistor centre line')
params.declare('route.TAP.tie_width', 1.0, lo=0.4, hi=10.0, cat=('R',), doc='tap link tie: M5 line on the axis between the two taps')
params.declare('route.TAP.far_width', 0.5, lo=0.2, hi=10.0, cat=('R',), doc='tap link res: M5 line from the far tap down the axis')


@hook('xfmr.tap_link', doc='transformer centre taps on the axis: tie (one net) or the tap resistor (RREJ) between them')
def tap_link(eng, spec):
    """Taps of both windings on the transformer axis (under the windings' own tap traces: the differential flux picked up
    by an on-axis link is zero). ``kind: tie``: M7 over both tap pins, M5..M7 stacks, one M5 line (route.TAP.tie_width).
    ``kind: res``: the tap resistor (top-level device ``res``) centred route.TAP.res_gap below the lower tap, its near end
    to the lower tap (M1..M7 pad + M7), its far end to the upper tap (M1..M5 pad, M5 line route.TAP.far_width up the
    axis, M5..M7 stack on that tap). Nets come from the black box ports / the resistor nodes."""
    from ..ctx import draw_tap_resistor_rows
    top = eng.top
    mag = eng.placed[spec['of']]
    v = mag.view()
    pins = {f: v['port'][f] for f in ('PCT', 'SCT')}
    nets = {f: mag.inst.nets.get(f, f) for f in pins}
    for f, b in pins.items():
        top.rect('top-2', b, net=nets[f])
    if spec.get('kind', 'tie') == 'tie':
        a, b = pins['PCT'], pins['SCT']
        lo, hi = (a, b) if a[1] < b[1] else (b, a)
        net = nets['PCT']
        for pb in (lo, hi):
            top.stack('metal5', 'top-2', (pb[0] + 1.0, pb[1] + 0.5, pb[2] - 1.0, pb[3] - 0.5), net=net)
        h = params.get('route.TAP.tie_width') / 2.0
        cx = [(b_[0] + b_[2]) / 2.0 for b_ in (lo, hi)]
        if all(abs(x) < 1e-6 for x in cx):
            top.rect('metal5', (-h, lo[1] + 0.5, h, hi[3] - 0.5), net=net)
            return {'kind': 'tie', 'net': net}
        # contract §27: a structure whose taps leave off the axis (e.g. after a structure switch): from each tap stack
        # an M5 line into the coil to its centre line (y = 0, under the windings), joined there along it
        ys = []
        for b_, x in zip((lo, hi), cx):
            yc = (b_[1] + b_[3]) / 2.0
            top.rect('metal5', (snap(x - h), min(yc, 0.0) - h, snap(x + h), max(yc, 0.0) + h), net=net)
            ys.append(yc)
        top.rect('metal5', (snap(min(cx) - h), -h, snap(max(cx) + h), h), net=net)
        eng.ctx.report['tap_link'] = {'kind': 'tie', 'route': 'off_axis', 'taps_x': [round(x, 4) for x in cx]}
        return {'kind': 'tie', 'net': net, 'route': 'off_axis'}
    r = _devs(eng)[spec['res']]
    lowf = 'PCT' if pins['PCT'][1] < 0 else 'SCT'
    highf = 'SCT' if lowf == 'PCT' else 'PCT'
    lb, hb = pins[lowf], pins[highf]
    rl = r['l']
    y_r = snap(lb[1] - params.get('route.TAP.res_gap'))
    x0 = snap(-(rl + 0.68) / 2.0)
    draw_tap_resistor_rows(top, r, x0, y_r)
    ends = {'MINUS': (x0 - 0.65, x0 + 0.12), 'PLUS': (x0 + rl + 0.56, x0 + rl + 1.2)}
    if r['m'] > 1:
        # Keep the via stacks clear of the coaxial M5 route when the poly body is short.
        ends['MINUS'] = (min(-3.5, ends['MINUS'][0]), ends['MINUS'][1])
        ends['PLUS'] = (ends['PLUS'][0], max(3.5, ends['PLUS'][1]))
    loc_end = 'PLUS' if r['nodes']['p'] == nets[lowf] else 'MINUS'
    far_end = 'MINUS' if loc_end == 'PLUS' else 'PLUS'
    for e, (a, b) in ends.items():
        top.rect('metal1', (a, y_r - 0.3, b, y_r + 0.3))
    la, lb_ = ends[loc_end]
    pad = (lb_ - 0.6, y_r - 0.3, lb_, y_r + 0.3) if loc_end == 'PLUS' else (la, y_r - 0.3, la + 0.6, y_r + 0.3)
    top.stack('metal1', 'top-2', pad)
    top.rect('top-2', (min(pad[0], 1.0), y_r - 0.3, max(pad[2], 4.0) if loc_end == 'PLUS' else max(pad[2], -1.0), lb[1] + 1.0),
             net=nets[lowf])
    top.stack('metal5', 'top-2', (hb[0] + 1.0, hb[1] + 0.5, hb[2] - 1.0, hb[3] - 0.5), net=nets[highf])
    fa, fb = ends[far_end]
    fpad = (fa, y_r - 0.3, fa + 0.6, y_r + 0.3) if far_end == 'MINUS' else (fb - 0.6, y_r - 0.3, fb, y_r + 0.3)
    top.stack('metal1', 'metal5', fpad)
    h = params.get('route.TAP.far_width') / 2.0
    top.rect('metal5', (-h, y_r - 0.2, h, hb[3] - 0.5), net=nets[highf])
    top.rect('metal5', (min(fpad[0], -h), y_r - 0.3, max(fpad[2], h), y_r + 0.3), net=nets[highf])
    rep = {}
    # contract §27: taps that leave off the axis (a structure switch): each joined along its own pin band -- the near
    # tap by the M7 lead's top (y within the pin's bottom micron), the far tap by M5 at the pin centre from the axis line
    xl, xh = (lb[0] + lb[2]) / 2.0, (hb[0] + hb[2]) / 2.0
    if abs(xl) > 1e-6:
        x_lo, x_hi = (min(pad[0], 1.0), max(pad[2], 4.0)) if loc_end == 'PLUS' else (min(pad[0], -4.0), max(pad[2], -1.0))
        top.rect('top-2', (min(lb[0], x_lo), lb[1], max(lb[2], x_hi), lb[1] + 1.0), net=nets[lowf])
        rep['near_x'] = round(xl, 4)
    if abs(xh) > 1e-6:
        yc = (hb[1] + hb[3]) / 2.0
        top.rect('metal5', (snap(min(xh, 0.0) - h), snap(yc - h), snap(max(xh, 0.0) + h), snap(yc + h)), net=nets[highf])
        rep['far_x'] = round(xh, 4)
    eng.ctx.report['tap_link'] = dict({'kind': 'res', 'device': r['name'], 'near_tap': lowf, 'far_tap': highf,
                                       'far_lead_um': round(hb[3] - y_r, 1)}, **({'route': 'off_axis', **rep} if rep else {}))
    return {'kind': 'res', 'device': r['name']}
