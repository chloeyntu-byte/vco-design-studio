"""A work library whose technology library no registered binding declares: the technology library is the device
library of a new PDK (cells read from its folders, roles guessed, model files found near it), saved in the user
binding folder after resolving, then matched and locked."""
import fixture_env  # noqa: F401 - test bindings, no user site
import json
import os
import subprocess
import sys
import time
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vco_studio.kernel import pdkreg, worklib


class NewPdkFromTechnology(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        t = self.t = Path(tmp.name)
        tech = t / 'acme18'
        tech.mkdir()
        (tech / 'tech.db').write_text('x')
        for c in ('nfet_rf', 'nfet_25', 'pfet_rf', 'pfet_dnw', 'platecap_rf', 'res_poly', 'nfet'):
            (tech / c / 'symbol').mkdir(parents=True)
        (t / 'models' / 'spectre').mkdir(parents=True)
        (t / 'models' / 'spectre' / 'acme18.scs').write_text('library x\nsection tt\nends tt\n')
        (t / 'MYLIB').mkdir()
        (t / 'MYLIB' / 'data.dm').write_bytes(b'\x00techLibName\x00acme18\x00')
        (t / 'cds_abc.lib').write_text('DEFINE acme18 acme18\nDEFINE MYLIB MYLIB\n')
        patcher = mock.patch.object(pdkreg, 'USER_DIR', t / 'userbind')
        patcher.start()
        self.addCleanup(patcher.stop)
        pdkreg.reset_cache()
        self.addCleanup(pdkreg.reset_cache)

    def test_seed_register_and_lock(self):
        rec = worklib.describe(self.t / 'cds_abc.lib', 'MYLIB', probe=False)
        self.assertEqual(rec['tech_library'], 'acme18')
        self.assertIsNone(rec['pdk'])
        seed = worklib.seed_binding(rec['cds_lib'], 'acme18')
        self.assertEqual(seed['roles'], {'nmos': 'nfet_rf', 'pmos': 'pfet_rf', 'cap': 'platecap_rf', 'res': 'res_poly'})
        self.assertEqual([Path(p).name for p in seed['models']], ['acme18.scs'])
        roles = {r: {'library': 'acme18', 'cell': c, 'view': 'symbol'} for r, c in seed['roles'].items()}
        path = worklib.register_binding({'name': 'x', 'roles': roles}, 'acme18')
        self.assertEqual(path.parent, self.t / 'userbind')
        rec = worklib.describe(self.t / 'cds_abc.lib', 'MYLIB', probe=False)
        self.assertEqual(rec['pdk'], 'acme18')
        self.assertTrue(rec['locked'])

    def test_migrates_old_demo_model_and_keeps_backup(self):
        from vco_studio.kernel import catalog, generator
        binding, _ = pdkreg.load_binding('demo_a')
        binding = dict(binding, pdk={'id': 'acme18'}, technology='acme18', cds_lib=str(self.t / 'cds_abc.lib'),
                       model_includes=[{'path': str(self.t / 'old-install/examples/placeholder.scs')}])
        pdkreg.USER_DIR.mkdir()
        path = pdkreg.USER_DIR / 'acme18.json'
        old = json.dumps(binding)
        path.write_text(old)
        fixed, _ = pdkreg.load_binding('acme18')
        wanted = [{'path': str(self.t / 'models' / 'spectre' / 'acme18.scs'), 'section': 'tt'}]
        self.assertEqual(fixed['model_includes'], wanted)
        self.assertEqual(json.loads(path.read_text())['model_includes'], wanted)
        backups = list(path.parent.glob('acme18.json.bak-????????-??????'))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), old)
        project = catalog.default_project('class_b', 'nmos', binding='acme18')
        self.assertEqual(generator.resolve_project(project)['binding']['model_includes'], wanted)

    def test_user_registry_never_saves_demo_includes(self):
        path = pdkreg.USER_DIR / 'copy.json'
        pdkreg.onboard(path, base='demo_a', pdk_id='copy')
        saved = json.loads(path.read_text())
        self.assertEqual(saved['model_includes'], [])
        self.assertNotIn('placeholder.scs', json.dumps(saved))

    def test_unrepairable_model_removed_in_memory(self):
        pdkreg.USER_DIR.mkdir()
        path = pdkreg.USER_DIR / 'lonely.json'
        binding = {'schema': pdkreg.BINDING_SCHEMA, 'pdk': {'id': 'lonely'},
                   'model_includes': [{'path': '@repo/examples/placeholder.scs'}]}
        path.write_text(json.dumps(binding))
        fixed, _ = pdkreg.load_binding(path)
        self.assertTrue(worklib.missing_models(fixed))
        self.assertEqual(fixed['model_includes'], [])
        self.assertEqual(json.loads(path.read_text()), binding)
        self.assertFalse(list(path.parent.glob('*.bak-*')))

    def test_case_insensitive_technology_device_and_alias_matching(self):
        pdkreg.USER_DIR.mkdir()
        p = pdkreg.USER_DIR / 'acme.json'
        p.write_text(json.dumps({'schema': pdkreg.BINDING_SCHEMA, 'technology': {'library': 'AbcPdk'},
                                 'pdk': {'id': 'acme', 'aliases': ['DeviceProcess']},
                                 'roles': {'nmos': {'library': 'AbcDevices'}}}))
        for attachment, how in [('abcpdk', 'technology library'), ('abcdevices', 'device library'),
                                ('DEVICEPROCESS', 'alias')]:
            with self.subTest(attachment=attachment):
                match = worklib.match_pdk(attachment)
                self.assertEqual((match['pdk'], match['how']), ('acme', how))

    def test_registry_two_technologies_and_preserves_an_edited_seed(self):
        t = self.t
        (t / 'Second').mkdir()
        (t / 'ThirdDesign').mkdir()
        (t / 'ThirdDesign/data.dm').write_bytes(b'techLibName\x00SECOND\x00')
        with (t / 'cds_abc.lib').open('a') as f:
            f.write('DEFINE Second Second\nDEFINE ThirdDesign ThirdDesign\nDEFINE Unreadable nowhere\n')
        paths = worklib.scan_registry(t / 'cds_abc.lib')
        self.assertEqual({p.stem for p in paths}, {'acme18', 'second'})
        b, path = pdkreg.load_binding('acme18')
        self.assertTrue(worklib.pending_cdf(b))
        original = path.read_text()
        edited = dict(b, status='user-defined')
        path.write_text(json.dumps(edited))
        self.assertFalse(worklib.cache_resolution(path, b, dict(b, status='resolved')))
        self.assertFalse(worklib.scan_registry(t / 'cds_abc.lib'))
        self.assertNotEqual(path.read_text(), original)
        self.assertEqual(json.loads(path.read_text()), edited)

    def test_models_from_real_path_include_case_insensitive_nominal_sections(self):
        nested = self.t / 'package/a/b/c/d/device'
        nested.mkdir(parents=True)
        link = self.t / 'linked_tech'
        link.symlink_to(nested)
        models = self.t / 'package/Spectre'
        models.mkdir()
        deck = models / 'device.lib'
        deck.write_text('SECTION slow\nendsection slow\nSECTION TT\nendsection TT\n')
        (models / 'unsectioned.scs').write_text('// section tt\n')
        self.assertEqual(worklib.model_candidates(link), [str(deck)])
        self.assertEqual(worklib.model_include(deck)['section'], 'TT')

    def test_cdf_models_select_the_nominal_sections_of_a_deck(self):
        from vco_studio.kernel import modeldeps
        deck = self.t / 'process.scs'
        deck.write_text('section ff\nmodel exact_model nmos\nendsection ff\n'
                        'section tt\nmodel other_model nmos\nendsection tt\n'
                        'section tt_rf\ninclude "process.scs" section=rf\nendsection tt_rf\n'
                        'section rf\ninline subckt exact_model (d g s b)\nends exact_model\nendsection rf\n')
        self.assertEqual(modeldeps.nominal_sections(deck, pdkreg.model_sections(deck),
                                                   {'exact_model', 'other_model'}), ['tt', 'tt_rf'])

    def test_cli_bind_static_scans_and_locks(self):
        root = Path(__file__).resolve().parents[1]
        env = dict(os.environ, VCO_USER_BINDINGS=str(pdkreg.USER_DIR), VCO_STUDIO_PYTHON=sys.executable)
        cmd = [str(root / 'launch'), 'worklib', 'bind', '--cds-lib', str(self.t / 'cds_abc.lib'), '--library',
               'MYLIB', '--no-probe']
        result = subprocess.run(cmd, env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data['work_library']['pdk'], 'acme18')
        self.assertTrue(data['work_library']['locked'])
        self.assertTrue(worklib.pending_cdf(json.loads(Path(data['binding']).read_text())))



class AutoRuntimeProfile(unittest.TestCase):
    """Without a configured runtime profile the Studio uses the virtuoso the user's shell finds."""

    def test_virtuoso_on_path_or_a_clear_error(self):
        from vco_studio.kernel import pdk
        with tempfile.TemporaryDirectory() as t:
            v = Path(t) / 'virtuoso'
            v.write_text('#!/bin/sh\n')
            v.chmod(0o755)
            env = {'PATH': t, 'VCO_STUDIO_NATIVE_PROFILE': ''}
            with mock.patch.dict(os.environ, env), mock.patch('vco_studio.kernel.site.load', return_value={}):
                prof = pdk.load_profile()
                self.assertEqual(prof['virtuoso'], str(v))
                self.assertEqual(prof['name'], 'auto')
            with mock.patch.dict(os.environ, {'PATH': '/nonexistent', 'VCO_STUDIO_NATIVE_PROFILE': '', 'CDSHOME': '',
                                              'CDS_INST_DIR': '', 'CDSDIR': ''}), \
                    mock.patch('vco_studio.kernel.site.load', return_value={}):
                with self.assertRaises(ValueError) as ctx:
                    pdk.load_profile()
                self.assertIn('Virtuoso was not found', str(ctx.exception))


@unittest.skipUnless(os.environ.get('DISPLAY'), 'Requires actual X11 display')
class AutoOnboardingUI(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        from vco_studio.studio.ui import StudioApp

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.t = Path(folder.name)
        root = Path(__file__).resolve().parents[1]
        script = root / 'examples/make_work_library.py'
        subprocess.run([sys.executable, str(script), str(self.t / 'workspace')], check=True, capture_output=True)
        self.cds = self.t / 'workspace/cds.lib'
        self.cds.write_text(self.cds.read_text().replace('example_tech', 'test_process'))
        design = self.t / 'workspace/MY_VCO_LIB/data.dm'
        design.write_bytes(design.read_bytes().replace(b'example_tech', b'test_process'))
        tech = self.t / 'workspace/test_process'
        (self.t / 'workspace/example_tech').rename(tech)
        for name in ('nfet_rf', 'pfet_rf', 'platecap_rf', 'res_poly'):
            (tech / name / 'symbol').mkdir(parents=True)
        (self.t / 'workspace/second_tech').mkdir()
        (self.t / 'workspace/second_tech/tech.db').write_text('fictional')
        with self.cds.open('a') as stream:
            stream.write('DEFINE second_tech second_tech\n')
        patch = mock.patch.object(pdkreg, 'USER_DIR', self.t / 'registry')
        patch.start()
        self.addCleanup(patch.stop)
        pdkreg.reset_cache()
        self.addCleanup(pdkreg.reset_cache)
        self.root = tk.Tk()
        self.addCleanup(self.root.destroy)
        self.app = StudioApp(self.root, runtime=self.t / 'runtime')
        self.root.update()
        self.app.load_example()
        self.assertIn('placeholder.scs', self.app.model_text.get('1.0', 'end'))
        self.app.worklib.load_workspace(self.cds)

    def wait_for(self, test):
        deadline = time.monotonic() + 10
        while not test() and time.monotonic() < deadline:
            self.root.update()
            time.sleep(.01)
        self.assertTrue(test(), self.app.status.get())

    def test_automatic_onboarding_replaces_demo_model_and_caches_cdf(self):
        from vco_studio.kernel import modules, pdk
        models = self.t / 'workspace/Models'
        models.mkdir()
        model = models / 'my_process.scs'
        model.write_text('library fixture\nsection ff\nendsection ff\nsection tt\nendsection tt\n')
        self.wait_for(lambda: (pdkreg.USER_DIR / 'second_tech.json').is_file())
        rec = {'tech_library': 'test_process', 'methods': {}, 'cells': 4, 'receipt': {}}
        profile = {'virtuoso': 'test'}

        def resolve(record, binding, selections, profile, cancel):
            self.assertEqual(selections['nmos']['cell'], 'nfet_rf')
            self.assertIn('cap', selections)
            return dict(binding, status='resolved', unresolved=[], roles=dict(binding['roles'], ind=modules.IDEAL_IND))

        with mock.patch.object(pdk, 'virtuoso_profile', return_value=profile), \
                mock.patch.object(worklib, 'probe_tech', return_value=rec), \
                mock.patch.object(worklib, 'resolve_devices', side_effect=resolve) as cdf, \
                mock.patch('tkinter.filedialog.askopenfilename') as picker:
            panel = self.app.worklib
            panel.library.set(panel.library_box['values'][0])
            panel.library_box.event_generate('<<ComboboxSelected>>')
            self.root.update()
            self.wait_for(lambda: not self.app.busy)
            self.assertTrue(panel.record['locked'])
            self.assertEqual(self.app.binding['status'], 'resolved')
            self.assertIn(str(model) + ' | tt', self.app.model_text.get('1.0', 'end'))
            on_disk = json.loads((pdkreg.USER_DIR / 'test_process.json').read_text())
            self.assertEqual(on_disk['model_includes'], [{'path': str(model), 'section': 'tt'}])
            self.assertNotIn('placeholder', json.dumps(on_disk))
            self.assertEqual(on_disk['registration']['cdf'], 'read')
            cdf.assert_called_once()
            picker.assert_not_called()
            panel.choose_library('MY_VCO_LIB')
            self.wait_for(lambda: not self.app.busy)
            cdf.assert_called_once()

    def test_missing_model_prompts_once_and_stops_generation(self):
        from vco_studio.kernel import generator, pdk
        with mock.patch.object(pdk, 'virtuoso_profile', return_value=None), \
                mock.patch('tkinter.filedialog.askopenfilename', return_value='') as pick:
            self.app.worklib.choose_library('MY_VCO_LIB')
            self.wait_for(lambda: not self.app.busy)
            pick.assert_called_once()
            self.assertEqual(self.app.model_text.get('1.0', 'end').strip(), '')
            with mock.patch.object(generator, 'generate') as generate:
                pick.reset_mock()
                self.app.netlist_button.invoke()
                generate.assert_not_called()
                pick.assert_called_once()
                self.assertEqual(self.app.status.get(), worklib.MISSING_MODEL)


    def test_model_selected_from_dialog_repairs_user_binding(self):
        from vco_studio.kernel import pdk
        self.wait_for(lambda: (pdkreg.USER_DIR / 'test_process.json').is_file())
        path = pdkreg.USER_DIR / 'test_process.json'
        model = self.t / 'isolated_model.scs'
        model.write_text('section tt\nendsection tt\n')
        bad = json.loads(path.read_text())
        bad['model_includes'] = [{'path': '@repo/examples/placeholder.scs'}]
        path.write_text(json.dumps(bad))
        with mock.patch.object(pdk, 'virtuoso_profile', return_value=None), \
                mock.patch('tkinter.filedialog.askopenfilename', return_value=str(model)) as pick:
            self.app.worklib.choose_library('MY_VCO_LIB')
            self.wait_for(lambda: not self.app.busy)
            pick.assert_called_once()
        self.assertEqual(json.loads(path.read_text())['model_includes'], [{'path': str(model), 'section': 'tt'}])
        self.assertEqual(len(list(path.parent.glob(path.name + '.bak-*'))), 1)

    def test_model_choice_is_not_asked_again_for_the_same_pdk(self):
        from vco_studio.kernel import pdk
        self.wait_for(lambda: (pdkreg.USER_DIR / 'test_process.json').is_file())
        path = pdkreg.USER_DIR / 'test_process.json'
        model = self.t / 'chosen_model.scs'
        model.write_text('section tt\nendsection tt\n')
        bad = json.loads(path.read_text())
        bad['model_includes'] = [{'path': '@repo/examples/placeholder.scs'}]
        path.write_text(json.dumps(bad))
        with mock.patch.object(pdk, 'virtuoso_profile', return_value=None), \
                mock.patch('tkinter.messagebox.showinfo'), \
                mock.patch('tkinter.filedialog.askopenfilename', return_value=str(model)) as pick:
            self.app.worklib.choose_library('MY_VCO_LIB')
            self.wait_for(lambda: not self.app.busy)
            pick.assert_called_once()
            # the binding loses its model again (another window, a reset registry file): the choice is reused
            path.write_text(json.dumps(bad))
            pdkreg.reset_cache()
            pick.reset_mock()
            self.app.worklib.choose_library('MY_VCO_LIB')
            self.wait_for(lambda: not self.app.busy)
            pick.assert_not_called()
            self.assertIn(str(model), self.app.model_text.get('1.0', 'end'))
            # an unreadable choice is asked again
            model.unlink()
            path.write_text(json.dumps(bad))
            pdkreg.reset_cache()
            self.app.worklib.choose_library('MY_VCO_LIB')
            self.wait_for(lambda: not self.app.busy)
            pick.assert_called_once()


if __name__ == '__main__':
    unittest.main()
