"""The earlier records built from the results of the measure-layer entries (vco_studio/measure/compat.py): bank rows for
bankpre.summarize, the replica curve of the PVT bias mirror, the vco.loopgain.v3 record of a scanned code.  The scan
record is held against ``tankscan_lab.compat``, the function that built it before, on the same engine numbers."""
import fixture_env  # noqa: F401
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import measure_fakes as F  # noqa: E402
from vco_studio.measure import bankpre, compat as C, points as P, results as R, scan as S, tankscan_lab  # noqa: E402


def bank_out(freqs, codes=range(16), failed=False):
    """A run_tests(BANK_AC) result as far as compat reads it: per frequency one point and per code C / G / Q rows."""
    rows, points = [], []
    for f in freqs:
        points.append({'status': 'failed' if failed else 'measured', 'failure_class': 'solver_error' if failed else None, 'run_dir': '/r'})
        for code in codes:
            c = 1e-12 - 5e-14 * code
            g = 1e-4 * (1 + 0.02 * code) * (f / 1e10)
            common = dict(design_id='a' * 64, test='BANK_AC', state={'main': code}, params={'freq_hz': f}, module='main')
            rows.append(R.row(metric='bank_c', value=c, **common))
            rows.append(R.row(metric='bank_g', value=g, **common))
            rows.append(R.row(metric='bank_q', value=2 * 3.141592653589793 * f * c / g, **common))
        rows.append(R.row(design_id='a' * 64, test='BANK_AC', state={}, params={'freq_hz': f}, module='main', metric='bank_c_ratio', value=4.0))
    return {'rows': rows, 'points': points}


class Bank(unittest.TestCase):
    def test_rows_for_the_summary_of_the_bank_pretune(self):
        f0 = 1e10
        out = bank_out([0.9 * f0, f0, 1.1 * f0])
        rows = C.bank_rows(out, 'main', (0, 15))
        self.assertEqual([(r['frequency_Hz'], r['main_code'], r['point']) for r in rows],
                         [(0.9 * f0, 0, 0), (0.9 * f0, 15, 15), (f0, 0, 0), (f0, 15, 15), (1.1 * f0, 0, 0), (1.1 * f0, 15, 15)])
        summary = bankpre.summarize(rows, 'main', 4, f0)
        self.assertEqual(summary['codes'], [0, 15])
        self.assertAlmostEqual(summary['c_ratio'], 1e-12 / 2.5e-13)
        self.assertAlmostEqual(summary['dc_lsb_ff'], 50.0)
        self.assertEqual(sorted(summary['q']), [0, 15])                      # the Q range is that of the requested codes only
        three = bankpre.summarize(C.bank_rows(out, 'main', (0, 7, 15)), 'main', 4, f0)
        self.assertEqual(three['codes'], [0, 7, 15])
        self.assertEqual(len(C.bank_rows(out, 'main')), 48)                  # every code measured

    def test_failures_are_errors(self):
        with self.assertRaisesRegex(C.CompatError, 'BANK_AC failed'):
            C.bank_rows(bank_out([1e10], failed=True), 'main', (0, 15))
        with self.assertRaisesRegex(C.CompatError, r'no result for code\(s\) \[15\]'):
            C.bank_rows(bank_out([1e10], codes=range(8)), 'main', (0, 15))
        with self.assertRaisesRegex(C.CompatError, 'no per-code rows'):
            C.bank_rows({'rows': [], 'points': [{'status': 'measured'}]}, 'main')


class Bias(unittest.TestCase):
    def test_the_curve_of_the_attachment(self):
        folder = Path(tempfile.mkdtemp(prefix='measure-compat-'))
        path = folder / 'VCO_BIAS_IV_A_000.json'
        path.write_text(json.dumps({'output': 'VCO_BIAS_IV_A', 'columns': ['x', 'real', 'imag'],
                                    'samples': [[0.0, 0.0, 0.0], [0.002, -1e-9, 0.0], [0.004, -4e-9, 0.0]]}))
        out = {'points': [{'status': 'measured', 'run_dir': str(folder)}],
               'rows': [R.row(design_id='a' * 64, test='BIAS_DC', metric='bias_iref', value=1e-3),
                        R.row(design_id='a' * 64, test='BIAS_DC', metric='bias_iv', attachment=str(path))]}
        self.assertEqual(C.bias_curve(out), [(0.0, 0.0), (0.002, 1e-9), (0.004, 4e-9)])       # |current|, as the mirror sweep
        with self.assertRaisesRegex(C.CompatError, 'BIAS_DC failed'):
            C.bias_curve({'points': [{'status': 'failed', 'failure_class': 'solver_error', 'run_dir': '/r'}], 'rows': []})
        with self.assertRaisesRegex(C.CompatError, 'no bias_iv curve'):
            C.bias_curve({'points': [{'status': 'measured', 'run_dir': '/r'}], 'rows': out['rows'][:1]})


def engine_point(f0=8.6e9, port2=False):
    """An analyze_point result of Tank Scan Lab (the keys the design flow and the evidence pack read)."""
    res = {'available': True, 'reason': None, 'warning': None, 'mode': 'active', 'f0_Hz': f0, 'f0_LC_Hz': 9.0e9, 'Rp_LC_ohm': 346.8,
           'Rp_loaded_ohm': 266.7, 'G_loss_S': 1 / 266.7, 'G_neg_S': 6.0e-3, 'G_core_load_S': 8.55e-4, 'G_LC_S': 2.88e-3, 'G_other_S': 1.2e-5,
           'margin': 1.6, 'margin_f0': 1.604, 'Rp_loaded_f0_ohm': 267.1, 'gm_ref_S': 0.01203, 'gds_ref_S': 1.67e-3, 'f_ref_Hz': 1e7,
           'gm_f0_S': 0.01201, 'gload_f0_S': 1.70e-3, 'gmRp': 3.2069, 'gain': 3.2069, 'gain_kind': 'gm*Z11', 'core_gates': 'on P/N',
           'gate_ratio': None, 'Q_LC': 15.2, 'Q_loaded': 11.76, 'C_eff_F': 8.16e-13, 'L_eff_H': 4.2e-10, 'module_sum_error': 2.9e-13,
           'net_check_S': 1.6e-17, 'bracket_rel': 1.0e-3, 'Z_real_ohm': -441.9, 'Z_imag_ohm': 8.9e-15,
           'modes': [{'f0_Hz': f0, 'margin': 1.6}, {'f0_Hz': 2.9e10, 'margin': 0.2}]}
    if port2:
        res.update(gate_ratio=1.31, gain=4.4, gain_kind='gm*Z21', Z21_off_ohm=[365.8, -2.0])
    res['contributions'] = [
        {'module': 'tank_inductor', 'role': 'inductor', 'G_S': 2.31e-3, 'B_S': -0.0441, 'share_pct': 61.5},
        {'module': 'array_main', 'role': 'array', 'G_S': 5.77e-4, 'B_S': 0.04006, 'share_pct': 15.4},
        {'module': 'core', 'role': 'gm', 'G_S': 8.55e-4, 'B_S': 1.197e-3, 'share_pct': 22.8, 'G_neg_S': 6.0e-3, 'gm_S': 0.01201,
         'gload_S': 1.70e-3},
        {'module': 'bias', 'role': 'load', 'G_S': 2.3e-13, 'B_S': 7.2e-13, 'share_pct': 6e-9},
        {'module': 'fixed_cap', 'role': 'load', 'G_S': 0.0, 'B_S': 2e-3, 'share_pct': 0.0}]
    return res


def entry_of(res, port2=False, code=0):
    """One entry of scan()['codes'] as measure.scan builds it from the tsl.scan.v1 code of the same engine result."""
    record = F.api_code(res, port2)                          # the field mapping of caplab.api.collect
    facts = F.facts()
    point = P.normalize({'state': {'main': code}}, facts, F.defaults)
    record['dc_sources'] = F.dc_source_values(code)
    scan = {'api_version': '1.3', 'ports': {'P': 'OUTP', 'N': 'OUTN', 'P2': 'GP' if port2 else None, 'N2': 'GN' if port2 else None},
            'dc_sources': F.dc_source_table()}
    return {'point': point, 'status': 'measured', 'failure_class': None, 'record': record, 'scan': scan, 'receipt_path': '/r/receipt.json',
            'dc': S.dc_rows(record, facts, {}, scan['dc_sources'])[1]}


class ScanRecord(unittest.TestCase):
    MODEL = {'gen': '/design', 'port': ['OUTP', 'OUTN'], 'reference_pair': ['MN1', 'MN2'], 'merges': [], 'devices': {}}
    ROLES = {'port': ['OUTP', 'OUTN'], 'ties': [], 'source': {'reference_pair': ['MN1', 'MN2']}}
    # what both records hold; the others are stated one by one below
    SAME = ('schema', 'engine', 'generated_dir', 'f_hz', 'port', 'reference_pair', 'merged', 'valid', 'warning', 'Rp_diff_ohm', 'Zoff_at_f',
            'Zon_at_f', 'G_loss_S', 'G_neg_S', 'margin', 'evaluated_at', 'modes', 'terminal_gm', 'gate_drain_ratio', 'gm_sum_ext_S',
            'gm_sum_op_S', 'gm_Rp_ext', 'Z21_ohm', 'gm_Z21_ext', 'gm_Z21_op', 'devices')

    def both(self, port2):
        res = engine_point(port2=port2)
        mrec = {c['module']: dict(c, Q_single_port1=69.4 if c['module'] == 'array_main' else None, Q_single_port2=None)
                for c in res['contributions']}
        old = tankscan_lab.compat(res, dict(self.MODEL, port2=['GP', 'GN'] if port2 else None), 2.6534, {}, mrec)
        for c in res['contributions']:
            c.update(Q_single_port1=mrec[c['module']]['Q_single_port1'], Q_single_port2=None)
        new = C.scan_record(entry_of(res, port2), '/design', self.ROLES)
        return old, new

    def test_the_record_of_a_plain_core(self):
        old, new = self.both(False)
        for key in self.SAME:
            self.assertEqual(new[key], old[key], key)
        self.assertEqual((new['Z21_ohm'], new['gate_drain_ratio'], new['gm_Z21_ext']), (266.7, 1.0, 3.2069))
        for key in ('G_core_load_S', 'G_loss_S', 'C_eff_F', 'L_eff_H', 'f0_LC_Hz', 'Rp_LC_ohm', 'margin_f0', 'gds_ref_S', 'gm_f0_S',
                    'gload_f0_S', 'gain_kind', 'Q_LC', 'Q_loaded', 'module_sum_error', 'bracket_rel'):       # read by the flow / evidence
            self.assertEqual(new['tsl'][key], old['tsl'][key], key)
        self.assertEqual(sorted(new['breakdown']), sorted(old['breakdown']))
        for name, item in old['breakdown'].items():
            for key, value in item.items():
                if key == 'gm_S':
                    self.assertEqual(new['breakdown'][name][key], abs(value))      # the API reports gm positive
                else:
                    self.assertEqual(new['breakdown'][name][key], value, (name, key))
        self.assertIsNone(new['breakdown']['fixed_cap']['Q'])                      # a lossless part has no Q
        self.assertAlmostEqual(new['breakdown']['array_main']['C_F'], 0.04006 / (2 * 3.141592653589793 * 8.6e9), places=20)
        self.assertEqual(new['breakdown']['array_main']['Q_single_port1'], 69.4)
        # what the entry adds or states differently
        self.assertEqual((new['entry'], new['code'], new['codes'], new['samples']), ('measure.scan', 0, {'main': 0, 'aux': 3}, None))
        self.assertEqual(new['bias'], {'vdc': 0.5, 'vdd': 1.0})
        values = F.dc_source_values(0)
        rule = values['VDD_SRC']['p_W'] + values['VBIAS_SRC']['p_W'] + sum(values['V_aux_%d' % k]['p_W'] for k in range(4))
        self.assertAlmostEqual(new['dc_power_mw'], rule * 1e3, places=12)

    def test_the_record_of_a_core_with_gates_on_port_2(self):
        old, new = self.both(True)
        for key in self.SAME:
            self.assertEqual(new[key], old[key], key)
        self.assertEqual((new['Z21_ohm'], new['gate_drain_ratio'], new['gm_Z21_ext']), (365.8, 1.31, 4.4))

    def test_a_code_without_resonance(self):
        entry = entry_of(engine_point())
        entry['record'] = {'available': False, 'reason': 'No resolved impedance zero crossing', 'modules': {}, 'point': {'available': False}}
        entry['status'] = 'failed'
        rec = C.scan_record(entry, '/design', self.ROLES)
        self.assertEqual((rec['valid'], rec['f_hz'], rec['Rp_diff_ohm'], rec['warning']), (False, None, None, 'No resolved impedance zero crossing'))
        self.assertIsNone(rec['dc_power_mw'])

    def test_records_by_main_code(self):
        out = {'cancelled': False, 'codes': [entry_of(engine_point(8.6e9), code=0), entry_of(engine_point(1.4e10), code=15)]}
        recs = C.scan_records(out, '/design', self.ROLES)
        self.assertEqual({c: r['f_hz'] for c, r in recs.items()}, {0: 8.6e9, 15: 1.4e10})


class GainRecord(unittest.TestCase):
    """The loop gain record of the flow from a scan evaluated at a given frequency, and at the resonance."""
    ROLES = {'port': ['OUTP', 'OUTN'], 'ties': [], 'source': {'reference_pair': ['MN1', 'MN2']}}

    def test_at_a_given_frequency(self):
        entry = entry_of(engine_point(f0=8.61e9, port2=True), port2=True)
        entry['point'] = dict(entry['point'], f_hz=8.61e9)
        rec = C.gain_record(entry, '/design', self.ROLES)
        self.assertEqual((rec['schema'], rec['evaluated_at'], rec['f_hz'], rec['f_eval_hz']), ('vco.loopgain.v3', 'given f', 8.61e9, 8.61e9))
        self.assertEqual(rec['measurement'], 'tank scan at a given frequency')
        # what autosize._gain_record reads
        self.assertEqual((rec['gm_Z21_ext'], rec['Z21_ohm'], rec['gate_drain_ratio'], rec['valid']), (4.4, 365.8, 1.31, True))
        self.assertAlmostEqual(rec['gm_Rp_ext'], 0.01203 * 266.7)
        self.assertEqual((rec['margin'], rec['Rp_diff_ohm'], rec['port'], rec['merged']), (1.6, 266.7, ['OUTP', 'OUTN'], []))
        self.assertNotIn('gm_Rp_op', rec)                                  # the operating-point gm of the earlier loopgain

    def test_at_the_resonance(self):
        rec = C.gain_record(entry_of(engine_point()), '/design', self.ROLES)
        self.assertEqual((rec['evaluated_at'], rec['measurement']), ('tank resonance (Im Z11 = 0, Tank Scan Lab)', 'tank scan at the tank resonance'))
        self.assertNotIn('f_eval_hz', rec)
        self.assertEqual((rec['gm_Z21_ext'], rec['gate_drain_ratio']), (3.2069, 1.0))


class TwoF(unittest.TestCase):
    """CM2F_AC and OSC_HB results as the CM table code reads its measurements."""

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix='measure-compat-2f-'))
        self.n = 0

    def curve(self, values):
        self.n += 1
        path = self.folder / ('VCO_CM2F_Z_OHM_%03d.json' % self.n)
        path.write_text(json.dumps({'output': 'VCO_CM2F_Z_OHM', 'columns': ['x', 'real', 'imag'],
                                    'samples': [[f, z.real, z.imag] for f, z in values]}))
        return str(path)

    def cm_out(self, aux_codes):
        rows = []
        state0 = {'main': 10, 'aux': list(aux_codes)} if aux_codes else {'main': 10}
        for aux in (aux_codes or [None]):
            state = {'main': 10, 'aux': aux} if aux is not None else {'main': 10}
            base = (aux or 0) + 1.0
            common = dict(design_id='a' * 64, test='CM2F_AC', state=state)
            rows += [R.row(metric='zcurve_passive', qual={'mode': 'cm'}, attachment=self.curve([(1e9, base + 1j), (2e9, 2 * base)]), **common),
                     R.row(metric='zcurve_passive', qual={'mode': 'out_cm'}, attachment=self.curve([(1e9, 7 * base), (2e9, 8 * base)]), **common),
                     R.row(metric='zcurve_active', qual={'mode': 'cm'}, attachment=self.curve([(1e9, 3 * base), (2e9, 4 * base - 2j)]), **common),
                     R.row(metric='z2f_passive', qual={'mode': 'cm', 'part': 'mag'}, value=12.0, **common)]
            if aux_codes:
                rows.append(R.row(metric='zcurve_dm', attachment=self.curve([(1e9, 5 * base), (2e9, 6 * base)]), **common))
        return {'points': [{'status': 'measured', 'run_dir': str(self.folder), 'point': {'state': state0}}], 'rows': rows}

    def test_the_curves_of_a_swept_register(self):
        res = C.cm_curves(self.cm_out([0, 3]))
        self.assertEqual(sorted(res), ['active', 'passive'])
        self.assertEqual(sorted(res['passive']), ['cm', 'dm', 'out_cm'])              # the shape of cmtest.scan with the DM mode
        self.assertEqual(sorted(res['active']), ['cm'])
        self.assertEqual(sorted(res['passive']['cm']), [0, 3])
        self.assertEqual(res['passive']['cm'][3], [(1e9, 4 + 1j), (2e9, 8 + 0j)])
        self.assertEqual(res['active']['cm'][0], [(1e9, 3 + 0j), (2e9, 4 - 2j)])
        self.assertEqual(res['passive']['dm'][3], [(1e9, 20 + 0j), (2e9, 24 + 0j)])

    def test_the_curves_without_a_sweep(self):
        res = C.cm_curves(self.cm_out(None))
        self.assertEqual(sorted(res['passive']), ['cm', 'out_cm'])
        self.assertEqual(list(res['passive']['cm']), [None])                           # cmtest.scan keys the curve by None
        self.assertEqual(list(res['active']['cm']), [None])

    def test_failures_are_errors(self):
        with self.assertRaisesRegex(C.CompatError, 'CM2F_AC failed \\(solver_error\\)'):
            C.cm_curves({'points': [{'status': 'failed', 'failure_class': 'solver_error', 'run_dir': '/r', 'point': {'state': {}}}], 'rows': []})
        with self.assertRaisesRegex(C.CompatError, 'no impedance curve'):
            C.cm_curves({'points': [{'status': 'measured', 'run_dir': '/r', 'point': {'state': {}}}], 'rows': []})
        with self.assertRaisesRegex(C.CompatError, 'OSC_HB failed \\(no_oscillation\\)'):
            C.z2_record({'points': [{'status': 'failed', 'failure_class': 'no_oscillation', 'run_dir': '/r'}], 'rows': []})

    def test_the_large_signal_impedance(self):
        common = dict(design_id='a' * 64, test='OSC_HB', state={'main': 10, 'aux': 8})
        rows = [R.row(metric='f0', value=9.2e9, **common), R.row(metric='amp_diff_peak', value=0.95, **common),
                R.row(metric='z2', qual={'part': 'mag', 'mode': 'cm'}, value=50.0, **common),
                R.row(metric='z2', qual={'part': 'phase', 'mode': 'cm'}, value=-60.0, **common),
                R.row(metric='supply_power', qual={'supply': 'VDD'}, value=2.5e-3, **common)]
        out = {'points': [{'status': 'measured', 'run_dir': '/r', 'receipt_path': '/r/receipt.json'}], 'rows': rows}
        z = C.z2_record(out)
        self.assertEqual((z['mode'], z['f0_hz'], z['v1_dm_v'], z['z2_ohm'], z['z2_phase_deg']), ('cm', 9.2e9, 0.95, 50.0, -60.0))
        self.assertAlmostEqual(z['z2'][0], 25.0)
        self.assertAlmostEqual(z['z2'][1], -43.30127018922193)
        for key in ('mode', 'f0_hz', 'v1_dm_v', 'v2_mode_v', 'i2_core_a', 'z2_ohm', 'z2_phase_deg', 'z2'):
            self.assertIn(key, z)                                           # the keys of cmtest.z2_return
        # a test without the impedance output (no core current saved): the record says so, as z2_return does
        none = C.z2_record({'points': out['points'], 'rows': rows[:2]})
        self.assertEqual((none['z2'], none['z2_ohm'], none['z2_phase_deg'], none['f0_hz']), (None, None, None, 9.2e9))


if __name__ == '__main__':
    unittest.main()
