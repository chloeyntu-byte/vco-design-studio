"""Synthetic design facts, a fake TB Generator and a fake Tank Scan Lab for the offline tests of the measure layer
(vco_studio/measure): no generated design, no tool installation and no solver are needed."""
import json
from pathlib import Path

CRASH_LOG = 'Internal error found in spectre during hierarchy flattening\nFATAL (SPECTRE-18): Segmentation fault\n'
GOOD_LOG = 'spectre completes with 0 errors, 0 warnings, and 0 notices.\n'


def facts(**extra):
    """Facts of a fictional design: a 4-bit main and aux register, a VDC bias, VDD and VDDB."""
    registers = {'main': {'bits': 4, 'default': 10, 'variable': 'MAIN_CODE', 'role': 'main_tuning',
                          'pins': ['MAIN_B3', 'MAIN_B2', 'MAIN_B1', 'MAIN_B0']},
                 'aux': {'bits': 4, 'default': 8, 'variable': 'AUX_CODE', 'role': 'second_harmonic_tuning',
                         'pins': ['AUX_B3', 'AUX_B2', 'AUX_B1', 'AUX_B0']}}
    out = {'design_dir': '/nonexistent/design', 'design_id': 'a' * 64, 'graph_hash': 'b' * 64, 'block': 'vco',
           'structure': 'family/variant', 'family': 'family', 'variant': 'variant', 'pdk': 'demo_a', 'registers': registers,
           'supplies': {'VDD': 1.0, 'VDDB': 1.0}, 'bias': {'VDC': 0.54},
           'parameters': {'VDD': 1.0, 'VDC': 0.54, 'VDDB': 1.0, 'MAIN_CODE': 10, 'AUX_CODE': 8}, 'temp_c': 27.0, 'process': 'tt',
           'project': {'family': 'family', 'registers': {'main': {'bits': 4, 'value': 10}, 'aux': {'bits': 4, 'value': 8}}}}
    out.update(extra)
    return out


def defaults(project, main):
    """The fictional design netlists a tracking aux (aux = main // 2 + 3) and a per-code bias."""
    return {'MAIN_CODE': int(main), 'AUX_CODE': int(main) // 2 + 3, 'VDC': round(0.5 + 0.004 * int(main), 6), 'VDD': 1.0, 'VDDB': 1.0}


def request():
    """The part of a TB request the measure layer restates per point."""
    return {'schema': 'vco.tb-request.v1', 'workspace': '/nonexistent/ws',
            'variables': {'VDD': 1.0, 'VDC': 0.54, 'VDDB': 1.0, 'MAIN_CODE': 10, 'AUX_CODE': 8}, 'temperature_c': 27.0,
            'models': [{'path': '/fixture/devices.inc', 'section': 'tt'}],
            'analysis': {'frequency_hz': 9e9, 'harmonics': 15, 'offsets_hz': [10000.0]},
            'supplies': [{'name': 'VDD_SRC', 'positive': 'VDD', 'negative': '0', 'value': 'VDD', 'domain': 'vdd'},
                         {'name': 'VDDB_SRC', 'positive': 'VDDB', 'negative': '0', 'value': 'VDDB', 'domain': 'bank'}],
            'controls': [{'name': 'VDC_SRC', 'positive': 'VDC', 'negative': '0', 'value': 'VDC', 'kind': 'voltage'}],
            'registers': [{'name': 'REG_main', 'width': 4, 'code_variable': 'MAIN_CODE'},
                          {'name': 'REG_aux', 'width': 4, 'code_variable': 'AUX_CODE'}]}


def to_spec(request, completeness='suite'):
    """A suite spec as far as the measure layer reads it."""
    tests = [{'name': 'OSC_HB'}, {'name': 'OSC_PN'}, {'name': 'OSC_START'},
             {'name': 'CM2F_AC', 'sweep_register': 'aux',
              'points': [{'index': 0, 'excitation': 'passive', 'mode': 'cm'}, {'index': 1, 'excitation': 'dm', 'mode': 'dm'},
                         {'index': 2, 'excitation': 'active', 'mode': 'cm'}]},
             {'name': 'BANK_AC', 'fixture': 'bank'}, {'name': 'BANK_AC_AUX', 'fixture': 'bank'}]
    return {'schema': 'vco-tbgen.spec.v1', 'completeness': completeness, 'request': request, 'registers': request['registers'],
            'supplies': request['supplies'], 'controls': request['controls'],
            'variables': dict(request['variables']),
            'suite': {'tests': tests, 'excluded': [{'test': 'BIAS_DC', 'reason': 'the core is self-biased (no bias mirror)'}],
                      'structure': {'cm_modes': [{'name': 'cm'}]}}}


def output(value):
    return {'type': 'expr', 'value': value}


def osc_point(variables, f0=9.2e9, corner='nominal', point_id=0, state='completed', issues=()):
    outputs = {'VCO_HB_F0_Hz': output(f0), 'VCO_HB_DIFF_PEAK_V': output(0.95), 'VCO_HB_VDD_SRC_PDC_W': output(2.5e-3),
               'VCO_HB_VDD_SRC_IDC_A': output(2.5e-3), 'VCO_HB_VDDB_SRC_PDC_W': output(1e-4), 'VCO_HB_PDC_TOTAL_W': output(2.6e-3),
               'VCO_HB_VDC_SRC_PDC_W': output(3e-8), 'VCO_HB_REG_main_PDC_W': output(1e-6), 'VCO_HB_REG_aux_PDC_W': output(8e-6),
               'VCO_HBNOISE_PN_1000000Hz_dBc_Hz': output(-115.0), 'VCO_HBNOISE_FOM_1000000Hz_dB': output(190.5),
               'VCO_HB_Z2_MAG_OHM': output(47.0), 'VCO_CODE_MAIN_CODE': output(variables.get('MAIN_CODE')),
               'VCO_FUTURE_OUTPUT': output(1.0)}
    if state != 'completed':
        outputs = {k: {'type': 'expr', 'value': None, 'error': 'no data'} for k in outputs}
    return {'schema': 'vco-tbgen.point-result.v1', 'backend': 'spectre', 'point_id': point_id, 'corner': corner, 'test': 'OSC_PN',
            'variables': dict(variables, temperature=27.0), 'outputs': outputs, 'output_waveforms': {},
            'tables': {'VCO_HBNOISE_CONTRIB_1MHz': noise_table()} if state == 'completed' else {},
            'log_codes': {'CMI-2375': 2, 'SPCRTRF-15310': 1, 'SPECTRE-16707': 3} if state == 'completed' else {},
            'warnings': ['HB_STEADY_STATE_NOT_DETECTED'] if state == 'completed' else [],
            'raw_samples': [{'analysis': 'hb_fd', 'signal': '/OUTP', 'x': f0, 'real': 0.5, 'imag': 0.0},
                            {'analysis': 'hb_fd', 'signal': '/OUTN', 'x': f0, 'real': -0.48, 'imag': 0.02}] if state == 'completed' else [],
            'completion': {'state': state}, 'issues': list(issues)}


def noise_table():
    """The per-instance noise table of TB Generator 1.5.4: the largest instances and every row [instance, total, flicker]."""
    rows = [['DUT.MN1', 4e-18, 1e-18], ['DUT.MN2', 3e-18, 0.75e-18], ['DUT.MB', 2e-18, 1.5e-18], ['DUT.L1.RSL', 0.6e-18, 0.0],
            ['DUT.ICT.R3', 0.3e-18, 0.0], ['DUT.RREJ', 0.1e-18, 0.0]]
    total = sum(r[1] for r in rows)
    return {'offset_hz': 1e6, 'total_v2_hz': total, 'rows': rows,
            'instances': [{'instance': r[0], 'share': r[1] / total, 'flicker_share': r[2] / r[1]} for r in rows[:3]]}


class Solver:
    """Stands in for ``vco_tbgen.spectre.run``: writes the files of a run directory and returns a run result.
    ``plan`` lists what the successive calls do: 'ok', 'crash' (a segmentation fault), 'no_osc', 'raise'."""

    def __init__(self, plan=('ok',)):
        self.plan = list(plan)
        self.calls = []

    def __call__(self, spec, test, *, corners=None, overrides=None, profile=None, output=None, parallel=1, wrapper=None,
                 keep_raw=False, **control):
        # ``control``: cancel_event / before_run of TB Generator 1.5.4, passed only when the caller of the entry gives them
        what = self.plan[min(len(self.calls), len(self.plan) - 1)]
        self.calls.append({'test': test, 'overrides': dict(overrides or {}), 'profile': profile, 'output': output,
                           'wrapper': wrapper, 'variables': dict(spec['variables']), 'request': spec['request'],
                           'control': sorted(control)})
        folder = Path(output) / 'nominal' / 'run00'
        (folder / 'psf').mkdir(parents=True)
        (folder / 'input.scs').write_text('// netlist\n')
        cancel = control.get('cancel_event')
        if cancel is not None and cancel.is_set():
            what = 'cancelled'                 # as the tool: nothing starts
        elif control.get('before_run') is not None:
            control['before_run'](str(folder))             # may raise: the process does not start
        if what == 'cancel':                   # the caller cancels while the solver runs
            cancel.set()
            what = 'cancelled'
        if what != 'cancelled':
            self.started = getattr(self, 'started', 0) + 1
        (folder / 'psf' / 'hb.fd.pss_hb').write_text('raw data\n')
        if what == 'raise':
            raise OSError('solver executable not found')
        if what == 'cancelled':
            result = {'schema': 'vco-tbgen.run.v1', 'backend': 'spectre', 'status': 'failed', 'test': test, 'profile': profile,
                      'points': [osc_point(dict(spec['variables']), state='failed', issues=['Spectre cancelled'])],
                      'issues': ['nominal: Spectre cancelled'], 'warnings': [], 'spec_hash': 'c' * 64, 'cancelled': True}
            (Path(output) / 'run.json').write_text(json.dumps(result))
            return result
        (folder / 'psf' / 'spectre.out').write_text(CRASH_LOG if what == 'crash' else GOOD_LOG)
        (folder / 'command.json').write_text(json.dumps({'returncode': 139 if what == 'crash' else 0}))
        variables = dict(spec['variables'])
        sweeps = {k: [int(x) for x in str(v).split()] for k, v in (overrides or {}).items() if ' ' in str(v)}
        variables.update({k: v for k, v in (overrides or {}).items() if k not in sweeps})
        rows = [variables]
        for name, codes in sweeps.items():
            rows = [dict(row, **{name: code}) for row in rows for code in codes]
        if what == 'ok':
            points = [osc_point(row, f0=9e9 + 1e8 * row.get('MAIN_CODE', 0), point_id=k) for k, row in enumerate(rows)]
            status, issues = 'completed', []
        elif what == 'no_osc':
            issue = 'HB oscillator has no usable carrier (missing, non-finite, DC or numerical solution)'
            points = [osc_point(rows[0], state='failed', issues=[issue])]
            status, issues = 'failed', ['nominal: ' + issue]
        else:
            issue = 'missing zero-error Spectre terminal summary or Spectre exit status is not zero'
            points = [osc_point(rows[0], state='failed', issues=[issue])]
            status, issues = 'failed', ['nominal: ' + issue]
        result = {'schema': 'vco-tbgen.run.v1', 'backend': 'spectre', 'status': status, 'test': test, 'profile': profile,
                  'points': points, 'issues': issues, 'warnings': [], 'spec_hash': 'c' * 64}
        (Path(output) / 'run.json').write_text(json.dumps(result))
        return result


def scan_code(index, params, f0=9e9, available=True):
    """One code record of a ``tsl.scan.v1`` result."""
    if not available:
        return {'index': index, 'params': params, 'available': False, 'reason': 'No resolved impedance zero crossing', 'modules': {},
                'devices': {}, 'point': {}}
    return {'index': index, 'params': params, 'available': True, 'reason': None, 'warning': None, 'evaluated_at': 'resonance',
            'f0_Hz': f0, 'f0_LC_Hz': f0 * 1.04, 'f_eval_Hz': None, 'Rp_LC_ohm': 450.0, 'Rp_loaded_ohm': 320.0, 'G_loss_S': 1 / 320.0,
            'G_neg_S': 6e-3, 'G_LC_S': 1 / 450.0, 'G_other_S': 0.0, 'G_core_load_S': 8.5e-4, 'margin': 1.92, 'gain_kind': 'gm_Rp',
            'gate_ratio': 1.0, 'Q_LC': 19.5, 'Q_loaded': 14.4, 'C_eff_F': 8.1e-13, 'L_eff_H': 4.2e-10, 'module_sum_error': 3e-13,
            'bracket_rel': 1e-6, 'modes': [], 'gm_S': 0.012, 'gm_Rp': 3.84, 'gm_Z21': 3.84, 'Z21_ohm': 320.0,
            'modules': {'tank_inductor': {'role': 'inductor', 'category': 'inductor', 'G_S': 1.6e-3, 'B_S': -0.044, 'C_F': None,
                                          'L_H': 4.2e-10, 'Q': 27.4, 'share_pct': 52.7},
                        'array_main': {'role': 'array', 'category': 'array_main', 'G_S': 5.8e-4, 'B_S': 0.040, 'C_F': 7.4e-13,
                                       'L_H': None, 'Q': 69.5, 'share_pct': 18.9},
                        'core': {'role': 'gm', 'category': 'core', 'G_S': 8.5e-4, 'B_S': 1.2e-3, 'C_F': 2.2e-14, 'L_H': None,
                                 'Q': 1.4, 'share_pct': 28.0, 'G_neg_S': 6e-3, 'gm_S': 0.012}},
            'devices': {'MN1': {'gm_S': 0.0129, 'gds_S': 0.0018, 'id_A': 0.00132, 'region': 2, 'region_name': 'sat', 'vgs_V': 0.539}},
            'point': {'raw': 'the full engine record'}}


# the flat point record of Tank Scan Lab (caplab.tank_scan.POINT_FIELDS, API 1.3) and the keys caplab.api.collect copies
ENGINE_POINT_FIELDS = ('available', 'reason', 'warning', 'mode', 'evaluated_at', 'f0_Hz', 'f0_LC_Hz', 'Rp_LC_ohm', 'Rp_loaded_ohm',
                       'G_loss_S', 'G_neg_S', 'G_core_load_S', 'G_LC_S', 'G_other_S', 'margin', 'margin_f0', 'Rp_loaded_f0_ohm',
                       'gm_ref_S', 'gds_ref_S', 'f_ref_Hz', 'gm_f0_S', 'gload_f0_S', 'gmRp', 'gain', 'gain_kind', 'core_gates',
                       'gate_ratio', 'Z11_off_re_ohm', 'Z11_off_im_ohm', 'Z21_off_re_ohm', 'Z21_off_im_ohm', 'Q_LC', 'Q_loaded',
                       'C_eff_F', 'L_eff_H', 'module_sum_error', 'net_check_S', 'bracket_rel', 'bracket_lo_Hz', 'bracket_hi_Hz',
                       'Z_real_ohm', 'Z_imag_ohm')
API_POINT_KEYS = ('available', 'reason', 'warning', 'evaluated_at', 'f0_Hz', 'f0_LC_Hz', 'Rp_LC_ohm', 'Rp_loaded_ohm', 'G_loss_S',
                  'G_neg_S', 'G_LC_S', 'G_other_S', 'G_core_load_S', 'margin', 'gain_kind', 'gate_ratio', 'Q_LC', 'Q_loaded', 'C_eff_F',
                  'L_eff_H', 'module_sum_error', 'bracket_rel', 'modes')
API_MODULE_KEYS = ('role', 'G_S', 'B_S', 'C_F', 'L_H', 'share_pct', 'G_neg_S', 'gm_S', 'gload_S', 'Q_single_port1', 'Q_single_port2')


def api_code(res, port2=False, index=0):
    """One code of a ``tsl.scan.v1`` result from an analysis result of the engine (``analyze_point``), by the field
    mapping of ``caplab.tank_scan.result_record`` and ``caplab.api.collect``: the flat point record, gm reported
    positive, Z21 = Rp without port 2, the modules by name."""
    point = {'schema': 'tank-scan-lab.result/1', 'code': index}
    point.update({key: res.get(key) for key in ENGINE_POINT_FIELDS})
    for key in ('Z11_off', 'Z21_off'):
        value = res.get(key + '_ohm') or [None, None]
        point[key + '_re_ohm'], point[key + '_im_ohm'] = value[0], value[1]
    point['modes'] = res.get('modes')
    item = {'index': index, 'params': {}}
    item.update({key: point.get(key) for key in API_POINT_KEYS})
    gm, rp = point.get('gm_ref_S'), point.get('Rp_loaded_ohm')
    item.update(f_eval_Hz=None, gm_S=abs(gm) if gm is not None else None, gm_Rp=abs(gm) * rp if (gm is not None and rp) else None,
                gm_Z21=point.get('gain'), Z21_ohm=point.get('Z21_off_re_ohm') if port2 else rp,
                gm_f0_S=abs(point['gm_f0_S']) if point.get('gm_f0_S') is not None else None, f_ref_Hz=point.get('f_ref_Hz'))
    modules = {}
    for c in res.get('contributions') or []:
        m = {key: c.get(key) for key in API_MODULE_KEYS}
        m['Q'] = c.get('Q_in_circuit')
        if m.get('gm_S') is not None:
            m['gm_S'] = abs(m['gm_S'])
        modules[c['module']] = m
    item.update(modules=modules, devices={}, point=point)
    return item


class Scanner:
    """Stands in for ``caplab.api.scan``; ``plan``: 'ok', 'crash', 'no_resonance' per call."""

    def __init__(self, plan=('ok',)):
        self.plan = list(plan)
        self.calls = []

    def __call__(self, netlist, hints=None, out=None, lock_prefix='auto', spectre='auto', env_script='auto', log=None,
                 **control):
        # ``control``: stop_event (1.2), timeout / before_run (API 1.3), passed only when the caller of the entry gives them
        what = self.plan[min(len(self.calls), len(self.plan) - 1)]
        self.calls.append({'netlist': netlist, 'hints': hints, 'out': out, 'lock_prefix': lock_prefix,
                           'control': {k: v for k, v in control.items() if k == 'timeout'}, 'control_keys': sorted(control)})
        folder = Path(out) / 'run1'
        folder.mkdir(parents=True)
        stop = control.get('stop_event')
        if stop is not None and stop.is_set():
            what = 'stopped'
        elif control.get('before_run') is not None:
            control['before_run'](str(folder))             # may raise: the process does not start
        if what == 'stop':                     # the caller cancels while Spectre runs
            stop.set()
            what = 'stopped'
        if what != 'stopped':
            self.started = getattr(self, 'started', 0) + 1
        (folder / 'tsl.raw').write_text('raw data\n')
        (Path(out) / 'tank_scan_samples.json.gz').write_text('samples for re-analysis\n')
        (folder / 'spectre.log').write_text(CRASH_LOG if what == 'crash' else GOOD_LOG)
        sets = hints.get('per_code') or [{}]
        version = '1.3' if hints.get('dc_sources') else '1.2'
        if what == 'stopped':
            return {'schema': 'tsl.scan.v1', 'api_version': version, 'ok': False, 'error': 'stopped by the user', 'codes': [],
                    'run_dir': out, 'stopped': True, 'processes': 0}
        if what == 'timeout':
            return {'schema': 'tsl.scan.v1', 'api_version': version, 'ok': False, 'error': 'Spectre timed out after 1 s in ' + str(folder),
                    'codes': [], 'run_dir': out, 'timed_out': True, 'processes': 0}
        if what == 'crash':
            return {'schema': 'tsl.scan.v1', 'api_version': version, 'ok': False, 'error': 'Spectre failed', 'codes': [], 'run_dir': out}
        codes = [scan_code(k, params, f0=7e9 + 3e8 * params.get('MAIN_CODE', 0), available=what == 'ok') for k, params in enumerate(sets)]
        result = {'schema': 'tsl.scan.v1', 'api_version': version, 'ok': what == 'ok', 'error': None if what == 'ok' else 'no result',
                  'run_dir': out, 'mode': 'active', 'recognition': {'source': 'hints', 'degraded': False, 'flags': []},
                  'ports': {'P': 'OUTP', 'N': 'OUTN'}, 'modules': {}, 'conditions': {}, 'warnings': [], 'notes': [], 'codes': codes,
                  'processes': 2, 'runtime_s': 1.5}
        if hints.get('dc_sources') and what == 'ok':
            # API 1.3: the DC of every top-level voltage source of the (fictional) testbench
            result['dc_sources'] = dc_source_table()
            for code in codes:
                code['dc_sources'] = dc_source_values(code['params'].get('MAIN_CODE', 0))
        return result


def dc_source_table():
    """The sources of the fictional testbench as Tank Scan Lab 1.3 lists them."""
    rows = [('VDD_SRC', 'VDD'), ('VBIAS_SRC', 'VDC'), ('VDDB_SRC', 'VDDB'), ('V_probe', 'XPROBE')]
    rows += [('V_main_%d' % k, 'MAIN_B%d' % k) for k in range(4)] + [('V_aux_%d' % k, 'AUX_B%d' % k) for k in range(4)]
    return [{'name': name, 'nodes': [node, '0'], 'kind': 'vsource'} for name, node in rows]


def dc_source_values(main):
    """{source: {i_A, v_V, p_W}} of one code: the supply delivers 2.5 mA, the bias source and every set bit a leakage."""
    def item(volts, amps):
        return {'i_A': -amps, 'v_V': volts, 'p_W': volts * amps}
    out = {'VDD_SRC': item(1.0, 2.5e-3 + 1e-5 * main), 'VBIAS_SRC': item(0.54, 2e-9), 'VDDB_SRC': item(1.0, 4e-5),
           'V_probe': item(0.0, 1e-3)}
    for k in range(4):
        out['V_main_%d' % k] = item(1.0 * ((int(main) >> k) & 1), 1e-9)
        out['V_aux_%d' % k] = item(1.0 * ((8 >> k) & 1), 3e-9)
    return out


ROLES = {'dut': 'DUT', 'port': ['OUTP', 'OUTN'], 'port2': None, 'common': ['SN'], 'ties': [], 'gm': ['MN1', 'MN2'],
         'modules': {'tank_inductor': {'category': 'inductor', 'instances': ['L1']},
                     'array_main': {'category': 'array_main', 'instances': ['ICT']},
                     'core': {'category': 'core', 'instances': ['MN1', 'MN2']}}, 'source': {'facts': 'test'}}


# ------------------------------------------------------------------------------------------------- oscillator tests on generated designs
# A fake TB Generator back end and a fake `launch simulate` child that read the same numbers, for the tests of the flow
# option measure_entry osc / pvt on real generated directories (tests/test_measure_osc.py and the private switch tests).

LOGS = {'ok': GOOD_LOG,
        'no_osc': 'Linear IC: Fail to find out initial frequency\nWarning: onset of oscillations has not been detected\nspectre completes with 1 error\n',
        'no_growing': 'Linear IC: Fail to find out initial frequency\nspectre completes with 1 error\n',
        'model_range': 'ERROR (CMI-2440): the device size is out of the model range\nspectre completes with 1 error\n',
        'lin_ic': 'Linear IC: estimated frequency is 9.1e9\nNo convergence achieved with the minimum time step specified\nspectre completes with 1 error\n',
        'guess': 'Error: the initial frequency is not close to osc frequency\nspectre completes with 1 error\n',
        'error': 'Error found by spectre during HB analysis\nspectre completes with 1 error\n',
        'crash': CRASH_LOG, 'timeout': 'hb: time = 12 ns\n', 'small': GOOD_LOG, 'steady': 'Notice from spectre (SPCRTRF-15310)\n' + GOOD_LOG,
        'unsteady': 'WARNING (SPCRTRF-15311): Steady-state has not been detected after 60 ns.\n' + GOOD_LOG}
EXIT = {'ok': 0, 'small': 0, 'steady': 0, 'unsteady': 0, 'crash': 139, 'timeout': None}
NOISE_ROWS = [['DUT.MN1', 4e-18, 1e-18], ['DUT.MN2', 3e-18, 0.75e-18], ['DUT.MB', 2e-18, 1.5e-18], ['DUT.L1.RSL', 0.6e-18, 0.0],
              ['DUT.ICT.R3', 0.3e-18, 0.0], ['DUT.RREJ', 0.1e-18, 0.0]]
PN_OFFSETS = (10000, 100000, 1000000, 10000000)


def request_of(facts):
    """The TB request of a generated design as far as the measure layer restates it (the sources, registers and
    variables of its testbench)."""
    variables = dict(facts['supplies'])
    variables.update(facts['bias'])
    variables.update({row['variable']: row['default'] for row in facts['registers'].values()})
    source = lambda name: {'name': name + '_SRC', 'positive': name, 'negative': '0', 'value': name}
    models = [{'path': '/fixture/devices.inc', 'section': 'tt'}]
    binding = Path(facts.get('design_dir') or '/nonexistent') / 'binding.json'
    if binding.is_file():                    # the model includes of the generated design, as the real request states them
        models = [m for m in json.loads(binding.read_text()).get('model_includes', []) if isinstance(m, dict)] or models
    return {'schema': 'vco.tb-request.v1', 'workspace': '/nonexistent/ws', 'variables': variables,
            'temperature_c': facts['temp_c'], 'models': models,
            'analysis': {'frequency_hz': facts.get('f_guess_hz') or 9e9, 'harmonics': 15, 'offsets_hz': [10000.0]},
            'supplies': [dict(source(n), domain='bank' if n == 'VDDB' else n.lower()) for n in sorted(facts['supplies'])],
            'controls': [dict(source(n), kind='voltage') for n in sorted(facts['bias'])],
            'registers': [{'name': 'REG_' + n, 'width': row['bits'], 'code_variable': row['variable']}
                          for n, row in sorted(facts['registers'].items())]}


def osc_numbers(variables, temp_c=27.0, models=None, shift=0.0):
    """The oscillation of a fictional circuit at a testbench state: frequency, swing, the DC power of every source and
    the phase noise.  Both fake solvers (the entry's and the earlier child's) read it."""
    import math
    main, aux = float(variables.get('MAIN_CODE', 0)), float(variables.get('AUX_CODE', 0))
    vdd, vdc = float(variables.get('VDD', 1.0)), float(variables.get('VDC', 0.5))
    corner = {'ss': -0.04, 'ff': 0.05}.get(str((models or [{}])[-1].get('section', 'tt'))[:2], 0.0)
    f0 = (7.0e9 + 3.4e8 * main - 2.0e6 * aux + 1.5e8 * (vdd - 1.0) - 2.0e5 * (temp_c - 27.0)) * (1 + corner) * (1 + shift)
    amp = 0.9 + 0.6 * vdc + 0.4 * (vdd - 1.0)
    power = {'VDD': (2.0e-3 + 4.0e-3 * vdc) * vdd * (1 + 2 * corner), 'VDC': 2.0e-7 * vdc}
    if 'VDDB' in variables:
        power['VDDB'] = 4.0e-6 * float(variables['VDDB'])
    for name, value in variables.items():
        if name.endswith('_CODE'):
            power['REG_' + name[:-5].lower()] = 1.0e-9 * bin(int(value)).count('1')
    pn = {o: -78.0 - 20.0 * math.log10(o / 1e4) - 3.0 * amp + 0.01 * main for o in PN_OFFSETS}
    return {'f0': f0, 'amp': amp, 'power': power, 'pn': pn, 'vp': 0.5 * amp * 1.001, 'vn': 0.5 * amp * 0.999}


class OscBackend:
    """Stands in for ``vco_tbgen.spectre.run`` on a request of ``request_of``: one run directory with a Spectre log,
    ``command.json`` and a result point whose outputs are ``osc_numbers`` at the variables of the run.
    ``behave(test, variables, request, n)`` says what the n-th call does: a key of LOGS (default 'ok'), or 'pn_bad'
    (a phase-noise curve with one offset far off)."""

    def __init__(self, behave=None, numbers=osc_numbers):
        self.behave, self.numbers, self.calls, self.started = behave, numbers, [], 0
        import threading
        self.mutex = threading.Lock()

    def __call__(self, spec, test, *, corners=None, overrides=None, profile=None, output=None, parallel=1, wrapper=None,
                 keep_raw=False, **control):
        import time
        request = spec['request']
        variables = dict(spec['variables'])
        variables.update(overrides or {})
        folder = Path(output) / 'nominal' / 'run00'
        (folder / 'psf').mkdir(parents=True)
        # the netlist of the suite testbench as far as an audit reads it: the state as parameters, the HB settings as
        # parameters of the analysis lines
        own = ((request.get('analysis') or {}).get('profiles') or {}).get(profile) or {}
        harms = own.get('harmonics', {'design': 7, 'delivery': 21, 'converge': 31}.get(profile, 7))
        (folder / 'input.scs').write_text(
            '// netlist of %s\nparameters %s VCO_F_GUESS=%r VCO_HB_HARMS=%d VCO_HB_TSTAB=%r\n'
            'simulatorOptions options reltol=1e-4 vabstol=1e-6 iabstol=1e-12\n'
            'hb (OUTP OUTN) hb tstab=VCO_HB_TSTAB autosteady=yes oscic=lin fundfreqs=[VCO_F_GUESS] maxharms=[VCO_HB_HARMS] '
            'errpreset=conservative oscmethod=onetier\nhbnoise (OUTP OUTN) hbnoise maxsideband=VCO_HB_HARMS noiseout=[pm]\n'
            % (test, ' '.join('%s=%r' % kv for kv in sorted(variables.items()) if isinstance(kv[1], (int, float))),
               float((request.get('analysis') or {}).get('frequency_hz') or 0.0), int(harms), float(own.get('tstab_ns', 60)) * 1e-9))
        cancel = control.get('cancel_event')
        if cancel is not None and cancel.is_set():
            result = {'schema': 'vco-tbgen.run.v1', 'backend': 'spectre', 'status': 'failed', 'test': test, 'profile': profile,
                      'points': [], 'issues': ['nominal: Spectre cancelled'], 'warnings': [], 'spec_hash': 'c' * 64, 'cancelled': True}
            (Path(output) / 'run.json').write_text(json.dumps(result))
            return result
        if control.get('before_run') is not None:
            control['before_run'](str(folder))             # may raise: the process does not start
        with self.mutex:
            n = len(self.calls)
            self.calls.append({'test': test, 'variables': dict(variables), 'profile': profile, 'output': str(output), 'wrapper': wrapper,
                               'analysis': dict(request.get('analysis') or {}), 'models': request.get('models'),
                               'temperature_c': request.get('temperature_c'), 'timeout': (request.get('runtime') or {}).get('timeout_seconds'),
                               'keep_raw': keep_raw, 'parallel': parallel, 'control': sorted(control)})
            self.started += 1
        what = (self.behave(test, variables, request, n) if self.behave else None) or 'ok'
        bad_pn = what == 'pn_bad'
        if bad_pn:
            what = 'ok'
        (folder / 'psf' / 'spectre.out').write_text(LOGS[what])
        command = {'returncode': EXIT.get(what, 1), 'start': time.time(), 'elapsed_seconds': 0.5, 'pid': 4000 + n}
        if what == 'timeout':
            command['timeout'] = True
        (folder / 'command.json').write_text(json.dumps(command))
        analysis = request.get('analysis') or {}
        guess = analysis.get('frequency_hz')
        num = self.numbers(variables, temp_c=float(request.get('temperature_c', 27.0)), models=request.get('models'))
        issue = {'no_osc': 'missing zero-error Spectre terminal summary or Spectre exit status is not zero',
                 'timeout': 'Spectre timed out'}.get(what, 'missing zero-error Spectre terminal summary or Spectre exit status is not zero')
        completed = what in ('ok', 'small', 'steady')
        solved = completed or what == 'unsteady'      # the HB converged; the tool fails the point for SPCRTRF-15311
        outputs, tables, samples, codes = {}, {}, [], {}
        if solved:
            amp = 0.01 if what == 'small' else num['amp']
            if test == 'OSC_START':
                outputs = {'VCO_START_OSC': output_value(1.0), 'VCO_START_F0_Hz': output_value(num['f0'] * 0.997),
                           'VCO_START_AMP_V': output_value(amp)}
            else:
                outputs = {'VCO_HB_F0_Hz': output_value(num['f0']), 'VCO_HB_DIFF_PEAK_V': output_value(amp),
                           'VCO_HB_H2_RATIO': output_value(1e-5), 'VCO_HB_H3_RATIO': output_value(0.011),
                           'VCO_HB_PDC_TOTAL_W': output_value(sum(v for k, v in num['power'].items() if k in ('VDD', 'VDDB')))}
                for name, watts in num['power'].items():
                    key = name if name.startswith('REG_') else name + '_SRC'
                    outputs['VCO_HB_%s_PDC_W' % key] = output_value(watts)
                    outputs['VCO_HB_%s_IDC_A' % key] = output_value(watts)
                samples = [{'analysis': 'hb_fd', 'signal': '/OUTP', 'x': num['f0'], 'real': num['vp'], 'imag': 0.0},
                           {'analysis': 'hb_fd', 'signal': '/OUTN', 'x': num['f0'], 'real': -num['vn'], 'imag': 0.0}]
                if test == 'OSC_PN':
                    for offset, value in num['pn'].items():
                        if bad_pn and offset == 100000 and not (guess and abs(guess / num['f0'] - 1) < 1e-5):
                            value += 30.0            # an inconsistent curve unless the guess sits on the carrier
                        outputs['VCO_HBNOISE_PN_%dHz_dBc_Hz' % offset] = output_value(value)
                        outputs['VCO_HBNOISE_FOM_%dHz_dB' % offset] = output_value(190.0)
                    total = sum(r[1] for r in NOISE_ROWS)
                    tables = {'VCO_HBNOISE_CONTRIB_1MHz': {'offset_hz': 1e6, 'total_v2_hz': total, 'rows': NOISE_ROWS, 'instances': []}}
            if what == 'steady':
                codes = {'SPCRTRF-15310': 1}
            if what == 'unsteady':
                codes, issue = {'SPCRTRF-15311': 1}, 'HB_STEADY_STATE_FAILED'
        else:
            issue = issue if what != 'timeout' else 'Spectre timed out'
        point = {'schema': 'vco-tbgen.point-result.v1', 'backend': 'spectre', 'point_id': 0, 'corner': 'nominal', 'test': test,
                 'variables': dict(variables), 'outputs': outputs, 'output_waveforms': {}, 'tables': tables, 'log_codes': codes,
                 'warnings': [], 'raw_samples': samples, 'completion': {'state': 'completed' if completed else 'failed'},
                 'issues': [] if completed else [issue]}
        result = {'schema': 'vco-tbgen.run.v1', 'backend': 'spectre', 'status': 'completed' if completed else 'failed', 'test': test,
                  'profile': profile, 'points': [point], 'issues': [] if completed else ['nominal: ' + issue], 'warnings': [],
                  'spec_hash': 'c' * 64}
        (Path(output) / 'run.json').write_text(json.dumps(result))
        return result


def output_value(value):
    return {'type': 'expr', 'value': value}


def simulate_result(dest, project, what='ok', numbers=osc_numbers, bad_pn=False):
    """What the `launch simulate` child leaves for a generated directory when its solver reads ``osc_numbers``: the
    result of kernel.simulator.run (its fields and failure words) with spectre.log and, for a failed run, the DC
    operating point file in <dest>/sim."""
    import math
    from vco_studio.kernel import noise
    from vco_studio.measure import points as P
    from vco_studio.simulator import fom_db
    dest = Path(dest)
    out = dest / 'sim'
    (out / 'psf').mkdir(parents=True, exist_ok=True)
    (out / 'spectre.log').write_text(LOGS[what])
    facts = P.design_facts(dest)
    variables = dict(facts['supplies'])
    variables.update(facts['bias'])
    variables.update({row['variable']: facts['parameters'].get(row['variable'], row['default']) for row in facts['registers'].values()})
    binding = json.loads((dest / 'binding.json').read_text())
    num = numbers(variables, temp_c=facts['temp_c'], models=[m for m in binding.get('model_includes', []) if isinstance(m, dict)])
    manifest = json.loads((dest / 'manifest.json').read_text())
    result = {'status': 'failed', 'receipt': {'schema': 'vco.run.v1', 'generated_dir': str(dest), 'timeout_s': 300.0}, 'path': str(out)}
    noise_on = (project.get('simulation') or {}).get('noise') is not False
    code = EXIT.get(what, 1)
    if what == 'timeout':
        result.update(failure_class='timeout', error='Solver timeout after 300 s (raise --timeout or simplify the analysis)')
    elif what == 'model_range':
        result.update(failure_class='model_range', error='Device geometry outside the PDK model range (CMI-2440); see %s' % (out / 'spectre.log'))
    elif what == 'no_osc':
        result.update(failure_class='no_oscillation', error='No oscillation: linear IC found no growing mode and tstab saw no onset '
                                                           '(startup gain too low); see %s' % (out / 'spectre.log'))
    elif what == 'no_growing':
        result.update(failure_class='no_growing_mode', error='No growing mode at the DC point (linear IC) and HB failed: likely no '
                                                            'oscillation (startup gain too low); see %s' % (out / 'spectre.log'))
    elif code:
        result.update(failure_class='solver_error', error='Solver exited %s; see %s' % (code, out / 'spectre.log'))
    elif what == 'small':
        result.update(failure_class='no_oscillation', error='No qualified nonzero oscillation or positive total power')
    else:
        power = sum(v for k, v in num['power'].items() if k != 'VDDB') * 1e3
        metrics = {'frequency_hz': num['f0'], 'power_mw': power, 'amplitude_diff_peak_v': num['amp']}
        if 'VDDB' in num['power']:
            metrics['power_bank_logic_mw'] = num['power']['VDDB'] * 1e3
        if not noise_on:
            metrics['noise_simulated'] = False
        for offset in (PN_OFFSETS if noise_on else ()):
            pn = num['pn'][offset] + (30.0 if bad_pn and offset == 100000 else 0.0)
            metrics['pn_%d_dbc_hz' % offset] = pn
            metrics['fom_%d_db' % offset] = fom_db(pn, num['f0'], offset, power)
        vp, vn = num['vp'], num['vn']
        result.update(status='measured', qualification='periodic_sample_not_full_band', metrics=metrics,
                      supply_power_mw={k: v * 1e3 for k, v in num['power'].items()}, registers=project['registers'],
                      warnings=['Transient steady state not detected; HB alone does not prove startup'] if what == 'steady' else [],
                      balance_1f={'v1_pos': abs(vp), 'v1_neg': abs(vn), 'imbalance_pct': 200 * (abs(vp) - abs(vn)) / (abs(vp) + abs(vn)),
                                  'cm1_v': abs(vp - vn) / 2})
        if noise_on:
            c = noise.summarize([(str(r[0]), float(r[1]), float(r[2])) for r in NOISE_ROWS], 1e6, 20)
            result['noise_contributors_1m'] = {'classes': c['classes'], 'groups': c['groups'][:6], 'top_instances': c['top_instances'],
                                               'offset_hz': c['offset_hz']}
    if result['status'] != 'measured' and what != 'model_range':
        # the DC operating point of the failed run (kernel.simulator.dc_power_mw reads the source currents)
        amps = {'VDD_SRC:p': -num['power']['VDD'] / float(variables.get('VDD', 1.0)) * 0.3}
        (out / 'psf' / 'dcOp.dc').write_text(''.join('"%s" "I" %r\n' % (k, v) for k, v in amps.items()))
    par = project['parameters']
    result.update(graph_hash=manifest['graph_hash'], physical_identity=manifest.get('physical_identity'),
                  conditions={'vdd': par['vdd'], 'vdc': par['vdc'], 'temp_c': par['temp_c']})
    (out / 'result.json').write_text(json.dumps(result))
    return result


# ------------------------------------------------------------------------------------------------- the delivery flow on both paths
def write_old_solver(path, plan_file=None):
    """A file-copy stand-in for the Spectre of `launch simulate` (kernel.simulator.run) that solves nothing: it writes
    the psf files, the log and the exit status of a run whose numbers are ``osc_numbers`` at the parameters of the
    tb.scs in its run directory, the numbers ``OscBackend`` gives the measure entry for the same state.  The real
    simulator code then leaves a real result of the earlier form (receipt, evidence hashes, parsed metrics).
    ``plan_file``: JSON {main code: key of LOGS} of what a run at that code does (default 'ok')."""
    import sys
    here = str(Path(__file__).resolve().parent)
    root = str(Path(__file__).resolve().parents[1])
    Path(path).write_text('#!' + sys.executable + '\n' + '''
import json, math, sys
from pathlib import Path
sys.path[:0] = [%r, %r]
import measure_fakes as F
from vco_studio.measure import points as P
text = Path('tb.scs').read_text()
gen = Path.cwd().parent
params = P.tb_parameters(text)
registers = json.loads((gen / 'registers.json').read_text())
project = json.loads((gen / 'project.json').read_text())
variables = {k: params[k] for k in ('VDD', 'VDDB', 'VDC') if k in params}
variables.update({r['name'].upper() + '_CODE': params[r['name'].upper() + '_CODE'] for r in registers})
binding = json.loads((gen / 'binding.json').read_text())
models = [m for m in binding.get('model_includes', []) if isinstance(m, dict)]
num = F.osc_numbers(variables, temp_c=P.tb_temperature(text) or 27.0, models=models)
plan = json.loads(Path(%r).read_text()) if %r else {}
what = plan.get(str(int(variables.get('MAIN_CODE', 0))), 'ok')
bad_pn = what == 'pn_bad'
if bad_pn:
    what = 'ok'
if what == 'guess':
    # the HB fails only while the frequency guess of the testbench is far from the oscillation
    guess = P.tb_frequency_guess(text)
    if guess and abs(guess / num['f0'] - 1) <= 0.02:
        what = 'ok'
Path('spectre.log').write_text(F.LOGS[what])
code = F.EXIT.get(what, 1)
if code:
    sys.exit(1 if code is None else (code if 0 < code < 256 else 1))
Path('psf').mkdir(exist_ok=True)
amp = 0.01 if what == 'small' else num['amp']
vdd = float(variables.get('VDD', 1.0))
level = float(variables['VDDB']) if 'VDDB' in variables else vdd
dc = ['"OUTP" (0.5 0)', '"OUTN" (0.5 0)', '"VDD_SRC:p" (%%r 0)' %% (-num['power']['VDD'] / vdd)]
if 'VDC' in variables:
    dc.append('"VBIAS_SRC:p" (%%r 0)' %% (-num['power']['VDC'] / float(variables['VDC'])))
if 'VDDB' in variables:
    dc.append('"VDDB_SRC:p" (%%r 0)' %% (-num['power']['VDDB'] / float(variables['VDDB'])))
for r in registers:
    value = int(variables[r['name'].upper() + '_CODE'])
    for b in range(int(r['bits'])):
        dc.append('"V_%%s_%%d:p" (%%r 0)' %% (r['name'], b, -1.0e-9 / level if (value >> b) & 1 else 0.0))
half = 0.5 * amp
fund = ['"OUTP" (%%r 0)' %% (half * 1.001), '"OUTN" (%%r 0)' %% (-half * 0.999)] + [x.split(' (')[0] + ' (0 0)' for x in dc[2:]]
Path('psf/hb.fd.pss_hb').write_text('HEADER\\nTYPE\\nSWEEP\\nTRACE\\nVALUE\\n"freq" 0\\n' + '\\n'.join(dc) + '\\n"freq" %%r\\n' %% num['f0'] + '\\n'.join(fund) + '\\n')
if (project.get('simulation') or {}).get('noise') is not False:
    lines = []
    for offset, pn in num['pn'].items():
        if bad_pn and offset == 100000:
            pn += 30.0
        lines += ['"relative frequency" %%r' %% float(offset), '"out" %%r' %% (amp * 10 ** (pn / 20) / math.sqrt(2))]
    Path('psf/hbnoise.pm.pnoise_hbnoise').write_text('HEADER\\nTYPE\\nSWEEP\\nTRACE\\nVALUE\\n' + '\\n'.join(lines) + '\\n')
''' % (here, root, str(plan_file or ''), bool(plan_file)))
    Path(path).chmod(0o700)
    return str(path)
