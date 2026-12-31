"""Testbench entry of the measure layer (vco_studio/measure/tb.py) with a fake TB Generator and a fake solver: the
request of a point, the rows of a run result, reuse of results, the retry of a crashed solver, and the modules the
layer imports."""
import fixture_env  # noqa: F401
from fixture_env import needs_packs
import ast
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import measure_fakes as F  # noqa: E402
from vco_studio.measure import points as P, results as R, tb  # noqa: E402

IDENTITY = {'tool': 'vco-tb-generator', 'version': '9.9.0', 'commit': 'abc', 'root': '/nonexistent/tbgen'}


class Harness(unittest.TestCase):
    def setUp(self):
        self.out = Path(tempfile.mkdtemp(prefix='measure-tb-'))
        self.identity = dict(IDENTITY)
        fake = types.SimpleNamespace(to_spec=F.to_spec)
        for target, value in (('vco_studio.measure.points.design_facts', lambda design_dir: F.facts()),
                              ('vco_studio.measure.points.code_defaults', F.defaults),
                              ('vco_studio.measure.tb.base_request', lambda *a, **k: F.request()),
                              ('vco_studio.measure.tools.identity', lambda tool: dict(self.identity)),
                              ('vco_studio.measure.tools.module', lambda tool, name=None: fake)):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_tests(self, solver, points, test='OSC_PN', **kw):
        kw.setdefault('lock', False)
        kw.setdefault('parallel', 1)
        return tb.run_tests('/nonexistent/design', test, points, out_dir=self.out, runner=solver, **kw)


class Request(unittest.TestCase):
    def point(self, raw):
        return P.normalize(raw, F.facts(), F.defaults)

    def test_a_point_restates_the_request(self):
        point = self.point({'state': {'main': 0, 'bias': {'VDC': 0.61}}, 'f_hz': 7.5e9,
                            'condition': {'temp_c': 80, 'supplies': {'VDD': 0.95, 'VDDB': 0.95}}, 'params': {'X': 2}})
        request, overrides = tb.point_request(F.request(), point, F.facts(), workspace='/ws')
        self.assertEqual(request['variables'], {'VDD': 0.95, 'VDC': 0.61, 'VDDB': 0.95, 'MAIN_CODE': 0, 'AUX_CODE': 3})
        self.assertEqual(request['temperature_c'], 80.0)
        self.assertEqual(request['analysis']['frequency_hz'], 7.5e9)
        self.assertEqual(request['analysis']['offsets_hz'], [1e4, 1e5, 1e6, 1e7])
        self.assertEqual(request['models'], F.request()['models'])
        self.assertEqual((request['workspace'], overrides), ('/ws', {'X': 2}))

    def test_a_swept_register_is_an_override(self):
        point = self.point({'state': {'main': 10, 'aux': [4, 5, 6]}})
        request, overrides = tb.point_request(F.request(), point, F.facts())
        self.assertEqual(request['variables']['AUX_CODE'], 4)
        self.assertEqual(overrides, {'AUX_CODE': '4 5 6'})

    def test_a_process_corner_needs_its_model_sections(self):
        point = self.point({'condition': {'process': 'ss'}})
        with self.assertRaises(tb.MeasureError):
            tb.point_request(F.request(), point, F.facts())
        pvt = {'process': {'ss': [{'path': '/fixture/devices.inc', 'section': 'ss'}]}}
        request, _ = tb.point_request(F.request(), point, F.facts(), pvt=pvt)
        self.assertEqual(request['models'], [{'path': '/fixture/devices.inc', 'section': 'ss'}])
        with self.assertRaises(tb.MeasureError):
            tb.process_models({'process': {'ss': [{'section': 'ss'}]}}, 'ss', 'tt')
        self.assertIsNone(tb.process_models(None, 'tt', 'tt'))

    def test_meta_of_a_test(self):
        spec = F.to_spec(F.request())
        meta = tb.test_meta(spec, 'OSC_PN')
        self.assertEqual(meta, {'test': 'OSC_PN', 'design_mode': 'cm', 'registers': {'MAIN_CODE': 'main', 'AUX_CODE': 'aux'},
                                'sources': {'VDD_SRC': 'VDD', 'VDDB_SRC': 'VDDB', 'VDC_SRC': 'VDC', 'REG_main': 'REG_main',
                                            'REG_aux': 'REG_aux'},
                                'supply_roles': {'VDD': 'core', 'VDDB': 'array_logic', 'VDC': 'bias', 'REG_main': 'register_bit',
                                                 'REG_aux': 'register_bit'}, 'supply_roles_source': 'request'})
        self.assertEqual(tb.test_meta(spec, 'CM2F_AC')['sweep_register'], 'aux')
        self.assertEqual(tb.test_meta(spec, 'BANK_AC')['bank_register'], 'main')
        self.assertEqual(tb.test_meta(spec, 'BANK_AC_AUX')['bank_register'], 'aux')
        with self.assertRaisesRegex(tb.MeasureError, 'self-biased'):
            tb.test_meta(spec, 'BIAS_DC')


class Rows(unittest.TestCase):
    def setUp(self):
        self.facts = F.facts()
        self.point = P.normalize({'state': {'main': 10}, 'condition': {'corner': 'NOM'}}, self.facts, F.defaults)
        self.meta = tb.test_meta(F.to_spec(F.request()), 'OSC_PN')

    def test_oscillator_outputs_become_canonical_rows(self):
        result = {'points': [F.osc_point({'MAIN_CODE': 10, 'AUX_CODE': 8})]}
        rows, unmapped = tb.rows_of(result, self.facts, self.point, self.meta, fidelity='design', tool=IDENTITY, attach=False)
        self.assertEqual(unmapped, ['VCO_FUTURE_OUTPUT'])
        by = {(r['metric'],) + tuple(r['qual'][k] for k in sorted(r['qual'])): r for r in rows}
        self.assertEqual(by[('f0',)]['value'], 9.2e9)
        self.assertEqual(by[('pn', 1e6)]['value'], -115.0)
        self.assertEqual(by[('fom_supply', 1e6)]['value'], 190.5)
        power = 2.5e-3 + 3e-8 + 1e-6 + 8e-6                        # without the array logic supply
        self.assertEqual(by[('power',)]['value'], power)
        self.assertEqual(by[('fom', 1e6)]['value'], R.figure_of_merit(9.2e9, 1e6, -115.0, power))
        self.assertEqual(by[('supply_power', 'VDD')]['value'], 2.5e-3)
        self.assertEqual(by[('power_supply',)]['unit'], 'W')
        self.assertEqual(by[('z2', 'cm', 'mag')]['value'], 47.0)
        self.assertIn(('noise_contrib', 1e6), by)
        row = by[('f0',)]
        self.assertEqual((row['design_id'], row['test'], row['backend'], row['fidelity'], row['corner'], row['state_label']),
                         ('a' * 64, 'OSC_PN', 'spectre', 'design', 'NOM', None))
        self.assertEqual(row['state'], {'main': 10, 'aux': 8, 'bias': {'VDC': 0.54}})
        self.assertEqual((row['status'], row['qualified'], row['tool'], row['tool_version']), ('measured', True, 'vco-tb-generator', '9.9.0'))
        self.assertNotIn('VCO_CODE', ' '.join(r['metric'] for r in rows))
        # an older TB Generator without the source outputs: no power of the design rule, no fom with it
        old = {k: v for k, v in result['points'][0]['outputs'].items() if 'REG_' not in k}
        rows, _ = tb.rows_of({'points': [dict(result['points'][0], outputs=old)]}, self.facts, self.point, self.meta,
                             fidelity='design', attach=False)
        self.assertFalse({'power', 'fom'} & {r['metric'] for r in rows})

    def test_a_noise_analysis_that_fails_after_the_steady_state(self):
        item = F.osc_point({'MAIN_CODE': 10}, state='failed', issues=['x'])
        item['outputs'] = {k: v for k, v in F.osc_point({'MAIN_CODE': 10})['outputs'].items() if 'HBNOISE' not in k}
        meta = dict(self.meta, test='OSC_PN')
        rows, _ = tb.rows_of({'points': [item]}, self.facts, self.point, meta, fidelity='design', failure='solver_crash', attach=False)
        self.assertEqual([r['status'] for r in rows if r['metric'] == 'f0'], ['measured'])
        self.assertEqual([(r['qual']['offset_hz'], r['value'], r['status'], r['failure_class']) for r in rows if r['metric'] == 'pn'],
                         [(o, None, 'failed', 'solver_crash') for o in tb.OFFSETS])

    def test_a_failed_point_keeps_one_failed_row(self):
        issue = 'HB oscillator has no usable carrier (missing, non-finite, DC or numerical solution)'
        result = {'points': [F.osc_point({'MAIN_CODE': 10}, state='failed', issues=[issue])]}
        rows, _ = tb.rows_of(result, self.facts, self.point, self.meta, fidelity='design', attach=False)
        self.assertEqual([(r['metric'], r['value'], r['status'], r['failure_class'], r['qualified']) for r in rows],
                         [('f0', None, 'failed', 'no_oscillation', False)])
        rows, _ = tb.rows_of({'points': []}, self.facts, self.point, self.meta, fidelity='design', failure='solver_crash', attach=False)
        self.assertEqual([(r['metric'], r['status'], r['failure_class']) for r in rows], [('f0', 'failed', 'solver_crash')])

    def test_failure_classes(self):
        cases = {'Spectre timed out': 'timeout', 'HB_STEADY_STATE_FAILED': 'steady_state',
                 'missing zero-error Spectre terminal summary or Spectre exit status is not zero': 'solver_error',
                 'required evaluated expression missing or unreadable: X (bad)': 'extract_error'}
        for issue, want in cases.items():
            self.assertEqual(tb.classify_failure({'issues': [issue]}), want)
        self.assertEqual(tb.classify_failure({'issues': ['anything']}, crashed=True), 'solver_crash')

    def test_cm2f_rows_name_the_excitation_and_follow_the_swept_register(self):
        meta = tb.test_meta(F.to_spec(F.request()), 'CM2F_AC')
        point = P.normalize({'state': {'main': 10, 'aux': [4, 5]}}, self.facts, F.defaults)
        pts = []
        for aux in (4, 5):
            for exc in (0, 1, 2):
                pts.append({'point_id': len(pts), 'variables': {'MAIN_CODE': 10, 'AUX_CODE': aux, 'CM2F_EXC': exc, 'VCO_F0_REF': 9e9},
                            'outputs': {'VCO_CM2F_Z2F_MAG_OHM': F.output(50.0 + aux + exc), 'VCO_CM2F_Z2F_PHASE_DEG': F.output(-60.0),
                                        'VCO_CM2F_FRES_Hz': F.output(1.8e10), 'VCO_CM2F_ZRES_OHM': F.output(130.0),
                                        'VCO_CM2F_EXC': F.output(exc), 'VCO_CM2F_Z_OHM': {'type': 'expr', 'value': 'wave'}},
                            'output_waveforms': {'VCO_CM2F_Z_OHM': {'curves': [{'samples': [[1e9, 1.0, 2.0], [2e9, 3.0, 4.0]]}]}},
                            'completion': {'state': 'completed'}, 'issues': []})
        run = Path(tempfile.mkdtemp(prefix='measure-tb-'))
        rows, unmapped = tb.rows_of({'points': pts}, self.facts, point, meta, fidelity='design', run_dir=run)
        self.assertEqual(unmapped, [])
        got = R.metrics(rows, design_id='a' * 64, test='CM2F_AC', state={'main': 10, 'aux': 5, 'bias': {'VDC': 0.54}})
        self.assertEqual(got[('z2f_passive', 'cm', 'mag')], 55.0)
        self.assertEqual(got[('z2f_active', 'cm', 'mag')], 57.0)
        self.assertEqual(got[('z2f_active', 'cm', 'phase')], -60.0)
        self.assertEqual(got[('dm_z2f', 'mag')], 56.0)
        self.assertEqual({r['params']['f_ref_hz'] for r in rows}, {9e9})
        self.assertEqual(got['dm_fres'], 1.8e10)
        self.assertEqual(got[('fres_passive', 'cm')], 1.8e10)
        curves = [r for r in rows if r['metric'] == 'zcurve_passive']
        self.assertEqual(len(curves), 2)
        data = json.loads(Path(curves[0]['attachment']).read_text())
        self.assertEqual((data['output'], data['samples'][1]), ('VCO_CM2F_Z_OHM', [2e9, 3.0, 4.0]))
        self.assertTrue(Path(curves[0]['attachment']).is_relative_to(run))

    def test_bank_curves_become_one_row_per_code(self):
        meta = tb.test_meta(F.to_spec(F.request()), 'BANK_AC_AUX')
        item = {'point_id': 0, 'variables': {'VCO_BANK_F': 9e9},
                'outputs': {'VCO_BANK_C_F': {'value': 'wave'}, 'VCO_BANK_Q': {'value': 'wave'}, 'VCO_BANK_G_S': {'value': 'wave'},
                            'VCO_BANK_Y_S': {'value': 'wave'}, 'VCO_BANK_C_RATIO': F.output(3.2), 'VCO_BANK_Q_MIN': F.output(40.0),
                            'VCO_BANK_F_Hz': F.output(9e9)},
                'output_waveforms': {'VCO_BANK_C_F': {'curves': [{'samples': [[0, 7.4e-13, 0], [15, 2.3e-13, 0]]}]},
                                     'VCO_BANK_Q': {'curves': [{'samples': [[0, 66.0, 0], [15, 30.0, 0]]}]},
                                     'VCO_BANK_G_S': {'curves': [{'samples': [[0, 6e-4, 0], [15, 4e-4, 0]]}]},
                                     'VCO_BANK_Y_S': {'curves': [{'samples': [[0, 6e-4, 4e-2], [15, 4e-4, 1e-2]]}]}},
                'completion': {'state': 'completed'}, 'issues': []}
        rows, unmapped = tb.rows_of({'points': [item]}, self.facts, self.point, meta, fidelity='design', attach=False)
        self.assertEqual(unmapped, [])
        self.assertEqual({r['module'] for r in rows}, {'aux_bank'})
        self.assertEqual([(r['qual'], r['params']) for r in rows], [({}, {'freq_hz': 9e9})] * len(rows))
        got = R.metrics(rows, design_id='a' * 64, test='BANK_AC_AUX', state={'aux': 15}, module='aux_bank', corner='NOM')
        self.assertEqual(got, {'bank_c': 2.3e-13, 'bank_q': 30.0, 'bank_g': 4e-4})
        whole = R.metrics(rows, design_id='a' * 64, test='BANK_AC_AUX', state={}, module='aux_bank', corner='NOM')
        self.assertEqual(whole, {'bank_c_ratio': 3.2, 'bank_q_min': 40.0})
        self.assertEqual({r['state_label'] for r in rows if not r['state']}, {'all'})


class RegisterCoding(Harness):
    def test_a_register_the_testbench_cannot_drive_is_refused(self):
        facts = F.facts()
        facts['registers']['aux']['style'] = 'thermometer'
        solver = F.Solver()
        with mock.patch('vco_studio.measure.points.design_facts', lambda design_dir: facts):
            with self.assertRaisesRegex(tb.MeasureError, 'register aux is thermometer coded'):
                self.run_tests(solver, [{'state': {'main': 0}}])
        self.assertEqual(solver.calls, [])


class CrashDetection(unittest.TestCase):
    def test_crash_signs_in_logs_and_exit_status(self):
        root = Path(tempfile.mkdtemp(prefix='measure-tb-'))
        self.assertFalse(tb.crashed(root / 'missing'))
        run = root / 'nominal' / 'run00'
        (run / 'psf').mkdir(parents=True)
        (run / 'psf' / 'spectre.out').write_text(F.GOOD_LOG)
        (run / 'command.json').write_text('{"returncode": 1}')
        self.assertFalse(tb.crashed(root))
        (run / 'command.json').write_text('{"returncode": 139}')
        self.assertTrue(tb.crashed(root))
        (run / 'command.json').write_text('{"returncode": 0}')
        for sign in ('FATAL (SPECTRE-18): internal', 'Process was terminated with SIGSEGV signal', 'Segmentation fault (core dumped)'):
            (run / 'stdout.log').write_text('...\n' + sign + '\n')
            self.assertTrue(tb.crashed(root), sign)


class Cache(Harness):
    def test_the_same_point_is_simulated_once(self):
        solver = F.Solver()
        first = self.run_tests(solver, [{'state': {'main': 0}}, {'state': {'main': 15}}])
        self.assertEqual(len(solver.calls), 2)
        self.assertEqual([p['status'] for p in first['points']], ['measured', 'measured'])
        self.assertEqual([p['cached'] for p in first['points']], [False, False])
        self.assertEqual(solver.calls[0]['variables']['MAIN_CODE'], 0)
        self.assertEqual(solver.calls[0]['variables']['AUX_CODE'], 3)           # what the design netlists at code 0
        self.assertEqual(solver.calls[0]['profile'], 'design')
        self.assertEqual(solver.calls[0]['wrapper'], [])
        again = self.run_tests(solver, [{'state': {'main': 15}}, {'state': {'main': 0, 'aux': 3}}])
        self.assertEqual(len(solver.calls), 2)
        self.assertEqual([p['cached'] for p in again['points']], [True, True])
        self.assertEqual(again['points'][0]['key'], first['points'][1]['key'])
        self.assertTrue(all('cached' in r['flags'] for r in again['rows']))
        f0 = lambda out, main: R.metrics(out['rows'], design_id='a' * 64, test='OSC_PN',
                                         state=P.normalize({'state': {'main': main}}, F.facts(), F.defaults)['state'])['f0']
        self.assertEqual((f0(first, 15), f0(again, 15)), (9e9 + 15e8, 9e9 + 15e8))
        # another fidelity, another test, another tool version: new runs
        self.run_tests(solver, [{'state': {'main': 0}}], fidelity='delivery')
        self.run_tests(solver, [{'state': {'main': 0}}], test='OSC_HB')
        self.identity['version'] = '9.9.1'
        self.run_tests(solver, [{'state': {'main': 0}}])
        self.assertEqual(len(solver.calls), 5)
        self.assertEqual(solver.calls[2]['profile'], 'delivery')
        self.run_tests(solver, [{'state': {'main': 0}}], cache=False)
        self.assertEqual(len(solver.calls), 6)

    def test_point_directory_receipt_and_rows(self):
        solver = F.Solver()
        out = self.run_tests(solver, [{'state': {'main': 8}, 'condition': {'corner': 'NOM'}}])
        record = out['points'][0]
        folder = Path(record['run_dir'])
        self.assertEqual(folder.parent, self.out / 'OSC_PN')
        self.assertTrue(record['key'].startswith(folder.name))
        receipt = json.loads((folder / 'receipt.json').read_text())
        self.assertEqual(receipt, record['receipt'])
        self.assertEqual((receipt['schema'], receipt['status'], receipt['run'], receipt['retried']),
                         ('vco.measure.receipt.v1', 'measured', 'attempt1/run.json', False))
        self.assertEqual(receipt['tool'], {'tool': 'vco-tb-generator', 'version': '9.9.0', 'commit': 'abc'})
        self.assertEqual(receipt['point']['state'], {'main': 8, 'aux': 7, 'bias': {'VDC': 0.532}})
        self.assertEqual(json.loads((folder / 'request.json').read_text())['variables']['VDC'], 0.532)
        # raw solver data is dropped, logs and netlists stay
        run = folder / 'attempt1' / 'nominal' / 'run00'
        self.assertEqual(sorted(p.name for p in (run / 'psf').iterdir()), ['spectre.out'])
        self.assertTrue((run / 'input.scs').is_file())
        row = out['rows'][0]
        self.assertEqual((row['run_dir'], row['corner'], row['state_label'], row['receipt_sha256']),
                         (str(folder), 'NOM', 'mid', record['receipt_sha256']))
        table = self.out / 'results.csv'
        R.write(table, out['rows'])
        back = R.read(table)
        self.assertEqual(back[0]['run_dir'], 'OSC_PN/' + folder.name)
        attachments = [r['attachment'] for r in back if r['attachment']]
        self.assertTrue(attachments and all((self.out / a).is_file() for a in attachments))

    def test_duplicate_points_of_one_request_run_once(self):
        solver = F.Solver()
        out = self.run_tests(solver, [{'state': {'main': 0}}, {'state': {'main': 0}}, {'state': {'main': 0}, 'condition': {'corner': 'H3x'}}],
                             parallel=3)
        self.assertEqual(len(solver.calls), 1)
        self.assertEqual(len(out['points']), 3)
        corners = [r['corner'] for r in out['rows'] if r['metric'] == 'f0']
        self.assertEqual(corners, [None, 'H3x'])

    def test_a_swept_register_gives_rows_per_code(self):
        solver = F.Solver()
        out = self.run_tests(solver, [{'state': {'main': [0, 15]}}])
        self.assertEqual(len(solver.calls), 1)
        self.assertEqual(solver.calls[0]['overrides'], {'MAIN_CODE': '0 15'})
        got = sorted((r['state']['main'], r['value'], r['state_label']) for r in out['rows'] if r['metric'] == 'f0')
        self.assertEqual(got, [(0, 9e9, 'min'), (15, 9e9 + 15e8, 'max')])

    def test_a_request_of_the_caller_replaces_the_builder(self):
        solver = F.Solver()
        request = F.request()
        request['variables']['VDD'] = 1.1
        with mock.patch('vco_studio.measure.tb.base_request', side_effect=AssertionError('builder called')):
            out = self.run_tests(solver, [{'state': {'main': 0}}], request=request)
        self.assertEqual(out['points'][0]['status'], 'measured')
        self.assertEqual(request['variables']['MAIN_CODE'], 10)                   # the caller's request is not changed
        self.assertEqual(len(solver.calls), 1)
        self.run_tests(solver, [{'state': {'main': 0}}])                          # the built request: another result
        self.assertEqual(len(solver.calls), 2)
        moved = dict(request, workspace='/elsewhere')                              # paths of a run are not the fixture
        self.assertEqual(tb.request_identity(moved), tb.request_identity(request))
        changed = dict(request, structure={'cm_modes': [{'name': 'cm2'}]})
        self.assertNotEqual(tb.request_identity(changed), tb.request_identity(request))
        with mock.patch('vco_studio.measure.tb.base_request', side_effect=AssertionError('builder called')):
            self.run_tests(solver, [{'state': {'main': 0}}], request=moved)
            self.assertEqual(len(solver.calls), 2)
            self.run_tests(solver, [{'state': {'main': 0}}], request=changed)
            self.assertEqual(len(solver.calls), 3)

    def test_setup_errors_are_raised(self):
        with self.assertRaisesRegex(tb.MeasureError, 'not part of the testbench'):
            self.run_tests(F.Solver(), [{}], test='BIAS_DC')
        with self.assertRaises(NotImplementedError):
            self.run_tests(F.Solver(), [{}], backend='maestro')
        with self.assertRaises(P.PointError):
            self.run_tests(F.Solver(), [{'state': {'main': 99}}])


class CrashRetry(Harness):
    def test_a_crashed_solver_is_retried_once_and_the_rows_are_marked(self):
        solver = F.Solver(['crash', 'ok'])
        out = self.run_tests(solver, [{'state': {'main': 0}}])
        self.assertEqual(len(solver.calls), 2)
        record = out['points'][0]
        self.assertEqual((record['status'], record['retried'], record['failure_class']), ('measured', True, None))
        attempts = record['receipt']['attempts']
        self.assertEqual([(a['dir'], a['status'], a['crashed']) for a in attempts],
                         [('attempt1', 'failed', True), ('attempt2', 'completed', False)])
        self.assertNotEqual(solver.calls[0]['output'], solver.calls[1]['output'])
        self.assertEqual(record['receipt']['run'], 'attempt2/run.json')
        # (the log of the fictional point holds SPCRTRF-15310: its rows are `warned` as well)
        self.assertTrue(out['rows'] and all(r['flags'] == 'retried warned' and r['status'] == 'measured' for r in out['rows']))
        # the first crash stays recorded with its log
        self.assertIn('SPECTRE-18', (Path(record['run_dir']) / 'attempt1/nominal/run00/psf/spectre.out').read_text())
        again = self.run_tests(solver, [{'state': {'main': 0}}])
        self.assertEqual(len(solver.calls), 2)
        self.assertTrue(all(r['flags'] == 'retried cached warned' for r in again['rows']))

    def test_two_crashes_fail_the_point_and_are_not_cached(self):
        solver = F.Solver(['crash', 'crash', 'ok'])
        out = self.run_tests(solver, [{'state': {'main': 0}}])
        self.assertEqual(len(solver.calls), 2)
        record = out['points'][0]
        self.assertEqual((record['status'], record['failure_class'], record['retried']), ('failed', 'solver_crash', True))
        self.assertEqual([(r['metric'], r['status'], r['failure_class'], r['flags']) for r in out['rows']],
                         [('f0', 'failed', 'solver_crash', 'retried')])
        again = self.run_tests(solver, [{'state': {'main': 0}}])
        self.assertEqual(len(solver.calls), 3)
        self.assertEqual((again['points'][0]['status'], again['points'][0]['cached']), ('measured', False))

    def test_a_failure_that_is_no_crash_is_not_retried_and_is_kept(self):
        solver = F.Solver(['no_osc', 'ok'])
        out = self.run_tests(solver, [{'state': {'main': 0}}])
        self.assertEqual(len(solver.calls), 1)
        self.assertEqual((out['points'][0]['status'], out['points'][0]['failure_class'], out['points'][0]['retried']),
                         ('failed', 'no_oscillation', False))
        self.assertEqual([(r['metric'], r['status'], r['failure_class'], r['flags']) for r in out['rows']],
                         [('f0', 'failed', 'no_oscillation', None)])
        again = self.run_tests(solver, [{'state': {'main': 0}}])
        self.assertEqual(len(solver.calls), 1)
        self.assertTrue(again['points'][0]['cached'])

    def test_a_solver_that_cannot_start_is_an_infrastructure_failure(self):
        solver = F.Solver(['raise', 'ok'])
        out = self.run_tests(solver, [{'state': {'main': 0}}])
        self.assertEqual(len(solver.calls), 1)
        self.assertEqual((out['points'][0]['status'], out['points'][0]['failure_class']), ('failed', 'infrastructure'))
        self.assertIn('solver executable not found', out['points'][0]['receipt']['attempts'][0]['error'])
        self.assertEqual([(r['metric'], r['status'], r['failure_class']) for r in out['rows']], [('f0', 'failed', 'infrastructure')])
        self.run_tests(solver, [{'state': {'main': 0}}])
        self.assertEqual(len(solver.calls), 2)                  # not kept: the next request runs again


class Boundary(unittest.TestCase):
    """The measure layer imports the kernel, the measurement modules and the standard library only."""
    ALLOWED = {'common', 'site', 'generator', 'schematic_bus', 'exttools', 'tank_model', 'vendored', 'noise'}
    FORBIDDEN = {'autosize', 'cellflow', 'steps', 'gainmodel', 'pvtdesign', 'chain', 'integrations', 'flow', 'stages', 'strategies',
                 'postcal', 'multistart', 'tailres', 'ui', 'cli', 'tb_launch'}

    ENTRY_FILES = ('__init__.py', 'results.py', 'points.py', 'tools.py', 'tb.py', 'scan.py')

    def test_imports_of_the_package(self):
        # the two entries and their helpers; the other measurement modules of this folder are held to the layer rule
        # by tools/check_imports.py (tests/test_layers.py)
        found = set()
        for path in sorted((ROOT / 'vco_studio' / 'measure' / name) for name in self.ENTRY_FILES):
            for node in ast.walk(ast.parse(path.read_text(), str(path))):
                if isinstance(node, ast.ImportFrom) and node.level == 2:
                    found.update([node.module.split('.')[1]] if '.' in (node.module or '') else [a.name for a in node.names])      # ..folder.module
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and (node.module or '').startswith('vco_studio'):
                    self.fail('%s: absolute import of %s' % (path.name, node.module))
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(alias.name.startswith(('vco_studio', 'vco_tbgen', 'caplab')), '%s: import %s' % (path.name, alias.name))
        self.assertFalse(found & self.FORBIDDEN, found & self.FORBIDDEN)
        self.assertEqual(found - self.ALLOWED, set(), 'a new import of the measure layer: add it to the ownership table first')

    def test_the_request_can_come_from_the_caller(self):
        with mock.patch('vco_studio.kernel.common.optional', lambda name: None):
            with self.assertRaisesRegex(tb.MeasureError, 'request='):
                tb.base_request('/nonexistent/design', '/nonexistent/ws')

    def test_importing_the_package_needs_no_tool(self):
        import vco_studio.measure as M
        self.assertTrue(callable(M.run_tests))
        self.assertTrue(callable(M.scan.scan))


if __name__ == '__main__':
    unittest.main()
