"""FinFET masters that have both a fin count and a finger width: the relation is read from the PDK callbacks, only the
fins are written, and the width is shown but cannot be set on its own. Every name here is invented."""
import fixture_env  # noqa: F401 - use only the shipped synthetic binding
import copy
import os
import tempfile
import unittest
from pathlib import Path

from vco_studio.kernel import catalog, cdfprobe, device_params, generator, pdkparams
from test_array_scaling import fixture_binding

RULE = {'parameter': 'numFins', 'canonical': 'nfin', 'w_per_fin': 3e-8, 'w_offset': 1e-8, 'rounding': 'round',
        'width': 'wFinger', 'source': 'CDF callback', 'min': 2, 'max': 30}


def width(n):
    return n * 3e-8 + 1e-8


def fin_binding(rule=True):
    binding = fixture_binding()
    for role in ('nmos', 'pmos'):
        device = binding['roles'][role]
        device.pop('fin', None)
        device.update(library='LIB', cell='fin_' + role)
        maps = device.setdefault('parameter_map', {})
        maps.pop('nfin', None)
        maps.update(w='wFinger')
        meta = device.setdefault('provenance', {}).setdefault('metadata', {})
        cdf = {name: {'type': 'string', 'default': '1', 'prompt': name} for name in maps.values()}
        cdf['wFinger'] = {'type': 'string', 'default': '100n', 'prompt': 'Finger Width', 'units': 'lengthMetric'}
        cdf['numFins'] = {'type': 'string', 'default': '3', 'prompt': 'Number of Fins'}
        meta['cdf'] = cdf
        meta['spectre'] = {'instParameters': list(cdf)}
        if rule:
            device['fin'] = dict(RULE)
            maps['nfin'] = 'numFins'
    return binding


def probe_rows(**changes):
    rows = {'base': (3, width(3)), 'p1': (4, width(4)), 'p2': (5, width(5)), 'p3': (6, width(6)),
            'low': (2, width(2)), 'high': (30, width(30)), 'width': (3, width(5))}
    rows.update(changes)
    return rows


class FinRuleTests(unittest.TestCase):
    def test_rule_is_read_from_the_callback_steps(self):
        rule = cdfprobe.fin_rule(probe_rows(), 'numFins', 'wFinger')
        self.assertAlmostEqual(rule['w_per_fin'], 3e-8)
        self.assertAlmostEqual(rule['w_offset'], 1e-8)
        self.assertEqual((rule['parameter'], rule['width'], rule['min'], rule['max']), ('numFins', 'wFinger', 2, 30))

    def test_no_rule_when_the_width_is_its_own_or_drives_the_fins(self):
        flat = {tag: (n, 1e-7) for tag, (n, _) in probe_rows().items()}
        self.assertIsNone(cdfprobe.fin_rule(flat, 'numFins', 'wFinger'))
        self.assertIsNone(cdfprobe.fin_rule(probe_rows(width=(5, width(5))), 'numFins', 'wFinger'))
        self.assertIsNone(cdfprobe.fin_rule(probe_rows(p2=(5, width(9))), 'numFins', 'wFinger'))

    def test_only_unread_masters_with_both_fields_are_asked_for(self):
        binding = fin_binding(rule=False)
        masters = cdfprobe.fin_candidates(binding)
        self.assertEqual(masters[('LIB', 'fin_nmos', binding['roles']['nmos'].get('view', 'symbol'))], ('numFins', 'wFinger'))
        learned = cdfprobe.with_fins(binding, {master: dict(RULE) for master in masters})
        self.assertEqual(learned['roles']['nmos']['parameter_map']['nfin'], 'numFins')
        self.assertEqual(cdfprobe.fin_candidates(learned), {})
        self.assertNotIn('fin', binding['roles']['nmos'])                       # the binding given is not changed
        read = cdfprobe.with_fins(binding, {master: None for master in masters})
        self.assertEqual(cdfprobe.fin_candidates(read), {})                     # asked once
        self.assertEqual(cdfprobe.fin_candidates(fixture_binding()), {})        # planar devices: nothing to ask

    def test_the_computed_width_is_written_as_fins(self):
        device = fin_binding()['roles']['nmos']
        written = pdkparams.native_values(device, {'w': width(7), 'l': 2e-8, 'nf': 2})
        self.assertEqual(written['nfin'], 7)
        self.assertNotIn('w', written)

    def test_a_locked_field_is_guarded_in_the_export(self):
        body = cdfprobe.write_sequence('nmos', {'numFins': '4', 'wFinger': '1u'}, 'C', 'I0', guarded={'wFinger'})
        self.assertIn('unless(vcoCdfLocked(i "wFinger") dbReplaceProp(i "wFinger"', body)
        self.assertNotIn('vcoCdfLocked(i "numFins")', body)

    def test_generated_widths_are_whole_fins_and_a_fixed_width_gives_way(self):
        project = catalog.default_project('class_b', 'nmos', fin_binding())
        project['device_parameters'] = {'gm': {'nmos': {'numFins': '8', 'wFinger': '1.97u'}}}
        graph, resolved = generator.make_graph(project)
        gm = next(i for i in graph['instances'] if i['role'] == 'nmos')
        self.assertAlmostEqual(gm['parameters']['w'], width(8))
        self.assertTrue(any('wFinger' in n and 'computes it from numFins' in n for n in graph['notes']), graph['notes'])

    def test_computed_fields_follow_others_and_do_not_drive_them(self):
        def row(fins, w, total):
            return {'fields': {'numFins': {'value': str(fins)}, 'wFinger': {'value': str(w)}, 'nf': {'value': '2'},
                               'total': {'value': str(total)}}}
        rows = {'': row(3, 1e-7, 6), ('numFins', 0): row(4, 1.3e-7, 8), ('numFins', 1): row(5, 1.6e-7, 10),
                ('wFinger', 0): row(3, 2e-7, 6), ('wFinger', 1): row(3, 3e-7, 6),
                ('nf', 0): row(3, 1e-7, 6), ('nf', 1): row(3, 1e-7, 6)}
        self.assertEqual(device_params.computed_fields(rows, ['numFins', 'wFinger', 'nf']), {'wFinger': ['numFins']})


@unittest.skipUnless(os.environ.get('DISPLAY'), 'Requires actual X11 display')
class ApplyOnlyTests(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        from vco_studio.studio.ui import StudioApp
        self.tmp = tempfile.TemporaryDirectory()
        self.root = tk.Tk()
        project = catalog.default_project('class_b', 'nmos', fin_binding())
        self.app = StudioApp(self.root, project=project, runtime=Path(self.tmp.name) / 'runtime')
        self.panel = self.app.array_panel
        self.panel.refresh()

    def tearDown(self):
        self.root.destroy()
        self.tmp.cleanup()

    def test_nothing_moves_until_apply_and_the_window_stays(self):
        dialog = self.panel.open_settings(('gm', 'nmos'))
        top, before = dialog.top, self.app.collect_project()
        shown = {name: field['var'].get() for name, field in dialog.fields.items()}
        summary = self.panel.sections['gm'].summary.get()
        dialog.set_value('numFins', '9')
        dialog.set_value('nf', '4')
        for _ in range(20):
            self.root.update()
        self.assertEqual(dialog.edit_note.get(), 'Edited, not applied')
        self.assertIsNone(dialog.probe_after)                               # no callback run while editing
        self.assertEqual(self.app.collect_project(), before)
        self.assertEqual(self.panel.sections['gm'].summary.get(), summary)
        moved = {name for name, field in dialog.fields.items() if field['var'].get() != shown[name]}
        self.assertEqual(moved, {'numFins', 'nf'})
        dialog.apply()
        self.panel.refresh()
        self.assertTrue(top.winfo_exists())
        self.assertIs(self.panel.open_settings(('gm', 'nmos')), dialog)
        self.assertEqual(dialog.edit_note.get(), '')
        self.assertEqual(self.app.collect_project()['device_parameters'], {'gm': {'nmos': {'numFins': '9', 'nf': '4'}}})
        gm = next(i for i in self.panel.realized[0]['instances'] if i['role'] == 'nmos')
        self.assertAlmostEqual(gm['parameters']['w'], width(9))

    def test_closing_the_window_drops_every_edit(self):
        before = copy.deepcopy(self.app.collect_project())
        dialog = self.panel.open_settings(('gm', 'nmos'))
        dialog.set_value('numFins', '9')
        dialog.cancel()
        self.assertEqual(self.app.collect_project(), before)
        self.assertNotEqual(self.panel.open_settings(('gm', 'nmos')).fields['numFins']['var'].get(), '9')

    def test_the_computed_width_cannot_be_edited(self):
        dialog = self.panel.open_settings(('gm', 'nmos'))
        field = dialog.fields['wFinger']
        self.assertEqual(str(field['widget'].cget('state')), 'disabled')
        self.assertIn('set by the PDK from numFins', field['note'].get())

    def test_a_field_the_probe_finds_computed_is_locked_and_its_fixed_value_dropped(self):
        dialog = self.panel.open_settings(('gm', 'nmos'))
        dialog.fixed['m'] = '3'
        dialog.show_result(dialog.writes(), {'parameters': {}, 'fields': {}, 'callback_errors': [], 'computed': {'m': ['nf']}})
        self.assertEqual(str(dialog.fields['m']['widget'].cget('state')), 'disabled')
        self.assertNotIn('m', dialog.fixed)


if __name__ == '__main__':
    unittest.main()
