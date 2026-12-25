"""Every net of every schematic cell is one connected piece (drawn wire or same-name label) for every structure,
with and without the tail-resistor array, 2- and 3-terminal PDK passives (bulk on VSS), MOS masters with confirmed
extra terminals, a PMOS wrapper symbol drawn like an NMOS, bus control pins, label-only cell pins, the scaled and
replicate bank styles and the logical split; checked with the generic placeholder geometry (preview) and with
synthetic PDK-like probed pin geometry (native export relayout)."""

import fixture_env  # noqa: F401 - use only the shipped synthetic binding
import copy
import unittest

from vco_studio.kernel import catalog, native, schematic
from vco_studio.kernel.common import ROOT, read_json
from vco_studio.kernel.generator import make_graph

MOS_N = {'S': [0.25, -0.1875], 'G': [0.0, 0.0], 'B': [0.25, 0.0], 'D': [0.25, 0.1875]}
MOS_P = {'S': [0.25, 0.1875], 'G': [0.0, 0.0], 'B': [0.25, 0.0], 'D': [0.25, -0.1875]}
MOS_BOX = [-0.425, -0.48125, 0.825, 0.28125]
TWO = {'PLUS': [0.0, 0.0], 'MINUS': [0.0, -0.375]}
THREE = {'PLUS': [0.0, 0.0], 'MINUS': [0.0, -0.375], 'BULK': [0.125, -0.1875]}
PASSIVE_BOX = [-0.7625, -0.73125, 0.58125, 0.0875]
REFUSED_TAIL = {('class_b', 'tail'), ('hegazi', 'tail'), ('hegazi', 'top')}   # a current source sets the current


def pdk_like(options):
    """A binding on fictional masters and their probed pin geometry ({lib/cell: {pins, bbox}})."""
    b = read_json(ROOT / 'data/pdk_bindings/demo_a.json')
    roles = b['roles']
    four = {'d': 'D', 'g': 'G', 's': 'S', 'b': 'B'}
    roles['nmos'].update(library='pdkx', cell='nch', terminals=dict(four))
    roles['pmos'].update(library='pdkx', cell='pch', terminals=dict(four))
    geo = {'pdkx/nch': {'pins': dict(MOS_N), 'bbox': MOS_BOX},
           # a PMOS wrapper symbol drawn like an NMOS (drain on top)
           'pdkx/pch': {'pins': dict(MOS_N if 'pwrap' in options else MOS_P), 'bbox': MOS_BOX}}
    three = '3t' in options
    for role in ('cap', 'res'):
        cell = role + ('3' if three else '2')
        terminals = {'p': 'PLUS', 'n': 'MINUS', 'b': 'BULK'} if three else {'p': 'PLUS', 'n': 'MINUS'}
        roles[role].update(library='pdkx', cell=cell, terminals=terminals, netlist_terminal_order=list(terminals))
        if three:
            roles[role]['bulk_terminal'] = 'BULK'
        geo['pdkx/' + cell] = {'pins': dict(THREE if three else TWO), 'bbox': PASSIVE_BOX}
    if 'mos5' in options:
        # extra MOS terminals in line with gate and bulk / under the drain: the bulk is boxed in on four sides
        geo['pdkx/nch']['pins']['NW'] = [0.5, 0.0]
        geo['pdkx/pch']['pins']['PSUB'] = [0.25, 0.375] if 'pwrap' in options else [0.25, -0.375]
        for role, pin, net in (('nmos', 'NW', 'ground'), ('pmos', 'PSUB', 'supply')):
            key = 'x_' + pin.lower()
            roles[role]['terminals'][key] = pin
            roles[role]['extra_terminals'] = {key: {'pin': pin, 'net': net}}
            roles[role]['extra_confirmed'] = True
            roles[role]['netlist_terminal_order'] = ['d', 'g', 's', 'b', key]
    return b, geo


def placement_problems(layout):
    """Active_TOP on one centred vertical axis (supply side on top, ground side at the bottom), fixed capacitors
    across the axis (P-leg net on the left), and the tail resistor arrays as evenly spaced bit columns (MSB left;
    control access on top, resistors in the middle, the bypass switch at the bottom, switches on one row)."""
    import re
    from vco_studio.kernel.schematic_place import _leg
    out = []
    for name, cell in layout['cells'].items():
        lay = cell['schematic']
        items = {i['name']: i for i in lay['instances']}
        if lay.get('role') == 'active_top':
            centres = {n: (i['bbox'][0] + i['bbox'][2]) / 2 for n, i in items.items() if i['role'] != 'cap'}
            centres.update({n: (i['pins']['p'][0] + i['pins']['n'][0]) / 2 for n, i in items.items()
                            if i['role'] == 'cap'})
            if max(centres.values()) - min(centres.values()) > 2 * schematic.GRID:
                out.append('%s: instances off the axis %s' % (name, centres))
            tops = sorted(items, key=lambda n: -items[n]['bbox'][3])
            for a, b in zip(tops, tops[1:]):
                if items[a]['bbox'][1] <= items[b]['bbox'][3]:
                    out.append('%s: %s and %s share a row' % (name, a, b))
            for n, i in items.items():
                if i['role'] == 'cap' and {'p', 'n'} <= i['pins'].keys():
                    (px, py), (nx, ny) = i['pins']['p'], i['pins']['n']
                    if py != ny:
                        out.append('%s: %s is not horizontal' % (name, n))
                    if _leg(i['nodes']['p']) > _leg(i['nodes']['n']):      # the N-leg net goes right
                        px, nx = nx, px
                    if px >= nx:
                        out.append('%s: %s P-leg pin is not on the left' % (name, n))
            pos = {n: k for k, n in enumerate(tops)}
            for n in items:
                if n.startswith('GM') and 'RTAIL_N' in items and pos[n] > pos['RTAIL_N']:
                    out.append('%s: RTAIL_N above %s' % (name, n))
                if n.startswith('GM') and 'RTAIL_P' in items and pos[n] < pos['RTAIL_P']:
                    out.append('%s: RTAIL_P below %s' % (name, n))
        if lay.get('role') == 'tail_unit':
            bits = sorted(int(m[1]) for n in items if (m := re.fullmatch(r'MSW(\d+)', n)))
            xs = [items['MSW%d' % k]['bbox'][0] + items['MSW%d' % k]['bbox'][2] for k in reversed(bits)]
            if xs != sorted(xs) or len({round(b - a, 4) for a, b in zip(xs, xs[1:])}) > 1:
                out.append('%s: switch columns not MSB-left / evenly spaced %s' % (name, xs))
            if len({items['MSW%d' % k]['bbox'][1] for k in bits}) != 1:
                out.append('%s: switches are not on one row' % name)
            for k in bits:
                sw = items['MSW%d' % k]
                cx = (sw['bbox'][0] + sw['bbox'][2]) / 2
                for n, i in items.items():
                    if re.fullmatch(r'R%d_\d+' % k, n) or n == 'I%d' % k:
                        if i['bbox'][1] <= sw['bbox'][3]:
                            out.append('%s: %s is not above MSW%d' % (name, n, k))
                        if abs((i['bbox'][0] + i['bbox'][2]) / 2 - cx) > .5:
                            out.append('%s: %s is outside the column of MSW%d' % (name, n, k))
                inv = items.get('I%d' % k)
                if inv and any(inv['bbox'][1] <= i['bbox'][3] for n, i in items.items() if re.fullmatch(r'R%d_\d+' % k, n)):
                    out.append('%s: I%d is not above the resistors' % (name, k))
            if len(lay.get('bus_taps', {})) != len(bits):
                out.append('%s: %d control taps for %d bits' % (name, len(lay.get('bus_taps', {})), len(bits)))
    return out


def problems(prep):
    return {k: v['errors'][:4] for k, v in prep['connectivity']['cells'].items() if not v['ok']}


class ConnectivityMatrix(unittest.TestCase):
    OPTIONS = ('2t', '3t', '3t-pwrap', '3t-mos5', '2t-pwrap-mos5', '3t-pwrap-mos5', '3t-replicate', '3t-mos5-split',
               '3t-thermo-split', '2t-pwrap-mos5-split')

    def test_every_structure_and_option_is_connected(self):
        combos = sorted(catalog.available_variants())
        self.assertGreaterEqual(len(combos), 11)
        for options in self.OPTIONS:
            for family, variant in combos:
                for tail in (False, True):
                    if tail and (family, variant) in REFUSED_TAIL:
                        continue
                    with self.subTest(options=options, structure='%s/%s' % (family, variant), tail_r=tail):
                        binding, geo = pdk_like(options)
                        project = catalog.default_project(family, variant, binding)
                        if tail:
                            project['tail_r'] = {'r_lsb_ohm': 8, 'style': 'thermometer' if 'thermo' in options else 'binary'}
                        if 'replicate' in options:
                            project['bank_style'] = 'replicate'
                        graph, resolved = make_graph(project)
                        if tail:
                            self.assertTrue(graph.get('tail_r'))
                        prep = schematic.prepare(family, variant, graph=graph, binding=resolved['binding'],
                                                 logical_split_cell='VCO_SPLIT' if 'split' in options else None)
                        self.assertEqual(problems(prep), {}, 'generic geometry')
                        probed = native.relayout_with_geometry(prep, copy.deepcopy(geo))   # raises on any error
                        self.assertTrue(probed['connectivity']['ok'])
                        self.assertEqual(placement_problems(prep['layout']), [], 'generic placement')
                        self.assertEqual(placement_problems(probed['layout']), [], 'probed placement')
                        cells = probed['layout']['cells']
                        if '3t' in options:
                            # the substrate pin of every 3-terminal passive is drawn and on VSS / the cell ground
                            for cell in cells.values():
                                for inst in cell['schematic']['instances']:
                                    if inst['role'] in ('res', 'cap') and not inst.get('ideal'):
                                        self.assertIn('b', inst['pins'], inst['name'])

    def test_scalar_net_never_shares_the_base_name_of_a_bus(self):
        # Virtuoso renamed the Hegazi voltage tail node TAIL next to the control bus TAIL<2:0> (OA net8)
        cell = {'instances': [{'name': 'R0', 'nodes': {'p': 'TAIL', 'n': 'VSS'}, 'pins': {'p': (0, 0), 'n': (0, -1)}}],
                'wires': [{'net': 'TAIL', 'pts': [[0, 0], [0, 1]]}, {'net': 'VSS', 'pts': [[0, -1], [0, -2]]}],
                'labels': [{'net': 'TAIL', 'xy': [0, 1]}, {'net': 'VSS', 'xy': [0, -2]}],
                'pins': [{'name': 'TAIL<2:0>', 'xy': [5, 5]}]}
        errors = schematic.connectivity_check(cell)['errors']
        self.assertTrue(any('base name of the bus TAIL' in e for e in errors), errors)
        binding, _ = pdk_like('2t')
        project = catalog.default_project('hegazi', 'voltage', binding)
        project['tail_r'] = {'r_lsb_ohm': 8, 'style': 'binary'}
        graph, _ = make_graph(project)
        self.assertEqual(graph['tail_r']['sides']['n']['net'], 'TAIL_N')
        nodes = {n for inst in graph['instances'] for n in inst['nodes'].values()}
        self.assertIn('TAIL_N', nodes)
        self.assertNotIn('TAIL', nodes)

    def test_offset_tail_resistor_terminals_route_orthogonally(self):
        # a res_tail master whose MINUS pin is one grid step right of PLUS: the series chain of a tail bit column
        # joins misaligned terminals; every drawn segment stays horizontal or vertical
        for family, variant in (('class_b', 'nmos'), ('class_b', 'cmos')):
            for options in ('2t', '3t'):
                with self.subTest(structure=family + '/' + variant, options=options):
                    binding, geo = pdk_like(options)
                    roles = binding['roles']
                    roles['res_tail'] = copy.deepcopy(roles['res'])
                    roles['res_tail']['cell'] = 'rtail'
                    pins = dict(THREE if '3t' in options else TWO)
                    pins['MINUS'] = [0.0625, -0.375]
                    geo['pdkx/rtail'] = {'pins': pins, 'bbox': PASSIVE_BOX}
                    project = catalog.default_project(family, variant, binding)
                    project['tail_r'] = {'r_lsb_ohm': 8, 'style': 'binary', 'resistor': 'res_tail'}
                    graph, resolved = make_graph(project)
                    prep = schematic.prepare(family, variant, graph=graph, binding=resolved['binding'])
                    probed = native.relayout_with_geometry(prep, copy.deepcopy(geo))   # raises on any error
                    self.assertTrue(probed['connectivity']['ok'])
                    units = [c for c in probed['layout']['cells'].values()
                             if c['schematic'].get('role') == 'tail_unit']
                    self.assertTrue(units)
                    chained = 0
                    for cell in units:
                        lay = cell['schematic']
                        offset = [i for i in lay['instances'] if i['role'] == 'res'
                                  and i['pins']['p'][0] != i['pins']['n'][0]]
                        self.assertTrue(offset, 'the offset res_tail geometry is not in use')
                        for w in lay['wires']:
                            for (x0, y0), (x1, y1) in zip(w['pts'], w['pts'][1:]):
                                self.assertTrue(x0 == x1 or y0 == y1, 'diagonal %s segment %s' % (w['net'], w['pts']))
                        chained += sum(1 for i in lay['instances'] if i['name'].endswith('_1'))
                    self.assertGreater(chained, 0, 'no series chain to check')

    def test_generic_extra_terminal_never_lands_on_another_pin(self):
        geo = schematic.generic_geometry('nmos', {'d': 'D', 'g': 'G', 's': 'S', 'b': 'B', 'x_nw': 'NW', 'x_dnw': 'DNW'})
        points = [tuple(p) for p in geo['pins'].values()]
        self.assertEqual(len(points), len(set(points)))
        self.assertEqual(geo['pins']['G'], [0.0, 0.0])


if __name__ == '__main__':
    unittest.main()
