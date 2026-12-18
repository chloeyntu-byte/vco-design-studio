"""SCA: one switched-capacitor-array generator for every bank (drawing backends sca.unit_slice / sca.array_cell,
bitbank.ctb_cell / ct_bits_cell).

    SCA('CT_MAIN', leg_gap=g, leg_w=w)                              # ended / style from the design
    SCA('CT_AUX', ended='single', style='replicate_mcap', leg_gap=g, leg_w=w, strip_x=-67.7)

Options (registry ``sca.<inst>.*`` for the layout variables):
  ended        'diff' (CP | MSW | CN between two legs, ports P N) | 'single' (CP on the left leg, N rail; mirrored partner)
  style        'replicate' (2^k identical slices per bit) | 'replicate_mcap' (one cell per bit, m = 2^k unit MIMs) |
               'scaled' (one cell per bit, one MIM strip per side)                         [default: from the design]
  mount        'between_legs' (diff) | 'leg_side' (single); per-bit banks ignore 'outer_columns' (round 2: sca.cap_columns
               columns per side, the array may run under and past the legs) | 'outer_columns' (legacy, ignored:
               each leg)
  control_side 'left_outside' (bias resistors, inverters, bit buses left of the left leg; other sides: NI)
  core_half_max  per-bit banks: budget of the array core half width (axis to the outermost cap) for sca.cap_columns auto
  leg_shift    per-bit banks: the legs sit this far right of the bank axis (number, or 'auto' = just enough to keep
               the N side's outermost cap column within ``n_reach_max`` of the leg-pair centre: the bank is placed
               ``dims['shift']`` left of its leg pair and grows outward past the left leg; Du same side). Single-ended
               banks take a number: the bank is placed that far left of the axis and its contact bars reach the left
               leg from outside (Murphy: aux banks outside the legs, beside the main bank)
  bar_wide_end per-bit MOM banks: x (seen from the leg pair) where a contact bar widened over a long caps-to-leg run
               stops (default the leg's outer edge; Murphy aux: short of the main bank's bars past the leg)
  n_reach_max  with leg_shift auto: N-side reach budget from the leg-pair centre (the neighbouring winding)
  cross_legs   per-bit MOM banks: |x| spans of foreign legs passing over the bank (the contact bar breaks there, M8
               bridge underneath; Lim: the gate legs over CT_AUX)
  strip_x      align the control-strip rail column to this x (<= the bank's own x_L): two banks whose supply rails
               must line up (aux under main) share one column
Canonical orientation: x = 0 the VCO axis, y = 0 the bank bottom, MSB on top, control strip on the left; the caller
mirrors (MY: the right-leg single bank, MX: the transformer S side).
nets: {'P': .., 'N': .., 'VDD': .., 'VSS': .., 'B<k>': ..} -> Port nets (the schematic decides them).
"""
from .. import array as _array, bitbank as _bb, chan as _chan, params as _params, pcells, sca as _sca, wiring
from ..ctx import dev
from ..geom import Port, union
from ..pcells import snap
from .base import Block, Footprint, register, violation

STYLES = ('replicate', 'replicate_mcap', 'scaled')


def inv_geom(phys_inv):
    """array.inv_cell geometry without drawing: x_left, x_right, x_out, y_in (cell origin = MN origin)."""
    mn, mp = dev(phys_inv, 'MN'), dev(phys_inv, 'MP')
    gn = pcells.mos('nmos', mn['w'], mn['nf'], mn['l'])
    gp = pcells.mos('pmos', mp['w'], mp['nf'], mp['l'])
    xp = snap(gn['bbox'][2] + 0.5 + 2.48)
    x_out = snap(xp + gp['bbox'][2] + 0.5)
    g = gn['terms']['G'][1]
    return {'x_left': -2.48, 'x_right': x_out + 0.15, 'x_out': x_out, 'y_in': _array.Y0 + (g[1] + g[3]) / 2.0}


@register
class SCA(Block):
    name = 'sca'
    lvs = True

    # ------------------------------------------------------------------ resolution
    def spec(self, design):
        top = design['top']
        bank = self.inst
        role = 'main' if bank == 'CT_MAIN' else 'aux'
        per_bit = _bb.is_bit_bank(design, top, bank)
        ended = self.opts.get('ended') or ('diff' if role == 'main' else 'single')
        style = self.opts.get('style')
        if style is None:
            style = (_bb.style_of(design, role) or 'replicate_mcap') if per_bit else 'replicate'
        mount = self.opts.get('mount') or ('between_legs' if ended == 'diff' else 'leg_side')
        if self.opts.get('outer_columns'):
            mount = 'outer_columns'
        return {'ended': ended, 'style': style, 'mount': mount, 'per_bit': per_bit,
                'control_side': self.opts.get('control_side', 'left_outside')}

    def checks(self, design, params=None):
        out = []
        with self.active(params):
            s = self.spec(design)
            if s['style'] not in STYLES:
                out.append(violation('NI', '%s.style' % self.inst, s['style'], STYLES, 'unknown bank style'))
            if s['control_side'] != 'left_outside':
                out.append(violation('NI', '%s.control_side' % self.inst, s['control_side'], 'left_outside', 'control strip side'))
            if (s['style'] != 'replicate') != s['per_bit']:
                out.append(violation('NI', '%s.style' % self.inst, s['style'], 'the schematic bank construction',
                                     'style must match the schematic (per-bit cells or replicated units)'))
            fp = self.estimate(design, params)
            if fp.dims.get('leg_gap_min') and self.opts['leg_gap'] < fp.dims['leg_gap_min'] - 1e-6:
                out.append(violation('H1' if s['ended'] == 'diff' else 'HA', self.inst, self.opts['leg_gap'],
                                     '>= %.3f' % fp.dims['leg_gap_min'], 'leg gap below the bank width'))
        return out

    # ------------------------------------------------------------------ estimate (no geometry)
    def _strip_x_L(self, x_lo, rl, phys_inv):
        P = lambda n: _params.get('sca.' + n, self.inst)
        x_r = snap(x_lo - P('resistor_offset'))
        x_sw = snap(x_r - rl - 0.605)
        ig = inv_geom(phys_inv)
        x_inv = snap(x_sw - P('inverter_gap') - ig['x_right'])
        return snap(x_inv + ig['x_left'] - P('strip_margin')), ig['y_in']

    def _mims(self, cp, ox, orient, y):
        bb = pcells.mim(cp['lt'], cp['wt'])['bbox']
        if orient == 'R0':
            return (ox + bb[0], y + bb[1], ox + bb[2], y + bb[3])
        return (ox - bb[2], y + bb[1], ox - bb[0], y + bb[3])

    @staticmethod
    def channel():
        """Wiring family of the bank devices' frames (wiring.STRATEGIES): channel -> chan.bank_* (per-bit diff banks)."""
        return wiring.channel(wiring.bank_roles(), block='sca')

    def estimate(self, design, params=None, nets=None):
        with self.active(params):
            s = self.spec(design)
            leg_gap, leg_w = self.opts['leg_gap'], self.opts['leg_w']
            if self.channel():
                self._channel_ok(s)
                return _chan.bank_estimate(self, design, s, leg_gap, leg_w, nets)
            if s['per_bit']:
                return self._estimate_bits(design, s, leg_gap, leg_w, nets)
            return self._estimate_replicate(design, s, leg_gap, leg_w, nets)

    def _ports(self, s, xbus, xv, xi, xo, height, xn, nets, shift=0.0):
        P = lambda n: _params.get('sca.' + n, self.inst)
        hw = P('bitbus_width') / 2.0
        single = s['ended'] == 'single'
        ports = {'P': Port('P', self.layer('leg'), (-xo + shift, 0.0, -xi + shift, height), role='tank')}
        if single:
            ports['N'] = Port('N', self.layer('top-2'), (xn[0], 0.0, xn[1], 0.3), role='dc')
        else:
            ports['N'] = Port('N', self.layer('leg'), (xi + shift, 0.0, xo + shift, height), role='tank')
        for b, x in xbus.items():
            ports[b] = Port(b, self.layer('metal4'), (x - hw, 0.0, x + hw, 0.3), role='ctrl')
        for net, (a, bb) in xv.items():
            ports[net] = Port(net, self.layer('top-2'), (a, 0.0, bb, 0.3), role='dc')
        for p in ports.values():
            p.rect = tuple(snap(v) for v in p.rect)
            if nets and p.name in nets:
                p.net = nets[p.name]
        return ports

    def _estimate_bits(self, design, s, leg_gap, leg_w, nets):
        """Per-bit bank (round 2): the footprint of bitbank.plan (the builder draws the same plan)."""
        P = lambda n: _params.get('sca.' + n, self.inst)
        top = design['top']
        pl = _bb.plan(design, top, self.inst, s['ended'], leg_gap, leg_w, core_max=self.opts.get('core_half_max'),
                      shift=self._shift(design, s, leg_gap, leg_w), cross_legs=self.opts.get('cross_legs'))
        xi, xo, height = pl['xi'], pl['xo'], pl['height']
        sh = pl['shift']
        bits = ['B%d' % k for k in sorted(pl['bits'])]
        x_L = pl['x_L']
        strip_x = self.opts.get('strip_x')
        x_Lc = min(x_L, strip_x) if strip_x is not None else x_L
        xbus = _sca.bus_x(x_Lc, bits, self.inst)
        x_left = min(xbus.values()) - P('bitbus_width') / 2.0
        x_right = pl['x_right']
        dg = P('dnw_gap')
        xn = (snap(-dg / 2.0 - 0.95), snap(-dg / 2.0 - 0.45)) if pl['single'] else None
        # array core (caps, switches; the cap pcells' CTMDMY marker reaches 10 um around the bodies) + control zone
        lsb, msb = pl['bits'][min(pl['bits'])], pl['bits'][max(pl['bits'])]
        out = lsb['unit']['outline']
        mark = -out[0]
        y_m = _bb.MOM_Y0 if pl['kind'] == 'mom' else snap(_array.Y0 - 2.6)
        y_lo = min(0.0, snap(y_m + out[1]))
        y_hi = max(height, snap(height - msb['H'] + y_m + (msb['rows'] - 1) * msb['pitch_m'] + msb['unit']['outline'][3]))
        boxes = [(x_left, 0.0, -xi + sh, height), (-xo + sh, 0.0, -xi + sh, height),
                 (min(pl['core_left'], snap(pl['cap_left'] - mark)), y_lo,
                  x_right if pl['single'] else max(x_right, snap(-pl['cap_left'] + mark)), y_hi)]
        if not pl['single']:
            boxes.append((xi + sh, 0.0, xo + sh, height))
        dims = {'shift': sh, 'bit_heights': {'B%d' % k: b['H'] for k, b in pl['bits'].items()}, 'cap_columns': pl['C'],
                'core_left': pl['core_left'], 'bit_width': pl['bit_width'], 'rows': len(pl['bits']),
                'height': height, 'x_L': x_Lc, 'x_L_own': x_L, 'x_left': x_left, 'xbus': xbus, 'xi': xi, 'xo': xo,
                'x_right': x_right, 'spec': s}
        if pl['kind'] == 'mom':
            y = 0.0
            bands = []
            for k in sorted(pl['bits']):
                bit = pl['bits'][k]
                unit = bit['unit']
                upper = y + _bb.MOM_Y0 + unit['plus_pad'][3]
                lower = upper - min(bit['hb'], unit['h'] - 1.6)
                bands.append((snap(lower), snap(upper)))
                y += bit['H']
            dims['contact_bands'] = bands
        if xn:
            x_ret1, x_ret2 = _sca.return_x(xn)
            boxes.append((x_ret1, 0.0, x_ret2, height))
            dims['xn'] = xn
        xv = _sca.rail_x(x_Lc, self.inst)
        return Footprint(union(boxes), self._ports(s, xbus, xv, xi, xo, height, xn, nets, sh), dims)

    def _bar_end(self, design, s, leg_gap, leg_w):
        """bar_wide_end option (x seen from the leg pair: the bank is placed shift left of it) -> canonical x."""
        v = self.opts.get('bar_wide_end')
        if v is None:
            return None
        return float(v) + self._shift(design, s, leg_gap, leg_w)

    def _shift(self, design, s, leg_gap, leg_w):
        """leg_shift option -> um (per-bit diff banks only; 0 otherwise)."""
        v = self.opts.get('leg_shift') or 0.0
        if not v or not s['per_bit']:
            return 0.0
        if v == 'auto':
            if s['ended'] != 'diff':
                return 0.0
            pl = _bb.plan(design, design['top'], self.inst, s['ended'], leg_gap, leg_w, core_max=self.opts.get('core_half_max'))
            lim = self.opts.get('n_reach_max')
            if lim is None:
                return 0.0
            return max(0.0, pcells.snap(-pl['core_left'] - float(lim)))
        return float(v)

    def _estimate_replicate(self, design, s, leg_gap, leg_w, nets):
        P = lambda n: _params.get('sca.' + n, self.inst)
        xi, xo = leg_gap / 2.0, leg_gap / 2.0 + leg_w
        top = design['top']
        cells = design['cells']
        Y0, y_m = _array.Y0, snap(_array.Y0 - 2.6)
        single = s['ended'] == 'single'
        boxes = []
        unit = cells['%s_%s' % (top, self.inst.replace('CT_', 'CTU_', 1))]
        inv = cells['%s_INV' % top]
        H = _array.unit_pitch(unit, inv, inst=self.inst)
        n = len(cells['%s_%s' % (top, self.inst)]['subs'])
        height = n * H
        bits = sorted({sb['nodes']['SW'] for sb in cells['%s_%s' % (top, self.inst)]['subs']}, key=lambda b: int(b[1:]))
        x_L, _ = self._strip_x_L(-xo, dev(unit, 'RBN')['l'], inv)
        dims = {'H': H, 'units': n, 'shift': 0.0}
        strip_x = self.opts.get('strip_x')
        x_Lc = min(x_L, strip_x) if strip_x is not None else x_L
        xbus = _sca.bus_x(x_Lc, bits, self.inst)
        x_left = min(xbus.values()) - P('bitbus_width') / 2.0
        boxes.append((x_left, 0.0, -xi, height))
        boxes.append((-xo, 0.0, -xi, height))
        if not single:
            boxes.append((xi, 0.0, xo, height))
        msw, cp = dev(unit, 'MSW'), dev(unit, 'CP')
        g = pcells.mos('nmos', msw['w'], msw['nf'], msw['l'])
        X2 = g['bbox'][2]
        wb = cp['wt'] + 3.52
        x_right, xn = None, None
        for k in range(n):
            yb = k * H
            if single:
                ox_cp = snap(-xi + 0.84)
                ox_m = snap(ox_cp + wb + P('switch_mim_gap') + 2.48)
                x_right = snap(ox_m + X2)
                xn = (snap(ox_m + X2 - 0.95), snap(ox_m + X2 - 0.45))
                boxes.append((ox_m - 2.48, yb + Y0 - 2.77, ox_m + X2, yb + Y0 + msw['w'] + 2.77))
                boxes.append(self._mims(cp, ox_cp, 'R0', yb + y_m))
                continue
            ox_m = snap(-(X2 - 2.48) / 2.0)
            ox_cp = snap(ox_m - 2.48 - P('switch_mim_gap') - wb)
            ox_cn = snap(ox_m + X2 + P('switch_mim_gap') + wb)
            boxes.append(self._mims(cp, ox_cp, 'R0', yb + y_m))
            boxes.append(self._mims(dev(unit, 'CN'), ox_cn, 'MY', yb + y_m))
            dims['leg_gap_min'] = max(dims.get('leg_gap_min', 0.0), 2 * snap(-(ox_cp - 0.84)))
        if single:
            dims['leg_gap_min'] = __import__('vco_studio.layout.aux_bank', fromlist=['x']).min_leg_gap(unit)
        xv = _sca.rail_x(x_Lc, self.inst)
        dims['rows'] = n
        dims.update({'height': height, 'x_L': x_Lc, 'x_L_own': x_L, 'x_left': x_left, 'xbus': xbus, 'xi': xi, 'xo': xo,
                     'x_right': x_right, 'spec': s})
        if xn:
            x_ret1, x_ret2 = _sca.return_x(xn)
            boxes.append((x_ret1, 0.0, x_ret2, height))
            dims['xn'] = xn
        return Footprint(union(boxes), self._ports(s, xbus, xv, xi, xo, height, xn, nets), dims)

    def _channel_ok(self, s):
        if not (s['per_bit'] and s['ended'] == 'diff' and not self.opts.get('leg_shift') and not self.opts.get('cross_legs')):
            raise pcells.DeviceFrameError('%s: channel wiring draws per-bit differential banks between straight legs '
                                          '(got %s %s%s)' % (self.inst, s['ended'], s['style'],
                                                            ', leg_shift / cross_legs' if self.opts.get('leg_shift') or self.opts.get('cross_legs') else ''))

    # ------------------------------------------------------------------ build
    def build(self, ctx, design=None, params=None, nets=None):
        with self.active(params):
            design = design or ctx.phys
            s = self.spec(design)
            if self.channel():
                self._channel_ok(s)
                c, rep = _chan.build_bank(ctx, self.opts['leg_gap'], self.opts['leg_w'], self.inst)
                rep = dict(rep, spec=dict(s))
                ctx.report['modules'][self.inst] = rep
                c.meta['report'] = rep
                roles = {'P': 'tank', 'N': 'tank', 'VDD': 'dc', 'VSS': 'dc'}
                roles.update({k: 'ctrl' for k in c.ports if k.startswith('B') and k[1:].isdigit()})
                self.annotate(c, roles, nets)
                c.meta['nets'] = nets
                c.meta['opts_full'] = dict(self.opts)
                return c
            role = 'main' if self.inst == 'CT_MAIN' else 'aux'
            if self.opts.get('style') or self.opts.get('ended') or self.opts.get('mount'):
                spec = _sca.Spec(role, s['ended'], s['style'], s['mount'], s['control_side'], s['mount'] == 'outer_columns',
                                 suffix=self.inst)
            else:                       # the design decides (bank style recorded by the plan checks / the generator)
                spec = _sca.Spec.from_design(ctx, role, outer_columns=bool(self.opts.get('outer_columns')))
                spec.suffix = self.inst
            c, rep = _sca.build(ctx, spec, self.opts['leg_gap'], self.opts['leg_w'], strip_x=self.opts.get('strip_x'),
                                core_max=self.opts.get('core_half_max'), cross_legs=self.opts.get('cross_legs'),
                                shift=self._shift(design, s, self.opts['leg_gap'], self.opts['leg_w']),
                                bar_end=self._bar_end(design, s, self.opts['leg_gap'], self.opts['leg_w']))
            c.meta['report'] = rep
            if c.meta.get('block') is None:
                roles = {'P': 'tank', 'N': 'dc' if s['ended'] == 'single' else 'tank', 'VDD': 'dc', 'VSS': 'dc'}
                roles.update({k: 'ctrl' for k in c.ports if k.startswith('B') and k[1:].isdigit()})
                self.annotate(c, roles, nets)
                c.meta['nets'] = nets
                c.meta['opts_full'] = dict(self.opts)
            return c
