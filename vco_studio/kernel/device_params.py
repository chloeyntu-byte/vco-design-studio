"""Fixed CDF parameters per circuit module and device (project key ``device_parameters``).

The Design tab's device settings dialog stores, for one device of one module, every CDF parameter the designer set::

    "device_parameters": {"array": {"cap": {"lay": "7", "mimflag": "3"}},
                          "gm": {"nmos": {"lr": "120n"}}}

Modules and slots are those of ``modules.MODULES`` that the Design tab shows: ``gm`` (``nmos``, ``pmos``), ``array``
and ``aux_array`` (``switch``, ``switch_p``, ``cap``, ``res``) and ``tail_array`` (``switch``, ``switch_p``, ``res``).
Keys are actual CDF parameter names of the bound master; values are the CDF text (``"120n"``, an expression), a
number, or a boolean for a boolean CDF field.

The generator applies them (``apply``) after the array construction and explicit sizing (``array_scaling``) and the
tail array, to every realized instance of that module / slot, so every bit of a binary-scaled array gets the same
value. The parameters the scaling changes per bit (the first and second sizing parameters, or whatever differs
between bits) belong to the scaling and are never overwritten; a fixed value for one of them is reported in the
instance provenance. A name the binding maps to a canonical parameter replaces that canonical value; any other CDF
name is kept in the instance's ``cdf_fixed`` and written as is by the native export and, when the CDF's simulation
info lists it, by the Studio netlist. A project without the key is unchanged (same graph and hashes).
"""

from . import modules
from . import pdkparams

MODULE_SLOTS = {
    'gm': ('nmos', 'pmos'),
    'array': ('switch', 'switch_p', 'cap', 'res'),
    'aux_array': ('switch', 'switch_p', 'cap', 'res'),
    'tail_array': ('switch', 'switch_p', 'res'),
}
SCALED = ('array', 'aux_array', 'tail_array')
KEY = 'device_parameters'


def settings(project):
    """{module: {slot: {cdf name: value}}} of a project (validated; empty modules and slots dropped)."""
    raw = (project or {}).get(KEY) or {}
    if not isinstance(raw, dict):
        raise ValueError(KEY + ' must map a module to its device slots')
    out = {}
    for module, slots in raw.items():
        if module not in MODULE_SLOTS:
            raise ValueError('%s: unknown module %r (one of %s)' % (KEY, module, ', '.join(MODULE_SLOTS)))
        if not isinstance(slots, dict):
            raise ValueError('%s.%s must map device slots to CDF parameters' % (KEY, module))
        for slot, values in slots.items():
            path = '%s.%s.%s' % (KEY, module, slot)
            if slot not in MODULE_SLOTS[module]:
                raise ValueError('%s: unknown slot (one of %s)' % (path, ', '.join(MODULE_SLOTS[module])))
            if not isinstance(values, dict):
                raise ValueError(path + ' must map CDF parameter names to values')
            clean = {}
            for name, value in values.items():
                if not isinstance(name, str) or not name.strip():
                    raise ValueError(path + ': a CDF parameter name must be a non-empty string')
                if not isinstance(value, (str, int, float, bool)) or (isinstance(value, str) and not value.strip()):
                    raise ValueError('%s.%s: value must be a CDF text, a number or a boolean' % (path, name))
                clean[name] = value.strip() if isinstance(value, str) else value
            if clean:
                out.setdefault(module, {})[slot] = clean
    return out


def store(project, module, slot, values):
    """Set (or with empty ``values`` remove) the fixed parameters of one device in ``project`` (in place)."""
    if module not in MODULE_SLOTS or slot not in MODULE_SLOTS[module]:
        raise ValueError('No device slot %s.%s' % (module, slot))
    root = dict(project.get(KEY) or {})
    slots = dict(root.get(module) or {})
    if values:
        slots[slot] = dict(values)
    else:
        slots.pop(slot, None)
    if slots:
        root[module] = slots
    else:
        root.pop(module, None)
    if root:
        project[KEY] = root
    else:
        project.pop(KEY, None)
    settings(project)
    return project


def module_of(cell, inst, top):
    """Module of a realized device (the tail resistor cells by kind, else modules.module_of)."""
    if cell.get('kind') == 'tail_resistor_bank':
        return 'tail_array'
    return modules.module_of(cell['name'], inst, top)


def members(graph):
    """{(module, slot): [(cell, inst)]} of every non-ideal device of the Design tab's modules."""
    out = {}
    for cell in [graph, *graph.get('subcircuits', [])]:
        top = cell is graph
        for inst in cell.get('instances', []):
            if inst.get('ideal') or inst.get('role') not in modules.DEVICE_ROLES:
                continue
            module = module_of(cell, inst, top)
            slot = modules.slot_for(module, inst['role']) if module in MODULE_SLOTS else None
            if slot is not None:
                out.setdefault((module, slot), []).append((cell, inst))
    return out


def device_of(inst, binding):
    return ((binding or {}).get('roles') or {}).get(inst.get('binding_role') or inst['role'], {})


def canonical_of(device, name, parameters=()):
    """Canonical key the binding maps CDF ``name`` to (one the instance carries first), or None."""
    keys = [key for key, actual in (device.get('parameter_map') or {}).items() if actual == name]
    return next((key for key in keys if key in parameters), keys[0] if keys else None)


def scaled_names(group, binding):
    """CDF names the array scaling owns in a module / slot: the sizing record's first and second parameters and
    every mapped parameter whose value differs between the realized bits."""
    names = set()
    values = {}
    for _cell, inst in group:
        device = device_of(inst, binding)
        record = (inst.get('provenance') or {}).get('array_sizing') or {}
        if record.get('param'):
            names.add(record['param'])
        if (record.get('second') or {}).get('param'):
            names.add(record['second']['param'])
        for key, value in inst.get('parameters', {}).items():
            actual = (device.get('parameter_map') or {}).get(key, key)
            values.setdefault(actual, set()).add(repr(value))
    names.update(name for name, seen in values.items() if len(seen) > 1)
    return names


def _limits(binding, device, role, key):
    limits = device.get('limits', ((binding or {}).get('limits') or {}).get(role, {})) or {}
    pair = limits.get(key)
    return pair if isinstance(pair, (list, tuple)) and len(pair) == 2 else (None, None)


def _clamp(value, limits):
    """The nearest bound of the binding's declared model domain when ``value`` is outside it, else None (a fixed
    value never fails validation: like a PDK callback, the legal value is used and reported)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    low, high = limits
    if low is not None and value < low * (1 - 1e-12):
        return low
    if high is not None and value > high * (1 + 1e-12):
        return high
    return None


def _value(value):
    if isinstance(value, bool):
        return value
    number = pdkparams._number(value)
    return value if number is None else (int(number) if isinstance(value, int) else number)


def apply(graph, binding, project):
    """Write the project's fixed device parameters into every realized instance (see the module docstring).
    Returns notes (one per skipped scaling parameter)."""
    config = settings(project)
    if not config:
        return []
    notes = []
    for (module, slot), group in members(graph).items():
        values = (config.get(module) or {}).get(slot)
        if not values:
            continue
        device = device_of(group[0][1], binding)
        fin = device.get('fin') or {}
        if fin.get('width') in values and fin.get('parameter') in values:
            notes.append('%s.%s.%s.%s: the PDK computes it from %s; the fixed value is not used'
                         % (KEY, module, slot, fin['width'], fin['parameter']))
            values = {name: value for name, value in values.items() if name != fin['width']}
        owned = scaled_names(group, binding) if module in SCALED else set()
        for name in sorted(set(values) & owned):
            notes.append('%s.%s.%s.%s: set by the array scaling per bit; the fixed value is not used'
                         % (KEY, module, slot, name))
        for _cell, inst in group:
            device = device_of(inst, binding)
            applied = {}
            for name, value in values.items():
                if name in owned:
                    continue
                key = canonical_of(device, name, inst['parameters'])
                if key is not None and not isinstance(value, bool):
                    number = _value(value)
                    clamped = _clamp(number, _limits(binding, device, inst['role'], key))
                    if clamped is not None:
                        note = ('%s.%s.%s.%s: %s is outside the binding\'s model domain; %s is used'
                                % (KEY, module, slot, name, value, clamped))
                        if note not in notes:
                            notes.append(note)
                        number = clamped
                    if fin and key == fin.get('canonical', 'nfin') and pdkparams._number(number):
                        number = pdkparams.fin_count(fin, number)
                        inst['parameters']['w'] = pdkparams.fin_width(fin, number)
                    inst['parameters'][key] = number
                else:
                    inst.setdefault('cdf_fixed', {})[name] = value
                applied[name] = value
            if applied:
                inst.setdefault('provenance', {})['device_parameters'] = {
                    'module': module, 'slot': slot, 'values': applied,
                    **({'scaling_owned': sorted(set(values) & owned)} if set(values) & owned else {})}
    graph.setdefault('notes', []).extend(notes)
    return notes


def netlist_fixed(inst, device):
    """{Spectre instance parameter: value} of an instance's unmapped fixed CDF parameters that the CDF's simulation
    info netlists (booleans and fields without a netlist name are OA-only)."""
    names = pdkparams.netlist_names(device)
    return {names[name]: value for name, value in (inst.get('cdf_fixed') or {}).items()
            if name in names and not isinstance(value, bool)}


def written_values(inst, device):
    """{CDF name: CDF text} the native export writes for a realized instance (mapped canonical values, the fixed
    CDF fields, the model variant)."""
    from . import cdfprobe
    from .common import si_text
    out = {}
    for key, value in pdkparams.native_values(device, inst.get('parameters', {})).items():
        name = cdfprobe.actual_name(device, key)
        if name is not None:
            out[name] = si_text(value)
    for name, value in (inst.get('cdf_fixed') or {}).items():
        out.setdefault(name, value if isinstance(value, bool) else si_text(value))
    out.update(cdfprobe.model_write(device))
    return out


# canonical parameters whose fields the preview steps one by one to see which of them the PDK computes from the others
TIED = ('w', 'l', 'nf', 'nfin', 'm', 'total_w', 'r', 'c', 'mf', 'nx', 'ny', 'nh', 'nv', 'segments', 'parallel')


def computed_fields(rows, sizing):
    """{field: [fields it follows]} of the sizing fields the PDK computes. ``rows``: {'': the fields as written, (name,
    step): the fields after ``name`` alone was changed}. A field is computed when every step of another field moves it
    and a change of its own moves none of those back: a value of its own would contradict them."""
    from . import cdfprobe

    def value(row, name):
        return ((row or {}).get('fields') or {}).get(name, {}).get('value')

    base = rows['']
    steps = {name: [row for key, row in rows.items() if key and key[0] == name] for name in sizing}
    moves = {}
    for name in sizing:
        taken = [row for row in steps[name] if not cdfprobe.equal(value(row, name), value(base, name))]
        moves[name] = {other for other in sizing if other != name and len(taken) > 1
                       and all(not cdfprobe.equal(value(row, other), value(base, other)) for row in taken)}
        moves[name, 'any'] = {other for other in sizing if other != name
                              and any(not cdfprobe.equal(value(row, other), value(base, other)) for row in steps[name])}
    out = {}
    for name in sizing:
        drivers = [other for other in sizing if other != name and name in moves[other]]
        if drivers and not any(other in moves[name, 'any'] for other in drivers):
            out[name] = drivers
    return out


def probe_device(binding, device, role, writes, *, profile=None, runtime=None, cancel_event=None):
    """Write ``writes`` ({CDF name: text | bool}) on one scratch instance of the device's master, run the PDK CDF
    callbacks as the edit form does, and read every CDF field back. Returns {'parameters': {name: {requested,
    actual}}, 'fields': {name: {prompt, units, value, stored, default}}, 'callback_errors': [...]}.
    The row also names the fields the PDK computes: ``locked`` (its form never lets the user edit them) and
    ``computed`` (:func:`computed_fields`).
    A callback failure is reported, never raised; the caller shows it as a warning."""
    from . import cdfprobe, pdk
    from .common import si_text
    profile = pdk.load_profile(profile, fallback=binding.get('profile'))
    mapping = cdfprobe.workspace(binding)
    if not mapping:
        raise ValueError('The PDK callback preview needs a Virtuoso workspace (cds.lib)')
    if not all(device.get(key) for key in ('library', 'cell')):
        raise ValueError('The device is not bound to a PDK master')
    if runtime:
        profile['runtime_root'] = str(runtime)
    folder = pdk._folder(profile, 'cdf-device')
    out = folder / 'values.tsv'
    lib = 'VCODEV_' + folder.name.rsplit('_', 1)[-1]
    body = cdfprobe.helpers() + (
        'unless(ddCreateLib(%s %s) error("Cannot create scratch CDF library"))\n'
        'cv=dbOpenCellViewByType(%s "probe" "schematic" "schematic" "w")\n'
        'unless(cv error("Cannot open scratch CDF schematic"))\n'
        'cdfOut=outfile(%s)\n'
        'i=dbCreateParamInstByMasterName(cv %s %s %s "I0" list(0 0) "R0" 1 nil)\n'
        'unless(i error("Cannot instantiate CDF probe master"))\n') % (
        pdk.sq(lib), pdk.sq(folder / 'oa'), pdk.sq(lib), pdk.sq(out),
        pdk.sq(device['library']), pdk.sq(device['cell']), pdk.sq(device.get('view', 'symbol')))
    maps = device.get('parameter_map') or {}
    cdf = pdkparams.cdf_parameters(device)
    sizing, variants = [], {}
    for name in dict.fromkeys(maps[key] for key in TIED if maps.get(key) in cdf):
        number = pdkparams._number(writes.get(name, cdf[name].get('default')))
        if number is None or number <= 0:
            continue
        sizing.append(name)
        count = float(number).is_integer()
        for step, changed in enumerate((number + 1, number + 2) if count else (number * 1.25, number * 1.5)):
            variants[name, step] = 'I%d' % (len(variants) + 1), dict(writes, **{name: si_text(changed)})
    for label, values in [('I0', writes), *variants.values()]:
        if label != 'I0':
            body += ('i=dbCreateParamInstByMasterName(cv %s %s %s %s list(0 0) "R0" 1 nil)\n' % (
                pdk.sq(device['library']), pdk.sq(device['cell']), pdk.sq(device.get('view', 'symbol')), pdk.sq(label)))
        body += cdfprobe.write_sequence(role, values, 'probe', label, guarded=set(values) - set(maps.values()))
        if role not in cdfprobe._VALUE_NAMES:
            body += 'vcoCdfRead(i cdfOut nil t)\n'      # every CDF field after the callbacks (MOS too)
    body += 'close(cdfOut)\ndbClose(cv)\n'
    pdk.run_skill(mapping, body, folder, profile, cancel_event=cancel_event, lock=pdk.site_lock())
    rows = cdfprobe.read_rows(out)
    row = rows.get(('probe', 'I0'))
    if row is None:
        raise RuntimeError('The PDK callback preview returned no readback')
    row['computed'] = computed_fields({'': row, **{key: rows.get(('probe', label)) for key, (label, _) in variants.items()}},
                                      sizing)
    return row


def clamps(row):
    """[(name, requested, actual)] of the written fields the PDK changed (a clamp or a snap)."""
    from . import cdfprobe
    return [(name, pair.get('requested'), pair.get('actual')) for name, pair in sorted(row['parameters'].items())
            if not cdfprobe.equal(pair.get('actual'), pair.get('requested'))]
