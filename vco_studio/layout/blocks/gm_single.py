"""GMSingle: a one-device core cell (Lim: GM_P = MP, d = DP, g = OUTP; GM_N = MN, d = DN, g = OUTN) whose drain lands on
one leg and whose gate lands on another leg (the cross coupling of Lim runs through the transformer, not inside a pair).

    GMSingle('GM_P', d_leg=(x1, x2), g_leg=(x1, x2)[, leg_pads='band'])

Canonical orientation: device row centred on x = 0 at y = 0 (m pcells, R0); one drain band (``gm.<inst>.drain_strap_layers``
[0], M8) below the row from the device to the drain leg landing, one gate band (``gate_strap_layers`` [0], M7) above it
to the gate leg landing (the gate band may pass under other legs: M7 under M9), source / bulk bus (M5 + M6) below the
drain band. Leg landings: M9 pads at ``d_leg`` / ``g_leg`` (cell x) over the cell height, or over the band only with
``leg_pads: 'band'`` (the legs then end at their band). The device
wiring (drain plate columns, gate fingers + plate, source riser + plate, bulk riser) follows ``gm.pair_cell`` and reads the
same registry parameters (instance scope ``gm.<inst>.*``). Ports: drain net, gate net (M9, role tank), source (= bulk,
M6 bus, role dc). dims: width, y_top, y_bot, y_bus, src, bulk, nets.
"""
from .. import gm as _gm, params as _params, pcells
from ..ctx import mos_params
from ..geom import Port
from ..pcells import snap
from .base import Block, Footprint, register, violation


def _geom(phys, inst, d_leg, g_leg):
    P = _params.scope('gm', inst)
    d = phys['devices'][0]
    geo = pcells.mos(d['kind'], d['w'], d['nf'], d['l'])
    wbox = geo['bbox'][2] + 2.48
    n = d['m']
    total = n * wbox + (n - 1) * _gm.GAP_of(d['kind'], inst)
    hrf, sg, hb = P('strap_width'), P('strap_gap'), P('bus_width') / 2.0
    y_d = snap(-2.77 - sg - hrf / 2)
    y_bus = snap(y_d - hrf / 2 - P('bus_gap') - hb)
    y_g = snap(d['w'] + 2.77 + sg + hrf / 2)
    ytop, ybot = y_g + hrf / 2, y_d - hrf / 2
    return {'d': d, 'geo': geo, 'wbox': wbox, 'n': n, 'total': total, 'hrf': hrf, 'sg': sg, 'hb': hb, 'y_d': y_d, 'y_g': y_g,
            'y_bus': y_bus, 'ytop': ytop, 'ybot': ybot, 'P': P}


def _pads(g, opts):
    """y ranges of the drain / gate leg landing pads (M9): the cell height (default) or, with option
    ``leg_pads: 'band'``, only the band height (the legs end at their band: Lim round 2, shorter leg stubs)."""
    if opts.get('leg_pads', 'cell') == 'band':
        h = g['hrf'] / 2.0
        return (snap(g['y_d'] - h), snap(g['y_d'] + h)), (snap(g['y_g'] - h), snap(g['y_g'] + h))
    return (g['ybot'], g['ytop']), (g['ybot'], g['ytop'])


@register
class GMSingle(Block):
    name = 'gm_single'
    lvs = True

    def checks(self, design, params=None):
        phys = self.phys_cell(design)
        if len(phys['devices']) != 1:
            return [violation('NI', self.inst, len(phys['devices']), 1, 'single-device core cell')]
        g = _geom(phys, self.inst, self.opts['d_leg'], self.opts['g_leg'])
        dl = self.opts['d_leg']
        if not (dl[1] <= -g['total'] / 2.0 - 0.5 or dl[0] >= g['total'] / 2.0 + 0.5):
            return [violation('H2', self.inst, g['total'], 'device row clear of the drain leg', 'device under its own leg')]
        return []

    def estimate(self, design, params=None, nets=None):
        with self.active(params):
            phys = self.phys_cell(design)
            g = _geom(phys, self.inst, self.opts['d_leg'], self.opts['g_leg'])
            d = g['d']
            dl, gl = self.opts['d_leg'], self.opts['g_leg']
            xb = (-g['total'] / 2.0, g['total'] / 2.0)
            src = d['nodes']['s']
            (dy0, dy1), (gy0, gy1) = _pads(g, self.opts)
            ports = {d['nodes']['d']: Port(d['nodes']['d'], 'M9', (dl[0], dy0, dl[1], dy1), role='tank'),
                     d['nodes']['g']: Port(d['nodes']['g'], 'M9', (gl[0], gy0, gl[1], gy1), role='tank'),
                     src: Port(src, 'M6', (xb[0], g['y_bus'] - g['hb'], xb[0] + 1.0, g['y_bus'] + g['hb']), role='dc')}
            for p in ports.values():
                p.rect = tuple(snap(v) for v in p.rect)
            x1 = min(dl[0], gl[0], xb[0])
            x2 = max(dl[1], gl[1], xb[1])
            dims = {'width': g['total'], 'y_top': g['ytop'], 'y_bot': g['y_bus'] - g['hb'], 'y_bus': g['y_bus'], 'src': src,
                    'bulk': d['nodes']['b'], 'nets': (d['nodes']['d'], d['nodes']['g'])}
            return Footprint((x1, g['y_bus'] - g['hb'], x2, g['ytop']), ports, dims)

    def build(self, ctx, design=None, params=None, nets=None):
        with self.active(params):
            design = design or ctx.phys
            phys = self.phys_cell(design)
            if len(phys['devices']) != 1 or phys['devices'][0]['nodes']['s'] != phys['devices'][0]['nodes']['b']:
                raise ValueError('%s: gm_single needs one device with bulk = source' % self.inst)
            g = _geom(phys, self.inst, self.opts['d_leg'], self.opts['g_leg'])
            d, P, hrf = g['d'], g['P'], g['hrf']
            kind = d['kind']
            cell = pcells.cell(kind)
            c = ctx.new(ctx.cellname(self.inst))
            X2 = g['geo']['bbox'][2]
            gap = _gm.GAP_of(kind, self.inst)
            x = -g['total'] / 2.0
            insts = []
            for k in range(g['n']):
                name = d['name'] if g['n'] == 1 else '%s_%d' % (d['name'], k)
                insts.append(c.pcell(name, cell, mos_params(d, d['nf']), snap(x + 2.48), 0.0, 'R0'))
                x += g['wbox'] + gap
            dlay, glay = c.layer(P('drain_strap_layers')[0]), c.layer(P('gate_strap_layers')[0])
            y_d, y_g, y_bus, hb = g['y_d'], g['y_g'], g['y_bus'], g['hb']
            gfp, gin, rclr = P('gate_finger_pitch'), P('gate_band_inset'), P('drain_riser_clear')
            xs_d, xs_g, splate = [], [], []
            for i in insts:
                tb = lambda t: i.term(t)[1]
                D, G, S = tb('D'), tb('G'), tb('S')
                ox = i.x
                bx = (ox + X2 - 1.75, ox + X2 - 1.1)
                for x0, x1 in _gm.columns(D[0], D[2]):
                    c.rect('M2', (x0, y_d - hrf / 2, x1, D[3]))
                    s1 = x1
                    if s1 - x0 > 4.45 and bx[0] - s1 < rclr - 0.05:
                        s1 = snap(bx[0] - rclr)
                    if s1 != x1:
                        c.rect('M2', (x0, y_d - hrf / 2 + 0.2, x1, y_d + hrf / 2 - 0.2))
                        c.via('VIA2', (x0, y_d - hrf / 2 + 0.2, s1, y_d + hrf / 2 - 0.2))
                        _gm.plate_stack(c, 'M3', dlay, (x0, y_d - hrf / 2 + 0.2, s1, y_d + hrf / 2 - 0.2))
                    else:
                        _gm.plate_stack(c, 'M2', dlay, (x0, y_d - hrf / 2 + 0.2, x1, y_d + hrf / 2 - 0.2))
                xs_d += [D[0] + 0.3, D[2] - 0.3]
                gw = G[2] - G[0]
                y_pl = snap(max(G[3], S[3] + _gm._wide_space(ctx.rules, gw)))
                nfg = max(2, int(gw // gfp) + 1)
                for k in range(nfg):
                    cx = snap(G[0] + 0.225 + k * (gw - 0.45) / (nfg - 1))
                    c.rect('M4', (cx - 0.225, G[1], cx + 0.225, max(y_pl, G[3])))
                    c.via('VIA3', (cx - 0.225, G[1], cx + 0.225, G[3]))
                for x0, x1 in _gm.columns(G[0], G[2]):
                    c.rect('M4', (x0, y_pl, x1, y_g + hrf / 2 - gin))
                    _gm.plate_stack(c, 'M4', glay, (x0, y_g - hrf / 2 + gin, x1, y_g + hrf / 2 - gin))
                xs_g += [G[0] + 0.3, G[2] - 0.3]
                dgap = _gm._wide_space(ctx.rules, max(D[2] - D[0], 1.6)) + 0.1
                e = min(-P('source_riser_min'), D[0] - i.x - dgap)
                xsrc = (ox - 2.45, ox + e)
                c.rect('M4', (xsrc[0], S[1], S[0] + 0.3, S[3]))
                c.via('VIA4', (xsrc[0], S[1], xsrc[1], S[3]))
                c.rect('M5', (xsrc[0], y_bus - hb, xsrc[1], S[3]))
                c.rect('M6', (xsrc[0], y_bus - hb, xsrc[1], S[1]))
                c.via('VIA5', (xsrc[0], y_bus + 1.2, xsrc[1], S[1]))
                c.via('VIA4', (S[0] + 0.3, S[1], S[2] - 0.05, S[3]))
                splate.append((min(xsrc[0], S[0]), S[1], max(xsrc[1], S[2]), S[3]))
                c.stack('M1', 'M6', (bx[0], -1.74 if kind == 'nmos' else -1.21, bx[1], -1.0))
                c.rect('M6', (bx[0], y_bus - hb, bx[1], -1.0))
            if splate and P('source_plate'):
                pb = (min(b[0] for b in splate), max(b[1] for b in splate), max(b[2] for b in splate), min(b[3] for b in splate))
                y_hi = snap(min(d['w'] + 1.2, -0.3 + P('source_plate_top')))
                for lay in ('M5', 'M6'):
                    c.rect(lay, (pb[0], -0.3, pb[2], max(y_hi, pb[3])))
                for b in splate:
                    c.via('VIA5', (b[0] + 0.05, pb[1] + 0.1, b[2] - 0.05, pb[3]))
            # bands to the legs
            dl, gl = self.opts['d_leg'], self.opts['g_leg']
            for lay, yy, xs, leg in ((dlay, y_d, xs_d, dl), (glay, y_g, xs_g, gl)):
                x1, x2 = min(leg[0], min(xs) - 0.3), max(leg[1], max(xs) + 0.3)
                c.rect(lay, (x1, yy - hrf / 2, x2, yy + hrf / 2))
                c.stack(lay, 'M9', (leg[0], yy - hrf / 2, leg[1], yy + hrf / 2))
            xb = (-g['total'] / 2.0, g['total'] / 2.0)
            c.rect('M5', (xb[0], y_bus - hb, xb[1], y_bus + hb))
            c.rect('M6', (xb[0], y_bus - hb, xb[1], y_bus + hb))
            c.via('VIA5', (xb[0] + 0.2, y_bus - hb + 0.2, xb[1] - 0.2, y_bus + hb - 0.2))
            src = d['nodes']['s']
            c.port(src, 'M6', (xb[0], y_bus - hb, xb[0] + 1.0, y_bus + hb))
            dn, gn = d['nodes']['d'], d['nodes']['g']
            for net, leg, (y0, y1) in zip((dn, gn), (dl, gl), _pads(g, self.opts)):
                c.rect('M9', (leg[0], y0, leg[1], y1))
                c.port(net, 'M9', (leg[0], y0, leg[1], y1))
            c.notes.update(y_bot=y_bus - hb, y_top=g['ytop'], y_bus=y_bus, width=g['total'], src=src, bulk=src, nets=(dn, gn),
                           bus_half=hb)
            self.annotate(c, {dn: 'tank', gn: 'tank', src: 'dc'})
            c.meta['nets'] = {'D': dn, 'G': gn, 'S': src}
            c.meta['opts_full'] = dict(self.opts)
            return c
