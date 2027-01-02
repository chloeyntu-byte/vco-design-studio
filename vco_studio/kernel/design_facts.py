"""Circuit facts of a generated design for the other tools: the ``electrical`` section, the extra rows of the module table
and ``slots[]`` of ``packaged.json`` (docs/INTERFACE_V1.md "Electrical facts and slots").

Everything is derived from the design: the topology's ``electrical`` section (catalog.electrical), the packaged graph,
its names table and the project options. Nothing here changes the graph or enters a design identity. The words
(register roles, module kinds, slot roles) are those of vco_shared.roles.
"""
from __future__ import annotations

import re

MOS = ('nmos', 'pmos')
SLOT_VERSION = 1
GROUND = 'VSS'                                # reference net of every structure, a pin of the design
TAIL_BANK = 'tail_resistor_bank'
RAILS = {'VDD': 'core', 'VDDB': 'array_logic', 'VDC': 'bias'}      # role of a driven pin; register bits have their own
R_MOS, R_WIRE, R_LEAK = 1e3, 1e-3, 1e12       # dc_ports: one value per channel / winding, so a balanced pair cancels
DC_SHARE = 1e-3                               # ... a port with more than this share of the supply current carries DC


def bias_form(packaged):
    """How the operating current is set: ``{'form', 'net', 'devices'}``. ``current_source``: a transistor outside the
    core with its gate on VDC; ``gate_voltage``: VDC biases the core gates; ``self_biased``: no bias voltage."""
    subs = {s['name']: s for s in packaged['subcircuits']}
    users = []
    for inst in packaged['instances']:
        if inst['role'] in MOS and inst['nodes'].get('g') == 'VDC':
            users.append(inst['name'])
        elif inst['role'] == 'subckt':
            sub = subs[inst['master']]
            pins = [port for port, net in inst['nodes'].items() if net == 'VDC']
            if sub.get('kind') == 'bias' and any(i['role'] in MOS and i['nodes'].get('g') in pins for i in sub['instances']):
                users.append(inst['name'])
    if users:
        return {'form': 'current_source', 'net': 'VDC', 'devices': users}
    if any('VDC' in inst['nodes'].values() for inst in packaged['instances']):
        return {'form': 'gate_voltage', 'net': 'VDC', 'devices': []}
    return {'form': 'self_biased', 'net': None, 'devices': []}


def supplies(packaged):
    """{source of the design: role}: the supply and bias pins it has, and ``REG_<register>`` for the bit sources of each
    register (the instance names of the testbench request). Roles: core, array_logic, bias, register_bit."""
    ports = {p['name'] for p in packaged['ports']}
    out = {pin: role for pin, role in RAILS.items() if pin in ports}
    out.update(('REG_' + r['name'], 'register_bit') for r in packaged.get('registers') or [])
    return out


def electrical(project, graph, packaged):
    """The ``electrical`` section of the document, nets in the design's naming."""
    from . import catalog, naming, netpairs
    out = catalog.electrical(project['family'], project['variant'], naming.version(graph))
    out.pop('modules')              # module_options of the document
    out['bias'] = bias_form(packaged)
    out['supplies'] = supplies(packaged)
    out['ground'] = GROUND
    out['pairs'] = netpairs.pairs(packaged, _rails(out['supplies']))
    return out


def _rails(roles):
    return {GROUND} | {net for net, role in roles.items() if role in ('core', 'array_logic')}


def device_bindings(project, packaged, binding):
    """The PDK devices of the design: ``roles`` {device role of the instances (``binding_role``, else ``role``) or the word
    ``switch_device`` of the project: device cell}, ``used`` {device cell: {model, cell, count}} with the multiplicity of
    the cells. Ideal parts and roles without a PDK device are left out."""
    from . import bank_device
    entries = (binding.get('roles') if isinstance(binding, dict) else None) or {}
    subs = {s['name']: s for s in packaged['subcircuits']}
    roles, used = {}, {}

    def walk(instances, times):
        for inst in instances:
            if inst['role'] == 'subckt':
                walk(subs[inst['master']]['instances'], times)
                continue
            key = inst.get('binding_role') or inst['role']
            entry = entries.get(key) or {}
            if inst.get('ideal') or not entry.get('cell') or entry.get('library') == 'analogLib':
                continue
            roles[key] = entry['cell']
            row = used.setdefault(entry['cell'], {'model': entry.get('model'), 'cell': entry['cell'], 'count': 0})
            row['count'] += times
    walk(packaged['instances'], 1)
    word = project.get('switch_device')
    if word is not None:
        key = bank_device.ROLE if bank_device.selection(project) == bank_device.MODEL else 'nmos'
        cell = (entries.get(key) or {}).get('cell')
        if cell:
            roles.setdefault(key, cell)
            roles[word] = cell
    return {'roles': dict(sorted(roles.items())), 'used': dict(sorted(used.items()))}


# ------------------------------------------------------------------------------------------------ DC current
def _solve(edges):
    """Node voltages of a resistor network ``[(a, b, ohm)]`` between VDD = 1 V and VSS = 0 V (Gaussian elimination)."""
    nets = sorted({n for a, b, _ in edges for n in (a, b)} - {'VDD', 'VSS'})
    index = {n: k for k, n in enumerate(nets)}
    size = len(nets)
    rows = [[0.0] * (size + 1) for _ in nets]
    for k in range(size):
        rows[k][k] = 1 / R_LEAK
    for a, b, ohm in edges:
        for x, y in ((a, b), (b, a)):
            if x in index:
                row = rows[index[x]]
                row[index[x]] += 1 / ohm
                if y in index:
                    row[index[y]] -= 1 / ohm
                elif y == 'VDD':
                    row[size] += 1 / ohm
    for k in range(size):
        pivot = max(range(k, size), key=lambda r: abs(rows[r][k]))
        rows[k], rows[pivot] = rows[pivot], rows[k]
        for r in range(k + 1, size):
            f = rows[r][k] / rows[k][k]
            if f:
                rows[r] = [x - f * y for x, y in zip(rows[r], rows[k])]
    v = [0.0] * size
    for k in reversed(range(size)):
        v[k] = (rows[k][size] - sum(rows[k][j] * v[j] for j in range(k + 1, size))) / rows[k][k]
    return dict(zip(nets, v), VDD=1.0, VSS=0.0)


def _channels(inst, sub):
    """Conducting elements ``[(terminal a, terminal b, ohm)]`` of one instance at DC; capacitors and gates are open."""
    role = inst['role']
    if role in MOS:
        return [('d', 's', R_MOS)]
    if role in ('ind', 'res'):
        return [('p', 'n', R_WIRE)]
    if role == 'subckt' and sub.get('kind') == TAIL_BANK:
        return [('S', 'R', R_WIRE)]
    return []


def dc_ports(packaged):
    """{instance: [ports that carry the operating current]} of the top-level instances: the devices as a resistor network
    between VDD and VSS, every channel alike, so that the balanced legs of a pair cancel. Bank and DECAP cells are open."""
    subs = {s['name']: s for s in packaged['subcircuits']}
    edges, owner = [], []

    def add(inst, sub, net, port_of):
        for a, b, ohm in _channels(inst, sub):
            edges.append((net(a), net(b), ohm))
            owner.append((port_of(a), port_of(b)))

    for inst in packaged['instances']:
        sub = subs.get(inst.get('master'))
        name = inst['name']
        if inst['role'] == 'subckt' and sub.get('kind') in ('inductor', 'gm', 'bias'):
            for dev in sub['instances']:
                nodes = dev.get('nodes') or {}
                # a port keeps its own node, joined to the outer net: two ports on one net stay apart (split centre taps)
                add(dev, subs.get(dev.get('master')),
                    lambda t, n=nodes: (name, n[t]) if n[t] in inst['nodes'] else '%s/%s' % (name, n[t]),
                    lambda t: None)
            for port, net in inst['nodes'].items():
                edges.append(((name, port), net, R_WIRE))
                owner.append((None, (name, port)))
        else:
            add(inst, sub, lambda t: inst['nodes'][t], lambda t: (name, t))
    keys = {n: str(n) for e in edges for n in e[:2]}
    network = [(keys[a], keys[b], ohm) for a, b, ohm in edges]
    v = _solve(network)
    total = sum(abs(v[a] - v[b]) / ohm for a, b, ohm in network if 'VDD' in (a, b)) or 1.0
    out = {}
    for (a, b, ohm), ports in zip(network, owner):
        if abs(v[a] - v[b]) / ohm > DC_SHARE * total:
            for hit in ports:
                if hit:
                    out.setdefault(hit[0], []).append(hit[1])
    order = {i['name']: list(i['nodes']) for i in packaged['instances']}
    return {name: sorted(set(ports), key=order[name].index) for name, ports in out.items()}


# ------------------------------------------------------------------------------------------------ module table
def _graph_names(names):
    """{top instance of the packaged graph: its graph instances}."""
    return {i['packaged']: i.get('graph_members') or [i['graph']] for i in names['instances'] if '/' not in i['packaged']}


def _array_register(master, registers):
    """The register a top-level array cell belongs to (CT_MAIN -> main), None for other cells."""
    m = re.fullmatch(r'CT_(?:R3_)?([A-Za-z0-9]+)', master or '')
    return m.group(1).lower() if m and m.group(1).lower() in registers else None


def module_table(packaged, modules, names):
    """The schematic module table with the facts other tools need. The rows of the packaging stay first and keep their
    fields; the arrays, current sources, fixed capacitors and DECAP that sit at the top without a packaging wrapper follow
    with ``wrapper: false``. Added fields: ``magnet_role`` (main | tail), ``dc_ports``, ``use`` (the connection-point use
    in ``<net>__<use>``; the bits of an array have their own) and ``register`` (arrays)."""
    from .vendored import vcoif
    registers = {r['name'] for r in packaged.get('registers') or []}
    carries = dc_ports(packaged)
    members = _graph_names(names)
    bias_nets = {r['name'] for r in names['nets'] if not r['path'] and r['class'] == 'bias'}
    out = []
    for mod in modules:
        row = dict(mod)
        inst = next((i for i in packaged['instances'] if i['name'] == mod['name']), None)
        if inst is None:
            out.append(row)
            continue
        if row.get('kind') == 'inductor' and 'magnet_role' not in row:
            row['magnet_role'] = 'main' if {'OUTP', 'OUTN'} & set(inst['nodes'].values()) else 'tail'
        row['dc_ports'] = carries.get(row['name'], [])
        row['use'] = vcoif.use_of(row['name'])
        out.append(row)
    have = {m['name'] for m in modules}
    for inst in packaged['instances']:
        if inst['name'] in have:
            continue
        extra = {}
        register = _array_register(inst.get('master'), registers)
        if register:
            kind, extra = 'bank', {'register': register}
        elif inst.get('layout_role') == TAIL_BANK:
            kind, extra = 'resistor_array', {'register': 'tail'}
        elif inst.get('master') == 'DECAP':
            kind = 'decap'
        elif inst['role'] == 'cap':
            kind = 'fixed_cap'
        elif inst['role'] in MOS and inst['nodes'].get('g') in bias_nets:
            kind = 'bias'
        elif inst['role'] == 'res':
            kind = 'res_tap'
        else:
            continue
        use = 'TR' if kind == 'resistor_array' else vcoif.use_of(inst['name'])
        out.append(dict({'name': inst['name'], 'cell': inst.get('master'), 'kind': kind,
                         'members': members.get(inst['name'], [inst['name']]), 'ports': dict(inst['nodes']),
                         'port_order': list(inst['nodes']), 'wrapper': False,
                         'dc_ports': carries.get(inst['name'], []), 'use': use}, **extra))
    return out


def _module_roles(modules, packaged, project):
    """Add ``role`` (the word of vco_shared.roles ``part_role``) and ``removable`` to every row of the module table."""
    from . import module_switch
    registers = {r['name']: r['role'] for r in packaged.get('registers') or []}
    can = {row['name'] for row in module_switch.options(project) if 'remove' in row['can']}
    for row in modules:
        role = row['kind']
        if role == 'inductor':
            role = 'tail_inductor' if row.get('magnet_role') == 'tail' else 'tank_inductor'
        elif role == 'bank' and registers.get(row.get('register')) == 'second_harmonic_tuning':
            role = 'aux_bank'
        elif role == 'resistor_array':
            role = 'tail_r'
        elif row['name'] == module_switch.SOURCE_DECAP:
            role = 'decap'
        row['role'] = role
        row['removable'] = row['name'] in can


# ------------------------------------------------------------------------------------------------ slots
def _register(reg):
    # what code 0 does: a parallel tail array has every branch on at code 0 (a control bit at 1 turns its branch off)
    on = reg.get('active_level') == 'low' or (reg.get('role') == 'tail_resistor' and reg.get('connection') == 'parallel')
    return {'name': reg['name'], 'bits': reg['bits'],
            'encoding': reg.get('style', 'binary'),
            'polarity': 'zero_all_on' if on else 'zero_all_off'}


def _slot(name, role, impl, params, registers, modules, nets):
    return {'slot': name, 'role': role, 'interface': '%s@%d' % (role, SLOT_VERSION),
            'impl': '%s.%s' % (role, impl) if impl else None, 'params': params, 'registers': registers,
            'modules': [m['name'] for m in modules], 'nets': nets}


def _knob(param, low=0, high=None):
    return {'param': param, 'range': [low, high]}


def _bank_slot(reg, project, graph, modules):
    from . import fabrication
    aux = reg['role'] == 'second_harmonic_tuning'
    conf = project['registers'][reg['name']]
    params = {'style': ((graph.get('bank_style') or {}).get(reg['name']) or {}).get('style'),
              'capacitor': fabrication.capacitor_kinds(project)['array'], 'switch_device': project.get('switch_device'),
              'tracks': conf.get('track'),
              'knobs': {'capacitance': _knob('aux_cap_scale' if aux else 'bank_cap_scale'),
                        'switch_width': _knob('aux_switch_scale' if aux else 'bank_switch_scale'),
                        'bias_resistance': _knob('bank_bias_r_scale')}}
    mine = [m for m in modules if m.get('register') == reg['name']]
    nets = sorted({net for m in mine for port, net in m['ports'].items() if port in ('P', 'N')})
    return _slot(reg['name'], 'aux_bank' if aux else 'bank', reg.get('style', 'binary'), params, [_register(reg)], mine, nets)


def _tail_slot(project, facts, registers, modules):
    from . import tailres
    points = {k: dict(v, net=v.get('net', tailres.NETS[k])) for k, v in (facts['tail_r'] or {}).items() if k in ('n', 'p')}
    if not points:
        return None                       # no attach point, or a current source already sets the current (refused)
    cfg = tailres.config(project)
    mine = [m for m in modules if m.get('register') == 'tail']
    params = {'attach': points, 'knobs': {'r_lsb_ohm': _knob('tail_r.r_lsb_ohm')}}
    if cfg:
        params.update({k: cfg[k] for k in ('style', 'r_lsb_ohm', 'r_lsb_ohm_p', 'ron_frac', 'resistor')})
        if cfg['connection'] != tailres.LEGACY_CONNECTION:
            params['connection'] = cfg['connection']
    nets = sorted({m['ports']['S'] for m in mine} or {p['net'] for p in points.values()})
    return _slot('tail_r', 'tail_r', cfg['style'] if cfg else None, params,
                 [_register(r) for r in registers if r['role'] == 'tail_resistor'], mine, nets)


def _magnet_slot(mod, project):
    """A magnet names the structure of the passive tool and its topology options only, never dimensions."""
    from . import passive_select
    entry = (project.get('magnetics') or {}).get(mod['name']) or {}
    stock = passive_select.stock(project['family'], project['variant'], mod['name'])['structure']
    params = {'selected': bool(entry), 'leg_layout': (entry.get('legs') or {}).get('layout'),
              'pgs': (entry.get('pgs') or {}).get('enabled'), 'ring': (entry.get('ring') or {}).get('enabled')}
    role = 'tail_inductor' if mod.get('magnet_role') == 'tail' else 'tank_inductor'
    return _slot(mod['name'], role, entry.get('structure') or stock or 'template', params, [], [mod],
                 sorted(set(mod['ports'].values())))


def slots(project, graph, packaged, modules, facts):
    """``slots[]``: the replaceable parts of the design, in the order banks, tail-resistor array, magnets."""
    registers = packaged.get('registers') or []
    out = [_bank_slot(r, project, graph, modules) for r in registers if r['role'] != 'tail_resistor']
    tail = _tail_slot(project, facts, registers, modules)
    return out + ([tail] if tail else []) + [_magnet_slot(m, project) for m in modules if m.get('kind') == 'inductor']


def add(doc, project, graph, binding=None):
    """Add ``electrical``, ``device_bindings`` and ``slots`` to a ds.packaged.v1 document and complete its module table
    (in place). The pairs of the split view's contact nets follow those of the circuit's own nets."""
    from . import netpairs
    packaged, split = doc['packaged'], doc.get('split') or {}
    facts = doc['electrical'] = electrical(project, graph, packaged)
    if split.get('status') == 'ok':
        facts['pairs'] += netpairs.contact_pairs(split, facts['pairs'], _rails(facts['supplies']))
    doc['device_bindings'] = device_bindings(project, packaged, binding)
    doc['modules'] = module_table(packaged, doc['modules'], doc['names'])
    _module_roles(doc['modules'], packaged, project)
    doc['slots'] = slots(project, graph, packaged, doc['modules'], doc['electrical'])
    return doc
