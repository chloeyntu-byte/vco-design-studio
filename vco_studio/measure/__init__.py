"""Measure layer: the two entries every simulation of the design flow goes through, and the result long table.

    from vco_studio.measure import results, tb, scan
    out = tb.run_tests(design_dir, 'OSC_PN', points, out_dir=...)       # named tests of the VCO TB Generator
    out = scan.scan(design_dir, codes, out_dir=...)                     # small-signal scan of Tank Scan Lab
    results.append(table_csv, out['rows'])                              # ic.results.v1

The layer sits below Design Studio and the automatic design and above the kernel: it imports kernel modules, the
standard library and the two executing tools found through the site profile (``tools.tbgen``, ``tools.caplab``).
The entries load on first use, so importing the package needs neither tool.

``PUBLIC`` names what other layers and other tools may call; everything else in the modules may change.
"""
from . import points, results

PUBLIC = {
    # the two entries
    'tb': ('run_tests', 'plan', 'load_point', 'solver_files', 'site_lock', 'version_for', 'MeasureError'),
    'scan': ('scan', 'design_roles', 'MeasureError'),
    # what they are asked, what they return
    'points': ('design_facts', 'own_point', 'normalize', 'cache_key', 'PointError'),
    'results': ('row', 'rows_from', 'append', 'write', 'read', 'select', 'metrics', 'export_flat', 'ResultsError'),
    'flow_records': ('ended', 'osc_settings', 'osc_result', 'probe_record', 'scan_records', 'gain_record', 'dc_power_mw', 'cm_curves',
                     'z2_record', 'bank_rows', 'bias_curve', 'RecordError'),
    # the states of a design with their record directories and solver receipts
    'osc': ('run_states', 'probe', 'pn_recheck', 'process_hooks', 'same_circuit'),
    # methods on top of the entries, and the commands
    'cmtest': ('CmSource', 'code_table', 'cm_test', 'dm_resonance'),
    'cmr_z11': ('design', 'sweep_range', 'cmr_spec'),
    'tank_command': ('tank_scan',),
    'bankpre': ('search', 'summarize', 'rp_rel'),
    # a plan carried out on a design and its post-layout netlist (docs/MEASURE.md)
    'plan': ('read', 'check', 'expand', 'standard', 'settings', 'PlanError'),
    'execute': ('run', 'Run', 'ExecuteError'),
    'postnet': ('load', 'TESTS', 'PostError'),
    'bias': ('Mirror', 'Record', 'Bias', 'BiasError'),
    'pvtcond': ('GRID', 'POINTS', 'condition', 'derive_corner'),
    'tank_model': ('design_model', 'code_params', 'TankModelError'),
    'metricrules': ('band_ok', 'assess_metrics'),
    # not on the entries (docs/METHODS.md 10: why)
    'loopgain': ('run',),
    'characterize': ('bank_ac',),
    'tools': ('require', 'require_command', 'identity', 'use_root', 'ToolMissing', 'ToolTooOld'),
}

__all__ = ['points', 'results', 'run_tests', 'scan', 'tb', 'tools']


def __getattr__(name):
    if name in ('tb', 'scan', 'tools'):
        from importlib import import_module
        return import_module('.' + name, __name__)
    if name == 'run_tests':
        from .tb import run_tests
        return run_tests
    raise AttributeError(name)
