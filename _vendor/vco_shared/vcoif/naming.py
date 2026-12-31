"""Split-hierarchy naming rules of vco.interface.v1 (NAMING.md section 12): connection-point pin names, feeds, per-bit
array ports, magnet roles and the Active_TOP / Passive_TOP partition of a packaged graph.

Extracted from public DS ``vco_studio/hierarchy.py`` (v1.3.7) and private DS ``vco_studio/layout/hier.py`` /
``ringfit.py`` (88fb46d), which are identical apart from where ``USE_ALIAS`` comes from. Golden vectors:
``golden/naming``.

``USE_ALIAS`` (instance / device name -> connection-point use) is data: ``data/use_alias.json`` holds the core entry
and the entries contributed by the structure packs known at this version; a tool that loads further packs merges
their ``net_vocab.USE_ALIAS`` with :func:`merge_use_alias` and passes the result as ``use_alias=``.
"""
import copy
import json
import os
import re

FLAT, SPLIT = 'flat', 'split'
HIERARCHIES = (FLAT, SPLIT)
GROUND_PORT = 'GND'          # magnetic port revision 2: a shielded magnet cell's ground terminal
GROUND_PINS = (GROUND_PORT, 'GND_PGS', 'GND_RING')   # a magnet's ground terminals (Flux ground_ports.GND.pins), 0.1.2
PGS_PIN = 'PGS_GND'
ACTIVE_INST, PASSIVE_INST = 'Active_TOP', 'Passive_TOP'
ACTIVE_SUFFIX, PASSIVE_SUFFIX = 'ACTIVE', 'PASSIVE'
SUPPLY = ('VDD', 'VSS')
PORT_USES = ('GM_N', 'GM', 'GM_P')
_BIT = (re.compile(r'^I?B(\d+)$'), re.compile(r'^U(\d+)_\d+$'), re.compile(r'^CT[BU](\d+)_'))

_DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')


def load_use_alias_data():
    """The ``data/use_alias.json`` document: {schema, core: {...}, packs: {pack id: {...}}}."""
    with open(os.path.join(_DATA, 'use_alias.json'), encoding='utf-8') as fh:
        return json.load(fh)


def merge_use_alias(*tables):
    """Merge alias tables in order: the first definition of a key wins (private DS ``packreg.vocab`` rule).
    Returns (merged dict, conflicts [(key, kept, ignored)])."""
    merged, conflicts = {}, []
    for table in tables:
        for key, value in (table or {}).items():
            if key in merged:
                if merged[key] != value:
                    conflicts.append((key, merged[key], value))
                continue
            merged[key] = value
    return merged, conflicts


def default_use_alias():
    """Core entries, then every pack of ``data/use_alias.json`` in pack-id order."""
    data = load_use_alias_data()
    merged, _ = merge_use_alias(data.get('core'), *[data['packs'][k] for k in sorted(data.get('packs') or {})])
    return merged


USE_ALIAS = default_use_alias()


class SplitError(ValueError):
    """The packaged graph cannot be partitioned into Active and Passive under the split naming contract."""


def mode_of(graph=None, override=None):
    """'flat' | 'split': an explicit override (CLI --hierarchy / options design.hierarchy) wins, else the design's
    ``hierarchy`` (graph.json; written only for split), else flat."""
    v = override or (graph or {}).get('hierarchy') or FLAT
    if v not in HIERARCHIES:
        raise ValueError('hierarchy must be one of %s, got %r' % (' | '.join(HIERARCHIES), v))
    return v


def shielded(params):
    """Magnetic port revision 2: does a magnet carry a PGS or a GND ring? An absent switch means on (Flux semantics).
    Decided from the magnet's parameters only (never its structure or PDK)."""
    params = params or {}
    return bool(params.get('pgs_enabled', True)) or bool(params.get('ring_enabled', True))


def bit_of(inst_name, master=''):
    for rx in _BIT:
        m = rx.match(inst_name) or rx.match(master or '')
        if m:
            return int(m.group(1))
    return None


def magnet_role(name, role=None):
    """An explicit role, else the original naming convention of pre-role receipts (``L_TAIL*`` -> 'tail')."""
    return role or ('tail' if name.startswith('L_TAIL') else None)


def interface_shielded(iface):
    """{magnet: shielded} from an interface's passive magnets (``design.parameters``), or None without magnets."""
    mags = ((iface or {}).get('passive') or {}).get('magnets') or []
    if not mags:
        return None
    return {m['name']: shielded((m.get('design') or {}).get('parameters')) for m in mags}


def is_magnetic(sub):
    """A packaged subcircuit that belongs to Passive_TOP (DS ``lvs_cdl.is_magnetic``)."""
    return sub.get('kind') in ('inductor', 'passive_top') or str(sub['name']).startswith('IND')


def _ground_port(sub):
    """The ground terminal of a magnet subcircuit (``flux_inductor.ground_port``), or None.

    0.1.2: without that record (a packaged graph / CDL that carries only the ports, e.g. the public DS packaged.json)
    a port named ``GND`` is the magnetic port revision 2 ground, never a supply feed (layout-gen T-0826 A3 (6))."""
    names = [p['name'] for p in sub.get('ports', [])]
    port = (sub.get('flux_inductor') or {}).get('ground_port')
    if port:
        return port if port in names else None
    return GROUND_PORT if GROUND_PORT in names else None


def bit_ports(name, ports, magnet_ports, magnet_roles):
    """Per-bit magnetic terminals of a bank. A single-ended bank on a tail stays a bus."""
    if not name.startswith('CT_'):
        return ()
    sides = tuple(side for side in ('P', 'N') if side in ports and side in magnet_ports)
    if len(sides) == 1 and all(magnet_roles.get(magnet) == 'tail' for magnet, _ in magnet_ports[sides[0]]):
        return ()
    return sides


def use_of(name, diff_array=False, bit=None, use_alias=None):
    """Connection-point use of a top-level instance / device (NAMING.md 12.4)."""
    if diff_array:
        reg = name[3:]
        return 'B%d' % bit if reg == 'MAIN' else '%s_B%d' % (reg, bit)
    if name.startswith('CT_'):                       # single-ended array on a tail lead: one point
        return name[3:]
    alias = USE_ALIAS if use_alias is None else use_alias
    base = re.sub(r'_\d+$', '', name)                # m-split copies MB_0, MB_1 -> MB
    return alias.get(name) or alias.get(base) or name


def pin_name(net, use):
    return '%s__%s' % (net, use)


def feed_name(feeds, magnet, terminal, net):
    matches = sum((port, node) == (terminal, net) for _, port, node, *_ in feeds)
    return pin_name(net, terminal if matches == 1 else '%s_%s' % (magnet, terminal))


def port_point(net, uses):
    """Use whose connection point carries the outer port of ``net`` (G40), or None (then the coil end __OUT)."""
    for u in PORT_USES:
        if u in uses:
            return pin_name(net, u)
    return None


def partition_magnet_terminals(magnets, active_nets, ports, ground_pins=None):
    """Partition winding terminals by their use in the circuit graph (DS ``_magnet_roles``).

    0.1.2: a magnet's ground terminals (``ground_pins``, default :data:`GROUND_PINS`: revision-2 ``GND`` and Flux's
    ``GND_PGS`` / ``GND_RING``, tied to VSS in a flat graph) are no winding terminals -- neither legs nor supply feeds
    -- and are dropped first (layout-gen T-0826 A3 (6)). ``ground_pins=()`` keeps every terminal (0.1.1 behaviour).

    0.3.7: ``joined``: terminals of a net that only two or more magnets share (Guo's HEAD between the transformer and the
    head coil). The connection is metal of Passive_TOP, so the net has no pin there; before, each terminal was a feed.
    0.3.8: also the terminals of one magnet, such as the two centre taps MID of a transformer (Murphy CMOS, Lim)."""
    drop = set(GROUND_PINS if ground_pins is None else ground_pins)
    if drop:
        magnets = [dict(m, nodes={t: n for t, n in m['nodes'].items() if t not in drop}) for m in magnets]
    counts = {}
    for magnet in magnets:
        for net in magnet['nodes'].values():
            counts[net] = counts.get(net, 0) + 1
    legs, feeds, floating, joined = {}, [], [], []
    for magnet in magnets:
        for port, net in magnet['nodes'].items():
            terminal = magnet['name'], port
            if counts[net] > 1 and net not in SUPPLY and net not in active_nets and net not in ports:
                joined.append(terminal + (net,))
            elif net in SUPPLY or (counts[net] > 1 and net not in active_nets):
                feeds.append(terminal + (net,))
            elif net in active_nets or net in ports:
                legs.setdefault(net, []).append(terminal)
            else:
                floating.append(terminal + (net,))
    return {'legs': legs, 'feeds': feeds, 'outputs': sorted(n for n in legs if n in ports), 'floating': floating,
            'joined': joined, 'active_ports': sorted(ports & active_nets)}


def split_packaged(pk, top_cell, magnet_roles=None, shielded_magnets=None, use_alias=None):
    """The packaged graph (DS ``schematic.prepare()['packaged']``, naming v2) rewritten to the split hierarchy:
    returns (packaged copy, {'active', 'passive', 'contacts', 'outputs', 'feeds', 'port_points'}), and ``joined`` when
    magnet terminals are connected to each other inside Passive_TOP only.

    Magnetic port revision 2: Passive_TOP has ``PGS_GND`` only when a magnet is shielded: ``shielded_magnets``
    {magnet: bool} (:func:`interface_shielded`); a magnet whose subcircuit has a GND terminal is shielded; without
    either the logical split assumes PGS on. ``top_cell`` is accepted for signature compatibility and not used."""
    pk = copy.deepcopy(pk)
    subs = {g['name']: g for g in pk.get('subcircuits', [])}
    insts = pk['instances']
    mags = [i for i in insts if i['role'] == 'subckt' and is_magnetic(subs[i['master']])]
    rest = [i for i in insts if i not in mags]
    active_nets = {n for i in rest for n in i['nodes'].values()}
    top_ports = [p['name'] for p in pk['ports']]
    no_ground = [dict(m, nodes={t: n for t, n in m['nodes'].items() if t != _ground_port(subs[m['master']])})
                 for m in mags]
    roles = partition_magnet_terminals(no_ground, active_nets, set(top_ports))
    magnet_roles = {m['name']: magnet_role(m['name'], (magnet_roles or {}).get(m['name'])) for m in mags}
    legs, feeds, outputs = roles['legs'], roles['feeds'], roles['outputs']
    original_ports = {name: [port['name'] for port in sub['ports']] for name, sub in subs.items()}
    contact = {}            # pin -> (net, device)
    for i in rest:
        sub = subs.get(i.get('master')) if i['role'] == 'subckt' else None
        ports = original_ports.get(i.get('master'), ())
        sides = bit_ports(i['name'], ports, {p: legs[n] for p, n in i['nodes'].items() if n in legs}, magnet_roles)
        if sides:
            bits = sorted({bit_of(u['name'], u.get('master', '')) for u in sub['instances'] if u['role'] == 'subckt'}
                          - {None}, reverse=True)
            if not bits:
                raise SplitError('%s: no per-bit cells to split its P / N' % i['name'])
            per = []
            for b in bits:
                per.extend('B%d_%s' % (b, side) for side in sides)
            if not sub.get('_split'):
                sub['ports'] = [{'name': n} for n in per] + [p for p in sub['ports'] if p['name'] not in sides]
                for u in sub['instances']:
                    b = bit_of(u['name'], u.get('master', ''))
                    if b is not None:
                        for s in sides:
                            for t, n in list(u['nodes'].items()):
                                if n == s:
                                    u['nodes'][t] = 'B%d_%s' % (b, s)
                sub['_split'] = True
            nodes = {k: v for k, v in i['nodes'].items() if k not in sides}
            for b in bits:
                for s in sides:
                    net = i['nodes'][s]
                    pn = pin_name(net, use_of(i['name'], True, b, use_alias))
                    nodes['B%d_%s' % (b, s)] = pn
                    contact[pn] = (net, '%s.B%d_%s' % (i['name'], b, s))
            i['nodes'] = nodes
            continue
        for t, net in list(i['nodes'].items()):
            if net in legs:
                pn = pin_name(net, use_of(i['name'], use_alias=use_alias))
                if pn in contact and contact[pn][1].split('.')[0] != i['name']:
                    raise SplitError('connection point %s claimed by %s and %s' % (pn, contact[pn][1], i['name']))
                contact.setdefault(pn, (net, '%s.%s' % (i['name'], t)))
                i['nodes'][t] = pn
    for g in subs.values():
        g.pop('_split', None)
    used = []
    for i in rest:
        for n in i['nodes'].values():
            if n in top_ports and n not in used:
                used.append(n)
    a_ports = sorted(contact, key=lambda n: (contact[n][0], n)) + [n for n in top_ports if n in used]
    grounds = {m['name']: _ground_port(subs[m['master']]) for m in mags}
    sh = dict(shielded_magnets) if shielded_magnets is not None else {m['name']: True for m in mags}
    has_pgs = any(sh.get(m['name'], True) or grounds[m['name']] for m in mags)
    p_ports = [pin_name(n, 'OUT') for n in outputs] + sorted(contact, key=lambda n: (contact[n][0], n)) + \
        [feed_name(feeds, mag, port, net) for mag, port, net in feeds] + ([PGS_PIN] if has_pgs else [])
    active = {'name': ACTIVE_SUFFIX, 'ports': [{'name': n} for n in a_ports], 'instances': rest}
    pmags = copy.deepcopy(mags)
    for m in pmags:
        if grounds[m['name']]:
            m['nodes'][grounds[m['name']]] = PGS_PIN       # revision 2: a shielded magnet's GND on Passive_TOP PGS_GND
    passive = {'name': PASSIVE_SUFFIX, 'kind': 'inductor', 'ports': [{'name': n} for n in p_ports], 'instances': pmags}
    port_pin = {}
    for n in outputs:
        pick = port_point(n, {pn.split('__', 1)[1] for pn, (net, _) in contact.items() if net == n})
        if pick:
            port_pin[pick] = n
    pnodes = {pin_name(n, 'OUT'): (pin_name(n, 'OUT') if any(v == n for v in port_pin.values()) else n)
              for n in outputs}
    pnodes.update({pn: port_pin.get(pn, pn) for pn in contact})
    pnodes.update({feed_name(feeds, mag, port, net): net for mag, port, net in feeds})
    if has_pgs:
        pnodes[PGS_PIN] = 'VSS'
    pk['subcircuits'] = list(pk.get('subcircuits', [])) + [active, passive]
    pk['instances'] = [{'name': ACTIVE_INST, 'role': 'subckt', 'master': ACTIVE_SUFFIX,
                        'nodes': {n: port_pin.get(n, n) for n in a_ports}},
                       {'name': PASSIVE_INST, 'role': 'subckt', 'master': PASSIVE_SUFFIX, 'nodes': pnodes}]
    return pk, {'active': a_ports, 'passive': p_ports, 'contacts': {k: list(v) for k, v in contact.items()},
                'outputs': outputs, 'feeds': [list(f) for f in feeds], 'port_points': port_pin,
                **({'joined': [list(j) for j in roles['joined']]} if roles['joined'] else {})}


def magnet_roles(passive):
    """(main magnet record or None, {tail magnet names}) of an interface ``passive`` section."""
    magnets = passive.get('magnets') or []
    roles = {m['name']: magnet_role(m['name'], m.get('role')) for m in magnets}
    tails = {name for name, role in roles.items() if role == 'tail'}
    priority = {'main': 0, 'tank': 0, 'head': 2}
    candidates = [m for m in magnets if m['name'] not in tails]
    main = min(candidates, key=lambda m: priority.get(roles[m['name']], 1)) if candidates else None
    return main, tails
