"""What the two entries of the measure layer add for the design flow (T5b): the admission callback of every solver
process (the cell ledger), cancellation, the time limit of a request, the DC power rows of a scan, the sweep window,
the fixture type of a test, where the role of a supply comes from, the versions of the tools a request needs, the
diagnostics of a point and the noise groups.  Fake tools throughout (measure_fakes): no solver, no installation."""
import fixture_env  # noqa: F401
import json
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import measure_fakes as F  # noqa: E402
from vco_studio.kernel.solver_budget import BudgetExhausted, SolverBudget  # noqa: E402
from vco_studio.measure import flow_records, points as P, results as R, scan as S, tb, tools  # noqa: E402

TBGEN = {'tool': 'vco-tb-generator', 'version': '1.5.4', 'commit': 'abc', 'root': '/nonexistent/tbgen'}
TSL = {'tool': 'tank-scan-lab', 'version': '1.3', 'entry_sha256': 'e' * 64, 'root': '/nonexistent/tsl', 'commit': None}


def parameters(project, mains):
    return {int(m): F.defaults(project, m) for m in mains}


class Harness(unittest.TestCase):
    """run_tests and scan on the fictional design of measure_fakes."""

    def setUp(self):
        self.out = Path(tempfile.mkdtemp(prefix='measure-control-'))
        self.tbgen, self.tsl, self.facts = dict(TBGEN), dict(TSL), F.facts()
        fake = types.SimpleNamespace(to_spec=F.to_spec)
        for target, value in (('vco_studio.measure.points.design_facts', lambda design_dir: dict(self.facts)),
                              ('vco_studio.measure.points.code_defaults', F.defaults),
                              ('vco_studio.measure.tb.base_request', lambda *a, **k: F.request()),
                              ('vco_studio.measure.scan.code_parameters', parameters),
                              ('vco_studio.measure.scan._site_solver', lambda: ('auto', 'auto')),
                              ('vco_studio.measure.tools.identity', lambda tool: dict(self.tbgen if tool == 'tbgen' else self.tsl)),
                              ('vco_studio.measure.tools.module', lambda tool, name=None: fake)):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_tests(self, solver, points, test='OSC_PN', **kw):
        kw.setdefault('lock', False)
        kw.setdefault('parallel', 1)
        return tb.run_tests('/nonexistent/design', test, points, out_dir=self.out, runner=solver, **kw)

    def scan(self, scanner, codes, **kw):
        kw.setdefault('lock', False)
        return S.scan('/nonexistent/design', codes, out_dir=self.out, runner=scanner, roles=F.ROLES, **kw)

    def receipts(self):
        return sorted(self.out.rglob('receipt.json'))


# ------------------------------------------------------------------------------------------------- ledger callback
class Admission(Harness):
    def test_the_callback_gets_the_class_and_the_run_directory_of_every_process(self):
        seen = []
        for test, kind in (('OSC_PN', 'hb_pn'), ('OSC_HB', 'hb_pn'), ('OSC_START', 'probe'), ('BANK_AC', 'dc_ac'), ('CM2F_AC', 'dc_ac')):
            self.assertEqual(tb.solver_kind(test), kind)
        self.assertEqual(tb.solver_kind('BIAS_DC'), 'dc_ac')
        solver = F.Solver()
        out = self.run_tests(solver, [{'state': {'main': 0}}, {'state': {'main': 15}}], before_run=lambda kind, cwd: seen.append((kind, cwd)))
        self.assertEqual([kind for kind, _ in seen], ['hb_pn', 'hb_pn'])
        self.assertEqual([cwd for _, cwd in seen], [str(Path(p['run_dir']) / 'attempt1' / 'nominal' / 'run00') for p in out['points']])
        self.assertTrue(all(Path(cwd, 'input.scs').is_file() for _, cwd in seen))
        self.assertEqual(solver.calls[0]['control'], ['before_run'])
        self.assertEqual([p['receipt']['solver_kind'] for p in out['points']], ['hb_pn', 'hb_pn'])
        # a result that is reused starts no process: the callback is not asked
        self.run_tests(solver, [{'state': {'main': 0}}], before_run=lambda kind, cwd: seen.append((kind, cwd)))
        self.assertEqual(len(seen), 2)
        self.run_tests(solver, [{'state': {'main': 0}}], test='OSC_START', before_run=lambda kind, cwd: seen.append((kind, cwd)))
        self.assertEqual(seen[-1][0], 'probe')
        # without the callback the tool is called as before
        self.run_tests(solver, [{'state': {'main': 3}}])
        self.assertEqual(solver.calls[-1]['control'], [])

    def test_a_spent_budget_starts_no_process_and_keeps_nothing(self):
        ledger = SolverBudget(self.out / 'ledger.json', hb_limit=1, total_limit=8)

        def admit(kind, cwd):
            ledger.reserve(kind, cwd, ['measure-entry', kind])
        solver = F.Solver()
        first = self.run_tests(solver, [{'state': {'main': 0}}], before_run=admit)
        self.assertEqual((first['points'][0]['status'], solver.started, ledger.snapshot()['counts']['hb_pn']), ('measured', 1, 1))
        with self.assertRaises(BudgetExhausted):
            self.run_tests(solver, [{'state': {'main': 15}}], before_run=admit)
        self.assertEqual(solver.started, 1)                              # the second process never started
        self.assertEqual(len(self.receipts()), 1)                        # ... and left no result to reuse
        self.assertEqual(ledger.snapshot()['denied'], 1)
        denied = json.loads(next(self.out.rglob('attempt1/nominal/run00/solver-process.json')).read_text())
        self.assertIn(denied['state'], ('reserved', 'denied'))
        # with budget again the same point is measured (nothing of the refused request is taken for a result)
        ledger.hb_limit(4)
        again = self.run_tests(solver, [{'state': {'main': 15}}], before_run=admit)
        self.assertEqual((again['points'][0]['status'], again['points'][0]['cached'], solver.started), ('measured', False, 2))

    def test_the_scan_charges_dc_ac_and_a_refusal_keeps_nothing(self):
        seen = []
        scanner = F.Scanner()
        out = self.scan(scanner, [0, 15], before_run=lambda kind, cwd: seen.append((kind, cwd)))
        self.assertEqual(seen, [('dc_ac', str(Path(out['run_dir']) / 'run1'))])
        self.assertEqual(scanner.calls[0]['control_keys'], ['before_run'])
        self.assertEqual(out['processes'], 2)

        def refuse(kind, cwd):
            raise BudgetExhausted('cell solver budget exhausted (%s)' % kind)
        before = len(self.receipts())
        with self.assertRaises(BudgetExhausted):
            self.scan(scanner, [3, 4], before_run=refuse)
        self.assertEqual((scanner.started, len(self.receipts())), (1, before))
        again = self.scan(scanner, [3, 4])
        self.assertEqual([c['status'] for c in again['codes']], ['measured', 'measured'])
        self.assertEqual(scanner.started, 2)


# ------------------------------------------------------------------------------------------------- cancellation
class Cancel(Harness):
    def test_an_event_that_is_set_starts_nothing(self):
        cancel = threading.Event()
        cancel.set()
        solver = F.Solver()
        out = self.run_tests(solver, [{'state': {'main': 0}}, {'state': {'main': 15}}], cancel_event=cancel)
        self.assertEqual((len(solver.calls), out['cancelled'], out['rows']), (0, True, []))
        self.assertEqual([(p['status'], p['failure_class'], p['cached'], p['receipt']) for p in out['points']],
                         [('cancelled', 'cancelled', False, None)] * 2)
        self.assertEqual(self.receipts(), [])

    def test_a_run_cancelled_on_the_way_is_no_result(self):
        cancel = threading.Event()
        solver = F.Solver(plan=('cancel', 'ok'))
        out = self.run_tests(solver, [{'state': {'main': 0}}, {'state': {'main': 15}}], cancel_event=cancel)
        self.assertEqual([p['status'] for p in out['points']], ['cancelled', 'cancelled'])    # the second did not start
        self.assertEqual((len(solver.calls), out['rows'], self.receipts()), (1, [], []))
        self.assertEqual(solver.calls[0]['control'], ['cancel_event'])
        # afterwards the points are measured like any other: nothing was kept
        later = self.run_tests(solver, [{'state': {'main': 0}}])
        self.assertEqual((later['points'][0]['status'], later['points'][0]['cached'], later['cancelled']), ('measured', False, False))
        # a complete result is returned although the event is set
        done = self.run_tests(solver, [{'state': {'main': 0}}, {'state': {'main': 15}}], cancel_event=cancel)
        self.assertEqual([p['status'] for p in done['points']], ['measured', 'cancelled'])
        self.assertTrue(done['cancelled'] and done['rows'])

    def test_a_crash_is_not_retried_once_cancelled(self):
        cancel = threading.Event()

        class Crashing(F.Solver):
            def __call__(self, *a, **k):
                result = super().__call__(*a, **k)
                cancel.set()
                return result
        solver = Crashing(plan=('crash',))
        out = self.run_tests(solver, [{'state': {'main': 0}}], cancel_event=cancel)
        self.assertEqual((len(solver.calls), out['points'][0]['status']), (1, 'cancelled'))

    def test_an_interrupted_call_stops_the_solvers_of_its_threads(self):
        # the points run in worker threads; a KeyboardInterrupt (Ctrl-C, SIGTERM, a cancel file) reaches the calling
        # thread only: the entry then sets the event its solver runs watch, so they end before the call is left
        import time
        seen = {}

        def spectre_run(spec, test, *, cancel_event=None, **kw):
            seen['event'] = cancel_event
            seen['started'] = True
            cancel_event.wait(20)                               # a solver that runs until it is cancelled
            seen['stopped'] = cancel_event.is_set()
            return {'schema': 'vco-tbgen.run.v1', 'status': 'failed', 'cancelled': True, 'points': [], 'issues': ['cancelled']}
        fake = types.SimpleNamespace(to_spec=F.to_spec, run=spectre_run)
        real_map = tb.concurrent.futures.ThreadPoolExecutor.map

        def interrupted_map(pool, fn, items):
            results = real_map(pool, fn, items)
            while not seen.get('started'):
                time.sleep(0.01)
            raise KeyboardInterrupt('SIGTERM')
        with mock.patch('vco_studio.measure.tools.module', lambda tool, name=None: fake), \
                mock.patch.object(tb.concurrent.futures.ThreadPoolExecutor, 'map', interrupted_map):
            t0 = time.time()
            with self.assertRaises(KeyboardInterrupt):
                tb.run_tests('/nonexistent/design', 'OSC_PN', [{'state': {'main': 0}}], out_dir=self.out, lock=False, parallel=1)
        self.assertTrue(seen['stopped'])
        self.assertLess(time.time() - t0, 10)
        self.assertEqual(self.receipts(), [])
        # an older TB Generator has no cancellable run: it is called as before
        self.tbgen['version'] = '1.5.2'
        plain = {}

        def old_run(spec, test, **kw):
            plain['kw'] = sorted(kw)
            return F.Solver()(spec, test, **kw)
        with mock.patch('vco_studio.measure.tools.module', lambda tool, name=None: types.SimpleNamespace(to_spec=F.to_spec, run=old_run)):
            out = tb.run_tests('/nonexistent/design', 'OSC_PN', [{'state': {'main': 0}}], out_dir=self.out, lock=False, parallel=1)
        self.assertNotIn('cancel_event', plain['kw'])
        self.assertEqual(out['points'][0]['status'], 'measured')

    def test_the_scan(self):
        cancel = threading.Event()
        scanner = F.Scanner(plan=('ok', 'stop', 'ok'))
        self.scan(scanner, [0])
        out = self.scan(scanner, [0, 8, 15], cancel_event=cancel)
        self.assertEqual([(c['status'], c['cached']) for c in out['codes']], [('measured', True), ('cancelled', False), ('cancelled', False)])
        self.assertTrue(out['cancelled'])
        self.assertEqual({r['state']['main'] for r in out['rows']}, {0})
        self.assertEqual(len(self.receipts()), 1)
        self.assertEqual(scanner.calls[1]['control_keys'], ['stop_event'])
        with self.assertRaisesRegex(flow_records.RecordError, 'cancelled'):
            flow_records.scan_records(out, '/nonexistent/design')
        # set before the call: Tank Scan Lab is not started at all
        calls = len(scanner.calls)
        out = self.scan(scanner, [8], cancel_event=cancel)
        self.assertEqual((len(scanner.calls), out['codes'][0]['status']), (calls, 'cancelled'))
        cancel.clear()
        out = self.scan(scanner, [8, 15], cancel_event=cancel)
        self.assertEqual([c['status'] for c in out['codes']], ['measured', 'measured'])


# ------------------------------------------------------------------------------------------------- time limit
class TimeLimit(Harness):
    def test_the_limit_goes_into_the_request(self):
        solver = F.Solver()
        out = self.run_tests(solver, [{'state': {'main': 0}}], timeout_s=412.5)
        self.assertEqual(solver.calls[0]['request']['runtime'], {'timeout_seconds': 413})
        self.assertEqual(json.loads((Path(out['points'][0]['run_dir']) / 'request.json').read_text())['runtime']['timeout_seconds'], 413)
        self.assertEqual(out['points'][0]['receipt']['timeout_s'], 412.5)
        # a lock prefix queues inside the limit of the tool: its wait is added
        self.run_tests(solver, [{'state': {'main': 1}}], timeout_s=300, lock=['lock', 'run', '--'])
        self.assertEqual(solver.calls[1]['request']['runtime']['timeout_seconds'], 300 + tb.LOCK_WAIT_S)
        # without a limit the request states none (the site file of the TB Generator decides)
        self.run_tests(solver, [{'state': {'main': 2}}])
        self.assertNotIn('runtime', solver.calls[2]['request'])
        # the limit is not part of the identity of a result
        again = self.run_tests(solver, [{'state': {'main': 0}}], timeout_s=30)
        self.assertTrue(again['points'][0]['cached'])
        for bad in (0, -1, True, 'x'):
            with self.assertRaises(tb.MeasureError):
                self.run_tests(solver, [{'state': {'main': 0}}], timeout_s=bad)

    def test_the_scan_has_the_same_limit(self):
        scanner = F.Scanner(plan=('ok', 'ok', 'timeout'))
        self.scan(scanner, [0], timeout_s=300)
        self.assertEqual(scanner.calls[0]['control'], {'timeout': 300.0})
        self.scan(scanner, [1], timeout_s=300, lock=['lock', 'run', '--'])
        self.assertEqual(scanner.calls[1]['control'], {'timeout': 300.0 + tb.LOCK_WAIT_S})
        out = self.scan(scanner, [2], timeout_s=1)
        self.assertEqual((out['codes'][0]['status'], out['codes'][0]['failure_class']), ('failed', 'timeout'))
        calls = len(scanner.calls)
        self.scan(scanner, [2], timeout_s=1)                        # a timeout is not a result: asked again
        self.assertEqual(len(scanner.calls), calls + 1)
        with self.assertRaises(tb.MeasureError):
            self.scan(scanner, [0], timeout_s=0)


# ------------------------------------------------------------------------------------------------- DC power of a scan
class DcPower(Harness):
    def test_rows_by_supply_and_the_power_of_the_design_rule(self):
        scanner = F.Scanner()
        out = self.scan(scanner, [0, 5])
        self.assertEqual(scanner.calls[0]['hints']['dc_sources'], 'auto')
        for code in (0, 5):
            state = P.normalize({'state': {'main': code}}, self.facts, F.defaults)['state']
            got = R.metrics(out['rows'], design_id='a' * 64, test='TANK_SCAN', state=state)
            values = F.dc_source_values(code)
            bits = sum(values['V_main_%d' % k]['p_W'] for k in range(4))
            aux = sum(values['V_aux_%d' % k]['p_W'] for k in range(4))
            self.assertAlmostEqual(got[('supply_power', 'VDD')], values['VDD_SRC']['p_W'], places=15)
            self.assertAlmostEqual(got[('supply_power', 'VDDB')], 4e-5, places=15)
            self.assertAlmostEqual(got[('supply_power', 'REG_main')], bits, places=18)
            self.assertAlmostEqual(got[('supply_current', 'VDD')], 2.5e-3 + 1e-5 * code, places=15)       # positive into the design
            # core supply + bias source + register bit sources; not the array logic supply, not the unrelated source
            self.assertAlmostEqual(got['power_dc'], values['VDD_SRC']['p_W'] + values['VBIAS_SRC']['p_W'] + bits + aux, places=15)
            self.assertNotIn(('supply_power', 'V_probe'), got)
        entry = out['codes'][0]
        self.assertEqual(entry['dc']['roles_source'], 'request rule')
        self.assertEqual(entry['dc']['unmapped'], ['V_probe'])
        self.assertEqual(entry['dc']['missing'], [])
        self.assertAlmostEqual(flow_records.dc_power_mw(entry), 1e3 * R.metrics(
            out['rows'], design_id='a' * 64, test='TANK_SCAN', state=entry['point']['state'])['power_dc'], places=12)
        self.assertEqual(out['supply_roles'], {'VDD': 'core', 'VDDB': 'array_logic', 'VDC': 'bias', 'REG_main': 'register_bit',
                                               'REG_aux': 'register_bit'})
        self.assertEqual(out['fixtures'], {'TANK_SCAN': {'type': 'dut'}})

    def test_the_roles_of_the_design_decide(self):
        # the design states that its VDDB feeds the core as well: it counts
        self.facts['supply_roles'] = {'VDD': 'core', 'VDDB': 'core', 'VDC': 'bias', 'REG_main': 'register_bit', 'REG_aux': 'register_bit'}
        out = self.scan(F.Scanner(), [0])
        got = R.metrics(out['rows'], design_id='a' * 64, test='TANK_SCAN', state=out['codes'][0]['point']['state'])
        values = F.dc_source_values(0)
        aux = sum(values['V_aux_%d' % k]['p_W'] for k in range(4))
        self.assertAlmostEqual(got['power_dc'], 2.5e-3 + 4e-5 + values['VBIAS_SRC']['p_W'] + aux, places=15)
        self.assertEqual(out['codes'][0]['dc']['roles_source'], 'packaged')

    def test_a_source_of_the_rule_without_a_value_gives_no_total(self):
        class Partial(F.Scanner):
            def __call__(self, *a, **k):
                result = super().__call__(*a, **k)
                for code in result['codes']:
                    code['dc_sources'].pop('VBIAS_SRC')
                return result
        out = self.scan(Partial(), [0])
        metrics = {r['metric'] for r in out['rows']}
        self.assertIn('supply_power', metrics)
        self.assertNotIn('power_dc', metrics)
        self.assertEqual(out['codes'][0]['dc']['missing'], ['VDC'])
        self.assertIsNone(flow_records.dc_power_mw(out['codes'][0]))

    def test_an_older_tank_scan_lab_is_not_asked_and_gives_no_dc_rows(self):
        self.tsl['version'] = '1.2'
        scanner = F.Scanner()
        out = self.scan(scanner, [0])
        self.assertNotIn('dc_sources', scanner.calls[0]['hints'])
        self.assertFalse({'power_dc', 'supply_power'} & {r['metric'] for r in out['rows']})
        self.assertIsNone(out['codes'][0]['dc'])
        self.assertEqual(scanner.calls[0]['control_keys'], [])
        # ... its stop event works; the time limit and the admission callback need 1.3
        self.scan(scanner, [1], cancel_event=threading.Event())
        with self.assertRaisesRegex(tb.MeasureError, r'Tank Scan Lab 1\.2 .* too old .* 1\.3'):
            self.scan(scanner, [2], timeout_s=60)
        with self.assertRaisesRegex(tb.MeasureError, 'admission callback'):
            self.scan(scanner, [2], before_run=lambda kind, cwd: None)

    def test_no_dc_rows_for_a_scan_at_a_given_frequency(self):
        out = self.scan(F.Scanner(), [0], f_eval=9.1e9)
        self.assertFalse({'power_dc', 'supply_power'} & {r['metric'] for r in out['rows']})


# ------------------------------------------------------------------------------------------------- sweep window
class Window(Harness):
    def test_the_window_of_a_frequency_hint(self):
        got = S.window(9e9)
        self.assertEqual((got['start'], got['stop'], got['points']), (1.5e9, 5.4e10, 94))      # f/1.5/4 .. f*1.5*4, 60 per decade
        self.assertEqual(S.sweep_options({}, None, None), None)
        self.assertEqual(S.sweep_options({'f_guess_hz': 9e9}), S.window(9e9))
        self.assertEqual(S.sweep_options({'f_guess_hz': 9e9}, 2e10), S.window(2e10))
        self.assertEqual(S.sweep_options({'f_guess_hz': 9e9}, None, {'points': 301, 'f_ref': 1e7}),
                         dict(S.window(9e9), points=301, f_ref=1e7))
        for bad in (0, -1e9, float('inf')):
            with self.assertRaises(tb.MeasureError):
                S.window(bad)

    def test_the_hint_of_the_caller_and_the_guess_of_the_testbench(self):
        scanner = F.Scanner()
        self.scan(scanner, [0])
        self.assertNotIn('frequency', scanner.calls[0]['hints'])          # the fictional testbench states no guess
        self.scan(scanner, [0], f_hint=1.2e10)
        self.assertEqual(scanner.calls[1]['hints']['frequency'], S.window(1.2e10))
        self.assertEqual(len(scanner.calls), 2)                           # another window is another result
        self.facts['f_guess_hz'] = 9e9
        self.scan(scanner, [0])
        self.assertEqual(scanner.calls[2]['hints']['frequency'], S.window(9e9))
        self.scan(scanner, [0], frequency={'points': 121})
        self.assertEqual(scanner.calls[3]['hints']['frequency'], dict(S.window(9e9), points=121))

    def test_the_guess_is_read_from_the_testbench(self):
        self.assertEqual(P.tb_frequency_guess('hb (OUTP OUTN) hb oscic=lin fundfreqs=[9G] maxharms=[7]'), 9e9)
        self.assertEqual(P.tb_frequency_guess('hb hb fundfreqs=[11.25G]'), 1.125e10)
        self.assertEqual(P.tb_frequency_guess('hb hb fundfreqs=[8600000000.0]'), 8.6e9)
        self.assertIsNone(P.tb_frequency_guess('dcOp dc'))


# ------------------------------------------------------------------------------------------------- fixtures, supplies, versions
class Fixtures(Harness):
    def test_three_fixture_types(self):
        self.assertEqual(R.fixture_of('OSC_PN'), {'type': 'dut'})
        self.assertEqual(R.fixture_of('TANK_SCAN'), {'type': 'dut'})
        self.assertEqual(R.fixture_of('BIAS_DC'), {'type': 'aux'})
        self.assertEqual(R.fixture_of('BANK_AC'), {'type': 'component', 'slots': ['bank']})
        self.assertEqual(R.fixture_of('BANK_AC_AUX'), {'type': 'component', 'slots': ['aux_bank']})
        self.assertEqual(R.FIXTURE_TYPES, ('dut', 'component', 'aux'))
        rows = [R.row(design_id='a' * 64, test=test, metric=metric, value=1.0)
                for test, metric in (('BIAS_DC', 'bias_iref'), ('TANK_SCAN', 'f_res'), ('OSC_HB', 'f0'))]
        path = self.out / 'table.csv'
        manifest = R.write(path, rows)
        self.assertEqual(manifest['fixtures'], {'BIAS_DC': {'type': 'aux'}, 'OSC_HB': {'type': 'dut'}, 'TANK_SCAN': {'type': 'dut'}})


class Supplies(Harness):
    def test_the_roles_come_from_the_packaged_design(self):
        folder = self.out / 'design'
        folder.mkdir()
        self.assertIsNone(P.packaged_supply_roles(folder))                       # no packaged.json
        (folder / 'packaged.json').write_text(json.dumps({'schema': 'x', 'modules': []}))
        self.assertIsNone(P.packaged_supply_roles(folder))                       # generated before the section existed
        stated = {'VDD': 'core', 'VDDB': 'array_logic', 'VDC': 'bias', 'REG_main': 'register_bit', 'REG_aux': 'register_bit'}
        (folder / 'packaged.json').write_text(json.dumps({'electrical': {'supplies': stated}}))
        self.assertEqual(P.packaged_supply_roles(folder), stated)

    def test_the_request_is_the_fallback_and_keeps_its_form(self):
        spec = F.to_spec(F.request())
        own = {'VDD': 'core', 'VDDB': 'array_logic', 'VDC': 'bias', 'REG_main': 'register_bit', 'REG_aux': 'register_bit'}
        self.assertEqual(tb.supply_roles(spec), own)                             # the function other parts call
        self.assertEqual(tb.design_supply_roles(spec, {}), (own, 'request'))
        self.assertEqual(tb.design_supply_roles(spec, {'supply_roles': None}), (own, 'request'))
        stated = dict(own, VDDB='core')
        stated.pop('REG_aux')                                                    # a source the design does not list
        self.assertEqual(tb.design_supply_roles(spec, {'supply_roles': stated}), (dict(own, VDDB='core'), 'packaged'))
        self.assertEqual(P.fixture_supply_roles(F.facts()), own)
        self.assertEqual(P.supply_roles(F.facts()), (own, 'request rule'))
        self.assertEqual(P.supply_roles(dict(F.facts(), supply_roles=stated)), (dict(own, VDDB='core'), 'packaged'))

    def test_power_follows_the_roles_of_the_design(self):
        solver = F.Solver()
        first = self.run_tests(solver, [{'state': {'main': 0}}])
        point = first['points'][0]
        self.assertEqual(point['receipt']['meta']['supply_roles_source'], 'request')
        power = lambda out: next(r['value'] for r in out['rows'] if r['metric'] == 'power')
        self.assertAlmostEqual(power(first), 2.5e-3 + 3e-8 + 1e-6 + 8e-6, places=12)
        self.facts['supply_roles'] = {'VDD': 'core', 'VDDB': 'core', 'VDC': 'bias', 'REG_main': 'register_bit', 'REG_aux': 'register_bit'}
        second = self.run_tests(solver, [{'state': {'main': 1}}])
        self.assertEqual(second['points'][0]['receipt']['meta']['supply_roles_source'], 'packaged')
        self.assertAlmostEqual(power(second), 2.5e-3 + 1e-4 + 3e-8 + 1e-6 + 8e-6, places=12)
        self.assertEqual(second['supply_roles']['VDDB'], 'core')


class Versions(Harness):
    def test_version_arithmetic(self):
        self.assertEqual(tools.version_tuple('1.5.4'), (1, 5, 4))
        self.assertEqual(tools.version_tuple('1.3'), (1, 3))
        self.assertEqual(tools.version_tuple('2.0.0rc1'), (2, 0, 0))
        self.assertTrue(tools.at_least('1.5.2', '1.5.2') and tools.at_least('1.10', '1.9.9') and tools.at_least('1.3', '1.3.0'))
        self.assertFalse(tools.at_least('1.5.1', '1.5.2') or tools.at_least('1.2', '1.3') or tools.at_least(None, '1.0'))
        with self.assertRaisesRegex(tools.ToolTooOld, r'VCO TB Generator 1\.5\.1 at /x is too old for the thing: version 1\.5\.2'):
            tools.require('tbgen', '1.5.2', 'the thing', found={'version': '1.5.1', 'root': '/x'})

    def test_power_and_fom_need_the_source_outputs(self):
        solver = F.Solver()
        self.tbgen['version'] = '1.5.1'
        for test in ('OSC_PN', 'OSC_HB'):
            with self.assertRaisesRegex(tb.MeasureError, r'1\.5\.1 .* too old for power and fom of %s .* 1\.5\.2' % test):
                self.run_tests(solver, [{'state': {'main': 0}}], test=test)
        self.assertEqual(len(solver.calls), 0)
        self.run_tests(solver, [{'f_hz': 9e9}], test='BANK_AC')            # a test without power is not held to it
        self.tbgen['version'] = '1.5.2'
        self.run_tests(solver, [{'state': {'main': 0}}])
        self.assertEqual(len(solver.calls), 2)

    def test_callback_and_cancellation_need_the_cancellable_run(self):
        solver = F.Solver()
        self.tbgen['version'] = '1.5.3'
        with self.assertRaisesRegex(tb.MeasureError, r'admission callback and the cancellation .* 1\.5\.4'):
            self.run_tests(solver, [{'state': {'main': 0}}], before_run=lambda kind, cwd: None)
        with self.assertRaisesRegex(tb.MeasureError, r'1\.5\.4'):
            self.run_tests(solver, [{'state': {'main': 0}}], cancel_event=threading.Event())
        self.run_tests(solver, [{'state': {'main': 0}}], timeout_s=60)     # the time limit is a field of the request
        self.assertEqual(len(solver.calls), 1)


# ------------------------------------------------------------------------------------------------- diagnostics
class Diagnostics(Harness):
    def test_warnings_codes_and_balance_of_a_point(self):
        out = self.run_tests(F.Solver(), [{'state': {'main': 0}}])
        diag = out['points'][0]['diagnostics']
        self.assertEqual(len(diag), 1)
        self.assertEqual(diag[0]['warnings'], [tb.MODEL_WARNING, tb.STEADY_WARNING, 'HB_STEADY_STATE_NOT_DETECTED'])
        self.assertEqual(diag[0]['log_codes'], {'CMI-2375': 2, 'SPCRTRF-15310': 1, 'SPECTRE-16707': 3})
        vp, vn = complex(0.5, 0.0), complex(-0.48, 0.02)
        balance = diag[0]['balance_1f']
        self.assertAlmostEqual(balance['v1_pos'], 0.5)
        self.assertAlmostEqual(balance['v1_neg'], abs(vn))
        self.assertAlmostEqual(balance['cm1_v'], abs(vp + vn) / 2)
        self.assertAlmostEqual(balance['imbalance_pct'], 200 * (0.5 - abs(vn)) / (0.5 + abs(vn)))
        # nothing of it is a row
        self.assertFalse({'balance', 'cm1'} & {r['metric'] for r in out['rows']})
        # a result of an older TB Generator has neither codes nor samples: an empty diagnosis, no error
        self.assertEqual(tb.diagnostics({'point_id': 3}), {'point_id': 3, 'warnings': []})

    def test_noise_groups_and_classes_follow_the_rule_of_the_kernel(self):
        from vco_studio.kernel import noise
        table = F.noise_table()
        summary = tb.noise_summary(table)
        self.assertEqual(summary['offset_hz'], 1e6)
        self.assertEqual([g['group'] for g in summary['groups']],
                         ['core(MN1)', 'core(MN2)', 'tail(MB)', 'tank_loss(L1)', 'bank(ICT)', 'resistor(RREJ)'])
        self.assertEqual(summary['classes']['core'], {'share': 0.7, 'flicker_share': 0.25})
        self.assertEqual(summary['classes']['tail'], {'share': 0.2, 'flicker_share': 0.75})
        self.assertEqual(sorted(summary['classes']), ['bank', 'core', 'resistor', 'tail', 'tank_loss'])
        self.assertEqual(summary['top_instances'][0], {'instance': 'DUT.MN1', 'share': 0.4, 'flicker_share': 0.25})
        # the same numbers as noise.contributors reads from the PSF file of the same run
        psf = self.out / 'pm.psf'
        lines = ['HEADER', 'TYPE', '"mos" STRUCT(', '"fn" FLOAT DOUBLE', '"total" FLOAT DOUBLE', ')', 'SWEEP', '"relative frequency" "sweep"',
                 'TRACE'] + ['"%s" "mos"' % row[0] for row in table['rows']] + ['VALUE', '"relative frequency" 1e6']
        for name, total, flicker in table['rows']:
            lines += ['"%s" (' % name, repr(flicker), repr(total), ')']
        psf.write_text('\n'.join(lines + ['END']) + '\n')
        reference = noise.contributors(psf, 1e6, top=tb.NOISE_TOP)
        self.assertEqual(summary['classes'], reference['classes'])
        self.assertEqual(summary['groups'], reference['groups'])
        self.assertEqual(summary['top_instances'], reference['top_instances'])
        # the attachment of the row holds the table and the summary
        out = self.run_tests(F.Solver(), [{'state': {'main': 0}}])
        row = next(r for r in out['rows'] if r['metric'] == 'noise_contrib')
        stored = json.loads(Path(row['attachment']).read_text())
        self.assertEqual((stored['rows'], stored['classes'], stored['instances']), (table['rows'], summary['classes'], table['instances']))
        # a table without the rows (TB Generator before 1.5.4) has no summary
        self.assertIsNone(tb.noise_summary({'offset_hz': 1e6, 'instances': table['instances']}))
        self.assertIsNone(tb.noise_summary({'rows': [['MN1', 'id', 0.4]]}))

    def test_the_code_record_of_a_scan_keeps_the_engine_record(self):
        out = self.scan(F.Scanner(), [0])
        entry = out['codes'][0]
        self.assertEqual(entry['record']['point'], {'raw': 'the full engine record'})
        self.assertEqual(entry['record']['bracket_rel'], 1e-6)
        self.assertEqual(json.loads((Path(entry['receipt_path']).parent / 'code.json').read_text())['code']['modes'], [])


# ------------------------------------------------------------------------------------------------- settlement
class Settlement(Harness):
    """after_run: how every started solver process ended, and what the flow writes into the cell ledger with it."""

    def test_every_started_process_is_reported_once(self):
        seen, ended = [], []
        solver = F.Solver()
        out = self.run_tests(solver, [{'state': {'main': 0}}, {'state': {'main': 15}}],
                             before_run=lambda kind, cwd: seen.append((kind, cwd)),
                             after_run=lambda kind, cwd, record: ended.append((kind, cwd, record)))
        self.assertEqual([(kind, cwd) for kind, cwd, _ in ended], seen)
        self.assertEqual(len(ended), 2)
        for _kind, cwd, record in ended:
            self.assertEqual(sorted(record), ['elapsed_s', 'exit_code', 'pid', 'start_epoch', 'state', 'stop_reason'])
            self.assertEqual((record['state'], record['exit_code'], record['stop_reason']), ('finished', 0, None))
            self.assertGreaterEqual(record['elapsed_s'], 0.0)
        self.assertEqual([p['status'] for p in out['points']], ['measured', 'measured'])
        # a result that is reused starts no process: nothing is reported
        self.run_tests(solver, [{'state': {'main': 0}}], after_run=lambda *a: ended.append(a))
        self.assertEqual(len(ended), 2)
        # the callback alone (no admission) still learns of the process, and the tool is asked for the hook
        self.run_tests(solver, [{'state': {'main': 3}}], after_run=lambda *a: ended.append(a))
        self.assertEqual((len(ended), solver.calls[-1]['control']), (3, ['before_run']))

    def test_the_record_is_what_the_tool_left_of_the_process(self):
        folder = self.out / 'run00'
        folder.mkdir()
        (folder / 'command.json').write_text(json.dumps({'cwd': str(folder), 'start': 100.0, 'returncode': 0, 'elapsed_seconds': 12.5}))
        self.assertEqual(tb.process_record(folder), {'state': 'finished', 'exit_code': 0, 'stop_reason': None, 'start_epoch': 100.0,
                                                     'elapsed_s': 12.5, 'pid': None})
        (folder / 'command.json').write_text(json.dumps({'start': 100.0, 'returncode': None, 'timeout': True, 'elapsed_seconds': 3.0, 'pid': 77}))
        self.assertEqual(tb.process_record(folder), {'state': 'finished', 'exit_code': None, 'stop_reason': 'timeout', 'start_epoch': 100.0,
                                                     'elapsed_s': 3.0, 'pid': 77})
        (folder / 'command.json').write_text(json.dumps({'start': 100.0, 'returncode': None, 'cancelled': True, 'elapsed_seconds': 1.0}))
        self.assertEqual(tb.process_record(folder)['stop_reason'], 'cancelled')
        (folder / 'command.json').write_text(json.dumps({'start': 100.0, 'returncode': 139, 'elapsed_seconds': 2.0}))
        self.assertEqual((tb.process_record(folder)['exit_code'], tb.process_record(folder)['state']), (139, 'finished'))
        # no record of the tool: the process was cut off with the call
        (folder / 'command.json').unlink()
        cut = tb.process_record(folder, admitted=50.0)
        self.assertEqual((cut['state'], cut['exit_code'], cut['stop_reason'], cut['start_epoch']), ('failed', None, 'interrupted', 50.0))

    def test_a_crash_and_its_retry_are_two_processes(self):
        ended = []
        out = self.run_tests(F.Solver(['crash', 'ok']), [{'state': {'main': 0}}], after_run=lambda kind, cwd, record: ended.append((cwd, record)))
        self.assertEqual(out['points'][0]['retried'], True)
        self.assertEqual([Path(cwd).parts[-3] for cwd, _ in ended], ['attempt1', 'attempt2'])
        self.assertEqual([record['exit_code'] for _, record in ended], [139, 0])

    def test_a_refused_process_is_not_reported_and_a_failing_callback_changes_nothing(self):
        ended, said = [], []

        def refuse(kind, cwd):
            raise BudgetExhausted('cell solver budget exhausted (%s)' % kind)
        with self.assertRaises(BudgetExhausted):
            self.run_tests(F.Solver(), [{'state': {'main': 0}}], before_run=refuse, after_run=lambda *a: ended.append(a))
        self.assertEqual(ended, [])

        def broken(kind, cwd, record):
            raise RuntimeError('ledger unreadable')
        out = self.run_tests(F.Solver(), [{'state': {'main': 0}}], after_run=broken, log=said.append)
        self.assertEqual(out['points'][0]['status'], 'measured')
        self.assertTrue(any('after_run failed' in line and 'ledger unreadable' in line for line in said), said)

    def test_an_interrupted_call_reports_the_process_as_cut_off(self):
        ended = []

        class Interrupted(F.Solver):
            def __call__(self, spec, test, **kw):
                folder = Path(kw['output']) / 'nominal' / 'run00'
                folder.mkdir(parents=True)
                kw['before_run'](str(folder))
                raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.run_tests(Interrupted(), [{'state': {'main': 0}}], after_run=lambda kind, cwd, record: ended.append(record))
        self.assertEqual([(r['state'], r['stop_reason'], r['exit_code']) for r in ended], [('failed', 'interrupted', None)])
        self.assertEqual(self.receipts(), [])

    def test_the_scan_reports_its_processes(self):
        ended = []
        scanner = F.Scanner()
        out = self.scan(scanner, [0, 15], after_run=lambda kind, cwd, record: ended.append((kind, cwd, record)))
        self.assertEqual([(kind, cwd) for kind, cwd, _ in ended], [('dc_ac', str(Path(out['run_dir']) / 'run1'))])
        record = ended[0][2]
        self.assertEqual((record['state'], record['exit_code'], record['ok'], record['stop_reason'], record['pid']),
                         ('finished', 0, True, None, None))
        self.assertEqual(scanner.calls[0]['control_keys'], ['before_run'])
        # the time the tool measured for the process (its manifest) is the elapsed time
        folder = self.out / 'run1'
        folder.mkdir()
        (folder / 'spectre.log').write_text(F.GOOD_LOG)
        self.assertEqual(S.process_record(str(folder), 10.0, 99.0, seconds=4.25)['elapsed_s'], 4.25)
        self.assertEqual(S.process_record(str(folder), 10.0, 14.0)['elapsed_s'], 4.0)
        # a run that timed out: the process has no exit status, the reason says why
        ended.clear()
        out = self.scan(F.Scanner(['timeout']), [3], timeout_s=1, after_run=lambda kind, cwd, record: ended.append(record))
        self.assertEqual(out['codes'][0]['failure_class'], 'timeout')
        self.assertEqual([(r['state'], r['exit_code'], r['stop_reason']) for r in ended], [('finished', 0, None)])   # the fake wrote a clean log
        (folder / 'spectre.log').write_text('ERROR\n')
        self.assertEqual(S.process_record(str(folder), 0.0, 1.0, result={'timed_out': True}, last=True)['stop_reason'], 'timeout')
        self.assertEqual(S.process_record(str(folder), 0.0, 1.0, result={'stopped': True}, last=True)['stop_reason'], 'cancelled')
        cut = S.process_record(str(folder), 0.0, 1.0, interrupted=True)
        self.assertEqual((cut['state'], cut['stop_reason'], cut['exit_code'], cut['ok']), ('failed', 'interrupted', None, False))
        # a cached scan starts nothing
        ended.clear()
        self.scan(scanner, [0, 15], after_run=lambda kind, cwd, record: ended.append(record))
        self.assertEqual(ended, [])

    def test_the_flow_settles_the_ledger_like_the_bounded_runner(self):
        from vco_studio.autodesign import autosize as A
        from vco_studio.kernel import solver_budget as SB
        ledger = SolverBudget(self.out / 'ledger.json', hb_limit=4, total_limit=8)
        with SB.scope(ledger):
            hooks = A._entry_hooks()
        self.assertEqual(sorted(hooks), ['after_run', 'before_run'])
        out = self.run_tests(F.Solver(), [{'state': {'main': 0}}], **hooks)
        cwd = Path(out['points'][0]['run_dir']) / 'attempt1' / 'nominal' / 'run00'
        receipt = json.loads((cwd / 'solver-process.json').read_text())
        # the receipt of the run directory: reserved before the start, terminal after it (METHODS, Cell solver accounting)
        self.assertEqual((receipt['schema'], receipt['kind'], receipt['state'], receipt['exit_code'], receipt['stop_reason']),
                         ('vco.solver.process.v1', 'hb_pn', 'finished', 0, None))
        for key in ('pid', 'exit_code', 'start_epoch', 'elapsed_s', 'reserved_epoch', 'reservation', 'ledger', 'cwd', 'argv'):
            self.assertIn(key, receipt)                                # the keys run_bounded leaves
        entry = json.loads((self.out / 'ledger.json').read_text())['reservations'][receipt['reservation'] - 1]
        self.assertEqual(entry, receipt)                               # the ledger entry is settled with the same record
        self.assertEqual(ledger.snapshot()['counts']['hb_pn'], 1)      # settling charges nothing more
        # the scan: both receipts are terminal as well
        self.scan(F.Scanner(), [0], **hooks)
        states = [json.loads(p.read_text())['state'] for p in sorted(self.out.rglob('solver-process.json'))]
        self.assertEqual(states, ['finished', 'finished'])
        self.assertEqual([r['state'] for r in json.loads((self.out / 'ledger.json').read_text())['reservations']], ['finished', 'finished'])
        # a refused process keeps its denied receipt, and nothing is settled for it
        ledger2 = SolverBudget(self.out / 'ledger2.json', hb_limit=0, total_limit=8)
        with SB.scope(ledger2):
            hooks2 = A._entry_hooks()
        with self.assertRaises(BudgetExhausted):
            self.run_tests(F.Solver(), [{'state': {'main': 15}}], **hooks2)
        denied = [json.loads(p.read_text()) for p in sorted(self.out.rglob('solver-process.json'))]
        self.assertEqual(sorted(d['state'] for d in denied), ['denied', 'finished', 'finished'])
        # an interrupted call: the reservation ends as failed / interrupted
        ledger3 = SolverBudget(self.out / 'ledger3.json', hb_limit=4, total_limit=8)
        with SB.scope(ledger3):
            hooks3 = A._entry_hooks()

        class Interrupted(F.Solver):
            def __call__(self, spec, test, **kw):
                folder = Path(kw['output']) / 'nominal' / 'run00'
                folder.mkdir(parents=True)
                kw['before_run'](str(folder))
                raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.run_tests(Interrupted(), [{'state': {'main': 7}}], **hooks3)
        cut = json.loads((self.out / 'ledger3.json').read_text())['reservations'][0]
        self.assertEqual((cut['state'], cut['stop_reason'], cut['exit_code']), ('failed', 'interrupted', None))
        self.assertIn('error', cut)


if __name__ == '__main__':
    unittest.main()
