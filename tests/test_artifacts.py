"""artifacts.json of `launch to-layout` and `launch native export` (kernel/artifacts.py; that of netlist-post: test_postpack.py)."""
import fixture_env  # noqa: F401 - test bindings, no user site
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from vco_studio.kernel import catalog, generator
from vco_studio import cli
from vco_studio.kernel import native, receiptio
from vco_studio.kernel.common import read_json, write_json
from vco_studio.kernel.vendored import artifacts


class Design(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.design = self.root / 'design'
        generator.generate(catalog.default_project('class_b', 'cmos', 'demo_a'), self.design)


class ToLayout(Design):
    def run_command(self, target, design=None):
        return cli.dispatch(cli.build_parser().parse_args(
            ['to-layout', '--design', str(design or self.design), '--profile-out', str(target), '--no-launch']))

    def test_the_profile_and_the_design_it_was_made_from(self):
        out, code = self.run_command(self.root / 'run' / 'profile.json')
        self.assertEqual(code, 0)
        path = self.root / 'run' / 'artifacts.json'
        self.assertEqual(out['artifacts'], str(path))
        self.assertEqual(artifacts.verify(path), [])
        doc, manifest = read_json(path), read_json(self.design / 'manifest.json')
        self.assertEqual((doc['command'], doc['state'], doc['design']['structure']), ('to-layout', 'done', 'class_b/cmos'))
        self.assertEqual(doc['design']['design_id'], manifest['physical_identity'])
        row, = doc['artifacts']
        self.assertEqual((row['kind'], row['path']), ('run_profile', 'profile.json'))
        self.assertEqual(row['facts']['packaged']['sha256'], artifacts.file_hash(self.root / 'run' / 'packaged.json')[7:])
        # the hash of the design does not depend on where the folder is
        moved = self.root / 'moved'
        shutil.copytree(self.design, moved)
        self.run_command(self.root / 'second' / 'profile.json', moved)
        second, = read_json(self.root / 'second' / 'artifacts.json')['artifacts']
        self.assertEqual([s['hash'] for s in second['from']], [s['hash'] for s in row['from']])

    def test_the_list_of_another_run_is_left_alone(self):
        path = self.root / 'run' / 'artifacts.json'
        write_json(path, {'command': 'flow'})
        out, code = self.run_command(self.root / 'run' / 'profile.json')
        self.assertEqual((code, out['artifacts']), (0, None))
        self.assertTrue(any('another run (flow)' in w for w in out['warnings']))
        self.assertEqual(read_json(path), {'command': 'flow'})
        out, _ = self.run_command(self.root / 'run' / 'p2.json')
        self.assertEqual(Path(out['artifacts']).name, 'p2.artifacts.json')


class NativeExport(Design):
    """The command with a stand-in for the export itself."""
    def export(self, status, output, *more):
        def exported(generated, target, folder, execute, **kw):
            folder = Path(folder)
            cdl = folder / 'active-cdl' / 'TOP_ACTIVE.cdl'
            cdl.parent.mkdir()
            cdl.write_text('.SUBCKT TOP_ACTIVE\n.ENDS\n')
            write_json(folder / 'active-cells.json', {'schema': 'ds.active_cells.v1', 'lib': 'LIB', 'top': 'TOP_ACTIVE',
                                                      'cdl': str(cdl), 'modules': [{'cell': 'TOP_ACTIVE', 'cdl': str(cdl)}]})
            receipt = {'schema': 'vco.native.v2', 'status': status, 'target': target, 'configs': {'config_post': 'schematic_nport'},
                       'active_cells': str(folder / 'active-cells.json'), 'design': {'family': 'class_b', 'variant': 'cmos'}}
            if execute:
                receiptio.dump(folder / 'native-receipt.json', receipt)
            return receipt
        with mock.patch.object(native, 'export_generated', side_effect=exported), mock.patch('builtins.print'):
            native.main(['export', str(self.design), '--library', 'LIB', '--cell', 'TOP', '--workspace', str(self.root),
                         '--output', str(self.root / output), *more])
        return self.root / output / 'artifacts.json'

    def test_receipt_and_active_cells(self):
        path = self.export('verified', 'a', '--execute')
        self.assertEqual(artifacts.verify(path), [])
        receipt, cells = read_json(path)['artifacts']
        self.assertEqual((receipt['kind'], receipt['facts']['lib'], receipt['facts']['cell']), ('native_export', 'LIB', 'TOP'))
        self.assertEqual([s['kind'] for s in receipt['from']], ['design_dir'])
        self.assertEqual((cells['kind'], cells['path'], cells['facts']['index']), ('active_cells', 'active-cdl', 'active-cells.json'))
        self.assertEqual(cells['from'][0]['id'], 'native_export')
        again = read_json(self.export('verified', 'b', '--execute'))['artifacts'][1]
        self.assertEqual(again['hash'], cells['hash'])

    def test_only_a_verified_export_is_listed(self):
        for name, status, more, result in (('p', 'prepared', (), None), ('f', 'failed', ('--execute',), 'failed')):
            with self.subTest(status=status):
                doc = read_json(self.export(status, name, *more))
                self.assertEqual((doc['artifacts'], doc['result']), ([], result))


if __name__ == '__main__':
    unittest.main()
