"""The schematic side of the Active_TOP / Passive_TOP interface."""
import copy
import re
from pathlib import Path

from .common import ROOT, read_json, sha256
from .identities import graph_hashes
from . import hierarchy as hier, interface_v1, passive_class
from .passive_select import _pilot_sources, pilot_magnets


def supports_split(graph):
    # a structure pack can declare that its family has no supported schematic split (flags.split false: Guo's fixed
    # head circuit)
    from . import packs
    return (graph.get('naming') == 'v2' and packs.setting(graph.get('family'), 'flags', 'split', True) is not False
            and any(inst['role'] == 'ind' for inst in graph['instances']))


def validate_interface(interface, graph, cell, *, binding=None, accept=()):
    """Self-consistency of an external interface against this design (refused when it does not match). Returns
    the EM record of ``em_check`` (cross-tool: warnings only). ``accept``: further graph hashes that identify the
    same layout (the design as generated, when a CDF preflight changed no layout parameter)."""
    interface_v1.validate_schematic_fields(interface)
    top = interface['top']
    if top['structure'] != '%s/%s' % (graph['family'], graph['variant']) or top['cell'] != cell:
        raise ValueError('Interface belongs to a different structure or top cell')
    for key, suffix, instance in (('active', 'ACTIVE', 'Active_TOP'), ('passive', 'PASSIVE', 'Passive_TOP')):
        # Flux may save the Passive layout under another cell name (a new version beside the first one): only the layout
        # cell is meant, the schematic keeps its own
        if interface[key]['instance'] != instance or key == 'active' and interface[key]['cell'] != cell + '_' + suffix:
            raise ValueError('Interface %s cell or instance does not follow the hierarchy contract' % key)
    em = validate_active_identity(interface)
    if interface['passive']['cell'] != cell + '_PASSIVE':
        em['warnings'].append('The Passive layout of the EM model is cell %s; the schematic cell stays %s_PASSIVE'
                              % (interface['passive']['cell'], cell))
    identity = interface.get('versions', {}).get('graph_hash')
    if identity not in graph_hashes(graph, binding) and identity not in set(accept or ()):
        raise ValueError('Interface graph_hash differs from the generated design')
    return em


def em_check(interface):
    """EM freshness of an interface as a cross-tool warning (principle 3; contract §18): Flux is the only judge of
    whether its EM result is current, so the schematic side records what it can see and never refuses. Returns
    {'em_status': missing|current|stale|unknown, 'em_stale': [reasons], 'warnings': [text]}; ``unknown`` when Flux
    is not available to evaluate the EM dependency."""
    stale = interface_v1.em_stale_sections(interface)
    status = interface_v1.status_of(stale)
    warnings = []
    if status == 'unknown':
        warnings.append('EM freshness not checked: Flux is unavailable to evaluate the EM dependency '
                        '(em_status unknown); a caller policy decides whether that blocks')
    elif status == 'stale':
        warnings.append('Passive EM data is stale for: %s (em_status stale); a caller policy decides whether that '
                        'blocks' % ', '.join(stale))
    return {'em_status': status, 'em_stale': list(stale or []), 'warnings': warnings}


def validate_active_identity(interface, flux_interface=None):
    """The Active section must match its own hash (refused otherwise). Returns ``em_check(interface)``: the EM
    freshness is a warning, not a refusal. With ``flux_interface`` (the user's explicit cross-check) the Active
    section must match the one Flux solved: a different EM dependency is refused; Flux being unavailable to evaluate
    it is a warning."""
    active = interface['active']
    if active.get('hash') and active['hash'] != interface_v1.section_hash(active):
        raise ValueError('Interface active section hash differs from its contents')
    em = em_check(interface)
    if flux_interface is not None:
        if flux_interface.get('schema') != interface_v1.SCHEMA:
            raise ValueError('Expected vco.interface.v1 for the Flux interface')
        for key in ('cell', 'structure'):
            if flux_interface['top'][key] != interface['top'][key]:
                raise ValueError('Flux interface belongs to a different top cell or structure')
        flux_active = flux_interface['active']
        if flux_active.get('hash') and flux_active['hash'] != interface_v1.section_hash(flux_active):
            raise ValueError('Flux interface active section hash differs from its contents')
        if active.get('hash') and active['hash'] == flux_active.get('hash'):
            return em
        solved = flux_interface['passive'].get('em') or {}
        if not solved.get('em_dep_hash'):
            raise ValueError('Interface Active hash differs from the supplied Flux interface')
        # Compare only the substituted Active section against the supplied solve.
        stale = interface_v1.em_stale_sections(dict(flux_interface, active=active)) or []
        if 'em_dep' in stale or 'active' in stale:
            raise ValueError('Interface EM dependency differs from the Flux EM interface')
        if 'flux_unavailable' in stale:
            em = dict(em, warnings=em['warnings'] + [
                'Active section not cross-checked against --flux-interface: Flux is unavailable to evaluate the '
                'EM dependency'])
    return em


def magnetic_requests(interface, packaged):
    """Resolve each magnetic cell's geometry and port map from the interface."""
    # Existing pilot recipes also apply to receipts with no frozen Flux assembly.
    recipes, selection_id = _pilot_sources().get(interface['top']['structure'], ({}, None))
    active = interface['active']
    gaps = {row['magnet']: row['min_gap_um'] for row in active['leg_gaps']}
    instances = {i['name']: i for i in packaged['instances']}
    requests, cases = {}, {}
    used_recipe = False
    registry = passive_class.default_registry()
    for row in interface['passive']['magnets']:
        magnet = row['name']
        recipe = recipes.get(magnet) if interface['passive'].get('source') == 'legacy' else None
        if recipe and (row.get('alternatives') or (row.get('structure') and recipe.get('model') != row['structure'])):
            recipe = None       # contract §27: a switched magnet is drawn as the interface records it, not the pilot recipe
        used_recipe |= bool(recipe)
        design = recipe or row['design']
        params = dict(design['parameters'])
        if recipe and not hier.shielded((row.get('design') or {}).get('parameters')):
            # magnetic port revision 2: the interface draws this magnet without PGS and ring; the provisional pilot
            # recipe keeps its geometry but not its shield (the GND pin follows what the layout drew)
            for key in ('pgs_enabled', 'ring_enabled', 'pgs_connect_ring'):
                params[key] = False
        legs = [leg for leg in active['legs'] if leg['magnet'] == magnet]
        if recipe and magnet in gaps:
            params['terminal_gap'] = max(params['terminal_gap'], gaps[magnet])
        if recipe and legs and not any(leg.get('path_um') for leg in legs):
            params['leg_length'] = max(params['leg_length'], *(leg['min_length_um'] for leg in legs))
        ports = dict(row.get('port_map', {}))
        terminals = instances[magnet]['nodes']
        if not ports:
            ports = {term: term for term in terminals}
            if 'P' in ports and 'N' in ports:
                ports = {'L1': 'P', 'L2': 'N', **({'CTAP': 'CT'} if 'CT' in ports else {})}
        for point in active['connection_points']:
            if point['magnet'] == magnet:
                ports[point['leg']] = point['side']
        structure = row.get('structure') or design['model']
        cls = passive_class.structure_class(registry, structure) or row.get('class')
        shape = passive_class.symbol_shape(registry, structure)
        stock_model = passive_class.stock_structure(interface['top']['structure'], row)
        restyle = bool(stock_model and structure != stock_model)
        # Flux (b17ef37) writes origin_structure on the first switch (the template's structure, never
        # overwritten, outside em_dep): it decides first. Without it, Flux records each structure when
        # leaving it, in switch order; the first entry is the original model, including after switching back.
        alternatives = row.get('alternatives') or {}
        origin = row.get('origin_structure')
        if origin:
            switched = structure != origin
        else:
            switched = (structure != next(iter(alternatives), structure)
                        if row.get('structure') or alternatives else restyle)
        request = {
            'model': design['model'], 'params': params, 'layers': design['layers'], 'ports': ports,
            'class': cls, 'symbol_shape': shape, 'switched': switched,
            'fit': dict(zip(('structure', 'proxy'), passive_class.fit_structure(registry, design['model'], cls))),
            'legs': {leg['leg']: {'length_um': leg['min_length_um'],
                                 **({'path_um': leg['path_um']} if leg.get('path_um') else {})} for leg in legs},
        }
        # The schematic pack's stock glyph comes from the electrical variant.
        # Keep its restyling independent of the physical template's switch state.
        if switched != restyle:
            request['restyle_symbol'] = restyle
        requests[instances[magnet]['master']] = request
        cases[magnet] = recipe['case'] if recipe else row['geometry_hash']
    return requests, {'id': selection_id if used_recipe else 'layout-interface',
                      'sha256': interface_v1.section_hash(requests), 'cases': cases}


def post_status(interface, directory=None, snp=None, av_extracted=False, em=None):
    """Preflight of the artifacts consumed by config_post. A stale or unknown EM result is a warning (``em``:
    the ``em_check`` record, computed here when not given); the result carries em_status and warnings."""
    versions = interface.get('versions', {})
    active, passive = (versions.get(k) for k in ('active_extraction', 'passive_nport'))
    def identity(record):
        return tuple(record.get(k) for k in ('interface_version', 'interface_hash'))
    if active and passive and all(identity(active)) and all(identity(passive)) and identity(active) != identity(passive):
        raise ValueError('config_post: Active extraction and Passive nport interface version/hash differ')
    record = interface['passive'].get('em') or {}
    path = snp or record.get('touchstone')
    warnings = []
    if record and path:
        if record.get('port_order') != interface['passive']['port_order']:
            raise ValueError('Passive EM port order differs from interface.passive.port_order')
        # stale, or unknown (flux_unavailable: the EM dependency could not be checked, contract §18): cross-tool,
        # recorded as a warning; whether it blocks is the caller's policy
        em = em if em is not None else em_check(interface)
        warnings = list(em['warnings'])
    if path:
        path = Path(path)
        if not snp and directory is not None and not path.is_absolute():
            path = Path(directory) / path
        path = str(path.resolve())
    ready = bool(path and Path(path).is_file())
    if snp and not ready:
        raise ValueError('Passive Touchstone file is missing: ' + path)
    if not av_extracted:
        reason = 'Active_TOP/av_extracted is absent. Import the Active extraction before netlisting config_post.'
    elif ready and not (active and passive and all(identity(active)) and all(identity(passive))):
        reason = 'config_post requires complete versions.active_extraction and versions.passive_nport identities.'
    elif path and not ready:
        reason = 'config_post Touchstone file is missing: ' + path
    else:
        reason = None
    out = {'status': 'blocked' if reason else 'ready', 'reason': reason,
           'passive_view': 'schematic_nport' if ready else 'schematic_fit', 'snp': path or ''}
    if em is not None:
        out['em_status'] = em['em_status']
    if warnings:
        out['warnings'] = warnings
    return out


def nport_term_order(order):
    return [term for index, signal in enumerate(order, 1) for term in (signal, 'REF_%d' % index)]


def unloaded_ports(graph, order, pin_nodes, *, passive=None, reference=None):
    """Find Passive connections with no other terminal on their TOP net."""
    from collections import Counter

    uses = Counter(pin_nodes.values())
    uses.update(port['name'] for port in graph['ports'])
    if reference is not None:
        uses[reference] += 1
    for inst in graph['instances']:
        if inst is not passive:
            nodes = inst['nodes']
            uses.update(nodes.values() if isinstance(nodes, dict) else nodes)
    return [pin for pin in order if uses[pin_nodes[pin]] == 1]


def passive_open_ports(packaged, identity):
    passive = next(inst for inst in packaged['instances'] if inst['name'] == 'Passive_TOP')
    nodes = passive['nodes']
    reference = identity['ring']['nport_reference']
    return unloaded_ports(packaged, identity['port_order'], nodes, passive=passive,
                          reference='0' if reference is None else nodes.get(reference))


def _solver_order(path, digest):
    """Port names of a Touchstone file in its own order, from the record the EM tool keeps beside its solve (nport.json, up to
    two folders above), when that record is of this file; else None.  The file itself has no names: a layout interface from
    before the EM run may list the same ports in another order."""
    for folder in list(Path(path).resolve().parents)[:2]:
        record = folder / 'nport.json'
        if record.is_file():
            try:
                doc = read_json(record)
                names = [p if isinstance(p, str) else p.get('name') or p.get('pin') for p in doc.get('ports') or []]
            except (ValueError, AttributeError, TypeError):
                continue
            if doc.get('touchstone_sha256') == digest and names and all(names):
                return names
    return None


def touchstone_identity(interface, path):
    """Bind file bytes to the ordered Passive terminals and physical interface."""
    passive = interface['passive']
    versions = interface.get('versions', {})
    em = passive.get('em') or {}
    attachment = versions.get('passive_nport') or {}
    order = passive['port_order']
    grounds = passive.get('ground_pins', [])
    assembly = {'cell': passive['cell'], 'interface_version': interface.get('revision'),
                'passive_revision': passive.get('revision'), 'hash': passive.get('assembly_hash')}
    top = interface['top_assembly']
    ring_geometry = {key: top[key] for key in ('gnd_ring', 'vdd_ring')}
    ring = {'hash': interface_v1.section_hash(ring_geometry), 'ground_pins': grounds,
            'pin': top['gnd_ring'].get('pin'), 'flux_hash': em.get('flux_ring_hash'),
            'em_reference': em.get('reference')}
    if not all(assembly.values()):
        raise ValueError('Passive Touchstone assembly identity is incomplete')
    if not ring['pin'] or not grounds or top.get('ring_hash') != ring['hash'] or passive.get('ring_hash') != ring['hash']:
        raise ValueError('Passive Touchstone ring or ground identity differs from TOP')
    if not order or len(order) != len(set(order)):
        raise ValueError('Passive Touchstone port order is missing or has duplicates')
    if em and em.get('port_order') != order:
        raise ValueError('Passive EM port order differs from interface.passive.port_order')
    assembly['section_hash'] = interface_v1.section_hash({key: value for key, value in passive.items() if key != 'em'})
    points = interface.get('active', {}).get('connection_points', []) + top.get('connection_points', [])
    refs = [row['name'] for row in points if row['kind'] == 'pgs' and row['name'] not in order]
    if len(refs) > 1 or any(ref not in grounds for ref in refs):
        raise ValueError('Passive Touchstone ring ground terminal differs from the interface')
    ring['nport_reference'] = refs[0] if refs else None
    path = Path(path)
    match = re.fullmatch(r'\.s([1-9][0-9]*)p', path.suffix, re.I)
    if not match or int(match[1]) != len(order):
        raise ValueError('Passive Touchstone port count does not match the interface: ' + str(path))
    if not path.is_file():
        raise ValueError('Passive Touchstone file is missing: ' + str(path))
    digest = sha256(path)
    solved = _solver_order(path, digest)
    if solved and solved != list(order):
        raise ValueError('Passive Touchstone port order: the EM record beside the file (nport.json) has %s, interface.passive.port_order %s. '
                         'Use the interface the EM tool wrote (interface.flux.json)' % (', '.join(solved), ', '.join(order)))
    for recorded in (em, attachment):
        for field, value, label in (
            ('touchstone_sha256', digest, 'SHA-256'),
            ('assembly_hash', assembly['hash'], 'assembly identity'),
            ('ring_hash', ring['hash'], 'ring identity'),
        ):
            if field in recorded and recorded[field] != value:
                raise ValueError('Passive Touchstone %s differs from interface metadata' % label)
    return {'sha256': digest, 'port_count': len(order), 'port_order': order,
            'term_order': nport_term_order(order), 'assembly': assembly, 'ring': ring}


def verify_frozen_touchstone(interface, path, frozen):
    if not frozen:
        raise ValueError('config_post has no frozen Passive Touchstone identity. Regenerate native views.')
    present = touchstone_identity(interface, path)
    for key, label in (('sha256', 'SHA-256'), ('port_count', 'port count'),
                       ('port_order', 'port order'), ('term_order', 'termOrder'),
                       ('ring', 'ring identity'), ('assembly', 'assembly identity')):
        if present[key] != frozen.get(key):
            raise ValueError('config_post Passive Touchstone %s differs from the frozen release' % label)


def _point_order(row, main):
    return (row['magnet'] != main, row['magnet'], row['leg'] or '',
            row['order'] if row['order'] is not None else -1, row['name'])


def partition(flat, cell, roles=None, shielded=None):
    """Share the layout partition and add the design-side tail-resistor contacts. ``shielded``: {magnet: bool}
    (hier.interface_shielded; Passive_TOP PGS_GND only with a shielded magnet)."""
    pk, split = hier.split_packaged(flat, cell, roles, shielded)
    if not flat.get('tail_r'):
        return pk, split

    active = pk['subcircuits'][-2]
    active_inst, passive_inst = pk['instances']
    renames = {}
    for name, (net, device) in split['contacts'].items():
        instance, _, term = device.partition('.')
        if instance.startswith('RTAIL_') and term == 'S':
            renames[name] = hier.pin_name(net, 'TR')
        elif net == 'SN' and instance == 'GM':
            renames[name] = 'SN__GM_N'

    def rename(name):
        return renames.get(name, name)

    for inst in active['instances']:
        inst['nodes'] = {term: rename(net) for term, net in inst['nodes'].items()}
    for inst in (active_inst, passive_inst):
        inst['nodes'] = {rename(pin): rename(net) for pin, net in inst['nodes'].items()}
    for port in active['ports'] + pk['subcircuits'][-1]['ports']:
        port['name'] = rename(port['name'])
    for key in ('active', 'passive'):
        split[key] = [rename(pin) for pin in split[key]]
    for key in ('contacts', 'port_points'):
        split[key] = {rename(pin): value for pin, value in split[key].items()}
    return pk, split


def _logical_rows(pk, split):
    """Derive ideal schematic connection points when no physical delivery exists."""
    active, passive = pk['subcircuits'][-2:]
    active_nets = {net for inst in active['instances'] for net in inst['nodes'].values()}
    active_nets.update(net for net, _ in split['contacts'].values())
    legs = hier.partition_magnet_terminals(passive['instances'], active_nets,
                                          {p['name'] for p in pk['ports']})['legs']
    nodes = pk['instances'][1]['nodes']
    rows = []

    def point(name, kind, net, magnet, term, **extra):
        rows.append(dict(name=name, kind=kind, net=net, top_net=nodes[name], magnet=magnet,
                         side=term, leg=term, layer=None, at=None, order=len(rows), **extra))

    for name, (net, device) in split['contacts'].items():
        point(name, 'contact', net, *legs[net][0], device=device)
        if name in split['port_points']:
            rows[-1]['outer_port'] = split['port_points'][name]
    for net in split['outputs']:
        name = hier.pin_name(net, 'OUT')
        point(name, 'output', net, *legs[net][0], optional=nodes[name] == name)
    for magnet, term, net in split['feeds']:
        point(hier.feed_name(split['feeds'], magnet, term, net), 'feed', net, magnet, term)
    if hier.PGS_PIN in nodes:
        point(hier.PGS_PIN, 'pgs', 'VSS', None, None)
    return rows


def _tail_points(active, passive, tail):
    """Names of the tail-array terminals, including points sharing Active copper."""
    aliases = {}
    links = {link['name'] for link in tail.get('links', ())}
    for inst in active['instances']:
        name = inst['name']
        for term, net in inst['nodes'].items():
            root = net.split('__', 1)[0]
            use = None
            if inst.get('layout_role') == 'tail_resistor_bank':
                use = 'TR' if term in ('S', 'R') else None
            elif root in ('SN', 'SP') and (name in links or inst.get('fixed_cap', {}).get('from') in links):
                use = 'CL'
            elif root in ('SN', 'SP') and name.startswith('GM'):
                use = 'GM_N' if root == 'SN' else 'GM_P'
            if use:
                aliases[name + '.' + term] = hier.pin_name(root, use)
    for inst in passive['instances']:
        if inst['role'] == 'subckt':
            for term, net in inst['nodes'].items():
                if net == 'TAIL__LT':
                    aliases[inst['name'] + '.' + term] = net
    return aliases


def package(flat, interface=None, *, cell=None, shielded=None):
    """Build the split from the delivery's pin table, or from logical winding roles (``shielded``: {magnet: bool} of the
    project's magnets; without it a logical split has PGS_GND)."""

    if interface:
        passive_section = interface['passive']
        roles = {m['name']: m.get('role') for m in passive_section['magnets']}
        pk, split = partition(flat, interface['top']['cell'], roles, hier.interface_shielded(interface))
        rows = interface['active']['connection_points'] + interface['top_assembly']['connection_points']
        order = list(passive_section['port_order'])
        magnets = passive_section['magnets']
    else:
        pk, split = partition(flat, cell, shielded=shielded)
        rows = _logical_rows(pk, split)
        order = [r['name'] for r in rows if r['kind'] != 'pgs']
        magnets = [{'name': inst['name']} for inst in pk['subcircuits'][-1]['instances']]
    main, tails = hier.magnet_roles({'magnets': magnets})
    main_name = main['name'] if main else None
    active, passive = pk['subcircuits'][-2:]
    classes = {inst['name']: 'transformer' if {'P1', 'S1'} <= inst['nodes'].keys() else 'inductor'
               for inst in passive['instances']}
    classes.update({m['name']: m['class'] for m in magnets if m.get('class')})
    split.update(main_magnet=main_name, tail_magnets=sorted(tails), magnet_classes=classes)
    active_inst, passive_inst = pk['instances']
    by_name = {row['name']: row for row in rows}
    contacts = {r['name'] for r in rows if r['kind'] == 'contact'}
    if len(rows) != len(by_name) or contacts != set(split['contacts']) or set(by_name) != set(split['passive']):
        only = [('only in the interface: ', set(by_name) - set(split['passive'])), ('only in the schematic: ', set(split['passive']) - set(by_name))]
        raise ValueError('Interface contact/Passive pin set differs from the schematic (%s): draw the layout again from this design'
                         % ('; '.join(text + ', '.join(sorted(names)) for text, names in only if names) or 'kinds or repeated names'))
    for name, (net, device) in split['contacts'].items():
        row = by_name[name]
        drawn = row.get('device')
        drawn = drawn if isinstance(drawn, list) else [drawn]
        if net != row['net'] or not any(
            str(d).split('.', 1)[0] == device.split('.', 1)[0] for d in drawn
        ):
            raise ValueError('Interface device/top net differs for ' + name)
        active_inst['nodes'][name] = row['top_net']
    passive_inst['nodes'] = {n: r['top_net'] for n, r in by_name.items()}
    mags = {i['name']: i for i in passive['instances']}
    groups = {}
    for row in sorted((r for r in rows if r['kind'] != 'pgs'), key=lambda r: _point_order(r, main_name)):
        groups.setdefault((row['magnet'], row['leg']), []).append(row)
    for (magnet, leg), points in groups.items():
        terms = {row['side'] for row in points}
        if len(terms) != 1:
            raise ValueError('Interface leg maps to multiple winding terminals: %s/%s' % (magnet, leg))
        term = terms.pop()
        chosen = next((r for r in points if r['kind'] in ('output', 'feed')), points[0])
        root = chosen['name']
        if mags[magnet]['nodes'][term] != chosen['net'] or any(r['net'] != chosen['net'] for r in points):
            raise ValueError('Interface winding terminal differs for %s/%s' % (magnet, leg))
        winding_net = 'TAIL__LT' if root == 'TAIL__TR' else root
        mags[magnet]['nodes'][term] = winding_net
        for row in points:
            if row['name'] != winding_net:
                passive['instances'].append({'name': 'SHORT_' + row['name'], 'role': 'short', 'ideal': True,
                                             'nodes': {'p': winding_net, 'n': row['name']}, 'parameters': {}})
    passive['kind'] = 'passive_top'
    # Layout-gen's signal order is the Touchstone order. A ground pin explicitly
    # present in that order is a signal port; otherwise it is the common reference.
    reference = [name for name, row in by_name.items() if row['kind'] == 'pgs' and name not in order]
    if len(order) != len(set(order)) or set(order + reference) != set(by_name) or len(reference) > 1:
        raise ValueError('Passive port_order and ground do not cover the Passive pin set')
    passive['ports'] = [{'name': name} for name in order + reference]
    active['ports'] = [dict(p, direction=flat_port_direction(flat, p['name'])) for p in active['ports']]
    pk['interface_nets'] = {n: row['net'] for n, row in by_name.items()}
    pk['hierarchy'] = 'split'
    # Keep the shared names.json row spelling and ordering, including PGS.
    split['pins'] = [{'name': r['name'], 'net': r['net'], 'top_net': r['top_net'], 'layer': r['layer'],
                      'xy': r['at'], 'order': r['order'], 'side': r['side'], 'active_device': r.get('device'),
                      'magnet': r['magnet'], 'leg': r['leg']} for r in rows]
    measurement = {}
    for row in rows:
        port = row.get('outer_port')
        if port or (row['kind'] == 'output' and not row.get('optional')):
            port = port or row['top_net']   # v1.7 coil-end attachment
            if port in measurement or row['top_net'] != port:
                raise ValueError('Invalid outer measurement attachment for ' + port)
            measurement[port] = {'interface_pin': row['name'], 'testbench_node': '/' + port}
    if set(measurement) != set(split['outputs']):
        raise ValueError('Interface outer measurement pins differ from the schematic outputs')
    declared = {r['name']: r['outer_port'] for r in rows if r.get('outer_port')}
    optional = {r['name'] for r in rows if r.get('optional')}
    if declared and (declared != split['port_points'] or
                     any(by_name[n]['kind'] != 'output' or by_name[n]['top_net'] != n for n in optional)):
        raise ValueError('Interface gm measurement attachment or optional output differs from the schematic')
    split.update(nport_order=order, nport_reference=reference[0] if reference else None,
                 measurement_points=measurement, optional_pins=optional)
    if flat.get('tail_r'):
        split['tail_contact_aliases'] = _tail_points(active, passive, flat['tail_r'])
        if 'TAIL__LT' in split['tail_contact_aliases'].values():
            pk['interface_nets']['TAIL__LT'] = 'TAIL'
    return pk, split


def attach_passive_ground(pk, split, *, from_interface):
    """Magnetic port revision 2 in a split, after ``hier.split_packaged`` (which wires every magnet GND terminal to
    Passive_TOP's PGS_GND and keeps PGS_GND only with a shielded magnet): check the result. Every grounded magnet must
    sit on PGS_GND and Passive_TOP must then have it. Returns None (no note: the layout interface has PGS_GND exactly
    when a magnet is shielded)."""
    from .schematic import GROUND_PORT, magnet_record
    passive = pk['subcircuits'][-1]
    subs = {g['name']: g for g in pk['subcircuits']}
    names = [p['name'] for p in passive['ports']]
    grounded = [i['name'] for i in passive['instances']
                if magnet_record(subs.get(i.get('master')) or {}).get('ground_port')]
    for i in passive['instances']:
        if i['name'] in grounded and i['nodes'].get(GROUND_PORT) != hier.PGS_PIN:
            raise ValueError('%s: GND is not on Passive_TOP PGS_GND' % i['name'])
    if grounded and hier.PGS_PIN not in names:
        raise ValueError('Shielded magnets %s need PGS_GND on Passive_TOP, the layout interface has none'
                         % ', '.join(grounded))
    return None


def _control_order(name):
    bank, _, bit = name.rpartition('_B')
    if bit.isdigit():
        return (1, bank, -int(bit))
    return (0 if name == 'VSS' else 2, name, 0)


def flat_port_direction(flat, name):
    return next((p.get('direction', 'inputOutput') for p in flat['ports'] if p['name'] == name), 'inputOutput')


def _line(*points):
    return {'t': 'line', 'pts': [list(point) for point in points], 'layer': 'device'}


def _capacitor(x, y, switched=False):
    shapes = [_line((x - 0.24, y), (x - 0.045, y)),
              _line((x + 0.045, y), (x + 0.24, y)),
              _line((x - 0.045, y - 0.085), (x - 0.045, y + 0.085)),
              _line((x + 0.045, y - 0.085), (x + 0.045, y + 0.085))]
    if switched:
        shapes.append(_line((x - 0.12, y - 0.095), (x + 0.13, y + 0.095),
                            (x + 0.08, y + 0.09)))
    return shapes


def _active_sketch(symbol, width, pins):
    from .schematic import _lbl, sym_cross_pair

    x = width / 2
    shapes = symbol['shapes']
    for row in pins:
        name = row['name']
        if name not in symbol['pins'] or row['side'] != 'P':
            continue
        use = name.rsplit('__', 1)[-1]
        y = symbol['pins'][name][1]
        if use.startswith('B') or use == 'C0':
            shapes.extend(_capacitor(x, y, switched=use.startswith('B')))
            shapes.append(_lbl(x + 0.33, y, use, 0.06, 'centerLeft'))
        elif name.startswith('OUTP__GM'):
            kind = 'p' if use == 'GM_P' else 'n'
            glyph = sym_cross_pair(kind)['shapes'][1:]
            # Use the module's transistor and cross-coupling strokes at the drain row.
            for shape in glyph:
                if shape['t'] == 'line' and all(0 <= u <= 1.5 and abs(v) < 0.5 for u, v in shape['pts']):
                    shapes.append(_line(*[(x + (u - 0.75) * 0.75, y + v * 0.48) for u, v in shape['pts']]))
                elif shape['t'] == 'ellipse':
                    x0, y0, x1, y1 = shape['box']
                    shapes.append(dict(shape, box=[x + (x0 - 0.75) * 0.75, y + y0 * 0.48,
                                                    x + (x1 - 0.75) * 0.75, y + y1 * 0.48]))
            shapes.append(_lbl(x + 0.57, y, 'PMOS' if kind == 'p' else 'NMOS', 0.06, 'centerLeft'))
        elif name == 'SN__AUX':
            aux_x = width * 0.34
            shapes.append(_line((0.65, y), (aux_x - 0.24, y)))
            for offset in (-0.13, 0, 0.13):
                shapes.extend(_capacitor(aux_x, y + offset, switched=True))
            shapes.append(_lbl(aux_x + 0.29, y, 'AUX', 0.06, 'centerLeft'))
        elif name in ('SN__GM', 'SN__GM_N') and 'OUTP__GM' in symbol['pins']:
            shapes.append(_line((0.68, y), (x, y), (x, symbol['pins']['OUTP__GM'][1] - 0.17)))
        if name.startswith('OUTP__'):
            for start, end in ((0.65, x - 0.49), (x + 0.95, width - 0.65)):
                if end > start:
                    shapes.append(_line((start, y), (end, y)))
    if 'TAIL__ISRC' in symbol['pins']:
        x = width * 0.67
        y = symbol['pins']['TAIL__ISRC'][1]
        shapes.extend([{'t': 'ellipse', 'box': [x - 0.12, y - 0.12, x + 0.12, y + 0.12], 'layer': 'device'},
                       _line((x, y + 0.07), (x, y - 0.07), (x - 0.035, y - 0.02)),
                       _line((x, y - 0.07), (x + 0.035, y - 0.02)),
                       _line((x + 0.12, y), (width - 0.75, y)),
                       _lbl(x, y + 0.15, 'I_TAIL', 0.06, 'lowerCenter')])


def schematic_spec(packaged, spec, split):
    from .schematic import _lbl, _octagon, restyle_magnet, symbol_box

    pins = split['pins']
    main = split['main_magnet']
    lower_magnets = set(split['magnet_classes']) - {main}
    out = copy.deepcopy(spec)
    symbols = out.setdefault('symbols', {})
    active, passive = packaged['subcircuits'][-2:]
    ap = {p['name'] for p in active['ports']}
    pp = {p['name'] for p in passive['ports']}
    def side_of(point):
        if point['side'] in ('P', 'N'):
            return point['side']
        if point['xy'] is not None:
            return 'P' if point['xy'][0] <= 0 else 'N'
        return 'P' if point['side'] in ('P1', 'S1') else 'N'
    side_rows = {side: sorted([p for p in pins if side_of(p) == side and
                              (p['name'] in ap or p['name'] in split['optional_pins']
                               or p['name'] in {m['interface_pin'] for m in split['measurement_points'].values()})],
                             key=lambda r: _point_order(r, main)) for side in ('P', 'N')}
    slots = {}
    for side, rows in side_rows.items():
        previous = None
        slot = 0
        for r in rows:
            group = (r['magnet'], r['leg'], r['name'].split('__')[-1].rstrip('0123456789'))
            if previous is not None and previous != group:
                slot += 1
            slots[r['name']] = ('L' if side == 'P' else 'R', slot)
            slot += 1
            previous = group
    count = max((slot for _, slot in slots.values()), default=0) + 1
    a = {n: slots[n] for n in slots if n in ap}
    a.update({n: ('T', i) for i, n in enumerate(sorted(ap & {'VDD', 'VDDB'}))})
    a.update({n: ('B', i) for i, n in enumerate(sorted(ap - a.keys(), key=_control_order))})
    p = {n: slots[n] for n in slots if n in pp}
    for side, names in (('T', sorted(n for n in pp - p.keys() if n != hier.PGS_PIN)),
                        ('B', [hier.PGS_PIN] if hier.PGS_PIN in pp else [])):
        p.update({n: (side, i) for i, n in enumerate(names)})
    height = (count + 2) * 0.25
    active_width = max(3.5, (len(ap - slots.keys()) + 1) * 0.25)
    active_symbol = symbol_box(active['name'], a, w=active_width, h=height)
    active_symbol['shapes'] = [sh for sh in active_symbol['shapes'] if sh.get('text') != active['name']]
    active_title = next(sh for sh in active_symbol['shapes'] if sh.get('text') == '[@instanceName]')
    active_title['xy'] = [active_width / 2, height / 2 - 0.06]
    active_title['just'] = 'upperCenter'
    _active_sketch(active_symbol, active_width, pins)
    for label in active_symbol['shapes']:
        if label.get('text') in a and a[label['text']][0] == 'B':
            label.update(orient='R90', just='centerLeft')
    symbols[active['name']] = active_symbol
    width = active_width + 3
    passive_symbol = symbol_box(passive['name'], p, w=width, h=height)
    passive_symbol['shapes'].pop(0)
    passive_symbol['shapes'] = [sh for sh in passive_symbol['shapes']
                                if sh.get('text') not in (passive['name'], '[@instanceName]')]
    coil_y = height / 2 + 1.0
    # Select the enclosing winding at its top, leaving the Active_TOP selectable inside the leg opening.
    passive_symbol['instance_box'] = [0.25, coil_y - 0.375, width - 0.25, coil_y + 0.375]
    middle = width / 2
    outline_of = {}       # the winding outlines used by the shared §27 symbol renderer

    def windings(magnet, y, opening):
        dimensions = [(middle - 0.25, 0.375, 0.25, middle - 0.5)]
        if split['magnet_classes'].get(magnet) == 'transformer':
            dimensions.append((middle - 0.4375, 0.25, 0.1875, middle - 0.625))
        for dx, dy, chamfer, gap in dimensions:
            shape = _line(*_octagon(middle, y, dx, dy, chamfer, gap=gap, side=opening))
            passive_symbol['shapes'].append(shape)
            outline_of[id(shape)] = magnet

    windings(main, coil_y, 'bottom')
    passive_symbol['shapes'].append(_lbl(middle + 0.5, coil_y + 0.43, '[@instanceName]', 0.0625, 'lowerCenter', 'instance'))
    for side, leg_x, end_x in (('P', 0.5, 0.875), ('N', width - 0.5, width - 0.875)):
        for r in side_rows[side]:
            xy = passive_symbol['pins'][r['name']]
            passive_symbol['shapes'] = [
                sh for sh in passive_symbol['shapes'] if sh.get('text') != r['name']
                and not (sh['t'] == 'line' and xy in sh['pts'])]
            xy[0] = leg_x if r['name'] in split['optional_pins'] else end_x
            passive_symbol['shapes'].extend([
                *([_line((leg_x, xy[1]), xy)] if xy[0] != leg_x else []),
                _lbl(leg_x + (-0.04 if side == 'P' else 0.04), xy[1], r['name'], 0.05,
                     'centerRight' if side == 'P' else 'centerLeft', 'pin')])
        main_y = [passive_symbol['pins'][r['name']][1] for r in side_rows[side] if r['magnet'] == main]
        if main_y:
            passive_symbol['shapes'].append({'t': 'line', 'pts': [[leg_x, coil_y - 0.375], [leg_x, min(main_y)]],
                                             'layer': 'device'})
        tail_y = [passive_symbol['pins'][r['name']][1] for r in side_rows[side] if r['magnet'] in lower_magnets]
        if tail_y:
            passive_symbol['shapes'].append({'t': 'line', 'pts': [[leg_x, -height / 2 - 0.625], [leg_x, max(tail_y)]],
                                             'layer': 'device'})
    for index, magnet in enumerate(sorted(lower_magnets)):
        windings(magnet, -height / 2 - 1 - index, 'top')
    # Move the non-contact pins away from the Active_TOP footprint.
    for name, x in (('VDD__CT', middle), (hier.PGS_PIN, 0.0)):
        if name not in passive_symbol['pins']:
            continue
        old = passive_symbol['pins'][name]
        passive_symbol['shapes'] = [sh for sh in passive_symbol['shapes'] if sh.get('text') != name
                                    and not (sh['t'] == 'line' and old in sh['pts'])]
        y = coil_y + 0.625 if name == 'VDD__CT' else -height / 2 - 0.25
        passive_symbol['pins'][name] = [x, y]
        if name == 'VDD__CT':
            passive_symbol['shapes'].append(_lbl(x - 0.08, y, name, 0.05, 'centerRight', 'pin'))
        else:
            passive_symbol['shapes'].append(_lbl(x, y - 0.1, name, 0.05, 'upperCenter', 'pin'))
        if name == 'VDD__CT':
            passive_symbol['shapes'].append({'t': 'line', 'pts': [[x, y], [x, coil_y + 0.375]], 'layer': 'device'})
    # contract §27: a magnet switched to another structure is drawn with its shape (ports and pins unchanged)
    masters = {i['name']: i.get('master') for i in passive['instances']}
    flux_of = {g['name']: g.get('flux_inductor') for g in packaged['subcircuits'] if g.get('flux_inductor')}
    outlines = {}
    for k, shape in enumerate(passive_symbol['shapes']):
        if id(shape) in outline_of:
            outlines.setdefault(outline_of[id(shape)], []).append(k)
    # Restyling removes the old outlines and appends the new ones. Translate
    # the remaining indices after each magnet so all windings move together.
    removed = []
    for magnet, indices in outlines.items():
        flux = flux_of.get(masters.get(magnet)) or {}
        shape = flux.get('symbol_shape')
        restyle = flux.get('restyle_symbol', flux.get('switched'))
        if shape and (restyle or split['magnet_classes'].get(magnet) == 'transformer'):
            adjusted = [k - sum(previous < k for previous in removed) for k in indices]
            passive_symbol = restyle_magnet(passive_symbol, shape, outlines=adjusted)
            removed.extend(indices)
    symbols[passive['name']] = passive_symbol
    # Active_TOP faces the two legs. Each pair gets one short horizontal wire.
    x = 1.5
    inside, outside = [i['nodes'] for i in packaged['instances']]
    measurement_pins = {row['interface_pin']: port for port, row in split['measurement_points'].items()}
    wires, labels, outer = [], [], {}
    for name, xy in passive_symbol['pins'].items():
        net = outside[name]
        if name in ap:
            end = [active_symbol['pins'][name][0] + x, xy[1]]
            points = [xy, end]
            if name in measurement_pins:
                mid = [(xy[0] + end[0]) / 2, xy[1]]
                points.insert(1, mid)
                outer[net] = {'xy': mid, 'stub': False}
            else:
                labels.append({'net': net, 'xy': min(xy, end), 'h': 0.035})
        elif name == hier.PGS_PIN:
            end = [xy[0] - 0.375, xy[1]]
            points = [xy, end]
            labels.append({'net': net, 'xy': end, 'h': 0.05})
        elif name == 'VDD__CT':
            end = [xy[0], xy[1] + 0.25]
            points = [xy, end]
            labels.append({'net': net, 'xy': end, 'h': 0.05, 'just': 'lowerRight'})
        else:
            # The optional coil end has its own named, unterminated net.
            # Place its stub above the pin in the leg column to clear the symbol label.
            end = [xy[0], xy[1] + 0.25]
            points = [xy, end]
            if name in measurement_pins:
                outer[net] = {'xy': end, 'stub': False}
            else:
                # Retain the symbolic pin label as the only visible name on the coil end.
                labels.append({'net': net, 'xy': end, 'h': 0.05, 'hidden': name in split['optional_pins']})
        wires.append({'net': net, 'pts': points})
    for name in sorted(ap - slots.keys(), key=_control_order):
        pin_x, pin_y = active_symbol['pins'][name]
        if a[name][0] == 'T':
            y = pin_y + 0.25
        else:
            y = pin_y - 0.375
        xy = [x + pin_x, y]
        outer[inside[name]] = {'xy': xy, 'stub': False, 'orient': 'R90'}
        wires.append({'net': inside[name], 'pts': [[x + pin_x, pin_y], xy]})
    out['top'] = {'pins': outer, 'labels': labels, 'instances': {hier.PASSIVE_INST: {'xy': [0, 0]},
                               hier.ACTIVE_INST: {'xy': [x, 0]}}, 'wires': wires}
    for bank in packaged['subcircuits']:
        names = [p['name'] for p in bank['ports']]
        bit_pins = [n for n in names if re.fullmatch(r'B\d+_[PN]', n)]
        if not bit_pins:
            continue
        bank_ports = {}
        for side, rail in (('P', 'L'), ('N', 'R')):
            bank_ports.update({n: (rail, i) for i, n in enumerate(n for n in bit_pins if n.endswith('_' + side))})
        supply = [n for n in names if n == 'VDD']
        bank_ports.update({n: ('T', i) for i, n in enumerate(supply)})
        below = sorted(set(names) - bank_ports.keys(), key=_control_order)
        bank_ports.update({n: ('B', i) for i, n in enumerate(below)})
        symbols[bank['name']] = symbol_box(bank['name'], bank_ports, w=max(1.5, (len(below) + 1) * 0.25))
    return out
