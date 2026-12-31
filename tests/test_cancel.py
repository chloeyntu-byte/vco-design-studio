"""A cancel ends the step that measures: it is never read as a failed measurement (kernel.runner.SolverInterrupted, exit
code 3). A cancelled call of the measure layer returns its points as `cancelled`; measure.flow_records.ended turns that into the cancel."""
import ast
import copy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fixture_env  # noqa: F401
from fixture_env import needs_packs

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vco_studio.autodesign import autosize as A, bank_binary, pvtdesign as P  # noqa: E402
from vco_studio.kernel.catalog import default_project  # noqa: E402
from vco_studio.kernel.generator import generate  # noqa: E402
from vco_studio.kernel.runner import SolverInterrupted  # noqa: E402
from vco_studio.measure import cmtest, osc as MO, points as MP, scan as MS, tb as MT  # noqa: E402

STOPPED = {'status': 'cancelled', 'failure_class': 'cancelled', 'run_dir': '/r', 'cached': False}


def cancelled(*_a, **_k):
    return {'rows': [], 'points': [dict(STOPPED)], 'codes': [dict(STOPPED)], 'cancelled': True, 'processes': 1, 'tool': {},
            'supply_roles': {}, 'fixtures': {}}


class Handlers(unittest.TestCase):
    """Every broad handler around a measurement lets the cancel pass."""
    MEASURING = {'measure', 'evaluate', 'condition', 'mirror_for', 'prefetch', 'prefetch_gain', 'bank_ac', 'code_table', 'run_tests', 'run_states',
                 'scan', 'z2', 'z2_record', 'rerun', 'design', '_cm_run', '_trial_table', '_gain', '_gain_min', '_run_scan',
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
