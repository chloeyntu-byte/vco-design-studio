"""Design recipes of the automatic design (vco_studio/autodesign/recipes.py): the recipe of the autodesign packs is the
one the structure packs carried before (version 1.0.0, tests/old_packs.py), those older packs still read the same, a
structure without a recipe answers with the missing pack; named recipes; the checks of `pack verify`."""
import fixture_env  # noqa: F401 - test bindings, no user site
from fixture_env import needs_packs
import copy
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import old_packs
from vco_studio.autodesign import recipes, strategies
from vco_studio.kernel import catalog, packs
from vco_studio.kernel.common import ROOT
from vco_studio.kernel.exttools import ToolMissing

sys.path.insert(0, str(ROOT / 'tools'))
import split_recipes  # noqa: E402

STRUCTURES = [(f['id'], v['id']) for f in catalog.list_studio_families() for v in f['variants']]
FAMILIES = sorted({family for family, _ in STRUCTURES})
NAMINGS = ('v1', 'v2')
BEFORE = old_packs.recipes()          # what catalog.recipe() returned for the structure packs 1.0.0


def text(value):
    """Every item and the order of the keys."""
    return json.dumps(value)


def plain(value):
    """``value`` without its notes and the measured sample of a structure: the packs published since (1.1.1) state neither."""
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items() if not k.endswith('note') and k not in ('reference_sample', 'provenance')}
    return [plain(v) for v in value] if isinstance(value, list) else value


class Installed:
    """Context: the packs under ``root`` come first; ``bundled=False`` leaves the repository's packs out."""

    def __init__(self, root, bundled=True):
        self.env = {'VCO_PACKS_PATH': str(root), 'VCO_PACKS_BUNDLED': '1' if bundled else '0'}

    def __enter__(self):
        self.patch = mock.patch.dict(os.environ, self.env)
        self.patch.start()
        packs.reload()
        return self

    def __exit__(self, *exc):
        self.patch.stop()
        packs.reload()


class Base(unittest.TestCase):
    def setUp(self):
        packs.reload()
        self.tmp = Path(tempfile.mkdtemp(prefix='vco-recipes-test-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(packs.reload)

    def copy(self, *families):
        """A root with copies of the bundled autodesign packs of ``families``, to change; it shadows the bundled ones."""
        for family in families:
            shutil.copytree(packs.BUNDLED / 'autodesign' / family, self.tmp / 'autodesign' / family)
        return self.tmp

    def edit(self, family, name, change):
        path = self.tmp / 'autodesign' / family / name
        data = json.loads(path.read_text(encoding='utf-8'))
        change(data)
        path.write_text(json.dumps(data), encoding='utf-8')

    def structures_only(self):
        """A root with the bundled structure packs and no autodesign pack."""
        shutil.copytree(packs.BUNDLED / 'schematic', self.tmp / 'bare' / 'schematic')
        return self.tmp / 'bare'


class References(Base):
    """A recipe refers to the structure pack's facts; what it names must exist there."""

    def problems(self, family, variant, change):
        self.copy(family)
        self.edit(family, 'recipes/%s.json' % variant, lambda d: change(d['recipe']))
        with Installed(self.tmp):
            return ' | '.join(recipes.check(family, variant)), packs.verify(packs.pack_id(family, 'autodesign'))

    def test_every_shipped_recipe_is_consistent(self):
        for family, variant in STRUCTURES:
            self.assertEqual(recipes.check(family, variant), [], (family, variant))

    def test_strategy_against_the_circuit(self):
        found, _ = self.problems('class_b', 'nmos', lambda r: r.update(
            strategies=dict(r['strategies'], harmonic_2f='aux_per_code'), two_f={'step': 'aux_per_code'}))
        self.assertIn('aux_per_code needs an aux register', found)

if __name__ == '__main__':
    unittest.main()
