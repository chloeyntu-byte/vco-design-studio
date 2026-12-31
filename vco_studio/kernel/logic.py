"""Logic circuits of the design: the inverters that drive the switches of the capacitor banks and of the tail array.

The devices are the binding's ``logic`` module (modules.py: one NMOS and one PMOS for every logic circuit); the sizes
are the project's, per circuit module and polarity::

    "logic_sizes": {"array": {"nmos": {"w": 1e-6, "l": 6e-8, "nf": 2, "bits": "same"}, "pmos": {"nf": 4}},
                    "tail_array": {"nmos": {"nfin": 4}}}

``w`` is the finger width, ``nfin`` the fins per finger (a FinFET whose width the PDK computes), ``bits`` how the
device goes over the bits of a per-bit bank: ``scale`` = width x 2^k as the switch it drives, ``same`` = one size for
all bits. A field left out keeps the size of the topology. Defaults: ``scale`` in the capacitor banks, ``same`` in the
tail array. A replicate bank has one inverter per identical unit, so ``bits`` does not apply there.

The main array's inverters keep their names (``inv``, ``inv_x<2^k>``); another module with other sizes gets its own
cells (``inv_aux``, ``inv_tail``). A project without the key is unchanged."""

import copy

from . import array_scaling, modules, pdkparams

KEY = 'logic_sizes'
MODULES = ('array', 'aux_array', 'tail_array')
FIELDS = ('w', 'l', 'nf', 'nfin', 'm')
COUNTS = ('nf', 'nfin', 'm')
BITS = ('scale', 'same')
PREFIX = {'array': 'inv', 'aux_array': 'inv_aux', 'tail_array': 'inv_tail'}


def default_bits(module):
    return 'same' if module == 'tail_array' else 'scale'


def settings(project):
    """{module: {'nmos' | 'pmos': {field: number, 'bits': mode}}} of a project, validated; empty parts dropped."""
    raw = (project or {}).get(KEY) or {}
    if not isinstance(raw, dict):
        raise ValueError(KEY + ' must map a module to its nmos / pmos sizes')
    out = {}
    for module, slots in raw.items():
        if module not in MODULES or not isinstance(slots, dict):
            raise ValueError('%s: unknown module %r (one of %s)' % (KEY, module, ', '.join(MODULES)))
        for slot, values in slots.items():
            path = '%s.%s.%s' % (KEY, module, slot)
            if slot not in ('nmos', 'pmos') or not isinstance(values, dict):
                raise ValueError(path + ': the slots are nmos and pmos, each with its sizes')
            clean = {}
            for name, value in values.items():
                if name == 'bits':
                    if value not in BITS:
                        raise ValueError(path + '.bits must be scale or same')
                    clean[name] = value
                elif name in FIELDS:
                    clean[name] = array_scaling.positive(value, path + '.' + name)
                    if name in COUNTS:
                        if clean[name] != int(clean[name]):
                            raise ValueError('%s.%s must be a whole number' % (path, name))
                        clean[name] = int(clean[name])
                else:
                    raise ValueError('%s: unknown field %r (%s, bits)' % (path, name, ', '.join(FIELDS)))
            if clean:
                out.setdefault(module, {})[slot] = clean
    return out


def drivers(graph):
    """[(module, cell, instance, bit weight, per-bit)] of every inverter instance of the switched arrays."""
    cells = {cell['name']: cell for cell in graph['subcircuits']}
    out = []
    for register in graph.get('bank_style') or {}:
        for name in array_scaling.bank_cells(graph, register):
            cell = cells.get(name)
            for inst in (cell or {}).get('instances', ()):
                if inst['role'] == 'subckt' and modules.is_driver(inst['master']):
                    out.append((array_scaling.module_for(register), cell, inst, int(cell.get('factor', 1)),
                                'factor' in cell))
    tail = graph.get('tail_r') or {}
    if tail:
        from . import tailres
        weights = tailres.segments(tail['style'], tail['bits'])
        for side in tail['sides'].values():
            for inst in cells[side['cell']]['instances']:
                if inst['role'] == 'subckt' and modules.is_driver(inst['master']):
                    out.append(('tail_array', cells[side['cell']], inst, int(weights[int(inst['name'][1:])]), True))
    return out


def _base(cell, sizes, binding, module, notes):
    """Bit-zero inverter: the topology's inverter with the project's sizes, inside the binding's model domain."""
    out = copy.deepcopy(cell)
    for inst in out['instances']:
        values = {k: v for k, v in (sizes.get(inst['role']) or {}).items() if k != 'bits'}
        if not values:
            continue
        params = inst['parameters']
        device = binding.get('roles', {}).get(inst.get('binding_role') or inst['role'], {})
        fin = device.get('fin') or {}
        limits = device.get('limits') or {}
        if 'nfin' in values:
            if inst.get('ideal') or not fin.get('width'):
                notes.append('%s.%s.%s.nfin: the bound device has no fin count; the value is not used'
                             % (KEY, module, inst['role']))
                values.pop('nfin')
            else:
                fins = pdkparams.fin_count(fin, values.pop('nfin'))
                values['w'] = pdkparams.fin_width(fin, fins)
        for name, value in values.items():
            low, high = limits.get(name) or (None, None)
            legal = low if low is not None and value < low * (1 - 1e-12) else \
                high if high is not None and value > high * (1 + 1e-12) else value
            if legal != value and not inst.get('ideal'):
                notes.append("%s.%s.%s.%s: %g is outside the binding's model domain; %g is used"
                             % (KEY, module, inst['role'], name, value, legal))
                value = legal
            params[name] = value
        inst.setdefault('provenance', {})['logic_sizes'] = dict(sizes[inst['role']])
    return out


def _sized(base, factor, modes, binding):
    from .generator import scale_device_width
    out = copy.deepcopy(base)
    for inst in out['instances']:
        if factor == 1 or modes[inst['role']] == 'same':
            continue
        if inst.get('ideal'):
            inst['parameters']['w'] *= factor
        else:
            device = binding.get('roles', {}).get(inst.get('binding_role') or inst['role'], {})
            scale_device_width(inst['parameters'], factor, device.get('limits') or {})
    return out


def apply(graph, binding, project):
    """Give every inverter the size of its module (see the module docstring); returns the notes. Runs after the banks
    and the tail array exist."""
    config = settings(project)
    if not config:
        return []
    cells = {cell['name']: cell for cell in graph['subcircuits']}
    template, uses, notes = cells['inv'], drivers(graph), []
    made = {}
    for module in MODULES:
        mine = [use for use in uses if use[0] == module]
        sizes = config.get(module) or {}
        if not mine:
            if sizes:
                notes.append('%s.%s: the design has no switch driver there' % (KEY, module))
            continue
        if any('bits' in v for v in sizes.values()) and not mine[0][4]:
            notes.append('%s.%s.bits: a replicate bank has one inverter per unit; the choice is not used' % (KEY, module))
        base = _base(template, sizes, binding, module, notes)
        modes = {role: (sizes.get(role) or {}).get('bits', default_bits(module)) for role in ('nmos', 'pmos')}
        wanted = {factor: _sized(base, factor, modes, binding) for factor in sorted({use[3] for use in mine} | {1})}

        def named(prefix):
            return {factor: prefix if cell['instances'] == base['instances'] else '%s_x%d' % (prefix, factor)
                    for factor, cell in wanted.items()}

        names = named('inv')
        if any(name in made and made[name]['instances'] != wanted[f]['instances'] for f, name in names.items()):
            names = named(PREFIX[module])
        used = {use[3] for use in mine}
        for factor, name in names.items():
            if factor in used:
                made.setdefault(name, dict(wanted[factor], name=name))
        for _module, _cell, inst, factor, _per_bit in mine:
            inst['master'] = names[factor]
    at = graph['subcircuits'].index(template)
    others = [cell for cell in graph['subcircuits'][at:] if not modules.is_driver(cell['name'])]
    kept = [cell for cell in graph['subcircuits'][:at] if not modules.is_driver(cell['name'])]
    graph['subcircuits'][:] = kept + list(made.values()) + others
    graph.setdefault('notes', []).extend(notes)
    return notes


def shown(graph, binding, module):
    """What the Design tab shows of a module's inverters: {'per_bit': bool, 'nmos' | 'pmos': {'cell', 'parameters'
    (bit 0), 'fin', 'bits': [(bit weight, parameters)]}}, or None without drivers in the module."""
    cells = {cell['name']: cell for cell in graph['subcircuits']}
    mine = sorted((use for use in drivers(graph) if use[0] == module), key=lambda use: use[3])
    if not mine:
        return None
    out = {'per_bit': mine[0][4]}
    for role in ('nmos', 'pmos'):
        rows = {}
        for _module, _cell, inst, factor, _per_bit in mine:
            dev = next(i for i in cells[inst['master']]['instances'] if i['role'] == role)
            rows.setdefault(factor, dev)
        first = rows[min(rows)]
        device = (binding.get('roles') or {}).get(first.get('binding_role') or role) or {}
        out[role] = {'cell': 'ideal' if first.get('ideal') else device.get('cell', ''),
                     'fin': device.get('fin') if (device.get('fin') or {}).get('width') else None,
                     'parameters': first['parameters'],
                     'bits': [(factor, dev['parameters']) for factor, dev in sorted(rows.items())]}
    return out
