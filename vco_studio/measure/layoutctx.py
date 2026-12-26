"""``measure layout-context``: the layout context of a design (``ic.layout_context.v1``, layoutfile) from the table of
parasitic elements an annotation of its extraction wrote and its post-layout netlist package.

Three things, no solver: the table is checked; its names are made the names of the design (the annotation of an active
section names a contact by its port, ``OUTP__B3``: packaged.json says which module port sits there) and checked against
it (elements.Hierarchy); and the differential inductance between the points the tank inductor is contacted at is added,
from the S-parameters of the package.  Values and ids of the elements stay as they are: they have one source.

Nothing of one structure is written here: which nets are the tank, which module sits at a contact and which register bit
switches a cell come from the design and the package."""
from __future__ import annotations

import math
from pathlib import Path

from ..kernel.common import read_json, sha256
from . import elements as E, layoutfile, points as P, postnet

REF_DIFFERENCE = 0.01           # a device of the design against the size the data of an element were taken at


class LayoutError(ValueError):
    """The table, the design or the package cannot give a layout context (invalid input)."""


# ------------------------------------------------------------------------------------------------ the tank
def _magnets(graph, packaged):
    """{module name: module} of the modules that hold an inductance."""
    inductive = {i['name'] for i in graph['instances'] if i.get('role') == 'ind'}
    return {m['name']: m for m in packaged['modules'] if inductive & set(m['members'])}


def tank_module(graph, packaged):
    """(the module of the tank inductor, its P net, its N net)."""
    for slot in packaged.get('slots') or []:
        if slot.get('role') == 'tank_inductor':
            module = _magnets(graph, packaged).get((slot.get('modules') or [None])[0])
            if module and {'P', 'N'} <= set(module['ports']):
                return module, module['ports']['P'], module['ports']['N']
    raise LayoutError('the design has no tank inductor with the ports P and N (slot tank_inductor of packaged.json)')


def tank_taps(packaged, port_order, p_net, n_net, registers):
    """The contact points of the tank inductor among the ports of the S-parameters, in their order:
    [{'net': contact name, 'module', 'ports': (port on P, port on N), 'slot', 'bit' (bank cells), 'register', 'bit_port'}]."""
    contacts = (packaged.get('split') or {}).get('contacts') or {}
    modules = {m['name']: m for m in packaged['modules']}
    slot_of = {name: slot for slot in packaged.get('slots') or [] for name in slot.get('modules') or []}
    taps = []
    for port in port_order:
        prefix, sep, name = port.partition('__')
        other = n_net + '__' + name
        if prefix != p_net or not sep or other not in port_order:
            continue
        try:
            (_, at_p), (_, at_n) = contacts[port], contacts[other]
            module_name, port_p = at_p.split('.', 1)
            module_n, port_n = at_n.split('.', 1)
            module = modules[module_name]
        except (KeyError, ValueError) as exc:
            raise LayoutError('packaged.json does not say what sits at the contact %s (split.contacts)' % port) from exc
        if module_n != module_name:
            raise LayoutError('the two sides of the contact %s belong to different modules' % name)
        slot = slot_of.get(module_name)
        tap = {'net': name, 'module': module_name, 'ports': (port_p, port_n),
               'slot': slot['slot'] if slot else module['kind']}
        if module['kind'] == 'bank':
            bit_p, bit_n = port_p.rpartition('_')[0], port_n.rpartition('_')[0]
            register = module.get('register')
            pins = (registers.get(register) or {}).get('pins') or []
            pin = module['ports'].get(bit_p)
            if bit_p != bit_n or pin not in pins:
                raise LayoutError('the contact %s of the bank %s cannot be matched with a register bit' % (name, module_name))
            tap.update(register=register, bit=len(pins) - 1 - pins.index(pin), bit_port=bit_p, pins=pins,
                       ports=(port_p.rpartition('_')[2], port_n.rpartition('_')[2]))
        taps.append(tap)
    if not taps:
        raise LayoutError('the S-parameters have no contact pairs %s__* / %s__* of the tank inductor' % (p_net, n_net))
    return taps


# ------------------------------------------------------------------------------------------------ S-parameters
def tank_matrix(path, port_order, p_net, n_net, names, f_hz):
    """Differential inductance between the contacts ``names`` (H): Im of the differential transfer impedance over omega
    at ``f_hz``, linear between the two nearest points of the file."""
    import numpy as np
    from ..kernel.passive_metrics import read_touchstone
    freqs, s, z0 = read_touchstone(path, len(port_order))
    freqs = np.asarray(freqs, float)
    if not freqs[0] <= f_hz <= freqs[-1]:
        raise LayoutError('%.4g Hz is outside the S-parameters (%.4g .. %.4g Hz)' % (f_hz, freqs[0], freqs[-1]))
    k = int(np.searchsorted(freqs, f_hz, side='left'))
    rows = [k] if freqs[k] == f_hz else [k - 1, k]
    at_p = [port_order.index(p_net + '__' + n) for n in names]
    at_n = [port_order.index(n_net + '__' + n) for n in names]
    eye = np.eye(len(port_order))
    found = []
    for i in rows:
        sm = np.asarray(s[i])
        z = z0 * np.linalg.solve(eye - sm, eye + sm)
        diff = z[np.ix_(at_p, at_p)] - z[np.ix_(at_p, at_n)] - z[np.ix_(at_n, at_p)] + z[np.ix_(at_n, at_n)]
        found.append((diff.imag + diff.imag.T) / 2 / (2 * math.pi * freqs[i]))
    if len(rows) == 1:
        return found[0]
    w = (f_hz - freqs[rows[0]]) / (freqs[rows[1]] - freqs[rows[0]])
    return found[0] * (1 - w) + found[1] * w


# ------------------------------------------------------------------------------------------------ names
def cell_of(design, module, bit_port):
    """(name of the cell a bank switches with the module port ``bit_port``, number of such cells), in the names of the
    schematic."""
    bit_net = module['ports'][bit_port]
    found = []
    for member in module['members']:
        inner = [i['name'] for i in design.cell(member)['instances']
                 if i.get('master') in design.cells
                 and any(design.outer(member + '/' + n) == bit_net for n in (i.get('nodes') or {}).values())] \
            if design._inst(design.graph, member, member).get('master') in design.cells else []
        found += [member + '/' + name for name in inner] or [member]
    return design.shown(found[0]), len(found)


def tank_points(design, packaged, taps):
    """(rows of tank.taps, notes): every contact under the name the elements at it carry, its port left off."""
    modules = {m['name']: m for m in packaged['modules']}
    rows, notes = [], []
    for row in taps:
        if 'bit' in row:
            net, cells = cell_of(design, modules[row['module']], row['bit_port'])
            if cells > 1:
                notes.append('bit %d is made of %d cells: the contact carries the name of %s' % (row['bit'], cells, net))
            rows.append(layoutfile.tap(net, row['register'], row['bit']))
        else:
            rows.append(layoutfile.tap(row['module'], row['slot']))
    return rows, notes


def contact_names(design, packaged):
    """{contact port of the split schematic: the name of the same place in the schematic} (``split.contacts``): a bank
    contact is the port of the cell its bit switches (``CT_MAIN/IB3/P``), any other the port of its module
    (``GM_N/DP``, ``C0/p``)."""
    modules = {m['name']: m for m in packaged['modules']}
    out = {}
    for port, (_, at) in ((packaged.get('split') or {}).get('contacts') or {}).items():
        name, module_port = at.split('.', 1)
        module = modules.get(name)
        if module is None:
            raise LayoutError('packaged.json: the contact %s names no module (%s)' % (port, at))
        bit_port, _, side = module_port.rpartition('_')
        if module['kind'] == 'bank' and bit_port in module['ports']:
            out[port] = cell_of(design, module, bit_port)[0] + '/' + side
        else:
            out[port] = name + '/' + module_port
    return out


def rename(rows, names):
    """The rows with the contact ports of their nodes turned into names of the schematic."""
    return [dict(row, nodes=[names.get(n, n) if isinstance(n, str) else n for n in row['nodes']])
            if isinstance(row, dict) and isinstance(row.get('nodes'), list) else row for row in rows]


def check_elements(rows, design, path):
    """Notes on a table that can be used with a design; LayoutError otherwise, with every name the design lacks."""
    unknown = {}
    for row in rows:
        nodes = row.get('nodes') if isinstance(row, dict) else None
        for node in nodes if isinstance(nodes, list) else []:
            try:
                design.net(node)
            except E.ElementError:
                unknown.setdefault(str(node), row.get('id'))
    if unknown:
        raise LayoutError('%s: %d node name(s) are not in the design: %s'
                          % (path, len(unknown), ', '.join('%s (element %s)' % x for x in sorted(unknown.items()))))
    try:
        E.check(rows, design)
        notes = []
        resistors = sum(r['type'] == 'R' for r in rows)
        if resistors:
            notes.append('%d resistor element(s) are kept in the table; the estimate of the tank does not use them' % resistors)
        differing = {}
        for row in rows:
            scale = row.get('scale')
            if scale:
                size = design.size(scale['instance'], scale['param'])
                if not math.isclose(size, float(scale['ref']), rel_tol=REF_DIFFERENCE):
                    differing[scale['instance']] = (size, scale['ref'], scale['param'])
        notes += ['%s: the design has %s = %.6g, the elements were taken at %.6g' % (name, param, size, ref)
                  for name, (size, ref, param) in sorted(differing.items())]
    except E.ElementError as exc:
        raise LayoutError('%s: %s' % (path, exc)) from exc
    return notes


# ------------------------------------------------------------------------------------------------ everything
def build(table_path, design_dir, post_dir, f_ghz=None):
    """(document, what it was made from) of an element table, a design and its post-layout package."""
    facts = P.design_facts(design_dir)
    folder = Path(facts['design_dir'])
    table = layoutfile.read_table(table_path)
    for key in ('structure', 'pdk'):
        if table.get(key, facts[key]) != facts[key]:
            raise LayoutError('%s: the elements are for the %s %s, the design is %s' % (table_path, key, table[key], facts[key]))
    design = E.Hierarchy.of(folder)
    package = postnet.load(post_dir, facts)
    post = read_json(Path(package['folder']) / 'post.json')
    graph, packaged = design.graph, read_json(folder / 'packaged.json')
    _, p_net, n_net = tank_module(graph, packaged)
    elements = rename(table['elements'], contact_names(design, packaged))
    notes = check_elements(elements, design, table_path)
    nport = next((row for row in post.get('nport') or []
                  if any(p.startswith(p_net + '__') for p in row.get('port_order') or [])), None)
    if nport is None:
        raise LayoutError('%s holds no S-parameters of the tank inductor (nport of post.json): a layout context needs the '
                          'electromagnetic result of the layout' % package['folder'])
    taps = tank_taps(packaged, nport['port_order'], p_net, n_net, facts['registers'])
    f_hz = float(f_ghz) * 1e9 if f_ghz else facts.get('f_guess_hz')
    if not f_hz:
        raise LayoutError('the design states no centre frequency; give --f-ghz')
    matrix = tank_matrix(Path(package['folder']) / nport['file'], nport['port_order'], p_net, n_net,
                         [t['net'] for t in taps], f_hz)
    points, more = tank_points(design, packaged, taps)
    if table.get('tank') is not None:
        more.append('the tank section of the element table is replaced by the one of the S-parameters')
    doc = layoutfile.document(
        table, elements=elements, structure=facts['structure'], pdk=facts['pdk'],
        design={'design_id': facts['design_id'], 'layout_id': package['layout_id'] or package['content'],
                'graph_hash': facts['graph_hash']},
        tank_section=layoutfile.tank(f_hz, points, matrix),
        sources={'elements': {'file': Path(table_path).name, 'sha256': sha256(table_path)},
                 'passive_nport': {'file': nport['file'], 'sha256': nport['sha256']}},
        notes=notes + more)
    return doc, {'facts': facts, 'package': package, 'nport': nport, 'table': str(Path(table_path).resolve())}
