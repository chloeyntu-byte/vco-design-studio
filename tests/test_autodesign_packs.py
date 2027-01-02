"""Packs of kind ``autodesign`` beside the structure packs: the pack commands on them (kernel packs.HANDLERS), structure
packs that no longer carry a design recipe, the design commands without a recipe, and what does not need one."""
import fixture_env  # noqa: F401 - test bindings, no user site
from fixture_env import needs_packs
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


def without_notes(value):
    """``value`` without its remarks: the packs published since (1.1.1) word them differently."""
    if isinstance(value, dict):
        return {k: without_notes(v) for k, v in value.items() if not k.endswith('note')}
    return [without_notes(v) for v in value] if isinstance(value, list) else value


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
            assert 'design_recipe' not in catalog.get_variant(family, variant) and packs.get(family).version.startswith('1.1.')

    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix='work-', dir=str(self.tmp)))

    @staticmethod
    def shipped(family):
        """The version of the bundled structure pack."""
        return json.loads((packs.BUNDLED / 'schematic' / family / 'pack.json').read_text(encoding='utf-8'))['version']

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

    @staticmethod
    def before_module_switches(files, family):
        """The design files without what the structure packs state since: which parts can be switched (2026-12-29), the Guo
        split; the manifest without the hash of the file that lists them."""
        packaged, manifest = json.loads(files['packaged.json']), json.loads(files['manifest.json'])
        packaged.pop('module_options')
        for row in packaged['modules']:
            row.pop('removable')
        if family == 'guo':
            contacts = (packaged.pop('split').get('contacts') or {})
            packaged['electrical']['pairs'] = [r for r in packaged['electrical']['pairs'] if r['p'] not in contacts]
        manifest['files'].pop('packaged.json')
        return dict(files, **{'packaged.json': packaged, 'manifest.json': manifest})

    def test_the_aux_rule_is_read_from_the_template(self):
        for family, variant in STRUCTURES:
            project = catalog.default_project(family, variant)
            regs = project['registers']
            want = 'aux' in regs and not regs['aux'].get('track') and not recipes.recipe(family, variant).get('aux_tracks')
            self.assertEqual(cmtest.aux_tuned_per_code(project), want, (family, variant))


class ParameterNames(unittest.TestCase):
    def test_every_optional_scale_the_generator_reads_is_listed(self):
        source = (ROOT / 'vco_studio' / 'kernel' / 'generator.py').read_text(encoding='utf-8')
        read = set(re.findall(r"""par\.get\(\s*['"]([A-Za-z0-9_]+_scale)['"]""", source))
        self.assertTrue(read)
        self.assertEqual(read - set(catalog.OPTIONAL_SCALES), set(), 'add the name to catalog.OPTIONAL_SCALES')
        self.assertEqual(set(catalog.OPTIONAL_SCALES) - read, set(), 'a name the generator no longer reads')


if __name__ == '__main__':
    unittest.main()
