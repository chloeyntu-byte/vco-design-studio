"""Device parameter recognition of a PDK binding role (docs/NEW_PDK.md "Parameter recognition").

The alias table ``data/pdk_param_aliases.json`` lists, per device kind (mos / mom / mim / res), the canonical
parameters of the system and their candidate CDF names, name regexes, prompt words, CDF units and value kind.
``recognize`` scores every CDF parameter of a role against every canonical parameter (name, prompt, unit, value
kind and default range, Spectre simInfo) and assigns each CDF parameter to at most one canonical parameter. Low
scores are flagged ``confirm`` for the user (PDK page) and never silently trusted.

FinFET: fins per finger (``nfin``) and gate fingers (``nf``) are two independent canonical parameters. A binding
role states how the system's per-finger width ``w`` becomes fins::

    "fin": {"parameter": "nfin", "w_per_fin": 5e-08, "rounding": "round", "min": 1, "max": 64, "keep_w": false}

(the numbers are an illustration: ``w_per_fin`` is the effective width per fin from your PDK documentation)

When the PDK's CDF callback computes the finger width from the fins (a schematic edit of the fins changes the width,
never the other way round), the rule is read from the callbacks (cdfprobe.learn_fins) and also states ``width``, the
CDF field the PDK computes, and ``w_offset``: finger width = fins x ``w_per_fin`` + ``w_offset``. The width then is
never written to the schematic; the Studio netlist carries the value the PDK computes for the fins.

and ``netlist_values`` applies it when the netlist / native schematic is written. A role without ``fin`` is
untouched (a binding without it writes byte-identical netlists).

User edits of the mapping go into the binding (``parameter_map`` / ``netlist_parameter_map``) or into a user
override file (``save_override`` / ``apply_overrides``).
"""
from __future__ import annotations

import copy
import functools
import json
import math
import re
from pathlib import Path

from .common import ROOT

TABLE = ROOT / 'data' / 'pdk_param_aliases.json'
SCHEMA = 'vco.pdk-param-aliases.v1'
OVERRIDE_SCHEMA = 'vco.pdk-param-override.v1'
SKIP_TYPES = ('boolean', 'button', 'radio', 'label', 'separator')


@functools.lru_cache(maxsize=4)
def _load(path):
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    if data.get('schema') != SCHEMA:
        raise ValueError('%s is not a %s file' % (path, SCHEMA))
    return data


def table(path=None):
    return copy.deepcopy(_load(str(path or TABLE)))


def role_kind(role, b=None, path=None):
    """mos | mom | mim | res | None (inductor, ideal roles). A module role key ('switch@array', 'cap@aux_array',
    'nmos@gm') is the kind of the graph role it realizes."""
    if '@' in str(role):
        from .modules import base_role
        role = base_role(role)
    data = _load(str(path or TABLE))
    b = b or {}
    cdf = cdf_parameters(b)
    names = {n.lower() for n in cdf}
    if role in ('nmos', 'pmos') or role in data['kinds']['mos']['roles']:
        return 'mos'
    if role in data['kinds']['mom']['roles']:
        return 'mom'
    if role.startswith('cap') or role in data['kinds']['mim']['roles']:
        cell = str(b.get('cell') or '')
        layer_names = {n.lower() for n in data['kinds']['mom']['params']['stm']['names']}
        if re.search(data['kinds']['mom']['cell_regex'], cell) or {'nv', 'nh'} <= names or names & layer_names:
            return 'mom'
        return 'mim'
    if role.startswith('res') or role in data['kinds']['res']['roles']:
        return 'res'
    return None


def cdf_parameters(b):
    """{name: {type, default, prompt?, units?}} of a role (binding role or raw inspect_masters metadata)."""
    meta = b.get('provenance', {}).get('metadata', {}) if 'provenance' in b else b
    return dict(meta.get('cdf') or {})


# a Spectre componentName that names the netlisting method, not a model: the netlister then writes the model name of the
# instance's ``macro`` / ``model`` CDF parameter
PLACEHOLDER_MODELS = ('subcircuit', 'subckt')


def is_placeholder(model):
    return str(model or '').strip().lower() in PLACEHOLDER_MODELS


def component_model(spectre, cdf, cell=None):
    """Spectre model / subcircuit name of a master from its CDF simulation info: componentName, or for a placeholder the
    default of the CDF's ``macro`` (which may refer to another parameter, ``iPar("model")``) or ``model``, or the cell."""
    name = (spectre or {}).get('componentName')
    placeholder = is_placeholder(name)
    if name and name != 'nil' and not placeholder:
        return name

    def default(key, seen=()):
        value = (cdf.get(key) or {}).get('default')
        value = str(value).strip() if value not in (None, True, False) else ''
        link = re.search(r'\b[ip]Par\(\s*"([^"]+)"\s*\)', value)
        if link:
            return default(link[1], (*seen, key)) if link[1] not in (*seen, key) else None
        return value if re.fullmatch(r'[A-Za-z_]\w*', value) and value != 'nil' and not is_placeholder(value) else None

    return next((v for v in map(default, ('macro', 'model') if placeholder else ('model',)) if v),
                cell if placeholder else None)


def heal_models(binding):
    """A binding whose devices were recorded with a placeholder as their model (:func:`component_model`; before the
    placeholder was recognized) with the master's model name instead; the binding itself when there is none."""
    from .modules import entries
    if not any(is_placeholder(b.get('model')) for _, b in entries(binding)):
        return binding
    out = copy.deepcopy(binding)
    for _, b in entries(out):
        if is_placeholder(b.get('model')):
            b['model'] = component_model({'componentName': b['model']}, cdf_parameters(b), b.get('cell')) or b['model']
    return out


def _spectre(b):
    meta = b.get('provenance', {}).get('metadata', {}) if 'provenance' in b else b
    return meta.get('spectre') or {}


def _tokens(text):
    return [a or c for a, c in re.findall(r'"([^"]*)"|([^()\s]+)', str(text or ''))]


def netlist_names(b):
    """{cdf name: Spectre instance parameter name} from the CDF simInfo (instParameters + propMapping)."""
    sim = _spectre(b)
    inst = list(sim.get('instParameters') or [])
    props = [x for x in _tokens(sim.get('propMapping')) if x != 'nil']
    out = {n: n for n in inst}
    for left, right in zip(props[::2], props[1::2]):
        if left in inst or not inst:
            if right != left and out.get(left) == left:
                # the netlister takes instance parameter ``left`` from CDF ``right``: the CDF field named ``left``
                # (if any) is not what the netlist carries
                del out[left]
            out[right] = left
    return out


def _number(value):
    from .common import evaluate_expression
    if value is None or isinstance(value, bool):
        return None
    try:
        x = float(evaluate_expression(re.sub(r'(?<=\d)K$', 'k', str(value).strip())))
    except (ValueError, TypeError, KeyError, SyntaxError, ZeroDivisionError):
        return None
    return x if math.isfinite(x) else None


def _words(spec):
    return [w.lower() for w in spec.get('prompt') or []]


def _best_hit(prompt, words):
    """(end, length) of the best prompt word hit (later end first, then longer), or None."""
    p = ' '.join(re.sub(r'[_()]', ' ', str(prompt or '').lower()).split())
    hits = []
    for w in words:
        for m in re.finditer(r'(?<![a-z])' + re.escape(w) + r'(?![a-z])', p):
            hits.append((m.end(), len(w)))
    return max(hits) if hits else None


def score(kind, canonical, name, info, netlisted=False, path=None):
    """(score 0..1, evidence[]) of CDF parameter ``name`` being canonical parameter ``canonical`` of ``kind``."""
    data = _load(str(path or TABLE))
    params = data['kinds'][kind]['params']
    spec = params[canonical]
    info = info or {}
    low = name.lower()
    s, ev = 0.0, []
    if low in [n.lower() for n in spec.get('names') or []]:
        s += 0.6
        ev.append('name')
    elif any(re.search(rx, low) for rx in spec.get('regex') or []):
        s += 0.45
        ev.append('name~')
    prompt = info.get('prompt')
    if prompt:
        # the prompt's head noun decides (English puts it last: "finger width", "number of fins", "fingers Space"):
        # each canonical's best hit is ranked by where it ends, then by its length; the winner gets the prompt
        best = {c: _best_hit(prompt, _words(params[c])) for c in params}
        best = {c: b for c, b in best.items() if b}
        mine = best.get(canonical)
        top = max(best.values()) if best else None
        if mine and mine == top:
            s += 0.3 if s else 0.4          # prompt alone never clears the confirmation threshold
            ev.append('prompt')
        elif mine:
            s -= 0.2
            ev.append('prompt says ' + max(best, key=best.get))
        elif best:
            s -= 0.4
            ev.append('prompt says ' + max(best, key=best.get))
    units = str(info.get('units') or '').strip()
    want = spec.get('unit') or []
    if units and units != 'nil':
        if want and units in want:
            s += 0.1
            ev.append('unit')
        elif want or units in ('lengthMetric', 'capacitance', 'resistance'):
            s -= 0.3
            ev.append('unit %s' % units)
    typ = str(info.get('type') or '')
    if typ in SKIP_TYPES:
        s -= 0.5
        ev.append('type %s' % typ)
    x = _number(info.get('default'))
    rng = spec.get('range')
    vk = spec.get('value')
    if x is not None and rng:
        lo, hi = rng
        ok = lo <= x <= hi and (vk not in ('int', 'layer') or float(x).is_integer())
        s += 0.1 if ok else -0.2
        ev.append('default ok' if ok else 'default %g out of %s' % (x, rng))
    if netlisted:
        s += 0.05
        ev.append('netlisted')
    return max(0.0, min(1.0, round(s, 3))), ev


def recognize(role, b, path=None):
    """Recognized mapping of a binding role / inspect_masters metadata.

    {'kind', 'params': {canonical: {'cdf', 'netlist', 'confidence', 'evidence', 'confirm', 'meaning'}},
     'unmatched': [cdf names], 'finfet': bool, 'confirm_below'}"""
    data = _load(str(path or TABLE))
    kind = role_kind(role, b, path)
    out = {'role': role, 'kind': kind, 'params': {}, 'unmatched': [], 'finfet': False,
           'confirm_below': data.get('confirm_below', 0.7)}
    if kind is None:
        return out
    cdf = cdf_parameters(b)
    nets = netlist_names(b)
    params = data['kinds'][kind]['params']
    cands = []
    for name, info in cdf.items():
        if name in ('model', 'macro', 'macroArgumentStyle', 'lxComponentType', 'description'):
            continue
        for canonical in params:
            sc, ev = score(kind, canonical, name, info, name in nets, path)
            if sc >= 0.3:
                cands.append((sc, canonical, name, ev))
    # one CDF parameter per canonical and vice versa; best score first, netlisted names win ties
    cands.sort(key=lambda r: (-r[0], r[2] not in nets, list(params).index(r[1]), r[2]))
    used = set()
    for sc, canonical, name, ev in cands:
        if canonical in out['params'] or name in used:
            continue
        used.add(name)
        out['params'][canonical] = {'cdf': name, 'netlist': nets.get(name), 'confidence': sc, 'evidence': ev,
                                    'confirm': sc < out['confirm_below'], 'meaning': params[canonical].get('meaning')}
    out['unmatched'] = sorted(n for n in cdf if n not in used and n not in ('model', 'macro', 'macroArgumentStyle',
                                                                             'lxComponentType', 'description'))
    out['finfet'] = kind == 'mos' and 'nfin' in out['params']
    return out


def required(kind, finfet=False):
    """Canonical parameters a role needs for sizing (finfet: w comes from nfin through the role's fin rule)."""
    return {'mos': ('l', 'nf', 'nfin', 'm') if finfet else ('l', 'w', 'nf', 'm'),
            'mom': (), 'mim': (), 'res': ()}.get(kind, ())


# ------------------------------------------------------------------------------------------------ derived totals
# A PDK callback can compute an aggregate field from the per-unit fields the user edits (MOS total width = finger
# width x fingers; a capacitor's total multiplier = m x array columns x rows), and the CDF simInfo can netlist that
# aggregate under the instance name of the per-unit value (propMapping ``w wf``: Spectre ``w`` is the total width).
# The Studio then sizes the per-unit field (canonical ``w`` / ``m``) and writes the netlist value as the product
# (``derived_parameters``); it never writes the derived field itself.
DERIVED = {'mos': {'w': ('total_w', ('w', 'nf'))},
           'mim': {'mf': ('mf', ('m', 'nx', 'ny')), 'm': ('mf', ('m', 'nx', 'ny'))},
           'mom': {'mf': ('mf', ('m',)), 'm': ('mf', ('m',))},
           'res': {'mf': ('mf', ('m',)), 'm': ('mf', ('m',))}}


def is_total(name, info=None):
    """Does a CDF field report an aggregate (its name or prompt says total / sum)?"""
    text = re.sub(r'[_()]', ' ', ('%s %s' % (name, (info or {}).get('prompt') or '')).lower())
    return bool(re.search(r'(?<![a-z])(total|sum)', text))


def _per_unit(kind, canonical, cdf, exclude):
    """The editable per-unit CDF field of ``canonical``: an exact alias that is not an aggregate."""
    names = [n.lower() for n in (_load(str(TABLE))['kinds'][kind]['params'].get(canonical) or {}).get('names') or ()]
    hits = [n for n in cdf if n.lower() in names and n not in exclude and not is_total(n, cdf[n])]
    hits.sort(key=lambda n: names.index(n.lower()))
    return hits[0] if hits else None


def split_derived(kind, cdf, parameter_map, netlist_map, netlisted_from=None):
    """Re-map a canonical parameter the CDF netlists from a derived total (see DERIVED). ``netlisted_from`` is
    {cdf field: Spectre name} (netlist_names): a canonical whose Spectre name is fed by a total field is derived
    even when it is mapped to the per-unit field. Returns (parameter_map, netlist_map, derived_parameters); the maps
    are unchanged when nothing is derived."""
    rules = DERIVED.get(kind) or {}
    pm, nm, derived = dict(parameter_map), dict(netlist_map), {}
    feeds = {}
    for field, net in (netlisted_from or {}).items():
        feeds.setdefault(net, field)
    for canonical, (total, product) in rules.items():
        source = pm.get(canonical)
        feed = feeds.get(nm.get(canonical))
        if feed and feed != source and feed in cdf and is_total(feed, cdf[feed]):
            source = feed
        if not source or canonical not in nm or source not in cdf or not is_total(source, cdf[source]):
            continue
        base = product[0]
        unit = _per_unit(kind, base, cdf, {source})
        if unit is None:
            continue
        netname = nm.pop(canonical)
        if canonical != base:
            pm.pop(canonical, None)
        pm[base] = unit
        pm[total] = source
        nm.pop(base, None)
        nm[total] = netname
        for count in product[1:]:
            if count not in pm:
                hit = _per_unit(kind, count, cdf, {source})
                if hit:
                    pm[count] = hit
        derived[total] = {'cdf': source, 'netlist': netname, 'product': [k for k in product if k in pm]}
    return pm, nm, derived


def derived_sources(b):
    """Canonical parameters that reach the netlist through a derived total of role ``b``."""
    return {k for rule in ((b or {}).get('derived_parameters') or {}).values() for k in rule.get('product', ())}


def netlisted(b, key):
    """Is canonical ``key`` of role ``b`` in the netlist (directly or through a derived total)?"""
    nm = (b or {}).get('netlist_parameter_map', (b or {}).get('parameter_map', {})) or {}
    return key in nm or key in derived_sources(b)


def derived_values(b, values):
    """Netlist values of role ``b``: each derived total is the product of its sources (a missing count is 1); a
    source that is not netlisted itself is dropped. Unchanged for a role without ``derived_parameters``."""
    rules = (b or {}).get('derived_parameters') or {}
    if not rules:
        return values
    nm = (b or {}).get('netlist_parameter_map') or {}
    out = dict(values)
    for total, rule in rules.items():
        product = rule.get('product') or ()
        if not product or product[0] not in values:
            continue
        x = 1.0
        for key in product:
            raw = values.get(key, 1)
            x *= float(_number(raw) if not isinstance(raw, (int, float)) else raw)
        out[total] = int(round(x)) if total != 'total_w' and float(x).is_integer() else x
    for key in derived_sources(b):
        if key not in nm:
            out.pop(key, None)
    return out


def repair_derived(binding):
    """A binding whose roles still map a canonical parameter to a derived total (resolved before derived totals
    were recognized) with the per-unit field re-mapped; user-confirmed mappings are kept. Returns the same object
    when nothing changes."""
    from .modules import entries
    if not isinstance(binding, dict):
        return binding
    out = None
    for role, b in entries(binding):
        if b.get('derived_parameters') or b.get('fin'):
            continue
        kind = role_kind(role, b)
        cdf = cdf_parameters(b)
        if not kind or not cdf:
            continue
        pm, nm, derived = split_derived(kind, cdf, b.get('parameter_map') or {}, b.get('netlist_parameter_map') or {},
                                        netlist_names(b))
        confirmed = b.get('parameter_confirmed') or {}
        own = b.get('parameter_map') or {}
        # a user who confirmed a canonical parameter on the total field itself keeps that mapping
        if not derived or any(confirmed.get(k) and own.get(k) == r['cdf'] and k != total
                              for total, r in derived.items() for k in own):
            continue
        if out is None:
            import copy as _copy
            out = _copy.deepcopy(binding)
        from .modules import entry
        e = entry(out, role)
        e['parameter_map'], e['netlist_parameter_map'], e['derived_parameters'] = pm, nm, derived
        for key in derived:
            (e.get('seed_parameters') or {}).pop(key, None)
    return binding if out is None else out


# ------------------------------------------------------------------------------------------------ netlist values
def netlist_values(b, values):
    """Instance values of the netlist for binding role ``b``: unchanged unless the role declares a ``fin`` rule; then
    fins per finger = w / w_per_fin (rounded, clamped) under the rule's canonical name, and ``w`` dropped unless
    ``keep_w`` or the PDK computes it from the fins (``width``: the value the PDK computes). Fins stated by the
    instance itself (a fixed device parameter) win over ``w``."""
    fin = (b or {}).get('fin')
    key = fin.get('canonical', 'nfin') if isinstance(fin, dict) else None
    if key is None or ('w' not in values and key not in values):
        return values
    n = fin_count(fin, values.get(key), values.get('w'))
    out = {k: v for k, v in values.items() if k != 'w' or fin.get('keep_w')}
    if fin.get('width'):
        out['w'] = fin_width(fin, n)
    out[key] = n
    return out


def fin_count(fin, fins=None, w=None, clamp=True):
    """Fins per finger of a rule: the stated ``fins``, else those of the finger width ``w``."""
    wpf = float(fin['w_per_fin'])
    if not wpf > 0:
        raise ValueError('fin.w_per_fin must be positive')
    number = lambda x: float(x if isinstance(x, (int, float)) else _number(x))              # noqa: E731
    raw = number(fins) if fins is not None else (number(w) - float(fin.get('w_offset') or 0)) / wpf
    how = fin.get('rounding', 'round')
    n = math.ceil(raw - 1e-9) if how == 'ceil' else math.floor(raw + 1e-9) if how == 'floor' else int(round(raw))
    if not clamp:
        return n
    n = max(int(fin.get('min', 1)), n)
    return min(int(fin['max']), n) if fin.get('max') else n


def fin_width(fin, n):
    """Finger width of ``n`` fins."""
    return float('%.12g' % (n * float(fin['w_per_fin']) + float(fin.get('w_offset') or 0)))


def native_values(b, values):
    """:func:`netlist_values` without the finger width a PDK callback computes from the fins: the native schematic
    writes the fins and the PDK sets the width."""
    out = netlist_values(b, values)
    fin = (b or {}).get('fin')
    if isinstance(fin, dict) and fin.get('width') and 'w' in out:
        out = {k: v for k, v in out.items() if k != 'w'}
    return out


def snap_fins(graph, binding):
    """Every MOS of a role whose finger width the PDK computes gets the width of its fins, so that netlist, schematic
    and shown sizes agree. A finger the PDK cannot make that wide is recorded (``provenance.fin``: validation warns)."""
    roles = (binding or {}).get('roles') or {}
    for cell in [*graph.get('subcircuits', []), graph]:
        for inst in cell.get('instances', []):
            fin = (roles.get(inst.get('binding_role') or inst.get('role')) or {}).get('fin')
            if inst.get('ideal') or not isinstance(fin, dict) or not fin.get('width') or 'w' not in inst['parameters']:
                continue
            p, key = inst['parameters'], fin.get('canonical', 'nfin')
            asked = float(p['w'] if isinstance(p['w'], (int, float)) else _number(p['w']))
            n = fin_count(fin, p.get(key), p['w'])
            if key in p:
                p[key] = n
            p['w'] = fin_width(fin, n)
            if key not in p and abs(p['w'] / asked - 1) > 0.1:
                inst.setdefault('provenance', {})['fin'] = {'requested_w': asked, 'fins': n, 'w': p['w']}


# ------------------------------------------------------------------------------------------------ UI / edits
def role_rows(binding):
    """[{role, kind, canonical, cdf, netlist, confidence, confirm, source}] for the PDK page: the binding's own
    mapping (source 'binding') plus recognized parameters it lacks (source 'recognized')."""
    from .modules import entries
    rows = []
    for role, b in sorted(entries(binding)):
        rec = recognize(role, b)
        if rec['kind'] is None:
            continue
        pm = b.get('parameter_map') or {}
        nm = b.get('netlist_parameter_map') or {}
        canon = list(_load(str(TABLE))['kinds'][rec['kind']]['params'])
        keys = [k for k in canon if k in pm or k in nm or k in rec['params']]
        keys += [k for k in sorted(set(pm) | set(nm)) if k not in keys and k not in pm.values()]
        for k in keys:
            r = rec['params'].get(k) or {}
            own = k in pm or k in nm
            rows.append({'role': role, 'kind': rec['kind'], 'canonical': k, 'cdf': pm.get(k, r.get('cdf') if not own else None),
                         'netlist': nm.get(k, r.get('netlist') if not own else None),
                         'recognized': r.get('cdf'), 'confidence': r.get('confidence'),
                         'confirm': not (b.get('parameter_confirmed') or {}).get(k) and (
                             (not own and bool(r.get('confirm')))
                             or (own and bool(r.get('cdf')) and k in pm and r['cdf'] != pm[k])),
                         'source': 'binding' if own else 'recognized', 'evidence': r.get('evidence') or [],
                         'meaning': r.get('meaning')})
        if b.get('fin'):
            rows.append({'role': role, 'kind': rec['kind'], 'canonical': 'fin rule', 'cdf': json.dumps(b['fin']),
                         'netlist': None, 'recognized': None, 'confidence': None, 'confirm': False,
                         'source': 'binding', 'evidence': [], 'meaning': 'w -> fins per finger'})
    return rows


def set_mapping(binding, role, canonical, cdf=None, netlist=None, confirmed=True):
    """Set one canonical parameter of a role (cdf name -> parameter_map, Spectre name -> netlist_parameter_map;
    '' removes it). Returns the edited binding (copy)."""
    from .modules import entry
    out = copy.deepcopy(binding)
    b = entry(out, role, create=True)
    for key, value in (('parameter_map', cdf), ('netlist_parameter_map', netlist)):
        if value is None:
            continue
        m = b.setdefault(key, {})
        if value == '':
            m.pop(canonical, None)
        else:
            m[canonical] = value
    if confirmed:
        b.setdefault('parameter_confirmed', {})[canonical] = True
    return out


def override_file(folder, pdk_id):
    return Path(folder) / ('%s.json' % re.sub(r'[^A-Za-z0-9_.-]', '_', str(pdk_id or 'custom')))


def save_override(folder, pdk_id, binding, roles=None):
    """Write the parameter mappings of ``binding`` (all roles or ``roles``) as a user override file."""
    from .modules import entries
    data = {'schema': OVERRIDE_SCHEMA, 'pdk': pdk_id, 'roles': {}}
    for role, b in entries(binding):
        if roles and role not in roles:
            continue
        keep = {k: copy.deepcopy(b[k]) for k in ('parameter_map', 'netlist_parameter_map', 'parameter_confirmed', 'fin')
                if b.get(k)}
        if keep:
            data['roles'][role] = keep
    path = override_file(folder, pdk_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    return path


def apply_overrides(binding, folder, pdk_id):
    """The binding with a user override file applied (unchanged when there is none). Returns (binding, path|None)."""
    path = override_file(folder, pdk_id)
    if not path.is_file():
        return binding, None
    data = json.loads(path.read_text(encoding='utf-8'))
    if data.get('schema') != OVERRIDE_SCHEMA:
        raise ValueError('%s is not a %s file' % (path, OVERRIDE_SCHEMA))
    from .modules import entry
    out = copy.deepcopy(binding)
    for role, fields in (data.get('roles') or {}).items():
        b = entry(out, role, create=True)
        for k, v in fields.items():
            b[k] = copy.deepcopy(v)
    out['parameter_overrides'] = str(path)
    return out, path
