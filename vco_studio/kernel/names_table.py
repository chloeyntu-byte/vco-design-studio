"""Build the shared schematic/LVS naming manifest from the packaged connectivity."""
from functools import lru_cache
import re

from . import naming
from .schematic_bus import interface_ports, member_aliases
from .common import ROOT, read_json

# register bits of the tail-resistor array (tailres.py): TAIL_B<k> (v1 tail_B<k>); not a bank register, so not in
# naming.BIT (whose v1 <-> v2 translation covers main / aux)
TAIL_BIT = re.compile(r'TAIL_B(\d+)', re.IGNORECASE)


def _bit(port):
    return bool(naming.BIT.fullmatch(port) or TAIL_BIT.fullmatch(port))


@lru_cache(maxsize=1)
def _roles():
    return read_json(ROOT / 'data/schematic/naming.json')


def port_direction(suffix, port):
    """Cadence directions. The manifest uses the contract's spelling for inout."""
    if not suffix:
        if port in ('OUTP', 'OUTN'):
            return 'output'
        if port == 'VDC' or _bit(port):
            return 'input'
    if suffix == 'ACTIVE' and (port == 'VDC' or _bit(port)):
        return 'input'
    if suffix.startswith('TR_') and re.fullmatch(r'B\d+', port):
        return 'input'
    if suffix.startswith(('CT_', 'CTU_', 'CTB')) and (port == 'SW' or re.fullmatch(r'B\d+', port)):
        return 'input'
    if suffix == 'BIAS':
        return {'OUT': 'output', 'VG': 'input', 'VDC': 'input'}.get(port, 'inputOutput')
    if suffix == 'INV' or suffix.startswith('INV_X'):
        return {'IN': 'input', 'OUT': 'output'}.get(port, 'inputOutput')
    return 'inputOutput'


def receipt_aliases(graph, spec):
    overrides = graph.get('provenance', {}).get('override_aliases', {})
    return {**graph.get('aliases', {}), **spec.get('naming_aliases', {}),
            **{'override:' + old: new for old, new in overrides.items()}}


def build_names(graph, packaged, spec, binding, family, variant, top='VCO_DUT'):
    from .lvs_cdl import is_magnetic
    from .schematic import _path_normalizer, default_spec_parts

    v2 = naming.version(graph) == 'v2'
    subs = {s['name']: s for s in packaged['subcircuits']}
    source_cells, _ = default_spec_parts(graph)
    graph_cells = {suffix: source for source, suffix in source_cells.items()}
    graph_cells.update({s['name']: s['name'] for s in graph['subcircuits'] if s['name'] not in source_cells})
    modules = {m['name']: m['members'] for m in spec.get('modules', [])}
    norm = _path_normalizer(packaged, spec)
    interface_nets = packaged.get('interface_nets', {})
    net_roles = _roles()['nets']
    classified = {}
    cells, instances, black_box_ports = {}, [], []
    bit_aliases = {}
    series = {}
    for cap in graph.get('fabrication', {}).get('fixed_caps', {}).get('caps', []):
        if cap['scheme'] == 'back_to_back_series':
            master, device = cap['path'].rsplit('/', 1)
            marker = {'net': device + ('_SM' if v2 else '_m'), 'role': 'series_mid', 'of': device}
            series.setdefault(master, {})[marker['net']] = marker

    def row_for(name, path, sub, parents):
        suffix = sub['name'] if path else ''
        master = graph_cells.get(suffix) if path else graph['name']
        if not path:
            scope = 'top'
        elif re.fullmatch(r'CT(?:U|B\d+)_(MAIN|AUX)', suffix):
            scope = 'bank_se' if naming.single_ended_aux(sub) else 'bank_diff'
        else:
            scope = suffix
        canon = name if v2 else naming.translate(name, family, variant, scope)
        legacy = naming.translate(name, family, variant, scope, reverse=True) if v2 else name
        if v2 and name == 'RTN' and suffix.endswith('_AUX'):
            legacy = naming.translate(name, family, variant, suffix, reverse=True)
        if v2 and (sub['name'] + '/' + name) in renamed_ports:
            legacy = renamed_ports[sub['name'] + '/' + name].rsplit('/', 1)[1]
        old_names = [legacy] if legacy != name else []
        port_names = {p['name'] for p in sub['ports']}
        marker = series.get(master, {}).get(name)
        if marker:
            cls, semantic = 'tank', 'series_mid'
            if v2:
                old_names = [marker['of'] + '_m']
        elif suffix == 'BIAS' and name in ('VG', 'VDC'):
            cls, semantic = net_roles['VG']
        elif path and name in port_names and name not in ('IN', 'OUT', 'SW', 'RTN') and not re.fullmatch(r'B\d+', name):
            cls, semantic = parents[name]['class'], parents[name]['semantic']
        elif suffix == 'BIAS' and name == 'OUT':
            cls, semantic = parents[name]['class'], parents[name]['semantic']
        elif canon in interface_nets:
            cls, semantic = net_roles[interface_nets[canon]]
        elif canon in net_roles:
            cls, semantic = net_roles[canon]
        elif _bit(canon):
            cls, semantic = 'ctrl', canon.lower()
        elif suffix.startswith('TR_') and re.fullmatch(r'SEG\d+(?:_\d+)?|BR\d+', canon):
            cls, semantic = 'dc', 'tail_segment_node'
        elif suffix.startswith('TR_') and re.fullmatch(r'SWG\d+', canon):
            cls, semantic = 'ctrl', 'switch_gate'
        elif re.fullmatch(r'B\d+', canon):
            cls, semantic = 'ctrl', 'bank_bit'
        elif scope in ('bank_diff', 'bank_se') and re.fullmatch(r'[A-Z0-9_]+_S\d+', canon):
            cls, semantic = 'tank_bank', 'bank_series_mid'
        elif path and is_magnetic(sub) and name.startswith('z'):
            cls, semantic = 'tank', 'winding_model_node'
        elif not v2:
            cls, semantic = 'rf', 'unknown'
        else:
            raise ValueError('Unclassified schematic net: %s/%s' % (path, name))
        row = {'path': path, 'name': name, 'class': cls, 'semantic': semantic, 'aliases': old_names}
        if marker:
            row.update(marker)
        if cls == 'dc':
            row['dc_terminals'] = ['PORT:' + name] if not path and name in port_names else []
        return row

    def terminal_names(inst):
        if inst['role'] in ('nmos', 'pmos'):
            terms = binding.get('roles', {}).get(inst['role'], {}).get('terminals', {})
            return [(term, terms.get(term, term.upper())) for term in ('d', 's')]
        if inst['role'] == 'res' and not inst.get('ideal'):
            terms = binding.get('roles', {}).get('res', {}).get('terminals', {})
            return [(term, terms.get(term, term.upper())) for term in ('p', 'n')]
        return ()

    renamed_ports = {v: k for k, v in spec.get('naming_aliases', {}).items() if '/' in k}

    def walk(sub, path='', parents=None, up=None):
        suffix = sub['name'] if path else ''
        ports = [p['name'] for p in sub['ports']]
        aliases = member_aliases(sub)
        if suffix not in cells:
            bit_aliases[suffix] = aliases
            cells[suffix] = {'suffix': suffix, 'graph': graph_cells.get(suffix) if path else graph['name'],
                             'ports': [aliases.get(p, p) for p in ports],
                             'oa_ports': [p['name'] for p in interface_ports(sub)],
                             'port_directions': {aliases.get(p, p): direction(suffix, p) for p in ports}}
        local = dict.fromkeys(ports)
        for inst in sub['instances']:
            local.update(dict.fromkeys(inst['nodes'].values()))
        rows = {n: row_for(n, path, sub, parents) for n in local}
        classified.update({(path, n): row for n, row in rows.items()})
        scopes = {n: [row] + ((up or {}).get(n) or []) for n, row in rows.items()}
        for inst in sub['instances']:
            name = inst['name']
            child_path = '/'.join(filter(None, (path, name)))
            electrical = norm(child_path.replace('/', '.')).replace('.', '/')
            item = {'packaged': child_path, 'graph': electrical}
            if path in ('', 'Active_TOP', 'Passive_TOP') and name in modules:
                # A wrapper is created by packaging. Its first member anchors the path;
                # graph_members records the entire group represented by that wrapper.
                item.update(graph=modules[name][0], graph_members=modules[name])
            instances.append(item)
            if inst['role'] == 'subckt':
                child = subs[inst['master']]
                item['cell'] = inst['master']
                links = {p: rows[net] for p, net in inst['nodes'].items()}
                if is_magnetic(child) and child.get('kind') != 'passive_top':
                    for p, net in inst['nodes'].items():
                        probe = 'BB_' + child_path.replace('/', '_') + '_' + p
                        black_box_ports.append({'inst': child_path, 'port': p, 'net': net, 'probe': probe})
                        for row in scopes[net]:
                            if row['class'] == 'dc':
                                row['dc_terminals'].append(probe)
                    walk(child, child_path, links)
                else:
                    walk(child, child_path, links, {p: scopes[net] for p, net in inst['nodes'].items()})
            elif not suffix.startswith(('CT_', 'CTU_', 'CTB', 'INV')):
                for term, label in terminal_names(inst):
                    for row in scopes[inst['nodes'][term]]:
                        if row['class'] == 'dc':
                            row['dc_terminals'].append(child_path + '.' + label)

    def direction(suffix, port):
        value = port_direction(suffix, port)
        return 'inout' if value == 'inputOutput' else value

    walk(packaged)
    port_rows = [dict(name=p['name'], dir=direction('', p['name']),
                      **{k: classified['', p['name']][k] for k in ('class', 'semantic')})
                 for p in packaged['ports']]
    for row in port_rows:
        row['name'] = bit_aliases[''].get(row['name'], row['name'])
    paths = {i['packaged']: i['cell'] for i in instances if 'cell' in i}
    for (path, name), row in classified.items():
        if name in (aliases := bit_aliases[paths.get(path, '')]):
            row['name'] = aliases[name]
            row['aliases'] = list(dict.fromkeys([name, *row['aliases']]))
    net_names = {row['name'] for row in classified.values()}
    pairs = []
    for a, b in _roles()['pairs']:
        scope = 'bank_diff' if a.startswith('BOT_') else 'top'
        if not v2:
            a, b = (naming.translate(n, family, variant, scope, reverse=True) for n in (a, b))
        if a in net_names and b in net_names:
            pairs.append([a, b])
    return {'schema': 'vco.names.v2', 'naming': naming.version(graph), 'family': family, 'variant': variant,
            'top': top, 'ports': port_rows, 'control_bit_aliases': {k: v for k, v in bit_aliases.items() if v},
            'nets': list(classified.values()), 'pairs': pairs,
            'cells': list(cells.values()), 'instances': instances, 'black_box_ports': black_box_ports}


def cell_nets(names):
    """Net-name sets keyed by cell suffix, including the top (empty suffix)."""
    paths = {'': ''}
    paths.update({i['packaged']: i['cell'] for i in names['instances'] if 'cell' in i})
    nets = {c['suffix']: set() for c in names['cells']}
    for row in names['nets']:
        nets[paths[row['path']]].add(row['name'])
    return nets
