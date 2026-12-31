"""Schematic packaging: hierarchy, symbols, placement, wires, preview and checks.

The electrical graph used for simulation is never modified.  A per-variant
packaging spec (packs/schematic/<family>/schematic/<variant>.json) groups top-level
primitives into reusable modules (inductor, gm core, bias, arrays). Layout rules
arrange these modules using the current symbol geometry.  `package()` returns an ordinary graph
(subcircuits + instances + ports) whose flattened netlist is proven identical
to the electrical graph by `equivalence()`.  `layout()` attaches symbol
shapes, instance placements and wires to every cell; `connectivity_check()`
extracts nets from that geometry with the same rules Virtuoso applies, so a
plan can be verified before any OA is written.  Native export consumes the
same layout, so preview, check and OA are one description.
"""
from __future__ import annotations
import copy
import json
import math
import re
from pathlib import Path

from .common import ROOT, read_json
from . import naming

GRID = 0.0625
SPEC_DIR = ROOT / 'data' / 'schematic'
MASTER_SYMBOLS = SPEC_DIR / 'master_symbols.json'

ORIENTS = ('R0', 'R90', 'R180', 'R270', 'MX', 'MY', 'MXR90', 'MYR90')


def snap(v):
    return round(round(float(v) / GRID) * GRID, 6)


def orient_point(orient, x, y):
    """Cadence orientation applied to a master-relative point (before translation)."""
    if orient == 'R0':
        return x, y
    if orient == 'R90':
        return -y, x
    if orient == 'R180':
        return -x, -y
    if orient == 'R270':
        return y, -x
    if orient == 'MX':
        return x, -y
    if orient == 'MY':
        return -x, y
    if orient == 'MXR90':   # mirror about x, then rotate 90
        return y, x
    if orient == 'MYR90':   # mirror about y, then rotate 90
        return -y, -x
    raise ValueError('Invalid orientation ' + str(orient))


def place_point(inst, x, y):
    ox, oy = orient_point(inst.get('orient', 'R0'), x, y)
    return round(inst['xy'][0] + ox, 6), round(inst['xy'][1] + oy, 6)


# ---------------------------------------------------------------- spec / packaging

def pack_dirs():
    """Override folders searched before the installed structure packs: $VCO_STUDIO_SCHEMATIC_DIR (os.pathsep list),
    each laid out <dir>/<family>/<variant>[.ui].json."""
    import os
    return [Path(p).expanduser() for p in os.environ.get('VCO_STUDIO_SCHEMATIC_DIR', '').split(os.pathsep) if p]


_PACK_KEYS = {'.json': 'schematic', '.ui.json': 'ui'}


def pack_file(family, variant, suffix='.json'):
    """Packaging spec (.json) or drawing (.ui.json) of a structure: $VCO_STUDIO_SCHEMATIC_DIR overrides first, then the
    family's schematic pack (packs/schematic/<family>/schematic/<variant>...). None when neither has it."""
    for d in pack_dirs():
        p = d / family / (variant + suffix)
        if p.is_file():
            return p
    from . import packs
    pack = packs.get(family)
    if pack is None or pack.kind != 'schematic' or variant not in [v['id'] for v in pack.variants()]:
        return None
    key = _PACK_KEYS.get(suffix)
    rel = pack.variant(variant).get(key) if key else None
    p = pack.path(rel) if rel else pack.path('schematic/' + variant + suffix)
    return p if p.is_file() else None


def spec_path(family, variant):
    return pack_file(family, variant) or SPEC_DIR / family / (variant + '.json')


def auto_spec(graph):
    """Packaging derived from the graph when no structure pack exists: every magnetic
    structure (windings joined by couplings, with their RSL/RPL loss) becomes an inductor
    cell, every cross-coupled transistor pair a gm cell; the top level is laid out
    automatically with label stubs."""
    insts = graph['instances']
    inds = [i['name'] for i in insts if i['role'] == 'ind']
    parent = {n: n for n in inds}

    def find(n):
        while parent[n] != n:
            parent[n] = parent[parent[n]]
            n = parent[n]
        return n
    for i in insts:
        if i['role'] == 'mutual':
            a, b = i['parameters']['ind1'], i['parameters']['ind2']
            if a in parent and b in parent:
                parent[find(a)] = find(b)
    groups = {}
    for n in inds:
        groups.setdefault(find(n), []).append(n)
    names = {i['name'] for i in insts}
    modules = []
    for k, (root, members) in enumerate(sorted(groups.items(), key=lambda kv: sorted(kv[1])[0])):
        mem = []
        for w in sorted(members):
            mem += [x for x in ('RSL' + w[1:], w, 'RPL' + w[1:]) if x in names]
        mem += [i['name'] for i in insts if i['role'] == 'mutual' and i['parameters']['ind1'] in members]
        tag = str(k + 1) if len(groups) > 1 else ''
        # a single magnet is the tank (L_TANK / IND_TANK, the names the structure packs use); several are numbered
        modules.append({'name': 'L_' + (tag or 'TANK'), 'cell': 'IND_' + (tag or 'TANK'),
                        'kind': 'inductor', 'members': mem, 'ports': None})
    mos = [i for i in insts if i['role'] in ('nmos', 'pmos')]
    used = set()
    for a in mos:
        for b in mos:
            if a is b or a['name'] in used or b['name'] in used or a['role'] != b['role']:
                continue
            if a['nodes']['g'] == b['nodes']['d'] and b['nodes']['g'] == a['nodes']['d']:
                used |= {a['name'], b['name']}
                cell = 'GM_' + a['role'][0].upper()
                modules.append({'name': cell, 'cell': cell, 'kind': 'gm', 'members': sorted([a['name'], b['name']]), 'ports': None})
    return {'id': 'auto', 'modules': modules, 'rename': {}, 'symbols': {}}


def load_spec(family, variant, graph=None):
    path = pack_file(family, variant)
    if path is not None:
        return read_json(path)
    if graph is None:
        from .catalog import get_variant
        graph = get_variant(family, variant)['graph']
    return auto_spec(graph)


def _nets_of(inst):
    return set(str(v) for v in inst.get('nodes', {}).values())


def package(graph, spec):
    """Return a new hierarchical graph; electrical graph is not modified.

    spec['modules'] = [{name, cell, members:[top instance names], ports:{port: top_net}|None,
                        port_order:[...]}]
    spec['rename'] = {old top instance name: new name}  (applies to top-level instances
                      that stay at top, e.g. ICT -> CT_MAIN)
    spec['cells'] = {graph subcircuit name: schematic cell suffix}
    """
    g = copy.deepcopy(graph)
    top_ports = {p['name'] for p in g['ports']}
    byname = {i['name']: i for i in g['instances']}
    assigned = {}
    modules = []
    for mod in spec.get('modules', []):
        members = mod['members']
        for m in members:
            if m not in byname:
                raise ValueError('Packaging module %s: unknown member %s' % (mod['name'], m))
            if m in assigned:
                raise ValueError('Instance %s packaged twice (%s, %s)' % (m, assigned[m], mod['name']))
            assigned[m] = mod['name']
        inner = [byname[m] for m in members]
        # magnetic coupling must stay inside one cell
        names = set(members)
        for inst in g['instances']:
            if inst['role'] == 'mutual':
                refs = {inst['parameters']['ind1'], inst['parameters']['ind2']}
                if refs & names and not (refs <= names and inst['name'] in names):
                    raise ValueError('Mutual %s crosses the boundary of module %s' % (inst['name'], mod['name']))
        inner_nets = set().union(*[_nets_of(i) for i in inner]) if inner else set()
        outer_nets = set()
        for inst in g['instances']:
            if inst['name'] not in names:
                outer_nets |= _nets_of(inst)
        external = sorted(n for n in inner_nets if n in outer_nets or n in top_ports)
        ports = mod.get('ports')
        if ports is None:
            ports = {n: n for n in external}
        bound = set(ports.values())
        if not (set(external) <= bound <= inner_nets):
            raise ValueError('Module %s ports %s must bind every external net %s (extra ports may expose internal nets only)' % (mod['name'], sorted(bound), external))
        # split ports: one net exposed as several ports (e.g. the two coil centre taps PCT / SCT of a
        # transformer that the graph joins in one node MID); every member terminal on that net is
        # assigned to the port whose 'port_members' list holds the member, the parent joins the ports.
        split = mod.get('port_members') or {}
        dup = {n for n in bound if sum(1 for v in ports.values() if v == n) > 1}
        for net in dup:
            names = [p for p, v in ports.items() if v == net]
            if any(p not in split for p in names):
                raise ValueError('Module %s binds one net to two ports' % mod['name'])
            users = {m for p in names for m in split[p]}
            on_net = {i['name'] for i in inner if net in _nets_of(i)}
            if users != on_net or sum(len(split[p]) for p in names) != len(users):
                raise ValueError('Module %s port_members of %s must list every member on %s exactly once (%s)'
                                 % (mod['name'], names, net, sorted(on_net)))
        if set(split) - {p for p, v in ports.items() if v in dup}:
            raise ValueError('Module %s port_members names ports that do not share a net' % mod['name'])
        order = mod.get('port_order') or sorted(ports)
        if sorted(order) != sorted(ports):
            raise ValueError('Module %s port_order differs from ports' % mod['name'])
        inv = {net: port for port, net in ports.items() if net not in dup}
        member_port = {(m, ports[p]): p for p in split for m in split[p]}
        sub_instances = []
        for inst in inner:
            item = copy.deepcopy(inst)
            item['nodes'] = {k: member_port.get((inst['name'], str(v)), inv.get(str(v), str(v)))
                             for k, v in inst['nodes'].items()}
            sub_instances.append(item)
        sub = {'name': mod['cell'], 'ports': [{'name': p, 'direction': 'inputOutput'} for p in order],
               'instances': sub_instances, 'parameters': {}, 'kind': mod.get('kind', 'module')}
        modules.append(sub)
        g['subcircuits'].append(sub)
    new_top = []
    placed = set()
    for inst in g['instances']:
        owner = assigned.get(inst['name'])
        if owner is None:
            item = copy.deepcopy(inst)
            item['name'] = spec.get('rename', {}).get(inst['name'], inst['name'])
            new_top.append(item)
        elif owner not in placed:
            mod = next(m for m in spec['modules'] if m['name'] == owner)
            ports = next(s for s in modules if s['name'] == mod['cell'])['ports']
            pmap = mod.get('ports')
            if pmap is None:
                pmap = {p['name']: p['name'] for p in ports}
            new_top.append({'name': mod['name'], 'role': 'subckt', 'master': mod['cell'],
                            'nodes': {p['name']: pmap[p['name']] for p in ports}, 'parameters': {}})
            placed.add(owner)
    names = [i['name'] for i in new_top]
    if len(names) != len(set(names)):
        raise ValueError('Duplicate top-level names after packaging: ' + str(names))
    g['instances'] = new_top
    # rename subcircuit instances (array units, inverters) for readable paths
    for sub in g['subcircuits']:
        ren = spec.get('rename_in', {}).get(sub['name'], {})
        for inst in sub['instances']:
            if inst['name'] in ren:
                inst['name'] = ren[inst['name']]
    g['packaging'] = {'spec': spec.get('id'), 'modules': [m['name'] for m in spec.get('modules', [])]}
    return g


class _Unresolved(str):
    """Marker for a parameter expression that references an undefined name."""


_SUFFIX = {'T': 1e12, 'G': 1e9, 'Meg': 1e6, 'M': 1e6, 'K': 1e3, 'k': 1e3, 'm': 1e-3, 'u': 1e-6,
           'n': 1e-9, 'p': 1e-12, 'f': 1e-15, 'a': 1e-18}
_NUM_SUFFIX = re.compile(r'(?<![A-Za-z_\d.])((?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)(Meg|[TGMKkmunpfa])(?![A-Za-z_\d])')


def _expr_text(value):
    """Expand SPICE scale suffixes inside an expression (2k -> 2000.0)."""
    return _NUM_SUFFIX.sub(lambda m: repr(float(m.group(1)) * _SUFFIX[m.group(2)]), str(value).strip())


def _names(text):
    import ast
    try:
        return {n.id for n in ast.walk(ast.parse(text, mode='eval')) if isinstance(n, ast.Name)}
    except SyntaxError:
        return set()


def _evaluate(value, env):
    from .common import evaluate_expression
    if isinstance(value, (int, float)):
        return float(value)
    text = _expr_text(value)
    return float(evaluate_expression(text, {k: v for k, v in env.items() if not isinstance(v, _Unresolved)}))


def _resolve_env(raw, outer):
    """Resolve one parameter scope. Local names shadow the enclosing scope, values may
    reference each other in any order; a value is evaluated only after every local name it
    uses is resolved. Unresolvable or cyclic values become _Unresolved."""
    env = {k: v for k, v in outer.items() if k not in raw}
    pending = dict(raw)
    while pending:
        progress = False
        for k, v in list(pending.items()):
            if _names(_expr_text(v)) & (set(pending) - {k}) if not isinstance(v, (int, float)) else False:
                continue
            try:
                env[k] = _evaluate(v, env)
            except Exception:  # noqa: BLE001 - undefined name or self reference
                env[k] = _Unresolved('unresolved:' + str(v))
            del pending[k]
            progress = True
        if not progress:
            for k, v in pending.items():
                env[k] = _Unresolved('unresolved:' + str(v))
            break
    return env


def _eval_param(value, env):
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return _evaluate(value, env)
    except Exception:  # noqa: BLE001
        try:
            float(str(value))
        except ValueError:
            return _Unresolved('unresolved:' + str(value))
        return value


def flatten(graph):
    """Flatten to {path: {role, params, nodes, ideal}} with effective parameter values.

    Internal nets are prefixed by their instance path, so a net that should be connected
    through a port but is not stays distinct. Parameter scopes follow Spectre: top-level
    parameters are global; a subcircuit sees its own defaults (which may use globals)
    overridden by the calling instance's values (evaluated in the caller's scope)."""
    subs = {s['name']: s for s in graph.get('subcircuits', [])}
    out = {}
    top_env = _resolve_env(graph.get('parameters') or {}, {})

    def walk(g, prefix, netmap, env):
        for inst in g['instances']:
            nodes = {}
            for term, net in inst.get('nodes', {}).items():
                net = str(net)
                nodes[term] = netmap.get(net, prefix + net)
            if inst['role'] == 'subckt':
                child = subs[inst['master']]
                overrides = {k: _eval_param(v, env) for k, v in (inst.get('parameters') or {}).items()}
                defaults = {k: v for k, v in (child.get('parameters') or {}).items() if k not in overrides}
                cenv = _resolve_env(defaults, dict(top_env, **overrides))
                walk(child, prefix + inst['name'] + '.', {p['name']: nodes[p['name']] for p in child['ports']}, cenv)
            else:
                params = {k: (_eval_param(v, env) if k not in ('ind1', 'ind2') else v) for k, v in inst.get('parameters', {}).items()}
                if inst['role'] == 'mutual':
                    params['ind1'] = prefix + params['ind1']
                    params['ind2'] = prefix + params['ind2']
                out[prefix + inst['name']] = {'role': inst['role'], 'params': params, 'nodes': nodes,
                                              'ideal': bool(inst.get('ideal'))}
    walk(graph, '', {}, top_env)
    shorts = [path for path, dev in out.items() if dev['role'] == 'short']
    if shorts:
        # Ideal branches are exact zero-voltage ties. Prefer a top-level port
        # as the representative so equivalence also checks external terminals.
        aliases = {}
        ports = {p['name'] for p in graph['ports']}
        def root(net):
            while net in aliases:
                net = aliases[net]
            return net
        for path in shorts:
            p, n = (root(v) for v in out.pop(path)['nodes'].values())
            if p != n:
                if n in ports and p not in ports:
                    p, n = n, p
                if p in ports and n in ports:
                    raise ValueError('Ideal view shorts together two top ports: %s / %s' % (p, n))
                aliases[n] = p
        for dev in out.values():
            dev['nodes'] = {term: root(net) for term, net in dev['nodes'].items()}
    return out


def _path_normalizer(packaged, spec):
    """Map a packaged device path back to its electrical-graph path (cell-aware renames)."""
    mods = {m['name'] for m in spec.get('modules', [])}
    rename = {v: k for k, v in spec.get('rename', {}).items()}
    inner = {cell: {v: k for k, v in ren.items()} for cell, ren in spec.get('rename_in', {}).items()}
    subs = {s['name']: s for s in packaged.get('subcircuits', [])}
    by_cell = {s['name']: {i['name']: i for i in s['instances']} for s in [packaged] + list(subs.values())}

    def norm(path):
        parts = path.split('.')
        res = []
        g = packaged
        if packaged.get('hierarchy') == 'split' and parts[0] in ('Active_TOP', 'Passive_TOP') and len(parts) > 1:
            g = subs[by_cell[g['name']][parts.pop(0)]['master']]
        for i, part in enumerate(parts):
            inst = by_cell[g['name']].get(part)
            cell = g['name']
            if i == 0 and part in mods:
                g = subs[inst['master']] if inst else g
                continue
            name = rename.get(part, part) if i == 0 else inner.get(cell, {}).get(part, part)
            res.append(name)
            if inst is not None and inst['role'] == 'subckt':
                g = subs[inst['master']]
        return '.'.join(res)
    return norm


def equivalence(electrical, packaged, spec):
    """Prove packaged == electrical: same devices (after path normalisation) with the same
    effective parameters, the same partition of device terminals into nets, and the same
    terminal set on every top-level port net."""
    norm = _path_normalizer(packaged, spec)
    a = flatten(electrical)
    raw = flatten(packaged)
    b = {}
    for path, dev in raw.items():
        d = copy.deepcopy(dev)
        if d['role'] == 'mutual':
            d['params']['ind1'] = norm(d['params']['ind1'])
            d['params']['ind2'] = norm(d['params']['ind2'])
        b[norm(path)] = (d, path)
    missing = sorted(set(a) - set(b))
    extra = sorted(set(b) - set(a))
    diff = []
    unresolved = sorted(p for p, d in list(a.items()) + [(norm(k), v) for k, v in raw.items()]
                        if any(isinstance(v, _Unresolved) for v in d['params'].values()))
    for p in sorted(set(a) & set(b)):
        da, db = a[p], b[p][0]
        if (da['role'], da['params'], da['ideal'], sorted(da['nodes'])) != (db['role'], db['params'], db['ideal'], sorted(db['nodes'])):
            diff.append({'path': p, 'electrical': da, 'packaged': db})

    def partition(devs, key):
        nets = {}
        for path, dev in devs.items():
            for t, n in dev['nodes'].items():
                nets.setdefault(n, set()).add((key(path), t))
        return nets
    na = partition(a, lambda p: p)
    nb = partition(raw, norm)
    pa = {frozenset(v) for v in na.values()}
    pb = {frozenset(v) for v in nb.values()}
    split_or_merged = [sorted(x)[:4] for x in (pa ^ pb)][:6]
    ports = sorted({p['name'] for p in electrical.get('ports', [])} ^ {p['name'] for p in packaged.get('ports', [])})
    for port in electrical.get('ports', []):
        n = port['name']
        if na.get(n, set()) != nb.get(n, set()):
            ports.append(n)
    ok = not missing and not extra and not diff and not split_or_merged and not ports and not unresolved
    return {'equivalent': ok, 'devices': len(a), 'nets': len(na), 'missing': missing[:10], 'extra': extra[:10],
            'unresolved_parameters': unresolved[:10],
            'different': diff[:5], 'net_partition_differences': split_or_merged, 'port_differences': ports}


# ---------------------------------------------------------------- symbols

def _lbl(x, y, text, h=0.0625, just='centerCenter', layer='device'):
    return {'t': 'label', 'xy': [x, y], 'text': text, 'h': h, 'just': just, 'layer': layer}


def _octagon(cx, cy, rx, ry, cut, gap=None, side='bottom'):
    """Open octagon outline (list of points) with an opening `gap` centred on `side`."""
    c = cut
    pts = [(cx - rx + c, cy + ry), (cx + rx - c, cy + ry), (cx + rx, cy + ry - c), (cx + rx, cy - ry + c),
           (cx + rx - c, cy - ry), (cx - rx + c, cy - ry), (cx - rx, cy - ry + c), (cx - rx, cy + ry - c)]
    if not gap:
        return [list(p) for p in pts + [pts[0]]]
    if side == 'bottom':
        # start at right edge of opening, go counter-clockwise around to left edge
        seq = [(cx + gap, cy - ry), (cx + rx - c, cy - ry), (cx + rx, cy - ry + c), (cx + rx, cy + ry - c),
               (cx + rx - c, cy + ry), (cx - rx + c, cy + ry), (cx - rx, cy + ry - c), (cx - rx, cy - ry + c),
               (cx - rx + c, cy - ry), (cx - gap, cy - ry)]
    else:  # top opening
        seq = [(cx - gap, cy + ry), (cx - rx + c, cy + ry), (cx - rx, cy + ry - c), (cx - rx, cy - ry + c),
               (cx - rx + c, cy - ry), (cx + rx - c, cy - ry), (cx + rx, cy - ry + c), (cx + rx, cy + ry - c),
               (cx + rx - c, cy + ry), (cx + gap, cy + ry)]
    return [list(p) for p in seq]


def symbol_box(name, pins, title=None, w=None, h=None, glyph=None):
    """Generic rectangular module symbol. pins: {name: (side, slot)} side in L/R/T/B."""
    sides = {'L': [], 'R': [], 'T': [], 'B': []}
    for p, (side, slot) in pins.items():
        sides[side].append((slot, p))
    n_lr = max([len(sides['L']), len(sides['R']), 2])
    n_tb = max([len(sides['T']), len(sides['B']), 2])
    w = w or max(1.0, (n_tb + 1) * 0.25)
    h = h or max(0.75, (n_lr + 1) * 0.25)
    w, h = snap(w), snap(h)
    shapes = [{'t': 'rect', 'box': [0, -h / 2, w, h / 2], 'layer': 'device'}]
    out = {}
    for side, items in sides.items():
        for slot, p in sorted(items):
            if side == 'L':
                xy = (-0.25, snap(h / 2 - 0.25 * (slot + 1)))
                shapes.append({'t': 'line', 'pts': [[-0.25, xy[1]], [0, xy[1]]], 'layer': 'device'})
                shapes.append(_lbl(0.05, xy[1], p, 0.05, 'centerLeft', 'pin'))
            elif side == 'R':
                xy = (w + 0.25, snap(h / 2 - 0.25 * (slot + 1)))
                shapes.append({'t': 'line', 'pts': [[w, xy[1]], [w + 0.25, xy[1]]], 'layer': 'device'})
                shapes.append(_lbl(w - 0.05, xy[1], p, 0.05, 'centerRight', 'pin'))
            elif side == 'T':
                xy = (snap(0.25 * (slot + 1)), h / 2 + 0.25)
                shapes.append({'t': 'line', 'pts': [[xy[0], h / 2], [xy[0], h / 2 + 0.25]], 'layer': 'device'})
                shapes.append(_lbl(xy[0], h / 2 - 0.06, p, 0.05, 'upperCenter', 'pin'))
            else:
                xy = (snap(0.25 * (slot + 1)), -h / 2 - 0.25)
                shapes.append({'t': 'line', 'pts': [[xy[0], -h / 2], [xy[0], -h / 2 - 0.25]], 'layer': 'device'})
                shapes.append(_lbl(xy[0], -h / 2 + 0.06, p, 0.05, 'lowerCenter', 'pin'))
            out[p] = [snap(xy[0]), snap(xy[1])]
    if glyph:
        shapes.extend(glyph)
    shapes.append(_lbl(w / 2, h / 2 + 0.12, '[@instanceName]', 0.0625, 'lowerCenter', 'instance'))
    shapes.append(_lbl(w / 2, -h / 2 - 0.12, title or name, 0.0625, 'upperCenter', 'device'))
    return {'shapes': shapes, 'pins': out}


def symbol_from_spec(sym):
    """Explicit symbol: {'shapes':[...], 'pins':{name:[x,y]}} validated on grid."""
    s = copy.deepcopy(sym)
    for p, xy in s['pins'].items():
        if abs(snap(xy[0]) - xy[0]) > 1e-9 or abs(snap(xy[1]) - xy[1]) > 1e-9:
            raise ValueError('Symbol pin %s off the %.4f grid: %s' % (p, GRID, xy))
    if not any(sh.get('text') == '[@instanceName]' for sh in s['shapes']):
        xs = [x for sh in s['shapes'] for x, _ in _shape_points(sh)] or [0]
        ys = [y for sh in s['shapes'] for _, y in _shape_points(sh)] or [0]
        s['shapes'].append(_lbl((min(xs) + max(xs)) / 2, max(ys) + 0.1, '[@instanceName]', 0.0625, 'lowerCenter', 'instance'))
    return s


def _shape_points(sh):
    if sh['t'] in ('line', 'poly'):
        return [tuple(p) for p in sh['pts']]
    if sh['t'] in ('rect', 'ellipse', 'arc'):
        b = sh['box']
        return [(b[0], b[1]), (b[2], b[3])]
    if sh['t'] == 'label':
        return [tuple(sh['xy'])]
    return []


# Standard module symbols ----------------------------------------------------

def sym_cross_pair(kind='n', pins=('OUTP', 'OUTN', 'S', 'B')):
    """Cross-coupled pair: OUTP left, OUTN right, common S below (n) / above (p), bulk beside S."""
    p_l, p_r, p_s, p_b = pins
    w = 1.5
    sgn = 1 if kind == 'n' else -1
    shapes = [{'t': 'rect', 'box': [0, -0.5, w, 0.5], 'layer': 'device'}]
    # two device glyphs + cross
    for cx, mir in ((0.45, 1), (1.05, -1)):
        shapes += [{'t': 'line', 'pts': [[cx, 0.2], [cx, -0.2]], 'layer': 'device'},
                   {'t': 'line', 'pts': [[cx + 0.06 * mir, 0.2], [cx + 0.06 * mir, -0.2]], 'layer': 'device'},
                   {'t': 'line', 'pts': [[cx + 0.06 * mir, 0.15 * sgn], [cx + 0.22 * mir, 0.15 * sgn], [cx + 0.22 * mir, 0.35 * sgn]], 'layer': 'device'},
                   {'t': 'line', 'pts': [[cx + 0.06 * mir, -0.15 * sgn], [cx + 0.22 * mir, -0.15 * sgn], [cx + 0.22 * mir, -0.35 * sgn]], 'layer': 'device'}]
        if kind == 'p':
            shapes.append({'t': 'ellipse', 'box': [cx - 0.07, -0.035, cx - 0.0, 0.035], 'layer': 'device'})
    shapes += [{'t': 'line', 'pts': [[0.45, 0.0], [0.6, 0.0], [0.9, 0.3 * sgn], [1.27, 0.3 * sgn]], 'layer': 'device'},
               {'t': 'line', 'pts': [[1.05, 0.0], [0.9, 0.0], [0.6, 0.3 * sgn], [0.23, 0.3 * sgn]], 'layer': 'device'}]
    yS = -0.75 if kind == 'n' else 0.75
    pins_xy = {p_l: [-0.25, 0.25 * sgn], p_r: [w + 0.25, 0.25 * sgn], p_s: [0.75, yS]}
    shapes += [{'t': 'line', 'pts': [[-0.25, 0.25 * sgn], [0, 0.25 * sgn]], 'layer': 'device'},
               {'t': 'line', 'pts': [[w, 0.25 * sgn], [w + 0.25, 0.25 * sgn]], 'layer': 'device'},
               {'t': 'line', 'pts': [[0.75, 0.5 * (-1 if kind == 'n' else 1)], [0.75, yS]], 'layer': 'device'},
               _lbl(0.05, 0.25 * sgn, p_l, 0.05, 'centerLeft', 'pin'), _lbl(w - 0.05, 0.25 * sgn, p_r, 0.05, 'centerRight', 'pin'),
               _lbl(0.82, yS * 0.62, p_s, 0.05, 'centerLeft', 'pin')]
    if p_b:
        pins_xy[p_b] = [1.25, yS]
        shapes += [{'t': 'line', 'pts': [[1.25, 0.5 * (-1 if kind == 'n' else 1)], [1.25, yS]], 'layer': 'device'},
                   _lbl(1.18, yS * 0.62, p_b, 0.05, 'centerRight', 'pin')]
    shapes += [_lbl(w / 2, 0.62 if kind == 'n' else -0.62, '[@instanceName]', 0.0625, 'lowerCenter' if kind == 'n' else 'upperCenter', 'instance'),
               _lbl(-0.3, -0.62 if kind == 'n' else 0.62, 'GM-' + kind.upper(), 0.05, 'centerLeft', 'device')]
    return {'shapes': shapes, 'pins': pins_xy}


def sym_cap_array(reg, bits, two_terminal=True):
    """Switched-capacitor array: P left, N right, bit pins and VDD on top, VSS below.

    P/N/VDD/VSS keep the same position for 1..9 bits (bit pitch 0.25 up to 5 bits, 0.125 above),
    so a top-level plan stays valid when the register width changes."""
    h = 0.75
    pitch = 0.25 if bits <= 5 else 0.125
    span_end = 0.25 + pitch * (bits - 1)
    vdd_x = max(1.5, snap(span_end + 0.25))
    w = max(1.75, snap(vdd_x + 0.25))
    shapes = [{'t': 'rect', 'box': [0, -h / 2, w, h / 2], 'layer': 'device'},
              {'t': 'line', 'pts': [[w / 2 - 0.06, -0.2], [w / 2 - 0.06, 0.1]], 'layer': 'device'},
              {'t': 'line', 'pts': [[w / 2 + 0.06, -0.2], [w / 2 + 0.06, 0.1]], 'layer': 'device'},
              {'t': 'line', 'pts': [[0.2, -0.05], [w / 2 - 0.06, -0.05]], 'layer': 'device'},
              {'t': 'line', 'pts': [[w / 2 + 0.06, -0.05], [w - 0.2, -0.05]], 'layer': 'device'},
              {'t': 'line', 'pts': [[w / 2 - 0.22, -0.25], [w / 2 + 0.22, 0.2]], 'layer': 'device'},
              {'t': 'poly', 'pts': [[w / 2 + 0.22, 0.2], [w / 2 + 0.12, 0.17], [w / 2 + 0.19, 0.1]], 'layer': 'device'}]
    pins = {'P': [-0.25, 0.0], 'N': [snap(w + 0.25), 0.0]}
    shapes += [{'t': 'line', 'pts': [[-0.25, 0], [0, 0]], 'layer': 'device'}, {'t': 'line', 'pts': [[w, 0], [w + 0.25, 0]], 'layer': 'device'},
               _lbl(0.05, -0.05, 'P', 0.05, 'centerLeft', 'pin'), _lbl(w - 0.05, -0.05, 'N', 0.05, 'centerRight', 'pin')]
    x = 0.25
    for b in range(bits - 1, -1, -1):
        name = 'B%d' % b
        pins[name] = [snap(x), snap(h / 2 + 0.25)]
        shapes += [{'t': 'line', 'pts': [[x, h / 2], [x, h / 2 + 0.25]], 'layer': 'device'},
                   _lbl(x, h / 2 - 0.05, name if pitch > 0.2 else str(b), 0.04, 'upperCenter', 'pin')]
        x += pitch
    pins['VDD'] = [vdd_x, snap(h / 2 + 0.25)]
    shapes += [{'t': 'line', 'pts': [[vdd_x, h / 2], [vdd_x, h / 2 + 0.25]], 'layer': 'device'}, _lbl(vdd_x, h / 2 - 0.05, 'VDD', 0.04, 'upperCenter', 'pin')]
    xv = snap(w / 2)
    pins['VSS'] = [xv, snap(-h / 2 - 0.25)]
    shapes += [{'t': 'line', 'pts': [[xv, -h / 2], [xv, -h / 2 - 0.25]], 'layer': 'device'}, _lbl(xv, -h / 2 + 0.05, 'VSS', 0.04, 'lowerCenter', 'pin')]
    shapes += [_lbl(0.05, -h / 2 + 0.05, 'CT_' + reg, 0.05, 'lowerLeft', 'device'),
               _lbl(w / 2, h / 2 + 0.3, '[@instanceName]', 0.0625, 'lowerCenter', 'instance')]
    return {'shapes': shapes, 'pins': pins}


def sym_diff_inductor(ports=('P', 'N', 'CT'), rx=0.75, ry=0.75, legs=0.375, gap=0.25, title='L'):
    """SNPFit-style one-turn differential inductor: P/N legs down, centre tap up."""
    p, n, ct = ports
    shapes = [{'t': 'line', 'pts': _octagon(0, 0, rx, ry, 0.25, gap, 'bottom'), 'layer': 'device'},
              {'t': 'line', 'pts': [[-gap, -ry], [-gap, -ry - legs]], 'layer': 'device'},
              {'t': 'line', 'pts': [[gap, -ry], [gap, -ry - legs]], 'layer': 'device'},
              _lbl(-gap - 0.05, -ry - legs + 0.08, p, 0.05, 'centerRight', 'pin'),
              _lbl(gap + 0.05, -ry - legs + 0.08, n, 0.05, 'centerLeft', 'pin'),
              _lbl(0, 0.05, title, 0.0625, 'centerCenter', 'device'),
              _lbl(0, ry + 0.4, '[@instanceName]', 0.0625, 'lowerCenter', 'instance')]
    pins = {p: [-gap, snap(-ry - legs)], n: [gap, snap(-ry - legs)]}
    if ct:
        shapes += [{'t': 'line', 'pts': [[0, ry], [0, ry + 0.25]], 'layer': 'device'}, _lbl(0.06, ry + 0.15, ct, 0.05, 'centerLeft', 'pin')]
        pins[ct] = [0.0, snap(ry + 0.25)]
    return {'shapes': shapes, 'pins': pins}


def _bbox_pts(pts):
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return min(xs), min(ys), max(xs), max(ys)


def _scaled(pts, f, c):
    return [[snap(c[0] + (x - c[0]) * f), snap(c[1] + (y - c[1]) * f)] for x, y in pts]


def _cross_mark(x, y, d=0.0625):
    return [{'t': 'line', 'pts': [[x - d, y - d], [x + d, y + d]], 'layer': 'device'},
            {'t': 'line', 'pts': [[x - d, y + d], [x + d, y - d]], 'layer': 'device'}]


def restyle_magnet(sym, shape, outlines=None):
    """A magnetic symbol redrawn for the structure's symbol shape (Flux contract: one fixed port set per class, the
    shape per structure). The pins, pin stubs and labels stay; each winding outline (a 'device' polyline of six or more
    points that touches no pin, or the given ``outlines`` indices) is redrawn for ``shape``:

    * ``inductor_symmetric``: the outline with a crossover mark opposite its opening;
    * ``inductor_spiral``: the outline plus an inner turn (0.6 x) joined to its second end: a spiral;
    * ``transformer_coplanar``: every outline kept (windings interleaved in one plane), crossover marks;
    * ``transformer_stacked``: every outline drawn at the largest outline's size (windings on top of each other, offset
      by a hair), joined back to its original ends;
    * any other id: the outline kept;
    plus a small caption of the shape. Returns a new symbol dict."""
    s = copy.deepcopy(sym)
    pins = [tuple(v) for v in s['pins'].values()]

    def touches(sh):
        return any(abs(p[0] - q[0]) < 1e-6 and abs(p[1] - q[1]) < 1e-6 for p in sh.get('pts') or [] for q in pins)
    idx = outlines if outlines is not None else [k for k, sh in enumerate(s['shapes'])
                                                  if sh.get('t') == 'line' and len(sh.get('pts') or []) >= 6 and not touches(sh)]
    if not idx:
        return s
    rings = [s['shapes'][k]['pts'] for k in idx]
    boxes = [_bbox_pts(r) for r in rings]
    big = max(boxes, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))
    keep = [sh for k, sh in enumerate(s['shapes']) if k not in set(idx)]
    new = []
    for n, (ring, b) in enumerate(zip(rings, boxes)):
        c = ((b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0)
        top_open = ring[0][1] > c[1] and ring[-1][1] > c[1]
        far_y = b[1] if top_open else b[3]
        if shape == 'transformer_stacked':
            f = (big[2] - big[0]) / max(b[2] - b[0], 1e-9)
            d = GRID if n % 2 else -GRID
            moved = [[snap(x + d), snap(y + d)] for x, y in _scaled(ring, f, c)]
            new.append({'t': 'line', 'pts': moved, 'layer': 'device'})
            new.append({'t': 'line', 'pts': [moved[0], ring[0]], 'layer': 'device'})
            new.append({'t': 'line', 'pts': [moved[-1], ring[-1]], 'layer': 'device'})
            continue
        new.append({'t': 'line', 'pts': ring, 'layer': 'device'})
        if shape == 'inductor_spiral':
            inner = _scaled(ring, 0.6, c)
            new.append({'t': 'line', 'pts': inner, 'layer': 'device'})
            new.append({'t': 'line', 'pts': [inner[-1], ring[-1]], 'layer': 'device'})
        elif shape in ('inductor_symmetric', 'transformer_coplanar'):
            new.extend(_cross_mark(c[0], far_y))
    caption = shape.split('_', 1)[-1].upper()
    new.append(_lbl(snap((big[0] + big[2]) / 2.0), snap(big[1] + (big[3] - big[1]) * 0.8), caption, 0.05, 'centerCenter', 'device'))
    s['shapes'] = keep + new
    return s


def sym_two_terminal_inductor(ports=('P', 'N'), title='LT'):
    """Single winding drawn as a vertical coil: P on top, N at bottom."""
    p, n = ports
    shapes = [{'t': 'line', 'pts': [[0, 0], [0, -0.125]], 'layer': 'device'},
              {'t': 'line', 'pts': [[0, -0.625], [0, -0.75]], 'layer': 'device'}]
    for k in range(4):
        y0 = -0.125 - 0.125 * k
        shapes.append({'t': 'arc', 'box': [-0.0625, y0 - 0.125, 0.0625, y0], 'start': -90, 'stop': 90, 'layer': 'device'})
    shapes += [_lbl(0.12, -0.375, title, 0.0625, 'centerLeft', 'device'),
               _lbl(-0.1, -0.06, p, 0.04, 'centerRight', 'pin'), _lbl(-0.1, -0.69, n, 0.04, 'centerRight', 'pin'),
               _lbl(-0.12, -0.375, '[@instanceName]', 0.0625, 'centerRight', 'instance')]
    return {'shapes': shapes, 'pins': {p: [0.0, 0.0], n: [0.0, -0.75]}}


# ---------------------------------------------------------------- geometry / masters

def master_symbols():
    return read_json(MASTER_SYMBOLS)['masters']


def ideal_master(role):
    return {'cap': 'analogLib/cap', 'res': 'analogLib/res', 'ind': 'analogLib/ind', 'mutual': 'analogLib/mind', 'short': 'analogLib/iprobe'}.get(role)


TERM_ALIASES = {'p': 'PLUS', 'n': 'MINUS', 'd': 'D', 'g': 'G', 's': 'S', 'b': 'B'}


def primitive_pins(inst, binding, geometry):
    """Return {graph terminal: master-relative xy} for a primitive instance."""
    if inst.get('ideal') or inst['role'] in ('mutual',):
        key = ideal_master(inst['role'])
        terms = {'p': 'PLUS', 'n': 'MINUS'} if inst['role'] != 'mutual' else {}
    else:
        b = binding['roles'][inst.get('binding_role') or inst['role']]
        key = b['library'] + '/' + b['cell']
        terms = b['terminals']
    geo = geometry.get(key)
    if geo is None:
        raise KeyError('No pin geometry for master ' + key)
    return key, {t: tuple(geo['pins'][actual]) for t, actual in terms.items() if t in inst['nodes']}


# ---------------------------------------------------------------- connectivity extraction

def _on_segment(p, a, b, eps=1e-6):
    (x, y), (x1, y1), (x2, y2) = p, a, b
    if abs(x1 - x2) < eps:
        return abs(x - x1) < eps and min(y1, y2) - eps <= y <= max(y1, y2) + eps
    if abs(y1 - y2) < eps:
        return abs(y - y1) < eps and min(x1, x2) - eps <= x <= max(x1, x2) + eps
    return False


def connectivity_check(cell):
    """Extract nets from a laid-out cell like the schematic editor and compare with the graph.

    cell: {'instances':[{name, nodes, pins:{term:(x,y)}}], 'wires':[{'pts':[...], 'net':str|None}],
           'pins':[{'name', 'xy'}], 'labels':[{'net','xy'}]}
    Rules: wire endpoints/vertices join anything they touch (including the middle of
    another wire = T junction); a pin or terminal on the middle of a wire is an error;
    crossings without a vertex do not connect; a label names the wire group it lies on.
    """
    errors = []
    parent = {}

    def find(a):
        parent.setdefault(a, a)
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    def key(p):
        return (round(p[0], 4), round(p[1], 4))
    taps = cell.get('bus_taps', {})

    def vertex(wire, point):
        if point in taps and wire.get('net') == taps[point][0]:
            return ('bus', point)
        return point

    terminals = []
    for inst in cell['instances']:
        for term, xy in inst['pins'].items():
            terminals.append((inst['name'], term, key(xy)))
    for p in cell.get('pins', []):
        terminals.append(('PIN', p['name'], key(p['xy'])))
    segs = []
    for wi, w in enumerate(cell.get('wires', [])):
        pts = [key(p) for p in w['pts']]
        for a, b in zip(pts, pts[1:]):
            if a == b:
                errors.append('zero-length wire segment at %s' % (a,))
                continue
            if a[0] != b[0] and a[1] != b[1]:
                errors.append('non-Manhattan wire segment %s-%s' % (a, b))
            segs.append((wi, a, b))
            union(('w', wi), vertex(w, a))
            union(('w', wi), vertex(w, b))
    vertex_points = set()
    for wi, w in enumerate(cell.get('wires', [])):
        for p in w['pts']:
            vertex_points.add(key(p))
    # T-junctions: a vertex of one wire on the interior of another
    for (wi, a, b) in segs:
        for v in vertex_points:
            if v != a and v != b and _on_segment(v, a, b):
                if v in taps and cell['wires'][wi].get('net') == taps[v][0]:
                    continue
                union(('w', wi), v)
    # four-way junctions: Virtuoso flags a solder dot on a crossover
    arms = {}
    for (wi, a, b) in segs:
        for p0, p1 in ((a, b), (b, a)):
            d = ((p1[0] > p0[0]) - (p1[0] < p0[0]), (p1[1] > p0[1]) - (p1[1] < p0[1]))
            arms.setdefault(p0, set()).add(d)
        for v in vertex_points:
            if v != a and v != b and _on_segment(v, a, b):
                if v in taps and cell['wires'][wi].get('net') == taps[v][0]:
                    continue
                dx, dy = (1, 0) if a[1] == b[1] else (0, 1)
                arms.setdefault(v, set()).update({(dx, dy), (-dx, -dy)})
    for v, ds in arms.items():
        if len(ds) >= 4 and v not in taps:
            errors.append('four-way junction at %s (solder dot on a crossover); offset one branch' % (v,))
    term_points = {}
    for inst, term, p in terminals:
        term_points.setdefault(p, []).append((inst, term))
        hit = False
        for (wi, a, b) in segs:
            if p == a or p == b:
                union(('t', inst, term), p)
                hit = True
            elif _on_segment(p, a, b):
                errors.append('%s.%s lies on the middle of a wire (not an endpoint)' % (inst, term))
        union(('t', inst, term), p)
    # terminals that coincide directly (abutment) are connected
    for p, items in term_points.items():
        if len(items) > 1:
            for it in items[1:]:
                union(('t',) + items[0], ('t',) + it)
    # labels
    named = {}
    for lab in cell.get('labels', []):
        p = key(lab['xy'])
        on = [wi for (wi, a, b) in segs if _on_segment(p, a, b)
              and (p not in taps or cell['wires'][wi].get('net') == lab['net'])]
        if not on:
            errors.append('label %s at %s is not on a wire' % (lab['net'], p))
            continue
        root = find(('w', on[0]))
        named.setdefault(root, set()).add(lab['net'])
    for p in cell.get('pins', []):
        root = find(('t', 'PIN', p['name']))
        named.setdefault(root, set()).add(p['name'])
    # group by declared net names
    groups = {}
    for inst in cell['instances']:
        for term in inst['pins']:
            groups.setdefault(find(('t', inst['name'], term)), []).append((inst['name'], term))
    for p in cell.get('pins', []):
        groups.setdefault(find(('t', 'PIN', p['name'])), [])
    by_net = {}
    for root, names in named.items():
        if len(names) > 1:
            errors.append('one connected group carries several names %s' % sorted(names))
        for n in names:
            by_net.setdefault(n, set()).add(root)
    # expected: instance terminal -> net
    actual_net = {}
    for root, members in groups.items():
        names = named.get(root)
        name = sorted(names)[0] if names else None
        for m in members:
            actual_net[m] = name
    def bound(inst):
        # a graph terminal the bound master does not have (a 2-terminal PDK capacitor for the graph's p/n/b cap):
        # it is not drawn and not netlisted (the binding's netlist_terminal_order), so it is not checked
        return {t: n for t, n in inst['nodes'].items() if 'pins' not in inst or t in inst['pins']}
    for inst in cell['instances']:
        for term, net in bound(inst).items():
            got = actual_net.get((inst['name'], term), None)
            if got is None:
                # unnamed group: fine only if every member of the group expects one common net and it is not split
                root = find(('t', inst['name'], term))
                members = groups.get(root, [])
                want = {next(i for i in cell['instances'] if i['name'] == a)['nodes'][t] for a, t in members}
                if len(want) != 1:
                    errors.append('%s.%s connected to terminals of different nets %s' % (inst['name'], term, sorted(want)))
                elif len(members) == 1:
                    errors.append('%s.%s (%s) is unconnected' % (inst['name'], term, net))
                continue
            if got != str(net):
                errors.append('%s.%s expected %s got %s' % (inst['name'], term, net, got))
    # a scalar net must not share its base name with a bus of the cell (Virtuoso renames or merges them)
    names = {str(n) for inst in cell['instances'] for n in bound(inst).values()} | {p['name'] for p in cell.get('pins', [])}
    names |= {w.get('net') for w in cell.get('wires', []) if w.get('net')}
    bases = {m.group(1) for n in names for m in [re.fullmatch(r'(.+?)<\d+(?::\d+)?>', n)] if m}
    for clash in sorted(bases & names):
        errors.append('net %s has the base name of the bus %s<...> in this cell' % (clash, clash))
    # each net must be one group (no splits)
    expected_groups = {}
    for inst in cell['instances']:
        for term, net in bound(inst).items():
            expected_groups.setdefault(str(net), set()).add(find(('t', inst['name'], term)))
    for net, roots in expected_groups.items():
        named_roots = by_net.get(net, set())
        unnamed = {r for r in roots if r not in named}
        if len(named_roots | unnamed) > 1 and not (len(unnamed) == 0 and len(named_roots) >= 1):
            errors.append('net %s is split into %d unnamed pieces' % (net, len(named_roots | unnamed)))
    return {'ok': not errors, 'errors': errors[:40], 'error_count': len(errors)}


# ---------------------------------------------------------------- default naming

CELL_SUFFIX = {'inv': 'INV', 'CT_R3U_main': 'CTU_MAIN', 'CT_R3_main': 'CT_MAIN',
               'CT_R3U_aux': 'CTU_AUX', 'CT_R3_aux': 'CT_AUX'}
INNER_RENAME = {'inv': {'M0': 'MP', 'M1': 'MN'},
                'CT_R3U_main': {'M0': 'MSW', 'I0': 'INV', 'R0': 'RBP', 'R1': 'RBN', 'C2': 'CP', 'C3': 'CN'},
                'CT_R3U_aux': {'M0': 'MSW', 'I0': 'INV', 'R1': 'RBN', 'C2': 'CP'}}


SCALED_CELL_RE = re.compile(r'CT_R3B(\d+)_(main|aux)$')
INV_X_RE = re.compile(r'inv(_aux|_tail)?(_x\d+)?$')


def cell_suffix(name):
    """Schematic cell suffix of a shared graph subcircuit: replicate units CTU_<REG>, scaled bit cells CTB<k>_<REG>
    (bank_style scaled, docs/SCHEMATIC.md "Bank styles"), inverters INV / INV_X<n> (INV_AUX, INV_TAIL of a bank with its own sizes, logic.py); None for family cells."""
    if name in CELL_SUFFIX:
        return CELL_SUFFIX[name]
    m = SCALED_CELL_RE.match(name)
    if m:
        return 'CTB%s_%s' % (m.group(1), m.group(2).upper())
    m = INV_X_RE.match(name)
    if m:
        return name.upper()
    return None


def default_spec_parts(graph):
    """Cell suffixes and inner instance names shared by every family."""
    cells, inner = {}, {}
    for sub in graph.get('subcircuits', []):
        suffix = cell_suffix(sub['name'])
        if suffix:
            cells[sub['name']] = suffix
        m = SCALED_CELL_RE.match(sub['name']) or INV_X_RE.match(sub['name'])
        key = ('CT_R3U_' + m.group(2)) if m and sub['name'].startswith('CT_R3B') else ('inv' if m else sub['name'])
        if key in INNER_RENAME:
            inner[suffix] = INNER_RENAME[key]
        if re.fullmatch(r'CT_R3_(main|aux)', sub['name']):
            # replicate: I<bit>_<j> -> U<bit>_<j>; per-bit cells keep IB<k> (an instance B<k> collides with the bit
            # pin/net B<k>: Virtuoso Check warnings)
            inner[CELL_SUFFIX[sub['name']]] = {i['name']: (i['name'] if re.fullmatch(r'IB\d+', i['name']) else 'U' + i['name'][1:])
                                               for i in sub['instances']}
    return cells, inner


def alias(name, family, variant, scope='top'):
    """Translate a v1 schematic name to v2 in the given scope."""
    return naming.translate(name, family, variant, scope)


def reverse_alias(name, family, variant, scope='top'):
    return naming.translate(name, family, variant, scope, reverse=True)


def override_path(path, graph):
    """Resolve a packaged cell/device knob to its existing electrical-graph key."""
    import warnings
    family, variant = graph['family'], graph['variant']
    scope, device = path.split('/', 1)
    cells, inner = default_spec_parts(graph)
    sub = next((s for s in graph['subcircuits'] if cells.get(s['name']) == scope), None)
    if sub is not None:
        renames = {new: old for old, new in inner.get(scope, {}).items()}
        if scope == 'CTU_AUX':
            names = {i['name'] for i in sub['instances']}
            for old in names & {'R0', 'C3', 'R1'}:
                v1 = INNER_RENAME['CT_R3U_aux'].get(old, old)
                v2 = alias(v1, family, variant, 'aux_unit')
                renames[v2] = old
        current = sub['name'] + '/' + renames.get(device, device)
    else:
        spec = load_spec(family, variant, graph)
        module = next((m for m in spec.get('modules', []) if m['name'] == scope), None)
        if not module or device not in module['members']:
            return path
        current = graph['name'] + '/' + device
    warnings.warn(f'{family}/{variant}: {path} is an alias for {current}', stacklevel=2)
    return current


def _rename_symbol(sym, rename):
    if 'pins' in sym:
        sym['pins'] = {rename(p): xy for p, xy in sym['pins'].items()}
    for shape in sym.get('shapes', []):
        if shape['t'] == 'label':
            shape['text'] = rename(shape['text'])
    for key in ('pins', 'ports'):
        if key in sym.get('args', {}):
            sym['args'][key] = [rename(p) for p in sym['args'][key]]


def _v2_spec(graph, spec):
    family, variant = graph['family'], graph['variant']
    used = {}

    def renamed(old, scope, prefix=''):
        new = alias(old, family, variant, scope)
        if new != old:
            used[prefix + old] = prefix + new
        return new

    def net(old):
        return alias(old, family, variant)

    def inst(old):
        return renamed(old, 'instance')

    spec['rename'] = {old: inst(new) for old, new in spec.get('rename', {}).items()}
    for mod in spec.get('modules', []):
        ports = mod.get('ports')
        if ports is None:
            continue
        cell = mod['cell']

        def port(old):
            return renamed(old, cell, cell + '/')

        mod['ports'] = {port(p): net(n) for p, n in ports.items()}
        order = mod.get('port_order', sorted(ports))
        if cell == 'IND_XFMR':
            mod['port_order'] = ['P1', 'P2', 'PCT', 'S1', 'S2', 'SCT']
        elif cell == 'IND_HEAD':
            mod['port_order'] = ['P', 'N', 'CT']
        else:
            mod['port_order'] = [port(p) for p in order]
        if 'port_members' in mod:
            mod['port_members'] = {port(p): members for p, members in mod['port_members'].items()}
        if cell in spec.get('symbols', {}):
            _rename_symbol(spec['symbols'][cell], port)

    plan = spec.get('top')
    if plan:
        plan['instances'] = {inst(k): v for k, v in plan['instances'].items()}
        plan['pins'] = {net(k): v for k, v in plan.get('pins', {}).items()}
        for item in plan.get('labels', []) + plan.get('wires', []):
            if 'net' in item:
                item['net'] = net(item['net'])
    if spec.get('top_symbol'):
        _rename_symbol(spec['top_symbol'], net)
    spec['naming_aliases'] = used


def _tail_spec(graph, spec):
    """Packaging of a design with a tail-resistor array (vco_studio/kernel/tailres.py): the core sources left the rail for
    the array's source net (SN / SP; Hegazi voltage: the tail inductor's ground end TAIL), so a module whose members
    now touch that net exposes it as one more port (named after the net) next to its rail port (still the bulk), and
    a module that no longer touches the rail binds its rail port to the new net. Symbols: the cross-pair keeps the rail
    pin where the paper plan wires it and puts the source pin in the free bulk slot; a box symbol gets the pin in the
    first free slot on the rail side. The array cells and bypass capacitors are generated instances (free column)."""
    rec = graph.get('tail_r')
    if not rec:
        return
    insts = {i['name']: i for i in graph['instances']}
    for side, row in sorted(rec['sides'].items()):
        net, rail = row['net'], row['rail']
        for mod in spec.get('modules', []):
            members = [insts[m] for m in mod['members'] if m in insts]
            inner = set()
            for i in members:
                inner |= {str(v) for v in i.get('nodes', {}).values()}
            ports = mod.get('ports')
            if net not in inner or ports is None:
                continue
            if rail not in inner:
                for p, n in list(ports.items()):
                    if n == rail:
                        ports[p] = net
                        # the paper plan wires that pin to the rail: drop that wire (plan_layout 'detach'), the
                        # pin gets an automatic stub labelled with the new net
                        if spec.get('top'):
                            spec['top'].setdefault('detach', []).append({'inst': mod['name'], 'pin': p, 'net': rail})
                continue
            if net in ports.values():
                continue
            rail_port = next((p for p, n in ports.items() if n == rail), None)
            ports[net] = net
            if mod.get('port_order'):
                mod['port_order'] = list(mod['port_order']) + [net]
            sym = spec.get('symbols', {}).get(mod['cell'])
            if sym is None:
                continue
            kind = sym.get('generator')
            if kind == 'cross_pair':
                pins = list(sym.get('args', {}).get('pins') or ['OUTP', 'OUTN', 'S', 'B'])
                if pins[3] is not None:
                    raise ValueError('tail_r: symbol of %s has no free bulk slot' % mod['cell'])
                pins[3] = net
                sym.setdefault('args', {})['pins'] = pins
            elif kind == 'box':
                where = 'B' if side == 'n' else 'T'
                used = {slot for s_, slot in sym['pins'].values() if s_ == where}
                slot = next(k for k in range(16) if k not in used)
                sym['pins'][net] = [where, slot]
            else:
                raise ValueError('tail_r: cannot add pin %s to the %s symbol of %s' % (net, kind or 'explicit', mod['cell']))
            if rail_port is None:
                raise ValueError('tail_r: module %s has no %s port' % (mod['cell'], rail))


def _v2_cells(graph, spec):
    """Name bank interfaces after packaging, preserving the original Spectre cell interfaces."""
    aux_units = {s['name'] for s in graph['subcircuits']
                 if re.fullmatch(r'CT(?:U|B\d+)_AUX', s['name'])}
    single_ended = bool(aux_units) and all(naming.single_ended_aux(s) for s in graph['subcircuits'] if s['name'] in aux_units)
    aux = aux_units | {'CT_AUX'} if single_ended else set()
    used = spec['naming_aliases']

    def bank_node(cell, node):
        if cell in aux and node == 'N':
            used[cell + '/N'] = cell + '/RTN'
            return 'RTN'
        return node

    from .names_table import port_direction
    for cell in [graph] + graph['subcircuits']:
        suffix = '' if cell is graph else cell['name']
        bank = bool(re.fullmatch(r'CT(?:U|B\d+)?_(MAIN|AUX)', suffix))
        if bank:
            order = {'P': 0, 'N': 1, 'SW': 2, 'VDD': 99, 'VSS': 100}
            cell['ports'].sort(key=lambda p: order[p['name']] if p['name'] in order else 30 - int(p['name'][1:]))
        for p in cell['ports']:
            p['name'] = bank_node(suffix, p['name'])
            p['direction'] = port_direction(suffix, p['name'])
        for i in cell['instances']:
            i['nodes'] = {bank_node(i.get('master'), term): bank_node(suffix, net)
                          for term, net in i['nodes'].items()}


GROUND_PORT = 'GND'
MAGNET_PORT_REVISION = 2          # 1: no GND pin; 2: GND pin when PGS or ring (shielded())


def shielded(params):
    """Does a Flux design carry PGS or a GND ring? Flux semantics: an absent switch means on (legacy designs)."""
    return bool((params or {}).get('pgs_enabled', True)) or bool((params or {}).get('ring_enabled', True))


def magnet_record(sub):
    """What is known about the magnet a cell stands for: the layout's Flux design (``flux_inductor``), else the
    structure the project selects (``magnet``, prepare(magnets=...)), else {}."""
    return sub.get('flux_inductor') or sub.get('magnet') or {}


def attach_ground(graph, net, *, scope=None):
    """Give every magnet cell whose record has a ``ground_port`` its GND port and connect it on the instances of
    ``scope`` (default the graph's top) to ``net``. Returns the instance names connected."""
    subs = {g['name']: g for g in graph.get('subcircuits', [])}
    grounded = {n for n, g in subs.items() if magnet_record(g).get('ground_port')}
    for n in grounded:
        g = subs[n]
        port = magnet_record(g)['ground_port']
        if port not in [p['name'] for p in g['ports']]:
            g['ports'].append({'name': port, 'direction': 'inputOutput'})
            if 'flux_inductor' in g:
                g['flux_inductor']['ports'] = list(g['flux_inductor']['ports']) + [port]
    holder = graph if scope is None else subs[scope]
    done = []
    for inst in holder['instances']:
        if inst.get('master') in grounded:
            inst['nodes'][magnet_record(subs[inst['master']])['ground_port']] = net
            done.append(inst['name'])
    return done


def _add_ground_pin(sym, name=GROUND_PORT):
    """A GND pin with a stub on the symbol's right (else left / below), clear of the other pins."""
    s = copy.deepcopy(sym)
    pts = [p for sh in s['shapes'] for p in (sh.get('pts') or [])] + [list(v) for v in s['pins'].values()]
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    cy = snap((y0 + y1) / 2.0)
    taken = {(round(v[0], 6), round(v[1], 6)) for v in s['pins'].values()}
    for (ax, bx, anchor) in ((x1, snap(x1 + 0.25), 'centerLeft'), (x0, snap(x0 - 0.25), 'centerRight')):
        if (round(bx, 6), round(cy, 6)) not in taken:
            for sh in s['shapes']:
                # a label beside the body at the height of the new pin (the instance name) moves below it
                x, y = sh.get('xy') or (None, None)
                if sh.get('t') == 'label' and x is not None and abs(y - cy) < 0.12 and (x - ax) * (bx - ax) > 0:
                    sh['xy'] = [x, snap(cy - 0.1875)]
            s['shapes'].append({'t': 'line', 'pts': [[ax, cy], [bx, cy]], 'layer': 'device'})
            s['shapes'].append(_lbl(bx + (0.05 if anchor == 'centerLeft' else -0.05), cy + 0.06, name, 0.05,
                                    anchor, 'pin'))
            s['pins'][name] = [bx, cy]
            return s
    by = snap(y0 - 0.25)
    s['shapes'].append({'t': 'line', 'pts': [[x1, y0], [x1, by]], 'layer': 'device'})
    s['shapes'].append(_lbl(x1 + 0.05, by, name, 0.05, 'centerLeft', 'pin'))
    s['pins'][name] = [x1, by]
    return s


def _windings(devices):
    """[(winding, parameter suffix)] of an ideal inductor cell, from its devices L<w>, RSL<w>, RPL<w>: one winding without a
    suffix, or the two halves of a centre-tapped one, the half at the pin P first."""
    names = [n[1:] for n in devices if n[:1] == 'L' and 'RS' + n in devices and 'RP' + n in devices]
    if len(names) == 1:
        return [(names[0], '')]
    ends = {'P' if 'P' in devices['RPL' + n]['nodes'].values() else 'N' if 'N' in devices['RPL' + n]['nodes'].values() else None: n
            for n in names}
    if len(names) != 2 or set(ends) != {'P', 'N'}:
        raise ValueError('an inductor cell has one winding or two halves between P, N and its tap; found %s' % (', '.join('L' + n for n in names) or 'none'))
    return [(ends['P'], '_p'), (ends['N'], '_n')]


def _connected_taps(interface):
    """Magnets whose centre tap is on a net outside them: at a contact, or on a net inside Passive_TOP (passive.joined)."""
    out = {point['magnet'] for section in ('active', 'top_assembly') for point in interface[section]['connection_points'] if point['side'] == 'CT'}
    return out | {end['magnet'] for row in interface['passive'].get('joined') or [] for end in row['terminals'] if end['terminal'] == 'CT'}


def _flux_inductor(sub, request, *, hidden_tap=False):
    """Use the layout's Flux request and keep the ideal winding's electrical values."""
    ports = [p['name'] for p in sub['ports']]
    if set(ports) != set(request['ports'].values()):
        raise ValueError('%s: schematic ports %s differ from layout Flux ports %s'
                         % (sub['name'], ports, list(request['ports'].values())))
    params = request['params']
    # Flux contract: the class (registry, carried by the request) decides the ideal model and the fit topology, not
    # the structure name; without a class the port set decides (a winding pair P1 / S1 is a transformer)
    cls = request.get('class') or ('transformer' if {'P1', 'S1'} <= set(request['ports']) else 'inductor')
    transformer = cls == 'transformer'
    # a structure without the parameter has the tap its ports name (the head transformer always has one)
    center_tap = bool(params.get('center_tap', 'CT' in request['ports'].values())) and not hidden_tap
    if not transformer and center_tap != ('CT' in ports):
        raise ValueError('%s: Flux center tap differs from the schematic interface' % sub['name'])
    cdf = []

    def param(name, default, group, prompt, label=None, numeric=True, editable=True):
        cdf.append(dict(name=name, default=default, group=group, prompt=prompt,
                        label=label, numeric=numeric, editable=editable))
        return name

    param('flux_structure', request['model'], 'Structure', 'Flux structure', numeric=False, editable=False)
    geometry_labels = {'inner_diameter': 'ID', 'width': 'W', 'spacing': 'S'}
    for name, value in params.items():
        numeric = type(value) in (int, float)
        param(name, str(value).lower() if isinstance(value, bool) else value,
              'Geometry' if numeric else 'Structure', name.replace('_', ' ').capitalize(),
              geometry_labels.get(name), numeric=numeric, editable=numeric)

    if request.get('legs'):
        for role, layer in request['layers'].items():
            param('layer_' + role, layer, 'Geometry', role.replace('_', ' ').capitalize() + ' layer', numeric=False)
        for leg, geometry in sorted(request['legs'].items()):
            param('leg_length_' + leg.lower() + '_um', geometry['length_um'], 'Geometry', leg + ' interface length (um)')
            if geometry.get('path_um'):
                param('path_' + leg.lower() + '_um', json.dumps(geometry['path_um'], separators=(',', ':')),
                      'Geometry', leg + ' interface path (TOP um)', numeric=False, editable=False)

    devices = {item['name']: item for item in sub['instances']}
    if transformer:
        for device in devices.values():
            for key, value in device['parameters'].items():
                if type(value) in (int, float):
                    name = '%s_%s' % (device['name'].lower(), key)
                    device['parameters'][key] = param(name, value, 'Ideal', device['name'] + ' ' + key)
    else:
        for winding, suffix in _windings(devices):
            branch = {'_p': ' (P half)', '_n': ' (N half)', '': ''}[suffix]
            for prefix, key, name, prompt, label in (
                ('L', 'l', 'l', 'Inductance (H)', 'L' + suffix),
                ('RSL', 'r', 'rs', 'Series loss (ohm)', None),
                ('RPL', 'r', 'rp', 'Parallel loss (ohm)', None),
            ):
                values = devices[prefix + winding]['parameters']
                values[key] = param(name + suffix, values[key], 'Ideal', prompt + branch, label)
        mutual = [d for d in devices.values() if d['role'] == 'mutual']
        if mutual:
            values = mutual[0]['parameters']
            values['coupling'] = param('k', values['coupling'], 'Ideal', 'Signed half-winding coupling')
    param('snp_file', '', 'Nport', 'Touchstone file', numeric=False)
    param('fmp_pack', '', 'Bookkeeping', 'Model pack ID', numeric=False)
    sub['parameters'] = {p['name']: p['default'] for p in cdf if p['group'] == 'Ideal'}
    # fmp model pack of the structure, or of a structure of the same class when its own is not available yet
    # (registry model_pack status; the request's ``fit``)
    fit = request.get('fit') or {}
    fit_structure = fit.get('structure') or request['model']
    fit_options = {'tap': center_tap, 'pgs': params.get('pgs_enabled', True),
                   'ring': params.get('ring_enabled', True), 'tied': params.get('pgs_connect_ring', False)}
    topology = 'sym_pi_skin_ct' if center_tap else 'sym_pi_skin'
    fit_port_map = {port: port for port in ports}
    if transformer:
        ptap = 'PCT' in request['ports']
        stap = 'SCT' in request['ports']
        fit_options.pop('tap')
        fit_options.update(ptap=ptap, stap=stap)
        topology = 'coupled_pi_skin_ct' if ptap or stap else 'coupled_pi_skin'
        fit_port_map = dict(request['ports'])
    sub['flux_inductor'] = {'structure': request['model'], 'class': cls, 'symbol_shape': request.get('symbol_shape'),
                            'switched': bool(request.get('switched')), 'fit_proxy': bool(fit.get('proxy')),
                            'center_tap': center_tap,
                            'layout_flux': request, 'cdf': cdf, 'ports': ports,
                            'fit_structure': fit_structure, 'fit_options': fit_options,
                            'fit_port_map': fit_port_map, 'topology': topology}
    if hidden_tap:
        sub['flux_inductor']['hidden_ideal_tap'] = True
    if shielded(params):
        # magnetic port revision 2 (docs/PASSIVE.md "GND pin"): a magnet with PGS or a GND ring has a GND pin; it is
        # added by attach_ground() once the net it goes to is known (flat: VSS; split: Passive_TOP's PGS_GND)
        sub['flux_inductor']['ground_port'] = GROUND_PORT
    if 'restyle_symbol' in request:
        sub['flux_inductor']['restyle_symbol'] = request['restyle_symbol']


def package_variant(graph, spec):
    """Package with the shared naming (array/inverter cells) plus the family spec."""
    cells, inner = default_spec_parts(graph)
    full = copy.deepcopy(spec)
    v2 = naming.version(graph) == 'v2'
    if v2:
        _v2_spec(graph, full)
        for sub in graph['subcircuits']:
            unit = naming.UNIT.fullmatch(sub['name'])
            if not unit or unit[1] != 'aux':
                continue
            renames = inner[cells[sub['name']]]
            if naming.single_ended_aux(sub):
                renames = dict(renames, R1='RBP')
                full['naming_aliases'][cells[sub['name']] + '/RBN'] = cells[sub['name']] + '/RBP'
            else:
                renames = dict(renames)
                for name in sorted({i['name'] for i in sub['instances']} & {'R0', 'C3'}):
                    new = alias(name, graph['family'], graph['variant'], 'aux_unit')
                    renames[name] = new
                    if name != new:
                        full['naming_aliases'][cells[sub['name']] + '/' + name] = cells[sub['name']] + '/' + new
            inner[cells[sub['name']]] = renames
    _tail_spec(graph, full)
    full.setdefault('rename_in', {})
    for k, v in inner.items():
        full['rename_in'].setdefault(k, {}).update(v)
    g = package(graph, full)
    # rename array / unit / inverter cells to readable suffixes
    ren = dict(cells)
    for sub in g['subcircuits']:
        if sub['name'] in ren:
            sub['name'] = ren[sub['name']]
    for sub in g['subcircuits'] + [g]:
        for inst in sub['instances']:
            if inst['role'] == 'subckt' and inst['master'] in ren:
                inst['master'] = ren[inst['master']]
    for sub in g['subcircuits']:
        r = full['rename_in'].get(sub['name'], {})
        for inst in sub['instances']:
            inst['name'] = r.get(inst['name'], inst['name'])
    if v2:
        _v2_cells(g, full)
    return g, full


def equivalence_variant(electrical, packaged, full_spec):
    spec = copy.deepcopy(full_spec)
    # inner renames were applied after cell renaming; equivalence only needs name maps
    return equivalence(electrical, packaged, spec)


# ---------------------------------------------------------------- symbols per cell

def _inv_symbol(name='INV'):
    s = symbol_box(name, {'IN': ('L', 0), 'OUT': ('R', 0), 'VDD': ('T', 1), 'VSS': ('B', 1)}, title=name, w=0.75, h=0.75)
    s['shapes'] += [{'t': 'poly', 'pts': [[0.2, 0.2], [0.2, -0.2], [0.5, 0.0]], 'layer': 'device'},
                    {'t': 'ellipse', 'box': [0.5, -0.04, 0.58, 0.04], 'layer': 'device'}]
    return s


# register bits drawn as a column: bank registers (naming.BIT) and the tail-resistor code (tailres.py)
BIT_RE = re.compile(r'(MAIN|AUX|TAIL)_B(\d+)', re.IGNORECASE)


def _bit_order(name):
    m = BIT_RE.match(name)
    return ({'main': 0, 'aux': 1}.get(m.group(1).lower(), 2), -int(m.group(2)))


def adapt_symbol_bits(sym, ports):
    """Re-create register-bit pins of an explicit symbol for the actual register widths.

    The drawn bit column (position of the first bit pin, pitch, stub direction) is kept;
    other pins are left untouched and the column skips their positions."""
    from .schematic_bus import BIT, BUS

    def controls(names):
        order = []
        for name in names:
            match = BIT_RE.fullmatch(name) or BIT.fullmatch(name) or BUS.fullmatch(name)
            if match:
                order.append((*_bit_order(match[1] + '_B' + match[2]), name))
        return [name for _, _, name in sorted(order)]

    have = controls(sym['pins'])
    want = controls(ports)
    if have == want:
        return sym
    s = copy.deepcopy(sym)
    old = {p: tuple(s['pins'][p]) for p in have}
    if old:
        xs = [xy[0] for xy in old.values()]
        ys = [xy[1] for xy in old.values()]
        vertical = len(set(xs)) == 1 or (max(ys) - min(ys)) >= (max(xs) - min(xs))
        first = old[have[0]]
        pts = sorted(old.values(), key=lambda q: (-q[1], q[0]) if vertical else (q[0], -q[1]))
        pitch = (abs(pts[1][1] - pts[0][1]) if vertical else abs(pts[1][0] - pts[0][0])) if len(pts) > 1 else 0.125
        pitch = pitch or 0.125
    else:
        xs = [xy[0] for xy in s['pins'].values()]
        ys = [xy[1] for xy in s['pins'].values()]
        first, vertical, pitch = (min(xs), max(ys) - 0.25), True, 0.125
    # drop old bit stubs and their text
    def touches(sh):
        if sh['t'] == 'label':
            return sh.get('text') in old
        if sh['t'] == 'line':
            return any(tuple(round(v, 6) for v in p) in {tuple(round(v, 6) for v in q) for q in old.values()} for p in sh['pts'])
        return False
    s['shapes'] = [sh for sh in s['shapes'] if not touches(sh)]
    for p in have:
        del s['pins'][p]
    taken = {tuple(round(v, 6) for v in xy) for xy in s['pins'].values()}
    body = [sh['box'] for sh in s['shapes'] if sh['t'] == 'rect' and sh.get('layer', 'device') == 'device']
    x0 = body[0][0] if body else first[0] + 0.25
    k = 0
    for name in want:
        while True:
            xy = (snap(first[0]), snap(first[1] - pitch * k)) if vertical else (snap(first[0] + pitch * k), snap(first[1]))
            k += 1
            if xy not in taken:
                break
        s['pins'][name] = [xy[0], xy[1]]
        taken.add(xy)
        if vertical:
            edge = min(b[0] for b in body) if body else xy[0] + 0.25
            s['shapes'] += [{'t': 'line', 'pts': [[xy[0], xy[1]], [edge, xy[1]]], 'layer': 'device'},
                            _lbl(edge + 0.04, xy[1], name, 0.04, 'centerLeft', 'pin')]
        else:
            s['shapes'] += [{'t': 'line', 'pts': [[xy[0], xy[1]], [xy[0], xy[1] - 0.25 * (1 if xy[1] > 0 else -1)]], 'layer': 'device'},
                            _lbl(xy[0], xy[1] - 0.3 * (1 if xy[1] > 0 else -1), name, 0.04, 'upperCenter', 'pin')]
    return s


def cell_symbol(sub, spec):
    sym = spec.get('symbols', {}).get(sub['name'])
    ports = [p['name'] for p in sub['ports']]
    if sym is not None:
        kind = sym.get('generator')
        if kind is None:
            s = symbol_from_spec(sym)
        elif kind == 'diff_inductor':
            s = sym_diff_inductor(**sym.get('args', {}))
        elif kind == 'two_terminal_inductor':
            s = sym_two_terminal_inductor(**sym.get('args', {}))
        elif kind == 'cross_pair':
            s = sym_cross_pair(**sym.get('args', {}))
        elif kind == 'box':
            s = symbol_box(sub['name'], {k: tuple(v) for k, v in sym['pins'].items()}, sym.get('title'), sym.get('w'), sym.get('h'), sym.get('glyph'))
            s = adapt_symbol_bits(s, ports)
        else:
            raise ValueError('Unknown symbol generator ' + kind)
    elif sub['name'] in ('CT_MAIN', 'CT_AUX'):
        bits = len([p for p in ports if re.fullmatch(r'B\d+', p)])
        s = sym_cap_array(sub['name'][3:].lower(), bits)
    elif sub['name'] in ('CTU_MAIN', 'CTU_AUX') or re.fullmatch(r'CTB\d+_(MAIN|AUX)', sub['name']):
        s = symbol_box(sub['name'], {'P': ('L', 0), 'N': ('R', 0), 'SW': ('T', 0), 'VDD': ('T', 2), 'VSS': ('B', 1)}, title=sub['name'], w=1.0, h=0.75)
    elif re.fullmatch(r'INV(_AUX|_TAIL)?(_X\d+)?', sub['name']):
        s = _inv_symbol(sub['name'])
    else:
        left = [p for p in ports if p not in ('VDD', 'VSS')]
        pins = {}
        for i, p in enumerate(left):
            pins[p] = ('L' if i % 2 == 0 else 'R', i // 2)
        if 'VDD' in ports:
            pins['VDD'] = ('T', 1)
        if 'VSS' in ports:
            pins['VSS'] = ('B', 1)
        s = symbol_box(sub['name'], pins)
    if 'RTN' in ports and 'N' in s['pins']:
        _rename_symbol(s, lambda p: 'RTN' if p == 'N' else p)
    if 'flux_inductor' in sub:
        flux = sub['flux_inductor']
        tapped = flux['center_tap']
        if flux.get('hidden_ideal_tap'):
            s = sym_diff_inductor(ports=('P', 'N', None), title='DIFF')
        if flux.get('restyle_symbol', flux.get('switched')) and flux.get('symbol_shape'):
            s = restyle_magnet(s, flux['symbol_shape'])        # Flux contract: another structure, same ports
        for sh in s['shapes']:
            if sh.get('text') in ('1-turn diff', '1T'):
                sh['text'] = 'DIFF-CT' if tapped else 'OCT'
        labels = [p for p in flux['cdf'] if p['label']]
        for index, param in enumerate(labels):
            sh = _lbl(0, -0.25 - index * 0.065 if tapped or flux.get('hidden_ideal_tap') else -0.43 - index * 0.055,
                      'cdsParam(%d)' % (index + 1), 0.04, 'upperCenter', 'annotate')
            if not tapped and not flux.get('hidden_ideal_tap'):
                sh['xy'][0] = 0.4375
            sh['label_type'] = 'ILLabel'
            sh['preview_text'] = '%s=%s' % (param['label'], param['default'])
            s['shapes'].append(sh)
        if flux.get('ground_port') in ports and flux['ground_port'] not in s['pins']:
            s = _add_ground_pin(s, flux['ground_port'])
    elif 'magnet' in sub:
        magnet = sub['magnet']
        if magnet.get('switched') and magnet.get('symbol_shape'):
            s = restyle_magnet(s, magnet['symbol_shape'])
        if magnet.get('ground_port') in ports and magnet['ground_port'] not in s['pins']:
            s = _add_ground_pin(s, magnet['ground_port'])
    extra = set(s['pins']) - set(ports)
    if extra and extra <= set(sub.get('removed_ports') or ()):
        s = drop_symbol_pins(s, extra)          # a port the graph removed (an unused VDC): no pin on the symbol
    if sorted(s['pins']) != sorted(ports):
        raise ValueError('Symbol pins %s differ from cell ports %s for %s' % (sorted(s['pins']), sorted(ports), sub['name']))
    return s


def readable_pin_labels(sym, lo=0.0625, hi=0.125, ratio=0.015):
    """Pin names large enough to read when Virtuoso fits the symbol in a window: pin labels smaller than
    ``ratio`` x the symbol height (at least ``lo``, at most ``hi``) are enlarged; positions are kept. A large drawn
    symbol (Murphy, 8 grid units tall) otherwise shows its bus pins as unnamed stubs."""
    ys = [y for sh in sym['shapes'] if sh.get('t') != 'label' for _, y in _shape_points(sh)]
    ys += [xy[1] for xy in sym['pins'].values()]
    if not ys:
        return sym
    want = min(hi, max(lo, ratio * (max(ys) - min(ys))))
    if not any(sh.get('t') == 'label' and sh.get('layer') == 'pin' and sh.get('h', lo) < want - 1e-9
               for sh in sym['shapes']):
        return sym
    s = copy.deepcopy(sym)
    for sh in s['shapes']:
        if sh.get('t') == 'label' and sh.get('layer') == 'pin' and sh.get('h', lo) < want:
            sh['h'] = want
    return s


def drop_symbol_pins(sym, names):
    """A symbol without the pins ``names``: their pin entries, the stub lines that end on them and their pin
    labels are removed."""
    s = copy.deepcopy(sym)
    spots = {tuple(round(v, 6) for v in s['pins'][n]) for n in names if n in s['pins']}
    for n in names:
        s['pins'].pop(n, None)

    def keep(sh):
        if sh.get('t') == 'label' and sh.get('text') in names and sh.get('layer', 'pin') == 'pin':
            return False
        if sh.get('t') == 'line' and len(sh.get('pts') or []) == 2:
            ends = {tuple(round(v, 6) for v in pt) for pt in sh['pts']}
            if ends & spots:
                return False
        return True
    s['shapes'] = [sh for sh in s['shapes'] if keep(sh)]
    return s


# ---------------------------------------------------------------- layouts

def _master_key(inst, binding):
    if inst['role'] == 'subckt':
        return '@' + inst['master']
    if inst.get('ideal') or inst['role'] == 'mutual':
        return ideal_master(inst['role'])
    b = binding['roles'][inst.get('binding_role') or inst['role']]
    return b['library'] + '/' + b['cell']


def _terms(inst, binding):
    if inst['role'] == 'subckt':
        return {k: k for k in inst['nodes']}
    if inst.get('ideal') or inst['role'] == 'mutual':
        return {'p': 'PLUS', 'n': 'MINUS'} if inst['role'] != 'mutual' else {}
    return binding['roles'][inst.get('binding_role') or inst['role']]['terminals']


GENERIC_PINS = {
    'nmos': {'d': [0.25, 0.1875], 'g': [0.0, 0.0], 's': [0.25, -0.1875], 'b': [0.25, 0.0]},
    'pmos': {'d': [0.25, -0.1875], 'g': [0.0, 0.0], 's': [0.25, 0.1875], 'b': [0.25, 0.0]},
    'two': {'p': [0.0, 0.0], 'n': [0.0, -0.375], 'b': [0.125, -0.1875]},
}


def generic_binding():
    """Placeholder binding used only to preview/check layouts without a resolved PDK binding."""
    terms = {'nmos': {'d': 'D', 'g': 'G', 's': 'S', 'b': 'B'}, 'pmos': {'d': 'D', 'g': 'G', 's': 'S', 'b': 'B'},
             'cap': {'p': 'PLUS', 'n': 'MINUS', 'b': 'BULK'}, 'res': {'p': 'PLUS', 'n': 'MINUS'}, 'ind': {'p': 'PLUS', 'n': 'MINUS'}}
    return {'name': 'generic-preview', 'roles': {r: {'library': 'generic', 'cell': r, 'terminals': t} for r, t in terms.items()}}


def generic_geometry(role, terminals):
    """Placeholder pin geometry for a master that was not probed (preview/check only;
    native export re-lays out with the probed geometry of the bound masters)."""
    table = GENERIC_PINS.get(role, GENERIC_PINS['two'])
    pins = {}
    extra = 0
    for t, actual in terminals.items():
        if t in table:
            pins[actual] = list(table[t])
        else:
            # a terminal the placeholder symbol does not draw (a confirmed extra MOS terminal): its own free spot
            # above and right of the body, never on top of another pin (two pins on one point short their nets) nor
            # on the escape row of one
            pins[actual] = [0.5, round(0.375 + 0.125 * extra, 6)]
            extra += 1
    return {'pins': pins, 'bbox': [-0.5, -0.5, 0.5, 0.5], 'shapes': [], 'generic': True}


def _keep_binding_role(item, inst):
    """A placed item keeps the instance's binding role (a bank switch model, a per-module device '<role>@<module>'):
    its terminals are that role's, not the plain role's."""
    if inst.get('binding_role'):
        item['binding_role'] = inst['binding_role']


def _placed_pins(inst, binding, geo):
    key = inst['master'] if inst.get('master', '').startswith('@') or '/' in inst.get('master', '') else _master_key(inst, binding)
    if key not in geo and not key.startswith('@'):
        geo[key] = generic_geometry(inst['role'], _terms(inst, binding))
    if key not in geo:
        raise KeyError('No geometry for master %s (instance %s)' % (key, inst['name']))
    pins = geo[key]['pins']
    out = {}
    for term, actual in _terms(inst, binding).items():
        if term not in inst['nodes']:
            continue
        if actual not in pins:
            raise KeyError('Master %s has no pin %s' % (key, actual))
        out[term] = place_point(inst, *pins[actual])
        inst.setdefault('mpins', {})[term] = tuple(pins[actual])
    return out


def _stub(inst_pins, term, length=0.25):
    xs = [p[0] for p in inst_pins.values()]
    ys = [p[1] for p in inst_pins.values()]
    cx, cy = sum(xs) / len(xs), sum(ys) / len(ys)
    x, y = inst_pins[term]
    dx, dy = x - cx, y - cy
    if len(inst_pins) == 1 or (abs(dx) < 1e-9 and abs(dy) < 1e-9):
        return (x, round(y + length, 6))
    if abs(dx) >= abs(dy):
        return (round(x + (length if dx > 0 else -length), 6), y)
    return (x, round(y + (length if dy > 0 else -length), 6))


BODY_BOXES = {}


def _body_box(key):
    if key in BODY_BOXES:
        return BODY_BOXES[key]
    shapes = _CURRENT_SHAPES.get(key, [])
    rects = [sh['box'] for sh in shapes if sh['t'] == 'rect' and sh.get('layer', 'device') == 'device']
    pts = []
    if rects:
        for b in rects:
            pts += [(b[0], b[1]), (b[2], b[3])]
    else:
        pts = [p for sh in shapes if sh['t'] in ('line', 'poly', 'ellipse') for p in _shape_points(sh)]
    box = None
    if pts:
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        box = (min(xs), min(ys), max(xs), max(ys))
    return box


_CURRENT_SHAPES = {}


def _stub_dir(inst, term):
    """Outward direction of a pin in master space (from the body box), then oriented."""
    m = inst.get('mpins', {}).get(term)
    box = _body_box(inst.get('master', '')) if inst.get('master', '').startswith('@') else None
    if m is None or box is None:
        return None
    x, y = m
    eps = 1e-6
    if y > box[3] + eps:
        v = (0, 1)
    elif y < box[1] - eps:
        v = (0, -1)
    elif x < box[0] - eps:
        v = (-1, 0)
    elif x > box[2] + eps:
        v = (1, 0)
    else:
        return None
    return orient_point(inst.get('orient', 'R0'), *v)


def auto_stubs(cell, binding, geo, skip=()):
    """Label stubs for every terminal not already ending a wire."""
    ends = set()
    for w in cell['wires']:
        ends.add(tuple(round(v, 4) for v in w['pts'][0]))
        ends.add(tuple(round(v, 4) for v in w['pts'][-1]))
        for p in w['pts']:
            ends.add(tuple(round(v, 4) for v in p))
    for inst in cell['instances']:
        if inst['name'] in skip:
            continue
        for term, xy in inst['pins'].items():
            if tuple(round(v, 4) for v in xy) in ends:
                continue
            d = _stub_dir(inst, term)
            q = (round(xy[0] + 0.25 * d[0], 6), round(xy[1] + 0.25 * d[1], 6)) if d else _stub(inst['pins'], term)
            net = '0' if inst['nodes'][term] == '0' else str(inst['nodes'][term])
            vertical = abs(q[0] - xy[0]) < 1e-9
            axis = int(vertical)
            # Cadence may drop labels when opposing stubs overlap, even
            # if the graph assigns the same net to both terminals.
            for wire in cell['wires']:
                if wire['net'] != net or not wire.get('auto'):
                    continue
                a, b = wire['pts'][0], wire['pts'][-1]
                if a[1 - axis] != b[1 - axis] or a[1 - axis] != xy[1 - axis]:
                    continue
                lo, hi = sorted((a[axis], b[axis]))
                start, finish = sorted((xy[axis], q[axis]))
                if max(lo, start) >= min(hi, finish):
                    continue
                boundary = lo if xy[axis] < q[axis] else hi
                if abs(boundary - xy[axis]) >= GRID:
                    q = list(q)
                    if abs(boundary - xy[axis]) > GRID:
                        boundary += -GRID if xy[axis] < boundary else GRID
                    q[axis] = boundary
            cell['wires'].append({'net': net, 'pts': [list(xy), list(q)], 'auto': True})
            cell['labels'].append({'net': net, 'xy': list(q), 'orient': 'R90' if vertical else 'R0'})


def _bbox_of(key, geo, shapes_by_key):
    if key in shapes_by_key:
        pts = [p for sh in shapes_by_key[key] for p in _shape_points(sh) if sh['t'] != 'label']
        pts += [tuple(p) for p in geo[key]['pins'].values()]
        if pts:
            xs, ys = [p[0] for p in pts], [p[1] for p in pts]
            return min(xs), min(ys), max(xs), max(ys)
    b = geo.get(key, {}).get('bbox')
    if b:
        return b[0], b[1], b[2], b[3]
    return -0.5, -0.5, 0.5, 0.5


def auto_layout(sub, binding, geo, shapes_by_key, kind=None):
    insts = []
    items = list(sub['instances'])
    rows = []
    if sub['name'] in ('CT_MAIN', 'CT_AUX'):
        by_bit = {}
        for inst in items:
            m = re.match(r'U(\d+)_|IB(\d+)$', inst['name'])
            bit = int(m.group(1) or m.group(2))
            by_bit.setdefault(bit, []).append(inst)
        rows = [by_bit[b] for b in sorted(by_bit, reverse=True)]
    else:
        mut = [i for i in items if i['role'] == 'mutual']
        other = [i for i in items if i['role'] != 'mutual']
        per = 4 if len(other) > 6 else max(1, len(other))
        rows = [other[i:i + per] for i in range(0, len(other), per)]
        if mut:
            rows += [mut[i:i + 6] for i in range(0, len(mut), 6)]
    y = 0.0
    for row in rows:
        boxes = [_bbox_of(_master_key(i, binding), geo, shapes_by_key) for i in row]
        h = max(b[3] - b[1] for b in boxes) if boxes else 1
        x = 0.0
        for inst, b in zip(row, boxes):
            orient = 'R0'
            xy = [snap(x - b[0] + 0.5), snap(y - b[3] - 0.5)]
            item = {'name': inst['name'], 'master': _master_key(inst, binding), 'role': inst['role'], 'xy': xy,
                    'orient': orient, 'nodes': inst['nodes'], 'ideal': inst.get('ideal')}
            _keep_binding_role(item, inst)
            item['pins'] = _placed_pins(item, binding, geo)
            insts.append(item)
            x += (b[2] - b[0]) + 1.25
        y -= h + 1.25
    cell = {'instances': insts, 'wires': [], 'labels': [], 'pins': []}
    xs = [i['xy'][0] for i in insts] or [0]
    left = snap(min(xs) - 2.0)
    top = max([i['xy'][1] for i in insts] or [0])
    for k, p in enumerate(sub['ports']):
        xy = [left, snap(top - 0.375 * k)]
        cell['pins'].append({'name': p['name'], 'xy': xy, 'direction': p.get('direction', 'inputOutput')})
        q = [snap(left + 0.5), xy[1]]
        cell['wires'].append({'net': p['name'], 'pts': [xy, q], 'auto': True})
        cell['labels'].append({'net': p['name'], 'xy': q})
    auto_stubs(cell, binding, geo)
    return cell


def _pin_touches(item, pins, wires):
    """(wrong, right): pins of a placed instance that land on a plan wire of another net / of their own net."""
    wrong = right = 0
    for term, q in pins.items():
        net = item['nodes'].get(term)
        for w in wires:
            pts = [tuple(x) for x in w['pts']]
            if any(_on_segment(tuple(q), a, b) for a, b in zip(pts, pts[1:])):
                if w.get('net') in (None, net):
                    right += 1
                else:
                    wrong += 1
    return wrong, right


def _fit_orient(item, binding, geo, wires):
    """A PDK master whose pins sit elsewhere than the plan assumed (e.g. a PMOS wrapper symbol with D on top like an NMOS, the plan
    was drawn for a PMOS with S on top): when the plan orientation lands a pin on a wire of another net, use the
    orientation that lands every pin on its own net (plan orientation first). Unchanged when the plan fits."""
    wrong, right = _pin_touches(item, item['pins'], wires)
    if not wrong:
        return item
    best = None
    for orient in ORIENTS:
        cand = dict(item, orient=orient)
        pins = _placed_pins(cand, binding, geo)
        w, r = _pin_touches(item, pins, wires)
        if not w and r >= right and (best is None or r > best[0]):
            best = (r, orient, pins)
    if best is not None:
        item['orient'], item['pins'] = best[1], best[2]
        item['orient_fit'] = 'master pins differ from the plan symbol: %s' % best[1]
    return item


def plan_layout(sub, plan, binding, geo):
    """Top-level layout from an explicit plan: placements, wires, labels, pins."""
    insts = []
    # instances the generator adds (fabrication.py: second half of a split fixed cap, DECAP) are not in the
    # paper-figure plan: they go into a free column right of the plan, connected by label stubs
    planned_x = [pl['xy'][0] for pl in plan['instances'].values()] + [q[0] for w in plan.get('wires', []) for q in w['pts']]
    gen_x, gen_y = snap(max(planned_x or [0]) + 2.0), snap(max([pl['xy'][1] for pl in plan['instances'].values()] or [0]))
    for inst in sub['instances']:
        if inst['name'] not in plan['instances'] or inst.get('generated'):
            if not inst.get('generated'):
                raise ValueError('Plan has no placement for %s' % inst['name'])
            pl = {'xy': [gen_x, gen_y], 'orient': 'R0'}
            gen_y = snap(gen_y - 2.5)
        else:
            pl = plan['instances'][inst['name']]
        item = {'name': inst['name'], 'master': _master_key(inst, binding), 'role': inst['role'],
                'xy': [snap(pl['xy'][0]), snap(pl['xy'][1])], 'orient': pl.get('orient', 'R0'), 'nodes': inst['nodes'], 'ideal': inst.get('ideal')}
        _keep_binding_role(item, inst)
        if item['orient'] not in ORIENTS:
            raise ValueError('Invalid orientation for %s' % inst['name'])
        item['pins'] = _placed_pins(item, binding, geo)
        _fit_orient(item, binding, geo, plan.get('wires', []))
        insts.append(item)
    extra = set(plan['instances']) - {i['name'] for i in sub['instances']}
    if extra:
        raise ValueError('Plan places unknown instances %s' % sorted(extra))
    if plan.get('detach'):
        # pins whose net the generator changed (tail-resistor array, _tail_spec): plan wires of the old net that end
        # on such a pin are dropped
        spots = {}
        for d in plan['detach']:
            it = next(i for i in insts if i['name'] == d['inst'])
            spots[tuple(round(v, 6) for v in it['pins'][d['pin']])] = d['net']
        on = lambda q: tuple(round(snap(v), 6) for v in q)
        plan = dict(plan, wires=[w for w in plan.get('wires', [])
                                 if not any(spots.get(on(q)) == w.get('net') for q in (w['pts'][0], w['pts'][-1]))])
    cell = {'instances': insts, 'wires': [], 'labels': [], 'pins': [], 'notes': plan.get('notes', [])}
    ports_now = {p['name'] for p in sub['ports']}
    plan_bits = {w.get('net') for w in plan.get('wires', [])} | {l['net'] for l in plan.get('labels', [])} | set(plan.get('pins', {}))
    plan_bits = {n for n in plan_bits if n and BIT_RE.match(n)}
    bits_now = {n for n in ports_now if BIT_RE.match(n)}
    reroute_bits = plan_bits != bits_now      # register width changed: bits get automatic stubs and pins
    plan = dict(plan)
    if reroute_bits:
        plan['wires'] = [w for w in plan.get('wires', []) if not (w.get('net') and BIT_RE.match(w['net']))]
        plan['labels'] = [l for l in plan.get('labels', []) if not BIT_RE.match(l['net'])]
        plan['pins'] = {k: v for k, v in plan.get('pins', {}).items() if not BIT_RE.match(k)}
    for w in plan.get('wires', []):
        pts = [[snap(x), snap(y)] for x, y in w['pts']]
        cell['wires'].append({'net': w.get('net'), 'pts': pts})
    for lab in plan.get('labels', []):
        cell['labels'].append(dict(lab, xy=[snap(lab['xy'][0]), snap(lab['xy'][1])]))
    bank_supply_pins = {i['pins']['VDD'] for i in insts if i['nodes'].get('VDD') == 'VDDB'}
    if bank_supply_pins:
        # The paper plans use a separate labelled VDD stub for each array.
        labels = {tuple(lab['xy']): lab for lab in cell['labels'] if lab['net'] == 'VDD'}
        for wire in cell['wires']:
            if wire['net'] != 'VDD' or len(wire['pts']) != 2:
                continue
            a, b = map(tuple, wire['pts'])
            if b in bank_supply_pins:
                a, b = b, a
            if a in bank_supply_pins and b in labels:
                wire['net'] = labels[b]['net'] = 'VDDB'
    ports = {p['name']: p.get('direction', 'inputOutput') for p in sub['ports']}
    placed = plan.get('pins', {})
    unknown = set(placed) - set(ports)
    if unknown:
        raise ValueError('Plan places unknown pins %s' % sorted(unknown))
    xs = [p[0] for i in insts for p in i['pins'].values()] + [v['xy'][0] for v in placed.values()]
    xs += [q[0] for w in cell['wires'] for q in w['pts']]
    ys = [p[1] for i in insts for p in i['pins'].values()] or [0]
    xs = xs or [0]
    auto_x = snap(min(xs) - 1.5)          # a separate column, clear of placed pins and wires
    k = 0
    for name in ports:
        if name in placed:
            xy = [snap(placed[name]['xy'][0]), snap(placed[name]['xy'][1])]
            cell['pins'].append({'name': name, 'xy': xy, 'direction': ports[name], 'orient': placed[name].get('orient', 'R0')})
            if placed[name].get('stub', True) and not any(tuple(xy) == tuple(p) for w in cell['wires'] for p in (w['pts'][0], w['pts'][-1])):
                d = placed[name].get('side', 'L')
                q = [snap(xy[0] + (0.5 if d == 'L' else -0.5)), xy[1]]
                cell['wires'].append({'net': name, 'pts': [xy, q], 'auto': True})
                cell['labels'].append({'net': name, 'xy': q, 'just': 'lowerLeft' if d == 'L' else 'lowerRight'})
        else:
            xy = [auto_x, snap(max(ys) - 0.375 * k)]
            k += 1
            cell['pins'].append({'name': name, 'xy': xy, 'direction': ports[name]})
            q = [snap(xy[0] + 0.5), xy[1]]
            cell['wires'].append({'net': name, 'pts': [xy, q], 'auto': True})
            cell['labels'].append({'net': name, 'xy': q})
    auto_stubs(cell, binding, geo)
    return cell


# ---------------------------------------------------------------- module templates (wired)

def _mk(inst, binding, geo, xy, orient='R0'):
    item = {'name': inst['name'], 'master': _master_key(inst, binding), 'role': inst['role'],
            'xy': [snap(xy[0]), snap(xy[1])], 'orient': orient, 'nodes': inst['nodes'], 'ideal': inst.get('ideal')}
    _keep_binding_role(item, inst)
    item['pins'] = _placed_pins(item, binding, geo)
    return item


def _ports_left(cell, sub, x, y0):
    for k, p in enumerate(sub['ports']):
        xy = [snap(x), snap(y0 - 0.375 * k)]
        cell['pins'].append({'name': p['name'], 'xy': xy, 'direction': p.get('direction', 'inputOutput')})


def template_inductor(sub, binding, geo):
    """Winding cell: per winding a series-loss R over the winding with the parallel-loss R beside it."""
    insts = {i['name']: i for i in sub['instances']}
    windings = [i for i in sub['instances'] if i['role'] == 'ind']
    if not windings or any(not i.get('ideal') for i in sub['instances'] if i['role'] in ('ind', 'res')):
        return None
    cell = {'instances': [], 'wires': [], 'labels': [], 'pins': []}
    used = set()
    x = 0.0
    for w in windings:
        nm = w['name'][1:]
        rs, rp = insts.get('RSL' + nm), insts.get('RPL' + nm)
        if not rs or not rp or rs['nodes']['n'] != w['nodes']['p'] or rp['nodes']['p'] != rs['nodes']['p'] or rp['nodes']['n'] != w['nodes']['n']:
            return None
        a = _mk(rs, binding, geo, (x, 0.0))
        b = _mk(w, binding, geo, (x, -0.625))
        c = _mk(rp, binding, geo, (x + 0.75, -0.3125))
        cell['instances'] += [a, b, c]
        used |= {rs['name'], w['name'], rp['name']}
        top, bot = str(rs['nodes']['p']), str(w['nodes']['n'])
        cell['wires'].append({'net': str(rs['nodes']['n']), 'pts': [list(a['pins']['n']), list(b['pins']['p'])]})
        ytop, ybot = 0.3125, b['pins']['n'][1] - 0.3125
        cell['wires'].append({'net': top, 'pts': [list(a['pins']['p']), [x, ytop], [x + 0.75, ytop], list(c['pins']['p'])]})
        cell['wires'].append({'net': bot, 'pts': [list(b['pins']['n']), [x, ybot], [x + 0.75, ybot], list(c['pins']['n'])]})
        cell['labels'].append({'net': top, 'xy': [snap(x + 0.375), ytop]})
        cell['labels'].append({'net': bot, 'xy': [snap(x + 0.375), snap(ybot)]})
        x += 2.0
    k = 0
    for i in sub['instances']:
        if i['name'] in used:
            continue
        if i['role'] != 'mutual':
            return None
        cell['instances'].append(_mk(i, binding, geo, (0.25 + 1.0 * k, -2.25)))
        k += 1
    _ports_left(cell, sub, -2.0, 0.25)
    return cell


def template_cross_pair(sub, binding, geo):
    mos = [i for i in sub['instances'] if i['role'] in ('nmos', 'pmos')]
    if len(sub['instances']) != 2 or len(mos) != 2 or mos[0]['role'] != mos[1]['role']:
        return None
    a, b = mos
    if not (a['nodes']['g'] == b['nodes']['d'] and b['nodes']['g'] == a['nodes']['d']):
        return None
    key = _master_key(a, binding)
    if key not in geo:
        geo[key] = generic_geometry(a['role'], _terms(a, binding))
    pins = geo[key]['pins']
    t = binding['roles'][a.get('binding_role') or a['role']]['terminals']
    G, D, S_ = pins[t['g']], pins[t['d']], pins[t['s']]
    sgn = 1 if a['role'] == 'nmos' else -1
    if not (G[0] < D[0] and abs(D[0] - S_[0]) < 1e-9 and (D[1] - S_[1]) * sgn > 0):
        return None
    dx = D[0] - G[0]
    xl, xr = 0.0, 1.0
    L = _mk(a, binding, geo, (xl, 0.0), 'MY')
    R = _mk(b, binding, geo, (xr, 0.0), 'R0')
    cell = {'instances': [L, R], 'wires': [], 'labels': [], 'pins': []}
    xm = (xl + xr) / 2
    x1, x2 = snap(xm - 0.125), snap(xm + 0.125)
    gy = L['pins']['g'][1]
    dl, dr = L['pins']['d'], R['pins']['d']
    top = snap(dl[1] + sgn * 0.75)
    cell['wires'].append({'net': str(a['nodes']['d']), 'pts': [list(dl), [dl[0], top]]})
    cell['wires'].append({'net': str(b['nodes']['d']), 'pts': [list(dr), [dr[0], top]]})
    y1, y2 = snap(gy + sgn * 0.4375), snap(gy + sgn * 0.5625)
    cell['wires'].append({'net': str(a['nodes']['g']), 'pts': [list(L['pins']['g']), [x1, gy], [x1, y1], [dr[0], y1]]})
    cell['wires'].append({'net': str(b['nodes']['g']), 'pts': [list(R['pins']['g']), [x2, gy], [x2, y2], [dl[0], y2]]})
    cell['labels'].append({'net': str(a['nodes']['d']), 'xy': [dl[0], top]})
    cell['labels'].append({'net': str(b['nodes']['d']), 'xy': [dr[0], top]})
    sl, sr = L['pins']['s'], R['pins']['s']
    bot = snap(sl[1] - sgn * 0.3125)
    cell['wires'].append({'net': str(a['nodes']['s']), 'pts': [list(sl), [sl[0], bot], [sr[0], bot], list(sr)]})
    cell['labels'].append({'net': str(a['nodes']['s']), 'xy': [snap(xm), bot]})
    _ports_left(cell, sub, -2.25, 0.75)
    auto_stubs(cell, binding, geo)
    return cell


def _split_symbols(top, masters):
    """Face the split interface ports toward each other with aligned pin rows."""
    from .schematic_order import split_block

    blocks = {split_block(inst, masters): inst for inst in top['instances']}
    if not {'active_top', 'passive_top'} <= blocks.keys():
        return {}
    active, passive = (blocks[key] for key in ('active_top', 'passive_top'))
    common = sorted(set(active['nodes'].values()) & set(passive['nodes'].values()))
    rows = {net: k for k, net in enumerate(common)}
    maps = {}
    for inst, inner, outer in ((active, 'R', 'L'), (passive, 'L', 'R')):
        pins = {}
        outside = 0
        for port, net in inst['nodes'].items():
            if net in rows and (inner, rows[net]) not in pins.values():
                pins[port] = (inner, rows[net])
            else:
                pins[port] = (outer, outside)
                outside += 1
        maps[inst['master']] = pins
    height = .25 * (max([k for pins in maps.values() for _, k in pins.values()] or [0]) + 3)
    symbols = {name: symbol_box(name, pins, w=2.75, h=height) for name, pins in maps.items()}
    for symbol in symbols.values():
        for shape in symbol['shapes']:
            if shape['t'] == 'label':
                shape['h'] = .075 if shape['layer'] == 'pin' else .12
    return symbols


def build_layout(packaged, full_spec, binding, geometry=None):
    """Symbols + schematic layout for every cell of a packaged graph."""
    from .schematic_bus import BIT, BUS, drawing_graph
    from .schematic_order import cell_role, port_side
    from .schematic_place import arrange_labels, instance_bounds, place

    packaged = drawing_graph(packaged)
    geo = copy.deepcopy(geometry) if geometry is not None else copy.deepcopy(master_symbols())
    shapes_by_key = {k: v.get('shapes', []) for k, v in geo.items()}
    global _CURRENT_SHAPES
    _CURRENT_SHAPES = shapes_by_key
    BODY_BOXES.clear()
    cells = {}
    masters = {sub['name']: sub for sub in packaged['subcircuits']}
    split_symbols = _split_symbols(packaged, masters)
    for sub in packaged['subcircuits']:
        if sub['name'] in split_symbols:
            sym = split_symbols[sub['name']]
        elif any(BIT.fullmatch(p['name']) or BUS.fullmatch(p['name']) for p in sub['ports']):
            pins = {}
            for port in sub['ports']:
                side = 'L' if port_side(port, cell_role(sub, {})) == 'left' else 'R'
                pins[port['name']] = (side, sum(p[0] == side for p in pins.values()))
            sym = symbol_box(sub['name'], pins, w=1.75)
        else:
            sym = cell_symbol(sub, full_spec)
        geo['@' + sub['name']] = {'pins': sym['pins']}
        shapes_by_key['@' + sub['name']] = sym['shapes']
        cells[sub['name']] = {'symbol': sym}
    top_sym_spec = full_spec.get('top_symbol')
    top_sub = {'name': packaged['name'], 'ports': packaged['ports'], 'removed_ports': packaged.get('removed_ports') or []}
    if top_sym_spec:
        if top_sym_spec.get('generator') is None:
            ports = [p['name'] for p in packaged['ports']]
            top_sym_spec = adapt_symbol_bits(top_sym_spec, ports)
            if 'VDDB' in ports and 'VDDB' not in top_sym_spec['pins']:
                top_sym_spec = copy.deepcopy(top_sym_spec)
                x, y = top_sym_spec['pins']['VDD']
                x = snap(x + 0.5)
                top_sym_spec['pins']['VDDB'] = [x, y]
                top_sym_spec['shapes'].extend([
                    {'t': 'line', 'pts': [[x, y], [x, y - 0.25]], 'layer': 'device'},
                    _lbl(x, y - 0.25, 'VDDB', 0.0625, 'upperCenter', 'pin'),
                ])
        top_sym = cell_symbol(top_sub, {'symbols': {packaged['name']: top_sym_spec}})
    else:
        top_sym = cell_symbol(top_sub, {})
    cells[packaged['name']] = {'symbol': top_sym}
    for cell in cells.values():
        cell['symbol'] = readable_pin_labels(cell['symbol'])
    for sub in packaged['subcircuits'] + [packaged]:
        role = cell_role(sub, masters, top=sub is packaged)
        if role is None:
            role = sub.get('kind') or ('inverter' if sub['name'].startswith('INV') else None)
        cell = template_inductor(sub, binding, geo) if role == 'inductor' else None
        if cell:
            for item in cell['instances']:
                item['bbox'] = instance_bounds(item, geo, shapes_by_key)
            for pin in cell['pins']:
                pin['side'] = 'left'
        cells[sub['name']]['schematic'] = cell or place(sub, binding, geo, shapes_by_key, role, masters)
    for c in cells.values():
        lay = c['schematic']
        name_all_nets(lay)
        if 'role' in lay:
            arrange_labels(lay)
    return {'top': packaged['name'], 'cells': cells, 'shapes': shapes_by_key}


DRAWING_SCHEMA = 'vco.schematic-drawing.v2'


def drawing_record(layout):
    """Serialize the drawing, including the point-keyed bus tap map."""
    cells = {}
    for name, cell in layout['cells'].items():
        plan = dict(cell['schematic'])
        if 'bus_taps' in plan:
            plan['bus_taps'] = list(plan['bus_taps'].items())
        cells[name] = dict(cell, schematic=plan)
    return dict(layout, cells=cells, schema=DRAWING_SCHEMA)


def restore_drawing(record):
    """Restore coordinate tuples used by the shared geometry and net checks."""
    for cell in record['cells'].values():
        plan = cell['schematic']
        for item in plan['instances']:
            item['pins'] = {term: tuple(p) for term, p in item['pins'].items()}
        if 'bus_taps' in plan:
            plan['bus_taps'] = {tuple(p): tuple(nets) for p, nets in plan['bus_taps']}
    return record


def name_all_nets(cell):
    """Every wired net gets at least one label so OA keeps the graph net name."""
    have = {lab['net'] for lab in cell['labels']}
    for w in cell['wires']:
        net = w.get('net')
        if net is None or net in have:
            continue
        a, b = w['pts'][0], w['pts'][1]
        cell['labels'].append({'net': net, 'xy': [round((a[0] + b[0]) / 2, 6), round((a[1] + b[1]) / 2, 6)]})
        have.add(net)


def check_layout(layout):
    from .schematic_place import geometry_errors

    report = {}
    for name, cell in layout['cells'].items():
        checked = connectivity_check(cell['schematic'])
        issues = geometry_errors(cell['schematic'])
        checked['errors'].extend(issues)
        checked['error_count'] += len(issues)
        checked['ok'] = not checked['error_count']
        report[name] = checked
    return {'ok': all(r['ok'] for r in report.values()), 'cells': report}


# ---------------------------------------------------------------- preview (PNG)

def render_cell(layout, cell_name, path, scale=110, margin=1.0, view='schematic', title=None):
    from PIL import Image, ImageDraw, ImageFont
    cell = layout['cells'][cell_name]
    shapes_by_key = layout['shapes']
    ink, wire_c, pin_c, lab_c, inst_c = (30, 45, 70), (40, 110, 160), (200, 40, 40), (20, 120, 60), (150, 90, 20)
    prims = []   # (kind, data, color)

    def add_shapes(shapes, tf, color):
        for sh in shapes:
            if sh['t'] in ('line', 'poly'):
                prims.append(('line' if sh['t'] == 'line' else 'poly', [tf(*p) for p in sh['pts']], color))
            elif sh['t'] == 'rect':
                b = sh['box']
                pts = [tf(b[0], b[1]), tf(b[2], b[1]), tf(b[2], b[3]), tf(b[0], b[3]), tf(b[0], b[1])]
                prims.append(('line', pts, color))
            elif sh['t'] in ('ellipse', 'arc'):
                b = sh['box']
                c = tf((b[0] + b[2]) / 2, (b[1] + b[3]) / 2)
                rx, ry = abs(b[2] - b[0]) / 2, abs(b[3] - b[1]) / 2
                a0, a1 = (0, 360) if sh['t'] == 'ellipse' else (sh['start'], sh['stop'])
                n = 24
                pts = []
                for k in range(n + 1):
                    a = math.radians(a0 + (a1 - a0) * k / n)
                    # the transform handles orientation; sample in master space
                    mx = (b[0] + b[2]) / 2 + rx * math.cos(a)
                    my = (b[1] + b[3]) / 2 + ry * math.sin(a)
                    pts.append(tf(mx, my))
                prims.append(('line', pts, color))
            elif sh['t'] == 'label':
                prims.append(('text', (tf(*sh['xy']), sh.get('preview_text', sh['text']), sh.get('just', 'centerCenter'), sh.get('h', 0.0625)), lab_c if sh.get('layer') == 'pin' else color))

    if view == 'symbol':
        sym = cell['symbol']
        add_shapes(sym['shapes'], lambda x, y: (x, y), ink)
        for p, xy in sym['pins'].items():
            prims.append(('pin', tuple(xy), pin_c))
    else:
        sch = cell['schematic']
        for inst in sch['instances']:
            def tf(x, y, inst=inst):
                return place_point(inst, x, y)
            shapes = [dict(s) for s in shapes_by_key.get(inst['master'], [])]
            if not shapes:
                xs = [p[0] for p in inst['pins'].values()] or [inst['xy'][0]]
                ys = [p[1] for p in inst['pins'].values()] or [inst['xy'][1]]
                prims.append(('line', [(min(xs), min(ys)), (max(xs), min(ys)), (max(xs), max(ys)), (min(xs), max(ys)), (min(xs), min(ys))], ink))
            for s in shapes:
                if s['t'] == 'label' and s['text'].startswith('[@'):
                    if s['text'] == '[@instanceName]':
                        s = dict(s, text=inst['name'])
                    else:
                        continue
                add_shapes([s], tf, inst_c if s['t'] == 'label' and s.get('layer') == 'instance' else ink)
            if not any(s.get('text') == '[@instanceName]' for s in shapes):
                xs = [p[0] for p in inst['pins'].values()] or [inst['xy'][0]]
                prims.append(('text', ((max(xs) + 0.15, inst['xy'][1] - 0.1), inst['name'], 'centerLeft', 0.07), inst_c))
        for w in sch['wires']:
            prims.append(('bus' if w.get('bus') else 'wire', [tuple(p) for p in w['pts']], wire_c))
        for lab in sch['labels']:
            prims.append(('text', (tuple(lab['xy']), lab.get('display', lab['net']), lab.get('just', 'lowerLeft') if lab.get('orient', 'R0') == 'R0' else 'R90', 0.06), wire_c))
        for p in sch['pins']:
            prims.append(('pin', tuple(p['xy']), pin_c))
            right = p.get('side') == 'right'
            offset = .1 if right else -.1
            prims.append(('text', ((p['xy'][0] + offset, p['xy'][1]), p['name'],
                                   'centerLeft' if right else 'centerRight', 0.07), pin_c))
    pts = []
    for kind, data, _ in prims:
        if kind in ('line', 'poly', 'wire', 'bus'):
            pts += data
        elif kind == 'pin':
            pts.append(data)
        else:
            pts.append(data[0])
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    x0, x1, y0, y1 = min(xs) - margin, max(xs) + margin, min(ys) - margin, max(ys) + margin
    W, H = int((x1 - x0) * scale), int((y1 - y0) * scale) + 40
    img = Image.new('RGB', (W, H), 'white')
    d = ImageDraw.Draw(img)

    def P(p):
        return ((p[0] - x0) * scale, (y1 - p[1]) * scale + 40)

    def font(h):
        size = max(9, int(h * scale * 1.6))
        for f in ('/usr/share/fonts/dejavu/DejaVuSans.ttf', '/usr/share/fonts/dejavu-sans-fonts/DejaVuSans.ttf'):
            try:
                return ImageFont.truetype(f, size)
            except OSError:
                pass
        return ImageFont.load_default()
    for kind, data, color in prims:
        if kind == 'line':
            d.line([P(p) for p in data], fill=color, width=2)
        elif kind == 'poly':
            d.polygon([P(p) for p in data], outline=color)
        elif kind in ('wire', 'bus'):
            d.line([P(p) for p in data], fill=color, width=5 if kind == 'bus' else 3)
            for p in (data[0], data[-1]):
                q = P(p)
                d.ellipse([q[0] - 2, q[1] - 2, q[0] + 2, q[1] + 2], fill=color)
        elif kind == 'pin':
            q = P(data)
            d.rectangle([q[0] - 4, q[1] - 4, q[0] + 4, q[1] + 4], outline=color, width=2)
    for kind, data, color in prims:
        if kind != 'text':
            continue
        (x, y), text, just, h = data
        f = font(h)
        q = P((x, y))
        if just == 'R90':
            tw, th = d.textbbox((0, 0), text, font=f)[2:]
            tmp = Image.new('RGBA', (tw + 2, th + 2), (255, 255, 255, 0))
            ImageDraw.Draw(tmp).text((0, 0), text, fill=color, font=f)
            tmp = tmp.rotate(90, expand=True)
            img.paste(tmp, (int(q[0] - tmp.width), int(q[1] - tmp.height)), tmp)
            continue
        tw, th = d.textbbox((0, 0), text, font=f)[2:]
        ax = {'Left': 0, 'Center': -tw / 2, 'Right': -tw}
        ay = {'lower': -th, 'center': -th / 2, 'upper': 0}
        m = re.match(r'(lower|center|upper)(Left|Center|Right)', just)
        dx, dy = (ax[m.group(2)], ay[m.group(1)]) if m else (-tw / 2, -th / 2)
        d.text((q[0] + dx, q[1] + dy), text, fill=color, font=f)
    d.text((8, 8), title or (cell_name + ' / ' + view), fill=(0, 0, 0), font=font(0.09))
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    img.save(path)
    return {'path': str(path), 'size': [W, H]}


# ---------------------------------------------------------------- one-call entry

def prepare(family, variant, project=None, spec=None, binding=None, geometry=None, graph=None,
            magnetic_requests=None, decap=None, split_interface=None, logical_split_cell=None, magnets=None):
    """Electrical graph -> packaged graph + layout + checks for one variant.

    Pass graph and binding to package an already generated design.
    magnetic_requests maps cell suffixes to Flux requests for native views.
    decap applies the layout DECAP after verifying equivalence to the input graph.
    magnets ({magnet cell: record}, passive_select.drawn_magnets) gives the cells without a Flux request the symbol
    shape and the GND pin of the structure the project selects; their electrical content stays the ideal winding.
    """
    from .generator import make_graph
    from .catalog import default_project
    if graph is None:
        project = project or default_project(family, variant)
        graph, resolved = make_graph(project)
        binding = binding or resolved['binding']
    if binding is None:
        raise ValueError('binding is required with an explicit graph')
    if not all(v.get('library') for v in binding.get('roles', {}).values()):
        # netlist-only binding: draw with generic placeholder masters (preview/check only;
        # native export probes the masters of the user's resolved binding)
        binding = generic_binding()
    spec = spec if spec is not None else load_spec(family, variant, graph)
    packaged, full = package_variant(graph, spec)
    selection = None
    connected_taps = set()
    if split_interface is not None:
        from . import split_schematic
        magnetic_requests, selection = split_schematic.magnetic_requests(split_interface, packaged)
        connected_taps = _connected_taps(split_interface)
        split_interface = dict(split_interface, versions=dict(split_interface.get('versions', {}), flux_selection=selection))
    for sub in packaged['subcircuits']:
        if sub['name'] in (magnetic_requests or {}):
            request = magnetic_requests[sub['name']]
            inst = next(i for i in packaged['instances'] if i.get('master') == sub['name'])
            hidden_tap = split_interface is not None and 'CT' in inst['nodes'] and inst['name'] not in connected_taps
            if hidden_tap:
                # The ideal half windings still share their original internal node.
                sub['ports'] = [p for p in sub['ports'] if p['name'] != 'CT']
                inst['nodes'].pop('CT')
                request['ports'] = {port: term for port, term in request['ports'].items() if term != 'CT'}
                for winding in sub['instances']:
                    winding['nodes'] = {term: 'TAP' if node == 'CT' else node for term, node in winding['nodes'].items()}
            _flux_inductor(sub, request, hidden_tap=hidden_tap)
        elif sub['name'] in (magnets or {}):
            sub['magnet'] = dict(magnets[sub['name']])
            if sub['magnet'].pop('ground'):
                sub['magnet']['ground_port'] = GROUND_PORT
    # magnetic port revision 2: a shielded magnet's GND pin on the chip ground (flat); a split moves it onto
    # Passive_TOP's PGS_GND (layout.hier.split_packaged, which also decides whether PGS_GND exists)
    attach_ground(packaged, 'VSS')
    eq = equivalence_variant(graph, packaged, full)
    decap_applied = None
    if decap is not None:
        from .lvs_cdl import apply_decap
        decap_applied = apply_decap(packaged, binding, decap)
    split = None
    if split_interface is not None or logical_split_cell is not None:
        from . import split_schematic
        # Compare with the flat graph after applying the same intentional DECAP
        # override; still require the original packaging proof above.
        flat = packaged
        shielded_magnets = None
        if magnets and split_interface is None:
            shielded_magnets = {i['name']: bool(magnets[i['master']]['ground']) for i in flat['instances']
                                if i.get('master') in magnets}
        packaged, split = split_schematic.package(flat, split_interface, cell=logical_split_cell,
                                                  shielded=shielded_magnets)
        split_schematic.attach_passive_ground(packaged, split, from_interface=split_interface is not None)
        split_layout_spec = split_schematic.schematic_spec(packaged, full, split)
        split_eq = equivalence(flat, packaged, {})
        eq = dict(eq, split=split_eq, equivalent=eq['equivalent'] and split_eq['equivalent'])
        full = split_layout_spec
    layout = build_layout(packaged, full, binding, geometry)
    conn = check_layout(layout)
    from .names_table import build_names
    names = build_names(graph, packaged, full, binding, family, variant)
    names['hierarchy'] = 'split' if split else 'flat'
    if split:
        names['interface_pins'] = split['pins']
        names['measurement_points'] = split['measurement_points']
        names['flux_selection'] = selection
        if 'tail_contact_aliases' in split:
            names['tail_contact_aliases'] = split['tail_contact_aliases']
        names['path_aliases'] = [{'split': row['packaged'], 'flat': row['packaged'].split('/', 1)[1]}
                                 for row in names['instances'] if '/' in row['packaged']
                                 and row['packaged'].split('/', 1)[0] in ('Active_TOP', 'Passive_TOP')
                                 and not row['packaged'].split('/', 1)[1].startswith('SHORT_')]
    return {'graph': graph, 'packaged': packaged, 'names': names, 'spec': full, 'layout': layout, 'binding': binding,
            'split': split, 'interface': split_interface, 'magnet_ports': magnet_ports(packaged),
            'equivalence': eq, 'decap_override': decap_applied, 'connectivity': conn, 'ok': eq['equivalent'] and conn['ok']}


def magnet_ports(packaged, note=None):
    """Record of the magnetic port revision: {revision, ground: {cell: port}, note}."""
    out = {'revision': MAGNET_PORT_REVISION,
           'ground': {g['name']: magnet_record(g)['ground_port'] for g in packaged.get('subcircuits', [])
                      if magnet_record(g).get('ground_port')}}
    if note:
        out['note'] = note
    return out


# ---------------------------------------------------------------- CLI

def describe(prep):
    """Text summary of the top cell for plan authors: masters, nets, R0 pin offsets."""
    from .schematic_bus import drawing_graph

    lay = prep['layout']
    top = drawing_graph(prep['packaged'])
    classes = {n['name']: n['class'] for n in prep['names']['nets'] if not n['path']}
    lines = ['TOP CELL %s  ports: %s' % (top['name'], ' '.join(p['name'] for p in top['ports'])), '',
             'Top-level instances (pin offsets are master-relative, orientation R0; apply orient then add xy):']
    for inst in top['instances']:
        if inst['role'] == 'subckt':
            sym = lay['cells'][inst['master']]['symbol']
            pins = sym['pins']
            kind = 'module ' + inst['master']
        else:
            rb = None if inst.get('ideal') else prep['binding']['roles'][inst.get('binding_role') or inst['role']]
            key = ideal_master(inst['role']) if inst.get('ideal') else rb['library'] + '/' + rb['cell']
            ms = master_symbols().get(key, {})
            terms = {'p': 'PLUS', 'n': 'MINUS'} if inst.get('ideal') else rb['terminals']
            pins = {t: ms.get('pins', {}).get(a) for t, a in terms.items()}
            kind = key + (' %s' % inst.get('parameters', {}).get('c', '') if inst['role'] == 'cap' else '')
        lines.append('  %-10s %s' % (inst['name'], kind))
        for t, net in inst['nodes'].items():
            lines.append('      %-8s net=%-10s class=%-9s pin@%s' % (t, net, classes.get(net.split(',')[0], 'signal'), pins.get(t)))
    lines.append('')
    lines.append('Module symbols (current spec); IND_* symbols may be redesigned in the plan:')
    for sub in top['subcircuits']:
        if any(i['role'] == 'subckt' and i['master'] == sub['name'] for i in top['instances']):
            lines.append('  %-10s ports %s' % (sub['name'], [p['name'] for p in sub['ports']]))
    return '\n'.join(lines)


def _cli_project(args):
    """Project for describe/check/preview: --project file and/or --bank-style on the variant default."""
    project = read_json(args.project) if getattr(args, 'project', None) else None
    style = getattr(args, 'bank_style', None)
    version = getattr(args, 'naming', None)
    capacitor = getattr(args, 'capacitor', None)
    if style or version or capacitor:
        if project is None:
            from .catalog import default_project
            project = default_project(args.family, args.variant)
        project = dict(project)
        if style:
            project['bank_style'] = style
        if version:
            project['naming'] = version
        if capacitor:
            project['capacitor'] = capacitor
    return project


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description='VCO schematic packaging: describe / check / preview')
    sp = ap.add_subparsers(dest='cmd', required=True)
    for name in ('describe', 'check', 'preview'):
        c = sp.add_parser(name)
        c.add_argument('family')
        c.add_argument('variant')
        c.add_argument('--spec', help='packaging spec file (default: the family pack, packs/schematic/<family>/schematic/<variant>.json)')
        c.add_argument('--naming', choices=('v1', 'v2'))
        c.add_argument('--project', help='project JSON (default: the variant default project)')
        c.add_argument('--bank-style', choices=['replicate', 'replicate_mcap', 'scaled'], help='bank_style of the project (docs/SCHEMATIC.md)')
        c.add_argument('--capacitor', choices=['mom', 'mim'], help='capacitor kind of every group (docs/SCHEMATIC.md "Capacitor kind")')
        if name == 'preview':
            c.add_argument('--out', required=True)
            c.add_argument('--all', action='store_true', help='also render every module cell')
            c.add_argument('--scale', type=int, default=110)
    a = ap.parse_args(argv)
    spec = read_json(a.spec) if a.spec else None
    prep = prepare(a.family, a.variant, project=_cli_project(a), spec=spec)
    if a.cmd == 'describe':
        print(describe(prep))
        return 0
    report = {'equivalence': prep['equivalence'],
              'connectivity': {k: v for k, v in prep['connectivity']['cells'].items() if not v['ok']} or 'all cells ok',
              'ok': prep['ok']}
    if a.cmd == 'preview':
        out = Path(a.out)
        lay = prep['layout']
        files = [render_cell(lay, lay['top'], out / 'top_schematic.png', scale=a.scale),
                 render_cell(lay, lay['top'], out / 'top_symbol.png', scale=a.scale * 2, view='symbol')]
        for sub in prep['packaged']['subcircuits']:
            if a.all or sub['name'].startswith('IND'):
                files.append(render_cell(lay, sub['name'], out / (sub['name'] + '_symbol.png'), scale=a.scale * 2, view='symbol'))
            if a.all:
                files.append(render_cell(lay, sub['name'], out / (sub['name'] + '_schematic.png'), scale=a.scale))
        report['files'] = [f['path'] for f in files]
    print(json.dumps(report, indent=1, ensure_ascii=False))
    return 0 if prep['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())


# ---------------------------------------------------------------- launch integration

def cli_register(sub):
    h = 'schematic packaging of a variant: describe the top level, check equivalence/connectivity, render previews'
    c = sub.add_parser('schematic', help=h, description=h)
    c.add_argument('action', choices=['describe', 'check', 'preview', 'cdl', 'packaged'],
                   help='cdl: LVS source of a generated design (`schematic cdl <generated_dir> --out F`); packaged: '
                        'the ds.packaged.v1 file of a generated design (`schematic packaged <generated_dir> --out F`)')
    c.add_argument('family', help='family, or the generated design directory for cdl / packaged')
    c.add_argument('variant', nargs='?')
    c.add_argument('--cell', default='VCO_DUT', help='cdl: top cell name (as given to the native export)')
    c.add_argument('--svrf', help='cdl: LVS BOX fragment file (default <out stem>.lvsbox.svrf)')
    c.add_argument('--decap-from', help='cdl: a vco.layout.decap.v1 file whose DECAP configuration (units, columns) the '
                                       'DECAP subcircuit follows')
    c.add_argument('--hierarchy', choices=('flat', 'split'),
                   help='cdl: flat, or split for the Active_TOP / Passive_TOP hierarchy (default: the design\'s own); '
                        'with split, a vco.interface.v1 --decap-from also supplies the magnet roles and shields')
    c.add_argument('--interface', help='packaged: vco.interface.v1 file whose magnet roles and shields shape the split view')
    c.add_argument('--spec', help='packaging spec file (default: the family pack, packs/schematic/<family>/schematic/<variant>.json)')
    c.add_argument('--naming', choices=('v1', 'v2'), help='describe/check/preview: override project naming version')
    c.add_argument('--project', help='describe/check/preview: project JSON (default: the variant default project)')
    c.add_argument('--bank-style', choices=['replicate', 'replicate_mcap', 'scaled'],
                   help='describe/check/preview: bank_style of the project (docs/SCHEMATIC.md "Bank styles")')
    c.add_argument('--capacitor', choices=['mom', 'mim'],
                   help='describe/check/preview: capacitor kind of every group (docs/SCHEMATIC.md "Capacitor kind")')
    c.add_argument('--out', help='preview output folder (required for preview)')
    c.add_argument('--all', action='store_true', help='preview every module cell too')


def cli_dispatch(args):
    if args.command != 'schematic':
        return None
    from .cliutil import EXIT_OK, EXIT_INVALID
    if args.action == 'cdl':
        if not args.out:
            raise ValueError('cdl needs --out F')
        from .lvs_cdl import write
        return write(args.family, args.out, cell=args.cell, svrf=args.svrf, decap=args.decap_from,
                     hierarchy=args.hierarchy), EXIT_OK
    if args.action == 'packaged':
        if not args.out:
            raise ValueError('packaged needs --out F')
        from . import packaged_file
        return packaged_file.write(args.family, args.out, cell=args.cell, interface=args.interface), EXIT_OK
    if not args.variant:
        raise ValueError('%s needs <family> <variant>' % args.action)
    if args.action == 'preview' and not args.out:
        raise ValueError('preview needs --out')
    spec = read_json(args.spec) if args.spec else None
    prep = prepare(args.family, args.variant, project=_cli_project(args), spec=spec)
    if args.action == 'describe':
        return describe(prep), EXIT_OK
    report = {'equivalence': prep['equivalence'],
              'connectivity': {k: v for k, v in prep['connectivity']['cells'].items() if not v['ok']} or 'all cells ok',
              'ok': prep['ok']}
    if args.action == 'preview':
        out = Path(args.out)
        lay = prep['layout']
        files = [render_cell(lay, lay['top'], out / 'top_schematic.png'),
                 render_cell(lay, lay['top'], out / 'top_symbol.png', scale=220, view='symbol')]
        for sub in prep['packaged']['subcircuits']:
            if args.all or sub['name'].startswith('IND'):
                files.append(render_cell(lay, sub['name'], out / (sub['name'] + '_symbol.png'), scale=220, view='symbol'))
            if args.all:
                files.append(render_cell(lay, sub['name'], out / (sub['name'] + '_schematic.png')))
        report['files'] = [f['path'] for f in files]
    return report, (EXIT_OK if prep['ok'] else EXIT_INVALID)
