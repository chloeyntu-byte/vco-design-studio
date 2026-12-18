"""Per-copy bottom-plate R of the switched-capacitor bank bits (api 1.20; 1.22 route / device split; layout validation, report only).

The bank report (no limit; acceptance is the post-layout simulation) measures, for every bit, every switch copy (MSW split into m pcells) and every side, the point-to-point
R from the capacitor's MINUS pin to that copy's own S / D pin, the other copies floating: merging the copies into one
terminal (rc-annot's per-device merge) hid the far copies of hz B3 (0.28 ohm merged, 2.54 ohm far, layout validation). Also
reported: the R between neighbouring copies' pins (S-S / D-D segments, sorted by x) and the bottom net's total C.

Input: any DSPF with the xcell device pins (``*|I (<inst>:<pin> <inst> <pin> ...  x y)``): the flat rcheck xRC, or an
rc-annot Active_TOP / module extraction of a split build. Pure numpy (dense node elimination, a bottom net has ~10^3
nodes). Listed, not judged (no limit in the rules yet)."""
import re

import numpy as np

NET_RE = re.compile(r'(?:^|/)X?(CT_[A-Z]+(?:_[A-Z]+)*)/X?IB(\d+)/BOT_([PN])$')
_PIN = re.compile(r'\*\|I \((\S+) (\S+) (\S+) (\S+) \S+ ([-\d.eE+]+) ([-\d.eE+]+)\)')


def read_nets(path, net_re=NET_RE):
    """{net: [lines]} of the DSPF nets whose name matches ``net_re`` (streamed; SPICE ``+`` and DSPF ``*+`` continuation lines joined)."""
    out, cur = {}, None
    with open(path, errors='replace') as fh:
        for line in fh:
            if line.startswith('*|NET '):
                name = line.split()[1]
                cur = name if net_re.search(name) else None
                if cur:
                    out[cur] = [line]
                continue
            if cur is not None:
                if line.startswith(('+', '*+')):
                    out[cur][-1] = out[cur][-1].rstrip('\n') + ' ' + line.split('+', 1)[1].lstrip()
                else:
                    out[cur].append(line)
    return out


def _parse(lines):
    edges, pins, cap = [], {}, None
    for line in lines:
        if line.startswith('*|NET '):
            t = line.split()
            try:
                cap = float(t[2])
            except (IndexError, ValueError):
                cap = None
            continue
        m = _PIN.match(line)
        if m:
            pins[m.group(1)] = (m.group(3), float(m.group(5)), float(m.group(6)), m.group(4))   # pin, x, y, type
            continue
        if line[:1] in 'rR':
            t = line.split()
            if len(t) >= 4:
                try:
                    edges.append((t[1], t[2], float(t[3])))
                except ValueError:
                    pass
    return edges, pins, cap


def _reduce(edges, keep):
    """Exact series / dangling reduction of a resistor graph: nodes not in ``keep`` with one neighbour are dropped, with
    two neighbours replaced by one resistor; parallel resistors merged. Shrinks a DSPF net ~10x before the dense solve."""
    from collections import defaultdict
    adj = defaultdict(dict)
    for a, b, r in edges:
        if a == b:
            continue
        r = max(r, 1e-6)
        if b in adj[a]:
            r = 1.0 / (1.0 / adj[a][b] + 1.0 / r)
        adj[a][b] = adj[b][a] = r
    todo = [n for n in adj if n not in keep and len(adj[n]) <= 2]
    while todo:
        n = todo.pop()
        if n not in adj or n in keep:
            continue
        nb = adj[n]
        if len(nb) == 1:
            (m, _), = nb.items()
            del adj[m][n]
            del adj[n]
            if m not in keep and len(adj[m]) <= 2:
                todo.append(m)
        elif len(nb) == 2:
            (a, ra), (b, rb) = nb.items()
            r = ra + rb
            del adj[a][n], adj[b][n], adj[n]
            if b in adj[a]:
                r = 1.0 / (1.0 / adj[a][b] + 1.0 / r)
            adj[a][b] = adj[b][a] = r
            for m in (a, b):
                if m not in keep and len(adj[m]) <= 2:
                    todo.append(m)
        elif not nb:
            del adj[n]
    return [(a, b, r) for a in adj for b, r in adj[a].items() if a < b]


def _impedance(edges, ground, ports):
    """Z (len(ports) x len(ports)) of ``ports`` with node ``ground`` at 0 V: one dense solve with every port as a
    right-hand side. R(ground, p) = Z[p, p], R(p, q) = Z[p, p] + Z[q, q] - 2 Z[p, q]."""
    edges = _reduce(edges, set(ports) | {ground})
    nodes = sorted({x for e in edges for x in e[:2]})
    ix = {n: i for i, n in enumerate(nodes)}
    if ground not in ix or any(p not in ix for p in ports):
        return None
    gi = ix[ground]
    keep = [k for k in range(len(nodes)) if k != gi]
    pos = {k: n for n, k in enumerate(keep)}
    rows, cols, vals = [], [], []
    for a, b, r in edges:
        c = 1.0 / max(r, 1e-6)
        i, j = ix[a], ix[b]
        for u, w, val in ((i, i, c), (j, j, c), (i, j, -c), (j, i, -c)):
            if u != gi and w != gi:
                rows.append(pos[u])
                cols.append(pos[w])
                vals.append(val)
    rhs = np.zeros((len(keep), len(ports)))
    for c, p in enumerate(ports):
        rhs[pos[ix[p]], c] = 1.0
    try:                                   # sparse LU when scipy is there (seconds), else dense numpy
        from scipy.sparse import csc_matrix
        from scipy.sparse.linalg import splu
        v = splu(csc_matrix((vals, (rows, cols)), shape=(len(keep), len(keep)))).solve(rhs)
    except ImportError:
        g = np.zeros((len(keep), len(keep)))
        np.add.at(g, (rows, cols), vals)
        v = np.linalg.solve(g, rhs)
    return np.array([[v[pos[ix[p]], c] for c in range(len(ports))] for p in ports])


def _clusters(pins, keys, gap=1.5):
    """Switch pins grouped by copy: sorted by x, a new copy where the x step exceeds ``gap`` um (an RF pcell has one
    pin per copy; a logic MOS extracted per finger has one pin per finger, the fingers of a copy 0.26 um apart)."""
    out = []
    for k in sorted(keys, key=lambda k: (pins[k][1], pins[k][2])):
        if out and pins[k][1] - pins[out[-1][-1]][1] <= gap:
            out[-1].append(k)
        else:
            out.append([k])
    return out


def _merged(edges, groups):
    """Edges with every node of each group renamed to one node ('#g<i>')."""
    ren = {n: '#g%d' % i for i, g in enumerate(groups) for n in g}
    return [(ren.get(a, a), ren.get(b, b), r) for a, b, r in edges]


def _contact_tops(edges, pins_of_copy):
    """Device ports of an extracted (non-xcell) MOS copy: from each device pin over its stub resistor to the diffusion
    contact node, then over every other resistor there (the contact column: CO cuts, the stubs of the neighbouring
    finger devices excluded) to the M1 node above the contacts. The resistors crossed are the device-internal part."""
    adj = {}
    for a, b, r in edges:
        adj.setdefault(a, []).append(b)
        adj.setdefault(b, []).append(a)
    allpins = set(pins_of_copy)
    stubs = {n for p in pins_of_copy for n in adj.get(p, ())}
    tops = set()
    for n in stubs:
        for m in adj.get(n, ()):
            if m not in allpins and m not in stubs:
                tops.add(m)
    return tops


def net_branches(lines, side=None):
    """One bottom net: the cap MINUS pin, the switch pins (S on a differential P side, D on N and on a single-ended
    bottom plate) grouped by copy. Per copy (its pins shorted, the other copies floating):
      R_total  cap MINUS -> the copy's device pins;
      R_route  cap MINUS -> the copy's device ports (api 1.22): an RF xcell pcell (binding_device: pins of type X) is ideal
               inside, its pins are the ports and R_device = 0; an extracted logic MOS (example_logic_mos: pins of type B,
               one per finger) has its ports at the M1 nodes on top of the diffusion contacts (``_contact_tops``);
      R_device the copy's pins -> its ports (pin stubs + contact columns), the cap floating.
    R_route + R_device is close to R_total but not equal (the shorted port set redistributes the current). The M1 of the
    fingers between the contacts and the wrapper's VIA1 stays in R_route (the DSPF carries no layer to cut it there);
    estimate in docs/LAYOUT.md "Per-copy bank report". Segments: neighbouring copies' pins (total) and ports (route)."""
    edges, pins, cap = _parse(lines)
    caps = sorted(k for k, v in pins.items() if v[0] == 'MINUS')
    sw = [k for k, v in pins.items() if v[0] in ('S', 'D', 's', 'd')]      # RF xcell pins upper, logic MOS lower case
    if not caps or not sw or not edges:
        return None
    groups = _clusters(pins, sw)
    cp = caps[0]
    ports = []
    for g in groups:
        logic = any(pins[k][3] != 'X' for k in g)
        tops = _contact_tops(edges, g) if logic else set()
        ports.append(sorted(tops) if tops else list(g))
    k = len(groups)
    logic = [ports[i] != list(groups[i]) for i in range(k)]

    def solve(merge_pins, merge_ports):
        ren = {}
        for i in range(k):
            if merge_pins:
                ren.update({n: '#p%d' % i for n in groups[i]})
            if merge_ports and logic[i]:
                ren.update({n: '#q%d' % i for n in ports[i]})
            if merge_ports and not logic[i]:
                ren.update({n: '#q%d' % i for n in groups[i]})
        names = sorted(set(ren.values()))
        z = _impedance([(ren.get(a, a), ren.get(b, b), r) for a, b, r in edges], cp, names)
        if z is None:
            return None
        ix = {n: j for j, n in enumerate(names)}
        return lambda a, b: z[ix[a], ix[b]]
    zt = solve(True, False)                    # pins only: R_total, segments total
    zr = solve(False, True)                    # ports only: R_route, segments route
    zb = solve(True, True) if any(logic) else None
    if zt is None or zr is None:
        return None
    two = lambda z, a, b: z(a, a) + z(b, b) - 2 * z(a, b)
    br = []
    for i, g in enumerate(groups):
        rd = two(zb, '#p%d' % i, '#q%d' % i) if logic[i] else 0.0
        br.append({'pin': g[0] if len(g) == 1 else '%s..%s (%d pins)' % (g[0], g[-1], len(g)),
                   'x_um': round(sum(pins[n][1] for n in g) / len(g), 3), 'device': 'logic' if logic[i] else 'xcell',
                   'R_route_ohm': _r(zr('#q%d' % i, '#q%d' % i)), 'R_device_ohm': _r(rd),
                   'R_total_ohm': _r(zt('#p%d' % i, '#p%d' % i)), 'R_ohm': _r(zt('#p%d' % i, '#p%d' % i))})
    seg = [_r(two(zt, '#p%d' % i, '#p%d' % (i + 1))) for i in range(k - 1)]
    seg_route = [_r(two(zr, '#q%d' % i, '#q%d' % (i + 1))) for i in range(k - 1)]
    rs = [b['R_route_ohm'] for b in br if b['R_route_ohm'] is not None]
    return {'cap_pin': cp, 'terminal': sorted({pins[n][0].upper() for n in sw}), 'branches': br,
            'segments_ohm': seg, 'segments_route_ohm': seg_route, 'R_max_ohm': max(rs) if rs else None,
            'R_route_max_ohm': max(rs) if rs else None,
            'C_fF': None if cap is None else round(cap * 1e15, 3)}


def _r(v):
    return None if v is None else round(v, 4)


def bank_branches(dspf, net_re=NET_RE):
    """Rows {net, bank, bit, side, cap_pin, terminal, branches[{pin, x_um, R_ohm}], segments_ohm, R_max_ohm, C_fF} of
    every bank bottom net in ``dspf``, sorted by bank, bit, side."""
    rows = []
    for net, lines in read_nets(dspf, net_re).items():
        m = net_re.search(net)
        r = net_branches(lines)
        if r is None:
            continue
        rows.append(dict(net=net, bank=m.group(1), bit=int(m.group(2)), side=m.group(3), **r))
    return sorted(rows, key=lambda r: (r['bank'], r['bit'], r['side']))


def table(rows):
    """Markdown table of bank_branches rows (api 1.22: R_route / R_device / R_total per copy; listed, no limit)."""
    f = lambda xs: ' / '.join('-' if x is None else '%.3f' % x for x in xs) or '-'
    out = ['| bank | bit | side | device | R_route (ohm, by x) | R_device | R_total | seg route | seg total | C (fF) |',
           '|---|---|---|---|---|---|---|---|---|---|']
    for r in rows:
        b = r['branches']
        out.append('| %s | B%d | %s | %s | %s | %s | %s | %s | %s | %s |' % (
            r['bank'], r['bit'], r['side'], b[0].get('device', '-') if b else '-', f([x['R_route_ohm'] for x in b]),
            f([x['R_device_ohm'] for x in b]), f([x['R_total_ohm'] for x in b]), f(r.get('segments_route_ohm') or []),
            f(r['segments_ohm']), r['C_fF']))
    return '\n'.join(out)
