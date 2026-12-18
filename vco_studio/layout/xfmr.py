"""Transformer VCOs (murphy/cmos, du/autotracking): Flux coplanar transformer as an LVS black box and
the top-level floorplan around it (template key ``transformer``; layout pack templates/<variant>.json).

Flux ``coplanar_transformer`` (winding_style symmetric_interwoven, both centre taps on) puts the
primary ports at the bottom (P2 left, P1 right), the secondary ports at the top (S1 left, S2 right),
and the taps on the vertical axis (even turn count: PCT bottom, SCT top; odd: the other way).
P1 and S1 are dotted (both windings run counter-clockwise from terminal 1 to terminal 2:
Flux ``metrics.winding_sense``; Neumann filament check in docs/LAYOUT.md). The template maps every
Flux pin to a black-box port of ``<TOP>_IND_XFMR`` (``transformer.ports``); the packaged schematic
exposes the same ports (PCT / SCT one per winding, docs/SCHEMATIC.md ``port_members``).

Floorplan (origin = transformer centre, x = 0 axis):
* one **side** per winding, a layout-only wrapper cell ``<TOP>_XSIDE_P`` / ``_XSIDE_S`` (flattened by
  Calibre like SHIELD) holding the blocks that hang on that winding's legs, from the pins outwards:
  ``spacer`` / ``tap_res`` rows, ``split_caps`` (series MIM halves, one per leg), ``caps`` (C0 pairs
  across the legs, passive.fixed_caps), ``array`` (CT_MAIN instance), ``aux`` (two mirrored CT_AUX
  instances, one per leg), ``gm`` (pair between the legs). The S side is the P side's recipe mirrored
  about y (MX), so both windings see the same leg lengths.
* ``cores`` (du): cross-coupled pairs whose drains sit on different windings, rotated 90 degrees
  left / right of the coil, fed by M9 routes from the leg ends (mirror symmetric about y = 0).
* tap link on the axis (M5, under the windings' own tap traces): ``tie`` joins PCT and SCT (MID,
  murphy); ``res`` puts the tap resistor (RREJ, du) below the bottom tap and brings the other tap down
  the axis. On the symmetry axis the differential flux picked up by the link is zero.
* services: left trunk (VDD M8 10 um, VSS M7 tied to the AP ring, bit lines M4), straps below every
  bank (M3 bits, M6 VSS/VDD), gm source buses padded with M8 and strapped to the VDD trunk or the ring.
* SHIELD: Flux PGS + AP ring (VSS) + PGS strap (M2: right to just outside the coil, down to the ring).
"""
import copy
import subprocess
import sys
import json
from pathlib import Path

from . import array, aux_bank, blocks, checks, gm, inductor, params, passive, pcells, sca
from . import layers as _layers
from .ctx import Ctx, dev, mim_params, draw_tap_resistor_rows
from .geom import union
from .pcells import snap

ROOT = Path(__file__).resolve().parents[2]

FLUX_KEYS = ('winding_style', 'inner_diameter', 'primary_width', 'secondary_width', 'primary_turns', 'secondary_turns',
             'spacing', 'coupling_gap', 'leg_length', 'terminal_gap', 'primary_center_tap', 'secondary_center_tap',
             'pgs_enabled', 'pgs_width', 'pgs_spacing', 'pgs_shape', 'pgs_extent', 'ring_enabled', 'pgs_connect_ring', 'tap_lead',
             'leg_placement', 'primary_terminal_gap', 'secondary_terminal_gap', 'leg_pair_gap', 'crossing_style', 'tap_side',
             'lateral_tap_spacing', 'tap_lead_end')
MIM_FLAVOUR_GAP = 20.5      # CTMDMY (10 um around a MIM body) of two flavours must not touch (CBM.EN.2; 10.5 left 19)
STRAP_GAP = 8.0             # gap below a bank: bit straps (M3) + VSS / VDD straps (M6)

params.module('xfmr', 'Transformer floorplan (murphy cmos, du): sides hung on each winding, cores beside the coil, left trunk.')
_D = params.declare
_D('xfmr.core_gap', 10.0, lo=2.0, hi=200.0, alias='core_gap', cat=('area', 'R', 'C'), doc='coil body to a rotated core pair (du)')
_D('xfmr.tap_res_height', 7.0, lo=2.0, hi=100.0, cat=('area',), doc='height reserved by a tap_res side item')
_D('xfmr.gm_vdd_strap', 8.0, lo=2.0, hi=12.0, cat=('R',), doc='GM_P source bus -> VDD trunk M8 strap: extra height below the bus (strap = this + 1)')
_D('xfmr.trunk_vss_width', 2.0, lo=0.5, hi=12.0, cat=('R',), doc='left VSS trunk (M7) width')
_D('xfmr.trunk_vdd_width', 10.0, lo=2.0, hi=12.0, cat=('R',), doc='left VDD trunk (M8 / M9) width')
_D('xfmr.trunk_gap', 1.0, lo=0.5, hi=10.0, cat=('DRC', 'C'), doc='VSS trunk to VDD trunk')
_D('xfmr.bitline_pitch', 0.8, lo=0.6, hi=10.0, cat=('area', 'C'), doc='pitch of the trunk bit lines (M4)')
_D('xfmr.split_cap_line_width', 1.2, lo=0.4, hi=5.0, cat=('R', 'C'), doc='split-cap internal node lines (M3 / M4) up to the pins / across the coil')


def _stderr(msg):
    print(msg, file=sys.stderr)


# ---------------------------------------------------------------------------------------- Flux

def flux_params(params):
    """Flux coplanar_transformer parameters of a template request (defaults, FLUX_KEYS only, tap_lead explicit)."""
    p = {'winding_style': 'symmetric_interwoven', 'pgs_enabled': True, 'pgs_width': 1.0, 'pgs_spacing': 3.0,
         'pgs_shape': 'octagon', 'ring_enabled': False, 'pgs_connect_ring': False, 'tap_lead': inductor.TAP_LEAD}
    p.update({k: v for k, v in params.items() if k in FLUX_KEYS})
    if 'pgs_extent' not in p:
        # PGS = the winding rings (interleaved: P + S turns; opposite: 2 x max): it must stop above the leg pins, where
        # the blocks hung on the legs start (Flux's own default reaches further)
        n = max(int(p['primary_turns']), int(p['secondary_turns']))
        rings = 2 * n if p.get('leg_placement', 'opposite') == 'opposite' else int(p['primary_turns']) + int(p['secondary_turns'])
        w = max(float(p['primary_width']), float(p['secondary_width']))
        p['pgs_extent'] = float(p['inner_diameter']) / 2 + rings * w + (rings - 1) * float(p['coupling_gap'])
    return p


def generate(params, profile, cache_dir, rules_pdk=None):
    p = flux_params(params)
    layers = params.get('layers') or _layers.coil_layers()         # an interface's Flux design layers win (contract §27.9)
    r = inductor.run_flux('coplanar_transformer', p, layers, profile, cache_dir, rules_pdk)
    if not r.get('ok'):
        raise RuntimeError('Flux rejected the transformer: %s' % inductor.flux_errors(r))
    r['request'] = {'params': p, 'model': 'coplanar_transformer', 'layers': layers,
                    'flux_revision': profile['flux']['revision']}
    return r


def polarity(flux):
    """Dot convention from Flux: sign of the circulation of P (P1->P2) and S (S1->S2)."""
    s = flux['geometry']['metrics'].get('winding_sense') or {}
    same = (s.get('P', 0) > 0) == (s.get('S', 0) > 0)
    return {'winding_sense': s, 'dotted': ['P1', 'S1'] if same else ['P1', 'S2']}


# ---------------------------------------------------------------------------------------- helpers

def pair(ctx, suffix, leg_gap, leg_w, style, left_net):
    """gm.pair_cell for any drain nets: the device whose drain is ``left_net`` goes on the left leg."""
    from . import blocks
    return blocks.GM(suffix, leg_gap=leg_gap, leg_w=leg_w, style=style).build(ctx, nets={'L': left_net})


def pair_width(ctx, suffix):
    return gm.pair_width(ctx.phys_cell(suffix), suffix)


def mim_h(d):
    return pcells.mim(d['lt'], d['wt'])['shapes']['nw'][0][1][3]


# ---------------------------------------------------------------------------------------- side

class Side(object):
    """Blocks hanging on one winding (local frame: legs at x in +-[xi, xo], pins above y = 0)."""

    def __init__(self, ctx, name, wind, left, right, xi, xo, pin_h, trunk, masters, subs, devs):
        self.ctx, self.wind, self.left, self.right = ctx, wind, left, right
        self.c = ctx.new(ctx.cellname('XSIDE_' + wind))
        self.xi, self.xo, self.pin_h, self.trunk = xi, xo, pin_h, trunk
        self.masters, self.subs, self.devs = masters, subs, devs
        self.hrf = ctx.rules['spacing']['rf_min_width']
        self.cursor = -params.get('assembly.top_gap')
        self.flag = None             # mimflag of the last MIM block (CTMDMY clearance)
        self.leg_bot = None
        self.handles = {}            # internal nets leaving the side (split caps)
        self.gms = []

    def _flavour(self, flag):
        if self.flag is not None and flag is not None and flag != self.flag:
            self.cursor = snap(self.cursor - params.get('assembly.mim_flavour_gap'))
            self.ctx.limit('%s side: MIM flavours %s / %s: %.1f um CTMDMY clearance' % (self.wind, self.flag, flag, params.get('assembly.mim_flavour_gap')))
        if flag is not None:
            self.flag = flag

    def _gap(self, g):
        self.cursor = snap(self.cursor - g)

    def spacer(self, h):
        self._gap(h)

    # ---- straps below a bank to the left trunk
    def bank_straps(self, insts):
        """insts: [(inst, master)] of CT_MAIN / CT_AUX instances on one row (same y)."""
        t, c = self.trunk, self.c
        y0 = min(i.y for i, _ in insts)
        bits = {}
        vss, vdd = [], []
        for i, m in insts:
            nodes = self.subs[i.name]['nodes']
            for port, (lay, b) in m.ports.items():
                bb = i.box(b)
                if port.startswith('B'):
                    bits.setdefault(nodes[port], []).append((bb[0] + bb[2]) / 2.0)
                elif port in ('VSS', 'N') and nodes[port] == 'VSS':
                    vss.append(bb)
                elif port == 'VDD':
                    vdd.append(bb)
        order = sorted(bits, key=lambda n: t['bits'].index(n))
        for k, net in enumerate(order):
            y = snap(y0 - 0.6 - 0.6 * k)
            xs = bits[net]
            xt = t['bits_x'][net]
            for x in xs:
                c.rect('M4', (x - 0.15, y - 0.15, x + 0.15, y0 + 0.3))
                c.via('VIA3', (x - 0.15, y - 0.15, x + 0.15, y + 0.15))
            c.rect('M3', (xt - 0.15, y - 0.15, max(xs) + 0.15, y + 0.15))
            c.via('VIA3', (xt - 0.15, y - 0.15, xt + 0.15, y + 0.15))
        yv = snap(y0 - 0.6 - 0.6 * len(order) - 0.9)
        yd = snap(yv - 1.6)
        for boxes, y, trunk_box, top_layer in ((vss, yv, t['vss'], 'M7'), (vdd, yd, t['vdd'], 'M8')):
            if not boxes:
                continue
            xr = max(b[2] for b in boxes)
            c.rect('M6', (trunk_box[0], y - 0.5, xr, y + 0.5))
            for b in boxes:
                c.rect('M7', (b[0], y - 0.5, b[2], b[1] + 0.3))
                c.via('VIA6', (b[0], y - 0.5, b[2], y + 0.5))
            c.stack('M6', top_layer, (trunk_box[0], y - 0.5, trunk_box[1], y + 0.5))
        return snap(yd - 0.5)

    # ---- blocks
    def array(self, name):
        m = self.masters['CT_MAIN']
        self._flavour(m.notes['flag'])
        y = snap(self.cursor - m.notes['height'])
        i = self.c.inst(name, m, 0.0, y)
        self.leg_bot = y
        self.cursor = snap(self.bank_straps([(i, m)]) - 1.0)
        return i

    def aux(self, names):
        m = self.masters['CT_AUX']
        self._flavour(m.notes['flag'])
        y = snap(self.cursor - m.notes['height'])
        out = []
        for n in names:
            p = self.subs[n]['nodes']['P']
            if p not in (self.left, self.right):
                raise ValueError('%s: P = %s is on neither leg (%s, %s)' % (n, p, self.left, self.right))
            out.append((self.c.inst(n, m, 0.0, y, 'R0' if p == self.left else 'MY'), m))
        self.leg_bot = y
        self.cursor = snap(self.bank_straps(out) - 1.0)
        return out

    def caps(self, names):
        ds = [self.devs[n] for n in names]
        self._flavour(ds[0]['mimflag'])
        for d in ds:
            if {d['nodes']['p'], d['nodes']['n']} != {self.left, self.right}:
                raise ValueError('%s does not span the legs %s/%s' % (d['name'], self.left, self.right))
        from . import blocks
        y = blocks.FixedCap(devices=[d['name'] for d in ds], y_top=self.cursor, xi=self.xi, xo=self.xo, hrf=None,
                            vss_x=self.trunk['vss_x'], left_net=self.left).place(self.ctx, self.c)
        self.leg_bot = y if self.leg_bot is None else min(self.leg_bot, y)
        self.cursor = snap(y - params.get('assembly.block_gap') + 1.0)

    def split_caps(self, names, xs=(8.4, 9.0), layers=('M3', 'M4'), lw=None):
        """One MIM per leg (PLUS on the leg, MINUS = internal node of a series pair): the internal node
        leaves the frame on M3 / M4 straight up to the pins (handles for the axis-crossing lines)."""
        lw = params.get('xfmr.split_cap_line_width') if lw is None else lw
        ds = [self.devs[n] for n in names]
        self._flavour(ds[0]['mimflag'])
        hm = max(mim_h(d) for d in ds)
        oy = snap(self.cursor - max(hm, self.hrf))
        c = self.c
        for d in ds:
            left = d['nodes']['p'] == self.left
            if not left and d['nodes']['p'] != self.right:
                raise ValueError('%s: PLUS %s is on neither leg' % (d['name'], d['nodes']['p']))
            wt = d['wt']
            ox = snap(-self.xi + 0.84) if left else snap(self.xi - 0.84)
            inst = c.pcell(d['name'], pcells.cell('cap'), mim_params(d), ox, oy, 'R0' if left else 'MY')
            cy = oy + mim_h(d) / 2.0
            pl, mi = inst.term('PLUS')[1], inst.term('MINUS')[1]
            sgn = -1 if left else 1
            leg = (-self.xo, -self.xi) if left else (self.xi, self.xo)
            c.rect('M8', (min(leg[0], pl[0]), cy - self.hrf / 2, max(leg[1], pl[2]), cy + self.hrf / 2))
            c.rect('M9', (leg[0], cy - self.hrf / 2, leg[1], cy + self.hrf / 2))
            c.via('VIA8', (leg[0], cy - self.hrf / 2, leg[1], cy + self.hrf / 2))
            net = d['nodes']['n']
            k = sorted(self.ctx.t['split_nets']).index(net)
            x = sgn * xs[k]
            lay = layers[k]
            if not (mi[0] + 0.4 <= x - 0.4 and x + 0.4 <= mi[2] - 0.4) and not (mi[0] <= x - 0.4 and x + 0.4 <= mi[2]):
                raise ValueError('%s: MINUS frame %s does not reach x = %.2f' % (d['name'], mi, x))
            ytop = mi[3]
            c.stack(lay, 'M8', (x - 0.4, ytop - 2.0, x + 0.4, ytop - 0.4))
            c.rect(lay, (x - lw / 2, ytop - 2.0, x + lw / 2, self.pin_h))
            self.handles[net] = (lay, x)
            # BULK ring bottom -> M6 -> VSS trunk (below the top plate: M5/M6 under CTM is not allowed)
            rb = inst.box((0.6, 0.5, wt + 2.9, 1.5))
            c.stack('M1', 'M6', (rb[0], rb[1], rb[0] + 0.9, rb[3]))
            c.rect('M6', (self.trunk['vss_x'] - 0.3, rb[1], rb[0] + 0.9, rb[3]))
            c.via('VIA6', (self.trunk['vss_x'] - 0.1, rb[1], self.trunk['vss_x'] + 0.1, rb[3]))
        self.leg_bot = oy if self.leg_bot is None else min(self.leg_bot, oy)
        self.cursor = snap(oy - 2.0)

    def gm(self, name, style):
        m = self.masters[name]
        y = snap(self.cursor - m.notes['y_top'])
        i = self.c.inst(name, m, 0.0, y)
        n = m.notes
        self.gms.append(i)
        self.leg_bot = y + n['y_dp_bot']
        bus = (i.x - n['width'] / 2.0, y + n['y_bus'] - 1.0, i.x + n['width'] / 2.0, y + n['y_bus'] + 0.1)
        # source bus: M8 over the whole bus (VIA5..VIA7 arrays), then a wide M8 strap
        self.c.stack('M6', 'M8', bus)
        if n['src'] == 'VDD':
            # 9 um M8 to the trunk (head current; 5 um over ~100 um was 0.47 of 1.09 ohm VDD -> GM_P.S)
            vs = params.get('xfmr.gm_vdd_strap')
            self.c.rect('M8', (self.trunk['vdd'][0], bus[1] - vs, bus[2], bus[3]))
            self.cursor = snap(bus[1] - vs - 2.0)
        elif n['src'] == 'VSS':
            self.gm_vss = bus     # strapped down to the ring by the top level
            self.cursor = snap(bus[1] - 2.0)
        else:
            raise ValueError('%s: source %s needs a current source (not in this floorplan)' % (name, n['src']))
        return i

    def finish(self):
        for x1, x2 in ((-self.xo, -self.xi), (self.xi, self.xo)):
            self.c.rect('M9', (x1, self.leg_bot, x2, self.pin_h))
        return self.c


# ---------------------------------------------------------------------------------------- build

@params.from_template(2)
def build(phys, rules, t, profile, cache_dir, log=None):
    log = log or _stderr
    ctx = Ctx(phys, rules, t)
    top = ctx.new(phys['top'])
    hrf = rules['spacing']['rf_min_width']
    resolved, chk = checks.plan_xfmr(phys, rules, t)
    ctx.report['checks'] = chk
    for wtxt in chk['warnings']:
        ctx.limit(wtxt)
    tt = copy.deepcopy(t['transformer'])
    tt['terminal_gap'] = resolved['terminal_gap']
    suffix, inst_name, port_map = tt.pop('cell', 'IND_XFMR'), tt.pop('instance', 'L_XFMR'), tt.pop('ports')
    from . import blocks
    ind = blocks.Magnetic(inst_name, kind='transformer', cell=suffix, request=tt, ports=port_map, profile=profile,
                          cache_dir=cache_dir).build(ctx)
    flux = ind.notes['flux']
    top.inst(inst_name, ind, 0.0, 0.0)
    E = flux['geometry']['metrics']['body_extent']
    fp = ind.notes['ports']
    ptop = phys['cells'][phys['top']]
    subs = {s['name']: s for s in ptop['subs']}
    devs = {d['name']: d for d in ptop['devices']}
    xnodes = subs[inst_name]['nodes']
    net = {f: xnodes[c] for f, c in port_map.items()}
    pol = polarity(flux)
    # legs from the Flux pins (both windings must share the leg geometry)
    p1 = fp['P1'][1]
    xi, xo = snap(p1[0]), snap(p1[2])
    for f in ('P2', 'S1', 'S2'):
        b = fp[f][1]
        if abs(abs(b[0] + b[2]) / 2 - (xi + xo) / 2) > 1e-6 or abs(b[2] - b[0] - (xo - xi)) > 1e-6:
            raise ValueError('Flux legs differ (P1 %s, %s %s): unequal winding widths are not supported' % (p1, f, b))
    lw = snap(xo - xi)
    yP, yS = snap(fp['P1'][1][1]), snap(fp['S1'][1][3])
    pin_h = snap(fp['P1'][1][3] - fp['P1'][1][1])
    sides_net = {'P': (net['P2'], net['P1']), 'S': (net['S1'], net['S2'])}
    ctx.report['transformer'] = {'flux': flux['request'], 'body_extent': E, 'leg_gap': 2 * xi, 'leg_width': lw,
                                 'port_map': port_map, 'nets': net, 'polarity': pol,
                                 'tap_sides': flux['geometry']['metrics'].get('center_tap_sides')}
    # ------------------------------------------------------------------ module masters
    masters = {}
    items = {w: t['sides'][w] for w in ('P', 'S')}
    flat = [it for w in items for it in items[w]]
    if any('array' in it for it in flat):
        a = blocks.SCA('CT_MAIN', leg_gap=2 * xi, leg_w=lw).build(ctx)
        from .floorplan import bank_mimflag
        a.notes['flag'] = bank_mimflag(ctx)
        masters['CT_MAIN'] = a
    if any('aux' in it for it in flat):
        a = blocks.SCA('CT_AUX', leg_gap=2 * xi, leg_w=lw).build(ctx)
        from .floorplan import bank_mimflag
        a.notes['flag'] = bank_mimflag(ctx, 'CT_AUX')
        masters['CT_AUX'] = a
    style = t.get('gm_style', 'AB')
    for w in ('P', 'S'):
        for it in items[w]:
            if 'gm' in it:
                masters[it['gm']] = pair(ctx, it['gm'], 2 * xi, lw, style, sides_net[w][0])
                n = masters[it['gm']].notes
                ctx.report['modules'][it['gm']] = {'style': n['style'], 'width_um': round(n['width'], 3),
                                                   'height_um': round(n['y_top'] - n['y_bot'], 3)}
    cores = {}
    for where, name in (t.get('cores') or {}).items():
        drains = sorted({d['nodes']['d'] for d in ctx.phys_cell(name)['devices']})
        top_net = next(n for n in drains if n in (sides_net['S']))     # drain on the S (upper) winding -> top
        gap_c = snap(pair_width(ctx, name) + 3.0)
        cores[where] = pair(ctx, name, gap_c, lw, style, top_net)
        n = cores[where].notes
        ctx.report['modules'][name] = {'style': n['style'], 'width_um': round(n['width'], 3),
                                       'height_um': round(n['y_top'] - n['y_bot'], 3), 'placement': where + ' core (rotated)'}
    # ------------------------------------------------------------------ left trunk
    xlefts = [m.notes['x_left'] for k, m in masters.items() if k in ('CT_MAIN', 'CT_AUX')]
    core_gap = params.get('xfmr.core_gap')
    core_left = None
    if 'left' in cores:
        n = cores['left'].notes
        core_left = -(E + core_gap) - (n['y_top'] - n['y_bot'])
    x_t = snap(min([-E - 8.0] + [x - 4.0 for x in xlefts] + ([core_left - 6.0] if core_left is not None else [])))
    bits = sorted({nd for s in ptop['subs'] for p, nd in s['nodes'].items() if p.startswith('B') and s['cell'] in
                   (ctx.cellname('CT_MAIN'), ctx.cellname('CT_AUX'))}, key=lambda b: (b.split('_')[0], -int(b.rsplit('B', 1)[1])))
    bits_x = {b: snap(x_t - params.get('xfmr.bitline_pitch') * k) for k, b in enumerate(bits)}
    xb_min = min(bits_x.values()) if bits_x else x_t
    vss = (snap(xb_min - 0.6 - params.get('xfmr.trunk_vss_width')), snap(xb_min - 0.6))
    vdd = (snap(vss[0] - params.get('xfmr.trunk_gap') - params.get('xfmr.trunk_vdd_width')), snap(vss[0] - params.get('xfmr.trunk_gap')))
    trunk = {'bits': bits, 'bits_x': bits_x, 'vss': vss, 'vdd': vdd, 'vss_x': (vss[0] + vss[1]) / 2.0}
    # ------------------------------------------------------------------ sides
    side_cells = {}
    sides = {}
    for w in ('P', 'S'):
        s = Side(ctx, w, w, sides_net[w][0], sides_net[w][1], xi, xo, pin_h, trunk, masters, subs, devs)
        for it in items[w]:
            if 'spacer' in it:
                s.spacer(it['spacer'])
            elif 'tap_res' in it:
                s.spacer(it.get('height', params.get('xfmr.tap_res_height')))
            elif 'array' in it:
                s.array(it['array'])
            elif 'aux' in it:
                s.aux(it['aux'])
            elif 'caps' in it:
                s.caps(it['caps'])
            elif 'split_caps' in it:
                s.split_caps(it['split_caps'])
            elif 'gm' in it:
                s.gm(it['gm'], style)
            else:
                raise ValueError('unknown side item %s' % it)
        side_cells[w] = s.finish()
        sides[w] = s
    iP = top.inst('XSIDE_P', side_cells['P'], 0.0, yP, 'R0')
    iS = top.inst('XSIDE_S', side_cells['S'], 0.0, yS, 'MX')
    side_inst = {'P': iP, 'S': iS}
    ctx.report['sides'] = {w: {'nets': sides_net[w], 'leg_length_um': round(-sides[w].leg_bot, 2),
                               'items': items[w]} for w in sides}
    # ------------------------------------------------------------------ cores (du): rotated pairs left / right
    core_inst = {}
    for where, c in cores.items():
        n = c.notes
        if where == 'left':        # R270: cell (x, y) -> (y, -x); cell top -> right (coil), cell left (top net) -> up
            xc = snap(-(E + core_gap) - n['y_top'])
            core_inst[where] = top.inst(c.name.split(ctx.top + '_', 1)[1], c, xc, 0.0, 'R270')
        else:                      # MYR90: cell (x, y) -> (-y, -x); cell top -> left (coil)
            xc = snap(E + core_gap + n['y_top'])
            core_inst[where] = top.inst(c.name.split(ctx.top + '_', 1)[1], c, xc, 0.0, 'MYR90')
        ci = core_inst[where]
        for leg_net, wind in ((c.notes['nets'][0], 'S'), (c.notes['nets'][1], 'P')):
            lay, bar = ci.term(leg_net)
            si = side_inst[wind]
            sl, sr = sides_net[wind]
            lx = (-xo, -xi) if leg_net == sl else (xi, xo) if leg_net == sr else None
            if lx is None:
                raise ValueError('core %s net %s is not on the %s winding' % (c.name, leg_net, wind))
            # horizontal M9 just outside the pins (local y in [-lw-1, -1]) from the leg to the core, then vertical
            yl = si.box((0, -lw - 1.0, 1, -1.0))
            xa = bar[2] - lw if where == 'left' else bar[0]
            xr = (min(lx[0], xa), max(lx[1], xa + lw))
            top.rect('M9', (xr[0], yl[1], xr[1], yl[3]))
            ylo, yhi = (min(yl[1], bar[1]), max(yl[3], bar[3]))
            top.rect('M9', (xa, ylo, xa + lw, yhi))
            if lx[1] <= xi + 1e-6 and where == 'right' or lx[0] >= -xi - 1e-6 and where == 'left':
                ctx.limit('core %s route to the %s leg crosses the other leg' % (c.name, leg_net))
        # source bus -> M8 pad, VDD -> left trunk, VSS -> ring (right)
        bb = ci.box((-n['width'] / 2.0, n['y_bus'] - 1.0, n['width'] / 2.0, n['y_bus'] + 0.1))
        top.stack('M6', 'M8', bb)
        n['_bus_box'] = bb
    # ------------------------------------------------------------------ tap link on the axis
    tap = t.get('tap_link', {'kind': 'tie'})
    pins = {f: fp[f][1] for f in ('PCT', 'SCT')}
    for f, b in pins.items():
        top.rect('M7', b)
    if tap['kind'] == 'tie':
        a, b = pins['PCT'], pins['SCT']
        lo, hi = (a, b) if a[1] < b[1] else (b, a)
        for pb in (lo, hi):
            top.stack('M5', 'M7', (pb[0] + 1.0, pb[1] + 0.5, pb[2] - 1.0, pb[3] - 0.5))
        top.rect('M5', (-0.5, lo[1] + 0.5, 0.5, hi[3] - 0.5))
    elif tap['kind'] == 'res':
        r = devs[tap['res']]
        lowf = 'PCT' if pins['PCT'][1] < 0 else 'SCT'
        highf = 'SCT' if lowf == 'PCT' else 'PCT'
        low_net, high_net = net[lowf], net[highf]
        plus_net = r['nodes']['p']
        lb, hb = pins[lowf], pins[highf]
        rl, rw = r['l'], r['w']
        y_r = snap(lb[1] - 3.5)
        x0 = snap(-(rl + 0.68) / 2.0)
        draw_tap_resistor_rows(top, r, x0, y_r)
        ends = {'MINUS': (x0 - 0.65, x0 + 0.12), 'PLUS': (x0 + rl + 0.56, x0 + rl + 1.2)}
        if r['m'] > 1:
            # Keep the via stacks clear of the coaxial M5 route when the poly body is short.
            ends['MINUS'] = (min(-3.5, ends['MINUS'][0]), ends['MINUS'][1])
            ends['PLUS'] = (ends['PLUS'][0], max(3.5, ends['PLUS'][1]))
        loc_end = 'PLUS' if plus_net == low_net else 'MINUS'
        far_end = 'MINUS' if loc_end == 'PLUS' else 'PLUS'
        for e, (a, b) in ends.items():
            top.rect('M1', (a, y_r - 0.3, b, y_r + 0.3))
        # local tap (just above): M7 from the pin down to the near end of the resistor
        la, lb_ = ends[loc_end]
        pad = (lb_ - 0.6, y_r - 0.3, lb_, y_r + 0.3) if loc_end == 'PLUS' else (la, y_r - 0.3, la + 0.6, y_r + 0.3)
        top.stack('M1', 'M7', pad)
        top.rect('M7', (min(pad[0], 1.0), y_r - 0.3, max(pad[2], 4.0) if loc_end == 'PLUS' else max(pad[2], -1.0), lb[1] + 1.0))
        # far tap: M7 -> M5 at its pin, M5 down the axis, jog to the far end
        top.stack('M5', 'M7', (hb[0] + 1.0, hb[1] + 0.5, hb[2] - 1.0, hb[3] - 0.5))
        fa, fb = ends[far_end]
        fpad = (fa, y_r - 0.3, fa + 0.6, y_r + 0.3) if far_end == 'MINUS' else (fb - 0.6, y_r - 0.3, fb, y_r + 0.3)
        top.stack('M1', 'M5', fpad)
        top.rect('M5', (-0.25, y_r - 0.2, 0.25, hb[3] - 0.5))
        top.rect('M5', (min(fpad[0], -0.25), y_r - 0.3, max(fpad[2], 0.25), y_r + 0.3))
        ctx.report['tap_link'] = {'kind': 'res', 'device': r['name'], 'near_tap': lowf, 'far_tap': highf,
                                  'far_lead_um': round(hb[3] - y_r, 1)}
    # ------------------------------------------------------------------ split-cap internal nets across the coil
    split = sorted(t.get('split_nets', []))
    for k, sn in enumerate(split):
        (layP, xP), (layS, xS) = sides['P'].handles[sn], sides['S'].handles[sn]
        yj = 2.0 if k == 0 else -2.0
        y_p = yP + pin_h
        y_s = yS - pin_h
        h = 1.5          # 3 um wide across the coil: series R of the internal node (rcannot R_access)
        top.rect(layP, (xP - h, y_p - 0.5, xP + h, yj + h))
        top.rect(layP, (min(xP, xS) - h, yj - h, max(xP, xS) + h, yj + h))
        top.rect(layP, (xS - h, yj - h, xS + h, y_s + 0.5))
    # ------------------------------------------------------------------ decap (far left, VDD strap towards the trunk)
    dec = None
    if ctx.cellname('DECAP') in phys['cells']:
        from . import blocks
        dc = blocks.Decap('DECAP').build(ctx)
        xd = snap(vdd[0] - 4.0 + dc.notes['x_left'])            # MY: local x -> xd - x; right edge = xd - x_left
        yd = snap(dc.notes['height'] / 2.0)
        dec = top.inst('DECAP', dc, xd, yd, 'MY')
        vb = dec.box(dc.ports['VDD'][1])
        top.rect('M8', (vb[0], vb[1], vdd[1], vb[3]))
    # ------------------------------------------------------------------ extents, ring, shield
    boxes = [i.bbox() for i in top.insts if i.name != inst_name] + [(-E, -E, E, E)]
    content = union(boxes + [(vdd[0], -E, vdd[1], E)])
    rw = params.get('assembly.ring_width')
    rm = params.get('assembly.ring_margin')
    ring = (snap(content[0] - rm - rw), snap(content[1] - rm - rw), snap(content[2] + rm + rw), snap(content[3] + rm + rw))
    x_pgs = snap(E + 3.0)
    sh = blocks.Shield('SHIELD', kind='xfmr', flux=flux, ring_box=ring, ring_w=rw, x_strap=x_pgs,
                       taps=[snap(ring[0] + params.get('assembly.shield_tap_offset')), snap((ring[0] + ring[2]) / 2.0), snap(ring[2] - params.get('assembly.shield_tap_offset'))]).build(ctx)
    top.inst('SHIELD', sh, 0.0, 0.0)
    rb_y = (ring[1], ring[1] + rw)
    rt_y = (ring[3] - rw, ring[3])
    # VSS trunk (M7) ring to ring, stacked to AP at both ends
    vx = trunk['vss_x']
    top.rect('M7', (vss[0], rb_y[0] + 0.5, vss[1], rt_y[1] - 0.5))
    for ry in (rb_y, rt_y):
        top.stack('M7', 'AP', (vx - 4.0, ry[0] + 0.5, vx + 4.0, ry[1] - 0.5))
    # VDD trunk (M8 10 um), bit lines (M4): between the lowest and highest strap
    ys = [b[1] for w in sides for l, b in side_inst[w].master.flat_rects(('M6', 'M8', 'M3'), 0)
          if b[0] <= vdd[1] + 1e-6]
    span = []
    for w in ('P', 'S'):
        si = side_inst[w]
        for l, b in si.master.flat_rects(('M3', 'M6', 'M8'), 0):
            if b[0] <= vdd[1] + 1e-6:
                bb = si.box(b)
                span += [bb[1], bb[3]]
    y_lo, y_hi = snap(min(span) - 1.0), snap(max(span) + 1.0)
    if dec is not None:
        y_lo, y_hi = min(y_lo, dec.bbox()[1]), max(y_hi, dec.bbox()[3])
    for w, ci in core_inst.items():
        b = ci.master.notes['_bus_box']
        y_lo, y_hi = min(y_lo, b[1]), max(y_hi, b[3])
    top.rect('M8', (vdd[0], y_lo, vdd[1], y_hi))
    # M9 on the VDD trunk (0.006 ohm/sq): the head current runs ~350 um along it (du VDD -> GM_P.S was 1.48 ohm, half
    # in the 10 um M8 trunk); nothing else uses M9 left of the cores / banks
    top.rect('M9', (vdd[0], y_lo, vdd[1], y_hi))
    top.via('VIA8', (vdd[0], y_lo, vdd[1], y_hi))
    for b, x in bits_x.items():
        top.rect('M4', (x - 0.15, y_lo, x + 0.15, y_hi))
    # gm buses: VSS -> ring (down for a side gm, right for a right core), VDD core -> trunk
    for w in ('P', 'S'):
        s, si = sides[w], side_inst[w]
        if getattr(s, 'gm_vss', None):
            bb = si.box(s.gm_vss)
            xc_, hw = (bb[0] + bb[2]) / 2.0, min(5.0, (bb[2] - bb[0]) / 2.0)
            bb = (snap(xc_ - hw), bb[1], snap(xc_ + hw), bb[3])
            ring_side = rb_y if bb[1] < 0 else rt_y
            if bb[1] < 0:
                top.rect('M8', (bb[0], ring_side[0] + 0.5, bb[2], bb[3]))
            else:
                top.rect('M8', (bb[0], bb[1], bb[2], ring_side[1] - 0.5))
            top.stack('M8', 'AP', (bb[0], ring_side[0] + 0.5, bb[2], ring_side[1] - 0.5))
    for where, ci in core_inst.items():
        n = ci.master.notes
        bb = n['_bus_box']
        yc_, hw = (bb[1] + bb[3]) / 2.0, min(5.0, (bb[3] - bb[1]) / 2.0)
        bb = (bb[0], snap(yc_ - hw), bb[2], snap(yc_ + hw))          # M8 strap <= 10 um (M8.W.2)
        if n['src'] == 'VDD':
            top.rect('M8', (vdd[0], bb[1], bb[2], bb[3]) if where == 'left' else (bb[0], bb[1], vdd[1], bb[3]))
        elif n['src'] == 'VSS':
            xr = ring[2] - rw if where == 'right' else ring[0]
            if where == 'right':
                top.rect('M8', (bb[0], bb[1], ring[2] - 0.5, bb[3]))
                top.stack('M8', 'AP', (ring[2] - rw + 0.5, bb[1], ring[2] - 0.5, bb[3]))
                # M9 under the AP ring from this landing down the right side and along the bottom to the VSS pin
                # (open path; AP alone was most of du VSS -> GM_N.S 1.36 ohm over ~670 um of ring)
                top.rect('M9', (ring[2] - rw + 0.5, rb_y[0] + 0.5, ring[2] - 0.5, bb[3]))
                top.rect('M9', (vx - 10.0, rb_y[0] + 0.5, ring[2] - 0.5, rb_y[1] - 0.5))
            else:
                top.rect('M8', (ring[0] + 0.5, bb[1], bb[2], bb[3]))
                top.stack('M8', 'AP', (ring[0] + 0.5, bb[1], ring[0] + rw - 0.5, bb[3]))
        else:
            raise ValueError('core source %s not supported' % n['src'])
    if dec is not None:      # DECAP VSS strap -> ring left side
        vb = dec.box(dec.master.ports['VSS'][1])
        top.rect('M8', (ring[0] + 0.5, vb[1] - 6.0, vb[2], vb[3]))
        top.stack('M8', 'AP', (ring[0] + 0.5, vb[1] - 6.0, ring[0] + rw - 0.5, vb[3]))
    # ------------------------------------------------------------------ pins
    for b, x in bits_x.items():
        top.pin(b, 'M4', (x - 0.15, y_lo, x + 0.15, y_lo + 1.0))
    top.pin('VDD', 'M8', (vdd[0], y_hi - 10.0, vdd[1], y_hi))
    top.pin('VSS', 'AP', (vx - 10.0, rb_y[0], vx + 10.0, rb_y[1]))
    for p in phys['ports']:
        if p in ('VDD', 'VSS') or p in bits_x:
            continue
        where = [(w, k) for w in ('P', 'S') for k, n_ in enumerate(sides_net[w]) if n_ == p]
        if where:
            w, k = where[0]
            si = side_inst[w]
            x1, x2 = ((-xo, -xi), (xi, xo))[k]
            top.pin(p, 'M9', si.box((x1, sides[w].leg_bot, x2, sides[w].leg_bot + 2.0)))
        else:
            y = snap(y_lo - 2.0)
            top.pin(p, 'M4', (vdd[0], y - 0.2, vdd[0] + 1.0, y + 0.2))
            ctx.limit('%s is an unused graph port: drawn as an isolated pin' % p)
    bb = top.bbox()
    ctx.report['top'] = {'bbox': [round(v, 3) for v in bb], 'width_um': round(bb[2] - bb[0], 2),
                         'height_um': round(bb[3] - bb[1], 2), 'leg_gap_um': round(2 * xi, 2), 'ring': ring,
                         'leg_length_um': {w: round(-sides[w].leg_bot, 2) for w in sides}}
    return ctx, top


def shield_cell(ctx, name, flux, ring_box, ring_w, x_strap, taps=(), strap_dir='down', strap=None, tap_boxes=None,
                pgs=True):
    """Flux PGS (whole) + AP ring + PGS strap (M2: hub -> right to x_strap -> down to the ring; ``strap_dir`` 'up': to
    the top ring side, for coils whose legs leave at the bottom on both windings) + ptaps. ``strap`` / ``tap_boxes``
    (engine/frame.py, local coordinates) replace the v1 strap and taps. ``pgs`` False (no PGS and no ring,
    inductor.shielded): no PGS, hub or strap; only the AP ring and taps."""
    from .inductor import _draw_strap, _draw_taps
    c = ctx.new(name)
    for poly in (flux['geometry']['polygons'] if pgs else ()):
        if poly.get('part') == 'pgs':
            c.poly(poly['layer'], [(snap(x), snap(y)) for x, y in poly['points']])
    from .blocks.shield import Ring, Tap
    x1, y1, x2, y2 = ring_box
    Ring(box=ring_box, width=ring_w).draw(c)
    if pgs:
        c.stack('M1', 'M2', (-1.0, -1.0, 1.0, 1.0))
    if strap is not None or (not pgs and tap_boxes is not None):
        if pgs:
            _draw_strap(c, strap)
        _draw_taps(c, taps, tap_boxes, y1, ring_w)
    else:
        if pgs:
            c.rect('M2', (-0.5, -0.5, x_strap + 0.5, 0.5))
            if strap_dir == 'up':
                c.rect('M2', (x_strap - 0.5, -0.5, x_strap + 0.5, y2 - 0.5))
                c.stack('M2', 'AP', (x_strap - 4.5, y2 - ring_w + 0.5, x_strap + 4.5, y2 - 0.5))
            else:
                c.rect('M2', (x_strap - 0.5, y1 + 0.5, x_strap + 0.5, 0.5))
                c.stack('M2', 'AP', (x_strap - 4.5, y1 + 0.5, x_strap + 4.5, y1 + ring_w - 0.5))
        for tx in taps:
            if pgs and abs(tx - x_strap) < 12.0:
                continue
            Tap(box=(tx - 3.0, y1 + 1.0, tx + 3.0, y1 + ring_w - 1.0),
                stack_box=(tx - 4.5, y1 + ring_w / 2 - 4.5, tx + 4.5, y1 + ring_w / 2 + 4.5)).draw(c)
    c.port('VSS', 'AP', (x1, y1, x2, y1 + ring_w))
    c.tag_net('VSS')                     # PGS, ring, strap, tap metal: all VSS (NetShort registry)
    return c
