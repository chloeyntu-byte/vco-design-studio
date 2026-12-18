"""GDSII emitter of the kernel (no Cadence, no third-party package): plan preview and quick geometry diff.

    gds.write(top, 'plan.gds')               # top cell + every sub-cell; pcells as one cell per master/params
    gds.read('plan.gds')                     # {cell: {'boundaries': [(layer, dt, pts)], 'srefs': [...], 'texts': [...]}}
    gds.flat_boxes(gds.read(f), 'TOP')       # {(layer, datatype): sorted list of boxes} of rectangles (flattened)

Layers: metal numbers from ``rules['gds']`` (drawing = datatype 0, pin = datatype 10, labels on the pin-text
layers); via cuts on ``PREVIEW_CUTS`` (preview numbers, not the PDK stream map: the OA -> strmout GDS is the
authority for LVS / XOR against the baseline); RF pcells are drawn from their measured models (pcells.py: bbox on
layer 255 + the modelled shapes and terminals), so a preview shows where devices and terminals are.
Orientation mapping (Cadence -> GDS STRANS): MX = reflect, MY = reflect + 180, R90/R180/R270 = angle,
MXR90 = reflect + 90, MYR90 = reflect + 270.
"""
import struct

from .geom import Cell, DBU, PCell, ORIENTS, via_count
from . import layers as _layers

# preview numbers of a PDK whose roles file records no GDS number for these (demo_a; layers.gds_number first)
PREVIEW_CUTS = {}
OTHER = {}
BBOX_LAYER = 255
STRANS = {'R0': (False, 0), 'R90': (False, 90), 'R180': (False, 180), 'R270': (False, 270),
          'MX': (True, 0), 'MY': (True, 180), 'MXR90': (True, 90), 'MYR90': (True, 270)}


def _real8(x):
    if x == 0:
        return b'\x00' * 8
    neg = x < 0
    x = abs(x)
    e = 0
    while x >= 1:
        x /= 16.0
        e += 1
    while x < 1.0 / 16:
        x *= 16.0
        e -= 1
    m = int(round(x * (1 << 56)))
    if m >= (1 << 56):
        m >>= 4
        e += 1
    return bytes([(0x80 if neg else 0) | (e + 64)]) + m.to_bytes(7, 'big')


def _from_real8(b):
    neg = b[0] & 0x80
    e = (b[0] & 0x7F) - 64
    m = int.from_bytes(b[1:8], 'big')
    v = m / float(1 << 56) * (16.0 ** e)
    return -v if neg else v


def _rec(rt, dt, data=b''):
    return struct.pack('>HBB', 4 + len(data), rt, dt) + data


def _ints16(*v):
    return struct.pack('>%dh' % len(v), *v)


def _ints32(*v):
    return struct.pack('>%di' % len(v), *v)


def _str(s):
    b = s.encode('ascii')
    return b + (b'\x00' if len(b) % 2 else b'')


class _Writer(object):
    def __init__(self, rules, libname='VCOLAYOUT'):
        self.rules, self.libname = rules, libname
        self.out = []
        self.done = {}

    def layer(self, name):
        g = self.rules.get('gds', {})
        if name in g and isinstance(g[name], int):
            return g[name]
        n = _layers.gds_number(self.rules, name)
        return n if n is not None else OTHER.get(name, 254)

    def boundary(self, layer, dt, pts):
        pts = list(pts) + [pts[0]]
        xy = []
        for x, y in pts:
            xy += [int(round(x * DBU)), int(round(y * DBU))]
        self.out += [_rec(0x08, 0), _rec(0x0D, 2, _ints16(layer)), _rec(0x0E, 2, _ints16(dt)),
                     _rec(0x10, 3, _ints32(*xy)), _rec(0x11, 0)]

    def box(self, layer, dt, b):
        self.boundary(layer, dt, [(b[0], b[1]), (b[2], b[1]), (b[2], b[3]), (b[0], b[3])])

    def text(self, layer, x, y, s):
        self.out += [_rec(0x0C, 0), _rec(0x0D, 2, _ints16(layer)), _rec(0x16, 2, _ints16(0)),
                     _rec(0x10, 3, _ints32(int(round(x * DBU)), int(round(y * DBU)))), _rec(0x19, 6, _str(s)), _rec(0x11, 0)]

    def sref(self, name, x, y, orient):
        refl, ang = STRANS[orient]
        r = [_rec(0x0A, 0), _rec(0x12, 6, _str(name))]
        if refl or ang:
            r.append(_rec(0x1A, 1, struct.pack('>H', 0x8000 if refl else 0)))
            if ang:
                r.append(_rec(0x1C, 5, _real8(float(ang))))
        r += [_rec(0x10, 3, _ints32(int(round(x * DBU)), int(round(y * DBU)))), _rec(0x11, 0)]
        self.out += r

    def begin(self, name):
        ts = _ints16(2026, 1, 1, 0, 0, 0) * 2
        self.out += [_rec(0x05, 2, ts), _rec(0x06, 6, _str(name))]

    def end(self):
        self.out.append(_rec(0x07, 0))

    def pcell_name(self, m):
        key = (m.cell, tuple(sorted(m.params.items())))
        if key not in self.done:
            self.done[key] = '%s_P%d' % (m.cell, len(self.done))
            self.begin(self.done[key])
            self.box(BBOX_LAYER, 0, m.geo['bbox'])
            for shapes in m.geo['shapes'].values():
                for layer, b in shapes:
                    self.box(self.layer(layer), 0, b)
            for t, (layer, b) in sorted(m.geo['terms'].items()):
                self.box(self.layer(layer), 0, b)
                self.text(self.layer(layer), (b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0, t)
            self.end()
        return self.done[key]

    def cell(self, c):
        names = []
        for i in c.insts:
            if isinstance(i.master, PCell):
                names.append(self.pcell_name(i.master))
            else:
                names.append(i.master.name)
        self.begin(c.name)
        for layer, purpose, b in c.rects:
            self.box(self.layer(layer), 10 if purpose == 'pin' else 0, b)
        for layer, purpose, pts in c.polys:
            self.boundary(self.layer(layer), 0, pts)
        for vdef, x, y, rows, cols, sp in c.vias:
            vname, v = next(((k, v) for k, v in self.rules['vias'].items() if v['def'] == vdef), (None, None))
            if v is None:
                continue
            cut = v['cut']
            wx, wy = cols * cut + (cols - 1) * sp, rows * cut + (rows - 1) * sp
            x0, y0 = x - wx / 2.0, y - wy / 2.0
            ln = _layers.gds_number(self.rules, vname)
            ln = ln if ln is not None else PREVIEW_CUTS.get(vname, 254)
            for r in range(rows):
                for k in range(cols):
                    cx, cy = x0 + k * (cut + sp), y0 + r * (cut + sp)
                    self.box(ln, 0, (cx, cy, cx + cut, cy + cut))
        for i, n in zip(c.insts, names):
            self.sref(n, i.x, i.y, i.orient)
        g = self.rules.get('gds', {}).get('pin_text', {})
        for name, layer, b, label in c.pins:
            self.box(self.layer(layer), 10, b)
            if label:
                self.text(g.get(layer, self.layer(layer)), (b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0, name)
        self.end()

    def bytes(self, top):
        head = [_rec(0x00, 2, _ints16(600)), _rec(0x01, 2, _ints16(2026, 1, 1, 0, 0, 0) * 2), _rec(0x02, 6, _str(self.libname)),
                _rec(0x03, 5, _real8(1.0 / DBU) + _real8(1e-6 / DBU))]
        body_start = len(self.out)
        for c in top.children() + [top]:
            self.cell(c)
        return b''.join(head + self.out[body_start:] + [_rec(0x04, 0)])


def write(top, path, rules=None, libname='VCOLAYOUT'):
    """Write top (geom.Cell) and its hierarchy to a GDSII file; returns the path."""
    data = _Writer(rules or top.rules, libname).bytes(top)
    with open(str(path), 'wb') as f:
        f.write(data)
    return path


def read(path):
    """Minimal GDSII reader (the records this emitter writes): {cell: {'boundaries', 'srefs', 'texts'}}."""
    data = open(str(path), 'rb').read()
    cells, cur, el, pos = {}, None, None, 0
    while pos < len(data):
        n, rt, dt = struct.unpack('>HBB', data[pos:pos + 4])
        body = data[pos + 4:pos + n]
        pos += n
        if n == 0:
            break
        if rt == 0x06:
            cur = {'boundaries': [], 'srefs': [], 'texts': []}
            cells[body.rstrip(b'\x00').decode()] = cur
        elif rt in (0x08, 0x0A, 0x0C):
            el = {'kind': rt, 'refl': False, 'angle': 0.0}
        elif rt == 0x0D:
            el['layer'] = struct.unpack('>h', body)[0]
        elif rt in (0x0E, 0x16):
            el['dt'] = struct.unpack('>h', body)[0]
        elif rt == 0x12:
            el['name'] = body.rstrip(b'\x00').decode()
        elif rt == 0x19:
            el['string'] = body.rstrip(b'\x00').decode()
        elif rt == 0x1A:
            el['refl'] = bool(struct.unpack('>H', body)[0] & 0x8000)
        elif rt == 0x1C:
            el['angle'] = _from_real8(body)
        elif rt == 0x10:
            v = struct.unpack('>%di' % (len(body) // 4), body)
            el['xy'] = [(v[k] / float(DBU), v[k + 1] / float(DBU)) for k in range(0, len(v), 2)]
        elif rt == 0x11:
            if el['kind'] == 0x08:
                cur['boundaries'].append((el['layer'], el['dt'], el['xy'][:-1]))
            elif el['kind'] == 0x0A:
                o = next(k for k, v in STRANS.items() if v == (el['refl'], int(round(el['angle'])) % 360))
                cur['srefs'].append((el['name'], el['xy'][0], o))
            else:
                cur['texts'].append((el['layer'], el['xy'][0], el['string']))
            el = None
    return cells


def flat_boxes(cells, top):
    """{(layer, dt): sorted boxes} of every boundary of top, flattened through the srefs (boxes only: bbox of each
    boundary, which is exact for the rectangles this generator writes)."""
    from .geom import xform_box
    out = {}

    def walk(name, x, y, o):
        from .geom import compose, xform_pt
        c = cells[name]
        for layer, dt, pts in c['boundaries']:
            b = (min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts))
            b = xform_box(b, x, y, o)
            out.setdefault((layer, dt), []).append(tuple(round(v, 4) for v in b))
        for n, (sx, sy), so in c['srefs']:
            px, py = xform_pt(sx, sy, x, y, o)
            walk(n, px, py, compose(o, so))
    walk(top, 0.0, 0.0, 'R0')
    return {k: sorted(v) for k, v in out.items()}


def diff(a, b, top_a, top_b=None):
    """{(layer, dt): (only_in_a, only_in_b)} between two GDS files written by this emitter (box multisets)."""
    from collections import Counter
    fa, fb = flat_boxes(read(a), top_a), flat_boxes(read(b), top_b or top_a)
    out = {}
    for k in set(fa) | set(fb):
        ca, cb = Counter(fa.get(k, [])), Counter(fb.get(k, []))
        if ca != cb:
            out[k] = (sum((ca - cb).values()), sum((cb - ca).values()))
    return out


assert set(STRANS) == set(ORIENTS)
_ = (Cell, via_count)
