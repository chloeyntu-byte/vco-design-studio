"""The parallel tail-resistor array (one resistor in series with one switch per bit), scaling direction and second
base value, placeholder model names, series-expanded resistors in a native netlist, magnet symbols without a layout."""

import fixture_env  # noqa: F401 - use only the shipped synthetic binding
import copy
import json
import math
import os
import tempfile
import unittest
from pathlib import Path

from vco_studio.kernel import (array_scaling, catalog, generator, naming, native, passive_select, pdkparams, schematic,
                               tailres)
from test_tail_array import binding, cells, separate_binding


def project(devices=None, **option):
    p = catalog.default_project('murphy', 'cmos', devices or binding())
    tailres.set_option(p, 'on')
    p['tail_r'].update(option)
    return p


class ParallelArray(unittest.TestCase):
    def test_one_resistor_and_one_switch_per_bit_between_source_and_rail(self):
        graph, resolved = generator.make_graph(project())
        for side, cell in cells(graph).items():
            for k in range(3):
                res, sw = cell['R%d_0' % k], cell['MSW%d' % k]
                self.assertEqual(res['nodes']['p'], 'S')                       # resistor at the source node
                self.assertEqual(res['nodes']['n'], sw['nodes']['d'])
                self.assertEqual(sw['nodes']['s'], 'R')                        # switch at the rail: VSS / VDD
                self.assertEqual(sw['nodes']['b'], 'VSS' if side == 'n' else 'VDD')
                self.assertEqual(sw['nodes']['g'], 'SWG%d' % k if side == 'n' else 'B%d' % k)
                self.assertEqual('I%d' % k in cell, side == 'n')
            width = [cell['MSW%d' % k]['parameters'] for k in range(3)]
            total = [p['w'] * p['nf'] * p['m'] for p in width]
            self.assertAlmostEqual(total[1] / total[0], 2, delta=.1)
            self.assertAlmostEqual(total[2] / total[0], 4, delta=.2)
        top = {i['name']: i for i in graph['instances']}
        self.assertEqual((top['RTAIL_N']['nodes']['R'], top['RTAIL_P']['nodes']['R']), ('VSS', 'VDD'))

    def test_codes_are_parallel_conductances_and_the_open_code_is_refused(self):
        for style in tailres.STYLES:
            graph, resolved = generator.make_graph(project(style=style))
            for side in tailres.estimate(graph, resolved['binding']).values():
                lsb = side['lsb_ohm']
                for code in range(7):
                    self.assertAlmostEqual(side['code_ohm'][code] / (lsb / (7 - code)), 1, places=6)
                self.assertEqual(side['code_ohm'][7], math.inf)
        cfg = tailres.config(project())
        self.assertEqual([round(tailres.nominal_r(cfg, c), 1) for c in (0, 6)], [10.0, 70.0])
        self.assertIsNone(tailres.nominal_r(cfg, 7))
        register = next(r for r in graph['registers'] if r['name'] == 'tail')
        self.assertEqual((register['connection'], register['max_code']), ('parallel', 6))
        for bad in ({'code': 7}, {'table': {'0': 0, '15': 7}}):
            with self.assertRaisesRegex(ValueError, 'open'):
                generator.make_graph(project(**bad))

    def test_a_project_without_the_key_keeps_the_series_circuit(self):
        old = catalog.default_project('murphy', 'cmos', binding())
        old['tail_r'] = {'r_lsb_ohm': 8}
        new = copy.deepcopy(old)
        new['tail_r']['connection'] = 'series'
        a, b = generator.make_graph(old)[0], generator.make_graph(new)[0]
        self.assertEqual(a, b)
        self.assertNotIn('connection', a['tail_r'])
        self.assertNotIn('max_code', next(r for r in a['registers'] if r['name'] == 'tail'))

    def test_the_automatic_design_writes_a_series_array_and_leaves_a_parallel_one(self):
        # its fitted model (R = 0 at code 0, linear in the code) is that of the series array
        from vco_studio.autodesign.tail_r_binary import BinaryTail
        p = catalog.default_project('murphy', 'cmos', binding())
        cfg = dict(tailres.config(project()), r_lsb_ohm=9.0)
        self.assertIsNone(BinaryTail().install(p, {0: 0, 15: 5}, cfg))
        self.assertEqual(tailres.config(p)['connection'], 'series')
        self.assertIn('parallel', BinaryTail().applicable({'project': project()}))

    def test_noise_of_the_branches_belongs_to_the_array(self):
        from vco_studio.kernel.noise import group_of
        for device in ('R2_0', 'MSW1', 'I0.MN'):
            self.assertEqual(group_of('DUT.RTAIL_N.' + device), 'resistor(RTAIL_N)')

    def test_drawing_is_checked_and_named(self):
        for style in tailres.STYLES:
            graph, resolved = generator.make_graph(project(style=style))
            prep = schematic.prepare('murphy', 'cmos', graph=graph, binding=resolved['binding'])
            self.assertTrue(prep['ok'])
            rows = {(n['path'], n['name']): n['semantic'] for n in prep['names']['nets']}
            self.assertEqual(rows['RTAIL_N', 'BR0'], 'tail_segment_node')
            for side, above in (('TR_N', 'R0_0'), ('TR_P', 'MSW0')):          # NMOS: R on top; PMOS: switch on top
                items = {i['name']: i for i in prep['layout']['cells'][side]['schematic']['instances']}
                other = 'MSW0' if above == 'R0_0' else 'R0_0'
                height = lambda name: sum(y for _, y in items[name]['pins'].values()) / len(items[name]['pins'])
                self.assertGreater(height(above), height(other))

    def test_explicit_length_shrinks_and_direction_turns_it(self):
        p = project(separate_binding())
        p['array_scaling'] = {'tail_array': {'res': {'param': 'l', 'value': 8e-6}}}
        lengths = lambda: [cells(generator.make_graph(p)[0])['n']['R%d_0' % k]['parameters']['l'] for k in range(3)]
        for value, want in zip(lengths(), (8e-6, 4e-6, 2e-6)):
            self.assertAlmostEqual(value, want)
        p['array_scaling']['tail_array']['res'].update(value=2e-6, direction='up')
        for value, want in zip(lengths(), (2e-6, 4e-6, 8e-6)):
            self.assertAlmostEqual(value, want)


class ScalingDirection(unittest.TestCase):
    def test_settings_round_trip_and_refuse_nonsense(self):
        for setting in ({'param': 'l', 'value': 1e-6, 'direction': 'up', 'second': {'param': 'm', 'value': 2.0}},
                        {'second': {'param': 'm', 'value': 2.0}}, {'param': 'l', 'value': 1e-6}):
            row = array_scaling.options({'array_scaling': {'array': {'res': setting}}})['array']['res']
            self.assertEqual(row.record(), setting)
        for bad in ({'param': 'l', 'value': 1e-6, 'direction': 'left'}, {'second': {'param': 'm'}, 'direction': 'up'},
                    {'second': {'param': 'm', 'value': 1.5}}, {'second': {'param': 'm', 'other': 1}}):
            with self.assertRaises(ValueError):
                array_scaling.options({'array_scaling': {'array': {'res': bad}}})

    def test_automatic_direction(self):
        for slot, param, chain, want in (('res', 'l', False, 'down'), ('res', 'r', False, 'down'), ('res', 'w', False, 'up'),
                                         ('res', 'l', True, 'up'), ('cap', 'l', False, 'up'), ('switch', 'nf', False, 'up')):
            self.assertEqual(array_scaling.automatic_direction(slot, param, chain), want)

    def test_second_base_value_is_the_bit_zero_count(self):
        p = catalog.default_project('class_b', 'nmos', binding())
        p['array_scaling'] = {'array': {'switch': {'param': 'nf', 'value': 4, 'second': {'param': 'm', 'value': 2}}}}
        graph, _ = generator.make_graph(p)
        cell = next(c for c in graph['subcircuits'] if c['name'] == array_scaling.bank_cells(graph, 'main')[0])
        switch = next(i for i in cell['instances'] if i['role'] == 'nmos')
        self.assertEqual((switch['parameters']['nf'], switch['parameters']['m']), (4, 2))


class ModelNames(unittest.TestCase):
    CDF = {'model': {'type': 'string', 'default': 'demo_res'}, 'macro': {'type': 'string', 'default': 'iPar("model")'}}

    def test_placeholder_component_name_is_not_a_model(self):
        model = pdkparams.component_model
        self.assertEqual(model({'componentName': 'demo_cap'}, self.CDF), 'demo_cap')
        self.assertEqual(model({'componentName': 'subcircuit'}, self.CDF, 'cell'), 'demo_res')
        self.assertEqual(model({'componentName': 'subcircuit'}, {}, 'cell'), 'cell')
        self.assertEqual(model({'componentName': 'nil'}, self.CDF), 'demo_res')
        loop = {'macro': {'default': 'iPar("model")'}, 'model': {'default': 'iPar("macro")'}}
        self.assertEqual(model({'componentName': 'subcircuit'}, loop, 'cell'), 'cell')

    def test_a_stored_binding_with_the_placeholder_is_repaired(self):
        b = binding()
        self.assertIs(pdkparams.heal_models(b), b)
        good = generator.generate
        res = b['roles']['res']
        want = res['model']
        res['model'] = 'subcircuit'
        res.setdefault('provenance', {})['metadata'] = {'cdf': {'model': {'default': want}}}
        b['module_roles'] = {'tail_array': {'res': copy.deepcopy(res)}}
        with tempfile.TemporaryDirectory() as tmp:
            good(project(b), Path(tmp) / 'g')
            saved = json.loads((Path(tmp) / 'g/binding.json').read_text())
            self.assertEqual(saved['roles']['res']['model'], want)
            self.assertEqual(saved['module_roles']['tail_array']['res']['model'], want)
            self.assertNotIn('subcircuit', (Path(tmp) / 'g/circuit.scs').read_text())


class SeriesExpansion(unittest.TestCase):
    ROLES = {'roles': {'res': {'library': 'pdk', 'cell': 'res', 'model': 'demo_res', 'terminals': {'p': 'A', 'n': 'B'},
                               'netlist_terminal_order': ['p', 'n'], 'netlist_parameter_map': {'l': 'l'},
                               'parameter_map': {'l': 'l'}}}}
    GRAPH = {'name': 'probe', 'ports': [{'name': 'P'}, {'name': 'N'}],
             'instances': [{'name': 'RBP', 'role': 'res', 'nodes': {'p': 'P', 'n': 'N'}, 'parameters': {'l': 1e-6}}]}

    def check(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'netlist'
            path.write_text('// Cell name: Probe\n' + text)
            return native.verify_netlist(path, self.GRAPH, self.ROLES, {'probe': 'Probe'})

    def test_a_chain_of_segments_is_the_one_resistor_of_the_schematic(self):
        self.assertEqual(self.check('RBP_1 (P RBP_1_int) demo_res l=1u\nRBP_2 (RBP_1_int N) demo_res l=1u\n')['instances'], 1)
        # terminals written the other way round inside the chain
        self.check('RBP_1 (P RBP_1_int) demo_res l=1u\nRBP_2 (RBP_2_int RBP_1_int) demo_res l=1u\n'
                   'RBP_3 (RBP_2_int N) demo_res l=1u\n')

    def test_anything_else_is_still_refused(self):
        for text in ('RBP_1 (P x) demo_res l=1u\nRBP_2 (y N) demo_res l=1u\n',                       # open
                     'RBP_1 (P N) demo_res l=1u\nRBP_2 (P N) demo_res l=1u\n',                       # parallel
                     'RBP_1 (P x) demo_res l=1u\nRBP_2 (x N) demo_res l=2u\n',                       # different parts
                     'RBP_1 (P x) demo_res l=2u\nRBP_2 (x N) demo_res l=2u\n',                       # wrong length
                     'RBP_1 (P x) demo_res l=1u\nRBP_2 (x N) demo_res l=1u\nC1 (x N) capacitor c=1f\n'):   # tapped
            with self.assertRaises(RuntimeError):
                self.check(text)


class TotalSizeInCdl(unittest.TestCase):
    """The auCdl netlister writes the size of the whole resistor, not of one segment."""

    def line(self, mapping=None, **fixed):
        from vco_studio.kernel import lvs_cdl
        role = {'model': 'rmod', 'cell': 'rmod', 'cdl': {'model': 'rmod', 'terminal_order': ['p', 'n'],
                                                      'parameters': dict({'l': 'l', 'w': 'w', 'm': 'm'}, **(mapping or {}))}}
        inst = {'name': 'R0', 'role': 'res', 'nodes': {'p': 'A', 'n': 'B'}, 'parameters': {'l': 1e-5, 'w': 1e-6, 'm': 1.0}}
        if fixed:
            inst['cdf_fixed'] = fixed
        graph = {'name': 'G', 'ports': [{'name': 'A'}, {'name': 'B'}], 'instances': [inst], 'subcircuits': []}
        text = lvs_cdl.build(graph, {'roles': {'res': role}}, 'T')['text']
        return next(l for l in text.splitlines() if l.startswith('XR0'))

    def test_segments_multiply_length_or_width(self):
        self.assertIn('l=10u w=1u m=1', self.line())
        self.assertIn('l=10u w=1u m=1', self.line(segments='1'))
        self.assertIn('l=20u w=1u m=1', self.line(segments='2'))
        self.assertIn('l=20u w=1u m=1', self.line(segments='2', connection='Series'))
        self.assertIn('l=10u w=2u m=1', self.line(segments='2', connection='Parallel'))

    def test_a_mapping_that_writes_the_count_keeps_one_segment(self):
        self.assertIn('l=10u', self.line({'segs': 'segments'}, segments='2'))


class GroundPinName(unittest.TestCase):
    def test_gnd_is_the_pin_of_an_inductor_cell_only(self):
        from vco_studio.kernel import lvs_cdl
        def problems(suffix, port):
            names = {'top': 'T', 'naming': 'v2', 'instances': [{'packaged': 'X1', 'cell': suffix}], 'cells': [
                {'suffix': '', 'ports': ['VSS']}, {'suffix': suffix, 'ports': ['P1', port]}]}
            names['nets'] = [{'path': 'X1', 'name': n, 'cell': suffix} for n in ('P1', port)]
            text = '.SUBCKT T VSS\n.ENDS\n.SUBCKT T_%s P1 %s\n.ENDS\n' % (suffix, port)
            return [p for p in lvs_cdl.verify_names(text, names)['differences'] if 'invalid v2 nets' in p]
        self.assertEqual(problems('IND_TANK', 'GND'), [])
        self.assertEqual(len(problems('GM', 'GND')), 1)


class MagnetSymbols(unittest.TestCase):
    def prepare(self, switches, split):
        p = catalog.default_project('class_b', 'nmos', binding())
        if switches is not None:
            p['magnetics'] = {'L_TANK': {'class': 'inductor', 'structure': 'differential_inductor',
                                         'pgs': {'enabled': switches[0]}, 'ring': {'enabled': switches[1]}}}
        graph, resolved = generator.make_graph(p)
        magnets = passive_select.drawn_magnets(dict(p, naming=naming.version(graph)))
        prep = schematic.prepare('class_b', 'nmos', graph=graph, binding=resolved['binding'], magnets=magnets,
                                 logical_split_cell='TOP' if split else None)
        self.assertTrue(prep['ok'])
        return prep

    def test_ground_pin_follows_pgs_and_ring_in_both_hierarchies(self):
        for split in (False, True):
            for switches in (None, (True, False), (False, True), (False, False)):
                prep = self.prepare(switches, split)
                grounded = switches is None or any(switches)
                cells_ = {s['name']: s for s in [prep['packaged'], *prep['packaged']['subcircuits']]}
                tank = cells_['IND_TANK']
                self.assertEqual('GND' in [q['name'] for q in tank['ports']], grounded)
                self.assertEqual('GND' in prep['layout']['cells']['IND_TANK']['symbol']['pins'], grounded)
                inst = next(i for s in cells_.values() for i in s['instances'] if i['name'] == 'L_TANK')
                self.assertEqual(inst['nodes'].get('GND'), ('PGS_GND' if split else 'VSS') if grounded else None)
                if split:
                    top = prep['packaged']['instances'][-1]['nodes']
                    self.assertEqual(top.get('PGS_GND'), 'VSS' if grounded else None)
                self.assertEqual(prep['magnet_ports']['ground'], {'IND_TANK': 'GND'} if grounded else {})

    def test_native_export_uses_it_and_a_plain_prepare_does_not(self):
        p = catalog.default_project('class_b', 'nmos', binding())
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            generator.generate(p, tmp / 'g')
            native.export_generated(tmp / 'g', {'library': 'L', 'cell': 'C', 'workspace': str(tmp)}, tmp / 'n')
            packaged = json.loads((tmp / 'n/packaged-graph.json').read_text())
            tank = next(s for s in packaged['subcircuits'] if s['name'] == 'IND_TANK')
            self.assertIn('GND', [q['name'] for q in tank['ports']])
        graph, resolved = generator.make_graph(p)
        plain = schematic.prepare('class_b', 'nmos', graph=graph, binding=resolved['binding'])
        self.assertEqual(plain['magnet_ports']['ground'], {})


@unittest.skipUnless(os.environ.get('DISPLAY'), 'needs a display')
class SettingsWindow(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        from vco_studio.studio.ui import StudioApp
        self.tmp = tempfile.TemporaryDirectory()
        self.root = tk.Tk()
        self.app = StudioApp(self.root, project=project(), runtime=Path(self.tmp.name) / 'runtime')
        self.panel = self.app.array_panel
        self.panel.refresh()

    def tearDown(self):
        self.root.destroy()
        self.tmp.cleanup()

    def widgets(self):
        return [w for frame in self.panel.module_devices.values() for w in frame.winfo_children()]

    def test_apply_keeps_the_window_and_the_device_lines(self):
        for key in (('array', 'res'), ('array', 'cap'), ('tail_array', 'res'), ('array', 'switch')):
            dialog = self.panel.open_settings(key)
            name = next(n for n in dialog.fields if n not in dialog.roles() and dialog.written.get(n))
            before = self.widgets()
            dialog.set_value(name, dialog.written[name] if dialog.device.get('limits') else '2')
            dialog.apply()
            self.panel.refresh()
            self.assertTrue(dialog.alive(), key)
            self.assertIs(self.panel.dialogs[key], dialog)
            self.assertEqual(self.widgets(), before)
            self.assertEqual(dialog.fields[name]['mark'].get(), '●')
            dialog.cancel()

    def test_scaling_parameter_is_edited_in_its_own_row_with_a_direction(self):
        key = ('tail_array', 'res')
        dialog = self.panel.open_settings(key)
        length = next(n for n, canon in dialog.labels.items() if canon == 'l')
        dialog.first_box.set(length)
        dialog.first_box.event_generate('<<ComboboxSelected>>')
        self.assertIn('smaller', dialog.direction_var.get())
        self.assertEqual(dialog.fields[length]['mark'].get(), '1st')
        self.assertEqual(str(dialog.fields[length]['widget'].cget('state')), 'normal')
        dialog.set_value(length, '8u')                          # the row itself, no second entry
        self.assertIn('8u  →  4u  →  2u', dialog.preview.get())
        self.assertAlmostEqual(pdkparams._number(dialog.writes()[length]), 8e-6)       # the PDK callbacks see it
        second = dialog.second_name()
        dialog.set_value(second, '2')
        dialog.direction_box.set(next(k for k, v in dialog.directions.items() if v == 'up'))
        dialog.direction_box.event_generate('<<ComboboxSelected>>')
        self.assertIn('8u  →  16u  →  32u', dialog.preview.get())
        dialog.ok()
        stored = self.app.collect_project()['array_scaling']['tail_array']['res']
        self.assertEqual(stored, {'param': 'l', 'value': stored['value'], 'direction': 'up',
                                  'second': {'param': dialog.second_labels[second], 'value': 2.0}})
        self.assertAlmostEqual(stored['value'], 8e-6)
        self.assertNotIn('device_parameters', self.app.collect_project())
        self.app.apply_project(json.loads(json.dumps(self.app.collect_project())))
        self.panel.refresh()
        dialog = self.panel.open_settings(key)
        self.assertEqual((dialog.first_var.get(), dialog.direction(), dialog.fields[second]['var'].get()), (length, 'up', '2'))

    def test_callback_results_are_shown_in_the_value_column(self):
        dialog = self.panel.open_settings(('array', 'res'))
        entry = lambda text: {'prompt': 'Total resistance', 'units': 'resistance', 'value': text, 'stored': True, 'default': '1K'}
        for text in ('11.7K', '3.21K'):
            dialog.show_result(dialog.writes(), {'parameters': {}, 'fields': {'rtot': entry(text)}, 'callback_errors': []})
            self.assertEqual((dialog.fields['rtot']['var'].get(), dialog.fields['rtot']['pdk'].get()), (text, text))
        self.assertNotIn('rtot', dialog.fixed)

    def test_connection_field(self):
        on, _style, connection = self.app.tail_vars
        self.assertEqual(connection.get(), 'parallel')
        connection.set('series')
        self.assertEqual(self.app.collect_project()['tail_r'], {'r_lsb_ohm': tailres.DEFAULT_R_LSB_OHM, 'style': 'binary'})
        self.app.apply_project(dict(self.app.collect_project(), tail_r={'r_lsb_ohm': 7}))
        self.assertEqual(self.app.tail_vars[2].get(), 'series')


if __name__ == '__main__':
    unittest.main()
