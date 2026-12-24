"""Magnet metrics for the pre-simulation models (docs/PASSIVE.md "Electrical model"): L / Q / k / SRF of one magnet
from the electrical graph (the ideal target), from a Touchstone (EM) and from a quick-model result, on the same
differential definitions, so the Studio can show the deviation of a chosen geometry from the graph target.

Definitions (port roles of the magnet cell; a centre tap is left open):
  inductor     Zd = V(P) - V(N) for a current +1 into P and -1 out of N; L = Im Zd / w, Q = Im Zd / Re Zd
  transformer  Z11 / Z22 the same on P1-P2 / S1-S2 (other winding open), Z21 = V(S1) - V(S2) for the primary drive;
               L1 / L2 / Q1 / Q2 as above, k = Im Z21 / sqrt(Im Z11 Im Z22)
SRF: the first frequency where Im Zd (Im Z11) crosses zero on the sampled grid (None when it does not).
Pure numpy; no files are written.
"""
from __future__ import annotations

import math
import re
from pathlib import Path

import numpy as np

GMIN = 1e-9
WINDINGS = {'inductor': [('P', 'N')], 'transformer': [('P1', 'P2'), ('S1', 'S2')]}


# ------------------------------------------------------------------------------------------------ Touchstone
_UNITS = {'HZ': 1.0, 'KHZ': 1e3, 'MHZ': 1e6, 'GHZ': 1e9}


def read_touchstone(path, ports=None):
    """(freqs Hz, S [f, n, n], z0) of a Touchstone v1 file (``# <unit> S RI|MA|DB R <z0>``). ``ports``: expected
    port count (default from the ``.sNp`` suffix). Raises ValueError for anything malformed."""
    path = Path(path)
    m = re.search(r'\.s(\d+)p$', path.name, re.I)
    n = int(m.group(1)) if m else None
    if ports is not None:
        if n is not None and n != int(ports):
            raise ValueError('%s: suffix says %d ports, expected %d' % (path.name, n, ports))
        n = int(ports)
    if not n:
        raise ValueError('%s: no .sNp suffix and no port count' % path.name)
    text = path.read_text(errors='replace')
    unit, fmt, z0, header = 'GHZ', 'MA', 50.0, None
    values = []
    for raw in text.splitlines():
        line = raw.split('!', 1)[0].strip()
        if not line:
            continue
        if line.startswith('#'):
            if header is not None:
                raise ValueError('%s: more than one option line' % path.name)
            header = line[1:].upper().split()
            for i, tok in enumerate(header):
                if tok in _UNITS:
                    unit = tok
                elif tok in ('RI', 'MA', 'DB'):
                    fmt = tok
                elif tok == 'R' and i + 1 < len(header):
                    z0 = float(header[i + 1])
                elif tok not in ('S', 'R') and not re.fullmatch(r'[-+0-9.eE]+', tok):
                    raise ValueError('%s: only S parameters are read (option %s)' % (path.name, tok))
            continue
        if line.startswith('['):
            raise ValueError('%s: Touchstone v2 keywords are not read' % path.name)
        values.extend(float(x) for x in line.split())
    if header is None:
        raise ValueError('%s: no option line' % path.name)
    width = 1 + 2 * n * n
    if not values or len(values) % width:
        raise ValueError('%s: %d numbers is not a multiple of %d (1 + 2 x %d^2)' % (path.name, len(values), width, n))
    data = np.array(values, float).reshape(-1, width)
    if not np.isfinite(data).all():
        raise ValueError('%s: non-finite samples' % path.name)
    f = data[:, 0] * _UNITS[unit]
    if f[0] < 0 or np.any(np.diff(f) <= 0):
        raise ValueError('%s: frequencies not increasing' % path.name)
    a, b = data[:, 1::2], data[:, 2::2]
    if fmt == 'RI':
        s = a + 1j * b
    elif fmt == 'MA':
        s = a * np.exp(1j * np.radians(b))
    else:
        s = 10 ** (a / 20) * np.exp(1j * np.radians(b))
    s = s.reshape(-1, n, n)
    if n == 2:
        s = s.transpose(0, 2, 1)            # v1 two-port order S11 S21 S12 S22
    return f, s, z0


def write_touchstone(path, f, s, z0=50.0, comments=()):
    """Touchstone v1 ``# Hz S RI R z0`` (two-port column order as the standard requires)."""
    s = np.asarray(s, complex)
    n = s.shape[1]
    lines = ['! ' + c for c in comments] + ['# Hz S RI R %g' % z0]
    for fk, sk in zip(f, s):
        mat = sk.T if n == 2 else sk
        nums = ' '.join('%.12g %.12g' % (v.real, v.imag) for v in mat.reshape(-1))
        lines.append('%.12g %s' % (fk, nums))
    Path(path).write_text('\n'.join(lines) + '\n')


def _y_from_s(s, z0):
    eye = np.eye(s.shape[-1])
    # Y = (I - S)(I + S)^-1 / z0 = ((I + S)^-T (I - S)^T)^T / z0
    return np.array([(eye - sk) @ np.linalg.inv(eye + sk) / z0 for sk in s])


def passivity(s):
    """The vendored vco-shared ``touchstone.passivity`` of the samples: {'passive' (min eig(I - S^H S) >=
    -PASSIVITY_TOL at every sample), 'min_eig', 'max_singular' (arrays), 'worst_index', 'tolerance'}."""
    from .vendored import touchstone
    ts = touchstone()
    out = ts.passivity(s)
    out['tolerance'] = ts.PASSIVITY_TOL
    return out


# ------------------------------------------------------------------------------------------------ differential Z
def _diff_z(y, idx, cls):
    """Differential impedances from a nodal Y (ground = reference) by role index."""
    n = y.shape[0]
    yy = y + GMIN * np.eye(n)

    def drive(a, b):
        i = np.zeros(n, complex)
        i[idx[a]], i[idx[b]] = 1.0, -1.0
        return np.linalg.solve(yy, i)
    if cls == 'inductor':
        v = drive('P', 'N')
        return {'Zd': v[idx['P']] - v[idx['N']]}
    vp, vs = drive('P1', 'P2'), drive('S1', 'S2')
    return {'Z11': vp[idx['P1']] - vp[idx['P2']], 'Z21': vp[idx['S1']] - vp[idx['S2']],
            'Z22': vs[idx['S1']] - vs[idx['S2']]}


def _metrics(z, f, cls):
    w = 2 * math.pi * f
    if cls == 'inductor':
        zd = z['Zd']
        return {'L_h': zd.imag / w, 'Q': zd.imag / zd.real if zd.real else float('inf'), 'k': None}
    z11, z22, z21 = z['Z11'], z['Z22'], z['Z21']
    out = {'L1_h': z11.imag / w, 'L2_h': z22.imag / w, 'Q1': z11.imag / z11.real if z11.real else float('inf'),
           'Q2': z22.imag / z22.real if z22.real else float('inf')}
    prod = z11.imag * z22.imag
    out['k'] = z21.imag / math.sqrt(prod) if prod > 0 else None
    out['L_h'], out['Q'] = out['L1_h'], out['Q1']
    return out


def _srf(fs, im):
    for k in range(1, len(fs)):
        if im[k - 1] > 0 >= im[k]:
            f0, f1 = fs[k - 1], fs[k]
            return float(f0 + (f1 - f0) * im[k - 1] / (im[k - 1] - im[k]))
    return None


def _clean(d):
    out = {}
    for k, v in d.items():
        if isinstance(v, float) and not math.isfinite(v):
            v = None
        out[k] = v
    return out


# ------------------------------------------------------------------------------------------------ graph (ideal)
def _graph_y(instances, nets, f):
    """Nodal Y of R / C / L (+ mutual) instances over ``nets`` (other nets: Kron-reduced)."""
    names = sorted({str(n) for i in instances for k, n in i['nodes'].items()} | set(nets))
    pos = {n: j for j, n in enumerate(names)}
    size = len(names)
    w = 2 * math.pi * f
    y = np.zeros((size, size), complex)

    def stamp(a, b, val):
        ia, ib = pos[a], pos[b]
        y[ia, ia] += val
        y[ib, ib] += val
        y[ia, ib] -= val
        y[ib, ia] -= val
    inds = [i for i in instances if i['role'] == 'ind']
    for inst in instances:
        p, nodes = inst['parameters'], list(inst['nodes'].values())
        if inst['role'] == 'res' and float(p['r']) > 0:
            stamp(nodes[0], nodes[1], 1 / float(p['r']))
        elif inst['role'] == 'cap':
            stamp(nodes[0], nodes[1], 1j * w * float(p['c']))
    if inds:
        lmat = np.diag([float(i['parameters']['l']) for i in inds]).astype(float)
        index = {i['name']: j for j, i in enumerate(inds)}
        for inst in instances:
            if inst['role'] == 'mutual':
                a, b = index[inst['parameters']['ind1']], index[inst['parameters']['ind2']]
                m = float(inst['parameters']['coupling']) * math.sqrt(lmat[a, a] * lmat[b, b])
                lmat[a, b] = lmat[b, a] = m
        gam = np.linalg.inv(lmat) / (1j * w)
        inc = np.zeros((size, len(inds)))
        for j, inst in enumerate(inds):
            nodes = list(inst['nodes'].values())
            inc[pos[nodes[0]], j] += 1
            inc[pos[nodes[1]], j] -= 1
        y += inc @ gam @ inc.T
    keep = [pos[n] for n in nets]
    drop = [j for j in range(size) if j not in keep]
    y += GMIN * np.eye(size)
    if drop:
        ykk, ykd, ydk, ydd = (y[np.ix_(keep, keep)], y[np.ix_(keep, drop)], y[np.ix_(drop, keep)],
                              y[np.ix_(drop, drop)])
        return ykk - ykd @ np.linalg.solve(ydd, ydk)
    return y[np.ix_(keep, keep)]


def graph_metrics(graph, module, cls, freqs):
    """{f: metrics} of the ideal magnet (the graph members of the packaging module) at each frequency."""
    members = set(module['members'])
    insts = [i for i in graph['instances'] if i['name'] in members]
    ports = module.get('ports') or {}
    roles = [r for r in sum(([a, b] for a, b in WINDINGS[cls]), []) if r in ports]
    nets = list(dict.fromkeys(ports[r] for r in roles))
    idx = {r: nets.index(ports[r]) for r in roles}
    out = []
    for f in freqs:
        y = _graph_y(insts, nets, f)
        out.append(_clean(dict(_metrics(_diff_z(y, idx, cls), f, cls), f_hz=float(f))))
    return {'points': out, 'srf_hz': None, 'source': 'graph (ideal members %s)' % ', '.join(module['members'])}


def interp_s(f, s, fq):
    """S at ``fq`` by linear interpolation of the S parameters (real / imaginary) between the samples, as Spectre's
    nport ``interp=linear`` does (not of Z or Y: between sparse samples of a high-Q part they differ)."""
    re_ = np.array([[np.interp(fq, f, s[:, i, j].real) for j in range(s.shape[2])] for i in range(s.shape[1])])
    im_ = np.array([[np.interp(fq, f, s[:, i, j].imag) for j in range(s.shape[2])] for i in range(s.shape[1])])
    return re_ + 1j * im_


def nearest_samples(path, targets):
    """The Touchstone's own sample frequencies nearest to ``targets`` (no interpolation at all)."""
    f, _, _ = read_touchstone(path)
    return [float(f[int(np.argmin(np.abs(f - t)))]) for t in targets]


def snp_metrics(path, roles, cls, freqs):
    """{points, srf_hz} of a Touchstone whose ports are ``roles`` (file order), all referred to one reference. Between
    samples S is interpolated linearly (Spectre nport interp=linear)."""
    f, s, z0 = read_touchstone(path, len(roles))
    y = _y_from_s(s, z0)
    idx = {r: j for j, r in enumerate(roles)}
    zs = [_diff_z(yk, idx, cls) for yk in y]
    key = 'Zd' if cls == 'inductor' else 'Z11'
    im = np.array([z[key].imag for z in zs])
    srf = _srf(f, im)
    out = []
    for fq in freqs:
        if not (f[0] <= fq <= f[-1]):
            out.append({'f_hz': float(fq), 'outside': True})
            continue
        yq = _y_from_s(interp_s(f, s, fq)[None, :, :], z0)[0]
        out.append(_clean(dict(_metrics(_diff_z(yq, idx, cls), fq, cls), f_hz=float(fq))))
    return {'points': out, 'srf_hz': srf, 'f_range_hz': [float(f[0]), float(f[-1])], 'n_freq': int(len(f))}


def quick_metrics(result, freqs):
    """{points, srf_hz} from a quick-model result (curves at ``f_hz``; nearest point per requested frequency)."""
    fs = list(result.get('f_hz') or [])
    tr = result.get('transformer') or {}
    out = []
    for fq in freqs:
        if not fs:
            out.append({'f_hz': float(fq), 'outside': True})
            continue
        j = int(np.argmin([abs(math.log(x / fq)) for x in fs]))
        if result.get('class') == 'transformer':
            pt = {'L1_h': tr.get('L1_h', [None])[j], 'L2_h': tr.get('L2_h', [None])[j], 'Q1': tr.get('Q1', [None])[j],
                  'Q2': tr.get('Q2', [None])[j], 'k': tr.get('k', [None])[j]}
            pt['L_h'], pt['Q'] = pt['L1_h'], pt['Q1']
        else:
            pt = {'L_h': (result.get('L_h') or [None])[j], 'Q': (result.get('Q') or [None])[j], 'k': None}
        valid = result.get('valid')
        pt.update(f_hz=float(fs[j]), valid=bool(valid[j]) if isinstance(valid, list) and j < len(valid) else None)
        out.append(_clean(pt))
    return {'points': out, 'srf_hz': result.get('srf_hz')}


def deviation(model, target):
    """Relative deviation of L / Q (and absolute of k) of ``model`` from ``target`` per frequency point."""
    out = []
    for m, t in zip(model.get('points') or [], target.get('points') or []):
        row = {'f_hz': t.get('f_hz')}
        for key in ('L_h', 'Q', 'L1_h', 'L2_h', 'Q1', 'Q2'):
            a, b = m.get(key), t.get(key)
            if isinstance(a, (int, float)) and isinstance(b, (int, float)) and b:
                row['d' + key.split('_')[0]] = (a - b) / b
        if isinstance(m.get('k'), (int, float)) and isinstance(t.get('k'), (int, float)):
            row['dk'] = m['k'] - t['k']
        out.append(row)
    return out
