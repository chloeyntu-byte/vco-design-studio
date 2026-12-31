"""Symbol / schematic consistency after every native build (vco_studio/kernel/symcheck.py), the reload script for Virtuoso
sessions that still hold replaced cells, and the automatic device discovery after the PDK lock (ui_worklib.py)."""
import fixture_env  # noqa: F401 - test bindings, no user site
import json
import os
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from vco_studio.kernel import catalog, native, pdk, schematic, symcheck, worklib
from vco_studio.kernel.generator import make_graph
from txn_fixture import run_prologue

GOOD = '''CELL\tTOP\tpresent
VIEW\tTOP\tschematic\tschematic
TERM\tTOP\tschematic\tMAIN<3:0>\tinput\t4
TERM\tTOP\tschematic\tOUT\tinputOutput\t1
NET\tTOP\tschematic\tMAIN<3:0>\t4
NET\tTOP\tschematic\tOUT\t1
INST\tTOP\tschematic\tICT\tWORK\tTOP_CT\tsymbol\tt
MTERM\tTOP\tschematic\tICT\tB<3:0>\t4
MTERM\tTOP\tschematic\tICT\tP\t1
ITERM\tTOP\tschematic\tICT\tB<3:0>\tMAIN<3:0>
ITERM\tTOP\tschematic\tICT\tP\tOUT
VIEW\tTOP\tsymbol\tschematicSymbol
TERM\tTOP\tsymbol\tMAIN<3:0>\tinput\t4
TERM\tTOP\tsymbol\tOUT\tinputOutput\t1
CELL\tTOP_CT\tpresent
VIEW\tTOP_CT\tschematic\tschematic
TERM\tTOP_CT\tschematic\tB<3:0>\tinput\t4
TERM\tTOP_CT\tschematic\tP\tinputOutput\t1
VIEW\tTOP_CT\tsymbol\tschematicSymbol
TERM\tTOP_CT\tsymbol\tB<3:0>\tinput\t4
TERM\tTOP_CT\tsymbol\tP\tinputOutput\t1
'''


def demo_prep(family, variant, tail=False, bits=None, split=False, pgs=None):
    """schematic.prepare + the native relayout on PDK-like probed geometry (test_connectivity_matrix)."""
    import copy
    from test_connectivity_matrix import pdk_like
    binding, geo = pdk_like('3t')
    project = catalog.default_project(family, variant, binding)
    if tail:
        project['tail_r'] = {'r_lsb_ohm': 8, 'style': 'binary'}
    if bits:
        project['registers'] = dict(project['registers'], main=dict(project['registers']['main'], bits=bits))
    graph, resolved = make_graph(project)
    kw = {'logical_split_cell': 'TOP'} if split else {}
    if pgs is not None:
        plain = schematic.prepare(family, variant, graph=copy.deepcopy(graph), binding=resolved['binding'])
        ports = [q['name'] for q in next(x for x in plain['packaged']['subcircuits'] if x['name'] == 'IND_TANK')['ports']]
        kw['magnetic_requests'] = {'IND_TANK': {
            'model': 'octagon_ct', 'class': 'inductor', 'ports': {q: q for q in ports},
            'params': {'center_tap': 'CT' in ports, 'pgs_enabled': pgs, 'ring_enabled': False, 'inner_diameter': 90.0}}}
    prep = schematic.prepare(family, variant, graph=graph, binding=resolved['binding'], **kw)
    return native.relayout_with_geometry(prep, copy.deepcopy(geo))


def strip_strings(text):
    return re.sub(r'"(?:[^"\\]|\\.)*"', '""', text)


class ConsistencyCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'symbol-consistency.tsv'

    def run_check(self, text, cells=('TOP', 'TOP_CT')):
        self.path.write_text(text)
        return symcheck.check(self.path, 'WORK', cells)

    def test_script_is_balanced_and_reads_every_cell(self):
        body = symcheck.script('WORK', ['TOP', 'TOP_CT'], '/x/out.tsv')
        flat = strip_strings(body)
        self.assertEqual(flat.count('('), flat.count(')'))
        self.assertIn('list("TOP" "TOP_CT")', body)
        for needle in ('~>terminals', '~>instTerms', '~>numBits', '~>direction', 'strncmp(symView "schematic" 9)'):
            self.assertIn(needle, body)

    def test_consistent_cells_pass(self):
        summary = self.run_check(GOOD)
        self.assertTrue(summary['ok'], summary['problems'])
        self.assertEqual((summary['cells'], summary['views'], summary['instances'], summary['terminals']), (2, 4, 1, 2))

    def test_stale_symbol_bus_width_fails(self):
        # the symbol kept MAIN<3:0> while the schematic has MAIN<4:0> (register bits 4 -> 5)
        text = GOOD.replace('TERM\tTOP\tschematic\tMAIN<3:0>\tinput\t4', 'TERM\tTOP\tschematic\tMAIN<4:0>\tinput\t5')
        problems = self.run_check(text)['problems']
        self.assertEqual(len(problems), 1, problems)
        self.assertIn('TOP: symbol terminals differ from schematic pins', problems[0])
        self.assertIn('MAIN<3:0>(input x4)', problems[0])
        self.assertIn('MAIN<4:0>(input x5)', problems[0])

    def test_direction_missing_pin_and_missing_symbol_fail(self):
        text = GOOD.replace('TERM\tTOP_CT\tsymbol\tP\tinputOutput', 'TERM\tTOP_CT\tsymbol\tP\toutput')
        self.assertIn('symbol has P(output)', self.run_check(text)['problems'][0])
        text = GOOD + 'VIEW\tTOP\tschematic_ideal\tschematic\nTERM\tTOP\tschematic_ideal\tOUT\tinputOutput\t1\n'
        self.assertIn('schematic_ideal has nothing else', self.run_check(text)['problems'][0])
        text = '\n'.join(line for line in GOOD.splitlines() if not line.startswith(('VIEW\tTOP_CT\tsymbol',
                                                                                    'TERM\tTOP_CT\tsymbol')))
        self.assertIn('TOP_CT: no symbol view', self.run_check(text)['problems'])
        self.assertIn('TOP_GM: cell missing from WORK', self.run_check(GOOD, cells=('TOP', 'TOP_CT', 'TOP_GM'))['problems'])

    def test_instance_terminals_and_nets(self):
        # an instance that still names a terminal its (new) master no longer has, and leaves one open
        text = GOOD.replace('ITERM\tTOP\tschematic\tICT\tP\tOUT', 'ITERM\tTOP\tschematic\tICT\tSN\tOUT')
        problems = self.run_check(text)['problems']
        self.assertTrue(any('terminal(s) P not connected' in p for p in problems), problems)
        self.assertTrue(any('connection(s) SN name no terminal' in p for p in problems), problems)
        text = GOOD.replace('ITERM\tTOP\tschematic\tICT\tP\tOUT', 'ITERM\tTOP\tschematic\tICT\tP\tGHOST')
        self.assertIn('does not exist', ' '.join(self.run_check(text)['problems']))
        text = GOOD.replace('NET\tTOP\tschematic\tMAIN<3:0>\t4', 'NET\tTOP\tschematic\tMAIN<3:0>\t3')
        self.assertIn('4 bit(s) wide, its net MAIN<3:0> 3', ' '.join(self.run_check(text)['problems']))
        text = GOOD.replace('MTERM\tTOP\tschematic\tICT\tB<3:0>\t4', 'MTERM\tTOP\tschematic\tICT\tB<4:0>\t5')
        self.assertIn('differ from the symbol of TOP_CT', ' '.join(self.run_check(text)['problems']))

    def test_require_raises_a_clear_error(self):
        self.path.write_text(GOOD.replace('TERM\tTOP\tsymbol\tOUT', 'TERM\tTOP\tsymbol\tOUTX'))
        with self.assertRaisesRegex(RuntimeError, 'Symbol / schematic consistency check failed after the native build'):
            symcheck.require(self.path, 'WORK', ['TOP', 'TOP_CT'], 'native build')
        self.path.write_text(GOOD)
        self.assertEqual(symcheck.require(self.path, 'WORK', ['TOP', 'TOP_CT'], 'config build')['stage'], 'config build')

    def test_stale_users_of_regenerated_cells(self):
        # an earlier split generation (ACTIVE, an orphan now) and a testbench instantiate regenerated cells
        body = symcheck.users_script('WORK', ['TOP', 'TOP_CT'], 'TOP', '/x/users.tsv')
        flat = strip_strings(body)
        self.assertEqual(flat.count('('), flat.count(')'))
        self.assertIn('usrWritten=list("TOP" "TOP_CT")', body)
        self.path.write_text('\n'.join([
            'UINST\tTOP_ACTIVE\tschematic\tCT_MAIN\tTOP_CT', 'UMTERM\tTOP_ACTIVE\tschematic\tCT_MAIN\tMAIN<4:0>',
            'UMTERM\tTOP_ACTIVE\tschematic\tCT_MAIN\tP', 'UITERM\tTOP_ACTIVE\tschematic\tCT_MAIN\tMAIN<3:0>',
            'UITERM\tTOP_ACTIVE\tschematic\tCT_MAIN\tP',
            'UINST\tTB\tschematic\tDUT\tTOP', 'UMTERM\tTB\tschematic\tDUT\tOUT', 'UITERM\tTB\tschematic\tDUT\tOUT',
            'UINST\tTB2\tschematic\tDUT\tTOP', 'UMTERM\tTB2\tschematic\tDUT\tOUT',
            'UMTERM\tTB2\tschematic\tDUT\tTAIL<2:0>', 'UITERM\tTB2\tschematic\tDUT\tOUT']) + '\n')
        stale = symcheck.check_users(self.path, orphans=['TOP_ACTIVE'])
        self.assertEqual([(r['cell'], r['missing'], r['extra'], r['orphan']) for r in stale],
                         [('TB2', ['TAIL<2:0>'], [], False), ('TOP_ACTIVE', ['MAIN<4:0>'], ['MAIN<3:0>'], True)])
        lines = symcheck.user_warnings(stale)
        self.assertIn('TB2/schematic instance DUT of the regenerated TOP no longer matches its terminals (new '
                      'terminal(s) not connected: TAIL<2:0>); update that cell', lines[0])
        self.assertIn('old connection(s): MAIN<3:0>); the cell is no longer used by the design', lines[1])

    def test_refresh_script(self):
        """Review r20 #6: only the cellviews this export wrote, only in a session whose library is this one."""
        path = Path(self.tmp.name) / 'refresh-virtuoso.il'
        lib = Path(self.tmp.name) / 'lib'
        lib.mkdir()
        command = symcheck.refresh_script('WORK', {'TOP_CT': ['symbol', 'schematic'], 'TOP': ['schematic']}, path,
                                          lib)
        self.assertEqual(command, 'load("%s")' % path)
        text = path.read_text()
        self.assertIn('vcoViews=list(list("TOP" "schematic") list("TOP_CT" "schematic") list("TOP_CT" "symbol"))',
                      text)
        self.assertIn('member(list(vcoCv~>cellName vcoCv~>viewName) vcoViews)', text)
        self.assertNotIn('member(vcoCv~>cellName', text)        # a user view of a regenerated cell is not touched
        self.assertIn('vcoLib~>readPath==%s' % json.dumps(str(lib.resolve())), text)
        self.assertIn('simplifyFilename(vcoLib~>readPath)==%s' % json.dumps(str(lib.resolve())), text)
        self.assertIn('if(vcoHere then', text)                   # another physical library of that name: nothing
        self.assertIn('dbRefreshCellView(vcoCv)', text)
        self.assertIn('vcoCv~>mode=="r"', text)                 # never a cellview being edited
        self.assertIn('!vcoCv~>modifiedButNotSaved', text)
        flat = strip_strings(text.split('\n', 2)[2])
        self.assertEqual(flat.count('('), flat.count(')'))

    def test_refresh_entry_uses_the_written_views(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = {'cells': ['TOP', 'TOP_PASSIVE_SNP'], 'views': {'TOP': ['schematic', 'symbol'],
                                                                    'TOP_PASSIVE_SNP': ['symbol', 'spectre']}}
            entry = native._refresh_entry('WORK', plan, tmp, tmp, {})
            text = Path(entry['script']).read_text()
            self.assertIn('list("TOP_PASSIVE_SNP" "spectre")', text)
            self.assertNotIn('"TOP" "maestro"', text)


class ManifestCheckTests(unittest.TestCase):
    """Review r20 #4: every required view of the generation manifest, and the configs as saved."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'symbol-consistency.tsv'

    def test_symbol_only_readback_is_not_ok(self):
        self.path.write_text('CELL\tTOP\tpresent\nHAS\tTOP\tsymbol\nVIEW\tTOP\tsymbol\tschematicSymbol\n'
                             'TERM\tTOP\tsymbol\tA\tinputOutput\t1\n')
        summary = symcheck.check(self.path, 'WORK', ['TOP'])
        self.assertFalse(summary['ok'])
        self.assertIn('TOP: required view(s) schematic missing (written by this export)', summary['problems'])
        plan = {'cells': ['TOP'], 'views': {'TOP': ['schematic', 'symbol']}}
        self.assertFalse(symcheck.check(self.path, 'WORK', ['TOP'], manifest=plan)['ok'])

    def test_primitive_cell_needs_no_schematic(self):
        """The n-port cell of a split design (symbol + spectre), read without a manifest by the TB Generator hand-off."""
        self.path.write_text(GOOD + 'CELL\tTOP_SNP\tpresent\nHAS\tTOP_SNP\tspectre\nHAS\tTOP_SNP\tsymbol\n'
                             'VIEW\tTOP_SNP\tsymbol\tschematicSymbol\n')
        self.assertEqual(symcheck.check(self.path, 'LIB', ['TOP_SNP'])['problems'], [])

    def test_every_planned_view_is_required(self):
        self.path.write_text(GOOD)
        plan = {'cells': ['TOP', 'TOP_CT', 'TOP_SNP'],
                'views': {'TOP': ['schematic', 'symbol'], 'TOP_CT': ['schematic', 'symbol', 'schematic_nport'],
                          'TOP_SNP': ['symbol', 'spectre']}}
        summary = symcheck.check(self.path, 'WORK', plan['cells'], manifest=plan)
        self.assertIn('TOP_CT: required view(s) schematic_nport missing (written by this export)', summary['problems'])
        self.assertIn('TOP_SNP: cell missing from WORK', summary['problems'])
        self.path.write_text(GOOD + 'HAS\tTOP_CT\tschematic_nport\nVIEW\tTOP_CT\tschematic_nport\tunreadable\n'
                             'CELL\tTOP_SNP\tpresent\nHAS\tTOP_SNP\tspectre\nHAS\tTOP_SNP\tsymbol\n'
                             'VIEW\tTOP_SNP\tsymbol\tschematicSymbol\n')
        summary = symcheck.check(self.path, 'WORK', plan['cells'], manifest=plan)
        self.assertEqual(summary['problems'], ['TOP_CT/schematic_nport: view cannot be opened'])

    def write_config(self, lib, cell, config, bindings):
        folder = lib / cell / config
        folder.mkdir(parents=True)
        (folder / 'expand.cfg').write_text(
            '//Revision 1\nconfig %s;\ndesign WORK.%s:schematic;\n\n'
            'viewlist schematic_ideal, spectre, cmos_sch, schematic, veriloga;\nstoplist spectre, veriloga;\n\n'
            '%s\nendconfig\n' % (cell, cell, ''.join('cell WORK.%s binding :%s;\n' % kv for kv in bindings)))

    def test_config_bindings_as_saved_and_pending_extraction(self):
        lib = Path(self.tmp.name) / 'WORK'
        expected = native._config_expectations('WORK', 'TOP', {'config_ideal': 'schematic_ideal',
                                                               'config_post': 'schematic_ideal'}, split=True)
        self.assertEqual(expected['config_post']['bindings'],
                         {'TOP_PASSIVE': 'schematic_ideal', 'TOP_ACTIVE': 'av_extracted'})
        self.write_config(lib, 'TOP', 'config_ideal', [('TOP_PASSIVE', 'schematic')])
        self.write_config(lib, 'TOP', 'config_post', [('TOP_PASSIVE', 'schematic_ideal'),
                                                      ('TOP_ACTIVE', 'av_extracted')])
        rows = ['CELL\t%s\tpresent\nHAS\t%s\tschematic\nHAS\t%s\tsymbol\nVIEW\t%s\tschematic\tschematic\n'
                'VIEW\t%s\tsymbol\tschematicSymbol\n' % ((c,) * 5) for c in ('TOP', 'TOP_ACTIVE', 'TOP_PASSIVE')]
        self.path.write_text(''.join(rows) + 'HAS\tTOP_PASSIVE\tschematic_ideal\n'
                             'VIEW\tTOP_PASSIVE\tschematic_ideal\tschematic\n')
        configs = symcheck.read_configs(lib, 'TOP', expected)
        self.assertEqual(configs['config_post']['saved']['top'], ['WORK', 'TOP', 'schematic'])
        pending = native._pending_views({'ACTIVE': 'TOP_ACTIVE', 'PASSIVE': 'TOP_PASSIVE'},
                                        {'config_post': 'schematic_ideal'},
                                        {'views': {'TOP_PASSIVE': ['schematic_ideal']}})
        self.assertEqual(list(pending), [('TOP_ACTIVE', 'av_extracted')])
        cells = ['TOP', 'TOP_ACTIVE', 'TOP_PASSIVE']
        summary = symcheck.check(self.path, 'WORK', cells, configs=configs, pending=pending)
        # the saved config_ideal binds the Passive to another view than the one written
        self.assertEqual(summary['problems'],
                         ['config_ideal: TOP_PASSIVE is bound to schematic, written as schematic_ideal'])
        self.assertEqual(summary['pending'], ['config_post: TOP_ACTIVE/av_extracted awaits the Active extraction '
                                              '(av_extracted, rc-annot / netlist-post)'])
        # without the pending entry the missing av_extracted is a problem; a missing config is one too
        summary = symcheck.check(self.path, 'WORK', cells, configs=configs)
        self.assertIn('config_post: binds TOP_ACTIVE/av_extracted, which does not exist', summary['problems'])
        (lib / 'TOP' / 'config_ideal' / 'expand.cfg').unlink()
        summary = symcheck.check(self.path, 'WORK', cells, configs=symcheck.read_configs(lib, 'TOP', expected))
        self.assertTrue(any(p.startswith('config_ideal: config view missing') for p in summary['problems']))


class BuildScriptTests(unittest.TestCase):
    def test_layout_build_reads_back_every_generated_cell(self):
        prep = demo_prep('class_b', 'nmos', tail=True)
        with tempfile.TemporaryDirectory() as tmp:
            target = {'library': 'WORK', 'cell': 'TOP', 'library_path': str(Path(tmp) / 'WORK')}
            body, _, mapping, _ = native.build_script_layout(prep['packaged'], prep['layout'], prep['binding'], target, tmp)
        self.assertIn('TOP_TR_N', mapping.values())
        tail = body.split('symOut=outfile(', 1)[1]
        self.assertIn('symbol-consistency.tsv', tail)
        self.assertIn('list(%s)' % ' '.join('"%s"' % c for c in mapping.values()), tail)

    def test_mismatch_fails_the_export_and_restores_the_library(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib = root / 'lib'
            (lib / 'TOP' / 'schematic').mkdir(parents=True)
            (lib / 'TOP' / 'schematic' / 'sch.oa').write_text('old TOP')
            out = root / 'out'

            def build(_workspace, body, folder, *_args, **_kwargs):
                run_prologue(body, lib)
                (lib / 'TOP').mkdir()
                (out / 'connectivity.tsv').write_text('PORT\tTOP\tA\tinputOutput\nSYMBOL\tTOP\tA\tinputOutput\n')
                (out / 'symbol-consistency.tsv').write_text(
                    'CELL\tTOP\tpresent\nVIEW\tTOP\tschematic\tschematic\nTERM\tTOP\tschematic\tA\tinputOutput\t1\n'
                    'VIEW\tTOP\tsymbol\tschematicSymbol\nTERM\tTOP\tsymbol\tA_OLD\tinputOutput\t1\n')
                return {'folder': str(folder)}
            graph = {'name': 'TOP', 'instances': [], 'subcircuits': [], 'ports': [{'name': 'A'}]}
            with mock.patch.object(native, 'build_script', return_value=('', [], {'TOP': 'TOP'}, str(lib))), \
                    mock.patch.object(native, '_target_library', return_value=(lib, True)), \
                    mock.patch.object(native, 'run_skill', side_effect=build), \
                    mock.patch.object(native, '_cdf_receipt', return_value={}), \
                    mock.patch.object(native, 'load_profile', return_value={}), \
                    mock.patch('vco_studio.kernel.pdkreg.require'):
                with self.assertRaisesRegex(RuntimeError, 'TOP: symbol terminals differ from schematic pins'):
                    native.export(graph, {'roles': {}}, {'library': 'WORK', 'cell': 'TOP', 'workspace': str(root)},
                                  out, execute=True, confirm=lambda cells: True)
            receipt = json.loads((out / 'native-receipt.json').read_text())
            self.assertEqual(receipt['status'], 'failed')
            self.assertEqual(receipt['rollback']['restored'], ['TOP'])
            self.assertEqual((lib / 'TOP' / 'schematic' / 'sch.oa').read_text(), 'old TOP')


class OfflineSymbolTests(unittest.TestCase):
    """The layout of every cell: symbol pins, symbol pin labels and schematic pins equal the cell's ports, and every
    parent instance names exactly the ports of its cell - for the pin changes of a regeneration (tail array, register
    width, logical split, a magnet's GND pin by PGS / ring)."""

    def test_every_cell_and_change(self):
        from vco_studio.kernel.schematic_bus import drawing_graph
        cases = [(f, v, tail, bits, split, None) for f, v in sorted(catalog.available_variants())
                 for tail in (False, True) for bits in (4, 5) for split in (False, True)
                 if not (tail and (f, v) in {('class_b', 'tail'), ('hegazi', 'tail'), ('hegazi', 'top')})]
        cases += [('class_b', 'nmos', True, 5, False, pgs) for pgs in (True, False)]
        for family, variant, tail, bits, split, pgs in cases:
            with self.subTest(structure=family + '/' + variant, tail_r=tail, bits=bits, split=split, pgs=pgs):
                prep = demo_prep(family, variant, tail=tail, bits=bits, split=split, pgs=pgs)
                graph = drawing_graph(prep['packaged'])
                graphs = {g['name']: g for g in native._graphs(graph)}
                for name, g in graphs.items():
                    ports = sorted(p['name'] for p in g['ports'])
                    cell = prep['layout']['cells'][name]
                    self.assertEqual(sorted(cell['symbol']['pins']), ports, name)
                    labels = sorted(sh['text'] for sh in cell['symbol']['shapes']
                                    if sh['t'] == 'label' and sh.get('layer') == 'pin')
                    self.assertEqual(labels, ports, name)
                    # readable when the symbol is fitted in a window (a Murphy top is 8 grid units tall)
                    heights = [sh['h'] for sh in cell['symbol']['shapes'] if sh['t'] == 'label' and sh.get('layer') == 'pin']
                    ys = [xy[1] for xy in cell['symbol']['pins'].values()]
                    self.assertGreaterEqual(min(heights), min(0.12, max(0.0625, 0.015 * (max(ys) - min(ys)))) - 1e-9, name)
                    self.assertEqual(sorted(p['name'] for p in cell['schematic']['pins']), ports, name)
                    for inst in g['instances']:
                        if inst['role'] == 'subckt':
                            self.assertEqual(sorted(inst['nodes']),
                                             sorted(p['name'] for p in graphs[inst['master']]['ports']), inst['name'])
                if pgs is not None:
                    self.assertEqual('GND' in [p['name'] for p in graphs['IND_TANK']['ports']], pgs)


@unittest.skipUnless(os.environ.get('DISPLAY'), 'Requires actual X11 display')
class AutoDiscoveryTests(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        from test_worklib import Workspace
        from vco_studio.studio.ui import StudioApp
        self.ws = Workspace()
        self.temp = tempfile.TemporaryDirectory()
        self.state = mock.patch.dict(os.environ, {'VCO_USER_STATE': str(Path(self.temp.name) / 'state')})
        self.state.start()
        self.root = tk.Tk()
        self.app = StudioApp(self.root, runtime=Path(self.temp.name) / 'runtime')
        self.root.update()

    def tearDown(self):
        self.root.destroy()
        self.state.stop()
        self.temp.cleanup()
        self.ws.close()

    def wait_for(self, test, timeout=10):
        deadline = time.monotonic() + timeout
        while not test() and time.monotonic() < deadline:
            self.root.update()
            time.sleep(.01)
        self.assertTrue(test(), self.app.status.get())

    def test_devices_fill_after_the_pdk_lock_without_a_click(self):
        found = {'workspace': str(self.ws.root / 'ws'), 'cds_lib': str(self.ws.cds), 'receipt': {}, 'profile': {},
                 'libraries': [{'name': 'analogLib', 'path': '/a', 'cells': [{'name': 'res', 'views': ['symbol']}]},
                               {'name': 'example_tech', 'path': '/p', 'cells': [
                                   {'name': 'nfet_rf', 'views': ['symbol', 'spectre']},
                                   {'name': 'mim_rf', 'views': ['symbol']}]}]}
        panel, rows = self.app.worklib, self.app.device_rows
        panel.load_workspace(str(self.ws.cds))
        with mock.patch.object(pdk, 'virtuoso_profile', return_value={'virtuoso': 'virt'}), \
                mock.patch.object(pdk, 'discover', return_value=found) as discover:
            panel.choose_library('WORK', probe=False)                   # PDK locked from the technology attachment
            self.wait_for(lambda: self.app.discovery is not None)
            discover.assert_called_once()
            self.assertEqual(Path(discover.call_args[0][0]), self.ws.cds)
            self.assertEqual(list(rows.library_box.cget('values'))[0], 'example_tech')
            self.assertIn('analogLib', rows.library_box.cget('values'))
            # the device rows' library list is the workspace's; choosing one lists its cells
            rows.library.set('example_tech')
            rows.library_box.event_generate('<<ComboboxSelected>>')
            self.root.update()
            self.assertIn('nfet_rf', rows.cells)
            self.assertFalse(self.app.busy)                                # background: no busy state
            self.assertTrue(worklib.discovery_cache(panel.record).is_file())
            # the same PDK again: the cached discovery, no Virtuoso
            self.app.discovery = None
            panel.choose_library('WORK', probe=False)
            self.assertIsNotNone(self.app.discovery)
            self.assertTrue(self.app.discovery['cached'])
            discover.assert_called_once()
            # the button (folded section) discovers again
            self.assertTrue(self.app.discover_button.cget('text').startswith('Re-discover'))
            self.app.discover_button.invoke()
            self.wait_for(lambda: discover.call_count == 2 and panel.discovering is None)
            self.assertFalse(self.app.discovery['cached'])

    def test_failed_discovery_is_a_log_line(self):
        panel = self.app.worklib
        panel.load_workspace(str(self.ws.cds))
        with mock.patch.object(pdk, 'virtuoso_profile', return_value={'virtuoso': 'virt'}), \
                mock.patch.object(pdk, 'discover', side_effect=RuntimeError('Native worker failed (exit 1)')), \
                mock.patch.object(self.app, '_log', wraps=self.app._log) as log:
            panel.choose_library('WORK', probe=False)
            self.wait_for(lambda: panel.discovering is None)
            self.root.update()
        self.assertTrue(any(c.args[0] == 'WARN' and 'Automatic device discovery failed' in c.args[1]
                            for c in log.call_args_list))
        self.assertIsNone(self.app.discovery)

    def test_regeneration_names_the_reload_command(self):
        app = self.app
        out = Path(self.temp.name) / 'gen'
        out.mkdir()
        receipt = {'status': 'verified', 'target': {'library': 'WORK', 'cell': 'TOP'},
                   'replaced_cells': {'replaced': ['TOP'], 'backup': '/b'},
                   'symbol_consistency': {'ok': True, 'cells': 3, 'terminals': 12, 'problems': []},
                   'virtuoso_refresh': {'ciw': 'load("/x/refresh-virtuoso.il")', 'replaced': True}}
        with mock.patch.object(app, '_log', wraps=app._log) as log:
            app._generated({'output': str(out), 'revision': app.revision, 'native': receipt})
        lines = [c.args for c in log.call_args_list]
        self.assertIn(('WARN', 'Virtuoso sessions that had cells of WORK open still hold the previous symbols and '
                               'schematics. In their CIW run: load("/x/refresh-virtuoso.il") (or reopen Virtuoso) before '
                               'any Check and Save.'), lines)
        self.assertTrue(any('Symbols match their schematics: 3 cells' in a[1] for a in lines))
        self.assertIn('reload open Virtuoso views', app.status.get())


    def test_changed_pins_and_unused_cells_are_named(self):
        app = self.app
        out = Path(self.temp.name) / 'gen'
        out.mkdir()
        receipt = {'status': 'verified', 'target': {'library': 'WORK', 'cell': 'TOP'},
                   'unused_cells': {'moved': ['TOP_TR_N'], 'backup': '/run/unused-cells', 'locked': [], 'used_by': {}},
                   'virtuoso_refresh': {'ciw': 'load("/x/refresh-virtuoso.il")', 'replaced': True,
                                        'changed_pins': {'TOP_GM_P': {'added': ['SP'], 'removed': []}}}}
        with mock.patch.object(app, '_log', wraps=app._log) as log, \
                mock.patch('vco_studio.studio.ui.messagebox.showwarning') as box:
            app._generated({'output': str(out), 'revision': app.revision, 'native': receipt})
        lines = [c.args[1] for c in log.call_args_list]
        self.assertTrue(any('Pins changed: TOP_GM_P +SP' in line for line in lines), lines)
        self.assertTrue(any('moved out of WORK: TOP_TR_N (kept in /run/unused-cells)' in line for line in lines), lines)
        self.assertIn('TOP_GM_P +SP', box.call_args.args[1])


if __name__ == '__main__':
    unittest.main()
