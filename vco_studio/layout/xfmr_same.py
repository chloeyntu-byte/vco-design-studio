"""Same-side transformer floorplans (Du, Lim; Flux ``leg_placement`` same_side_paired / same_side_nested): plan check
and the hooks of their template v2 (du.layout templates/autotracking.json, lim.layout templates/inverse_f.json).

All four legs leave the coil on one side. The template names what hangs between which legs in its ``same_side``
section; the plan check turns that into leg-gap lower bounds the template feeds to Flux (``plan.gap_P`` ... in
expressions):

    "same_side": {"windings": {"P": ["CT_MAIN", "C0", "C0_R", "split:CCA", ...], "S": [...]},
                  "pair_gap": ["GM_N"],          # paired: between the two inner legs (one leg of each winding)
                  "inner_gap": [...],             # nested: blocks between the inner pair's legs below what P holds
                  "margin": 2.0}

Bounds (checks._bounds_common): H1 bank, HA aux bank, H1f fixed cap, H2 pair (+ split caps as in plan_xfmr, single
gm devices: device row + 1). ``gap_<W> = ceil(max bound + margin)``; an explicit number in the transformer request below
its bound is refused (HX). Flux draws a requested gap exactly or larger (rounded up), or refuses it
(``leg_gap_infeasible`` with ``allowed_range``): the Magnetic estimate / build report it.

Hook ``xfmr.tap_res``: taps with ``internal`` pins (Flux ``tap_lead`` auto / none: the pin sits on the TAP stack inside
the coil) joined through the tap resistor (Du RREJ) placed on the symmetry axis below the leg pins: M5..M7 stack on
each tap, an M5 lead (route.TAP.lead_width) to the axis side of its resistor end, down to the resistor, M1..M5 at the
ends. Both leads are mirror images (equal R) and run under the windings and between the two inner legs.
"""
import math

from . import checks, gm, params
from .engine.hooks import hook
from .pcells import snap

params.declare('route.TAP.lead_width', 1.0, lo=0.4, hi=10.0, cat=('R',),
               doc='tap_res hook: M5 lead width from an internal tap pin to its tap-resistor end')
params.declare('route.SRC.core_strap_h', 6.0, lo=1.0, hi=20.0, cat=('R', 'area'),
               doc='same-side cores: height of the M8 sheet below a core source bus, strapped sideways to both supply trunks')
params.declare('route.TAP.res_below_pins', 4.0, lo=1.0, hi=100.0, cat=('area', 'R'),
               doc='tap_res hook: tap resistor centre line below the lowest leg pin bottom')


def _single_width(cell):
    """Device row width of a one-device gm cell (m pcells side by side)."""
    from . import pcells
    d = cell['devices'][0]
    geo = pcells.mos(d['kind'], d['w'], d['nf'], d['l'])
    n = d['m']
    return n * (geo['bbox'][2] + 2.48) + (n - 1) * gm.GAP_of(d['kind'])


def bounds(phys, names):
    """Lower bounds of one gap (names: CT_MAIN / CT_AUX / GM_x / fixed cap devices / split:<device>)."""
    top = phys['top']
    cells = phys['cells']
    plain = {n for n in names if not n.startswith(('split:', 'diff:'))}
    lo = checks._bounds_common(phys, top, plain)
    for sfx in ('GM_N', 'GM_P', 'GM'):
        c = cells.get('%s_%s' % (top, sfx))
        if sfx in plain and c is not None and len(c['devices']) == 1:
            lo.pop('H2 pair (%s)' % sfx, None)
            lo['H2 device (%s)' % sfx] = checks._r(_single_width(c) + 1.0)
    for n in names:
        if n.startswith('diff:'):           # a differential bank under another cell name (Lim CT_AUX): SCA estimate
            from . import blocks
            b = blocks.SCA(n[5:], ended='diff', leg_gap=200.0, leg_w=8.0).estimate(phys)
            if b.dims.get('leg_gap_min'):           # replicate slices only (a per-bit bank runs under / past the legs)
                lo['H1 bank (%s, diff)' % n[5:]] = checks._r(b.dims['leg_gap_min'])
        if n.startswith('split:'):
            d = next((x for x in cells[top]['devices'] if x['name'] == n[6:]), None)
            if d is None:                   # MOM design: one device per cross cap (no X_R half)
                continue
            if d.get('cap') == 'mom':       # as plan_xfmr (blocks.SplitCap group mode: unit + MINUS line)
                from .blocks.capunit import cap_unit_footprint
                h = cap_unit_footprint('mom', d, {'PLUS': 'P', 'MINUS': 'M', 'BULK': 'VSS'})[1]
                lo['H1s split cap (%s)' % d['name']] = checks._r(2 * (1.5 + h + 1.0 + params.get('xfmr.split_cap_line_width') + 0.5))
                continue
            lo['H1s split cap (%s)' % d['name']] = checks._r(2 * (0.84 + d['wt'] + 6.02) + 0.8)
    return lo


def plan_same_side(phys, rules, template):
    """Plan check of a same-side transformer template: structure, model domain, widths, every top-level module /
    device placed by a block or a hook, and the leg-gap lower bounds (resolved ``gap_P`` / ``gap_S`` / ``pair_gap`` /
    ``inner_gap``)."""
    top = phys['top']
    cells = phys['cells']
    t = template.get('transformer') or {}
    ss = template.get('same_side') or {}
    viol = []
    if t.get('model', 'coplanar_transformer') != 'coplanar_transformer' and not t.get('flux_design'):
        viol.append(checks._v('NI', 'transformer.model', t.get('model'), 'coplanar_transformer', 'transformer model'))
    lp = t.get('leg_placement')
    if lp not in ('same_side_paired', 'same_side_nested'):
        viol.append(checks._v('NI', 'transformer.leg_placement', lp, 'same_side_paired | same_side_nested', 'same-side template'))
    if sorted(t.get('ports') or {}) != ['P1', 'P2', 'PCT', 'S1', 'S2', 'SCT']:
        viol.append(checks._v('NI', 'transformer.ports', sorted(t.get('ports') or {}), 'P1 P2 PCT S1 S2 SCT', 'Flux pin map'))
    pt, st = int(t.get('primary_turns', 2)), int(t.get('secondary_turns', 2))
    if lp == 'same_side_paired' and pt != st:
        viol.append(checks._v('NI', 'transformer.turns', '%d:%d' % (pt, st), 'N:N', 'same_side_paired needs equal turns'))
    if lp == 'same_side_nested' and abs(pt - st) != 1:
        viol.append(checks._v('NI', 'transformer.turns', '%d:%d' % (pt, st), '|dN| = 1', 'same_side_nested'))
    # every top-level module / device is placed by a block (or a hook device)
    placed = set()
    for name, b in (template.get('blocks') or {}).items():
        placed.add(b.get('instance') or b.get('inst') or name)
        placed.update((b.get('opts') or {}).get('devices') or [])
    for g in (template.get('groups') or {}).values():
        for name, b in (g.get('blocks') or {}).items():
            placed.add(b.get('instance') or b.get('inst') or name)
            placed.update((b.get('opts') or {}).get('devices') or [])
    for h in template.get('hooks') or []:
        if isinstance(h, dict) and h.get('res'):
            placed.add(h['res'])
    placed.add('DECAP')             # the frame places the DECAP module (engine/frame.decap)
    for s in cells[top]['subs']:
        if s['name'] not in placed:
            viol.append(checks._v('NI', 'design', s['name'], 'a template block', 'top-level module not placed by the template'))
    for d in cells[top]['devices']:
        if d['name'] not in placed:
            viol.append(checks._v('NI', 'design', d['name'], 'a template block or hook', 'top-level device not placed by the template'))
    dom, src = checks.domain(phys, rules)
    viol += checks._domain_checks(phys, dom, src)
    wp, ws = float(t.get('primary_width', 8.0)), float(t.get('secondary_width', 8.0))
    viol += checks._width_checks(rules, template, [('transformer.primary_width', wp), ('transformer.secondary_width', ws)])
    if viol:
        raise checks.LayoutCheckError(viol)
    margin = float(ss.get('margin', (rules.get('layout_limits') or {}).get('leg_gap_margin', 2.0)))
    resolved, lows = {}, {}
    keys = {'P': ('gap_P', 'primary_terminal_gap'), 'S': ('gap_S', 'secondary_terminal_gap'),
            'pair_gap': ('pair_gap', 'leg_pair_gap'), 'inner_gap': ('inner_gap', None)}
    for k, names in list((ss.get('windings') or {}).items()) + [(k, ss[k]) for k in ('pair_gap', 'inner_gap') if ss.get(k)]:
        lo = bounds(phys, names)
        lows[k] = lo
        g_lo = max(lo.values()) if lo else 0.0
        rk, tk = keys[k]
        resolved[rk] = float(math.ceil(g_lo + margin - 1e-9))
        req = t.get(tk) if tk else None
        if isinstance(req, (int, float)) and req < g_lo - 1e-9:
            viol.append(checks._v('HX', 'transformer.%s' % tk, req, '>= %.3f' % g_lo,
                                  'leg gap below the widest block it holds (%s)' % lo))
    if viol:
        raise checks.LayoutCheckError(viol)
    rep = {'leg_gaps': {k: {'lower_bounds': lows[k], 'value': resolved[keys[k][0]],
                            'binding': max(lows[k], key=lows[k].get) if lows[k] else None} for k in lows},
           'margin': margin, 'leg_width': {'value': wp, 'coil_width': wp}, 'domain_source': src, 'warnings': []}
    return resolved, rep


# ---------------------------------------------------------------------------------------------- hooks

params.declare('route.TAP.res_above_coil', 6.0, lo=2.0, hi=100.0, cat=('area', 'R'),
               doc='tap_res hook (place above): tap resistor centre line above the coil outline')
params.declare('route.TAP.res_clear', 1.0, lo=0.5, hi=20.0, cat=('area', 'DRC'),
               doc='tap_res hook (place between): clearance of the resistor and its pads to the coil, PGS and tap stacks')


def _mag_hits(mag, box):
    """Shapes of the magnetic cell (windings, crossovers, tap stacks: rects, polygons; parent frame) touching box."""
    from .geom import poly_touches_box, xform_box
    out = []
    cell = mag.cell
    if cell is None:
        return out
    t = mag.inst
    for r in cell.rects:
        b = t.box(r[2])
        if b[0] < box[2] and box[0] < b[2] and b[1] < box[3] and box[1] < b[3]:
            out.append(('rect', r[0], b))
    for q in cell.polys:
        pts = [l for l in q if isinstance(l, (list, tuple)) and l and isinstance(l[0], (list, tuple))]
        if not pts:
            continue
        pp = [xform_box((x, y, x, y), t.x, t.y, t.orient)[:2] for x, y in pts[0]]
        if poly_touches_box(pp, box):
            out.append(('poly', q[0], None))
    return out


@hook('xfmr.tap_res', doc='internal tap pins (Flux tap_lead none / auto) joined through the tap resistor: between the pins when '
                          'clear, else above the coil (round 2, user item 9); place below: the old axis position under the legs')
def tap_res(eng, spec):
    """Du: PCT (T1) and SCT (T2) are ``internal`` pins on their TAP stacks inside the coil, mirror images about x = 0.
    ``place`` (default auto, user rule 2026-11-24 item 9: never pull the resistor down):

    * between: the resistor (binding_device, horizontal) on the line joining the two pins, centred between them, M1..M5
      pads at its ends, M5 straps to the pins (M5..M7 stack on each pin); refused when it or its pads come within
      route.TAP.res_clear of any shape of the coil cell (windings, crossovers, PGS, the tap stacks) or the pin gap is too
      short;
    * above: (auto when between is refused) the resistor centred on the coil axis route.TAP.res_above_coil above the
      coil outline; each tap: M7 over its pin, M5..M7 stack, an M5 lead (route.TAP.lead_width) straight up from the
      pin to the resistor line, then along it to its end; the leads are mirror images (equal R);
    * below: the round-1 position, route.TAP.res_below_pins under the lowest leg pin (leads down under the windings).

    Nets from the black-box ports / the resistor nodes (PLUS = node p)."""
    from .ctx import draw_resistor, resistor_height
    from .engine.frame import coil_box
    top = eng.top
    mag = eng.placed[spec['of']]
    v = mag.view()
    pins = {f: v['port'][f] for f in ('PCT', 'SCT')}
    nets = {f: mag.inst.nets.get(f, f) for f in pins}
    r = next(d for d in eng.phys['cells'][eng.phys['top']]['devices'] if d['name'] == spec['res'])
    rl, rw = r['l'], r['w']
    h = params.get('route.TAP.lead_width') / 2.0
    mode = spec.get('place', 'auto')
    # resistor ends (x0 = pcell origin, R0): MINUS pad x0 - 0.65 .. x0 + 0.12, PLUS pad x0 + rl + 0.56 .. x0 + rl + 1.2
    span = rl + 1.2 + 0.65
    order = sorted(pins, key=lambda f: pins[f][0])            # left pin first
    left_end = 'MINUS' if r['nodes']['p'] != nets[order[0]] else 'PLUS'
    orient = 'R0' if left_end == 'MINUS' else 'MY'

    def ends_at(x0):
        """{end: (x1, x2)} of the pads for a resistor whose body starts at x0 (R0) / ends at x0 + rl + 0.68 (MY)."""
        if orient == 'R0':
            return x0, {'MINUS': (x0 - 0.65, x0 + 0.12), 'PLUS': (x0 + rl + 0.56, x0 + rl + 1.2)}
        ox = snap(x0 + rl + 0.68)                                 # MY: origin at the right end
        return ox, {'MINUS': (ox - 0.12, ox + 0.65), 'PLUS': (ox - rl - 1.2, ox - rl - 0.56)}
    rep = {'tried': []}
    placed = None
    if mode in ('auto', 'between'):
        a, b = pins[order[0]], pins[order[1]]
        yc = snap((a[1] + a[3] + b[1] + b[3]) / 4.0)
        gap = (a[2], b[0])
        x0 = snap((gap[0] + gap[1]) / 2.0 - (rl + 0.68) / 2.0)
        c = params.get('route.TAP.res_clear')
        box = (x0 - 0.65 - c, yc - max(rw / 2.0, 0.3) - c, x0 + rl + 1.2 + c, yc + max(resistor_height(r) - rw / 2.0, 0.3) + c)
        hit = _mag_hits(mag, box)
        # the PGS fills the coil outline (drawn after the hooks): a resistor inside the outline sits on it
        cb = coil_box(mag)
        on_pgs = box[0] < cb.x2 and cb.x1 < box[2] and box[1] < cb.y2 and cb.y1 < box[3]
        if gap[1] - gap[0] >= span + 2 * c and not hit and not on_pgs:
            placed = ('between', yc, x0)
        else:
            rep['tried'].append({'between': 'refused', 'pin_gap_um': round(gap[1] - gap[0], 2), 'need_um': round(span + 2 * c, 2),
                                 'coil_shapes_hit': len(hit), 'on_pgs': on_pgs})
            if mode == 'between':
                raise ValueError('tap_res: between the tap pins refused (%s)' % rep['tried'][-1])
    if placed is None and mode in ('auto', 'above'):
        cb = coil_box(mag)
        y_r = snap(cb.y2 + params.get('route.TAP.res_above_coil'))
        placed = ('above', y_r, snap(cb.cx - (rl + 0.68) / 2.0))
    if placed is None:
        legs = [bb for k, bb in v['port'].items() if k not in ('PCT', 'SCT')]
        y_pin = min(bb[1] for bb in legs)
        placed = ('below', snap(y_pin - params.get('route.TAP.res_below_pins')), snap(-(rl + 0.68) / 2.0))
    how, y_r, x0 = placed
    ox, ends = ends_at(x0)
    draw_resistor(top, r, ox, y_r, orient, vertical_sign=-1 if how == 'below' else 1)
    for e_a, e_b in ends.values():
        top.rect('M1', (e_a, y_r - 0.3, e_b, y_r + 0.3))
    out = {}
    for f, b in pins.items():
        net = nets[f]
        end = 'PLUS' if r['nodes']['p'] == net else 'MINUS'
        a, e = ends[end]
        xe = snap((a + e) / 2.0)
        top.rect('M7', b, net=net)
        top.stack('M5', 'M7', (b[0] + 1.0, b[1] + 0.5, b[2] - 1.0, b[3] - 0.5), net=net)
        yc = snap((b[1] + b[3]) / 2.0)
        pad = (snap(xe - 0.3), y_r - 0.3, snap(xe + 0.3), y_r + 0.3)
        top.stack('M1', 'M5', pad)
        if how == 'between':
            top.rect('M5', (min(xe - 0.3, b[0] + 1.0), y_r - h, max(xe + 0.3, b[2] - 1.0), y_r + h), net=net)
            lead = abs((b[0] + b[2]) / 2.0 - xe)
        elif how == 'above':
            xc = snap((b[0] + b[2]) / 2.0)
            top.rect('M5', (xc - h, yc - h, xc + h, y_r + h), net=net)                     # straight up from the pin
            top.rect('M5', (min(xc, xe) - h, y_r - h, max(xc, xe) + h, y_r + h), net=net)  # along the resistor line
            lead = (y_r - yc) + abs(xc - xe)
        else:
            top.rect('M5', (min(xe - h, b[0] + 1.0), yc - h, max(xe + h, b[2] - 1.0), yc + h), net=net)
            top.rect('M5', (xe - h, y_r - 0.3, xe + h, yc + h), net=net)
            lead = abs(b[0] - xe) + (yc - y_r)
        out[f] = {'net': net, 'end': end, 'lead_um': round(lead, 1)}
    eng.ctx.report['tap_link'] = dict({'kind': 'res_' + how, 'device': r['name'], 'y': y_r, 'leads': out}, **rep)
    return {'kind': 'res_' + how, 'device': r['name'], 'leads': out}
