"""Assembly engine v2 (L3): template v2 -> blocks -> placement solver -> router -> hooks -> top cell.

    from vco_studio.layout.engine import core
    ctx, top = core.build(phys, rules, template, profile, cache_dir)        # same signature as assembly.build
    plan = core.plan(phys, rules, template)                                 # no Flux, no geometry: footprints only

Template v2 (``vco.layout_template.v2``, docs/LAYOUT_PARAMS.md "Template v2", schema: data/layout/schema/):

* ``blocks``   name -> {gen, inst, opts, when}: one Block (blocks/) per name; ``opts`` values are template values
  (numbers, registry paths, ``=expressions`` over the layout solved so far; ``{when, value, else}`` picks one by a
  condition, e.g. the bank construction).
* ``anchors``  derived references the engine publishes (``legs`` of a magnetic black box).
* ``place``    ordered placement constraints (engine/solver.py).
* ``frame``    ring around the content (AP ground ring + Flux PGS: the Shield block).
* ``connect``  net -> intent (class, max_r, layers, width, links, trunks, pins, mirror): engine/router.py.
* ``symmetry`` axis + pairs (mirrored routes, R difference check).
* ``groups``   sub-cells assembled with the same place / connect sections (one per winding), placed or mirrored as one.
* ``hooks``    registered plug-ins for geometrically special connections (engine/hooks.py).
"""
import copy

from .. import blocks, checks, params
from .. import inductor as _ind
from .. import layers as _layers
from ..blocks import base as _base
from ..ctx import Ctx
from ..geom import Transform, union, xform_box
from ..pcells import snap
from . import frame as _frame, hooks as _hooks, router as _router, template as _tpl
from .expr import Box, ExprError, value, lookup
from .solver import PlaceError, Solver

from .. import array as _array
CONST = {'sca_mim_inset': _array.Y0 - 2.6}      # bank bottom to the first MIM body (array.Y0 - 2.6)
PLAN_CHECKS = {'plan': checks.plan, 'plan_aux': checks.plan_aux, 'plan_xfmr': checks.plan_xfmr}
from .. import xfmr_same as _xs  # noqa: E402  (same-side transformer plan check + hooks)
PLAN_CHECKS['plan_same_side'] = _xs.plan_same_side


def _stderr(msg):
    import sys
    print(msg, file=sys.stderr)


class Placed(object):
    """A block placed in a cell: transform, canonical frame / footprint, the built cell (None: plan / flat)."""

    def __init__(self, name, gen, block, fp, frame, dims, flat=False):
        self.name, self.gen, self.block, self.fp, self.frame, self.dims, self.flat = name, gen, block, fp, Box(frame), dims, flat
        self.t = Transform()
        self.cell = None
        self.inst = None
        self.group = None

    def box(self, b):
        return Box(self.t.box(b))

    def view(self):
        ports = {}
        for k, p in self.fp.ports.items():
            ports[k] = self.box(p.rect)
        v = {'frame': self.box(self.frame), 'bbox': self.box(self.fp.bbox), 'x': self.t.x, 'y': self.t.y,
             'orient': self.t.orient, 'port': ports, 'layer': {k: p.layer for k, p in self.fp.ports.items()},
             'dims': dict(self.dims), 'net': dict(self.inst.nets) if self.inst is not None else {}}
        return v


class Engine(object):
    def __init__(self, phys, rules, template, profile=None, cache_dir=None, log=None, plan_only=False, ctx=None, cell=None,
                 parent=None):
        self.phys, self.rules, self.T = phys, rules, template
        _layers.set_active(rules)
        self.profile, self.cache_dir, self.log = profile, cache_dir, log or _stderr
        self.plan_only = plan_only
        self.parent = parent
        self.ctx = ctx or Ctx(phys, rules, template)
        self.top = cell if cell is not None else (None if plan_only else self.ctx.new(phys['top']))
        self.placed = {}            # name -> Placed
        self.anchors = {}           # published references (legs, content, ring, ...)
        self.resolved, self.chk = {}, {}
        self.report = {'engine': 'v2', 'place': [], 'route': {}, 'hooks': []}
        self.router = None
        self.groups = {}

    # ------------------------------------------------------------------ namespace
    def names(self):
        n = {}
        if self.parent is not None:
            n.update(self.parent.names())
        for k, p in self.placed.items():
            n[k] = p.view()
        n.update(self.anchors)
        n['T'] = self.T
        n['const'] = CONST
        n['U'] = self._union_frames
        n['EST'] = self._est
        n['STAGGER'] = self._stagger_contacts
        n['reach'] = self._reach
        n['XF'] = self._xf
        n['PAIRW'] = self._pairw
        n['plan'] = dict({k: v for k, v in self.chk.items() if k != 'warnings'}, **self.resolved)
        if self.router is not None:
            n['route'] = self.router.view()
        return n

    def _xf(self, block, x1, y1, x2, y2):
        """A box in a placed block's canonical frame, seen in this cell (the block's transform applied)."""
        return self.placed[block].box((x1, y1, x2, y2))

    def _pairw(self, inst):
        """Width of a gm pair (devices + gaps) from the design (gm.pair_width), before it is built."""
        from .. import gm as _gm
        return _gm.pair_width(self.phys['cells'][self.ctx.cellname(inst)], inst)

    def _reach(self, xmax):
        """Union of this engine's routed wires that reach x <= xmax (straps to a trunk on the left)."""
        bs = [w['box'] for links in (self.router.wires.values() if self.router else []) for w in links.values()
              if w['box'][0] <= xmax + 1e-6]
        return Box(union(bs)) if bs else None

    def _est(self, name, key, **over):
        """Estimated dimension of a block before it is placed (Block.estimate with its template options; keyword
        arguments override options, e.g. EST('CT_A', 'leg_gap_min', leg_gap=60.0, leg_w=8.0))."""
        spec = dict(self.T['blocks'][name])
        if over:
            spec['opts'] = dict({k: v for k, v in (spec.get('opts') or {}).items() if k not in over}, **over)
        return self.make(name, spec).estimate(self.phys).dims[key]

    def _stagger_contacts(self, bank, reference, y):
        """Lowest shift from y that separates independently pinned M9 array contacts."""
        import math
        if not self.T.get('separate_bank_contacts'):
            return y
        placed = self.placed[reference]
        if not placed.dims.get('contact_bands'):
            return y
        fixed = [(a + placed.t.y, b + placed.t.y) for a, b in placed.dims['contact_bands']]
        moving = self._est(bank, 'contact_bands')
        space = self.rules['metal'][_layers.layer(self.rules, 'contact_strip')]['min_space']
        windows = [(a - d - space, b - c + space) for a, b in fixed for c, d in moving]
        candidates = {y, *(math.floor((lo + 1e-9) / 0.005) * 0.005 for lo, _ in windows if lo <= y)}
        return max(c for c in candidates if not any(lo + 1e-8 < c < hi - 1e-8 for lo, hi in windows))

    def _union_frames(self, *names):
        bs = [self.placed[k].box(self.placed[k].frame) for k in names if k in self.placed]
        return Box(union(bs)) if bs else None

    def __call__(self, ref):
        """Resolve a reference: a block name (its frame), a dotted path, or an =expression."""
        if isinstance(ref, (int, float)):
            return float(ref)
        if isinstance(ref, (list, tuple)) and len(ref) == 4:
            return Box([value(v, self.names()) for v in ref])
        if ref.startswith('='):
            return value(ref, self.names())
        names = self.names()
        if ref in names and isinstance(names[ref], dict) and 'frame' in names[ref]:
            return names[ref]['frame']
        v = lookup(ref, names)
        if isinstance(v, dict) and 'frame' in v:
            return v['frame']
        if isinstance(v, dict) and 'box' in v:
            return v['box']
        return Box(v) if isinstance(v, (tuple, list)) and len(v) == 4 else v

    def boxes(self, ref, which='bbox'):
        """Boxes of a reference for ``clear``: 'placed' (every block bbox so far), a block (bbox or frame), a box."""
        if ref == 'placed':
            return [p.box(p.fp.bbox) for p in self.placed.values()]
        if ref in self.placed:
            p = self.placed[ref]
            return [p.box(p.frame if which == 'frame' else p.fp.bbox)]
        v = self(ref)
        return [v] if isinstance(v, tuple) else []

    @property
    def clear_rules(self):
        return {'mim_flavour': self._rule_mim_flavour}

    def _rule_mim_flavour(self, entry, c, g):
        """CTMDMY (10 um around a MIM body) of two MIM flavours must not touch (CBM.EN.2): the gap applies only when the
        mimflag of this block differs from the reference block's; else no clearance (None)."""
        me = self._pending_flag
        other = self.placed[c['ref']].dims.get('mimflag') if c['ref'] in self.placed else None
        if me is None or other is None or int(me) == int(other):
            return self.val(c['else_gap']) if c.get('else_gap') is not None else None
        self.ctx.limit('%s (mimflag %s) and %s (mimflag %s) differ: %.2f um MIM body clearance (CBM.EN.2)'
                       % (entry, me, c['ref'], other, g))
        return g

    # ------------------------------------------------------------------ helpers
    def val(self, v, inst=None):
        return value(v, self.names(), inst)

    def opts(self, spec):
        out = {}
        for k, v in (spec.get('opts') or {}).items():
            while isinstance(v, dict) and 'when' in v and 'value' in v:     # {when, value, else}: conditional option
                v = v['value'] if self.when(v['when']) else v.get('else')
            if v is None:
                continue
            if isinstance(v, str) and v.startswith('shared:'):
                out[k] = self.shared_strip(v[7:].split(','))
            elif isinstance(v, str) and (v.startswith('=') or params.resolve(v) is not None):
                out[k] = self.val(v)
            elif isinstance(v, list) and v and all(isinstance(t, (int, float)) or (isinstance(t, str) and (t.startswith('=') or params.resolve(t)))
                                                 for t in v) and k not in ('devices',):
                out[k] = self.val(v)
            else:
                out[k] = v
        return out

    def shared_strip(self, banks):
        """``strip_x: shared:CT_MAIN,CT_AUX``: one control-strip rail column for every listed bank present in the design
        (the aux rails continue the main ones): the leftmost own strip edge of their footprints, None when they agree."""
        xs = []
        for b in banks:
            spec = self.T['blocks'].get(b)
            if spec is None or not self.when(spec.get('when')):
                continue
            sp = dict(spec, opts={k: v for k, v in (spec.get('opts') or {}).items() if k != 'strip_x'})
            xs.append(self.make(b, sp).estimate(self.phys).dims['x_L_own'])
        if len(xs) < 2 or max(xs) - min(xs) < 1e-6:
            return None
        self.ctx.report['strip_x'] = min(xs)
        return min(xs)

    def when(self, cond):
        """Block / link / hook condition: None, 'cell:X', 'device:X', 'sub:X', '!...', '=expr'."""
        if cond is None:
            return True
        if isinstance(cond, list):
            return all(self.when(c) for c in cond)
        if cond.startswith('!'):
            return not self.when(cond[1:])
        kind, _, arg = cond.partition(':')
        top = self.phys['cells'][self.phys['top']]
        if kind == 'cell':
            return self.ctx.cellname(arg) in self.phys['cells']
        if kind == 'device':
            return any(d['name'] == arg for d in top['devices'])
        if kind == 'sub':
            return any(s['cell'] == self.ctx.cellname(arg) or s['name'] == arg for s in top['subs'])
        if cond.startswith('='):
            return bool(self.val(cond))
        raise _tpl.TemplateError('unknown condition %r' % cond)

    # ------------------------------------------------------------------ blocks
    def make(self, name, spec):
        """Block object of a template block spec (options resolved now)."""
        gen = spec['gen']
        o = self.opts(spec)
        inst = spec.get('inst', name)
        if gen == 'magnetic':
            if spec.get('kind') == 'tail':
                return self.make_tail(name, spec, inst, o)
            req = copy.deepcopy(self.T[spec['request']]) if isinstance(spec.get('request'), str) else dict(spec.get('request') or {})
            if isinstance(spec.get('request'), str):
                params.current().mark_template_reads(spec['request'], req)     # params() `used` (registry aliases)
            for k in ('cell', 'instance', 'leg_width'):
                req.pop(k, None)
            pmap = req.get('ports') or spec.get('ports')
            if spec.get('ports_from'):
                pmap = req.pop('ports')
            if 'terminal_gap' in self.resolved and spec.get('kind', 'inductor') != 'tail' and not req.get('flux_design'):
                req['terminal_gap'] = self.resolved['terminal_gap']
            req.update({k: (self.val(v) if isinstance(v, (str, list)) and (str(v).startswith('=') or isinstance(v, list)) else v)
                        for k, v in (o.pop('request', {}) or {}).items()})
            b = blocks.Magnetic(inst, kind=spec.get('kind', 'inductor'), cell=spec.get('cell', 'IND_TANK'), request=req,
                                ports=pmap, profile=self.profile, cache_dir=self.cache_dir, **o)
            return b
        cls = _base.REGISTRY[gen]
        if gen == 'fixed_cap' and o.get('devices') == 'fixed':
            o['devices'] = [d['name'] for d in self.phys['cells'][self.phys['top']]['devices'] if d.get('fixed')]
        return cls(inst, **o)

    def make_tail(self, name, spec, inst, o):
        """Tail coil (Hegazi): Flux octagonal_inductor sized from the graph inductance (inner_diameter auto: Mohan x
        tail.l_scale, recorded as the auto value of tail.inner_diameter), leads rotated to ``direction``."""
        from .. import tail as _tail
        tt = self.T[spec.get('request', 'tail')]
        p = dict(tt.get('inductor', {}))
        params.current().mark_template_reads('%s.inductor' % spec.get('request', 'tail'), p)
        l_graph = _tail.graph_inductance(self.phys, spec.get('cell', 'IND_TAIL'))
        if p.get('flux_design'):
            return self._tail_design(name, spec, inst, tt, p, l_graph)
        if p.get('model') == 'differential_inductor':
            return self._tail_differential(name, spec, inst, tt, p, l_graph)
        w = float(p.get('width', 6.0))
        sp = float(p.get('spacing', 3.0))
        turns, d_in = p.get('turns', 1), p.get('inner_diameter', 'auto')
        ls = float(params.get('tail.l_scale'))
        if turns == 'auto' or d_in == 'auto':
            n_t, d, _l = _tail.size_coil(l_graph, w, sp, turns, ls, float(params.get('tail.d_min')), float(params.get('tail.l_tol')),
                                         int(params.get('tail.n_max')), d_in)
            if d_in == 'auto':
                p['inner_diameter'] = d
                params.current().set_auto('tail.inner_diameter', round(d, 3))
            if turns == 'auto':
                params.current().set_auto('tail.turns', n_t)
        else:
            n_t = int(turns)
        req = {'model': 'octagonal_inductor', 'inner_diameter': p['inner_diameter'], 'width': w, 'turns': n_t,
               'spacing': sp, 'terminal_gap': p.get('terminal_gap', 10.0),
               'leg_length': float(p.get('leg_length', 5.0)), 'center_tap': False,
               'pgs_width': float(p.get('pgs_width', 1.0)), 'pgs_spacing': float(p.get('pgs_spacing', 3.0)),
               'ports': p.get('ports', {'L1': 'P', 'L2': 'N'})}
        for k in SHIELD_SWITCHES:          # magnetic port revision 2: a tail coil may be unshielded (passed only when set)
            if p.get(k) is not None:
                req[k] = p[k]
        if p.get('rule_policy'):
            req['rule_policy'] = p['rule_policy']      # strict: Flux refuses a winding that breaks its PDK rules (M9.S.1 at a turn transition)
        if req['terminal_gap'] == 'auto':
            # the first lead gap Flux accepts (a multi-turn coil's terminal slot must fit its inner turn and clear the transition)
            for tg in (10.0, 8.0, 12.0, 6.0, 14.0, 16.0, 5.0, 4.0):
                req['terminal_gap'] = tg
                try:
                    blocks.Magnetic(inst, kind='tail', cell=spec.get('cell', 'IND_TAIL'), request=dict(req), ports=req['ports'],
                                    direction=tt.get('direction', 'in'), profile=self.profile, cache_dir=self.cache_dir).flux_query()
                    break
                except blocks.magnetic.FluxRejected:
                    continue
            else:
                rng = lambda q: [params.REGISTRY[q].lo, params.REGISTRY[q].hi] if q in params.REGISTRY else None
                raise PlaceError(name, 'flux', 'tail coil %s: no terminal_gap in 4..16 um accepted by Flux (turns %s, D %s, width %s, '
                                 'spacing %s): set tail.inductor.spacing / width' % (inst, n_t, req['inner_diameter'], w, sp),
                                 {'turns': n_t, 'inner_diameter': req['inner_diameter'], 'width': w, 'spacing': sp},
                                 {'terminal_gap': [4.0, 16.0], 'magnetic.tail.width': rng('magnetic.tail.width'),
                                  'magnetic.tail.turns': rng('magnetic.tail.turns'),
                                  'note': 'Flux accepts no lead gap for this winding; change width or spacing'})
            params.current().set_auto('tail.terminal_gap', req['terminal_gap'])
        req['terminal_gap'] = float(req['terminal_gap'])
        self.ctx.report.setdefault('tail_sizing', {})[name] = {'L_graph_pH': round((l_graph or 0) * 1e12, 2),
                                                               'l_scale': ls, 'turns': n_t,
                                                               'inner_diameter': req['inner_diameter'],
                                                               'terminal_gap': req['terminal_gap'],
                                                               'L_est_pH': round(_tail.mohan_l(req['inner_diameter'], w, n_t, sp) * 1e12, 1),
                                                               'L_emx_est_pH': round(_tail.mohan_l(req['inner_diameter'], w, n_t, sp) / ls * 1e12, 1)}
        return blocks.Magnetic(inst, kind='tail', cell=spec.get('cell', 'IND_TAIL'), request=req, ports=req['ports'],
                               direction=tt.get('direction', 'in'), profile=self.profile, cache_dir=self.cache_dir)

    def _tail_design(self, name, spec, inst, tt, p, l_graph):
        """Tail coil given as a full Flux design of any registered inductor-class structure (contract §27: a structure
        switch, ``passive_switch``): drawn exactly as given, with the orientation move it carries."""
        d = p['flux_design']
        # the parameters stay readable as request keys (tail report, checks); Flux gets ``flux_design`` verbatim
        req = dict(d.get('parameters') or {}, model=d['model'], flux_design=d, ports=p.get('ports', {'L1': 'P', 'L2': 'N'}))
        if p.get('orient_move'):
            req['orient_move'] = p['orient_move']
        par = d.get('parameters') or {}
        self.ctx.report.setdefault('tail_sizing', {})[name] = {'L_graph_pH': round((l_graph or 0) * 1e12, 2), 'model': d['model'],
                                                               'turns': par.get('turns'), 'inner_diameter': par.get('inner_diameter'),
                                                               'terminal_gap': par.get('terminal_gap'), 'source': 'flux design'}
        return blocks.Magnetic(inst, kind='tail', cell=spec.get('cell', 'IND_TAIL'), request=req, ports=req['ports'],
                               direction=tt.get('direction', 'in'), profile=self.profile, cache_dir=self.cache_dir)

    def _tail_differential(self, name, spec, inst, tt, p, l_graph):
        """Tail coil given as a Flux differential_inductor design (split pilots: the coil Flux selected, G45): every
        geometric parameter explicit (no Mohan sizing), no centre tap; ``ports`` maps the two Flux leads to the
        IND_TAIL terminals (an inductor is symmetric: the lead order after the turn decides which is P)."""
        need = ('inner_diameter', 'width', 'turns', 'spacing', 'terminal_gap')
        miss = [k for k in need if p.get(k) in (None, 'auto')]
        if miss:
            raise PlaceError(name, 'flux', 'tail coil %s: a differential_inductor tail needs explicit %s' % (inst, ', '.join(miss)),
                             {k: p.get(k) for k in need}, {})
        req = {'model': 'differential_inductor', 'center_tap': False, 'leg_length': float(p.get('leg_length', 5.0)),
               'pgs_width': float(p.get('pgs_width', 1.0)), 'pgs_spacing': float(p.get('pgs_spacing', 3.0)),
               'ports': p.get('ports', {'L1': 'P', 'L2': 'N'})}
        for k in need:
            req[k] = float(p[k]) if k != 'turns' else int(p[k])
        for k in ('rule_policy', 'pgs_shape', 'pgs_extent') + SHIELD_SWITCHES:
            if p.get(k) is not None:
                req[k] = p[k]
        self.ctx.report.setdefault('tail_sizing', {})[name] = {'L_graph_pH': round((l_graph or 0) * 1e12, 2), 'model': req['model'],
                                                               'turns': req['turns'], 'inner_diameter': req['inner_diameter'],
                                                               'terminal_gap': req['terminal_gap'], 'source': 'explicit design'}
        return blocks.Magnetic(inst, kind='tail', cell=spec.get('cell', 'IND_TAIL'), request=req, ports=req['ports'],
                               direction=tt.get('direction', 'in'), profile=self.profile, cache_dir=self.cache_dir)

    def frame_of(self, gen, fp, dims):
        b = Box(fp.bbox)
        if gen == 'sca':
            return Box((b.x1, 0.0, b.x2, dims['height']))
        if gen in ('gm', 'gm_single'):
            return Box((b.x1, dims['y_bot'], b.x2, dims['y_top']))
        if gen == 'decap':
            return Box((dims.get('x_left', b.x1), -dims['height'], dims.get('x_right', b.x2), 4.0))
        if gen == 'fixed_cap':
            return Box((b.x1, dims['y_next'], b.x2, 0.0)) if fp.bbox != (0, 0, 0, 0) else Box((0.0, 0.0, 0.0, 0.0))
        if gen == 'split_cap':
            return Box((b.x1, dims['y_next'], b.x2, 0.0))
        if gen == 'bias' and dims.get('height'):
            return Box((b.x1, b.y1, b.x2, dims['height']))
        return b

    def footprint(self, name, spec, blk):
        """(Footprint, dims, cell): build mode builds the cell (exact ports); plan mode estimates."""
        gen = spec['gen']
        cell = None
        if gen in ('fixed_cap', 'split_cap'):
            o = dict(blk.opts, y_top=0.0)
            fp = type(blk)(blk.inst, **o).estimate(self.phys)
            dims = dict(fp.dims)
            return fp, dims, None
        if gen == 'source_row':
            o = dict(blk.opts, x0=0.0, y0=0.0)
            fp = type(blk)(blk.inst, **o).estimate(self.phys)
            return fp, dict(fp.dims), None
        if self.plan_only:
            if gen == 'magnetic' and (spec.get('flux_in_plan') or spec.get('flux_check')):
                # exact pins from Flux itself (no Cadence): same-side legs / per-winding gaps the closed form cannot predict.
                # flux_check: run Flux, keep the estimate, report its verdict (warning) instead of refusing the plan
                try:
                    res = blk.run_flux()
                    if spec.get('flux_in_plan'):
                        blk.opts['flux'] = res
                    self.report['flux_check'] = {'ok': True}
                except RuntimeError as e:
                    if spec.get('flux_in_plan'):
                        raise PlaceError(name, 'flux', str(e)[:600])
                    self.report['flux_check'] = {'ok': False, 'error': str(e)[:600]}
            try:
                fp = blk.estimate(self.phys)
            except blocks.magnetic.FluxRejected as e:
                ar = [x.get('allowed_range') for x in e.errors if x.get('allowed_range')]
                raise PlaceError(name, 'flux', str(e)[:800], {'codes': [x.get('code') for x in e.errors],
                                                              'allowed_range': ar[0] if ar else None})
            dims = dict(fp.dims)
            if blk.opts.get('flux'):
                dims['flux'] = blk.opts['flux']
            return fp, dims, None
        cell = blk.build(self.ctx)
        fp_est = None
        try:
            fp_est = blk.estimate(self.phys) if gen != 'magnetic' else blk.__class__(blk.inst, flux=cell.notes.get('flux'), **{
                k: v for k, v in blk.opts.items() if k != 'flux'}).estimate(self.phys)
        except Exception:           # noqa: BLE001 - dims are optional for a built cell
            fp_est = None
        fp = _base.footprint(cell)
        dims = dict(fp_est.dims) if fp_est is not None else {}
        for k in ('height', 'y_top', 'y_bot', 'y_bus', 'y_dp_bot', 'width', 'x_left', 'x_right', 'x_L', 'src', 'bulk',
                  'xbus', 'H_top', 'y_in_top', 'xn', 'xv', 'ox_m', 'flag', 'splate', 'cb_box', 'out_x', 'y_d', 'y_s',
                  'supply', 'sup_outer', 'body_extent'):
            if k in cell.notes:
                dims[k] = cell.notes[k]
        if gen == 'magnetic':
            dims['body_extent'] = cell.notes['flux']['geometry']['metrics']['body_extent']
            dims['flux'] = cell.notes['flux']
        return fp, dims, cell

    def mimflag(self, name, spec, blk):
        gen = spec['gen']
        try:
            if gen == 'sca':
                from ..floorplan import bank_mimflag
                if self.plan_only:
                    return None
                f = bank_mimflag(self.ctx, blk.inst)
                return None if f is None else int(f)      # MOM bank: no MIM flavour
            if gen == 'fixed_cap':
                ds = [d for d in self.phys['cells'][self.phys['top']]['devices'] if d['name'] in blk.opts['devices']]
                return int(ds[0]['mimflag']) if ds else None
            if gen == 'decap':
                return int(self.phys['cells'][self.ctx.cellname(blk.inst)]['devices'][0]['mimflag'])
        except (KeyError, StopIteration, IndexError):
            return None
        return None

    def own_anchors(self, fp, dims):
        own = {'origin': (0.0, 0.0, 0.0, 0.0)}
        for k, p in fp.ports.items():
            own['port.%s' % k] = p.rect
        for k, v in dims.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                own['dims.%s' % k] = (0.0, v, 0.0, v)
            elif isinstance(v, (tuple, list)) and len(v) == 2 and all(isinstance(t, (int, float)) for t in v):
                own['dims.%s' % k] = (v[0], 0.0, v[1], 0.0)
            elif isinstance(v, (tuple, list)) and len(v) == 4 and all(isinstance(t, (int, float)) for t in v):
                own['dims.%s' % k] = tuple(v)
        return own

    def group(self, name, spec):
        """Build a group (template ``groups``): a sub-cell assembled by a child engine with the group's own place /
        connect / hooks sections (the parent's blocks, anchors and results are visible to it). Returns (Footprint,
        dims, cell, child engine); the group's ``ports`` / ``dims`` sections export wires and values to the parent."""
        from ..blocks.base import Footprint
        from ..geom import Port
        g = self.T['groups'][spec['group']]
        T = dict(self.T)
        T.update({'blocks': dict(self.T['blocks'], **(g.get('blocks') or {})), 'place': g.get('place') or [],
                  'connect': g.get('connect') or {}, 'hooks': g.get('hooks') or [], 'anchors': g.get('anchors') or {},
                  'symmetry': g.get('symmetry') or {}})
        cell = None if self.plan_only else self.ctx.new(self.ctx.cellname(g.get('cell', 'GROUP_' + name)))
        child = Engine(self.phys, self.rules, T, self.profile, self.cache_dir, self.log, self.plan_only, ctx=self.ctx,
                       cell=cell, parent=self)
        child.resolved, child.chk = self.resolved, self.chk
        _run(child)
        if not self.plan_only:
            cell.meta['placement_group'] = True
            _hooks.run(child, 'after_place')
            child.router = _router.Router(child, cell)
            _hooks.run(child, 'before_route')
            child.router.route_all(T['connect'], T['symmetry'])
            _hooks.run(child, 'after_route')
            child.router.pins(T['connect'])
        ports = {}
        for pn, ref in (g.get('ports') or {}).items():
            if self.plan_only and ref.split('.')[0] in ('route',):
                continue
            r = ref.split('.')
            if r[0] == 'route':
                w = child.router.wires[r[1]][r[2]]
                ports[pn] = Port(pn, w['layer'], tuple(w['box']))
            else:
                v = child(ref)
                if v is None:               # plan mode: no routed wires yet (reach)
                    continue
                lay = child.names()[r[0]]['layer'].get(r[2]) if len(r) == 3 and r[1] == 'port' else _layers.layer(self.rules, 'top')
                ports[pn] = Port(pn, lay, tuple(v))
        dims = {}
        for k, v in (g.get('dims') or {}).items():
            try:
                dims[k] = child.val(v)
            except ExprError:
                if not self.plan_only:          # plan mode: dims of routed wires are unknown
                    raise
        bb = cell.bbox() if cell is not None else union([p.box(p.fp.bbox) for p in child.placed.values()])
        self.groups[name] = child
        self.report.setdefault('groups', {})[name] = {'place': child.report['place'], 'route': child.report['route'],
                                                     'hooks': child.report['hooks'], 'dims': dims}
        return Footprint(bb, ports, dims), dims, cell

    def place(self, e, k):
        name = e['block']
        spec = self.T['blocks'][name]
        ename = e.get('name') or name
        if name in self.placed:
            raise PlaceError(ename, 'block', '%s placed twice' % name)
        if spec['gen'] == 'group':
            blk = None
            fp, dims, cell = self.group(name, spec)
        else:
            blk = self.make(name, spec)
            fp, dims, cell = self.footprint(name, spec, blk)
        if spec['gen'] == 'sca' and dims.get('xn'):
            # An additional access to the existing N conductor for parent routing.
            from ..sca import return_terminal
            fp.ports['return_bus'] = return_terminal(dims['xn'])
        dims['mimflag'] = self.mimflag(name, spec, blk) if blk is not None else None
        frame = self.frame_of(spec['gen'], fp, dims)
        dims['frame'] = frame
        self._pending_flag = dims['mimflag']
        s = Solver(self, self.report)
        mirror_of = None
        if e.get('mirror'):
            mirror_of = self.placed[e['mirror']['of']].t
        t, fr, rec = s.solve(e, frame, self.own_anchors(fp, dims), mirror_of)
        p = Placed(name, spec['gen'], blk, fp, frame, dims, flat=bool(getattr(blk, 'flat', False)))
        p.t = t
        self.placed[name] = p
        self.report['place'].append({'entry': ename, 'block': name, 'gen': spec['gen'], 'x': t.x, 'y': t.y, 'orient': t.orient,
                                     'frame': [round(v, 3) for v in fr], **{k_: v for k_, v in rec.items() if k_ != 'gap'},
                                     'gap': round(rec.get('gap', 0.0), 3)})
        if self.plan_only:
            return p
        if blk is not None and blk.flat:
            if t.orient != 'R0':
                raise PlaceError(ename, 'orient', 'flat block %s is drawn in place (R0 only)' % name)
            o = dict(blk.opts)
            if spec['gen'] == 'split_cap':
                o['y_top'] = t.y
                fb = type(blk)(blk.inst, **o)
                c = fb.build(self.ctx)
                self.top.merge(c)
                p.block = fb
                p.dims['y_next'] = c.notes['y_next']
                p.fp = fb.estimate(self.phys)
                p.t = type(p.t)(0.0, 0.0, 'R0')
                p.frame = Box((frame.x1, c.notes['y_next'] - 0.0, frame.x2, t.y))
                return p
            if spec['gen'] == 'fixed_cap':
                if abs(t.x) > 1e-6:
                    raise PlaceError(ename, 'between', 'fixed caps are drawn about x = 0 (got x %.3f)' % t.x)
                o['y_top'] = t.y
                fb = type(blk)(blk.inst, **o)
                y_next = fb.place(self.ctx, self.top)
                p.dims['y_next'] = y_next
                p.frame = Box((frame.x1, y_next - t.y, frame.x2, 0.0))
                p.block = fb
            else:
                o['x0'], o['y0'] = t.x, t.y
                fb = type(blk)(blk.inst, **o)
                c = fb.build(self.ctx)
                self.top.merge(c)
                p.block = fb
                # ports already in parent coordinates: keep the footprint frame in canonical coords (t applies)
            return p
        cell = cell if cell is not None else blk.build(self.ctx)
        p.cell = cell
        if spec['gen'] == 'group':
            p.inst = self.top.inst(self.T['groups'][spec['group']].get('instance', name), cell, t.x, t.y, t.orient)
            return p
        p.inst = self.top.inst(self.inst_name(name, spec), cell, t.x, t.y, t.orient)
        p.inst.nets = self.port_nets(name, spec, cell)
        if spec['gen'] == 'gm' and 'style' in cell.notes:          # module report as the v1 plugins (params tree, receipts)
            n = cell.notes
            self.ctx.report['modules'][spec.get('inst', name)] = {'style': n['style'], 'width_um': round(n['width'], 3),
                                                                  'height_um': round(n['y_top'] - n['y_bot'], 3)}
        return p

    def inst_name(self, name, spec):
        top = self.phys['cells'][self.phys['top']]
        if spec.get('instance', '').startswith('sub:'):
            _, cell, cond = spec['instance'].split(':', 2)
            node, _, net = cond.partition('=')
            hit = [x['name'] for x in top['subs'] if x['cell'] == self.ctx.cellname(cell) and x['nodes'].get(node) == net]
            if len(hit) != 1:
                raise _tpl.TemplateError('instance %s: %d matches' % (spec['instance'], len(hit)))
            return hit[0]
        if spec.get('instance'):
            return spec['instance']
        if spec['gen'] == 'magnetic':
            return spec.get('inst', name)
        top = self.phys['cells'][self.phys['top']]
        cellname = self.ctx.cellname(spec.get('inst', name))
        subs = [s['name'] for s in top['subs'] if s['cell'] == cellname]
        return subs[0] if len(subs) == 1 else spec.get('inst', name)

    def port_nets(self, name, spec, cell):
        """Port -> top net of an instance (schematic nodes), for the router's net overlap check."""
        top = self.phys['cells'][self.phys['top']]
        iname = self.inst_name(name, spec)
        sub = next((s for s in top['subs'] if s['name'] == iname), None)
        out = {}
        for k, p in cell.ports.items():
            if sub is not None and k in sub['nodes']:
                out[k] = sub['nodes'][k]
            elif p.net and spec['gen'] in ('gm', 'decap', 'bias'):
                out[k] = p.net
        return out

    # ------------------------------------------------------------------ anchors
    def publish_legs(self, spec):
        mag = self.placed[spec['of']]
        a, b = spec['ports']
        pa, pb = mag.view()['port'][a], mag.view()['port'][b]
        cx = snap((pa.x2 + pb.x1) / 2.0)          # leg pair centre (0 for a pair on the axis)
        xi = snap(pb.x1 - cx)
        w = spec.get('width', 'lead')
        if w == 'lead':
            xo = snap(pb.x2 - cx)
        else:
            xo = snap(xi + self.val(w))
        top_y = max(pa.y2, pb.y2)
        lead_bot = snap(min(pa.y1, pb.y1))
        legs = {'xi': xi, 'xo': xo, 'w': snap(xo - xi), 'gap': snap(2 * xi), 'lead_bot': lead_bot, 'lead_top': top_y, 'cx': cx,
                'P': Box((cx - xo, lead_bot, cx - xi, top_y)), 'N': Box((cx + xi, lead_bot, cx + xo, top_y))}
        self.anchors[spec.get('name', 'legs')] = legs
        return legs

    def publish_values(self, spec):
        """Anchor of named values (``values``: name -> expression, evaluated in order, each visible to the next) and
        optionally ``bit_lines``: one x per bit net of the listed bank cells, ``pitch`` apart leftwards from ``x``
        (ordered by register prefix, MSB first): the control trunk columns of a floorplan."""
        out = {}
        self.anchors[spec['name']] = out
        bl = spec.get('bit_lines')
        if bl:
            cells = [self.ctx.cellname(c) for c in bl['cells']]
            subs = self.phys['cells'][self.phys['top']]['subs']
            bits = sorted({nd for s_ in subs if s_['cell'] in cells for p_, nd in s_['nodes'].items() if p_.startswith('B')},
                          key=lambda b: (b.split('_')[0], -int(b.rsplit('B', 1)[1])))
            x0, pitch = self.val(bl['x']), self.val(bl['pitch'])
            out['bits'] = bits
            out['bits_x'] = {b: snap(x0 - pitch * k) for k, b in enumerate(bits)}
            out['bits_min'] = min(out['bits_x'].values()) if bits else x0
        for k, v in (spec.get('values') or {}).items():
            out[k] = self.val(v)
        return out

    def publish_content(self):
        bb = []
        for p in self.placed.values():
            if p.gen == 'magnetic' and p.dims.get('body_extent'):
                E = p.dims['body_extent']
                bb.append(p.box((-E, -E, E, E)))
            else:
                bb.append(p.box(p.fp.bbox))
        fr = [p.box(p.frame) for p in self.placed.values() if p.gen != 'magnetic']
        self.anchors['content'] = Box(union(bb))
        self.anchors['frames'] = Box(union(fr)) if fr else self.anchors['content']

    def publish_ring(self, spec):
        box = Box([self.val(v) for v in spec['box']])
        rw = self.val(spec.get('width', 'assembly.ring_width'))
        box = Box(tuple(snap(v) for v in box))
        self.anchors['ring'] = {'box': box, 'w': rw, 'x1': box.x1, 'y1': box.y1, 'x2': box.x2, 'y2': box.y2,
                                'bottom': Box((box.x1, box.y1, box.x2, box.y1 + rw)), 'top': Box((box.x1, box.y2 - rw, box.x2, box.y2)),
                                'left': Box((box.x1, box.y1, box.x1 + rw, box.y2)), 'right': Box((box.x2 - rw, box.y1, box.x2, box.y2)),
                                'in_x1': box.x1 + rw, 'in_x2': box.x2 - rw, 'in_y1': box.y1 + rw, 'in_y2': box.y2 - rw}
        return self.anchors['ring']


# ---------------------------------------------------------------------------------------------------------- build

def _run(eng):
    T = eng.T
    for a_name, a in (T.get('anchors') or {}).items():
        a.setdefault('name', a_name)
    pending_anchors = dict(T.get('anchors') or {})
    for an, a in list(pending_anchors.items()):
        if not a.get('of') and not a.get('after'):
            eng.publish_values(a)
            del pending_anchors[an]
    for k, e in enumerate(T.get('place') or []):
        if not eng.when(e.get('when')) or not eng.when(T['blocks'][e['block']].get('when')):
            continue
        eng.place(e, k)
        for an, a in list(pending_anchors.items()):
            if a.get('of') == e['block']:
                eng.publish_legs(a)
                del pending_anchors[an]
            else:
                after = a.get('after')
                ready = after == e['block'] or (isinstance(after, list) and e['block'] in after
                                                and all(block in eng.placed for block in after))
                if ready:
                    eng.publish_values(a)
                    del pending_anchors[an]
    eng.publish_content()


@params.from_template(2)
def build(phys, rules, template, profile, cache_dir, log=None):
    """Assemble the top cell from a template v2 (``assembly.build`` dispatches here for ``engine: v2``)."""
    bad = _tpl.validate(template)
    if bad:
        raise checks.LayoutCheckError([checks._v('NI', w, None, None, t) for w, t in bad])
    T = _tpl.expand(template, phys)
    # frame.decap_grow (opt-in, user rule 2026-12-10): when the free space inside the ring cannot hold the DECAP target,
    # rebuild with the ring widened on both sides (step_um per try, up to max_um) until the target fits; the receipt
    # records the growth (decap.ring_grow_um). Without the key, or when the target fits, one build as before.
    # A widened ring that the template cannot route (e.g. trunks tied to a ring side) ends the growth: the last
    # build that passed is kept with its shortfall and the refusal recorded.
    grow = (T.get('frame') or {}).get('decap_grow') or None
    pad, tries, stop = 0.0, [], None
    ctx, top, eng = _build_once(phys, rules, T, profile, cache_dir, log, pad)
    rec = eng.report.get('decap') or {}
    while grow and rec and not rec.get('target_met', True) and pad + 1e-9 < float(grow.get('max_um', 60.0)):
        nxt = round(pad + float(grow.get('step_um', 10.0)), 3)
        try:
            built = _build_once(phys, rules, T, profile, cache_dir, log, nxt)
        except checks.LayoutCheckError as e:
            stop = 'ring widened by %.1f um per side refused: %s' % (nxt, str(e)[:300])
            break
        tries.append({'ring_grow_um': pad, 'c_total_f': rec.get('c_total_f')})
        (ctx, top, eng), pad = built, nxt
        rec = eng.report.get('decap') or {}
    if grow and rec and (pad or stop):          # a build without growth keeps the receipt (and interface) as before
        rec.update(ring_grow_um=pad, ring_grow_tries=tries)
        if stop:
            rec['ring_grow_stopped'] = stop
        if not rec.get('target_met', True):
            rec['target_shortfall_reason'] = ('%s (ring widened by %.1f um per side, decap_grow%s)'
                                              % (rec.get('target_shortfall_reason', 'Insufficient free space'), pad,
                                                 ': ' + stop if stop else '.max_um'))
    return ctx, top


def _build_once(phys, rules, T, profile, cache_dir, log, pad):
    """One assembly pass of ``build`` with the ring widened by ``pad`` um per side (frame.decap_grow)."""
    eng = Engine(phys, rules, T, profile, cache_dir, log)
    eng.decap_pad = pad
    ctx, top = eng.ctx, eng.top
    fn = PLAN_CHECKS[T.get('checks', 'plan')]
    eng.resolved, eng.chk = fn(phys, rules, T)
    ctx.report['checks'] = eng.chk
    for wtxt in eng.chk.get('warnings', []):
        ctx.limit(wtxt)
    try:
        _run(eng)
        # groups (sub-cells hung on one winding each), then the ring, the routes, the hooks, the shield
        _hooks.run(eng, 'after_place')
        fr = T.get('frame') or {}
        connect = T.get('connect') or {}
        if fr.get('ring'):
            _frame.ring(eng, fr['ring'])                  # round 2: symmetric, 20 um, 30 um from the coil
            connect = _frame.vdd_trunks(eng, connect)     # VDD ring under the AP ring (trunks VDD.ring_*)
        eng.router = _router.Router(eng, top)
        _hooks.run(eng, 'before_route')
        eng.router.route_all(connect, T.get('symmetry') or {})
        _hooks.run(eng, 'after_route')
        if fr.get('ring'):
            _frame.stitch(eng)                            # lower-layer VDD wires under the VDD ring -> via plates
            _frame.decap(eng)                             # DECAP columns in the free space (layout decides the count)
        if fr.get('shield'):
            _shield(eng, fr['shield'])
        _hooks.run(eng, 'after_shield')
        eng.router.pins(connect)
        eng.router.stub_black_boxes()
    except (PlaceError, ExprError, _router.RouteError, _tpl.TemplateError) as e:
        raise checks.LayoutCheckError([checks._v('L3', getattr(e, 'entry', 'engine'), getattr(e, 'values', None) or None,
                                                 getattr(e, 'allowed', None), str(e))])
    _report(eng)
    return ctx, top, eng


# Flux shield switches a tail request passes on when the template sets them (absent: Flux defaults, PGS on)
SHIELD_SWITCHES = ('pgs_enabled', 'ring_enabled', 'pgs_connect_ring')


def _shield(eng, spec):
    """Shield cell of the main magnetic (PGS + AP ring + PGS strap + substrate taps), round 2 rules (engine/frame.py):
    the PGS strap leaves the coil up its axis on M2 (frame.pgs_strap), the taps sit in the bottom landing strip."""
    ring = eng.anchors['ring']
    mag = eng.placed[spec['of']]
    flux = mag.dims['flux']
    E = mag.dims['body_extent']
    taps = []
    off = eng.val(spec.get('tap_offset', 'assembly.shield_tap_offset'))
    t = mag.t
    rb = ring['bottom']
    land = eng.router.landings_on(rb)
    # Include the tail PGS landings that are built by the later shield hook.
    ground_stacks = [b for _, _, b in eng.router.stackboxes]
    ground_stacks.extend(_hooks.tail_shield_landings(eng))
    land.extend(b for b in ground_stacks
                if b[0] < rb[2] and b[2] > rb[0] and b[1] < rb[3] and b[3] > rb[1] and b not in land)
    tap_layers = tuple(eng.rules['metals'])          # every metal from metal1 up to the ring / pad layer
    axis = eng.report.get('ring', {}).get('axis_x', 0.0)
    for x in (snap(ring['x1'] + off), axis, snap(ring['x2'] - off)):
        for dx in (0.0, -20.0, 20.0, -40.0, 40.0, -60.0, 60.0):
            xx = snap(x + dx)
            # clear of the ring landings and of the taps already placed (two tap stacks 2 um apart overlap
            # misaligned: VIAx.W / S; murphy/nmos replicate_mcap, leg gap grown to 53)
            if all(abs(xx - (lb[0] + lb[2]) / 2.0) > (lb[2] - lb[0]) / 2.0 + 11.5 for lb in land) and \
                    all(abs(xx - t_) > 16.0 for t_ in taps) and rb.x1 + 15 < xx < rb.x2 - 15 and \
                    _frame._clear(eng, (xx - 4.5, rb.y1, xx + 4.5, rb.y2), tap_layers, extra=1.0):
                taps.append(xx)
                break
    kind = spec.get('kind', 'tank')
    inv = t.inverse()
    if _ind.flux_shielded(flux):
        rects, stack, how = _frame.pgs_strap(eng, mag, ring, prior_pins=spec.get('_pgs_pins', ()))
        # the shield cell is drawn in the magnetic's own frame and placed with its transform (ring box / strap mapped back)
        strap = ([(l, tuple(inv.box(tuple(b)))) for l, b in rects], (stack[0], stack[1], tuple(inv.box(tuple(stack[2])))))
    else:
        # magnetic port revision 2: no PGS and no ring -> no PGS strap (the shield cell keeps the AP ring and taps)
        strap, how = None, {'route': None, 'reason': 'magnet has neither PGS nor a ground ring'}
    # the shield cells stack each tap 0.5 um inside its box: a narrow landing strip (api 1.6.1, frame.strip_inset)
    # gives a box taller by the difference (box edges outside the strip, the stack exactly at strip_inset)
    dq = 0.5 - _frame.strip_inset(ring)
    tap_boxes = [tuple(inv.box((x - 4.5, rb.y1 - dq, x + 4.5, rb.y2 + dq))) for x in taps]
    opts = {'kind': kind, 'flux': flux, 'ring_box': tuple(inv.box(tuple(ring.get('draw_box', ring['box'])))),
            'ring_w': ring.get('draw_w', ring['w']),
            'taps': [snap(inv.pt(x, 0.0)[0]) for x in taps], 'strap': strap, 'tap_boxes': tap_boxes}
    if kind == 'tank':
        opts['y_clip'] = -E
    else:
        opts['x_strap'] = snap(E + eng.val(spec.get('strap_gap', 3.0)))
        if spec.get('strap_dir'):
            opts['strap_dir'] = spec['strap_dir']
    sh = blocks.Shield(spec.get('inst', 'SHIELD'), **opts).build(eng.ctx)
    eng.top.inst(spec.get('inst', 'SHIELD'), sh, t.x, t.y, t.orient)
    eng.report['shield'] = {'taps': taps, 'ring': [round(v, 3) for v in ring['box']], 'pgs_strap': how}


def _report(eng):
    ctx, top = eng.ctx, eng.top
    T = eng.T
    legs = eng.anchors.get('legs') or next((v for k, v in eng.anchors.items() if k.startswith('legs')), {})
    rep = ctx.report
    rep['assembly'] = {'engine': 'v2', 'schema': T.get('schema'), 'plugin': 'v2'}
    rep['engine'] = eng.report
    if legs:
        mag = next((p for p in eng.placed.values() if p.gen == 'magnetic'), None)
        key = 'transformer' if (mag is not None and getattr(mag.block, 'opts', {}).get('kind') == 'transformer') else 'inductor'
        rep[key] = {'flux': (mag.dims.get('flux') or {}).get('request') if mag else None,
                    'body_extent': mag.dims.get('body_extent') if mag else None, 'leg_gap': legs['gap'], 'leg_width': legs['w']}
    bb = top.bbox()
    ring = eng.anchors.get('ring') or {}
    lr = eng.router.leg_report() if eng.router else {}
    for gname, ch in eng.groups.items():
        if ch.router and ch.router.legs:
            # transformer sides: leg length below the Flux pin (local y = 0), as the v1 report
            lr.setdefault('legs_by_group', {})[gname] = {k: round(-v['box'][1], 2) for k, v in ch.router.legs.items()}
        if ch.router and ch.router.violations:
            lr.setdefault('route_violations', []).extend('%s: %s' % (gname, v) for v in ch.router.violations)
        if ch.router and ch.router.r_violations:
            lr.setdefault('route_r_violations', []).extend(dict(v, group=gname) for v in ch.router.r_violations)
    if lr.get('legs_by_group') and 'leg_length_um' not in lr:
        lr['leg_length_um'] = {g[-1]: max(v.values()) for g, v in lr['legs_by_group'].items()}
    rep['top'] = {'bbox': [round(v, 3) for v in bb], 'width_um': round(bb[2] - bb[0], 2), 'height_um': round(bb[3] - bb[1], 2),
                  'leg_gap_um': round(legs.get('gap', 0.0), 2), 'ring': list(ring.get('box', ())), **lr}
    if 'CT_MAIN' in eng.placed:
        p = eng.placed['CT_MAIN']
        rep['top']['array_top_y'] = round(p.box(p.frame).y2, 3)


def plan(phys, rules, template, log=None, profile=None, cache_dir=None):
    """Footprint-only placement of a template v2 (no Cadence, no geometry): blocks, frames, leg lengths, area.

    The magnetic black box is estimated (``Magnetic.estimate``: closed form / empirical lead offset) unless the block
    says ``flux_in_plan`` (Flux runs for the exact pins: needs ``profile`` / ``cache_dir``); returns a dict
    {'status', 'place', 'blocks': {name: frame}, 'legs', 'content', 'area_um2'}; an infeasible constraint gives
    status 'infeasible' with the entry, the constraint and the numbers."""
    bad = _tpl.validate(template)
    if bad:
        return {'status': 'invalid', 'errors': bad}
    T = _tpl.expand(template, phys)
    with params.active(params.current() if params._ACTIVE else params.ParamSet(T)):
        eng = Engine(phys, rules, T, profile=profile, cache_dir=cache_dir, log=log, plan_only=True)
        if T.get('checks') in PLAN_CHECKS and not T.get('skip_plan_checks'):
            eng.resolved, eng.chk = PLAN_CHECKS[T['checks']](phys, rules, T)
        try:
            _run(eng)
        except (PlaceError, ExprError, _tpl.TemplateError) as e:
            return {'status': 'infeasible', 'error': str(e), 'entry': getattr(e, 'entry', None),
                    'constraint': getattr(e, 'constraint', None), 'values': getattr(e, 'values', None), 'place': eng.report['place']}
        c = eng.anchors['content']
        return {'status': 'ok', 'place': eng.report['place'],
                'blocks': {k: [round(v, 3) for v in p.box(p.frame)] for k, p in eng.placed.items()},
                'legs': {k: {kk: (round(vv, 3) if isinstance(vv, float) else [round(x, 3) for x in vv]) for kk, vv in v.items()}
                         for k, v in eng.anchors.items() if k.startswith('legs')},
                'leg_length_um': {k: round(v['lead_bot'] - min(p.box(p.frame).y1 for p in eng.placed.values()
                                                               if p.gen != 'magnetic' and p.box(p.frame).x1 < v['P'].x2 and p.box(p.frame).x2 > v['N'].x1), 3)
                                  for k, v in eng.anchors.items() if k.startswith('legs')},
                'content': [round(v, 3) for v in c], 'area_um2': round(c.w * c.h, 1), 'groups': eng.report.get('groups', {}),
                'flux_check': eng.report.get('flux_check')}
