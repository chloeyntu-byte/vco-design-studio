"""Switched-capacitor array (SCA) generator: one entry point for every bank of every structure.

    spec = sca.Spec(role='main' | 'aux', ended='diff' | 'single', style='replicate' | 'replicate_mcap' | 'scaled',
                    mount='between_legs' | 'leg_side', strip='left_outside', outer_columns=False)
    cell, report = sca.build(ctx, spec, leg_gap, leg_w)

``ended`` / ``style`` come from the design (graph + physical cells): a differential bank (CT_MAIN, CP and CN
on the two legs) is drawn between the legs; a single-ended bank (CT_AUX, one CP on one leg) hangs on one leg
and its mirrored partner (orientation MY in the parent) sits across the axis. Bits: from the design (MSB on
top, bits abutting). Orientation: the cell is drawn with the control strip outside the left leg; parents
mirror (MY) / flip (MX) it as a whole (xfmr S side). Styles per ended:

    diff   replicate       array.ctu_cell + array.ct_main_cell        (2^k identical slices per bit)
    diff   replicate_mcap  bitbank.ctb_cell + bitbank.ct_bits_cell    (one cell per bit, unit MIM m = 2^k, outer columns)
    diff   scaled          bitbank.ctb_cell + bitbank.ct_bits_cell    (one cell per bit, MIM strip per side)
    single replicate       aux_bank.ctu_aux_cell + aux_bank.ct_aux_cell
    single replicate_mcap  bitbank.ctb_cell(ended single) + bitbank.ct_bits_cell  (one cell per bit: CP column on the leg,
    single scaled                                                                 one switch with scaled nf, common N rail)

Shared by all of them (this module): the control strip (bias resistors, SW node, inverter, gate line), the bit
buses (M4, one per bit, left of the strip) and the VDD / VSS M7 rails, and the layout variables of module
``sca`` (slice geometry, collector / strap width, rail and bus pitches).
"""
import math

from . import layers as _layers, params
from . import pcells
from .pcells import snap

params.module('sca', 'Switched-capacitor array generator (main and aux banks, every bank_style). Shared control strip, '
                     'bit buses and supply rails; instance scope by cell suffix (e.g. `sca.CT_AUX.rf_strap_width`).')
_D = params.declare
# geometry rules of the slice (fixed: they come from the pcells and the deck)
_D('sca.mos_origin_y', 3.52, tunable=False, cat=('DRC',), doc='MOS origin in a slice (bbox bottom 0.75 above the slice bottom)')
_D('sca.mim_drop', 2.6, tunable=False, cat=('DRC',), doc='MIM origin below the MOS origin: the shield ring crosses both M6 rails, CTM stays above them')
# spacings (DRC lower bounds; larger = more area, less coupling)
_D('sca.dnw_gap', 1.5, lo=1.5, hi=10.0, cat=('area', 'DRC'), doc='DNW.S.1 bbox gap between switch / inverter DNWs (slice pitch term)')
_D('sca.switch_mim_gap', 1.5, lo=1.5, hi=10.0, cat=('area', 'C', 'DRC'), doc='switch bbox to the CP/CN MIM shield NW (DNW.S.2 2.5 incl. 1.0 inside the bbox); sets the leg-gap lower bound H1')
_D('sca.rpo_gap', 0.45, lo=0.45, hi=5.0, cat=('area', 'DRC'), doc='RPO.S.1 between the bias resistors of neighbouring slices (pitch term)')
_D('sca.cbm_gap', 2.05, lo=2.05, hi=10.0, cat=('area', 'C', 'DRC'), doc='MIM body to MIM body (CBM.S.1 2.0): slice pitch / per-bit MIM row pitch')
# per-bit bank layout (round 2, bitbank.py): rectangular array, cap copies in columns, control zone off the array
_D('sca.cap_columns', 'auto', lo=1, hi=64, unit='-', kind='int', cat=('area', 'C'),
   auto='largest power of two <= the largest per-side cap count m whose columns fit sca.array_half_width_max',
   doc='capacitor columns per side of a per-bit bank: the m copies of a bit fill row 0 first (inner columns first), '
       'a bit is ceil(m / columns) rows tall; every bit has the same width')
_D('sca.array_half_width_max', 70.0, lo=10.0, hi=400.0, cat=('area',),
   doc='budget of the cap columns of one side (from the switch slot outward) for sca.cap_columns auto; the array may '
       'run under and past the legs (user rule 2026-11-24: height first)')
_D('sca.bank_half_width_max', 0.0, lo=0.0, hi=1000.0, cat=('area',),
   doc='optional budget of the whole bank half width (axis to the outermost bit bus, control zone included) for '
       'sca.cap_columns auto: 0 = no limit; a template sets it where a neighbour (another bank, a shield tap line) is close')
_D('sca.core_half_width_max', 0.0, lo=0.0, hi=1000.0, cat=('area',),
   doc='optional budget of the array core half width (axis to the outermost cap column) for sca.cap_columns auto: '
       '0 = no limit; a template sets it where two banks sit side by side (Du same side)')
_D('sca.plus_channel_gap', 1.0, lo=0.0, hi=10.0, cat=('area', 'C', 'R'),
   doc='footprint gap of two cap columns facing with their PLUS sides; the shared M8 PLUS strip is this + 2 x 0.9 wide '
       '(VIA8 to the bit bar; 1.6 from either body: M8.S.3)')
_D('sca.minus_channel_gap', 0.0, lo=0.0, hi=10.0, cat=('area', 'C'),
   doc='footprint gap of two cap columns facing with their MINUS sides (0: the two M8 frames merge into one strip)')
_D('sca.plus_bar_width', 4.0, lo=2.0, hi=12.0, cat=('R', 'C'),
   doc='M9 contact bar of a bit (joins its PLUS strips, crosses the leg: the one P / N contact; min(value, cap '
       'height - 1)); the access R of the outermost column scales with 1 / width')
_D('sca.mom_column_gap', 1.2, lo=1.0, hi=10.0, cat=('area', 'C', 'DRC'),
   doc='MOM bank units: outline (shield NW) gap between two cap columns (NW.S.2 1.0; the BULK M2 drop of an upper row runs there)')
_D('sca.mom_row_gap', 0.4, lo=0.3, hi=10.0, cat=('area', 'C'),
   doc='MOM bank units: gap between two cap rows of a bit (PLUS pad of one row to the BULK bar of the next)')
# switch slot of a per-bit MOM bank (api 1.6, docs/LAYOUT.md "Array freedom")
_D('sca.switch_orient', 'vertical', unit='-', kind='str', constraint="v in ('vertical', 'horizontal')", cat=('area', 'R', 'C'),
   doc='bank switch orientation: vertical = the pcell as drawn (S / D bars horizontal, leads up / down), horizontal = '
       'rotated R90 (fingers horizontal: D bar on the N side, gate bar on the P side, S plate in the middle: leads '
       'left / right towards the P / N caps, a tall narrow switch); per-bit MOM differential banks')
_D('sca.switch_arrange', 'row', unit='-', kind='str', constraint="v in ('row', 'column', 'grid')", cat=('area', 'R', 'C'),
   doc='arrangement of the m copies of a bit switch (design m > 1, e.g. project switch_unit.nf_max): row = side by '
       'side (one row), column = stacked (one column), grid = sca.switch_cols columns, ceil(m / cols) rows; the bit '
       'is max(cap rows, switch stack) tall and the switch slot as wide as the widest bit\'s copies. Conditional '
       '(api 1.6.1 rows requires): design.switch_unit.nf_max below the widest bit switch nf (and a MOM bank)')
_D('sca.switch_cols', 2, lo=1, hi=64, unit='-', kind='int', cat=('area', 'R', 'C'),
   doc='columns of the switch copies when sca.switch_arrange = grid (min(value, m) per bit). Conditional (api 1.6.1 '
       'rows requires): switch_arrange = grid and a split switch (design.switch_unit.nf_max)')
_D('sca.bottom_route', 'legacy', unit='-', kind='str', constraint="v in ('legacy', 'direct')", cat=('R', 'C', 'area'),
   doc='api 1.13: bottom-plate route of a differential per-bit MOM bank with one row of vertical switch copies (the '
       'round-2 drawing). legacy = the round-2 route (caps of every bit aligned to the widest switch slot, P: one M4 '
       'plate to the S band, N: an M2..M4 drain strap 0.38 um tall, an M4 riser and a 1.4 um bus whose M5 / M6 join '
       'only at the cap end). direct = each bit\'s caps sit sca.switch_mim_gap from its own switch copies (the M8 PLUS '
       'landing and the VIA8 under the leg stay at the bank-aligned column: the connection point is unchanged; the M9 bar '
       'runs from the leg to the moved caps); P = S band + an M4..M7 plate to the P cap pad; N = drain strip M2..M5, a '
       'collector (M2..M5 below, M6 / M7 over the device bottom) at the copy nearest the N cap, an M4..M7 plate, an '
       'M2..M5 block in the gap and M2 fingers under the N cap pad (docs/LAYOUT.md "Bottom-plate route"); api 1.20: '
       'also a single-ended bank with one switch copy per bit (CT_AUX: the drain side routed like the N side, mirrored '
       'to the cap on the left)')
_D('sca.bottom_bus', 'none', unit='-', kind='str', constraint="v in ('none', 'm8')", cat=('R', 'C'),
   doc='api 1.17: with sca.bottom_route = direct, bits whose switch is split into several copies (MSW m > 1): none = '
       'the 1.13 route (S band M4, drain strip with one collector at the copy nearest the N cap); m8 = every copy is fed '
       'in parallel: P = S band M4..M7 + an M8 plate over it, down the P gap and along the P cap pad (VIA7 on the pad), '
       'N = drain M6 / M7 strips along every copy + an M8 bus under the copies (VIA7 all along) into the N gap and along '
       'the N cap pad; single-copy bits are drawn as with none (docs/LAYOUT.md "Bottom-plate route")')
_D('sca.ctrl_place', 'left', unit='-', kind='str', constraint="v in ('left',)", cat=('area',),
   doc='control zone (bias resistors, inverter, bit buses, supply rails) position: left = left of the array core '
       'and of the left leg, sca.ctrl_gap away; net2 / net1 / gate run there on M4 / M2 / M3')
_D('sca.ctrl_gap', 1.5, lo=0.5, hi=400.0, cat=('area',),
   doc='array core (or the leg outer edge, whichever is further out) to the control zone; a large value moves the '
       'zone out of the critical area (e.g. past the ground ring)')
_D('sca.unit_pitch', 'auto', lo=0.0, hi=100.0, cat=('area', 'C'), auto='ceil5(max(wr_sw + 5.54 + dnw_gap, w_inv + 5.54 + dnw_gap, lt + 3.52 + cbm_gap, 2 w_RB + 2.08 + rpo_gap))',
   doc='replicate slice pitch; a number >= the auto value spreads the slices (lower slice-to-slice C, taller bank)')
# RF path
_D('sca.rf_strap_width', 2.0, lo=1.0, hi=12.0, cat=('R', 'C'), doc='CP/CN PLUS -> leg M8 strap width (replicate: min(value, pitch - 1)); per-bit banks: the M8 strap to each MIM tab (was 5: bank R_access 0.03 -> 0.06 ohm, tank C -7 / -4 fF; rc-annot: feeds not wider than needed, upper end <= 0.10 ohm)')
# control strip
_D('sca.strip_side', 'left_outside', unit='-', kind='str', constraint="v in ('left_outside',)", cat=('area',),
   doc='control strip position (bias resistors, inverter, bit buses): outside the left leg (other positions: not implemented)')
_D('sca.resistor_offset', 2.2, lo=2.2, hi=20.0, cat=('area', 'C'), doc='control zone edge (replicate: the left leg outer edge) to the bias resistor origin')
_D('sca.inverter_gap', 0.8, lo=0.8, hi=10.0, cat=('area',), doc='SW stack to the inverter bbox')
_D('sca.strip_margin', 0.5, lo=0.5, hi=5.0, cat=('area',), doc='inverter bbox to the control strip edge (x_L)')
_D('sca.gate_line_clear', 0.55, lo=0.55, hi=5.0, cat=('C', 'DRC'), doc='MSW gate line (M3) above the device width (0.13 above the gate ring)')
_D('sca.net2_jog', 0.9, lo=0.6, hi=5.0, cat=('C',), doc='net2 M4 jog left of the leg outer edge')
# bit buses and supply rails (CT_MAIN / CT_AUX)
_D('sca.bitbus_offset', 0.8, lo=0.6, hi=10.0, cat=('area', 'C'), doc='control strip edge to the first bit bus (M4)')
_D('sca.bitbus_pitch', 0.8, lo=0.6, hi=10.0, cat=('area', 'C'), doc='bit bus pitch (M4, LSB nearest the strip)')
_D('sca.bitbus_width', 0.3, lo=0.3, hi=2.0, constraint='v <= p("sca.bitbus_pitch") - 0.3', cat=('R', 'C'), doc='bit bus width (M4) and bit tap (M3) width')
_D('sca.supply_rail_offset', 0.02, lo=0.0, hi=5.0, cat=('area',), doc='strip edge x_L to the VDD M7 rail')
_D('sca.supply_rail_width', 0.2, lo=0.2, hi=5.0, cat=('R',), doc='VDD / VSS M7 rail width at the strip edge (inverter supplies; DC ~0)')
_D('sca.supply_rail_space', 0.1, lo=0.1, hi=5.0, cat=('DRC',), doc='VDD rail to VSS rail')


def Y0():
    return params.get('sca.mos_origin_y')


def rail_x(x_L, inst=None):
    """{'VDD': (x0, x1), 'VSS': (x0, x1)} of the M7 supply rails at a strip edge x_L."""
    P = params.scope('sca', inst)
    o, w, s = P('supply_rail_offset'), P('supply_rail_width'), P('supply_rail_space')
    return {'VDD': (x_L + o, x_L + o + w), 'VSS': (x_L + o + w + s, x_L + o + 2 * w + s)}


def bus_x(x_L, bits, inst=None):
    """x of each bit bus (bits LSB first), left of the strip edge."""
    P = params.scope('sca', inst)
    return {b: snap(x_L - P('bitbus_offset') - P('bitbus_pitch') * k) for k, b in enumerate(bits)}


def ceil5(v):
    return snap(math.ceil(v / 0.005 - 1e-6) * 0.005)


# ------------------------------------------------------------------------------------- shared drawing

def bit_tap(c, xb, y, x_L, y_in, inst=None, m4=True):
    """Bit bus xb -> M3 tap to the strip's SW port at height y + y_in (VIA3 at the bus)."""
    hw = params.get('sca.bitbus_width', inst) / 2.0
    c.rect('metal3', (xb - hw, y + y_in - 0.09, x_L + 0.3, y + y_in + 0.09))
    c.via('via3', (xb - hw, y + y_in - hw, xb + hw, y + y_in + hw))
    c.rect('metal3', (xb - hw, y + y_in - hw, xb + hw, y + y_in + hw))
    if m4:
        c.rect('metal4', (xb - hw, y + y_in - hw, xb + hw, y + y_in + hw))


def bit_buses(c, xbus, top, inst=None):
    hw = params.get('sca.bitbus_width', inst) / 2.0
    for b, x in xbus.items():
        c.rect('metal4', (x - hw, 0.0, x + hw, top))
        c.port(b, 'metal4', (x - hw, 0.0, x + hw, 0.3))


def supply_rails(c, xv, top, ys, rails):
    """M7 VDD/VSS rails over the bank height + VIA6 onto each row's M6 rails (rails = ((s1, s2), (d1, d2)))."""
    (s1, s2), (d1, d2) = rails
    for net, (a, bb) in xv.items():
        c.rect('top-2', (a, 0.0, bb, top))
        c.port(net, 'top-2', (a, 0.0, bb, 0.3))
        r = (s1, s2) if net == 'VSS' else (d1, d2)
        for y in ys:
            c.via('via_top-2', (a, y + r[0], bb, y + r[1]))


def strip_inverter(c, inv, x_sw, y_res, y_in_gate, inst=None):
    """SW node (resistor far ends, M1) -> M3 at the inverter input height, inverter placed left of it, IN line.

    y_res = (y_lo, y_hi) span of the M1 SW bar. Returns (x_inv, x_L, y_in, xo5)."""
    P = params.scope('sca', inst)
    inv_n = inv.notes
    y_in = inv_n['y_in']
    c.rect('metal1', (x_sw - 0.045, y_res[0], x_sw + 0.045, y_res[1]))
    c.stack('metal1', 'metal3', (x_sw - 0.1, y_in - 0.15, x_sw + 0.1, y_in + 0.15))     # M2 area >= 0.052 (M2.A.1)
    x_inv = snap(x_sw - P('inverter_gap') - inv_n['x_right'])
    c.inst('INV', inv, x_inv, 0.0)
    x_L = snap(x_inv + inv_n['x_left'] - P('strip_margin'))
    c.rect('metal3', (x_L, y_in - 0.09, x_sw + 0.1, y_in + 0.09))
    return x_inv, x_L, y_in, x_inv + inv_n['x_out']


def gate_lines(c, xo5, gx, gate_bars, y_out_lo):
    """INV.OUT riser (M5) -> one M3 gate line per switch copy -> its gate stack. gate_bars: [(y_bar_bottom, yg)]."""
    c.rect('local5', (xo5 - 0.15, y_out_lo, xo5 + 0.15, max(yg for _, yg in gate_bars) + 0.15))
    for yb, yg in gate_bars:
        c.rect('metal3', (gx - 0.15, yb, gx + 0.15, yg + 0.15))
        c.stack('metal3', 'local5', (xo5 - 0.15, yg - 0.15, xo5 + 0.15, yg + 0.15))
        c.rect('metal3', (xo5 - 0.15, yg - 0.15, gx + 0.15, yg + 0.15))


def strip_ports(c, x_L, x_end, y_in, rails):
    (s1, s2), (d1, d2) = rails
    c.rect('local6', (x_L, s1, x_end, s2))
    c.rect('local6', (x_L, d1, x_end, d2))
    c.port('SW', 'metal3', (x_L, y_in - 0.09, x_L + 0.3, y_in + 0.09))
    c.port('VSS', 'local6', (x_L, s1, x_L + 0.6, s2))
    c.port('VDD', 'local6', (x_L, d1, x_L + 0.6, d2))


# ------------------------------------------------------------------------------------- entry point

class Spec(object):
    """What to build; ``from_design`` fills ended / style from the physical design."""

    def __init__(self, role='main', ended='diff', style='replicate', mount='between_legs', strip='left_outside',
                 outer_columns=False, suffix=None):
        self.role, self.ended, self.style, self.mount = role, ended, style, mount
        self.strip, self.outer_columns = strip, outer_columns
        self.suffix = suffix or ('CT_MAIN' if role == 'main' else 'CT_AUX')

    @classmethod
    def from_design(cls, ctx, role='main', outer_columns=False, mount=None):
        from . import bitbank
        if role == 'main':
            per_bit = bitbank.is_bit_bank(ctx.phys, ctx.phys['top'])
            style = (ctx.report.get('bank_style') or bitbank.style_of(ctx.phys) or 'replicate_mcap') if per_bit else 'replicate'
            return cls('main', 'diff', style, mount or 'between_legs', params.get('sca.strip_side'), outer_columns)
        if bitbank.is_bit_bank(ctx.phys, ctx.phys['top'], 'CT_AUX'):
            style = bitbank.style_of(ctx.phys, 'aux') or 'replicate_mcap'
        else:
            style = 'replicate'
        return cls('aux', 'single', style, mount or 'leg_side', params.get('sca.strip_side'), False)

    def as_dict(self):
        return {'role': self.role, 'ended': self.ended, 'style': self.style, 'mount': self.mount, 'strip': self.strip,
                'outer_columns': self.outer_columns, 'cell': self.suffix}


def build(ctx, spec, leg_gap, leg_w, strip_x=None, core_max=None, shift=0.0, cross_legs=None, bar_end=None):
    """Build the bank cell of ``spec`` (and its sub-cells); returns (cell, report). Cells are built once per run.

    strip_x: rail column x (<= the bank's own control strip edge) shared with another bank (blocks.SCA option).
    core_max: per-bit banks, array core half width budget (blocks.SCA option ``core_half_max``; overrides
    sca.core_half_width_max). shift: per-bit banks, legs right of the bank axis (blocks.SCA ``leg_shift``).
    cross_legs: per-bit banks, |x| spans of foreign legs over the bank (blocks.SCA option ``cross_legs``, bitbank.plan).
    bar_end: per-bit MOM banks, where a widened contact bar stops (blocks.SCA ``bar_wide_end``, bitbank.plan)."""
    from . import array, aux_bank, bitbank
    if spec.strip != 'left_outside':
        raise ValueError('sca: control strip %s not implemented' % spec.strip)
    name = ctx.cellname(spec.suffix)
    if name in ctx.cells:
        c = ctx.cells[name]
        return c, ctx.report['modules'].get(spec.suffix, {})
    if spec.ended == 'diff' and spec.style == 'replicate':
        inv = ctx.cells.get(ctx.cellname('INV')) or array.inv_cell(ctx, ctx.phys_cell('INV'))
        bank = spec.suffix              # CT_MAIN, or a differential CT_AUX (Lim): its own unit cell CTU_<x>
        unit = bank.replace('CT_', 'CTU_', 1)
        if bank == 'CT_MAIN':
            ctu = array.ctu_cell(ctx, ctx.phys_cell('CTU_MAIN'), inv, leg_gap, leg_w)
        else:
            ctu = unit_slice(ctx, ctx.phys_cell(unit), inv, leg_gap, leg_w, 'diff', unit)
        c = array_cell(ctx, ctx.phys_cell(bank), ctu, 'diff', bank, strip_x)
        rep = array.bank_report(ctx, ctu, c)
    elif spec.ended == 'diff':
        # bank = the suffix: a differential per-bit CT_AUX (Lim) builds its own CTB<k>_AUX bits, not CT_MAIN's
        c, rep = bitbank.build_bank(ctx, leg_gap, leg_w, outer=spec.outer_columns, bank=spec.suffix, strip_x=strip_x, core_max=core_max,
                                    shift=shift, cross_legs=cross_legs, bar_end=bar_end)
    elif spec.ended == 'single' and spec.style == 'replicate':
        inv = ctx.cells.get(ctx.cellname('INV')) or array.inv_cell(ctx, ctx.phys_cell('INV'))
        cu = aux_bank.ctu_aux_cell(ctx, ctx.phys_cell('CTU_AUX'), inv, leg_gap, leg_w)
        c = array_cell(ctx, ctx.phys_cell('CT_AUX'), cu, 'single', 'CT_AUX', strip_x)
        rep = aux_bank.bank_report(cu, c)
    elif spec.ended == 'single':
        c, rep = bitbank.build_bank(ctx, leg_gap, leg_w, outer=False, ended='single', bank=spec.suffix, strip_x=strip_x, core_max=core_max,
                                    shift=shift, cross_legs=cross_legs, bar_end=bar_end)
    else:
        raise ValueError('sca: %s %s bank not implemented' % (spec.ended, spec.style))
    rep = dict(rep, spec=spec.as_dict())
    ctx.report['modules'][spec.suffix] = rep
    return c, rep


# ------------------------------------------------------------------------------------- unit slice (replicate)

def rf_tab_strap(c, side, ox_tab_edge, ty, hrf, xi, xo, port=True):
    """CP / CN PLUS tab -> M8 strap -> VIA8 -> M9 pad under the leg (= port P / N). side 'P' = left leg, 'N' = right.

    ox_tab_edge: x of the tab's inner edge (CP: ox_cp - 0.84, CN: ox_cn + 0.84)."""
    if side == 'P':
        strap, pad = (-xo, ty - hrf / 2, ox_tab_edge, ty + hrf / 2), (-xo, ty - hrf / 2, -xi, ty + hrf / 2)
    else:
        strap, pad = (ox_tab_edge, ty - hrf / 2, xo, ty + hrf / 2), (xi, ty - hrf / 2, xo, ty + hrf / 2)
    c.rect('top-1', strap)
    c.rect('leg', pad)
    c.via('via_leg', pad)
    if port:
        c.port(side, 'leg', pad, role='tank')
    return pad


def res_minus_pad(c, x_r, y):
    """Bias resistor MINUS end (M1) -> wide M1 pad, two VIA1 (VIA1.R.2), M2 pad."""
    c.rect('metal1', (x_r - 0.12, y - 0.2, x_r + 0.35, y + 0.2))
    c.via('via1', (x_r - 0.12, y - 0.15, x_r + 0.35, y + 0.15))
    c.rect('metal2', (x_r - 0.12, y - 0.15, x_r + 0.35, y + 0.15))


def mim_rails_ok(y_m):
    from .array import rails_y
    (s1, s2), (d1, d2) = rails_y()
    if not (y_m + 0.6 <= d1 and s2 + 0.1 <= y_m + 1.76):
        raise ValueError('MIM placement: shield ring must cross the rails and CTM stay above them')


def return_x(xn):
    """Metal corridor at the source side of a single-ended switch row."""
    from .pcells import snap
    return xn[0], snap(xn[1] + 0.65)


def return_terminal(xn):
    from .geom import Port
    x1, x2 = return_x(xn)
    return Port('return_bus', _layers.active_layer('top-1'), (x1, 0.0, x2, 0.5), net='N', role='dc')


def return_sources(cell, origins, source, sy, xn):
    """Give every switch copy a local stack into a parallel M5–M7 source strap."""
    from .pcells import snap
    x0 = snap(origins[0] + source[0])
    bus_end = return_x(xn)[1]
    bus = (x0, sy[0], bus_end, sy[1])
    for layer in ('metal4', 'local5', 'local6', 'top-2'):
        cell.rect(layer, bus)
    for x in origins:
        contact = (snap(x + source[0]), sy[0], snap(x + source[2]), sy[1])
        cell.via_array(contact, ('metal4', 'top-2'))


def return_bus(cell, xn, height):
    """Collect all source straps in a stitched M7/M8 bank bus."""
    x1, x2 = return_x(xn)
    bus = (x1, 0.0, x2, height)
    cell.stack('top-2', 'top-1', bus)
    cell.port('N', 'top-2', (xn[0], 0.0, xn[1], 0.3), net='N', role='dc')


def unit_slice(ctx, phys, inv, leg_gap, leg_w, ended='diff', suffix=None):
    """One replicate unit slice, differential (CTU_MAIN: CP | MSW | CN between the legs) or single-ended (CTU_AUX: CP on
    the left leg, MSW, N rail; the mirrored partner sits across the axis). Shared: switch + ring ties, MIM placement,
    PLUS -> leg strap, bias resistor pad, control strip (SW node, inverter, gate line), supply rails.

    diff:   MSW.S (net2) -> CP.MINUS, MSW.D (net1) -> CN.MINUS; net2 M4 under CP to RBP, net1 M2 riser + track to RBN.
    single: MSW.D (net1) -> CP.MINUS and M2 line to RBN; MSW.S = N -> M4..M7 stack (N rail)."""
    from .array import Y0, nmos_ties, rails_y, unit_pitch
    from .ctx import dev, mim_params, mos_params, draw_resistor, resistor_height
    from .geom import vbar
    from . import pcells
    single = ended == 'single'
    suffix = suffix or ('CTU_AUX' if single else 'CTU_MAIN')
    bank = suffix.replace('CTU_', 'CT_', 1)              # parameter instance scope = the bank cell
    P = params.scope('sca', bank)
    msw, cp = dev(phys, 'MSW'), dev(phys, 'CP')
    rbn = dev(phys, 'RBN')
    c = ctx.new(ctx.cellname(suffix))
    H = unit_pitch(phys, ctx.phys_cell('INV'), record=True, inst=bank)
    xi, xo = leg_gap / 2.0, leg_gap / 2.0 + leg_w
    gm = pcells.mos('nmos', msw['w'], msw['nf'], msw['l'])
    X2 = gm['bbox'][2]
    wr = msw['w']
    wb = cp['wt'] + 3.52
    if single:
        from .aux_bank import min_leg_gap, slice_reach
        if slice_reach(phys, xi) > -P('dnw_gap') / 2.0 + 1e-6:
            raise ValueError('leg gap %.2f < %.2f needed by two mirrored %s arrays' % (leg_gap, min_leg_gap(phys), suffix))
        ox_cp = snap(-xi + 0.84)
        ox_m = snap(ox_cp + wb + P('switch_mim_gap') + 2.48)
    else:
        cn = dev(phys, 'CN')
        ox_m = snap(-(X2 - 2.48) / 2.0)
        msw_l, msw_r = ox_m - 2.48, ox_m + X2
    c.pcell('MSW', pcells.cell('nmos'), mos_params(msw), ox_m, Y0)
    mg = pcells.mim(cp['lt'], cp['wt'])
    hm = mg['shapes']['nw'][0][1][3]
    if not single:
        ox_cp = snap(msw_l - P('switch_mim_gap') - wb)
        ox_cn = snap(msw_r + P('switch_mim_gap') + wb)
    yc = Y0 + wr / 2.0
    # MIM bottom just below the rails: the shield ring crosses both rails while M5/M6 never run
    # under the top plate (CTM over M5/M6 = 'shield' -> the deck extracts mimcap_um_sin_rf instead)
    y_m = snap(Y0 - 2.6)
    c.pcell('CP', pcells.cell('cap'), mim_params(cp), ox_cp, y_m, 'R0')
    if not single:
        c.pcell(cn['name'], pcells.cell('cap'), mim_params(cn), ox_cn, y_m, 'MY')
    (s1, s2), (d1, d2) = rails_y()
    mim_rails_ok(y_m)
    # ---- supplies: MSW rings, MIM BULK rings
    nmos_ties(c, ox_m, gm)
    c.stack('metal1', 'local6', (ox_cp + 0.55, s1, ox_cp + 1.45, s2))
    if not single:
        c.stack('metal1', 'local6', (ox_cn - 1.45, s1, ox_cn - 0.55, s2))
    # ---- legs and RF straps
    tab_in = -(ox_cp - 0.84)
    if not single and xi < tab_in - 1e-6:
        raise ValueError('leg gap %.2f < %.2f needed by the unit (CP/CN body would sit under the legs)' % (leg_gap, 2 * tab_in))
    ty = y_m + hm / 2.0
    hrf = min(P('rf_strap_width'), H - 1.0)
    rf_tab_strap(c, 'P', ox_cp - 0.84, ty, hrf, xi, xo)
    if not single:
        rf_tab_strap(c, 'N', ox_cn + 0.84, ty, hrf, xi, xo)
    sb, db = gm['terms']['S'][1], gm['terms']['D'][1]
    sy = (Y0 + sb[1], Y0 + sb[3])
    if single:
        # ---- MSW.D (net1) -> CP.MINUS (left of the switch, on the MINUS frame)
        # (M6 pad 0.16 from the VSS rail: M6.S.2.1; two via rows: VIA4.R.3; two VIA7: VIA7.R.7)
        st = (ox_m - 2.4, Y0 - 0.80, ox_m - 1.55, Y0 - 0.30)
        c.stack('metal2', 'local5', st)
        c.stack('local5', 'top-1', (st[0], st[1], st[2], Y0 + 0.75))
        # ---- MSW.S (N) -> right -> M4..M7 stack (N rail)
        xn = (snap(ox_m + X2 - 0.95), snap(ox_m + X2 - 0.45))
        return_sources(c, [ox_m], sb, sy, xn)
    else:
        # ---- MSW.S (net2) -> CP.MINUS, MSW.D (net1) -> CN.MINUS
        c.rect('metal4', (ox_m - 2.4, sy[0], ox_m + sb[0] + 0.1, sy[1]))
        c.stack('metal4', 'top-1', (ox_m - 2.4, sy[0], ox_m - 1.55, sy[1]))
        dbx = (ox_m + X2 - 0.95, ox_m + X2 + 0.1)
        c.rect('metal2', (ox_m + db[0] - 0.1, Y0 + db[1], dbx[1], Y0 + db[3]))
        c.stack('metal2', 'local5', (dbx[0], Y0 - 0.85, dbx[1], Y0 - 0.47))
        c.stack('local5', 'top-1', (dbx[0], Y0 - 0.6, dbx[1], Y0 + 0.7))       # 0.25 above the VSS rail (M6.S.2.1), 2 VIA7 (VIA7.R.7)
    # ---- gate (net06) stack on the gate bar
    gb = gm['terms']['G'][1]
    gx = ox_m + 0.2
    # ---- control strip
    rl, rw = rbn['l'], rbn['w']
    x_r = snap(-xo - P('resistor_offset'))
    if single:
        y_rn = Y0 - 0.53
        yg = snap(Y0 + wr + P('gate_line_clear'))      # gate line above the MSW gate ring
        draw_resistor(c, rbn, x_r, y_rn, 'MY', name='RBN')
        # net1: RBN.MINUS (right end) -> M2 line at the D-bar height -> MSW.D
        res_minus_pad(c, x_r, y_rn)
        c.rect('metal2', (x_r + 0.05, Y0 + db[1], ox_m + db[0], Y0 + db[3]))
        x_sw = snap(x_r - rl - 0.605)
        y_res = (y_rn - 0.45, max(y_rn + 0.45, inv.notes['y_in'] + 0.15))
    else:
        rbp = dev(phys, 'RBP')
        if abs(rbn['w'] - rbp['w']) > 1e-9 or abs(rbn['l'] - rbp['l']) > 1e-9:
            raise ValueError('CTU_MAIN layout assumes RBP and RBN of equal size')
        y_lo = Y0 - 0.53                                    # lower resistor RBP (net2), upper RBN (net1)
        y_hi = snap(y_lo + resistor_height(rbp) + 0.44 + 1.2)
        # gate line (M3) 0.13 above the MSW gate ring (0.03 gave M3.S.1/S.2; merging it into the ring makes a wide
        # M3 plate next to the pcell's single VIA2: VIA2.R.4.M3)
        yg = snap(max(Y0 + wr + P('gate_line_clear'), y_hi + 0.6))
        draw_resistor(c, rbp, x_r, y_lo, 'MY', name=rbp['name'])
        draw_resistor(c, rbn, x_r, y_hi, 'MY', name='RBN')
        # net1: MSW.D -> M2 riser beside the switch (right, on the CN side) -> M2 track above the MIM
        # plates (no CP plate = net2 above it, P strap below it) -> RBN.MINUS (upper resistor)
        y_mt = y_m + hm                                     # top of the MIM bodies (CBM / M8 plates)
        y_t = snap(min((y_mt + H + y_m) / 2.0, H - 0.5))
        if y_t - 0.15 < y_mt + 0.2:
            ctx.limit('CTU_MAIN: net1 track at y %.2f runs under the CP plate (pitch %.2f leaves no channel)' % (y_t, H))
        x1r = (snap(dbx[1] - 0.3), dbx[1])
        c.rect('metal2', (x1r[0], Y0 - 0.85, x1r[1], y_t + 0.15))
        c.rect('metal2', (x_r + 0.05, y_t - 0.15, x1r[1], y_t + 0.15))
        res_minus_pad(c, x_r, y_hi)
        c.rect('metal2', (x_r + 0.05, min(y_hi, y_t) - 0.15, x_r + 0.35, max(y_hi, y_t) + 0.15))
        # net2: RBP.MINUS (lower resistor) -> M4 jog -> M4 line at the S bar height -> S stack
        c.rect('metal1', (x_r - 0.12, y_lo - 0.2, x_r + 0.35, y_lo + 0.2))
        c.stack('metal1', 'metal4', (x_r - 0.12, y_lo - 0.15, x_r + 0.35, y_lo + 0.15))
        xj = snap(-xo - P('net2_jog'))
        c.rect('metal4', (x_r + 0.05, y_lo - 0.15, xj + 0.15, y_lo + 0.15))
        c.rect('metal4', vbar(xj, y_lo, yc, 0.3))
        c.rect('metal4', (xj - 0.15, yc - 0.15, ox_m - 2.4, yc + 0.15))
        # SW: resistor far ends joined on M1, stack to M3 at the INV gate height
        x_sw = snap(x_r - rl - 0.605)
        y_res = (y_lo - 0.45, y_hi + 0.45)
    x_inv, x_L, y_in, xo5 = strip_inverter(c, inv, x_sw, y_res, None, bank)
    # INV.OUT -> M5 riser -> M3 gate line -> MSW gate
    gate_lines(c, xo5, gx, [(Y0 + gb[1], yg)], Y0 - 0.68)
    if single:
        strip_ports(c, x_L, snap(ox_m + 0.3), y_in, rails_y())
        c.port('N', 'top-2', (xn[0], sy[0], xn[1], sy[1]), role='dc')
        c.notes.update(H=H, x_L=x_L, y_in=y_in, xi=xi, xo=xo, xn=xn, x_right=snap(ox_m + X2), ox_m=ox_m)
    else:
        strip_ports(c, x_L, ox_cn - 0.5, y_in, rails_y())
        c.notes.update(H=H, x_L=x_L, y_in=y_in, xi=xi, xo=xo, tab_in=tab_in, x_inv=x_inv, y_net1=y_t, ox_m=ox_m)
    return c


def array_cell(ctx, phys, ctu, ended='diff', suffix=None, strip_x=None):
    """Binary array of identical slices (replicate), MSB on top, bits abutting; ports N P B<k> VDD VSS.

    Bit buses M4 left of the control strip, VDD / VSS M7 rails at the left edge, M9 leg segment(s): both legs (diff,
    ports P / N) or the left leg (single, port P) plus the N rail (M7) at the switch side."""
    from .array import rails_y
    single = ended == 'single'
    suffix = suffix or ('CT_AUX' if single else 'CT_MAIN')
    c = ctx.new(ctx.cellname(suffix))
    H = ctu.notes['H']
    key = lambda s: (int(s['name'][1:].split('_')[0]), int(s['name'].split('_')[1]))
    units = sorted(phys['subs'], key=key, reverse=True)     # MSB first from the top
    n = len(units)
    bits = sorted({s['nodes']['SW'] for s in units}, key=lambda b: int(b[1:]))
    x_s, y_in = ctu.notes['x_L'], ctu.notes['y_in']
    x_L = min(x_s, strip_x) if strip_x is not None else x_s          # rail column (shared with another bank)
    xbus = bus_x(x_L, bits, suffix)
    top = n * H
    xv = rail_x(x_L, suffix)
    (s1, s2), (d1, d2) = rails_y()
    ys = []
    for k, s in enumerate(units):
        y = snap(top - (k + 1) * H)
        ys.append(y)
        c.inst(s['name'], ctu, 0.0, y)
        bit_tap(c, xbus[s['nodes']['SW']], y, x_s, y_in, suffix, m4=not single)
        if x_s > x_L + 1e-6:                     # slice rails reach the shared rail column
            c.rect('local6', (x_L, y + s1, x_s + 0.6, y + s2))
            c.rect('local6', (x_L, y + d1, x_s + 0.6, y + d2))
    bit_buses(c, xbus, top, suffix)
    supply_rails(c, xv, top, ys, rails_y())
    xi, xo = ctu.notes['xi'], ctu.notes['xo']
    x_left = min(xbus.values()) - params.get('sca.bitbus_width', suffix) / 2.0
    if single:
        xn = ctu.notes['xn']
        return_bus(c, xn, top)
        c.rect('leg', (-xo, 0.0, -xi, top))
        c.port('P', 'leg', (-xo, 0.0, -xi, top), role='tank')
        c.notes.update(H=H, n=n, height=top, x_left=x_left, xbus=xbus, xi=xi, xo=xo, xv=xv, xn=xn,
                       x_right=ctu.notes['x_right'], ox_m=ctu.notes['ox_m'], x_L=x_L)
    else:
        c.rect('leg', (-xo, 0.0, -xi, top))
        c.rect('leg', (xi, 0.0, xo, top))
        c.port('P', 'leg', (-xo, 0.0, -xi, top), role='tank')
        c.port('N', 'leg', (xi, 0.0, xo, top), role='tank')
        c.notes.update(H=H, n=n, height=top, x_left=x_left, xbus=xbus, xi=xi, xo=xo)
        c.notes.update(x_L=x_L, H_top=H, y_in_top=y_in)
    return c
