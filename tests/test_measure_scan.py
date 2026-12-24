"""Small-signal entry of the measure layer (vco_studio/measure/scan.py) with a fake Tank Scan Lab: the hints of a scan,
the rows of a code record, reuse per code and the retry of a crashed solver."""
import fixture_env  # noqa: F401
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import measure_fakes as F  # noqa: E402
from vco_studio.measure import points as P, results as R, scan as S, tb  # noqa: E402

IDENTITY = {'tool': 'tank-scan-lab', 'version': '1.2', 'entry_sha256': 'e' * 64, 'root': '/nonexistent/tsl', 'commit': None}


def parameters(project, mains):
    return {int(m): F.defaults(project, m) for m in mains}


class Hints(unittest.TestCase):
    def build(self, raws, **kw):
        facts = F.facts()
        pts = [P.normalize(raw, facts, F.defaults) for raw in raws]
        per = [S.point_parameters(p, facts, F.defaults(None, p['state']['main'])) for p in pts]
        return S.build_hints(F.ROLES, facts, pts, per, **kw)

    def test_per_code_parameters_are_those_that_change_with_the_code(self):
        hints = self.build([{'state': {'main': 0}}, {'state': {'main': 8}}, {'state': {'main': 15}}])
        self.assertEqual(hints['schema'], 'tsl.hints.v1')
        self.assertEqual(hints['per_code'], [{'AUX_CODE': 3, 'MAIN_CODE': 0, 'VDC': 0.5}, {'AUX_CODE': 7, 'MAIN_CODE': 8, 'VDC': 0.532},
                                             {'AUX_CODE': 10, 'MAIN_CODE': 15, 'VDC': 0.56}])
        self.assertNotIn('conditions', hints)
        self.assertNotIn('f_eval', hints)
        self.assertEqual((hints['dut'], hints['port'], hints['port2'], hints['common'], hints['gm']),
                         ('DUT', ['OUTP', 'OUTN'], None, ['SN'], ['MN1', 'MN2']))
        self.assertEqual(hints['modules']['array_main'], {'category': 'array_main', 'instances': ['ICT']})

    def test_constant_parameters_that_differ_from_the_testbench_are_conditions(self):
        cond = {'temp_c': 80, 'supplies': {'VDD': 0.95, 'VDDB': 0.95}}
        hints = self.build([{'state': {'main': 0, 'aux': 8, 'bias': {'VDC': 0.6}}, 'condition': cond},
                            {'state': {'main': 15, 'aux': 8, 'bias': {'VDC': 0.6}}, 'condition': cond}],
                           f_eval=[7e9, 12e9], sections={'tt': 'ss'}, frequency={'points': 301})
        self.assertEqual(hints['per_code'], [{'MAIN_CODE': 0}, {'MAIN_CODE': 15}])
        self.assertEqual(hints['conditions'], {'params': {'VDC': 0.6, 'VDD': 0.95, 'VDDB': 0.95}, 'temp': 80.0, 'sections': {'tt': 'ss'}})
        self.assertEqual((hints['f_eval'], hints['frequency']), ([7e9, 12e9], {'points': 301}))

    def test_one_code_keeps_its_main_code_and_states_what_differs(self):
        hints = self.build([{'state': {'main': 15}}])
        self.assertEqual(hints['per_code'], [{'MAIN_CODE': 15}])
        self.assertEqual(hints['conditions'], {'params': {'AUX_CODE': 10, 'VDC': 0.56}})

    def test_section_map_of_a_process_corner(self):
        nominal = [{'path': '/f/a.inc', 'section': 'tt'}, {'path': '/f/a.inc', 'section': 'tt_mim'}, {'path': '/f/b.inc'}]
        corner = [{'path': '/f/a.inc', 'section': 'ss'}, {'path': '/f/a.inc', 'section': 'ss_mim'}, {'path': '/f/b.inc'}]
        self.assertEqual(S.sections_map(nominal, corner), {'tt': 'ss', 'tt_mim': 'ss_mim'})
        with self.assertRaises(tb.MeasureError):
            S.sections_map(nominal, corner[:2])
        with self.assertRaises(tb.MeasureError):
            S.sections_map(nominal, [dict(corner[0], path='/f/other.inc')] + corner[1:])
        with self.assertRaises(tb.MeasureError):
            S.sections_map(nominal[:1] * 2, [{'path': '/f/a.inc', 'section': 'ss'}, {'path': '/f/a.inc', 'section': 'ff'}])


class Rows(unittest.TestCase):
    def setUp(self):
        self.facts = F.facts()
        self.point = P.normalize({'state': {'main': 0}}, self.facts, F.defaults)

    def test_a_code_record_becomes_canonical_rows(self):
        rows, unknown = S.rows_of(F.scan_code(0, {'MAIN_CODE': 0}), self.facts, self.point, tool=IDENTITY, run_dir='/runs/x')
        self.assertEqual(unknown, [])
        q = dict(design_id='a' * 64, test='TANK_SCAN', state=self.point['state'])
        whole = R.metrics(rows, **q)
        self.assertEqual((whole['f_res'], whole['rp'], whole['rp_lc'], whole['margin'], whole['gm'], whole['gm_z21'], whole['z21']),
                         (9e9, 320.0, 450.0, 1.92, 0.012, 3.84, 320.0))
        self.assertNotIn('f_eval', whole)
        bank = R.metrics(rows, module='bank', **q)
        self.assertEqual((bank['mod_g'], bank['mod_c'], bank['mod_q']), (5.8e-4, 7.4e-13, 69.5))
        self.assertAlmostEqual(bank['mod_share'], 0.189)
        self.assertNotIn('mod_l', bank)
        tank = R.metrics(rows, module='tank_inductor', **q)
        self.assertEqual(tank['mod_l'], 4.2e-10)
        core = R.metrics(rows, module='core', **q)
        self.assertEqual((core['gm'], core['g_neg'], core[('dev_gm', 'MN1')], core[('dev_id', 'MN1')]), (0.012, 6e-3, 0.0129, 0.00132))
        row = rows[0]
        self.assertEqual((row['backend'], row['tool'], row['tool_version'], row['state_label'], row['run_dir'], row['status']),
                         ('tsl', 'tank-scan-lab', '1.2', 'min', '/runs/x', 'measured'))

    def test_a_scan_at_a_given_frequency_carries_it_as_a_parameter(self):
        point = P.normalize({'state': {'main': 0}, 'f_hz': 9.1e9}, self.facts, F.defaults)
        rows, _ = S.rows_of(dict(F.scan_code(0, {'MAIN_CODE': 0}), f_eval_Hz=9.1e9), self.facts, point)
        self.assertEqual({r['params']['f_eval_hz'] for r in rows}, {9.1e9})
        self.assertFalse([r for r in rows if r['metric'].startswith('dev_') or r['metric'] == 'f_eval'])
        both = rows + S.rows_of(F.scan_code(0, {'MAIN_CODE': 0}), self.facts, self.point)[0]
        q = dict(design_id='a' * 64, test='TANK_SCAN', state=self.point['state'])
        at = R.metrics(both, params={'f_eval_hz': 9.1e9}, **q)
        self.assertEqual((R.metrics(both, params={}, **q)['rp'], at['rp'], at['gm_z21']), (320.0, 320.0, 3.84))

    def test_a_code_without_resonance_is_one_failed_row(self):
        rows, _ = S.rows_of(F.scan_code(0, {}, available=False), self.facts, self.point)
        self.assertEqual([(r['metric'], r['value'], r['status'], r['failure_class']) for r in rows],
                         [('f_res', None, 'failed', 'no_resonance')])


class Scan(unittest.TestCase):
    def setUp(self):
        self.out = Path(tempfile.mkdtemp(prefix='measure-scan-'))
        for target, value in (('vco_studio.measure.points.design_facts', lambda design_dir: F.facts()),
                              ('vco_studio.measure.points.code_defaults', F.defaults),
                              ('vco_studio.measure.scan.code_parameters', parameters),
                              ('vco_studio.measure.scan._site_solver', lambda: ('auto', 'auto')),
                              ('vco_studio.measure.tools.identity', lambda tool: dict(IDENTITY))):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def scan(self, scanner, codes, **kw):
        kw.setdefault('lock', False)
        return S.scan('/nonexistent/design', codes, out_dir=self.out, runner=scanner, roles=F.ROLES, **kw)

    def test_results_are_reused_per_code(self):
        scanner = F.Scanner()
        first = self.scan(scanner, [0, 15])
        self.assertEqual(len(scanner.calls), 1)
        call = scanner.calls[0]
        self.assertEqual((call['netlist'], call['lock_prefix']), ('/nonexistent/design/tb.scs', 'none'))
        self.assertEqual([c['MAIN_CODE'] for c in call['hints']['per_code']], [0, 15])
        self.assertEqual([c['status'] for c in first['codes']], ['measured', 'measured'])
        f = lambda out, main: R.metrics(out['rows'], design_id='a' * 64, test='TANK_SCAN',
                                        state=P.normalize({'state': {'main': main}}, F.facts(), F.defaults)['state'])['f_res']
        self.assertEqual((f(first, 0), f(first, 15)), (7e9, 7e9 + 45e8))
        again = self.scan(scanner, [15])
        self.assertEqual(len(scanner.calls), 1)
        self.assertEqual((again['codes'][0]['cached'], f(again, 15), again['run_dir']), (True, 7e9 + 45e8, None))
        self.assertTrue(all(r['flags'] == 'cached' for r in again['rows']))
        more = self.scan(scanner, [0, 8, 15])
        self.assertEqual(len(scanner.calls), 2)
        self.assertEqual([c['MAIN_CODE'] for c in scanner.calls[1]['hints']['per_code']], [8])      # only the missing code
        self.assertEqual([c['cached'] for c in more['codes']], [True, False, True])
        self.assertEqual(f(more, 8), 7e9 + 24e8)
        # an evaluation frequency or a condition is another result
        self.scan(scanner, [8], f_eval=9.1e9)
        self.assertEqual(scanner.calls[2]['hints']['f_eval'], [9.1e9])
        self.scan(scanner, [8], conditions={'temp_c': 80})
        self.assertEqual(scanner.calls[3]['hints']['conditions']['temp'], 80.0)
        self.assertEqual(len(scanner.calls), 4)

    def test_code_directory_receipt_and_raw_data(self):
        scanner = F.Scanner()
        out = self.scan(scanner, [{'main': 8, 'aux': 2}])
        code = out['codes'][0]
        folder = Path(code['receipt_path']).parent
        self.assertEqual(folder.parent, self.out / 'TANK_SCAN')
        receipt = json.loads((folder / 'receipt.json').read_text())
        self.assertEqual((receipt['status'], receipt['test'], receipt['backend'], receipt['point']['state']['aux']),
                         ('measured', 'TANK_SCAN', 'tsl', 2))
        self.assertEqual(receipt['tool'], {'tool': 'tank-scan-lab', 'version': '1.2', 'entry_sha256': 'e' * 64})
        record = json.loads((folder / 'code.json').read_text())
        self.assertEqual(record['code']['point'], {'raw': 'the full engine record'})     # diagnostics stay with the code
        run = Path(out['run_dir'])
        self.assertTrue((run / 'run1' / 'spectre.log').is_file())
        self.assertFalse((run / 'run1' / 'tsl.raw').exists())
        self.assertFalse((run / 'tank_scan_samples.json.gz').exists())            # megabytes per scan: not kept either
        kept = self.scan(F.Scanner(), [{'main': 9}], keep_raw=True)
        self.assertTrue((Path(kept['run_dir']) / 'run1' / 'tsl.raw').is_file())
        self.assertTrue((Path(kept['run_dir']) / 'tank_scan_samples.json.gz').is_file())
        self.assertEqual(json.loads(Path(out['hints']).read_text())['per_code'], [{'MAIN_CODE': 8}])
        self.assertEqual(json.loads(Path(out['hints']).read_text())['conditions']['params'], {'AUX_CODE': 2, 'VDC': 0.532})
        self.assertEqual(out['rows'][0]['run_dir'], str(run))
        self.assertEqual(out['rows'][0]['receipt_sha256'], code['receipt_sha256'])

    def test_a_crashed_solver_is_retried_once(self):
        scanner = F.Scanner(['crash', 'ok'])
        out = self.scan(scanner, [0, 15])
        self.assertEqual(len(scanner.calls), 2)
        self.assertNotEqual(scanner.calls[0]['out'], scanner.calls[1]['out'])
        self.assertEqual([(c['status'], c['retried']) for c in out['codes']], [('measured', True)] * 2)
        self.assertTrue(all(r['flags'] == 'retried' for r in out['rows']))
        self.assertEqual([a['crashed'] for a in out['codes'][0]['receipt']['attempts']], [True, False])

    def test_two_crashes_fail_and_are_not_kept(self):
        scanner = F.Scanner(['crash', 'crash', 'ok'])
        out = self.scan(scanner, [0])
        self.assertEqual(len(scanner.calls), 2)
        self.assertEqual((out['codes'][0]['status'], out['codes'][0]['failure_class']), ('failed', 'solver_crash'))
        self.assertEqual([(r['metric'], r['status'], r['failure_class'], r['flags']) for r in out['rows']],
                         [('f_res', 'failed', 'solver_crash', 'retried')])
        again = self.scan(scanner, [0])
        self.assertEqual(len(scanner.calls), 3)
        self.assertEqual(again['codes'][0]['status'], 'measured')

    def test_no_resonance_is_a_kept_failure_without_retry(self):
        scanner = F.Scanner(['no_resonance'])
        out = self.scan(scanner, [0])
        self.assertEqual((out['codes'][0]['status'], out['codes'][0]['failure_class'], out['codes'][0]['retried']),
                         ('failed', 'no_resonance', False))
        self.scan(scanner, [0])
        self.assertEqual(len(scanner.calls), 1)

    def test_errors(self):
        with self.assertRaises(tb.MeasureError):
            self.scan(F.Scanner(), [])
        with self.assertRaises(tb.MeasureError):
            self.scan(F.Scanner(), [0, 15], f_eval=[9e9, 9e9, 9e9])
        with self.assertRaises(tb.MeasureError):
            self.scan(F.Scanner(), [{'main': [0, 1]}])
        with self.assertRaises(tb.MeasureError):
            self.scan(F.Scanner(), [0], conditions={'process': 'ss'})


if __name__ == '__main__':
    unittest.main()
