"""Terminal-anchored placement for switched-capacitor units."""

from . import schematic as sch


def _wired(drawing, point):
    point = tuple(point)
    return any(tuple(p) == point for w in drawing['wires'] for p in w['pts'])


def _free_stub(drawing, items, item, term, stub, order=('down', 'up', 'left', 'right'), length=.375):
    """Short labelled stub from a terminal to just outside its instance, in the first direction (down, up, left,
    right) that crosses no other wire, instance or pin. A terminal boxed in by pins of its own master on all four
    sides (a bulk pin between drain, source, gate and an extra terminal) steps half-way towards the nearest blocking
    pin and turns out of the device."""
    from .schematic_place import _inside, _intersects, _label, _wire

    x, y = item['pins'][term]
    x0, y0, x1, y1 = item['bbox']
    sides = {'down': (x, sch.snap(min(y, y0) - length)), 'up': (x, sch.snap(max(y, y1) + length)),
             'left': (sch.snap(min(x, x0) - length), y), 'right': (sch.snap(max(x, x1) + length), y)}
    if order == 'nearest':
        # out through the nearest edge of the outline first, never across the body of the own symbol
        gap = {'down': y - y0, 'up': y1 - y, 'left': x - x0, 'right': x1 - x}
        order = sorted(gap, key=gap.get)
    ends = [sides[side] for side in order]
    net = item['nodes'][term]
    others = [p for i in items.values() for t, p in i['pins'].items() if (i is not item or t != term)]
    segments = [(a, b) for w in drawing['wires'] if w['net'] != net for a, b in zip(w['pts'], w['pts'][1:])]

    def clear(a, end):
        if any(sch._on_segment(tuple(p), a, end) for p in others):
            return False
        if any(_intersects(a, end, tuple(c), tuple(d)) for c, d in segments):
            return False
        return not any(_inside(a, end, i['bbox']) for i in items.values() if i is not item)

    end = next((e for e in ends if clear((x, y), e)), None)
    if end is not None:
        stub(net, (x, y), end)
        return
    for e in ends:
        block = [p for p in others if sch._on_segment(tuple(p), (x, y), e)]
        if not block:
            continue                              # blocked by a wire or an instance, not by a pin
        reach = min(abs(p[0] - x) + abs(p[1] - y) for p in block)
        if reach < 2 * sch.GRID:
            continue
        step = min(sch.snap(reach / 2), reach - sch.GRID)
        dx, dy = (e[0] > x) - (e[0] < x), (e[1] > y) - (e[1] < y)
        mid = (round(x + dx * step, 6), round(y + dy * step, 6))
        for t in ends:
            turn = (mid[0], t[1]) if dx and t[0] == x else ((t[0], mid[1]) if dy and t[1] == y else None)
            if turn and turn != mid and clear((x, y), mid) and clear(mid, turn):
                _wire(drawing, net, [(x, y), mid, turn])
                _label(drawing, net, mid, turn)
                return
    stub(net, (x, y), ends[0])

def plain_cap_unit(cell):
    """Whether every side has its capacitor straight between the pin and the switch node (the drawing of cap_unit). A
    capacitor below the smallest unit of the PDK is a series chain of units; the general placement draws that cell."""
    held = {inst['nodes'].get('n') for inst in cell['instances'] if inst['role'] == 'res'}
    first = [inst for inst in cell['instances'] if inst['role'] == 'cap' and inst['nodes'].get('p') in ('P', 'N')]
    return bool(first) and all(inst['nodes']['n'] in held for inst in first)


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
    # bulk stubs go straight down out of the device unless that runs over another pin or wire
    if 'b' in sw['pins']:
        _free_stub(drawing, items, sw, 'b', stub)
    for _, name, _ in legs:
        if 'b' in items[name]['pins']:
            _free_stub(drawing, items, items[name], 'b', stub)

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

    # Every other terminal of a placed master (a 3-terminal PDK resistor's bulk, a MOS or capacitor with extra
    # terminals) gets a labelled stub, so no net is left as an unnamed single-pin piece.
    for item in list(items.values()):
        for term, point in item['pins'].items():
            if not _wired(drawing, point):
                _free_stub(drawing, items, item, term, stub)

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


def _oriented(inst, binding, geo, ends):
    """The orientation that puts the named terminals nearest the requested sides of the master outline."""
    from .schematic_place import _turned
    item = sch._mk(inst, binding, geo, (0, 0))
    box = sch._bbox_of(item['master'], geo, sch._CURRENT_SHAPES)

    def score(orient):
        x0, y0, x1, y1 = _turned(box, orient)
        cost = 0
        for term, side in ends.items():
            if term in item['pins']:
                x, y = sch.orient_point(orient, *item['pins'][term])
                cost += {'left': x - x0, 'right': x1 - x, 'top': y1 - y, 'bottom': y - y0}[side]
        return cost

    return min(sch.ORIENTS, key=score)


def tail_unit(cell, binding, geo, shapes):
    """Switched tail-resistor array (TR_N / TR_P) as one column per bit, MSB on the left, LSB on the right.

    Each column, top to bottom: the access point (the control word tap and, on the NMOS side, the gate inverter), the
    bit's series resistors, the bypass switch. The switches sit on one horizontal row that carries the series chain
    R -> MSB ... LSB -> S; each bit's resistors bridge their switch through a left (upper node) and a right (lower
    node) lane. The inverter output reaches the switch gate by its net label (the resistors lie between them).

    A parallel array (every switch has its source on the rail R) draws one branch per column between two horizontal
    lines instead: S, the resistor, the switch, R from top to bottom on the NMOS side; R (the supply), the switch, the
    resistor, S on the PMOS side."""
    import re
    from collections import defaultdict
    from .schematic_bus import BIT, BUS
    from .schematic_place import _label, _pin_escapes, _route, _wire, instance_bounds

    source = {inst['name']: inst for inst in cell['instances']}
    drawing = {'name': cell['name'], 'role': 'tail_unit', 'instances': [], 'wires': [], 'labels': [], 'pins': []}
    items = {}

    def place(name, orient, terminal, x, y):
        origin = sch._mk(source[name], binding, geo, (0, 0), orient)['pins'][terminal]
        item = sch._mk(source[name], binding, geo, (sch.snap(x - origin[0]), sch.snap(y - origin[1])), orient)
        item['bbox'] = instance_bounds(item, geo, shapes)
        drawing['instances'].append(item)
        items[name] = item
        return item

    def wire(net, *points):
        path = [tuple(points[0])]
        for point in points[1:]:
            point = tuple(point)
            if point != path[-1]:
                path.append(point)
        if len(path) > 1:
            _wire(drawing, net, path)
        return path

    def stub(net, point, end):
        wire(net, point, end)
        _label(drawing, net, point, end)

    def size(inst, orient):
        x0, y0, x1, y1 = instance_bounds(sch._mk(inst, binding, geo, (0, 0), orient), geo, shapes)
        return x0, y0, x1, y1

    bits = sorted({int(m[1]) for n in source if (m := re.fullmatch(r'MSW(\d+)', n))}, reverse=True)   # MSB first
    parallel = all(source['MSW%d' % k]['nodes']['s'] == 'R' for k in bits)
    columns = []
    for k in bits:
        sw = source['MSW%d' % k]
        resistors = sorted((n for n in source if re.fullmatch(r'R%d_\d+' % k, n)), key=lambda n: int(n.split('_')[1]))
        # follow the series resistors from the switch source (the node towards the rail R, drawn on the left) to
        # its drain (the node towards the core source S, on the right)
        chain, node = [], sw['nodes']['s']
        pool = {} if parallel else {n: source[n] for n in resistors}
        while pool:
            nxt = next((n for n, i in pool.items() if node in (i['nodes'].get('p'), i['nodes'].get('n'))), None)
            if nxt is None:
                break
            inst = pool.pop(nxt)
            flip = inst['nodes'].get('n') == node and inst['nodes'].get('p') != node
            chain.append((nxt, 'n' if flip else 'p', 'p' if flip else 'n'))
            node = inst['nodes']['p' if flip else 'n']
        columns.append({'bit': k, 'switch': 'MSW%d' % k, 'chain': chain, 'copies': resistors if parallel else [],
                        'inverter': 'I%d' % k if 'I%d' % k in source else None})

    p_side = any(source[c['switch']]['role'] == 'pmos' for c in columns)
    sides = {'s': 'left', 'd': 'right', 'g': 'bottom'} if not parallel else \
        {'s': 'top', 'd': 'bottom', 'g': 'left'} if p_side else {'d': 'top', 's': 'bottom', 'g': 'left'}
    sw_orient = {c['bit']: _oriented(source[c['switch']], binding, geo, sides) for c in columns}
    inv_orient = {c['bit']: _oriented(source[c['inverter']], binding, geo, {'IN': 'top', 'OUT': 'bottom'})
                  for c in columns if c['inverter']}

    def res_orient(name, top, bottom):
        res = sch._mk(source[name], binding, geo, (0, 0))
        a, b = res['pins'][top], res['pins'][bottom]
        return min(sch.ORIENTS, key=lambda o: (abs(sch.orient_point(o, *a)[0] - sch.orient_point(o, *b)[0]),
                                               sch.orient_point(o, *b)[1] - sch.orient_point(o, *a)[1]))

    # column pitch from the widest part of any column, with room for the lanes and the side stubs
    widths = [1.0]
    for c in columns:
        x0, _, x1, _ = size(source[c['switch']], sw_orient[c['bit']])
        widths.append(x1 - x0)
        if c['inverter']:
            x0, _, x1, _ = size(source[c['inverter']], inv_orient[c['bit']])
            widths.append(x1 - x0 + 1.0)
        for name, top, bottom in c['chain']:
            x0, _, x1, _ = size(source[name], res_orient(name, top, bottom))
            widths.append(x1 - x0)
        if c['copies']:
            ends = ('n', 'p') if p_side else ('p', 'n')
            x0, _, x1, _ = size(source[c['copies'][0]], res_orient(c['copies'][0], *ends))
            c['step'] = sch.snap(x1 - x0 + .5)
            widths.append(c['step'] * len(c['copies']))
    lane = sch.snap(max(widths) / 2 + .5)
    pitch = sch.snap(2 * lane + 1.25)

    y_bus = 0.0
    bus_port = next((p['name'] for p in cell['ports'] if BUS.fullmatch(p['name'])), None)
    taps = {}
    floor = []          # lowest y reached by the access row of every column
    for i, c in enumerate(columns):
        xc = sch.snap(i * pitch)
        c['x'] = xc
        control = None
        if c['inverter']:
            inv = place(c['inverter'], inv_orient[c['bit']], 'IN', xc, y_bus - .75)
            control = inv['nodes']['IN']
            out = inv['pins']['OUT']
            end = (out[0], sch.snap(min(out[1], inv['bbox'][1]) - .375))
            stub(inv['nodes']['OUT'], out, end)
            for term in ('VDD', 'VSS'):
                if term in inv['pins']:
                    a = inv['pins'][term]
                    sign = -1 if a[0] < xc else 1
                    edge = inv['bbox'][0] if sign < 0 else inv['bbox'][2]
                    stub(inv['nodes'][term], a, (sch.snap(edge + sign * .375), a[1]))
            tap_end = inv['pins']['IN']
            floor.append(min(end[1], inv['bbox'][1]))
        else:
            control = source[c['switch']]['nodes']['g']
            tap_end = (xc, y_bus - .75)
            floor.append(tap_end[1])
        if bus_port and BIT.fullmatch(str(control)):
            tap = (xc, y_bus)
            wire(control, tap, tap_end)
            taps[tap] = (bus_port, control)
            _label(drawing, control, tap, tap_end)
        else:
            stub(control, (xc, y_bus), tap_end)
    if taps:
        points = sorted(taps)
        trunk = [(sch.snap(points[0][0] - 1.0), y_bus)] + points
        wire(bus_port, *trunk)
        _label(drawing, bus_port, trunk[0], trunk[1])
        drawing['bus_taps'] = taps

    if parallel:
        # two rows of devices between the S and R lines; the rails run through every column
        first_bus = sch.snap(min(floor or [y_bus]) - .875)

        def row_of(entries, top_edge):
            """Place [(name, orient, top terminal, x)] with their upper edges on ``top_edge``; returns the items."""
            out = []
            for name, orient, terminal, x in entries:
                _, _, _, y1 = size(source[name], orient)
                rel = sch._mk(source[name], binding, geo, (0, 0), orient)['pins'][terminal]
                out.append(place(name, orient, terminal, x, top_edge - (y1 - rel[1])))
            return out

        def resistors_of(c, top, bottom):
            n = len(c['copies'])
            return [(name, res_orient(name, top, bottom), top, sch.snap(c['x'] + (j - (n - 1) / 2) * c['step']))
                    for j, name in enumerate(c['copies'])]

        upper_rows = [[(c['switch'], sw_orient[c['bit']], 's', c['x'])] if p_side else resistors_of(c, 'p', 'n')
                      for c in columns]
        lower_rows = [resistors_of(c, 'n', 'p') if p_side else [(c['switch'], sw_orient[c['bit']], 'd', c['x'])]
                      for c in columns]
        upper = [row_of(entries, sch.snap(first_bus - .5)) for entries in upper_rows]
        joint = sch.snap(min(i['bbox'][1] for items_ in upper for i in items_) - .375)
        lower = [row_of(entries, sch.snap(joint - .375)) for entries in lower_rows]
        last_bus = sch.snap(min(i['bbox'][1] for items_ in lower for i in items_) - .5)
        # terminals: (to the first line, to the middle node) of the upper row, (middle node, last line) of the lower
        t1, t2, t3, t4 = ('s', 'd', 'n', 'p') if p_side else ('p', 'n', 'd', 's')
        for bus_y, rows_, term in ((first_bus, upper, t1), (last_bus, lower, t4)):
            joints = sorted({i['pins'][term] for items_ in rows_ for i in items_})
            net = rows_[0][0]['nodes'][term]
            line = [(sch.snap(joints[0][0] - 1.0), bus_y)] + [(x, bus_y) for x, _ in joints]
            wire(net, *line)
            _label(drawing, net, line[0], line[1])
            for x, y in joints:
                wire(net, (x, bus_y), (x, y))
        for above, below in zip(upper, lower):
            net = above[0]['nodes'][t2]
            ends = [i['pins'][t2] for i in above] + [i['pins'][t3] for i in below]
            xs = sorted({x for x, _ in ends})
            wire(net, *[(x, joint) for x in xs])
            for x, y in ends:
                wire(net, (x, y), (x, joint))
        row = first_bus
        columns = []

    # the series resistors of every bit, top-aligned below the access row
    top_y = sch.snap(min(floor or [y_bus]) - .875)
    lowest = top_y
    for c in columns:
        xc, y = c['x'], top_y
        placed = []
        for name, top, bottom in c['chain']:
            orient = res_orient(name, top, bottom)
            x0, y0, x1, y1 = size(source[name], orient)
            rel = sch._mk(source[name], binding, geo, (0, 0), orient)['pins'][top]
            item = place(name, orient, top, xc, y - (y1 - rel[1]))
            placed.append((item, top, bottom))
            y = sch.snap(item['bbox'][1] - .5)
        c['placed'] = placed
        if placed:
            lowest = min(lowest, placed[-1][0]['bbox'][1])
    # the switch row
    y_esc = sch.snap(lowest - .25)
    sw_top = []
    for c in columns:
        orient = sw_orient[c['bit']]
        rel = sch._mk(source[c['switch']], binding, geo, (0, 0), orient)['pins']['s']
        _, _, _, y1 = size(source[c['switch']], orient)
        sw_top.append(y1 - rel[1])
    row = sch.snap(y_esc - .875 - max(sw_top)) if columns else row
    previous = None
    for c in columns:
        xc = c['x']
        name = c['switch']
        probe = sch._mk(source[name], binding, geo, (0, 0), sw_orient[c['bit']])['pins']
        mid = (probe['d'][0] + probe['s'][0]) / 2
        sw = place(name, sw_orient[c['bit']], 's', xc - (mid - probe['s'][0]), row)
        # left node (towards R) and right node (towards S)
        upper, lower = sw['nodes']['s'], sw['nodes']['d']
        xa, xb = sch.snap(xc - lane), sch.snap(xc + lane)
        d, s = sw['pins']['s'], sw['pins']['d']
        joint_a, joint_b = (xa, row), (xb, row)
        others = [q for t, q in sw['pins'].items() if t not in ('s', 'd')]

        def leave(net, pin, lane_x, joint):
            # straight out to the lane; a pin of the switch on that run (an extra terminal in line with the source /
            # drain) makes it step up above the switch first
            level = pin[1]
            if any(sch._on_segment(q, pin, (lane_x, level)) for q in others):
                level = sch.snap(max(pin[1], sw['bbox'][3]) + .25)
                wire(net, pin, (pin[0], level), (lane_x, level))
            else:
                wire(net, pin, (lane_x, level))
            if level != row:
                wire(net, (lane_x, level), joint)
            return level

        d = (d[0], leave(upper, d, xa, joint_a))
        s = (s[0], leave(lower, s, xb, joint_b))
        if c['placed']:
            first, top, _ = c['placed'][0]
            p = first['pins'][top]
            esc = sch.snap(first['bbox'][3] + .25)
            wire(upper, p, (p[0], esc), (xa, esc), (xa, d[1]))
            for (a, _, bottom), (b, top, _) in zip(c['placed'], c['placed'][1:]):
                # the actual terminal points: a master whose terminals are offset sideways gets a dog-leg
                # (down, across in the gap between the two resistors, down) instead of a diagonal
                pa, pb = a['pins'][bottom], b['pins'][top]
                if pa[0] == pb[0]:
                    wire(a['nodes'][bottom], pa, pb)
                else:
                    gap = sch.snap((a['bbox'][1] + b['bbox'][3]) / 2)
                    wire(a['nodes'][bottom], pa, (pa[0], gap), (pb[0], gap), pb)
            last, _, bottom = c['placed'][-1]
            n = last['pins'][bottom]
            wire(lower, n, (n[0], y_esc), (xb, y_esc), (xb, s[1]))
        # chain between columns (and to the R / S rails at the ends)
        if previous is None:
            stub(upper, (sch.snap(xa - 1.0), row), joint_a)
        else:
            wire(upper, previous, joint_a)
        previous = joint_b
    if previous is not None:
        stub(lower, previous, (sch.snap(previous[0] + 1.0), row))

    # bulk and any other terminal: a labelled stub (resistor bulks to the side, away from the chain)
    # (the switch gate first: below the switch, its label names the inverter output / control bit)
    for name, item in list(items.items()):
        for term in sorted(item['pins'], key=lambda t: t != 'g'):
            if not _wired(drawing, item['pins'][term]):
                if item['role'] in ('nmos', 'pmos'):
                    # the switch: gate below, bulk above, long enough to clear the device's parameter text
                    order = ('down', 'up', 'left', 'right') if term == 'g' else ('up', 'down', 'left', 'right')
                    if parallel:
                        order = ('left', 'right', 'down', 'up') if term == 'g' else ('right', 'left', 'down', 'up')
                    _free_stub(drawing, items, item, term, stub, order=order, length=.625)
                else:
                    _free_stub(drawing, items, item, term, stub, order='nearest')

    # any other instance: a row below, routed like the free devices of a cap unit
    rest = [n for n in source if n not in items]
    sites = defaultdict(list)
    if rest:
        y = sch.snap(min(i['bbox'][1] for i in items.values()) - 2)
        for k, name in enumerate(rest):
            item = place(name, 'R0', next(iter(source[name]['nodes'])), k * pitch, y)
            for term, point in item['pins'].items():
                sites[item['nodes'][term]].append((point, _pin_escapes(point, item['bbox']), name))

    # cell pins: label-only, in the left / right columns
    from .schematic_order import port_side
    left = sch.snap(min(i['bbox'][0] for i in items.values()) - 2.5) if items else -3
    right = sch.snap(max(i['bbox'][2] for i in items.values()) + 2.5) if items else 3
    rows = {bus_port: y_bus, 'VDD': y_bus - .5, 'VSS': y_bus - 1.0}
    for side, x in (('left', left), ('right', right)):
        ports = [p for p in cell['ports'] if port_side(p, 'tail_unit') == side]
        ys, level = {}, y_bus + .5
        for p in sorted(ports, key=lambda p: -rows.get(p['name'], row)):
            level = min(sch.snap(level - .5), rows.get(p['name'], row))
            ys[p['name']] = level
        for p in sorted(ports, key=lambda p: -ys[p['name']]):
            drawing['pins'].append(dict(p, xy=[x, ys[p['name']]], side=side, orient='R0' if side == 'left' else 'MY'))
    if sites:
        sch.name_all_nets(drawing)
        _route(drawing, sites, {n: i['bbox'] for n, i in items.items()}, str)
    return drawing
