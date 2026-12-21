"""Placement conventions shared by the schematic and circuit graph."""

import re


def split_block(inst, masters):
    """Identify the outer split instances from the interface roles or instance names."""
    role = masters.get(inst.get('master'), {}).get('kind')
    name = inst['name'].lower()
    if role in ('active_top', 'passive_top'):
        return role
    if name in ('active_top', 'passive_top'):
        return name
    return None


def cell_role(cell, masters, top=False):
    roles = {split_block(inst, masters) for inst in cell.get('instances', [])}
    if {'active_top', 'passive_top'} <= roles:
        return 'split_top'
    name = cell['name']
    if re.fullmatch(r'CT(?:U|B\d+)_(MAIN|AUX)', name):
        return 'cap_unit'
    if name in ('CT_MAIN', 'CT_AUX'):
        return 'bank'
    if name in ('TR_N', 'TR_P'):
        return 'tail_unit'
    if cell.get('kind') == 'active_top' or name in ('Active_TOP', 'ACTIVE'):
        return 'active_top'
    if cell.get('kind') == 'passive_top' or name in ('Passive_TOP', 'PASSIVE'):
        return 'passive_top'
    return 'flat_top' if top else None


def port_side(port, role):
    """RF legs are bidirectional in OA, but belong in the output column of a bank."""
    name = port['name']
    output = port.get('direction') == 'output' or name.split('__')[0] in ('OUTP', 'OUTN')
    output |= role in ('bank', 'cap_unit', 'tail_unit') and name in ('P', 'N', 'RTN', 'S')
    output |= role == 'bank' and bool(re.fullmatch(r'B\d+_(P|N|RTN)', name))
    return 'right' if output else 'left'


def branch(inst):
    """Return -1 for the P leg, +1 for the N leg, and 0 for shared devices."""
    nets = {net.split('__', 1)[0] for net in inst['nodes'].values()}
    for positive, negative in (('OUTP', 'OUTN'), ('UP', 'UN'), ('SP', 'SN'), ('DP', 'DN')):
        if (positive in nets) != (negative in nets):
            return -1 if positive in nets else 1
        if positive in nets:
            return 0
    return 0


def _device_kinds(inst, masters, depth=0):
    """The MOS polarities inside an instance (its own role, or the devices of its master cell)."""
    if inst.get('role') in ('nmos', 'pmos'):
        return {inst['role']}
    sub = masters.get(inst.get('master'))
    if not sub or depth > 3:
        return set()
    return set().union(set(), *(_device_kinds(i, masters, depth + 1) for i in sub.get('instances', [])))


def axis_order(inst, masters):
    """Top-to-bottom rank of an Active_TOP instance on the central axis, from the supply to ground as the circuit
    stacks: the PMOS tail (resistor array / current source), the PMOS core, the tank (arrays, then fixed
    capacitors), the NMOS core, what sits on the NMOS source node (a 2f array, a link capacitor), the NMOS current
    source and the NMOS tail resistor array."""
    name = inst['name']
    master = masters.get(inst.get('master'), {})
    nets = {str(net).split('__', 1)[0] for net in inst['nodes'].values()}
    kinds = _device_kinds(inst, masters)
    if master.get('kind') == 'tail_resistor_bank' or master.get('name') in ('TR_N', 'TR_P'):
        level = 0 if master.get('side') == 'p' or master.get('name') == 'TR_P' else 8
    elif name.startswith('GM') or master.get('kind') in ('gm',):
        level = 1 if kinds == {'pmos'} else 5
    elif inst.get('role') in ('nmos', 'pmos') or (kinds and master and not name.startswith('CT')):
        level = 0.5 if kinds == {'pmos'} else 7          # current source / bias
    elif any(n.startswith('SN') or n.startswith('TAIL') for n in nets):
        level = 6
    elif any(n.startswith('SP') for n in nets):
        level = 0.75
    elif name.startswith('CT'):
        level = 2 if 'MAIN' in name else 3
    else:
        level = 4                                        # fixed capacitors and other passives of the tank
    # P leg before N leg, the output winding before a second winding
    side = branch(inst)
    return level, name.replace('OUT', '0').rstrip('PN') if name[-1:] in 'PN' and side else name.replace('OUT', '0'), side


def slots(instances, role, masters):
    """Return placements as (column relative to the axis, row down from the top)."""
    items = {inst['name']: inst for inst in instances}
    if role == 'split_top':
        ordered = sorted(items, key=lambda n: {'active_top': -1, 'passive_top': 1}.get(split_block(items[n], masters), 0))
        return {name: (k - (len(ordered) - 1) / 2, 0) for k, name in enumerate(ordered)}
    if role == 'tail_unit':
        result = {}
        row = 0
        for bit in sorted({int(m[0]) for name in items if (m := re.search(r'\d+', name))}):
            resistors = sorted(n for n in items if n.startswith('R%d_' % bit))
            switch, inverter = 'MSW%d' % bit, 'I%d' % bit
            for k, name in enumerate(resistors):
                result[name] = (-1, row + k + 1)
            if inverter in items:
                result[inverter] = (1, row)
            if switch in items:
                result[switch] = (1, row + 1)
            row += len(resistors) + 1
        result.update({n: (0, row + k) for k, n in enumerate(sorted(items.keys() - result.keys()))})
        return result
    if role == 'bank':
        rows = {}
        for name in items:
            match = re.match(r'(?:U|IB)(\d+)', name)
            rows.setdefault(int(match[1]) if match else -1, []).append(name)
        return {name: (k - (len(row) - 1) / 2, y) for y, (_, row) in enumerate(sorted(rows.items(), reverse=True))
                for k, name in enumerate(sorted(row))}
    if role in ('gm', 'inverter'):
        def position(inst):
            drain = inst['nodes'].get('d')
            side = {'DP': -1, 'OUTP': -1, 'DN': 1, 'OUTN': 1}.get(drain, 0)
            return side if role == 'gm' else 0
        if role == 'gm' and len(items) == 2:
            pairs = sorted(items, key=lambda n: position(items[n]))
            return {pairs[0]: (-1, 0), pairs[1]: (1, 0)}
        return {name: (0, k) for k, name in enumerate(items)}
    if role == 'active_top':
        ordered = sorted(items, key=lambda n: axis_order(items[n], masters))
        return {name: (0, k) for k, name in enumerate(ordered)}
    if role not in ('flat_top', 'active_top'):
        width = 3 if len(items) > 5 else 2
        return {name: (k % width - (width - 1) / 2, k // width) for k, name in enumerate(items)}

    # Pair P/N blocks in the same functional section. Shared blocks take the axis.
    groups = {}
    for inst in items.values():
        master = masters.get(inst.get('master'), {})
        name = inst['name']
        if master.get('kind') in ('inductor', 'passive_top') or str(inst.get('master')).startswith('IND_'):
            section = 0 if 'TAIL' not in name else 6
        elif 'MAIN' in name:
            section = 1
        elif inst['role'] == 'cap':
            section = 2
        elif name.startswith('GM') or inst['role'] in ('nmos', 'pmos'):
            section = 3
        elif 'AUX' in name:
            section = 4
        else:
            section = 5
        side = branch(inst)
        groups.setdefault(section, {}).setdefault(side, []).append(name)
    result = {}
    row = 0
    for section in sorted(groups):
        sides = groups[section]
        for side, names in sides.items():
            for k, name in enumerate(sorted(names)):
                result[name] = side, row + k
        row += max(map(len, sides.values()))
    return result
