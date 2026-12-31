"""The measurements of the design steps (autosize.Executor.measure / prefetch / the start-up probe) and of the PVT grid as
points of the OSC tests (measure.tb.run_tests), with the policies the executor adds to them.

The real run_tests (plan, keys, cache, ledger callbacks, rows) on real generated directories of a bundled structure;
only the TB Generator is replaced: its request builder, and its Spectre back end by one that reads the numbers of a
fictional circuit (measure_fakes.OscBackend).  Nothing here is measured evidence."""
import fixture_env  # noqa: F401 - test bindings, no user site
from fixture_env import needs_packs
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
from vco_studio.autodesign import autosize as A, pvtdesign as PV  # noqa: E402
from vco_studio.kernel.catalog import default_project  # noqa: E402
from vco_studio.kernel.common import read_json  # noqa: E402
from vco_studio.kernel.solver_budget import BudgetExhausted  # noqa: E402
from vco_studio.measure import flow_records as FR, points as P, tb as MT  # noqa: E402

TBGEN = {'tool': 'vco-tb-generator', 'version': '1.5.8', 'commit': 'abc', 'root': '/nonexistent/tbgen'}
TSL = {'tool': 'tank-scan-lab', 'version': '1.3', 'entry_sha256': 'e' * 64, 'root': '/nonexistent/tsl', 'commit': None}
FLOW_KEYS = ('status', 'error', 'failure_class', 'registers', 'warnings', 'graph_hash', 'physical_identity', 'conditions',
             'balance_1f', 'noise_contributors_1m', 'qualification', 'guess_failure')


class Harness(unittest.TestCase):
    """Executors on generated directories of hegazi/tail (a main and an aux register, a bias voltage)."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='measure-osc-'))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.plan = {}                 # main code -> what the successive solver runs at that code do (measure_fakes.LOGS)
        self.seen = {}
        self.backend = F.OscBackend(behave=lambda test, variables, request, n: self.what(variables))
        fake = types.SimpleNamespace(to_spec=F.to_spec, run=self.backend)
        for target, value in (('vco_studio.measure.tb.base_request', lambda design_dir, workspace, **k: F.request_of(P.design_facts(design_dir))),
                              ('vco_studio.measure.tools.identity', lambda tool: dict(TBGEN if tool == 'tbgen' else TSL)),
                              ('vco_studio.measure.tools.module', lambda tool, name=None: fake)):
            patcher = mock.patch(target, value)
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

    def executor(self, budget=16, **kw):
        self.n += 1
        ex = A.Executor(self.root / ('w%d' % self.n), budget, lock_command=[], **kw)
        self.addCleanup(self.finish, ex)
        ex.cell = {}
        self.log = []
        ex.log = self.log.append
        self.seen = {}
        return ex

    @staticmethod
    def finish(ex):
        """Wait for the points the executor started ahead and nobody took. A call left behind would look up the solver only
        when the next test has put its own in place, and add its runs to the count of that test."""
        pool = ex._rt().pool
        if pool is not None:
            pool.shutdown(wait=True)

    def at(self, main, aux=None, guess=None, project=None):
        return A._set_code(project or self.project, main=main, aux=aux, guess_hz=guess)

    def flow_view(self, r):
        """What the flow reads of a result (the directory names differ between two executors)."""
        out = {k: r.get(k) for k in FLOW_KEYS}
        out['error'] = (out['error'] or '').split('; see ')[0] or None
        out['metrics'] = {k: (round(v, 9) if isinstance(v, float) else v) for k, v in (r.get('metrics') or {}).items()}
        out['label'], out['generated'] = r.get('_label'), Path(r['_generated']).name
        return out

    def hb_rows(self, ex):
        with open(ex.workdir / 'evidence' / 'hb.csv') as f:
            rows = list(csv.DictReader(f))
        drop = ('result', 'time', 'dc_power_mw')
        return [{k: (v.split('; see ')[0] if k == 'error' else v) for k, v in row.items() if k not in drop} for row in rows]


class FlowRecords(unittest.TestCase):
    def test_probe_record_and_guess_failure(self):
        self.assertTrue(FR.guess_failure({'error': 'Solver exited 1; see x'}, 'the initial frequency is not close to osc frequency'))
        self.assertFalse(FR.guess_failure({'error': 'No oscillation'}, 'the initial frequency is not close to osc frequency'))
        self.assertFalse(FR.guess_failure({'error': 'Solver exited 1; see x', 'entry': {'log': '/nonexistent/log'}}))

    def test_the_large_signal_z2_of_a_point_failed_only_for_steady_state_is_read(self):
        rows = [{'metric': 'f0', 'value': 9.1e9, 'qual': {}}, {'metric': 'amp_diff_peak', 'value': 1.2, 'qual': {}},
                {'metric': 'z2', 'value': 47.0, 'qual': {'part': 'mag', 'mode': 'cm'}}, {'metric': 'z2', 'value': 12.0, 'qual': {'part': 'phase', 'mode': 'cm'}}]
        late = {'points': [{'status': 'failed', 'failure_class': 'steady_state', 'run_dir': '/r'}], 'rows': rows}
        self.assertTrue(FR.unsteady(late['points'][0]))
        z = FR.z2_record(late)
        self.assertEqual((z['f0_hz'], z['z2_ohm'], z['z2_phase_deg'], z['mode']), (9.1e9, 47.0, 12.0, 'cm'))
        for cls in ('no_oscillation', 'timeout', 'solver_error'):
            with self.assertRaises(FR.RecordError):
                FR.z2_record({'points': [{'status': 'failed', 'failure_class': cls, 'run_dir': '/r'}], 'rows': rows})

    def test_own_point_states_everything_the_directory_netlists(self):
        point = P.own_point(F.facts(f_guess_hz=9.1e9))
        self.assertEqual(point, {'state': {'main': 10, 'aux': 8, 'bias': {'VDC': 0.54}},
                                 'condition': {'temp_c': 27.0, 'supplies': {'VDD': 1.0, 'VDDB': 1.0}}, 'f_hz': 9.1e9})


if __name__ == '__main__':
    unittest.main()
