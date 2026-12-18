"""Module-level evaluation (layout api 1.5): the gm pairs, the switched-capacitor array and the head current source of
a class_b / cmos layout built and checked on their own, with small per-module objectives that the top-level evaluate
recomputes on the full extraction with the same function (``objectives``), so the two differ only by the routing
context of the top cell.

Test cells (only in module jobs; the top layout is unchanged):
  * gm      ``<TOP>_MOD_GM``     -- GM_P and GM_N where the top places them, their drain bars joined on M9 as the top
                                    legs join them; pins OUTP OUTN SP VDD VSS (the top nets)
  * array   ``<TOP>_MOD_ARRAY``  -- CT_MAIN (with CTB<k>_MAIN, INV*) where the top places it; pins = its top nets
  * source  ``<TOP>_MOD_SOURCE`` -- the MBP source row drawn in one piece (the top splits it beside the legs)
The test cells keep the top's instance names and net names, so a terminal is spelled the same in the module and in the
top extraction (``GM_N/MN1.D``, ``CT_MAIN/IB3/CP.MINUS``, ``MBP_0.D``). LVS source: the official CDL
(vco_studio.lvs_cdl) + one wrapper subckt made of the top subckt's own instance lines.

Objectives (:func:`objectives`, one function for both sides):
  * R on tank / bank nets: rcannot summary ``R_access`` (terminal <-> every other terminal of the net merged); m copies
    of one capacitor in parallel;
  * R on DC / bias nets: rcannot ``values --r-path NET=A>B`` (rcheck.dc_path_r): A = the terminals of the net outside
    the module that are ports or high-current (rules dc_terminal_regex) -- the module pin in the test cell, the other
    end of the current path in the top --, B = the module's own terminals;
  * C_drain: C of the drain net whose node lies in the module's box (rcannot hotspots, 2 um bins; nodes without
    coordinates shared in proportion), the box being the gm instance box (same coordinates in both cells);
  * array.C.b<k>: on-state differential C of bit k = series of the two sides, each the PDK model C of its capacitor(s)
    (fabrication.mom_c / MIM area + perimeter) + the extracted coupling between its bottom net and the tank net.
"""
import copy
import json
import math
import re
import subprocess
from pathlib import Path

from . import packreg as _packreg
from . import params as _params

SCHEMA_MODULES = 'vco.layout.modules.v1'
SCHEMA_EVALUATE = 'vco.layout.module_evaluate.v1'
# (family, variant) with the module API: live view of the installed layout packs' ``modules`` (api 1.28; class_b.layout
# declares cmos). Without the pack the structure is simply not supported.
SUPPORTED = _packreg.ModuleSupport()
NAMES = ('gm', 'array', 'source', 'decap', 'fixed_cap')
STANDALONE = ('gm', 'array', 'source')
EVAL_METRICS = ('lvs', 'rcx')
# module -> (params() tree blocks it owns, shared parameters of other blocks that move its geometry)
PARAM_BLOCKS = {
    'gm': (('gm',), ('magnetic.*.leg_gap', 'magnetic.*.leg_width')),
    'array': (('sca',), ('magnetic.*.leg_gap', 'magnetic.*.leg_width')),
    'source': (('source_row',), ()),
    'decap': (('decap',), ()),
    'fixed_cap': (('fixed_cap',), ()),
}
C_BIN_UM = 2.0


class ModuleError(ValueError):
    pass


def supported(family, variant):
    return (family, variant) in _packreg.module_support()


# ----------------------------------------------------------------------------------------------- module layout
def _top_phys(ctx):
    return ctx.phys['cells'][ctx.phys['top']]


def instances(ctx, name):
    """Top instance / device names of a module."""
    t = _top_phys(ctx)
    subs = {s['name']: s for s in t['subs']}
    if name == 'gm':
        return [n for n in ('GM_P', 'GM_N', 'GM') if n in subs]
    if name == 'array':
        return [n for n in subs if subs[n]['cell'] == ctx.cellname('CT_MAIN')]
    if name == 'source':
        return [d['name'] for d in t['devices'] if d['kind'] in ('nmos', 'pmos')]
    if name == 'decap':
        return [n for n in subs if subs[n]['cell'] == ctx.cellname('DECAP')]
    if name == 'fixed_cap':
        return [d['name'] for d in t['devices'] if d.get('fixed')]
    raise ModuleError('unknown module %r (use %s)' % (name, list(NAMES)))


def cells(ctx, name):
    """Cells of a module (the cell of each instance and every cell below it)."""
    t = _top_phys(ctx)
    subs = {s['name']: s for s in t['subs']}
    out = []

    def walk(c):
        for s in ctx.phys['cells'][c]['subs']:
            walk(s['cell'])
        if c not in out:
            out.append(c)
    for i in instances(ctx, name):
        if i in subs:
            walk(subs[i]['cell'])
    return out


def test_cell_name(ctx, name):
    return ctx.cellname('MOD_' + name.upper())


def _subckt_lines(cdl_text, subckt):
    """Instance lines (continuations joined) of one subckt of a CDL text."""
    lines, cur, inside = [], None, False
    for raw in cdl_text.splitlines():
        s = raw.strip()
        if s.upper().startswith('.SUBCKT'):
            inside = len(s.split()) > 1 and s.split()[1] == subckt
            continue
        if not inside:
            continue
        if s.upper().startswith('.ENDS'):
            break
        if s.startswith('+') and cur is not None:
            lines[-1] += ' ' + s[1:].strip()
            continue
        if s and not s.startswith('*'):
            lines.append(s)
            cur = s
    return lines


def wrapper_subckt(cdl_text, top_subckt, cell_name, insts, ports):
    """``.SUBCKT <test cell> <ports>`` made of the top subckt's lines of these instances (X<name> ...)."""
    want = {('X' + i).upper() for i in insts}
    body = [l for l in _subckt_lines(cdl_text, top_subckt) if l.split()[0].upper() in want]
    if len(body) != len(want):
        raise ModuleError('LVS source: %d of the instances %s found in subckt %s' % (len(body), sorted(insts), top_subckt))
    return '\n.SUBCKT %s %s\n%s\n.ENDS\n' % (cell_name, ' '.join(ports), '\n'.join(body))


def build_test_cell(ctx, top, name):
    """The test cell of a standalone module, registered in ctx.cells and ctx.phys (so the LVS / xRC helpers see an
    ordinary cell). Returns {cell, insts, ports, cells}."""
    from .geom import Cell
    if name not in STANDALONE:
        raise ModuleError('module %s has no standalone evaluation (standalone: %s)' % (name, list(STANDALONE)))
    tname = test_cell_name(ctx, name)
    t = _top_phys(ctx)
    insts = instances(ctx, name)
    if not insts:
        raise ModuleError('module %s: no instance in %s' % (name, ctx.phys['top']))
    w = Cell(tname, ctx.rules)
    pins = {}
    entry = {'ports': [], 'devices': [], 'subs': [], 'kind': 'module_test', 'source': 'MOD_' + name.upper()}
    if name == 'source':
        from . import blocks
        devs = {d['name']: d for d in t['devices']}
        with _params.active(ctx.params):
            for k, inst in enumerate(insts):
                d = devs[inst]
                fc = blocks.SourceRow(inst, x0=0.0, y0=-40.0 * k).build(ctx)
                w.merge(fc)
                for p, (lay, b) in fc.ports.items():
                    pins.setdefault(d['nodes'][p.lower()], (lay, b))
                entry['devices'].append(copy.deepcopy(d))
    else:
        subs = {s['name']: s for s in t['subs']}
        placed = {i.name: i for i in top.insts}
        by_net = {}
        for inst in insts:
            ti = placed.get(inst)
            if ti is None:
                raise ModuleError('module %s: instance %s not drawn in the top cell' % (name, inst))
            wi = w.inst(inst, ti.master, ti.x, ti.y, ti.orient)
            sub = subs[inst]
            for port, net in sub['nodes'].items():
                if port in ti.master.ports:
                    lay, b = wi.term(port)
                    by_net.setdefault(net, []).append((lay, b))
            entry['subs'].append(copy.deepcopy(sub))
        for net, shapes in by_net.items():
            pins[net] = shapes[0]
            if len(shapes) > 1:
                # the top joins these ports (gm drains: the M9 legs): one strap over the union, same layer
                lays = {l for l, _ in shapes}
                if len(lays) != 1:
                    raise ModuleError('module %s: net %s ports on layers %s' % (name, net, sorted(lays)))
                bb = (min(b[0] for _, b in shapes), min(b[1] for _, b in shapes), max(b[2] for _, b in shapes),
                      max(b[3] for _, b in shapes))
                if max(b[0] for _, b in shapes) >= min(b[2] for _, b in shapes):
                    raise ModuleError('module %s: net %s ports do not overlap in x' % (name, net))
                x0, x1 = max(b[0] for _, b in shapes), min(b[2] for _, b in shapes)
                w.rect(shapes[0][0], (x0, bb[1], x1, bb[3]))
    for net, (lay, b) in sorted(pins.items()):
        w.pin(net, lay, b)
    entry['ports'] = sorted(pins)
    ctx.cells[tname] = w
    ctx.phys['cells'][tname] = entry
    return {'cell': w, 'insts': insts, 'ports': entry['ports'], 'cells': cells(ctx, name), 'name': tname}


def subtree(phys, root):
    out = []

    def walk(c):
        for s in phys['cells'][c]['subs']:
            walk(s['cell'])
        if c not in out:
            out.append(c)
    walk(root)
    return out


def geom_hash(cell):
    import hashlib
    from . import skill
    return hashlib.sha256(skill.script('LIBX', '/x/oa/LIBX', cell, replace=True).encode()).hexdigest()


# ----------------------------------------------------------------------------------------------- parameters
def array_geometry(ctx):
    """Geometry of the array module from the build report (api 1.6): {array {W_um, H_um, fits_between_legs, leg_gap_um,
    leg_gap_to_fit_um, switch_orient, switch_arrange, switch_cols}, bits {B<k>: {height_um, switch {orient, rows, cols,
    copies, w, h, copy_w, copy_h, nf}, caps {rows, cols}}}, cap_columns}; None for a bank without the per-bit report."""
    rep = (ctx.report.get('modules') or {}).get('CT_MAIN') or {}
    if not rep.get('array'):
        return None
    return {'array': rep['array'], 'cap_columns': rep.get('cap_columns'),
            'bits': {k: {'height_um': v.get('height_um'), 'switch': v.get('switch'), 'caps': v.get('caps')}
                     for k, v in sorted((rep.get('bits') or {}).items())}}


def conditional_domains(ctx):
    """Parameters that only act on a derived design (api 1.6.1): {registry path: {requires, requires_met,
    requires_example, requires_note}}.

    ``requires``: {path: "<op> <value>"} (all must hold; op one of <=, <, >=, >, ==, !=; a ``design.*`` path is a design
    override, any other a registry parameter); ``requires_met``: this build satisfies it; ``requires_example``: the
    smallest override set (merged into the request) that satisfies it, used by the effective probe; ``requires_note``:
    the reason in words. ``sca.*.switch_arrange`` arranges the m copies of a bit switch: the default design has m = 1
    (one copy, nothing to arrange) until ``design.switch_unit.nf_max`` is below the widest bit switch nf (the switch
    is split into copies of nf / k fingers); ``sca.*.switch_cols`` acts in addition only with switch_arrange = grid. A
    MIM bank refuses a non-default arrangement or orientation: ``design.capacitor == mom`` is added (switch_orient
    too). Single-ended banks: none (no design key makes them act)."""
    rep = (ctx.report.get('modules') or {}).get('CT_MAIN') or {}
    bits = rep.get('bits') or {}
    sws = [b.get('switch') or {} for b in bits.values()]
    if not rep.get('array') or not sws or any(not w.get('nf') for w in sws):
        return {}
    if rep.get('single_ended'):         # copies arrangement: differential banks only (no design key changes that)
        return {}
    copies = max(int(w.get('copies') or 1) for w in sws)
    nf = max(int(w['nf']) for w in sws)
    arrange = rep['array'].get('switch_arrange')
    if copies > 1:
        des, ex, why = {}, {}, 'the design already splits a bit switch into %d copies' % copies
    elif nf >= 2:
        des = {'design.switch_unit.nf_max': '<= %d' % (nf - 1)}
        ex = {'design.switch_unit.nf_max': max(1, nf // 2)}
        why = ('acts only on a split bank switch (m > 1 copies): the widest bit switch has nf = %d in one copy, '
               'design.switch_unit.nf_max <= %d splits it' % (nf, nf - 1))
    else:
        return {}
    if rep.get('capacitor_kind', 'mom') != 'mom':      # a MIM bank refuses any non-default arrangement
        des['design.capacitor'] = '== mom'
        ex['design.capacitor'] = 'mom'
        why += '; implemented for MOM banks only (this bank: %s)' % rep.get('capacitor_kind')
    met = copies > 1 and 'design.capacitor' not in des
    out = {'sca.*.switch_arrange': {'requires': dict(des), 'requires_met': met, 'requires_example': dict(ex),
                                    'requires_note': 'arrangement of the copies of a bit switch: ' + why}}
    out['sca.*.switch_cols'] = {
        'requires': dict(des, **{'sca.*.switch_arrange': '== grid'}), 'requires_met': met and arrange == 'grid',
        'requires_example': dict(ex, **{'sca.*.switch_arrange': 'grid'}),
        'requires_note': 'columns of the switch copies, read only with sca.*.switch_arrange = grid; ' + why}
    if not des:                         # already split: switch_arrange acts unconditionally
        del out['sca.*.switch_arrange']
    if rep.get('capacitor_kind', 'mom') != 'mom':      # the switch orientation too
        out['sca.*.switch_orient'] = {
            'requires': {'design.capacitor': '== mom'}, 'requires_met': False, 'requires_example': {'design.capacitor': 'mom'},
            'requires_note': 'switch orientation other than vertical: implemented for MOM banks only (this bank: %s)'
                             % rep.get('capacitor_kind')}
    return out


def owns(name, path):
    """True when an override path belongs to a module (its blocks or its shared parameters)."""
    blocks_, shared = PARAM_BLOCKS[name]
    q = _params.resolve(path) or path
    for p in (path, q):
        if p in shared or p.split('.', 1)[0] in blocks_:
            return True
    return False


def scope_violations(name, violations, message=None):
    """Violations of a module_evaluate (api 1.5.1) with ``scope``: ``module`` = a range / constraint violation (rule
    P) of a parameter the module owns, or its test cell; ``context`` = everything the top build reports (placement,
    routing L3, route_r, P of other blocks). The test cell is cut from the top build, so a refused top plan stops the
    module too, but it is not a property of the module's own geometry. ``message`` (no violation list, e.g. a
    generator refusal): one entry rule ``build``, scope ``context``."""
    out = []
    for v in violations or []:
        v = dict(v)
        where = str(v.get('where') or '')
        v['scope'] = 'module' if v.get('rule') == 'P' and where and owns(name, where) else 'context'
        out.append(v)
    if not out and message:
        out.append({'rule': 'build', 'where': None, 'text': message, 'scope': 'context'})
    return out


def error_scope(violations):
    """'module' when a module violation is listed, else 'context' when any is, else None."""
    sc = {v.get('scope') for v in violations or []}
    return 'module' if 'module' in sc else ('context' if sc else None)


COND_FIELDS = ('requires', 'requires_met', 'requires_example', 'requires_note', 'probe_under')


def param_rows(tree, name):
    """[{path, value, value_snapped, step, effective, range, unit}] of a module from a params() tree (effective from a
    probed tree; value = as requested, value_snapped = drawn, step = legal step, api 1.5.1)."""
    blocks_, shared = PARAM_BLOCKS[name]
    rows = []
    for m, node in (tree.get('modules') or {}).items():
        for pname, row in node['params'].items():
            path = '%s.%s' % (m, pname)
            if m in blocks_ or path in shared:
                rows.append({'path': path, 'value': row.get('value'), 'value_snapped': row.get('value_snapped', row.get('value')),
                             'step': row.get('step'), 'effective': row.get('effective'),
                             'range': row.get('range'), 'unit': row.get('unit'), 'used': row.get('used'),
                             'tunable': row.get('tunable', True)})
                for k in COND_FIELDS:
                    if k in row:
                        rows[-1][k] = row[k]
    return rows


# ----------------------------------------------------------------------------------------------- metric definitions
def _m(key, desc, unit, kind, net, terms, sense, target, ref=None, basis=None):
    out = {'key': key, 'desc': desc, 'unit': unit, 'kind': kind, 'where': {'net': net, 'terminals': list(terms)},
           'sense': sense, 'target': target}
    if ref is not None:
        out['ref'] = ref
    if basis is not None:
        out['target_basis'] = basis
    return out


def _ref(method, frm, module, top, comparable, note=None):
    """``ref`` of a metric (api 1.5.1): how it is computed and between which end points, in the module's test cell and
    in the top extraction. comparable: same (one geometry, same end points), approx (same end points, the top net has
    more branches), no (other end point: the module value starts at a test-cell pin)."""
    r = {'method': method, 'from': frm, 'to': {'module': module, 'top': top}, 'comparable': comparable}
    if note:
        r['note'] = note
    return r


METHODS = {
    'R_access': 'rcannot summary R_access: terminal <-> every other terminal of the net merged (one number per '
                'terminal; m copies of one capacitor in parallel)',
    'r_path': 'rcannot values --r-path NET=A>B: path R between group A (ports / high-current terminals of the net '
              'outside the module) and group B (the module terminals), other terminals floating',
    'difference': '|R_access(device 1) - R_access(device 2)|',
    'c_box': 'C of the net nodes inside the instance box (rcannot hotspots, 2 um bins; nodes without coordinates '
             'shared in proportion)',
    'c_model_coupling': 'series of both sides, each = PDK model C + extracted coupling bottom net <-> tank net (no AC run)',
    'ratio': 'max over k >= 1 of |C.b<k> / (2^k C.b0) - 1|',
}


def _gm_sides(ctx):
    t = _top_phys(ctx)
    subs = {s['name']: s for s in t['subs']}
    out = []
    for inst in instances(ctx, 'gm'):
        sub = subs[inst]
        cp = ctx.phys['cells'][sub['cell']]
        devs = [d for d in cp['devices'] if d['kind'] in ('nmos', 'pmos')]
        side = 'N' if all(d['kind'] == 'nmos' for d in devs) else ('P' if all(d['kind'] == 'pmos' for d in devs) else inst)
        node = lambda local: sub['nodes'].get(local, local)
        out.append({'inst': inst, 'side': side, 'devs': [d['name'] for d in devs],
                    'drain_nets': sorted({node(d['nodes']['d']) for d in devs}),
                    'gate_nets': sorted({node(d['nodes']['g']) for d in devs}),
                    'source_net': node(devs[0]['nodes']['s'])})
    return out


def _bits(ctx):
    """[(k, path 'CT_MAIN/IB<k>', bit cell)] of the array."""
    out = []
    subs = {s['name']: s for s in _top_phys(ctx)['subs']}
    for inst in instances(ctx, 'array'):
        c = ctx.phys['cells'][subs[inst]['cell']]
        for s in c['subs']:
            m = re.search(r'CTB(\d+)', s['cell'])
            if m:
                out.append((int(m.group(1)), '%s/%s' % (inst, s['name']), s['cell']))
    return sorted(out)


def _bank_cap(ctx, path, dev):
    from . import rcheck
    return rcheck._cap_of(ctx.phys, ctx.rules, '%s/%s.PLUS' % (path, dev))


def _bank_budget(ctx, cside, lim):
    """|X| / q_min of one bank side (all copies) at r_limits f0_hz: the R that alone keeps the branch Q at q_min."""
    f, q = lim.get('f0_hz'), lim.get('q_min')
    if not cside or not f or not q:
        return None
    return round(1.0 / (2 * math.pi * float(f) * cside) / float(q), 4)


def definitions(ctx, name):
    """Metric definitions of a module (names, units, where, sense, reference target, api 1.5.1: ``ref`` = end points
    and method, ``target_basis`` = where the target comes from and which design it applies to)."""
    lim = ctx.rules['r_limits']
    pair_dr = _params.REGISTRY['assembly.pair_max_dr'].default if 'assembly.pair_max_dr' in _params.REGISTRY else 0.05
    try:
        pair_dr = ctx.params.values.get('assembly.pair_max_dr', pair_dr)
    except AttributeError:
        pass
    B_mos = {'rule': 'r_limits.mos_r_access_max', 'applies_to': 'any design (absolute; includes the pcell-internal '
             'poly / diffusion R that xRC -rcc extracts)'}
    B_dc = {'rule': 'r_limits.dc_r_max', 'applies_to': 'any design: I x R budget of a DC path (20 mA x 1 ohm = 20 mV) '
            'of the top; the module value starts at a test-cell pin and is not that path'}
    B_dr = {'rule': 'assembly.pair_max_dr', 'applies_to': 'any design (pair symmetry, rc-annot section 5)'}
    B_none = {'rule': None, 'applies_to': 'no reference value: compare against the baseline'}
    out = []
    if name == 'gm':
        for g in _gm_sides(ctx):
            p, s = g['inst'] + '/', 'gm.%s.' % g['side']
            D = [p + d + '.D' for d in g['devs']]
            G = [p + d + '.G' for d in g['devs']]
            S = [p + d + '.S' for d in g['devs']]
            dn = ','.join(g['drain_nets'])
            gn = ','.join(g['gate_nets'])
            sn = g['source_net']
            src_top = ('the MBP drains (current source) on %s' % sn) if sn not in ('VSS', 'VDD') else ('the %s port' % sn)
            ra = lambda net, what: _ref('R_access', 'each %s terminal of the pair (%s)' % (what, ', '.join(D if what == 'drain' else G)),
                                        'every other terminal of %s inside the test cell merged (the other pair, the '
                                        'M9 joins, the %s pins)' % (net, net),
                                        'every other terminal of %s in the top merged (legs, coil pins, array, C0)' % net,
                                        'approx', 'same end point; the top net has more branches (measured within 0.03 ohm)')
            out += [_m(s + 'R_drain_max', 'largest drain R_access of the pair (tank net, rcannot summary)', 'ohm', 'R',
                       dn, D, 'min', lim['mos_r_access_max'], ra(dn, 'drain'), B_mos),
                    _m(s + 'R_gate_max', 'largest gate R_access of the pair', 'ohm', 'R', gn, G, 'min',
                       lim['mos_r_access_max'], ra(gn, 'gate'), B_mos),
                    _m(s + 'R_source', 'path R from the source bus (pin / current source) to the pair sources (r-path)',
                       'ohm', 'R', sn, S, 'min', lim['dc_r_max'],
                       _ref('r_path', 'B = the pair sources (%s)' % ', '.join(S),
                            'A = the test-cell pin of %s (a 1 x 2 um pin at the bus end)' % sn, 'A = %s' % src_top, 'no',
                            'other A end: module and top values are not comparable (measured 0.735 / 0.234 ohm, '
                            'class_b/cmos default)'), B_dc),
                    _m(s + 'dR_drain', '|R_access(drain 1) - R_access(drain 2)|', 'ohm', 'R', dn, D, 'min', pair_dr,
                       _ref('difference', 'the two drain terminals', 'R_access as R_drain_max (test cell)',
                            'R_access as R_drain_max (top)', 'approx'), B_dr),
                    _m(s + 'dR_gate', '|R_access(gate 1) - R_access(gate 2)|', 'ohm', 'R', gn, G,
                       'min', pair_dr, _ref('difference', 'the two gate terminals', 'R_access as R_gate_max (test cell)',
                                            'R_access as R_gate_max (top)', 'approx'), B_dr),
                    _m(s + 'C_drain', 'C of the drain net inside the pair box (larger side; rcannot hotspots %g um bins)'
                       % C_BIN_UM, 'fF', 'C', dn, D, 'min', None,
                       _ref('c_box', 'drain net nodes inside the %s instance box' % g['inst'], 'the test cell shapes only',
                            'the top: legs over the pair and neighbours add coupling', 'no'), B_none)]
    elif name == 'array':
        bits = _bits(ctx)
        sides = {}
        for k, path, cell in bits:
            sides[k] = (_bank_cap(ctx, path, 'CP'), _bank_cap(ctx, path, 'CN'))
        budget = {k: _bank_budget(ctx, max([c for c in cs if c] or [0]) or None, lim) for k, cs in sides.items()}
        legacy = 'replaces RULES bank_top_r_max %s / bank_bottom_r_max %s ohm (rc-annot lessons: a 5 GHz design with ' \
                 'large bank capacitors; rcheck still lists those rows)' % (lim.get('bank_top_r_max'), lim.get('bank_bottom_r_max'))

        def B_bank(k=None):
            txt = '|X| / q_min of one side (all copies) at f0 = r_limits.f0_hz %.3g Hz, q_min = %s' % (
                float(lim.get('f0_hz') or 0), lim.get('q_min'))
            if k is None:
                txt += '; aggregate = the strictest bit (largest C)'
            return {'rule': 'r_limits.f0_hz, r_limits.q_min', 'formula': txt, 'applies_to': 'this design: scales with '
                    'each bit capacitance and the reference frequency (R alone in series with the side keeps Q >= q_min; '
                    'the switch Ron adds to it)', 'note': legacy}
        bot = lambda k, path: _ref('R_access', 'bit %d capacitor MINUS terminals (%s/CP*, %s/CN*)' % (k, path, path),
                                   'the other terminals of BOT_P / BOT_N (switch, bias R) in the test cell',
                                   'the same terminals in the top (bit-internal nets)', 'same')
        for k, path, cell in bits:
            out += [_m('array.R_bot.b%d' % k, 'bit %d bottom-plate R (cap MINUS R_access, copies in parallel; larger of '
                       'BOT_P / BOT_N)' % k, 'ohm', 'R', '%s/BOT_P,%s/BOT_N' % (path, path),
                       ['%s/CP.MINUS' % path, '%s/CN.MINUS' % path], 'min', budget.get(k), bot(k, path), B_bank(k)),
                    _m('array.dR_bot.b%d' % k, 'bit %d |R_bot(P) - R_bot(N)|' % k, 'ohm', 'R', '%s/BOT_P,%s/BOT_N' % (path, path),
                       ['%s/CP.MINUS' % path, '%s/CN.MINUS' % path], 'min', pair_dr,
                       _ref('difference', 'BOT_P / BOT_N sides of bit %d' % k, 'as array.R_bot (test cell)', 'as array.R_bot (top)',
                            'same'), B_dr)]
        for k, path, cell in bits:
            cp, cn = sides[k]
            tgt = round(cp * cn / (cp + cn) * 1e15, 3) if cp and cn else None
            out.append(_m('array.C.b%d' % k, 'bit %d on-state differential C: series of (model C + extracted bottom-to-'
                          'tank coupling) of both sides; target = model only' % k, 'fF', 'C', 'OUTP,OUTN',
                          ['%s/CP.PLUS' % path, '%s/CN.PLUS' % path], 'max', tgt,
                          _ref('c_model_coupling', 'bit %d both sides' % k, 'test cell coupling', 'top coupling', 'same'),
                          {'rule': 'PDK model C (fabrication.mom_c / MIM area + perimeter)', 'applies_to': 'this design'}))
        allb = [p for _, p, _ in bits]
        agg = min([v for v in budget.values() if v] or [None]) if any(budget.values()) else None
        out += [_m('array.R_bot_max', 'largest bit bottom-plate R', 'ohm', 'R', ','.join('%s/BOT_P,%s/BOT_N' % (p, p) for p in allb),
                   [], 'min', agg, _ref('R_access', 'every bit, as array.R_bot.b<k>', 'test cell', 'top', 'same',
                                        'max over bits'), B_bank()),
                _m('array.R_top_max', 'largest bit top-plate R (cap PLUS R_access on the tank net, copies in parallel)',
                   'ohm', 'R', 'OUTP,OUTN', ['%s/C?.PLUS' % p for p in allb], 'min', agg,
                   _ref('R_access', 'capacitor PLUS terminals of every bit', 'every other terminal of OUTP / OUTN inside '
                        'the test cell merged (array pins)', 'every other terminal of OUTP / OUTN in the top merged',
                        'approx', 'max over bits; measured equal within 0.001 ohm (class_b/cmos default)'), B_bank()),
                _m('array.ratio_err_max', 'max over k >= 1 of |C.b<k> / (2^k C.b0) - 1|', 'rel', 'ratio', 'OUTP,OUTN', [],
                   'min', 0.05, _ref('ratio', 'array.C.b<k>', 'test cell', 'top', 'same'),
                   {'rule': 'binary weighting 5 %', 'applies_to': 'any binary bank'})]
    elif name == 'source':
        devs = {d['name']: d for d in _top_phys(ctx)['devices']}
        for inst in instances(ctx, 'source'):
            n = devs[inst]['nodes']
            sfx = '' if len(instances(ctx, 'source')) == 1 else '.' + inst
            rp = lambda pin, net, top_a, note: _ref('r_path', 'B = the %s %s terminals (all m copies)' % (inst, pin),
                                                    'A = the test-cell pin of %s' % net, 'A = %s' % top_a, 'no', note)
            out += [_m('source.R_out' + sfx, '%s drain -> the %s output end (pin / gm sources), r-path' % (inst, n['d']),
                       'ohm', 'R', n['d'], ['%s*.D' % inst], 'min', lim['dc_r_max'],
                       rp('D', n['d'], 'the gm pair sources on %s' % n['d'], 'top: split rows beside the legs'), B_dc),
                    _m('source.R_vdd' + sfx, '%s source -> the %s port, r-path' % (inst, n['s']), 'ohm', 'R', n['s'],
                       ['%s*.S' % inst], 'min', lim['dc_r_max'],
                       rp('S', n['s'], 'the %s port (supply ring)' % n['s'],
                          'measured 0.033 (module) / 0.371 ohm (top), class_b/cmos default'), B_dc),
                    _m('source.R_gate' + sfx, '%s gate -> the %s port, r-path' % (inst, n['g']), 'ohm', 'R', n['g'],
                       ['%s*.G' % inst], 'min', None,
                       rp('G', n['g'], 'the %s port (long bias route)' % n['g'],
                          'measured 0.541 (module) / 21.97 ohm (top), class_b/cmos default'),
                       {'rule': None, 'applies_to': 'no DC current: no I x R budget; compare against the baseline'})]
    return out


# ----------------------------------------------------------------------------------------------- objectives
_COPY = re.compile(r'_\d+$')


def _base(name):
    return _COPY.sub('', name)


def _inside_fn(ctx, name):
    """Predicate: a (generator-named) terminal belongs to the module."""
    insts = set(instances(ctx, name))

    def inside(t):
        if t.startswith('PORT:') or '.' not in t:
            return False
        head = t.rsplit('.', 1)[0].split('/')[0]
        return head in insts or _base(head) in insts
    return inside


def _nets_by_sch(summary):
    return {n['sch_net']: n for n in summary.get('nets') or []}


def _term_net(summary, term):
    for n in summary.get('nets') or []:
        if term in (n.get('R_access') or {}) or term in (n.get('terminals') or []):
            return n
    return None


def _ra(summary, terms):
    """{terminal: R_access} of the terminals found."""
    out = {}
    for n in summary.get('nets') or []:
        ra = n.get('R_access') or {}
        for t in terms:
            if ra.get(t) is not None:
                out[t] = ra[t]
    return out


def _outside(n, inside, regex, phys):
    from . import rcheck
    out = []
    for t in n.get('terminals') or list((n.get('R_access') or {}).keys()):
        if inside(t):
            continue
        if t.startswith('PORT:') or (regex and re.match(regex, t)) or rcheck._magnetic_pin(phys, t):
            out.append(t)
    return out


def _parallel(rs):
    rs = [r for r in rs if r is not None]
    if not rs or not all(r > 0 for r in rs):
        return None
    return 1.0 / sum(1.0 / r for r in rs)


def c_in_box(rc_root, dspf, net, frm, box, out, run=None):
    """(C in F, info) of ``net`` whose node lies in ``box`` (rcannot hotspots, C_BIN_UM bins, bin centre in the box);
    the C of nodes without coordinates is shared in proportion to the positioned C."""
    run = run or subprocess.run
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    argv = [str(Path(rc_root) / 'bin' / 'rcannot'), 'hotspots', str(dspf), '--net', net, '--from', frm, '--to', '*',
            '--top', '1000000', '--show', '0', '--bin-um', str(C_BIN_UM), '--out', str(out)]
    p = run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=900)
    if p.returncode != 0 or not out.exists():
        raise RuntimeError('rcannot hotspots %s failed: %s' % (net, (p.stdout or b'').decode(errors='replace')[-400:]))
    h = json.loads(out.read_text())
    C = h.get('C') or {}
    bins = C.get('top') or []
    pos = sum(float(b.get('C') or 0) for b in bins)
    inb = 0.0
    for b in bins:
        (x0, y0), (x1, y1) = b['bbox']
        x, y = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        if box[0] <= x <= box[2] and box[1] <= y <= box[3]:
            inb += float(b.get('C') or 0)
    tot = float(C.get('C_total') or 0)
    nopos = max(tot - pos, 0.0)
    val = inb + (nopos * inb / pos if pos > 0 else 0.0)
    return val, {'C_total': tot, 'C_positioned': pos, 'C_in_box_positioned': inb, 'C_no_position': nopos, 'box': list(box)}


def objectives(ctx, name, summary, raw_summary, dspf, rc_root, out, boxes, run=None):
    """Small objectives of one module from an rcannot summary (generator names, rcheck naming) of either the module's
    test cell or the top: (objectives {key: value}, details {key: {...}}, warnings [str]). ``boxes``: {instance:
    bbox} in the extraction's coordinates (gm C). ``run``: subprocess.run stand-in (tests)."""
    from . import rcheck
    lim = ctx.rules['r_limits']
    regex = lim.get('dc_terminal_regex')
    out = Path(out)
    inside = _inside_fn(ctx, name)
    nets = _nets_by_sch(summary)
    nmap = (summary.get('meta') or {}).get('name_map') or {}
    obj, det, warn = {}, {}, []
    defs = {d['key']: d for d in definitions(ctx, name)}
    for k in defs:
        obj[k] = None
    paths = {}                       # key -> (raw net, A, B)

    def want_path(key, sch_net, b_terms):
        n = nets.get(sch_net)
        if n is None:
            warn.append('%s: net %s not in the extraction' % (key, sch_net))
            return
        b = [t for t in (n.get('terminals') or list((n.get('R_access') or {}).keys())) if t in b_terms]
        a = _outside(n, inside, regex, ctx.phys)
        if not a or not b:
            warn.append('%s: no %s group on %s' % (key, 'outside' if not a else 'module', sch_net))
            return
        paths[key] = (n['net'], a, b)

    if name == 'gm':
        for g in _gm_sides(ctx):
            p, s = g['inst'] + '/', 'gm.%s.' % g['side']
            D = [p + d + '.D' for d in g['devs']]
            G = [p + d + '.G' for d in g['devs']]
            S = [p + d + '.S' for d in g['devs']]
            rd, rg = _ra(summary, D), _ra(summary, G)
            if rd:
                obj[s + 'R_drain_max'] = max(rd.values())
            if rg:
                obj[s + 'R_gate_max'] = max(rg.values())
            if len(rd) == 2:
                obj[s + 'dR_drain'] = abs(rd[D[0]] - rd[D[1]])
            if len(rg) == 2:
                obj[s + 'dR_gate'] = abs(rg[G[0]] - rg[G[1]])
            det[s + 'R_drain_max'], det[s + 'R_gate_max'] = rd, rg
            want_path(s + 'R_source', g['source_net'], set(S))
            box = boxes.get(g['inst'])
            cs = []
            for dn in g['drain_nets']:
                n = nets.get(dn)
                if n is None or box is None:
                    warn.append('%sC_drain: net %s / box of %s missing' % (s, dn, g['inst']))
                    continue
                frm = next((t for t in n.get('terminals') or [] if t.startswith('PORT:')), None) or \
                    next(iter(n.get('terminals') or []), None)
                if frm is None:
                    continue
                inv = {v: k for k, v in nmap.items()}
                if '.' in frm and not frm.startswith('PORT:'):
                    a, b_ = frm.rsplit('.', 1)
                    frm = '%s.%s' % (inv.get(a, a), b_)
                try:
                    c, info = c_in_box(rc_root, dspf, n['net'], frm, box, out / ('hsC_%s_%s.json' % (g['inst'], dn)), run)
                except (RuntimeError, OSError, ValueError, KeyError, subprocess.SubprocessError) as e:
                    warn.append('%sC_drain %s: %s' % (s, dn, e))
                    continue
                cs.append(c)
                det.setdefault(s + 'C_drain', {})[dn] = info
            if cs:
                obj[s + 'C_drain'] = max(cs) * 1e15
    elif name == 'array':
        tank = set(lim['tank_nets'])
        bot_rx = re.compile(lim.get('bank_bottom_net_regex', r'/BOT_[PN]$'))
        cterm = re.compile(r'^(?P<bit>.+)/(?P<dev>C[PN])(?:_\d+)?\.(?P<t>PLUS|MINUS)$')
        bits = _bits(ctx)
        per = {}                    # (path, dev, end) -> [R]
        tank_of = {}                # (path, dev) -> raw tank net name
        for n in summary.get('nets') or []:
            net = n['sch_net']
            is_bot, is_tank = bool(bot_rx.search(net)), net in tank
            if not (is_bot or is_tank):
                continue
            for t, r in (n.get('R_access') or {}).items():
                m = cterm.match(t)
                if not m or not inside(t):
                    continue
                end = 'bot' if is_bot and m.group('t') == 'MINUS' else ('top' if is_tank and m.group('t') == 'PLUS' else None)
                if end is None:
                    continue
                per.setdefault((m.group('bit'), m.group('dev'), end), []).append(r)
                if end == 'top':
                    tank_of[(m.group('bit'), m.group('dev'))] = n['net']
        tops, bots, cs = [], [], {}
        for k, path, cell in bits:
            rp = {dev: _parallel(per.get((path, dev, 'bot'), [])) for dev in ('CP', 'CN')}
            if rp['CP'] is not None and rp['CN'] is not None:
                obj['array.R_bot.b%d' % k] = max(rp.values())
                obj['array.dR_bot.b%d' % k] = abs(rp['CP'] - rp['CN'])
                bots.append(max(rp.values()))
            else:
                warn.append('array bit %d: bottom-plate terminals not found' % k)
            det['array.R_bot.b%d' % k] = rp
            for dev in ('CP', 'CN'):
                r = _parallel(per.get((path, dev, 'top'), []))
                if r is not None:
                    tops.append(r)
            side = {}
            for dev, bot in (('CP', 'BOT_P'), ('CN', 'BOT_N')):
                cm = _bank_cap(ctx, path, dev)
                bn = nets.get('%s/%s' % (path, bot))
                tn = tank_of.get((path, dev))
                if cm is None or bn is None or tn is None:
                    side = None
                    break
                cc = float((bn.get('C_cc') or {}).get(tn) or 0.0)
                side[dev] = {'model_fF': cm * 1e15, 'coupling_fF': cc * 1e15, 'tank_net': tn}
            if side:
                a, b = (side['CP']['model_fF'] + side['CP']['coupling_fF'], side['CN']['model_fF'] + side['CN']['coupling_fF'])
                cs[k] = a * b / (a + b)
                obj['array.C.b%d' % k] = cs[k]
                det['array.C.b%d' % k] = side
            else:
                warn.append('array bit %d: C needs the bottom nets and the tank terminals' % k)
        if bots:
            obj['array.R_bot_max'] = max(bots)
        if tops:
            obj['array.R_top_max'] = max(tops)
        if 0 in cs and len(cs) > 1 and cs[0] > 0:
            obj['array.ratio_err_max'] = max(abs(cs[k] / (2 ** k * cs[0]) - 1.0) for k in cs if k >= 1)
    elif name == 'source':
        devs = {d['name']: d for d in _top_phys(ctx)['devices']}
        srcs = instances(ctx, 'source')
        for inst in srcs:
            n = devs[inst]['nodes']
            sfx = '' if len(srcs) == 1 else '.' + inst
            m = devs[inst]['m']
            names = [inst] if m == 1 else ['%s_%d' % (inst, i) for i in range(m)]
            for key, pin, net in (('R_out', 'D', n['d']), ('R_vdd', 'S', n['s']), ('R_gate', 'G', n['g'])):
                want_path('source.%s%s' % (key, sfx), net, {'%s.%s' % (x, pin) for x in names} | {'%s.%s' % (inst, pin)})
    # r-paths: one rcannot values call per batch of distinct nets
    batches = []
    for key, (net, a, b) in sorted(paths.items()):
        for bt in batches:
            if net not in bt:
                bt[net] = (key, a, b)
                break
        else:
            batches.append({net: (key, a, b)})
    for i, bt in enumerate(batches):
        try:
            r = rcheck.dc_path_r(rc_root, raw_summary, dspf, {net: (a, b) for net, (_, a, b) in bt.items()}, nmap,
                                 out / ('rpath%d' % i))
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            warn.append('r-path: %s' % e)
            r = {}
        for net, (key, a, b) in bt.items():
            det[key] = {'net': net, 'a': a, 'b': b}
            if net in r:
                obj[key] = r[net]
            else:
                warn.append('%s: rcannot r-path %s gave no value' % (key, net))
    clean = {}
    for k, v in obj.items():
        clean[k] = round(v, 5) if isinstance(v, float) and math.isfinite(v) else (None if isinstance(v, float) else v)
    return clean, det, warn
