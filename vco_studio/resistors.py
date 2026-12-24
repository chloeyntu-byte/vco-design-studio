"""Resolve nominal resistor values against the bound PDK, then audit the built graph."""
import math

TOLERANCE = 0.05
FIT_ACCURACY = 0.001


def sheet_resistance(l, w, model):
    return (float(model['sheet_ohm']) * (l - float(model.get('dl_m', 0))) /
            (w - float(model.get('dw_m', 0))) + 2 * float(model.get('end_ohm_m', 0)) / w)


def value(parameters, role):
    if 'r' in parameters and 'l' not in parameters:
        multiplier = float(parameters.get('m', 1))
        return float(parameters['r']) / multiplier if multiplier > 0 else None
    model = role.get('resistance_model')
    if model and {'l', 'w'} <= parameters.keys():
        width, length = parameters['w'], parameters['l']
        multiplier = parameters.get('m', 1) * parameters.get('mf', 1)
        if width > max(0, model.get('dw_m', 0)) and length > model.get('dl_m', 0) and multiplier > 0:
            return sheet_resistance(length, width, model) / multiplier
    return None


def domain(binding, role):
    limits = role.get('limits') or binding.get('limits', {}).get('res', {})
    model = role.get('resistance_model') or {}
    return limits, role.get('squares') or model.get('squares')


def geometry_errors(parameters, binding, role):
    if not {'l', 'w'} <= parameters.keys():
        return []
    limits, squares = domain(binding, role)
    errors = []
    for key in ('l', 'w'):
        number = parameters[key]
        low, high = limits.get(key, (None, None))
        if (not math.isfinite(number) or number <= 0 or
                (low is not None and number < low * (1 - 1e-10)) or
                (high is not None and number > high * (1 + 1e-10))):
            errors.append('%s outside resistor model domain (%s)' % (key, number))
    if not errors and squares:
        ratio = parameters['l'] / parameters['w']
        if not squares[0] * (1 - 1e-10) <= ratio <= squares[1] * (1 + 1e-10):
            errors.append('L/W %.6g outside resistor model domain %s' % (ratio, squares))
    for key in ('m', 'mf'):
        number = parameters.get(key, 1)
        if not math.isfinite(number) or number < 1 or number != int(number):
            errors.append('%s must be a positive integer' % key)
    return errors


def target(inst):
    # sim_r_ohm superseded r_ohm on older graphs and is still read on import.
    simulation_only = inst.get('sim_r_ohm')
    if simulation_only is not None:
        return simulation_only
    parameters = inst.get('parameters', {})
    if 'r' in parameters and 'l' in parameters:
        return parameters['r']
    return inst.get('r_ohm')


def fit(target_ohm, binding, role, path):
    """Minimize total grid area within 0.1%, or minimize error within the 5% acceptance limit."""
    model = role.get('resistance_model') or {}
    limits, squares = domain(binding, role)
    grid = model.get('grid_m')
    if not (grid and squares and all(limits.get(key) and all(limits[key]) for key in ('l', 'w'))):
        raise ValueError('%s: %.6g ohm requires a bound resistor model, L/W limits, squares and grid'
                         % (path, target_ohm))
    lmin, lmax = limits['l']
    wmin, wmax = limits['w']
    # The binding's resistance model may state a salicide-block extension across the width per side and a minimum
    # block area (rpo_width_extension_m, rpo_min_area_m2).
    rpo_min_area = model.get('rpo_min_area_m2', 0)
    rpo_extension = model.get('rpo_width_extension_m', 0)
    ranges = []
    for index in range(math.ceil(wmin / grid - 1e-9), math.floor(wmax / grid + 1e-9) + 1):
        w = index * grid
        min_length = max(lmin, squares[0] * w, rpo_min_area / (w + rpo_extension))
        lo = math.ceil(min_length / grid - 1e-9)
        hi = math.floor(min(lmax, squares[1] * w) / grid + 1e-9)
        if lo <= hi:
            ranges.append((w, lo, hi))
    if not ranges:
        raise ValueError('%s: PDK declares no legal resistor geometry' % path)
    min_r = min(sheet_resistance(lo * grid, w, model) for w, lo, _ in ranges)
    max_r = max(sheet_resistance(hi * grid, w, model) for w, _, hi in ranges)
    first = max(1, math.ceil(min_r / (target_ohm * (1 + TOLERANCE))))
    mapping = role.get('netlist_parameter_map', role.get('parameter_map', {}))
    # Match the generator's existing upper bound for parallel bank segments.
    last = min(4096 if 'm' in mapping else 1, math.floor(max_r / (target_ohm * (1 - TOLERANCE))))
    sheet = model['sheet_ohm']
    dl, dw, end = (model.get(k, 0) for k in ('dl_m', 'dw_m', 'end_ohm_m'))
    # Resistance is linear in length at fixed width. Test the shortest grid
    # length in the accuracy band and the closest grid length as a fallback.
    widths = [(w, lo, hi, (w - dw) / sheet, dl - 2 * end / w * (w - dw) / sheet)
              for w, lo, hi in ranges]
    min_area = min(w * lo * grid for w, lo, _ in ranges)
    accurate = fallback = None
    for count in range(first, last + 1):
        if accurate and count * min_area > accurate[0]:
            break
        target = target_ohm * count
        for w, lo, hi, slope, offset in widths:
            if accurate and count * w * lo * grid > accurate[0]:
                continue
            first_accurate = max(lo, math.ceil((offset + target * (1 - FIT_ACCURACY) * slope) / grid))
            nearest = min(hi, max(lo, round((offset + target * slope) / grid)))
            for index in set((first_accurate, nearest)):
                if index > hi:
                    continue
                l = index * grid
                error = abs(sheet_resistance(l, w, model) / target - 1)
                area = count * l * w
                if error <= FIT_ACCURACY:
                    candidate = (area, error, count, l, w)
                    if accurate is None or candidate < accurate:
                        accurate = candidate
                elif not accurate and error <= TOLERANCE:
                    candidate = (error, area, count, l, w)
                    if fallback is None or candidate < fallback:
                        fallback = candidate
    if accurate or fallback:
        _, _, count, l, w = accurate or fallback
        return {'l': l, 'w': w, 'm': float(count)}
    raise ValueError('%s: %.6g ohm is outside the legal PDK resistor implementation range '
                     '(single segment %.6g to %.6g ohm; up to %d parallel segments)'
                     % (path, target_ohm, min_r, max_r, 4096 if 'm' in mapping else 1))


def resolve_values(graph, binding):
    for sub in [graph, *graph.get('subcircuits', ())]:
        for inst in sub['instances']:
            if inst['role'] != 'res' or inst.get('ideal'):
                continue
            path = sub['name'] + '/' + inst['name']
            role = binding.get('roles', {}).get(inst.get('binding_role', 'res'), {})
            parameters = inst['parameters']
            nominal = target(inst)
            if nominal is None:
                # Keep one shared parallel count for native Spectre, CDL and the drawn rows.
                mf = parameters.get('mf', 1)
                if mf != 1 and role.get('resistance_model'):
                    if not math.isfinite(mf) or mf < 1 or mf != int(mf):
                        raise ValueError('%s: mf must be a positive integer' % path)
                    parameters['m'] = parameters.get('m', 1) * mf
                    parameters['mf'] = 1
                continue
            nominal = float(nominal)
            if not math.isfinite(nominal) or nominal <= 0:
                raise ValueError('%s: resistance target must be positive and finite' % path)
            mapping = role.get('netlist_parameter_map', role.get('parameter_map', {}))
            if 'r' not in mapping and not role.get('resistance_model') and inst.get('r_ohm') is not None \
                    and not (binding.get('fabrication') or {}) and role.get('model') == inst.get('source_model'):
                # A stored netlist-only binding (no resistance model, no fabrication rules) cannot size the PDK
                # resistor. Its records netlisted a template resistor stated by value as an ideal resistor: regenerate
                # them that way instead of refusing. Bindings with fabrication rules or another resistor model still require the model.
                for key in ('r_ohm', 'note', 'target_model', 'sim_r_ohm'):
                    inst.pop(key, None)
                inst.update(source_model='resistor', ideal=True, parameters={'r': nominal})
                continue
            if 'r' in mapping:
                for key in ('l', 'w', 'm', 'mf'):
                    parameters.pop(key, None)
                parameters['r'] = nominal
            else:
                parameters.pop('r', None)
                parameters.update(fit(nominal, binding, role, path))
                if 'mf' in parameters:
                    parameters['mf'] = 1
            inst.pop('sim_r_ohm', None)
            inst['r_ohm'] = nominal


def record_geometry_targets(graph, binding):
    """Capture geometric targets before the fabrication grid changes the dimensions."""
    for sub in [graph, *graph.get('subcircuits', ())]:
        for inst in sub['instances']:
            if inst['role'] != 'res' or inst.get('ideal') or target(inst) is not None:
                continue
            role = binding.get('roles', {}).get(inst.get('binding_role', 'res'), {})
            nominal = value(inst['parameters'], role)
            if nominal is not None:
                inst['resistance_target_ohm'] = nominal


def audit(graph, binding):
    rows = []
    for sub in [graph, *graph.get('subcircuits', ())]:
        for inst in sub['instances']:
            if inst['role'] != 'res':
                continue
            parameters = inst['parameters']
            role = binding.get('roles', {}).get(inst.get('binding_role', 'res'), {})
            actual = value(parameters, role)
            nominal = inst.get('resistance_target_ohm', target(inst))
            if nominal is None:
                nominal = actual
            errors = [] if inst.get('ideal') else geometry_errors(parameters, binding, role)
            error = abs(actual / nominal - 1) if actual is not None and nominal else None
            if error is None and nominal is not None:
                errors.append('no characterized resistor model for %.6g ohm target' % nominal)
            elif error is not None and (not math.isfinite(error) or error > TOLERANCE):
                errors.append('resistance %.6g ohm differs from graph %.6g ohm by %.2f%%'
                              % (actual, nominal, 100 * error))
            rows.append({'path': sub['name'] + '/' + inst['name'], 'ideal': bool(inst.get('ideal')),
                         'model': 'resistor' if inst.get('ideal') else role.get('model'),
                         'parameters': dict(parameters), 'target_ohm': nominal, 'implemented_ohm': actual,
                         'relative_error': error, 'errors': errors})
    return rows


def require_faithful_export(graph, binding):
    """Refuse historical graph snapshots whose explicit resistor values differ from their geometry."""
    for row in audit(graph, binding):
        if not row['ideal'] and row['errors']:
            raise ValueError('%s: %s. Regenerate the design before native or CDL export.'
                             % (row['path'], '; '.join(row['errors'])))


def r_ohm(inst, binding):
    """Bias resistance in ohm: ideal resistor r, else the binding's resistor model (sheet, end resistance, dW)."""
    p = inst.get('parameters', {})
    if 'r' in p:
        return float(p['r'])
    rm = ((binding or {}).get('roles', {}).get('res', {}) or {}).get('resistance_model') or {}
    if 'l' in p and 'w' in p and rm.get('sheet_ohm'):
        return sheet_resistance(float(p['l']), float(p['w']), rm)
    return None
