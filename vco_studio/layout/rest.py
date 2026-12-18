"""Series-R estimate of the kernel: ``R = sum Rsq * L / W + sum Rvia / Ncut`` (rc-annot section 6).

Sheet resistance and via resistance per cut come from ``rules['resistance']`` (data/layout_rules/demo_a.json, each
value with its source: measured by rcannot or an estimate to calibrate). Via cut counts use the same integer-DBU
viaDef rule as :meth:`geom.Cell.via`, so the estimate of a stack equals what the generator draws.

    rest.wire(rules, 'M8', 40.0, 5.0)                      # 0.16 ohm: 8 squares of M8
    rest.via_array(rules, 'VIA7', (0, 0, 5, 5))            # Rvia / Ncut of the array filling the box
    rest.stack(rules, 'M2', 'M8', (0, 0, 2, 2))            # every via level of a stack in series
    rest.path(rules, [('wire', 'M9', 100, 12), ('stack', 'M7', 'M9', box)])
"""
from .geom import via_count
from .layers import via_between


def sheet(rules, layer):
    return float(rules['resistance']['sheet_ohm_sq'][layer]['value'])


def via_cut(rules, vname):
    return float(rules['resistance']['via_ohm_cut'][vname]['value'])


def wire(rules, layer, length, width):
    """Rsq * L / W of a straight wire (um)."""
    if width <= 0:
        raise ValueError('wire width %g' % width)
    return sheet(rules, layer) * float(length) / float(width)


def rect(rules, layer, box, along='long'):
    """Wire R of a rectangle along its long side ('long'), 'x' or 'y'."""
    w, h = box[2] - box[0], box[3] - box[1]
    if along == 'x' or (along == 'long' and w >= h):
        return wire(rules, layer, w, h)
    return wire(rules, layer, h, w)


def cuts(rules, vname, box):
    v = rules['vias'][vname]
    nx, ny, _ = via_count(v, box[2] - box[0], box[3] - box[1])
    return nx * ny


def via_array(rules, vname, box=None, n=None):
    """Rvia / Ncut of a via array filling box (or of n cuts)."""
    n = cuts(rules, vname, box) if n is None else int(n)
    if n < 1:
        raise ValueError('%s: no cut fits %s' % (vname, box))
    return via_cut(rules, vname) / n


def stack(rules, lo, hi, box):
    """Vertical R of a stack lo..hi over box: the via levels in series (metal thickness neglected)."""
    m = rules['metals']
    a, b = sorted((m.index(lo), m.index(hi)))
    return sum(via_array(rules, via_between(rules)[(m[k], m[k + 1])], box) for k in range(a, b))


def path(rules, segments):
    """Sum of segments: ('wire', layer, L, W) | ('rect', layer, box[, along]) | ('via', vname, box_or_n) |
    ('stack', lo, hi, box). Returns (total, [(segment, R)])."""
    out = []
    for s in segments:
        k = s[0]
        if k == 'wire':
            r = wire(rules, s[1], s[2], s[3])
        elif k == 'rect':
            r = rect(rules, s[1], s[2], *(s[3:] or ()))
        elif k == 'via':
            r = via_array(rules, s[1], n=s[2]) if isinstance(s[2], int) else via_array(rules, s[1], s[2])
        elif k == 'stack':
            r = stack(rules, s[1], s[2], s[3])
        else:
            raise ValueError('unknown segment %r' % (s,))
        out.append((s, r))
    return sum(r for _, r in out), out
