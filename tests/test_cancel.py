"""A cancel ends the step that measures: it is never read as a failed measurement (kernel.runner.SolverInterrupted, exit
code 3). A cancelled call of the measure layer returns its points as `cancelled`; measure.*.ended() turns that into the cancel."""
import ast
import copy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fixture_env  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vco_studio.autodesign import autosize as A, pvtdesign as P  # noqa: E402
from vco_studio.catalog import default_project  # noqa: E402
from vco_studio.kernel.generator import generate  # noqa: E402
from vco_studio.kernel.runner import SolverInterrupted  # noqa: E402
from vco_studio.measure import cmtest, osc as MO, points as MP, scan as MS, tb as MT  # noqa: E402

STOPPED = {'status': 'cancelled', 'failure_class': 'cancelled', 'run_dir': '/r', 'cached': False}


def cancelled(*_a, **_k):
    return {'rows': [], 'points': [dict(STOPPED)], 'codes': [dict(STOPPED)], 'cancelled': True, 'processes': 1, 'tool': {},
            'supply_roles': {}, 'fixtures': {}}


class CancelledCalls(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='cancel-'))
        self.project = default_project('hegazi', 'tail')
        self.log = []
        self.ex = A.Executor(self.root / 'w', 16, lock_command=[], log=self.log.append)
        self.ex.cell = {'measure_entry': 'all'}
        for p in (mock.patch.object(MT, 'run_tests', cancelled), mock.patch.object(MS, 'scan', cancelled),
                  mock.patch.object(A, '_entry_tools', lambda *a: None),
                  mock.patch.object(A, 'scan_engine', lambda ex=None: 'tank-scan-lab')):
            p.start()
            self.addCleanup(p.stop)

    def generated(self, name='g'):
        generate(copy.deepcopy(self.project), self.root / name)
        return self.root / name

    def measured(self):
        return {'status': 'measured', '_generated': str(self.generated()), 'metrics': {'frequency_hz': 1e10}}

    def test_a_measurement_of_the_design_steps(self):
        with mock.patch.object(MT, 'plan', lambda d, t, pts, **k: [{'key': 'k', 'folder': str(self.root / 'w' / 'x'), 'cached': False}]):
            with self.assertRaises(SolverInterrupted):
                self.ex.measure(self.project, 'a', noise=False)
        self.assertEqual(self.ex.history, [])
        self.assertFalse(list(self.ex.workdir.glob('d*/sim/result.json')))

    def test_a_trial_of_the_bank_pretune(self):
        cell = {'pdk': 'demo_a', 'family': 'hegazi', 'variant': 'tail', 'f0_hz': 10e9, 'p_cap_mw': 5.0, 'tr_min': 0.3, 'main_bits': 4,
                'measure_entry': 'all'}
        search = lambda measure, s0, r0, *a, **k: (measure(s0, r0), [])                 # one trial at the starting values
        with mock.patch('vco_studio.measure.bankpre.search', search), self.assertRaises(SolverInterrupted):
            A._bank_pretune(self.ex, copy.deepcopy(self.project), cell, 'base')
        self.assertFalse(any('failed' in str(line) for line in self.log))

    def test_scan_loop_gain_cm_table_and_dc_power(self):
        with self.assertRaises(SolverInterrupted):
            A._scan(self.ex, copy.deepcopy(self.project), 0, 1e10, 'pre0-lo')
        r = self.measured()
        for call in (lambda: A._gain(self.ex, r, 'x'), lambda: A._cm_table(self.ex, r, 'x'),
                     lambda: self.ex.dc_power(dict(r, status='failed', entry={'test': 'OSC_HB'}))):
            with self.assertRaises(SolverInterrupted):
                call()

    def test_the_bias_replica_does_not_fall_back_to_the_fixed_bias(self):
        gen = self.generated()
        from vco_studio.kernel.common import read_json
        mirror = P.Mirror(self.ex, read_json(gen / 'project.json'), gen, workdir=self.root / 'm')
        with self.assertRaises(SolverInterrupted):
            mirror.curve('ss', 80, 0.95)

    def test_the_states_of_a_delivery_step(self):
        gen = self.generated()
        request = {'design': str(gen), 'generated': str(gen), 'test': 'OSC_PN', 'fidelity': 'delivery', 'analysis': {}, 'keep_raw': False,
                   'noise': True, 'point': {}, 'out': str(gen / 'measure')}
        with mock.patch.object(MO, 'request', lambda *a, **k: dict(request)), self.assertRaises(SolverInterrupted):
            MO.run_states(gen, [gen])
        self.assertFalse(list(gen.glob('simulation-*')))

    def test_a_cancel_beside_a_failure_wins(self):
        from vco_studio.kernel import runner

        def job(exc):
            def run():
                raise exc
            return run
        with mock.patch.object(runner, '_GATE', object()), self.assertRaises(SolverInterrupted):
            cmtest._together([job(RuntimeError('no curve')), job(SolverInterrupted('cancelled'))])


class Handlers(unittest.TestCase):
    """Every broad handler around a measurement lets the cancel pass."""
    MEASURING = {'measure', 'evaluate', 'condition', 'mirror_for', 'prefetch', 'prefetch_gain', 'bank_ac', 'code_table', 'run_tests', 'run_states',
                 'scan', 'z2', 'z2_return', 'z2_record', 'rerun', 'design', '_cm_run', '_trial_table', '_gain', '_gain_min', '_scan_entry',
                 '_dispatch', 'run_bounded', 'run', None}                    # None: the call of a computed function (a side step)
    # the evidence and status records; the entry itself, which returns the cancelled point; the Maestro back end, whose cancel
    # is a KeyboardInterrupt
    FREE = {('autodesign/autosize.py', '_evidence'), ('autodesign/cellflow.py', '_track'), ('measure/tb.py', '_run_point'), ('delivery/chain.py', '_maestro_run')}

    @staticmethod
    def names(node):
        kinds = [] if node is None else node.elts if isinstance(node, ast.Tuple) else [node]
        return {getattr(k, 'attr', getattr(k, 'id', '')) for k in kinds}

    def test_every_broad_handler_around_a_measurement(self):
        missing, checked = [], 0
        for folder in ('autodesign', 'delivery', 'measure'):
            for path in sorted((ROOT / 'vco_studio' / folder).glob('*.py')):
                tree = ast.parse(path.read_text(encoding='utf-8'))
                for scope in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
                    for node in [n for n in ast.walk(scope) if isinstance(n, ast.Try)]:
                        calls = {getattr(c.func, 'attr', getattr(c.func, 'id', None)) for b in node.body for c in ast.walk(b) if isinstance(c, ast.Call)}
                        if not calls & self.MEASURING or ('%s/%s' % (folder, path.name), scope.name) in self.FREE:
                            continue
                        passed = False
                        for handler in node.handlers:
                            names = self.names(handler.type)
                            passed = passed or bool(names & {'SolverInterrupted', 'BaseException'})
                            if (not names or names & {'Exception', 'RuntimeError'}):
                                checked += 1
                                if not passed:
                                    missing.append('%s/%s:%d %s (%s)' % (folder, path.name, handler.lineno, scope.name, ', '.join(sorted(map(str, calls & self.MEASURING)))))
        self.assertEqual(sorted(set(missing)), [], 'add SolverInterrupted to the exceptions that are raised again')
        self.assertGreater(checked, 12)


if __name__ == '__main__':
    unittest.main()
