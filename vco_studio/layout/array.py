"""Switched-capacitor bank: INV, CTU_MAIN (unit) and CT_MAIN (binary array), bank_style=replicate.

Unit slice (one row between the two legs, control strip outside the left leg), local x = 0 is
the VCO symmetry axis, y = 0 the bottom of the slice:

    [bit stub | INV | RBP/RBN] [left leg] [CP] [MSW] [CN] [right leg]

* MSW centred on the axis, CP (R0) left and CN (MY) right with their MINUS frames next to the
  switch (1.5 um NW spacing: the MIM shield NW is VSS while the binding_device NW ring is VDD, and the
  switch's DNW must stay 2.5 um from it, DNW.S.2).
* CP.PLUS / CN.PLUS -> M8 strap (RF width) -> VIA8 -> M9 pad under the leg = ports P / N.
* MSW.S (net2) -> M4 -> stack to CP.MINUS (M8); MSW.D (net1) -> M2 -> stack to CN.MINUS.
* net2 (M4) runs left under CP (its own bottom plate) and the leg to RBP (lower resistor);
  net1 rises on M2 beside the switch to a track above the MIM plates (between two slices'
  CP/CN bodies, no CP plate above it) and runs left there to RBN (upper resistor): net1 and
  net2 never overlap and the gate line (net06, M3) lies between them. SW = resistor far ends
  (M1) = INV.IN (M3); INV.OUT -> M5 -> MSW gate ring (net06).
* VSS rail M6 on the inner guard-ring row (B of MSW/MN, MIM BULK), VDD rail M6 on the outer
  ring row (binding_device DNW tie, INV PMOS). Rails run the full slice width; CT_MAIN joins them with
  vertical M7 rails at the left edge.
* Slice pitch = max(MSW, INV) + 1.5 um (DNW.S.1 3.5 um between neighbouring DNWs), MIM + 2.05
  (CBM.S.1) or, for wide bias resistors, 2 w_RB + 2.08 + 0.45 (RPO.S.1 between the upper resistor
  of one slice and the lower resistor of the next).
"""
import math

from . import params, pcells, sca
from .ctx import dev, mos_params
from .pcells import snap

Y0 = 3.52          # MOS origin in a slice: bbox bottom at 0.75 (half the 1.5 um DNW gap); = sca.mos_origin_y (rule)
DNW_GAP = 1.5      # defaults of sca.dnw_gap / sca.switch_mim_gap / sca.rpo_gap (the code reads the registry)
MIM_GAP = 1.5
RPO_GAP = 0.45


def _ceil(v):
    return snap(math.ceil(v / 0.005 - 1e-6) * 0.005)


def _P(name, inst=None):
    return params.get('sca.' + name, inst)


def rails_y():
    """(VSS rail box y, VDD rail box y) for a MOS placed at origin y = Y0."""
    return (Y0 - 1.21, Y0 - 1.0), (Y0 - 1.74, Y0 - 1.53)


def nmos_ties(c, ox, geo, vss_x=(-0.8, -0.2), vdd_x=(-1.4, -1.0), vdd=True):
    """Stack the inner (B) ring to the VSS rail and the outer DNW ring to the VDD rail (M1..M6)."""
    (s1, s2), (d1, d2) = rails_y()
    c.stack('metal1', 'local6', (ox + vss_x[0], s1, ox + vss_x[1], s2))
    if vdd:
        c.stack('metal1', 'local6', (ox + vdd_x[0], d1, ox + vdd_x[1], d2))


def inv_cell(ctx, phys, suffix='INV'):
    """INV (or INV_X<n> of a per-bit bank): MN (left) + MP (right); ports IN (M3), OUT (M5), VDD/VSS (M6 rails)."""
    mn, mp = dev(phys, 'MN'), dev(phys, 'MP')
    if abs(mn['w'] - mp['w']) > 1e-9:
        raise ValueError('INV layout assumes equal MN/MP finger width')
    c = ctx.new(ctx.cellname(suffix))
    gn = pcells.mos('nmos', mn['w'], mn['nf'], mn['l'])
    gp = pcells.mos('pmos', mp['w'], mp['nf'], mp['l'])
    xn = 0.0
    xp = snap(gn['bbox'][2] + 0.5 + 2.48)
    c.pcell('MN', pcells.cell('nmos'), mos_params(mn), xn, Y0)
    c.pcell('MP', pcells.cell('pmos'), mos_params(mp), xp, Y0)
    (s1, s2), (d1, d2) = rails_y()
    x_out = snap(xp + gp['bbox'][2] + 0.5)
    x_left = -2.48
    # OUT: drains joined on M2, stack to M5 right of MP
    dn, dp = gn['terms']['D'][1], gp['terms']['D'][1]
    c.rect('metal2', (xn + dn[0], Y0 + dn[1], x_out + 0.15, Y0 + dn[3]))
    c.stack('metal2', 'local5', (x_out - 0.15, Y0 - 0.68, x_out + 0.15, Y0 - 0.38))
    c.port('OUT', 'local5', (x_out - 0.15, Y0 - 0.68, x_out + 0.15, Y0 - 0.38))
    # IN: gate bars joined on M3 over the full cell width
    g = gn['terms']['G'][1]
    yin = (Y0 + g[1], Y0 + g[3])
    c.rect('metal3', (x_left, yin[0], xp + gp['terms']['G'][1][2], yin[1]))
    c.port('IN', 'metal3', (x_left, yin[0], x_left + 0.3, yin[1]))
    # VSS: MN inner ring + MN.S
    sn = gn['terms']['S'][1]
    c.stack('metal1', 'local6', (xn - 0.8, s1, xn + 0.25, s2))
    c.rect('metal4', (xn - 0.045, s1, xn + 0.255, Y0 + sn[1] + 0.1))
    # VDD: MN outer ring; MP inner ring (via M2 jog) + MP.S
    c.stack('metal1', 'local6', (xn - 1.4, d1, xn - 1.0, d2))
    c.rect('metal1', (xp - 0.8, s1, xp - 0.2, s2))
    c.via('via1', (xp - 0.8, s1, xp - 0.2, s2))
    c.rect('metal2', (xp - 0.8, d1, xp - 0.2, s2))
    c.stack('metal2', 'local6', (xp - 0.8, d1, xp + 0.25, d2))
    c.rect('metal4', (xp - 0.045, d1, xp + 0.255, Y0 + gp['terms']['S'][1][1] + 0.1))
    x_right = x_out + 0.15
    c.rect('local6', (x_left, s1, x_right, s2))
    c.rect('local6', (x_left, d1, x_right, d2))
    c.port('VSS', 'local6', (x_left, s1, x_left + 0.3, s2))
    c.port('VDD', 'local6', (x_left, d1, x_left + 0.3, d2))
    c.notes.update(x_left=x_left, x_right=x_right, y_in=(yin[0] + yin[1]) / 2.0, x_out=x_out)
    return c


def pitch_terms(phys_ctu, phys_inv):
    """Candidates of the slice pitch (um): switch / inverter DNW, MIM (CBM.S.1), bias resistors (RPO.S.1).

    The resistor term keeps the upper resistor of a slice clear of the lower resistor of the next
    one (bbox 0.22 around the poly): w_RB > (pitch - 2.08 - 0.45) / 2 would otherwise overlap."""
    msw = dev(phys_ctu, 'MSW')
    cp = dev(phys_ctu, 'CP')
    rw = max([d['w'] for d in phys_ctu['devices'] if d['name'] in ('RBN', 'RBP')] or [0.0])   # aux slice: RBN only
    inv_w = max(d['w'] for d in phys_inv['devices'])
    dg = _P('dnw_gap')
    return {'switch': msw['w'] + 5.54 + dg, 'inverter': inv_w + 5.54 + dg,
            'mim': cp['lt'] + 3.52 + _P('cbm_gap'), 'bias_resistor': 2 * rw + 2.08 + _P('rpo_gap')}


def unit_pitch(phys_ctu, phys_inv, record=False, inst=None):
    """Slice pitch: sca.unit_pitch (instance scope = the unit cell suffix), 'auto' = ceil5(max(pitch_terms));
    a number must be >= that."""
    need = _ceil(max(pitch_terms(phys_ctu, phys_inv).values()))
    v = _P('unit_pitch', inst)
    if v == 'auto' or (record and params.current().source_of('sca.unit_pitch', inst) == 'auto'):
        if record:
            params.current().set_auto('sca.unit_pitch', need, inst=inst)
        return need
    v = snap(float(v))
    if v < need - 1e-6:
        params.current().require('sca.unit_pitch', False, inst=inst, text= 'value %g < %g needed by the slice (%s)' % (v, need, ', '.join(
            '%s %.3f' % kv for kv in sorted(pitch_terms(phys_ctu, phys_inv).items()))))
        return need
    return v


def unit_inner(phys_ctu):
    """|x| of the CP/CN PLUS tab inner edge: the legs' inner edges must be at least this far out."""
    msw = dev(phys_ctu, 'MSW')
    cp = dev(phys_ctu, 'CP')
    g = pcells.mos('nmos', msw['w'], msw['nf'], msw['l'])
    half = (g['bbox'][2] + 2.48) / 2.0
    ox_cp = -(half + _P('switch_mim_gap', 'CT_MAIN') + cp['wt'] + 3.52)
    return snap(-ox_cp + 0.84)


def ctu_cell(ctx, phys, inv, leg_gap, leg_w):
    """One differential unit slice (sca.unit_slice, ended diff). leg_gap = legs' inner edges distance, leg_w = leg width."""
    return sca.unit_slice(ctx, phys, inv, leg_gap, leg_w, 'diff', 'CTU_MAIN')


def ct_main_cell(ctx, phys, ctu, order=None):
    """Binary array of identical slices, MSB at the top, bits abutting; ports N P B<k> VDD VSS (sca.array_cell)."""
    return sca.array_cell(ctx, phys, ctu, 'diff', 'CT_MAIN')


def bank_report(ctx, ctu, arr):
    return {'style': 'replicate', 'unit_pitch_um': ctu.notes['H'], 'units': arr.notes['n'],
            'height_um': round(arr.notes['height'], 3), 'leg_gap_min_um': round(2 * ctu.notes['tab_in'], 3),
            'control_strip_um': round(-ctu.notes['xo'] - arr.notes['x_left'], 3)}
