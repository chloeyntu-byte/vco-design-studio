"""Geometry and vector pin checks for the native and graph drawing paths."""
import fixture_env  # noqa: F401
import copy
import unittest

from vco_studio.kernel import catalog, lvs_cdl, native, schematic
from vco_studio.studio import graphview
from vco_studio.kernel.schematic_bus import drawing_graph, interface_ports
from vco_studio.kernel.schematic_order import slots
from vco_studio.kernel.schematic_place import geometry_errors


def split_fixture():
    def primitive(name, nodes):
        return {'name': name, 'role': 'res', 'nodes': nodes, 'ideal': True, 'parameters': {'r': 100}}

    def cell(name, kind, instances, ports):
        return {'name': name, 'kind': kind, 'instances': instances,
                'ports': [{'name': n, 'direction': d} for n, d in ports], 'parameters': {}}

    active = cell('EX_ACTIVE', 'active_top',
                  [primitive('RP', {'p': 'OUTP__GM', 'n': 'VDD'}), primitive('RN', {'p': 'OUTN__GM', 'n': 'VDD'})],
                  [('VDD', 'inputOutput'), ('OUTP__GM', 'inputOutput'), ('OUTN__GM', 'inputOutput')])
    passive = cell('EX_PASSIVE', 'passive_top',
                   [primitive('R0', {'p': 'OUTP__GM', 'n': 'OUTP'}), primitive('R1', {'p': 'OUTN__GM', 'n': 'OUTN'})],
                   [('OUTP__GM', 'inputOutput'), ('OUTN__GM', 'inputOutput'), ('OUTP', 'output'), ('OUTN', 'output')])
    top = cell('EX', 'top',
               [{'name': inst, 'role': 'subckt', 'master': sub['name'], 'parameters': {},
                 'nodes': {p['name']: p['name'] for p in sub['ports']}}
                for inst, sub in [('Passive_TOP', passive), ('Active_TOP', active)]],
               [('VDD', 'inputOutput'), ('OUTP', 'output'), ('OUTN', 'output')])
    return dict(top, subcircuits=[active, passive])


class PlacementTest(unittest.TestCase):
    def test_split_roles_apply_to_both_views(self):
        top = split_fixture()
        layout = schematic.build_layout(top, {}, schematic.generic_binding())
        self.assertTrue(schematic.check_layout(layout)['ok'])
        cells = {c['name']: c for c in top['subcircuits'] + [top]}
        for cell_name, left, right in [('EX', 'Active_TOP', 'Passive_TOP'), ('EX_ACTIVE', 'RP', 'RN')]:
            sch = layout['cells'][cell_name]['schematic']
            boxes = {i['name']: i['bbox'] for i in sch['instances']}
            axis = cell_name == 'EX_ACTIVE'      # Active_TOP: one central vertical axis, P leg above N leg
            if axis:
                self.assertGreater(boxes[left][1], boxes[right][3])
                self.assertEqual(boxes[left][0] + boxes[left][2], boxes[right][0] + boxes[right][2])
            else:
                self.assertLess(boxes[left][0], boxes[right][0])
            left_x = {p['xy'][0] for p in sch['pins'] if p['side'] == 'left'}
            right_x = {p['xy'][0] for p in sch['pins'] if p['side'] == 'right'}
            self.assertEqual(len(left_x), 1)
            self.assertEqual(len(right_x), 1)
            self.assertLess(min(left_x), min(right_x))
            graph = graphview.layout_cell(cells[cell_name], layout, cells)
            cards = {c['name']: c for c in graph['cards']}
            if axis:
                self.assertLess(cards[left]['y'], cards[right]['y'])
                self.assertEqual(cards[left]['x'], cards[right]['x'])
            else:
                self.assertLess(cards[left]['x'], cards[right]['x'])
                self.assertEqual(cards[left]['y'], cards[right]['y'])
            self.assertEqual(graphview.check_layout(graph), [])

    def test_symmetric_unit_and_geometry_errors(self):
        prep = schematic.prepare('class_b', 'nmos')
        layout = prep['layout']['cells']['CTB0_MAIN']['schematic']
        items = {i['name']: i for i in layout['instances']}
        for left, right, terminal in [('CP', 'CN', 'n'), ('RBP', 'RBN', 'n')]:
            x, y = items[left]['pins'][terminal]
            xx, yy = items[right]['pins'][terminal]
            self.assertEqual((x, y), (-xx, yy))
        self.assertEqual(items['INV']['pins']['OUT'][0], items['MSW']['pins']['g'][0])
        self.assertGreater(items['INV']['pins']['OUT'][1], items['MSW']['pins']['g'][1])
        self.assertTrue(any(w['net'] == 'SWG' and w['pts'] == [
            list(items['INV']['pins']['OUT']), list(items['MSW']['pins']['g'])] for w in layout['wires']))
        self.assertEqual(geometry_errors(layout), [])
        broken = copy.deepcopy(layout)
        a, b = broken['instances'][:2]
        a['bbox'] = b['bbox']
        x, y, xx, yy = b['bbox']
        mid = schematic.snap((y + yy) / 2)
        broken['wires'].append({'net': 'BAD', 'pts': [[x - 1, mid], [xx + 1, mid]]})
        broken['pins'][0]['xy'][0] += 1
        p = broken['pins'][0]
        px, py = p['xy']
        broken['wires'].append({'net': p['name'], 'pts': [[px - .25, py], [px + .25, py]]})
        broken['labels'] = [lab for lab in broken['labels'] if lab['net'] != 'VSS']
        broken['wires'] += [{'net': 'A', 'pts': [[10, 10], [12, 10]]},
                            {'net': 'B', 'pts': [[11, 9], [11, 11]]}]
        next(i for i in broken['instances'] if i['name'] == 'CN')['pins']['n'] = (3, -3)
        reasons = geometry_errors(broken)
        for cause in ('overlaps', 'crosses', 'column order', 'wire crossings', 'mirrored', 'pin touches a wire', 'no same-name circuit label'):
            self.assertTrue(any(cause in reason for reason in reasons), reasons)

    def test_width_taps_and_cdl_word_members(self):
        for bits in (1, 2, 4, 6, 9):
            with self.subTest(bits=bits):
                project = catalog.default_project('class_b', 'nmos')
                project['registers']['main'] = {'bits': bits, 'value': 0}
                prep = schematic.prepare('class_b', 'nmos', project=project)
                packed = prep['packaged']
                before = copy.deepcopy(packed)
                draw = drawing_graph(packed)
                vector = 'MAIN<%d:0>' % (bits - 1) if bits > 1 else 'MAIN<0>'
                members = {'MAIN<%d>' % bit for bit in range(bits)}
                unit = prep['layout']['cells']['CT_MAIN']
                self.assertEqual(set(unit['symbol']['pins']) - {'P', 'N', 'VDD', 'VSS'}, {vector})
                child = next(i for i in draw['instances'] if i.get('master') == 'CT_MAIN')
                self.assertEqual(child['nodes'][vector], vector)
                top = prep['layout']['cells'][draw['name']]
                self.assertEqual(set(top['symbol']['pins']) - {'VDC', 'VDD', 'VSS', 'OUTP', 'OUTN'}, {vector})
                for plan in (top['schematic'], unit['schematic']):
                    self.assertIn(vector, {p['name'] for p in plan['pins']})
                    self.assertIn(vector, {lab['net'] for lab in plan['labels']})
                self.assertEqual(len(unit['schematic'].get('bus_taps', {})), bits if bits > 1 else 0)
                self.assertTrue(prep['ok'], prep['connectivity'])
                self.assertEqual(packed, before)
                cdl = lvs_cdl.parse(lvs_cdl.build(packed, prep['binding'])['text'])
                for name in ('VCO_DUT', 'VCO_DUT_CT_MAIN'):
                    self.assertEqual({p for p in cdl[name]['ports'] if '<' in p}, members)
                self.assertEqual(set(prep['names']['control_bit_aliases'][''].values()), members)
                self.assertIn(vector, prep['names']['cells'][0]['oa_ports'])
                if bits == 4:
                    sql, expected, *_ = native.build_script_layout(packed, prep['layout'], prep['binding'],
                                                                   {'cell': 'VCO', 'library': 'TEST'}, '.')
                    self.assertIn('0.0625 0.0625 0.0625', sql)
                    self.assertIn(['VCO', 'CT_MAIN', vector, vector], expected)

    def test_tail_segments_place_inverter_above_switch_and_resistors(self):
        devices = [{'name': name} for name in ('R0_0', 'MSW0', 'I0', 'R1_0', 'R1_1', 'MSW1', 'I1')]
        position = slots(devices, 'tail_unit', {})
        for k in (0, 1):
            self.assertLess(position['I%d' % k][1], position['MSW%d' % k][1])
            self.assertLess(position['R%d_0' % k][0], position['MSW%d' % k][0])
        self.assertLess(position['MSW0'][1], position['MSW1'][1])

    def test_aux_and_tail_interfaces_and_cdl_brackets(self):
        for name, vector in [('CT_AUX', 'AUX<1:0>'), ('TR_N', 'TAIL<1:0>'), ('TR_P', 'TAIL<1:0>')]:
            cell = {'name': name, 'ports': [{'name': p} for p in ['B1', 'B0']]}
            self.assertEqual([p['name'] for p in interface_ports(cell)], [vector])
        parsed = lvs_cdl.parse('.SUBCKT TOP MAIN[0]\nX1 MAIN[0] / TOP_CT_MAIN\n.ENDS\n'
                               '.SUBCKT TOP_CT_MAIN MAIN<0>\n*.PININFO MAIN<0>:I\n.ENDS\n')
        self.assertEqual(parsed['TOP']['ports'], ['MAIN<0>'])
        self.assertEqual(parsed['TOP_CT_MAIN']['ports'], ['MAIN<0>'])

    def test_split_top_and_active_share_control_words(self):
        prep = schematic.prepare('class_b', 'nmos', logical_split_cell='VCO')
        graph = graphview.from_prepared('class_b', 'nmos', prep)
        word = 'MAIN<3:0>'
        for name in (graph['top'], 'ACTIVE', 'CT_MAIN'):
            plan = graphview.layout_cell(graph['cells'][name], graph['layout'], graph['cells'])['plan']
            self.assertEqual([p['name'] for p in plan['pins'] if p['name'].startswith('MAIN')], [word])
            self.assertIn(word, {label['net'] for label in plan['labels']})
            self.assertEqual(geometry_errors(plan), [])
