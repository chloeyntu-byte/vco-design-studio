"""Generated design -> physical (LVS) netlist shared by the CDL writer and the layout builders.

Input is a generated directory (graph.json + binding.json, written by ``launch generate``).
The graph is packaged exactly like the native schematic (schematic.prepare), so cells and
instance names match the schematic: <TOP>_IND_TANK, <TOP>_GM, <TOP>_CT_MAIN, <TOP>_CTU_MAIN, ...

Physical conventions applied here (documented in docs/LAYOUT.md, mirrored by the schematic
side once the LVS schematic lands):
  * inductor cells (IND_*) are LVS black boxes: ports only, no devices;
  * an ideal fixed capacitor (analogLib cap, e.g. C0 = 50 fF) becomes a PDK MIM
    (binding_device, mimflag 3) whose square side follows the CDF c_A/c_P model;
    ``fixed_cap='antiparallel'`` draws two half-value MIMs with swapped plates instead;
  * a DECAP cell (VDD-VSS MIM units) is added when the design asks for decoupling and the
    graph does not already contain one;
  * every geometric parameter is rounded to the 5 nm manufacturing grid (LVS compares
    wr/lr/nr, lt/wt and l/w with zero tolerance).
"""
import json
import math
from pathlib import Path

from .pcells import snap, um

KINDS = {'nmos': 'nmos', 'pmos': 'pmos', 'cap': 'cap', 'res': 'res'}


def load_generated(gen_dir):
    gen = Path(gen_dir)
    graph = json.loads((gen / 'graph.json').read_text())
    binding = json.loads((gen / 'binding.json').read_text())
    manifest = json.loads((gen / 'manifest.json').read_text()) if (gen / 'manifest.json').exists() else {}
    project = json.loads((gen / 'project.json').read_text()) if (gen / 'project.json').exists() else {}
    return graph, binding, manifest, project


def _num(v, env=None):
    try:
        return float(v)
    except (TypeError, ValueError):
        from ..schematic import _eval_param
        return float(_eval_param(v, env or {}))


def mim_scale(m, mimflag):
    """Density scale of a MIM flavour (rules ``mim.mimflag_scale``); a PDK with one MIM flavour (``mimflag_scale``
    null, demo_a binding_device) -> 1.0 whatever the flag."""
    sc = m.get('mimflag_scale')
    if sc is None:
        return 1.0
    return float(sc[str(int(mimflag if mimflag is not None else 3))])


def mim_side(c_farad, rules, mimflag=3):
    """Square MIM side (um, 5 nm grid) for a capacitance with the CDF area/perimeter model."""
    m = rules['mim']
    s = mim_scale(m, mimflag)
    a, p = m['c_area_fF_um2'] * s, m['c_perim_fF_um'] * s
    c = c_farad * 1e15
    side = (-4 * p + math.sqrt(16 * p * p + 4 * a * c)) / (2 * a)
    return snap(side)


def device(inst, env=None):
    """graph primitive -> physical device dict (um, grid)."""
    role = inst['role']
    p = {k: _num(v, env) for k, v in (inst.get('parameters') or {}).items() if k not in ('ind1', 'ind2')}
    d = {'name': inst['name'], 'kind': role, 'nodes': dict(inst['nodes']), 'm': int(round(p.get('m', 1)))}
    if role in ('nmos', 'pmos'):
        d.update(w=um(p['w']), l=um(p['l']), nf=int(round(p.get('nf', 1))))
        if inst.get('binding_role'):
            d.update(binding_role=inst['binding_role'], target_model=inst['target_model'])
    elif role == 'cap' and 'nv' in p:
        # PDK MOM (binding_device): finger counts, finger width / space in um, start / stop metal
        d.update(cap='mom', nv=int(round(p['nv'])), nh=int(round(p['nh'])), w=round(p['w'] * 1e6, 4), s=round(p['s'] * 1e6, 4),
                 stm=int(round(p['stm'])), spm=int(round(p['spm'])))
        d['nodes'].setdefault('b', 'VSS')
    elif role == 'cap':
        d.update(lt=um(p['l']), wt=um(p['w']), mimflag=int(round(p.get('mimflag', 3))), lay=int(round(p.get('layer', 7))))
        d['nodes'].setdefault('b', 'VSS')
    elif role == 'res':
        d.update(l=um(p['l']), w=um(p['w']))
    else:
        raise ValueError('no physical device for role %s (%s)' % (role, inst['name']))
    return d


def physical(gen_dir, top='VCO_DUT', rules=None, options=None, view=None):
    """Return {'top', 'ports', 'cells': {name: {'ports', 'devices', 'subs', 'kind'}}, 'order', 'meta'}.

    cell names are final layout/CDL names (<TOP>_<suffix>); 'subs' entries are
    {'name', 'cell', 'nodes'} with nodes keyed by the child's port names.
    ``view='v1'``: a naming v2 design packaged under its v1 names (naming.unrename_graph); the layout builders
    draw this view and layout.names renames the drawn tree to v2 (docs/LAYOUT.md "Naming v2")."""
    from .. import naming
    from ..schematic import prepare
    options = dict(options or {})
    graph, binding, manifest, project = load_generated(gen_dir)
    fam, var = graph.get('family'), graph.get('variant')
    version = naming.version(graph)
    if view == 'v1' and version == 'v2':
        graph = naming.unrename_graph(graph, fam, var)
    prep = prepare(fam, var, graph=graph, binding=binding)
    if not prep['equivalence'].get('equivalent'):
        raise ValueError('packaged graph is not equivalent to the electrical graph')
    pk = prep['packaged']
    from ..fabrication import rules as fabrication_rules
    mim = (fabrication_rules(binding) or {}).get('fixed_cap') or {}
    common_mimflag = mim.get('unified_mimflag')
    subs = {s['name']: s for s in pk.get('subcircuits', [])}
    cname = lambda n: top if n is None else '%s_%s' % (top, n)
    cells = {}
    kinds = {m['cell']: m.get('kind') for m in prep['spec'].get('modules', [])}

    def build(g, name, kind):
        ports = [p['name'] for p in g['ports']]
        c = {'ports': ports, 'devices': [], 'subs': [], 'kind': kind, 'source': g['name']}
        env = {k: v for k, v in (g.get('parameters') or {}).items()}
        for inst in g['instances']:
            if inst['role'] == 'subckt':
                child = inst['master']
                c['subs'].append({'name': inst['name'], 'cell': cname(child), 'source': child, 'nodes': dict(inst['nodes'])})
            elif inst['role'] in ('mutual', 'ind') or (inst['role'] == 'res' and inst.get('ideal')):
                c['ideal_magnetic'] = True
            elif inst['role'] == 'cap' and inst.get('ideal'):
                c['devices'] += fixed_cap(inst, rules, options.get('fixed_cap', 'single'), mim)
            else:
                d = device(inst, env)
                if g is pk and d['kind'] == 'cap':
                    d['fixed'] = True          # fixed tank capacitor at the top (e.g. C0 / C0_R)
                c['devices'].append(d)
        return c

    for sname, s in subs.items():
        kind = kinds.get(sname) or ('inductor' if sname.startswith('IND_') else sname.lower())
        c = build(s, sname, kind)
        if kind == 'inductor' or c.get('ideal_magnetic'):
            c = {'ports': c['ports'], 'devices': [], 'subs': [], 'kind': 'inductor', 'black_box': True, 'source': sname}
        cells[cname(sname)] = c
    cells[top] = build(pk, None, 'top')
    # decoupling capacitor cell (transitional: until the schematic carries a DECAP module)
    dec = options.get('decap')
    if dec and dec.get('count', 0) > 0 and not any(s['source'] == 'DECAP' for s in cells[top]['subs']):
        side = snap(dec.get('side', 20.0))
        flag = int(dec.get('mimflag', 3))
        unit = {'lt': side, 'wt': side, 'mimflag': flag, 'm': 1}
        if common_mimflag is not None and common_mimflag != flag:
            from ..fabrication import mim_c, mim_for
            fitted = mim_for(mim_c(side * 1e-6, side * 1e-6, mim['models'][str(flag)]), mim)
            if fitted is None:
                raise ValueError('No legal common-density DECAP for layout options')
            unit.update(lt=um(fitted['l']), wt=um(fitted['w']), mimflag=common_mimflag, m=int(fitted['m']))
        cells[cname('DECAP')] = {'ports': ['VDD', 'VSS'], 'kind': 'decap', 'subs': [], 'source': 'DECAP',
                                 'devices': [dict(unit, name='CD%d' % k, kind='cap',
                                                  nodes={'p': 'VDD', 'n': 'VSS', 'b': 'VSS'}, lay=7)
                                             for k in range(int(dec['count']))]}
        cells[top]['subs'].append({'name': 'DECAP', 'cell': cname('DECAP'), 'source': 'DECAP', 'nodes': {'VDD': 'VDD', 'VSS': 'VSS'}})
    if common_mimflag is not None:
        for name, c in cells.items():
            for d in c['devices']:
                if d.get('mimflag', common_mimflag) != common_mimflag:
                    raise ValueError('%s/%s: mismatched MIM density; regenerate with the current binding' % (name, d['name']))
    order = _order(cells, top)
    meta = {'family': fam, 'variant': var, 'graph_name': graph.get('name'),
            'physical_identity': manifest.get('physical_identity'), 'graph_hash': manifest.get('graph_hash') or manifest.get('hashes', {}).get('graph') if isinstance(manifest, dict) else None,
            'generated': str(Path(gen_dir).resolve()), 'options': options, 'naming': version,
            'view': naming.version(graph), 'mimflag': common_mimflag}
    return {'top': top, 'ports': [p['name'] for p in pk['ports']], 'cells': cells, 'order': order, 'meta': meta,
            'packaged': pk, 'spec': prep['spec']}


def fixed_cap(inst, rules, mode='single', mim=None):
    c = _num(inst['parameters']['c'])
    p, n = inst['nodes']['p'], inst['nodes']['n']
    common = (mim or {}).get('unified_mimflag')
    if common is not None:
        from ..fabrication import mim_for
        geo = mim_for(c / 2 if mode == 'antiparallel' else c, mim)
        if geo is None:
            raise ValueError('%s: no legal common-density layout MIM' % inst['name'])
        parts = [(inst['name'] + 'A', p, n), (inst['name'] + 'B', n, p)] if mode == 'antiparallel' else [(inst['name'], p, n)]
        return [{'name': name, 'kind': 'cap', 'nodes': {'p': plus, 'n': minus, 'b': 'VSS'},
                 'lt': um(geo['l']), 'wt': um(geo['w']), 'mimflag': common, 'lay': mim.get('layer', 7),
                 'm': int(geo['m']), 'fixed': True} for name, plus, minus in parts]
    if mode == 'antiparallel':
        s = mim_side(c / 2.0, rules, 1)
        return [{'name': inst['name'] + 'A', 'kind': 'cap', 'nodes': {'p': p, 'n': n, 'b': 'VSS'}, 'lt': s, 'wt': s, 'mimflag': 1, 'lay': 7, 'm': 1, 'fixed': True},
                {'name': inst['name'] + 'B', 'kind': 'cap', 'nodes': {'p': n, 'n': p, 'b': 'VSS'}, 'lt': s, 'wt': s, 'mimflag': 1, 'lay': 7, 'm': 1, 'fixed': True}]
    s = mim_side(c, rules, 3)
    return [{'name': inst['name'], 'kind': 'cap', 'nodes': {'p': p, 'n': n, 'b': 'VSS'}, 'lt': s, 'wt': s, 'mimflag': 3, 'lay': 7, 'm': 1, 'fixed': True}]


def _order(cells, top):
    out, seen = [], set()

    def visit(n):
        if n in seen:
            return
        seen.add(n)
        for s in cells[n]['subs']:
            visit(s['cell'])
        out.append(n)
    visit(top)
    return out


# ---------------------------------------------------------------- CDL

def _u(v):
    s = ('%.4f' % v).rstrip('0').rstrip('.')
    return s + 'u'


def _lr(l):
    return ('%dn' % round(l * 1000)) if abs(l * 1000 - round(l * 1000)) < 1e-6 else _u(l)


# CDL value formats of a device role's ``cdl.format`` (generic key -> format; ``_default`` for the lengths)
CDL_FORMATS = {'um': _u, 'nm_um': _lr, 'si': lambda v: '%.10g' % (v * 1e-6)}
# design device dict key of a generic parameter (design.device: a MIM carries lt / wt / lay)
_DKEY = {'cap_mim': {'l': 'lt', 'w': 'wt', 'layer': 'lay'}}


def _cdl_role(d):
    if d['kind'] == 'cap':
        return 'cap_mom' if d.get('cap') == 'mom' else 'cap_mim'
    return None


def cdl_device(d, rules):
    """One CDL line of a physical device from the PDK's device role (data/layout_rules/<pdk>.roles.json ``cdl``:
    subckt or element, params generic -> CDL name in order, format per generic key; terminals in the role's
    ``terminals`` order). demo_a: X<name> D G S B binding_device lr=60n wr=2u nr=4 m=1; demo_a: X<name> D G S B binding_device
    WR=2e-06 LR=1.8e-07 NF=4 M=1, R<name> PLUS MINUS <ohm> $[binding_device] $W= $L= M= (R from the binding's resistance
    model)."""
    from . import pcells
    role = _cdl_role(d) or pcells.kind_role(d['kind'], rules)
    ent = pcells.device(role, rules)
    cdl = ent.get('cdl')
    if not cdl:
        raise ValueError('%s: device role %s of %s has no cdl map' % (d['name'], role, (rules or {}).get('pdk', 'demo_a')))
    fmt = cdl.get('format') or {}
    dk = _DKEY.get(role, {})
    n = d['nodes']
    nets = [n.get(t, 'VSS') for t in ent['terminals']]
    ps = []
    for k, name in cdl['params'].items():
        v = d.get(dk.get(k, k))
        if v is None:
            continue
        f = fmt.get(k) or (fmt.get('_default') if k not in pcells.COUNT_KEYS else None)
        ps.append('%s=%s' % (name, CDL_FORMATS[f](v) if f else '%d' % int(v)))
    if cdl.get('element') == 'R':
        return 'R%s %s %s $[%s] %s' % (d['name'], ' '.join(nets), _res_ohm(d, ent, rules), ent['cell'], ' '.join(ps))
    return 'X%s %s %s %s' % (d['name'], ' '.join(nets), cdl['subckt'], ' '.join(ps))


def _res_ohm(d, ent, rules):
    """Resistance (ohm, '%.6g') of a resistor written as an R element: the PDK binding's resistance model of the role."""
    from ..resistors import sheet_resistance
    model = ent.get('resistance_model')
    if model is None:
        from ..pdkreg import load_binding
        binding, _ = load_binding(rules.get('pdk'))
        model = binding.get('roles', {}).get(ent.get('binding_role', 'res'), {}).get('resistance_model')
    if model is None:
        raise ValueError('The layout resistor role needs a resistance_model for CDL')
    return '%.6g' % sheet_resistance(d['l'] * 1e-6, d['w'] * 1e-6, model)


def cdl(phys, rules):
    """CDL source netlist (hierarchical; black boxes as empty subckts)."""
    from . import pcells
    L = ['* LVS source written by vco_studio.layout from %s' % phys['meta']['generated'],
         '* conventions: IND_* black boxes, fixed caps -> %s, 5 nm grid' % pcells.cell('cap', rules), '']
    for name in phys['order']:
        c = phys['cells'][name]
        L.append('.SUBCKT %s %s' % (name, ' '.join(c['ports'])))
        for d in c['devices']:
            L.append(cdl_device(d, rules))
        for s in c['subs']:
            child = phys['cells'][s['cell']]
            L.append('X%s %s %s' % (s['name'], ' '.join(s['nodes'][p] for p in child['ports']), s['cell']))
        L += ['.ENDS', '']
    return '\n'.join(L) + '\n'
