"""Placement solver of the template v2 (L3): ordered constraints, no optimizer.

Every ``place`` entry fixes one block (or one group). The entries are solved in order; an entry may only refer to
blocks placed before it (and to the anchors the engine published: ``legs``, ``content``, ``ring`` ...). Constraint
keys (docs/LAYOUT_PARAMS.md "Template v2"):

    at        "origin" | [x, y]                      block origin
    between   [refA, refB]                           x: centre of the gap between A's right and B's left edge (the
                                                     block's frame must fit: width check with ``fit``)
    below     ref                                    frame top    = ref bottom - gap
    above     ref                                    frame bottom = ref top + gap
    top / bottom / left / right   value              frame edge at an absolute value (expression)
    align_x   [own, target] | target                 own anchor x (default origin) on the target x (box: centre)
    align_y   [own, target] | target                 same in y
    side      "right_of:<ref>" | "left_of:<ref>" | "outside:<ref>"   frame next to ref (gap)
    clear     [{"ref": r, "dir": right|left|down|up, "gap": g, "rule": "mim_flavour"}...]   pushed until clear
    mirror    {"of": block, "axis": "x=0" | "y=0"}   same frame mirrored (orient MY / MX)
    gap       value (registry path, number, list summed, =expression)
    orient    R0 | MY | MX | R90 ...                 orientation applied before solving

A failed constraint raises :class:`PlaceError` with the entry name, the constraint and the numbers.
"""
import math

from ..geom import Transform, compose, union, xform_box
from ..pcells import GRID, snap
from .expr import Box, ExprError, value


class PlaceError(ValueError):
    def __init__(self, entry, constraint, text, values=None, allowed=None):
        self.entry, self.constraint, self.values = entry, constraint, dict(values or {})
        self.allowed = allowed          # what would be accepted (range / list), for the plan violation
        ValueError.__init__(self, 'place %s: %s: %s%s' % (entry, constraint, text,
                                                        (' ' + str({k: (round(v, 3) if isinstance(v, float) else v)
                                                                    for k, v in self.values.items()})) if values else ''))


X_KEYS = ('between', 'side', 'left', 'right', 'align_x')     # each fixes x (``at`` is the base both may refine)
Y_KEYS = ('below', 'above', 'top', 'bottom', 'align_y')
MIRROR_AXES = {'x=0': 'MY', 'y=0': 'MX'}


def _floor(v):
    """v rounded down to the grid (a clearance push never ends short of the gap)."""
    return round(math.floor(v / GRID + 1e-6) * GRID, 6)


def _ceil(v):
    return round(math.ceil(v / GRID - 1e-6) * GRID, 6)


def _box(v, entry, key):
    if isinstance(v, (tuple, list)) and len(v) == 4:
        return Box(v)
    if hasattr(v, 'box') and isinstance(getattr(v, 'box'), tuple):
        return Box(v.box)
    raise PlaceError(entry, key, 'reference is not a box: %r' % (v,))


def _edge(v, entry, key, which):
    """Number from a reference: a number, or one edge of a box (which: 'y1' 'y2' 'x1' 'x2' 'cx' 'cy')."""
    if isinstance(v, (int, float)):
        return float(v)
    return getattr(_box(v, entry, key), which)


class Solver(object):
    """Solves one place entry against the namespace of the engine.

    ``ref(name)`` resolves a reference string to a Box / number (engine namespace); ``frame`` is the block's frame in
    its canonical orientation (Box); ``anchors`` maps own anchor names ('origin', 'port.X', 'dims.y_bus') to canonical
    points / boxes."""

    def __init__(self, ref, log=None):
        self.ref = ref
        self.log = log or []

    def _val(self, entry, key, v, default=0.0):
        if v is None:
            return default
        try:
            return value(v, self.ref.names())
        except ExprError as e:
            raise PlaceError(entry, key, str(e))

    def _r(self, entry, key, v):
        try:
            if isinstance(v, (int, float)):
                return float(v)
            if isinstance(v, str) and v.startswith('='):
                return value(v, self.ref.names())
            return self.ref(v)
        except ExprError as e:
            raise PlaceError(entry, key, str(e))

    def solve(self, e, frame, own=None, mirror_of=None):
        """-> (Transform, solved frame Box in the parent, record). e: the place entry (dict)."""
        name = e.get('name') or e.get('block')
        orient = e.get('orient', 'R0')
        own = own or {}
        for axis_keys in (X_KEYS, Y_KEYS):
            both = [k for k in axis_keys if k in e]
            if len(both) > 1:
                raise PlaceError(name, 'exclusive', '%s each fix %s: give one' % (' and '.join(both), 'x' if axis_keys is X_KEYS else 'y'),
                                 {'keys': both})
        if e.get('mirror'):
            m = e['mirror']
            extra = [k for k in ('at',) + X_KEYS + Y_KEYS + ('orient', 'clear') if k in e]
            if extra:
                raise PlaceError(name, 'mirror', 'a mirrored block takes its place from %s only (drop %s)' % (m.get('of'), extra),
                                 {'keys': extra})
            if mirror_of is None:
                raise PlaceError(name, 'mirror', 'block %s not placed yet' % m.get('of'))
            t0 = mirror_of
            axis = m.get('axis', 'x=0')
            if axis not in MIRROR_AXES:
                raise PlaceError(name, 'mirror', 'axis %r (x=0 | y=0)' % axis)
            # mirror after the source transform: orientation = mirror o source (all eight orientations)
            o = compose(MIRROR_AXES[axis], t0.orient)
            t = Transform(-t0.x, t0.y, o) if axis == 'x=0' else Transform(t0.x, -t0.y, o)
            return t, Box(t.box(frame)), {'mirror': m}
        f = Box(xform_box(frame, 0.0, 0.0, orient))      # frame after the orientation, origin at (0, 0)
        gap = self._val(name, 'gap', e.get('gap'))
        x = y = None
        rec = {'gap': gap}
        if 'at' in e:
            at = e['at']
            if at == 'origin':
                x, y = 0.0, 0.0
            else:
                x, y = self._val(name, 'at', at[0]), self._val(name, 'at', at[1])
        if 'between' in e:
            a, b = (self._r(name, 'between', r) for r in e['between'])
            xa, xb = _edge(a, name, 'between', 'x2'), _edge(b, name, 'between', 'x1')
            if xb < xa:
                xa, xb = _edge(b, name, 'between', 'x2'), _edge(a, name, 'between', 'x1')
            fit = e.get('fit')
            if fit is not None:
                need = self._val(name, 'fit', fit)
                if need > xb - xa + 1e-6:
                    raise PlaceError(name, 'between', 'needs %.3f um between %s, gap is %.3f' % (need, e['between'], xb - xa),
                                     {'need': need, 'gap': xb - xa})
            x = snap((xa + xb) / 2.0 - (f.x1 + f.x2) / 2.0) if e.get('centre') == 'frame' else snap((xa + xb) / 2.0)
            rec['between'] = (xa, xb)
        if 'side' in e:
            how, _, r = e['side'].partition(':')
            rb = self._r(name, 'side', r)
            if how == 'outside':
                how = 'left_of' if _edge(rb, name, 'side', 'cx') < 0 else 'right_of'
            if how == 'right_of':
                x = snap(_edge(rb, name, 'side', 'x2') + gap - f.x1)
            elif how == 'left_of':
                x = snap(_edge(rb, name, 'side', 'x1') - gap - f.x2)
            else:
                raise PlaceError(name, 'side', 'unknown %r (right_of | left_of | outside)' % how)
            rec['side'] = e['side']
        if 'below' in e:
            r = self._r(name, 'below', e['below'])
            y = snap(_edge(r, name, 'below', 'y1') - gap - f.y2)
        if 'above' in e:
            r = self._r(name, 'above', e['above'])
            y = snap(_edge(r, name, 'above', 'y2') + gap - f.y1)
        for key, edge, axis in (('top', 'y2', 'y'), ('bottom', 'y1', 'y'), ('left', 'x1', 'x'), ('right', 'x2', 'x')):
            if key in e:
                v = self._val(name, key, e[key])
                if axis == 'y':
                    y = snap(v - getattr(f, edge))
                else:
                    x = snap(v - getattr(f, edge))
        for key, axis in (('align_x', 0), ('align_y', 1)):
            if key in e:
                spec = e[key]
                own_k, tgt = (spec if isinstance(spec, list) and len(spec) == 2 and isinstance(spec[0], str)
                              and not spec[0].startswith('=') and spec[0].split('@')[0] in own else ('origin', spec))
                own_k, _, edge_k = own_k.partition('@')
                tv = self._r(name, key, tgt)
                tv = _edge(tv, name, key, 'cx' if axis == 0 else 'cy')
                if own_k not in own and own_k != 'origin':
                    raise PlaceError(name, key, 'own anchor %r unknown (known: %s)' % (own_k, sorted(own)))
                ov = own.get(own_k, (0.0, 0.0, 0.0, 0.0))
                ob = Box(xform_box(ov if len(ov) == 4 else (ov[0], ov[1], ov[0], ov[1]), 0.0, 0.0, orient))
                edge = ('cx' if axis == 0 else 'cy') if not edge_k else edge_k
                if axis == 0:
                    x = snap(tv - getattr(ob, edge))
                else:
                    y = snap(tv - getattr(ob, edge))
        if x is None or y is None:
            raise PlaceError(name, 'underdetermined', 'x and y need a constraint (at / between / side / align_x / left, '
                             'below / above / align_y / top)', {'x': x, 'y': y})
        # clear: push until the frame keeps the gap from every listed box
        for c in e.get('clear') or []:
            if c.get('when') and not self.ref.when(c['when']):
                continue
            refs = c['ref'] if isinstance(c['ref'], list) else [c['ref']]
            g = self._val(name, 'clear', c.get('gap'))
            if c.get('rule') and c['rule'] not in self.ref.clear_rules:
                raise PlaceError(name, 'clear', 'unknown rule %r' % c['rule'])
            if c.get('rule'):
                g = self.ref.clear_rules[c['rule']](name, c, g)
                if g is None:
                    continue
            if g < 0:
                raise PlaceError(name, 'clear', 'negative gap %.4f' % g, {'gap': g})
            g = _ceil(g)            # off-grid gap: the next grid step up (never closer than asked)
            d = c.get('dir', 'down')
            for _ in range(400):
                cur = f.moved(x, y)
                hit = []
                for r in refs:
                    for rb in self.ref.boxes(r, c.get('box', 'bbox')):
                        rb = Box(rb)
                        if d in ('down', 'up') and c.get('only') != 'overlap':
                            # vertical clearance: only boxes overlapping in x
                            if rb.x2 <= cur.x1 or rb.x1 >= cur.x2:
                                continue
                        elif d in ('left', 'right') and c.get('only') != 'overlap':
                            if rb.y2 <= cur.y1 or rb.y1 >= cur.y2:
                                continue
                        if c.get('only') == 'overlap' and not (rb.x1 < cur.x2 + g and rb.x2 > cur.x1 - g and
                                                               rb.y1 < cur.y2 + g and rb.y2 > cur.y1 - g):
                            continue
                        hit.append(rb)
                moved = False
                for rb in hit:
                    cur = f.moved(x, y)
                    if d == 'down' and cur.y2 > rb.y1 - g + 1e-6 and cur.y1 < rb.y2 + g:
                        y = _floor(rb.y1 - g - f.y2)
                        moved = True
                    elif d == 'up' and cur.y1 < rb.y2 + g - 1e-6 and cur.y2 > rb.y1 - g:
                        y = _ceil(rb.y2 + g - f.y1)
                        moved = True
                    elif d == 'right' and cur.x1 < rb.x2 + g - 1e-6 and cur.x2 > rb.x1 - g:
                        x = _ceil(rb.x2 + g - f.x1)
                        moved = True
                    elif d == 'left' and cur.x2 > rb.x1 - g + 1e-6 and cur.x1 < rb.x2 + g:
                        x = _floor(rb.x1 - g - f.x2)
                        moved = True
                if not moved:
                    break
            else:
                raise PlaceError(name, 'clear', 'no clear position after 400 pushes', {'ref': str(refs)})
            rec.setdefault('clear', []).append({'ref': c['ref'], 'gap': g, 'dir': d})
        # keepout: refuse (no push) when the frame comes closer than gap to a reference box
        for c in e.get('keepout') or []:
            g = self._val(name, 'keepout', c.get('gap'))
            cur = f.moved(x, y)
            for rb in self.ref.boxes(c['ref'], c.get('box', 'bbox')):
                rb = Box(rb)
                dx = max(rb.x1 - cur.x2, cur.x1 - rb.x2)
                dy = max(rb.y1 - cur.y2, cur.y1 - rb.y2)
                if max(dx, dy) < g - 1e-6:
                    raise PlaceError(name, 'keepout', 'frame %s is %.3f um from %s %s (needs %.3f)' % (
                        [round(v, 2) for v in cur], max(dx, dy), c['ref'], [round(v, 2) for v in rb], g),
                        {'distance': max(dx, dy), 'need': g})
        t = Transform(x, y, orient)
        return t, Box(t.box(frame)), rec


def content_box(boxes):
    return Box(union([b for b in boxes if b]))
