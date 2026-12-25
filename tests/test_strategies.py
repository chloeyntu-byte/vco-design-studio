"""Strategy slots (vco_studio/autodesign/strategies.py): the registry and its method tables, the pack declaration
`strategies` of the design recipe and the recipe fields of before, overrides (`--use`), the choice shown by `launch step list`."""
import fixture_env  # noqa: F401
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

    def test_power_knob_is_bound_to_the_bias_strategy(self):
        for (fam, var), kind in ((('hegazi', 'tail'), 'vdc'), (('lim', 'inverse_f'), 'core_width_scale')):
            cell = dict(pdk='demo_a', family=fam, variant=var, f0_hz=10e9, p_cap_mw=5.0)
            prj = A._project(cell)
            k = A.PowerKnob(cell, prj)
            self.assertEqual((k.kind, k.bias.param, k.strategy), (kind, kind, X.bias(fam, var).name))
        # a knob of a state written before the strategies has no `strategy`: found by its parameter
        old = A.PowerKnob.__new__(A.PowerKnob)
        old.__dict__.update(kind='vdc', points=[], vmax=1.0, direction=1, vdd=1.0)
        self.assertEqual(old.bias.name, 'current_source')
        back = cellflow._decode(json.loads(cellflow._dumps(cellflow._encode({'k': old}))))['k']
        self.assertEqual(back.bias.name, 'current_source')


class Recipe(unittest.TestCase):
    def test_builtin_variants_declare_their_strategies(self):
        seen = set()
        for fam in catalog.list_studio_families():
            for v in fam['variants']:
                key = (fam['id'], v['id'])
                seen.add(key)
                raw = recipes.source(*key)[0]
                self.assertEqual(sorted(raw['strategies']), sorted(X.SLOTS), key)
                r = recipes.recipe(*key)
                st = r['strategies']
                self.assertEqual((st['bias']['name'], st['harmonic_2f']['name']), BUILTIN[key], key)
                self.assertEqual((st['gain_knobs']['name'], st['candidates']['name']), ('registry', 'recipe_list'), key)
                self.assertTrue(all(e['source'] == 'pack' for e in st.values()), key)
                # the fields of before say the same
                self.assertEqual(r['power_knob']['param'], X.get('bias', st['bias']['name']).param, key)
                self.assertEqual(r['two_f']['step'], st['harmonic_2f']['name'], key)
                self.assertEqual(X.record(r), {k: st[k]['name'] for k in X.SLOTS})
        self.assertEqual(seen, set(BUILTIN))

    def test_a_recipe_without_the_declaration_maps_to_the_same_strategies(self):
        for key in BUILTIN:
            variant = catalog.get_variant(*key)
            raw = dict(recipes.source(*key)[0], **catalog.electrical_section(variant))
            declared = X.normalize(copy.deepcopy(raw), *key)
            raw.pop('strategies')
            legacy = X.normalize(raw, *key)
            self.assertEqual({k: v['name'] for k, v in legacy['strategies'].items()},
                             {k: v['name'] for k, v in declared['strategies'].items()}, key)
            self.assertTrue(all(e['source'] == 'recipe field' for e in legacy['strategies'].values()))
            for f in ('power_knob', 'two_f'):
                self.assertEqual(legacy[f], declared[f], (key, f))
            self.assertEqual(legacy.get('base_candidates'), declared.get('base_candidates'))
        # a hand-made recipe (tests, old states): read by its fields
        self.assertEqual(X.harmonic({'two_f': {'step': 'ratio', 'knobs': ['a', 'b']}}).name, 'ratio')
        self.assertEqual(X.of('bias', {'power_knob': {'param': 'vdc'}}).name, 'current_source')
        self.assertEqual(X.of('bias', {}).name, 'self_biased')
        self.assertEqual(X.candidates({'base_candidates': [{'vdd': 0.6}]}).overrides({'base_candidates': [{'vdd': 0.6}]}), [{'vdd': 0.6}])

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

    def test_override_changes_the_recipe_of_the_process(self):
        base = recipes.recipe('hegazi', 'tail')
        X.activate('hegazi', 'tail', X.parse_use(['harmonic_2f=none']))
        r = recipes.recipe('hegazi', 'tail')
        self.assertEqual((r['two_f'], r['strategies']['harmonic_2f']), ({'step': 'none'}, {'name': 'none', 'source': 'override'}))
        self.assertEqual(r['power_knob'], base['power_knob'])
        self.assertEqual(recipes.recipe('hegazi', 'top')['two_f']['step'], 'aux_per_code')      # another structure: untouched
        X.activate('hegazi', 'tail', None)
        self.assertEqual(recipes.recipe('hegazi', 'tail')['two_f'], base['two_f'])
        X.activate('murphy', 'nmos', X.parse_use(['candidates=none', 'bias=current_source']))
        r = recipes.recipe('murphy', 'nmos')
        self.assertEqual((r['base_candidates'], r['power_knob']), ([], {'param': 'vdc', 'sign': 1}))
        self.assertTrue(A.uses_vdc_knob('murphy', 'nmos'))

    def test_validation(self):
        with self.assertRaises(ValueError):
            X.validate_use('hegazi', 'tail', X.parse_use(['harmonic_2f=no_such']))
        with self.assertRaises(ValueError):                    # a design without the strategy's knob parameter
            X.validate_use('hegazi', 'tail', X.parse_use(['bias=current_source']), project={'parameters': {'vdd': 1.0}})
        self.assertEqual(X.validate_use('lim', 'inverse_f', X.parse_use(['harmonic_2f=none']))['two_f']['step'], 'none')
        self.assertEqual(X._USE, {})                           # validating never leaves an override active

    def test_chosen_for_step_list(self):
        c = X.chosen('guo', 'wideband', 'harmonic_2f')
        self.assertEqual((c['name'], c['source']), ('cmr_z11', 'pack'))
        self.assertIn('ratio', c['registered'])
        c = X.chosen('guo', 'wideband', 'harmonic_2f', {'harmonic_2f': 'none'})
        self.assertEqual((c['name'], c['source']), ('none', 'override'))
        self.assertEqual(X._USE, {})


class Cli(unittest.TestCase):
    def test_step_list_shows_the_strategies_of_a_structure(self):
        out = json.loads(subprocess.run([str(ROOT / 'launch'), 'step', 'list', '--family', 'lim'], stdout=subprocess.PIPE,
                                        text=True, check=True).stdout)
        self.assertEqual(out['structure'], {'family': 'lim', 'variant': 'inverse_f', 'use': {}})
        rows = {x['step']: x for s in out['stages'] for x in s['steps']}
        self.assertEqual(rows['twof']['strategies']['harmonic_2f']['name'], 'ratio')
        self.assertEqual(rows['realize']['strategies']['bias']['name'], 'self_biased')
        self.assertEqual(rows['recover']['strategies']['gain_knobs']['name'], 'registry')
        self.assertEqual(rows['alternatives']['strategies']['candidates']['name'], 'recipe_list')
        self.assertNotIn('strategies', rows['gain'])
        self.assertEqual({k: v['name'] for k, v in rows['bank']['strategies'].items()},
                         {'component:bank': 'bank.binary', 'component:aux_bank': 'aux_bank.binary'})
        out = json.loads(subprocess.run([str(ROOT / 'launch'), 'step', 'show', 'twof', '--family', 'guo'], stdout=subprocess.PIPE,
                                        text=True, check=True).stdout)
        self.assertEqual(out['strategies']['harmonic_2f']['name'], 'cmr_z11')
        self.assertEqual(out['flow']['slots'], ['harmonic_2f', 'component:bank', 'component:aux_bank'])
        self.assertNotIn('component:aux_bank', out['strategies'])            # Guo has no aux bank

    def test_run_refuses_a_bad_use(self):
        p = subprocess.run([str(ROOT / 'launch'), 'run', '--design', '/nonexistent', '--use', 'twof=none'],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual(p.returncode, 2)
        self.assertIn('SLOT=STRATEGY', p.stderr)


if __name__ == '__main__':
    unittest.main()
