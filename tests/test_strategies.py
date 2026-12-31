"""Strategy slots (vco_studio/autodesign/strategies.py): the registry and its method tables, the pack declaration
`strategies` of the design recipe and the recipe fields of before, overrides (`--use`), the choice shown by `launch step list`."""
import fixture_env  # noqa: F401
from fixture_env import needs_packs
import copy
import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vco_studio.autodesign import autosize as A, cellflow, flowtable as T, strategies as X
from vco_studio.kernel import catalog  # noqa: E402
from vco_studio.autodesign import recipes  # noqa: E402

BUILTIN = {('class_b', 'cmos'): ('current_source', 'none'), ('class_b', 'nmos'): ('self_biased', 'none'),
           ('class_b', 'tail'): ('current_source', 'none'), ('du', 'autotracking'): ('self_biased', 'ratio'),
           ('guo', 'wideband'): ('current_source', 'cmr_z11'), ('hegazi', 'tail'): ('current_source', 'aux_per_code'),
           ('hegazi', 'top'): ('current_source', 'aux_per_code'), ('hegazi', 'voltage'): ('self_biased', 'aux_per_code'),
           ('lim', 'inverse_f'): ('self_biased', 'ratio'), ('murphy', 'cmos'): ('self_biased', 'aux_per_code'),
           ('murphy', 'nmos'): ('self_biased', 'aux_per_code')}


class Registry(unittest.TestCase):
    def test_slots_and_builtin_strategies(self):
        self.assertEqual(X.SLOTS + X.COMPONENTS, T.SLOTS)
        self.assertEqual(X.registered('bias'), ['current_source', 'self_biased'])
        self.assertEqual(X.registered('harmonic_2f'), ['aux_per_code', 'cmr_z11', 'none', 'ratio'])
        self.assertEqual(X.registered('gain_knobs'), ['registry'])
        self.assertEqual(X.registered('candidates'), ['none', 'recipe_list'])
        for slot in T.SLOTS:
            for name in X.registered(slot):
                s = X.get(slot, name)
                self.assertTrue(all(hasattr(s, m) for m in X.METHODS[slot]), (slot, name))
                self.assertTrue(s.doc, (slot, name))
        # every slot a step of the flow table names is a slot here
        self.assertTrue({s for r in T.TABLE for s in r['slots']} <= set(T.SLOTS))

    def test_register_checks_the_method_table(self):
        class Half(X.Strategy):
            name = 'half'
        with self.assertRaises(ValueError):
            X.register('harmonic_2f', Half())
        with self.assertRaises(ValueError):
            X.register('no_such_slot', X.No2f())
        with self.assertRaises(ValueError):
            X.get('bias', 'nope')

    def test_bias_strategies_carry_what_the_flow_asked_the_knob(self):
        cs, sb = X.get('bias', 'current_source'), X.get('bias', 'self_biased')
        self.assertEqual((cs.param, sb.param), ('vdc', 'core_width_scale'))
        self.assertEqual((cs.equalized, cs.widen_for_gain, cs.mirror, cs.width_knob, cs.supply_knob), (True, True, True, True, False))
        self.assertEqual((sb.equalized, sb.osc_power, sb.rescan_after_power_step, sb.width_knob, sb.supply_knob), (False, True, True, False, True))
        self.assertEqual(cs.excess_gain_variant(), ('gain_nominal_width', 'width', 0.65))
        self.assertEqual(sb.excess_gain_variant(), ('power_low', 'power', 0.55))
        p = {'parameters': {'core_width_scale': 2.0, 'vdc': 0.5}}
        sb.rescale_seed(p['parameters'], 0.5)
        self.assertEqual(p['parameters']['core_width_scale'], 1.0)
        cs.rescale_seed(p['parameters'], 0.5)
        self.assertEqual(p['parameters'], {'core_width_scale': 1.0, 'vdc': 0.5})
        prj = {'parameters': {'vdd': 0.8, 'vdc': 0.95}}
        cs.start_candidate(prj, {'param': 'vdc', 'sign': 1})
        self.assertEqual(prj['parameters']['vdc'], 0.8)
        prj = {'parameters': {'vdd': 0.8, 'vdc': 0.95}}
        cs.start_candidate(prj, {'param': 'vdc', 'sign': 1, 'max_v': 1.0})
        self.assertEqual(prj['parameters']['vdc'], 0.95)
        self.assertIsNone(cs.check({'parameters': {'vdc': 0.5}}))
        self.assertIn('vdc', cs.check({'parameters': {}}))

class Recipe(unittest.TestCase):
    def test_contradictions_and_unknown_names_are_refused(self):
        with self.assertRaises(ValueError):
            X.normalize({'strategies': {'bias': 'self_biased'}, 'power_knob': {'param': 'vdc', 'sign': 1}}, 'x', 'y')
        with self.assertRaises(ValueError):
            X.normalize({'strategies': {'harmonic_2f': 'ratio'}, 'two_f': {'step': 'cmr_z11'}}, 'x', 'y')
        with self.assertRaises(ValueError):
            X.normalize({'strategies': {'harmonic_2f': 'no_such_strategy'}}, 'x', 'y')
        with self.assertRaises(ValueError):
            X.normalize({'strategies': {'no_such_slot': 'x'}}, 'x', 'y')
        # parameters of an entry go to the field the built-in strategy reads
        r = X.normalize({'strategies': {'harmonic_2f': {'name': 'ratio', 'knobs': ['a', 'b'], 'grid': [[0.5, 1, 2], [1]]},
                                        'candidates': {'name': 'recipe_list', 'items': [{'vdd': 0.7}]},
                                        'bias': {'name': 'current_source', 'max_v': 1.0}}}, 'x', 'y')
        self.assertEqual(r['two_f'], {'step': 'ratio', 'knobs': ['a', 'b'], 'grid': [[0.5, 1, 2], [1]]})
        self.assertEqual(r['base_candidates'], [{'vdd': 0.7}])
        self.assertEqual(r['power_knob'], {'param': 'vdc', 'sign': 1, 'max_v': 1.0})
        self.assertEqual(X.harmonic(r).grid(r), ((0.5, 1.0, 2.0), (1.0,)))
        self.assertIsNone(X.harmonic({'two_f': {'step': 'ratio'}}).grid({'two_f': {'step': 'ratio'}}))


class Use(unittest.TestCase):
    def tearDown(self):
        X._USE.clear()

    def test_parse_and_merge(self):
        u = X.parse_use(['harmonic_2f=none', 'candidates={"name": "none"}'])
        self.assertEqual(u['harmonic_2f'], {'name': 'none', 'by': 'user', 'source': 'launch run --use'})
        self.assertEqual(u['candidates']['name'], 'none')
        for bad in (['twof=none'], ['harmonic_2f'], ['harmonic_2f=']):
            with self.assertRaises(ValueError):
                X.parse_use(bad)
        m = X.merge_use(u, X.parse_use(['harmonic_2f=default', 'bias=self_biased']))
        self.assertEqual(sorted(m), ['bias', 'candidates'])

class Cli(unittest.TestCase):
    def test_run_refuses_a_bad_use(self):
        p = subprocess.run([str(ROOT / 'launch'), 'run', '--design', '/nonexistent', '--use', 'twof=none'],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual(p.returncode, 2)
        self.assertIn('SLOT=STRATEGY', p.stderr)


if __name__ == '__main__':
    unittest.main()
