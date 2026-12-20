"""Explicit unit sizing for the devices in a tuning bank."""

from dataclasses import dataclass
from fractions import Fraction
import math
import re

from . import fabrication, modules, pdkparams, resistors
from .common import evaluate_expression

SLOTS = ('switch', 'switch_p', 'cap', 'res')
MODULES = ('array', 'aux_array', 'tail_array')
TAIL_PARAMETERS = {'switch': ('nf', 'm', 'nfin'), 'switch_p': ('nf', 'm', 'nfin'),
                   'res': ('r', 'w', 'l', 'm', 'segments', 'parallel', 'mf')}
SERIES = {'r', 'l', 'segments'}
COUNTS = {'m', 'nf', 'nv', 'nh', 'nfin', 'segments', 'parallel', 'mf'}
PARAMETERS = {
    'switch': ('m', 'nf', 'nfin', 'w', 'l'),
    'switch_p': ('m', 'nf', 'nfin', 'w', 'l'),
    'cap': ('m', 'nf', 'nh', 'nv', 'l', 'w', 'c', 's'),
    'res': ('m', 'w', 'r', 'l', 'parallel', 'segments', 'mf'),
}


def positive(raw, label):
    try:
        value = float(evaluate_expression(raw)) if not isinstance(raw, bool) else 0
    except (ValueError, TypeError, ArithmeticError, SyntaxError):
        value = 0
    if not math.isfinite(value) or value <= 0:
        raise ValueError(label + ' must be a positive finite number')
    return value


@dataclass(frozen=True)
class Setting:
    param: str | None = None
    value: float | None = None
    second: str | None = None

    def record(self):
        result = {'param': self.param, 'value': self.value} if self.param else {}
        if self.second:
            result['second'] = {'param': self.second}
        return result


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
            if not isinstance(setting, dict) or set(setting) not in (
                    {'param', 'value'}, {'param', 'value', 'second'}, {'second'}):
                raise ValueError(path + ' requires param and value, second, or both')
            param, value = setting.get('param'), None
            if 'param' in setting:
                if not isinstance(param, str) or not param:
                    raise ValueError(path + '.param requires a parameter name')
                value = positive(setting['value'], path + '.value')
            second = setting.get('second')
            if 'second' in setting and (not isinstance(second, dict) or set(second) != {'param'}
                                        or not isinstance(second['param'], str) or second['param'] not in COUNTS or second['param'] == param):
                raise ValueError(path + '.second requires a different count parameter')
            result.setdefault(module, {})[slot] = Setting(param, value, second and second['param'])
    return result


def module_for(register):
    return {'main': 'array', 'tail': 'tail_array'}.get(register, 'aux_array')


def device_options(inst, binding, slot, module=None, *, series_copies=False):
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
        copy_count = series_copies and module == 'tail_array' and slot == 'res' and key in ('m', 'mf', 'parallel')
        if not actual or (key not in net and not inst.get('ideal') and not copy_count):
            continue
        raw = values.get(key, device.get('seed_parameters', {}).get(key))
        if raw is None:
            raw = (cdf.get(actual) or {}).get('default', defaults.get(actual))
        if raw is None and canonical in COUNTS - {'nv', 'nh', 'nfin'}:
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


def second_choices(choices, primary):
    return {key: choices[key] for key in ('m', 'segments', 'parallel', 'mf', 'nf', 'nfin', 'nh', 'nv')
            if key in choices and key != primary and choices[key][0] != choices.get(primary, (None,))[0]}


def master_key(device):
    if device.get('library') and device.get('cell'):
        return '/'.join((device['library'], device['cell'], device.get('view', 'symbol')))
    return None


def bounds(inst, binding, param, actual):
    device = binding.get('roles', {}).get(inst.get('binding_role') or inst['role'], {})
    declared = (device.get('limits') or {}).get(param) or (device.get('limits') or {}).get(actual)
    observed = binding.get('cdf_limits', {}).get(master_key(device), {}).get(actual, {})
    ranges = [declared or (None, None), (observed.get('min'), observed.get('max'))]
    fin = device.get('fin') if param == 'nfin' else None
    if fin:
        ranges.append((fin.get('min', 1), fin.get('max')))
    if param in ('nv', 'nh') and fabrication.is_mom(inst):
        mom = ((fabrication.rules(binding) or {}).get('mom') or {}).get('n_range')
        if mom:
            ranges.append(mom)
    low = max((float(evaluate_expression(lo)) for lo, _ in ranges if lo is not None), default=None)
    high = min((positive(hi, actual) for _, hi in ranges if hi is not None), default=None)
    if low is not None and (not math.isfinite(low) or low < 0 or (high is not None and low > high * (1 + 1e-9))):
        raise ValueError('Inconsistent array limits for ' + actual)
    return low, high


def _in_range(value, limits):
    low, high = limits
    return (low is None or value >= low * (1 - 1e-9)) and (high is None or value <= high * (1 + 1e-9))


def _valid_count(param, value):
    if param not in COUNTS:
        return True
    step = 2 if param in ('nv', 'nh') else 1
    count = round(value)
    return count > 0 and count % step == 0 and math.isclose(value, count, rel_tol=1e-12, abs_tol=1e-12)


def _split(target, param, limits, second, base, second_limits, divide, copies):
    """Choose the smallest integral multiplier that preserves the target and both count grids."""
    low, high = limits
    low2, high2 = second_limits
    if copies and not _in_range(base, second_limits):
        return None
    if divide:
        first, last = (target / high if high else 1), (target / low if low else math.inf)
    else:
        first, last = (low / target if low else 1), (high / target if high else math.inf)
    if not copies:
        first = max(first, low2 / base if low2 else 1)
        last = min(last, high2 / base if high2 else math.inf)
    first = max(2, math.ceil(first - 1e-9))
    if param in COUNTS and divide:
        if not _valid_count(param, target):
            return None
        count = round(target) // (2 if param in ('nv', 'nh') else 1)
        divisors = {part for k in range(1, math.isqrt(count) + 1) if count % k == 0 for part in (k, count // k)}
        factors = (k for k in sorted(divisors) if first <= k <= last + 1e-9)
    else:
        # Unit counts are integral. Only a possible half-integer inverse target or even grid needs extra candidates.
        if param in COUNTS and not divide:
            # The inverse array weight is a power of two. Reduce the fractional part before choosing the multiple.
            grid = 2 if param in ('nv', 'nh') else 1
            step = (Fraction(target).limit_denominator(2**24) / grid).denominator
        else:
            step = 1
        start = (first + step - 1) // step * step
        end = min(last, start + step)
        factors = range(start, math.floor(end + 1e-9) + 1, step)
    for count in factors:
        value = target / count if divide else target * count
        if (_valid_count(param, value) and _in_range(value, limits)
                and (copies or (_valid_count(second, base * count) and _in_range(base * count, second_limits)))):
            return value, count
    return None


def _write(inst, device, param, value):
    fin = device.get('fin') if param == 'nfin' else None
    if fin:
        inst['parameters']['w'] = round(value) * float(fin['w_per_fin'])
    else:
        inst['parameters'][param] = round(value) if param in COUNTS else value


def set_unit(inst, binding, module, slot, setting, factor, cell, bit=0, *, switch_max=None):
    """Apply sizing to one device. Return the number of series devices for a tail resistor."""
    param, unit = setting.param, setting.value
    choices = device_options(inst, binding, slot, module)
    path = 'array_scaling.' + module + '.' + slot + ' (' + cell + '/' + inst['name'] + ')'
    if param not in choices:
        raise ValueError('%s: %s is not a mapped sizing parameter' % (path, param))
    actual = choices[param][0]
    secondary = device_options(inst, binding, slot, module, series_copies=param in SERIES)
    second_options = second_choices(secondary, param)
    second = setting.second or next(iter(second_options), None)
    if second is not None and second not in second_options:
        raise ValueError('%s: %s is not a mapped second sizing parameter' % (path, second))
    second_name, base = second_options.get(second, (None, None))
    device = binding.get('roles', {}).get(inst.get('binding_role') or inst['role'], {})
    limits = bounds(inst, binding, param, actual)
    if param == 'nf' and switch_max:
        limits = limits[0], min(limits[1] or math.inf, switch_max)
    low, high = limits
    if not _valid_count(param, unit):
        requirement = 'an even integer' if param in ('nv', 'nh') else 'an integer'
        raise ValueError(path + ': bit-zero ' + actual + ' requires ' + requirement)
    domain = (max(low or 0, 2 if param in ('nv', 'nh') else 1), high) if param in COUNTS else limits
    requested = unit * factor
    value, count, copies = requested, 1, 1
    if not _in_range(value, domain):
        if second is None:
            raise ValueError(path + ': ' + actual + ' outside the declared range and no second parameter is mapped')
        # A resistor multiplier is parallel. A length-limited series array needs real series copies
        # when the chosen count, as a device parameter, would move the resistance in the wrong direction.
        opposite = slot == 'res' and ((param in SERIES) != (second in SERIES))
        series_copies = module == 'tail_array' and slot == 'res' and param in SERIES and opposite
        split = _split(requested, param, domain, second, base, bounds(inst, binding, second, second_name),
                       divide=not opposite or series_copies, copies=series_copies)
        if split is None:
            raise ValueError(path + ': no exact split for ' + actual + ' within the declared range using ' + second_name)
        value, count = split
        if series_copies:
            copies = count
        else:
            _write(inst, device, second, base * count)
    if not _valid_count(param, value):
        raise ValueError(path + ': ' + actual + ' requires a positive ' +
                         ('even integer' if param in ('nv', 'nh') else 'integer'))
    _write(inst, device, param, value)
    record = {'module': module, 'slot': slot, 'bit': bit, 'param': actual, 'value': inst['parameters'].get(param, value),
              'requested': requested, 'limits_known': any(limit is not None for limit in limits)}
    if second:
        record['second'] = {'param': second_name, 'value': base * count if copies == 1 else count,
                            'active': count > 1}
        if copies > 1:
            record['second']['series_copies'] = count
    inst.setdefault('provenance', {})['array_sizing'] = record
    return copies


def sizing(inst):
    return inst.get('provenance', {}).get('array_sizing')


def instances(graph):
    """Yield source array devices, including ones using the saved construction defaults."""
    for cell in graph['subcircuits']:
        match = re.fullmatch(r'CT_R3(?:U|B(\d+))_(\w+)', cell['name'])
        if match:
            number, reg = match.groups()
            module = module_for(reg)
            for inst in cell['instances']:
                slot = modules.slot_for(module, inst['role'])
                if slot is not None:
                    yield cell, inst, sizing(inst) or {'module': module, 'slot': slot, 'bit': int(number or 0)}
        elif cell.get('kind') == 'tail_resistor_bank':
            for inst in cell['instances']:
                slot = modules.slot_for('tail_array', inst['role'])
                if slot is not None:
                    bit = int(re.search(r'\d+', inst['name'])[0])
                    yield cell, inst, sizing(inst) or {'module': 'tail_array', 'slot': slot, 'bit': bit}


def automatic_setting(inst, binding, module, slot, candidates, second):
    choices = device_options(inst, binding, slot, module)
    for param in candidates:
        if param in choices:
            name, value = choices[param]
            if not _in_range(value, bounds(inst, binding, param, name)):
                return Setting(param, value, second)
    return None


def apply(graph, binding, overrides, sw_unit):
    """Replace the automatic scaling for explicit slots, after the capacitor master is selected."""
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
                if slot is None:
                    continue
                setting = slots.get(slot, Setting())
                if slot in slots:
                    applied.add((module, slot))
                choices = device_options(inst, binding, slot, module)
                if setting.second and setting.second not in choices:
                    raise ValueError('array_scaling.%s.%s: %s is not a mapped second sizing parameter' %
                                     (module, slot, setting.second))
                if setting.param:
                    factor = 2 ** bit
                    inverse = slot == 'res' and setting.param in SERIES
                    factor = 1 / factor if inverse else factor
                else:
                    candidates = automatic_parameters(slot, graph['bank_style'][register]['style'])
                    setting = automatic_setting(inst, binding, module, slot, candidates, setting.second)
                    if setting is None:
                        continue
                    factor = 1
                set_unit(inst, binding, module, slot, setting, factor, name, bit,
                         switch_max=sw_unit['nf_max'] if sw_unit and slot == 'switch' else None)
                vals = inst['parameters']
                if sw_unit and slot == 'switch' and not inst.get('ideal') and setting.param != 'nf':
                    split_switch(vals, sw_unit['nf_max'])
                device = binding.get('roles', {}).get(inst.get('binding_role') or inst['role'], {})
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
    missing = {(module, slot) for module, slots in overrides.items() for slot in slots} - applied
    if missing:
        raise ValueError('No array device for ' + ', '.join('.'.join(key) for key in sorted(missing)))


def automatic_parameters(slot, style):
    """Geometry carrying Auto sizing, ordered by what the construction changes."""
    if style == 'replicate':
        return ('m', 'r', 'c', 'nf', 'nfin', 'w', 'l', 'segments', 'parallel', 'nh', 'nv')
    if slot.startswith('switch'):
        return ('nf', 'nfin', 'w', 'm')
    if slot == 'res':
        return ('w', 'l', 'm', 'r', 'segments', 'parallel')
    if style == 'replicate_mcap':
        return ('m', 'c', 'l', 'w')
    return ('nh', 'nv', 'nf', 'l', 'w', 'c', 'm')
