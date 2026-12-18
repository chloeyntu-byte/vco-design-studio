"""Top-level assembly for structures with a 2f return network: Hegazi (tail / top / voltage) and
Murphy NMOS. Selected by ``"floorplan": "aux"`` in the layout template; class_b keeps floorplan.py.

Same frame as floorplan.py (origin = tank inductor centre, legs straight down, CT_MAIN /
FIXED_CAPS / GM between the legs, control strip left, DECAP right, one AP ground ring = VSS,
VDD bar above the ring). Added here:

* ``AUX_LEGS`` (Murphy): the single-ended bank CT_AUX (aux_bank.py) hung on the legs below the pair, CT_CMP on
  the left leg (R0), CT_CMN mirrored (MY) on the right leg; the legs run down through both.
* ``tail`` section (Hegazi): IND_TAIL beside the lower end of a leg (left by default, `sides`
  ["L"], ["R"] or ["L", "R"] -- one IND_TAIL instance per side, mirrored), leads pointing in
  towards the axis below the leg ends: P (upper lead) = S runs straight to the pair's source
  bus, N (lower lead) drops to the ground ring (N = VSS) or to the BIAS cell under the coil
  (N = BIAS, Hegazi tail). CT_AUX (P = S) hangs below the S lead in the leg column, its control
  strip under CT_MAIN's (rails aligned). The coil has its own PGS cell, strapped to the shared ring.
* ``BIAS`` (Hegazi top: OUT = TOP = tank centre tap): MB + 10 pF CB above the tank coil, fed from the
  centre tap; MB source to the VDD bar.
* Bit pins tap the M4 buses inside the top row of CT_MAIN (main_B) / below the lowest left block
  (aux_B), so the pin lines stay away from the tail coil.
"""
import copy

from . import array, aux_bank, blocks, checks, gm, inductor, params, passive, pcells, sca, tail
from .ctx import Ctx, dev
from .geom import union
from .pcells import snap


def _sub(phys_top, cellname):
    return [s for s in phys_top['subs'] if s['cell'] == cellname]


def _pair_report(c):
    return {'style': c.notes['style'], 'width_um': round(c.notes['width'], 3),
            'height_um': round(c.notes['y_top'] - c.notes['y_bot'], 3)}


def _overlap(a, b, d=0.0):
    return not (a[2] + d <= b[0] or b[2] + d <= a[0] or a[3] + d <= b[1] or b[3] + d <= a[1])


V1_TAIL = {'direction': 'in', 'inductor': {'model': 'octagonal_inductor', 'inner_diameter': 'auto', 'width': 6.0, 'turns': 1,
                                           'spacing': 3.0, 'terminal_gap': 10.0, 'leg_length': 5.0, 'pgs_width': 1.0,
                                           'pgs_spacing': 3.0, 'ports': {'L1': 'P', 'L2': 'N'}}}


def v1_template(template):
    """The v1 builder keeps the round-1 tail coil (1 turn beside the left leg, leads in): a round-2 template (tail leads
    up, multi-turn coil below CT_AUX, engine v2 only) is drawn with the round-1 tail section (engine=v1 comparison runs)."""
    tt = template.get('tail') or {}
    if tt.get('direction', 'in') != 'up':
        return template
    t = copy.deepcopy(template)
    t['tail'] = dict(tt, direction=V1_TAIL['direction'], inductor=dict(V1_TAIL['inductor'], ports=(tt.get('inductor') or {}).get('ports', {'L1': 'P', 'L2': 'N'})))
    return t


@params.from_template(2)
def build(phys, rules, template, profile, cache_dir, log=None):
    template = v1_template(template)
    ctx = Ctx(phys, rules, template)
    top = ctx.new(phys['top'])
    hrf = rules['spacing']['rf_min_width']
    gap_b = params.get('assembly.block_gap')
    phys_top = phys['cells'][phys['top']]
    # ------------------------------------------------------------------ plan checks (refuse before drawing)
    resolved, chk = checks.plan_aux(phys, rules, template)
    ctx.report['checks'] = chk
    for wtxt in chk['warnings']:
        ctx.limit(wtxt)
    # ------------------------------------------------------------------ tank inductor
    ind_t = copy.deepcopy(template['inductor'])
    ind_t['terminal_gap'] = resolved['terminal_gap']
    ind_suffix = ind_t.pop('cell', 'IND_TANK')
    inst_name = ind_t.pop('instance', 'L_TANK')
    port_map = (ind_t.get('ports') or inductor.DEFAULT['ports'])
    ind = blocks.Magnetic(inst_name, kind='inductor', cell=ind_suffix, request=ind_t, ports=port_map, profile=profile,
                          cache_dir=cache_dir).build(ctx)
    flux = ind.notes['flux']
    top.inst(inst_name, ind, 0.0, 0.0)
    E = flux['geometry']['metrics']['body_extent']
    lp = ind.notes['ports']
    l1, l2 = lp['L1'][1], lp['L2'][1]
    xi, xo = snap(l2[0]), snap(l2[2])
    lw = xo - xi
    y_lb = snap(l1[1])
    ctx.report['inductor'] = {'flux': flux['request'], 'body_extent': E, 'leg_gap': 2 * xi, 'leg_width': lw}
    # ------------------------------------------------------------------ stack between the legs
    main_sub = _sub(phys_top, ctx.cellname('CT_MAIN'))[0]
    # one control-strip rail column for CT_MAIN and CT_AUX (the aux rails continue the main ones): the banks' own strip
    # edges from their footprints (no geometry), the leftmost one shared
    strip_x = None
    if _sub(phys_top, ctx.cellname('CT_AUX')):
        xs = [blocks.SCA(b, leg_gap=2 * xi, leg_w=lw).estimate(phys).dims['x_L_own'] for b in ('CT_MAIN', 'CT_AUX')]
        if abs(xs[0] - xs[1]) > 1e-6:
            strip_x = min(xs)
            ctx.report['strip_x'] = strip_x
    arr = blocks.SCA('CT_MAIN', leg_gap=2 * xi, leg_w=lw, strip_x=strip_x).build(ctx)
    inv = ctx.cells.get(ctx.cellname('INV'))
    xL = arr.notes['x_L']
    rx = sca.rail_x(xL, 'CT_MAIN')
    vdd_rail, vss_rail = rx['VDD'], rx['VSS']
    vss_x = (vss_rail[0] + vss_rail[1]) / 2.0
    aux_subs = _sub(phys_top, ctx.cellname('CT_AUX'))
    aux_cell = None
    cursor = snap(y_lb - params.get('assembly.top_gap'))
    placed = {}
    for item in template['stack']:
        if item == 'CT_MAIN':
            y = snap(cursor - arr.notes['height'])
            placed['CT_MAIN'] = top.inst(main_sub['name'], arr, 0.0, y)
            cursor = snap(y - gap_b)
        elif item == 'FIXED_CAPS':
            fixed = [d for d in phys_top['devices'] if d.get('fixed')]
            if fixed:
                from .floorplan import bank_mimflag
                unit_flag = bank_mimflag(ctx)
                if unit_flag is not None and any(d.get('mimflag') != unit_flag for d in fixed):
                    # MIM bodies of two flavours 20.5 um apart (CTMDMY 10 um each must not touch: CBM.EN.2; 10.5 left
                    # 17 CBM.EN.2), as floorplan.py
                    extra = snap(params.get('assembly.mim_flavour_gap') - (array.Y0 - 2.6) - gap_b)
                    cursor = snap(cursor - extra)
                    ctx.limit('fixed caps (mimflag %s) and array units (mimflag %s) differ: %.2f um CTMDMY clearance added '
                              '(MIM bodies %.1f um apart, CBM.EN.2)' % (sorted({d['mimflag'] for d in fixed}), unit_flag, extra, params.get('assembly.mim_flavour_gap')))
                cursor = blocks.FixedCap(devices=[d['name'] for d in fixed], y_top=cursor, xi=xi, xo=xo, hrf=hrf, vss_x=vss_x).place(ctx, top)
                cursor = snap(cursor - gap_b + 1.0)
        elif item in ('GM', 'GM_N'):
            c = blocks.GM(item, leg_gap=2 * xi, leg_w=lw, style=template.get('gm_style', 'AB')).build(ctx)
            y = snap(cursor - c.notes['y_top'])
            placed['GM'] = top.inst(_sub(phys_top, c.name)[0]['name'], c, 0.0, y)
            ctx.report['modules'][item] = _pair_report(c)
            cursor = snap(y + c.notes['y_bot'] - gap_b)
        elif item == 'AUX_LEGS':
            # Murphy: CT_CMP on the left leg (R0), CT_CMN on the right leg (MY), below the pair
            if len(aux_subs) != 2:
                raise ValueError('AUX_LEGS expects two CT_AUX instances (P = OUTP / OUTN)')
            aux_cell = blocks.SCA('CT_AUX', leg_gap=2 * xi, leg_w=lw, strip_x=ctx.report.get('strip_x')).build(ctx)
            y = snap(cursor - aux_cell.notes['height'] - 1.0)
            by_p = {s['nodes']['P']: s for s in aux_subs}
            placed['AUX_L'] = top.inst(by_p['OUTP']['name'], aux_cell, 0.0, y, 'R0')
            placed['AUX_R'] = top.inst(by_p['OUTN']['name'], aux_cell, 0.0, y, 'MY')
            cursor = snap(y - gap_b)
        else:
            raise ValueError('unknown stack item %s' % item)
    ia = placed['CT_MAIN']
    g = placed['GM']
    gn = g.master.notes
    leg_bot = g.y + gn['y_dp_bot']
    if 'AUX_L' in placed:
        leg_bot = placed['AUX_L'].y
    for x1, x2 in ((-xo, -xi), (xi, xo)):
        top.rect('M9', (x1, leg_bot, x2, l1[3]))
    bottom = cursor
    # ------------------------------------------------------------------ tail inductor(s) + CT_AUX on S
    tails = []
    tail_t = template.get('tail')
    tail_subs = _sub(phys_top, ctx.cellname('IND_TAIL'))
    if tail_subs:
        if not tail_t:
            raise ValueError('the graph has IND_TAIL but the template has no tail section')
        tails = _place_tails(ctx, top, phys, template, tail_t, tail_subs, profile, cache_dir, g, xi, xo, xL, arr, ia,
                             inv, aux_subs, vdd_rail, vss_rail)
        for t in tails:
            bottom = min(bottom, t['bottom'])
        checks.placement_aux(ctx, top, tails, [('L', (-xo, leg_bot, -xi, l1[3])), ('R', (xi, leg_bot, xo, l1[3]))], chk)
    # ------------------------------------------------------------------ BIAS at the top (OUT = tank CT)
    bias_top = None
    ct_net = next(s['nodes']['CT'] for s in phys_top['subs'] if s['name'] == inst_name)
    bias_subs = _sub(phys_top, ctx.cellname('BIAS'))
    if bias_subs and bias_subs[0]['nodes']['OUT'] == ct_net:
        bc = blocks.Bias('BIAS').build(ctx)
        cb = lp['CTAP'][1]
        cbx = bc.notes['cb_box']
        x0 = snap(-(cbx[0] + cbx[2]) / 2.0)
        y0 = snap(max(E, cb[3]) + params.get('bias.coil_gap'))
        bias_top = top.inst(bias_subs[0]['name'], bc, x0, y0, 'R0')
        ctx.report['modules']['BIAS'] = {'where': 'above the tank coil (OUT = %s = tank CT)' % ct_net,
                                         'cb_um': [round(v, 2) for v in cbx], 'height_um': round(bc.notes['height'], 2)}
    # ------------------------------------------------------------------ decap (right), shifted clear of other blocks
    dec_inst = None
    if ctx.cellname('DECAP') in phys['cells']:
        dc = blocks.Decap('DECAP').build(ctx)
        y_dec = snap(y_lb - 3.0)
        x_dec = snap(xo + params.get('assembly.decap_to_leg') - dc.notes['x_left'])
        others = [i.bbox() for i in top.insts if i.name != inst_name] + [t['box'] for t in tails]
        for _ in range(200):
            box = (x_dec + dc.notes['x_left'] - 10.5, y_dec - dc.notes['height'] - 10.5, x_dec + dc.notes['x_right'] + 10.5, y_dec + 4.0)
            hit = [o for o in others if _overlap(box, o)]
            if not hit:
                break
            x_dec = snap(max(o[2] for o in hit) + 10.5 - dc.notes['x_left'] + 0.5)
        dec_inst = top.inst('DECAP', dc, x_dec, y_dec)
        bottom = min(bottom, snap(y_dec - dc.notes['height'] - gap_b))
    # ------------------------------------------------------------------ extents and shield ring
    boxes = [i.bbox() for i in top.insts if i.name != inst_name] + [(-E, -E, E, E)] + [t['box'] for t in tails]
    content = union(boxes)
    rw = params.get('assembly.ring_width')
    rm = params.get('assembly.ring_margin')
    x_left = min(content[0], arr.notes['x_left'] + ia.x - 6.0) - rm
    ring = (snap(x_left - rw), snap(min(content[1], bottom) - rm - rw), snap(content[2] + rm + params.get('assembly.ring_right_extra') + rw),
            snap(max(E, content[3]) + rm + rw))
    ring_bot = (ring[1], ring[1] + rw)
    ring_top = (ring[3] - rw, ring[3])
    # The array's stitched M8 return bus feeds the bottom ring at each bank.
    lands = []
    for i in top.insts:
        if i.master.name == ctx.cellname('CT_AUX'):
            nb = i.box(sca.return_terminal(i.master.notes['xn']).rect)
            sx = (nb[0], nb[2])
            top.rect('M8', (sx[0], ring_bot[0] + 0.5, sx[1], nb[3]))
            lands.append(sx)
    # pair source bus on VSS (Murphy NMOS: the aux arrays hang below the pair): two wide M8 columns from the bus straight
    # down over the aux switches (N rails = VSS, no other M8 there) to the bottom ring side, M6..M8 over the bus and
    # an M8..AP stack per column (rc-annot lessons: was M6 strap -> 0.2 um M7 rail over ~350 um, 107 ohm)
    vss_cols = _vss_columns(ctx, top, g, aux_cell, xi) if gn['src'] == 'VSS' else []
    if vss_cols:
        yb_top = g.y + gn['y_bus'] + 1.0
        hw = gn['width'] / 2.0
        for xa, xb in vss_cols:
            top.rect('M8', (xa, ring_bot[0] + 0.5, xb, yb_top))
            pa, pb = max(xa, g.x - hw), min(xb, g.x + hw)
            if pb - pa >= 1.0:
                gm.plate_stack(top, 'M6', 'M8', (pa, g.y + gn['y_bus'] - 1.0, pb, yb_top))
            # RV landing per column, M9 pads 2.0 apart (M9.S.1; the M8 columns are 1.5 apart)
            xa9, xb9 = (xa, xb - 0.25) if xb < 0 else (xa + 0.25, xb)
            top.stack('M8', 'AP', (xa9, ring_bot[0] + 0.5, xb9, ring_bot[1] - 0.5))
        ctx.report['vss_columns'] = [[round(a, 3), round(b, 3)] for a, b in vss_cols]
        lands = [sx for sx in lands if not any(xa - 1e-6 <= sx[0] and sx[1] <= xb + 1e-6 for xa, xb in vss_cols)]
    if lands:
        lands.sort()
        groups = [[lands[0]]]
        for sx in lands[1:]:
            if sx[0] - groups[-1][-1][1] < 6.0:
                groups[-1].append(sx)
            else:
                groups.append([sx])
        for g_ in groups:
            cx = (g_[0][0] + g_[-1][1]) / 2.0
            x0, x1 = min(g_[0][0], cx - 3.0), max(g_[-1][1], cx + 3.0)
            top.rect('M8', (x0, ring_bot[0] + 0.5, x1, ring_bot[1] - 0.5))
            top.stack('M8', 'AP', (x0, ring_bot[0] + 0.5, x1, ring_bot[1] - 0.5))
            ctx.report.setdefault('aux_n_landing_x', []).append(round(cx, 3))
    # x of the stacks that land on the bottom ring side: the shield's substrate-tap stacks keep clear of them
    stacks_bot = [t['n_ring_x'] for t in tails if t.get('n_ring_x') is not None] + [vss_x] + ctx.report.get('aux_n_landing_x', [])
    stacks_bot += [(a + b) / 2.0 for a, b in vss_cols]
    if dec_inst is not None:
        stacks_bot.append(dec_inst.box(dec_inst.master.ports['VSS'][1])[0] + 1.5)
    for i in top.insts:
        if i.orient == 'MY' and i.master.name == ctx.cellname('CT_AUX'):
            v_ = i.box((i.master.notes['xv']['VSS'][0], 0.0, i.master.notes['xv']['VSS'][1], 0.3))
            stacks_bot.append((v_[0] + v_[2]) / 2.0)
    taps = []
    for x in (snap(ring[0] + params.get('assembly.shield_tap_offset')), 0.0, snap(ring[2] - params.get('assembly.shield_tap_offset'))):
        for dx in (0.0, -20.0, 20.0, -40.0, 40.0):
            # clear of the ring landings and of the taps already placed (two 7.8 um tap stacks 2 um apart overlap
            # misaligned: VIAx.W / S; murphy/nmos replicate_mcap, leg gap grown to 53)
            if all(abs(x + dx - s_) > 16.0 for s_ in stacks_bot + taps) and ring[0] + 15 < x + dx < ring[2] - 15:
                taps.append(snap(x + dx))
                break
    sh = blocks.Shield('SHIELD', kind='tank', flux=flux, ring_box=ring, ring_w=rw, y_clip=-E, taps=taps).build(ctx)
    top.inst('SHIELD', sh, 0.0, 0.0)
    for t in tails:
        _finish_tail(ctx, top, t, ring, rw, ring_bot)
    # ------------------------------------------------------------------ VSS
    y_arr_bot = ia.y
    top.rect('M7', (vss_rail[0], ring_bot[0] + 1.0, vss_rail[1], y_arr_bot + 0.3))
    top.stack('M7', 'AP', (vss_x - 4.5, ring_bot[0] + 0.5, vss_x + 4.5, ring_bot[1] - 0.5))
    n = gn
    yb = g.y + n['y_bus']
    if n['bulk'] == 'VSS':
        top.rect('M6', (vss_x - 0.3, yb - 1.0, g.x - n['width'] / 2.0 + 0.5, yb + 1.0))
        top.via('VIA6', (vss_rail[0], yb - 0.9, vss_rail[1], yb + 0.9))
    if dec_inst is not None:
        vb = dec_inst.box(dec_inst.master.ports['VSS'][1])
        top.rect('M8', (vb[0], ring_bot[0] + 0.5, vb[2], vb[3]))
        top.stack('M8', 'AP', (vb[0] - 3.0, ring_bot[0] + 0.5, vb[0] + 6.0, ring_bot[1] - 0.5))
    # CT_AUX instances: N rail tied to VSS at the array bottom; VDD rail fed from CT_MAIN's / right trunk
    aux_insts = [i for i in top.insts if i.master is aux_cell or (aux_cell is None and i.master.name == ctx.cellname('CT_AUX'))]
    for i in aux_insts:
        n_ = i.master.notes
        rb = {k: i.box((a, 0.0, b, 0.3)) for k, (a, b) in list(n_['xv'].items()) + [('N', n_['xn'])]}
        # N rail (switch side) -> down 2 um -> M7 across to the VSS rail / trunk (stops at the VSS rail, VDD lies beyond)
        yt = (i.y - 2.0, i.y - 1.6)
        top.rect('M7', (rb['N'][0], yt[0], rb['N'][2], i.y + 0.3))
        top.rect('M7', (min(rb['VSS'][0], rb['N'][0]), yt[0], max(rb['VSS'][2], rb['N'][2]), yt[1]))
        if i.orient == 'MY':                         # right side: own VSS trunk down to the ring
            top.rect('M7', (rb['VSS'][0], ring_bot[0] + 1.0, rb['VSS'][2], i.y + 0.3))
            xv = (rb['VSS'][0] + rb['VSS'][2]) / 2.0
            top.stack('M7', 'AP', (xv - 4.5, ring_bot[0] + 0.5, xv + 4.5, ring_bot[1] - 0.5))
        else:
            if abs(rb['VSS'][0] - vss_rail[0]) > 1e-6 or abs(rb['VDD'][0] - vdd_rail[0]) > 1e-6:
                raise ValueError('CT_AUX rails do not line up with CT_MAIN (%.3f vs %.3f)' % (rb['VSS'][0], vss_rail[0]))
            y_aux_top = i.y + n_['height']
            top.rect('M7', (vdd_rail[0], y_aux_top - 0.3, vdd_rail[1], ia.y + 0.3))
    # ------------------------------------------------------------------ VDD / centre tap
    y_bar = snap(ring_top[1] + params.get('assembly.vdd_bar_gap'))
    x_tl = snap(ring[0] + rw + params.get('assembly.trunk_inset'))
    x_tr = snap(ring[2] - rw - params.get('assembly.trunk_inset') - 1.0)
    cb = lp['CTAP'][1]
    vdd_bar_stacks = []
    if ct_net == 'VDD':
        top.rect('M7', (cb[0], cb[1], cb[2], y_bar + 2.5))
    elif bias_top is not None:
        # CT tap (M7) -> M7/M8 stack -> 6 um M8 up to just below the CB -> left to the OUT strap
        ob = bias_top.box(bias_top.master.ports['OUT'][1])
        yj = snap(bias_top.y - 4.5)            # 6 um M8 1.5 um below the CB (M8.S.3 wide-metal spacing)
        top.rect('M7', cb)
        top.stack('M7', 'M8', cb)
        top.rect('M8', (cb[0], cb[1], cb[2], yj + 3.0))
        top.rect('M8', (ob[0], yj - 3.0, cb[2], yj + 3.0))
        top.rect('M8', (ob[0], yj - 3.0, ob[2], ob[3]))
        sb = bias_top.box(bias_top.master.ports['VDD'][1])
        ytop_s = bias_top.y + bias_top.master.notes['y_s'][1]
        top.rect('M8', (sb[0], ytop_s - 1.0, sb[2], y_bar + 2.5))
        top.stack('M7', 'M8', (sb[0], y_bar - 2.5, sb[2], y_bar + 2.5))
        vdd_bar_stacks.append(sb)
    else:
        top.rect('M7', cb)
    top.rect('M7', (x_tl - 1.0, y_bar - 2.5, x_tr + 1.0, y_bar + 2.5))
    top.pin('VDD', 'M7', (-4.0, y_bar - 2.5, 4.0, y_bar + 2.5))
    # M8 on the bar, VIA7 arrays between the stacks already on it (Hegazi top: the BIAS source strap; M7 alone was
    # 0.95 of the 1.44 ohm VDD -> MB.S)
    top.rect('M8', (x_tl - 1.0, y_bar - 2.5, x_tr + 1.0, y_bar + 2.5))
    busy = sorted([(sb_[0], sb_[2]) for sb_ in vdd_bar_stacks])
    xa_ = x_tl - 1.0
    for a_, b_ in busy + [(x_tr + 1.5, x_tr + 1.5)]:
        if a_ - 0.5 - xa_ >= 2.0:
            gm.plate_stack(top, 'M7', 'M8', (xa_, y_bar - 2.5, a_ - 0.5, y_bar + 2.5))
        xa_ = b_ + 0.5
    y_arr_top = ia.y + arr.notes['height']
    # jog above the bank (beside the VSS rail it violated M7.S.2), VDD rail extended up to it (as floorplan.py)
    top.rect('M7', (x_tl - 1.0, y_arr_top + 0.2, x_tl + 1.0, y_bar))
    top.rect('M7', (x_tl - 1.0, y_arr_top + 0.2, vdd_rail[1], y_arr_top + 0.6))
    top.rect('M7', (vdd_rail[0], y_arr_top - 0.3, vdd_rail[1], y_arr_top + 0.6))
    right_aux = [i for i in aux_insts if i.orient == 'MY']
    if dec_inst is not None or right_aux:
        ylow = y_bar
        if dec_inst is not None:
            vb = dec_inst.box(dec_inst.master.ports['VDD'][1])
            top.rect('M7', (vb[0], vb[1] + 0.5, x_tr + 1.0, vb[3] - 0.5))
            top.stack('M7', 'M8', (vb[0], vb[1] + 0.5, vb[2], vb[3] - 0.5))
            ylow = vb[1] + 0.5
        for i in right_aux:
            # fed at the array bottom (the DECAP column may sit beside its top)
            r = i.box((i.master.notes['xv']['VDD'][0], 0.0, i.master.notes['xv']['VDD'][1], 0.3))
            # 0.2 um feed (no M7 wide-metal class next to the VSS trunk 0.1 um away: M7.S.2 / S.2.1)
            top.rect('M7', (r[0], i.y - 0.5, r[2], i.y + 0.3))
            top.rect('M7', (r[0], i.y - 0.5, x_tr + 1.0, i.y - 0.3))
            ylow = min(ylow, i.y - 0.5)
        top.rect('M7', (x_tr - 1.0, ylow, x_tr + 1.0, y_bar))
    # ------------------------------------------------------------------ S (pair source bus) handled by the tail; pins
    x_pin = snap(ring[0] - 2.0)
    # main_B: tap the M4 buses in CT_MAIN's top row, lines left to the pins
    H = arr.notes['H_top']
    y_row = ia.y + arr.notes['height'] - H + arr.notes['y_in_top']
    main_nodes = main_sub['nodes']
    k = 0
    lines = []
    for port in sorted((p for p in main_nodes if p.startswith('B')), key=lambda p: -int(p[1:])):
        xb = ia.x + arr.notes['xbus'][port]
        y = snap(y_row + 1.0 + 0.8 * k)
        top.rect('M3', (x_pin, y - 0.15, xb + 0.15, y + 0.15))
        top.via('VIA3', (xb - 0.15, y - 0.15, xb + 0.15, y + 0.15))
        top.rect('M4', (xb - 0.15, y - 0.15, xb + 0.15, y + 0.15))
        top.pin(main_nodes[port], 'M3', (x_pin, y - 0.15, x_pin + 1.0, y + 0.15))
        lines.append(y)
        k += 1
    # aux_B: buses extended below the lowest left block; right (mirrored) buses joined on M3
    if aux_insts:
        left = sorted(aux_insts, key=lambda i: i.orient != 'R0')[0]
        low = min([i.y for i in aux_insts] + [b[1] for b in _left_blocks(top, tails, left)])
        sub = next(s for s in phys_top['subs'] if s['name'] == left.name)
        k = 0
        for port in sorted((p for p in sub['nodes'] if p.startswith('B')), key=lambda p: -int(p[1:])):
            y = snap(low - 3.0 - 0.8 * k)
            xs = [i.box(i.master.ports[port][1]) for i in aux_insts]
            for b in xs:
                xb = (b[0] + b[2]) / 2.0
                top.rect('M4', (xb - 0.15, y - 0.15, xb + 0.15, b[1] + 0.3))
                top.via('VIA3', (xb - 0.15, y - 0.15, xb + 0.15, y + 0.15))
            xr = max((b[0] + b[2]) / 2.0 for b in xs)
            top.rect('M3', (x_pin, y - 0.15, xr + 0.15, y + 0.15))
            top.pin(sub['nodes'][port], 'M3', (x_pin, y - 0.15, x_pin + 1.0, y + 0.15))
            k += 1
    # VDC: BIAS gate bus, or an isolated pin
    vdc_user = None
    for i in top.insts:
        if i.master.name == ctx.cellname('BIAS'):
            vdc_user = i
    if 'VDC' in phys['ports']:
        if vdc_user is not None:
            gbx = vdc_user.box(vdc_user.master.ports['VDC'][1])
            yv = (gbx[1] + gbx[3]) / 2.0
            top.rect('M4', (x_pin, yv - 0.2, gbx[2], yv + 0.2))
            top.pin('VDC', 'M4', (x_pin, yv - 0.2, x_pin + 1.0, yv + 0.2))
        else:
            yv = snap(min(lines) - 1.5)
            top.pin('VDC', 'M4', (x_pin, yv - 0.2, x_pin + 1.0, yv + 0.2))
            ctx.limit('VDC is an unused graph port: drawn as an isolated pin')
    top.pin('OUTP', 'M9', (-xo, leg_bot, -xi, leg_bot + 2.0))
    top.pin('OUTN', 'M9', (xi, leg_bot, xo, leg_bot + 2.0))
    top.pin('VSS', 'AP', (-10.0, ring_bot[0], 10.0, ring_bot[1]))
    bb = top.bbox()
    ctx.report['top'] = {'bbox': [round(v, 3) for v in bb], 'width_um': round(bb[2] - bb[0], 2), 'height_um': round(bb[3] - bb[1], 2),
                         'leg_length_um': round(l1[3] - leg_bot, 2), 'leg_gap_um': round(2 * xi, 2), 'ring': ring,
                         'array_top_y': round(y_arr_top, 3)}
    if tails:
        ctx.report['tail'] = [{k_: v for k_, v in t.items() if k_ in ('side', 'instance', 'flux', 'L_graph_pH', 'l_scale', 'L_est_pH', 'direction',
                                                                     'center', 'lead_s_um', 'lead_n_um', 'dist_leg_um', 'dist_tank_body_um',
                                                                     'dist_pgs_um', 'coupling', 'n_net')} for t in tails]
    return ctx, top


def _vss_columns(ctx, top, g, aux_cell, xi):
    """x ranges of the VSS M8 columns under a VSS pair: over the aux switches (Murphy NMOS, AUX_LEGS) from the cell
    edge at the axis to 1.55 um right of the MINUS frame of CP (net1, M8; M8.S wide-metal 1.5), mirrored; without
    aux arrays below the pair, the pair width (max 12 um per column)."""
    aux_below = [i for i in top.insts if aux_cell is not None and i.master is aux_cell and i.y < g.y]
    if aux_below:
        xr = aux_cell.notes['x_right']                 # switch bbox right edge (R0 instance), -DNW_GAP / 2 or further left
        ox_m = aux_cell.notes['ox_m']                  # switch origin (replicate unit / every bit of a per-bit bank)
        xa = snap(ox_m - 1.48 + 1.55)
        xe = snap(max(xr, -0.75))                     # up to 0.75 from the axis (1.5 um M8 gap between the columns)
        if xe - xa < 6.0:
            ctx.limit('VSS columns over the aux switches only %.2f um wide: not drawn' % (xe - xa))
            return []
        return [(xa, xe), (snap(-xe), snap(-xa))]
    return []


def _left_blocks(top, tails, aux_inst):
    """Boxes of blocks left of / overlapping the aux control strip in x (BIAS under a tail coil)."""
    out = []
    for i in top.insts:
        if i.master.name.endswith('_BIAS'):
            out.append(i.bbox())
    return out


def _place_tails(ctx, top, phys, template, tt, tail_subs, profile, cache_dir, g, xi, xo, xL, arr, ia, inv, aux_subs,
                 vdd_rail, vss_rail):
    rules = ctx.rules
    sides = list(tt.get('sides', ['L']))
    if len(sides) != len(tail_subs):
        raise ValueError('tail.sides %s does not match the %d IND_TAIL instance(s) of the graph' % (sides, len(tail_subs)))
    direction = tt.get('direction', 'in')
    if direction != 'in':
        raise ValueError('tail.direction %s: only "in" is implemented (see docs/LAYOUT.md for the comparison)' % direction)
    p = dict(tt.get('inductor', {}))
    l_graph = tail.graph_inductance(phys, 'IND_TAIL')
    w = float(p.get('width', 6.0))
    n_t = p.get('turns', 1)
    if n_t == 'auto':          # round 2 (engine v2 default): turns from the graph L (tail.size_coil)
        n_t, p['inner_diameter'], _l = tail.size_coil(l_graph, w, float(p.get('spacing', 3.0)), 'auto', float(params.get('tail.l_scale')),
                                                      float(params.get('tail.d_min')), float(params.get('tail.l_tol')),
                                                      int(params.get('tail.n_max')), p.get('inner_diameter', 'auto'))
    n_t = int(n_t)
    if p.get('terminal_gap') == 'auto':
        p['terminal_gap'] = 10.0
    if p.get('inner_diameter', 'auto') == 'auto':
        # l_scale: EMX correction of the Mohan sizing (1-turn coil incl. leads, 2026-11-23: EMX/Mohan = 0.83)
        p['inner_diameter'] = tail.tail_diameter(l_graph * float(params.get('tail.l_scale')), w, n_t, float(p.get('spacing', 3.0)))
        params.current().set_auto('tail.inner_diameter', round(p['inner_diameter'], 3))
    req = {'model': 'octagonal_inductor', 'inner_diameter': p['inner_diameter'], 'width': w, 'turns': n_t,
           'spacing': float(p.get('spacing', 3.0)), 'terminal_gap': float(p.get('terminal_gap', 10.0)),
           'leg_length': float(p.get('leg_length', 5.0)), 'center_tap': False,
           'pgs_width': float(p.get('pgs_width', 1.0)), 'pgs_spacing': float(p.get('pgs_spacing', 3.0)),
           'ports': p.get('ports', {'L1': 'P', 'L2': 'N'})}
    port_map = req['ports']
    cell = blocks.Magnetic(tail_subs[0]['name'], kind='tail', cell='IND_TAIL', request=req, ports=port_map, direction=direction,
                           profile=profile, cache_dir=cache_dir).build(ctx)
    flux_t = cell.notes['flux']
    Et = cell.notes['body_extent']
    pins = {port_map[k]: v[1] for k, v in cell.notes['ports'].items() if k in port_map}
    gn = g.master.notes
    leg_bot_gm = g.y + gn['y_dp_bot']
    gm_bot = g.y + gn['y_bot']
    y_bus = g.y + gn['y_bus']
    lead_gap = float(params.get('tail.lead_gap'))
    x_clear = float(params.get('tail.x_clear'))
    s_top = snap(min(leg_bot_gm - lead_gap, gm_bot - 2.0))
    ps, pn = pins['P'], pins['N']
    if not ps[1] > pn[1]:
        raise ValueError('tail coil: P lead must be the upper lead')
    cy = snap(s_top - ps[3])                    # S lead top at s_top
    x_tip = snap(arr.notes['x_left'] + ia.x - x_clear)      # N pin end, left of the aux/main bit buses
    cx = snap(x_tip - pn[2])
    out = []
    shield = None
    for side, sub in zip(sides, tail_subs):
        sgn = -1.0 if side == 'L' else 1.0
        orient = 'R0' if side == 'L' else 'MY'
        x_c = snap(cx) if side == 'L' else snap(-cx)
        inst = top.inst(sub['name'], cell, x_c, cy, orient)
        bp = {k: inst.box(v) for k, v in pins.items()}
        s_pin, n_pin = bp['P'], bp['N']
        t = {'side': side, 'instance': sub['name'], 'flux': flux_t['request'], 'direction': direction,
             'L_graph_pH': round((l_graph or 0) * 1e12, 2), 'center': (x_c, cy), 'inst': inst,
             'L_est_pH': round(tail.mohan_l(req['inner_diameter'], w, n_t, req['spacing']) * 1e12, 1),
             'n_net': sub['nodes']['N'], 'w': w, 'Et': Et, '_flux': flux_t, 'l_scale': float(params.get('tail.l_scale'))}
        # S lead: straight in (M9, coil width) under the whole pair source bus; the bus joins it through
        # an M5 sheet over the bus width and a full M5..M9 via stack along the lead (low R for the tail current)
        hw = snap(gn['width'] / 2.0)
        x_end = snap(sgn * hw)
        ys = (s_pin[1], s_pin[3])
        if side == 'L':
            top.rect('M9', (s_pin[0], ys[0], hw, ys[1]))
        else:
            top.rect('M9', (-hw, ys[0], s_pin[2], ys[1]))
        top.rect('M5', (-hw, ys[0], hw, y_bus + 1.0))
        top.stack('M5', 'M9', (-hw, ys[0], hw, ys[1]))
        t['lead_s_um'] = round(abs(x_end - (s_pin[2] if side == 'L' else s_pin[0])) + abs(pins['P'][2] - pins['P'][0]) + Et * 0, 1)
        t['dist_leg_um'] = round((-xo - (x_c + Et)) if side == 'L' else ((x_c - Et) - xo), 2)
        t['dist_tank_body_um'] = round(-(cy + Et) - (ctx.report['inductor']['body_extent']), 1)
        t['s_lead'] = ys
        # CT_AUX on S: left/first side only, spine = the leg column under the S lead
        if aux_subs and not out:
            if len(aux_subs) != 1 or aux_subs[0]['nodes']['P'] != sub['nodes']['P']:
                raise ValueError('tail: expected one CT_AUX on the tail node %s' % sub['nodes']['P'])
            spine = (-xo, -xi)                     # aux_bank hangs the array on the leg column
            ac = blocks.SCA('CT_AUX', leg_gap=2 * xi, leg_w=xo - xi, strip_x=ctx.report.get('strip_x')).build(ctx)
            ya = snap(min(ys[0] - 2.0, n_pin[1] - 1.0) - ac.notes['height'])
            ai = top.inst(aux_subs[0]['name'], ac, 0.0, ya, 'R0' if side == 'L' else 'MY')
            xs0, xs1 = (spine if side == 'L' else (xi, xo))
            top.rect('M9', (xs0, ya + ac.notes['height'] - 1.0, xs1, ys[1]))
            t['aux'] = ai
        # N lead
        n_box = n_pin
        xn = (n_box[2] - w, n_box[2]) if side == 'L' else (n_box[0], n_box[0] + w)
        t['n_x'] = xn
        t['n_pin'] = n_box
        if sub['nodes']['N'] == 'VSS':
            t['n_ring_x'] = (xn[0] + xn[1]) / 2.0
        else:
            bsub = [s for s in phys['cells'][phys['top']]['subs'] if s['cell'] == ctx.cellname('BIAS') and s['nodes']['OUT'] == sub['nodes']['N']]
            if not bsub:
                raise ValueError('tail N = %s: no BIAS module drives it' % sub['nodes']['N'])
            bc = blocks.Bias('BIAS').build(ctx)
            # BIAS under the coil, mirrored so its OUT strap sits under the N drop
            ox = bc.notes['out_x']
            xm = (xn[0] + xn[1]) / 2.0
            bx = snap(xm + (ox[0] + ox[1]) / 2.0) if side == 'L' else snap(xm - (ox[0] + ox[1]) / 2.0)
            by = snap(cy - Et - float(params.get('tail.bias_gap')) - bc.notes['height'])
            bi = top.inst(bsub[0]['name'], bc, bx, by, 'MY' if side == 'L' else 'R0')
            t['bias'] = bi
            ctx.report['modules']['BIAS'] = {'where': 'under the tail coil (OUT = %s = tail N)' % sub['nodes']['N'],
                                             'cb_um': [round(v, 2) for v in bc.notes['cb_box']], 'height_um': round(bc.notes['height'], 2)}
        boxes = [inst.bbox(), (x_c - Et, cy - Et, x_c + Et, cy + Et)]
        t['box'] = union(boxes)
        bots = [t['box'][1]] + ([t['aux'].y] if 'aux' in t else []) + ([t['bias'].y] if 'bias' in t else [])
        t['bottom'] = min(bots)
        # coupling estimate (tank differential loop / CM half paths vs the tail loop)
        r_tank = ctx.report['inductor']['body_extent'] - ctx.report['inductor']['leg_width'] / 2.0
        r_t = Et - w / 2.0
        t['coupling'] = tail.coupling(r_tank, ctx.report['inductor']['leg_width'], xi + (xo - xi) / 2.0, leg_bot_gm,
                                      (x_c, cy), r_t, w)
        t['dist_pgs_um'] = t['dist_leg_um']
        out.append(t)
    return out


def _finish_tail(ctx, top, t, ring, rw, ring_bot):
    """Things that need the ring: N drop (VSS) / BIAS links, tail PGS strap."""
    side = t['side']
    inst = t['inst']
    w = t['w']
    xn = t['n_x']
    nb = t['n_pin']
    # PGS of the coil, strapped to the nearest ring side
    name = ctx.cellname('SHIELD_TAIL')
    x_ring = (ring[0] + rw / 2.0) if side == 'L' else (ring[2] - rw / 2.0)
    local = (x_ring - inst.x) if side == 'L' else (inst.x - x_ring)
    key = 'SHIELD_TAIL_%s' % side
    sc = blocks.Shield('SHIELD_TAIL' if side == 'L' else 'SHIELD_TAIL_R', kind='tail', flux=t['_flux'], direction=t['direction'],
                       strap_to_x=snap(local)).build(ctx)
    top.inst(key, sc, inst.x, inst.y, inst.orient)
    if t['n_net'] == 'VSS':
        top.rect('M9', (xn[0], ring_bot[0] + 0.5, xn[1], nb[3]))
        top.stack('M9', 'AP', (xn[0], ring_bot[0] + 0.5, xn[1], ring_bot[1] - 0.5))
        t['lead_n_um'] = round(nb[1] - ring_bot[1], 1)
    elif 'bias' in t:
        bi = t['bias']
        ob = bi.box(bi.master.ports['OUT'][1])
        yt = bi.y + bi.master.notes['y_d'][1]
        top.rect('M9', (xn[0], ob[1], xn[1], nb[3]))
        top.via('VIA8', (ob[0], ob[1], ob[2], yt))
        t['lead_n_um'] = round(nb[1] - yt, 1)
        # BIAS supply strap -> ring side; VDC handled with the pins
        sup = bi.master.notes['supply']
        so_ = bi.master.notes['sup_outer']
        sb = bi.box((so_[0], 0.0, so_[1], 3.0))        # the outer supply strip (the inner one faces the CB plate)
        cbb = bi.box(bi.master.notes['cb_box'])
        yc = (cbb[1] + cbb[3]) / 2.0
        if side == 'L':
            top.rect('M8', (ring[0] + 0.5, yc - 4.5, sb[2], yc + 4.5))      # 9 um: tail current return
            top.stack('M8', 'AP', (ring[0] + 0.5, yc - 4.5, ring[0] + rw - 0.5, yc + 4.5))
            xs_ = (ring[0] + 0.5, ring[0] + rw - 0.5)
        else:
            top.rect('M8', (sb[0], yc - 4.5, ring[2] - 0.5, yc + 4.5))
            top.stack('M8', 'AP', (ring[2] - rw + 0.5, yc - 4.5, ring[2] - 0.5, yc + 4.5))
            xs_ = (ring[2] - rw + 0.5, ring[2] - 0.5)
        # M9 under the AP ring from that landing down the side and along the bottom to the VSS pin (AP alone was
        # ~0.5 ohm over ~270 um; M9 0.006 ohm/sq). Open path (no second closed loop); every stack on the bottom side
        # is VSS and joins it
        yb0, yb1 = ring_bot[0] + 0.5, ring_bot[1] - 0.5
        top.rect('M9', (xs_[0], yb0, xs_[1], yc + 4.5))
        top.rect('M9', (min(xs_[0], -10.0), yb0, max(xs_[1], 10.0), yb1))
        t['vss_m9'] = True
