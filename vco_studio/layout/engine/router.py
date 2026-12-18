"""Intent router of the template v2 (L3): per net, links between terminals, four strategies tried in order.

    (a) strap    terminals aligned in x (or y): one straight strap through them (legs, drops onto the ring,
                 branches onto a trunk); several layers stacked (plates between them), split into columns
                 <= the layer's maximum width; a landing stack onto a terminal on another layer
    (b) stack    terminals overlapping in the plane on different layers: via stack over the overlap
    (c) channel  A* on the channel grid between the blocks (lines through the terminal and obstacle edges,
                 spacing + half width away from every obstacle): L / Z routes, horizontal and vertical layer
                 (``hv``), bend penalty, waypoints
    (d) trunk    a trunk wire (``trunks`` of the net: bar / rail between two points) plus one branch per terminal
                 (each branch by (a) / (b) / (c))

``style: auto`` (default) tries (b), (a), (d) (more than one target and a trunk given), (c) in this order; an explicit
style pins one. After a link is laid out (not drawn yet) its series R is estimated with ``rest`` (``sum Rsq L / W +
sum Rvia / Ncut``); above ``max_r`` (link or net) the router widens the wire (x1.5 steps up to the layer maximum),
then moves it to the next layer of ``layers``, then reports the violation. Every shape is drawn with its net
(``Cell.rect(net=)``: NetShort on an overlap with another net's shape or instance port).

Each net has the registry paths ``route.<NET>.width`` / ``route.<NET>.layer`` / ``route.<NET>.waypoints``
(``--set route.VDD.width=6``): width and layer of every link of the net, waypoints of its channel routes (a pinned
route). Paired nets (``mirror``) are the mirror image of their partner (``symmetry.axis``); their R difference is
checked against ``symmetry.max_dr`` (0.05 ohm, rc-annot section 5).
"""
import heapq
import math

from .. import params, rest
from ..geom import NetShort, union, via_count
from .. import layers as _layers
from ..layers import via_between
from ..pcells import GRID, snap
from .expr import Box, ExprError, lookup, value

params.module('route', params.V2_DOCS['route'])
_D = params.declare
_D('route.*.width', 'auto', lo=0.1, hi=12.0, cat=('R', 'C'), auto='template connect.<net> width (class default)',
   doc='width of every link of the net (overrides the template; auto = template value)')
_D('route.*.layer', 'auto', kind='str', cat=('R', 'C'), auto='template connect.<net> layer(s)',
   doc='layer of every link of the net (one metal: M1..M9 / AP); auto = template layers')
_D('route.*.waypoints', [], kind='points', cat=('R', 'C'),
   doc='channel route through these points [[x, y], ...] (null = any): pins the route of the net (escape hatch)')
_D('route.*.max_r', 'auto', lo=0.001, hi=1000.0, unit='ohm', cat=('R',), auto='template connect.<net> max_r / class default',
   doc='series-R limit of the net: the router widens / changes layer above it, then reports')
_D('route.*.bend_cost', 5.0, lo=0.0, hi=1000.0, cat=('R',), doc='A* cost of one bend (um equivalent)')
_D('route.*.landing_inset', 0.5, lo=0.0, hi=5.0, cat=('DRC',), doc='landing stack inside the target (ring side) edge')
_D('assembly.pair_max_dr', 0.05, lo=0.0, hi=1.0, unit='ohm', cat=('R',), doc='paired nets: largest R difference of mirrored routes')
CLASS_MAX_R = {'tank': 0.5, 'rf': 0.5, 'dc': 2.0, 'power': 2.0, 'ground': 2.0, 'ctrl': None, 'bias': None}


class RouteError(ValueError):
    def __init__(self, entry, text, values=None):
        self.entry, self.values = entry, values
        ValueError.__init__(self, 'route %s: %s' % (entry, text))


class Term(object):
    __slots__ = ('layer', 'box', 'owner', 'into', 'name', 'layers')

    def __init__(self, layer, box, owner=None, into=None, name='', layers=None):
        self.layer, self.box, self.owner, self.into, self.name = layer, Box(box), owner, into, name
        self.layers = layers or [layer]


class Route(object):
    """A laid-out link (not drawn yet): rects, via stacks, R estimate, report."""

    def __init__(self, strategy, name):
        self.strategy, self.name = strategy, name
        self.rects = []         # (layer, box)
        self.stacks = []        # (lo, hi, box)
        self.r = 0.0
        self.info = {}
        self.wire = None        # (layer, box): the main wire (referenced as route.<net>.<link>)
        self.ends = []          # (layer, box) of the terminals the link joins

    def mirrored(self, axis):
        def m(b):
            return (-b[2], b[1], -b[0], b[3]) if axis == 'x=0' else (b[0], -b[3], b[2], -b[1])
        r = Route(self.strategy, self.name)
        r.rects = [(l, m(b)) for l, b in self.rects]
        r.stacks = [(lo, hi, m(b)) for lo, hi, b in self.stacks]
        r.r, r.info = self.r, dict(self.info, mirrored=True)
        r.wire = (self.wire[0], m(self.wire[1])) if self.wire else None
        r.ends = [(l, tuple(b), m(b)) for l, b in self.ends]     # (layer, source box, mirrored box)
        return r


def _grid_member(b, xs, ys, g):
    """Box whose candidate lines are a terminal's A* start / goal nodes (api 1.5.1). The candidate lines are snapped
    to the grid ``g``; an axis of ``b`` that holds none of them (a point waypoint ``(x1 + x2) / 2`` 2.5 nm off the
    5 nm grid, a sliver between two lines) answers to the grid line nearest its centre, which is always a candidate.
    Every other axis is kept as it is, so a terminal that already had nodes keeps exactly the same ones."""
    def axis(lo, hi, cands):
        if any(lo - 1e-9 <= c <= hi + 1e-9 for c in cands):
            return lo, hi
        m = snap((lo + hi) / 2.0, g)
        return m, m
    x1, x2 = axis(b[0], b[2], xs)
    y1, y2 = axis(b[1], b[3], ys)
    return (x1, y1, x2, y2)


def _overlap(a, b):
    return min(a[2], b[2]) - max(a[0], b[0]), min(a[3], b[3]) - max(a[1], b[1])


def _ix(a, b):
    return (max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3]))


class Router(object):
    def __init__(self, eng, cell):
        self.eng, self.cell, self.rules = eng, cell, eng.rules
        self.metals = self.rules['metals']
        self.wires = {}             # net -> link -> {'box', 'layer'}
        self.routes = {}            # net -> [Route]
        self.landings = []          # (top layer, box) of landing stacks drawn (ring etc.)
        self.touched = []           # (layer, box) of every drawn shape (black-box stub check)
        self.report = eng.report['route']
        self.violations = []
        self.r_violations = []      # structured R overruns: {'kind', 'net', 'link', 'r_ohm', 'max_r_ohm', 'strategy'}
        self.legs = {}
        self.stackboxes = []        # (lo, hi, box) of every via stack drawn (plates keep clear of them)

    # ------------------------------------------------------------------ namespace
    def view(self):
        return {net: {k: dict(v) for k, v in links.items()} for net, links in self.wires.items()}

    def landings_on(self, box):
        return [b for l, b in self.landings if _overlap(b, box)[0] > 0 and _overlap(b, box)[1] > 0]

    # ------------------------------------------------------------------ values
    def _v(self, v, net=None, default=None):
        if v is None:
            return default
        try:
            return value(v, self.eng.names())
        except ExprError as e:
            raise RouteError(net or '?', str(e))

    def _grid(self):
        return float(self.rules.get('grid') or GRID)

    def _maxw(self, layer):
        m = self.rules.get('metal', {}).get(layer, {})
        return float(m.get('max_width', 12.0) or 12.0)

    def _space(self, layer, width=None):
        """Minimum space on ``layer``; with ``width`` (a wire of that width) also the wide-metal space: the layer's own
        table (rules.metal.<layer>.wide_space) or, for metal1 .. top-1, the default envelope (rules.metal.wide_space:
        width threshold -> space; demo_a M1-M8, M*.S.2 envelope)."""
        m = self.rules.get('metal', {}).get(layer, {})
        sp = float(m.get('min_space', 0.5) or 0.5)
        if width is not None and (m.get('wide_space') or layer in _layers.below_top(self.rules)):
            for thr, v in m.get('wide_space') or self.rules.get('metal', {}).get('wide_space') or ():
                if width >= thr - 1e-9:
                    sp = max(sp, float(v))
        return sp

    # ------------------------------------------------------------------ terminals
    def term(self, t, net, where):
        spec = t if isinstance(t, dict) else {'ref': t}
        ref = spec['ref']
        names = self.eng.names()
        layer = _layers.layer(self.rules, spec['layer']) if spec.get('layer') else None
        owner = None
        layers = None
        try:
            if ref == 'box':
                box = Box([value(v, names) for v in spec['box']])
            elif isinstance(ref, list):
                box = Box([value(v, names) for v in ref])
            elif ref.startswith('='):
                box = Box(value(ref, names))
            else:
                parts = ref.split('.')
                if parts[0] in self.eng.placed and len(parts) >= 3 and parts[1] == 'port':
                    owner = parts[0]
                    v = names[parts[0]]
                    box = v['port'][parts[2]]
                    layer = layer or v['layer'][parts[2]]
                elif parts[0] == 'ring':
                    box = Box(lookup(ref, names))
                    layer = layer or _layers.layer(self.rules, 'coil_ring')
                elif parts[0] in self.wires and len(parts) == 2:
                    w = self.wires[parts[0]][parts[1]]
                    box, layer, layers = w['box'], layer or w['layer'], w.get('layers')
                elif parts[0] in self.eng.placed and len(parts) == 1:
                    owner = parts[0]
                    box = names[parts[0]]['frame']
                else:
                    box = Box(lookup(ref, names))
        except (ExprError, KeyError) as e:
            raise RouteError('%s.%s' % (net, where), 'terminal %r: %s' % (ref, e))
        if spec.get('span') == 'frame' and owner:
            fr = names[owner]['frame']
            box = Box((fr.x1, box.y1, fr.x2, box.y2)) if spec.get('axis', 'x') == 'x' else Box((box.x1, fr.y1, box.x2, fr.y2))
        if spec.get('span_to') is not None:
            a, b = [self._v(v, net) for v in spec['span_to']]
            box = Box((a, box.y1, b, box.y2)) if spec.get('axis', 'x') == 'x' else Box((box.x1, a, box.x2, b))
        if spec.get('edge') and owner:
            fr = names[owner]['frame']
            h = box.h
            if spec['edge'] == 'top':
                box = Box((box.x1, fr.y2 - h, box.x2, fr.y2))
            elif spec['edge'] == 'bottom':
                box = Box((box.x1, fr.y1, box.x2, fr.y1 + h))
        if spec.get('grow'):
            g = self._v(spec['grow'], net)
            box = Box((box.x1 - g, box.y1 - g, box.x2 + g, box.y2 + g))
        if spec.get('box') is not None:
            box = Box([self._v(v, net) for v in spec['box']])
        if layer is None:
            raise RouteError('%s.%s' % (net, where), 'terminal %r has no layer (give "layer")' % ref)
        if spec.get('draw'):
            self.cell.rect(layer, tuple(snap(v) for v in box), net=net)
            self.touched.append((layer, tuple(box)))
        into = spec.get('into')
        return Term(layer, box, owner, self._v(into, net) if into not in (None, 'all') else None, ref if isinstance(ref, str) else 'box',
                    layers)

    # ------------------------------------------------------------------ per net
    def net_layers(self, net, spec, link):
        """Route layers of a link (template layer names, stack roles or functional uses: resolved in the build's PDK)."""
        L = lambda ls: [_layers.layer(self.rules, x) for x in ls]
        lay = params.get('route.*.layer', net)
        if lay not in (None, 'auto', ''):
            return L([lay])
        if link.get('layers'):
            return L(link['layers'])
        if link.get('layer'):
            return L([link['layer']])
        if spec.get('layers'):
            return L(spec['layers'][:1])
        return None

    def net_width(self, net, spec, link):
        w = params.get('route.*.width', net)
        if w not in (None, 'auto'):
            return float(w)
        if link.get('width') is not None:
            return self._v(link['width'], net)
        if spec.get('width') is not None:
            return self._v(spec['width'], net)
        return None

    def net_max_r(self, net, spec, link=None):
        m = params.get('route.*.max_r', net)
        if m not in (None, 'auto'):
            return float(m)
        if link and link.get('max_r') is not None:
            return float(link['max_r'])
        if spec.get('max_r') is not None:
            return float(spec['max_r'])
        return CLASS_MAX_R.get(spec.get('class'))

    def mirror_order(self, connect):
        """Active connect entries [(net, spec)] in routing order: a mirrored net after its source, wherever the template
        writes it. A mirror of a net that is not routed (unknown / switched off) or a mirror cycle is a RouteError."""
        active = []
        for key, spec in connect.items():
            if self.eng.when(spec.get('when')):
                active.append((spec.get('net', key), spec))
        by_net = {}
        for n, spec in active:
            by_net.setdefault(n, spec)
        out, state = [], {}

        def visit(n, spec, chain):
            if state.get(n) == 2:
                return
            if state.get(n) == 1:
                raise RouteError(n, 'mirror cycle: %s' % ' -> '.join(chain + [n]))
            state[n] = 1
            src = spec.get('mirror')
            if src:
                if src == n:
                    raise RouteError(n, 'mirror of itself')
                if src not in by_net:
                    raise RouteError(n, 'mirror source %r is not a routed net (known: %s)' % (src, sorted(by_net)))
                visit(src, by_net[src], chain + [n])
            state[n] = 2
            out.append((n, spec))
        for n, spec in active:
            if state.get(n) != 2:
                visit(n, spec, [])
            elif spec is not by_net[n]:
                out.append((n, spec))       # a second entry of the same net (net: alias): kept in place
        return out

    def route_all(self, connect, symmetry):
        axis = symmetry.get('axis', 'x=0')
        max_dr = float(symmetry.get('max_dr', params.get('assembly.pair_max_dr')))
        for n, spec in self.mirror_order(connect):
            if spec.get('mirror'):
                self.route_mirror(n, spec, connect, axis)
                continue
            self.route_net(n, spec)
        for a, b in symmetry.get('pairs') or []:
            ra, rb = self.report.get(a, {}).get('r_ohm'), self.report.get(b, {}).get('r_ohm')
            if ra is None or rb is None:
                continue
            d = abs(ra - rb)
            self.report.setdefault('_pairs', []).append({'pair': [a, b], 'r_ohm': [ra, rb], 'dr_ohm': round(d, 4),
                                                         'max_dr_ohm': max_dr, 'ok': d <= max_dr + 1e-9})
            if d > max_dr + 1e-9:
                self.violations.append('pair %s/%s: R difference %.3f > %.3f ohm' % (a, b, d, max_dr))
                self.r_violations.append({'kind': 'pair_dr', 'net': '%s/%s' % (a, b), 'link': None, 'r_ohm': round(d, 4),
                                          'max_r_ohm': max_dr, 'strategy': 'mirror', 'pair': [a, b], 'r_pair_ohm': [ra, rb]})

    def _src_spec(self, connect, src):
        for key, sp in connect.items():
            if sp.get('net', key) == src and not sp.get('mirror') and self.eng.when(sp.get('when')):
                return sp
        return {}

    def route_mirror(self, n, spec, connect, axis):
        """Mirror image of the source net's routes. The target's own width / layer (template or route.<net>.*) must
        equal the source's (the mirror copies the geometry); its max_r is checked on the mirrored R; every mirrored
        endpoint that was an instance port of the source net must land on a port of the target net."""
        src = spec['mirror']
        sspec = self._src_spec(connect, src)
        srcs = self.routes.get(src)
        if not srcs:
            raise RouteError(n, 'mirror of %s: the source has no routed link (nothing to mirror)' % src)
        for what, fn in (('width', self.net_width), ('layer', self.net_layers)):
            tv, sv = fn(n, spec, {}), fn(src, sspec, {})
            if tv is None:
                continue
            same = (sv is not None and abs(tv - sv) < 1e-6) if what == 'width' else (sv is not None and list(tv) == list(sv))
            if not same:
                raise RouteError(n, 'mirror of %s: own %s %s differs from the source (%s); a mirrored net copies the '
                                    'source geometry: set route.%s.%s (or the source template entry)' % (src, what, tv, sv, src, what))
        tmax = self.net_max_r(n, spec)
        rs = [r.mirrored(axis) for r in srcs]
        for r in rs:
            self._check_mirror_ends(n, src, r)
        self.routes[n] = rs
        for r in rs:
            self.draw(n, r)
            if r.wire:
                self.wires.setdefault(n, {})[r.name] = {'box': Box(r.wire[1]), 'layer': r.wire[0],
                                                        'layers': r.info.get('layers')}
            r.info['max_r'] = tmax
            r.info.pop('violation', None)
            if tmax is not None and r.r > tmax + 1e-12 and r.strategy != 'trunk':
                st = r.info.get('strategy', r.strategy)
                self.violations.append('%s.%s: R %.3f > %.3f ohm (mirror of %s)' % (n, r.name, r.r, tmax, src))
                self.r_violations.append({'kind': 'mirror', 'net': n, 'link': r.name, 'r_ohm': round(r.r, 4),
                                          'max_r_ohm': tmax, 'strategy': st, 'mirror_of': src})
                r.info['violation'] = True
        self._net_report(n, spec, mirror_of=src)
        if src in self.legs:
            self.legs[n] = self.legs[src]

    def _ports_on(self, layer, box, net=None):
        """{(instance, port): net} of the instance ports on layer touching box (instances with a known nets map)."""
        out = {}
        for i in self.cell.insts:
            for pname, pnet in (getattr(i, 'nets', None) or {}).items():
                if net is not None and pnet != net:
                    continue
                p = (getattr(i.master, 'ports', None) or {}).get(pname)
                if p is None or p[0] != layer:
                    continue
                ox, oy = _overlap(i.box(p[1]), box)
                if ox >= 0 and oy >= 0:
                    out[(i.name, pname)] = pnet
        return out

    def _check_mirror_ends(self, n, src, r):
        """Every source endpoint on a port of the source net needs its counterpart on the target side: the mirrored
        endpoint on a target-net port, else (a counterpart port not at the exact mirror image) as many target-net
        ports touched by the mirrored shapes as source ports joined."""
        want, exact = {}, True
        for lay, sbox, mbox in r.ends:
            sp = self._ports_on(lay, sbox, src)
            if not sp:
                continue                    # source endpoint not on a known port of its net: nothing to compare
            want.update(sp)
            if not self._ports_on(lay, mbox, n):
                exact = False
        if exact:
            return
        shapes = list(r.rects) + [(s_[0], s_[2]) for s_ in r.stacks] + [(s_[1], s_[2]) for s_ in r.stacks]
        got = {}
        for lay in {l for l, _, _ in r.ends}:
            for l, b in shapes:
                if l == lay:
                    got.update(self._ports_on(lay, b, n))
        if len(got) < len(want):
            raise RouteError('%s.%s' % (n, r.name), 'mirror of %s: the source joins ports %s, the mirrored route touches only %s '
                             'of net %s (counterpart ports not mirror-symmetric)' % (src, sorted('%s.%s' % k for k in want),
                                                                                     sorted('%s.%s' % k for k in got) or 'none', n))
        r.info['mirror_ends'] = 'offset'    # counterpart port reached, not at the exact mirror image

    def route_net(self, net, spec):
        self.routes.setdefault(net, [])
        deferred = []
        for tname, tr in (spec.get('trunks') or {}).items():
            if not self.eng.when(tr.get('when')):
                continue
            r = self.trunk_wire(net, spec, tname, tr)
            # trunk via plates go in last, around the stacks the branches put on the trunk (two overlapping arrays of one
            # via level misalign: VIAx.S)
            deferred += [st for st in r.stacks if len(st) > 3 and st[3] == 'plate']
            r.stacks = [st for st in r.stacks if not (len(st) > 3 and st[3] == 'plate')]
            self.commit(net, r)
        for k, link in enumerate(spec.get('links') or []):
            if not self.eng.when(link.get('when')):
                continue
            items = [link]
            if link.get('for_each'):
                items = self.expand_each(net, link)
            for it in items:
                r = self.route_link(net, spec, it, k)
                if r is not None:
                    n_ = it.get('_net', net)
                    self.commit(n_, r)
                    if it.get('pin'):
                        pn = it['pin']
                        self.cell.pin(pn.get('name', n_), pn['layer'], tuple(snap(self._v(v, n_)) for v in pn['box']))
        for lo, hi, box, _ in deferred:
            for b in self._minus_stacks(lo, hi, box):
                self._plates(net, lo, hi, b)
        self._net_report(net, spec)

    def _minus_stacks(self, lo, hi, box, margin=0.5, min_len=2.0):
        """Pieces of a plate box (split along its long axis) clear of every via stack already drawn on a level lo..hi."""
        m = self.metals
        a, b = sorted((m.index(lo), m.index(hi)))
        horiz = (box[2] - box[0]) >= (box[3] - box[1])
        cuts = []
        for slo, shi, sb in self.stackboxes:
            c, d = sorted((m.index(slo), m.index(shi)))
            if d <= a or c >= b:
                continue
            if _overlap(sb, box)[0] > -margin and _overlap(sb, box)[1] > -margin:
                cuts.append((sb[0] - margin, sb[2] + margin) if horiz else (sb[1] - margin, sb[3] + margin))
        lo_, hi_ = (box[0], box[2]) if horiz else (box[1], box[3])
        pieces, cur = [], lo_
        for c0, c1 in sorted(cuts):
            if c0 > cur:
                pieces.append((cur, min(c0, hi_)))
            cur = max(cur, c1)
        if cur < hi_:
            pieces.append((cur, hi_))
        out = []
        for p0, p1 in pieces:
            if p1 - p0 >= min_len:
                out.append((p0, box[1], p1, box[3]) if horiz else (box[0], p0, box[2], p1))
        return out

    def expand_each(self, net, link):
        """for_each 'port:<BLOCK>:<regex>': one link per matching port of the block, ``{port}`` / ``{k}`` / ``{net}``
        substituted in every string of the link (k = index in the sort order: descending bit number)."""
        import json as _j
        import re as _re
        kind, _, rest_ = link['for_each'].partition(':')
        if kind == 'list':
            items = list(lookup(rest_, self.eng.names()))
            ports, nets = items, {k: k for k in items}
        elif kind == 'port':
            blk, rx = rest_.split(':', 1)
            p = self.eng.placed[blk]
            ports = [k for k in p.fp.ports if _re.match(rx + '$', k)]
            ports.sort(key=lambda s: -int(_re.sub(r'\D', '', s) or 0))
            nets = p.inst.nets if p.inst is not None else {}
        else:
            raise RouteError(net, 'for_each %r: port:<BLOCK>:<regex> | list:<anchor path>' % link['for_each'])
        out = []
        base = {k: v for k, v in link.items() if k != 'for_each'}
        s = _j.dumps(base)
        for k, port in enumerate(ports):
            t = s.replace('{port}', port).replace('{k}', str(k)).replace('{net}', nets.get(port, port))
            d = _j.loads(t)
            d['name'] = d.get('name', 'link') + '.' + port
            d['_net'] = nets.get(port, port)
            out.append(d)
        return out

    # ------------------------------------------------------------------ link
    def route_link(self, net, spec, link, k):
        name = link.get('name') or 'link%d' % k
        lnet = link.get('_net', net)
        where = '%s.%s' % (lnet, name)
        style = link.get('style') or spec.get('style') or 'auto'
        if params.get('route.*.waypoints', lnet):
            style = 'channel'
        layers = self.net_layers(lnet, spec, link)
        width = self.net_width(lnet, spec, link)
        max_r = self.net_max_r(lnet, spec, link)
        if 'terminals' in link:
            terms = [self.term(t, lnet, name) for t in link['terminals']]
        else:
            a = self.term(link['from'], lnet, name)
            tos = link['to'] if isinstance(link.get('to'), list) and link['to'] and not isinstance(link['to'][0], (int, float)) else [link['to']]
            terms = [a] + [self.term(t, lnet, name) for t in tos]
        order = {'auto': ('stack', 'strap', 'trunk', 'channel')}.get(style, (style,))
        last = None
        for st in order:
            fn = getattr(self, 's_' + st)
            tries = self._variants(lnet, layers, width, link, st)
            for ti, (lay, w) in enumerate(tries):
                try:
                    r = fn(lnet, name, terms, lay, w, link, spec)
                except RouteError as e:
                    last = e
                    r = None
                if r is None:
                    break           # not applicable: next strategy
                r.info.update(strategy=st, layers=lay, width=w)
                if max_r is not None and r.r > max_r and ti < len(tries) - 1:
                    last = RouteError(where, 'R %.3f > %.3f ohm with %s %s' % (r.r, max_r, lay, w))
                    continue
                if max_r is not None and r.r > max_r:
                    self.violations.append('%s: R %.3f > %.3f ohm (%s)' % (where, r.r, max_r, st))
                    self.r_violations.append({'kind': 'link', 'net': lnet, 'link': name, 'r_ohm': round(r.r, 4),
                                              'max_r_ohm': max_r, 'strategy': st})
                    r.info['violation'] = True
                r.info['tries'] = ti + 1
                r.info['max_r'] = max_r
                r.name = name
                r.ends = [(t.layer, tuple(t.box)) for t in terms]
                return r
        if link.get('optional'):
            return None
        raise last or RouteError(where, 'no strategy applies (%s)' % ', '.join(order))

    def _variants(self, net, layers, width, link, style):
        """(layers, width) candidates: as given, then wider (x1.5 to the layer maximum, every step at least one grid
        step wider: strictly increasing), then the next thick layer. A width <= 0 is a RouteError."""
        if width is not None and width <= 0:
            raise RouteError(net, 'route width %g: must be > 0 (link %s)' % (width, link.get('name', '?')), {'width': width})
        out = [(layers, width)]
        if style == 'stack' or link.get('fixed') or params.get('route.*.width', net) not in (None, 'auto'):
            return out
        if width is not None and layers:
            w = width
            mx = min(self._maxw(l) for l in layers)
            while w * 1.5 <= mx + 1e-9:
                nw = max(snap(w * 1.5), snap(w) + GRID)
                if nw > mx + 1e-9:
                    break
                w = nw
                out.append((layers, w))
            if w < mx - 1e-6:
                out.append((layers, mx))
            allowed = link.get('alt_layers') or []
            for alt in allowed:
                out.append(([alt], width))
        return out

    # ------------------------------------------------------------------ strategies
    def s_stack(self, net, name, terms, layers, width, link, spec):
        """(b): first terminal over the others on other layers -> via stack over each overlap."""
        a = terms[0]
        r = Route('stack', name)
        for t in terms[1:]:
            ox, oy = _overlap(a.box, t.box)
            if ox <= 0 or oy <= 0 or t.layer == a.layer:
                return None
            b = _ix(a.box, t.box)
            if link.get('box') is not None:
                b = Box([self._v(v, net) for v in link['box']])
            r.stacks.append((a.layer, t.layer, b))
            r.r += rest.stack(self.rules, a.layer, t.layer, b)
        r.wire = (a.layer, a.box)
        return r

    def s_strap(self, net, name, terms, layers, width, link, spec):
        """(a): straight strap through every terminal (aligned in x for a vertical strap, in y for a horizontal one)."""
        boxes = [t.box for t in terms]
        x_ov = min(b.x2 for b in boxes) - max(b.x1 for b in boxes)
        y_ov = min(b.y2 for b in boxes) - max(b.y1 for b in boxes)
        axis = link.get('axis')
        track = self._v(link['track'], net) if link.get('track') is not None else None
        if track is not None:
            track = Box(track)
        if axis is None:
            if x_ov > 1e-6:
                axis = 'y'
            elif y_ov > 1e-6:
                axis = 'x'
            elif track is not None:
                axis = 'y' if (track.w <= track.h) else 'x'
            else:
                return None
        if track is None and (x_ov if axis == 'y' else y_ov) <= 1e-6 and width is None:
            return None
        if track is None and (x_ov if axis == 'y' else y_ov) <= 1e-6:
            return None
        vert = axis == 'y'
        # transverse range
        if track is not None:
            t0, t1 = (track.x1, track.x2) if vert else (track.y1, track.y2)
        else:
            t0 = max(b.x1 for b in boxes) if vert else max(b.y1 for b in boxes)
            t1 = min(b.x2 for b in boxes) if vert else min(b.y2 for b in boxes)
        if width is not None and track is None:
            c = (t0 + t1) / 2.0
            if link.get('align') == 'low':
                c = t0 + width / 2.0
            elif link.get('align') == 'high':
                c = t1 - width / 2.0
            t0, t1 = snap(c - width / 2.0), snap(c + width / 2.0)
        # along range: every terminal (gap mode: 'into' of each terminal only)
        inset = self._v(link.get('inset'), net, params.get('route.*.landing_inset', net))
        land = link.get('land')
        segs = []
        land_t = None
        inset_req = inset
        if land:
            land_t = terms[-1] if land.get('at', 'to') == 'to' else terms[0]
            inset = self._land_inset(land, land_t, inset, vert, layers or [terms[0].layer], t1 - t0, net)
        centres = [(b.cy if vert else b.cx) for b in boxes]
        lo_c, hi_c = min(centres), max(centres)
        for t in terms:
            a0, a1 = (t.box.y1, t.box.y2) if vert else (t.box.x1, t.box.x2)
            if t is land_t:
                a0, a1 = a0 + inset, a1 - inset
            elif t.into is not None:
                c = (a0 + a1) / 2.0
                if c <= lo_c + 1e-9 and len(terms) > 1:
                    a0 = max(a0, a1 - t.into)
                elif c >= hi_c - 1e-9:
                    a1 = min(a1, a0 + t.into)
            segs.append((a0, a1))
        if link.get('span', 'union') == 'gap' and len(terms) == 2:
            (a0, a1), (b0, b1) = sorted(segs)
            al0, al1 = a0, b1
        else:
            al0, al1 = min(s[0] for s in segs), max(s[1] for s in segs)
        if link.get('extend') is not None:
            e = self._v(link['extend'], net)
            al0, al1 = al0 - e, al1 + e
        layers = layers or [terms[0].layer]
        # columns (maximum width of the layers)
        tw = t1 - t0
        cols = [(t0, t1)]
        cspec = link.get('columns')
        if cspec:
            mx = self._v(cspec.get('max'), net, min(self._maxw(l) for l in layers))
            gp = self._v(cspec.get('gap'), net, 2.0)
            n = max(1, int(math.ceil((tw + gp) / (mx + gp) - 1e-9)))
            wc = (tw - (n - 1) * gp) / n
            cols = [(snap(t0 + j * (wc + gp)), snap(t0 + j * (wc + gp) + wc)) for j in range(n)]
        elif any(self.rules.get('metal', {}).get(l, {}).get('max_width') for l in layers) and \
                tw > min(self._maxw(l) for l in layers if self.rules['metal'][l].get('max_width')) + 1e-6:
            raise RouteError('%s.%s' % (net, name), 'strap %.2f um wider than the layer maximum (give columns)' % tw)
        r = Route('strap', name)
        lower_stop = self._v(link.get('lower_stop'), net) if link.get('lower_stop') is not None else None
        gl = []
        for c0, c1 in cols:
            for li, lay in enumerate(layers):
                b0, b1 = al0, al1
                if lower_stop is not None and land_t is not None and li < len(layers) - 1:
                    # lower layers end just inside the landing terminal (only the top layer reaches the landing)
                    lb = land_t.box
                    if vert:
                        b0 = max(b0, lb.y2 - lower_stop) if lb.cy < (al0 + al1) / 2 else b0
                        b1 = min(b1, lb.y1 + lower_stop) if lb.cy > (al0 + al1) / 2 else b1
                    else:
                        b0 = max(b0, lb.x2 - lower_stop) if lb.cx < (al0 + al1) / 2 else b0
                        b1 = min(b1, lb.x1 + lower_stop) if lb.cx > (al0 + al1) / 2 else b1
                box = (c0, b0, c1, b1) if vert else (b0, c0, b1, c1)
                r.rects.append((lay, box))
            if len(layers) > 1:
                pb = (c0, al0, c1, al1) if vert else (al0, c0, al1, c1)
                if lower_stop is not None and land_t is not None:
                    lb = land_t.box
                    if vert:
                        pb = (c0, max(al0, lb.y2 + 0.3), c1, al1) if lb.cy < (al0 + al1) / 2 else (c0, al0, c1, min(al1, lb.y1 - 0.3))
                    else:
                        pb = (max(al0, lb.x2 + 0.3), c0, al1, c1) if lb.cx < (al0 + al1) / 2 else (al0, c0, min(al1, lb.x1 - 0.3), c1)
                if link.get('plates') is not None:
                    p0, p1 = [self._v(v, net) for v in link['plates']]
                    pb = (c0, p0, c1, p1) if vert else (p0, c0, p1, c1)
                r.stacks.append((layers[0], layers[-1], pb, 'plate'))
            # R of the column: layers in parallel over the strap length
            L = max(al1 - al0, 1e-3)
            g = sum(1.0 / rest.wire(self.rules, lay, L, c1 - c0) for lay in layers)
            gl.append(g)
        r.r = 1.0 / sum(gl) if gl else 0.0
        top_lay = layers[-1]
        # joins onto terminals on other layers
        for t in terms:
            if t.layer in layers or (t.layers and set(t.layers) & set(layers)):
                continue
            ov = _ix(Box((t0, al0, t1, al1) if vert else (al0, t0, al1, t1)), t.box)
            if ov[2] - ov[0] <= 0 or ov[3] - ov[1] <= 0:
                raise RouteError('%s.%s' % (net, name), 'strap does not reach terminal %s' % t.name)
            if t is land_t:
                lw = self._v(land.get('width'), net, tw)
                c = (t0 + t1) / 2.0
                lw = lw if land.get('narrow') else max(lw, tw)
                if vert:
                    lb = (snap(c - lw / 2.0), max(ov[1], t.box.y1 + inset), snap(c + lw / 2.0), min(ov[3], t.box.y2 - inset))
                else:
                    lb = (max(ov[0], t.box.x1 + inset), snap(c - lw / 2.0), min(ov[2], t.box.x2 - inset), snap(c + lw / 2.0))
                lb = tuple(snap(v) for v in lb)
                lo = land.get('from', top_lay)
                hit = [b for l, b in self.landings if _overlap(b, lb)[0] > -1.0 and _overlap(b, lb)[1] > 0]
                if hit and land.get('merge', True):
                    hb = hit[0]
                    r.rects.append((lo, (min(lb[0], hb[0]), hb[1], max(lb[2], hb[2]), hb[3])))
                    r.info['landing_merged'] = [round(v, 3) for v in hb]
                else:
                    r.rects.append((lo, lb))
                    r.stacks.append((lo, t.layer, lb, 'land'))
                    if inset != inset_req:
                        r.info['landing_inset'] = {'requested': inset_req, 'used': inset}
                    r.r += rest.stack(self.rules, lo, t.layer, lb) if self._fits(lo, t.layer, lb) else 0.0
            else:
                lo = layers[0] if self.metals.index(t.layer) < self.metals.index(layers[0]) else top_lay
                vb = ov
                if link.get('via_inset'):
                    d = self._v(link['via_inset'], net)
                    vb = (ov[0] + d, ov[1], ov[2] - d, ov[3]) if not vert else (ov[0], ov[1] + d, ov[2], ov[3] - d)
                if not self._fits(lo, t.layer, vb) and link.get('pad', True):
                    vb = self._pad(lo, t.layer, vb, t.box, vert)
                r.stacks.append((lo, t.layer, vb))
                if self._fits(lo, t.layer, vb):
                    r.r += rest.stack(self.rules, lo, t.layer, vb)
        wb = (t0, al0, t1, al1) if vert else (al0, t0, al1, t1)
        for t in terms:
            ox, oy = _overlap(wb, t.box)
            if ox < -1e-6 or oy < -1e-6:
                raise RouteError('%s.%s' % (net, name), 'terminal %s %s does not touch the strap %s (axis %s, terminals %s)' % (
                    t.name, [round(v, 3) for v in t.box], [round(v, 3) for v in wb], axis,
                    [(q.name, [round(v, 2) for v in q.box]) for q in terms]))
        r.wire = (top_lay, Box(wb))
        r.info['length'] = round(al1 - al0, 3)
        r.info['columns'] = len(cols)
        if link.get('leg'):
            self.legs[net] = {'length_um': round(al1 - al0, 3), 'box': [round(v, 3) for v in wb]}
        return r

    def land_need(self, lo, hi):
        """Smallest side (um) of a square box that holds one cut of every via array of the stack lo..hi (RV: 3 + 2 x
        1.5 = 6 um)."""
        m = self.metals
        a, b = sorted((m.index(lo), m.index(hi)))
        need = 0.0
        for k in range(a, b):
            v = self.rules['vias'][via_between(self.rules)[(m[k], m[k + 1])]]
            side = 0.05
            while via_count(v, side, side)[0] * via_count(v, side, side)[1] < max(1, v.get('min_cuts', 1)) and side < 50:
                side = round(side + 0.05, 3)
            need = max(need, side)
        return need

    def _land_inset(self, land, t, inset, vert, layers, tw, net):
        """Landing inset actually used (api 1.6.1): the requested ``route.*.landing_inset`` (0.5 um inside both
        edges of the landing terminal, e.g. the VSS strip of the ring), reduced towards 0 (the registry lower bound)
        only when the landing stack would not hold one via cut otherwise. The VSS strip is ring width - VDD ring - VDD
        ring space wide (20 - 10 - 2 = 8 um by default); with a VDD ring wider than ~11 um the strip minus 2 x 0.5 um
        fell below the 6 um of one RV cut ('RV does not fit'). The strip edges keep their own clearances (VDD ring
        space on the outer side, the ring's inner edge on the other)."""
        if inset <= 0:
            return inset
        lo = land.get('from', layers[-1])
        a0, a1 = (t.box.y1, t.box.y2) if vert else (t.box.x1, t.box.x2)
        lw = self._v(land.get('width'), net, tw)
        lw = lw if land.get('narrow') else max(lw, tw)

        def fits(ins):
            along = a1 - a0 - 2 * ins
            if along <= 0:
                return False
            box = (0.0, 0.0, lw, along) if vert else (0.0, 0.0, along, lw)
            return self._fits(lo, t.layer, box)
        if fits(inset):
            return inset
        ins = inset
        while ins > 0:
            ins = max(0.0, round(ins - 0.005, 3))
            if fits(ins):
                return ins
        return inset            # nothing fits: unchanged (the via error names the box)

    def _fits(self, lo, hi, box):
        m = self.metals
        a, b = sorted((m.index(lo), m.index(hi)))
        for k in range(a, b):
            v = self.rules['vias'][via_between(self.rules)[(m[k], m[k + 1])]]
            nx, ny, _ = via_count(v, box[2] - box[0], box[3] - box[1])
            if nx * ny < max(1, v.get('min_cuts', 1)):
                return False
        return True

    def _pad(self, lo, hi, vb, tbox, vert):
        """A join box too narrow for the via (a thin strap landing on a wide trunk, e.g. a uA rail onto the VDD
        ring): grown across the strap (inside the terminal) until the via arrays fit; unchanged when nothing fits."""
        for s in (1.0, 1.5, 2.0, 3.0, 4.0):
            if vert:
                c = (vb[0] + vb[2]) / 2.0
                b = (snap(c - max(s, vb[2] - vb[0]) / 2.0), vb[1], snap(c + max(s, vb[2] - vb[0]) / 2.0), vb[3])
            else:
                c = (vb[1] + vb[3]) / 2.0
                b = (vb[0], snap(c - max(s, vb[3] - vb[1]) / 2.0), vb[2], snap(c + max(s, vb[3] - vb[1]) / 2.0))
            if self._fits(lo, hi, b):
                return b
        return vb

    def s_trunk(self, net, name, terms, layers, width, link, spec):
        """(d): terminals[0] is the trunk; every other terminal gets a branch (strap, else channel)."""
        if len(terms) < 2 or not link.get('trunk', True) or (len(terms) < 3 and link.get('style') != 'trunk'):
            return None             # auto: a trunk only for one trunk + several branches
        trunk = terms[0]
        r = Route('trunk', name)
        rmax = 0.0
        for k, t in enumerate(terms[1:]):
            sub = None
            for st in ('stack', 'strap', 'channel'):
                try:
                    sub = getattr(self, 's_' + st)(net, '%s.%d' % (name, k), [t, trunk], layers, width, dict(link, land=None), spec)
                except RouteError:
                    sub = None
                if sub is not None:
                    break
            if sub is None:
                raise RouteError('%s.%s' % (net, name), 'no branch from %s to the trunk' % t.name)
            r.rects += sub.rects
            r.stacks += sub.stacks
            rmax = max(rmax, sub.r)
        r.r = rmax
        r.wire = (trunk.layer, trunk.box)
        return r

    def trunk_wire(self, net, spec, tname, tr):
        """A trunk of the net (``trunks``): straight wire between two points on one or several layers."""
        p0 = [self._v(v, net) for v in tr['from']]
        p1 = [self._v(v, net) for v in tr['to']]
        w = self._v(tr.get('width'), net, 2.0)
        layers = [_layers.layer(self.rules, l) for l in (tr.get('layers') or [tr.get('layer', 'top-2')])]
        if abs(p0[1] - p1[1]) < 1e-9:
            box = (min(p0[0], p1[0]), p0[1] - w / 2.0, max(p0[0], p1[0]), p0[1] + w / 2.0)
        elif abs(p0[0] - p1[0]) < 1e-9:
            box = (p0[0] - w / 2.0, min(p0[1], p1[1]), p0[0] + w / 2.0, max(p0[1], p1[1]))
        else:
            raise RouteError('%s.%s' % (net, tname), 'trunk must be horizontal or vertical: %s -> %s' % (p0, p1))
        if tr.get('box') is not None:
            box = tuple(self._v(v, net) for v in tr['box'])
        box = tuple(snap(v) for v in box)
        r = Route('trunk', tname)
        for lay in layers:
            r.rects.append((lay, box))
        if len(layers) > 1 and tr.get('plates', True):
            pb = box
            if tr.get('plates_box') is not None:
                pb = tuple(self._v(v, net) for v in tr['plates_box'])
            r.stacks.append((layers[0], layers[-1], pb, 'plate'))
        L = max(box[2] - box[0], box[3] - box[1])
        W = min(box[2] - box[0], box[3] - box[1])
        r.r = 1.0 / sum(1.0 / rest.wire(self.rules, l, L, W) for l in layers)
        r.wire = (layers[-1], Box(box))
        r.info = {'strategy': 'trunk', 'layers': layers, 'width': W, 'length': round(L, 3)}
        return r

    # ------------------------------------------------------------------ channel (A*)
    def s_channel(self, net, name, terms, layers, width, link, spec):
        if len(terms) != 2:
            return None
        a, b = terms
        hv = [_layers.layer(self.rules, x) for x in link['hv']] if link.get('hv') else \
            ([layers[0], layers[-1]] if layers else [a.layer, b.layer])
        lh, lv = hv
        wh = self._v(link.get('width_h'), net, width or 0.3)
        wv = self._v(link.get('width_v'), net, width or 0.3)
        wps = params.get('route.*.waypoints', net) or link.get('waypoints') or []
        pts = [a] + [self._wp(w, net) for w in wps] + [b]
        path = []
        cur = pts[0]
        for k in range(len(pts) - 1):
            seg = self._astar(net, name, cur, pts[k + 1], lh, lv, wh, wv, link, first=(k == 0))
            if seg is None:
                raise RouteError('%s.%s' % (net, name), 'no channel path from %s to %s' % (cur.name, pts[k + 1].name))
            path += seg if not path else seg[1:]
            x, y = path[-1]
            cur = Term('*', (x, y, x, y), name='waypoint')
        # collinear merge
        P = [path[0]]
        def same_dir(a, b, c):
            return (b[0] - a[0]) * (c[0] - b[0]) + (b[1] - a[1]) * (c[1] - b[1]) > 0
        for q in path[1:]:
            if len(P) >= 2 and (abs(P[-2][0] - P[-1][0]) < 1e-9 and abs(P[-1][0] - q[0]) < 1e-9 or
                                abs(P[-2][1] - P[-1][1]) < 1e-9 and abs(P[-1][1] - q[1]) < 1e-9) and same_dir(P[-2], P[-1], q):
                P[-1] = q
            elif abs(P[-1][0] - q[0]) > 1e-9 or abs(P[-1][1] - q[1]) > 1e-9:
                P.append(q)
        r = Route('channel', name)
        R = 0.0
        for k in range(len(P) - 1):
            (x0, y0), (x1, y1) = P[k], P[k + 1]
            if abs(y0 - y1) < 1e-9:     # horizontal
                ext = wv / 2.0
                bx = (min(x0, x1) - ext, y0 - wh / 2.0, max(x0, x1) + ext, y0 + wh / 2.0)
                r.rects.append((lh, tuple(snap(v) for v in bx)))
                R += rest.wire(self.rules, lh, abs(x1 - x0), wh)
            else:
                ext = wh / 2.0
                bx = (x0 - wv / 2.0, min(y0, y1) - ext, x0 + wv / 2.0, max(y0, y1) + ext)
                r.rects.append((lv, tuple(snap(v) for v in bx)))
                R += rest.wire(self.rules, lv, abs(y1 - y0), wv)
            if 0 < k and lh != lv:      # every bend of the path (interior point) is a via stack lh..lv
                x, y = P[k]
                vb = tuple(snap(v) for v in (x - wv / 2.0, y - wh / 2.0, x + wv / 2.0, y + wh / 2.0))
                r.stacks.append((lh, lv, vb))
                if self._fits(lh, lv, vb):
                    R += rest.stack(self.rules, lh, lv, vb)
        # terminal joins
        for t, (x, y), k in ((a, P[0], 0), (b, P[-1], len(P) - 2)):
            seg_h = len(P) > 1 and abs(P[k][1] - P[k + 1][1]) < 1e-9
            lay = lh if seg_h else lv
            if t.layer != lay and not (t.layers and lay in t.layers):
                vb = tuple(snap(v) for v in (x - wv / 2.0, y - wh / 2.0, x + wv / 2.0, y + wh / 2.0))
                ib = tuple(snap(v) for v in _ix(vb, t.box))
                if ib[2] > ib[0] and ib[3] > ib[1] and self._fits(lay, t.layer, ib):
                    vb = ib                     # the join stack stays inside the terminal (black-box pins: clear of the coil's own vias)
                if link.get('join_box') is not None:
                    vb = tuple(self._v(v, net) for v in link['join_box'])
                r.rects.append((lay, vb))
                r.stacks.append((lay, t.layer, vb))
                # end-to-end R: the join stack is in series with the path (it is drawn: a box without a cut fails there)
                if self._fits(lay, t.layer, vb):
                    jr = rest.stack(self.rules, lay, t.layer, vb)
                    R += jr
                    r.info.setdefault('r_joins', []).append(round(jr, 4))
        r.r = R
        r.info['path'] = [[round(x, 3), round(y, 3)] for x, y in P]
        r.info['length'] = round(sum(abs(P[k][0] - P[k + 1][0]) + abs(P[k][1] - P[k + 1][1]) for k in range(len(P) - 1)), 3)
        r.wire = (lh, Box(union([bx for _, bx in r.rects])))
        return r

    def _wp(self, w, net):
        x = None if w[0] is None else self._v(w[0], net)
        y = None if w[1] is None else self._v(w[1], net)
        big = 1e6
        box = (x if x is not None else -big, y if y is not None else -big, x if x is not None else big, y if y is not None else big)
        return Term('*', box, name='waypoint %s' % (w,))

    def obstacles(self, net, layer, owners, link):
        """Boxes a channel route on ``layer`` must keep clear of: shapes of other nets (router + tagged block
        shapes) and the bboxes of the blocks in ``avoid`` (default: every placed block that owns no terminal)."""
        out = []
        for b, n in self.cell.netshapes.get(layer, ()):
            if n != net:
                out.append(b)
        avoid = link.get('avoid')
        if avoid is None:
            avoid = [k for k, p in self.eng.placed.items() if k not in owners and p.gen != 'magnetic']
        for k in avoid:
            if k in self.eng.placed:
                p = self.eng.placed[k]
                out.append(p.box(p.fp.bbox))
            else:
                v = self._v('=' + k if not k.startswith('=') else k, net)
                out.append(tuple(v))
        for k, p in self.eng.placed.items():
            if p.gen == 'magnetic' and k not in owners and link.get('avoid_magnetic', True):
                E = p.dims.get('body_extent')
                if E:
                    out.append((p.t.x - E, p.t.y - E, p.t.x + E, p.t.y + E))
        return out

    def _astar(self, net, name, A, B, lh, lv, wh, wv, link, first=True):
        owners = {t for t in (A.owner, B.owner) if t}
        # link option wide_space (opt-in, r5-merge): the wires keep the wide-metal space of their own width (two
        # 0.3 um bit lanes 0.1 apart: M3/M4.S.2, lim C2 at cap LSB x2); without it the layer minimum as before (the
        # released templates' geometry depends on it)
        wide = bool(link.get('wide_space'))
        sp_h = self._space(lh, wh if wide else None) + wh / 2.0
        sp_v = self._space(lv, wv if wide else None) + wv / 2.0
        obs_h = [(o[0] - sp_h, o[1] - sp_h, o[2] + sp_h, o[3] + sp_h) for o in self.obstacles(net, lh, owners, link)]
        obs_v = obs_h if lv == lh else [(o[0] - sp_v, o[1] - sp_v, o[2] + sp_v, o[3] + sp_v) for o in self.obstacles(net, lv, owners, link)]
        big = 1e5

        def clip(b):
            return tuple(max(-big, min(big, v)) for v in b)
        Ab, Bb = clip(A.box), clip(B.box)
        xs = {Ab[0] + wv / 2.0, Ab[2] - wv / 2.0, (Ab[0] + Ab[2]) / 2.0, Bb[0] + wv / 2.0, Bb[2] - wv / 2.0, (Bb[0] + Bb[2]) / 2.0}
        ys = {Ab[1] + wh / 2.0, Ab[3] - wh / 2.0, (Ab[1] + Ab[3]) / 2.0, Bb[1] + wh / 2.0, Bb[3] - wh / 2.0, (Bb[1] + Bb[3]) / 2.0}
        for o in obs_h + obs_v:
            xs.update((o[0] - 1e-3, o[2] + 1e-3))
            ys.update((o[1] - 1e-3, o[3] + 1e-3))
        lim = union([Ab, Bb])
        pad = 300.0
        xs = sorted(snap(x) for x in xs if lim[0] - pad <= x <= lim[2] + pad)
        ys = sorted(snap(y) for y in ys if lim[1] - pad <= y <= lim[3] + pad)
        xs = sorted(set(xs))
        ys = sorted(set(ys))

        def inside(b, x, y):
            return b[0] - 1e-9 <= x <= b[2] + 1e-9 and b[1] - 1e-9 <= y <= b[3] + 1e-9
        # start / goal membership on the grid the candidate lines live on (api 1.5.1): a terminal or waypoint that
        # holds no grid line on an axis (a point waypoint ``(x1 + x2) / 2`` 2.5 nm off the 5 nm grid, an edge of a
        # block moved by an off-grid width) answers to its nearest grid line instead of to none at all
        Am, Bm = _grid_member(Ab, xs, ys, self._grid()), _grid_member(Bb, xs, ys, self._grid())

        def blocked_seg(obs, x0, y0, x1, y1):
            lo_x, hi_x, lo_y, hi_y = min(x0, x1), max(x0, x1), min(y0, y1), max(y0, y1)
            for o in obs:
                if lo_x < o[2] and hi_x > o[0] and lo_y < o[3] and hi_y > o[1]:
                    return True
            return False

        def node_ok(x, y):
            return not any(inside(o, x, y) and not (o[0] < x < o[2] and False) for o in ()) and \
                not any(o[0] < x < o[2] and o[1] < y < o[3] for o in obs_h + obs_v)
        starts = [(i, j) for i, x in enumerate(xs) for j, y in enumerate(ys) if inside(Am, x, y) and node_ok(x, y)]
        goals = {(i, j) for i, x in enumerate(xs) for j, y in enumerate(ys) if inside(Bm, x, y) and node_ok(x, y)}
        if not starts or not goals:
            return None
        bend = params.get('route.*.bend_cost', net)
        gx = [xs[i] for i, _ in goals]
        gy = [ys[j] for _, j in goals]

        def h(i, j):
            x, y = xs[i], ys[j]
            dx = 0.0 if min(gx) <= x <= max(gx) else min(abs(x - min(gx)), abs(x - max(gx)))
            dy = 0.0 if min(gy) <= y <= max(gy) else min(abs(y - min(gy)), abs(y - max(gy)))
            return dx + dy
        exit_ = link.get('exit') if first else None
        dirs = {'right': (1, 0), 'left': (-1, 0), 'up': (0, 1), 'down': (0, -1)}
        pq = []
        best = {}
        cnt = 0
        acx, acy = (Ab[0] + Ab[2]) / 2.0, (Ab[1] + Ab[3]) / 2.0
        for s in starts:
            # tie-break towards the terminal centre (a bus line leaves its port on the bus axis, not at its edge)
            g0 = 0.01 * (abs(xs[s[0]] - acx) + abs(ys[s[1]] - acy))
            heapq.heappush(pq, (g0 + h(*s), g0, cnt, s, None, None))
            cnt += 1
        came = {}
        while pq:
            f, g, _, node, d, prev = heapq.heappop(pq)
            key = (node, d)
            if key in best and best[key] <= g + 1e-12:
                continue
            best[key] = g
            came[key] = prev
            if node in goals:
                out = []
                k = key
                while k is not None:
                    out.append((xs[k[0][0]], ys[k[0][1]]))
                    k = came[k]
                return out[::-1]
            i, j = node
            for dn, (di, dj) in dirs.items():
                ni, nj = i + di, j + dj
                if not (0 <= ni < len(xs) and 0 <= nj < len(ys)):
                    continue
                x0, y0, x1, y1 = xs[i], ys[j], xs[ni], ys[nj]
                if di != 0 and blocked_seg(obs_h, x0, y0, x1, y1):
                    continue
                if dj != 0 and blocked_seg(obs_v, x0, y0, x1, y1):
                    continue
                if d is not None and d != dn and not node_ok(x0, y0):
                    continue            # a bend (via) needs room on both layers; straight runs only their own layer
                c = abs(x1 - x0) + abs(y1 - y0)
                if d is not None and d != dn:
                    c += bend
                if d is None and exit_ and dn != exit_:
                    c += 1e-3
                heapq.heappush(pq, (g + c + h(ni, nj), g + c, cnt, (ni, nj), dn, key))
                cnt += 1
        return None

    # ------------------------------------------------------------------ draw
    def commit(self, net, r):
        self.draw(net, r)
        self.routes.setdefault(net, []).append(r)
        if r.wire:
            self.wires.setdefault(net, {})[r.name] = {'box': Box(r.wire[1]), 'layer': r.wire[0],
                                                     'layers': r.info.get('layers')}

    def draw(self, net, r):
        c = self.cell
        try:
            for lay, b in r.rects:
                c.rect(lay, b, net=net)
                self.touched.append((lay, b))
            for s in r.stacks:
                lo, hi, b = s[0], s[1], s[2]
                kind = s[3] if len(s) > 3 else 'stack'
                if lo == hi:
                    continue
                if kind == 'plate':
                    self._plates(net, lo, hi, b)
                else:
                    c.stack(lo, hi, b, net=net)
                    self.stackboxes.append((lo, hi, tuple(b)))
                    self.touched.append((lo, b))
                    if kind == 'land':
                        self.landings.append((hi, tuple(b)))
        except NetShort as e:
            raise RouteError('%s.%s' % (net, r.name), 'net overlap: %s' % e)
        except ValueError as e:
            raise RouteError('%s.%s' % (net, r.name), str(e))

    def _plates(self, net, lo, hi, box):
        """Via arrays lo..hi over a box (levels above M6 widened to 0.9 um, as gm.plate_stack); metals drawn by the
        strap itself."""
        m = self.metals
        a, b = m.index(lo), m.index(hi)
        mid = min(b, max(a, m.index(_layers.layer(self.rules, 'top-3'))))
        if mid > a:
            self.cell.stack(lo, m[mid], box, net=net)
        if b > mid:
            cx = (box[0] + box[2]) / 2.0
            hw = max(box[2] - box[0], 0.9) / 2.0
            self.cell.stack(m[mid], hi, (snap(cx - hw), box[1], snap(cx + hw), box[3]), net=net)

    # ------------------------------------------------------------------ pins and black boxes
    def pins(self, connect):
        for net, spec in connect.items():
            if not self.eng.when(spec.get('when')):
                continue
            n = spec.get('net', net)
            for p in spec.get('pins') or []:
                if not self.eng.when(p.get('when')):
                    continue
                name = p.get('name', n)
                if p.get('for_each'):
                    import re as _re
                    _, blk, rx = p['for_each'].split(':', 2)
                    pl = self.eng.placed[blk]
                    for port in sorted((k for k in pl.fp.ports if _re.match(rx + '$', k)), key=lambda s: -int(_re.sub(r'\D', '', s) or 0)):
                        nm = pl.inst.nets.get(port, port)
                        w = self.wires.get(nm, {}).get(p['wire'].replace('{port}', port))
                        if w is None:
                            raise RouteError(nm, 'pin wire %s missing' % p['wire'])
                        self._pin(nm, p, w)
                    continue
                if p.get('wire'):
                    w = self.wires.get(n, {}).get(p['wire'])
                    if w is None:
                        raise RouteError(n, 'pin: no routed wire %r (known: %s)' % (p['wire'], sorted(self.wires.get(n, {}))))
                    self._pin(name, p, w)
                else:
                    box = tuple(self._v(v, n) for v in p['box'])
                    self.cell.pin(name, p['layer'], box)

    def _pin(self, name, p, w):
        b = w['box']
        lay = p.get('layer') or w['layer']
        at = p.get('at', 'start')
        size = float(p.get('size', 1.0))
        if at == 'bottom':
            box = (b.x1, b.y1, b.x2, b.y1 + size)
        elif at == 'top':
            box = (b.x1, b.y2 - size, b.x2, b.y2)
        elif at == 'left':
            box = (b.x1, b.y1, b.x1 + size, b.y2)
        elif at == 'right':
            box = (b.x2 - size, b.y1, b.x2, b.y2)
        elif at == 'centre':
            cx = b.cx
            box = (cx - size / 2.0, b.y1, cx + size / 2.0, b.y2)
        else:
            raise RouteError(name, 'pin at %r' % at)
        self.cell.pin(name, lay, tuple(snap(v) for v in box))

    def stub_black_boxes(self):
        """Every port of a magnetic black box that no route touches gets metal over it (a floating tap: LVS sees the
        pin on a drawn shape)."""
        for k, p in self.eng.placed.items():
            if p.gen != 'magnetic' or p.inst is None:
                continue
            for pn, port in p.cell.ports.items():
                lay, b = port[0], p.inst.box(port[1])
                if any(l == lay and _overlap(bb, b)[0] > 0 and _overlap(bb, b)[1] > 0 for l, bb in self.touched):
                    continue
                self.cell.rect(lay, b)
                self.touched.append((lay, b))

    # ------------------------------------------------------------------ report
    def _net_report(self, net, spec, mirror_of=None):
        rs = self.routes.get(net, [])
        links = [{'link': r.name, 'strategy': r.info.get('strategy', r.strategy), 'r_ohm': round(r.r, 4),
                  **{k: v for k, v in r.info.items() if k in ('layers', 'width', 'length', 'columns', 'tries', 'path',
                                                              'violation', 'landing_merged', 'max_r', 'mirror_ends')}} for r in rs]
        worst = max([r.r for r in rs if r.strategy != 'trunk' or r.info.get('strategy') == 'trunk'] or [0.0])
        self.report[net] = {'class': spec.get('class'), 'max_r': self.net_max_r(net, spec), 'r_ohm': round(worst, 4),
                            'links': links, 'mirror_of': mirror_of}

    def leg_report(self):
        out = {}
        lens = [v['length_um'] for v in self.legs.values()]
        if lens:
            out['leg_length_um'] = max(lens)
            out['legs'] = {k: v['length_um'] for k, v in self.legs.items()}
        if self.violations:
            out['route_violations'] = list(self.violations)
        if self.r_violations:
            out['route_r_violations'] = [dict(v) for v in self.r_violations]
        return out
