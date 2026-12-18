"""Layout parameter registry v2 (schema ``vco.layout.params.v2``): every layout variable of every generator, its
default, range, sensitivity hint and source.

Paths (docs/LAYOUT_PARAMS.md "Registry v2"):

    <block>.<inst>.<param>     generator parameters; ``*`` = every instance (``sca.*.rf_strap_width``), an instance
                               name scopes one (``sca.CT_AUX.rf_strap_width``, ``source_row.MBP.bus_width``)
    magnetic.<inst>.<param>    Flux black boxes: ``tank`` (inductor), ``xfmr`` (transformer), ``tail``, ``*`` (legs)
    route.<net>.<param>        connection widths of one net class (``route.VDD.bar_width``, ``route.VSS.tie_gap``)
    assembly.<param>           top-level frame (block gaps, ring, pins)

The v1 paths (``module.param``, e.g. ``gm.strap_width``, ``legs.gap``, ``assembly.vdd_bar_width``) stay accepted
everywhere as aliases (``REGISTRY``, ``ParamSet.values`` / ``source`` / ``get``, ``--set``, the template ``params``
section); the receipt (:meth:`ParamSet.snapshot`) lists the v2 values and the alias -> v2 map.

Generator modules declare their variables with :func:`declare` (v1 path; the v2 path is derived by :func:`v2_path`).
A :class:`ParamSet` resolves them for one layout run:

    default  ->  template (``params`` section in v1 or v2 form, or the legacy template key named by ``alias``)
             ->  ``--set path=value`` (v2 or v1 path; ``block.INSTANCE.param`` for one instance)
             ->  auto (value ``"auto"``: derived by the generator at build time, formula recorded)

Values are checked at plan time against ``lo``/``hi`` and the constraint expression (Python expression over ``v`` =
the value and ``p('other.param')``): a violation raises ``checks.LayoutCheckError`` naming the rule ``P``.

ParamSpec fields: default, unit, lo/hi, constraint, auto, cat (R / C / area / DRC: what it influences), tunable
(False = a design-rule value listed for reference, ``--set`` refused), sens (sensitivity hint: direction of the
series R and the parasitic C when the value is increased, '+' / '-' / '0' / '?'), doc, alias (legacy template key).
"""
import contextlib
import hashlib
import json
import math
import threading

SCHEMA = 'vco.layout.params.v2'
MODULES = {}            # v1 module and v2 block -> description


class _ThreadStack(threading.local):
    """Stack of active ParamSets, one per thread (layout API sessions may build in parallel threads)."""

    def __init__(self):
        self.items = []

    def __bool__(self):
        return bool(self.items)

    def __len__(self):
        return len(self.items)

    def __getitem__(self, k):
        return self.items[k]

    def append(self, x):
        self.items.append(x)

    def pop(self):
        return self.items.pop()


_ACTIVE = _ThreadStack()  # stack of ParamSet (per thread)

# ------------------------------------------------------------------------------------------- v1 -> v2 paths
BLOCK_OF = {'sca': 'sca', 'gm': 'gm', 'fixed_caps': 'fixed_cap', 'src_row': 'source_row', 'decap': 'decap', 'bias': 'bias'}
MAGNETIC_OF = {'inductor': 'tank', 'transformer': 'xfmr', 'tail': 'tail'}
SPECIAL = {
    'legs.gap': 'magnetic.*.leg_gap', 'legs.width': 'magnetic.*.leg_width', 'tail.coil_width': 'magnetic.tail.width',
    'assembly.vdd_bar_width': 'route.VDD.bar_width', 'assembly.vdd_trunk_width': 'route.VDD.trunk_width',
    'assembly.vss_tie_max_width': 'route.VSS.tie_max_width', 'assembly.vss_tie_gap': 'route.VSS.tie_gap',
    'assembly.vss_landing_width': 'route.VSS.landing_width', 'assembly.tail_strap_width': 'route.S.tail_strap_width',
    'assembly.head_sheet_stripe': 'route.SP.sheet_stripe', 'xfmr.trunk_vss_width': 'route.VSS.xfmr_trunk_width',
    'xfmr.trunk_vdd_width': 'route.VDD.xfmr_trunk_width', 'xfmr.gm_vdd_strap': 'route.VDD.xfmr_gm_strap',
    'xfmr.split_cap_line_width': 'route.SPLIT.line_width', 'bias.coil_gap': 'assembly.bias_coil_gap',
}
V2_DOCS = {
    'magnetic': 'Flux black boxes (Magnetic generator): `tank` differential inductor, `xfmr` coplanar transformer, `tail` '
                'octagonal tail coil and its placement rules, `*` the M9 legs below the Flux leads.',
    'route': 'Connection widths per net class (`route.<net>.<param>`): VDD bar / trunks, VSS ties and landings, tail / head '
             'current straps, transformer trunks, split-cap lines.',
    'fixed_cap': 'FixedCap generator (C0 / C0_R, CFP, C0B ...): MIM per row across the legs.',
    'source_row': 'SourceRow generator (MB / MBP / BIAS MB): m pcells in a row with D / S / G buses. Instance = device name.',
}


def v2_path(v1):
    """v2 path of a v1 path (``gm.strap_width`` -> ``gm.*.strap_width``); v2 paths are returned unchanged."""
    if v1 in SPECIAL:
        return SPECIAL[v1]
    parts = v1.split('.')
    if len(parts) != 2:
        return v1
    mod, name = parts
    if mod in BLOCK_OF:
        return '%s.*.%s' % (BLOCK_OF[mod], name)
    if mod in MAGNETIC_OF:
        return 'magnetic.%s.%s' % (MAGNETIC_OF[mod], name)
    if mod == 'xfmr':
        return 'assembly.xfmr_%s' % name
    return v1


class AliasDict(dict):
    """dict keyed by v2 paths that also answers to the v1 alias of a key."""

    def _k(self, k):
        if isinstance(k, str) and not dict.__contains__(self, k) and k in ALIASES:
            return ALIASES[k]
        return k

    def __getitem__(self, k):
        return dict.__getitem__(self, self._k(k))

    def __setitem__(self, k, v):
        dict.__setitem__(self, self._k(k), v)

    def __contains__(self, k):
        return dict.__contains__(self, self._k(k))

    def get(self, k, d=None):
        return dict.get(self, self._k(k), d)


REGISTRY = AliasDict()  # v2 path -> Param
ALIASES = {}            # v1 path -> v2 path

_GROW = ('width', 'strap', 'plate', 'stripe', 'landing', 'bus', 'column_max', 'riser_min', 'rail_width', 'layers')
_SPACE = ('gap', 'clear', 'offset', 'margin', 'pitch', 'spacing', 'jog', 'inset', 'extra', 'length')
SENS = {   # explicit hints (v1 path): (R, C) when the value grows
    'legs.gap': ('+', '-'), 'legs.width': ('-', '+'), 'gm.source_plate': ('-', '+'), 'gm.source_plate_top': ('-', '+'),
    'gm.gate_finger_pitch': ('+', '-'), 'gm.gate_band_inset': ('+', '-'), 'gm.drain_riser_clear': ('+', '-'),
    'gm.drain_strap_layers': ('?', '?'), 'gm.gate_strap_layers': ('?', '?'), 'src_row.drain_riser_pitch': ('+', '-'),
    'src_row.gate_riser_pitch': ('+', '-'), 'sca.unit_pitch': ('+', '-'), 'sca.strip_side': ('?', '?'),
    'inductor.inner_diameter': ('+', '+'), 'inductor.turns': ('+', '+'), 'inductor.leg_length': ('+', '+'),
    'transformer.inner_diameter': ('+', '+'), 'transformer.primary_turns': ('+', '+'), 'transformer.secondary_turns': ('+', '+'),
    'transformer.terminal_gap': ('+', '-'), 'tail.inner_diameter': ('+', '+'), 'tail.l_scale': ('+', '+'),
    'tail.k_max': ('0', '0'), 'tail.k_cm_max': ('0', '0'), 'tail.min_clear': ('+', '-'), 'assembly.block_gap': ('+', '-'),
    'assembly.top_gap': ('+', '-'), 'assembly.ring_width': ('-', '+'), 'assembly.shield_tap_offset': ('?', '0'),
}


def _sens(v1, cat, name):
    if v1 in SENS:
        r, c = SENS[v1]
    elif any(t in name for t in _GROW):
        r, c = ('-' if 'R' in cat else '0'), ('+' if 'C' in cat else '0')
    elif any(t in name for t in _SPACE):
        r, c = ('+' if 'R' in cat else '0'), ('-' if 'C' in cat else '0')
    else:
        r, c = ('?' if 'R' in cat else '0'), ('?' if 'C' in cat else '0')
    return {'R': r, 'C': c}


class Param(object):
    __slots__ = ('path', 'v1', 'default', 'unit', 'lo', 'hi', 'constraint', 'doc', 'cat', 'auto', 'tunable', 'alias', 'kind',
                 'sens')

    def __init__(self, path, default, unit='um', lo=None, hi=None, constraint=None, doc='', cat=(), auto=None,
                 tunable=True, alias=None, kind=None, sens=None, v1=None):
        self.path, self.default, self.unit, self.lo, self.hi = path, default, unit, lo, hi
        self.constraint, self.doc, self.cat, self.auto, self.tunable, self.alias = constraint, doc, tuple(cat), auto, tunable, alias
        self.kind = kind or (type(default).__name__ if default not in (None, 'auto') else 'float')
        self.v1 = v1 or path
        self.sens = dict(sens) if sens else _sens(self.v1, self.cat, self.name)

    @property
    def module(self):
        """v2 block (first path element)."""
        return self.path.split('.', 1)[0]

    @property
    def v1module(self):
        return self.v1.split('.', 1)[0]

    @property
    def inst(self):
        parts = self.path.split('.')
        return parts[1] if len(parts) == 3 else None

    @property
    def name(self):
        return self.path.rsplit('.', 1)[1]

    def inst_path(self, inst):
        """v2 path of this parameter for one instance (``gm.GM_P.strap_width``)."""
        parts = self.path.split('.')
        if len(parts) == 3 and parts[1] == '*':
            return '%s.%s.%s' % (parts[0], inst, parts[2])
        return '%s[%s]' % (self.path, inst)

    def spec(self):
        return {'default': self.default, 'unit': self.unit, 'lo': self.lo, 'hi': self.hi, 'constraint': self.constraint,
                'doc': self.doc, 'cat': list(self.cat), 'auto': self.auto, 'tunable': self.tunable, 'alias': self.alias,
                'v1': self.v1, 'sens': dict(self.sens)}


# ------------------------------------------------------------------------------- grid snapping (api 1.5.1)
DEFAULT_GRID = 0.005     # um, manufacturing grid (rules ``grid``; data/layout_rules/<pdk>.json)
GRID_FACTOR = 2          # legal step of a geometric value = GRID_FACTOR x grid
SNAP_RULE = ('every numeric um parameter (kind float) is snapped before the generators read it: value_snapped = '
             'round_half_up(value / step) * step with step = 2 x grid (10 nm on the 5 nm grid: generators draw widths '
             'symmetric about a centre line and take midpoints of edges, so half of the value must be on the grid too); '
             'a value inside [lo, hi] that would snap outside goes to the nearest step inside; integers, strings, lists, '
             'auto and non-geometric units (ohm, -, layer) are not snapped (step 1 for integers, null otherwise)')


def step_of(p, grid=None):
    """Legal step of parameter ``p`` (um floats: GRID_FACTOR x grid; integers: 1; else None)."""
    if isinstance(p.default, bool) or p.kind == 'bool':
        return None
    if p.kind == 'int':
        return 1
    if p.kind == 'float' and p.unit == 'um':
        return round(GRID_FACTOR * float(grid or DEFAULT_GRID), 9)
    return None


def snap_value(v, step, lo=None, hi=None):
    """``v`` on multiples of ``step`` (round half up, decimal arithmetic: 4.875 -> 4.88 on 0.01, independent of the
    binary representation). A value inside [lo, hi] stays inside (nearest step towards the inside)."""
    from decimal import Decimal, ROUND_HALF_UP, ROUND_CEILING, ROUND_FLOOR
    d, st = Decimal(repr(float(v))), Decimal(repr(float(step)))

    def q(x, mode):
        return float((x / st).quantize(Decimal(1), rounding=mode) * st)
    out = q(d, ROUND_HALF_UP)
    if lo is not None and float(v) >= lo - 1e-9 and out < lo - 1e-9:
        out = q(Decimal(repr(float(lo))), ROUND_CEILING)
    if hi is not None and float(v) <= hi + 1e-9 and out > hi + 1e-9:
        out = q(Decimal(repr(float(hi))), ROUND_FLOOR)
    return round(out, 6)


def module(name, doc):
    MODULES[name] = doc


def declare(path, default, **kw):
    """Declare a parameter by its v1 path (``module.param``) or a v2 path; returns the Param."""
    v2 = v2_path(path)
    if v2 in REGISTRY or path in ALIASES:
        raise ValueError('layout parameter %s declared twice' % path)
    p = Param(v2, default, v1=path, **kw)
    dict.__setitem__(REGISTRY, v2, p)
    if path != v2:
        ALIASES[path] = v2
    blk = p.module
    if blk not in MODULES:
        MODULES[blk] = V2_DOCS.get(blk) or MODULES.get(p.v1module, '')
    return p


def resolve(path):
    """v2 path of a (v1 or v2) registry path, None when unknown."""
    if dict.__contains__(REGISTRY, path):
        return path
    return ALIASES.get(path)


def _load():
    """Import every module that declares parameters (registration happens at import)."""
    import importlib
    for m in ('array', 'aux_bank', 'bitbank', 'gm', 'inductor', 'passive', 'tail', 'sca', 'routing', 'floorplan',
              'floorplan_aux', 'xfmr', 'xfmr_same', 'assembly', 'engine.router', 'engine.hooks', 'engine.frame'):
        try:
            importlib.import_module('vco_studio.layout.' + m)
        except ImportError as e:
            if ("'%s'" % m) not in str(e) and m not in str(e):
                raise


class ParamError(ValueError):
    pass


def _getpath(d, keys):
    for k in keys:
        if not isinstance(d, dict) or k not in d:
            return None, False
        d = d[k]
    return d, True


def parse_sets(items):
    out = []
    for it in items or []:
        if '=' not in it:
            raise ParamError('--set %s: expected key=value' % it)
        k, v = it.split('=', 1)
        try:
            v = json.loads(v)
        except ValueError:
            pass
        out.append((k.strip(), v))
    return out


class ParamSet(object):
    """Resolved parameter values of one layout run (+ where each came from). Keys are v2 paths; v1 aliases work."""

    def __init__(self, template=None, sets=None, readonly=False, grid=None):
        _load()
        self.readonly = readonly        # the module-level default set (no build active): never records
        self.grid = float(grid or DEFAULT_GRID)
        self.snapped = {}               # where -> {requested, snapped, step, source} (values moved by the grid snap)
        self.requested = {}             # where -> value as given (only for snapped entries)
        template = template or {}
        self.values, self.source, self.inst = AliasDict(), AliasDict(), {}
        self.auto_formula, self.used = {}, set()
        self.aliases_used = {}          # v1 path given by the user (template / --set) -> v2 path
        self.late = []                  # violations found while building (e.g. a pitch below its derived minimum)
        tp = template.get('params') or {}
        for path, p in REGISTRY.items():
            v, src = p.default, 'default'
            if p.alias:
                tv, ok = _getpath(template, p.alias.split('.'))
                if ok:
                    v, src = tv, 'template'
            for form in (p.v1, path):
                tv, ok = _getpath(tp, form.split('.'))
                if ok and not isinstance(tv, dict):
                    v, src = tv, 'template'
                    if form != path:
                        self.aliases_used[form] = path
            self.values[path], self.source[path] = v, src
            # instance-scoped template values: params.<block or v1 module>.<INSTANCE>.<name>
            if p.inst == '*':
                for mname in {p.module, p.v1module}:
                    mod = tp.get(mname) if isinstance(tp.get(mname), dict) else {}
                    for k, sub in mod.items():
                        if k != '*' and isinstance(sub, dict) and p.name in sub:
                            self.inst[(path, k)] = (sub[p.name], 'template')
        self.unknown = []
        for k, v in sets or []:
            self._apply_set(k, v)
        self._snap_all()

    # ---------------------------------------------------------------- grid snap (api 1.5.1)
    def step(self, path):
        return step_of(REGISTRY[self._path(path)], self.grid)

    def _snap_one(self, path, v, where, src):
        p = REGISTRY[path]
        st = step_of(p, self.grid)
        if st is None or p.kind != 'float' or isinstance(v, bool) or not isinstance(v, (int, float)):
            return v
        if isinstance(v, float) and math.isnan(v):
            return v
        x = snap_value(v, st, p.lo, p.hi)
        if abs(x - float(v)) > 1e-12:
            self.snapped[where] = {'requested': v, 'snapped': x, 'step': st, 'source': src}
            self.requested[where] = v
            return x
        return v

    def _snap_all(self):
        """Every geometric value on its legal step before any generator reads it (SNAP_RULE)."""
        for path in list(REGISTRY):
            self.values[path] = self._snap_one(path, self.values[path], path, self.source[path])
        for (path, inst), (v, src) in list(self.inst.items()):
            self.inst[(path, inst)] = (self._snap_one(path, v, REGISTRY[path].inst_path(inst), src), src)

    def value_requested(self, where):
        """The value as given (template / --set) of a v2 path or instance path; equal to the drawn value unless snapped."""
        return self.requested.get(where)

    def _apply_set(self, key, v):
        path = resolve(key)
        if path is not None:
            p = REGISTRY[path]
            if not p.tunable:
                raise ParamError('--set %s: %s is a design-rule value (not tunable)' % (key, path))
            self.values[path], self.source[path] = v, '--set'
            if key != path:
                self.aliases_used[key] = path
            return True
        parts = key.split('.')
        if len(parts) == 3:
            base = resolve('%s.*.%s' % (parts[0], parts[2])) or resolve('%s.%s' % (parts[0], parts[2]))
            if base is not None and REGISTRY[base].inst == '*':
                if not REGISTRY[base].tunable:
                    raise ParamError('--set %s: %s is a design-rule value (not tunable)' % (key, base))
                self.inst[(base, parts[1])] = (v, '--set')
                v2 = REGISTRY[base].inst_path(parts[1])
                if key != v2:
                    self.aliases_used[key] = v2
                return True
        for path, p in REGISTRY.items():       # legacy template key (e.g. ring.width)
            if p.alias == key:
                self.values[path], self.source[path] = v, '--set'
                self.aliases_used[key] = path
                return True
        blocks = set(MODULES) | {q.module for q in REGISTRY.values()} | {q.v1module for q in REGISTRY.values()}
        if parts[0] in blocks:
            known = sorted(q.path for q in REGISTRY.values() if parts[0] in (q.module, q.v1module))
            raise ParamError('--set %s: unknown parameter of %s (known: %s)' % (key, parts[0], ', '.join(known)))
        self.unknown.append(key)            # plain template override (not a registry parameter)
        return False

    # ---------------------------------------------------------------- access
    def _path(self, path):
        q = resolve(path)
        if q is None:
            raise KeyError('undeclared layout parameter %s' % path)
        return q

    def get(self, path, inst=None):
        path = self._path(path)
        self.used.add(path)
        if inst is not None and (path, inst) in self.inst:
            self.used.add((path, inst))
            return self.inst[(path, inst)][0]
        return self.values[path]

    def mark_template_reads(self, prefix, keys):
        """Record the registry parameters read straight from a template section (``prefix`` = its alias root, e.g.
        ``inductor`` or ``tail.inductor``; ``keys`` = the keys the generator took): the Flux request is built from the
        template, not through get(), so its parameters were never marked used."""
        if self.readonly:
            return
        keys = set(keys)
        for path, p in REGISTRY.items():
            if p.alias and p.alias.startswith(prefix + '.') and p.alias[len(prefix) + 1:] in keys:
                self.used.add(path)

    def peek(self, path, inst=None):
        """The value without marking it used (receipts / snapshots: ``used`` means read by a generator)."""
        path = self._path(path)
        if inst is not None and (path, inst) in self.inst:
            return self.inst[(path, inst)][0]
        return self.values[path]

    def source_of(self, path, inst=None):
        path = self._path(path)
        if inst is not None and (path, inst) in self.inst:
            return self.inst[(path, inst)][1]
        return self.source[path]

    def _where(self, path, inst):
        return path if inst is None else REGISTRY[path].inst_path(inst)

    def set_auto(self, path, value, formula=None, inst=None):
        """Record the value an 'auto' parameter resolved to (by the module that derives it)."""
        if self.readonly:
            return value
        path = self._path(path)
        if inst is None:
            self.values[path] = value
            self.source[path] = 'auto'
        else:
            self.inst[(path, inst)] = (value, 'auto')
        self.auto_formula[self._where(path, inst)] = formula or REGISTRY[path].auto
        self.used.add(path)
        return value

    def require(self, path, ok, inst=None, text=''):
        """A derived bound found by the module that uses the value (refused at the end of the plan)."""
        if not ok and not self.readonly:
            item = (self._where(self._path(path), inst), text)
            if item not in self.late:
                self.late.append(item)
        return ok

    # ---------------------------------------------------------------- checks
    def violations(self):
        """[(path, text)] for values outside their range / constraint ('auto' values are checked when resolved)."""
        out = list(self.late)

        def p_(q):
            return self.values[q]
        items = [(path, self.values[path], None) for path in REGISTRY] + [(k[0], v[0], k[1]) for k, v in self.inst.items()]
        for path, v, inst in items:
            p = REGISTRY[path]
            where = self._where(path, inst)
            if v == 'auto' or v is None:
                if v == 'auto' and p.auto is None:
                    out.append((where, 'value auto, but %s has no auto rule' % path))
                continue
            if isinstance(p.default, bool) or p.kind == 'bool':
                if not isinstance(v, bool):
                    out.append((where, 'value %r, expected true/false' % (v,)))
                continue
            if p.kind == 'str' and isinstance(v, str):
                if p.constraint and not _eval(p.constraint, v, p_):
                    out.append((where, 'value %r violates %s' % (v, p.constraint)))
                continue
            if p.kind == 'points':
                ok = isinstance(v, (list, tuple)) and all(
                    isinstance(q, (list, tuple)) and len(q) == 2 and all(c is None or isinstance(c, (int, float, str)) and
                                                                          not isinstance(c, bool) for c in q) for q in v)
                if not ok:
                    out.append((where, 'value %r, expected [[x, y], ...] (number, expression or null)' % (v,)))
                continue
            if isinstance(p.default, (list, tuple)) or p.kind in ('list', 'tuple'):
                if not isinstance(v, (list, tuple)) or not all(isinstance(q, str) for q in v):
                    out.append((where, 'value %r, expected a list of strings' % (v,)))
                continue
            try:
                x = float(v)
            except (TypeError, ValueError):
                out.append((where, 'value %r is not a number' % (v,)))
                continue
            if math.isnan(x):
                out.append((where, 'value is NaN'))
                continue
            if p.lo is not None and x < p.lo - 1e-9:
                out.append((where, 'value %g < %g (allowed %s..%s %s)' % (x, p.lo, p.lo, p.hi if p.hi is not None else '', p.unit)))
            if p.hi is not None and x > p.hi + 1e-9:
                out.append((where, 'value %g > %g (allowed %s..%s %s)' % (x, p.hi, p.lo if p.lo is not None else '', p.hi, p.unit)))
            if p.constraint:
                try:
                    ok = _eval(p.constraint, x, p_)
                except Exception as e:      # noqa: BLE001 - a broken constraint is a violation too
                    ok, txt = False, 'constraint %s failed: %s' % (p.constraint, e)
                    out.append((where, txt))
                    continue
                if not ok:
                    out.append((where, 'value %g violates %s' % (x, p.constraint)))
        return out

    # ---------------------------------------------------------------- report
    def table(self, used_only=False):
        rows = {}
        for path, p in sorted(REGISTRY.items()):
            if used_only and path not in self.used:
                continue
            rows[path] = {'value': self.requested.get(path, self.values[path]), 'value_snapped': self.values[path],
                          'step': step_of(p, self.grid), 'source': self.source[path], 'unit': p.unit,
                          'range': [p.lo, p.hi], 'constraint': p.constraint, 'cat': list(p.cat), 'tunable': p.tunable,
                          'sens': dict(p.sens), 'v1': p.v1, 'doc': p.doc}
            if path in self.auto_formula:
                rows[path]['auto'] = self.auto_formula[path]
            elif p.auto:
                rows[path]['auto_rule'] = p.auto
        for (path, inst), (v, src) in sorted(self.inst.items()):
            if used_only and (path, inst) not in self.used and path not in self.used:
                continue
            key = REGISTRY[path].inst_path(inst)
            rows[key] = dict(rows.get(path, {}), value=self.requested.get(key, v), value_snapped=v, source=src, instance=inst)
            f = self.auto_formula.get(key)
            if f:
                rows[key]['auto'] = f
        return rows

    def snapshot(self):
        vals = {k: self.values[k] for k in sorted(REGISTRY)}
        vals.update({REGISTRY[k[0]].inst_path(k[1]): v[0] for k, v in sorted(self.inst.items())})
        h = hashlib.sha256(json.dumps(vals, sort_keys=True, default=str).encode()).hexdigest()
        src = {k: s for k, s in self.source.items() if s != 'default'}
        src.update({REGISTRY[k[0]].inst_path(k[1]): v[1] for k, v in self.inst.items()})
        return {'schema': SCHEMA, 'hash': h, 'values': vals, 'non_default': src,
                'auto': dict((str(k), v) for k, v in self.auto_formula.items()), 'count': len(vals),
                'grid': self.grid, 'snapped': {k: dict(v) for k, v in sorted(self.snapped.items())},
                'aliases_used': dict(self.aliases_used), 'aliases': dict(sorted(ALIASES.items()))}


def _eval(expr, v, p_):
    return bool(eval(expr, {'__builtins__': {}, 'min': min, 'max': max, 'abs': abs}, {'v': v, 'p': p_}))


# --------------------------------------------------------------------------------------- active set

_DEFAULT = []


def current():
    if _ACTIVE:
        return _ACTIVE[-1]
    if not _DEFAULT:
        _DEFAULT.append(ParamSet(readonly=True))
    return _DEFAULT[0]


@contextlib.contextmanager
def active(ps):
    _ACTIVE.append(ps)
    try:
        yield ps
    finally:
        _ACTIVE.pop()


def from_template(pos):
    """Decorator for entry points taking a layout template as positional argument ``pos``: when no parameter set
    is active (direct calls from tests / scripts), run with ParamSet(template) so template values apply."""
    import functools

    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            if _ACTIVE:
                return fn(*a, **kw)
            tpl = a[pos] if len(a) > pos else kw.get('template', kw.get('t'))
            with active(ParamSet(tpl or {})):
                return fn(*a, **kw)
        return wrapper
    return deco


def get(path, inst=None):
    return current().get(path, inst)


def peek(path, inst=None):
    """Value without recording a use (meta snapshots)."""
    return current().peek(path, inst)


def scope(module_name, inst=None):
    """Accessor bound to one module (and optionally one instance): P = scope('gm', 'GM_P'); P('drain_strap_width')."""
    def P(name):
        return current().get('%s.%s' % (module_name, name), inst)
    return P


def doc_table():
    """Markdown table of every registered parameter (docs/LAYOUT_PARAMS.md is generated from this)."""
    _load()
    out = []
    for mod in sorted({p.module for p in REGISTRY.values()}):
        ps = sorted((p for p in REGISTRY.values() if p.module == mod), key=lambda p: p.path)
        out.append('### `%s` (%d: %d tunable)\n' % (mod, len(ps), sum(p.tunable for p in ps)))
        if MODULES.get(mod):
            out.append(MODULES[mod] + '\n')
        out.append('| parameter (v2) | v1 alias | default | unit | range / constraint | cat | sens R/C | auto | description |')
        out.append('|---|---|---|---|---|---|---|---|---|')
        for p in ps:
            rng = '%s..%s' % ('' if p.lo is None else p.lo, '' if p.hi is None else p.hi) if (p.lo is not None or p.hi is not None) else ''
            if p.constraint:
                rng = (rng + '; ' if rng else '') + '`%s`' % p.constraint
            if not p.tunable:
                rng = (rng + '; ' if rng else '') + 'rule (fixed)'
            alias = '`%s`' % p.v1 if p.v1 != p.path else ''
            if p.alias:
                alias += (' / ' if alias else '') + 'template `%s`' % p.alias
            out.append('| `%s` | %s | %s | %s | %s | %s | %s/%s | %s | %s |' % (
                p.path, alias, json.dumps(p.default), p.unit, rng, '/'.join(p.cat), p.sens['R'], p.sens['C'],
                p.auto or '', p.doc.replace('|', '/')))
        out.append('')
    return '\n'.join(out)


def schema():
    """JSON schema ``vco.layout.params.v2`` of the registry: one property per v2 path (types, ranges, defaults, unit,
    categories, sensitivity, tunable flag, v1 alias). UI and optimizers read this instead of the docs."""
    _load()
    props = {}
    for path, p in sorted(REGISTRY.items()):
        if p.kind == 'bool' or isinstance(p.default, bool):
            t = {'type': 'boolean'}
        elif p.kind == 'points':      # [[x, y], ...]: number, expression string or null (= any) per coordinate
            t = {'type': 'array', 'items': {'type': 'array', 'minItems': 2, 'maxItems': 2,
                                            'items': {'type': ['number', 'string', 'null']}}}
        elif p.kind in ('list', 'tuple'):
            t = {'type': 'array', 'items': {'type': 'string'}}
        elif p.kind == 'str':
            t = {'type': 'string'}
        elif p.kind == 'int':
            t = {'type': 'integer'}
        else:
            t = {'type': 'number'}
        if t['type'] in ('number', 'integer'):
            if p.lo is not None:
                t['minimum'] = p.lo
            if p.hi is not None:
                t['maximum'] = p.hi
        if p.default == 'auto':
            t = {'oneOf': [t, {'const': 'auto'}]}
        t.update({'default': p.default, 'description': p.doc, 'x-unit': p.unit, 'x-cat': list(p.cat), 'x-sens': dict(p.sens),
                  'x-tunable': p.tunable, 'x-block': p.module})
        if p.inst == '*':
            t['x-instance-scope'] = '%s' % p.inst_path('<INST>')
        if p.v1 != path:
            t['x-v1'] = p.v1
        if p.alias:
            t['x-template-key'] = p.alias
        if p.constraint:
            t['x-constraint'] = p.constraint
        if p.auto:
            t['x-auto'] = p.auto
        if not p.tunable:
            t['readOnly'] = True
        props[path] = t
    return {'$schema': 'https://json-schema.org/draft/2020-12/schema', '$id': SCHEMA, 'title': 'VCO layout parameters (registry v2)',
            'type': 'object', 'additionalProperties': False, 'properties': props,
            'patternProperties': {r'^[a-z_]+\.[A-Za-z0-9_]+\.[a-z_0-9]+$': {'description': 'instance-scoped value of a <block>.*.<param>'}},
            'x-aliases': dict(sorted(ALIASES.items())), 'x-blocks': {k: MODULES.get(k, '') for k in sorted({p.module for p in REGISTRY.values()})}}
