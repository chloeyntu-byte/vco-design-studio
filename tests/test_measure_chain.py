"""The measurements of the delivery flow (flow-measure, flow-sweep, flow-converge, flow-calibrate) as points of the OSC_PN
test on the candidate directory (measure.osc.run_states), the audit of a stored result (metricrules._verify_result: the
results of the flow and those of `launch simulate`, which frozen tasks hold), the task budget by started processes,
and the steady-state flags of the rows.

Real code on real generated directories of a bundled structure (hegazi/tail, demo process); the TB Generator is replaced
by a back end that reads the numbers of a fictional circuit (measure_fakes.OscBackend).  Nothing here is measured
evidence."""
import fixture_env  # noqa: F401 - test bindings, no user site
from fixture_env import needs_packs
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
from vco_studio.delivery import chain, flow  # noqa: E402
from vco_studio.kernel.catalog import default_project  # noqa: E402
from vco_studio.kernel.common import read_json, sha256, write_json  # noqa: E402
from vco_studio.delivery import calibration  # noqa: E402
from vco_studio.measure import flow_records as FR, metricrules, osc as MO, points as P, results as R, tb as MT  # noqa: E402

TBGEN = {'tool': 'vco-tb-generator', 'version': '1.5.8', 'commit': 'abc', 'root': '/nonexistent/tbgen'}
OFFSETS = (10000, 100000, 1000000, 10000000)


class Harness(unittest.TestCase):
    """Tasks with one candidate (hegazi/tail, the delivery harmonics)."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='measure-chain-'))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.plan_file = self.root / 'plan.json'
        self.plan = {}
        write_json(self.plan_file, {})
        self.backend = F.OscBackend(behave=self.behave)
        fake = types.SimpleNamespace(to_spec=F.to_spec, run=self.backend)
        for target, value in (('vco_studio.measure.tb.base_request', lambda design_dir, workspace, **k: F.request_of(P.design_facts(design_dir))),
                              ('vco_studio.measure.tools.identity', lambda tool: dict(TBGEN)),
                              ('vco_studio.measure.tools.module', lambda tool, name=None: fake)):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, {'VCO_SIM_PARALLEL': '3'})
        env.start()
        self.addCleanup(env.stop)
        self.project = default_project('hegazi', 'tail')
        self.spec = {'frequency_band_hz': [8.0e9, 11.0e9], 'power_max_mw': 10, 'vdd': 1.0, 'main_bits': 4}

    def set_plan(self, **plan):
        """What the solver runs at a main code do: {'m3': 'no_osc'} (keys of measure_fakes.LOGS)."""
        self.plan = {str(int(k[1:])): v for k, v in plan.items()}
        write_json(self.plan_file, self.plan)

    def behave(self, test, variables, request, n):
        what = self.plan.get(str(int(variables.get('MAIN_CODE', 0))), 'ok')
        if what == 'guess':
            # the HB fails while its frequency guess is far from the oscillation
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
        return root, row['id'], Path(row['directory'])

    def numbers(self, result_file):
        """The numbers of the fictional circuit at the state of a result."""
        facts = P.design_facts(read_json(result_file)['receipt']['generated_dir'])
        variables = dict(facts['supplies'])
        variables.update(facts['bias'])
        variables.update({row['variable']: facts['parameters'].get(row['variable'], row['default']) for row in facts['registers'].values()})
        return F.osc_numbers(variables, temp_c=facts['temp_c'])


class Budget(unittest.TestCase):
    """flow.budget_usage counts a solver-process.json by `process started`: for the receipts of the runner that is the
    same as `it has a pid`, and the receipts of the measure layer count without one."""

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

    def test_runner_receipts_count_by_their_pid(self):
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

    def test_receipts_of_the_measure_layer_count_without_a_pid(self):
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


class BothResultForms(unittest.TestCase):
    """A result of the flow and one of `launch simulate` name their sources and netlist differently."""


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
