"""How a register gets its code (track / offset / split): kept by the window, stated by the design identity."""
import fixture_env  # noqa: F401 - test bindings, no user site
from fixture_env import needs_packs
import copy
import json
import os
from pathlib import Path
import shutil
import tempfile
import tkinter as tk
import unittest

from vco_studio import cli
from vco_studio.kernel import catalog
from vco_studio.kernel.cliutil import InvalidRequest
from vco_studio.kernel.common import read_json
from vco_studio.kernel.generator import RULES, generate, resolve_project, set_codes
from vco_studio.kernel.identities import matches_physical

FOLLOW = {'track': 'main', 'offset': 2, 'split': True}


def structures():
    return [(f['id'], v['id']) for f in catalog.list_studio_families() for v in f['variants']]


def project(family, variant, **aux):
    p = catalog.default_project(family, variant, binding='demo_a')
    if aux:
        p['registers']['aux'].update(aux)
    return p


def files(folder):
    """{file: bytes} of a generated design; the manifest without the place it was written to."""
    out = {f.name: f.read_bytes() for f in Path(folder).iterdir() if f.name != 'manifest.json'}
    out['manifest.json'] = {k: v for k, v in read_json(Path(folder) / 'manifest.json').items() if k != 'output_dir'}
    return out


class Folder(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix='register-rules-'))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.count = 0

    def generate(self, p):
        self.count += 1
        out = self.dir / ('g%d' % self.count)
        return out, generate(copy.deepcopy(p), out)


@unittest.skipUnless(os.environ.get('DISPLAY'), 'Requires actual X11 display')
class Window(Folder):
    def setUp(self):
        super().setUp()
        from vco_studio.studio.ui import StudioApp
        self.root = tk.Tk()
        self.app = StudioApp(self.root, runtime=self.dir / 'runtime')
        self.addCleanup(self.app.close)

    def again(self, folder):
        self.app.apply_project(read_json(folder / 'project.json'))
        self.app.array_panel.refresh()
        return self.generate(self.app.collect_project())[0]

    def check(self, p):
        folder, _ = self.generate(p)
        before, after = files(folder), files(self.again(folder))
        self.assertEqual(before['manifest.json']['physical_identity'], after['manifest.json']['physical_identity'])
        self.assertEqual({k for k in {**before, **after} if before.get(k) != after.get(k)}, set())

    def test_open_and_generate_changes_nothing(self):
        for family, variant in structures():
            with self.subTest(structure='%s/%s' % (family, variant)):
                p = project(family, variant)
                self.check(p)
                self.check({k: v for k, v in p.items() if k != RULES})

    def test_a_project_keeps_its_words_and_its_order(self):
        from unittest import mock
        from vco_studio.kernel import bank_device
        p = project('class_b', 'nmos')
        p = dict(reversed(list(p.items())), parameters=dict(reversed(list(p['parameters'].items()))),
                 schema='vco.project.v1', switch_device='old_switch')
        with mock.patch.object(bank_device, '_site_aliases', return_value={'old_switch': 'nmos'}):
            folder = self.generate(p)[0]
            self.assertEqual(files(folder), files(self.again(folder)))


if __name__ == '__main__':
    unittest.main()
