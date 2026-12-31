"""The tank of a generated design as the tank scan sees it, read from its netlists (no simulation).

``design_model``: the tank port (drains of the cross-coupled pair), port 2 (gates on another winding), common source
nodes, the ideal ties of a multi-core (its mode rule), and the module (category) of every top-level element: tank
inductor/transformer, main and aux bank, core devices, bias devices, fixed capacitors, common-mode inductors, other.
``code_params``: the testbench parameters of every main code.  ``measure.scan`` hands both to Tank Scan Lab as role hints.
"""
from __future__ import annotations

import copy
import re
from pathlib import Path

from ..kernel.common import read_json

GROUND = {'0', 'gnd!'}
CATEGORIES = ('tank_inductor', 'array_main', 'array_aux', 'core', 'bias', 'fixed_cap', 'other', 'cm_inductor', 'merge')


class TankModelError(RuntimeError):
    """The netlist is not a tank with a cross-coupled core this analysis knows."""


# ----------------------------------------------------------------------------------------------------- netlist model

def parse_elements(lines, top_start, top_end):
    """Top-level elements of the VCO subckt: name, nodes, master, rest; mutual inductors carry their inductors."""
    out = []
    for i in range(top_start + 1, top_end):
        s = lines[i].strip()
        if not s or s.startswith('//') or s.startswith('*'):
            continue
        if s.endswith('\\'):
            raise TankModelError('line continuation in the top subckt is not supported: %s' % s)
        m = re.match(r'^(\S+)\s+\(([^)]*)\)\s+(\S+)(.*)$', s)
        if m:
            out.append({'line': i, 'name': m.group(1), 'nodes': m.group(2).split(), 'master': m.group(3), 'rest': m.group(4)})
            continue
        m = re.match(r'^(\S+)\s+mutual_inductor\b(.*)$', s)
        if m:
            kv = dict(re.findall(r'(\w+)=(\S+)', m.group(2)))
            out.append({'line': i, 'name': m.group(1), 'nodes': [], 'master': 'mutual_inductor', 'rest': m.group(2),
                        'ind': [kv.get('ind1'), kv.get('ind2')]})
            continue
        raise TankModelError('unparsed line in the top subckt: %s' % s)
    return out


def classify(elements, roles, core_names, port_nets):
    """element name -> category (CATEGORIES). Inductors, their series/parallel loss resistors (RSL<x>/RPL<x> of L<x>)
    and mutual couplings form clusters; a cluster touching a port net is the tank inductor/transformer, any other
    cluster (tail / 2f / common-mode inductors) is cm_inductor."""
    byname = {e['name']: e for e in elements}
    parent = {}

    def root(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        parent[root(a)] = root(b)
    inductors = {e['name'] for e in elements if e['master'] == 'inductor' or roles.get(e['name']) == 'ind'}
    members = set(inductors)
    for e in elements:
        if e['master'] == 'mutual_inductor':
            members.add(e['name'])
            for ind in e['ind']:
                if ind in byname:
                    union(e['name'], ind)
        m = re.match(r'^RP?S?L(\w+)$', e['name'])
        if m and ('L' + m.group(1)) in inductors and (e['master'] == 'resistor' or roles.get(e['name']) == 'res'):
            members.add(e['name'])
            union(e['name'], 'L' + m.group(1))
    clusters = {}
    for n in members:
        clusters.setdefault(root(n), []).append(n)
    cat = {}
    for names in clusters.values():
        touch = {x for n in names for x in byname[n]['nodes']} & set(port_nets)
        for n in names:
            cat[n] = 'tank_inductor' if touch else 'cm_inductor'
    for e in elements:
        n = e['name']
        if n in cat:
            continue
        if n in core_names and n.startswith('MB'):
            cat[n] = 'bias'                   # bias/tail current device: a load of the tank, not part of the gm core
        elif n in core_names:
            cat[n] = 'core'
        elif re.match(r'^CT_R3_main\b', e['master']):
            cat[n] = 'array_main'
        elif re.match(r'^CT_R3_\w+$', e['master']):
            cat[n] = 'array_aux'
        elif n.startswith('TSLWIRE_'):
            cat[n] = 'merge'
        elif e['master'] == 'capacitor' or roles.get(n) == 'cap':
            cat[n] = 'fixed_cap'
        else:
            cat[n] = 'other'
    return cat


def module_role_of(category, touches_port):
    if category == 'core':
        return 'gm'
    if category == 'tank_inductor':
        return 'inductor'
    if category in ('array_main', 'array_aux') and touches_port:
        return 'array'
    return 'load'


def _ac_ground_nets(tb_lines):
    """Testbench nets held by an ideal source to ground (no AC voltage: no power, no probe needed)."""
    out = set(GROUND)
    for line in tb_lines:
        m = re.match(r'^\S+\s+\((\S+)\s+(\S+)\)\s+vsource\b', line)
        if m and m.group(2) in GROUND and 'mag=' not in line:
            out.add(m.group(1))
    return out


def design_model(gen):
    """Ports, merges and modules of a generated design (no simulation)."""
    from . import loopgain as lg
    gen = Path(gen)
    project = read_json(gen / 'project.json')
    graph = read_json(gen / 'graph.json')
    binding = project['binding'] if isinstance(project['binding'], dict) else read_json(gen / 'binding.json')
    tb_raw = (gen / 'tb.scs').read_text()
    circuit = (gen / 'circuit.scs').read_text()
    top = graph['name']
    lines = circuit.splitlines()
    top_start = next(i for i, l in enumerate(lines) if l.startswith('subckt ' + top + ' '))
    top_end = next(i for i in range(top_start + 1, len(lines)) if lines[i].startswith('ends'))
    sub_ports = lines[top_start].split()[2:]
    tb = lg._strip_tb(tb_raw)
    inst, portmap = lg._dut_map(tb, circuit, top)
    roles = {i['name']: i['role'] for i in graph['instances']}
    core = [i for i in graph['instances'] if i['role'] in ('nmos', 'pmos')]
    core_names = {i['name'] for i in core}
    order = {r: binding['roles'][r].get('netlist_terminal_order', ['d', 'g', 's', 'b'])
             for r in ('nmos', 'pmos') if r in binding.get('roles', {})}
    elements = parse_elements(lines, top_start, top_end)
    devices = {}
    for e in elements:
        if e['name'] in core_names:
            x = next(i for i in core if i['name'] == e['name'])
            o = (binding.get('roles', {}).get(x.get('binding_role') or '') or {}).get('netlist_terminal_order') \
                or order.get(roles[e['name']], ['d', 'g', 's', 'b'])
            devices[e['name']] = {'role': roles[e['name']], 'term': dict(zip(o, e['nodes']))}
    pair = [n for n in devices if not n.startswith('MB')]
    ref = sorted(pair, key=lambda n: (devices[n]['term']['d'] not in ('OUTP', 'OUTN'), devices[n]['role'], n))[:2]
    if len(ref) < 2:
        raise TankModelError('no cross-coupled pair found')
    p_node, n_node = devices[ref[0]]['term']['d'], devices[ref[1]]['term']['d']
    acg0 = _ac_ground_nets(tb)
    quiet0 = {p for p in sub_ports if portmap.get(p) in acg0} | GROUND
    common = sorted({devices[n]['term']['s'] for n in pair if devices[n]['term'].get('s') not in quiet0})
    drains = sorted({devices[n]['term']['d'] for n in pair})
    merges = []
    # contacts of one net along a coil leg (NET__USE, an EM model with one port per contact): the N and the P pair may
    # sit at different ones. Joined at their use: the leg between two gm contacts is left out of this measurement only.
    whole = {node.split('__', 1)[0]: node for node in (p_node, n_node)}
    for d in [d for d in drains if d not in (p_node, n_node) and d.split('__', 1)[0] in whole]:
        merges.append({'node': d, 'to': whole[d.split('__', 1)[0]], 'source': 'contact'})
        drains.remove(d)
    if len(drains) > 2:
        from ..kernel.generator import ic_rule
        rule = ic_rule(project['family'], project.get('variant'), project.get('naming', 'v1'))
        if not rule:
            raise TankModelError('multi-core without a mode rule (electrical ic_rule)')
        sign = {k.replace(inst + '.', '').replace('DUT.', ''): v[1] for k, v in rule.items()}
        for d in [d for d in drains if d not in (p_node, n_node)]:
            if d not in sign or p_node not in sign:
                raise TankModelError('no mode rule for node %s of family %s' % (d, project['family']))
            merges.append({'node': d, 'to': p_node if sign[d] == sign[p_node] else n_node, 'source': 'mode rule'})
    label = {p_node: 'CAL_P', n_node: 'CAL_N'}
    for m_ in merges:
        label[m_['node']] = label[m_['to']]
    ga, gb = devices[ref[0]]['term']['g'], devices[ref[1]]['term']['g']
    # gates on the opposite drains (directly or through a merged node): one port; otherwise port 2 on the gates.
    # P2 = gate of the N-drain device (in phase with P for positive feedback), N2 = gate of the P-drain device.
    port2 = not (label.get(ga) == 'CAL_N' and label.get(gb) == 'CAL_P')
    if port2:
        if ga in label or gb in label or ga == gb:
            raise TankModelError('gates %s/%s are neither on the opposite drains nor on a separate port' % (ga, gb))
        label[gb], label[ga] = 'CAL_P2', 'CAL_N2'
    port_nodes = {'CAL_P': p_node, 'CAL_N': n_node}
    if port2:
        port_nodes.update(CAL_P2=gb, CAL_N2=ga)
    extra = []
    for k, x in enumerate(common):
        # common source node(s) of the core: an extra measurement net with its own excitation (API 1.1); the fixture
        # current is removed in the reconstruction, so the node stays open as in the circuit
        if x in label:
            raise TankModelError('common node %s is already a port net' % x)
        lab = 'CAL_X%d' % (k + 1)
        label[x] = lab
        port_nodes[lab] = x
        extra.append(lab)
    for k, m_ in enumerate(merges):
        elements.append({'line': None, 'name': 'TSLWIRE_%d' % k, 'nodes': [m_['node'], m_['to']], 'master': 'dcblock',
                         'rest': ''})
    cat = classify(elements, roles, core_names, set(label))
    groups = {}
    for e in elements:
        groups.setdefault(cat[e['name']], []).append(e)
    module_role = {g: module_role_of(g, any(x in label for e in els for x in e['nodes'])) for g, els in groups.items()}
    return {'inst': inst, 'reference_pair': ref, 'port': [p_node, n_node], 'port2': port2, 'extra_nets': extra,
            'port_nodes': port_nodes, 'merges': merges, 'groups': {g: [e['name'] for e in els] for g, els in groups.items()},
            'module_role': module_role}


def code_params(project, codes):
    """tb parameter values per main code (the code, a tracking aux, a bias table) and the circuit of each code; a code
    whose circuit differs from the first one cannot share the Spectre process."""
    from ..kernel.generator import make_graph, emit_tb, emit_circuit
    out = {}
    for code in codes:
        p = copy.deepcopy(project)
        p['registers']['main']['value'] = int(code)
        graph, resolved = make_graph(p)
        params = {}
        for line in emit_tb(graph, resolved).splitlines():
            if line.startswith('parameters '):
                for k, v in re.findall(r'(\w+)=(\S+)', line):
                    params[k] = v
        out[code] = {'params': params, 'circuit': emit_circuit(graph, resolved['binding']), 'project': resolved}
    return out
