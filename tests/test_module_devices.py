"""Devices by module (vco_studio/kernel/modules.py): per-module device choice of a binding (module_roles), the generic
device guess of a new PDK, the threshold-voltage tier switch, 3-terminal passives (substrate on the cell ground),
unmapped extra MOS terminals, and the fixed ideal analogLib elements.

Every library, cell and CDF below is synthetic (invented names such as n_lvt_x_rf, mom_3t, rpoly_x_3t); no real PDK is
read. The bundled pack goldens check that equivalent global and module bindings generate the same design."""
import fixture_env  # noqa: F401 - test bindings, no user site
import copy
import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

from vco_studio.kernel import generator, lvs_cdl, modules, native, pdk, pdkreg, worklib
from vco_studio.kernel.common import ROOT, read_json

import synthetic_topology

CELLS = ('n_lvt_x', 'n_lvt_x_rf', 'n_lvt_x_rf_6t', 'n_svt_x', 'n_svt_x_rf', 'n_hvt_x_rf', 'n_ulvt_x_rf',
         'p_lvt_x', 'p_lvt_x_rf', 'p_lvt_x_rf_6t', 'p_svt_x_rf', 'n_lvt_x_dnw', 'n_lvt_x_25',
         'mom_2t', 'mom_2t_rf', 'mom', 'mom_3t', 'rpoly_x', 'rpoly_x_3t', 'rhigh', 'pad_x', 'n_varx')

# Bundled pack baselines: examples/project.json with demo_a, per variant / bank style (graph_hash,
# physical_identity, binding_hash and the sha256 of the path-free generated files)
GOLDEN_FILE = Path(__file__).resolve().parent / 'fixtures' / 'golden_demo_packs.json'
BINDING_HASH = 'a5b3d94af6ee7ac95fb106e5b8661a96e7b87b448269d9df90b80c448d408358'


def tech_library(root):
    """A synthetic technology library: one folder per cell with a symbol view."""
    tech = Path(root) / 'synth_tech'
    for c in CELLS:
        (tech / c / 'symbol').mkdir(parents=True, exist_ok=True)
    (tech / 'tech.db').write_text('x')
    return tech


def P(default, prompt=None):
    out = {'type': 'string', 'default': default}
    if prompt:
        out['prompt'] = prompt
    return out


def meta(cell, pins, kind):
    """Synthetic inspect_masters record of a master."""
    if kind == 'mos':
        cdf = {'model': P(cell), 'l': P('100n', 'Length'), 'w': P('1u', 'Finger Width'), 'nf': P('2', 'Fingers'),
               'm': P('1', 'Multiplier')}
        inst = ['l', 'w', 'nf', 'm']
    elif kind == 'cap':
        cdf = {'model': P(cell), 'l': P('5u', 'Length'), 'w': P('5u', 'Width'), 'm': P('1', 'Multiplier')}
        inst = ['l', 'w', 'm']
    else:
        cdf = {'model': P(cell), 'l': P('10u', 'Length'), 'w': P('2u', 'Width'), 'm': P('1', 'Multiplier')}
        inst = ['l', 'w', 'm']
    return {'pins': [{'name': n, 'direction': 'inputOutput'} for n in pins], 'cdf': cdf,
            'library_path': '/nonexistent/synth_tech', 'receipt': {},
            'spectre': {'componentName': cell, 'termOrder': list(pins), 'instParameters': inst, 'propMapping': 'nil',
                        'netlistProcedure': 'nil'}}


MASTERS = {
    'n_lvt_x_rf': (('D', 'G', 'S', 'B'), 'mos'), 'p_lvt_x_rf': (('D', 'G', 'S', 'B'), 'mos'),
    'n_svt_x_rf': (('D', 'G', 'S', 'B'), 'mos'), 'p_svt_x_rf': (('D', 'G', 'S', 'B'), 'mos'),
    'n_svt_x': (('D', 'G', 'S', 'B'), 'mos'), 'p_lvt_x': (('D', 'G', 'S', 'B'), 'mos'),
    'n_lvt_x_rf_6t': (('D', 'G', 'S', 'B', 'DNW', 'PSUB'), 'mos'),
    'mom_3t': (('PLUS', 'MINUS', 'SUB'), 'cap'), 'mom_2t': (('PLUS', 'MINUS'), 'cap'),
    'rpoly_x_3t': (('PLUS', 'MINUS', 'B'), 'res'), 'rpoly_x': (('PLUS', 'MINUS'), 'res'),
}


def fake_inspect(calls):
    def inspect(workspace, selections, profile=None, lock=None):
        calls.append({k: v['cell'] for k, v in selections.items()})
        return {k: meta(v['cell'], *MASTERS[v['cell']]) for k, v in selections.items()}
    return inspect


def resolve(roles, calls=None):
    sel = {k: {'library': 'synth_tech', 'cell': c, 'view': 'symbol'} for k, c in roles.items()}
    calls = [] if calls is None else calls
    with mock.patch.object(pdk, 'inspect_masters', side_effect=fake_inspect(calls)), \
            mock.patch.object(pdk, 'load_profile', return_value={}):
        b = pdk.resolve_binding('/nonexistent', sel, model_includes=[{'path': str(ROOT / 'examples/placeholder.scs')}])
    b['roles']['ind'] = copy.deepcopy(modules.IDEAL_IND)
    return b


def generate(binding, variant='nmos', style='replicate_mcap', stack=None):
    p = read_json(ROOT / 'examples/project.json')
    p.update(binding=binding, variant=variant, bank_style=style)
    t = tempfile.mkdtemp()
    m = generator.generate(p, Path(t) / 'g')
    g = Path(t) / 'g'
    return m, (g / 'circuit.scs').read_text(), read_json(g / 'graph.json'), g


def lines_of(circuit, model):
    return [x for x in circuit.splitlines() if (' %s ' % model) in x + ' ']


class SeedGuess(unittest.TestCase):
    def test_per_module_seed_from_cell_names(self):
        with tempfile.TemporaryDirectory() as t:
            tech = tech_library(t)
            (Path(t) / 'cds.lib').write_text('DEFINE synth_tech synth_tech\n')
            seed = worklib.seed_binding(Path(t) / 'cds.lib', 'synth_tech')
            self.assertTrue(tech.is_dir())
        m = seed['modules']
        self.assertEqual(m['gm'], {'nmos': 'n_lvt_x_rf', 'pmos': 'p_lvt_x_rf'})
        self.assertEqual(m['array'], {'switch': 'n_lvt_x_rf', 'cap': 'mom_3t', 'res': 'rpoly_x_3t'})
        self.assertEqual(m['aux_array'], m['array'])               # aux array = main array by default
        self.assertEqual(seed['roles'], {'nmos': 'n_lvt_x_rf', 'pmos': 'p_lvt_x_rf', 'cap': 'mom_3t', 'res': 'rpoly_x_3t'})

    def test_rules(self):
        cells = lambda *names: {n: ['symbol'] for n in names}          # noqa: E731
        # 6t (more than four terminals) is never guessed; RF first for gm, lvt first for the array switch
        g = modules.guess(cells('n_lvt_x_rf_6t', 'n_svt_x_rf', 'n_lvt_x', 'p_lvt_x_rf_6t', 'p_svt_x'))
        self.assertEqual(g['gm'], {'nmos': 'n_svt_x_rf', 'pmos': 'p_svt_x'})
        self.assertEqual(g['array']['switch'], 'n_lvt_x')
        # capacitor: 3t first, then 2t / no suffix with RF first; resistor 3t first
        self.assertEqual(modules.guess(cells('mom', 'mom_2t', 'mom_2t_rf'))['array']['cap'], 'mom_2t_rf')
        self.assertEqual(modules.guess(cells('mom_2t_rf', 'mom_3t'))['array']['cap'], 'mom_3t')
        self.assertEqual(modules.guess(cells('rhigh', 'rhigh_3t'))['array']['res'], 'rhigh_3t')
        self.assertEqual(modules.guess(cells('rpoly_x'))['array']['res'], 'rpoly_x')
        # varactors, pads, deep-n-well and thick-oxide variants are not device candidates; a symbol view is needed
        g = modules.guess({'n_varx': ['symbol'], 'pad_x': ['symbol'], 'n_lvt_x_25': ['symbol'], 'n_lvt_x': ['layout']})
        self.assertNotIn('nmos', g['gm'])
        self.assertEqual(modules.terminal_count('n_lvt_x_rf_6t'), 6)
        self.assertIsNone(modules.terminal_count('mom'))


class VtTier(unittest.TestCase):
    def test_tiers_that_exist(self):
        cells = {c: ['symbol'] for c in CELLS}
        self.assertEqual(sorted(modules.vt_variants('n_lvt_x_rf', cells)), ['hvt', 'lvt', 'svt', 'ulvt'])
        self.assertEqual(modules.with_vt('n_lvt_x_rf', 'svt', cells), 'n_svt_x_rf')
        self.assertIsNone(modules.with_vt('n_lvt_x', 'hvt', cells))               # n_hvt_x does not exist
        self.assertEqual(sorted(modules.vt_variants('p_lvt_x_rf', cells)), ['lvt', 'svt'])
        self.assertEqual(modules.vt_variants('mom_3t', cells), {})
        self.assertEqual(modules.with_vt('qlvt_z', 'ulvt', {'qlvt_z': [], 'qulvt_z': []}), 'qulvt_z')   # tier inside a word


class ResolveByModule(unittest.TestCase):
    def test_module_slots_bulk_pin_and_one_read_per_master(self):
        calls = []
        b = resolve({'nmos': 'n_lvt_x_rf', 'pmos': 'p_lvt_x_rf', 'cap': 'mom_3t', 'res': 'rpoly_x_3t',
                     'switch@array': 'n_svt_x_rf', 'cap@aux_array': 'mom_2t', 'res@aux_array': 'rpoly_x_3t'}, calls)
        self.assertEqual(len(calls), 1)
        self.assertEqual(sorted(calls[0].values()), sorted({'n_lvt_x_rf', 'p_lvt_x_rf', 'mom_3t', 'rpoly_x_3t',
                                                            'n_svt_x_rf', 'mom_2t'}))   # rpoly_x_3t read once
        self.assertEqual(b['status'], 'resolved', b['unresolved'])
        self.assertEqual(b['roles']['cap']['bulk_terminal'], 'SUB')
        self.assertEqual(b['roles']['cap']['netlist_terminal_order'], ['p', 'n', 'b'])
        self.assertEqual(b['roles']['res']['terminals'], {'p': 'PLUS', 'n': 'MINUS', 'b': 'B'})
        self.assertEqual(b['module_roles']['array']['switch']['model'], 'n_svt_x_rf')
        self.assertNotIn('bulk_terminal', b['module_roles']['aux_array']['cap'])         # a 2t capacitor
        self.assertEqual(b['module_roles']['aux_array']['res']['bulk_terminal'], 'B')
        rep = pdkreg.check(b, purposes=['netlist'])
        self.assertIn('roles.switch@array', {i['capability'] for i in rep['items']})

    def test_six_terminal_mos_needs_confirmation(self):
        b = resolve({'nmos': 'n_lvt_x_rf_6t', 'pmos': 'p_lvt_x_rf', 'cap': 'mom_3t', 'res': 'rpoly_x_3t'})
        self.assertEqual(b['status'], 'unresolved')
        row = next(u for u in b['unresolved'] if u.get('kind') == 'extra_terminals')
        self.assertEqual(row['extra'], {'DNW': 'ground', 'PSUB': 'ground'})
        self.assertIn('not mapped', row['reason'])
        self.assertEqual(modules.pending_extra(b), [('nmos', {'DNW': 'ground', 'PSUB': 'ground'})])
        with self.assertRaises(Exception) as ctx:                   # never wired silently
            generate(b)
        self.assertIn('DNW', str(ctx.exception))
        ok = modules.confirm_extra(b, 'nmos')
        self.assertEqual(ok['status'], 'resolved')
        _m, circuit, graph, _g = generate(ok)
        mn1 = next(x for x in circuit.splitlines() if x.startswith('MN1 '))
        self.assertEqual(mn1.split(')')[0], 'MN1 (OUTP OUTN VSS VSS VSS VSS')         # D G S B, DNW and PSUB on VSS
        self.assertIn({'path': 'VCO_ClassB_NMOS/MN1', 'terminal': 'x_dnw', 'pin': 'DNW', 'net': 'VSS'},
                      graph['tied_terminals'])


class GenerateByModule(unittest.TestCase):
    def setUp(self):
        self.b = resolve({'nmos': 'n_lvt_x_rf', 'pmos': 'p_lvt_x_rf', 'cap': 'mom_3t', 'res': 'rpoly_x_3t',
                          'switch@array': 'n_svt_x_rf'})

    def test_three_terminal_passives_substrate_on_cell_ground(self):
        _m, circuit, graph, gen = generate(self.b)
        caps = lines_of(circuit, 'mom_3t')
        res = lines_of(circuit, 'rpoly_x_3t')
        self.assertTrue(caps and res)
        for line in caps + res:
            self.assertTrue(line.split(')')[0].endswith(' VSS'), line)             # third node = the cell's VSS
            self.assertEqual(len(line.split('(')[1].split(')')[0].split()), 3, line)
        self.assertTrue(any(t['terminal'] == 'b' and t['pin'] == 'B' for t in graph['tied_terminals']))
        # the bank switch is the array's own device, the gm core and the drivers the global nmos
        sw = lines_of(circuit, 'n_svt_x_rf')
        self.assertTrue(sw and all(x.startswith('M0 ') for x in sw))
        self.assertTrue(lines_of(circuit, 'n_lvt_x_rf'))
        self.assertTrue(any(x.startswith('MN1 ') for x in lines_of(circuit, 'n_lvt_x_rf')))
        # native OA script: the substrate pin is wired to VSS
        out = Path(tempfile.mkdtemp())
        (out / 'ws').mkdir()
        (out / 'ws' / 'cds.lib').write_text('')
        b = read_json(gen / 'binding.json')
        script = native.build_script(graph, b, {'library': 'TLIB', 'cell': 'VCO_T', 'workspace': str(out / 'ws')}, out / 'n')
        text = script[0]
        self.assertIn('"rpoly_x_3t"', text)
        self.assertIn('vcoStub(cv i "B" "VSS" 0.0)', text)
        self.assertIn('vcoStub(cv i "SUB" "VSS" 0.0)', text)

    def test_two_terminal_passives_still_work(self):
        b = resolve({'nmos': 'n_lvt_x_rf', 'pmos': 'p_lvt_x_rf', 'cap': 'mom_2t', 'res': 'rpoly_x'})
        _m, circuit, graph, _g = generate(b)
        for line in lines_of(circuit, 'mom_2t') + lines_of(circuit, 'rpoly_x'):
            self.assertEqual(len(line.split('(')[1].split(')')[0].split()), 2, line)
        self.assertNotIn('tied_terminals', graph)

    def test_aux_array_falls_back_to_main_array(self):
        with ExitStack() as stack:
            synthetic_topology.use_two_banks(stack)
            p = generator.default_project('class_b', 'tail', binding=None)
            p.update(binding=self.b, bank_style='replicate')
            graph, proj = generator.make_graph(p)
            subs = {s['name']: s for s in graph['subcircuits']}
            sw = lambda cell: next(i for i in subs[cell]['instances'] if i['role'] == 'nmos')   # noqa: E731
            self.assertEqual(sw('CT_R3U_main')['binding_role'], 'nmos@array')
            self.assertEqual(sw('CT_R3U_aux')['binding_role'], 'nmos@array')          # same as the main array
            b = copy.deepcopy(self.b)
            b['module_roles']['aux_array'] = {'cap': copy.deepcopy(resolve({'cap': 'mom_2t'})['roles']['cap'])}
            p.update(binding=b)
            graph, proj = generator.make_graph(p)
            subs = {s['name']: s for s in graph['subcircuits']}
            caps = [i for i in subs['CT_R3U_aux']['instances'] if i['role'] == 'cap']
            self.assertEqual({i['binding_role'] for i in caps}, {'cap@aux_array'})
            self.assertEqual(proj['binding']['roles']['cap@aux_array']['model'], 'mom_2t')
            self.assertFalse(any('b' in i['nodes'] for i in caps))                       # 2t: no substrate node
            self.assertTrue(all(i['nodes'].get('b') == 'VSS' for i in subs['CT_R3U_main']['instances']
                                if i['role'] == 'cap'))
            # the gm core and the bias device stay on the global role; bank drivers too
            top = {i['name']: i for i in graph['instances']}
            self.assertNotIn('binding_role', top['MN1'])
            self.assertNotIn('binding_role', next(i for i in subs['inv']['instances'] if i['role'] == 'nmos'))

    def test_cdl_three_terminal_resistor_substrate(self):
        from vco_studio.kernel.schematic import load_spec, package_variant
        b = copy.deepcopy(self.b)
        for role in ('nmos', 'pmos'):
            b['roles'][role]['cdl'] = {'model': b['roles'][role]['model'], 'terminal_order': ['d', 'g', 's', 'b'],
                                       'parameters': {'w': 'w', 'l': 'l', 'nf': 'nf', 'm': 'm'}}
        b['module_roles']['array']['switch']['cdl'] = dict(b['roles']['nmos']['cdl'], model='n_svt_x_rf')
        b['roles']['cap']['cdl'] = {'model': 'mom_3t', 'terminal_order': ['p', 'n', 'b'], 'parameters': {'l': 'l', 'w': 'w', 'm': 'm'}}
        b['roles']['res']['cdl'] = {'model': 'rpoly_x_3t', 'terminal_order': ['p', 'n', 'b'], 'primitive': 'R',
                                    'parameters': {'$W': 'w', '$L': 'l', 'M': 'm'}}
        b['roles']['res']['resistance_model'] = {'sheet_ohm': 100.0}
        _m, _c, graph, gen = generate(b)
        b = read_json(gen / 'binding.json')
        packaged, _spec = package_variant(graph, load_spec('class_b', 'nmos', graph))
        cdl = lvs_cdl.build(packaged, b)
        self.assertEqual([x for x in cdl['problems'] if 'ideal cap' not in x], [])   # the demo's ideal C0 aside
        # native export leaves the auCdl comparison out for devices without a CDL line, it does not refuse the design
        self.assertEqual(native._without_cdl(packaged, b), ['ideal cap'])
        gap = copy.deepcopy(b)
        switch = next(k for k in gap['roles'] if k.startswith('nmos@'))
        del gap['roles'][switch]['cdl']
        self.assertEqual(native._without_cdl(packaged, gap), ['ideal cap', '%s (%s)' % (switch, gap['roles'][switch]['cell'])])
        rows = [x for x in cdl['text'].splitlines() if x.startswith('R') and 'rpoly_x_3t' in x]
        self.assertTrue(rows)
        for row in rows:
            # the substrate is the third node, as the auCdl netlister writes a 3-terminal resistor
            self.assertEqual(lvs_cdl.parse('.SUBCKT T\n' + row + '\n.ENDS\n')['T']['devices'][row.split()[0]][1][2], 'VSS')
        two = lvs_cdl.parse('.SUBCKT T\nRX a b 1.5K $[r2] $W=1u $L=2u\n.ENDS\n')['T']['devices']['RX']
        self.assertEqual(two[1], ['a', 'b'])                                      # a 2-terminal R as before
        caps = [x for x in cdl['text'].splitlines() if x.startswith('X') and x.split()[-4:-3] == ['mom_3t'] or ' mom_3t ' in x]
        self.assertTrue(caps and all(x.split()[3] == 'VSS' for x in caps), caps)
        self.assertTrue(any(' n_svt_x_rf ' in x for x in cdl['text'].splitlines()))


class LegacyBindingUnchanged(unittest.TestCase):
    def test_global_roles_generate_exactly_as_before(self):
        golden = json.loads(GOLDEN_FILE.read_text())
        b, _ = pdkreg.load_binding('demo_a')
        variants = {'plain': b, 'empty': dict(copy.deepcopy(b), module_roles={}),
                    # module entries equal to what they fall back to change nothing
                    'same': dict(copy.deepcopy(b), module_roles={'array': {'switch': {'library': 'example_devices',
                                                                                        'cell': 'demo_nmos'}},
                                                                 'aux_array': {'cap': copy.deepcopy(b['roles']['cap'])}})}
        for key, row in golden.items():
            variant, style = key.split('/')
            for name, binding in variants.items():
                m, _c, _g, _d = generate(copy.deepcopy(binding), variant, style)
                files = m['files']
                if name == 'plain':
                    self.assertEqual((m['graph_hash'], m['physical_identity'], m['binding_hash']),
                                     (row['graph_hash'], row['physical_identity'], row['binding_hash']), key)
                self.assertEqual(m['graph_hash'], row['graph_hash'], (key, name))
                for f in ('circuit.scs', 'tb.scs', 'graph.json', 'names.json', 'fabrication.json'):
                    self.assertEqual(files[f], row[f], (key, name, f))
        self.assertEqual(golden['nmos/replicate_mcap']['binding_hash'], BINDING_HASH)


class IdealElementsFixed(unittest.TestCase):
    def test_ideal_masters_are_analoglib(self):
        for role, cell in (('ind', 'ind'), ('cap', 'cap'), ('res', 'res')):
            m = native.role_binding({'role': role, 'ideal': True}, {'roles': {}})
            self.assertEqual((m['library'], m['cell']), ('analogLib', cell))
            self.assertEqual(modules.IDEAL[role], ('analogLib', cell))
        b = resolve({'nmos': 'n_lvt_x_rf', 'pmos': 'p_lvt_x_rf', 'cap': 'mom_3t', 'res': 'rpoly_x_3t'})
        self.assertEqual(b['roles']['ind'], modules.IDEAL_IND)
        bad = copy.deepcopy(b)
        bad['roles']['ind'] = dict(bad['roles']['ind'], library='synth_tech', cell='spiral_x')
        with self.assertRaises(Exception) as ctx:
            generate(bad)
        self.assertIn('analogLib/ind', str(ctx.exception))
        # the device rows never offer an inductor master
        self.assertFalse(any(slot_role == 'ind' for m in modules.MODULES for _s, slot_role, _l in m['slots']))


@unittest.skipUnless(os.environ.get('DISPLAY'), 'Requires actual X11 display')
class DeviceRowsUI(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        from vco_studio.studio.ui import StudioApp
        self.temp = tempfile.TemporaryDirectory()
        self.root = tk.Tk()
        self.app = StudioApp(self.root, runtime=Path(self.temp.name) / 'runtime')
        self.root.update()

    def tearDown(self):
        self.root.destroy()
        self.temp.cleanup()

    def test_rows_vt_aux_and_resolve(self):
        rows = self.app.device_rows
        cells = {c: ['symbol'] for c in CELLS}
        rows.set_cells(cells, library='synth_tech')
        rows.fill(modules.guess(cells))
        self.assertEqual(set(rows.rows), {('gm', 'nmos'), ('gm', 'pmos'), ('array', 'switch'), ('array', 'cap'),
                                          ('array', 'res'), ('aux_array', 'switch'), ('aux_array', 'cap'),
                                          ('aux_array', 'res'), ('tail_array', 'switch'),
                                          ('tail_array', 'switch_p'), ('tail_array', 'res'),
                                          ('logic', 'nmos'), ('logic', 'pmos')})
        self.assertFalse(rows.groups['tail_array']['frame'].winfo_manager())
        self.assertIn('analogLib/ind (fixed)', rows.ind_label.cget('text'))
        self.assertEqual(sorted(rows.rows[('gm', 'nmos')]['vtbox'].cget('values')), ['hvt', 'lvt', 'svt', 'ulvt'])
        self.assertEqual(rows.set_vt(('array', 'switch'), 'svt'), 'n_svt_x_rf')
        self.assertIsNone(rows.set_vt(('gm', 'pmos'), 'hvt'))                     # p_hvt_x_rf does not exist
        self.assertEqual(rows.rows[('gm', 'pmos')]['cell'].get(), 'p_lvt_x_rf')
        sel = rows.selections()
        self.assertEqual(sel['switch@array']['cell'], 'n_svt_x_rf')
        self.assertEqual(sel['nmos@logic']['cell'], 'n_svt_x')                      # plain threshold, not the RF cell
        self.assertNotIn('ind', sel)
        self.assertFalse(any(k.endswith('@aux_array') for k in sel))               # aux = main array
        rows.aux_separate.set(True)
        rows._aux_toggled()
        rows.rows[('aux_array', 'cap')]['cell'].set('mom_2t')
        sel = rows.selections()
        self.assertEqual(sel['cap@aux_array']['cell'], 'mom_2t')
        self.assertEqual(sel['switch@aux_array']['cell'], 'n_lvt_x_rf')            # copied before the main switch moved
        # Resolve terminals and CDF: one read per master, ideal inductor fixed, 6t confirmation asked
        rows.rows[('gm', 'nmos')]['cell'].set('n_lvt_x_rf_6t')
        self.app.workspace.set('/nonexistent')
        asked = []
        self.app.ask_extra = lambda key, text: asked.append((key, text)) or True
        calls = []
        with mock.patch.object(pdk, 'inspect_masters', side_effect=fake_inspect(calls)), \
                mock.patch.object(pdk, 'load_profile', return_value={}), \
                mock.patch.object(self.app, '_start', side_effect=lambda title, job, done: done(job(None, None))):
            self.app.resolve_binding()
        self.assertEqual(len(calls), 1)
        self.assertEqual([k for k, _t in asked], ['nmos'])
        self.assertIn('DNW', asked[0][1])
        b = self.app.binding
        self.assertEqual(b['roles']['ind'], modules.IDEAL_IND)
        self.assertTrue(b['roles']['nmos']['extra_confirmed'])
        self.assertEqual(b['module_roles']['aux_array']['cap']['cell'], 'mom_2t')
        # loading the binding back shows the module choices
        self.app._apply_binding(b)
        self.assertTrue(rows.aux_separate.get())
        self.assertEqual(rows.rows[('aux_array', 'cap')]['cell'].get(), 'mom_2t')
        self.assertEqual(rows.rows[('array', 'switch')]['cell'].get(), 'n_svt_x_rf')


if __name__ == '__main__':
    unittest.main()
