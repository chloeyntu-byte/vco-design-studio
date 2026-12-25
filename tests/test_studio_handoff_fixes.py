"""Studio fixes from the end-to-end walk-through: TB Generator discovery, {library} in the site lock, safe cell
replacement with rollback, cells no longer used, combobox wheel, run products under the runtime folder."""
import fixture_env  # noqa: F401
import json
import re
import shutil
import time
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from vco_studio.kernel import cellguard, native, runner, site
from vco_studio.studio import tb_launch
from txn_fixture import run_prologue


def make_tool(folder):
    (folder / 'vco_tbgen').mkdir(parents=True)
    (folder / 'vco_tbgen' / '__main__.py').touch()
    (folder / 'vco-tbgen').touch()
    return folder


class DiscoveryTests(unittest.TestCase):
    def test_versioned_sibling_found_by_content(self):
        with TemporaryDirectory() as tmp:
            parent = Path(tmp)
            studio = parent / 'vco-design-studio-1.3.4'
            studio.mkdir()
            (parent / 'notes').mkdir()
            old = make_tool(parent / 'vco-testbench-generator-1.2.9')
            new = make_tool(parent / 'vco-testbench-generator-1.2.10')
            with mock.patch.object(tb_launch.site, 'tool_path', return_value=None), \
                    mock.patch.dict(os.environ, {'VCO_TBGEN_PATH': ''}):
                self.assertEqual(tb_launch.discover(studio), new.resolve())
                self.assertEqual(tb_launch.scan(parent), new.resolve())
                self.assertNotEqual(tb_launch.discover(studio), old.resolve())

    def test_choice_needs_one_ok_and_is_remembered(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            install = root / 'install'
            tool = make_tool(install / 'vco-testbench-generator-1.2.2')
            studio = root / 'elsewhere' / 'studio'
            studio.mkdir(parents=True)
            # the parent folder of the release is enough (one OK in the folder dialog)
            self.assertEqual(tb_launch.choose(str(install)), tool.resolve())
            self.assertEqual(tb_launch.choose(str(tool)), tool.resolve())
            self.assertIsNone(tb_launch.choose(str(root / 'elsewhere')))
            with mock.patch.dict(os.environ, {'VCO_USER_STATE': str(root / 'state'), 'VCO_TBGEN_PATH': ''}), \
                    mock.patch.object(tb_launch.site, 'tool_path', return_value=None):
                self.assertIsNone(tb_launch.discover(studio))
                tb_launch.remember(tool.resolve())
                self.assertEqual(tb_launch.discover(studio), tool.resolve())


class LibraryLockTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(runner.set_lock_library, None)

    def test_placeholder_in_every_native_call(self):
        lock = ['my-lock', 'run', 'lib:{library}', '--']
        with mock.patch.object(site, 'load', return_value={'sim_lock_command': lock, 'tools': {}}):
            runner.set_lock_library(None)
            self.assertEqual(runner.site_lock(), ['my-lock', 'run', 'lib:', '--'])   # none selected: empty (v1.5)
            runner.set_lock_library('WORK  · editable')                       # combobox text of a library
            self.assertEqual(runner.site_lock()[2], 'lib:WORK')
            from vco_studio.delivery import chain
            from vco_studio.kernel import pdk
            self.assertEqual(pdk.site_lock()[2], 'lib:WORK')                 # CDF probe, discovery
            self.assertEqual(chain._lock()[2], 'lib:WORK')
            self.assertEqual(pdk.site_lock('OTHER')[2], 'lib:OTHER')         # explicit work library wins
            self.assertEqual(runner.resolve_lock(lock, 'TB')[2], 'lib:TB')

    def test_flux_launch_uses_the_project_library(self):
        from vco_studio.kernel import passive_em
        lib = mock.Mock(path='/nonexistent-flux')
        lib.app_design_arg.return_value = True
        cfg = {'sim_lock_command': ['lk', 'lib:{library}', '--'], 'tools': {'flux': {'lock': True}}}
        with mock.patch.object(site, 'load', return_value=cfg), \
                mock.patch.object(passive_em.subprocess, 'Popen') as popen, \
                mock.patch.object(passive_em, 'flux_env', return_value={}):
            out = passive_em.open_flux(lib, '/x.json', {'work_library': {'library': 'FLUXLIB'}})
        self.assertEqual(out['command'][:3], ['lk', 'lib:FLUXLIB', '--'])
        popen.assert_called_once()


class CellGuardTests(unittest.TestCase):
    def library(self, root, cells):
        lib = root / 'WORK'
        for cell in cells:
            (lib / cell / 'schematic').mkdir(parents=True)
            (lib / cell / 'schematic' / 'sch.oa').write_text('old ' + cell)
        return lib

    def test_asks_only_for_written_cells_and_rolls_back(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib = self.library(root, ['TOP', 'TOP_GM', 'TOP_TB', 'TOP_IND_TANK_SNP'])
            asked = []
            guard = cellguard.CellGuard(lib, ['TOP', 'TOP_GM', 'TOP_CT'], root / 'run', True,
                                        confirm=lambda cells: asked.append(cells) or True)
            self.assertEqual(guard.prepare(), ['TOP', 'TOP_GM'])
            self.assertEqual(asked, [['TOP', 'TOP_GM']])                       # not the TB or the SNP cell
            self.assertFalse((lib / 'TOP').exists())
            prologue, record = guard.stage('WORK', 'build')
            run_prologue(prologue, lib)                                        # the run starts: nothing there
            (lib / 'TOP').mkdir()                                              # a half-written build
            (lib / 'TOP_CT').mkdir()
            self.assertEqual(sorted(guard.claim(record)), ['TOP', 'TOP_CT'])
            result = guard.rollback()
            self.assertEqual(sorted(result['removed_partial']), ['TOP', 'TOP_CT'])
            self.assertEqual((lib / 'TOP' / 'schematic' / 'sch.oa').read_text(), 'old TOP')
            self.assertFalse((lib / 'TOP_CT').exists())
            self.assertTrue((lib / 'TOP_TB').is_dir())

    def test_declined_and_refused(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib = self.library(root, ['TOP'])
            with self.assertRaises(cellguard.CellsKept):
                cellguard.CellGuard(lib, ['TOP'], root / 'a', True, confirm=lambda cells: False).prepare()
            with self.assertRaisesRegex(FileExistsError, 'use --overwrite'):
                cellguard.CellGuard(lib, ['TOP'], root / 'b', True).prepare()
            (lib / 'TOP' / 'schematic' / 'sch.oa.cdslck').touch()
            with self.assertRaisesRegex(FileExistsError, 'Close these cells'):
                cellguard.CellGuard(lib, ['TOP'], root / 'c', True, overwrite=True).prepare()
            self.assertTrue((lib / 'TOP').is_dir())
            self.assertEqual(cellguard.CellGuard(root / 'new', ['TOP'], root / 'd', False).prepare(), [])

    def test_export_failure_restores_the_library(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib = self.library(root, ['TOP'])
            asked = []

            def build(_workspace, body, *_args, **_kwargs):
                run_prologue(body, lib)
                (lib / 'TOP').mkdir()
                (lib / 'TOP' / 'partial').touch()
                raise RuntimeError('SKILL error in the build')
            graph = {'instances': [], 'subcircuits': [], 'ports': []}
            with mock.patch.object(native, 'build_script', return_value=('', [], {'TOP': 'TOP'}, str(lib))), \
                    mock.patch.object(native, '_target_library', return_value=(lib, True)), \
                    mock.patch.object(native, 'run_skill', side_effect=build), \
                    mock.patch.object(native, 'load_profile', return_value={}), \
                    mock.patch('vco_studio.kernel.pdkreg.require'):
                with self.assertRaisesRegex(RuntimeError, 'SKILL error'):
                    native.export(graph, {'roles': {}}, {'library': 'WORK', 'cell': 'TOP', 'workspace': str(root)},
                                  root / 'out', execute=True, confirm=lambda cells: asked.append(cells) or True)
            self.assertEqual(asked, [['TOP']])
            self.assertEqual((lib / 'TOP' / 'schematic' / 'sch.oa').read_text(), 'old TOP')
            receipt = json.loads((root / 'out' / 'native-receipt.json').read_text())
            self.assertEqual(receipt['rollback']['restored'], ['TOP'])
            self.assertTrue((root / 'out' / 'failed-cells' / 'TOP' / 'partial').is_file())

    def test_orphans(self):
        with TemporaryDirectory() as tmp:
            scan = Path(tmp) / 'refs.tsv'
            scan.write_text('\n'.join([
                'CELL\tTOP\tschematic,symbol', 'CELL\tTOP_GM\tschematic,symbol',
                'CELL\tTOP_TB\tschematic,config,maestro', 'CELL\tTOP_IND_TANK_SNP\tschematic,symbol',
                'CELL\tTOP_TR_N\tschematic,symbol', 'CELL\tTOP_INV_OLD\tschematic,symbol',
                'CELL\tTOP_REG\tschematic,symbol', 'CELL\tOTHER\tschematic',
                'REF\tTOP\tWORK\tTOP_GM', 'REF\tTOP_TB\tWORK\tTOP', 'REF\tTOP_TB\tWORK\tTOP_REG',
                'REF\tTOP_TR_N\tWORK\tTOP_INV_OLD', 'REF\tTOP_TR_N\tPDK\tnch',
                'REF\tOTHER\tWORK\tTOP_GM']) + '\n')
            previous = ['TOP', 'TOP_GM', 'TOP_IND_TANK_SNP', 'TOP_INV_OLD', 'TOP_TR_N', 'TOP_REG']
            orphans = cellguard.orphan_cells(scan, 'WORK', 'TOP', ['TOP', 'TOP_GM'], previous)
            self.assertEqual(orphans, ['TOP_IND_TANK_SNP', 'TOP_INV_OLD', 'TOP_TR_N'])
            lib = Path(tmp) / 'lib'
            (lib / 'TOP_TR_N').mkdir(parents=True)
            moved = cellguard.remove_cells(lib, ['TOP_TR_N'], Path(tmp) / 'removed')
            self.assertEqual(moved, ['TOP_TR_N'])
            self.assertTrue((Path(tmp) / 'removed' / 'TOP_TR_N').is_dir())
            body = cellguard.reference_scan('WORK', 'TOP', Path(tmp) / 'r.tsv')
            self.assertIn('instHeaders', body)
            self.assertIn('strncmp(c~>name "TOP_" 4)', body)


class CellGuardReviewTests(unittest.TestCase):
    """Review repros: a failed move while replacing several cells, hand-made cells named like the design."""
    def library(self, root, cells):
        return CellGuardTests.library(self, root, cells)

    @staticmethod
    def failing_rename(fail_on):
        real = Path.rename

        def rename(self, target):
            if self.name == fail_on and 'replaced-cells' in str(target):
                raise PermissionError('cannot move ' + self.name)
            return real(self, target)
        return rename

    def test_failed_second_move_restores_the_first(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib = self.library(root, ['TOP', 'TOP_GM'])
            guard = cellguard.CellGuard(lib, ['TOP', 'TOP_GM'], root / 'run', True, overwrite=True)
            with mock.patch.object(Path, 'rename', self.failing_rename('TOP_GM')):
                with self.assertRaises(PermissionError):
                    guard.prepare()
            self.assertEqual((lib / 'TOP' / 'schematic' / 'sch.oa').read_text(), 'old TOP')
            self.assertEqual((lib / 'TOP_GM' / 'schematic' / 'sch.oa').read_text(), 'old TOP_GM')
            self.assertEqual(guard.moved, [])
            # a rollback after the failed prepare touches nothing that was never moved
            self.assertEqual(guard.rollback(), {'removed_partial': [], 'restored': [], 'partial_cells': None})
            self.assertTrue((lib / 'TOP_GM').is_dir())

    def test_export_prepare_failure_is_inside_the_rollback(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib = self.library(root, ['TOP', 'TOP_GM'])
            graph = {'instances': [], 'subcircuits': [], 'ports': []}
            with mock.patch.object(native, 'build_script',
                                   return_value=('', [], {'TOP': 'TOP', 'GM': 'TOP_GM'}, str(lib))), \
                    mock.patch.object(native, '_target_library', return_value=(lib, True)), \
                    mock.patch.object(native, 'run_skill') as build, \
                    mock.patch.object(native, 'load_profile', return_value={}), \
                    mock.patch('vco_studio.kernel.pdkreg.require'), \
                    mock.patch.object(Path, 'rename', self.failing_rename('TOP_GM')):
                with self.assertRaises(PermissionError):
                    native.export(graph, {'roles': {}}, {'library': 'WORK', 'cell': 'TOP', 'workspace': str(root)},
                                  root / 'out', execute=True, confirm=lambda cells: True)
            build.assert_not_called()
            for cell in ('TOP', 'TOP_GM'):
                self.assertEqual((lib / cell / 'schematic' / 'sch.oa').read_text(), 'old ' + cell)
            receipt = json.loads((root / 'out' / 'native-receipt.json').read_text())
            self.assertEqual(receipt['status'], 'failed')
            self.assertEqual(receipt['rollback']['removed_partial'], [])
            self.assertFalse((root / 'out' / 'failed-cells').exists())

    def test_rollback_moves_only_cells_this_transaction_created(self):
        """Review r20 #1: another writer creates a cell of the same name after prepare(); the failed build must not
        move it (nor one that replaced a cell this export wrote)."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib = self.library(root, ['TOP', 'TOP_GM'])
            guard = cellguard.CellGuard(lib, ['TOP', 'TOP_GM', 'TOP_CT', 'TOP_PASSIVE_SNP'], root / 'run', True,
                                        overwrite=True)
            self.assertEqual(guard.prepare(), ['TOP', 'TOP_GM'])
            (lib / 'TOP_GM' / 'schematic').mkdir(parents=True)                # someone else, before the build starts
            (lib / 'TOP_GM' / 'schematic' / 'sch.oa').write_text('theirs')
            prologue, record = guard.stage('WORK', 'build')
            self.assertIn('ddGetObj("WORK" txnCell)', prologue)
            run_prologue(prologue, lib)
            (lib / 'TOP').mkdir()                                              # this build
            (lib / 'TOP_CT').mkdir()
            self.assertEqual(sorted(guard.claim(record)), ['TOP', 'TOP_CT'])
            # a cell this export wrote, deleted and made again by someone else: no longer this transaction's (the
            # inode number may be reused; the change time is new - past the file system's clock tick)
            time.sleep(0.05)
            shutil.rmtree(lib / 'TOP_CT')
            (lib / 'TOP_CT' / 'layout').mkdir(parents=True)
            # a record of another transaction (an earlier export, a stale file) proves nothing
            stale = root / 'run' / 'cell-transaction-old.tsv'
            stale.write_text('TXN\t0000\nCELL\tTOP_PASSIVE_SNP\tabsent\n')
            (lib / 'TOP_PASSIVE_SNP').mkdir()
            self.assertEqual(guard.claim(stale), [])
            result = guard.rollback()
            self.assertEqual(result['removed_partial'], ['TOP'])
            self.assertEqual(result['restored'], ['TOP'])
            self.assertEqual({r['cell']: r['reason'] for r in result['left_alone']},
                             {'TOP_GM': 'not written by this export (it existed when the build started)',
                              'TOP_CT': 'changed since this export wrote it',
                              'TOP_PASSIVE_SNP': 'not written by this export (it existed when the build started)'})
            self.assertEqual((lib / 'TOP_GM' / 'schematic' / 'sch.oa').read_text(), 'theirs')
            self.assertTrue((lib / 'TOP_CT' / 'layout').is_dir())
            self.assertTrue((lib / 'TOP_PASSIVE_SNP').is_dir())
            self.assertEqual((lib / 'TOP' / 'schematic' / 'sch.oa').read_text(), 'old TOP')
            # the replaced TOP_GM stays in the backup (its place is taken) and the log says so
            self.assertEqual(result['not_restored']['cells'], ['TOP_GM'])
            self.assertEqual((root / 'run' / 'replaced-cells' / 'TOP_GM' / 'schematic' / 'sch.oa').read_text(),
                             'old TOP_GM')
            log = Path(result['log']).read_text()
            self.assertIn('TOP_GM left in the library', log)
            self.assertIn('TOP_GM stays in', log)
            receipt = {'rollback': result}
            self.assertEqual(len(native._rollback_warnings(receipt)), 4)

    def test_stage_refuses_a_cell_that_appeared(self):
        guard = cellguard.CellGuard('/x/WORK', ['TOP', 'TOP_PASSIVE_SNP'], '/x/run', True)
        prologue, record = guard.stage('WORK', 'config', refuse=['TOP_PASSIVE_SNP'])
        self.assertEqual(record.name, 'cell-transaction-config.tsv')
        self.assertIn('when(ddGetObj("WORK" "TOP_PASSIVE_SNP") error(', prologue)
        self.assertNotIn('when(ddGetObj("WORK" "TOP") error(', prologue)
        flat = re.sub(r'"(?:[^"\\]|\\.)*"', '""', prologue)
        self.assertEqual(flat.count('('), flat.count(')'))

    def test_auxiliary_cells_are_planned_confirmed_and_rolled_back(self):
        """Review r20 #2: the split / model-view auxiliaries (``_SNP``, ``_SNP_OPEN``, fmp / fit / quick helpers)
        are listed before writing; an existing one is part of the confirmation, moved aside and restored."""
        split = {'nport_order': ['P1', 'P2'], 'nport_reference': 'GND'}
        text = (native._nport_view('WORK', 'TOP_PASSIVE', split, '/x/a.s2p')
                + native._nport_view('WORK', 'TOP_PASSIVE', split, '/x/b.s1p', view='schematic_nport_sim',
                                     kept_ports=['P1'])
                + native._copy_view('WORK', 'TOP_PASSIVE', 'schematic_ideal', 'schematic_fit')
                + native._config_script('WORK', 'TOP', {'config_ideal': 'schematic_ideal',
                                                        'config_nport': 'schematic_nport'}, split=True))
        # what an fmp writer's SKILL looks like (literal library / cell names)
        text += ('cv=dbOpenCellViewByType("WORK" "TOP_IND_fmp_eq" "schematic" "schematic" "w")\n'
                 'cv=dbOpenCellViewByType("OTHERLIB" "X" "schematic" "schematic" "w")\n'
                 'cv=dbOpenCellViewByType("WORK" "TOP_GM" "symbol" "" "r")\n')
        plan = cellguard.write_plan('WORK', text)
        self.assertEqual(plan['cells'], ['TOP_PASSIVE_SNP', 'TOP_PASSIVE', 'TOP_PASSIVE_SNP_OPEN', 'TOP',
                                         'TOP_IND_fmp_eq'])
        self.assertEqual(plan['views']['TOP_PASSIVE_SNP'], ['symbol', 'spectre'])
        self.assertEqual(plan['views']['TOP_PASSIVE'], ['schematic_nport', 'schematic_nport_sim', 'schematic_fit'])
        self.assertEqual(plan['configs'], {'TOP': ['config_ideal', 'config_nport']})
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib = self.library(root, ['TOP', 'TOP_PASSIVE_SNP', 'OTHER'])
            (lib / 'TOP_PASSIVE_SNP' / 'schematic' / 'sch.oa').write_text('user model')
            asked = []
            cells = cellguard.merge_plans({'cells': ['TOP', 'TOP_PASSIVE']}, plan)['cells']
            guard = cellguard.CellGuard(lib, cells, root / 'run', True, confirm=lambda c: asked.append(c) or True)
            self.assertEqual(guard.prepare(), ['TOP', 'TOP_PASSIVE_SNP'])
            self.assertEqual(asked, [['TOP', 'TOP_PASSIVE_SNP']])
            prologue, record = guard.stage('WORK', 'config')
            run_prologue(prologue, lib)
            (lib / 'TOP_PASSIVE_SNP' / 'symbol').mkdir(parents=True)           # the failed config build
            guard.claim(record)
            result = guard.rollback()
            self.assertEqual(result['removed_partial'], ['TOP_PASSIVE_SNP'])
            self.assertEqual(sorted(result['restored']), ['TOP', 'TOP_PASSIVE_SNP'])
            self.assertEqual((lib / 'TOP_PASSIVE_SNP' / 'schematic' / 'sch.oa').read_text(), 'user model')
            with self.assertRaisesRegex(FileExistsError, 'TOP_PASSIVE_SNP'):
                cellguard.CellGuard(lib, cells, root / 'run2', True).prepare()

    def test_hand_made_cell_named_like_the_design_is_never_an_orphan(self):
        with TemporaryDirectory() as tmp:
            scan = Path(tmp) / 'refs.tsv'
            scan.write_text('\n'.join(['CELL\tTOP\tschematic,symbol', 'CELL\tTOP_GM\tschematic,symbol',
                                       'CELL\tTOP_ALT\tlayout', 'CELL\tTOP_OLD\tschematic,symbol']) + '\n')
            # no record of an earlier generation: nothing is offered
            self.assertEqual(cellguard.orphan_cells(scan, 'WORK', 'TOP', ['TOP', 'TOP_GM'], []), [])
            lib = Path(tmp) / 'lib'
            lib.mkdir()
            self.assertEqual(cellguard.generated_cells(lib, 'TOP'), [])
            cellguard.record_generation(lib, 'TOP', ['TOP', 'TOP_GM', 'TOP_OLD'], 'r.json')
            previous = cellguard.generated_cells(lib, 'TOP')
            self.assertEqual(cellguard.orphan_cells(scan, 'WORK', 'TOP', ['TOP', 'TOP_GM'], previous), ['TOP_OLD'])

    def test_references_are_checked_again_before_moving(self):
        """A cell not named after the design (skipped by the scan of a large library) still uses TOP_OLD."""
        with TemporaryDirectory() as tmp:
            lib = Path(tmp) / 'lib'
            for cell in ('TOP_OLD', 'TOP_OLD2', 'OTHER', 'TOP_X'):
                (lib / cell / 'schematic').mkdir(parents=True)
            (lib / 'OTHER' / 'schematic' / 'sch.oa').write_bytes(b'\x00\x01WORK\x00TOP_OLD\x00symbol\x00')
            (lib / 'TOP_X' / 'layout').mkdir()
            (lib / 'TOP_X' / 'layout' / 'layout.oa').write_bytes(b'\x00TOP_OLD2\x00')   # layouts are not users
            cellguard.record_generation(lib, 'TOP', ['TOP', 'TOP_OLD', 'TOP_OLD2'], 'r.json')
            self.assertEqual(cellguard.referenced(lib, ['TOP_OLD', 'TOP_OLD2']), {'TOP_OLD': ['OTHER']})
            moved = cellguard.remove_cells(lib, ['TOP_OLD', 'TOP_OLD2'], Path(tmp) / 'removed', top='TOP')
            self.assertEqual(moved, ['TOP_OLD2'])
            self.assertTrue((lib / 'TOP_OLD').is_dir())
            self.assertEqual(cellguard.generated_cells(lib, 'TOP'), ['TOP', 'TOP_OLD'])
            log = json.loads((Path(tmp) / 'removed' / 'removed-cells.json').read_text())
            self.assertEqual(log['kept'], {'TOP_OLD': ['OTHER']})


class RuntimeFolderTests(unittest.TestCase):
    def test_runs_go_under_the_runtime(self):
        from vco_studio.studio import ui
        with TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('VCO_RUNS_ROOT', None)
            with mock.patch.object(site, 'load', return_value={'tools': {}}):
                self.assertEqual(ui.use_runtime_for_runs(Path(tmp)), Path(tmp))
            os.environ['VCO_RUNS_ROOT'] = '/elsewhere'
            with mock.patch.object(site, 'load', return_value={'tools': {}}):
                self.assertEqual(ui.use_runtime_for_runs(Path(tmp)), Path('/elsewhere'))


class ArrayNoteTests(unittest.TestCase):
    def test_explicit_sizing_note(self):
        from vco_studio.studio.ui_array import explicit_note
        self.assertEqual(explicit_note({('array', 'cap'): (None, '', None)}), '')
        self.assertIn('overrides the array construction',
                      explicit_note({('array', 'cap'): ('lt', '12u', None)}))


@unittest.skipUnless(os.environ.get('DISPLAY'), 'Requires an X11 display')
class WheelTests(unittest.TestCase):
    def test_wheel_changes_a_combobox_only_with_focus(self):
        import tkinter as tk
        from tkinter import ttk
        from vco_studio.studio.ui_widgets import guard_combobox_wheel
        root = tk.Tk()
        self.addCleanup(root.destroy)
        canvas = tk.Canvas(root, height=50)
        scroll = ttk.Scrollbar(root, command=canvas.yview)
        canvas.configure(yscrollcommand=scroll.set, scrollregion=(0, 0, 100, 2000))
        frame = ttk.Frame(canvas)
        canvas.create_window(0, 0, window=frame, anchor='nw')
        box = ttk.Combobox(frame, values=['a', 'b', 'c'], state='readonly')
        box.set('a')
        box.pack()
        other = ttk.Entry(frame)
        other.pack()
        canvas.pack()
        handler = guard_combobox_wheel(root)
        root.update()
        other.focus_force()
        root.update()
        event = mock.Mock(widget=box, delta=-120)
        self.assertEqual(handler(event), 'break')
        self.assertEqual(box.get(), 'a')
        self.assertGreater(canvas.yview()[0], 0)
        box.focus_force()
        root.update()
        handler(event)
        self.assertEqual(box.get(), 'b')


if __name__ == '__main__':
    unittest.main()
