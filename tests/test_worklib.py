"""Work library (vco_studio/kernel/worklib.py): cds.lib parsing, technology attachment, PDK lock, export target, Flux env.

The workspaces are synthetic folders: fictional technology libraries (``example_tech`` is an alias of the shipped
demo_a binding, ``demo_b_tech`` the technology library of the test-only demo_b binding)."""
import fixture_env  # noqa: F401 - test bindings, no user site
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from vco_studio.kernel import catalog, native, passive_em, pdk, worklib
from vco_studio.kernel.common import ROOT


def oa_library(path, tech):
    """A directory that looks like an OA library attached to ``tech`` (data.dm carries the techLibName attribute)."""
    p = Path(path)
    p.mkdir(parents=True)
    (p / 'cdsinfo.tag').write_text('CDSLIBRARY\nNAMESPACE LibraryUnix\n')
    if tech:
        (p / 'data.dm').write_bytes(b'gE#\x00\x0222.60.007\x00techLibName\x00\x00\x07' + tech.encode() + b'\x00cdfData\x00')
    return p


class Workspace:
    def __init__(self, tech='example_tech'):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.root = root
        (root / 'pdk').mkdir()
        oa_library(root / 'pdk' / 'example_tech', None)
        (root / 'pdk' / 'example_tech' / 'tech.db').write_bytes(b'x')
        (root / 'site').mkdir()
        (root / 'site' / 'cds.lib').write_text('DEFINE example_tech ../pdk/example_tech\nDEFINE gone /nonexistent/gone\n')
        (root / 'ws').mkdir()
        oa_library(root / 'ws' / 'My Lib', tech)
        oa_library(root / 'ws' / 'OTHER', 'demo_b_tech')
        (root / 'ws' / 'cds.lib').write_text(
            '-- comment\nSOFTINCLUDE /nonexistent/cds.lib\nINCLUDE "%s"\nDEFINE WORK "%s"   # quoted path with a space\n'
            'DEFINE OTHER ./OTHER\nUNDEFINE gone\n' % (root / 'site' / 'cds.lib', root / 'ws' / 'My Lib'))
        self.cds = root / 'ws' / 'cds.lib'

    def close(self):
        self.tmp.cleanup()


class ShippedExampleTests(unittest.TestCase):
    def test_example_work_library_locks_demo_a(self):
        """examples/make_work_library.py (README): MY_VCO_LIB is attached to example_tech, an alias of demo_a."""
        import importlib.util
        spec = importlib.util.spec_from_file_location('make_work_library', ROOT / 'examples' / 'make_work_library.py')
        helper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(helper)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        cds = helper.make(Path(folder.name) / 'example-workspace')
        rows = {r['name']: r['kind'] for r in worklib.libraries(cds)}
        self.assertEqual(rows, {'MY_VCO_LIB': 'design', 'example_tech': 'pdk'})
        rec = worklib.describe(cds, 'MY_VCO_LIB', probe=False)
        self.assertEqual((rec['tech_library'], rec['pdk'], rec['pdk_match']['how'], rec['locked']),
                         ('example_tech', 'demo_a', 'alias', True))


class CdsLibTests(unittest.TestCase):
    def setUp(self):
        self.ws = Workspace()

    def tearDown(self):
        self.ws.close()

    def test_entries_follow_include_and_quotes(self):
        e = {x['name']: x for x in worklib.cds_entries(self.ws.cds)}
        self.assertEqual(set(e), {'example_tech', 'WORK', 'OTHER'})
        self.assertEqual(e['WORK']['path'], str((self.ws.root / 'ws' / 'My Lib').resolve()))
        self.assertEqual(e['example_tech']['path'], str((self.ws.root / 'pdk' / 'example_tech').resolve()))
        self.assertTrue(e['OTHER']['exists'])
        # agrees with the native exporter's reader
        self.assertEqual({k: v['path'] for k, v in e.items()}, native.cds_libraries(self.ws.cds))

    def test_select_and_libraries(self):
        self.assertEqual(worklib.select(self.ws.root / 'ws')['cds_lib'], str(self.ws.cds.resolve()))
        with self.assertRaises(ValueError):
            worklib.select(self.ws.root / 'pdk')
        rows = worklib.libraries(self.ws.cds)
        self.assertEqual([r['name'] for r in rows if r['kind'] == 'design'], ['OTHER', 'WORK'])
        self.assertEqual(next(r for r in rows if r['name'] == 'example_tech')['kind'], 'pdk')

    def test_tech_static_and_match(self):
        self.assertEqual(worklib.tech_static(self.ws.root / 'ws' / 'My Lib'), 'example_tech')
        self.assertEqual(worklib.tech_static(self.ws.root / 'pdk' / 'example_tech'), 'example_tech')   # own tech.db
        self.assertIsNone(worklib.tech_static(self.ws.root / 'nothing'))
        m = worklib.match_pdk('example_tech')
        self.assertEqual((m['pdk'], m['how']), ('demo_a', 'alias'))          # pdk.aliases of the shipped binding
        m = worklib.match_pdk('demo_b_tech')
        self.assertEqual((m['pdk'], m['how']), ('demo_b', 'technology library'))
        self.assertEqual(worklib.match_pdk('Example-Tech')['pdk'], 'demo_a')   # fuzzy: case, '-' / '_'
        m = worklib.match_pdk('unknown_tech')
        self.assertIsNone(m['pdk'])
        self.assertEqual(m['candidates'], [])
        # every demo binding uses the device library example_devices: that name alone is ambiguous
        m = worklib.match_pdk('example_devices')
        self.assertEqual((m['pdk'], m['how']), (None, 'ambiguous'))

    def test_describe_apply_lock(self):
        rec = worklib.describe(self.ws.cds, 'WORK', probe=False)
        self.assertEqual((rec['tech_library'], rec['tech_source'], rec['pdk'], rec['locked']),
                         ('example_tech', 'static', 'demo_a', True))
        with self.assertRaises(ValueError):
            worklib.describe(self.ws.cds, 'NOPE', probe=False)
        project = catalog.default_project('class_b', 'nmos', binding='demo_a')
        out = worklib.apply(project, rec)
        self.assertEqual((out['workspace'], out['target_library']), (str(self.ws.root / 'ws'), 'WORK'))
        self.assertTrue(out['work_library']['locked'])
        self.assertEqual(out['binding'], project['binding'])           # same PDK: the binding is kept
        other = worklib.describe(self.ws.cds, 'OTHER', probe=False)
        with self.assertRaises(ValueError):
            worklib.apply(project, other)                                # bound to demo_a, library is demo_b_tech
        moved = worklib.apply(project, other, rebind=True)
        self.assertEqual(moved['pdk'], 'demo_b')
        self.assertTrue(moved['binding'].endswith('demo_b.json'))
        self.assertEqual(worklib.from_project(moved)['library'], 'OTHER')
        self.assertIsNone(worklib.from_project({}, site_fallback=False))
        free = worklib.apply(project, other, lock=False)
        self.assertFalse(free['work_library']['locked'])
        self.assertEqual(free['binding'], project['binding'])

    def test_site_default(self):
        from vco_studio.kernel import site
        cfg = dict(json.loads((Path(__file__).parent / 'fixtures' / 'site.json').read_text()),
                   work_library={'cds_lib': str(self.ws.cds), 'library': 'WORK'})
        f = self.ws.root / 'site.json'
        f.write_text(json.dumps(cfg))
        self.addCleanup(site.reset_cache)
        with mock.patch.dict(os.environ, {'VCO_SITE': str(f)}):
            site.reset_cache()
            d = worklib.site_default()
            self.assertEqual((d['library'], d['source']), ('WORK', 'site'))
            self.assertEqual(worklib.from_project({})['library'], 'WORK')
            self.assertIsNone(worklib.from_project({}, site_fallback=False))
        site.reset_cache()

    def test_probe_falls_back_to_static(self):
        with mock.patch.object(worklib, 'probe_tech', side_effect=RuntimeError('no virtuoso here')):
            rec = worklib.describe(self.ws.cds, 'WORK', probe=True)
        self.assertEqual((rec['tech_source'], rec['pdk']), ('static', 'demo_a'))
        self.assertIn('no virtuoso', rec['tech_probe']['error'])
        fake = {'tech_library': 'demo_b_tech', 'methods': {'techGetTechLibName': 'demo_b_tech'}, 'cells': 0,
                'receipt': {'log': 'x'}}
        with mock.patch.object(worklib, 'probe_tech', return_value=fake):
            rec = worklib.describe(self.ws.cds, 'WORK', probe=True)
        self.assertEqual((rec['tech_source'], rec['tech_library'], rec['pdk']), ('virtuoso', 'demo_b_tech', 'demo_b'))

    def test_probe_uses_native_profile_and_site_lock(self):
        """The Virtuoso probe runs through the user's native profile, under the site sim_lock_command prefix."""
        from vco_studio.kernel import site
        seen = {}

        def fake_run(workspace, body, folder, profile=None, timeout=180, cancel_event=None, ocean=False, lock=None):
            seen.update(workspace=workspace, profile=profile, lock=lock)
            Path(folder).mkdir(parents=True, exist_ok=True)
            (Path(folder) / 'tech.tsv').write_text('PATH\t/x\ntechGetTechLibName\t"example_tech"\ntechGetTechFile\tnil\n'
                                                   'techLibName_prop\tnil\nCELLS\t3\n')
            return {'log': 'ok'}
        cfg = dict(json.loads((Path(__file__).parent / 'fixtures' / 'site.json').read_text()),
                   sim_lock_command=['my-lock', 'run', 'eda', '--'])
        f = self.ws.root / 'site.json'
        f.write_text(json.dumps(cfg))
        self.addCleanup(site.reset_cache)
        profile = {'virtuoso': 'virtuoso', 'runtime_root': str(self.ws.root / 'native')}
        with mock.patch.dict(os.environ, {'VCO_SITE': str(f)}), mock.patch.object(pdk, 'run_skill', fake_run):
            site.reset_cache()
            got = worklib.probe_tech(str(self.ws.root / 'ws'), 'WORK', profile)
        self.assertEqual(got['tech_library'], 'example_tech')
        self.assertEqual(got['methods']['techGetTechFile'], None)
        self.assertEqual(seen['lock'], ['my-lock', 'run', 'eda', '--'])
        self.assertEqual(seen['profile'], profile)

    def test_export_target_and_conflicts(self):
        rec = worklib.stored(worklib.describe(self.ws.cds, 'WORK', probe=False))
        self.assertEqual(worklib.cell_conflicts(rec, 'VCO_A'), [])
        for name in ('VCO_A', 'VCO_A__core', 'VCO_AB'):
            (self.ws.root / 'ws' / 'My Lib' / name).mkdir()
        self.assertEqual(worklib.cell_conflicts(rec, 'VCO_A'), ['VCO_A', 'VCO_A__core'])
        t = worklib.native_target(rec, 'VCO_A')
        self.assertEqual(native._target_library(t, self.ws.root / 'out'),
                         ((self.ws.root / 'ws' / 'My Lib').resolve(), True))
        refuse = native._library_header('WORK', 'x', ['VCO_A'], True, False)
        self.assertIn('Refusing existing target cell VCO_A', refuse)
        self.assertNotIn('ddCreateLib', refuse)
        # an agreed replacement moved the cells aside before the build: the build itself never deletes a cell
        replace = native._library_header('WORK', 'x', ['VCO_A'], True, True)
        self.assertNotIn('ddDeleteObj', replace)
        self.assertIn('Refusing existing target cell VCO_A', replace)

    def test_flux_env_and_handoff_block(self):
        rec = worklib.stored(worklib.describe(self.ws.cds, 'WORK', probe=False))
        project = {'work_library': rec, 'workspace': rec['workspace']}
        with mock.patch.dict(os.environ, {}, clear=False):
            for k in ('TFGEN_WORKSPACE', 'TFGEN_CDS_LIB', 'TFGEN_LIBRARY'):
                os.environ.pop(k, None)
            env = passive_em.flux_env(project)
        self.assertEqual(env, {'TFGEN_WORKSPACE': rec['workspace'], 'TFGEN_CDS_LIB': rec['cds_lib'], 'TFGEN_LIBRARY': 'WORK'})
        with mock.patch.dict(os.environ, {'TFGEN_LIBRARY': 'MINE'}):
            self.assertNotIn('TFGEN_LIBRARY', worklib.flux_env(rec))
        self.assertEqual(worklib.handoff_block(rec)['library'], 'WORK')
        self.assertIsNone(worklib.handoff_block(None))

    def test_cli_set_and_show(self):
        project = catalog.default_project('class_b', 'nmos', binding='demo_a')
        p = self.ws.root / 'project.json'
        p.write_text(json.dumps(project))
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1')
        run = lambda *a: subprocess.run([str(ROOT / 'launch'), 'worklib'] + list(a), capture_output=True, text=True, env=env)
        r = run('set', str(p), '--cds-lib', str(self.ws.root / 'ws'), '--library', 'WORK', '--no-probe')
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual((out['work_library']['pdk'], out['work_library']['locked']), ('demo_a', True))
        saved = json.loads(p.read_text())
        self.assertEqual((saved['target_library'], saved['work_library']['library']), ('WORK', 'WORK'))
        self.assertTrue(list(self.ws.root.glob('project.json.bak-*')))
        r = run('set', str(p), '--cds-lib', str(self.ws.cds), '--library', 'OTHER', '--no-probe')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        r = run('show', str(p))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(json.loads(r.stdout)['agrees'])
        r = run('libs', str(self.ws.cds))
        self.assertEqual([x['name'] for x in json.loads(r.stdout)['libraries']][:2], ['OTHER', 'WORK'])

    def test_native_export_defaults_to_work_library(self):
        """launch native export without --library writes into the project work library (scripts only)."""
        from vco_studio.kernel import generator
        project = worklib.apply(catalog.default_project('class_b', 'nmos', binding='demo_a'),
                                worklib.describe(self.ws.cds, 'WORK', probe=False))
        gen = self.ws.root / 'gen'
        generator.generate(project, gen)
        out = self.ws.root / 'native-out'
        r = subprocess.run([str(ROOT / 'launch'), 'native', 'export', str(gen), '--cell', 'VCO_X', '--output', str(out)],
                           capture_output=True, text=True, env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'))
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        receipt = json.loads(r.stdout)
        self.assertEqual(receipt['target']['library'], 'WORK')
        self.assertEqual(Path(receipt['target']['workspace']).resolve(), (self.ws.root / 'ws').resolve())
        self.assertTrue(receipt['target'].get('work_library'))
        r = subprocess.run([str(ROOT / 'launch'), 'native', 'export', str(gen), '--cell', 'VCO_Y', '--output',
                            str(self.ws.root / 'o2'), '--library', 'ELSEWHERE', '--workspace', str(self.ws.root / 'ws')],
                           capture_output=True, text=True, env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'))
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        self.assertFalse(json.loads(r.stdout)['target'].get('work_library'))


@unittest.skipUnless(os.environ.get('DISPLAY'), 'Requires actual X11 display')
class WorkLibUITests(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        from vco_studio.studio.ui import StudioApp
        self.ws = Workspace()
        self.temp = tempfile.TemporaryDirectory()
        self.root = tk.Tk()
        self.app = StudioApp(self.root, runtime=Path(self.temp.name) / 'runtime')
        self.root.update()

    def tearDown(self):
        self.root.destroy()
        self.temp.cleanup()
        self.ws.close()

    def test_pick_lock_confirm_roundtrip(self):
        app = self.app
        panel = app.worklib
        self.assertTrue(panel.load_workspace(str(self.ws.cds)))
        self.assertTrue(str(panel.library_box.cget('values')[0]).startswith('OTHER'))
        panel.choose_library('WORK  · design library', probe=False)
        self.root.update()
        self.assertEqual(panel.record['pdk'], 'demo_a')
        self.assertIn('locked by the work library', panel.info.get())
        self.assertEqual(app.binding['pdk']['id'], 'demo_a')
        self.assertEqual((app.workspace.get(), app.target_library.get()), (str(self.ws.root / 'ws'), 'WORK'))
        self.assertTrue(app.param_panel.rows)
        from vco_studio.kernel import pdkreg
        other, _ = pdkreg.load_binding('demo_b')
        panel.ask = lambda *a: False
        self.assertFalse(panel.confirm_binding_change(other))
        app.registered_pdk.set('demo_b')
        app.load_registered_binding()
        self.assertEqual(app.binding['pdk']['id'], 'demo_a')          # refused: still locked
        panel.ask = lambda *a: True
        app.load_registered_binding()
        self.assertEqual(app.binding['pdk']['id'], 'demo_b')
        self.assertFalse(panel.record['locked'])
        project = app.collect_project()
        self.assertEqual(project['work_library']['library'], 'WORK')
        panel.clear()
        self.assertNotIn('work_library', app.collect_project())
        app.apply_project(project)
        self.assertEqual(app.collect_project()['work_library'], project['work_library'])
        target, conflicts = panel.export_target(project['target_cell'])
        self.assertEqual((target['library'], conflicts), ('WORK', []))

    def wait_for_job(self):
        t = time.monotonic() + 10
        while self.app.busy and time.monotonic() < t:
            self.root.update()
            time.sleep(.01)
        self.assertFalse(self.app.busy, self.app.status.get())

    def test_automatic_check_under_a_site_lock(self):
        panel = self.app.worklib
        panel.load_workspace(str(self.ws.cds))
        profile = {'virtuoso': 'virt'}
        attachment = {'tech_library': 'example_tech', 'methods': {}, 'cells': 0, 'receipt': {}}
        with mock.patch.object(pdk, 'site_lock', return_value=['my-lock', '--']), \
                mock.patch.object(pdk, 'virtuoso_profile', return_value=profile), \
                mock.patch.object(worklib, 'probe_tech', return_value=attachment) as probe:
            panel.choose_library('WORK')
            self.assertIn('Recognizing PDK', panel.info.get())
            self.wait_for_job()
        probe.assert_called_once()
        self.assertEqual(panel.record['tech_source'], 'virtuoso')
        self.assertTrue(panel.record['locked'])

    def test_one_generate_button_with_and_without_native_runtime(self):
        from contextlib import nullcontext
        from vco_studio.kernel import native, runner
        app, panel = self.app, self.app.worklib
        app.load_example()
        panel.load_workspace(str(self.ws.cds))
        panel.choose_library('WORK', probe=False)
        self.assertEqual(app.netlist_button.cget('text'), 'Generate')
        self.assertFalse(hasattr(app, 'native_button'))
        with mock.patch.object(pdk, 'virtuoso_profile', return_value=None), \
                mock.patch.object(native, 'export_generated') as export:
            app.netlist_button.invoke()
            self.wait_for_job()
        export.assert_not_called()
        self.assertTrue((app.generated_dir / 'graph.json').is_file())
        self.assertIn('native build skipped: Virtuoso is unavailable', app.status.get())

        with mock.patch.object(pdk, 'virtuoso_profile', return_value={'virtuoso': 'virt'}), \
                mock.patch.object(runner, 'site_locked', return_value=nullcontext()) as lock, \
                mock.patch.object(native, 'export_generated', return_value={'status': 'verified'}) as export:
            app.netlist_button.invoke()
            self.wait_for_job()
            export.assert_called_once()
            args, kwargs = export.call_args
            self.assertEqual(args[1]['library'], 'WORK')
            self.assertTrue(kwargs['execute'])
            lock.assert_called_once()
            self.assertIn('Native connectivity and netlist verified', app.status.get())
            (Path(panel.record['library_path']) / app.target_cell.get()).mkdir()
            panel.ask = mock.Mock(return_value=False)
            export.reset_mock()
            # the build asks (through the window) only after its checks, for the cells it writes
            from vco_studio.kernel.cellguard import CellsKept

            cell = app.target_cell.get()

            def build(*args, confirm=None, **kwargs):
                if not confirm([cell]):
                    raise CellsKept('existing cells were kept')
                return {'status': 'verified'}
            export.side_effect = build
            app.netlist_button.invoke()
            self.wait_for_job()
            panel.ask.assert_called_once()
            self.assertIn(cell, panel.ask.call_args[0][1])
            self.assertTrue((app.generated_dir / 'graph.json').is_file())
            self.assertIn('existing cells were kept', app.status.get())

    def test_a_project_without_a_library_record(self):
        """Projects of the command line only name their workspace and library; projects of older versions name none."""
        app, panel = self.app, self.app.worklib
        app.load_example()
        plain = {k: v for k, v in app.collect_project().items() if k != 'work_library'}
        self.assertEqual(plain['binding']['pdk']['id'], 'demo_a')
        panel.load_workspace(str(self.ws.cds))
        panel.choose_library('WORK', probe=False)
        for names in ({'workspace': '', 'target_library': ''},                     # the library of the window stays
                      {'workspace': str(self.ws.root / 'ws'), 'target_library': 'WORK'}):
            app.apply_project(dict(plain, **names))
            self.assertEqual((panel.record['library'], panel.record['locked']), ('WORK', True))
            self.assertEqual((app.workspace.get(), app.target_library.get()), (str(self.ws.root / 'ws'), 'WORK'))
            self.assertIsNotNone(panel.export_target('x')[0])
        panel.clear()                                                              # a new window: only the project names it
        app.apply_project(dict(plain, workspace=str(self.ws.root / 'ws'), target_library='WORK'))
        self.assertEqual((panel.record['library'], panel.library.get()), ('WORK', 'WORK'))
        self.assertEqual(app.binding['pdk']['id'], 'demo_a')
        self.assertIn('work_library', app.collect_project())
        # named in part: the selected library only when it is that one; the names of the project stay
        for names, expect in (({'workspace': '', 'target_library': 'WORK'}, 'WORK'), ({'workspace': '', 'target_library': 'THEIRS'}, None),
                              ({'workspace': '/other/workspace', 'target_library': ''}, None)):
            panel.load_workspace(str(self.ws.cds))
            panel.choose_library('WORK', probe=False)
            app.apply_project(dict(plain, **names))
            self.assertEqual(panel.record and panel.record['library'], expect)
            if expect is None:
                self.assertEqual((app.workspace.get(), app.target_library.get()), (names['workspace'], names['target_library']))
                self.assertIsNone(panel.export_target('x')[0])
        # a library of another PDK, or one that is not there, is not taken
        for name in ('OTHER', 'NOT_THERE'):
            with mock.patch.object(app, '_log', wraps=app._log) as log:
                app.apply_project(dict(plain, workspace=str(self.ws.root / 'ws'), target_library=name))
            self.assertIsNone(panel.record)
            self.assertTrue(any(c.args[0] == 'WARN' and name in c.args[1] for c in log.call_args_list))
        panel.choose_library('WORK', probe=False)
        panel.clear()                                                              # cleared by the user: stays cleared
        app.apply_project(app.collect_project())
        self.assertIsNone(panel.record)

    def test_the_values_of_the_pdk_are_read_only_when_wanted(self):
        from vco_studio.kernel import catalog, cdfprobe
        app, panel = self.app, self.app.array_panel
        calls = []

        def answer(binding, cases, **_):
            calls.append(len(cases))
            return {case: {'parameters': {}, 'callback_errors': [], 'limits': {}} for case in cases}
        profile = {'virtuoso': 'virt'}
        with mock.patch.object(pdk, 'virtuoso_profile', side_effect=lambda *a, **k: dict(profile)), \
                mock.patch.object(cdfprobe, 'probe_many', side_effect=answer), \
                mock.patch.object(cdfprobe, 'probe_fins', return_value={}):
            project = dict(catalog.default_project('class_b', 'nmos', binding='demo_a'), workspace=str(self.ws.cds.parent), target_library='')
            app.apply_project(project)
            self.wait_for_values()
            self.assertEqual((calls, panel.probe_job), ([], None))                  # looking at a project starts nothing
            self.assertIn('estimated from the device binding. Virtuoso is not started', panel.source_note.get())
            self.assertTrue(panel.read_button.winfo_manager())
            dialog = panel.open_settings(('array', 'switch'))
            self.pump(.3)
            self.assertIn('after a work library is selected', dialog.status.get())
            dialog.close()
            with mock.patch.object(app, '_start') as start:                         # and Generate waits for nothing
                app.generate()
                start.assert_called_once()
            panel.read_button.invoke()
            self.wait_for_values()
            self.assertEqual(len(calls), 1)
            self.assertIn('read from the PDK', panel.source_note.get())
            self.assertFalse(panel.read_button.winfo_manager())
            app.apply_project(project)                                              # asked for one project, not for the next
            self.assertFalse(panel.may_read())
            panel.probe_cache.values.clear()
            app.worklib.record = {'library': 'WORK', 'cds_lib': str(self.ws.cds)}
            panel.refresh()
            self.wait_for_values()
            self.assertEqual(len(calls), 2)
            app.worklib.record = None
            profile.clear()
        with mock.patch.object(pdk, 'virtuoso_profile', return_value=None):
            panel.probe_cache.values.clear()
            panel.refresh()
            self.assertIn('no Virtuoso workspace', panel.source_note.get())
            self.assertFalse(panel.read_button.winfo_manager())

    def pump(self, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.root.update()
            time.sleep(.01)

    def wait_for_values(self):
        end = time.monotonic() + 10
        while not self.app.array_panel.settled() and time.monotonic() < end:
            self.root.update()
            time.sleep(.01)
        self.assertTrue(self.app.array_panel.settled())

    def held_recognition(self):
        """Choose WORK with a recognition that ends when the returned event is set."""
        import threading
        go, bind = threading.Event(), worklib.bind

        def held(cds, name, **kw):
            go.wait(10)
            return bind(cds, name, probe=False)
        patcher = mock.patch.object(worklib, 'bind', side_effect=held)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(go.set)
        self.app.worklib.load_workspace(str(self.ws.cds))
        with mock.patch.object(pdk, 'virtuoso_profile', return_value=None):
            self.app.worklib.choose_library('WORK')
        return go

    def test_generate_during_the_recognition_waits(self):
        app = self.app
        app.load_example()
        go = self.held_recognition()
        self.assertEqual(str(app.netlist_button.cget('state')), 'normal')
        with mock.patch.object(pdk, 'virtuoso_profile', return_value=None):
            app.netlist_button.invoke()
            self.assertIn('the task starts by itself', app.status.get())
            app.netlist_button.invoke()                                            # a second click changes nothing
            app.load_project('/not/opened.json')
            self.assertIn('is running; wait for it', app.status.get())
            app._changed()                                                         # an input edited meanwhile
            go.set()
            t = time.monotonic() + 15
            while app.generated_dir is None and time.monotonic() < t:
                self.root.update()
                time.sleep(.01)
            self.wait_for_job()
        self.assertTrue(app.worklib.record['locked'])
        self.assertIn('CDF resolved', app.worklib.info.get())
        self.assertTrue((app.generated_dir / 'graph.json').is_file())
        self.assertEqual(len(list(app.generated_dir.parent.iterdir())), 1)
        self.assertIn('native build skipped', app.status.get())
        self.assertNotEqual(app.status_chip._state.cget('text'), 'Done')

    def test_a_recognition_of_another_library_is_not_applied(self):
        from vco_studio.studio import handoff
        app, panel = self.app, self.app.worklib
        app.load_example()
        go = self.held_recognition()
        # no other design is opened meanwhile, by whichever way
        with mock.patch('tkinter.filedialog.askopenfilename') as ask:
            app.handoff_panel.open()
            app.load_project()
        ask.assert_not_called()
        with self.assertRaisesRegex(ValueError, 'A task is running'):
            handoff.apply_profile(app, '/not/read.json')
        # and if the record changed nevertheless, the late result is dropped
        other = dict(panel.record, library='OTHER')
        panel.record = dict(other)
        go.set()
        self.wait_for_job()
        self.assertEqual(panel.record, other)

    def test_cancel_and_failure_of_the_recognition_drop_the_waiting_task(self):
        app = self.app
        app.load_example()
        go = self.held_recognition()
        app.netlist_button.invoke()
        app.cancel()                                                               # the waiting task only
        self.assertIsNone(app._waiting)
        self.assertFalse(app.cancel_event.is_set())
        app.netlist_button.invoke()
        app.cancel()
        app.cancel()                                                               # now the recognition
        self.assertTrue(app.cancel_event.is_set())
        go.set()
        self.wait_for_job()
        with mock.patch.object(worklib, 'bind', side_effect=RuntimeError('no answer')):
            app.worklib.choose_library('WORK')
            app.netlist_button.invoke()
            self.wait_for_job()
        self.assertIsNone(app._waiting)
        self.assertFalse(app.recognizing)
        self.assertIn('no answer', app.status.get())
        self.assertIsNone(app.generated_dir)

    def test_the_hand_off_page_belongs_to_the_open_project(self):
        app, page = self.app, self.app.handoff_panel
        app.load_example()
        project = app.collect_project()
        with mock.patch.object(pdk, 'virtuoso_profile', return_value=None):
            app.netlist_button.invoke()
            self.assertEqual(str(page.write_button.cget('state')), 'disabled')
            t = time.monotonic() + 15
            while app.generated_dir is None and time.monotonic() < t:
                self.root.update()
                time.sleep(.01)
            self.wait_for_job()
        self.assertEqual((page.generated.get(), str(page.write_button.cget('state'))), (str(app.generated_dir), 'normal'))
        self.assertIn('The design is generated', page.status.get())
        both, neither = (Path(self.temp.name) / name for name in ('both.json', 'neither.json'))
        with mock.patch('tkinter.filedialog.asksaveasfilename', side_effect=[str(both), str(neither)]):
            page.save()
            layout = json.loads(both.read_text())['layout']
            self.assertEqual((layout['drc'], layout['leg_caps']), (True, True))
            page.drc.set(False)
            page.leg_caps.set(False)
            page.save()
            layout = json.loads(neither.read_text())['layout']
            self.assertEqual((layout['drc'], layout['leg_caps']), (False, False))
        self.assertEqual(str(page.launch_button.cget('state')), 'normal')
        app.apply_project(project)
        self.assertEqual((page.generated.get(), page.profile, app.generated_dir), ('', None, None))
        self.assertIn('Generate circuit files', page.status.get())
        self.assertEqual({str(b.cget('state')) for b in (page.write_button, page.launch_button)}, {'disabled'})
        self.assertTrue(page.drc.get() and page.leg_caps.get())

    def test_param_panel_edit(self):
        import copy
        from vco_studio.kernel import pdkreg
        b, _ = pdkreg.load_binding('demo_a')
        b = copy.deepcopy(b)
        b['roles']['res']['provenance'] = {'metadata': {'cdf': {
            'l': {'type': 'string', 'default': '10u', 'prompt': 'Length'},
            'w': {'type': 'string', 'default': '2u', 'prompt': 'Width'},
            'rv': {'type': 'string', 'default': '1k', 'prompt': 'Resistance'}}, 'spectre': {}}}
        self.app._apply_binding(b)
        rows = self.app.param_panel.rows
        i = next(k for k, r in enumerate(rows) if r['role'] == 'res' and r['canonical'] == 'r')
        self.assertTrue(rows[i]['confirm'])                       # prompt-only match: flagged
        self.app.param_panel.edit(i, ('rv', ''))
        self.assertEqual(self.app.binding['roles']['res']['parameter_map']['r'], 'rv')
        row = next(r for r in self.app.param_panel.rows if r['role'] == 'res' and r['canonical'] == 'r')
        self.assertFalse(row['confirm'])
        path = self.app.param_panel.save_override()
        self.assertTrue(Path(path).is_file())
        self.assertEqual(Path(path).name, 'demo_a.json')
        # the override is applied the next time the registered PDK is loaded
        self.app.registered_pdk.set('demo_a')
        self.app.load_registered_binding()
        self.assertEqual(self.app.binding['roles']['res']['parameter_map']['r'], 'rv')
        self.assertEqual(self.app.binding['parameter_overrides'], str(path))


class SiteLockTests(unittest.TestCase):
    """Studio Virtuoso reads (Discover devices, Resolve terminals and CDF, the work-library check) run under the site
    sim_lock_command when it is set; the native build and the tools hold it once for the whole run."""

    def _fake(self, root):
        virt = root / 'virtuoso'
        # stand-in Virtuoso: honours -restore <driver> by writing job.ok next to it
        virt.write_text('#!/bin/bash\nwhile [ $# -gt 0 ]; do [ "$1" = -restore ] && d=$2; shift; done\n'
                        'echo OK > "$(dirname "$d")/job.ok"\n')
        lock = root / 'lock'
        # stand-in lock command: waits (queue), records its argv, then runs the command
        lock.write_text('#!/bin/bash\nsleep 1.5\necho "$@" > %s\nexec "$@"\n' % (root / 'lock.args'))
        for f in (virt, lock):
            f.chmod(0o755)
        (root / 'ws').mkdir()
        (root / 'ws' / 'cds.lib').write_text('')
        return {'virtuoso': str(virt), 'ocean': str(virt), 'runtime_root': str(root / 'rt')}, [str(lock)]

    def test_lock_prefix_and_timeout_after_acquire(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            prof, lock = self._fake(root)
            # a 1 s timeout is shorter than the 1.5 s queue wait: it counts only once the lock is held
            r = pdk.run_skill(root / 'ws', 't', root / 'job1', prof, timeout=1, lock=lock)
            self.assertEqual(r['lock'], lock)
            self.assertTrue((root / 'job1' / 'started').is_file())
            self.assertIn(str(root / 'job1' / 'child.sh'), (root / 'lock.args').read_text())
            r = pdk.run_skill(root / 'ws', 't', root / 'job2', prof, timeout=5)
            self.assertNotIn('lock', r)
            self.assertFalse((root / 'job2' / 'started').exists())

    def test_the_timeout_counts_from_the_last_output(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            prof, _ = self._fake(root)
            virt = Path(prof['virtuoso'])
            head = '#!/bin/bash\nwhile [ $# -gt 0 ]; do [ "$1" = -restore ] && d=$(dirname "$2"); shift; done\n'
            # writes for 3 s in steps shorter than the 1.5 s timeout: a slow job, not a stuck one
            virt.write_text(head + 'for i in 1 2 3 4 5 6; do echo $i >> "$d/values.tsv"; sleep .5; done\necho OK > "$d/job.ok"\n')
            self.assertEqual(pdk.run_skill(root / 'ws', 't', root / 'slow', prof, timeout=1.5)['returncode'], 0)
            virt.write_text(head + 'echo 1 > "$d/values.tsv"\nsleep 30\n')
            with self.assertRaisesRegex(TimeoutError, 'no new output'):
                pdk.run_skill(root / 'ws', 't', root / 'stuck', prof, timeout=1)
            virt.write_text(head + 'while true; do echo 1 >> "$d/values.tsv"; sleep .1; done\n')
            with mock.patch.object(pdk, 'TIMEOUT_CAP', 2), self.assertRaisesRegex(TimeoutError, 'not finished'):
                pdk.run_skill(root / 'ws', 't', root / 'endless', prof, timeout=1)

    def test_site_locked_holds_once(self):
        from vco_studio.kernel import runner
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            prof, lock = self._fake(root)
            with runner.site_locked(lock) as held:
                self.assertEqual(held, lock)
                self.assertIn('exec cat', (root / 'lock.args').read_text())   # one holder child for the block
                (root / 'lock.args').unlink()
                r = runner.run_bounded(['/bin/echo', 'hi'], root, 5, root / 'run.log')
                self.assertEqual(r['exit_code'], 0)
                r = pdk.run_skill(root / 'ws', 't', root / 'job3', prof, timeout=5, lock=lock)
                self.assertNotIn('lock', r)              # already held: runs directly
                with runner.site_locked(lock) as inner:   # nested block: no second holder
                    self.assertEqual(inner, lock)
                self.assertFalse((root / 'lock.args').exists())
            self.assertIsNone(runner.held_lock())
            with runner.site_locked(None) as none:
                self.assertIsNone(none)

    def test_site_locked_cancel_while_waiting(self):
        import threading
        from vco_studio.kernel import runner
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            slow = root / 'slow'
            slow.write_text('#!/bin/bash\nsleep 30\nexec "$@"\n')
            slow.chmod(0o755)
            ev = threading.Event()
            ev.set()
            t = time.time()
            with self.assertRaises(runner.SolverInterrupted):
                with runner.site_locked([str(slow)], cancel_event=ev):
                    pass
            self.assertLess(time.time() - t, 10)

    def test_site_lock(self):
        from vco_studio.kernel import site
        with mock.patch.object(site, 'load', return_value={'sim_lock_command': ['my-lock', 'run', 'eda', '--']}):
            self.assertEqual(pdk.site_lock(), ['my-lock', 'run', 'eda', '--'])
        for cfg in ({}, {'sim_lock_command': []}):
            with mock.patch.object(site, 'load', return_value=cfg):
                self.assertIsNone(pdk.site_lock())


if __name__ == '__main__':
    unittest.main()


class MappingDiscoveryTests(unittest.TestCase):
    """cds.lib / cds.lib.<x> / cds_<x>.lib found by itself; unreadable or missing includes do not block."""

    def test_names_order_and_select(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            for n in ('cds_abc.lib', 'cds.lib.abc', 'cds.lib.bak-1', 'other.lib'):
                (d / n).write_text('DEFINE A a\n')
            self.assertEqual([p.name for p in worklib.mapping_files(d)], ['cds.lib.abc', 'cds_abc.lib'])
            self.assertEqual(Path(worklib.select(d)['cds_lib']).name, 'cds.lib.abc')
            self.assertEqual(Path(worklib.select(d / 'cds_abc.lib')['cds_lib']).name, 'cds_abc.lib')
            self.assertEqual(worklib.discover([d / 'none', d]).name, 'cds.lib.abc')
            self.assertIsNone(worklib.discover([d / 'none']))

    def test_missing_include_skipped_and_chosen_library_must_be_readable(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            (d / 'mine').mkdir()
            (d / 'cds.lib').write_text('SOFTINCLUDE gone.lib\nINCLUDE missing.lib\nDEFINE Mine mine\nDEFINE Lost lost\n')
            names = [e['name'] for e in worklib.cds_entries(d / 'cds.lib') if e.get('name')]
            self.assertEqual(names, ['Mine', 'Lost'])
            self.assertEqual(len(worklib.skipped(d / 'cds.lib')), 1)
            with self.assertRaises(ValueError):
                worklib.describe(d / 'cds.lib', 'Lost', probe=False)
