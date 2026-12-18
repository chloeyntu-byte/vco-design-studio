"""Structure switch of magnets within their passive class (contract §27.5), the layout-gen side.

A circuit-structure template names one Flux structure per magnet (its starting point); this module moves any magnet to
another registered structure of the same class (inductor <-> inductor, transformer <-> transformer) without touching
the template:

1. reference interface: the delivered ``interface`` (vco.interface.v1) or, without one, the interface of a plain split
   build of the design (temporary Passive_TOP);
2. ``flux_api.switch_structure`` (pinned Flux) per requested magnet, in order, each against the interface as switched so
   far: ports, port_map, role, targets and design_l_nh kept; the main ports keep their sides and order (orientation
   move); the size is fitted to the old footprint; ``active_requests`` lists the TAP landings Active has to move;
3. the switched interface is what ``launch layout plan --interface`` builds on: every switched magnet's Flux design is
   drawn verbatim with its orientation move (``ringfit.switched_section``), and the Active connection points are
   re-planned around the new coil -- the TAP landings Flux asked for included (:func:`check_requests`).

Nothing here names a structure or a circuit family: magnets are found by instance name or role, the structure and
class come from the Flux registry.

Spec forms: ``KEY=STRUCTURE`` (CLI ``--passive-structure``, repeatable; KEY = magnet name such as L_TANK, or its role
such as tank / tail / transformer when that names one magnet) or a JSON file / dict ``{KEY: STRUCTURE}`` or
``{KEY: {structure, mode (footprint | mean_diameter | exact), overrides {param: value}, max_extent}}``
(``--passive-switch FILE``). ``exact`` (the tuner's write-back, Flux >= W3): the parameters as given, no size fit;
``max_extent``: the available outer half width (contract 27.9 item 3), a larger winding is refused (area_exceeded).

Leg geometry (W5a, PLAN section 8): ``legs`` {shift_um, pitch_um {winding: um}, [compaction_gain_um]} in a spec entry
makes the leg length and pitch inputs (:mod:`leg_geometry`): Flux sets the lead extension and the terminal fields
(``flux_api.switch_structure(leg_targets=)``), the part of a negative shift below the shortest lead is taken out of the
Active stack (``assembly.top_gap``, then ``assembly.block_gap``, never below their rule minimum), and the magnet
records ``leg_targets`` {magnet, shift_um, windings {w: {length_um, pitch_um}}, flux, layout_sets} in the switched
interface; every build on it applies ``layout_sets`` and :func:`check_requests` compares the built legs with it.
"""
import copy
import json
from pathlib import Path

SCHEMA = 'vco.layout.passive_switch.v1'
POINT_TOL_UM = 0.006
MODES = ('footprint', 'mean_diameter', 'exact')


class PassiveSwitchError(ValueError):
    def __init__(self, message, errors=None, receipt=None):
        ValueError.__init__(self, message)
        self.errors = errors or []
        self.receipt = receipt


def parse_specs(items=None, path=None):
    """{key: {structure, mode, overrides}} from ``KEY=STRUCTURE`` items and / or a JSON file or dict."""
    out = {}
    src = {}
    if path is not None:
        src = path if isinstance(path, dict) else json.loads(Path(path).read_text())
        src = src.get('magnets', src) if isinstance(src, dict) else src
    for key, v in (src or {}).items():
        out[key] = {'structure': v} if isinstance(v, str) else dict(v)
    for it in items or []:
        if '=' not in it:
            raise PassiveSwitchError('--passive-structure %r: use KEY=STRUCTURE (KEY: magnet name or role)' % it)
        k, v = it.split('=', 1)
        out[k.strip()] = dict(out.get(k.strip()) or {}, structure=v.strip())
    for k, v in out.items():
        if not v.get('structure'):
            raise PassiveSwitchError('passive switch %s: no structure' % k)
        if v.get('mode', 'footprint') not in MODES:
            raise PassiveSwitchError('passive switch %s: mode %r (%s)' % (k, v.get('mode'), ' | '.join(MODES)))
    return out


def find_magnet(psec, key):
    """The magnet record a spec key names: by instance name, else the single magnet of that role, else of that class."""
    mags = (psec or {}).get('magnets') or []
    hit = [m for m in mags if m.get('name') == key]
    for field in ('role', 'class'):
        if not hit:
            hit = [m for m in mags if m.get(field) == key]
    if len(hit) != 1:
        raise PassiveSwitchError('passive switch: %r names %s magnets (names %s, roles %s)'
                                 % (key, len(hit) or 'no', [m.get('name') for m in mags], [m.get('role') for m in mags]))
    return hit[0]


def switch_interface(iface, specs, profile, cache_dir, gaps=None):
    """(switched interface, receipt) for ``specs`` (parse_specs) on ``iface``. Raises PassiveSwitchError (receipt
    attached) when Flux refuses a switch (class_mismatch, no_compatible_port_layout, no_feasible_candidate ...).

    ``gaps`` {param: value}: the Active gaps of the build's template and --set (:func:`base_gaps`; default the
    registry defaults).  A leg compaction starts from the gaps ``iface``'s own build used -- these, lowered by its
    ``active.leg_layout_sets`` -- since the leg lengths it is measured against are that build's (layout validation P2-2), and the
    switched interface's ``active.leg_layout_sets`` is recomputed from it (P2-4: no stale minimum is kept)."""
    from . import inductor
    doc = copy.deepcopy(iface)
    base = dict(_template_gaps(None), **(gaps or {}))
    applied = _applied_gaps(iface, base)
    legs_switched = False
    rec = {'schema': SCHEMA, 'flux_revision': (profile.get('flux') or {}).get('revision'), 'magnets': [],
           'active_requests': []}
    for key, spec in specs.items():
        m = find_magnet(doc['passive'], key)
        req = {'magnet': m, 'structure': spec['structure'], 'mode': spec.get('mode', 'footprint'), 'iface': doc,
               'memory': spec.get('memory', True), 'overrides': spec.get('overrides'), 'max_extent': spec.get('max_extent')}
        if spec.get('layout'):
            req['layout'] = spec['layout']      # preferred port layout (Flux >= ds-ui-api 397cde6)
        before = None
        if spec.get('legs'):
            from . import leg_geometry
            before = leg_geometry.limits(doc, m['name']).get('magnets', {}).get(m['name'])
            if before is None:
                raise PassiveSwitchError('passive switch %s: leg targets given but the interface has no main legs of it'
                                         % m['name'], [{'code': 'no_legs'}], rec)
            req['leg_targets'] = {k: spec['legs'][k] for k in ('shift_um', 'pitch_um') if spec['legs'].get(k) is not None}
        r = inductor.flux_call(['switch'], req, profile, cache_dir)['switch']
        row = {'key': key, 'magnet': m['name'], 'role': m.get('role'), 'ok': r.get('ok'),
               'from': r.get('old_structure'), 'to': spec['structure'], 'class': r.get('class'),
               'layout': r.get('layout'), 'move': r.get('move'), 'orientation': [m.get('orientation'), r.get('orientation')],
               'source': r.get('source'), 'size': r.get('size'), 'terminal_match': r.get('terminal_match'),
               'interface_ok': r.get('interface_ok'), 'active_requests': r.get('active_requests') or [],
               'errors': r.get('errors') or [], 'warnings': r.get('warnings') or [], 'attempts': len(r.get('attempts') or [])}
        rec['magnets'].append(row)
        if not r.get('ok'):
            rec['status'] = 'refused'
            raise PassiveSwitchError('passive switch %s -> %s refused by Flux: %s' % (
                m['name'], spec['structure'], '; '.join('%s: %s' % (e.get('code'), e.get('message')) for e in row['errors'])),
                row['errors'], rec)
        new = r['magnet']
        if spec.get('legs'):
            from . import leg_geometry
            lt = leg_geometry.targets_record(m['name'], before, spec['legs'], r.get('legs'))
            deficit = float((r.get('legs') or {}).get('deficit_um') or 0.0)
            if (r.get('legs') or {}).get('excess_um'):
                raise PassiveSwitchError('passive switch %s: leg shift %.3f um beyond the longest Flux lead'
                                         % (m['name'], spec['legs'].get('shift_um')), [{'code': 'leg_too_long'}], rec)
            legs_switched = True
            if deficit > 0:
                gain = float(spec['legs'].get('compaction_gain_um') or 0.0)
                with_params = dict(applied)
                floors = spec['legs'].get('compaction_floor')
                # the room of top_gap down to the floor compaction_sets takes it to (the probe's accepted floor, else
                # the rule minimum); the rest of the probe's gain is the block gaps'
                if floors is not None:
                    top_floor = floors.get('assembly.top_gap')
                else:
                    top_floor = leg_geometry._param_lo('assembly.top_gap')
                top_room = 0.0 if top_floor is None else max(0.0, with_params['assembly.top_gap'] - float(top_floor))
                sets, left = leg_geometry.compaction_sets(deficit, {'block': max(0.0, gain - top_room)}, with_params,
                                                          floors)
                if left > 0.01:
                    raise PassiveSwitchError('passive switch %s: leg shift %.3f um needs %.3f um out of the Active stack, '
                                             'its rule minimum gives %.3f um' % (m['name'], spec['legs'].get('shift_um'),
                                                                                deficit, deficit - left),
                                             [{'code': 'leg_too_short', 'deficit_um': deficit, 'left_um': left}], rec)
                lt['layout_sets'] = sets
            new['leg_targets'] = lt
            row['legs'] = lt
        doc['passive']['magnets'] = [new if x.get('name') == m['name'] else x for x in doc['passive']['magnets']]
        rec['active_requests'] += [dict(q, magnet=m['name']) for q in row['active_requests']]
    if legs_switched:
        rec['leg_layout_sets'] = _recompute_active_sets(doc, base, applied)
    rec['status'] = 'switched'
    return doc, rec


def _applied_gaps(iface, base):
    """The Active gaps the build of ``iface`` used: ``base`` lowered by its ``active.leg_layout_sets`` (the record a
    build on leg targets leaves in the Active section)."""
    from .leg_geometry import ACTIVE_KEY
    out = dict(base)
    for path, v in ((iface.get('active') or {}).get(ACTIVE_KEY) or {}).items():
        if path in out:
            out[path] = min(out[path], float(v))
    return out


def _recompute_active_sets(doc, base, applied):
    """``active.leg_layout_sets`` of a switched interface (layout validation P2-4): the gaps its build must use -- those of the
    reference build (``applied``: the leg lengths the new targets are measured from) lowered by the new targets'
    ``layout_sets`` -- written explicitly, entries no lower than ``base`` (the template's) dropped and the key removed
    when none is left: a stale compaction is not carried by a minimum merge.  Returns the record."""
    from . import hier
    from .leg_geometry import ACTIVE_KEY, TEMPLATE_KEY
    want = dict(applied)
    for m in (doc.get('passive') or {}).get('magnets') or []:
        for path, v in ((m.get('leg_targets') or {}).get('layout_sets') or {}).items():
            if path in want:
                want[path] = min(want[path], float(v))
    sets = {p: v for p, v in sorted(want.items()) if p in TEMPLATE_KEY and v < base.get(p, v) - 1e-9}
    act = doc.get('active')
    if act is None:
        return sets
    if sets:
        act[ACTIVE_KEY] = sets
    else:
        act.pop(ACTIVE_KEY, None)
    if 'hash' in act:
        act['hash'] = hier.section_hash(act)
    return sets


def base_gaps(generated, template=None, sets=None):
    """{param: value} of the Active gaps a leg compaction may lower as the build sets them: the design's layout
    template (``template`` path, else the family / variant default) and the ``--set`` items over the registry
    defaults (layout validation P2-2: e.g. du/autotracking's top_gap 2.0)."""
    from . import floorplan
    from .cli import param_set
    graph = json.loads((Path(generated) / 'graph.json').read_text())
    tpl = floorplan.load_template(graph.get('family'), graph.get('variant'), template)
    sec = tpl.pop('split', None)          # a switch builds split: the template's split section applies (cli.build)
    tpl = floorplan._merge(floorplan._merge({'params': {'sca': {'bottom_route': 'direct', 'bottom_bus': 'm8'}}}, tpl),
                           sec or {})
    ps, _ = param_set(tpl, sets)
    return {p: float(ps.values[p]) for p in ('assembly.top_gap', 'assembly.block_gap')}


def _template_gaps(template):
    """Current values of the Active gaps a leg compaction may lower (registry defaults; template keys win)."""
    from . import params
    params._load()
    out = {p: float(params.REGISTRY[p].default) for p in ('assembly.top_gap', 'assembly.block_gap')}
    for path, key in (('assembly.top_gap', 'top_gap'), ('assembly.block_gap', 'block_gap')):
        if (template or {}).get(key) is not None:
            out[path] = float(template[key])
    return out


def reference_interface(generated, cell, template=None, sets=None, cache_dir=None, profile=None, log=None, pin_mode=None):
    """The interface of a plain split build (the reference for a switch without a delivered interface)."""
    from . import cli, hier
    ctx, _ = cli.build(generated, cell, template=template, sets=sets, cache_dir=cache_dir, profile=profile, log=log,
                       hierarchy=hier.SPLIT, pin_mode=pin_mode)
    return hier.interface(ctx.split, ctx)


def prepare(generated, cell, specs, interface=None, template=None, sets=None, cache_dir=None, profile=None, log=None,
            pin_mode=None):
    """(switched interface, receipt): the reference interface (``interface``: dict / path, else a split build) with
    the magnets of ``specs`` switched."""
    from .tools import load_profile
    from .cli import flux_cache
    prof = load_profile(profile)
    cache = flux_cache(prof, cache_dir)
    if interface is None:
        ref = reference_interface(generated, cell, template, sets, cache_dir, profile, log, pin_mode)
        src = 'split build'
    else:
        ref = interface if isinstance(interface, dict) else json.loads(Path(interface).read_text())
        src = 'interface' if isinstance(interface, dict) else str(interface)
    gaps = base_gaps(generated, template, sets) if any(v.get('legs') for v in specs.values()) else None
    doc, rec = switch_interface(ref, specs, prof, cache, gaps=gaps)
    rec['reference'] = src
    if gaps is not None:
        rec['base_gaps'] = gaps
    return doc, rec


def check_requests(rec, built):
    """Did the re-planned Active honour the switch? Per switched magnet: the drawn design / orientation against the
    switched one; per ``active_requests`` item (TAP landing to move): the built connection point against the proposed
    point (``replanned`` within 6 nm, ``moved`` elsewhere -- the TAP pin is where layout-gen's tap route lands --,
    ``kept`` at the old place, ``missing``). Writes rec['check']; returns it."""
    pts = {p['name']: p for p in ((built.get('active') or {}).get('connection_points') or []) +
           ((built.get('top_assembly') or {}).get('connection_points') or [])}
    mags = {m['name']: m for m in (built.get('passive') or {}).get('magnets') or []}
    out = {'magnets': [], 'requests': []}
    for row in rec.get('magnets') or []:
        m = mags.get(row['magnet']) or {}
        out['magnets'].append({'magnet': row['magnet'], 'structure': m.get('structure') or (m.get('design') or {}).get('model'),
                               'structure_ok': (m.get('structure') or (m.get('design') or {}).get('model')) == row['to'],
                               'orientation': m.get('orientation'),
                               'orientation_ok': m.get('orientation') == (row.get('orientation') or [None, None])[1]})
    for q in rec.get('active_requests') or []:
        p = pts.get(q.get('connection_point'))
        item = {'connection_point': q.get('connection_point'), 'proposed_at': q.get('proposed_at'), 'current_at': q.get('current_at')}
        if p is None:
            item['status'] = 'missing'
        else:
            at = p.get('at')
            item['built_at'] = at

            def near(a, b):
                return a is not None and b is not None and all(abs(x - y) <= POINT_TOL_UM for x, y in zip(a, b))
            item['status'] = 'replanned' if near(at, q.get('proposed_at')) else 'kept' if near(at, q.get('current_at')) else 'moved'
        out['requests'].append(item)
    out['legs'] = []
    for row in rec.get('magnets') or []:
        if row.get('legs'):
            from . import leg_geometry
            out['legs'].append(leg_geometry.achieved(built, row['legs']))
    out['ok'] = all(x['structure_ok'] and x['orientation_ok'] for x in out['magnets']) and \
        all(x['status'] in ('replanned', 'moved') for x in out['requests']) and all(x['ok'] for x in out['legs'])
    rec['check'] = out
    return out
