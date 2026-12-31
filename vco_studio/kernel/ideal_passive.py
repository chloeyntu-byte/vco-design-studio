"""All-on bank capacitance and ideal winding/loss configuration."""

import math
import re
from collections import Counter

from . import array_scaling, fabrication, pdkparams

DEFAULT_Q = 15.0
CAP_ALIASES = (
    'capacitance', 'totalcapacitance', 'totalcap', 'ctotal', 'captotal', 'c', 'cap', 'cval',
    'capval', 'c0',
)
_PREFIX = {'': 1, 'm': 1e-3, 'u': 1e-6, 'n': 1e-9, 'p': 1e-12, 'f': 1e-15, 'a': 1e-18}


def _alias(name):
    return re.sub(r'[^a-z0-9]', '', str(name).lower())


def capacitance_f(raw, units=''):
    """Parse a numeric capacitance in farads or with a capacitance/SI suffix."""
    match = re.fullmatch(r'([+]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?)\s*([a-zµμ]*)',
                         str(raw).strip(), re.I)
    if not match:
        return None
    number, suffix = match.groups()
    suffix = (suffix or str(units or '').strip()).lower().replace('µ', 'u').replace('μ', 'u')
    if suffix in ('capacitance', 'capacitancemetric', 'farad', 'farads', 'nil') or suffix == 'f' and not match[2]:
        suffix = ''
    elif suffix.endswith(('farads', 'farad')):
        suffix = suffix.split('farad', 1)[0]
    elif suffix.endswith('f') and len(suffix) > 1:
        suffix = suffix[:-1]
    elif match[2] == 'F':
        suffix = ''
    if suffix not in _PREFIX:
        return None
    value = float(number) * _PREFIX[suffix]
    return value if math.isfinite(value) and value > 0 else None


def binding_capacitance(device):
    """(per-device capacitance in F, binding/CDF parameter name), or (None, None)."""
    cdf = pdkparams.cdf_parameters(device)
    sources = (device.get('seed_parameters', {}), device.get('netlist_defaults', {}),
               device.get('defaults', {}), device, {k: info.get('default') for k, info in cdf.items()})
    names = pdkparams.table()['kinds']['mim']['params']['c']['names']
    aliases = {name: index for index, name in enumerate(dict.fromkeys((*CAP_ALIASES, *map(_alias, names))))}
    names = set().union(*(source.keys() for source in sources))
    mapped = set()
    for key in ('parameter_map', 'netlist_parameter_map'):
        mapped.update(name for canonical, name in device.get(key, {}).items() if _alias(canonical) in aliases)
    ranked = sorted((name for name in names if _alias(name) in aliases or name in mapped),
                    key=lambda name: (aliases.get(_alias(name), len(aliases)), name))
    ranked.extend(name for name, info in cdf.items()
                  if name not in ranked and _alias(info.get('prompt')) in aliases)
    for name in ranked:
        units = cdf.get(name, {}).get('units')
        for source in sources:
            value = capacitance_f(source.get(name), units if source is not sources[0] else '')
            if value is not None:
                return value, name
    return None, None


GENERIC_MIM_F_PER_M2 = 2e-3   # 2 fF/um^2, illustrative


def _cap_model(inst, binding):
    p = inst['parameters']
    multiplier = float(p.get('m', 1))
    if 'c' in p:
        return float(p['c']) * multiplier, 'Capacitance parameter'
    if fabrication.is_mom(inst):
        return fabrication.mom_value(inst), 'MOM textbook estimate'
    native = (fabrication.native_capacitor(binding) or {}).get('mom', {})
    if native and inst.get('binding_role', 'cap') == native.get('role') and {'l', 'nf'} <= p.keys():
        return fabrication.native_mom_c(p['l'], p['nf'], native) * multiplier, 'Binding MOM model'
    mim = (fabrication.rules(binding) or {}).get('fixed_cap', {})
    if {'l', 'w'} <= p.keys():
        if str(int(p.get('mimflag', 3))) in mim.get('models', {}):
            return fabrication.mim_equivalent(inst, mim), 'Binding MIM model'
        # Generic MIM density (illustrative); a binding capacitance parameter or MIM model replaces it.
        cap = GENERIC_MIM_F_PER_M2 * p['l'] * p['w']
        return cap * multiplier, 'Generic MIM estimate (2 fF/um^2)'
    return multiplier, None


def _shorts(pairs):
    roots = {}

    def root(net):
        while net in roots:
            net = roots[net]
        return net

    for a, b in pairs:
        a, b = root(a), root(b)
        if a != b:
            roots[a] = b
    return root


def _cell_capacitance(cell, devices, binding, cap_param, pdk_results=None):
    """Two-terminal equivalent with MOS channels shorted and bias resistor loading omitted."""
    import numpy as np

    root = _shorts((i['nodes']['d'], i['nodes']['s']) for i in cell['instances']
                   if i['role'] in ('nmos', 'pmos'))
    p, n = root('P'), root('N')
    edges = []
    sources = set()
    for inst in cell['instances']:
        if inst['role'] != 'cap':
            continue
        from .cdfprobe import value_for
        device = binding.get('roles', {}).get(inst.get('binding_role') or inst['role'], {})
        nominal, field = value_for(inst, device, pdk_results)
        if field:
            source = 'PDK ' + field
        else:
            vals = inst['parameters']
            nominal, source = _cap_model(inst, binding)
            reference = devices.get(inst['name'], devices.get(re.sub(r'_P\d+$', '', inst['name']), inst))
            if cap_param == 'nf' and 'nf' in vals and not fabrication.native_capacitor(binding):
                # A mapped count can be independent of the dimensions in the geometric estimate.
                default = array_scaling.device_options(reference, binding, 'cap').get('nf', ('', vals['nf']))
                nominal *= vals['nf'] / default[1]
            value, name = (None, None) if inst.get('ideal') else binding_capacitance(device)
            if value is not None and 'c' not in vals:
                ref, _ = _cap_model(reference, binding)
                ratio = nominal / ref * reference['parameters'].get('m', 1)
                nominal, source = value * ratio, 'Binding/CDF ' + name
            elif 'c' in vals and not inst.get('ideal'):
                cdf_name = device.get('parameter_map', {}).get('c')
                if cdf_name:
                    source = 'Binding/CDF ' + cdf_name
            elif source is None:
                raise ValueError('No capacitance value or model for ' + inst['name'])
        a, b = root(inst['nodes']['p']), root(inst['nodes']['n'])
        if a != b:
            edges.append((a, b, nominal))
            sources.add(source)
    if not edges or p == n:
        raise ValueError('No capacitive path across the tuning bank')
    nets = [p, n] + sorted({net for a, b, _ in edges for net in (a, b)} - {p, n})
    idx = {net: k for k, net in enumerate(nets)}
    matrix = np.zeros((len(nets), len(nets)))
    for a, b, c in edges:
        i, j = idx[a], idx[b]
        matrix[i, i] += c
        matrix[j, j] += c
        matrix[i, j] -= c
        matrix[j, i] -= c
    interior = np.linalg.lstsq(matrix[2:, 2:], -matrix[2:, 0], rcond=None)[0]
    cap = float(matrix[0, 0] + matrix[0, 2:] @ interior)
    if not cap > 0:
        raise ValueError('No capacitive path across the tuning bank')
    return cap, sources


def frequency_hz(project):
    return 1e9 * array_scaling.positive(project['parameters']['frequency_guess_ghz'], 'Frequency guess (GHz)')


def estimate(graph, project, reference=None, pdk_results=None):
    """Per-bank LSB, all-on capacitance and LC seed from a graph with canonical names."""
    byname = {cell['name']: cell for cell in graph['subcircuits']}
    reference = reference or graph
    ref_cells = {cell['name']: cell for cell in reference['subcircuits']}
    binding = project['binding']
    overrides = array_scaling.options(project)
    banks = {}
    for reg in graph['bank_style']:
        names = array_scaling.bank_cells(graph, reg)
        lsb_cell = ref_cells[array_scaling.bank_cells(reference, reg)[0]]
        devices = {i['name']: i for i in lsb_cell['instances']}
        bank = byname['CT_R3_' + reg]
        counts = Counter(i['master'] for i in bank['instances'])
        cap_param = overrides.get(array_scaling.module_for(reg), {}).get('cap', array_scaling.Setting()).param
        caps = [_cell_capacitance(byname[name], devices, binding, cap_param, pdk_results) for name in names]
        banks[reg] = {'lsb_f': caps[0][0], 'sources': sorted(caps[0][1]),
                      'all_on_sources': sorted(set().union(*(sources for _, sources in caps))),
                      'all_on_f': sum(counts[name] * cap for name, (cap, _) in zip(names, caps)),
                      **_middle(graph, reg, [cap for cap, _ in caps])}
    fixed = float(project.get('parameters', {}).get('fixed_parasitic_c_f',
                  (project.get('spec') or {}).get('fixed_parasitic_c_f', 0)))
    if not math.isfinite(fixed) or fixed < 0:
        raise ValueError('fixed_parasitic_c_f must be finite and nonnegative')
    tank, fixed_caps = _tank_capacitance(graph, banks, binding, pdk_results)
    total = tank + fixed
    if not total > 0:
        raise ValueError('No tuning bank capacitance')
    f = frequency_hz(project)
    out = {'banks': banks, 'fixed_caps_f': fixed_caps, 'fixed_parasitic_f': fixed, 'total_f': total,
           'frequency_hz': f}
    cfix = settings(project).get('cfix_f')
    if cfix is not None:
        total = cfix + banks['main']['middle_f']
        out['cfix_f'] = cfix
    return dict(out, inductance_h=1 / ((math.tau * f) ** 2 * total))


def _middle(graph, register, caps):
    """Capacitance of a bank at its middle code 2^(n-1), i.e. the largest bit alone (off bits count as zero)."""
    bits = next(int(r['bits']) for r in graph['registers'] if r['name'] == register)
    code = 2 ** (bits - 1)
    return {'middle_code': code, 'middle_f': caps[-1] if len(caps) == bits else caps[0] * code}


_AC_GROUND = re.compile(r'^(VSS|VDD|VDDB|GND|gnd!|0|vdd!|vss!)$|^(VDD|VSS)_?\w*$', re.I)


def _tank_capacitance(graph, banks, binding, pdk_results):
    """Differential capacitance across the main bank's P/N nets with every bank fully on: banks and fixed top-level
    capacitors are lumped between their nets, supplies are one AC ground, other nets float. Banks that do not load
    the main tank (e.g. a tail-node array) drop out by themselves."""
    import numpy as np

    main = next(i for i in graph['instances'] if i.get('master') == 'CT_R3_main')
    p, n = main['nodes']['P'], main['nodes']['N']
    net = lambda x: 'AC_GND' if _AC_GROUND.match(x) else x
    edges, fixed = [], {}
    for inst in graph['instances']:
        master = str(inst.get('master') or '')
        if master.startswith('CT_R3_') and master[6:] in banks:
            edges.append((net(inst['nodes']['P']), net(inst['nodes']['N']), banks[master[6:]]['all_on_f']))
        elif inst['role'] == 'cap':
            from .cdfprobe import value_for
            device = binding.get('roles', {}).get(inst.get('binding_role') or inst['role'], {})
            value, _ = value_for(inst, device, pdk_results)
            if value is None:
                if 'c' not in inst['parameters']:
                    continue
                value = float(inst['parameters']['c']) * float(inst['parameters'].get('m', 1))
            a, b = net(inst['nodes']['p']), net(inst['nodes']['n'])
            edges.append((a, b, value))
            if {a, b} <= {net(p), net(n), 'AC_GND'} and a != b:
                fixed[inst['name']] = value
    p, n = net(p), net(n)
    nets = [p, n] + sorted({x for a, b, _ in edges for x in (a, b)} - {p, n})
    idx = {x: k for k, x in enumerate(nets)}
    matrix = np.zeros((len(nets), len(nets)))
    for a, b, c in edges:
        if a == b:
            continue
        i, j = idx[a], idx[b]
        matrix[i, i] += c
        matrix[j, j] += c
        matrix[i, j] -= c
        matrix[j, i] -= c
    # differential drive: +1/2 on P, -1/2 on N, other nets solved; C = charge on P per volt of P-N
    if len(nets) > 2:
        drive = matrix[2:, 0] * .5 - matrix[2:, 1] * .5
        interior = np.linalg.lstsq(matrix[2:, 2:], -drive, rcond=None)[0]
        charge = matrix[0, 0] * .5 - matrix[0, 1] * .5 + matrix[0, 2:] @ interior
    else:
        charge = matrix[0, 0] * .5 - matrix[0, 1] * .5
    return float(charge), fixed


def settings(project):
    """Validated ``ideal_passive``: {'inductance_h', 'q', 'cfix_f', 'inductance_from'}, each optional. ``cfix_f`` is the
    differential capacitance on the main array port besides the main array (devices, wiring, fixed capacitors, the aux
    array): with it L resonates Cfix + the main array at its middle code at the design frequency. ``inductance_from:
    "cfix"`` marks an ``inductance_h`` computed that way (the Studio keeps it up to date; a value of the user has no
    mark)."""
    raw = project.get('ideal_passive', {})
    if not isinstance(raw, dict) or set(raw) - {'inductance_h', 'q', 'cfix_f', 'inductance_from'}:
        raise ValueError('ideal_passive accepts inductance_h, q, cfix_f and inductance_from')
    out = {}
    for key, value in raw.items():
        if key == 'inductance_from':
            if value != 'cfix':
                raise ValueError('ideal_passive.inductance_from must be cfix')
            out[key] = value
        elif key == 'cfix_f' and not isinstance(value, bool) and str(value).strip() in ('0', '0.0'):
            out[key] = 0.0
        else:
            out[key] = array_scaling.positive(value, 'ideal_passive.' + key)
    return out


def windings(graph):
    """How the ideal L applies to a structure: {'main': coils on the main array port, 'coupled': coils coupled to them,
    'other': further magnets}, or None when it does not apply (no main array or no ideal winding)."""
    main = next((i for i in graph['instances'] if i.get('master') in ('CT_R3_main', 'CT_MAIN')), None)
    coils = [i for i in graph['instances'] if i['role'] == 'ind' and i.get('ideal')]
    if main is None or not coils:
        return None
    root = _shorts((i['nodes']['p'], i['nodes']['n']) for i in graph['instances']
                   if i['role'] == 'res' and i.get('ideal') and i['name'].startswith('RSL'))
    port = {root(main['nodes']['P']), root(main['nodes']['N'])}
    out = {'main': [i['name'] for i in coils if port & {root(i['nodes']['p']), root(i['nodes']['n'])}]}
    linked = set(out['main'])
    pairs = [{i['parameters']['ind1'], i['parameters']['ind2']} for i in graph['instances'] if i['role'] == 'mutual']
    while any(pair & linked and pair - linked for pair in pairs):
        linked.update(*(pair for pair in pairs if pair & linked))
    names = [i['name'] for i in coils if i['name'] not in out['main']]
    return dict(out, coupled=[n for n in names if n in linked], other=[n for n in names if n not in linked])


def structure_inductance(graph):
    """Differential inductance (H) of the ideal windings of ``graph`` as they are, at the main array port."""
    coils = [i for i in graph['instances'] if i['role'] == 'ind' and i.get('ideal')]
    series = [i for i in graph['instances'] if i['role'] == 'res' and i.get('ideal') and i['name'].startswith('RSL')]
    return _main_inductance(graph, coils, series)


def _main_inductance(graph, coils, series):
    """Lossless differential inductance at the main array port, including mutual coupling."""
    import numpy as np

    main = next((i for i in graph['instances'] if i.get('master') == 'CT_R3_main'), None)
    if main is None:
        raise ValueError('Ideal inductance needs a main array port')
    root = _shorts((i['nodes']['p'], i['nodes']['n']) for i in series)
    p, n = root(main['nodes']['P']), root(main['nodes']['N'])
    endpoints = [(root(i['nodes']['p']), root(i['nodes']['n'])) for i in coils]
    nets = {net: index for index, net in enumerate(sorted({p, n} | {s for row in endpoints for s in row}))}
    b = np.zeros((len(nets), len(coils)))
    for col, (a, z) in enumerate(endpoints):
        b[nets[a], col] += 1
        b[nets[z], col] -= 1
    injections = np.zeros(len(nets))
    injections[nets[p]] = 1
    injections[nets[n]] -= 1
    winding_l = np.array([i['parameters']['l'] for i in coils])
    scale = max(winding_l)
    inductance = np.diag(winding_l / scale)
    indices = {i['name']: k for k, i in enumerate(coils)}
    for inst in graph['instances']:
        if inst['role'] != 'mutual':
            continue
        vals = inst['parameters']
        if vals['ind1'] in indices and vals['ind2'] in indices:
            i, j = indices[vals['ind1']], indices[vals['ind2']]
            inductance[i, j] = inductance[j, i] = vals['coupling'] * math.sqrt(winding_l[i] * winding_l[j]) / scale
    system = np.block([[inductance, -b.T], [b, np.zeros((len(nets), len(nets)))]])
    current = np.linalg.lstsq(system, np.r_[np.zeros(len(coils)), injections], rcond=None)[0][:len(coils)]
    if not np.allclose(b @ current, injections):
        raise ValueError('No winding path across the main array port')
    equivalent = float(current @ inductance @ current * scale)
    return array_scaling.positive(equivalent, 'Equivalent main-port inductance')


def apply(graph, project):
    """Apply the requested differential L and per-winding Q to existing ideal elements."""
    conf = settings(project)
    if not conf:
        return
    if 'cfix_f' in conf and 'inductance_h' not in conf:
        conf['inductance_h'] = estimate(graph, project)['inductance_h']
    if not {'inductance_h', 'q'} & conf.keys():
        return
    coils = [i for i in graph['instances'] if i['role'] == 'ind' and i.get('ideal')]
    if not coils:
        raise ValueError('Ideal passive configuration requires an ideal winding')
    losses = {i['name']: i for i in graph['instances'] if i['role'] == 'res' and i.get('ideal')
              and i['name'].startswith(('RSL', 'RPL'))}
    series = [i for name, i in losses.items() if name.startswith('RSL')]
    if 'inductance_h' in conf:
        ratio = conf['inductance_h'] / _main_inductance(graph, coils, series)
        for inst in coils:
            inst['parameters']['l'] *= ratio
        for inst in losses.values():
            inst['parameters']['r'] *= ratio
    if 'q' not in conf:
        return
    if not losses:
        raise ValueError('Ideal winding Q requires a series or parallel loss element')
    omega = math.tau * frequency_hz(project)
    q = conf['q']
    applied = False
    for coil in coils:
        x = omega * coil['parameters']['l']
        rs = losses.get('RS' + coil['name'])
        rp = losses.get('RP' + coil['name'])
        applied = applied or bool(rs or rp)
        if rs and rp:
            old_rs, old_rp = rs['parameters']['r'], rp['parameters']['r']
            # Preserve the fraction of shunt conductance from the series element at this frequency.
            g_series = old_rs / (x*x + old_rs*old_rs)
            g_parallel = 1 / old_rp
            g_total = g_series + g_parallel
            new_rs = (g_series / g_total) * x / q
            rs['parameters']['r'] = new_rs
            rp['parameters']['r'] = (x*x + new_rs*new_rs) * q / ((g_parallel / g_total) * x)
        elif rs:
            rs['parameters']['r'] = x / q
        elif rp:
            rp['parameters']['r'] = q * x
    if not applied:
        raise ValueError('No loss element is paired with an ideal winding')
