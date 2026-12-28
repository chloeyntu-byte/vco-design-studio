"""The frequency after layout from a table of parasitic elements (vco_studio/autodesign/layout_estimate.py)."""
import copy
import json
import math
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from vco_studio.autodesign import layout_estimate as L, steps
from vco_studio.kernel.catalog import default_project
from vco_studio.kernel.common import read_json, write_json
from vco_studio.kernel.generator import generate
from vco_studio.measure import elements as E

ROOT = Path(__file__).resolve().parents[1]
TMP = tempfile.TemporaryDirectory()
BINARY = {'name': 'main', 'bits': 4, 'encoding': 'binary', 'polarity': 'zero_all_on'}
L_H, FIXED, ON, OFF = 6.5e-10, 120e-15, 590e-15, 135e-15


def tearDownModule():
    TMP.cleanup()


def folder():
    return Path(tempfile.mkdtemp(dir=TMP.name))


def design(style='scaled', family='class_b', variant='cmos', **parameters):
    p = default_project(family, variant, 'demo_a')
    p['bank_style'] = style
    p['parameters'].update(parameters)
    generate(p, folder() / 'gen')
    return p, sorted(Path(TMP.name).glob('*/gen'), key=lambda d: d.stat().st_mtime_ns)[-1]


def f_of(c):
    return 1 / (2 * math.pi * math.sqrt(L_H * c))


def scan(c_array):
    return {'f_hz': f_of(FIXED + c_array), 'breakdown': {'array_main': {'C_F': c_array}}}


def cell_of(project, given=None):
    cell = {'family': project['family'], 'variant': project['variant'], 'pdk': 'demo_a', 'f0_hz': 1e10}
    L.attach(cell, project, given or {'source': 'estimate'})
    L.note_scan(cell, project, scan(ON), scan(OFF))
    return cell


def context(rows, tank=None, **more):
    return dict({'schema': L.SCHEMA, 'structure': 'class_b/cmos', 'pdk': 'demo_a', 'elements': rows}, **({'tank': tank} if tank else {}), **more)


def given(doc):
    return {'source': 'annotated', 'data': doc, 'path': '/x.json', 'hash': 'sha256:0'}


def tank_section(l=(5.0, 4.5, 4.0, 3.5, 6.0)):
    taps = [{'net': 'CT_MAIN/IB%d' % k, 'slot': 'main', 'bit': k} for k in range(4)] + [{'net': 'GM_N', 'slot': 'gm'}]
    return {'taps': taps, 'l_diff_h': [[min(a, b) * 1e-10 for b in l] for a in l]}


class Calculation(unittest.TestCase):
    def test_one_node_is_the_lc_formula(self):
        self.assertAlmostEqual(L.resonance([[1e-9]], [1e-12]) / (1 / (2 * math.pi * math.sqrt(1e-21))), 1)

    def test_a_tapped_inductor(self):
        # two contact points: the determinant of I - w^2 L C written out
        l, c = [[4e-10, 4e-10], [4e-10, 6e-10]], [3e-13, 2e-13]
        x = L.resonance(l, c)
        w2 = (2 * math.pi * x) ** 2
        a = [[1 - w2 * l[0][0] * c[0], -w2 * l[0][1] * c[1]], [-w2 * l[1][0] * c[0], 1 - w2 * l[1][1] * c[1]]]
        self.assertAlmostEqual(a[0][0] * a[1][1] - a[0][1] * a[1][0], 0, places=9)
        self.assertGreater(x, L.resonance([[6e-10]], [5e-13]))          # capacitance nearer the centre counts less

    def test_units_and_codes(self):
        self.assertEqual(L.connected(BINARY, 0), [True] * 4)
        self.assertEqual(L.connected(BINARY, 5), [False, True, False, True])
        self.assertEqual(L.connected(dict(BINARY, polarity='zero_all_off'), 5), [True, False, True, False])
        self.assertEqual(L.weights(BINARY), [1 / 15, 2 / 15, 4 / 15, 8 / 15])
        lines = {'name': 'main', 'bits': 3, 'encoding': 'thermometer'}
        self.assertEqual((L.weights(lines), L.connected(lines, 1)), ([1 / 3] * 3, [False, True, True]))

    def test_the_inner_node_is_in_series(self):
        self.assertAlmostEqual(L.off_after_layout(ON, OFF, 0), OFF, delta=1e-24)
        self.assertLess(L.off_after_layout(ON, OFF, 50e-15) - OFF, 50e-15)
        self.assertAlmostEqual(L.differential(2.0, 2.0, 1.0), 2.0)


class General(unittest.TestCase):
    """The estimate of a first design: from the switch alone."""

    @classmethod
    def setUpClass(cls):
        cls.project, cls.gen = design()

    def test_the_table_follows_the_switch(self):
        rows, at = L.estimate(self.gen), E.Hierarchy.of(self.gen)
        E.check(rows, at)
        self.assertEqual({r['source'] for r in rows}, {'estimate'})
        self.assertEqual({r['id'].split('/')[-1] for r in rows}, {'d.gate', 'd.ground', 's.gate', 's.ground', 'across'})
        one = {r['id']: r for r in rows}
        length = at.device('CT_MAIN/IB3/MSW')['parameters']['l'] / read_json(self.gen / 'binding.json')['roles']['nmos']['limits']['l'][0]
        self.assertGreater(length, 1)                                  # longer than the shortest gate: the sides are farther apart
        for name, k in (('d.gate', L.TO_GATE), ('d.ground', L.TO_GROUND), ('across', L.ACROSS * 3 / (length + 2))):
            row = one['CT_MAIN/IB3/' + name]
            self.assertAlmostEqual(row['value'], k * L.OXIDE_F_PER_UM * at.size('CT_MAIN/IB3/MSW', 'w'), delta=1e-19)
        binding = read_json(self.gen / 'binding.json')
        self.assertNotIn('layout', json.dumps(binding))                # nothing of a technology is asked for

    def test_the_array_loses_range_only_when_off(self):
        cell = cell_of(self.project)
        before = [scan(ON)['f_hz'], scan(OFF)['f_hz']]
        after, record = L.frequencies(cell, [(self.gen, 0, before[0]), (self.gen, 15, before[1])])
        self.assertAlmostEqual(after[0] / before[0], 1, places=9)
        self.assertLess(after[1], before[1])
        self.assertEqual((record['source'], record['wiring_ff'], record['contact_points']), ('estimate', 0.0, 1))
        self.assertLess(L.band(after)['tr_pct'], L.band(before)['tr_pct'])

    def test_a_wider_switch_costs_more(self):
        cell = cell_of(self.project)
        wide = design(bank_switch_scale=2.0)[1]
        loss = [L.frequencies(cell, [(gen, 15, 1e10)])[1]['off_state_ff'] for gen in (self.gen, wide)]
        self.assertGreater(loss[1], 1.2 * loss[0])

    def test_another_size_of_the_same_cell(self):
        cell = cell_of(self.project)
        p = copy.deepcopy(self.project)
        for key, k in (('L_scale', .5), ('bank_cap_scale', 2.0)):
            p['parameters'][key] = p['parameters'][key] * k
        out = L._scaled(cell[L.VIEW]['scan'], p)
        self.assertAlmostEqual(out['l_h'] / L_H, .5)
        self.assertAlmostEqual(out['on_f']['main'] / ON, 2)
        self.assertAlmostEqual(out['off_f']['main'] / OFF, 2)

    def test_one_repeated_cell_per_unit(self):
        for style in ('replicate', 'replicate_mcap'):
            with self.subTest(style):
                arrays = L.Arrays(design(style)[1])
                units = L.sort_elements(arrays, L.estimate(arrays.folder))[0]
                self.assertEqual(len(arrays.units['main'][3]), 8 if style == 'replicate' else 1)
                self.assertAlmostEqual(units['main', 3] / units['main', 0], 8, delta=.5)

    def test_every_structure(self):
        for family, variant in (('hegazi', 'tail'), ('murphy', 'cmos'), ('lim', 'inverse_f'), ('du', 'autotracking'), ('guo', 'wideband')):
            with self.subTest(family):
                gen = design(family=family, variant=variant)[1]
                units, places, unused = L.sort_elements(L.Arrays(gen), L.estimate(gen))
                self.assertTrue(all(units.get(('main', k)) for k in range(4)))
                self.assertEqual((places, unused), ({}, []))

    def test_the_array_on_its_own(self):
        cell = cell_of(self.project)
        s = {'codes': [0, 15], 'c_ff': {0: 590.0, 15: 135.0}, 'q': {0: 40.0, 15: 8.0}, 'cmax_ff': 590.0, 'cmin_ff': 135.0,
             'c_ratio': 590 / 135, 'dc_lsb_ff': 30.3, 'q_min': 8.0, 'q_max': 40.0, 'q_ratio': 5.0}
        out = L.bank_summary(cell, self.gen, BINARY, s)
        self.assertLess(out['c_ratio'], s['c_ratio'])
        self.assertEqual((out['cmax_ff'], out['q'][0], out['pre_layout']['c_ratio']), (590.0, 40.0, s['c_ratio']))
        self.assertGreater(out['q'][15], 8.0)
        self.assertIs(L.bank_summary({}, self.gen, BINARY, s), s)

    def test_without_an_estimate(self):
        cell = {'family': 'class_b', 'variant': 'cmos', 'pdk': 'demo_a'}
        self.assertIsNone(L.attach(cell, self.project, None))
        self.assertNotIn(L.VIEW, cell)
        L.note_scan(cell, self.project, scan(ON), scan(OFF))
        self.assertEqual(L.frequencies(cell, [(self.gen, 0, 1e10)]), (None, None))
        self.assertEqual(L.frequency(cell, self.gen, 0, 1.23e10), 1.23e10)
        self.assertEqual(set(cell), {'family', 'variant', 'pdk'})

    def test_a_corner_scan_is_not_the_tank(self):
        cell = cell_of(self.project)
        had = copy.deepcopy(cell[L.VIEW]['scan'])
        hot = copy.deepcopy(self.project)
        hot['parameters']['temp_c'] = 80
        L.note_scan(cell, hot, scan(2 * ON), scan(OFF))
        self.assertEqual(cell[L.VIEW]['scan'], had)


class Annotated(unittest.TestCase):
    """The file a layout gives: the same calculation, other elements."""

    @classmethod
    def setUpClass(cls):
        cls.project, cls.gen = design()
        cls.width = E.Hierarchy.of(cls.gen).size('CT_MAIN/IB3/MSW', 'w')

    def inner(self, bit=3, fixed=1e-15, per_um=2e-16):
        w = E.Hierarchy.of(self.gen).size('CT_MAIN/IB%d/MSW' % bit, 'w')
        return E.follow('b%d' % bit, 'C', ['CT_MAIN/IB%d/BOT_P' % bit, 'CT_MAIN/IB%d/BOT_N' % bit], 'CT_MAIN/IB%d/MSW' % bit, 'w', w, per_um,
                        fixed, 'annotated')

    def const(self, ident, a, b, value=2e-14, kind='C'):
        return {'id': ident, 'type': kind, 'nodes': [a, b], 'value': value, 'source': 'annotated'}

    def tank(self, rows, tank=None, gen=None, **more):
        return L.tank_of(cell_of(self.project, given(context(rows, tank, **more))), gen or self.gen)

    def test_it_replaces_the_general_one_and_follows_the_switch(self):
        for scale in (1.0, .8):
            gen = design(bank_switch_scale=self.project['parameters'].get('bank_switch_scale', 1.0) * scale)[1]
            w = E.Hierarchy.of(gen).size('CT_MAIN/IB3/MSW', 'w')
            record = self.tank([self.inner()], gen=gen)['record']
            self.assertEqual(record['inner_nodes_ff']['main'][:3], [0.0] * 3)
            self.assertAlmostEqual(record['inner_nodes_ff']['main'][3], 1.0 + .2 * w, delta=.01)

    def test_wiring_sits_where_its_node_is(self):
        rows = [self.const('a', 'CT_MAIN/IB3/P', 'VSS'), self.const('b', 'CT_MAIN/IB3/N', '0'), self.const('c', 'GM_N/DP', 'GM_N/DN', 5e-15),
                self.const('d', 'OUTP', 'OUTN', 3e-15)]
        tank = self.tank(rows, tank_section())
        self.assertEqual([round(x * 1e15, 3) for x in tank['wiring_f']], [0, 0, 0, 10.0, 8.0])
        self.assertEqual((tank['core'], tank['banks'][0]['tap']), (4, [0, 1, 2, 3]))
        self.assertEqual([round(x * 1e15, 3) for x in self.tank(rows)['wiring_f']], [18.0])
        inside = L.predict(tank, 1e10, {'main': 0})
        self.assertGreater(inside, L.predict(self.tank(rows), 1e10, {'main': 0}))

    def test_what_is_not_used_is_said(self):
        rows = [self.const('r', 'CT_MAIN/IB3/P', 'CT_MAIN/P', 1.0, 'R'), self.const('m', 'CT_MAIN/IB3/BOT_P', 'CT_MAIN/IB3/P'),
                self.const('s', 'VDD', 'VSS')]
        rows[0]['nodes'] = ['CT_MAIN/IB3/BOT_P', 'VSS']
        note, = self.tank(rows)['record']['notes']
        self.assertIn('2 elements left out', note)
        self.assertIn('only capacitors are used', note)

    def test_an_array_of_other_units(self):
        section = tank_section()
        section['taps'][3]['bit'] = 4
        tank = self.tank([self.inner()], section)
        self.assertEqual(len(tank['taps']), 1)
        self.assertIn('taken at the core', tank['record']['notes'][0])

    def test_the_contacts_are_not_counted_twice_in_silence(self):
        gen = folder() / 'gen'
        shutil.copytree(self.gen, gen)
        write_json(gen / 'manifest.json', dict(read_json(gen / 'manifest.json'), pre_layout_models={'applied': True}))
        plain, less = (sum(r['value'] for r in L.estimate(g) if r['id'].endswith('gate')) for g in (self.gen, gen))
        self.assertAlmostEqual(less / plain, (L.TO_GATE - L.CONTACTS) / L.TO_GATE)       # the general one leaves its part out
        rows = [self.const('g', 'CT_MAIN/IB3/BOT_P', 'CT_MAIN/IB3/SWG', 7e-15), self.inner()]
        self.assertIn('up to 7.0 fF', self.tank(rows, gen=gen, includes=['contact_gate'])['record']['notes'][0])
        self.assertNotIn('notes', self.tank(rows, gen=gen, includes=['metal'])['record'])
        self.assertNotIn('notes', self.tank(rows, includes=['contact_gate'])['record'])

    def test_supply_and_control_nets_are_at_rest(self):
        rows = [self.const('g', 'CT_MAIN/IB3/BOT_P', 'VDD', 6e-15), self.const('h', 'CT_MAIN/IB3/BOT_N', 'CT_MAIN/IB3/SWG', 6e-15),
                self.const('i', 'MAIN<3>', 'CT_MAIN/IB3/SWG'), self.const('j', 'VDC', 'VDD'), self.const('k', 'C0/p', 'VDC'),
                self.const('l', 'C0/n', 'VSS')]
        record = self.tank(rows)['record']
        self.assertEqual((record['inner_nodes_ff']['main'], record['wiring_ff']), ([0.0, 0.0, 0.0, 3.0], 10.0))
        self.assertNotIn('notes', record)

    def test_the_fixed_capacitor_is_a_contact_point(self):
        section = tank_section((5.0, 4.5, 4.0, 3.5, 6.0, 5.5))
        section['taps'].append({'net': 'C0', 'slot': 'fixed_cap'})
        tank = self.tank([self.const('a', 'C0/p', 'C0/n')], section)
        self.assertEqual([round(x * 1e15, 3) for x in tank['wiring_f']], [0, 0, 0, 0, 0, 20.0])

    def test_a_device_far_from_its_reference(self):
        size = E.Hierarchy.of(self.gen).size('CT_MAIN/IB3/INV/MP', 'w')
        rows = [E.follow('x', 'C', ['CT_MAIN/IB3/SWG', 'VDD'], 'CT_MAIN/IB3/INV/MP', 'w', size * k, 1e-16, source='annotated') for k in (1.1, 2)]
        self.assertNotIn('notes', self.tank(rows[:1])['record'])
        self.assertIn('CT_MAIN/IB3/INV/MP were taken at another size (now x0.50)', self.tank(rows[1:])['record']['notes'][0])

    def test_fields_that_are_not_applied_are_refused(self):
        row = {'id': 'a', 'type': 'C', 'nodes': ['x', 'y'], 'value': 1e-15, 'source': 'annotated'}
        self.assertTrue(L.check_context(context([row], corrections=[], devices=[])))
        for doc in (context([dict(row, coupled=True)]), context([row], corrections=[{'source': 'unshielded'}]),
                    context([row], devices=[{'instance': 'x', 'ad': 1e-13}])):
            with self.assertRaisesRegex(L.ContextError, 'coupled / corrections / devices'):
                L.check_context(doc)

    def test_a_file_that_is_refused(self):
        good = context([self.inner()], tank_section())
        L.check_context(good, 'class_b/cmos', 'demo_a')
        bad_matrix = copy.deepcopy(good)
        bad_matrix['tank']['l_diff_h'].pop()
        no_core = copy.deepcopy(good)
        no_core['tank']['taps'].pop(), no_core['tank']['l_diff_h'].pop(), [r.pop() for r in no_core['tank']['l_diff_h']]
        with self.assertRaisesRegex(L.ContextError, 'measure layout-context --elements'):
            L.check_context({k: v for k, v in good.items() if k not in ('structure', 'pdk')})       # as an extraction names its nets
        for name, doc in {'schema': dict(good, schema='x'), 'structure': dict(good, structure='du/autotracking'), 'pdk': dict(good, pdk='other'),
                          'elements': dict(good, elements=None), 'matrix': bad_matrix, 'core': no_core}.items():
            with self.subTest(name), self.assertRaises(L.ContextError):
                L.check_context(doc, 'class_b/cmos', 'demo_a')


class Setting(unittest.TestCase):
    """Taken when the design starts, kept with the task."""

    def setUp(self):
        self.task = folder()
        write_json(self.task / 'task.json', {'schema': 'vco.task.v2', 'spec': {'pdk': 'demo_a', 'center_hz': 1e10}})

    def state(self):
        return steps._state(self.task / 'design')['task']

    def file(self, **more):
        path = folder() / 'ctx.json'
        write_json(path, dict(context([]), **more))
        return path

    def init(self, **kw):
        return steps.init(self.task, **dict({'family': 'class_b', 'variant': 'cmos'}, **kw))

    def test_on_for_a_new_task(self):
        self.init()
        self.assertEqual(self.state()['layout_estimate'], {'source': 'estimate'})

    def test_off_leaves_no_trace(self):
        self.init(cell_options={'layout_estimate': False})
        self.assertFalse({'layout_estimate', 'cell_options'} & set(self.state()))

    def test_a_file(self):
        path = self.file()
        self.init(variant=None, layout_context=path)
        task = self.state()
        self.assertEqual((task['variant'], task['layout_estimate']['source'], task['layout_estimate']['path']), ('cmos', 'annotated', str(path)))

    def test_refused(self):
        for name, kw in {'structure': dict(family='du', variant='autotracking', layout_context=self.file()),
                         'variant': dict(variant='nmos', layout_context=self.file()), 'open structure': dict(family=None, variant=None, layout_context=self.file()),
                         'pdk': dict(layout_context=self.file(pdk='other')), 'no file': dict(layout_context=self.task / 'none.json')}.items():
            with self.subTest(name), self.assertRaises(steps.StepRefused):
                self.init(**kw)
            self.assertFalse((self.task / 'design').exists())

    def test_given_again(self):
        path, other = self.file(), self.file(note='other')
        have = L.setting({}, path)
        self.assertTrue(L.unchanged(have, {}))
        self.assertTrue(L.unchanged(have, {}, path))
        self.assertFalse(L.unchanged(have, {}, other))
        self.assertFalse(L.unchanged(None, {'layout_estimate': True}))
        self.assertTrue(L.unchanged(None, {'layout_estimate': False}))
        self.assertTrue(L.unchanged({'source': 'estimate'}, {'layout_estimate': True}))

    def test_the_command_line(self):
        run = lambda *a: subprocess.run([sys.executable, 'run_autodesign.py', 'run', '--task', str(self.task), '--family', 'class_b', '--variant', 'cmos',
                                         '--until', 'spec', *a], cwd=ROOT, capture_output=True, text=True)
        out = run('--layout-context', str(self.file(structure='du/autotracking')))
        self.assertEqual(out.returncode, 2, out.stderr)
        self.assertIn('the layout context is for du/autotracking', out.stderr + out.stdout)
        self.assertFalse((self.task / 'design').exists())
        self.init(cell_options={'layout_estimate': False})
        out = run('--set', 'cell.layout_estimate=true')
        self.assertEqual(out.returncode, 2, out.stderr)
        self.assertIn('taken when the design starts', out.stderr + out.stdout)


class Records(unittest.TestCase):
    def test_measured_and_judged(self):
        e = {'f_lo_hz': 8e9, 'f_hi_hz': 11e9, 'center_hz': 9.5e9, 'tr_pct': 31.6}
        self.assertEqual(L.measured(e), e)
        self.assertIsNone(L.summary(e))
        pre = L.band([7.4e9, 12.4e9])
        e.update(pre_layout=pre, layout_estimate={'source': 'estimate', 'off_state_ff': 55.0, 'l_h': 1.0},
                 pvt={'band': dict(L.band([8.5e9, 10.9e9]), pre_layout=L.band([8e9, 11.9e9]))})
        self.assertEqual(L.measured(e), pre)
        out = L.summary(e)
        self.assertEqual((out['source'], out['typical']['tr_pct'], out['typical']['pre_layout']), ('estimate', 31.6, pre))
        self.assertAlmostEqual(out['guaranteed']['tr_pct'], 24.74, places=2)


if __name__ == '__main__':
    unittest.main()
