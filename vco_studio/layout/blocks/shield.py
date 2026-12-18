"""Shield / Ring / Tap: the layout-only ground structures (no schematic cell, flattened by Calibre).

Ring  (flat) AP ground ring: outer box ``box``, width ``width`` (``assembly.ring_width``); port VSS = bottom side (dc).
Tap   (flat) P+ substrate tap (OD + PP + CO + M1) in ``box``, optionally stacked to AP over ``stack_box``; port VSS (tap).
Shield (cell <TOP>_SHIELD / _SHIELD_TAIL): Flux PGS + Ring + PGS strap to the ring + Taps. ``kind``:
  'tank' (PGS clipped at ``y_clip``, strap right to the ring side), 'xfmr' (whole PGS, strap to ``x_strap`` then down),
  'tail' (rotated PGS of the tail coil, strap to ``strap_to_x``, no ring). Canonical: coil centre at the origin.
"""
from .. import inductor as _ind, tail as _tail
from ..geom import Cell, Port, union
from ..pcells import snap
from .base import Block, Footprint, register


def _flat(rules, name):
    return Cell('<flat %s>' % name, rules)


@register
class Ring(Block):
    name = 'ring'
    flat = True

    def sides(self):
        x1, y1, x2, y2 = self.opts['box']
        w = self.opts['width']
        return ((x1, y1, x2, y1 + w), (x1, y2 - w, x2, y2), (x1, y1, x1 + w, y2), (x2 - w, y1, x2, y2))

    def estimate(self, design=None, params=None, nets=None):
        x1, y1, x2, y2 = self.opts['box']
        return Footprint(self.opts['box'], {'VSS': Port('VSS', self.layer('coil_ring'), self.sides()[0], 'VSS', 'dc')})

    def draw(self, parent):
        c = _flat(parent.rules, 'ring')
        for b in self.sides():
            c.rect('coil_ring', b)
        parent.merge(c)
        return c

    def build(self, ctx, design=None, params=None, nets=None):
        c = _flat(ctx.rules, 'ring')
        for b in self.sides():
            c.rect('coil_ring', b)
        c.port('VSS', 'coil_ring', self.sides()[0], role='dc')
        return c


@register
class Tap(Block):
    name = 'tap'
    flat = True

    def estimate(self, design=None, params=None, nets=None):
        x1, y1, x2, y2 = self.opts['box']
        boxes = [(x1 - 0.2, y1 - 0.2, x2 + 0.2, y2 + 0.2)] + ([self.opts['stack_box']] if self.opts.get('stack_box') else [])
        return Footprint(union(boxes), {'VSS': Port('VSS', self.layer('metal1'), self.opts['box'], 'VSS', 'tap')})

    def draw(self, parent):
        _ind.ptap(parent, self.opts['box'])
        if self.opts.get('stack_box'):
            parent.stack('metal1', self.opts.get('stack_to', 'coil_ring'), self.opts['stack_box'])
        return parent

    def build(self, ctx, design=None, params=None, nets=None):
        c = _flat(ctx.rules, 'tap')
        self.draw(c)
        c.port('VSS', 'metal1', self.opts['box'], role='tap')
        return c


@register
class Shield(Block):
    name = 'shield'

    def estimate(self, design=None, params=None, nets=None):
        kind = self.opts['kind']
        if kind in ('tank', 'xfmr'):
            box = self.opts['ring_box']
            return Footprint(box, {'VSS': Ring(box=box, width=self.opts['ring_w']).estimate().ports['VSS']}, {'kind': kind})
        if not _ind.flux_shielded(self.opts['flux']):
            return Footprint((0.0, 0.0, 0.0, 0.0), {}, {'kind': kind, 'empty': True})     # no PGS / ring: empty cell
        # tail: rotated PGS + strap stack
        f = _tail.ROT[self.opts.get('direction', 'in')]
        pts = [f(float(x), float(y)) for poly in self.opts['flux']['geometry']['polygons'] if poly.get('part') == 'pgs'
               for x, y in poly['points']]
        s = self.opts['strap_to_x']
        boxes = [(min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts)),
                 (-1.0, -1.0, 1.0, 1.0)]
        if self.opts.get('strap'):
            rects, st = self.opts['strap']
            boxes += [tuple(snap(v) for v in b) for _, b in rects] + [tuple(snap(v) for v in st[2])]
        else:
            boxes.append((s - 4.5, -4.5, s + 4.5, 4.5))
        return Footprint(union(boxes), {}, {'kind': kind})

    def build(self, ctx, design=None, params=None, nets=None):
        kind = self.opts['kind']
        name = ctx.cellname(self.inst or 'SHIELD')
        # magnetic port revision 2: PGS, hub and strap only for a magnet with PGS or a ring (decided from its parameters)
        pgs = _ind.flux_shielded(self.opts['flux'])
        if kind == 'tank':
            c = _ind.shield_cell(ctx, name, self.opts['flux'], self.opts['ring_box'], self.opts['ring_w'], self.opts['y_clip'],
                                 taps=self.opts.get('taps', ()), strap=self.opts.get('strap'), tap_boxes=self.opts.get('tap_boxes'),
                                 pgs=pgs)
        elif kind == 'xfmr':
            from .. import xfmr as _x
            c = _x.shield_cell(ctx, name, self.opts['flux'], self.opts['ring_box'], self.opts['ring_w'], self.opts['x_strap'],
                               taps=self.opts.get('taps', ()), strap_dir=self.opts.get('strap_dir', 'down'),
                               strap=self.opts.get('strap'), tap_boxes=self.opts.get('tap_boxes'), pgs=pgs)
        elif kind == 'tail':
            c = _tail.tail_shield_cell(ctx, name, self.opts['flux'], self.opts.get('direction', 'in'), self.opts['strap_to_x'],
                                     strap=self.opts.get('strap'), pgs=pgs)
        else:
            raise ValueError('shield kind %r' % kind)
        if 'VSS' in c.ports:
            c.set_role('VSS', 'dc')
        self.annotate(c)
        c.meta['opts_full'] = {k: v for k, v in self.opts.items() if k != 'flux'}
        c.notes['_flux'] = self.opts['flux']
        return c


_ = snap
