"""Top-level assembly of a class-B VCO from a layout template (layout pack or legacy data/layout, layout.packreg).

Coordinates: origin = inductor centre, x = 0 symmetry axis, um. Blocks listed in
``template.stack`` are placed between the legs from the PGS cut downwards, abutting with
``block_gap``; the legs (M9, inductor width) run straight down to the lowest RF strap.
Control strip + bit buses sit left of the left leg (inside CT_MAIN); ``side_right`` blocks
(PMOS head source, DECAP) sit right of the right leg. VSS: AP ring (SHIELD cell) + an M7 trunk
on the left (the CT_MAIN VSS rail extended down to the ring). VDD: M7 bar above the ring fed
from the centre tap, M7 trunks down both sides.
"""
import copy
import json
import math
from pathlib import Path

from . import array, bitbank, blocks, checks, gm, inductor, packreg, params, passive, sca
from .gm import plate_stack
from .ctx import Ctx, dev
from .geom import union
from .pcells import snap

ROOT = Path(__file__).resolve().parents[2]
MIM_FLAVOUR_NW = 20.5     # MIM bodies of different flavours: CTMDMY (10 um each) must not touch (CBM.EN.2)


def _stderr(msg):
    import sys
    print(msg, file=sys.stderr)



def bank_mimflag(ctx, bank='CT_MAIN'):
    """mimflag of the bank capacitors (replicate unit or the LSB cell of a per-bit bank); None for a MOM bank."""
    cells = ctx.phys['cells']
    name = ctx.cellname(bank.replace('CT_', 'CTU_', 1))
    if name not in cells:
        name = next(s['cell'] for s in cells[ctx.cellname(bank)]['subs'])
    return dev(cells[name], 'CP').get('mimflag')
def _d_bus_under(top, r):
    """Source row D bus (tail / head current): M5 doubled in height over the S bus (M6 above the D bus is the row's
    S sheet) and M3 / M4 under it; own via arrays only below the row's D riser stacks (M2..M5 pads at the bus height;
    overlapping arrays misalign)."""
    db, sbr = r['ports']['D'][1], r['ports']['S'][1]
    for lay in ('M3', 'M4', 'M5'):
        top.rect(lay, (db[0], sbr[1], db[2], db[3]))
    vb_ = (db[0] + 0.1, sbr[1], db[2] - 0.1, db[1] - 0.2)
    top.via('VIA3', vb_)
    top.via('VIA4', vb_)


def _merge(base, over):
    """Template inheritance: dicts merged key by key (``null`` removes a key), everything else replaced."""
    out = copy.deepcopy(base)
    for k, v in over.items():
        if v is None:
            out.pop(k, None)
        elif isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def template_path(family, variant, pdk=None):
    """Template file of a family's variant / template name: its layout pack (``templates/<name>.json``; for a design of
    ``pdk``: the variant's ``pdk_templates`` entry when the pack has one), the legacy data/layout/<family>/<name>.json of
    an unpacked family (none bundled), else PackNotInstalled (layout.packreg)."""
    return packreg.template_path(family, variant, pdk)


def load_template(family, variant, path=None, pdk=None):
    """Layout template of ``family`` / ``variant`` (layout pack or legacy data/layout, :func:`template_path`), or the file
    ``path`` (a path; ``pack:<id>/<rel>`` / ``core:<rel>``; an old data/layout path of a migrated family resolves into
    its pack). ``"extends"`` merges a base template under it: ``pack:<id>/templates/<v>.json``, ``core:<rel>`` or the
    legacy id ``<family>/<file>`` (template v2: the shared frame / routes of a family)."""
    p = packreg.resolve(path) if path else template_path(family, variant, pdk)
    t = json.loads(p.read_text())
    seen = set()
    while t.get('extends'):
        ref = t.pop('extends')
        if ref in seen:
            raise ValueError('template %s: extends loop at %s' % (p, ref))
        seen.add(ref)
        base = json.loads(packreg.extends_path(ref).read_text())
        t = _merge(base, t)
    return t


@params.from_template(2)
def build(phys, rules, template, profile, cache_dir, log=None):
    log = log or _stderr
    ctx = Ctx(phys, rules, template)
    top = ctx.new(phys['top'])
    hrf = rules['spacing']['rf_min_width']
    gap_b = params.get('assembly.block_gap')
    # ------------------------------------------------------------------ plan checks (refuse before drawing)
    resolved, chk = checks.plan(phys, rules, template)
    ctx.report['checks'] = chk
    for wtxt in chk['warnings']:
        ctx.limit(wtxt)
    # ------------------------------------------------------------------ inductor
    ind_t = copy.deepcopy(template['inductor'])
    ind_suffix = ind_t.pop('cell', 'IND_TANK')
    inst_name = ind_t.pop('instance', 'L_TANK')
    ind_t.pop('leg_width', None)                        # leg width below the Flux lead (not a Flux parameter)
    ind_t['terminal_gap'] = resolved['terminal_gap']    # auto: ceil(max(H1, H1f, H2) + 2), checked against H3
    port_map = (ind_t.get('ports') or inductor.DEFAULT['ports'])
    ind = blocks.Magnetic(inst_name, kind='inductor', cell=ind_suffix, request=ind_t, ports=port_map, profile=profile,
                          cache_dir=cache_dir).build(ctx)
    flux = ind.notes['flux']
    top.inst(inst_name, ind, 0.0, 0.0)
    E = flux['geometry']['metrics']['body_extent']
    lp = ind.notes['ports']
    l1, l2 = lp['L1'][1], lp['L2'][1]
    xi = snap(l2[0])
    xo = snap(xi + resolved['leg_width'])               # legs: M9, leg_width (default 12 = M9 max), outward of the lead
    lw = xo - xi
    y_lb = snap(l1[1])                                  # bottom of the Flux leads (black-box port)
    ctx.report['inductor'] = {'flux': flux['request'], 'body_extent': E, 'leg_gap': 2 * xi, 'leg_width': lw}
    # ------------------------------------------------------------------ modules
    vss_x = None
    cursor = snap(y_lb - params.get('assembly.top_gap'))
    placed = {}
    stack = template['stack']
    phys_top = phys['cells'][phys['top']]
    subs = {s['name']: s for s in phys_top['subs']}
    top_devs = {d['name']: d for d in phys_top['devices']}
    if template.get('vdc_channel'):
        cursor = snap(cursor - 2.0)
    arr = None
    for item in stack:
        if item == 'CT_MAIN':
            if bitbank.is_bit_bank(phys, phys['top']):
                # per-bit bank (bank_style replicate_mcap / scaled): one cell per bit, equal width
                ctx.report['bank_style'] = chk.get('bank', {}).get('style')
            arr = blocks.SCA('CT_MAIN', leg_gap=2 * xi, leg_w=lw,
                             outer_columns=chk.get('bank', {}).get('outer_columns', False)).build(ctx)
            y = snap(cursor - arr.notes['height'])
            placed['CT_MAIN'] = top.inst('CT_MAIN', arr, 0.0, y)
            cursor = snap(y - gap_b)
        elif item in ('GM', 'GM_N', 'GM_P'):
            c = blocks.GM(item, leg_gap=2 * xi, leg_w=lw, style=template.get('gm_style', 'AB')).build(ctx)
            y = snap(cursor - c.notes['y_top'])
            placed[item] = top.inst(item, c, 0.0, y)
            ctx.report['modules'][item] = {'style': c.notes['style'], 'width_um': round(c.notes['width'], 3),
                                           'height_um': round(c.notes['y_top'] - c.notes['y_bot'], 3)}
            cursor = snap(y + c.notes['y_bot'] - gap_b)
        elif item == 'FIXED_CAPS':
            fixed = [d for d in phys_top['devices'] if d.get('fixed')]
            # a MIM's CTMDMY marker reaches 10 um around its body and carries its flavour (mimflag): it must not
            # cover another flavour's top plate (stray MIM), and the CTMDMY of two flavours must not even touch
            # (merged CTMDMY XOR the flavour marker: CBM.EN.2) -> NW-to-NW >= 2 x 10 + 0.5
            if arr is not None and fixed:
                unit_flag = bank_mimflag(ctx)
                if unit_flag is not None and any(d.get('mimflag') != unit_flag for d in fixed):
                    extra = snap(params.get('assembly.mim_flavour_gap') - (array.Y0 - 2.6) - gap_b)
                    cursor = snap(cursor - extra)
                    ctx.limit('fixed caps (mimflag %s) and array units (mimflag %s) differ: %.2f um CTMDMY clearance added '
                              '(MIM bodies %.1f um apart, CBM.EN.2)' % (sorted({d['mimflag'] for d in fixed}), unit_flag, extra, params.get('assembly.mim_flavour_gap')))
            placed['FIXED_CAPS'] = (cursor, fixed)
            cursor = None   # resolved after the VSS trunk x is known
            break
        else:
            raise ValueError('unknown stack item %s' % item)
    # second pass for items after FIXED_CAPS needs the trunk x: CT_MAIN is always above them
    if arr is None:
        raise ValueError('template stack must contain CT_MAIN')
    ia = placed['CT_MAIN']
    xL = arr.notes.get('x_L') if arr.notes.get('x_L') is not None else arr.insts[0].master.notes['x_L']
    rx = sca.rail_x(xL, 'CT_MAIN')
    vdd_rail, vss_rail = rx['VDD'], rx['VSS']
    vss_x = (vss_rail[0] + vss_rail[1]) / 2.0
    if 'FIXED_CAPS' in placed:
        y0, devs = placed['FIXED_CAPS']
        cursor = blocks.FixedCap(devices=[d['name'] for d in devs], y_top=y0, xi=xi, xo=xo, hrf=hrf, vss_x=vss_x).place(ctx, top)
        cursor = snap(cursor - gap_b + 1.0)
        rest = stack[stack.index('FIXED_CAPS') + 1:]
        for item in rest:
            c = blocks.GM(item, leg_gap=2 * xi, leg_w=lw, style=template.get('gm_style', 'AB')).build(ctx)
            y = snap(cursor - c.notes['y_top'])
            placed[item] = top.inst(item, c, 0.0, y)
            ctx.report['modules'][item] = {'style': c.notes['style'], 'width_um': round(c.notes['width'], 3),
                                           'height_um': round(c.notes['y_top'] - c.notes['y_bot'], 3)}
            cursor = snap(y + c.notes['y_bot'] - gap_b)
    # lowest RF strap: bottom of the last pair's drain band
    gms = [k for k in placed if k.startswith('GM')]
    leg_bot = min(placed[k].y + placed[k].master.notes['y_dp_bot'] for k in gms) if gms else cursor
    for x1, x2 in ((-xo, -xi), (xi, xo)):
        top.rect('M9', (x1, leg_bot, x2, l1[3]))
    # ------------------------------------------------------------------ current sources (top-level devices)
    bottom = cursor
    src_rows = {}
    for name, where in (template.get('sources') or {}).items():
        d = top_devs[name]
        width = passive.row_width(d)
        if where == 'below':
            y0 = snap(bottom - passive.row_below_height(d) - params.get('assembly.row_below_gap'))
            r = blocks.SourceRow(name, x0=snap(-width / 2.0), y0=y0).place(ctx, top)
            bottom = snap(r['box'][1] - gap_b)
        else:   # right of the right leg, aligned with a module's bus
            ref = placed[where]
            yb = ref.y + ref.master.notes['y_bus']
            y0 = snap(yb + 2.77 + params.get('src_row.bus_gap', d['name']) + params.get('src_row.bus_width', d['name']) / 2.0)
            r = blocks.SourceRow(name, x0=snap(xo + params.get('assembly.side_row_offset')), y0=y0).place(ctx, top)
        src_rows[name] = r
    # ------------------------------------------------------------------ decap (right side)
    dec_inst = None
    if ctx.cellname('DECAP') in phys['cells']:
        dc = blocks.Decap('DECAP').build(ctx)
        x_dec = snap(xo + params.get('assembly.decap_to_leg') - dc.notes['x_left'])
        if arr.notes.get('x_right') is not None:
            # per-bit bank with MIM columns outside the right leg: the DECAP stays clear of them (CTMDMY of another
            # flavour: 20.5 um between the NW bodies, else the decap_to_leg spacing from the column)
            dflag = int(ctx.phys_cell('DECAP')['devices'][0]['mimflag'])
            gap_x = params.get('assembly.mim_flavour_gap') if dflag != bank_mimflag(ctx) else params.get('assembly.decap_to_leg')
            x_dec = max(x_dec, snap(ia.x + arr.notes['x_right'] + gap_x - dc.notes['x_left']))
        # below a right-side source row: its S bus carries M6..M8 (VDD), the DECAP straps (M8) reach 4 um above
        # the column top -> keep 1.5 um (M8 wide spacing) under the row
        y_dec = snap(min([r['box'][1] - 5.5 for r in src_rows.values() if r['box'][0] > 0] + [y_lb]) - 3.0)
        dec_inst = top.inst('DECAP', dc, x_dec, y_dec)
        bottom = min(bottom, snap(y_dec - dc.notes['height'] - gap_b))
    # ------------------------------------------------------------------ extents and shield ring
    boxes = [i.bbox() for i in top.insts if i.name != inst_name] + [(-E, -E, E, E)]
    for r in src_rows.values():
        boxes.append(r['box'])
    content = union(boxes)
    rw = params.get('assembly.ring_width')
    rm = params.get('assembly.ring_margin')
    x_left = min(content[0], arr.notes['x_left'] + ia.x - 6.0) - rm
    ring = (snap(x_left - rw), snap(min(content[1], bottom) - rm - rw), snap(content[2] + rm + params.get('assembly.ring_right_extra') + rw), snap(E + rm + rw))
    sh = blocks.Shield('SHIELD', kind='tank', flux=flux, ring_box=ring, ring_w=rw, y_clip=-E,
                       taps=[snap(ring[0] + params.get('assembly.shield_tap_offset')), 0.0, snap(ring[2] - params.get('assembly.shield_tap_offset'))]).build(ctx)
    top.inst('SHIELD', sh, 0.0, 0.0)
    ring_bot = (ring[1], ring[1] + rw)
    ring_top = (ring[3] - rw, ring[3])
    # ------------------------------------------------------------------ VSS
    y_arr_bot = ia.y
    top.rect('M7', (vss_rail[0], ring_bot[0] + 1.0, vss_rail[1], y_arr_bot + 0.3))
    hl = params.get('assembly.vss_landing_width') / 2.0
    top.rect('M7', (vss_x - hl, ring_bot[0] + 0.5, vss_x + hl, ring_bot[1] - 0.5))
    top.stack('M7', 'AP', (vss_x - hl, ring_bot[0] + 0.5, vss_x + hl, ring_bot[1] - 0.5))
    for k in gms:
        i = placed[k]
        n = i.master.notes
        yb = i.y + n['y_bus']
        lay = 'M6'
        net = n['bulk']
        if net == 'VSS':
            top.rect('M6', (vss_x - 0.3, yb - 1.0, i.x - n['width'] / 2.0 + 0.5, yb + 1.0))
            top.via('VIA6', (vss_rail[0], yb - 0.9, vss_rail[1], yb + 0.9))
    for name, r in src_rows.items():
        d = top_devs[name]
        sb = r['ports']['S'][1]
        if d['nodes']['s'] == 'VSS':
            top.rect('M6', (vss_x - 0.3, sb[1], sb[2], sb[3]))
            top.via('VIA6', (vss_rail[0], sb[1] + 0.1, vss_rail[1], sb[3] - 0.1))
    # high-current VSS paths (pair sources on VSS, VSS source rows): short wide M6..M8 tie from the bus
    # straight down onto the AP ring (rc-annot lessons: was M6 strap -> 0.2 um M7 rail, ~25 ohm)
    taps = [snap(ring[0] + params.get('assembly.shield_tap_offset')), 0.0, snap(ring[2] - params.get('assembly.shield_tap_offset'))]
    ties = []
    for k in gms:
        i = placed[k]
        n = i.master.notes
        if n['src'] == 'VSS':
            xa, xb = i.x - n['width'] / 2.0, i.x + n['width'] / 2.0
            yb = i.y + n['y_bus']
            under = [r for r in src_rows.values() if r['box'][3] < yb and r['box'][0] < xb and r['box'][2] > xa]
            if not under:
                ties.append((xa, xb, yb - 0.5))
    for name, r in src_rows.items():
        sb = r['ports']['S'][1]
        if top_devs[name]['nodes']['s'] == 'VSS' and not any(q['box'][3] < sb[1] and q['box'][0] < sb[2] and q['box'][2] > sb[0]
                                                             for q in src_rows.values() if q is not r):
            ties.append((sb[0], sb[2], (sb[1] + sb[3]) / 2.0))
    for xa0, xb0, ytop in ties:
        hit = [t for t in taps if xa0 < t + 5.5 and xb0 > t - 5.5]
        tw, tg = params.get('assembly.vss_tie_max_width'), params.get('assembly.vss_tie_gap')
        ncol = int(math.ceil((xb0 - xa0 + tg) / tw))         # Mx.W.3 / M8.W.2: 12 um maximum width
        wc = (xb0 - xa0 - (ncol - 1) * tg) / ncol
        for k in range(ncol):
            xa, xb = snap(xa0 + k * (wc + tg)), snap(xa0 + k * (wc + tg) + wc)
            # plates reach 1 um into the tap stack (merge, Mx.S.4), vias only above the ring (no second array there)
            for lay in ('M6', 'M7'):
                top.rect(lay, (xa, ring_bot[1] - 1.0, xb, snap(ytop)))
            plate_stack(top, 'M6', 'M8', (xa, snap(ring_bot[1] + 0.3), xb, snap(ytop)))
            top.rect('M8', (xa, ring_bot[0] + 0.5, xb, ring_bot[1] + 0.5))
            if not (hit and rw >= 9):
                if xb - xa >= 6.0:
                    top.stack('M8', 'AP', (xa, ring_bot[0] + 0.5, xb, ring_bot[1] - 0.5))
                else:
                    ctx.limit('VSS tie %.1f..%.1f too narrow for an RV landing: joined on M8 only' % (xa, xb))
        if hit and rw >= 9:
            t = hit[0]          # land on the SHIELD tap stack (M1..AP) instead of a second, misaligned array
            top.rect('M8', (min(xa0, t - 4.5), ring_bot[0] + rw / 2 - 4.5, max(xb0, t + 4.5), ring_bot[0] + rw / 2 + 4.5))
    ctx.report['vss_ties'] = [[round(v, 2) for v in t] for t in ties]
    if dec_inst is not None:
        vb = dec_inst.box(dec_inst.master.ports['VSS'][1])
        top.rect('M8', (vb[0], ring_bot[0] + 0.5, vb[2], vb[3]))
        sb_ = (vb[0] - 3.0, ring_bot[0] + 0.5, vb[0] + 6.0, ring_bot[1] - 0.5)
        tx = snap(ring[2] - params.get('assembly.shield_tap_offset'))                      # SHIELD substrate tap stack (M1..AP) on the same ring side
        tb = (tx - 4.5, ring_bot[0] + rw / 2 - 4.5, tx + 4.5, ring_bot[0] + rw / 2 + 4.5)
        if rw >= 9 and sb_[0] < tb[2] + 1.0 and sb_[2] > tb[0] - 1.0:
            # overlapping via arrays of two stacks misalign (VIA8.S.1/S.2): reuse the tap's box exactly
            top.rect('M8', (min(vb[0], tb[0]), tb[1], max(vb[2], tb[2]), tb[3]))
            sb_ = tb
        top.stack('M8', 'AP', sb_)
    # ------------------------------------------------------------------ VDD / centre tap
    ct_net = next(s['nodes']['CT'] for s in phys_top['subs'] if s['name'] == inst_name)
    cb = lp['CTAP'][1]
    y_bar = snap(ring_top[1] + params.get('assembly.vdd_bar_gap'))
    x_tl = snap(ring[0] + rw + params.get('assembly.trunk_inset'))
    x_tr = snap(ring[2] - rw - params.get('assembly.trunk_inset') - 1.0)
    hb = params.get('assembly.vdd_bar_width') / 2.0
    if ct_net == 'VDD':
        top.rect('M7', (cb[0], cb[1], cb[2], y_bar + hb))
    else:
        top.rect('M7', cb)       # floating centre tap (e.g. MID): stub over the black-box port
    top.rect('M7', (x_tl - 1.0, y_bar - hb, x_tr + 1.0, y_bar + hb))
    top.pin('VDD', 'M7', (-4.0, y_bar - hb, 4.0, y_bar + hb))
    vdd_src = [n_ for n_ in src_rows if top_devs[n_]['nodes']['s'] == 'VDD']
    tw_ = params.get('assembly.vdd_trunk_width') - 1.0          # trunk from x_tr - tw_ to x_tr + 1
    if vdd_src:     # supply current runs along the bar: M7 + M8 (0.02 ohm/sq); vias left of the right trunk
        top.rect('M8', (x_tl - 1.0, y_bar - hb, x_tr + 1.0, y_bar + hb))   # (whose own VIA7 array must not overlap)
        plate_stack(top, 'M7', 'M8', (x_tl - 1.0, y_bar - hb, x_tr - tw_ - 0.5, y_bar + hb))
    # left trunk down to the CT_MAIN VDD rail top
    y_arr_top = ia.y + arr.notes['height']
    # jog above the bank (beside the VSS rail it violated M7.S.2), VDD rail extended up to it
    top.rect('M7', (x_tl - 1.0, y_arr_top + 0.2, x_tl + 1.0, y_bar))
    top.rect('M7', (x_tl - 1.0, y_arr_top + 0.2, vdd_rail[1], y_arr_top + 0.6))
    top.rect('M7', (vdd_rail[0], y_arr_top - 0.3, vdd_rail[1], y_arr_top + 0.6))
    # right trunk to decap / PMOS head source (VDD trunk: x_tr + 1 - vdd_trunk_width .. x_tr + 1)
    need_right = dec_inst is not None or any(top_devs[n]['nodes']['s'] == 'VDD' for n in src_rows)
    if need_right:
        ylow = y_bar
        if dec_inst is not None:
            vb = dec_inst.box(dec_inst.master.ports['VDD'][1])
            top.rect('M7', (x_tr - 1.0, vb[1] + 0.5, x_tr + 1.0, y_bar))
            top.rect('M7', (vb[0], vb[1] + 0.5, x_tr + 1.0, vb[3] - 0.5))
            top.stack('M7', 'M8', (vb[0], vb[1] + 0.5, vb[2], vb[3] - 0.5))
            ylow = vb[1]
        for name, r in src_rows.items():
            if top_devs[name]['nodes']['s'] == 'VDD':
                # PMOS head source: 10 um M7 + M8 trunk, S bus and its strap stacked M6..M8 (rc-annot lessons:
                # a 2 um M7 trunk is ~14 ohm over 250 um)
                sb = r['ports']['S'][1]
                y_lo_t = min(sb[1], ylow)
                for lay in ('M7', 'M8'):
                    top.rect(lay, (x_tr - tw_, y_lo_t, x_tr + 1.0, y_bar + hb))
                    top.rect(lay, (sb[0], sb[1], x_tr + 1.0, sb[3]))
                # via arrays in disjoint boxes (overlapping arrays misalign: VIA7.S/W)
                plate_stack(top, 'M7', 'M8', (x_tr - tw_, sb[3] + 0.5, x_tr + 1.0, y_bar - hb - 0.5))
                plate_stack(top, 'M6', 'M8', (sb[0], sb[1], x_tr - tw_ - 0.5, sb[3]))
                top.stack('M6', 'M7', (x_tr - tw_, sb[1], x_tr + 1.0, sb[3]))
                # M9 on the trunk and on the bar from the pin to the trunk (0.006 ohm/sq; VDD -> MBP.S was 1.07 ohm,
                # half in the M8 bar and trunk)
                top.rect('M9', (x_tr - tw_, y_lo_t, x_tr + 1.0, y_bar + hb))
                top.via('VIA8', (x_tr - tw_, y_lo_t, x_tr + 1.0, y_bar + hb))
                top.rect('M9', (-4.0, y_bar - hb, x_tr - tw_, y_bar + hb))
                top.via('VIA8', (-4.0, y_bar - hb, x_tr - tw_ - 0.5, y_bar + hb))
    # ------------------------------------------------------------------ module-to-module nets
    for k in gms:
        n = placed[k].master.notes
        if n['src'] not in ('VSS', 'VDD'):
            sp = n['src']
            yb = placed[k].y + n['y_bus']
            for name, r in src_rows.items():
                if top_devs[name]['nodes']['d'] == sp:
                    db = r['ports']['D'][1]
                    if db[0] > 0 and db[1] <= yb + 1.0 and db[3] >= yb - 1.0:       # side row on the bus height
                        top.rect('M5', (placed[k].x + n['width'] / 2.0 - 1.0, yb - 2.0, db[0] + 1.0, yb + 2.0))   # 4 um: tail current
                        # head current (rc-annot lessons; SP was 5.6 ohm): M5 sheet from the pair's source plate / bus to
                        # the row's left edge (stripes <= 10 um: Mx.W.3), and the row's D bus doubled in height on M5
                        # over its S bus (M6) -- M6 above the D bus is the row's VDD sheet
                        xr_ = r['box'][0] - 1.6                 # 1.5 to the row's S plates (Mx.S.4)
                        x0_ = placed[k].x + n['width'] / 2.0 - 1.0
                        ytop_ = placed[k].y + n['splate'][3] if n.get('splate') else yb + 2.0
                        if xr_ - x0_ > 6.0:
                            for ya_, yb_ in gm.columns(yb - 2.0, ytop_, maxw=params.get('assembly.head_sheet_stripe'), gap=1.5):
                                top.rect('M5', (x0_, ya_, xr_, yb_))
                            # rungs at both ends join the stripes (the lower one alone carried the current)
                            for xa_ in (x0_ + 1.5, xr_ - 2.0):
                                top.rect('M5', (xa_, yb - 2.0, xa_ + 2.0, ytop_))
                        _d_bus_under(top, r)
                    else:                                                       # row below: two M5 straps outside both
                        xe = max(n['width'] / 2.0, -db[0], db[2]) + 1.5        # (clear of the row's bulk/source stacks)
                        top.rect('M5', (-xe - 2.5, yb - 1.0, xe + 2.5, yb + 1.0))
                        top.rect('M5', (-xe - 2.5, db[1], xe + 2.5, db[3]))
                        ts = params.get('assembly.tail_strap_width') - 0.5
                        for x in (-xe, xe):     # 6 um wide (tail current; was 3 um: S 1.36 ohm)
                            top.rect('M5', (x - 0.5 if x > 0 else x - ts, db[1], x + ts if x > 0 else x + 0.5, yb + 1.0))
                        top.rect('M5', (-xe - ts, db[1], xe + ts, db[3]))
                        _d_bus_under(top, r)
        if n['bulk'] == 'VDD':
            yb = placed[k].y + n['y_bus']
            for name, r in src_rows.items():
                d = top_devs[name]
                if d['nodes']['s'] == 'VDD' and r['ports']['S'][1][0] > 0:
                    sb = r['ports']['S'][1]
                    top.rect('M6', (placed[k].x + n['width'] / 2.0 - 1.0, yb - 1.0, sb[0] + 1.0, yb + 1.0))
                    # down to the S bus, merged with the row's first bulk riser (0.08 notch: M6.S.*)
                    top.rect('M6', (sb[0], min(sb[1], yb - 1.0), sb[0] + 1.1, max(sb[3], yb + 1.0)))
    # ------------------------------------------------------------------ pins
    pins = template.get('pins', {})
    x_pin = snap(ring[0] - 2.0)
    y_pin = snap(ia.y - 2.0)
    bits = sorted(arr.notes['xbus'], key=lambda b: int(b[1:]))
    k = 0
    for net, port in sorted(((n_, p) for p, n_ in next(s['nodes'] for s in phys_top['subs'] if s['name'] == 'CT_MAIN').items()
                             if p.startswith('B')), key=lambda t: -int(t[1][1:])):
        xb = ia.x + arr.notes['xbus'][port]
        y = snap(y_pin - params.get('assembly.pin_pitch') * k)
        top.rect('M4', (xb - 0.15, y - 0.15, xb + 0.15, ia.y + 0.3))
        top.rect('M3', (x_pin, y - 0.15, xb + 0.15, y + 0.15))
        top.via('VIA3', (xb - 0.15, y - 0.15, xb + 0.15, y + 0.15))
        top.pin(net, 'M3', (x_pin, y - 0.15, x_pin + 1.0, y + 0.15))
        k += 1
    y_vdc = snap(y_pin - params.get('assembly.pin_pitch') * (k + 1))
    vdc_users = [n for n in src_rows if top_devs[n]['nodes']['g'] == 'VDC']
    if 'VDC' in phys['ports']:
        if vdc_users:
            r = src_rows[vdc_users[0]]
            gb = r['ports']['G'][1]
            if gb[0] > 0:                       # side row near the top: VDC channel under the PGS cut
                yv = snap(y_lb - params.get('assembly.top_gap') - 1.0)
                top.rect('M4', (gb[0], min(yv - 0.2, gb[1]), gb[0] + 0.4, max(yv + 0.2, gb[3])))
                top.rect('M4', (x_pin, yv - 0.2, gb[0] + 0.4, yv + 0.2))
                top.pin('VDC', 'M4', (x_pin, yv - 0.2, x_pin + 1.0, yv + 0.2))
            else:
                yv = (gb[1] + gb[3]) / 2.0
                top.rect('M4', (x_pin, yv - 0.2, gb[0] + 0.4, yv + 0.2))
                top.pin('VDC', 'M4', (x_pin, yv - 0.2, x_pin + 1.0, yv + 0.2))
        else:                                   # unused port: isolated pin (LVS CHECK PORT NAMES)
            top.pin('VDC', 'M4', (x_pin, y_vdc - 0.2, x_pin + 1.0, y_vdc + 0.2))
            ctx.limit('VDC is an unused graph port: drawn as an isolated pin')
    top.pin('OUTP', 'M9', (-xo, leg_bot, -xi, leg_bot + 2.0))
    top.pin('OUTN', 'M9', (xi, leg_bot, xo, leg_bot + 2.0))
    top.pin('VSS', 'AP', (-10.0, ring_bot[0], 10.0, ring_bot[1]))
    bb = top.bbox()
    ctx.report['top'] = {'bbox': [round(v, 3) for v in bb], 'width_um': round(bb[2] - bb[0], 2), 'height_um': round(bb[3] - bb[1], 2),
                         'leg_length_um': round(l1[3] - leg_bot, 2), 'leg_gap_um': round(2 * xi, 2), 'ring': ring,
                         'array_top_y': round(y_arr_top, 3)}
    return ctx, top
