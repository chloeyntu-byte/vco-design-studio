"""Generator protocol (L2): every module generator is a :class:`Block`.

    class Block:
        name: str                                             # 'sca', 'gm', ... (= registry block of its parameters)
        PARAMS: list[Param]                                   # registry v2: <block>.<inst>.<param>
        def estimate(self, design, params=None, nets=None) -> Footprint   # no geometry: bbox, port rects, key sizes
        def build(self, ctx, design=None, params=None, nets=None) -> Cell # geometry + Ports
        def checks(self, design, params=None) -> list[Violation]          # model domain, DRC-derived bounds, NI
        def lvs_unit(self) -> bool                            # module-level LVS on its own (schematic cell exists)

* ``design``: the physical design (``design.physical``: cells, devices, nets of the packaged schematic).
* ``params``: a ``params.ParamSet`` (None = the active set); instance scope = ``self.inst``.
* ``nets``: terminal -> net name of this instance (from the schematic). Generators never hard-code net names: the
  Ports they publish carry the net, the caller maps it.
* Orientation: a generator builds in its canonical orientation (documented per block); the caller (plugin / F2
  assembly engine) applies R0 / MY / MX / R90 ... with the instance transform.
* ``flat`` blocks (device groups that are top-level devices of the schematic: SourceRow, FixedCap) return a Cell that
  the caller merges into its own cell (``Cell.merge``); the hierarchy and the LVS source stay unchanged.
"""
import contextlib

from .. import params as _params
from ..geom import Port, union
from ..pcells import snap


class Footprint(object):
    """Result of :meth:`Block.estimate`: bbox, ports (name -> Port), dims (key sizes), meta."""

    def __init__(self, bbox, ports=None, dims=None, meta=None):
        self.bbox = tuple(snap(v) for v in bbox)
        self.ports = dict(ports or {})
        self.dims = dict(dims or {})
        self.meta = dict(meta or {})

    @property
    def width(self):
        return self.bbox[2] - self.bbox[0]

    @property
    def height(self):
        return self.bbox[3] - self.bbox[1]

    def as_dict(self):
        return {'bbox': [round(v, 4) for v in self.bbox], 'ports': {k: p.as_dict() for k, p in sorted(self.ports.items())},
                'dims': self.dims, 'meta': self.meta}


def footprint(cell, names=None):
    """Footprint of a built cell (for the estimate == build tests and for callers that already built)."""
    ports = {k: (p if isinstance(p, Port) else Port(k, p[0], p[1])) for k, p in cell.ports.items()
             if names is None or k in names}
    return Footprint(cell.bbox(), ports)


_RULES = {}


def rules(pdk=None):
    """Layout rules of ``pdk``; None: the rules of the build in progress (layers.active_rules), else demo_a (a block
    estimated outside a build, e.g. a unit test)."""
    if pdk is None:
        from .. import layers as _layers
        act = _layers.active_rules()
        if act is not None:
            return act
        pdk = 'demo_a'
    if pdk not in _RULES:
        from ..ctx import load_rules
        _RULES[pdk] = load_rules(pdk)
    return _RULES[pdk]


def violation(rule, where, value, allowed, text):
    from ..checks import _v
    return _v(rule, where, value, allowed, text)


class _Params(object):
    """``Block.PARAMS``: the registry entries of the block (resolved when read, after every module registered)."""

    def __get__(self, obj, cls):
        _params._load()
        return [p for p in _params.REGISTRY.values() if p.module == cls.name]


class Block(object):
    name = None
    PARAMS = _Params()
    flat = False
    lvs = False

    def __init__(self, inst=None, **opts):
        self.inst = inst
        self.opts = opts

    # ------------------------------------------------------------------ helpers
    @contextlib.contextmanager
    def active(self, ps=None):
        if ps is None:
            yield _params.current()
        else:
            with _params.active(ps):
                yield ps

    @staticmethod
    def layer(use):
        """Layer name of a functional use / stack role in the PDK of the build in progress (estimates have no ctx)."""
        from .. import layers as _layers
        return _layers.layer(rules(), use)

    def P(self, pname):
        """Value of <block>.<inst>.<pname> (instance scope first)."""
        return _params.get('%s.*.%s' % (self.name, pname), self.inst)

    def used_params(self):
        out = {}
        for p in self.PARAMS:
            # peek: a snapshot is not a use (params() `used` = read by the generator; audit of the optimizer:
            # sca.*.rf_strap_width showed used on scaled banks that never read it)
            out[p.inst_path(self.inst) if (self.inst and p.inst == '*') else p.path] = _params.peek(p.path, self.inst)
        return out

    @staticmethod
    def top_cell(design):
        return design['cells'][design['top']]

    def phys_cell(self, design, suffix=None):
        return design['cells']['%s_%s' % (design['top'], suffix or self.inst)]

    def annotate(self, cell, roles=None, nets=None, est=None):
        """Port roles / nets + meta (block identity, parameter snapshot, estimates) on a built cell."""
        for name, role in (roles or {}).items():
            if name in cell.ports:
                cell.set_role(name, role, (nets or {}).get(name))
        cell.meta.update({'block': self.name, 'inst': self.inst, 'params': self.used_params(),
                          'opts': {k: v for k, v in self.opts.items() if isinstance(v, (int, float, str, bool, type(None)))}})
        if est:
            cell.meta['est'] = est
        return cell

    # ------------------------------------------------------------------ protocol
    def estimate(self, design, params=None, nets=None):
        raise NotImplementedError

    def build(self, ctx, design=None, params=None, nets=None):
        raise NotImplementedError

    def checks(self, design, params=None):
        return []

    def lvs_unit(self):
        return bool(self.lvs)


REGISTRY = {}


def register(cls):
    REGISTRY[cls.name] = cls
    return cls


def make(kind, inst=None, **opts):
    return REGISTRY[kind](inst, **opts)


_ = union
