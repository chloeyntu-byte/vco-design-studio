"""Explicit unit sizing for the devices in a tuning bank."""

from dataclasses import dataclass
from fractions import Fraction
import math
import re

from . import fabrication, pdkparams, resistors
from . import modules
from .common import evaluate_expression

SLOTS = ('switch', 'switch_p', 'cap', 'res')
MODULES = ('array', 'aux_array', 'tail_array')
TAIL_PARAMETERS = {'switch': ('nf', 'm', 'nfin', 'w', 'l'), 'switch_p': ('nf', 'm', 'nfin', 'w', 'l'),
                   'res': ('r', 'w', 'l', 'm', 'segments', 'parallel', 'mf')}
SERIES = {'r', 'l', 'segments'}
COUNTS = {'m', 'nf', 'nv', 'nh', 'nfin', 'segments', 'parallel', 'mf', 'nx', 'ny'}
PARAMETERS = {
    'switch': ('m', 'nf', 'nfin', 'w', 'l'),
    'switch_p': ('m', 'nf', 'nfin', 'w', 'l'),
    'cap': ('m', 'nx', 'ny', 'nf', 'nh', 'nv', 'l', 'w', 'c', 's'),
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


DIRECTIONS = ('up', 'down')


def automatic_direction(slot, param, chain=False):
    """Which way a first parameter goes as the bit weight grows. A bit with twice the weight has twice the capacitance
    and half the bias resistance, so a resistor's length-like parameters go down and every other one goes up. In a
    series resistor chain (``chain``) the bit weight is the resistance itself: up."""
    return 'down' if slot == 'res' and param in SERIES and not chain else 'up'


def bit_factor(weight, slot, setting, chain=False):
    """Factor of the bit-zero value for a bit of ``weight``."""
    direction = setting.direction or automatic_direction(slot, setting.param, chain)
    return 1 / weight if direction == 'down' else weight


@dataclass(frozen=True)
class Setting:
    param: str | None = None
    value: float | None = None
    second: str | None = None
    direction: str | None = None            # 'up' | 'down' as the bit weight grows; None = automatic_direction()
    second_value: float | None = None       # bit-zero value of the second parameter; None = the generated one

    def record(self):
        result = {'param': self.param, 'value': self.value} if self.param else {}
        if self.param and self.direction:
            result['direction'] = self.direction
        if self.second:
            result['second'] = {'param': self.second}
            if self.second_value is not None:
                result['second']['value'] = self.second_value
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
            if not isinstance(setting, dict) or set(setting) - {'direction'} not in (
                    {'param', 'value'}, {'param', 'value', 'second'}, {'second'}):
                raise ValueError(path + ' requires param and value, second, or both')
            direction = setting.get('direction')
            if 'direction' in setting and ('param' not in setting or direction not in DIRECTIONS):
                raise ValueError(path + '.direction must be up or down, with a param')
            param, value = setting.get('param'), None
            if 'param' in setting:
                if not isinstance(param, str) or not param:
                    raise ValueError(path + '.param requires a parameter name')
                value = positive(setting['value'], path + '.value')
            second = setting.get('second')
            if 'second' in setting and (not isinstance(second, dict) or set(second) - {'value'} != {'param'}
                                        or not isinstance(second['param'], str) or second['param'] not in COUNTS or second['param'] == param):
                raise ValueError(path + '.second requires a different count parameter')
            base = None
            if second and 'value' in second:
                base = positive(second['value'], path + '.second.value')
                if not _valid_count(second['param'], base):
                    raise ValueError('%s.second.value: %s requires a positive %s' % (
                        path, second['param'], 'even integer' if second['param'] in ('nv', 'nh') else 'integer'))
            result.setdefault(module, {})[slot] = Setting(param, value, second and second['param'], direction, base)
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
        if canonical == 'w' and fin.get('width'):
            continue                    # computed by the PDK from the fins: not a sizing input
        key = fin_key if canonical == 'nfin' and fin else canonical
        actual = native.get(key) or (fin.get('parameter') if canonical == 'nfin' and fin else None)
        copy_count = series_copies and module == 'tail_array' and slot == 'res' and key in ('m', 'mf', 'parallel')
        if not actual or (key not in net and not pdkparams.netlisted(device, key) and not inst.get('ideal')
                          and not copy_count):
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
    return {key: choices[key] for key in ('m', 'nx', 'ny', 'segments', 'parallel', 'mf', 'nf', 'nfin', 'nh', 'nv')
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
        raise ValueError('Inconsistent array limits for %s (%s %s, canonical %s): minimum %s above maximum %s; '
                         'check the Device parameter mapping row (a callback-derived total mapped as a sizing input '
                         'reads back contradictory limits)' % (actual, device.get('cell', inst['role']),
                                                                inst.get('binding_role') or inst['role'], param,
                                                                _fmt(low), '-' if high is None else _fmt(high)))
    return low, high


LENGTHS = {'l', 'w', 's'}
# no PDK draws below one nanometre: a split unit that is not a whole number of nanometres is never on a grid
NANOMETRE = 1e-9


def _observed(inst, binding, actual):
    device = binding.get('roles', {}).get(inst.get('binding_role') or inst['role'], {})
    return binding.get('cdf_limits', {}).get(master_key(device), {}), device


def length_grid(inst, binding, param, actual):
    """Manufacturing grid of a length parameter: the binding's fabrication grid of the role, else the technology
    grid the CDF probe read (cdf_limits[master]['_grid']), else None."""
    if param not in LENGTHS:
        return None
    observed, _ = _observed(inst, binding, actual)
    rule = (((binding.get('fabrication') or {}).get('grid') or {}).get(inst.get('binding_role') or inst['role'])
            or {}).get(param) or {}
    grid = rule.get('grid') if isinstance(rule, dict) else None
    grid = grid or (observed.get('_grid') or {}).get('mfg')
    return float(grid) if grid else None


def count_step(inst, binding, param, actual):
    """Step of a count parameter: 2 for MOM finger counts and for a count the CDF probe found to take even values
    only (cdf_limits[master][field]['step']), else 1."""
    if param not in COUNTS:
        return 1
    if param in ('nv', 'nh'):
        return 2
    observed, _ = _observed(inst, binding, actual)
    return int((observed.get(actual) or {}).get('step') or 1)


def on_grid(value, grid=None):
    n = value / (grid or NANOMETRE)
    return abs(n - round(n)) <= 1e-6 * max(1.0, abs(n))


def _in_range(value, limits):
    low, high = limits
    return (low is None or value >= low * (1 - 1e-9)) and (high is None or value <= high * (1 + 1e-9))


def _valid_count(param, value, step=None):
    if param not in COUNTS:
        return True
    step = step or (2 if param in ('nv', 'nh') else 1)
    count = round(value)
    return count > 0 and count % step == 0 and math.isclose(value, count, rel_tol=1e-12, abs_tol=1e-12)


def _split(target, param, limits, second, base, second_limits, divide, copies, *, step=None, second_step=None,
           grid=None):
    """Choose the smallest integral multiplier that preserves the target and both count grids. A length unit lands
    on the manufacturing grid (``grid``; whole nanometres when it is unknown) when some multiplier allows it: the
    smallest such multiplier wins over a smaller one whose unit is off the grid."""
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
        if not _valid_count(param, target, step):
            return None
        count = round(target) // (step or (2 if param in ('nv', 'nh') else 1))
        divisors = {part for k in range(1, math.isqrt(count) + 1) if count % k == 0 for part in (k, count // k)}
        factors = [k for k in sorted(divisors) if first <= k <= last + 1e-9]
    else:
        # Unit counts are integral. Only a possible half-integer inverse target or even grid needs extra candidates.
        if param in COUNTS and not divide:
            # The inverse array weight is a power of two. Reduce the fractional part before choosing the multiple.
            unit = step or (2 if param in ('nv', 'nh') else 1)
            stride = (Fraction(target).limit_denominator(2**24) / unit).denominator
        else:
            stride = 1
        start = (first + stride - 1) // stride * stride
        # lengths: look further for a multiplier whose unit lands on the grid (an exact bit on a legal geometry)
        span = 64 * stride if param in LENGTHS else stride
        end = min(last, start + span)
        factors = range(start, math.floor(end + 1e-9) + 1, stride)
    fallback = None
    for count in factors:
        value = target / count if divide else target * count
        if (_valid_count(param, value, step) and _in_range(value, limits)
                and (copies or (_valid_count(second, base * count, second_step)
                                and _in_range(base * count, second_limits)))):
            if param not in LENGTHS or on_grid(value, grid):
                return value, count
            fallback = fallback or (value, count)
    return fallback


def _legal_near(value, param, domain, step=None, grid=None):
    """Legal values next to ``value``: clamped into ``domain``; a count on its step (floor and ceiling); a length on
    its manufacturing grid (floor and ceiling)."""
    low, high = domain
    v = value
    if high is not None:
        v = min(v, high)
    if low is not None:
        v = max(v, low)
    if param in COUNTS:
        unit = step or (2 if param in ('nv', 'nh') else 1)
        out = []
        for k in (math.floor(v / unit + 1e-9), math.ceil(v / unit - 1e-9)):
            n = k * unit
            if n >= unit and _in_range(n, domain):
                out.append(n)
        if not out and high is not None and high >= unit:
            out.append(math.floor(high / unit + 1e-9) * unit)
        return list(dict.fromkeys(out))
    if param in LENGTHS and grid:
        out = [g for g in (math.floor(v / grid + 1e-9) * grid, math.ceil(v / grid - 1e-9) * grid)
               if g > 0 and _in_range(g, domain)]
        return list(dict.fromkeys(out)) or ([v] if v > 0 else [])
    return [v] if v > 0 else []


def _closest(requested, param, domain, second, base, second_limits, divide, copies, *, step=None, second_step=None,
             grid=None):
    """(value, count, relative weight error) of the legal split nearest the request when no exact one exists: the
    smallest error over the second parameter's legal multipliers (count 1 only without a second parameter), the
    smaller multiplier on a tie. None when no legal value exists at all."""
    best = None
    counts = range(1, 4097) if second is not None else (1,)
    for count in counts:
        if second is not None and not copies and count > 1:
            m = (base or 1) * count
            if not _valid_count(second, m, second_step) or not _in_range(m, second_limits):
                continue
        ideal = requested / count if divide else requested * count
        for value in _legal_near(ideal, param, domain, step, grid):
            effective = value * count if divide else value / count
            error = effective / requested - 1
            key = (round(abs(error), 12), count)
            if best is None or key < best[0]:
                best = (key, value, count, error)
        if best is not None and best[0][0] == 0:
            break
    return None if best is None else (best[1], best[2], best[3])


def _write(inst, device, param, value):
    fin = device.get('fin') if param == 'nfin' else None
    if fin:
        inst['parameters']['w'] = pdkparams.fin_width(fin, round(value))
        inst['parameters'].pop(fin.get('canonical', 'nfin'), None)
    else:
        inst['parameters'][param] = round(value) if param in COUNTS else value


def set_second_base(inst, binding, module, slot, setting):
    """Write the explicit bit-zero value of the second parameter (a count of the device itself)."""
    if setting.second_value is None:
        return
    if setting.second not in device_options(inst, binding, slot, module):
        raise ValueError('array_scaling.%s.%s: %s is not a mapped second sizing parameter' % (module, slot, setting.second))
    device = binding.get('roles', {}).get(inst.get('binding_role') or inst['role'], {})
    _write(inst, device, setting.second, setting.second_value)


def set_unit(inst, binding, module, slot, setting, factor, cell, bit=0, *, switch_max=None, chain=False):
    """Apply sizing to one device. Return the number of series devices for a tail resistor of a series array
    (``chain``); every other device stays one device."""
    param, unit = setting.param, setting.value
    choices = device_options(inst, binding, slot, module)
    path = 'array_scaling.' + module + '.' + slot + ' (' + cell + '/' + inst['name'] + ')'
    if param not in choices:
        raise ValueError('%s: %s is not a mapped sizing parameter' % (path, param))
    actual = choices[param][0]
    secondary = device_options(inst, binding, slot, module, series_copies=chain and param in SERIES)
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
    step = count_step(inst, binding, param, actual)
    if not _valid_count(param, unit):
        requirement = 'an even integer' if param in ('nv', 'nh') else 'an integer'
        raise ValueError(path + ': bit-zero ' + actual + ' requires ' + requirement)
    domain = (max(low or 0, step if param in COUNTS else 1), high) if param in COUNTS else limits
    requested = unit * factor
    value, count, copies, traded = requested, 1, 1, None
    warning, weight_error = None, None
    if not _in_range(value, domain) or not _valid_count(param, value, step):
        second_name_ = second_options.get(second, (None,))[0] if second else None
        if second is None:
            near = _closest(requested, param, domain, None, None, (None, None), divide=True, copies=False,
                            step=step, grid=length_grid(inst, binding, param, actual))
            if near is None:
                raise ValueError('%s: bit %d %s=%s %s and no second parameter is mapped' % (
                    path, bit, actual, _fmt(value), _breaks(value, domain, step)))
            weight_error = near[2]
            warning = ('%s: bit %d %s=%s %s and no second parameter is mapped; closest legal %s=%s, bit weight '
                       'error %+.3g %%' % (path, bit, actual, _fmt(value), _breaks(value, domain, step), actual,
                                          _fmt(near[0]), 100 * weight_error))
            value = near[0]
        else:
            # A resistor multiplier is parallel. A length-limited series array needs real series copies
            # when the chosen count, as a device parameter, would move the resistance in the wrong direction.
            opposite = slot == 'res' and ((param in SERIES) != (second in SERIES))
            series_copies = chain and slot == 'res' and param in SERIES and opposite
            second_limits = bounds(inst, binding, second, second_name)
            split = _split(requested, param, domain, second, base, second_limits,
                           divide=not opposite or series_copies, copies=series_copies, step=step,
                           second_step=count_step(inst, binding, second, second_name),
                           grid=length_grid(inst, binding, param, actual))
            if slot.startswith('switch') and param == 'nf' and not series_copies:
                # a MOS switch keeps its total width: fingers on the PDK's finger step, the finger width absorbs the
                # rest. Used when no exact split exists, or when it needs a larger multiplier than the trade.
                trade = _trade_width(inst, binding, device, requested, domain, step, second, base, second_limits)
                if trade and (split is None or step > 1 and trade['count'] < split[1]):
                    traded, split = trade, (trade['nf'], trade['count'])
            if split is None:
                # PDK limits never block: the closest legal split, with its bit-weight error recorded and warned
                near = _closest(requested, param, domain, second, base, second_limits,
                                divide=not opposite or series_copies, copies=series_copies, step=step,
                                second_step=count_step(inst, binding, second, second_name),
                                grid=length_grid(inst, binding, param, actual))
                if near is None:
                    raise ValueError('%s: bit %d %s=%s %s and no legal value using %s (%s)' % (
                        path, bit, actual, _fmt(requested), _breaks(requested, domain, step), second_name_,
                        _limit_text(second_limits)))
                value, count, weight_error = near
                warning = ('%s: bit %d %s=%s %s and no exact split using %s (%s); closest legal split %s=%s x %s=%s, '
                           'bit weight error %+.3g %%' % (path, bit, actual, _fmt(requested),
                                                         _breaks(requested, domain, step), second_name_,
                                                         _limit_text(second_limits), actual, _fmt(value), second_name_,
                                                         _fmt(count), 100 * weight_error))
                split = value, count
            value, count = split
            if series_copies:
                copies = count
            else:
                _write(inst, device, second, base * count)
            if traded:
                inst['parameters']['w'] = traded['w']
    if not _valid_count(param, value, step):
        raise ValueError(path + ': ' + actual + ' requires a positive ' +
                         ('even integer' if param in ('nv', 'nh') or step == 2 else 'integer'))
    _write(inst, device, param, value)
    record = {'module': module, 'slot': slot, 'bit': bit, 'param': actual, 'value': inst['parameters'].get(param, value),
              'requested': requested, 'limits_known': any(limit is not None for limit in limits)}
    if traded:
        record['width_traded'] = {'w': traded['w'], 'total_w': traded['total_w']}
    if second:
        record['second'] = {'param': second_name, 'value': base * count if copies == 1 else count,
                            'active': count > 1}
        if copies > 1:
            record['second']['series_copies'] = count
    if warning:
        record['warning'] = warning
        record['weight_error_rel'] = weight_error
    inst.setdefault('provenance', {})['array_sizing'] = record
    return copies


def _fmt(value):
    return '%.6g' % value


def _limit_text(limits):
    low, high = limits
    return 'known range %s..%s' % ('-' if low is None else _fmt(low), '-' if high is None else _fmt(high))


def _breaks(value, limits, step=1):
    low, high = limits
    if high is not None and value > high * (1 + 1e-9):
        return 'is above the PDK maximum %s' % _fmt(high)
    if low is not None and value < low * (1 - 1e-9):
        return 'is below the PDK minimum %s' % _fmt(low)
    if step and step > 1:
        return 'is not a multiple of %d' % step
    return 'is not a legal value'


def _trade_width(inst, binding, device, requested, domain, step, second, base, second_limits):
    """Fingers x multiplier for a MOS whose finger count has no exact legal split: the smallest multiplier, then
    the finger count on the PDK step closest to the request, with the finger width carrying the exact total width
    (snapped to the length grid; the total moves by less than one grid step per finger)."""
    p = inst['parameters']
    if 'w' not in p or second is None:
        return None
    total = float(p['w']) * requested * float(base or 1)
    wl = bounds(inst, binding, 'w', (device.get('parameter_map') or {}).get('w', 'w'))
    grid = length_grid(inst, binding, 'w', (device.get('parameter_map') or {}).get('w', 'w')) or NANOMETRE
    low, high = domain
    low2, high2 = second_limits
    for count in range(1, 4097):
        m = (base or 1) * count
        if (low2 and m < low2) or (high2 and m > high2) or not _valid_count(second, m):
            continue
        best = None
        hi = int(high) if high else int(math.ceil(requested)) + step
        for nf in range(max(step, int(low or 1)), hi + 1):
            if nf % step:
                continue
            w = round(total / (nf * m) / grid) * grid
            if w <= 0 or not _in_range(w, wl):
                continue
            key = (abs(nf * count - requested), nf)
            if best is None or key < best[0]:
                best = (key, nf, w)
        if best:
            _, nf, w = best
            return {'nf': nf, 'count': count, 'w': w, 'total_w': w * nf * m}
    return None


def order_plates(inst, binding):
    """A plate capacitor whose CDF raises its length to its width (the probe found the length tied to the width,
    cdf_limits[master]['_ties']) gets the larger plate side as its length: the same area and perimeter, so the same
    capacitance, and the CDF keeps both values."""
    p = inst['parameters']
    if inst.get('ideal') or not {'l', 'w'} <= set(p):
        return
    observed, device = _observed(inst, binding, None)
    pm = device.get('parameter_map') or {}
    ties = observed.get('_ties') or {}
    if pm.get('w') in ties.get(pm.get('l'), ()) and p['w'] > p['l']:
        p['l'], p['w'] = p['w'], p['l']
        record = sizing(inst)
        if record:
            record['plates_swapped'] = True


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
            if not _in_range(value, bounds(inst, binding, param, name)) or \
                    not _valid_count(param, value, count_step(inst, binding, param, name)):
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
                    set_second_base(inst, binding, module, slot, setting)
                choices = device_options(inst, binding, slot, module)
                if setting.second and setting.second not in choices:
                    raise ValueError('array_scaling.%s.%s: %s is not a mapped second sizing parameter' %
                                     (module, slot, setting.second))
                if setting.param:
                    factor = bit_factor(2 ** bit, slot, setting)
                else:
                    candidates = automatic_parameters(slot, graph['bank_style'][register]['style'])
                    setting = automatic_setting(inst, binding, module, slot, candidates, setting.second)
                    if setting is None:
                        continue
                    factor = 1
                set_unit(inst, binding, module, slot, setting, factor, name, bit,
                         switch_max=sw_unit['nf_max'] if sw_unit and slot == 'switch' else None)
                vals = inst['parameters']
                if slot == 'cap':
                    order_plates(inst, binding)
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
