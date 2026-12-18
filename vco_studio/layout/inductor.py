"""Magnetic cells (LVS black boxes) and the layout-only shield cell, geometry from Flux.

Flux (transformer_generator) is called offline through structures.generate_model() from a
``git archive`` copy in a cache directory; the live tree is never written. Polygons are split
by their ``part``: winding parts (body, legs, crossing, tap) go into the IND_* cell, the
patterned ground shield (pgs) goes into <TOP>_SHIELD together with the AP ground ring, the
PGS-to-ring strap and substrate taps. The IND cell carries pins only on its ports (P, N, CT);
Calibre treats it as ``LVS BOX BLACK`` with ``LVS BLACK BOX PORT`` on the pin-text layers.
"""
import json
import subprocess
import sys
from pathlib import Path

from .geom import hbar, vbar
from . import layers as _layers
from .pcells import snap

ROOT = Path(__file__).resolve().parents[2]

from . import params  # noqa: E402

params.module('inductor', 'Tank inductor (Flux differential_inductor, LVS black box) - the template `inductor` keys; '
                          'Flux checks the geometry itself, the ranges here are the plan-time guards (H3/H5).')
params.module('transformer', 'Transformer (Flux coplanar_transformer, LVS black box) - the template `transformer` keys.')
_D = params.declare
for _k, _v, _lo, _hi, _cat, _doc in (
        ('inner_diameter', 170.0, 20.0, 600.0, ('area', 'C'), 'coil inner diameter (L; H3 crossover bound on the leg gap)'),
        ('width', 9.0, 2.0, 12.0, ('R', 'area'), 'winding width (M9, H5)'),
        ('turns', 1, 1, 8, ('area',), 'turns'),
        ('spacing', 8.0, 2.0, 50.0, ('C', 'area'), 'turn spacing'),
        ('leg_length', 5.0, 2.0, 100.0, ('R',), 'Flux lead length below the body (the M9 legs continue below)'),
        ('pgs_width', 1.0, 0.5, 10.0, ('C',), 'patterned ground shield finger width'),
        ('pgs_spacing', 3.0, 0.5, 20.0, ('C',), 'PGS finger spacing')):
    _D('inductor.' + _k, _v, lo=_lo, hi=_hi, alias='inductor.' + _k, cat=_cat, doc=_doc, unit='-' if _k == 'turns' else 'um')
for _k, _v, _lo, _hi, _cat, _doc in (
        ('inner_diameter', 100.0, 20.0, 600.0, ('area', 'C'), 'transformer inner diameter'),
        ('primary_width', 8.0, 2.0, 12.0, ('R',), 'primary winding width'),
        ('secondary_width', 8.0, 2.0, 12.0, ('R',), 'secondary winding width'),
        ('primary_turns', 2, 1, 8, ('area',), 'primary turns'),
        ('secondary_turns', 2, 1, 8, ('area',), 'secondary turns'),
        ('coupling_gap', 3.0, 1.0, 50.0, ('C',), 'primary-secondary gap (k)'),
        ('terminal_gap', 40.0, 2.0, 400.0, ('C', 'area'), 'leg gap of both windings (HX lower bound: every block hung on the legs)')):
    _D('transformer.' + _k, _v, lo=_lo, hi=_hi, alias='transformer.' + _k, cat=_cat, doc=_doc, unit='-' if 'turns' in _k else 'um')
# Flux geometry parts drawn into the magnetic cell (metal of the windings). Paired 1:1 windings carry their bridges as
# top_crossing / bottom_crossing (Flux geometry.py); shield parts are drawn by the SHIELD block. Any other part is an
# error (winding_parts): a dropped part opens a winding inside the black box, which LVS (hcell) cannot see.
WINDING_PARTS = ('body', 'legs', 'crossing', 'top_crossing', 'bottom_crossing', 'secondary', 'tap', 'secondary_tap')
SHIELD_PARTS = ('pgs', 'ring', 'ground_route')


def winding_parts(g):
    """Polygons and vias of the Flux geometry ``g`` that belong to the windings; refuses unknown parts."""
    bad = sorted({x.get('part') for x in list(g['polygons']) + list(g['vias'])} - set(WINDING_PARTS) - set(SHIELD_PARTS))
    if bad:
        raise ValueError('Flux geometry parts %s are neither winding nor shield parts (inductor.WINDING_PARTS)' % bad)
    return ([q for q in g['polygons'] if q.get('part') in WINDING_PARTS], [v for v in g['vias'] if v.get('part') in WINDING_PARTS])


def shielded(params):
    """Magnetic port revision 2 (user rule, DS docs/PASSIVE.md "GND pin"): does a magnet carry a PGS or a GND ring?
    Flux semantics: an absent switch means on. Decided from the magnet's parameters only (never its structure / PDK)."""
    params = params or {}
    return bool(params.get('pgs_enabled', True)) or bool(params.get('ring_enabled', True))


def flux_shielded(flux):
    """:func:`shielded` of a Flux result (its ``request.params``; no request = legacy defaults = shielded)."""
    return shielded(((flux or {}).get('request') or {}).get('params'))


TAP_LEAD = 'routed'     # Flux tap_lead passed explicitly: routed = the tap trace on the axis (the floorplans' CT / PCT / SCT)

DEFAULT = {
    'model': 'differential_inductor',
    'inner_diameter': 170.0, 'width': 9.0, 'turns': 1, 'spacing': 8.0,
    'leg_length': 5.0, 'terminal_gap': 40.0, 'center_tap': True,
    'pgs_enabled': True, 'pgs_width': 1.0, 'pgs_spacing': 3.0, 'pgs_shape': 'octagon',
    'ring_enabled': False, 'pgs_connect_ring': False,
    'ports': {'L1': 'P', 'L2': 'N', 'CTAP': 'CT'},
}


def flux_source(profile, cache_dir):
    """git-archive copy of the configured Flux revision, shared by every plan (key = Flux commit).

    The copy is made once per revision in ``cache_dir`` (default: layout profile ``flux.cache_dir``) and is
    read-only afterwards; creation goes through a temporary directory + rename, so concurrent plans never see
    a half-extracted tree. ``.flux-stamp.json`` records the commit and the archive's sha256."""
    import hashlib
    import os
    import tempfile
    flux = (profile or {}).get('flux') or {}
    if not flux.get('source') or not flux.get('revision'):
        raise ValueError('Configure flux.source and flux.revision in a layout tool profile')
    src, rev = flux['source'], flux['revision']
    root = Path(cache_dir)
    dst = root / ('flux-%s' % rev)
    if (dst / 'structures.py').exists():
        return dst
    root.mkdir(parents=True, exist_ok=True)
    arch = subprocess.run(['git', 'archive', rev], cwd=src, stdout=subprocess.PIPE, check=True).stdout
    full = subprocess.run(['git', 'rev-parse', rev], cwd=src, stdout=subprocess.PIPE, check=True).stdout.decode().strip()
    tmp = Path(tempfile.mkdtemp(prefix='.flux-%s-' % rev, dir=str(root)))
    try:
        subprocess.run(['tar', '-x', '-C', str(tmp)], input=arch, check=True)
        (tmp / '.flux-stamp.json').write_text(json.dumps({'revision': rev, 'commit': full,
                                                          'archive_sha256': hashlib.sha256(arch).hexdigest()}))
        try:
            os.rename(str(tmp), str(dst))
        except OSError:
            if not (dst / 'structures.py').exists():
                raise
    finally:
        if tmp.exists():
            subprocess.run(['rm', '-rf', str(tmp)], check=False)
    return dst


_MEMO = {}      # (Flux revision, ops, design) -> result of one child call (EST() asks the same request many times)

_CHILD = r"""
import sys, json
sys.path.insert(0, sys.argv[1])
import flux_api
a = json.loads(sys.stdin.read())
tech = a.get('technology')
out = {}
for op in a['ops']:
    if op == 'catalog':
        out[op] = flux_api.catalog()
    elif op == 'check':
        out[op] = flux_api.check(a['design'])
    elif op == 'check_tech':
        out[op] = flux_api.check(a['design'], tech)
    elif op == 'leg_gap_range':
        out[op] = flux_api.leg_gap_range(a['design'], tech)
    elif op == 'generate':
        out[op] = flux_api.generate(a['design'], tech, include_geometry=bool(a.get('geometry', True)))
    elif op == 'registry':
        out[op] = flux_api.passive_registry()
    elif op == 'magnet_fields':
        import passive_registry
        out[op] = passive_registry.magnet_fields(a['design'])
    elif op == 'switch':
        s = a['switch']
        extra = {'max_extent': s['max_extent']} if s.get('max_extent') is not None else {}
        if s.get('leg_targets'):
            extra['leg_targets'] = s['leg_targets']
        if s.get('layout'):
            extra['layout'] = s['layout']       # Flux >= ds-ui-api 397cde6 (callers pass it only when the registry has it)
        out[op] = flux_api.switch_structure(s['magnet'], s['structure'], technology=tech, mode=s.get('mode', 'footprint'),
                                            iface=s.get('iface'), memory=s.get('memory', True), overrides=s.get('overrides'),
                                            **extra)
print(json.dumps(out, default=str))
"""


def flux_call(ops, design, profile, cache_dir, rules_pdk=None, geometry=True):
    """flux_api (catalog / check / generate / leg_gap_range; Flux docs/FLUX_API.md) of the cached Flux revision in a
    child interpreter (isolated imports, no bytecode in the cache). ``ops``: list of 'check' (no technology: options,
    combination, ranges), 'check_tech' (+ the geometric generation), 'generate' (``geometry`` False: pins, bounds,
    metrics, leg_gaps only), 'leg_gap_range', 'catalog', and the contract §27 passive-class entries 'registry'
    (``flux_api.passive_registry``), 'magnet_fields' (the §27 form of ``design``) and 'switch' (``design`` = {magnet,
    structure, mode, iface, memory, overrides}: ``flux_api.switch_structure`` with the technology). ``design``: {model,
    parameters, layers}. Returns {op: result}; memoised per (revision, ops, design)."""
    import copy as _copy
    rules_pdk = rules_pdk or _layers.active_pdk()
    if not (profile or {}).get('flux', {}).get('revision'):
        raise ValueError('Configure Flux in a layout tool profile to draw magnetic geometry')
    active_rules = _layers.active_rules() or {}
    tech = active_rules.get('_flux_technology') if active_rules.get('pdk') == rules_pdk else None
    if tech is None:
        from .ctx import _layout_data
        customization = (profile.get('pdks') or {}).get(rules_pdk) or {}
        tech = customization.get('flux_technology') or _layout_data(rules_pdk).get('flux_technology')
        if isinstance(tech, str):
            path = Path(tech)
            if not path.is_absolute() and profile.get('_path'):
                path = Path(profile['_path']).parent / path
            tech = json.loads(path.read_text())
    if tech is None and set(ops).intersection({'check_tech', 'leg_gap_range', 'generate', 'switch'}):
        raise ValueError('Configure layout.flux_technology in the binding for %s' % rules_pdk)
    key = json.dumps([profile['flux']['source'], profile['flux']['revision'], rules_pdk, tech,
                      list(ops), design, bool(geometry)], sort_keys=True, default=str)
    if key in _MEMO:
        return _copy.deepcopy(_MEMO[key])
    cache_dir = Path(cache_dir).resolve()
    src = flux_source(profile, cache_dir)
    inp = json.dumps({'ops': list(ops), 'design': design, 'technology': tech, 'geometry': bool(geometry),
                      'switch': design if 'switch' in ops else None})
    out = subprocess.run([sys.executable, '-B', '-I', '-c', _CHILD, str(src)], input=inp.encode(),
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=str(cache_dir), check=False)
    if out.returncode != 0:
        raise RuntimeError('Flux failed: %s' % out.stderr.decode()[-800:])
    res = json.loads(out.stdout.decode())
    _MEMO[key] = res
    return _copy.deepcopy(res)


def run_flux(model, fparams, layers, profile, cache_dir, rules_pdk=None):
    """flux_api.generate() (geometry, pins, metrics, leg_gaps) of the cached Flux revision (``flux_call``)."""
    design = {'model': model, 'parameters': fparams, 'layers': layers}
    return flux_call(['generate'], design, profile, cache_dir, rules_pdk)['generate']


def flux_errors(r):
    """Flux errors as text (code: message [allowed range])."""
    out = []
    for e in r.get('errors', []):
        t = '%s: %s' % (e.get('code'), e.get('message'))
        if e.get('allowed_range'):
            ar = e['allowed_range']
            t += ' [allowed %s %.3f..%.3f]' % (ar.get('parameter'), ar.get('min', 0), ar.get('max', 0))
        out.append(t)
    return out


def flux_params(params):
    """(request with defaults, Flux parameters) of a differential / octagonal inductor request (tap_lead explicit)."""
    p = dict(DEFAULT)
    p.update(params or {})
    if not p.get('layers'):
        p['layers'] = _layers.coil_layers()          # functional uses of the build's PDK (coil_body, ...)
    if p.get('center_tap') and 'tap_lead' not in p:
        p['tap_lead'] = TAP_LEAD          # explicit (Flux >= dc173c1 defaults to auto: lateral leads, two same-name pins)
    fparams = {k: v for k, v in p.items() if k not in ('model', 'layers', 'ports')}
    if 'pgs_extent' not in fparams:
        n, w, s, d = int(p['turns']), float(p['width']), float(p['spacing']), float(p['inner_diameter'])
        fparams['pgs_extent'] = d / 2 + n * w + (n - 1) * s
    return p, fparams


def generate(params, profile, cache_dir, rules_pdk=None):
    """Run Flux (differential / octagonal inductor) and return its geometry dict."""
    p, fparams = flux_params(params)
    r = run_flux(p['model'], fparams, p['layers'], profile, cache_dir, rules_pdk)
    if not r.get('ok'):
        raise RuntimeError('Flux rejected the inductor: %s' % flux_errors(r))
    r['request'] = {'params': fparams, 'model': p['model'], 'layers': p['layers'], 'ports': p['ports'],
                    'flux_revision': profile['flux']['revision']}
    return r


def ind_cell(ctx, name, flux, port_map):
    """Winding geometry + port pins. port_map: Flux port name -> cell port name.

    NetShort black box: every winding polygon is a conductor of unknown net (``Cell.blackbox``); each Flux pin gives
    the access window of its port net (``Cell.pin_access``: a shape of that net may touch the winding there only)."""
    from . import magcheck
    c = ctx.new(name)
    g = flux['geometry']
    c.notes['connectivity'] = magcheck.require(flux, name)   # ends and tap of a winding joined, windings apart
    polys, vias = winding_parts(g)
    for poly in polys:
        pts = c.poly(poly['layer'], [tuple(q) for q in poly['points']])
        c.blackbox(poly['layer'], pts)
    for v in vias:
        c.vias.append((v['via_def'], snap(v['origin'][0]), snap(v['origin'][1]), v['rows'], v['columns'], v['cut_spacing'][0]))
    seen = set()
    for port in flux.get('pins') or g['ports']:          # flux_api pins (= geometry ports); stand-ins: ports
        if port['name'] in port_map and port['name'] not in seen:
            seen.add(port['name'])                           # a lateral TAP has two pins of one terminal: the first
            (x1, y1), (x2, y2) = port['bbox']
            c.pin(port_map[port['name']], port['layer'], (x1, y1, x2, y2))
    for port in flux.get('pins') or g['ports']:
        if port['name'] in port_map:
            (x1, y1), (x2, y2) = port['bbox']
            c.pin_access(port['layer'], (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)), port_map[port['name']])
    m = g['metrics']
    c.notes.update(body_extent=m.get('body_extent'), leg_bottom=m.get('leg_bottom'),
                   ports={p['name']: (p['layer'], tuple(p['bbox'][0] + p['bbox'][1])) for p in g['ports']})
    return c


def _axis_rect(pts):
    return len(pts) == 4 and all(abs(a[0] - b[0]) < 1e-9 or abs(a[1] - b[1]) < 1e-9 for a, b in zip(pts, pts[1:] + pts[:1]))


def clip_y(pts, ymin):
    """Sutherland-Hodgman against the half plane y >= ymin."""
    out = []
    for i in range(len(pts)):
        a, b = pts[i - 1], pts[i]
        ina, inb = a[1] >= ymin, b[1] >= ymin
        if ina != inb:
            t = (ymin - a[1]) / (b[1] - a[1])
            out.append((a[0] + t * (b[0] - a[0]), ymin))
        if inb:
            out.append(b)
    return out


def shield_cell(ctx, name, flux, ring_box, ring_w, y_clip, taps=(), strap=None, tap_boxes=None, pgs=True):
    """PGS (clipped at y_clip) + AP ring (outer box ring_box, width ring_w) + PGS strap + ptaps.

    ``pgs`` False (magnet neither PGS nor ring, :func:`shielded`): no PGS, hub or strap; only the AP ring and taps.

    ``strap`` (engine/frame.pgs_strap, local coordinates): ([(layer, box)], (lo, hi, stack box)) from the PGS hub to
    the ring landing strip; ``tap_boxes``: substrate tap boxes (local) in the landing strip. Without them the v1
    strap (hub -> M2 right to the ring side) and taps across the ring bottom are drawn.
    Everything here is VSS. Not an hcell: Calibre flattens it into the top cell."""
    c = ctx.new(name)
    g = flux['geometry']
    for poly in (g['polygons'] if pgs else ()):
        if poly.get('part') == 'pgs':
            # keep whole PGS arms above the cut (clipping an arm leaves acute angles: G.2/M1.S.6)
            pts = [tuple(q) for q in poly['points']]
            if min(y for _, y in pts) >= y_clip:
                c.poly(poly['layer'], [(snap(x), snap(y)) for x, y in pts])
            elif max(y for _, y in pts) > y_clip and _axis_rect(pts):
                c.poly(poly['layer'], [(snap(x), snap(y)) for x, y in clip_y(pts, y_clip)])
    from .blocks.shield import Ring, Tap
    x1, y1, x2, y2 = ring_box
    Ring(box=ring_box, width=ring_w).draw(c)
    if pgs:
        c.stack('pgs', 'ground_route', (-1.0, -1.0, 1.0, 1.0))
        if strap is not None:
            _draw_strap(c, strap)
        else:
            # v1: PGS hub (M1 at the origin) -> M2 strap right to the ring side -> stack to AP
            xr = x2 - ring_w / 2.0
            c.rect('ground_route', (-0.5, -0.5, xr, 0.5))
            c.stack('ground_route', 'coil_ring', (xr - 4.5, -4.5, xr + 4.5, 4.5))
    _draw_taps(c, taps, tap_boxes, y1, ring_w)
    c.port('VSS', 'coil_ring', (x1, y1, x2, y1 + ring_w))
    c.tag_net('VSS')                     # PGS, ring, strap, tap metal: all VSS (NetShort registry)
    c.notes.update(ring_box=ring_box, ring_w=ring_w)
    return c


def _draw_strap(c, strap):
    rects, (lo, hi, sb) = strap
    for lay, b in rects:
        c.rect(lay, tuple(snap(v) for v in b))
    c.stack(lo, hi, tuple(snap(v) for v in sb))


def _draw_taps(c, taps, tap_boxes, y1, ring_w):
    from .blocks.shield import Tap
    if tap_boxes is not None:
        for b in tap_boxes:
            Tap(box=(b[0] + 1.5, b[1] + 1.0, b[2] - 1.5, b[3] - 1.0), stack_box=(b[0], b[1] + 0.5, b[2], b[3] - 0.5)).draw(c)
        return
    # substrate taps under the bottom ring side, tied up to AP
    for tx in taps:
        Tap(box=(tx - 3.0, y1 + 1.0, tx + 3.0, y1 + ring_w - 1.0),
            stack_box=(tx - 4.5, y1 + ring_w / 2 - 4.5, tx + 4.5, y1 + ring_w / 2 + 4.5) if ring_w >= 9 else
            (tx - 3.0, y1 + 0.5, tx + 3.0, y1 + ring_w - 0.5)).draw(c)


def ptap(c, box):
    """P+ substrate tap: diffusion + p implant (enclosure) + contact array + metal1, from rules taps.ptap (demo_a OD +
    PP 0.2 + CO_SUB + M1)."""
    x1, y1, x2, y2 = box
    t = c.rules['taps']['ptap']
    e = t['implant_enc']
    c.rect(t['od'], box)
    c.rect(t['implant'], (x1 - e, y1 - e, x2 + e, y2 + e))
    c.rect('metal1', box)
    c.via(t['via'], (x1 + 0.05, y1 + 0.05, x2 - 0.05, y2 - 0.05))
