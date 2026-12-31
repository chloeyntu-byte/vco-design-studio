"""Measurement points of the measure layer: one point = a control state at a condition, plus parameter overrides.

    {'state': {'main': 0, 'aux': 11, 'bias': {'VDC': 0.61}},       register codes and per-code bias
     'condition': {'process': 'ss', 'temp_c': 80, 'supplies': {'VDD': 0.95, 'VDDB': 0.95}, 'corner': 'H1'},
     'params': {'VCO_F0_REF': 9.2e9},                              testbench variables of this point
     'f_hz': 9.2e9,                                                frequency hint of the point
     'label': 'min'}

Everything is optional.  ``normalize`` fills what a point leaves out from the design, so that two requests for the
same point are equal and get the same cache key:

* a register that is not given takes the code the design itself netlists at the point's main code (a tracking
  register follows, a tail table is read at the main code), and a bias that is not given takes the design's value at
  that main code (a per-code bias table included);
* the condition defaults to the design's own: nominal process, design temperature, design supplies.

A register may be a list of codes or ``'all'``: the codes are swept (inside one small-signal run where the test
allows it).  ``corner`` is only a name for the table; the condition itself is process, temperature and supplies, which
the caller computes (the PVT transform is not part of this layer).
"""
import copy
import hashlib
import json
import math
import re
from pathlib import Path

from ..kernel.common import read_json

NOMINAL = 'tt'
POINT_KEYS = ('state', 'condition', 'params', 'f_hz', 'label')
CONDITION_KEYS = ('process', 'temp_c', 'supplies', 'corner', 'sample')
LABELS = ('min', 'mid', 'max', 'all')
_INTEGER = re.compile(r'[+-]?\d+')


class PointError(ValueError):
    pass


def _number(text):
    """A testbench parameter value as a number when it is one (an integer stays an integer)."""
    if isinstance(text, bool):
        raise PointError('a boolean is not a parameter value')
    if isinstance(text, (int, float)):
        return text
    text = str(text)
    if _INTEGER.fullmatch(text):
        return int(text)
    try:
        return float(text)
    except ValueError:
        return text


def tb_parameters(text):
    """{parameter: value} of the ``parameters`` statements of a generated testbench."""
    out = {}
    for line in text.splitlines():
        if line.startswith('parameters '):
            for key, value in re.findall(r'(\w+)=(\S+)', line):
                out[key] = _number(value)
    return out


def tb_temperature(text):
    match = re.search(r'^\S+\s+options\b.*?\btemp=(\S+)', text, re.M)
    return float(match.group(1)) if match else None


def tb_frequency_guess(text):
    """The oscillation frequency guess of a generated testbench (``fundfreqs=[9G]`` of its hb analysis) in Hz, or None."""
    match = re.search(r'\bfundfreqs=\[\s*([^\]\s]+)', text)
    if not match:
        return None
    word = match.group(1)
    scale = {'T': 1e12, 'G': 1e9, 'M': 1e6, 'K': 1e3, 'k': 1e3, 'm': 1e-3, 'u': 1e-6, 'n': 1e-9}
    try:
        return float(word[:-1]) * scale[word[-1]] if word[-1] in scale else float(word)
    except ValueError:
        return None


def packaged_supply_roles(design_dir):
    """{supply, bias source or ``REG_<register>``: role} from the ``electrical.supplies`` section of the design's
    packaged.json; None when the directory was generated before that section existed (or has no packaged.json)."""
    path = Path(design_dir) / 'packaged.json'
    if not path.is_file():
        return None
    try:
        roles = (read_json(path).get('electrical') or {}).get('supplies')
    except (OSError, ValueError):
        return None
    if not isinstance(roles, dict) or not roles:
        return None
    return {str(name): str(role) for name, role in roles.items()}


def fixture_supply_roles(facts):
    """{supply, bias source or ``REG_<register>``: role} by the rule of the testbench request: the supply ``VDDB`` is
    the separate array logic supply, every other supply the core supply, a bias variable a bias source, a register
    its bit sources."""
    out = {name: ('array_logic' if name == 'VDDB' else 'core') for name in facts.get('supplies') or {}}
    out.update((name, 'bias') for name in facts.get('bias') or {})
    out.update(('REG_' + name, 'register_bit') for name in facts.get('registers') or {})
    return out


def supply_roles(facts):
    """({source: role}, 'packaged' | 'request rule'): the roles the design states (``electrical.supplies`` of its
    packaged.json) for the sources of its fixture; a source it does not list, or a design generated before the
    section existed, takes the rule of the testbench request (``fixture_supply_roles``)."""
    own = fixture_supply_roles(facts)
    stated = facts.get('supply_roles')
    if not stated:
        return own, 'request rule'
    return {name: stated.get(name, role) for name, role in own.items()}, 'packaged'


def code_variable(register):
    """Testbench variable of a register code (the rule of the generated testbench and of the TB request)."""
    return str(register).upper() + '_CODE'


def design_facts(design_dir):
    """What a point needs to know about a generated design: identity, registers, the supply and bias variables with
    their design values, the design temperature.  Read from the generated directory (manifest.json, project.json,
    registers.json, graph.json, tb.scs)."""
    gen = Path(design_dir).resolve()
    manifest = read_json(gen / 'manifest.json')
    project = read_json(gen / 'project.json')
    graph = read_json(gen / 'graph.json')
    text = (gen / 'tb.scs').read_text()
    params = tb_parameters(text)
    registers = {}
    for row in read_json(gen / 'registers.json'):
        name = row['name']
        registers[name] = {'bits': int(row['bits']), 'default': int(row['default']), 'variable': code_variable(name),
                           'role': row.get('role'), 'pins': [str(pin) for pin in row.get('pins_msb_first') or []]}
        if row.get('style') not in (None, 'binary'):
            registers[name]['style'] = str(row['style'])          # not a binary code on the pins (a thermometer tail array)
    ports = {port['name'] for port in graph['ports']}
    codes = {row['variable'] for row in registers.values()}
    # the fixture drives a supply or bias port from the parameter of the same name
    supplies = {name: params[name] for name in ('VDD', 'VDDB') if name in ports and name in params}
    bias = {name: value for name, value in params.items()
            if name in ports and name not in supplies and name not in codes and isinstance(value, (int, float))}
    temp = tb_temperature(text)
    pdk = project.get('pdk')
    if pdk is None and isinstance(project.get('binding'), dict):
        pdk = project['binding'].get('pdk') or project['binding'].get('name')
    return {'design_dir': str(gen), 'design_id': manifest.get('physical_identity'), 'graph_hash': manifest.get('graph_hash'),
            'ideal_magnet_id': manifest.get('ideal_magnet_identity'), 'block': project.get('block', 'vco'), 'structure': '%s/%s' % (project['family'], project.get('variant') or ''),
            'family': project['family'], 'variant': project.get('variant'), 'pdk': pdk, 'registers': registers,
            'supplies': supplies, 'bias': bias, 'parameters': params,
            'supply_roles': packaged_supply_roles(gen), 'f_guess_hz': tb_frequency_guess(text),
            'temp_c': float(temp if temp is not None else project['parameters'].get('temp_c', 27)),
            'process': NOMINAL, 'project': project}


def own_point(facts):
    """The point a generated design netlists by itself, stated in full: every register code, bias and supply variable
    of its testbench, its temperature and its frequency guess (``design_facts``).  Requested on another generated
    directory of the same circuit (the same sizing at another code), it is the same simulation; the design flow uses
    it to measure the states of one sizing point on one design directory."""
    params = facts['parameters']
    state = {}
    for name, row in facts['registers'].items():
        value = params.get(row['variable'])
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            state[name] = int(value)
    if facts['bias']:
        state['bias'] = {name: float(value) for name, value in facts['bias'].items()}
    point = {'state': state, 'condition': {'temp_c': float(facts['temp_c']),
                                           'supplies': {name: float(value) for name, value in facts['supplies'].items()}}}
    if facts.get('f_guess_hz'):
        point['f_hz'] = float(facts['f_guess_hz'])
    return point


def code_defaults(project, main, _cache={}):
    """Testbench parameters of a design at one main code as the design itself netlists them (the generator's own
    testbench: a tracking register, a per-code bias table, a tail table follow the main code)."""
    key = (json.dumps(project, sort_keys=True, default=str), int(main))
    if key not in _cache:
        from ..kernel.generator import make_graph, emit_tb
        p = copy.deepcopy(project)
        p['registers']['main']['value'] = int(main)
        graph, resolved = make_graph(p)
        if len(_cache) > 256:
            _cache.clear()
        _cache[key] = tb_parameters(emit_tb(graph, resolved))
    return dict(_cache[key])


def _codes(value, bits, name):
    top = 2 ** bits - 1
    if value == 'all':
        return list(range(top + 1))
    many = isinstance(value, (list, tuple))
    codes = [value] if not many else list(value)
    out = []
    for code in codes:
        if isinstance(code, bool) or not isinstance(code, (int, float)) or int(code) != code or not 0 <= int(code) <= top:
            raise PointError('register %s: code %r is not an integer in 0..%d' % (name, code, top))
        out.append(int(code))
    if many and not out:
        raise PointError('register %s: empty code list' % name)
    return out if many else out[0]


def _finite(value, what):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise PointError('%s must be a finite number' % what)
    return float(value)


def normalize(point, facts, defaults=None):
    """The point with everything filled in from the design (module docstring).  ``defaults(project, main)`` gives the
    testbench parameters of the design at a main code (default: ``code_defaults``)."""
    defaults = defaults or code_defaults
    point = dict(point or {})
    unknown = sorted(set(point) - set(POINT_KEYS))
    if unknown:
        raise PointError('unknown point field(s) ' + ', '.join(unknown))
    state = dict(point.get('state') or {})
    bias_in = dict(state.pop('bias', None) or {})
    registers = facts['registers']
    unknown = sorted(set(state) - set(registers))
    if unknown:
        raise PointError('unknown register(s) %s (the design has %s)' % (', '.join(unknown), ', '.join(sorted(registers)) or 'none'))
    unknown = sorted(set(bias_in) - set(facts['bias']))
    if unknown:
        raise PointError('unknown bias variable(s) %s (the design has %s)' % (', '.join(unknown), ', '.join(sorted(facts['bias'])) or 'none'))
    given = {name: _codes(value, registers[name]['bits'], name) for name, value in state.items()}
    main = given.get('main', registers['main']['default'] if 'main' in registers else None)
    own = {}
    if main is not None and not isinstance(main, list):
        own = defaults(facts['project'], main)
    codes, bias = {}, {}
    for name, row in sorted(registers.items()):
        if name in given:
            codes[name] = given[name]
        else:
            value = own.get(row['variable'], row['default'])
            codes[name] = int(value) if isinstance(value, (int, float)) else row['default']
    for name, value in sorted(facts['bias'].items()):
        if name in bias_in:
            bias[name] = _finite(bias_in[name], 'bias ' + name)
        else:
            value = own.get(name, value)
            bias[name] = float(value) if isinstance(value, (int, float)) else float(facts['bias'][name])
    cond = dict(point.get('condition') or {})
    unknown = sorted(set(cond) - set(CONDITION_KEYS))
    if unknown:
        raise PointError('unknown condition field(s) ' + ', '.join(unknown))
    supplies_in = dict(cond.get('supplies') or {})
    unknown = sorted(set(supplies_in) - set(facts['supplies']))
    if unknown:
        raise PointError('unknown supply variable(s) %s (the design has %s)' % (', '.join(unknown), ', '.join(sorted(facts['supplies']))))
    supplies = {name: _finite(supplies_in.get(name, value), 'supply ' + name) for name, value in sorted(facts['supplies'].items())}
    condition = {'process': str(cond.get('process') or facts.get('process') or NOMINAL).lower(),
                 'temp_c': _finite(cond.get('temp_c', facts['temp_c']), 'temp_c'), 'supplies': supplies,
                 'corner': str(cond.get('corner') or ''), 'sample': cond.get('sample')}
    params = {}
    for name, value in sorted((point.get('params') or {}).items()):
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', str(name)):
            raise PointError('invalid parameter name %r' % (name,))
        params[str(name)] = _number(value)
    label = point.get('label')
    if label is None:
        label = state_label(codes, registers)
    out = {'state': dict(codes), 'condition': condition, 'params': params,
           'f_hz': _finite(point['f_hz'], 'f_hz') if point.get('f_hz') is not None else None, 'label': label}
    if bias:
        out['state']['bias'] = bias
    return out


def state_label(codes, registers):
    """min / mid / max of the main register (code 0, the middle code 2^(bits-1), the highest code), 'all' for a sweep
    of the main register, else None."""
    if 'main' not in codes:
        return None
    main, bits = codes['main'], registers['main']['bits']
    if isinstance(main, list):
        return 'all' if len(main) == 2 ** bits else None
    return {0: 'min', 2 ** (bits - 1): 'mid', 2 ** bits - 1: 'max'}.get(main)


def swept(point, facts):
    """Registers of a normalized point that hold a list of codes."""
    return [name for name in sorted(facts['registers']) if isinstance(point['state'].get(name), list)]


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False, default=str).encode()).hexdigest()


def cache_key(facts, test, point, fidelity, tool, *, backend='spectre', view='schematic', extra=None):
    """Identity of one result: design identity + test + normalized point + fidelity + the executing tool and its
    version (+ back end, view and whatever else changes the simulated input, ``extra``).  The corner name and the
    label only name the point and are left out."""
    condition = {k: v for k, v in point['condition'].items() if k != 'corner'}
    body = {'schema': 'vco.measure.key.v1', 'design_id': facts['design_id'], 'graph_hash': facts['graph_hash'],
            'test': test, 'backend': backend, 'view': view, 'fidelity': fidelity,
            'point': {'state': point['state'], 'condition': condition, 'params': point['params'], 'f_hz': point['f_hz']},
            'tool': tool, 'extra': extra}
    return digest(body)


def state_rows(point, facts):
    """Every single state of a normalized point: [{register: code, ..., 'bias': {...}}], one per combination of the
    swept registers (in register order)."""
    names = swept(point, facts)
    states = [dict(point['state'])]
    for name in names:
        states = [dict(state, **{name: code}) for state in states for code in point['state'][name]]
    return states
