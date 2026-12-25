"""Fixed device parameters per circuit module (project ``device_parameters``) and the Design tab's device settings
dialog: dialog -> project -> generator graph -> Spectre netlist / native OA writes on every bit."""

import fixture_env  # noqa: F401 - use only the shipped synthetic binding
import json
import os
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from vco_studio.kernel import catalog, device_params, generator, native
from test_array_scaling import bit_cell, device, fixture_binding, project


def pdk_like_binding():
    """The synthetic binding with CDF metadata like a PDK MOS: a netlisted unmapped field (sd), a layout-only boolean
    (grRing) and the simulation info naming the netlisted fields."""
    binding = fixture_binding()
    nmos = binding['roles']['nmos']
    meta = nmos.setdefault('provenance', {}).setdefault('metadata', {})
    meta['cdf'] = {'l': {'type': 'string', 'default': '400n', 'prompt': 'Length', 'units': 'lengthMetric'},
                   'w': {'type': 'string', 'default': '3u', 'prompt': 'Width'},
                   'nf': {'type': 'string', 'default': '6', 'prompt': 'Fingers'},
                   'm': {'type': 'string', 'default': '1', 'prompt': 'Multiplier'},
                   'sd': {'type': 'string', 'default': '1u', 'prompt': 'Diffusion spacing'},
                   'grRing': {'type': 'boolean', 'default': 't', 'prompt': 'Guard ring'}}
    meta['spectre'] = {'instParameters': ['l', 'w', 'nf', 'm', 'sd']}
    return binding


FIXED = {'array': {'switch': {'l': '500n', 'sd': '300n', 'grRing': False, 'nf': '9'}},
         'gm': {'nmos': {'l': '600n'}}}


class DeviceParameterTests(unittest.TestCase):
    def test_settings_validate_store_and_old_projects_unchanged(self):
        p = project('scaled', pdk_like_binding())
        self.assertEqual(device_params.settings(p), {})
        g0, _ = generator.make_graph(deepcopy(p))
        g1, _ = generator.make_graph(dict(deepcopy(p), device_parameters={}))
        self.assertEqual(json.dumps(g0, sort_keys=True), json.dumps(g1, sort_keys=True))
        device_params.store(p, 'array', 'cap', {'lay': '7'})
        self.assertEqual(p['device_parameters'], {'array': {'cap': {'lay': '7'}}})
        device_params.store(p, 'array', 'cap', {})
        self.assertNotIn('device_parameters', p)
        for bad in ({'bias': {}}, {'array': {'ind': {}}}, {'array': {'cap': {'': '1'}}}, {'gm': {'nmos': {'l': ''}}},
                    {'gm': {'nmos': {'l': [1]}}}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                device_params.settings({'device_parameters': bad})

    def test_every_bit_gets_the_fixed_values_and_scaling_keeps_its_parameters(self):
        for style in generator.BANK_STYLES:
            with self.subTest(style=style):
                p = project(style, pdk_like_binding())
                p['device_parameters'] = deepcopy(FIXED)
                g, resolved = generator.make_graph(p)
                switches = [inst for (module, slot), group in device_params.members(g).items()
                            if (module, slot) == ('array', 'switch') for _, inst in group]
                self.assertGreaterEqual(len(switches), 1 if style == 'replicate' else 3)   # replicate: one unit cell
                for inst in switches:
                    self.assertAlmostEqual(inst['parameters']['l'], 500e-9)
                    self.assertEqual(inst['cdf_fixed'], {'sd': '300n', 'grRing': False})
                nfs = {inst['parameters']['nf'] for inst in switches}
                if style == 'replicate':
                    self.assertEqual(nfs, {9})      # identical units: nf is a unit value, not a per-bit one
                else:
                    self.assertEqual(sorted(nfs), [6, 12, 24])   # the per-bit scaling parameter stays the scaling's
                    self.assertTrue(any('device_parameters.array.switch.nf' in n for n in g['notes']))
                gm = [inst for _, inst in device_params.members(g)[('gm', 'nmos')]]
                self.assertTrue(gm and all(abs(i['parameters']['l'] - 600e-9) < 1e-15 for i in gm))
                deck = generator.emit_circuit(g, resolved['binding'])
                lines = [line for line in deck.splitlines() if line.startswith('M0 ') and 'demo_nmos' in line]
                self.assertTrue(lines and all('sd=300n' in line and 'l=5e-07' in line for line in lines), lines)
                self.assertNotIn('grRing', deck)        # layout-only boolean: OA only

    def test_native_export_writes_the_fixed_fields_on_every_bit(self):
        p = project('scaled', pdk_like_binding())
        p['device_parameters'] = deepcopy(FIXED)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'generated'
            generator.generate(p, out)
            receipt = native.export_generated(out, {'library': 'example_output', 'cell': 'vco'}, Path(tmp) / 'n')
            self.assertEqual(receipt['status'], 'prepared')
            skill = (Path(tmp) / 'n' / 'build.il').read_text()
            bits = len(generator.make_graph(p)[0]['bank_style']['main']['cells'])
            self.assertEqual(skill.count('dbReplaceProp(i "sd" "string" "300n")'), bits)
            self.assertEqual(skill.count('dbReplaceProp(i "grRing" "boolean" nil)'), bits)
            saved = json.loads((out / 'project.json').read_text()) if (out / 'project.json').exists() else None
            if saved is not None:
                self.assertEqual(saved.get('device_parameters'), FIXED)


    def test_value_outside_the_model_domain_is_clamped_not_refused(self):
        p = project('scaled', pdk_like_binding())
        p['device_parameters'] = {'gm': {'nmos': {'l': '100n'}}}         # the binding declares l >= 200n
        g, resolved = generator.make_graph(p)
        gm = [inst for _, inst in device_params.members(g)[('gm', 'nmos')]]
        self.assertTrue(all(abs(inst['parameters']['l'] - 200e-9) < 1e-15 for inst in gm))
        self.assertTrue(any('outside the binding' in note for note in g['notes']))
        self.assertEqual(generator.validate_graph(g, resolved['binding'])['errors'], [])

    def test_boolean_fields_write_and_compare_as_booleans(self):
        from vco_studio.kernel import cdfprobe
        body = cdfprobe.write_sequence('nmos', {'grRing': False, 'l': '60n', 'swDmyPoly': True}, 'c', 'i')
        self.assertIn('dbReplaceProp(i "grRing" "boolean" nil)', body)
        self.assertIn('dbReplaceProp(i "swDmyPoly" "boolean" t)', body)
        self.assertIn('dbReplaceProp(i "l" "string" "60n")', body)
        self.assertTrue(cdfprobe.equal('FALSE', 'nil'))
        self.assertTrue(cdfprobe.equal('TRUE', 't'))
        self.assertFalse(cdfprobe.equal('TRUE', 'nil'))
        self.assertTrue(cdfprobe.equal('60n', '6e-08'))


@unittest.skipUnless(os.environ.get('DISPLAY'), 'Requires actual X11 display')
class DeviceSettingsDialogTests(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        from vco_studio.studio.ui import StudioApp
        self.tmp = tempfile.TemporaryDirectory()
        self.root = tk.Tk()
        p = catalog.default_project('class_b', 'nmos', pdk_like_binding())
        self.app = StudioApp(self.root, project=p, runtime=Path(self.tmp.name) / 'runtime')
        self.app.array_panel.refresh()

    def tearDown(self):
        self.root.destroy()
        self.tmp.cleanup()

    def test_collapsed_overview_and_dialog_round_trip_to_every_bit(self):
        panel = self.app.array_panel
        self.assertFalse(any(section.is_open for section in panel.sections.values()))
        self.assertIn('C_LSB', panel.sections['array'].summary.get())
        self.assertIn('W ', panel.sections['gm'].summary.get())
        self.assertFalse(hasattr(self.app, 'tail_vars') and self.app.tail_vars and len(self.app.tail_vars) > 2)
        dialog = panel.open_settings(('array', 'switch'))
        self.assertIs(panel.open_settings(('array', 'switch')), dialog)        # one window per device
        self.assertIn('sd', dialog.fields)
        self.assertEqual(dialog.fields['sd']['prompt'], 'Diffusion spacing')
        self.assertTrue(dialog.fields['nf']['owned'])                         # the per-bit scaling parameter
        self.assertEqual(str(dialog.fields['nf']['widget'].cget('state')), 'disabled')
        dialog.set_value('sd', '300n')
        dialog.set_value('grRing', False)
        dialog.set_value('l', '500n')
        self.assertEqual(dialog.fields['sd']['mark'].get(), '●')
        dialog.cancel()
        self.assertNotIn('device_parameters', self.app.collect_project())   # Cancel drops the edits
        dialog = panel.open_settings(('array', 'switch'))
        dialog.set_value('sd', '300n')
        dialog.set_value('grRing', False)
        dialog.set_value('l', '500n')
        dialog.ok()
        saved = self.app.collect_project()
        self.assertEqual(saved['device_parameters'], {'array': {'switch': {'sd': '300n', 'grRing': False,
                                                                           'l': '500n'}}})
        # project file round trip: the dialog shows the stored values
        self.app.apply_project(json.loads(json.dumps(saved)))
        panel.refresh()
        self.assertIn('Fixed: ', panel.rows[('array', 'switch')]['line'].get())
        dialog = panel.open_settings(('array', 'switch'))
        self.assertEqual(dialog.fields['sd']['var'].get(), '300n')
        self.assertFalse(dialog.fields['grRing']['var'].get())
        dialog.reset('sd')
        dialog.ok()
        self.assertEqual(self.app.collect_project()['device_parameters']['array']['switch'],
                         {'grRing': False, 'l': '500n'})
        # generator / netlist / native on every bit
        g, resolved = generator.make_graph(saved)
        cells = [bit_cell(g, bit) for bit in range(len(g['bank_style']['main']['cells']))]
        for cell in cells:
            sw = device(cell, 'nmos')
            self.assertAlmostEqual(sw['parameters']['l'], 500e-9)
            self.assertEqual(sw['cdf_fixed'], {'sd': '300n', 'grRing': False})
        deck = generator.emit_circuit(g, resolved['binding'])
        self.assertEqual(sum('sd=300n' in line for line in deck.splitlines()), len(cells))

    def test_pdk_readback_clamp_is_a_warning(self):
        panel = self.app.array_panel
        dialog = panel.open_settings(('gm', 'nmos'))
        self.assertIsNone(dialog.scaling)                                     # no binary scaling in the gm core
        dialog.set_value('l', '30n')
        row = {'parameters': {'l': {'requested': '30n', 'actual': '60n'}},
               'fields': {'l': {'prompt': 'Length', 'units': 'lengthMetric', 'value': '60n', 'stored': True,
                                'default': '60n'}},
               'callback_errors': []}
        dialog.show_result(dialog.writes(), row)
        self.assertIn('PDK changed l 30n → 60n', dialog.warning.get())
        self.assertEqual(dialog.fields['l']['pdk'].get(), '60n')
        dialog.ok()                                                           # never blocks: stored as entered
        self.assertEqual(self.app.collect_project()['device_parameters'], {'gm': {'nmos': {'l': '30n'}}})


if __name__ == '__main__':
    unittest.main()
