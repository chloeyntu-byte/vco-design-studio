"""Result long table ``ic.results.v1``: one row per measured quantity, a CSV file with a manifest beside it.

    rows = [results.row(design_id=..., test='OSC_PN', metric='pn', qual_name='offset_hz', qual_value=1e6,
                        value=-114.9, state={'main': 10}, ...)]
    results.write('run/results.csv', rows)            # run/results.csv + run/results.manifest.json
    results.append('run/results.csv', more_rows)
    table = results.read('run/results.csv')
    got = results.metrics(table, design_id=..., test='OSC_PN', state={'main': 10}, corner='', fidelity='design')
    got['f0'], got[('pn', 1e6)]

Conventions of the table:

* units are SI base units without multiples (W, not mW; a share is a fraction, not a percentage); logarithmic and
  angular quantities keep dB, dBc/Hz and deg;
* the figure of merit is positive (larger is better);
* a qualifier (frequency offset, supply name, mode, device) has its own columns ``qual_name`` / ``qual_value`` and is
  never part of the metric name;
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

SCHEMA = 'ic.results.v1'
MANIFEST_SCHEMA = 'ic.results.manifest.v1'
VOCABULARY = {'id': 'vco.metrics', 'version': 1}
IDENTITY = ('design_id', 'layout_id', 'block', 'structure', 'pdk')
SOURCE = ('test', 'backend', 'view', 'fidelity')
STATE = ('state', 'state_label')
CONDITION = ('process', 'temp_c', 'supplies', 'corner', 'sample')
QUANTITY = ('metric', 'qual_name', 'qual_value', 'module', 'value', 'unit')
QUALITY = ('status', 'failure_class', 'qualified')
TRACE = ('run_dir', 'attachment', 'receipt_sha256', 'tool', 'tool_version', 'time')
# ``flags`` is not part of the ic.results.v1 draft: space-separated marks of a row (retried, cached, ...)
EXTENSION = ('flags',)
COLUMNS = IDENTITY + SOURCE + STATE + CONDITION + QUANTITY + QUALITY + TRACE + EXTENSION
STATE_PREFIX = 'state.'
STATUSES = ('measured', 'failed', 'skipped')
BACKENDS = ('spectre', 'maestro', 'tsl')
VIEWS = ('schematic', 'extracted')
FIDELITIES = ('design', 'delivery', 'converge')
UNITS = ('SI base units without multiples (Hz, V, A, W, Ohm, S, F, H, s); dB, dBc/Hz and deg for logarithmic and '
         'angular quantities; 1 for ratios, fractions and counts')

# canonical metric -> (unit, qualifier name or None, meaning)
METRICS = {
    # oscillator, periodic steady state
    'f0': ('Hz', None, 'oscillation frequency (fundamental of the periodic steady state)'),
    'power': ('W', None, 'DC power by the design rule: core supply, bias and control sources; without the bank logic supply'),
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
    'z2_mag': ('Ohm', 'mode', 'large-signal second-harmonic return impedance, magnitude at 2 f0'),
    'z2_phase': ('deg', 'mode', 'large-signal second-harmonic return impedance, phase at 2 f0'),
    'pn': ('dBc/Hz', 'offset_hz', 'single-sideband phase noise'),
    'fom': ('dB', 'offset_hz', 'figure of merit 20 log10(f0/offset) - PN - 10 log10(P/1 mW), positive'),
    # start-up transient
    'start_osc': ('1', None, 'start-up verdict of the transient: 1 oscillates, 0 does not'),
    'start_f0': ('Hz', None, 'frequency in the late window of the start-up transient'),
    'start_amp': ('V', None, 'differential peak amplitude in the late window of the start-up transient'),
    # small-signal second-harmonic (common-mode) return path
    'z2f_passive_mag': ('Ohm', 'mode', 'mode impedance at twice the reference frequency, core unbiased, magnitude'),
    'z2f_passive_phase': ('deg', 'mode', 'mode impedance at twice the reference frequency, core unbiased, phase'),
    'z2f_active_mag': ('Ohm', 'mode', 'mode impedance at twice the reference frequency, DC operating point, magnitude'),
    'z2f_active_phase': ('deg', 'mode', 'mode impedance at twice the reference frequency, DC operating point, phase'),
    'z2f_passive_cal_mag': ('Ohm', 'mode', 'unbiased mode impedance calibrated to the large-signal one, magnitude'),
    'z2f_passive_cal_phase': ('deg', 'mode', 'unbiased mode impedance calibrated to the large-signal one, phase'),
    'z2f_active_cal_mag': ('Ohm', 'mode', 'operating-point mode impedance calibrated to the large-signal one, magnitude'),
    'z2f_active_cal_phase': ('deg', 'mode', 'operating-point mode impedance calibrated to the large-signal one, phase'),
    'fres_passive': ('Hz', 'mode', 'frequency of the largest mode impedance, core unbiased'),
    'zres_passive': ('Ohm', 'mode', 'largest mode impedance, core unbiased'),
    'fres_active': ('Hz', 'mode', 'frequency of the largest mode impedance, DC operating point'),
    'zres_active': ('Ohm', 'mode', 'largest mode impedance, DC operating point'),
    'dm_z2f_mag': ('Ohm', None, 'differential-mode impedance at twice the reference frequency, magnitude'),
    'dm_z2f_phase': ('deg', None, 'differential-mode impedance at twice the reference frequency, phase'),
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
    'bank_c': ('F', 'freq_hz', 'capacitance of the bank alone at one code'),
    'bank_g': ('S', 'freq_hz', 'conductance of the bank alone at one code'),
    'bank_q': ('1', 'freq_hz', 'quality factor of the bank alone at one code'),
    'bank_c_ratio': ('1', 'freq_hz', 'capacitance at code 0 over the capacitance at the highest code'),
    'bank_dc_lsb': ('F', 'freq_hz', 'capacitance step per LSB'),
    'bank_q_min': ('1', 'freq_hz', 'lowest quality factor over the codes'),
    'bank_q_max': ('1', 'freq_hz', 'highest quality factor over the codes'),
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

# module names: the slot roles of packaged.json (bank, aux_bank, tail_r, ft_array, tank_inductor, tail_inductor) and,
# for the parts no slot describes, core, bias, fixed_cap, other and tie.  The nine fixed categories of the tank scan
# and the categories of Tank Scan Lab are kept as aliases.
MODULES = ('bank', 'aux_bank', 'tail_r', 'ft_array', 'tank_inductor', 'tail_inductor', 'core', 'bias', 'fixed_cap',
           'other', 'tie')
MODULE_ALIASES = {'array_main': 'bank', 'array_aux': 'aux_bank', 'inductor': 'tank_inductor', 'cm_inductor': 'tail_inductor',
                  'merge': 'tie', 'gm': 'core', 'main': 'bank', 'aux': 'aux_bank', 'resistor_array': 'tail_r'}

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
              'vco_hb_z2_mag_ohm': 'z2_mag', 'vco_hb_z2_phase_deg': 'z2_phase', 'vco_start_amp_v': 'start_amp',
              'vco_start_f0_hz': 'start_f0', 'vco_start_osc': 'start_osc', 'vco_bias_iref_a': 'bias_iref',
              'vco_bias_iv_a': 'bias_iv', 'vco_bank_c_f': 'bank_c', 'vco_bank_g_s': 'bank_g', 'vco_bank_q': 'bank_q',
              'vco_bank_c_ratio': 'bank_c_ratio', 'vco_bank_dc_lsb_f': 'bank_dc_lsb', 'vco_bank_q_min': 'bank_q_min',
              'vco_bank_q_max': 'bank_q_max'},
    # cmtest.json rows (flattened: passive.z_ohm -> passive_z_ohm) and evidence/cm.csv
    'cm': {'passive_z_ohm': 'z2f_passive_mag', 'passive_phase_deg': 'z2f_passive_phase', 'active_z_ohm': 'z2f_active_mag',
           'active_phase_deg': 'z2f_active_phase', 'passive_cal_z_ohm': 'z2f_passive_cal_mag',
           'passive_cal_phase_deg': 'z2f_passive_cal_phase', 'active_cal_z_ohm': 'z2f_active_cal_mag',
           'active_cal_phase_deg': 'z2f_active_cal_phase', 'f0_est_hz': 'f0_est', 'z2_ohm': 'z2_mag',
           'z2_phase_deg': 'z2_phase', 'f0_hz': 'f0'},
    # rows of launch bank-ac (result.json "rows")
    'bank': {'c_f': 'bank_c', 'g_s': 'bank_g', 'q': 'bank_q'},
}


def _token(text):
    """Offset of a TB Generator output name: digits with ``p`` for the decimal point (``12345p5``, ``1e16``)."""
    return float(text.replace('p', '.'))


# (sources, pattern on the lower-case name, metric, factor, qualifier name, group -> qualifier value)
_PATTERNS = (
    (('result', 'pvt_grid'), re.compile(r'pn_(\d+)_dbc_hz'), 'pn', 1.0, 'offset_hz', float),
    (('result', 'pvt_grid'), re.compile(r'fom_(\d+)_db'), 'fom', 1.0, 'offset_hz', float),
    (('codes_csv',), re.compile(r'pn_(\d+)'), 'pn', 1.0, 'offset_hz', float),
    (('codes_csv',), re.compile(r'fom_(\d+)'), 'fom', 1.0, 'offset_hz', float),
    (('hb_csv',), re.compile(r'pn_(10k|100k|1m|10m)'), 'pn', 1.0, 'offset_hz', _OFFSET_WORDS.get),
    (('hb_csv',), re.compile(r'fom_(10k|100k|1m|10m)'), 'fom', 1.0, 'offset_hz', _OFFSET_WORDS.get),
    (('tbgen',), re.compile(r'vco_hbnoise_pn_([0-9pe]+)hz_dbc_hz'), 'pn', 1.0, 'offset_hz', _token),
    (('tbgen',), re.compile(r'vco_hbnoise_fom_([0-9pe]+)hz_db'), 'fom', 1.0, 'offset_hz', _token),
    (('tbgen',), re.compile(r'vco_hb_(\w+)_src_idc_a'), 'supply_current', 1.0, 'supply', str.upper),
    (('tbgen',), re.compile(r'vco_hb_(\w+)_src_pdc_w'), 'supply_power', 1.0, 'supply', str.upper),
)


class ResultsError(ValueError):
    pass


# ------------------------------------------------------------------------------------------------- vocabulary

def canonical(name, source):
    """A field name of an existing output as (metric, factor, qual_name, qual_value), or None when ``source`` has no
    such field.  ``value * factor`` is the value in the canonical unit."""
    if source not in ALIASES:
        raise ResultsError('unknown alias source %r (known: %s)' % (source, ', '.join(sorted(ALIASES))))
    key = str(name).lower()
    entry = ALIASES[source].get(key)
    if entry is not None:
        entry = (entry,) if isinstance(entry, str) else tuple(entry)
        metric = entry[0]
        factor = entry[1] if len(entry) > 1 else 1.0
        return (metric, factor) + (tuple(entry[2:4]) if len(entry) > 3 else (None, None))
    for sources, pattern, metric, factor, qual, convert in _PATTERNS:
        if source in sources:
            match = pattern.fullmatch(key)
            if match:
                return metric, factor, qual, convert(match.group(1))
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
        for field, entry in sorted(ALIASES[source].items()):
            metric, factor, qual, value = canonical(field, source)
            rows.append(dict(source=source, field=field, metric=metric, unit=unit_of(metric), factor=factor,
                             qualifier=('%s=%s' % (qual, value)) if qual else ''))
    for sources, pattern, metric, factor, qual, _convert in _PATTERNS:
        for source in sources:
            rows.append(dict(source=source, field=pattern.pattern, metric=metric, unit=unit_of(metric), factor=factor,
                             qualifier=qual + '=<group 1>'))
    return rows


# ------------------------------------------------------------------------------------------------- rows

def _json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def state_text(state):
    """Canonical JSON text of a state (register codes and per-code bias); '' for no state."""
    if state in (None, '', {}):
        return ''
    if isinstance(state, str):
        state = json.loads(state)
    if not isinstance(state, dict):
        raise ResultsError('state must be an object')
    return _json(state)


def row(**fields):
    """One row with every column: checks the metric against the vocabulary and fills its unit; ``state`` and
    ``supplies`` may be dictionaries; ``module`` is normalized to its canonical name."""
    unknown = sorted(k for k in fields if k not in COLUMNS)
    if unknown:
        raise ResultsError('unknown column(s) ' + ', '.join(unknown))
    out = {k: None for k in COLUMNS}
    out.update(fields)
    metric = out['metric']
    unit, qualifier, _meaning = METRICS.get(metric) or (None, None, None)
    if unit is None:
        raise ResultsError('metric %r is not in the vocabulary' % (metric,))
    if out['unit'] in (None, ''):
        out['unit'] = unit
    elif out['unit'] != unit:
        raise ResultsError('metric %s is in %s, not %s' % (metric, unit, out['unit']))
    if out['qual_name'] in (None, ''):
        out['qual_name'] = out['qual_value'] = None
    elif qualifier is not None and out['qual_name'] != qualifier:
        raise ResultsError('metric %s takes the qualifier %s, not %s' % (metric, qualifier, out['qual_name']))
    out['state'] = json.loads(state_text(out['state'])) if state_text(out['state']) else {}
    if isinstance(out['supplies'], str) and out['supplies']:
        out['supplies'] = json.loads(out['supplies'])
    out['supplies'] = dict(out['supplies'] or {})
    out['module'] = module_name(out['module'])
    out['status'] = out['status'] or 'measured'
    if out['status'] not in STATUSES:
        raise ResultsError('status must be one of ' + ', '.join(STATUSES))
    for key, known in (('backend', BACKENDS), ('view', VIEWS), ('fidelity', FIDELITIES)):
        if out[key] not in (None, '') and out[key] not in known:
            raise ResultsError('%s must be one of %s' % (key, ', '.join(known)))
    value = out['value']
    if isinstance(value, bool):
        out['value'] = float(value)
    elif isinstance(value, (int, float)):
        out['value'] = float(value) if math.isfinite(value) else None
    return out


def rows_from(values, source, **common):
    """Rows of a mapping {field name of an existing output: value}: every field ``source`` knows becomes a row in the
    canonical name and unit; the other fields are returned as the second value."""
    rows, rest = [], {}
    for name, value in values.items():
        found = canonical(name, source)
        if found is None or isinstance(value, bool) or not isinstance(value, (int, float)):
            rest[name] = value
            continue
        metric, factor, qual, qual_value = found
        extra = dict(qual_name=qual, qual_value=qual_value) if qual else {}
        rows.append(row(metric=metric, value=float(value) * factor, **dict(common, **extra)))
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


def _registers(rows):
    names = []
    for item in rows:
        for key, value in (item.get('state') or {}).items():
            if not isinstance(value, (dict, list)) and key not in names:
                names.append(key)
    return sorted(names)


def _header(registers):
    cut = COLUMNS.index('state_label') + 1
    return list(COLUMNS[:cut]) + [STATE_PREFIX + name for name in registers] + list(COLUMNS[cut:])


def _lines(rows, registers, base):
    out = []
    for item in rows:
        item = row(**{k: v for k, v in item.items() if k in COLUMNS})
        flat = dict(item, run_dir=_relative(item['run_dir'], base), attachment=_relative(item['attachment'], base))
        for name in registers:
            flat[STATE_PREFIX + name] = (item['state'] or {}).get(name)
        out.append([_cell(flat.get(column)) for column in _header(registers)])
    return out


def _write(path, lines, registers, producer):
    path = Path(path)
    tmp = path.with_name(path.name + '.%d.tmp' % os.getpid())
    with open(tmp, 'w', newline='', encoding='utf-8') as stream:
        writer = csv.writer(stream)
        writer.writerow(_header(registers))
        writer.writerows(lines)
    os.replace(tmp, path)
    manifest = dict(schema=MANIFEST_SCHEMA, table=dict(schema=SCHEMA, file=path.name, rows=len(lines)),
                    producer=producer or default_producer(), columns=_header(registers),
                    draft_columns=list(COLUMNS[:-len(EXTENSION)]), extension_columns=list(EXTENSION),
                    state_columns=[STATE_PREFIX + name for name in registers], vocabulary=dict(VOCABULARY),
                    metrics={name: dict(unit=value[0], qualifier=value[1], meaning=value[2])
                             for name, value in sorted(METRICS.items())},
                    modules=list(MODULES), module_aliases=dict(MODULE_ALIASES), units=UNITS,
                    conventions=dict(fom='positive, larger is better', paths='run_dir and attachment are relative to '
                                     'the directory of the table', qualifier='qual_name / qual_value, never part of the metric name',
                                     state='JSON of register codes and per-code bias; one derived column per register'),
                    updated=time.strftime('%Y-%m-%dT%H:%M:%S%z'))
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


def write(path, rows, *, producer=None):
    """Write the table and its manifest (replacing an existing table). Returns the manifest."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = list(rows)
    registers = _registers(rows)
    with _Locked(path):
        return _write(path, _lines(rows, registers, path.parent), registers, producer)


def append(path, rows, *, producer=None):
    """Append rows (creating the table when it does not exist). A register the table has no derived column for adds
    the column; the rows already there get an empty cell. Returns the manifest."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = list(rows)
    with _Locked(path):
        old_registers, old_lines = [], []
        if path.is_file():
            header, old_lines = _raw(path)
            old_registers = [name[len(STATE_PREFIX):] for name in header if name.startswith(STATE_PREFIX)]
            registers = sorted(set(old_registers) | set(_registers(rows)))
            if registers != old_registers or header != _header(old_registers):
                index = {name: k for k, name in enumerate(header)}
                old_lines = [[line[index[column]] if column in index and index[column] < len(line) else ''
                              for column in _header(registers)] for line in old_lines]
        else:
            registers = _registers(rows)
        return _write(path, old_lines + _lines(rows, registers, path.parent), registers, producer)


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
    """Rows of a table as dictionaries: ``value`` and ``temp_c`` as numbers, ``state`` and ``supplies`` as
    dictionaries, a numeric ``qual_value`` as a number, ``qualified`` as a boolean, empty cells as None.  The derived
    ``state.<register>`` columns are not returned (they repeat ``state``).  ``check``: the manifest beside the table
    must name this schema."""
    path = Path(path)
    if check:
        mpath = manifest_path(path)
        if not mpath.is_file():
            raise ResultsError('no manifest beside the table: %s' % mpath)
        manifest = json.loads(mpath.read_text(encoding='utf-8'))
        if (manifest.get('table') or {}).get('schema') != SCHEMA:
            raise ResultsError('%s is not an %s manifest' % (mpath, SCHEMA))
    header, lines = _raw(path)
    missing = [c for c in COLUMNS[:-len(EXTENSION)] if c not in header]
    if missing:
        raise ResultsError('columns missing in %s: %s' % (path, ', '.join(missing)))
    rows = []
    for line in lines:
        item = {column: (line[k] if k < len(line) and line[k] != '' else None) for k, column in enumerate(header)
                if not column.startswith(STATE_PREFIX)}
        for column in EXTENSION:
            item.setdefault(column, None)
        item['state'] = json.loads(item['state']) if item['state'] else {}
        item['supplies'] = json.loads(item['supplies']) if item['supplies'] else {}
        for key in ('value', 'temp_c'):
            item[key] = float(item[key]) if item[key] is not None else None
        if item['qual_value'] is not None:
            item['qual_value'] = _number(item['qual_value'])
        if item['sample'] is not None:
            item['sample'] = int(float(item['sample']))
        if item['qualified'] is not None:
            item['qualified'] = item['qualified'] == 'true'
        item['module'] = item['module'] or ''
        rows.append(item)
    return rows


def resolve(path, relative):
    """Absolute path of a ``run_dir`` / ``attachment`` cell of the table at ``path``."""
    return None if relative in (None, '') else str((Path(path).parent / relative).resolve())


# ------------------------------------------------------------------------------------------------- queries

def _same(a, b):
    if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool) and not isinstance(b, bool):
        return math.isclose(float(a), float(b), rel_tol=1e-12, abs_tol=0.0)
    return a == b


def select(rows, **where):
    """Rows whose columns equal the given values.  ``state`` (a dictionary or JSON text) compares as canonical JSON;
    ``corner=''`` (or None) selects rows without a named corner; numbers compare numerically."""
    unknown = sorted(k for k in where if k not in COLUMNS)
    if unknown:
        raise ResultsError('unknown column(s) ' + ', '.join(unknown))
    want = dict(where)
    if 'state' in want:
        want['state'] = state_text(want['state'])
    if 'supplies' in want:
        want['supplies'] = _json(want['supplies'] or {})
    out = []
    for item in rows:
        for key, value in want.items():
            have = item.get(key)
            if key == 'state':
                have = state_text(have)
            elif key == 'supplies':
                have = _json(have or {})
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
    ('' = the rows of the whole circuit) as {metric: value}; a qualified metric has the key (metric, qual_value).
    ``status=None`` also returns failed rows (value None).  Two rows for the same key are an error unless they hold the
    same value."""
    found = select(rows, design_id=design_id, test=test, state=state, corner=corner, fidelity=fidelity, module=module, **where)
    out = {}
    for item in found:
        if status is not None and item.get('status') != status:
            continue
        key = item['metric'] if item.get('qual_name') in (None, '') else (item['metric'], item['qual_value'])
        if key in out and not _same(out[key], item['value']):
            raise ResultsError('several rows for %s in the selected group; narrow the query' % (key,))
        out[key] = item['value']
    return out
