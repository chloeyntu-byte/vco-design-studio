"""Switched tail-resistor array of the self-biased cores (option; docs/SCHEMATIC.md "Tail resistor
array", rule docs/RULES.md "Tail resistor array", method docs/METHODS.md).

Structures without a tail/top current source (Murphy NMOS/CMOS, Lim inverse-F, Guo wideband, Du auto-tracking, Hegazi
voltage-biased) get an optional 3-bit resistor array in series with the core sources: NMOS sources -> array -> VSS,
PMOS sources -> array -> VDD (CMOS: both, same code); Hegazi voltage: below the tail inductor. No bypass capacitor
: the array sits directly between the sources and the rail, so it also degenerates the RF / 2f
currents that return through the sources (docs/METHODS.md). Hegazi tail/top have a current source and refuse it.

Project option (absent = the old circuit, graph_hash unchanged)::

    "tail_r": {"r_lsb_ohm": 8.0,              # LSB (unit) resistance per side, TT 27 C target (required)
               "style": "binary",              # binary (3 segments 1/2/4 units, default) | thermometer (7 units)
               "code": 0,                      # fixed code 0..7 when no table
               "table": {"0": 0, "8": 3, "15": 6},   # main code -> tail code (rounded linear between points)
               "r_lsb_ohm_p": 8.0,             # PMOS side LSB (default r_lsb_ohm)
               "ron_frac": 0.8}                # bypass switch Ron (TT) as a fraction of r_lsb_ohm; one size for every bit

Code k means k LSB units in series (R = k * r_lsb); code 0 bypasses every segment. Register `tail`
(graph['registers'], registers.json) with pins TAIL_B2..B0 (v1: tail_B2..B0); a thermometer array has seven pins
TAIL_B6..B0 driven with the decoded code (decoder outside the VCO, like the bank register bits).
"""
from __future__ import annotations

import copy
import math
import re

from . import array_scaling, modules, pdkparams, resistors

BITS = 3
STYLES = ('binary', 'thermometer')
DEFAULT_RON_FRAC = 0.8    # design rule: much smaller switches, coarse steps accepted, still monotone (Ron < r_lsb)
# triode on-resistance x total width at full gate drive (ohm um), TT 27 C. A binding states the values of its PDK as
# ``switch_ron_ohm_um`` {nmos, pmos}; without them the order-of-magnitude placeholder below sizes the switches (a
# generic short-channel figure, not a property of any particular process: state your own).
RON_OHM_UM = {None: {'nmos': 700.0, 'pmos': 1500.0}}
SWITCH_FINGER_W = 5e-6
MAX_SWITCH_W = 4e-3
DEFAULT_LINK_F = 2e-12   # source link capacitor of a structure that declares one: a design parameter (tail_r.link_c_f or
                         # the structure pack sets it)
NETS = {'n': 'SN', 'p': 'SP'}
RESERVE = 0.05                       # select_fom: every evaluated code H1 >= need_at(R) x (1 + RESERVE): a method
                                     # parameter (cell tail_r_reserve overrides)
MODULE = 'tail_array'
ROLE = 'tail_resistor_bank'     # module role of TR_N / TR_P (layout placement key)


def config(project):
    """Normalized tail_r option of a project, or None (option absent)."""
    raw = project.get('tail_r') if isinstance(project, dict) else None
    if raw in (None, {}, False):
        return None
    if not isinstance(raw, dict):
        raise ValueError('tail_r must be an object, got %r' % (raw,))
    known = {'r_lsb_ohm', 'r_lsb_ohm_p', 'style', 'code', 'table', 'ron_frac', 'link_c_f', 'bits', 'switch_w_um',
             'resistor'}
    extra = set(raw) - known
    if extra:
        raise ValueError('tail_r has unknown keys %s' % sorted(extra))
    bits = int(raw.get('bits', BITS))
    if bits != BITS:
        raise ValueError('tail_r is a fixed 3-bit array, got bits=%r' % raw.get('bits'))
    style = raw.get('style', 'binary')
    if style not in STYLES:
        raise ValueError('tail_r.style must be one of %s, got %r' % ('|'.join(STYLES), style))
    r = float(raw.get('r_lsb_ohm', 0) or 0)
    if not (math.isfinite(r) and r > 0):
        raise ValueError('tail_r.r_lsb_ohm must be a positive resistance (ohm)')
    rp = float(raw.get('r_lsb_ohm_p', r))
    if not (math.isfinite(rp) and rp > 0):
        raise ValueError('tail_r.r_lsb_ohm_p must be positive')
    code = int(raw.get('code', 0))
    top = 2 ** BITS - 1
    if not 0 <= code <= top:
        raise ValueError('tail_r.code must be 0..%d' % top)
    table = raw.get('table')
    if table is not None:
        if not isinstance(table, dict) or not table:
            raise ValueError('tail_r.table must map main codes to tail codes')
        table = {str(int(k)): int(v) for k, v in table.items()}
        if any(not 0 <= v <= top for v in table.values()):
            raise ValueError('tail_r.table codes must be 0..%d' % top)
    frac = float(raw.get('ron_frac', DEFAULT_RON_FRAC))
    if not 0 < frac <= 1:
        raise ValueError('tail_r.ron_frac must be in (0, 1]')
    link = raw.get('link_c_f')
    if link is not None and not (math.isfinite(float(link)) and float(link) > 0):
        raise ValueError('tail_r.link_c_f must be positive')
    sw = raw.get('switch_w_um')
    if sw is not None and not float(sw) > 0:
        raise ValueError('tail_r.switch_w_um must be positive')
    res = raw.get('resistor', 'auto')
    if res not in ('auto', 'res', 'res_tail'):
        raise ValueError('tail_r.resistor must be auto | res | res_tail')
    return {'bits': BITS, 'style': style, 'r_lsb_ohm': r, 'r_lsb_ohm_p': rp, 'code': code, 'table': table,
            'ron_frac': frac, 'switch_w_um': float(sw) if sw is not None else None, 'resistor': res,
            'link_c_f': float(link) if link is not None else None}


def code_at(cfg, main_code):
    """Tail code of a main code: the table (rounded linear between the designed points, clamped at the ends) or the
    fixed code."""
    table = cfg.get('table')
    if not table:
        return int(cfg.get('code', 0))
    pts = sorted((int(k), int(v)) for k, v in table.items())
    c = int(main_code)
    if c <= pts[0][0]:
        return pts[0][1]
    for (c1, v1), (c2, v2) in zip(pts, pts[1:]):
        if c <= c2:
            return int(math.floor(v1 + (v2 - v1) * (c - c1) / (c2 - c1) + 0.5))
    return pts[-1][1]


def segments(style):
    """Units per segment (the segment of control bit k): binary 1/2/4, thermometer seven of 1."""
    return [2 ** k for k in range(BITS)] if style == 'binary' else [1] * (2 ** BITS - 1)


def bit_values(style, code):
    """Control bit values (LSB first) of a code: 1 = segment in series (switch off)."""
    if style == 'binary':
        return [(code >> k) & 1 for k in range(BITS)]
    return [1 if code > j else 0 for j in range(2 ** BITS - 1)]


def nominal_r(cfg, code, side='n'):
    """Nominal resistor network resistance of one side at a code."""
    r = cfg['r_lsb_ohm_p'] if side == 'p' else cfg['r_lsb_ohm']
    segs = segments(cfg['style'])
    bits = bit_values(cfg['style'], code)
    return sum(n * r for n, b in zip(segs, bits) if b)


def sides(family, variant):
    """Attachment of a structure (electrical.tail_r): {'n': {...}, 'p': {...}} or raises for a structure that
    refuses the array (current-source bias)."""
    from .catalog import electrical
    rec = electrical(family, variant)['tail_r']
    if not rec:
        raise ValueError('%s/%s declares no tail resistor attachment (electrical.tail_r)' % (family, variant))
    if rec.get('refused'):
        raise ValueError('%s/%s: tail_r refused: %s' % (family, variant, rec['refused']))
    return {k: v for k, v in rec.items() if k in ('n', 'p')}


def link_pairs(family, variant):
    """Source-net pairs joined by a link capacitor (electrical.tail_r.link: [["p", "n"]]); [] for most structures."""
    from .catalog import electrical
    return [tuple(x) for x in (electrical(family, variant)['tail_r'] or {}).get('link', [])]


def _pdk(binding):
    """The PDK of the measured switch tables: the binding's registry id (pdk.id / fabrication.pdk, docs/NEW_PDK.md)
    when a table has an entry for it, else None (the generic default)."""
    from .pdkreg import binding_pdk_id
    pid, how = binding_pdk_id(binding or {}) if isinstance(binding, dict) else (None, None)
    if how in ('declared', 'fabrication'):
        return pid if pid in RON_OHM_UM else None
    return None


def _switch_geometry(total_w, role, grid=None):
    lim = role.get('limits') or {}
    whi = (lim.get('w') or [None, None])[1] or SWITCH_FINGER_W
    nfhi = int((lim.get('nf') or [None, 32])[1] or 32)
    nflo = int((lim.get('nf') or [1, None])[0] or 1)
    wf = min(SWITCH_FINGER_W, whi)
    fingers = max(nflo, int(math.ceil(total_w / wf - 1e-9)))
    m = int(math.ceil(fingers / nfhi))
    nf = max(nflo, int(math.ceil(fingers / m)))
    w = total_w / (nf * m)
    # the finger width on the manufacturing grid (whole nanometres when it is unknown): the CDF keeps it as written
    g = grid or array_scaling.NANOMETRE
    w = round(round(w / g) * g, 15)
    wlo = (lim.get('w') or [None, None])[0]
    if wlo and w < wlo:
        w = wlo
    return {'l': float((lim.get('l') or [6e-8])[0] or 6e-8), 'w': w, 'nf': float(nf), 'm': float(m)}


def resistor_binding(binding, selection='auto'):
    """Tail override, historical dedicated role, or the effective main resistor."""
    roles = binding.get('roles') or {}
    source, _ = modules.module_entry(binding, MODULE, 'res')
    if source != MODULE and (selection == 'res_tail' or selection == 'auto' and 'res_tail' in roles):
        return 'res_tail', roles.get('res_tail', {})
    return modules.effective(binding, MODULE, 'res')


def _cell(name, side, cfg, binding, res_role, sw_role, unit, bit_count, scaling):
    """One side's array subcircuit. Ports S (source node), R (rail), B<k> (MSB first), VDD (driver supply / PMOS
    bulk) and, for the NMOS side, VSS (switch bulk, inverter ground)."""
    roles = binding.get('roles', {})
    pdk = _pdk(binding)
    mos = 'nmos' if side == 'n' else 'pmos'
    sw_slot = modules.slot_for(MODULE, mos)
    r_lsb = cfg['r_lsb_ohm_p'] if side == 'p' else cfg['r_lsb_ohm']
    ron = ((binding or {}).get('switch_ron_ohm_um') or {}).get(mos) if isinstance(binding, dict) else None
    w_um = cfg['switch_w_um'] or float(ron or RON_OHM_UM.get(pdk, RON_OHM_UM[None])[mos]) / (cfg['ron_frac'] * r_lsb)
    total_w = min(MAX_SWITCH_W, w_um * 1e-6)
    sw_device = roles[sw_role]
    grid = ((binding.get('cdf_limits') or {}).get(array_scaling.master_key(sw_device) or '', {}).get('_grid') or {}).get('mfg')
    sw = _switch_geometry(total_w, sw_device, grid)
    segs = segments(cfg['style'])
    pins = ['B%d' % k for k in range(bit_count - 1, -1, -1)]
    # a VSS port only when something inside ties to ground: the NMOS side, a 3-terminal resistor, or an extra
    # confirmed switch terminal (the switch bulk 'b' is wired by the template itself: VDD on the PMOS side)
    sw_ties = {k: v for k, v in modules.ties(roles[sw_role]).items() if k not in ('d', 'g', 's', 'b')}
    needs_ground = side == 'n' or 'ground' in modules.ties(roles[res_role]).values() or 'ground' in sw_ties.values()
    ports = ['S', 'R'] + pins + ['VDD'] + (['VSS'] if needs_ground else [])
    insts = []
    res_edit = scaling.get('res', array_scaling.Setting())
    # An explicit series value can carry the binary weight on one device. Width and parallel counts
    # still use a series chain, keeping per-unit geometry and integer counts.
    combine = res_edit.param in array_scaling.SERIES
    resistor = roles[res_role]
    limits, _ = resistors.domain(binding, resistor)
    fitted = resistor.get('resistance_model') and all(limits.get(key) and all(limits[key]) for key in ('l', 'w'))
    # chain from the source node S to the rail R; segment 0 (LSB) next to the source node, the MSB next to the rail
    top = 'S'
    for k, n_units in enumerate(segs):
        bottom = 'R' if k == len(segs) - 1 else 'SEG%d' % (k + 1)
        a = top
        sample = {'name': 'R%d_0' % k, 'role': 'res', 'parameters': dict(unit), 'layout_role': 'res_tail'}
        if res_role != 'res':
            sample['binding_role'] = res_role
        edit = res_edit if res_edit.param else array_scaling.automatic_setting(
            sample, binding, MODULE, 'res', ('l', 'r', 'segments', 'w', 'm'), res_edit.second)
        copies = 1 if combine else n_units
        if edit:
            copies *= array_scaling.set_unit(sample, binding, MODULE, 'res', edit, n_units if combine else 1, name, k)
        elif 'r' in unit or fitted:
            sample['r_ohm'] = r_lsb
        for j in range(copies):
            b = bottom if j == copies - 1 else 'SEG%d_%d' % (k, j + 1)
            r = dict(copy.deepcopy(sample), name='R%d_%d' % (k, j), nodes={'p': a, 'n': b},
                     position=[4.0 * k, 2.0 * j])
            insts.append(r)
            a = b
        switch = {'name': 'MSW%d' % k, 'role': mos,
                  'nodes': {'d': top, 'g': 'SWG%d' % k if side == 'n' else 'B%d' % k,
                            's': bottom, 'b': 'VSS' if side == 'n' else 'VDD'},
                  'parameters': dict(sw), 'position': [4.0 * k, -2.0], 'layout_role': 'tail_switch'}
        if sw_role != mos:
            switch['binding_role'] = sw_role
        sw_edit = scaling.get(sw_slot, array_scaling.Setting())
        edit = sw_edit if sw_edit.param else array_scaling.automatic_setting(
            switch, binding, MODULE, sw_slot, ('nf', 'nfin', 'w', 'm'), sw_edit.second)
        if edit:
            array_scaling.set_unit(switch, binding, MODULE, sw_slot, edit, n_units if sw_edit.param else 1, name, k)
        insts.append(switch)
        if side == 'n':
            insts.append({'name': 'I%d' % k, 'role': 'subckt', 'master': 'inv',
                          'nodes': {'IN': 'B%d' % k, 'OUT': 'SWG%d' % k, 'VDD': 'VDD', 'VSS': 'VSS'}, 'parameters': {},
                          'position': [4.0 * k, -4.0]})
        top = bottom
    return {'name': name, 'ports': [{'name': p, 'direction': 'inputOutput'} for p in ports], 'parameters': {},
            'instances': insts, 'kind': ROLE, 'side': side}, {'total_w_um': total_w * 1e6, **sw}


def _resistance_ohm(raw, units=''):
    match = re.fullmatch(r'([+]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?)\s*([a-zΩωµμ]*)',
                         str(raw).strip(), re.I)
    if not match:
        return None
    number, suffix = match.groups()
    suffix = suffix or str(units or '').strip()
    if suffix.lower() in ('resistance', 'resistancemetric', 'nil'):
        suffix = ''
    suffix = re.sub(r'(ohms?|[Ωω])$', '', suffix, flags=re.I).strip()
    prefix = {'': 1, 'm': 1e-3, 'u': 1e-6, 'µ': 1e-6, 'μ': 1e-6, 'n': 1e-9,
              'k': 1e3, 'M': 1e6, 'meg': 1e6, 'g': 1e9}
    value = float(number) * prefix.get(suffix, prefix.get(suffix.lower(), 0))
    return value if math.isfinite(value) and value > 0 else None


def _alias(name):
    return re.sub(r'[^a-z0-9]', '', str(name).lower())


def binding_resistance(device):
    """(ohms, CDF/binding field) of a declared resistor value, including read-only CDF fields."""
    cdf = pdkparams.cdf_parameters(device)
    sources = (device.get('seed_parameters', {}), device.get('netlist_defaults', {}),
               device.get('defaults', {}), device, {name: info.get('default') for name, info in cdf.items()})
    names = set().union(*(source.keys() for source in sources))
    aliases = ('totalresistance', 'resistance', 'rval', 'r', 'res', 'rtot')
    mapped = [device.get(key, {}).get('r') for key in ('parameter_map', 'netlist_parameter_map')]
    ranked = [name for name in mapped if name in names]
    ranked.extend(name for alias in aliases for name in sorted(names) if _alias(name) == alias)
    ranked.extend(name for name, info in cdf.items() if _alias(info.get('prompt')) in aliases)
    for name in dict.fromkeys(ranked):
        units = cdf.get(name, {}).get('units')
        for index, source in enumerate(sources):
            value = _resistance_ohm(source.get(name), units if index else '')
            if value is not None:
                return value, name
    return None, None


def resistor_defaults(device):
    """Canonical geometry available for transfer, taken from the binding and CDF."""
    native = device.get('parameter_map', {})
    net = device.get('netlist_parameter_map', native)
    cdf = pdkparams.cdf_parameters(device)
    result = {}
    for key in ('l', 'w', 'm', 'mf', 'segments', 'parallel'):
        if key not in net:
            continue
        actual = native.get(key)
        default = cdf.get(actual, {}).get('default', device.get('defaults', {}).get(actual))
        raw = (device.get('seed_parameters', {}).get(key)
               or device.get('netlist_defaults', {}).get(net[key], default))
        if raw is None and key in ('m', 'mf', 'segments', 'parallel'):
            raw = 1
        try:
            result[key] = array_scaling.positive(raw, key)
        except ValueError:
            continue
    return result


def _resistor_value(inst, device):
    params = inst['parameters']
    if 'r' in params:
        return resistors.value(params, device), 'Resistance parameter'
    value, field = binding_resistance(device)
    if value is not None:
        reference = resistor_defaults(device)
        def ratio(key):
            return params.get(key, reference.get(key, 1)) / reference.get(key, params.get(key, 1))
        return (value * ratio('l') * ratio('segments') /
                (ratio('w') * ratio('m') * ratio('mf') * ratio('parallel'))), 'Binding/CDF ' + field
    value = resistors.value(params, device)
    if value is not None:
        return value * params.get('segments', 1) / params.get('parallel', 1), 'Binding sheet model estimate'
    if {'l', 'w'} <= params.keys():
        squares = params['l'] / params['w'] * params.get('segments', 1)
        strips = params.get('m', 1) * params.get('mf', 1) * params.get('parallel', 1)
        return 100 * squares / strips, 'Rough sheet estimate (100 Ω/sq)'
    return None, None


def estimate(graph, binding, pdk_results=None):
    """Per-side resistor LSB and series stack for codes 0–7, from the realized graph."""
    record = graph.get('tail_r')
    if not record:
        return {}
    cells = {cell['name']: cell for cell in graph['subcircuits']}
    roles = binding['roles']
    result = {}
    for side, data in record['sides'].items():
        resistances = [0.0] * len(segments(record['style']))
        sources, lsb_sources = set(), set()
        for inst in cells[data['cell']]['instances']:
            role = inst['role']
            device = roles.get(inst.get('binding_role') or role, {})
            if role == 'res':
                bit = int(inst['name'].split('_', 1)[0][1:])
                from .cdfprobe import value_for
                ohms, field = value_for(inst, device, pdk_results)
                if field:
                    source = 'PDK ' + field
                else:
                    ohms, source = _resistor_value(inst, device)
                if ohms is None:
                    resistances[bit] = None
                elif resistances[bit] is not None:
                    resistances[bit] += ohms
                    sources.add(source)
                    if bit == 0:
                        lsb_sources.add(source)
        codes = []
        for code in range(2 ** BITS):
            bits = bit_values(record['style'], code)
            series = [r for r, bit in zip(resistances, bits) if bit]
            codes.append(None if None in series else sum(series))
        result[side] = {'lsb_ohm': resistances[0], 'code_ohm': codes, 'sources': sorted(sources), 'lsb_sources': sorted(lsb_sources)}
    return result


def unit_geometry(binding, r_lsb, role_name):
    """Geometry of one LSB unit resistor. The whole core current flows through every unit, so the widest legal strip
    is used (current density; silicided poly ~0.5-1 mA/um), then the length on the grid from the binding's
    resistance model, then parallel strips (m) only when a single strip at the widest width is below the length or
    squares domain (a high-sheet-resistance `res` role needs a low-sheet `res_tail` role for a few-ohm LSB). Bindings
    with an r parameter (e.g. analogLib) get the value itself."""
    role = binding.get('roles', {}).get(role_name, {})
    mapping = role.get('netlist_parameter_map', role.get('parameter_map', {}))
    model = role.get('resistance_model')
    defaults = resistor_defaults(role)
    if 'r' in mapping:
        return {'r': float(r_lsb), 'm': 1} if 'm' in mapping else {'r': float(r_lsb)}
    limits, squares = resistors.domain(binding, role)
    if not model or not all(limits.get(key) and all(limits[key]) for key in ('l', 'w')):
        return defaults
    grid = float(model.get('grid_m') or 5e-9)
    (lmin, lmax), (wmin, wmax) = limits['l'], limits['w']
    sq = squares or [0, float('inf')]
    for m in range(1, 4097 if 'm' in mapping else 2):
        target = float(r_lsb) * m
        w = math.floor(wmax / grid + 1e-9) * grid
        while w >= wmin * (1 - 1e-9):
            # r = rsh (l - dl) / (w - dw) + 2 rend / w  ->  l
            l = float(model.get('dl_m', 0)) + (target - 2 * float(model.get('end_ohm_m', 0)) / w) * \
                (w - float(model.get('dw_m', 0))) / float(model['sheet_ohm'])
            l = round(l / grid) * grid
            if lmin * (1 - 1e-9) <= l <= lmax * (1 + 1e-9) and sq[0] * (1 - 1e-9) <= l / w <= sq[1] * (1 + 1e-9):
                unit = dict(defaults, l=l, w=w)
                for count in ('mf', 'segments', 'parallel'):
                    if count in mapping:
                        unit[count] = 1
                if 'm' in mapping:
                    unit['m'] = float(m)
                return unit
            if l > lmax:
                w -= max(grid, 0.1 * w)           # narrower strip for a longer one is never needed here
                continue
            break                                   # too short at the widest strip: add a parallel strip
    raise ValueError('tail_r: no legal %s geometry for %.4g ohm' % (role_name, r_lsb))


def apply(g, p, par, bit_name, scaling=None):
    """Insert the array into the electrical graph `g` (after naming and the bank supply): new subcircuits TR_N / TR_P,
    top instances RTAIL_N / RTAIL_P (generated: placed beside the paper plan), the code register `tail` and its pins. Returns the receipt (g['tail_r'])."""
    cfg = config(p)
    scaling = scaling or {}
    if cfg is None:
        if scaling:
            raise ValueError('No tail array for array_scaling.tail_array')
        return None
    attach = sides(p['family'], p['variant'])
    missing = set(scaling) - ({'res'} | {'switch' if side == 'n' else 'switch_p' for side in attach})
    if missing:
        raise ValueError('No tail array device for ' + ', '.join(sorted(missing)))
    binding = p['binding']
    derived = dict(binding.get('roles', {}))
    res_role, rb = resistor_binding(binding, cfg['resistor'])
    switch_roles = {}
    for side in attach:
        key, device = modules.effective(binding, MODULE, 'switch' if side == 'n' else 'switch_p')
        switch_roles[side] = key
        if not device.get('model'):
            raise ValueError('Tail resistor array switch is not resolved: ' + key)
        derived[key] = device
    if not rb.get('model'):
        from .pdkreg import BindingIncomplete
        raise BindingIncomplete('Tail resistor array resistor is not resolved: ' + res_role)
    derived[res_role] = rb
    p['binding'] = binding = dict(binding, roles=derived)
    if rb.get('library') == 'analogLib' or rb.get('model') in ('resistor', None):
        # never silent: the array is the ideal resistor of the binding
        g.setdefault('notes', []).append('tail_r: the binding has no PDK resistor (capability resistor.tail); the tail '
                                         'units are the ideal %s resistor: simulation only, not manufacturable '
                                         '(add roles.res_tail, docs/NEW_PDK.md)' % rb.get('model'))
    main_code = int((p.get('registers') or {}).get('main', {}).get('value', 0))
    code = code_at(cfg, main_code)
    bit_count = len(segments(cfg['style']))
    pins = [bit_name('tail', k, g) for k in range(bit_count - 1, -1, -1)]
    top = {i['name']: i for i in g['instances']}
    vdd_logic = 'VDDB' if any(x['name'] == 'VDDB' for x in g['ports']) else 'VDD'
    record = {'style': cfg['style'], 'bits': BITS, 'control_pins': pins, 'code': code, 'main_code': main_code,
              'table': cfg['table'], 'resistor_role': res_role, 'sides': {}}
    new_subs, new_top = [], []
    for side, spec in sorted(attach.items()):
        rail = 'VSS' if side == 'n' else 'VDD'
        net = spec.get('net', NETS[side])
        # the control word is the OA bus TAIL<k:0>: a scalar net of the same base name (Hegazi voltage's 'TAIL') would
        # be merged with / renamed against it by Virtuoso, so the new node takes the side as a suffix
        if net == bit_name('tail', 0, g).rsplit('_B', 1)[0]:
            net = '%s_%s' % (net, side.upper())
        moved = []
        for ref in spec['terminals']:
            name, term = ref.split('.')
            inst = top.get(name)
            if inst is None or inst['nodes'].get(term) != rail:
                raise ValueError('tail_r: %s/%s %s is not on %s' % (p['family'], p['variant'], ref, rail))
            inst['nodes'][term] = net
            moved.append(ref)
        r_lsb = cfg['r_lsb_ohm_p'] if side == 'p' else cfg['r_lsb_ohm']
        unit = unit_geometry(binding, r_lsb, res_role)
        cname = 'TR_' + side.upper()
        cell, sw = _cell(cname, side, cfg, binding, res_role, switch_roles[side], unit, bit_count, scaling)
        new_subs.append(cell)
        nodes = {'S': net, 'R': rail, 'VDD': vdd_logic if side == 'n' else 'VDD'}
        nodes.update({'B%d' % k: bit_name('tail', k, g) for k in range(bit_count)})
        if any(port['name'] == 'VSS' for port in cell['ports']):
            nodes['VSS'] = 'VSS'
        new_top.append({'name': 'RTAIL_' + side.upper(), 'role': 'subckt', 'master': cname, 'nodes': nodes,
                        'parameters': {}, 'generated': True, 'position': [0, 0], 'layout_role': ROLE})
        if 'res' in scaling:
            unit = dict(cell['instances'][0]['parameters'])
        sw_inst = next(inst for inst in cell['instances'] if inst['name'] == 'MSW0')
        if modules.slot_for(MODULE, sw_inst['role']) in scaling:
            sw = dict(sw_inst['parameters'])
            sw['total_w_um'] = sw['w'] * sw['nf'] * sw['m'] * 1e6
        record['sides'][side] = {'net': net, 'rail': rail, 'moved': moved, 'cell': cname, 'r_lsb_ohm': r_lsb,
                                 'r_nominal_ohm': nominal_r(cfg, code, side), 'switch': sw,
                                 'units': sum(segments(cfg['style'])), 'unit': unit}
    # source link capacitors (electrical.tail_r.link, Lim only: its single PMOS and NMOS sources are not joined, the
    # RF current returns from one source to the other): a floating MOM between the two source nets,
    # so the arrays carry DC only at those nodes. No other structure gets a capacitor.
    for k, (a, b) in enumerate(link_pairs(p['family'], p['variant'])):
        na, nb = (record['sides'][s_]['net'] for s_ in (a, b))
        c = cfg['link_c_f'] or DEFAULT_LINK_F
        cap = {'name': 'CL_T%d' % k if k else 'CL_T', 'role': 'cap', 'ideal': True, 'nodes': {'p': na, 'n': nb},
               'parameters': {'c': c}, 'source_model': 'capacitor', 'generated': True, 'position': [0, 0],
               'layout_role': 'tail_link_cap'}
        if (binding.get('fabrication') or {}).get('mom'):
            cap['capacitor_kind'] = 'mom'
        new_top.append(cap)
        record.setdefault('links', []).append({'name': cap['name'], 'nets': [na, nb], 'c_f': c})
    # subcircuits before the top-level graph users; 'inv' already exists in every topology
    g['subcircuits'].extend(new_subs)
    g['instances'].extend(new_top)
    names = [x['name'] for x in g['ports']]
    last_bit = max((i for i, n in enumerate(names) if n.upper().startswith(('MAIN_B', 'AUX_B'))), default=len(names) - 1)
    for k, pin in enumerate(pins):
        g['ports'].insert(last_bit + 1 + k, {'name': pin, 'direction': 'inputOutput'})
    reg = {'name': 'tail', 'bits': bit_count, 'code_bits': BITS, 'role': 'tail_resistor',
           'style': cfg['style'], 'default': code, 'controllable': True, 'active_level': 'high',
           'pins_msb_first': pins, 'table': cfg['table']}
    if cfg['table']:
        # the table expanded over every main code (registers.json: TAIL_CODE follows MAIN_CODE, no interpolation needed)
        reg['follows'] = 'main'
        reg['code_map'] = code_map(cfg, int(((p.get('registers') or {}).get('main') or {}).get('bits', 4)))
    g['registers'].append(reg)
    g['tail_r'] = record
    return record


def tb_lines(graph, level):
    """Testbench sources of the tail code bits (emit_tb)."""
    rec = graph.get('tail_r')
    if not rec:
        return [], []
    lines = ['parameters TAIL_CODE=%d' % int(rec['code'])]
    saved = []
    n = len(rec['control_pins'])
    for k in range(n):
        node = rec['control_pins'][n - 1 - k]
        inst = 'V_tail_%d' % k
        if rec['style'] == 'binary':
            expr = '%s*(floor(TAIL_CODE/%d)-2*floor(TAIL_CODE/%d))' % (level, 2 ** k, 2 ** (k + 1))
        else:
            expr = '%s*min(1,floor(TAIL_CODE/%d))' % (level, k + 1)
        lines.append('%s (%s 0) vsource dc=%s' % (inst, node, expr))
        saved.extend([node, inst + ':p'])
    return lines, saved


# ----------------------------------------------------------------------------------------------- tail-code knob
# Model and selection of the per-main-code tail code. The gain recovery (autosize, being made a
# registry of knobs by the gain-unify work) calls `knob()`; nothing here runs a solver.
#
# Model (replacing an earlier exponential): for one design, supply and condition the
# degenerated self-biased core draws P = P0(c) / (1 + hP R) and its loop gain follows the same form
# G = G0(c) (1 + hP R)^-bG, with R the effective stack (selected series segments, NMOS + PMOS
# side; stack_r), hP and bG shared by every main code of a condition, the intercepts interpolated linearly in the main
# code between the measured codes. Two tail codes measured per main code fix it (fit).


def stack_r(cfg, code, cond='TT'):
    """Sum the selected resistor segments across the attached sides."""
    return sum(nominal_r(cfg, code, side) for side in cfg.get('sides') or ['n'])


def _lin(pts):
    """Least-squares slope and intercept of [(x, y)] (None when x does not vary)."""
    xm = sum(x for x, _ in pts) / len(pts)
    ym = sum(y for _, y in pts) / len(pts)
    den = sum((x - xm) ** 2 for x, _ in pts)
    if den <= 0:
        return None, None, 0.0
    a = sum((x - xm) * (y - ym) for x, y in pts) / den
    return a, ym - a * xm, den


def _hyper_h(by):
    """Shared relative slope h of y = y0 / (1 + h R) from {code: [(R, y)]}: 1/y is linear in R per code, h = slope /
    intercept, averaged with the spread of R as weight. None without two distinct R at a code."""
    num = den = 0.0
    for pts in by.values():
        a, b0, w = _lin([(x, 1.0 / y) for x, y in pts if y > 0])
        if a is None or not b0 or b0 <= 0:
            continue
        num += w * a / b0
        den += w
    return num / den if den > 0 else None


def fit(rows, cfg):
    """Fit the knob model from measured rows [{'main': c, 'tail': t, 'cond': 'TT'|'H1', 'gain': G, 'p_mw': P,
    'pn1m': PN}, optional 'r_lsb_ohm' / 'r_lsb_ohm_p' of a row measured at another LSB] (gain: loop gain gm*Z21; H1 gain at the H1 HB frequency, Z21 peak when H1 does not start) on the
    effective stack R (stack_r, switches included). Shape: the core
    current of a degenerated self-biased core P = P0 / (1 + hP R) (hP = 1 / R0, shared by the codes of a condition) and
    the loop gain of the same form G = G0 (1 + hP R)^-bG (bG shared); a condition without power rows has
    G = G0 / (1 + hG R); PN linear in R (kPN). Two tail codes per main code identify it. kG / kP are kept as the
    equivalent log slopes over the measured span (records). Returns {'cond': {'TT'|'H1': {'hP', 'hG', 'bG', 'kG', 'kP',
    'kPN', 'G0': {c: G}, 'P0': {c: P}, 'PN0': {c: PN}, 'r_span'}}, 'cfg', 'shape': 'hyperbolic'}."""
    out = {}
    for cond in sorted({r['cond'] for r in rows}):
        rs = [r for r in rows if r['cond'] == cond]
        model = {'G0': {}, 'P0': {}, 'PN0': {}}
        by = {'gain': {}, 'p_mw': {}, 'pn1m': {}}
        for r in rs:
            for key in by:
                if r.get(key) is not None:
                    rc = cfg if r.get('r_lsb_ohm') is None else dict(
                        cfg, r_lsb_ohm=r['r_lsb_ohm'], r_lsb_ohm_p=r.get('r_lsb_ohm_p', r['r_lsb_ohm']))
                    by[key].setdefault(r['main'], []).append((stack_r(rc, r['tail'], cond), float(r[key])))
        for key in by:
            by[key] = {c: sorted(set(pts)) for c, pts in by[key].items()}
        span = [x for pts in list(by['gain'].values()) + list(by['p_mw'].values()) for x, _ in pts]
        model['r_span'] = [min(span), max(span)] if span else None
        hp = _hyper_h(by['p_mw'])
        if hp is not None and hp <= 0:
            hp = None
        model['hP'] = hp
        for c, pts in by['p_mw'].items():
            if hp is None:
                model['P0'][c] = min(pts)[1]
            else:
                model['P0'][c] = sum(y * (1 + hp * x) for x, y in pts) / len(pts)
        # gain: G = G0 (1 + h R)^-b with the power's h, else b = 1 with its own h
        hg, bg = hp, None
        if hp is not None:
            num = den = 0.0
            for pts in by['gain'].values():
                a, _, w = _lin([(math.log(1 + hp * x), math.log(y)) for x, y in pts if y > 0])
                if a is not None:
                    num += a * w
                    den += w
            bg = -num / den if den > 0 else None
        if bg is None or bg <= 0:
            hg = _hyper_h(by['gain'])
            bg = 1.0 if hg is not None and hg > 0 else None
            if bg is None:
                hg = None
        model['hG'], model['bG'] = hg, bg
        for c, pts in by['gain'].items():
            if bg is None:
                model['G0'][c] = min(pts)[1]
            else:
                model['G0'][c] = math.exp(sum(math.log(y) + bg * math.log(1 + hg * x) for x, y in pts) / len(pts))
        a_pn = None
        num = den = 0.0
        for pts in by['pn1m'].values():
            a, _, w = _lin(pts)
            if a is not None:
                num += a * w
                den += w
        a_pn = num / den if den > 0 else None
        model['kPN'] = -a_pn if a_pn is not None else None
        for c, pts in by['pn1m'].items():
            model['PN0'][c] = (sum(y - (a_pn or 0.0) * x for x, y in pts) / len(pts))
        # equivalent log slopes over the measured span (for the records and the a-priori exponents)
        lo, hi = model['r_span'] or (0.0, 0.0)
        dr = hi - lo
        model['kG'] = (bg * (math.log(1 + hg * hi) - math.log(1 + hg * lo)) / dr) if (bg and dr > 0) else None
        model['kP'] = ((math.log(1 + hp * hi) - math.log(1 + hp * lo)) / dr) if (hp and dr > 0) else None
        out[cond] = model
    return {'cond': out, 'shape': 'hyperbolic',
            'cfg': {k: cfg.get(k) for k in ('style', 'r_lsb_ohm', 'r_lsb_ohm_p', 'sides')}}


def _interp(table, c):
    pts = sorted((int(k), float(v)) for k, v in table.items())
    if not pts:
        return None
    if c <= pts[0][0]:
        return pts[0][1]
    for (c1, v1), (c2, v2) in zip(pts, pts[1:]):
        if c <= c2:
            return v1 + (v2 - v1) * (c - c1) / (c2 - c1)
    return pts[-1][1]


def gain_factor(m, r):
    """G(R) / G0 of a fitted condition (1.0 without an identified shape)."""
    hg, bg = m.get('hG'), m.get('bG')
    if hg is None or bg is None:
        return 1.0
    return (1 + hg * r) ** (-bg)


def r_for_gain(m, ratio):
    """Stack R at which the gain of a condition falls to `ratio` x G0 (ratio <= 1); None without a shape."""
    hg, bg = m.get('hG'), m.get('bG')
    if hg is None or bg is None or hg <= 0 or ratio <= 0:
        return None
    if ratio >= 1:
        return 0.0
    return (ratio ** (-1.0 / bg) - 1) / hg


def predict(model, main, tail, cond='H1', cfg=None):
    """Predicted {'gain', 'p_mw', 'pn1m'} of main code `main` at tail code `tail` under `cond` (None where the model
    has no data); the fitted shape on the effective stack R of the tail code (stack_r)."""
    m = model['cond'].get(cond) or {}
    cfg = dict(model.get('cfg') or {}, **(cfg or {}))
    r = stack_r(cfg, tail, cond)
    out = {}
    g0 = _interp(m.get('G0') or {}, main)
    out['gain'] = None if g0 is None or (m.get('bG') is None and tail != 0) else g0 * gain_factor(m, r)
    p0 = _interp(m.get('P0') or {}, main)
    out['p_mw'] = None if p0 is None or (m.get('hP') is None and tail != 0) else p0 / (1 + (m.get('hP') or 0.0) * r)
    pn0 = _interp(m.get('PN0') or {}, main)
    out['pn1m'] = None if pn0 is None or (m.get('kPN') is None and tail != 0) else pn0 - (m.get('kPN') or 0.0) * r
    return out


def need_at(gain_min, gain_margin, r, r_meas, slope=None, r_lo=None):
    """H1 gain a tail code must be predicted to reach: gain_min x (1 + margin), the margin growing with the
    extrapolation beyond the measured top stack: margin + EXTRAP_MARGIN x max(0, R / r_meas - 1); with r_lo (the
    measured lowest stack, tail code 0 at the measured LSB) also below it, by EXTRAP_MARGIN per measured span
    (r_meas - r_lo) under r_lo (a smaller LSB puts code 0 below the measured span)."""
    k = EXTRAP_MARGIN if slope is None else slope
    over = max(0.0, r / r_meas - 1.0) if r_meas and r_meas > 0 else 0.0
    if r_lo is not None and r_meas and r_meas > r_lo:
        over += max(0.0, (r_lo - r) / (r_meas - r_lo))
    return gain_min * (1 + gain_margin + k * over)


def select(model, codes, gain_min=2.5, gain_margin=0.0, p_spec_mw=None, power_code=None, pn_max=None,
           monotone=False, cfg=None, r_meas=None):
    """Legacy rule (replaced by select_fom; kept for the records of older runs). Tail code per main code: the largest tail code (largest resistance: least current and
    power) whose predicted H1 loop gain is >= gain_min x (1 + gain_margin); at the power code (band center) also the
    TT power <= p_spec_mw, and with pn_max the TT PN at 1 MHz <= pn_max (dBc/Hz) at every code. A code where the gain
    and the power/PN limits cannot both hold gets the tail code that best meets the gain (smallest code) and is
    listed in 'conflicts'. No direction is assumed: each main code gets the code its own H1 gain allows (a structure may have its lowest H1 gain at the top code or at code 0); monotone=True optionally forces a non-decreasing table.
    With r_meas (the measured top stack, H1 axis) the margin grows beyond it (need_at). Returns {'table': {main: tail}, 'rows': [...], 'conflicts': [...]}."""
    top = 2 ** BITS - 1
    need = gain_min * (1 + gain_margin)
    full = dict(model.get('cfg') or {}, **(cfg or {}))
    table, rows, conflicts = {}, [], []
    for c in sorted(int(x) for x in codes):
        ok = []
        for t in range(top + 1):
            h1 = predict(model, c, t, 'H1', cfg)
            tt = predict(model, c, t, 'TT', cfg)
            need_t = need_at(gain_min, gain_margin, stack_r(full, t, 'H1'), r_meas)
            g_ok = h1.get('gain') is not None and h1['gain'] >= need_t
            p_ok = (p_spec_mw is None or c != power_code or (tt.get('p_mw') is not None and tt['p_mw'] <= p_spec_mw))
            pn_ok = pn_max is None or (tt.get('pn1m') is not None and tt['pn1m'] <= pn_max)
            rows.append({'main': c, 'tail': t, 'gain_h1': h1.get('gain'), 'need': round(need_t, 4), 'p_tt_mw': tt.get('p_mw'),
                         'pn1m_tt': tt.get('pn1m'), 'gain_ok': g_ok, 'power_ok': p_ok, 'pn_ok': pn_ok})
            if g_ok and p_ok and pn_ok:
                ok.append(t)
        if ok:
            table[c] = max(ok)
        else:
            gain_ok = [r['tail'] for r in rows if r['main'] == c and r['gain_ok']]
            table[c] = max(gain_ok) if gain_ok else 0
            conflicts.append({'main': c, 'reason': 'no tail code meets the H1 gain' if not gain_ok else
                              'H1 gain and the power / PN limit cannot both hold', 'tail': table[c]})
    if monotone:
        run = 0
        for c in sorted(table):
            run = max(run, table[c])
            table[c] = run
        # the running max may push a code beyond its gain limit: recheck and report
        for c in sorted(table):
            g = predict(model, c, table[c], 'H1', cfg).get('gain')
            if g is not None and g < need_at(gain_min, gain_margin, stack_r(full, table[c], 'H1'), r_meas) and \
                    not any(x['main'] == c for x in conflicts):
                conflicts.append({'main': c, 'reason': 'monotone table exceeds the gain limit', 'tail': table[c]})
    return {'table': {str(c): t for c, t in table.items()}, 'rows': rows, 'conflicts': conflicts,
            'gain_min': gain_min, 'gain_margin': gain_margin, 'p_spec_mw': p_spec_mw, 'power_code': power_code}


def fom_pred(model, main, tail, cfg=None):
    """Predicted TT FoM proxy of (main, tail): -PN(1 MHz) - 10 log10 P (dB; the frequency term is the same for every
    tail code of a main code), the quantity `_better` ranks (four-offset mean FoM: the PN model is linear in R at 1 MHz
    and the offsets move together, so the 1 MHz term orders the tail codes alike). None without a TT PN and power model
    at that code."""
    tt = predict(model, main, tail, 'TT', cfg)
    if tt.get('pn1m') is None or not tt.get('p_mw'):
        return None
    m = (model.get('cond') or {}).get('TT') or {}
    if str(main) not in {str(k) for k in (m.get('PN0') or {})} and int(main) not in (m.get('PN0') or {}):
        return None                      # interpolated from other codes only: not a prediction of this code
    return -tt['pn1m'] - 10 * math.log10(tt['p_mw'])


def select_fom(model, codes, gain_min=2.5, gain_margin=0.0, p_spec_mw=None, power_code=None, pn_max=None,
               cfg=None, r_meas=None, r_lo=None, reserve=RESERVE):
    """Tail code per main code (docs/RULES.md
    "Tail resistor array"). The user's intent: meet the band-center power and keep every
    code's gain, not use the power up.

    Constraints: every evaluated code's predicted H1 >= need_at(R) x (1 + reserve) (need_at: 2.5 x (1 + margin), growing
    with the extrapolation on both sides of the measured span; reserve: a method parameter); the band-center
    code's TT power <= p_spec_mw (and TT PN <= pn_max where given).
    Objective, each code on its own (no direction, no monotone order): the feasible tail code with the best predicted
    FoM (fom_pred, the `_better` direction) where the code has a TT PN model, else the largest feasible tail code (least
    current: the FoM direction when PN follows the power at a fixed gain margin).
    Infeasible: a code whose H1 cannot meet the constraint gets its highest-gain code (the band center its highest-gain
    power-feasible code) and a conflict; a band center over the power at every code the lowest-power code and a conflict.
    Returns {'table', 'rows', 'conflicts', 'margins' (H1 / need_at - 1), 'h1_pred', 'need', 'fom_pred', 'fom_worst', ...}."""
    top = 2 ** BITS - 1
    full = dict(model.get('cfg') or {}, **(cfg or {}))
    rows, conflicts, table = [], [], {}
    per = {}
    center = int(power_code) if power_code is not None else None
    for c in sorted(int(x) for x in codes):
        lst = []
        for t in range(top + 1):
            h1 = predict(model, c, t, 'H1', cfg)
            tt = predict(model, c, t, 'TT', cfg)
            nd = need_at(gain_min, gain_margin, stack_r(full, t, 'H1'), r_meas, r_lo=r_lo)
            g = h1.get('gain')
            m = None if g is None else g / nd - 1.0
            p_ok = (p_spec_mw is None or c != center or (tt.get('p_mw') is not None and tt['p_mw'] <= p_spec_mw))
            pn_ok = pn_max is None or (tt.get('pn1m') is not None and tt['pn1m'] <= pn_max)
            g_ok = g is not None and g >= nd * (1 + reserve) - 1e-12
            row = {'main': c, 'tail': t, 'gain_h1': g, 'need': round(nd, 4), 'need_reserve': round(nd * (1 + reserve), 4),
                   'margin': None if m is None else round(m, 5), 'p_tt_mw': tt.get('p_mw'), 'pn1m_tt': tt.get('pn1m'),
                   'fom': fom_pred(model, c, t, cfg), 'gain_ok': g_ok, 'power_ok': p_ok, 'pn_ok': pn_ok}
            rows.append(row)
            lst.append(row)
        per[c] = lst
    for c, lst in per.items():
        ok = [r for r in lst if r['gain_ok'] and r['power_ok'] and r['pn_ok']]
        if ok:
            foms = [r for r in ok if r['fom'] is not None]
            pick = max(foms, key=lambda r: (round(r['fom'], 2), r['tail'])) if len(foms) == len(ok) else \
                max(ok, key=lambda r: r['tail'])
        else:
            pw = [r for r in lst if r['power_ok'] and r['pn_ok']]
            if not pw:
                cand = [r for r in lst if r['p_tt_mw'] is not None]
                pick = min(cand, key=lambda r: r['p_tt_mw']) if cand else lst[-1]
                conflicts.append({'main': c, 'reason': 'no tail code meets the band-center power / PN limit', 'tail': pick['tail']})
            else:
                pick = max(pw, key=lambda r: (r['gain_h1'] if r['gain_h1'] is not None else -1.0, -r['tail']))
                conflicts.append({'main': c, 'reason': ('H1 gain and the power / PN limit cannot both hold' if c == center
                                                        else 'no tail code meets the H1 gain'), 'tail': pick['tail']})
        table[c] = pick['tail']
    sel = {c: per[c][t] for c, t in table.items()}
    foms = [r['fom'] for r in sel.values() if r['fom'] is not None]
    return {'table': {str(c): t for c, t in sorted(table.items())}, 'rows': rows, 'conflicts': conflicts,
            'margins': {str(c): r['margin'] for c, r in sorted(sel.items())},
            'h1_pred': {str(c): None if r['gain_h1'] is None else round(r['gain_h1'], 4) for c, r in sorted(sel.items())},
            'need': {str(c): r['need_reserve'] for c, r in sorted(sel.items())},
            'fom_pred': {str(c): None if r['fom'] is None else round(r['fom'], 3) for c, r in sorted(sel.items())},
            'fom_worst': round(min(foms), 3) if foms else None, 'reserve': reserve,
            'gain_min': gain_min, 'gain_margin': gain_margin, 'p_spec_mw': p_spec_mw, 'power_code': power_code,
            'objective': OBJECTIVE}


def set_table(project, table, cfg=None):
    """Write a code table {main code: tail code} into a project's tail_r (in place; cfg updates r_lsb etc.), validated;
    returns the project."""
    tr = dict(project.get('tail_r') or {}, **(cfg or {}))
    tr['table'] = {str(int(k)): int(v) for k, v in table.items()}
    tr.pop('code', None)
    project['tail_r'] = tr
    config(project)                      # validates
    return project


def apply_table(project, table, cfg=None):
    """Adopt a selected table (the gain recovery's `apply`): set_table."""
    return set_table(project, table, cfg)


def knob():
    """Descriptor of the tail-code gain knob for the gain-recovery registry (gain-unify): a per-main-code integer
    control that trades loop gain for current. The recovery measures (H1 gain, TT power) at two tail codes of one
    main code, calls fit / select and writes the table with apply_table; the array's r_lsb_ohm is a design parameter
    (tail_r.r_lsb_ohm) set before."""
    return {'name': 'tail_r.table', 'kind': 'per_main_code', 'range': [0, 2 ** BITS - 1],
            'effect': 'tail code up -> R up -> current, power, loop gain down', 'requires': 'project.tail_r',
            'fit': fit, 'predict': predict, 'select': select_fom, 'apply': apply_table,
            'measure': 'H1 loop gain (gm*Z21 at the H1 HB frequency) and TT power/PN per (main, tail) code',
            'pvt': 'one table for every condition: chosen from TT/H1, never re-tuned at a corner'}


# ----------------------------------------------------------------------------------------------- gain-recovery stage
# The tail-code knob in the gain recovery (docs/METHODS.md, rule docs/RULES.md "Tail resistor
# array"): autosize._tail_stage measures, per evaluated main code, the H1 loop gain at two tail codes (MEASURE_TAILS)
# and the TT band-center power at the same two, fits the model above, chooses the LSB and the table (choose), writes
# it (apply_table) and verifies the design with HB, loop gain and the PVT design points (H1 at every evaluated code).
MEASURE_TAILS = (0, 2 ** BITS - 1)   # the two tail codes measured per main code (interpolation over the whole range)
GAIN_MARGIN = 0.03                   # select: H1 >= 2.5 x (1 + margin) (tunable; cell tail_r_gain_margin)
DROP_FRAC = 0.15                     # a-priori LSB (first measurement only, the fit replaces it): the stack drop
                                     # I x R(top code) = this x VDD at the design current (tunable)
LSB_RANGE = (0.5, 2.0)               # choose: every 0.05 ohm grid LSB within this x the measured one is evaluated (the model
                                     # is in ohms: free to evaluate)
FOM_TIE_DB = 0.1                     # choose: worst-code predicted FoM within this ties
CANDIDATES_KEPT = 12                 # choose: candidates kept in the record (best first)
OBJECTIVE = ('fom: every code H1 >= need_at x (1 + RESERVE), band-center TT power <= spec; per '
             'code the best predicted FoM (-PN - 10 log P) where a PN model exists, else the largest feasible tail code; '
             'LSB: no conflict, worst-code FoM (0.1 dB ties), lower band-center power, smaller LSB change')
R_LSB_MIN = 0.5                      # ohm: lower bound for the sizing search
EXTRAP_MARGIN = 0.03                 # select: the H1 margin grows by this per measured span beyond the measured top stack
                                     # (tunable method parameter: extrapolation is penalized, not forbidden)
EXTRAP_TRUST = 1.25                  # choose: a top stack up to this x the measured one (+ the 0.05 ohm grid) is trusted
EXTRAP_MAX = 2.0                     # choose: beyond this x the measured top stack ranked last (tunable)
R0_FRAC = 0.5                        # a-priori stack resistance that halves the core current: R0 = this x VDD / I (prior
                                     # of the balance LSB only; the fit of the measured points replaces it; tunable)
BALANCE_DROP_MAX = 1.0               # balance prior: the top stack at most R0 (the core current at most halved)


def attachment(family, variant):
    """(sides, None) of a structure that declares a tail-resistor attachment (electrical.tail_r), else (None, reason)."""
    try:
        return sorted(sides(family, variant)), None
    except (ValueError, KeyError, OSError) as exc:
        return None, str(exc)[:200]


def auto_stage(family, variant):
    """False when the structure offers the array as a designer option only (design_recipe.tail_r.auto_stage false,
    e.g. the Class-B reference baseline): autosize then does not add the tail-code stage by itself."""
    from .catalog import recipe
    try:
        rec = recipe(family, variant).get('tail_r') or {}
    except (ValueError, KeyError, OSError):
        return True
    return rec.get('auto_stage', True) is not False


DEFAULT_R_LSB_OHM = 10.0            # LSB the Design page / `project-edit --set tail_r=on` starts from (edit it)


def supported(family, variant):
    """(True, note) when the structure's pack declares a tail attach point (electrical.tail_r, not refused), else
    (False, reason): the Design page shows the tail-resistor checkbox only for supported structures."""
    from .catalog import electrical
    try:
        rec = electrical(family, variant)['tail_r']
    except (ValueError, KeyError, OSError) as exc:
        return False, str(exc)[:200]
    if not rec:
        return False, 'the structure declares no tail attach point'
    if rec.get('refused'):
        return False, str(rec['refused'])
    return True, str(rec.get('note', ''))


def drop_tail_scaling(project):
    """Remove the tail-array sizing (array_scaling.tail_array) of a project; drop an emptied array_scaling."""
    scaling = project.get('array_scaling')
    if isinstance(scaling, dict) and MODULE in scaling:
        scaling.pop(MODULE, None)
        if not scaling:
            project.pop('array_scaling', None)
    return project


def set_option(project, value):
    """Turn the tail-resistor array on, off or edit it (`project-edit --set tail_r=...`, the Design page checkbox).

    ``value``: None / False / "off" / {} disables the array (and drops array_scaling.tail_array); True / "on" enables
    it with the default LSB (keeps an existing configuration); a dict replaces the option (validated by config()).
    Enabling needs a structure whose pack declares a tail attach point. Returns the project."""
    if isinstance(value, str) and value.strip().lower() in ('off', 'false', 'no', 'none', 'null', '0', ''):
        value = None
    if value in (None, False, {}):
        project.pop('tail_r', None)
        return drop_tail_scaling(project)
    if value is True or (isinstance(value, str) and value.strip().lower() in ('on', 'true', 'yes', '1')):
        value = dict(project.get('tail_r') or {}) or {'r_lsb_ohm': DEFAULT_R_LSB_OHM}
    if not isinstance(value, dict):
        raise ValueError('tail_r expects on | off | a JSON object {"r_lsb_ohm": ..., "style": ...}, got %r' % (value,))
    ok, why = supported(project.get('family'), project.get('variant'))
    if not ok:
        raise ValueError('%s/%s has no tail resistor array: %s' % (project.get('family'), project.get('variant'), why))
    config({'tail_r': value})
    project['tail_r'] = dict(value)
    return project


def set_field(project, field, value):
    """Set one key of the tail_r option (`--set tail_r.r_lsb_ohm=12`); enables the array when it is off."""
    cur = dict(project.get('tail_r') or {'r_lsb_ohm': DEFAULT_R_LSB_OHM})
    if value is None:
        cur.pop(field, None)
    else:
        cur[field] = value
    return set_option(project, cur)


def enabled(cell):
    """The cell lets the gain recovery use the tail-code knob: cell option tail_r (default on; False / 'off' turns it
    off, `launch autosize --no-tail-r`)."""
    v = (cell or {}).get('tail_r', True)
    if isinstance(v, str):
        v = v.strip().lower() not in ('0', 'false', 'no', 'off', '')
    return bool(v)


def r_lsb_prior(vdd, p_mw, n_sides, frac=DROP_FRAC):
    """A-priori LSB (ohm): the whole stack at the top code drops frac x VDD at the current P / VDD, shared by the sides,
    7 units per side; on a 0.05 ohm grid, at least R_LSB_MIN."""
    i = float(p_mw) * 1e-3 / float(vdd)
    r_top = frac * float(vdd) / max(i, 1e-6)
    r = r_top / max(1, int(n_sides)) / (2 ** BITS - 1)
    return max(R_LSB_MIN, round(r / 0.05) * 0.05)


def r_lsb_balance(vdd, p_mw, n_sides, g_rich, need, exp_array=0.5, frac=R0_FRAC):
    """A-priori LSB (ohm) of the balanced table (the code with the most H1 gain uses the top code,
    tighter codes smaller ones): the stack at the top code that brings the richest code's H1 `g_rich` (tail code 0)
    down to `need`, with H1 ~ P^exp_array along the array and the core current I = I0 / (1 + R / R0), R0 = frac x VDD /
    I0; at most BALANCE_DROP_MAX x R0. None when the richest code has no excess."""
    if not (isinstance(g_rich, (int, float)) and need and g_rich > need):
        return None
    i0 = float(p_mw) * 1e-3 / float(vdd)
    r0 = frac * float(vdd) / max(i0, 1e-6)
    r_top = min(r0 * ((g_rich / need) ** (1.0 / exp_array) - 1.0), BALANCE_DROP_MAX * r0)
    r = r_top / max(1, int(n_sides)) / (2 ** BITS - 1)
    return max(R_LSB_MIN, round(r / 0.05) * 0.05)


def code_map(cfg, bits):
    """Tail code of every main code 0 .. 2^bits - 1 (the table expanded, as generated)."""
    return {str(c): code_at(cfg, c) for c in range(2 ** int(bits))}


def summary(project):
    """Record of a project's array for the design records (autosize.json, freeze, step context, diagnosis, delivery):
    style, LSB, the table and its expansion over every main code, the sides. None without the array."""
    cfg = config(project) if isinstance(project, dict) else None
    if cfg is None:
        return None
    bits = int(((project.get('registers') or {}).get('main') or {}).get('bits', 4))
    out = {'style': cfg['style'], 'r_lsb_ohm': cfg['r_lsb_ohm'], 'r_lsb_ohm_p': cfg['r_lsb_ohm_p'], 'table': cfg['table'],
           'code': None if cfg['table'] else cfg['code'], 'code_map': code_map(cfg, bits),
           'rule': 'one tail code per main code (rounded linear between the table points), the same at every PVT condition'}
    side, _ = attachment(project.get('family'), project.get('variant'))
    if side:
        out['sides'] = side
    return out


def clipped(model, table, cfg, need):
    """Main codes of a table that sit at the top tail code although their predicted H1 gain would allow one more unit
    (the range, not the gain, limits them: their excess is not traded). `need` is a number or a
    function of the stack R (need_at)."""
    m = (model.get('cond') or {}).get('H1') or {}
    if m.get('bG') is None:
        return []
    top = 2 ** BITS - 1
    full = dict(model.get('cfg') or {}, **cfg)
    r_top = stack_r(full, top, 'H1')
    r_next = r_top + stack_r(full, 1, 'H1') - stack_r(full, 0, 'H1')     # one more unit
    nd = need(r_next) if callable(need) else need
    out = []
    for c, t in table.items():
        if int(t) != top:
            continue
        g = predict(model, int(c), top, 'H1', cfg).get('gain')
        if g is not None and g * gain_factor(m, r_next) / gain_factor(m, r_top) >= nd:
            out.append(int(c))
    return sorted(out)


def balance_lsbs(model, codes, cfg, need):
    """LSBs (0.05 ohm grid, floor and ceil) at which a code's H1 gain limit falls exactly on a tail code k = 1..7: k = 7
    for the code with the most gain is the smallest LSB with no clipped code; the others place a code's limit (the band
    center's: its power) on a step instead of between two. The N/P LSB ratio of cfg is kept; the stack is linear in
    the LSB (switches included)."""
    m = (model.get('cond') or {}).get('H1') or {}
    if m.get('bG') is None:
        return []
    full = dict(model.get('cfg') or {}, **cfg)
    r0 = float(full['r_lsb_ohm'])
    ratio = float(full.get('r_lsb_ohm_p', r0)) / r0
    out = set()
    for c in codes:
        g0 = _interp(m.get('G0') or {}, int(c))
        if g0 is None or g0 <= need:
            continue
        r_lim = r_for_gain(m, need / g0)
        if r_lim is None:
            continue
        for t in range(1, 2 ** BITS):
            per_lsb = stack_r(dict(full, r_lsb_ohm=1.0, r_lsb_ohm_p=ratio), t, 'H1')
            if not per_lsb:
                continue
            r = r_lim / per_lsb
            for v in (math.floor(r / 0.05) * 0.05, math.ceil(r / 0.05) * 0.05):
                if v >= R_LSB_MIN:
                    out.add(round(v, 4))
    return sorted(out)


def lsb_candidates(r0, rp0, model, codes, cfg, need, lo=None, hi=None):
    """Candidate LSBs (N side, ohm) of choose: every value of the 0.05 ohm grid in [LSB_RANGE[0], LSB_RANGE[1]] x the
    measured LSB (at least R_LSB_MIN) and the balance LSBs (balance_lsbs). The model is in ohms, so each is evaluated
    without a measurement; the N/P ratio of cfg is kept."""
    lo = max(R_LSB_MIN, r0 * (LSB_RANGE[0] if lo is None else lo))
    hi = r0 * (LSB_RANGE[1] if hi is None else hi)
    out = set()
    k = int(math.ceil(lo / 0.05 - 1e-9))
    while k * 0.05 <= hi + 1e-9:
        out.add(round(k * 0.05, 4))
        k += 1
    for v in balance_lsbs(model, codes, cfg, need):
        out.add(round(v, 4))
    return sorted(out)


def choose(model, codes, cfg, gain_min=2.5, gain_margin=GAIN_MARGIN, p_spec_mw=None, power_code=None, pn_max=None,
           lsbs=None, reserve=RESERVE):
    """Table and LSB from a fitted model: select_fom for
    every candidate LSB (lsb_candidates: the whole 0.05 ohm grid within 0.5-2 x the measured LSB and the balance LSBs;
    `lsbs` overrides). Ranking: (1) no conflict and the top stack used within EXTRAP_MAX x the measured one (with
    conflicts left: fewest, then the largest worst-code H1 margin); (2) the
    worst code's predicted FoM (FOM_TIE_DB ties; only where a PN model exists); (3) the lower predicted band-center TT
    power (1 % of spec resolution); (4) the smaller LSB change.
    Returns the select_fom record with 'r_lsb_ohm', 'r_lsb_ohm_p', 'factor', 'p_center_pred_mw', 'clipped',
    'extrapolated', 'candidates' (the best CANDIDATES_KEPT) and 'candidates_evaluated'."""
    r0 = float(cfg['r_lsb_ohm'])
    rp0 = float(cfg.get('r_lsb_ohm_p', r0))
    need = gain_min * (1 + gain_margin)
    meas = dict(cfg, r_lsb_ohm=r0, r_lsb_ohm_p=rp0)
    r_meas = stack_r(meas, max(MEASURE_TAILS), 'H1')
    r_lo = stack_r(meas, min(MEASURE_TAILS), 'H1')
    grid = stack_r(dict(cfg, r_lsb_ohm=0.05, r_lsb_ohm_p=0.05), max(MEASURE_TAILS), 'H1')
    cands = []
    for r in (lsbs if lsbs is not None else lsb_candidates(r0, rp0, model, codes, cfg, need * (1 + reserve))):
        over = {'r_lsb_ohm': round(r, 4), 'r_lsb_ohm_p': max(R_LSB_MIN, round(rp0 * r / r0 / 0.05) * 0.05),
                'sides': cfg.get('sides')}
        sel = select_fom(model, codes, gain_min=gain_min, gain_margin=gain_margin, p_spec_mw=p_spec_mw,
                         power_code=power_code, pn_max=pn_max, cfg=over, r_meas=r_meas, r_lo=r_lo, reserve=reserve)
        sel.pop('rows', None)
        sel.update(r_lsb_ohm=over['r_lsb_ohm'], r_lsb_ohm_p=over['r_lsb_ohm_p'], factor=round(r / r0, 4))
        pc = None
        if power_code is not None and str(int(power_code)) in sel['table']:
            pc = predict(model, power_code, int(sel['table'][str(int(power_code))]), 'TT', over).get('p_mw')
        sel['p_center_pred_mw'] = None if pc is None else round(pc, 4)
        r_used = max(stack_r(dict(cfg, **over), int(t), 'H1') for t in sel['table'].values())
        sel['extrapolated'] = r_used > EXTRAP_TRUST * r_meas + grid + 1e-9
        sel['beyond_max'] = r_used > EXTRAP_MAX * r_meas + grid + 1e-9
        sel['clipped'] = clipped(model, sel['table'], over, lambda rr: need_at(gain_min, gain_margin, rr, r_meas) * (1 + reserve))
        cands.append(sel)
    if not cands:
        raise ValueError('tailres.choose: no candidate LSB')

    def ok(s_):
        return not s_['conflicts'] and not s_['beyond_max']
    pool = [s_ for s_ in cands if ok(s_)] or [s_ for s_ in cands if not s_['beyond_max']] or cands
    f_best = max((s_['fom_worst'] for s_ in pool if s_['fom_worst'] is not None), default=None)
    ref = float(p_spec_mw or 1.0)

    def key(s_):
        f_ok = f_best is None or (s_['fom_worst'] is not None and s_['fom_worst'] >= f_best - FOM_TIE_DB - 1e-9)
        pc = s_['p_center_pred_mw']
        # with a conflict left (no candidate meets every constraint) the least short code first, not the least power
        worst_m = min((m for m in s_['margins'].values() if m is not None), default=-9.0) if s_['conflicts'] else 0.0
        return (ok(s_), not s_['beyond_max'], -len(s_['conflicts']), round(worst_m, 3), f_ok,
                -round(pc / ref, 2) if pc is not None else 0.0, -abs(math.log(max(s_['factor'], 1e-9))),
                s_['fom_worst'] if s_['fom_worst'] is not None else 0.0)
    ranked = sorted(cands, key=key, reverse=True)
    best = ranked[0]
    best['candidates'] = [{'r_lsb_ohm': s_['r_lsb_ohm'], 'table': s_['table'], 'fom_worst': s_['fom_worst'],
                           'margins': s_['margins'], 'conflicts': len(s_['conflicts']), 'clipped': s_['clipped'],
                           'extrapolated': s_['extrapolated'], 'beyond_max': s_['beyond_max'],
                           'p_center_pred_mw': s_['p_center_pred_mw']} for s_ in ranked[:CANDIDATES_KEPT]]
    best['candidates_evaluated'] = len(cands)
    return best


def correct(table, h1, model, cfg, need, power_code=None, p_spec_mw=None, p_meas_mw=None):
    """After the verification: a main code whose measured H1 loop gain is below `need` gets the tail code whose stack
    brings the model's gain up by need / H1 (the fitted H1 shape from the current stack), at least one code lower; a
    code already at 0 cannot be corrected. The band-center code (power_code, with p_spec_mw) is lowered only to a
    code whose TT power, predicted and scaled by the measured / predicted ratio at its current code (p_meas_mw), stays <= p_spec_mw; else it is left (reason recorded).
    Returns (new table, changes)."""
    m = (model.get('cond') or {}).get('H1') or {}
    full = dict(model.get('cfg') or {}, **cfg)
    new = {str(int(c)): int(t) for c, t in table.items()}
    changes = []
    for c, g in sorted((int(c), g) for c, g in (h1 or {}).items()):
        if not isinstance(g, (int, float)) or g >= need - 1e-9 or str(c) not in new:
            continue
        cur = new[str(c)]
        if cur <= 0:
            changes.append({'main': c, 'tail': 0, 'h1': g, 'reason': 'already at tail code 0'})
            continue
        r_cur = stack_r(full, cur, 'H1')
        t = cur - 1
        if m.get('bG') is not None:
            # the stack where the model's gain is need / H1 above its value at r_cur
            r_ok = r_for_gain(m, gain_factor(m, r_cur) * g / need)
            if r_ok is not None:
                ok = [x for x in range(cur) if stack_r(full, x, 'H1') <= r_ok + 1e-9]
                t = min(cur - 1, max(ok)) if ok else 0
        if power_code is not None and c == int(power_code) and p_spec_mw is not None:
            p_cur = predict(model, c, cur, 'TT', cfg).get('p_mw')
            scale = (float(p_meas_mw) / p_cur) if (p_meas_mw and p_cur) else 1.0
            fits = [x for x in range(t, cur) if (predict(model, c, x, 'TT', cfg).get('p_mw') or float('inf')) * scale
                    <= p_spec_mw + 1e-12]
            if not fits:
                changes.append({'main': c, 'tail': cur, 'h1': g, 'reason': 'band-center code: a lower tail code breaks '
                                'the band-center power'})
                continue
            t = min(fits)
        new[str(c)] = t
        changes.append({'main': c, 'from': cur, 'tail': t, 'h1': g})
    return new, changes


def context_record(cell, project):
    """The tail-code knob as `launch step context` and the diagnosis show it: whether the cell lets the gain recovery
    use it, the structure's attachment (or why it has none) and the current design's array (summary) or None."""
    p = project or {}
    side, why = attachment(p.get('family') or (cell or {}).get('family'), p.get('variant') or (cell or {}).get('variant'))
    out = {'knob': 'tail_r.table', 'cell_option': enabled(cell), 'attachment': side if side else None}
    if not side:
        out['not_applicable'] = why
    out['design'] = summary(p) if p.get('tail_r') else None
    return out


def stage_brief(stage):
    """Short form of the gain recovery's tail stage record (autosize._tail_stage: info['tail_r'])."""
    if not stage:
        return None
    out = {k: stage.get(k) for k in ('skipped', 'source', 'r_lsb_prior_ohm', 'sims_used') if stage.get(k) is not None}
    plan = stage.get('plan') or {}
    if plan:
        out['plan'] = {k: plan.get(k) for k in ('x', 'pred', 'base', 'need', 'target')}
    sel = stage.get('selection') or {}
    if sel:
        out['selection'] = {k: sel.get(k) for k in ('table', 'r_lsb_ohm', 'p_center_pred_mw', 'h1_pred', 'margins', 'fom_worst', 'conflicts',
                                                'clipped')}
    if stage.get('model'):
        out['model'] = {k: stage['model'].get(k) for k in ('kG_h1', 'kP_tt')}
    if stage.get('verification'):
        out['verification'] = stage['verification']
    if stage.get('ranked'):
        out['ranked'] = stage['ranked']
    return out
