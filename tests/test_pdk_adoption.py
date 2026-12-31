"""PDK CDF callbacks never block generation or native export: a non-scaling parameter the PDK allows only at its
own value (a MOS length) is adopted automatically, a clamped scaling value is adopted with its bit-weight error, a
failing callback on a MOS length falls back to the CDF default, the receipt and the project record it, and CDF
values are written as clean SI text."""
import fixture_env  # noqa: F401 - use the shipped binding, no user site
import copy
import os
import tempfile
import unittest
from unittest.mock import patch

from test_array_scaling import bit_cell, device, fixture_binding, project
from vco_studio.kernel import array_scaling, cdfprobe, generator, native, pdkparams
from vco_studio.kernel.common import electrical_hash, evaluate_expression, si_text


def synthetic(rule):
    """probe_many replacement: rule(case, params) edits {name: {requested, actual}} / returns callback errors."""
    def probe(binding, cases, sizing=None, **_):
        rows = {}
        for case in cases:
            if case not in (sizing or {}):
                rows[case] = None    # like probe_many: a MOS outside ``sizing`` returns no readback row
                continue
            params = {name: {'requested': value, 'actual': value} for name, value in case.parameters}
            errors = rule(case, params) or []
            rows[case] = {'parameters': params, 'callback_errors': errors, 'limits': {}, 'derived': []}
        return rows
    return probe


def switch_project():
    p = project('scaled', fixture_binding())
    p['array_scaling'] = {'array': {'switch': {'param': 'nf', 'value': 2, 'second': {'param': 'm'}}}}
    return p


class SiText(unittest.TestCase):
    def test_clean_si_text_round_trips(self):
        for value, text in ((6.000000000000001e-08, '60n'), (1.8e-07, '180n'), (4.04e-06, '4.04u'), (17, '17'),
                            (2.0, '2'), (0.6005, '600.5m'), (1.9999999999999997e-09, '2n'), (1e-15, '1f'),
                            (0.9999999999999999, '1'), (1500.5, '1500.5'), (-3.3e-12, '-3.3p'), (0, '0')):
            self.assertEqual(si_text(value), text)
            self.assertAlmostEqual(evaluate_expression(text), value, delta=abs(value) * 1e-11 + 1e-30)
        self.assertEqual(si_text('VDD*2'), 'VDD*2')

    def test_cdf_requests_use_si_text_and_compare_with_tolerance(self):
        b = fixture_binding()
        req = cdfprobe.request('nmos', b['roles']['nmos'], {'l': 6.000000000000001e-08, 'w': 2.6e-06, 'nf': 6})
        self.assertEqual(dict(req.parameters), {'l': '60n', 'w': '2.6u', 'nf': '6'})
        self.assertTrue(cdfprobe.equal('60n', 6.000000000000001e-08))
        self.assertTrue(cdfprobe.equal('6.000000000000001e-08', '60n'))
        self.assertFalse(cdfprobe.equal('60n', '180n'))


class PreflightAdoption(unittest.TestCase):
    def run_preflight(self, rule, p=None, split=False):
        p = p or switch_project()
        g, resolved = generator.make_graph(p)
        notes, infos = [], []
        with patch.object(cdfprobe, 'probe_many', side_effect=synthetic(rule)):
            graph, checked = cdfprobe.preflight_arrays(g, resolved, mapping='fake', profile={}, runtime='fake',
                                                       cancel_event=None, warnings=notes,
                                                       **({'notes': infos} if split else {}))
        return (graph, checked, notes, infos) if split else (graph, checked, notes)

    def test_pdk_fixed_value_is_a_note_and_a_scaling_change_a_warning(self):
        def both(case, params):
            if case.role == 'nmos' and 'l' in params:
                params['l']['actual'] = '180n'
            if case.role == 'nmos' and pdkparams._number(params['nf']['requested']) > 4:
                params['nf']['actual'] = '4'
        graph, checked, warnings, infos = self.run_preflight(both, split=True)
        self.assertTrue(any('PDK value l=180n adopted' in n for n in infos))
        self.assertFalse(any('l=180n' in w for w in warnings))
        self.assertTrue(any('bit weight error -50 %' in w for w in warnings))
        self.assertFalse(any('bit weight' in n for n in infos))
        records = [r for item in checked['cdf_parameter_overrides'].values() for r in item['parameters'].values()]
        self.assertTrue(all(r['scaling'] is False for r in records if r['cdf'] == 'l'), records)
        self.assertTrue(any(r['scaling'] is True for r in records if r['cdf'] == 'nf'), records)
        validation = generator.validate_graph(graph, checked['binding'])
        self.assertTrue(any('l=180n' in n for n in validation['notes']))
        self.assertFalse(any('l=180n' in w for w in validation['warnings']))
        self.assertTrue(any('nf=4' in w for w in validation['warnings']))

    def test_a_layout_made_before_the_adoption_still_fits(self):
        # ideal Generate first (its PDK values go into the project), then Generate with the interface of the same design
        def rule(case, params):
            if case.role == 'nmos' and 'l' in params:
                params['l']['actual'] = '180n'
        graph, checked, _ = self.run_preflight(rule)
        made_for = electrical_hash(generator.make_graph({k: v for k, v in checked.items() if k != 'cdf_parameter_overrides'})[0])
        self.assertNotEqual(made_for, electrical_hash(graph))
        self.assertEqual(native.readback_free_hashes(checked, graph, checked['binding']), set())     # a length changes the layout
        with patch.object(native, 'LAYOUT_PARAMETERS', frozenset(native.LAYOUT_PARAMETERS) - {'l'}):
            self.assertIn(made_for, native.readback_free_hashes(checked, graph, checked['binding']))
        plain = {k: v for k, v in checked.items() if k != 'cdf_parameter_overrides'}
        self.assertEqual(native.readback_free_hashes(plain, graph, checked['binding']), set())

    def test_pdk_fixed_mos_length_is_adopted_not_a_split_failure(self):
        def only_180n(case, params):
            if case.role == 'nmos' and 'l' in params:
                params['l']['actual'] = '180n'
        graph, checked, notes = self.run_preflight(only_180n)
        overrides = checked['cdf_parameter_overrides']
        self.assertTrue(overrides)
        for bit in range(3):
            sw = device(bit_cell(graph, bit), 'nmos')
            self.assertAlmostEqual(sw['parameters']['l'], 1.8e-7)
            self.assertEqual(sw['provenance']['pdk_adopted'][0]['cdf'], 'l')
        record = next(iter(overrides.values()))['parameters']['l']
        self.assertEqual(record['cdf'], 'l')
        self.assertAlmostEqual(record['actual'], 1.8e-7)
        self.assertIn('not a scaling parameter', record['reason'])
        self.assertTrue(any('PDK value l=180n adopted' in n for n in notes))
        # the Studio netlist of the resolved project carries the PDK length; the scaling stays exact
        # the PDK devices outside the arrays (gm core) are probed as written and adopt the PDK length too
        nmos = [(c['name'], i) for c in [graph, *graph['subcircuits']] for i in c['instances']
                if i['role'] == 'nmos' and not i.get('ideal')]
        self.assertTrue(any(not name.startswith('CT_R3') for name, _ in nmos))
        for name, inst in nmos:
            self.assertAlmostEqual(inst['parameters']['l'], 1.8e-7, msg=name + '/' + inst['name'])
        regenerated, again = generator.make_graph(checked)
        self.assertEqual(regenerated, graph)
        deck = generator.emit_circuit(regenerated, again['binding'])
        self.assertRegex(deck, r'\bM0 .* demo_nmos .*l=1\.8e-07')
        nf = [device(bit_cell(graph, b), 'nmos')['parameters'] for b in range(3)]
        self.assertEqual([x['nf'] * x.get('m', 1) for x in nf], [2, 4, 8])
        # a value the PDK fixes is a note of the validation, not a warning
        self.assertTrue(any('PDK value l=180n adopted' in w
                            for w in generator.validate_graph(graph, checked['binding'])['notes']))

    def test_clamped_scaling_value_is_adopted_with_its_bit_weight_error(self):
        def clamp_fingers(case, params):
            if case.role == 'nmos' and pdkparams._number(params['nf']['requested']) > 4:
                params['nf']['actual'] = '4'
        graph, checked, notes = self.run_preflight(clamp_fingers)
        top = device(bit_cell(graph, 2), 'nmos')
        self.assertEqual(top['parameters']['nf'], 4)
        entry = next(v for k, v in checked['cdf_parameter_overrides'].items()
                     if k.startswith(bit_cell(graph, 2)['name']))['parameters']['nf']
        self.assertAlmostEqual(entry['weight_error_rel'], 4 / 8 - 1)
        self.assertTrue(any('bit weight error -50 %' in n for n in notes))

    def test_failing_length_callback_uses_the_cdf_default_length(self):
        p = switch_project()
        role = p['binding']['module_roles']['array']['switch'] if 'switch' in p['binding']['module_roles'].get(
            'array', {}) else p['binding']['roles']['nmos']
        role.setdefault('provenance', {}).setdefault('metadata', {})['cdf'] = {
            'l': {'default': '180n'}, 'w': {'default': '1u'}, 'nf': {'default': '1'}, 'm': {'default': '1'}}

        def illegal_length(case, params):
            if case.role == 'nmos' and not cdfprobe.equal(params['l']['requested'], '180n'):
                return ['l is below the minimum length']
        graph, checked, notes = self.run_preflight(illegal_length, p)
        sw = device(bit_cell(graph, 0), 'nmos')
        self.assertAlmostEqual(sw['parameters']['l'], 1.8e-7)
        self.assertTrue(any('PDK callback failed' in n for n in notes))
        self.assertTrue(any('PDK default length' in n for n in notes))

    def test_unresolvable_callback_error_only_warns(self):
        def always(case, params):
            if case.role == 'nmos':
                return ['callback raised']
        graph, checked, notes = self.run_preflight(always)
        self.assertTrue(any('PDK callback failed (callback raised)' in n for n in notes))
        self.assertFalse(checked.get('cdf_parameter_overrides'))


class NativeReceiptNeverBlocks(unittest.TestCase):
    def test_array_readback_change_is_a_warning_with_the_weight_error(self):
        from vco_studio.kernel import native
        rows = [{'cell': 'vco__CT_R3B2_main', 'instance': 'M0', 'source': ['CT_R3B2_main', 'M0'], 'role': 'nmos',
                 'callback_errors': [], 'master': {},
                 'parameters': {'nf': {'requested': '8', 'actual': '6', 'changed': True, 'canonical': 'nf'},
                                'l': {'requested': '60n', 'actual': '180n', 'changed': True, 'canonical': 'l'}}}]
        g, resolved = generator.make_graph(switch_project())
        inst = device(bit_cell(g, 2), 'nmos')
        info = copy.deepcopy(inst['provenance']['array_sizing'])
        receipt = {}
        devices = {('vco__CT_R3B2_main', 'M0'): (resolved['binding']['roles']['nmos'], ['CT_R3B2_main', 'M0'],
                                                  {'nf': 'nf', 'l': 'l'})}
        with patch.object(cdfprobe, 'receipt', return_value=(rows, [])), \
                patch.object(array_scaling, 'sizing', return_value=info):
            native._cdf_receipt('unused', {'name': 'vco', 'instances': [dict(inst, name='M0')], 'subcircuits': []},
                                resolved['binding'], {'vco': 'vco__CT_R3B2_main'}, receipt)
        text = ' '.join(receipt['warnings'])
        self.assertIn('the PDK values are kept', text)
        self.assertIn('nf 8 -> 6 (bit weight error -25 %)', text)
        # the length the PDK sets is not a scaling parameter: a note, not part of the warning
        self.assertNotIn('l 60n -> 180n', text)
        self.assertIn('l 60n -> 180n', ' '.join(receipt['notes']))
        self.assertEqual(rows[0]['pdk_changed'], ['l', 'nf'])



@unittest.skipUnless(os.environ.get('DISPLAY'), 'Requires actual X11 display')
class StudioRecordsAdoptedValues(unittest.TestCase):
    def test_generated_result_stores_the_adopted_values_in_the_project(self):
        import tkinter as tk
        from pathlib import Path
        from vco_studio.studio.ui import StudioApp
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = tk.Tk()
        self.addCleanup(root.destroy)
        app = StudioApp(root, runtime=Path(temp.name) / 'runtime')
        root.update()
        adopted = {'CT_R3B0_main/M0': {'master': {'library': 'lib', 'cell': 'n', 'view': 'symbol'},
                                       'parameters': {'l': {'cdf': 'l', 'requested': '60n', 'actual': 1.8e-7}}}}
        out = Path(temp.name) / 'out'
        out.mkdir()
        logged = []
        app._log = lambda level, text: logged.append((level, text))
        with patch('tkinter.messagebox.askyesno', return_value=False):
            app._generated({'output': str(out), 'revision': app.revision, 'manifest': {},
                            'native': {'status': 'verified', 'warnings': ['PDK value l=180n adopted'],
                                       'cdf_parameter_overrides': adopted}})
        self.assertEqual(app.collect_project()['cdf_parameter_overrides'], adopted)
        self.assertEqual(app.generated_revision, app.revision)    # the outputs still count as current
        self.assertTrue(any('recorded in the project' in text for _, text in logged))
        self.assertIn('PDK adjusted values', app.status.get())

    def test_pdk_set_values_are_info_only_no_dialog_no_status_warning(self):
        import tkinter as tk
        from pathlib import Path
        from vco_studio.studio.ui import StudioApp
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = tk.Tk()
        self.addCleanup(root.destroy)
        app = StudioApp(root, runtime=Path(temp.name) / 'runtime')
        root.update()
        master = {'library': 'lib', 'cell': 'n', 'view': 'symbol'}
        adopted = {'GM/MN1': {'master': master, 'parameters': {'l': {
            'cdf': 'l', 'requested': '60n', 'actual': 1.8e-7, 'scaling': False,
            'reason': 'not a scaling parameter; the PDK value is used'}}}}
        readback = [{'cell': 'vco__GM', 'instance': 'MN2', 'source': ['GM', 'MN2'], 'master': master,
                     'callback_errors': [], 'parameters': {'l': {'requested': '60n', 'actual': '180n',
                                                                 'changed': True, 'canonical': 'l'}}}]
        out = Path(temp.name) / 'out'
        out.mkdir()
        logged = []
        app._log = lambda level, text: logged.append((level, text))
        with patch('tkinter.messagebox.askyesno', side_effect=AssertionError('no dialog')) as ask:
            app._generated({'output': str(out), 'revision': app.revision, 'manifest': {},
                            'native': {'status': 'verified', 'notes': ['GM/MN1: PDK value l=180n adopted'],
                                       'cdf_parameter_overrides': adopted, 'cdf_readback': readback}})
        ask.assert_not_called()
        self.assertEqual([level for level, _ in logged if level != 'INFO'], [])
        self.assertTrue(any('l=180n' in text for _, text in logged))
        overrides = app.collect_project()['cdf_parameter_overrides']
        self.assertIn('GM/MN1', overrides)
        self.assertIn('GM/MN2', overrides)               # taken without asking
        self.assertNotIn('PDK adjusted', app.status.get())
        self.assertNotIn('adopted', app.status.get())


if __name__ == '__main__':
    unittest.main()
