"""cds.lib comments: '#' / '--' start a comment only at the start of a line or as a stand-alone word outside quotes,
so ./#models, lib#1, --models, a--b and quoted text stay arguments (the rule of the magnetic model tool's reader;
its sample set). Checked on every DS cds.lib reader: native.cds_libraries, worklib.cds_entries and the INCLUDE
walk of worklib.mapping_fingerprint. Also: the non-snapping hierarchy.section_hash trap is gone."""
import fixture_env  # noqa: F401

from pathlib import Path
import tempfile
import unittest

from vco_studio import hierarchy, interface_v1, native, worklib
from vco_studio.common import strip_cds_comment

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
        self.expect = {'H1': '#models', 'H2': 'lib#1', 'H3': '#models', 'D1': '--models', 'D2': 'a--b',
                       'HashInc': 'hinc', 'DashInc': 'dinc', 'T1': 't1', 'T2': 't2', 'T3': 't3',
                       'Q1': 'q # 1', 'Q2': 'q -- 2', 'T4': 't4'}

    def test_strip(self):
        self.assertEqual(strip_cds_comment('DEFINE A ./#models'), 'DEFINE A ./#models')
        self.assertEqual(strip_cds_comment('DEFINE A "./x # y" # z'), 'DEFINE A "./x # y" ')
        self.assertEqual(strip_cds_comment('# all'), '')
        self.assertEqual(strip_cds_comment('-- all'), '')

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


class SectionHashTrap(unittest.TestCase):
    def test_only_the_grid_snapping_interface_hash_exists(self):
        self.assertFalse(hasattr(hierarchy, 'section_hash'))
        self.assertFalse(hasattr(hierarchy, 'canonical'))
        # interface_v1.section_hash snaps coordinates to the interface grid
        self.assertEqual(interface_v1.section_hash({'x': 1.0001}), interface_v1.section_hash({'x': 1.0}))


if __name__ == '__main__':
    unittest.main()
