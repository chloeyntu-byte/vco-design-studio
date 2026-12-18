"""SourceRow, FixedCap (flat device groups), Decap and Bias (cells). Drawing backends: passive.py, tail.bias_cell.

SourceRow ``source_row.<device>.*`` -- m pcells of one current-source device in a row; canonical: R0, left edge at
  ``x0``, device origin at ``y0`` (opts, the caller's placement: a flat block is drawn where it lands); D bus M5 below,
  S bus M6 further below, G bus M4 above. Ports D (dc), S (dc), G (bias). ``cell``: the physical cell holding the device
  (default the top cell). ``copies`` [k0, k1): draw only those copies (one device split into two rows, e.g. the class_b
  cmos head source on both sides of the legs).
FixedCap ``fixed_cap.*.*`` -- MIMs across the legs stacked down from ``y_top``; PLUS strap to its leg net (``left_net``
  on the left leg), MINUS to the other leg, BULK -> M6 -> the VSS trunk at ``vss_x``. dims: ``y_next`` (lowest y used,
  the old return value).
Decap ``decap.*.*`` -- DECAP cell: VDD-VSS MIM column, ports VDD / VSS (M8 straps, dc).
Bias ``bias.*.*`` -- BIAS cell: MB row (SourceRow) above the MIM CB; ports OUT (M8), supply (M8), VDC (M4).
"""
from .. import chan as _chan, passive as _p, pcells, tail as _tail, wiring
from ..geom import Cell, Port, union
from ..pcells import snap
from .base import Block, Footprint, register


def _flat_cell(ctx, name):
    c = Cell('<flat %s>' % name, ctx.rules)
    ctx.flat.append(c)
    return c


@register
class SourceRow(Block):
    name = 'source_row'
    flat = True

    def _dev(self, design):
        cell = self.opts.get('cell')
        phys = self.top_cell(design) if not cell else self.phys_cell(design, cell)
        return next(d for d in phys['devices'] if d['name'] == self.inst)

    def estimate(self, design, params=None, nets=None):
        with self.active(params):
            d = self._dev(design)
            x0, y0 = self.opts['x0'], self.opts['y0']
            if _p._channel_mos(d['kind']):
                pl = _chan.src_row_plan(d, x0, y0, self.opts.get('copies'))
                ports = {k: Port(k, self.layer(lay), b, d['nodes'][k.lower()], 'bias' if k == 'G' else 'dc')
                         for k, (lay, b) in pl['ports'].items()}
                return Footprint(pl['box'], ports, {'y_d': pl['y_d'], 'y_s': pl['y_s'], 'y_g': pl['y_g'], 'box': pl['box']})
            geo = pcells.mos(d['kind'], d['w'], d['nf'], d['l'])
            wbox = geo['bbox'][2] + 2.48
            gap = _p.row_gap(d['kind'], d['name'])
            hb, bg, hg = self.P('bus_width') / 2.0, self.P('bus_gap'), self.P('gate_bus_width') / 2.0
            y_d = snap(y0 - 2.77 - bg - hb)
            y_s = snap(y_d - hb - bg - hb)
            y_g = snap(y0 + d['w'] + 2.77 + bg + hg)
            xl = snap(x0 + 2.48) - 2.48
            m = len(_p.copy_range(d, self.opts.get('copies')))
            xr = snap(x0 + (m - 1) * (wbox + gap) + 2.48) + geo['bbox'][2]
            ports = {'D': Port('D', self.layer('local5'), (xl, y_d - hb, xr, y_d + hb), d['nodes']['d'], 'dc'),
                     'S': Port('S', self.layer('local6'), (xl, y_s - hb, xr, y_s + hb), d['nodes']['s'], 'dc'),
                     'G': Port('G', self.layer('metal4'), (xl, y_g - hg, xr, y_g + hg), d['nodes']['g'], 'bias')}
            for p in ports.values():
                p.rect = tuple(snap(v) for v in p.rect)
            box = (xl, y_s - hb, xr, y_g + hg)
            return Footprint(box, ports, {'y_d': y_d, 'y_s': y_s, 'y_g': y_g, 'box': box})

    def build(self, ctx, design=None, params=None, nets=None):
        with self.active(params):
            design = design or ctx.phys
            d = self._dev(design)
            c = _flat_cell(ctx, self.inst)
            r = _p.src_row(c, d, self.opts['x0'], self.opts['y0'], copies=self.opts.get('copies'))
            for k, (lay, b) in r['ports'].items():
                c.port(k, lay, b, net=d['nodes'][k.lower()], role='bias' if k == 'G' else 'dc')
            c.notes['row'] = r
            self.annotate(c)
            c.meta['opts_full'] = dict(self.opts)
            return c

    def place(self, ctx, parent, design=None, params=None):
        """Build and merge into parent; returns the legacy row dict (ports, box, y_d, y_s, y_g)."""
        c = self.build(ctx, design, params)
        parent.merge(c)
        return c.notes['row']


@register
class FixedCap(Block):
    name = 'fixed_cap'
    flat = True

    def _devs(self, design):
        top = self.top_cell(design)
        names = self.opts['devices']
        by = {d['name']: d for d in top['devices']}
        # a MOM fixed cap is one device (no antiparallel `_R` half, fabrication.convert_fixed_caps): absent halves skip
        return [by[n] for n in names if n in by or not (n.endswith('_R') and by.get(n[:-2], {}).get('cap') == 'mom')]

    def _channel(self, design):
        """Wiring family of the fixed caps' frame (wiring.STRATEGIES): channel -> chan.fixed_caps*."""
        ds = self._devs(design)
        return bool(ds) and wiring.channel(sorted({wiring.cap_role(d) for d in ds}), block='fixed caps')

    def _hrf(self, rules):
        hrf = self.opts.get('hrf')
        if hrf is None or hrf == rules['spacing']['rf_min_width']:
            from .. import params
            hrf = params.get('fixed_cap.*.strap_width')
        return hrf

    def estimate(self, design, params=None, nets=None):
        from .base import rules as _rules
        from .. import params as _params
        with self.active(params):
            hrf = self._hrf(_rules())
            xi, xo, vss_x = self.opts['xi'], self.opts['xo'], self.opts['vss_x']
            left_net = self.opts.get('left_net', 'OUTP')
            y = self.opts['y_top']
            if self._channel(design):
                pl = _chan.fixed_caps_plan(self._devs(design), y, xi, xo, left_net)
                return Footprint(union(pl['boxes']) if pl['boxes'] else (0, 0, 0, 0), {}, {'y_next': pl['y_next']})
            boxes = []
            for d in self._devs(design):
                if d.get('cap') == 'mom':
                    P = _p.fixed_cap_mom_plan(d, y, xi, self.opts['xo'], vss_x, left_net)
                    boxes += P['boxes']
                    y = P['y_next']
                    continue
                g = pcells.mim(d['lt'], d['wt'])
                hm = g['shapes']['nw'][0][1][3]
                wb = d['wt'] + 3.52
                lp = d['nodes']['p'] == left_net
                oy = snap(y - max(hm, hrf) / 2.0 - hm / 2.0)
                ox = snap(-wb / 2.0) if lp else snap(wb / 2.0)
                bb = g['bbox']
                boxes.append((ox + bb[0], oy + bb[1], ox + bb[2], oy + bb[3]) if lp else (ox - bb[2], oy + bb[1], ox - bb[0], oy + bb[3]))
                cy = oy + hm / 2.0
                boxes.append((-xo, cy - hrf / 2, xo, cy + hrf / 2))
                rb0 = (ox + 0.6) if lp else (ox - d['wt'] - 2.9)
                boxes.append((vss_x - 0.3, oy + 0.5, rb0 + 0.9, oy + 1.5))
                y = snap(oy - (max(hm, hrf) - hm) / 2.0 - _params.get('fixed_cap.*.row_gap'))
            return Footprint(union(boxes), {}, {'y_next': y})

    def build(self, ctx, design=None, params=None, nets=None):
        with self.active(params):
            design = design or ctx.phys
            c = _flat_cell(ctx, 'fixed caps')
            fn = _chan.fixed_caps if self._channel(design) else None
            y = fn(c, self._devs(design), self.opts['y_top'], self.opts['xi'], self.opts['xo'],
                   left_net=self.opts.get('left_net', 'OUTP')) if fn else _p.fixed_caps(c, self._devs(design), self.opts['y_top'], self.opts['xi'], self.opts['xo'], self.opts.get('hrf'),
                              self.opts['vss_x'], left_net=self.opts.get('left_net', 'OUTP'))
            c.notes['y_next'] = y
            self.annotate(c)
            c.meta['opts_full'] = dict(self.opts)
            return c

    def place(self, ctx, parent, design=None, params=None):
        c = self.build(ctx, design, params)
        parent.merge(c)
        return c.notes['y_next']


@register
class Decap(Block):
    name = 'decap'
    lvs = True

    def _plan(self):
        """Column mode (engine/frame.decap, round 2): opts kind ('mom' | 'mim'), unit (geometry), rows."""
        return _p.decap_column_plan(self.opts.get('kind', 'mim'), self.opts['unit'], int(self.opts['rows']))

    def estimate(self, design, params=None, nets=None):
        from .. import params as _params
        if self.opts.get('rows'):
            with self.active(params):
                P = self._plan()
                ports = {'VDD': Port('VDD', self.layer('top-1'), tuple(snap(v) for v in P['vport']), role='dc'),
                         'VSS': Port('VSS', self.layer('top-1'), tuple(snap(v) for v in P['sport']), role='dc')}
                return Footprint(tuple(snap(v) for v in P['bbox']), ports,
                                 {'height': P['H'], 'x_left': P['x0'], 'x_right': P['x1'], 'rows': P['rows']})
        with self.active(params):
            devs = self.phys_cell(design)['devices']
            d0 = devs[0]
            g = pcells.mim(d0['lt'], d0['wt'])
            hm = g['shapes']['nw'][0][1][3]
            pitch = snap(hm + _params.get('decap.*.row_gap'))
            wt = d0['wt']
            xl = (-2.5 + 0.5 - _params.get('decap.*.vdd_strap_width'), -2.5 + 0.5)
            xr = (wt + 4.36, wt + 6.02 + _params.get('decap.*.vss_strap_extra'))
            n = len(devs)
            ybot = snap(-n * pitch)
            ys = [snap(-(k + 1) * pitch + 1.25) for k in range(n)]
            bb = g['bbox']
            box = union([(xl[0], ybot, xr[1], 4.0)] + [(bb[0], y + bb[1], bb[2], y + bb[3]) for y in ys])
            ports = {'VDD': Port('VDD', self.layer('top-1'), (xl[0], 1.0, xl[1], 4.0), role='dc'),
                     'VSS': Port('VSS', self.layer('top-1'), (xr[0], ybot, xr[1], ybot + 3.0), role='dc')}
            for p in ports.values():
                p.rect = tuple(snap(v) for v in p.rect)
            return Footprint(box, ports, {'height': -ybot, 'x_left': xl[0], 'x_right': xr[1]})

    def build(self, ctx, design=None, params=None, nets=None):
        if self.opts.get('rows'):
            with self.active(params):
                c = _p.decap_column(ctx, ctx.cellname(self.inst), self._plan())
                self.annotate(c, {'VDD': 'dc', 'VSS': 'dc'})
                c.meta['opts_full'] = dict(self.opts)
                return c
        with self.active(params):
            c = _p.decap_cell(ctx, ctx.phys_cell(self.inst))
            self.annotate(c, {'VDD': 'dc', 'VSS': 'dc'})
            return c


@register
class Bias(Block):
    name = 'bias'
    lvs = True

    def _devs(self, design):
        phys = self.phys_cell(design)
        mb = next(d for d in phys['devices'] if d['kind'] in ('nmos', 'pmos'))
        cb = next(d for d in phys['devices'] if d['kind'] == 'cap')
        return phys, mb, cb

    def estimate(self, design, params=None, nets=None):
        from .. import params as _params
        with self.active(params):
            phys, mb, cb = self._devs(design)
            G = _tail.cb_geom(cb, mb['nodes']['s'])
            h = G['h']
            y0 = snap(h + _params.get('bias.*.row_gap') + _tail.row_drop(mb['name']))
            row = SourceRow(mb['name'], cell=self.inst, x0=0.0, y0=y0).estimate(design)
            rb = row.dims['box']
            yd, ys = row.ports['D'].rect, row.ports['S'].rect
            xo = (-3.5 - _params.get('bias.*.out_strap_width'), -3.5)
            xs = (snap(G['mx']), snap(max(G['mx'] + 3.66, rb[2] + 2.0)))
            gap, sw = _params.get('bias.*.supply_strip_gap'), _params.get('bias.*.supply_strip_width')
            xs2 = (snap(xs[1] + gap), snap(xs[1] + gap + sw))
            bb = G['bbox']
            box = union([bb, (rb[0] - 0.0, rb[1], rb[2], rb[3]), (xo[0], 0.0, xs2[1], ys[3]), (xo[0], yd[1], xo[1], yd[3])])
            sup = mb['nodes']['s']
            gb = row.ports['G'].rect
            ports = {'OUT': Port('OUT', self.layer('top-1'), (xo[0], 0.0, xo[1], yd[3]), role='dc'),
                     sup: Port(sup, self.layer('top-1'), (xs[0], 0.0, xs2[1], 3.0), role='dc'),
                     'VDC': Port('VDC', self.layer('metal4'), (gb[0], gb[1], gb[0] + 1.0, gb[3]), role='bias')}
            for p in ports.values():
                p.rect = tuple(snap(v) for v in p.rect)
            return Footprint(box, ports, {'height': rb[3], 'cb_box': G['cb_box']})

    def build(self, ctx, design=None, params=None, nets=None):
        with self.active(params):
            name = ctx.cellname(self.inst)
            if name in ctx.cells:
                return ctx.cells[name]
            c = _tail.bias_cell(ctx, ctx.phys_cell(self.inst))
            self.annotate(c, {'OUT': 'dc', 'VDC': 'bias', c.notes['supply']: 'dc'})
            return c


@register
class SplitCap(Block):
    """SplitCap ``split_cap.*.*`` -- the Du cross-coupling capacitors (CCA / CCB). Three drawings:

    * group mode, MIM (``xi xo left_net right_net pin_h split_nets``): series MIM halves hung on one leg pair: one MIM
      per leg, PLUS strapped to its leg (M8 + M9 pad + VIA8), MINUS = the internal node of a series pair: a line
      (``split_line_layers``, one per internal net) from the MINUS frame straight up to ``pin_h`` (the Flux pin top of
      the winding, local frame of a transformer side), BULK -> M6 -> the VSS trunk at ``vss_x``. Ports: one per
      internal net (the line: role rf).
    * group mode, MOM (capacitor fixed = mom: one binding_device per cross cap, no internal node, MINUS on the other
      winding's leg): the capunit turned a quarter next to its PLUS leg (VIA7 -> M8 strap -> M8..M9 on the leg), its
      MINUS pad (M7) -> VIA7 -> M8 jog -> stack down to the line layer at the line x -> line up to ``pin_h`` (port named after the
      split net of the MIM drawing, net = the MINUS leg net); a device of the list that the MOM design does not have
      (``CCB_R``) whose base device's MINUS is one of this pair's legs gets the landing instead: line from ``pin_h`` down,
      stack to M8, M8 strap to that leg, M8..M9 on it (port = that split net). The template's crossing link joins the
      line and the landing (net = the leg net).
    * row mode (``legs`` {net: (x1, x2)} in the parent frame, or ``leg_nets`` + ``leg_x`` [x1, x2, ...] (template
      expressions), ``vss_xs``): passive.cross_row_plan, every capacitor of
      ``devices`` across any two legs in rows under ``y_top`` (MOM or MIM; MIM halves joined in their row). Ports: one
      per leg net (the landings' bounding box on that leg, role tank).

    Flat (top-level devices). ``y_next`` in dims. Canonical: drawn downwards from ``y_top`` (group mode: legs at
    +-[xi, xo])."""
    name = 'split_cap'
    flat = True

    def _devs(self, design):
        top = self.top_cell(design)
        by = {d['name']: d for d in top['devices']}
        return [by[n] for n in self.opts['devices'] if n in by]

    def _landings(self, design):
        """MOM: listed devices the design does not have (X_R) whose base X is a MOM ending on one of this pair's legs."""
        top = self.top_cell(design)
        by = {d['name']: d for d in top['devices']}
        out = []
        for n in self.opts['devices']:
            if n in by or not n.endswith('_R'):
                continue
            base = by.get(n[:-2])
            if base is None or base.get('cap') != 'mom':
                continue
            if base['nodes']['n'] in (self.opts['left_net'], self.opts['right_net']):
                out.append((n, base))
        return out

    def _legs(self):
        o = self.opts
        if o.get('legs'):
            return o['legs']
        xs = list(o['leg_x'])
        return {n: (xs[2 * k], xs[2 * k + 1]) for k, n in enumerate(o['leg_nets'])}

    def _row(self, design):
        from .. import passive as _pp
        vs = self.opts['vss_xs']
        return _pp.cross_row_plan(self._devs(design), self.opts['y_top'], self._legs(), (vs[0], vs[1]))

    def _geo(self, design):
        from .. import params
        from .base import rules as _rules
        hrf = _rules()['spacing']['rf_min_width']
        ds = self._devs(design)
        mims = [d for d in ds if d.get('cap') != 'mom']
        hm = max([pcells.mim(d['lt'], d['wt'])['shapes']['nw'][0][1][3] for d in mims] or [0.0])
        oy = snap(self.opts['y_top'] - max(hm, hrf))
        if not mims:                       # MOM only: unit bottom 1 um + the unit height below the row top
            from .capunit import cap_unit_footprint
            wm = max([cap_unit_footprint('mom', {k: d[k] for k in ('nv', 'nh', 'w', 's', 'stm', 'spm')}, {'PLUS': 'P', 'MINUS': 'M', 'BULK': 'VSS'})[0] for d in ds] or [0.0])
            oy = snap(self.opts['y_top'] - 1.0 - wm)
        xs = self.opts.get('xs') or (8.4, 9.0)
        layers = [self.layer(l) for l in (self.opts.get('layers') or ('metal3', 'metal4'))]
        lw = self.opts.get('lw') or params.get('xfmr.split_cap_line_width')
        nets = sorted(self.opts['split_nets'])
        out = []
        for d in ds:
            left = d['nodes']['p'] == self.opts['left_net']
            if not left and d['nodes']['p'] != self.opts['right_net']:
                raise ValueError('%s: PLUS %s is on neither leg' % (d['name'], d['nodes']['p']))
            if d.get('cap') == 'mom':
                sn = '%s_m' % d['name']
                if sn not in nets:
                    raise ValueError('%s: split net %s not in %s' % (d['name'], sn, nets))
                k = nets.index(sn)
            else:
                sn = d['nodes']['n']
                k = nets.index(sn)
            x = (-1 if left else 1) * xs[k]
            if d.get('cap') == 'mom':
                x = self._mom_geo(d, left, None, oy, lw)[-1]
            out.append((d, left, sn, x, layers[k]))
        for n, base in self._landings(design):
            sn = '%s_m' % base['name']
            k = nets.index(sn)
            left = base['nodes']['n'] == self.opts['left_net']
            # the mirror image of the line x of the base device in its own pair (same canonical frame)
            x = -self._mom_geo(base, not left, None, oy, lw)[-1]
            out.append(({'name': n, 'landing': True, 'nodes': {'n': base['nodes']['n']}}, left, sn, x, layers[k]))
        return oy, hrf, hm, lw, out

    def _mom_geo(self, d, left, x, oy, lw_=1.0):
        """MOM unit of the group mode: (geo, nets, w, h, ox, oy0, orient, plus pad, minus pad, bulk) next to its leg."""
        from .capunit import cap_unit_footprint
        from ..geom import xform_box
        geo = {k: d[k] for k in ('nv', 'nh', 'w', 's', 'stm', 'spm')}
        nets = {'PLUS': d['nodes']['p'], 'MINUS': d['nodes']['n'], 'BULK': d['nodes'].get('b', 'VSS')}
        w, h, terms = cap_unit_footprint('mom', geo, nets)
        xi = self.opts['xi']
        yb = oy                                                # unit y range oy .. oy + w
        if left:                                               # R90: PLUS left, at the left leg
            orient, ox, oy0 = 'R90', snap(-xi + 1.5 + h), yb
        else:                                                  # R270: PLUS right
            orient, ox, oy0 = 'R270', snap(xi - 1.5 - h), snap(yb + w)
        T = lambda bb: tuple(snap(v) for v in xform_box(bb, ox, oy0, orient))
        ub = T((0.0, 0.0, w, h))
        xl = snap(ub[2] + 1.0 + lw_ / 2.0) if left else snap(ub[0] - 1.0 - lw_ / 2.0)      # line just past the MINUS pad
        return geo, nets, w, h, ox, oy0, orient, T(terms['PLUS'][1]), T(terms['MINUS'][1]), T(terms['BULK'][1]), ub, xl

    def _y_next(self, design, oy):
        return snap(oy - 3.0) if all(d.get('cap') == 'mom' for d in self._devs(design)) else snap(oy - 2.0)

    def estimate(self, design, params=None, nets=None):
        with self.active(params):
            if self.opts.get('legs') or self.opts.get('leg_nets'):
                R = self._row(design)
                ports = {n: Port(n, self.layer('leg'), b, n, 'tank') for n, b in R['ports'].items()}
                ys = [b[1] for b in R['boxes']] + [R['y_next']]
                bb = union(R['boxes']) if R['boxes'] else (0.0, R['y_next'], 0.0, self.opts['y_top'])
                return Footprint((bb[0], min(ys), bb[2], self.opts['y_top']), ports, {'y_next': R['y_next'], 'rows': R['rows']})
            oy, hrf, hm, lw, items = self._geo(design)
            xi, xo = self.opts['xi'], self.opts['xo']
            ports = {}
            boxes = [(-xo, oy, xo, self.opts['y_top'])]
            for d, left, net, x, lay in items:
                if d.get('landing'):
                    yl = snap(oy + 0.5)
                    ports[net] = Port(net, lay, (snap(x - lw / 2), yl, snap(x + lw / 2), self.opts['pin_h']), d['nodes']['n'], 'rf')
                    boxes.append(ports[net].rect)
                    continue
                if d.get('cap') == 'mom':
                    g = self._mom_geo(d, left, x, oy, lw)
                    boxes.append(g[-2])
                    boxes.append((min(self.opts['vss_x'] - 0.3, g[-2][0]), snap(oy - 2.0), max(self.opts['vss_x'] + 0.3, g[-2][2]), snap(oy - 1.0)))
                    ports[net] = Port(net, lay, (snap(x - lw / 2), snap(g[8][1]), snap(x + lw / 2), self.opts['pin_h']), d['nodes']['n'], 'rf')
                    boxes.append(ports[net].rect)
                    continue
                g = pcells.mim(d['lt'], d['wt'])
                ox = snap(-xi + 0.84) if left else snap(xi - 0.84)
                bb = g['bbox']
                boxes.append((ox + bb[0], oy + bb[1], ox + bb[2], oy + bb[3]) if left else (ox - bb[2], oy + bb[1], ox - bb[0], oy + bb[3]))
                mi_top = oy + g['terms']['MINUS'][1][3]
                ports[net] = Port(net, lay, (snap(x - lw / 2), snap(mi_top - 2.0), snap(x + lw / 2), self.opts['pin_h']), net, 'rf')
                boxes.append(ports[net].rect)
                wt = d['wt']
                rb0 = (ox + 0.6) if left else (ox - wt - 2.9)
                boxes.append((self.opts['vss_x'] - 0.3, oy + 0.5, rb0 + 0.9, oy + 1.5))     # BULK -> M6 -> VSS trunk
            return Footprint(union(boxes), ports, {'y_next': self._y_next(design, oy), 'oy': oy})

    def build(self, ctx, design=None, params=None, nets=None):
        from ..ctx import mim_params
        with self.active(params):
            design = design or ctx.phys
            c = _flat_cell(ctx, 'split caps')
            if self.opts.get('legs') or self.opts.get('leg_nets'):
                from .. import passive as _pp
                R = self._row(design)
                _pp.cross_row_draw(c, R)
                for n, b in R['ports'].items():
                    c.port(n, 'leg', b, net=n, role='tank')
                c.notes['y_next'] = R['y_next']
                c.notes['rows'] = R['rows']
                self.annotate(c)
                c.meta['opts_full'] = dict(self.opts)
                return c
            oy, hrf, hm, lw, items = self._geo(design)
            xi, xo, pin_h, vss_x = self.opts['xi'], self.opts['xo'], self.opts['pin_h'], self.opts['vss_x']
            for d, left, net, x, lay in items:
                if d.get('landing'):
                    # landing of the other pair's MOM MINUS on this pair's leg: line down to oy, stack to M8, M8 to the leg
                    n_ = d['nodes']['n']
                    yl = snap(oy + 0.5)
                    leg = (-xo, -xi) if left else (xi, xo)
                    c.rect(lay, (x - lw / 2, yl, x + lw / 2, pin_h))
                    c.stack(lay, 'top-1', (x - 0.4, yl, x + 0.4, yl + 1.6))
                    c.rect('top-1', (min(leg[0], x - 0.4), yl, max(leg[1], x + 0.4), yl + 1.6))
                    c.stack('top-1', 'leg', (leg[0], yl, leg[1], yl + 1.6))
                    c.port(net, lay, (x - lw / 2, yl, x + lw / 2, pin_h), net=n_, role='rf')
                    continue
                if d.get('cap') == 'mom':
                    from .capunit import cap_unit

                    class _K(object):
                        rules = ctx.rules
                        top = 'FIX'
                    geo, nets_, w, h, ox, oy0, orient, pp, mp, bp, ub, _ = self._mom_geo(d, left, x, oy, lw)
                    u = cap_unit(_K, 'mom', dict(geo, name=d['name']), nets_)
                    u.name = 'FIXCAP_%s_%s' % (d['name'], u.name)
                    c.inst(d['name'], u, ox, oy0, orient)
                    leg = (-xo, -xi) if left else (xi, xo)
                    # PLUS pad -> M8 strap -> leg (M8..M9)
                    c.stack('top-2', 'top-1', pp)
                    c.rect('top-1', (min(leg[0], pp[0]), pp[1], max(leg[1], pp[2]), pp[3]))
                    c.stack('top-1', 'leg', (leg[0], pp[1], leg[1], pp[3]))
                    # MINUS pad -> VIA7 -> M8 jog to the line x -> stack down to the line layer -> line up to the pins
                    # (an M7 jog merged with the pad would face the MOM body 0.3 um away: M7.S.3)
                    jy = (mp[1], mp[3])
                    c.stack('top-2', 'top-1', mp)
                    c.rect('top-1', (min(mp[0], x - 0.4), jy[0], max(mp[2], x + 0.4), jy[1]))
                    c.stack(lay, 'top-1', (x - 0.4, jy[0], x + 0.4, jy[1]))
                    c.rect(lay, (x - lw / 2, jy[0], x + lw / 2, pin_h))
                    c.port(net, lay, (x - lw / 2, jy[0], x + lw / 2, pin_h), net=d['nodes']['n'], role='rf')
                    # BULK: M1 bar down below the unit -> M1..M6 -> M6 to the VSS trunk
                    yl = snap(oy - 2.0)
                    c.rect('metal1', (bp[0], yl, bp[2], bp[3]))
                    bx = (min(bp[0], bp[2] - 0.4), yl, max(bp[2], bp[0] + 0.4), yl + 1.0)
                    c.stack('metal1', 'local6', bx)
                    c.rect('local6', (min(vss_x - 0.3, bx[0]), yl, max(vss_x + 0.3, bx[2]), yl + 1.0))
                    c.via('via_top-2', (vss_x - 0.1, yl, vss_x + 0.1, yl + 1.0))
                    continue
                wt = d['wt']
                ox = snap(-xi + 0.84) if left else snap(xi - 0.84)
                inst = c.pcell(d['name'], pcells.cell('cap'), mim_params(d), ox, oy, 'R0' if left else 'MY')
                cy = oy + pcells.mim(d['lt'], d['wt'])['shapes']['nw'][0][1][3] / 2.0
                pl, mi = inst.term('PLUS')[1], inst.term('MINUS')[1]
                leg = (-xo, -xi) if left else (xi, xo)
                c.rect('top-1', (min(leg[0], pl[0]), cy - hrf / 2, max(leg[1], pl[2]), cy + hrf / 2))
                c.rect('leg', (leg[0], cy - hrf / 2, leg[1], cy + hrf / 2))
                c.via('via_top', (leg[0], cy - hrf / 2, leg[1], cy + hrf / 2))
                if not (mi[0] + 0.4 <= x - 0.4 and x + 0.4 <= mi[2] - 0.4) and not (mi[0] <= x - 0.4 and x + 0.4 <= mi[2]):
                    raise ValueError('%s: MINUS frame %s does not reach x = %.2f' % (d['name'], mi, x))
                ytop = mi[3]
                c.stack(lay, 'top-1', (x - 0.4, ytop - 2.0, x + 0.4, ytop - 0.4))
                c.rect(lay, (x - lw / 2, ytop - 2.0, x + lw / 2, pin_h))
                c.port(net, lay, (x - lw / 2, ytop - 2.0, x + lw / 2, pin_h), net=net, role='rf')
                rb = inst.box((0.6, 0.5, wt + 2.9, 1.5))
                c.stack('metal1', 'local6', (rb[0], rb[1], rb[0] + 0.9, rb[3]))
                c.rect('local6', (vss_x - 0.3, rb[1], rb[0] + 0.9, rb[3]))
                c.via('via_top-2', (vss_x - 0.1, rb[1], vss_x + 0.1, rb[3]))
            c.notes['y_next'] = self._y_next(design, oy)
            self.annotate(c)
            c.meta['opts_full'] = dict(self.opts)
            return c
