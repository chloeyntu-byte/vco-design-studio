"""Result long table ``ic.results.v1`` (second draft, r2): one row per measured quantity, a CSV file with a manifest
beside it.

    rows = [results.row(design_id=..., test='OSC_PN', metric='pn', qual={'offset_hz': 1e6}, value=-114.9,
                        state={'main': 10}, ...)]
    results.write('run/results.csv', rows, supply_roles={'VDD': 'core'})     # + run/results.manifest.json
    results.append('run/results.csv', more_rows)
    table = results.read('run/results.csv')
    got = results.metrics(table, design_id=..., test='OSC_PN', state={'main': 10}, corner='', fidelity='design')
    got['f0'], got[('pn', 1e6)]
    results.export_flat('run/results_flat.csv', table)       # view with state.<register>, qual.<name>, params.<name>

Conventions of the table:

* units are SI base units without multiples (W, not mW; a share is a fraction, not a percentage); logarithmic and
  angular quantities keep dB, dBc/Hz and deg; a dimensionless quantity has the unit 1;
* ``value`` is one real number: a complex quantity is two rows, ``qual.part`` = ``mag`` / ``phase``;
* ``state``, ``params``, ``qual`` (and ``supplies``) are JSON objects with sorted keys: the control state of the DUT,
  the settings of the run that are not DUT state (reference frequency of 2f, frequency of the bank test or of a scan),
  and what tells several rows of one run apart (offset, supply, mode, part, device);
* the key of a row (``row_key``) is identity + source + state + params + condition + metric + qual + module;
* ``power`` is the power of the design rule (the sources whose role in the manifest is in ``POWER_ROLES``) and
  ``fom`` uses it; ``power_supply`` is all supply sources of the fixture and ``fom_supply`` the figure of merit with
  it; the figures of merit are positive (larger is better);
* ``run_dir`` and ``attachment`` are relative to the directory of the table;
* code tables, verdict structures, noise contribution tables and curves are attachments.

The metric vocabulary (``METRICS``) holds the canonical names; ``ALIASES`` maps the field names of the existing
outputs (result.json metrics, hb.csv, codes.csv, pvt_grid.csv, loopgain.json, the tank scan, the ``VCO_*`` outputs of
the TB Generator ...) onto them, with the factor to the canonical unit.
"""
import csv
import fcntl
import json
import math
import os
import re
import time
from pathlib import Path

from ..kernel import vendored  # noqa: F401  (puts the vendored vco-shared on sys.path)
from vco_shared import roles as _shared_roles

SCHEMA = 'ic.results.v1'
MANIFEST_SCHEMA = 'ic.results.manifest.v1'
VOCABULARY = {'id': 'vco.metrics', 'version': 3}
IDENTITY = ('design_id', 'layout_id', 'block', 'structure', 'pdk')
SOURCE = ('test', 'backend', 'view', 'fidelity')
STATE = ('state', 'state_label', 'params')
CONDITION = ('process', 'temp_c', 'supplies', 'corner', 'sample')
QUANTITY = ('metric', 'qual', 'module', 'kind', 'value', 'unit')
QUALITY = ('status', 'failure_class', 'qualified', 'flags')
TRACE = ('run_dir', 'attachment', 'receipt_sha256', 'tool', 'tool_version', 'time')
COLUMNS = IDENTITY + SOURCE + STATE + CONDITION + QUANTITY + QUALITY + TRACE
OBJECTS = ('state', 'params', 'qual', 'supplies')           # the JSON columns
KEY_COLUMNS = IDENTITY + SOURCE + ('state', 'params') + CONDITION + ('metric', 'qual', 'module')
STATUSES = ('measured', 'failed', 'skipped')
KINDS = ('scalar', 'verdict', 'attachment')
FLAGS = tuple(_shared_roles.load()['result_flag'])
# what a flag says about a row that was measured (``flags``: the words that apply, separated by spaces)
FLAG_WORDS = {
    'retried': 'the solver crashed in the first attempt of the point; the row is from the second',
    'cached': 'the result was reused from an earlier request of the same point',
    'degraded': 'a part of the circuit was not recognized; the split of the row is coarser',
    'warned': 'the tool or the solver log warned about the run of the point (a steady state that was not confirmed, '
              'SPCRTRF-15310 / SPCRTRF-15311, among them)',
    'unsteady': 'the periodic steady state converged, but the tstab transient before it ended without a detected '
                'steady state (SPCRTRF-15311): the TB Generator does not qualify the point (qualified false, failure '
                'class steady_state); the design steps read its values as measured, the delivery chain reads it as failed',
    'other_mode': 'the start-up transient settled at a frequency more than three times above or below the frequency '
                  'guess of the point: another mode of the network oscillates, not the tank (start_osc is 0)',
}
FAILURE_CLASSES = ('solver_crash', 'timeout', 'infrastructure', 'no_oscillation', 'steady_state', 'solver_error',
                   'extract_error', 'no_resonance')
BACKENDS = ('spectre', 'maestro', 'tsl')
VIEWS = ('schematic', 'extracted')
FIDELITIES = ('design', 'delivery', 'converge')
SMOKE = 'smoke'                                 # of the rows of a smoke plan, whatever they were solved with
# role of a supply or source (manifest ``supply_roles``); the roles that make up ``power``
SUPPLY_ROLES = {'core': 'supply of the oscillator', 'array_logic': 'separate supply of the array drivers',
                'bias': 'bias or control source', 'register_bit': 'ideal bit outputs of a register'}
POWER_ROLES = ('core', 'bias', 'register_bit')
UNITS = ('SI base units without multiples (Hz, V, A, W, Ohm, S, F, H, s); dB, dBc/Hz and deg for logarithmic and '
         'angular quantities; 1 for ratios, fractions and counts')

# canonical metric -> (unit, qualifier name or None, meaning)
METRICS = {
    # oscillator, periodic steady state
    'f0': ('Hz', None, 'oscillation frequency (fundamental of the periodic steady state)'),
    'power': ('W', None, 'DC power by the design rule: core supply, bias and control sources, register bit sources; '
              'without the array logic supply'),
    'power_supply': ('W', None, 'sum of the DC power of all supply sources of the fixture'),
    'power_bank_logic': ('W', None, 'DC power of the separate bank logic supply'),
    'power_dc': ('W', None, 'supply power of the DC operating point (no oscillation)'),
    'supply_power': ('W', 'supply', 'DC power delivered by one source'),
    'supply_current': ('A', 'supply', 'DC current delivered by one source, positive into the design'),
    'amp_diff_peak': ('V', None, 'differential fundamental peak voltage'),
    'amp_diff_pp': ('V', None, 'differential peak-to-peak swing'),
    'amp_p_peak': ('V', None, 'single-ended fundamental peak, positive output'),
    'amp_n_peak': ('V', None, 'single-ended fundamental peak, negative output'),
    'out_p_dc': ('V', None, 'DC level of the positive output'),
    'out_n_dc': ('V', None, 'DC level of the negative output'),
    'h2_ratio': ('1', None, 'differential second harmonic over the fundamental'),
    'h3_ratio': ('1', None, 'differential third harmonic over the fundamental'),
    'se_h2_ratio': ('1', None, 'single-ended second harmonic over the fundamental'),
    'cm_h2': ('V', None, 'common-mode second-harmonic amplitude'),
    'z2': ('Ohm', 'mode', 'large-signal second-harmonic return impedance at 2 f0 (part: mag | phase)'),
    'pn': ('dBc/Hz', 'offset_hz', 'single-sideband phase noise'),
    'fom': ('dB', 'offset_hz', 'figure of merit 20 log10(f0/offset) - PN - 10 log10(power/1 mW), positive'),
    'fom_supply': ('dB', 'offset_hz', 'the same figure of merit with power_supply instead of power'),
    # start-up transient
    'start_osc': ('1', None, 'start-up verdict of the transient: 1 oscillates, 0 does not'),
    'start_f0': ('Hz', None, 'frequency in the late window of the start-up transient'),
    'start_amp': ('V', None, 'differential peak amplitude in the late window of the start-up transient'),
    # small-signal second-harmonic (common-mode) return path
    'z2f_passive': ('Ohm', 'mode', 'mode impedance at twice the reference frequency, core unbiased (part: mag | phase)'),
    'z2f_active': ('Ohm', 'mode', 'mode impedance at twice the reference frequency, DC operating point (part)'),
    'z2f_passive_cal': ('Ohm', 'mode', 'unbiased mode impedance calibrated to the large-signal one (part)'),
    'z2f_active_cal': ('Ohm', 'mode', 'operating-point mode impedance calibrated to the large-signal one (part)'),
    'fres_passive': ('Hz', 'mode', 'frequency of the largest mode impedance, core unbiased'),
    'zres_passive': ('Ohm', 'mode', 'largest mode impedance, core unbiased'),
    'fres_active': ('Hz', 'mode', 'frequency of the largest mode impedance, DC operating point'),
    'zres_active': ('Ohm', 'mode', 'largest mode impedance, DC operating point'),
    'dm_z2f': ('Ohm', None, 'differential-mode impedance at twice the reference frequency (part: mag | phase)'),
    'dm_fres': ('Hz', None, 'frequency of the largest differential-mode impedance'),
    'dm_zres': ('Ohm', None, 'largest differential-mode impedance'),
    'f0_est': ('Hz', None, 'oscillation frequency estimated from the differential-mode resonance'),
    # bias replica
    'bias_iref': ('A', None, 'replica current at the bias voltage of the point'),
    'bias_iv': ('A', None, 'replica current versus the swept bias voltage (curve, attachment)'),
    'zcurve_passive': ('Ohm', 'mode', 'mode impedance versus frequency, core unbiased (curve, attachment)'),
    'zcurve_active': ('Ohm', 'mode', 'mode impedance versus frequency, DC operating point (curve, attachment)'),
    'zcurve_dm': ('Ohm', None, 'differential-mode impedance versus frequency (curve, attachment)'),
    'noise_contrib': ('1', 'offset_hz', 'noise contribution table at one offset (attachment)'),
    # capacitor bank alone
    'bank_c': ('F', None, 'capacitance of the bank alone at one code'),
    'bank_g': ('S', None, 'conductance of the bank alone at one code'),
    'bank_q': ('1', None, 'quality factor of the bank alone at one code'),
    'bank_c_ratio': ('1', None, 'capacitance at code 0 over the capacitance at the highest code'),
    'bank_dc_lsb': ('F', None, 'capacitance step per LSB'),
    'bank_q_min': ('1', None, 'lowest quality factor over the codes'),
    'bank_q_max': ('1', None, 'highest quality factor over the codes'),
    # small-signal tank scan
    'f_res': ('Hz', None, 'small-signal tank resonance (Im Z11 = 0 of the complete circuit)'),
    'f_res_lc': ('Hz', None, 'resonance of the inductor and the banks alone'),
    'f_eval': ('Hz', None, 'frequency the small-signal quantities are evaluated at'),
    'rp': ('Ohm', None, 'differential parallel resistance of the loaded tank, 1 / G_loss'),
    'rp_lc': ('Ohm', None, 'parallel resistance of the inductor and the banks alone'),
    'g_loss': ('S', None, 'loss conductance of the loaded tank'),
    'g_neg': ('S', None, 'conductance supplied by the core transconductance'),
    'g_lc': ('S', None, 'conductance of the inductor and the banks'),
    'g_core_load': ('S', None, 'what the core absorbs besides its transconductance'),
    'margin': ('1', None, 'start-up margin G_neg / G_loss'),
    'gm': ('S', None, 'core transconductance, positive'),
    'gm_rp': ('1', None, 'gm times the loaded parallel resistance'),
    'gm_z21': ('1', None, 'small-signal loop gain gm times the transimpedance from the drains to the gates'),
    'startup_gain': ('1', 'read_at', 'loop gain gm_z21 at start-up by the design rule: read at the oscillation frequency of the '
                     'point (hb_frequency), without oscillation at the tank resonance (tank_resonance)'),
    'z21': ('Ohm', None, 'transimpedance from the drain port to the gate port (the loaded Rp for one port)'),
    'gate_ratio': ('1', None, 'gate over drain voltage ratio'),
    'q_lc': ('1', None, 'quality factor of the inductor and the banks'),
    'q_loaded': ('1', None, 'quality factor of the loaded tank'),
    'c_eff': ('F', None, 'effective tank capacitance'),
    'l_eff': ('H', None, 'effective tank inductance'),
    'module_sum_error': ('1', None, 'relative closure error of the module admittances against the port admittance'),
    'mod_g': ('S', None, 'in-circuit conductance of one module at the evaluation frequency'),
    'mod_b': ('S', None, 'in-circuit susceptance of one module'),
    'mod_c': ('F', None, 'in-circuit capacitance of one module (capacitive modules)'),
    'mod_l': ('H', None, 'in-circuit inductance of one module (inductive modules)'),
    'mod_q': ('1', None, 'in-circuit quality factor of one module'),
    'mod_share': ('1', None, 'share of one module in the loss conductance, as a fraction'),
    'dev_gm': ('S', 'device', 'transconductance of one device at the operating point'),
    'dev_gds': ('S', 'device', 'output conductance of one device'),
    'dev_id': ('A', 'device', 'drain current of one device'),
    'dev_vgs': ('V', 'device', 'gate-source voltage of one device'),
    'dev_vds': ('V', 'device', 'drain-source voltage of one device'),
    'dev_vth': ('V', 'device', 'threshold voltage of one device'),
    'dev_vdsat': ('V', 'device', 'saturation voltage of one device'),
    # derived over codes
    'f_step': ('Hz', None, 'frequency step from the previous main code'),
    'kvco_lsb': ('Hz', None, 'frequency step per LSB of the main code'),
    'tr': ('1', None, 'tuning range as a fraction of the centre frequency'),
}

# complex quantities: two rows, qual.part; the unit is that of the part
COMPLEX = ('z2', 'z2f_passive', 'z2f_active', 'z2f_passive_cal', 'z2f_active_cal', 'dm_z2f')
PARTS = {'mag': 'Ohm', 'phase': 'deg'}
VERDICTS = ('start_osc',)
CURVES = ('bias_iv', 'zcurve_passive', 'zcurve_active', 'zcurve_dm', 'noise_contrib')

# module names: the role words of vco-shared (the slot roles of packaged.json and the module kinds gm, bias,
# fixed_cap) and, for what no role describes, other and tie.  The nine fixed categories of the tank scan and the
# categories of Tank Scan Lab are aliases.
_ROLES = _shared_roles.load()
MODULES = tuple(_ROLES['part_role'])
MODULE_ALIASES = {'array_main': 'bank', 'array_aux': 'aux_bank', 'inductor': 'tank_inductor', 'cm_inductor': 'tail_inductor',
                  'merge': 'tie', 'core': 'gm', 'main': 'bank', 'aux': 'aux_bank', 'resistor_array': 'tail_r'}

_MW, _PCT = 1e-3, 1e-2
_OFFSET_WORDS = {'10k': 1e4, '100k': 1e5, '1m': 1e6, '10m': 1e7}
_RESULT = {'frequency_hz': 'f0', 'power_mw': ('power', _MW), 'amplitude_diff_peak_v': 'amp_diff_peak',
           'power_bank_logic_mw': ('power_bank_logic', _MW)}
_TANK = {'f0_hz': 'f_res', 'f0_lc_hz': 'f_res_lc', 'rp_ohm': 'rp', 'rp_lc_ohm': 'rp_lc', 'g_loss_s': 'g_loss', 'g_neg_s': 'g_neg',
         'g_core_load_s': 'g_core_load', 'margin': 'margin', 'gm_s': 'gm', 'gm_rp': 'gm_rp', 'gm_z21': 'gm_z21', 'z21_ohm': 'z21',
         'gate_drain_ratio': 'gate_ratio', 'q_lc': 'q_lc', 'q_loaded': 'q_loaded', 'c_eff_f': 'c_eff', 'l_eff_h': 'l_eff',
         'dc_power_mw': ('power_dc', _MW), 'module_sum_error': 'module_sum_error'}
_MODULE = {'g_s': 'mod_g', 'b_s': 'mod_b', 'c_f': 'mod_c', 'l_h': 'mod_l', 'q': 'mod_q', 'share_pct': ('mod_share', _PCT)}
_DEVICE = {'gm_s': 'dev_gm', 'gds_s': 'dev_gds', 'id_a': 'dev_id', 'vgs_v': 'dev_vgs', 'vds_v': 'dev_vds', 'vth_v': 'dev_vth',
           'vdsat_v': 'dev_vdsat'}
# source -> {field name (lower case) -> metric | (metric, factor) | (metric, factor, qual_name, qual_value)}
ALIASES = {
    # result.json "metrics" of launch simulate; codes.csv of the delivery folder of stages; pvt_grid.csv
    'result': dict(_RESULT, gain='gm_z21'),
    'pvt_grid': dict(_RESULT, gain='gm_z21'),
    # evidence/hb.csv
    'hb_csv': {'f_hz': 'f0', 'power_mw': ('power', _MW), 'amp_diff_peak_v': 'amp_diff_peak', 'dc_power_mw': ('power_dc', _MW)},
    # codes.csv of the delivery (delivery._codes_csv)
    'codes_csv': {'f_hz': 'f0', 'power_mw': ('power', _MW), 'amp_diff_peak_v': 'amp_diff_peak', 'gm_z21': 'gm_z21',
                  'step_hz': 'f_step', 'kvco_hz_per_lsb': 'kvco_lsb', 'power_supply_mw': ('power_supply', _MW)},
    # evidence/pvt_points.csv
    'pvt_points': {'f_hz': 'f0', 'power_mw': ('power', _MW), 'amp_diff_peak_v': 'amp_diff_peak', 'gain': 'gm_z21',
                   'tt_tr_pct': ('tr', _PCT), 'band_tr_pct': ('tr', _PCT)},
    # loopgain.json (vco.loopgain.v3) and evidence/loopgain.csv
    'loopgain': {'f_hz': 'f_eval', 'rp_diff_ohm': 'rp', 'g_loss_s': 'g_loss', 'g_neg_s': 'g_neg', 'margin': 'margin',
                 'gm_sum_ext_s': 'gm', 'gm_rp_ext': 'gm_rp', 'gm_z21_ext': 'gm_z21', 'z21_ohm': 'z21',
                 'gate_drain_ratio': 'gate_ratio', 'dc_power_mw': ('power_dc', _MW), 'gm_loop': 'gm_z21', 'gm_rp': 'gm_rp',
                 'rp_ohm': 'rp', 'n': 'gate_ratio'},
    # tankscan.json (vco.tankscan.v1) and the per-code loopgain.json of a tank scan: the loop-gain keys, evaluated at
    # the resonance, so f_hz is the resonance itself
    'tankscan_json': {'f_hz': 'f_res', 'rp_diff_ohm': 'rp', 'g_loss_s': 'g_loss', 'g_neg_s': 'g_neg', 'margin': 'margin',
                      'gm_sum_ext_s': 'gm', 'gm_rp_ext': 'gm_rp', 'gm_z21_ext': 'gm_z21', 'z21_ohm': 'z21',
                      'gate_drain_ratio': 'gate_ratio', 'dc_power_mw': ('power_dc', _MW)},
    # tank scan: evidence/tank_scan.csv, tankscan_lab.json, tsl.scan.v1 code records
    'tankscan': dict(_TANK, rp_loaded_ohm='rp', g_lc_s='g_lc', gate_ratio='gate_ratio', f_eval_hz='f_eval'),
    'tankscan_module': dict(_MODULE),
    'tankscan_device': dict(_DEVICE),
    # TB Generator outputs (the patterns of _PATTERNS add the offsets and the supplies)
    'tbgen': {'vco_hb_f0_hz': 'f0', 'vco_hb_diff_peak_v': 'amp_diff_peak', 'vco_hb_diff_vpp_v': 'amp_diff_pp',
              'vco_hb_p_peak_v': 'amp_p_peak', 'vco_hb_n_peak_v': 'amp_n_peak', 'vco_hb_p_dc_v': 'out_p_dc',
              'vco_hb_n_dc_v': 'out_n_dc', 'vco_hb_h2_ratio': 'h2_ratio', 'vco_hb_h3_ratio': 'h3_ratio',
              'vco_hb_se_h2_ratio': 'se_h2_ratio', 'vco_hb_cm_h2_v': 'cm_h2', 'vco_hb_pdc_total_w': 'power_supply',
              'vco_hb_z2_mag_ohm': ('z2', 1.0, {'part': 'mag'}), 'vco_hb_z2_phase_deg': ('z2', 1.0, {'part': 'phase'}),
              'vco_start_amp_v': 'start_amp',
              'vco_start_f0_hz': 'start_f0', 'vco_start_osc': 'start_osc', 'vco_bias_iref_a': 'bias_iref',
              'vco_bias_iv_a': 'bias_iv', 'vco_bank_c_f': 'bank_c', 'vco_bank_g_s': 'bank_g', 'vco_bank_q': 'bank_q',
              'vco_bank_c_ratio': 'bank_c_ratio', 'vco_bank_dc_lsb_f': 'bank_dc_lsb', 'vco_bank_q_min': 'bank_q_min',
              'vco_bank_q_max': 'bank_q_max'},
    # cmtest.json rows (flattened: passive.z_ohm -> passive_z_ohm) and evidence/cm.csv
    'cm': {'passive_z_ohm': ('z2f_passive', 1.0, {'part': 'mag'}), 'passive_phase_deg': ('z2f_passive', 1.0, {'part': 'phase'}),
           'active_z_ohm': ('z2f_active', 1.0, {'part': 'mag'}), 'active_phase_deg': ('z2f_active', 1.0, {'part': 'phase'}),
           'passive_cal_z_ohm': ('z2f_passive_cal', 1.0, {'part': 'mag'}),
           'passive_cal_phase_deg': ('z2f_passive_cal', 1.0, {'part': 'phase'}),
           'active_cal_z_ohm': ('z2f_active_cal', 1.0, {'part': 'mag'}),
           'active_cal_phase_deg': ('z2f_active_cal', 1.0, {'part': 'phase'}),
           'f0_est_hz': 'f0_est', 'z2_ohm': ('z2', 1.0, {'part': 'mag'}), 'z2_phase_deg': ('z2', 1.0, {'part': 'phase'}),
           'f0_hz': 'f0'},
    # rows of launch bank-ac (result.json "rows")
    'bank': {'c_f': 'bank_c', 'g_s': 'bank_g', 'q': 'bank_q'},
}


def _token(text):
    """Offset of a TB Generator output name: digits with ``p`` for the decimal point (``12345p5``, ``1e16``)."""
    return float(text.replace('p', '.'))


# (sources, pattern (any case), metric, factor, qualifier name, group -> qualifier value)
def _pattern(text):
    return re.compile(text, re.I)


_PATTERNS = (
    (('result', 'pvt_grid'), _pattern(r'pn_(\d+)_dbc_hz'), 'pn', 1.0, 'offset_hz', float),
    (('result', 'pvt_grid'), _pattern(r'fom_(\d+)_db'), 'fom', 1.0, 'offset_hz', float),
    (('codes_csv',), _pattern(r'pn_(\d+)'), 'pn', 1.0, 'offset_hz', float),
    (('codes_csv',), _pattern(r'fom_(\d+)'), 'fom', 1.0, 'offset_hz', float),
    (('hb_csv',), _pattern(r'pn_(10k|100k|1m|10m)'), 'pn', 1.0, 'offset_hz', lambda t: _OFFSET_WORDS[t.lower()]),
    (('hb_csv',), _pattern(r'fom_(10k|100k|1m|10m)'), 'fom', 1.0, 'offset_hz', lambda t: _OFFSET_WORDS[t.lower()]),
    (('tbgen',), _pattern(r'vco_hbnoise_pn_([0-9pe]+)hz_dbc_hz'), 'pn', 1.0, 'offset_hz', _token),
    # the figure of merit of the TB Generator uses the supplies only
    (('tbgen',), _pattern(r'vco_hbnoise_fom_([0-9pe]+)hz_db'), 'fom_supply', 1.0, 'offset_hz', _token),
    (('tbgen',), _pattern(r'vco_hb_(reg_\w+)_idc_a'), 'supply_current', 1.0, 'supply', str),
    (('tbgen',), _pattern(r'vco_hb_(reg_\w+)_pdc_w'), 'supply_power', 1.0, 'supply', str),
    (('tbgen',), _pattern(r'vco_hb_(\w+)_src_idc_a'), 'supply_current', 1.0, 'supply', str),
    (('tbgen',), _pattern(r'vco_hb_(\w+)_src_pdc_w'), 'supply_power', 1.0, 'supply', str),
)


class ResultsError(ValueError):
    pass


# ------------------------------------------------------------------------------------------------- vocabulary

def canonical(name, source):
    """A field name of an existing output as (metric, factor, qual or None), or None when ``source`` has no such
    field.  ``value * factor`` is the value in the canonical unit."""
    if source not in ALIASES:
        raise ResultsError('unknown alias source %r (known: %s)' % (source, ', '.join(sorted(ALIASES))))
    entry = ALIASES[source].get(str(name).lower())
    if entry is not None:
        entry = (entry,) if isinstance(entry, str) else tuple(entry)
        return (entry[0], entry[1] if len(entry) > 1 else 1.0, dict(entry[2]) if len(entry) > 2 else None)
    for sources, pattern, metric, factor, qual, convert in _PATTERNS:
        if source in sources:
            match = pattern.fullmatch(str(name))
            if match:
                return metric, factor, {qual: convert(match.group(1))}
    return None


def unit_of(metric):
    if metric not in METRICS:
        raise ResultsError('metric %r is not in the vocabulary' % (metric,))
    return METRICS[metric][0]


def module_name(name):
    """Canonical module name (a slot role, or core / bias / fixed_cap / other / tie) of a module word; unknown words
    are kept, lower case."""
    if name in (None, ''):
        return ''
    word = str(name).strip().lower()
    return MODULE_ALIASES.get(word, word)


def alias_table():
    """Every alias as rows (source, field, metric, unit, factor, qualifier), for documentation and reports."""
    rows = []
    for source in sorted(ALIASES):
        for field in sorted(ALIASES[source]):
            metric, factor, qual = canonical(field, source)
            rows.append(dict(source=source, field=field, metric=metric,
                             unit=PARTS[qual['part']] if qual and 'part' in qual else unit_of(metric), factor=factor,
                             qualifier=' '.join('%s=%s' % kv for kv in sorted((qual or {}).items()))))
    for sources, pattern, metric, factor, qual, _convert in _PATTERNS:
        for source in sources:
            rows.append(dict(source=source, field=pattern.pattern, metric=metric, unit=unit_of(metric), factor=factor,
                             qualifier=qual + '=<group 1>'))
    return rows


# ------------------------------------------------------------------------------------------------- power

def design_power(source_power, supply_roles):
    """``power`` of the design rule in W from {supply or source: W} and {supply or source: role}: the sum over the
    roles of ``POWER_ROLES``; None when one of those sources has no power."""
    names = [name for name, role in (supply_roles or {}).items() if role in POWER_ROLES]
    if not names or any(source_power.get(name) is None for name in names):
        return None
    return float(sum(source_power[name] for name in sorted(names)))


def figure_of_merit(f0, offset, pn, power):
    """20 log10(f0 / offset) - PN - 10 log10(power / 1 mW), positive; None without a positive power."""
    if f0 is None or pn is None or not power or power <= 0 or f0 <= 0:
        return None
    return 20 * math.log10(f0 / offset) - pn - 10 * math.log10(power * 1e3)


# ------------------------------------------------------------------------------------------------- rows

def _json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _object(value, what):
    """A JSON column as a dictionary ({} for none); JSON text is accepted."""
    if value in (None, '', {}):
        return {}
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, dict):
        raise ResultsError('%s must be an object' % what)
    return json.loads(_json(value))


def object_text(value, what='value'):
    """Canonical JSON text (sorted keys) of a JSON column; '' for none."""
    value = _object(value, what)
    return _json(value) if value else ''


def state_text(state):
    """Canonical JSON text of a state (register codes and per-code bias); '' for no state."""
    return object_text(state, 'state')


def row(**fields):
    """One row with every column: checks the metric against the vocabulary and fills its unit and kind; ``state``,
    ``params``, ``qual`` and ``supplies`` are dictionaries (or JSON text); ``module`` is normalized to its role word."""
    unknown = sorted(k for k in fields if k not in COLUMNS)
    if unknown:
        raise ResultsError('unknown column(s) ' + ', '.join(unknown))
    out = {k: None for k in COLUMNS}
    out.update(fields)
    metric = out['metric']
    unit, qualifier, _meaning = METRICS.get(metric) or (None, None, None)
    if unit is None:
        raise ResultsError('metric %r is not in the vocabulary' % (metric,))
    for column in OBJECTS:
        out[column] = _object(out[column], column)
    part = out['qual'].get('part')
    if metric in COMPLEX:
        if part not in PARTS:
            raise ResultsError('metric %s is complex: qual.part is mag or phase' % metric)
        unit = PARTS[part]
    elif part is not None:
        raise ResultsError('metric %s has no parts' % metric)
    others = set(out['qual']) - {'part'}
    if others and qualifier is not None and qualifier not in others:
        raise ResultsError('metric %s takes the qualifier %s, not %s' % (metric, qualifier, ', '.join(sorted(others))))
    if out['unit'] in (None, ''):
        out['unit'] = unit
    elif out['unit'] != unit:
        raise ResultsError('metric %s is in %s, not %s' % (metric, unit, out['unit']))
    out['module'] = module_name(out['module'])
    out['status'] = out['status'] or 'measured'
    if out['status'] not in STATUSES:
        raise ResultsError('status must be one of ' + ', '.join(STATUSES))
    out['kind'] = out['kind'] or ('attachment' if out['attachment'] or metric in CURVES
                                  else 'verdict' if metric in VERDICTS else 'scalar')
    for key, known in (('backend', BACKENDS), ('view', VIEWS), ('fidelity', FIDELITIES + (SMOKE,)), ('kind', KINDS),
                       ('failure_class', FAILURE_CLASSES)):
        if out[key] not in (None, '') and out[key] not in known:
            raise ResultsError('%s must be one of %s' % (key, ', '.join(known)))
    flags = str(out['flags'] or '').split()
    if set(flags) - set(FLAGS):
        raise ResultsError('flags are ' + ', '.join(FLAGS))
    out['flags'] = ' '.join(flags) or None
    value = out['value']
    if isinstance(value, bool):
        out['value'] = float(value)
    elif isinstance(value, (int, float)):
        out['value'] = float(value) if math.isfinite(value) else None
    return out


def row_key(item):
    """The key of a row: identity, source, state, params, condition, metric, qual and module."""
    out = []
    for column in KEY_COLUMNS:
        value = item.get(column)
        if column in OBJECTS:
            value = object_text(value, column)
        elif value is None:
            value = ''
        out.append(value)
    return tuple(out)


def rows_from(values, source, **common):
    """Rows of a mapping {field name of an existing output: value}: every field ``source`` knows becomes a row in the
    canonical name and unit; the other fields are returned as the second value.  ``qual`` of ``common`` (the mode of
    a 2f output) is merged with that of the field."""
    rows, rest = [], {}
    shared = _object(common.pop('qual', None), 'qual')
    for name, value in values.items():
        found = canonical(name, source)
        if found is None or isinstance(value, bool) or not isinstance(value, (int, float)):
            rest[name] = value
            continue
        metric, factor, qual = found
        rows.append(row(metric=metric, value=float(value) * factor, qual=dict(shared, **(qual or {})), **common))
    return rows, rest


# ------------------------------------------------------------------------------------------------- files

def manifest_path(path):
    path = Path(path)
    return path.with_name(path.stem + '.manifest.json')


def _cell(value):
    if value is None:
        return ''
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, float):
        return repr(value) if math.isfinite(value) else ''
    if isinstance(value, (dict, list)):
        return _json(value) if value else ''
    return str(value)


def _relative(value, base):
    if value in (None, ''):
        return ''
    value = str(value)
    return os.path.relpath(value, base) if os.path.isabs(value) else value


def _lines(rows, base):
    out = []
    for item in rows:
        item = row(**item)
        cells = dict(item, run_dir=_relative(item['run_dir'], base), attachment=_relative(item['attachment'], base))
        out.append([_cell(cells.get(column)) for column in COLUMNS])
    return out


FIXTURE_TYPES = ('dut', 'component', 'aux')
AUX_TESTS = ('BIAS_DC',)            # an auxiliary circuit beside the DUT (the bias replica)


def fixture_of(test):
    """Fixture type of a test: a capacitor bank alone is a ``component`` (its slot is the module of its register),
    the bias replica is an ``aux`` circuit, every other test (the tank scan included) simulates the whole ``dut``."""
    test = str(test)
    if test.startswith('BANK_AC'):
        slot = 'bank' if test == 'BANK_AC' else module_name(test[len('BANK_AC_'):])
        return {'type': 'component', 'slots': [slot]}
    if test in AUX_TESTS:
        return {'type': 'aux'}
    return {'type': 'dut'}


def _fixtures(rows):
    """Fixture type of every test of the rows (``fixture_of``)."""
    out = {}
    for item in rows:
        test = item.get('test')
        if test:
            out[test] = fixture_of(test)
    return out


def _merge(old, new, what):
    out = dict(old or {})
    for key, value in (new or {}).items():
        if out.get(key, value) != value:
            raise ResultsError('%s %s: %r in the table, %r in the new rows' % (what, key, out[key], value))
        out[key] = value
    return out


def _write(path, lines, producer, supply_roles, fixtures, about=None):
    path = Path(path)
    unknown = sorted(set(supply_roles.values()) - set(SUPPLY_ROLES))
    if unknown:
        raise ResultsError('unknown supply role(s) ' + ', '.join(unknown))
    tmp = path.with_name(path.name + '.%d.tmp' % os.getpid())
    with open(tmp, 'w', newline='', encoding='utf-8') as stream:
        writer = csv.writer(stream)
        writer.writerow(COLUMNS)
        writer.writerows(lines)
    os.replace(tmp, path)
    return _write_manifest(path, len(lines), producer, supply_roles, fixtures, about)


def _write_manifest(path, count, producer, supply_roles, fixtures, about=None):
    path = Path(path)
    unknown = sorted(set(supply_roles.values()) - set(SUPPLY_ROLES))
    if unknown:
        raise ResultsError('unknown supply role(s) ' + ', '.join(unknown))
    manifest = dict(schema=MANIFEST_SCHEMA, table=dict(schema=SCHEMA, file=path.name, rows=int(count)),
                    producer=producer or default_producer(), columns=list(COLUMNS), extension_columns=[],
                    vocabulary=dict(VOCABULARY),
                    metrics={name: dict(unit=value[0], qualifier=value[1], meaning=value[2])
                             for name, value in sorted(METRICS.items())},
                    complex_metrics=list(COMPLEX), modules=list(MODULES), module_aliases=dict(MODULE_ALIASES),
                    supply_roles=dict(sorted(supply_roles.items())), supply_role_words=dict(SUPPLY_ROLES),
                    power_roles=list(POWER_ROLES), fixtures=dict(sorted(fixtures.items())), units=UNITS,
                    flags=dict(FLAG_WORDS),
                    conventions=dict(fom='positive, larger is better; with power (fom_supply: with power_supply)',
                                     paths='run_dir and attachment are relative to the directory of the table',
                                     json='state, params, qual, supplies: JSON objects with sorted keys',
                                     key=list(KEY_COLUMNS)),
                    **({'run': about} if about else {}), updated=time.strftime('%Y-%m-%dT%H:%M:%S%z'))
    mpath = manifest_path(path)
    mtmp = mpath.with_name(mpath.name + '.%d.tmp' % os.getpid())
    mtmp.write_text(json.dumps(manifest, indent=1, ensure_ascii=False, allow_nan=False) + '\n', encoding='utf-8')
    os.replace(mtmp, mpath)
    return manifest


def default_producer():
    from ..kernel import site
    return {'tool': 'vco-design-studio.measure', 'version': site.version()}


class _Locked:
    """Exclusive advisory lock beside the table: appends of several processes do not interleave."""

    def __init__(self, path):
        self.path = Path(path).with_name(Path(path).name + '.lock')

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.stream = open(self.path, 'w')
        fcntl.flock(self.stream, fcntl.LOCK_EX)
        return self

    def __exit__(self, *_exc):
        fcntl.flock(self.stream, fcntl.LOCK_UN)
        self.stream.close()


def write(path, rows, *, producer=None, supply_roles=None, fixtures=None, about=None):
    """Write the table and its manifest (replacing an existing table). Returns the manifest.

    supply_roles: {supply or source name: role of ``SUPPLY_ROLES``} (``run_tests`` returns it); fixtures: {test:
    {'type': 'dut' | 'component' | 'aux', 'slots': [...]}}, by default derived from the tests of the rows (``fixture_of``);
    about: what the producer states of its run (section ``run`` of the manifest: plan, views, post-layout netlist)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = list(rows)
    with _Locked(path):
        return _write(path, _lines(rows, path.parent), producer, dict(supply_roles or {}),
                      dict(_fixtures(rows), **(fixtures or {})), about)


def append(path, rows, *, producer=None, supply_roles=None, fixtures=None):
    """Append rows (creating the table when it does not exist); the columns are fixed, so the rows already there stay
    as they are: the new lines are written at the end of the file (a table that many measurements append to is not
    rewritten each time) and the manifest is updated.  A supply role or fixture type that contradicts the manifest
    is an error. Returns the manifest (``table.rows``: the number of rows after the append, so the rows of this call
    are the last ``len(rows)``)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = list(rows)
    with _Locked(path):
        if not path.is_file():
            return _write(path, _lines(rows, path.parent), producer, dict(supply_roles or {}),
                          dict(_fixtures(rows), **(fixtures or {})))
        old = {}
        with open(path, newline='', encoding='utf-8') as stream:
            header = next(csv.reader(stream), None)
        if header != list(COLUMNS):
            raise ResultsError('%s does not have the columns of this %s table' % (path, SCHEMA))
        if manifest_path(path).is_file():
            old = json.loads(manifest_path(path).read_text(encoding='utf-8'))
        roles = _merge(old.get('supply_roles'), supply_roles, 'supply')
        kinds = _merge(old.get('fixtures'), dict(_fixtures(rows), **(fixtures or {})), 'test')
        count = (old.get('table') or {}).get('rows')
        if not isinstance(count, int) or isinstance(count, bool):
            count = len(_raw(path)[1])                # no usable manifest: count the rows that are there
        lines = _lines(rows, path.parent)
        with open(path, 'a', newline='', encoding='utf-8') as stream:
            csv.writer(stream).writerows(lines)
        return _write_manifest(path, count + len(lines), producer, roles, kinds, old.get('run'))


def _raw(path):
    with open(path, newline='', encoding='utf-8') as stream:
        reader = csv.reader(stream)
        header = next(reader, None)
        if header is None:
            raise ResultsError('empty table: %s' % path)
        return header, [line for line in reader]


def _number(text):
    try:
        return float(text)
    except ValueError:
        return text


def read(path, *, check=True):
    """Rows of a table as dictionaries: ``value`` and ``temp_c`` as numbers, the JSON columns as dictionaries,
    ``qualified`` as a boolean, other empty cells as None.  ``check``: the manifest beside the table must name this
    schema."""
    path = Path(path)
    if check:
        mpath = manifest_path(path)
        if not mpath.is_file():
            raise ResultsError('no manifest beside the table: %s' % mpath)
        manifest = json.loads(mpath.read_text(encoding='utf-8'))
        if (manifest.get('table') or {}).get('schema') != SCHEMA:
            raise ResultsError('%s is not an %s manifest' % (mpath, SCHEMA))
    header, lines = _raw(path)
    missing = [c for c in COLUMNS if c not in header]
    if missing:
        raise ResultsError('columns missing in %s: %s' % (path, ', '.join(missing)))
    rows = []
    for line in lines:
        item = {column: (line[k] if k < len(line) and line[k] != '' else None) for k, column in enumerate(header)}
        for column in OBJECTS:
            item[column] = json.loads(item[column]) if item[column] else {}
        for key in ('value', 'temp_c'):
            item[key] = float(item[key]) if item[key] is not None else None
        if item['sample'] is not None:
            item['sample'] = int(float(item['sample']))
        if item['qualified'] is not None:
            item['qualified'] = item['qualified'] == 'true'
        item['module'] = item['module'] or ''
        rows.append(item)
    return rows


def flat(rows):
    """The export view of rows: (columns, rows) where every JSON column is followed by one column per name,
    ``state.<register>`` (``state.bias.<variable>``), ``params.<name>``, ``supplies.<name>``, ``qual.<name>``."""
    def leaves(value, prefix):
        for key, item in value.items():
            if isinstance(item, dict):
                yield from leaves(item, prefix + key + '.')
            else:
                yield prefix + key, item

    out, names = [], {column: [] for column in OBJECTS}
    for item in rows:
        item = dict(item)
        for column in OBJECTS:
            for name, value in list(leaves(_object(item.get(column), column), column + '.')):
                item[name] = value
                if name not in names[column]:
                    names[column].append(name)
        out.append(item)
    columns = []
    for column in COLUMNS:
        columns.append(column)
        columns += sorted(names.get(column, []))
    return columns, out


def export_flat(path, rows):
    """Write the export view (``flat``) of rows as a CSV file.  It is a view: it has no manifest and is not read back."""
    columns, rows = flat(rows)
    with open(path, 'w', newline='', encoding='utf-8') as stream:
        writer = csv.writer(stream)
        writer.writerow(columns)
        writer.writerows([[_cell(item.get(column)) for column in columns] for item in rows])


def resolve(path, relative):
    """Absolute path of a ``run_dir`` / ``attachment`` cell of the table at ``path``."""
    return None if relative in (None, '') else str((Path(path).parent / relative).resolve())


# ------------------------------------------------------------------------------------------------- queries

def _same(a, b):
    if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool) and not isinstance(b, bool):
        return math.isclose(float(a), float(b), rel_tol=1e-12, abs_tol=0.0)
    return a == b


def select(rows, **where):
    """Rows whose columns equal the given values.  The JSON columns (dictionaries or JSON text) compare as canonical
    JSON; ``corner=''`` (or None) selects rows without a named corner; numbers compare numerically."""
    unknown = sorted(k for k in where if k not in COLUMNS)
    if unknown:
        raise ResultsError('unknown column(s) ' + ', '.join(unknown))
    want = dict(where)
    for key in OBJECTS:
        if key in want:
            want[key] = object_text(want[key], key)
    out = []
    for item in rows:
        for key, value in want.items():
            have = item.get(key)
            if key in OBJECTS:
                have = object_text(have, key)
            elif key == 'module':
                have, value = have or '', module_name(value)
            if value in (None, '') and have in (None, ''):
                continue
            if not _same(have, value):
                break
        else:
            out.append(item)
    return out


def metrics(rows, *, design_id, test, state, corner=None, fidelity='design', module='', status='measured', **where):
    """One group of metrics from a table: the rows of (design_id, test, state, corner, fidelity) and of ``module``
    ('' = the rows of the whole circuit) as {metric: value}; a qualified metric has the key (metric, value of each
    qualifier in the order of the qualifier names): ('pn', 1e6), ('z2', 'cm', 'mag').  ``status=None`` also returns
    failed rows (value None).  Two rows for the same key with different values are an error: narrow the query
    (params=, process=, ...)."""
    found = select(rows, design_id=design_id, test=test, state=state, corner=corner, fidelity=fidelity, module=module, **where)
    out = {}
    for item in found:
        if status is not None and item.get('status') != status:
            continue
        qual = _object(item.get('qual'), 'qual')
        key = (item['metric'],) + tuple(qual[name] for name in sorted(qual)) if qual else item['metric']
        if key in out and not _same(out[key], item['value']):
            raise ResultsError('several rows for %s in the selected group; narrow the query' % (key,))
        out[key] = item['value']
    return out
