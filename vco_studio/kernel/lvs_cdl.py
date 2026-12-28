"""LVS source netlist (CDL) of a generated design, written from the packaged graph without Cadence.

Single-schematic flow (docs/SCHEMATIC.md "LVS source"): the generated graph already holds only PDK devices
outside the magnetic cells (fabrication.py), so the CDL is the packaged hierarchy with
- cell names as the native schematic export writes them (<TOP>, <TOP>_<SUB>),
- PDK devices as X-calls with the binding's CDL model / terminal order / parameter names (the PDK
  the PDK's LVS source declarations declare them as primitives, as for the native auCdl netlist),
- every inductor cell (IND_*: ideal L, winding loss R, mutual K) as a port-only black box,
- every graph port kept, including a port no device uses (class_b VDC): Calibre drops an unconnected source
  port when the layout has no such pin and matches it when the layout has an isolated pin (measured).
A companion SVRF fragment declares the black boxes (`LVS BOX BLACK`) and the pin-text layers that become
their ports; the LVS runner appends it inside a `tvf::VERBATIM { }` block of a TVF LVS deck.
Calibre ignores a black-box cell's source contents (measured: an IND cell with ideal L/R inside, even a
changed internal net, still compares CORRECT), so the native auCdl netlist is an equivalent source; this
writer is the authoritative one because it needs no Cadence and is unit-tested.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from .common import sha256, write_json
from .modules import base_role
from .vendored import vcoif

def pin_text_layers(binding):
    """[(layer name, layer number, connect layer)] of the black-box port text layers, from the binding's
    ``lvs.pin_text_layers`` (a list of [name, number, connect_layer]); empty when the binding does not declare them."""
    rows = ((binding or {}).get('lvs') or {}).get('pin_text_layers') or []
    return [(str(r[0]), int(r[1]), str(r[2])) for r in rows]
_SUFFIX = [(1e12, 'T'), (1e9, 'G'), (1e6, 'MEG'), (1e3, 'K'), (1.0, ''), (1e-3, 'm'), (1e-6, 'u'), (1e-9, 'n'),
           (1e-12, 'p'), (1e-15, 'f'), (1e-18, 'a')]


def eng(value):
    """Engineering notation as the netlisters write it: 4.55e-06 -> 4.55u, 6e-08 -> 60n, 4.0 -> 4."""
    v = float(value)
    if v == 0:
        return '0'
    if float(v).is_integer() and abs(v) < 1e6:
        return str(int(v))
    for scale, suf in _SUFFIX:
        if abs(v) >= scale * (1 - 1e-12):
            text = ('%.10f' % (v / scale)).rstrip('0').rstrip('.')
            return text + suf
    return repr(v)


def parse_number(text):
    m = re.fullmatch(r'([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)(MEG|meg|Meg|[TGKkmunpfa])?', text.strip())
    if not m:
        raise ValueError('not a number: ' + text)
    scale = {'T': 1e12, 'G': 1e9, 'MEG': 1e6, 'meg': 1e6, 'Meg': 1e6, 'K': 1e3, 'k': 1e3, 'm': 1e-3, 'u': 1e-6,
             'n': 1e-9, 'p': 1e-12, 'f': 1e-15, 'a': 1e-18}.get(m.group(2) or '', 1.0)
    return float(m.group(1)) * scale


def is_magnetic(sub):
    """A packaged subcircuit that belongs to Passive_TOP (the vendored vco-shared rule, vcoif.is_magnetic)."""
    return vcoif.is_magnetic(sub)


def _whole_resistor(inst, role, values):
    """``values`` with the size of the whole resistor. The schematic parameters give one segment and a segment count;
    the auCdl netlister writes the total: length x segments for segments in series (the CDF default), width x segments
    for segments in parallel. A mapping that writes the count itself keeps the size of one segment."""
    names = {'segments', (role.get('parameter_map') or {}).get('segments', 'segments')}
    if names & set(role['cdl']['parameters'].values()):
        return values
    fixed = inst.get('cdf_fixed') or {}
    count = next((float(source[n]) for source in (fixed, values) for n in sorted(names) if source.get(n) is not None), 1.0)
    size = 'w' if str(fixed.get('connection', '')).lower().startswith('par') else 'l'
    if count == 1 or size not in values:
        return values
    return dict(values, **{size: float(values[size]) * count})


def build(packaged, binding, cell='VCO_DUT'):
    """CDL text + black-box list for a packaged graph (schematic.prepare()['packaged'])."""
    from .bank_device import cdl_parameters
    from .native import _graphs, _name
    from .schematic_bus import electrical_graph

    top = _name(cell)
    packaged = electrical_graph(packaged)
    graphs = _graphs(packaged)
    mapping = {g['name']: (top if g is packaged else top + '_' + _name(g['name'])) for g in graphs}
    roles = binding.get('roles', {})
    boxes, problems, lines = [], [], []
    mos, subs = {}, {}                      # cell -> MOS records, cell -> [(inst, child cell)]
    sw = binding.get('bank_switch') or {}
    built = {sw['model']} if sw.get('model') else set()       # program-built models (no PDK device)
    overrides = sorted({g['name'] + '/' + i['name'] for g in graphs for i in g['instances'] if i.get('model_override')})
    lines += ['* LVS source netlist (CDL) written by vco_studio.kernel.lvs_cdl from the packaged graph',
              '* top %s; inductor cells are port-only black boxes (declare them with the companion LVS BOX file)' % top,
              '* PDK devices are X-calls: include the PDK LVS device declarations (source netlist include) before this file']
    if any((roles.get(i.get('binding_role') or i['role'], {}).get('cdl') or {}).get('mos_primitive')
           for g in graphs for i in g['instances']):
        lines[-1] = '* PDK X-calls require the PDK LVS device declarations; logic MOS use native primitives'
    if overrides:
        lines.append('* simulated with program-built models, LVS uses the PDK device of the role: ' + ', '.join(overrides[:6]) + (' ...' if len(overrides) > 6 else ''))
    lines.append('')
    for g in graphs:
        name = mapping[g['name']]
        ports = [p['name'] for p in g['ports']]
        lines.append('.SUBCKT %s %s' % (name, ' '.join(ports)))
        if g is not packaged and is_magnetic(g):
            boxes.append({'cell': name, 'ports': ports, 'contents': sorted(i['name'] for i in g['instances'])})
            lines.append('* black box: %d ideal magnetic element(s) (%s) live only in the simulation view' % (
                len(g['instances']), ' '.join(sorted(i['name'] for i in g['instances']))))
            lines += ['.ENDS', '']
            continue
        for inst in g['instances']:
            if inst['role'] == 'subckt':
                sub = next(x for x in graphs if x['name'] == inst['master'])
                nets = [inst['nodes'][p['name']] for p in sub['ports']]
                lines.append('X%s %s %s' % (inst['name'], ' '.join(nets), mapping[inst['master']]))
                subs.setdefault(name, []).append((inst['name'], mapping[inst['master']]))
                continue
            if inst.get('ideal'):
                problems.append('%s/%s: ideal %s outside an inductor cell (not an LVS device)' % (name, inst['name'], inst['role']))
                continue
            cdl = (roles.get(inst.get('binding_role') or inst['role']) or {}).get('cdl')
            if not cdl:
                problems.append('%s/%s: binding role %s has no cdl mapping' % (name, inst['name'], inst.get('binding_role') or inst['role']))
                continue
            nets = [inst['nodes'][t] for t in cdl['terminal_order']]
            params = []
            values = cdl_parameters(inst)
            if inst['role'] == 'res':
                values = _whole_resistor(inst, roles[inst.get('binding_role') or inst['role']], values)
            for out_name, src in cdl['parameters'].items():
                if src in values:
                    params.append('%s=%s' % (out_name, eng(values[src])))
                elif out_name in cdl.get('defaults', {}):
                    params.append('%s=%s' % (out_name, cdl['defaults'][out_name]))
            if cdl.get('primitive') == 'R':
                # a resistor the auCdl netlister writes as a SPICE R element: R<name> a b <ohm> $[model] $W= $L= M=
                # (a PDK resistor with componentName _ansCdlCompParamPrim); the value is the binding model fit
                from .resistors import sheet_resistance
                role_ = roles.get(inst.get('binding_role') or inst['role']) or {}
                ohm = sheet_resistance(float(values['l']), float(values['w']), role_['resistance_model'])
                # a 3-terminal resistor (cdl terminal_order p n b): the substrate is the third node, as the auCdl
                # netlister writes it (R<name> a b sub <ohm> $[model] ...)
                lines.append('R%s %s %s $[%s] %s' % (inst['name'], ' '.join(nets), eng(ohm), cdl['model'], ' '.join(params)))
                continue
            name_token = ('M' if cdl.get('mos_primitive') else 'X') + inst['name']
            lines.append('%s %s %s %s' % (name_token, ' '.join(nets), cdl['model'], ' '.join(params)))
            if set(cdl['terminal_order']) >= {'d', 'g', 's'} or set(cdl['terminal_order']) >= {'D', 'G', 'S'} \
                    or base_role(inst.get('binding_role') or inst['role']) in ('nmos', 'pmos'):
                sim = inst.get('model_override') or (roles.get(inst.get('binding_role') or inst['role']) or {}).get('model') \
                    or cdl['model']
                p_ = inst['parameters']
                role_ = roles.get(inst.get('binding_role') or inst['role']) or {}
                mos.setdefault(name, []).append({'inst': inst['name'], 'cdl_inst': name_token,
                                                 'pdk_cell': role_.get('cell') or cdl['model'], 'cdl_model': cdl['model'],
                                                 'sim_model': sim, 'nr': int(round(float(p_.get('nf', p_.get('nr', 1))))),
                                                 'm': int(round(float(p_.get('m', 1)))), 'is_constructed': sim in built})
        lines += ['.ENDS', '']
    flat = []

    def walk(cellname, path):
        for d in mos.get(cellname, []):
            flat.append(dict(d, inst='/'.join(path + [d['inst']])))
        for i, child in subs.get(cellname, []):
            walk(child, path + [i])
    walk(top, [])
    return {'text': '\n'.join(lines) + '\n', 'black_boxes': boxes, 'problems': problems, 'hierarchy': mapping, 'top': top,
            'mos_models': {'schema': 'vco.layout.mos_models.v1', 'cell': top, 'devices': flat}}


def svrf_fragment(result, binding=None):
    """Calibre SVRF: black boxes + the binding's pin-text port layers (``lvs.pin_text_layers``), with each cell's
    port list."""
    layers = pin_text_layers(binding)
    out = ['// LVS black boxes for the magnetic cells (written by vco_studio.kernel.lvs_cdl).',
           '// Append inside a tvf::VERBATIM { } block of a TVF LVS deck.',
           '// Ports: a black-box port is a pin-purpose text/polygon on one of the layers below, overlapped by',
           '// parent metal of the same layer (measured CORRECT; plain LVS BOX or a drawing-layer port fails).']
    if not layers:
        out.append('// No pin-text layers declared: add lvs.pin_text_layers ([name, number, connect layer] rows) to the binding.')
    for name, num, conn in layers:
        out.append('LAYER %s %d' % (name, num))
    for box in result['black_boxes']:
        out.append('// %s ports: %s' % (box['cell'], ' '.join(box['ports'])))
        out.append('LVS BOX BLACK %s' % box['cell'])
    for name, num, conn in layers:
        out.append('LVS BLACK BOX PORT %s %d %s' % (name, num, conn))
    return '\n'.join(out) + '\n'


def decap_from(source):
    """The layout's DECAP configuration (external layout receipt) from a dict, a layout receipt / job JSON file /
    external layout tool receipt (key ``decap``), a split interface file (vco.interface.v1 ``active.decap``, api 1.12)
    or None."""
    if source is None:
        return None
    if isinstance(source, (str, Path)):
        source = json.loads(Path(source).read_text())
    if isinstance(source, dict):
        if source.get('schema') == 'vco.layout.decap.v1':
            return source
        if source.get('schema') == 'vco.interface.v1':
            record = source.get('active') or {}
            if 'decap' not in record:
                raise ValueError('interface file has no active.decap (written by layout api >= 1.12; rerun the layout)')
        else:
            record = source if 'decap' in source else source.get('report') or {}
        if 'decap' in record:
            value = record['decap']
            if value is None:
                return {'schema': 'vco.layout.decap.v1', 'count': 0}
            if isinstance(value, dict):
                return value
    raise ValueError('no layout decap configuration (vco.layout.decap.v1) in %r' % (str(source)[:120],))


def _cdl_num(v):
    v = v.strip().lower()
    for suf, f in (('u', 1e-6), ('n', 1e-9), ('p', 1e-12), ('f', 1e-15), ('m', 1e-3)):
        if v.endswith(suf):
            return float(v[:-1]) * f
    return float(v)


def check_decap(cdl, decap):
    """Problems (list of str, empty = consistent) between the DECAP of a written CDL (path or text) and the layout's
    DECAP configuration ``decap`` (vco.layout.decap.v1): one subcircuit ``decap.cell`` with ``rows`` units of the
    drawn unit (MOM nv / nh / w / s, MIM lt / wt / mimflag), one instance X<name> per drawn column; count 0 = none."""
    text = Path(cdl).read_text() if isinstance(cdl, Path) or (isinstance(cdl, str) and '\n' not in cdl and Path(cdl).is_file()) else cdl
    decap = decap_from(decap)
    lines = [l.strip() for l in text.splitlines()]
    cell = decap.get('cell')
    body, inside = [], False
    for l in lines:
        u = l.upper()
        if u.startswith('.SUBCKT ') and l.split()[1] == cell:
            inside = True
            continue
        if inside and u.startswith('.ENDS'):
            inside = False
        elif inside and l and not l.startswith('*'):
            body.append(l)
    insts = sorted(l.split()[0][1:] for l in lines if l.upper().startswith('X') and l.split()[-1] == cell)
    probs = []
    if not decap.get('count'):
        if insts:
            probs.append('CDL has DECAP instances %s, the layout has none' % insts)
        return probs
    if len(body) != int(decap['rows']):
        probs.append('CDL %s has %d units, layout rows %s' % (cell, len(body), decap['rows']))
    want = sorted(i['name'] for i in decap.get('instances') or [])
    if insts != want:
        probs.append('CDL DECAP instances %s, layout columns %s' % (insts, want))
    u = decap.get('unit') or {}
    keys = {'mom': (('nv', 1), ('nh', 1), ('w', 1e-6), ('s', 1e-6)), 'mim': (('lt', 1e-6), ('wt', 1e-6), ('mimflag', 1))}.get(u.get('kind'), ())
    for l in body:
        kv = dict(t.split('=', 1) for t in l.split() if '=' in t)
        for k, scale in keys:
            if k in u and (k not in kv or abs(_cdl_num(kv[k]) - float(u[k]) * scale) > 1e-6 * max(1.0, abs(float(u[k]) * scale))):
                probs.append('CDL %s unit %s=%s, layout %s' % (cell, k, kv.get(k), u[k]))
                break
    return probs


def apply_decap(packaged, binding, decap):
    """Rewrite the DECAP subcircuit of a packaged graph to the layout's configuration (DECAP units decided by the
    layout free space): ``rows`` equal MIMs (unit lt / wt / mimflag) in the
    subcircuit, one top-level instance per drawn column (names as drawn). ``count`` 0: no DECAP. The simulation graph
    is not touched (DECAP sits on ideal supplies there)."""
    from .fabrication import _mim_inst, rules as fab_rules
    subs = packaged.get('subcircuits') or []
    sub = next((x for x in subs if x['name'] == 'DECAP'), None)
    inst = next((i for i in packaged['instances'] if i.get('role') == 'subckt' and i.get('master') == 'DECAP'), None)
    cols = decap.get('instances') or []
    if not decap.get('count') or not cols:
        if sub is not None:
            packaged['subcircuits'] = [x for x in subs if x is not sub]
        if inst is not None:
            packaged['instances'] = [i for i in packaged['instances'] if i is not inst]
        return {'rows': 0, 'columns': 0}
    if sub is None or inst is None:
        raise ValueError('decap override: the design has no DECAP subcircuit / instance')
    u = decap['unit']
    nodes = dict(sub['instances'][0]['nodes']) if sub['instances'] else {'p': 'VDD', 'n': 'VSS', 'b': 'VSS'}
    if u.get('kind') == 'mom':
        from .fabrication import _mom_inst
        mom = fab_rules(binding)['mom']
        geo = {'nv': int(u['nv']), 'nh': int(u['nh']), 'w': round(u['w'] * 1e-6, 12), 's': round(u['s'] * 1e-6, 12),
               'stm': int(u['stm']), 'spm': int(u['spm']), 'm': 1.0}
        sub['instances'] = [_mom_inst('C%d' % k, dict(nodes), geo, mom) for k in range(int(decap['rows']))]
    else:
        mim = fab_rules(binding)['fixed_cap']
        geo = {'l': max(u['lt'], u['wt']) * 1e-6, 'w': min(u['lt'], u['wt']) * 1e-6, 'mimflag': float(u['mimflag']), 'm': 1.0}
        sub['instances'] = [_mim_inst('C%d' % k, dict(nodes), geo, mim) for k in range(int(decap['rows']))]
    k0 = packaged['instances'].index(inst)
    copies = []
    for c in cols:
        x = dict(inst, name=c['name'], nodes=dict(inst['nodes']))
        copies.append(x)
    packaged['instances'][k0:k0 + 1] = copies
    return {'rows': int(decap['rows']), 'columns': len(cols)}


def split_view(prep, graph, binding, project, cell='VCO_DUT', interface=None):
    """The Active_TOP / Passive_TOP view of a prepared design: (split packaged graph, split record, names table,
    CDL build result). ``interface``: a vco.interface.v1 document whose magnet roles and shields (Passive_TOP PGS_GND
    only with a shielded magnet) apply; without it the logical split assumes every magnet shielded."""
    from . import hierarchy as hier, interface_v1
    from .names_table import build_names
    from .schematic_bus import control_ports, member_name
    from .split_schematic import partition
    roles, shielded = {}, None
    if (interface or {}).get('schema') == interface_v1.SCHEMA:
        magnets = (interface.get('passive') or {}).get('magnets') or []
        roles = {m['name']: m.get('role') for m in magnets}
        shielded = hier.interface_shielded(interface)     # magnetic port revision 2: PGS_GND only when shielded
    pk, split = partition(prep['packaged'], cell, roles, shielded)
    res = build(pk, binding, cell)
    active = pk['subcircuits'][-2]
    passive_nodes = pk['instances'][1]['nodes']
    pin_nets = {name: point[0] for name, point in split['contacts'].items()}
    for name in passive_nodes:
        pin_nets.setdefault(name, 'VSS' if name == hier.PGS_PIN else name.split('__', 1)[0])
    pk['interface_nets'] = pin_nets
    names = build_names(graph, pk, prep['spec'], binding, project['family'], project['variant'], top=res['top'])
    names.update(hierarchy='split', interface_pins=[
        {'name': name, 'net': net, 'top_net': passive_nodes[name]} for name, net in pin_nets.items()])
    split['active'] = [member_name(port) for port in split['active']]
    split['control_ports'] = control_ports(active)
    return pk, split, names, res


def write(generated, out, cell='VCO_DUT', svrf=None, allow_ideal=False, decap=None, hierarchy=None):
    """Write <out> (CDL), <svrf> (default <out stem>.lvsbox.svrf) and <out stem>.hcells for a generated dir.

    ``decap``: the layout's DECAP configuration (an external layout receipt or a file holding it):
    the DECAP subcircuit and its instances follow the drawn columns (:func:`apply_decap`).
    ``hierarchy``: 'split' writes the Active_TOP / Passive_TOP hierarchy (hierarchy.split_packaged: <TOP> = the two
    instances, <TOP>_ACTIVE with one port per connection point, <TOP>_PASSIVE a black box, CT_<REG> ports B<k>_P/N);
    default: the design's own (graph ``hierarchy``, flat when absent)."""
    from .schematic import prepare
    generated = Path(generated)
    graph = json.loads((generated / 'graph.json').read_text())
    binding = json.loads((generated / 'binding.json').read_text())
    from .resistors import require_faithful_export
    require_faithful_export(graph, binding)
    project = json.loads((generated / 'project.json').read_text())
    from .names_table import receipt_aliases
    from .schematic_bus import member_name
    if isinstance(decap, (str, Path)):
        decap = json.loads(Path(decap).read_text())
    prep = prepare(project['family'], project['variant'], graph=graph, binding=binding, decap=decap_from(decap))
    if not prep['equivalence']['equivalent']:
        raise ValueError('packaged hierarchy is not equivalent to the graph: ' + json.dumps(prep['equivalence'])[:300])
    dec_applied = prep['decap_override']
    res = build(prep['packaged'], binding, cell)
    names = dict(prep['names'], top=res['top'])
    black_boxes = [b['cell'] for b in res['black_boxes']]
    if names['naming'] == 'v2':
        checked = verify_names(res['text'], names, black_boxes)
        res['problems'].extend(checked['differences'])
    fab = graph.get('fabrication', {})
    if fab.get('status') != 'applied':
        res['problems'].append('graph has no applied fabrication rules (%s): geometry not on the PDK grid' % fab.get('status', 'missing'))
    if res['problems'] and not allow_ideal:
        raise ValueError('not an LVS source: ' + '; '.join(res['problems'][:8]))
    from . import hierarchy as hier
    split = None
    if hier.mode_of(graph, hierarchy) == hier.SPLIT:
        if names['naming'] != 'v2':
            raise ValueError('hierarchy split needs naming v2 (NAMING.md 12.1)')
        pk, split, names, built = split_view(prep, graph, binding, project, cell, decap)
        res = dict(built, problems=res['problems'])
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(res['text'])
    svrf = Path(svrf) if svrf else out.with_suffix('.lvsbox.svrf')
    svrf.write_text(svrf_fragment(res, binding))
    hcells = out.with_suffix('.hcells')
    hcells.write_text(''.join('%s %s\n' % (c, c) for g, c in res['hierarchy'].items() if c != res['top']))
    names_path = out.with_suffix('.names.json')
    write_json(names_path, names)
    mos_path = out.with_suffix('.mos_models.json')         # api 1.13: layout / CDL PDK device vs design sim model
    write_json(mos_path, res['mos_models'])
    return {'naming': names['naming'], 'aliases': receipt_aliases(graph, prep['spec']),
            'names': str(names_path), 'names_sha256': sha256(names_path), 'cdl': str(out), 'mos_models': str(mos_path), 'svrf': str(svrf), 'hcells': str(hcells), 'top': res['top'],
            'black_boxes': [{'cell': b['cell'], 'ports': b['ports']} for b in res['black_boxes']],
            'hierarchy': res['hierarchy'], 'problems': res['problems'],
            'graph_hash': json.loads((generated / 'manifest.json').read_text()).get('graph_hash') if (generated / 'manifest.json').is_file() else None,
            'unused_ports': [member_name(p) for p in unused_ports(graph)], 'decap': dec_applied,
            'hierarchy_mode': hier.SPLIT if split else hier.FLAT, 'split': split}


def unused_ports(graph):
    used = {str(n) for i in graph['instances'] for n in i.get('nodes', {}).values()}
    return [p['name'] for p in graph['ports'] if p['name'] not in used]


# ---------------------------------------------------------------- comparison with a native auCdl netlist

def parse(text):
    """{cell: {'ports': [...], 'devices': {inst: (model, nets, {param: float})}}} of a CDL file."""
    from .schematic_bus import netlist_member

    cells, cur = {}, None
    joined = re.sub(r'\n\+', ' ', text)
    for raw in joined.splitlines():
        line = raw.strip()
        if not line or line.startswith('*'):
            continue
        tok = line.split()
        if tok[0].upper() == '.SUBCKT':
            cur = cells.setdefault(tok[1], {'ports': [netlist_member(t) for t in tok[2:] if '=' not in t], 'devices': {}})
            continue
        if tok[0].upper() == '.ENDS':
            cur = None
            continue
        if cur is None or tok[0].startswith('.'):
            continue
        name = tok[0]
        pos = [t for t in tok[1:] if '=' not in t and not t.startswith('$') and t != '/']
        kv = {}
        for t in tok[1:]:
            if '=' in t and not t.startswith('$'):
                k, v = t.split('=', 1)
                try:
                    kv[k.lower()] = parse_number(v)
                except ValueError:
                    kv[k.lower()] = v
        if name[0] in 'Xx':
            cur['devices'][name[1:]] = (pos[-1] if pos else None, pos[:-1], kv)
        elif name[0] in 'Mm' and len(pos) in (4, 5):
            model = pos[4] if len(pos) == 5 else next(
                (t[2:-1] for t in tok[1:] if t.startswith('$[') and t.endswith(']')), 'M')
            cur['devices'][name] = (model, pos[:4], kv)
        else:
            kind = name[0].upper()
            # R a b [sub] <value>: every node before the value (a 3-terminal resistor's substrate included)
            nets = (pos[:-1] if len(pos) >= 3 else pos[:2]) if kind == 'R' else pos[:2] if kind in ('L', 'C') else (
                [] if kind == 'K' else pos)
            cur['devices'][name] = (kind, nets, kv)
    for cell in cells.values():
        for inst, (model, nets, params) in cell['devices'].items():
            cell['devices'][inst] = (model, [netlist_member(net) for net in nets], params)
    return cells


def verify_names(text, names, black_boxes=()):
    """Compare each CDL cell with the naming table. Source black boxes have only ports."""
    from .names_table import cell_nets
    from .schematic_bus import BIT

    cells = parse(text)
    interface_pins = {p['name'] for p in names.get('interface_pins', [])}
    interfaces = {row['suffix']: set(row['ports']) for row in names['cells']}
    expected = cell_nets(names)
    top = names['top']
    problems = []
    wanted_cells = set()
    for suffix, scope in expected.items():
        cell = top + ('_' + suffix if suffix else '')
        wanted_cells.add(cell)
        if cell not in cells:
            problems.append(cell + ': missing from CDL')
            continue
        found = set(cells[cell]['ports'])
        for model, nets, _ in cells[cell]['devices'].values():
            found.update(nets)
        wanted = interfaces[suffix] if cell in black_boxes else scope
        if found != wanted:
            problems.append('%s: missing nets %s, extra nets %s' % (cell, sorted(wanted - found), sorted(found - wanted)))
        if names['naming'] == 'v2':
            bad = sorted(n for n in found if re.match(r'_?NET\d|N_\d+$|X_\d+$', n, re.IGNORECASE) or (
                not (suffix.startswith('IND_') and n.startswith('z') and n in wanted)
                and (not (re.fullmatch(r'[A-Z_][A-Z0-9_]{0,23}', n) or BIT.fullmatch(n))
                     # GND is the shield / ring pin of an inductor cell, never a net elsewhere
                     or (n == 'GND' and not (suffix.startswith('IND_') and n in interfaces[suffix])) or ('__' in n and n not in interface_pins)
                     or n.startswith(('BB_', 'RPEX_', 'CPEX_')) or (n in _RESERVED and n not in interfaces[suffix]))))
            if bad:
                problems.append('%s: invalid v2 nets %s' % (cell, bad))
    for cell in sorted(set(cells) - wanted_cells):
        problems.append(cell + ': unexpected CDL cell')
    return {'equal': not problems, 'cells': len(cells), 'differences': problems}


_RESERVED = {'TOP', 'B', 'D', 'G', 'S', 'BIAS', 'AUX', 'MAIN', 'CT', 'PCT', 'SCT', 'P1', 'P2', 'S1', 'S2'}


def compare(ours, native, black_boxes, params=('lr', 'wr', 'nr', 'lt', 'wt', 'lay', 'mimflag', 'l', 'w', 'm', 'nv', 'nh', 's', 'stm', 'spm'),
            *, boxed_descendants=()):
    """Compare devices and ports, skipping definitions inside an intentionally boxed ancestor."""
    a, b = parse(Path(ours).read_text()), parse(Path(native).read_text())
    for cell in boxed_descendants:
        a.pop(cell, None)
        b.pop(cell, None)

    def by_port(cells, model, nets):
        # subcircuit calls: compare port -> net (the native netlister orders subckt ports alphabetically)
        if model in cells and len(cells[model]['ports']) == len(nets):
            return dict(zip(cells[model]['ports'], nets))
        return nets
    diffs = []
    for cell, ca in a.items():
        cb = b.get(cell)
        if cb is None:
            diffs.append('%s: missing in native' % cell)
            continue
        if sorted(ca['ports']) != sorted(cb['ports']):
            diffs.append('%s: ports %s vs %s' % (cell, ca['ports'], cb['ports']))
        if cell in black_boxes:
            continue
        if set(ca['devices']) != set(cb['devices']):
            diffs.append('%s: instances differ %s / %s' % (cell, sorted(set(ca['devices']) - set(cb['devices']))[:5], sorted(set(cb['devices']) - set(ca['devices']))[:5]))
        for inst in set(ca['devices']) & set(cb['devices']):
            ma, na, pa = ca['devices'][inst]
            mb, nb, pb = cb['devices'][inst]
            if ma != mb or by_port(a, ma, na) != by_port(b, mb, nb):
                diffs.append('%s/%s: %s %s vs %s %s' % (cell, inst, ma, na, mb, nb))
            # Sim-only CDF parameters can be emitted on a magnetic black-box call.
            if ma in black_boxes and ma == mb:
                continue
            for k in params:
                if k in pa or k in pb:
                    va, vb = pa.get(k), pb.get(k)
                    if not (isinstance(va, float) and isinstance(vb, float) and abs(va - vb) <= 1e-9 * max(abs(va), 1e-30)):
                        diffs.append('%s/%s: %s %s vs %s' % (cell, inst, k, va, vb))
    for cell in set(b) - set(a):
        diffs.append('%s: only in native' % cell)
    return {'equal': not diffs, 'cells': len(a), 'devices': sum(len(c['devices']) for c in a.values()), 'differences': diffs[:40]}
