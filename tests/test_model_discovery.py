"""Model discovery for a new PDK: a package with many hspice files and dated model folders, whose Spectre entry
file only includes sectioned decks; the user's model choice remembered per PDK."""
import fixture_env  # noqa: F401 - test bindings, no user site
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vco_studio.kernel import pdkreg, worklib


def package(root, hspice=400, older=('2024_06_01', '2025_03_15'), newest='2025_12_10'):
    """<root>/acme40 (technology library) + <root>/models/{hspice,<dates>/spectre,<dates>/hspice}."""
    tech = root / 'acme40'
    (tech / 'nch' / 'symbol').mkdir(parents=True)
    (tech / 'tech.db').write_text('x')
    models = root / 'models'
    for i in range(hspice):
        d = models / 'hspice' / ('set%02d' % (i // 40))
        d.mkdir(parents=True, exist_ok=True)
        (d / ('a%03d_mos.lib' % i)).write_text('section tt\nendsection tt\n')
    for date in (*older, newest):
        spectre = models / date / 'spectre'
        spectre.mkdir(parents=True)
        (spectre / 'acme40_mos.scs').write_text('library acme\nsection tt\nmodel nch bsim4\nendsection tt\n'
                                                'section ff\nendsection ff\nsection ss\nendsection ss\n')
        (spectre / 'acme40_res.scs').write_text('section res_tt\nendsection res_tt\n'
                                                'section res_ff\nendsection res_ff\n')
        (spectre / 'toplevel.scs').write_text(
            '// entry file\n'
            'include "acme40_mos.scs" section=tt\n'
            '// include "acme40_mos.scs" section=ff\n'
            'include "acme40_res.scs" section=res_tt\n'
            'include "missing_file.scs" section=tt\n')
        (models / date / 'hspice').mkdir()
        for i in range(30):
            (models / date / 'hspice' / ('h%02d.lib' % i)).write_text('section tt\nendsection tt\n')
    return tech, models / newest / 'spectre' / 'toplevel.scs'


class WrapperSections(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.t = Path(tmp.name)
        pdkreg.reset_cache()
        self.addCleanup(pdkreg.reset_cache)

    def test_entry_file_offers_the_sections_it_includes(self):
        _, top = package(self.t, hspice=0)
        self.assertEqual(pdkreg.model_sections(top), {'tt', 'res_tt'})
        decks = {Path(f).name: s for f, s in pdkreg.wrapper_includes(top)}
        self.assertEqual(decks, {'acme40_mos.scs': 'tt', 'acme40_res.scs': 'res_tt'})   # commented / missing out
        self.assertEqual(pdkreg.wrapper_includes(top.with_name('acme40_mos.scs')), [])

    def test_entry_file_binds_each_deck_with_its_nominal_section(self):
        _, top = package(self.t, hspice=0)
        includes = worklib.model_includes_for(top)
        self.assertEqual([(Path(x['path']).name, x['section']) for x in includes],
                         [('acme40_mos.scs', 'tt'), ('acme40_res.scs', 'res_tt')])
        self.assertEqual(worklib.model_include(top), includes[0])
        self.assertEqual(Path(includes[0]['path']).parent, top.parent)

    def test_nominal_section_names(self):
        self.assertEqual(pdkreg.nominal_section({'ff', 'TT', 'ss'}), 'TT')
        self.assertEqual(pdkreg.nominal_section({'ff_lib', 'tt_lib'}), 'tt_lib')
        self.assertEqual(pdkreg.nominal_section({'fast', 'typical', 'slow'}), 'typical')
        self.assertEqual(pdkreg.nominal_section({'mos_nom', 'mos_fast'}), 'mos_nom')
        self.assertIsNone(pdkreg.nominal_section({'ff', 'ss'}))


class Discovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.t = Path(tmp.name)
        pdkreg.reset_cache()
        self.addCleanup(pdkreg.reset_cache)

    def test_users_tree_finds_the_newest_spectre_entry_file(self):
        tech, top = package(self.t)
        found = worklib.model_candidates(tech, limit=1)
        self.assertEqual(found, [str(top.resolve())])
        many = worklib.model_candidates(tech)
        self.assertEqual(many[0], str(top.resolve()))
        self.assertFalse(any('/hspice/' in x for x in many[:3]))

    def test_many_files_before_the_spectre_folder_do_not_hide_it(self):
        # more than 300 model files sort before models/spectre: the entry file is still found first
        tech = self.t / 'acme40'
        tech.mkdir()
        for i in range(450):
            d = self.t / 'models' / 'hspice' / ('v%02d' % (i // 50))
            d.mkdir(parents=True, exist_ok=True)
            (d / ('m%03d.lib' % i)).write_text('section tt\nendsection tt\n')
        spectre = self.t / 'models' / 'spectre'
        spectre.mkdir()
        (spectre / 'deck.scs').write_text('section tt\nendsection tt\nsection ff\nendsection ff\n')
        (spectre / 'toplevel.scs').write_text('include "deck.scs" section=tt\n')
        self.assertEqual(worklib.model_candidates(tech, limit=1), [str((spectre / 'toplevel.scs').resolve())])
        self.assertEqual(worklib.model_includes_for(spectre / 'toplevel.scs'),
                         [{'path': str((spectre / 'deck.scs').resolve()), 'section': 'tt'}])

    def test_hspice_only_files_are_last_resort(self):
        tech = self.t / 'acme40'
        tech.mkdir()
        d = self.t / 'models' / 'hspice'
        d.mkdir(parents=True)
        (d / 'acme.lib').write_text('section tt\nendsection tt\n')
        self.assertEqual(worklib.model_candidates(tech), [str((d / 'acme.lib').resolve())])

    def test_version_folders(self):
        self.assertGreater(worklib._version_of(['2025_12_10']), worklib._version_of(['20250315']))
        self.assertGreater(worklib._version_of(['v1.10']), worklib._version_of(['v1.9']))
        self.assertGreater(worklib._version_of(['20240101']), worklib._version_of(['v9.9']))
        self.assertEqual(worklib._version_of(['spectre', 'models']), ())

    def test_seed_binding_uses_the_entry_files_decks(self):
        tech, top = package(self.t, hspice=50)
        (self.t / 'cds.lib').write_text('DEFINE acme40 acme40\n')
        with mock.patch.object(pdkreg, 'USER_DIR', self.t / 'userbind'):
            b = worklib._static_binding(self.t / 'cds.lib', 'acme40')
        self.assertEqual([(Path(x['path']).name, x['section']) for x in b['model_includes']],
                         [('acme40_mos.scs', 'tt'), ('acme40_res.scs', 'res_tt')])
        self.assertTrue(all(Path(x['path']).parent == top.parent.resolve() for x in b['model_includes']))


class RememberedChoice(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.t = Path(tmp.name)
        patcher = mock.patch.object(pdkreg, 'USER_DIR', self.t / 'user' / 'bindings')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.deck = self.t / 'deck.scs'
        self.deck.write_text('section tt\nendsection tt\n')

    def binding(self, includes=()):
        return {'pdk': {'id': 'acme40'}, 'model_includes': list(includes), 'roles': {}}

    def test_choice_is_reused_until_the_file_is_unreadable(self):
        includes = [worklib.model_include(self.deck)]
        self.assertTrue(worklib.remember_models(self.binding(), includes))
        stored = json.loads((self.t / 'user' / 'model-choices.json').read_text())
        self.assertIn('acme40', stored['pdks'])
        missing = self.binding([{'path': str(self.t / 'gone.scs'), 'section': 'tt'}])
        self.assertTrue(worklib.missing_models(missing))
        restored = worklib.restore_models(missing)
        self.assertEqual(restored['model_includes'], includes)
        self.assertFalse(worklib.missing_models(restored))
        good = self.binding(includes)
        self.assertIs(worklib.restore_models(good), good)
        self.deck.unlink()
        self.assertIsNone(worklib.remembered_models('acme40'))
        self.assertIs(worklib.restore_models(missing), missing)

    def test_leaked_program_model_is_replaced_by_the_choice(self):
        includes = [worklib.model_include(self.deck)]
        worklib.remember_models('acme40', includes)
        leaked = self.binding([{'path': '@repo/examples/placeholder.scs'}])
        self.assertEqual(worklib.repair_models(leaked)['model_includes'], includes)


if __name__ == '__main__':
    unittest.main()
