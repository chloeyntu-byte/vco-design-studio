"""Terminal-anchored placement for switched-capacitor units."""

from . import schematic as sch


def cap_unit(cell, binding, geo, shapes):
    """Lay out the control and differential branches using the actual master pins."""
    from collections import defaultdict
    from .schematic_place import _wire, _label, _pin_escapes, _route, instance_bounds

    source = {inst['name']: inst for inst in cell['instances']}
    drawing = {'name': cell['name'], 'role': 'cap_unit', 'instances': [], 'wires': [], 'labels': [], 'pins': []}
    items = {}

    def place(name, orient, terminal, x, y):
        inst = source[name]
        origin = sch._mk(inst, binding, geo, (0, 0), orient)['pins'][terminal]
        xy = (sch.snap(x - origin[0]), sch.snap(y - origin[1]))
        item = sch._mk(inst, binding, geo, xy, orient)
        item['bbox'] = instance_bounds(item, geo, shapes)
        drawing['instances'].append(item)
        items[name] = item
        return item

    def at(name, term):
        return items[name]['pins'][term]

    def wire(net, *points):
        path = [points[0]]
        for point in points[1:]:
            if point != path[-1]:
                path.append(point)
        if len(path) > 1:
            _wire(drawing, net, path)

    def stub(net, point, end):
        wire(net, point, end)
        _label(drawing, net, point, end)

    inv = place('INV', 'R270', 'OUT', 0, 0)
    switch = sch._mk(source['MSW'], binding, geo, (0, 0))
    branches = {}
    for side, outer in ((-1, 'P'), (1, 'N')):
        cap = next((i for i in source.values() if i['role'] == 'cap' and i['nodes'].get('p') == outer), None)
        if cap is None:
            continue
        inner = cap['nodes']['n']
        res = next(i for i in source.values() if i['role'] == 'res' and i['nodes'].get('n') == inner)
        branches[side] = cap['name'], res['name'], inner
    left_net = branches[-1][2]

    def switch_score(orient):
        pins = {t: sch.orient_point(orient, *xy) for t, xy in switch['pins'].items()}
        left = next(t for t in ('d', 's') if switch['nodes'][t] == left_net)
        right = 'd' if left == 's' else 's'
        return (pins[left][0] >= pins[right][0],
                pins['g'][1] <= max(pins[left][1], pins[right][1]),
                abs(pins[left][1] - pins[right][1]))

    orient = min(sch.ORIENTS, key=switch_score)
    sw = place('MSW', orient, 'g', 0, -2.5)
    gate = at('MSW', 'g')
    wire(sw['nodes']['g'], at('INV', 'OUT'), gate)
    gate_net = sw['nodes']['g']
    _label(drawing, gate_net, at('INV', 'OUT'), gate)
    legs = []
    for side, (cap, res, inner) in branches.items():
        term = next((t for t in ('d', 's') if sw['nodes'][t] == inner), None)
        if term is None:
            continue
        switch_pin = at('MSW', term)
        row = switch_pin[1]
        resistor = sch._mk(source[res], binding, geo, (0, 0))
        rp, rn = resistor['pins']['p'], resistor['pins']['n']
        vertical = min(sch.ORIENTS, key=lambda o: (
            abs(sch.orient_point(o, *rp)[0] - sch.orient_point(o, *rn)[0]),
            sch.orient_point(o, *rn)[1] - sch.orient_point(o, *rp)[1]))
        place(res, vertical, 'n', side * 1.5, row + .75)
        capacitor = sch._mk(source[cap], binding, geo, (0, 0))
        cp, cn = capacitor['pins']['p'], capacitor['pins']['n']

        def cap_score(o):
            p, n = (sch.orient_point(o, *q) for q in (cp, cn))
            bulk = sch.orient_point(o, *capacitor['pins'].get('b', cn))
            return (p[0] - n[0]) * -side, abs(p[1] - n[1]), bulk[1] - n[1]

        place(cap, min(sch.ORIENTS, key=cap_score), 'n', side * 2.375, row)
        junction = (at(res, 'n')[0], row)
        wire(inner, switch_pin, junction, at(cap, 'n'))
        wire(inner, junction, at(res, 'n'))
        _label(drawing, inner, junction, at(res, 'n'))
        legs.append((side, cap, res))

    # The bias resistors share SW, while the gate is on SWG. The SW rail
    # passes over the inverter so these two nets can remain continuous.
    inv_in = at('INV', 'IN')
    rail = sch.snap(inv['bbox'][3] + .625)
    left = -3.875
    right = 3.875
    sw_join = (inv_in[0], rail)
    bias = inv['nodes']['IN']
    left_res = next((res for side, _, res in legs if side < 0), None)
    right_res = next((res for side, _, res in legs if side > 0), None)
    west = (at(left_res, 'p')[0], rail) if left_res else (left, rail)
    wire(bias, west, sw_join)
    if left_res:
        wire(bias, west, at(left_res, 'p'))
    if right_res:
        east = (at(right_res, 'p')[0], rail)
        wire(bias, sw_join, east, at(right_res, 'p'))
    wire(bias, sw_join, inv_in)

    left_pins = {'SW': (left, rail), 'VDD': (left, rail - .5), 'VSS': (left, rail - 1)}
    for term in ('VSS', 'VDD'):
        a = at('INV', term)
        sign = -1 if a[0] < 0 else 1
        stub(inv['nodes'][term], a, (a[0] + sign * .375, a[1]))
    if 'b' in sw['pins']:
        a = at('MSW', 'b')
        stub(sw['nodes']['b'], a, (a[0], sch.snap(min(a[1], sw['bbox'][1]) - .375)))
    for _, name, _ in legs:
        cap = items[name]
        if 'b' in cap['pins']:
            a = at(name, 'b')
            stub(cap['nodes']['b'], a, (a[0], sch.snap(min(a[1], cap['bbox'][1]) - .375)))

    bottom = sch.snap(min(b['bbox'][1] for b in items.values()) - .875)
    right_pins = {'P': (right, bottom)}
    p_cap = branches[-1][0]
    a = at(p_cap, 'p')
    turn = sch.snap(items[p_cap]['bbox'][0] - .375)
    wire('P', a, (turn, a[1]), (turn, bottom), (right - .5, bottom))
    if 1 in branches:
        a = at(branches[1][0], 'p')
        right_pins['N'] = (right, a[1])
        wire('N', a, (right - .5, a[1]))
    elif 'RTN' in sw['nodes'].values():
        term = next(t for t in ('d', 's') if sw['nodes'][t] == 'RTN')
        a = at('MSW', term)
        right_pins['RTN'] = (right, a[1])
        wire('RTN', a, (right - .5, a[1]))

    for side, pins in (('left', left_pins), ('right', right_pins)):
        for p in sorted(cell['ports'], key=lambda p: -pins.get(p['name'], (0, 0))[1]):
            if p['name'] in pins:
                drawing['pins'].append(dict(p, xy=list(pins[p['name']]), side=side,
                                            orient='R0' if side == 'left' else 'MY'))
    # Scaled bits can add parallel devices. Extend the two mirrored legs below the primary unit.
    parallel = {-1: [], 0: [], 1: []}
    for name, inst in source.items():
        if name in items:
            continue
        side = {'P': -1, 'N': 1}.get(inst['nodes'].get('p'), 0) if inst['role'] == 'cap' else 0
        parallel[side].append(name)
    sites = defaultdict(list)
    height = max((item['bbox'][3] - item['bbox'][1] for item in items.values()), default=1)
    for side, names in parallel.items():
        for row, name in enumerate(names, 1):
            y = sch.snap(bottom - row * (height + 2))
            if side in branches:
                primary = items[branches[side][0]]
                item = place(name, primary['orient'], 'n', primary['pins']['n'][0], y)
            else:
                terminal = next(iter(source[name]['nodes']))
                item = place(name, 'R0', terminal, 0, y)
            for term, point in item['pins'].items():
                net = item['nodes'][term]
                x, y = point
                x0, y0, x1, _ = item['bbox']
                left, right = (sch.snap(x0 - .375), y), (sch.snap(x1 + .375), y)
                if side and term in ('p', 'n'):
                    out = (side > 0) == (term == 'p')
                    escapes = [right if out else left]
                elif side and term == 'b':
                    escapes = [(x, sch.snap(y0 - .375))]
                else:
                    escapes = _pin_escapes(point, item['bbox'])
                sites[net].append((point, escapes, name))
    if sites:
        sch.name_all_nets(drawing)
        _route(drawing, sites, {n: i['bbox'] for n, i in items.items()}, str)
    return drawing
