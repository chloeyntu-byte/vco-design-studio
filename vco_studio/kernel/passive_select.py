"""Passive (magnetic) structure selection of a project (docs/PASSIVE.md).

A project may carry ``magnetics``::

    "magnetics": {"L_TANK": {"class": "inductor", "structure": "octagonal_inductor",
                             "legs": {"layout": "same_side"},
                             "pgs": {"enabled": true}, "ring": {"enabled": false}}}

* the keys are the magnet instances of the packaged schematic (``L_TANK``, ``L_TAIL``, ``L_XFMR``, ``L_HEAD``);
* ``class`` is fixed by the graph (ports P / N [/ CT] = inductor, P1 / P2 / S1 / S2 [...] = transformer); the
  structure is any registered Flux structure of that class;
* only what changes the magnet cell's symbol and pins is selected here: the structure, the port layout of the legs
  (side / order of the terminals), the PGS and GND ring switches (``pgs`` / ``ring`` ``enabled``, ``pgs``
  ``connect_ring``); the centre taps follow the topology. Geometry (sizes, size modes, metals) is Flux's job: older
  projects that carry ``mode``, ``params``, ``layers`` or other leg / PGS / ring fields still load, and those values
  are ignored (:func:`strip_geometry`).

The electrical graph (ideal L / k / losses) does not depend on the selection: ``graph_hash`` and
``physical_identity`` are unchanged. The selection is recorded as ``passive_selection`` (its own digest
:func:`digest`) in manifest.json and the native receipt. A project without
``magnetics`` (or with only stock entries) behaves and hashes exactly as before.
"""
from __future__ import annotations

import copy
import functools
import hashlib
import json
import math

SCHEMA = 'vco.passive_selection.v1'
KEY = 'magnetics'
GROUPS = ('body', 'legs', 'tap', 'pgs', 'ring', 'advanced')
MODES = ('footprint', 'mean_diameter', 'exact')
ENTRY_KEYS = {'class', 'structure', 'mode', 'params', 'legs', 'pgs', 'ring', 'layers'}
_LEG_NAMES = {'leg_placement', 'crossing_style', 'nested_outer', 'leg_quantization', 'leg_pair_gap', 'leg_length',
              'center_leg_gap', 'pair_leg_gap'}
_LEG_EXTRA = {'layout', 'shift_um', 'pitch_um'}
_MOVES = {'R0': (1, 1), 'MY': (-1, 1), 'MX': (1, -1), 'R180': (-1, -1)}


class SelectionError(ValueError):
    pass


# what a selection may hold (the rest is geometry, owned by Flux): group -> allowed keys
TOPOLOGY_KEYS = {'legs': {'layout'}, 'pgs': {'enabled', 'connect_ring'}, 'ring': {'enabled'}}
GEOMETRY_NOTE = 'geometry (sizes, size mode, metals) is set in Flux, not in DS (docs/PASSIVE.md)'


def strip_geometry(entry):
    """(entry without geometry, ['mode', 'params.width', ...] dropped): keeps class, structure, legs.layout,
    pgs.enabled / connect_ring, ring.enabled; drops ``mode``, ``params``, ``layers`` and every other leg / PGS / ring
    field (an old project's sizes, ignored)."""
    out, dropped = {}, []
    for key, value in (entry or {}).items():
        if key in ('class', 'structure'):
            out[key] = value
        elif key in TOPOLOGY_KEYS and isinstance(value, dict):
            keep = {k: v for k, v in value.items() if k in TOPOLOGY_KEYS[key]}
            dropped += ['%s.%s' % (key, k) for k in value if k not in TOPOLOGY_KEYS[key]]
            if keep:
                out[key] = keep
        elif key == 'mode' and value in (None, 'footprint'):
            continue                              # the old default: nothing was set
        elif key in ('params', 'layers') and not value:
            continue
        else:
            dropped += ['%s.%s' % (key, k) for k in value] if isinstance(value, dict) else [key]
    return out, dropped


def geometry_dropped(sel):
    """['L_TANK.params.width', ...]: the geometry values a stored selection carries that DS ignores."""
    return sorted('%s.%s' % (name, k) for name, e in (sel or {}).items() if isinstance(e, dict)
                  for k in strip_geometry(e)[1])


# ------------------------------------------------------------------------------------------------ magnets of a design
@functools.lru_cache(maxsize=64)
def _magnets_cached(family, variant, naming):
    from .catalog import default_project
    from .generator import make_graph
    from .schematic import load_spec, package_variant
    project = default_project(family, variant, binding=None)     # the magnet cells do not depend on the PDK
    project['naming'] = naming
    project['hierarchy'] = 'flat'      # the magnet cells do not depend on the hierarchy
    graph, _ = make_graph(project)
    packaged, _ = package_variant(graph, load_spec(family, variant, graph))
    subs = {s['name']: s for s in packaged['subcircuits']}
    out = []
    for inst in packaged['instances']:
        master = inst.get('master') or ''
        if not master.startswith('IND_') or master not in subs:
            continue
        ports = [p['name'] for p in subs[master]['ports']]
        cls = 'transformer' if {'P1', 'S1'} <= set(ports) else 'inductor'
        role = 'tail' if inst['name'].startswith('L_TAIL') else 'transformer' if cls == 'transformer' else (
            'head' if inst['name'].startswith('L_HEAD') else 'tank')
        taps = {}
        for t in ('CT', 'PCT', 'SCT'):
            net = inst['nodes'].get(t)
            if net is None:
                continue
            users = [o['name'] for o in packaged['instances'] if o is not inst and net in o['nodes'].values()]
            taps[t] = {'net': net, 'connected': bool(users) or net in [q['name'] for q in packaged['ports']],
                       'users': users}
        out.append({'name': inst['name'], 'cell': master, 'class': cls, 'ports': ports, 'role': role, 'taps': taps})
    return json.dumps(out)


def magnets(family, variant, naming='v2'):
    """[{name, cell, class, ports, role}] of the magnetic cells of a structure (packaged schematic, naming v2)."""
    return json.loads(_magnets_cached(family, variant, naming or 'v2'))


# ------------------------------------------------------------------------------------------------ stock structure
def _pilot_sources():
    """{'<family>/<variant>': (magnet recipes, selection id)} of the installed schematic packs (``provides.magnets``)."""
    from . import packs
    out = {}
    for c in packs.collect('magnets', 'schematic'):
        value = c.value if isinstance(c.value, dict) else {}
        for structure, recipes in (value.get('magnets') or {}).items():
            if c.pack is None or structure.split('/')[0] == c.pack.family:
                out[structure] = (recipes, (value.get('source') or {}).get('id'))
    return out


def pilot_magnets():
    """Magnet recipes by structure (``{'<family>/<variant>': {magnet: recipe}}``), merged from the installed schematic
    packs (``provides.magnets``)."""
    return {k: v[0] for k, v in _pilot_sources().items()}


def new_project_selection(family, variant):
    """``magnetics`` a new project of a structure states ({} for the stock magnets): ``new_projects`` of the pack's
    magnets.json. The recipe there stays what a project without a selection means, so that the EM results of the
    projects written before keep their identity."""
    from . import packs
    for c in packs.collect('magnets', 'schematic'):
        chosen = (c.value.get('new_projects') or {}).get('%s/%s' % (family, variant)) if isinstance(c.value, dict) else None
        if chosen and (c.pack is None or c.pack.family == family):
            return json.loads(json.dumps(chosen))
    return {}


def stock(family, variant, name, cls=None, lib=None):
    """Resolve the stock magnet from the schematic recipe or its winding role."""
    recipe = (pilot_magnets().get('%s/%s' % (family, variant)) or {}).get(name)
    if recipe:
        return {'structure': recipe['model'], 'params': dict(recipe.get('parameters') or {}),
                'source': 'pack magnets.json %s' % recipe.get('case')}
    role = next((m['role'] for m in magnets(family, variant) if m['name'] == name), None)
    model = {'tank': 'differential_inductor', 'tail': 'octagonal_inductor',
             'transformer': 'coplanar_transformer', 'head': 'octagonal_inductor'}.get(role)
    if model and family != 'guo':
        # The stock tank and transformer windings expose their centre taps.
        taps = {'tank': {'center_tap': True}, 'transformer': {'primary_center_tap': True,
                                                            'secondary_center_tap': True}}
        return {'structure': model, 'params': taps.get(role, {}), 'source': 'schematic winding role'}
    if lib is not None and cls:
        return {'structure': lib.default_structure(cls), 'params': {}, 'source': 'Flux class default'}
    return {'structure': None, 'params': {}, 'source': 'unknown'}


# ------------------------------------------------------------------------------------------------ centre taps
TAP_SWITCH = {'CT': 'center_tap', 'PCT': 'primary_center_tap', 'SCT': 'secondary_center_tap'}


def _tap_switch(lib, structure, port):
    row = ((lib.entry(structure) if lib is not None else {}).get('ports') or {}).get(port)
    if row is not None:
        return row.get('switch')
    return TAP_SWITCH.get(port) if lib is None or not lib.entry(structure) else None


def tap_policy(family, variant, name, lib=None):
    """{tap port: {'on', 'net', 'connected', 'switch'}} of a magnet: the DS structure decides the centre taps, not
    the user. A tap net used by other devices (hegazi tank CT -> VDD) is on; a floating centre (class_b/cmos TAP,
    lim MID) keeps the stock magnet's switch (template / recipe)."""
    mag = next((m for m in magnets(family, variant) if m['name'] == name), None)
    if mag is None:
        return {}
    st = stock(family, variant, name, mag['class'], lib)
    out = {}
    for port, row in (mag.get('taps') or {}).items():
        switch = TAP_SWITCH[port]
        on = True if row['connected'] else bool(st['params'].get(switch, False))
        out[port] = dict(row, on=on, switch=switch)
    return out


def tap_text(policy):
    """``CT on (to VDD)`` / ``PCT, SCT on (floating centre MID)`` / ``no centre tap``."""
    on = [(p, r) for p, r in policy.items() if r['on']]
    if not on:
        return 'no centre tap' + (' (%s floating, not brought out)' % ', '.join(policy) if policy else '')
    parts = []
    for p, r in on:
        parts.append('%s on (%s %s)' % (p, 'to' if r['connected'] else 'floating centre', r['net']))
    return '; '.join(parts)


def tap_support(lib, structure, policy):
    """{'ok', 'condition', 'codes', 'technology', 'source'} of the taps ``policy`` needs on ``structure``. Flux
    ``tap_capability`` (newer Flux versions; geometry probes on the DS technology) when this Flux has it: capable False
    refuses, capable but not at the defaults is allowed with its ``condition`` (e.g. a stacked secondary offset).
    Else the registry rule: the structure has a switch for every required tap."""
    need = [p for p, r in policy.items() if r['on']]
    if not need or lib is None:
        return {'ok': True, 'condition': None, 'codes': [], 'source': 'none'}
    case = lib.tap_case(structure, need) if hasattr(lib, 'tap_case') else None
    if case is not None:
        if case.get('capable') is None:
            # no probe drew the case (capable null, reason no_feasible_probe_found) -- not proven impossible:
            # allowed with a warning (undetermined)
            return {'ok': True, 'undetermined': True, 'reason': case.get('reason') or 'no_feasible_probe_found',
                    'condition': None, 'codes': case.get('codes') or [], 'technology': case.get('technology'),
                    'source': 'tap_capability'}
        # condition {param: coupling_gap, ge: g_min} is the necessary lower bound; status /
        # verified_interval / failures_above are additional information only
        info = {k: case[k] for k in ('status', 'verified_interval', 'failures_above') if case.get(k) is not None}
        return {'ok': bool(case.get('capable')), 'condition': None if case.get('at_defaults') else case.get('condition'),
                'codes': case.get('codes') or [], 'technology': case.get('technology'), 'source': 'tap_capability',
                'info': info}
    bad = [p for p in need if lib.entry(structure) and _tap_switch(lib, structure, p) is None]
    return {'ok': not bad, 'condition': None, 'codes': ['no_tap_switch'] if bad else [], 'source': 'registry'}


_OP_TXT = {'eq': '=', 'ne': '≠', 'lt': '<', 'le': '≤', 'gt': '>', 'ge': '≥', 'in': '∈', 'not_in': '∉'}


def condition_text(cond):
    """Readable text of a tap_capability ``condition``: a string as is, a rule expression (newer Flux versions) as
    ``coupling_gap ≥ 11.08`` / ``a ≥ 1 and b = x``."""
    if cond is None or isinstance(cond, str):
        return cond
    if isinstance(cond, dict):
        if 'all' in cond or 'any' in cond:
            key = 'all' if 'all' in cond else 'any'
            return (' and ' if key == 'all' else ' or ').join(condition_text(c) for c in cond[key])
        if 'not' in cond:
            return 'not (%s)' % condition_text(cond['not'])
        op = next((k for k in cond if k in _OP_TXT), None)
        left = cond.get('param') or json.dumps(cond.get('term'), ensure_ascii=False)
        if op:
            return '%s %s %s' % (left, _OP_TXT[op], cond[op])
    return json.dumps(cond, ensure_ascii=False)


def info_text(info):
    """``status=…, verified_interval=…, failures_above=…`` of a tap case (shown, never decisive)."""
    return ', '.join('%s=%s' % (k, json.dumps(v, ensure_ascii=False) if not isinstance(v, str) else v)
                    for k, v in (info or {}).items())


def tap_problem(lib, structure, policy):
    """Why ``structure`` cannot give the taps the topology needs (None when it can)."""
    sup = tap_support(lib, structure, policy)
    if sup['source'] == 'tap_capability':
        if sup['ok']:
            return None
        need = {p: r for p, r in policy.items() if r['on']}
        return ('%s cannot give the centre tap %s the topology needs on %s (%s; Flux tap_capability %s): centre taps '
                'are fixed by the circuit topology' % (structure, '+'.join(need), sup.get('technology'), tap_text(need),
                                                     ', '.join(sup['codes']) or 'incapable'))
    for port, r in policy.items():
        if not r['on']:
            continue
        if lib is not None and lib.entry(structure) and _tap_switch(lib, structure, port) is None:
            return '%s cannot give the centre tap %s the topology needs (%s): centre taps are fixed by the circuit topology' % (
                structure, port, tap_text({port: r}))
    return None


# ------------------------------------------------------------------------------------------------ parameter groups
def group_of(lib, structure, pname, part=None):
    """Form group of a Flux parameter: body / legs / tap / pgs / ring (Flux ``group`` when present)."""
    p = next((x for x in lib.parameters(structure) if x['name'] == pname), {}) if lib is not None else {}
    if p.get('group') in GROUPS:
        return p['group']
    part = part or p.get('part')
    if part == 'pgs' or pname.startswith('pgs_'):
        return 'pgs'
    if part in ('ring', 'ground_route') or pname.startswith('ring_') or pname == 'ground_route_width':
        return 'ring'
    legs = set(lib.leg_fields(structure)) if lib is not None else set()
    if pname in legs or pname in _LEG_NAMES or pname.endswith('terminal_gap'):
        return 'legs'
    if 'tap' in pname:
        return 'tap'
    return 'body'


def form(lib, structure):
    """{group: [catalog parameter + 'group' + 'store' (params | legs | pgs | ring) + 'key' (stored name)]} of a
    structure (catalog order). PGS / ring fields are stored under their registry short names."""
    shared = lib.shared()
    rev = {flux: (grp, short) for grp, m in shared.items() for short, flux in m.items()}
    out = {g: [] for g in GROUPS}
    store_as = {f['name']: f['store_as'] for f in ((lib.rules(structure) or {}).get('fields') or [])
                if f.get('store_as')} if hasattr(lib, 'rules') else {}
    for p in lib.parameters(structure):
        g = group_of(lib, structure, p['name'])
        row = dict(p, group=g)
        if p['name'] in store_as:                            # Flux form_rules store_as (newer Flux versions)
            sa = store_as[p['name']]
            row['store'], row['key'], row['group'] = sa['group'], sa['key'], sa['group']
        elif p['name'] in rev:
            row['store'], row['key'] = rev[p['name']][0], rev[p['name']][1]
            row['group'] = rev[p['name']][0]
        else:
            row['store'] = 'legs' if g == 'legs' else 'params'
            row['key'] = p['name']
        out[row['group']].append(row)
    return out


def applies(row, values, defaults=None, types=None):
    """Is a form field in effect for the current values? Flux ``enabled_when`` (flux.rule_expr.v1, evaluated with
    :func:`eval_rule`: present values kept, ``defaults`` only for missing ones, numbers normalized by ``types``) when
    the catalog has it, else the catalog ``applies`` ({param: [allowed values]})."""
    if 'enabled_when' in row:
        try:
            return bool(eval_rule(row['enabled_when'], values, defaults, types))
        except ValueError:
            return True
    vals = form_values(values, None, types)
    cond = row.get('applies') or {}
    for k, allowed in cond.items():
        if vals.get(k) not in (allowed if isinstance(allowed, list) else [allowed]):
            return False
    return True


def normalize_value(value, kind):
    """A form value as Flux check() reads it (Flux flux_form.normalize_value): '' -> null; for ``int`` /
    ``float`` parameters a numeric string or number -> number (an integral one -> int for ``int``: "2.0" -> 2);
    booleans and values that do not convert stay as they are (check() reports them). enum / bool strings unchanged."""
    if value == '':
        return None
    if kind not in ('int', 'float') or isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return value
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return value
    if not math.isfinite(number):
        return value
    if kind == 'int':
        return int(number) if number == int(number) else number
    return number


def form_values(values, defaults=None, types=None):
    """The values the form rules see: ``defaults`` only for parameters missing from ``values`` (a present value --
    hidden or null -- is kept: an imported legacy_implicit 1:1 keeps primary_turns = secondary_turns = 1), each
    normalized by its type (:func:`normalize_value`). Flux ``flux_api.form_values`` is the reference."""
    merged = dict(defaults or {})
    merged.update(values or {})
    types = types or {}
    return {k: normalize_value(v, types.get(k)) for k, v in merged.items()}


_OPS = ('eq', 'ne', 'lt', 'le', 'gt', 'ge', 'in', 'not_in')


def _num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _eq(a, b):
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if _num(a) and _num(b):
        return float(a) == float(b)
    return type(a) is type(b) and a == b


def eval_rule(expr, values, defaults=None, types=None):
    """Evaluate a Flux rule expression (flux.rule_expr.v1, Flux docs/FLUX_API.md "Rule expressions"; ``flux_api.eval_rule`` is the
    reference): :func:`form_values` (defaults only where missing, numbers normalized by ``types``, '' = null) first.
    Malformed nodes raise ValueError."""
    vals = form_values(values, defaults, types)

    def term(t):
        if isinstance(t, dict):
            if len(t) != 1:
                raise ValueError('malformed term %r' % (t,))
            (k, a), = t.items()
            if k == 'param':
                return vals.get(a)
            if k == 'abs':
                v = term(a)
                return abs(v) if _num(v) else None
            if k in ('sub', 'min', 'max', 'mod'):
                if not isinstance(a, list):
                    raise ValueError('malformed term %r' % (t,))
                xs = [term(x) for x in a]
                if not all(_num(x) for x in xs):
                    return None
                if k == 'sub':
                    if len(xs) != 2:
                        raise ValueError('sub needs two terms')
                    return xs[0] - xs[1]
                if k == 'mod':
                    if len(xs) != 2:
                        raise ValueError('mod needs two terms')
                    return None if xs[1] == 0 else xs[0] % xs[1]
                if not xs:
                    raise ValueError('%s needs terms' % k)
                return (min if k == 'min' else max)(xs)
            raise ValueError('unknown term %r' % k)
        if isinstance(t, list):
            raise ValueError('a list is only an in / not_in operand')
        return t

    def ev(e):
        if e is True or e is False:
            return e
        if not isinstance(e, dict):
            raise ValueError('malformed expression %r' % (e,))
        if set(e) == {'all'} or set(e) == {'any'}:
            k = next(iter(e))
            if not isinstance(e[k], list):
                raise ValueError('%s needs a list' % k)
            rs = [ev(x) for x in e[k]]
            return all(rs) if k == 'all' else any(rs)
        if set(e) == {'not'}:
            return not ev(e['not'])
        ops = [k for k in e if k in _OPS]
        left_keys = [k for k in e if k in ('param', 'term')]
        if len(ops) != 1 or len(left_keys) != 1 or len(e) != 2:
            raise ValueError('malformed comparison %r' % (e,))
        left = vals.get(e['param']) if left_keys[0] == 'param' else term(e['term'])
        op, right = ops[0], e[ops[0]]
        if op in ('in', 'not_in'):
            if not isinstance(right, list):
                raise ValueError('%s needs a list' % op)
            hit = any(_eq(left, r) for r in right)
            return hit if op == 'in' else not hit
        right = term(right)
        if op == 'eq':
            return _eq(left, right)
        if op == 'ne':
            return not _eq(left, right)
        if not (_num(left) and _num(right)):
            return False
        return {'lt': left < right, 'le': left <= right, 'gt': left > right, 'ge': left >= right}[op]
    return ev(expr)


def rule_violations(lib, structure, params):
    """[{code, message_zh, fields}] of the Flux form constraints (form_rules, list order = check()'s precedence) that
    ``params`` violate; [] without form rules."""
    rules = lib.rules(structure) if lib is not None and hasattr(lib, 'rules') else None
    if not rules:
        return []
    out = []
    for c in rules.get('constraints') or []:
        try:
            types = rules.get('types') or lib.types(structure)
            bad = eval_rule(c.get('when', True), params, rules.get('defaults'), types) and \
                ('require' in c and not eval_rule(c['require'], params, rules.get('defaults'), types))
        except ValueError:
            continue
        if bad:
            out.append({'code': c['code'], 'message_zh': c.get('message_zh'), 'fields': c.get('fields') or []})
    return out


# ------------------------------------------------------------------------------------------------ port layouts
def _subject(params, name):
    if name == 'smaller_turns':          # nested layouts by the parity of the smaller winding
        a, b = params.get('primary_turns'), params.get('secondary_turns')
        return None if a is None or b is None else min(float(a), float(b))
    return params.get(name)


def _pred(params, pred):
    """One registry port-layout predicate: [name, integer | half | odd | even] or [a, op, b] (names or numbers); a
    rule expression (dict / bool, flux.rule_expr.v1) is evaluated with :func:`eval_rule`."""
    if isinstance(pred, (dict, bool)):
        try:
            return bool(eval_rule(pred, params))
        except ValueError:
            return False

    def val(x):
        return _subject(params, x) if isinstance(x, str) else x
    if len(pred) == 2:
        v = _subject(params, pred[0])
        if v is None:
            return False
        try:
            v = float(v)
        except (TypeError, ValueError):
            return False
        if pred[1] == 'integer':
            return v == int(v)
        if pred[1] == 'half':
            return v * 2 == int(v * 2) and v != int(v)
        if pred[1] in ('odd', 'even'):
            return v == int(v) and (int(v) % 2 == 1) == (pred[1] == 'odd')
        return False
    a, op, b = val(pred[0]), pred[1], val(pred[2])
    if a is None or b is None:
        return False
    a, b = float(a), float(b)
    return {'==': a == b, '<': a < b, '>': a > b, '<=': a <= b, '>=': a >= b, '!=': a != b}.get(op, False)


def layout_of(lib, structure, values):
    """The registry port layout of ``values`` (full Flux parameters): the first whose ``set`` and ``when`` hold."""
    def when_ok(lay):
        w = lay.get('when')
        if isinstance(w, (dict, bool)):
            return _pred(values, w)
        return all(_pred(values, p) for p in w or [])
    hits = [lay for lay in lib.port_layouts(structure)
            if all(values.get(k) == v for k, v in (lay.get('set') or {}).items())
            and all(values.get(k, v) == v for k, v in (lay.get('implies') or {}).items())   # Flux: implied, not written
            and when_ok(lay)]
    # the most specific layout first (a layout with an empty ``set`` is the structure's default placement)
    hits.sort(key=lambda lay: -len(lay.get('set') or {}))
    return hits[0] if hits else None


def _signature(lay, move='R0'):
    sx, sy = _MOVES[move]
    sides = {}
    for port, (side, order) in (lay.get('ports') or {}).items():
        if sy < 0 and side in ('top', 'bottom'):
            side = {'top': 'bottom', 'bottom': 'top'}[side]
        if sx < 0 and side in ('left', 'right'):
            side = {'left': 'right', 'right': 'left'}[side]
        o = order * (sx if side in ('top', 'bottom') else sy)
        sides.setdefault(side, []).append((o, port))
    return {s: [p for _, p in sorted(v)] for s, v in sides.items()}


def compatible(lay_a, lay_b):
    """The orientation move (R0 / MY / MX / R180) that gives layout b the main-port sides and order of layout a,
    or None (Flux contract: the Active legs fix sides and order)."""
    if not lay_a or not lay_b:
        return None
    want = _signature(lay_a)
    for move in _MOVES:
        if _signature(lay_b, move) == want:
            return move
    return None


# ------------------------------------------------------------------------------------------------ entries
def default_entry(family, variant, magnet, lib=None):
    st = stock(family, variant, magnet['name'], magnet['class'], lib)
    return {'class': magnet['class'], 'structure': st['structure'], 'mode': 'footprint',
            'params': {}, 'legs': {}, 'pgs': {}, 'ring': {}}


def _clean(entry):
    out = {'class': entry.get('class'), 'structure': entry.get('structure')}
    if entry.get('mode', 'footprint') != 'footprint':
        out['mode'] = entry['mode']
    for k in ('params', 'legs', 'pgs', 'ring', 'layers'):
        v = {a: b for a, b in (entry.get(k) or {}).items() if b is not None and b != ''}
        if v:
            out[k] = v
    return out


def is_stock(entry, stock_structure):
    """True when an entry asks for nothing beyond the stock magnet (same structure, no explicit values). ``layers``
    only describes the pre-simulation / EM geometry (docs/PASSIVE.md), so it never makes a magnet switched."""
    e = _clean(entry)
    return e.get('structure') == stock_structure and not any(k in e for k in ('mode', 'params', 'legs', 'pgs', 'ring'))


def normalize(project, lib=None, strict=True):
    """The validated ``magnetics`` of a project ({} when absent): known magnets, class fixed by the graph, structure
    of that class (checked against the Flux registry when ``lib`` is given), known keys. Stock entries are kept
    (they say "use the stock magnet" explicitly) but carry no override. Raises SelectionError."""
    sel = project.get(KEY)
    if not sel:
        return {}
    if not isinstance(sel, dict):
        raise SelectionError('magnetics must be {magnet instance: {...}}')
    mags = {m['name']: m for m in magnets(project['family'], project['variant'], project.get('naming') or 'v1')}
    out = {}
    for name, entry in sel.items():
        if name not in mags:
            raise SelectionError('%s/%s has no magnet %s (available: %s)' % (project['family'], project['variant'], name,
                                                                ', '.join(mags)))
        if not isinstance(entry, dict):
            raise SelectionError('magnetics.%s must be an object' % name)
        unknown = set(entry) - ENTRY_KEYS
        if unknown and strict:
            raise SelectionError('magnetics.%s has unknown fields %s (available: %s)' % (name, sorted(unknown), sorted(ENTRY_KEYS)))
        cls = mags[name]['class']
        entry, _ = strip_geometry(entry)            # an old project's sizes are ignored (geometry is Flux's)
        if entry.get('class') not in (None, cls):
            raise SelectionError('the class of magnetics.%s is fixed by the circuit graph (%s), not %s' % (name, cls, entry['class']))
        e = dict(entry, **{'class': cls})
        if not e.get('structure'):
            e['structure'] = stock(project['family'], project['variant'], name, cls, lib)['structure']
        if e.get('mode', 'footprint') not in MODES:
            raise SelectionError('magnetics.%s.mode must be %s' % (name, ' | '.join(MODES)))
        for k in ('params', 'legs', 'pgs', 'ring', 'layers'):
            if e.get(k) is not None and not isinstance(e[k], dict):
                raise SelectionError('magnetics.%s.%s must be an object' % (name, k))
        # metal roles of the realized design (pre-simulation / EM hand-off only)
        bad = [r for r, m in (e.get('layers') or {}).items() if m is not None and not (isinstance(m, str) and m)]
        if bad:
            raise SelectionError('magnetics.%s.layers.%s must be metal names' % (name, ','.join(bad)))
        policy = tap_policy(project['family'], project['variant'], name, lib)
        # a tap switch written anywhere (params, legs, ...) must match the topology; a magnet without that tap port
        # must keep it off
        want = {TAP_SWITCH[p]: r['on'] for p, r in policy.items()}
        for sec in ('params', 'legs', 'pgs', 'ring'):
            for key, v in (e.get(sec) or {}).items():
                if key in TAP_SWITCH.values():
                    on = want.get(key, False)
                    if v is not None and (not isinstance(v, bool) or v != on):
                        raise SelectionError('magnetics.%s.%s.%s=%r: centre taps are fixed by the circuit topology (%s); it must be %s'
                                             % (name, sec, key, v, tap_text(policy), on))
        why = tap_problem(lib, e['structure'], policy) if lib is not None else None
        if why:
            raise SelectionError('magnetics.%s: %s' % (name, why))
        stock_structure = stock(project['family'], project['variant'], name, cls)['structure']
        if lib is not None and not is_stock(e, stock_structure):
            allowed = lib.structures(cls)
            if e['structure'] not in allowed:
                raise SelectionError('magnetics.%s: %s is not a %s structure (Flux registry: %s)'
                                     % (name, e['structure'], cls, ', '.join(allowed)))
            names = {p['name'] for p in lib.parameters(e['structure'])}
            bad = sorted(k for k in list((e.get('params') or {})) + [k for k in (e.get('legs') or {}) if k not in _LEG_EXTRA]
                         if k not in names)
            if bad and strict:
                raise SelectionError('magnetics.%s: %s has no parameter %s' % (name, e['structure'], ', '.join(bad)))
            shared = lib.shared()
            for grp in ('pgs', 'ring'):
                bad = sorted(set(e.get(grp) or {}) - set(shared.get(grp, {})))
                if bad and strict:
                    raise SelectionError('magnetics.%s.%s has no field %s (available: %s)'
                                         % (name, grp, ', '.join(bad), ', '.join(shared.get(grp, {}))))
            lay = (e.get('legs') or {}).get('layout')
            if lay and lay not in [x['id'] for x in lib.port_layouts(e['structure'])]:
                raise SelectionError('magnetics.%s: %s has no port layout %s' % (name, e['structure'], lay))
            if strict:
                bad = value_errors(lib, e)
                if bad:
                    raise SelectionError('magnetics.%s: %s' % (name, '; '.join(bad)))
        out[name] = _clean(e)
    return out


def value_errors(lib, entry):
    """Type / range / option errors of an entry's values (refused when stored, not only by check())."""
    structure = entry['structure']
    rows = {p['name']: p for p in lib.parameters(structure)}
    shared = lib.shared()
    items = [(k, v) for sec in ('params', 'legs') for k, v in (entry.get(sec) or {}).items()
             if k not in ('layout', 'shift_um', 'pitch_um')]
    items += [(shared[grp][k], v) for grp in ('pgs', 'ring') for k, v in (entry.get(grp) or {}).items()
              if k in shared.get(grp, {})]
    out = []
    for k, v in items:
        row = rows.get(k)
        if row is None or v is None:
            continue
        typ = row.get('type')
        if typ == 'bool':
            if not isinstance(v, bool):
                out.append('%s=%r is not true/false' % (k, v))
            continue
        if typ == 'enum':
            if v not in (row.get('options') or []):
                out.append('%s=%r is not one of %s' % (k, v, row.get('options')))
            continue
        if typ in ('int', 'float'):
            x = normalize_value(v, typ)
            if isinstance(x, bool) or not isinstance(x, (int, float)):
                out.append('%s=%r is not a number' % (k, v))
                continue
            if typ == 'int' and x != int(x):
                out.append('%s=%r must be an integer' % (k, v))
            if row.get('min') is not None and x < row['min'] or row.get('max') is not None and x > row['max']:
                out.append('%s=%r is outside [%s, %s]' % (k, v, row.get('min'), row.get('max')))
    return out


def flux_design(family, variant, name, entry, lib):
    """Full Flux design {model, parameters} of an entry: Flux defaults < stock values (same structure, numeric) <
    the entry's params, port layout ``set``, legs, PGS / ring. ``auto`` stock values keep the Flux default."""
    structure = entry['structure']
    values = lib.defaults(structure)
    st = stock(family, variant, name, entry.get('class'), lib)
    # stock values of the same names (Flux's canonical copy on a switch: turns, widths, spacing, gaps, PGS / ring)
    # (a name whose meaning differs between the structures is not copied: registry ``aliases``, e.g. stacked
    # coupling_gap = secondary radial offset, coplanar coupling_gap = ring edge gap)
    other = set((lib.entry(structure).get('aliases') or {})) | set((lib.entry(st['structure']).get('aliases') or {})) \
        if st['structure'] != structure else set()
    values.update({k: v for k, v in st['params'].items() if k in values and v != 'auto' and k not in other})
    if st['structure'] != structure:
        values.pop('tap_lead_end', None)
        # the ports the magnet uses switch on (CT -> center_tap ...), as flux_api.switch_structure does
        ports = next((m['ports'] for m in magnets(family, variant) if m['name'] == name), [])
        for std, row in (lib.entry(structure).get('ports') or {}).items():
            if row.get('switch') and row['switch'] in values:
                values[row['switch']] = std in ports
        for k, f in ((p['name'], p) for p in lib.parameters(structure)):
            if f.get('type') == 'int' and isinstance(values.get(k), float):
                values[k] = int(round(values[k]))
    legs = dict(entry.get('legs') or {})
    lay = legs.pop('layout', None)
    for k in _LEG_EXTRA:
        legs.pop(k, None)
    if lay:
        row = next((x for x in lib.port_layouts(structure) if x['id'] == lay), None)
        values.update((row or {}).get('set') or {})
    values.update(entry.get('params') or {})
    values.update(legs)
    for grp in ('pgs', 'ring'):
        for short, v in (entry.get(grp) or {}).items():
            values[lib.shared()[grp][short]] = v
    # the DS structure decides the taps, after every user section (legs could override them); a tap port the magnet
    # does not have is off
    policy = tap_policy(family, variant, name, lib)
    for port in ('CT', 'PCT', 'SCT'):
        sw = _tap_switch(lib, structure, port)
        if sw and sw in values:
            values[sw] = bool(policy.get(port, {}).get('on', False))
    # sent as check() reads them: numbers normalized by type ("2" -> 2); a null optional field stays out (= default)
    values = form_values(values, None, lib.types(structure))
    return {'model': structure, 'parameters': {k: v for k, v in values.items() if v is not None}}


def selection_flags(family, variant, name, entry, lib=None):
    """What the selection fixes for a magnet cell, without geometry: {structure, layout, flags} with ``flags`` =
    {Flux parameter: bool} of the PGS / GND ring switches and the centre-tap switches the topology sets, and the
    ``set`` values of the chosen port layout (leg direction / terminal side). Without Flux only the switches the
    entry names (shared short names of the registry default) and the taps are known."""
    structure = entry['structure']
    if lib is not None:
        full = flux_design(family, variant, name, entry, lib)['parameters']
        shared = lib.shared() or _DEFAULT_SHARED
        names = [shared.get(grp, {}).get(k) for grp in TOPOLOGY_KEYS if grp != 'legs' for k in TOPOLOGY_KEYS[grp]]
        flags = {n: full[n] for n in names if n and n in full}
        for port in ('CT', 'PCT', 'SCT'):
            sw = _tap_switch(lib, structure, port)
            if sw and sw in full:
                flags[sw] = full[sw]
        lay = (entry.get('legs') or {}).get('layout')
        row = next((x for x in lib.port_layouts(structure) if x['id'] == lay), None) if lay else layout_of(lib, structure, full)
        if row:
            flags.update({k: full.get(k, v) for k, v in (row.get('set') or {}).items()})
        return {'structure': structure, 'layout': (row or {}).get('id'), 'ports': (row or {}).get('ports'),
                'flags': flags}
    flags = {_DEFAULT_SHARED[grp][k]: v for grp in ('pgs', 'ring') for k, v in (entry.get(grp) or {}).items()
             if k in _DEFAULT_SHARED[grp]}
    for port, r in tap_policy(family, variant, name).items():
        flags[TAP_SWITCH[port]] = bool(r['on'])
    return {'structure': structure, 'layout': (entry.get('legs') or {}).get('layout'), 'ports': None, 'flags': flags}


def _pdk(project):
    from .passive_model import pdk_id
    try:
        return pdk_id(project)
    except Exception:  # noqa: BLE001 - an unknown PDK keeps every check
        return None


def check(family, variant, sel, lib, pdk=None):
    """{magnet: {ok, errors, warnings, layout, move}}: Flux offline check of each entry plus the DS rules (centre
    taps, layer roles, port layout against the stock one)."""
    out = {}
    names = list(sel)
    designs = [flux_design(family, variant, n, sel[n], lib) for n in names]
    results = lib.check(designs) if designs else []
    mags = {m['name']: m for m in magnets(family, variant)}
    for n, d, r in zip(names, designs, results):
        r = dict(r)
        r.setdefault('errors', [])
        r['warnings'] = list(r.get('warnings') or [])
        for e in r['errors'] + r['warnings']:
            if e.get('code') and not e.get('reason'):
                e['reason'] = lib.reason_text(e['code'])
        # Flux form rules (when Flux has them): the same verdict as check(), evaluated locally (live form)
        r['rules'] = rule_violations(lib, d['model'], d['parameters'])
        policy = tap_policy(family, variant, n, lib)
        sup = tap_support(lib, d['model'], policy)
        r['tap'] = sup
        cond = sup.get('condition')
        met = None
        if isinstance(cond, (dict, bool)):
            try:
                met = bool(eval_rule(cond, d['parameters'], lib.defaults(d['model']), lib.types(d['model'])))
            except ValueError:
                met = None
        r['tap']['condition_met'] = met
        if cond and met is not True:
            r['warnings'].append({'code': 'tap_condition', 'part': 'tap',
                                  'message': 'centre tap %s on %s needs: %s%s%s' % (
                                      '+'.join(p for p, x in policy.items() if x['on']), sup.get('technology'),
                                      condition_text(cond), ' (not met by the current parameters)' if met is False else '',
                                      (' (information only: %s)' % info_text(sup['info'])) if sup.get('info') else '')})
        if sup.get('undetermined'):
            r['warnings'].append({'code': 'tap_undetermined', 'part': 'tap',
                                  'message': 'centre tap %s on %s undetermined (Flux %s; no probe drew a feasible case, '
                                             'which does not prove it impossible): allowed, please confirm the geometry' % (
                                      '+'.join(p for p, x in policy.items() if x['on']), sup.get('technology'),
                                      sup.get('reason'))})
        roles = set(lib.catalog_entry(d['model']).get('layer_roles') or ()) if hasattr(lib, 'catalog_entry') else set()
        typo = sorted(set((sel[n].get('layers') or {})) - roles) if roles else []
        if typo:
            r['warnings'].append({'code': 'unknown_layer_role', 'part': 'design',
                                  'message': 'magnetics.%s.layers names layer roles %s does not have: %s (ignored; available: %s)'
                                             % (n, d['model'], ', '.join(typo), ', '.join(sorted(roles)))})
        r['ground'] = ground_state(lib, d['model'], d['parameters'])
        lay = layout_of(lib, d['model'], d['parameters'])
        st = stock(family, variant, n, mags.get(n, {}).get('class'), lib)
        base = None
        if st['structure']:
            sd = lib.defaults(st['structure'])
            sd.update({k: v for k, v in st['params'].items() if k in sd and v != 'auto'})
            if st['params'].get('turns') == 'auto':
                sd['turns'] = 1
            base = layout_of(lib, st['structure'], sd)
        move = compatible(base, lay) if base and lay else None
        r['layout'] = lay['id'] if lay else None
        r['stock_layout'] = base['id'] if base else None
        r['move'] = move
        if lay is None and lib.port_layouts(d['model']):
            r['warnings'].append({'code': 'no_port_layout', 'part': 'legs',
                                  'message': 'the current parameters match no registered port layout of %s' % d['model']})
        out[n] = r
    # Flux extent (newer Flux versions): ring / PGS extents below the coil, estimated without drawing
    ext = lib.extent(designs) if designs and hasattr(lib, 'extent') else None
    for n, x in zip(names, ext or []):
        for w in (x or {}).get('warnings') or []:
            if w.get('code') in ('ring_extent_below_coil', 'pgs_extent_below_coil'):
                w = dict(w, part='pgs' if w['code'].startswith('pgs') else 'ring')
                # the estimate includes legs / TAP / PGS / ring, +- uncertainty_um
                if (x or {}).get('uncertainty_um') is not None and 'uncertainty_um' not in str(w.get('message')):
                    w['message'] = '%s (estimate ±%g µm)' % (w.get('message') or w['code'], x['uncertainty_um'])
                out[n]['warnings'].append(w)
    return out


def ground_state(lib, structure, params):
    """{'on', 'switch_any', 'source'}: does the magnet have a GND terminal (magnetic port revision 2)? Flux
    ``ground_ports.GND.switch_any`` when the registry has it, else the DS rule (PGS or ring, absent = on)."""
    rule = lib.ground_rule(structure) if lib is not None and hasattr(lib, 'ground_rule') else None
    keys = list((rule or {}).get('switch_any') or ('pgs_enabled', 'ring_enabled'))
    on = any(bool((params or {}).get(k, True)) for k in keys)
    return {'on': on, 'switch_any': keys, 'source': 'flux ground_ports' if rule else 'ds rule'}


def drawn_magnets(project, lib=None):
    """{magnet cell: {'magnet', 'structure', 'symbol_shape', 'switched', 'ground', 'source'}} of a project: what its
    magnets are (the ``magnetics`` entry, else the stock magnet), for the schematic symbol and the GND pin of a design
    that has no layout yet (docs/PASSIVE.md "GND pin"). Without Flux a structure can be None (no stock name): the
    symbol is the pack's and only the PGS / ring switches count."""
    from . import passive_class
    family, variant = project['family'], project['variant']
    sel = normalize(project, lib, strict=False)
    registry = lib.registry if lib is not None and hasattr(lib, 'registry') else passive_class.default_registry()
    out = {}
    for m in magnets(family, variant, project.get('naming') or 'v1'):
        st = stock(family, variant, m['name'], m['class'], lib)
        entry = sel.get(m['name']) or default_entry(family, variant, m, lib)
        structure = entry.get('structure')
        if lib is not None and structure:
            params = flux_design(family, variant, m['name'], entry, lib)['parameters']
        else:
            params = dict(st['params'] if st['structure'] == structure else {})
            params.update(entry.get('params') or {})
            params.update(selection_flags(family, variant, m['name'], entry)['flags'])
        ground = ground_state(lib, structure, params)
        out[m['cell']] = {'magnet': m['name'], 'structure': structure,
                          'symbol_shape': passive_class.symbol_shape(registry, structure),
                          'switched': structure != st['structure'], 'ground': ground['on'],
                          'source': 'project selection' if m['name'] in sel else 'stock magnet'}
    return out


def active_signature(lib, family, variant, name):
    """flux.active_signature.v1 of a magnet's stock leg layout (the legs Active has planned) or None."""
    mag = next((m for m in magnets(family, variant) if m['name'] == name), None)
    if mag is None:
        return None
    st = stock(family, variant, name, mag['class'], lib)
    if not st['structure']:
        return None
    sd = lib.defaults(st['structure'])
    sd.update({k: v for k, v in st['params'].items() if k in sd and v != 'auto'})
    if st['params'].get('turns') == 'auto':
        sd['turns'] = 1
    lay = layout_of(lib, st['structure'], sd)
    if not lay:
        return None
    return {'schema': 'flux.active_signature.v1', 'class': mag['class'],
            'legs': [{'port': p, 'side': side, 'order': order} for p, (side, order) in lay['ports'].items()]}


def feasible_layout_ids(lib, family, variant, name, structure):
    """Port layouts of ``structure`` that keep the Active legs (Flux feasible_layouts, ``set`` not null), or None
    when this Flux has no feasible_layouts (callers fall back to :func:`compatible`)."""
    if lib is None or 'feasible_layouts' not in getattr(lib, 'features', ()):
        return None
    sig = active_signature(lib, family, variant, name)
    if sig is None:
        return None
    res = lib.feasible_layouts(sig)
    if not res:
        return None
    return [x['layout'] for x in res.get('layouts') or [] if x.get('structure') == structure and x.get('set') is not None]


def digest(sel):
    """``passive_selection`` digest: SHA-256 of the canonical cleaned selection (no provenance, no paths)."""
    data = {k: _clean(v) for k, v in sorted((sel or {}).items())}
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def overrides(project, lib=None):
    """{magnet: entry} of the entries that differ from the stock magnet (what has to be applied)."""
    out = {}
    for name, e in normalize(project, lib, strict=lib is not None).items():
        st = stock(project['family'], project['variant'], name, e['class'], lib)
        if not is_stock(e, st['structure']):
            out[name] = e
    return out


def record(project, lib=None):
    """The ``passive_selection`` record of a project (None without a non-empty selection): cleaned entries, digest,
    the stock structure of each magnet and the Flux provenance (not part of the digest)."""
    sel = normalize(project, lib, strict=lib is not None)
    if not sel:
        return None
    stocks = {n: stock(project['family'], project['variant'], n, e['class'], lib)['structure'] for n, e in sel.items()}
    rec = {'schema': SCHEMA, 'magnets': sel, 'digest': digest(sel), 'stock': stocks,
           'switched': sorted(n for n, e in sel.items() if not is_stock(e, stocks[n]))}
    if lib is not None:
        rec['flux'] = lib.provenance()
    return rec


def switch_specs(project, lib=None):
    """``passive_switch`` specs ({magnet: {structure, mode, overrides, pgs, ring, legs}}) of the non-stock entries.
    ``overrides`` are the Flux names of params + leg fields (+ the chosen port layout's ``set``); ``pgs`` / ``ring``
    are applied to the reference magnet before the switch (Flux keeps the old PGS / ring)."""
    specs = {}
    for name, e in overrides(project, lib).items():
        ov = dict(e.get('params') or {})
        legs = dict(e.get('legs') or {})
        lay = legs.pop('layout', None)
        targets = {k: legs.pop(k) for k in ('shift_um', 'pitch_um') if k in legs}
        ov.update(legs)
        if lay and lib is not None:
            row = next((x for x in lib.port_layouts(e['structure']) if x['id'] == lay), None)
            ov.update((row or {}).get('set') or {})
        spec = {'structure': e['structure'], 'mode': e.get('mode', 'footprint')}
        if lay:
            spec['layout_pref'] = lay              # preferred port layout of the structure switch
        if ov:
            spec['overrides'] = ov
        if targets:
            spec['legs'] = targets
        for grp in ('pgs', 'ring'):
            if e.get(grp):
                spec[grp] = dict(e[grp])
        specs[name] = spec
    return specs


def not_in_reference(project, lib):
    """['L_TANK: structure x', ...] of selected structures / layouts that the pinned layout Flux lacks (compat)."""
    out = []
    if lib is None or not getattr(lib, 'compat', None):
        return out
    for name, e in overrides(project, lib).items():
        if lib.in_reference(e['structure']) is False:
            out.append('%s: structure %s' % (name, e['structure']))
        lay = (e.get('legs') or {}).get('layout')
        if lay and lib.in_reference(e['structure'], lay) is False:
            out.append('%s: leg layout %s' % (name, lay))
    return out


def shield_mismatch(wanted, iface):
    """['L_TAIL.pgs_enabled=False（版图画成 True）', ...]: shield switches ({magnet: {flux name: value}}) the layout
    interface does not draw (an absent switch is on). Native export refuses them (explicit switches are required)."""
    drawn = {m['name']: (m.get('design') or {}).get('parameters') or {}
             for m in (iface.get('passive') or {}).get('magnets') or []}
    return ['%s.%s=%s (layout draws %s)' % (n, k, v, drawn.get(n, {}).get(k, True))
            for n, want in wanted.items() for k, v in want.items() if bool(drawn.get(n, {}).get(k, True)) != bool(v)]


_SIZE_FIT = {'footprint': ('inner_diameter', 'leg_length'), 'mean_diameter': ('inner_diameter', 'leg_length'),
             'exact': ()}
_DEFAULT_SHARED = {'pgs': {'enabled': 'pgs_enabled', 'connect_ring': 'pgs_connect_ring'},
                   'ring': {'enabled': 'ring_enabled'}}


def _same_value(a, b):
    if isinstance(a, bool) or isinstance(b, bool):
        return bool(a) == bool(b)
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(float(a) - float(b)) <= 1e-6 * max(1.0, abs(float(a)), abs(float(b)))
    try:
        return abs(float(a) - float(b)) <= 1e-6 * max(1.0, abs(float(a)))
    except (TypeError, ValueError):
        return a == b


def interface_mismatch(project, specs, iface, shared=None):
    """['L_TANK.pgs_enabled=False（接口画成 True）', ...]: what a supplied layout interface draws differently from the
    project's selection (same requirements as a generated interface) -- structure,
    shield switches (an absent switch is on), the centre taps the topology connects and the parameters the user set
    (``params`` / leg fields; the size-fit outputs of footprint / mean_diameter excepted)."""
    shared = shared or _DEFAULT_SHARED
    drawn = {m['name']: m for m in (iface.get('passive') or {}).get('magnets') or []}
    out = []
    for name, spec in sorted(specs.items()):
        m = drawn.get(name)
        if m is None:
            out.append('%s: absent from interface' % name)
            continue
        model = m.get('structure') or (m.get('design') or {}).get('model')
        params = (m.get('design') or {}).get('parameters') or {}
        if model != spec['structure']:
            out.append('%s structure: selected %s / interface %s' % (name, spec['structure'], model))
            continue
        want = {shared[grp][k]: v for grp in ('pgs', 'ring') for k, v in (spec.get(grp) or {}).items()
                if k in ('enabled', 'connect_ring') and k in shared.get(grp, {})}
        out += shield_mismatch({name: want}, iface)
        pol = tap_policy(project['family'], project['variant'], name)
        for port, r in pol.items():
            sw = TAP_SWITCH[port]
            # a tap net other devices use must be drawn as the topology says; a floating centre (class_b cmos TAP)
            # is not checked: the layout template and the pack recipe differ there (layout-side request 5)
            if r.get('connected') and sw in params and bool(params[sw]) != bool(r['on']):
                out.append('%s.%s=%s (topology requires %s)' % (name, sw, params[sw], r['on']))
        skip = set(_SIZE_FIT.get(spec.get('mode', 'footprint'), ()))
        for k, v in sorted((spec.get('overrides') or {}).items()):
            if k in skip or k in TAP_SWITCH.values() or v is None:
                continue
            if k not in params:
                out.append('%s.%s=%s (parameter missing from interface)' % (name, k, v))
            elif not _same_value(v, params[k]):
                out.append('%s.%s=%s (interface draws %s)' % (name, k, v, params[k]))
    return out


def tap_short(policy):
    """Short tap state for the one-line summary: ``CT→VDD``, ``PCT/SCT→MID``, ``CT open``, ``no tap``."""
    on = [p for p, r in policy.items() if r['on']]
    if not on:
        return ('%s open' % '/'.join(policy)) if policy else 'no tap'
    nets = sorted({policy[p]['net'] for p in on})
    if len(nets) == 1:
        return '%s→%s' % ('/'.join(on), nets[0])
    return ' '.join('%s→%s' % (p, policy[p]['net']) for p in on)


def summary_short(sel, family, variant, models=None):
    """The Studio header line (fits beside the buttons): ``Passive: L_TANK default·CT→VDD | L_TAIL octagonal*·no tap``
    (``*`` = parameters changed); :func:`summary` is the full text (tooltip)."""
    sel = sel or {}
    parts = []
    for m in magnets(family, variant):
        e = sel.get(m['name'])
        name = 'default'
        if e:
            name = str(e.get('structure') or 'default').replace('_inductor', '').replace('_transformer', '')
            if any(e.get(k) for k in ('legs', 'pgs', 'ring')):
                name += '*'
        txt = '%s %s·%s' % (m['name'], name, tap_short(tap_policy(family, variant, m['name'])))
        if (models or {}).get(m['name']):
            txt += '·' + models[m['name']]          # pre-simulation model (passive_model.summary_text)
        parts.append(txt)
    return 'Passive: ' + (' | '.join(parts) if parts else 'no magnets')


def summary(sel, family=None, variant=None, models=None):
    """One line for the Studio: ``Passive structures: L_TANK=octagonal_inductor, CT on (to VDD) · L_TAIL=default, no centre tap``;
    without family / variant only the selected magnets."""
    sel = sel or {}
    names = [m['name'] for m in magnets(family, variant)] if family and variant else list(sel)
    if not names:
        return 'Passive structures: pack defaults'
    parts = []
    for n in names:
        e = sel.get(n)
        txt = '%s=%s' % (n, e.get('structure') if e else 'default')
        extra = [k for k in ('legs', 'pgs', 'ring') if (e or {}).get(k)]
        if extra:
            txt += ' (changed %s)' % '/'.join(extra)
        if family and variant:
            txt += ', ' + tap_text(tap_policy(family, variant, n))
        if (models or {}).get(n):
            txt += ', pre-simulation model ' + models[n]
        parts.append(txt)
    return 'Passive structures: ' + ' · '.join(parts)


def set_item(project, key, value):
    """``--set magnetics.<M>.<field>[.<sub>]=value`` (CLI): structure, mode, params.<p>, legs.<p>, pgs.<k>, ring.<k>;
    ``magnetics.<M>=null`` / ``magnetics=null`` removes."""
    parts = key.split('.')
    if parts[0] != KEY:
        raise SelectionError(key)
    if len(parts) == 1:
        if value is None:
            project.pop(KEY, None)
        elif isinstance(value, dict):
            project[KEY] = value
        else:
            raise SelectionError('magnetics=… needs a JSON object or null')
        return project
    sel = project.setdefault(KEY, {})
    name = parts[1]
    if len(parts) == 2:
        if value is None:
            sel.pop(name, None)
        elif isinstance(value, dict):
            sel[name] = value
        elif isinstance(value, str):
            sel.setdefault(name, {})['structure'] = value
        else:
            raise SelectionError('magnetics.%s=… needs a structure name, a JSON object or null' % name)
    elif len(parts) == 3 and parts[2] in ('structure', 'class'):
        sel.setdefault(name, {})[parts[2]] = value
    elif (len(parts) == 3 and parts[2] == 'mode') or (len(parts) >= 3 and parts[2] in ('params', 'layers')) or (
            len(parts) == 4 and parts[2] in TOPOLOGY_KEYS and parts[3] not in TOPOLOGY_KEYS[parts[2]]):
        raise SelectionError('%s: %s; DS keeps structure, legs.layout, pgs.enabled / connect_ring and ring.enabled'
                             % (key, GEOMETRY_NOTE))
    elif len(parts) == 4 and parts[2] in TOPOLOGY_KEYS:
        grp = sel.setdefault(name, {}).setdefault(parts[2], {})
        if value is None:
            grp.pop(parts[3], None)
        else:
            grp[parts[3]] = value
    else:
        raise SelectionError('unknown %s (available: magnetics.<M>.structure, magnetics.<M>.legs.layout, '
                             'magnetics.<M>.pgs.enabled|connect_ring, magnetics.<M>.ring.enabled)' % key)
    if not sel:
        project.pop(KEY, None)
    return project


# ------------------------------------------------------------------------------------------------ CLI (launch passive)
def cli_register(sub):
    c = sub.add_parser('passive', help='magnetic structure selection from the Flux library: status / list / show / '
                                       'check (docs/PASSIVE.md); choose with launch project --set magnetics.<M>.structure=…',
                       description='Flux structure library (fluxlink discovery) and the project selection "magnetics".')
    ps = c.add_subparsers(dest='passive_command', metavar='<passive command>')
    ps.required = True
    ps.add_parser('status', help='where Flux was found (discovery order, candidates), revision, catalog sha256')
    x = ps.add_parser('list', help='registered structures (class, symbol shape, port layouts, model pack, form groups)')
    x.add_argument('--class', dest='cls', choices=('inductor', 'transformer'))
    x.add_argument('--structure', help='one structure: its full parameter form')
    x = ps.add_parser('show', help='magnets of a structure / project: class, stock structure, selection, allowed structures')
    x.add_argument('family', nargs='?')
    x.add_argument('--variant')
    x.add_argument('--project', help='project JSON (its magnetics selection is shown and checked)')
    x = ps.add_parser('check', help='check a project selection offline with Flux (reason codes); exit 2 on an error')
    x.add_argument('project')
    from .passive_model import cli_register as model_register
    model_register(ps)


def library_for(project=None):
    """The Flux library with its tap probes on the project PDK's technology (fluxlink.library; no project: the
    default snapshot). Raises fluxlink.FluxUnavailable."""
    from . import fluxlink
    if project is None:
        return fluxlink.library()
    from .passive_model import technology_file
    return fluxlink.library(technology=technology_file(project))


def _lib_or_none(project=None):
    from . import fluxlink
    try:
        return library_for(project)
    except (fluxlink.FluxUnavailable, OSError):
        return None


def show(family, variant, project=None):
    from .catalog import get_variant
    lib = _lib_or_none(project)
    variant = variant or get_variant(family)['id']
    sel = normalize(project, lib, strict=lib is not None) if project else {}
    rows = []
    for m in magnets(family, variant, (project or {}).get('naming') or 'v2'):
        st = stock(family, variant, m['name'], m['class'], lib)
        e = sel.get(m['name'])
        row = dict(m, stock=st['structure'], stock_source=st['source'],
                   selected=(e or {}).get('structure') or st['structure'], entry=e,
                   allowed=lib.structures(m['class']) if lib else None)
        if lib is not None:
            row['design'] = flux_design(family, variant, m['name'], e or {'class': m['class'],
                                                                         'structure': st['structure']}, lib)
        rows.append(row)
    out = {'family': family, 'variant': variant, 'magnets': rows, 'summary': summary(sel)}
    if lib is not None:
        out['flux'] = lib.provenance()
        if sel:
            out['check'] = check(family, variant, sel, lib, pdk=_pdk(project) if project else None)
            out['digest'] = digest(sel)
    else:
        from .fluxlink import NOT_FOUND, discover
        out['flux'] = None
        out['message'] = (discover().get('error') or NOT_FOUND) + ' (the structure pack default magnets are kept)'
    return out


def cli_dispatch(args):
    if getattr(args, 'command', None) != 'passive':
        return None
    from . import fluxlink
    c = args.passive_command
    if c == 'status':
        return fluxlink.status(), 0
    if c == 'list':
        lib = fluxlink.library()
        ids = [args.structure] if args.structure else lib.structures(args.cls)
        rows = []
        for sid in ids:
            if sid not in lib.structures():
                raise ValueError('the Flux registry has no structure %s (available: %s)' % (sid, ', '.join(lib.structures())))
            row = {'id': sid, 'class': lib.structure_class(sid), 'title': lib.title(sid),
                   'symbol_shape': lib.symbol_shape(sid), 'port_layouts': [x['id'] for x in lib.port_layouts(sid)],
                   'model_pack': (lib.entry(sid).get('model_pack') or {}).get('status')}
            f = form(lib, sid)
            row['form'] = f if args.structure else {g: [r['name'] for r in v] for g, v in f.items()}
            rows.append(row)
        return {'flux': lib.provenance(), 'structures': rows}, 0
    if c == 'show':
        from .common import read_json
        project = read_json(args.project) if args.project else None
        family = args.family or (project or {}).get('family')
        if not family:
            raise ValueError('launch passive show <family> [--variant V] or --project P')
        return show(family, args.variant or (project or {}).get('variant'), project), 0
    if c in ('model', 'handoff', 'import-snp', 'fit', 'adopt'):
        from .passive_model import ModelError, cli_dispatch as model_dispatch
        try:
            return model_dispatch(args)
        except (ModelError, SelectionError) as exc:
            return {'ok': False, 'error': str(exc)}, 2
    if c == 'check':
        from .common import read_json
        project = read_json(args.project)
        lib = library_for(project)
        sel = normalize(project, lib)
        res = check(project['family'], project['variant'], sel, lib, pdk=_pdk(project))
        ok = all(r.get('ok') for r in res.values())
        return {'ok': ok, 'digest': digest(sel) if sel else None, 'magnets': res, 'flux': lib.provenance(),
                'summary': summary(sel)}, (0 if ok else 2)
    return None
