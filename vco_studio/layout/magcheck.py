"""Port-to-port connectivity of a Flux winding geometry (the magnetic cells are LVS black boxes, so LVS cannot see
an open or a short inside them; X1 found a 1:1 coil whose crossing bridge was dropped while black-box LVS said
CORRECT).

Purely geometric: winding polygons (``inductor.WINDING_PARTS``; Flux ``net`` tags are not trusted) are conductor
nodes; two polygons on one layer that touch, and the polygons on the lower and upper layer of a via array (its
bbox), are joined. Every pin with a winding (Flux ``pins[].winding``; stand-ins without it: P*/S* -> P/S, others L)
must land on a conductor, all pins of a winding (both ends and the tap) must sit in one conductor net, and two
windings must not share one. ``check`` returns the report; ``require`` raises ``MagneticConnectivityError``.
"""
from .geom import poly_bbox, poly_touches_box, polys_touch, overlaps


class MagneticConnectivityError(ValueError):
    def __init__(self, what, errors):
        self.errors = errors
        ValueError.__init__(self, '%s: Flux winding connectivity: %s' % (what, '; '.join(errors)))


def _winding(pin):
    w = pin.get('winding')
    if w:
        return w
    n = pin['name'].upper()
    if n.startswith('GND'):
        return None
    return n[0] if n[0] in 'PS' and len(n) <= 3 else 'L'


def _box(b):
    (x1, y1), (x2, y2) = b
    return (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))


def check(flux):
    from .inductor import winding_parts
    g = flux['geometry']
    polys, vias = winding_parts(g)
    pts = [[tuple(q) for q in p['points']] for p in polys]
    bbs = [poly_bbox(p) for p in pts]
    parent = list(range(len(polys)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    by_layer = {}
    for i, p in enumerate(polys):
        by_layer.setdefault(p['layer'], []).append(i)
    for idx in by_layer.values():
        for k, a in enumerate(idx):
            for b in idx[k + 1:]:
                if overlaps(bbs[a], bbs[b]) and polys_touch(pts[a], pts[b]):
                    union(a, b)

    def on(layer, box):
        return [i for i in by_layer.get(layer, ()) if overlaps(bbs[i], box) and poly_touches_box(pts[i], box)]

    for v in vias:
        hit = on(v['lower'], _box(v['bbox'])) + on(v['upper'], _box(v['bbox']))
        for a, b in zip(hit, hit[1:]):
            union(a, b)
    errors, pins, seen = [], {}, set()
    for pin in flux.get('pins') or g.get('ports') or []:
        w = _winding(pin)
        if w is None or pin['name'] in seen:
            continue
        seen.add(pin['name'])
        hit = on(pin['layer'], _box(pin['bbox']))
        if not hit:
            errors.append('pin %s (winding %s) touches no winding conductor on %s' % (pin['name'], w, pin['layer']))
            continue
        pins.setdefault(w, {})[pin['name']] = find(hit[0])
    nets = {}
    for w, ps in sorted(pins.items()):
        comps = sorted(set(ps.values()))
        if len(comps) > 1:
            groups = [sorted(p for p, c in ps.items() if c == k) for k in comps]
            errors.append('winding %s is open: its pins sit in %d separate conductors %s' % (w, len(comps), groups))
        for c in comps:
            if c in nets and nets[c] != w:
                errors.append('windings %s and %s are shorted (one conductor)' % (nets[c], w))
            nets.setdefault(c, w)
    return {'ok': not errors, 'errors': errors, 'polygons': len(polys), 'vias': len(vias),
            'windings': {w: sorted(ps) for w, ps in sorted(pins.items())},
            'conductors': len({find(i) for i in range(len(polys))})}


def require(flux, what='magnetic'):
    """check() or raise. Test stand-ins of Flux (``request.fake``: schematic rectangles, no tap vias) are skipped."""
    if (flux.get('request') or {}).get('fake'):
        return {'ok': None, 'skipped': 'stand-in geometry (request.fake)'}
    r = check(flux)
    if not r['ok']:
        raise MagneticConnectivityError(what, r['errors'])
    return r
