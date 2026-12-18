"""Generator of the template v2 sections of the transformer floorplans (murphy/cmos, du/autotracking*, lim/inverse_f).

The two sides (one group per winding) and the left control / supply trunk repeat per bank row; this script writes
them out (the JSON is the source the engine reads; edit here, run `python tools/layout_xfmr_templates.py`, commit both).
Core mechanism (xfmr library): the outputs belong to the layout packs (docs/LAYOUT_API.md "Layout packs"):
``<pack>/templates/<name>.json`` of murphy.layout, du.layout, lim.layout, and each pack stores the recipe in
``generators/xfmr_templates.json`` (``provides.template_generators``: function, template, seed, sha256); `launch pack
verify` regenerates into a scratch copy and compares the sha256 (vco_studio.layout.packreg.generator_errors).

    python tools/layout_xfmr_templates.py            # rewrite the installed packs' templates + the recipes' sha256
    python tools/layout_xfmr_templates.py --check    # regenerate into a scratch copy, exit 1 unless byte-identical (CI)
"""
import hashlib, json, collections, copy, sys
OD = collections.OrderedDict
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
# Output root. None: the installed layout packs (<pack>/templates/<file>); a scratch root (check(), pack verify):
# <R><family>/<file>.
R = None
RECIPE = 'generators/xfmr_templates.json'


def pack_dir(family):
    """Directory of the installed layout pack of ``family`` (raises PackNotInstalled naming it)."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from vco_studio import packs
    p = packs.get(packs.pack_id(family, 'layout'))
    if p is None:
        raise packs.PackNotInstalled(family, 'layout', 'tools/layout_xfmr_templates.py writes its templates')
    return p.dir


def source(rel):
    """Committed file of a generated template ``<family>/<file>`` (its layout pack's templates/)."""
    fam, name = rel.split('/', 1)
    return pack_dir(fam) / 'templates' / name


def _out(rel):
    """Output path of ``<family>/<file>``: the scratch root when set, else the layout pack's templates/."""
    import os
    if R is not None:
        p = R + rel
    else:
        p = str(source(rel))
    os.makedirs(os.path.dirname(p), exist_ok=True)
    return p
L = ["legs.P", "legs.N"]


def _load(p):
    with open(p) as fh:
        return json.load(fh, object_pairs_hook=OD)


# ---------------------------------------------------------------------------------------------- round 2 frame rules
# (docs/LAYOUT.md "Layout rules (round 2)"; engine/frame.py): the DECAP module fills the free space (no template block),
# VSS stacks land in the ring landing strips (inner part of each ring side), the VDD trunks run into the VDD ring under
# the AP ring, M9 VSS under the ring stays in the strips.
_R2 = [(", DECAP.frame.x1", ""), (", DECAP.bbox.y1", ""), (", DECAP.bbox.y2", ""),
       ("min(XSIDE_A.port.reach.y2 + 1.0)", "XSIDE_A.port.reach.y2 + 1.0"),
       # the bit / VDD trunk top: the DECAP (far left, high) used to set it; the side group top now (bits reach every row)
       ("(max(XSIDE_A.port.reach.y2 + 1.0))", "(max(XSIDE_A.port.reach.y2 + 1.0, XSIDE_A.frame.y2))"),
       ('"=trunk.vss_x - 4.0"', '"=trunk.vdd1 + 2.0"'), ('"=trunk.vss_x + 4.0"', '"=trunk.vdd1 + 10.0"'),
       ('"=-(trunk.vss_x + 4.0)"', '"=-(trunk.vdd1 + 10.0)"'), ('"=-(trunk.vss_x - 4.0)"', '"=-(trunk.vdd1 + 2.0)"'),
       ('"=ring.y1 + ring.w - 0.5"', '"=ring.bottom.y2 - 0.5"'), ('"=ring.y2 - ring.w + 0.5"', '"=ring.top.y1 + 0.5"')]


def _strip_box(box, side):
    if side == 'bottom':
        return [box[0], "=ring.bottom.y1 + 0.5", box[2], "=ring.bottom.y2 - 0.5"]
    return [box[0], "=ring.top.y1 + 0.5", box[2], "=ring.top.y2 - 0.5"]


def round2(t):
    t = json.loads(json.dumps(t), object_pairs_hook=OD)
    if isinstance(t.get('ring'), dict) and 'width' in t['ring']:
        t['ring']['width'] = 20.0
    (t.get('blocks') or {}).pop('DECAP', None)
    if t.get('place'):
        t['place'] = [e for e in t['place'] if e.get('block') != 'DECAP']
    for net, spec in (t.get('connect') or {}).items():
        if spec.get('links'):
            spec['links'] = [l for l in spec['links'] if not (l.get('when') == 'cell:DECAP' or l.get('name') == 'decap')]
            for l in spec['links']:
                if l.get('style') == 'stack' and l.get('to') in ('ring.bottom', 'ring.top') and isinstance(l.get('from'), dict):
                    l['from']['box'] = _strip_box(l['from']['box'], l['to'].split('.')[1])
        for k, tr in (spec.get('trunks') or {}).items():
            if net == 'VDD' and tr.get('layers') == ['M8', 'M9'] and 'box' in tr:
                tr['box'] = [tr['box'][0], "=ring.vdd_y1", tr['box'][2], "=ring.vdd_y2"]
                tr['_round2'] = 'runs into the VDD ring (bottom and top sides)'
            if k == 'ring9_side':
                tr['box'] = ["=ring.right.x1 + 0.5", "=ring.right.y1 + 0.5", "=ring.right.x2 - 0.5", tr['box'][3]]
            if k == 'ring9_bottom':
                tr['box'] = ["=trunk.vdd1 + 2.0", "=ring.bottom.y1 + 0.5", "=min(ring.right.x2, -(trunk.vdd1) - 2.0) - 0.5",
                             "=ring.bottom.y2 - 0.5"]
    txt = json.dumps(t)
    for a, b in _R2:
        txt = txt.replace(a, b)
    return json.loads(txt, object_pairs_hook=OD)


def _dump(t, fh):
    json.dump(round2(t), fh, indent=1)


def row_gap(bank):
    return "=4.6 + 0.6 * len(%s.dims.xbus)" % bank


def leg_box(side):
    return lambda x: {"ref": "box", "layer": "M9", "box": [x[0], 0.0, x[1], "=side.pin_h"]}


def bank_links(net_vss, net_vdd, banks, tag, y0=None, row_off=None, rail_off=0.0, rail_rows=None):
    """bit / VSS / VDD straps under one bank row (banks: [(block, rails...)]) to the left trunk. y0: the row base
    (default the first bank's y); row_off: bit rows already taken below y0 (expression); rail_off: the supply straps
    this much further down (a second bank row sharing y0); rail_rows: bit rows above the supply straps (default the
    bank's own rows)."""
    first = banks[0][0]
    y0 = y0 or "%s.y" % first
    links = {'BITS': [], 'VSS': [], 'VDD': []}
    nb = "len(%s.dims.xbus)" % first
    if row_off:
        y0 = "(%s - 0.6 * (%s))" % (y0, row_off)
        nb = "(%s + %s)" % (row_off, nb)
    # bits: first bank -> trunk line; the others -> the first bank's line
    for j, (b, _) in enumerate(banks):
        ybit = "%s - 0.6 - 0.6 * {k}" % y0
        if j == 0:
            to = {"ref": "box", "layer": "M4", "box": ["=trunk.bits_x.{net} - 0.15", "=%s - 0.15" % ybit, "=trunk.bits_x.{net} + 0.15", "=%s + 0.15" % ybit]}
        else:
            to = {"ref": "box", "layer": "M3", "box": ["=trunk.bits_x.{net} - 0.15", "=%s - 0.15" % ybit, "=%s.port.{port}.cx + 0.15" % first, "=%s + 0.15" % ybit]}
        links['BITS'].append({"name": "%s_%s" % (tag, b), "for_each": "port:%s:B\\d+" % b, "style": "channel", "hv": ["M3", "M4"], "width": 0.3,
                              "exit": "down", "from": "%s.port.{port}" % b, "to": to, "avoid": []})
    if rail_rows:
        nb = "(%s)" % rail_rows
    yv = "(%s - 0.6 - 0.6 * %s - 0.9)" % (y0, nb) if not rail_off else "(%s - 0.6 - 0.6 * %s - 0.9 - %r)" % (y0, nb, rail_off)
    yd = "(%s - 1.6)" % yv
    for net, y, rails_key, tb, top in ((net_vss, yv, 'vss', 'trunk.vss0, trunk.vss1', 'M7'), (net_vdd, yd, 'vdd', 'trunk.vdd0, trunk.vdd1', 'M8')):
        terms = [{"ref": "box", "layer": top, "box": ["=trunk.%s0" % rails_key, "=%s - 0.5" % y, "=trunk.%s1" % rails_key, "=%s + 0.5" % y]}]
        for b, rails in banks:
            for r in rails[rails_key]:
                terms.append({"ref": "box", "layer": "M7", "draw": True, "box": ["=%s.port.%s.x1" % (b, r), "=%s - 0.5" % y, "=%s.port.%s.x2" % (b, r), "=%s.port.%s.y1 + 0.3" % (b, r)]})
        links['VSS' if rails_key == 'vss' else 'VDD'].append({"name": "%s_%s" % (tag, rails_key), "terminals": terms, "style": "strap", "axis": "x",
                                                            "layers": ["M6"], "max_r": 1000.0})
    return links


def side(name, cell, nets, items, pin_port):
    """items: list of (kind, args); nets = (left, right)."""
    left, right = nets
    g = OD([("cell", cell), ("instance", name)])
    g['anchors'] = {"side": {"values": {"pin_h": "=L_XFMR.port.%s.h" % pin_port}}}
    place, conn = [], OD([("BITS", {"class": "ctrl", "links": []}), ("VSS", {"class": "ground", "links": []}),
                          ("VDD", {"class": "power", "links": []})])
    legL = [{"ref": "box", "layer": "M9", "box": ["=-legs.xo", 0.0, "=-legs.xi", "=side.pin_h"]}]
    legR = [{"ref": "box", "layer": "M9", "box": ["=legs.xi", 0.0, "=legs.xo", "=side.pin_h"]}]
    prev, prev_gap, prev_is_mim = None, None, False
    offset = 0.0
    ports = OD()
    for kind, a in items:
        if kind == 'spacer':
            offset += a
            continue
        e = {"block": a['block'], "between": L}
        if prev is None:
            e['top'] = "=-P('assembly.top_gap') - %r" % offset
        else:
            e['below'] = prev
            e['gap'] = prev_gap
            if a.get('mim') and prev_is_mim:
                gv = prev_gap if isinstance(prev_gap, str) else "=%s" % ' + '.join("P('%s')" % t if isinstance(t, str) else repr(t) for t in (prev_gap if isinstance(prev_gap, list) else [prev_gap]))
                e['clear'] = [{"ref": prev, "box": "frame", "rule": "mim_flavour", "gap": "%s + P('assembly.mim_flavour_gap')" % gv}]
        place.append(e)
        if kind == 'array':
            b = a['block']
            legL.append("%s.port.P" % b); legR.append("%s.port.N" % b)
            ls = bank_links('VSS', 'VDD', [(b, {'vss': ['VSS'], 'vdd': ['VDD']})], 'row_' + b)
            for k_, v_ in ls.items():
                conn[k_]['links'] += v_
            prev_gap = row_gap(b)
        elif kind == 'array_aux':
            # round 2 (user item 8): main bank between the legs, the single-ended aux banks outside the legs at the
            # same height (aux bottoms on the main bottom, tops when an aux bank is taller); bit rows and supply straps
            # of both below the row
            b, bl, br = a['block'], a['aux'], a['mirror']
            ports['return_l'] = "%s.port.return_bus" % bl
            ports['return_r'] = "%s.port.return_bus" % br
            place.append({"block": bl, "at": ["=-EST('%s', 'shift')" % bl, "=STAGGER('%s', '%s', %s.y + min(0.0, %s.dims.height - EST('%s', 'height')))" % (bl, b, b, b, bl)]})
            place.append({"block": br, "mirror": {"of": bl, "axis": "x=0"}})
            legL += ["%s.port.P" % b, "%s.port.P" % bl]
            legR += ["%s.port.N" % b, "%s.port.P" % br]
            yb = "min(%s.y, %s.y)" % (b, bl)
            nm, na = "len(%s.dims.xbus)" % b, "len(%s.dims.xbus)" % bl
            for ls in (bank_links('VSS', 'VDD', [(b, {'vss': ['VSS'], 'vdd': ['VDD']})], 'row_' + b, y0=yb, rail_rows="%s + %s" % (nm, na)),
                       bank_links('VSS', 'VDD', [(bl, {'vss': ['VSS', 'N'], 'vdd': ['VDD']}), (br, {'vss': ['VSS', 'N'], 'vdd': ['VDD']})],
                                  'row_' + bl, y0=yb, row_off=nm, rail_off=3.2, rail_rows=na)):
                for k_, v_ in ls.items():
                    conn[k_]['links'] += v_
            prev_gap = "=0.6 + 0.6 * (%s + %s) + 0.9 + 3.2 + 1.6 + 0.5 + 4.0 + (1.0 if T.get('separate_bank_contacts') else -1.0) * (%s.y - %s)" % (nm, na, b, yb)
        elif kind == 'aux':
            bl, br = a['block'], a['mirror']
            ports['return_l'] = "%s.port.return_bus" % bl
            ports['return_r'] = "%s.port.return_bus" % br
            place.append({"block": br, "mirror": {"of": bl, "axis": "x=0"}})
            legL.append("%s.port.P" % bl); legR.append("%s.port.P" % br)
            ls = bank_links('VSS', 'VDD', [(bl, {'vss': ['VSS', 'N'], 'vdd': ['VDD']}), (br, {'vss': ['VSS', 'N'], 'vdd': ['VDD']})], 'row_' + bl)
            for k_, v_ in ls.items():
                conn[k_]['links'] += v_
            prev_gap = row_gap(bl)
        elif kind == 'caps':
            prev_gap = ["assembly.block_gap", -1.0]
        elif kind == 'split':
            prev_gap = 0.0
            for n_ in a['nets']:
                ports[n_] = "%s.port.%s" % (a['block'], n_)
        elif kind == 'gm':
            b = a['block']
            legL.append("%s.port.%s" % (b, left)); legR.append("%s.port.%s" % (b, right))
            bus = ["=%s.x - %s.dims.width / 2" % (b, b), "=%s.y + %s.dims.y_bus - 1.0" % (b, b), "=%s.x + %s.dims.width / 2" % (b, b),
                   "=%s.y + %s.dims.y_bus + 0.1" % (b, b)]
            src = a['src']
            conn[src]['links'].append({"name": "bus_" + b, "style": "stack", "from": {"ref": "box", "layer": "M6", "box": bus},
                                       "to": {"ref": "box", "layer": "M8", "box": bus}, "doc": "source bus padded to M8"})
            if src == 'VDD':
                vs = "P('route.VDD.xfmr_gm_strap')"
                bb = [bus[0], "=%s.y + %s.dims.y_bus - 1.0 - %s" % (b, b, vs), bus[2], bus[3]]
                conn[src]['links'].append({"name": "gm_vdd_" + b, "doc": "head current: wide M8 strap bus -> VDD trunk",
                    "terminals": [{"ref": "box", "layer": "M8", "box": ["=trunk.vdd0", bb[1], "=trunk.vdd1", bb[3]]},
                                  {"ref": "box", "layer": "M8", "box": bb}], "style": "strap", "axis": "x", "layers": ["M8"]})
            ports['gm_bus'] = "=(%s, %s, %s, %s)" % tuple(x[1:] for x in bus)
            prev_gap = None
        prev_is_mim = bool(a.get('mim'))
        prev = a['block']
    conn['LEG_L'] = {"class": "tank", "max_r": 0.5, "net": left, "links": [{"name": "leg", "style": "strap", "layers": ["M9"], "leg": True,
                     "track": "=(-legs.xo, -1e5, -legs.xi, 1e5)", "terminals": legL}]}
    conn['LEG_R'] = {"class": "tank", "max_r": 0.5, "net": right, "links": [{"name": "leg", "style": "strap", "layers": ["M9"], "leg": True,
                     "track": "=(legs.xi, -1e5, legs.xo, 1e5)", "terminals": legR}]}
    g['place'] = place
    g['connect'] = conn
    ports['legL'] = "route.%s.leg" % left
    ports['legR'] = "route.%s.leg" % right
    ports['reach'] = "=reach(trunk.vdd1)"
    g['ports'] = ports
    g['dims'] = {"leg_bot": "=min(route.%s.leg.box.y1, route.%s.leg.box.y1)" % (left, right)}
    return g


def _tag(e, cond):
    e = OD(e)
    e['when'] = cond if 'when' not in e else [e['when'], cond]
    return e


def side_alt(name, cell, nets, items, legacy_items, pin_port, cond):
    """side() for two bank constructions: ``items`` where ``cond`` holds (e.g. per-bit aux cells), ``legacy_items``
    otherwise; entries common to both stay unconditional, the others carry ``when`` cond / !cond."""
    a, b = side(name, cell, nets, items, pin_port), side(name, cell, nets, legacy_items, pin_port)
    k = lambda e: json.dumps(e, sort_keys=True)
    neg = '!' + cond
    # the common prefix stays unconditional; the rest of each recipe keeps its own order (a place entry depends on
    # earlier ones: a mirror after its source)
    n0 = 0
    while n0 < min(len(a['place']), len(b['place'])) and k(a['place'][n0]) == k(b['place'][n0]):
        n0 += 1
    place = a['place'][:n0] + [_tag(e, cond) for e in a['place'][n0:]] + [_tag(e, neg) for e in b['place'][n0:]]
    conn = OD()
    for net in list(a['connect']) + [n for n in b['connect'] if n not in a['connect']]:
        na, nb = a['connect'].get(net), b['connect'].get(net)
        if na is None or nb is None:
            conn[net] = _tag(na or nb, cond if nb is None else neg)
            continue
        m = OD((kk, v) for kk, v in na.items() if kk != 'links')
        la, lb = {k(l) for l in na['links']}, {k(l) for l in nb['links']}
        m['links'] = [l if k(l) in lb else _tag(l, cond) for l in na['links']] + [_tag(l, neg) for l in nb['links'] if k(l) not in la]
        conn[net] = m
    if a['ports'] != b['ports'] or a['dims'] != b['dims']:
        raise ValueError('side_alt: the two recipes publish different ports / dims')
    out = OD(a)
    out['place'], out['connect'] = place, conn
    return out


def common_top(t, sides_spec, port_pins, extra_blocks, extra_place, extra_connect, hooks, core_left=None, ring_trunk=None):
    """t: the v1 template (kept); sides_spec: {'P': (cell, nets, items), 'S': ...}. ring_trunk: [x_left expressions
    of the leftmost content] -> the left trunk (VDD M8 / M9, VSS M7, bit lines M4) runs under the ground ring's left
    side (round 2, user item 8: the supply lines between the two windings' sides keep off the coil): the ring's left
    edge is the larger of the coil clearance and the content, the VDD trunk is the VDD ring's left side, the VSS trunk
    lies in the landing strip, the bit lines right of it."""
    pm = t['transformer']['ports']
    new = OD()
    new['schema'] = 'vco.layout_template.v2'
    new['engine'] = 'v2'
    for k, v in t.items():
        if k not in ('schema', 'engine', 'blocks', 'anchors', 'place', 'frame', 'connect', 'symmetry', 'groups', 'hooks', 'checks'):
            new[k] = v
    new['checks'] = 'plan_xfmr'
    blocks = OD([("L_XFMR", {"gen": "magnetic", "kind": "transformer", "cell": "IND_XFMR", "request": "transformer", "inst": "L_XFMR"})])
    blocks.update(extra_blocks)
    blocks["XSIDE_P"] = {"gen": "group", "group": "P"}
    blocks["XSIDE_S"] = {"gen": "group", "group": "S"}
    blocks["DECAP"] = {"gen": "decap", "when": "cell:DECAP"}
    new['blocks'] = blocks
    xl = ["EST('%s', 'x_left') - 4.0" % b for b in sides_spec['banks']]
    if core_left:
        xl.append(core_left)
    if ring_trunk:
        rm_, rw_ = "P('assembly.ring_margin')", "P('assembly.ring_width')"
        r0 = "=snap(min(-L_XFMR.dims.body_extent - P('assembly.ring_coil_gap') - %s, %s))" % (
            rw_, ', '.join("%s - %s - %s" % (x, rm_, rw_) for x in ring_trunk))
        new['anchors'] = OD([
            ("legs", {"of": "L_XFMR", "ports": [pm['P2'], pm['P1']], "width": "lead"}),
            ("xr", {"after": "L_XFMR", "values": {"x1": r0}}),
            ("nbits", {"after": "L_XFMR", "bit_lines": {"x": 0.0, "pitch": "assembly.xfmr_bitline_pitch", "cells": ["CT_MAIN", "CT_AUX"]},
                       "values": {"n": "=len(nbits.bits)"}}),
            ("trunk", {"after": "L_XFMR",
                       "bit_lines": {"x": "=snap(xr.x1 + P('assembly.vdd_ring_width') + P('assembly.vdd_ring_space') + P('route.VSS.xfmr_trunk_width') + 0.6 + P('assembly.xfmr_bitline_pitch') * (nbits.n - 1))",
                                     "pitch": "assembly.xfmr_bitline_pitch", "cells": ["CT_MAIN", "CT_AUX"]},
                       "values": OD([("vdd0", "=xr.x1"), ("vdd1", "=snap(xr.x1 + P('assembly.vdd_ring_width'))"),
                                     ("vss0", "=snap(xr.x1 + P('assembly.vdd_ring_width') + P('assembly.vdd_ring_space'))"),
                                     ("vss1", "=snap(xr.x1 + P('assembly.vdd_ring_width') + P('assembly.vdd_ring_space') + P('route.VSS.xfmr_trunk_width'))"),
                                     ("vss_x", "=(trunk.vss0 + trunk.vss1) / 2")])})])
    else:
        new['anchors'] = OD([
        ("legs", {"of": "L_XFMR", "ports": [pm['P2'], pm['P1']], "width": "lead"}),
        ("xt", {"after": "L_XFMR", "values": {"x_t": "=snap(min(-L_XFMR.dims.body_extent - 8.0, %s))" % ', '.join(xl)}}),
        ("trunk", {"after": "L_XFMR", "bit_lines": {"x": "=xt.x_t", "pitch": "assembly.xfmr_bitline_pitch", "cells": ["CT_MAIN", "CT_AUX"]},
                   "values": OD([("vss0", "=snap(trunk.bits_min - 0.6 - P('route.VSS.xfmr_trunk_width'))"), ("vss1", "=snap(trunk.bits_min - 0.6)"),
                                 ("vdd0", "=snap(trunk.vss0 - P('assembly.xfmr_trunk_gap') - P('route.VDD.xfmr_trunk_width'))"),
                                 ("vdd1", "=snap(trunk.vss0 - P('assembly.xfmr_trunk_gap'))"), ("vss_x", "=(trunk.vss0 + trunk.vss1) / 2")])})])
    new['place'] = [{"name": "transformer", "block": "L_XFMR", "at": "origin"}] + extra_place + [
        {"name": "primary side", "block": "XSIDE_P", "at": [0.0, "=L_XFMR.port.%s.y1" % pm['P1']]},
        {"name": "secondary side (P recipe mirrored about y)", "block": "XSIDE_S", "at": [0.0, "=L_XFMR.port.%s.y2" % pm['S1']], "orient": "MX"},
        {"name": "decap", "block": "DECAP", "orient": "MY", "right": "=trunk.vdd0 - 4.0", "align_y": "=EST('DECAP', 'height') / 2"}]
    if sides_spec.get('legacy'):
        cond, leg_ = sides_spec['legacy']
        new['groups'] = {"P": side_alt('XSIDE_P', 'XSIDE_P', sides_spec['P'][0], sides_spec['P'][1], leg_['P'], pm['P1'], cond),
                         "S": side_alt('XSIDE_S', 'XSIDE_S', sides_spec['S'][0], sides_spec['S'][1], leg_['S'], pm['S1'], cond)}
    else:
        new['groups'] = {"P": side('XSIDE_P', 'XSIDE_P', sides_spec['P'][0], sides_spec['P'][1], pm['P1']),
                         "S": side('XSIDE_S', 'XSIDE_S', sides_spec['S'][0], sides_spec['S'][1], pm['S1'])}
    rm, rw = "P('assembly.ring_margin')", "P('assembly.ring_width')"
    new['frame'] = {"ring": {"box": [("=trunk.vdd0" if ring_trunk else "=snap(min(content.x1, trunk.vdd0) - %s - %s)" % (rm, rw)), "=snap(content.y1 - %s - %s)" % (rm, rw),
                                     "=snap(content.x2 + %s + %s)" % (rm, rw), "=snap(content.y2 + %s + %s)" % (rm, rw)]},
                    "shield": {"of": "L_XFMR", "kind": "xfmr", "strap_gap": 3.0}}
    span_lo = "min(min(XSIDE_P.port.reach.y1, XSIDE_S.port.reach.y1) - 1.0, DECAP.bbox.y1%s)" % ''.join(', %s' % c for c in extra_connect.pop('_span_lo', []))
    span_hi = "max(max(XSIDE_P.port.reach.y2, XSIDE_S.port.reach.y2) + 1.0, DECAP.bbox.y2%s)" % ''.join(', %s' % c for c in extra_connect.pop('_span_hi', []))
    con = OD()
    vx = "trunk.vss_x"
    con['VSS'] = {"class": "ground", "trunks": {"vss": {"box": ["=trunk.vss0", "=ring.y1 + 0.5", "=trunk.vss1", "=ring.y2 - 0.5"], "from": [0, 0], "to": [0, 1], "layers": ["M7"]}},
                  "links": [{"name": "land_bot", "style": "stack", "from": {"ref": "box", "layer": "M7", "box": ["=%s - 4.0" % vx, "=ring.y1 + 0.5", "=%s + 4.0" % vx, "=ring.y1 + ring.w - 0.5"]}, "to": "ring.bottom"},
                            {"name": "land_top", "style": "stack", "from": {"ref": "box", "layer": "M7", "box": ["=%s - 4.0" % vx, "=ring.y2 - ring.w + 0.5", "=%s + 4.0" % vx, "=ring.y2 - 0.5"]}, "to": "ring.top"},
                            {"name": "decap", "when": "cell:DECAP", "from": {"ref": "box", "layer": "M8", "box": ["=DECAP.port.VSS.x1", "=DECAP.port.VSS.y1 - 6.0", "=DECAP.port.VSS.x2", "=DECAP.port.VSS.y2"]},
                             "to": "ring.left", "style": "strap", "axis": "x", "layers": ["M8"], "land": {"width": 0.0}}],
                  "pins": [{"box": ["=%s - 10.0" % vx, "=ring.y1", "=%s + 10.0" % vx, "=ring.y1 + ring.w"], "layer": "AP"}]}
    for s_ in ('P', 'S'):
        if sides_spec[s_ + '_gm_vss']:
            g = 'XSIDE_%s' % s_
            ring_side = 'ring.bottom' if s_ == 'P' else 'ring.top'
            con['VSS']['links'].append({"name": "gm_" + s_, "doc": "side pair source bus (VSS, M8) straight onto the ring",
                "from": {"ref": "box", "layer": "M8", "box": ["=%s.port.gm_bus.cx - min(5.0, %s.port.gm_bus.w / 2)" % (g, g), "=%s.port.gm_bus.y1" % g,
                                                             "=%s.port.gm_bus.cx + min(5.0, %s.port.gm_bus.w / 2)" % (g, g), "=%s.port.gm_bus.y2" % g]},
                "to": ring_side, "style": "strap", "layers": ["M8"], "land": {"width": 0.0}})
    for side_name, group in new['groups'].items():
        for terminal, edge in (('return_l', 'left'), ('return_r', 'right')):
            if terminal not in group['ports']:
                continue
            port = 'XSIDE_%s.port.%s' % (side_name, terminal)
            # The group's local bottom is reflected with the bank in MX.
            start = port + ('.y1' if side_name == 'P' else '.y2')
            direction = '-' if side_name == 'P' else '+'
            y = '(%s %s 6.0)' % (start, direction)
            joint = {'ref': 'box', 'layer': 'M8',
                     'box': ['=' + port + '.x1', '=' + y + ' - 3.0',
                             '=' + port + '.x2', '=' + y + ' + 3.0']}
            con['VSS']['links'].extend([
                {'name': 'bank_%s_%s' % (side_name, edge), 'style': 'strap', 'axis': 'y',
                 'from': port, 'to': joint, 'layers': ['M8'], 'max_r': 2.0},
                {'name': 'return_%s_%s' % (side_name, edge), 'style': 'strap', 'axis': 'x',
                 'from': joint, 'to': 'ring.' + edge, 'layers': ['M8'],
                 'land': {'width': 6.0, 'inset': 1.0}, 'max_r': 2.0},
            ])
    con['VDD'] = {"class": "power", "trunks": {"vdd": {"box": ["=trunk.vdd0", "=" + span_lo, "=trunk.vdd1", "=" + span_hi], "from": [0, 0], "to": [0, 1],
                                                       "layers": ["M8", "M9"], "_doc": "head current ~350 um along it: M8 + M9 (0.006 ohm/sq)"}},
                  "links": [{"name": "decap", "max_r": 1000.0, "when": "cell:DECAP", "from": "DECAP.port.VDD", "to": "VDD.vdd", "style": "strap", "axis": "x", "layers": ["M8"]}],
                  "pins": [{"box": ["=trunk.vdd0", "=%s - 10.0" % span_hi, "=trunk.vdd1", "=" + span_hi], "layer": "M8"}]}
    if ring_trunk:
        # the VDD ring's left side (M9) is the VDD trunk: the template trunk is its M8 layer only (the side groups'
        # straps end on it across the hierarchy; frame.stitch joins it to the ring, no second VIA8 plate set);
        # VDD pin: the frame's (VDD ring top at the axis)
        tr = con['VDD']['trunks'].pop('vdd')
        tr['layers'] = ['M8']
        for g_ in ('XSIDE_P', 'XSIDE_S'):            # one piece per side group (the DECAP's VDD stacks land between)
            con['VDD']['trunks']['vdd_' + g_[-1]] = OD(tr, box=["=trunk.vdd0", "=%s.frame.y1" % g_, "=trunk.vdd1", "=%s.frame.y2" % g_],
                                                       _doc='M8 under the VDD ring left side along the %s group (round 2: ring_trunk)' % g_)
        con['VDD']['pins'] = []
    bl = {"name": "line", "for_each": "list:trunk.bits", "style": "strap", "layers": ["M4"], "axis": "y",
          "terminals": [{"ref": "box", "layer": "M4", "box": ["=trunk.bits_x.{net} - 0.15", "=" + span_lo, "=trunk.bits_x.{net} + 0.15", "=%s + 1.0" % span_lo]},
                        {"ref": "box", "layer": "M4", "box": ["=trunk.bits_x.{net} - 0.15", "=%s - 1.0" % span_hi, "=trunk.bits_x.{net} + 0.15", "=" + span_hi]}],
          "pin": {"layer": "M4", "box": ["=trunk.bits_x.{net} - 0.15", "=" + span_lo, "=trunk.bits_x.{net} + 0.15", "=%s + 1.0" % span_lo]}}
    con['BITLINES'] = {"class": "ctrl", "doc": "control trunk: one M4 line per bit net left of every bank, pins at the bottom", "links": [bl]}
    for net, (g, w) in port_pins.items():
        p = "%s.port.%s" % (g, w)
        top = g == 'XSIDE_S'
        con['PIN_' + net] = {"class": "tank", "net": net, "pins": [{"layer": "M9", "box": ["=%s.x1" % p, ("=%s.y2 - 2.0" % p) if top else "=%s.y1" % p, "=%s.x2" % p,
                                                                                         ("=%s.y2" % p) if top else "=%s.y1 + 2.0" % p]}]}
    con['VDC'] = {"class": "bias", "when": "=T.get('_vdc_unused', True)", "pins": [{"layer": "M4", "box": ["=trunk.vdd0", "=%s - 2.2" % span_lo, "=trunk.vdd0 + 1.0", "=%s - 1.8" % span_lo]}]}
    con.update(extra_connect)
    new['connect'] = con
    new['hooks'] = hooks
    return new


MURPHY_CAP_COLUMNS = 4       # murphy: cap columns per side of the main and the aux banks (three control zones in one row)
MURPHY_AUX_GAP = 2.0         # murphy: main bank bit buses -> aux bank switch slot
MURPHY_PGS_SPACER = 6.0     # murphy: winding pins -> bank row (the PGS strap leaves the coil on the axis and runs above it)


def murphy():
    p = _out('murphy/cmos.json')
    t = _load(p)
    t['leg_gap_grow'] = True      # the per-bit aux bank (replicate_mcap, bit 3: two switch copies) needs ~46 um
    # round 2 frame: the PGS strap leaves the coil up its axis (engine/frame.pgs_strap): no SHIELD M2 tap line at x 93.5
    # any more, so no bank half-width budget for it
    (t.get('params') or {}).pop('sca', None)
    t.setdefault('params', OD())['sca'] = OD([("CT_MAIN", {"cap_columns": MURPHY_CAP_COLUMNS}), ("CT_AUX", {"cap_columns": MURPHY_CAP_COLUMNS}),
        ("_doc", "round 2 (user item 8): main and aux banks side by side in one row: 4 columns each keep the row short and the width moderate")])
    gm = lambda ln: {"gen": "gm", "opts": {"leg_gap": "=legs.gap", "leg_w": "=legs.w", "style": "=T.gm_style", "left_net": ln}}
    # round 2 (user item 8): the main bank between the legs (it may reach past them), the single-ended aux banks sit outside
    # the legs beside it (leg_shift: MURPHY_AUX_GAP left of the main bank's bit buses; contact bars over the main
    # control zone onto the leg)
    sca = lambda inst: {"gen": "sca", "inst": "CT_MAIN", "instance": inst, "opts": {"leg_gap": "=legs.gap", "leg_w": "=legs.w"}}
    aux = lambda inst, main: {"gen": "sca", "inst": "CT_AUX", "instance": inst, "opts": {
        "leg_gap": "=legs.gap", "leg_w": "=legs.w",
        "leg_shift": {"when": "cell:CTB0_AUX", "value": "=snap(-EST('%s', 'x_left') + %r)" % (main, MURPHY_AUX_GAP - 0.75)},
        "bar_wide_end": {"when": ["cell:CTB0_AUX", "cell:CTB0_MAIN"],
                         "value": ("=min(EST('%s', 'core_left') - 3.0, -legs.xo - 2.0) "
                                   "if T.get('separate_bank_contacts') else EST('%s', 'core_left') - 3.0") % (main, main)}}}
    caps = lambda devs, ln: {"gen": "fixed_cap", "inst": "CAPS_" + ln, "opts": {"devices": devs, "xi": "=legs.xi", "xo": "=legs.xo", "vss_x": "=trunk.vss_x", "left_net": ln}}
    eb = OD([("ARR_P", sca("CT_DMN")), ("ARR_S", sca("CT_DMP")), ("CAPS_P", caps(["C0", "C0_R"], "OUTP")), ("CAPS_S", caps(["CFP", "CFP_R"], "UP")),
             ("AUXP_L", aux("CT_CMOP", "ARR_P")), ("AUXP_R", aux("CT_CMON", "ARR_P")), ("AUXS_L", aux("CT_CMUP", "ARR_S")), ("AUXS_R", aux("CT_CMUN", "ARR_S")),
             ("GM_N", gm("OUTP")), ("GM_P", gm("UP"))])
    sides = {'banks': ['ARR_P', 'AUXP_L'],
             'P': (('OUTP', 'OUTN'), [('spacer', MURPHY_PGS_SPACER), ('array_aux', {'block': 'ARR_P', 'aux': 'AUXP_L', 'mirror': 'AUXP_R'}), ('caps', {'block': 'CAPS_P', 'mim': True}),
                                      ('gm', {'block': 'GM_N', 'src': 'VSS'})]),
             'S': (('UP', 'UN'), [('spacer', MURPHY_PGS_SPACER), ('array_aux', {'block': 'ARR_S', 'aux': 'AUXS_L', 'mirror': 'AUXS_R'}), ('caps', {'block': 'CAPS_S', 'mim': True}),
                                  ('gm', {'block': 'GM_P', 'src': 'VDD'})]),
             'P_gm_vss': True, 'S_gm_vss': False,
             # legacy designs (replicate aux bank, no per-bit cells): the round-1 stack array / caps / aux / gm
             'legacy': ('cell:CTB0_AUX', {
                 'P': [('array', {'block': 'ARR_P', 'mim': True}), ('caps', {'block': 'CAPS_P', 'mim': True}),
                       ('aux', {'block': 'AUXP_L', 'mirror': 'AUXP_R', 'mim': True}), ('gm', {'block': 'GM_N', 'src': 'VSS'})],
                 'S': [('array', {'block': 'ARR_S', 'mim': True}), ('caps', {'block': 'CAPS_S', 'mim': True}),
                       ('aux', {'block': 'AUXS_L', 'mirror': 'AUXS_R', 'mim': True}), ('gm', {'block': 'GM_P', 'src': 'VDD'})]})}
    left = ["(-EST('%s', 'shift') + EST('%s', 'x_left'))" % (a, a) for a in ('AUXP_L', 'AUXS_L')] + ["EST('ARR_P', 'x_left')", "EST('ARR_S', 'x_left')"]
    new = common_top(t, sides, {'OUTP': ('XSIDE_P', 'legL'), 'OUTN': ('XSIDE_P', 'legR')}, eb, [], {},
                     [{"hook": "xfmr.tap_link", "of": "L_XFMR", "kind": "tie"}], ring_trunk=left)
    new['notes'] = [
        "transformer at the centre: NMOS winding (OUTP/OUTN, Flux P) below, PMOS winding (UP/UN, Flux S) above; each side: main array between its legs with the two single-ended CM aux arrays outside the legs at the same height (round 2, user item 8), then the fixed caps and the cross pair; the S side is the P side mirrored about y",
        "PCT (bottom) and SCT (top) are both MID: joined by an M5 line on the symmetry axis under the windings",
        "round 2: the left trunk (VDD M8/M9 = the VDD ring's left side, VSS M7 in the landing strip, bit lines M4) runs under the ground ring, not beside the coil"]
    with open(p, 'w') as fh:
        _dump(new, fh)
        fh.write('\n')



DU_OPP_CORE_GAP = 30.0      # du opposite: coil body -> rotated core pair (round 2, user item 9: gm lines off the coil)
DU_OPP_BAND_DROP = 12.0     # du opposite: extra drop of the core M9 bands below / above the leg pins


def du():
    p = _out('du/autotracking_opposite.json')
    t = _load(p)
    sca = lambda inst: {"gen": "sca", "inst": "CT_MAIN", "instance": inst, "opts": {"leg_gap": "=legs.gap", "leg_w": "=legs.w"}}
    caps = lambda name, devs, ln: {"gen": "fixed_cap", "inst": name, "opts": {"devices": devs, "xi": "=legs.xi", "xo": "=legs.xo", "vss_x": "=trunk.vss_x", "left_net": ln}}
    split = lambda name, devs, nets: {"gen": "split_cap", "inst": name, "opts": {"devices": devs, "xi": "=legs.xi", "xo": "=legs.xo", "vss_x": "=trunk.vss_x",
                                      "left_net": nets[0], "right_net": nets[1], "pin_h": "=side.pin_h", "split_nets": ["CCA_m", "CCB_m"]}}
    core = lambda inst, top_net: {"gen": "gm", "inst": inst, "opts": {"leg_gap": "=PAIRW('%s') + 3.0" % inst, "leg_w": "=legs.w", "style": "=T.gm_style", "left_net": top_net}}
    eb = OD([("ARR_P", sca("CT_A")), ("ARR_S", sca("CT_B")), ("SPLIT_P", split("SPLIT_P", ["CCA", "CCB_R"], ("OUTP", "N1"))),
             ("SPLIT_S", split("SPLIT_S", ["CCB", "CCA_R"], ("OUTN", "N2"))), ("CAPS_P", caps("CAPS_P", ["C0", "C0_R"], "OUTP")),
             ("CAPS_S", caps("CAPS_S", ["C0B", "C0B_R"], "OUTN")), ("CORE_L", core("GM_P", "OUTN")), ("CORE_R", core("GM_N", "N2"))])
    # round 2 (user item 9): the core straps keep away from the coil: cores DU_OPP_CORE_GAP off the coil body (was
    # assembly.xfmr_core_gap 10), the M9 bands DU_OPP_BAND_DROP further below / above the leg pins (side spacer grows)
    sp = 7.0 + DU_OPP_BAND_DROP
    sides = {'banks': ['ARR_P'],
             'P': (('OUTP', 'N1'), [('spacer', sp), ('split', {'block': 'SPLIT_P', 'mim': True, 'nets': ['CCA_m', 'CCB_m']}),
                                    ('caps', {'block': 'CAPS_P', 'mim': True}), ('array', {'block': 'ARR_P', 'mim': True})]),
             'S': (('OUTN', 'N2'), [('spacer', sp), ('split', {'block': 'SPLIT_S', 'mim': True, 'nets': ['CCA_m', 'CCB_m']}),
                                    ('caps', {'block': 'CAPS_S', 'mim': True}), ('array', {'block': 'ARR_S', 'mim': True})]),
             'P_gm_vss': False, 'S_gm_vss': False}
    E = "L_XFMR.dims.body_extent"
    cg = "max(P('assembly.xfmr_core_gap'), %r)" % DU_OPP_CORE_GAP
    place = [{"name": "left core (rotated pair)", "block": "CORE_L", "orient": "R270", "right": "=-(%s + %s)" % (E, cg), "align_y": 0.0},
             {"name": "right core", "block": "CORE_R", "orient": "MYR90", "left": "=%s + %s" % (E, cg), "align_y": 0.0}]
    bus = lambda c: "XF('%s', -%s.dims.width / 2, %s.dims.y_bus - 1.0, %s.dims.width / 2, %s.dims.y_bus + 0.1)" % (c, c, c, c, c)
    ex = OD()
    ex['_span_lo'] = [bus('CORE_L') + '.y1', bus('CORE_R') + '.y1']
    ex['_span_hi'] = [bus('CORE_L') + '.y2', bus('CORE_R') + '.y2']
    lw = "legs.w"
    bd = 1.0 + DU_OPP_BAND_DROP
    bandP = ("=XSIDE_P.y - %s - %r" % (lw, bd), "=XSIDE_P.y - %r" % bd)
    bandS = ("=XSIDE_S.y + %r" % bd, "=XSIDE_S.y + %s + %r" % (lw, bd))
    for core_, side_ in (('CORE_L', 'L'), ('CORE_R', 'R')):
        for net, band, legx in ((('OUTN', bandS, ("=-legs.xo", "=-legs.xi")), ('OUTP', bandP, ("=-legs.xo", "=-legs.xi"))) if side_ == 'L' else
                                (('N2', bandS, ("=legs.xi", "=legs.xo")), ('N1', bandP, ("=legs.xi", "=legs.xo")))):
            bar = "%s.port.%s" % (core_, net)
            xa = "%s.x2 - %s" % (bar, lw) if side_ == 'L' else "%s.x1" % bar
            colbox = {"ref": "box", "layer": "M9", "box": ["=" + xa, band[0], "=%s + %s" % (xa, lw), band[1]]}
            ex['CORE_%s_%s' % (side_, net)] = {"class": "tank", "net": net, "max_r": 0.5,
                "doc": "core drain -> its winding leg: M9 band just outside the pins, then along the core (legs -> gm may cross)",
                "links": [{"name": "band_" + core_, "style": "strap", "axis": "x", "layers": ["M9"],
                           "terminals": [{"ref": "box", "layer": "M9", "box": [legx[0], band[0], legx[1], band[1]]}, colbox]},
                          {"name": "riser_" + core_, "style": "strap", "axis": "y", "layers": ["M9"], "track": "=(%s, -1e5, %s + %s, 1e5)" % (xa, xa, lw),
                           "terminals": [bar, colbox]}]}
    hb = lambda c, k: "%s.c%s %s min(5.0, %s.h / 2)" % (bus(c), 'y', '-' if k == 0 else '+', bus(c))
    cb = lambda c: [bus(c)[0:0] + "=%s.x1" % bus(c), "=" + hb(c, 0), "=%s.x2" % bus(c), "=" + hb(c, 1)]
    ex['CORE_BUS'] = {"class": "dc", "doc": "core source buses padded to M8", "links": [
        {"name": "bus_L", "style": "stack", "from": {"ref": "box", "layer": "M6", "box": ["=%s.x1" % bus('CORE_L'), "=%s.y1" % bus('CORE_L'), "=%s.x2" % bus('CORE_L'), "=%s.y2" % bus('CORE_L')]},
         "to": {"ref": "box", "layer": "M8", "box": ["=%s.x1" % bus('CORE_L'), "=%s.y1" % bus('CORE_L'), "=%s.x2" % bus('CORE_L'), "=%s.y2" % bus('CORE_L')]}, "_net": "VDD"},
        {"name": "bus_R", "style": "stack", "from": {"ref": "box", "layer": "M6", "box": ["=%s.x1" % bus('CORE_R'), "=%s.y1" % bus('CORE_R'), "=%s.x2" % bus('CORE_R'), "=%s.y2" % bus('CORE_R')]},
         "to": {"ref": "box", "layer": "M8", "box": ["=%s.x1" % bus('CORE_R'), "=%s.y1" % bus('CORE_R'), "=%s.x2" % bus('CORE_R'), "=%s.y2" % bus('CORE_R')]}, "_net": "VSS"}]}
    ex['CORE_VDD'] = {"class": "power", "net": "VDD", "links": [{"name": "core_L", "doc": "left core (PMOS, head) source -> VDD trunk: M8 <= 10 um",
        "terminals": [{"ref": "box", "layer": "M8", "box": ["=trunk.vdd0", "=" + hb('CORE_L', 0), "=trunk.vdd1", "=" + hb('CORE_L', 1)]},
                      {"ref": "box", "layer": "M8", "box": cb('CORE_L')}], "style": "strap", "axis": "x", "layers": ["M8"]}]}
    ex['CORE_VSS'] = {"class": "ground", "net": "VSS",
        "trunks": OD([("ring9_side", {"box": ["=ring.x2 - ring.w + 0.5", "=ring.y1 + 0.5", "=ring.x2 - 0.5", "=" + hb('CORE_R', 1)], "from": [0, 0], "to": [0, 1], "layers": ["M9"],
                                      "_doc": "M9 under the AP ring from the core landing down the right side (open path)"}),
                      ("ring9_bottom", {"box": ["=trunk.vss_x - 10.0", "=ring.y1 + 0.5", "=ring.x2 - 0.5", "=ring.y1 + ring.w - 0.5"], "from": [0, 0], "to": [1, 0], "layers": ["M9"]})]),
        "links": [{"name": "core_R", "doc": "right core (NMOS) source -> right ring side: M8 + M8..AP landing",
                   "from": {"ref": "box", "layer": "M8", "box": cb('CORE_R')}, "to": "ring.right", "style": "strap", "axis": "x", "layers": ["M8"], "land": {"width": 0.0}}]}
    for k, (sn, mom_net) in enumerate([('CCA_m', 'N2'), ('CCB_m', 'N1')]):
        yj = 2.0 if k == 0 else -2.0
        ex["SPLIT_" + sn] = {"class": "rf", "net": sn, "max_r": 10.0, "when": "device:%s_R" % sn[:3],
            "doc": "split-cap internal node across the coil (3 um line, under the windings; MIM halves)",
            "links": [{"name": "cross", "style": "channel", "width": 3.0, "hv": [["M3", "M4"][k]] * 2, "avoid": [], "avoid_magnetic": False,
                       "from": "XSIDE_P.port.%s" % sn, "to": "XSIDE_S.port.%s" % sn, "waypoints": [[None, yj]]}]}
        ex["SPLIT_%s_mom" % sn[:3]] = {"class": "tank", "net": mom_net, "max_r": 10.0, "when": "!device:%s_R" % sn[:3],
            "doc": "MOM cross cap (capacitor fixed = mom): its MINUS line to the landing on the other winding's leg (%s)" % mom_net,
            "links": [{"name": "cross", "style": "channel", "width": 3.0, "hv": [["M3", "M4"][k]] * 2, "avoid": [], "avoid_magnetic": False,
                       "from": "XSIDE_P.port.%s" % sn, "to": "XSIDE_S.port.%s" % sn, "waypoints": [[None, yj]]}]}
    xl_core = "-(%s + %s) - (EST('CORE_L', 'y_top') - EST('CORE_L', 'y_bot')) - 6.0" % (E, cg)
    new = common_top(t, sides, {'OUTP': ('XSIDE_P', 'legL'), 'OUTN': ('XSIDE_S', 'legL')}, eb, place, ex,
                     [{"hook": "xfmr.tap_link", "of": "L_XFMR", "kind": "res", "res": "RREJ"}], core_left=xl_core)
    with open(p, 'w') as fh:
        _dump(new, fh)
        fh.write('\n')



# ------------------------------------------------------------------------------------------------ same side (Du, Lim)

def ss_bank_links(bank, dx, mirror=False, trunk_bits='trunk'):
    """bank straps (bits M3 / VSS M6 / VDD M6) of one bank inside a winding group: to the trunk of its side, x given
    in the group frame (``dx``: parent x -> local x, e.g. ' - legsA.cx'; the B group is the mirror image)."""
    y0 = "%s.y" % bank
    nb = "len(%s.dims.xbus)" % bank
    links = {'BITS': [], 'VSS': [], 'VDD': []}
    ybit = "%s - 0.6 - 0.6 * {k}" % y0
    f = mx if mirror else (lambda b: b)
    links['BITS'].append({"name": "row_" + bank, "for_each": "port:%s:B\\d+" % bank, "style": "channel", "hv": ["M3", "M4"], "width": 0.3,
                          "exit": "down", "from": "%s.port.{port}" % bank,
                          "to": {"ref": "box", "layer": "M4", "box": f(["=%s.bits_x.{net}%s - 0.15" % (trunk_bits, dx), "=%s - 0.15" % ybit,
                                                                        "=%s.bits_x.{net}%s + 0.15" % (trunk_bits, dx), "=%s + 0.15" % ybit])}, "avoid": []})
    yv = "(%s - 0.6 - 0.6 * %s - 0.9)" % (y0, nb)
    yd = "(%s - 1.6)" % yv
    for key, y, top, rail in (('VSS', yv, 'M7', 'vss'), ('VDD', yd, 'M8', 'vdd')):
        terms = [{"ref": "box", "layer": top, "box": f(["=trunk.%s0%s" % (rail, dx), "=%s - 0.5" % y, "=trunk.%s1%s" % (rail, dx), "=%s + 0.5" % y])},
                 {"ref": "box", "layer": "M7", "draw": True, "box": ["=%s.port.%s.x1" % (bank, key), "=%s - 0.5" % y, "=%s.port.%s.x2" % (bank, key),
                                                                     "=%s.port.%s.y1 + 0.3" % (bank, key)]}]
        links[key].append({"name": "row_%s_%s" % (bank, rail), "terminals": terms, "style": "strap", "axis": "x", "layers": ["M6"], "max_r": 1000.0})
    return links


def ss_group(name, nets, items, dx, ref_legs='legsA', pin_port='OUTP', shifted=()):
    """One winding group (local frame: its two legs at +-[xi, xo], y = 0 the Flux pin bottom). items: [(kind, block)]
    from the pins down; nets = (local left leg net, local right leg net)."""
    left, right = nets
    g = OD([("cell", name), ("instance", name)])
    g['anchors'] = OD([("legs", {"values": OD([("xi", "=%s.xi" % ref_legs), ("xo", "=%s.xo" % ref_legs), ("w", "=%s.w" % ref_legs),
                                                ("gap", "=%s.gap" % ref_legs), ("cx", 0.0),
                                                ("P", "=(-%s.xo, -1.0, -%s.xi, 0.0)" % (ref_legs, ref_legs)),
                                                ("N", "=(%s.xi, -1.0, %s.xo, 0.0)" % (ref_legs, ref_legs))])}),
                       ("side", {"values": {"pin_h": "=L_XFMR.port.%s.h" % pin_port}})])
    place, conn = [], OD([("BITS", {"class": "ctrl", "links": []}), ("VSS", {"class": "ground", "links": []}),
                          ("VDD", {"class": "power", "links": []})])
    legL = [{"ref": "box", "layer": "M9", "box": ["=-legs.xo", 0.0, "=-legs.xi", "=side.pin_h"]}]
    legR = [{"ref": "box", "layer": "M9", "box": ["=legs.xi", 0.0, "=legs.xo", "=side.pin_h"]}]
    ports = OD()
    prev, prev_gap = None, None
    for kind, b in items:
        e = {"block": b, "between": ["legs.P", "legs.N"]}
        if b in shifted:                   # bank off its leg pair (blocks.SCA leg_shift): its axis dims.shift left of the pair
            e = {"block": b, "at": ["=-EST('%s', 'shift')" % b, 0.0]}
        if prev is None:
            e['top'] = "=-P('assembly.top_gap')"
        else:
            e['below'] = prev
            e['gap'] = prev_gap
            gv = "=%s" % ' + '.join("P('%s')" % t if isinstance(t, str) else repr(t) for t in (prev_gap if isinstance(prev_gap, list) else [prev_gap]))
            e['clear'] = [{"ref": prev, "box": "frame", "rule": "mim_flavour", "gap": "%s + P('assembly.mim_flavour_gap')" % gv}]
        place.append(e)
        if kind == 'split':
            prev_gap = 0.0
            for n_ in ('CCA_m', 'CCB_m'):
                ports[n_] = "%s.port.%s" % (b, n_)
        elif kind == 'caps':
            prev_gap = ["assembly.block_gap", -1.0]
        elif kind == 'array':
            legL.append("%s.port.P" % b)
            legR.append("%s.port.N" % b)
            for k_, v_ in ss_bank_links(b, dx).items():
                conn[k_]['links'] += v_
            prev_gap = None
        prev = b
    conn['LEG_L'] = {"class": "tank", "max_r": 0.5, "net": left, "links": [{"name": "leg", "style": "strap", "layers": ["M9"], "leg": True,
                     "track": "=(-legs.xo, -1e5, -legs.xi, 1e5)", "terminals": legL}]}
    conn['LEG_R'] = {"class": "tank", "max_r": 0.5, "net": right, "links": [{"name": "leg", "style": "strap", "layers": ["M9"], "leg": True,
                     "track": "=(legs.xi, -1e5, legs.xo, 1e5)", "terminals": legR}]}
    g['place'] = place
    g['connect'] = conn
    ports['legL'] = "route.%s.leg" % left
    ports['legR'] = "route.%s.leg" % right
    ports['reach'] = "=reach(trunk.vdd1%s)" % dx
    g['ports'] = ports
    g['dims'] = {"leg_bot": "=min(route.%s.leg.box.y1, route.%s.leg.box.y1)" % (left, right)}
    return g


def mx(box):
    """x-mirror of a 4-value expression box ['=a', y1, '=b', y2] -> ['=-(b)', y1, '=-(a)', y2]."""
    neg = lambda v: "=-(%s)" % v[1:] if isinstance(v, str) else -v
    return [neg(box[2]), box[1], neg(box[0]), box[3]]


def ss_services(core_n, core_p, dec=True, low=None):
    """Supplies / bit lines of a mirror-symmetric same-side floorplan: VSS (M7) and VDD (M8 + M9) trunks and M4 bit lines
    left of group A and mirrored right of group B, the NMOS core source (VSS) and PMOS core source (VDD) strapped
    sideways to both trunks on M8 (core_strap_h below each bus), M3 bit buses under everything joining both sides."""
    con = OD()
    bus = lambda c: "XF('%s', -%s.dims.width / 2, %s.dims.y_bus - 1.0, %s.dims.width / 2, %s.dims.y_bus + 0.1)" % (c, c, c, c, c)
    sh = "P('route.SRC.core_strap_h')"
    strap = lambda c: ["=%s.x1" % bus(c), "=%s.y2 - 1.1 - %s" % (bus(c), sh), "=%s.x2" % bus(c), "=%s.y2" % bus(c)]
    y_lo = "(min(%s.y2 - 1.1 - %s, DECAP.bbox.y1) - 1.0)" % (bus(core_p), sh) if dec else "(%s.y2 - 1.1 - %s - 1.0)" % (bus(core_p), sh)
    if low:                             # a block under the cores (Du round 2: capacitor rows): the bit bus goes under it
        y_lo = "(min(%s, %s.frame.y1 - 1.0))" % (y_lo, low)
    y_hi = "(max(XSIDE_A.port.reach.y2 + 1.0, DECAP.bbox.y2))" if dec else "(XSIDE_A.port.reach.y2 + 1.0)"
    ybits = "(%s - 2.0 - 0.6 * {k})" % y_lo
    ybits_min = "(%s - 2.0 - 0.6 * len(trunk.bits))" % y_lo
    vx = "trunk.vss_x"
    # VSS
    vss = {"class": "ground", "trunks": OD([
        ("vssL", {"box": ["=trunk.vss0", "=ring.y1 + 0.5", "=trunk.vss1", "=ring.y2 - 0.5"], "from": [0, 0], "to": [0, 1], "layers": ["M7"]}),
        ("vssR", {"box": mx(["=trunk.vss0", "=ring.y1 + 0.5", "=trunk.vss1", "=ring.y2 - 0.5"]), "from": [0, 0], "to": [0, 1], "layers": ["M7"]})]),
        "links": []}
    for side, f in (('L', lambda b: b), ('R', mx)):
        for end, yb in (('bot', ["=ring.y1 + 0.5", "=ring.y1 + ring.w - 0.5"]), ('top', ["=ring.y2 - ring.w + 0.5", "=ring.y2 - 0.5"])):
            vss['links'].append({"name": "land_%s_%s" % (end, side), "style": "stack",
                                 "from": {"ref": "box", "layer": "M7", "box": f(["=%s - 4.0" % vx, yb[0], "=%s + 4.0" % vx, yb[1]])},
                                 "to": "ring.bottom" if end == 'bot' else "ring.top"})
        vss['links'].append({"name": "core_%s" % side, "doc": "NMOS core source (VSS) -> side VSS trunk: M8 sheet below the bus",
                             "terminals": [{"ref": "box", "layer": "M7", "box": f(["=trunk.vss0", strap(core_n)[1], "=trunk.vss1", strap(core_n)[3]])},
                                           {"ref": "box", "layer": "M8", "box": strap(core_n)}], "style": "strap", "axis": "x", "layers": ["M8"]})
    vss['links'].insert(0, {"name": "core_bus", "style": "stack", "from": {"ref": "box", "layer": "M6", "box": ["=%s.x1" % bus(core_n), "=%s.y1" % bus(core_n), "=%s.x2" % bus(core_n), "=%s.y2" % bus(core_n)]},
                            "to": {"ref": "box", "layer": "M8", "box": ["=%s.x1" % bus(core_n), "=%s.y1" % bus(core_n), "=%s.x2" % bus(core_n), "=%s.y2" % bus(core_n)]}})
    if dec:
        vss['links'].append({"name": "decap", "when": "cell:DECAP", "from": {"ref": "box", "layer": "M8", "box": ["=DECAP.port.VSS.x1", "=DECAP.port.VSS.y1 - 6.0", "=DECAP.port.VSS.x2", "=DECAP.port.VSS.y2"]},
                             "to": "ring.left", "style": "strap", "axis": "x", "layers": ["M8"], "land": {"width": 0.0}})
    vss['pins'] = [{"box": ["=%s - 10.0" % vx, "=ring.y1", "=%s + 10.0" % vx, "=ring.y1 + ring.w"], "layer": "AP"}]
    con['VSS'] = vss
    # VDD
    vdd = {"class": "power", "trunks": OD([
        ("vddL", {"box": ["=trunk.vdd0", "=" + y_lo, "=trunk.vdd1", "=" + y_hi], "from": [0, 0], "to": [0, 1], "layers": ["M8", "M9"]}),
        ("vddR", {"box": mx(["=trunk.vdd0", "=" + y_lo, "=trunk.vdd1", "=" + y_hi]), "from": [0, 0], "to": [0, 1], "layers": ["M8", "M9"]})]),
        "links": [{"name": "core_bus", "style": "stack", "from": {"ref": "box", "layer": "M6", "box": ["=%s.x1" % bus(core_p), "=%s.y1" % bus(core_p), "=%s.x2" % bus(core_p), "=%s.y2" % bus(core_p)]},
                   "to": {"ref": "box", "layer": "M8", "box": ["=%s.x1" % bus(core_p), "=%s.y1" % bus(core_p), "=%s.x2" % bus(core_p), "=%s.y2" % bus(core_p)]}}]}
    for side, f in (('L', lambda b: b), ('R', mx)):
        vdd['links'].append({"name": "core_%s" % side, "doc": "PMOS core source (VDD) -> side VDD trunk: M8 sheet below the bus",
                             "terminals": [{"ref": "box", "layer": "M8", "box": f(["=trunk.vdd0", strap(core_p)[1], "=trunk.vdd1", strap(core_p)[3]])},
                                           {"ref": "box", "layer": "M8", "box": strap(core_p)}], "style": "strap", "axis": "x", "layers": ["M8"]})
    if dec:
        vdd['links'].append({"name": "decap", "max_r": 1000.0, "when": "cell:DECAP", "from": "DECAP.port.VDD", "to": "VDD.vddL", "style": "strap", "axis": "x", "layers": ["M8"]})
    vdd['pins'] = [{"box": ["=trunk.vdd0", "=%s - 10.0" % y_hi, "=trunk.vdd1", "=" + y_hi], "layer": "M8"}]
    con['VDD'] = vdd
    # bit lines: left and right M4 columns, M3 bus at the bottom
    lineL = ["=trunk.bits_x.{net} - 0.15", "=%s - 0.15" % ybits, "=trunk.bits_x.{net} + 0.15", "=%s + 1.0" % y_hi]
    links = []
    for side, f in (('L', lambda b: b), ('R', mx)):
        b = f(lineL)
        links.append({"name": "line_" + side, "for_each": "list:trunk.bits", "style": "strap", "layers": ["M4"], "axis": "y",
                      "terminals": [{"ref": "box", "layer": "M4", "box": [b[0], b[1], b[2], "=%s + 0.15" % ybits]},
                                    {"ref": "box", "layer": "M4", "box": [b[0], "=%s - 1.0" % y_hi, b[2], b[3]]}]})
    links.append({"name": "bus", "for_each": "list:trunk.bits", "style": "strap", "layers": ["M3"], "axis": "x",
                  "terminals": [{"ref": "box", "layer": "M4", "box": [lineL[0], "=%s - 0.15" % ybits, lineL[2], "=%s + 0.15" % ybits]},
                                {"ref": "box", "layer": "M4", "box": mx([lineL[0], "=%s - 0.15" % ybits, lineL[2], "=%s + 0.15" % ybits])}],
                  "pin": {"layer": "M4", "box": [lineL[0], "=%s - 0.15" % ybits, lineL[2], "=%s + 0.85" % ybits]}})
    con['BITLINES'] = {"class": "ctrl", "doc": "bit lines both sides (M4), joined under the cores (M3); pins bottom left", "links": links}
    con['VDC'] = {"class": "bias", "when": "=T.get('_vdc_unused', True)", "pins": [{"layer": "M4", "box": ["=trunk.vdd0", "=%s - 2.2" % ybits_min, "=trunk.vdd0 + 1.0", "=%s - 1.8" % ybits_min]}]}
    ring_y1 = "min(content.y1, %s - 3.0)" % ybits_min
    return con, ring_y1


DU_SS_GAP_MIN = 28.0        # du same side: winding leg gap floor (round-1 coil)
DU_SS_CORE_HALF = 46.0      # du same side: array core half-width budget (2 cap columns; round 2 user item 9)


def du_same_side():
    """Du with all four legs on one side (Flux same_side_paired 1:1, crossing cross), du.layout templates/autotracking.json."""
    p = _out('du/autotracking.json')
    t = OD()
    t['schema'] = 'vco.layout_template.v2'
    t['engine'] = 'v2'
    t['family'] = 'du'
    t['variant'] = 'autotracking'
    t['_status'] = ('Du, transformer legs on one side (user rule 2026-11-23): Flux same_side_paired 1:1 (cross), one symmetric main '
                    'array between each winding\'s legs, cores right under the arrays on the axis; generated by '
                    'tools/layout_xfmr_templates.py du_same_side(). The former opposite-legs floorplan: du/autotracking_opposite.json.')
    t['transformer'] = OD([("cell", "IND_XFMR"), ("instance", "L_XFMR"), ("model", "coplanar_transformer"), ("winding_style", "symmetric_interwoven"),
                           ("leg_placement", "same_side_paired"), ("crossing_style", "cross"), ("inner_diameter", 110.0), ("primary_width", 6.0),
                           ("secondary_width", 6.0), ("primary_turns", 1), ("secondary_turns", 1), ("spacing", 3.0), ("coupling_gap", 3.0), ("leg_length", 5.0),
                           ("terminal_gap", 37.0), ("primary_center_tap", True), ("secondary_center_tap", True), ("tap_lead", "none"),
                           ("pgs_width", 1.0), ("pgs_spacing", 3.0),
                           ("ports", OD([("P1", "OUTP"), ("P2", "N1"), ("PCT", "PCT"), ("S1", "OUTN"), ("S2", "N2"), ("SCT", "SCT")]))])
    t['polarity'] = ('Flux same_side_paired 1:1 cross: pins P1 P2 S2 S1 left to right (as 2:2), taps on the far side of the coil. '
                     'Filament Neumann on the Flux serial centre lines (D 110, Flux 08c5e91): M(P1->P2, S1->S2) = -134 pH (P1 and S2 '
                     'dotted, the 2:2 sign). Half windings oriented outer end -> tap: P1h.S1h -8, P1h.S2h +64, P2h.S1h +64, P2h.S2h +2, '
                     'P1h.P2h +12 pH. Graph KAABA(OUTP, OUTN) < 0, KAABB(OUTP, N2) > 0, KABBA(N1, OUTN) > 0 match; KABBB and KAAAB '
                     '(< 0 in the graph) are ~0 / slightly > 0 on one turn (the two halves of a single turn are opposite sides of '
                     'the loop): full-winding M(OUTP->N1, OUTN->N2) < 0 as in the graph -> P1 = OUTP, P2 = N1, S1 = OUTN, S2 = N2, '
                     'no pin permutation (outer legs OUTP | OUTN, inner legs N1 | N2; PCT = T1, SCT = T2).')
    t['sizing'] = ('graph: winding A / B 2 x 83 pH halves, k_half -0.49 -> 248 pH differential, k(A, B) 0.45 per half (full-winding '
                   '0.60). Paired 1:1 cross, w 6, D 110: Mohan ~248 pH per winding (Flux feasibility scan, leg gap 37); D >= 94 at '
                   'leg_pair_gap 22, >= 104 at 32, <= 140. The per-bit main bank (replicate_mcap) needs 39.96 um between one '
                   'winding\'s legs (plan gap 42); 2:2 (D 72) allowed <= 41.745 with tap_midpoint_shift above 40. EMX: docs/LAYOUT.md '
                   '"Same-side transformer VCOs". The legs below the coil add to L (no L/k solver yet).')
    # the split entries keep the round-1 leg gaps (Flux coil unchanged) although the cross caps now hang under the cores
    t['same_side'] = OD([("windings", OD([("P", ["CT_MAIN", "C0", "C0_R", "split:CCA", "split:CCB_R"]),
                                          ("S", ["CT_MAIN", "C0B", "C0B_R", "split:CCB", "split:CCA_R"])])),
                         ("pair_gap", ["GM_N"])])
    t['gm_style'] = 'AB'
    t['checks'] = 'plan_same_side'
    t['split'] = {'params': {
        'assembly': {'top_gap': 2.0,
                     '_doc': "Keep the top bit's Active M9 contact at least 2 um from the assembled Passive coil."},
        'gm': {'GM_N': {'drain_strap_layers': ['M8', 'M8'], 'gate_strap_layers': ['M8', 'M8'],
                       '_doc': 'Connect both bands to their Active M8 bus before the single VIA8 landing.'}}
    }}
    t["params"] = {"gm": {"GM_N": {"drain_strap_layers": ["M9", "M9"], "gate_strap_layers": ["M9", "M9"], "gate_band_gap": 2.5,
                                   "_doc": "core bands on M9 (M7 / M6 = 0.11 ohm/sq); AB: the two nets' bands do not overlap in x, one layer keeps both sides equal"},
                          "GM_P": {"drain_strap_layers": ["M8", "M8"], "gate_strap_layers": ["M8", "M8"], "gate_band_gap": 2.5,
                                   "_doc": "round 2: M8 bands (0.02 ohm/sq): the inner legs (M9) run on over GM_P to the capacitor rows below"}},
                   "assembly": {"xfmr_trunk_gap": 2.0, "_doc": "core straps land M8 on the VSS trunk next to the M8 VDD trunk (M8.S.3)"}}
    blocks = OD()
    # winding leg gaps floored at the round-1 value (28: the MIM split halves between the legs), so the Flux coil is the
    # same for MIM and MOM designs although nothing but the arrays hangs between one winding's legs now
    g = "=max(plan.gap_P, plan.gap_S, %r)" % DU_SS_GAP_MIN
    blocks['L_XFMR'] = {"gen": "magnetic", "kind": "transformer", "cell": "IND_XFMR", "request": "transformer", "inst": "L_XFMR",
                        "opts": {"request": {"primary_terminal_gap": g, "secondary_terminal_gap": g,
                                             "leg_pair_gap": "=plan.pair_gap + 4.0"}}}
    dxv = " - legsA.cx"
    # round 2 (user item 9): each winding's bank is wider than its leg pair (sca.cap_columns from core_half_max): it moves
    # outward off its pair (leg_shift auto) until its N side stays 2 um short of half the pair distance (the other
    # winding's bank): the array runs under / past the outer leg, the M9 contact bars still land on both own legs
    sca = lambda inst, ln: {"gen": "sca", "inst": "CT_MAIN", "instance": inst, "opts": {
        "leg_gap": "=legsA.gap", "leg_w": "=legsA.w", "core_half_max": DU_SS_CORE_HALF, "leg_shift": "auto",
        "n_reach_max": "=(legsB.cx - legsA.cx) / 2 - 2.0"}}
    blocks['ARR_A'] = sca('CT_A', 'OUTP')
    blocks['ARR_B'] = sca('CT_B', 'OUTN')
    blocks['XSIDE_A'] = {"gen": "group", "group": "A"}
    blocks['XSIDE_B'] = {"gen": "group", "group": "B"}
    blocks['GM_N'] = {"gen": "gm", "opts": {"leg_gap": "=legsC.gap", "leg_w": "=legsC.w", "style": "=T.gm_style", "left_net": "N1"}}
    blocks['GM_P'] = {"gen": "gm", "opts": {"leg_gap": "=legsO.gap", "leg_w": "=legsO.w", "style": "=T.gm_style", "left_net": "OUTP"}}
    # fixed and cross-coupling capacitors under the cores (legs -> arrays -> cores -> the rest): rows across any two legs
    blocks['CAPS'] = {"gen": "split_cap", "inst": "CAPS", "opts": {
        "devices": ["C0", "C0B", "C0_R", "C0B_R", "CCA", "CCA_R", "CCB", "CCB_R"],
        "leg_nets": ["OUTP", "N1", "N2", "OUTN"],
        "leg_x": "=(legsO.P.x1, legsO.P.x2, legsC.P.x1, legsC.P.x2, legsC.N.x1, legsC.N.x2, legsO.N.x1, legsO.N.x2)",
        "vss_xs": "=(trunk.vss_x, -trunk.vss_x)"}}
    blocks['DECAP'] = {"gen": "decap", "when": "cell:DECAP"}
    t['blocks'] = blocks
    t['anchors'] = OD([
        ("legsA", {"of": "L_XFMR", "ports": ["OUTP", "N1"], "width": "lead"}),
        ("legsB", {"of": "L_XFMR", "ports": ["N2", "OUTN"], "width": "lead"}),
        ("legsC", {"of": "L_XFMR", "ports": ["N1", "N2"], "width": "lead"}),
        ("legsO", {"of": "L_XFMR", "ports": ["OUTP", "OUTN"], "width": "lead"}),
        ("xt", {"after": "L_XFMR", "values": {"x_t": "=snap(legsA.cx - EST('ARR_A', 'shift') + EST('ARR_A', 'x_left') - 4.0)"}}),
        ("trunk", {"after": "L_XFMR", "bit_lines": {"x": "=xt.x_t", "pitch": "assembly.xfmr_bitline_pitch", "cells": ["CT_MAIN"]},
                   "values": OD([("vss0", "=snap(trunk.bits_min - 0.6 - P('route.VSS.xfmr_trunk_width'))"), ("vss1", "=snap(trunk.bits_min - 0.6)"),
                                 ("vdd0", "=snap(trunk.vss0 - P('assembly.xfmr_trunk_gap') - P('route.VDD.xfmr_trunk_width'))"),
                                 ("vdd1", "=snap(trunk.vss0 - P('assembly.xfmr_trunk_gap'))"), ("vss_x", "=(trunk.vss0 + trunk.vss1) / 2")])})])
    bot = "=min(XSIDE_A.frame.y1, XSIDE_B.frame.y1)"
    t['place'] = [
        {"name": "transformer", "block": "L_XFMR", "at": "origin"},
        {"name": "winding A group (OUTP | N1), local left = OUTP", "block": "XSIDE_A", "at": ["=legsA.cx", "=L_XFMR.port.OUTP.y1"]},
        {"name": "winding B group (N2 | OUTN): the A recipe, mirrored", "block": "XSIDE_B", "at": ["=legsB.cx", "=L_XFMR.port.OUTN.y1"], "orient": "MY"},
        {"name": "NMOS core between the inner legs, right under the arrays", "block": "GM_N", "between": ["legsC.P", "legsC.N"],
         "below": bot, "gap": "assembly.block_gap", "fit": "=EST('GM_N', 'width') + 1.0"},
        {"name": "PMOS core between the outer legs, under the NMOS core", "block": "GM_P", "between": ["legsO.P", "legsO.N"],
         "below": "GM_N", "gap": ["assembly.block_gap", "route.SRC.core_strap_h", 1.0]},
        {"name": "capacitor rows under the cores (the inner legs run on over GM_P's M8 bands)", "block": "CAPS", "at": [0.0, 0.0],
         "below": "GM_P", "gap": ["route.SRC.core_strap_h", 2.5]},
        {"name": "decap", "block": "DECAP", "orient": "MY", "right": "=trunk.vdd0 - 4.0", "align_y": "=EST('DECAP', 'height') / 2"}]
    t['groups'] = OD([("A", ss_group('XSIDE_A', ('OUTP', 'N1'), [('array', 'ARR_A')], dxv, shifted=('ARR_A',))),
                      ("B", ss_group('XSIDE_B', ('OUTN', 'N2'), [('array', 'ARR_B')], dxv, shifted=('ARR_B',)))])
    con, ring_y1 = ss_services('GM_N', 'GM_P', low='CAPS')
    rm, rw = "P('assembly.ring_margin')", "P('assembly.ring_width')"
    t['frame'] = {"ring": {"box": ["=snap(min(content.x1, trunk.vdd0, DECAP.frame.x1) - %s - %s)" % (rm, rw), "=snap(%s - %s - %s)" % (ring_y1, rm, rw),
                                   "=snap(max(content.x2, -trunk.vdd0) + %s + %s)" % (rm, rw), "=snap(content.y2 + %s + %s)" % (rm, rw)]},
                  "shield": {"of": "L_XFMR", "kind": "xfmr", "strap_gap": 3.0, "strap_dir": "up"}}
    leg = lambda net, grp, port, core, legs, pins=True: dict({"class": "tank", "max_r": 0.5, "links": [
        {"name": "leg", "style": "strap", "layers": ["M9"], "leg": True, "track": "=(%s.x1, -1e5, %s.x2, 1e5)" % (legs, legs),
         "terminals": ["%s.port.%s" % (grp, port), "%s.port.%s" % (core, net), "CAPS.port.%s" % net]}]},
        **({"pins": [{"wire": "leg", "at": "bottom", "size": 2.0, "layer": "M9"}]} if pins else {}))
    con2 = OD()
    # explicit (not mirrored) legs: the capacitor rows are not mirror images (CCA / CCB take one row each)
    con2['OUTP'] = leg('OUTP', 'XSIDE_A', 'legL', 'GM_P', 'legsO.P')
    con2['OUTN'] = leg('OUTN', 'XSIDE_B', 'legL', 'GM_P', 'legsO.N')
    con2['N1'] = leg('N1', 'XSIDE_A', 'legR', 'GM_N', 'legsC.P', pins=False)
    con2['N2'] = leg('N2', 'XSIDE_B', 'legR', 'GM_N', 'legsC.N', pins=False)
    con2.update(con)
    t['connect'] = con2
    t['symmetry'] = {"axis": "x=0", "pairs": [["OUTP", "OUTN"], ["N1", "N2"]]}
    t['hooks'] = [{"hook": "xfmr.tap_res", "of": "L_XFMR", "res": "RREJ", "place": "auto"}]
    t['notes'] = ["legs left to right: OUTP (P1) | N1 (P2) || N2 (S2) | OUTN (S1); round 2 (user item 9): from the pins down "
                  "the arrays (CT_A on winding A, CT_B mirrored, each moved outward off its leg pair), then the cores (GM_N "
                  "between the inner legs, GM_P between the outer legs), then the rest: C0 / C0B and the cross caps CCA / CCB "
                  "in rows under GM_P (blocks.SplitCap row mode; the inner legs run on over GM_P, whose bands are M8)",
                  "taps PCT = T1 / SCT = T2 are internal pins on the TAP stacks (tap_lead none); RREJ between the two tap pins "
                  "when clear of the coil, else above the coil on the axis, leads straight up from the pins (hook xfmr.tap_res place auto)",
                  "control strips outside, trunks on both sides; the bit bus (M3) under the capacitor rows"]
    with open(p, 'w') as fh:
        _dump(t, fh)
        fh.write('\n')


def lim_same_side():
    """Lim with both windings' legs on one side (Flux same_side_nested 1:2), lim.layout templates/inverse_f.json."""
    import os
    p = _out('lim/inverse_f.json')
    t = OD()
    t['schema'] = 'vco.layout_template.v2'
    t['engine'] = 'v2'
    t['family'] = 'lim'
    t['variant'] = 'inverse_f'
    t['_status'] = ('Lim, transformer legs on one side (user rule 2026-11-23): Flux same_side_nested 1:2 (user choice 2026-11-24: '
                    '1-turn drain winding inside, 2-turn gate winding outside), legs down from Flux, coil mirrored (MY) so P1 / S1 '
                    'are on the left; generated by tools/layout_xfmr_templates.py lim_same_side().')
    t['transformer'] = OD([("cell", "IND_XFMR"), ("instance", "L_XFMR"), ("model", "coplanar_transformer"), ("winding_style", "symmetric_interwoven"),
                           ("leg_placement", "same_side_nested"), ("inner_diameter", 124.0), ("primary_width", 6.0), ("secondary_width", 6.0),
                           ("primary_turns", 1), ("secondary_turns", 2), ("spacing", 3.0), ("coupling_gap", 3.0), ("leg_length", 5.0),
                           ("terminal_gap", 36.0), ("primary_center_tap", True), ("secondary_center_tap", True), ("tap_lead", "none"),
                           ("pgs_width", 1.0), ("pgs_spacing", 3.0),
                           ("ports", OD([("P1", "DP"), ("P2", "DN"), ("PCT", "PCT"), ("S1", "OUTN"), ("S2", "OUTP"), ("SCT", "SCT")]))])
    t['polarity'] = ('Flux same_side_nested 1:2 (08c5e91): legs at the bottom, P1 / S1 on the right in Flux coordinates '
                     '(MY here: left). Filament Neumann on Flux metrics.arm_centerlines (terminal -> TAP, D 124): P1.S1 +109, '
                     'P1.S2 -88, P2.S1 -88, P2.S2 +109, P1.P2 +17, S1.S2 -133 pH. Graph (arms terminal -> MID): KDAGA(DP, OUTP) '
                     '< 0, KDAGB(DP, OUTN) > 0, KDBGA(DN, OUTP) > 0, KDBGB(DN, OUTN) < 0, KGAGB < 0 -> P1 = DP, P2 = DN (drain, '
                     '1 turn, inner pair), S1 = OUTN, S2 = OUTP (gate, 2 turns, outer pair), docs/NAMING section 3.1; KDADB '
                     '(< 0 in the graph) is ~0 on one turn. Left to right: OUTN | DP | DN | OUTP. PCT = SCT = MID (tie on the axis).')
    t['sizing'] = ('graph: drain 2 x 52 pH halves (k -0.515) -> 157 pH, gate 2 x 130 pH -> 394 pH, k(D, G) 0.48. User choice '
                   '(2026-11-24): nested 1:2, D ~110, L not matched yet. The per-bit CT_AUX (replicate_mcap) needs a 42 um drain '
                   'gap; Flux 1:2 allows <= 36.45 at D 110, 41.42 at D 122, so D 124 (w 6). EMX: docs/LAYOUT.md "X1".')
    t['same_side'] = OD([("windings", OD([("P", ["diff:CT_AUX", "C0", "C0_R", "GM_P", "GM_N"]), ("S", ["CT_MAIN"])]))])
    t['checks'] = 'plan_same_side'
    # ---------------------------------------------------------------------------------- round 2 (user item 10, S3)
    # Column stack below the coil, every leg straight down (no jog): C0, CT_AUX on the drain legs, CT_MAIN on the gate
    # legs, then the two cores. Both windings meet their capacitors first, then the cores, then nothing else (user
    # item 10). The gate legs pass over CT_AUX: its contact bars break under them (M8 bridge, sca option cross_legs).
    # Supplies / bias / bits never run beside the coil: horizontal straps into the ring sides (VDD ring, VSS landing
    # strips; user item 13), bit pins outside the ring at the bank rows.
    t['params'] = {"gm": {k: {"gate_strap_layers": ["M8", "M7"], "_doc": "gate band to the far gate leg (under the other drain leg): M8"}
                          for k in ("GM_P", "GM_N")},
                   "route": {"SRC": {"core_strap_h": 9.0, "_doc": "PMOS source sheet to the VDD ring sides (~130 um each way): 9 um keeps VDD R_dc < 1 ohm"}}}
    blocks = OD()
    blocks['L_XFMR'] = {"gen": "magnetic", "kind": "transformer", "cell": "IND_XFMR", "request": "transformer", "inst": "L_XFMR",
                        "opts": {"request": {"primary_terminal_gap": "=plan.gap_P"}}}
    blocks['CAPS'] = {"gen": "fixed_cap", "inst": "CAPS", "opts": {"devices": ["C0", "C0_R"], "xi": "=legsI.xi", "xo": "=legsI.xo",
                                                                  "vss_x": "=snap(-(legsO.xo + 4.0))", "left_net": "DP"}}
    blocks['ARR_AUX'] = {"gen": "sca", "inst": "CT_AUX", "opts": {"ended": "diff", "leg_gap": "=legsI.gap", "leg_w": "=legsI.w",
                                                                 "cross_legs": "=[(legsO.xi, legsO.xo)]"}}
    blocks['ARR_MAIN'] = {"gen": "sca", "inst": "CT_MAIN", "opts": {"leg_gap": "=legsO.gap", "leg_w": "=legsO.w"}}
    blocks['GM_P'] = {"gen": "gm_single", "inst": "GM_P", "opts": {"d_leg": "=(legsI.P.x1, legsI.P.x2)", "g_leg": "=(legsO.N.x1, legsO.N.x2)",
                                                                  "leg_pads": "band"}}
    blocks['GM_N'] = {"gen": "gm_single", "inst": "GM_N", "opts": {"d_leg": "=(legsI.N.x1, legsI.N.x2)", "g_leg": "=(legsO.P.x1, legsO.P.x2)",
                                                                  "leg_pads": "band"}}
    # Direct split routing moves narrow main-bank bits toward the drain pair.
    t['split'] = {'blocks': {'ARR_MAIN': {'opts': {'cross_legs': '=[(legsI.xi, legsI.xo)]'}}}}
    t['blocks'] = blocks
    t['anchors'] = OD([
        ("legsI", {"of": "L_XFMR", "ports": ["DP", "DN"], "width": "lead"}),
        ("legsO", {"of": "L_XFMR", "ports": ["OUTN", "OUTP"], "width": "lead"})])
    sh = "P('route.SRC.core_strap_h')"
    t['place'] = [
        {"name": "transformer (legs down; MY puts P1 / S1 left)", "block": "L_XFMR", "at": "origin", "orient": "MY"},
        {"name": "C0 across the drain legs, first below the pins", "block": "CAPS", "between": ["legsI.P", "legsI.N"],
         "top": "=min(legsI.lead_bot, legsO.lead_bot) - P('assembly.top_gap')"},
        {"name": "aux bank on the drain legs (gate legs over it: contact bars bridged on M8)", "block": "ARR_AUX",
         "between": ["legsI.P", "legsI.N"], "below": "CAPS",
         "gap": ["assembly.block_gap", -1.0], "clear": [{"ref": "CAPS", "box": "frame", "rule": "mim_flavour",
                                                        "gap": "=P('assembly.block_gap') - 1.0 + P('assembly.mim_flavour_gap')"}]},
        {"name": "main bank on the gate legs (P = OUTP on the right: MY, control zone right)", "block": "ARR_MAIN", "orient": "MY",
         "between": ["legsO.P", "legsO.N"], "below": "ARR_AUX", "gap": ["assembly.block_gap", 1.0]},
        {"name": "PMOS core (drain DP, gate OUTP) below both banks, MX: source sheet on top, gate band at the bottom",
         "block": "GM_P", "at": [0.0, 0.0], "orient": "MX", "below": "ARR_MAIN", "gap": ["assembly.block_gap", "route.SRC.core_strap_h", 1.0]},
        {"name": "NMOS core (drain DN, gate OUTN) at the bottom: gate band next to GM_P's, source straight down to the ring",
         "block": "GM_N", "at": [0.0, 0.0], "below": "GM_P", "gap": ["assembly.block_gap", 1.0]}]
    con = OD()
    # every leg straight down from its pin: caps first, then the core (user item 10)
    for net, legs, port, bank, core in (('DP', 'legsI.P', 'DP', 'ARR_AUX.port.P', 'GM_P.port.DP'),
                                        ('DN', 'legsI.N', 'DN', 'ARR_AUX.port.N', 'GM_N.port.DN')):
        con[net] = {"class": "tank", "max_r": 0.5, "links": [{"name": "leg", "style": "strap", "layers": ["M9"], "leg": True,
                    "track": "=(%s.x1, -1e5, %s.x2, 1e5)" % (legs, legs), "terminals": ["L_XFMR.port.%s" % port, bank, core]}]}
    con['OUTN'] = {"class": "tank", "max_r": 0.5, "links": [{"name": "leg", "style": "strap", "layers": ["M9"], "leg": True,
                   "track": "=(legsO.P.x1, -1e5, legsO.P.x2, 1e5)", "terminals": ["L_XFMR.port.OUTN", "ARR_MAIN.port.N", "GM_N.port.OUTN"]}],
                   "pins": [{"wire": "leg", "at": "bottom", "size": 2.0, "layer": "M9"}]}
    con['OUTP'] = {"mirror": "OUTN", "class": "tank", "max_r": 0.5, "pins": [{"wire": "leg", "at": "bottom", "size": 2.0, "layer": "M9"}]}
    bus = lambda c: "XF('%s', -%s.dims.width / 2, %s.dims.y_bus - 1.0, %s.dims.width / 2, %s.dims.y_bus + 0.1)" % (c, c, c, c, c)
    sheet = lambda c: ["=%s.x1" % bus(c), "=%s.y1" % bus(c), "=%s.x2" % bus(c), "=%s.y1 + 1.1 + %s" % (bus(c), sh)]   # GM_P is MX: above its bus
    busbox = lambda c, lay: {"ref": "box", "layer": lay, "box": ["=%s.x1" % bus(c), "=%s.y1" % bus(c), "=%s.x2" % bus(c), "=%s.y2" % bus(c)]}
    # bank control zones (uA): VDD / VSS rails -> the ring side of the zone (aux left, main right), horizontal straps
    # at the bank edges away from the core sheet: aux VDD top (M7) / VSS bottom (M6 under the zone's VDD rail); main
    # VSS top (M6) / VDD bottom (M7: next to the PMOS source sheet, same net)
    def zbox(bank, net, edge, lay='M7'):
        y = ["=%s.frame.y2 - 0.3" % bank, "=%s.frame.y2 + 1.2" % bank] if edge == 'top' else \
            ["=%s.frame.y1 - 1.2" % bank, "=%s.frame.y1 + 0.3" % bank]
        return {"ref": "box", "layer": lay, "draw": True, "box": ["=%s.port.%s.x1" % (bank, net), y[0], "=%s.port.%s.x2" % (bank, net), y[1]]}
    av, as_ = zbox('ARR_AUX', 'VDD', 'top'), zbox('ARR_AUX', 'VSS', 'bottom')
    mv, ms_ = zbox('ARR_MAIN', 'VDD', 'bottom'), zbox('ARR_MAIN', 'VSS', 'top')
    ctrl = "control-zone supply rail (inverters, bias resistors: uA): no series-R budget"
    con['VSS'] = {"class": "ground", "links": [
        {"name": "c0_bulk", "doc": "C0 poly-shield tie (no current): M7 from the M6 line's end to the left landing strip",
         "from": {"ref": "box", "layer": "M7", "draw": True, "box": ["=snap(-(legsO.xo + 4.0)) - 0.3",
                                                                     "=CAPS.y - 2.0", "=snap(-(legsO.xo + 4.0)) + 0.3", "=CAPS.y - 1.0"]},
         "to": "ring.left", "style": "strap", "axis": "x", "layers": ["M7"], "land": {"width": 6.5}, "max_r": 1000.0},
        {"name": "aux_rail", "doc": ctrl, "from": as_, "to": "ring.left", "style": "strap", "axis": "x", "layers": ["M6"],
         "width": 1.0, "align": "low", "land": {"width": 6.5}, "max_r": 1000.0,
         "_doc": "M6 under the zone's VDD rail (M7)"},
        {"name": "main_rail", "doc": ctrl, "from": ms_, "to": "ring.right", "style": "strap", "axis": "x", "layers": ["M6"],
         "width": 1.0, "align": "high", "land": {"width": 6.5}, "max_r": 1000.0,
         "_doc": "M6 under the zone's VDD rail (M7)"},
        {"name": "core_bus", "style": "stack", "from": busbox('GM_N', 'M6'), "to": busbox('GM_N', 'M8')},
        {"name": "core", "doc": "NMOS core source (M6 + M8 bus) straight down to the bottom landing strip",
         "from": {"ref": "box", "layer": "M8", "box": ["=%s.x1" % bus('GM_N'), "=%s.y1" % bus('GM_N'), "=%s.x2" % bus('GM_N'), "=%s.y2" % bus('GM_N')]},
         "to": "ring.bottom", "style": "strap", "layers": ["M8"], "land": {"width": 0.0}}],
        "pins": [{"box": [-10.0, "=ring.y1", 10.0, "=ring.y1 + ring.w"], "layer": "AP"}]}
    con['VDD'] = {"class": "power", "links": [
        {"name": "aux_rail", "doc": ctrl, "from": av, "to": "VDD.ring_left", "style": "strap", "axis": "x", "layers": ["M7"], "max_r": 1000.0},
        {"name": "main_rail", "doc": ctrl, "from": mv, "to": "VDD.ring_right", "style": "strap", "axis": "x", "layers": ["M7"],
         "width": 0.9, "align": "low", "max_r": 1000.0},
        {"name": "core_bus", "style": "stack", "from": busbox('GM_P', 'M6'), "to": busbox('GM_P', 'M8')},
        {"name": "core", "doc": "PMOS core source -> VDD ring left side (M8 sheet above the bus: GM_P is MX)",
         "from": {"ref": "box", "layer": "M8", "box": sheet('GM_P')}, "to": "VDD.ring_left", "style": "strap", "axis": "x", "layers": ["M8"]},
        {"name": "core_R", "doc": "PMOS core source -> VDD ring right side",
         "from": {"ref": "box", "layer": "M8", "box": sheet('GM_P')}, "to": "VDD.ring_right", "style": "strap", "axis": "x", "layers": ["M8"]}],
        "pins": [{"box": [-4.0, "=ring.y1", 4.0, "=ring.y1 + ring.vdd_w"], "layer": "M9",
                  "_doc": "VDD ring bottom at the axis: the PMOS core (the VDD load) is at the bottom"}]}
    # bit buses: M4 down out of the bank, M3 sideways to pins outside the ring (aux left, main right: its zone is right)
    pin_y = lambda bank: "=%s.frame.y1 - 2.0 - P('assembly.pin_pitch') * {k}" % bank
    def bits(bank, side):
        y = pin_y(bank)[1:]
        bx = ["=ring.x1 - 2.0", "=%s - 0.15" % y, "=ring.x1 - 1.0", "=%s + 0.15" % y] if side == 'left' else \
             ["=ring.x2 + 1.0", "=%s - 0.15" % y, "=ring.x2 + 2.0", "=%s + 0.15" % y]
        return {"name": "bits_" + bank, "for_each": "port:%s:B\\d+" % bank, "style": "channel", "hv": ["M3", "M4"], "width": 0.3,
                "exit": "down", "from": "%s.port.{port}" % bank, "to": {"ref": "box", "layer": "M3", "box": bx},
                "pin": {"layer": "M3", "box": bx}}
    con['BITS'] = {"class": "ctrl", "doc": "bit buses: M4 down from each bank's control zone, M3 to the pins outside the ring",
                   "links": [bits('ARR_AUX', 'left'), bits('ARR_MAIN', 'right')]}
    con['VDC'] = {"class": "bias", "when": "=T.get('_vdc_unused', True)",
                  "pins": [{"layer": "M4", "box": ["=ring.x1 - 2.0", "=ARR_AUX.frame.y2 + 1.8", "=ring.x1 - 1.0", "=ARR_AUX.frame.y2 + 2.2"]}]}
    t['connect'] = con
    t['symmetry'] = {"axis": "x=0", "pairs": [["OUTN", "OUTP"]]}
    rm, rw = "P('assembly.ring_margin')", "P('assembly.ring_width')"
    t['frame'] = {"ring": {"box": ["=snap(content.x1 - %s - %s)" % (rm, rw), "=snap(content.y1 - %s - %s)" % (rm, rw),
                                   "=snap(content.x2 + %s + %s)" % (rm, rw), "=snap(content.y2 + %s + %s)" % (rm, rw)]},
                  "shield": {"of": "L_XFMR", "kind": "xfmr", "strap_gap": 14.0}}
    t['hooks'] = [{"hook": "xfmr.tap_link", "of": "L_XFMR", "kind": "tie"}]
    t['notes'] = ["legs left to right: OUTN (S1) | DP (P1) | DN (P2) | OUTP (S2); the drain (1-turn) pair is nested in the gate (2-turn) pair",
                  "round 2 (user item 10): every leg straight down; C0 and CT_AUX on the drain legs, CT_MAIN on the gate legs, then "
                  "GM_P / GM_N: both windings meet their capacitors first, then the cores, then nothing else",
                  "the gate legs pass over CT_AUX: its bit contact bars break under them, M8 bridge (sca option cross_legs); "
                  "CT_MAIN's cap columns start outside the switch slot (past the drain legs), its bars touch only the gate legs",
                  "supplies: bank control rails -> ring sides (M7), PMOS source -> VDD ring sides (M8 sheet), NMOS source -> "
                  "bottom landing strip (M8); no trunk beside the coil; bit pins outside the ring at the bank rows",
                  "PCT = SCT = MID: both TAPs are internal pins on the axis, tied by an M5 line (hook xfmr.tap_link tie)"]
    with open(p, 'w') as fh:
        _dump(t, fh)
        fh.write('\n')


# generated template (<family>/<file>) -> generator function; murphy / du-opposite read the committed file first (seed:
# they keep its v1 sections), du / lim same-side are written from scratch
GENERATED = ('murphy/cmos.json', 'du/autotracking_opposite.json', 'du/autotracking.json', 'lim/inverse_f.json')
FUNCTIONS = OD([('murphy/cmos.json', 'murphy'), ('du/autotracking_opposite.json', 'du'),
                ('du/autotracking.json', 'du_same_side'), ('lim/inverse_f.json', 'lim_same_side')])
SEEDED = ('murphy/cmos.json', 'du/autotracking_opposite.json')


def generate_all(root=None):
    """Regenerate every template under ``root`` (<root>/<family>/<file>; default: the installed layout packs);
    murphy / du-opposite keep their v1 sections."""
    global R
    old = R
    if root is not None:
        R = str(Path(root)) + '/'
    try:
        murphy()
        du()
        du_same_side()
        lim_same_side()
    finally:
        R = old


def generate(rel, root):
    """Regenerate one template ``<family>/<file>`` under the scratch ``root`` (its seed must be there already)."""
    global R
    old = R
    R = str(Path(root)) + '/'
    try:
        globals()[FUNCTIONS[rel]]()
    finally:
        R = old
    return Path(root) / rel


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write_recipes():
    """Record the sha256 of every generated template in its pack's recipe (generators/xfmr_templates.json)."""
    for rel in GENERATED:
        fam, name = rel.split('/', 1)
        f = pack_dir(fam) / RECIPE
        doc = json.loads(f.read_text(encoding='utf-8'), object_pairs_hook=OD)
        for o in doc['outputs']:
            if o['template'] == 'templates/' + name:
                o['sha256'] = _sha(source(rel))
        f.write_text(json.dumps(doc, indent=1, ensure_ascii=False) + '\n', encoding='utf-8')


def check():
    """Regenerate into a scratch copy of the committed files; returns [(file, reason)] of differences (generator
    output vs the pack template, and the pack recipe's sha256)."""
    import shutil
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix='xfmr-templates-'))
    try:
        bad = []
        for f in GENERATED:
            try:
                src = source(f)
            except ValueError as e:              # PackNotInstalled
                bad.append((f, str(e)))
                continue
            (tmp / f).parent.mkdir(parents=True, exist_ok=True)
            if src.exists():
                shutil.copy2(str(src), str(tmp / f))
        if bad:
            return bad
        generate_all(tmp)
        for f in GENERATED:
            a, b = source(f), (tmp / f)
            if not a.exists():
                bad.append((f, 'missing in its layout pack (%s)' % a))
            elif a.read_bytes() != b.read_bytes():
                bad.append((f, 'differs from the generator output (run tools/layout_xfmr_templates.py and commit)'))
            else:
                fam, name = f.split('/', 1)
                doc = json.loads((pack_dir(fam) / RECIPE).read_text(encoding='utf-8'))
                want = [o.get('sha256') for o in doc.get('outputs') or [] if o.get('template') == 'templates/' + name]
                if want != [_sha(a)]:
                    bad.append((f, 'recipe %s sha256 %s is not the template (run tools/layout_xfmr_templates.py)' % (RECIPE, want)))
        return bad
    finally:
        shutil.rmtree(str(tmp), ignore_errors=True)


if __name__ == '__main__':
    if '--check' in sys.argv[1:]:
        diffs = check()
        for f, why in diffs:
            print('%s: %s' % (f, why))
        print('templates %s' % ('differ' if diffs else 'reproducible'))
        sys.exit(1 if diffs else 0)
    generate_all()
    write_recipes()
