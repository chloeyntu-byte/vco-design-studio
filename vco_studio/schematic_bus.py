"""Vector terminals for OA drawings, derived from the scalar electrical graph."""

import copy
import re


def bank_bus(cell):
    name = cell['name']
    if name in ('CT_MAIN', 'CT_AUX'):
        prefix = name[3:]
    elif name in ('TR_N', 'TR_P'):
        prefix = 'TAIL'
    else:
        return None
    bits = [p['name'] for p in cell['ports'] if re.fullmatch(r'B\d+', p['name'])]
    bits.sort(key=lambda bit: int(bit[1:]), reverse=True)
    if not bits or bits != ['B%d' % n for n in reversed(range(len(bits)))]:
        return None
    members = {bit: '%s<%s>' % (prefix, bit[1:]) for bit in bits}
    name = '%s<%d:0>' % (prefix, len(bits) - 1) if len(bits) > 1 else next(iter(members.values()))
    return name, members


def drawing_graph(graph):
    """Project each bank's internal Bk ports onto a vector, keeping top-level scalar names.

    OA evaluates a concatenation label as an ordered signal expression, so
    MAIN_B3,...,MAIN_B0 connects to MAIN<3:0> without changing the parent nets.
    Individual bank instances remain scalar and connect to named bus members.
    """
    buses = {cell['name']: bus for cell in graph.get('subcircuits', []) if (bus := bank_bus(cell))}
    if not buses:
        return graph
    draw = copy.deepcopy(graph)
    for cell in draw.get('subcircuits', []) + [draw]:
        bus, members = buses.get(cell['name'], (None, {}))
        if bus is not None:
            pins = []
            for p in cell['ports']:
                if p['name'] not in members:
                    pins.append(p)
                elif p['name'] == next(iter(members)):
                    pins.append(dict(p, name=bus))
            cell['ports'] = pins
        for inst in cell['instances']:
            nodes = {term: members.get(net, net) for term, net in inst['nodes'].items()}
            if inst.get('master') in buses:
                child_bus, child_bits = buses[inst['master']]
                expression = ','.join(nodes[bit] for bit in child_bits)
                nodes = {term: net for term, net in nodes.items() if term not in child_bits}
                nodes[child_bus] = expression
            inst['nodes'] = nodes
    return draw


def scalar_aliases(graph, mapping):
    """Map emitted bus member names back to their scalar names in each bank."""
    aliases = {}
    for cell in graph.get('subcircuits', []):
        bus = bank_bus(cell)
        if bus:
            aliases[mapping[cell['name']]] = {member: bit for bit, member in bus[1].items()}
    return aliases


def cdl_scalar_names(text, aliases):
    """Restore local bank aliases in a native CDL listing before strict comparison."""
    cell = None
    lines = []
    for line in text.splitlines(keepends=True):
        fields = line.split()
        first = fields[0].upper() if fields else ''
        if first == '.SUBCKT':
            cell = fields[1]
        if cell in aliases and first and (not first.startswith('*') or first == '*.PININFO'):
            remap = aliases[cell]
            line = re.sub(r'(?<!\S)[A-Z]+[<\[]\d+[>\]](?=:|\s|$)',
                          lambda m: remap.get(m[0].replace('[', '<').replace(']', '>'), m[0]), line)
        if first == '.ENDS':
            cell = None
        lines.append(line)
    return ''.join(lines)
