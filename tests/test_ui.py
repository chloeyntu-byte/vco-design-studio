import fixture_env  # noqa: F401 - test bindings, no user site
from fixture_env import needs_packs
import copy
import json
import os
from pathlib import Path
import tempfile
from unittest import mock
import time
import tkinter as tk
import unittest

from synthetic_topology import with_two_banks
from vco_studio.kernel import catalog
from vco_studio.kernel.drawing import connectivity, graph_views, concept_model
from vco_studio.studio.ui import StudioApp, read_json, register_definitions, runtime_root, save_json


class UIDataTests(unittest.TestCase):
    def test_controllable_register_definitions(self):
        variant = with_two_banks()
        self.assertEqual(set(register_definitions(variant)), {'main', 'aux'})
        variant['graph']['registers'][1]['controllable'] = False
        self.assertEqual(set(register_definitions(variant)), {'main'})

    def test_atomic_project_backup(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'project.json'
            first = {'schema':'vco.project.v1', 'family':'class_b'}
            second = dict(first, variant='tail')
            save_json(path, first)
            save_json(path, second)
            self.assertEqual(read_json(path, 'vco.project.v1'), second)
            backups = list(Path(folder).glob('project.json.bak-*'))
            self.assertEqual(len(backups),1)
            self.assertEqual(json.loads(backups[0].read_text()),first)
            self.assertFalse(list(Path(folder).glob('*.tmp')))
            with self.assertRaises(ValueError):
                read_json(path, 'vco.binding.v1')

    def test_runtime_separation(self):
        from vco_studio.studio.ui import INSTALL_ROOT
        with self.assertRaises(ValueError):
            runtime_root(runtime=INSTALL_ROOT/'runtime')
        self.assertEqual(runtime_root(workspace='/tmp/vco-project'), Path('/tmp/vco-project/vco-design-studio_runtime'))


@unittest.skipUnless(os.environ.get('DISPLAY'), 'Requires actual X11 display')
class ActualTkTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = tk.Tk()
        self.app = StudioApp(self.root, runtime=Path(self.temp.name)/'runtime')
        self.root.update()

    def tearDown(self):
        self.root.destroy()
        self.temp.cleanup()

    def pump(self, until=None, timeout=3):
        stop = time.monotonic()+timeout
        while time.monotonic()<stop:
            self.root.update()
            if until and until():
                return
            time.sleep(.015)
        if until:
            self.fail('Timed out waiting for UI condition')

    def test_actual_family_tabs_and_project_roundtrip(self):
        for family in catalog.list_studio_families():
            self.app._choose_family(family['id'])
            for i, entry in enumerate(family['variants']):
                self.app.variant_box.current(i)
                self.app._choose_variant()
                self.root.update()
                self.assertEqual(self.app.variant_id.get(), entry['id'])
                expected = register_definitions(catalog.get_variant(family['id'], entry['id']))
                self.assertEqual(set(self.app.register_vars), set(expected))
                self.assertEqual(self.app.pages.select(), str(self.app.topology))   # a structure opens on its topology
                self.root.update()
                self.assertTrue(self.app.viewer.canvas.find_all())
                self.assertEqual(self.app.viewer.cell_name, self.app.viewer.design['top'])
                top = self.app.viewer.design['cells'][self.app.viewer.design['top']]
                if family['id'] == 'class_b':
                    self.assertEqual('MB' in {i['name'] for i in top['instances']}, entry['id'] == 'tail')
                p = self.app.collect_project()
                p['registers']['main'] = {'bits':3,'value':2}
                p['tools'] = {'spectre':'/explicit/solver'}
                p['spec'] = {'power_max_mw':12}
                self.app.apply_project(p)
                self.assertEqual(self.app.collect_project()['registers']['main'], p['registers']['main'])
                self.assertEqual(set(self.app.parameter_vars), {'frequency_guess_ghz'})
                for key in ('vdd', 'vdc', 'temp_c'):
                    self.assertEqual(self.app.collect_project()['parameters'].get(key), p['parameters'].get(key))
                self.assertEqual(self.app.collect_project()['tools'], p['tools'])
                self.assertEqual(self.app.collect_project()['spec'], p['spec'])
        self.root.geometry('1024x768')
        self.pump(timeout=.15)
        self.assertTrue(self.app.log_text.winfo_ismapped())
        self.assertLessEqual(self.app.log_text.winfo_rooty()+self.app.log_text.winfo_height(), self.root.winfo_rooty()+self.root.winfo_height())
        self.assertGreater(self.app.topology.canvas.winfo_width(), 400)
        self.app.pages.select(self.app.viewer)
        self.pump(timeout=.15)
        self.assertGreater(self.app.viewer.canvas.winfo_width(), 400)
        self.app.settings.select(1)
        self.root.update()
        # library and PDK detection is folded behind one button; the device bindings stay visible
        self.assertTrue(self.app.roles_frame.winfo_ismapped())
        self.assertFalse(self.app.worklib.frame.winfo_ismapped())
        self.app._toggle_detect()
        self.root.update()
        self.assertTrue(self.app.worklib.frame.winfo_ismapped())
        self.app._toggle_detect()

    def test_page_order_guide_and_advanced_tools(self):
        app = self.app
        titles = [app.pages.tab(t, 'text') for t in app.pages.tabs()]
        self.assertEqual(titles, ['Topology', 'Circuit graph', 'Devices and nets', 'Advanced tools (optional)', 'Design hand-off'])
        self.assertEqual(app.pages.select(), str(app.topology))
        self.assertFalse(hasattr(app, 'concept'))                       # the concept diagram is gone
        app.load_example()
        app.topology.guide_button.invoke()
        self.root.update()
        text = app.guide_text.get('1.0', 'end')
        self.assertIn(app.current_variant.get('name'), text)
        self.assertIn('Use and calibration', text)
        app.guide_window.destroy()
        # advanced tools: folded by default, the receipt box always shown
        app.pages.select(app.tools_page)
        self.pump(timeout=.1)
        self.assertFalse(app.advanced_body.winfo_ismapped())
        self.assertTrue(app.artifacts.winfo_ismapped())
        labels = [button.cget('text') for button in app.tool_buttons]
        self.assertEqual(labels.count('Open VCO TB Generator'), 1)
        self.assertIn('Open ISF Explorer', labels)
        self.assertFalse(hasattr(app, 'tb_level'))
        app.set_advanced_open(True)
        self.pump(timeout=.1)
        self.assertTrue(app.advanced_body.winfo_ismapped())
        self.assertTrue(all(b.winfo_ismapped() for b in app.tool_buttons))

    def test_circuit_graph_hierarchy_and_device_panel(self):
        app = self.app
        from vco_studio.kernel import pdkreg
        app.load_example()
        app._apply_binding(pdkreg.load_binding('demo_a')[0])
        self.pump(timeout=.3)
        v = app.viewer
        paths = [row[0] for row in v.rows]
        self.assertIn('TOP/GM', paths)
        self.assertIn('TOP/CT_MAIN', paths)
        self.assertFalse([p for p in paths if 'Active_TOP' in p or 'Passive_TOP' in p])   # flat packaging only
        self.assertTrue(v.show_path('TOP/GM'))
        v.select_device('MN1')
        info = v.info.get('1.0', 'end')
        self.assertIn('example_devices / demo_nmos / symbol', info)
        self.assertIn('TOP/GM/MN1', info)
        self.assertIn('Parameters (generated value -> PDK parameter name)', info)
        v.show_path('TOP')
        v.select_device('L_TANK')
        info = v.info.get('1.0', 'end')
        self.assertIn('differential_inductor', info)                    # the Flux structure of the magnet
        self.assertIn('ideal', info)                                    # the pre-simulation model tier
        v.select_net('OUTP')
        self.assertIn('Connections', v.info.get('1.0', 'end'))
        v.show_shorts.set(True)
        v._shorts_toggled()
        v.show_shorts.set(False)
        v._shorts_toggled()
        v.zoom(1.25)
        v.fit(True)
        # editing an input redraws the draft after a short debounce (no Redraw needed)
        v.show_path('TOP/CT_MAIN')
        before = v.design
        name = next(iter(app.parameter_vars))
        app.parameter_vars[name].set(str(float(app.parameter_vars[name].get()) * 1.01))
        self.pump(lambda: v.design is not before, timeout=3)
        self.assertEqual(v.path, 'TOP/CT_MAIN')
        app.pages.select(app.devices)
        self.pump(timeout=.1)
        self.assertTrue(app.devices.tree.get_children())
        app._open_in_graph('TOP/GM', 'MN2')
        self.assertEqual(v.path, 'TOP/GM')
        self.assertEqual(app.pages.select(), str(v))

    def test_declared_array_switch_survives_the_window(self):
        """Walk-through 12-31: opening a project dropped its low-Vt array switch, so the window and ./launch generated
        different circuits. The row shows the used device; choosing another declared one needs no new resolution."""
        from test_array_scaling import fixture_binding
        app = self.app
        b = fixture_binding()
        b['fabrication'] = b.get('fabrication') or {'grid': {}}
        b['bank_switch_role'] = dict(copy.deepcopy(b['roles']['nmos']), cell='demo_low_vt', default=True)
        p = dict(catalog.default_project('class_b', 'nmos', b), switch_device='switch_lvt')
        app.apply_project(p)
        self.assertEqual(app.collect_project()['switch_device'], 'switch_lvt')
        rows = app.device_rows.rows
        self.assertTrue(rows[('array', 'switch')]['cell'].get().endswith('demo_low_vt'))
        rows[('array', 'switch')]['cell'].set(b['roles']['nmos']['cell'])
        app.device_rows._cell_changed(('array', 'switch'))
        self.assertFalse(app.binding_edited)
        self.assertEqual(app.collect_project()['switch_device'], 'nmos')
        app.apply_project(dict(p, switch_device='nmos'))
        self.assertEqual(app.collect_project()['switch_device'], 'nmos')
        # another device first, then the regular NMOS: the array must not go back to the low-Vt switch
        other = copy.deepcopy(p)
        other['binding']['module_roles'] = {'array': {'switch': dict(b['roles']['nmos'], cell='demo_thick')}}
        app.apply_project(other)
        rows = app.device_rows.rows
        rows[('array', 'switch')]['cell'].set(b['roles']['nmos']['cell'])
        app.device_rows._cell_changed(('array', 'switch'))
        self.assertTrue(app.binding_edited)                       # the binding still has to drop the other device
        self.assertEqual(app.switch_device, 'nmos')

    def test_a_build_without_the_library_lock_does_not_read_as_completed(self):
        app = self.app
        lines = []
        with mock.patch.object(app, '_log', side_effect=lambda level, text: lines.append((level, text))):
            app.busy, app.job_label = True, 'Circuit generation / native build'
            result = {'native_error': 'the site sim_lock_command exited (3) without holding the lock'}
            app.events.put(('done', app.job_token, (result, lambda _result: None, app.revision)))
            app._poll()
        self.assertTrue(any(level == 'WARN' and 'ended without the cells in the library' in text for level, text in lines), lines)
        self.assertFalse(any(text.endswith('completed') for _level, text in lines))

    def test_array_controls_and_legacy_switch_round_trip(self):
        from test_array_scaling import fixture_binding
        app = self.app
        p = catalog.default_project('class_b', 'nmos', fixture_binding())
        p['switch_device'] = 'switch_lvt'
        app.apply_project(p)
        panel = app.array_panel
        panel.refresh()
        self.assertFalse(hasattr(app, 'switch_device_box'))
        self.assertIn('the array switch is the regular NMOS', app.log_path.read_text())
        self.assertEqual(panel.style.get(), 'replicate-mcap')
        self.assertIn('Binding/CDF totalCap', panel.cap_note.get())
        # the Design tab: collapsed modules with their key numbers; the scaling choice is in the device dialog
        self.assertFalse(panel.sections['array'].is_open)
        self.assertIn('C_LSB', panel.sections['array'].summary.get())
        self.assertIn('C_total', panel.sections['array'].summary.get())
        self.assertIn('L ', panel.sections['passive'].summary.get())
        self.assertIn('first', panel.rows[('array', 'cap')]['line'].get())
        cap = panel.open_settings(('array', 'cap'))
        self.assertEqual(cap.first_var.get(), 'Auto · multiplier')
        self.assertEqual(cap.value_var.get(), '1')
        cap.first_box.set('Fingers')
        cap.first_box.event_generate('<<ComboboxSelected>>')
        self.assertEqual(cap.value_var.get(), '2')
        cap.value_var.set('4')
        self.assertEqual(cap.second_var.get(), 'multiplier')
        cap.ok()
        panel.refresh()
        self.assertIn('Main LSB 24 fF', panel.cap_note.get())
        panel.l_h.set('2')  # nH
        panel.q.set('18')
        self.assertEqual(panel.sections['passive'].summary.get(), 'L 2 nH · Q 18')
        collected = app.collect_project()
        self.assertEqual(collected['switch_device'], 'nmos')          # written out: the window and ./launch agree
        self.assertEqual(collected['array_scaling']['array']['cap'],
                         {'param': 'nf', 'value': 4, 'second': {'param': 'm'}})
        self.assertEqual(collected['ideal_passive'], {'inductance_h': 2e-9, 'q': 18})
        app.apply_project(collected)
        panel.refresh()
        cap = panel.open_settings(('array', 'cap'))
        self.assertEqual(cap.value_var.get(), '4')
        cap.cancel()
        self.assertEqual(panel.q.get(), '18')
        # the field shows four digits; the project keeps its own value until the field is edited
        app.apply_project(dict(collected, ideal_passive={'inductance_h': 6.87032e-10, 'q': 18}))
        self.assertEqual(panel.l_h.get(), '0.687')
        self.assertEqual(app.collect_project()['ideal_passive']['inductance_h'], 6.87032e-10)
        panel.l_h.set('0.69')
        self.assertAlmostEqual(app.collect_project()['ideal_passive']['inductance_h'], 6.9e-10)
        panel.recompute()
        self.assertNotEqual(float(panel.l_h.get()), 2.0)
        app.bank_style.set('scaled')
        panel.refresh()
        cap = panel.open_settings(('array', 'cap'))
        self.assertEqual(cap.first_var.get(), 'Fingers')
        cap.first_box.set(cap.auto)
        cap.first_box.event_generate('<<ComboboxSelected>>')
        cap.apply()
        self.assertNotIn('array_scaling', app.collect_project())
        self.assertEqual(cap.first_var.get(), 'Auto · l')
        cap.second_box.set('Fingers')
        cap.second_box.event_generate('<<ComboboxSelected>>')
        cap.ok()
        self.assertEqual(app.collect_project()['array_scaling']['array']['cap'], {'second': {'param': 'nf'}})

    def test_array_edit_over_limit_names_the_bit_and_keeps_preview(self):
        from test_array_scaling import fixture_binding
        from vco_studio.kernel import array_scaling
        app = self.app
        p = catalog.default_project('class_b', 'nmos', fixture_binding())
        app.apply_project(p)
        panel = app.array_panel
        panel.refresh()
        self.assertIn('Main LSB', panel.cap_note.get())
        real = array_scaling.set_unit

        def limited(inst, binding, module, slot, setting, factor, cell, bit=0, **kw):
            if bit == 3 and slot == 'cap':
                raise ValueError('array_scaling.array.cap (%s/C3): bit 3 l=0.00012 is above the PDK maximum 0.0001 '
                                 'and no second parameter is mapped' % cell)
            return real(inst, binding, module, slot, setting, factor, cell, bit, **kw)
        cap = panel.open_settings(('array', 'cap'))
        cap.first_box.set('Fingers')
        cap.first_box.event_generate('<<ComboboxSelected>>')
        cap.ok()
        with mock.patch.object(array_scaling, 'set_unit', limited):
            panel.refresh()
        note = panel.cap_note.get()
        self.assertIn('Edit not applied', note)
        self.assertIn('bit 3', note)
        self.assertIn('Preview without the edit', note)
        self.assertIn('Main LSB', note)

    def test_frozen_background_result_and_cancel(self):
        applied=[]
        def work(cancel, log):
            log('test bounded worker')
            cancel.wait(.3)
            return {'cancelled':cancel.is_set()}
        self.app._start('cancel test', work, applied.append)
        self.app.cancel()
        self.pump(lambda: not self.app.busy)
        self.assertTrue(applied[0]['cancelled'])
        self.app._start('stale-result test', work, applied.append)
        self.app.target_cell.set('changed_while_running')
        self.pump(lambda: not self.app.busy)
        self.assertEqual(len(applied),1)
        self.assertIn('Inputs changed while running',self.app.log_path.read_text())


if __name__ == '__main__':
    unittest.main()
