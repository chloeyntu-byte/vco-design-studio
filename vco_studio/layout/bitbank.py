"""Per-bit switched-capacitor banks (bank_style replicate_mcap / scaled): CTB<k>_<bank> (one cell per bit) and the bank
cell CT_MAIN / CT_AUX. Round-2 layout (user 2026-11-24, docs/LAYOUT.md "Layout rules (round 2)"):

    [control zone: INV | RBP/RBN] gap [P cap columns ...  col1 | col0] [MSW x m] [col0 | col1 ... N cap columns]

* Every bit has the same width (same columns, same switch slot); only its thickness differs. Bits abut, MSB on top.
* The capacitor copies of a bit (replicate_mcap: m = 2^k unit caps per side; scaled: m strips, usually 1) fill C columns
  per side, row 0 first (inner columns first), so a bit is ceil(m / C) rows tall. C = ``sca.cap_columns`` (auto: the
  largest power of two <= max m whose array half width stays within ``sca.array_half_width_max``).
* Columns alternate R0 / MY from the switch outward: col0 R0 (MINUS facing the switch), col1 MY (PLUS facing col0's
  PLUS: one PLUS channel), col2 R0 (MINUS facing col1's MINUS: one MINUS channel), ... The array may run under the
  legs and past them (the legs are M9 over it; the array uses no M9 except its contact bar).
* PLUS: every PLUS channel is one vertical M8 strip over the bit's rows; one M9 bar per bit at row 0's tab height joins
  the channels (VIA8) and crosses the leg = the bit's only P (N) contact.
* MINUS: a MINUS channel is one vertical M8 strip (both frames, bridging the row gaps); one M3..M8 stack per channel on
  the bus band; the bus (M3 + M4, under the cap bodies, band Y0 - 0.2 .. gate line - 0.65) joins the channels and the
  switch: S (diff P side, net2) / D (diff N side, net1; single, net1).
* MSW: m copies side by side in the switch slot (DNW pitch), S joined on M4, D on M2, one gate line (M3).
* Control zone (``sca.ctrl_place`` left): left of the array core and of the leg, ``sca.ctrl_gap`` away; it holds the
  bias resistors and the inverter of the bit (the old control strip geometry); net2 (M4), net1 (M2, top channel) and
  the gate line (M3) run there on low layers. VDD / VSS M6 rails at the bit bottom (switch rings, cap BULK, INV).
* single-ended (CT_AUX, one CP per bit on one leg, mirrored partner across the axis): the P half of the above, the
  switch slot right-aligned to -dnw_gap / 2, S = N -> the bank's N rail (M7) at the slot's right edge.
"""
import math

from . import params, pcells, sca
from .array import Y0, nmos_ties, rails_y, inv_cell
from .blocks import capunit
from .ctx import dev, mos_params, draw_resistor, resistor_height
from .geom import vbar
from .pcells import snap


def _P(name, inst='CT_MAIN'):
    return params.get('sca.' + name, inst)


def _ceil(v):
    return snap(math.ceil(v / 0.005 - 1e-6) * 0.005)


def is_bit_bank(phys, top, bank='CT_MAIN'):
    ct = phys['cells'].get('%s_%s' % (top, bank))
    return bool(ct) and all(s['cell'].startswith('%s_CTB' % top) for s in ct['subs'])


def style_of(phys, reg='main'):
    """bank_style of a register as recorded by the generator (graph['bank_style']), None when unknown."""
    import json
    from pathlib import Path
    gen = (phys.get('meta') or {}).get('generated')
    try:
        g = json.loads((Path(gen) / 'graph.json').read_text())
        return ((g.get('bank_style') or {}).get(reg) or {}).get('style')
    except (TypeError, OSError, ValueError):
        return None


def bits_of(phys, top, bank='CT_MAIN'):
    """[(k, cell name, sub)] of the bit cells of a per-bit bank (CT_MAIN / CT_AUX), LSB first."""
    ct = phys['cells']['%s_%s' % (top, bank)]
    out = []
    for s in ct['subs']:
        k = int(s['name'][2:]) if s['name'].startswith('IB') else int(s['cell'].rsplit('CTB', 1)[1].split('_')[0])
        out.append((k, s['cell'], s))
    return sorted(out)


def switch_geo(phys_ctb):
    msw = dev(phys_ctb, 'MSW')
    if msw.get('target_model') in pcells.LOGIC_MOS_CELLS:      # api 1.21: foundry logic switch (project switch_device)
        g = pcells.logic_mos(msw['w'], msw['nf'], msw['l'])
        return msw, g, g['bbox'][2] + 2.48
    g = pcells.mos('nmos', msw['w'], msw['nf'], msw['l'])
    return msw, g, g['bbox'][2] + 2.48


def sb_y(g):
    return g['terms']['S'][1][1], g['terms']['S'][1][3]


def cap_kind(d):
    """capunit kind of a bank capacitor device (MIM: lt / wt)."""
    return 'mim' if d.get('lt') is not None else 'mom'


MIM_TAB = 2.5            # MIM PLUS tab reach left of the NW body (pcells.mim)
MIM_PLUS_CLEAR = 1.6     # a same-net M8 strip ends this far outside a MIM body (M8.S.3 to the top-plate metal)
BANK_PORT_LAYER = 'top-2'   # MOM escape pads of a bank unit (capunit port_layer)


def unit_info(kind, d):
    """Footprint-frame geometry of one bank capacitor (capunit unit, footprint (0, 0, w, h), R0) for the array planner.

    MIM: PLUS tab on the left edge (M8), MINUS frame on the right edge (M8), BULK M1 strip at the bottom; MOM (binding_device,
    M1-M7): PLUS pad along the top edge, MINUS pad along the bottom edge (M1..M7 stacks), BULK M1 bar under the MINUS pad
    (BULK = VSS != MINUS: untied unit)."""
    if kind == 'mim':
        lt, wt = float(d['lt']), float(d['wt'])
        g = pcells.mim(lt, wt)
        ox = MIM_TAB
        mv = lambda b: (snap(b[0] + ox), b[1], snap(b[2] + ox), b[3])
        w, h = snap(wt + 6.02 + ox), snap(lt + 3.52)
        terms = {k: (layer, mv(b)) for k, (layer, b) in g['terms'].items()}
        return {'kind': 'mim', 'w': w, 'h': h, 'terms': terms, 'body': (ox, 0.0, snap(ox + wt + 3.52), h),
                'outline': mv(g['bbox']), 'plus_reach': snap(ox - MIM_PLUS_CLEAR), 'minus_strip': terms['MINUS'][1],
                'bulk_tie': (snap(ox + 0.55), snap(ox + 1.45))}
    p = capunit._mom_plan(d, False, BANK_PORT_LAYER)
    w, h = p['bbox'][2], p['bbox'][3]
    return {'kind': 'mom', 'w': w, 'h': h, 'terms': p['terms'], 'body': p['body'], 'outline': (0.0, 0.0, w, h),
            'plus_pad': p['plus_pad'], 'minus_pad': p['minus_pad'], 'bulk_bar': p['bulk_bar'], 'nw': p['nw']}


def unit_cell(ctx, kind, d, nets):
    """The capunit Cell of a bank capacitor (one per geometry and run)."""
    key = ('bank_capunit', kind, tuple(sorted((k, str(v)) for k, v in d.items() if k in ('lt', 'wt', 'mimflag', 'nv', 'nh', 'w', 's', 'stm', 'spm'))))
    cache = getattr(ctx, '_bank_capunits', None)
    if cache is None:
        cache = ctx._bank_capunits = {}
    if key not in cache:
        if kind == 'mim':
            geo = {'lt': d['lt'], 'wt': d['wt'], 'mimflag': d.get('mimflag', 1)}
            cache[key] = capunit.cap_unit(ctx, 'mim', geo, nets)
        else:
            geo = {k: d[k] for k in ('nv', 'nh', 'w', 's', 'stm', 'spm') if d.get(k) is not None}
            cache[key] = capunit.cap_unit(ctx, "mom", geo, nets, ctx.layer(BANK_PORT_LAYER))
    return cache[key]


def place_unit(parent, unit, name, x, y, orient, w):
    """Draw a capunit Cell into parent, footprint lower-left at (x, y), R0 or MY (mirrored in place): its pcell becomes
    instance ``name`` (flat: the extracted device sits in the bit cell, as in the schematic)."""
    from .geom import compose, xform_box
    ox, o = (x, 'R0') if orient == 'R0' else (x + w, 'MY')
    for i in unit.insts:
        px, py = xform_box((i.x, i.y, i.x, i.y), ox, y, o)[:2]
        parent.inst(name, i.master, snap(px), snap(py), compose(o, i.orient))
    for layer, purpose, b in unit.rects:
        parent.rect(layer, xform_box(b, ox, y, o), purpose)
    for v in unit.vias:
        cx = snap(ox + v[1]) if o == 'R0' else snap(ox - v[1])
        parent.vias.append((v[0], cx, snap(y + v[2])) + tuple(v[3:]))


def single_y_lo(rw):
    """Centre of the single-ended bit's bias resistor RBN (above the rails, 0.5 um clear of the bit bottom)."""
    return snap(max(Y0 - 0.53, rw / 2.0 + 0.5))


def inv_geom(phys_inv):
    """array.inv_cell geometry without drawing: x_left, x_right, x_out, y_in (cell origin = MN origin)."""
    mn, mp = dev(phys_inv, 'MN'), dev(phys_inv, 'MP')
    gn = pcells.mos('nmos', mn['w'], mn['nf'], mn['l'])
    gp = pcells.mos('pmos', mp['w'], mp['nf'], mp['l'])
    xp = snap(gn['bbox'][2] + 0.5 + 2.48)
    x_out = snap(xp + gp['bbox'][2] + 0.5)
    g = gn['terms']['G'][1]
    return {'x_left': -2.48, 'x_right': x_out + 0.15, 'x_out': x_out, 'y_in': Y0 + (g[1] + g[3]) / 2.0}


def inv_y_in(phys_inv):
    return inv_geom(phys_inv)['y_in']


def single_gate_y(phys_ctb, phys_inv):
    msw, rb = dev(phys_ctb, 'MSW'), dev(phys_ctb, 'RBN')
    return snap(max(Y0 + msw['w'] + _P('gate_line_clear'), single_y_lo(resistor_height(rb)) + 0.6, inv_y_in(phys_inv) + 0.6))


# ------------------------------------------------------------------------------------------------ switch slot (api 1.6)
ORIENT_OF = {'vertical': 'R0', 'horizontal': 'R90'}
SW_EDGE = 0.75           # switch bbox to the bit bottom (half the DNW gap: the rails sit on the ring bottoms)


def switch_slot(g, wr, nsw, orient, arrange, cols_req, dg):
    """Copies grid of a bit switch: {orient, rows, cols, wc, hc (one copy's bbox), w, h (the copies' block)}.
    vertical (R0): bbox X2 + 2.48 wide, wr + 5.54 tall; horizontal (R90): transposed."""
    X2 = g['bbox'][2]
    wc, hc = (snap(X2 + 2.48), snap(wr + 5.54)) if orient == 'vertical' else (snap(wr + 5.54), snap(X2 + 2.48))
    if arrange == 'row':
        cols = nsw
    elif arrange == 'column':
        cols = 1
    else:
        cols = max(1, min(int(cols_req), nsw))
    rows = int(math.ceil(nsw / float(cols)))
    return {'orient': orient, 'rows': rows, 'cols': cols, 'wc': wc, 'hc': hc,
            'w': snap(cols * wc + (cols - 1) * dg), 'h': snap(rows * hc + (rows - 1) * dg)}


def switch_copies(b, sl, dg):
    """[(j, r, c, ox, oy, orient)] of the copies of bit b (pcell origins; row 0 on the bit's rails)."""
    sw, g, wr = b['sw'], b['g'], b['msw']['w']
    out = []
    for j in range(b['nsw']):
        r, c = divmod(j, sw['cols'])
        bx, by = snap(sl + c * (sw['wc'] + dg)), snap(SW_EDGE + r * (sw['hc'] + dg))
        if sw['orient'] == 'vertical':
            out.append((j, r, c, snap(bx + 2.48), snap(by + 2.77), 'R0'))
        else:
            out.append((j, r, c, snap(bx + wr + 2.77), snap(by + 2.48), 'R90'))
    return out


def _rot(box, ox, oy, o):
    from .geom import xform_box
    return tuple(snap(v) for v in xform_box(box, ox, oy, o))


# ------------------------------------------------------------------------------------------------ plan (no geometry)

def _columns(C, u, sw_left, gp, gm, sm):
    """P-side columns from the switch outward: [(footprint x left, orientation)]; col0's body sm left of the switch."""
    right = snap(sw_left - sm + (u['w'] - u['body'][2]))
    cols = []
    for j in range(C):
        xl = snap(right - u['w'])
        cols.append((xl, 'R0' if j % 2 == 0 else 'MY'))
        right = snap(xl - (gp if j % 2 == 0 else gm))
    return cols


def _strips(cols, u, used, lone):
    """P-side channel strips of the used columns: plus [(x0, x1, cols)], minus [(x0, x1, cols)] (footprint x)."""
    reach = u['plus_reach']              # a same-net PLUS strip may reach this far into the footprint (from its PLUS edge)
    ms = u['minus_strip']
    plus, minus = [], []
    C = len(cols)
    for j, (xl, o) in enumerate(cols):
        if j not in used:
            continue
        if o == 'R0':
            # MINUS on the right: col0 faces the switch, col j (j even >= 2) pairs with col j - 1 (MY, MINUS left)
            if j == 0:
                minus.append((snap(xl + ms[0]), snap(xl + ms[2]), (0,)))
            # PLUS on the left: pairs with col j + 1 (MY) or stands alone at the outer edge
            if j + 1 < C and (j + 1) in used:
                xa1 = cols[j + 1][0] + u['w']
                plus.append((snap(xa1 - reach), snap(xl + reach), (j, j + 1)))
            else:
                plus.append((snap(xl + reach - lone), snap(xl + reach), (j,)))
        else:
            # MY: MINUS on the left: pairs with col j + 1 (R0, MINUS right) or stands alone
            mx0 = snap(xl + u['w'] - ms[2])
            if j + 1 < C and (j + 1) in used:
                nx = cols[j + 1][0]
                minus.append((snap(nx + ms[0]), snap(xl + u['w'] - ms[0]), (j, j + 1)))
            else:
                minus.append((mx0, snap(xl + u['w'] - ms[0]), (j,)))
    return plus, minus


def _columns_mom(C, u, sw_left, gap, sm):
    """MOM columns from the switch outward (all R0: PLUS pad on top, MINUS pad at the bottom), ``gap`` apart."""
    right = snap(sw_left - sm)
    cols = []
    for j in range(C):
        xl = snap(right - u['w'])
        cols.append((xl, 'R0'))
        right = snap(xl - gap)
    return cols


def _choose_columns(m_max, half, total, core, inst, core_max=None):
    """sca.cap_columns: a set value, or auto = the largest power of two <= m_max whose cap columns fit
    sca.array_half_width_max, whose array core (axis to the outermost cap) fits sca.core_half_width_max and whose whole
    bank (axis to the bit buses) fits sca.bank_half_width_max (0: no limit)."""
    v = _P('cap_columns', inst)
    if v != 'auto' and params.current().source_of('sca.cap_columns', inst) != 'auto':
        return max(1, int(v)), False
    lim, lc = _P('bank_half_width_max', inst), (core_max if core_max else _P('core_half_width_max', inst))
    cands = sorted({2 ** i for i in range(0, 8) if 2 ** i <= m_max} | {m_max}, reverse=True)
    for C in cands:
        if half(C) <= _P('array_half_width_max', inst) + 1e-6 and (not lim or total(C) <= lim + 1e-6) \
                and (not lc or core(C) <= lc + 1e-6):
            return C, True
    return 1, True


MOM_Y0 = 2.82            # MOM row 0 above the M6 rails (VSS rail top + 0.3); low lines (net1 M2, gate M3) below the rails
BAR_WIDEN_MIN = 8.0      # MOM contact bar: widened to the bit height over this much (or more) of caps-to-leg run
MOM_NET1_Y = 0.55        # net1 (M2) / gate (M3) lines of a MOM bit: under the rails, below the caps and the switch bbox
MOM_GATE_Y = 1.35


def leg_of(pl, sgn=1):
    """(x1, x2) of the leg a side's contact bar lands on, in the un-mirrored frame of that side (sgn 1: P, -1: N
    mirrored). ``shift`` (blocks.SCA ``leg_shift``): the legs sit ``shift`` to the right of the bank axis (a bank moved
    off its leg pair, e.g. Du same side: the array grows outward past the outer leg, its N side stays clear of the
    neighbouring winding); 0: legs at +-[xi, xo]."""
    s = pl.get('shift', 0.0) or 0.0
    return snap(-pl['xo'] + sgn * s), snap(-pl['xi'] + sgn * s)


def plan(phys, top, bank='CT_MAIN', ended='diff', leg_gap=40.0, leg_w=12.0, record=False, core_max=None, shift=0.0, cross_legs=None, bar_end=None):
    """Geometry of a per-bit bank without drawing (shared by the builder and blocks.SCA.estimate). ``shift``: see
    leg_of (0 = legs symmetric about the bank axis).

    bar_end: x (canonical frame, P side) where a widened MOM contact bar stops (default the leg's outer edge): a
    neighbour's M9 reaches past the leg (Murphy: the main bank's bars beside the aux bank's bars).
    cross_legs: |x| spans [(x1, x2), ...] of foreign M9 legs (another net) that pass over the bank between its caps and
    its own leg (Lim: the gate legs over CT_AUX); the bit contact bar breaks there (M9.S.1 clear) and an M8 bridge
    under the foreign leg carries it (MOM banks; a MIM bank refuses: its M8 MINUS channels cross the bar height)."""
    inst = bank
    P = lambda n: _P(n, inst)
    single = ended == 'single'
    cells = phys['cells']
    dg, cg = P('dnw_gap'), P('cbm_gap')
    sm = P('switch_mim_gap')
    gp_, gm_ = P('plus_channel_gap'), P('minus_channel_gap')
    xi, xo = leg_gap / 2.0, leg_gap / 2.0 + leg_w
    bl = bits_of(phys, top, bank)
    bits = {}
    orient, arrange, cols_req = P('switch_orient'), P('switch_arrange'), P('switch_cols')
    for k, name, sub in bl:
        ph = cells[name]
        msw, g, _ = switch_geo(ph)
        nsw = int(msw['m'])
        X2 = g['bbox'][2]
        cp = dev(ph, 'CP')
        u = unit_info(cap_kind(cp), cp)
        inv = cells[next(q['cell'] for q in ph['subs'] if q['name'] == 'INV')]
        sw = switch_slot(g, msw['w'], nsw, orient, arrange, cols_req, dg)
        sw['legacy'] = orient == 'vertical' and sw['rows'] == 1      # the round-2 drawing (one row of R0 copies)
        if g.get('logic') and not sw['legacy']:
            raise ValueError('%s: the example_logic_mos switch is drawn as one row of vertical copies only (sca.switch_orient '
                             'vertical, switch_arrange row)' % bank)
        if not sw['legacy'] and (single or cap_kind(cp) != 'mom'):
            raise ValueError('%s: sca.switch_orient %s / switch_arrange %s (%d x %d copies) is implemented for '
                             'differential MOM banks only (this bank: %s, %s)' % (bank, orient, arrange, sw['rows'],
                                                                                 sw['cols'], ended, cap_kind(cp)))
        bits[k] = {'name': name, 'phys': ph, 'msw': msw, 'g': g, 'nsw': nsw, 'X2': X2, 'cp': cp, 'unit': u, 'm': int(cp['m']),
                   'wsw': sw['w'], 'sw': sw, 'inv': inv, 'rb': dev(ph, 'RBN')}
    ws = {b['unit']['w'] for b in bits.values()}
    if len(ws) > 1:
        raise ValueError('%s: bank capacitors of different widths %s (every bit must have the same column width)' % (bank, sorted(ws)))
    u0 = next(iter(bits.values()))['unit']
    lone = snap(gp_ + 2 * u0.get('plus_reach', 0.0))   # MIM: width of a PLUS strip with one tab (outermost column)
    Wsw = max(b['wsw'] for b in bits.values())
    sw_left = snap(-dg / 2.0 - Wsw) if single else snap(-Wsw / 2.0)
    m_max = max(b['m'] for b in bits.values())

    mom = u0['kind'] == 'mom'
    cols_of = (lambda C: _columns_mom(C, u0, sw_left, P('mom_column_gap'), sm)) if mom else \
        (lambda C: _columns(C, u0, sw_left, gp_, gm_, sm))

    def half(C):                      # width of the cap columns of one side (the switch slot is not counted)
        cs = cols_of(C)
        return cs[0][0] + u0['w'] - cs[-1][0]
    def core_of(C):
        cs = cols_of(C)
        cl = cs[min(C, m_max) - 1][0]
        if not mom:
            a, b_ = _strips(cs, u0, set(range(min(C, m_max))), lone)
            cl = min([cl] + [q[0] for q in a] + [q[0] for q in b_])
        return cl

    def total(C):                     # axis to the outermost bit bus (control zone + buses left of the core)
        x_lo_ = min(core_of(C), -xo + shift) - P('ctrl_gap')
        zone = 0.0
        for b in bits.values():
            ig = inv_geom(b['inv'])
            zone = max(zone, P('resistor_offset') + b['rb']['l'] + 0.605 + P('inverter_gap') + ig['x_right'] - ig['x_left']
                       + P('strip_margin'))
        return -x_lo_ + zone + P('bitbus_offset') + P('bitbus_pitch') * (len(bits) - 1) + P('bitbus_width') / 2.0
    C, auto = _choose_columns(m_max, half, total, lambda C: -core_of(C), inst, core_max)
    if record and auto:
        params.current().set_auto('sca.cap_columns', C, inst=inst)
    cols = cols_of(C)
    core_left = core_of(C)
    x_lo = snap(min(core_left, -xo + shift) - P('ctrl_gap'))
    x_r = snap(x_lo - P('resistor_offset'))
    hb_par = P('plus_bar_width')
    out_bits = {}
    for k, b in bits.items():
        u, ph, msw = b['unit'], b['phys'], b['msw']
        m, wr, rb = b['m'], msw['w'], b['rb']
        rows = int(math.ceil(m / float(C)))
        h = u['h']
        pitch_m = snap(h + (P('mom_row_gap') if mom else cg))
        rw = rb['w']
        height = resistor_height(rb)
        ig = inv_geom(b['inv'])
        inv_w = max(d['w'] for d in b['inv']['devices'])
        if single:
            y_lo = single_y_lo(rw)
            ctl = max(y_lo + height - rw / 2.0 + 0.6, single_gate_y(ph, b['inv']) + 0.15 + 0.5)
        else:
            y_lo = snap(max(Y0 - 0.53, rw / 2.0 + 0.5))
            ctl = y_lo + 2 * height - rw / 2.0 + 0.44 + 1.2 + 0.6 + 0.8
        caps = rows * pitch_m
        if mom:                           # rows start above the rails (MOM_Y0); 0.3 to the next bit's low lines
            caps = MOM_Y0 + rows * pitch_m - P('mom_row_gap') + 0.3
        H = _ceil(max(caps, b['sw']['h'] + dg, ctl, inv_w + 5.54 + dg))     # switch stack: 0.75 below, dg / 2 above
        x_sw = snap(x_r - rb['l'] - 0.605)
        x_inv = snap(x_sw - P('inverter_gap') - ig['x_right'])
        x_L = snap(x_inv + ig['x_left'] - P('strip_margin'))
        yg = snap(max(Y0 + wr + P('gate_line_clear'), y_lo + 0.6, ig['y_in'] + 0.6))
        used = set(range(min(C, m)))
        plus, minus = ([], []) if mom else _strips(cols, u, used, lone)
        sl = snap(-b['wsw'] / 2.0) if not single else snap(-dg / 2.0 - b['wsw'])
        # api 1.12 sca.bottom_route direct: the caps of a narrow bit hug its own switch copies (bank-aligned contact)
        multipoint = P('bottom_bus') == 'm8' and b['nsw'] > 1
        direct = bool(P('bottom_route') == 'direct' and mom and b['sw']['legacy']
                      and (not single or b['nsw'] == 1 or multipoint))
        bus8 = direct and multipoint
        dxc = snap(sl - sw_left) if direct else 0.0
        out_bits[k] = dict(b, rows=rows, pitch_m=pitch_m, H=H, x_L=x_L, x_sw=x_sw, y_lo=y_lo, yg=yg, used=sorted(used),
                           plus=plus, minus=minus, sw_left=sl, hb=snap(min(hb_par, h - 1.0)), direct=direct, cap_dx=dxc, bus8=bus8,
                           cols=[(snap(x_ + dxc), o_) for x_, o_ in cols])
    x_right = snap(-dg / 2.0) if single else snap(-core_left)
    cap_left = cols[min(C, m_max) - 1][0]
    height = snap(sum(b['H'] for b in out_bits.values()))
    # array core (caps + switch slot) against the legs' inner edges (api 1.6: fits_between_legs)
    a0, a1 = core_left, (x_right if not single else snap(-dg / 2.0))
    fits = bool(a0 >= -xi + shift - 1e-6 and a1 <= xi + shift + 1e-6) if not single else bool(a0 >= -xi + shift - 1e-6)
    array = {'W_um': snap(a1 - a0), 'H_um': height, 'x0_um': a0, 'x1_um': a1, 'fits_between_legs': fits,
             'leg_gap_um': snap(2 * xi), 'leg_gap_to_fit_um': snap(2 * max(shift - a0, a1 - shift)) if not single else None,
             'switch_orient': orient, 'switch_arrange': arrange, 'switch_cols': cols_req if arrange == 'grid' else None}
    return {'bits': out_bits, 'cols': cols, 'C': C, 'core_left': core_left, 'cap_left': cap_left, 'x_lo': x_lo, 'x_r': x_r, 'xi': xi, 'xo': xo,
            'x_right': x_right, 'sw_left': sw_left, 'wsw': Wsw, 'single': single, 'bank': bank, 'm_max': m_max,
            'height': height, 'array': array, 'x_L': min(b['x_L'] for b in out_bits.values()),
            'bit_width': snap(x_right - core_left), 'kind': u0['kind'], 'shift': snap(shift),
            'cross': sorted((snap(min(a, b_)), snap(max(a, b_))) for a, b_ in (cross_legs or ())),
            'bar_end': None if bar_end is None else snap(bar_end)}


def mim_layout(phys_ctb, outer=False, C=None):
    """(n per side, columns used, rows) of a bit's caps for C columns per side (default: one per cap)."""
    n = int(dev(phys_ctb, 'CP')['m'])
    C = C or n
    return n, min(C, n), int(math.ceil(n / float(C)))


# ------------------------------------------------------------------------------------------------ drawing

def _flip(o):
    return 'MY' if o == 'R0' else 'R0'


def _bulk_x(u, xl, o):
    a, b = u['bulk_tie']
    return (snap(xl + a), snap(xl + b)) if o == 'R0' else (snap(xl + u['w'] - b), snap(xl + u['w'] - a))


M9_SPACE = 2.0          # M9.S.1
VIA8_ENC_UP = 0.3       # VIA8 enclosure by M9


def _bar_pieces(x0, x1, cross):
    """The M9 contact bar [x0, x1] (P frame: x < 0) split around the foreign legs ``cross`` (|x| spans), M9.S.1 clear.
    Returns (pieces, crossed): crossed = True when a foreign leg overlaps the bar."""
    pieces, crossed = [(x0, x1)], False
    for a, b_ in cross:
        ka, kb = snap(-b_ - M9_SPACE), snap(-a + M9_SPACE)
        nxt = []
        for p0, p1 in pieces:
            if kb <= p0 or ka >= p1:
                nxt.append((p0, p1))
                continue
            crossed = True
            if ka - p0 >= 2.0:
                nxt.append((p0, ka))
            if p1 - kb >= 2.0:
                nxt.append((kb, p1))
        pieces = nxt
    return pieces, crossed


def _caps_mim(c, b, pl, u, ucell, slots, sides, names, mir, P_, suffix):
    """MIM caps of a bit: placement + BULK, PLUS channels and the M9 contact bar, MINUS channels with their bus stacks.
    Returns {'band': (y0, y1), 'P': (bus x0, bus x1, col0 stack x0), 'N': (x0, x1)}."""
    msw, g = b['msw'], b['g']
    wr = msw['w']
    xi, xo = pl['xi'], pl['xo']
    y_m = snap(Y0 - 2.6)
    h, pitch = u['h'], b['pitch_m']
    (s1, s2), (d1, d2) = rails_y()
    if not (y_m + 0.6 <= d1 and s2 + 0.1 <= y_m + 1.76):
        raise ValueError('cap placement: shield ring must cross the rails and CTM stay above them')
    # bus band: under the caps, above the rails; its M3 is wider than 1.5 um: 0.5 from the gate line (M3.S.3)
    # (M3.S.3: 0.5 to the gate line for a band over 1.5 um; kept under 4.5 um wide: M3.S.4 1.5 um otherwise; it touches
    # the single-ended D stack top at Y0 - 0.3: no 0.1 um slot there, M3.S.2)
    band = (snap(Y0 - 0.3), snap(min(Y0 + wr + 0.2, b['yg'] - 0.15 - 0.5, Y0 - 0.3 + 4.4)))
    if band[1] < Y0 + sb_y(g)[0] + 0.3 - 1e-6:
        raise ValueError('%s: bus band top %.2f does not reach the switch S bar' % (suffix, band[1]))
    rows_of = {}
    for i, (r, j) in enumerate(slots):
        rows_of[j] = max(rows_of.get(j, 0), r + 1)
        y = snap(y_m + r * pitch)
        for side, sgn in sides:
            xl, o = pl['cols'][j]
            if sgn < 0:
                xl, o = snap(-(xl + u['w'])), _flip(o)
            place_unit(c, ucell, names[side][i], xl, y, o, u['w'])
            bx = _bulk_x(u, xl, o)
            if r == 0:
                c.stack('metal1', 'local6', (bx[0], s1, bx[1], s2))
            else:
                c.stack('metal1', 'metal2', (bx[0], y + 0.5, bx[1], y + 1.5))
                c.rect('metal2', (bx[0], s1, bx[1], y + 1.5))
    # PLUS channels, M9 bar = the bit's P / N contact
    yb, hb = snap(y_m + h / 2.0), b['hb']
    bar_y = (snap(yb - hb / 2.0), snap(yb + hb / 2.0))
    for side, sgn in sides:
        xs = []
        for x0, x1, cj in b['plus']:
            nr = max(rows_of.get(j, 0) for j in cj)
            top_tab = y_m + (nr - 1) * pitch + h / 2.0 + 1.18
            c.rect('top-1', mir((x0, bar_y[0], x1, max(bar_y[1], snap(top_tab))), sgn))
            c.via('via_top', mir((x0, bar_y[0], x1, bar_y[1]), sgn))
            xs += [x0, x1]
        la, lb = leg_of(pl, sgn)
        bx0, bx1 = min(xs + [la]), max(xs + [lb])
        if _bar_pieces(bx0, bx1, pl.get('cross', ()))[1]:
            raise ValueError('%s: a foreign leg crosses the M9 contact bar of a MIM bank (the M8 MINUS channels leave no '
                             'room for an M8 bridge): use MOM capacitors (capacitor.array = mom)' % suffix)
        c.rect('leg', mir((bx0, bar_y[0], bx1, bar_y[1]), sgn))
        c.port(side, 'leg', mir((la, bar_y[0], lb, bar_y[1]), sgn), role='tank')
    # MINUS channels: M8 strip + M3..M8 stack on the band
    stacks = {'P': [], 'N': []}
    for side, sgn in sides:
        for x0, x1, cj in b['minus']:
            nr = max(rows_of.get(j, 0) for j in cj)
            c.rect('top-1', mir((x0, y_m, x1, snap(y_m + (nr - 1) * pitch + h)), sgn))
            cx = (x0 + x1) / 2.0
            sb_ = mir((snap(cx - 0.425), band[0], snap(cx + 0.425), band[1]), sgn)
            c.stack('metal3', 'top-1', sb_)
            stacks[side].append(sb_)
    pst = sorted(stacks['P'], key=lambda s_: s_[0])
    out = {'band': band, 'P': (pst[0][0], pst[-1][2], pst[-1][0])}
    if stacks['N']:
        nst = sorted(stacks['N'], key=lambda s_: s_[0])
        out['N'] = (nst[0][0], nst[-1][2])
    return out


def _caps_mom(c, b, pl, u, ucell, slots, sides, names, mir, P_):
    """MOM caps of a bit (binding_device, M1-M7: nothing below M8 crosses a body). Rows start at MOM_Y0 (above the M6
    rails); PLUS pads (top) joined per row by an M8 bar (VIA7), row 0's bar carries the M9 contact bar (VIA8) across
    the leg, upper rows join it with M8 straps over the bodies; MINUS pads (bottom) joined per row by the bus (M4..M6 on
    the pad band); BULK bar (M1, under the MINUS pad) tied to the VSS rail at the unit's outer end."""
    xi, xo = pl['xi'], pl['xo']
    cols = b.get('cols') or pl['cols']
    h, pitch, w = u['h'], b['pitch_m'], u['w']
    (s1, s2), _ = rails_y()
    pp, mp, bb = u['plus_pad'], u['minus_pad'], u['bulk_bar']
    hb8 = snap(min(b['hb'], h - 1.6))
    if b.get('bus8'):
        # bus8 (multi-copy bit, sca.bottom_bus = m8): the switch's M8 feeds run along the cap pads up to Y0 + 0.8
        # (_bus8); a tall unit's row-0 PLUS bar would reach down to 0.1 um above them (lim C2 at cap LSB x2, 2-copy
        # B0 / B1: M8.S.1 / S.2): the bar keeps one wide-M8 space (0.5 + grid margin) above them
        hb8 = snap(max(1.2, min(hb8, MOM_Y0 + pp[3] - (Y0 + 0.8) - 0.6)))
    rows = b['rows']
    ys = [snap(MOM_Y0 + r * pitch) for r in range(rows)]
    band = (snap(ys[0] + 0.1), snap(ys[0] + mp[3]))
    used = {}
    for i, (r, j) in enumerate(slots):
        used.setdefault(r, []).append(j)
        y = ys[r]
        for side, sgn in sides:
            xl, o = cols[j]
            if sgn < 0:
                xl, o = snap(-(xl + w)), _flip(o)
            place_unit(c, ucell, names[side][i], xl, y, o, w)
            # BULK: M1 bar -> its outer end -> VSS rail (row 0: M1 down + M1..M6 stack; upper rows: M2 drop)
            tx = (snap(xl + bb[0]), snap(xl + bb[0] + 0.4)) if sgn > 0 else (snap(xl + w - bb[0] - 0.4), snap(xl + w - bb[0]))
            if r == 0:
                c.rect('metal1', (tx[0], s1, tx[1], snap(y + bb[3])))
                c.stack('metal1', 'local6', (tx[0], s1, tx[1], s2))
            else:
                # two VIA1 or more on the wide M1 bar (VIA1.R.2); the M2 drop stays 0.4 wide, clear of the row below
                tb = (tx[0], snap(tx[0] + 0.8)) if sgn > 0 else (snap(tx[1] - 0.8), tx[1])
                c.stack('metal1', 'metal2', (tb[0], y + bb[1], tb[1], y + bb[3]))
                c.rect('metal2', (tx[0], s1, tx[1], y + bb[3]))
    out = {'band': band}
    for side, sgn in sides:
        bar = None
        for r in range(rows):
            js = used[r]
            y = ys[r]
            xa, xb = snap(cols[max(js)][0] + pp[0]), snap(cols[min(js)][0] + pp[2])
            box = (xa, snap(y + pp[3] - hb8), xb, snap(y + pp[3]))
            c.rect('top-1', mir(box, sgn))
            for j in js:
                c.via('via_top-1', mir((snap(cols[j][0] + pp[0]), y + pp[1], snap(cols[j][0] + pp[2]), y + pp[3]), sgn))
            if r == 0:
                bar = box
                la, lb = leg_of(pl, sgn)
                moved = b.get('direct') and b.get('cap_dx', 0.0) > 1e-6
                bx0, bx1 = min(xa, la), max(xb, lb)
                if moved:
                    original = pl['cols']
                    oa, ob = snap(original[max(js)][0] + pp[0]), snap(original[min(js)][0] + pp[2])
                    bx0, bx1 = min(bx0, oa), max(bx1, ob)
                pieces, crossed = _bar_pieces(bx0, bx1, pl.get('cross', ()))
                if moved and not crossed:
                    # api 1.12 direct route, caps moved to the switch: the bank-aligned M8 landing + VIA8 stay where the
                    # widest bit has them (same cuts under the leg: connection point and min leg width unchanged), the
                    # M8 runs on to the moved caps, VIA8 again over the moved caps clear of the leg, one M9 bar leg..caps
                    obox = (oa, box[1], ob, box[3])
                    c.rect('top-1', mir((min(oa, xa), box[1], max(ob, xb), box[3]), sgn))
                    c.via('via_top', mir(obox, sgn))
                    v0 = snap(max(xa, ob + 0.6, lb + 0.6))
                    if xb - v0 >= 1.2:
                        c.via('via_top', mir((v0, box[1], xb, box[3]), sgn))
                    c.rect('leg', mir((min(oa, la), box[1], max(xb, lb), box[3]), sgn))
                elif not crossed:
                    c.via('via_top', mir(box, sgn))
                    c.rect('leg', mir((min(xa, la), box[1], max(xb, lb), box[3]), sgn))
                    xe = la if pl.get('bar_end') is None else min(la, pl['bar_end'])
                    if xe - xb > BAR_WIDEN_MIN:
                        # leg well clear of the caps (a bank moved off its leg, Murphy aux outside the legs): between
                        # the caps and the leg the bar takes the bit's height (M9.S.1 to the neighbouring bits' bars)
                        # (within 2.25 .. H - 0.25 of the bit: 2.5 um to the next bit's plate, >= 2 um to the bar
                        # of the bit below, which sits up to 0.3 under its top; at most 11 um tall: M9.W.2 12; over
                        # the bar itself, flush with the bar where it would stand out by less than 2 um: M9.S.1)
                        y1 = snap(max(box[3], b['H'] - 0.25))
                        y0 = snap(max(2.25, y1 - 11.0))
                        if y0 > box[1]:
                            y0 = box[1]
                            y1 = snap(min(y1, y0 + 11.0))
                        y0 = box[1] if box[1] - y0 < 2.0 else y0
                        y1 = box[3] if y1 - box[3] < 2.0 else y1
                        if y1 - y0 > box[3] - box[1] + 1e-6:
                            c.rect('leg', mir((xb, y0, xe, y1), sgn))     # up to the leg's outer edge / bar_end
                else:
                    # M8 bridge under the foreign leg(s) from the caps to the own leg; M9 + VIA8 only on the pieces
                    bridge = mir((bx0 if moved else xa, box[1], bx1, box[3]), sgn)
                    c.rect('top-1', bridge)
                    c.meta.setdefault('m8_keepouts', []).append(bridge)
                    for p0, p1 in pieces:
                        c.rect('leg', mir((p0, box[1], p1, box[3]), sgn))
                        v0 = snap(max(p0 + VIA8_ENC_UP, bx0 if moved else xa))
                        v1 = snap(min(p1 - VIA8_ENC_UP, bx1))
                        if v1 - v0 >= 0.36 + 0.16:
                            c.via('via_top', mir((v0, box[1], v1, box[3]), sgn))
                c.port(side, 'leg', mir((la, box[1], lb, box[3]), sgn), role='tank')
            else:
                for j in js:                    # M8 strap over the bodies down to row 0's bar
                    cx = cols[j][0] + w / 2.0
                    c.rect('top-1', mir((snap(cx - 0.5), bar[1], snap(cx + 0.5), box[3]), sgn))
                # MINUS bus of an upper row (rects: the pads join the layers), joined to row 0's by one strap beside col0
                xr = snap(cols[0][0] + w + 0.85)
                for lay in ('metal4', 'local5', 'local6'):
                    c.rect(lay, mir((snap(cols[max(js)][0] + mp[0]), y + 0.1, xr, y + mp[3]), sgn))
        if rows > 1:                                # one strap (overlapping via arrays: VIAx.S), clear of the tie stack
            xr = snap(cols[0][0] + w + 0.85)        # 0.25 from the row-0 tie stack (Mx.S.2)
            c.stack('metal4', 'local6', mir((snap(xr - 0.6), band[0], xr, snap(ys[rows - 1] + mp[3])), sgn))
    out['P'] = (snap(cols[max(used[0])][0] + mp[0]), snap(cols[0][0] + w), None)
    if not pl['single']:
        out['N'] = (snap(-(cols[0][0] + w)), snap(-(cols[max(used[0])][0] + mp[0])))
    return out


def _switch_free(c, b, pl, bus_info, bus, P_):
    """Switch copies of a differential MOM bit in any orientation / arrangement (api 1.6; the round-2 drawing stays
    for one row of vertical copies). Lanes in the switch-to-cap gaps (sca.switch_mim_gap): P side the S lane (M4, net2,
    from the P bus band to every row's S strap) and the gate lane (M3, from the gate line under the rails to every
    row's gate line); N side the D lane (vertical: M4 at the last column's right edge, horizontal: M5 right of the slot,
    net1, from the N bus band to every row's D strap). Per row: S strap M4 through the copies' S plates, D strap
    (vertical: M2..M4 under the D bars; horizontal: M2..M5 on the upper part of each D bar + an M5 row strap), gate
    line M3 above the gate rings with one drop per copy. Rows above the first: VSS / VDD tie stacks on their rings,
    local M6 rails over the ring bottoms, two M7 straps (left edge of the slot) down to the bit's rails.
    Returns {oxs, net1_x, net1_top, xg, gate(yl)}."""
    msw, g = b['msw'], b['g']
    wr, X2 = msw['w'], b['X2']
    sw = b['sw']
    dg = P_('dnw_gap')
    sl = b['sw_left']
    sr = snap(sl + sw['w'])
    vert = sw['orient'] == 'vertical'
    sb, db = g['terms']['S'][1], g['terms']['D'][1]
    nr = int(msw['nf'])
    p = g['pitch']
    gtop = snap(0.74 + nr * p + 0.18)            # gate ring outer edge along the fingers (R0 x, R90 y')
    cps = switch_copies(b, sl, dg)
    (s1, s2), (d1, d2) = rails_y()
    band = bus_info['band']
    pbus0, pbus1 = bus_info['P'][0], bus_info['P'][1]
    nbus1 = bus_info['N'][1]
    rows = sw['rows']
    pitch = snap(sw['hc'] + dg)
    oxs = []
    rowinfo = {}
    for j, r, col, ox, oy, o in cps:
        name = msw['name'] if b['nsw'] == 1 else '%s_%d' % (msw['name'], j)
        c.pcell(name, pcells.cell('nmos'), mos_params(msw), ox, oy, o)
        oxs.append(ox)
        ri = rowinfo.setdefault(r, {'oy': oy, 'ox': []})
        ri['ox'].append(ox)
        # ring ties: inner (B) ring -> VSS, outer (DNW) ring -> VDD, on the ring bottoms (= the rails of row 0)
        if vert:
            c.stack('metal1', 'local6', (snap(ox - 0.8), snap(oy - 1.21), snap(ox - 0.2), snap(oy - 1.0)))
            c.stack('metal1', 'local6', (snap(ox - 1.4), snap(oy - 1.74), snap(ox - 1.0), snap(oy - 1.53)))
        else:
            c.stack('metal1', 'local6', (snap(ox - wr - 1.11), snap(oy - 0.92), snap(ox - wr - 0.71), snap(oy - 0.71)))
            c.stack('metal1', 'local6', (snap(ox - wr - 1.70), snap(oy - 1.45), snap(ox - wr - 1.30), snap(oy - 1.24)))
    # ---------------------------------------------------------------- per row: S strap, D strap, gate line
    # S lane (P side, net2; 0.1 clear of an upper cap row's MINUS strap stack at col0 + 0.85: no overlapping via arrays)
    xs_lane = (snap(sl - 0.55), snap(sl - 0.15)) if not vert else (snap(sl - 0.8), snap(sl - 0.2))
    slay = ('metal4',) if vert else ('metal4', 'local5', 'local6')       # horizontal: S lane / straps on M4..M6 (R_bot, net2)
    xg = snap(sl - 0.6)                                  # gate lane (M3) centre
    if vert:
        dlane = (snap(max(oxs) + X2 - 0.95), snap(max(oxs) + X2 + 0.1))    # D lane (M4) = round-2 riser x
        net1_x, net1_top = dlane, snap(Y0 - 0.47)
    else:
        dlane = (snap(sr + 0.15), snap(sr + 0.55))       # D lane (M5 + M6) right of the slot (0.1 from the N strap stack)
        net1_x, net1_top = (snap(sr + 0.15), snap(sr + 0.45)), band[0]
    s_top, d_top, d_bot0, gys = band[1], None, None, {}
    for r in sorted(rowinfo):
        oy, ox_ = rowinfo[r]['oy'], sorted(rowinfo[r]['ox'])
        if vert:
            sy = (snap(oy + sb[1]), snap(oy + sb[3]))
            c.rect('metal4', (xs_lane[0], sy[0], snap(ox_[-1] + sb[2]), sy[1]))
            ds = (snap(ox_[0] + db[0] - 0.1), snap(oy - 0.85), dlane[1], snap(oy - 0.47))
            c.rect('metal2', (ds[0], snap(oy + db[1]), dlane[1], snap(oy + db[3])))
            c.stack('metal2', 'metal4', ds)
            yg = snap(oy + wr + P_('gate_line_clear'))
            for ox in ox_:
                gx = snap(ox + 0.2)
                c.rect('metal3', (gx - 0.15, snap(oy + g['terms']['G'][1][1]), gx + 0.15, yg + 0.15))
            gys[r] = (yg, snap(ox_[-1] + 0.35))
        else:
            # R90: S plate x' [-sb3, -sb1], y' [sb0, sb2]; D bar x' [-db3, -db1] (0.47..0.59), y' [db0, db2]
            ymid = snap((db[0] + db[2]) / 2.0)
            # straps at most 1.4 um tall: under the wide-metal width (Mx.S.3 / M6.S.4 to the rails)
            # (0.15 apart: Mx.S.2 0.12 for lines over 0.2 um with a parallel run over 0.38 um)
            sy = (snap(oy + sb[0]), snap(oy + min(ymid - 0.08, sb[0] + 1.4)))
            dy = (snap(oy + max(ymid + 0.08, db[2] - 1.4)), snap(oy + db[2]))
            if dy[1] - dy[0] < 0.4 or sy[1] - sy[0] < 0.4:
                raise ValueError('%s: switch nf %d too short for the horizontal S / D straps' % (b['name'], nr))
            # S strap M4..M6 (via arrays only right of the lane: overlapping arrays are VIAx.S / W)
            sx1 = snap(ox_[-1] - sb[1])
            for lay in slay:
                c.rect(lay, (xs_lane[0], sy[0], sx1, sy[1]))
            c.via_array((snap(xs_lane[1] + 0.15), sy[0], sx1, sy[1]), ('metal4', 'local6'))
            for ox in ox_:
                # D: M2..M3 along the whole D bar, M3..M5 above the S strap (which crosses the lower part on M4);
                # 1.38 wide (under the wide-metal width: M2 / M3.S.3 to the gate ring 0.2 away), M4 / M5 to 2.45
                dx = (snap(ox - db[3]), snap(ox + 1.85))
                c.stack('metal2', 'metal3', (dx[0], snap(oy + db[0]), dx[1], dy[1]))
                c.stack('metal3', 'local5', (dx[0], snap(sy[1] + 0.16), dx[1], dy[1]))    # 0.16 above the S strap (M4)
                c.rect('metal4', (dx[0], dy[0], snap(ox + 2.45), dy[1]))
            dx0 = snap(ox_[0] - db[3])
            c.rect('local5', (dx0, dy[0], dlane[1], dy[1]))
            c.rect('local6', (dx0, dy[0], dlane[1], dy[1]))
            c.via('via_local6', (dx0, dy[0], snap(dlane[0] - 0.15), dy[1]))
            yg = snap(oy + gtop + 0.45)
            for ox in ox_:
                gx = snap(ox - wr / 2.0)
                c.rect('metal3', (gx - 0.15, snap(oy + gtop - 0.18), gx + 0.15, yg + 0.15))
            gys[r] = (yg, snap(ox_[-1] - wr / 2.0 + 0.15))
            ds = (None, dy[0], None, dy[1])
        s_top = max(s_top, sy[1])
        d_top = ds[3] if d_top is None else max(d_top, ds[3])
        d_bot0 = ds[1] if d_bot0 is None else min(d_bot0, ds[1])
    # S lane + its join to the P bus (MINUS of the P caps, net2)
    for lay in slay:
        c.rect(lay, (snap(pbus1 - 0.2), band[0], xs_lane[1], band[1]))
    if vert:
        c.rect('metal4', (xs_lane[0], band[0], xs_lane[1], s_top))
    else:
        c.stack('metal4', 'local6', (xs_lane[0], band[0], xs_lane[1], s_top))
    bus((pbus0, band[0], pbus1, band[1]), (snap(pbus1 - 0.6), pbus1))
    # D lane + the N bus (MINUS of the N caps, net1)
    if vert:
        c.rect('metal4', (dlane[0], min(band[0], d_bot0), dlane[1], max(band[1], d_top)))
        bus((dlane[0], band[0], max(nbus1, dlane[1]), band[1]), (snap(-pbus1), snap(-pbus1 + 0.6)))
    else:
        c.stack('local5', 'local6', (dlane[0], band[0], dlane[1], d_top))
        bus((dlane[0], band[0], max(nbus1, dlane[1]), band[1]), (snap(-pbus1), snap(-pbus1 + 0.6)))
        c.stack('metal2', 'metal4', (net1_x[0], band[0], dlane[1], band[1]))
    # supplies of the rows above the first: local M6 rails + M7 straps at the slot's left edge
    if rows > 1:
        xv = {'VDD': (snap(sl + 0.25), snap(sl + 0.55)), 'VSS': (snap(sl + 0.85), snap(sl + 1.15))}
        top_r = max(rowinfo)
        for net, (y1, y2), lo in (('VSS', (s1, s2), 'VSS'), ('VDD', (d1, d2), 'VDD')):
            xa, xb = xv[net]
            c.rect('top-2', (xa, y1, xb, snap(y2 + top_r * pitch)))
            for r in sorted(rowinfo):
                ya, yb = snap(y1 + r * pitch), snap(y2 + r * pitch)
                if r > 0:
                    c.rect('local6', (snap(sl + 0.2), ya, snap(sr - 0.2), yb))
                c.via('via_top-2', (xa, ya, xb, yb))

    def gate(yl):
        ytop = max(v[0] for v in gys.values())
        c.rect('metal3', vbar(xg, yl - 0.15, ytop + 0.15, 0.3))
        for r, (yg, xe) in gys.items():
            c.rect('metal3', (xg - 0.15, yg - 0.15, xe, yg + 0.15))
    return {'oxs': oxs, 'net1_x': net1_x, 'net1_top': net1_top, 'xg': xg, 'gate': gate}


WIDE_SPACE = 0.5         # Mx.S.3: a plate wider than 1.5 um keeps 0.5 um to another net (parallel run > 0.4)


def _direct_route(c, b, oxs, X2, sb, db, sy, pbus0, pbus1, wr):
    """api 1.13 ``sca.bottom_route = direct`` (differential MOM bit, one row of vertical copies): bottom-plate routes,
    cap pad -> switch, both sides with the same plate geometry (docs/LAYOUT.md "Bottom-plate route").

    P (S): the S band (pcell S plates, M4; RF pcell interior is ideal in the xcell extraction) and an M4..M7 plate from
    the P cap pad (overlapping it below the cap body) to the S band. N (D, the pcell's 0.12 um drain bar under the
    fingers): a drain strip M2..M5 (0.47..0.84 um below the MOS origin) along every copy; under the copy nearest the N cap
    (it carries every copy's current) a lower collector M2..M5 down to 1.85 um below the origin and M6 / M7 over the
    device bottom (0.65 below .. 0.1 above the origin, 0.5 below the S band); the mirrored M4..M7 plate; M3..M5 blocks
    from the collector bottom up into the N plate and under the N cap pad (no M6: the rails; no gate line on the N side).
    Plates start 0.5 above the VSS rail (wide-metal spacing to the rails and the ring ties); via arrays of one level never
    overlap."""
    Y0_ = Y0
    ox0, oxl = oxs[0], oxs[-1]
    (s1, s2), _ = rails_y()
    ybot = snap(s2 + WIDE_SPACE)                         # plates: 0.5 above the VSS rail / ring-tie stacks
    ytop = snap(sy[1])                                   # S band top (both plates span the same height)
    pad_top = snap(Y0_ + 0.8)                            # MINUS pad band top (pad M1..M7 3.52..4.32)
    lay = ('metal4', 'local5', 'local6', 'top-2')
    # P: S band (M4) + the plate
    sx0, sx1 = snap(ox0 + sb[0]), snap(oxl + sb[2])
    c.rect('metal4', (sx0, sy[0], sx1, sy[1]))
    body_r = snap(pbus1 - 0.79)                          # P cap body right edge (footprint = body + 0.79)
    px0 = snap(pbus1 + 0.2)
    pxe = snap(ox0 + db[0] - 0.1 - WIDE_SPACE)           # 0.5 left of the drain strip (N net)
    for L in lay:
        c.rect(L, (pbus0, ybot, pbus1, pad_top))         # under the MINUS pad
        c.rect(L, (snap(body_r - 1.0), ybot, px0, pad_top))
        c.rect(L, (px0, ybot, pxe, ytop))
    c.rect('metal4', (px0, snap(sy[0]), snap(sx0 + 0.1), ytop))      # joins the S band above the drain strip
    if pxe - 0.2 - px0 >= 0.5:
        c.via_array((px0, ybot, snap(pxe - 0.2), ytop), ('metal4', 'top-2'))
    # N: drain strip, collector at the nearest copy
    nx0 = snap(max(oxl + X2 - 0.95, oxl + sb[2] + WIDE_SPACE))   # N plate inner edge (round-2 riser x; 0.5 from the S band)
    nx1 = snap(-pbus1 - 0.2)
    dx0 = snap(ox0 + db[0] - 0.1)
    dxe = snap(nx0 + 1.0)
    ys_ = (snap(Y0_ - 0.84), snap(Y0_ - 0.47))
    yl_ = (snap(Y0_ - 1.85), snap(Y0_ - 0.84))
    ym = snap(Y0_ - 0.65)
    yd_top = snap(Y0_ + min(0.1, sb[1] - WIDE_SPACE))
    logic = bool(b['g'].get('logic'))
    lo = 'metal3' if logic else 'metal2'                          # logic switch: its drain bar is the only M2 (VIA1.R.2 / R.3)
    lays = ('metal3', 'metal4', 'local5') if logic else ('metal2', 'metal3', 'metal4', 'local5')
    for L in lays:
        c.rect(L, (dx0, ys_[0], dxe, ys_[1]))
    c.rect('metal2', (dx0, snap(Y0_ + db[1]), dxe, snap(Y0_ + db[3])))
    c.via_array((dx0, ys_[0], snap(nx0 - 0.2), ys_[1]), (lo, 'local5'))
    if logic:
        c.via('via2', (dx0, snap(Y0_ + db[1]), snap(nx0 - 0.2), ys_[1]))
    a = snap(oxl + db[0] - 0.1)
    for L in lays:
        c.rect(L, (a, yl_[0], dxe, yl_[1]))
    c.via_array((a, yl_[0], snap(nx0 - 0.2), snap(yl_[1] - 0.1)), (lo, 'local5'))
    if not b.get('bus8'):                                # (bus8: M6 / M7 along every copy, _bus8)
        for L in ('local6', 'top-2'):
            c.rect(L, (a, ym, dxe, yd_top))
        c.via_array((a, ym, snap(nx0 - 0.2), ys_[1]), ('local5', 'local6'))
        c.via_array((a, ym, snap(nx0 - 0.2), yd_top), ('local6', 'top-2'))
    # N plate (mirror of the P plate) + the M3..M5 blocks under it and under the N cap pad
    for L in lay:
        c.rect(L, (nx1, ybot, snap(-pbus0), pad_top))
        c.rect(L, (nx0, ybot, nx1, ytop))
    if nx1 - nx0 >= 0.5:
        c.via_array((nx0, snap(ybot + 0.1), nx1, ytop), ('metal4', 'top-2'))
    # M2..M5 block from the collector bottom up into the N plate, over the whole gap up to the cap body edge (not under
    # the pad: merged with the pad band it would be a wide polygon 0.3 um below the MOM body, Mx.S.3)
    yb = snap(ybot + 0.4)
    nbody = snap(-pbus1 + 0.79)
    for L in ('metal3', 'metal4', 'local5'):
        c.rect(L, (snap(nx0 - 0.5), yl_[0], nbody, yb))
    if not logic:
        c.rect('metal2', (snap(nx0 - 0.5), yl_[0], nbody, yl_[1]))
        c.via_array((snap(nx0 + 0.2), yl_[0], snap(nbody - 0.2), snap(yl_[1] - 0.1)), ('metal2', 'metal3'))
    # under the N cap pad: M2 fingers (1.4 um wide, 0.3 apart: no polygon over 1.5 um there) from the collector level up
    # into the pad (MOM M2 fingers start 0.68 above the pad), joined at the bottom by an M2 bar
    xf, xend = nbody, snap(-pbus0 - 1.0)
    if not logic:
        c.rect('metal2', (snap(nx0 - 0.5), yl_[0], xend, snap(yl_[0] + 0.4)))
    while not logic and xf + 1.4 <= xend + 1e-6:
        c.rect('metal2', (xf, yl_[0], snap(xf + 1.4), snap(Y0_ + 0.4)))
        xf = snap(xf + 1.7)
    c.via_array((snap(nx0 + 0.2), yl_[0], snap(nbody - 0.2), snap(ybot - 0.1)), ('metal3', 'local5'))
    if b.get('bus8'):
        _bus8(c, oxs, sb, db, sy, pbus0, pbus1, px0, pxe, nx0, nx1, dx0, ys_, ym, yd_top, b['H'])


def _bus8(c, oxs, sb, db, sy, pbus0, pbus1, px0, pxe, nx0, nx1, dx0, ys_, ym, yd_top, H):
    """api 1.17 ``sca.bottom_bus = m8`` on a multi-copy bit (layout validation: the far copies of hz B3 saw 0.69 / 2.54 ohm through
    one-ended S / D bars): every copy fed in parallel through M8 (0.02 ohm/sq).

    P: the S band gets M5..M7 (via arrays over its length) and an M8 plate over it (VIA7), which runs down the P gap
    (over the P plate, VIA7) and along the P cap pad (VIA7 onto the pad's M7). N: M6 along every copy (0.65 below ..
    0.1 above the MOS origin) and M7 on it, an M8 bus under the copies (1.0 um up to 1.5 below the P plate, VIA7
    all along) into the N gap and along the N cap pad. The two M8 shapes keep 1.5 um (M8.S.3, wide M8)."""
    Y0_ = Y0
    ox0, oxl = oxs[0], oxs[-1]
    pad_bot, pad_top = snap(Y0_), snap(Y0_ + 0.8)
    body_r = snap(pbus1 - 0.79)
    sx0, sx1 = snap(ox0 + sb[0]), snap(oxl + sb[2])
    # P: S band M5..M7 + joins over the gap plate
    c.stack('metal4', 'top-2', (sx0, sy[0], sx1, sy[1]))
    for L in ('local5', 'local6', 'top-2'):
        c.rect(L, (px0, snap(sy[0]), snap(sx0 + 0.1), snap(sy[1])))
    # P M8: feed over the pad, riser in the gap, plate over the S band
    pr = snap(dx0 - 1.5)                                  # 1.5 left of the N M8 bus
    p8b = snap(sy[0] + 1.0)                               # plate bottom: 1 um into the S band (room for the N bus)
    p8t = snap(min(sy[1] + 4.0, H - 1.0))                 # and 4 um up over the copies (taller plates move the
    # xcell pin points of the RF pcells in the xRC netlist: kept at the height where they stay those of r12 / r13-pre)
    p8 = [(pbus0, pad_bot, pr, pad_top), (px0, pad_bot, pr, p8t), (px0, p8b, snap(sx1 - 0.1), p8t)]
    for box in p8:
        c.rect('top-1', box)
    c.via('via_top-1', (pbus0, pad_bot, body_r, pad_top))
    if min(pxe, pr) - 0.2 - px0 >= 0.6:
        c.via('via_top-1', (px0, snap(pad_bot + 0.1), snap(min(pxe, pr) - 0.2), snap(sy[1])))
    c.via('via_top-1', (sx0, p8b, snap(sx1 - 0.1), snap(sy[1])))
    # N: M6 / M7 strips along every copy, M8 bus under the copies, into the gap and along the N pad
    y7 = ym                                              # M7 as M6 (over the rails it cost 3 fF on B3 for 0.06 ohm)
    xe = snap(nx0 + 1.0)
    c.rect('local6', (dx0, ym, xe, yd_top))
    c.rect('top-2', (dx0, y7, xe, yd_top))
    c.via_array((dx0, ym, snap(nx0 - 0.2), ys_[1]), ('local5', 'local6'))
    c.via_array((dx0, ym, snap(nx0 - 0.2), yd_top), ('local6', 'top-2'))
    yb0, yb1 = 1.0, snap(p8b - 1.5)                       # M8.S.3 (wide M8) to the P plate
    nf = snap(sx1 + 1.5)                                  # N M8 in the gap: 1.5 right of the P plate
    for box in ((dx0, yb0, snap(-pbus0), yb1), (max(nf, nx0), yb0, snap(-pbus0), max(pad_top, yb1))):
        c.rect('top-1', box)
    c.via('via_top-1', (snap(dx0 + 0.1), y7, snap(nx0 - 0.2), min(yb1, yd_top)))
    c.via('via_top-1', (snap(max(nf, nx0) + 0.1), snap(Y0_ - 0.4), snap(-pbus1 - 0.3), pad_top))
    c.via('via_top-1', (snap(-pbus1 + 0.79), pad_bot, snap(-pbus0), pad_top))


def _direct_route_single(c, b, oxs, X2, sb, db, sy, pbus0, pbus1, xg, x_max=None):
    """api 1.20 ``sca.bottom_route = direct`` on a single-ended bit (CT_AUX: CP on the left, the switch drain is the
    bottom plate, its source goes to the N rail): the caps sit next to the switch (plan ``cap_dx``) and the drain is
    routed like the N side of a differential bit, mirrored to the left: drain strip M2..M5 under the D bars (M2 / M3 only
    right of the gate lane at ``xg``), a lower collector M2..M5 under the copy, M6 / M7 over the device bottom, an M4..M7
    plate in the cap-to-switch gap (0.5 from the S band, 0.5 above the VSS rail) overlapping the cap pad band, and an
    M4 / M5 block from the collector level up into the plate (clear of the gate lane, M3, and the ring ties)."""
    Y0_ = Y0
    ox0, oxl = oxs[0], oxs[-1]
    (s1, s2), _ = rails_y()
    ybot = snap(s2 + WIDE_SPACE)
    ytop = snap(sy[1])
    pad_top = snap(Y0_ + 0.8)
    body_r = snap(pbus1 - 0.79)
    px0 = snap(pbus1 + 0.2)
    pxe = snap(ox0 + sb[0] - WIDE_SPACE)                 # 0.5 left of the S band (RTN)
    lay = ('metal4', 'local5', 'local6', 'top-2')
    for L in lay:
        c.rect(L, (pbus0, ybot, pbus1, pad_top))
        c.rect(L, (snap(body_r - 1.0), ybot, px0, pad_top))
        c.rect(L, (px0, ybot, pxe, ytop))
    if pxe - 0.2 - px0 >= 0.5:
        c.via_array((px0, ybot, snap(pxe - 0.2), ytop), ('metal4', 'top-2'))
    de = snap(oxl + db[2] + 0.1)                          # drain bar end
    if x_max is not None:
        de = min(de, x_max)                               # clear of the bank's N rail (M7 at the slot's right edge)
    ys_ = (snap(Y0_ - 0.84), snap(Y0_ - 0.47))
    yl_ = (snap(Y0_ - 1.85), snap(Y0_ - 0.84))
    ym = snap(Y0_ - 0.65)
    yd_top = snap(Y0_ + min(0.1, sb[1] - WIDE_SPACE))
    x23 = snap(xg + 0.15 + 0.3)                           # M2 / M3 of the strip start right of the gate lane
    vx = snap(max(pxe + 0.2, x23))                        # strip via arrays right of the plate's
    for L in ('metal4', 'local5'):
        c.rect(L, (px0, ys_[0], de, ys_[1]))
    logic = bool(b['g'].get('logic'))
    lo = 'metal3' if logic else 'metal2'                          # logic switch: its drain bar is the only M2 (VIA1.R.2 / R.3)
    for L in (('metal3',) if logic else ('metal2', 'metal3')):
        c.rect(L, (x23, ys_[0], de, ys_[1]))
    a = min(snap(ox0 + db[0] - 0.1), snap(de - 0.22))
    # Extend only M2 when the upper-metal clearance leaves the drain landing disconnected.
    drain_end = snap(oxl + db[2]) if de <= snap(oxl + db[0]) else de
    c.rect('metal2', (a, snap(Y0_ + db[1]), drain_end, snap(Y0_ + db[3])))
    if de - vx >= 0.5:
        c.via_array((vx, ys_[0], de, ys_[1]), (lo, 'local5'))
        if logic:
            c.via('via2', (vx, snap(Y0_ + db[1]), de, ys_[1]))
    lays = ('metal3', 'metal4', 'local5') if logic else ('metal2', 'metal3', 'metal4', 'local5')
    # Below the upper drain strip, the supply tie stack of each following
    # copy interrupts the collector lane. Drop only inside each copy.
    collectors = [(snap(ox + db[0] - 0.1), min(snap(ox + db[2] + 0.1), de)) for ox in oxs[:-1]]
    collectors.append((a if len(oxs) == 1 else snap(oxl + db[0] - 0.1), de))
    for left, right in collectors:
        for layer in lays:
            c.rect(layer, (left, yl_[0], right, yl_[1]))
        c.via_array((left, yl_[0], right, snap(yl_[1] - 0.1)), (lo, 'local5'))
    if logic and de - vx < 0.5:
        c.rect('metal3', (a, yl_[0], de, snap(Y0_ + db[3])))
        c.via('via2', (a, snap(Y0_ + db[1]), de, snap(Y0_ + db[3])))
    for L in ('local6', 'top-2'):                                # overlaps the plate by 1 um only: a longer run would make the
        c.rect(L, (snap(max(px0, pxe - 1.0)), ym, de, yd_top))   # merged plate a wide polygon 0.35 above the rail
    if de - vx >= 0.5:
        c.via_array((vx, ym, de, ys_[1]), ('local5', 'local6'))
        c.via_array((vx, ym, de, yd_top), ('local6', 'top-2'))
    if b.get('bus8'):
        # The single-ended bank has only the drain-side bottom plate. Run its
        # M8 bus over the distributed drain contacts and up to the MOM pad.
        pad_bot = snap(Y0_)
        # Clear the adjacent M8 return bus; the M4–M7 collector still reaches its original edge.
        m8_end = min(de, snap(x_max - 0.2)) if x_max is not None else de
        c.rect('top-1', (px0, 1.0, m8_end, max(yd_top, pad_bot)))
        c.rect('top-1', (pbus0, pad_bot, pxe, pad_top))
        c.rect('top-1', (px0, 1.0, pxe, pad_top))
        c.via('via_top-1', (vx, ym, m8_end, yd_top))
        c.via('via_top-1', (pbus0, pad_bot, body_r, pad_top))
    # M4 / M5 block from the collector level up into the plate (the gate line M3 runs under it at 1.2..1.5)
    bx1 = snap(ox0 - 1.4 - WIDE_SPACE)
    if bx1 - px0 >= 0.6:
        for L in ('metal4', 'local5'):
            c.rect(L, (px0, yl_[0], bx1, snap(ybot + 0.4)))
        c.via_array((px0, yl_[0], bx1, snap(ys_[0] - 0.1)), ('metal4', 'local5'))


def ctb_cell(ctx, suffix, phys, inv, pl, k, bank='CT_MAIN'):
    """One bit cell drawn from plan ``pl`` (bit k)."""
    single = pl['single']
    P_ = lambda n: _P(n, bank)
    b = pl['bits'][k]
    u, msw, g, cp = b['unit'], b['msw'], b['g'], b['cp']
    cn = None if single else dev(phys, 'CN')
    c = ctx.new(ctx.cellname(suffix))
    H, wr, X2, nsw = b['H'], msw['w'], b['X2'], b['nsw']
    xi, xo = pl['xi'], pl['xo']
    dg = P_('dnw_gap')
    y_m = snap(Y0 - 2.6)
    h, pitch = u['h'], b['pitch_m']
    (s1, s2), (d1, d2) = rails_y()
    kind = u['kind']
    mom = kind == 'mom'
    m = b['m']
    C = pl['C']
    slots = [(r, j) for r in range(b['rows']) for j in range(C)][:m]
    sides = [('P', 1)] if single else [('P', 1), ('N', -1)]
    names = {'P': [cp['name'] if m == 1 else '%s_%d' % (cp['name'], i) for i in range(m)]}
    if not single:
        names['N'] = [cn['name'] if m == 1 else '%s_%d' % (cn['name'], i) for i in range(m)]
    ucell = unit_cell(ctx, kind, cp, {'PLUS': 'P', 'MINUS': 'net2', 'BULK': 'VSS'})

    def mir(box, sgn):
        return box if sgn > 0 else (snap(-box[2]), box[1], snap(-box[0]), box[3])
    if mom:
        bus_info = _caps_mom(c, b, pl, u, ucell, slots, sides, names, mir, P_)
    else:
        bus_info = _caps_mim(c, b, pl, u, ucell, slots, sides, names, mir, P_, suffix)
    band = bus_info['band']
    pbus0, pbus1, nbus1 = bus_info['P'][0], bus_info['P'][1], bus_info.get('N', (None, None))[1]

    def bus(box, tie=None):
        if mom:
            # M4 / M5 / M6 rects: the MOM pads (M1..M7 stacks) join them; one via stack at the inner end (off the pads:
            # via arrays over the pads' own arrays would collide, VIAx.S)
            for lay in ('metal4', 'local5', 'local6'):
                c.rect(lay, box)
            if tie is not None:
                c.stack('metal4', 'local6', (tie[0], box[1], tie[1], box[3]))
        else:
            c.rect('metal3', box)
            c.rect('metal4', box)
    # ---------------------------------------------------------------- switch copies
    sb, db, gb = g['terms']['S'][1], g['terms']['D'][1], g['terms']['G'][1]
    sl = b['sw_left']
    fx = None
    if not b['sw']['legacy']:
        # api 1.6: rotated copies and / or copies in rows and columns (docs/LAYOUT.md "Array freedom")
        fx = _switch_free(c, b, pl, bus_info, bus, P_)
        oxs, dbx = fx['oxs'], fx['net1_x']
        ox0 = oxs[0]
    else:
        oxs = [snap(sl + 2.48 + j * (X2 + 2.48 + dg)) for j in range(nsw)]
        for j, ox in enumerate(oxs):
            name = msw['name'] if nsw == 1 else '%s_%d' % (msw['name'], j)
            if g.get('logic'):
                pcells.draw_logic_switch(c, name, msw, ox, Y0, rails_y())
            else:
                c.pcell(name, pcells.cell('nmos'), mos_params(msw), ox, Y0)
                nmos_ties(c, ox, g)
        ox0, oxl = oxs[0], oxs[-1]
        sy = (Y0 + sb[1], Y0 + sb[3])
        dbx = (snap(oxl + X2 - 0.95), snap(oxl + X2 + 0.1))
        if single and b.get('direct'):
            # api 1.20 direct route of a single-ended bit (the bottom plate is the drain side, caps on the left)
            xg = snap(sl - 0.6)
            xn = (snap(-dg / 2.0 - 0.95), snap(-dg / 2.0 - 0.45))
            _direct_route_single(c, b, oxs, X2, sb, db, sy, pbus0, pbus1, xg, x_max=snap(xn[0] - 0.3))
            sca.return_sources(c, oxs, sb, sy, xn)
        elif single:
            # D (net1): D line (M2) -> stack left of the switch -> M4 riser to the band -> bus to the P caps
            st = (snap(ox0 - 2.4), Y0 - 0.80, snap(ox0 - 1.55), Y0 - 0.30)
            c.rect('metal2', (st[0], Y0 + db[1], snap(oxl + db[2]), Y0 + db[3]))
            if mom:
                # D strap (audit I-6): M2 0.38 um from the stack to the copies, M2..M4 stack under the D bars
                c.rect('metal2', (st[0], Y0 - 0.80, snap(ox0 + db[0]), Y0 - 0.47))
                c.stack('metal2', 'metal4', (snap(ox0 + db[0] - 0.1), Y0 - 0.85, snap(oxl + db[2]), Y0 - 0.47))
            c.stack('metal2', 'metal4', st)
            c.rect('metal4', (st[0], st[1], st[2], band[1]))
            bus((pbus0, band[0], st[2], band[1]), (snap(pbus1 - 0.6), pbus1))
            # S (N) -> M4 line through every copy -> N rail stack (M4..M7) at the slot's right edge
            xn = (snap(-dg / 2.0 - 0.95), snap(-dg / 2.0 - 0.45))
            sca.return_sources(c, oxs, sb, sy, xn)
        elif b.get('direct'):
            _direct_route(c, b, oxs, X2, sb, db, sy, pbus0, pbus1, wr)
        else:
            # S (net2) -> M4 to the P bus; D (net1) -> M2 line -> stack right of the switch -> M4 riser -> N bus
            c.rect('metal4', (snap(ox0 + sb[0]), sy[0], snap(oxl + sb[2]), sy[1]))
            if mom:
                # bus band -> S bar: a plate outside the switch bbox, then the S band inside it (0.5 from the ring-tie
                # stacks: M4.S.3 for a plate over 1.5 um)
                c.rect('metal4', (snap(pbus1 - 0.2), band[0], sl, max(band[1], sy[1])))     # 0.59 from col0's body (M4.S.3)
                c.rect('metal4', (snap(sl - 0.5), sy[0], snap(ox0 + sb[0] + 0.1), sy[1]))
            else:
                c.rect('metal4', (bus_info['P'][2], sy[0], snap(ox0 + sb[0] + 0.1), sy[1]))
            bus((pbus0, band[0], pbus1, band[1]), (snap(pbus1 - 0.6), pbus1))
            c.rect('metal2', (snap(ox0 + db[0] - 0.1), Y0 + db[1], dbx[1], Y0 + db[3]))
            if mom:
                # D strap (audit I-6): the pcell D bar is a 0.12 um M2 line; an M2..M4 stack (via arrays all along) under
                # it over the whole switch row carries the drain current on three layers to the riser (MIM: the gate
                # line runs at Y0 - 0.68 on M3, keep the old single stack there)
                c.stack('metal2', 'metal4', (snap(ox0 + db[0] - 0.1), Y0 - 0.85, dbx[1], Y0 - 0.47))
            else:
                c.stack('metal2', 'metal4', (dbx[0], Y0 - 0.85, dbx[1], Y0 - 0.47))
            c.rect('metal4', (dbx[0], Y0 - 0.85, dbx[1], band[1]))
            bus((dbx[0], band[0], max(nbus1, dbx[1]), band[1]), (snap(-pbus1), snap(-pbus1 + 0.6)))
    # ---------------------------------------------------------------- control zone (left of the array core and the leg)
    rb = b['rb']
    rl, rw = rb['l'], rb['w']
    x_r = pl['x_r']
    xj = snap(pl['x_lo'] - P_('net2_jog'))          # between the resistor pads and the zone edge (old strip geometry)
    yc = snap((band[0] + band[1]) / 2.0) if mom else snap(Y0 + wr / 2.0)
    y_lo, yg = b['y_lo'], b['yg']
    x_sw = b['x_sw']
    y_t = None
    if single:
        draw_resistor(c, rb, x_r, y_lo, 'MY', name='RBN')
        # net1: RBN.MINUS -> M1..M4 -> M4 jog -> bus band (M4) -> the bus
        c.rect('metal1', (x_r - 0.12, y_lo - 0.2, x_r + 0.35, y_lo + 0.2))
        c.stack('metal1', 'metal4', (x_r - 0.12, y_lo - 0.15, x_r + 0.35, y_lo + 0.15))
        c.rect('metal4', (x_r + 0.05, y_lo - 0.15, xj + 0.15, y_lo + 0.15))
        if abs(y_lo - yc) > 1e-6:
            c.rect('metal4', vbar(xj, y_lo, yc, 0.3))
        c.rect('metal4', (xj - 0.15, yc - 0.15, pbus0 + 0.3, yc + 0.15))
        x_inv, x_L, y_in, xo5 = sca.strip_inverter(c, inv, x_sw, (y_lo - 0.45, max(y_lo + 0.45, inv.notes['y_in'] + 0.15)), None, bank)
    else:
        rbp = dev(phys, 'RBP')
        if abs(rb['w'] - rbp['w']) > 1e-9 or abs(rb['l'] - rbp['l']) > 1e-9:
            raise ValueError('%s layout assumes RBP and RBN of equal size' % suffix)
        y_hi = snap(y_lo + resistor_height(rbp) + 0.44 + 1.2)
        draw_resistor(c, rbp, x_r, y_lo, 'MY', name='RBP')
        draw_resistor(c, rb, x_r, y_hi, 'MY', name='RBN')
        x1r = (snap(dbx[1] - 0.3), dbx[1])
        sca.res_minus_pad(c, x_r, y_hi)
        if mom:
            # net1 (MOM: nothing below M8 may cross a cap body): RBN pad -> M2 jog right of the pad -> down under the
            # rails -> M2 line under the P caps and the switch -> riser right of the switch to the D stack
            yn, xn1 = MOM_NET1_Y, snap(x_r + 0.7)
            c.rect('metal2', (x_r + 0.05, y_hi - 0.15, xn1 + 0.15, y_hi + 0.15))
            c.rect('metal2', vbar(xn1, y_hi, yn, 0.3))
            c.rect('metal2', (xn1 - 0.15, yn - 0.15, x1r[1], yn + 0.15))
            c.rect('metal2', (x1r[0], yn - 0.15, x1r[1], Y0 - 0.47 if fx is None else fx['net1_top']))
        else:
            # net1: M2 riser right of the switch -> top channel (above this bit's caps, below the next bit's) -> RBN
            y_top_m = y_m + (b['rows'] - 1) * pitch + h
            y_t = snap(min((y_top_m + H + y_m) / 2.0, H - 0.5))
            if y_t - 0.15 < y_top_m + 0.2:
                ctx.limit('%s: net1 track at y %.2f runs under the cap plates (thickness %.2f)' % (suffix, y_t, H))
            c.rect('metal2', (x1r[0], Y0 - 0.85, x1r[1], y_t + 0.15))
            c.rect('metal2', (x_r + 0.05, y_t - 0.15, x1r[1], y_t + 0.15))
            c.rect('metal2', (x_r + 0.05, min(y_hi, y_t) - 0.15, x_r + 0.35, max(y_hi, y_t) + 0.15))
        # net2: RBP.MINUS -> M1..M4 -> M4 jog -> band height -> the P bus
        c.rect('metal1', (x_r - 0.12, y_lo - 0.2, x_r + 0.35, y_lo + 0.2))
        c.stack('metal1', 'metal4', (x_r - 0.12, y_lo - 0.15, x_r + 0.35, y_lo + 0.15))
        c.rect('metal4', (x_r + 0.05, y_lo - 0.15, xj + 0.15, y_lo + 0.15))
        if abs(y_lo - yc) > 1e-6:
            c.rect('metal4', vbar(xj, y_lo, yc, 0.3))
        c.rect('metal4', (xj - 0.15, yc - 0.15, pbus0 + 0.3, yc + 0.15))
        x_inv, x_L, y_in, xo5 = sca.strip_inverter(c, inv, x_sw, (y_lo - 0.45, y_hi + 0.45), None, bank)
    # INV.OUT -> M5 riser -> one M3 gate line along the copies, one drop per copy
    if fx is not None:
        yl, xg = MOM_GATE_Y, fx['xg']
        c.rect('local5', (xo5 - 0.15, yl - 0.15, xo5 + 0.15, Y0 - 0.38))
        c.stack('metal3', 'local5', (xo5 - 0.15, yl - 0.15, xo5 + 0.15, yl + 0.15))
        c.rect('metal3', (xo5 - 0.15, yl - 0.15, xg + 0.15, yl + 0.15))
        fx['gate'](yl)
    elif mom:
        # MOM: the gate line runs under the rails to a riser just left of the switch slot, then over the switch
        yl, xg = MOM_GATE_Y, snap(b['sw_left'] - 0.6)
        c.rect('local5', (xo5 - 0.15, yl - 0.15, xo5 + 0.15, Y0 - 0.38))
        c.stack('metal3', 'local5', (xo5 - 0.15, yl - 0.15, xo5 + 0.15, yl + 0.15))
        c.rect('metal3', (xo5 - 0.15, yl - 0.15, xg + 0.15, yl + 0.15))
        c.rect('metal3', vbar(xg, yl - 0.15, yg + 0.15, 0.3))
        c.rect('metal3', (xg - 0.15, yg - 0.15, snap(oxl + 0.35), yg + 0.15))
        for ox in oxs:
            gx = snap(ox + 0.2)
            c.rect('metal3', (gx - 0.15, Y0 + gb[1], gx + 0.15, yg + 0.15))
    else:
        for ox in oxs[:-1]:
            gx = snap(ox + 0.2)
            c.rect('metal3', (gx - 0.15, Y0 + gb[1], gx + 0.15, yg + 0.15))
        sca.gate_lines(c, xo5, snap(oxl + 0.2), [(Y0 + gb[1], yg)], Y0 - 0.68)
    # ---------------------------------------------------------------- rails, ports, notes
    if single:
        sca.strip_ports(c, x_L, snap(oxl + 0.3), y_in, rails_y())
        c.port('N', 'top-2', (xn[0], sy[0], xn[1], sy[1]), role='dc')
    else:
        sca.strip_ports(c, x_L, pl['x_right'], y_in, rails_y())
    c.notes.update(H=H, x_L=x_L, y_in=y_in, xi=xi, xo=xo, shift=pl.get('shift', 0.0), tab_in=None, x_inv=x_inv, y_net1=y_t, rows=b['rows'],
                   cols=min(C, m), mims=m, switch_copies=nsw, ox_m=ox0, x_right=pl['x_right'], core_left=pl['core_left'])
    if single:
        c.notes['xn'] = xn
    return c


def ct_bits_cell(ctx, phys_ct, bits, ended='diff', bank='CT_MAIN', strip_x=None):
    """Bit cells stacked MSB on top, abutting; ports N P B<k> VDD VSS (bits: [(k, inst name, cell)]).

    The M9 leg segment(s) run over the whole bank (the bits' contact bars cross them). single: P leg + the N rail (M7)."""
    single = ended == 'single'
    c = ctx.new(ctx.cellname(bank))
    order = sorted(bits, key=lambda t: -t[0])
    x_L = min(cell.notes['x_L'] for _, _, cell in order)
    if strip_x is not None:
        x_L = min(x_L, strip_x)
    xbus = sca.bus_x(x_L, ['B%d' % k for k, _, _ in sorted(bits)], bank)
    top = snap(sum(cell.notes['H'] for _, _, cell in order))
    (s1, s2), (d1, d2) = rails_y()
    y = top
    ys = []
    for k, name, cell in order:
        y = snap(y - cell.notes['H'])
        ys.append(y)
        c.inst(name, cell, 0.0, y)
        b = 'B%d' % k
        xl = cell.notes['x_L']
        sca.bit_tap(c, xbus[b], y, xl, cell.notes['y_in'], bank, m4=not single)
        if xl > x_L + 1e-6:
            c.rect('local6', (x_L, y + s1, xl + 0.6, y + s2))
            c.rect('local6', (x_L, y + d1, xl + 0.6, y + d2))
    sca.bit_buses(c, xbus, top, bank)
    xv = sca.rail_x(x_L, bank)
    sca.supply_rails(c, xv, top, ys, rails_y())
    xi, xo = order[0][2].notes['xi'], order[0][2].notes['xo']
    sh = order[0][2].notes.get('shift', 0.0) or 0.0
    c.rect('leg', (-xo + sh, 0.0, -xi + sh, top))
    c.port('P', 'leg', (-xo + sh, 0.0, -xi + sh, top), role='tank')
    if single:
        xn = order[0][2].notes['xn']
        sca.return_bus(c, xn, top)
    else:
        c.rect('leg', (xi + sh, 0.0, xo + sh, top))
        c.port('N', 'leg', (xi + sh, 0.0, xo + sh, top), role='tank')
    c.notes.update(H=None, n=len(order), height=top, x_left=min(xbus.values()) - _P('bitbus_width', bank) / 2.0, xbus=xbus, xi=xi,
                   xo=xo, x_L=x_L, x_right=max(cell.notes['x_right'] for _, _, cell in order),
                   core_left=order[0][2].notes['core_left'],
                   bit_heights={'B%d' % k: cell.notes['H'] for k, _, cell in order},
                   H_top=order[0][2].notes['H'], y_in_top=order[0][2].notes['y_in'], shift=sh)
    if single:
        c.notes.update(xv=xv, xn=xn, ox_m=order[0][2].notes['ox_m'])
    return c


def _sw_rep(b):
    """Report of a bit's switch slot (api 1.6): orient, rows, cols, copies, w / h of the copies' block, one copy's w / h."""
    sw = b['sw']
    return {'orient': sw['orient'], 'rows': sw['rows'], 'cols': sw['cols'], 'copies': b['nsw'], 'w': sw['w'], 'h': sw['h'],
            'copy_w': sw['wc'], 'copy_h': sw['hc'], 'nf': int(b['msw']['nf'])}


def bank_switch_x2(phys, top, bank):
    """Widest switch bbox x2 of a per-bit bank."""
    return max(switch_geo(phys['cells'][name])[1]['bbox'][2] for _, name, _ in bits_of(phys, top, bank))


def build_bank(ctx, leg_gap, leg_w, outer=False, ended='diff', bank='CT_MAIN', strip_x=None, core_max=None, shift=0.0, cross_legs=None, bar_end=None):
    """INV_X<n>, CTB<k>_<bank> and the bank cell of a per-bit bank; returns (bank cell, report). ``outer`` is ignored
    (round 2: the cap columns of sca.cap_columns replace the outer MIM columns)."""
    top = ctx.top
    pl = plan(ctx.phys, top, bank, ended, leg_gap, leg_w, record=True, core_max=core_max, shift=shift, cross_legs=cross_legs,
              bar_end=bar_end)
    invs = {}
    bits = []
    for k, cname, sub in bits_of(ctx.phys, top, bank):
        phys = ctx.phys['cells'][cname]
        inv_sub = next(s for s in phys['subs'] if s['name'] == 'INV')
        isfx = inv_sub['cell'][len(top) + 1:]
        if isfx not in invs:
            invs[isfx] = ctx.cells.get(ctx.cellname(isfx)) or inv_cell(ctx, ctx.phys['cells'][inv_sub['cell']], isfx)
        sfx = cname[len(top) + 1:]
        cell = ctb_cell(ctx, sfx, phys, invs[isfx], pl, k, bank)
        bits.append((k, sub['name'], cell))
    arr = ct_bits_cell(ctx, ctx.phys['cells'][ctx.cellname(bank)], bits, ended, bank, strip_x)
    rep = {'style': ctx.report.get('bank_style', 'per-bit') if bank == 'CT_MAIN' else (style_of(ctx.phys, 'aux') or 'per-bit'),
           'bits': {('B%d' % k): {'height_um': cell.notes['H'], 'rows': cell.notes['rows'],
                                  'cols': cell.notes['cols'], 'mims_per_side': cell.notes['mims'],
                                  'switch_copies': cell.notes['switch_copies'],
                                  'switch': _sw_rep(pl['bits'][k]),
                                  'caps': {'rows': cell.notes['rows'], 'cols': cell.notes['cols']}}
                    for k, _, cell in bits},
           'array': dict(pl['array']),
           'height_um': round(arr.notes['height'], 3), 'cap_columns': pl['C'], 'bit_width_um': pl['bit_width'], 'capacitor_kind': pl['kind'],
           'core_left_um': pl['core_left'], 'control_zone_um': round(pl['x_lo'] - arr.notes['x_left'], 3),
           'control_strip_um': round(-arr.notes['xo'] - arr.notes['x_left'], 3)}
    if shift:
        rep['leg_shift_um'] = round(shift, 3)
    if ended == 'single':
        rep['single_ended'] = True
    return arr, rep
