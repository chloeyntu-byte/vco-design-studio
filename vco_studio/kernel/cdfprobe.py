"""Form-equivalent CDF readback for native exports and scratch value probes."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import json
import math
import re

from . import pdk, pdkparams
from .common import format_number, si_text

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


def write_sequence(role, parameters, cell, instance, *, fallback='', guarded=()):
    """Write actual CDF names, invoke callbacks, then read the instance properties. ``guarded`` fields (a designer's
    fixed values) are left alone when the PDK computes them (vcoCdfLocked): the callbacks' value stays."""
    def text(value):
        return ('t' if value else 'nil') if isinstance(value, bool) else value
    pairs = 'list(' + ' '.join('list(%s %s)' % (pdk.sq(name), pdk.sq(text(value)))
                               for name, value in parameters.items()) + ')'
    # a boolean CDF field (device settings) is written as a boolean property, everything else as CDF text
    def write(name, value):
        line = ('dbReplaceProp(i %s "boolean" %s)' % (pdk.sq(name), text(value)) if isinstance(value, bool)
                else 'dbReplaceProp(i %s "string" %s)' % (pdk.sq(name), pdk.sq(value)))
        return ('unless(vcoCdfLocked(i %s) %s)\n' % (pdk.sq(name), line) if name in guarded else line + '\n')
    body = ''.join(write(name, value) for name, value in parameters.items())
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


# ------------------------------------------------------------------------------------------------ fins and width
def fin_candidates(binding):
    """{(library, cell, view): (nfin field, width field)} of the MOS masters with a fin count and a finger width whose
    relation has not been read yet (no ``fin`` rule and no ``fin_checked``)."""
    from .modules import base_role, entries
    out = {}
    for key, device in entries(binding):
        if base_role(key) not in ('nmos', 'pmos') or device.get('fin') or device.get('fin_checked'):
            continue
        if not device.get('library') or not device.get('cell') or not pdkparams.cdf_parameters(device):
            continue
        rec = pdkparams.recognize(base_role(key), device)
        if not rec['finfet']:
            continue
        maps = device.get('parameter_map') or {}
        fins = maps.get('nfin') or rec['params']['nfin']['cdf']
        width = maps.get('w') or (rec['params'].get('w') or {}).get('cdf')
        if width and width != fins:
            out[device['library'], device['cell'], device.get('view', 'symbol')] = fins, width
    return out


def _fin_script(master, fins, width, index):
    """Scratch instances that show how a master ties fins and finger width: the fins stepped from their default and to
    both ends of their range, then the width alone."""
    lib, cell, view = map(pdk.sq, master)
    f, w = pdk.sq(fins), pdk.sq(width)
    body = ('procedure(vcoFinTry(tag field value)\n let((i was)\n'
            '  i=dbCreateParamInstByMasterName(cv %s %s %s sprintf(nil "F%d_%%s" tag) list(0 0) "R0" 1 nil)\n'
            '  unless(i error("Cannot instantiate CDF probe master"))\n'
            '  when(field dbReplaceProp(i field "string" value) vcoCdfInvoke(i list(field) cdfOut))\n'
            '  fprintf(cdfOut "FIN\\t%d\\t%%s\\t%%L\\t%%L\\t%%L\\n" tag value vcoCdfValue(i %s) vcoCdfValue(i %s))\n'
            '  vcoCdfValue(i %s)))\n') % (lib, cell, view, index, index, f, w, w)
    body += ('finBase=errset(cdfParseFloatString(get(cdfGetBaseCellCDF(ddGetObj(%s %s)) %s)~>defValue))\n'
             'finBase=if(finBase && numberp(car(finBase)) then round(car(finBase)) else 2)\n'
             'vcoFinTry("base" nil nil)\n'
             'vcoFinTry("p1" %s sprintf(nil "%%d" finBase+1))\n'
             'finWide=vcoFinTry("p2" %s sprintf(nil "%%d" finBase+2))\n'
             'vcoFinTry("p3" %s sprintf(nil "%%d" finBase+3))\n'
             'vcoFinTry("low" %s "1")\nvcoFinTry("high" %s "100000")\n'
             'vcoFinTry("width" %s sprintf(nil "%%s" finWide))\n') % (lib, cell, f, f, f, f, f, f, w)
    return body


def fin_rule(rows, fins, width):
    """The ``fin`` rule a probe shows (``rows``: {tag: (fins, finger width)}), or None when the PDK does not compute the
    width from the fins alone: the width follows every fin step linearly, and a new width leaves the fins as they are."""
    base = rows.get('base') or (None, None)
    steps = [rows[tag] for tag in ('p1', 'p2', 'p3') if tag in rows]
    points = sorted({(round(n), w) for n, w in [base, *steps] if n and w})
    if len(points) < 3 or len({n for n, _ in points}) != len(points):
        return None
    (n0, w0), (n1, w1) = points[0], points[-1]
    slope = (w1 - w0) / (n1 - n0)
    if not slope > 0 or any(abs(w0 + slope * (n - n0) - w) > 1e-3 * slope for n, w in points):
        return None
    only_width = rows.get('width')
    if only_width and only_width[0] and base[0] and round(only_width[0]) != round(base[0]):
        return None                                     # the PDK turns a width into fins itself
    rule = {'parameter': fins, 'canonical': 'nfin', 'w_per_fin': float('%.6g' % slope),
            'w_offset': float('%.6g' % (w0 - slope * n0)), 'rounding': 'round', 'width': width,
            'source': 'CDF callback'}
    if abs(rule['w_offset']) < 1e-13:
        rule['w_offset'] = 0.0
    low, high = rows.get('low'), rows.get('high')
    if low and low[0]:
        rule['min'] = int(round(low[0]))
    if high and high[0] and high[0] < 1e5:
        rule['max'] = int(round(high[0]))
    return rule


def probe_fins(binding, masters, *, profile=None, runtime=None, cancel_event=None, lock='site'):
    """{master: fin rule or None} of :func:`fin_candidates`, read from the PDK callbacks in a scratch library."""
    if not masters:
        return {}
    profile = pdk.load_profile(profile, fallback=binding.get('profile'))
    mapping = workspace(binding)
    if not mapping:
        raise ValueError('The fin / width relation of the PDK needs a Virtuoso workspace (cds.lib)')
    if runtime:
        profile['runtime_root'] = str(runtime)
    folder = pdk._folder(profile, 'cdf-fins')
    out = folder / 'fins.tsv'
    lib = 'VCOFIN_' + folder.name.rsplit('_', 1)[-1]
    body = helpers() + (
        'procedure(vcoCdfValue(inst name) let((prop field) prop=dbFindProp(inst name) field=cdfGetInstCDF(inst)\n'
        ' field=field && get(field name) if(prop then prop~>value else field && field~>value)))\n'
        'unless(ddCreateLib(%s %s) error("Cannot create scratch CDF library"))\n'
        'cv=dbOpenCellViewByType(%s "probe" "schematic" "schematic" "w")\n'
        'unless(cv error("Cannot open scratch CDF schematic"))\n'
        'cdfOut=outfile(%s)\n') % (pdk.sq(lib), pdk.sq(folder / 'oa'), pdk.sq(lib), pdk.sq(out))
    order = list(masters)
    for index, master in enumerate(order):
        body += _fin_script(master, *masters[master], index)
    body += 'close(cdfOut)\ndbClose(cv)\n'
    pdk.run_skill(mapping, body, folder, profile, cancel_event=cancel_event,
                  lock=pdk.site_lock() if lock == 'site' else lock)
    rows = {}
    for line in out.read_text().splitlines():
        tag, *values = line.split('\t')
        if tag == 'FIN':
            index, step, _value, n, w = values
            rows.setdefault(int(index), {})[step] = pdkparams._number(_scalar(n)), pdkparams._number(_scalar(w))
    return {master: fin_rule(rows.get(index, {}), *masters[master]) for index, master in enumerate(order)}


def with_fins(binding, rules):
    """The binding with the probed fin rules on every device entry of their masters; a master without a rule is marked
    ``fin_checked`` so that it is read once."""
    from copy import deepcopy
    from .modules import base_role, entries
    if not rules:
        return binding
    out = deepcopy(binding)
    for key, device in entries(out):
        master = device.get('library'), device.get('cell'), device.get('view', 'symbol')
        if master not in rules or base_role(key) not in ('nmos', 'pmos') or device.get('fin'):
            continue
        rule = rules[master]
        if rule is None:
            device['fin_checked'] = True
            continue
        device['fin'] = dict(rule)
        device.setdefault('parameter_map', {})['nfin'] = rule['parameter']
        net = pdkparams.netlist_names(device).get(rule['parameter'])
        if net:
            device.setdefault('netlist_parameter_map', {})['nfin'] = net
    return out


def learn_fins(binding, **options):
    """``binding`` with the fin rules of its MOS masters read from the PDK (the same object when there is none to read)."""
    return with_fins(binding, probe_fins(binding, fin_candidates(binding), **options))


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
            name, prompt, units, actual, stored, default, *editable = values
            if editable and _scalar(editable[0]) == 'nil':
                row.setdefault('locked', []).append(name)        # never editable in the PDK's form
            row['fields'][name] = {'prompt': _scalar(prompt), 'units': _scalar(units),
                                   'value': _scalar(actual), 'stored': stored == 't', 'default': _scalar(default)}
        elif tag == 'ERROR':
            row['callback_errors'].append(values[0])
    return rows


_BOOLEAN = {'t': True, 'true': True, 'nil': False, 'false': False}


def equal(actual, requested):
    if actual is None:
        return actual == requested
    # a boolean CDF field reads back as TRUE / FALSE for a written t / nil
    a, b = str(actual).strip().lower(), str(requested).strip().lower()
    if a in _BOOLEAN and b in _BOOLEAN:
        return _BOOLEAN[a] == _BOOLEAN[b]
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


def receipt(path, devices, scaling=None, notes=None):
    """Readback rows of the written PDK instances and the warnings of what the CDF changed. With ``notes`` (a list)
    a changed parameter that is not a scaling parameter of its instance (``scaling``: {(cell, instance): {CDF
    names}}) is a note (the PDK sets it; INFO), the rest stay warnings."""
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
                fixed = notes is not None and key not in (scaling or {}).get((cell, name), ())
                (notes if fixed else warnings).append(
                    ('PDK value: %s/%s %s %s → %s (set by the PDK; used)' if fixed else 'PDK limit: %s/%s %s %s → %s')
                    % (cell, name, key, pair['requested'], pair['actual']))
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
    for key, value in pdkparams.native_values(device, parameters).items():
        name = actual_name(device, key)
        if name is None:
            return None
        writes[name] = si_text(value)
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


def _variation(base, fields, names, counts=()):
    """Perturbations of each sizing field: x2 and x0.5 (range plateaus); a count field (``counts``) with an integer
    value also +1 and -1 (the parity of the values the PDK takes)."""
    for name in names:
        raw = base.get(name, fields.get(name, {}).get('default'))
        value = pdkparams._number(raw)
        if value is not None and value > 0:
            for factor in (2, 0.5):
                yield dict(base, **{name: si_text(value * factor)})
            if name in counts and float(value).is_integer():
                for delta in (1, -1):
                    if value + delta >= 1:
                        yield dict(base, **{name: si_text(value + delta)})


def read_grid(path):
    """{library: manufacturing grid in metres} from the GRID lines of a probe (the technology's mfgGridResolution,
    user units of micrometres)."""
    out = {}
    for line in Path(path).read_text().splitlines():
        tag, *values = line.split('\t')
        if tag == 'GRID' and len(values) == 2:
            value = pdkparams._number(_scalar(values[1]))
            if value and value > 0:
                out[values[0]] = value * 1e-6
    return out


def _grid_skill(library):
    lib = pdk.sq(library)
    return ('when(car(errset(vcoTf=techGetTechFile(ddGetObj(%s)) nil)) && vcoTf\n'
            '  fprintf(cdfOut "GRID\\t%%s\\t%%L\\n" %s techGetMfgGridResolution(vcoTf)))\n' % (lib, lib))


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
    if sizing:
        for library in sorted({req.library for req in cases}):
            body += _grid_skill(library)
    for index, (req, device) in enumerate(cases.items()):
        params = dict(req.parameters)
        fields = pdkparams.cdf_parameters(device)
        test_fields = sorted((sizing or {}).get(req, ()))
        counts = _count_fields(device)
        if req.role in _VALUE_NAMES:
            # Old bindings may lack live metadata. Use requested inputs to test for a responsive value.
            geometry, values = geometry_fields(device, fields), value_fields(req.role, fields)
            passive_fields = geometry or [key for key in params if not fields or key in values]
            test_fields = list(dict.fromkeys([*passive_fields, *test_fields]))
        variations = [(str(index), None, params)]
        for variant in _variation(params, fields, test_fields, counts if sizing else ()):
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
    grids = read_grid(out) if sizing else {}
    results = {}
    for req, pairs in names.items():
        row = rows['probe', pairs[0][0]]
        variants = [(rows['probe', label], key) for label, key, _ in pairs[1:]]
        result = _verified(row, variants, cases[req]) if req.role in _VALUE_NAMES else None
        if req in (sizing or {}):
            result = dict(result or {}, parameters=row['parameters'], callback_errors=row['callback_errors'],
                          limits=observed_limits(row, variants, sizing[req]),
                          dependent=dependent_fields(row, variants),
                          derived=sorted(derived_fields(row, variants)),
                          accepted=accepted_values([row, *(r for r, _ in variants)]))
            if grids.get(req.library):
                result['mfg_grid'] = grids[req.library]
        results[req] = result
    return results


def _count_fields(device):
    """CDF names of a device's count parameters (fingers, multipliers, array counts)."""
    from .array_scaling import COUNTS
    return {actual for key, actual in (device.get('parameter_map') or {}).items() if key in COUNTS}


def dependent_fields(row, variants):
    """{field: [fields whose change moved it]}: a written field whose read value changes when only another field is
    perturbed is computed by a PDK callback (a total width from the fingers, a length tied to the width); it is not a
    sizing input and its clipped value is not a range limit."""
    out = {}
    if row['callback_errors']:
        return out
    for alternative, key in variants:
        if alternative['callback_errors']:
            continue
        for name, pair in row['parameters'].items():
            other = alternative['parameters'].get(name, {})
            if name == key or not equal(pair.get('requested'), other.get('requested')):
                continue
            if not equal(pair.get('actual'), other.get('actual')):
                out.setdefault(name, [])
                if key not in out[name]:
                    out[name].append(key)
    return out


def derived_fields(row, variants):
    """The dependent fields (dependent_fields) that move with every perturbation of some other field: a callback
    total (width from the fingers), not a one-sided tie (a length raised to a larger width). Only these lose their
    range limits."""
    moved = dependent_fields(row, variants)
    out = set()
    for name, movers in moved.items():
        for mover in movers:
            alts = [a for a, key in variants if key == mover and not a['callback_errors']]
            pair = row['parameters'].get(name, {})
            if alts and all(not equal(pair.get('actual'), a['parameters'].get(name, {}).get('actual'))
                            for a in alts if equal(pair.get('requested'), a['parameters'].get(name, {}).get('requested'))):
                out.add(name)
    return out


def accepted_values(rows):
    """{field: [values the CDF kept as written]} over probe rows."""
    out = {}
    for row in rows:
        if row['callback_errors']:
            continue
        for name, pair in row['parameters'].items():
            value = pdkparams._number(pair.get('requested'))
            if value is not None and equal(pair.get('actual'), pair.get('requested')):
                out.setdefault(name, []).append(value)
    return out


def observed_limits(row, variants, names):
    """A clipped value is a boundary when an outward perturbation reaches the same plateau, unless the field is
    computed from another one (dependent_fields) or the clipped value is just another written field's value (a
    coupling such as length >= width, not a bound). A count field that keeps every even neighbour and changes every
    odd one takes even values only (``step`` 2)."""
    limits = {}
    if row['callback_errors']:
        return limits
    dependent = derived_fields(row, variants)
    for alternative, name in variants:
        if name not in names or name in dependent or alternative['callback_errors']:
            continue
        pair = row['parameters'].get(name, {})
        other = alternative['parameters'].get(name, {})
        actual, requested, outward = (pdkparams._number(value) for value in
                                      (pair.get('actual'), pair.get('requested'), other.get('requested')))
        if None in (actual, requested, outward) or actual <= 0 or equal(actual, requested):
            continue
        if not equal(actual, other.get('actual')):
            continue
        if any(key != name and equal(pair.get('actual'), value.get('requested'))
               for key, value in row['parameters'].items()):
            continue
        if outward > requested > actual:
            limits[name] = {'max': actual}
        elif outward < requested < actual:
            limits[name] = {'min': actual}
    for name in names:
        if name in dependent:
            continue
        samples = [(r['parameters'].get(name, {}), r) for r in [row, *(a for a, key in variants if key == name)]]
        centre = pdkparams._number(row['parameters'].get(name, {}).get('requested'))
        parity = {}
        for pair, r in samples:
            value = pdkparams._number(pair.get('requested'))
            # the request and its +-1 neighbours (a x2 / x0.5 perturbation can meet a range limit instead)
            if r['callback_errors'] or value is None or centre is None or not float(value).is_integer() \
                    or abs(value - centre) > 1:
                continue
            parity.setdefault(int(value) % 2, []).append(equal(pair.get('actual'), pair.get('requested')))
        if parity.get(0) and parity.get(1) and all(parity[0]) and not any(parity[1]):
            limits.setdefault(name, {})['step'] = 2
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


def scaling_names(info, role, names, lengths=('l',)):
    """The CDF names (among ``names``) that scale an array bit: the first / second parameter of an explicit split
    (``array_scaling``); for a bank sized without one, every parameter but a MOS length; nothing outside the arrays.
    A changed scaling value is a warning; any other value the PDK sets is adopted silently (an INFO note)."""
    info = info or {}
    explicit = {info.get('param'), (info.get('second') or {}).get('param')} - {None}
    if explicit:
        return explicit
    if not info.get('slot'):
        return set()
    return set(names) - set(lengths) if role in ('nmos', 'pmos') else set(names)


def pdk_instances(graph):
    """(cell, inst, array info or {}) of every instance: the array devices with their bit / slot record first."""
    from .array_scaling import instances
    seen = set()
    for cell, inst, info in instances(graph):
        seen.add((cell['name'], inst['name']))
        yield cell, inst, info
    for cell in [graph, *graph.get('subcircuits', [])]:
        for inst in cell['instances']:
            if (cell['name'], inst['name']) not in seen:
                yield cell, inst, {}


def device_cases(graph, binding):
    """{request: device} of the PDK devices outside the arrays (gm core, bias, buffers): probed as written, so a value
    the PDK fixes (a MOS length) is adopted before the native build."""
    from .array_scaling import instances
    arrays = {(cell['name'], inst['name']) for cell, inst, _ in instances(graph)}
    cases = {}
    for cell, inst, _ in pdk_instances(graph):
        if ((cell['name'], inst['name']) in arrays or inst.get('ideal')
                or inst['role'] not in (*_VALUE_NAMES, 'nmos', 'pmos')):
            continue
        device = binding['roles'].get(inst.get('binding_role') or inst['role'], {})
        if device.get('library') in (None, 'analogLib', 'basic'):
            continue
        req = request(inst['role'], device, inst['parameters'])
        if req is not None:
            cases.setdefault(req, device)
    return cases


def array_cases(graph, binding):
    cases, sizing = {}, {}
    for req, device, names in array_requests(graph, binding):
        cases[req] = device
        sizing.setdefault(req, set()).update(names)
    return cases, sizing


def merge_limits(binding, results):
    """Store bounds by master and actual CDF field, including module-specific device choices. Only verified bounds
    are kept: a bound that another probe of the same master contradicts (a value the CDF kept outside it, or a
    minimum above the maximum) is dropped, as is any stored bound on a field found to be derived. The technology's
    manufacturing grid is stored as ``_grid``."""
    from copy import deepcopy
    learned = deepcopy(binding.get('cdf_limits', {}))
    accepted, dependent = {}, {}
    for req, result in results.items():
        key = '/'.join((req.library, req.cell, req.view))
        for name, values in (result or {}).get('accepted', {}).items():
            accepted.setdefault(key, {}).setdefault(name, []).extend(values)
        for name, movers in (result or {}).get('dependent', {}).items():
            if name in (result or {}).get('derived', ()):
                dependent.setdefault(key, set()).add(name)
            ties = learned.setdefault(key, {}).setdefault('_ties', {})
            ties[name] = sorted(set(ties.get(name, [])) | set(movers))
        if (result or {}).get('mfg_grid'):
            learned.setdefault(key, {})['_grid'] = {'mfg': result['mfg_grid']}
    for req, result in results.items():
        for name, bounds in (result or {}).get('limits', {}).items():
            key = '/'.join((req.library, req.cell, req.view))
            current = learned.setdefault(key, {}).setdefault(name, {})
            if 'min' in bounds:
                current['min'] = max(current.get('min', bounds['min']), bounds['min'])
            if 'max' in bounds:
                current['max'] = min(current.get('max', bounds['max']), bounds['max'])
            if 'step' in bounds:
                current['step'] = bounds['step']
    for key, fields in list(learned.items()):
        for name in list(fields):
            if name.startswith('_'):
                continue
            current = fields[name]
            seen = accepted.get(key, {}).get(name, ())
            if name in dependent.get(key, ()):
                current = {}
            if 'min' in current and any(v < current['min'] * (1 - 1e-9) for v in seen):
                current.pop('min')
            if 'max' in current and any(v > current['max'] * (1 + 1e-9) for v in seen):
                current.pop('max')
            if 'min' in current and 'max' in current and current['min'] > current['max'] * (1 + 1e-9):
                current.pop('min')
                current.pop('max')
            if current:
                fields[name] = current
            else:
                fields.pop(name)
        if not fields:
            learned.pop(key)
    return learned


def _canonical_of(device, inst, name):
    """The canonical instance parameter written to CDF field ``name`` (None when the field is not one)."""
    return next((key for key in inst['parameters'] if actual_name(device, key) == name), None)


def _weight_error(info, canonical, requested, actual):
    """Relative bit-weight error of a changed scaling value (a series resistor length weighs inversely)."""
    from .array_scaling import SERIES
    r, a = pdkparams._number(requested), pdkparams._number(actual)
    if not r or not a:
        return None
    return (r / a - 1) if info.get('slot') == 'res' and canonical in SERIES else (a / r - 1)


def pdk_adoptions(graph, binding, results, notes=None):
    """What the PDK changed in the probed array devices, per instance: (adoptions, warnings). Every changed value
    (beyond a grid snap) is adopted as the PDK's value - a parameter that is not a scaling parameter (a MOS length
    the PDK allows only at its own value) and a scaling value the split could not keep alike, the latter with its
    bit-weight error. A callback that fails on a MOS length outside the PDK's range adopts the CDF default length.
    Derived totals (fields the callback computes from others) are not inputs: they are only reported.

    Messages: a changed scaling value (first / second parameter of an array split) and a failing callback are
    warnings; a non-scaling parameter the PDK sets (and a derived total it reports) is adopted silently, its line
    goes to ``notes`` (a list; INFO in the Studio log) when given, else to the warnings (older callers)."""
    from .array_scaling import PARAMETERS
    adoptions, warnings = {}, []
    info_lines = warnings if notes is None else notes
    for cell, inst, info in pdk_instances(graph):
        if inst.get('ideal') or inst['role'] not in (*_VALUE_NAMES, 'nmos', 'pmos'):
            continue
        device = binding['roles'].get(inst.get('binding_role') or inst['role'], {})
        req = request(inst['role'], device, inst['parameters'])
        row = results.get(req) if req is not None else None
        if not row:
            continue
        path = cell['name'] + '/' + inst['name']
        label = '%s (%s/%s)' % (path, req.library, req.cell)
        # the parameters the split chose (first and second); every other field is fixed by the PDK when it changes
        scaling = scaling_names(info, inst['role'], row['parameters'], {actual_name(device, 'l')} - {None})
        explicit = {info.get('param'), (info.get('second') or {}).get('param')} - {None}
        sizing = set(PARAMETERS.get(info.get('slot'), ()))
        fields = {}
        if row['callback_errors']:
            warnings.append('%s: PDK callback failed (%s); the build continues with the values the CDF kept'
                            % (label, ', '.join(row['callback_errors'])))
            if inst['role'] in ('nmos', 'pmos'):
                name = actual_name(device, 'l')
                default = pdkparams._number((pdkparams.cdf_parameters(device).get(name) or {}).get('default'))
                current = pdkparams._number(inst['parameters'].get('l'))
                if name and default and current and not equal(default, current):
                    fields['l'] = {'cdf': name, 'requested': si_text(current), 'actual': default,
                                   'reason': 'callback failed; PDK default length'}
        derived = set(row.get('derived') or ())
        for name, pair in row['parameters'].items():
            if equal(pair['requested'], pair['actual']) or snapped(binding, device, name, pair):
                continue
            canonical = _canonical_of(device, inst, name)
            # without an explicit split only a sizing parameter of the slot scales a bit: a statistics or model switch
            # the PDK sets (mismatchflag, sigma, ...) is a non-scaling value, adopted silently
            is_scaling = name in scaling and (name in explicit or canonical in sizing)
            actual = pdkparams._number(pair['actual'])
            # an expression (a design variable) is never replaced by a number
            if (canonical is None or actual is None or name in derived or canonical in fields
                    or pdkparams._number(pair['requested']) is None
                    or pdkparams._number(inst['parameters'].get(canonical)) is None):
                (warnings if is_scaling else info_lines).append(
                    '%s: PDK changed %s from %s to %s (reported; not a sizing input)'
                    % (label, name, pair['requested'], pair['actual']))
                continue
            entry = {'cdf': name, 'requested': pair['requested'], 'actual': actual, 'scaling': is_scaling}
            if is_scaling:
                error = _weight_error(info, canonical, pair['requested'], actual)
                entry['reason'] = 'scaling value changed by the PDK' + (
                    '; bit weight error %+.3g %%' % (100 * error) if error is not None else '')
                if error is not None:
                    entry['weight_error_rel'] = error
            else:
                entry['reason'] = 'not a scaling parameter; the PDK value is used'
            fields[canonical] = entry
        if fields:
            adoptions[path] = {'master': _master(device), 'parameters': fields}
            for key, entry in fields.items():
                # a callback failure (its own warning above) or a scaling value: warning; a PDK-fixed value: note
                (info_lines if entry.get('scaling') is False else warnings).append(
                    '%s: PDK value %s=%s adopted (requested %s): %s'
                    % (label, entry['cdf'], si_text(entry['actual']), entry['requested'], entry['reason']))
    return adoptions, warnings


def _merge_adoptions(project, adoptions):
    """The project with the adopted PDK values added to cdf_parameter_overrides; None when nothing is new."""
    overrides = dict(project.get('cdf_parameter_overrides') or {})
    changed = False
    for path, record in adoptions.items():
        old = overrides.get(path) or {}
        params = dict(old.get('parameters') or {}) if old.get('master') == record['master'] else {}
        for key, entry in record['parameters'].items():
            previous = params.get(key)
            if previous and equal(previous['actual'], entry['actual']):
                continue
            if previous and equal(previous['actual'], entry['requested']):
                entry = dict(entry, requested=previous['requested'])
            params[key] = entry
            changed = True
        overrides[path] = {'master': record['master'], 'parameters': params}
    return dict(project, cdf_parameter_overrides=overrides) if changed else None


def preflight_arrays(graph, project, *, mapping, profile, runtime, cancel_event, warnings=None, notes=None):
    """Resolve observed limits of the array devices and probe the other PDK devices as written, in scratch OA before
    writing the real export. PDK callbacks never block: limits the
    probe learns re-run the split (the second parameter first, else the closest legal split with its bit-weight
    error), and every value the CDF still changes is adopted as the PDK's value (cdf_parameter_overrides of the
    returned project, so the Studio netlist matches the OA). ``warnings`` (a list) collects the changed scaling values
    and callback failures, ``notes`` (a list) the non-scaling values the PDK sets, adopted silently (without
    ``notes`` they join the warnings)."""
    from .generator import make_graph
    warn = [] if warnings is None else warnings
    info = warn if notes is None else notes
    last, last_info = [], []
    used = project['binding']
    if fin_candidates(used):
        # a FinFET master whose width the PDK computes from the fins: written as fins from here on
        learned = learn_fins(dict(used, cds_lib=str(mapping)), profile=profile, runtime=runtime,
                             cancel_event=cancel_event)
        graph, project = make_graph(dict(project, binding=dict(learned, **{k: used[k] for k in ('cds_lib',) if k in used})))
    for _ in range(6):
        binding = project['binding']
        cases, sizing = array_cases(graph, binding)
        others = device_cases(graph, binding)
        # the other devices are read back as written (no perturbations): an empty sizing set returns their rows
        sizing = {**{req: set() for req in others}, **sizing}
        cases = {**others, **cases}
        if not cases:
            return graph, project
        results = probe_many(dict(binding, cds_lib=str(mapping)), cases, sizing=sizing, profile=profile,
                             runtime=runtime, cancel_event=cancel_event)
        limits = merge_limits(binding, results)
        if limits != binding.get('cdf_limits', {}):
            graph, project = make_graph(dict(project, binding=dict(binding, cdf_limits=limits)))
            continue
        last_info = []
        adoptions, last = pdk_adoptions(graph, binding, results, notes=last_info)
        merged = _merge_adoptions(project, adoptions) if adoptions else None
        if merged is None:
            break
        warn.extend(x for x in last if x not in warn)
        info.extend(x for x in last_info if x not in info)
        graph, project = make_graph(merged)
    else:
        warn.append('Array CDF preflight did not converge; the build continues with the last PDK values')
    warn.extend(x for x in last if x not in warn)
    info.extend(x for x in last_info if x not in info)
    return graph, project


def snapped(binding, device, name, pair):
    """Did the CDF only snap a length to the manufacturing grid? Within half a grid step of the request (the grid
    the probe read; 2.5 nm and 0.1 % when it is unknown). Counts and other fields never count as snapped."""
    from .array_scaling import LENGTHS
    canonical = next((key for key, actual in (device.get('parameter_map') or {}).items() if actual == name), name)
    if canonical not in LENGTHS:
        return False
    a, r = pdkparams._number(pair.get('actual')), pdkparams._number(pair.get('requested'))
    if a is None or r is None or r <= 0:
        return False
    master = '/'.join((device.get('library', ''), device.get('cell', ''), device.get('view', 'symbol')))
    grid = ((binding.get('cdf_limits') or {}).get(master, {}).get('_grid') or {}).get('mfg')
    if grid:
        return abs(a - r) <= grid / 2 * (1 + 1e-6)
    return abs(a - r) <= 2.5e-9 and abs(a - r) <= 1e-3 * r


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


ROUNDING = 1e-5         # a CDF callback prints its result with six digits


def adoptable(rows):
    """Return only finite changed sizing values with a reversible source mapping. Each value records ``scaling``:
    True for the first / second parameter of an array split (its row's ``array_sizing``), False for a parameter the
    PDK sets (adopted without asking). A callback that only writes the same value with fewer digits changes nothing."""
    overrides = {}
    for row in rows:
        if row['callback_errors']:
            continue
        scaling = scaling_names(row.get('array_sizing'), row.get('role'), row['parameters'],
                                {n for n, pair in row['parameters'].items() if pair.get('canonical') == 'l'})
        fields = {}
        for name, pair in row['parameters'].items():
            actual = pdkparams._number(pair['actual'])
            canonical, wanted = pair.get('canonical'), pdkparams._number(pair['requested'])
            if (pair['changed'] and canonical is not None and actual is not None and wanted is not None
                    and not math.isclose(actual, wanted, rel_tol=ROUNDING)):
                fields[canonical] = {'cdf': name, 'requested': pair['requested'], 'actual': actual,
                                     'scaling': name in scaling}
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
            if changes:
                inst.setdefault('provenance', {})['pdk_adopted'] = [
                    {'parameter': key, 'cdf': record['parameters'][key]['cdf'],
                     'requested': record['parameters'][key]['requested'], 'actual': si_text(value),
                     **({'reason': record['parameters'][key]['reason']} if record['parameters'][key].get('reason')
                        else {}),
                     **({'scaling': record['parameters'][key]['scaling']} if 'scaling' in record['parameters'][key]
                        else {})}
                    for key, value in changes.items()]
            if changes and inst['role'] == 'res':
                # A changed resistor explicitly adopts the new geometry in place of its old target.
                for key in ('r_ohm', 'resistance_target_ohm', 'sim_r_ohm'):
                    inst.pop(key, None)
