"""`launch layout ring`: fit the TOP rings to a delivered Passive_TOP (hierarchy split, contract 15(b)(c)).

Order (contract 10.5 / 15): Flux assembles Passive_TOP on the interface -> layout-gen recomputes the TOP rings from the
Passive outline -> Flux runs the final EMX with those rings. This module is the middle step:

* reads the ``passive`` section Flux wrote (``interface.flux.json``: magnets[].bounds / legs, pins) and the Passive_TOP
  GDS; the coil bodies come from Flux's report (``coil_bounds``) when given, else the magnet bounds without the legs;
* ring box (docs/LAYOUT.md R2-1): symmetric about the main coil axis, ``assembly.ring_coil_gap`` (30 um) + ring width
  outside every coil body (top, sides, bottom), never smaller than the Active need box (the bottom encloses Active_TOP);
* rebuilds the layout with that ring (engine ``frame.RING_OVERRIDE``: the router lands VDD / VSS, taps and the PGS strap
  on the new ring) and splits it; the M9 VDD ring opens where an M9 shape of the delivered Passive crosses it
  (``hier.vdd_openings``, opening = crossing + M9.S on both sides);
* streams out <TOP>, swaps the temporary Passive_TOP for the delivered cell (GDS level, ``merge_passive``), writes the
  interface (active / top_assembly from this build, passive = Flux's section) with ``follow_revision``, runs Active_TOP
  LVS, <TOP> LVS with Passive_TOP black and the pin check on the merged GDS.

The Active side must not move: its connection points are compared with the interface given (``active_points_same``).
"""
import copy
import json
import struct
from pathlib import Path

from . import hier, layers as _layers
from .gds_read import read_cells


# ------------------------------------------------------------------------------------------------ outline -> ring box
def _trim_legs(box, m):
    """``box`` with each M9 leg's run cut off at its root (a leg running down lifts y0 to the root y, up lowers y1)."""
    x0, y0, x1, y1 = box
    for lg in m.get('legs') or []:
        if lg.get('layer') is None or not lg.get('root') or not lg.get('free_end'):
            continue
        ry, fy = lg['root'][1], lg['free_end'][1]
        if fy < ry:
            y0 = max(y0, ry)
        elif fy > ry:
            y1 = min(y1, ry)
    return (x0, y0, x1, y1)


def _union(boxes):
    return (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))


def magnetic_stream_layers(rules, *uses):
    """Layer and datatype pairs for the requested magnetic geometry uses."""
    pairs = []
    for use in uses:
        name = _layers.layer(rules, use)
        number = _layers.gds_number(rules, name)
        if number is None:
            number = rules.get('gds', {}).get(name)
        if number is None:
            raise ValueError('Missing GDS map for magnetic layer %s' % name)
        roles = _layers.roles_of(rules) or {}
        layer = next((entry for entry in (roles.get('layers') or {}).values()
                      if entry.get('name') == name and entry.get('gds')), None)
        pairs.append(tuple(layer['gds']) if layer else (number, 0))
    return tuple(pairs)


def gds_shapes(passive_gds, cell, layers):
    """Boxes of ``layers`` ((layer, datatype)) of ``cell``, flattened through untransformed srefs, TOP frame."""
    cells = read_cells(passive_gds)
    out = []

    def walk(n, dx, dy):
        c = cells[n]
        for k in layers:
            for b in c['boxes'].get(k, ()):
                out.append((b[0] + dx, b[1] + dy, b[2] + dx, b[3] + dy))
        for r in c['srefs']:
            if not r['angle'] and not r['refl']:
                walk(r['name'], dx + r['xy'][0], dy + r['xy'][1])
    walk(cell, 0.0, 0.0)
    return out


def coil_outline(passive, report=None, shapes=None):
    """({magnet: body}, {magnet: body + centre-tap lead}) in the TOP frame. Body, in this order: Flux report
    ``coil_bounds``; the section's ``coil_bounds``; the real winding of the delivered GDS (``shapes`` = {'body': boxes
    of BODY_LAYERS, 'tap': boxes of TAP_LAYERS}, the boxes overlapping the magnet's bounds, legs cut at their roots: the
    PGS, its M2 lead and the pins never count); else the magnet ``bounds`` with the legs cut. The second map adds the
    centre-tap lead (M7) above the body (the ring keeps the coil gap to it too)."""
    rep = {m['name']: m for m in (report or {}).get('magnets') or []}
    body, full = {}, {}
    for m in passive.get('magnets') or []:
        b = m['bounds']
        bb = (b[0][0], b[0][1], b[1][0], b[1][1])
        mine = lambda lst: [q for q in lst if q[0] < bb[2] and bb[0] < q[2] and q[1] < bb[3] and bb[1] < q[3]]
        win = mine((shapes or {}).get('body') or [])
        tap = mine((shapes or {}).get('tap') or [])
        cb = (rep.get(m['name']) or {}).get('coil_bounds') or m.get('coil_bounds')
        if cb:
            body[m['name']] = (cb[0][0], cb[0][1], cb[1][0], cb[1][1])
        elif win:
            body[m['name']] = _trim_legs(_union(win), m)
        else:
            body[m['name']] = _trim_legs(bb, m)
        if win or tap:
            f = _trim_legs(_union(win + tap), m)
            full[m['name']] = _union([f, body[m['name']]])
        else:
            full[m['name']] = (bb[0], body[m['name']][1], bb[2], bb[3])
    return body, full


def coil_bodies(passive, report=None, shapes=None):
    """{magnet: coil body} (coil_outline)."""
    return coil_outline(passive, report, shapes)[0]


def magnet_roles(passive):
    magnets = passive.get('magnets') or []
    roles = {m['name']: hier.magnet_role(m['name'], m.get('role')) for m in magnets}
    tails = {name for name, role in roles.items() if role == 'tail'}
    priority = {'main': 0, 'tank': 0, 'head': 2}
    main = min((m for m in magnets if m['name'] not in tails),
               key=lambda m: priority.get(roles[m['name']], 1), default=None)
    return main, tails


def ring_box(need, bodies, axis_x, gap, width, tail_gap=None, tails=None):
    """AP ring outer box (user rules 2026-12-01): symmetric about ``axis_x``, ``gap`` + ``width`` outside every main
    magnet's coil body (the centre-tap / tap leads do not count: they only must not hit the ring, ``ct_conflicts``),
    ``tail_gap`` + ``width`` outside a tail coil body (default the same gap), never inside ``need``."""
    half = max(axis_x - need[0], need[2] - axis_x)
    y0, y1 = need[1], need[3]
    for name, b in bodies.items():
        tail = hier.magnet_role(name) == 'tail' if tails is None else name in tails
        g = tail_gap if (tail_gap is not None and tail) else gap
        half = max(half, axis_x - b[0] + g + width, b[2] - axis_x + g + width)
        y0 = min(y0, b[1] - g - width)
        y1 = max(y1, b[3] + g + width)
    return [round(axis_x - half, 3), round(y0, 3), round(axis_x + half, 3), round(y1, 3)]


def ct_conflicts(bodies, full, box, width, vdd_width=0.0):
    """Report (no ring change) where a magnet's centre-tap / tap lead (``full`` minus the body) reaches the ring:
    [{magnet, lead_top / lead_bottom, ring_inner, inside_ap, inside_vdd_ring}] for leads beyond the AP ring inner
    edge; the M7 lead never shares a layer with the M9 VDD ring, but reaching the AP band / VDD landing area is a
    conflict to report. Returns {magnet: {lead_box, gap_to_inner_edge_um, conflict}}."""
    out = {}
    ix0, iy0, ix1, iy1 = box[0] + width, box[1] + width, box[2] - width, box[3] - width
    for name, f in (full or {}).items():
        b = bodies.get(name)
        if b is None or tuple(f) == tuple(b):
            continue
        gaps = [f[0] - ix0, f[1] - iy0, ix1 - f[2], iy1 - f[3]]
        g = round(min(gaps), 3)
        out[name] = {'lead_box': [round(v, 3) for v in f], 'gap_to_inner_edge_um': g, 'conflict': g <= 0,
                     'in_vdd_ring': g <= -(width - vdd_width) if vdd_width else False}
    return out


# ------------------------------------------------------------------------------------------------ GDS records
def _records(data):
    pos = 0
    while pos + 4 <= len(data):
        n, rt, dt = struct.unpack('>HBB', data[pos:pos + 4])
        if n < 4:
            break
        yield rt, data[pos:pos + n]
        pos += n


def _str_rec(rt, s):
    b = s.encode()
    if len(b) % 2:
        b += b'\0'
    return struct.pack('>HBB', 4 + len(b), rt, 6) + b


def _structures(path):
    """(header records, [(name, [records])], tail records) of a GDS file."""
    data = Path(path).read_bytes()
    head, structs, cur, name = [], [], None, None
    for rt, rec in _records(data):
        if rt == 0x05:                       # BGNSTR
            cur = [rec]
        elif cur is None:
            if rt != 0x04:
                head.append(rec)
        else:
            if rt == 0x06:
                name = rec[4:].rstrip(b'\0').decode()
            cur.append(rec)
            if rt == 0x07:                   # ENDSTR
                structs.append((name, cur))
                cur = None
    return head, structs


def _units(head):
    for rec in head:
        if rec[2] == 0x03:
            from .gds_read import _real8
            return _real8(rec[12:20]) / 1e-6          # um per db unit
    return 1e-3


def _rename(recs, names):
    out = []
    for rec in recs:
        rt = rec[2]
        if rt in (0x06, 0x12):
            n = rec[4:].rstrip(b'\0').decode()
            if n in names:
                rec = _str_rec(rt, names[n])
        out.append(rec)
    return out


def _boundary(layer, b, dbu):
    pts = [(b[0], b[1]), (b[2], b[1]), (b[2], b[3]), (b[0], b[3]), (b[0], b[1])]
    xy = b''.join(struct.pack('>ii', int(round(x / dbu)), int(round(y / dbu))) for x, y in pts)
    return [struct.pack('>HBB', 4, 0x08, 0), struct.pack('>HBBh', 6, 0x0D, 2, layer), struct.pack('>HBBh', 6, 0x0E, 2, 0),
            struct.pack('>HBB', 4 + len(xy), 0x10, 3) + xy, struct.pack('>HBB', 4, 0x11, 0)]


def _text(layer, x, y, s, dbu):
    xy = struct.pack('>ii', int(round(x / dbu)), int(round(y / dbu)))
    return [struct.pack('>HBB', 4, 0x0C, 0), struct.pack('>HBBh', 6, 0x0D, 2, layer), struct.pack('>HBBh', 6, 0x16, 2, 0),
            struct.pack('>HBB', 12, 0x10, 3) + xy, _str_rec(0x19, s), struct.pack('>HBB', 4, 0x11, 0)]


def merge_passive(top_gds, passive_gds, passive_cell, target, out_gds, pins=None, text_layers=None, prefix='FX_'):
    """Write ``out_gds`` = ``top_gds`` with structure ``target`` (the temporary Passive_TOP) replaced by
    ``passive_cell`` of ``passive_gds`` and its sub-cells (renamed ``prefix`` + name when the name exists in
    ``top_gds``). Sub-cells of the old target that nothing else uses are dropped. ``pins``: [(name, layer, box)] written
    as pin shapes + text labels into the new Passive_TOP when its GDS carries none (``text_layers``: rules gds.pin_text).
    Returns {'cells', 'labels_added', 'dropped'}."""
    h1, s1 = _structures(top_gds)
    h2, s2 = _structures(passive_gds)
    by2 = dict(s2)
    if passive_cell not in by2:
        raise ValueError('cell %s not in %s (cells: %s)' % (passive_cell, passive_gds, sorted(by2)))
    kids, todo = [], [passive_cell]

    def refs(recs):
        return [rec[4:].rstrip(b'\0').decode() for rec in recs if rec[2] == 0x12]
    while todo:
        n = todo.pop()
        for r in refs(by2[n]):
            if r not in kids and r != passive_cell:
                kids.append(r)
                todo.append(r)
    have = {n for n, _ in s1}
    names = {passive_cell: target}
    for k in kids:
        names[k] = prefix + k if k in have else k
    # sub-cells of the old target used by nothing else
    by1 = dict(s1)
    used_elsewhere = set()
    for n, recs in s1:
        if n != target:
            used_elsewhere.update(refs(recs))
    old_kids, todo = set(), [target]
    while todo:
        n = todo.pop()
        for r in refs(by1.get(n, [])):
            if r not in old_kids:
                old_kids.add(r)
                todo.append(r)
    drop = {k for k in old_kids if k not in used_elsewhere}
    dbu = _units(h1)
    if abs(_units(h2) - dbu) > 1e-12:
        raise ValueError('database units differ: %s vs %s' % (dbu, _units(h2)))
    new_p = _rename(by2[passive_cell], names)
    added = 0
    texts = read_cells(passive_gds)[passive_cell]['texts']
    if pins and not texts:
        body = new_p[:-1]
        for name, layer, b in pins:
            # pin shape + label on the pin layer (the LVS black-box port layers BBPIN<k> = 130 + k / 126)
            body += _boundary(text_layers[layer], b, dbu)
            body += _text(text_layers[layer], (b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0, name, dbu)
            added += 1
        new_p = body + [new_p[-1]]
    out = list(h1)
    for n, recs in s1:
        if n == target:
            for k in kids:
                out += _rename(by2[k], names)
            out += new_p
        elif n not in drop:
            out += recs
    out.append(struct.pack('>HBB', 4, 0x04, 0))
    Path(out_gds).write_bytes(b''.join(out))
    return {'cells': [names[k] for k in kids] + [target], 'labels_added': added, 'dropped': sorted(drop)}


def passive_m9(passive_gds, cell, m9=(39, 60)):
    """M9 drawing boxes of ``cell`` (flattened through untransformed srefs; Passive_TOP sub-cells are via masters)."""
    return gds_shapes(passive_gds, cell, (m9,))


# ------------------------------------------------------------------------------------------------ the flow
def active_points_same(a, b, tol=0.006):
    """Connection points (name -> rects) of two active sections: [] when equal, else the differences."""
    def pts(s):
        return {p['name']: [[round(v, 3) for xy in r for v in xy] for r in p.get('rects') or [p['bbox']]]
                for p in s.get('connection_points') or []}
    pa, pb = pts(a), pts(b)
    diff = []
    for n in sorted(set(pa) | set(pb)):
        ra, rb = pa.get(n), pb.get(n)
        if ra is None or rb is None or len(ra) != len(rb) or any(abs(x - y) > tol for u, v in zip(ra, rb) for x, y in zip(u, v)):
            diff.append({'point': n, 'interface': ra, 'now': rb})
    return diff


def run(generated, interface, passive_gds, passive_interface, out, cell='VCO_DUT', lib=None, passive_cell=None,
        passive_report=None, cache_dir=None, profile=None, tools=None, drc=False, log=None, template=None, sets=None,
        options_record=None, lvs_scope='all', precheck_only=False, leg_seed=None):
    """The whole step (module doc). Returns the receipt (also ``<out>/ring-receipt.json``).

    Without ``passive_gds`` (self mode, G45: before Flux has assembled the placement layout-gen chose) the ring is fitted
    to the build's own magnets (temporary Passive_TOP: Flux coils from the template, legacy legs) and the result is
    exported and verified like ``launch layout lvs --hierarchy split`` (sub-cell LVS included) with the interface
    revisions continued from ``interface``.

    api 1.24 (RCopt layout validation): ``sets`` (launch-style --set items, the --options file's first; typed by the registry like
    every build) apply to every build of the step; ``options_record`` goes into the receipt; ``lvs_scope`` 'top' runs
    the two-level LVS only (receipt ``lvs_cells: skipped``); the receipt's ``precheck`` (``precheck``: points moved
    against the interface, ring change, predicted EM dependency / em_status) is computed from the Python build before
    any EDA tool, and ``precheck_only`` returns right there (status ``precheck``).

    ``leg_seed`` (layout validation P1-2): the interface (dict / path) whose leg targets this ring must honour (the tuned plan);
    with it, and with the leg targets of ``interface`` / ``passive_interface`` themselves, the compaction gaps the
    build applies are checked before any build (``leg_geometry.check_layout_sets``): missing gaps raise
    LegGeometryError instead of a pin check failure after the ring."""
    from . import cli, flow
    from .. import lvs_cdl
    from .tools import Tools
    log = log or (lambda m: None)
    out = Path(out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    tools = tools or Tools(out, pdk=cli.design_pdk(generated), profile=profile)
    prev = json.loads(Path(interface).read_text())
    rec = {'schema': 'vco.layout.ring.v1', 'generated': str(generated), 'interface_in': str(interface), 'template': template,
           'lvs_scope': lvs_scope}
    if options_record is not None:
        rec['options'] = options_record
    if sets:
        rec['sets'] = list(sets)
    # api 1.23.1: both modes build the Active on the coils the interface records (Flux design parameters, Flux leg
    # width, G49 coil-end / feed boxes), as plan --interface does, so the same design + interface give the same Active
    from . import leg_geometry
    seeds = [json.loads(Path(p).read_text()) if not isinstance(p, dict) else p for p in (passive_interface, leg_seed) if p]
    rec['leg_layout_sets'] = leg_geometry.check_layout_sets(prev, seeds, where='layout ring') or None
    if leg_seed is not None:
        rec['leg_seed'] = str(leg_seed) if not isinstance(leg_seed, dict) else 'dict'
    override, points, dfi = interface_inputs(generated, prev, template)
    if dfi is not None:
        rec['designs_from_interface'] = dfi
        log('%s mode: coil designs from the interface (%s)' % ('self' if passive_gds is None else 'passive-gds',
                                                               ', '.join(sorted(k for k in dfi if k != 'unmapped'))))
    # 1) the Active need box and the rules from a plain split build (api 1.23, G49: without the interface's coil-end /
    #    feed boxes; they are kept only where the coil is the one the interface records, resolve_out_boxes)
    ctx0, _ = cli.build(generated, cell, template=template, sets=sets, cache_dir=cache_dir, profile=profile, log=log,
                        hierarchy=hier.SPLIT, template_override=override, pin_mode=hier.interface_pin_mode(prev))
    if points is not None:
        points = resolve_out_boxes(ctx0, points, rec.get('designs_from_interface'), log=log)
    if passive_gds is None:
        return _run_self(rec, ctx0, generated, interface, prev, out, cell, lib, cache_dir, profile, tools, drc, log, template,
                         override, points, sets=sets, lvs_scope=lvs_scope, precheck_only=precheck_only)
    if not passive_interface:
        raise ValueError('--passive-gds needs --passive-interface (the passive section Flux wrote)')
    fl = json.loads(Path(passive_interface).read_text())
    psec = fl.get('passive') or fl
    rep = json.loads(Path(passive_report).read_text()) if passive_report else None
    cells = read_cells(passive_gds)
    if passive_cell is None:
        tops = set(cells) - {r['name'] for c in cells.values() for r in c['srefs']}
        if len(tops) != 1:
            raise ValueError('Passive GDS %s has top cells %s: give --passive-cell' % (passive_gds, sorted(tops)))
        passive_cell = tops.pop()
    rec.update(passive_gds=str(passive_gds), passive_cell=passive_cell, passive_interface=str(passive_interface))
    shapes = {'body': gds_shapes(passive_gds, passive_cell, magnetic_stream_layers(ctx0.rules, 'coil_body', 'coil_crossing')),
              'tap': gds_shapes(passive_gds, passive_cell, magnetic_stream_layers(ctx0.rules, 'coil_tap'))}
    if psec.get('source') == NATIVE_MURPHY:
        import hashlib
        digest = hashlib.sha256(Path(passive_gds).read_bytes()).hexdigest()
        if passive_cell != psec['cell'] or digest != psec['em']['native_passive_gds_sha256']:
            raise ValueError('Native Murphy Passive GDS differs from its EM delivery')
        ctx, top = ctx0, ctx0.split.top
        replay_native_passive(hier.interface(ctx.split, ctx), fl)
        rec['ring'] = {'mode': 'frozen-native', 'box': prev['top_assembly']['gnd_ring']['outer']}
        main, bodies = None, {}
    else:
        box, main, bodies, rec['ring'] = _fit(ctx0, psec, rep, shapes)
        for k, v in rec['ring']['leads'].items():
            if v['conflict']:
                log('ring: %s lead %s reaches the AP ring (inner edge gap %s um): not moved, report' % (k, v['lead_box'], v['gap_to_inner_edge_um']))
        log('ring %s (was %s)' % (box, rec['ring']['previous_box']))
        # Rebuild on that ring, opening the VDD ring against the delivered Passive M9.
        pm9 = passive_m9(passive_gds, passive_cell)
        ctx, top = cli.build(generated, cell, template=template, sets=sets, cache_dir=cache_dir, profile=profile, log=log,
                             hierarchy=hier.SPLIT, ring_box=box, passive_m9=pm9, template_override=override, point_boxes=points,
                             pin_mode=hier.interface_pin_mode(prev))
    sp = ctx.split
    # api 1.24: the pre-assembly check on the Python build, before any EDA tool
    pre = hier.interface(sp, ctx, extra={'library': lib or 'RING_' + cell})
    pre['passive'] = psec
    rec['precheck'] = precheck(prev, pre, profile=profile, cache_dir=cache_dir)
    if precheck_only:
        rec['status'] = 'precheck'
        (out / 'ring-receipt.json').write_text(json.dumps(rec, indent=1, default=str))
        return rec
    rec['decap'] = ctx.report.get('decap')          # api 1.12: always (DS schematic cdl --decap-from, audit I-1)
    rec['vdd_ring_open'] = sp.report.get('vdd_ring_open')
    # 3) export (SKILL -> OA -> GDS), swap Passive_TOP
    lib = lib or 'RING_' + cell
    libpath = out / 'oa' / lib
    libpath.parent.mkdir(parents=True, exist_ok=True)
    from . import skill
    il = skill.script(lib, str(libpath), top, replace=True)
    ok, logf, lines = tools.skill(il, 'gen_' + top.name, libs={lib: str(libpath)})
    rec.update(skill_ok=ok, skill_log=str(logf))
    if not ok:
        rec['status'] = 'fail'
        rec['error'] = [l for l in lines if 'Error' in l or 'FAIL' in l][:10]
        (out / 'ring-receipt.json').write_text(json.dumps(rec, indent=1, default=str))
        return rec
    raw = tools.strmout(lib, top.name, out / (top.name + '.temporary_passive.gds'), {lib: str(libpath)})
    pins = [(p['name'], p['layer'], (p['bbox'][0][0], p['bbox'][0][1], p['bbox'][1][0], p['bbox'][1][1]))
            for p in psec.get('pins') or []]
    gds = out / (top.name + '.gds')
    rec['merge'] = merge_passive(raw, passive_gds, passive_cell, sp.passive.name, gds, pins=pins,
                                 text_layers=ctx.rules['gds']['pin_text'])
    rec['gds'] = str(gds)
    # 4) interface: active / top_assembly from this build, passive = the delivered section; the ring's coil gap is
    #    measured to the delivered coil body (the build still carries the legacy coil)
    if main is not None and main['name'] in bodies:
        ctx.report['engine']['ring']['coil'] = list(bodies[main['name']])
    doc = hier.interface(sp, ctx, extra={'gds': str(gds), 'library': lib})
    doc['passive'] = psec
    if psec.get('source') == NATIVE_MURPHY:
        rec['contact_strips'] = sp.report.get('contact_strips')
    else:
        rec['contact_strips'] = hier.reclear_contact_strips(doc, sp, profile=profile, cache_dir=cache_dir)
    doc['versions']['passive_gds'] = str(passive_gds)
    doc = hier.follow_revision(doc, prev)
    rec['active_points_changed'] = active_points_same(prev['active'], doc['active'])
    (out / 'interface.json').write_text(json.dumps(doc, indent=1, default=str))
    rec['interface'] = str(out / 'interface.json')
    rec['revision'] = {k: doc[k]['revision'] for k in ('active', 'top_assembly', 'passive')}
    rec['revision']['file'] = doc['revision']
    rec['ring_hash'] = doc['top_assembly']['ring_hash']
    rec['em_dep'] = hier.em_report(doc, profile=profile, cache_dir=cache_dir)      # api 1.14, contract §18
    # 5) checks on the merged GDS: pin check (interface), Active_TOP LVS, <TOP> LVS with Passive_TOP black
    rec['pin_check'] = hier.check_pins(gds, doc)
    src = lvs_cdl.write(ctx.phys['meta']['generated'], out / 'source' / (ctx.top + '.cdl'), cell=ctx.top,
                        decap=doc, hierarchy=hier.SPLIT)
    rec['decap_cdl'] = flow.assert_decap_cdl(src['cdl'], rec['decap'])
    rec['mos_models'] = flow.publish_mos_models(src, out)
    names = set(src['hierarchy'].values())
    act_cells = [c.name for c in sp.active.children() if c.name in names]
    r = tools.lvs(gds, sp.active.name, src['cdl'], out / 'lvs_active', extra_svrf=flow.ACTIVE_SVRF,
                  hcells=[(n, n) for n in act_cells], src_top=sp.active.name)
    rec['lvs_active'] = {k: r.get(k) for k in ('verdict', 'report', 'errors')}
    r = tools.lvs(gds, top.name, src['cdl'], out / 'lvs', extra_svrf=Path(src['svrf']).read_text(),
                  hcells=[(n, n) for n in act_cells + [sp.active.name, sp.passive.name]])
    rec['lvs'] = {k: r.get(k) for k in ('verdict', 'report', 'errors')}
    # api 1.13: the sub-cells alone as in self mode (they were only compared there before)
    rec['lvs_cells'] = 'skipped' if lvs_scope == 'top' else flow.lvs_subcells(tools, gds, sp.active, names, src['cdl'], out)
    cells_ok = lvs_scope == 'top' or all(v.get('verdict') == 'PASS' for v in rec['lvs_cells'].values())
    if drc:
        r = tools.drc(gds, top.name, out / 'drc', switches_off=ctx.rules['drc']['module_switches_off'])
        rec['drc'] = {k: r.get(k) for k in ('total', 'rules', 'report')}
    ok = rec['lvs']['verdict'] == 'PASS' and rec['lvs_active']['verdict'] == 'PASS' and rec['pin_check']['status'] == 'ok' \
        and cells_ok and not rec['active_points_changed'] and (rec['vdd_ring_open'] or {}).get('connectivity', {}).get('connected', True)
    rec['status'] = 'ok' if ok else 'fail'
    log('ring: LVS %s / Active %s, pin check %s, interface rev %s' % (rec['lvs']['verdict'], rec['lvs_active']['verdict'],
                                                                      rec['pin_check']['status'], rec['revision']))
    (out / 'ring-receipt.json').write_text(json.dumps(rec, indent=1, default=str))
    return rec


NATIVE_MURPHY = 'native_murphy_r3'


def replay_native_passive(current, frozen):
    original, rebuilt = frozen['passive'], current['passive']
    if (not rebuilt.get('murphy_inner_rails') or
            any(rebuilt.get(k) != original.get(k) for k in ('assembly_hash', 'cell', 'pins', 'port_order')) or
            current['top_assembly']['ring_hash'] != frozen['top_assembly']['ring_hash']):
        raise ValueError('Rebuilt Murphy Passive or ring differs from the frozen EM geometry')
    current['passive'] = copy.deepcopy(original)
    return current


def interface_inputs(generated, interface, template=None):
    """(template_override, point_boxes, record) of a delivered interface file (path or dict) for a build of
    ``generated`` with ``template``: when Flux wrote its passive section back (``flux_written``), every magnet's coil
    is Flux's design (``designs_from_interface``: parameters + model + layers as given, no grid snap, the main coil's
    legs at Flux's drawn leg width) and the coil-end / feed points (``__OUT``, ``VDD__CT``) keep the interface boxes
    (Flux's pins; the Flux terminal stub may be wider) where the coil is the one the interface records, else they are
    recomputed from the new coil (``resolve_out_boxes``, api 1.23, G49). Placement stays with the template rules. Without a Flux
    section: (None, None, None), the template is used as it is. Shared by ``launch layout ring`` self mode and
    ``launch layout plan --interface`` / ``api.session(interface=)`` (api 1.11)."""
    prev = interface if isinstance(interface, dict) else json.loads(Path(interface).read_text())
    if (prev.get('passive') or {}).get('source') == NATIVE_MURPHY:
        return None, None, None  # Rebuild the opt-in template and verify its native geometry.
    if not flux_written(prev.get('passive')):
        return None, None, None
    graph = json.loads((Path(generated) / 'graph.json').read_text())
    from . import floorplan
    from .ctx import design_pdk
    pdk = design_pdk(generated)
    tpl = floorplan.load_template(graph.get('family'), graph.get('variant'), template, pdk=pdk)
    dflt = floorplan.load_template(graph.get('family'), graph.get('variant'), None, pdk=pdk) if template else tpl
    override, rec = designs_from_interface(prev['passive'], tpl, dflt)
    # W5a: leg targets that took length out of the Active stack (compaction gaps) apply to every build on the interface
    from . import leg_geometry
    gaps = leg_geometry.template_override(prev)
    if gaps:
        override = floorplan._merge(override, gaps)
        rec['leg_layout_sets'] = {k: v for k, v in gaps.items() if k != 'params'}
    # A delivered PGS pin is part of the EM reference plane. Try that landing
    # before routing a new one when rebuilding Active around the same coil.
    pgs = (prev.get('top_assembly') or {}).get('pgs_ground') or {}
    if (tpl.get('frame') or {}).get('shield') and pgs.get('pin_layer') == _layers.layer(
            {'pdk': (prev.get('top') or {}).get('technology') or 'demo_a'}, hier.PGS_PIN_LAYER) and pgs.get('pins'):
        override.setdefault('frame', {}).setdefault('shield', {})['_pgs_pins'] = pgs['pins']
    points = {p['name']: tuple(b[0]) + tuple(b[1])
              for p in (prev.get('active') or {}).get('connection_points') or [] if p.get('kind') in ('output', 'feed')
              for b in [(p.get('contact_rects') or [p['bbox']])[0]]}
    return override, points, rec


def resolve_out_boxes(ctx0, points, record=None, log=None):
    """G49 (api 1.23): which coil-end / feed boxes of a delivered interface (``__OUT``, ``VDD__CT``: ``points`` from
    ``interface_inputs``) a build keeps. ``ctx0``: the split build without them (its own boxes = coil terminal x leg
    overlap, as every other connection point). Per magnet the interface boxes are kept when the coil is the one the
    interface records: every Flux design parameter applied as written (``record`` differences: none kept from the
    template) and, for every such point, the outer edge of the new box along the lead (bottom of a box below the coil
    centre, top of one above) equal to the interface's (1 nm); else the boxes are recomputed (the new build's own,
    dropped from the returned dict). Writes ``record['out_boxes']`` = {status: kept | recomputed, reason, magnets:
    {name: {status, reason, points: {name: {interface, built}}}}}. Returns the boxes to keep (dict, maybe empty)."""
    log = log or (lambda m: None)
    sp = ctx0.split
    built = {p['name']: p for p in sp.pins if p.get('kind') in ('output', 'feed')}
    centre = {i.name: i.y for i in sp.passive.insts}
    out, mags = {}, {}
    for name, ib in sorted((points or {}).items()):
        p = built.get(name)
        mag = (p or {}).get('magnet') if isinstance((p or {}).get('magnet'), str) else None
        m = mags.setdefault(mag or '?', {'points': {}, 'problems': []})
        if p is None:
            m['problems'].append('%s: no such point in this build' % name)
            continue
        nb = tuple((p.get('contact_rects') or [p['box']])[0])
        below = (nb[1] + nb[3]) / 2.0 < centre.get(mag, 0.0)
        ei, en = (ib[1], nb[1]) if below else (ib[3], nb[3])
        m['points'][name] = {'interface': [round(v, 4) for v in ib], 'built': [round(v, 4) for v in nb],
                             'edge': 'bottom' if below else 'top'}
        if abs(ei - en) > 1e-3:
            m['problems'].append('%s %s edge %.4g in the interface, %.4g in this build' % (name, m['points'][name]['edge'], ei, en))
        elif not hier._pos(tuple(ib), tuple(p['box'])):
            # same outer edge but beside this coil's terminal (a TAP landing moved along the lead edge, e.g. a switch
            # back from a structure whose taps left the axis): keeping it would put the pin off the coil
            m['problems'].append('%s interface box %s off this build\'s terminal %s'
                                 % (name, [round(v, 4) for v in ib], [round(v, 4) for v in p['box']]))
    for mag, m in mags.items():
        tpl_used = [d['key'] for d in ((record or {}).get(mag) or {}).get('differences') or [] if d.get('used') == 'template']
        if tpl_used:
            m['problems'].insert(0, 'design parameters %s taken from the template, not as Flux wrote them' % tpl_used)
        if (record or {}).get(mag) is None:
            m['problems'].insert(0, 'no Flux design for %s in the interface' % mag)
        elif record[mag].get('switched'):
            # contract §27.5: another structure: its coil-end / feed / TAP terminals are where the new coil puts them
            m['problems'].insert(0, 'structure switched %(from)s -> %(to)s' % record[mag]['switched'])
        m['status'] = 'recomputed' if m['problems'] else 'kept'
        m['reason'] = '; '.join(m['problems']) if m['problems'] else \
            'Flux design as written and the coil-end / feed edges equal to the interface'
        del m['problems']
        if m['status'] == 'kept':
            for name in m['points']:
                out[name] = points[name]
        else:
            log('G49: %s coil-end / feed boxes recomputed from this build (%s)' % (mag, m['reason']))
    status = 'kept' if all(m['status'] == 'kept' for m in mags.values()) else 'recomputed'
    res = {'status': status, 'reason': '; '.join('%s: %s' % (k, v['reason']) for k, v in sorted(mags.items())),
           'magnets': mags}
    if record is not None:
        record['out_boxes'] = res
    return out


def precheck(prev, new, profile=None, cache_dir=None):
    """Pre-assembly check (api 1.24, RCopt layout validation) of a new split build against the interface it continues, before
    any EDA tool: ``prev`` the interface file, ``new`` the interface of the Python build (its ``passive`` section: Flux's
    delivered one in --passive-gds mode, else the temporary one). Returns {points_moved: [{point, interface, now}]
    (connection points whose box changed, appeared or went), ring_changed (top_assembly.ring_hash differs), ring_hash
    {interface, new}, em_dep_changed, em_dep_hash {record, new}, em_status, em_stale}: the EM view takes the passive
    section that will carry the EM record -- ``new``'s when it is Flux's (has ``em``), else ``prev``'s -- on the new
    active / top_assembly (``hier.em_stale_sections`` with the pinned Flux); no EM record: em_status missing and
    em_dep_changed compares the EM dependency of ``prev`` and of the new build. Never raises."""
    def pts(doc):
        return {p['name']: p.get('bbox') for p in ((doc.get('active') or {}).get('connection_points') or []) +
                ((doc.get('top_assembly') or {}).get('connection_points') or [])}
    a, b = pts(prev), pts(new)
    out = {'points_moved': [{'point': n, 'interface': a.get(n), 'now': b.get(n)} for n in sorted(set(a) | set(b))
                            if a.get(n) != b.get(n)]}
    ra, rb = (prev.get('top_assembly') or {}).get('ring_hash'), (new.get('top_assembly') or {}).get('ring_hash')
    out.update(ring_changed=ra != rb, ring_hash={'interface': ra, 'new': rb})
    try:
        psec = new.get('passive') if (new.get('passive') or {}).get('em') else prev.get('passive')
        probe = dict(new, passive=psec)
        em = (psec or {}).get('em')
        if em:
            st = hier.em_stale_sections(probe, profile=profile, cache_dir=cache_dir)
            dep = hier.flux_em_dependency(probe, profile=profile, cache_dir=cache_dir)
            out.update(em_status=hier._status_of_stale(st), em_stale=st,
                       em_dep_hash={'record': em.get('em_dep_hash'), 'new': dep.get('em_dep_hash')},
                       em_dep_changed=bool(em.get('em_dep_hash')) and dep.get('em_dep_hash') != em.get('em_dep_hash')
                       if dep.get('status') == 'ok' else None)
        else:
            d0 = hier.flux_em_dependency(prev, profile=profile, cache_dir=cache_dir)
            d1 = hier.flux_em_dependency(probe, profile=profile, cache_dir=cache_dir)
            out.update(em_status='missing', em_stale=None,
                       em_dep_hash={'record': d0.get('em_dep_hash'), 'new': d1.get('em_dep_hash')},
                       em_dep_changed=(d0.get('em_dep_hash') != d1.get('em_dep_hash'))
                       if d0.get('status') == d1.get('status') == 'ok' else None)
    except Exception as e:      # noqa: BLE001 - a precheck never stops the flow
        out.update(em_status='unknown', em_dep_changed=None, error='%s: %s' % (type(e).__name__, e))
    return out


def build_on_interface(generated, cell, template=None, sets=None, cache_dir=None, profile=None, log=None,
                       override=None, points=None, record=None, pin_mode=None):
    """(ctx, top, ring record) of a split build on a delivered interface (``launch layout plan --interface``,
    ``api.session(interface=)``, api 1.11.1): the coils / points of ``interface_inputs`` and the AP ring by the
    ``launch layout ring`` self-mode rule (``_fit``, user rules 2026-12-01: 30 um + ring width outside the main coil
    body, ``assembly.ring_tail_gap`` outside a tail coil, leads only reported; symmetric about the main coil axis, never
    inside the Active need box): a first build without the interface's coil-end / feed boxes gives the Active need box,
    the magnets and the G49 decision (``resolve_out_boxes``, written to ``record``), the second is drawn on the fitted
    ring with the boxes kept, so PGS_GND, the VDD ring and the VSS landing follow it."""
    from . import cli
    kw = dict(template=template, sets=sets, cache_dir=cache_dir, profile=profile, log=log, hierarchy=hier.SPLIT,
              template_override=override, pin_mode=pin_mode)
    ctx0, _ = cli.build(generated, cell, **kw)
    if points is not None:          # api 1.23, G49: keep the interface's coil-end / feed boxes only for the same coil
        points = resolve_out_boxes(ctx0, points, record, log=log)
    box, _, _, rr = _fit(ctx0, hier.interface(ctx0.split, ctx0)['passive'])
    ctx, top = cli.build(generated, cell, ring_box=box, point_boxes=points, **kw)
    return ctx, top, rr


def flux_written(psec):
    """True when the passive section is Flux's (owner flux, or magnets carrying a Flux design with parameters)."""
    psec = psec or {}
    return str(psec.get('owner', '')).startswith('flux') or any(((m.get('design') or {}).get('parameters'))
                                                                 for m in psec.get('magnets') or [])


def _section_of(tpl, magnet):
    """Find the magnet's template request, using the configured instance for top-level sections."""
    name = magnet['name']
    if hier.magnet_role(name, magnet.get('role')) == 'tail':
        return ('tail', 'inductor') if isinstance((tpl.get('tail') or {}).get('inductor'), dict) else None
    for key, default in (('inductor', 'L_TANK'), ('transformer', 'L_XFMR')):
        if key in tpl and tpl[key].get('instance', default) == name:
            return (key,)
    return None


def _get(tpl, path):
    for k in path:
        tpl = (tpl or {}).get(k)
    return tpl or {}


def designs_from_interface(psec, tpl, default_tpl=None):
    """Template override from the magnet designs Flux wrote back into the interface (self mode): each magnet's coil
    parameters (``design.parameters``, plus ``model`` and ``layers``) replace the template's, None values skipped.
    Placement (origin / orientation) stays with the template rules. A tail coil (placed by layout-gen) keeps a value the
    ``--template`` file sets explicitly (differs from ``default_tpl``, the structure's own template). A key the template
    section holds only in its ``flux_design.parameters`` is not flattened (``flux_only``). Returns
    (override, record): record = {magnet: {section, applied: [keys], differences: [{key, template, flux, used}],
    flux_only?: [keys]}},
    'unmapped': [magnet names without a template section]."""
    over, rec, unmapped = {}, {}, []
    for m in (psec or {}).get('magnets') or []:
        d = m.get('design') or {}
        par = dict(d.get('parameters') or {})
        if not par:
            continue
        for k in ('model', 'layers'):
            if d.get(k) is not None:
                par[k] = d[k]
        path = _section_of(tpl, m)
        if path is None:
            unmapped.append(m['name'])
            continue
        cur, dflt = _get(tpl, path), _get(default_tpl, path) if default_tpl is not None else None
        sw = switched_section(m, cur)
        if sw is not None:
            # contract §27: the magnet was switched to another structure of its class: the Flux design verbatim
            sec, r = sw
            node = over
            for k in path[:-1]:
                node = node.setdefault(k, {})
            node[path[-1]] = sec
            rec[m['name']] = dict(r, section='.'.join(path), applied=sorted(k for k, v in sec.items() if v is not None),
                                  differences=[])
            continue
        sec, diffs, applied, flux_only = {}, [], [], []
        fd_par = (cur.get('flux_design') or {}).get('parameters') or {}
        for k, v in sorted(par.items()):
            if v is None:
                continue
            if k not in cur and k in fd_par:
                # a key the template keeps only in its verbatim Flux design (flux_design.parameters) is not a
                # layout-gen value of this structure (murphy cmos_r3 / r5f stacked transformer: coupling_gap 0,
                # outside the planar 1..50 um range): it stays Flux's, not flattened into the plan section
                flux_only.append(k)
                continue
            t = cur.get(k)
            explicit = path[0] == 'tail' and dflt is not None and k in cur and cur.get(k) != dflt.get(k)
            if t is not None and t != v:
                used = 'template' if explicit else 'flux'
                diffs.append({'key': k, 'template': t, 'flux': v, 'used': used})
                if explicit:
                    continue
            sec[k] = v
            applied.append(k)
        node = over
        for k in path[:-1]:
            node = node.setdefault(k, {})
        node[path[-1]] = sec
        rec[m['name']] = {'section': '.'.join(path), 'applied': applied, 'differences': diffs}
        if flux_only:
            rec[m['name']]['flux_only'] = flux_only
        # the main coil's legs keep the width Flux draws them with (magnets[].legs width_um), not the coil winding
        # width: the leg corridor fixes the Active side (htA: winding 11 um, legs 9 um as before)
        if path == ('inductor',):
            lw = sorted({float(l['width_um']) for l in m.get('legs') or [] if l.get('layer') == 'M9' and l.get('width_um')})
            if len(lw) == 1:
                was = (tpl.get('anchors') or {}).get('legs', {}).get('width', 'lead')
                over.setdefault('anchors', {}).setdefault('legs', {})['width'] = lw[0]
                rec[m['name']]['leg_width'] = {'template': was, 'used': lw[0], 'source': 'magnets[].legs width_um'}
    if unmapped:
        rec['unmapped'] = unmapped
    return over, rec


# template section keys that are layout-gen's, not Flux parameters (kept when a switched design replaces the section)
LAYOUT_KEYS = ('cell', 'instance', 'ports', 'leg_width')


def switched_section(magnet, cur):
    """(template section override, record) of an interface magnet that a structure switch moved off the template's
    structure (contract §27.5: ``structure`` differs from the template section's ``model`` and ``alternatives`` holds
    the earlier structures), else None. The override carries the Flux design verbatim (``flux_design``), its
    parameters flattened for the plan checks (template keys the new design lacks removed), and ``orient_move``: the
    move from the orientation the template structure had (``alternatives[<template model>].orientation``) to the
    magnet's orientation."""
    from . import passive_class
    d = magnet.get('design') or {}
    structure = magnet.get('structure') or d.get('model')
    alts = magnet.get('alternatives') or {}
    tmodel = cur.get('model')
    if not structure or not tmodel or structure == tmodel:
        return None
    # layout validation P1-2: a magnet on another structure than the template's is drawn as Flux designed it even when its
    # switch memory (alternatives) was lost (an interface written before carry_class_memory, or by hand): the
    # orientation move is then unknown (R0, recorded) -- never the template generator on a foreign structure
    par = dict(d.get('parameters') or {})
    sec = {k: None for k in cur if k not in LAYOUT_KEYS and k not in par}
    sec.update(par)
    sec.update(model=structure, layers=d.get('layers'), flux_design={'model': structure, 'parameters': par,
                                                                     'layers': d.get('layers')})
    base = (alts.get(tmodel) or {}).get('orientation')
    rec = {'switched': {'from': tmodel, 'to': structure}}
    if base is None:
        rec['switched']['orientation'] = 'no alternatives record of %s: orientation move unknown, R0 used' % tmodel
        rec.setdefault('warnings', []).append('%s: structure %s differs from the template model %s and the interface '
                                              'has no alternatives record of it (switch memory lost): Flux design '
                                              'drawn, orientation move R0' % (magnet.get('name'), structure, tmodel))
        move = 'R0'
    else:
        move = passive_class.move_between(base, magnet.get('orientation', 'R0'))
    if move != 'R0':
        sec['orient_move'] = move
    else:
        sec['orient_move'] = None
    rec['switched']['orient_move'] = move
    return sec, rec


def _fit(ctx0, psec, rep=None, shapes=None):
    """Fit the ring and return its box, main magnet, coil bodies and receipt."""
    from . import params
    rg = ctx0.report['engine']['ring']
    need, w = rg['need'], rg['width']
    with params.active(ctx0.params):
        gap, tgap, vw = (params.get('assembly.ring_coil_gap'), params.get('assembly.ring_tail_gap'),
                         params.get('assembly.vdd_ring_width'))
    bodies, full = coil_outline(psec, rep, shapes)
    main, tails = magnet_roles(psec)
    axis = main['origin'][0] if main else rg.get('axis_x', 0.0)
    box = ring_box(need, bodies, axis, gap, w, tail_gap=tgap, tails=tails)
    return box, main, bodies, {'need': need, 'coil_bodies': {k: list(v) for k, v in bodies.items()}, 'gap_um': gap,
                               'tail_gap_um': tgap, 'width_um': w, 'axis_x': axis, 'box': box, 'previous_box': rg['box'],
                               'leads': ct_conflicts(bodies, full, box, w, vw)}


def _run_self(rec, ctx0, generated, interface, prev, out, cell, lib, cache_dir, profile, tools, drc, log, template,
              override=None, points=None, sets=None, lvs_scope='all', precheck_only=False):
    from . import cli, flow
    psec = hier.interface(ctx0.split, ctx0)['passive']
    if rec.get('designs_from_interface') is not None:
        # placement is the template's; it should be what the interface holds (Flux assembled that)
        was = {m['name']: (m.get('origin'), m.get('orientation')) for m in (prev.get('passive') or {}).get('magnets') or []}
        rec['designs_from_interface']['placement'] = [
            {'magnet': m['name'], 'origin': m['origin'], 'orientation': m['orientation'], 'interface': list(was.get(m['name']) or []),
             'same': bool(was.get(m['name'])) and all(abs(a - b) < 0.006 for a, b in zip(m['origin'], was[m['name']][0]))
             and m['orientation'] == was[m['name']][1]} for m in psec.get('magnets') or []]
    box, main, bodies, rr = _fit(ctx0, psec)
    rec['ring'] = rr
    rec['mode'] = 'self (temporary Passive_TOP; Flux has not assembled this placement yet)'
    log('ring (self) %s (was %s)' % (box, rr['previous_box']))
    ctx, top = cli.build(generated, cell, template=template, sets=sets, cache_dir=cache_dir, profile=profile, log=log,
                         hierarchy=hier.SPLIT, ring_box=box, template_override=override, point_boxes=points,
                         pin_mode=hier.interface_pin_mode(prev))
    # api 1.24: the pre-assembly check on the Python build (Flux's recorded passive section when the interface has one)
    pre = hier.interface(ctx.split, ctx, extra={'library': lib or 'RING_' + cell})
    rec['precheck'] = precheck(prev, pre, profile=profile, cache_dir=cache_dir)
    if precheck_only:
        rec['status'] = 'precheck'
        (out / 'ring-receipt.json').write_text(json.dumps(rec, indent=1, default=str))
        return rec
    here = out / 'interface.json'
    if Path(interface).resolve() != here:
        here.write_text(json.dumps(prev, indent=1, default=str))       # revisions continue from the given file
    rec['decap'] = ctx.report.get('decap')          # api 1.12: always (DS schematic cdl --decap-from, audit I-1)
    r = flow.export_split(ctx, ctx.split, lib or 'RING_' + cell, out, tools=tools, lvs=True, drc=drc, replace=True, log=log,
                          lvs_scope=lvs_scope)
    doc = json.loads(here.read_text())
    rec.update({k: r.get(k) for k in ('gds', 'interface', 'pin_check', 'contact_strips', 'port_match', 'lvs_active', 'lvs', 'lvs_cells', 'drc',
                                      'decap_cdl')})
    rec['vdd_ring_open'] = ctx.split.report.get('vdd_ring_open')
    rec['active_points_changed'] = active_points_same(prev['active'], doc['active'])
    rec['revision'] = dict({k: doc[k]['revision'] for k in ('active', 'top_assembly', 'passive')}, file=doc['revision'])
    rec['ring_hash'] = doc['top_assembly']['ring_hash']
    # api 1.14 (contract §18): the temporary Passive_TOP has no Flux section; the EM dependency hash is taken on the
    # passive section Flux's assembly of this interface writes (null when Flux cannot assemble it)
    fa = r.get('flux_assembly') or {}
    rec['em_dep'] = hier.em_report(doc, profile=profile, cache_dir=cache_dir,
                                   flux_passive=fa.get('passive') if fa.get('status') == 'ok' else None)
    rec['em_dep']['flux_assembly'] = {k: fa.get(k) for k in ('status', 'revision', 'codes', 'reason') if fa.get(k) is not None}
    cells_ok = rec.get('lvs_cells') == 'skipped' or all((v or {}).get('verdict') == 'PASS' for v in (rec.get('lvs_cells') or {}).values())
    ok = (rec.get('lvs') or {}).get('verdict') == 'PASS' and (rec.get('lvs_active') or {}).get('verdict') == 'PASS' \
        and (rec.get('pin_check') or {}).get('status') == 'ok' and (rec.get('port_match') or {}).get('ok') and cells_ok
    rec['status'] = 'ok' if ok else 'fail'
    (out / 'ring-receipt.json').write_text(json.dumps(rec, indent=1, default=str))
    return rec
