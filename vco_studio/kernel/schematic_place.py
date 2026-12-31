"""Geometry-aware placement and local wiring for generated schematics."""

from bisect import bisect_left, bisect_right
from collections import defaultdict
from itertools import combinations

from . import schematic as sch
from .schematic_bus import BIT, BUS, is_bus
from .schematic_order import port_side, slots


def _bounds(points):
    x, y = zip(*points)
    return min(x), min(y), max(x), max(y)


def _turned(box, orient):
    x0, y0, x1, y1 = box
    return _bounds([sch.orient_point(orient, x, y) for x in (x0, x1) for y in (y0, y1)])


def instance_bounds(item, geo, shapes):
    """Return the transformed master bounds for a placed instance."""
    box = _turned(sch._bbox_of(item['master'], geo, shapes), item['orient'])
    x, y = item['xy']
    return x + box[0], y + box[1], x + box[2], y + box[3]


def _inside(a, b, box):
    x0, y0, x1, y1 = box
    if a[0] == b[0]:
        return x0 < a[0] < x1 and max(min(a[1], b[1]), y0) < min(max(a[1], b[1]), y1)
    return y0 < a[1] < y1 and max(min(a[0], b[0]), x0) < min(max(a[0], b[0]), x1)


def _overlap(a, b):
    return max(a[0], b[0]) < min(a[2], b[2]) and max(a[1], b[1]) < min(a[3], b[3])


def _leg(net):
    """-1 for a P-leg net (OUTP, UP, DP, SP, LP, ...), +1 for its N-leg partner, 0 otherwise."""
    base = str(net).split('__', 1)[0]
    if base in ('VDD', 'VSS', 'VDDB', '0'):
        return 0
    return -1 if base.endswith('P') else (1 if base.endswith('N') else 0)


def _orientation(inst, role, pins, box):
    name = inst['name']
    if role == 'tail_unit' and {'IN', 'OUT'} <= pins.keys():
        ends = {'IN': 'top', 'OUT': 'bottom'}
    elif role == 'tail_unit' and {'g', 's', 'd'} <= pins.keys():
        ends = {'g': 'top', 'd': 'left', 's': 'right'}
    elif role == 'active_top' and inst['role'] == 'cap' and {'p', 'n'} <= pins.keys():
        # a fixed capacitor lies across the axis: the P-leg net on the left, the N-leg net on the right
        legs = [_leg(inst['nodes'][t]) for t in ('p', 'n')]
        west, east = ('n', 'p') if legs[0] > legs[1] else ('p', 'n')

        def across(orient):
            # judged on the pins themselves: an ideal capacitor's outline can be just its two pins
            (wx, wy), (ex, ey) = (sch.orient_point(orient, *pins[t]) for t in (west, east))
            rest = [sch.orient_point(orient, *xy)[1] for t, xy in pins.items() if t not in ('p', 'n')]
            return wx >= ex, abs(wy - ey), -sum(wy - y for y in rest), sch.ORIENTS.index(orient)

        return min(sch.ORIENTS, key=across)
    elif role == 'gm' and 'g' in pins:
        ends = {'g': 'right' if inst['nodes'].get('d') in ('DP', 'OUTP') else 'left'}
        ends['d'] = 'top' if inst['role'] == 'nmos' else 'bottom'
    else:
        return 'R0'

    def score(orient):
        x0, y0, x1, y1 = _turned(box, orient)
        cost = 0
        for term, side in ends.items():
            if term in pins:
                x, y = sch.orient_point(orient, *pins[term])
                cost += {'left': x - x0, 'right': x1 - x, 'top': y1 - y, 'bottom': y - y0}[side]
        return cost

    return min(sch.ORIENTS, key=score)


def _distance(a, b):
    return abs(a[0] - b[0]) + abs(a[1] - b[1])


def _paths(a, b):
    """Shortest Manhattan options first, followed by nearby channel offsets."""
    ax, ay = a
    bx, by = b
    yield (a, (ax, by), b)
    yield (a, (bx, ay), b)
    for delta in (0, .5, -.5, 1, -1, 1.5, -1.5):
        x = sch.snap((ax + bx) / 2 + delta)
        y = sch.snap((ay + by) / 2 + delta)
        yield (a, (x, ay), (x, by), b)
        yield (a, (ax, y), (bx, y), b)


def _intersects(a, b, c, d):
    # The OA drawing API can split a new wire where it crosses an existing wire.
    return (max(min(a[0], b[0]), min(c[0], d[0])) <= min(max(a[0], b[0]), max(c[0], d[0]))
            and max(min(a[1], b[1]), min(c[1], d[1])) <= min(max(a[1], b[1]), max(c[1], d[1])))


def _wire(cell, net, path):
    wire = {'net': net, 'pts': [list(p) for p in path]}
    if is_bus(net):
        wire['bus'] = True
    cell['wires'].append(wire)


def _label(cell, net, a, b):
    vertical = a[0] == b[0]
    start = min(a, b)
    cell['labels'].append({'net': net, 'xy': list(start), 'orient': 'R90' if vertical else 'R0'})


def _nearby_pairs(pins, limit):
    """Return candidate pin pairs within routing distance, in stable distance order."""
    order = sorted(range(len(pins)), key=lambda i: pins[i][1][0])
    pairs = []
    for k, i in enumerate(order):
        a = pins[i][1]
        for j in order[k + 1:]:
            b = pins[j][1]
            if b[0] - a[0] > limit:
                break
            distance = _distance(a, b)
            if distance <= limit:
                pairs.append((distance, min(i, j), max(i, j)))
    return [(i, j) for _, i, j in sorted(pairs)]


def _route(cell, sites, boxes, priority):
    """Keep nearby terminals on the same wire and label disconnected groups."""
    occupied = defaultdict(set)
    arms = defaultdict(int)

    def columns(a, b):
        lo, hi = sorted((int(a[0] // 2), int(b[0] // 2)))
        return range(lo, hi + 1)

    def remember(a, b):
        for col in columns(a, b):
            occupied[col].add((a, b))

    def nearby(a, b):
        return set().union(*(occupied.get(col, ()) for col in columns(a, b)))

    trunks = [(tuple(a), tuple(b)) for wire in cell['wires'] for a, b in zip(wire['pts'], wire['pts'][1:])]
    for a, b in trunks:
        remember(a, b)
    taps = cell.get('bus_taps', {})
    endpoints = {p for group in sites.values() for p, _, _ in group}
    groups = defaultdict(list)

    def free(point, path, owner, net):
        """A candidate escape path from a terminal: no foreign terminal on it, no other instance, no other wire."""
        for f, t in zip(path, path[1:]):
            if any(sch._on_segment(other, f, t) for other in endpoints if other != point):
                # an escape never runs over another terminal (Virtuoso would not connect it; the checker flags it)
                return False
            if any(_inside(f, t, b) for n, b in boxes.items() if n != owner):
                return False
            if any(_intersects(f, t, a, b) and not (f == point and point in (a, b)
                                                    and taps.get(point, (None, None))[1] == net and (a, b) in trunks)
                   for a, b in nearby(f, t)):
                return False
        return True

    def bent(point, directions):
        """Fallback when every straight escape is blocked (a terminal boxed in by pins of the same master, e.g. a
        substrate pin between drain, source, gate and an extra terminal): step half-way towards the first blocking
        terminal, then turn out of the instance."""
        out = []
        for start in directions:
            dx, dy = (start[0] > point[0]) - (start[0] < point[0]), (start[1] > point[1]) - (start[1] < point[1])
            block = [o for o in endpoints if o != point and sch._on_segment(o, point, start)]
            reach = min((abs(o[0] - point[0]) + abs(o[1] - point[1]) for o in block), default=None)
            if not reach or reach < 2 * sch.GRID:
                continue
            step = sch.snap(reach / 2) if sch.snap(reach / 2) < reach else reach - sch.GRID
            mid = (round(point[0] + dx * step, 6), round(point[1] + dy * step, 6))
            for turn in directions:
                if (turn[0] == point[0]) == (start[0] == point[0]):
                    continue                      # same axis
                end = (mid[0], turn[1]) if dx else (turn[0], mid[1])
                if end not in endpoints:
                    out.append((point, mid, end))
        return out

    for net, pins in sites.items():
        for point, directions, owner in pins:
            for path in [(point, start) for start in directions] + bent(point, directions):
                start = path[-1]
                if start not in endpoints and free(point, path, owner, net):
                    break
            else:
                raise ValueError('No pin escape in %s for %s at %s' % (cell['name'], net, point))
            for f, t in zip(path, path[1:]):
                _wire(cell, net, (f, t))
                remember(f, t)
            arms[point] += 1
            arms[start] += 1
            groups[net].append((path[-2], start, point in taps))

    for net in sorted(groups, key=priority):
        # Join the closest existing groups while keeping labels available for long/disconnected routes.
        parts = [[i] for i in range(len(groups[net]))]
        pins = groups[net]
        linked = []
        limit = 30 if cell['role'] in ('active_top', 'split_top') else 11
        for i, j in _nearby_pairs(pins, limit):
            u = next(p for p in parts if i in p)
            v = next(p for p in parts if j in p)
            if u is v:
                continue
            a, b = pins[i][1], pins[j][1]
            if arms[a] >= 3 or arms[b] >= 3:
                continue
            for path in _paths(a, b):
                segs = [(f, t) for f, t in zip(path, path[1:]) if f != t]
                if not segs or any(_inside(f, t, box) for f, t in segs for box in boxes.values()):
                    continue
                blocked = False
                for f, t in segs:
                    for p, q in nearby(f, t):
                        if not _intersects(f, t, p, q):
                            continue
                        common = {f, t} & {p, q} & {a, b}
                        if common and not any(sch._on_segment(other, f, t)
                                              for other in (p, q) if other not in common) \
                                and not any(sch._on_segment(other, p, q)
                                            for other in (f, t) if other not in common):
                            continue
                        blocked = True
                        break
                    if blocked:
                        break
                if not blocked:
                    for edge in segs:
                        _wire(cell, net, edge)
                        remember(*edge)
                    arms[a] += 1
                    arms[b] += 1
                    linked.append((i, segs))
                    u.extend(v)
                    parts.remove(v)
                    break
        for part in parts:
            if any(pins[i][2] for i in part):
                continue
            edges = [edge for i, links in linked if i in part for edge in links]
            edge = max(edges, key=lambda e: _distance(*e), default=pins[part[0]][:2])
            _label(cell, net, *edge)


def _pin_escapes(point, box):
    x, y = point
    x0, y0, x1, y1 = box
    targets = [(sch.snap(x0 - .3125), y), (sch.snap(x1 + .3125), y),
               (x, sch.snap(y0 - .3125)), (x, sch.snap(y1 + .3125))]
    return sorted(targets, key=lambda p: _distance(point, p))


def place(cell, binding, geo, shapes, role, masters, floating=()):
    """Place centred roles with clearance measured from the actual master geometry."""
    if role == 'cap_unit':
        from .schematic_unit import cap_unit, plain_cap_unit
        if plain_cap_unit(cell):
            return cap_unit(cell, binding, geo, shapes)
    if role == 'tail_unit' and any(inst['name'].startswith('MSW') for inst in cell['instances']):
        from .schematic_unit import tail_unit
        return tail_unit(cell, binding, geo, shapes)
    places = slots(cell['instances'], role, masters)
    items = []
    for inst in cell['instances']:
        key = sch._master_key(inst, binding)
        local = sch._mk(inst, binding, geo, (0, 0))
        box = sch._bbox_of(key, geo, shapes)
        orient = _orientation(inst, role, local['pins'], box)
        items.append((inst, orient, _turned(box, orient)))
    width = max([b[2] - b[0] for _, _, b in items] or [1]) + (1.25 if role == 'active_top' else 2.75)
    heights = defaultdict(float)
    for inst, _, box in items:
        row = places[inst['name']][1]
        heights[row] = max(heights[row], box[3] - box[1])
    centres = {}
    y, previous = 0, 0
    for row in sorted(heights):
        if centres:
            gap = 1.125 if role in ('active_top', 'tail_unit') else 1.75
            y -= gap + (previous + heights[row]) / 2
        centres[row] = y
        previous = heights[row]
    lay = {'name': cell['name'], 'role': role, 'instances': [], 'wires': [], 'labels': [], 'pins': []}
    boxes, sites = {}, defaultdict(list)
    for inst, orient, box in items:
        name = inst['name']
        col, row = places[name]
        x0, y0, x1, y1 = box
        center = (x0 + x1) / 2
        if role == 'tail_unit':
            pins = sch._mk(inst, binding, geo, (0, 0), orient)['pins']
            align = next((t for t in ('OUT', 'g', 'p') if t in pins), None)
            if align:
                center = pins[align][0]
        x, y = sch.snap(col * width - center), sch.snap(centres[row] - (y0 + y1) / 2)
        item = sch._mk(inst, binding, geo, (x, y), orient)
        bbox = (x + x0, y + y0, x + x1, y + y1)
        boxes[name] = item['bbox'] = bbox
        item['slot'] = [col, row]
        lay['instances'].append(item)
        for term, point in item['pins'].items():
            if (name, term) not in floating:
                escapes = _pin_escapes(point, bbox)
                if role == 'active_top' and inst['role'] == 'cap' and term in ('p', 'n'):
                    # a fixed capacitor across the axis: straight out sideways, its net name clear of the body
                    other = item['pins']['n' if term == 'p' else 'p']
                    out = (sch.snap(bbox[0] - .8125), point[1]) if point[0] < other[0] else \
                        (sch.snap(bbox[2] + .8125), point[1])
                    escapes = [out] + escapes
                sites[str(inst['nodes'][term])].append((point, escapes, name))

    left = min([b[0] for b in boxes.values()] or [0]) - 3
    right = max([b[2] for b in boxes.values()] or [0]) + 3
    top = max([b[3] for b in boxes.values()] or [0])
    by_side = defaultdict(int)
    ports = cell['ports']
    active_rows = {}
    if role in ('active_top', 'split_top'):
        # Order each column by the terminal it serves. Align direct runs and
        # leave a regular pitch for terminals that share a horizontal level.
        ordered = []
        for side in ('left', 'right'):
            side_ports = [p for p in ports if port_side(p, role) == side]
            for p in side_ports:
                net = p['name']
                terminals = sites.get(net, [])
                closest = sorted(terminals, key=lambda t: t[0][0], reverse=side == 'right')
                active_rows[net] = closest[0][0][1] if closest else top
            side_ports.sort(key=lambda p: (-active_rows[p['name']], _leg(p['name'])))
            previous = top + .5
            for p in side_ports:
                net = p['name']
                previous = active_rows[net] = min(previous - .25, active_rows[net])
            ordered.extend(side_ports)
        ports = ordered
    for port in ports:
        name = port['name']
        side = port_side(port, role)
        x = sch.snap(left if side == 'left' else right)
        y = sch.snap(active_rows.get(name, top - by_side[side] * .5))
        by_side[side] += 1
        xy = (x, y)
        lay['pins'].append(dict(port, xy=list(xy), side=side, orient='R0' if side == 'left' else 'MY'))
    taps = {}
    for port in ports:
        bus_port = port['name']
        match = BUS.fullmatch(bus_port)
        if not match or bus_port in sites:
            continue
        members = {net: points for net, points in sites.items()
                   if (bit := BIT.fullmatch(net)) and bit[1] == match[1] and int(bit[2]) <= int(match[2])}
        if not members:
            continue
        spine = sch.snap(left + 1)
        ys = set()
        for net, points in members.items():
            y = points[0][0][1]
            while y in ys:
                y -= .25
            ys.add(y)
            tap, escape = (spine, y), (spine + .5, y)
            sites[net].insert(0, (tap, [escape], None))
            taps[tap] = bus_port, net
        trunk = [(spine, max(ys) + .5), *((spine, y) for y in sorted(ys, reverse=True))]
        _wire(lay, bus_port, trunk)
        _label(lay, bus_port, trunk[0], trunk[1])
    if taps:
        lay['bus_taps'] = taps
    priorities = {'SWG': 0, 'SW': 1, 'BOT_P': 2, 'BOT_N': 2}
    priority = lambda n: (n in ('VDD', 'VDDB', 'VSS', '0'), priorities.get(n, 3),
                          0 if n in active_rows else 1, n)
    _route(lay, sites, boxes, priority)
    for tap, (_, net) in taps.items():
        _label(lay, net, tap, (tap[0] + .5, tap[1]))
    return lay


def _label_box(label):
    x, y = label['xy']
    h = label.get('h', .0625)
    w = .72 * h * len(label.get('display', label['net']))
    just = label.get('just', 'lowerLeft')
    x0 = -w if just.endswith('Right') else 0
    y0 = -h if just.startswith('upper') else 0
    box = _turned((x0, y0, x0 + w, y0 + h), label.get('orient', 'R0'))
    return x + box[0], y + box[1], x + box[2], y + box[3]


def _label_candidates(label, segments):
    anchor = label['xy']
    attached = [(a, b) for a, b in segments if sch._on_segment(anchor, a, b)]
    for a, b in sorted(attached, key=lambda edge: -_distance(*edge)):
        start, end = sorted((a, b))
        mid = [sch.snap((f + t) / 2) for f, t in zip(start, end)]
        orient = 'R90' if a[0] == b[0] and not label.get('display') else 'R0'
        # The wire label attaches by position. Vertices can resolve to another OA shape.
        distance = _distance(start, end)
        points = []
        if distance >= 2 * sch.GRID:
            step = [(t - f) / distance * sch.GRID for f, t in zip(start, end)]
            points.extend([mid, [f + d for f, d in zip(start, step)], [t - d for t, d in zip(end, step)]])
        if anchor not in (start, end):
            points.append(anchor)
        points.extend((start, end))
        for xy in points:
            for just in (label.get('just', 'lowerLeft'), 'lowerRight', 'upperLeft', 'upperRight'):
                yield dict(label, xy=xy, just=just, orient=orient)


def arrange_labels(lay):
    """Anchor names against free space beside the wire that carries them."""
    occupied = [i['bbox'] for i in lay['instances']]
    wires = defaultdict(list)
    for wire in lay['wires']:
        wires[wire['net']].extend(zip(wire['pts'], wire['pts'][1:]))
    for label in lay['labels']:
        for candidate in _label_candidates(label, wires[label['net']]):
            box = _label_box(candidate)
            if not any(_overlap(box, other) for other in occupied):
                label.update(candidate)
                occupied.append(box)
                break


def wire_crossings(lay):
    """Count unique unjoined crossings between different nets."""
    horizontal, vertical = [], []
    for wire in lay['wires']:
        for a, b in zip(wire['pts'], wire['pts'][1:]):
            if a[1] == b[1] and a[0] != b[0]:
                horizontal.append((wire['net'], a[1], *sorted((a[0], b[0]))))
            elif a[0] == b[0] and a[1] != b[1]:
                vertical.append((wire['net'], a[0], *sorted((a[1], b[1]))))
    # Endpoint overlaps are checked by the electrical connectivity checker.
    vertical.sort(key=lambda segment: segment[1])
    columns = [segment[1] for segment in vertical]
    crossings = set()
    for hnet, y, left, right in horizontal:
        lo, hi = bisect_right(columns, left), bisect_left(columns, right)
        crossings.update((x, y) for vnet, x, low, high in vertical[lo:hi] if hnet != vnet and low < y < high)
    return crossings


def _unit_errors(lay):
    items = {i['name']: i for i in lay['instances']}
    axis = items['MSW']['pins']['g'][0]
    errors = []
    if abs(items['INV']['pins']['OUT'][0] - axis) > sch.GRID:
        errors.append('inverter and switch gate are off the centre line')
    caps = {i['nodes'].get('p'): i for i in items.values() if i['role'] == 'cap'}
    if {'P', 'N'} <= caps.keys():
        resistors = {i['nodes'].get('n'): i for i in items.values() if i['role'] == 'res'}
        pairs = [(caps['P'], caps['N']), (resistors[caps['P']['nodes']['n']], resistors[caps['N']['nodes']['n']])]
        for left, right in pairs:
            for term in ('p', 'n'):
                x, y = left['pins'][term]
                xx, yy = right['pins'][term]
                if abs(x + xx - 2 * axis) > sch.GRID or abs(y - yy) > sch.GRID:
                    errors.append('%s and %s are not mirrored' % (left['name'], right['name']))
                    break
    left_order = [p['name'] for p in lay['pins'] if p.get('side') == 'left']
    right_order = [p['name'] for p in lay['pins'] if p.get('side') == 'right']
    # right column: differential (N, P), single-ended with its return pin (RTN, P), or single-ended returning to the
    # ground rail itself (P alone: a naming-v1 aux unit on the tank)
    if left_order != ['SW', 'VDD', 'VSS'] or right_order not in (['N', 'P'], ['RTN', 'P'], ['P']):
        errors.append('cap unit pins are outside their column order')
    return errors


def geometry_errors(lay):
    """Report device collisions, off-grid or obstructed wires, and misplaced pins."""
    problems = []
    instances = [i for i in lay['instances'] if 'bbox' in i]
    # Wires in role-based layouts can always use a labeled gap to avoid a
    # crossing. Hand-drawn magnet templates may have two winding crossovers.
    budget = 0 if 'role' in lay else 2
    crossings = wire_crossings(lay)
    if len(crossings) > budget:
        problems.append('%d wire crossings exceed the budget of %d' % (len(crossings), budget))
    if lay.get('role') == 'cap_unit':
        problems.extend(_unit_errors(lay))
    for a, b in combinations(instances, 2):
        if _overlap(a['bbox'], b['bbox']):
            problems.append('%s overlaps %s' % (a['name'], b['name']))
    for point, (bus, member) in lay.get('bus_taps', {}).items():
        adjacent = {w['net'] for w in lay['wires'] if list(point) in w['pts']}
        if not {bus, member} <= adjacent:
            problems.append('%s is missing a tap on %s' % (member, bus))
    segments = [(a, b, w['net']) for w in lay['wires'] for a, b in zip(w['pts'], w['pts'][1:])]
    labels = {lab['net'] for lab in lay['labels']}
    circuit_nets = {item['nodes'][term] for item in lay['instances'] for term in item['pins']}
    circuit_nets.update(bus for bus, _ in lay.get('bus_taps', {}).values())
    for pin in lay['pins']:
        name = pin['name']
        if any(sch._on_segment(pin['xy'], a, b) for a, b, _ in segments):
            problems.append('%s pin touches a wire' % name)
        if name in circuit_nets and name not in labels:
            problems.append('%s pin has no same-name circuit label' % name)
    joints = defaultdict(set)
    for wire in lay['wires']:
        for p in (wire['pts'][0], wire['pts'][-1]):
            joints[(wire['net'], tuple(p))].add(id(wire))
    for wire in lay['wires']:
        ends = {tuple(p) for p in wire['pts']}
        # a bent pin escape (two wires) leaves its own device through a joint inside the device box
        for p in list(ends):
            for other in lay['wires']:
                if id(other) in joints.get((wire['net'], p), ()) and other is not wire:
                    ends.update(tuple(q) for q in other['pts'])
        for a, b in zip(wire['pts'], wire['pts'][1:]):
            off_grid = any(sch.snap(v) != v for p in (a, b) for v in p)
            if off_grid or (a[0] != b[0] and a[1] != b[1]):
                problems.append('%s has an off-grid or diagonal wire' % wire['net'])
                continue
            for item in instances:
                pins = {xy for t, xy in item['pins'].items() if str(item['nodes'][t]) == wire['net']}
                own = pins.intersection((tuple(a), tuple(b))) or pins.intersection(ends)
                if _inside(a, b, item['bbox']) and not own:
                    problems.append('%s crosses %s' % (wire['net'], item['name']))
    if lay.get('role') is not None:
        labels = [(lab['net'], _label_box(lab)) for lab in lay['labels'] if not lab.get('hidden')]
        for net, box in labels:
            for item in instances:
                if _overlap(box, item['bbox']):
                    problems.append('%s label overlaps %s' % (net, item['name']))
        for (a, x), (b, y) in combinations(labels, 2):
            if _overlap(x, y):
                problems.append('%s and %s labels overlap' % (a, b))
    for side in ('left', 'right'):
        pins = [p for p in lay['pins'] if p.get('side') == side]
        ys = [p['xy'][1] for p in pins]
        if len({p['xy'][0] for p in pins}) > 1 or any(a <= b for a, b in zip(ys, ys[1:])):
            problems.append('%s pins are outside their column order' % side)
    return problems
