"""The table of parasitic elements (vco_studio/measure/elements.py)."""
import copy
import tempfile
import unittest
from pathlib import Path

from vco_studio.kernel.catalog import default_project
from vco_studio.kernel.generator import generate
from vco_studio.measure import elements as E


TMP = tempfile.TemporaryDirectory()


def tearDownModule():
    TMP.cleanup()


def design_of(style='scaled', switch=1.0):
    p = default_project('class_b', 'cmos', 'demo_a')
    p['bank_style'] = style
    p['parameters']['bank_switch_scale'] = switch
    folder = Path(tempfile.mkdtemp(dir=TMP.name)) / 'gen'
    generate(p, folder)
    return E.Hierarchy.of(folder)


def row(**more):
    out = E.follow('CT_MAIN/IB3/p.gnd', 'C', ['CT_MAIN/IB3/BOT_P', 'VSS'], 'CT_MAIN/IB3/MSW', 'w', 100.0, 1.5e-16, source='annotated')
    out.update(more)
    return out


class Table(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.design = design_of()

    def test_the_value_follows_the_device(self):
        size = self.design.size('CT_MAIN/IB3/MSW', 'w')
        now = E.at_design([row(), dict(row(), id='const', scale=None)], self.design)
        self.assertAlmostEqual(now[0]['value'], 1.5e-16 * size, delta=1e-20)
        self.assertEqual(now[1]['value'], row()['value'])
        E.check(now, self.design)
        wide = E.at_design(now, design_of(switch=2.0))
        self.assertAlmostEqual(wide[0]['value'] / now[0]['value'], design_of(switch=2.0).size('CT_MAIN/IB3/MSW', 'w') / size)

    def test_nets_through_the_hierarchy(self):
        h = self.design
        self.assertEqual(h.net('CT_MAIN/IB3/P'), 'OUTP')
        self.assertEqual(h.net('CT_MAIN/IB3/VSS'), 'VSS')
        self.assertEqual(h.net('CT_MAIN/IB3/BOT_P'), 'ICT/IB3/BOT_P')
        self.assertEqual(h.net('CT_MAIN/MAIN<3>'), 'MAIN_B3')
        self.assertEqual(h.net('GM_N/DP'), 'OUTP')
        self.assertEqual(h.shown_net('ICT/IB3', 'BOT_P'), 'CT_MAIN/IB3/BOT_P')
        self.assertEqual(h.shown('ICT/IB3/M0'), 'CT_MAIN/IB3/MSW')
        self.assertEqual(h.local('ICT/IB3', 'OUTP'), 'P')
        self.assertIsNone(h.local('ICT/IB3', 'ICT/IB2/BOT_P'))

    def test_what_is_refused(self):
        bad = {'type': 'L', 'nodes': ['VSS', 'VSS'], 'value': float('nan'), 'source': 'guess', 'scale': {'param': 'w'}}
        for key, value in bad.items():
            with self.subTest(key), self.assertRaises(E.ElementError):
                E.check([row(**{key: value})])
        with self.assertRaisesRegex(E.ElementError, 'fixed \\+ per_unit x ref'):
            E.check([row(value=1e-12)])
        with self.assertRaisesRegex(E.ElementError, 'twice'):
            E.check([row(), row()])
        for change in ({'nodes': ['CT_MAIN/IB3/NOPE', 'VSS']}, {'nodes': ['CT_MAIN/IB9/BOT_P', 'VSS']},
                       {'scale': dict(row()['scale'], instance='CT_MAIN/IB3/C3x')}):
            with self.subTest(change), self.assertRaises(E.ElementError):
                E.check([row(**change)], self.design)

    def test_added_to_the_netlist(self):
        text = 'subckt %s N P SW VDD VSS\nM0 (BOT_N SWG BOT_P VSS) x\nends %s\n'
        text = ''.join(text % (n, n) for n in ('CT_R3B2_main', 'CT_R3B3_main')) + 'subckt %s OUTP\nends %s\n' % ((self.design.graph['name'],) * 2)
        rows = [row(), row(id='x', nodes=['CT_MAIN/IB3/BOT_P', 'CT_MAIN/IB3/BOT_N'], scale=None), row(id='w', nodes=['CT_MAIN/IB3/P', 'VSS'], scale=None),
                row(id='0', nodes=['CT_MAIN/IB2/BOT_P', '0'], scale=None), row(id='r', type='R', nodes=['OUTP', 'OUTN'], value=5.0, scale=None)]
        out = E.add_to_netlist(text, rows, self.design)
        b2, b3, top = (out.split('ends %s' % n)[0].splitlines() for n in ('CT_R3B2_main', 'CT_R3B3_main', self.design.graph['name']))
        self.assertIn('Cpar0 (BOT_P 0) capacitor c=1.5e-14', b2)
        self.assertEqual([x.split(' capacitor')[0] for x in b3[-2:]], ['Cpar0 (BOT_P BOT_N)', 'Cpar1 (BOT_P VSS)'])
        self.assertEqual({x.split(') ')[0] for x in top[-2:]}, {'Rpar0 (OUTP OUTN', 'Cpar1 (OUTP VSS'})
        between = [row(nodes=['CT_MAIN/IB3/BOT_P', 'CT_MAIN/IB2/BOT_P'], scale=None)]
        with self.assertRaisesRegex(E.ElementError, 'does not reach'):
            E.add_to_netlist(text, between, self.design)
        left_out = []
        self.assertEqual((E.add_to_netlist(text, between, self.design, left_out), left_out), (text, [between[0]['id']]))

    def test_a_cell_used_several_times(self):
        design = design_of('replicate')
        paths = list(design.paths('CT_R3U_main'))
        self.assertEqual(len(paths), 15)
        rows = [row(id=p, nodes=[design.shown_net(p, 'BOT_P'), 'VSS'], scale=None) for p in paths]
        text = 'subckt CT_R3U_main N P\nends CT_R3U_main\n'
        self.assertEqual(E.add_to_netlist(text, rows, design).count('Cpar'), 1)
        with self.assertRaisesRegex(E.ElementError, 'different elements'):
            E.add_to_netlist(text, rows[1:], design)
        other = copy.deepcopy(rows)
        other[0]['value'] *= 2
        with self.assertRaises(E.ElementError):
            E.add_to_netlist(text, other, design)


if __name__ == '__main__':
    unittest.main()
