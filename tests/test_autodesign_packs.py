"""Packs of kind ``autodesign`` beside the structure packs: the pack commands on them (kernel packs.HANDLERS), structure
packs that no longer carry a design recipe, the design commands without a recipe, and what does not need one."""
import fixture_env  # noqa: F401 - test bindings, no user site
import argparse
import csv
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from test_layers import ABSENT, CLI, child

from vco_studio.autodesign import coefficients, knowledge, recipes, strategies, tailsel
from vco_studio.delivery import calibration
from vco_studio.kernel import catalog, generator, native, packs
from vco_studio.kernel.common import ROOT, read_json
from vco_studio.kernel.exttools import ToolMissing
from vco_studio.kernel.schematic_bus import BUS, interface_ports
from vco_studio.kernel.vendored import packkit
from vco_studio.measure import cmr_z11, cmtest
from vco_studio.studio import tb_launch, ui_packs

sys.path.insert(0, str(ROOT / 'tools'))
import old_packs  # noqa: E402

STRUCTURES = [(f['id'], v['id']) for f in catalog.list_studio_families() for v in f['variants']]
FAMILIES = sorted({family for family, _ in STRUCTURES})
ENTRY = ABSENT + 'from vco_studio import autodesign_cli\nsys.exit(autodesign_cli.main(sys.argv[2:]))\n'


class Roots(unittest.TestCase):
    """Two pack roots made from the bundled packs: ``bare`` holds the structure packs alone (they carry no design
    recipe), ``full`` holds them with their autodesign packs. ``made``: where the autodesign packs are copied from."""

    @classmethod
    def setUpClass(cls):
        packs.reload()
        cls.tmp = Path(tempfile.mkdtemp(prefix='vco-adpacks-'))
        cls.addClassCleanup(shutil.rmtree, cls.tmp, True)
        cls.addClassCleanup(packs.reload)
        cls.bare, cls.full, cls.made = cls.tmp / 'bare', cls.tmp / 'full', packs.BUNDLED
        shutil.copytree(packs.BUNDLED / 'schematic', cls.bare / 'schematic')
        shutil.copytree(packs.BUNDLED / 'schematic', cls.full / 'schematic')
        shutil.copytree(packs.BUNDLED / 'autodesign', cls.full / 'autodesign')
        for family, variant in STRUCTURES:
            assert 'design_recipe' not in catalog.get_variant(family, variant) and packs.get(family).version == '1.1.0'

    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix='work-', dir=str(self.tmp)))

    @staticmethod
    def env(root):
        return {'VCO_PACKS_PATH': str(root), 'VCO_PACKS_BUNDLED': '0'}

    def installed(self, root):
        """Context: only the packs under ``root`` are installed."""
        test = self

        class Use:
            def __enter__(self):
                self.patch = mock.patch.dict(os.environ, test.env(root))
                self.patch.start()
                packs.reload()

            def __exit__(self, *exc):
                self.patch.stop()
                packs.reload()
        return Use()

    def launch(self, root, *argv, script='run.py'):
        out = subprocess.run([sys.executable, str(ROOT / script), *map(str, argv)], cwd=str(self.work), stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, timeout=300, env=dict(os.environ, **self.env(root)))
        return out

    def error(self, out):
        return json.loads(out.stderr.strip().splitlines()[-1])


class WithoutAutodesignPacks(Roots):
    """Structure packs that carry no recipe: Design Studio, the testbench request and the measurements are the same with
    and without the autodesign packs; the design commands name the missing pack before they do anything."""

    def generated(self, root, family, variant, omit=()):
        """{file: bytes} of the generated default design (without the project keys ``omit``), made at one fixed place."""
        target = self.work / 'generated'
        with self.installed(root):
            project = catalog.default_project(family, variant)
            project.update(target_cell='DUT')
            for key in omit:
                project.pop(key, None)
            generator.generate(project, target)
            graph = read_json(target / 'graph.json')
            ports = [dict(port, suggested_role={'VDD': 'supply', 'VDDB': 'supply', 'VDC': 'bias'}.get(port['name'], 'external'),
                          members=[f'{bus[1]}<{k}>' for k in reversed(range(int(bus[2]) + 1))] if (bus := BUS.fullmatch(port['name']))
                          else [port['name']]) for port in interface_ports(graph)]
            work = dict(library='Work', library_path=str(self.work / 'Work'), cds_lib=str(self.work / 'cds.lib'))
            request = tb_launch.build_request(target, self.work, ports, work)
            modes, per_code = cmtest.modes_of(project), cmtest.aux_tuned_per_code(project)
            # the request of the native schematic export (prepared, not run)
            resolved_graph, resolved = generator.make_graph(project)
            try:
                native.export(resolved_graph, resolved['binding'], {'library': 'Private', 'cell': 'DUT'}, self.work / 'native')
            except ValueError as exc:
                (self.work / 'native').mkdir(exist_ok=True)
                (self.work / 'native' / 'refused.txt').write_text(str(exc))
        files = {f.relative_to(target).as_posix(): f.read_bytes() for f in sorted(target.rglob('*')) if f.is_file()}
        files.update({'native/' + f.name: f.read_bytes().replace(str(root).encode(), b'<ROOT>')
                      for f in sorted((self.work / 'native').iterdir()) if f.is_file()})
        shutil.rmtree(target)
        shutil.rmtree(self.work / 'native')
        for f in self.work.glob('*.json'):
            f.unlink()
        return files, json.dumps(request, sort_keys=True), (modes, per_code)

    def test_generation_and_testbench_request_do_not_depend_on_them(self):
        for family, variant in STRUCTURES:
            with self.subTest(structure=family + '/' + variant):
                with_packs, without = self.generated(self.full, family, variant), self.generated(self.bare, family, variant)
                self.assertEqual(sorted(with_packs[0]), sorted(without[0]))
                self.assertTrue({'graph.json', 'circuit.scs', 'tb.scs', 'packaged.json', 'manifest.json'} <= set(without[0]))
                self.assertTrue({'native/native-request.json', 'native/build.il'} <= set(without[0]) or 'native/refused.txt' in without[0])
                for name in with_packs[0]:
                    self.assertEqual(with_packs[0][name], without[0][name], name)
                self.assertEqual(with_packs[1:], without[1:])
        # and the structure packs 1.0.0, which carried the recipes, give the same design folder for the same project (they do
        # not state the inductor structures of new projects); that choice leaves the circuit files alone
        old = old_packs.install(self.work / 'old')
        for family, variant in STRUCTURES:
            then, now = self.generated(old, family, variant), self.generated(self.bare, family, variant, omit=('magnetics',))
            current = self.generated(self.bare, family, variant)[0]
            for name in ('circuit.scs', 'graph.json', 'tb.scs'):
                self.assertEqual(then[0][name], current[name], (family, variant, name))
            for name in sorted(set(then[0]) | set(now[0])):
                if not name.startswith('native/'):                  # the export request records the pack version
                    self.assertEqual(then[0].get(name), now[0].get(name), (family, variant, name))
            self.assertEqual(then[1:], now[1:])
            request = json.loads(now[0]['native/native-request.json'])
            self.assertEqual([(p['id'], p['version']) for p in request['packs']], [(family, '1.1.0')])
            self.assertEqual({k: v for k, v in json.loads(then[0]['native/native-request.json']).items() if k != 'packs'},
                             {k: v for k, v in request.items() if k != 'packs'})
            self.assertEqual(then[0]['native/build.il'], now[0]['native/build.il'])

    def test_the_tank_scan_does_not_depend_on_them(self):
        """A measurement command with the engine stubbed (as tests/test_layers.py runs it): the same result and the same
        files with and without the autodesign packs."""
        import test_evidence_table as TE
        from vco_studio.measure import scan as MS, tank_command, tools

        def run(design, codes, **kw):
            return dict(TE.scan_out(codes), processes=2, run_dir=None)

        def scan(root, family, variant):
            target = self.work / 'scan'
            with self.installed(root), mock.patch.object(MS, 'scan', run), mock.patch.object(tools, 'require_command', lambda *a, **k: None):
                result = tank_command.tank_scan(catalog.default_project(family, variant), str(target))
            result.pop('runtime_s')
            files = {f.relative_to(target).as_posix(): f.read_bytes() for f in sorted(target.rglob('*')) if f.is_file()}
            for name in [n for n in files if n.endswith('.csv')]:            # the evidence table: every column but the clock
                rows = list(csv.DictReader(io.StringIO(files[name].decode())))
                self.assertIn('time', rows[0])
                files[name] = [{k: v for k, v in row.items() if k != 'time'} for row in rows]
            files['tankscan.json'] = dict(json.loads(files['tankscan.json']), runtime_s=None)
            shutil.rmtree(target)
            return json.dumps(result, sort_keys=True, default=str), files
        for family, variant in (('hegazi', 'tail'), ('du', 'autotracking'), ('class_b', 'nmos')):
            with_packs, without = scan(self.full, family, variant), scan(self.bare, family, variant)
            self.assertEqual(with_packs[0], without[0], (family, variant))
            self.assertEqual(sorted(with_packs[1]), sorted(without[1]))
            # (the manifest of the long table and the request log state the time)
            differing = [n for n in with_packs[1] if with_packs[1][n] != without[1][n]
                         and not n.endswith(('results.manifest.json', 'results.requests.jsonl'))]
            self.assertEqual(differing, [], (family, variant))
            self.assertTrue(json.loads(without[0])['codes'])

    def test_the_circuit_facts_stay_and_the_recipe_is_the_packs(self):
        want = {(f, v): json.dumps(recipes.recipe(f, v)) for f, v in STRUCTURES}           # as bundled
        with self.installed(self.full):
            self.assertEqual(recipes.structures(), STRUCTURES)
            for family, variant in STRUCTURES:
                self.assertEqual(recipes.source(family, variant)[1], recipes.FROM_PACK)
                self.assertEqual(json.dumps(recipes.recipe(family, variant)), want[family, variant])
            self.assertEqual(packs.verify('du', selftest=False)['checks']['recipes'], 'not_declared')
        with self.installed(self.bare):
            self.assertEqual(recipes.structures(), [])
            for family, variant in STRUCTURES:
                facts = catalog.electrical(family, variant)
                old = catalog.recipe(family, variant)
                # the former interface: the facts only, no recipe field
                self.assertEqual(set(old) - set(catalog.ELECTRICAL_KEYS), {'family', 'variant', 'aux_register', 'aux_tracks'})
                self.assertEqual((old['power_knob'], old['winding_scales']), (facts['power_knob'], facts['winding_scales']))
                with self.assertRaises(recipes.RecipeMissing):
                    recipes.recipe(family, variant)
            out = packs.verify('hegazi', selftest=False)
            self.assertEqual((out['status'], out['checks']['electrical'], out['checks']['recipes']), ('ok', True, 'not_declared'))
            self.assertTrue(tailsel.auto_stage('class_b', 'nmos'))      # this reader hides the missing recipe: the commands check first
        self.assertFalse(tailsel.auto_stage('class_b', 'nmos'))         # the recipe of the reference baseline says so

    def test_design_commands_stop_before_they_write(self):
        bare = self.bare
        spec = self.work / 'spec.json'
        spec.write_text(json.dumps({'pdk': 'demo_a', 'center_hz': 10e9, 'tr_min_pct': 30, 'center_tolerance': 0.15, 'power_max_mw': 5}))
        self.assertEqual(self.launch(bare, 'flow-init', '--spec', spec, '--workspace', self.work / 'task').returncode, 0)
        self.assertEqual(self.launch(bare, 'project', 'du', '--output', self.work / 'du.json').returncode, 0)
        self.assertEqual(self.launch(bare, 'generate', self.work / 'du.json', '--output', self.work / 'gen').returncode, 0)
        (self.work / 'grid.json').write_text(json.dumps({'pdks': ['demo_a'], 'families': ['du/autotracking'], 'freqs_ghz': [10], 'powers_mw': [5]}))
        before = sorted(p.relative_to(self.work).as_posix() for p in self.work.rglob('*'))
        cases = {
            'autosize': ('autosize', '--pdk', 'demo_a', '--family', 'du', '--f0-ghz', 10, '--power-mw', 5, '--no-seed', '--output', self.work / 'cell'),
            'run': ('run', '--task', self.work / 'task', '--family', 'du', '--variant', 'autotracking', '--no-seed', '--until', 'spec'),
            'step init': ('step', 'init', '--task', self.work / 'task', '--family', 'du'),
            'step list': ('step', 'list', '--family', 'du'),
            'ratio-design': ('ratio-design', self.work / 'gen', '--output', self.work / 'ratio'),
            'campaign': ('campaign', self.work / 'grid.json', '--outdir', self.work / 'campaign'),
            'recipe': ('recipe', '--family', 'du'),
        }
        for name, argv in cases.items():
            for script in ('run.py', 'run_autodesign.py'):
                out = self.launch(bare, *argv, script=script)
                error = self.error(out)
                self.assertEqual((out.returncode, error['kind'], error['type']), (2, 'missing_dependency', 'RecipeMissing'), (name, out.stderr[-600:]))
                self.assertIn('du.autodesign', error['message'], name)
        self.assertEqual(sorted(p.relative_to(self.work).as_posix() for p in self.work.rglob('*')), before)
        # what needs no recipe answers
        out = self.launch(bare, 'recipe')
        self.assertEqual((out.returncode, json.loads(out.stdout)), (0, {'structures': []}))
        out = self.launch(bare, 'describe', '--json', script='run_autodesign.py')
        self.assertEqual((out.returncode, json.loads(out.stdout)['blocks'][0]['structures']), (0, []))
        out = self.launch(bare, 'pack', 'list')
        self.assertEqual((out.returncode, json.loads(out.stdout)['status']), (0, 'ok'))
        # with the packs: the commands that only read answer as with the bundled structure packs
        for argv in (('step', 'list', '--family', 'du'), ('recipe', '--family', 'du'), ('recipe', '--markdown')):
            out, ref = self.launch(self.full, *argv), self.launch(packs.BUNDLED, *argv)
            self.assertEqual((out.returncode, out.stdout), (0, ref.stdout), argv)

    def test_a_task_whose_structure_is_known_is_checked_from_its_state(self):
        from vco_studio.autodesign import steps
        with self.installed(self.bare):
            with self.assertRaises(recipes.RecipeMissing):
                steps.require_recipe(None, 'du', None)
            steps.require_recipe(str(self.work / 'no_task'), None, None)        # nothing known yet: the command decides
            with mock.patch.object(steps, 'structure_of', return_value=('lim', 'inverse_f', {})):
                with self.assertRaisesRegex(recipes.RecipeMissing, 'lim.autodesign'):
                    steps.require_recipe(str(self.work), 'du', None)
        steps.require_recipe(None, 'du', None)
        self.assertEqual(set(steps.GATED) & {'list', 'show', 'status'}, set())

    def test_flow_calibrate_checks_before_the_task_is_touched(self):
        task = self.work / 'task'
        (task / 'cand').mkdir(parents=True)
        (task / 'cand' / 'project.json').write_text(json.dumps({'family': 'hegazi', 'variant': 'tail'}))
        (task / 'task.json').write_text(json.dumps({'candidates': [{'id': 'c1', 'directory': str(task / 'cand')}]}))
        args = argparse.Namespace(command='flow-calibrate', workspace=str(task), candidate='c1', codes='all', timeout=1,
                                  max_joint_states=1, design_ref=None)
        before = sorted(p.name for p in task.rglob('*'))
        with self.installed(self.bare), mock.patch.object(calibration, 'calibrate') as run:
            with self.assertRaisesRegex(recipes.RecipeMissing, 'hegazi.autodesign'):
                calibration.cli_dispatch(args)
            run.assert_not_called()
        self.assertEqual(sorted(p.name for p in task.rglob('*')), before)

    def test_the_2f_network_design_takes_its_variables_from_the_caller(self):
        two_f = recipes.recipe('guo', 'wideband')['two_f']
        want = cmr_z11.cmr_spec('guo', 'wideband')
        self.assertEqual(want['mode_nodes'], ('DP', 'DN'))
        self.assertIsNone(cmr_z11.cmr_spec('hegazi', 'tail'))
        with self.installed(self.bare):
            self.assertEqual(cmr_z11.cmr_spec('guo', 'wideband', two_f), want)
            self.assertEqual(cmr_z11.cmr_spec('guo', 'wideband', {k: v for k, v in two_f.items() if k != 'step'}), want)
            with self.assertRaisesRegex(recipes.RecipeMissing, 'guo.autodesign'):
                cmr_z11.cmr_spec('guo', 'wideband')
        # without the automatic design the measure layer asks for the file
        code = ABSENT + ('from vco_studio.measure import cmr_z11\n'
                         'try:\n    cmr_z11.cmr_spec("guo", "wideband")\nexcept ValueError as exc:\n    print(exc)\n'
                         'print(cmr_z11.cmr_spec("guo", "wideband", json.loads(sys.argv[2]))["required_peaks"])\n')
        out = child(code, json.dumps(two_f))
        self.assertEqual(out.returncode, 0, out.stderr[-800:])
        self.assertIn('give them with --spec FILE', out.stdout)
        self.assertEqual(out.stdout.strip().splitlines()[-1], '2')

    def test_the_aux_rule_is_read_from_the_template(self):
        for family, variant in STRUCTURES:
            project = catalog.default_project(family, variant)
            regs = project['registers']
            want = 'aux' in regs and not regs['aux'].get('track') and not recipes.recipe(family, variant).get('aux_tracks')
            self.assertEqual(cmtest.aux_tuned_per_code(project), want, (family, variant))


class PackCommands(Roots):
    """verify / install / remove / export / --write-manifest on autodesign packs; the list keeps them as another tool's."""

    def root(self, *families, name='root'):
        """A root with the bare structure packs and a writable place for autodesign packs."""
        root = self.work / name
        shutil.copytree(self.bare / 'schematic', root / 'schematic')
        for family in families:
            shutil.copytree(self.made / 'autodesign' / family, root / 'autodesign' / family)
        return root

    def test_install_verify_export_remove(self):
        root = self.root()
        source = self.made / 'autodesign' / 'du'
        with self.installed(root):
            out = packs.install(source, to=root)
            self.assertEqual((out['status'], out['id'], Path(out['path'])), ('installed', 'du.autodesign', root / 'autodesign' / 'du'))
            row = next(p for p in packs.listing()['packs'] if p['id'] == 'du.autodesign')
            self.assertEqual((row['status'], row['requires']), ('external', [{'id': 'du', 'version': '>=1.1.0,<2', 'ok': True}]))
            self.assertEqual(packs.verify('du.autodesign')['status'], 'ok')
            self.assertEqual(recipes.source('du', 'autotracking')[1], recipes.FROM_PACK)
            with self.assertRaisesRegex(FileExistsError, 'already installed'):
                packs.install(source, to=root)
            # an edited file: verify says so, --write-manifest records it
            recipe = root / 'autodesign' / 'du' / 'recipes' / 'autotracking.json'
            recipe.write_text(recipe.read_text() + '\n')
            self.assertEqual(packs.verify('du.autodesign')['errors'], ['sha256 mismatch recipes/autotracking.json'])
            self.assertEqual(packs.write_manifest('du.autodesign')['id'], 'du.autodesign')
            self.assertEqual(packs.verify('du.autodesign')['status'], 'ok')
            out = packs.export('du.autodesign', self.work / 'du.autodesign.zip')
            self.assertEqual(out['status'], 'exported')
            self.assertEqual(packs.dependents('du'), ['du.autodesign'])
            with self.assertRaisesRegex(ValueError, 'required by du.autodesign'):
                packs.remove('du')
            self.assertEqual(packs.remove('du.autodesign')['status'], 'removed')
            self.assertFalse((root / 'autodesign' / 'du').exists())
            self.assertEqual(packs.install(self.work / 'du.autodesign.zip', to=root)['id'], 'du.autodesign')
            self.assertEqual(packs.verify('du.autodesign')['status'], 'ok')
            # the commands only schematic packs have
            for out in (packs.write_selftest('du.autodesign'), packs.new('du', 'autodesign', root)):
                self.assertEqual(out['status'], 'external')
            with self.assertRaisesRegex(packs.PackNotInstalled, r"pack 'lim.autodesign', kind autodesign"):
                packs.verify('lim.autodesign')

    def test_checks_before_installing(self):
        root = self.root()
        bad = self.work / 'src' / 'autodesign' / 'du'
        shutil.copytree(self.made / 'autodesign' / 'du', bad)

        def manifest(change):
            m = json.loads((bad / 'pack.json').read_text())
            change(m)
            m['files_sha256'] = packs.file_manifest(bad)
            (bad / 'pack.json').write_text(json.dumps(m))
        with self.installed(root):
            manifest(lambda m: m.update(requires=[{'id': 'du', 'version': '>=9'}]))
            with self.assertRaisesRegex(ValueError, 'requires du >=9, installed is 1'):
                packs.install(bad, to=root)
            manifest(lambda m: m.update(requires=[{'id': 'du'}], api={'autodesign': '>=99'}))
            with self.assertRaisesRegex(ValueError, 'failed checks'):
                packs.install(bad, to=root)
            manifest(lambda m: m.update(api={}, provides={}))
            with self.assertRaisesRegex(ValueError, 'invalid pack.json: provides.recipes must be a list'):
                packs.install(bad, to=root)
            (bad / 'hooks').mkdir()
            (bad / 'hooks' / '__init__.py').write_text('')
            manifest(lambda m: m.update(provides=dict(json.loads((self.made / 'autodesign/du/pack.json').read_text())['provides'], hooks='hooks')))
            with self.assertRaisesRegex(ValueError, 'carries Python code'):
                packs.install(bad, to=root)
            self.assertFalse((root / 'autodesign').exists())
            self.assertEqual(packs.install(bad, to=root, trust_code=True)['hooks'], ['hooks/__init__.py'])

    def test_a_zip_with_a_structure_pack_and_its_autodesign_pack(self):
        both = self.work / 'both.zip'
        packkit.build_zip([self.bare / 'schematic' / 'du', self.made / 'autodesign' / 'du'], both)
        # with the automatic design: both
        root = self.work / 'with'
        root.mkdir()
        with self.installed(root):
            out = packs.install(both, to=root)
            self.assertEqual(sorted(r['id'] for r in out['packs']), ['du', 'du.autodesign'])
            self.assertEqual((packs.verify('du.autodesign')['status'], recipes.structures()), ('ok', [('du', 'autotracking')]))
        # without it: the structure pack only, the other is left to its tool
        root = self.work / 'without'
        root.mkdir()
        env = dict(os.environ, **self.env(root))
        out = subprocess.run([sys.executable, '-c', CLI, 'autodesign,delivery', 'pack', 'install', str(both), '--to', str(root)],
                             cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        self.assertEqual((out.returncode, json.loads(out.stdout)['id']), (0, 'du'), out.stderr[-800:])
        self.assertEqual(sorted(p.name for p in root.iterdir()), ['schematic'])
        out = subprocess.run([sys.executable, '-c', CLI, 'autodesign,delivery', 'pack', 'install', str(self.made / 'autodesign' / 'du'),
                              '--to', str(root)], cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        self.assertEqual((out.returncode, json.loads(out.stdout)['status']), (0, 'external'), out.stderr[-800:])

    def test_a_bad_pack_does_not_change_the_list(self):
        root = self.root('du', 'lim', 'guo')
        (root / 'autodesign' / 'du' / 'pack.json').write_text('not json')
        m = json.loads((root / 'autodesign' / 'lim' / 'pack.json').read_text())
        (root / 'autodesign' / 'lim' / 'pack.json').write_text(json.dumps(dict(m, provides={}, requires=[{'id': 'lim', 'version': '>=9'}])))
        good = self.root('guo', name='good')
        seen = []
        for gone in (None, 'autodesign,delivery'):               # with the automatic design, and without its code
            rows = {}
            for name, where in (('bad', root), ('good', good)):
                env = dict(os.environ, **self.env(where))
                out = (self.launch(where, 'pack', 'list') if gone is None else
                       subprocess.run([sys.executable, '-c', CLI, gone, 'pack', 'list'], cwd=str(ROOT), stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, text=True, env=env))
                self.assertEqual(out.returncode, 0, (gone, out.stderr[-500:]))
                rows[name] = json.loads(out.stdout)
                self.assertEqual((rows[name]['status'], rows[name]['errors']), ('ok', []), gone)
            listed = {p['id']: p['status'] for p in rows['bad']['packs'] if p['kind'] == 'autodesign'}
            self.assertEqual(listed, {'lim.autodesign': 'external', 'guo.autodesign': 'external'})
            self.assertEqual(len(rows['bad']['warnings']), 1)                     # the unreadable one: a warning
            seen.append(rows['bad'])
        self.assertEqual(seen[0], seen[1])                       # the list does not depend on which parts are installed
        # the automatic design's own list says what is wrong with its packs
        out = self.launch(root, 'pack', 'list', script='run_autodesign.py')
        mine = json.loads(out.stdout)
        states = {p['id']: (p['status'], p['errors']) for p in mine['packs'] if p['kind'] == 'autodesign'}
        self.assertEqual((out.returncode, mine['status'], states['guo.autodesign']), (1, 'error', ('ok', [])))
        self.assertEqual(states['lim.autodesign'][0], 'error')
        self.assertIn('provides.recipes must be a list', ' '.join(states['lim.autodesign'][1]))
        self.assertTrue(all('status' in p and 'message' not in p for p in mine['packs'] if p['kind'] == 'autodesign'))
        out = self.launch(good, 'pack', 'list', script='run_autodesign.py')
        self.assertEqual((out.returncode, json.loads(out.stdout)['status']), (0, 'ok'))
        # the other pack commands are the same command
        a, b = self.launch(root, 'pack', 'verify', 'guo.autodesign'), self.launch(root, 'pack', 'verify', 'guo.autodesign', script='run_autodesign.py')
        self.assertEqual((a.returncode, a.stdout), (0, b.stdout))
        self.assertEqual(json.loads(a.stdout)['status'], 'ok')

    def test_a_supplement_of_an_autodesign_pack(self):
        """Private data beside the shared pack (docs/OVERLAY.md): merged when it is well formed; a broken one is a
        warning of the list, which the automatic design's own list shows as a problem of the pack."""
        root = self.root('du', 'lim')
        extra = root / 'autodesign' / 'du'
        doc = json.loads((extra / 'recipes' / 'autotracking.json').read_text())
        with self.installed(root):
            shared = recipes.recipe('du', 'autotracking')
        # a supplement folder of its own root, as the private overlay has it
        mine = self.work / 'mine' / 'autodesign' / 'du'
        (mine / 'recipes').mkdir(parents=True)
        doc['recipe']['osc_power']['note'] = 'fit on the site\'s own results'
        (mine / 'recipes' / 'autotracking.json').write_text(json.dumps(doc))
        supplement = {'schema': 'vco.pack.supplement.v1', 'id': 'du.autodesign', 'version': '1.0.0', 'provides': {}}
        (mine / 'supplement.json').write_text(json.dumps(dict(supplement, files_sha256=packs.file_manifest(mine))))
        both = {'VCO_PACKS_PATH': os.pathsep.join([str(root), str(self.work / 'mine')]), 'VCO_PACKS_BUNDLED': '0'}

        def lists():
            a = subprocess.run([sys.executable, str(ROOT / 'run.py'), 'pack', 'list'], cwd=str(self.work), stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True, env=dict(os.environ, **both))
            b = subprocess.run([sys.executable, str(ROOT / 'run_autodesign.py'), 'pack', 'list'], cwd=str(self.work),
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=dict(os.environ, **both))
            return (a.returncode, json.loads(a.stdout)), (b.returncode, json.loads(b.stdout))
        with mock.patch.dict(os.environ, both):
            packs.reload()
            merged = recipes.recipe('du', 'autotracking')
            self.assertEqual(merged['osc_power']['note'], 'fit on the site\'s own results')
            self.assertEqual({k: v for k, v in merged.items() if k != 'osc_power'}, {k: v for k, v in shared.items() if k != 'osc_power'})
            self.assertEqual(packs.verify('du.autodesign')['checks']['supplements'], True)
            self.assertEqual(len(packs.get('du.autodesign').provenance()['supplements']), 1)
        packs.reload()
        (ds, studio), (ad, mine_list) = lists()
        self.assertEqual((ds, studio['status'], ad, mine_list['status']), (0, 'ok', 0, 'ok'))
        for broken, reason in (('not json', 'unreadable supplement.json'),
                               (json.dumps(dict(supplement, id='du')), 'supplement.json must have schema vco.pack.supplement.v1 and id du.autodesign'),
                               (None, 'a pack supplement carries data only')):
            if broken is None:
                (mine / 'supplement.json').write_text(json.dumps(supplement))
                (mine / 'code.py').write_text('')
            else:
                (mine / 'supplement.json').write_text(broken)
            (ds, studio), (ad, mine_list) = lists()
            # Design Studio's list: a warning, the status and the exit code do not change
            self.assertEqual((ds, studio['status'], studio['errors']), (0, 'ok', []), reason)
            self.assertEqual([w['warning'].split(': ')[0] for w in studio['warnings']], ['autodesign supplement not merged'])
            self.assertIn(reason, studio['warnings'][0]['warning'])
            # the automatic design's list: the pack is used without its private data, which is a problem to see
            row = next(p for p in mine_list['packs'] if p['id'] == 'du.autodesign')
            self.assertEqual((ad, mine_list['status'], row['status']), (1, 'error', 'error'), reason)
            self.assertIn(reason, ' '.join(row['errors']))
            self.assertEqual(next(p for p in mine_list['packs'] if p['id'] == 'lim.autodesign')['status'], 'ok')
        # beside a structure pack a broken supplement stays an error
        (mine / 'code.py').unlink()
        (mine / 'supplement.json').write_text(json.dumps(supplement))
        other = self.work / 'mine' / 'schematic' / 'du'
        other.mkdir(parents=True)
        (other / 'supplement.json').write_text('not json')
        (ds, studio), _ = lists()
        self.assertEqual((ds, studio['status']), (1, 'error'))
        self.assertIn('unreadable supplement.json', studio['errors'][0]['error'])

    def test_strategy_code_of_an_autodesign_pack(self):
        root = self.root('hegazi')
        pack = root / 'autodesign' / 'hegazi'
        (pack / 'hooks').mkdir()
        (pack / 'hooks' / '__init__.py').write_text(
            'from vco_studio.autodesign import strategies as X\n'
            'class Mine(type(X.get("harmonic_2f", "aux_per_code"))):\n    name = "aux_mine"\n'
            'X.register("harmonic_2f", Mine())\n')
        doc = json.loads((pack / 'recipes' / 'tail.json').read_text())
        doc['recipe']['strategies']['harmonic_2f'] = 'aux_mine'
        (pack / 'recipes' / 'tail.json').write_text(json.dumps(doc))
        m = json.loads((pack / 'pack.json').read_text())
        m['provides']['hooks'] = 'hooks'
        m['files_sha256'] = packs.file_manifest(pack)
        (pack / 'pack.json').write_text(json.dumps(m))
        self.addCleanup(strategies._REG['harmonic_2f'].pop, 'aux_mine', None)
        with self.installed(root):
            r = recipes.recipe('hegazi', 'tail')
            self.assertEqual((r['strategies']['harmonic_2f'], r['two_f']['step']), ({'name': 'aux_mine', 'source': 'pack'}, 'aux_per_code'))
            self.assertEqual(recipes.recipe('hegazi', 'top')['strategies']['harmonic_2f']['name'], 'aux_per_code')
            self.assertEqual(packs.verify('hegazi.autodesign')['status'], 'ok')
            self.assertTrue(packs.get('hegazi.autodesign').has_code())

    def test_coefficients_cards_and_provenance_of_an_autodesign_pack(self):
        root = self.root('lim', 'du')
        pack = root / 'autodesign' / 'du'
        (pack / 'coefficients.json').write_text(json.dumps({'*': {'family': {'tail_exp': {'width': 0.9, 'array': 0.5}},
                                                                  'lim/inverse_f': {'tail_exp': 'not mine'}},
                                                            'demo_a': {'du/autotracking': {'scan_hb': 1.5}}}))
        (pack / 'knowledge' / 'cards').mkdir(parents=True)
        card = dict(next(iter(knowledge.load_cards().values())), id='vco-card-test-du-recipe')
        card.pop('_file', None)
        (pack / 'knowledge' / 'cards' / 'mine.json').write_text(json.dumps([card]))
        m = json.loads((pack / 'pack.json').read_text())
        m['provides'].update(coefficients='coefficients.json', knowledge={'cards': 'knowledge/cards/*.json'})
        m['files_sha256'] = packs.file_manifest(pack)
        (pack / 'pack.json').write_text(json.dumps(m))
        self.assertEqual(coefficients.table('tail_exp'), {'*': {'lim': {'width': 1.0, 'array': 0.55}}})     # lim.autodesign
        self.assertEqual(packs.coefficient_table('tail_exp'), {})                # the kernel's table: structure packs only
        with self.installed(old_packs.install(self.work / 'old')):               # packs 1.0.0: the number was theirs
            self.assertEqual(coefficients.table('tail_exp'), {'*': {'lim': {'width': 1.0, 'array': 0.55}}})
            self.assertEqual(coefficients.table('tail_exp'), packs.coefficient_table('tail_exp'))
        with self.installed(root):
            self.assertEqual(coefficients.table('tail_exp'), {'*': {'lim': {'width': 1.0, 'array': 0.55}, 'du': {'width': 0.9, 'array': 0.5}}})
            self.assertEqual(coefficients.table('scan_hb'), {})                                      # a number of one technology
            self.assertEqual(dict(coefficients.CoefficientTable('tail_exp', pdk='*'))['du'], {'width': 0.9, 'array': 0.5})
            self.assertFalse(packs.verify('du.autodesign')['checks']['coefficients'])
            self.assertEqual(knowledge.load_cards()['vco-card-test-du-recipe']['_file'], 'pack:du.autodesign/knowledge/cards/mine.json')
            record = recipes.record_provenance({'cell': {}}, 'du')
            self.assertEqual([(p['id'], p['kind']) for p in record['packs']], [('du', 'schematic'), ('du.autodesign', 'autodesign')])
            self.assertEqual([p['id'] for p in recipes.record_provenance({}, 'hegazi')['packs']], ['hegazi'])
        self.assertNotIn('vco-card-test-du-recipe', knowledge.load_cards())


class StudioPackWindow(Roots):
    """The pack window of the Studio calls packs.install / verify / remove: on an autodesign pack they act, and what the
    window says matches what happened."""

    def window(self):
        said = []
        stub = types.SimpleNamespace(top=mock.MagicMock(), _show=said.append, refresh=lambda *a, **k: None, selected=lambda: None)
        for name in ('install', 'remove', 'verify', 'export'):
            setattr(stub, name, types.MethodType(getattr(ui_packs.PackDialog, name), stub))
        return stub, said

    def test_install_verify_export_remove_say_what_happened(self):
        root = self.work / 'root'
        shutil.copytree(self.bare / 'schematic', root / 'schematic')
        window, said = self.window()
        with self.installed(root), mock.patch.object(ui_packs, 'messagebox') as box:
            box.askyesno.return_value = True
            out = window.install(str(self.made / 'autodesign' / 'du'))
            self.assertEqual((out['status'], said[-1].split(' → ')[0]), ('installed', 'Installed du.autodesign 1.0.0'))
            self.assertTrue((root / 'autodesign' / 'du' / 'pack.json').is_file())
            listed, _ = ui_packs.rows()
            self.assertEqual([(r['kind'], r['family'], r['code']) for r in listed if r['id'] == 'du.autodesign'], [('autodesign', 'du', 'no')])
            out = window.verify('du.autodesign')
            self.assertEqual(out['status'], 'ok')
            self.assertTrue(said[-1].startswith('du.autodesign: ok\nchecks: '))
            self.assertNotIn('not by DS', said[-1])
            out = window.export('du.autodesign', str(self.work / 'out.zip'))
            self.assertEqual((out['status'], said[-1]), ('exported', 'Exported du.autodesign to %s' % (self.work / 'out.zip')))
            window.remove('du')                                   # asks: another pack requires it; here the answer is yes
            self.assertIn('du is required by du.autodesign', box.askyesno.call_args_list[-1][0][1])
            window.install(str(self.bare / 'schematic' / 'du'))
            out = window.remove('du.autodesign')
            self.assertEqual((out['status'], said[-1]), ('removed', 'Removed du.autodesign (%s).' % (root / 'autodesign' / 'du')))
            self.assertFalse((root / 'autodesign' / 'du').exists())
            box.showerror.assert_not_called()


class ParameterNames(unittest.TestCase):
    def test_template_parameters_then_the_optional_scales(self):
        names = catalog.parameter_names('du', 'autotracking')
        template = list(catalog.get_variant('du', 'autotracking')['defaults']['parameters'])
        self.assertEqual(names[:len(template)], template)
        self.assertEqual(names[len(template):], list(catalog.OPTIONAL_SCALES))
        self.assertEqual(len(set(names)), len(names))
        self.assertIn('kdg_scale', catalog.parameter_names('lim'))

    def test_every_optional_scale_the_generator_reads_is_listed(self):
        source = (ROOT / 'vco_studio' / 'kernel' / 'generator.py').read_text(encoding='utf-8')
        read = set(re.findall(r"""par\.get\(\s*['"]([A-Za-z0-9_]+_scale)['"]""", source))
        self.assertTrue(read)
        self.assertEqual(read - set(catalog.OPTIONAL_SCALES), set(), 'add the name to catalog.OPTIONAL_SCALES')
        self.assertEqual(set(catalog.OPTIONAL_SCALES) - read, set(), 'a name the generator no longer reads')


if __name__ == '__main__':
    unittest.main()
