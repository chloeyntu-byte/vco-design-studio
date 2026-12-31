"""Device selection, sizing and DC resistance estimates for the generated tail array."""

import fixture_env  # noqa: F401 - use only the shipped synthetic binding
from fixture_env import needs_packs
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
    def test_cdf_resolver_accepts_both_resistor_terminal_counts(self):
        from test_module_devices import resolve

        for master, has_bulk in (('rpoly_x', False), ('rpoly_x_3t', True)):
            with self.subTest(master=master):
                b = resolve({'res@tail_array': master, 'switch@tail_array': 'n_lvt_x_rf'})
                slots = b['module_roles']['tail_array']
                self.assertEqual(b['unresolved'], [])
                self.assertEqual('b' in slots['res']['terminals'], has_bulk)
                self.assertEqual(slots['switch']['cell'], 'n_lvt_x_rf')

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
