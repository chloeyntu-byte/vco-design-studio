"""Active_TOP / Passive_TOP split of a built layout (hierarchy contract v0.3, NAMING.md section 12; api 1.7).

``hierarchy = split`` turns the flat top cell that ``cli._build`` drew into three cells with the same merged geometry:

    <TOP>             instances Active_TOP (<TOP>_ACTIVE) and Passive_TOP (<TOP>_PASSIVE), the AP ground ring with its
                      substrate taps, the M9 VDD ring, the wires between the two tops (a metal patch on every interface
                      pin, the centre-tap feed to the VDD ring) and the outer pins
    <TOP>_ACTIVE      every non-magnetic module and device (arrays, gm, sources, fixed caps, DECAP) and the top-level
                      wiring between them; one pin per connection point (``<v2 net>__<use>``, M9), VDD / VSS pins where
                      its wires land on the rings, the control / bias pins
    <TOP>_PASSIVE     the magnetic black boxes (IND_*), their legs / leads (M9), the PGS with its strap; pins = the
                      connection points, the coil-end outputs ``<net>__OUT``, supply feeds (``VDD__CT``), ``PGS_GND``

The legs leave the modules: the M9 leg segment inside a differential array (CT_MAIN) or a gm pair is removed, so every
bit's contact strip and every gm drain landing is its own net in Active_TOP (the per-bit P/N of CT_MAIN become ports
``B<k>_P`` / ``B<k>_N``). A single-ended array on a tail lead (CT_AUX) keeps its bus: one connection point (NAMING.md
12.3). Nothing is redrawn: the union of the three cells is the flat layout (DRC sees the same metal), only the
ownership and the pins change. The same use rules write the split LVS source (:func:`split_packaged`), so layout pins
and CDL ports come from one definition and are cross-checked.

Interface file ``vco.interface.v1`` (:func:`interface`): every connection point (name, parent net, TOP net, layer, box,
xy, order along its leg from the top, side P / N, active device, magnet / leg), the Active-side leg constraints (minimum
gap, length, width per magnet), the current temporary Passive geometry (legacy legs), the rings and the hashes.
"""
import copy
import hashlib
import json
import re

from ..magnetics import winding_inductance
from .geom import Cell, Inst, PCell, Port, Transform, overlaps, poly_bbox, shapes_touch, xform_pt
from . import layers as _layers, packreg as _packreg
from .pcells import snap

FLAT, SPLIT = 'flat', 'split'
HIERARCHIES = (FLAT, SPLIT)
PIN_MODES = ('legacy', 'contact_center_1um')
DEFAULT_PIN_MODE = 'contact_center_1um'
ACTIVE_INST, PASSIVE_INST = 'Active_TOP', 'Passive_TOP'
ACTIVE_SUFFIX, PASSIVE_SUFFIX = 'ACTIVE', 'PASSIVE'
SUPPLY = ('VDD', 'VSS')
PGS_PIN = 'PGS_GND'
SCHEMA = 'vco.interface.v1'
A, P, T = 'active', 'passive', 'top'
# instance / device name -> connection-point use (NAMING.md 12.4); the rest keep their own name (C0, GM, GM_N, GM_P)
# (core vocabulary + the installed layout packs' net_vocab: MB from class_b.layout / hegazi.layout, BIAS from hegazi.layout)
USE_ALIAS = _packreg.VocabDict('USE_ALIAS')
_BIT = (re.compile(r'^I?B(\d+)$'), re.compile(r'^U(\d+)_\d+$'), re.compile(r'^CT[BU](\d+)_'))


class SplitError(ValueError):
    """The flat layout cannot be split as the contract asks (an Active-internal join of two connection points, a
    contact that belongs to no device, ...): a layout-gen defect, reported with the shapes involved."""


def mode_of(graph=None, override=None):
    """'flat' | 'split': an explicit override (CLI --hierarchy / options design.hierarchy) wins, else the design's
    ``hierarchy`` (graph.json; written only for split), else flat."""
    v = override or (graph or {}).get('hierarchy') or FLAT
    if v not in HIERARCHIES:
        raise ValueError('hierarchy must be one of %s, got %r' % (' | '.join(HIERARCHIES), v))
    return v


# ------------------------------------------------------------------------------------------------ naming rules
def bit_of(inst_name, master=''):
    for rx in _BIT:
        m = rx.match(inst_name) or rx.match(master or '')
        if m:
            return int(m.group(1))
    return None


def magnet_role(name, role=None):
    """Read explicit roles, with the original naming convention for pre-role receipts."""
    return role or ('tail' if name.startswith('L_TAIL') else None)


GROUND_PORT = 'GND'          # magnetic port revision 2: a shielded magnet cell's ground terminal (DS schematic.GROUND_PORT)


def shielded(params):
    """Magnetic port revision 2: a magnet has a GND terminal (and the build a PGS_GND point) only with a PGS or a ground
    ring; an absent switch means on (Flux semantics). From the magnet's parameters only."""
    from .inductor import shielded as _sh
    return _sh(params)


def interface_shielded(iface):
    """{magnet: shielded} from an interface's passive magnets (``design.parameters``), or None without magnets."""
    mags = ((iface or {}).get('passive') or {}).get('magnets') or []
    if not mags:
        return None
    return {m['name']: shielded((m.get('design') or {}).get('parameters')) for m in mags}


def _ground_port(sub):
    """The ground terminal of a magnet subcircuit (DS magnetic port revision 2: flux_inductor.ground_port), or None."""
    port = (sub.get('flux_inductor') or {}).get('ground_port')
    return port if port and port in [p['name'] for p in sub.get('ports', [])] else None


def bit_ports(name, ports, magnet_ports, magnet_roles):
    """Per-bit magnetic terminals of a bank. A single-ended bank on a tail stays a bus."""
    if not name.startswith('CT_'):
        return ()
    sides = tuple(side for side in ('P', 'N') if side in ports and side in magnet_ports)
    if len(sides) == 1 and all(magnet_roles.get(magnet) == 'tail' for magnet, _ in magnet_ports[sides[0]]):
        return ()
    return sides


def use_of(name, diff_array=False, bit=None):
    """Connection-point use of a top-level instance / device (NAMING.md 12.4)."""
    if diff_array:
        reg = name[3:]
        return 'B%d' % bit if reg == 'MAIN' else '%s_B%d' % (reg, bit)
    if name.startswith('CT_'):                       # single-ended array on a tail lead: one point
        return name[3:]
    base = re.sub(r'_\d+$', '', name)                # m-split copies MB_0, MB_1 -> MB
    return USE_ALIAS.get(name) or USE_ALIAS.get(base) or name


def pin_name(net, use):
    return '%s__%s' % (net, use)


def feed_name(feeds, magnet, terminal, net):
    matches = sum((port, node) == (terminal, net) for _, port, node, *_ in feeds)
    return pin_name(net, terminal if matches == 1 else '%s_%s' % (magnet, terminal))


# ------------------------------------------------------------------------------------------------ geometry helpers
def _area(b):
    return max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])


def _isect(a, b):
    return (max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3]))


def _pos(a, b):
    """Overlap with positive area."""
    i = _isect(a, b)
    return i[2] - i[0] > 1e-6 and i[3] - i[1] > 1e-6


def _contains(b, x, y):
    return b[0] - 1e-6 <= x <= b[2] + 1e-6 and b[1] - 1e-6 <= y <= b[3] + 1e-6


def _r(b):
    return [round(v, 4) for v in b]


def via_spec(rules, vdef):
    for v in rules['vias'].values():
        if v['def'] == vdef:
            return v
    raise KeyError(vdef)


def via_box(rules, v, layer=None):
    """Return both layer names and the enclosure on layer, or their common envelope."""
    vdef, cx, cy, rows, cols, sp = v
    s = via_spec(rules, vdef)
    if layer == s['lower']:
        enc = s['enc_lower']
    elif layer == s['upper']:
        enc = s['enc_upper']
    else:
        enc = max(s['enc_lower'], s['enc_upper'])
    w = cols * s['cut'] + (cols - 1) * sp + 2 * enc
    h = rows * s['cut'] + (rows - 1) * sp + 2 * enc
    return s['lower'], s['upper'], (cx - w / 2.0, cy - h / 2.0, cx + w / 2.0, cy + h / 2.0)


def _via_moved(v, t):
    vdef, cx, cy, rows, cols, sp = v
    x, y = t.pt(cx, cy)
    if t.orient in ('R90', 'R270', 'MXR90', 'MYR90'):
        rows, cols = cols, rows
    return (vdef, x, y, rows, cols, sp)


class _UF(object):
    def __init__(self, n):
        self.p = list(range(n))

    def find(self, a):
        while self.p[a] != a:
            self.p[a] = self.p[self.p[a]]
            a = self.p[a]
        return a

    def union(self, a, b):
        a, b = self.find(a), self.find(b)
        if a != b:
            self.p[b] = a


def _tags(cell):
    out = {}
    for l, lst in cell.netshapes.items():
        for b, n in lst:
            out.setdefault((l, tuple(b)), n)
    return out


# ------------------------------------------------------------------------------------------------ the split
class Split(object):
    """Result of :func:`split`: the new top and the two cells, the interface pins and the Active constraints."""

    def __init__(self, top, active, passive, pins, report):
        self.top, self.active, self.passive, self.pins, self.report = top, active, passive, pins, report


def _phys_top(ctx):
    return ctx.phys['cells'][ctx.phys['top']]


def _magnetic(ctx, inst):
    return isinstance(inst.master, Cell) and bool((ctx.phys['cells'].get(inst.master.name) or {}).get('black_box'))


def _magnet_roles(magnets, active_nets, ports):
    """Partition winding terminals by their use in the circuit graph."""
    counts = {}
    for magnet in magnets:
        for net in magnet['nodes'].values():
            counts[net] = counts.get(net, 0) + 1
    legs, feeds, floating = {}, [], []
    for magnet in magnets:
        for port, net in magnet['nodes'].items():
            terminal = magnet['name'], port
            if net in SUPPLY or (counts[net] > 1 and net not in active_nets):
                feeds.append((*terminal, net))
            elif net in active_nets or net in ports:
                legs.setdefault(net, []).append(terminal)
            else:
                floating.append((*terminal, net))
    return {'legs': legs, 'feeds': feeds, 'outputs': sorted(n for n in legs if n in ports), 'floating': floating,
            'active_ports': sorted(ports & active_nets)}


def net_roles(ctx):
    pt = _phys_top(ctx)
    boxes = {name for name, cell in ctx.phys['cells'].items() if cell.get('black_box')}
    magnets = [inst for inst in pt['subs'] if inst['cell'] in boxes]
    active = [inst for inst in pt['subs'] if inst['cell'] not in boxes] + pt['devices']
    return _magnet_roles(magnets, {net for inst in active for net in inst['nodes'].values()}, set(pt['ports']))


def _flatten_groups(ctx, top):
    """Lift layout-only placement groups into TOP before assigning shape ownership."""
    instances = []
    def lift(inst, transform):
        placed = inst.transform.then(transform)
        cell = inst.master
        if isinstance(cell, Cell) and cell.name not in ctx.phys['cells'] and cell.meta.get('placement_group'):
            top.rects.extend((layer, purpose, placed.box(box)) for layer, purpose, box in cell.rects)
            top.polys.extend((layer, purpose, [placed.pt(*pt) for pt in poly]) for layer, purpose, poly in cell.polys)
            top.vias.extend(_via_moved(via, placed) for via in cell.vias)
            for layer, shapes in cell.netshapes.items():
                top.netshapes.setdefault(layer, []).extend((placed.box(box), net) for box, net in shapes)
            for child in cell.insts:
                lift(child, placed)
        else:
            moved = Inst(inst.name, cell, placed.x, placed.y, placed.orient)
            moved.nets = dict(inst.nets)
            instances.append(moved)
    for instance in top.insts:
        lift(instance, Transform())
    top.insts[:] = instances


def _strip_module_legs(ctx, top, roles):
    """Remove the M9 leg segment of differential arrays and gm pairs (now Passive) and re-port them per contact.
    Returns {inst name: {'kind': 'diff_array'|'pair'|'bus', ...}}."""
    legs = roles['legs']
    magnet_roles = {inst.name: magnet_role(inst.name, (inst.master.meta.get('opts_full') or {}).get('kind'))
                    for inst in top.insts if _magnetic(ctx, inst)}
    out = {}
    split_banks = {}
    for inst in top.insts:
        if not isinstance(inst.master, Cell) or _magnetic(ctx, inst) or '_SHIELD' in inst.master.name:
            continue
        m = inst.master
        original, split_sides, bits = split_banks.get(id(m), (dict(m.ports), None, {}))
        on_leg = {pn: inst.nets.get(pn) for pn, p in original.items()
                  if inst.nets.get(pn) in legs and getattr(p, 'layer', p[0]) == ctx.layer('leg')}
        if not on_leg:
            continue
        sides = bit_ports(inst.name, original, {pn: legs[net] for pn, net in on_leg.items()}, magnet_roles)
        if sides:
            if split_sides is None:
                for sub in m.insts:
                    bit = bit_of(sub.name, getattr(sub.master, 'name', ''))
                    if bit is None or not isinstance(sub.master, Cell):
                        continue
                    for side in sides:
                        if side in sub.master.ports:
                            bits.setdefault(bit, {})[side] = sub.port(side)
                for side in sides:
                    _drop_rect(m, 'leg', m.ports.pop(side).rect)
                    for bit in sorted(bits, reverse=True):
                        p = bits[bit][side]
                        name = 'B%d_%s' % (bit, side)
                        m.port(name, p.layer, p.rect, net=name, role='tank')
                split_banks[id(m)] = original, sides, bits
            elif sides != split_sides:
                raise SplitError('Bank %s is reused with different magnetic terminals' % m.name)
            for side in sides:
                net = inst.nets.pop(side)
                for bit in bits:
                    name = 'B%d_%s' % (bit, side)
                    inst.nets[name] = pin_name(net, use_of(inst.name, True, bit))
            out[inst.name] = {'kind': 'diff_array', 'bits': sorted(bits, reverse=True), 'sides': sides}
        elif inst.name.startswith('CT_'):
            out[inst.name] = {'kind': 'bus'}            # single-ended array: keeps its bus, one point
            for pn, net in on_leg.items():
                inst.nets[pn] = pin_name(net, use_of(inst.name))
        else:
            for pn, net in on_leg.items():
                inst.nets[pn] = pin_name(net, use_of(inst.name))
            # G35 (contract 14): the drain / gate landings of one side meet on an M8 bus under the leg; the leg (M9,
            # Passive) touches the pair only at one VIA8 landing (the connection point)
            bus = _gm_leg_bus(inst, on_leg, top)
            out[inst.name] = {'kind': 'pair', 'bus': 'M8 drain bus under the leg, one VIA8 landing per side (G35)'
                              if bus else 'M9 drain bus kept (no leg pads recorded)', 'leg_bus': bus}
    return out


GM_LEG_BUS_LAYER = 'top-1'      # layer role (demo_a M8)


def _gm_leg_bus(inst, ports, top):
    """G35 (contract 14): replace the M9 drain bus of a gm pair under each leg by an M8 bus (same box) and one VIA8
    landing: the M9 pad over the drain bands, ``strap_width`` tall, centred between the two drain bands (the same y on
    both sides). The pad stacks lose their M9 and VIA8 (they end on the M8 bus); the M9 port becomes the landing.
    Mutates the pair cell; returns [{port, bus, landing, removed_m9, removed_via8}] in Active (TOP) coordinates, or
    None when the cell has no recorded leg pads (gm.pair_cell ``notes.leg_pads``)."""
    m = inst.master
    pads = (m.notes or {}).get('leg_pads')
    hrf = (m.notes or {}).get('strap_width')
    if not pads or not hrf:
        return None
    dmid = [(q['box'][1] + q['box'][3]) / 2.0 for q in pads if q['band'] == 'D']
    ymid = snap((min(dmid) + max(dmid)) / 2.0)
    out = []
    LEG, BUS = m.layer('leg'), m.layer(GM_LEG_BUS_LAYER)
    vdef = m.rules['vias'][_layers.via(m.rules, BUS, LEG)]['def']
    for pn in ports:
        col = tuple(m.ports[pn].rect)
        if m.ports[pn].layer != LEG:
            continue
        _drop_rect(m, LEG, col)
        under = [tuple(snap(v) for v in q['box']) for q in pads if _pos(tuple(q['box']), col)]
        rm9, rv = [], 0
        for b in under:
            _drop_rect(m, LEG, b)
            rm9.append(b)
            keep = []
            for v in m.vias:
                if v[0] == vdef and _contains(b, v[1], v[2]):
                    rv += 1
                else:
                    keep.append(v)
            m.vias[:] = keep
        m.rect(BUS, col)
        y = ymid
        if inst.orient in ('R90', 'R270', 'MXR90', 'MYR90'):
            # The route reaches the side of a rotated core. Place the VIA8
            # where that route actually meets the old M9 drain column.
            world = inst.box(col)
            route = [_isect(box, world) for box, net in top.netshapes.get(LEG, ())
                     if net == ports[pn] and _pos(box, world)]
            if route:
                reach = max(route, key=_area)
                a, b, c, d = reach
                _, yy = inst.transform.inverse().pt((a + c) / 2, (b + d) / 2)
                y = min(col[3] - hrf / 2, max(col[1] + hrf / 2, yy))
        land = (col[0], snap(y - hrf / 2.0), col[2], snap(y + hrf / 2.0))
        m.rect(LEG, land)
        m.via(_layers.via(m.rules, BUS, LEG), land)
        old = m.ports[pn]
        m.ports[pn] = Port(pn, LEG, land, old.net, old.role, old.dir, old.width_hint)
        out.append({'port': pn, 'bus': _r(inst.box(col)), 'bus_layer': BUS, 'landing': _r(inst.box(land)),
                    'removed_m9': [_r(inst.box(b)) for b in [col] + rm9], 'removed_via8': rv,
                    'cell_bus': _r(col), 'cell_landing': _r(land)})
    return out


def _tree_boxes(c, layer):
    """Drawing boxes on ``layer`` of a cell tree in its own frame (rects, polygon bboxes, pcell shapes / terminals)."""
    out = []

    def walk(c, t):
        for l, pu, b in c.rects:
            if l == layer and pu == 'drawing':
                out.append(t.box(b))
        for l, pu, q in c.polys:
            if l == layer and pu == 'drawing':
                out.append(poly_bbox([t.pt(x, y) for x, y in q]))
        for i in c.insts:
            tt = i.transform.then(t)
            if isinstance(i.master, Cell):
                walk(i.master, tt)
            else:
                geo = getattr(i.master, 'geo', None) or {}
                for shapes in (geo.get('shapes') or {}).values():
                    out.extend(tt.box(b) for l, b in shapes if l == layer)
                out.extend(tt.box(b) for l, b in (geo.get('terms') or {}).values() if l == layer)
    walk(c, Transform())
    return out


def module_pins(ctx, act):
    """Pin text on every port of every schematic sub-cell of Active_TOP (contract 14: sub-module extraction / LVS
    with the sub-cell as top needs its ports as text, named as the CDL subckt ports). The label sits at the centre of
    the port box, which must lie on drawn metal of the port layer in that cell's tree. Layout-only wrappers
    (FIXCAP_*, CAPU_*: flattened by Calibre, no subckt) get none. Returns {cell: [port names]}."""
    out = {}
    for c in act.children():
        if c.name not in ctx.phys['cells']:
            continue
        have = {p[0] for p in c.pins}
        done = []
        for name, p in sorted(c.ports.items()):
            if name in have:
                continue
            layer, b = p[0], tuple(p[1])
            cx, cy = (b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0
            if not any(_contains(o, cx, cy) for o in _tree_boxes(c, layer)):
                raise SplitError('%s: port %s (%s %s) is not on drawn %s: no place for its pin text'
                                 % (c.name, name, layer, _r(b), layer))
            c.pins.append((name, layer, b, True))
            done.append(name)
        out[c.name] = done
    return out


def _drop_rect(cell, layer, box):
    box = tuple(box)
    layer = cell.layer(layer)
    for k, (l, pu, b) in enumerate(cell.rects):
        if l == layer and pu == 'drawing' and tuple(b) == box:
            del cell.rects[k]
            break
    else:
        raise SplitError('%s: no %s rect %s to move to Passive_TOP' % (cell.name, layer, box))
    lst = cell.netshapes.get(layer, [])
    for k, (b, n) in enumerate(lst):
        if tuple(b) == box:
            del lst[k]
            break


# contract 15(b): PGS and its M2 axis lead are Passive up to the inner edge of the ground-ring landing strip; the pin
# PGS_GND is the last PGS_PIN_LENGTH of that lead on PGS_PIN_LAYER; the rest of the lead and the stack to AP are TOP's
PGS_PIN_LAYER = 'ground_route'  # functional use (demo_a M2)
PGS_PIN_LENGTH = 2.0             # = Flux interface_v1.pgs_riser pin_length


def _pgs_lead_split(rules, inner, pas, top):
    """Move the part of the Passive PGS component (``_shield_split`` passive part) that lies outside the ground-ring
    inner box to TOP: lead rects straddling the inner edge are cut there (TOP's piece overlaps the pin box so the two
    meet), the stack in the landing strip goes whole. Mutates both parts; returns {'pins': [box], 'top_route':
    [(layer, box)], 'stack': [(layer, box)], 'vias': n}."""
    out = {'pins': [], 'top_route': [], 'stack': [], 'vias': 0}
    if inner is None:
        return out
    x0, y0, x1, y1 = inner
    L = PGS_PIN_LENGTH
    pin_layer = _layers.layer(rules, PGS_PIN_LAYER)

    def inside(b):
        return b[0] >= x0 - 1e-6 and b[1] >= y0 - 1e-6 and b[2] <= x1 + 1e-6 and b[3] <= y1 + 1e-6
    keep = []
    for l, pu, b in pas['rects']:
        if inside(b):
            keep.append((l, pu, b))
            continue
        if not _pos(b, inner):
            top['rects'].append((l, pu, b))
            out['stack'].append((l, _r(b)))
            continue
        if l != pin_layer:
            raise SplitError('PGS %s %s crosses the ground-ring inner edge %s (only the %s lead may)'
                             % (l, _r(b), _r(inner), pin_layer))
        c = _isect(b, inner)
        keep.append((l, pu, tuple(round(v, 4) for v in c)))
        vert = (b[3] - b[1]) >= (b[2] - b[0])
        if vert and b[3] > y1 + 1e-6:
            pin, rest = (c[0], c[3] - L, c[2], c[3]), (b[0], c[3] - L, b[2], b[3])
        elif vert:
            pin, rest = (c[0], c[1], c[2], c[1] + L), (b[0], b[1], b[2], c[1] + L)
        elif b[2] > x1 + 1e-6:
            pin, rest = (c[2] - L, c[1], c[2], c[3]), (c[2] - L, b[1], b[2], b[3])
        else:
            pin, rest = (c[0], c[1], c[0] + L, c[3]), (b[0], b[1], c[0] + L, b[3])
        pin, rest = tuple(round(v, 4) for v in pin), tuple(round(v, 4) for v in rest)
        top['rects'].append((l, pu, rest))
        out['pins'].append(pin)
        out['top_route'].append((l, _r(rest)))
    pas['rects'][:] = keep
    vk = []
    for v in pas['vias']:
        if _contains(inner, v[1], v[2]):
            vk.append(v)
        else:
            top['vias'].append(v)
            out['vias'] += 1
    pas['vias'][:] = vk
    return out


def _shield_split(rules, inst):
    """(passive part, top part) of a shield cell (PGS + strap vs AP ring + taps): the PGS is the conductor component
    (M1..M9, vias below RV) that holds the cell's polygons; the rest (AP ring, RV, substrate taps) is TOP's."""
    c, t = inst.master, inst.transform
    items = []      # (kind, layer(s), box, payload)
    for k, (l, pu, b) in enumerate(c.rects):
        items.append(('rect', l, b, k))
    for k, (l, pu, q) in enumerate(c.polys):
        items.append(('poly', l, poly_bbox(q), k))
    for k, v in enumerate(c.vias):
        lo, up, b = via_box(rules, v)
        items.append(('via', (lo, up), b, k))
    uf = _UF(len(items))
    RING = _layers.layer(rules, 'coil_ring')
    metals = set(rules['metals']) - {RING}

    def layers(it):
        return it[1] if it[0] == 'via' else (it[1],)
    for i, a in enumerate(items):
        la = set(layers(a)) & metals
        if not la or (a[0] == 'via' and RING in a[1]):
            continue
        for j in range(i + 1, len(items)):
            b = items[j]
            if b[0] == 'via' and RING in b[1]:
                continue
            if not (la & set(layers(b))) or not overlaps(a[2], b[2]):
                continue
            if a[0] == 'poly' or b[0] == 'poly':
                ga = ('poly', c.polys[a[3]][2]) if a[0] == 'poly' else ('box', a[2])
                gb = ('poly', c.polys[b[3]][2]) if b[0] == 'poly' else ('box', b[2])
                if not shapes_touch(ga, gb):
                    continue
            uf.union(i, j)
    seeds = {uf.find(i) for i, it in enumerate(items) if it[0] == 'poly'}
    if not seeds:
        # a shield without PGS polygons (ring only): the PGS hub at the coil origin still carries PGS_GND
        seeds = {uf.find(i) for i, it in enumerate(items)
                 if not (set(layers(it)) & {RING}) and it[2][0] <= 0.0 <= it[2][2] and it[2][1] <= 0.0 <= it[2][3]}
    pgs = {i for i in range(len(items)) if uf.find(i) in seeds}
    pas, top = {'rects': [], 'polys': [], 'vias': []}, {'rects': [], 'polys': [], 'vias': []}
    for i, it in enumerate(items):
        dst = pas if i in pgs else top
        if it[0] == 'rect':
            l, pu, b = c.rects[it[3]]
            dst['rects'].append((l, pu, t.box(b)))
        elif it[0] == 'poly':
            l, pu, q = c.polys[it[3]]
            dst['polys'].append((l, pu, [t.pt(x, y) for x, y in q]))
        else:
            dst['vias'].append(_via_moved(c.vias[it[3]], t))
    return pas, top


# G40 (contract 14): in split the outer OUTP / OUTN ports and the test-bench measurement points sit on the gm drain
# connection point: the NMOS pair (__GM_N) where a CMOS core has two, else __GM; <net>__OUT stays an optional pin.
PORT_USES = ('GM_N', 'GM', 'GM_P')
BUS_LEAD_SPACE = 3.0          # M9 clearance of a rerouted tail lead from the single-ended array bus (temporary Passive)


def port_point(net, uses):
    """Use whose connection point carries the outer port of ``net`` (G40), or None (then the coil end __OUT)."""
    for u in PORT_USES:
        if u in uses:
            return pin_name(net, u)
    return None


def _reroute_bus_leads(top, modules, shapes, owner, legs, rules):
    """G36 (contract 14): a single-ended array bus (CT_AUX) keeps one connection point at its top end. The temporary
    Passive lead that ran over the bus is redrawn beside it (left, BUS_LEAD_SPACE apart) and joins the lead bar above
    the bus; the Active bus is extended up into that bar (the only contact). Flux draws the same in its Passive_TOP.
    Mutates ``shapes`` / ``owner``; returns [{inst, net, bus, extension, removed, added}]."""
    out = []
    LEG = _layers.layer(rules, 'leg')
    for inst in top.insts:
        if (modules.get(inst.name) or {}).get('kind') != 'bus':
            continue
        for pn, p in inst.master.ports.items():
            if getattr(p, 'layer', p[0]) != LEG:
                continue
            B = inst.box(p.rect)
            net = next((n for n in legs if inst.nets.get(pn, '').startswith(n + '__')), None)
            if net is None:
                continue
            on = [k for k, (l, pu, b, n) in enumerate(shapes) if owner[k] == P and l == LEG and n == net and _pos(b, B)]
            leads = [k for k in on if (shapes[k][2][3] - shapes[k][2][1]) > (shapes[k][2][2] - shapes[k][2][0])
                     and _isect(shapes[k][2], B)[3] - _isect(shapes[k][2], B)[1] > 0.5 * (B[3] - B[1])]
            if not leads:
                continue
            L = shapes[leads[0]][2]
            joints = [k for k in on if k not in leads]
            bars = [k for k, (l, pu, b, n) in enumerate(shapes) if owner[k] == P and l == LEG and n == net and
                    (b[2] - b[0]) > (b[3] - b[1]) and b[1] >= B[3] - 1e-6 and b[0] <= B[0] + 1e-6 and b[2] >= B[2] - 1e-6]
            if not bars:
                continue
            kb = min(bars, key=lambda k: shapes[k][2][1])
            bar = shapes[kb][2]
            w = L[2] - L[0]
            if L[1] > B[1]:
                raise SplitError('%s: lead %s does not start below the bus %s' % (inst.name, _r(L), _r(B)))
            yj1 = B[1] - BUS_LEAD_SPACE
            yj0 = yj1 - w
            xd1 = B[0] - BUS_LEAD_SPACE
            xd0 = xd1 - w
            added = [(L[0], L[1], L[2], yj1), (xd0, yj0, L[2], yj1), (xd0, yj0, xd1, bar[3]), (xd0, bar[1], bar[2], bar[3])]
            ext = (B[0], B[3] - 1.0, B[2], bar[3])
            for k in sorted(set(leads[:1] + joints + [kb]), reverse=True):
                del shapes[k]
                del owner[k]
            for b in added:
                b = tuple(round(v, 4) for v in b)
                # clearance from every other M9 shape (any net but this lead's)
                for (l2, pu2, b2, n2), o2 in zip(shapes, owner):
                    if l2 == LEG and n2 != net and _pos((b[0] - BUS_LEAD_SPACE + 0.01, b[1] - BUS_LEAD_SPACE + 0.01,
                                                          b[2] + BUS_LEAD_SPACE - 0.01, b[3] + BUS_LEAD_SPACE - 0.01), b2):
                        raise SplitError('rerouted lead %s of %s comes within %g um of M9 %s (%s)' % (_r(b), net,
                                         BUS_LEAD_SPACE, _r(b2), n2))
                shapes.append((LEG, 'drawing', b, net))
                owner.append(P)
            shapes.append((LEG, 'drawing', tuple(round(v, 4) for v in ext), net))
            owner.append(A)
            out.append({'inst': inst.name, 'net': net, 'bus': _r(B), 'extension': _r(ext), 'removed': [_r(L)],
                        'added': [_r(b) for b in added], 'space_um': BUS_LEAD_SPACE})
    return out


def vdd_openings(sides, crossers, space):
    """Contract 15(c): cut the M9 VDD ring where a Passive M9 shape crosses it. ``sides``: ring rectangles; ``crossers``:
    [(box, net)] Passive M9 (legs / leads). Each crossing removes, along the side, the crosser's extent plus ``space``
    (M9 minimum spacing) on both ends, across the full ring width (opening = leg width + 2 x M9.S). Returns
    {segments: [box], openings: [{side, crossing, net, cut, width_um}], connectivity: {connected, pieces}}; the
    segments are the sides unchanged when nothing crosses."""
    segs = [tuple(b) for b in sides]
    opens = []
    for c, net in crossers:
        nxt = []
        for b in segs:
            if not _pos(b, c):
                nxt.append(b)
                continue
            horiz = (b[2] - b[0]) >= (b[3] - b[1])
            if horiz:
                a0, a1 = c[0] - space, c[2] + space
                cut = (max(b[0], a0), b[1], min(b[2], a1), b[3])
                parts = [(b[0], b[1], a0, b[3]), (a1, b[1], b[2], b[3])]
            else:
                a0, a1 = c[1] - space, c[3] + space
                cut = (b[0], max(b[1], a0), b[2], min(b[3], a1))
                parts = [(b[0], b[1], b[2], a0), (b[0], a1, b[2], b[3])]
            nxt += [tuple(round(v, 4) for v in q) for q in parts if q[2] - q[0] > 1e-6 and q[3] - q[1] > 1e-6]
            opens.append({'side': _r(b), 'crossing': _r(c), 'net': net, 'cut': _r(cut),
                          'width_um': round((cut[2] - cut[0]) if horiz else (cut[3] - cut[1]), 4)})
        segs = nxt
    uf = _UF(len(segs))
    for i in range(len(segs)):
        for j in range(i + 1, len(segs)):
            if overlaps(segs[i], segs[j]):
                uf.union(i, j)
    pieces = len({uf.find(i) for i in range(len(segs))})
    return {'segments': [list(_r(b)) for b in segs], 'openings': opens,
            'connectivity': {'connected': pieces <= 1, 'pieces': pieces,
                             'via': 'the ring itself' if pieces <= 1 else 'not connected on the ring: VDD must meet '
                             'through Active_TOP (G38: Active supply pieces join only on the TOP rings)'}}


def lead_path(rects, root_box):
    """Centre-line way points (TOP frame) of a lead drawn as Manhattan rectangles, from the root (the end nearest the
    magnet terminal ``root_box``) to the free end; collinear neighbours merge. [] when the rectangles do not chain."""
    rs = [tuple(r) for r in rects]
    if not rs:
        return []
    rc = ((root_box[0] + root_box[2]) / 2.0, (root_box[1] + root_box[3]) / 2.0)

    def horiz(r):
        return (r[2] - r[0]) > (r[3] - r[1])

    def axis_pt(r, t):        # point on r's centre line at axis coordinate t
        return (t, (r[1] + r[3]) / 2.0) if horiz(r) else ((r[0] + r[2]) / 2.0, t)
    first = next((r for r in rs if overlaps(r, root_box)), None)
    if first is None:
        return []
    chain, left = [first], [r for r in rs if r is not first]
    while left:
        nxt = next((r for r in left if overlaps(r, chain[-1])), None)
        if nxt is None:
            break
        chain.append(nxt)
        left.remove(nxt)
    if horiz(first):
        start = axis_pt(first, first[0] if abs(first[0] - rc[0]) < abs(first[2] - rc[0]) else first[2])
    else:
        start = axis_pt(first, first[1] if abs(first[1] - rc[1]) < abs(first[3] - rc[1]) else first[3])
    pts = [start]
    for a, b in zip(chain, chain[1:]):
        if horiz(a) == horiz(b):
            continue
        v, h = (a, b) if not horiz(a) else (b, a)
        pts.append(((v[0] + v[2]) / 2.0, (h[1] + h[3]) / 2.0))
    last = chain[-1]
    prev = pts[-1]
    if horiz(last):
        end = axis_pt(last, last[2] if abs(last[2] - prev[0]) > abs(last[0] - prev[0]) else last[0])
    else:
        end = axis_pt(last, last[3] if abs(last[3] - prev[1]) > abs(last[1] - prev[1]) else last[1])
    pts.append(end)
    out = []
    for p_ in pts:
        q = [round(p_[0], 4), round(p_[1], 4)]
        if not out or q != out[-1]:
            out.append(q)
    return out


def path_problems(path):
    """Segments that are neither 90 degree (axis) nor 45 degree."""
    bad = []
    for a, b in zip(path, path[1:]):
        dx, dy = abs(b[0] - a[0]), abs(b[1] - a[1])
        if not (dx < 1e-6 or dy < 1e-6 or abs(dx - dy) < 1e-6):
            bad.append([a, b])
    return bad


def on_path(path, pt, tol=0.0051):
    """(on the centre line, arc length from the root to the foot of ``pt``)."""
    import math
    acc, best = 0.0, (False, None)
    for a, b in zip(path, path[1:]):
        L = math.hypot(b[0] - a[0], b[1] - a[1])
        if L <= 0:
            continue
        t = ((pt[0] - a[0]) * (b[0] - a[0]) + (pt[1] - a[1]) * (b[1] - a[1])) / (L * L)
        t = min(1.0, max(0.0, t))
        fx, fy = a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])
        if math.hypot(pt[0] - fx, pt[1] - fy) <= tol:
            return True, acc + t * L
        acc += L
    return best


def path_length(path):
    import math
    return sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(path, path[1:]))


def interface_pin_mode(document):
    """An existing interface without a mode predates contact-center pins."""
    return (document.get('active') or {}).get('pin_mode') or 'legacy'


def split(ctx, top, passive_m9=None, point_boxes=None, pin_mode=None):
    """Split the flat ``top`` (cli._build result, naming v2) into <TOP> / <TOP>_ACTIVE / <TOP>_PASSIVE (module doc).
    Mutates the module cells (leg segments, ports) and returns a :class:`Split`; ``ctx.cells`` gains the two cells."""
    pin_mode = pin_mode or DEFAULT_PIN_MODE
    if pin_mode not in PIN_MODES:
        raise SplitError('Unknown pin mode %r; choose from %s' % (pin_mode, PIN_MODES))
    rules = ctx.rules
    LEG = ctx.layer('leg')
    if ctx.phys['meta'].get('naming') != 'v2':
        raise SplitError('hierarchy split needs a naming v2 design (NAMING.md 12.1)')
    roles = net_roles(ctx)
    legs = roles['legs']
    tname = top.name
    act = Cell('%s_%s' % (tname, ACTIVE_SUFFIX), rules)
    pas = Cell('%s_%s' % (tname, PASSIVE_SUFFIX), rules)
    new = Cell(tname, rules)
    _flatten_groups(ctx, top)
    tags = _tags(top)
    eng = ctx.report.get('engine') or {}
    vdd_ring = [tuple(b) for b in ((eng.get('vdd_ring') or {}).get('sides') or {}).values()]
    vdd_ring_layer = ctx.layer((eng.get('vdd_ring') or {}).get('layer', 'supply_ring'))
    modules = _strip_module_legs(ctx, top, roles)

    # ---- top-level pins: outer ports re-made below; their drawing rects leave the shape lists
    pin_rects = {}
    for name, layer, b, label in top.pins:
        pin_rects[(layer, tuple(b))] = pin_rects.get((layer, tuple(b)), 0) + 1
    shapes = []        # (layer, purpose, box, net)
    for l, pu, b in top.rects:
        k = (l, tuple(b))
        if pin_rects.get(k):
            pin_rects[k] -= 1
            continue
        shapes.append((l, pu, tuple(b), tags.get(k)))
    twins = {(l, b) for l, pu, b, n in shapes}

    # ---- magnetic instances, shields, feeds
    mags = [i for i in top.insts if _magnetic(ctx, i)]
    shields = [i for i in top.insts if isinstance(i.master, Cell) and '_SHIELD' in i.master.name]
    feed_ports = []
    for mname, port, net in roles['feeds']:
        mi = next(i for i in mags if i.name == mname)
        if port not in mi.master.ports:
            # a connected terminal (e.g. the Hegazi tank CT to VDD) on a magnet drawn without it (Flux center_tap false)
            raise SplitError('%s.%s is connected to %s in the design but the magnet is drawn without that terminal '
                             '(Flux design center_tap false?): the coil must provide it' % (mname, port, net))
        q = mi.port(port)
        feed_ports.append((mname, port, net, q.layer, tuple(q.rect)))
    floating_nets = {n for _, _, n in roles['floating']}
    floating_boxes = []          # untagged stubs on a floating magnet terminal (class_b/cmos CT = TAP) stay with the magnet
    for mname, port, net in roles['floating']:
        mi = next(i for i in mags if i.name == mname)
        if port not in mi.master.ports:
            continue             # contract §12 Q3: a floating CT has no pin; a coil without the tap (Flux center_tap false) is fine
        q = mi.port(port)
        floating_boxes.append((q.layer, tuple(q.rect)))

    # A straight winding leg can have a branch running out to a rotated
    # active core. Keep that branch with the core, leaving one link at the
    # straight leg. A bent lead without a straight winding track stays Passive.
    straight = {}
    for net, terminals in legs.items():
        for mag, port in terminals:
            inst = next(i for i in mags if i.name == mag)
            if (inst.master.meta.get('opts_full') or {}).get('kind') != 'transformer':
                continue
            terminal = inst.port(port)
            if terminal.layer == LEG:
                box = terminal.rect
                straight[net] = (box[0], box[2])
    tracks = {net for l, pu, b, net in shapes if l == LEG and net in straight
              and abs(b[0] - straight[net][0]) < 0.006 and abs(b[2] - straight[net][1]) < 0.006}
    magnet_lands = set()
    for net, terminals in legs.items():
        for mag, port in terminals:
            inst = next(i for i in mags if i.name == mag)
            pin = inst.port(port)
            if pin.layer == LEG:
                magnet_lands.add(tuple(_r(pin.rect)))
    owner = [None] * len(shapes)
    for k, (l, pu, b, n) in enumerate(shapes):
        if n == 'VDD' and l == vdd_ring_layer and b in vdd_ring:
            owner[k] = T
        elif n in legs and l == LEG and (ctx.layer('top-1'), b) not in twins:
            if n not in tracks or (b[0] >= straight[n][0] - 0.006 and b[2] <= straight[n][1] + 0.006):
                owner[k] = P
        elif l == LEG and n is None and tuple(_r(b)) in magnet_lands:
            owner[k] = P                # terminal pad, with no effect on the leg centreline
        elif n in floating_nets or (n is None and any(l == fl and _pos(b, fb) for fl, fb in floating_boxes)):
            owner[k] = P
    # centre-tap feed lead (TOP wiring): flood from the magnet port over untagged / supply shapes, not the ring
    vias = [via_box(rules, v) for v in top.vias]
    for mname, port, net, layer, box in feed_ports:
        seen = set(k for k, (l, pu, b, n) in enumerate(shapes) if l == layer and owner[k] is None and n in (None, net)
                   and overlaps(b, box))
        todo = list(seen)
        while todo:
            k = todo.pop()
            l, pu, b, n = shapes[k]
            for j, (l2, pu2, b2, n2) in enumerate(shapes):
                if j in seen or owner[j] is not None or n2 not in (None, net):
                    continue
                if l2 == l and overlaps(b, b2):
                    seen.add(j)
                    todo.append(j)
                    continue
                for lo, up, vb in vias:
                    if {l, l2} == {lo, up} and overlaps(vb, b) and overlaps(vb, b2):
                        seen.add(j)
                        todo.append(j)
                        break
        for k in seen:
            owner[k] = T
    for k in range(len(shapes)):
        if owner[k] is None:
            owner[k] = A
    reroutes = _reroute_bus_leads(top, modules, shapes, owner, legs, rules)
    # contract 15(c): the M9 VDD ring opens where a Passive M9 leg / lead crosses it
    m9sp = float(((rules.get('metal') or {}).get(vdd_ring_layer) or {}).get('min_space', 2.0))
    ks = [k for k, (l, pu, b, n) in enumerate(shapes) if owner[k] == T and l == vdd_ring_layer and n == 'VDD' and b in vdd_ring]
    cross = [(b, n) for k, (l, pu, b, n) in enumerate(shapes) if owner[k] == P and l == vdd_ring_layer]
    if passive_m9 is not None:            # the delivered Passive_TOP (Flux GDS) replaces the temporary legs
        cross = [(tuple(b), 'passive') for b in passive_m9]
    ring_open = vdd_openings([shapes[k][2] for k in ks], cross, m9sp)
    if ring_open['openings']:
        for k in sorted(ks, reverse=True):
            del shapes[k]
            del owner[k]
        for b in ring_open['segments']:
            shapes.append((vdd_ring_layer, 'drawing', tuple(b), 'VDD'))
            owner.append(T)

    # ---- vias: by the owners of the shapes they join; a cross-owner via stays Active with a pad on the other layer
    def owner_at(layer, x, y):
        hits = [owner[k] for k, (l, pu, b, n) in enumerate(shapes) if l == layer and pu == 'drawing' and _contains(b, x, y)]
        if A in hits:
            return A
        return hits[0] if hits else None
    via_owner, pads = [], []
    for v, (lo, up, vb) in zip(top.vias, vias):
        cx, cy = v[1], v[2]
        ol, ou = owner_at(lo, cx, cy), owner_at(up, cx, cy)
        if ol == ou or ou is None:
            o = ol or A
        elif ol is None:
            o = ou
        elif A in (ol, ou):
            o = A
            other = up if ol == A else lo
            pads.append((other, vb))
        else:
            o = T
        via_owner.append(o)

    dst = {A: act, P: pas, T: new}
    for (l, pu, b, n), o in zip(shapes, owner):
        c = dst[o]
        c.rects.append((l, pu, b))
        if n is not None:
            c.netshapes.setdefault(l, []).append((b, n))
    for l, vb in pads:
        act.rects.append((l, 'drawing', tuple(round(v, 4) for v in vb)))
    for v, o in zip(top.vias, via_owner):
        dst[o].vias.append(v)
    for l, pu, q in top.polys:
        act.polys.append((l, pu, q))

    # ---- instances
    rg = eng.get('ring') or {}
    ring_inner = None
    if rg.get('box'):
        rb, rw = rg['box'], rg.get('width', 20.0)
        ring_inner = (rb[0] + rw, rb[1] + rw, rb[2] - rw, rb[3] - rw)
    pgs_route = []
    for i in top.insts:
        if i in mags:
            ni = Inst(i.name, i.master, i.x, i.y, i.orient)
            ni.nets = dict(i.nets)
            pas.insts.append(ni)
            i.master.pins = []                     # the magnet is inside the Passive black box: its pins would be ports
        elif i in shields:
            sp, st = _shield_split(rules, i)
            pgs_route.append(_pgs_lead_split(rules, ring_inner, sp, st))
            for part, c in ((sp, pas), (st, new)):
                c.rects += part['rects']
                c.polys += part['polys']
                c.vias += part['vias']
        else:
            act.insts.append(i)
    act.keepouts = dict(top.keepouts)

    # ---- connection points: Passive leg / lead shapes x Active M9
    pas_legs = [(b, n) for (l, pu, b, n), o in zip(shapes, owner) if o == P and n in legs and l == LEG]
    contacts = _contacts(ctx, top, act, pas_legs, modules)
    contacts += _direct_contacts(ctx, top, act, roles, mags, exact=pin_mode != 'legacy')
    pins = _pins(ctx, roles, contacts, mags, feed_ports, pas, pgs=[b for r in pgs_route for b in r['pins']],
                 point_boxes=point_boxes)
    if pin_mode == 'contact_center_1um':
        for pin in pins:
            if pin['kind'] != 'pgs':
                pin['contact_rects'] = pin['rects']
                box = contact_center_box(pin['name'], pin['contact_rects'])
                pin.update(box=box, rects=[box], xy=[round((box[i] + box[i + 2]) / 2, 4) for i in (0, 1)])

    # ---- pins of the three cells
    for p in pins:
        for b in p['rects']:
            if p['owner'] in ('both', A):
                act.pins.append((p['name'], p['layer'], tuple(b), True))
            pas.pins.append((p['name'], p['layer'], tuple(b), True))
        for b in p.get('contact_rects', p['rects']):
            if p['owner'] in ('both', A):
                act.rects.append((p['layer'], 'drawing', tuple(b)))
            pas.rects.append((p['layer'], 'drawing', tuple(b)))
            new.rects.append((p['layer'], 'drawing', tuple(b)))          # the wire between the two tops
        if p.get('top_pin'):
            b = p['rects'][0]
            new.pins.append((p['top_pin'], p['layer'], tuple(b), True))
    # Only ports connected to Active devices need a duplicate Active pin.
    # Ring connections are generated separately, and unused ports stay at TOP.
    for name, layer, b, label in top.pins:
        if name in roles['outputs']:
            continue
        new.pins.append((name, layer, tuple(b), label))
        new.rects.append((layer, 'drawing', tuple(b)))
        if name in roles['active_ports'] and name not in SUPPLY:
            act.pins.append((name, layer, tuple(b), label))
            act.rects.append((layer, 'drawing', tuple(b)))
    ring_pins = _ring_pins(act, new, shapes, owner)
    for name, layer, b in ring_pins:
        act.pins.append((name, layer, b, True))
    for c in (act, pas):
        for name, layer, b, label in c.pins:
            if name not in c.ports:
                c.port(name, layer, b, net=name)
    for name, layer, b, label in new.pins:
        if name not in new.ports:
            new.port(name, layer, b, net=name)
    sub_pins = module_pins(ctx, act)

    ia = new.inst(ACTIVE_INST, act, 0.0, 0.0)
    ip = new.inst(PASSIVE_INST, pas, 0.0, 0.0)
    tn = {p['name']: p['top_net'] for p in pins}
    ia.nets = {n: tn.get(n, n) for n in act.ports}
    ip.nets = {p['name']: p['top_net'] for p in pins}
    if any(p['name'] == PGS_PIN for p in pins):
        ip.nets[PGS_PIN] = 'VSS'
    ctx.cells[act.name], ctx.cells[pas.name], ctx.cells[new.name] = act, pas, new
    rep = {'hierarchy': SPLIT, 'cells': {'top': new.name, 'active': act.name, 'passive': pas.name},
           'instances': {'active': ACTIVE_INST, 'passive': PASSIVE_INST},
           'modules': modules, 'roles': {k: (v if not isinstance(v, dict) else {n: ['%s.%s' % x for x in lst]
                                                                                     for n, lst in v.items()})
                                         for k, v in roles.items()},
           'pins': pins, 'ring_pins': [{'name': n, 'layer': l, 'box': _r(b)} for n, l, b in ring_pins],
           'cross_owner_pads': len(pads), 'bus_lead_reroutes': reroutes, 'pgs_route': pgs_route, 'vdd_ring_open': ring_open, 'module_pins': sub_pins,
           'gm_leg_bus': [dict(b, inst=n) for n, mo in sorted(modules.items()) for b in (mo.get('leg_bus') or [])]}
    if pin_mode != 'legacy':
        rep['pin_mode'] = pin_mode
    return Split(new, act, pas, pins, rep)


MURPHY_W5A_COIL_SHA256 = '105143905031a687fab9433923e6b421217ac18b74a5b8b35dbb8ffbbf7886fc'
MURPHY_R3_COIL_SHA256 = '8cd464523bdc8e918bb5bc9b45c874e692f0b2d1bd835ea9af8a40d22d0aa864'


def add_murphy_rails(sp, rules):
    """Add parallel M9 strips on the inner side of four opposite-side tracks.

    The outer tracks still define the port axes. Keep the auxiliary metal
    separate from the ordered centreline used for connection-point checks.
    Bridge the longitudinal slot at both ends and at intervals of ~16 um.
    """
    tags = _tags(sp.passive)
    tracks = [(b, tags.get((l, tuple(b)))) for l, pu, b in sp.passive.rects
              if l == 'M9' and pu == 'drawing' and b[3] - b[1] > 40]
    if len(tracks) != 4 or {n for b, n in tracks} != {'OUTP', 'OUTN', 'UP', 'UN'}:
        raise SplitError('Murphy inner rails require four straight opposite-side tracks')
    coil = sp.passive.insts[0].master
    req = coil.meta['flux_request']
    planar = req['model'] == 'coplanar_transformer'
    if planar and geometry_hash(coil) != MURPHY_W5A_COIL_SHA256:
        raise SplitError('Murphy planar rails require the W5a ID97.8 coil')
    edges = (20, 32) if planar else (12, 20)
    # Project the four banks onto |y|. Keep all four rungs symmetric and
    # at least 2 um from every contact that extends inside the outer leg.
    spans = [(min(abs(y), abs(t)), max(abs(y), abs(t)))
             for (x, y, r, t), _ in _active_m9(sp.active)
             if max(abs(x), abs(r)) > 9.8 and min(abs(x), abs(r)) < 20] if planar else []
    metal = rules['metal']['M9']
    rails = []
    for b, net in tracks:
        xsign = 1 if b[0] > 0 else -1
        ysign = 1 if b[1] > 0 else -1
        xi, xo = sorted((abs(b[0]), abs(b[2])))
        root, far = sorted((abs(b[1]), abs(b[3])))
        start = root + 6.0  # clear the 5 um coil stub
        inner, outer = 1.1, 9.8
        if (abs(xi - edges[0]) > 1e-6 or abs(xo - edges[1]) > 1e-6 or
                not metal['min_width'] <= outer - inner <= metal['max_width'] or
                metal['min_space'] > 2.2):
            raise SplitError('Murphy inner rails require the matching coil lead gap and width')

        def draw(x0, y0, x1, y1):
            x = sorted((xsign * x0, xsign * x1))
            y = sorted((ysign * y0, ysign * y1))
            rect = sp.passive.rect('M9', (x[0], y[0], x[1], y[1]))
            rails.append({'net': net, 'box': _r(rect)})

        draw(inner, start, outer, far)
        count = max(2, round((far - start - 3) / 16))
        for i in range(count + 1):
            y = snap(start + (far - start - 3) * i / count)
            if planar:
                sites = [y] + [v for a, z in spans for v in (snap(a - 5), snap(z + 2))]
                legal = [v for v in sites if start - 1e-6 <= v <= far - 3 + 1e-6 and abs(v - y) <= 6
                         and all(v + 5 <= a + 1e-6 or v >= z + 2 - 1e-6 for a, z in spans)]
                if not legal:
                    raise SplitError('No legal Murphy planar bridge site')
                y = min(legal, key=lambda v: (abs(v - y), v))
            draw(outer, y, xi, y + 3)
    if planar:
        sp.report['murphy_inner_rails'] = rails
        sp.report['murphy_crossover_fill'] = None
        return
    # On this qualified octagon the inward P2 crossover meets
    # the NW-facing M9 diagonal at (-20, -40.815), leaving a 45 deg
    # notch. Fill only its tip on that same conductor (G.2, M9.S.1).
    par = req['params']
    if (req['model'] != 'stacked_transformer' or par['inner_diameter'] != 86 or
            par['primary_turns'] != 1 or par['secondary_turns'] != 1 or
            par['primary_width'] != 8 or par['secondary_width'] != 8 or
            par['leg_placement'] != 'opposite' or par['tap_lead'] != 'routed' or
            par['terminal_gap'] != 24 or par['leg_length'] != 5 or
            req['layers']['body'] != 'M9' or req['layers']['secondary'] != 'M8' or
            geometry_hash(coil) != MURPHY_R3_COIL_SHA256):
        raise SplitError('Murphy rail prototype requires the qualified ID86 coil geometry')
    fill = (-23.0, -41.0, -20.0, -37.815)
    coil.rect('M9', fill)
    sp.report['murphy_crossover_fill'] = _r(fill)
    sp.report['murphy_inner_rails'] = rails


def _active_m9(act):
    """[(box, path, port_net_hint)] every M9 drawing rect of Active_TOP and its sub-cells, in top coordinates;
    path = instance names from Active_TOP down ('' = drawn at Active level)."""
    out = []

    leg = act.layer('leg')

    def walk(c, t, path):
        for l, pu, b in c.rects:
            if l == leg and pu == 'drawing':
                out.append((t.box(b), path))
        for i in c.insts:
            if isinstance(i.master, Cell):
                walk(i.master, i.transform.then(t), path + (i.name,))
    walk(act, Transform(), ())
    return out


def _top_graph(ctx, top, act):
    """Union-find over Active-level conductors (rects, vias, instance ports / pcell terminals): which instance terminal
    an Active-level contact pad belongs to."""
    rules = ctx.rules
    items = []
    for l, pu, b in act.rects:
        if pu == 'drawing':
            items.append((('rect',), (l,), tuple(b)))
    for index, v in enumerate(act.vias):
        lo, up, b = via_box(rules, v)
        items.append((('via', index), (lo, up), b))
    for i in act.insts:
        if isinstance(i.master, PCell):
            for tn, (l, b) in (i.master.geo.get('terms') or {}).items():
                items.append((('term', getattr(i, 'parallel_of', i.name), tn), (l,), i.box(b)))
        elif isinstance(i.master, Cell):
            for pn, p in i.master.ports.items():
                l, b = p[0], p[1]
                items.append((('term', i.name, pn), (l,), i.box(b)))
    uf = _UF(len(items))
    for a in range(len(items)):
        la = set(items[a][1])
        for b in range(a + 1, len(items)):
            if la & set(items[b][1]) and overlaps(items[a][2], items[b][2]):
                if items[a][0][0] == 'term' and items[b][0][0] == 'term':
                    continue            # two instance ports touching is not a path through Active-level metal
                uf.union(a, b)
    return items, uf


def _contacts(ctx, top, act, pas_legs, modules):
    """[{net, use, box, path, device}] one per Active M9 shape touching a Passive leg / lead of the same net."""
    m9 = _active_m9(act)
    items = uf = None
    insts = {i.name: i for i in act.insts}
    out = []
    for lb, net in pas_legs:
        for b, path in m9:
            if not _pos(b, lb):
                continue
            box = _isect(b, lb)
            if path:
                inst = insts[path[0]]
                kind = (modules.get(inst.name) or {}).get('kind')
                if kind == 'diff_array':
                    bit = next((bit_of(n, '') for n in path[1:] if bit_of(n, '') is not None), None)
                    sub = next((s for s in inst.master.insts if s.name in path[1:]), None)
                    bit = bit if bit is not None else bit_of(sub.name if sub else '', getattr(getattr(sub, 'master', None), 'name', ''))
                    if bit is None:
                        raise SplitError('contact %s of %s: no bit cell on the path %s' % (_r(box), net, '/'.join(path)))
                    use = use_of(inst.name, True, bit)
                    side = next((side for side in modules[inst.name]['sides']
                                 if inst.nets.get('B%d_%s' % (bit, side)) == pin_name(net, use)), None)
                    if side is None:
                        continue
                    dev = '%s.B%d_%s' % (inst.name, bit, side)
                else:
                    use = use_of(inst.name)
                    term = next((pn for pn, n in inst.nets.items() if n == pin_name(net, use)), None)
                    dev = '%s.%s' % (inst.name, term or '?')
                out.append({'net': net, 'use': use, 'box': box, 'path': '/'.join(path), 'device': dev, 'leg_box': tuple(lb)})
                continue
            if items is None:
                items, uf = _top_graph(ctx, top, act)
            k = next((k for k, it in enumerate(items) if it[0] == ('rect',) and it[1] == (ctx.layer('leg'),) and it[2] == tuple(b)), None)
            if k is None:
                raise SplitError('contact %s of %s: Active pad not found' % (_r(box), net))
            root = uf.find(k)
            terms = sorted({it[0][1:] for j, it in enumerate(items) if it[0][0] == 'term' and uf.find(j) == root})
            uses = {}
            for iname, tn in terms:
                i = insts[iname]
                if isinstance(i.master, Cell) and i.nets and i.nets.get(tn) not in (None, net) \
                        and not str(i.nets.get(tn)).startswith(net + '__'):
                    continue            # a port of another net under the same pad (ignored: NetShort checked the build)
                if _magnetic(ctx, i):
                    continue
                uses.setdefault(use_of(iname), []).append('%s.%s' % (iname, tn))
            if not uses:
                continue               # Duplicate terminal metal or a coil-only end pad.
            if len(uses) != 1:
                raise SplitError('contact %s of net %s joins %s through Active-level metal (one connection point per '
                                 'device): %s' % (_r(box), net, 'no device' if not uses else 'several devices', uses))
            use, devs = next(iter(uses.items()))
            out.append({'net': net, 'use': use, 'box': box, 'path': '', 'device': ','.join(devs), 'leg_box': tuple(lb)})
    return out


def _direct_contacts(ctx, top, act, roles, mags, exact=False):
    """A winding tap can land directly on an Active route at the coil terminal."""
    taps = [(net, mag, port, inst.port(port)) for net, entries in roles['legs'].items()
            for mag, port in entries for inst in mags if inst.name == mag and inst.port(port).layer != ctx.layer('leg')]
    if not taps:
        return []
    items, uf = _top_graph(ctx, top, act)
    subnets = {i['name']: i['nodes'] for i in _phys_top(ctx)['subs']}
    devnets = {i['name']: i['nodes'] for i in _phys_top(ctx)['devices']}
    aliases = {'PLUS': 'p', 'MINUS': 'n', 'D': 'd', 'G': 'g', 'S': 's', 'B': 'b'}
    out = []
    for net, mag, port, pin in taps:
        roots = {uf.find(k) for k, (_, layers, box) in enumerate(items) if pin.layer in layers and _pos(pin.rect, box)}
        for k, (location, _, _) in enumerate(items):
            if location[0] != 'term' or uf.find(k) not in roots:
                continue
            _, inst, term = location
            if inst in devnets:
                term = aliases.get(term, term)
            if (subnets.get(inst) or devnets.get(inst) or {}).get(term) != net:
                continue
            boxes = [pin.rect]
            if exact:
                root = uf.find(k)
                boxes = []
                for j, (shape, layers, box) in enumerate(items):
                    if pin.layer not in layers or uf.find(j) != root:
                        continue
                    if shape[0] == 'via':
                        _, _, box = via_box(ctx.rules, act.vias[shape[1]], pin.layer)
                    if _pos(pin.rect, box):
                        boxes.append(_isect(pin.rect, box))
            for box in boxes:
                out.append({'net': net, 'use': use_of(inst), 'box': box, 'path': '', 'layer': pin.layer,
                            'device': '%s.%s' % (inst, term), 'leg_box': pin.rect, 'terminal': (mag, port)})
    return out


def contact_center_box(name, rectangles):
    """Put the pin at the area centroid of the overlap, counting shared metal once."""
    union = []
    for box in rectangles:
        union.extend(_rect_minus(tuple(box), union))
    area = sum(map(_area, union))
    if not area:
        raise SplitError('%s: no positive-area contact overlap' % name)
    center = [sum(_area(b) * (b[i] + b[i + 2]) / 2 for b in union) / area for i in (0, 1)]
    # Keep both edges on the layout grid. Try the largest centered square up to 1 um.
    step = round(GRID * 10000)
    x, y = (round(v * 10000 / step) * step for v in center)
    lo, hi = 0, 5000 // step + 1
    while hi - lo > 1:
        mid = (hi + lo) // 2
        half = mid * step
        box = ((x - half) / 10000, (y - half) / 10000, (x + half) / 10000, (y + half) / 10000)
        if _rect_minus(box, union):
            hi = mid
        else:
            lo = mid
    if not lo:
        raise SplitError('%s: contact centroid %s cannot hold a pin on the layout grid' % (name, center))
    half = lo * step
    return [(x - half) / 10000, (y - half) / 10000, (x + half) / 10000, (y + half) / 10000]


def _pins(ctx, roles, contacts, mags, feed_ports, pas, pgs=(), point_boxes=None):
    """Interface pins: connection points (grouped by net + use), coil-end outputs, supply feeds, PGS_GND."""
    legs = roles['legs']
    mag_of = {}                       # net -> (magnet, port, box)
    for net, lst in legs.items():
        for mname, port in lst:
            mi = next(i for i in mags if i.name == mname)
            mag_of.setdefault(net, (mname, port, tuple(mi.port(port).rect), mi.port(port).layer))
    by = {}
    for c in contacts:
        by.setdefault((c['net'], c['use']), []).append(c)
    pins = []
    for (net, use), lst in sorted(by.items()):
        mname, port = lst[0].get('terminal', mag_of[net][:2])
        rects = sorted({tuple(round(v, 4) for v in c['box']) for c in lst}, key=lambda b: (-b[3], b[0]))
        # a pad under a bus that already touches the leg adds nothing: keep the boxes no other box contains
        rects = [b for b in rects if not any(o != b and o[0] <= b[0] and o[1] <= b[1] and o[2] >= b[2] and o[3] >= b[3]
                                             for o in rects)]
        big = max(rects, key=_area)
        pins.append({'name': pin_name(net, use), 'kind': 'contact', 'net': net, 'top_net': pin_name(net, use),
                     'layer': lst[0].get('layer', ctx.layer('leg')), 'rects': [list(b) for b in rects], 'box': list(big),
                     'xy': [round((big[0] + big[2]) / 2, 4), round((big[1] + big[3]) / 2, 4)],
                     'side': port, 'magnet': mname, 'leg': '%s.%s' % (mname, port), 'owner': 'both',
                     'leg_rects': sorted({tuple(round(v, 4) for v in c['leg_box']) for c in lst}),
                     'active_device': sorted({c['device'] for c in lst})[0] if len({c['device'] for c in lst}) == 1
                     else sorted({c['device'] for c in lst})})
    # point_boxes (launch layout ring self mode on a Flux-written interface): the coil-end / feed points keep the boxes
    # the interface declared (Flux draws its pins there), inside the coil terminal they belong to
    pb_ = point_boxes or {}

    def kept(name, box):
        b = pb_.get(name)
        if b is None:
            return tuple(box)
        b = tuple(b)
        if not _pos(b, tuple(box)):
            raise SplitError('%s: interface box %s is off the coil terminal %s' % (name, _r(b), _r(box)))
        return b
    for net in roles['outputs']:
        mname, port, pbox, layer = mag_of[net]
        pbox = kept(pin_name(net, 'OUT'), pbox)
        pick = port_point(net, {u for (n, u) in by if n == net})
        if pick:
            q = next(x for x in pins if x['name'] == pick)
            q.update(top_net=net, top_pin=net, outer_port=net)
        pins.append({'name': pin_name(net, 'OUT'), 'kind': 'output', 'net': net,
                     'top_net': pin_name(net, 'OUT') if pick else net, 'top_pin': None if pick else net,
                     'optional': bool(pick),
                     'layer': layer, 'rects': [list(pbox)], 'box': list(pbox),
                     'xy': [round((pbox[0] + pbox[2]) / 2, 4), round((pbox[1] + pbox[3]) / 2, 4)],
                     'side': port, 'magnet': mname, 'leg': '%s.%s' % (mname, port), 'owner': P, 'active_device': None})
    for mname, port, net, layer, box in feed_ports:
        name = feed_name(feed_ports, mname, port, net)
        box = kept(name, box)
        pins.append({'name': name, 'kind': 'feed', 'net': net, 'top_net': net, 'layer': layer,
                     'rects': [list(box)], 'box': list(box), 'xy': [round((box[0] + box[2]) / 2, 4), round((box[1] + box[3]) / 2, 4)],
                     'side': port, 'magnet': mname, 'leg': '%s.%s' % (mname, port), 'owner': P, 'active_device': None})
    # PGS_GND (contract 15(b)): the end of the Passive M2 axis lead at the inner edge of the ground-ring landing strip
    if pgs:
        boxes = sorted((tuple(b) for b in pgs), key=lambda b: (-b[3], b[0]))
        b0 = boxes[0]
        pins.append({'name': PGS_PIN, 'kind': 'pgs', 'net': 'VSS', 'top_net': 'VSS', 'layer': ctx.layer(PGS_PIN_LAYER),
                     'rects': [list(b) for b in boxes], 'box': list(b0),
                     'xy': [round((b0[0] + b0[2]) / 2, 4), round((b0[1] + b0[3]) / 2, 4)], 'side': None,
                     'magnet': sorted(i.name for i in mags), 'leg': None, 'owner': P, 'active_device': None})
    # order along each leg, from the top (y descending)
    for leg in sorted({p['leg'] for p in pins if p['leg']}):
        on = sorted((p for p in pins if p['leg'] == leg), key=lambda p: (-p['box'][3], p['box'][0]))
        for k, p in enumerate(on):
            p['order'] = k
    for p in pins:
        p.setdefault('order', None)
    return pins


def _ring_pins(act, new, shapes, owner):
    """VDD / VSS pins of Active_TOP: its M9 / AP shapes of the supply nets under TOP shapes of the same net (rings)."""
    top_sh = [(l, b, n) for (l, pu, b, n), o in zip(shapes, owner) if o == T]
    RING, SUP = act.layer('coil_ring'), act.layer('supply_ring')
    top_sh += [(l, tuple(b), None) for l, pu, b in new.rects if l in (RING, SUP)]
    out, seen = [], set()
    act_tags = _tags(act)
    for l, pu, b in act.rects:
        if l not in (SUP, RING) or pu != 'drawing':
            continue
        n = act_tags.get((l, tuple(b)))
        if n not in SUPPLY:
            continue
        for l2, b2, n2 in top_sh:
            if l2 == l and _pos(b, b2) and (n2 in (None, n)) and (l == RING or n2 == n):
                box = tuple(round(v, 4) for v in _isect(b, b2))
                if (n, l, box) not in seen:
                    seen.add((n, l, box))
                    out.append((n, l, box))
                break
    return out


# ------------------------------------------------------------------------------------------------ Active constraints
def leg_layers(rules):
    """active.layer_rules.leg_layers (contract 13.2): the leg use of the PDK (demo_a [M9])."""
    return _layers.layers(rules, 'leg')


def leg_shadow_layers(rules):
    """active.layer_rules.leg_shadow_layers (contract 13.2): leg_keepout_below of the PDK, metal1 .. top-1 without
    the coil_ring / coil_crossing uses (demo_a [M1 .. M7]; demo_a [M1 .. M4])."""
    return _layers.layers(rules, 'leg_keepout_below')


def _span(names, rules):
    """'M1-M7' text of a set of metals (stack order)."""
    m = [x for x in rules.get('metals', ()) if x in names]
    return '%s-%s' % (m[0], m[-1]) if len(m) > 1 else ''.join(m)


def _leg_of(active):
    """Leg layer of an interface active section (its layer_rules), else of the build in progress."""
    ll = ((active or {}).get('layer_rules') or {}).get('leg_layers')
    return ll[0] if ll else _layers.layer(_layers.active_rules() or {'pdk': 'demo_a'}, 'leg')


def flux_leg_ids(sp):
    """{magnet instance: {cell port (P / N / CT): Flux pin id (L1 / L2 / CTAP)}} from the Flux request of each magnet."""
    out = {}
    for i in sp.passive.insts:
        req = (i.master.meta or {}).get('flux_request') or {}
        # the recorded map names the cell ports of the template's view (v1); after a v2 rename it may not: then the boxes
        ids = {v: k for k, v in (req.get('ports') or {}).items()}
        if ids and not set(ids) <= set(i.master.ports):
            ids = {}
        if not ids:          # no recorded map: the Flux port whose box is the cell port's (notes of ind_cell)
            fl = (i.master.notes or {}).get('ports') or {}
            for side, p in i.master.ports.items():
                hit = [k for k, (l, b) in fl.items() if tuple(round(v, 3) for v in b) == tuple(round(v, 3) for v in p.rect)]
                if hit:
                    ids[side] = hit[0]
        out[i.name] = ids
    return out


def _active_vias(act, rules, vdef=None):
    """Cut-array boxes (no enclosure) of every ``vdef`` via (default: the via below the leg, demo_a M9_M8) of
    Active_TOP and its sub-cells, top coordinates."""
    out = []
    if vdef is None:
        vdef = rules['vias'][_layers.layer(rules, 'via_leg')]['def']
    spec = via_spec(rules, vdef)

    def walk(c, t):
        for v in c.vias:
            if v[0] != vdef:
                continue
            vv = _via_moved(v, t)
            _, x, y, rows, cols, sp_ = vv
            w = cols * spec['cut'] + (cols - 1) * sp_
            h = rows * spec['cut'] + (rows - 1) * sp_
            out.append((x - w / 2.0, y - h / 2.0, x + w / 2.0, y + h / 2.0))
        for i in c.insts:
            if isinstance(i.master, Cell):
                walk(i.master, i.transform.then(t))
    walk(act, Transform())
    return out


def constraints(sp, ctx):
    """Active-side leg constraints per magnet / leg (contract 6, 10.3, 10.4, 13.2).

    x_span_um: where the leg runs (covers every connection-point box); min_leg_length_um: from the coil terminal to the
    far edge of the farthest connection point; min_leg_width_um: max(M9 minimum width, span of the Active VIA8 cuts that
    sit inside the leg corridor at a connection point: the leg must cover the cuts it lands on); min_leg_gap_um: inner
    gap between the two legs' corridors (the Active between them)."""
    rules = ctx.rules
    LEG = ctx.layer('leg')
    m9min = float(((rules.get('metal') or {}).get(LEG) or {}).get('min_width', 2.0))
    cuts = _active_vias(sp.active, rules)
    ids = flux_leg_ids(sp)
    out = {}
    pins = [p for p in sp.pins if p['kind'] in ('contact', 'output') and p['layer'] == LEG]
    for leg in sorted({p['leg'] for p in pins}):
        on = [p for p in pins if p['leg'] == leg]
        mag, side = on[0]['magnet'], on[0]['side']
        mi = next(i for i in sp.passive.insts if i.name == mag)
        tbox = tuple(mi.port(side).rect)
        outp = next((p for p in on if p['kind'] == 'output'), None)
        if outp is not None:
            tbox = tuple((outp.get('contact_rects') or [outp['box']])[0])          # = the terminal, or the interface box kept inside it (point_boxes)
        cts = [p for p in on if p['kind'] == 'contact']
        if not cts:
            continue
        boxes = [b for p in cts for b in p.get('contact_rects', p['rects'])]
        x0, x1 = min(b[0] for b in boxes), max(b[2] for b in boxes)
        down = tbox[1] >= max(b[3] for b in boxes) - 1e-6          # terminal above the contacts: the leg runs down
        far = min(b[1] for b in boxes) if down else max(b[3] for b in boxes)
        start = tbox[3] if down else tbox[1]      # coil-side edge of the Flux lead pin (Flux leg root)
        cx = (tbox[0] + tbox[2]) / 2.0
        length = 0.0
        for b in boxes:                           # Manhattan along the lead (a sideways lead adds its x run)
            dy = max(abs(start - b[1]), abs(start - b[3]))
            dx = 0.0 if (b[0] < tbox[2] and b[2] > tbox[0]) else max(abs(cx - b[0]), abs(cx - b[2]))
            length = max(length, dy + dx)
        per_point, along, physical_along = {}, {}, {}
        for p in cts:
            need = m9min
            # the Passive leg piece the point sits on decides the axis: across = x for a vertical piece, y for a
            # horizontal one (Hegazi tail leads run sideways to the GM source / current source)
            lrs = p.get('leg_rects') or []
            physical = p.get('contact_rects', p['rects'])
            landing = max(physical, key=_area)
            lr = max(lrs, key=lambda r: _area(_isect(r, landing))) if lrs else None
            horiz = lr is not None and (lr[2] - lr[0]) > (lr[3] - lr[1])
            for b in physical:
                inside = [_isect(c, b) for c in cuts if _pos(c, b)]
                if inside:
                    span = (max(i[3] for i in inside) - min(i[1] for i in inside)) if horiz else \
                        (max(i[2] for i in inside) - min(i[0] for i in inside))
                    need = max(need, span)
            per_point[p['name']] = round(need, 4)
            physical_along[p['name']] = (landing[2] - landing[0]) if horiz else (landing[3] - landing[1])
            big = p['box']
            along[p['name']] = round((big[2] - big[0]) if horiz else (big[3] - big[1]), 4)
        # way points of the lead as drawn (Passive M9 of the net, chained from the terminal); a straight vertical leg
        # needs none (path_um absent = straight leg, interface v1)
        ptags = _tags(sp.passive)
        lead = [b for l, pu, b in sp.passive.rects if l == LEG and pu == 'drawing' and ptags.get((l, tuple(b))) == on[0]['net']]
        path = lead_path(lead, tbox)
        bent = len(path) > 2 or (len(path) == 2 and abs(path[0][0] - path[1][0]) > 1e-6)
        path_chk = []
        if bent:
            plen = 0.0
            for p in cts:
                b = max(p.get('contact_rects', p['rects']), key=_area)
                at = [round((b[i] + b[i + 2]) / 2, 4) for i in (0, 1)]
                ok, arc = on_path(path, at)
                path_chk.append({'point': p['name'], 'at': at, 'on_centreline': ok,
                                 'arc_um': round(arc, 4) if arc is not None else None})
                if ok:
                    plen = max(plen, arc + round(physical_along[p['name']], 4) / 2.0)
            length = max(plen, 0.0) if all(c['on_centreline'] for c in path_chk) else length
        out[leg] = {'magnet': mag, 'side': side, 'leg': ids.get(mag, {}).get(side, side), 'net': on[0]['net'], 'layer': LEG,
                    'path_um': path if bent else None, 'path_problems': path_problems(path) if bent else [],
                    'path_check': path_chk,
                    'direction': 'down' if down else 'up', 'terminal_box': _r(tbox),
                    'x_span_um': [round(x0, 4), round(x1, 4)],
                    'min_leg_width_um': max(per_point.values()), 'min_leg_width_by_point_um': per_point,
                    'pin_length_by_point_um': along,
                    'corridor_width_um': round(x1 - x0, 4),
                    'min_leg_length_um': round(length, 4), 'farthest_point_y_um': round(far, 4),
                    'points': [p['name'] for p in sorted(cts, key=lambda p: p['order'])], 'has_output_pin': any(p['kind'] == 'output' for p in on)}
    gaps = []
    by_track = {}
    for leg in out.values():
        if not leg.get('path_um'):
            by_track.setdefault((leg['magnet'], leg['direction']), []).append(leg)
    for (magnet, _), legs in sorted(by_track.items()):
        # Adjacent tracks bound Active routing on each side of a coil.
        # Opposite ends and folded lead paths do not share a straight corridor.
        tracks = sorted(legs, key=lambda leg: leg['x_span_um'][0])
        for a, b in zip(tracks, tracks[1:]):
            left, right = a['x_span_um'], b['x_span_um']
            gaps.append({'magnet': magnet, 'legs': [a['leg'], b['leg']],
                         'min_gap_um': round(right[0] - left[1], 4),
                         'leg_pitch_um': round((sum(right) - sum(left)) / 2, 4)})
    return {'legs': out, 'gaps': gaps}


# ------------------------------------------------------------------------------------------------ LVS source
def split_packaged(pk, top_cell, magnet_roles=None, shielded_magnets=None):
    """The packaged graph (schematic.prepare()['packaged'], naming v2) rewritten to the split hierarchy with the same
    use rules as the layout: returns (packaged copy, {'active': [ports], 'passive': [ports]}).

    Magnetic port revision 2: Passive_TOP has ``PGS_GND`` only when a magnet is shielded (PGS or ground ring):
    ``shielded_magnets`` {magnet: bool} (:func:`interface_shielded`, from the magnets' parameters), a magnet whose
    subcircuit has a GND terminal (DS revision 2; wired to PGS_GND inside Passive_TOP) is shielded; without either the
    layout defaults hold (PGS on: shielded)."""
    from ..lvs_cdl import is_magnetic
    pk = copy.deepcopy(pk)
    subs = {g['name']: g for g in pk.get('subcircuits', [])}
    insts = pk['instances']
    mags = [i for i in insts if i['role'] == 'subckt' and is_magnetic(subs[i['master']])]
    rest = [i for i in insts if i not in mags]
    active_nets = {n for i in rest for n in i['nodes'].values()}
    top_ports = [p['name'] for p in pk['ports']]
    # revision 2: a magnet's GND terminal (flat: on VSS) is neither a leg nor a supply feed; it goes to PGS_GND below
    no_ground = [dict(m, nodes={t: n for t, n in m['nodes'].items() if t != _ground_port(subs[m['master']])})
                 for m in mags]
    roles = _magnet_roles(no_ground, active_nets, set(top_ports))
    magnet_roles = {m['name']: magnet_role(m['name'], (magnet_roles or {}).get(m['name'])) for m in mags}
    legs, feeds, outputs = roles['legs'], roles['feeds'], roles['outputs']
    original_ports = {name: [port['name'] for port in sub['ports']] for name, sub in subs.items()}
    contact = {}            # pin -> (net, device)
    for i in rest:
        sub = subs.get(i.get('master')) if i['role'] == 'subckt' else None
        ports = original_ports.get(i.get('master'), ())
        sides = bit_ports(i['name'], ports, {p: legs[n] for p, n in i['nodes'].items() if n in legs}, magnet_roles)
        if sides:
            bits = sorted({bit_of(u['name'], u.get('master', '')) for u in sub['instances'] if u['role'] == 'subckt'}
                          - {None}, reverse=True)
            if not bits:
                raise SplitError('%s: no per-bit cells to split its P / N' % i['name'])
            per = []
            for b in bits:
                per.extend('B%d_%s' % (b, side) for side in sides)
            if not sub.get('_split'):
                sub['ports'] = [{'name': n} for n in per] + [p for p in sub['ports'] if p['name'] not in sides]
                for u in sub['instances']:
                    b = bit_of(u['name'], u.get('master', ''))
                    if b is not None:
                        for s in sides:
                            for t, n in list(u['nodes'].items()):
                                if n == s:
                                    u['nodes'][t] = 'B%d_%s' % (b, s)
                sub['_split'] = True
            nodes = {k: v for k, v in i['nodes'].items() if k not in sides}
            for b in bits:
                for s in sides:
                    net = i['nodes'][s]
                    pn = pin_name(net, use_of(i['name'], True, b))
                    nodes['B%d_%s' % (b, s)] = pn
                    contact[pn] = (net, '%s.B%d_%s' % (i['name'], b, s))
            i['nodes'] = nodes
            continue
        for t, net in list(i['nodes'].items()):
            if net in legs:
                pn = pin_name(net, use_of(i['name']))
                if pn in contact and contact[pn][1].split('.')[0] != i['name']:
                    raise SplitError('connection point %s claimed by %s and %s' % (pn, contact[pn][1], i['name']))
                contact.setdefault(pn, (net, '%s.%s' % (i['name'], t)))
                i['nodes'][t] = pn
    for g in subs.values():
        g.pop('_split', None)
    used = []
    for i in rest:
        for n in i['nodes'].values():
            if n in top_ports and n not in used:
                used.append(n)
    a_ports = sorted(contact, key=lambda n: (contact[n][0], n)) + [n for n in top_ports if n in used]
    grounds = {m['name']: _ground_port(subs[m['master']]) for m in mags}
    sh = dict(shielded_magnets) if shielded_magnets is not None else {m['name']: True for m in mags}
    has_pgs = any(sh.get(m['name'], True) or grounds[m['name']] for m in mags)
    p_ports = [pin_name(n, 'OUT') for n in outputs] + sorted(contact, key=lambda n: (contact[n][0], n)) + \
        [feed_name(feeds, mag, port, net) for mag, port, net in feeds] + ([PGS_PIN] if has_pgs else [])
    active = {'name': ACTIVE_SUFFIX, 'ports': [{'name': n} for n in a_ports], 'instances': rest}
    pmags = copy.deepcopy(mags)
    for m in pmags:
        if grounds[m['name']]:
            m['nodes'][grounds[m['name']]] = PGS_PIN       # revision 2: a shielded magnet's GND on Passive_TOP PGS_GND
    passive = {'name': PASSIVE_SUFFIX, 'kind': 'inductor', 'ports': [{'name': n} for n in p_ports], 'instances': pmags}
    port_pin = {}
    for n in outputs:
        pick = port_point(n, {pn.split('__', 1)[1] for pn, (net, _) in contact.items() if net == n})
        if pick:
            port_pin[pick] = n
    pnodes = {pin_name(n, 'OUT'): (pin_name(n, 'OUT') if any(v == n for v in port_pin.values()) else n) for n in outputs}
    pnodes.update({pn: port_pin.get(pn, pn) for pn in contact})
    pnodes.update({feed_name(feeds, mag, port, net): net for mag, port, net in feeds})
    if has_pgs:
        pnodes[PGS_PIN] = 'VSS'
    pk['subcircuits'] = list(pk.get('subcircuits', [])) + [active, passive]
    pk['instances'] = [{'name': ACTIVE_INST, 'role': 'subckt', 'master': ACTIVE_SUFFIX,
                        'nodes': {n: port_pin.get(n, n) for n in a_ports}},
                       {'name': PASSIVE_INST, 'role': 'subckt', 'master': PASSIVE_SUFFIX, 'nodes': pnodes}]
    return pk, {'active': a_ports, 'passive': p_ports, 'contacts': {k: list(v) for k, v in contact.items()},
                'outputs': outputs, 'feeds': [list(f) for f in feeds], 'port_points': port_pin}


# ------------------------------------------------------------------------------------------------ interface file
GRID = 0.005


def _snapv(x):
    if isinstance(x, bool) or x is None:
        return x
    if isinstance(x, float):
        return round(round(x / GRID) * GRID, 3) + 0.0
    if isinstance(x, dict):
        return {k: _snapv(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_snapv(v) for v in x]
    return x


def canonical(obj):
    """Canonical JSON of a section (interface v1 hash rule): ``revision`` / ``hash`` dropped at the section level,
    every coordinate on the 0.005 um grid, sort_keys, compact separators."""
    if isinstance(obj, dict):
        obj = {k: v for k, v in obj.items() if k not in ('revision', 'hash')}
    return json.dumps(_snapv(obj), sort_keys=True, separators=(',', ':'), default=str)


def section_hash(obj):
    return hashlib.sha256(canonical(obj).encode()).hexdigest()


def geometry_hash(cell):
    """sha256 of a cell tree's normalised geometry (flattened, top frame): per layer sorted rectangles / polygons /
    vias on the 0.005 grid, pins and labels; never file bytes (a GDS carries time stamps)."""
    rows = []

    def walk(c, t):
        for l, pu, b in c.rects:
            rows.append(['r', l, pu, _snapv([float(v) for v in t.box(b)])])
        for l, pu, q in c.polys:
            rows.append(['p', l, pu, sorted(_snapv([list(map(float, t.pt(x, y))) for x, y in q]))])
        for v in c.vias:
            vv = _via_moved(v, t)
            rows.append(['v', vv[0], _snapv([float(vv[1]), float(vv[2])]), vv[3], vv[4], _snapv(float(vv[5]))])
        for name, l, b, label in c.pins:
            rows.append(['pin', name, l, _snapv([float(v) for v in t.box(b)])])
        for i in c.insts:
            if isinstance(i.master, Cell):
                walk(i.master, i.transform.then(t))
            else:
                rows.append(['pcell', i.master.cell, sorted(i.master.params.items()), _snapv([float(i.x), float(i.y)]), i.orient])
    walk(cell, Transform())
    rows.sort(key=lambda r: json.dumps(r, sort_keys=True, default=str))
    return hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(',', ':'), default=str).encode()).hexdigest()


def _bb(b):
    return [[b[0], b[1]], [b[2], b[3]]]


def _ring_frames(ctx, ring_open=None):
    eng = ctx.report.get('engine') or {}
    rg, vr = eng.get('ring') or {}, eng.get('vdd_ring') or {}
    box, w = rg.get('box'), rg.get('width', 20.0)
    RING = ctx.layer('coil_ring')
    gnd = {'layer': RING, 'layers': [RING], 'width': w, 'outer': _bb(box), 'inner': _bb([box[0] + w, box[1] + w, box[2] - w, box[3] - w]),
           'net': 'VSS', 'pin': 'GND_RING', 'structure': 'single-layer frame', 'coil_gap_um': None,
           'rule': 'symmetric about the main coil axis, 30 um outside the coil (top and sides), bottom encloses Active_TOP '
                   '(docs/LAYOUT.md R2-1)', 'em': 'ground conductor (reference)'} if box else None
    coil = rg.get('coil')
    if gnd and coil:
        gnd['coil_gap_um'] = round(min(coil[0] - box[0] - w, box[2] - w - coil[2], box[3] - w - coil[3]), 4)
    sides = vr.get('sides') or {}
    vdd = None
    if sides:
        xs = [v for b in sides.values() for v in (b[0], b[2])]
        ys = [v for b in sides.values() for v in (b[1], b[3])]
        vw = vr.get('width', 10.0)
        outer = [min(xs), min(ys), max(xs), max(ys)]
        vl = ctx.layer(vr.get('layer', 'supply_ring'))
        vdd = {'layer': vl, 'layers': [vl], 'width': vw, 'outer': _bb(outer),
               'inner': _bb([outer[0] + vw, outer[1] + vw, outer[2] - vw, outer[3] - vw]),
               'sides': {k: _bb(b) for k, b in sorted(sides.items())}, 'net': 'VDD', 'pin': 'VDD_RING',
               'segments': [_bb(b) for b in (ring_open or {}).get('segments') or sorted(sides.values())],
               'openings': (ring_open or {}).get('openings') or [],
               'connectivity': (ring_open or {}).get('connectivity') or {'connected': True, 'pieces': 1, 'via': 'the ring itself'},
               'structure': 'single-layer frame right under the outer half of the AP ring',
               'em': 'second ground conductor (AC ground)'}
    land = {'landing_strip_um': rg.get('landing_strip'), 'note': 'VSS lands on the AP ring through discrete via stacks '
            'in the landing strip (Active_TOP / TOP); not part of the EM geometry'}
    return gnd, vdd, land


def pgs_ground(sp):
    """top_assembly.pgs_ground (contract 15(b)): where PGS_GND is expected (end of the Passive M2 axis lead at the inner
    edge of the ground-ring landing strip, layer PGS_PIN_LAYER) and what TOP draws from there to the AP ring."""
    rs = sp.report.get('pgs_route') or []
    if not any(r['pins'] for r in rs):
        return None             # magnetic port revision 2: no shielded magnet, no PGS_GND point
    return {'pin': PGS_PIN, 'pin_layer': sp.top.layer(PGS_PIN_LAYER), 'pin_length_um': PGS_PIN_LENGTH,
            'pins': [_bb(_r(b)) for r in rs for b in r['pins']],
            'top_route': [{'layer': l, 'bbox': _bb(b)} for r in rs for l, b in r['top_route']],
            'stack': [{'layer': l, 'bbox': _bb(b)} for r in rs for l, b in r['stack']],
            'rule': 'Passive draws the PGS and its M2 lead up the coil axis to the inner edge of the ground-ring landing '
                    'strip (pin there); TOP draws the rest of the lead and the via stack to the AP ring'}


def _coil_bodies(sp):
    """TOP-frame boxes of the coil bodies of Passive_TOP (as ``coil_bounds`` of the passive section: body_extent about
    the instance origin, else the instance bbox)."""
    out = []
    for i in sp.passive.insts:
        E = (getattr(i.master, 'notes', None) or {}).get('body_extent')
        out.append((i.name, tuple(_r((i.x - E, i.y - E, i.x + E, i.y + E)) if E else _r(i.bbox()))))
    return out


def _rect_minus(r, cuts):
    """Pieces of rectangle ``r`` (x0, y0, x1, y1) outside every box of ``cuts`` (positive-area pieces only)."""
    pieces = [tuple(r)]
    for c in cuts:
        nxt = []
        for x0, y0, x1, y1 in pieces:
            if not _pos((x0, y0, x1, y1), c):
                nxt.append((x0, y0, x1, y1))
                continue
            if c[0] > x0:
                nxt.append((x0, y0, c[0], y1))
            if c[2] < x1:
                nxt.append((c[2], y0, x1, y1))
            xa, xb = max(x0, c[0]), min(x1, c[2])
            if c[1] > y0:
                nxt.append((xa, y0, xb, c[1]))
            if c[3] < y1:
                nxt.append((xa, c[3], xb, y1))
        pieces = [q for q in nxt if q[2] - q[0] > 1e-6 and q[3] - q[1] > 1e-6]
    return [tuple(round(v, 4) for v in q) for q in pieces]


def keepouts(sp, bodies=None):
    """Active structures Passive must not cover except at a connection point of the same net (contract 13.2, 15(a)),
    TOP frame: every M9 drawing rect of Active_TOP and its sub-cells (contact strips, gm VIA8 landings, the CT_AUX bus
    and its extension, C0 / source / supply landing blocks; ``kind`` contact when it lies under a connection point, else
    m9) and the declared M8 structures (gm drain buses under the legs, G35).

    Contract §19 (api 1.15 / 1.16): Active M9 routing that ends at a connection point, buses included, is
    ``kind: contact_strip`` with ``net`` and ``connection_point`` written here from the split (not inferred); Flux leaves
    it out of the EM dependency. It is (a) the M9 strip of a differential array bit (sub-cell of a ``diff_array``
    module, e.g. CT_MAIN/IB2 under OUTP__B2), (b) every M9 shape of a single-ended array module (``bus``, e.g. CT_AUX:
    its bit strips and its bus) with the module's one point (SN__AUX, net SN), (c) an Active_TOP M9 pad of such a
    point that reaches beyond the point's boxes (the link bus -> point). api 1.16: only the part in the gap counts --
    a shape reaching under a coil body (``bodies``, default the Passive_TOP coil bodies = passive ``coil_bounds``) is
    cut at the body edge: the pieces outside every body are contact_strip, the pieces under a body keep the kind they
    had (``name`` + `` [under <magnet>]``). Self-check ``check_contact_strips``, else SplitError."""
    tag = _tags(sp.active)
    LEG = sp.active.layer('leg')
    cps = [(p['name'], tuple(b)) for p in sp.pins if p['kind'] == 'contact' for b in p.get('contact_rects', p['rects'])]
    pin_of = {p['name']: p for p in sp.pins if p['kind'] == 'contact'}
    mods = sp.report.get('modules') or {}
    arrays = {n for n, m in mods.items() if (m or {}).get('kind') == 'diff_array'}
    bus_point = {}
    for n, m in mods.items():
        if (m or {}).get('kind') == 'bus':
            pts = sorted(p['name'] for p in pin_of.values() if any(
                str(d).startswith(n + '.') for d in (p['active_device'] if isinstance(p['active_device'], list) else [p['active_device']])))
            if len(pts) == 1:
                bus_point[n] = pts[0]
            elif pts:
                raise SplitError('bus module %s has several connection points %s' % (n, pts))
    bodies = _coil_bodies(sp) if bodies is None else bodies
    out, cut_pts = [], set()
    for b, path in sorted(_active_m9(sp.active), key=lambda x: (-x[0][3], x[0][0])):
        b = tuple(round(v, 4) for v in b)
        hit = sorted({n for n, cb in cps if _pos(cb, b)})
        where = '/'.join(path) or 'Active_TOP'
        net = tag.get((LEG, b)) if not path else None
        row = {'name': '%s %s%s' % (where, LEG, (' ' + ','.join(hit)) if hit else (' ' + net if net else '')), 'layer': LEG,
               'bbox': _bb(b), 'kind': 'contact' if hit else 'm9'}
        if hit:
            row['points'] = hit
        point = None
        if hit and len(path) >= 2 and path[0] in arrays:
            matching = [name for name in hit if str(pin_of[name]['active_device']).startswith(path[0] + '.')]
            if len(matching) == 1:
                point = matching[0]
        elif path and path[0] in bus_point:
            if hit and hit != [bus_point[path[0]]]:
                raise SplitError('%s M9 %s lies under %s, not its module point %s' % (where, _r(b), hit, bus_point[path[0]]))
            point = bus_point[path[0]]
        elif not path and len(hit) == 1 and hit[0] in bus_point.values() and \
                _rect_minus(b, [r for name, r in cps if name == hit[0]]):
            point = hit[0]
        if point is None:
            out.append(row)
            continue
        under = [(m, bb) for m, bb in bodies if _pos(b, bb)]
        strip = dict(row, kind='contact_strip', net=pin_of[point]['net'], connection_point=point)
        if not under:
            out.append(dict(strip, _kind=row['kind']))
            continue
        cut_pts.add(point)
        for q in _rect_minus(b, [bb for _, bb in under]):
            out.append(dict(strip, bbox=_bb(q), cut_from=_bb(b), _kind=row['kind']))
        for m, bb in under:
            q = _isect(b, bb)
            out.append(dict(row, name='%s [under %s]' % (row['name'], m), bbox=_bb(tuple(round(v, 4) for v in q)),
                            cut_from=_bb(b)))
    pts = [{'name': n, 'kind': 'contact', 'net': pin_of[n]['net'], 'bbox': _bb(pin_of[n]['box']),
            'rects': [_bb(r) for r in pin_of[n].get('contact_rects', pin_of[n]['rects'])]} for n in pin_of]
    # strips a coil body separates from their point (joined only under the body) are no contact strips: original kind
    # (only for a point with a cut; an unreached strip of an uncut point is an error of the split, raised below)
    loose = set(id(k) for k in _unreached_strips(out, pts) if k['connection_point'] in cut_pts)
    for k in out:
        kind = k.pop('_kind', None)
        if id(k) in loose:
            k['kind'] = kind
            k.pop('net', None)
            k.pop('connection_point', None)
    check_contact_strips(out, pts)
    for b in sp.report.get('gm_leg_bus') or []:
        out.append({'name': '%s.%s M8 drain bus (G35)' % (b['inst'], b['port']), 'layer': b['bus_layer'],
                    'bbox': _bb(b['bus']), 'kind': 'm8_declared'})
    def bridges(cell, transform, path):
        for box in cell.meta.get('m8_keepouts', ()):
            yield {'name': '%s M8 bridge' % '/'.join(path), 'layer': 'M8',
                   'bbox': _bb(_r(transform.box(box))), 'kind': 'm8_declared'}
        for inst in cell.insts:
            if isinstance(inst.master, Cell):
                yield from bridges(inst.master, inst.transform.then(transform), path + [inst.name])
    out.extend(bridges(sp.active, Transform(), []))
    return out


def _touch(a, b):
    """Same-layer metal connection: closed overlap sharing at least an edge segment."""
    i = _isect(a, b)
    return i[2] - i[0] >= -1e-6 and i[3] - i[1] >= -1e-6 and max(i[2] - i[0], i[3] - i[1]) > 1e-6


def check_contact_strips(keepouts_, connection_points):
    """Contract §19 self-check (Flux checks the same): every ``kind: contact_strip`` keep-out names a
    ``connection_point`` that exists, carries that point's ``net``, and either meets the point's box (``bbox`` or one of
    its ``rects``, positive area) or is joined to it through a chain of contact strips of the same net, layer and point
    that touch (a bus: bit strips -> bus -> pad -> point). Raises SplitError."""
    pts = {p['name']: p for p in connection_points}
    strips = [k for k in keepouts_ if k.get('kind') == 'contact_strip']
    box = lambda k: tuple(k['bbox'][0]) + tuple(k['bbox'][1])
    for k in strips:
        p = pts.get(k.get('connection_point'))
        if p is None or not k.get('net'):
            raise SplitError('contact strip %s: connection point %r / net %r missing' % (k.get('name'), k.get('connection_point'), k.get('net')))
        if p.get('net') is not None and p['net'] != k['net']:
            raise SplitError('contact strip %s: net %s is not the net %s of %s' % (k['name'], k['net'], p['net'], p['name']))
    for k in _unreached_strips(keepouts_, connection_points):
        p = pts[k['connection_point']]
        raise SplitError('contact strip %s %s does not meet the box of its connection point %s %s, nor reach it '
                         'through touching contact strips' % (k['name'], _r(box(k)), p['name'], p['bbox']))


def _unreached_strips(keepouts_, connection_points):
    """Contact strips (with an existing point) that neither meet their point's box nor reach it through touching
    contact strips of the same net, layer and point."""
    pts = {p['name']: p for p in connection_points}
    box = lambda k: tuple(k['bbox'][0]) + tuple(k['bbox'][1])
    strips = [k for k in keepouts_ if k.get('kind') == 'contact_strip' and k.get('connection_point') in pts]
    out = []
    for name in sorted({k['connection_point'] for k in strips}):
        p = pts[name]
        pboxes = [tuple(r[0]) + tuple(r[1]) for r in (p.get('contact_rects') or p.get('rects') or [])] + [tuple(p['bbox'][0]) + tuple(p['bbox'][1])]
        group = [k for k in strips if k['connection_point'] == name]
        reached = [i for i, k in enumerate(group) if any(_pos(box(k), bb) for bb in pboxes)]
        seen, todo = set(reached), list(reached)
        while todo:
            i = todo.pop()
            for j, k in enumerate(group):
                if j not in seen and k['layer'] == group[i]['layer'] and k.get('net') == group[i].get('net') and \
                        _touch(box(k), box(group[i])):
                    seen.add(j)
                    todo.append(j)
        out += [k for j, k in enumerate(group) if j not in seen]
    return out


CONTACT_STRIP_MIN_PASSIVE_GAP_UM = 5.0     # contract §19 (7d / Flux, same names): a contact structure needs gap > this
CONTACT_STRIP_WINDOW_FACTOR = 2            # own-leg window: point box +- factor x the limit along the leg (10 um)


def _nm(v):
    return int(round(float(v) * 1000.0))


def _box_gap2_nm(a, b):
    """Squared edge-to-edge distance in nm^2 of two rectangles, corners first put on the integer nm grid (0 when they
    touch or overlap)."""
    a, b = [_nm(v) for v in a], [_nm(v) for v in b]
    dx = max(b[0] - a[2], a[0] - b[2], 0)
    dy = max(b[1] - a[3], a[1] - b[3], 0)
    return dx * dx + dy * dy


def _box_gap(a, b):
    """Edge-to-edge distance (um) of two rectangles on the nm grid."""
    return _box_gap2_nm(a, b) ** 0.5 / 1000.0


def _leg_lines(active, passive):
    """{(magnet, leg): (centre line, width)} of the Passive legs: the interface polyline ``active.legs[].path_um`` when
    there is one (the leg as drawn), else Flux's ``centerline``, else root -> free_end."""
    act = {(l.get('magnet'), l.get('leg')): l for l in (active or {}).get('legs') or []}
    out = {}
    for m in (passive or {}).get('magnets') or []:
        for l in m.get('legs') or []:
            key = (m['name'], l.get('leg'))
            r_, f_ = l.get('root'), l.get('free_end')
            al = act.get(key) or {}
            path = al.get('path_um') if len(al.get('path_um') or []) >= 2 else None
            if isinstance(r_, list) and isinstance(f_, list):
                line = path or l.get('centerline') or [r_, f_]
                w = float(l.get('width_um') or l.get('width') or 0.0)
            elif key in out:
                continue
            elif path:                                   # layout-gen legacy leg: the interface's own description
                line, w = path, float(l.get('width_um') or al.get('min_width_um') or 0.0)
            elif al.get('x_span_um') and al.get('root_box') and al.get('farthest_point_y_um') is not None:
                (x0, x1), rb = al['x_span_um'], al['root_box']
                y_root = rb[1][1] if al.get('direction') == 'down' else rb[0][1]
                line, w = [[(x0 + x1) / 2.0, y_root], [(x0 + x1) / 2.0, al['farthest_point_y_um']]], abs(x1 - x0)
            else:
                continue
            out[key] = ([[float(p[0]), float(p[1])] for p in line], w)
    return out


def passive_m9_pieces(active, passive):
    """Passive M9 of an interface as rectangles [(label, (x0, y0, x1, y1))], TOP frame: every coil body
    (``coil_bounds``); every Flux leg / lead along its centre line (``_leg_lines``), each segment +- half the leg width
    across and, along it, + half the width at a bend only (flat at the free end, as Flux draws it); the coil terminal
    stub of a leg whose root lies outside its coil body (the leg metal goes on, same width, from the root to the body
    edge: hz r12 Passive GDS, L_TANK legs -94 -> -85.985); a layout-gen legacy leg by its drawn rectangles."""
    lines = _leg_lines(active, passive)
    leg = _leg_of(active)
    out = []
    for m in (passive or {}).get('magnets') or []:
        body = None
        if m.get('coil_bounds'):
            (x0, y0), (x1, y1) = m['coil_bounds']
            body = (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
            out.append(('%s coil body' % m['name'], body))
        for i, l in enumerate(m.get('legs') or []):
            if l.get('layer', leg) != leg:
                continue
            key = (m['name'], l.get('leg'))
            if key in lines and isinstance(l.get('root'), list):
                pts, w = lines[key]
                h = w / 2.0
                last = len(pts) - 2
                for j, (a, b) in enumerate(zip(pts, pts[1:])):
                    axis = 'y' if abs(a[0] - b[0]) < 1e-9 else 'x'
                    lo, hi = (a, b) if (a[1] if axis == 'y' else a[0]) <= (b[1] if axis == 'y' else b[0]) else (b, a)
                    e_lo = h if (lo is a and j > 0) or (lo is b and j < last) else 0.0
                    e_hi = h if (hi is a and j > 0) or (hi is b and j < last) else 0.0
                    box = (a[0] - h, lo[1] - e_lo, a[0] + h, hi[1] + e_hi) if axis == 'y' else \
                        (lo[0] - e_lo, a[1] - h, hi[0] + e_hi, a[1] + h)
                    out.append(('%s.%s' % key + (' segment %d' % j if len(pts) > 2 else ''), tuple(round(v, 4) for v in box)))
                # coil terminal stub: root outside the body, first segment pointing away from it
                r0, r1 = pts[0], pts[1]
                if body and not (body[0] <= r0[0] <= body[2] and body[1] <= r0[1] <= body[3]):
                    if abs(r0[0] - r1[0]) < 1e-9 and body[0] <= r0[0] <= body[2]:
                        ye = body[1] if r0[1] < body[1] else body[3]
                        stub = (r0[0] - h, min(r0[1], ye), r0[0] + h, max(r0[1], ye))
                    elif abs(r0[1] - r1[1]) < 1e-9 and body[1] <= r0[1] <= body[3]:
                        xe = body[0] if r0[0] < body[0] else body[2]
                        stub = (min(r0[0], xe), r0[1] - h, max(r0[0], xe), r0[1] + h)
                    else:
                        stub = None
                    if stub and stub[2] - stub[0] > 1e-9 and stub[3] - stub[1] > 1e-9:
                        out.append(('%s.%s root stub' % key, tuple(round(v, 4) for v in stub)))
            elif l.get('bbox'):
                (x0, y0), (x1, y1) = l['bbox']
                out.append(('%s.%s rect %d' % (key + (i,)), (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))))
    return out


def leg_windows(line, width, box, extend=None):
    """Exemption window of a connection-point box on its leg (Flux passive_top.leg_window, axis-parallel legs): the
    box extended by ``extend`` (CONTACT_STRIP_WINDOW_FACTOR x the limit) along the centre line on both ends, around
    corners, never past the line's ends, across the full leg width; plus a square of the leg width x 1.42 about every
    bend inside the window."""
    extend = CONTACT_STRIP_WINDOW_FACTOR * CONTACT_STRIP_MIN_PASSIVE_GAP_UM if extend is None else extend
    segs = [(a, b, ((b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2) ** 0.5) for a, b in zip(line, line[1:])]
    segs = [s_ for s_ in segs if s_[2] > 1e-9]
    if not segs:
        return [box]
    cx, cy = (box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0
    best, walked = None, 0.0
    for a, b, length in segs:
        ux, uy = (b[0] - a[0]) / length, (b[1] - a[1]) / length
        t = max(0.0, min(length, (cx - a[0]) * ux + (cy - a[1]) * uy))
        d = ((a[0] + ux * t - cx) ** 2 + (a[1] + uy * t - cy) ** 2) ** 0.5
        if best is None or d < best[0]:
            best = (d, walked + t, (abs(ux) * (box[2] - box[0]) + abs(uy) * (box[3] - box[1])) / 2.0)
        walked += length
    _d, s0, half = best
    lo, hi = s0 - half - extend, s0 + half + extend
    out, walked, w = [], 0.0, width / 2.0
    for k, (a, b, length) in enumerate(segs):
        s_a, s_b = walked, walked + length
        walked += length
        t0, t1 = max(lo, s_a), min(hi, s_b)
        if t1 <= t0:
            continue
        ux, uy = (b[0] - a[0]) / length, (b[1] - a[1]) / length
        p = (a[0] + ux * (t0 - s_a), a[1] + uy * (t0 - s_a))
        q = (a[0] + ux * (t1 - s_a), a[1] + uy * (t1 - s_a))
        nx, ny = abs(uy) * w, abs(ux) * w
        out.append((min(p[0], q[0]) - nx, min(p[1], q[1]) - ny, max(p[0], q[0]) + nx, max(p[1], q[1]) + ny))
        if lo < s_b < hi and k < len(segs) - 1:
            r = w * 1.42
            out.append((b[0] - r, b[1] - r, b[0] + r, b[1] + r))
    return out or [box]


def contact_gap(keepout, active, passive, pieces=None, lines=None):
    """Contract §19 distance of one keep-out (layout-gen's model of Flux interface_v1.contact_strip_clearance):
    ``{candidate, connection_points, gap2_nm, clearance_um, clearance_to}``. A candidate shares area with
    connection-point boxes (``bbox`` / ``rects``) of its layer; measured from the keep-out minus those boxes to the
    Passive M9 (``passive_m9_pieces``) minus every box's own-leg window (``leg_windows``), integer nm grid. Nothing
    left beside the boxes: gap None (a contact structure). A keep-out meeting no box gets its plain distance (no window)
    for information."""
    pieces = passive_m9_pieces(active, passive) if pieces is None else pieces
    lines = _leg_lines(active, passive) if lines is None else lines
    kb = tuple(keepout['bbox'][0]) + tuple(keepout['bbox'][1])
    kb = (min(kb[0], kb[2]), min(kb[1], kb[3]), max(kb[0], kb[2]), max(kb[1], kb[3]))
    hits = []
    for cp in (active or {}).get('connection_points') or []:
        if cp.get('layer') not in (None, keepout.get('layer')):
            continue
        for r in cp.get('contact_rects') or cp.get('rects') or ([cp['bbox']] if cp.get('bbox') else []):
            cb = (min(r[0][0], r[1][0]), min(r[0][1], r[1][1]), max(r[0][0], r[1][0]), max(r[0][1], r[1][1]))
            if _pos(cb, kb):
                hits.append((cp, cb))
    out = {'candidate': bool(hits), 'connection_points': sorted({cp['name'] for cp, _ in hits}), 'gap2_nm': None,
           'clearance_um': None, 'clearance_to': None}
    # not a candidate: the plain distance of the whole keep-out, for information (as Flux reports it)
    src = _rect_minus(kb, [cb for _, cb in hits]) if hits else [kb]
    if not src:
        return out
    windows = []
    for cp, cb in hits:
        ln = lines.get((cp.get('magnet'), cp.get('leg')))
        windows += leg_windows(ln[0], ln[1], cb) if ln else [cb]
    best = None
    for lab, box in pieces:
        for q in _rect_minus(box, windows):
            for r in src:
                d = _box_gap2_nm(r, q)
                if best is None or d < best[0]:
                    best = (d, lab)
    if best is not None:
        out.update(gap2_nm=best[0], clearance_um=round(best[0] ** 0.5 / 1000.0, 3), clearance_to=best[1])
    return out


def _flux_clearances(doc, profile=None, cache_dir=None):
    """Flux's own judgement (interface_v1.contact_strip_clearance of the pinned Flux) of every keep-out of ``doc``:
    list aligned with ``doc['active']['keepouts']`` of {candidate, clearance_um, excluded}, or None when the Flux
    cannot be loaded, has no contact_strip_clearance, or the passive section carries no Passive metal."""
    import subprocess
    import sys
    if not all('metal' in m for m in (doc.get('passive') or {}).get('magnets') or [{}]):
        return None
    child = ('import sys, json; sys.path.insert(0, sys.argv[1]); import interface_v1 as iv; d = json.load(sys.stdin); '
             'c = {}; print(json.dumps([{k: r[k] for k in ("candidate", "clearance_um", "excluded", "reason")} for r in '
             '[iv.contact_strip_clearance(d, k, None, _cache=c) for k in d["active"]["keepouts"]]] '
             'if hasattr(iv, "contact_strip_clearance") else None))')
    try:
        fa, cache, src = _pinned_flux(profile, cache_dir)
        if fa is None:
            return None
        r = subprocess.run([sys.executable, '-B', '-I', '-c', child, str(src)], input=json.dumps(doc, default=str).encode(),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=str(cache), check=False, timeout=300)
        return json.loads(r.stdout.decode()) if r.returncode == 0 else None
    except Exception:       # noqa: BLE001 - layout-gen's model is used, provisional
        return None


def clear_contact_strips(keepouts_, active, passive, limit=CONTACT_STRIP_MIN_PASSIVE_GAP_UM, flux=False, profile=None,
                         cache_dir=None):
    """Contract §19, final (7d / Flux fe08910, EM_DEP_VERSION 6): an Active contact structure is a keep-out that
    shares area with connection-point boxes and either has nothing left beside them or is strictly more than ``limit``
    from the Passive M9 outside its own-leg windows (``contact_gap``, integer nm grid). Its marking must agree with
    that (Flux assembly_contact_strip_gap): a contact structure keeps its marking (``contact_strip`` with
    ``clearance_um`` / ``clearance_to``, or ``contact`` with ``points``); a candidate at <= ``limit`` loses it (kind
    contact without points / net / connection_point: an EM input); a keep-out meeting no box is never a contact
    structure (a ``contact_strip`` of the 1.16 bus chain becomes m9). ``flux``: judge with the pinned Flux's
    contact_strip_clearance when the passive section carries Passive metal (it decides; layout-gen's distance is kept
    beside it as ``layout_gen_um``); else layout-gen's model decides and every row is ``provisional``. Returns
    (keep-outs, table [{name, bbox, connection_points, clearance_um, clearance_to, verdict: contact_strip | contact |
    too_close | no_point, source, provisional?, layout_gen_um?}])."""
    pieces, lines = passive_m9_pieces(active, passive), _leg_lines(active, passive)
    doc = {'schema': SCHEMA, 'active': dict(active or {}, keepouts=list(keepouts_)), 'passive': passive,
           'top_assembly': {}}
    fx = _flux_clearances(doc, profile, cache_dir) if flux else None
    provisional = fx is None
    lim2 = _nm(limit) ** 2
    out, table = [], []
    for i, k in enumerate(keepouts_):
        k = dict(k)
        out.append(k)
        if k.get('layer') != _leg_of(active) and k.get('kind') not in ('contact', 'contact_strip'):
            continue
        g = contact_gap(k, active, passive, pieces, lines)
        marked = k.get('kind') == 'contact_strip' or (k.get('kind') == 'contact' and (k.get('points') or k.get('connection_point')))
        if not g['candidate'] and not marked:
            continue
        row = {'name': k['name'], 'bbox': k['bbox'], 'connection_points': g['connection_points'],
               'clearance_um': g['clearance_um'], 'clearance_to': g['clearance_to'], 'source': 'layout-gen'}
        if fx is not None:
            f = fx[i]
            row.update(source='flux', layout_gen_um=g['clearance_um'], clearance_um=f['clearance_um'],
                       clearance_to=g['clearance_to'] if f['clearance_um'] == g['clearance_um'] else None)
            structure = bool(f['candidate'] and f['excluded'])
        else:
            structure = g['candidate'] and (g['gap2_nm'] is None or g['gap2_nm'] > lim2)
            row['provisional'] = True
        if not g['candidate'] and not (fx is not None and fx[i]['candidate']):
            row['verdict'] = 'no_point'
            for f_ in ('net', 'connection_point', 'clearance_um', 'clearance_to', 'points'):
                k.pop(f_, None)
            k['kind'] = 'm9'
        elif structure:
            row['verdict'] = k.get('kind') if k.get('kind') in ('contact_strip', 'contact') else 'contact'
            if k.get('kind') == 'contact_strip' and row['clearance_um'] is not None:
                k.update(clearance_um=row['clearance_um'], clearance_to=row['clearance_to'] or g['clearance_to'])
            elif k.get('kind') == 'contact_strip':
                k.pop('clearance_um', None)
                k.pop('clearance_to', None)
        else:
            row['verdict'] = 'too_close'
            for f_ in ('net', 'connection_point', 'clearance_um', 'clearance_to', 'points'):
                k.pop(f_, None)
            k['kind'] = 'contact'
        table.append(row)
    return out, table


def interface(sp, ctx, extra=None, revision=1):
    """vco.interface.v1 of a split layout (docs/INTERFACE_V1.md; schema data/schemas/vco.interface.v1.json): sections
    ``active`` (layout-gen / RCopt), ``top_assembly`` (layout-gen) and ``passive`` (Flux; until Flux delivers, the
    temporary Passive_TOP of layout-gen in the same format)."""
    con = constraints(sp, ctx)
    ids = flux_leg_ids(sp)
    lib = (extra or {}).get('library')
    cps, tps = [], []
    for p in sp.pins:
        big = p['box']
        leg = ids.get(p['magnet'], {}).get(p['side']) if isinstance(p['magnet'], str) else None
        row = {'name': p['name'], 'net': p['net'], 'top_net': p['top_net'], 'layer': p['layer'], 'at': p['xy'],
               'bbox': _bb(big), 'rects': [_bb(b) for b in p['rects']], 'magnet': p['magnet'], 'leg': leg,
               'side': p['side'], 'order': p['order'], 'kind': p['kind']}
        if p.get('contact_rects'):
            row['contact_rects'] = [_bb(b) for b in p['contact_rects']]
        if p.get('outer_port'):
            row['outer_port'] = p['outer_port']         # G40: the <TOP> port OUTP / OUTN lands here
        if p.get('optional'):
            row['optional'] = True                      # G40: __OUT kept as an optional pin
        if p['kind'] == 'contact':
            lc = con['legs'].get(p['leg']) or {}
            row.update(device=p['active_device'], pin_length_um=(lc.get('pin_length_by_point_um') or {}).get(p['name'], round(big[3] - big[1], 4)),
                       min_leg_width_um=(lc.get('min_leg_width_by_point_um') or {}).get(p['name']))
            cps.append(row)
        elif p['kind'] in ('output', 'feed'):
            # coil-end outputs and supply feeds: Passive pins wired in the TOP (DS interface_pins lists them too)
            row.update(device=None, pin_length_um=round(big[3] - big[1], 4), min_leg_width_um=None)
            cps.append(row)
        else:
            tps.append(row)
    active = {'owner': 'layout-gen', 'revision': revision, 'cell': sp.active.name, 'instance': ACTIVE_INST,
              'bbox': _bb(_r(sp.active.bbox())), 'connection_points': cps,
              'legs': [{'magnet': c['magnet'], 'leg': c['leg'], 'side': c['side'], 'net': c['net'],
                        'min_length_um': c['min_leg_length_um'], 'min_width_um': c['min_leg_width_um'],
                        'x_span_um': c['x_span_um'], 'direction': c['direction'], 'root_box': _bb(c['terminal_box']),
                        'farthest_point_y_um': c['farthest_point_y_um'],
                        **({'path_um': c['path_um']} if c.get('path_um') else {})} for _, c in sorted(con['legs'].items())],
              'leg_gaps': con['gaps'],
              'keepouts': keepouts(sp), 'layer_rules': {'leg_layers': leg_layers(ctx.rules), 'leg_shadow_layers': leg_shadow_layers(ctx.rules)},
              # LVS / extraction hcells: the schematic cells below Active_TOP (layout-only wrappers such as FIXCAP_* /
              # CAPU_* are flattened by Calibre) and Active_TOP itself
              'hcells': sorted(c.name for c in sp.active.children() if c.name in ctx.phys['cells']) + [sp.active.name],
              'geometry_hash': geometry_hash(sp.active),
              # api 1.12: the DECAP the layout drew (vco.layout.decap.v1, as layout-receipt.json `decap`): the CDL of a
              # delivery is written from it (lvs_cdl.decap_from reads interface files)
              'decap': ctx.report.get('decap')}
    if sp.report.get('pin_mode'):
        active['pin_mode'] = sp.report['pin_mode']
    active['hash'] = section_hash(active)
    gnd, vdd, land = _ring_frames(ctx, sp.report.get('vdd_ring_open'))
    top_asm = {'owner': 'layout-gen', 'revision': revision, 'cell': sp.top.name,
               'passive_origin': [0.0, 0.0], 'passive_orientation': 'R0', 'active_origin': [0.0, 0.0], 'active_orientation': 'R0',
               'gnd_ring': gnd, 'vdd_ring': vdd, 'vss_landing': land, 'connection_points': tps,
               'pgs_ground': pgs_ground(sp),
               'outer_pins': [{'name': n, 'layer': l, 'bbox': _bb(_r(b))} for n, l, b, _ in sp.top.pins]}
    if top_asm['pgs_ground'] is None:
        del top_asm['pgs_ground']          # magnetic port revision 2: PGS_GND only with a shielded magnet
    top_asm['ring_hash'] = section_hash({'gnd_ring': gnd, 'vdd_ring': vdd})
    top_asm['hash'] = section_hash(top_asm)
    passive = temporary_passive(sp, ctx, ids, revision, top_asm['ring_hash'])
    # contract §19 gap rule (api 1.18): candidates closer than CONTACT_STRIP_MIN_PASSIVE_GAP_UM to Passive M9 go back
    active['keepouts'], sp.report['contact_strips'] = clear_contact_strips(active['keepouts'], active, passive)     # provisional
    active['hash'] = section_hash(active)
    doc = {'schema': SCHEMA, 'revision': revision,
           'top': {'library': lib, 'cell': sp.top.name, 'technology': ctx.rules.get('pdk', 'demo_a'), 'grid': GRID, 'units': 'um',
                   'frame': 'TOP; (0, 0) = main coil centre', 'structure': '%s/%s' % (ctx.phys['meta'].get('family'),
                                                                                        ctx.phys['meta'].get('variant'))},
           'active': active, 'top_assembly': top_asm, 'passive': passive,
           'layer_rules': _layers.layer_rules_block(ctx.rules),
           'versions': {'layout_api': _api_version(), 'graph_hash': ctx.phys['meta'].get('graph_hash'),
                        'physical_identity': ctx.phys['meta'].get('physical_identity')}}
    if extra:
        doc['versions'].update({k: v for k, v in extra.items() if k != 'library'})
    return doc


def reclear_contact_strips(doc, sp, profile=None, cache_dir=None):
    """The §19 gap rule again on ``doc`` after its passive section was replaced (``launch layout ring --passive-gds``:
    Flux's section): the candidates of ``keepouts(sp)`` judged against ``doc['passive']``; active hash recomputed.
    Returns the table."""
    doc['active']['keepouts'], table = clear_contact_strips(keepouts(sp), doc['active'], doc['passive'], flux=True,
                                                               profile=profile, cache_dir=cache_dir)
    doc['active']['hash'] = section_hash(doc['active'])
    sp.report['contact_strips'] = table
    return table


def follow_revision(doc, previous):
    """Overwrite in place (interface v1 rule): the file revision is the previous one + 1; a section keeps its revision
    when its hash did not change and gets previous + 1 when it did (revision is outside the hash). ``previous``: the
    file being replaced (dict / path) or None."""
    from pathlib import Path
    if previous is None:
        return doc
    if not isinstance(previous, dict):
        p = Path(previous)
        if not p.is_file():
            return doc
        try:
            previous = json.loads(p.read_text())
        except ValueError:
            return doc
    if previous.get('schema') != SCHEMA:
        return doc
    carry_class_memory(doc, previous)
    doc['revision'] = int(previous.get('revision') or 0) + 1
    for sec in ('active', 'top_assembly', 'passive'):
        old = previous.get(sec) or {}
        if doc.get(sec) is None:
            continue
        same = old.get('hash') == doc[sec].get('hash')
        doc[sec]['revision'] = int(old.get('revision') or 0) + (0 if same else 1) if old else doc[sec]['revision']
    return doc


def continue_revision(doc, here, given=None):
    """:func:`follow_revision` on the file being replaced (``here``) or, when there is none (a new output directory),
    on ``given``: the interface the build continues (``launch layout plan / export --interface``, api.session
    (interface=)), so its §27 memory (alternatives, origin_structure, leg_targets, extended targets) and
    ``active.leg_layout_sets`` carry over (layout validation P1-2: they were dropped in a new directory)."""
    from pathlib import Path
    here = Path(here)
    return follow_revision(doc, here if here.is_file() else given)


def carry_class_memory(doc, previous):
    """Contract §27 fields layout-gen cannot derive from its own build, kept from the interface it continues: a
    magnet's ``alternatives`` and ``origin_structure`` (the structures it was switched from, Flux's switch memory: it also gives the orientation
    move of a switched structure, ringfit.switched_section) and ``targets`` other than the L values layout-gen derives
    (f0, Q_min, srf_min, area ...), for every magnet of the same name and structure. The passive hash is recomputed
    when something was carried. Returns the names of the magnets changed."""
    psec = doc.get('passive') or {}
    was = {m.get('name'): m for m in (previous.get('passive') or {}).get('magnets') or []}
    changed = []
    for m in psec.get('magnets') or []:
        old = was.get(m.get('name'))
        if not old or not m.get('structure') or old.get('structure', (old.get('design') or {}).get('model')) != m['structure']:
            continue
        hit = False
        if old.get('alternatives') and not m.get('alternatives'):
            m['alternatives'] = copy.deepcopy(old['alternatives'])
            hit = True
        if old.get('origin_structure') and not m.get('origin_structure'):
            # Flux >= b17ef37: the template structure before the first switch (split_schematic reads it first)
            m['origin_structure'] = old['origin_structure']
            hit = True
        if old.get('leg_targets') and not m.get('leg_targets'):
            # W5a: the leg geometry asked of this build (leg_geometry; compaction gaps re-applied by ringfit)
            m['leg_targets'] = copy.deepcopy(old['leg_targets'])
            hit = True
        extra = {k: v for k, v in (old.get('targets') or {}).items() if k not in (m.get('targets') or {})}
        if extra:
            m.setdefault('targets', {}).update(copy.deepcopy(extra))
            hit = True
        if hit:
            changed.append(m['name'])
    if changed and 'hash' in psec:
        psec['hash'] = section_hash({k: v for k, v in psec.items() if k not in ('hash', 'revision')})
    # W5a: the Active gaps a leg target lowered are an Active property too (Flux's write-back of the passive section
    # keeps only its own magnet fields): recorded in the Active section, from the magnets or the previous Active
    from .leg_geometry import ACTIVE_KEY, layout_sets
    sets = layout_sets(dict(doc, active=dict(doc.get('active') or {}, **{ACTIVE_KEY: (previous.get('active') or {})
                                                                            .get(ACTIVE_KEY) or {}})))
    act = doc.get('active')
    if sets and act is not None and act.get(ACTIVE_KEY) != sets:
        act[ACTIVE_KEY] = sets
        if 'hash' in act:
            act['hash'] = section_hash(act)
    return changed


def _api_version():
    from .api import API_VERSION
    return API_VERSION


_TAIL_DIR = {'down': 'R0', 'up': 'R180', 'in': 'R90'}       # layout.tail.ROT: Flux geometry turned inside IND_TAIL


def _flux_orient(inst):
    """Placement of the Flux design in the TOP: the instance orientation after the turn the tail builder applies and
    the orientation move of a switched structure (contract §27.5, applied first, in Flux's native frame)."""
    from .geom import compose
    local = _TAIL_DIR.get((inst.master.notes or {}).get('direction'), 'R0')
    return compose(inst.orient, compose(local, (inst.master.notes or {}).get('orient_move') or 'R0'))


def _design_inductances(graph, ports):
    # vco.interface.v1 leg IDs and winding roles from the Flux contract.
    windings = {'inductor': ('L1', 'L2'), 'primary': ('P1', 'P2'), 'secondary': ('S1', 'S2')}
    targets = {}
    for winding, (positive, negative) in windings.items():
        if positive in ports and negative in ports:
            value = winding_inductance(graph, ports[positive], ports[negative])
            if value is not None:
                targets[winding] = value * 1e9
    return targets


def class_fields(magnet, circuit, ctx):
    """Contract §27 fields of a layout-gen magnet record (``class``, ``structure``, ``params``, ``layers``, ``pgs``,
    ``ring``, ``ports``, ``targets``), derived from its Flux design through the pinned Flux registry (Flux's own
    split, so ``design`` and the new fields describe the same design: no ``magnet_design_mismatch``). ``targets``:
    the class's L targets from ``design_l_nh`` (equal by construction, contract 27.9) and, for a transformer, ``k``
    from the graph couplings (P1 / S1 dotted). {} without a Flux profile (no registry)."""
    from . import passive_class
    from ..magnetics import winding_coupling
    profile, cache = getattr(ctx, 'flux_profile', None), getattr(ctx, 'flux_cache', None)
    reg = passive_class.registry(profile, cache) if profile else None
    d = magnet.get('design') or {}
    if reg is None or not d.get('model') or passive_class.structure_entry(reg, d['model']) is None:
        return {}
    out = passive_class.magnet_fields(d, profile, cache)
    entry = passive_class.structure_entry(reg, d['model'])
    pins = set(magnet.get('port_map') or {})
    params = d.get('parameters') or {}
    out['ports'] = [std for std in passive_class.class_ports(reg, out['class'])['ports']
                    if std in entry['ports'] and (not entry['ports'][std]['optional'] or entry['ports'][std]['pin'] in pins
                                                  or params.get(entry['ports'][std]['switch']) is True)]
    targets = {}
    for role, key in passive_class.L_TARGETS.get(out['class'], {}).items():
        if (magnet.get('design_l_nh') or {}).get(role) is not None:
            targets[key] = magnet['design_l_nh'][role]
    if out['class'] == 'transformer' and circuit is not None:
        pm = magnet.get('port_map') or {}
        pin = {std: entry['ports'][std]['pin'] for std in ('P1', 'P2', 'S1', 'S2')}
        if all(pin[s] in pm for s in pin):
            k = winding_coupling(circuit, (pm[pin['P1']], pm[pin['P2']]), (pm[pin['S1']], pm[pin['S2']]))
            if k is not None:
                targets['k'] = round(k, 6)
    if targets:
        out['targets'] = targets
    return out


def temporary_passive(sp, ctx, ids, revision, ring_hash):
    """The ``passive`` section of layout-gen's temporary Passive_TOP (current Flux coils + legacy legs, contract 13.4),
    in Flux's field layout so that readers need no second format; owner marks it temporary."""
    tags = _tags(sp.passive)
    LEG = ctx.layer('leg')
    cells = ctx.phys['cells']
    packaged = ctx.phys.get('packaged') or {}
    circuits = {graph['name']: graph for graph in packaged.get('subcircuits', [])}
    mags = []
    for i in sp.passive.insts:
        req = (i.master.meta or {}).get('flux_request') or {}
        legs = []
        for side, fid in sorted(ids.get(i.name, {}).items()):
            if side not in i.master.ports:
                continue                 # a floating tap the coil is drawn without (Flux center_tap false, contract §12 Q3)
            net = i.nets.get(side)
            pb = i.port(side).rect
            for l, pu, b in sp.passive.rects:
                if l == LEG and tags.get((l, tuple(b))) == net:
                    w = round(min(b[2] - b[0], b[3] - b[1]), 4)
                    legs.append({'leg': fid, 'layer': LEG, 'width_um': w, 'length_um': round(max(b[2] - b[0], b[3] - b[1]), 4),
                                 'bbox': _bb(_r(b)), 'root': bool(overlaps(b, pb)), 'source': 'legacy leg'})
        E = (i.master.notes or {}).get('body_extent')
        bb = _r(i.bbox())
        body = _r((i.x - E, i.y - E, i.x + E, i.y + E)) if E else bb
        role = (i.master.meta.get('opts_full') or {}).get('kind')
        ports = {port: side for side, port in ids[i.name].items()}
        magnet = {'name': i.name, 'role': role, 'port_map': ports, 'model': req.get('model'),
                  'bounds': _bb(bb), 'coil_bounds': _bb(body),
                  'design': {'model': req.get('model'), 'parameters': req.get('params'), 'layers': req.get('layers')},
                  'origin': [i.x, i.y], 'orientation': _flux_orient(i), 'geometry_hash': geometry_hash(i.master),
                  'legs': legs, 'flux_revision': req.get('flux_revision')}
        circuit = circuits.get(cells.get(i.master.name, {}).get('source'))
        if circuit is not None and (targets := _design_inductances(circuit, ports)):
            magnet['design_l_nh'] = targets
        magnet.update(class_fields(magnet, circuit, ctx))
        mags.append(magnet)
    pins = [{'name': n, 'layer': l, 'bbox': _bb(_r(b)), 'center': [round((b[0] + b[2]) / 2, 4), round((b[1] + b[3]) / 2, 4)]}
            for n, l, b, _ in sp.passive.pins]
    order = []
    for n in [p['name'] for p in pins]:
        if n not in order and n != PGS_PIN:
            order.append(n)
    sec = {'owner': 'layout-gen (temporary Passive_TOP until Flux delivers, contract 13.4)', 'revision': revision,
           'cell': sp.passive.name, 'instance': PASSIVE_INST, 'source': 'legacy', 'declared_areas': [], 'magnets': mags,
           'pins': pins, 'port_order': order,
           'ground_pins': ([PGS_PIN] if any(p['name'] == PGS_PIN for p in pins) else []) + ['GND_RING'],
           'assembly_hash': geometry_hash(sp.passive), 'ring_hash': ring_hash}
    if 'murphy_inner_rails' in sp.report:
        sec['owner'] = 'layout-gen (native Murphy split only, use exported Passive_TOP for EM)'
        sec['murphy_inner_rails'] = sp.report['murphy_inner_rails']
        sec['murphy_crossover_fill'] = sp.report['murphy_crossover_fill']
    sec['hash'] = section_hash(sec)
    return sec


def em_stale_sections(iface, profile=None, cache_dir=None, flux=None):
    """Names of what makes the EM result not current (contract §18). Empty list = current; None = no EM result.

    Always: 'assembly' / 'ring' (em.assembly_hash / em.ring_hash against the present passive.assembly_hash /
    top_assembly.ring_hash) and 'shared_ground' (the declared whitelist, passive.options, must be the solved one,
    passive.em_contract; a malformed declaration is never current).
    A record with ``em.em_dep_hash`` (Flux scheme b, api 1.14): only the EM dependency decides for active /
    top_assembly -- the present ``interface_v1.em_dependency_hash`` of the pinned Flux (``flux_em_dependency``)
    against the record, and em.em_dep_version against Flux's EM_DEP_VERSION; a difference is 'em_dep'.
    em.interface_sections is reference only then (``em_report``). When the Flux cannot be loaded (or has no
    em_dependency_hash) the list holds 'flux_unavailable' (``em_status``: unknown, never current silently).
    A legacy record (no em_dep_hash): every section recorded in em.interface_sections whose present hash differs is
    named (the whole-section rule of api <= 1.13). ``flux``: a callable iface -> flux_em_dependency result (tests)."""
    em = (iface.get('passive') or {}).get('em')
    if not em:
        return None
    out = []
    if em.get('assembly_hash') != iface['passive'].get('assembly_hash'):
        out.append('assembly')
    if em.get('ring_hash') != (iface.get('top_assembly') or {}).get('ring_hash'):
        out.append('ring')
    if em.get('em_dep_hash'):
        dep = (flux or (lambda d: flux_em_dependency(d, profile=profile, cache_dir=cache_dir)))(iface)
        if dep.get('status') != 'ok':
            out.append('flux_unavailable')
        elif dep['em_dep_hash'] != em['em_dep_hash'] or \
                (em.get('em_dep_version') is not None and em.get('em_dep_version') != dep.get('em_dep_version')):
            out.append('em_dep')
    else:
        for name, h in sorted((em.get('interface_sections') or {}).items()):
            sec = iface.get(name)
            if not isinstance(sec, dict) or h not in (sec.get('hash'), section_hash(sec)):
                out.append(name)
    # Flux rule (layout validation / layout validation): the shared-ground whitelist declared now (passive.options) must be the one the solve
    # used (passive.em_contract); a malformed declaration is never current
    psec = iface['passive']
    try:
        declared = normalize_shared((psec.get('options') or {}).get('shared_ground_conductors'))
        solved = normalize_shared((psec.get('em_contract') or {}).get('shared_ground_conductors'))
        if declared != solved:
            out.append('shared_ground')
    except ValueError:
        out.append('shared_ground')
    return out


def _status_of_stale(st):
    if st is None:
        return 'missing'
    if not st:
        return 'current'
    return 'unknown' if st == ['flux_unavailable'] else 'stale'


def normalize_shared(groups):
    """Canonical shared-ground declaration, the same rule as Flux magconn.normalize_shared: None -> []; a list of
    lists of non-empty net names, each group deduplicated and sorted with at least two distinct names, groups sorted and
    deduplicated; anything else raises ValueError."""
    if groups is None:
        return []
    if not isinstance(groups, list):
        raise ValueError('shared ground conductors must be a list of net-name lists')
    out = set()
    for g in groups:
        if not isinstance(g, list) or not all(isinstance(n, str) and n for n in g):
            raise ValueError('shared ground conductor group %r must be a list of net names' % (g,))
        names = tuple(sorted(set(g)))
        if len(names) < 2:
            raise ValueError('shared ground conductor group %r needs at least two distinct nets' % (g,))
        out.add(names)
    return [list(g) for g in sorted(out)]


def em_status(iface, profile=None, cache_dir=None, flux=None):
    """missing / stale / current / unknown of the EM result (contract §18; ``em_stale_sections`` names the reasons).
    current: em.assembly_hash and em.ring_hash equal the present ones, the shared-ground declaration is the solved
    one, and -- record with em_dep_hash -- the present EM dependency hash (pinned Flux) equals it, or -- legacy
    record -- every em.interface_sections hash equals its present section. unknown: the record has em_dep_hash but
    the pinned Flux could not compute the present one and nothing else is stale (callers must not treat it as
    current). Any definite reason (assembly / ring / em_dep / a legacy section / shared_ground) is stale."""
    return _status_of_stale(em_stale_sections(iface, profile=profile, cache_dir=cache_dir, flux=flux))


def em_report(iface, profile=None, cache_dir=None, flux=None, flux_passive=None):
    """Receipt record of a split interface (api 1.14, contract §18): both fingerprints of the present file --
    ``sections`` (whole-section hashes of active / top_assembly, interface v1 section_hash; Flux present_sections)
    and ``em_dep_hash`` / ``em_dep_version`` (interface_v1.em_dependency_hash of the pinned Flux; null with
    ``flux_status`` unavailable and its ``flux_reason``) -- plus ``em_status`` / ``em_stale`` of the file's EM record
    and, for reference, ``changed_sections`` (whole sections that differ from em.interface_sections).
    ``em_dep_basis``: 'file' (the passive section as written), 'flux_assembly' (the file holds layout-gen's temporary
    Passive_TOP section, source legacy, and ``flux_passive`` -- the passive section Flux's assembly of this file wrote,
    ``flux_assembly()['passive']`` -- replaces it for the hash: what an EM solve of this placement would record) or
    'temporary_passive' (temporary section and no Flux assembly: no em_dep_hash). Never raises."""
    rec = {'sections': {k: section_hash(iface[k]) for k in ('active', 'top_assembly') if isinstance(iface.get(k), dict)}}
    flux = flux or (lambda d: flux_em_dependency(d, profile=profile, cache_dir=cache_dir))
    basis, doc = 'file', iface
    if (iface.get('passive') or {}).get('source') == 'legacy':
        basis, doc = ('flux_assembly', dict(iface, passive=flux_passive)) if flux_passive else ('temporary_passive', None)
    try:
        dep = flux(doc) if doc is not None else {
            'status': 'unavailable', 'reason': 'temporary Passive_TOP (layout-gen legacy section) and no Flux assembly of it'}
    except Exception as e:      # noqa: BLE001 - a receipt field: never stops the flow
        dep = {'status': 'unavailable', 'reason': '%s: %s' % (type(e).__name__, e)}
    rec.update(em_dep_hash=dep.get('em_dep_hash'), em_dep_version=dep.get('em_dep_version'), em_dep_basis=basis,
               flux_revision=dep.get('revision'), flux_status=dep.get('status'))
    if dep.get('status') != 'ok':
        rec['flux_reason'] = dep.get('reason')
    em = (iface.get('passive') or {}).get('em')
    try:
        st = em_stale_sections(iface, flux=(lambda d: dep) if basis == 'file' else flux)
    except Exception as e:      # noqa: BLE001
        st, rec['em_error'] = ['error'], '%s: %s' % (type(e).__name__, e)
    rec.update(em_status=_status_of_stale(st), em_stale=st)
    if em:
        stored = em.get('interface_sections') or {}
        rec['changed_sections'] = sorted(k for k, h in rec['sections'].items() if k in stored and stored[k] != h)
        rec['record_em_dep_hash'] = em.get('em_dep_hash')
    return rec


def names_record(names, sp, iface):
    """names.json additions (NAMING.md 12.5): hierarchy, interface_pins, split <-> flat path aliases."""
    out = dict(names or {})
    out['hierarchy'] = SPLIT
    rows = iface['active']['connection_points'] + iface['top_assembly']['connection_points']
    out['interface_pins'] = [{'name': p['name'], 'top_net': p['top_net'], 'net': p['net'], 'layer': p['layer'], 'xy': p['at'],
                              'order': p['order'], 'side': p['side'], 'active_device': p.get('device'),
                              'magnet': p['magnet'], 'leg': p['leg']} for p in rows]
    aliases = []
    for i in sp.active.insts:
        if isinstance(i.master, Cell):
            aliases.append({'split': '%s/%s' % (ACTIVE_INST, i.name), 'flat': i.name})
    for i in sp.passive.insts:
        aliases.append({'split': '%s/%s' % (PASSIVE_INST, i.name), 'flat': i.name})
    out['path_aliases'] = aliases
    return out


# ------------------------------------------------------------------------------------------------ pin check
CHECK_CODES = ('active_over_magnet', 'contact_strip_point', 'leg_over_coil', 'assembly_pin_moved', 'assembly_leg_layer', 'assembly_leg_shadow', 'assembly_keepout',
               'assembly_min_leg_width', 'path_angle', 'path_point_off_centreline', 'pin_missing_active', 'top_patch_missing', 'instance_placement', 'cell_missing')


def _err(code, msg, **kw):
    return dict(code=code, message=msg, **kw)


def check_pins(gds_path, iface, tol=0.006, sp=None):
    """Interface check of a split layout. On the streamed GDS (cells, labels, shapes): every connection point is a
    label of its name on (<layer> pin) inside its box in Passive_TOP (else ``assembly_pin_moved``) and in Active_TOP
    (``pin_missing_active``), with the TOP metal patch (``top_patch_missing``); both tops at the origin, R0. On the
    Passive geometry (Flux's error codes, contract 13.2): leg metal only M9 (``assembly_leg_layer``), nothing on M1-M7
    inside a leg footprint (``assembly_leg_shadow``), no overlap with an Active keep-out (``assembly_keepout``), leg
    width >= the Active minimum (``assembly_min_leg_width``). Returns {'status', 'checked', 'errors': [{code, message}]}."""
    from .gds_read import read_cells
    from .ctx import load_rules
    rules = load_rules((iface.get('top') or {}).get('technology') or 'demo_a')
    cells = read_cells(gds_path)
    errs = []
    names = {'top': iface['top']['cell'], 'active': iface['active']['cell'], 'passive': iface['passive']['cell']}
    for k in ('top', 'active', 'passive'):
        if names[k] not in cells:
            errs.append(_err('cell_missing', 'cell %s missing in %s' % (names[k], gds_path)))
    if errs:
        return {'status': 'fail', 'checked': 0, 'errors': errs}
    refs = {r['name']: r for r in cells[names['top']]['srefs']}
    for k in ('active', 'passive'):
        r = refs.get(names[k])
        if r is None or abs(r['xy'][0]) > tol or abs(r['xy'][1]) > tol or r.get('angle', 0) or r.get('refl'):
            errs.append(_err('instance_placement', '%s is not instanced at the origin R0 in %s (%s)' % (names[k], names['top'], r)))
    pin_layer, draw = rules['gds']['pin_text'], rules['gds']

    def has_text(cell, point, box):
        if point.get('contact_rects'):
            x, y = point['at']
            bounds = (x, y, x, y)
        else:
            bounds = box
        return any(t['string'] == point['name'] and t['layer'] == pin_layer[point['layer']]
                   and bounds[0] - tol <= t['xy'][0] <= bounds[2] + tol
                   and bounds[1] - tol <= t['xy'][1] <= bounds[3] + tol for t in cells[cell]['texts'])

    def has_box(cell, layer, box):
        return any(b[0] <= box[0] + tol and b[1] <= box[1] + tol and b[2] >= box[2] - tol and b[3] >= box[3] - tol
                   for b in cells[cell]['boxes'].get((layer, None), ()))
    checked = 0
    for p in iface['active']['connection_points'] + iface['top_assembly']['connection_points']:
        for bb in p['rects']:
            b = (bb[0][0], bb[0][1], bb[1][0], bb[1][1])
            checked += 1
            L = p['layer']
            if not has_text(names['passive'], p, b) or not (has_box(names['passive'], pin_layer[L], b)
                                                                        or has_box(names['passive'], draw[L], b)):
                errs.append(_err('assembly_pin_moved', '%s: Passive_TOP has no %s pin at %s (interface at %s)'
                                 % (p['name'], L, _r(b), p['at']), pin=p['name']))
            if p.get('kind', 'contact') == 'contact':
                if not has_text(names['active'], p, b):
                    errs.append(_err('pin_missing_active', '%s: Active_TOP has no %s pin at %s' % (p['name'], L, _r(b)), pin=p['name']))
                if not has_box(names['top'], draw[L], b):
                    errs.append(_err('top_patch_missing', '%s: no %s patch in %s at %s' % (p['name'], L, names['top'], _r(b)),
                                     pin=p['name']))
    if sp is not None:
        errs += check_passive(sp, iface)
        errs += check_magnet_clearance(sp)
    return {'status': 'ok' if not errs else 'fail', 'checked': checked, 'errors': errs[:80], 'gds': str(gds_path),
            'codes': sorted({e['code'] for e in errs})}


def check_magnet_clearance(sp, space=None):
    """G45: the real geometry of every magnet (winding and PGS polygons / rects of the IND_* cells and of the PGS in
    Passive_TOP) against the real Active geometry (every drawing rect of Active_TOP and its sub-cells, pcell shapes):
    same layer, closer than ``space`` (M9: rules M9 min_space; other layers: touching) is ``active_over_magnet``."""
    rules = sp.active.rules
    LEG = sp.active.layer('leg')
    sp9 = space if space is not None else float(((rules.get('metal') or {}).get(LEG) or {}).get('min_space', 2.0))
    from .geom import grow
    mag, win = [], {}
    for i in sp.passive.insts:
        t = i.transform
        # the lead stubs at the magnet ports continue as legs / leads onto Active contacts of their own net: not checked
        # (access windows as Cell.pin_access: the port box grown by its larger side)
        stubs = [i.box(p.rect) for p in i.master.ports.values()]
        win[i.name] = [grow(sb, max(sb[2] - sb[0], sb[3] - sb[1])) for sb in stubs]
        for l, pu, q in i.master.polys:
            mag.append((l, i.name, ('poly', [t.pt(x, y) for x, y in q])))
        for l, pu, b in i.master.rects:
            if pu == 'drawing':
                mag.append((l, i.name, ('box', t.box(b))))
    for l, pu, q in sp.passive.polys:          # the PGS octagons
        mag.append((l, 'PGS', ('poly', list(q))))
    act = {}
    for l in {m[0] for m in mag}:
        act[l] = _tree_boxes(sp.active, l)
    errs = []
    for l, name, g in mag:
        gb = poly_bbox(g[1]) if g[0] == 'poly' else g[1]
        d = sp9 if l == LEG else 0.0
        for b in act.get(l, ()):
            if not overlaps(grow(gb, d + 1e-6), b) or any(_pos(b, w) for w in win.get(name, ())):
                continue
            if shapes_touch(g, ('box', grow(b, d - 1e-6) if d else b)):
                errs.append(_err('active_over_magnet', 'Active %s %s is within %g um of %s (%s)' % (l, _r(b), d, name, _r(gb))))
                if len(errs) > 40:
                    return errs
    # Passive leads / legs (M9) next to a winding outside the lead's own access window: a lead running along a coil
    # (G45: the tail N lead must not lie on the winding); pieces of each lead outside every window of that magnet
    tags = _tags(sp.passive)
    leads = [b for l, pu, b in sp.passive.rects if l == LEG and pu == 'drawing' and tags.get((l, tuple(b)))]
    for l, name, g in mag:
        if l != LEG:
            continue
        gb = poly_bbox(g[1]) if g[0] == 'poly' else g[1]
        for b in leads:
            if not overlaps(grow(gb, sp9 + 1e-6), b):
                continue
            pieces = [tuple(b)]
            for w in win.get(name, ()):
                pieces = [q for p_ in pieces for q in _minus(p_, w)]
            for q in pieces:
                if shapes_touch(g, ('box', grow(q, sp9 - 1e-6))):
                    errs.append(_err('leg_over_coil', 'Passive lead M9 %s comes within %g um of the %s winding outside its '
                                     'lead window' % (_r(q), sp9, name)))
                    break
    return errs


def _minus(b, w):
    """Rectangle b minus rectangle w (0..4 rectangles)."""
    if not _pos(b, w):
        return [b]
    out = []
    if b[1] < w[1]:
        out.append((b[0], b[1], b[2], w[1]))
    if b[3] > w[3]:
        out.append((b[0], w[3], b[2], b[3]))
    y0, y1 = max(b[1], w[1]), min(b[3], w[3])
    if b[0] < w[0]:
        out.append((b[0], y0, w[0], y1))
    if b[2] > w[2]:
        out.append((w[2], y0, b[2], y1))
    return [q for q in out if q[2] - q[0] > 1e-6 and q[3] - q[1] > 1e-6]


def check_passive(sp, iface):
    """Contract 13.2 on the Passive_TOP geometry (Flux's codes): leg layer, leg shadow, keep-outs, minimum leg width."""
    errs = []
    act = iface['active']
    legs_by = {(l['magnet'], l['leg']): l for l in act['legs']}
    tags = _tags(sp.passive)
    shapes = []

    def walk(c, t, top_level):
        for l, pu, b in c.rects:
            if pu == 'drawing':
                shapes.append((l, t.box(b), tags.get((l, tuple(b))) if top_level else None))
        for l, pu, q in c.polys:
            if pu == 'drawing':
                shapes.append((l, poly_bbox([t.pt(x, y) for x, y in q]), None))
        for i in c.insts:
            if isinstance(i.master, Cell):
                walk(i.master, i.transform.then(t), False)
    walk(sp.passive, Transform(), True)
    rules = act.get('layer_rules') or {}
    leg_layers_, shadow = set(rules.get('leg_layers') or leg_layers(sp.top.rules)), set(rules.get('leg_shadow_layers') or leg_shadow_layers(sp.top.rules))
    feet = []
    for leg in act['legs']:
        x0, x1 = leg['x_span_um']
        rb = leg['root_box']
        y0, y1 = sorted((leg['farthest_point_y_um'], rb[0][1] if leg['direction'] == 'down' else rb[1][1]))
        feet.append((leg, (x0, y0, x1, y1)))
    for l, b, n in shapes:
        for leg, fb in feet:
            if not _pos(b, fb):
                continue
            if l in shadow:
                errs.append(_err('assembly_leg_shadow', 'Passive %s shape %s lies under leg %s.%s (%s there are Active\'s)'
                                 % (l, _r(b), leg['magnet'], leg['leg'], _span(shadow, sp.top.rules))))
            elif n == leg['net'] and l not in leg_layers_:
                errs.append(_err('assembly_leg_layer', 'leg %s.%s has metal on %s (%s); legs may use only %s'
                                 % (leg['magnet'], leg['leg'], l, _r(b), ', '.join(sorted(leg_layers_)))))
    # keep-outs (contract 15(a)): Passive may overlap an Active structure only inside a connection-point box (the
    # contact itself); anywhere else is assembly_keepout
    cp_boxes = [(bb[0][0], bb[0][1], bb[1][0], bb[1][1]) for p in act['connection_points'] if p.get('kind') == 'contact'
                for bb in p.get('contact_rects') or p.get('rects') or [p['bbox']]]
    for k in act.get('keepouts') or []:
        kb = (k['bbox'][0][0], k['bbox'][0][1], k['bbox'][1][0], k['bbox'][1][1])
        for l, b, n in shapes:
            if l != k['layer'] or not _pos(b, kb):
                continue
            ov = _isect(b, kb)
            if any(c[0] - 1e-6 <= ov[0] and c[1] - 1e-6 <= ov[1] and ov[2] <= c[2] + 1e-6 and ov[3] <= c[3] + 1e-6
                   for c in cp_boxes):
                continue
            errs.append(_err('assembly_keepout', 'Passive %s %s overlaps the Active keep-out %s outside a connection point'
                             % (l, _r(b), k.get('name', kb))))
            break
    # contract §19: every contact_strip keep-out meets the box of the connection point it names (Flux checks it too)
    try:
        check_contact_strips(act.get('keepouts') or [], act['connection_points'])
    except SplitError as e:
        errs.append(_err('contact_strip_point', str(e)))
    # path_um (interface v1.1): 90 / 45 degree corners, every connection point of that leg on the centre line
    for leg in act['legs']:
        path = leg.get('path_um')
        if not path:
            continue
        for a, b in path_problems(path):
            errs.append(_err('path_angle', 'leg %s.%s: segment %s -> %s is neither 90 nor 45 degrees' % (leg['magnet'], leg['leg'], a, b)))
        for p in act['connection_points']:
            if p.get('magnet') == leg['magnet'] and p.get('leg') == leg['leg'] and not p.get('contact_rects') and not on_path(path, p['at'])[0]:
                errs.append(_err('path_point_off_centreline', '%s at %s is not on the centre line of %s.%s path_um'
                                 % (p['name'], p['at'], leg['magnet'], leg['leg']), pin=p['name']))
    # leg width at every connection point: the Passive leg pieces (M9) under the point, across their own axis
    pieces = [((b[0][0], b[0][1], b[1][0], b[1][1]), m['name'], lg['leg']) for m in iface['passive'].get('magnets') or []
              for lg in m.get('legs') or [] for b in ([lg['bbox']] if lg.get('bbox') else [])]
    for p in act['connection_points']:
        if p.get('kind') != 'contact' or not p.get('min_leg_width_um'):
            continue
        for bb in p['rects']:
            b = (bb[0][0], bb[0][1], bb[1][0], bb[1][1])
            under = [(lb, mg, lg) for lb, mg, lg in pieces if mg == p['magnet'] and lg == p['leg'] and _pos(lb, b)]
            if not under:
                continue
            w = max(min(lb[2] - lb[0], lb[3] - lb[1]) for lb, _, _ in under)
            if w + 1e-6 < p['min_leg_width_um']:
                errs.append(_err('assembly_min_leg_width', 'leg %s.%s is %.4g um wide at %s; Active needs at least %.4g um'
                                 % (p['magnet'], p['leg'], w, p['name'], p['min_leg_width_um']), pin=p['name']))
    _ = legs_by
    return errs


def _pinned_flux(profile=None, cache_dir=None):
    """(profile flux entry, cache dir, git-archive copy) of the Flux the layout profile pins -- the copy the generator
    uses (inductor.flux_source, one per revision in ``flux.cache_dir`` unless ``cache_dir``); (None, None, None) when
    the profile names no Flux. Raises when the copy cannot be made."""
    from pathlib import Path
    from .inductor import flux_source
    from .tools import load_profile
    fa = load_profile(profile).get('flux') or {}
    if not (fa.get('source') and fa.get('revision')):
        return None, None, None
    cache = Path(cache_dir or fa.get('cache_dir')).resolve()
    return fa, cache, flux_source({'flux': {'source': fa['source'], 'revision': fa['revision']}}, cache)


_EMDEP_CHILD = r"""
import sys, json
sys.path.insert(0, sys.argv[1])
import interface_v1
iface = json.loads(sys.stdin.read())
print(json.dumps({'em_dep_hash': interface_v1.em_dependency_hash(iface), 'em_dep_version': interface_v1.EM_DEP_VERSION,
                  'sections': interface_v1.present_sections(iface)}))
"""
_EMDEP_MEMO = {}


def flux_em_dependency(iface, profile=None, cache_dir=None):
    """The present EM dependency of ``iface`` by the pinned Flux (contract §18: Flux owns the field list and the
    fingerprint, layout-gen calls the same implementation): ``interface_v1.em_dependency_hash(iface)`` and
    ``EM_DEP_VERSION`` in a child process on the Flux copy of ``_pinned_flux`` (as ``flux_assembly``). Returns
    {status: ok, revision, em_dep_hash, em_dep_version, sections} or {status: unavailable, revision?, reason}; never
    raises (an older Flux without em_dependency_hash is unavailable). Memoised per (Flux copy, interface content)."""
    import subprocess
    import sys
    try:
        fa, cache, src = _pinned_flux(profile, cache_dir)
        if fa is None:
            return {'status': 'unavailable', 'reason': 'layout profile has no flux source / revision'}
        doc = json.dumps(iface, sort_keys=True, default=str)
        key = (str(src), hashlib.sha256(doc.encode()).hexdigest())
        if key in _EMDEP_MEMO:
            return dict(_EMDEP_MEMO[key])
        out = subprocess.run([sys.executable, '-B', '-I', '-c', _EMDEP_CHILD, str(src)], input=doc.encode(),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=str(cache), check=False, timeout=300)
        if out.returncode != 0:
            return {'status': 'unavailable', 'revision': fa['revision'], 'reason': out.stderr.decode()[-600:]}
        res = dict(json.loads(out.stdout.decode()), status='ok', revision=fa['revision'])
    except Exception as e:      # noqa: BLE001 - unknown, never current
        return {'status': 'unavailable', 'reason': '%s: %s' % (type(e).__name__, e)}
    _EMDEP_MEMO[key] = res
    return dict(res)


# ------------------------------------------------------------------------------------------------ Flux Passive_TOP assembly
_FLUX_CHILD = r"""
import sys, json
sys.path.insert(0, sys.argv[1])
import flux_api, interface_v1
a = json.loads(sys.stdin.read())
tech = json.load(open(sys.argv[2]))
iface = a['iface']
asm = interface_v1.assembly_from_interface(iface, extend_legs=True)
out = flux_api.generate_assembly(asm, tech)
res = {'ok': bool(out.get('ok')), 'errors': out.get('errors') or [], 'warnings': out.get('warnings') or []}
if out.get('ok'):
    res['problems'] = interface_v1.check_constraints(iface, out)
    res['pins'] = [{k: p.get(k) for k in ('name', 'layer', 'bbox', 'center', 'instance', 'leg', 'role')} for p in out['pins']]
    res['geometry_hash'] = out.get('geometry_hash')
    try:
        res['passive'] = interface_v1.write_passive(iface, out)['passive']
    except Exception as e:
        res['write_error'] = '%s: %s' % (type(e).__name__, e)
print(json.dumps(res, default=str))
"""


def flux_assembly(iface, profile=None, cache_dir=None, rules_pdk='demo_a'):
    """Run Flux's Passive_TOP assembly (flux_api.generate_assembly through its interface_v1 reader) on this interface
    file exactly as Flux reads it (``interface_v1.assembly_from_interface``: the magnets' Flux designs as written, legs
    lengthened by Flux to every connection point, centre-tap leads unchanged; the leg_length seed of the flux-ptop
    probe lengthened the centre-tap lead too and is gone, G37). The Flux is the one the layout profile pins (``flux.source`` / ``flux.revision``, the same
    git-archive copy the generator uses; a session profile pinned with --flux-rev applies here too). Returns
    {status: ok | fail | unavailable, revision, errors [{code, message}], warnings [codes], problems, pins, passive};
    never raises. The caller keeps the temporary Passive_TOP unless status is ok."""
    if (iface.get('passive') or {}).get('murphy_inner_rails'):
        return {'status': 'unavailable', 'reason': 'Use native Passive_TOP: Flux straight legs omit Murphy rails and crossover fill'}
    import subprocess
    import sys
    from pathlib import Path
    try:
        fa, cache, src = _pinned_flux(profile, cache_dir)
        if fa is None:
            return {'status': 'unavailable', 'reason': 'layout profile has no flux source / revision'}
        tech = Path(__file__).resolve().parents[2] / 'data' / 'layout_rules' / ('%s.flux_technology.json' % rules_pdk)
        doc = copy.deepcopy(iface)
        out = subprocess.run([sys.executable, '-B', '-I', '-c', _FLUX_CHILD, str(src), str(tech)],
                             input=json.dumps({'iface': doc}, default=str).encode(), stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, cwd=str(cache), check=False, timeout=600)
        if out.returncode != 0:
            return {'status': 'unavailable', 'revision': fa['revision'], 'reason': out.stderr.decode()[-600:]}
        res = json.loads(out.stdout.decode())
    except Exception as e:      # noqa: BLE001 - a probe: never stops the layout
        return {'status': 'unavailable', 'reason': '%s: %s' % (type(e).__name__, e)}
    errs = [{'code': e.get('code'), 'message': e.get('message')} for e in res.get('errors') or []]
    errs += [{'code': p.get('code'), 'message': p.get('message')} for p in res.get('problems') or []]
    return {'status': 'ok' if res.get('ok') and not errs else 'fail', 'revision': fa['revision'], 'source': fa['source'],
            'errors': errs, 'codes': sorted({e['code'] for e in errs}),
            'warnings': sorted({w.get('code') for w in res.get('warnings') or []}),
            'pins': res.get('pins'), 'passive': res.get('passive'), 'write_error': res.get('write_error')}
