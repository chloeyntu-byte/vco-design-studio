"""Passive classes (contract §27): the Flux structure registry seen from layout-gen and DS.

Every magnet belongs to a class (``inductor``: P / N / [CT]; ``transformer``: P1 / P2 / S1 / S2 / [PCT] / [SCT]); the
structure (a Flux model registered in ``flux_api.passive_registry()``) only decides the geometry and the symbol shape.
Nothing here names a structure: classes, standard ports, symbol shapes and the parameter split come from the pinned
Flux registry (``inductor.flux_call`` op ``registry`` / ``magnet_fields``), so a structure Flux registers later works
without a change here.

* :func:`registry` / :func:`structure_entry` / :func:`structure_class` / :func:`symbol_shape`: registry lookups.
* :func:`magnet_fields`: the §27 form (class, structure, params, layers, pgs, ring) of a Flux design.
* :func:`orient_flux`: a Flux generate() result turned by an orientation move (R0 / MY / MX / R180), the move a
  structure switch applies so that every main port keeps its side and order (``flux_api.switch_structure``).
* :func:`move_between`: the move that takes one magnet orientation to another (``inverse(a) * b``).
"""
import copy

from .geom import _MAT, _ORIENT_OF, compose

# role of a layout-gen magnet (Magnetic ``kind``) -> passive class (the tail coil is an inductor)
KIND_CLASS = {'inductor': 'inductor', 'tail': 'inductor', 'transformer': 'transformer'}
# winding roles of §21 design_l_nh -> the §27 target names of the class
L_TARGETS = {'inductor': {'inductor': 'L'}, 'transformer': {'primary': 'L1', 'secondary': 'L2'}}
MOVES = ('R0', 'MY', 'MX', 'R180')


def registry(profile, cache_dir):
    """``flux_api.passive_registry()`` of the pinned Flux (memoised by ``inductor.flux_call``); None without Flux."""
    from . import inductor
    if not profile or not cache_dir or not (profile.get('flux') or {}).get('source'):
        return None
    return inductor.flux_call(['registry'], {}, profile, cache_dir)['registry']


def structure_entry(reg, structure):
    for row in (reg or {}).get('structures') or []:
        if row.get('id') == structure:
            return row
    return None


def structure_class(reg, structure):
    """Class of a registered structure; None when the registry is absent or the structure unknown."""
    row = structure_entry(reg, structure)
    return row.get('class') if row else None


def structures(reg, cls=None):
    return [row['id'] for row in (reg or {}).get('structures') or [] if cls is None or row.get('class') == cls]


def symbol_shape(reg, structure):
    row = structure_entry(reg, structure)
    return row.get('symbol_shape') if row else None


def class_ports(reg, cls):
    """{'ports', 'required', 'optional', 'roles', 'windings'} of a class."""
    return ((reg or {}).get('classes') or {}).get(cls)


def magnet_fields(design, profile, cache_dir):
    """§27 fields (class, structure, params, layers, pgs, ring) of a Flux design (Flux's own split, so that
    ``passive_registry.magnet_design`` of the fields is the design again: no ``magnet_design_mismatch``)."""
    from . import inductor
    return inductor.flux_call(['magnet_fields'], design, profile, cache_dir)['magnet_fields']


def model_params(reg, structure):
    """Names of the structure's own Flux parameters per the registry (optimizer variables + leg fields + aliases)."""
    row = structure_entry(reg, structure) or {}
    names = {p.get('name') for p in row.get('parameters') or []}
    names |= set(row.get('leg_fields') or [])
    names |= set((row.get('aliases') or {}).keys())
    return {n for n in names if n}


# ------------------------------------------------------------------------------------------------ orientation
def inverse(o):
    a, b, c, d = _MAT[o]
    return _ORIENT_OF[(a, c, b, d)]          # orthogonal: inverse = transpose


def move_between(base, target):
    """The move m with compose(base, m) == target."""
    return compose(inverse(base or 'R0'), target or 'R0')


def _pt(m, p):
    a, b, c, d = m
    return [round(a * p[0] + b * p[1], 6) + 0.0, round(c * p[0] + d * p[1], 6) + 0.0]


def _box(m, bb):
    (x1, y1), (x2, y2) = bb
    p, q = _pt(m, (x1, y1)), _pt(m, (x2, y2))
    return [[min(p[0], q[0]), min(p[1], q[1])], [max(p[0], q[0]), max(p[1], q[1])]]


_SIDE = {'bottom': (0, -1), 'top': (0, 1), 'left': (-1, 0), 'right': (1, 0)}
_SIDE_OF = {v: k for k, v in _SIDE.items()}


def _side(m, s):
    if s not in _SIDE:
        return s
    return _SIDE_OF[tuple(int(v) for v in _pt(m, _SIDE[s]))]


def orient_flux(r, move):
    """Copy of a Flux generate() result (pins, bounds, leg_gaps, geometry polygons / vias / ports / bounds and the
    point metrics) with every coordinate taken through the orientation ``move`` (one of MOVES: via arrays keep their
    rows / columns). ``R0`` returns ``r`` unchanged."""
    if not move or move == 'R0':
        return r
    if move not in MOVES:
        raise ValueError('orientation move %s: only %s keep via arrays and leg directions' % (move, '/'.join(MOVES)))
    m = _MAT[move]
    out = copy.deepcopy(r)

    def pins(rows):
        for p in rows or []:
            if p.get('bbox'):
                p['bbox'] = _box(m, p['bbox'])
            if p.get('center'):
                p['center'] = _pt(m, p['center'])
            if p.get('access_direction'):
                p['access_direction'] = _side(m, p['access_direction'])
    pins(out.get('pins'))
    if out.get('bounds'):
        out['bounds'] = _box(m, out['bounds'])
    for gap in (out.get('leg_gaps') or {}).values():
        reg = gap.get('region')
        if reg and len(reg) == 4:
            b = _box(m, [[reg[0], reg[1]], [reg[2], reg[3]]])
            gap['region'] = [b[0][0], b[0][1], b[1][0], b[1][1]]
        if gap.get('pins') and m[0] < 0:
            gap['pins'] = list(reversed(gap['pins']))         # ordered left to right
    g = out.get('geometry')
    if g:
        for poly in g.get('polygons') or []:
            poly['points'] = [_pt(m, q) for q in poly['points']]
        for v in g.get('vias') or []:
            v['origin'] = _pt(m, v['origin'])
            if v.get('bbox'):
                v['bbox'] = _box(m, v['bbox'])
        pins(g.get('ports'))
        if g.get('bounds'):
            g['bounds'] = _box(m, g['bounds'])
        met = g.get('metrics') or {}
        for key in ('tap_midpoint', 'octagonal_center'):
            if met.get(key):
                met[key] = _pt(m, met[key])
        for st in (met.get('tap_stacks') or {}).values():
            cv = st.get('contact_via') or {}
            if cv.get('origin'):
                cv['origin'] = _pt(m, cv['origin'])
        if met.get('leg_bottom') is not None and m[3] < 0:
            met['leg_top'] = -met.pop('leg_bottom')          # the legs leave at the top after a y flip
        if met.get('terminal_directions'):
            met['terminal_directions'] = {k: _side(m, v) for k, v in met['terminal_directions'].items()}
        met['orient_move'] = move
    out['orient_move'] = move
    return out


def default_registry(profile=None, cache_dir=None):
    """Registry of the layout profile's pinned Flux (its cache_dir unless given); None when Flux is unavailable."""
    try:
        from .tools import load_profile
        from .cli import flux_cache
        prof = load_profile(profile)
        return registry(prof, flux_cache(prof, cache_dir))
    except Exception:            # noqa: BLE001 - no Flux: callers fall back to the request's own data
        return None


def fit_structure(reg, structure):
    """(fmp structure, proxy) for a structure's schematic_fit view: its own model pack when the registry says it is
    available, else the first structure of the same class whose pack is (proxy True); the structure itself without a
    registry."""
    row = structure_entry(reg, structure)
    if row is None or (row.get('model_pack') or {}).get('status') == 'available':
        return structure, False
    for other in (reg or {}).get('structures') or []:
        if other.get('class') == row.get('class') and (other.get('model_pack') or {}).get('status') == 'available':
            return other['id'], True
    return structure, False


def template_structure(structure_key, magnet):
    """The structure the layout template of ``structure_key`` ('family/variant') draws ``magnet`` with (its section
    ``model``), or None (no such template / section).

    A family whose layout pack is not installed raises ``PackNotInstalled(<family>.layout)`` naming the pack: the stock
    model decides whether a Passive_TOP magnet was restyled (split_schematic), so it is never guessed silently."""
    from .. import packs
    from . import floorplan, ringfit
    try:
        fam, var = structure_key.split('/', 1)
    except (ValueError, AttributeError):
        return None
    try:
        tpl = floorplan.load_template(fam, var)
    except packs.PackNotInstalled as e:
        raise packs.PackNotInstalled(fam, 'layout', 'passive_class.template_structure(%r, %s) needs the layout template '
                                     'of %s to know the stock structure of the magnet' % (
                                         structure_key, (magnet or {}).get('name') if isinstance(magnet, dict) else magnet,
                                         structure_key)) from e
    except (OSError, ValueError, AttributeError):
        return None
    path = ringfit._section_of(tpl, magnet)
    return ringfit._get(tpl, path).get('model') if path else None
