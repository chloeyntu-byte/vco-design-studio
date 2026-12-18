"""Naming v2 on the layout side (docs/LAYOUT.md "Naming v2", NAMING.md section 10).

The builders and templates are written against the v1 names. A naming v2 design is a pure rename of its v1 view
(NAMING.md 9.1), so the layout draws the v1 view (``design.physical(view='v1')``) and the drawn tree is renamed to v2
afterwards: cell port / pin names, nets of ports and NetShort shapes, instance names (modules and devices). The map
is derived structurally from the two packagings of the same graph (devices and sub-instances zipped in order, nets
read off their terminals, ports = nets of their name), so it needs no hand-written table and refuses (``NameMapError``) when the two views
differ in anything but names. Cell names are the same in v1 and v2 (suffixes unchanged up to v2.0).
"""
import re

from .geom import Cell, Port


class NameMapError(ValueError):
    pass


def _bind(m, old, new, what):
    if m.get(old, new) != new:
        raise NameMapError('%s %s maps to both %s and %s' % (what, old, m[old], new))
    m[old] = new


def build_map(p1, p2):
    """{cell: {'nets', 'ports', 'insts'}} v1 -> v2 for every cell of the physical design (``design.physical``).

    Fixpoint over three facts: devices zipped in order give nets; a cell port is the net of its name inside the
    cell; an instance terminal ties the parent net to the child port (black boxes get their port map this way:
    murphy/cmos IND_XFMR OUTN -> P1 because v1 OUTN and v2 P1 sit on the same parent net)."""
    if set(p1['cells']) != set(p2['cells']):
        raise NameMapError('cell sets differ: %s' % sorted(set(p1['cells']) ^ set(p2['cells'])))
    C1, C2 = p1['cells'], p2['cells']
    nets = {c: {} for c in C1}
    ports = {c: {} for c in C1}
    insts = {c: {} for c in C1}
    for name, c1 in C1.items():
        c2 = C2[name]
        if len(c1['devices']) != len(c2['devices']) or len(c1['subs']) != len(c2['subs']) or \
                len(c1['ports']) != len(c2['ports']):
            raise NameMapError('%s: port/device/instance counts differ' % name)
        for d1, d2 in zip(c1['devices'], c2['devices']):
            if d1['kind'] != d2['kind'] or set(d1['nodes']) != set(d2['nodes']) or d1.get('m') != d2.get('m'):
                raise NameMapError('%s: device %s / %s differ' % (name, d1['name'], d2['name']))
            _bind(insts[name], d1['name'], d2['name'], name + ' device')
            for t in d1['nodes']:
                _bind(nets[name], d1['nodes'][t], d2['nodes'][t], name + ' net')
        for s1, s2 in zip(c1['subs'], c2['subs']):
            if s1['cell'] != s2['cell']:
                raise NameMapError('%s: instance %s / %s of %s / %s' % (name, s1['name'], s2['name'], s1['cell'], s2['cell']))
            _bind(insts[name], s1['name'], s2['name'], name + ' instance')

    def step(fallback=False):
        changed = False
        for name, c1 in C1.items():
            for a in c1['ports']:
                if a in nets[name] and a not in ports[name]:
                    ports[name][a] = nets[name][a]
                    changed = True
                elif a in ports[name] and a not in nets[name]:
                    nets[name][a] = ports[name][a]
                    changed = True
            for s1, s2 in zip(c1['subs'], C2[name]['subs']):
                k = s1['cell']
                for a in C1[k]['ports']:
                    n1 = s1['nodes'][a]
                    if a in ports[k]:
                        if n1 not in nets[name]:
                            _bind(nets[name], n1, s2['nodes'][ports[k][a]], name + ' net')
                            changed = True
                    elif n1 in nets[name]:
                        cand = [b for b in C2[k]['ports'] if s2['nodes'][b] == nets[name][n1]]
                        if len(cand) > 1:
                            cand = [b for b in cand if b == a] or cand
                        if len(cand) == 1:
                            ports[k][a] = cand[0]
                            changed = True
            if fallback and not changed:     # nets / ports seen by name only (same in v1 and v2)
                for a in c1['ports']:
                    if a not in ports[name] and a in C2[name]['ports'] and a not in ports[name].values():
                        ports[name][a] = a
                        return True
        return changed

    while step() or step(fallback=True):
        pass
    out = {}
    for name, c1 in C1.items():
        miss = [a for a in c1['ports'] if a not in ports[name]]
        if miss:
            raise NameMapError('%s: ports %s not mapped' % (name, miss))
        if sorted(ports[name].values()) != sorted(C2[name]['ports']):
            raise NameMapError('%s: ports %s do not map onto %s' % (name, c1['ports'], C2[name]['ports']))
        if len(set(nets[name].values())) != len(nets[name]):
            raise NameMapError('%s: two v1 nets map to one v2 net' % name)
        out[name] = {'nets': nets[name], 'ports': ports[name], 'insts': insts[name]}
    return out


_SPLIT = re.compile(r'^(.*?)(_\d+|_R|[AB])$')


def _inst(name, table):
    """Instance name through the map; drawn copies of a device (m split ``MB_2``, ``X_R``, antiparallel ``C0A``)
    follow their base name."""
    if name in table:
        return table[name]
    m = _SPLIT.match(name)
    if m and m.group(1) in table:
        return table[m.group(1)] + m.group(2)
    return name


def rename_tree(top, nmap, top_name=None):
    """Rename a built layout tree in place (v1 -> v2). Cells that are not in the design (layout-only: SHIELD,
    XSIDE_*, device groups) use the map of the design cell they are placed in (Calibre flattens them into it).
    Returns {'cells': n, 'renamed': {cell: {kind: {old: new}}}} for the receipt."""
    done, used = set(), {}
    top_name = top_name or top.name

    def walk(cell, host):
        if id(cell) in done:
            return
        done.add(id(cell))
        own = nmap.get(cell.name)
        m = own or nmap.get(host) or {'nets': {}, 'ports': {}, 'insts': {}}
        nets, ports, insts = m['nets'], m['ports'] if own else m['nets'], m['insts']
        rec = used.setdefault(cell.name, {})

        def net(n):
            v = nets.get(n, n) if n is not None else n
            if v != n:
                rec.setdefault('nets', {})[n] = v
            return v

        def port(n):
            v = ports.get(n, nets.get(n, n))
            if v != n:
                rec.setdefault('ports', {})[n] = v
            return v

        cell.pins = [(port(n), l, b, lab) for n, l, b, lab in cell.pins]
        cell.ports = {port(k): Port(port(p.name), p.layer, p.rect, net(p.net), p.role, p.dir, p.width_hint)
                      for k, p in cell.ports.items()}
        for attr in ('netshapes', 'netpolys', 'access'):
            d = getattr(cell, attr)
            for layer in d:
                d[layer] = [(s, net(n)) for s, n in d[layer]]
        for i in cell.insts:
            new = _inst(i.name, insts)
            if new != i.name:
                rec.setdefault('insts', {})[i.name] = new
            i.name = new
            if isinstance(i.master, Cell):
                child = nmap.get(i.master.name)
                chost = cell.name if own else host
                cports = child['ports'] if child else (nmap.get(chost) or {}).get('nets', {})
                i.nets = {cports.get(k, k): net(v) for k, v in i.nets.items()}
                walk(i.master, chost)
        if not rec:
            used.pop(cell.name, None)

    walk(top, top_name)
    return {'cells': len(done), 'renamed': used}


def apply(ctx, top, phys_v2):
    """Rename the tree built from the v1 view and point the context at the v2 design."""
    dec = ctx.report.get('decap') or {}
    if dec.get('cell') in phys_v2['cells'] and dec.get('cell') in ctx.phys['cells']:
        # DECAP units decided by the layout (engine/frame.decap): the v2 view gets the same units, v2 node names
        c2 = phys_v2['cells'][dec['cell']]
        nodes = dict(c2['devices'][0]['nodes']) if c2['devices'] else None
        c2['devices'] = [dict(d, nodes=dict(nodes or d['nodes'])) for d in ctx.phys['cells'][dec['cell']]['devices']]
    nmap = build_map(ctx.phys, phys_v2)
    res = rename_tree(top, nmap)
    ctx.phys_v1 = ctx.phys
    ctx.phys = phys_v2
    ctx.report['naming'] = {'naming': 'v2', 'view': 'v1', 'cells': res['cells'],
                            'renamed': {c: {k: len(v) for k, v in d.items()} for c, d in res['renamed'].items()}}
    return res


def m_split_map(top, phys):
    """``{layout path: source path}`` of the m-split device copies (audit I-11): a schematic device with m > 1 is drawn
    as ``<inst>_0 .. <inst>_<k>`` (MBP_0..3, MSW_0..k, CP_0..k); LVS reduces them back to ``<inst>``. Paths are
    instance paths from the top cell (``CT_MAIN/IB3/MSW_1`` -> ``CT_MAIN/IB3/MSW``). Only pcell instances whose base
    name is a device of the drawn cell with m > 1 are listed (a device really named ``X_1`` is never remapped)."""
    from .geom import PCell
    out = {}
    cells = (phys or {}).get('cells') or {}
    seen = set()

    def walk(cell, path):
        devs = {d['name'].upper(): d for d in (cells.get(cell.name) or {}).get('devices') or []}
        for i in cell.insts:
            if isinstance(i.master, PCell):
                mo = re.match(r'^(.+)_(\d+)$', i.name)
                if mo and i.name.upper() not in devs:
                    d = devs.get(mo.group(1).upper())
                    if d is not None and (d.get('m') or 1) > 1:
                        out[path + i.name] = path + d['name']
            elif isinstance(i.master, Cell) and (id(i.master), path) not in seen:
                seen.add((id(i.master), path))
                walk(i.master, path + i.name + '/')
    walk(top, '')
    return out


def m_split_receipt(top, phys):
    """Receipt section ``instance_map`` (schema vco.layout.instance_map.v1): ``m_split`` {layout path: source path}
    and ``by_source`` {source path: [layout paths]}."""
    m = m_split_map(top, phys)
    by = {}
    for k, v in sorted(m.items()):
        by.setdefault(v, []).append(k)
    return {'schema': 'vco.layout.instance_map.v1', 'm_split': dict(sorted(m.items())), 'by_source': by,
            'note': 'layout instance paths of m-split copies -> LVS source instance (LVS reduces the copies back)'}
