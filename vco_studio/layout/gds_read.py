"""Tolerant GDSII reader for checks on Cadence stream-outs (any record type; unknown ones skipped).

read_cells(path) -> {cell: {'boxes': {(layer, datatype): [bbox]}, 'texts': [{layer, xy, string}],
                            'srefs': [{name, xy, angle, refl}]}}
Boundaries and paths are reduced to their bounding boxes (exact for the rectangles the layout generator writes).
AREF entries are expanded into srefs.
"""
import struct


def _real8(b):
    sign = -1 if b[0] & 0x80 else 1
    exp = (b[0] & 0x7F) - 64
    mant = int.from_bytes(b[1:8], 'big') / float(1 << 56)
    return sign * mant * (16.0 ** exp)


def read_cells(path):
    with open(str(path), 'rb') as f:
        data = f.read()
    pos, cells, cur, el, dbu = 0, {}, None, None, 1e-3
    while pos + 4 <= len(data):
        n, rt, dt = struct.unpack('>HBB', data[pos:pos + 4])
        if n < 4:
            break
        body = data[pos + 4:pos + n]
        pos += n
        if rt == 0x03:                                  # UNITS: user units per db unit, metres per db unit
            uu, mdb = _real8(body[:8]), _real8(body[8:16])
            dbu = mdb / 1e-6                            # um per db unit
        elif rt == 0x06:
            cur = {'boxes': {}, 'texts': [], 'srefs': []}
            cells[body.rstrip(b'\x00').decode(errors='replace')] = cur
        elif rt in (0x08, 0x09, 0x0A, 0x0B, 0x0C, 0x2D, 0x2E):     # BOUNDARY PATH SREF AREF TEXT BOX NODE
            el = {'kind': rt, 'layer': None, 'dt': 0, 'refl': False, 'angle': 0.0}
        elif el is None:
            continue
        elif rt == 0x0D:
            el['layer'] = struct.unpack('>h', body[:2])[0]
        elif rt in (0x0E, 0x16, 0x2E):
            el['dt'] = struct.unpack('>h', body[:2])[0]
        elif rt == 0x12:
            el['name'] = body.rstrip(b'\x00').decode(errors='replace')
        elif rt == 0x19:
            el['string'] = body.rstrip(b'\x00').decode(errors='replace')
        elif rt == 0x1A:
            el['refl'] = bool(struct.unpack('>H', body[:2])[0] & 0x8000)
        elif rt == 0x1C:
            el['angle'] = _real8(body[:8])
        elif rt == 0x13:
            el['colrow'] = struct.unpack('>hh', body[:4])
        elif rt == 0x0F:
            el['width'] = abs(struct.unpack('>i', body[:4])[0]) * dbu
        elif rt == 0x10:
            v = struct.unpack('>%di' % (len(body) // 4), body)
            el['xy'] = [(v[k] * dbu, v[k + 1] * dbu) for k in range(0, len(v), 2)]
        elif rt == 0x11:
            k = el['kind']
            if cur is not None and 'xy' in el:
                if k in (0x08, 0x2D, 0x09):
                    xs = [p[0] for p in el['xy']]
                    ys = [p[1] for p in el['xy']]
                    w = el.get('width', 0) / 2.0 if k == 0x09 else 0.0
                    b = (round(min(xs) - w, 4), round(min(ys) - w, 4), round(max(xs) + w, 4), round(max(ys) + w, 4))
                    cur['boxes'].setdefault((el['layer'], el['dt']), []).append(b)
                    cur['boxes'].setdefault((el['layer'], None), []).append(b)
                elif k == 0x0A:
                    cur['srefs'].append({'name': el.get('name'), 'xy': el['xy'][0], 'angle': el['angle'], 'refl': el['refl']})
                elif k == 0x0B:
                    cols, rows = el.get('colrow', (1, 1))
                    (x0, y0), (xc, yc), (xr, yr) = el['xy'][:3]
                    for c in range(cols):
                        for r in range(rows):
                            x = x0 + (xc - x0) * c / cols + (xr - x0) * r / rows
                            y = y0 + (yc - y0) * c / cols + (yr - y0) * r / rows
                            cur['srefs'].append({'name': el.get('name'), 'xy': (x, y), 'angle': el['angle'], 'refl': el['refl']})
                elif k == 0x0C:
                    cur['texts'].append({'layer': el['layer'], 'xy': el['xy'][0], 'string': el.get('string', '')})
            el = None
    return cells
