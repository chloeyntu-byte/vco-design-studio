"""The measurement plan ``ic.measure.plan.v1``: what is measured on a design, before and after layout, as data.

    {"schema": "ic.measure.plan.v1", "id": "vco.accept", "design_id": "...",
     "conditions": {"TT": {"process": "tt", "temp_c": 27, "vdd_rel": 0}, "H1": {"process": "ss", "temp_c": 80, "vdd_rel": -0.05}},
     "code_table": "lut.json",
     "groups": [{"id": "codes", "test": "OSC_PN", "fidelity": "delivery", "states": "all", "conditions": ["TT"],
                 "views": ["schematic"]}, ...]}

* ``conditions``: name -> process corner, temperature, change of every supply relative to the design (-0.05 = -5 %).
  The name goes into the column ``corner`` of the results.
* ``code_table``: the frozen code table (``vco.lut.v1``, relative to the plan file): the codes of the other registers at
  every main code, and the frequencies ``f_min`` / ``f_max`` pick from.  Null: the codes the design itself gives.
* ``states``: ``all`` or a list of ``min`` (code 0), ``mid`` (2^(bits-1)), ``max`` (highest code), ``f_min`` / ``f_max``
  (the lowest / highest frequency of the code table) and main codes.
* ``views``: ``schematic`` (the design) and ``extracted`` (its post-layout netlist); without it both.
* ``test``: a test of the measure layer (``TESTS``; ``BANK_AC_<REGISTER>``); ``fidelity``: design | delivery | converge.
* ``design_id`` (optional): the plan is for this design only.
* ``purpose`` (optional): ``smoke`` for the cheapest plan that tells whether a netlist works (``smoke``).  ``fidelity`` of its groups is how the
  points are solved; the rows it gives all have the fidelity ``smoke``, so that nobody takes them for acceptance data.
* ``bias`` (optional): a bias record (``vco.measure.bias.v1``, relative to the plan file) delivered with the plan: the values
  the design was qualified with.  ``measure run --post`` then measures the post-layout netlist only and reads it.

The plan holds no control value: a bias voltage at a condition comes from measure/bias.py.  A bad plan is refused with the
place of the mistake (``PlanError``) before a process starts.  ``standard`` writes the plan of a frozen task."""
import json
import math
import os
import re
from pathlib import Path

from ..kernel.common import read_json
from ..kernel.receiptio import design_id
from . import flow_records as FR
from . import points as P
from . import pvtcond
from . import results as R

SCHEMA = 'ic.measure.plan.v1'
TABLE_SCHEMA = 'vco.lut.v1'
GAIN_TEST = 'STARTUP_GAIN'         # loop gain at start-up: OSC_HB and the tank scan (measure/execute.py)
TESTS = ('OSC_HB', 'OSC_PN', 'OSC_START', 'CM2F_AC', 'BIAS_DC', 'BANK_AC', 'TANK_SCAN', GAIN_TEST)
WORDS = ('min', 'mid', 'max', 'f_min', 'f_max')
CONDITION_KEYS = ('process', 'temp_c', 'vdd_rel')
PLAN_KEYS = ('schema', 'id', 'purpose', 'block', 'design_id', 'conditions', 'code_table', 'bias', 'groups', 'note', 'source')
GROUP_KEYS = ('id', 'test', 'fidelity', 'states', 'conditions', 'views', 'note')
PURPOSES = (R.SMOKE,)
PROCESSES = ('tt', 'ss', 'ff', 'sf', 'fs')


class PlanError(ValueError):
    """The plan (or its code table) cannot be carried out; the message names the place."""


def _bad(place, text):
    raise PlanError('%s: %s' % (place, text))


def _keys(item, known, place):
    if not isinstance(item, dict):
        _bad(place, 'an object is required')
    extra = sorted(k for k in item if k not in known and not str(k).startswith('x_'))
    if extra:
        _bad(place, 'unknown field(s) %s (known: %s)' % (', '.join(extra), ', '.join(known)))


def _number(item, key, place):
    value = item.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        _bad('%s.%s' % (place, key), 'a finite number is required, not %r' % (value,))
    return float(value)


def _names(item, key, known, place, what):
    value = item.get(key)
    if not isinstance(value, list) or not value:
        _bad('%s.%s' % (place, key), 'a non-empty list of %s is required' % what)
    for k, name in enumerate(value):
        if name not in known:
            _bad('%s.%s[%d]' % (place, key, k), '%r is not one of %s' % (name, ', '.join(known)))
    if len(set(value)) != len(value):
        _bad('%s.%s' % (place, key), 'a name is listed twice')
    return list(value)


def check(doc, place='plan'):
    """The plan document with its defaults filled in (``views``); PlanError for the first mistake."""
    _keys(doc, PLAN_KEYS, place)
    if doc.get('schema') != SCHEMA:
        _bad(place + '.schema', '%r, not %s' % (doc.get('schema'), SCHEMA))
    if not isinstance(doc.get('id'), str) or not doc['id']:
        _bad(place + '.id', 'a name is required')
    if doc.get('purpose') not in (None,) + PURPOSES:
        _bad(place + '.purpose', '%r is not one of %s' % (doc['purpose'], ', '.join(PURPOSES)))
    conditions = doc.get('conditions')
    if not isinstance(conditions, dict) or not conditions:
        _bad(place + '.conditions', 'at least one named condition is required')
    out = {'schema': SCHEMA, 'id': doc['id'], 'design_id': doc.get('design_id'), 'code_table': doc.get('code_table'), 'bias': doc.get('bias'),
           'conditions': {}, 'groups': []}
    if doc.get('purpose'):
        out['purpose'] = doc['purpose']
    for name, item in conditions.items():
        where = '%s.conditions.%s' % (place, name)
        if not re.fullmatch(r'[A-Za-z0-9][\w.+-]*', name):
            _bad(where, 'a condition name is letters, digits and _ . + -')
        _keys(item, CONDITION_KEYS, where)
        if item.get('process') not in PROCESSES:
            _bad(where + '.process', '%r is not one of %s' % (item.get('process'), ', '.join(PROCESSES)))
        change = _number(item, 'vdd_rel', where)
        if not -0.5 < change < 0.5:
            _bad(where + '.vdd_rel', '%g is not a relative change (-0.05 = -5 %%)' % change)
        out['conditions'][name] = {'process': item['process'], 'temp_c': _number(item, 'temp_c', where), 'vdd_rel': change}
    if out['code_table'] is not None and not isinstance(out['code_table'], str):
        _bad(place + '.code_table', 'a path or null is required')
    if out['bias'] is not None and not isinstance(out['bias'], str):
        _bad(place + '.bias', 'a path or null is required')
    if not isinstance(doc.get('groups'), list) or not doc['groups']:
        _bad(place + '.groups', 'at least one group is required')
    seen = set()
    for index, item in enumerate(doc['groups']):
        where = '%s.groups[%d]' % (place, index)
        _keys(item, GROUP_KEYS, where)
        name = item.get('id')
        if not isinstance(name, str) or not name:
            _bad(where + '.id', 'a name is required')
        if name in seen:
            _bad(where + '.id', '%r is the name of an earlier group' % name)
        seen.add(name)
        where += ' (%s)' % name
        test = item.get('test')
        if test not in TESTS and not re.fullmatch(r'BANK_AC_[A-Z][A-Z0-9_]*', str(test)):
            _bad(where + '.test', '%r is not one of %s' % (test, ', '.join(TESTS)))
        if item.get('fidelity') not in R.FIDELITIES:
            _bad(where + '.fidelity', '%r is not one of %s' % (item.get('fidelity'), ', '.join(R.FIDELITIES)))
        states = item.get('states')
        if states != 'all':
            if not isinstance(states, list) or not states:
                _bad(where + '.states', '"all" or a non-empty list is required')
            for k, state in enumerate(states):
                if state not in WORDS and (isinstance(state, bool) or not isinstance(state, int) or state < 0):
                    _bad('%s.states[%d]' % (where, k), '%r is neither a main code nor one of %s' % (state, ', '.join(WORDS)))
        out['groups'].append({'id': name, 'test': test, 'fidelity': item['fidelity'], 'states': states,
                              'conditions': _names(item, 'conditions', tuple(conditions), where, 'condition names'),
                              'views': _names(item, 'views', R.VIEWS, where, 'views') if 'views' in item else list(R.VIEWS)})
    return out


def read(path):
    """The checked plan of a file, with ``path``, ``code_table`` and ``bias`` as absolute paths."""
    path = Path(path).resolve()
    if not path.is_file():
        raise PlanError('no measurement plan at %s' % path)
    try:
        doc = json.loads(path.read_text(encoding='utf-8'))
    except ValueError as exc:
        raise PlanError('%s is not JSON: %s' % (path, exc)) from exc
    out = check(doc, path.name)
    out['path'] = str(path)
    for key in ('code_table', 'bias'):
        if out[key] is not None:
            out[key] = str((path.parent / out[key]).resolve())
            if not Path(out[key]).is_file():
                _bad('%s.%s' % (path.name, key), 'no file at %s' % out[key])
    return out


# ------------------------------------------------------------------------------------------------- code table and states

def code_table(path, facts):
    """{main code: {'state': {register: code}, 'f_hz': frequency or None}} of a frozen code table (``vco.lut.v1``) for a
    design; without a file every main code with the codes the design itself gives it (``state`` holds main only)."""
    registers = facts['registers']
    if 'main' not in registers:
        raise PlanError('the design has no main register: a plan names its states by the main code')
    top = 2 ** registers['main']['bits'] - 1
    if path is None:
        return {code: {'state': {'main': code}, 'f_hz': None} for code in range(top + 1)}
    name = Path(path).name
    try:
        doc = read_json(path)
    except (OSError, ValueError) as exc:
        raise PlanError('%s cannot be read: %s' % (path, exc)) from exc
    if doc.get('schema') != TABLE_SCHEMA or not isinstance(doc.get('rows'), list) or not doc['rows']:
        _bad(name, 'not a code table (%s with rows)' % TABLE_SCHEMA)
    named = sorted(doc.get('registers') or {'main': None})
    unknown = [r for r in named if r not in registers]
    if unknown:
        _bad(name + '.registers', 'the design has no register %s (it has %s)' % (', '.join(unknown), ', '.join(sorted(registers))))
    out = {}
    for index, row in enumerate(doc['rows']):
        where = '%s.rows[%d]' % (name, index)
        state = {}
        for register in named:
            code = row.get(register)
            if code is None and register != 'main':
                continue                              # a register that follows the main code: the rule of the design
            if isinstance(code, bool) or not isinstance(code, int) or not 0 <= code < 2 ** registers[register]['bits']:
                _bad('%s.%s' % (where, register), '%r is not a code of its %d bits' % (code, registers[register]['bits']))
            state[register] = code
        if state['main'] in out:
            _bad(where, 'main code %d is listed twice' % state['main'])
        f_hz = row.get('f_hz')
        out[state['main']] = {'state': state, 'f_hz': float(f_hz) if isinstance(f_hz, (int, float)) and f_hz > 0 else None}
    return out


def pick(states, table, facts, place='states'):
    """The main codes of a ``states`` entry, in its order, each once."""
    if states == 'all':
        return sorted(table)
    bits = facts['registers']['main']['bits']
    known = {code: row['f_hz'] for code, row in table.items() if row['f_hz'] is not None}
    out = []
    for index, word in enumerate(states):
        where = '%s[%d]' % (place, index)
        if word in ('f_min', 'f_max'):
            if len(known) != len(table):
                _bad(where, '%s needs a code table with the frequency of every code' % word)
            code = (min if word == 'f_min' else max)(sorted(known), key=known.get)
        else:
            code = {'min': 0, 'mid': 2 ** (bits - 1), 'max': 2 ** bits - 1}.get(word, word)
        if code not in table:
            _bad(where, 'main code %s (%s) is not in the code table (%s)' % (code, word, ', '.join(map(str, sorted(table)))))
        if code not in out:
            out.append(code)
    return out


def condition(name, item, facts):
    """The condition of the points for a named condition of the plan: the supplies of the design times 1 + vdd_rel."""
    scale = 1 + item['vdd_rel']
    return {'process': item['process'], 'temp_c': item['temp_c'], 'corner': name,
            'supplies': {k: (round(v * scale, 6) if item['vdd_rel'] else v) for k, v in sorted(facts['supplies'].items())}}


def expand(plan, facts, views=R.VIEWS):
    """The plan on a design as calls of the entries: [{'group', 'view', 'test', 'fidelity', 'condition' (name), 'codes',
    'points' (normalized, the bias still that of the design)}], schematic calls first, one per group, view and condition."""
    if plan.get('design_id') and plan['design_id'] != facts['design_id']:
        raise PlanError('the plan is for the design %s, not for %s (%s)' % (plan['design_id'], facts['design_id'], facts['design_dir']))
    table = code_table(plan['code_table'], facts)
    out = []
    for view in [v for v in R.VIEWS if v in views]:
        for index, group in enumerate(plan['groups']):
            if view not in group['views']:
                continue
            place = 'groups[%d] (%s).states' % (index, group['id'])
            codes = pick(group['states'], table, facts, place)
            for name in group['conditions']:
                cond = condition(name, plan['conditions'][name], facts)
                try:
                    points = [P.normalize({'state': table[c]['state'], 'condition': cond, 'f_hz': table[c]['f_hz']}, facts) for c in codes]
                except P.PointError as exc:
                    _bad(place, exc)
                out.append({'group': group['id'], 'view': view, 'test': group['test'], 'fidelity': group['fidelity'], 'condition': name,
                            'codes': codes, 'points': points})
    if not out:
        raise PlanError('the plan has no group for the view %s' % ' / '.join(views))
    return out


# ------------------------------------------------------------------------------------------------- the settings of a fidelity

def settings(project, fidelity):
    """``analysis`` of run_tests for a fidelity on the design's own numerics (flow_records.osc_settings): the delivery
    measurements at 21 harmonics (or the design's own number above it) without oversampling, the convergence check with
    1.5 x that (31 at least) and a 120 ns tstab, the design fidelity at the harmonics and oversampling of the design stage."""
    from ..kernel.catalog import DEFAULT_OVERSAMPLE
    sim = dict(project.get('simulation') or {})
    own = int(sim.get('harmonics', 15))
    base = max(FR.PROFILE_HARMONICS['delivery'], own)
    if fidelity == 'design':
        if own >= FR.PROFILE_HARMONICS['delivery']:         # a delivery candidate: its project was raised to 21
            sim.update(harmonics=FR.PROFILE_HARMONICS['design'], oversample=DEFAULT_OVERSAMPLE)
        profile = dict(sim)
    elif fidelity == 'delivery':
        profile = dict(sim, harmonics=base, oversample=1)
    else:
        profile = dict(sim, harmonics=max(FR.PROFILE_HARMONICS['converge'], int(math.ceil(1.5 * base))), tstab_ns=120.0, oversample=1)
    _name, analysis = FR.osc_settings({'simulation': profile})
    return dict(analysis, profiles={fidelity: next(iter(analysis['profiles'].values()))})


# ------------------------------------------------------------------------------------------------- the standard plan

def conditions(temp_c):
    """The named conditions of the standard plan: TT at the design temperature and the PVT design points (pvtcond.POINTS)."""
    out = {'TT': {'process': 'tt', 'temp_c': float(temp_c), 'vdd_rel': 0}}
    for name, pt in pvtcond.POINTS:
        out[name] = {'process': pt['corner'], 'temp_c': pt['temp_c'], 'vdd_rel': pt['vdd_pct'] / 100}
    return out


def standard(task, code_table_path=None, folder=None, bias=None):
    """The standard plan of a frozen task (``measure plan``): the measurements the delivery chain qualifies a design with.

    codes          OSC_PN at every code of the table, delivery fidelity (regress)
    converge       OSC_PN at the codes of the convergence checks of the freeze, converge fidelity
    band_low/high  OSC_HB at the lowest / highest frequency under H3 / H2: the guaranteed band
    h1_gain        loop gain of the lowest code at H1 (of min, mid and max with a tail-resistor table)
    h1_start       start-up transient of the lowest code at H1
    codes_post     OSC_PN at min, mid and max of the post-layout netlist

    ``bias``: the file name of the bias record delivered beside the plan.  The path of the code table is written relative to
    ``folder`` (where the plan is saved) when it is below it or both are in the task, else absolute."""
    task = Path(task).resolve()
    freeze_file = task / 'freeze.json'
    if not freeze_file.is_file():
        raise PlanError('%s is not a frozen task (freeze.json is missing)' % task)
    freeze = read_json(freeze_file)
    try:
        frozen = design_id(freeze)
    except ValueError as exc:
        raise PlanError('%s: %s' % (freeze_file, exc)) from exc
    state = read_json(task / 'task.json')
    path = Path(code_table_path).resolve() if code_table_path else task / 'delivery' / 'lut.json'
    if not path.is_file():
        raise PlanError('no code table at %s (the deliver step writes it; --code-table names another)' % path)
    table = read_json(path)
    if table.get('schema') != TABLE_SCHEMA or not table.get('rows'):
        raise PlanError('%s is not a code table (%s with rows)' % (path, TABLE_SCHEMA))
    mains = sorted(int(row['main']) for row in table['rows'])
    checks = sorted({int(row['code']['main']['value']) for row in freeze.get('convergence_comparisons') or []} & set(mains))
    if not checks:
        checks = sorted({mains[0], mains[len(mains) // 2], mains[-1]})
    here = Path(folder).resolve() if folder else None
    together = here and (here in path.parents or task in path.parents and (here == task or task in here.parents))
    where = os.path.relpath(path, here) if together else str(path)

    def group(name, test, fidelity, states, condition_name, *views):
        return dict({'id': name, 'test': test, 'fidelity': fidelity, 'states': states, 'conditions': [condition_name]},
                    **({'views': list(views)} if views else {}))
    ends = [mains[0], mains[-1]] == [0, 2 ** int(table['registers']['main']) - 1]
    low = 'min' if ends else mains[0]
    three = ['min', 'mid', 'max'] if ends and 2 ** (int(table['registers']['main']) - 1) in mains else checks
    groups = [group('codes', 'OSC_PN', 'delivery', 'all', 'TT', 'schematic'),
              group('codes_post', 'OSC_PN', 'delivery', three, 'TT', 'extracted'),
              group('converge', 'OSC_PN', 'converge', checks, 'TT', 'schematic'),
              group('band_low', 'OSC_HB', 'delivery', ['f_min'], 'H3'), group('band_high', 'OSC_HB', 'delivery', ['f_max'], 'H2'),
              group('h1_gain', GAIN_TEST, 'delivery', three if table.get('tail_r') else [low], 'H1'),
              group('h1_start', 'OSC_START', 'delivery', [low], 'H1')]
    doc = {'schema': SCHEMA, 'id': 'vco.accept', 'block': 'vco', 'design_id': frozen,
           'conditions': conditions(state['spec'].get('temp_c', 27)),
           'code_table': where, **({'bias': bias} if bias else {}), 'groups': groups,
           'source': {'task': os.path.relpath(task, here) if together else str(task), 'candidate': freeze.get('candidate'), 'freeze_provisional': freeze.get('provisional')}}
    check(doc)
    return doc


def smoke(design):
    """The smoke plan of a generated design (``measure plan --smoke``): the oscillation frequency and amplitude at the lowest,
    middle and highest main code, at the design's own temperature and supply with the nominal models, before or after layout."""
    facts = P.design_facts(design)
    if 'main' not in facts['registers']:
        raise PlanError('the design has no main register: the smoke plan names its states by the main code')
    own = P.own_point(facts)['condition']
    doc = {'schema': SCHEMA, 'id': 'vco.smoke', 'purpose': R.SMOKE, 'block': 'vco', 'design_id': facts['design_id'],
           'conditions': {'TT': {'process': P.NOMINAL, 'temp_c': float(own.get('temp_c', 27)), 'vdd_rel': 0}}, 'code_table': None,
           'groups': [{'id': 'smoke', 'test': 'OSC_HB', 'fidelity': 'design', 'states': ['min', 'mid', 'max'], 'conditions': ['TT']}]}
    check(doc)
    return doc


def label(plan, rows):
    """The rows of a run of the plan as its table holds them: those of a smoke plan have the fidelity ``smoke``."""
    return [dict(row, fidelity=R.SMOKE) for row in rows] if plan.get('purpose') == R.SMOKE else rows
