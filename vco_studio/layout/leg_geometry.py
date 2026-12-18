"""Leg geometry as a layout input (PLAN section 8, W5a): leg length and leg pitch of every magnet winding.

The Active blocks hang below the Flux leads (``assembly.top_gap`` under the lead end, then the stack), so the length of
a main leg -- from the coil terminal (the end of the shortest Flux lead) to the farthest Active connection point on it
-- is ``depth + (leg_length - lead_min)``: ``depth`` (lead end -> farthest point) belongs to the Active stack,
``leg_length`` is the Flux lead extension.  A leg target therefore moves Active with respect to the coil:

* ``shift_um`` (one per magnet: the Active stack moves as a block): every main leg of the magnet gets longer
  (positive) or shorter (negative) by this much.  layout-gen realises it with the Flux lead extension
  (``leg_length`` = old + shift, through ``flux_api.switch_structure(leg_targets=)``); below the shortest lead the rest
  (Flux ``legs.deficit_um``) comes out of the Active stack: ``assembly.top_gap``, then ``assembly.block_gap``, down
  to their rule minimum (``compaction``);
* ``pitch_um`` {winding: centre spacing of its two main legs}: Flux fits its terminal-gap fields; the Active blocks
  between the legs follow (leg_gap_grow / the template's leg rules).

:func:`limits` gives the interval the tuner may search (contract-style receipt ``vco.layout.leg_limits.v1``), from the
rules only: the shortest / longest Flux lead (catalog minimum, ``magnetic.tank.leg_length`` maximum), the Active stack
at its rule-minimum gaps (``probe``: a build with ``assembly.top_gap`` / ``assembly.block_gap`` at their lower bound),
and the Active's own leg gaps (``active.leg_gaps[].min_gap_um``: the blocks between / beside the legs) for the pitch.
Nothing here names a structure or a family: legs and windings come from the interface and the Flux registry.
"""
import copy
import json
from pathlib import Path

SCHEMA = 'vco.layout.leg_limits.v1'
LEAD_MIN_UM = 5.0                   # Flux catalog minimum of leg_length (every registered structure)
LEAD_MAX_PARAM = 'magnetic.tank.leg_length'
COMPACT_PARAMS = ('assembly.top_gap', 'assembly.block_gap')
TEMPLATE_KEY = {'assembly.top_gap': 'top_gap', 'assembly.block_gap': 'block_gap'}
# standard port and winding of a Flux leg id (contract 27.1; the four registered structures share these pin ids)
_PIN_STD = {'L1': ('P', 'inductor'), 'L2': ('N', 'inductor'), 'P1': ('P1', 'primary'), 'P2': ('P2', 'primary'),
            'S1': ('S1', 'secondary'), 'S2': ('S2', 'secondary')}
_ALONG = {'down': (1, -1), 'up': (1, 1), 'left': (0, -1), 'right': (0, 1)}


class LegGeometryError(ValueError):
    pass


def _magnet(iface, name=None):
    mags = (iface.get('passive') or {}).get('magnets') or []
    if name is None:
        return mags
    hit = [m for m in mags if m.get('name') == name or m.get('role') == name]
    if len(hit) != 1:
        raise LegGeometryError('leg geometry: %r names %d magnets' % (name, len(hit)))
    return hit


def _std(leg, reg_entry=None):
    """(standard port, winding) of a leg id (Flux pin id or standard name) or None for a tap / unknown leg."""
    if reg_entry:
        for std, item in (reg_entry.get('ports') or {}).items():
            if leg in (std, item.get('pin')) and item.get('terminal') != 'center_tap':
                return std, item.get('winding_role')
    if leg in _PIN_STD:
        return _PIN_STD[leg]
    for pin, (std, winding) in _PIN_STD.items():
        if leg == std:
            return std, winding
    return None


def _lead(magnet):
    return float(((magnet.get('design') or {}).get('parameters') or {}).get('leg_length') or LEAD_MIN_UM)


def legs(iface, magnet, reg_entry=None, lead_min=LEAD_MIN_UM):
    """Main legs of one magnet: {std: {leg, winding, direction, width_um, across_um, lead_end_um, far_um, depth_um,
    length_um, far_point}} in the magnet frame (origin at the magnet centre; ``along`` measured outwards on the leg's
    side).  ``length_um`` = depth + (leg_length - lead_min): coil terminal -> farthest connection point."""
    x0, y0 = (magnet.get('origin') or [0.0, 0.0])[:2]
    act = iface.get('active') or {}
    lead = _lead(magnet)
    out = {}
    for item in act.get('legs') or []:
        if item.get('magnet') != magnet.get('name'):
            continue
        sw = _std(item.get('leg'), reg_entry)
        if sw is None or item.get('direction') not in _ALONG:
            continue
        axis, sign = _ALONG[item['direction']]
        c0 = (x0, y0)[axis]

        def along(p):
            return sign * (p[axis] - c0)
        (bx0, by0), (bx1, by1) = item['root_box']
        root = max(along((bx0, by0)), along((bx1, by1)))
        far, name = None, None
        for pt in act.get('connection_points') or []:
            if pt.get('magnet') != magnet.get('name') or pt.get('leg') != item.get('leg'):
                continue
            a = along(pt['at'])
            if far is None or a > far:
                far, name = a, pt['name']
        if far is None:
            continue
        span = item.get('x_span_um') or [0.0, 0.0]
        across = (span[0] + span[1]) / 2.0 - (x0, y0)[1 - axis]
        width = abs(span[1] - span[0]) or item.get('min_width_um') or 0.0
        depth = far - root
        out[sw[0]] = dict(leg=item['leg'], winding=sw[1], direction=item['direction'], width_um=round(width, 4),
                          across_um=round(across, 4), lead_end_um=round(root, 4), far_um=round(far, 4),
                          depth_um=round(depth, 4), length_um=round(depth + lead - lead_min, 4), far_point=name)
    return out


def _windings(lg):
    out = {}
    for std, row in lg.items():
        out.setdefault(row['winding'], []).append(std)
    return {w: sorted(v) for w, v in out.items() if len(v) == 2}


def _pitch_bounds(iface, magnet, lg, wind):
    """[lo, hi] of each winding's pitch from the Active leg gaps (``active.leg_gaps[].min_gap_um``: blocks between or
    beside the legs), every other leg where it is; hi None = no Active bound (the coil's terminal fields bound it)."""
    by_leg = {row['leg']: std for std, row in lg.items()}
    pos = {std: row['across_um'] for std, row in lg.items()}
    out = {}
    for w, (a, b) in wind.items():
        c = (pos[a] + pos[b]) / 2.0
        p0 = abs(pos[a] - pos[b])
        lo, hi = 0.0, None
        sgn = {a: 1.0 if pos[a] > c else -1.0, b: 1.0 if pos[b] > c else -1.0}
        for gap in (iface.get('active') or {}).get('leg_gaps') or []:
            if gap.get('magnet') != magnet.get('name') or gap.get('min_gap_um') is None:
                continue
            ids = [by_leg.get(l) for l in gap.get('legs') or []]
            if len(ids) != 2 or None in ids:
                continue
            u, v = ids
            need = float(gap['min_gap_um']) + (lg[u]['width_um'] + lg[v]['width_um']) / 2.0
            mine = [s for s in (u, v) if s in (a, b)]
            if len(mine) == 2:
                lo = max(lo, need)
                continue
            if len(mine) != 1:
                continue
            own, other = mine[0], (v if mine[0] == u else u)
            # |c + sgn * p / 2 - x_other| >= need with the other leg fixed: a bound on p
            d = sgn[own] * (pos[other] - c)
            if d > p0 / 2.0:    # the other leg lies outside this one: the pitch is capped
                cap = 2.0 * (d - need)
                hi = cap if hi is None else min(hi, cap)
            else:               # inside (or across the centre): the pitch must keep this leg beyond it
                lo = max(lo, 2.0 * (d + need))
        wid = (lg[a]['width_um'] + lg[b]['width_um']) / 2.0
        out[w] = dict(pitch_um=round(p0, 4), centre_um=round(c, 4), ports=[a, b], width_um=round(wid, 4),
                      range=[round(lo, 4), None if hi is None else round(hi, 4)], gap_um=round(p0 - wid, 4),
                      # a gap is never negative (no Active leg gap: lo = 0 would give -width)
                      gap_range=[round(max(0.0, lo - wid), 4), None if hi is None else round(hi - wid, 4)])
    return out


def limits(iface, magnet=None, reg=None, lead_min=LEAD_MIN_UM, lead_max=None, probe=None, floors=None):
    """``vco.layout.leg_limits.v1`` of the interface's magnets (or one, by name / role): per magnet the main legs
    (:func:`legs`), per winding its pitch and range, and the common ``shift`` range: [shortest lead - current lead -
    compaction gain, longest lead - current lead].  ``probe``: the interface of the same build with the Active gaps at
    their rule minimum (:func:`probe_interface`); the gain is the smallest depth reduction over the magnet's legs."""
    if lead_max is None:
        lead_max = _param_hi(LEAD_MAX_PARAM, 100.0)
    out = dict(schema=SCHEMA, magnets={})
    for m in _magnet(iface, magnet):
        entry = _registry_entry(reg, m)
        lg = legs(iface, m, entry, lead_min)
        if not lg:
            continue
        wind = _windings(lg)
        lead = _lead(m)
        gain, probe_rows = 0.0, None
        if probe is not None:
            pm = [x for x in (probe.get('passive') or {}).get('magnets') or [] if x.get('name') == m['name']]
            if pm:
                plg = legs(probe, pm[0], entry, lead_min)
                probe_rows = {s: dict(depth_um=plg[s]['depth_um'], gain_um=round(lg[s]['depth_um'] - plg[s]['depth_um'], 4))
                              for s in lg if s in plg}
                if probe_rows and len(probe_rows) == len(lg):
                    gain = max(0.0, min(r['gain_um'] for r in probe_rows.values()))
        pitch = _pitch_bounds(iface, m, lg, wind)
        for w, row in pitch.items():
            row['length_um'] = round(sum(lg[s]['length_um'] for s in row['ports']) / 2.0, 4)
        out['magnets'][m['name']] = dict(
            role=m.get('role'), structure=m.get('structure') or (m.get('design') or {}).get('model'), legs=lg,
            windings=pitch,
            shift=dict(range=[round(lead_min - lead - gain, 4), round(lead_max - lead, 4)], lead_um=lead,
                       lead_min_um=lead_min, lead_max_um=lead_max, compaction_gain_um=round(gain, 4),
                       compaction=probe_rows, compaction_params=list(COMPACT_PARAMS) if probe is not None else None,
                       compaction_floor=dict(floors or {}) if probe is not None else None),
            sources=dict(shift='Flux lead %g..%g um (catalog minimum, %s maximum)%s' % (
                lead_min, lead_max, LEAD_MAX_PARAM, ', Active stack at the minimum %s' % '/'.join(COMPACT_PARAMS)
                if probe is not None else ''), pitch='active.leg_gaps min_gap_um + leg widths (other legs fixed)'))
    return out


def _param_hi(path, default):
    try:
        from . import params
        params._load()
        p = params.REGISTRY.get(path)
        return float(p.hi) if p is not None and p.hi is not None else default
    except Exception:          # noqa: BLE001 - a missing registry keeps the documented default
        return default


def _param_lo(path):
    from . import params
    params._load()
    return float(params.REGISTRY[path].lo)


def _registry_entry(reg, magnet):
    s = magnet.get('structure') or (magnet.get('design') or {}).get('model')
    for row in (reg or {}).get('structures') or []:
        if row.get('id') == s:
            return row
    return None


def compaction_sets(deficit_um, probe_gain=None, current=None, floors=None):
    """Active gap values that take ``deficit_um`` out of the stack: ``assembly.top_gap`` first (down to its rule
    minimum), then ``assembly.block_gap`` scaled by the probe's measured gain of the block gaps (``probe_gain``:
    {'top': um, 'block': um} at the minimum values).  ``floors`` {param: value}: the lowest value the probe found
    the Passive assembly to accept (default the rule minimum; a parameter absent from a given ``floors`` stays).
    Returns ({param: value}, remaining_um)."""
    from . import params
    params._load()
    cur = dict(current or {})
    sets, left = {}, float(deficit_um)
    if left <= 1e-9:
        return sets, 0.0
    top = float(cur.get('assembly.top_gap', params.REGISTRY['assembly.top_gap'].default))
    top_lo = float((floors or {}).get('assembly.top_gap', top if floors is not None else _param_lo('assembly.top_gap')))
    take = min(left, max(0.0, top - top_lo))
    if take > 0:
        sets['assembly.top_gap'] = _snap(top - take)
        left -= top - sets['assembly.top_gap']
    gain_block = float((probe_gain or {}).get('block') or 0.0)
    blk = float(cur.get('assembly.block_gap', params.REGISTRY['assembly.block_gap'].default))
    blk_lo = float((floors or {}).get('assembly.block_gap', blk if floors is not None else _param_lo('assembly.block_gap')))
    if left > 1e-9 and gain_block > 1e-9 and blk > blk_lo:
        per_um = gain_block / (blk - blk_lo)            # um of leg per um of block_gap (count of gaps on the leg)
        dv = min(blk - blk_lo, left / per_um)
        sets['assembly.block_gap'] = _snap(blk - dv)
        left -= (blk - sets['assembly.block_gap']) * per_um
    return sets, round(max(0.0, left), 6)


def _snap(v, grid=0.01):
    return round(round(float(v) / grid) * grid, 4)


ACTIVE_KEY = 'leg_layout_sets'


def layout_sets(iface):
    """{param: value} of the Active gaps the leg targets of an interface lowered: ``passive.magnets[].leg_targets
    .layout_sets`` and ``active.leg_layout_sets`` (the copy in the Active section, which survives Flux's write-back of
    the passive section); the smallest value of each."""
    out = {}
    rows = [(m.get('leg_targets') or {}).get('layout_sets') or {} for m in (iface.get('passive') or {}).get('magnets') or []]
    rows.append((iface.get('active') or {}).get(ACTIVE_KEY) or {})
    for row in rows:
        for path, v in row.items():
            if path in TEMPLATE_KEY:
                out[path] = min(float(v), out.get(path, float(v)))
    return out


LAYOUT_SETS_MISSING = 'leg_layout_sets_missing'


def _lowered_by(doc, with_active):
    """({param: value} the leg targets of ``doc`` ask of a build -- ``magnets[].leg_targets.layout_sets`` and, with
    ``with_active``, ``active.leg_layout_sets`` --, [magnets whose leg target took length out of the Active stack
    (Flux ``deficit_um`` > 0) with no ``layout_sets`` recorded])."""
    need, unknown = {}, []
    rows = []
    for m in (doc.get('passive') or {}).get('magnets') or []:
        lt = m.get('leg_targets') or {}
        if not lt:
            continue
        if lt.get('layout_sets'):
            rows.append(lt['layout_sets'])
        elif float((lt.get('flux') or {}).get('deficit_um') or 0.0) > 0.01:
            unknown.append(m.get('name'))
    if with_active:
        rows.append((doc.get('active') or {}).get(ACTIVE_KEY) or {})
    for row in rows:
        for path, v in row.items():
            if path in TEMPLATE_KEY:
                need[path] = min(float(v), need.get(path, float(v)))
    return need, unknown


def check_layout_sets(iface, seeds=(), where='build'):
    """Guard (verify-noshim, layout validation P1-2): the compaction gaps a leg target asked for must reach every build on the
    interface, else the legs silently come back at the uncompacted length and the failure shows only later (pin check
    of the ring, ``assembly_pin_moved``).  ``iface``: the interface whose :func:`layout_sets` a build applies;
    ``seeds``: interfaces it continues (their leg targets and Active record are required too).  Raises
    LegGeometryError (``code`` leg_layout_sets_missing, ``missing`` {param: [required, applied]}, ``magnets``) when
    a required gap is absent or higher than asked, or a leg target with a Flux deficit records no gaps.
    Returns the applied {param: value}."""
    have = layout_sets(iface)
    need, unknown = _lowered_by(iface, False)
    for s in seeds or ():
        if s is None:
            continue
        n, u = _lowered_by(s, True)
        unknown += u
        for p, v in n.items():
            need[p] = min(v, need.get(p, v))
    missing = {p: [v, have.get(p)] for p, v in sorted(need.items()) if have.get(p) is None or have[p] > v + 1e-6}
    if missing or unknown:
        e = LegGeometryError(
            '%s: leg targets need Active gaps the interface does not carry (%s)%s; the legs would be built at the '
            'uncompacted length. Build on the interface that holds active.%s (launch layout plan --interface <seed>) '
            'or carry it over' % (where, ', '.join('%s %s, applied %s' % (p, v[0], v[1]) for p, v in missing.items())
                                  or 'none recorded', ' -- magnets with a Flux deficit but no layout_sets: %s' % unknown
                                  if unknown else '', ACTIVE_KEY))
        e.code, e.missing, e.magnets = LAYOUT_SETS_MISSING, missing, unknown
        raise e
    return have


def template_override(iface):
    """Template keys a leg target recorded in the interface asks of every build on it (compaction gaps):
    {template key: value} from :func:`layout_sets`, and the same values in the template's ``params`` section
    (``params.assembly.top_gap`` ...): a template that sets a gap there (du: ``split.params.assembly.top_gap`` 2.0)
    outranks the legacy key, so the gap would stay at the template's value otherwise (layout validation)."""
    sets = layout_sets(iface)
    out = {TEMPLATE_KEY[p]: v for p, v in sets.items()}
    for p, v in sets.items():
        node = out.setdefault('params', {})
        parts = p.split('.')
        for k in parts[:-1]:
            node = node.setdefault(k, {})
        node[parts[-1]] = v
    return out


def achieved(iface, target_rec, reg=None, lead_min=LEAD_MIN_UM):
    """The leg geometry a build realised for one magnet's ``leg_targets`` record: per winding the built length (mean of
    its two legs) and pitch against the target, ``ok`` within ``tol_um`` (default 0.05 um, pitch and length)."""
    m = _magnet(iface, target_rec['magnet'])[0]
    lg = legs(iface, m, _registry_entry(reg, m), lead_min)
    wind = _windings(lg)
    tol = float(target_rec.get('tol_um', 0.05))
    rows, ok = {}, True
    for w, (a, b) in wind.items():
        t = (target_rec.get('windings') or {}).get(w) or {}
        length = (lg[a]['length_um'] + lg[b]['length_um']) / 2.0
        pitch = abs(lg[a]['across_um'] - lg[b]['across_um'])
        row = dict(length_um=round(length, 4), pitch_um=round(pitch, 4))
        if t.get('length_um') is not None:
            row['length_error_um'] = round(length - float(t['length_um']), 4)
            if target_rec.get('layout_sets'):
                # the Active gaps are at (or towards) their rule minimum: the gain of the stack is the build's own
                # (the probe measured it on the reference coil; a new coil / leg width re-arranges the blocks by a
                # few tenths to ~1.5 um): recorded, not a failure -- the EMX solves the legs as built
                row['compaction'] = 'Active gaps lowered: length as built'
                if abs(row['length_error_um']) > tol:
                    row['warning'] = 'built length differs from the target by %.3f um' % row['length_error_um']
            else:
                ok = ok and abs(row['length_error_um']) <= tol
        if t.get('pitch_um') is not None:
            row['pitch_error_um'] = round(pitch - float(t['pitch_um']), 4)
            ok = ok and abs(row['pitch_error_um']) <= tol
        rows[w] = row
    return dict(magnet=m['name'], windings=rows, ok=ok, tol_um=tol)


def targets_record(magnet_name, before, spec, flux_legs=None):
    """The ``passive.magnets[].leg_targets`` record of a switch spec's ``legs`` entry on ``before`` (the leg limits row of
    the magnet in the reference interface): per winding the target length (current mean + shift) and pitch."""
    shift = float(spec.get('shift_um') or 0.0)
    pitch = spec.get('pitch_um') or {}
    rec = dict(magnet=magnet_name, shift_um=shift, windings={})
    for w, row in (before.get('windings') or {}).items():
        rec['windings'][w] = dict(length_um=round(row['length_um'] + shift, 4))
        res = ((flux_legs or {}).get('residual') or {})
        if pitch.get(w) is not None and not (isinstance(res, dict) and abs(float(res.get(w) or 0.0)) > 0.05):
            rec['windings'][w]['pitch_um'] = round(float(pitch[w]), 4)
        else:
            # no terminal field sets this winding's pitch (none given, or Flux could not fit it): it follows from
            # the coil (Flux's measured value, kept as a record, not checked)
            got = ((flux_legs or {}).get('pitch_um') or {}).get(w)
            rec['windings'][w]['pitch_from_coil_um'] = None if got is None else round(float(got), 4)
    if flux_legs:
        rec['flux'] = {k: flux_legs.get(k) for k in ('adjusted', 'deficit_um', 'excess_um', 'pitch_um', 'residual')
                       if k in flux_legs}
    return rec


PROBE_ORDER = (COMPACT_PARAMS, ('assembly.block_gap',), ('assembly.top_gap',))


def probe_interface(generated, cell, interface, template=None, sets=None, cache_dir=None, profile=None, log=None,
                    check=True):
    """(interface, floors, tries): a split build on ``interface`` with Active gaps lowered to their rule minimum --
    both of :data:`COMPACT_PARAMS`, else only ``assembly.block_gap``, else only ``assembly.top_gap`` -- the first
    whose interface Flux's Passive_TOP assembly accepts (``check``; e.g. an Active M9 contact strip pulled too close
    to a coil crossing by a smaller ``assembly.top_gap`` is rejected).  ``floors`` {param: value} of the accepted
    build; (None, {}, tries) when none is accepted (no compaction)."""
    from . import hier, ringfit
    prev = interface if isinstance(interface, dict) else json.loads(Path(interface).read_text())
    override, points, rec = ringfit.interface_inputs(generated, prev, template)
    tries = []
    for group in PROBE_ORDER:
        floors = {p: _param_lo(p) for p in group}
        low = list(sets or []) + ['%s=%s' % (p, v) for p, v in floors.items()]
        ctx, _top, _rr = ringfit.build_on_interface(generated, cell, template, low, cache_dir, profile, log=log,
                                                    override=copy.deepcopy(override), points=None,
                                                    record=copy.deepcopy(rec), pin_mode=hier.interface_pin_mode(prev))
        doc = hier.interface(ctx.split, ctx)
        status = 'unchecked'
        if check:
            fa = hier.flux_assembly(doc, profile=profile, cache_dir=cache_dir)
            status = fa.get('status')
            tries.append(dict(floors=floors, assembly=status,
                              codes=sorted({e.get('code') for e in fa.get('errors') or []})))
            if status not in ('ok', 'unavailable'):
                continue
        else:
            tries.append(dict(floors=floors, assembly=status))
        return doc, floors, tries
    return None, {}, tries


def cli_limits(args):
    """``launch layout leg-limits``: :func:`limits` of an interface, with ``--probe`` the compaction probe build."""
    from .tools import load_profile
    iface = json.loads(Path(args.interface).read_text())
    profile = load_profile(getattr(args, 'profile', None))
    from . import passive_class
    from .cli import flux_cache
    cache = flux_cache(profile, getattr(args, 'cache', None))
    reg = passive_class.registry(profile, cache)
    probe, floors, tries = None, None, None
    if getattr(args, 'probe', False):
        probe, floors, tries = probe_interface(args.generated, args.cell or (iface.get('top') or {}).get('cell') or 'VCO_DUT',
                                               iface, template=args.template, sets=args.set,
                                               cache_dir=getattr(args, 'cache', None), profile=getattr(args, 'profile', None))
    res = limits(iface, args.magnet, reg, probe=probe, floors=floors)
    if tries is not None:
        res['probe'] = tries
    res['interface'] = str(Path(args.interface).resolve())
    res['status'] = 'ok' if res['magnets'] else 'empty'
    if getattr(args, 'out', None):
        Path(args.out).write_text(json.dumps(res, indent=1, default=str))
    return res
