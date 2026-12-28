"""Device selection, sizing and DC resistance estimates for the generated tail array."""

import fixture_env  # noqa: F401 - use only the shipped synthetic binding
import os
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from vco_studio.kernel import array_scaling, catalog, generator, native, tailres
from vco_studio.kernel.common import ROOT, read_json


def binding():
    return read_json(ROOT / 'data/pdk_bindings/demo_a.json')


def project(devices=None, style='binary'):
    p = catalog.default_project('murphy', 'cmos', devices or binding())
    p['tail_r'] = {'r_lsb_ohm': 8, 'r_lsb_ohm_p': 10, 'style': style}
    return p


def separate_binding():
    devices = binding()
    nmos, pmos, res = (deepcopy(devices['roles'][key]) for key in ('nmos', 'pmos', 'res'))
    nmos.update(cell='n_lvt_tail', model='demo_tail_nmos')
    nmos['parameter_map']['m'] = 'Multiplicity'
    pmos.update(cell='p_lvt_tail', model='demo_tail_pmos')
    res.update(cell='res_tail_3t', model='demo_tail_res', bulk_terminal='SUB')
    res['terminals']['b'] = 'SUB'
    res['netlist_terminal_order'].append('b')
    res['parameter_map'].update(l='StripLength', segments='SeriesSegments')
    res['netlist_parameter_map']['segments'] = 'nseg'
    devices['module_roles'] = {'tail_array': {'switch': nmos, 'switch_p': pmos, 'res': res}}
    return devices


def cells(graph):
    return {cell['side']: {inst['name']: inst for inst in cell['instances']}
            for cell in graph['subcircuits'] if cell.get('kind') == tailres.ROLE}


class TailArrayTests(unittest.TestCase):
    def test_module_inheritance_legacy_role_and_terminal_wiring(self):
        b = separate_binding()
        tail = b['module_roles'].pop('tail_array')
        b['module_roles']['array'] = {'switch': tail['switch'], 'switch_p': tail['switch_p']}
        b['roles']['res_tail'] = dict(tail['res'], cell='legacy_3t')
        g, _ = generator.make_graph(project(b))
        self.assertEqual(cells(g)['n']['MSW0']['binding_role'], 'nmos@array')
        self.assertEqual(cells(g)['p']['MSW0']['binding_role'], 'pmos@array')
        self.assertEqual(cells(g)['n']['R0_0']['binding_role'], 'res_tail')
        self.assertEqual(cells(g)['n']['R0_0']['nodes']['b'], 'VSS')
        self.assertEqual(cells(g)['p']['R0_0']['nodes']['b'], 'VSS')
        b['module_roles']['tail_array'] = {'res': tail['res']}
        g, resolved = generator.make_graph(project(b))
        self.assertEqual(cells(g)['n']['R0_0']['binding_role'], 'res@tail_array')
        self.assertNotIn('res@tail_array', b['roles'])
        self.assertEqual(resolved['binding']['roles']['res@tail_array']['cell'], 'res_tail_3t')
        b['module_roles']['tail_array']['res'] = dict(tail['res'], terminals={'p': 'P', 'n': 'N'},
                                                     bulk_terminal=None, netlist_terminal_order=['p', 'n'])
        g, _ = generator.make_graph(project(b))
        self.assertNotIn('b', cells(g)['p']['R0_0']['nodes'])

    def test_cdf_resolver_accepts_both_resistor_terminal_counts(self):
        from test_module_devices import resolve

        for master, has_bulk in (('rpoly_x', False), ('rpoly_x_3t', True)):
            with self.subTest(master=master):
                b = resolve({'res@tail_array': master, 'switch@tail_array': 'n_lvt_x_rf'})
                slots = b['module_roles']['tail_array']
                self.assertEqual(b['unresolved'], [])
                self.assertEqual('b' in slots['res']['terminals'], has_bulk)
                self.assertEqual(slots['switch']['cell'], 'n_lvt_x_rf')

    def test_explicit_bit_weights_change_netlist_and_native(self):
        p = project(separate_binding())
        p['array_scaling'] = {'tail_array': {'switch': {'param': 'm', 'value': 2},
                                             'res': {'param': 'l', 'value': '3u'}}}
        g, resolved = generator.make_graph(p)
        self.assertEqual(array_scaling.module_for('tail'), 'tail_array')
        for side, instances in cells(g).items():
            self.assertEqual([instances['R%d_0' % bit]['parameters']['l'] for bit in range(3)],
                             [3e-6, 6e-6, 12e-6])
            self.assertNotIn('R2_3', instances)
            if side == 'n':
                self.assertEqual([instances['MSW%d' % bit]['parameters']['m'] for bit in range(3)], [2, 4, 8])
        self.assertEqual(resolved['binding']['roles']['res@tail_array']['parameter_map']['l'], 'StripLength')
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            base = dict(p)
            base.pop('array_scaling')
            generator.generate(base, output / 'base')
            generator.generate(p, output / 'edited')
            before = (output / 'base/circuit.scs').read_text()
            deck = (output / 'edited/circuit.scs').read_text()
            self.assertNotEqual(before, deck)
            self.assertRegex(deck, r'R2_0 .* demo_tail_res .*l=1.2e-05')
            self.assertRegex(deck, r'MSW2 .* demo_tail_nmos .*m=8\b')
            self.assertRegex(deck, r'MSW2 .* demo_tail_pmos ')
            receipt = native.export_generated(output / 'edited', {'library': 'example_output', 'cell': 'vco'},
                                              output / 'native')
            self.assertEqual(receipt['status'], 'prepared')
            skill = (output / 'native/build.il').read_text()
            self.assertIn('dbReplaceProp(i "StripLength" "string" "12u")', skill)
            self.assertIn('dbReplaceProp(i "Multiplicity" "string" "8")', skill)
            connections = read_json(output / 'native/expected-connectivity.json')
            self.assertIn(['vco_TR_N', 'R0_0', 'SUB', 'VSS'], connections)
            self.assertIn(['vco_TR_P', 'R0_0', 'SUB', 'VSS'], connections)

    def test_series_segments_thermometer_and_parallel_unit_edits(self):
        p = project(separate_binding(), style='thermometer')
        p['array_scaling'] = {'tail_array': {'res': {'param': 'segments', 'value': 2},
                                             'switch_p': {'param': 'nf', 'value': 3}}}
        g, resolved = generator.make_graph(p)
        self.assertEqual(cells(g)['p']['MSW6']['parameters']['nf'], 3)
        self.assertEqual(cells(g)['p']['R6_0']['parameters']['segments'], 2)
        self.assertRegex(generator.emit_circuit(g, resolved['binding']), r'R6_0 .* nseg=2\b')
        p['tail_r']['style'] = 'binary'
        g, _ = generator.make_graph(p)
        self.assertEqual(cells(g)['p']['MSW2']['parameters']['nf'], 12)
        self.assertEqual(cells(g)['p']['R2_0']['parameters']['segments'], 8)
        for param, value in (('w', 15e-6), ('m', 3)):
            p['array_scaling']['tail_array']['res'] = {'param': param, 'value': value}
            g, _ = generator.make_graph(p)
            self.assertEqual(cells(g)['p']['R2_3']['parameters'][param], value)
        p.pop('tail_r')
        with self.assertRaisesRegex(ValueError, 'No tail array'):
            generator.make_graph(p)

    def test_length_limit_splits_tail_resistors_in_series(self):
        binding = separate_binding()
        role = binding['module_roles']['tail_array']['res']
        role['limits']['l'] = [1e-6, 5e-6]
        p = project(binding)
        p['array_scaling'] = {'tail_array': {'res': {'param': 'l', 'value': '3u', 'second': {'param': 'm'}}}}
        graph, _ = generator.make_graph(p)
        for side, row in cells(graph).items():
            with self.subTest(side=side):
                high = [inst for name, inst in row.items() if name.startswith('R2_')]
                self.assertEqual(len(high), 3)
                self.assertEqual(high[0]['nodes']['n'], high[1]['nodes']['p'])
                self.assertEqual(high[1]['nodes']['n'], high[2]['nodes']['p'])
                self.assertAlmostEqual(sum(inst['parameters']['l'] for inst in high), 12e-6)
                self.assertEqual(array_scaling.sizing(high[0])['second']['series_copies'], 3)

    def test_class_b_test_attachment_scales_value_parameter(self):
        p = catalog.default_project('class_b', 'nmos', binding(), naming='v1')
        p['tail_r'] = {'r_lsb_ohm': 8}
        p['binding']['module_roles'] = {'tail_array': {'res': {
            'library': 'analogLib', 'cell': 'res', 'model': 'resistor',
            'terminals': {'p': 'PLUS', 'n': 'MINUS'}, 'netlist_terminal_order': ['p', 'n'],
            'parameter_map': {'r': 'r'},
        }}}
        p['array_scaling'] = {'tail_array': {'res': {'param': 'r', 'value': 9}}}
        variant = catalog.get_variant('class_b', 'nmos')
        variant['electrical']['tail_r'] = {'n': {'terminals': ['MN1.s', 'MN2.s']}}
        with patch.object(catalog, 'get_variant', return_value=variant):
            graph, resolved = generator.make_graph(p)
        deck = generator.emit_circuit(graph, resolved['binding'])
        self.assertRegex(deck, r'R2_0 .* resistor r=36\b')
        self.assertEqual(tailres.estimate(graph, resolved['binding'])['n']['code_ohm'][7], 63)

    def test_cdf_value_and_sheet_fallback_follow_realized_geometry(self):
        for field in ('r', 'res', 'resistance', 'rval', 'R', 'Resistance', 'total resistance', 'readback'):
            cdf = {field: {'default': '1.2 kΩ', 'prompt': 'Total resistance'}}
            self.assertEqual(tailres.binding_resistance({'cdf': cdf}), (1200, field))
        b = separate_binding()
        res = b['module_roles']['tail_array']['res']
        res.pop('resistance_model')
        res['cdf'] = {'displayValue': {'default': '12', 'units': 'ohms', 'prompt': 'Total resistance'}}
        p = project(b)
        p['array_scaling'] = {'tail_array': {'res': {'param': 'segments', 'value': 2}}}
        g, resolved = generator.make_graph(p)
        estimate = tailres.estimate(g, resolved['binding'])
        self.assertEqual(estimate['n']['lsb_ohm'], 24)
        self.assertEqual(estimate['n']['code_ohm'][7], 168)
        self.assertEqual(estimate['n']['code_ohm'][0], 0)
        self.assertLess(estimate['n']['code_ohm'][0], estimate['n']['code_ohm'][1])
        res.pop('cdf')
        g, resolved = generator.make_graph(p)
        estimate = tailres.estimate(g, resolved['binding'])
        self.assertEqual(estimate['p']['lsb_ohm'], 200)
        self.assertEqual(estimate['p']['code_ohm'][7], 1400)
        self.assertIn('Rough sheet estimate', estimate['p']['sources'][0])


class TailOptionTests(unittest.TestCase):
    def test_project_edit_set_tail_r_on_off_and_unsupported(self):
        from vco_studio.cli import InvalidRequest, _set_overrides
        p = catalog.default_project('murphy', 'nmos', binding())
        _set_overrides(p, ['tail_r=on', 'tail_r.style=thermometer', 'tail_r.r_lsb_ohm=12'])
        self.assertEqual(p['tail_r'], {'connection': 'parallel', 'r_lsb_ohm': 12, 'style': 'thermometer'})
        generator.make_graph(p)
        p['array_scaling'] = {'tail_array': {'res': {'param': 'l', 'value': 3e-6}},
                              'array': {'cap': {'param': 'c', 'value': 1e-13}}}
        _set_overrides(p, ['tail_r=off'])
        self.assertNotIn('tail_r', p)
        self.assertEqual(set(p['array_scaling']), {'array'})
        _set_overrides(p, ['tail_r={"r_lsb_ohm": 5}'])
        self.assertEqual(p['tail_r'], {'r_lsb_ohm': 5})
        with self.assertRaises(InvalidRequest):
            _set_overrides(p, ['tail_r={"r_lsb_ohm": -1}'])
        with self.assertRaisesRegex(InvalidRequest, 'current source'):
            _set_overrides(catalog.default_project('class_b', 'tail', binding()), ['tail_r=on'])
        with self.assertRaisesRegex(InvalidRequest, 'current source'):
            _set_overrides(catalog.default_project('hegazi', 'tail', binding()), ['tail_r=on'])

    def test_supported_structures(self):
        expected = {('murphy', 'nmos'), ('murphy', 'cmos'), ('lim', 'inverse_f'), ('guo', 'wideband'),
                    ('du', 'autotracking'), ('hegazi', 'voltage'), ('class_b', 'nmos'), ('class_b', 'cmos')}
        found = {(f['id'], v['id']) for f in catalog.list_studio_families() for v in f['variants']
                 if tailres.supported(f['id'], v['id'])[0]}
        self.assertEqual(found, expected)


class ClassBTailTests(unittest.TestCase):
    def test_class_b_nmos_and_cmos_attach_the_n_side(self):
        from vco_studio.autodesign import gainmodel
        for variant, vdc in (('nmos', False), ('cmos', True)):
            with self.subTest(variant=variant):
                p = catalog.default_project('class_b', variant, binding())
                p['tail_r'] = {'r_lsb_ohm': 8}
                g, resolved = generator.make_graph(p)
                self.assertEqual(sorted(g['tail_r']['sides']), ['n'])
                self.assertEqual(g['tail_r']['sides']['n']['moved'], ['MN1.s', 'MN2.s'])
                self.assertEqual(g['tail_r']['resistor_role'], 'res')        # the binding's PDK resistor
                ports = [port['name'] for port in g['ports']]
                self.assertEqual([x for x in ports if x.startswith('TAIL_B')], ['TAIL_B2', 'TAIL_B1', 'TAIL_B0'])
                self.assertEqual('VDC' in ports, vdc)
                deck = generator.emit_circuit(g, resolved['binding'])
                self.assertIn('TR_N', deck)
                self.assertNotIn('TR_P', deck)
                self.assertFalse(tailres.auto_stage('class_b', variant))
                why = gainmodel._tail_applicable({'project': p, 'cell': {}})
                self.assertIn('designer option only', why)
        self.assertTrue(tailres.auto_stage('murphy', 'nmos'))
        self.assertEqual(tailres.supported('class_b', 'tail')[0], False)
        with tempfile.TemporaryDirectory() as tmp:
            p = catalog.default_project('class_b', 'nmos', binding())
            p['tail_r'] = {'r_lsb_ohm': 8}
            generator.generate(p, Path(tmp) / 'gen')
            receipt = native.export_generated(Path(tmp) / 'gen', {'library': 'example_output', 'cell': 'vco'},
                                              Path(tmp) / 'native')
            self.assertEqual(receipt['status'], 'prepared')
            connections = read_json(Path(tmp) / 'native/expected-connectivity.json')
            self.assertTrue(any(row[0] == 'vco_TR_N' for row in connections))

    def test_topology_drawing_shows_the_array_and_matches_the_schematic(self):
        from vco_studio.kernel import schematic, topology_view as T
        for family, variant in sorted({(f['id'], v['id']) for f in catalog.list_studio_families()
                                       for v in f['variants'] if tailres.supported(f['id'], v['id'])[0]}):
            attach, _ = tailres.attachment(family, variant)
            with self.subTest(structure=(family, variant)):
                p = catalog.default_project(family, variant, binding())
                p.update(tail_r={'r_lsb_ohm': 8}, naming='v1')
                graph, _ = generator.make_graph(p)
                packaged, _ = T.packaged_for(family, variant, graph)
                rec = catalog.electrical(family, variant)['tail_r']
                spec = T.load_ui(family, variant)
                drawn = T.tail_overlay(spec, {k: rec[k] for k in attach}, tailres.config(p),
                                       links=tailres.link_pairs(family, variant), packaged=packaged)
                self.assertEqual([x for x in drawn['tail_overlay'] if x.startswith('RTAIL')],
                                 ['RTAIL_' + side.upper() for side in sorted(attach)])
                check = schematic.connectivity_check(T.drawing_cell(drawn, packaged))
                self.assertTrue(check['ok'], check.get('errors'))
                self.assertTrue(T.coverage(drawn, packaged)['ok'])
                self.assertNotIn('tail_overlay', spec)            # the pack drawing is not changed
                self.assertIs(T.tail_overlay(spec, None), spec)


class TailSwitchWidthTests(unittest.TestCase):
    def test_tail_switch_width_follows_bit_weight(self):
        p = catalog.default_project('class_b', 'nmos', binding())
        p['tail_r'] = {'r_lsb_ohm': 8}
        p['array_scaling'] = {'tail_array': {'switch': {'param': 'w', 'value': '1u'}}}
        graph, _ = generator.make_graph(p)
        sw = [cells(graph)['n']['MSW%d' % k]['parameters'] for k in range(3)]
        self.assertEqual([round(x['w'] * x['nf'] * x['m'] / (sw[0]['w'] * sw[0]['nf'] * sw[0]['m']), 6) for x in sw],
                         [1, 2, 4])
        self.assertAlmostEqual(sw[0]['w'], 1e-6)


class PdkChangeWarningTests(unittest.TestCase):
    def test_changed_cdf_values_are_warnings_only(self):
        from types import SimpleNamespace
        from vco_studio.kernel import cdfprobe
        from vco_studio.studio.ui_array import ArrayPanel
        p = project(separate_binding())
        graph, resolved = generator.make_graph(p)
        members = [m for m in array_scaling.instances(graph) if m[2]['slot'] == 'switch']
        inst = members[0][1]
        device = resolved['binding']['roles'][inst.get('binding_role') or inst['role']]
        req = cdfprobe.request(inst['role'], device, inst['parameters'])
        # a bank sized without an explicit split: every parameter but the MOS length scales
        first = 'nf'
        fake = SimpleNamespace(probe_cache=SimpleNamespace(values={req: {
            'parameters': {'l': {'requested': '60n', 'actual': '180n'}, 'w': {'requested': '5u', 'actual': '5u'},
                           first: {'requested': '7', 'actual': '6'}},
            'callback_errors': []}}))
        text = ArrayPanel._pdk_changes(fake, members, resolved['binding'])
        # the scaling parameter keeps its warning; a non-scaling value the PDK sets (a MOS length) is used silently
        self.assertIn('%s 7 → 6' % first, text)
        self.assertIn('Warning', text)
        self.assertNotIn('l 60n', text)
        self.assertNotIn('w 5u', text)
        fake.probe_cache.values = {req: {'parameters': {'l': {'requested': '60n', 'actual': '180n'}},
                                         'callback_errors': []}}
        self.assertEqual(ArrayPanel._pdk_changes(fake, members, resolved['binding']), '')
        fake.probe_cache.values = {}
        self.assertEqual(ArrayPanel._pdk_changes(fake, members, resolved['binding']), '')


@unittest.skipUnless(os.environ.get('DISPLAY'), 'Requires actual X11 display')
class TailArrayUI(unittest.TestCase):
    def test_device_visibility_vt_and_sizing_round_trip(self):
        import tkinter as tk
        from vco_studio.studio.ui import StudioApp

        with tempfile.TemporaryDirectory() as tmp:
            root = tk.Tk()
            try:
                p = project(separate_binding())
                app = StudioApp(root, project=p, runtime=Path(tmp) / 'runtime')
                root.update_idletasks()
                panel = app.device_rows
                self.assertTrue(panel.groups['tail_array']['frame'].winfo_manager())
                self.assertTrue(panel.tail_separate.get())
                panel.set_cells(['n_lvt_tail', 'n_svt_tail', 'p_lvt_tail'])
                self.assertEqual(panel.set_vt(('tail_array', 'switch'), 'svt'), 'n_svt_tail')
                self.assertEqual(panel.selections()['switch@tail_array']['cell'], 'n_svt_tail')
                panel.tail_separate.set(False)
                panel._toggle_devices('tail_array')
                self.assertFalse(any(key.endswith('@tail_array') for key in panel.selections()))
                app.apply_project(p)
                app.array_panel.refresh()
                self.assertTrue(app.array_panel.sections['tail_array'].shown)
                dialog = app.array_panel.open_settings(('tail_array', 'res'))
                self.assertIn('StripLength', dialog.first_box.cget('values'))
                dialog.first_var.set('StripLength')
                dialog._first_chosen()
                dialog.value_var.set('3u')
                dialog.ok()
                app.array_panel.refresh()
                self.assertIn('R_LSB 1 Ω', app.array_panel.sections['tail_array'].summary.get())
                saved = app.collect_project()
                self.assertEqual(saved['array_scaling']['tail_array']['res'],
                                 {'param': 'l', 'value': 3e-6, 'second': {'param': 'm'}})
                self.assertIn('LSB 1 Ω', app.array_panel.tail_note.get())
                self.assertIn('7:', app.array_panel.tail_note.get())
                self.assertIn('Resistor network codes in Ω', app.array_panel.tail_note.get())
                app.apply_project(saved)
                app.array_panel.refresh()
                dialog = app.array_panel.open_settings(('tail_array', 'res'))
                self.assertEqual(dialog.first_var.get(), 'StripLength')
                dialog.cancel()
                app.apply_project(catalog.default_project('class_b', 'nmos', binding()))
                app.array_panel.refresh()
                self.assertFalse(panel.groups['tail_array']['frame'].winfo_manager())
                self.assertFalse(any(key[0] == 'tail_array' for key in app.array_panel.rows))
                self.assertFalse(app.array_panel.tail_detail.winfo_manager())
                self.assertFalse(app.array_panel.sections['tail_array'].shown)
            finally:
                root.destroy()

    def test_tail_checkbox_survives_passive_ok_and_drops_tail_sizing(self):
        import tkinter as tk
        from vco_studio.studio.ui import StudioApp

        with tempfile.TemporaryDirectory() as tmp:
            root = tk.Tk()
            try:
                p = catalog.default_project('murphy', 'nmos', binding())
                app = StudioApp(root, project=p, runtime=Path(tmp) / 'runtime')
                root.update_idletasks()
                on, style, _connection = app.tail_vars       # no ideal LSB field on the Design tab (PDK devices)
                self.assertFalse(on.get())
                on.set(True)
                style.set('thermometer')
                self.assertEqual(app.collect_project()['tail_r'],
                                 dict(tailres.NEW_ARRAY, style='thermometer'))
                self.assertTrue(app.device_rows.groups['tail_array']['frame'].winfo_manager())
                app.set_magnetics({})        # Passive structures dialog OK with the defaults
                self.assertIn('tail_r', app.collect_project())
                app.array_panel.edits[('tail_array', 'res')] = ('l', '3u', None)
                app.array_panel.fixed['tail_array'] = {'res': {'mismatchflag': '1'}}
                self.assertIn('tail_array', app.collect_project()['array_scaling'])
                self.assertIn('tail_array', app.collect_project()['device_parameters'])
                on.set(False)
                saved = app.collect_project()
                self.assertNotIn('tail_r', saved)
                self.assertNotIn('tail_array', saved.get('array_scaling', {}))
                self.assertNotIn('device_parameters', saved)
                generator.make_graph(saved)
                on.set(True)
                app.apply_project(dict(saved, tail_r={'r_lsb_ohm': 7, 'style': 'binary'}))
                self.assertTrue(app.tail_vars[0].get())
                self.assertEqual(app.collect_project()['tail_r']['r_lsb_ohm'], 7)   # kept from the project file
                app.apply_project(catalog.default_project('class_b', 'tail', binding()))
                self.assertIsNone(app.tail_vars)
            finally:
                root.destroy()


@unittest.skipUnless(os.environ.get('DISPLAY'), 'Requires actual X11 display')
class ClassBTailUI(unittest.TestCase):
    def test_class_b_checkbox_rows_and_live_topology(self):
        import tkinter as tk
        from vco_studio.studio.ui import StudioApp

        with tempfile.TemporaryDirectory() as tmp:
            root = tk.Tk()
            try:
                app = StudioApp(root, project=catalog.default_project('class_b', 'nmos', binding()),
                                runtime=Path(tmp) / 'runtime')
                root.update_idletasks()
                self.assertIsNotNone(app.tail_vars)
                self.assertNotIn('tail_overlay', app.topology.spec)
                on = app.tail_vars[0]
                on.set(True)
                root.update_idletasks()
                self.assertEqual(app.topology.spec['tail_overlay'], ['RTAIL_N'])
                self.assertTrue(app.topology.canvas.find_withtag('RTAIL_N'))
                app.array_panel.refresh()
                self.assertIn(('tail_array', 'res'), app.array_panel.rows)
                self.assertIn(('tail_array', 'switch'), app.array_panel.rows)
                self.assertNotIn(('tail_array', 'switch_p'), app.array_panel.rows)
                row = app.array_panel.open_settings(('tail_array', 'res'))
                self.assertGreater(len(row.first_box.cget('values')), 1)       # Auto + the CDF names
                row.cancel()
                switch = app.array_panel.open_settings(('tail_array', 'switch'))
                names = binding()['roles']['nmos']['parameter_map']
                for key in ('nf', 'm', 'w', 'l'):                                # like the capacitor array switch
                    self.assertIn(names[key], switch.first_box.cget('values'))
                switch.cancel()
                on.set(False)
                root.update_idletasks()
                self.assertNotIn('tail_overlay', app.topology.spec)
                self.assertFalse(app.topology.canvas.find_withtag('RTAIL_N'))
                app.apply_project(catalog.default_project('class_b', 'tail', binding()))
                self.assertIsNone(app.tail_vars)
            finally:
                root.destroy()
