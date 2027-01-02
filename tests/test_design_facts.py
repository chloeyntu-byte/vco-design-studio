"""Circuit facts: catalog.electrical, and the electrical / modules / slots parts of packaged.json (design_facts)."""
import fixture_env  # noqa: F401
from fixture_env import needs_packs

import copy
import unittest
from unittest.mock import patch

from vco_studio.kernel import catalog, design_facts, generator, packaged_file, schemacheck, tailres, vendored  # noqa: F401
from vco_studio.autodesign import recipes
from vco_shared import roles

STRUCTURES = [(f['id'], v['id']) for f in catalog.list_studio_families() for v in f['variants']]


def document(family, variant, naming='v2', **options):
    project = catalog.default_project(family, variant, naming=naming)
    project.update(options)
    graph, resolved = generator.make_graph(project)
    return packaged_file.build(graph, resolved['binding'], resolved)


def rows(doc, key='name', table='modules'):
    return {row[key]: row for row in doc[table]}


class Words(unittest.TestCase):
    def test_supply_roles_are_the_shared_words(self):
        from vco_shared import roles
        from vco_studio.kernel.design_facts import RAILS
        self.assertEqual(set(RAILS.values()) | {'register_bit'}, set(roles.load()['supply_role']))


class ElectricalFacts(unittest.TestCase):
    def test_every_structure_states_its_facts_outside_the_recipe(self):
        for family, variant in STRUCTURES:
            with self.subTest(structure=family + '/' + variant):
                raw = catalog.get_variant(family, variant)
                self.assertIn('electrical', raw)
                self.assertNotIn('design_recipe', raw)             # the recipe is the automatic design's (its own pack)
                written = recipes.source(family, variant)[0]
                left = set(written) & set(catalog.ELECTRICAL_KEYS)
                self.assertLessEqual(left, {'tail_r'})
                self.assertLessEqual(set(written.get('tail_r') or {}), set(catalog.RECIPE_TAIL_KEYS))
                facts, recipe = catalog.electrical(family, variant), recipes.recipe(family, variant)
                self.assertEqual(facts['power_knob'], recipe['power_knob'])
                self.assertEqual(facts['winding_scales'], recipe['winding_scales'])
                self.assertEqual(facts['ic_rule'], recipe.get('ic_rule', {}))
                # a mode a network is tuned in exists exactly where the flow has a 2f step
                self.assertEqual(any(m['role'] == 'design' for m in facts['cm_modes']), recipe['two_f']['step'] != 'none')

    def test_a_pack_of_before_reads_the_same(self):
        for family, variant in STRUCTURES:
            # a topology file of before: no `electrical`, the facts and the recipe together in `design_recipe`
            old = copy.deepcopy(catalog.get_variant(family, variant))
            old['design_recipe'] = recipes.source(family, variant)[0]
            facts = old.pop('electrical')
            facts.pop('modules', None)                              # later than that format: none of the parts can be switched
            tail = dict(facts.pop('tail_r', None) or {}, **(old['design_recipe'].get('tail_r') or {}))
            old['design_recipe'].update(facts, **({'tail_r': tail} if tail else {}))
            want = [(dict(catalog.electrical(family, variant, n), modules={}), recipes.recipe(family, variant, naming=n)) for n in ('v1', 'v2')]
            with patch.object(catalog, 'get_variant', side_effect=lambda *a: copy.deepcopy(old)):
                self.assertEqual([(catalog.electrical(family, variant, n), catalog.recipe(family, variant, n))
                                  for n in ('v1', 'v2')], want)

    def test_a_structure_without_the_section_gets_the_defaults(self):
        bare = copy.deepcopy(catalog.get_variant('class_b', 'nmos'))
        bare.pop('electrical')
        with patch.object(catalog, 'get_variant', return_value=bare):
            facts = catalog.electrical('class_b', 'nmos')
            only = catalog.recipe('class_b', 'nmos')               # the former interface: facts, no recipe field
        self.assertEqual(set(only), {'power_knob', 'cm_modes', 'winding_scales', 'family', 'variant', 'aux_register', 'aux_tracks'})
        self.assertEqual((facts['output_dc'], facts['ic_rule'], facts['tail_r']), ('vdd', {}, None))
        self.assertEqual(facts['cm_modes'], [{'name': 'cm', 'nodes': {'OUTP': .5, 'OUTN': .5}, 'ref': None, 'role': 'design'}])

    def test_unknown_words_are_refused(self):
        for change in ({'output_dc': 'half'}, {'cm_modes': [{'name': 'cm', 'nodes': {'OUTP': 1}, 'role': 'tuned'}]},
                       {'winding_scales': {'x_scale': ['NOPE']}}):
            bad = copy.deepcopy(catalog.get_variant('class_b', 'nmos'))
            bad['electrical'].update(change)
            with patch.object(catalog, 'get_variant', return_value=bad), self.assertRaises(ValueError):
                catalog.electrical('class_b', 'nmos')


class PackagedFacts(unittest.TestCase):
    def test_every_structure_uses_the_shared_words(self):
        for family, variant in STRUCTURES:
            for naming in ('v1', 'v2'):
                options = [{}]
                if tailres.supported(family, variant)[0]:
                    options.append({'tail_r': {'r_lsb_ohm': 10, 'style': 'thermometer' if naming == 'v1' else 'binary'}})
                for option in options:
                    with self.subTest(structure=family + '/' + variant, naming=naming, **option):
                        doc = document(family, variant, naming, **option)
                        self.assertEqual(roles.check(doc), [])
                        self.assertEqual(schemacheck.validate(doc, schemacheck.load(packaged_file.SCHEMA)), [])
                        top = {i['name']: i for i in doc['packaged']['instances']}
                        named = {n for i in top.values() for n in i['nodes'].values()}
                        for row in doc['modules']:
                            self.assertLessEqual(set(row['dc_ports']), set(row['ports'] or {}))
                        # every top instance but a plain resistor has a row, and every register has its arrays
                        self.assertLessEqual({n for n, i in top.items() if i['role'] != 'res'}, set(rows(doc)))
                        for reg in doc['packaged']['registers']:
                            self.assertTrue([m for m in doc['modules'] if m.get('register') == reg['name']], reg['name'])
                        for slot in doc['slots']:
                            if slot['impl']:
                                self.assertLessEqual(set(slot['nets']), named)

    def test_the_naming_v1_view_keeps_the_packaging_table(self):
        doc = document('class_b', 'cmos')
        self.assertTrue(any(m.get('wrapper') is False for m in doc['modules']))
        self.assertFalse(any('wrapper' in m for m in doc['views']['v1']['modules']))

    def test_ground_and_pairs_follow_the_circuit(self):
        want = {'du': {('LP', 'LN')}, 'lim': {('DP', 'DN')}, 'guo': {('DP', 'DN')}}
        for family, variant in STRUCTURES:
            with self.subTest(structure='%s/%s' % (family, variant)):
                doc = document(family, variant)
                facts, split = doc['electrical'], doc['split']
                self.assertEqual(facts['ground'], 'VSS')
                rows = [(r['p'], r['n']) for r in facts['pairs']]
                self.assertEqual(rows[0], ('OUTP', 'OUTN'))
                self.assertLessEqual(want.get(family, set()), set(rows))
                flat = [n for r in rows for n in r]
                self.assertEqual(len(flat), len(set(flat)))
                self.assertFalse({'VDD', 'VDDB', 'VSS'} & set(flat))
                if split['status'] == 'ok':             # every contact of a pair has its counterpart at the same kind of pin
                    of = {c: row[0] for c, row in split['contacts'].items()}
                    own = {n: k for k, r in enumerate(rows) if not set(r) & set(of) for n in r if '/' not in n}
                    self.assertEqual({c for c, net in of.items() if net in own}, {n for r in rows for n in r if n in of})
                    for p, n in rows:
                        if p in of:
                            self.assertEqual(own[of[p]], own[of[n]])
                            self.assertNotEqual(of[p], of[n])

    def test_pairs_cover_the_inside_of_the_modules(self):
        """A reader of the list pairs nothing else: every two nets of one module that are the P and N side of each other are there."""
        from vco_studio.kernel import netpairs
        for family, variant in STRUCTURES:
            with self.subTest(structure='%s/%s' % (family, variant)):
                doc = document(family, variant)
                graph, rows = doc['packaged'], [(r['p'], r['n']) for r in doc['electrical']['pairs']]
                nets = {n for role, ends in netpairs.devices(graph) for n in ends}
                twins = {(n, n[:-1] + 'N') for n in nets if '/' in n and n.endswith('_P') and n[:-1] + 'N' in nets}
                kinds = {s['name']: s.get('kind') for s in graph['subcircuits']}
                arrays = [i for i in graph['instances'] if i['name'].startswith('CT_') and {'P', 'N'} <= set(i['nodes'])]
                self.assertTrue(arrays)
                for inst in arrays:             # both plates of every bit
                    self.assertTrue({t for t in twins if t[0].startswith(inst['name'] + '/')})
                self.assertLessEqual(twins, set(rows))
                magnets = tuple(i['name'] + '/' for i in graph['instances'] if kinds.get(i.get('master')) == 'inductor')
                taps = {net for i in graph['instances'] if kinds.get(i.get('master')) == 'inductor'
                        for term, net in i['nodes'].items() if term.endswith('CT')}
                gates = {net for i in netpairs.devices(graph) for net, ends in i[1].items()}
                gates -= {net for role, ends in netpairs.devices(graph) for net, kind in ends.items() if kind != ('g',)}
                for p, n in rows:
                    self.assertFalse(p.startswith(magnets) or n.startswith(magnets), (p, n))
                    self.assertFalse({p, n} & (taps | gates), (p, n))

    def test_pairs_do_not_depend_on_names_or_values(self):
        from vco_studio.kernel import netpairs
        for family, variant in STRUCTURES:
            graph = document(family, variant)['packaged']
            rails = ['VDD', 'VDDB', 'VSS']
            plain = netpairs.pairs(graph, rails)
            other = {n: n if n in rails or n in netpairs.OUTPUTS or any(p['name'] == n for p in graph['ports']) else 'net%02d' % (97 - k)
                     for k, n in enumerate(dict.fromkeys(n for i in graph['instances'] for n in i['nodes'].values()))}
            renamed = copy.deepcopy(graph)
            for inst in renamed['instances']:
                inst['nodes'] = {t: other[n] for t, n in inst['nodes'].items()}
                inst['parameters'] = dict(inst.get('parameters') or {}, c=1e-15 * len(inst['name']))
            with self.subTest(structure='%s/%s' % (family, variant)):
                self.assertEqual(netpairs.pairs(renamed, rails), [{k: other.get(v, v) for k, v in r.items()} for r in plain])

    def test_device_bindings_give_the_cell_of_every_device(self):
        graph, project = generator.make_graph(dict(catalog.default_project('class_b', 'nmos', naming='v2'), switch_device='nmos'))
        binding = project['binding']
        rows = packaged_file.build(graph, binding, project)['device_bindings']
        cells = {k: v['cell'] for k, v in binding['roles'].items()}
        self.assertEqual(rows['roles'], {k: cells[k] for k in rows['roles']})
        self.assertIn('nmos', rows['roles'])
        self.assertEqual({r['cell'] for r in rows['used'].values()}, set(rows['roles'].values()))
        # the low-Vt array switch under the word the project stores
        low = dict(binding, roles=dict(binding['roles'], bank_switch_lvt={'library': 'L', 'cell': 'lowvt', 'model': 'm'}))
        for word, alias in (('switch_lvt', {}), ('older_name', {'older_name': 'switch_lvt'})):
            with patch('vco_studio.kernel.bank_device._site_aliases', return_value=alias):
                rows = design_facts.device_bindings(dict(project, switch_device=word), {'instances': [], 'subcircuits': []}, low)
            self.assertEqual(rows['roles'], {'bank_switch_lvt': 'lowvt', word: 'lowvt'})

    def test_tail_slot_is_listed_while_off(self):
        slot = rows(document('class_b', 'nmos'), 'slot', 'slots')['tail_r']
        self.assertEqual((slot['impl'], slot['registers'], slot['modules'], slot['nets']), (None, [], [], ['SN']))
        self.assertEqual(slot['params']['attach']['n']['terminals'], ['MN1.s', 'MN2.s'])
        slot = rows(document('class_b', 'nmos', tail_r={'r_lsb_ohm': 12, 'style': 'thermometer'}), 'slot', 'slots')['tail_r']
        self.assertEqual((slot['impl'], slot['modules']), ('tail_r.thermometer', ['RTAIL_N']))
        self.assertEqual(slot['registers'], [{'name': 'tail', 'bits': 7, 'encoding': 'thermometer', 'polarity': 'zero_all_off'}])
        # a current source sets the current: no attach point
        self.assertNotIn('tail_r', rows(document('class_b', 'tail'), 'slot', 'slots'))

    def test_magnet_slot_names_structure_and_topology_only(self):
        doc = document('class_b', 'nmos', magnetics={'L_TANK': {
            'class': 'inductor', 'structure': 'spiral_l', 'params': {'width': 9}, 'legs': {'layout': 'same_side'}, 'pgs': {'enabled': False}}})
        slot = rows(doc, 'slot', 'slots')['L_TANK']
        self.assertEqual(slot['impl'], 'tank_inductor.spiral_l')
        self.assertEqual(slot['params'], {'selected': True, 'leg_layout': 'same_side', 'pgs': False, 'ring': None})

class TestbenchTool(unittest.TestCase):
    def test_an_old_testbench_generator_is_refused_only_where_it_would_drop_a_test(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from vco_studio.studio import tb_launch
        with TemporaryDirectory() as tmp:
            init = Path(tmp) / 'vco_tbgen' / '__init__.py'
            init.parent.mkdir()
            modes, none = ({'structure': {'cm_modes': m}} for m in ([{'name': 'cm'}], []))
            init.write_text("__version__ = '1.4.9'\n")
            tb_launch._check_tool(tmp, none)
            with self.assertRaisesRegex(RuntimeError, r'1\.4\.9.*1\.5\.1 or later'):
                tb_launch._check_tool(tmp, modes)
            init.write_text("__version__ = '1.10.0'\n")
            tb_launch._check_tool(tmp, modes)


if __name__ == '__main__':
    unittest.main()
