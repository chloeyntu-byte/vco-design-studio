"""Switched tail-resistor array of the self-biased cores (option; docs/SCHEMATIC.md "Tail resistor
array", rule docs/RULES.md "Tail resistor array", method docs/METHODS.md).

Structures without a tail/top current source (Murphy NMOS/CMOS, Lim inverse-F, Guo wideband, Du auto-tracking, Hegazi
voltage-biased) get an optional resistor array (3 bits by default) in series with the core sources: NMOS sources ->
array -> VSS, PMOS sources -> array -> VDD (CMOS: both, same code); Hegazi voltage: below the tail inductor. No bypass
capacitor: the array sits directly between the sources and the rail, so it also degenerates the RF / 2f
currents that return through the sources (docs/METHODS.md). Hegazi tail/top have a current source and refuse it.

Project option (absent = the old circuit, graph_hash unchanged)::

    "tail_r": {"r_lsb_ohm": 8.0,              # LSB (unit) resistance per side, TT 27 C target (required)
               "bits": 3,                      # 1..5 (default 3; the automatic design works with 3)
               "style": "binary",              # binary (segments of 1/2/4 units, default) | thermometer (7 units)
               "code": 0,                      # fixed code 0..2^bits-1 when no table
               "table": {"0": 0, "8": 3, "15": 6},   # main code -> tail code (rounded linear between points)
               "r_lsb_ohm_p": 8.0,             # PMOS side LSB (default r_lsb_ohm)
               "ron_frac": 0.8,                # bypass switch Ron (TT) as a fraction of r_lsb_ohm; one size for every bit
                                               # (parallel: of the branch's own resistance, default 0.2)
               "res_w_um": 4.0}                # strip width of the unit resistor (default: the widest legal strip)

``"connection"`` selects the circuit of the array:

* ``series`` (no key: every project written before the option): the segments are in series, each bypassed by its
  switch. Code k means k LSB units in series (R = k * r_lsb); code 0 bypasses every segment.
* ``parallel`` (what a new array gets): one resistor in series with one switch per bit, all branches in parallel
  between the source node and the rail. The resistor is at the source node and the switch at the rail (NMOS side:
  resistor on top, switch to ground; PMOS side: switch to the supply on top, resistor below). Branch k has 2^k times
  the conductance of the LSB branch, so with 3 bits R(code) = r_lsb / (7 - code): code 0 turns every branch on
  (smallest R), code 6 leaves the LSB branch alone (R = r_lsb), code 7 opens the source path and is refused. A control bit at 1 means
  "branch off", so in both connections a higher code is a larger resistance.

Register `tail`
(graph['registers'], registers.json) with pins TAIL_B2..B0 (v1: tail_B2..B0); a thermometer array has seven pins
TAIL_B6..B0 driven with the decoded code (decoder outside the VCO, like the bank register bits).
"""
from __future__ import annotations

import copy
import math
import re

from . import array_scaling, pdkparams, resistors
from . import modules
from .common import optional

BITS = 3                  # of a project without tail_r.bits, and of the automatic design
BITS_RANGE = (1, 5)
STYLES = ('binary', 'thermometer')
CONNECTIONS = ('parallel', 'series')
LEGACY_CONNECTION = 'series'     # a tail_r without the key: the circuit it was designed with
DEFAULT_RON_FRAC = 0.8    # design rule: much smaller switches, coarse steps accepted, still monotone (Ron < r_lsb)
# triode on-resistance x total width at full gate drive (ohm um), TT 27 C. A binding states the values of its PDK as
# ``switch_ron_ohm_um`` {nmos, pmos}; without them the order-of-magnitude placeholder below sizes the switches (a
# generic short-channel figure, not a property of any particular process: state your own).
PARALLEL_RON_FRAC = 0.2          # the switch is in series with its branch: a small part of the branch resistance
RON_OHM_UM = {None: {'nmos': 700.0, 'pmos': 1500.0}}
SWITCH_FINGER_W = 5e-6
MAX_SWITCH_W = 4e-3
DEFAULT_LINK_F = 2e-12   # source link capacitor of a structure that declares one: a design parameter (tail_r.link_c_f or
                         # the structure pack sets it)
NETS = {'n': 'SN', 'p': 'SP'}
MODULE = 'tail_array'
ROLE = 'tail_resistor_bank'     # module role of TR_N / TR_P (layout placement key)


def config(project):
    """Normalized tail_r option of a project, or None (option absent)."""
    raw = project.get('tail_r') if isinstance(project, dict) else None
    if raw in (None, {}, False):
        return None
    if not isinstance(raw, dict):
        raise ValueError('tail_r must be an object, got %r' % (raw,))
    known = {'connection', 'r_lsb_ohm', 'r_lsb_ohm_p', 'style', 'code', 'table', 'ron_frac', 'link_c_f', 'bits', 'switch_w_um',
             'res_w_um', 'resistor'}
    extra = set(raw) - known
    if extra:
        raise ValueError('tail_r has unknown keys %s' % sorted(extra))
    bits = raw.get('bits', BITS)
    if isinstance(bits, bool) or not isinstance(bits, (int, float)) or bits != int(bits) \
            or not BITS_RANGE[0] <= bits <= BITS_RANGE[1]:
        raise ValueError('tail_r.bits must be a whole number %d..%d, got %r' % (*BITS_RANGE, raw.get('bits')))
    bits = int(bits)
    style = raw.get('style', 'binary')
    if style not in STYLES:
        raise ValueError('tail_r.style must be one of %s, got %r' % ('|'.join(STYLES), style))
    connection = raw.get('connection', LEGACY_CONNECTION)
    if connection not in CONNECTIONS:
        raise ValueError('tail_r.connection must be one of %s, got %r' % ('|'.join(CONNECTIONS), connection))
    r = float(raw.get('r_lsb_ohm', 0) or 0)
    if not (math.isfinite(r) and r > 0):
        raise ValueError('tail_r.r_lsb_ohm must be a positive resistance (ohm)')
    rp = float(raw.get('r_lsb_ohm_p', r))
    if not (math.isfinite(rp) and rp > 0):
        raise ValueError('tail_r.r_lsb_ohm_p must be positive')
    code = int(raw.get('code', 0))
    top = max_code(connection, bits)
    opens = ' (a parallel array has no branch on at code %d: the source path is open)' % (top + 1) \
        if connection == 'parallel' else ''
    if not 0 <= code <= top:
        raise ValueError('tail_r.code must be 0..%d%s' % (top, opens))
    table = raw.get('table')
    if table is not None:
        if not isinstance(table, dict) or not table:
            raise ValueError('tail_r.table must map main codes to tail codes')
        table = {str(int(k)): int(v) for k, v in table.items()}
        if any(not 0 <= v <= top for v in table.values()):
            raise ValueError('tail_r.table codes must be 0..%d%s' % (top, opens))
    frac = float(raw.get('ron_frac', PARALLEL_RON_FRAC if connection == 'parallel' else DEFAULT_RON_FRAC))
    if not 0 < frac <= 1:
        raise ValueError('tail_r.ron_frac must be in (0, 1]')
    link = raw.get('link_c_f')
    if link is not None and not (math.isfinite(float(link)) and float(link) > 0):
        raise ValueError('tail_r.link_c_f must be positive')
    sw = raw.get('switch_w_um')
    if sw is not None and not float(sw) > 0:
        raise ValueError('tail_r.switch_w_um must be positive')
    strip = raw.get('res_w_um')
    if strip is not None and not (math.isfinite(float(strip)) and float(strip) > 0):
        raise ValueError('tail_r.res_w_um must be positive')
    res = raw.get('resistor', 'auto')
    if res not in ('auto', 'res', 'res_tail'):
        raise ValueError('tail_r.resistor must be auto | res | res_tail')
    return {'bits': bits, 'connection': connection, 'style': style, 'r_lsb_ohm': r, 'r_lsb_ohm_p': rp, 'code': code, 'table': table,
            'ron_frac': frac, 'switch_w_um': float(sw) if sw is not None else None, 'resistor': res,
            'res_w_um': float(strip) if strip is not None else None,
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


def max_code(connection=LEGACY_CONNECTION, bits=BITS):
    """Highest usable code: 2^bits - 1, or one less for a parallel array (its last code turns every branch off)."""
    return 2 ** bits - (2 if connection == 'parallel' else 1)


def segments(style, bits=BITS):
    """Units per segment (the segment of control bit k): binary 1/2/4..., thermometer 2^bits - 1 of 1."""
    return [2 ** k for k in range(bits)] if style == 'binary' else [1] * (2 ** bits - 1)


def bit_values(style, code, bits=BITS):
    """Control bit values (LSB first) of a code: 1 = switch off (series: segment in the path; parallel: branch off)."""
    if style == 'binary':
        return [(code >> k) & 1 for k in range(bits)]
    return [1 if code > j else 0 for j in range(2 ** bits - 1)]


def nominal_r(cfg, code, side='n'):
    """Nominal resistor network resistance of one side at a code (None: a parallel array with every branch off)."""
    r = cfg['r_lsb_ohm_p'] if side == 'p' else cfg['r_lsb_ohm']
    count = cfg.get('bits', BITS)
    segs = segments(cfg['style'], count)
    bits = bit_values(cfg['style'], code, count)
    if cfg.get('connection') == 'parallel':
        on = sum(n for n, b in zip(segs, bits) if not b)
        return r / on if on else None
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
    segs = segments(cfg['style'], cfg['bits'])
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
    if cfg['connection'] == 'parallel':
        insts = _branches(name, side, binding, unit, r_lsb, scaling, sw_slot, {'res': res_role, 'switch': sw_role}, segs,
                          lambda n: _switch_geometry(min(MAX_SWITCH_W, total_w * n), sw_device, grid), fitted)
        segs = ()                       # no chain
    for k, n_units in enumerate(segs):
        bottom = 'R' if k == len(segs) - 1 else 'SEG%d' % (k + 1)
        a = top
        sample = {'name': 'R%d_0' % k, 'role': 'res', 'parameters': dict(unit), 'layout_role': 'res_tail'}
        if res_role != 'res':
            sample['binding_role'] = res_role
        array_scaling.set_second_base(sample, binding, MODULE, 'res', res_edit)
        edit = res_edit if res_edit.param else array_scaling.automatic_setting(
            sample, binding, MODULE, 'res', ('l', 'r', 'segments', 'w', 'm'), res_edit.second)
        copies = 1 if combine else n_units
        if edit:
            copies *= array_scaling.set_unit(sample, binding, MODULE, 'res', edit,
                                             array_scaling.bit_factor(n_units, 'res', edit, True) if combine else 1,
                                             name, k, chain=True)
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
        array_scaling.set_second_base(switch, binding, MODULE, sw_slot, sw_edit)
        edit = sw_edit if sw_edit.param else array_scaling.automatic_setting(
            switch, binding, MODULE, sw_slot, ('nf', 'nfin', 'w', 'm'), sw_edit.second)
        if edit:
            array_scaling.set_unit(switch, binding, MODULE, sw_slot, edit,
                                   array_scaling.bit_factor(n_units, sw_slot, edit) if sw_edit.param else 1, name, k)
        insts.append(switch)
        if side == 'n':
            insts.append({'name': 'I%d' % k, 'role': 'subckt', 'master': 'inv',
                          'nodes': {'IN': 'B%d' % k, 'OUT': 'SWG%d' % k, 'VDD': 'VDD', 'VSS': 'VSS'}, 'parameters': {},
                          'position': [4.0 * k, -4.0]})
        top = bottom
    return {'name': name, 'ports': [{'name': p, 'direction': 'inputOutput'} for p in ports], 'parameters': {},
            'instances': insts, 'kind': ROLE, 'side': side}, {'total_w_um': total_w * 1e6, **sw}


def _branches(name, side, binding, unit, r_lsb, scaling, sw_slot, roles, weights, switch_geometry, fitted):
    """Instances of a parallel array: per bit one resistor (source node S -> BR<k>) in series with one switch (BR<k> ->
    rail R). Both follow the bit weight: the resistor through its device multiplier (copies in parallel when the
    master has none) and the switch through its total width, or through the explicit first / second parameters."""
    mos = 'nmos' if side == 'n' else 'pmos'
    res_edit = scaling.get('res', array_scaling.Setting())
    sw_edit = scaling.get(sw_slot, array_scaling.Setting())
    insts = []
    for k, weight in enumerate(weights):
        middle = 'BR%d' % k
        sample = {'name': 'R%d_0' % k, 'role': 'res', 'parameters': dict(unit), 'layout_role': 'res_tail'}
        if roles['res'] != 'res':
            sample['binding_role'] = roles['res']
        array_scaling.set_second_base(sample, binding, MODULE, 'res', res_edit)
        copies = 1
        if res_edit.param:
            array_scaling.set_unit(sample, binding, MODULE, 'res', res_edit,
                                   array_scaling.bit_factor(weight, 'res', res_edit), name, k)
        else:
            edit = array_scaling.automatic_setting(sample, binding, MODULE, 'res', ('l', 'r', 'segments', 'w', 'm'),
                                                   res_edit.second)
            if edit:
                array_scaling.set_unit(sample, binding, MODULE, 'res', edit, 1, name, k)
            multiplier = array_scaling.device_options(sample, binding, 'res', MODULE).get('m')
            if multiplier and array_scaling._in_range(multiplier[1] * weight,
                                                      array_scaling.bounds(sample, binding, 'm', multiplier[0])):
                sample['parameters']['m'] = multiplier[1] * weight
            else:
                copies = weight
            if not edit and ('r' in unit or fitted):
                sample['r_ohm'] = r_lsb / (weight / copies)
        for j in range(copies):
            insts.append(dict(copy.deepcopy(sample), name='R%d_%d' % (k, j), nodes={'p': 'S', 'n': middle},
                              position=[4.0 * k, 2.0 * j]))
        switch = {'name': 'MSW%d' % k, 'role': mos,
                  'nodes': {'d': middle, 'g': 'SWG%d' % k if side == 'n' else 'B%d' % k, 's': 'R',
                            'b': 'VSS' if side == 'n' else 'VDD'},
                  'parameters': switch_geometry(1 if sw_edit.param else weight), 'position': [4.0 * k, -2.0],
                  'layout_role': 'tail_switch'}
        if roles['switch'] != mos:
            switch['binding_role'] = roles['switch']
        array_scaling.set_second_base(switch, binding, MODULE, sw_slot, sw_edit)
        edit = sw_edit if sw_edit.param else array_scaling.automatic_setting(
            switch, binding, MODULE, sw_slot, ('nf', 'nfin', 'w', 'm'), sw_edit.second)
        if edit:
            array_scaling.set_unit(switch, binding, MODULE, sw_slot, edit,
                                   array_scaling.bit_factor(weight, sw_slot, edit) if sw_edit.param else 1, name, k)
        insts.append(switch)
        if side == 'n':
            insts.append({'name': 'I%d' % k, 'role': 'subckt', 'master': 'inv',
                          'nodes': {'IN': 'B%d' % k, 'OUT': 'SWG%d' % k, 'VDD': 'VDD', 'VSS': 'VSS'}, 'parameters': {},
                          'position': [4.0 * k, -4.0]})
    return insts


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
    """Per-side resistor LSB and network resistance of every code, from the realized graph (a parallel array with every
    branch off: infinity)."""
    record = graph.get('tail_r')
    if not record:
        return {}
    cells = {cell['name']: cell for cell in graph['subcircuits']}
    parallel = record.get('connection') == 'parallel'
    roles = binding['roles']
    result = {}
    for side, data in record['sides'].items():
        resistances = [0.0] * len(segments(record['style'], record['bits']))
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
                    # parallel: conductance of the branch (copies of its resistor are in parallel)
                    resistances[bit] += 1 / ohms if parallel else ohms
                    sources.add(source)
                    if bit == 0:
                        lsb_sources.add(source)
        codes = []
        for code in range(2 ** record['bits']):
            bits = bit_values(record['style'], code, record['bits'])
            series = [r for r, bit in zip(resistances, bits) if bool(bit) != parallel]
            total = None if None in series else sum(series)
            codes.append(total if not parallel or total is None else 1 / total if total else math.inf)
        lsb = resistances[0]
        result[side] = {'lsb_ohm': 1 / lsb if parallel and lsb else lsb, 'code_ohm': codes,
                        'bit_ohm': [1 / r if parallel and r else r for r in resistances], 'sources': sorted(sources), 'lsb_sources': sorted(lsb_sources)}
    return result


def switch_ohms(cell, binding):
    """On-resistance of the switch of every bit (LSB first) from the measured figure of the binding
    (``switch_ron_ohm_um``: triode, full gate drive, TT 27 C), or None when the binding states none."""
    ron = (binding or {}).get('switch_ron_ohm_um') or {}
    out = {}
    for inst in cell['instances']:
        match = re.fullmatch(r'MSW(\d+)', inst['name'])
        if match:
            par, figure = inst['parameters'], ron.get(inst['role'])
            width = par.get('w', 0) * par.get('nf', 1) * par.get('m', 1) * 1e6
            out[int(match[1])] = float(figure) / width if figure and width else None
    return [out[k] for k in sorted(out)] if out and None not in out.values() else None


def total_ohms(record, bit_ohm, switch_ohm, code):
    """Resistance of one side at a code with its switches (no wiring): parallel branches of resistor + switch, or series
    segments bridged by their switch. None when a part is unknown."""
    if switch_ohm is None or None in bit_ohm:
        return None
    bits = bit_values(record['style'], code, record['bits'])
    if record.get('connection') == 'parallel':
        return 1 / sum(1 / (r + s) for r, s, off in zip(bit_ohm, switch_ohm, bits) if not off)
    return sum(r if up else r * s / (r + s) for r, s, up in zip(bit_ohm, switch_ohm, bits))


def layout_facts(graph, binding, aliases=None):
    """The arrays of a design for a layout generator (``tail_arrays`` of packaged.json), one entry per side: which
    instances make which bit, how the bits are connected, and the resistance of every code. ``aliases``: {control pin of
    the graph: port name of the exported cell}. ``r_device_ohm`` is the resistors alone, ``r_total_ohm`` adds the switches
    at the conditions of ``r_total_at`` (null without a measured switch figure); neither holds any wiring."""
    record = graph.get('tail_r')
    if not record:
        return []
    aliases = aliases or {}
    cells = {cell['name']: cell for cell in graph['subcircuits']}
    top = {inst['master']: inst for inst in graph['instances'] if inst['role'] == 'subckt'}
    connection = record.get('connection', LEGACY_CONNECTION)
    weights, values = segments(record['style'], record['bits']), estimate(graph, binding)
    out = []
    for side, data in sorted(record['sides'].items()):
        cell, inst = cells[data['cell']], top[data['cell']]
        bits = []
        for k, weight in enumerate(weights):
            own = {role: [i['name'] for i in cell['instances'] if i['name'].startswith(prefix + str(k) + tail)]
                   for role, prefix, tail in (('resistors', 'R', '_'), ('switches', 'MSW', ''), ('drivers', 'I', ''))}
            pin = inst['nodes']['B%d' % k]
            bits.append(dict(bit=k, weight=weight, pin='B%d' % k, control=aliases.get(pin, pin), **own))
        usable = record.get('max_code', 2 ** record['bits'] - 1)
        switch = switch_ohms(cell, binding)
        codes = [{'code': code, 'control': bit_values(record['style'], code, record['bits']),
                  'r_target_ohm': nominal_r({'style': record['style'], 'bits': record['bits'], 'connection': connection, 'r_lsb_ohm': data['r_lsb_ohm'],
                                             'r_lsb_ohm_p': data['r_lsb_ohm']}, code, side),
                  'r_device_ohm': values[side]['code_ohm'][code],
                  'r_total_ohm': total_ohms(record, values[side]['bit_ohm'], switch, code)}
                 for code in range(usable + 1)]
        out.append({'module': inst['name'], 'cell': data['cell'], 'side': side, 'connection': connection,
                    'encoding': record['style'], 'bits': bits, 'source_net': data['net'], 'rail': data['rail'],
                    'driver_supply': inst['nodes'].get('VDD'), 'source_terminals': list(data['moved']),
                    'control_one': 'branch off' if connection == 'parallel' else 'segment in the path',
                    'max_code': usable, 'r_total_at': {'process': 'tt', 'temp_c': 27, 'switch': 'binding switch_ron_ohm_um'}
                    if switch else None, 'codes': codes})
    return out


def unit_geometry(binding, r_lsb, role_name, width=None):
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
    if width is not None:
        if not wmin * (1 - 1e-9) <= width <= wmax * (1 + 1e-9):
            raise ValueError('tail_r.res_w_um: %g um is outside the %g..%g um of %s' % (width * 1e6, wmin * 1e6, wmax * 1e6, role_name))
        wmin = wmax = width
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
    bit_count = len(segments(cfg['style'], cfg['bits']))
    pins = [bit_name('tail', k, g) for k in range(bit_count - 1, -1, -1)]
    top = {i['name']: i for i in g['instances']}
    vdd_logic = 'VDDB' if any(x['name'] == 'VDDB' for x in g['ports']) else 'VDD'
    record = {'style': cfg['style'], 'bits': cfg['bits'], 'control_pins': pins, 'code': code, 'main_code': main_code,
              'table': cfg['table'], 'resistor_role': res_role, 'sides': {}}
    if cfg['connection'] != LEGACY_CONNECTION:
        record.update(connection=cfg['connection'], max_code=max_code(cfg['connection'], cfg['bits']))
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
        unit = unit_geometry(binding, r_lsb, res_role, cfg['res_w_um'] and cfg['res_w_um'] * 1e-6)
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
                                 'units': sum(segments(cfg['style'], cfg['bits'])), 'unit': unit}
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
    reg = {'name': 'tail', 'bits': bit_count, 'code_bits': cfg['bits'], 'role': 'tail_resistor',
           'style': cfg['style'], 'default': code, 'controllable': True, 'active_level': 'high',
           'pins_msb_first': pins, 'table': cfg['table']}
    if cfg['connection'] != LEGACY_CONNECTION:
        reg.update(connection=cfg['connection'], max_code=max_code(cfg['connection'], cfg['bits']))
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


def set_table(project, table, cfg=None):
    """Write a code table {main code: tail code} into a project's tail_r (in place; cfg updates r_lsb etc.), validated;
    returns the project."""
    tr = dict(project.get('tail_r') or {}, **(cfg or {}))
    tr['table'] = {str(int(k)): int(v) for k, v in table.items()}
    tr.pop('code', None)
    project['tail_r'] = tr
    config(project)                      # validates
    return project


def attachment(family, variant):
    """(sides, None) of a structure that declares a tail-resistor attachment (electrical.tail_r), else (None, reason)."""
    try:
        return sorted(sides(family, variant)), None
    except (ValueError, KeyError, OSError) as exc:
        return None, str(exc)[:200]


DEFAULT_R_LSB_OHM = 10.0            # LSB of a series array written without one
# what the Design page / `project-edit --set tail_r=on` starts from (edit it): 10 ohm at code 0 to 70 ohm at code 6
NEW_ARRAY = {'connection': 'parallel', 'r_lsb_ohm': 70.0}


def new_array(connection):
    """The option a new array of ``connection`` starts from."""
    return dict(NEW_ARRAY) if connection == 'parallel' else {'r_lsb_ohm': DEFAULT_R_LSB_OHM}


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
        value = dict(project.get('tail_r') or {}) or dict(NEW_ARRAY)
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
    cur = dict(project.get('tail_r') or NEW_ARRAY)
    if value is None:
        cur.pop(field, None)
    else:
        cur[field] = value
    return set_option(project, cur)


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
           **({'bits': cfg['bits']} if cfg['bits'] != BITS else {}),
           **({'connection': cfg['connection'], 'max_code': max_code(cfg['connection'], cfg['bits'])}
              if cfg['connection'] != LEGACY_CONNECTION else {}),
           'rule': 'one tail code per main code (rounded linear between the table points), the same at every PVT condition'}
    side, _ = attachment(project.get('family'), project.get('variant'))
    if side:
        out['sides'] = side
    return out


# ------------------------------------------------------------------------------------------ automatic design side
# The tail-code selection and the gain-recovery stage live in tailsel.py (automatic design). Their names stay readable
# here; the module is only imported on first use, so this file works without it.
_MOVED = frozenset('''
RESERVE stack_r _lin _hyper_h fit _interp gain_factor r_for_gain predict need_at select fom_pred select_fom
apply_table knob MEASURE_TAILS GAIN_MARGIN DROP_FRAC LSB_RANGE FOM_TIE_DB CANDIDATES_KEPT OBJECTIVE R_LSB_MIN
EXTRAP_MARGIN EXTRAP_TRUST EXTRAP_MAX R0_FRAC BALANCE_DROP_MAX auto_stage enabled r_lsb_prior r_lsb_balance
clipped balance_lsbs lsb_candidates choose correct context_record stage_brief
'''.split())


def __getattr__(name):
    if name not in _MOVED:
        raise AttributeError('module %r has no attribute %r' % (__name__, name))
    tailsel = optional('autodesign.tailsel')
    if tailsel is None:
        raise AttributeError('tailres.%s needs the automatic design system (vco_studio.autodesign.tailsel is not installed)' % name)
    return getattr(tailsel, name)
