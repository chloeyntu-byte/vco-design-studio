"""Form-equivalent CDF readback for native exports and scratch value probes."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import json
import math
import re

from . import pdk, pdkparams
from .common import format_number

_VALUE_NAMES = {
    'cap': ('c', 'cap', 'capacitance', 'cval', 'totalcapacitance', 'totalcap', 'ctotal', 'tc'),
    'res': ('res', 'r', 'resistance', 'rval', 'totalr', 'totalresistance', 'rtot', 'segr'),
}
_GEOMETRY_NAMES = ('l', 'w', 'lt', 'wt', 'lr', 'wr', 'segl', 'segw', 'length', 'width',
                   'nf', 'nr', 'nh', 'nv', 'sp', 'spacing', 'segments', 'nseg', 'parallel')
_GEOMETRY_KEYS = {'l', 'w', 'nf', 'nr', 'nh', 'nv', 'sp', 'segments', 'parallel'}


def helpers():
    return (pdk.ROOT / 'native/cdf.il').read_text()


def actual_name(device, key):
    return device.get('parameter_map', {}).get(key, key if key in pdkparams.cdf_parameters(device) else None)


def _alias(text):
    return re.sub(r'[^a-z0-9]', '', str(text).lower())


def _value_kind(role):
    return 'capacitance' if role == 'cap' else 'resistance'


def value_fields(role, fields):
    """Prefer a device's primary R/C field over aggregate and segment fields."""
    aliases = _VALUE_NAMES[role]
    kind = _value_kind(role)
    ranked = []
    for name, entry in fields.items():
        prompt = _alias(entry.get('prompt'))
        raw_units = str(entry.get('units') or '').strip()
        units = _alias(raw_units)
        value_units = (bool(re.fullmatch(r'(?:[munpfaµμ]?F|[a-z]*farads?)', raw_units, re.I))
                       if role == 'cap' else units.endswith(('ohm', 'ohms')) or raw_units.endswith('Ω'))
        if prompt.startswith(('unit' + kind, 'sheet' + kind)) or kind + 'coefficient' in prompt:
            continue
        alias = _alias(name)
        if alias in aliases or kind in prompt or kind in units or value_units:
            ranked.append((aliases.index(alias) if alias in aliases else len(aliases), name))
    return [name for _, name in sorted(ranked)]


def geometry_fields(device, fields=None):
    if fields is None:
        fields = pdkparams.cdf_parameters(device)
    mapped = {actual for key, actual in device.get('parameter_map', {}).items() if key in _GEOMETRY_KEYS}
    declared = (device.get('cdf_value') or {}).get('geometry', ())
    geometry = [name for name in declared if not fields or name in fields]
    for name, meta in fields.items():
        alias, prompt = _alias(name), _alias(meta.get('prompt'))
        if name in mapped or alias in _GEOMETRY_NAMES:
            geometry.append(name)
        elif (not alias.startswith(('sum', 'eff', 'ckt', 'delta')) and alias not in ('dl', 'dw')
              and (_alias(meta.get('units')).startswith('length') or prompt.startswith(
                  ('fingerlength', 'fingerwidth', 'numberoffingers', 'numberofsegments', 'segmentlength',
                   'segmentwidth')))):
            geometry.append(name)
    return list(dict.fromkeys(geometry))


def write_sequence(role, parameters, cell, instance, *, fallback=''):
    """Write actual CDF names, invoke callbacks, then read the instance properties."""
    pairs = 'list(' + ' '.join('list(%s %s)' % (pdk.sq(name), pdk.sq(value))
                               for name, value in parameters.items()) + ')'
    body = ''.join('dbReplaceProp(i %s "string" %s)\n' % (pdk.sq(name), pdk.sq(value))
                   for name, value in parameters.items())
    body += 'fprintf(cdfOut "INSTANCE\\t%%s\\t%%s\\t%%s\\n" %s %s %s)\n' % (
        pdk.sq(cell), pdk.sq(instance), pdk.sq(role))
    body += 'cdfPairs=%s\n' % pairs
    body += ('cdfRan=errset(vcoCdfInvoke(i mapcar(\'car cdfPairs) cdfOut) t)\n'
             'unless(cdfRan fprintf(cdfOut "ERROR\\tCDF invocation\\n"))\n')
    if fallback:
        body += 'when(cdfRan && !car(cdfRan)\n' + fallback + ')\n'
    return body + 'vcoCdfRead(i cdfOut cdfPairs %s)\n' % ('t' if role in _VALUE_NAMES else 'nil')


def _scalar(raw):
    try:
        return json.loads(raw)
    except ValueError:
        return None if raw == 'nil' else raw


def read_rows(path):
    rows = {}
    for line in Path(path).read_text().splitlines():
        tag, *values = line.split('\t')
        if tag == 'INSTANCE':
            cell, name, role = values
            row = rows[cell, name] = {'role': role, 'parameters': {}, 'fields': {}, 'callback_errors': []}
        elif tag == 'PARAM':
            name, requested, actual = values
            row['parameters'][name] = {'requested': _scalar(requested), 'actual': _scalar(actual)}
        elif tag == 'FIELD':
            name, prompt, units, actual, stored, default = values
            row['fields'][name] = {'prompt': _scalar(prompt), 'units': _scalar(units),
                                   'value': _scalar(actual), 'stored': stored == 't', 'default': _scalar(default)}
        elif tag == 'ERROR':
            row['callback_errors'].append(values[0])
    return rows


def equal(actual, requested):
    if actual is None:
        return actual == requested
    a, b = pdkparams._number(actual), pdkparams._number(requested)
    return str(actual) == str(requested) or (
        a is not None and b is not None and math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-30))


def _si(role, entry):
    if role == 'cap':
        from .ideal_passive import capacitance_f as parse
    else:
        from .tailres import _resistance_ohm as parse
    return parse(entry['value'], entry['units'])


def _result(row, name):
    field = row['fields'][name]
    return {'field': name, 'value': field['value'], 'si': _si(row['role'], field),
            'stored': field['stored']}


def _master(device):
    master = {key: device[key] for key in ('library', 'cell', 'view') if key in device}
    path = device.get('provenance', {}).get('metadata', {}).get('library_path')
    if path:
        master['library_path'] = path
    return master


def receipt(path, devices):
    instances, warnings = [], []
    for (cell, name), row in read_rows(path).items():
        device, source, canonical = devices[cell, name]
        fields = row.pop('fields')
        row.update(cell=cell, instance=name, source=source, master=_master(device))
        if row['role'] in _VALUE_NAMES:
            candidates = value_fields(row['role'], fields)
            resolved = (device.get('cdf_value') or {}).get('field')
            if resolved in fields and (device.get('cdf_value') or {}).get('status') == 'verified':
                field = resolved
                candidates = list(dict.fromkeys([resolved, *candidates]))
            else:
                # Prefer a materialized result over the default for legacy bindings.
                field = next((key for key in candidates if fields[key]['stored']), next(iter(candidates), None))
            row['value'] = _result(dict(row, fields=fields), field) if field else None
            row['derived_values'] = {key: fields[key]['value'] for key in candidates
                                     if _si(row['role'], fields[key]) is not None}
        for key, pair in row['parameters'].items():
            if key in canonical:
                pair['canonical'] = canonical[key]
            pair['changed'] = not equal(pair['actual'], pair['requested'])
            if pair['changed']:
                warnings.append('PDK limit: %s/%s %s %s → %s' %
                                (cell, name, key, pair['requested'], pair['actual']))
        warnings.extend('PDK callback: %s/%s %s failed' % (cell, name, error)
                        for error in row['callback_errors'])
        instances.append(row)
    if {(row['cell'], row['instance']) for row in instances} != devices.keys():
        raise RuntimeError('Native CDF readback does not cover every written PDK instance')
    return instances, warnings


@dataclass(frozen=True)
class Request:
    role: str
    library: str
    cell: str
    view: str
    parameters: tuple


def model_write(device):
    # A binding can select a model variant other than the CDF default.
    info = pdkparams.cdf_parameters(device).get('model')
    model = device.get('model')
    return {'model': model} if isinstance(info, dict) and model and model != info.get('default') else {}


def request(role, device, parameters):
    """Build the same parameter names and values as a native instance write."""
    if role not in (*_VALUE_NAMES, 'nmos', 'pmos') or not all(device.get(key) for key in ('library', 'cell')):
        return None
    writes = {}
    for key, value in pdkparams.netlist_values(device, parameters).items():
        name = actual_name(device, key)
        if name is None:
            return None
        writes[name] = str(value)
    writes.update(model_write(device))
    return Request(role, device['library'], device['cell'], device.get('view', 'symbol'), tuple(sorted(writes.items())))


def requests_for_graph(graph, binding):
    """Find each distinct R/C sizing used by the graphical preview."""
    for cell in [graph, *graph['subcircuits']]:
        for inst in cell['instances']:
            if inst.get('ideal') or inst['role'] not in _VALUE_NAMES:
                continue
            device = binding['roles'].get(inst.get('binding_role') or inst['role'], {})
            req = request(inst['role'], device, inst['parameters'])
            if req is not None:
                yield req, device


def _variation(base, fields, names):
    for name in names:
        raw = base.get(name, fields.get(name, {}).get('default'))
        value = pdkparams._number(raw)
        if value is not None and value > 0:
            for factor in (2, 0.5):
                yield dict(base, **{name: format_number(value * factor)})


def _verified(row, variants, device):
    if row['callback_errors']:
        return None
    role, fields = row['role'], row['fields']
    geometry = geometry_fields(device, fields)
    candidates = value_fields(role, fields)
    configured = (device.get('cdf_value') or {}).get('field')
    if configured in fields:
        candidates = list(dict.fromkeys([configured, *candidates]))
    for name in candidates:
        value = _si(role, fields[name])
        if value is None:
            continue
        for changed, key in variants:
            after = changed['fields'].get(name)
            if changed['callback_errors'] or after is None:
                continue
            # Directly sized passives can use a scalar value as their only sizing input.
            if key not in geometry and (geometry or key != name or name not in row['parameters']):
                continue
            original_size = fields.get(key, {}).get('value')
            changed_size = changed['fields'].get(key, {}).get('value')
            if changed_size is None or equal(original_size, changed_size):
                continue
            after_value = _si(role, after)
            if after_value is not None and not equal(value, after_value):
                return dict(_result(row, name), geometry=geometry, verified_by=key,
                            parameters=row['parameters'])
    return None


def workspace(binding):
    from .pdkreg import workspace_of
    return binding.get('cds_lib') or workspace_of(binding)


def probe_many(binding, cases, *, profile=None, runtime=None, cancel_event=None, lock='site', sizing=None):
    """Batch distinct cases in one private scratch library, plus sizing perturbations."""
    cases = dict(cases)
    if not cases:
        return {}
    profile = pdk.load_profile(profile, fallback=binding.get('profile'))
    mapping = workspace(binding)
    if not mapping:
        raise ValueError('PDK value probe requires a workspace')
    if runtime:
        profile['runtime_root'] = str(runtime)
    folder = pdk._folder(profile, 'cdf-value')
    out = folder / 'values.tsv'
    lib = 'VCOCDF_' + folder.name.rsplit('_', 1)[-1]
    body = helpers() + (
        'unless(ddCreateLib(%s %s) error("Cannot create scratch CDF library"))\n'
        'cv=dbOpenCellViewByType(%s "probe" "schematic" "schematic" "w")\n'
        'unless(cv error("Cannot open scratch CDF schematic"))\n'
        'cdfOut=outfile(%s)\n') % (pdk.sq(lib), pdk.sq(folder / 'oa'), pdk.sq(lib), pdk.sq(out))
    names = {}
    for index, (req, device) in enumerate(cases.items()):
        params = dict(req.parameters)
        fields = pdkparams.cdf_parameters(device)
        test_fields = sorted((sizing or {}).get(req, ()))
        if req.role in _VALUE_NAMES:
            # Old bindings may lack live metadata. Use requested inputs to test for a responsive value.
            geometry, values = geometry_fields(device, fields), value_fields(req.role, fields)
            passive_fields = geometry or [key for key in params if not fields or key in values]
            test_fields = list(dict.fromkeys([*passive_fields, *test_fields]))
        variations = [(str(index), None, params)]
        for variant in _variation(params, fields, test_fields):
            key = next((name for name, value in variant.items() if params.get(name) != value), None)
            if key:
                variations.append(('%d_%d' % (index, len(variations)), key, variant))
        names[req] = variations
        for label, _, values in variations:
            body += ('i=dbCreateParamInstByMasterName(cv %s %s %s %s list(0 0) "R0" 1 nil)\n'
                     'unless(i error("Cannot instantiate CDF probe master"))\n'
                     % (pdk.sq(req.library), pdk.sq(req.cell), pdk.sq(req.view), pdk.sq('I' + label)))
            body += write_sequence(req.role, values, 'probe', label)
    body += 'close(cdfOut)\ndbClose(cv)\n'
    pdk.run_skill(mapping, body, folder, profile, cancel_event=cancel_event,
                  lock=pdk.site_lock() if lock == 'site' else lock)
    rows = read_rows(out)
    results = {}
    for req, pairs in names.items():
        row = rows['probe', pairs[0][0]]
        variants = [(rows['probe', label], key) for label, key, _ in pairs[1:]]
        result = _verified(row, variants, cases[req]) if req.role in _VALUE_NAMES else None
        if req in (sizing or {}):
            result = dict(result or {}, parameters=row['parameters'], callback_errors=row['callback_errors'],
                          limits=observed_limits(row, variants, sizing[req]))
        results[req] = result
    return results


def observed_limits(row, variants, names):
    """A clipped value is a boundary when an outward perturbation reaches the same plateau."""
    limits = {}
    if row['callback_errors']:
        return limits
    for alternative, name in variants:
        if name not in names or alternative['callback_errors']:
            continue
        pair = row['parameters'].get(name, {})
        other = alternative['parameters'].get(name, {})
        actual, requested, outward = (pdkparams._number(value) for value in
                                      (pair.get('actual'), pair.get('requested'), other.get('requested')))
        if None in (actual, requested, outward) or actual <= 0 or equal(actual, requested):
            continue
        if not equal(actual, other.get('actual')):
            continue
        if outward > requested > actual:
            limits[name] = {'max': actual}
        elif outward < requested < actual:
            limits[name] = {'min': actual}
    return limits


def array_requests(graph, binding):
    """Scratch requests for the actual native parameters of every array device."""
    from .array_scaling import device_options, instances
    for _, inst, info in instances(graph):
        if inst.get('ideal'):
            continue
        device = binding['roles'].get(inst.get('binding_role') or inst['role'], {})
        req = request(inst['role'], device, inst['parameters'])
        if req is not None:
            names = {name for name, _ in device_options(inst, binding, info['slot'], info['module']).values()}
            yield req, device, names


def array_cases(graph, binding):
    cases, sizing = {}, {}
    for req, device, names in array_requests(graph, binding):
        cases[req] = device
        sizing.setdefault(req, set()).update(names)
    return cases, sizing


def merge_limits(binding, results):
    """Store bounds by master and actual CDF field, including module-specific device choices."""
    from copy import deepcopy
    learned = deepcopy(binding.get('cdf_limits', {}))
    for req, result in results.items():
        for name, bounds in (result or {}).get('limits', {}).items():
            key = '/'.join((req.library, req.cell, req.view))
            current = learned.setdefault(key, {}).setdefault(name, {})
            if 'min' in bounds:
                current['min'] = max(current.get('min', bounds['min']), bounds['min'])
            if 'max' in bounds:
                current['max'] = min(current.get('max', bounds['max']), bounds['max'])
    return learned


def preflight_arrays(graph, project, *, mapping, profile, runtime, cancel_event):
    """Resolve observed limits in scratch OA before writing the real export."""
    from .generator import make_graph
    for _ in range(4):
        binding = project['binding']
        cases, sizing = array_cases(graph, binding)
        if not cases:
            return graph, project
        results = probe_many(dict(binding, cds_lib=str(mapping)), cases, sizing=sizing, profile=profile,
                             runtime=runtime, cancel_event=cancel_event)
        limits = merge_limits(binding, results)
        if limits != binding.get('cdf_limits', {}):
            graph, project = make_graph(dict(project, binding=dict(binding, cdf_limits=limits)))
            continue
        for req in cases:
            row = results[req]
            if row['callback_errors']:
                raise ValueError('%s/%s: array CDF callback failed: %s' %
                                 (req.library, req.cell, ', '.join(row['callback_errors'])))
            for key, pair in row['parameters'].items():
                if not equal(pair['requested'], pair['actual']):
                    raise ValueError('%s/%s: array CDF changed %s from %s to %s. No legal split was found.' %
                                     (req.library, req.cell, key, pair['requested'], pair['actual']))
        return graph, project
    raise ValueError('Array CDF limits did not converge')


def resolve_fields(binding, entries, profile, lock, cancel_event):
    """Attach a responsive value field and observed geometry to resolved R/C roles."""
    pending = []
    for role, device in entries:
        fields = pdkparams.cdf_parameters(device)
        geometry = geometry_fields(device)
        device['cdf_value'] = {'geometry': geometry, 'status': 'unverified'}
        req = request(role, device, {})
        if req and not geometry:
            # A direct pass-through value device has no geometry to vary.
            candidates = value_fields(role, fields)
            if candidates and fields[candidates[0]].get('default') is not None:
                req = Request(req.role, req.library, req.cell, req.view,
                              (*req.parameters, (candidates[0], str(fields[candidates[0]]['default']))))
        if req:
            pending.append((req, device))
    try:
        results = probe_many(binding, pending, profile=profile, lock=lock, cancel_event=cancel_event)
    except (OSError, RuntimeError, ValueError) as error:
        if cancel_event is not None and cancel_event.is_set():
            raise
        for _, device in pending:
            device['cdf_value']['message'] = str(error).splitlines()[0]
        return
    for req, device in pending:
        result = results.get(req)
        if result:
            device['cdf_value'] = {key: result[key] for key in ('field', 'geometry', 'verified_by')}
            device['cdf_value']['status'] = 'verified'


def value_for(inst, device, results):
    """Value and field for one realized instance, with circuit multiplicity."""
    if not results or inst.get('ideal'):
        return None, None
    req = request(inst['role'], device, inst['parameters'])
    result = results.get(req)
    if not result or 'si' not in result:
        return None, None
    field, value = result['field'], result['si']
    parameters = result['parameters']
    actual = pdkparams.cdf_parameters(device).get(field, {})
    aggregate = _alias(field).startswith('total') or _alias(field) in ('tc', 'rtot', 'ctotal')
    label = _alias(actual.get('prompt'))
    # Most primary fields are per instance; explicit aggregate fields already include the instance multiplier.
    # Some primary field prompts refer to series segments as a total without applying the multiplier.
    if not aggregate:
        m = parameters.get(actual_name(device, 'm'), {}).get('actual')
        multiplier = pdkparams._number(m) or inst['parameters'].get('m', 1)
        value = value * multiplier if req.role == 'cap' else value / multiplier
    if req.role == 'res' and (_alias(field) == 'segr' or label.startswith('segmentresistance')):
        value *= inst['parameters'].get('segments', 1) / inst['parameters'].get('parallel', 1)
    return value, field


class ProbeCache:
    """Window-local cache keyed by workspace, binding and native sizing."""

    def __init__(self):
        self.identity = None
        self.values = {}

    def activate(self, binding, profile):
        identity = json.dumps([binding, profile], sort_keys=True)
        if identity != self.identity:
            self.identity = identity
            self.values.clear()
        return identity


def adoptable(rows):
    """Return only finite changed sizing values with a reversible source mapping."""
    overrides = {}
    for row in rows:
        if row['callback_errors']:
            continue
        fields = {}
        for name, pair in row['parameters'].items():
            actual = pdkparams._number(pair['actual'])
            canonical = pair.get('canonical')
            if (pair['changed'] and canonical is not None and actual is not None
                    and pdkparams._number(pair['requested']) is not None):
                fields[canonical] = {'cdf': name, 'requested': pair['requested'], 'actual': actual}
        if fields:
            overrides['/'.join(row['source'])] = {'master': row['master'], 'parameters': fields}
    return overrides


def apply_adopted(graph, binding, overrides):
    """Apply confirmed values after sizing and fabrication have produced the requested dimensions."""
    for cell in [graph, *graph['subcircuits']]:
        for inst in cell['instances']:
            record = overrides.get(cell['name'] + '/' + inst['name'])
            if not record or inst.get('ideal'):
                continue
            device = binding['roles'].get(inst.get('binding_role') or inst['role'], {})
            master = _master(device)
            if any(master.get(key) != value for key, value in record['master'].items()):
                continue
            params = inst['parameters']
            changes = {key: pair['actual'] for key, pair in record['parameters'].items()
                       if key in params and actual_name(device, key) == pair['cdf']
                       and equal(params[key], pair['requested'])}
            params.update(changes)
            if changes and inst['role'] == 'res':
                # A changed resistor explicitly adopts the new geometry in place of its old target.
                for key in ('r_ohm', 'resistance_target_ohm', 'sim_r_ohm'):
                    inst.pop(key, None)
