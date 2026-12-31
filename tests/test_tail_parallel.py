"""The parallel tail-resistor array (one resistor in series with one switch per bit), scaling direction and second
base value, placeholder model names, series-expanded resistors in a native netlist, magnet symbols without a layout."""

import fixture_env  # noqa: F401 - use only the shipped synthetic binding
from fixture_env import needs_packs
import copy
import json
import math
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vco_studio.kernel import (array_scaling, catalog, generator, naming, native, passive_select, pdkparams, schematic,
                               tailres)
from test_tail_array import binding, cells, separate_binding


def project(devices=None, **option):
    p = catalog.default_project('murphy', 'cmos', devices or binding())
    tailres.set_option(p, 'on')
    p['tail_r'].update(option)
    return p


class ParallelArray(unittest.TestCase):
    def test_noise_of_the_branches_belongs_to_the_array(self):
        from vco_studio.kernel.noise import group_of
        for device in ('R2_0', 'MSW1', 'I0.MN'):
            self.assertEqual(group_of('DUT.RTAIL_N.' + device), 'resistor(RTAIL_N)')

class ScalingDirection(unittest.TestCase):
    def test_settings_round_trip_and_refuse_nonsense(self):
        for setting in ({'param': 'l', 'value': 1e-6, 'direction': 'up', 'second': {'param': 'm', 'value': 2.0}},
                        {'second': {'param': 'm', 'value': 2.0}}, {'param': 'l', 'value': 1e-6}):
            row = array_scaling.options({'array_scaling': {'array': {'res': setting}}})['array']['res']
            self.assertEqual(row.record(), setting)
        for bad in ({'param': 'l', 'value': 1e-6, 'direction': 'left'}, {'second': {'param': 'm'}, 'direction': 'up'},
                    {'second': {'param': 'm', 'value': 1.5}}, {'second': {'param': 'm', 'other': 1}}):
            with self.assertRaises(ValueError):
                array_scaling.options({'array_scaling': {'array': {'res': bad}}})

    def test_automatic_direction(self):
        for slot, param, chain, want in (('res', 'l', False, 'down'), ('res', 'r', False, 'down'), ('res', 'w', False, 'up'),
                                         ('res', 'l', True, 'up'), ('cap', 'l', False, 'up'), ('switch', 'nf', False, 'up')):
            self.assertEqual(array_scaling.automatic_direction(slot, param, chain), want)

    def test_second_base_value_is_the_bit_zero_count(self):
        p = catalog.default_project('class_b', 'nmos', binding())
        p['array_scaling'] = {'array': {'switch': {'param': 'nf', 'value': 4, 'second': {'param': 'm', 'value': 2}}}}
        graph, _ = generator.make_graph(p)
        cell = next(c for c in graph['subcircuits'] if c['name'] == array_scaling.bank_cells(graph, 'main')[0])
        switch = next(i for i in cell['instances'] if i['role'] == 'nmos')
        self.assertEqual((switch['parameters']['nf'], switch['parameters']['m']), (4, 2))


class ModelNames(unittest.TestCase):
    CDF = {'model': {'type': 'string', 'default': 'demo_res'}, 'macro': {'type': 'string', 'default': 'iPar("model")'}}

    def test_placeholder_component_name_is_not_a_model(self):
        model = pdkparams.component_model
        self.assertEqual(model({'componentName': 'demo_cap'}, self.CDF), 'demo_cap')
        self.assertEqual(model({'componentName': 'subcircuit'}, self.CDF, 'cell'), 'demo_res')
        self.assertEqual(model({'componentName': 'subcircuit'}, {}, 'cell'), 'cell')
        self.assertEqual(model({'componentName': 'nil'}, self.CDF), 'demo_res')
        loop = {'macro': {'default': 'iPar("model")'}, 'model': {'default': 'iPar("macro")'}}
        self.assertEqual(model({'componentName': 'subcircuit'}, loop, 'cell'), 'cell')

class SeriesExpansion(unittest.TestCase):
    ROLES = {'roles': {'res': {'library': 'pdk', 'cell': 'res', 'model': 'demo_res', 'terminals': {'p': 'A', 'n': 'B'},
                               'netlist_terminal_order': ['p', 'n'], 'netlist_parameter_map': {'l': 'l'},
                               'parameter_map': {'l': 'l'}}}}
    GRAPH = {'name': 'probe', 'ports': [{'name': 'P'}, {'name': 'N'}],
             'instances': [{'name': 'RBP', 'role': 'res', 'nodes': {'p': 'P', 'n': 'N'}, 'parameters': {'l': 1e-6}}]}

    def check(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'netlist'
            path.write_text('// Cell name: Probe\n' + text)
            return native.verify_netlist(path, self.GRAPH, self.ROLES, {'probe': 'Probe'})

    def test_a_chain_of_segments_is_the_one_resistor_of_the_schematic(self):
        self.assertEqual(self.check('RBP_1 (P RBP_1_int) demo_res l=1u\nRBP_2 (RBP_1_int N) demo_res l=1u\n')['instances'], 1)
        # terminals written the other way round inside the chain
        self.check('RBP_1 (P RBP_1_int) demo_res l=1u\nRBP_2 (RBP_2_int RBP_1_int) demo_res l=1u\n'
                   'RBP_3 (RBP_2_int N) demo_res l=1u\n')

    def test_anything_else_is_still_refused(self):
        for text in ('RBP_1 (P x) demo_res l=1u\nRBP_2 (y N) demo_res l=1u\n',                       # open
                     'RBP_1 (P N) demo_res l=1u\nRBP_2 (P N) demo_res l=1u\n',                       # parallel
                     'RBP_1 (P x) demo_res l=1u\nRBP_2 (x N) demo_res l=2u\n',                       # different parts
                     'RBP_1 (P x) demo_res l=2u\nRBP_2 (x N) demo_res l=2u\n',                       # wrong length
                     'RBP_1 (P x) demo_res l=1u\nRBP_2 (x N) demo_res l=1u\nC1 (x N) capacitor c=1f\n'):   # tapped
            with self.assertRaises(RuntimeError):
                self.check(text)


class TotalSizeInCdl(unittest.TestCase):
    """The auCdl netlister writes the size of the whole resistor, not of one segment."""

    def line(self, mapping=None, **fixed):
        from vco_studio.kernel import lvs_cdl
        role = {'model': 'rmod', 'cell': 'rmod', 'cdl': {'model': 'rmod', 'terminal_order': ['p', 'n'],
                                                      'parameters': dict({'l': 'l', 'w': 'w', 'm': 'm'}, **(mapping or {}))}}
        inst = {'name': 'R0', 'role': 'res', 'nodes': {'p': 'A', 'n': 'B'}, 'parameters': {'l': 1e-5, 'w': 1e-6, 'm': 1.0}}
        if fixed:
            inst['cdf_fixed'] = fixed
        graph = {'name': 'G', 'ports': [{'name': 'A'}, {'name': 'B'}], 'instances': [inst], 'subcircuits': []}
        text = lvs_cdl.build(graph, {'roles': {'res': role}}, 'T')['text']
        return next(l for l in text.splitlines() if l.startswith('XR0'))

    def test_segments_multiply_length_or_width(self):
        self.assertIn('l=10u w=1u m=1', self.line())
        self.assertIn('l=10u w=1u m=1', self.line(segments='1'))
        self.assertIn('l=20u w=1u m=1', self.line(segments='2'))
        self.assertIn('l=20u w=1u m=1', self.line(segments='2', connection='Series'))
        self.assertIn('l=10u w=2u m=1', self.line(segments='2', connection='Parallel'))

    def test_a_mapping_that_writes_the_count_keeps_one_segment(self):
        self.assertIn('l=10u', self.line({'segs': 'segments'}, segments='2'))


class GroundPinName(unittest.TestCase):
    def test_gnd_is_the_pin_of_an_inductor_cell_only(self):
        from vco_studio.kernel import lvs_cdl
        def problems(suffix, port):
            names = {'top': 'T', 'naming': 'v2', 'instances': [{'packaged': 'X1', 'cell': suffix}], 'cells': [
                {'suffix': '', 'ports': ['VSS']}, {'suffix': suffix, 'ports': ['P1', port]}]}
            names['nets'] = [{'path': 'X1', 'name': n, 'cell': suffix} for n in ('P1', port)]
            text = '.SUBCKT T VSS\n.ENDS\n.SUBCKT T_%s P1 %s\n.ENDS\n' % (suffix, port)
            return [p for p in lvs_cdl.verify_names(text, names)['differences'] if 'invalid v2 nets' in p]
        self.assertEqual(problems('IND_TANK', 'GND'), [])
        self.assertEqual(len(problems('GM', 'GND')), 1)


class MagnetSymbols(unittest.TestCase):
    def prepare(self, switches, split):
        p = catalog.default_project('class_b', 'nmos', binding())
        if switches is not None:
            p['magnetics'] = {'L_TANK': {'class': 'inductor', 'structure': 'differential_inductor',
                                         'pgs': {'enabled': switches[0]}, 'ring': {'enabled': switches[1]}}}
        graph, resolved = generator.make_graph(p)
        magnets = passive_select.drawn_magnets(dict(p, naming=naming.version(graph)))
        prep = schematic.prepare('class_b', 'nmos', graph=graph, binding=resolved['binding'], magnets=magnets,
                                 logical_split_cell='TOP' if split else None)
        self.assertTrue(prep['ok'])
        return prep

    def test_ground_pin_follows_pgs_and_ring_in_both_hierarchies(self):
        for split in (False, True):
            for switches in (None, (True, False), (False, True), (False, False)):
                prep = self.prepare(switches, split)
                grounded = switches is None or any(switches)
                cells_ = {s['name']: s for s in [prep['packaged'], *prep['packaged']['subcircuits']]}
                tank = cells_['IND_TANK']
                self.assertEqual('GND' in [q['name'] for q in tank['ports']], grounded)
                self.assertEqual('GND' in prep['layout']['cells']['IND_TANK']['symbol']['pins'], grounded)
                inst = next(i for s in cells_.values() for i in s['instances'] if i['name'] == 'L_TANK')
                self.assertEqual(inst['nodes'].get('GND'), ('PGS_GND' if split else 'VSS') if grounded else None)
                if split:
                    top = prep['packaged']['instances'][-1]['nodes']
                    self.assertEqual(top.get('PGS_GND'), 'VSS' if grounded else None)
                self.assertEqual(prep['magnet_ports']['ground'], {'IND_TANK': 'GND'} if grounded else {})

    def test_native_export_uses_it_and_a_plain_prepare_does_not(self):
        p = catalog.default_project('class_b', 'nmos', binding())
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            generator.generate(p, tmp / 'g')
            native.export_generated(tmp / 'g', {'library': 'L', 'cell': 'C', 'workspace': str(tmp)}, tmp / 'n')
            packaged = json.loads((tmp / 'n/packaged-graph.json').read_text())
            tank = next(s for s in packaged['subcircuits'] if s['name'] == 'IND_TANK')
            self.assertIn('GND', [q['name'] for q in tank['ports']])
        graph, resolved = generator.make_graph(p)
        plain = schematic.prepare('class_b', 'nmos', graph=graph, binding=resolved['binding'])
        self.assertEqual(plain['magnet_ports']['ground'], {})


if __name__ == '__main__':
    unittest.main()
