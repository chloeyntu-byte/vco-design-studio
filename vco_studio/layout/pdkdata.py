"""Read layout role maps and design rules supplied through a binding."""
import copy
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RULES_DIR = ROOT / 'data' / 'layout_rules'
ROLES_SCHEMA = 'vco.layout_roles.v1'
OVERRIDES_SCHEMA = 'vco.layout_overrides.v1'


def _read(p):
    return json.loads(Path(p).read_text())


def load_roles(pdk, path=None):
    if path is not None:
        return _read(path)
    from .ctx import _layout_data
    data = _layout_data(pdk)
    return data.get('roles') or (data.get('rules') if (data.get('rules') or {}).get('devices') else None)


def roles_identity(roles):
    if not roles:
        return None
    import hashlib
    return hashlib.sha256(json.dumps(roles, sort_keys=True).encode()).digest()

def val(field):
    """Value of a sourced field ({"value": v, "src": ..., "hand": ...}) or a bare value."""
    return field.get('value') if isinstance(field, dict) and 'value' in field else field


# ------------------------------------------------------------------ layer roles
def metal_count(roles):
    return int(roles['metal_count'])


def resolve_layer_role(roles, role):
    """Canonical layer role of a role name or alias: top / top-1 / top-2 -> metalN / metalN-1 / metalN-2,
    viaK stays, mim_bottom -> its declared metal role."""
    n = metal_count(roles)
    if role == 'top':
        return 'metal%d' % n
    if role.startswith('top-') and role[4:].isdigit():
        return 'metal%d' % (n - int(role[4:]))
    ent = roles['layers'].get(role)
    if isinstance(ent, dict) and ent.get('alias_of'):
        return resolve_layer_role(roles, ent['alias_of'])
    return role


def layer(roles, role):
    """Layer entry of a role (after alias resolution); None when the PDK has no such layer (``absent``)."""
    r = resolve_layer_role(roles, role)
    ent = roles['layers'].get(r)
    if not isinstance(ent, dict) or ent.get('absent'):
        return None
    return ent


def layer_name(roles, role):
    ent = layer(roles, role)
    return ent['name'] if ent else None


def metal_roles(roles):
    return ['metal%d' % k for k in range(1, metal_count(roles) + 1)]


def via_roles(roles):
    """Via roles that exist, in legacy order: via1..via(N-1), pad_via, contact_*."""
    out = ['via%d' % k for k in range(1, metal_count(roles))]
    out += [k for k in ('pad_via',) if layer(roles, k)]
    out += sorted(k for k in roles['layers'] if k.startswith('contact_') and layer(roles, k))
    return [k for k in out if layer(roles, k)]


# ------------------------------------------------------------------ device roles
def device(roles, role, _seen=()):
    """(entry, chain) of a device role; a role the PDK lacks resolves through its data-declared ``fallback``
    (e.g. demo_a cap_mom -> cap_mim). chain lists the roles walked; KeyError when nothing resolves."""
    ent = roles['devices'].get(role)
    if ent is None:
        raise KeyError('device role %s not declared for %s' % (role, roles.get('pdk')))
    if ent.get('available', True):
        return ent, list(_seen) + [role]
    fb = ent.get('fallback')
    if not fb or fb in _seen:
        raise KeyError('device role %s: not available in %s and no fallback' % (role, roles.get('pdk')))
    return device(roles, fb, tuple(_seen) + (role,))


def functional(roles, use):
    """Layer role(s) of a functional use (coil_body, coil_crossing, ...); draft table, see roles ``functional``."""
    v = roles['functional'][use]
    return v.get('role') if isinstance(v, dict) else v


# ------------------------------------------------------------------ legacy view
def _src(field):
    return field.get('src') if isinstance(field, dict) else None


def legacy_view(roles):
    """The vco.layout_rules.v1 dict (ctx.load_rules form) of a roles file. Derived from roles: metals, gds, metal,
    vias, resistance, model_domain, mim, lvs.devices; passed through from ``flow``: provenance, taps, spacing,
    lvs (deck settings), drc, layout_limits, r_limits and the flow's extra keys."""
    flow = roles.get('flow') or {}
    notes = roles.get('legacy_notes') or {}
    out = {'schema': 'vco.layout_rules.v1', 'pdk': roles['pdk'], 'technology_library': roles['technology_library'],
           'process': roles['process']}
    for k in flow.get('_header_keys', []):
        out[k] = copy.deepcopy(flow[k])
    out['grid'] = val(roles['grid'])
    out['units'] = 'um'
    if 'provenance' in flow:
        out['provenance'] = copy.deepcopy(flow['provenance'])
    mroles = metal_roles(roles) + (['pad'] if layer(roles, 'pad') else [])
    names = [layer_name(roles, r) for r in mroles]
    out['metals'] = names
    gds = {layer_name(roles, r): layer(roles, r)['gds'][0] for r in mroles}
    gds['pin_text'] = {layer_name(roles, r): val(layer(roles, r)['pin_text']) for r in mroles if layer(roles, r).get('pin_text')}
    lab = {layer_name(roles, r): val(layer(roles, r)['label_layer']) for r in mroles if layer(roles, r).get('label_layer')}
    if lab:                 # labels on a text layer instead of (<metal> pin) (demo_a MxTXT drawing; skill.cell_lines)
        gds['label_layer'] = lab
    if 'gds._note' in notes:
        gds['_note'] = notes['gds._note']
    out['gds'] = gds
    metal = {}
    for r in mroles:
        e = layer(roles, r)
        m = {'min_width': val(e['min_width']), 'min_space': val(e['min_space'])}
        for k in ('max_width', 'min_area', 'wide_space'):
            if val(e.get(k)) is not None:
                m[k] = val(e[k])
        metal[e['name']] = m
    metal['wide_space'] = val(roles['wide_space_default'])
    if 'metal._wide_space_note' in notes:
        metal['_wide_space_note'] = notes['metal._wide_space_note']
    out['metal'] = metal
    vias = {}
    for r in via_roles(roles):
        e = layer(roles, r)
        v = {'def': e['def']}
        if e.get('cut_layer') is not None:
            v['cut_layer'] = e['cut_layer']
        v['lower'], v['upper'] = layer_name(roles, e['lower']), layer_name(roles, e['upper'])
        for k in ('cut', 'space', 'array_space', 'enc_lower', 'enc_upper', 'min_cuts_wide', 'min_cuts'):
            if val(e.get(k)) is not None:
                v[k] = val(e[k])
        vias[e['legacy_key']] = v
    out['vias'] = vias
    for k in ('taps', 'spacing'):
        if k in flow:
            out[k] = copy.deepcopy(flow[k])
    lvs = copy.deepcopy(flow.get('lvs') or {})
    devs = {}
    for role, ent in roles['devices'].items():
        if not ent.get('available', True) or not ent.get('legacy_kind'):
            continue
        d = {'cell': ent['cell']}
        if ent.get('model') is not None:
            d['model'] = ent['model']
        d['terminals'] = list(ent['terminals'].values())
        d['props'] = {k: v for k, v in ent['params'].items() if k in ent.get('layout_props', [])}
        if ent.get('fixed') is not None:
            d['fixed'] = ent['fixed']
        devs[ent['legacy_kind']] = d
    order = flow.get('_lvs_order') or list(lvs)
    lv = {}
    for k in order:
        if k == 'devices':
            lv['devices'] = devs
        elif k in lvs:
            lv[k] = lvs[k]
    for k in lvs:
        lv.setdefault(k, lvs[k])
    lv.setdefault('devices', devs)
    out['lvs'] = lv
    for k in ('drc', 'layout_limits'):
        if k in flow:
            out[k] = copy.deepcopy(flow[k])
    res = {}
    if 'resistance._note' in notes:
        res['_note'] = notes['resistance._note']
    res['sheet_ohm_sq'] = {}
    for r in mroles:
        e = layer(roles, r)
        s = e.get('sheet_ohm_sq')
        if s is not None:
            res['sheet_ohm_sq'][e['name']] = {'value': s['value'], 'techfile': s.get('techfile'), 'source': s.get('src')}
    res['via_ohm_cut'] = {}
    for r in via_roles(roles):
        e = layer(roles, r)
        if e.get('ohm_cut') is not None:
            res['via_ohm_cut'][e['legacy_key']] = {'value': e['ohm_cut']['value'], 'source': e['ohm_cut'].get('src')}
    out['resistance'] = res
    if 'r_limits' in flow:
        out['r_limits'] = copy.deepcopy(flow['r_limits'])
    md = {}
    if 'model_domain._note' in notes:
        md['_note'] = notes['model_domain._note']
    for role, ent in roles['devices'].items():
        if ent.get('available', True) and ent.get('legacy_kind') and ent.get('limits_um') is not None:
            md[ent['legacy_kind']] = ent['limits_um']
    out['model_domain'] = md
    cap, _ = device(roles, 'cap_mim')
    if cap.get('density') is not None:
        out['mim'] = copy.deepcopy(cap['density'])
    for k in flow.get('_extra_keys', []):
        out[k] = copy.deepcopy(flow[k])
    return out


# ------------------------------------------------------------------ advanced DRC overrides
def load_overrides(pdk, path=None):
    p = Path(path) if path else RULES_DIR / ('%s.overrides.json' % pdk)
    if not p.exists():
        return {'schema': OVERRIDES_SCHEMA, 'pdk': pdk, 'overrides': []}
    d = _read(p)
    if d.get('schema') != OVERRIDES_SCHEMA:
        raise ValueError('%s: schema must be %s' % (p, OVERRIDES_SCHEMA))
    return d


def override_path(rule, roles=None):
    """Legacy rules path of an override rule name: a dotted path into the rules ('metal.M1.min_space',
    'vias.VIA5.enc_upper') or a role path ('@metal1.min_space', '@top.wide_space', '@via5.enc_upper')."""
    if not rule.startswith('@'):
        return rule.split('.')
    if roles is None:
        raise ValueError('override %s: a role path needs the PDK roles file' % rule)
    role, _, rest = rule[1:].partition('.')
    r = resolve_layer_role(roles, role)
    ent = layer(roles, r)
    if ent is None:
        raise ValueError('override %s: layer role %s does not exist in %s' % (rule, role, roles.get('pdk')))
    if r.startswith('metal') or r == 'pad':
        return ['metal', ent['name']] + rest.split('.')
    if ent.get('legacy_key'):
        return ['vias', ent['legacy_key']] + rest.split('.')
    raise ValueError('override %s: role %s has no legacy rules entry' % (rule, role))


def apply_overrides(rules, overrides, roles=None):
    """(new rules, applied) with every override applied in order, last. Each entry needs rule, value, reason and
    source; the path's parent must exist. ``rules`` is not modified. applied = [{rule, path, old, new, reason,
    source}] (for the receipt and the design identity, b2). No entries -> an equal copy and []."""
    out = copy.deepcopy(rules)
    applied = []
    for k, e in enumerate((overrides or {}).get('overrides') or []):
        for f in ('rule', 'value', 'reason', 'source'):
            if f not in e or (f != 'value' and not str(e[f]).strip()):
                raise ValueError('override #%d: %s is required' % (k, f))
        path = override_path(e['rule'], roles)
        node = out
        for key in path[:-1]:
            if not isinstance(node, dict) or key not in node:
                raise ValueError('override %s: %s not in the rules' % (e['rule'], '.'.join(path)))
            node = node[key]
        old = copy.deepcopy(node.get(path[-1])) if isinstance(node, dict) else None
        node[path[-1]] = copy.deepcopy(e['value'])
        applied.append({'rule': e['rule'], 'path': '.'.join(path), 'old': old, 'new': e['value'],
                        'reason': e['reason'], 'source': e['source']})
    return out, applied


def effective_rules(pdk):
    from .ctx import _effective
    return _effective(pdk, None)