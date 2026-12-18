"""Top-level assembly engine: template-driven placement of the generic modules, plugin hooks per structure class.

Entry point ``assembly.build(phys, rules, template, profile, cache_dir)`` (used by ``launch layout``):

1. activates the layout parameter set of the run (``params.ParamSet`` from the template when none is active),
2. validates the template's ``assembly`` section (schema below; unknown or not-implemented combinations are
   refused with rule NI before Flux runs),
3. dispatches to the plugin that assembles the structure class:

   =========  ===========================================  ===========================================
   plugin     structures                                   magnetic black box / leg arrangement
   =========  ===========================================  ===========================================
   stack      class_b nmos / tail / cmos (floorplan.py)    differential inductor, legs down, opposite
   aux        hegazi tail/top/voltage, murphy nmos         + tail inductor(s) beside the left leg,
              (floorplan_aux.py)                           BIAS under / above the coil
   xfmr       murphy cmos, du autotracking (xfmr.py)       coplanar transformer, P legs down / S legs up
   =========  ===========================================  ===========================================

   Every plugin builds its modules through the generator protocol (``blocks``: SCA, GM, SourceRow, FixedCap, Decap,
   Bias, Magnetic, Shield / Ring / Tap; docs/LAYOUT.md "Architecture") and reads every layout variable from the
   registry v2 (``params``):
   module ``assembly`` for the shared frame (block gaps, ring, VDD bar / trunks, VSS ties, pins), ``legs``
   for the leg gap / width. What remains plugin code is the placement recipe of each class (stack order,
   side blocks, trunks): the three classes differ in the magnetic topology (one coil / coil + tail coils /
   transformer with two leg pairs on opposite sides), which a declarative stack cannot express without a
   router. The template states the plugin explicitly (``assembly.plugin``); legacy templates are mapped
   (``transformer`` key -> xfmr, ``floorplan: aux`` -> aux, else stack).

Template ``assembly`` section (schema ``vco.layout_assembly.v1``; docs/LAYOUT_PARAMS.md "Assembly templates")::

    "assembly": {
      "plugin": "stack" | "aux" | "xfmr",
      "magnetic": {"kind": "inductor" | "transformer", "leg_placement": "opposite" | "same_side_paired" | "same_side_nested"},
      "groups": [                                    # one group per leg pair (winding): what hangs between its legs
        {"legs": ["P", "N"] | ["P1", "P2"] ..., "side": "down" | "up",
         "stack": [{"sca": "CT_MAIN"}, {"caps": [...]}, {"aux": [...]}, {"gm": "GM_N", "below": "CT_A"}]}
      ],
      "cores": {"left": "GM_P", "right": "GM_N"},    # pairs not between one leg pair (legs -> gm may cross)
      "trunks": {"vdd": "right", "vss": "left", "bits": "left"}
    }

The ``groups`` form is the engine's generic description (one stack per leg pair, mirrored per side); the
implemented plugins accept it as documentation of their fixed recipe. A Du/Lim transformer with all four legs
on one side (``leg_placement`` same_side_*) is built by the template v2 engine: du.layout templates/autotracking.json
(same_side_paired) and lim.layout templates/inverse_f.json (same_side_nested), docs/LAYOUT.md "Same-side transformer
VCOs".
"""
from . import params

params.module('assembly', 'Top-level frame shared by every structure: block gaps, AP ground ring, MIM flavour clearance, '
                          'VDD bar and trunks, VSS ties to the ring, side rows, pins.')
params.module('legs', 'Inductor / transformer legs (M9, straight down from the Flux leads).')
_D = params.declare
_D('assembly.block_gap', 2.0, lo=0.5, hi=50.0, alias='block_gap', cat=('area', 'C'), doc='gap between stacked blocks between the legs (also sets the leg length)')
_D('assembly.top_gap', 1.0, lo=0.5, hi=50.0, alias='top_gap', cat=('area',), doc='bottom of the Flux leads (PGS cut) to the first block')
_D('assembly.ring_width', 20.0, lo=3.0, hi=35.0, alias='ring.width', cat=('R', 'area', 'DRC'), doc='AP ground ring width (VSS; AP.W.2 3..35)')
_D('assembly.ring_margin', 8.0, lo=2.0, hi=100.0, alias='ring.margin', cat=('area', 'C'), doc='content to the ground ring inner edge')
_D('assembly.ring_right_extra', 8.0, lo=0.0, hi=100.0, cat=('area',), doc='extra margin right of the content (stack / aux floorplans)')
_D('assembly.shield_tap_offset', 30.0, lo=10.0, hi=200.0, cat=('R',), doc='substrate tap stacks on the ring bottom: this far inside the left/right ring ends')
_D('assembly.mim_flavour_gap', 20.5, lo=20.5, hi=100.0, cat=('area', 'DRC'), doc='MIM bodies of different flavours (mimflag): CTMDMY 10 um each must not touch (CBM.EN.2)')
_D('assembly.decap_to_leg', 20.0, lo=5.0, hi=200.0, cat=('area', 'C'), doc='right leg outer edge to the DECAP column (= rules spacing.decap_to_leg)')
_D('assembly.side_row_offset', 3.0, lo=1.5, hi=50.0, cat=('area', 'R'), doc='right leg to a source row placed beside a module (cmos MBP)')
_D('assembly.row_below_gap', 0.5, lo=0.5, hi=50.0, cat=('area', 'R'), doc='extra gap above a source row placed below the stack (tail MB)')
_D('assembly.vdd_bar_gap', 3.0, lo=1.0, hi=50.0, cat=('area',), doc='ring top to the VDD bar centre - 2.5')
_D('assembly.vdd_bar_width', 5.0, lo=2.0, hi=12.0, cat=('R',), doc='VDD bar (M7, + M8 when a source row draws current) above the ring')
_D('assembly.trunk_inset', 3.0, lo=1.0, hi=50.0, cat=('area',), doc='ring inner edge to the left / right VDD trunks')
_D('assembly.vdd_trunk_width', 10.0, lo=2.0, hi=12.0, cat=('R',), doc='right VDD trunk (M7 + M8 + M9) to a PMOS head source row')
_D('assembly.vss_tie_max_width', 12.0, lo=2.0, hi=12.0, cat=('R', 'DRC'), doc='VSS tie column width limit (pair / source-row bus straight down to the ring; Mx.W.3)')
_D('assembly.vss_tie_gap', 2.0, lo=1.5, hi=10.0, cat=('DRC',), doc='gap between VSS tie columns')
_D('assembly.vss_landing_width', 9.0, lo=6.0, hi=20.0, cat=('R',), doc='left VSS trunk landing on the ring (M7..AP stack)')
_D('assembly.tail_strap_width', 6.0, lo=2.0, hi=12.0, cat=('R',), doc='M5 straps from the pair source bus around a source row below (tail current)')
_D('assembly.head_sheet_stripe', 12.0, lo=2.0, hi=12.0, cat=('R', 'DRC'), doc='M5 sheet stripes pair source -> side head-source row (cmos SP; Mx.W.3)')
_D('assembly.pin_pitch', 1.0, lo=0.6, hi=10.0, cat=('area',), doc='pitch of the bit / VDC pins left of the ring')
_D('legs.gap', 'auto', lo=2.0, hi=400.0, alias='inductor.terminal_gap', cat=('C', 'area', 'R'),
   auto='ceil(max(H1 bank, H1f fixed caps, H2 pair, HA aux) + leg_gap_margin); within the Flux crossover bound H3',
   doc='distance between the legs inner edges (lower bound = SCA width: H1; leg must not cover a MIM / switch)')
_D('legs.width', 'auto', lo=2.0, hi=12.0, alias='inductor.leg_width', cat=('R', 'C'), auto='rules layout_limits.leg_width_default (12 = M9 max)',
   doc='M9 leg width below the Flux lead (class_b); transformer / aux floorplans: the Flux lead width')

SCHEMA = 'vco.layout_assembly.v1'
PLUGINS = ('stack', 'aux', 'xfmr')
LEG_PLACEMENTS = ('opposite', 'same_side_paired', 'same_side_nested')


def plugin_of(template):
    from .engine import template as _tv2
    if _tv2.engine_of(template) == 'v2':
        return 'v2'
    a = template.get('assembly') or {}
    if a.get('plugin'):
        return a['plugin']
    if 'transformer' in template:
        return 'xfmr'
    if template.get('floorplan') == 'aux':
        return 'aux'
    return 'stack'


def validate(template):
    """[(rule, where, text)] problems of the template's assembly section (schema + implemented combinations)."""
    out = []
    a = template.get('assembly')
    plug = plugin_of(template)
    if plug not in PLUGINS:
        out.append(('NI', 'assembly.plugin', 'plugin %r not implemented (known: %s)' % (plug, ', '.join(PLUGINS))))
    if not a:
        return out
    mag = a.get('magnetic') or {}
    lp = mag.get('leg_placement', 'opposite')
    if lp not in LEG_PLACEMENTS:
        out.append(('NI', 'assembly.magnetic.leg_placement', 'unknown leg placement %r' % lp))
    elif lp != 'opposite':
        out.append(('NI', 'assembly.magnetic.leg_placement', '%s (all legs on one side, one SCA per leg pair, gm under the arrays, '
                    'crossing leg -> gm routes) needs the groups engine and Flux leg_placement / terminal gaps: not implemented yet' % lp))
    if mag.get('kind') not in (None, 'inductor', 'transformer'):
        out.append(('NI', 'assembly.magnetic.kind', 'unknown magnetic kind %r' % mag.get('kind')))
    groups = a.get('groups') or []
    known = {'sca', 'caps', 'aux', 'gm', 'split_caps', 'spacer', 'tap_res', 'array', 'fixed_caps', 'source'}
    for k, g in enumerate(groups):
        if not isinstance(g.get('legs'), list) or len(g['legs']) != 2:
            out.append(('NI', 'assembly.groups[%d].legs' % k, 'a group hangs on exactly two legs'))
        if g.get('side', 'down') not in ('down', 'up'):
            out.append(('NI', 'assembly.groups[%d].side' % k, 'side must be down or up'))
        for j, it in enumerate(g.get('stack') or []):
            bad = set(it) - known - {'below', 'mirror', 'orient', 'name'}
            if not it or bad:
                out.append(('NI', 'assembly.groups[%d].stack[%d]' % (k, j), 'unknown stack item keys %s' % sorted(bad or {'(empty)'})))
    return out


def net_check(ctx, top):
    """Whole-hierarchy NetShort pre-check of the assembled top cell (``Cell.check_shorts``: tagged rects / pins /
    polygons / stacks of every level, instance port nets, Flux black boxes); refuses the layout on any conflict.
    Counts land in ``report['netshort']``."""
    r = top.check_shorts(raise_=False)
    ctx.report['netshort'] = {'shapes': r['shapes'], 'blackbox': r['blackbox'], 'conflicts': len(r['conflicts'])}
    if r['conflicts']:
        from .checks import LayoutCheckError, _v
        raise LayoutCheckError([_v('NS', c['layer'], None, None, '%s: %s %s net %s x %s %s net %s' % (
            c['kind'], c['a'][0], c['a'][2], c['a'][1], c['b'][0], c['b'][2], c['b'][1])) for c in r['conflicts']])
    return r


def build(phys, rules, template, profile, cache_dir, log=None):
    """Assemble the top cell; returns (ctx, top) after the whole-hierarchy NetShort check (:func:`net_check`)."""
    ps = params.current() if params._ACTIVE else params.ParamSet(template)
    from .engine import template as _tv2
    if _tv2.engine_of(template) == 'v2':
        from .engine import core
        with params.active(ps):
            ctx, top = core.build(phys, rules, template, profile, cache_dir, log=log)
            leg = ctx.report.get('inductor') or ctx.report.get('transformer') or {}
            for path, key in (('legs.gap', 'leg_gap'), ('legs.width', 'leg_width')):
                if ps.values.get(path) == 'auto' and key in leg:
                    ps.set_auto(path, round(leg[key], 4))
            ctx.params = ps
            net_check(ctx, top)
            return ctx, top
    with params.active(ps):
        bad = validate(template)
        if bad:
            from .checks import LayoutCheckError, _v
            raise LayoutCheckError([_v(r, w, None, None, t) for r, w, t in bad])
        plug = plugin_of(template)
        if plug == 'xfmr':
            from . import xfmr as mod
        elif plug == 'aux':
            from . import floorplan_aux as mod
        else:
            from . import floorplan as mod
        ctx, top = mod.build(phys, rules, template, profile, cache_dir, log=log)
        ctx.report['assembly'] = {'plugin': plug, 'schema': SCHEMA}
        leg = ctx.report.get('inductor') or ctx.report.get('transformer') or {}
        for path, key in (('legs.gap', 'leg_gap'), ('legs.width', 'leg_width')):
            if ps.values.get(path) == 'auto' and key in leg:
                ps.set_auto(path, round(leg[key], 4))
        ctx.params = ps
        net_check(ctx, top)
        return ctx, top
