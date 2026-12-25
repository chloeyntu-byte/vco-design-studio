"""Circuit graph page (vco_studio/studio/graphview.py) and the structure notes (ui_guide.py): display-only models."""
import fixture_env  # noqa: F401 - test bindings, no user site
import copy
import json
from pathlib import Path
import tempfile
import unittest

from vco_studio.kernel import catalog, native, pdkparams, schematic
from vco_studio.studio import graphview as gv
from vco_studio.kernel.generator import generate, make_graph
from vco_studio.kernel.identities import graph_hashes
from vco_studio.kernel.pdkreg import load_binding
from vco_studio.studio.ui_guide import guide_rows


def _design(family, variant, binding):
    project = catalog.default_project(family, variant, binding=binding)
    graph, resolved = make_graph(project)
    return project, graph, resolved['binding']


def _short_cell():
    """A synthetic cell with two ideal shorts (analogLib iprobe) joining port nets to the nets the devices use."""
    return {'name': 'JOIN', 'ports': [{'name': n, 'direction': 'output' if n.startswith('OUT') else 'input'}
                                    for n in ('OUTP', 'OUTN', 'VSS')], 'instances': [
        {'name': 'L1', 'role': 'ind', 'ideal': True, 'nodes': {'p': 'NP', 'n': 'NN'}, 'parameters': {'l': 1e-9}},
        {'name': 'C1', 'role': 'cap', 'ideal': True, 'nodes': {'p': 'NP', 'n': 'VSS'}, 'parameters': {'c': 1e-13}},
        {'name': 'C2', 'role': 'cap', 'ideal': True, 'nodes': {'p': 'NN', 'n': 'VSS'}, 'parameters': {'c': 1e-13}},
        {'name': 'SHORT_P', 'role': 'short', 'ideal': True, 'nodes': {'p': 'OUTP', 'n': 'NP'}, 'parameters': {}},
        {'name': 'SHORT_N', 'role': 'short', 'ideal': True, 'nodes': {'p': 'OUTN', 'n': 'NN'}, 'parameters': {}},
    ]}


class GraphViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.demo = load_binding('demo_a')[0]

    def test_every_cell_of_every_structure_is_fully_wired(self):
        for family in catalog.list_studio_families():
            for entry in family['variants']:
                with self.subTest(family=family['id'], variant=entry['id']):
                    project, graph, binding = _design(family['id'], entry['id'], self.demo)
                    before = copy.deepcopy(graph)
                    design = gv.package(family['id'], entry['id'], graph, binding)
                    self.assertEqual(graph, before)                  # display only: the graph is untouched
                    self.assertIsNone(design['error'])
                    self.assertFalse(design['reference'])
                    self.assertNotIn('Active_TOP', [r[2] for r in design['tree']])   # flat packaging only
                    ctx = {'binding': binding, 'magnets': gv.magnet_context(project)}
                    for path, _depth, _inst, cell in design['tree']:
                        insts = design['cells'][cell]['instances']
                        for shown in (False, True):
                            lay = gv.layout_cell(design['cells'][cell], design['layout'],
                                                 design['cells'], show_shorts=shown)
                            self.assertEqual(gv.check_layout(lay), [], '%s %s' % (path, cell))
                            plan = design['layout']['cells'][cell]['schematic']
                            self.assertIs(lay['plan'], plan)
                            names = {c['name'] for c in lay['cards']}
                            hidden = {sh['name'] for sh in lay['shorts']}
                            self.assertEqual(names | hidden, {i['name'] for i in insts})
                            for card in lay['cards']:
                                self.assertEqual(card['pin_xy'], {
                                    t: lay['project'](xy) for t, xy in card['placed']['pins'].items()})
                            for source, projected in zip(plan['wires'], lay['segments']):
                                self.assertEqual(projected['pts'], [lay['project'](p) for p in source['pts']])

    def test_generated_view_loads_the_exact_native_drawing(self):
        project, _, _ = _design('class_b', 'nmos', self.demo)
        with tempfile.TemporaryDirectory() as folder:
            generated = Path(folder) / 'generated'
            generate(project, generated)
            graph = json.loads((generated / 'graph.json').read_text())
            native.export_generated(generated, {'library': 'example_output', 'cell': 'vco'}, generated / 'native')
            expected = gv._exported_drawing(generated, graph)
            self.assertIsNotNone(expected)
            bank = expected['layout']['cells']['CT_MAIN']['schematic']
            self.assertTrue(bank['bus_taps'])
            self.assertTrue(all(isinstance(point, tuple) for point in bank['bus_taps']))
            self.assertTrue(schematic.check_layout(expected['layout'])['ok'])
            other_graph = dict(graph, name='different')
            self.assertIsNone(gv._exported_drawing(generated, other_graph))
            drawing = generated / 'native' / 'schematic-layout.json'
            record = json.loads(drawing.read_text())
            del record['schema']
            drawing.write_text(json.dumps(record))
            self.assertIsNone(gv._exported_drawing(generated, graph))

    def test_graph_hash_unchanged_by_display(self):
        _project, graph, binding = _design('class_b', 'tail', self.demo)
        hashes = graph_hashes(graph, binding)
        gv.package('class_b', 'tail', graph, binding)
        self.assertEqual(graph_hashes(graph, binding), hashes)

    def test_device_names_parameters_and_magnets(self):
        project, graph, binding = _design('class_b', 'nmos', self.demo)
        design = gv.package('class_b', 'nmos', graph, binding)
        ctx = {'binding': binding, 'magnets': gv.magnet_context(project)}
        gm = design['cells']['GM']
        mos = gm['instances'][0]
        _title, line2, _line3 = gv.card_lines(mos, ctx, design['cells'])
        role = binding['roles'][mos.get('binding_role') or mos['role']]
        self.assertEqual(line2, '%s/%s' % (role['library'], role['cell']))
        rows = {r['name']: r for r in gv.mapped_parameters(mos, ctx)}
        self.assertEqual((rows['w']['cdf'], rows['w']['netlist'], rows['w']['written']),
                         (role['parameter_map']['w'], role['netlist_parameter_map']['w'], mos['parameters']['w']))
        text = ''.join(t for t, _tag in gv.device_info(mos, 'GM', 'TOP/GM', gm, ctx, design['cells']))
        self.assertIn('%s / %s / symbol' % (role['library'], role['cell']), text)
        self.assertIn('TOP/GM/%s' % mos['name'], text)
        top = design['cells'][design['top']]
        magnet = next(i for i in top['instances'] if i['name'] == 'L_TANK')
        self.assertEqual(gv.kind_of(magnet, design['cells']), 'magnet')
        _t, line2, line3 = gv.card_lines(magnet, ctx, design['cells'])
        self.assertEqual(line2, 'Flux: differential_inductor')
        self.assertIn('model: ideal', line3)
        # a project choice and a model tier show up
        project['magnetics'] = {'L_TANK': {'class': 'inductor', 'structure': 'center_tap_inductor'}}
        project.setdefault('simulation', {})['passive_model'] = {'magnets': {'L_TANK': {'kind': 'quick'}}}
        m = gv.magnet_context(project)['L_TANK']
        self.assertEqual((m['structure'], m['model']), ('center_tap_inductor', 'quick'))

    def test_ideal_shorts_keep_through_links_at_the_placed_pins(self):
        cell = _short_cell()
        layout = schematic.build_layout(dict(cell, subcircuits=[]), {}, schematic.generic_binding())
        lay = gv.layout_cell(cell, layout, {'JOIN': cell})
        self.assertEqual(gv.check_layout(lay), [])
        self.assertEqual({c['name'] for c in lay['cards']}, {'L1', 'C1', 'C2'})
        links = [w for w in lay['segments'] if w.get('short')]
        self.assertEqual(len(links), 2)
        items = {i['name']: i for i in lay['plan']['instances']}
        for short, wire in zip(lay['shorts'], links):
            a, b = short['nets']
            self.assertEqual(lay['group'][a], lay['group'][b])
            self.assertEqual(wire['pts'], [lay['project'](xy) for xy in items[short['name']]['pins'].values()])
        info = ''.join(t for t, _ in gv.net_info('OUTP', 'JOIN', cell, lay['group']))
        self.assertIn('Nets joined by ideal shorts', info)
        shown = gv.layout_cell(cell, layout, {'JOIN': cell}, show_shorts=True)
        self.assertEqual(gv.check_layout(shown), [])
        self.assertEqual({c['kind'] for c in shown['cards'] if c['name'].startswith('SHORT')}, {'short'})
        self.assertIs(shown['plan'], lay['plan'])

    def test_fin_rule_and_override_file(self):
        _project, graph, binding = _design('class_b', 'nmos', self.demo)
        design = gv.package('class_b', 'nmos', graph, binding)
        mos = design['cells']['GM']['instances'][0]
        role = mos.get('binding_role') or mos['role']
        fin_binding = copy.deepcopy(binding)
        fin_binding['roles'][role]['fin'] = {'parameter': 'nfin', 'canonical': 'nfin', 'w_per_fin': 5e-08,
                                             'rounding': 'round', 'min': 1, 'max': 64}
        fin_binding['roles'][role]['parameter_map']['nfin'] = 'fingerFins'
        with tempfile.TemporaryDirectory() as folder:
            pdkparams.save_override(folder, 'demo_a', fin_binding, roles=[role])
            applied, path = pdkparams.apply_overrides(binding, folder, 'demo_a')
            ctx = {'binding': applied}
            rows = {r['name']: r for r in gv.mapped_parameters(mos, ctx)}
            expected = pdkparams.netlist_values(applied['roles'][role], mos['parameters'])
            self.assertEqual(rows['nfin']['written'], expected['nfin'])
            self.assertEqual((rows['nfin']['cdf'], rows['nfin']['derived']), ('fingerFins', 'fin'))
            self.assertEqual(rows['w']['derived'], 'dropped')
            text = ''.join(t for t, _ in gv.device_info(mos, 'GM', 'TOP/GM', design['cells']['GM'], ctx,
                                                        design['cells']))
            self.assertIn('FinFET', text)
            self.assertIn(str(path), text)                    # the user override file is named as the source

    def test_unbound_preview_shows_roles(self):
        empty = {'schema': 'vco.binding.v1', 'roles': {}, 'status': 'unresolved'}
        _project, graph, _binding = _design('class_b', 'nmos', empty)
        design = gv.package('class_b', 'nmos', graph, empty)
        self.assertTrue(design['reference'])
        ctx = {'binding': empty, 'reference': True}
        gm = design['cells']['GM']
        self.assertIn('PDK unbound', gv.card_lines(gm['instances'][0], ctx, design['cells'])[1])

    def test_eng_format(self):
        self.assertEqual(gv.eng(1.97e-06), '1.97u')
        self.assertEqual(gv.eng(6e-08), '60n')
        self.assertEqual(gv.eng(14.0), '14')
        self.assertEqual(gv.eng('2*w'), '2*w')


class GuideTests(unittest.TestCase):
    def test_sections(self):
        variant = catalog.get_variant('class_b', 'nmos')
        rows = guide_rows(variant, 'nmos')
        text = ''.join(t for t, _ in rows)
        heads = [t.strip() for t, tag in rows if tag == 'h2']
        self.assertEqual(heads, ['Overview', 'Features', 'Use and calibration',
                                 'Reference data (with conditions)', 'Provenance'])
        self.assertIn(variant['name'], text)
        self.assertNotIn('{"', text)                    # no raw JSON dumps

    def test_reference_data_and_repeated_sections(self):
        variant = {'name': 'Synthetic', 'description': 'd', 'features': ['a'], 'connections': ['a'],
                   'reference_data': {'fc_GHz': 10.0, 'TR_pct': 20.0, 'conditions': {'corner': 'tt', 'vdd_v': 1.0},
                                      'control_map': [{'logical_sw': 0, 'main': 0, 'aux': 1}]}}
        rows = guide_rows(variant, 'x')
        text = ''.join(t for t, _ in rows)
        self.assertIn('Centre frequency  10.000 GHz', text)
        self.assertIn('Measurement conditions', text)
        self.assertIn('Control map (1 rows', text)
        self.assertNotIn('Connectivity', [t.strip() for t, tag in rows if tag == 'h2'])   # same as features


if __name__ == '__main__':
    unittest.main()
