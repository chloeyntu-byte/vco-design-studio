"""Layout kernel (L1): cells with rectangles, polygons, vias, instances, pins, ports, keepouts and meta.

Coordinates are um. Everything is snapped to the 5 nm manufacturing grid when written.
A Cell is emitted to SKILL by skill.py (OA replay) or to GDS by gds.py (plan preview / quick geometry diff);
nothing here needs Cadence.

Kernel objects (docs/LAYOUT.md "Architecture"):

* :class:`Port` ``(name, net, layer, rect, role, dir, width_hint)``: the only handle a parent uses to connect to a
  cell (role ``rf | tank | dc | bias | ctrl | sub | tap``). A Port still unpacks as ``(layer, rect)``.
* :class:`Transform` ``(x, y, orient)``: placement of a child; generators build in the canonical orientation, the
  caller applies the transform.
* :class:`Cell`: shapes, insts, ports, ``keepouts`` (layer -> boxes nothing else may use), ``meta`` (parameter
  snapshot, estimated R/C), ``notes`` (generator internals for the legacy plugins).
* :meth:`Cell.via` / :meth:`Cell.stack`: via arrays counted from the viaDef in integer DBU (:func:`via_count`,
  rc-annot rule ``floor((side - 2 enc + space) / (cut + space))``); ``stack(..., net=)`` refuses to put metal on a
  layer where a shape of another net already overlaps it (the OUTP/OUTN stack short of the rc-annot lessons).
"""
import math
import re

from .pcells import snap, model as pcell_model
from . import layers as _layers

ORIENTS = ('R0', 'MX', 'MY', 'R180', 'R90', 'R270', 'MXR90', 'MYR90')
# Cadence orientations as 2x2 matrices (a, b, c, d): x' = a x + b y, y' = c x + d y
# (R90 = 90 degrees counter-clockwise; MXR90 / MYR90 = mirror about X / Y, then R90)
_MAT = {'R0': (1, 0, 0, 1), 'MX': (1, 0, 0, -1), 'MY': (-1, 0, 0, 1), 'R180': (-1, 0, 0, -1),
        'R90': (0, -1, 1, 0), 'R270': (0, 1, -1, 0), 'MXR90': (0, 1, 1, 0), 'MYR90': (0, -1, -1, 0)}
_ORIENT_OF = {v: k for k, v in _MAT.items()}


def xform_pt(x, y, ox, oy, orient):
    a, b, c, d = _MAT[orient]
    return (a * x + b * y + ox, c * x + d * y + oy)


def xform_box(box, ox, oy, orient):
    x1, y1 = xform_pt(box[0], box[1], ox, oy, orient)
    x2, y2 = xform_pt(box[2], box[3], ox, oy, orient)
    return (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))


def compose(o1, o2):
    """orientation of (child o2 inside a parent placed with o1)."""
    a1, b1, c1, d1 = _MAT[o1]
    a2, b2, c2, d2 = _MAT[o2]
    return _ORIENT_OF[(a1 * a2 + b1 * c2, a1 * b2 + b1 * d2, c1 * a2 + d1 * c2, c1 * b2 + d1 * d2)]


def union(boxes):
    boxes = [b for b in boxes if b]
    if not boxes:
        return None
    return (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))


def grow(box, d):
    return (box[0] - d, box[1] - d, box[2] + d, box[3] + d)


def center(box):
    return ((box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0)


def width(box):
    return box[2] - box[0]


def height(box):
    return box[3] - box[1]


DBU = 1000            # integer database units per um (1 nm) for via counting and GDS


def dbu(v):
    return int(round(v * DBU))


def overlaps(a, b):
    """True when boxes a and b share area or touch (touching metal of two nets is a short)."""
    return not (a[2] < b[0] or b[2] < a[0] or a[3] < b[1] or b[3] < a[1])


# ---------------------------------------------------------------------------- polygon predicates (integer DBU)
def _ipts(pts):
    return [(dbu(x), dbu(y)) for x, y in pts]


def _box_pts(b):
    return [(b[0], b[1]), (b[2], b[1]), (b[2], b[3]), (b[0], b[3])]


def _cross(o, a, b):
    return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])


def _on_seg(p, a, b):
    return min(a[0], b[0]) <= p[0] <= max(a[0], b[0]) and min(a[1], b[1]) <= p[1] <= max(a[1], b[1])


def _seg_touch(p1, p2, q1, q2):
    """Closed segments p1p2 and q1q2 share a point."""
    d1, d2 = _cross(q1, q2, p1), _cross(q1, q2, p2)
    d3, d4 = _cross(p1, p2, q1), _cross(p1, p2, q2)
    if ((d1 > 0 and d2 < 0) or (d1 < 0 and d2 > 0)) and ((d3 > 0 and d4 < 0) or (d3 < 0 and d4 > 0)):
        return True
    return ((d1 == 0 and _on_seg(p1, q1, q2)) or (d2 == 0 and _on_seg(p2, q1, q2)) or
            (d3 == 0 and _on_seg(q1, p1, p2)) or (d4 == 0 and _on_seg(q2, p1, p2)))


def _pt_in(p, poly):
    """Point inside or on the boundary of a simple polygon (integer coordinates)."""
    n = len(poly)
    inside = False
    for k in range(n):
        a, b = poly[k - 1], poly[k]
        if _cross(a, b, p) == 0 and _on_seg(p, a, b):
            return True
        if (a[1] > p[1]) != (b[1] > p[1]):
            x = a[0] + (p[1] - a[1]) * (b[0] - a[0]) / float(b[1] - a[1])
            if p[0] < x:
                inside = not inside
    return inside


def polys_touch(a, b):
    """True when polygons a and b (point lists, um) share area or touch (closed sets, exact on the 1 nm grid)."""
    A, B = _ipts(a), _ipts(b)
    if not A or not B:
        return False
    if (max(x for x, _ in A) < min(x for x, _ in B) or max(x for x, _ in B) < min(x for x, _ in A) or
            max(y for _, y in A) < min(y for _, y in B) or max(y for _, y in B) < min(y for _, y in A)):
        return False
    if _pt_in(A[0], B) or _pt_in(B[0], A):
        return True
    for k in range(len(A)):
        p1, p2 = A[k - 1], A[k]
        for j in range(len(B)):
            if _seg_touch(p1, p2, B[j - 1], B[j]):
                return True
    return False


def poly_touches_box(pts, box):
    """True when polygon pts and box share area or touch."""
    return polys_touch(pts, _box_pts(box))


def clip_to_box(pts, box):
    """Sutherland-Hodgman clip of polygon pts by box (closed): the part of pts inside box (may be degenerate)."""
    out = list(pts)
    for k, inside, cut in ((0, lambda p: p[0] >= box[0], lambda a, b: box[0]), (0, lambda p: p[0] <= box[2], lambda a, b: box[2]),
                           (1, lambda p: p[1] >= box[1], lambda a, b: box[1]), (1, lambda p: p[1] <= box[3], lambda a, b: box[3])):
        src, out = out, []
        for i in range(len(src)):
            a, b = src[i - 1], src[i]
            ia, ib = inside(a), inside(b)
            if ia != ib:
                v = cut(a, b)
                t = (v - a[k]) / float(b[k] - a[k])
                q = (v, a[1] + t * (b[1] - a[1])) if k == 0 else (a[0] + t * (b[0] - a[0]), v)
                out.append(q)
            if ib:
                out.append(b)
        if not out:
            return []
    return out


def poly_bbox(pts):
    return (min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts))


def shapes_touch(a, b):
    """a, b: ('box', box) or ('poly', pts)."""
    if a[0] == 'box' and b[0] == 'box':
        return overlaps(a[1], b[1])
    pa = a[1] if a[0] == 'poly' else _box_pts(a[1])
    pb = b[1] if b[0] == 'poly' else _box_pts(b[1])
    return polys_touch(pa, pb)


class Transform(object):
    """Placement of a child cell: translation (x, y) after the orientation (Cadence convention, see _MAT)."""
    __slots__ = ('x', 'y', 'orient')

    def __init__(self, x=0.0, y=0.0, orient='R0'):
        assert orient in ORIENTS, orient
        self.x, self.y, self.orient = x, y, orient

    def pt(self, x, y):
        return xform_pt(x, y, self.x, self.y, self.orient)

    def box(self, b):
        return xform_box(b, self.x, self.y, self.orient)

    def then(self, outer):
        """This transform followed by ``outer`` (child placed in a parent placed by outer)."""
        x, y = outer.pt(self.x, self.y)
        return Transform(x, y, compose(outer.orient, self.orient))

    def inverse(self):
        a, b, c, d = _MAT[self.orient]
        inv = _ORIENT_OF[(a, c, b, d)]          # orthogonal matrices: inverse = transpose
        ia, ib, ic, id_ = _MAT[inv]
        return Transform(-(ia * self.x + ib * self.y), -(ic * self.x + id_ * self.y), inv)

    def __repr__(self):
        return 'Transform(%g, %g, %s)' % (self.x, self.y, self.orient)


ROLES = ('rf', 'tank', 'dc', 'bias', 'ctrl', 'sub', 'tap')
DIRS = ('in', 'out', 'inout')
_TANK = {'OUTP', 'OUTN', 'UP', 'UN', 'N1', 'N2', 'P', 'N', 'L1', 'L2', 'P1', 'P2', 'S1', 'S2'}
_DC = {'VDD', 'VSS', 'S', 'SP', 'SN', 'TAIL', 'MID', 'CT', 'CTAP', 'PCT', 'SCT', 'T1', 'T2', 'TOP'}


def role_of(name, net=None):
    """Default Port role from the port / net name (rc-annot thresholds per role: tank R_access <= 0.5 ohm,
    dc end-to-end 1-2 ohm, ctrl / bias: no series-R limit)."""
    n = (net or name or '').upper()
    if n in _TANK:
        return 'tank'
    if n in _DC:
        return 'dc'
    if n == 'VSS_SUB' or n == 'B':
        return 'sub'
    if re.match(r'^(MAIN_|AUX_)?B\d+$', n) or n in ('SW', 'IN', 'OUT_CTRL'):
        return 'ctrl'
    if n in ('VDC', 'BIAS', 'OUT', 'VB'):
        return 'bias'
    return 'rf'


class Port(object):
    """Routing handle of a cell: ``Port(name, net, layer, rect, role, dir, width_hint)``.

    Unpacks as ``(layer, rect)`` (legacy ``cell.ports[name] = (layer, box)`` users keep working)."""
    __slots__ = ('name', 'net', 'layer', 'rect', 'role', 'dir', 'width_hint')

    def __init__(self, name, layer, rect, net=None, role=None, dir='inout', width_hint=None):
        self.name, self.layer, self.rect = name, layer, tuple(rect)
        self.net = net if net is not None else name
        self.role = role or role_of(name, self.net)
        if self.role not in ROLES:
            raise ValueError('port %s: role %r not in %s' % (name, self.role, ROLES))
        self.dir = dir
        self.width_hint = width_hint

    def __iter__(self):
        yield self.layer
        yield self.rect

    def __getitem__(self, k):
        return (self.layer, self.rect)[k]

    def __len__(self):
        return 2

    def __eq__(self, other):
        return tuple(self) == tuple(other)

    def __ne__(self, other):
        return not self == other

    __hash__ = None

    def moved(self, t, net=None):
        """This port seen through transform t (and renamed to the parent net)."""
        return Port(self.name, self.layer, t.box(self.rect), net if net is not None else self.net, self.role, self.dir,
                    self.width_hint)

    def as_dict(self):
        return {'name': self.name, 'net': self.net, 'layer': self.layer, 'rect': [round(v, 4) for v in self.rect],
                'role': self.role, 'dir': self.dir, 'width_hint': self.width_hint}

    def __repr__(self):
        return 'Port(%s %s %s %s %s)' % (self.name, self.net, self.layer, self.rect, self.role)


def via_count(v, w, h):
    """(nx, ny, spacing) of a viaDef array filling a w x h box (um), integer DBU arithmetic.

    v: rules['vias'][name]. Cut count per side floor((side - 2 enc + sp) / (cut + sp)); arrays of 2 x 2 or more use
    the array spacing when it is larger (VIAx.S.2 / CO.S.2: three neighbours within 0.14)."""
    enc, cut = dbu(max(v['enc_lower'], v['enc_upper'])), dbu(v['cut'])
    W, H = dbu(w), dbu(h)

    def count(span, sp):
        return (span - 2 * enc + sp) // (cut + sp) if span - 2 * enc + sp >= 0 else 0
    sp = v['space']
    nx, ny = count(W, dbu(sp)), count(H, dbu(sp))
    if nx >= 2 and ny >= 2 and v['array_space'] > sp:
        sp = v['array_space']
        nx, ny = count(W, dbu(sp)), count(H, dbu(sp))
    return nx, ny, sp


def hbar(x1, x2, y, w):
    return (min(x1, x2), y - w / 2.0, max(x1, x2), y + w / 2.0)


def vbar(x, y1, y2, w):
    return (x - w / 2.0, min(y1, y2), x + w / 2.0, max(y1, y2))


class PCell(object):
    """A PDK pcell master with parameters (CDF strings, or floats for a PDK whose pcells take SI floats); its geometry
    is the model the PDK's device role names (pcells.model on ``rules``' PDK)."""

    def __init__(self, lib, cell, params, rules=None):
        self.lib, self.cell, self.params = lib, cell, dict(params)
        self.geo = pcell_model(cell, params, rules)

    @property
    def name(self):
        return self.cell

    def bbox(self):
        return self.geo['bbox']


class Inst(object):
    def __init__(self, name, master, x, y, orient='R0'):
        assert orient in ORIENTS, orient
        self.name, self.master, self.x, self.y, self.orient = name, master, snap(x), snap(y), orient
        self.nets = {}          # master port -> parent net (optional: enables the net overlap check on its ports)

    @property
    def transform(self):
        return Transform(self.x, self.y, self.orient)

    def port(self, name):
        """The master's Port seen in the parent (net renamed through ``nets`` when known)."""
        p = self.master.ports[name]
        if not isinstance(p, Port):
            p = Port(name, p[0], p[1])
        return p.moved(self.transform, self.nets.get(name))

    def box(self, b):
        return xform_box(b, self.x, self.y, self.orient)

    def bbox(self):
        return self.box(self.master.bbox())

    def term(self, name):
        """(layer, box) of a terminal (pcell) or port (sub-cell) in parent coordinates."""
        if isinstance(self.master, PCell):
            layer, b = self.master.geo['terms'][name]
            return layer, self.box(b)
        layer, b = self.master.ports[name]
        return layer, self.box(b)

    def shapes(self, key):
        return [(l, self.box(b)) for l, b in self.master.geo['shapes'][key]]


class NetShort(ValueError):
    """A shape of one net placed over a shape of another net on the same layer."""


def _accessed(q, box, acc, eps=0.0005):
    """The part of black-box polygon q touched by box lies inside one of the access boxes ``acc``."""
    c = clip_to_box(q, box)
    if not c:
        return False
    cb = poly_bbox(c)
    return any(a[0] - eps <= cb[0] and a[1] - eps <= cb[1] and cb[2] <= a[2] + eps and cb[3] <= a[3] + eps for a in acc)


class Cell(object):
    def __init__(self, name, rules):
        self.name, self.rules = name, rules
        self.rects, self.polys, self.vias, self.insts, self.pins, self.labels = [], [], [], [], [], []
        self.ports = {}          # port name -> Port   (the only thing parents / routers read)
        self.keepouts = {}       # layer -> [box]: area this cell reserves (routers keep out)
        self.meta = {}           # parameter snapshot, estimated R / C, generator identity
        self.netshapes = {}      # layer -> [(box, net)]: rects / pins / stacks with a known net (NetShort registry)
        self.netpolys = {}       # layer -> [(pts, net)]: polygons with a known net
        self.forbid = {}         # layer -> [pts]: black-box conductor of unknown / internal net (Flux winding)
        self.access = {}         # layer -> [(box, net)]: where a shape of that net may touch the black-box conductor
        self.notes = {}
        self._bbox = None

    # ---------------------------------------------------------- primitives
    def rect(self, layer, box, purpose='drawing', net=None):
        layer = self.layer(layer)
        box = tuple(snap(v) for v in box)
        if box[2] - box[0] <= 0 or box[3] - box[1] <= 0:
            raise ValueError('empty rect %s %s in %s' % (layer, box, self.name))
        if net is not None:
            self.check_net(layer, box, net)
            self.netshapes.setdefault(layer, []).append((box, net))
        self.rects.append((layer, purpose, box))
        return box

    def check_net(self, layer, box, net, pts=None):
        """Raise NetShort when box (on layer; polygon ``pts`` when given, box = its bbox) overlaps a shape of another
        net: own tagged rects and polygons, own black-box conductor outside an access box of the net, and the ports
        of instances whose ``nets`` map is known. Shapes inside sub-cells: :meth:`check_shorts`."""
        me = ('poly', pts) if pts is not None else ('box', box)
        for b, n in self.netshapes.get(layer, ()):
            if n != net and overlaps(b, box) and (pts is None or poly_touches_box(pts, b)):
                raise NetShort('%s: %s %s of net %s overlaps %s of net %s' % (self.name, layer, box, net, b, n))
        for q, n in self.netpolys.get(layer, ()):
            if n != net and overlaps(poly_bbox(q), box) and shapes_touch(me, ('poly', q)):
                raise NetShort('%s: %s %s of net %s overlaps polygon %s of net %s' % (self.name, layer, box, net, poly_bbox(q), n))
        for q in self.forbid.get(layer, ()):
            if overlaps(poly_bbox(q), box) and shapes_touch(me, ('poly', q)) and \
                    not _accessed(q, box, [a for a, n in self.access.get(layer, ()) if n == net]):
                raise NetShort('%s: %s %s of net %s touches the black-box conductor %s outside an access box of the net'
                               % (self.name, layer, box, net, poly_bbox(q)))
        for i in self.insts:
            for pname, pnet in i.nets.items():
                p = i.master.ports.get(pname)
                if p is None or p[0] != layer or pnet == net:
                    continue
                pb = i.box(p[1])
                if overlaps(pb, box):
                    raise NetShort('%s: %s %s of net %s overlaps port %s.%s (net %s)' % (self.name, layer, box, net, i.name, pname, pnet))

    def keepout(self, layer, box):
        try:
            layer = self.layer(layer)
        except _layers.LayerRoleError:
            pass                # a marker-only keep-out (CTMDMY: no MIM of another flavour inside) is not a layer role
        self.keepouts.setdefault(layer, []).append(tuple(snap(v) for v in box))

    def poly(self, layer, pts, purpose='drawing', net=None):
        layer = self.layer(layer)
        pts = [(snap(x), snap(y)) for x, y in pts]
        if net is not None:
            self.check_net(layer, poly_bbox(pts), net, pts=pts)
            self.netpolys.setdefault(layer, []).append((pts, net))
        self.polys.append((layer, purpose, pts))
        return pts

    def blackbox(self, layer, pts):
        """Declare a black-box conductor (Flux winding: net unknown / internal): any tagged shape of the hierarchy
        that touches it is a NetShort unless the contact lies in an access box of its own net (:meth:`access_box`)."""
        layer = self.layer(layer)
        self.forbid.setdefault(layer, []).append([(snap(x), snap(y)) for x, y in pts])

    def access_box(self, layer, box, net):
        """Where a shape of ``net`` (this cell's port net) may touch the black-box conductor on ``layer``."""
        layer = self.layer(layer)
        self.access.setdefault(layer, []).append((tuple(snap(v) for v in box), net))

    def pin_access(self, layer, box, net):
        """Access window of a black-box pin: the pin bbox grown by its larger side (one lead width) on the pin layer
        and on every black-box layer (the landing via stack sits over the pin). A shape of ``net`` may touch the
        conductor there (the leg overlapping the lead joint, a stack landing on the tap); it may not run along the
        winding beyond it (that would bypass turns), and a shape of another net may not touch it anywhere."""
        m = max(box[2] - box[0], box[3] - box[1])
        layer = self.layer(layer)
        for l in sorted(set(self.forbid) | {layer}):
            self.access_box(l, grow(box, m), net)

    def tag_net(self, net, layers=None):
        """Register every untagged drawing rect / polygon on a conductor layer (rules metals) as ``net`` (cells whose
        metal is all one net: shield, ring)."""
        layers = set(self.layer(l) for l in layers) if layers else set(self.rules.get('metals', ()))
        tagged = {(l, b) for l, lst in self.netshapes.items() for b, _ in lst}
        for l, p, b in self.rects:
            if p == 'drawing' and l in layers and (l, b) not in tagged:
                self.check_net(l, b, net)
                self.netshapes.setdefault(l, []).append((b, net))
                tagged.add((l, b))
        ptag = {(l, tuple(q)) for l, lst in self.netpolys.items() for q, _ in lst}
        for l, p, q in self.polys:
            if p == 'drawing' and l in layers and (l, tuple(q)) not in ptag:
                self.check_net(l, poly_bbox(q), net, pts=q)
                self.netpolys.setdefault(l, []).append((q, net))

    def inst(self, name, master, x, y, orient='R0'):
        i = Inst(name, master, x, y, orient)
        if any(o.name == name for o in self.insts):
            raise ValueError('duplicate instance %s in %s' % (name, self.name))
        self.insts.append(i)
        return i

    def pcell(self, name, cell, params, x, y, orient='R0'):
        return self.inst(name, PCell(self.rules['technology_library'], cell, params, self.rules), x, y, orient)

    def layer(self, use):
        """Layer name (via: rules key) of a functional use / stack role / layer name in this cell's PDK
        (layers.layer). Every drawing method resolves its layer argument through it, so code passes roles."""
        return _layers.layer(self.rules, use)

    def via(self, vname, box):
        """Via array named by rules key (VIA1..VIA8, RV, CO_*) filling box (cut array centred).

        Returns the actual enclosure box. Raises when the box cannot hold one cut."""
        vname = self.layer(vname)
        v = self.rules['vias'][vname]
        nx, ny, sp = via_count(v, box[2] - box[0], box[3] - box[1])
        if nx < 1 or ny < 1:
            raise ValueError('%s does not fit %s in %s' % (vname, box, self.name))
        if v.get('min_cuts', 1) > nx * ny:
            raise ValueError('%s needs %d cuts in %s (%s)' % (vname, v['min_cuts'], self.name, box))
        cx, cy = center(box)
        self.vias.append((v['def'], snap(cx), snap(cy), ny, nx, sp))
        return box

    def stack(self, lo, hi, box, metals=True, net=None):
        """Metal rect on every layer lo..hi plus via arrays between them.

        net: the stack's net; every layer is checked first against shapes of other nets (NetShort), then recorded."""
        m = self.rules['metals']
        lo, hi = self.layer(lo), self.layer(hi)
        a, b = sorted((m.index(lo), m.index(hi)))
        if net is not None:
            bx = tuple(snap(v) for v in box)
            for k in range(a, b + 1):
                self.check_net(m[k], bx, net)
        if metals:
            for k in range(a, b + 1):
                self.rect(m[k], box, net=net)
        between = _layers.via_between(self.rules)
        for k in range(a, b):
            self.via(between[(m[k], m[k + 1])], box)
        return box

    def via_array(self, box, layers):
        """Via arrays filling box between consecutive metals of ``layers`` (e.g. ('M7', 'M9')), no metal drawn."""
        return self.stack(layers[0], layers[-1], box, metals=False)

    def pin(self, name, layer, box, port=True, label=True, net=None, role=None):
        """Pin = drawing rect + pin rect + term + label on (<layer> pin)."""
        layer = self.layer(layer)
        box = self.rect(layer, box, net=net)        # registered (NetShort) only with an explicit net
        self.pins.append((name, layer, box, label))
        if port and name not in self.ports:
            self.ports[name] = Port(name, layer, box, net, role)
        return box

    def port(self, name, layer, box, net=None, role=None, dir='inout', width_hint=None):
        """Routing handle for parents without a physical pin (e.g. a black-box port)."""
        layer = self.layer(layer)
        self.ports[name] = Port(name, layer, tuple(snap(v) for v in box), net, role, dir, width_hint)
        return self.ports[name]

    def set_role(self, name, role, net=None):
        p = self.ports[name]
        self.ports[name] = Port(p.name, p.layer, p.rect, net if net is not None else p.net, role, p.dir, p.width_hint)

    def merge(self, other, check=True):
        """Copy every shape, via, instance and pin of ``other`` (same coordinates) into this cell: a flat block
        (device group built by a generator) becomes part of its parent. Ports are not copied (the parent routes).

        check: also refuse (NetShort) a tagged shape of ``other`` over a shape of another net of this cell."""
        if check:
            for layer, lst in other.netshapes.items():
                for b, n in lst:
                    self.check_net(layer, b, n)
            for layer, lst in other.netpolys.items():
                for q, n in lst:
                    self.check_net(layer, poly_bbox(q), n, pts=q)
        for layer, purpose, b in other.rects:
            self.rects.append((layer, purpose, b))
        for layer, lst in other.netshapes.items():
            self.netshapes.setdefault(layer, []).extend(lst)
        for attr in ('netpolys', 'forbid', 'access'):
            for layer, lst in getattr(other, attr).items():
                getattr(self, attr).setdefault(layer, []).extend(lst)
        self.polys += other.polys
        self.vias += other.vias
        for i in other.insts:
            if check and any(o.name == i.name for o in self.insts):
                raise ValueError('duplicate instance %s in %s' % (i.name, self.name))
            self.insts.append(i)
        self.pins += other.pins
        for layer, lst in other.keepouts.items():
            self.keepouts.setdefault(layer, []).extend(lst)
        return self

    # ---------------------------------------------------------- queries
    def bbox(self):
        boxes = [r[2] for r in self.rects]
        boxes += [(min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts))
                  for _, _, pts in self.polys]
        boxes += [i.bbox() for i in self.insts]
        return union(boxes) or (0, 0, 0, 0)

    def children(self):
        out, seen = [], set()

        def walk(c):
            for i in c.insts:
                if isinstance(i.master, Cell) and i.master.name not in seen:
                    walk(i.master)
                    seen.add(i.master.name)
                    out.append(i.master)
        walk(self)
        return out

    def flat_nets(self):
        """The NetShort registry of the whole hierarchy in this cell's coordinates.

        Returns (shapes, forbid, access): shapes [(layer, kind, geom, bbox, net, where)] with kind 'box' | 'poly'
        (tagged rects / pins / stacks / polygons, plus the ports of instances whose ``nets`` map is known); forbid
        [(layer, pts, bbox, owner)] (black-box conductors); access {owner: {layer: [(box, net)]}}. Nets of a sub-cell
        are renamed through its instance's ``nets`` (master port net -> parent net, then up the hierarchy); nets that
        reach no port keep their name."""
        shapes, forbid, access = [], [], {}

        def walk(c, t, nmap, path):
            for layer, lst in c.netshapes.items():
                for b, n in lst:
                    bb = t.box(b)
                    shapes.append((layer, 'box', bb, bb, nmap(n), path or c.name))
            for layer, lst in c.netpolys.items():
                for q, n in lst:
                    qq = [t.pt(x, y) for x, y in q]
                    shapes.append((layer, 'poly', qq, poly_bbox(qq), nmap(n), path or c.name))
            for layer, lst in c.forbid.items():
                for q in lst:
                    qq = [t.pt(x, y) for x, y in q]
                    forbid.append((layer, qq, poly_bbox(qq), path or c.name))
            for layer, lst in c.access.items():
                for b, n in lst:
                    access.setdefault(path or c.name, {}).setdefault(layer, []).append((t.box(b), nmap(n)))
            for i in c.insts:
                if not isinstance(i.master, Cell):
                    continue
                m = i.master
                local = {}
                for pname, pnet in i.nets.items():
                    p = m.ports.get(pname)
                    if p is None:
                        continue
                    local[p.net if isinstance(p, Port) else pname] = nmap(pnet)
                    bb = t.box(i.box(p[1]))
                    shapes.append((p[0], 'box', bb, bb, nmap(pnet), '%s/%s.%s' % (path or c.name, i.name, pname)))

                def cmap(n, local=local):
                    return local.get(n, n)
                walk(m, i.transform.then(t), cmap, '%s/%s' % (path or c.name, i.name))
        walk(self, Transform(), lambda n: n, '')
        return shapes, forbid, access

    def check_shorts(self, limit=None, raise_=True):
        """Flatten the hierarchy (:meth:`flat_nets`) and report every pair of touching shapes of two nets on one layer,
        and every tagged shape touching a black-box conductor outside an access box of its net (sweep in x per layer).

        Returns {'shapes', 'blackbox', 'conflicts': [...]}; raises NetShort on the first ``limit`` conflicts
        (all when None) when ``raise_``."""
        shapes, forbid, access = self.flat_nets()
        by = {}
        for s_ in shapes:
            by.setdefault(s_[0], []).append(('s',) + s_)
        for f in forbid:
            by.setdefault(f[0], []).append(('f', f[0], 'poly', f[1], f[2], None, f[3]))
        out = []
        for layer in sorted(by):
            items = sorted(by[layer], key=lambda e: e[4][0])
            active = []
            for e in items:
                x1 = e[4][0]
                active = [a for a in active if a[4][2] >= x1]
                for a in active:
                    if a[0] == 'f' and e[0] == 'f':
                        continue
                    if a[0] == 's' and e[0] == 's' and a[5] == e[5]:
                        continue
                    if not overlaps(a[4], e[4]) or not shapes_touch((a[2], a[3]), (e[2], e[3])):
                        continue
                    if a[0] == 's' and e[0] == 's':
                        out.append({'layer': layer, 'a': (a[6], a[5], [round(v, 4) for v in a[4]]),
                                    'b': (e[6], e[5], [round(v, 4) for v in e[4]]), 'kind': 'nets'})
                        continue
                    f, sh = (a, e) if a[0] == 'f' else (e, a)
                    acc = [b for b, n in access.get(f[6], {}).get(layer, ()) if n == sh[5]]
                    if not _accessed(f[3], sh[4], acc):
                        out.append({'layer': layer, 'a': (sh[6], sh[5], [round(v, 4) for v in sh[4]]),
                                    'b': (f[6], '<black box>', [round(v, 4) for v in f[4]]), 'kind': 'blackbox'})
                active.append(e)
        res = {'shapes': len(shapes), 'blackbox': len(forbid), 'conflicts': out}
        if out and raise_:
            show = out if limit is None else out[:limit]
            raise NetShort('%s: %d net short(s):\n  %s' % (self.name, len(out), '\n  '.join(
                '%s %s: %s %s net %s  x  %s %s net %s' % (c['kind'], c['layer'], c['a'][0], c['a'][2], c['a'][1],
                                                          c['b'][0], c['b'][2], c['b'][1]) for c in show)))
        return res

    def flat_rects(self, layers=None, depth=99):
        """(layer, box) of drawn rectangles of this cell and sub-cells (not pcells) in this cell's coords."""
        if layers is not None:
            layers = {self.layer(l) for l in layers}
        out = [(l, b) for l, p, b in self.rects if p == 'drawing' and (layers is None or l in layers)]
        if depth > 0:
            for i in self.insts:
                if isinstance(i.master, Cell):
                    out += [(l, i.box(b)) for l, b in i.master.flat_rects(layers, depth - 1)]
        return out
