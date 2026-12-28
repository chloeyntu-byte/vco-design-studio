"""A table of parasitic elements of a circuit: two-terminal capacitors and resistors between nets of its own netlist.

Who fills it (an estimate from the device sizes, an annotation from an extraction) and who uses it (a calculation, a netlist
with the elements added) do not matter to the table. One row:

    {"id": "CT_MAIN/IB3/p.gate", "type": "C", "nodes": ["CT_MAIN/IB3/BOT_P", "CT_MAIN/IB3/SWG"], "value": 3.1168e-14,
     "source": "annotated",
     "scale": {"instance": "CT_MAIN/IB3/MSW", "param": "w", "ref": 311.68, "fixed": 0.0, "per_unit": 1.0e-16}}

``nodes``     hierarchical names of the schematic (names.json of a generated design): instance names down to the cell, then the
              net in that cell; for a device (``C0/p``) the net at that terminal. ``0`` is the reference ground. A net of a cell that is a port is the net outside it; the name
              says where on that net the element sits. Elements are the real ones, never a differential equivalent, and hold in
              every state of the circuit.
``value``     F or Ohm.
``scale``     optional: the value follows one size of one device, value = fixed + per_unit x size. ``param``: ``w`` = total gate
              width in um (finger width x fingers x copies), ``nf`` = number of fingers (x copies). ``ref``: the size when the data were
              taken; ``value`` is the value there. Without ``scale`` the value is constant.
``source``    ``estimate`` | ``annotated``.

    Hierarchy.of(design_dir)           the devices and nets of a generated design under these names
    check(rows, design)                ElementError names what is wrong with a table (with a design also: every name exists)
    at_design(rows, design)            the rows with the values the devices of a design give them
    add_to_netlist(text, rows, design) the circuit netlist of a design (circuit.scs) with the elements in it
"""
from __future__ import annotations

import math
import re
from pathlib import Path

from ..kernel.common import read_json

SCHEMA = 'ic.layout_context.v1'       # the file that carries a table: elements[], includes[], structure, pdk, optional tank
TYPES = {'C': ('capacitor', 'c'), 'R': ('resistor', 'r')}
SOURCES = ('estimate', 'annotated')
PARAMS = ('w', 'nf')
GROUND = '0'
REQUIRED = ('id', 'type', 'nodes', 'value', 'source')
SCALE = ('instance', 'param', 'ref', 'fixed', 'per_unit')
REF_TOLERANCE = 0.02          # value against fixed + per_unit x ref


class ElementError(ValueError):
    """An element table, or a row of it, that cannot be used."""


def unsupported(doc):
    """What a layout context document holds that nothing here applies, as an error text; None when it can be used.
    ``coupled`` on an element: coupling between units of a cell that is there several times in parallel. ``corrections``:
    corrections of a cell from an extraction without shields. ``devices``: extracted layout parameters of devices (ad, as,
    sa, sb). Left out silently, each would give wrong numbers."""
    rows = doc.get('elements')
    ids = [str(r.get('id')) for r in rows if isinstance(r, dict) and 'coupled' in r] if isinstance(rows, list) else []
    found = (['coupled (%s%s)' % (', '.join(ids[:3]), ', ...' if len(ids) > 3 else '')] if ids else []) + [
        key for key in ('corrections', 'devices') if doc.get(key)]
    return 'the table of parasitics holds %s, which the VCO side does not support yet (coupled / corrections / devices): it cannot be used' % (
        ' and '.join(found)) if found else None


class Hierarchy:
    """The devices and nets of a design under the hierarchical names of its schematic (``CT_MAIN/IB3/MSW``, names.json), and what
    they are in its circuit (graph.json, circuit.scs: ``ICT/IB3/M0``). Without ``names`` the names of the circuit are used.
    ``modules``: the modules of packaged.json, whose ports are nets of the circuit."""

    def __init__(self, graph, names=None, modules=()):
        self.graph = graph
        self.cells = {s['name']: s for s in graph['subcircuits']}
        rows = (names or {}).get('instances') or ()
        self._graph_path = {r['packaged']: r['graph'] for r in rows if 'graph_members' not in r}
        self._shown = {g: p for p, g in self._graph_path.items()}
        self._ports = {m['name']: m['ports'] for m in modules or ()}
        self._alias, self._name = {}, {}
        for r in (names or {}).get('nets') or ():
            for old in r.get('aliases') or ():
                self._alias.setdefault((r['path'], r['name']), []).append(old)
                self._name[r['path'], old] = r['name']

    @classmethod
    def of(cls, design_dir):
        folder = Path(design_dir)
        extra = [read_json(folder / n) if (folder / n).is_file() else {} for n in ('names.json', 'packaged.json')]
        return cls(read_json(folder / 'graph.json'), extra[0], extra[1].get('modules'))

    # the circuit side: paths of graph.json
    def cell(self, path=''):
        """The cell an instance path of the circuit leads into ('' = the top)."""
        cell = self.graph
        for name in path.split('/') if path else ():
            master = self._inst(cell, name, path).get('master')
            if master not in self.cells:
                raise ElementError('%s: %s is a device, not a cell' % (path, name))
            cell = self.cells[master]
        return cell

    @staticmethod
    def _inst(cell, name, path):
        found = next((i for i in cell['instances'] if i['name'] == name), None)
        if found is None:
            raise ElementError('%s: no instance %s in %s' % (path, name, cell.get('name')))
        return found

    @staticmethod
    def split(path):
        scope, _, name = str(path).rpartition('/')
        return scope, name

    @staticmethod
    def nets(cell):
        ports = {p['name'] if isinstance(p, dict) else p for p in cell.get('ports') or ()}
        return ports | {n for i in cell['instances'] for n in (i.get('nodes') or {}).values()}

    def outer(self, path):
        """The outermost name of a net of the circuit: through the ports of the cells it is in."""
        scope, name = self.split(path)
        while scope:
            above, inst = self.split(scope)
            net = (self._inst(self.cell(above), inst, scope).get('nodes') or {}).get(name)
            if net is None:
                break
            scope, name = above, net
        return scope + '/' + name if scope else name

    def local(self, scope, net):
        """The name an outermost net has inside the cell at ``scope``; None when it does not reach there."""
        if net == GROUND:
            return GROUND
        prefix = scope + '/' if scope else ''
        return next((n for n in sorted(self.nets(self.cell(scope))) if self.outer(prefix + n) == net), None)

    def paths(self, master, scope=''):
        """Every instance path of a cell in the circuit."""
        for inst in self.cell(scope)['instances']:
            if inst.get('master') in self.cells:
                path = scope + '/' + inst['name'] if scope else inst['name']
                if inst['master'] == master:
                    yield path
                yield from self.paths(master, path)

    # the names of a table
    def _scope(self, scope, what):
        path = self._graph_path.get(scope) if self._graph_path and scope else scope
        if path is None:
            raise ElementError('%s: no instance %s in the design' % (what, scope))
        return path

    def where(self, node):
        """(path of the cell the name points into, net there) in the circuit, for a net name of a table."""
        scope, name = self.split(node)
        if scope in self._ports and scope not in self._graph_path:                # a module of the schematic that is no cell of the circuit
            if name not in self._ports[scope]:
                raise ElementError('%s: %s has no port %s' % (node, scope, name))
            return '', self._ports[scope][name]
        path = self._scope(scope, node)
        if path:
            above, inst = self.split(path)
            device = self._inst(self.cell(above), inst, node)
            if device.get('master') not in self.cells:          # a device: the net at one of its terminals
                found = next((n for t, n in (device.get('nodes') or {}).items() if t.lower() == name.lower()), None)
                if found is None:
                    raise ElementError('%s: %s has no terminal %s' % (node, scope, name))
                return above, found
        known = self.nets(self.cell(path))
        found = next((n for n in [name] + self._alias.get((scope, name), []) if n in known), None)
        if found is None:
            raise ElementError('%s: no net %s there' % (node, name))
        return path, found

    def net(self, node):
        """The outermost net of the circuit a net name of a table stands for."""
        if node == GROUND:
            return GROUND
        path, name = self.where(node)
        return self.outer(path + '/' + name if path else name)

    def device(self, instance):
        """The device of the circuit an instance name of a table stands for."""
        path = self._graph_path.get(instance, None if self._graph_path else instance)
        if path is None:
            raise ElementError('%s: no such device in the design' % instance)
        scope, name = self.split(path)
        return self._inst(self.cell(scope), name, instance)

    def inside(self, place):
        """The instance path of the circuit for the instance name of a table; None for a module that is no cell of the circuit."""
        return self._graph_path.get(place, None if self._graph_path else place)

    def shown(self, path):
        """The name a table uses for an instance path of the circuit."""
        return self._shown.get(path, path)

    def shown_net(self, scope, name):
        """The name a table uses for the net ``name`` of the cell at ``scope`` of the circuit."""
        scope = self.shown(scope)
        name = self._name.get((scope, name), name)
        return scope + '/' + name if scope else name

    def size(self, instance, param):
        """``w`` (um) or ``nf`` of a transistor, over all its fingers and copies."""
        p = self.device(instance).get('parameters') or {}
        if 'w' not in p or param not in PARAMS:
            raise ElementError('%s has no size %s' % (instance, param))
        fingers = float(p.get('nf', 1)) * float(p.get('m', 1))
        return float(p['w']) * 1e6 * fingers if param == 'w' else fingers


# ------------------------------------------------------------------------------------------------ rows
def _number(value, what):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ElementError('%s: a finite number is required, got %r' % (what, value))
    return float(value)


def check(rows, design=None):
    """The rows of a table that can be used; ElementError otherwise. With a design (Hierarchy): its nets and devices exist."""
    if not isinstance(rows, list):
        raise ElementError('elements must be a list')
    seen = set()
    for n, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ElementError('elements[%d] must be an object' % n)
        what = 'element %s' % (row.get('id') or n)
        missing = [k for k in REQUIRED if k not in row]
        if missing:
            raise ElementError('%s: %s missing' % (what, ', '.join(missing)))
        if row['id'] in seen:
            raise ElementError('%s is there twice' % what)
        seen.add(row['id'])
        if row['type'] not in TYPES or row['source'] not in SOURCES:
            raise ElementError('%s: type is one of %s, source one of %s' % (what, ' | '.join(TYPES), ' | '.join(SOURCES)))
        nodes = row['nodes']
        if not isinstance(nodes, list) or len(nodes) != 2 or not all(isinstance(x, str) and x for x in nodes) or nodes[0] == nodes[1]:
            raise ElementError('%s: nodes must be two different nets' % what)
        value, scale = _number(row['value'], what + ' value'), row.get('scale')
        if scale is not None:
            if not isinstance(scale, dict) or any(k not in scale for k in SCALE) or scale['param'] not in PARAMS:
                raise ElementError('%s: scale needs %s, with param %s' % (what, ', '.join(SCALE), ' | '.join(PARAMS)))
            at_ref = sum(_number(scale[k], '%s scale.%s' % (what, k)) * f for k, f in (('fixed', 1.0), ('per_unit', float(scale['ref']))))
            if abs(at_ref - value) > REF_TOLERANCE * abs(value) + 1e-18 * (row['type'] == 'C'):
                raise ElementError('%s: value %g is not fixed + per_unit x ref = %g' % (what, value, at_ref))
        if 'coupled' in row:
            raise ElementError('%s: %s' % (what, unsupported({'elements': [row]})))
        if design:
            for node in nodes:
                design.net(node)
            if scale is not None:
                design.size(scale['instance'], scale['param'])
    return rows


def value(row, size=None):
    """The value of a row, at ``size`` of the device it follows."""
    scale = row.get('scale')
    return float(row['value']) if scale is None or size is None else float(scale['fixed']) + float(scale['per_unit']) * float(size)


def at_design(rows, design):
    """The table for a design: every row that follows a device has the value the size of that device gives (never below 0)."""
    out = []
    for row in rows:
        scale = row.get('scale')
        if scale is None:
            out.append(row)
            continue
        size = design.size(scale['instance'], scale['param'])
        now = max(0.0, value(row, size))
        out.append(dict(row, value=now, scale=dict(scale, ref=size, fixed=scale['fixed'] if now else 0.0, per_unit=scale['per_unit'] if now else 0.0)))
    return out


def follow(ident, kind, nodes, instance, param, size, per_unit, fixed=0.0, source='estimate'):
    """A row whose value follows one size of one device."""
    return {'id': ident, 'type': kind, 'nodes': list(nodes), 'value': fixed + per_unit * size, 'source': source,
            'scale': {'instance': instance, 'param': param, 'ref': size, 'fixed': fixed, 'per_unit': per_unit}}


# ------------------------------------------------------------------------------------------------ netlist
def add_to_netlist(text, rows, design, left_out=None):
    """The circuit netlist of a design (circuit.scs) with every element as an ideal device in the cell its first inner net
    belongs to. A cell that is used several times must get the same elements everywhere. An element to a net that does not
    reach that cell (between two cells) has no place in the netlist: ElementError, or its id in ``left_out`` when the
    caller gives a list."""
    places = {}
    for row in rows:
        kind, key = TYPES[row['type']]
        nets = [design.net(n) for n in row['nodes']]
        scope = max((design.split(n)[0] for n in nets), key=len)
        local = [design.local(scope, n) for n in nets]
        if None in local and left_out is not None:
            left_out.append(row['id'])
            continue
        if None in local:
            raise ElementError('element %s: %s does not reach the cell at %s' % (row['id'], row['nodes'][local.index(None)], scope or 'the top'))
        places.setdefault(scope, []).append((tuple(local), kind, key, float(row['value'])))
    lines = {}
    for scope, found in sorted(places.items()):
        name = design.cell(scope)['name']
        if scope:
            same = list(design.paths(name))
            if any(sorted(places.get(p, [])) != sorted(found) for p in same):
                raise ElementError('the cell %s is used %d times with different elements' % (name, len(same)))
        lines[name] = ['%spar%d (%s %s) %s %s=%.9g' % (kind[0].upper(), k, a, b, kind, key, v)
                       for k, ((a, b), kind, key, v) in enumerate(sorted(found))]
    for name, extra in lines.items():
        end = re.compile(r'(?m)^ends %s[ \t]*$' % re.escape(name)).search(text)
        if not end:
            raise ElementError('the netlist has no cell %s' % name)
        text = text[:end.start()] + '\n'.join(extra) + '\n' + text[end.start():]
    return text
