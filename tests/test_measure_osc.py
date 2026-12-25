"""Flow option measure_entry, names `osc` and `pvt` (T5b-2b): autosize.Executor.measure / prefetch / the start-up probe
through measure.tb.run_tests (OSC_PN, OSC_HB, OSC_START), and a PVT point as a condition point of its design.

The real entry runs (plan, keys, cache, ledger callbacks, rows) on real generated directories of a bundled structure;
only the TB Generator is replaced: its request builder, and its Spectre back end by one that reads the numbers of a
fictional circuit (measure_fakes.OscBackend).  The earlier path is the real Executor code with the `launch simulate`
child replaced by one that reads the same numbers (measure_fakes.simulate_result).  With the same numbers both paths
must give the flow the same record."""
import fixture_env  # noqa: F401 - test bindings, no user site
import copy
import csv
import json
import os
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import measure_fakes as F  # noqa: E402
from vco_studio import autosize as A, pvtdesign as PV  # noqa: E402
from vco_studio.catalog import default_project  # noqa: E402
from vco_studio.common import read_json  # noqa: E402
from vco_studio.kernel.solver_budget import BudgetExhausted  # noqa: E402
from vco_studio.measure import compat as MC, points as P, tb as MT  # noqa: E402

TBGEN = {'tool': 'vco-tb-generator', 'version': '1.5.8', 'commit': 'abc', 'root': '/nonexistent/tbgen'}
TSL = {'tool': 'tank-scan-lab', 'version': '1.3', 'entry_sha256': 'e' * 64, 'root': '/nonexistent/tsl', 'commit': None}
FLOW_KEYS = ('status', 'error', 'failure_class', 'registers', 'warnings', 'graph_hash', 'physical_identity', 'conditions',
             'balance_1f', 'noise_contributors_1m', 'qualification', 'guess_failure')

# these tests cover the earlier measurement code (measure_entry: none)
def setUpModule():
    from vco_studio.autodesign import flowopts
    flowopts.MEASURE_DEFAULT = ()


def tearDownModule():
    from vco_studio.autodesign import flowopts
    flowopts.MEASURE_DEFAULT = flowopts.MEASURE_NAMES



class Harness(unittest.TestCase):
    """Executors on generated directories of hegazi/tail (a main and an aux register, a bias voltage)."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='measure-osc-'))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.plan = {}                 # main code -> what the successive solver runs at that code do (measure_fakes.LOGS)
        self.seen = {}
        self.backend = F.OscBackend(behave=lambda test, variables, request, n: self.what(variables))
        self.old_runs = []
        fake = types.SimpleNamespace(to_spec=F.to_spec, run=self.backend)
        for target, value in (('vco_studio.measure.tb.base_request', lambda design_dir, workspace, **k: F.request_of(P.design_facts(design_dir))),
                              ('vco_studio.measure.tools.identity', lambda tool: dict(TBGEN if tool == 'tbgen' else TSL)),
                              ('vco_studio.measure.tools.module', lambda tool, name=None: fake)):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(A.Executor, '_solve', lambda ex, project, dest, cancel=None: self.solve_old(ex, project, dest))
        patcher.start()
        self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, {'VCO_SIM_PARALLEL': '3'})
        env.start()
        self.addCleanup(env.stop)
        self.project = default_project('hegazi', 'tail')
        self.project['simulation'] = dict(self.project.get('simulation') or {}, harmonics=7, tstab_ns=60)
        self.n = 0

    def what(self, variables):
        main = int(variables.get('MAIN_CODE', 0))
        k = self.seen[main] = self.seen.get(main, 0) + 1
        steps = self.plan.get(main) or ['ok']
        return steps[min(k, len(steps)) - 1]

    def solve_old(self, ex, project, dest):
        """The `launch simulate` child of the earlier path: admitted by the cell ledger, then the result of the same
        numbers."""
        out = Path(dest) / 'sim'
        out.mkdir(parents=True, exist_ok=True)
        try:
            ex.solver_budget.reserve('hb_pn', out, ['spectre'])
        except BudgetExhausted:
            return {'status': 'failed', 'error': 'denied', 'path': str(out)}, True
        facts = P.design_facts(dest)
        variables = {row['variable']: facts['parameters'].get(row['variable'], row['default']) for row in facts['registers'].values()}
        self.old_runs.append(Path(dest).name)
        return F.simulate_result(dest, read_json(Path(dest) / 'project.json'), self.what(variables)), False

    def executor(self, names='osc', budget=16, **kw):
        self.n += 1
        ex = A.Executor(self.root / ('w%d' % self.n), budget, lock_command=[], **kw)
        ex.cell = {'measure_entry': names} if names else {}
        self.log = []
        ex.log = self.log.append
        self.seen = {}
        return ex

    def at(self, main, aux=None, guess=None, project=None):
        return A._set_code(project or self.project, main=main, aux=aux, guess_hz=guess)

    def flow_view(self, r):
        """What the flow reads of a result (the directory names differ between two executors)."""
        out = {k: r.get(k) for k in FLOW_KEYS}
        out['error'] = (out['error'] or '').split('; see ')[0] or None
        out['metrics'] = {k: (round(v, 9) if isinstance(v, float) else v) for k, v in (r.get('metrics') or {}).items()}
        out['label'], out['generated'] = r.get('_label'), Path(r['_generated']).name
        return out

    def history_view(self, h):
        out = {k: (round(v, 9) if isinstance(v, float) else v) for k, v in h.items() if k != 'result'}
        out['error'] = (out.get('error') or '').split('; see ')[0] or None
        return out

    def hb_rows(self, ex):
        with open(ex.workdir / 'evidence' / 'hb.csv') as f:
            rows = list(csv.DictReader(f))
        drop = ('result', 'time', 'dc_power_mw')
        return [{k: (v.split('; see ')[0] if k == 'error' else v) for k, v in row.items() if k not in drop} for row in rows]


class SameRecord(Harness):
    def both(self, requests, **plan):
        views = {}
        for names in ('', 'osc'):
            self.plan = {int(k[1:]): v for k, v in plan.items()}
            ex = self.executor(names)
            got = [ex.measure(p, label, noise=noise) for p, label, noise in requests]
            views[names] = ([self.flow_view(r) for r in got], [self.history_view(h) for h in ex.history], self.hb_rows(ex), ex, got)
        return views[''], views['osc']

    def test_measured_states_read_the_same_on_both_paths(self):
        reqs = [(self.at(0, guess=7.0e9), 'code0', True), (self.at(15, aux=3, guess=12.1e9), 'code15', True),
                (self.at(8), 'base-i0', False)]
        old, new = self.both(reqs)
        self.assertEqual(new[0], old[0])
        self.assertEqual(new[1], old[1])                    # the history the step records read
        self.assertEqual(new[2], old[2])                    # evidence/hb.csv
        first = new[0][0]
        self.assertEqual(first['status'], 'measured')
        self.assertEqual(sorted(first['metrics'])[:3], ['amplitude_diff_peak_v', 'fom_10000000_db', 'fom_1000000_db'])
        self.assertEqual(new[0][2]['metrics']['noise_simulated'], False)
        self.assertNotIn('pn_1000000_dbc_hz', new[0][2]['metrics'])
        self.assertEqual(first['registers']['main']['value'], 0)
        self.assertEqual(new[0][1]['registers']['aux']['value'], 3)
        self.assertIn('core', first['noise_contributors_1m']['classes'])
        # the earlier path: one `launch simulate` child per request, the entry untouched; with `osc` the other way round
        self.assertEqual((len(self.old_runs), [c['test'] for c in self.backend.calls]), (3, ['OSC_PN', 'OSC_PN', 'OSC_HB']))
        # the record on disk is the one the flow got, where the earlier child wrote it
        r = new[4][0]
        disk = read_json(Path(r['_generated']) / 'sim' / 'result.json')
        self.assertEqual(disk['metrics'], r['metrics'])
        self.assertEqual(Path(r['path']), Path(r['_generated']) / 'sim')
        self.assertEqual(r['receipt']['generated_dir'], r['_generated'])
        self.assertTrue((Path(r['path']) / 'spectre.log').is_file())             # the solver log under its earlier name
        self.assertEqual(r['entry']['test'], 'OSC_PN')
        self.assertEqual(sorted(r['harmonics']), ['h2_ratio', 'h3_ratio'])

    def test_failures_carry_the_earlier_classes_and_words(self):
        cases = (('no_osc', 'no_oscillation'), ('no_growing', 'no_growing_mode'), ('model_range', 'model_range'),
                 ('error', 'solver_error'), ('guess', 'solver_error'), ('timeout', 'timeout'), ('small', 'no_oscillation'))
        for what, cls in cases:
            old, new = self.both([(self.at(4), 'm4', True)], m4=[what])
            self.assertEqual(new[0], old[0], what)
            self.assertEqual(new[1], old[1], what)
            self.assertEqual(new[2], old[2], what)
            self.assertEqual((new[0][0]['status'], new[0][0]['failure_class']), ('failed', cls), what)
            self.assertEqual(new[0][0]['guess_failure'], what == 'guess', what)
            ex, r = new[3], new[4][0]
            self.assertFalse(ex._reusable(read_json(Path(r['_generated']) / A.MEASURE_KEY)['key']))      # a failure is never reused
        # a point the test completed with a differential fundamental below 50 mV is no oscillation, as before
        self.assertIn('No qualified nonzero oscillation', new[0][0]['error'])

    def test_a_steady_state_warning_is_counted_as_before(self):
        old, new = self.both([(self.at(2), 'm2', True)], m2=['steady'])
        self.assertEqual(new[0], old[0])
        self.assertEqual(new[0][0]['warnings'], [MT.STEADY_WARNING])

    def test_a_converged_hb_without_steady_state_in_tstab_is_measured_as_before(self):
        # SPCRTRF-15311: the TB Generator fails the point (the rule of the delivery measurements); the earlier design
        # measurement read the converged HB, and so does the record (with and without noise)
        for noise in (True, False):
            old, new = self.both([(self.at(6), 'm6', noise)], m6=['unsteady'])
            self.assertEqual(new[0], old[0])
            self.assertEqual(new[1], old[1])
            self.assertEqual(new[2], old[2])
            r = new[4][0]
            self.assertEqual((r['status'], r['warnings'], r['entry']['entry_failure_class']), ('measured', [], 'steady_state'))
            self.assertIn('SPCRTRF-15311', r['entry_warnings'][-1])
            self.assertEqual('pn_1000000_dbc_hz' in r['metrics'], noise)
            self.assertTrue(new[3]._reusable(read_json(Path(r['_generated']) / A.MEASURE_KEY)['key']))     # a measured result


class OneDesignPerSizing(Harness):
    def test_the_states_of_one_sizing_are_points_of_one_design_directory(self):
        ex = self.executor()
        res = [ex.measure(self.at(c, aux=a, guess=g), 'c%d' % c) for c, a, g in ((0, None, 7.0e9), (8, 5, None), (15, 9, 12e9))]
        gens = [Path(r['_generated']).name for r in res]
        self.assertEqual(gens, ['d001-c0', 'd002-c8', 'd003-c15'])                # every request keeps its record directory
        outs = [Path(c['output']).relative_to(ex.workdir).parts[:3] for c in self.backend.calls]
        self.assertEqual(outs, [('d001-c0', 'measure', 'OSC_PN')] * 3)            # one design directory, three points
        self.assertEqual([(c['variables']['MAIN_CODE'], c['variables']['AUX_CODE']) for c in self.backend.calls],
                         [(0, self.project['registers']['aux']['value']), (8, 5), (15, 9)])
        self.assertEqual([c['analysis']['frequency_hz'] for c in self.backend.calls][0], 7.0e9)
        self.assertEqual(self.backend.calls[0]['analysis']['profiles'], {'design': {'harmonics': 7, 'tstab_ns': 60, 'oversample': 2}})
        self.assertEqual(self.backend.calls[0]['profile'], 'design')
        self.assertEqual(len(ex._osc_designs()), 1)
        self.assertEqual({r['physical_identity'] for r in res}, {res[0]['physical_identity']})
        # another sizing (a wider core) is another design directory
        wide = copy.deepcopy(self.project)
        wide['parameters']['core_width_scale'] = 1.3 * float(wide['parameters'].get('core_width_scale', 1.0))
        r = ex.measure(self.at(8, project=wide), 'wide')
        self.assertEqual(Path(self.backend.calls[-1]['output']).relative_to(ex.workdir).parts[0], 'd004-wide')
        self.assertEqual(len(ex._osc_designs()), 2)
        self.assertNotEqual(r['physical_identity'], res[0]['physical_identity'])

    def test_a_per_code_bias_table_is_part_of_the_design_and_its_value_the_point(self):
        tabled = copy.deepcopy(self.project)
        tabled['bias_table'] = {'param': 'vdc', 'register': 'main', 'points': {'0': 0.61, '8': 0.54, '15': 0.47}}
        ex = self.executor()
        res = [ex.measure(self.at(c, project=tabled), 'c%d' % c, noise=False) for c in (0, 8, 15)]
        self.assertEqual([c['variables']['VDC'] for c in self.backend.calls], [0.61, 0.54, 0.47])     # the bias of each code
        self.assertEqual(len({Path(c['output']).relative_to(ex.workdir).parts[0] for c in self.backend.calls}), 1)
        self.assertEqual(len({r['physical_identity'] for r in res}), 1)
        # another table is another physical design: its codes are measured again, also where the bias is the same
        other = copy.deepcopy(tabled)
        other['bias_table']['points']['0'] = 0.66
        r = ex.measure(self.at(8, project=other), 'c8-table', noise=False)
        self.assertEqual(len(self.backend.calls), 4)
        self.assertEqual(self.backend.calls[-1]['variables']['VDC'], 0.54)
        self.assertNotEqual(r['physical_identity'], res[1]['physical_identity'])
        self.assertEqual(Path(r['_generated']).name, 'd004-c8-table')

    def test_a_tail_table_that_gives_the_same_code_is_the_same_measurement(self):
        # the tail-resistor table enters the netlist only as the code at the generated main code (_measure_key): the
        # point states that code, the design directory does not depend on the table
        guo = default_project('guo', 'wideband')
        guo['simulation'] = dict(guo.get('simulation') or {}, harmonics=7, tstab_ns=60)
        guo['tail_r'] = {'r_lsb_ohm': 8.0, 'table': {'0': 3, '8': 3, '15': 5}}
        results = {}
        for names in ('', 'osc'):
            ex = self.executor(names)
            first = ex.measure(self.at(0, project=guo), 'c0', noise=False)
            other = copy.deepcopy(guo)
            other['tail_r']['table'] = {'0': 3, '8': 4, '15': 6}
            same = ex.measure(self.at(0, project=other), 'c0-other-table', noise=False)
            moved = ex.measure(self.at(8, project=other), 'c8-other-table', noise=False)
            results[names] = (same['_generated'] == first['_generated'], Path(moved['_generated']).name, ex.used)
        self.assertEqual(results['osc'], results[''])
        self.assertEqual(results['osc'], (True, 'd002-c8-other-table', 2))
        tails = [c['variables'].get('TAIL_CODE') for c in self.backend.calls]
        self.assertEqual(tails, [3, 4])
        self.assertEqual(len({Path(c['output']).relative_to(ex.workdir).parts[0] for c in self.backend.calls}), 1)

    def test_the_analysis_settings_of_the_project_reach_the_entry(self):
        for sim, expect in (({'harmonics': 21, 'tstab_ns': 60}, ('delivery', {'profiles': {'delivery': {'harmonics': 21, 'tstab_ns': 60}}})),
                            ({'harmonics': 32, 'tstab_ns': 120}, ('converge', {'profiles': {'converge': {'harmonics': 32, 'tstab_ns': 120}}})),
                            ({'harmonics': 7, 'tstab_ns': 50, 'oscic': 'default'},
                             ('design', {'profiles': {'design': {'harmonics': 7, 'tstab_ns': 50}}, 'oscic': 'default'})),
                            ({'harmonics': 7, 'oversample': 1}, ('design', {'profiles': {'design': {'harmonics': 7, 'tstab_ns': 60}}})),
                            ({'harmonics': 7, 'oversample': 2},
                             ('design', {'profiles': {'design': {'harmonics': 7, 'tstab_ns': 60, 'oversample': 2}}})),
                            ({}, ('design', {'profiles': {'design': {'harmonics': 15, 'tstab_ns': 60}}}))):
            self.assertEqual(MC.osc_settings({'simulation': sim}), expect)
        ex = self.executor(timeout_s=450)
        p = self.at(3)
        p['simulation'] = dict(p['simulation'], harmonics=21)
        ex.measure(p, 'h21', noise=False)
        call = self.backend.calls[-1]
        self.assertEqual((call['test'], call['profile'], call['analysis']['profiles']), ('OSC_HB', 'delivery', {'delivery': {'harmonics': 21, 'tstab_ns': 60, 'oversample': 2}}))
        self.assertEqual(call['timeout'], 450)                                  # no lock prefix: the limit of the executor as it is
        # the same state at other harmonics is another measurement, on the same design directory
        ex.measure(self.at(3), 'h7', noise=False)
        self.assertEqual(len(self.backend.calls), 2)
        self.assertEqual(len(ex._osc_designs()), 1)

    def test_an_identical_request_is_reused_also_by_a_resumed_cell(self):
        ex = self.executor()
        first = ex.measure(self.at(5, guess=8.6e9), 'a')
        again = ex.measure(self.at(5, guess=8.6e9), 'b')
        self.assertEqual((again['_generated'], again['_label']), (first['_generated'], 'b'))
        self.assertEqual(len(self.backend.calls), 1)
        self.assertEqual(ex.history[-1]['reused'], 'd001-a')
        self.assertFalse((ex.workdir / 'd002-b').exists())
        self.assertEqual(ex.used, 1)
        # another guess is another solver input, as before
        ex.measure(self.at(5, guess=8.7e9), 'c')
        self.assertEqual(len(self.backend.calls), 2)
        # a new process on the same work directory: the index and the design directory come from disk
        resumed = A.Executor(ex.workdir, 16, lock_command=[])
        resumed.cell = {'measure_entry': 'osc'}
        r = resumed.measure(self.at(5, guess=8.6e9), 'd')
        self.assertEqual(r['_generated'], first['_generated'])
        r = resumed.measure(self.at(9), 'e')
        self.assertEqual(len(self.backend.calls), 3)
        self.assertEqual(Path(self.backend.calls[-1]['output']).relative_to(ex.workdir).parts[0], 'd001-a')
        # the point cache of the entry serves a request whose record directory is gone (no solver run)
        shutil.rmtree(Path(r['_generated']) / 'sim')
        resumed2 = A.Executor(ex.workdir, 16, lock_command=[])
        resumed2.cell = {'measure_entry': 'osc'}
        r2 = resumed2.measure(self.at(9), 'f')
        self.assertEqual((len(self.backend.calls), r2['metrics']), (3, r['metrics']))
        self.assertTrue(r2['entry']['cached'])


class Prefetch(Harness):
    def requests(self):
        return [(self.at(c, guess=g), 'code%d' % c, True) for c, g in ((0, 7e9), (8, 9.7e9), (15, 12.1e9))]

    def test_one_call_for_the_points_of_a_design_and_the_single_requests_hit_the_cache(self):
        ex = self.executor()
        seen = []
        real = MT.run_tests
        with mock.patch.object(MT, 'run_tests', lambda *a, **k: (seen.append((len(a[2]), k.get('parallel'))), real(*a, **k))[1]):
            self.assertEqual(ex.prefetch(self.requests(), reserve=1), 3)
            for fut in {id(j['future']): j['future'] for j in ex._rt().pending.values()}.values():
                fut.result()
            self.assertEqual(seen, [(3, 3)])                                      # one run_tests call, three points in parallel
            self.assertEqual(len(self.backend.calls), 3)
            # started ahead, not taken yet: in the ledger, not in ex.used
            snap = ex.solver_budget.snapshot()
            self.assertEqual((snap['hb_used'], ex._in_flight_hb(snap), ex.used), (3, 3, 0))
            self.assertEqual(ex.ledger_hb_limit(), ex.budget + 3)
            used = []
            for p, label, noise in self.requests():
                r = ex.measure(p, label, noise=noise)
                used.append(ex.used)
                self.assertEqual((r['status'], r['_label'], r['entry']['cached']), ('measured', label, True))
            self.assertEqual(used, [1, 2, 3])                                     # charged when taken, in the sequential order
            self.assertEqual(len(self.backend.calls), 3)                          # no further solver run
            self.assertEqual(seen[1:], [(1, 1)] * 3)
        self.assertEqual(sorted(p.name for p in ex.workdir.glob('d0*')), ['d001-code0', 'd002-code8', 'd003-code15'])
        self.assertIn('1 run_tests call(s)', self.log[0])
        self.assertEqual([h['label'] for h in ex.history], ['code0', 'code8', 'code15'])
        # every process of the entry is settled in the ledger
        self.assertEqual({r['state'] for r in ex.solver_budget.snapshot()['reservations']}, {'finished'})

    def test_the_same_results_as_without_starting_ahead(self):
        ex1, ex2 = self.executor(), None
        ex1.prefetch(self.requests(), reserve=1)
        a = [self.flow_view(ex1.measure(p, label, noise=n)) for p, label, n in self.requests()]
        ex2 = self.executor()
        b = [self.flow_view(ex2.measure(p, label, noise=n)) for p, label, n in self.requests()]
        self.assertEqual(a, b)
        self.assertEqual(ex1.used, ex2.used)

    def test_a_point_is_taken_as_soon_as_it_has_ended(self):
        # the first point is there while the last one of the same call still runs
        import threading
        ex = self.executor()
        gate, real = threading.Event(), self.backend.numbers

        def numbers(variables, **k):
            if variables['MAIN_CODE'] == 15:
                self.assertTrue(gate.wait(30))
            return real(variables, **k)
        self.backend.numbers = numbers
        try:
            ex.prefetch(self.requests(), reserve=1)
            job = next(iter(ex._rt().pending.values()))
            p, label, noise = self.requests()[0]
            self.assertEqual(ex.measure(p, label, noise=noise)['status'], 'measured')
            self.assertEqual((job['future'].done(), ex.used), (False, 1))
        finally:
            gate.set()
        for p, label, noise in self.requests()[1:]:
            ex.measure(p, label, noise=noise)
        self.assertEqual((len(self.backend.calls), ex.used), (3, 3))

    def test_all_or_nothing(self):
        ex = self.executor(budget=3)                 # three requests and a reserve of one do not fit three runs
        self.assertEqual(ex.prefetch(self.requests(), reserve=1), 0)
        self.assertEqual((len(self.backend.calls), list(ex.workdir.glob('d0*'))), (0, []))
        self.assertEqual(ex.prefetch(self.requests(), reserve=0), 3)

    def test_a_request_already_measured_or_in_flight_is_not_started_again(self):
        ex = self.executor()
        ex.measure(*self.requests()[0][:2])
        self.assertEqual(ex.prefetch(self.requests(), reserve=1), 2)
        self.assertEqual(ex.prefetch(self.requests(), reserve=1), 0)
        for p, label, noise in self.requests():
            ex.measure(p, label, noise=noise)
        self.assertEqual((len(self.backend.calls), ex.used), (3, 3))

    def test_a_point_started_ahead_that_is_never_taken_stays_out_of_the_count(self):
        ex = self.executor(budget=4)
        ex.prefetch(self.requests(), reserve=1)
        for job in list(ex._rt().pending.values()):
            job['future'].result()
        ex.measure(*self.requests()[0][:2])
        ex.measure(self.at(4), 'other')
        self.assertEqual(ex.used, 2)                                             # the two points nobody took are not charged
        snap = ex.solver_budget.snapshot()
        self.assertEqual((snap['hb_used'], ex._in_flight_hb(snap), ex.ledger_hb_limit()), (4, 2, 6))
        ex.measure(self.at(5), 'more')
        ex.measure(self.at(6), 'last')
        self.assertEqual(ex.used, 4)
        with self.assertRaises(BudgetExhausted):
            ex.measure(self.at(7), 'over')

    def test_requests_of_several_designs_are_one_call_each(self):
        ex = self.executor()
        wide = copy.deepcopy(self.project)
        wide['parameters']['core_width_scale'] = 1.3 * float(wide['parameters'].get('core_width_scale', 1.0))
        reqs = self.requests()[:2] + [(self.at(8, project=wide), 'wide', False)]
        self.assertEqual(ex.prefetch(reqs, reserve=1), 3)
        self.assertIn('2 run_tests call(s)', self.log[0])
        for p, label, noise in reqs:
            self.assertEqual(ex.measure(p, label, noise=noise)['status'], 'measured')
        self.assertEqual(sorted(c['test'] for c in self.backend.calls), ['OSC_HB', 'OSC_PN', 'OSC_PN'])


class Budget(Harness):
    def test_the_run_budget_of_the_executor_stops_before_the_entry(self):
        ex = self.executor(budget=2)
        ex.measure(self.at(0), 'a')
        ex.measure(self.at(1), 'b')
        with self.assertRaises(BudgetExhausted):
            ex.measure(self.at(2), 'c')
        self.assertEqual((len(self.backend.calls), ex.used), (2, 2))
        self.assertFalse((ex.workdir / 'd003-c').exists())

    def test_a_spent_cell_ledger_refuses_the_process_and_leaves_no_result(self):
        for names in ('', 'osc'):
            ex = self.executor(names, budget=8, solver_budget=2)
            ex.measure(self.at(0), 'a')
            ex.measure(self.at(1), 'b')
            before = (len(self.backend.calls), len(self.old_runs))
            with self.assertRaises(BudgetExhausted):
                ex.measure(self.at(2), 'c')
            self.assertEqual((len(self.backend.calls), len(self.old_runs)), before, names)       # nothing ran
            self.assertEqual(ex.solver_budget.snapshot()['denied'], 1, names)
            self.assertFalse((ex.workdir / 'd003-c' / 'sim' / 'result.json').exists(), names)
            self.assertEqual(len(ex.history), 2, names)
            self.assertEqual(ex.used, 2, names)

    def test_a_point_refused_in_a_group_started_ahead_is_refused_when_it_is_taken(self):
        ex = self.executor(budget=8, solver_budget=3)
        reqs = [(self.at(c), 'c%d' % c, True) for c in (0, 1)]
        self.assertEqual(ex.prefetch(reqs, reserve=1), 2)
        ex.solver_budget.reserve('dc_ac', ex.workdir, ['other'])                 # another measurement takes what is left
        ex.measure(*reqs[0][:2])
        ex.measure(*reqs[1][:2])
        self.assertEqual(ex.used, 2)
        with self.assertRaises(BudgetExhausted):
            ex.measure(self.at(2), 'c2')
        self.assertEqual(len(self.backend.calls), 2)

    def test_both_paths_end_at_the_same_request(self):
        ends = {}
        for names in ('', 'osc'):
            ex = self.executor(names, budget=3)
            n = 0
            try:
                for c in range(8):
                    ex.measure(self.at(c), 'c%d' % c)
                    n += 1
            except BudgetExhausted as exc:
                ends[names] = (n, str(exc), ex.used)
        self.assertEqual(ends['osc'], ends[''])
        self.assertEqual(ends['osc'][0], 3)

    def test_a_failure_asked_again_is_answered_without_a_run(self):
        # the entry keeps a failure of the design (no oscillation) in its point cache: the same request again starts no
        # solver and charges nothing
        self.plan = {4: ['no_osc']}
        ex = self.executor(budget=2)
        a = ex.measure(self.at(4), 'first', noise=False)
        b = ex.measure(self.at(4), 'again', noise=False)
        self.assertEqual((a['status'], b['status'], b['failure_class']), ('failed', 'failed', 'no_oscillation'))
        self.assertEqual(([h['label'] for h in ex.history], ex.used), (['first', 'again'], 1))
        self.assertIn('not simulated again', [x for x in self.log if x.startswith('again')][0])
        ex.measure(self.at(5), 'other', noise=False)
        with self.assertRaises(BudgetExhausted):
            ex.measure(self.at(6), 'over', noise=False)
        self.assertEqual([c['variables']['MAIN_CODE'] for c in self.backend.calls], [4, 5])
        self.assertEqual((ex.used, ex.solver_budget.snapshot()['hb_used']), (2, 2))      # what is charged is what ran
        # the same when the repeated request is first started ahead (the PVT points of an adopted recovery probe are
        # asked again by the pvt step, with a prefetch): nothing is started for the known failure
        self.plan = {4: ['no_osc']}
        ex = self.executor(budget=8)
        reqs = [(self.at(4), 'H1', False), (self.at(5), 'H3', False)]
        ex.prefetch(reqs, reserve=0)
        first = [ex.measure(p, label, noise=noise)['status'] for p, label, noise in reqs]
        self.assertEqual(ex.prefetch([(p, 'again-' + label, noise) for p, label, noise in reqs], reserve=0), 0)
        again = [ex.measure(p, 'again-' + label, noise=noise) for p, label, noise in reqs]
        self.assertEqual((first, [r['status'] for r in again], Path(again[1]['_generated']).name),
                         (['failed', 'measured'], ['failed', 'measured'], 'd002-H3'))
        self.assertEqual((ex.used, ex.solver_budget.snapshot()['hb_used']), (2, 2))
        # a crashed or timed-out run is not kept by the entry: it runs again
        self.plan = {7: ['timeout', 'ok']}
        ex = self.executor()
        self.assertEqual(ex.measure(self.at(7), 't1', noise=False)['failure_class'], 'timeout')
        self.assertEqual(ex.measure(self.at(7), 't2', noise=False)['status'], 'measured')
        self.assertEqual(ex.used, 2)

    def test_a_retry_inside_the_entry_is_a_process_of_the_ledger(self):
        # a solver crash: the entry runs the point once more in a fresh directory; both processes are charged, the
        # record says so
        self.plan = {3: ['crash', 'ok']}
        ex = self.executor()
        r = ex.measure(self.at(3), 'm3')
        self.assertEqual((r['status'], r['entry']['retried'], ex.used), ('measured', True, 2))
        self.assertEqual([x.get('exit_code') for x in ex.solver_budget.snapshot()['reservations']], [139, 0])
        # twice: a failed measurement in the earlier words (the PVT verification reads them as a crash)
        self.plan = {4: ['crash', 'crash']}
        r = ex.measure(self.at(4), 'm4')
        self.assertEqual((r['status'], r['failure_class']), ('failed', 'solver_error'))
        self.assertIn('Solver exited 139', r['error'])


class Policies(Harness):
    def test_linear_ic_start_failure_is_retried_with_the_transient_start(self):
        for names in ('', 'osc'):
            self.plan = {6: ['lin_ic', 'ok']}
            ex = self.executor(names)
            r = ex.measure(self.at(6), 'm6', noise=False)
            self.assertEqual((r['status'], r['_label'], ex.used), ('measured', 'm6-tran', 2), names)
            self.assertIn('linear-IC start failed', '\n'.join(self.log))
            self.assertEqual(read_json(Path(r['_generated']) / 'project.json')['simulation']['oscic'], 'default')
        calls = self.backend.calls
        self.assertEqual(('oscic' in calls[0]['analysis'], calls[1]['analysis']['oscic']), (False, 'default'))
        self.assertEqual(calls[0]['variables'], calls[1]['variables'])           # the same state, another start
        # a design that states oscic=default itself is not retried
        self.plan = {7: ['lin_ic', 'ok']}
        p = self.at(7)
        p['simulation'] = dict(p['simulation'], oscic='default')
        self.assertEqual(ex.measure(p, 'm7', noise=False)['status'], 'failed')

    def test_a_wrong_guess_is_probed_and_the_probe_is_the_start_test(self):
        self.plan = {5: ['guess']}
        ex = self.executor()
        r = ex.measure(self.at(5, guess=11e9), 'm5', noise=False)
        self.assertTrue(r['guess_failure'])
        self.plan = {}
        pr = A._probe(ex, r['_generated'], 'm5')
        call = self.backend.calls[-1]
        self.assertEqual((call['test'], call['analysis']['start_stop_ns'], call['timeout']), ('OSC_START', 30, 120))
        self.assertEqual(Path(call['output']).relative_to(r['_generated']).parts[:3], ('probe', 'measure', 'OSC_START'))
        self.assertEqual(pr['status'], 'measured')
        self.assertAlmostEqual(pr['frequency_hz'], F.osc_numbers(call['variables'], temp_c=call['temperature_c'])['f0'] * 0.997)
        self.assertEqual(read_json(Path(r['_generated']) / 'probe' / 'probe.json')['status'], 'measured')
        counts = ex.solver_budget.snapshot()['counts']
        self.assertEqual((counts['probe'], counts['hb_pn']), (1, 1))
        self.assertEqual(ex.used, 1)                                              # a probe is not an HB run
        # the probe again: from the cache of the entry
        A._probe(ex, r['_generated'], 'm5')
        self.assertEqual(ex.solver_budget.snapshot()['counts']['probe'], 1)
        # the frequency it found is the guess of the next request: another point
        again = ex.measure(self.at(5, guess=pr['frequency_hz']), 'm5b', noise=False)
        self.assertEqual(again['status'], 'measured')
        self.assertAlmostEqual(self.backend.calls[-1]['analysis']['frequency_hz'], round(pr['frequency_hz'] / 1e9, 6) * 1e9, delta=1.0)

    def test_a_start_test_without_oscillation_is_a_failed_probe(self):
        ex = self.executor()
        r = ex.measure(self.at(5), 'm5', noise=False)
        out = {'points': [{'status': 'measured', 'run_dir': '/r'}], 'rows': [{'metric': 'start_osc', 'value': 0.0, 'qual': {}},
                                                                            {'metric': 'start_amp', 'value': 3e-12, 'qual': {}}]}
        with mock.patch.object(MT, 'run_tests', lambda *a, **k: out):
            pr = A._probe(ex, r['_generated'], 'm5')
        self.assertEqual((pr['status'], pr['error']), ('failed', 'no sustained oscillation in the probe window (amp 3e-12 V)'))
        self.assertEqual(MC.probe_record({'points': [{'status': 'failed', 'failure_class': 'timeout'}], 'rows': []})['error'],
                         'probe transient failed (timeout)')

    def test_an_inconsistent_phase_noise_curve_is_measured_once_more_at_the_carrier(self):
        self.backend.behave = lambda test, variables, request, n: 'pn_bad' if variables.get('MAIN_CODE') == 9 else 'ok'
        ex = self.executor()
        r = ex.measure(self.at(9, guess=10.2e9), 'm9')
        self.assertEqual((r['status'], r['pn_check']['resolution'], ex.used), ('measured', 'recheck', 2))
        first, second = self.backend.calls
        num = F.osc_numbers(first['variables'], temp_c=first['temperature_c'])
        self.assertEqual(first['analysis']['frequency_hz'], 10.2e9)
        self.assertAlmostEqual(second['analysis']['frequency_hz'], float('%.6g' % (num['f0'] / 1e9)) * 1e9, delta=1.0)
        self.assertAlmostEqual(r['metrics']['pn_100000_dbc_hz'], num['pn'][100000])   # the consistent curve of the recheck
        self.assertAlmostEqual(r['pn_check']['first']['pn']['100000'], num['pn'][100000] + 30.0, places=3)
        self.assertIn('recheck used', r['warnings'][-1])
        self.assertEqual(Path(r['path']), Path(r['_generated']) / 'sim')
        self.assertEqual(read_json(Path(r['path']) / 'result.json')['pn_check']['resolution'], 'recheck')
        # still inconsistent in the recheck: the result fails and is never judged
        self.backend.numbers = lambda variables, **k: dict(F.osc_numbers(variables, **k), pn={10000: -80.0, 100000: -50.0, 1000000: -120.0, 10000000: -140.0})
        r = ex.measure(self.at(10), 'm10')
        self.assertEqual((r['status'], r['failure_class'], r['pn_check']['resolution']), ('failed', 'pn_anomaly', 'failed'))
        self.assertNotIn('pn_1000000_dbc_hz', r['metrics'])
        self.assertIn('pn_1000000_dbc_hz', r['metrics_suspect'])
        self.assertFalse(ex._reusable(read_json(Path(r['_generated']) / A.MEASURE_KEY)['key']))
        # asked again: the entry knows both runs; no solver run, nothing charged
        used, calls = ex.used, len(self.backend.calls)
        again = ex.measure(self.at(10), 'm10-again')
        self.assertEqual((again['failure_class'], ex.used - used, len(self.backend.calls) - calls), ('pn_anomaly', 0, 0))

    def test_a_recheck_the_budget_refuses_leaves_the_anomaly(self):
        self.backend.behave = lambda test, variables, request, n: 'pn_bad'
        ex = self.executor(budget=8, solver_budget=1)
        r = ex.measure(self.at(9), 'm9')
        self.assertEqual((r['status'], r['failure_class']), ('failed', 'pn_anomaly'))
        self.assertIn('budget', r['pn_check']['recheck']['error'])

    def test_the_dc_power_of_a_failed_point_is_a_tank_scan_on_request(self):
        self.plan = {2: ['no_osc']}
        old = self.executor('')
        r_old = old.measure(self.at(2), 'm2', noise=False)
        self.assertIsNotNone(r_old['dc_power_mw'])
        self.assertEqual(A._failed_dc_power(old, r_old), r_old['dc_power_mw'])      # the earlier run states it itself
        self.plan = {2: ['no_osc']}
        ex = self.executor()
        r = ex.measure(self.at(2), 'm2', noise=False)
        self.assertNotIn('dc_power_mw', r)
        scans = []

        def scan(design_dir, codes, **kw):
            scans.append((Path(design_dir).name, list(codes), kw['out_dir'], kw['timeout_s']))
            kw['before_run']('dc_ac', str(Path(kw['out_dir'])))
            return {'codes': [{'record': {'dc_sources': {'VDD_SRC': {'p_W': 1.2e-3}, 'VDC_SRC': {'p_W': 2e-7}, 'VDDB_SRC': {'p_W': 9e-6}}},
                               'dc': {'sources': {'VDD_SRC': 'VDD', 'VDC_SRC': 'VDC', 'VDDB_SRC': 'VDDB'},
                                      'roles': {'VDD': 'core', 'VDC': 'bias', 'VDDB': 'array_logic'}}}]}
        with mock.patch('vco_studio.measure.scan.scan', scan):
            self.assertAlmostEqual(A._failed_dc_power(ex, r), 1.2002)
            self.assertAlmostEqual(A._failed_dc_power(ex, r), 1.2002)              # kept in the result: one scan
        self.assertEqual(len(scans), 1)
        self.assertEqual(scans[0][:2], ('d001-m2', [2]))
        self.assertEqual(Path(scans[0][2]), Path(r['_generated']) / 'dc' / 'measure')
        self.assertEqual(ex.solver_budget.snapshot()['counts']['dc_ac'], 1)
        # a spent budget: no DC power, no error
        self.plan = {3: ['no_osc']}
        ex2 = self.executor(budget=8, solver_budget=1)
        r2 = ex2.measure(self.at(3), 'm3', noise=False)

        def refused(design_dir, codes, **kw):
            kw['before_run']('dc_ac', str(Path(kw['out_dir'])))
        Path(r2['_generated'], 'dc', 'measure').mkdir(parents=True)
        with mock.patch('vco_studio.measure.scan.scan', refused):
            self.assertIsNone(A._failed_dc_power(ex2, r2))

    def test_two_infrastructure_failures_in_a_row_stop_the_cell(self):
        ex = self.executor()
        ex.lock_command = ['lock']

        def broken(*a, **k):
            raise MT.MeasureError('test OSC_PN is not part of the testbench of this design: no carrier')
        with mock.patch.object(MT, 'run_tests', broken):
            r = ex.measure(self.at(1), 'a')
            self.assertEqual((r['status'], r['failure_class']), ('failed', 'infrastructure'))
            with self.assertRaises(A.InfrastructureError):
                ex.measure(self.at(2), 'b')


class PvtPoint(Harness):
    """A PVT condition of a design: with `pvt` a condition point of the design's own directory, else (only `osc`) a
    design of its own; the record is the same."""
    MODELS = None

    def setUp(self):
        super().setUp()
        model = self.root / 'model.scs'
        model.write_text('\n'.join('section %s\nendsection %s' % (s, s) for s in ('tt', 'ff', 'ss')) + '\n')
        binding = read_json(ROOT / 'data/pdk_bindings/demo_a.json')
        binding['model_includes'] = [{'path': str(model), 'section': 'tt'}]
        for role in binding['roles'].values():
            role['geometry_policy'] = 'preserve_verified'
        self.project['binding'] = binding

    def condition(self, code, corner='ss', temp=80, pct=-5):
        base = self.at(code)
        return base, PV.condition(base, corner, temp, pct)

    def test_the_condition_is_a_point_of_the_design_directory(self):
        records = {}
        for names in ('', 'osc', 'osc,pvt', 'pvt'):
            ex = self.executor(names)
            tt = ex.measure(self.at(0), 'code0')
            base, p = self.condition(0)
            kw = {'condition': PV.entry_condition(ex, A, base, 'ss', 'H1')} if PV.entry_condition(ex, A, base, 'ss', 'H1') else {}
            self.assertEqual(bool(kw), 'pvt' in names)
            r = ex.measure(p, 'base-pvtH1', noise=False, **kw)
            records[names] = self.flow_view(r)
            self.assertEqual(Path(r['_generated']).name, 'd002-base-pvtH1')        # the record directory of the point
            self.assertEqual(read_json(Path(r['_generated']) / 'project.json')['parameters']['temp_c'], 80)
            if 'pvt' in names:
                call = self.backend.calls[-1]
                # run on the directory of the TT design (with `osc` the one its TT codes were measured on, else one
                # generated for the entry), the condition as the point
                design = 'd001-code0' if 'osc' in names else 'd003-H1-design'
                self.assertEqual(Path(call['output']).relative_to(ex.workdir).parts[:3], (design, 'measure', 'OSC_HB'))
                self.assertEqual((call['variables']['VDD'], call['temperature_c']), (0.95, 80.0))
                self.assertEqual([m['section'] for m in call['models']], ['ss'])
                self.assertEqual(r['entry']['point']['condition']['process'], 'ss')
                self.assertEqual(r['entry']['point']['condition']['corner'], 'H1')
            elif names == 'osc':
                call = self.backend.calls[-1]
                self.assertEqual(Path(call['output']).relative_to(ex.workdir).parts[:3], ('d002-base-pvtH1', 'measure', 'OSC_HB'))
            self.assertNotEqual(r['physical_identity'], tt['physical_identity'])
        self.assertEqual(records['osc'], records[''])
        self.assertEqual(records['osc,pvt'], records[''])
        self.assertEqual(records['pvt'], records[''])
        self.assertEqual(records['']['conditions']['temp_c'], 80)
        self.assertLess(records['']['metrics']['frequency_hz'], F.osc_numbers({'MAIN_CODE': 0, 'AUX_CODE': 0})['f0'])

    def test_pvt_alone_keeps_the_other_measurements_on_the_earlier_path(self):
        ex = self.executor('pvt')
        ex.measure(self.at(0), 'code0')
        self.assertEqual((len(self.old_runs), len(self.backend.calls)), (1, 0))
        base, p = self.condition(15)
        ex.measure(p, 'H2', noise=False, condition={'base': base, 'corner': 'ss', 'name': 'H2'})
        self.assertEqual((len(self.old_runs), len(self.backend.calls)), (1, 1))
        # no directory of the design was generated for the entry before: one is, once, and serves the next point too
        self.assertEqual(sorted(p.name for p in ex.workdir.glob('d0*')), ['d001-code0', 'd002-H2', 'd003-H2-design'])
        base, p = self.condition(0, 'ff', -40, 5)
        ex.measure(p, 'H3', noise=False, condition={'base': base, 'corner': 'ff', 'name': 'H3'})
        self.assertEqual(sorted(p.name for p in ex.workdir.glob('d0*'))[-1], 'd004-H3')
        self.assertEqual({Path(c['output']).relative_to(ex.workdir).parts[0] for c in self.backend.calls}, {'d003-H2-design'})

    def test_the_points_of_a_design_start_ahead_in_one_call_with_their_corners(self):
        ex = self.executor('osc,pvt')
        ex.measure(self.at(0), 'code0')
        reqs = []
        for name, code, corner, temp, pct in (('H1', 0, 'ss', 80, -5), ('H2', 15, 'ss', 80, -5), ('H3', 0, 'ff', -40, 5)):
            base, p = self.condition(code, corner, temp, pct)
            reqs.append((p, 'base-pvt' + name, False, {'base': base, 'corner': corner, 'name': name}))
        seen = []
        real = MT.run_tests
        with mock.patch.object(MT, 'run_tests', lambda *a, **k: (seen.append((len(a[2]), sorted((k.get('pvt') or {}).get('process', {})))), real(*a, **k))[1]):
            self.assertEqual(ex.prefetch(reqs, reserve=0), 3)
            res = [ex.measure(p, label, noise=noise, condition=cond) for p, label, noise, cond in reqs]
        self.assertEqual(seen[0], (3, ['ff', 'ss']))                              # one call: three condition points, two corners
        self.assertEqual([r['status'] for r in res], ['measured'] * 3)
        self.assertEqual(len(self.backend.calls), 4)
        self.assertEqual(sorted(c['models'][0]['section'] for c in self.backend.calls[1:]), ['ff', 'ss', 'ss'])
        f = [r['metrics']['frequency_hz'] for r in res]
        self.assertTrue(f[2] > f[0] and f[1] > f[0])

    def test_the_design_points_of_the_flow(self):
        cell = {'pdk': 'demo_a', 'family': 'hegazi', 'variant': 'tail', 'f0_hz': 9.5e9, 'tr_min': 0.3, 'tr_min_spec': 0.3, 'p_cap_mw': 9.0}
        out = {}
        for names in ('', 'osc,pvt'):
            ex = self.executor(names)
            ex.cell = dict(cell, measure_entry=names) if names else dict(cell)
            cds = {c: ex.measure(self.at(c), 'code%d' % c) for c in (0, 15)}
            with mock.patch.object(PV, '_h1_gain', lambda *a, **k: None), mock.patch.object(PV, 'mirror_for', lambda *a, **k: None):
                rec = PV.measure(ex, self.project, cell, {'tr_pct': 50.0, 'gain': {}}, cds, 'base')
            out[names] = {n: {k: (round(v, 6) if isinstance(v, float) else v) for k, v in row.items() if k not in ('result', 'generated')}
                          for n, row in rec['points'].items()}
            self.assertEqual(rec['band']['f_hi_hz'], rec['points']['H2']['f_hz'])
        self.assertEqual(out['osc,pvt'], out[''])
        self.assertEqual(sorted(out['']), ['H1', 'H2', 'H3'])
        calls = [c for c in self.backend.calls if c['test'] == 'OSC_HB']
        self.assertEqual(len(calls), 3)
        self.assertEqual({Path(c['output']).relative_to(ex.workdir).parts[0] for c in calls}, {'d001-code0'})


class PvtGrid(Harness):
    """The verification grid (`launch verify --stage pvt`, delivery/stages._pvt) with the measure_entry names of the
    design handed over: every grid point is a condition point of the candidate design."""

    def setUp(self):
        super().setUp()
        import datetime
        from vco_studio import flow, site
        from vco_studio.common import write_json
        model = self.root / 'model.scs'
        model.write_text('\n'.join('section %s\nendsection %s' % (s, s) for s in ('tt', 'ff', 'ss')) + '\n')
        sitefile = self.root / 'site.json'
        write_json(sitefile, {'python': sys.executable, 'sim_lock_command': [], 'kb': {'enabled': False}, 'sim_parallel': 3})
        env = mock.patch.dict(os.environ, {'VCO_SITE': str(sitefile), 'VCO_STUDIO_PYTHON': sys.executable})
        env.start()
        site.reset_cache()
        self.addCleanup(lambda: (env.stop(), site.reset_cache()))
        binding = read_json(ROOT / 'data/pdk_bindings/demo_a.json')
        binding['model_includes'] = [{'path': str(model), 'section': 'tt'}]
        for role in binding['roles'].values():
            role['geometry_policy'] = 'preserve_verified'
        self.project['binding'] = binding
        self.task = self.root / 'task'
        self.task.mkdir()
        write_json(self.task / 'task.json', {'schema': 'vco.task.v2', 'spec': {'frequency_band_hz': [7e9, 12e9], 'power_max_mw': 100, 'main_bits': 4},
                                             'candidates': [], 'events': [], 'stage': 'characterization', 'budget': {}, 'completed': False,
                                             'evidence': [], 'created': datetime.datetime.now(datetime.timezone.utc).isoformat()})
        self.cid = flow.add_candidate(self.task, self.project, reason='test candidate')['id']
        self.codes = self.root / 'codes.json'
        write_json(self.codes, [{'main': 0}, {'main': 15}])

    def verify(self, **kw):
        from vco_studio import stages
        return stages.verify(self.task, 'pvt', candidate=self.cid, codes=self.codes, corners=('ss', 'tt'), temps=(27, 80),
                             vdd_pct=(-5,), gain='none', max_runs=16, **kw)

    def test_the_grid_points_are_condition_points_of_the_candidate(self):
        data = self.verify(measure_entry='pvt')
        self.assertEqual([p['status'] for p in data['points']], ['measured'] * 8)
        calls = self.backend.calls
        self.assertEqual((len(calls), len(self.old_runs)), (8, 0))
        self.assertEqual({c['test'] for c in calls}, {'OSC_PN'})
        work = Path(data['plan']).parent
        self.assertEqual(len({Path(c['output']).relative_to(work).parts[0] for c in calls}), 1)       # one design directory
        self.assertEqual(sorted({(c['models'][0]['section'], c['temperature_c'], c['variables']['VDD']) for c in calls}),
                         [('ss', 27.0, 0.95), ('ss', 80.0, 0.95), ('tt', 27.0, 0.95), ('tt', 80.0, 0.95)])
        self.assertEqual(sorted({c['variables']['MAIN_CODE'] for c in calls}), [0, 15])
        self.assertEqual(data['solver_processes']['counts']['hb_pn'], 8)
        row = data['points'][0]
        self.assertIn('pn_1000000_dbc_hz', row['metrics'])
        self.assertTrue(Path(row['result']).is_file())
        self.assertEqual(read_json(row['result'])['entry']['point']['condition']['process'], row['corner'])
        self.assertEqual(data['crash_retries'], [])

    def test_default_is_the_earlier_child(self):
        data = self.verify()
        self.assertEqual((len(self.backend.calls), len(self.old_runs)), (0, 8))
        self.assertEqual([p['status'] for p in data['points']], ['measured'] * 8)

    def test_both_paths_give_the_same_grid(self):
        old = self.verify()
        self.seen = {}
        shutil.rmtree(self.task / 'verification')
        new = self.verify(measure_entry='pvt')
        view = lambda d: [(p['corner'], p['temp_c'], p['code'], p['status'], {k: round(v, 6) for k, v in p['metrics'].items() if isinstance(v, float)})
                          for p in d['points']]
        self.assertEqual(view(new), view(old))
        self.assertEqual(new['judgement'], old['judgement'])

    def test_a_crash_is_retried_by_the_entry_not_by_the_stage(self):
        self.plan = {15: ['crash', 'ok']}                       # the first solver run at code 15 crashes
        data = self.verify(measure_entry='pvt')
        self.assertEqual([p['status'] for p in data['points']], ['measured'] * 8)
        self.assertEqual(len(self.backend.calls), 9)            # one point ran twice, inside the entry
        self.assertEqual(len(data['crash_retries']), 1)
        retry = data['crash_retries'][0]
        self.assertEqual((retry['code']['main'], retry['retry']['status'], retry['same_input']), (15, 'measured', True))
        self.assertEqual(sorted(p.name for p in Path(data['plan']).parent.glob('d0*-retry')), [])

    def test_an_unknown_name_is_refused(self):
        with self.assertRaisesRegex(ValueError, 'unknown measure_entry name'):
            self.verify(measure_entry='pvt,tank')

    def test_the_chain_hands_the_option_of_the_cell_to_the_command(self):
        from vco_studio import chain
        seen = {}

        def call(cmd, d, limit, name):
            seen['cmd'] = [str(c) for c in cmd]
            return {'cmd': seen['cmd'], 'returncode': 1, 'stdout': '', 'stderr_tail': '', 'elapsed_s': 0.0}
        for cell, expect in (({'family': 'hegazi', 'variant': 'tail', 'f0_hz': 9e9, 'measure_entry': ['gain', 'osc', 'pvt'], 'h1_no_osc_gain': 'z21_peak'},
                              ['--measure-entry', 'gain,osc,pvt', '--h1-no-osc-gain', 'z21_peak']),
                             ({'family': 'hegazi', 'variant': 'tail', 'f0_hz': 9e9}, ['--measure-entry', 'none'])):
            flow = types.SimpleNamespace(st={'cell': cell, 'task': {'dir': str(self.task), 'chain_state': {'adopted': []}}})
            with mock.patch.object(chain, '_call', call), mock.patch.object(chain, '_disk_gate', lambda f: None), \
                    mock.patch.object(chain, '_task_dir', lambda f: self.task), mock.patch.object(chain, '_cs', lambda f: {'adopted': []}), \
                    mock.patch.object(chain, '_chain_dir', lambda f, n: self.root / 'chain'), mock.patch.object(chain, '_set', lambda *a, **k: None), \
                    mock.patch.object(chain, '_verdict', lambda *a, **k: None), mock.patch.object(chain, '_candidate', lambda f: (self.cid, None)):
                (self.task / 'freeze.json').write_text('{}')
                try:
                    chain.verify(flow)
                finally:
                    (self.task / 'freeze.json').unlink()
            tail = seen['cmd'][seen['cmd'].index('--resume') + 1:]
            self.assertEqual([x for x in tail if x not in ('--select', 'representative')], expect)


class Compat(unittest.TestCase):
    def test_probe_record_and_guess_failure(self):
        self.assertTrue(MC.guess_failure({'error': 'Solver exited 1; see x'}, 'the initial frequency is not close to osc frequency'))
        self.assertFalse(MC.guess_failure({'error': 'No oscillation'}, 'the initial frequency is not close to osc frequency'))
        self.assertFalse(MC.guess_failure({'error': 'Solver exited 1; see x', 'entry': {'log': '/nonexistent/log'}}))

    def test_the_large_signal_z2_of_a_point_failed_only_for_steady_state_is_read(self):
        rows = [{'metric': 'f0', 'value': 9.1e9, 'qual': {}}, {'metric': 'amp_diff_peak', 'value': 1.2, 'qual': {}},
                {'metric': 'z2', 'value': 47.0, 'qual': {'part': 'mag', 'mode': 'cm'}}, {'metric': 'z2', 'value': 12.0, 'qual': {'part': 'phase', 'mode': 'cm'}}]
        late = {'points': [{'status': 'failed', 'failure_class': 'steady_state', 'run_dir': '/r'}], 'rows': rows}
        self.assertTrue(MC.unsteady(late['points'][0]))
        z = MC.z2_record(late)
        self.assertEqual((z['f0_hz'], z['z2_ohm'], z['z2_phase_deg'], z['mode']), (9.1e9, 47.0, 12.0, 'cm'))
        for cls in ('no_oscillation', 'timeout', 'solver_error'):
            with self.assertRaises(MC.CompatError):
                MC.z2_record({'points': [{'status': 'failed', 'failure_class': cls, 'run_dir': '/r'}], 'rows': rows})

    def test_own_point_states_everything_the_directory_netlists(self):
        point = P.own_point(F.facts(f_guess_hz=9.1e9))
        self.assertEqual(point, {'state': {'main': 10, 'aux': 8, 'bias': {'VDC': 0.54}},
                                 'condition': {'temp_c': 27.0, 'supplies': {'VDD': 1.0, 'VDDB': 1.0}}, 'f_hz': 9.1e9})


if __name__ == '__main__':
    unittest.main()
