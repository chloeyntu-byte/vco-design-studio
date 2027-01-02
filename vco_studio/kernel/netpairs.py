"""The differential net pairs of a design, from the symmetry of its circuit (``electrical.pairs`` of ``packaged.json``).

Two nets are a pair when exchanging the two outputs exchanges them: every net gets a colour from its surroundings
(colour refinement over the flattened graph), once with the outputs as they are and once with them exchanged; a net whose
colour of the first run is the colour of exactly one other net in the second run is its counterpart. Two nets nothing
but their place in the same kind of surroundings tells apart are a pair as well (a second winding whose only tie to the
first one is its field). Names decide nothing. Device values do not count, so a deliberate imbalance does not hide a pair.
Centre taps and control nets are not listed: neither is an end of a differential signal. A circuit whose two sides are an
NMOS and a PMOS is compared with the supply and the ground exchanged as well.

Nets inside the modules are listed under their full names (``CT_MAIN/IB0/BOT_P``). A cell between two ends (an array, a
cross-coupled pair) has its pairs in itself: the two plates a switch joins are driven in opposite directions, whatever the
two ends are. What is left, a single-ended array at each output for example, is paired across the cells. A winding is a model,
not a drawn part, and lists nothing.
"""
from __future__ import annotations

OUTPUTS = ('OUTP', 'OUTN')
# terminals that stand for the same end; bulk terminals say nothing about the signal
_SAME = {'d': 'channel', 's': 'channel', 'p': 'end', 'n': 'end'}
_SIDES = (('P', 'N'), ('DP', 'DN'), ('p', 'n'))


def devices(graph, cell=None):
    """``[(role, {net: [terminal kinds]})]`` of the flattened graph, or of one of its cells with the cell's own net names."""
    cells = {s['name']: s for s in graph.get('subcircuits') or []}
    out = []

    def walk(instances, net):
        for inst in instances:
            if inst['role'] == 'subckt':
                path = net(None) + inst['name'] + '/'
                nodes = {port: net(n) for port, n in inst['nodes'].items()}
                walk(cells[inst['master']]['instances'], lambda n, at=path, up=nodes: at if n is None else up.get(n, at + n))
                continue
            ends = {}
            for term, n in inst['nodes'].items():
                if term != 'b':
                    ends.setdefault(net(n), []).append(_SAME.get(term, 'end' if inst['role'] == 'nport' else term))
            out.append((inst['role'], {n: tuple(sorted(t)) for n, t in ends.items()}))
    walk(cells[cell]['instances'] if cell else graph['instances'], lambda n: '' if n is None else n)
    return out


def colours(devs, seeds, rounds=64):
    """{net: colour} after refinement; ``seeds``: nets with a colour of their own. Equal surroundings give equal colours,
    in this run and in any other run with the same seeds."""
    nets = {n for _, ends in devs for n in ends} | set(seeds)
    now = {n: 'net' for n in nets}
    now.update(('%s' % n, 'seed:' + s) for n, s in seeds.items())
    touching = {n: [] for n in nets}
    for k, (_, ends) in enumerate(devs):
        for n, term in ends.items():
            touching[n].append((k, term))
    size = len(set(now.values()))
    for _ in range(rounds):
        device = [_digest((role, sorted((term, now[n]) for n, term in ends.items()))) for role, ends in devs]
        now = {n: _digest((now[n], sorted((term, device[k]) for k, term in touching[n]))) for n in nets}
        if len(set(now.values())) == size:
            break
        size = len(set(now.values()))
    return now


def _digest(value):
    import hashlib
    return hashlib.sha256(repr(value).encode()).hexdigest()


def _counterparts(devs, seeds, swapped, nets, part=None):
    """{net: counterpart} among ``nets``; both runs take the same number of rounds (their graphs are the same). ``part``:
    {net: the part it belongs to}, which decides between parts that are all alike."""
    one, two = colours(devs, seeds), colours(devs, swapped)
    nets = [n for n in nets if n in one]
    of, out = {}, {}
    for n in nets:
        of.setdefault(two[n], []).append(n)
    for n in nets:
        alike = [m for m in of.get(one[n], ()) if m != n]
        if len(alike) > 1 and part:
            alike = [m for m in alike if part[m] == part[n]]
        if len(alike) == 1:
            out[n] = alike[0]
    return {a: b for a, b in out.items() if out.get(b) == a}


def _swap(seeds, a, b):
    return dict(seeds, **{a: seeds[b], b: seeds[a]})


def _first(graph, devs, a, b):
    """Which of two counterparts is ``p``: the one on the positive terminal of a part between them, else the one nearer to
    OUTP (rails do not count as a way), else the one the circuit names first."""
    for p, n in _SIDES:
        for inst in graph['instances']:
            ends = (inst['nodes'].get(p), inst['nodes'].get(n))
            if set(ends) == {a, b}:
                return ends[0]
    fixed = {p['name'] for p in graph.get('ports') or []} - set(OUTPUTS)
    seen, edge = {'OUTP'}, {'OUTP'}
    while edge:
        edge = {n for _, ends in devs if edge & set(ends) for n in ends} - seen - fixed
        if len(edge & {a, b}) == 1:
            return (edge & {a, b}).pop()
        if edge & {a, b}:
            break
        seen |= edge
    return next(n for inst in graph['instances'] for n in inst['nodes'].values() if n in (a, b))


def pairs(graph, rails):
    """``[{'p', 'n'}]``: the top-level nets with the outputs first, then the nets inside the modules. ``rails``: the supply
    nets and the ground."""
    taps = _taps(graph)
    top = [n for n in dict.fromkeys(n for i in graph['instances'] for n in i['nodes'].values())
           if n not in rails and n not in taps]
    if not set(OUTPUTS) <= set(top):
        return []
    fixed = {p['name']: p['name'] for p in graph.get('ports') or []}
    fixed.update(OUTP='OUTP', OUTN='OUTN')
    devs = devices(graph)
    live = _signal(devs, set(OUTPUTS) | {n for n in top if n not in fixed}, set(fixed) - set(OUTPUTS))
    inner = [n for n in dict.fromkeys(n for _, ends in devs for n in ends)
             if '/' in n and n in live and not n.startswith(_windings(graph))]
    other = _counterparts(devs, fixed, _swap(fixed, *OUTPUTS), top + inner)
    if other.get('OUTP') != 'OUTN':
        alike = dict(fixed, **{r: 'rail' for r in rails if r in fixed})
        either = [('mos' if role in ('nmos', 'pmos') else role, ends) for role, ends in devs]
        other = _counterparts(either, alike, _swap(alike, *OUTPUTS), top + inner)
    out, done = [{'p': 'OUTP', 'n': 'OUTN'}], set(OUTPUTS)
    for net in top:
        if net in other and net not in done:
            p = _first(graph, devs, net, other[net])
            out.append({'p': p, 'n': other[p]})
            done |= {net, other[net]}
    for p, n in inside(graph) + [(net, other[net]) for net in inner if net in other]:
        if not {p, n} & done and {p, n} <= live:
            out.append({'p': p, 'n': n})
            done |= {p, n}
    return out


def _taps(graph):
    """Nets on the centre tap of a magnet (terminals CT, PCT, SCT): the middle between two opposite ends is no end of a pair."""
    heads = _windings(graph)
    return {net for i in graph['instances'] if i['name'] + '/' in heads for term, net in i['nodes'].items() if term.endswith('CT')}


def _signal(devs, start, fixed):
    """The nets the oscillation reaches from ``start`` through channels and two-terminal parts: not a control net, which ends at
    gates."""
    out, edge = set(start), set(start)
    while edge:
        edge = {n for _, ends in devs if any('g' not in ends[x] or len(ends[x]) > 1 for x in edge & set(ends))
                for n in ends if ends[n] != ('g',)} - out - fixed
        out |= edge
    return out


def _windings(graph):
    kinds = {s['name']: s.get('kind') for s in graph.get('subcircuits') or []}
    return tuple(i['name'] + '/' for i in graph['instances'] if i['role'] == 'subckt' and kinds.get(i['master']) == 'inductor')


def inside(graph):
    """[(p, n)] of the nets inside the cells that sit between two ends, by the symmetry of the cell itself: exchanging its two
    terminals exchanges them."""
    cells, out, skip = {s['name']: s for s in graph.get('subcircuits') or []}, [], _windings(graph)

    def walk(instances, path):
        for inst in instances:
            if inst['role'] != 'subckt' or (path + inst['name'] + '/').startswith(skip or ('//',)):
                continue
            cell, here = cells[inst['master']], path + inst['name'] + '/'
            ports = [p['name'] for p in cell['ports']]
            ends = next(((p, n) for p, n in _SIDES if {p, n} <= set(ports)), None)
            if ends is None:
                walk(cell['instances'], here)
                continue
            devs, seeds = devices(graph, cell['name']), {p: p for p in ports}
            nets = [n for n in dict.fromkeys(n for _, e in devs for n in e) if n not in seeds]
            other = _counterparts(devs, seeds, _swap(seeds, *ends), nets)
            first, far = _distance(devs, ends[0], set(ports) - set(ends)), _distance(devs, ends[1], set(ports) - set(ends))
            done = set()
            for net in nets:
                if net in other and net not in done:
                    twin = other[net]
                    done |= {net, twin}
                    near = first.get(net, 0) <= first.get(twin, 0) and far.get(twin, 0) <= far.get(net, 0)
                    out.append((here + net, here + twin) if near else (here + twin, here + net))
    walk(graph['instances'], '')
    return out


def _distance(devs, start, fixed):
    """{net: number of devices between it and ``start``}, not through the nets ``fixed``."""
    out, edge = {start: 0}, {start}
    while edge:
        edge = {n for _, ends in devs if edge & set(ends) for n in ends} - set(out) - fixed
        step = max(out.values()) + 1
        out.update((n, step) for n in edge)
    return out


def contact_pairs(split, known, rails):
    """The pairs among the contact nets of the split view (``OUTP__GM`` / ``OUTN__GM``): the contact points the two nets of
    a known pair have in the same place."""
    known = [r for r in known if '/' not in r['p']]     # the circuit's own nets: the contacts are on them
    contacts = {c: row[0] for c, row in split['contacts'].items()}
    part = {c: str(row[1]).split('.')[0] if len(row) > 1 else None for c, row in split['contacts'].items()}
    graph = split['packaged']
    if not any(s['name'] == 'ACTIVE' for s in graph['subcircuits']):
        return []
    devs = devices(graph, 'ACTIVE')
    nets = {n for _, ends in devs for n in ends}
    for rounds in (False, True):
        seeds = {n: 'rail' if rounds and n in rails else n for n in nets if '/' not in n and n not in contacts}
        seeds.update((net, net) for net in contacts.values())
        swapped = dict(seeds)
        for k, pair in enumerate(known):
            seeds.update({pair['p']: 'p%d' % k, pair['n']: 'n%d' % k})
            swapped.update({pair['p']: 'n%d' % k, pair['n']: 'p%d' % k})
        alike = [('mos' if rounds and role in ('nmos', 'pmos') else role, ends) for role, ends in devs]
        alike += [('contact', {net: ('net',), c: ('point',)}) for c, net in contacts.items()]
        other = _counterparts(alike, seeds, swapped, list(contacts), part)
        out = [{'p': c, 'n': other[c]} for pair in known for c, net in contacts.items()
               if net == pair['p'] and contacts.get(other.get(c)) == pair['n']]
        if out:
            return out
    return []
