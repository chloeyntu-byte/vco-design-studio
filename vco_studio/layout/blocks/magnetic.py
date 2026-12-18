"""Magnetic: Flux adapter, one black box for the differential tank inductor, the tail inductor and the transformer.

    Magnetic('L_TANK', kind='inductor', cell='IND_TANK', request={...Flux params...}, ports={'L1': 'P', 'L2': 'N', 'CTAP': 'CT'},
             profile=..., cache_dir=...)
    Magnetic('L_XFMR', kind='transformer', cell='IND_XFMR', request={...}, ports={'P1': 'OUTN', ..., 'PCT': 'PCT', 'SCT': 'SCT'})
    Magnetic('L_TAIL', kind='tail', cell='IND_TAIL', request={...}, ports={'L1': 'P', 'L2': 'N'}, direction='in')

Flux is called through its public API (Flux docs/FLUX_API.md: ``flux_api.catalog / check / generate / leg_gap_range``)
in a child interpreter on the shared source cache (``inductor.flux_call``: one git-archive copy per Flux revision in
``cache_dir``, the live tree is never written; results memoised per request).

build(): ``flux_api.generate`` (geometry + pins), writes the winding parts into the LVS black-box cell and maps every Flux
pin (name / net / layer / bbox / access_direction / terminal) to a Port: leads L1 / L2 / P1 / P2 / S1 / S2 -> role
tank, taps CTAP / PCT / SCT -> role dc (the tap net of the schematic). The Flux result is kept in ``cell.notes['flux']``
for the shield and the plugins. Canonical orientation: Flux native; the tail coil is rotated to ``direction``.

estimate(): no geometry. With ``flux=<a previous Flux result>`` in the options the ports are read from it. Otherwise
(profile + cache_dir given) ``flux_api.check`` (options, combination, ranges), ``generate`` without geometry (exact pins,
bounds, ``leg_gaps``), ``leg_gap_range`` (allowed gap per winding, transformers) and the ``catalog`` row of the
combination (port layout, TAP lead options, per-winding gaps): ``exact`` True, dims ``pins`` / ``leg_gaps`` /
``leg_gap_range`` / ``catalog`` / ``tap_lead_resolved``. A rejected design raises :class:`FluxRejected` (codes, messages,
``allowed_range``). Without Flux (no profile: unit tests) only the differential inductor has its exact closed form
(E = D/2 + n w + (n - 1) s, leads at +-terminal_gap/2 right below the body, tap above); transformer / tail estimates
need Flux.

Request keys passed to Flux (transformer, xfmr.FLUX_KEYS): ``leg_placement`` (opposite | same_side_paired |
same_side_nested), ``primary_terminal_gap`` / ``secondary_terminal_gap`` (lower bounds: Flux draws them exactly or
refuses with ``leg_gap_infeasible``; the drawn gap is ``leg_gaps.<winding>.gap``), ``leg_pair_gap``, ``tap_lead`` (the
existing templates pass ``routed`` explicitly; ``auto`` / ``none`` give an ``internal`` pin on the TAP stack that the
top level routes), ``tap_side``, ``crossing_style``.
"""
from .. import inductor as _ind, params as _params, tail as _tail
from .. import layers as _layers
from ..geom import Port, union
from ..pcells import snap
from .base import Block, Footprint, register

TAPS = ('CTAP', 'PCT', 'SCT')


class FluxRejected(RuntimeError):
    """Flux refused a request (check / generate errors); ``errors``: [{code, message, fields, allowed_range}]."""

    def __init__(self, what, errors):
        self.errors = errors
        RuntimeError.__init__(self, 'Flux rejected %s: %s' % (what, '; '.join(_ind.flux_errors({'errors': errors}))))


def _role(flux_pin):
    if flux_pin in TAPS:
        return 'dc'
    if flux_pin.startswith('GND'):
        return 'sub'
    return 'tank'


def _turn_class(p, s):
    if p == s:
        return '1:1' if p == 1 else 'N:N'
    return '|dN|=1' if abs(p - s) == 1 else '|dN|>=2'


def catalog_row(cat, model, params):
    """The catalog combination row of a coplanar transformer request (allowed, reason, port layout, TAP options ...)."""
    st = next((x for x in cat.get('structures', []) if x.get('id') == model), None)
    if st is None or model != 'coplanar_transformer':
        return None
    pt, sn = int(params.get('primary_turns', 1)), int(params.get('secondary_turns', 1))
    ws = params.get('winding_style', 'symmetric_interwoven')
    lp = params.get('leg_placement') or ('opposite' if pt == sn else 'same_side_nested')
    cs = params.get('crossing_style', 'cross')
    tc = _turn_class(pt, sn)
    for row in st.get('combinations', []):
        if (row.get('winding_style'), row.get('leg_placement'), row.get('turns')) == (ws, lp, tc) and \
                row.get('crossing_style', cs) in (cs, None):
            keep = ('allowed', 'reason', 'port_layout', 'center_taps', 'symmetry', 'recommended', 'leg_gap_clear',
                    'per_winding_leg_gap', 'tap_metal', 'leg_layout')
            out = {k: row.get(k) for k in keep if k in row}
            out['tap_lead_options'] = sorted((row.get('tap_lead_options') or {}).keys()) if isinstance(
                row.get('tap_lead_options'), dict) else row.get('tap_lead_options')
            out['key'] = {'winding_style': ws, 'leg_placement': lp, 'crossing_style': cs, 'turns': tc}
            return out
    return {'allowed': False, 'reason': 'no catalog row', 'key': {'winding_style': ws, 'leg_placement': lp, 'turns': tc}}


@register
class Magnetic(Block):
    name = 'magnetic'
    lvs = False            # LVS BOX BLACK

    def P(self, pname):
        return _params.get('magnetic.%s.%s' % ({'inductor': 'tank', 'transformer': 'xfmr'}.get(self.opts['kind'], self.opts['kind']), pname))

    # ------------------------------------------------------------------ Flux
    def move(self):
        """Orientation move of the coil inside its cell (contract §27.5: a structure switch keeps every main port on
        its side and in its order by turning the new structure's native geometry; request ``orient_move``)."""
        return (self.opts.get('request') or {}).get('orient_move') or 'R0'

    def run_flux(self):
        from .. import passive_class
        kind = self.opts['kind']
        rq = self.opts['request']
        if rq.get('flux_design'):
            # contract §27 (generic): a full Flux design of any registered structure, drawn exactly as given
            d = self.flux_design()
            r = _ind.run_flux(d['model'], d['parameters'], d.get('layers'), self.opts['profile'], self.opts['cache_dir'])
            if not r.get('ok'):
                raise FluxRejected(self.inst or kind, r.get('errors', []))
            r['request'] = {'params': d['parameters'], 'model': d['model'], 'layers': d.get('layers'),
                            'ports': rq.get('ports') or self.opts.get('ports'), 'flux_revision': self.opts['profile']['flux']['revision'],
                            'flux_design': True}
        elif kind == 'transformer':
            from .. import xfmr as _x
            r = _x.generate(rq, self.opts['profile'], self.opts['cache_dir'])
        else:
            r = _ind.generate(rq, self.opts['profile'], self.opts['cache_dir'])
        if self.move() != 'R0':
            r = passive_class.orient_flux(r, self.move())
            r['request']['orient_move'] = self.move()
        return r

    def flux_design(self):
        """{model, parameters, layers} of the request, exactly as build() sends it to Flux."""
        rq = self.opts['request']
        if rq.get('flux_design'):
            import copy as _copy
            d = rq['flux_design']
            return {'model': d['model'], 'parameters': _copy.deepcopy(d['parameters']), 'layers': _copy.deepcopy(d.get('layers'))}
        if self.opts['kind'] == 'transformer':
            from .. import xfmr as _x
            return {'model': 'coplanar_transformer', 'parameters': _x.flux_params(rq), 'layers': rq.get('layers') or _layers.coil_layers()}
        p, fparams = _ind.flux_params(rq)
        return {'model': p['model'], 'parameters': fparams, 'layers': p['layers']}

    def flux_query(self):
        """check (no technology), generate (no geometry), leg_gap_range (transformers) and the catalog row of the
        request; None without a Flux profile. Raises FluxRejected."""
        prof, cache = self.opts.get('profile'), self.opts.get('cache_dir')
        if not prof or not cache or not (prof.get('flux') or {}).get('source'):
            return None
        kind = self.opts['kind']
        d = self.flux_design()
        ops = ['check', 'generate']
        if self.opts.get('gap_range', kind == 'transformer'):
            ops.append('leg_gap_range')
        if d['model'] == 'coplanar_transformer':
            ops.append('catalog')
        r = _ind.flux_call(ops, d, prof, cache, geometry=False)
        if not r['check'].get('ok'):
            raise FluxRejected(self.inst or kind, r['check'].get('errors', []))
        if not r['generate'].get('ok'):
            raise FluxRejected(self.inst or kind, r['generate'].get('errors', []))
        if self.move() != 'R0':
            from .. import passive_class
            r['generate'] = passive_class.orient_flux(r['generate'], self.move())
        out = {'generate': r['generate'], 'check': r['check']}
        if 'leg_gap_range' in r:
            out['leg_gap_range'] = r['leg_gap_range'].get('ranges')
        if 'catalog' in r:
            out['catalog'] = catalog_row(r['catalog'], d['model'], d['parameters'])
        return out

    def build(self, ctx, design=None, params=None, nets=None):
        with self.active(params):
            kind = self.opts['kind']
            flux = self.opts.get('flux') or self.run_flux()
            pmap = self.opts['ports']
            name = ctx.cellname(self.opts.get('cell', 'IND_TANK'))
            if kind == 'tail':
                c = _tail.ind_tail_cell(ctx, name, flux, pmap, self.opts.get('direction', 'in'))
            else:
                c = _ind.ind_cell(ctx, name, flux, pmap)
            for fp, cp in pmap.items():
                if cp in c.ports:
                    c.set_role(cp, _role(fp), (nets or {}).get(cp))
            c.notes['flux'] = flux
            c.notes['orient_move'] = self.move()
            c.notes['flux_pins'] = {p['name']: {k: p.get(k) for k in ('net', 'layer', 'bbox', 'access_direction', 'terminal', 'winding')}
                                    for p in flux.get('pins') or []}
            self.annotate(c)
            c.meta['flux_request'] = flux.get('request')
            c.meta['opts_full'] = {k: v for k, v in self.opts.items() if k in ('kind', 'cell', 'request', 'ports', 'direction')}
            return c

    # ------------------------------------------------------------------ estimate
    def _rot(self):
        return _tail.ROT[self.opts.get('direction', 'in')] if self.opts['kind'] == 'tail' else (lambda x, y: (x, y))

    def _from_pins(self, pins, E, extra=None):
        f = self._rot()
        pmap = self.opts['ports']

        def box(pts):
            q = [f(float(x), float(y)) for x, y in pts]
            return (min(a for a, _ in q), min(b for _, b in q), max(a for a, _ in q), max(b for _, b in q))
        ports = {}
        for p in pins:
            if p['name'] in pmap and pmap[p['name']] not in ports:
                ports[pmap[p['name']]] = Port(pmap[p['name']], p['layer'], tuple(snap(v) for v in box(p['bbox'])),
                                              role=_role(p['name']), dir=p.get('access_direction') or 'inout')
        dims = {'body_extent': E, 'exact': True}
        dims.update(extra or {})
        return Footprint(union([(-E, -E, E, E)] + [p.rect for p in ports.values()]), ports, dims)

    def estimate(self, design=None, params=None, nets=None):
        kind = self.opts['kind']
        flux = self.opts.get('flux')
        if flux:
            m = flux['geometry']['metrics']
            extra = {k: v for k, v in (('leg_gaps', flux.get('leg_gaps')), ('tap_lead_resolved', m.get('tap_lead_resolved')),
                                        ('bounds', flux.get('bounds') or flux['geometry'].get('bounds'))) if v is not None}
            return self._from_pins(flux.get('pins') or flux['geometry']['ports'], m['body_extent'], extra)
        q = self.flux_query()
        if q is not None:
            g = q['generate']
            m = g.get('metrics') or {}
            extra = {'source': 'flux_api', 'pins': [{k: p.get(k) for k in ('name', 'layer', 'access_direction', 'terminal')}
                                                     for p in g.get('pins', [])],
                     'leg_gaps': g.get('leg_gaps'), 'tap_lead_resolved': m.get('tap_lead_resolved'), 'bounds': g.get('bounds'),
                     'structure_options': g.get('structure_options'), 'warnings': [w.get('code') for w in g.get('warnings', [])]}
            for k in ('leg_gap_range', 'catalog'):
                if k in q:
                    extra[k] = q[k]
            gaps = {w: v.get('gap') for w, v in (g.get('leg_gaps') or {}).items()}
            if gaps:
                extra['leg_gap'] = gaps.get('P', gaps.get('L'))
                extra['leg_gap_by_winding'] = gaps
            return self._from_pins(g.get('pins', []), m['body_extent'], extra)
        if kind != 'inductor':
            raise FluxRejected(self.inst or kind, [{'code': 'flux_unavailable', 'message':
                               '%s estimate needs Flux (layout profile flux.source / cache_dir)' % kind}])
        # differential inductor without Flux: exact closed form (no lead offset: the leads leave the body edge)
        rq = dict(_ind.DEFAULT)
        rq.update(self.opts['request'])
        pmap = self.opts['ports']
        ll, tg = float(rq.get('leg_length', 5.0)), float(rq.get('terminal_gap', 40.0))
        n, w, s = int(rq['turns']), float(rq['width']), float(rq['spacing'])
        E = float(rq['inner_diameter']) / 2 + n * w + (n - 1) * s
        raw = {'L1': (self.layer('coil_body'), (-tg / 2 - w, -E - ll, -tg / 2, -E)), 'L2': (self.layer('coil_body'), (tg / 2, -E - ll, tg / 2 + w, -E))}
        if rq.get('center_tap', True):
            raw['CTAP'] = (self.layer('coil_tap'), (-w / 2, E, w / 2, E + ll))
        ports = {pmap[k]: Port(pmap[k], lay, tuple(snap(v) for v in b), role=_role(k)) for k, (lay, b) in raw.items() if k in pmap}
        box = union([(-E, -E, E, E)] + [p.rect for p in ports.values()])
        return Footprint(box, ports, {'body_extent': E, 'leg_gap': tg, 'exact': True, 'source': 'closed_form'})
