"""The oscillation frequency a design will have after layout, from the one measured before layout and a table of parasitic
elements (vco_studio/measure/elements.py).

The largest effect a pre-layout netlist misses is in the switched array: the wiring over a wide switch adds capacitance to the
nodes between the unit capacitors and the switch. It grows with the switch and counts only while the unit is disconnected,
so it takes tuning range. Two sources of the table, one calculation:

``estimate``   the first design. ``estimate(design_dir)`` writes the elements of every array switch from its width and length with
               general factors of the oxide permittivity, for no technology in particular: an order of magnitude. No wiring
               of the tank, every unit connected at the core.
``annotated``  a layout context file (elements.SCHEMA) (`launch run --layout-context FILE`) replaces it. Its elements
               follow the switch width, so they change when the design changes the switch. Wiring of the tank nodes sits at the
               contact point its node name states; the optional ``tank`` section gives the inductance between those points.

The tank is solved as it is: one inductor with contact points, a capacitance at each, resonance = the lowest root of
det(I - w^2 L C) = 0 (``predict``). The inner-node elements count in the units that are off, in series with the unit capacitors.

The flow holds it in the cell: ``attach`` puts the source into ``cell['layout_view']`` when the design starts, ``note_scan`` keeps
what a tank scan measured of the tank, ``frequencies`` gives the frequency after layout of measured states. A cell without
the key (every design begun before, or with ``cell.layout_estimate=false``) is judged on what was measured.
"""
from __future__ import annotations

import math
from pathlib import Path

from ..kernel import prelayout
from ..kernel.common import read_json
from ..measure import elements as E

SCHEMA = E.SCHEMA
KIND = 'layout_context'
VIEW = 'layout_view'                   # cell key
OPTION = 'layout_estimate'             # cell setting, taken when the design starts
CORE = 'gm'                            # slot of the contact points of the core in the tank section
CONTACT_GATE = 'contact_gate'          # an entry of `includes`: the contacts of a transistor against its gate; what the
                                       # pre-layout model options of a PDK add too (kernel/prelayout.py)

# The general estimate, per um of switch width and per side: multiples of the permittivity of silicon dioxide (3.9 e0 =
# 0.0345 fF/um). Fringe capacitance per width hardly changes with the node: the distances and the metal shrink together.
# CONTACTS is the part of TO_GATE a netlist with the pre-layout model options of the PDK counts itself.
OXIDE_F_PER_UM = 3.9 * 8.854e-18
TO_GATE, CONTACTS, ACROSS, TO_GROUND = 3.0, 1.0, 3.0, 1.5
FAR = 0.25                             # a device this far from the size its element was taken at


class ContextError(ValueError):
    """The layout context file cannot be used for this design (exit code 2 at the command line)."""


# ------------------------------------------------------------------------------------------------ resonance
def resonance(l_h, c_f):
    """Lowest resonance (Hz) of capacitances ``c_f`` (F) at the contact points of one inductor (``l_h``: matrix, H)."""
    import numpy as np
    value = max(np.linalg.eigvals(np.asarray(l_h, float) * np.asarray(c_f, float)[None, :]).real)
    return 1.0 / (2 * math.pi * math.sqrt(value)) if value > 0 else None


def capacitance(f_hz, l_h):
    return 1.0 / ((2 * math.pi * float(f_hz)) ** 2 * float(l_h))


def weights(register):
    """Share of each switched unit of a register: 1, 2, 4 ... on binary lines, equal on thermometer lines."""
    n = int(register['bits'])
    w = [2 ** k for k in range(n)] if register.get('encoding', 'binary') == 'binary' else [1] * n
    return [x / sum(w) for x in w]


def connected(register, code):
    """[is the unit connected] at a code. ``zero_all_on``: a line at 0 connects its unit."""
    n, code = int(register['bits']), int(code)
    lines = [bool(code >> k & 1) for k in range(n)] if register.get('encoding', 'binary') == 'binary' else [k < code for k in range(n)]
    return [not x for x in lines] if register.get('polarity', 'zero_all_on') == 'zero_all_on' else lines


def inner(on_f, off_f):
    """Differential capacitance between the inner nodes of a disconnected unit: on = its two capacitors in series, off = that in
    series with the inner nodes."""
    return on_f * off_f / (on_f - off_f)


def off_after_layout(on_f, off_f, extra_f):
    """Capacitance of a disconnected unit with ``extra_f`` more between its inner nodes."""
    c = inner(on_f, off_f) + extra_f
    return on_f * c / (on_f + c)


def differential(side_a, side_b, across):
    """What two capacitances to nodes at rest and one across are between the two sides."""
    return across + (side_a * side_b / (side_a + side_b) if side_a and side_b else 0.0)


def predict(tank, f_hz, codes, scale=1.0):
    """The frequency after layout of the state ``codes`` ({register: code}) measured at ``f_hz`` before layout. The capacitance the
    measured frequency means at the core, less what the arrays hold in that state, stays at the core. ``scale``: the
    capacitance of the arrays in this condition over that in ``tank`` (a process corner)."""
    c = list(tank['wiring_f'])
    rest = capacitance(f_hz, tank['l_h'])
    for bank in tank['banks']:
        for on, off, off_layout, tap, is_on in zip(bank['on_f'], bank['off_f'], bank['off_layout_f'], bank['tap'],
                                                   connected(bank['register'], codes[bank['register']['name']])):
            rest -= scale * (on if is_on else off)
            c[tap] += scale * (on if is_on else off) + (0.0 if is_on else off_layout - off)
    c[tank['core']] += rest
    return resonance([[tank['l_h'] * x for x in row] for row in tank['matrix']], c)


# ------------------------------------------------------------------------------------------------ the arrays of a design
class Arrays:
    """The switched units of a generated design: per register and unit the cells that make it, each with its switch and its two
    inner nodes (names of the circuit). A cell that switches to a rail has no such pair and is left out."""

    def __init__(self, design_dir):
        from . import components as C
        from ..kernel import naming
        from ..kernel.array_scaling import bank_cells
        self.folder = Path(design_dir)
        self.design = E.Hierarchy.of(self.folder)
        self.project = read_json(self.folder / 'project.json')
        slots = C.slots(self.project)
        self.main = C.name(slots, C.BANK)
        self.tank_nets = ()
        self.registers, self.units, self.at = {}, {}, {}
        for slot in slots:
            if slot['role'] not in (C.BANK, C.AUX) or not slot['registers']:
                continue
            reg = slot['registers'][0]
            self.registers[reg['name']] = reg
            line = {naming.bit_name(reg['name'], k, self.design.graph): k for k in range(int(reg['bits']))}
            units = self.units[reg['name']] = [[] for _ in line]
            for cell in dict.fromkeys(bank_cells(self.design.graph, reg['name'])):
                switch = next(i for i in self.design.cells[cell]['instances'] if i['role'] == 'nmos')
                for path in self.design.paths(cell):
                    if any(self.design.outer(path + '/' + switch['nodes'][s]) != path + '/' + switch['nodes'][s] for s in 'ds'):
                        continue                 # one side of the switch is a rail: no pair of inner nodes
                    k = line[self.design.outer(path + '/SW')]
                    units[k].append({'path': path, 'switch': path + '/' + switch['name'], 'gate': switch['nodes']['g'],
                                     'sides': (switch['nodes']['d'], switch['nodes']['s'])})
                    self.at[path] = (reg['name'], k)
            if reg['name'] == self.main:
                self.tank_nets = tuple(self.design.outer(units[0][0]['path'] + '/' + n) for n in ('P', 'N')) if units[0] else ()

    def width_um(self, cell):
        return self.design.size(self.design.shown(cell['switch']), 'w')


def estimate(design_dir):
    """The element table of a design from the width and length of its array switches (module docstring, ``estimate``). The
    capacitance across falls with a gate longer than the shortest one of the device: the two sides are farther apart."""
    arrays = Arrays(design_dir)
    to_gate = TO_GATE - (CONTACTS if _models_count_contacts(arrays.folder) else 0.0)
    design, roles = arrays.design, read_json(arrays.folder / 'binding.json').get('roles') or {}
    rows = []
    for cells in (c for units in arrays.units.values() for c in units):
        for cell in cells:
            name, width = design.shown(cell['switch']), arrays.width_um(cell)
            device = design.device(name)
            length = float(device['parameters']['l'])
            shortest = ((roles.get(device.get('binding_role') or device['role']) or {}).get('limits') or {}).get('l') or [length]
            near = 3 / (length / float(shortest[0] or length) + 2)
            net = lambda n: design.shown_net(cell['path'], n)
            sides = [net(n) for n in cell['sides']]
            at = design.shown(cell['path'])
            for side, node in zip(('d', 's'), sides):
                rows += [E.follow('%s/%s.%s' % (at, side, what), 'C', [node, other], name, 'w', width, k * OXIDE_F_PER_UM)
                         for what, other, k in (('gate', net(cell['gate']), to_gate), ('ground', E.GROUND, TO_GROUND))]
            rows.append(E.follow('%s/across' % at, 'C', sides, name, 'w', width, ACROSS * near * OXIDE_F_PER_UM))
    return rows


def _models_count_contacts(design_dir):
    """Is a design generated with the pre-layout model options of its PDK applied (manifest)?"""
    path = Path(design_dir) / 'manifest.json'
    return ((read_json(path).get(prelayout.KEY) or {}) if path.is_file() else {}).get('applied') is True


def sort_elements(arrays, rows):
    """What the elements are to the tank: ({(register, unit): F between the inner nodes}, {place: F between the two sides of the
    tank}, [(id, why) that would count and is left out]). A place is the schematic name of the cell, module or device the
    node name points into, None for the net itself. Every net that is neither an inner node nor the tank (gate, supply,
    bias, control) is at rest for the oscillation; an element between two such nets does nothing to it."""
    design = arrays.design
    inside, outside, unused = {}, {}, []
    side_of = {design.outer(c['path'] + '/' + n): (c['path'], i) for units in arrays.units.values() for cells in units for c in cells
               for i, n in enumerate(c['sides'])}
    for row in E.at_design(rows, design):
        nets = [design.net(n) for n in row['nodes']]
        ends = [side_of.get(n) for n in nets]
        tank = [arrays.tank_nets.index(n) if n in arrays.tank_nets else None for n in nets]
        if row['type'] != 'C':
            if any(ends) or any(t is not None for t in tank):
                unused.append((row['id'], 'only capacitors are used'))
            continue
        if ends[0] and ends[1] and ends[0][0] == ends[1][0]:
            inside.setdefault(ends[0][0], [0.0, 0.0, 0.0])[2] += row['value']
        elif any(ends) and any(t is not None for t in tank) or all(ends):
            unused.append((row['id'], 'couples an inner node to the tank or to another unit'))
        elif any(ends):
            path, i = next(e for e in ends if e)
            inside.setdefault(path, [0.0, 0.0, 0.0])[i] += row['value']
        elif any(t is not None for t in tank):
            node, i = next((n, t) for n, t in zip(row['nodes'], tank) if t is not None)
            place = design.split(node)[0] or None
            if nets[0] != nets[1]:
                outside.setdefault(place, [0.0, 0.0, 0.0])[2 if None not in tank else i] += row['value']
    units = {}
    for path, parts in inside.items():
        units[arrays.at[path]] = units.get(arrays.at[path], 0.0) + differential(*parts)
    return units, {place: differential(*parts) for place, parts in outside.items()}, unused


# ------------------------------------------------------------------------------------------------ the measured file
def _tank_section(tank):
    taps, matrix = tank.get('taps'), tank.get('l_diff_h')
    if not isinstance(taps, list) or not taps or not isinstance(matrix, list) or len(matrix) != len(taps) \
            or any(not isinstance(row, list) or len(row) != len(taps) for row in matrix):
        raise ContextError('tank: l_diff_h must be a square matrix over taps')
    for i, row in enumerate(matrix):
        if any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) for x in row) or row[i] <= 0:
            raise ContextError('tank.l_diff_h[%d]: finite numbers with a positive own inductance are required' % i)
    names = [t.get('net') if isinstance(t, dict) else None for t in taps]
    if None in names or len(set(names)) != len(names):
        raise ContextError('every tank.taps entry needs its own net')
    if not any(t.get('slot') == CORE for t in taps):
        raise ContextError('no contact point of the core (slot "%s") in tank.taps' % CORE)


def check_context(doc, structure=None, pdk=None):
    """A layout context document that can be used for a structure on a PDK; ContextError names what is wrong."""
    if not isinstance(doc, dict) or doc.get('schema') != SCHEMA:
        raise ContextError('not a %s document' % SCHEMA)
    refused = E.unsupported(doc)
    if refused:
        raise ContextError(refused)
    if doc.get('structure') is None:
        raise ContextError('the file names no structure: it still has the port names of the extraction. Make the file for the design '
                           'first: measure layout-context --elements FILE --design GEN --post DIR -o OUT')
    for key, want in (('structure', structure), ('pdk', pdk)):
        if want is not None and doc.get(key) != want:
            raise ContextError('the layout context is for the %s %s, the design is %s' % (key, doc.get(key), want))
    try:
        E.check(doc.get('elements'))
    except E.ElementError as exc:
        raise ContextError(str(exc)) from exc
    if doc.get('tank') is not None:
        _tank_section(doc['tank'])
    return doc


def load_context(path, structure=None, pdk=None):
    """{'path', 'hash', 'data'} of a file, checked."""
    from ..kernel import artifacts
    path = Path(path).resolve()
    try:
        doc = read_json(path)
    except (OSError, ValueError) as exc:
        raise ContextError('%s cannot be read: %s' % (path, exc)) from exc
    return {'data': check_context(doc, structure, pdk), **{k: artifacts.source(KIND, path)[k] for k in ('path', 'hash')}}


def setting(options, path=None, structure=None, pdk=None):
    """What a new design takes: None (off), {'source': 'estimate'}, or the measured file. ``options``: the cell settings of the
    task, of which ``layout_estimate`` is taken out."""
    on = (options or {}).pop(OPTION, True)
    if path:
        return dict(load_context(path, structure, pdk), source='annotated')
    return {'source': 'estimate'} if on else None


def unchanged(have, options, path=None):
    """Do the settings given again agree with those the design was started with (``have``: `setting`)? What is not given does."""
    on = (options or {}).pop(OPTION, None)
    if path and (have or {}).get('hash') != load_context(path)['hash']:
        return False
    return on is None or bool(on) == bool(have) or bool(path)


# ------------------------------------------------------------------------------------------------ the cell
def attach(cell, project, given):
    """Turn the estimate on for a cell (in place) as its task states (``given``: `setting`; None leaves it off)."""
    if not given:
        return None
    view = {'source': given['source'], 'temp_c': project['parameters'].get('temp_c')}
    if view['source'] == 'annotated':
        doc = given['data']
        check_context(doc, '%s/%s' % (cell['family'], cell['variant']), cell['pdk'])
        view.update(elements=doc['elements'], includes=list(doc.get('includes') or []), tank=doc.get('tank'),
                    file={k: given[k] for k in ('path', 'hash')})
    cell[VIEW] = view
    return view


def view_of(cell):
    return (cell or {}).get(VIEW)


def needs_scan(cell):
    """Is a tank scan to be made for the estimate? Asked for once: a scan that does not give the tank will not the next time."""
    view = view_of(cell)
    if not view or view.get('scan') or view.get('asked'):
        return False
    view['asked'] = True
    return True


def _own_code(conf):
    """Does the register follow the main code (one array in two parts), so that its units switch with it?"""
    return bool((conf or {}).get('track')) and not (conf or {}).get('split')


def note_scan(cell, project, low, high):
    """Keep what a tank scan measured of the tank at the two end codes: the inductance at the port and the capacitance of every
    array, with the sizing they belong to. In place; a scan at another temperature (a corner) or without the breakdown
    changes nothing."""
    view = view_of(cell)
    if not view or not low or not high or view.get('temp_c') != project['parameters'].get('temp_c'):
        return
    from . import components as C
    main, arrays = C.name(project, C.BANK), {}
    for reg, conf in (project.get('registers') or {}).items():
        a, b = (((r.get('breakdown') or {}).get('array_' + reg) or {}).get('C_F') for r in (low, high))
        if (reg == main or _own_code(conf)) and isinstance(a, (int, float)) and isinstance(b, (int, float)) and a > b > 0:
            arrays[reg] = (float(a), float(b))
    if main not in arrays or not low.get('f_hz') or not high.get('f_hz') or high['f_hz'] <= low['f_hz']:
        return
    x = [1 / (2 * math.pi * float(r['f_hz'])) ** 2 for r in (low, high)]
    view['scan'] = {'l_h': (x[0] - x[1]) / sum(a - b for a, b in arrays.values()), 'on_f': {r: a for r, (a, b) in arrays.items()},
                    'off_f': {r: b for r, (a, b) in arrays.items()}, 'at': _sizing(project)}


def _sizing(project):
    from . import components as C
    par, slots = project['parameters'], C.slots(project)
    knobs = lambda what: {r: float(par.get(p, 1.0)) for r, p in C.bank_knobs(slots, what).items()}
    return {'L_scale': float(par.get('L_scale', 1.0)), 'capacitance': knobs('capacitance'), 'switch': knobs('switch_width')}


def _scaled(noted, project):
    """The scanned tank at the sizing of another design of the cell: inductance and arrays in proportion to their knobs, the
    inner-node capacitance of a disconnected unit in proportion to its switch."""
    at, now = noted['at'], _sizing(project)
    ratio = lambda kind, r: now[kind].get(r, 1.0) / at[kind].get(r, 1.0)
    out = {'l_h': noted['l_h'] * now['L_scale'] / at['L_scale'], 'on_f': {}, 'off_f': {}}
    for r, on in noted['on_f'].items():
        size, c = ratio('capacitance', r), inner(on, noted['off_f'][r]) * ratio('switch', r)
        out['on_f'][r], out['off_f'][r] = on * size, on * c / (on + c) * size
    return out


def _contacts(section, arrays):
    """(names, matrix over its core element, core index, {unit: index}, note) of the inductor. One point for everything without
    the section, or when it has not the units of this design."""
    one = (['core'], [[1.0]], 0, {})
    if not section:
        return (*one, None)
    points, l = section['taps'], section['l_diff_h']
    core = max((i for i, p in enumerate(points) if p.get('slot') == CORE), key=lambda i: l[i][i])
    at = {int(p['bit']): i for i, p in enumerate(points) if p.get('slot') == arrays.main and p.get('bit') is not None}
    n = int(arrays.registers[arrays.main]['bits'])
    if set(at) != set(range(n)):
        return (*one, 'the contact points are those of the units %s, this array has %d: every unit is taken at the core' % (sorted(at), n))
    return [p['net'] for p in points], [[x / l[core][core] for x in row] for row in l], core, at, None


def tank_of(cell, design_dir):
    """The tank ``predict`` takes, of a generated design of the cell, with the record of what it was made from. None without an
    estimate for the cell or before its first tank scan."""
    view = view_of(cell)
    if not view or not view.get('scan'):
        return None
    arrays = Arrays(design_dir)
    noted = _scaled(view['scan'], arrays.project)
    units, places, unused = sort_elements(arrays, view['elements'] if view.get('elements') is not None else estimate(design_dir))
    names, matrix, core, at, note = _contacts(view.get('tank'), arrays)
    wiring = [0.0] * len(names)
    for place, c in places.items():
        reg, unit = arrays.at.get(arrays.design.inside(place), (None, None)) if place else (None, None)
        wiring[names.index(place) if place in names else at.get(unit, core) if reg == arrays.main else core] += c
    banks = []
    for reg, on in noted['on_f'].items():
        share = weights(arrays.registers[reg])
        on_f, off_f = [on * w for w in share], [noted['off_f'][reg] * w for w in share]
        banks.append({'register': arrays.registers[reg], 'on_f': on_f, 'off_f': off_f,
                      'off_layout_f': [off_after_layout(a, b, units.get((reg, k), 0.0)) for k, (a, b) in enumerate(zip(on_f, off_f))],
                      'tap': [at.get(k, core) if reg == arrays.main else core for k in range(len(share))]})
    record = {'source': view['source'], 'l_h': noted['l_h'], 'bank_on_ff': _ff(sum(noted['on_f'].values())),
              'bank_off_ff': _ff(sum(noted['off_f'].values())),
              'inner_nodes_ff': {reg: [_ff(units.get((reg, k), 0.0)) for k in range(len(b['on_f']))] for b in banks
                                 for reg in [b['register']['name']]},
              'off_state_ff': _ff(sum(sum(b['off_layout_f']) - sum(b['off_f']) for b in banks)), 'wiring_ff': _ff(sum(wiring)),
              'contact_points': len(names), 'switch_w_um': {reg: [round(sum(arrays.width_um(c) for c in cells), 3) for cells in arrays.units[reg]]
                                                          for reg in noted['on_f']}}
    if view.get('file'):
        record['file'] = dict(view['file'])
    notes = [note] if note else []
    if unused:
        reasons = sorted({why for _, why in unused})
        notes.append('%d elements left out (%s): %s' % (len(unused), '; '.join(reasons), ', '.join(i for i, _ in unused[:8])))
    notes += _far(view, arrays) + _counted_twice(view, arrays)
    if notes:
        record['notes'] = notes
    return {'l_h': noted['l_h'], 'taps': names, 'matrix': matrix, 'core': core, 'wiring_f': wiring, 'banks': banks, 'record': record}


def _far(view, arrays):
    """Elements that follow another device than an array switch are good near the size they were taken at only."""
    switches, far = {arrays.design.shown(c['switch']) for units in arrays.units.values() for cells in units for c in cells}, {}
    for row in view.get('elements') or ():
        s = row.get('scale')
        if s and s['instance'] not in switches and s['ref']:
            k = arrays.design.size(s['instance'], s['param']) / s['ref']
            if abs(k - 1) > FAR:
                far[s['instance']] = k
    return ['elements of %s were taken at another size (now x%s)' % (', '.join(sorted(far)), ', x'.join('%.2f' % far[k] for k in sorted(far)))] \
        if far else []


def holds_contacts(cell):
    return CONTACT_GATE in ((view_of(cell) or {}).get('includes') or ())


def settle_models(cell, project):
    """The pre-layout model options of the starting project of a cell (in place). A new project of a PDK that has them uses them
    (catalog.default_project); the elements of a layout that already hold the contacts against the gate turn them off. A
    project without the key has a PDK without them and stays as it is."""
    if prelayout.KEY in project and holds_contacts(cell):
        project[prelayout.KEY] = False


def _counted_twice(view, arrays):
    """A netlist whose models already add the contacts against the gate, judged with elements that hold them too: said in the
    record, with an upper bound. The general estimate leaves its part out instead."""
    if CONTACT_GATE not in (view.get('includes') or ()) or not _models_count_contacts(arrays.folder):
        return []
    cells = [c for units in arrays.units.values() for group in units for c in group]
    gates = {arrays.design.outer(c['path'] + '/' + c['gate']) for c in cells}
    sides = {arrays.design.outer(c['path'] + '/' + n) for c in cells for n in c['sides']}
    total = 0.0
    for row in E.at_design(view['elements'], arrays.design):
        nets = {arrays.design.net(n) for n in row['nodes']}
        total += row['value'] if row['type'] == 'C' and nets & gates and nets & sides else 0.0
    return ['the netlist before layout already has the contacts against the gate (%s): up to %.1f fF of the elements to the gates are '
            'counted twice' % (prelayout.KEY, total * 1e15)]


def _ff(value):
    return round(value * 1e15, 2)


def frequencies(cell, states):
    """[frequency after layout] and the record, for measured states [(design_dir, main code, f_hz[, f_typical_hz])] of one design. A
    corner state gives the typical frequency of the same code: the arrays are taken to change like the whole tank. (None,
    None) without an estimate; (None, {'error'}) when it cannot be made: the caller then judges what was measured."""
    if not view_of(cell):
        return None, None
    try:
        out, record = [], None
        for design_dir, code, f_hz, *typical in states:
            tank = tank_of(cell, design_dir)
            if tank is None:
                return None, {'error': 'no tank scan of this cell yet'}
            scale = (float(typical[0]) / float(f_hz)) ** 2 if typical and typical[0] else 1.0
            out.append(predict(tank, f_hz, {b['register']['name']: int(code) for b in tank['banks']}, scale))
            record = record or tank['record']
        return (out, record) if all(out) else (None, {'error': 'no resonance'})
    except (OSError, KeyError, TypeError, ValueError, ZeroDivisionError, StopIteration) as exc:
        return None, {'error': '%s: %s' % (type(exc).__name__, str(exc)[:160])}


def frequency(cell, design_dir, code, f_hz):
    """The frequency after layout of one measured state; ``f_hz`` itself without an estimate."""
    out = frequencies(cell, [(design_dir, code, f_hz)])[0] if design_dir else None
    return out[0] if out else f_hz


# ------------------------------------------------------------------------------------------------ band of an evaluation
BAND = ('f_lo_hz', 'f_hi_hz', 'center_hz', 'tr_pct')


def band(fs):
    lo, hi = min(fs), max(fs)
    return {'f_lo_hz': lo, 'f_hi_hz': hi, 'center_hz': (lo + hi) / 2, 'tr_pct': (hi - lo) / ((lo + hi) / 2) * 100}


def measured(e):
    """The band numbers of an evaluation as they were measured (before layout), whatever it was judged on."""
    return dict({k: (e or {}).get(k) for k in BAND}, **((e or {}).get('pre_layout') or {}))


def summary(e):
    """What a record says of the design after layout: source and file, typical and guaranteed band, each with the one measured
    before layout. None for an evaluation without the estimate."""
    if not (e or {}).get('pre_layout'):
        return None
    keep = lambda b: {k: b.get(k) for k in BAND}
    made, out = e.get('layout_estimate') or {}, {'typical': dict(keep(e), pre_layout=keep(e['pre_layout']))}
    guaranteed = (e.get('pvt') or {}).get('band') or {}
    if guaranteed.get('pre_layout'):
        out['guaranteed'] = dict(keep(guaranteed), pre_layout=keep(guaranteed['pre_layout']))
    return dict({k: made[k] for k in ('source', 'file', 'off_state_ff', 'wiring_ff', 'notes') if made.get(k) is not None}, **out)


# ------------------------------------------------------------------------------------------------ the array on its own
def bank_summary(cell, design_dir, register, summary):
    """The capacitance and Q per code of an array measured on its own (bankpre.summarize) with the elements at its inner nodes. The
    loss of a disconnected unit is that of its inner nodes (bias resistors): more capacitance there lowers the share of
    the voltage they see. Unchanged without an estimate."""
    view = view_of(cell)
    c = (summary or {}).get('c_ff') or {}
    if not view or len(c) < 2 or not summary.get('c_ratio') or summary['c_ratio'] <= 1:
        return summary
    arrays = Arrays(design_dir)
    units = sort_elements(arrays, view['elements'] if view.get('elements') is not None else estimate(design_dir))[0]
    extra = [units.get((register['name'], k), 0.0) for k in range(int(register['bits']))]
    if not any(extra):
        return summary
    codes, share = sorted(c), weights(register)
    most, least = max(codes, key=c.get), min(codes, key=c.get)
    on, off = ([c[k] * 1e-15 * w for w in share] for k in (most, least))
    after = [off_after_layout(a, b, x) for a, b, x in zip(on, off, extra)]
    seen = [((a + inner(a, b)) / (a + inner(a, b) + x)) ** 2 for a, b, x in zip(on, off, extra)]
    q, now = dict(summary['q']), {}
    for k in codes:
        is_on = connected(register, k)
        now[k] = c[k] + 1e15 * sum(n - o for n, o, i in zip(after, off, is_on) if not i)
        if q.get(k) and not any(is_on):
            q[k] *= now[k] / c[k] * sum(off) / sum(o * s for o, s in zip(off, seen))
    qs = [x for x in q.values() if x and x > 0]
    return dict(summary, c_ff=now, q=q, cmin_ff=now[least], c_ratio=now[most] / now[least], q_min=min(qs) if qs else None,
                q_max=max(qs) if qs else None, q_ratio=max(qs) / min(qs) if qs else None,
                dc_lsb_ff=(now[most] - now[least]) / (2 ** int(register['bits']) - 1) if summary.get('dc_lsb_ff') else summary.get('dc_lsb_ff'),
                pre_layout={k: summary.get(k) for k in ('cmin_ff', 'c_ratio', 'q_min', 'q_max')})


def scan_pair(cell, design_dir, codes, f_lo, f_hi, c_on, c_off):
    """The end frequencies and array capacitances of a tank scan as the core sees them after layout, for a model that keeps
    everything at one node: (f_lo, f_hi, c_on, c_off), unchanged without an estimate."""
    out, record = frequencies(cell, [(design_dir, codes[0], f_lo), (design_dir, codes[1], f_hi)]) if design_dir else (None, None)
    if not out:
        return f_lo, f_hi, c_on, c_off
    c_off = c_off + record['off_state_ff'] * 1e-15
    seen = (capacitance(out[0], record['l_h']) - capacitance(out[1], record['l_h'])) / (c_on - c_off)
    return out[0], out[1], seen * c_on, seen * c_off
