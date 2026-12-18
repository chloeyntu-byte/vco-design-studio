"""GM: cross-coupled pair between two legs (drawing backend ``gm.pair_cell``).

Options: ``leg_gap`` (legs' inner edges distance), ``leg_w``, ``style`` ('AB' | 'ABBA': ABBA when the schematic splits
m even), ``left_net``, optional ``gate_strap_width`` (um, defaults to strap_width). Kind nmos / pmos and the device sizes come from the design; the plate columns, source plate,
drain / gate strap layers ("drain stack") are registry parameters ``gm.<inst>.*``.

nets: {'L': drain net on the left leg, 'R': drain net on the right leg, 'S': source, 'B': bulk} (L picks the
orientation; S / B are checked against the schematic). Canonical orientation: x = 0 the pair axis, devices on one
row at y = 0, gate straps above, drain straps and the source / bulk bus below. Ports: L / R drain nets (M9 leg
landings, role tank), source (M5 or M6 bus, role dc), bulk (M6, role dc/sub).
"""
from .. import chan, gm as _gm, pcells, rest, wiring
from ..ctx import dev  # noqa: F401
from ..geom import Port
from ..pcells import snap
from .base import Block, Footprint, register, rules, violation


@register
class GM(Block):
    name = 'gm'
    lvs = True

    def _devs(self, design, left_net=None):
        phys = self.phys_cell(design)
        L, R = _gm.drain_nets(phys, left_net)
        devs = sorted(phys['devices'], key=lambda d: d['name'])
        a = next(d for d in devs if d['nodes']['d'] == L)
        b = next(d for d in devs if d['nodes']['d'] == R)
        return phys, L, R, a, b

    def _left(self, nets):
        return (nets or {}).get('L') or self.opts.get('left_net')

    def checks(self, design, params=None):
        out = []
        with self.active(params):
            phys = self.phys_cell(design)
            if len(phys['devices']) != 2:
                return [violation('NI', self.inst, len(phys['devices']), 2, 'pair cell needs two devices')]
            _, L, R, a, b = self._devs(design, self.opts.get('left_net'))
            for k in ('kind', 'w', 'l', 'nf', 'm'):
                if a[k] != b[k]:
                    out.append(violation('NI', '%s.%s' % (self.inst, k), (a[k], b[k]), 'equal', 'A/B devices differ'))
            fp = self.estimate(design, params)
            need = fp.dims['width'] / 2.0 + 0.5
            xi = self.opts['leg_gap'] / 2.0
            if need > xi + 1e-6:
                out.append(violation('H2', self.inst, round(2 * need, 3), '<= leg gap %.2f' % (2 * xi), 'pair does not fit between the legs'))
        return out

    def _channel(self, design):
        """Wiring family of the pair's device frame (wiring.STRATEGIES): channel -> chan.pair_*."""
        a = self.phys_cell(design)['devices'][0]
        return wiring.channel([wiring.mos_role(a['kind'])], block='gm %s' % self.inst)

    def estimate(self, design, params=None, nets=None):
        with self.active(params):
            if self._channel(design):
                return chan.pair_estimate(self, design, nets)
            phys, L, R, a, b = self._devs(design, self._left(nets))
            P = self.P
            geo = pcells.mos(a['kind'], a['w'], a['nf'], a['l'])
            wbox = geo['bbox'][2] + 2.48
            n = 2 * a['m']
            total = n * wbox + (n - 1) * _gm.GAP_of(a['kind'], self.inst)
            hrf, sg, hb = P('strap_width'), P('strap_gap'), P('bus_width') / 2.0
            leg_gap, leg_w = self.opts['leg_gap'], self.opts['leg_w']
            xi, xo = leg_gap / 2.0, leg_gap / 2.0 + leg_w
            y_dn = snap(-2.77 - sg - hrf / 2)
            y_dp = _gm.drain_row(y_dn, hrf, sg, a['m'], self.opts.get('aligned_drains', False))
            y_bus = snap(y_dp - hrf / 2 - P('bus_gap') - hb)
            hgate = _gm.gate_width(self.opts.get('gate_strap_width'), hrf)
            y_gn = snap(a['w'] + 2.77 + sg + hgate / 2)
            y_gp = snap(y_gn + hgate + P('gate_band_gap'))
            ytop, ybot = y_gp + hgate / 2, y_dp - hrf / 2
            src, bulk = a['nodes']['s'], a['nodes']['b']
            xb = (-total / 2.0, total / 2.0)
            ports = {L: Port(L, self.layer('leg'), (-xo, ybot, -xi, ytop), role='tank'), R: Port(R, self.layer('leg'), (xi, ybot, xo, ytop), role='tank')}
            if src == bulk:
                ports[src] = Port(src, self.layer('local6'), (xb[0], y_bus - hb, xb[0] + 1.0, y_bus + hb), role='dc')
            else:
                ports[src] = Port(src, self.layer('local5'), (xb[0], y_bus - hb, xb[0] + 1.0, y_bus + hb), role='dc')
                ports[bulk] = Port(bulk, self.layer('local6'), (xb[1] - 1.0, y_bus - hb, xb[1], y_bus + hb), role='dc')
            for p in ports.values():
                p.rect = tuple(snap(v) for v in p.rect)
            dims = {'width': total, 'y_top': ytop, 'y_bot': y_bus - hb, 'y_bus': y_bus, 'y_dp_bot': ybot,
                    'style': 'ABBA' if a['m'] % 2 == 0 else 'AB', 'nets': (L, R), 'src': src, 'bulk': bulk}
            return Footprint((-xo, y_bus - hb, xo, ytop), ports, dims, {'est': self._est(design, total, hrf, xi)})

    def _est(self, design, total, hrf, xi):
        """Strap R from the far device edge to the leg landing (drain / gate bands), ohm."""
        r = rules()
        dl, gl = [self.layer(x) for x in self.P('drain_strap_layers')], [self.layer(x) for x in self.P('gate_strap_layers')]
        hgate = _gm.gate_width(self.opts.get('gate_strap_width'), hrf)
        span = total / 2.0 + xi
        return {'R_drain_strap_ohm': [round(rest.wire(r, lay, span, hrf), 4) for lay in dl],
                'R_gate_strap_ohm': [round(rest.wire(r, lay, span, hgate), 4) for lay in gl]}

    def build(self, ctx, design=None, params=None, nets=None):
        with self.active(params):
            design = design or ctx.phys
            phys = self.phys_cell(design)
            left = self._left(nets)
            c = (chan.pair_cell if self._channel(design) else _gm.pair_cell)(ctx, phys, self.inst, self.opts['leg_gap'], self.opts['leg_w'], self.opts.get('style', 'AB'),
                              left_net=left, gate_strap_width=self.opts.get('gate_strap_width'),
                              aligned_drains=self.opts.get('aligned_drains', False))
            L, R = c.notes['nets']
            for k, want in (('S', c.notes['src']), ('B', c.notes['bulk'])):
                if nets and nets.get(k) not in (None, want):
                    raise ValueError('%s: %s net %s given, schematic has %s' % (self.inst, k, nets[k], want))
            roles = {L: 'tank', R: 'tank', c.notes['src']: 'dc', c.notes['bulk']: 'dc'}
            hrf = self.P('strap_width')
            self.annotate(c, roles, est=self._est(design, c.notes['width'], hrf, self.opts['leg_gap'] / 2.0))
            c.meta['nets'] = {'L': L, 'R': R, 'S': c.notes['src'], 'B': c.notes['bulk']}
            return c
