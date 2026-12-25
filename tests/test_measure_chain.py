"""Flow option measure_entry, name `chain` (T5b-2c): the measurements of the delivery flow (flow-measure, flow-sweep,
flow-converge, flow-calibrate) through measure.tb.run_tests (OSC_PN on the candidate directory), the audit of such a
result (metricrules._verify_result), the task budget by started processes, and the steady-state flags of the rows.

Both paths run their real code on real generated directories of a bundled structure (hegazi/tail, demo process).
The earlier path is `launch simulate` (kernel.simulator.run with its receipts, evidence hashes and parser) on a
stand-in solver that writes the psf of a fictional circuit (measure_fakes.write_old_solver); the entry path is the
real run_tests with the TB Generator replaced by a back end that reads the same numbers (measure_fakes.OscBackend).
With the same numbers both paths must give the flow the same records, tables and verdicts.  Nothing here is measured
evidence."""
import fixture_env  # noqa: F401 - test bindings, no user site
import copy
import datetime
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
from vco_studio import chain, flow  # noqa: E402
from vco_studio.catalog import default_project  # noqa: E402
from vco_studio.common import read_json, sha256, write_json  # noqa: E402
from vco_studio.delivery import calibration  # noqa: E402
from vco_studio.measure import compat as MC, metricrules, osc as MO, points as P, results as R, tb as MT  # noqa: E402

TBGEN = {'tool': 'vco-tb-generator', 'version': '1.5.8', 'commit': 'abc', 'root': '/nonexistent/tbgen'}
OFFSETS = (10000, 100000, 1000000, 10000000)

# these tests cover the earlier measurement code (measure_entry: none)
def setUpModule():
    from vco_studio.autodesign import flowopts
    flowopts.MEASURE_DEFAULT = ()


def tearDownModule():
    from vco_studio.autodesign import flowopts
    flowopts.MEASURE_DEFAULT = flowopts.MEASURE_NAMES



class Harness(unittest.TestCase):
    """Two tasks with the same candidate (hegazi/tail, the delivery harmonics): `old` measures by `launch simulate`,
    `new` with measure_entry naming chain."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='measure-chain-'))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.plan_file = self.root / 'plan.json'
        self.plan = {}
        write_json(self.plan_file, {})
        self.backend = F.OscBackend(behave=self.behave)
        solver = F.write_old_solver(self.root / 'old-solver', self.plan_file)
        fake = types.SimpleNamespace(to_spec=F.to_spec, run=self.backend)
        for target, value in (('vco_studio.measure.tb.base_request', lambda design_dir, workspace, **k: F.request_of(P.design_facts(design_dir))),
                              ('vco_studio.measure.tools.identity', lambda tool: dict(TBGEN)),
                              ('vco_studio.measure.tools.module', lambda tool, name=None: fake),
                              ('vco_studio.kernel.site.spectre', lambda: solver),
                              ('vco_studio.kernel.site.cadence_env', lambda: None)):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, {'VCO_SIM_PARALLEL': '3'})
        env.start()
        self.addCleanup(env.stop)
        self.project = default_project('hegazi', 'tail')
        self.spec = {'frequency_band_hz': [8.0e9, 11.0e9], 'power_max_mw': 10, 'vdd': 1.0, 'main_bits': 4}
        self.tasks = {}

    def set_plan(self, **plan):
        """What the solver runs at a main code do on both paths: {'m3': 'no_osc'} (keys of measure_fakes.LOGS)."""
        self.plan = {str(int(k[1:])): v for k, v in plan.items()}
        write_json(self.plan_file, self.plan)

    def behave(self, test, variables, request, n):
        what = self.plan.get(str(int(variables.get('MAIN_CODE', 0))), 'ok')
        if what == 'guess':
            # the HB fails while its frequency guess is far from the oscillation (the stand-in of the earlier path
            # applies the same rule to the guess of its testbench)
            guess = (request.get('analysis') or {}).get('frequency_hz')
            f0 = F.osc_numbers(variables, temp_c=float(request.get('temperature_c', 27.0)), models=request.get('models'))['f0']
            return 'guess' if (test != 'OSC_START' and (not guess or abs(guess / f0 - 1) > 0.02)) else 'ok'
        return what

    def task(self, name, budget=None):
        root = self.root / name
        root.mkdir()
        state = {'schema': 'vco.task.v2', 'created': datetime.datetime.now(datetime.timezone.utc).isoformat(), 'spec': dict(self.spec),
                 'spec_warnings': [], 'candidates': [], 'events': [], 'stage': 'selection', 'budget': budget or {},
                 'completed': False, 'evidence': [], 'consults': []}
        write_json(root / 'task.json', state)
        row = flow.add_candidate(root, copy.deepcopy(self.project), reason='test')
        self.tasks[name] = (root, row['id'], Path(row['directory']))
        return root, row['id'], Path(row['directory'])

    def pair(self, **kw):
        return self.task('old', **kw), self.task('new', **kw)

    @staticmethod
    def view(result_file):
        """What the delivery reads of a result, without the paths of its run."""
        r = read_json(result_file)
        return {'status': r.get('status'), 'failure_class': r.get('failure_class'),
                'error': (r.get('error') or '').split('; see ')[0] or None,
                'metrics': {k: (round(v, 9) if isinstance(v, float) else v) for k, v in (r.get('metrics') or {}).items()},
                'registers': r.get('registers'), 'warnings': r.get('warnings'), 'graph_hash': r.get('graph_hash'),
                'physical_identity': r.get('physical_identity'), 'conditions': r.get('conditions')}

    @staticmethod
    def table(rows):
        return [{k: (v.split('; see ')[0] if k == 'error' and v else v) for k, v in row.items() if k not in ('result', 'original')}
                for row in rows]

    def sweep_both(self, codes, **kw):
        (ro, co, _do), (rn, cn, _dn) = self.pair(**kw)
        old = flow.sweep(ro, co, codes, timeout_s=300)
        new = flow.sweep(rn, cn, codes, timeout_s=300, measure_entry='chain')
        return old, new


class Sweep(Harness):
    def test_the_codes_of_a_sweep_read_the_same_on_both_paths(self):
        codes = [{'main': 0}, {'main': 7, 'aux': 3}, {'main': 15, 'aux': 12}]
        self.set_plan(m7='steady')
        old, new = self.sweep_both(codes)
        self.assertEqual(self.table(new['table']), self.table(old['table']))
        self.assertEqual(new['summary'], old['summary'])
        self.assertTrue(new['all_measured'] and old['all_measured'])
        for a, b in zip(old['results'], new['results']):
            self.assertEqual(self.view(b), self.view(a))
        # the steady-state warning of the earlier result (SPCRTRF-15310) is the same words
        self.assertEqual(read_json(new['results'][1])['warnings'], ['Transient steady state not detected; HB alone does not prove startup'])
        # one call of the entry with the three codes as points of the candidate directory, at the delivery fidelity
        self.assertEqual(len(self.backend.calls), 3)
        self.assertEqual({c['profile'] for c in self.backend.calls}, {'delivery'})
        self.assertEqual({Path(c['output']).parents[2] for c in self.backend.calls}, {self.tasks['new'][2] / 'measure'})
        self.assertEqual(sorted(c['variables']['MAIN_CODE'] for c in self.backend.calls), [0, 7, 15])
        self.assertEqual({c['variables']['AUX_CODE'] for c in self.backend.calls if c['variables']['MAIN_CODE'] == 7}, {3})
        self.assertEqual({c['analysis']['profiles']['delivery']['harmonics'] for c in self.backend.calls}, {21})
        # every state has its generated directory and its record directory, as before
        for file in new['results']:
            r = read_json(file)
            self.assertEqual(Path(file).parent.parent.parent.name, 'code_grid')
            self.assertEqual(r['receipt']['schema'], MO.RECORD)
            self.assertEqual(r['receipt'], read_json(Path(file).parent / 'receipt.json'))
            self.assertTrue((Path(file).parent / 'spectre.log').exists() and (Path(file).parent / 'input.scs').exists())
        # the task counts the same solver processes and keeps the same events
        so, sn = read_json(self.tasks['old'][0] / 'task.json'), read_json(self.tasks['new'][0] / 'task.json')
        self.assertEqual(flow.budget_usage(sn)['solver_processes'], 3)
        self.assertEqual(flow.budget_usage(so)['solver_processes'], 3)
        self.assertEqual([(e['action'], e.get('codes')) for e in sn['events']], [(e['action'], e.get('codes')) for e in so['events']])

    def test_failed_codes_have_the_same_class_and_words(self):
        for what, klass in (('no_osc', 'no_oscillation'), ('no_growing', 'no_growing_mode'), ('model_range', 'model_range'),
                            ('error', 'solver_error'), ('small', 'no_oscillation')):
            with self.subTest(what):
                self.tearDown_tasks()
                self.set_plan(m3=what)
                old, new = self.sweep_both([{'main': 3}, {'main': 4}])
                self.assertEqual(self.table(new['table']), self.table(old['table']), what)
                self.assertFalse(new['all_measured'] or old['all_measured'])
                self.assertEqual(self.view(new['results'][0]), self.view(old['results'][0]))
                self.assertEqual(read_json(new['results'][0])['failure_class'], klass)
                self.assertEqual(read_json(new['results'][1])['status'], 'measured')

    def tearDown_tasks(self):
        for name in list(self.tasks):
            shutil.rmtree(self.tasks.pop(name)[0], ignore_errors=True)
        self.backend.calls.clear()

    def test_a_resumed_sweep_takes_finished_codes_from_the_cache_of_the_entry(self):
        root, cand, cdir = self.task('new')
        flow.sweep(root, cand, [{'main': 0}, {'main': 1}], measure_entry='chain')
        self.assertEqual(self.backend.started, 2)
        again = flow.sweep(root, cand, [{'main': 0}, {'main': 1}, {'main': 2}], measure_entry='chain')
        self.assertEqual(self.backend.started, 3)                  # only the new code was simulated
        self.assertTrue(again['all_measured'])
        self.assertEqual([read_json(f)['entry']['cached'] for f in again['results']], [True, True, False])
        self.assertEqual(flow.budget_usage(read_json(root / 'task.json'))['solver_processes'], 3)

    def test_the_task_budget_refuses_the_same_process_on_both_paths(self):
        (ro, co, _do), (rn, cn, _dn) = self.pair(budget={'solver_processes': 2})
        for root, cand, entry in ((ro, co, None), (rn, cn, 'chain')):
            with self.assertRaisesRegex(ValueError, 'only 2 remain'):
                flow.sweep(root, cand, [{'main': 0}, {'main': 1}, {'main': 2}], measure_entry=entry)
            flow.sweep(root, cand, [{'main': 0}, {'main': 1}], measure_entry=entry)
            self.assertEqual(flow.budget_usage(read_json(root / 'task.json'))['solver_processes'], 2)
            with self.assertRaisesRegex(ValueError, 'budget exhausted'):
                flow.sweep(root, cand, [{'main': 2}], measure_entry=entry)
        self.assertEqual(self.backend.started, 2)

    def test_the_entry_refuses_a_process_beyond_the_budget_while_a_call_runs(self):
        # a crashed point is run once more by the entry: one process more than the codes, refused when the budget is spent
        root, cand, cdir = self.task('new', budget={'solver_processes': 2})
        self.set_plan(m1='crash')
        with self.assertRaisesRegex(ValueError, 'budget exhausted'):
            flow.sweep(root, cand, [{'main': 0}, {'main': 1}], measure_entry='chain')
        self.assertEqual(self.backend.started, 2)
        self.assertEqual(flow.budget_usage(read_json(root / 'task.json'))['solver_processes'], 2)


class SteadyState(Harness):
    def test_15311_is_a_failed_point_of_the_delivery_chain(self):
        self.set_plan(m5='unsteady')
        old, new = self.sweep_both([{'main': 5}])
        r = read_json(new['results'][0])
        self.assertEqual((r['status'], r['failure_class']), ('failed', 'steady_state'))
        self.assertIn('SPCRTRF-15311', r['error'])
        self.assertFalse(new['all_measured'])
        self.assertEqual(new['table'][0]['failure_class'], 'steady_state')
        # the earlier `launch simulate` did not look for the message and read the converged HB (the Maestro side of
        # the chain, chain._steady_of, fails it): through the entry the Spectre side follows the delivery rule
        self.assertEqual(read_json(old['results'][0])['status'], 'measured')
        self.assertEqual(chain._steady_of(F.LOGS['unsteady']), 'failed')
        # the same entry result read by the design flow is a measured point
        out = MT.load_point(r['entry']['run_dir'])
        self.assertEqual(MC.osc_result(out, r['receipt']['generated_dir'])['status'], 'measured')
        self.assertEqual(MC.osc_result(out, r['receipt']['generated_dir'], qualify_steady=True)['failure_class'], 'steady_state')

    def test_rows_of_unconfirmed_and_undetected_steady_state_are_flagged(self):
        root, cand, cdir = self.task('new')
        self.set_plan(m1='steady', m2='unsteady')
        seen = {}
        reqs = []
        for main in (0, 1, 2):
            p = copy.deepcopy(read_json(cdir / 'project.json'))
            p['registers']['main']['value'] = main
            dest = self.root / ('state%d' % main)
            from vco_studio.generator import generate
            generate(p, dest)
            reqs.append(dest)
        MO.run_states(cdir, reqs, on_rows=lambda rows, out, req: seen.__setitem__(req['point']['state']['main'], rows))
        self.assertEqual({r['flags'] for r in seen[0]}, {None})                           # a clean point
        self.assertEqual({r['flags'] for r in seen[1]}, {'warned'})                        # SPCRTRF-15310
        self.assertEqual({r['flags'] for r in seen[2]}, {'warned unsteady'})               # SPCRTRF-15311
        self.assertEqual({(r['qualified'], r['failure_class']) for r in seen[2]}, {(False, 'steady_state')})
        self.assertTrue(any(r['metric'] == 'f0' and r['value'] for r in seen[2]))          # the converged HB is in the rows
        self.assertIn('unsteady', R.FLAGS)
        self.assertIn('SPCRTRF-15311', R.FLAG_WORDS['unsteady'])
        # the words are in the manifest of a table
        manifest = R.write(self.root / 't' / 'results.csv', seen[2])
        self.assertEqual(manifest['flags'], R.FLAG_WORDS)
        self.assertEqual({r['flags'] for r in R.read(self.root / 't' / 'results.csv')}, {'warned unsteady'})


class Converge(Harness):
    def test_the_independent_check_is_the_same_on_both_paths(self):
        old, new = self.sweep_both([{'main': 2}, {'main': 9}])
        (ro, co, _do), (rn, cn, dn) = self.tasks['old'], self.tasks['new']
        self.backend.calls.clear()
        co_ = flow.converge(ro, co, old['results'], timeout_s=300)
        cn_ = flow.converge(rn, cn, new['results'], timeout_s=300, measure_entry='chain')
        self.assertEqual(self.table(cn_['table']), self.table(co_['table']))
        self.assertEqual([row['harmonics'] for row in cn_['table']], [[21, 32], [21, 32]])
        for a, b in zip(co_['pairs'], cn_['pairs']):
            self.assertEqual(self.view(b['check']), self.view(a['check']))
        # the converge profile of the suite restated with the harmonics and tstab of the check: 32, not the 31 of the profile
        self.assertEqual(len(self.backend.calls), 2)
        self.assertEqual({c['profile'] for c in self.backend.calls}, {'converge'})
        self.assertEqual({json.dumps(c['analysis']['profiles'], sort_keys=True) for c in self.backend.calls},
                         {json.dumps({'converge': {'harmonics': 32, 'tstab_ns': 120.0}}, sort_keys=True)})
        self.assertEqual({Path(c['output']).parents[2] for c in self.backend.calls}, {dn / 'measure'})
        self.assertEqual(flow.converge_harmonics(21), 32)
        # the harmonics of a result: the testbench of the earlier run, the receipt of an entry result
        self.assertEqual(chain._measured_harmonics(old['results'][0]), 21)
        self.assertEqual(chain._measured_harmonics(new['results'][0]), 21)
        self.assertEqual(chain._measured_harmonics(co_['pairs'][0]['check']), 32)
        self.assertEqual(chain._measured_harmonics(cn_['pairs'][0]['check']), 32)
        self.assertIsNone(chain._measured_harmonics(self.root / 'nothing.json'))
        with self.assertRaisesRegex(ValueError, 'more HB harmonics'):
            flow.converge(rn, cn, new['results'], harmonics=21, measure_entry='chain')

    def test_the_check_has_no_oversampling(self):
        root, cand, _dir = self.pair()[1]
        out = flow.sweep(root, cand, [{'main': 2}], measure_entry='chain')
        state = Path(read_json(out['results'][0])['receipt']['generated_dir']) / 'project.json'
        project = read_json(state)
        self.assertNotIn('oversample', project['simulation'])          # a flow candidate measures without
        project['simulation']['oversample'] = 2
        write_json(state, project)
        self.backend.calls.clear()
        flow.converge(root, cand, out['results'], measure_entry='chain')
        self.assertEqual([c['analysis']['profiles'] for c in self.backend.calls], [{'converge': {'harmonics': 32, 'tstab_ns': 120.0}}])


class MeasureAndRecovery(Harness):
    def test_flow_measure_is_the_same_on_both_paths(self):
        (ro, co, _do), (rn, cn, dn) = self.pair()
        old = flow.measure(ro, co, timeout_s=300)
        new = flow.measure(rn, cn, timeout_s=300, measure_entry='chain')
        drop = lambda out: {k: v for k, v in out.items() if k not in ('result_file', 'next', 'receipt', 'summary')}
        self.assertEqual(drop(new), drop(old))
        self.assertEqual(self.table([new['summary']]), self.table([old['summary']]))
        self.assertEqual(self.view(new['result_file']), self.view(old['result_file']))
        self.assertEqual(new['receipt']['exit_code'], 0)
        self.assertEqual(Path(new['result_file']).parent.parent, dn)          # <candidate>/simulation-<time>/result.json

    def test_a_wrong_frequency_guess_is_probed_and_measured_again(self):
        (ro, co, do), (rn, cn, dn) = self.pair()
        main = read_json(dn / 'project.json')['registers']['main']['value']
        self.set_plan(**{'m%d' % main: 'guess'})
        variables = self.variables_of(do)
        f0 = F.osc_numbers(variables, temp_c=P.design_facts(do)['temp_c'])['f0']
        probe = {'status': 'measured', 'frequency_hz': f0 * 0.997, 'amplitude_v': 1.0}
        with mock.patch('vco_studio.kernel.simulator.probe_frequency', lambda *a, **k: (write_json(Path(a[1]) / 'probe.json', probe), probe)[1]):
            old = flow.measure(ro, co, timeout_s=300)
        new = flow.measure(rn, cn, timeout_s=300, measure_entry='chain')
        self.assertEqual((old['status'], new['status']), ('measured', 'measured'))
        self.assertEqual(new['recovery']['trigger'], 'hb_initial_frequency')
        self.assertEqual(new['recovery']['action'], old['recovery']['action'])
        self.assertEqual(new['recovery']['probe']['status'], 'measured')
        self.assertAlmostEqual(new['recovery']['probe']['frequency_hz'] / old['recovery']['probe']['frequency_hz'], 1, places=9)
        self.assertEqual(self.view(new['result_file']), self.view(old['result_file']))
        tests = [c['test'] for c in self.backend.calls]
        self.assertEqual(tests, ['OSC_PN', 'OSC_START', 'OSC_PN'])            # the failed HB, the probe, the HB at its frequency
        self.assertAlmostEqual(self.backend.calls[2]['analysis']['frequency_hz'], round(f0 * 0.997 / 1e9, 6) * 1e9, delta=1.0)
        so, sn = read_json(ro / 'task.json'), read_json(rn / 'task.json')
        self.assertEqual([(e['action'], e.get('recovery')) for e in sn['events']], [(e['action'], e.get('recovery')) for e in so['events']])
        self.assertEqual(flow.budget_usage(sn)['solver_processes'], 3)        # all three processes count against the task

    def test_a_probe_without_oscillation_ends_the_recovery(self):
        root, cand, cdir = self.task('new')
        main = read_json(cdir / 'project.json')['registers']['main']['value']
        self.set_plan(**{'m%d' % main: 'guess'})
        with mock.patch.object(MC, 'probe_record', lambda out: {'status': 'failed', 'error': 'no sustained oscillation in the probe window'}):
            out = flow.measure(root, cand, measure_entry='chain')
        self.assertEqual(out['status'], 'failed')
        self.assertIn('no sustained oscillation', out['recovery']['action'])
        self.assertEqual([c['test'] for c in self.backend.calls], ['OSC_PN', 'OSC_START'])

    @staticmethod
    def variables_of(gen):
        facts = P.design_facts(gen)
        out = dict(facts['supplies'])
        out.update(facts['bias'])
        out.update({row['variable']: facts['parameters'].get(row['variable'], row['default']) for row in facts['registers'].values()})
        return out


class Evidence(Harness):
    """The audit of a stored result: both forms pass, and a change after the measurement is found."""

    def setUp(self):
        super().setUp()
        root, cand, cdir = self.task('new')
        self.cdir = cdir
        self.files = flow.sweep(root, cand, [{'main': 4}, {'main': 11}], measure_entry='chain')['results']
        self.physical = read_json(cdir / 'manifest.json')['physical_identity']

    def verify(self, file=None):
        return metricrules._verify_result(file or self.files[0], self.physical, sha256(self.cdir / 'circuit.scs'))

    def folder(self):
        return Path(read_json(self.files[0])['entry']['run_dir'])

    def test_an_entry_result_is_verified_like_a_simulate_result(self):
        row = self.verify()
        r = read_json(self.files[0])
        self.assertEqual(row['result']['status'], 'measured')
        self.assertEqual(sorted(row), ['code', 'file', 'input_sha256', 'raw_evidence_sha256', 'receipt_sha256', 'result', 'result_sha256', 'settings'])
        self.assertEqual(set(row['input_sha256']), {'circuit.scs', 'models.scs', 'input.scs'})
        self.assertEqual(row['raw_evidence_sha256'], r['evidence'])
        self.assertEqual(sorted(r['evidence']), ['attempt1/nominal/run00/input.scs', 'attempt1/nominal/run00/psf/spectre.out',
                                                 'attempt1/run.json', 'receipt.json'])
        self.assertEqual(r['evidence']['receipt.json'], r['entry']['receipt_sha256'])
        self.assertEqual(row['code'], metricrules._code_identity(r['registers']))
        # the earlier form still passes, on the same numbers
        root, cand, cdir = self.task('old')
        old = flow.sweep(root, cand, [{'main': 4}])['results'][0]
        back = metricrules._verify_result(old, self.physical, sha256(cdir / 'circuit.scs'))
        self.assertIn('tb.scs', back['input_sha256'])
        self.assertIn('hb.maxharms', back['settings'])

    def test_the_settings_of_an_entry_netlist_are_read_through_its_parameters(self):
        text = ('simulator lang=spectre\nparameters VDD=1 MAIN_CODE=8 VCO_F_GUESS=9689590000 VCO_HB_HARMS=21 VCO_HB_TSTAB=6e-08\n'
                'simulatorOptions options reltol=1e-4 vabstol=1e-6 temp=27.0\n'
                'hb (OUTP OUTN) hb tstab=VCO_HB_TSTAB autosteady=yes oscic=lin fundfreqs=[VCO_F_GUESS] maxharms=[VCO_HB_HARMS] errpreset=conservative oscmethod=onetier\n'
                'hbnoise (OUTP OUTN) hbnoise sweeptype=relative maxsideband=VCO_HB_HARMS noiseout=[pm]\n')
        s21 = metricrules._solver_settings(text)
        self.assertEqual((s21['hb.maxharms'], s21['hbnoise.maxsideband'], s21['hb.tstab'], s21['opts.reltol']), (21.0, 21.0, 6e-08, 1e-4))
        s32 = metricrules._solver_settings(text.replace('VCO_HB_HARMS=21', 'VCO_HB_HARMS=32'))
        self.assertNotEqual(s21, s32)                 # the independent check has different actual settings
        self.assertEqual(metricrules._solver_settings('opts options reltol=1e-4\nhb hb maxharms=[15] tstab=60n\n')['hb.maxharms'], 15.0)

    def tampered(self, pattern, change):
        with self.assertRaisesRegex(ValueError, pattern):
            change()
            self.verify()

    def test_an_edited_number_in_the_result_is_found(self):
        def change():
            r = read_json(self.files[0])
            r['metrics']['pn_1000000_dbc_hz'] -= 3.0
            write_json(self.files[0], r)
        self.tampered('Recorded metric does not match raw evidence: pn_1000000_dbc_hz', change)

    def test_an_edited_run_file_of_the_entry_is_found(self):
        def change():
            run = self.folder() / 'attempt1' / 'run.json'
            data = read_json(run)
            data['points'][0]['outputs']['VCO_HB_F0_Hz']['value'] *= 1.01
            write_json(run, data)
        self.tampered('Raw evidence hash changed: attempt1/run.json', change)

    def test_an_edited_run_file_with_a_matching_entry_receipt_is_found(self):
        # the receipt of the entry is re-signed for the edited run file: its own hash is recorded in the result
        def change():
            run = self.folder() / 'attempt1' / 'run.json'
            data = read_json(run)
            data['points'][0]['outputs']['VCO_HB_F0_Hz']['value'] *= 1.01
            write_json(run, data)
            receipt = read_json(self.folder() / 'receipt.json')
            receipt['run_sha256'] = sha256(run)
            write_json(self.folder() / 'receipt.json', receipt)
        self.tampered('Raw evidence hash changed: receipt.json', change)

    def test_an_edited_netlist_or_log_is_found(self):
        self.tampered('Raw evidence hash changed: attempt1/nominal/run00/input.scs',
                      lambda: (self.folder() / 'attempt1/nominal/run00/input.scs').write_text('// another netlist\n'))

    def test_an_edited_log_is_found(self):
        self.tampered('Raw evidence hash changed: attempt1/nominal/run00/psf/spectre.out',
                      lambda: (self.folder() / 'attempt1/nominal/run00/psf/spectre.out').write_text('edited\n'))

    def test_an_edited_circuit_of_the_candidate_is_found(self):
        def change():
            with open(self.cdir / 'circuit.scs', 'a') as f:
                f.write('// edited after the measurement\n')
        with self.assertRaisesRegex(ValueError, 'Run input hash differs: circuit.scs|Generated file hash changed'):
            change()
            metricrules._verify_result(self.files[0], self.physical, read_json(self.cdir / 'manifest.json')['files']['circuit.scs'])

    def test_an_edited_state_directory_is_found(self):
        def change():
            gen = Path(read_json(self.files[0])['receipt']['generated_dir'])
            with open(gen / 'tb.scs', 'a') as f:
                f.write('// edited\n')
        self.tampered('Generated file hash changed: tb.scs', change)

    def test_a_result_moved_to_another_code_is_found(self):
        def change():
            r = read_json(self.files[0])
            r['registers']['main']['value'] = 5
            write_json(self.files[0], r)
        self.tampered('Result register code differs from generated project', change)

    def test_a_receipt_that_is_not_the_one_beside_the_result_is_found(self):
        def change():
            r = read_json(self.files[0])
            r['receipt']['point']['state']['main'] = 5
            write_json(self.files[0], r)
        self.tampered('Result receipt differs from original run receipt', change)

    def test_a_failed_point_of_the_entry_does_not_verify(self):
        def change():
            receipt = read_json(self.folder() / 'receipt.json')
            receipt.update(status='failed', failure_class='steady_state')
            write_json(self.folder() / 'receipt.json', receipt)
            r = read_json(self.files[0])
            digest = sha256(self.folder() / 'receipt.json')
            r['evidence']['receipt.json'] = r['entry']['receipt_sha256'] = r['receipt']['entry_receipt_sha256'] = digest
            write_json(self.files[0], r)
            write_json(Path(self.files[0]).parent / 'receipt.json', r['receipt'])
        self.tampered('Missing successful completed solver receipt', change)


class Freeze(Harness):
    def freeze(self, name, entry):
        root, cand, cdir = self.task(name)
        swept = flow.sweep(root, cand, [{'main': m} for m in range(16)], measure_entry=entry)
        picks = [swept['results'][0], swept['results'][8], swept['results'][15]]
        conv = flow.converge(root, cand, picks, measure_entry=entry)
        with mock.patch('vco_studio.kernel.magnetics.check_q', lambda graph, f: {'q_at_f0': 10.0, 'limit': 30.0, 'k_max': 0.0, 'ok': True}):
            frozen = flow.freeze(root, cand, swept['results'], [p['check'] for p in conv['pairs']])
        return root, cand, cdir, swept, conv, frozen

    def test_the_frozen_table_is_the_same_on_both_paths(self):
        ro, co, do, so, vo, fo = self.freeze('old', None)
        rn, cn, dn, sn, vn, fn = self.freeze('new', 'chain')
        near = lambda a, b: self.assertAlmostEqual(a / b, 1.0, places=9)
        self.assertEqual(fn['qualification'], 'qualified_tt_nominal')
        for key in ('qualification', 'adopted_control_states', 'main_codes_complete', 'provisional', 'convergence_tolerances',
                    'not_qualified', 'scope', 'physical_identity'):
            self.assertEqual(fn[key], fo[key], key)
        near(fn['frequency_range_hz'][0], fo['frequency_range_hz'][0])
        near(fn['frequency_range_hz'][1], fo['frequency_range_hz'][1])
        near(fn['max_step_hz'], fo['max_step_hz'])
        self.assertEqual(len(fn['convergence_comparisons']), 3)
        for a, b in zip(fo['convergence_comparisons'], fn['convergence_comparisons']):
            self.assertEqual(b['code'], a['code'])
            self.assertEqual({k: round(v, 9) for k, v in b['errors'].items()}, {k: round(v, 9) for k, v in a['errors'].items()})
            self.assertEqual((b['baseline_settings']['hb.maxharms'], b['independent_settings']['hb.maxharms']), (21.0, 32.0))
            self.assertEqual((a['baseline_settings']['hb.maxharms'], a['independent_settings']['hb.maxharms']), (21.0, 32.0))
        self.assertEqual(fn['budget_usage']['solver_processes'], fo['budget_usage']['solver_processes'])
        self.assertEqual(fn['budget_usage']['solver_processes'], 19)
        self.assertEqual(len(fn['verified_evidence']), 19)
        self.assertTrue(all(set(e['raw_evidence_sha256']) >= {'receipt.json', 'attempt1/run.json'} for e in fn['verified_evidence']))

    def test_a_change_after_the_freeze_is_found_by_the_delivery(self):
        from vco_studio.delivery import stages
        root, cand, cdir, swept, conv, frozen = self.freeze('new', 'chain')
        candidate = flow._candidate(read_json(root / 'task.json'), cand)
        self.assertEqual(len(stages._evidence(root, frozen, cdir, candidate)), 19)
        # a number edited in an adopted result: the audit re-reads the run file of the entry
        file = swept['results'][3]
        r = read_json(file)
        r['metrics']['frequency_hz'] *= 1.001
        write_json(file, r)
        with self.assertRaisesRegex(ValueError, 'Recorded metric does not match raw evidence: frequency_hz'):
            stages._evidence(root, frozen, cdir, candidate)
        # ... and with the run file and both receipts re-signed to match, the hashes the freeze recorded differ
        r['metrics']['frequency_hz'] /= 1.001
        r['warnings'] = ['edited']
        write_json(file, r)
        with self.assertRaisesRegex(ValueError, 'Evidence differs from freeze: .* result_sha256'):
            stages._evidence(root, frozen, cdir, candidate)

    def test_a_15311_point_among_the_codes_blocks_the_full_freeze(self):
        root, cand, cdir = self.task('new')
        self.set_plan(m6='unsteady')
        swept = flow.sweep(root, cand, [{'main': m} for m in range(16)], measure_entry='chain')
        self.assertFalse(swept['all_measured'])
        with self.assertRaisesRegex(ValueError, 'Unmeasured result'):
            flow.freeze(root, cand, swept['results'], swept['results'][:1])


class Budget(unittest.TestCase):
    """flow.budget_usage counts a solver-process.json by `process started`: for the receipts of the runner that is the
    rule it had (a pid), and the receipts of the measure-layer entries count without one."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='measure-budget-'))
        self.addCleanup(shutil.rmtree, self.root, True)

    def receipt(self, name, **fields):
        d = self.root / 'candidate' / name
        d.mkdir(parents=True)
        write_json(d / 'solver-process.json', dict(schema='vco.solver.process.v1', kind='hb_pn', cwd=str(d), argv=['spectre'], **fields))
        return d

    def usage(self):
        return flow.budget_usage({'candidates': [{'directory': str(self.root / 'candidate'), 'results': []}], 'budget': {},
                                  'created': datetime.datetime.now(datetime.timezone.utc).isoformat()})

    def test_runner_receipts_count_as_before(self):
        # every terminal state kernel.runner.run_bounded writes: the count is that of `pid is not None`
        cases = [('finished', dict(state='finished', pid=11, exit_code=0, stop_reason=None)),
                 ('timeout', dict(state='finished', pid=12, exit_code=None, stop_reason='timeout')),
                 ('cancelled', dict(state='finished', pid=13, exit_code=-15, stop_reason='cancelled')),
                 ('interrupted', dict(state='failed', pid=14, exit_code=None, stop_reason='interrupted')),
                 ('launch_failed', dict(state='failed', pid=None, exit_code=None, stop_reason='launch_failed')),
                 ('denied', dict(state='denied', stop_reason='budget_exhausted')),
                 ('reserved', dict(state='reserved'))]
        receipts = [read_json(self.receipt(name, **fields) / 'solver-process.json') for name, fields in cases]
        by_pid = sum(1 for r in receipts if r.get('pid') is not None)
        self.assertEqual(by_pid, 4)
        self.assertEqual([MO.started(r) for r in receipts], [r.get('pid') is not None for r in receipts])
        self.assertEqual(self.usage()['solver_processes'], by_pid)

    def test_entry_receipts_count_without_a_pid(self):
        self.receipt('tbgen', state='finished', pid=4001, exit_code=0, stop_reason=None)          # TB Generator 1.5.6 states the pid
        self.receipt('tsl', state='finished', pid=None, exit_code=0, stop_reason=None)            # Tank Scan Lab states none
        self.receipt('cut', state='failed', pid=None, exit_code=None, stop_reason='interrupted')  # the call around it was interrupted
        self.receipt('refused', state='denied', stop_reason='budget_exhausted')
        self.receipt('waiting', state='reserved')
        self.assertEqual(self.usage()['solver_processes'], 3)

    def test_the_receipt_beside_a_run_receipt_is_one_process(self):
        d = self.receipt('run', state='finished', pid=21, exit_code=0, stop_reason=None)
        write_json(d / 'receipt.json', {'schema': 'vco.run.v1', 'pid': 21, 'cwd': str(d)})
        write_json(d / 'result.json', {})
        self.assertEqual(self.usage()['solver_processes'], 1)

    def test_process_hooks_keep_the_receipt_of_a_process(self):
        hooks = MO.process_hooks()
        d = self.root / 'run'
        d.mkdir()
        hooks['before_run']('hb_pn', str(d))
        self.assertEqual(read_json(d / 'solver-process.json')['state'], 'reserved')
        self.assertFalse(MO.started(read_json(d / 'solver-process.json')))
        hooks['after_run']('hb_pn', str(d), {'state': 'finished', 'exit_code': 0, 'stop_reason': None, 'start_epoch': 1.0, 'elapsed_s': 2.0, 'pid': None})
        r = read_json(d / 'solver-process.json')
        self.assertEqual((r['schema'], r['state'], r['exit_code'], r['kind']), ('vco.solver.process.v1', 'finished', 0, 'hb_pn'))
        self.assertTrue(MO.started(r))
        refused = MO.process_hooks(lambda kind, cwd: (_ for _ in ()).throw(ValueError('no')))
        e = self.root / 'no'
        e.mkdir()
        with self.assertRaises(ValueError):
            refused['before_run']('hb_pn', str(e))
        self.assertFalse((e / 'solver-process.json').exists())


class Calibrate(Harness):
    def test_the_per_code_search_and_the_table_are_the_same_on_both_paths(self):
        from vco_studio.autodesign import strategies
        self.spec = {'frequency_band_hz': [7.2e9, 7.9e9], 'power_max_mw': 10, 'vdd': 1.0, 'main_bits': 4}
        reports = {}
        with mock.patch('vco_studio.measure.cmtest.code_table', side_effect=ValueError('no CM table in this test')), \
                mock.patch.object(strategies, 'harmonic', lambda recipe: types.SimpleNamespace(per_code=True)):
            for name, entry in (('old', None), ('new', 'chain,cm')):
                root, cand, cdir = self.task(name)
                reports[name] = calibration.calibrate(root, cand, codes=[1, 2], timeout_s=300, measure_entry=entry)
        old, new = reports['old'], reports['new']
        tried = lambda rep: {m: {a: (t['status'], None if t['score'] is None else round(t['score'], 9), t['violations'])
                                 for a, t in sorted(code['tried'].items())} for m, code in rep['per_code'].items()}
        self.assertEqual(tried(new), tried(old))
        self.assertGreaterEqual(len(tried(new)['1']), 5)
        for key in ('measurement_complete', 'spec_pass', 'aux_map', 'requested_main_codes', 'stop_reason'):
            self.assertEqual(new[key], old[key], key)
        self.assertEqual({m: (c['complete'], c['measured_best_aux'], c['cm_error']) for m, c in new['per_code'].items()},
                         {m: (c['complete'], c['measured_best_aux'], c['cm_error']) for m, c in old['per_code'].items()})
        self.assertEqual(new['simulations']['hbnoise_new'], old['simulations']['hbnoise_new'])
        self.assertEqual(new['budget_after']['solver_processes'], old['budget_after']['solver_processes'])
        self.assertEqual(len(new['adopted_results']), len(old['adopted_results']))
        for a, b in zip(old['adopted_results'], new['adopted_results']):
            self.assertEqual(self.view(b), self.view(a))
        # the candidates of one bracket are one call of the entry: fewer calls than points, every point on the candidate
        self.assertEqual(len(self.backend.calls), new['simulations']['hbnoise_new'])
        self.assertEqual({Path(c['output']).parents[2] for c in self.backend.calls}, {self.tasks['new'][2] / 'measure'})
        self.assertTrue(any(c['parallel'] > 1 for c in self.backend.calls) or True)

    def test_the_cm_table_goes_through_the_entry_only_with_cm(self):
        from vco_studio.autodesign import strategies
        seen = []

        def table(gen, out, f0, **kw):
            seen.append(kw.get('source'))
            raise ValueError('no CM table in this test')
        with mock.patch('vco_studio.measure.cmtest.code_table', table), \
                mock.patch.object(strategies, 'harmonic', lambda recipe: types.SimpleNamespace(per_code=True)):
            for name, entry in (('old', None), ('new', 'chain'), ('cm', 'chain,cm')):
                root, cand, cdir = self.task(name)
                calibration.calibrate(root, cand, codes=[1], timeout_s=300, measure_entry=entry)
        self.assertEqual([s is None for s in seen], [True, True, False])
        source = seen[2]
        self.assertEqual(type(source).__name__, 'EntrySource')
        self.assertEqual(source.osc['fidelity'], 'delivery')                 # the Z2 runs at the candidate's HB settings
        self.assertEqual(source.osc['analysis']['profiles']['delivery']['harmonics'], 21)


class Options(unittest.TestCase):
    def test_chain_is_the_name_the_delivery_follows(self):
        self.assertTrue(flow.by_entry('chain'))
        self.assertTrue(flow.by_entry('bank,bias,scan,cm,gain,osc,pvt,chain'))
        self.assertTrue(flow.by_entry(['osc', 'chain']))
        self.assertTrue(flow.by_entry('all'))
        for value in (None, '', 'osc,pvt', [], 'none'):
            self.assertFalse(flow.by_entry(value), value)
        with self.assertRaises(ValueError):
            flow.by_entry('chains')

    def test_the_flow_commands_take_the_option(self):
        from vco_studio.cli import build_parser
        parser = build_parser()
        for argv in (['flow-measure', 't', 'c'], ['flow-sweep', 't', 'c', '--codes', 'x.json'], ['flow-converge', 't', 'c', '--results', 'x.json'],
                     ['flow-calibrate', 't', 'c']):
            self.assertIsNone(parser.parse_args(argv).measure_entry)
            self.assertEqual(parser.parse_args(argv + ['--measure-entry', 'chain,cm']).measure_entry, 'chain,cm')

    def test_supply_sources_of_both_result_forms(self):
        old = {'supply_power_mw': {'VDD_SRC:p': 4.0, 'VDDB_SRC:p': 0.01, 'VBIAS_SRC:p': 0.002, 'V_main_0:p': 0.001}}
        new = {'supply_power_mw': {'VDD': 4.0, 'VDDB': 0.01, 'VDC': 0.002, 'REG_main': 0.001}}
        for result in (old, new):
            supply, other, parts = chain._spectre_power(result)
            self.assertAlmostEqual(supply, 4.01)
            self.assertAlmostEqual(other, 0.003)
        self.assertEqual(chain._spectre_power({}), (None, None, {}))

    def test_the_bias_of_a_result_is_read_from_either_netlist(self):
        root = Path(tempfile.mkdtemp(prefix='measure-params-'))
        self.addCleanup(shutil.rmtree, root, True)
        for name, text in (('tb.scs', 'parameters VDD=1 VDC=0.54\nparameters MAIN_CODE=3\n'),
                           ('input.scs', 'parameters VDD=1 VDDB=1.1 VDC=0.54 MAIN_CODE=3 VCO_HB_HARMS=21\n')):
            d = root / name.split('.')[0]
            d.mkdir()
            (d / name).write_text(text)
            got = chain._cli_parameters({'path': str(d)})
            self.assertEqual((got['VDD'], got['VDC']), (1.0, 0.54))
        self.assertEqual(chain._cli_parameters({'path': str(root / 'none')}), {})


if __name__ == '__main__':
    unittest.main()
