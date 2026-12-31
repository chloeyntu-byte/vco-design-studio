"""What the design flow hands to the measure layer: the ledger callbacks of a call (every solver process is charged to
the cell) and the tool versions it asks for; and the removed cell option measure_entry."""
import fixture_env  # noqa: F401
from fixture_env import needs_packs
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vco_studio.autodesign import autosize as A, flowopts as O, steps  # noqa: E402
from vco_studio.kernel import solver_budget as SB  # noqa: E402


class RemovedOption(unittest.TestCase):
    """`measure_entry` chose between the measure layer and the earlier measurement code until 2026-12-25."""

    def test_setting_it_is_refused_with_the_reason(self):
        self.assertNotIn('measure_entry', O.NAMES)
        with self.assertRaisesRegex(ValueError, 'measure_entry: the option was removed'):
            O.parse(['measure_entry=none'])
        with self.assertRaisesRegex(steps.StepRefused, 'cell.measure_entry: the option was removed'):
            steps.cell_settings(['cell.measure_entry=bank,scan'])
        with self.assertRaisesRegex(ValueError, 'unknown flow option'):
            O.parse(['measure_entries=bank'])
        self.assertEqual(steps.cell_settings(['cell.pvt_prior=false']), {'pvt_prior': False})

    def test_a_step_refuses_it_too(self):
        from vco_studio.autodesign.cellflow import CellFlow
        flow = CellFlow.__new__(CellFlow)
        with self.assertRaisesRegex(steps.StepRefused, 'cell.measure_entry: the option was removed'):
            flow.check_params('realize', {'cell.measure_entry': 'none'})
        flow.check_params('realize', {'cell.pvt_prior': False})

    def test_a_cell_that_still_states_it_is_read_without_it(self):
        self.assertEqual(O.record({'measure_entry': ['bank'], 'hb_dedupe': False}), dict(dict.fromkeys(O.NAMES, True), hb_dedupe=False))


class ExecutorLedger(unittest.TestCase):
    def test_outside_a_scope_the_ledger_of_the_executor_is_charged(self):
        import types
        root = Path(tempfile.mkdtemp(prefix='measure-entry-ledger-'))
        ledger = SB.SolverBudget(root / 'cell.json', hb_limit=4, total_limit=8)
        other = SB.SolverBudget(root / 'other.json', hb_limit=4, total_limit=8)
        ex = types.SimpleNamespace(solver_budget=ledger)
        self.assertIsNone(SB.current_path())
        # a measurement started ahead (prefetch_gain) builds its hooks outside every scope: the cell ledger is charged
        hooks = A._entry_hooks(ex)
        (root / 'a').mkdir()
        hooks['before_run']('dc_ac', str(root / 'a'))
        self.assertEqual(ledger.snapshot()['counts']['dc_ac'], 1)
        hooks['after_run']('dc_ac', str(root / 'a'), {'state': 'finished', 'exit_code': 0, 'stop_reason': None, 'start_epoch': 1.0,
                                                      'elapsed_s': 2.0, 'pid': None})
        self.assertEqual(ledger.snapshot()['reservations'][0]['state'], 'finished')
        # the ledger in scope wins (a helper called for another cell)
        with SB.scope(other):
            scoped = A._entry_hooks(ex)
        (root / 'b').mkdir()
        scoped['before_run']('dc_ac', str(root / 'b'))
        self.assertEqual((ledger.snapshot()['counts']['dc_ac'], other.snapshot()['counts']['dc_ac']), (1, 1))
        # no scope and no executor ledger: nothing is charged, nothing is written
        (root / 'c').mkdir()
        A._entry_hooks(types.SimpleNamespace())['before_run']('dc_ac', str(root / 'c'))
        self.assertFalse((root / 'c' / 'solver-process.json').exists())


class Tools(unittest.TestCase):
    def test_an_older_tool_is_refused_before_anything_is_measured(self):
        from unittest import mock
        from vco_studio.measure import tools
        versions = {'tbgen': {'tool': 'vco-tb-generator', 'version': '1.5.3', 'root': '/t'},
                    'caplab': {'tool': 'tank-scan-lab', 'version': '1.2', 'root': '/c'}}
        with mock.patch.object(tools, 'identity', lambda tool: dict(versions[tool])):
            with self.assertRaisesRegex(tools.ToolTooOld, r'VCO TB Generator 1\.5\.3 .* measurements of the design flow.* 1\.5\.6'):
                A._entry_tools('tbgen')
            with self.assertRaisesRegex(tools.ToolTooOld, r'Tank Scan Lab 1\.2 .* measurements of the design flow.* 1\.3'):
                A._entry_tools('caplab')
            versions['tbgen']['version'], versions['caplab']['version'] = '1.5.6', '1.3'
            A._entry_tools('tbgen')
            A._entry_tools('caplab')


class Ledger(unittest.TestCase):
    def test_every_process_of_an_entry_is_charged_to_the_cell_ledger(self):
        root = Path(tempfile.mkdtemp(prefix='measure-entry-'))
        budget = SB.SolverBudget(root / 'solver-budget.json', hb_limit=4, total_limit=3)
        (root / 'a').mkdir()
        with SB.scope(budget):
            admit = A._entry_admit()
            admit('dc_ac', root / 'a')
            admit('dc_ac', root / 'a')
            admit('hb_pn', root / 'a')
            snap = budget.snapshot()
            self.assertEqual((snap['counts']['dc_ac'], snap['counts']['hb_pn'], snap['total']), (2, 1, 3))
            self.assertEqual(snap['reservations'][0]['argv'], ['measure-entry', 'dc_ac'])
            with self.assertRaises(SB.BudgetExhausted):
                admit('dc_ac', root / 'a')                      # the total is spent: the process must not start
            self.assertEqual(budget.snapshot()['denied'], 1)
        # outside a cell (no ledger) nothing is charged and nothing is refused
        free = A._entry_admit()
        free('dc_ac', root / 'a')
        self.assertEqual(budget.snapshot()['total'], 3)


if __name__ == '__main__':
    unittest.main()
