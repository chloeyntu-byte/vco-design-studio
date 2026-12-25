"""Flow option measure_entry (vco_studio/autodesign/flowopts.py): which measurements of the cell design go through the
entries of the measure layer; and the ledger callback the flow hands to those entries."""
import fixture_env  # noqa: F401
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vco_studio.autodesign import autosize as A, flowopts as O, steps  # noqa: E402
from vco_studio.kernel import solver_budget as SB  # noqa: E402


class Option(unittest.TestCase):
    def test_default_is_every_name_and_none_the_earlier_measurement_code(self):
        options = dict.fromkeys(O.NAMES, True)
        for cell in (None, {}, {'measure_entry': None}, {'measure_entry': 'all'}):
            self.assertEqual(O.measure_entry(cell), O.MEASURE_NAMES)
            self.assertEqual(O.record(cell), dict(options, measure_entry=list(O.MEASURE_NAMES)))
        for cell in ({'measure_entry': ''}, {'measure_entry': []}, {'measure_entry': 'none'}, {'measure_entry': False}):
            self.assertEqual(O.measure_entry(cell), ())
            self.assertFalse(any(O.measure_on(cell, name) for name in O.MEASURE_NAMES))
            self.assertEqual(O.record(cell), dict(options, measure_entry=[]))
        self.assertNotIn(O.MEASURE_ENTRY, O.DEFAULTS)
        self.assertNotIn(O.MEASURE_ENTRY, O.NAMES)

    def test_names(self):
        self.assertEqual(O.MEASURE_NAMES, ('bank', 'bias', 'scan', 'cm', 'gain', 'osc', 'pvt', 'chain'))
        self.assertEqual(O.MEASURE_WIRED, O.MEASURE_NAMES)                  # every name follows the option (chain: T5b-2c)
        for value in ('scan,bank', 'bank scan', 'bank+scan', ['scan', 'bank'], {'bank', 'scan'}, ('bank', 'scan'), ' Bank , SCAN '):
            self.assertEqual(O.measure_names(value), ('bank', 'scan'), value)
        self.assertEqual(O.measure_names('all'), O.MEASURE_NAMES)
        self.assertEqual(O.measure_names(True), O.MEASURE_NAMES)
        for bad in ('bank,nope', 'tank', 3, 'none,bank'):
            with self.assertRaises(ValueError, msg=repr(bad)):
                O.measure_names(bad)

    def test_on_only_for_what_follows_the_option_today(self):
        cell = {'measure_entry': 'bank,scan,osc,chain'}
        self.assertTrue(O.measure_on(cell, 'bank') and O.measure_on(cell, 'scan') and O.measure_on(cell, 'osc'))
        self.assertFalse(O.measure_on(cell, 'bias'))
        self.assertFalse(O.measure_on(cell, 'pvt'))
        self.assertTrue(O.measure_on(cell, 'chain'))                  # the delivery chain (T5b-2c)
        with self.assertRaises(KeyError):
            O.measure_on(cell, 'nope')
        rec = O.record(cell)
        self.assertEqual(rec['measure_entry'], ['bank', 'scan', 'osc', 'chain'])
        self.assertNotIn('measure_entry_reserved', rec)           # no name is reserved any more
        self.assertEqual({k: v for k, v in rec.items() if k in O.NAMES}, dict.fromkeys(O.NAMES, True))
        self.assertNotIn('measure_entry_reserved', O.record({'measure_entry': 'bias'}))

    def test_command_line_forms(self):
        self.assertEqual(O.parse(['measure_entry=bank,bias,scan', 'checks_first=false']),
                         {'measure_entry': ['bank', 'bias', 'scan'], 'checks_first': False})
        self.assertEqual(O.parse(['measure_entry=none']), {'measure_entry': []})
        self.assertEqual(O.parse(['measure_entry']), {'measure_entry': list(O.MEASURE_NAMES)})
        with self.assertRaisesRegex(ValueError, 'unknown measure_entry name'):
            O.parse(['measure_entry=bank,tank'])
        with self.assertRaisesRegex(ValueError, 'unknown flow option'):
            O.parse(['measure_entries=bank'])
        # launch run --set cell.measure_entry=...
        self.assertEqual(steps.cell_settings(['cell.measure_entry=bank,bias,scan']), {'measure_entry': ['bank', 'bias', 'scan']})
        self.assertEqual(steps.cell_settings(['cell.measure_entry=["scan"]', 'cell.pvt_prior=false']),
                         {'measure_entry': ['scan'], 'pvt_prior': False})
        with self.assertRaisesRegex(steps.StepRefused, 'unknown measure_entry name'):
            steps.cell_settings(['cell.measure_entry=bank,tank'])
        for step in ('bank', 'presize', 'realize', 'codes', 'pvt', 'gain', 'twof', 'recover', 'explore', 'verify'):
            self.assertIn('cell.measure_entry', steps.CONTRACTS[step]['options'])

    def test_the_executor_cell_decides(self):
        import types
        ex = types.SimpleNamespace(cell={'measure_entry': ['scan']})
        self.assertTrue(A._entry_on(ex, 'scan'))
        self.assertFalse(A._entry_on(ex, 'bank'))
        self.assertTrue(A._entry_on(ex, 'bank', {'measure_entry': 'bank'}))          # an explicit cell wins
        # an executor without cell options, or whose cell is not a set of options (a stand-in object): the default
        from unittest import mock
        self.assertTrue(A._entry_on(types.SimpleNamespace(), 'scan'))
        self.assertTrue(A._entry_on(mock.Mock(), 'cm'))
        self.assertTrue(A._entry_on(types.SimpleNamespace(cell=None), 'gain'))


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
            with self.assertRaisesRegex(tools.ToolTooOld, r'VCO TB Generator 1\.5\.3 .* cell option measure_entry \(bank\).* 1\.5\.4'):
                A._entry_tools('bank')
            with self.assertRaisesRegex(tools.ToolTooOld, r'Tank Scan Lab 1\.2 .* measure_entry \(scan\).* 1\.3'):
                A._entry_tools('scan')
            versions['tbgen']['version'], versions['caplab']['version'] = '1.5.4', '1.3'
            A._entry_tools('bank')
            A._entry_tools('bias')
            A._entry_tools('scan')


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
