"""Design recipes of the automatic design (vco_studio/autodesign/recipes.py): the recipe of the autodesign packs is the
one the structure packs carried before (version 1.0.0, tests/old_packs.py), those older packs still read the same, a
structure without a recipe answers with the missing pack; named recipes; the checks of `pack verify`."""
import fixture_env  # noqa: F401 - test bindings, no user site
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


class Bundled(Base):
    """The packs of the repository: structure packs without a recipe, and their autodesign packs."""

    def test_the_recipe_is_the_one_the_structure_packs_carried(self):
        self.assertEqual({(f, v) for f, v, _ in BEFORE}, set(STRUCTURES))
        for family, variant in STRUCTURES:
            self.assertNotIn('design_recipe', catalog.get_variant(family, variant))
            self.assertEqual(recipes.source(family, variant)[1], recipes.FROM_PACK)
            self.assertEqual(recipes.profiles(family, variant), [recipes.DEFAULT])
            for naming in NAMINGS:
                with self.subTest(structure=family + '/' + variant, naming=naming):
                    self.assertEqual(text(recipes.recipe(family, variant, naming=naming)), BEFORE[family, variant, naming])
        self.assertEqual(recipes.structures(), STRUCTURES)
        self.assertEqual(text(recipes.recipe('hegazi')), BEFORE['hegazi', 'tail', 'v1'])        # the first variant
        self.assertEqual((packs.errors(), packs.listing()['status']), ([], 'ok'))

    def test_the_packs_are_what_the_tool_writes_from_the_older_structure_packs(self):
        """The move itself: every bundled autodesign pack is byte for byte the output of tools/split_recipes.py on the
        structure packs 1.0.0, and every bundled topology file is the older one without its design_recipe section."""
        old = old_packs.install(self.tmp / 'old')
        with Installed(old, bundled=False):
            for family in FAMILIES:
                split_recipes.build(family, self.tmp / 'made', requires='>=1.1.0,<2')
            for family, variant in STRUCTURES:
                path = packs.get(family).file_for(variant, 'topology')
                document = json.loads(path.read_text(encoding='utf-8'))
                rest, recipe = split_recipes.split(document)
                self.assertEqual(text(recipe), text(document['design_recipe']))
                self.assertEqual(split_recipes.dump(document), path.read_text(encoding='utf-8'))     # the files' own form
                self.assertEqual(split_recipes.dump(rest),
                                 (packs.BUNDLED / 'schematic' / family / 'topologies' / (variant + '.json')).read_text(encoding='utf-8'))
                self.assertEqual(split_recipes.split(rest), (rest, None))
        for family in FAMILIES:
            made, shipped = self.tmp / 'made' / 'autodesign' / family, packs.BUNDLED / 'autodesign' / family
            names = sorted(p.relative_to(made).as_posix() for p in made.rglob('*') if p.is_file())
            self.assertEqual(names, sorted(p.relative_to(shipped).as_posix() for p in shipped.rglob('*') if p.is_file()), family)
            for name in names:
                self.assertEqual((made / name).read_bytes(), (shipped / name).read_bytes(), (family, name))
            out = packs.verify(packs.pack_id(family, 'autodesign'))
            self.assertEqual((out['status'], out['errors']), ('ok', []), family)
            self.assertEqual(out['checks'], {'schema': True, 'files_sha256': True, 'api': True, 'requires': True,
                                             'selftest': 'not_declared', 'recipes': True, 'coefficients': True}, family)

    def test_what_a_pack_holds(self):
        lim = packs.get('lim.autodesign').manifest
        self.assertEqual((lim['schema'], lim['id'], lim['kind'], lim['family'], lim['license'], lim['version']),
                         ('vco.pack.v2', 'lim.autodesign', 'autodesign', 'lim', 'MIT', '1.0.0'))
        self.assertEqual(lim['requires'], [{'id': 'lim', 'version': '>=1.1.0,<2'}])
        self.assertEqual(lim['provides'], {'recipes': [{'variant': 'inverse_f', 'recipe': 'recipes/inverse_f.json'}],
                                           'coefficients': 'coefficients.json'})
        self.assertEqual(packs.get('lim.autodesign').coefficients(), {'*': {'family': {'tail_exp': {'width': 1.0, 'array': 0.55}}}})
        self.assertEqual((packs.get('lim').version, 'coefficients' in packs.get('lim').provides), ('1.1.0', False))
        doc = json.loads(packs.get('lim.autodesign').path('recipes/inverse_f.json').read_text())
        self.assertEqual((doc['schema'], doc['family'], doc['variant']), (recipes.RECIPE_SCHEMA, 'lim', 'inverse_f'))
        # a coefficient of the structure carried by the recipe says where its value comes from
        self.assertTrue(doc['recipe']['osc_power']['note'] and doc['recipe']['hb']['note'])
        # the strategy part of tail_r is the recipe's, the attach point stays a circuit fact
        doc = json.loads(packs.get('class_b.autodesign').path('recipes/nmos.json').read_text())
        self.assertEqual(doc['recipe']['tail_r'], {'auto_stage': False})
        self.assertIn('n', catalog.electrical('class_b', 'nmos')['tail_r'])
        self.assertFalse(packs.get('class_b.autodesign').path('coefficients.json').exists())
        readme = packs.get('du.autodesign').path('README.md').read_text()
        self.assertIn('lookup-table fragments, known limits and measured evidence stay in', readme)
        self.assertIsNone(split_recipes.build('lim', self.tmp))        # a structure pack without a recipe: nothing to write
        self.assertFalse((self.tmp / 'autodesign').exists())

    def test_an_override_of_the_run_applies(self):
        for key, use in ((('hegazi', 'tail'), ['harmonic_2f=none']),
                         (('murphy', 'nmos'), ['candidates=none', 'bias=current_source']),
                         (('du', 'autotracking'), ['harmonic_2f={"name": "ratio", "knobs": ["k_scale"]}'])):
            base = recipes.recipe(*key)
            strategies.activate(*key, strategies.parse_use(use))
            self.addCleanup(strategies.activate, *key, None)
            changed = recipes.recipe(*key)
            self.assertNotEqual(changed['strategies'], base['strategies'], key)
            self.assertEqual(changed['cm_modes'], base['cm_modes'])
        self.assertEqual(recipes.recipe('hegazi', 'tail')['strategies']['harmonic_2f'], {'name': 'none', 'source': 'override'})
        self.assertEqual(recipes.recipe('hegazi', 'tail')['two_f'], {'step': 'none'})
        self.assertEqual((recipes.recipe('murphy', 'nmos')['base_candidates'], recipes.recipe('murphy', 'nmos')['power_knob']),
                         ([], {'param': 'vdc', 'sign': 1}))
        self.assertEqual(recipes.recipe('du', 'autotracking')['two_f']['knobs'], ['k_scale'])

    def test_a_copy_is_returned(self):
        recipes.recipe('guo', 'wideband')['two_f']['vars'].clear()
        recipes.source('guo', 'wideband')[0]['two_f'].clear()
        self.assertEqual(sorted(recipes.recipe('guo', 'wideband')['two_f']['vars']), ['CH', 'KH1H2', 'LH1', 'LH2'])

    def test_no_recipe_names_the_missing_pack(self):
        with Installed(self.structures_only(), bundled=False):
            with self.assertRaises(recipes.RecipeMissing) as caught:
                recipes.recipe('du', 'autotracking')
            self.assertIsInstance(caught.exception, (packs.PackNotInstalled, ToolMissing, ValueError))
            self.assertEqual((caught.exception.pack_id, caught.exception.kind), ('du.autodesign', 'autodesign'))
            self.assertIn('automatic-design pack du.autodesign', str(caught.exception))
            self.assertFalse(recipes.available('du', 'autotracking'))
            self.assertEqual(recipes.structures(), [])
            with self.assertRaises(recipes.RecipeMissing):
                recipes.profiles('du')
            with self.assertRaises(recipes.RecipeMissing):
                recipes.require('du')
            # the circuit facts do not need it
            self.assertEqual(catalog.electrical('du', 'autotracking')['power_knob'], {'param': 'core_width_scale', 'sign': 1})
        recipes.require('du')
        with self.assertRaises(packs.PackNotInstalled) as caught:
            recipes.recipe('no_such_family')
        self.assertNotIsInstance(caught.exception, recipes.RecipeMissing)      # the structure itself is absent

    def test_a_named_recipe(self):
        self.copy('hegazi')
        base = json.loads((self.tmp / 'autodesign/hegazi/recipes/tail.json').read_text())
        base['recipe'].update(strategies=dict(base['recipe']['strategies'], harmonic_2f='none'), two_f={'step': 'none'})
        (self.tmp / 'autodesign/hegazi/recipes/tail.no2f.json').write_text(json.dumps(base))
        self.edit('hegazi', 'pack.json', lambda m: m['provides']['recipes'][0].update(profiles={'no2f': 'recipes/tail.no2f.json'}))
        with Installed(self.tmp):
            self.assertEqual(recipes.profiles('hegazi', 'tail'), ['default', 'no2f'])
            self.assertEqual(recipes.profiles('hegazi', 'top'), ['default'])
            default = recipes.recipe('hegazi', 'tail')
            self.assertEqual(text(recipes.recipe('hegazi', 'tail', 'default')), text(default))
            named = recipes.recipe('hegazi', 'tail', 'no2f')
            self.assertEqual((default['two_f']['step'], named['two_f']['step']), ('aux_per_code', 'none'))
            self.assertEqual(named['power_knob'], default['power_knob'])
            with self.assertRaisesRegex(ValueError, 'unknown recipe profile'):
                recipes.recipe('hegazi', 'tail', 'nope')
            with self.assertRaisesRegex(ValueError, 'unknown recipe profile'):
                recipes.recipe('hegazi', 'top', 'no2f')
            # files_sha256 no longer lists what the folder holds: verify says so, and checks the named recipe too
            out = packs.verify('hegazi.autodesign')
            self.assertEqual({k for k, ok in out['checks'].items() if not ok}, {'files_sha256'})

    def test_a_variant_the_pack_does_not_cover(self):
        self.copy('hegazi')
        self.edit('hegazi', 'pack.json', lambda m: m['provides']['recipes'].pop())
        with Installed(self.tmp):
            self.assertTrue(recipes.available('hegazi', 'tail'))
            with self.assertRaisesRegex(recipes.RecipeMissing, 'hegazi.autodesign has no recipe for the variant'):
                recipes.recipe('hegazi', 'voltage')
            self.assertEqual(recipes.structures(), [s for s in STRUCTURES if s != ('hegazi', 'voltage')])

    def test_a_pack_that_cannot_be_used_says_why(self):
        self.copy('du', 'lim', 'guo')
        self.edit('du', 'pack.json', lambda m: m.update(requires=[{'id': 'du', 'version': '>=9.0'}]))
        self.edit('lim', 'pack.json', lambda m: m['provides'].update(recipes={'inverse_f': 'recipes/inverse_f.json'}))
        self.edit('guo', 'recipes/wideband.json', lambda d: d.update(variant='narrow'))
        with Installed(self.tmp):
            with self.assertRaisesRegex(ValueError, r'du.autodesign is not usable: requires du >=9.0, installed is 1'):
                recipes.recipe('du', 'autotracking')
            with self.assertRaisesRegex(ValueError, 'lim.autodesign is not usable: provides.recipes must be a list'):
                recipes.recipe('lim', 'inverse_f')
            with self.assertRaisesRegex(ValueError, 'is the recipe of guo/narrow'):
                recipes.recipe('guo', 'wideband')
            self.assertEqual(recipes.structures(), [s for s in STRUCTURES if s[0] not in ('du', 'lim', 'guo')])
            out = packs.verify('du.autodesign')
            self.assertEqual((out['status'], out['checks']['requires'], 'recipes' in out['checks']), ('failed', False, False))
            # Design Studio lists them and is not stopped by them
            self.assertEqual(packs.listing()['status'], 'ok')
            self.assertEqual(catalog.electrical('du', 'autotracking')['output_dc'], 'half_vdd')

    def test_manifest_rules(self):
        good = packs.get('murphy.autodesign').manifest
        folder = packs.get('murphy.autodesign').dir
        self.assertEqual(recipes.validate_manifest(good, folder), [])

        def errors(**change):
            bad = copy.deepcopy(good)
            for key, value in change.items():
                if key in bad['provides'] or key in ('variants',):
                    bad['provides'][key] = value
                else:
                    bad[key] = value
            return ' | '.join(recipes.validate_manifest(bad, folder))
        self.assertIn('requires must name the structure pack murphy', errors(requires=[]))
        self.assertIn("id 'murphy' must be 'murphy.autodesign'", errors(id='murphy'))                # the shared rules
        self.assertIn('is not an autodesign pack', ' '.join(recipes.validate_manifest(packs.get('murphy').manifest)))
        self.assertIn('listed twice', errors(recipes=good['provides']['recipes'] * 2))
        self.assertIn('recipe file recipes/x.json (default) missing', errors(recipes=[{'variant': 'nmos', 'recipe': 'recipes/x.json'}]))
        self.assertIn("'default' is the recipe itself",
                      errors(recipes=[{'variant': 'nmos', 'recipe': 'recipes/nmos.json', 'profiles': {'default': 'recipes/nmos.json'}}]))
        self.assertIn('provides.variants belongs to the structure pack', errors(variants=[]))
        self.assertIn('license', errors(license=None))                                   # the shared rules (v2)


class OlderStructurePacks(Base):
    """Structure packs written before the pack kind (1.0.0): the recipe is the design_recipe section of the topology
    file, and everything reads as it did."""

    def setUp(self):
        super().setUp()
        self.old = old_packs.install(self.tmp / 'old')

    def test_they_are_the_packs_that_shipped(self):
        with Installed(self.old, bundled=False):
            for p in packs.installed():
                self.assertEqual((p.version, packs.check_files(p.dir, p.manifest)), ('1.0.0', []), p.id)
                out = packs.verify(p.id)                    # the selftest values of then, not recorded again
                self.assertEqual((out['status'], out['checks']['recipes'], out['checks']['selftest']), ('ok', True, 'ok'), p.id)

    def test_the_recipe_reads_as_before(self):
        with Installed(self.old, bundled=False):
            for family, variant in STRUCTURES:
                self.assertEqual(recipes.source(family, variant)[1], recipes.FROM_STRUCTURE)
                self.assertEqual(recipes.profiles(family, variant), [recipes.DEFAULT])
                for naming in NAMINGS:
                    with self.subTest(structure=family + '/' + variant, naming=naming):
                        self.assertEqual(text(recipes.recipe(family, variant, naming=naming)), BEFORE[family, variant, naming])
                        self.assertEqual(text(catalog.recipe(family, variant, naming)), BEFORE[family, variant, naming])
            self.assertEqual(recipes.structures(), STRUCTURES)
            with self.assertRaisesRegex(ValueError, 'unknown recipe profile'):      # the pack's own section: default only
                recipes.recipe('hegazi', 'tail', 'no2f')
            # the run's override on an older pack, through both readers
            for key, use in ((('hegazi', 'tail'), ['harmonic_2f=none']), (('murphy', 'nmos'), ['candidates=none', 'bias=current_source'])):
                strategies.activate(*key, strategies.parse_use(use))
                self.addCleanup(strategies.activate, *key, None)
                for naming in NAMINGS:
                    self.assertEqual(text(recipes.recipe(*key, naming=naming)), text(catalog.recipe(*key, naming)), key)

    def test_beside_the_new_autodesign_packs_they_keep_their_own_recipe(self):
        """The bundled autodesign packs ask for the structure packs 1.1.0: an installation that still has 1.0.0 goes on
        with the recipes those carry."""
        shutil.copytree(packs.BUNDLED / 'autodesign', self.old / 'autodesign')
        with Installed(self.old, bundled=False):
            self.assertEqual(recipes.problems(packs.get('du.autodesign')), ['requires du >=1.1.0,<2, installed is 1.0.0'])
            for family, variant in STRUCTURES:
                self.assertEqual(recipes.source(family, variant)[1], recipes.FROM_STRUCTURE)
                self.assertEqual(text(recipes.recipe(family, variant)), BEFORE[family, variant, 'v1'])
            self.assertEqual(packs.verify('du.autodesign')['checks']['requires'], False)
            self.assertEqual(packs.listing()['status'], 'ok')

    def test_an_autodesign_pack_made_for_them_takes_over(self):
        with Installed(self.old, bundled=False):
            for family in FAMILIES:
                split_recipes.build(family, self.old)                       # requires >= 1.0.0
            with self.assertRaises(FileExistsError):
                split_recipes.build('lim', self.old)
            packs.reload()
            for family, variant in STRUCTURES:
                self.assertEqual(recipes.source(family, variant)[1], recipes.FROM_PACK)
                for naming in NAMINGS:
                    self.assertEqual(text(recipes.recipe(family, variant, naming=naming)), BEFORE[family, variant, naming])

    def test_facts_kept_in_the_recipe_section_read_the_same(self):
        """A pack older than the ``electrical`` section: power knob, CM modes ... are fields of design_recipe."""
        with Installed(self.old, bundled=False):
            for family, variant in STRUCTURES:
                old = copy.deepcopy(catalog.get_variant(family, variant))
                facts = old.pop('electrical')
                tail = dict(facts.pop('tail_r', None) or {}, **(old['design_recipe'].get('tail_r') or {}))
                old['design_recipe'].update(facts, **({'tail_r': tail} if tail else {}))
                with mock.patch.object(catalog, 'get_variant', side_effect=lambda *a: copy.deepcopy(old)):
                    for naming in NAMINGS:
                        self.assertEqual(recipes.recipe(family, variant, naming=naming),
                                         json.loads(BEFORE[family, variant, naming]), (family, variant))
            # the tool moves such facts to the circuit when it takes the recipe out
            old = copy.deepcopy(catalog.get_variant('guo', 'wideband'))
            old.pop('performance_lookup')
            facts = old.pop('electrical')
            old['design_recipe'].update(facts)
            rest, recipe = split_recipes.split(old)
            self.assertEqual((rest['electrical'], set(recipe) & set(catalog.ELECTRICAL_KEYS)), (facts, set()))
            file = self.tmp / 'wideband.json'
            file.write_text(split_recipes.dump(old), encoding='utf-8')
            self.assertTrue(split_recipes.strip(file))
            self.assertFalse(split_recipes.strip(file))
            self.assertEqual(json.loads(file.read_text()), rest)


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

    def test_a_knob_the_structure_does_not_have(self):
        found, out = self.problems('du', 'autotracking', lambda r: r['two_f'].update(knobs=['fixed_cap_scale', 'no_such_scale']))
        self.assertEqual(found, 'two_f.knobs: no_such_scale is not a parameter of the structure')
        self.assertEqual((out['status'], out['checks']['recipes']), ('failed', False))
        self.assertEqual(out['errors'], ['sha256 mismatch recipes/autotracking.json', 'autotracking: ' + found])    # the edited file

    def test_network_variables_and_mode_nodes(self):
        def change(r):
            r['two_f']['vars'].update(CX=['c', 1e-14, 1e-12], LH1=['q', 1, 2], CH=['c', 4e-12, 3e-14])
            r['two_f']['follow']['LH9'] = ['RSLH1']
            r['two_f']['mode_nodes'] = ['OUTP', 'OUTN']
        found, _ = self.problems('guo', 'wideband', change)
        for part in ('no instance CX with a parameter c', 'no instance LH1 with a parameter q', 'CH needs [parameter, low, high]',
                     'two_f.follow: the structure has no instance LH9', 'mode_nodes OUTP, OUTN is not the design CM mode'):
            self.assertIn(part, found)

    def test_strategy_against_the_circuit(self):
        found, _ = self.problems('class_b', 'nmos', lambda r: r.update(
            strategies=dict(r['strategies'], harmonic_2f='aux_per_code'), two_f={'step': 'aux_per_code'}))
        self.assertIn('aux_per_code needs an aux register', found)

    def test_tail_stage_without_an_attach_point_and_other_refusals(self):
        self.copy('hegazi', 'guo', 'murphy')
        self.edit('hegazi', 'recipes/tail.json', lambda d: d['recipe'].update(tail_r={'auto_stage': True}))
        self.edit('guo', 'recipes/wideband.json', lambda d: d['recipe'].update(base_candidates=[{'drain_L_scale': 2.0}]))
        self.edit('murphy', 'recipes/nmos.json', lambda d: d['recipe']['strategies'].update(bias='current_source'))
        (self.tmp / 'autodesign/murphy/coefficients.json').write_text(json.dumps({'demo_a': {'family': {'pvt_shrink': 0.3}}, '_notes': 'x'}))
        self.edit('murphy', 'pack.json', lambda m: m['provides'].update(coefficients='coefficients.json'))
        with Installed(self.tmp):
            self.assertIn('no attach point for a tail array', ' '.join(recipes.check('hegazi', 'tail')))
            self.assertIn('invalid base candidate', ' '.join(recipes.check('guo', 'wideband')))
            self.assertIn('strategies.bias current_source contradicts power_knob.param core_width_scale',
                          ' '.join(recipes.check('murphy', 'nmos')))
            out = packs.verify('murphy.autodesign')
            self.assertEqual((out['checks']['recipes'], out['checks']['coefficients']), (False, False))
            self.assertIn('coefficients[demo_a]: numbers of one technology belong to the technology', ' '.join(out['errors']))


if __name__ == '__main__':
    unittest.main()
