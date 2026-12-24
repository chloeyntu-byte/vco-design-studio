"""Static impedance of the passive network of a generated graph at one port (R, L, C with constant Q, coupled L).

A quick estimate before any simulation: the active devices are left out and no net is grounded by itself. Works on the
nets of the graph; no other tool is needed. ``document`` writes the same network as a Z11 Studio file.
"""
from __future__ import annotations

import math

QUALIFICATION = 'static_passive_projection'
COUPLING = 'M = k * sqrt(L1 * L2), signed k, abs(k) < 1'


def _numeric(value, parameters):
    from .common import evaluate_expression
    answer = float(evaluate_expression(value, parameters))
    if not math.isfinite(answer):
        raise ValueError('Non-finite numeric input')
    return answer


def _pdk_passive_value(instance, data):
    """Analytic value of a PDK capacitor / resistor that carries geometry instead of 'c' / 'r'."""
    if instance['role'] == 'cap':
        from .fabrication import fixed_cap_value
        return fixed_cap_value(instance)
    if instance['role'] == 'res':
        from .resistors import r_ohm
        binding = data.get('binding') or data['project'].get('binding')
        r = r_ohm(instance, binding if isinstance(binding, dict) else None)
        return r / float(instance.get('parameters', {}).get('m', 1) or 1) if r else None
    return None


def passives(data, port, selected_instances=None):
    graph = data['graph']
    nets = {net for inst in graph['instances'] for net in inst.get('nodes', {}).values()}
    if len(port) != 2 or port[0] == port[1] or not set(port).issubset(nets):
        raise ValueError('Select two distinct existing graph nets for the measurement port')
    supported = {'res': ('R', 'r', 1), 'cap': ('C', 'c', 1e15), 'ind': ('L', 'l', 1e12), 'mutual': ('K', 'k', 1)}
    selection = set(selected_instances) if selected_instances is not None else None
    chosen, omitted = [], []
    names = {i['name'] for i in graph['instances']}
    if selection is not None and not selection.issubset(names):
        raise ValueError('Unknown selected passive instance')
    for instance in graph['instances']:
        if instance['role'] not in supported or (selection is not None and instance['name'] not in selection):
            omitted.append(instance['name'])
            continue
        kind, parameter, scale = supported[instance['role']]
        values = instance.get('parameters', {})
        if kind in ('C', 'R') and parameter not in values:
            # PDK device of a manufacturable graph (fabrication.py): fixed MIM -> its modelled value
            # (fixed_cap.device_c_f), poly resistor -> the binding's resistance model; omitted when unknown
            value = _pdk_passive_value(instance, data)
            if value is None:
                omitted.append(instance['name'])
                continue
        else:
            value = _numeric(values.get(parameter, values.get('coupling')) if kind == 'K' else values[parameter], graph.get('parameters', {}))
        if kind != 'K' and value <= 0:
            raise ValueError('Passive values must be positive: ' + instance['name'])
        chosen.append({'id': instance['name'], 'kind': kind, 'value': value * scale,
                       'q': values.get('q', 'inf'), 'nodes': instance['nodes'], 'original': instance})
    if not chosen:
        raise ValueError('No passive instances in selected graph')
    selected_names = {p['id'] for p in chosen}
    for p in chosen:
        if p['kind'] == 'K':
            p['l1'] = p['nodes'].get('l1', p['original']['parameters'].get('ind1'))
            p['l2'] = p['nodes'].get('l2', p['original']['parameters'].get('ind2'))
            if not {p['l1'], p['l2']}.issubset(selected_names):
                raise ValueError('Mutual coupling references omitted inductors')
    return chosen, omitted




def _coupling(parts, inductors):
    """Normalized coupling matrix in the order of ``inductors``; refuses a set of k no physical windings can have."""
    import numpy as np
    index = {p['id']: i for i, p in enumerate(inductors)}
    k = np.eye(len(inductors))
    seen = set()
    for part in parts:
        if part['kind'] != 'K':
            continue
        a, b = index[part['l1']], index[part['l2']]
        if a == b or frozenset((a, b)) in seen or not abs(part['value']) < 1:
            raise ValueError('%s: a coupling joins two different inductors once, with abs(k) < 1' % part['id'])
        seen.add(frozenset((a, b)))
        k[a, b] = k[b, a] = part['value']
    if len(inductors) and float(np.linalg.eigvalsh(k).min()) < -1e-10:
        raise ValueError('The coupling factors are not physical together (coupling matrix not positive semidefinite)')
    return k


def _reachable(parts, port):
    """The parts connected to the port, directly or through a coupling, and one reference net per separate piece."""
    group = {}
    def root(net):
        while group.setdefault(net, net) != net:
            net = group[net]
        return net
    electric = [p for p in parts if p['kind'] != 'K']
    for part in electric:
        group[root(part['nodes']['p'])] = root(part['nodes']['n'])
    if root(port[0]) != root(port[1]):
        raise ValueError('No passive path between the port nets %s and %s' % tuple(port))
    by_id = {p['id']: p for p in electric}
    links = [(root(by_id[p['l1']]['nodes']['p']), root(by_id[p['l2']]['nodes']['p'])) for p in parts if p['kind'] == 'K']
    active, grown = {root(port[1])}, True
    while grown:
        more = {b for a, b in links if a in active} | {a for a, b in links if b in active}
        grown = not more <= active
        active |= more
    used = [p for p in parts if root((p if p['kind'] != 'K' else by_id[p['l1']])['nodes']['p']) in active] \
        if electric else []
    nets = sorted({p['nodes'][t] for p in used if p['kind'] != 'K' for t in ('p', 'n')} | set(port))
    reference = {piece: port[1] if piece == root(port[1]) else min(n for n in nets if root(n) == piece) for piece in active}
    return used, nets, set(reference.values())


def solve(parts, port, frequencies_hz):
    """(complex impedance in ohm per frequency, number of parts not connected to the port). ``parts`` from passives():
    values in ohm, pH, fF; Q is constant over frequency."""
    import numpy as np
    f = np.asarray([float(x) for x in frequencies_hz])
    if not f.size or f.size > 10000 or not np.all(np.isfinite(f)) or np.any(f <= 0):
        raise ValueError('Provide 1..10000 finite positive frequencies in Hz')
    used, nets, reference = _reachable(parts, port)
    index = {net: i for i, net in enumerate(n for n in nets if n not in reference)}
    inductors = [p for p in used if p['kind'] == 'L']
    k = _coupling(used, inductors)
    n = len(index)
    w = 2 * np.pi * f
    a = np.zeros((f.size, n + len(inductors), n + len(inductors)), dtype=complex)
    for part in used:
        if part['kind'] not in ('R', 'C'):
            continue
        x, y = index.get(part['nodes']['p']), index.get(part['nodes']['n'])
        if part['nodes']['p'] == part['nodes']['n']:
            continue
        if part['kind'] == 'R':
            g = np.full(f.size, 1 / part['value'], dtype=complex)
        else:
            reactance = 1 / (w * part['value'] * 1e-15)
            g = 1 / (reactance / float(part['q']) - 1j * reactance)
        for net, other in ((x, y), (y, x)):
            if net is not None:
                a[:, net, net] += g
                if other is not None:
                    a[:, net, other] -= g
    for i, part in enumerate(inductors):
        row = n + i
        for net, sign in ((index.get(part['nodes']['p']), 1), (index.get(part['nodes']['n']), -1)):
            if net is not None:
                a[:, net, row] += sign
                a[:, row, net] += sign
        for j, other in enumerate(inductors):
            mutual = k[i, j] * math.sqrt(part['value'] * other['value']) * 1e-12
            a[:, row, n + j] -= 1j * w * mutual
        a[:, row, row] -= w * part['value'] * 1e-12 / float(part['q'])
    b = np.zeros((f.size, n + len(inductors), 1), dtype=complex)
    b[:, index[port[0]], 0] = 1
    try:
        z = np.linalg.solve(a, b)[:, index[port[0]], 0]
    except np.linalg.LinAlgError:
        raise ValueError('The passive network has no unique solution (a floating part or an ideal loop)')
    if not np.all(np.isfinite(z)):
        raise ValueError('The passive network gives a non-finite impedance')
    return z, len(parts) - len(used)


def document(parts, port, graph_hash=None):
    """The network as a Z11 Studio file: the parts in a row, one horizontal wire per net."""
    electric = [p for p in parts if p['kind'] != 'K']
    if any(p['id'] == 'PORT1' for p in parts):
        raise ValueError('PORT1 instance name is reserved by Z11')
    electric.append({'id': 'PORT1', 'kind': 'P', 'value': 0, 'q': 0, 'nodes': {'p': port[0], 'n': port[1]}})
    nets = sorted({p['nodes'][t] for p in electric for t in ('p', 'n')})
    ys = {net: 400 + i * 60 for i, net in enumerate(nets)}
    out, wires = [], []
    for i, part in enumerate(electric):
        x = 200 + i * 200
        out.append(dict({key: part[key] for key in ('id', 'kind', 'value', 'q')}, x=x, y=100, rotation=0,
                        **({'dot': 0} if part['kind'] == 'L' else {})))
        wires += [[[x + dx, 100], [x + dx, ys[part['nodes'][t]]]] for t, dx in (('p', -40), ('n', 40))]
    right = 400 + len(electric) * 200
    wires += [[[0, y], [right, y]] for y in ys.values()]
    out += [{'id': p['id'], 'kind': 'K', 'value': p['value'], 'l1': p['l1'], 'l2': p['l2'], 'x': 0, 'y': 0, 'rotation': 0}
            for p in parts if p['kind'] == 'K']
    return {'parts': out, 'wires': wires, 'junctions': [], 'studio_source_graph_hash': graph_hash}


def analyze(data, port, frequencies_hz, selected_instances=None):
    """(result record, Z11 Studio document) of one generated design (graph, project, binding)."""
    parts, omitted = passives(data, port, selected_instances)
    z, ignored = solve(parts, port, frequencies_hz)
    rows = [{'frequency_Hz': float(f), 'Z_real_ohm': float(v.real), 'Z_imag_ohm': float(v.imag)}
            for f, v in zip(frequencies_hz, z)]
    return {'port': list(port), 'coupling_convention': COUPLING, 'qualification': QUALIFICATION,
            'omitted_instances': omitted, 'rows': rows, 'ignored_component_count': ignored,
            'limitations': ['Linear static RLC/mutual model with constant Q; not HB/PN/startup evidence.',
                            'Active devices and their parasitics are omitted; bias/reference nets are not automatically grounded.']}, \
        document(parts, port, data['graph_hash'])
