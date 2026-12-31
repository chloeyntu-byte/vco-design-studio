"""Magnetic-mode quality factor of the explicit (ideal L + R/K) magnetic network at a frequency.

Built-in nominal qualification rule: the largest standalone magnetic-mode Q at the actual
fundamental f0 must be in (0, 30]; the second harmonic is not restricted.
Method: Zmag = (inv(Rs + jw*Lmatrix) + diag(1/Rp))^-1 at f0, then
generalized eigenvalues of (Im Zmag, Re Zmag) over all magnetic port modes.
"""
from __future__ import annotations

from collections import defaultdict
import math


def _graphs(graph):
    return [graph] + list(graph.get('subcircuits', []))


def _winding(graph, positive, negative):
    """(signs {coil: +-1}, values {coil: H}, couplings) of the oriented ideal-inductor path positive -> negative,
    None when the path is absent or ambiguous (see :func:`winding_inductance`)."""
    from .schematic import _eval_param

    env = graph.get('parameters') or {}
    edges = defaultdict(list)
    inductances = {}
    couplings = []
    for inst in graph['instances']:
        name, role = inst['name'], inst['role']
        params = inst.get('parameters') or {}
        if role == 'mutual':
            couplings.append(params)
            continue
        if role != 'ind' and not (role == 'res' and inst.get('ideal')):
            continue
        a, b = (inst['nodes'][pin] for pin in ('p', 'n'))
        coil = name if role == 'ind' else None
        if coil is not None:
            inductances[coil] = params['l']
        edges[a].append((b, coil, 1))
        edges[b].append((a, coil, -1))

    paths = set()
    todo = [(positive, {positive}, frozenset())]
    while todo:
        net, visited, winding = todo.pop()
        if net == negative:
            paths.add(winding)
            continue
        for adjacent, coil, polarity in edges[net]:
            if adjacent not in visited:
                next_winding = winding | {(coil, polarity)} if coil is not None else winding
                todo.append((adjacent, visited | {adjacent}, next_winding))
    if not paths:
        return None
    full = max(paths, key=len)
    if not full or any(not path <= full for path in paths):
        return None
    signs = dict(full)
    try:
        values = {coil: float(_eval_param(inductances[coil], env)) for coil in sorted(signs)}
        if any(not math.isfinite(value) or value <= 0 for value in values.values()):
            return None
        ks = []
        for params in couplings:
            ks.append((params['ind1'], params['ind2'], float(_eval_param(params['coupling'], env))))
    except (TypeError, ValueError):
        return None
    return signs, values, ks


def winding_inductance(graph, positive, negative):
    """Open-circuit winding L in H, derived from its oriented ideal-inductor path.

    Series loss resistors join the winding path. Shunt loss paths traverse a
    subset of its inductors. Leave ambiguous magnetic networks unspecified.
    """
    w = _winding(graph, positive, negative)
    if w is None:
        return None
    signs, values, ks = w
    terms = list(values.values())
    for a, b, k in ks:
        if a in signs and b in signs:
            terms.append(2 * signs[a] * signs[b] * k * math.sqrt(values[a] * values[b]))
    value = math.fsum(terms)
    return value if math.isfinite(value) and value > 0 else None


def winding_coupling(graph, primary, secondary):
    """Coupling coefficient k = M / sqrt(L1 L2) of two windings, each given as its (positive, negative) nets; the sign
    follows the orientation (positive terminals dotted: Flux contract P1 / S1). None when a winding is ambiguous."""
    wp, ws = _winding(graph, *primary), _winding(graph, *secondary)
    l1, l2 = winding_inductance(graph, *primary), winding_inductance(graph, *secondary)
    if wp is None or ws is None or not l1 or not l2:
        return None
    (sp, vp, ks), (ss, vs, _) = wp, ws
    if set(sp) & set(ss):
        return None
    m = 0.0
    for a, b, k in ks:
        for x, y in ((a, b), (b, a)):
            if x in sp and y in ss:
                m += sp[x] * ss[y] * k * math.sqrt(vp[x] * vs[y])
    value = m / math.sqrt(l1 * l2)
    return value if math.isfinite(value) else None


def magnet_dots(graph, modules):
    """The dotted terminals of every magnet with two coupled windings, for layout and EM (``split.magnet_dots``).

    ``modules``: the module rows of ds.packaged.v1 (``ports``: terminal -> net). A transformer has the windings P1-P2 and
    S1-S2; a tapped inductor has its two halves P-CT and CT-N. A row states ``k`` > 0 with ``windings`` of ``dot``,
    ``end`` (terminals) and their nets: currents into the dotted terminals add their flux. A magnet with one winding, or
    one whose coupling is zero or cannot be read from the graph, has no row."""
    out = []
    for mod in modules:
        if mod.get('kind') != 'inductor':
            continue
        ports = mod['ports']
        pairs = next((p for p in ((('P1', 'P2'), ('S1', 'S2')), (('P', 'CT'), ('CT', 'N')))
                      if all(t in ports for w in p for t in w)), None)
        if pairs is None:
            continue
        k = winding_coupling(graph, *(tuple(ports[t] for t in w) for w in pairs))
        if not k:
            continue
        first, second = pairs if k > 0 else (pairs[0], pairs[1][::-1])
        if first[1] == second[1]:                       # P-CT and N-CT: the common terminal carries both dots
            first, second = first[::-1], second[::-1]
        out.append({'magnet': mod['name'], 'k': round(abs(k), 6),
                    'windings': [{'dot': a, 'end': b, 'dot_net': ports[a], 'end_net': ports[b]} for a, b in (first, second)]})
    return out


def magnetic_q(graph, frequency_hz):
    """Return (q_max, detail) for the top-level magnetic network of a generated graph."""
    import numpy as np
    g = graph
    inds = [i for i in g['instances'] if i['role'] == 'ind']
    if not inds:
        raise ValueError('No magnetic devices in the top-level graph')
    by = {i['name']: i for i in g['instances']}
    names = [x['name'] for x in inds]
    ls = np.array([float(i['parameters']['l']) for i in inds])
    M = np.diag(ls)
    rs, rp = [], []
    for n in names:
        if 'RS' + n not in by:
            raise ValueError('inductor %s has no series loss RS%s' % (n, n))
        rs.append(float(by['RS' + n]['parameters']['r']))
        rp.append(float(by['RP' + n]['parameters']['r']) if 'RP' + n in by else float('inf'))
    for i in g['instances']:
        if i['role'] == 'mutual':
            p = i['parameters']
            if p['ind1'] in names and p['ind2'] in names:
                a, b = names.index(p['ind1']), names.index(p['ind2'])
                M[a, b] = M[b, a] = float(p['coupling']) * math.sqrt(ls[a] * ls[b])
    if np.linalg.eigvalsh(M).min() <= 0:
        raise ValueError('nonphysical inductance matrix')
    w = 2 * math.pi * float(frequency_hz)
    Zs = np.diag(rs) + 1j * w * M
    Z = np.linalg.inv(np.linalg.inv(Zs) + np.diag(1 / np.array(rp)))
    vals, V = np.linalg.eigh(Z.real)
    if vals.min() <= 0:
        raise ValueError('non-positive magnetic loss matrix')
    inv = V @ np.diag(1 / np.sqrt(vals)) @ V.T
    qs = np.linalg.eigvalsh(inv @ Z.imag @ inv)
    q = float(max(abs(qs)))
    return q, {'frequency_hz': float(frequency_hz), 'windings': names, 'mode_q': [float(x) for x in qs],
               'method': 'generalized eig(Im Zmag, Re Zmag) of standalone magnetic ports at f0'}


def loss_scale_for_q(graph, frequency_hz, current_loss_scale, q_target):
    """Loss scaling that moves the max magnetic-mode Q at f0 to q_target (Q ~ 1/loss_scale)."""
    q, _ = magnetic_q(graph, frequency_hz)
    return float(current_loss_scale) * q / float(q_target), q


Q_BASE_LIMIT = 30.0


def q_limit(graph):
    """Rule (docs/RULES.md): the magnetic-mode Q at f0 -- which already contains the (1+|k|) enhancement of a
    coupled network -- must be <= 30. Returns (limit, k_max); k is reported for information."""
    ks = [abs(float(i['parameters'].get('coupling', 0))) for i in graph['instances'] if i['role'] == 'mutual']
    return Q_BASE_LIMIT, (max(ks) if ks else 0.0)


def core_type(graph):
    """'cmos' when the top-level core has both NMOS and PMOS (excluding the bias device MB), else 'single'.
    Differential peak swing limit: ~VDD for CMOS, ~2*VDD for single-type (NMOS or PMOS) cores."""
    roles = {i['role'] for i in graph['instances'] if i['role'] in ('nmos', 'pmos') and not i['name'].startswith('MB')}
    return 'cmos' if roles == {'nmos', 'pmos'} else 'single'


def check_q(graph, frequency_hz):
    q, detail = magnetic_q(graph, frequency_hz)
    limit, k = q_limit(graph)
    return {'q_at_f0': q, 'limit': limit, 'k_max': k, 'ok': 0 < q <= limit * (1 + 1e-9), 'mode_q': detail['mode_q']}
