"""Logic circuits: one NMOS / PMOS pair for every inverter (module ``logic``) and the inverter sizes per module
(``logic_sizes``). Cell names here are invented."""
import fixture_env  # noqa: F401 - use only the shipped synthetic binding
from fixture_env import needs_packs
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path

from vco_studio.kernel import catalog, logic, modules
from vco_studio.kernel.generator import make_graph
from test_array_scaling import fixture_binding


def project(family='lim', **extra):
    return dict(catalog.default_project(family), **extra)


def graph_of(p):
    graph, resolved = make_graph(copy.deepcopy(p))
    return graph, resolved['binding']


def width(row):
    p = row[1]
    return p['w'] * p.get('nf', 1) * p.get('m', 1)


class LogicSizeTests(unittest.TestCase):
    def test_validation(self):
        self.assertEqual(logic.settings({}), {})
        self.assertEqual(logic.settings({'logic_sizes': {'array': {'nmos': {'w': '1u', 'nf': '2'}, 'pmos': {}}}}),
                         {'array': {'nmos': {'w': 1e-6, 'nf': 2}}})
        for bad in ({'gm': {}}, {'array': {'npn': {'w': 1}}}, {'array': {'nmos': {'area': 1}}},
                    {'array': {'nmos': {'nf': 1.5}}}, {'array': {'nmos': {'bits': 'half'}}}, {'array': {'nmos': {'w': -1}}}):
            with self.assertRaises(ValueError):
                logic.settings({'logic_sizes': bad})

class LogicBindingTests(unittest.TestCase):
    def test_plain_devices_are_guessed_from_the_name(self):
        names = ['nlvt_foo', 'nsvt_foo', 'nsvt_foo_rf', 'nulvt_foo', 'psvt_foo', 'plvt_foo', 'psvt_foo_rf']
        found = modules.guess({name: ['symbol'] for name in names})['logic']
        self.assertEqual(found, {'nmos': 'nsvt_foo', 'pmos': 'psvt_foo'})
        without = modules.guess({name: ['symbol'] for name in names if 'svt' not in name})['logic']
        self.assertEqual(without, {'nmos': 'nlvt_foo', 'pmos': 'plvt_foo'})

class LogicCdlTests(unittest.TestCase):
    def test_the_reference_cdl_has_the_fingers_of_a_logic_device(self):
        from vco_studio.kernel.bank_device import cdl_parameters
        # a master whose CDL line is one finger with M = fingers x multiplier may serve any module
        inst = {'role': 'nmos', 'binding_role': 'nmos@logic', 'parameters': {'w': 1e-6, 'l': 6e-8, 'nf': 4, 'm': 2}}
        self.assertEqual(cdl_parameters(inst)['total_m'], 8)
        self.assertEqual(cdl_parameters({'parameters': {'c': 1e-15, 'm': 2}}), {'c': 1e-15, 'm': 2})


if __name__ == '__main__':
    unittest.main()
