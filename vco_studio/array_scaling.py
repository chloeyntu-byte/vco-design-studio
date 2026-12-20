"""Explicit unit sizing for the devices in a tuning bank."""

import math

from . import fabrication, modules, pdkparams, resistors
from .common import evaluate_expression

SLOTS = ('switch', 'switch_p', 'cap', 'res')
MODULES = ('array', 'aux_array', 'tail_array')
TAIL_PARAMETERS = {'switch': ('nf', 'm', 'nfin'), 'switch_p': ('nf', 'm', 'nfin'),
                   'res': ('r', 'w', 'l', 'm', 'segments', 'parallel')}
COUNTS = {'m', 'nf', 'nv', 'nh', 'nfin', 'segments', 'parallel'}
PARAMETERS = {
    'switch': ('m', 'nf', 'nfin', 'w', 'l'),
    'switch_p': ('m', 'nf', 'nfin', 'w', 'l'),
    'cap': ('m', 'nf', 'nh', 'nv', 'l', 'w', 'c', 's'),
    'res': ('m', 'w', 'r', 'l', 'parallel', 'segments'),
}


def positive(raw, label):
    try:
        value = float(evaluate_expression(raw)) if not isinstance(raw, bool) else 0
    except (ValueError, TypeError, ArithmeticError, SyntaxError):
        value = 0
    if not math.isfinite(value) or value <= 0:
        raise ValueError(label + ' must be a positive finite number')
    return value


def options(project):
    """Project overrides indexed by module and slot, in canonical parameters and SI units."""
    raw = project.get('array_scaling', {})
    if not isinstance(raw, dict) or set(raw) - set(MODULES):
        raise ValueError('array_scaling must map array, aux_array or tail_array to device settings')
    result = {}
    for module, slots in raw.items():
        if not isinstance(slots, dict) or set(slots) - set(TAIL_PARAMETERS if module == 'tail_array' else SLOTS):
            raise ValueError('Invalid array_scaling device slots for ' + module)
        for slot, setting in slots.items():
            path = 'array_scaling.' + module + '.' + slot
            if not isinstance(setting, dict) or set(setting) != {'param', 'value'}:
                raise ValueError(path + ' requires param and value')
            param = setting['param']
            if not isinstance(param, str):
                raise ValueError(path + '.param requires a parameter name')
            result.setdefault(module, {})[slot] = (param, positive(setting['value'], path + '.value'))
    return result


def module_for(register):
    return {'main': 'array', 'tail': 'tail_array'}.get(register, 'aux_array')


def device_options(inst, binding, slot, module=None):
    """Supported explicit sizing choices with actual CDF names and current bit-zero values."""
    values = inst['parameters']
    if inst.get('ideal'):
        params = ('w',) if slot.startswith('switch') else ('c', 'm') if slot == 'cap' else ('r', 'm')
        device = {'parameter_map': {key: key for key in params}}
    else:
        device = binding.get('roles', {}).get(inst.get('binding_role') or inst['role'], {})
    cdf = pdkparams.cdf_parameters(device)
    native = device.get('parameter_map', {})
    net = device.get('netlist_parameter_map', native)
    defaults = device.get('defaults', {})
    fin = device.get('fin') or {}
    fin_key = fin.get('canonical', 'nfin')
    if fin:
        values = pdkparams.netlist_values(device, values)
    out = {}
    for canonical in (TAIL_PARAMETERS if module == 'tail_array' else PARAMETERS)[slot]:
        key = fin_key if canonical == 'nfin' and fin else canonical
        actual = native.get(key) or (fin.get('parameter') if canonical == 'nfin' and fin else None)
        if not actual or (key not in net and not inst.get('ideal')):
            continue
        raw = values.get(key, device.get('seed_parameters', {}).get(key))
        if raw is None:
            raw = (cdf.get(actual) or {}).get('default', defaults.get(actual))
        if raw is None and canonical == 'm':
            raw = 1
        try:
            value = positive(raw, actual)
        except ValueError:
            continue
        out[canonical] = (actual, value)
    return out


def bank_cells(graph, register):
    record = graph['bank_style'][register]
    return record.get('cells') or ['CT_R3U_' + register]


def set_unit(inst, binding, module, slot, setting, factor, cell):
    """Write one explicit sizing choice to the canonical graph shared by both exporters."""
    param, unit = setting
    path = 'array_scaling.' + module + '.' + slot
    if param not in device_options(inst, binding, slot, module):
        raise ValueError('%s: %s is not a mapped sizing parameter for %s' %
                         (path, param, cell + '/' + inst['name']))
    value = unit * factor
    if param in COUNTS and (not value.is_integer() or (param in ('nv', 'nh') and int(value) % 2)):
        raise ValueError(path + '.' + param + ' requires a positive ' +
                         ('even integer' if param in ('nv', 'nh') else 'integer'))
    if param in ('nv', 'nh') and fabrication.is_mom(inst):
        limits = ((fabrication.rules(binding) or {}).get('mom') or {}).get('n_range')
        if limits and not limits[0] <= value <= limits[1]:
            raise ValueError(path + ': MOM finger count outside the declared range in ' + cell)
    device = binding.get('roles', {}).get(inst.get('binding_role') or inst['role'], {})
    fin = device.get('fin') if param == 'nfin' else None
    vals = inst['parameters']
    if fin:
        if not fin.get('min', 1) <= value <= (fin.get('max') or math.inf):
            raise ValueError(path + ': fin count outside the declared range in ' + cell)
        vals['w'] = value * float(fin['w_per_fin'])
    else:
        vals[param] = int(value) if param in COUNTS else value
    return device


def apply(graph, binding, overrides, sw_unit):
    """Replace the automatic scaling for explicit slots, after the capacitor master is selected."""
    if not overrides:
        return
    from .generator import split_switch

    byname = {cell['name']: cell for cell in graph['subcircuits']}
    mom_rows = {row['path']: row for row in graph.get('bank_caps', {}).get('caps', [])}
    applied = set()
    for register in graph['bank_style']:
        module = module_for(register)
        slots = overrides.get(module, {})
        for bit, name in enumerate(bank_cells(graph, register)):
            for inst in byname[name]['instances']:
                slot = modules.slot_for(module, inst['role'])
                if slot not in slots:
                    continue
                param, _ = slots[slot]
                factor = 2 ** bit
                inverse = slot == 'res' and param in ('r', 'l', 'segments')
                device = set_unit(inst, binding, module, slot, slots[slot], 1 / factor if inverse else factor, name)
                vals = inst['parameters']
                if sw_unit and slot == 'switch' and not inst.get('ideal'):
                    split_switch(vals, sw_unit['nf_max'])
                if slot == 'res':
                    inst.pop('r_ohm', None)
                    inst.pop('sim_r_ohm', None)
                    nominal = resistors.value(vals, device)
                    if nominal is not None:
                        inst['r_ohm'] = nominal
                row = mom_rows.get(name + '/' + inst['name'])
                if row is not None:
                    c_eff = fabrication.mom_value(inst) / row.get('series', 1)
                    row.update(nv=vals['nv'], nh=vals['nh'], m=vals.get('m', 1), c_eff_f=c_eff,
                               error_rel=c_eff / row['mim_c_f'] - 1)
                applied.add((module, slot))
    missing = {(module, slot) for module, slots in overrides.items() for slot in slots} - applied
    if missing:
        raise ValueError('No array device for ' + ', '.join('.'.join(key) for key in sorted(missing)))
