"""Expressions of the template v2 (placement anchors, trunk coordinates, gaps).

A value in a template v2 can be

* a number (um);
* a registry path (``"assembly.block_gap"``): the parameter value of the run;
* a list of such terms (summed: ``["assembly.block_gap", -1.0]``);
* an expression string starting with ``=`` evaluated over the solved layout:
  ``"=ring.y2 + P('assembly.vdd_bar_gap')"``. Names: every placed block (``CT_MAIN.frame.y1``, ``GM.port.VSS.cx``,
  ``GM.dims.y_bus``, ``L_TANK.bbox.x2``), the anchors the engine publishes (``legs.xi``, ``legs.xo``, ``ring``,
  ``content``), ``P(path, inst=None)`` (registry value), ``min`` / ``max`` / ``abs`` / ``snap``.

Boxes (:class:`Box`) expose x1 y1 x2 y2, cx cy, w h and index like tuples.
"""
from .. import params
from ..pcells import snap


class ExprError(ValueError):
    pass


def _min(*a):
    """min() that also takes one number (a term list reduced to one value: ``min(x)`` = x)."""
    return a[0] if len(a) == 1 and isinstance(a[0], (int, float)) else min(*a)


def _max(*a):
    return a[0] if len(a) == 1 and isinstance(a[0], (int, float)) else max(*a)


class Box(tuple):
    """(x1, y1, x2, y2) with named accessors."""

    def __new__(cls, b):
        return tuple.__new__(cls, (float(b[0]), float(b[1]), float(b[2]), float(b[3])))

    x1 = property(lambda s: s[0])
    y1 = property(lambda s: s[1])
    x2 = property(lambda s: s[2])
    y2 = property(lambda s: s[3])
    cx = property(lambda s: (s[0] + s[2]) / 2.0)
    cy = property(lambda s: (s[1] + s[3]) / 2.0)
    w = property(lambda s: s[2] - s[0])
    h = property(lambda s: s[3] - s[1])

    def moved(self, dx, dy):
        return Box((self[0] + dx, self[1] + dy, self[2] + dx, self[3] + dy))


class NS(object):
    """Attribute namespace over a dict (missing names raise ExprError with the known keys)."""

    def __init__(self, what, d):
        object.__setattr__(self, '_what', what)
        object.__setattr__(self, '_d', d)

    def __getattr__(self, k):
        d = object.__getattribute__(self, '_d')
        if k in d:
            v = d[k]
            return NS('%s.%s' % (self._what, k), v) if isinstance(v, dict) else v
        raise ExprError('%s has no %r (known: %s)' % (self._what, k, ', '.join(sorted(map(str, d)))))

    def __getitem__(self, k):
        return self.__getattr__(k)

    def get(self, k, default=None):
        d = object.__getattribute__(self, '_d')
        v = d.get(k, default)
        return NS('%s.%s' % (self._what, k), v) if isinstance(v, dict) else v

    def __len__(self):
        return len(object.__getattribute__(self, '_d'))

    def __contains__(self, k):
        return k in object.__getattribute__(self, '_d')


def value(v, names=None, inst=None):
    """Resolve a template value (see module doc)."""
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, (list, tuple)):
        return sum(value(t, names, inst) for t in v)
    if isinstance(v, str):
        if v.startswith('='):
            return evaluate(v[1:], names)
        if params.resolve(v) is not None:
            r = params.get(v, inst)
            if r == 'auto':
                raise ExprError('parameter %s is still auto at this point' % v)
            return float(r) if isinstance(r, (int, float)) and not isinstance(r, bool) else r
        if '.' in v and names is not None:
            return lookup(v, names)
        raise ExprError('cannot resolve %r (not a number, registry path or =expression)' % v)
    raise ExprError('bad value %r' % (v,))


def lookup(ref, names):
    """Dotted reference into the namespace (``CT_MAIN.port.VSS``)."""
    parts = ref.split('.')
    cur = names
    for k in parts:
        if isinstance(cur, dict):
            if k not in cur:
                raise ExprError('reference %s: %r unknown (known: %s)' % (ref, k, ', '.join(sorted(map(str, cur)))))
            cur = cur[k]
        else:
            try:
                cur = getattr(cur, k)
            except AttributeError:
                raise ExprError('reference %s: %r unknown' % (ref, k))
    return cur


def evaluate(src, names):
    env = {'min': _min, 'max': _max, 'abs': abs, 'snap': snap, 'len': len, 'round': round, 'int': int, 'float': float, 'P': lambda p, i=None: value(p, None, i)}
    for k, v in (names or {}).items():
        env[k] = NS(k, v) if isinstance(v, dict) else v
    try:
        return eval(src, {'__builtins__': {}}, env)
    except ExprError:
        raise
    except Exception as e:      # noqa: BLE001 - report the expression
        raise ExprError('expression %r: %s' % (src, e))
