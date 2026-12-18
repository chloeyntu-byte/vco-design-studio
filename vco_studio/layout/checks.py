"""Plan-time checks of the layout generator: refuse illegal or unsupported combinations with the
constraint, the current value and the allowed range, instead of drawing them; resolve the
template's automatic values (leg gap, leg width).

Called by ``floorplan.build`` before Flux and before any module is drawn. Every violation is
collected and raised together as ``LayoutCheckError`` (a ValueError). Rule ids follow the P4
sweep (runs/vco-layout-gen/p4/P4_REPORT.md, docs/LAYOUT.md "Plan checks"):

  H1  bank fits between the legs        g >= 2 x |CP/CN PLUS tab inner edge| (array.unit_inner)
  H1f fixed caps fit between the legs   g >= wt + 3.52 + 2 x 0.84
  H2  pair fits between the legs        g >= pair row width + 1.0 (2m pcells in one row)
  H3  Flux crossover room               g <= 2 cap - w, cap = floor5(0.4142 (r0 - w/2) - 0.01), r0 = D/2 + w/2
  H4  bias resistor width               pitch grows to 2 w_RB + 2.08 + 0.45 (reported, not an error)
  H5  M9 / AP width                     coil width, leg width within M9 min/max; ring width within AP min/max
  H6  model domain                      binding fabrication ranges (MOS w/l/nf, MIM 4-100 lt >= wt, binding_device l/w, squares)
  NI  not implemented                   template/design combinations the builders do not draw
"""
import json
import math
from pathlib import Path

from . import array, bitbank, chan, gm, params, pcells, wiring
from . import layers as _layers
from .ctx import dev

GRID = 0.005
FLUX_FACTOR = math.sqrt(2.0) - 1.0
KNOWN_STACK = ('CT_MAIN', 'FIXED_CAPS', 'GM', 'GM_N', 'GM_P')


class LayoutCheckError(ValueError):
    def __init__(self, violations):
        self.violations = violations
        super(LayoutCheckError, self).__init__('layout plan refused: ' + ' | '.join(v['text'] for v in violations))


def _v(rule, where, value, allowed, text):
    if value is None and allowed is None:
        tail = ''
    elif allowed is None:
        tail = ' (value %s)' % (value,)
    elif value is None:
        tail = ' (allowed %s)' % (allowed,)
    else:
        tail = ' (value %s, allowed %s)' % (value, allowed)
    return {'rule': rule, 'where': where, 'value': value, 'allowed': allowed,
            'text': '[%s] %s: %s%s' % (rule, where, text, tail)}


def _r(x, n=3):
    return round(float(x), n)


def flux_gap_max(D, w):
    """Largest terminal_gap Flux accepts for a differential_inductor (passive_symmetric: the leads
    sit on the inner flat of the first turn, hp = (g + w)/2 <= cap; the same bound holds for any
    number of turns, n > 1 adds Flux's own crossover-landing check)."""
    r0 = D / 2.0 + w / 2.0
    cap = math.floor((FLUX_FACTOR * r0 - w * FLUX_FACTOR / 2.0 - 2 * GRID) / GRID + 1e-9) * GRID
    return round(2 * cap - w, 6)


def domain(phys, rules):
    """Model domain per role: binding.fabrication.grid of the generated design, else rules.model_domain."""
    gen = (phys.get('meta') or {}).get('generated')
    grid = None
    if gen and (Path(gen) / 'binding.json').exists():
        try:
            grid = json.loads((Path(gen) / 'binding.json').read_text()).get('fabrication', {}).get('grid')
        except ValueError:
            grid = None
    if not grid:
        return rules.get('model_domain', {}), 'rules.model_domain'
    out = {}
    for role, pars in grid.items():
        out[role] = {}
        for k, spec in pars.items():
            if isinstance(spec, dict) and 'range' in spec:
                lo, hi = spec['range']
                scale = 1.0 if spec.get('integer') else 1e6
                out[role][k] = [None if lo is None else lo * scale, None if hi is None else hi * scale]
    return out, 'binding.fabrication.grid'


def _domain_checks(phys, dom, src):
    out = []
    keys = {'nmos': (('w', 'w'), ('l', 'l'), ('nf', 'nf')), 'pmos': (('w', 'w'), ('l', 'l'), ('nf', 'nf')),
            'cap': (('lt', 'l'), ('wt', 'w')), 'res': (('l', 'l'), ('w', 'w'))}
    for cname, c in phys['cells'].items():
        for d in c['devices']:
            where = '%s.%s' % (cname, d['name'])
            for k, dk in keys.get(d['kind'], ()):
                rng = (dom.get(d['kind']) or {}).get(dk)
                if not rng or k not in d:
                    continue
                lo, hi = rng
                if (lo is not None and d[k] < lo - 1e-9) or (hi is not None and d[k] > hi + 1e-9):
                    out.append(_v('H6', where, d[k], '%s..%s' % (lo, hi), 'model domain %s %s (%s)' % (d['kind'], k, src)))
            if d['kind'] == 'cap' and d.get('lt') is not None and d['lt'] < d['wt'] - 1e-9:   # MIM only (MOM: nv / nh)
                out.append(_v('H6', where, 'lt %s < wt %s' % (d['lt'], d['wt']), 'lt >= wt', 'MIM orientation (CDF, model README)'))
            if d['kind'] == 'res':
                sq = d['l'] / d['w']
                bounds = (dom.get('res') or {}).get('squares')
                if bounds and not bounds[0] - 1e-9 <= sq <= bounds[1] + 1e-9:
                    out.append(_v('H6', where, _r(sq, 2), '%g..%g' % tuple(bounds), 'resistor squares L/W'))
    return out


def _same(a, b, keys):
    return all(abs(float(a.get(k) or 0) - float(b.get(k) or 0)) < 1e-9 for k in keys)


def _structure_checks(phys, template, top):
    """NI: combinations the builders do not draw."""
    out = []
    cells = phys['cells']
    cn = lambda s: '%s_%s' % (top, s)
    ind = template.get('inductor') or {}
    if ind.get('model', 'differential_inductor') != 'differential_inductor' and not ind.get('flux_design'):
        out.append(_v('NI', 'inductor.model', ind.get('model'), 'differential_inductor', 'only the Flux differential inductor is drawn'))
    bs = template.get('bank_style', 'replicate')
    if bs != 'replicate':
        out.append(_v('NI', 'bank_style', bs, 'replicate', 'scaled/hybrid banks are reserved (docs/LAYOUT.md bank_style)'))
    gs = template.get('gm_style', 'AB')
    if gs not in ('AB', 'ABBA'):
        out.append(_v('NI', 'gm_style', gs, 'AB | ABBA', 'pair interdigitation style'))
    stack = list(template.get('stack') or [])
    for it in stack:
        if it not in KNOWN_STACK:
            out.append(_v('NI', 'stack', it, '|'.join(KNOWN_STACK), 'unknown stack item'))
        elif it != 'FIXED_CAPS' and cn(it) not in cells:
            out.append(_v('NI', 'stack', it, sorted(s.split(top + '_', 1)[-1] for s in cells if s != top), 'stack item has no cell in the design'))
    if len(set(stack)) != len(stack):
        out.append(_v('NI', 'stack', stack, 'each item once', 'duplicate stack items'))
    if 'CT_MAIN' not in stack:
        out.append(_v('NI', 'stack', stack, 'contains CT_MAIN', 'the floorplan hangs everything off the bank'))
    elif 'FIXED_CAPS' in stack:
        i_ct, i_fc = stack.index('CT_MAIN'), stack.index('FIXED_CAPS')
        if i_fc < i_ct:
            out.append(_v('NI', 'stack', stack, 'FIXED_CAPS below CT_MAIN', 'fixed caps need the VSS trunk of the bank'))
        bad = [s for s in stack[i_fc + 1:] if s not in ('GM', 'GM_N', 'GM_P')]
        if bad:
            out.append(_v('NI', 'stack', bad, 'only GM/GM_N/GM_P after FIXED_CAPS', 'blocks below the fixed caps'))
    top_c = cells[top]
    inds = [s for s in top_c['subs'] if cells[s['cell']].get('black_box')]
    if len(inds) != 1:
        out.append(_v('NI', 'design', [s['name'] for s in inds], 'one inductor black box', 'transformers / several coils are not drawn'))
    placed = set(stack) | {'DECAP'} | {s['name'] for s in inds} | set(template.get('extra_modules') or [])
    for s in top_c['subs']:
        if s['name'] not in placed:
            out.append(_v('NI', 'design', s['name'], 'a template stack item', 'top-level module not placed by the template'))
    fixed = [d for d in top_c['devices'] if d.get('fixed')]
    if fixed and 'FIXED_CAPS' not in stack:
        out.append(_v('NI', 'stack', [d['name'] for d in fixed], 'FIXED_CAPS in the stack', 'fixed capacitors without a place'))
    srcs = template.get('sources') or {}
    for d in top_c['devices']:
        if d.get('fixed'):
            continue
        if d['name'] not in srcs:
            out.append(_v('NI', 'design', d['name'], 'template.sources', 'top-level device not placed by the template'))
    for name, where in srcs.items():
        d = next((x for x in top_c['devices'] if x['name'] == name), None)
        if d is None:
            out.append(_v('NI', 'sources', name, 'a top-level MOS', 'source device not in the design'))
            continue
        if d['kind'] not in ('nmos', 'pmos'):
            out.append(_v('NI', 'sources.%s' % name, d['kind'], 'nmos | pmos', 'source rows are MOS rows'))
        elif d['nodes']['b'] != d['nodes']['s']:
            out.append(_v('NI', 'sources.%s' % name, 'B=%s S=%s' % (d['nodes']['b'], d['nodes']['s']), 'B == S', 'source rows tie the bulk to the source'))
        if where != 'below' and where not in ('GM', 'GM_N', 'GM_P'):
            out.append(_v('NI', 'sources.%s' % name, where, "'below' | a pair in the stack", 'source row placement'))
        elif where != 'below' and where not in stack:
            out.append(_v('NI', 'sources.%s' % name, where, stack, 'source row beside a pair that is not placed'))
    out += _module_checks(phys, top)
    return out


def _module_checks(phys, top, any_drains=False):
    """NI checks of the shared modules (bank, pairs, decap): same for every floorplan. any_drains: pair drains may be
    any two nets (xfmr.pair maps them onto OUTP / OUTN)."""
    out = []
    cells = phys['cells']
    cn = lambda s: '%s_%s' % (top, s)
    # bank: replicate slices of one unit cell, or one cell per bit (bank_style replicate_mcap / scaled)
    if cn('CT_MAIN') in cells and bitbank.is_bit_bank(phys, top):
        for k, name, _ in bitbank.bits_of(phys, top):
            u = cells[name]
            names = {d['name'] for d in u['devices']}
            if not {'MSW', 'CP', 'CN', 'RBP', 'RBN'} <= names or [s['name'] for s in u['subs']] != ['INV']:
                out.append(_v('NI', name, sorted(names), 'MSW CP CN RBP RBN + INV', 'bit cell contents'))
                continue
            if not _same(dev(u, 'CP'), dev(u, 'CN'), ('lt', 'wt', 'mimflag', 'nv', 'nh', 'w', 's', 'm')):
                out.append(_v('NI', name + '.CP/CN', 'differ', 'equal', 'the bit cell is drawn symmetric'))
            # m > 1 (a wide bias resistor split into parallel rows, e.g. B4 of a 5-bit bank) is drawn by bitbank as
            # stacked parallel PCells (ctx.draw_resistor / resistor_height); both resistors stay equal
            if not _same(dev(u, 'RBP'), dev(u, 'RBN'), ('l', 'w', 'm')):
                out.append(_v('NI', name + '.RBP/RBN', 'differ', 'equal', 'both bias resistors share one control-strip column'))
            inv = cells[u['subs'][0]['cell']]
            if len({d['w'] for d in inv['devices']}) > 1:
                out.append(_v('NI', u['subs'][0]['cell'], 'MN.w != MP.w', 'equal', 'inverter fingers share one row'))
    elif cn('CT_MAIN') in cells:
        ct = cells[cn('CT_MAIN')]
        units = {s['cell'] for s in ct['subs']}
        if units != {cn('CTU_MAIN')}:
            out.append(_v('NI', 'CT_MAIN', sorted(units), cn('CTU_MAIN'), 'replicate bank of one unit cell'))
        u = cells.get(cn('CTU_MAIN'))
        if u is not None:
            names = {d['name'] for d in u['devices']}
            need = {'MSW', 'CP', 'CN', 'RBP', 'RBN'}
            if not need <= names or [s['name'] for s in u['subs']] != ['INV']:
                out.append(_v('NI', 'CTU_MAIN', sorted(names) + [s['name'] for s in u['subs']], 'MSW CP CN RBP RBN + INV', 'unit slice contents'))
            else:
                if not _same(dev(u, 'CP'), dev(u, 'CN'), ('lt', 'wt', 'mimflag')):
                    out.append(_v('NI', 'CTU_MAIN.CP/CN', '%s / %s' % ((dev(u, 'CP')['lt'], dev(u, 'CP')['wt']), (dev(u, 'CN')['lt'], dev(u, 'CN')['wt'])),
                                  'equal', 'the slice is drawn symmetric'))
                if not _same(dev(u, 'RBP'), dev(u, 'RBN'), ('l', 'w')):
                    out.append(_v('NI', 'CTU_MAIN.RBP/RBN', '%s / %s' % ((dev(u, 'RBP')['l'], dev(u, 'RBP')['w']), (dev(u, 'RBN')['l'], dev(u, 'RBN')['w'])),
                                  'equal', 'both bias resistors share one control-strip column'))
        inv = cells.get(cn('INV'))
        if inv is not None:
            ws = {d['name']: d['w'] for d in inv['devices']}
            if len(set(ws.values())) > 1:
                out.append(_v('NI', 'INV', ws, 'MN.w == MP.w', 'inverter fingers share one row'))
    for sfx in ('GM', 'GM_N', 'GM_P'):
        c = cells.get(cn(sfx))
        if c is None:
            continue
        ds = c['devices']
        dn = sorted({d['nodes'].get('d') for d in ds}) if any_drains else ['OUTP', 'OUTN']
        a = [d for d in ds if d['nodes'].get('d') == dn[0]]
        b = [d for d in ds if len(dn) > 1 and d['nodes'].get('d') == dn[-1]]
        if len(ds) != 2 or len(a) != 1 or len(b) != 1:
            out.append(_v('NI', sfx, [d['name'] for d in ds], 'two devices, drains OUTP / OUTN', 'cross-coupled pair cell'))
        elif not _same(a[0], b[0], ('w', 'l', 'nf', 'm')) or a[0]['kind'] != b[0]['kind']:
            out.append(_v('NI', sfx, '%s vs %s' % ({k: a[0][k] for k in ('w', 'l', 'nf', 'm')}, {k: b[0][k] for k in ('w', 'l', 'nf', 'm')}),
                          'identical A/B devices', 'the pair is drawn from one device geometry'))
    # DECAP: the layout sizes it from its free space (engine/frame.decap, round 2): the schematic units are not drawn
    return out


def _bank_info(phys, template, top):
    """Bank construction drawn: style (from the design's cells) and, for a per-bit bank, whether the MIMs of a bit
    use a second column outside the legs (template bank.outer_columns: auto = when a bit holds more than one MIM
    per side, i.e. replicate_mcap)."""
    cells = phys['cells']
    if '%s_CT_MAIN' % top not in cells:
        return {'style': None}
    if not bitbank.is_bit_bank(phys, top):
        return {'style': 'replicate'}
    bits = bitbank.bits_of(phys, top)
    multi = any(dev(cells[name], 'CP')['m'] > 1 for _, name, _ in bits)
    style = bitbank.style_of(phys) or ('replicate_mcap' if multi else 'scaled')
    # round 2: outer MIM columns are gone (sca.cap_columns columns per side); the key stays for old templates
    return {'style': style, 'outer_columns': False}


def gap_bounds(phys, rules, template):
    """Lower bounds of the leg gap (inner edge to inner edge) per block, um."""
    top = phys['top']
    cells = phys['cells']
    cn = lambda s: '%s_%s' % (top, s)
    low = {}
    stack = template.get('stack') or []
    if 'CT_MAIN' in stack and cn('CTU_MAIN') in cells:
        low['H1 bank (CT_MAIN)'] = 2 * array.unit_inner(cells[cn('CTU_MAIN')])
    # per-bit bank (replicate_mcap / scaled, round 2): no bound; the array runs under and past the legs (user rule
    # 2026-11-24: the bank height first; the legs are M9 over it, each bit's M9 contact bar crosses its leg)
    # (channel wiring, layout validation b3: the caps stay outside the legs, the switch slot sits between them)
    elif 'CT_MAIN' in stack and bitbank.is_bit_bank(phys, top) and wiring.channel(wiring.bank_roles(rules), rules, 'sca'):
        low['H1 bank (CT_MAIN)'] = chan.bank_gap_min(phys, top, 'CT_MAIN', rules)
    for sfx in ('GM', 'GM_N', 'GM_P'):
        if sfx in stack and cn(sfx) in cells:
            low['H2 pair (%s)' % sfx] = gm.pair_width(cells[cn(sfx)]) + 1.0
    if 'FIXED_CAPS' in stack:
        for d in cells[top]['devices']:
            if d.get('fixed'):
                low['H1f fixed cap (%s)' % d['name']] = _fixed_cap_width(d)
    return {k: _r(v) for k, v in low.items()}


@params.from_template(2)
def plan(phys, rules, template):
    """Check the design + template; return the resolved inductor parameters and a report.

    Raises LayoutCheckError listing every violated constraint."""
    top = phys['top']
    lim = rules.get('layout_limits', {})
    ind = dict(template.get('inductor') or {})
    viol = _structure_checks(phys, template, top)
    dom, src = domain(phys, rules)
    viol += _domain_checks(phys, dom, src)
    (m9, cn), (ap, rn) = _width_rules(rules)
    D, w, n = float(ind.get('inner_diameter', 170.0)), float(ind.get('width', 9.0)), int(ind.get('turns', 1))
    lw_req = ind.get('leg_width', 'auto')
    default_width = m9['max_width'] if math.isfinite(m9['max_width']) else w
    lw = float(lim.get('leg_width_default', default_width)) if lw_req in (None, 'auto') else float(lw_req)
    for key, val in (('inductor.width', w), ('inductor.leg_width', lw)):
        if val > m9['max_width'] + 1e-9 or val < m9['min_width'] - 1e-9:
            viol.append(_v('H5', key, val, '%g..%g' % (m9['min_width'], m9['max_width']), '%s width (%s.W.1 / %s.W.2 maximum)' % (cn, cn, cn)))
    rw = float((template.get('ring') or {}).get('width', 10.0))
    if rw > ap['max_width'] + 1e-9 or rw < ap['min_width'] - 1e-9:
        viol.append(_v('H5', 'ring.width', rw, '%g..%g' % (ap['min_width'], ap['max_width']), '%s ring width (%s.W.1 / %s.W.2 maximum)' % (rn, rn, rn)))
    if n < 1:
        viol.append(_v('NI', 'inductor.turns', n, '>= 1', 'winding turns'))
    low = gap_bounds(phys, rules, template) if not viol else {}
    g_lo = max(low.values()) if low else 0.0
    g_hi = flux_gap_max(D, w)
    margin = float(lim.get('leg_gap_margin', 2.0))
    req = ind.get('terminal_gap', 'auto')
    auto = req in (None, 'auto')
    if viol:
        raise LayoutCheckError(viol)
    if auto:
        g = float(math.ceil(g_lo + margin - 1e-9))
        if g > g_hi + 1e-9 and g_lo <= g_hi + 1e-9:
            g = math.floor(g_hi / GRID + 1e-9) * GRID      # no margin left: the largest gap Flux accepts
    else:
        g = float(req)
    bind = max(low, key=low.get) if low else None
    if g < g_lo - 1e-9:
        viol.append(_v(bind.split()[0], 'inductor.terminal_gap', _r(g), '>= %.3f' % g_lo,
                       'leg gap below the %s lower bound (bounds: %s)' % (bind, low)))
    if g > g_hi + 1e-9:
        need_d = (g + w + 0.02) / FLUX_FACTOR
        viol.append(_v('H3', 'inductor.terminal_gap', _r(g), '<= %.3f (D_in %g, w %g, %d turn(s))' % (g_hi, D, w, n),
                       'Flux crossover room; lower bound is %.3f (%s); needs inner_diameter >= %.1f' % (g_lo, bind, need_d)))
    if viol:
        raise LayoutCheckError(viol)
    rep = {'bank': _bank_info(phys, template, top),
           'leg_gap': {'value': _r(g), 'auto': auto, 'lower_bounds': low, 'binding': bind, 'upper_bound_flux': g_hi,
                       'margin': margin},
           'leg_width': {'value': lw, 'auto': lw_req in (None, 'auto'), 'coil_width': w},
           'domain_source': src, 'warnings': []}
    # soft limits (recorded, not refused)
    cn = '%s_CT_MAIN' % top
    if cn in phys['cells']:
        nu = len(phys['cells'][cn]['subs'])
        bits = int(round(math.log(nu + 1, 2))) if nu else 0
        mb = int(lim.get('replicate_max_bits', 4))
        if bits > mb:
            rep['warnings'].append('replicate bank with %d bits (%d slices): legs ~ 2x longer per extra bit; P4 recommends <= %d bits '
                                   '(two-column or hybrid banks are not implemented)' % (bits, nu, mb))
        u, inv = phys['cells'].get('%s_CTU_MAIN' % top), phys['cells'].get('%s_INV' % top)
        if u is not None and inv is not None:
            terms = array.pitch_terms(u, inv)
            rep['bank_pitch_terms'] = {k: _r(v) for k, v in terms.items()}
            # fallback decision (docs/SCHEMATIC.md "Bank styles"): the strict replicate bank is one slice per unit;
            # replicate_mcap with a MIM column outside each leg needs ceil(2^k / 2) MIM rows per bit
            pitch = max(terms.values())
            mim_pitch = dev(u, 'CP')['lt'] + 3.52 + params.get('sca.cbm_gap')
            h_rep = nu * pitch
            ncol = 2 ** int(math.ceil(math.log(max(1.0, math.sqrt(2 ** max(bits - 1, 0))), 2)))   # sca.cap_columns auto (typ.)
            h_mcap = sum(max(pitch, math.ceil(2 ** k / float(ncol)) * mim_pitch) for k in range(bits))
            ratio = float(lim.get('replicate_fallback_ratio', 1.3))
            rep['bank_fallback'] = {'replicate_height_um': _r(h_rep), 'replicate_mcap_height_est_um': _r(h_mcap),
                                    'ratio': _r(h_rep / h_mcap), 'threshold': ratio,
                                    'recommend': 'replicate_mcap' if h_rep > ratio * h_mcap else 'replicate'}
            if h_rep > ratio * h_mcap:
                rep['warnings'].append('replicate bank %.1f um tall vs ~%.1f um for replicate_mcap (cap columns): '
                                       'replicate_mcap is the default bank_style of new projects; this design uses '
                                       'replicate (set explicitly, or a project written before the key existed, which '
                                       'reads as replicate): set bank_style=replicate_mcap to shorten the legs (strict replicate has '
                                       'no two-column layout: a second unit per row crosses the other unit\'s switch and '
                                       'MIM with its internal nodes)' % (h_rep, h_mcap))
            if max(terms, key=terms.get) == 'bias_resistor':
                rep['warnings'].append('H4: bias resistor width %.2f sets the slice pitch %.3f (> MSW/INV/MIM terms %s)'
                                       % (dev(u, 'RBN')['w'], pcells.snap(math.ceil(terms['bias_resistor'] / GRID - 1e-6) * GRID),
                                          {k: _r(v) for k, v in terms.items() if k != 'bias_resistor'}))
    return {'terminal_gap': _r(g), 'leg_width': lw}, rep


# ------------------------------------------------------------------------------------------------ 2f-return / transformer
# Plan checks of floorplan_aux (Hegazi tail/top/voltage, Murphy NMOS) and xfmr (Murphy CMOS, Du). Same rule ids as
# above where the rule is the same; new ids:
#   HA  single-ended aux bank (CT_AUX) between the legs   g >= 2 (slice reach + 0.75) (aux_bank.min_leg_gap)
#   HX  transformer legs (both windings)                  g >= every block hung on them: bank (H1), aux (HA), fixed caps (H1f),
#                                                          side pair (H2), split caps (one MIM per leg)
#   T1  tail inductor sizing / model                      octagonal_inductor, 1..n turns, width within M9, LT -> D inside the
#                                                          sizing range; D outside the EMX-calibrated l_scale range: warning
#   T2  tail coil clearance (after placement)             coil body to the legs, the pair and every bank >= tail.min_clear
#   T3  tail coupling (after placement)                   |k_diff| <= tail.k_max, |k_cm| <= tail.k_cm_max (filament estimate)
AUX_STACK = ('CT_MAIN', 'FIXED_CAPS', 'GM', 'GM_N', 'AUX_LEGS')
TAIL_DEFAULTS = {'min_clear': 10.0, 'k_max': 0.02, 'k_cm_max': 0.05}


def _width_rules(rules):
    """((coil metal rules, name), (ring metal rules, name)): the coil_body and coil_ring layers of the PDK (demo_a M9,
    AP); a missing max_width is unbounded."""
    out = []
    for use in ('coil_body', 'coil_ring'):
        name = _layers.layer(rules, use)
        m = dict(rules['metal'][name])
        if m.get('max_width') is None:
            m['max_width'] = float('inf')
        out.append((m, name))
    return out


def _width_checks(rules, template, widths):
    (m9, cn), (ap, rn) = _width_rules(rules)
    out = []
    for key, val in widths:
        if val > m9['max_width'] + 1e-9 or val < m9['min_width'] - 1e-9:
            out.append(_v('H5', key, val, '%g..%g' % (m9['min_width'], m9['max_width']), '%s width (%s.W.1 / %s.W.2 maximum)' % (cn, cn, cn)))
    rw = float((template.get('ring') or {}).get('width', 10.0))
    if rw > ap['max_width'] + 1e-9 or rw < ap['min_width'] - 1e-9:
        out.append(_v('H5', 'ring.width', rw, '%g..%g' % (ap['min_width'], ap['max_width']), '%s ring width (%s.W.1 / %s.W.2 maximum)' % (rn, rn, rn)))
    return out


def _aux_unit_checks(phys, top):
    out = []
    cells = phys['cells']
    u = cells.get('%s_CTU_AUX' % top)
    if u is None:
        if bitbank.is_bit_bank(phys, top, 'CT_AUX'):
            for k, name, _ in bitbank.bits_of(phys, top, 'CT_AUX'):
                b = cells[name]
                names = {d['name'] for d in b['devices']}
                if not {'MSW', 'CP', 'RBN'} <= names or [s['name'] for s in b['subs']] != ['INV']:
                    out.append(_v('NI', name, sorted(names) + [s['name'] for s in b['subs']], 'MSW CP RBN + INV', 'single-ended bit cell contents'))
        return out
    names = {d['name'] for d in u['devices']}
    if not {'MSW', 'CP', 'RBN'} <= names or [s['name'] for s in u['subs']] != ['INV']:
        out.append(_v('NI', 'CTU_AUX', sorted(names) + [s['name'] for s in u['subs']], 'MSW CP RBN + INV', 'single-ended unit slice contents'))
    ct = cells.get('%s_CT_AUX' % top)
    if ct is not None and {s['cell'] for s in ct['subs']} != {'%s_CTU_AUX' % top}:
        out.append(_v('NI', 'CT_AUX', sorted({s['cell'] for s in ct['subs']}), '%s_CTU_AUX' % top, 'replicate bank of one unit cell'))
    return out


def _bounds_common(phys, top, names):
    """Leg-gap lower bounds of the blocks that hang between one pair of legs (names: stack-like items)."""
    from . import aux_bank
    cells = phys['cells']
    cn = lambda s: '%s_%s' % (top, s)
    low = {}
    if 'CT_MAIN' in names and cn('CTU_MAIN') in cells:
        low['H1 bank (CT_MAIN)'] = 2 * array.unit_inner(cells[cn('CTU_MAIN')])
    if 'CT_AUX' in names and cn('CTU_AUX') in cells:
        low['HA aux bank (CT_AUX)'] = aux_bank.min_leg_gap(cells[cn('CTU_AUX')])
    # per-bit CT_AUX (round 2): no bound (the single-ended array runs outward under / past its leg)
    for sfx in ('GM', 'GM_N', 'GM_P'):
        if sfx in names and cn(sfx) in cells:
            low['H2 pair (%s)' % sfx] = gm.pair_width(cells[cn(sfx)]) + 1.0
    for d in cells[top]['devices']:
        if d.get('fixed') and d['name'] in names:
            low['H1f fixed cap (%s)' % d['name']] = _fixed_cap_width(d)
    return {k: _r(v) for k, v in low.items()}


def _fixed_cap_width(d):
    """Leg gap a fixed capacitor between the legs needs: MIM body + tabs, or the turned MOM unit (passive.fixed_cap_mom)."""
    if wiring.channel([wiring.cap_role(d)], block='fixed cap'):
        return chan.fixed_cap_width(d)
    if d.get('cap') == 'mom':
        from .blocks.capunit import cap_unit_footprint
        w, h, _ = cap_unit_footprint('mom', d, {'PLUS': d['nodes']['p'], 'MINUS': d['nodes']['n'], 'BULK': d['nodes'].get('b')})
        return h + 1.0
    return d['wt'] + 3.52 + 2 * 0.84


def _bias_checks(phys, top, out_nets):
    out = []
    b = phys['cells'].get('%s_BIAS' % top)
    if b is None:
        return out
    mb = [d for d in b['devices'] if d['kind'] in ('nmos', 'pmos')]
    cb = [d for d in b['devices'] if d['kind'] == 'cap']
    if len(mb) != 1 or len(cb) != 1:
        out.append(_v('NI', 'BIAS', [d['name'] for d in b['devices']], 'one MOS + one MIM', 'current source cell'))
        return out
    mb, cb = mb[0], cb[0]
    sup = mb['nodes']['s']
    if cb['nodes']['p'] != mb['nodes']['d'] or cb['nodes']['n'] != sup or cb['nodes'].get('b', sup) != sup or mb['nodes']['b'] != sup:
        out.append(_v('NI', 'BIAS', 'CB %s / MB %s' % (cb['nodes'], mb['nodes']), 'CB.PLUS = MB.D, CB.MINUS = CB.BULK = MB.S = MB.B',
                      'BIAS layout'))
    for s in phys['cells'][top]['subs']:
        if s['cell'] == '%s_BIAS' % top and s['nodes'].get('OUT') not in out_nets:
            out.append(_v('NI', 'BIAS.OUT', s['nodes'].get('OUT'), sorted(out_nets), 'BIAS drives the tail N or the tank centre tap'))
    return out


def _src(path):
    try:
        return params.current().source_of(path)
    except KeyError:
        return None


def _resolve_gap(viol, low, req, D, w, margin, what='inductor.terminal_gap', flux_bound=True, grow=False, notes=None):
    """Leg gap: auto = largest lower bound + margin (Flux upper bound permitting); a number is used as given, except
    with ``grow`` (template ``leg_gap_grow``: the template number is a floor, not a --set value) when a per-bit bank's
    lower bound is above it: then the gap grows like auto (per-bit banks, bank_style replicate_mcap, the default of new
    projects, are wider than the replicate slices the number was set for)."""
    g_lo = max(low.values()) if low else 0.0
    g_hi = flux_gap_max(D, w) if flux_bound else None
    auto = req in (None, 'auto')
    bind0 = max(low, key=low.get) if low else ''
    if not auto and grow and float(req) < g_lo - 1e-9 and 'per bit' in bind0:
        if notes is not None:
            notes.append('leg gap %.3f below the %s lower bound %.3f: grown (leg_gap_grow)' % (float(req), max(low, key=low.get), g_lo))
        auto = True
    if auto:
        g = float(math.ceil(g_lo + margin - 1e-9))
        if g_hi is not None and g > g_hi + 1e-9 and g_lo <= g_hi + 1e-9:
            g = math.floor(g_hi / GRID + 1e-9) * GRID
    else:
        g = float(req)
    bind = max(low, key=low.get) if low else None
    if g < g_lo - 1e-9:
        viol.append(_v(bind.split()[0], what, _r(g), '>= %.3f' % g_lo,
                       'leg gap below the %s lower bound (bounds: %s)' % (bind, low)))
    if g_hi is not None and g > g_hi + 1e-9:
        viol.append(_v('H3', what, _r(g), '<= %.3f (D_in %g, w %g)' % (g_hi, D, w),
                       'Flux crossover room; lower bound is %.3f (%s); needs inner_diameter >= %.1f'
                       % (g_lo, bind, (g + w + 0.02) / FLUX_FACTOR)))
    return g, auto, bind, g_hi


@params.from_template(2)
def plan_aux(phys, rules, template):
    """Plan checks of floorplan_aux (Hegazi tail/top/voltage, Murphy NMOS). Returns (resolved, report)."""
    from . import tail as tail_mod
    top = phys['top']
    cells = phys['cells']
    cn = lambda s: '%s_%s' % (top, s)
    lim = rules.get('layout_limits', {})
    ind = dict(template.get('inductor') or {})
    viol = []
    top_c = cells[top]
    # ---- NI: structure
    if ind.get('model', 'differential_inductor') != 'differential_inductor' and not ind.get('flux_design'):
        viol.append(_v('NI', 'inductor.model', ind.get('model'), 'differential_inductor', 'tank coil'))
    if template.get('bank_style', 'replicate') != 'replicate':
        viol.append(_v('NI', 'bank_style', template.get('bank_style'), 'replicate', 'scaled/hybrid banks are reserved'))
    if template.get('gm_style', 'AB') not in ('AB', 'ABBA'):
        viol.append(_v('NI', 'gm_style', template.get('gm_style'), 'AB | ABBA', 'pair interdigitation style'))
    if template.get('sources'):
        viol.append(_v('NI', 'sources', sorted(template['sources']), 'none (BIAS module)', 'top-level source rows'))
    stack = list(template.get('stack') or [])
    for it in stack:
        if it not in AUX_STACK:
            viol.append(_v('NI', 'stack', it, '|'.join(AUX_STACK), 'unknown stack item'))
    if len(set(stack)) != len(stack):
        viol.append(_v('NI', 'stack', stack, 'each item once', 'duplicate stack items'))
    if 'CT_MAIN' not in stack or not ({'GM', 'GM_N'} & set(stack)):
        viol.append(_v('NI', 'stack', stack, 'CT_MAIN and GM', 'the floorplan hangs everything off the bank and the pair'))
    by_cell = {}
    for s in top_c['subs']:
        by_cell.setdefault(s['cell'][len(top) + 1:], []).append(s)
    aux = by_cell.get('CT_AUX', [])
    tails = by_cell.get('IND_TAIL', [])
    tt = template.get('tail') or {}
    if 'AUX_LEGS' in stack:
        if len(aux) != 2 or sorted(s['nodes'].get('P') for s in aux) != ['OUTN', 'OUTP']:
            viol.append(_v('NI', 'AUX_LEGS', [(s['name'], s['nodes'].get('P')) for s in aux], 'two CT_AUX, P = OUTP / OUTN',
                           'aux arrays hung on the legs'))
    elif aux:
        if not tails or len(aux) != 1:
            viol.append(_v('NI', 'CT_AUX', [s['name'] for s in aux], 'AUX_LEGS in the stack, or one CT_AUX on the tail node',
                           'aux array placement'))
        elif aux[0]['nodes'].get('P') != tails[0]['nodes'].get('P'):
            viol.append(_v('NI', 'CT_AUX.P', aux[0]['nodes'].get('P'), tails[0]['nodes'].get('P'), 'aux array hangs on the tail S lead'))
    inds = [s for s in top_c['subs'] if cells[s['cell']].get('black_box')]
    if sorted({s['cell'][len(top) + 1:] for s in inds}) not in (['IND_TANK'], ['IND_TAIL', 'IND_TANK']):
        viol.append(_v('NI', 'design', [s['name'] for s in inds], 'IND_TANK (+ IND_TAIL)', 'magnetic black boxes'))
    sides = list(tt.get('sides', ['L'])) if tt else []
    if tails:
        if not tt:
            viol.append(_v('NI', 'tail', None, 'a tail section', 'the graph has IND_TAIL'))
        elif len(sides) != len(tails) or len(set(sides)) != len(sides) or not set(sides) <= {'L', 'R'}:
            viol.append(_v('NI', 'tail.sides', sides, '%d of L | R' % len(tails), 'one coil per side'))
        dirs = ('in', 'up') if template.get('engine') == 'v2' else ('in',)      # up: round 2, coil below CT_AUX (engine v2)
        if tt and tt.get('direction', 'in') not in dirs:
            viol.append(_v('NI', 'tail.direction', tt.get('direction'), ' | '.join(dirs), 'lead direction (docs/LAYOUT.md comparison)'))
    ct_net = next((s['nodes'].get('CT') for s in top_c['subs'] if s['cell'] == cn('IND_TANK')), None)
    viol += _bias_checks(phys, top, {t['nodes'].get('N') for t in tails} | {ct_net})
    placed = {'IND_TANK', 'IND_TAIL', 'CT_MAIN', 'GM', 'GM_N', 'CT_AUX', 'BIAS', 'DECAP'}
    for s in top_c['subs']:
        if s['cell'][len(top) + 1:] not in placed:
            viol.append(_v('NI', 'design', s['name'], sorted(placed), 'top-level module not drawn by floorplan_aux'))
    for d in top_c['devices']:
        if not d.get('fixed'):
            viol.append(_v('NI', 'design', d['name'], 'fixed caps only', 'top-level device not drawn by floorplan_aux'))
        elif 'FIXED_CAPS' not in stack:
            viol.append(_v('NI', 'stack', d['name'], 'FIXED_CAPS in the stack', 'fixed capacitor without a place'))
    viol += _module_checks(phys, top) + _aux_unit_checks(phys, top)
    # ---- H6 / H5 / T1
    dom, src = domain(phys, rules)
    viol += _domain_checks(phys, dom, src)
    D, w, n = float(ind.get('inner_diameter', 170.0)), float(ind.get('width', 9.0)), int(ind.get('turns', 1))
    widths = [('inductor.width', w)]
    rep_tail = {}
    warnings = []
    if tails and tt:
        p = dict(tt.get('inductor') or {})
        wt_, nt = float(p.get('width', 6.0)), p.get('turns', 1)
        widths.append(('tail.inductor.width', wt_))
        if p.get('model', 'octagonal_inductor') not in ('octagonal_inductor', 'differential_inductor') and not p.get('flux_design'):
            viol.append(_v('T1', 'tail.inductor.model', p.get('model'), 'octagonal_inductor | differential_inductor (explicit '
                           'design, G45)', 'tail coil model'))
        if nt != 'auto' and int(nt) < 1:
            viol.append(_v('T1', 'tail.inductor.turns', nt, '>= 1 | auto', 'tail coil turns'))
        lg = tail_mod.graph_inductance(phys, 'IND_TAIL')
        if not p.get('flux_design') and (p.get('inner_diameter', 'auto') == 'auto' or nt == 'auto'):
            if not lg:
                viol.append(_v('T1', 'IND_TAIL', lg, 'an ideal LT in the packaged subcircuit', 'inner_diameter / turns auto need the graph L'))
            elif nt == 'auto' or int(nt) >= 1:
                ls = float(params.get('tail.l_scale'))
                sp = float(p.get('spacing', 3.0))
                if nt == 'auto':
                    n_a, d_t, _l = tail_mod.size_coil(lg, wt_, sp, 'auto', ls, float(params.get('tail.d_min')),
                                                      float(params.get('tail.l_tol')), int(params.get('tail.n_max')),
                                                      p.get('inner_diameter', 'auto'))
                    rep_tail = {'turns': n_a}
                else:
                    d_t = tail_mod.tail_diameter(lg * ls, wt_, int(nt), sp)
                lo, hi = 20.0, 400.0
                if nt != 'auto' and (d_t <= lo + 1 or d_t >= hi - 1):
                    viol.append(_v('T1', 'IND_TAIL', '%.1f pH x %.2f' % (lg * 1e12, ls), 'D_in %g..%g um' % (lo, hi),
                                   'LT outside the 1-turn octagon sizing range'))
                calibration = (rules.get('layout_limits') or {}).get('tail_diameter_calibrated_um')
                if calibration and nt != 'auto' and not calibration[0] <= d_t <= calibration[1]:
                    warnings.append('T1: tail inner diameter %.0f um outside the calibrated range %g..%g um'
                                    % ((d_t,) + tuple(calibration)))
                rep_tail = dict(rep_tail, inner_diameter=d_t, L_graph_pH=round(lg * 1e12, 2), l_scale=ls)
    viol += _width_checks(rules, template, widths)
    if n < 1:
        viol.append(_v('NI', 'inductor.turns', n, '>= 1', 'winding turns'))
    if viol:
        raise LayoutCheckError(viol)
    names = set(stack) | ({'CT_AUX'} if aux else set()) | {d['name'] for d in top_c['devices'] if d.get('fixed')}
    low = _bounds_common(phys, top, names)
    g, auto, bind, g_hi = _resolve_gap(viol, low, ind.get('terminal_gap', 'auto'), D, w, float(lim.get('leg_gap_margin', 2.0)),
                                       grow=bool(template.get('leg_gap_grow')) and _src('magnetic.*.leg_gap') != '--set',
                                       notes=warnings)
    if viol:
        raise LayoutCheckError(viol)
    tlim = {k: float(params.get('tail.' + k)) for k in TAIL_DEFAULTS}      # registry (template alias tail.<k>)
    rep = {'leg_gap': {'value': _r(g), 'auto': auto, 'lower_bounds': low, 'binding': bind, 'upper_bound_flux': g_hi},
           'leg_width': {'value': w, 'auto': False, 'coil_width': w}, 'domain_source': src, 'warnings': warnings,
           'tail': dict(rep_tail, limits=tlim) if tails else None}
    return {'terminal_gap': _r(g), 'leg_width': w}, rep


def _boxes_gap(a, b):
    """Edge-to-edge distance of two boxes (0 when they overlap)."""
    dx = max(b[0] - a[2], a[0] - b[2], 0.0)
    dy = max(b[1] - a[3], a[1] - b[3], 0.0)
    return math.hypot(dx, dy)


def placement_aux(ctx, top, tails, legs, rep):
    """T2 / T3 after placement (still before any Cadence call): tail coil body vs legs / pair / banks, coupling."""
    lim = (rep.get('tail') or {}).get('limits') or TAIL_DEFAULTS
    viol = []
    blocks = [(i.name, i.bbox()) for i in top.insts
              if i.master.name.split(ctx.top + '_', 1)[-1] in ('CT_MAIN', 'CT_AUX', 'GM', 'GM_N')]
    blocks += [('leg %s' % k, b) for k, b in legs]
    out = []
    for t in tails:
        cx, cy = t['center']
        E = t['Et']
        body = (cx - E, cy - E, cx + E, cy + E)
        for name, b in blocks:
            if name == t.get('aux_name'):
                continue
            d = _boxes_gap(body, b)
            out.append((t['instance'], name, _r(d, 2)))
            if d < lim['min_clear'] - 1e-6:
                viol.append(_v('T2', '%s vs %s' % (t['instance'], name), _r(d, 2), '>= %g' % lim['min_clear'],
                               'tail coil body clearance (edge to edge, um)'))
        k = t.get('coupling') or {}
        if abs(k.get('k', 0.0)) > lim['k_max'] + 1e-12:
            viol.append(_v('T3', t['instance'], k.get('k'), '|k| <= %g' % lim['k_max'], 'tank-tail differential coupling (filament estimate)'))
        if abs(k.get('k_cm', 0.0)) > lim['k_cm_max'] + 1e-12:
            viol.append(_v('T3', t['instance'], k.get('k_cm'), '|k_cm| <= %g' % lim['k_cm_max'], 'tank CM - tail coupling (filament estimate)'))
    rep['tail_clearance'] = out
    if viol:
        raise LayoutCheckError(viol)
    return out


@params.from_template(2)
def plan_xfmr(phys, rules, template):
    """Plan checks of xfmr (Murphy CMOS, Du): structure, model domain, widths, and HX: the transformer leg gap must hold
    every block hung on the legs (bank / aux bank / fixed caps / side pair / split caps). Returns (resolved, report)."""
    top = phys['top']
    cells = phys['cells']
    t = template.get('transformer') or {}
    viol = []
    top_c = cells[top]
    if t.get('model', 'coplanar_transformer') != 'coplanar_transformer' and not t.get('flux_design'):
        viol.append(_v('NI', 'transformer.model', t.get('model'), 'coplanar_transformer', 'transformer model'))
    if t.get('winding_style', 'symmetric_interwoven') != 'symmetric_interwoven':
        viol.append(_v('NI', 'transformer.winding_style', t.get('winding_style'), 'symmetric_interwoven',
                       'port sides / polarity are verified for this style only'))
    wp, ws = float(t.get('primary_width', 8.0)), float(t.get('secondary_width', 8.0))
    if abs(wp - ws) > 1e-9:
        viol.append(_v('NI', 'transformer.primary_width/secondary_width', '%g / %g' % (wp, ws), 'equal',
                       'both windings share the leg geometry'))
    if not (t.get('primary_center_tap', True) and t.get('secondary_center_tap', True)):
        viol.append(_v('NI', 'transformer.center_taps', '%s / %s' % (t.get('primary_center_tap'), t.get('secondary_center_tap')),
                       'both on', 'one black-box port per tap'))
    ports = t.get('ports') or {}
    if sorted(ports) != ['P1', 'P2', 'PCT', 'S1', 'S2', 'SCT']:
        viol.append(_v('NI', 'transformer.ports', sorted(ports), 'P1 P2 PCT S1 S2 SCT', 'Flux pin map'))
    if template.get('bank_style', 'replicate') != 'replicate':
        viol.append(_v('NI', 'bank_style', template.get('bank_style'), 'replicate', 'scaled/hybrid banks are reserved'))
    if template.get('gm_style', 'AB') not in ('AB', 'ABBA'):
        viol.append(_v('NI', 'gm_style', template.get('gm_style'), 'AB | ABBA', 'pair interdigitation style'))
    tap = (template.get('tap_link') or {'kind': 'tie'})
    if tap.get('kind') not in ('tie', 'res'):
        viol.append(_v('NI', 'tap_link.kind', tap.get('kind'), 'tie | res', 'tap link'))
    elif tap['kind'] == 'res' and not any(d['name'] == tap.get('res') and d['kind'] == 'res' for d in top_c['devices']):
        viol.append(_v('NI', 'tap_link.res', tap.get('res'), 'a top-level resistor', 'tap resistor'))
    inds = [s for s in top_c['subs'] if cells[s['cell']].get('black_box')]
    if [s['cell'][len(top) + 1:] for s in inds] != ['IND_XFMR']:
        viol.append(_v('NI', 'design', [s['name'] for s in inds], 'one IND_XFMR', 'magnetic black boxes'))
    sides = template.get('sides') or {}
    if sorted(sides) != ['P', 'S']:
        viol.append(_v('NI', 'sides', sorted(sides), 'P, S', 'one side per winding'))
    placed = {s['name'] for s in inds} | {'DECAP'} | set((template.get('cores') or {}).values())
    hung = {'P': set(), 'S': set()}
    known = ('spacer', 'tap_res', 'array', 'aux', 'caps', 'split_caps', 'gm')
    for w, items in sides.items():
        for it in items:
            key = [k for k in known if k in it]
            if len(key) != 1:
                viol.append(_v('NI', 'sides.%s' % w, it, '|'.join(known), 'unknown side item'))
                continue
            v = it[key[0]]
            names = v if isinstance(v, list) else [v]
            if key[0] in ('array', 'aux', 'caps', 'split_caps', 'gm'):
                placed.update(names)
                hung[w].update({'array': ['CT_MAIN'], 'aux': ['CT_AUX'], 'gm': names}.get(key[0], []))
                if key[0] in ('caps',):
                    hung[w].update(names)
                if key[0] == 'split_caps':
                    hung[w].update('split:' + n for n in names)
            elif key[0] == 'tap_res':
                placed.add(v)
    for s in top_c['subs']:
        if s['name'] not in placed:
            viol.append(_v('NI', 'design', s['name'], 'a side item, core or DECAP', 'top-level module not placed by the template'))
    for d in top_c['devices']:
        if d['name'] not in placed:
            viol.append(_v('NI', 'design', d['name'], 'a side item or the tap resistor', 'top-level device not placed by the template'))
    for where, name in (template.get('cores') or {}).items():
        if where not in ('left', 'right'):
            viol.append(_v('NI', 'cores', where, 'left | right', 'core placement'))
        if '%s_%s' % (top, name) not in cells:
            viol.append(_v('NI', 'cores.%s' % where, name, 'a pair cell', 'core not in the design'))
    viol += _module_checks(phys, top, any_drains=True) + _aux_unit_checks(phys, top)
    dom, src = domain(phys, rules)
    viol += _domain_checks(phys, dom, src)
    viol += _width_checks(rules, template, [('transformer.primary_width', wp), ('transformer.secondary_width', ws)])
    if viol:
        raise LayoutCheckError(viol)
    # ---- HX: legs vs SCA (and everything else hung between them)
    lim = rules.get('layout_limits', {})
    lows = {}
    for w in ('P', 'S'):
        names = {n for n in hung[w] if not n.startswith('split:')}
        lo = _bounds_common(phys, top, names)
        for n in hung[w]:
            if n.startswith('split:'):
                d = next((x for x in top_c['devices'] if x['name'] == n[6:]), None)
                if d is None:               # MOM design: one device per cross cap (no X_R half)
                    continue
                if d.get('cap') == 'mom':
                    # blocks.SplitCap group mode: the turned unit 1.5 from its leg, its MINUS line 1 um past it
                    from .blocks.capunit import cap_unit_footprint
                    h = cap_unit_footprint('mom', d, {'PLUS': 'P', 'MINUS': 'M', 'BULK': 'VSS'})[1]
                    lo['H1s split cap (%s)' % d['name']] = _r(2 * (1.5 + h + 1.0 + params.get('xfmr.split_cap_line_width') + 0.5))
                    continue
                # one MIM per leg, MINUS frames towards the axis: 2 x (0.84 + wt + 3.52 + 1.66 frame) + 2 x 0.4 (DRC)
                lo['H1s split cap (%s)' % d['name']] = _r(2 * (0.84 + d['wt'] + 6.02) + 0.8)
        lows.update({'%s side: %s' % (w, k): v for k, v in lo.items()})
    req = t.get('terminal_gap', 40.0)
    g_lo = max(lows.values()) if lows else 0.0
    bind = max(lows, key=lows.get) if lows else None
    auto = req in (None, 'auto')
    warnings = []
    # leg_gap_grow (template): the template number is a floor, grown like auto when a per-bit bank needs more (the
    # replicate_mcap default); a --set value is never grown (as plan_aux)
    grow = bool(template.get('leg_gap_grow')) and '--set' not in (_src('magnetic.*.leg_gap'), _src('transformer.terminal_gap'))
    if not auto and grow and float(req) < g_lo - 1e-9 and 'per bit' in (bind or ''):
        warnings.append('leg gap %.3f below the %s lower bound %.3f: grown (leg_gap_grow)' % (float(req), bind, g_lo))
        auto = True
    if auto:
        g = float(math.ceil(g_lo + float(lim.get('leg_gap_margin', 2.0)) - 1e-9))
    else:
        g = float(req)
    if g < g_lo - 1e-9:
        viol.append(_v('HX', 'transformer.terminal_gap', _r(g), '>= %.3f' % g_lo,
                       'transformer leg gap below the widest block between the legs (%s; bounds %s)' % (bind, lows)))
        raise LayoutCheckError(viol)
    rep = {'leg_gap': {'value': _r(g), 'auto': auto, 'lower_bounds': lows, 'binding': bind,
                       'upper_bound_flux': 'Flux coplanar_transformer check'},
           'leg_width': {'value': wp, 'auto': False, 'coil_width': wp}, 'domain_source': src, 'warnings': warnings}
    return {'terminal_gap': _r(g), 'leg_width': wp}, rep
