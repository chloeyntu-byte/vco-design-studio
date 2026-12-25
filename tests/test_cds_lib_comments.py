"""cds.lib comments under the vendored vco-shared ``cdslib`` rules (measured on Virtuoso IC 6.1.8): a word starting
with '#' is a comment once the statement has its arguments and a path where one is expected (./#models,
DEFINE L #models, INCLUDE #x.cds); '#' / '--' inside a word (lib#1, a--b) and inside double quotes are text; a word
starting with '--' always starts a comment (DEFINE L --models defines nothing); single quotes are ordinary
characters. Checked on every DS cds.lib reader: native.cds_libraries, worklib.cds_entries and the INCLUDE walk of
worklib.mapping_fingerprint (sample set of the magnetic model tool's reader). Also: the non-snapping
hierarchy.section_hash trap is gone."""
import fixture_env  # noqa: F401

from pathlib import Path
import tempfile
import unittest
from unittest import mock

from vco_studio.kernel import hierarchy, interface_v1, native, worklib
from vco_studio.kernel.vendored import cdslib

LINES = ['DEFINE H1 ./#models', 'DEFINE H2 ./lib#1', 'DEFINE H3 #models', 'DEFINE D1 --models',
         'DEFINE D2 ./a--b', 'INCLUDE #extra.cds', 'INCLUDE --extra.cds',
         "DEFINE T1 ./t1 # owner's note", "DEFINE T2 ./t2 -- owner's note", 'DEFINE T3 ./t3\t#tab note',
         'DEFINE Q1 "./q # 1"', "DEFINE Q2 './q -- 2' # note", 'DEFINE T4 ./t4 #',
         '#whole line comment', '-- whole line comment', '   # indented comment', '#DEFINE X ./x', '']


class CdsComments(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        d = self.d = Path(folder.name).resolve()
        for name in ('#models', 'lib#1', '--models', 'a--b', 't1', 't2', 't3', 't4', 'q # 1', 'q -- 2', 'hinc', 'dinc'):
            (d / name).mkdir()
        (d / '#extra.cds').write_text('DEFINE HashInc ./hinc\n')
        (d / '--extra.cds').write_text('DEFINE DashInc ./dinc\n')
        self.cds = d / 'cds.lib'
        self.cds.write_text('\n'.join(LINES))
        (d / "'." / 'q').mkdir(parents=True)   # Q2: single quotes are literal and '--' starts a comment: ./'./q
        self.expect = {'H1': '#models', 'H2': 'lib#1', 'H3': '#models', 'D2': 'a--b',
                       'HashInc': 'hinc', 'T1': 't1', 'T2': 't2', 'T3': 't3',
                       'Q1': 'q # 1', 'Q2': "'./q", 'T4': 't4'}

    def test_words(self):
        self.assertEqual(cdslib.split_cadence('DEFINE A ./#models'), ['DEFINE', 'A', './#models'])
        self.assertEqual(cdslib.split_cadence('DEFINE A "./x # y" # z'), ['DEFINE', 'A', './x # y'])
        self.assertEqual(cdslib.split_cadence('DEFINE A --models'), ['DEFINE', 'A'])
        self.assertEqual(cdslib.split_cadence('# all'), [])
        self.assertEqual(cdslib.split_cadence('-- all'), [])

    def test_native_reader(self):
        self.assertEqual(native.cds_libraries(self.cds), {k: str(self.d / v) for k, v in self.expect.items()})

    def test_worklib_reader(self):
        entries = {e['name']: e for e in worklib.cds_entries(self.cds)}
        self.assertEqual({k: e['path'] for k, e in entries.items()}, {k: str(self.d / v) for k, v in self.expect.items()})
        self.assertTrue(all(e['exists'] for e in entries.values()))

    def test_fingerprint_follows_hash_named_include(self):
        before = worklib.mapping_fingerprint(self.cds)
        (self.d / '#extra.cds').write_text('DEFINE HashInc ./hinc\nDEFINE More ./t1\n')
        self.assertNotEqual(worklib.mapping_fingerprint(self.cds), before)


class UnreadableMappingFiles(unittest.TestCase):
    """An INCLUDEd file that exists but cannot be read is a skipped note (its libraries are not offered); only an
    unreadable top-level cds.lib is an error with DS's message. Simulated (the tests may run as root)."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        d = self.d = Path(folder.name).resolve()
        for name in ('mine', 'theirs'):
            (d / name).mkdir()
        (d / 'locked.lib').write_text('DEFINE Theirs ./theirs\n')
        self.cds = d / 'cds.lib'
        self.cds.write_text('INCLUDE locked.lib\nDEFINE Mine ./mine\n')

    def _locked(self, *names):
        real_open, real_read = open, Path.read_text

        def fake_open(path, *args, **kwargs):
            if Path(path).name in names:
                raise PermissionError(13, 'Permission denied', str(path))
            return real_open(path, *args, **kwargs)

        def fake_read(path, *args, **kwargs):
            if path.name in names:
                raise PermissionError(13, 'Permission denied', str(path))
            return real_read(path, *args, **kwargs)
        return mock.patch.multiple('builtins', open=fake_open), mock.patch.object(Path, 'read_text', fake_read)

    def test_unreadable_include_is_skipped(self):
        a, b = self._locked('locked.lib')
        with a, b:
            self.assertEqual(native.cds_libraries(self.cds), {'Mine': str(self.d / 'mine')})
            names = [e['name'] for e in worklib.cds_entries(self.cds) if e.get('name')]
            self.assertEqual(names, ['Mine'])
            self.assertEqual(worklib.skipped(self.cds), [str(self.d / 'locked.lib')])

    def test_unreadable_top_level_is_an_error(self):
        a, b = self._locked('cds.lib')
        with a, b:
            with self.assertRaisesRegex(ValueError, 'cannot read .*Permission denied'):
                native.cds_libraries(self.cds)
            with self.assertRaisesRegex(ValueError, 'cannot read .*Permission denied'):
                worklib.cds_entries(self.cds)


class SectionHashTrap(unittest.TestCase):
    def test_only_the_grid_snapping_interface_hash_exists(self):
        self.assertFalse(hasattr(hierarchy, 'section_hash'))
        self.assertFalse(hasattr(hierarchy, 'canonical'))
        # interface_v1.section_hash snaps coordinates to the interface grid
        self.assertEqual(interface_v1.section_hash({'x': 1.0001}), interface_v1.section_hash({'x': 1.0}))


if __name__ == '__main__':
    unittest.main()
