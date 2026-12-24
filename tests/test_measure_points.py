"""Measurement points of the measure layer (vco_studio/measure/points.py): reading a generated testbench, filling a
point from the design, sweeps, labels and the cache key."""
import fixture_env  # noqa: F401
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import measure_fakes as F  # noqa: E402
from vco_studio.measure import points as P  # noqa: E402

TB = '''simulator lang=spectre
parameters VDD=1 VDC=0.54
parameters VDDB=1.05
parameters MAIN_CODE=10
DUT (OUTN OUTP VDC VDD 0 VDDB) VCO
opts options temp=55 tnom=27 reltol=0.0001 save=selected
'''
TOOL = {'tool': 'vco-tb-generator', 'version': '1.5.0', 'commit': 'abc'}


def norm(point, **facts):
    return P.normalize(point, F.facts(**facts), F.defaults)


class Testbench(unittest.TestCase):
    def test_parameters_and_temperature_of_a_generated_testbench(self):
        self.assertEqual(P.tb_parameters(TB), {'VDD': 1, 'VDC': 0.54, 'VDDB': 1.05, 'MAIN_CODE': 10})
        self.assertIsInstance(P.tb_parameters(TB)['MAIN_CODE'], int)
        self.assertEqual(P.tb_temperature(TB), 55.0)
        self.assertIsNone(P.tb_temperature('simulator lang=spectre\n'))
        self.assertEqual(P.code_variable('main'), 'MAIN_CODE')


class Normalize(unittest.TestCase):
    def test_an_empty_point_is_the_design_at_its_own_code(self):
        got = norm({})
        self.assertEqual(got['state'], {'main': 10, 'aux': 8, 'bias': {'VDC': 0.54}})
        self.assertEqual(got['condition'], {'process': 'tt', 'temp_c': 27.0, 'supplies': {'VDD': 1.0, 'VDDB': 1.0}, 'corner': '',
                                            'sample': None})
        self.assertEqual((got['params'], got['f_hz'], got['label']), ({}, None, None))

    def test_what_a_state_leaves_out_follows_the_main_code(self):
        got = norm({'state': {'main': 0}})
        self.assertEqual(got['state'], {'main': 0, 'aux': 3, 'bias': {'VDC': 0.5}})
        self.assertEqual(got['label'], 'min')
        got = norm({'state': {'main': 15, 'aux': 2, 'bias': {'VDC': 0.61}}})
        self.assertEqual(got['state'], {'main': 15, 'aux': 2, 'bias': {'VDC': 0.61}})
        self.assertEqual(got['label'], 'max')
        self.assertEqual(norm({'state': {'main': 8}})['label'], 'mid')
        self.assertEqual(norm({'state': {'main': 8}, 'label': 'centre'})['label'], 'centre')

    def test_condition_and_parameters(self):
        got = norm({'condition': {'process': 'SS', 'temp_c': 80, 'supplies': {'VDD': 0.95}, 'corner': 'H1'},
                    'params': {'VCO_F0_REF': '9200000000', 'X': 1.5}, 'f_hz': 9.2e9})
        self.assertEqual(got['condition'], {'process': 'ss', 'temp_c': 80.0, 'supplies': {'VDD': 0.95, 'VDDB': 1.0}, 'corner': 'H1',
                                            'sample': None})
        self.assertEqual(got['params'], {'VCO_F0_REF': 9200000000, 'X': 1.5})
        self.assertEqual(got['f_hz'], 9.2e9)

    def test_sweeps(self):
        got = norm({'state': {'main': 10, 'aux': 'all'}})
        self.assertEqual(got['state']['aux'], list(range(16)))
        self.assertEqual(P.swept(got, F.facts()), ['aux'])
        states = P.state_rows(got, F.facts())
        self.assertEqual(len(states), 16)
        self.assertEqual(states[3], {'main': 10, 'aux': 3, 'bias': {'VDC': 0.54}})
        got = norm({'state': {'main': 'all'}})
        self.assertEqual((got['label'], got['state']['aux']), ('all', 8))        # no single main code: the design's own aux
        self.assertEqual(norm({'state': {'main': [0, 15]}})['label'], None)

    def test_errors(self):
        for bad in ({'state': {'coarse': 1}}, {'state': {'main': 16}}, {'state': {'main': 1.5}}, {'state': {'main': True}},
                    {'state': {'main': []}}, {'state': {'bias': {'VTUNE': 0.5}}}, {'condition': {'supplies': {'VCC': 1}}},
                    {'condition': {'vdd_pct': -5}}, {'params': {'bad name': 1}}, {'codes': [1]},
                    {'state': {'bias': {'VDC': float('nan')}}}, {'condition': {'temp_c': 'hot'}}):
            with self.assertRaises(P.PointError, msg=str(bad)):
                norm(bad)


class Key(unittest.TestCase):
    def key(self, point, test='OSC_PN', fidelity='design', tool=TOOL, facts=None, **kw):
        facts = facts or F.facts()
        return P.cache_key(facts, test, P.normalize(point, facts, F.defaults), fidelity, tool, **kw)

    def test_the_same_point_has_the_same_key(self):
        base = self.key({})
        self.assertRegex(base, r'^[0-9a-f]{64}$')
        self.assertEqual(self.key({'state': {'main': 10}}), base)
        self.assertEqual(self.key({'state': {'main': 10, 'aux': 8, 'bias': {'VDC': 0.54}},
                                   'condition': {'process': 'tt', 'temp_c': 27, 'supplies': {'VDDB': 1, 'VDD': 1.0}}}), base)
        # the names of a point are not part of its identity
        self.assertEqual(self.key({'label': 'centre', 'condition': {'corner': 'NOM'}}), base)

    def test_what_changes_the_simulated_input_changes_the_key(self):
        base = self.key({})
        others = [self.key({'state': {'main': 9}}), self.key({'state': {'aux': 7}}), self.key({'state': {'bias': {'VDC': 0.55}}}),
                  self.key({'condition': {'temp_c': 80}}), self.key({'condition': {'process': 'ss'}}),
                  self.key({'condition': {'supplies': {'VDD': 0.95}}}), self.key({'params': {'X': 1}}), self.key({'f_hz': 9e9}),
                  self.key({}, test='OSC_HB'), self.key({}, fidelity='delivery'), self.key({}, tool=dict(TOOL, version='1.5.1')),
                  self.key({}, tool=dict(TOOL, commit='def')), self.key({}, backend='maestro'), self.key({}, view='extracted'),
                  self.key({}, extra={'offsets_hz': [1e6]}), self.key({}, facts=F.facts(design_id='f' * 64)),
                  self.key({'state': {'aux': [7, 8]}})]
        self.assertEqual(len(set(others + [base])), len(others) + 1)


if __name__ == '__main__':
    unittest.main()
