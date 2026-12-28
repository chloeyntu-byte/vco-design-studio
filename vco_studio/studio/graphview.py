"""Interactive projection of the shared schematic layout and electrical hierarchy."""
from __future__ import annotations

import copy
import json
import math
import re

from ..kernel.common import ROOT
from ..kernel.vendored import fieldwork_tk as fw

SUPPLY = re.compile(r'^(VDD\w*|AVDD\w*|VCC\w*)$', re.I)
GROUND = re.compile(r'^(VSS\w*|AVSS\w*|GND\w*|PGS_GND|0|gnd!)$', re.I)


def eng(value):
    """1.97e-06 -> '1.97u'; strings (expressions) unchanged."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return str(value)
    if value == 0 or not math.isfinite(value):
        return format(value, 'g')
    if float(value).is_integer() and abs(value) < 1e6:
        return str(int(value))
    exp = int(math.floor(math.log10(abs(value)) / 3) * 3)
    exp = max(-18, min(12, exp))
    prefix = {-18: 'a', -15: 'f', -12: 'p', -9: 'n', -6: 'u', -3: 'm', 0: '', 3: 'k', 6: 'M', 9: 'G', 12: 'T'}[exp]
    return format(value / 10 ** exp, '.4g') + prefix


def net_class(net):
    net = str(net)
    return 'supply' if SUPPLY.match(net) else 'ground' if GROUND.match(net) else 'signal'


# ------------------------------------------------------------------------------------------------ hierarchy
def reference_binding():
    """The shipped fictional demo_a binding: packages a design whose binding has no masters (no PDK bound yet)."""
    return json.loads((ROOT / 'data' / 'pdk_bindings' / 'demo_a.json').read_text(encoding='utf-8'))


def _used_roles(graph):
    roles = set()
    for g in [graph] + list(_walk_subs(graph)):
        for inst in g.get('instances', []):
            if inst.get('ideal') or inst.get('role') in ('subckt', 'mutual', 'short', 'vsource', 'isource'):
                continue
            roles.add(inst.get('binding_role') or inst.get('role'))
    return roles


def _walk_subs(graph):
    for sub in graph.get('subcircuits', []):
        yield sub
        yield from _walk_subs(sub)


def binding_complete(graph, binding):
    roles = (binding or {}).get('roles') or {}
    return all((roles.get(r) or {}).get('library') and (roles.get(r) or {}).get('cell') for r in _used_roles(graph))


def _ports(cell):
    return [p['name'] if isinstance(p, dict) else str(p) for p in cell.get('ports', [])]


def _tree(top, cells):
    """[(path, depth, instance name, cell name)] in display order: the top, then every module instance below it."""
    rows = [('TOP', 0, 'TOP', top)]

    def walk(cell, path, depth, seen):
        for inst in cells[cell].get('instances', []):
            master = inst.get('master')
            if inst.get('role') == 'subckt' and master in cells and master not in seen:
                p = path + '/' + inst['name']
                rows.append((p, depth, inst['name'], master))
                walk(master, p, depth + 1, seen | {master})
    walk(top, 'TOP', 1, {top})
    return rows


def from_prepared(family, variant, prepared, *, reference=False, error=None):
    """Use the same prepared plan that the schematic writer receives."""
    from ..kernel.schematic_bus import drawing_graph

    packaged = prepared['packaged']
    display_graph = drawing_graph(packaged)
    top = display_graph.get('name', 'TOP')
    cells = {top: display_graph}
    for sub in _walk_subs(display_graph):
        cells.setdefault(sub['name'], sub)
    return {'top': top, 'cells': cells, 'tree': _tree(top, cells), 'reference': reference,
            'packaged': packaged, 'layout': prepared['layout'], 'error': error,
            'family': family, 'variant': variant}


def package(family, variant, graph, binding=None, project=None):
    """Prepare the display hierarchy and schematic once, without mutating the inputs. ``project``: its magnet selection
    gives the inductor symbols their shape and GND pin, as the native export does."""
    from ..kernel import schematic
    from ..kernel.hierarchy import SPLIT, mode_of

    graph = copy.deepcopy(graph)
    graph.setdefault('subcircuits', [])
    for cell in [graph, *_walk_subs(graph)]:
        cell['ports'] = [p if isinstance(p, dict) else {'name': p, 'direction': 'inputOutput'}
                         for p in cell.get('ports', [])]
    reference = not binding_complete(graph, binding)
    draw_binding = reference_binding() if reference else copy.deepcopy(binding)
    split = graph.get('name', 'TOP') if mode_of(graph) == SPLIT else None
    error = None
    try:
        prepared = schematic.prepare(family, variant, graph=graph, binding=draw_binding, logical_split_cell=split,
                                     magnets=_magnets(family, variant, graph, project))
    except Exception as exc:  # noqa: BLE001 - retain the raw graph when a pack cannot be loaded
        error = '%s: %s' % (type(exc).__name__, exc)
        prepared = {'packaged': graph, 'layout': schematic.build_layout(graph, {}, draw_binding)}
    return from_prepared(family, variant, prepared, reference=reference, error=error)


def _magnets(family, variant, graph, project):
    if project is None:
        return None
    from ..kernel import naming, passive_select
    try:
        return passive_select.drawn_magnets(dict(project, family=family, variant=variant, naming=naming.version(graph)))
    except (ValueError, KeyError, OSError):
        return None


def cell_label(design, path, inst, cell):
    """Hierarchy picker text: ``TOP · VCO_ClassB_NMOS``, ``GM``, ``CT_MAIN``."""
    if path == 'TOP':
        return 'TOP · ' + cell
    return inst if inst == cell else '%s · %s' % (inst, cell)


# ------------------------------------------------------------------------------------------------ devices
IDEAL_CELLS = {'short': 'iprobe', 'cap': 'cap', 'res': 'res', 'ind': 'ind', 'mutual': 'mind', 'vsource': 'vsource',
               'isource': 'isource'}


def _ideal_map(role):
    try:
        from ..kernel.native import IDEAL
        return dict((IDEAL.get(role) or {}).get('parameter_map') or {})
    except Exception:  # noqa: BLE001
        return {}


def is_magnet(inst, cells=None):
    master = str(inst.get('master') or '')
    if inst.get('role') != 'subckt':
        return False
    if master.startswith('IND_'):
        return True
    sub = (cells or {}).get(master) or {}
    return bool(sub.get('flux_inductor'))


def kind_of(inst, cells=None):
    role = inst.get('role', '')
    if role == 'subckt':
        return 'magnet' if is_magnet(inst, cells) else 'module'
    return {'nmos': 'mos', 'pmos': 'mos', 'cap': 'cap', 'res': 'res', 'ind': 'ind', 'short': 'short',
            'mutual': 'mutual', 'vsource': 'source', 'isource': 'source'}.get(role, 'other')


def device_pdk(inst, ctx):
    """{'library', 'cell', 'view', 'model', 'ideal', 'bound', 'role', 'parameter_map'} of a primitive instance; None for
    a module instance."""
    role = inst.get('role', '')
    if role == 'subckt':
        return None
    if inst.get('ideal') or role in ('mutual', 'short', 'vsource', 'isource'):
        return {'library': 'analogLib', 'cell': IDEAL_CELLS.get(role, role), 'view': 'symbol', 'model': None,
                'ideal': True, 'bound': True, 'role': role, 'parameter_map': _ideal_map(role)}
    brole = inst.get('binding_role') or role
    if ctx.get('reference'):
        return {'library': None, 'cell': None, 'view': None, 'model': None, 'ideal': False, 'bound': False,
                'role': brole, 'parameter_map': {}}
    b = ((ctx.get('binding') or {}).get('roles') or {}).get(brole) or {}
    return {'library': b.get('library'), 'cell': b.get('cell'), 'view': b.get('view', 'symbol'),
            'model': b.get('model'), 'ideal': False, 'bound': bool(b.get('library') and b.get('cell')), 'role': brole,
            'parameter_map': dict(b.get('parameter_map') or {}),
            'netlist_parameter_map': dict(b.get('netlist_parameter_map') or {}),
            'cdf': (b.get('provenance') or {}).get('metadata', {}).get('cdf', {}) or {}, 'binding_role': b}


def magnet_entry(inst, ctx):
    return (ctx.get('magnets') or {}).get(inst.get('name')) or {}


def key_params(inst):
    p = inst.get('parameters') or {}
    role = inst.get('role')
    pick = {'nmos': ('w', 'l', 'nf', 'm'), 'pmos': ('w', 'l', 'nf', 'm'), 'cap': ('c', 'nv', 'nh', 'w', 'l', 'm'),
            'res': ('r', 'w', 'l'), 'ind': ('l',), 'mutual': ('coupling',)}.get(role, ())
    out = ['%s=%s' % ('k' if k == 'coupling' else k, eng(p[k])) for k in pick if k in p]
    return ' '.join(out[:4])


def card_lines(inst, ctx, cells=None):
    """(title, PDK line, detail line) of a device card."""
    kind = kind_of(inst, cells)
    name = inst['name']
    if kind == 'magnet':
        m = magnet_entry(inst, ctx)
        structure = m.get('structure') or 'class default'
        return name, 'Flux: %s' % structure, 'model: %s · cell %s' % (m.get('model', 'ideal'), inst.get('master'))
    if kind == 'module':
        sub = (cells or {}).get(inst.get('master')) or {}
        count = len(sub.get('instances', []))
        return name, 'module %s' % inst.get('master'), ('%d inst · double-click to open' % count) if count else ''
    if kind == 'mutual':
        p = inst.get('parameters') or {}
        return name, 'analogLib/mind (ideal)', '%s ⇄ %s  k=%s' % (p.get('ind1', '?'), p.get('ind2', '?'),
                                                                eng(p.get('coupling', '?')))
    pdk = device_pdk(inst, ctx) or {}
    if pdk.get('ideal'):
        line = 'ideal · analogLib/%s' % pdk['cell']
    elif pdk.get('bound'):
        line = '%s/%s' % (pdk['library'], pdk['cell'])
    else:
        line = 'PDK unbound · role %s' % pdk.get('role')
    if inst.get('model_override'):
        line += ' (model %s)' % inst['model_override']
    return name, line, key_params(inst)


def mapped_parameters(inst, ctx):
    """Parameter rows of an instance as the netlist / native schematic write them: [{'name', 'value', 'cdf',
    'netlist', 'written', 'confirm', 'derived'}]. Values pass through the binding role's FinFET ``fin`` rule
    (pdkparams.netlist_values: ``w`` becomes fins per finger); ``cdf`` is the CDF name of ``parameter_map`` (the native
    schematic), ``netlist`` the Spectre name of ``netlist_parameter_map``; ``confirm`` marks a mapping the parameter
    recognition flags for the user (PDK page); ``derived`` the rows the fin rule made or dropped."""
    pdk = device_pdk(inst, ctx) or {}
    params = dict(inst.get('parameters') or {})
    if inst.get('role') == 'subckt':
        return [{'name': k, 'value': v, 'cdf': k, 'netlist': k, 'written': v, 'confirm': False, 'derived': None}
                for k, v in params.items()]
    role_b = pdk.get('binding_role') or {}
    written = params
    if not pdk.get('ideal') and role_b.get('fin'):
        try:
            from ..kernel.pdkparams import netlist_values
            written = netlist_values(role_b, params)
        except Exception:  # noqa: BLE001 - a broken fin rule is shown, not raised
            written = params
    pmap, nmap, cdf = pdk.get('parameter_map') or {}, pdk.get('netlist_parameter_map') or {}, pdk.get('cdf') or {}
    if pdk.get('ideal'):
        nmap = pmap
    flagged = _confirm_flags(pdk.get('role'), role_b) if pdk.get('bound') and not pdk.get('ideal') else set()
    rows = []
    for key in list(params) + [k for k in written if k not in params]:
        cdf_name = pmap.get(key) or (key if key in cdf else None)
        rows.append({'name': key, 'value': params.get(key, written.get(key)), 'cdf': cdf_name,
                     'netlist': nmap.get(key), 'written': written.get(key), 'confirm': key in flagged,
                     'derived': ('fin' if key not in params else 'dropped' if key not in written else None)})
    return rows


def _confirm_flags(role, b):
    """Canonical parameters of a binding role whose mapping the recognition flags for confirmation."""
    try:
        from ..kernel.pdkparams import role_rows
        return {r['canonical'] for r in role_rows({'roles': {role: b}}) if r.get('confirm')}
    except Exception:  # noqa: BLE001 - no recognition data for this role
        return set()


def mapping_source(ctx):
    """Where the parameter mapping comes from: the binding, or a user override file applied on top of it."""
    b = ctx.get('binding') or {}
    pid = b.get('pdk')
    pid = (pid.get('id') if isinstance(pid, dict) else pid) or b.get('name') or ''
    if b.get('parameter_overrides'):
        return 'user override file %s (applied on top of binding %s)' % (b['parameter_overrides'], pid)
    return 'parameter_map / netlist_parameter_map of binding %s' % pid


def connections(cell):
    nets = {}
    for inst in cell.get('instances', []):
        if inst.get('role') == 'mutual':
            continue
        for term, net in (inst.get('nodes') or {}).items():
            nets.setdefault(str(net), []).append((inst['name'], term))
    return nets


def device_info(inst, cell_name, path, cell, ctx, cells=None):
    """Info panel rows [(text, tag)] of one device (tags: h1, h2, key, mono, note, body)."""
    rows = []
    add = rows.append
    kind = kind_of(inst, cells)
    add((inst['name'] + '\n', 'h1'))
    add(('%s - in cell %s\n' % ({'mos': inst.get('role'), 'magnet': 'magnet (Flux)', 'module': 'module instance'}.get(kind, inst.get('role')),
                                cell_name), 'body'))
    add(('Path  %s/%s\n' % (path, inst['name']), 'mono'))
    add(('Device\n', 'h2'))
    if kind in ('module', 'magnet'):
        add(('module cell  %s (a schematic cell generated for this design)\n' % inst.get('master'), 'body'))
        if kind == 'magnet':
            m = magnet_entry(inst, ctx)
            add(('Flux structure  %s\n' % (m.get('structure') or 'not set (Flux class default)'), 'key'))
            add(('Source  %s\n' % (m.get('source') or 'structure pack default'), 'body'))
            add(('Pre-simulation model  %s%s\n' % (m.get('model', 'ideal'), (' (%s)' % m['model_text']) if m.get('model_text') else ''), 'key'))
            add(('Models: ideal = the graph\'s ideal L/k/R; quick / em / em_fit = the model set in the Passive structures dialog.\n', 'note'))
    else:
        pdk = device_pdk(inst, ctx) or {}
        if pdk.get('ideal'):
            add(('analogLib / %s / symbol (ideal device)\n' % pdk['cell'], 'key'))
        elif pdk.get('bound'):
            add(('PDK  %s / %s / %s\n' % (pdk['library'], pdk['cell'], pdk.get('view') or 'symbol'), 'key'))
            if pdk.get('model'):
                add(('Model  %s\n' % pdk['model'], 'body'))
        else:
            add(('PDK unbound (role %s): load or resolve a binding on the Device binding page to see lib/cell\n' % pdk.get('role'), 'note'))
        add(('Binding role  %s\n' % pdk.get('role'), 'body'))
        if inst.get('model_override'):
            add(('Simulation model override  %s (the native schematic uses the PDK device of the role)\n' % inst['model_override'], 'note'))
    nodes = inst.get('nodes') or {}
    if inst.get('role') == 'mutual':
        p = inst.get('parameters') or {}
        add(('Coupling\n', 'h2'))
        add(('%s ⇄ %s   k = %s (magnetic coupling, not an electrical connection)\n' % (p.get('ind1'), p.get('ind2'), p.get('coupling')), 'body'))
    elif nodes:
        nets = connections(cell)
        add(('Terminal -> net\n', 'h2'))
        for term, net in nodes.items():
            others = [n + '.' + t for n, t in nets.get(str(net), []) if n != inst['name']]
            port = '  [port]' if str(net) in _ports(cell) else ''
            add(('%-6s -> %s%s\n' % (term, net, port), 'mono'))
            if others:
                more = ' (%d in all)' % len(others) if len(others) > 4 else ''
                add(('    also %s%s\n' % (', '.join(others[:4]), more), 'dim'))
    params = mapped_parameters(inst, ctx)
    add(('Parameters (generated value -> PDK parameter name)\n', 'h2'))
    if not params:
        add(('no instance parameters\n', 'dim'))
    else:
        add(('name\tvalue\tCDF\tnetlist\n', 'phead'))
    for r in params:
        if r['derived'] == 'dropped':
            add(('%s\t%s\t(fin rule: not written)\n' % (r['name'], eng(r['value'])), 'prow'))
            continue
        add(('%s\t%s\t%s\t%s%s\n' % (r['name'], eng(r['written']), r['cdf'] or '-', r['netlist'] or '-',
                                    '  [confirm]' if r['confirm'] else ''), 'prow'))
    pdk = device_pdk(inst, ctx) or {}
    fin = (pdk.get('binding_role') or {}).get('fin')
    if isinstance(fin, dict):
        add(('FinFET: w is written as fins per finger, %s = w / %s (%s, %s…%s); nf stays the finger count\n'
             % (fin.get('canonical', 'nfin'), eng(fin.get('w_per_fin')), fin.get('rounding', 'round'),
                fin.get('min', 1), fin.get('max', '-')), 'note'))
    if any(r['confirm'] for r in params):
        add(('[confirm]: parameter recognition flags this mapping for confirmation (Device binding page, '
             'Device parameter mapping)\n', 'note'))
    if params and pdk.get('bound') and not pdk.get('ideal'):
        add(('Mapping source: %s\n' % mapping_source(ctx), 'dim'))
    if ctx.get('reference') and kind not in ('module', 'magnet'):
        add(('\nNo PDK bound: parameters are shown with their generated names; PDK names appear once a binding is loaded.\n', 'note'))
    return rows


def net_info(net, cell_name, cell, group=None):
    """Info rows of a net; with ``group`` (layout_cell's ideal-short joins) also the nets joined to it."""
    nets = connections(cell)
    net = str(net)
    rows = [(net + '\n', 'h1'), ('net - cell %s%s\n' % (cell_name, ' - cell port' if net in _ports(cell) else ''), 'body'),
            ('Connections (%d)\n' % len(nets.get(net, [])), 'h2')]
    for name, term in nets.get(net, []):
        rows.append(('%s.%s\n' % (name, term), 'mono'))
    group = group or {}
    rep = group.get(net, net)
    joined = sorted((n for n, r in group.items() if r == rep and n != net), key=_natural)
    if joined:
        rows.append(('Nets joined by ideal shorts (iprobe)\n', 'h2'))
        for n in joined:
            port = '  [port]' if n in _ports(cell) else ''
            rows.append(('%s%s\n' % (n, port), 'mono'))
        rows.append(('Ideal shorts appear as continuous links; Show ideal shorts displays their symbols.\n', 'note'))
    return rows


def cell_info(design, path, cell_name, ctx):
    cell = design['cells'][cell_name]
    insts = cell.get('instances', [])
    nets = connections(cell)
    rows = [(cell_name + '\n', 'h1'), ('Path %s\n' % path, 'mono'),
            ('%d instances - %d nets - %d ports\n' % (len(insts), len(nets), len(_ports(cell))), 'body')]
    if ctx.get('reference'):
        rows.append(('No PDK bound yet: devices are shown by role; load a binding to see the actual lib/cell.\n', 'note'))
    if design.get('error'):
        rows.append(('The structure pack packaging failed (%s); the graph\'s own hierarchy is shown.\n' % design['error'][:200], 'note'))
    rows += [('How to use\n', 'h2'), ('Click a device for its instance, PDK device and parameters; click a wire for its net; '
                                      'double-click a module to open it.\n', 'body'),
             ('Scroll to zoom, drag to pan; Fit window / Fit width reset the view. Ideal shorts (SHORT_*) are drawn as '
              'continuous links when hidden.\n', 'body')]
    return rows


# ------------------------------------------------------------------------------------------------ layout
def _natural(name):
    return [int(t) if t.isdigit() else t for t in re.split(r'(\d+)', str(name))]


def short_groups(cell):
    """{net: representative net} of the nets joined by ideal shorts (iprobe ``short`` instances) and the shorts
    [{'name', 'nets'}]. The representative is the member with most device pins (then the shorter name)."""
    parent = {}

    def find(a):
        parent.setdefault(a, a)
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a
    shorts = []
    for inst in cell.get('instances', []):
        if inst.get('role') == 'short':
            nets = [str(n) for n in (inst.get('nodes') or {}).values()]
            shorts.append({'name': inst['name'], 'nets': nets})
            for n in nets[1:]:
                parent[find(nets[0])] = find(n)
    pins = {}
    for inst in cell.get('instances', []):
        if inst.get('role') not in ('short', 'mutual'):
            for n in (inst.get('nodes') or {}).values():
                pins[str(n)] = pins.get(str(n), 0) + 1
    members = {}
    for n in list(parent):
        members.setdefault(find(n), []).append(n)
    rep = {}
    for ms in members.values():
        best = sorted(ms, key=lambda n: (-pins.get(n, 0), len(n), _natural(n)))[0]
        for n in ms:
            rep[n] = best
    return rep, shorts


def layout_cell(cell, layout, cells=None, show_shorts=False):
    """Project schematic coordinates into canvas space with a uniform scale and a flipped y axis."""
    from collections import defaultdict
    from ..kernel.schematic import _on_segment

    plan = layout['cells'][cell['name']]['schematic']
    points = [tuple(p) for w in plan['wires'] for p in w['pts']]
    points += [tuple(p['xy']) for p in plan['pins']]
    for item in plan['instances']:
        x0, y0, x1, y1 = item['bbox']
        points.extend(((x0, y0), (x1, y1)))
    xs, ys = zip(*(points or [(0, 0)]))
    unit = 96
    horizontal_margin, vertical_margin = 115, 35

    def project(point):
        x, y = point
        return ((x - min_x) * unit + horizontal_margin, (max_y - y) * unit + vertical_margin)

    min_x, max_y = min(xs), max(ys)
    group, shorts = ({}, []) if show_shorts else short_groups(cell)
    hidden = {s['name'] for s in shorts}
    by_name = {inst['name']: inst for inst in cell['instances']}
    segments = [dict(w, pts=[project(p) for p in w['pts']], net=group.get(w['net'], w['net']))
                for w in plan['wires']]
    cards = []
    for item in plan['instances']:
        pins = item['pins']
        inst = by_name[item['name']]
        if item['name'] in hidden:
            net = next(iter(inst['nodes'].values()))
            segments.append({'net': group.get(net, net), 'pts': [project(p) for p in pins.values()],
                             'short': True})
            continue
        x0, y0, x1, y1 = item['bbox']
        x, y = project((x0, y1))
        cards.append({'name': item['name'], 'inst': inst, 'placed': item, 'x': x, 'y': y,
                      'w': (x1 - x0) * unit, 'h': (y1 - y0) * unit,
                      'kind': kind_of(inst, cells), 'pins': list(inst['nodes'].items()),
                      'pin_xy': {term: project(p) for term, p in pins.items()}})

    # Dot only actual branches, keeping bends and ordinary pin endpoints clear.
    edges = defaultdict(list)
    for wire in plan['wires']:
        edges[wire['net']].extend((tuple(a), tuple(b)) for a, b in zip(wire['pts'], wire['pts'][1:]))
    dots = []
    for net, paths in edges.items():
        arms = defaultdict(int)
        for a, b in paths:
            arms[a] += 1
            arms[b] += 1
        for point, count in arms.items():
            if count >= 3 or (count == 1 and any(point not in (a, b) and _on_segment(point, a, b)
                                                  for a, b in paths)):
                dots.append((group.get(net, net), project(point)))
    return {'size': ((max(xs) - min_x) * unit + 2 * horizontal_margin,
                     (max_y - min(ys)) * unit + 2 * vertical_margin),
            'plan': plan, 'shapes': layout['shapes'], 'project': project, 'unit': unit,
            'cards': cards, 'segments': segments, 'dots': dots, 'group': group, 'shorts': shorts}


def check_layout(lay):
    """Check the underlying shared plan."""
    from ..kernel.schematic import connectivity_check
    from ..kernel.schematic_place import geometry_errors

    return connectivity_check(lay['plan'])['errors'] + geometry_errors(lay['plan'])


# ------------------------------------------------------------------------------------------------ context
def magnet_context(project, model_texts=None):
    """{magnet instance: {'structure', 'source', 'model', 'model_text', 'cell', 'class'}} of a project: the structure
    selected in ``magnetics`` else the pack default (layout template / magnets.json), the pre-simulation model tier of
    ``simulation.passive_model``."""
    out = {}
    family, variant = project.get('family'), project.get('variant')
    if not (family and variant):
        return out
    try:
        from ..kernel.passive_select import magnets, stock
        rows = magnets(family, variant, project.get('naming') or 'v2')
    except Exception:  # noqa: BLE001 - a structure without packaging has no magnet table
        return out
    sel = project.get('magnetics') or {}
    pm = (((project.get('simulation') or {}).get('passive_model') or {}).get('magnets')) or {}
    for m in rows:
        entry = sel.get(m['name']) or {}
        structure, source = entry.get('structure'), 'project selection (Passive structures…)'
        if any(entry.get(k) for k in ('params', 'legs', 'pgs', 'ring', 'mode')):
            source += ', parameters changed'
        if not structure:
            try:
                st = stock(family, variant, m['name'], m['class'])
            except Exception:  # noqa: BLE001
                st = {'structure': None, 'source': 'unknown'}
            structure = st.get('structure')
            source = 'structure pack default (%s)' % st.get('source') if structure else 'Flux class default (not set by the pack)'
        rec = pm.get(m['name']) if isinstance(pm.get(m['name']), dict) else {}
        out[m['name']] = {'structure': structure, 'source': source, 'model': rec.get('kind', 'ideal'),
                          'model_text': (model_texts or {}).get(m['name']), 'cell': m['cell'], 'class': m['class']}
    return out


# ------------------------------------------------------------------------------------------------ Tk widgets


def _tk_classes():
    import tkinter as tk
    from tkinter import ttk, font as tkfont

    INK = fw.TEXT
    WIRE = {'signal': fw.SERIES[0], 'supply': fw.ERR, 'ground': fw.SERIES[3]}
    ACCENT = fw.accent('vco')
    MUTED = fw.DIM
    BG = fw.tk_plot_colors()['bg']
    FLAG_BG = fw._mix(BG, ACCENT, .2)
    MAGNET = fw.SERIES[5]

    def info_tags(text, family):
        text.tag_configure('h1', font=(family, 13, 'bold'), foreground=INK, spacing3=4)
        text.tag_configure('h2', font=(family, 10, 'bold'), foreground=ACCENT, spacing1=10, spacing3=3)
        text.tag_configure('key', font=(family, 10, 'bold'), foreground=INK)
        text.tag_configure('body', foreground=INK)
        text.tag_configure('note', foreground=fw.WARN)
        text.tag_configure('dim', foreground=MUTED, font=(family, 9))
        text.tag_configure('mono', font=(family, 9), foreground=INK)
        text.tag_configure('prow', font=(family, 9), foreground=INK, tabs=(88, 148, 214))
        text.tag_configure('phead', font=(family, 8), foreground=MUTED, tabs=(88, 148, 214))

    def show_rows(text, rows):
        text.configure(state='normal')
        text.delete('1.0', 'end')
        for chunk, tag in rows:
            text.insert('end', chunk, tag)
        text.configure(state='disabled')

    class GraphViewer(ttk.Frame):
        """Hierarchy picker + wired channel drawing + device info panel."""

        def __init__(self, parent, on_refresh=None):
            super().__init__(parent)
            self.font_family = tkfont.nametofont('TkDefaultFont').actual()['family']
            self.design = None
            self.ctx = {}
            self.cell_name = None
            self.path = 'TOP'
            self.graph = {}
            self.lay = None
            self.scale = 1.0
            self.user_zoom = False
            self.selected = None
            self.on_refresh = on_refresh
            bar = ttk.Frame(self)
            bar.pack(fill='x', pady=(0, 4))
            ttk.Label(bar, text='Hierarchy').pack(side='left')
            self.selection = ttk.Combobox(bar, state='readonly', width=26)
            self.selection.pack(side='left', padx=6)
            self.selection.bind('<<ComboboxSelected>>', self._select)
            self.up_button = ttk.Button(bar, text='Up', command=self.go_up)
            self.up_button.pack(side='left')
            ttk.Button(bar, text='Fit width', command=lambda: self.fit(False)).pack(side='right')
            ttk.Button(bar, text='Fit window', command=lambda: self.fit(True)).pack(side='right')
            ttk.Button(bar, text='+', width=2, command=lambda: self.zoom(1.25)).pack(side='right')
            ttk.Button(bar, text='-', width=2, command=lambda: self.zoom(0.8)).pack(side='right')
            if on_refresh is not None:
                ttk.Button(bar, text='Redraw', command=on_refresh).pack(side='right', padx=(0, 8))
            note_row = ttk.Frame(self)
            note_row.pack(fill='x')
            self.count = ttk.Label(note_row, foreground=MUTED)
            self.count.pack(side='right', padx=4)
            # ideal shorts (iprobe) are joined into the wire by default; this draws them as small devices
            self.show_shorts = tk.BooleanVar(value=False)
            ttk.Checkbutton(note_row, text='Show ideal shorts', variable=self.show_shorts,
                            command=self._shorts_toggled).pack(side='right', padx=(0, 8))
            self.source_note = tk.StringVar(value='')
            ttk.Label(note_row, textvariable=self.source_note, foreground=fw.WARN).pack(side='left')
            panes = ttk.Panedwindow(self, orient='horizontal')
            panes.pack(fill='both', expand=True, pady=(4, 0))
            left = ttk.Frame(panes)
            right = ttk.Frame(panes, width=300)
            panes.add(left, weight=4)
            panes.add(right, weight=1)
            self._panes = panes
            panes.bind('<Configure>', self._initial_sash)
            left.rowconfigure(0, weight=1)
            left.columnconfigure(0, weight=1)
            self.canvas = tk.Canvas(left, background=BG, highlightthickness=0)
            self.canvas.grid(row=0, column=0, sticky='nsew')
            xbar = ttk.Scrollbar(left, orient='horizontal', command=self.canvas.xview)
            ybar = ttk.Scrollbar(left, command=self.canvas.yview)
            xbar.grid(row=1, column=0, sticky='ew')
            ybar.grid(row=0, column=1, sticky='ns')
            self.canvas.configure(xscrollcommand=xbar.set, yscrollcommand=ybar.set)
            c = self.canvas
            c.bind('<ButtonPress-1>', self._press)
            c.bind('<B1-Motion>', lambda e: c.scan_dragto(e.x, e.y, gain=1))
            c.bind('<ButtonRelease-1>', self._release)
            c.bind('<ButtonPress-2>', lambda e: c.scan_mark(e.x, e.y))
            c.bind('<B2-Motion>', lambda e: c.scan_dragto(e.x, e.y, gain=1))
            c.bind('<Button-4>', lambda e: self.zoom(1.15, e))
            c.bind('<Button-5>', lambda e: self.zoom(1 / 1.15, e))
            c.bind('<MouseWheel>', lambda e: self.zoom(1.15 if e.delta > 0 else 1 / 1.15, e))
            c.bind('<Configure>', self._resized)
            ttk.Label(right, text='Details', font=(self.font_family, 10, 'bold')).pack(anchor='w', padx=4)
            holder = ttk.Frame(right)
            holder.pack(fill='both', expand=True)
            self.info = tk.Text(holder, wrap='word', relief='flat', background=fw.RAISED, foreground=INK,
                                padx=8, pady=6, width=36, spacing1=1, spacing2=3, spacing3=1,
                                font=(self.font_family, 9))
            iscroll = ttk.Scrollbar(holder, command=self.info.yview)
            self.info.configure(yscrollcommand=iscroll.set)
            iscroll.pack(side='right', fill='y')
            self.info.pack(side='left', fill='both', expand=True)
            info_tags(self.info, self.font_family)
            show_rows(self.info, [('Select a device to see its instance, PDK device, terminal nets and parameters.\n', 'body')])
            self._press_at = None

        # ---------------------------------------------------------------- data
        def _initial_sash(self, event):
            if event.width > 400 and getattr(self, '_last_w', None) != event.width:
                self._last_w = event.width
                self._panes.sashpos(0, event.width - int(min(320, max(200, event.width * 0.26))))

        def clear(self):
            self.design, self.ctx, self.cell_name, self.lay, self.graph = None, {}, None, None, {}
            self.selection.configure(values=[])
            self.selection.set('')
            self.canvas.delete('all')
            self.count.configure(text='')

        def set_design(self, design, ctx, keep_path=True):
            """Show a design; a redraw of the same cell keeps the selection and a user zoom."""
            previous = self.path if keep_path else 'TOP'
            selected, zoomed, scale = self.selected, self.user_zoom, self.scale
            self.design, self.ctx = design, ctx or {}
            self.rows = design['tree']
            labels = ['    ' * depth + cell_label(design, path, inst, cell) for path, depth, inst, cell in self.rows]
            self.selection.configure(values=labels)
            index = next((i for i, row in enumerate(self.rows) if row[0] == previous), 0)
            self.show_index(index)
            if self.path != previous:
                return
            if zoomed:
                self.scale, self.user_zoom = scale, True
                self.render()
            if selected and selected[0] == 'card':
                self.select_device(selected[1])
            elif selected and selected[0] == 'net':
                self.select_net(selected[1])

        def set_graph(self, graph):
            """Compatibility: draw a bare graph (no PDK context)."""
            design = package(graph.get('family'), graph.get('variant'), graph, None)
            self.set_design(design, {'reference': True})

        def show_index(self, index):
            self.selection.current(index)
            self.path, _depth, _inst, self.cell_name = self.rows[index]
            self.graph = self.design['cells'][self.cell_name]
            self.selected = None
            self.up_button.configure(state='normal' if index else 'disabled')
            self._relayout()
            nets = connections(self.graph)
            self.count.configure(text='%d devices - %d nets' % (len(self.graph.get('instances', [])), len(nets)))
            show_rows(self.info, cell_info(self.design, self.path, self.cell_name, self.ctx))
            self.user_zoom = False
            self.fit(True)

        def _shorts_toggled(self):
            if self.graph:
                self.selected = None
                self._relayout()
                self.fit(True)

        def show_path(self, path, select=None):
            index = next((i for i, row in enumerate(self.rows) if row[0] == path), None)
            if index is None:
                return False
            self.show_index(index)
            if select:
                self.select_device(select)
            return True

        def _select(self, _event=None):
            if self.selection.current() >= 0 and self.design:
                self.show_index(self.selection.current())

        def go_up(self):
            if self.path != 'TOP':
                self.show_path(self.path.rsplit('/', 1)[0])

        def enter(self, name):
            self.show_path(self.path + '/' + name)

        # ---------------------------------------------------------------- view
        def _relayout(self):
            self.lay = layout_cell(self.graph, self.design['layout'], self.design['cells'],
                                   show_shorts=self.show_shorts.get())

        def fit(self, whole=True):
            """Fit the whole drawing in the window (default) or, with ``whole=False``, its width (tall cells
            scroll)."""
            if not self.lay:
                return
            w, h = self.lay['size']
            cw, ch = max(50, self.canvas.winfo_width()), max(50, self.canvas.winfo_height())
            fit_w, fit_h = (cw - 12) / float(w), (ch - 12) / float(h)
            self.scale = max(.05,
                             min(1.15, min(fit_w, fit_h) if whole else max(min(fit_w, fit_h), min(fit_w, 1.0))))
            self.user_zoom = False
            self.render()
            self.canvas.xview_moveto(0)
            self.canvas.yview_moveto(0)

        def _resized(self, _event):
            if self.lay and not self.user_zoom:
                self.after_idle(self._refit)

        def _refit(self):
            self.fit(True)

        def zoom(self, ratio, event=None):
            if not self.lay:
                return
            c = self.canvas
            ex, ey = (event.x, event.y) if event is not None else (c.winfo_width() / 2, c.winfo_height() / 2)
            wx, wy = c.canvasx(ex) / self.scale, c.canvasy(ey) / self.scale
            self.scale = max(.05, min(4.0, self.scale * ratio))
            self.user_zoom = True
            self.render()
            W, H = self.lay['size']
            sw, sh = W * self.scale + 40, H * self.scale + 40
            c.xview_moveto(max(0.0, (wx * self.scale - ex) / sw))
            c.yview_moveto(max(0.0, (wy * self.scale - ey) / sh))

        def _press(self, event):
            self.canvas.scan_mark(event.x, event.y)
            self._press_at = (event.x, event.y)

        def _release(self, event):
            if self._press_at and abs(event.x - self._press_at[0]) + abs(event.y - self._press_at[1]) < 4:
                item = self.canvas.find_withtag('current')
                if not item:
                    self.select_device(None)
            self._press_at = None

        def render(self):
            c = self.canvas
            c.delete('all')
            lay, s = self.lay, self.scale
            if not lay:
                return

            def draw_point(point):
                return tuple(p * s for p in lay['project'](point))

            for seg in lay['segments']:
                color = WIRE[net_class(seg['net'])]
                pts = [v * s for p in seg['pts'] for v in p]
                c.create_line(*pts, fill=color, width=max(1, (3 if seg.get('bus') else 1.6) * s),
                              tags=('wire', 'net:' + seg['net'], 'bus' if seg.get('bus') else 'scalar'))
            r = max(1.5, 2.6 * s)
            for net, (x, y) in lay['dots']:
                x, y = x * s, y * s
                color = WIRE[net_class(net)]
                c.create_oval(x - r, y - r, x + r, y + r, fill=color, outline=color, tags=('dot', 'net:' + net))
            for pin in lay['plan']['pins']:
                x, y = draw_point(pin['xy'])
                right = pin.get('side') == 'right'
                sign = 1 if right else -1
                net = lay['group'].get(pin['name'], pin['name'])
                tags = ('flag', 'net:' + net)
                c.create_polygon(x, y, x + sign * 5, y - 4, x + sign * 9, y - 4,
                                 x + sign * 9, y + 4, x + sign * 5, y + 4,
                                 fill=FLAG_BG, outline=ACCENT, tags=tags)
                c.create_text(x + sign * 13, y, text=pin['name'], anchor='w' if right else 'e',
                              fill=INK, font=self._font(.09, minimum=7), tags=tags)
            for point, (bus, member) in lay['plan'].get('bus_taps', {}).items():
                x, y = draw_point(point)
                c.create_rectangle(x - r, y - r, x + r, y + r, fill=ACCENT, outline='',
                                   tags=('net:' + member,))
            for lab in lay['plan']['labels']:
                if lab.get('hidden'):
                    continue
                x, y = draw_point(lab['xy'])
                angle = 90 if lab.get('orient') == 'R90' else 0
                net = lay['group'].get(lab['net'], lab['net'])
                just = lab.get('just', 'lowerLeft')
                anchor = {'lowerLeft': 'sw', 'lowerRight': 'se', 'upperLeft': 'nw', 'upperRight': 'ne'}[just]
                color = WIRE[net_class(net)]
                c.create_text(x, y, text=lab.get('display', lab['net']), angle=angle, anchor=anchor,
                              fill=color, font=self._font(lab.get('h', .0625)), tags=('netlabel', 'net:' + net))
            for card in lay['cards']:
                self._card(card, draw_point)
            for tag in {t for item in c.find_all() for t in c.gettags(item) if t.startswith('net:')}:
                c.tag_bind(tag, '<Button-1>', lambda e, n=tag[4:]: self.select_net(n))
            W, H = lay['size']
            c.configure(scrollregion=(-20, -20, W * s + 20, H * s + 20))
            if self.selected:
                self._highlight()

        def _font(self, height, minimum=5):
            return (self.font_family, -max(minimum, round(height * self.lay['unit'] * self.scale * 1.45)))

        def _tip(self, event, text):
            c = self.canvas
            c.delete('tip')
            x, y = c.canvasx(event.x) + 12, c.canvasy(event.y) + 14
            item = c.create_text(x + 4, y + 2, text=text, anchor='nw', fill=INK,
                                 font=(self.font_family, 9), tags=('tip',))
            bb = c.bbox(item)
            box = c.create_rectangle(bb[0] - 4, bb[1] - 2, bb[2] + 4, bb[3] + 2, fill=fw.RAISED, outline=fw.LINE,
                                     tags=('tip',))
            c.tag_lower(box, item)

        def _card(self, card, draw_point):
            from ..kernel.schematic import place_point
            from ..kernel.graph_symbols import primitive_shapes

            c, s = self.canvas, self.scale
            item = card['placed']
            tag = 'card:' + card['name']
            shapes = self.lay['shapes'].get(item['master']) or primitive_shapes(item, card['kind'])
            ink = MAGNET if card['kind'] == 'magnet' else INK

            def pt(p):
                return draw_point(place_point(item, *p))

            for shape in shapes:
                kind = shape['t']
                tags = (tag, 'device-shape')
                if kind == 'label':
                    label = shape.get('preview_text', shape['text'])
                    if label.startswith('[@'):
                        if label != '[@instanceName]':
                            continue
                        label = card['name']
                    x, y = pt(shape['xy'])
                    just = shape.get('just', 'centerCenter')
                    anchor = {'lowerCenter': 's', 'upperCenter': 'n', 'centerLeft': 'w',
                              'centerRight': 'e'}.get(just, 'center')
                    c.create_text(x, y, text=label, fill=MUTED if shape.get('layer') == 'pin' else ink,
                                  anchor=anchor, font=self._font(shape.get('h', .0625)), tags=(tag,))
                elif kind in ('rect', 'ellipse', 'arc'):
                    x0, y0, x1, y1 = shape['box']
                    a, b = pt((x0, y0)), pt((x1, y1))
                    bounds = (min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1]))
                    if kind == 'rect':
                        c.create_rectangle(*bounds, outline=ink, fill=BG if card['inst']['role'] == 'subckt' else '',
                                           width=max(1, 1.2 * s), tags=tags)
                    elif kind == 'ellipse':
                        c.create_oval(*bounds, outline=ink, width=max(1, 1.2 * s), tags=tags)
                    else:
                        angles = [math.radians(shape['start'] + i * (shape['stop'] - shape['start']) / 16)
                                  for i in range(17)]
                        arc = [pt(((x0 + x1 + (x1 - x0) * math.cos(a)) / 2,
                                   (y0 + y1 + (y1 - y0) * math.sin(a)) / 2)) for a in angles]
                        c.create_line(*[v for point in arc for v in point], fill=ink, tags=tags)
                else:
                    points = shape['pts'] + (shape['pts'][:1] if kind == 'poly' else [])
                    c.create_line(*[v for p in points for v in pt(p)], fill=ink, width=max(1, 1.2 * s), tags=tags)
            if not any(shape.get('text') == '[@instanceName]' for shape in shapes):
                x, y = draw_point(item['xy'])
                c.create_text(x, y - max(5, 12 * s), text=card['name'], anchor='s', fill=ink,
                              font=self._font(.08), tags=(tag,))
            for term, (x, y) in card['pin_xy'].items():
                x, y = x * s, y * s
                r = max(1, 1.8 * s)
                c.create_rectangle(x - r, y - r, x + r, y + r, fill=BG, outline=ink, tags=(tag,))
            c.tag_bind(tag, '<Button-1>', lambda e, n=card['name']: self.select_device(n))
            c.tag_bind(tag, '<Enter>', lambda e, t=card['name']: self._tip(e, t))
            c.tag_bind(tag, '<Leave>', lambda e: c.delete('tip'))
            if card['inst']['role'] == 'subckt':
                c.tag_bind(tag, '<Double-Button-1>', lambda e, n=card['name']: self.enter(n))

        # ---------------------------------------------------------------- selection
        def _reset_colors(self):
            c = self.canvas
            if not self.lay:
                return
            for item in c.find_withtag('wire') + c.find_withtag('dot'):
                net = next((t[4:] for t in c.gettags(item) if t.startswith('net:')), None)
                color = WIRE[net_class(net)] if net else INK
                if c.type(item) == 'line':
                    c.itemconfigure(item, fill=color, width=max(1, (3 if 'bus' in c.gettags(item) else 1.6) * self.scale))
                else:
                    c.itemconfigure(item, fill=color, outline=color)
            for card in self.lay['cards']:
                self._paint_card(card['name'], MAGNET if card['kind'] == 'magnet' else INK)

        def _paint_net(self, net):
            c = self.canvas
            for item in c.find_withtag('net:' + net):
                if c.type(item) == 'line':
                    c.itemconfigure(item, fill=ACCENT, width=max(2, 2.6 * self.scale))
                elif c.type(item) == 'oval':
                    c.itemconfigure(item, fill=ACCENT, outline=ACCENT)

        def _paint_card(self, name, color=ACCENT):
            c = self.canvas
            for item in c.find_withtag('card:' + name):
                if 'device-shape' in c.gettags(item):
                    c.itemconfigure(item, **{'fill' if c.type(item) == 'line' else 'outline': color})

        def _highlight(self):
            self._reset_colors()
            kind, name = self.selected
            if kind == 'net':
                self._paint_net(name)
                return
            group = self.lay.get('group') or {}
            card = next((c for c in self.lay['cards'] if c['name'] == name), None)
            if card is None:            # a hidden ideal short: its joined wire
                inst = next((i for i in self.graph.get('instances', []) if i['name'] == name), {})
                for net in (inst.get('nodes') or {}).values():
                    self._paint_net(group.get(str(net), str(net)))
                return
            self._paint_card(name)
            for _t, net in card['pins']:
                self._paint_net(group.get(net, net))
            for other in card.get('couples', []):
                self._paint_card(other)

        def select_device(self, name):
            if name is None:
                self.selected = None
                self._reset_colors()
                show_rows(self.info, cell_info(self.design, self.path, self.cell_name, self.ctx) if self.design else [])
                return
            inst = next((i for i in self.graph.get('instances', []) if i['name'] == name), None)
            if inst is None:
                return
            self.selected = ('card', name)
            self._highlight()
            show_rows(self.info, device_info(inst, self.cell_name, self.path, self.graph, self.ctx, self.design['cells']))

        def select_net(self, net, member=None):
            self.selected = ('net', net)
            self._highlight()
            show_rows(self.info, net_info(member or net, self.cell_name, self.graph, self.lay.get('group')))
            return 'break'

    class DeviceTable(ttk.Frame):
        """Every instance of the hierarchy as a tree table: path, kind, PDK device / Flux structure, key parameters,
        terminal -> net. Double-click opens the row in the circuit graph."""

        COLUMNS = (('pdk', 'PDK device / structure', 230), ('params', 'Key parameters', 200), ('nets', 'Terminal -> net', 420))

        def __init__(self, parent, viewer=None, open_graph=None):
            super().__init__(parent)
            self.viewer = viewer
            self.open_graph = open_graph
            top = ttk.Frame(self)
            top.pack(fill='x', pady=(0, 4))
            self.summary = ttk.Label(top, foreground=MUTED)
            self.summary.pack(side='left')
            ttk.Label(top, text='Double-click a row to open it in the circuit graph', foreground=MUTED).pack(side='right')
            holder = ttk.Frame(self)
            holder.pack(fill='both', expand=True)
            self.tree = ttk.Treeview(holder, columns=[c[0] for c in self.COLUMNS], show='tree headings')
            self.tree.heading('#0', text='Instance (hierarchy)')
            self.tree.column('#0', width=230, stretch=False)
            for key, title, width in self.COLUMNS:
                self.tree.heading(key, text=title)
                self.tree.column(key, width=width, stretch=key == 'nets')
            ys = ttk.Scrollbar(holder, command=self.tree.yview)
            xs = ttk.Scrollbar(holder, orient='horizontal', command=self.tree.xview)
            self.tree.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
            holder.rowconfigure(0, weight=1)
            holder.columnconfigure(0, weight=1)
            self.tree.grid(row=0, column=0, sticky='nsew')
            ys.grid(row=0, column=1, sticky='ns')
            xs.grid(row=1, column=0, sticky='ew')
            self.tree.bind('<Double-Button-1>', self._open)
            self.items = {}

        def set_design(self, design, ctx):
            self.tree.delete(*self.tree.get_children())
            self.items = {}
            cells = design['cells']
            counts = {'devices': 0, 'modules': 0}

            def add(parent, cell_name, path, seen):
                for inst in cells[cell_name].get('instances', []):
                    kind = kind_of(inst, cells)
                    title, line2, line3 = card_lines(inst, ctx, cells)
                    nets = ', '.join('%s->%s' % kv for kv in (inst.get('nodes') or {}).items())
                    if kind == 'magnet':
                        line3 = line3.split(' · ')[0]
                    iid = self.tree.insert(parent, 'end', text=inst['name'], values=(line2, line3, nets),
                                           open=path == 'TOP')
                    self.items[iid] = (path, inst['name'])
                    if inst.get('role') == 'subckt' and inst.get('master') in cells and inst['master'] not in seen:
                        counts['modules'] += 1
                        add(iid, inst['master'], path + '/' + inst['name'], seen | {inst['master']})
                    else:
                        counts['devices'] += 1
            root = self.tree.insert('', 'end', text='TOP · ' + design['top'], values=('', '', ''), open=True)
            self.items[root] = ('TOP', None)
            add(root, design['top'], 'TOP', {design['top']})
            self.summary.configure(text='%d devices - %d module instances%s' % (
                counts['devices'], counts['modules'], ' - PDK unbound (shown by role)' if ctx.get('reference') else ''))

        def clear(self):
            self.tree.delete(*self.tree.get_children())
            self.items = {}
            self.summary.configure(text='')

        def _open(self, _event=None):
            sel = self.tree.focus()
            if sel not in self.items:
                return
            path, name = self.items[sel]
            if self.open_graph:
                self.open_graph(path, name)

    return GraphViewer, DeviceTable


def GraphViewer(parent, **kw):
    return _tk_classes()[0](parent, **kw)


def DeviceTable(parent, **kw):
    return _tk_classes()[1](parent, **kw)


# ------------------------------------------------------------------------------------------------ Studio wiring
def _exported_drawing(generated, graph):
    """Read the prepared/verified drawing for this generated design, when present."""
    from pathlib import Path
    from ..kernel.common import electrical_hash
    from ..kernel.schematic import DRAWING_SCHEMA, restore_drawing

    folder = generated / 'native'
    for name in ('native-receipt.json', 'native-request.json'):
        try:
            from ..kernel import receiptio
            receipt = receiptio.load(folder / name)
            if receipt['status'] not in ('prepared', 'verified') or receipt['source_graph_hash'] != electrical_hash(graph):
                continue
            drawing = Path(receipt['schematic_layout']).resolve()
            if drawing.name != 'schematic-layout.json' or folder.resolve() not in drawing.parents:
                continue
            record = json.loads(drawing.read_text(encoding='utf-8'))
            if record.get('schema') != DRAWING_SCHEMA:
                continue
            layout = restore_drawing(record)
            packed = json.loads(drawing.with_name('packaged-graph.json').read_text(encoding='utf-8'))
            return {'packaged': packed, 'layout': layout}
        except (OSError, ValueError, KeyError):
            continue
    return None


def app_design(app, generated=None):
    """(design, ctx, note) of the Studio's current design: the generated design directory when given, else the draft
    project (falls back to the variant default project). Display only: nothing is written."""
    from pathlib import Path
    note = ''
    if generated is not None:
        gdir = Path(generated)
        graph = json.loads((gdir / 'graph.json').read_text(encoding='utf-8'))
        binding = json.loads((gdir / 'binding.json').read_text(encoding='utf-8')) if (gdir / 'binding.json').is_file() else None
        project = json.loads((gdir / 'project.json').read_text(encoding='utf-8')) if (gdir / 'project.json').is_file() else {}
        note = 'Generated design %s (matches its netlist).' % gdir.name
    else:
        from ..kernel.catalog import default_project
        from ..kernel.generator import make_graph
        note = 'Draft (not generated yet): topology and connections are what Generate writes; sizes are final at generation.'

        def fallback(binding):
            p = default_project(app.family_id, app.variant_id.get(), binding=binding)
            p['hierarchy'] = app.hierarchy.get()
            p.update({k: copy.deepcopy(v) for k, v in app.extra_project.items()
                      if k in ('magnetics', 'simulation', 'naming')})
            return p
        attempts = [lambda: app.collect_project(), lambda: fallback(app.binding), lambda: fallback(None)]
        last = None
        for attempt in attempts:
            try:
                project = attempt()
                graph, resolved = make_graph(copy.deepcopy(project))
                break
            except Exception as exc:  # noqa: BLE001 - a field being edited or a switch needing a binding: next try
                last = exc
        else:
            raise last
        binding = resolved.get('binding') or project.get('binding')
    models = {}
    try:
        models = app._model_states()
    except Exception:  # noqa: BLE001
        pass
    family = project.get('family') or app.family_id
    variant = project.get('variant') or app.variant_id.get()
    prepared = _exported_drawing(gdir, graph) if generated is not None else None
    if prepared:
        design = from_prepared(family, variant, prepared, reference=not binding_complete(graph, binding))
    else:
        design = package(family, variant, graph, binding, project)
    ctx = {'binding': binding, 'reference': design['reference'], 'magnets': magnet_context(project, models),
           'family': design['family'], 'variant': design['variant']}
    if design['reference']:
        note += ' PDK unbound: devices are shown by role.'
    return design, ctx, note
