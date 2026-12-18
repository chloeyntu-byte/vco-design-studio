"""Single-ended switched-capacitor bank: CTU_AUX (unit) and CT_AUX (binary array), bank_style=replicate.

Murphy CMOS common-mode arrays (one per tank node, N = VSS at the top level). The unit has one MIM:

    subckt CTU_AUX N P SW VDD VSS
      MSW  net1 net06 N   VSS   binding_device          (D = net1, S = N)
      RBN  SW net1           binding_device
      INV  SW net06 VDD VSS
      CP   P net1 VSS        binding_device      (PLUS = P, MINUS = net1)

Slice (local x: the leg the array hangs on is at x in [-xo, -xi], the VCO axis at x = 0;
y = 0 the slice bottom), drawn like the main slice (array.ctu_cell) with the right half removed:

    [bit stub | INV | RBN] [leg] [CP] [MSW] [N rail]  | axis

* CP (R0) PLUS tab next to the leg (M8 strap -> VIA8 -> M9 pad on the leg = port P), MINUS frame
  1.5 um left of the switch bbox (DNW.S.2: the main slice keeps 1.0).
* MSW.D (net1): D bar (M2) -> left to RBN (M2 line under CP and the leg, as in the main slice) and
  stack M2..M8 onto CP.MINUS; MSW.S (N): S bar (M4) -> right -> stack M4..M7 = N rail (M7).
* INV.OUT -> M5 riser -> M3 gate line -> MSW gate; SW = RBN far end = INV.IN (M3).
* VSS (M6, inner guard-ring row) / VDD (M6, DNW tie row) rails as in the main slice.
The switch's right bbox edge is the cell's right edge: the mirrored partner (other tank node)
sits 1.5 um away across the axis (DNW.S.1), so the leg gap must be >= 2 (slice width + 0.75).
"""
from . import params, pcells, sca
from .array import Y0, nmos_ties, rails_y, unit_pitch  # noqa: F401 (re-exported)
from .ctx import dev
from .pcells import snap

NW_GAP = 1.5      # default of sca.switch_mim_gap: MIM shield NW to the switch bbox (DNW.S.2)


def _P(name, inst='CT_AUX'):
    return params.get('sca.' + name, inst)


def slice_reach(phys_ctu, xi):
    """x of the switch's right bbox edge for a leg inner edge at -xi (must be <= -DNW_GAP/2)."""
    msw, cp = dev(phys_ctu, 'MSW'), dev(phys_ctu, 'CP')
    g = pcells.mos('nmos', msw['w'], msw['nf'], msw['l'])
    ox_cp = snap(-xi + 0.84)
    return snap(ox_cp + cp['wt'] + 3.52 + _P('switch_mim_gap') + 2.48 + g['bbox'][2])


def min_leg_gap(phys_ctu):
    """Smallest leg gap (inner edges) for two mirrored aux arrays between the legs."""
    return snap(2 * (slice_reach(phys_ctu, 0.0) + _P('dnw_gap') / 2.0))


def ctu_aux_cell(ctx, phys, inv, leg_gap, leg_w, suffix='CTU_AUX'):
    """One single-ended unit slice (sca.unit_slice, ended single)."""
    return sca.unit_slice(ctx, phys, inv, leg_gap, leg_w, 'single', suffix)


def ct_aux_cell(ctx, phys, ctu, suffix='CT_AUX'):
    """Binary array of identical single-ended slices, MSB on top; ports N P B<k> VDD VSS (sca.array_cell)."""
    return sca.array_cell(ctx, phys, ctu, 'single', suffix)


def bank_report(ctu, arr):
    return {'style': 'replicate', 'single_ended': True, 'unit_pitch_um': ctu.notes['H'], 'units': arr.notes['n'],
            'height_um': round(arr.notes['height'], 3), 'control_strip_um': round(-ctu.notes['xo'] - arr.notes['x_left'], 3)}
