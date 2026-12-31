"""The library after an export: pins checked on disk (libcheck.py), changed pins named, unused cells moved aside."""
import fixture_env  # noqa: F401 - test bindings, no user site
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vco_studio.kernel import cellguard, libcheck, native, symcheck
from test_symbol_consistency import GOOD

STALE = GOOD.replace('ITERM\tTOP\tschematic\tICT\tP\tOUT\n', '')


class LibraryCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.lib = self.root / 'WORK'
        for cell in ('TOP', 'TOP_CT', 'TOP_TR_N', 'MINE'):
            for view in ('schematic', 'symbol'):
                (self.lib / cell / view).mkdir(parents=True)
                (self.lib / cell / view / 'sch.oa').write_text(cell)
        self.target = {'workspace': str(self.root), 'library': 'WORK', 'library_path': str(self.lib), 'cell': 'TOP'}


class PinCheckTests(LibraryCase):
    def check(self, *texts, **options):
        """Run libcheck with each Virtuoso run answered by the next readback; returns (result, SKILL bodies)."""
        answers, bodies = list(texts), []

        def run(_workspace, body, folder, *_, **__):
            bodies.append(body)
            name = Path(folder).name
            (Path(folder).parent / (name + '-pins.tsv')).write_text(answers.pop(0))
            (Path(folder).parent / (name + '-users.tsv')).write_text('')

        with mock.patch.object(native, 'run_skill', run), mock.patch.object(native, '_private_mapping'):
            return libcheck.check(self.target, self.root / 'run', **options), bodies

    def record(self, cells=('TOP', 'TOP_CT')):
        cellguard.record_generation(self.lib, 'TOP', list(cells))

    def test_a_cell_nobody_generated_is_not_read(self):
        result, bodies = self.check(GOOD)
        self.assertEqual((result['status'], bodies), ('not_generated', []))

    def test_a_dropped_connection_is_named_and_restored(self):
        self.record()
        result, bodies = self.check(STALE, GOOD, repair=True)
        self.assertEqual((result['status'], result['repaired']), ('repaired', ['TOP/schematic']))
        self.assertIn('ICT', result['found'][0])
        self.assertIn('P', result['found'][0])
        self.assertNotIn('schCheck', bodies[0])
        self.assertIn('dbOpenCellViewByType("WORK" "TOP" "schematic" "schematic" "a")', bodies[1])
        self.assertIn('schCheck(cv)', bodies[1])
        text = '\n'.join(line for _, line in libcheck.lines(result))
        self.assertIn('Connections restored in TOP/schematic', text)

    def test_report_only_and_still_wrong_after_a_repair(self):
        self.record()
        result, bodies = self.check(STALE)
        self.assertEqual((result['status'], len(bodies)), ('mismatch', 1))
        result, _ = self.check(STALE, STALE, repair=True)
        self.assertEqual((result['status'], bool(result['problems'])), ('mismatch', True))

    def test_a_schematic_open_for_edit_is_reported_not_forced(self):
        self.record()
        (self.lib / 'TOP' / 'schematic' / 'sch.oa.cdslck').write_text('')
        result, bodies = self.check(STALE, repair=True)
        self.assertEqual((result['status'], len(bodies)), ('mismatch', 1))
        self.assertTrue(result['locked'])
        self.assertTrue((self.lib / 'TOP' / 'schematic' / 'sch.oa.cdslck').exists())
        self.assertTrue(any('open in Virtuoso' in line for _, line in libcheck.lines(result)))

    def test_matching_library(self):
        self.record()
        result, _ = self.check(GOOD, repair=True)
        self.assertEqual((result['status'], result['problems']), ('ok', []))


class AfterExportTests(LibraryCase):
    def test_changed_pins_of_shared_cells(self):
        def graph(*ports):
            return {'name': 'top', 'ports': [{'name': 'OUT'}],
                    'subcircuits': [{'name': 'gm_p', 'ports': [{'name': p} for p in ports]}]}
        mapping = {'top': 'TOP', 'gm_p': 'TOP_GM_P'}
        self.assertEqual(symcheck.pin_changes(graph('D', 'G', 'VDD'), graph('D', 'G', 'SP', 'VDD'), mapping),
                         {'TOP_GM_P': {'added': ['SP'], 'removed': []}})
        self.assertEqual(symcheck.pin_changes(graph('D'), graph('D'), mapping), {})

    def clear(self, receipt, users=None, **target):
        with mock.patch.object(cellguard, 'referenced', return_value=users or {}):
            native._clear_unused(receipt, self.lib, dict(self.target, **target), self.root / 'out')
        return receipt

    def test_unused_cells_move_to_the_run_folder(self):
        cellguard.record_generation(self.lib, 'TOP', ['TOP', 'TOP_CT', 'TOP_TR_N'])
        receipt = self.clear({'orphan_cells': ['TOP_TR_N']})
        self.assertEqual((receipt['orphan_cells'], receipt['unused_cells']['moved']), ([], ['TOP_TR_N']))
        self.assertFalse((self.lib / 'TOP_TR_N').exists())
        self.assertTrue((self.root / 'out' / 'unused-cells' / 'TOP_TR_N' / 'schematic' / 'sch.oa').is_file())
        self.assertTrue((self.lib / 'MINE' / 'schematic').is_dir())
        self.assertNotIn('TOP_TR_N', cellguard.generated_cells(self.lib, 'TOP'))

    def test_open_or_used_cells_stay_and_are_named(self):
        cellguard.record_generation(self.lib, 'TOP', ['TOP', 'TOP_TR_N'])
        lock = self.lib / 'TOP_TR_N' / 'schematic' / 'sch.oa.cdslck'
        lock.write_text('')
        receipt = self.clear({'orphan_cells': ['TOP_TR_N']})
        self.assertEqual(receipt['orphan_cells'], ['TOP_TR_N'])
        self.assertIn('open in Virtuoso', receipt['warnings'][0])
        self.assertTrue(lock.exists())

    def test_the_switch_leaves_everything(self):
        receipt = self.clear({'orphan_cells': ['TOP_TR_N']}, keep_unused=True)
        self.assertEqual(receipt, {'orphan_cells': ['TOP_TR_N']})
        self.assertTrue((self.lib / 'TOP_TR_N').is_dir())

    def test_refresh_script_names_what_it_could_not_reload(self):
        path = self.root / 'refresh.il'
        symcheck.refresh_script('WORK', {'TOP': ['schematic']}, path, self.lib)
        text = path.read_text()
        self.assertIn('NOT reloaded, open for edit', text)
        self.assertEqual(text.count('('), text.count(')') + text.count('(close') - text.count('(close'))


if __name__ == '__main__':
    unittest.main()
