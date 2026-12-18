"""Layer roles in the generator code (layout validation b2a): code never names a layer of a PDK.

A mechanism asks for a **functional use** (``coil_body``, ``coil_crossing``, ``coil_tap``, ``coil_ring``, ``pgs``,
``leg``, ``contact_strip``, ``supply_trunk`` ..., table ``functional`` of ``data/layout_rules/<pdk>.roles.json``) or a
**stack role** (``metal1`` .. ``metalN``, ``top`` / ``top-1`` / ``top-2`` ..., ``pad``, ``via3``, ``pad_via``,
``contact_sub``, ``diff``, ``implant_p``, ``nwell`` ...) and gets the layer name of the active PDK:

    ctx.layer('coil_body')        # Ctx (build context)          -> 'M9' (demo_a) / 'M6' (demo_a)
    cell.layer('top-1')           # geom.Cell (its rules)        -> 'M8' / 'M5'
    layers.layer(rules, 'metal3') # any rules dict (ctx.load_rules form, carries 'pdk')
    layers.via(rules, 'top-1', 'top')   # rules['vias'] key between two adjacent metals -> 'VIA8' / 'VIA5'

A via / contact role resolves to its rules key (``via3`` -> 'VIA3', ``contact_sub`` -> 'CO_SUB'), the key
``Cell.via`` takes. A layer **name** of the active PDK passes through unchanged: templates, packs and layer-valued
parameters keep their literal names ('M9' in a demo_a template: a template carries its ``pdk``) and new templates may
be written with roles. Anything else raises :class:`LayerRoleError` naming the PDK, so a mechanism that needs a layer
the PDK lacks (demo_a has no ``pad``) stops at plan time instead of drawing a demo_a layer.

Ranged uses (``leg_keepout_below``) resolve with :func:`layers` to a list. No PDK name and no structure name appears
here: everything comes from the roles file of ``rules['pdk']``.

Device / bank wiring asks for **local wiring levels** ``local1`` .. ``localK`` (functional use ``local_wiring``,
``levels: local``: metal1 .. top-2 on demo_a = M1-M7, on demo_a = M1-M4 below the MIM / crossing / ring layer M5 and
the top thick M6); a level the PDK lacks (demo_a ``local6``) raises LayerRoleError instead of landing on a coil
layer.
"""
from . import pdkdata


class LayerRoleError(KeyError):
    """A functional use / stack role the active PDK does not define (or defines as absent)."""

    def __str__(self):
        return str(self.args[0]) if self.args else ''


_TABLES = {}
_ACTIVE = []


def set_active(rules):
    """Rules of the build in progress (Ctx / Engine construction): what Block.estimate resolves roles against (an
    estimate has no ctx). The last build constructed wins; builds run one after another."""
    _ACTIVE[:] = [rules]


def active_rules():
    return _ACTIVE[0] if _ACTIVE else None


def active_layer(use):
    """layer() against the build in progress (demo_a outside a build): for helpers that get no rules / cell."""
    return layer(active_rules() or {'pdk': 'demo_a'}, use)


def active_pdk(default='demo_a'):
    """PDK of the build in progress (default when none: a call outside a build keeps the former behaviour)."""
    r = active_rules()
    return _pdk(r) if r is not None else default


COIL_LAYER_KEYS = (('body', 'coil_body'), ('crossing', 'coil_crossing'), ('tap', 'coil_tap'), ('pgs', 'pgs'),
                   ('ground_route', 'ground_route'), ('ring', 'coil_ring'))


def coil_layers(rules=None):
    """The Flux design ``layers`` map of a magnet ({body, crossing, tap, pgs, ground_route, ring}: layer names) from
    the functional uses of the rules' PDK (default: the build in progress). A use the PDK lacks is left out."""
    rules = rules if rules is not None else (active_rules() or {'pdk': 'demo_a'})
    out = {}
    for k, use in COIL_LAYER_KEYS:
        try:
            out[k] = layer(rules, use)
        except LayerRoleError:
            pass
    return out


def _pdk(rules):
    return (rules or {}).get('pdk') or 'demo_a'


def roles_of(rules):
    """The roles file of the rules' PDK (cached); None when the PDK has no roles file (names pass through only)."""
    return _table(rules)['roles']


def _table(rules):
    pdk = _pdk(rules)
    roles = (rules or {}).get('_roles')
    if roles is None:
        try:
            roles = pdkdata.load_roles(pdk)
        except (OSError, ValueError):
            pass
    key = (pdk, pdkdata.roles_identity(roles))
    if key not in _TABLES:
        _TABLES[key] = _build(pdk, roles)
    return _TABLES[key]


def clear_cache():
    _TABLES.clear()


def _build(pdk, roles):
    t = {'pdk': pdk, 'roles': roles, 'single': {}, 'multi': {}, 'names': set(), 'absent': {}}
    if roles is None:
        return t
    n = pdkdata.metal_count(roles)
    stack = {}
    for role, ent in roles['layers'].items():
        r = pdkdata.resolve_layer_role(roles, role)
        e = pdkdata.layer(roles, r)
        if e is None:
            t['absent'][role] = (roles['layers'].get(role) or {}).get('note') or 'absent'
            continue
        key = e.get('legacy_key') if e.get('kind') in ('via', 'contact') else e.get('name')
        if key:
            stack[role] = key
            t['names'].add(key)
            if e.get('name'):
                t['names'].add(e['name'])
    for k in range(0, n):
        alias = 'top' if k == 0 else 'top-%d' % k
        stack[alias] = pdkdata.layer_name(roles, 'metal%d' % (n - k))
    t['single'].update(stack)
    for use, ent in (roles.get('functional') or {}).items():
        if use.startswith('_'):
            continue
        role = ent.get('role') if isinstance(ent, dict) else ent
        if role is None:
            t['absent'][use] = (ent.get('note') if isinstance(ent, dict) else None) or 'no layer for this use in %s' % pdk
            continue
        if isinstance(ent, dict) and ent.get('range'):
            t['multi'][use] = _range(roles, stack, ent, pdk)
            if ent.get('levels'):
                _levels(t, ent['levels'], t['multi'][use], use, n)
        elif isinstance(role, list):
            t['multi'][use] = [_one(stack, r, use, pdk) for r in role]
        else:
            t['single'][use] = _one(stack, role, use, pdk)
    # a ranged use given to layer(): only when it is one layer
    return t


def _levels(t, prefix, names, use, n):
    """Numbered levels of a ranged use (``levels``: prefix): <prefix>1 .. <prefix>K = its layers bottom-up,
    <prefix>_top = the highest; <prefix>K+1 .. <prefix>N are absent (a wiring level the PDK does not have below its
    excluded layers stops the plan with LayerRoleError, up to level 16). local_wiring (layout validation b2b): device / bank wiring levels."""
    for k, name in enumerate(names):
        t['single']['%s%d' % (prefix, k + 1)] = name
    t['single']['%s_top' % prefix] = names[-1]
    for k in range(len(names) + 1, max(n, 16) + 1):
        t['absent']['%s%d' % (prefix, k)] = ('%s has %d levels in %s (%s); level %d does not exist'
                                            % (use, len(names), t['pdk'], '-'.join((names[0], names[-1])), k))


def _one(stack, role, use, pdk):
    if role not in stack:
        raise LayerRoleError('%s roles: functional use %s -> role %s is not a layer of the PDK' % (pdk, use, role))
    return stack[role]


def metal_names(roles):
    return [pdkdata.layer_name(roles, r) for r in pdkdata.metal_roles(roles)] + \
        ([pdkdata.layer_name(roles, 'pad')] if pdkdata.layer(roles, 'pad') else [])


def _range(roles, stack, ent, pdk):
    """Metals from role[0] to role[1] (stack order), minus the layers of the uses in ``exclude_uses``."""
    lo, hi = ent['role']
    seq = metal_names(roles)
    a, b = seq.index(_one(stack, lo, '-', pdk)), seq.index(_one(stack, hi, '-', pdk))
    out = seq[min(a, b):max(a, b) + 1]
    drop = set()
    for u in ent.get('exclude_uses') or ():
        f = (roles.get('functional') or {}).get(u)
        r = f.get('role') if isinstance(f, dict) else f
        if r is not None and not isinstance(r, list):
            drop.add(_one(stack, r, u, pdk))
    return [m for m in out if m not in drop]


def layer(rules, use):
    """Layer name (via / contact: rules key) of a functional use, stack role or layer name in the rules' PDK."""
    t = _table(rules)
    hit = t['single'].get(use)
    if hit is not None:
        return hit
    if use in t['names'] or t['roles'] is None:
        return use
    if use in (rules or {}).get('vias', {}) or use in (rules or {}).get('metals', ()):
        return use
    if use in t['multi'] and len(t['multi'][use]) == 1:
        return t['multi'][use][0]
    if isinstance(use, str) and use.startswith('via_'):
        return _via_below(rules, use[4:])
    if use in t['absent']:
        raise LayerRoleError('layer role %s: PDK %s has no such layer (%s)' % (use, t['pdk'], t['absent'][use]))
    raise LayerRoleError('layer role %s is neither a functional use, a stack role nor a layer of PDK %s' % (use, t['pdk']))


def _via_below(rules, role):
    """``via_<role>``: the via whose upper layer is ``role`` (via_top = top-1 -> top, via_pad = top -> pad)."""
    up = layer(rules, role)
    for k, v in (rules or {}).get('vias', {}).items():
        if v.get('upper') == up and v.get('lower') in (rules or {}).get('metals', ()):
            return k
    raise LayerRoleError('PDK %s has no via below %s (%s)' % (_pdk(rules), role, up))


def layers(rules, use):
    """List of layer names of a (ranged) functional use; a single use / role / name gives a one-element list."""
    t = _table(rules)
    if use in t['multi']:
        return list(t['multi'][use])
    return [layer(rules, use)]


def via(rules, lo, hi):
    """rules['vias'] key of the via between two adjacent metals (uses / roles / names; either order)."""
    a, b = layer(rules, lo), layer(rules, hi)
    for k, v in (rules or {}).get('vias', {}).items():
        if (v.get('lower'), v.get('upper')) in ((a, b), (b, a)):
            return k
    raise LayerRoleError('PDK %s has no via between %s (%s) and %s (%s)' % (_pdk(rules), lo, a, hi, b))


_BETWEEN = {}


def via_between(rules):
    """{(lower name, upper name): via key} of the rules' metal vias (geom.Cell.stack)."""
    vias = rules.get('vias', {})
    key = (_pdk(rules), tuple(vias), tuple(rules.get('metals', ())))
    m = _BETWEEN.get(key)
    if m is None:
        metals = set(rules.get('metals', ()))
        m = {(v['lower'], v['upper']): k for k, v in rules.get('vias', {}).items()
             if v.get('lower') in metals and v.get('upper') in metals}
        if len(_BETWEEN) > 64:
            _BETWEEN.clear()
        _BETWEEN[key] = m
    return m


def below_top(rules):
    """Metal names metal1 .. top-1 (the layers the default wide-metal envelope rules.metal.wide_space covers)."""
    m = list((rules or {}).get('metals', ()))
    top = layer(rules, 'top')
    return m[:m.index(top)] if top in m else m


def gds_number(rules, name):
    """GDS layer number of a layer name / via key from the roles file (layer ``gds``, via ``cut_gds``); None when the
    roles file records none (demo_a: the plan preview keeps its preview numbers, gds.PREVIEW_CUTS / OTHER)."""
    t = _table(rules)
    g = t.get('gds')
    if g is None:
        g = t['gds'] = {}
        for ent in ((t['roles'] or {}).get('layers') or {}).values():
            if not isinstance(ent, dict) or ent.get('absent'):
                continue
            if ent.get('kind') in ('via', 'contact'):
                if ent.get('legacy_key') and ent.get('cut_gds'):
                    g.setdefault(ent['legacy_key'], ent['cut_gds'][0])
            elif ent.get('name') and ent.get('gds'):
                g.setdefault(ent['name'], ent['gds'][0])
    return g.get(name)


def flux_uses(rules):
    """Flux-facing layer uses of the rules' PDK: {flux_name: layer name or [names]} for every functional use that
    carries a ``flux_name`` (top_thick, crossing, tap, ring, leg_keepout_below, ...)."""
    t = _table(rules)
    roles = t['roles'] or {}
    out = {}
    for use, ent in (roles.get('functional') or {}).items():
        if use.startswith('_') or not isinstance(ent, dict) or not ent.get('flux_name'):
            continue
        if use in t['multi']:
            out[ent['flux_name']] = list(t['multi'][use])
        else:
            out[ent['flux_name']] = t['single'].get(use)
    return out


def em_dep_keepout_margin(rules):
    """{layer name: um, 'default': um} of the rules' PDK (roles ``em_dep_keepout_margin_um``: per layer role)."""
    roles = roles_of(rules) or {}
    ent = roles.get('em_dep_keepout_margin_um')
    if not ent:
        return None
    v = pdkdata.val(ent)
    out = {}
    for role, um in v.items():
        out[role if role == 'default' else layer(rules, role)] = um
    return out


EPS0_FF_PER_UM = 8.8541878128e-3      # vacuum permittivity, fF / um


def dielectric(rules, lower, upper):
    """{thickness_um, eps_r, src, key} of the roles ``dielectrics`` entry between two layers (uses / roles / names,
    either order); None when the roles file has none."""
    a, b = layer(rules, lower), layer(rules, upper)
    for key, ent in ((roles_of(rules) or {}).get('dielectrics') or {}).items():
        if key.startswith('_') or not isinstance(ent, dict) or '/' not in key:
            continue
        lo, hi = key.split('/', 1)
        try:
            pair = {layer(rules, lo), layer(rules, hi)}
        except LayerRoleError:
            continue
        if pair == {a, b}:
            out = {k: ent.get(k) for k in ('thickness_um', 'eps_r', 'src')}
            out['key'] = key
            return out
    return None


def leg_ring_overlap(rules, leg_rects, ring_box, ring_width):
    """Analytic leg-over-ring overlap of a PDK whose ground ring (coil_ring) lies below the legs (demo_a: M5 ring under
    the M6 legs; demo_a: the ring is above, nothing to report -> None). One row per crossing of a leg rectangle over a
    ring side: area = leg width x ring width (the rectangles' intersection), C = eps0 eps_r / t x area with the
    dielectric between the two layers from the roles file (``dielectrics``). No EM: a receipt estimate only."""
    m = list((rules or {}).get('metals', ()))
    leg, ring = layer(rules, 'leg'), layer(rules, 'coil_ring')
    if leg not in m or ring not in m or m.index(ring) >= m.index(leg) or not ring_box or not ring_width:
        return None
    x1, y1, x2, y2 = ring_box
    w = ring_width
    sides = {'bottom': (x1, y1, x2, y1 + w), 'top': (x1, y2 - w, x2, y2), 'left': (x1, y1, x1 + w, y2),
             'right': (x2 - w, y1, x2, y2)}
    d = dielectric(rules, 'coil_ring', 'leg')
    cpa = round(EPS0_FF_PER_UM * d['eps_r'] / d['thickness_um'], 6) if d and d.get('eps_r') and d.get('thickness_um') else None
    rows, seen = [], set()
    for b in leg_rects:
        for side, s in sides.items():
            ix = (max(b[0], s[0]), max(b[1], s[1]), min(b[2], s[2]), min(b[3], s[3]))
            if ix[2] - ix[0] <= 1e-6 or ix[3] - ix[1] <= 1e-6:
                continue
            key = (side, tuple(round(v, 4) for v in ix))
            if key in seen:
                continue
            seen.add(key)
            horiz = side in ('bottom', 'top')
            lw, rw = (ix[2] - ix[0], ix[3] - ix[1]) if horiz else (ix[3] - ix[1], ix[2] - ix[0])
            area = round(lw * rw, 4)
            rows.append({'side': side, 'box': [round(v, 4) for v in ix], 'leg_width_um': round(lw, 4),
                         'ring_width_um': round(rw, 4), 'area_um2': area,
                         'c_ff': round(area * cpa, 3) if cpa is not None else None})
    if not rows:
        return None
    return {'leg_layer': leg, 'ring_layer': ring, 'dielectric': d, 'c_per_area_ff_um2': cpa, 'crossings': rows,
            'area_um2': round(sum(r['area_um2'] for r in rows), 4),
            'c_ff': round(sum(r['c_ff'] for r in rows), 3) if cpa is not None else None,
            'note': 'analytic estimate (leg width x ring width x area capacitance), no EM; EM impact after demo_a EMX '
                    '/ fmp calibration is leftover L18'}


def layer_rules_block(rules):
    """Top-level ``layer_rules`` of interface.json (layout validation b2a, outside every hashed section): the PDK, its roles file
    (path + sha256, what Flux reads), the resolved Flux-facing uses, leg_keepout_below, em_dep_keepout_margin_um and the
    DRC overrides applied."""
    import hashlib
    from .ctx import drc_overrides
    pdk = _pdk(rules)
    path = pdkdata.RULES_DIR / ('%s.roles.json' % pdk)
    uses = flux_uses(rules)
    return {'pdk': pdk, 'roles_file': 'data/layout_rules/%s.roles.json' % pdk,
            'roles_sha256': hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None,
            'uses': uses, 'leg_keepout_below': layers(rules, 'leg_keepout_below') if 'leg_keepout_below' in _table(rules)['multi'] else None,
            'em_dep_keepout_margin_um': em_dep_keepout_margin(rules),
            'drc_overrides': drc_overrides(pdk)}
