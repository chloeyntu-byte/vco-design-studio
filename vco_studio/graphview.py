"""Circuit graph page: one cell of the packaged hierarchy at a time, every device wired.

The data is the packaged schematic hierarchy of the design (``schematic.prepare``: the top cell and the module cells
below it), so the cells and instances are the ones the native export builds. The
drawing is an automatic channel layout (no positions from the Virtuoso plan): devices sit in rows on both sides of a
routing channel, every net is a drawn wire with junction dots at the device pins, its name at the wire end, cell ports
as flags. Nets that span several bands run through a trunk on the left. So no device is left with label-only
connections and every pin is on a wire of its net.

Every device card names its instance and the PDK device it becomes (role -> lib/cell of the binding; ``ideal`` for
analogLib primitives; Flux structure and pre-simulation model tier for a magnetic cell). Clicking a card shows the
instance path, cell, PDK lib/cell/view, terminal -> net connections and every parameter (generated value and the PDK
parameter name through the binding ``parameter_map``).

Pure functions (``package``, ``layout_cell``, ``device_info``) are display-only: they never change the graph or the
netlist and are tested without a display.
"""
from __future__ import annotations

import copy
import json
import math
import re

from .common import ROOT
from . import fieldwork_tk as fw

SUPPLY = re.compile(r'^(VDD\w*|AVDD\w*|VCC\w*)$', re.I)
GROUND = re.compile(r'^(VSS\w*|AVSS\w*|GND\w*|PGS_GND|0|gnd!)$', re.I)

# layout units = canvas pixels at zoom 1
PITCH = 28          # pin spacing on a card edge
CARD_H = 82
CARD_MIN_W = 6 * PITCH
GAP = 2 * PITCH     # between cards in a row
TRACK = 19          # channel track pitch
CH_PAD = 18         # channel padding above / below the tracks
BAND_GAP = 46
TRUNK_STEP = 14
MIN_WHOLE_FIT = .5  # below this zoom the viewer stops shrinking a cell to the window and scrolls instead
TAP_ROOM = 14       # extra channel height above / below a wire with taps
MARGIN = 24
MAX_ROW_W = 1500

# card header fill per kind: the panel colour tinted with the kit series colours (dark theme)
KIND_STYLE = {
    'mos': fw._mix(fw.PANEL, fw.SERIES[0], .16), 'cap': fw._mix(fw.PANEL, fw.SERIES[3], .14),
    'res': fw._mix(fw.PANEL, fw.SERIES[1], .14), 'ind': fw._mix(fw.PANEL, fw.SERIES[5], .14),
    'magnet': fw._mix(fw.PANEL, fw.SERIES[5], .22), 'module': fw._mix(fw.PANEL, fw.SERIES[4], .16),
    'short': fw.RAISED, 'mutual': fw._mix(fw.PANEL, fw.SERIES[2], .14), 'source': fw.RAISED, 'other': fw.RAISED,
}


def text_w(text, size=9):
    """Width estimate of a canvas string in pixels (CJK twice a Latin character)."""
    def one(ch):
        if ord(ch) > 0x2e80:
            return 12.5
        if ch in 'ijlt.,:;|!\' ':
            return 3.4
        if ch.isupper() or ch in 'mw_':
            return 7.4
        return 6.2
    return sum(one(ch) for ch in str(text)) * size / 9.0


def clip(text, width, size=9):
    text = str(text)
    if text_w(text, size) <= width:
        return text
    while text and text_w(text + '…', size) > width:
        text = text[:-1]
    return text + '…'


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


def package(family, variant, graph, binding=None):
    """Display model of a design: {'top', 'cells': {name: cell graph}, 'tree', 'reference', 'packaged', 'error'}.
    Uses the schematic package selected by the project hierarchy and falls back to the graph's own
    subcircuits when the structure has no packaging. Never mutates the inputs."""
    graph = copy.deepcopy(graph)
    reference = not binding_complete(graph, binding)
    draw_binding = reference_binding() if reference else copy.deepcopy(binding)
    error = None
    try:
        from .schematic import prepare
        from .hierarchy import SPLIT, mode_of
        cell = graph.get('name', 'TOP') if mode_of(graph) == SPLIT else None
        packaged = prepare(family, variant, graph=graph, binding=draw_binding, logical_split_cell=cell)['packaged']
    except Exception as exc:  # noqa: BLE001 - no packaging (or an unsupported design): the raw graph hierarchy
        error = '%s: %s' % (type(exc).__name__, exc)
        packaged = copy.deepcopy(graph)
    from .schematic_bus import drawing_graph
    display_graph = drawing_graph(packaged)
    cells = {display_graph.get('name', 'TOP'): display_graph}
    for sub in _walk_subs(display_graph):
        cells.setdefault(sub['name'], sub)
    top = packaged.get('name', 'TOP')
    return {'top': top, 'cells': cells, 'tree': _tree(top, cells), 'reference': reference,
            'packaged': packaged, 'error': error, 'family': family, 'variant': variant}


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
        from .native import IDEAL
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
            from .pdkparams import netlist_values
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
        from .pdkparams import role_rows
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
        rows.append(('Ideal shorts are drawn as taps on the wire; tick Show ideal shorts to draw them as devices.\n', 'note'))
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
              'taps on the wire.\n', 'body')]
    return rows


# ------------------------------------------------------------------------------------------------ layout
def _order(cards, nets):
    """Linear device order: the packaged order, greedily regrouped so that devices sharing a (non-supply, low fan-out)
    net are neighbours."""
    if len(cards) <= 2:
        return list(cards)

    def links(card):
        return {n for t, n in card['pins'] if net_class(n) == 'signal' and len(nets.get(n, ())) <= 8}
    rest = list(cards)
    order = [rest.pop(0)]
    while rest:
        recent = set().union(*(links(c) for c in order[-2:]))
        best = max(range(len(rest)), key=lambda i: (len(links(rest[i]) & recent), -i))
        if not links(rest[best]) & recent:
            best = 0
        order.append(rest.pop(best))
    return order


def _natural(name):
    return [int(t) if t.isdigit() else t for t in re.split(r'(\d+)', str(name))]


def family_key(inst):
    """Devices of one kind share a key (``CTB#_MAIN`` for the bit cells of an array, ``short``) and sit together."""
    role = inst.get('role', '')
    if role == 'subckt':
        return 'M:' + re.sub(r'\d+', '#', str(inst.get('master')))
    if role in ('short', 'mutual'):
        return role
    return role + ':' + re.sub(r'\d+', '#', inst['name'])


def _families(order):
    """The device order regrouped: every family (family_key) at the position of its first member, members in
    natural name order."""
    groups, keys = {}, []
    for c in order:
        k = family_key(c['inst'])
        if k not in groups:
            groups[k] = []
            keys.append(k)
        groups[k].append(c)
    return [sorted(groups[k], key=lambda c: _natural(c['name'])) for k in keys]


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


def layout_cell(cell, ctx=None, cells=None, max_row=MAX_ROW_W, show_shorts=False, text_scale=1.0):
    """Channel layout of one cell. Returns {'cards', 'segments', 'trunks', 'flags', 'labels', 'taps', 'dots', 'size',
    'group', 'shorts'}; every pin of every card lies on a wire of its net.

    Ideal shorts (``short`` = analogLib iprobe, e.g. SHORT_* instances) are not drawn as devices unless
    ``show_shorts``: the nets they join are one wire (``group``: net -> drawn net) and every joined net is a named tap
    on it (a small flag for a cell port). Devices of one family (array bits, shorts) sit together on one row.
    ``text_scale`` (>= 1) widens every space reserved for text: the viewer passes how much larger than nominal the
    (minimum-size) fonts are at the zoom the drawing will be shown at, so names still fit when zoomed out."""
    ts = max(1.0, float(text_scale))
    ctx = ctx or {}
    ports = _ports(cell)
    group, shorts = ({}, []) if show_shorts else short_groups(cell)

    def G(n):
        return group.get(str(n), str(n))
    insts = [i for i in cell.get('instances', []) if show_shorts or i.get('role') != 'short']
    cards = []
    for inst in insts:
        title, line2, line3 = card_lines(inst, ctx, cells)
        pins = [(t, str(n)) for t, n in (inst.get('nodes') or {}).items()] if inst.get('role') != 'mutual' else []
        # terminal names sit inside the card edge; long names are staggered on two rows and widen the pin pitch
        term_w = max([text_w(t, 8) * 1.2 * ts + 10 for t, _n in pins] or [0])
        stagger = term_w > PITCH
        pitch = max(PITCH, PITCH * int(math.ceil(term_w / (2.0 * PITCH))) if stagger else PITCH)
        width = max(CARD_MIN_W if inst.get('role') != 'short' else 4 * PITCH, len(pins) * pitch + PITCH,
                    40 + max(text_w(title, 10) + 6, text_w(line2, 9), text_w(line3, 8.5)) * ts + 12)
        width = int(math.ceil(width / PITCH) * PITCH)
        cards.append({'name': inst['name'], 'inst': inst, 'kind': kind_of(inst, cells), 'lines': (title, line2, line3),
                      'pins': pins, 'w': width, 'h': CARD_H * ts, 'ts': ts, 'pitch': pitch, 'stagger': stagger})
    bus_labels = {net: term for c in cards for term, net in c['pins'] if ',' in net and ':' in term}
    bus_ports = {net for net in bus_labels if set(net.split(',')) <= set(ports)}
    vector_members = {bit for net in bus_ports for bit in net.split(',')}
    ports = [n for n in ports if n not in vector_members] + sorted(bus_ports)
    nets = {}
    for c in cards:
        for _t, n in c['pins']:
            nets.setdefault(G(n), []).append(c['name'])
    from .schematic_order import cell_role, port_side, slots

    role = cell_role(cell, cells or {}, top='family' in cell or cell.get('hierarchy') == 'flat')
    positions = slots(insts, role, cells or {}) if role and role != 'bank' else {}
    if positions:
        bands = [[] for _ in range(max(row for _, row in positions.values()) // 2 + 1)]
        for card in cards:
            col, row = positions[card['name']]
            card.update(band=row // 2, side='top' if row % 2 == 0 else 'bottom', column=col)
            bands[card['band']].append(card)
    else:
        families = _families(_order(cards, {n: v for n, v in nets.items()}))
        # bands: each band = a top row + channel + bottom row. A family goes whole onto the shorter row that holds it
        # (else the other row, else a new band); a family wider than a row fills rows one after the other.
        bands, widths = [[]], {'top': 0, 'bottom': 0}

        def put(c, side):
            bands[-1].append(c)
            widths[side] += c['w'] + GAP
            c['band'], c['side'] = len(bands) - 1, side
        for fam in families:
            need = sum(c['w'] + GAP for c in fam) - GAP
            short_side = 'top' if widths['top'] <= widths['bottom'] else 'bottom'
            other = 'bottom' if short_side == 'top' else 'top'
            if need <= max_row or len(fam) == 1:
                if not widths[short_side] or widths[short_side] + need <= max_row:
                    side = short_side
                elif widths[other] + need <= max_row:
                    side = other
                else:
                    bands.append([])
                    widths = {'top': 0, 'bottom': 0}
                    side = 'top'
                for c in fam:
                    put(c, side)
                continue
            side = short_side if not widths[short_side] else other if not widths[other] else None
            if side is None:
                bands.append([])
                widths = {'top': 0, 'bottom': 0}
                side = 'top'
            for c in fam:
                if widths[side] and widths[side] + c['w'] > max_row:
                    if side == 'top' and not widths['bottom']:
                        side = 'bottom'
                    else:
                        bands.append([])
                        widths = {'top': 0, 'bottom': 0}
                        side = 'top'
                put(c, side)
        if not bands[-1] and len(bands) > 1:
            bands.pop()
    # the wires: drawn nets (short groups joined) with their pins; joined nets / ports become taps
    members = {}
    for n in set(group) | {n for c in cards for _t, n in c['pins']} | set(ports):
        members.setdefault(G(n), set()).add(n)
    band_of_net = {}
    for c in cards:
        for _t, n in c['pins']:
            band_of_net.setdefault(G(n), set()).add(c['band'])
    for g, ms in members.items():
        if g not in band_of_net and (len(ms) > 1 or g in ports):
            band_of_net[g] = {0}          # joined nets and unused ports are drawn in the first band
    cross = sorted([n for n, bs in band_of_net.items() if len(bs) > 1],
                   key=lambda n: (net_class(n) != 'supply', net_class(n) != 'ground', n))
    flag_w = {n: int(text_w(bus_labels.get(n, n), 8.5) * 1.6 * ts) + 24 for n in ports}
    lab_w = {}

    def label_w(n):
        if n not in lab_w:
            lab_w[n] = int(text_w(bus_labels.get(n, n), 8.5) * 1.5 * ts) + 16
        return lab_w[n]
    column_ports = ({p['name']: port_side(p, role) for p in cell.get('ports', []) if isinstance(p, dict)}
                    if positions else {})
    if positions:
        column_ports.update((net, 'left') for net in bus_ports)
    cross_flag = max([w for n, w in flag_w.items() if n in column_ports or n in cross] or [0])
    x0 = MARGIN + (cross_flag + 10 if cross_flag else 0) + len(cross) * TRUNK_STEP + (12 if cross else 0)
    trunk_x = {n: x0 - 12 - i * TRUNK_STEP for i, n in enumerate(cross)}

    def place_rows():
        if positions:
            stride = max(c['w'] for c in cards) + GAP
            origin = x0 - (min(c['column'] for c in cards) - .5) * stride
            for c in cards:
                c['x'] = origin + c['column'] * stride - c['w'] / 2
        else:
            for b in range(len(bands)):
                for side, off in (('top', 0), ('bottom', PITCH // 2)):
                    x = x0 + off
                    for c in [c for c in bands[b] if c['side'] == side]:
                        c['x'] = x
                        x += c['w'] + GAP
        for c in cards:
            step = c['pitch'] // PITCH
            slots = c['w'] // PITCH
            start = (slots - (len(c['pins']) - 1) * step - 1) // 2 if c['pins'] else 0
            c['pin_x'] = [c['x'] + PITCH // 2 + PITCH * (start + i * step) for i in range(len(c['pins']))]
    place_rows()
    # pin order of module / magnet cards: by the mean x of the other ends of each net (aligns a module's pins with
    # the devices they connect to); primitive terminals keep their natural order
    for _ in range(2):
        for c in cards:      # one card at a time against the current positions of the others (converges, no swap)
            if c['kind'] not in ('module', 'magnet') or len(c['pins']) < 3:
                continue
            xs = {}
            for o in cards:
                if o is not c:
                    for (t, n), x in zip(o['pins'], o['pin_x']):
                        xs.setdefault(G(n), []).append(x)

            def bary(pin, xs=xs):
                other = xs.get(G(pin[1]), [])
                return (sum(other) / len(other)) if other else 1e9
            c['pins'] = sorted(c['pins'], key=bary)
            place_rows()
    right_column = max((c['x'] + c['w'] for c in cards), default=x0) + 30
    # tracks per band channel (left-edge packing): name or port flag left of the wire, taps of joined nets right
    segments, labels, flags, trunks, dots, taps = [], [], [], [], [], []
    y = MARGIN
    seg_y = {}
    for b, band in enumerate(bands):
        top = [c for c in band if c['side'] == 'top']
        bottom = [c for c in band if c['side'] == 'bottom']
        for c in top:
            c['y'] = y
        ch_top = y + (CARD_H * ts if top else 0)
        pins_by_net = {}
        for c in band:
            for (t, n), x in zip(c['pins'], c['pin_x']):
                pins_by_net.setdefault(G(n), []).append((x, c['side'], c['name'], t))
        for g, bs in band_of_net.items():
            if b == min(bs) and g not in pins_by_net:
                pins_by_net[g] = []
        intervals = []
        for g, pins in pins_by_net.items():
            xs = [p[0] for p in pins] or [x0 + (flag_w.get(g) or label_w(g)) + 8]
            left, right = min(xs), max(xs)
            first = b == min(band_of_net.get(g, {b}))
            if g in trunk_x:
                lo, hi = trunk_x[g], right + label_w(g) + 6
                if g in ports and first:
                    lo = MARGIN
            elif g in ports:
                lo, hi = left - flag_w[g] - 4, right + 4
            else:
                lo, hi = left - label_w(g) - 4, right + 4
            if first and g in column_ports:
                if column_ports[g] == 'right':
                    hi = max(hi, right_column + flag_w[g])
                else:
                    lo = MARGIN
            # taps: every other net joined into this wire, alternately above / below the line
            tap_list = []
            if first:
                xt = hi + 10 if g in trunk_x else right + 16
                last = {'up': None, 'down': None}
                for k, m in enumerate(sorted(members.get(g, set()) - {g}, key=_natural)):
                    side = 'up' if k % 2 == 0 else 'down'
                    w = (flag_w[m] - 6) if m in ports else label_w(m) + 8
                    prev = last[side]
                    if prev is not None:
                        xt = max(xt, prev[0] + prev[1] + 8)
                    tap_list.append({'net': g, 'member': m, 'x': xt, 'side': side, 'w': w, 'port': m in ports,
                                     'shorts': [s['name'] for s in shorts if m in s['nets']]})
                    last[side] = (xt, w)
                    xt += 16
                if tap_list:
                    hi = max(t['x'] + t['w'] for t in tap_list) + 6
                    right = max(right, max(t['x'] for t in tap_list))
            frac = (sum(1 for p in pins if p[1] == 'bottom') / float(len(pins))) if pins else 0.5
            intervals.append({'net': g, 'lo': lo, 'hi': hi, 'left': left, 'right': right, 'pright': max(xs),
                              'pins': pins, 'frac': frac,
                              'taps': tap_list, 'pinless': not pins})
        intervals.sort(key=lambda r: (r['lo'], r['hi']))
        tracks = []
        for r in intervals:
            for tr in tracks:
                if tr['end'] + 10 < r['lo']:
                    tr['end'] = r['hi']
                    tr['items'].append(r)
                    break
            else:
                tracks.append({'end': r['hi'], 'items': [r]})
        tracks.sort(key=lambda tr: sum(r['frac'] for r in tr['items']) / len(tr['items']))
        ty = ch_top + CH_PAD - TRACK * ts
        prev_down = False
        for tr in tracks:
            up = any(t['side'] == 'up' for r in tr['items'] for t in r['taps'])
            ty += (TRACK + (TAP_ROOM if up else 0) + (TAP_ROOM if prev_down else 0)) * ts
            prev_down = any(t['side'] == 'down' for r in tr['items'] for t in r['taps'])
            for r in tr['items']:
                n = r['net']
                seg_y.setdefault(n, []).append(ty)
                x_from = trunk_x.get(n, r['left'])
                first = b == min(band_of_net.get(n, {b}))
                if n in column_ports and first:
                    right = column_ports[n] == 'right'
                    fx = right_column if right else MARGIN
                    edge = fx if right else fx + flag_w[n]
                    flags.append({'net': n, 'x': fx, 'y': ty, 'w': flag_w[n]})
                    segments.append({'net': n, 'pts': [(r['right'] if right else x_from, ty), (edge, ty)]})
                elif n in trunk_x and n in ports and first:
                    flags.append({'net': n, 'x': MARGIN, 'y': ty, 'w': flag_w[n]})
                    segments.append({'net': n, 'pts': [(MARGIN + flag_w[n], ty), (trunk_x[n], ty)]})
                end = max(r['right'], x_from)
                if end > x_from or len(r['pins']) > 1 or n in trunk_x:
                    segments.append({'net': n, 'pts': [(x_from, ty), (end, ty)]})
                if n in trunk_x:
                    labels.append({'net': n, 'x': max(r['pright'], x_from) + 5, 'y': ty, 'anchor': 'w',
                                   'w': label_w(n)})
                    dots.append({'net': n, 'x': trunk_x[n], 'y': ty})
                elif n in ports and n not in column_ports:
                    flags.append({'net': n, 'x': r['left'] - flag_w[n], 'y': ty, 'w': flag_w[n]})
                    if len(r['pins']) <= 1:
                        segments.append({'net': n, 'pts': [(r['left'] - 4, ty), (end, ty)]})
                elif n not in column_ports:
                    labels.append({'net': n, 'x': r['left'] - 5, 'y': ty, 'anchor': 'e', 'w': label_w(n)})
                    if len(r['pins']) <= 1:
                        segments.append({'net': n, 'pts': [(r['left'] - 4, ty), (end, ty)]})
                for t in r['taps']:
                    taps.append(dict(t, y=ty))
                    dots.append({'net': n, 'x': t['x'], 'y': ty})
                for x, side, name, term in r['pins']:
                    segments.append({'net': n, 'pin': (name, term), 'side': side, 'x': x, 'ty': ty,
                                     'py': ch_top if side == 'top' else None, 'pts': [(x, ty), (x, ty)]})
                    dots.append({'net': n, 'x': x, 'y': ty})
        bottom_y = max(ch_top + CH_PAD * 2, ty + CH_PAD + (TAP_ROOM * ts if prev_down else 0))
        names = {c['name'] for c in bottom}
        for c in bottom:
            c['y'] = bottom_y
        for s in segments:
            if 'pin' in s and s['py'] is None and s['pin'][0] in names:
                s['py'] = bottom_y
            if 'pin' in s and s['py'] is not None:
                s['pts'] = [(s['x'], s['py']), (s['x'], s['ty'])]
        y = bottom_y + (CARD_H * ts if bottom else 0) + BAND_GAP
    for n, x in trunk_x.items():
        ys = seg_y.get(n, [])
        if len(ys) > 1:
            trunks.append({'net': n, 'pts': [(x, min(ys)), (x, max(ys))]})
    # flags / names left of the first wire may reach past the margin: shift the whole drawing right
    lefts = [f['x'] for f in flags] + [l['x'] - l['w'] for l in labels if l['anchor'] == 'e'] + \
        [p[0] for seg in segments for p in seg['pts']]
    dx = max(0, MARGIN - min(lefts or [MARGIN]))
    if dx:
        for c in cards:
            c['x'] += dx
            c['pin_x'] = [x + dx for x in c['pin_x']]
        for seg in segments + trunks:
            seg['pts'] = [(x + dx, yy) for x, yy in seg['pts']]
            if 'x' in seg:
                seg['x'] += dx
        for item in flags + labels + dots + taps:
            item['x'] += dx
    right_edges = [c['x'] + c['w'] for c in cards] + [l['x'] + l['w'] for l in labels if l['anchor'] == 'w'] + \
                  [t['x'] + t['w'] + 4 for t in taps] + [f['x'] + f['w'] for f in flags] + [400]
    width = max(right_edges) + MARGIN
    height = y - BAND_GAP + MARGIN
    for c in cards:
        if c['kind'] == 'mutual':
            p = c['inst'].get('parameters') or {}
            c['couples'] = [p.get('ind1'), p.get('ind2')]
    return {'cards': cards, 'segments': segments, 'trunks': trunks, 'flags': flags, 'labels': labels, 'dots': dots,
            'taps': taps, 'size': (int(width), int(height)), 'ports': ports, 'group': group, 'shorts': shorts, 'role': role, 'bus_labels': bus_labels}


def check_layout(lay):
    """Every pin sits on a vertical drop that ends on a horizontal wire of its (drawn) net; every hidden ideal short
    joins nets drawn as one wire with a tap for the joined net; no two cards overlap."""
    problems = []
    horizontal = {}
    for s in lay['segments']:
        if 'pin' not in s:
            (xa, ya), (xb, yb) = s['pts']
            horizontal.setdefault(s['net'], []).append((min(xa, xb), max(xa, xb), ya))
    for s in lay['segments']:
        if 'pin' not in s:
            continue
        (x, py), (_x, ty) = s['pts']
        card = next(c for c in lay['cards'] if c['name'] == s['pin'][0])
        edge = card['y'] + card['h'] if card['side'] == 'top' else card['y']
        if abs(py - edge) > 0.5:
            problems.append('%s.%s: drop does not start on the card edge' % s['pin'])
        if not any(lo - 0.5 <= x <= hi + 0.5 and abs(yy - ty) < 0.5 for lo, hi, yy in horizontal.get(s['net'], [])) \
                and not len([d for d in lay['segments'] if d.get('net') == s['net'] and 'pin' in d]) == 1:
            problems.append('%s.%s: drop does not reach a wire of %s' % (s['pin'] + (s['net'],)))
    pins = {(c['name'], t) for c in lay['cards'] for t, _n in c['pins']}
    drawn = {s['pin'] for s in lay['segments'] if 'pin' in s}
    for missing in sorted(pins - drawn):
        problems.append('%s.%s: pin not wired' % missing)
    group = lay.get('group') or {}
    tapped = {(t['net'], t['member']) for t in lay.get('taps', [])}
    for sh in lay.get('shorts', []):
        reps = {group.get(n, n) for n in sh['nets']}
        if len(reps) != 1:
            problems.append('%s: joined nets drawn apart' % sh['name'])
            continue
        rep = reps.pop()
        if rep not in horizontal:
            problems.append('%s: joined net %s has no wire' % (sh['name'], rep))
        for n in sh['nets']:
            if n != rep and (rep, n) not in tapped:
                problems.append('%s: no tap for %s on %s' % (sh['name'], n, rep))
        for t in lay.get('taps', []):
            if t['net'] == rep and not any(lo - 0.5 <= t['x'] <= hi + 0.5 and abs(yy - t['y']) < 0.5
                                           for lo, hi, yy in horizontal.get(rep, [])):
                problems.append('tap %s is not on the wire %s' % (t['member'], rep))
    boxes = [(c['x'], c['y'], c['x'] + c['w'], c['y'] + c['h'], c['name']) for c in lay['cards']]
    for i, a in enumerate(boxes):
        for b in boxes[i + 1:]:
            if a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]:
                problems.append('cards %s and %s overlap' % (a[4], b[4]))
    from .schematic_place import _inside
    for wire in lay['segments'] + lay['trunks']:
        for a, b in zip(wire['pts'], wire['pts'][1:]):
            if a[0] != b[0] and a[1] != b[1]:
                problems.append('non-orthogonal wire ' + wire['net'])
            for x0, y0, x1, y1, name in boxes:
                if _inside(a, b, (x0, y0, x1, y1)):
                    problems.append('%s crosses %s' % (wire['net'], name))
    return problems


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
        from .passive_select import magnets, stock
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
_FONT_RATIO = {}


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
        ROW_CHOICES = (520, 700, 900, 1150, 1450, 1800, 2300, 3000)

        def _relayout(self):
            """Lay the cell out for the canvas: of a few row widths, the one whose whole drawing fits the window
            at the largest zoom (wide windows get long rows, tall windows more bands)."""
            cw, ch = max(300, self.canvas.winfo_width()), max(200, self.canvas.winfo_height())
            self._laid_for = (cw, ch)
            best = None
            for row in self.ROW_CHOICES:
                ts = 1.0
                for _ in range(6):           # text room for the zoom the drawing will be shown at (grows to fit)
                    lay = layout_cell(self.graph, self.ctx, self.design['cells'], max_row=row,
                                      show_shorts=self.show_shorts.get(), text_scale=ts)
                    w, h = lay['size']
                    fit = min((cw - 12) / float(w), (ch - 12) / float(h))
                    need = max(1.0, min(2.5, 8.0 / (8.5 * min(1.15, max(fit, .2)))))
                    if need <= ts + .03:
                        break
                    ts = max(need, ts * 1.08)
                if best is None or fit > best[0] + 1e-6:
                    best = (fit, lay)
                if w < row * .8:          # wider rows change nothing more
                    break
            self.min_fit = .2
            if best[0] < MIN_WHOLE_FIT:
                # too big for the window at a readable zoom: rows as wide as the window shows at that zoom, scroll
                # down for the rest
                ts = 8.0 / (8.5 * MIN_WHOLE_FIT)
                best = (MIN_WHOLE_FIT, layout_cell(self.graph, self.ctx, self.design['cells'],
                                                   max_row=(cw - 20) / MIN_WHOLE_FIT - 260, show_shorts=self.show_shorts.get(),
                                                   text_scale=ts))
                self.min_fit = MIN_WHOLE_FIT
            self.lay = best[1]

        def fit(self, whole=True):
            """Fit the whole drawing in the window (default) or, with ``whole=False``, its width (tall cells
            scroll)."""
            if not self.lay:
                return
            w, h = self.lay['size']
            cw, ch = max(50, self.canvas.winfo_width()), max(50, self.canvas.winfo_height())
            fit_w, fit_h = (cw - 12) / float(w), (ch - 12) / float(h)
            self.scale = max(getattr(self, 'min_fit', .2),
                             min(1.15, min(fit_w, fit_h) if whole else max(min(fit_w, fit_h), min(fit_w, 1.0))))
            self.user_zoom = False
            self.render()
            self.canvas.xview_moveto(0)
            self.canvas.yview_moveto(0)

        def _resized(self, _event):
            if self.lay and not self.user_zoom:
                self.after_idle(self._refit)

        def _refit(self):
            cw, ch = self.canvas.winfo_width(), self.canvas.winfo_height()
            old = getattr(self, '_laid_for', (0, 0))
            if self.graph and (abs(cw - old[0]) > 60 or abs(ch - old[1]) > 60):
                self._relayout()
            self.fit(True)

        def zoom(self, ratio, event=None):
            if not self.lay:
                return
            c = self.canvas
            ex, ey = (event.x, event.y) if event is not None else (c.winfo_width() / 2, c.winfo_height() / 2)
            wx, wy = c.canvasx(ex) / self.scale, c.canvasy(ey) / self.scale
            self.scale = max(.2, min(3.0, self.scale * ratio))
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
            lay, s, fam = self.lay, self.scale, self.font_family
            if not lay:
                return

            def P(x, y):
                return x * s, y * s

            def font(size, weight='normal'):
                return (fam, max(8, int(round(size * s))), weight) if weight != 'normal' else (fam, max(8, int(round(size * s))))
            for seg in lay['segments'] + lay['trunks']:
                color = WIRE[net_class(seg['net'])]
                pts = [v for p in seg['pts'] for v in P(*p)]
                if len(pts) == 4 and pts[0] == pts[2] and pts[1] == pts[3]:
                    continue
                wide = ',' in seg['net'] or (':' in seg['net'] and '<' in seg['net'])
                c.create_line(*pts, fill=color, width=max(1, (3 if wide else 1.6) * s),
                              tags=('wire', 'net:' + seg['net']), capstyle='round')
            r = max(1.5, 2.6 * s)
            for d in lay['dots']:
                x, y = P(d['x'], d['y'])
                color = WIRE[net_class(d['net'])]
                c.create_oval(x - r, y - r, x + r, y + r, fill=color, outline=color, tags=('dot', 'net:' + d['net']))
            for lab in lay['labels']:
                x, y = P(lab['x'], lab['y'])
                display = lay.get('bus_labels', {}).get(lab['net'], lab['net'])
                self._label(x, y, display, lab['w'] * s - 4, lab['anchor'], WIRE[net_class(lab['net'])],
                            font(8.5), ('netlabel', 'net:' + lab['net']), lab['net'])
            for f in lay['flags']:
                x, y = P(f['x'], f['y'])
                w, hh = f['w'] * s, max(7 * s, 7)
                pts = [x, y - hh, x + w - 8 * s, y - hh, x + w, y, x + w - 8 * s, y + hh, x, y + hh]
                tags = ('flag', 'net:' + f['net'])
                c.create_polygon(*pts, fill=FLAG_BG, outline=ACCENT, width=max(1, 1.2 * s), tags=tags)
                display = lay.get('bus_labels', {}).get(f['net'], f['net'])
                self._label(x + 5 * s, y, display, w - 14 * s, 'w', INK, font(8.5, 'bold'), tags,
                            'port ' + f['net'], background=False)
            for t in lay.get('taps', []):
                x, y = P(t['x'], t['y'])
                dy = (-1 if t['side'] == 'up' else 1) * max(10 * s, 11)
                tags = ('tap', 'net:' + t['net'], 'tap:' + t['member'])
                color = ACCENT if t['port'] else WIRE[net_class(t['net'])]
                c.create_line(x, y, x, y + dy * .55, fill=color, width=max(1, 1.2 * s), tags=tags)
                tip = '%s%s - joined to %s by ideal short %s' % ('port ' if t['port'] else '', t['member'], t['net'],
                                                                ', '.join(t['shorts']) or '-')
                if t['port']:
                    w, hh = t['w'] * s, max(6 * s, 6.5)
                    pts = [x, y + dy - hh, x + w - 6 * s, y + dy - hh, x + w, y + dy, x + w - 6 * s, y + dy + hh,
                           x, y + dy + hh]
                    c.create_polygon(*pts, fill=FLAG_BG, outline=ACCENT, width=max(1, s), tags=tags)
                    self._label(x + 4 * s, y + dy, t['member'], w - 11 * s, 'w', INK, font(8, 'bold'), tags,
                                tip, background=False)
                else:
                    self._label(x + 3 * s, y + dy, t['member'], t['w'] * s - 6, 'w', color, font(8), tags, tip)
            for card in lay['cards']:
                self._card(card)
            for tag in {t for item in c.find_all() for t in c.gettags(item) if t.startswith('net:')}:
                c.tag_bind(tag, '<Button-1>', lambda e, n=tag[4:]: self.select_net(n))
            for t in lay.get('taps', []):
                c.tag_bind('tap:' + t['member'], '<Button-1>',
                           lambda e, n=t['net'], m=t['member']: self.select_net(n, m))
            W, H = lay['size']
            c.configure(scrollregion=(-20, -20, W * s + 20, H * s + 20))
            if self.selected:
                self._highlight()

        SAMPLE = 'OUTN__B3 VDD_CT PGS_GND MAIN_B0 sn_aux'

        def _measure(self, text, fnt):
            """Pixel width of ``text`` in ``fnt``: the width estimate scaled by one real measurement per font (a Tk
            measure is slow with X core fonts: one per label would take seconds)."""
            ratio = _FONT_RATIO.get(fnt)
            if ratio is None:
                real = tkfont.Font(family=fnt[0], size=fnt[1], weight=fnt[2] if len(fnt) > 2 else 'normal')
                ratio = _FONT_RATIO[fnt] = real.measure(self.SAMPLE) / text_w(self.SAMPLE, 9) * 1.04
            return text_w(text, 9) * ratio

        def _label(self, x, y, text, avail, anchor, color, fnt, tags, tip, background=True):
            """A wire / port / tap name: whole when it fits ``avail`` px, else shortened with … and the full name
            on hover. Labels sit on a background patch so a crossing wire never runs through the letters."""
            c = self.canvas
            shown = str(text)
            if self._measure(shown, fnt) > avail:
                while len(shown) > 1 and self._measure(shown + '…', fnt) > avail:
                    shown = shown[:-1]
                shown += '…'
            item = c.create_text(x, y, text=shown, anchor=anchor, fill=color, font=fnt, tags=tags)
            if background:
                bb = c.bbox(item)
                if bb:
                    bg = c.create_rectangle(bb[0] - 1, bb[1], bb[2] + 1, bb[3], fill=BG, outline='', tags=tags)
                    c.tag_lower(bg, item)
            if shown != str(text) or tip != text:
                c.tag_bind(item, '<Enter>', lambda e, t=tip: self._tip(e, t))
                c.tag_bind(item, '<Leave>', lambda e: self.canvas.delete('tip'))
            return item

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

        def _card(self, card):
            c, s, fam = self.canvas, self.scale, self.font_family
            x, y, w, h = card['x'] * s, card['y'] * s, card['w'] * s, card['h'] * s
            tag = 'card:' + card['name']
            pin_side = 'bottom' if card['side'] == 'top' else 'top'
            c.create_rectangle(x, y, x + w, y + h, fill=fw.PANEL, outline=fw.MUTED, width=max(1, 1.2 * s),
                               tags=(tag, 'cardbox'))
            u = s * card.get('ts', 1.0)          # vertical text unit: follows the (minimum-size) fonts
            head_h = 34 * u
            hy = y + ((24 if card.get('stagger') else 14) * u if pin_side == 'top' else 0)
            c.create_rectangle(x + 1, hy + 1, x + w - 1, hy + head_h, fill=KIND_STYLE.get(card['kind'], fw.RAISED),
                               outline='', tags=(tag,))
            self._glyph(card['kind'], card['inst'], x + 18 * s, hy + head_h / 2 + 1, min(u, 1.2 * s + .2), tag)
            title, line2, line3 = card['lines']
            tx = x + 38 * s
            room = w - 44 * s
            f1, f2, f3 = (fam, max(8, int(round(10 * s))), 'bold'), (fam, max(8, int(round(9 * s)))), \
                (fam, max(8, int(round(8.5 * s))))
            self._label(tx, hy + 10 * u, title, room, 'w', INK, f1, (tag,), title, background=False)
            self._label(tx, hy + 25 * u, line2, room, 'w', MAGNET if card['kind'] == 'magnet' else fw.SERIES[0], f2,
                        (tag,), line2, background=False)
            if line3:
                self._label(x + 8 * s, hy + head_h + 11 * u, line3, w - 14 * s, 'w', MUTED, f3, (tag,), line3,
                            background=False)
            for k, ((term, _net), px) in enumerate(zip(card['pins'], card['pin_x'])):
                px *= s
                edge = y + h if pin_side == 'bottom' else y
                c.create_line(px, edge, px, edge + (-5 if pin_side == 'bottom' else 5) * s, fill=INK,
                              width=max(1, 1.4 * s), tags=(tag,))
                off = 11 + (10 if card.get('stagger') and k % 2 else 0)
                c.create_text(px, edge + (-off if pin_side == 'bottom' else off) * u, text=term,
                              fill=MUTED, font=(fam, max(8, int(round(7.5 * s)))), tags=(tag,))
            c.tag_bind(tag, '<Button-1>', lambda e, n=card['name']: self.select_device(n))
            if card['kind'] == 'module' or card['kind'] == 'magnet':
                c.tag_bind(tag, '<Double-Button-1>', lambda e, n=card['name']: self.enter(n))

        def _glyph(self, kind, inst, cx, cy, s, tag):
            c = self.canvas
            kw = dict(fill=INK, width=max(1, 1.5 * s), tags=(tag,))
            if kind == 'mos':
                c.create_line(cx - 3 * s, cy - 9 * s, cx - 3 * s, cy + 9 * s, **kw)
                c.create_line(cx + 1 * s, cy - 10 * s, cx + 1 * s, cy + 10 * s, **kw)
                c.create_line(cx + 1 * s, cy - 7 * s, cx + 9 * s, cy - 7 * s, cx + 9 * s, cy - 12 * s, **kw)
                c.create_line(cx + 1 * s, cy + 7 * s, cx + 9 * s, cy + 7 * s, cx + 9 * s, cy + 12 * s, **kw)
                c.create_line(cx - 3 * s, cy, cx - 11 * s, cy, **kw)
                if inst.get('role') == 'pmos':
                    c.create_oval(cx - 8 * s, cy - 2.5 * s, cx - 3 * s, cy + 2.5 * s, outline=INK, fill=fw.PANEL, tags=(tag,))
            elif kind == 'cap':
                c.create_line(cx - 7 * s, cy - 3 * s, cx + 7 * s, cy - 3 * s, **kw)
                c.create_line(cx - 7 * s, cy + 3 * s, cx + 7 * s, cy + 3 * s, **kw)
                c.create_line(cx, cy - 3 * s, cx, cy - 11 * s, **kw)
                c.create_line(cx, cy + 3 * s, cx, cy + 11 * s, **kw)
            elif kind == 'res':
                pts = [cx, cy - 12 * s]
                for k in range(6):
                    pts += [cx + (5 if k % 2 == 0 else -5) * s, cy - 9 * s + k * 3.6 * s]
                pts += [cx, cy + 12 * s]
                c.create_line(*pts, **kw)
            elif kind in ('ind', 'magnet'):
                for k in range(3):
                    c.create_arc(cx - 5 * s, cy - 11 * s + k * 7 * s, cx + 5 * s, cy - 4 * s + k * 7 * s, start=-90,
                                 extent=180, style='arc', outline=MAGNET if kind == 'magnet' else INK,
                                 width=max(1, 1.5 * s), tags=(tag,))
            elif kind == 'module':
                c.create_rectangle(cx - 9 * s, cy - 8 * s, cx + 9 * s, cy + 8 * s, outline=INK, width=max(1, 1.4 * s),
                                   tags=(tag,))
                c.create_line(cx - 5 * s, cy - 3 * s, cx + 5 * s, cy - 3 * s, **kw)
                c.create_line(cx - 5 * s, cy + 2 * s, cx + 5 * s, cy + 2 * s, **kw)
            elif kind == 'short':
                c.create_line(cx, cy - 12 * s, cx, cy + 12 * s, arrow='last', **kw)
            elif kind == 'mutual':
                c.create_text(cx, cy, text='K', fill=fw.SERIES[4], font=(self.font_family, max(6, int(13 * s)), 'bold'),
                              tags=(tag,))
            else:
                c.create_oval(cx - 8 * s, cy - 8 * s, cx + 8 * s, cy + 8 * s, outline=INK, width=max(1, 1.4 * s), tags=(tag,))

        # ---------------------------------------------------------------- selection
        def _reset_colors(self):
            c = self.canvas
            for item in c.find_withtag('wire') + c.find_withtag('dot'):
                net = next((t[4:] for t in c.gettags(item) if t.startswith('net:')), None)
                color = WIRE[net_class(net)] if net else INK
                if c.type(item) == 'line':
                    c.itemconfigure(item, fill=color, width=max(1, 1.6 * self.scale))
                else:
                    c.itemconfigure(item, fill=color, outline=color)
            for item in c.find_withtag('cardbox'):
                c.itemconfigure(item, outline=fw.MUTED, width=max(1, 1.2 * self.scale))

        def _paint_net(self, net):
            c = self.canvas
            for item in c.find_withtag('net:' + net):
                if c.type(item) == 'line':
                    c.itemconfigure(item, fill=ACCENT, width=max(2, 2.6 * self.scale))
                elif c.type(item) == 'oval':
                    c.itemconfigure(item, fill=ACCENT, outline=ACCENT)

        def _paint_card(self, name):
            for item in self.canvas.find_withtag('card:' + name):
                if 'cardbox' in self.canvas.gettags(item):
                    self.canvas.itemconfigure(item, outline=ACCENT, width=max(2, 2.4 * self.scale))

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
        from .catalog import default_project
        from .generator import make_graph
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
    design = package(project.get('family') or app.family_id, project.get('variant') or app.variant_id.get(), graph, binding)
    ctx = {'binding': binding, 'reference': design['reference'], 'magnets': magnet_context(project, models),
           'family': design['family'], 'variant': design['variant']}
    if design['reference']:
        note += ' PDK unbound: devices are shown by role.'
    return design, ctx, note
