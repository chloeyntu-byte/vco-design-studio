"""Hierarchy selection and shared magnetic ground rules."""
import copy
import hashlib
import json
import re

FLAT, SPLIT = 'flat', 'split'
HIERARCHIES = (FLAT, SPLIT)
GROUND_PORT = 'GND'          # magnetic port revision 2: a shielded magnet cell's ground terminal
PGS_PIN = 'PGS_GND'
ACTIVE_INST, PASSIVE_INST = 'Active_TOP', 'Passive_TOP'
ACTIVE_SUFFIX, PASSIVE_SUFFIX = 'ACTIVE', 'PASSIVE'
SUPPLY = ('VDD', 'VSS')
PORT_USES = ('GM_N', 'GM', 'GM_P')
USE_ALIAS = {'MB': 'ISRC', 'BIAS': 'ISRC'}
_BIT = (re.compile(r'^I?B(\d+)$'), re.compile(r'^U(\d+)_\d+$'), re.compile(r'^CT[BU](\d+)_'))


def mode_of(graph=None, override=None):
    """'flat' | 'split': an explicit override (CLI --hierarchy / options design.hierarchy) wins, else the design's
    ``hierarchy`` (graph.json; written only for split), else flat."""
    v = override or (graph or {}).get('hierarchy') or FLAT
    if v not in HIERARCHIES:
        raise ValueError('hierarchy must be one of %s, got %r' % (' | '.join(HIERARCHIES), v))
    return v


def shielded(params):
    """Magnetic port revision 2 (docs/PASSIVE.md "GND pin"): does a magnet carry a PGS or a GND ring? An absent switch
    means on. Decided from the magnet's parameters only (never its structure or PDK)."""
    params = params or {}
    return bool(params.get('pgs_enabled', True)) or bool(params.get('ring_enabled', True))


def canonical(obj):
    """Canonical JSON of a record section: ``revision`` / ``hash`` dropped at the top level, sorted keys, compact."""
    if isinstance(obj, dict):
        obj = {k: v for k, v in obj.items() if k not in ('revision', 'hash')}
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), default=str)


def section_hash(obj):
    return hashlib.sha256(canonical(obj).encode()).hexdigest()


class SplitError(ValueError):
    """The packaged graph cannot be partitioned into Active and Passive under the split naming contract."""

def bit_of(inst_name, master=''):
    for rx in _BIT:
        m = rx.match(inst_name) or rx.match(master or '')
        if m:
            return int(m.group(1))
    return None

def magnet_role(name, role=None):
    """Read explicit roles, with the original naming convention for pre-role receipts."""
    return role or ('tail' if name.startswith('L_TAIL') else None)

def interface_shielded(iface):
    """{magnet: shielded} from an interface's passive magnets (``design.parameters``), or None without magnets."""
    mags = ((iface or {}).get('passive') or {}).get('magnets') or []
    if not mags:
        return None
    return {m['name']: shielded((m.get('design') or {}).get('parameters')) for m in mags}

def _ground_port(sub):
    """The ground terminal of a magnet subcircuit (DS magnetic port revision 2: flux_inductor.ground_port), or None."""
    port = (sub.get('flux_inductor') or {}).get('ground_port')
    return port if port and port in [p['name'] for p in sub.get('ports', [])] else None

def bit_ports(name, ports, magnet_ports, magnet_roles):
    """Per-bit magnetic terminals of a bank. A single-ended bank on a tail stays a bus."""
    if not name.startswith('CT_'):
        return ()
    sides = tuple(side for side in ('P', 'N') if side in ports and side in magnet_ports)
    if len(sides) == 1 and all(magnet_roles.get(magnet) == 'tail' for magnet, _ in magnet_ports[sides[0]]):
        return ()
    return sides

def use_of(name, diff_array=False, bit=None):
    """Connection-point use of a top-level instance / device (NAMING.md 12.4)."""
    if diff_array:
        reg = name[3:]
        return 'B%d' % bit if reg == 'MAIN' else '%s_B%d' % (reg, bit)
    if name.startswith('CT_'):                       # single-ended array on a tail lead: one point
        return name[3:]
    base = re.sub(r'_\d+$', '', name)                # m-split copies MB_0, MB_1 -> MB
    return USE_ALIAS.get(name) or USE_ALIAS.get(base) or name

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

def _magnet_roles(magnets, active_nets, ports):
    """Partition winding terminals by their use in the circuit graph."""
    counts = {}
    for magnet in magnets:
        for net in magnet['nodes'].values():
            counts[net] = counts.get(net, 0) + 1
    legs, feeds, floating = {}, [], []
    for magnet in magnets:
        for port, net in magnet['nodes'].items():
            terminal = magnet['name'], port
            if net in SUPPLY or (counts[net] > 1 and net not in active_nets):
                feeds.append((*terminal, net))
            elif net in active_nets or net in ports:
                legs.setdefault(net, []).append(terminal)
            else:
                floating.append((*terminal, net))
    return {'legs': legs, 'feeds': feeds, 'outputs': sorted(n for n in legs if n in ports), 'floating': floating,
            'active_ports': sorted(ports & active_nets)}

def split_packaged(pk, top_cell, magnet_roles=None, shielded_magnets=None):
    """The packaged graph (schematic.prepare()['packaged'], naming v2) rewritten to the split hierarchy with the split interface naming rules: returns (packaged copy, {'active': [ports], 'passive': [ports]}).

    Magnetic port revision 2: Passive_TOP has ``PGS_GND`` only when a magnet is shielded (PGS or ground ring):
    ``shielded_magnets`` {magnet: bool} (:func:`interface_shielded`, from the magnets' parameters), a magnet whose
    subcircuit has a GND terminal (DS revision 2; wired to PGS_GND inside Passive_TOP) is shielded; without either the
    logical split assumes PGS on."""
    from .lvs_cdl import is_magnetic
    pk = copy.deepcopy(pk)
    subs = {g['name']: g for g in pk.get('subcircuits', [])}
    insts = pk['instances']
    mags = [i for i in insts if i['role'] == 'subckt' and is_magnetic(subs[i['master']])]
    rest = [i for i in insts if i not in mags]
    active_nets = {n for i in rest for n in i['nodes'].values()}
    top_ports = [p['name'] for p in pk['ports']]
    # revision 2: a magnet's GND terminal (flat: on VSS) is neither a leg nor a supply feed; it goes to PGS_GND below
    no_ground = [dict(m, nodes={t: n for t, n in m['nodes'].items() if t != _ground_port(subs[m['master']])})
                 for m in mags]
    roles = _magnet_roles(no_ground, active_nets, set(top_ports))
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
                    pn = pin_name(net, use_of(i['name'], True, b))
                    nodes['B%d_%s' % (b, s)] = pn
                    contact[pn] = (net, '%s.B%d_%s' % (i['name'], b, s))
            i['nodes'] = nodes
            continue
        for t, net in list(i['nodes'].items()):
            if net in legs:
                pn = pin_name(net, use_of(i['name']))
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
    pnodes = {pin_name(n, 'OUT'): (pin_name(n, 'OUT') if any(v == n for v in port_pin.values()) else n) for n in outputs}
    pnodes.update({pn: port_pin.get(pn, pn) for pn in contact})
    pnodes.update({feed_name(feeds, mag, port, net): net for mag, port, net in feeds})
    if has_pgs:
        pnodes[PGS_PIN] = 'VSS'
    pk['subcircuits'] = list(pk.get('subcircuits', [])) + [active, passive]
    pk['instances'] = [{'name': ACTIVE_INST, 'role': 'subckt', 'master': ACTIVE_SUFFIX,
                        'nodes': {n: port_pin.get(n, n) for n in a_ports}},
                       {'name': PASSIVE_INST, 'role': 'subckt', 'master': PASSIVE_SUFFIX, 'nodes': pnodes}]
    return pk, {'active': a_ports, 'passive': p_ports, 'contacts': {k: list(v) for k, v in contact.items()},
                'outputs': outputs, 'feeds': [list(f) for f in feeds], 'port_points': port_pin}


def magnet_roles(passive):
    magnets = passive.get('magnets') or []
    roles = {m['name']: magnet_role(m['name'], m.get('role')) for m in magnets}
    tails = {name for name, role in roles.items() if role == 'tail'}
    priority = {'main': 0, 'tank': 0, 'head': 2}
    main = min((m for m in magnets if m['name'] not in tails),
               key=lambda m: priority.get(roles[m['name']], 1), default=None)
    return main, tails
