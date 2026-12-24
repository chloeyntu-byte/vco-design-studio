"""Control-word interfaces and their expanded electrical net names."""

import copy
import re


LEGACY_BIT = re.compile(r'(MAIN|AUX|TAIL)_B(\d+)', re.IGNORECASE)
BIT = re.compile(r'(MAIN|AUX|TAIL)<(\d+)>')
BUS = re.compile(r'(MAIN|AUX|TAIL)<(\d+):0>')
_BANKS = {'CT_MAIN': 'MAIN', 'CT_AUX': 'AUX', 'CT_R3_main': 'MAIN', 'CT_R3_aux': 'AUX',
          'TR_N': 'TAIL', 'TR_P': 'TAIL'}


def member_name(name, cell=None):
    """Translate an electrical graph control bit into its OA member name."""
    match = LEGACY_BIT.fullmatch(name)
    if match:
        return '%s<%s>' % (match[1].upper(), match[2])
    if cell in _BANKS and re.fullmatch(r'B\d+', name):
        return '%s<%s>' % (_BANKS[cell], name[1:])
    return name


def member_aliases(cell):
    aliases = {}
    for port in cell.get('ports', []):
        name = port['name']
        new = member_name(name, cell['name'])
        if name != new:
            aliases[name] = new
    return aliases


def _cells(graph):
    yield graph
    for cell in graph.get('subcircuits', []):
        yield from _cells(cell)


def electrical_graph(graph):
    """Expand every interface into individual member nets for native netlist comparison and CDL."""
    draw = copy.deepcopy(graph)
    cells = list(_cells(draw))
    aliases = {cell['name']: member_aliases(cell) for cell in cells}
    for cell in cells:
        local = aliases[cell['name']]
        for p in cell.get('ports', []):
            p['name'] = local.get(p['name'], p['name'])
        for inst in cell['instances']:
            child = aliases.get(inst.get('master'), {})
            inst['nodes'] = {child.get(term, term): local.get(net, net) for term, net in inst['nodes'].items()}
    return draw


def _words(ports):
    by_word = {}
    for p in ports:
        if bit := BIT.fullmatch(p['name']):
            by_word.setdefault(bit[1], []).append(int(bit[2]))
    words = {}
    for prefix, indexes in by_word.items():
        width = len(indexes)
        if width > 1 and sorted(indexes) == list(range(width)):
            words[f'{prefix}<{width - 1}:0>'] = tuple(f'{prefix}<{k}>' for k in reversed(range(width)))
    return words


def control_ports(cell):
    """Describe OA control ports and their MSB-first members on the electrical interface."""
    members = [dict(p, name=member_name(p['name'], cell['name'])) for p in cell.get('ports', [])]
    result = _words(members)
    grouped = {member for word in result.values() for member in word}
    result.update({p['name']: (p['name'],) for p in members if BIT.fullmatch(p['name']) and p['name'] not in grouped})
    return {port: list(bits) for port, bits in result.items()}


def _group_ports(ports, words):
    member_bus = {member: bus for bus, members in words.items() for member in members}
    grouped = {}
    for port in ports:
        bus = member_bus.get(port['name'], port['name'])
        grouped.setdefault(bus, dict(port, name=bus))
    return list(grouped.values())


def interface_ports(cell):
    """Return the physical port list from a scalar graph or cell."""
    ports = [dict(p, name=member_name(p['name'], cell['name'])) for p in cell.get('ports', [])]
    return _group_ports(ports, _words(ports))


def _bus_expression(nets):
    """Use a range for an ordered word; retain positional mapping for other connections."""
    if (first := BIT.fullmatch(nets[0])) and tuple(nets) == tuple(
            f'{first[1]}<{k}>' for k in reversed(range(len(nets)))):
        return f'{first[1]}<{len(nets) - 1}:0>'
    return ','.join(nets)


def drawing_graph(graph):
    """Collapse each complete control word to one terminal at every hierarchy level."""
    draw = electrical_graph(graph)
    cells = list(_cells(draw))
    words = {cell['name']: _words(cell.get('ports', [])) for cell in cells}
    for cell in cells:
        cell['ports'] = _group_ports(cell.get('ports', []), words[cell['name']])
        for inst in cell['instances']:
            nodes = inst['nodes']
            for bus, members in words.get(inst.get('master'), {}).items():
                nodes[bus] = _bus_expression([nodes.pop(p) for p in members])
    return draw


def is_bus(net):
    return bool(BUS.fullmatch(net) or ',' in net)


def netlist_member(name):
    """Normalize the bracket spellings emitted by native netlisters."""
    match = re.fullmatch(r'(MAIN|AUX|TAIL)\\?[<\[](\d+)\\?[>\]]', name)
    return f'{match[1]}<{match[2]}>' if match else name


def apply_native_control_ports(spec, receipt):
    """Adapt the delivery fixture to the port names of the DUT in its native receipt."""
    aliases = receipt.get('control_bit_aliases', {})
    if not aliases:
        return
    for port in spec['ports']:
        for key in ('name', 'net'):
            port[key] = aliases.get(port[key], port[key])
    for register in spec.get('registers', []):
        register['members_lsb_first'] = [aliases.get(net, net) for net in register['members_lsb_first']]
    buses = {port: bits for port, bits in receipt['control_ports'].items() if len(bits) > 1}
    spec['source'].setdefault('port_buses', {}).update(buses)
