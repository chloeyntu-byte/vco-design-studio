"""Tail inductor (IND_TAIL, LVS black box), its PGS cell, the BIAS cell and the estimates behind
the tail placement (Hegazi 2f tail resonance).

* IND_TAIL: Flux ``octagonal_inductor`` (single-ended, ports L1/L2), rotated so its leads point
  towards the symmetry axis ("in", default for a left-side coil: (x, y) -> (-y, x)); pins P (L1, upper
  lead, net S) and N (L2, lower lead, BIAS or VSS). A right-side coil is the same cell placed MY.
* <TOP>_SHIELD_TAIL: the coil's own PGS (same rotation), hub -> M2 strap -> AP ground ring
  (layout-only, flattened by Calibre like <TOP>_SHIELD).
* BIAS: current source MB (pcell row, D bus M5 / S bus M6 / G bus M4) above the 10 pF MIM CB.
  Ports: OUT (M8 strap left of CB, CB.PLUS + MB.D), VDC (M4 gate bus), VSS or VDD (M8 strap over the
  CB MINUS frame = CB.MINUS + CB.BULK + MB.S).
* tail_diameter(): inner diameter of a 1-turn octagon for the graph's LT (Mohan current-sheet
  formula; leads excluded) -- an estimate until the EMX/modelpack loop sizes the coil.
* coupling(): filament (Neumann) mutual inductance between the tank winding (differential loop
  through the legs) and the tail loop; used to compare tail placements.
"""
import math

from . import gm, inductor, passive, pcells
from .ctx import mim_params
from .pcells import snap
from . import params

params.module('tail', 'Tail inductor (IND_TAIL, Hegazi): Flux octagonal coil beside the left leg, leads pointing in; placement rules.')
params.module('bias', 'BIAS cell (Hegazi current source): MB row above CB, OUT strap (M8) left, supply straps (M8) right.')
_D = params.declare
_D('tail.lead_gap', 4.0, lo=1.0, hi=100.0, alias='tail.lead_gap', cat=('R', 'C'), doc='leg ends to the S lead top (S lead runs in right under the legs)')
_D('tail.x_clear', 4.0, lo=1.0, hi=100.0, alias='tail.x_clear', cat=('R', 'area'), doc='N pin end to the leftmost bank metal (bit buses)')
_D('tail.bias_gap', 15.0, lo=2.0, hi=200.0, alias='tail.bias_gap', cat=('area', 'R'), doc='tail coil body to the BIAS cell below it')
_D('tail.l_scale', 1.0, unit='-', lo=0.5, hi=2.0, alias='tail.l_scale', cat=('area',), doc='EMX correction of the Mohan sizing (inner_diameter auto); templates set 1.2')
_D('tail.min_clear', 10.0, lo=5.0, hi=200.0, alias='tail.min_clear', cat=('C',), doc='T2: coil body to legs / pair / banks')
_D('tail.k_max', 0.02, unit='-', lo=0.0, hi=0.2, alias='tail.k_max', cat=('C',), doc='T3: |k| tank differential to tail (filament estimate)')
_D('tail.k_cm_max', 0.05, unit='-', lo=0.0, hi=0.5, alias='tail.k_cm_max', cat=('C',), doc='T3: |k| tank common mode to tail')
_D('tail.coil_width', 6.0, lo=2.0, hi=12.0, alias='tail.inductor.width', cat=('R', 'area'), doc='tail coil winding width = S lead / N drop width (M9)')
_D('tail.inner_diameter', 'auto', lo=20.0, hi=400.0, alias='tail.inductor.inner_diameter', cat=('area', 'C'),
   auto='Mohan current-sheet D for graph LT x tail.l_scale (1 turn, leads excluded)', doc='tail coil inner diameter')
_D('tail.turns', 1, unit='turns', lo=1, hi=8, alias='tail.inductor.turns', cat=('area', 'R'),
   auto='most turns (<= tail.n_max) whose coil reaches the graph LT x tail.l_scale at an inner diameter >= tail.d_min '
        '(at d_min: within tail.l_tol of LT); round 2 (user item 7): area first, Q not optimised',
   doc='tail coil turns (Flux octagonal_inductor)')
_D('tail.n_max', 4, unit='turns', lo=1, hi=8, cat=('area',), doc='turns auto: largest turn count tried')
_D('tail.d_min', 30.0, lo=30.0, hi=400.0, cat=('area',), doc='turns auto: smallest inner diameter (Flux octagonal_inductor minimum 30 um)')
_D('tail.l_tol', 0.1, unit='-', lo=0.0, hi=0.5, cat=('area',),
   doc='turns auto: a turn count whose L at d_min exceeds LT by at most this fraction is taken at d_min')
_D('tail.terminal_gap', 10.0, lo=2.0, hi=100.0, alias='tail.inductor.terminal_gap', cat=('area',),
   auto='largest of 10 / 8 / 6 / 5 / 4 um Flux accepts for the coil (multi-turn: the terminal slot must fit the inner turn)',
   doc='tail coil lead gap (Flux terminal_gap)')
_D('tail.aux_bar_gap', 1.5, lo=0.5, hi=20.0, cat=('area', 'DRC'), doc='CT_AUX bottom to the M8 aux bar under it (its N rail to the left ring side; round 2)')
_D('tail.aux_bar_width', 3.0, lo=1.0, hi=12.0, cat=('R',), doc='M8 aux bar under CT_AUX (single-ended bank RF return)')
_D('tail.n_gap', 3.0, lo=1.0, hi=50.0, cat=('area', 'C'), doc='leads up, N = VSS: coil body to the N drop beside it (M9 to the bottom ring)')
_D('bias.coil_gap', 20.0, lo=2.0, hi=200.0, alias='bias_gap', cat=('area', 'R'), doc='Hegazi top: tank coil top to the BIAS cell above it')
_D('bias.out_strap_width', 6.0, lo=2.0, hi=12.0, cat=('R',), doc='OUT strap (M8, tail current) left of the CB PLUS tab')
_D('bias.supply_strip_gap', 1.5, lo=1.5, hi=10.0, cat=('DRC',), doc='second supply strip outside the one over the MINUS frame (M8.S.3)')
_D('bias.supply_strip_width', 3.5, lo=1.0, hi=12.0, cat=('R',), doc='second supply strip width (tail-current return)')
_D('bias.row_gap', 1.5, lo=1.5, hi=20.0, cat=('area', 'DRC'), doc='CB body to the MB row S bus (M5/M6 never over the CTM)')

MU0 = 4e-7 * math.pi

ROT = {   # lead direction of a LEFT-side coil -> point transform of the Flux geometry (leads at -y)
    'in': lambda x, y: (-y, x),       # leads point +x (towards the axis)
    'up': lambda x, y: (-x, -y),      # leads point +y (turned 180 deg: L1 left, L2 right; round 2 Hegazi, coil below CT_AUX)
    'down': lambda x, y: (x, y),      # leads point -y (Flux native)
}


def mohan_l(d_in, w, n=1, s=2.0):
    """Octagonal spiral inductance (H), Mohan current-sheet: c1=1.07, c2=2.29, c3=0, c4=0.19."""
    d_out = d_in + 2 * (n * w + (n - 1) * s)
    d_avg = (d_in + d_out) / 2.0 * 1e-6
    rho = (d_out - d_in) / float(d_out + d_in)
    return MU0 * n * n * d_avg * 1.07 / 2.0 * (math.log(2.29 / rho) + 0.19 * rho * rho)


def tail_diameter(l_h, w, n=1, s=2.0, lo=20.0, hi=400.0):
    """Inner diameter (um, 1 um grid) giving l_h with mohan_l (monotonic in d_in)."""
    for _ in range(60):
        mid = (lo + hi) / 2.0
        if mohan_l(mid, w, n, s) < l_h:
            lo = mid
        else:
            hi = mid
    return float(round((lo + hi) / 2.0))


def size_coil(l_h, w, s, turns=1, l_scale=1.0, d_min=30.0, tol=0.1, n_max=4, inner_diameter='auto'):
    """(turns, inner diameter um, L estimate H) of the tail coil for the graph inductance l_h (round 2, user item 7:
    multi-turn to save area, Q not optimised). turns 'auto': from n_max down, the first turn count whose Mohan
    diameter for l_h x l_scale is >= d_min; or whose L at d_min (Mohan / l_scale) is at most l_h (1 + tol) -> taken at
    d_min. L estimate = Mohan / l_scale (the EMX-equivalent L). EMX/Mohan measured 0.83 (1 turn, D 73..130) and 0.82 -
    0.85 (2 / 3 turns, D 30..37; docs/LAYOUT.md "Layout rules (round 2)")."""
    target = l_h * l_scale
    if turns == 'auto':
        n_sel = None
        for n in range(int(n_max), 0, -1):
            d = tail_diameter(target, w, n, s, lo=1.0)
            if d >= d_min:
                n_sel, d_sel = n, d
                break
            if mohan_l(d_min, w, n, s) <= target * (1.0 + tol):
                n_sel, d_sel = n, d_min
                break
        if n_sel is None:
            n_sel, d_sel = 1, max(tail_diameter(target, w, 1, s), d_min)
    else:
        n_sel = int(turns)
        d_sel = tail_diameter(target, w, n_sel, s) if inner_diameter == 'auto' else float(inner_diameter)
    if inner_diameter != 'auto':
        d_sel = float(inner_diameter)
    return n_sel, float(d_sel), mohan_l(d_sel, w, n_sel, s) / l_scale


def graph_inductance(phys, suffix):
    """Sum of the ideal 'ind' instances of a packaged subcircuit (e.g. IND_TAIL -> LT), H."""
    for s in phys['packaged'].get('subcircuits', []):
        if s['name'] == suffix:
            return sum(float(i['parameters']['l']) for i in s['instances'] if i['role'] == 'ind')
    return None


# ---------------------------------------------------------------- cells

def _tx(pts, f):
    return [f(float(x), float(y)) for x, y in pts]


def _box(pts):
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


def ind_tail_cell(ctx, name, flux, port_map, direction='in'):
    """Winding + pins, rotated so the leads point `direction` (for a left-side coil). NetShort black box as
    ``inductor.ind_cell``: winding polygons of unknown net, pin access windows of their port nets."""
    f = ROT[direction]
    from . import magcheck
    c = ctx.new(name)
    g = flux['geometry']
    c.notes['connectivity'] = magcheck.require(flux, name)   # unrotated Flux frame (rotation keeps connectivity)
    polys, vias = inductor.winding_parts(g)
    for poly in polys:
        pts = c.poly(poly['layer'], [(snap(x), snap(y)) for x, y in _tx(poly['points'], f)])
        c.blackbox(poly['layer'], pts)
    for v in vias:
        x, y = f(*v['origin'])
        rows, cols = (v['columns'], v['rows']) if direction == 'in' else (v['rows'], v['columns'])
        c.vias.append((v['via_def'], snap(x), snap(y), rows, cols, v['cut_spacing'][0]))
    ports = {}
    for port in g['ports']:
        b = _box(_tx(port['bbox'], f))
        ports[port['name']] = (port['layer'], b)
        if port['name'] in port_map:
            c.pin(port_map[port['name']], port['layer'], b)
            c.pin_access(port['layer'], b, port_map[port['name']])
    c.notes.update(body_extent=g['metrics']['body_extent'], ports=ports, direction=direction)
    return c


def tail_shield_cell(ctx, name, flux, direction, strap_to_x, strap=None, pgs=True):
    """PGS of the tail coil (rotated like the coil) + hub -> M2 strap to x = strap_to_x (local) -> AP; ``strap``
    (engine/frame.tail_strap, local coordinates) replaces the v1 strap. ``pgs`` False (no PGS and no ring,
    inductor.shielded): an empty cell."""
    f = ROT[direction]
    c = ctx.new(name)
    if not pgs:
        return c
    for poly in flux['geometry']['polygons']:
        if poly.get('part') == 'pgs':
            c.poly(poly['layer'], [(snap(x), snap(y)) for x, y in _tx(poly['points'], f)])
    c.stack('M1', 'M2', (-1.0, -1.0, 1.0, 1.0))
    if strap is not None:
        from .inductor import _draw_strap
        _draw_strap(c, strap)
    else:
        c.rect('M2', (min(0.5, strap_to_x), -0.5, max(-0.5, strap_to_x), 0.5))
        c.stack('M2', 'AP', (strap_to_x - 4.5, -4.5, strap_to_x + 4.5, 4.5))
    c.tag_net('VSS')                     # PGS + strap: all VSS (NetShort registry)
    return c


def cb_geom(cb, sup):
    """The BIAS filter capacitor CB in the BIAS cell frame (origin = lower-left of the CB body): MIM (PLUS tab left,
    MINUS frame right) or MOM through blocks.capunit (round 2, MOM default): the unit turned a quarter (R90) so its PLUS
    pad faces left (OUT strap) and its MINUS pad right (supply strap), shield tied to MINUS (= supply)."""
    if cb.get('cap') == 'mom':
        from .blocks.capunit import cap_unit_footprint
        from .geom import xform_box
        geo = {k: cb[k] for k in ('nv', 'nh', 'w', 's', 'stm', 'spm')}
        nets = {'PLUS': cb['nodes']['p'], 'MINUS': cb['nodes']['n'], 'BULK': cb['nodes'].get('b', sup)}
        w, h, terms = cap_unit_footprint('mom', geo, nets)
        ox, oy = snap(h), 0.0
        T = lambda b: tuple(snap(v) for v in xform_box(b, ox, oy, 'R90'))
        pp, mp = T(terms['PLUS'][1]), T(terms['MINUS'][1])
        return {'kind': 'mom', 'geo': geo, 'nets': nets, 'origin': (ox, oy), 'orient': 'R90', 'h': snap(w), 'pp': pp, 'mp': mp,
                'mx': mp[0], 'bbox': (0.0, 0.0, snap(h), snap(w)), 'cb_box': (0.0, 0.0, snap(h), snap(w))}
    g = pcells.mim(cb['lt'], cb['wt'])
    h = g['shapes']['nw'][0][1][3]
    return {'kind': 'mim', 'h': h, 'mx': cb['wt'] + 4.36, 'bbox': g['bbox'], 'cb_box': (-2.5, 0.0, cb['wt'] + 6.02, h)}


def row_drop(name):
    """Device origin of a source row above the bottom of its S bus: 2.77 + 2 bus_gap + 2 bus_width (7.97 um with the
    defaults; a wider bus, e.g. the round-2 BIAS row 4 um, moves the row up instead of onto the CB)."""
    return 2.77 + 2 * params.get('src_row.bus_gap', name) + 2 * params.get('src_row.bus_width', name)


def bias_cell(ctx, phys):
    """MB row above CB. Local x = 0 left edge of the CB body (R0, PLUS tab left), y = 0 CB bottom."""
    mb = next(d for d in phys['devices'] if d['kind'] in ('nmos', 'pmos'))
    cb = next(d for d in phys['devices'] if d['kind'] == 'cap')
    sup = mb['nodes']['s']
    if cb['nodes']['p'] != mb['nodes']['d'] or cb['nodes']['n'] != sup or cb['nodes'].get('b', sup) != sup or mb['nodes']['b'] != sup:
        raise ValueError('BIAS layout expects CB.PLUS = MB.D and CB.MINUS = CB.BULK = MB.S = MB.B')
    c = ctx.new(ctx.cellname('BIAS'))
    G = cb_geom(cb, sup)
    h = G['h']
    if G['kind'] == 'mom':
        from .blocks.capunit import cap_unit
        u = cap_unit(ctx, 'mom', dict(G['geo'], name=cb['name']), G['nets'])
        c.inst(cb['name'], u, G['origin'][0], G['origin'][1], G['orient'])
        c.stack('M7', 'M8', G['pp'])
        c.stack('M7', 'M8', G['mp'])
    else:
        c.pcell(cb['name'], pcells.cell('cap'), mim_params(cb), 0.0, 0.0, 'R0')
    # MB row: bottom (S bus) 1.5 um above the CB body; buses never run over the CTM (M5/M6 shield rule)
    y0 = snap(h + params.get('bias.row_gap') + row_drop(mb['name']))
    from .blocks.passive import SourceRow
    r = SourceRow(mb['name'], cell='BIAS', x0=0.0, y0=y0).place(ctx, c)
    yd = (r['ports']['D'][1][1], r['ports']['D'][1][3])
    ys = (r['ports']['S'][1][1], r['ports']['S'][1][3])
    xr_row = r['box'][2]
    # OUT: M8 strap left of the PLUS tab, stub to the tab, M5 D bus extended onto it
    xo = (-3.5 - params.get('bias.out_strap_width'), -3.5)                  # 6 um: tail current (OUT) on M8
    ty = h / 2.0
    c.rect('M8', (xo[0], 0.0, xo[1], yd[1]))
    if G['kind'] == 'mom':
        c.rect('M8', (xo[1] - 0.1, G['pp'][1], G['pp'][2], G['pp'][3]))       # strap onto the PLUS pad (VIA7 above)
    else:
        c.rect('M8', (xo[0], ty - 1.0, -0.84, ty + 1.0))
    c.rect('M5', (xo[0], yd[0], r['ports']['D'][1][0] + 1.0, yd[1]))
    c.stack('M5', 'M8', (xo[0], yd[0], xo[1], yd[1]))
    c.port('OUT', 'M8', (xo[0], 0.0, xo[1], yd[1]))
    # supply: BULK ring (right strip) -> M6 -> M8 strap over the MINUS frame; S bus -> same strap
    xs = (snap(G['mx']), snap(max(G['mx'] + 3.66, xr_row + 2.0)))
    # second supply strip 1.5 um outside (tail current return, rc-annot lessons): the strip over the MINUS frame stays
    # < 4.5 um wide because it faces the CB top plate 0.84 um away inside the pcell (M8.S.3 wide-metal spacing)
    xs2 = (snap(xs[1] + params.get('bias.supply_strip_gap')), snap(xs[1] + params.get('bias.supply_strip_gap') + params.get('bias.supply_strip_width')))
    if G['kind'] == 'mom':
        c.rect('M8', (G['mp'][0], G['mp'][1], xs[1], G['mp'][3]))             # MINUS pad (+ shield, tied) -> supply strap
    else:
        wt = cb['wt']
        rb = (wt + 2.1, 0.6, wt + 2.95, h - 0.6)
        c.stack('M1', 'M6', rb)
        c.rect('M6', (rb[0], rb[1], xs[1], rb[3]))
        c.stack('M6', 'M8', (xs[1] - 2.0, rb[1], xs[1], rb[3]))
    c.rect('M8', (xs[0], 0.0, xs[1], ys[1]))
    c.rect('M8', (xs2[0], 0.0, xs2[1], ys[1]))
    c.rect('M8', (xs[0], 0.0, xs2[1], 3.0))
    c.rect('M6', (r['ports']['S'][1][0], ys[0], xs[1], ys[1]))
    c.stack('M6', 'M8', (xs[1] - 2.0, ys[0], xs[1], ys[1]))
    # S bus .. ring bottoms (the row's M6 sheet) covered with M7 + M8 (via arrays over the whole sheet) and joined to the
    # supply strap on M8: the source current no longer runs along a 2 um M6 bus (hegazi VSS / VDD return was 4-4.5 ohm).
    # M8 bottom = S bus bottom = 1.5 um above the CB body (M8 wide-metal spacing)
    sheet = (r['ports']['S'][1][0], ys[0], snap(xr_row - 0.5), snap(y0 - 1.0))
    gm.plate_stack(c, "M6", "M8", sheet)
    c.rect('M8', (sheet[0], ys[0], xs2[1], ys[1]))
    c.port(sup, 'M8', (xs[0], 0.0, xs2[1], 3.0))
    gb = r['ports']['G'][1]
    c.port('VDC', 'M4', (gb[0], gb[1], gb[0] + 1.0, gb[3]))
    c.notes.update(height=r['box'][3], width=xs2[1] - xo[0], x_left=xo[0], x_right=xs2[1], supply=sup,
                   out_x=xo, sup_x=(xs[0], xs2[1]), sup_outer=xs2, g_bus=gb, cb_box=G['cb_box'], y_d=yd, y_s=ys)
    return c


# ---------------------------------------------------------------- coupling estimate

def octagon(cx, cy, r, n_side=8):
    """Closed octagon centreline (apothem r, flat sides on the axes)."""
    R = r / math.cos(math.pi / n_side)
    return [(cx + R * math.cos(math.pi / n_side * (2 * k + 1)), cy + R * math.sin(math.pi / n_side * (2 * k + 1)))
            for k in range(n_side)] + [(cx + R * math.cos(math.pi / n_side), cy + R * math.sin(math.pi / n_side))]


def tank_path(r, x_leg, y_leg_bot):
    """Differential loop of a 1-turn tank (centreline, apothem r): left leg up, octagon clockwise
    from the bottom-left, right leg down, closed through the pair at the leg bottom."""
    R = r / math.cos(math.pi / 8)
    deg = [247.5, 202.5, 157.5, 112.5, 67.5, 22.5, -22.5, -67.5]
    arc = [(R * math.cos(math.radians(d)), R * math.sin(math.radians(d))) for d in deg]
    return [(-x_leg, y_leg_bot), (-x_leg, -r)] + arc + [(x_leg, -r), (x_leg, y_leg_bot), (-x_leg, y_leg_bot)]


def neumann(path_a, path_b, seg=4.0):
    """Mutual inductance (H) of two filament paths in um (midpoint rule on ~seg um pieces)."""
    def pieces(path):
        out = []
        for (x1, y1), (x2, y2) in zip(path, path[1:]):
            L = math.hypot(x2 - x1, y2 - y1)
            n = max(1, int(L / seg))
            for k in range(n):
                t0, t1 = k / float(n), (k + 1) / float(n)
                ax, ay = x1 + (x2 - x1) * t0, y1 + (y2 - y1) * t0
                bx, by = x1 + (x2 - x1) * t1, y1 + (y2 - y1) * t1
                out.append(((ax + bx) / 2, (ay + by) / 2, bx - ax, by - ay))
        return out
    pa, pb = pieces(path_a), pieces(path_b)
    m = 0.0
    for xa, ya, dxa, dya in pa:
        for xb, yb, dxb, dyb in pb:
            d = math.hypot(xa - xb, ya - yb)
            m += (dxa * dxb + dya * dyb) / max(d, 1.0)
    return MU0 / (4 * math.pi) * m * 1e-6


def cm_paths(r, x_leg, y_leg_bot):
    """Common-mode (2f) half-paths of a 1-turn centre-tapped tank: CT (top) -> each leg bottom."""
    R = r / math.cos(math.pi / 8)
    pt = lambda d: (R * math.cos(math.radians(d)), R * math.sin(math.radians(d)))
    left = [(0.0, r)] + [pt(d) for d in (112.5, 157.5, 202.5, 247.5)] + [(-x_leg, -r), (-x_leg, y_leg_bot)]
    right = [(0.0, r)] + [pt(d) for d in (67.5, 22.5, -22.5, -67.5)] + [(x_leg, -r), (x_leg, y_leg_bot)]
    return left, right


def coupling(r_tank, w_tank, x_leg, y_leg_bot, tail_center, r_tail, w_tail, lead=None):
    """k between the tank differential loop and the tail loop (filament estimate).

    lead = list of points of the tail S/N lead centreline (added to the tail path when given)."""
    tank = tank_path(r_tank, x_leg, y_leg_bot)
    tail = octagon(tail_center[0], tail_center[1], r_tail)
    m = neumann(tank, tail)
    if lead:
        m += neumann(tank, lead)
    l1 = mohan_l(2 * r_tank - w_tank, w_tank) + 1e-12 * 1.19 * abs(y_leg_bot + r_tank)   # + legs (P4: ~1.19 pH/um)
    l2 = mohan_l(2 * r_tail - w_tail, w_tail)
    lc, rc = cm_paths(r_tank, x_leg, y_leg_bot)
    m_cm = 0.5 * (neumann(lc, tail) + neumann(rc, tail))
    return {'M_pH': round(m * 1e12, 3), 'k': round(m / math.sqrt(l1 * l2), 5), 'M_cm_pH': round(m_cm * 1e12, 3),
            'k_cm': round(m_cm / math.sqrt(l1 / 4.0 * l2), 5), 'L_tank_est_pH': round(l1 * 1e12, 1),
            'L_tail_est_pH': round(l2 * 1e12, 1)}
