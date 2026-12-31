"""Attach a frozen Passive_TOP to a v2 simulation graph."""
import copy
import hashlib
import io
import os
import tempfile
import warnings
from pathlib import Path

import numpy as np

from .common import read_json, sha256
from . import hierarchy as hier, interface_v1
from .vendored import touchstone
from .split_schematic import package, passive_open_ports, supports_split, touchstone_identity, validate_active_identity

OPEN_FORMULA = 'Scc + Sco (I - Soo)^-1 Soc'
# Passivity (vendored vco-shared touchstone.passivity, the rule every EM producer applies): passive when
# min eig(I - S^H S) >= -PASSIVITY_TOL at every sample. A model that misses it only by the former DS margin
# (sigma_max <= PASSIVITY_LIMIT, twice as loose) is accepted with a warning (cross-tool rule: a borderline producer
# result warns, it does not block); above PASSIVITY_LIMIT it is refused as before.
PASSIVITY_TOL = touchstone().PASSIVITY_TOL
PASSIVITY_LIMIT = 1 + 1e-6


class PassivityWarning(UserWarning):
    """A Passive Touchstone that misses the shared passivity rule by less than the refusal limit."""


def pilot_ict_order(graph, bank, contacts):
    """In-place contact order of the main bank ICT when its master has one user (the pilot Spectre deck rewrote ICT in
    place): ascending bit, P then N. None when the bank, its contacts or its users do not match that deck.

    Byte compatibility only (layout validation, maintainer 2026-12-10): keeps the pre-split-all netlist text of the frozen pilot
    baselines (class_b cmos: cb-v4 c8c11abe; hegazi tail: hz-v5 ec8d82f1, layout validation) so their physical identity still
    verifies; every other case uses the generic _em_ copy. Remove it with those pilot baselines."""
    if bank['name'] != 'ICT':
        return None
    bits = next(reg['bits'] for reg in graph['registers'] if reg['name'] == 'main')
    expected = {f'B{bit}_{side}': f'OUT{side}__B{bit}' for bit in range(bits) for side in ('P', 'N')}
    if contacts != expected:
        return None
    users = sum(inst['role'] == 'subckt' and inst['master'] == bank['master']
                for cell in [graph, *graph['subcircuits']] for inst in cell['instances'])
    return list(expected) if users == 1 else None


def _pilot_bank_order(graph, bank, contacts):
    """In-place contact order (list) of a split bank for a frozen pilot netlist, else None (generic _em_ copy).

    Data: the structure pack flag ``flags.frozen_pilot_bank_order`` lists the variants whose frozen pilot deck rewrote
    ICT in place (class_b: cmos, hegazi: tail); core applies pilot_ict_order to them. Without the flag the hook point
    ``nport_pilot_bank_order(graph, bank, contacts)`` of the structure pack decides (none of the bundled packs has
    one); core default None."""
    from . import packs
    family = graph.get('family')
    if graph.get('variant') in packs.setting(family, 'flags', 'frozen_pilot_bank_order', ()):
        return pilot_ict_order(graph, bank, contacts)
    fn = packs.hook(family, 'nport_pilot_bank_order')
    return fn(graph, bank, contacts) if fn is not None else None


def _reattach_active(graph, flat, spec, packed, nodes):
    """Keep the electrical graph's instance names used by simulation probes."""
    from .schematic import _path_normalizer, flatten

    realized = copy.deepcopy(graph)
    top = {i['name']: i for i in realized['instances']}
    subs = {s['name']: s for s in realized['subcircuits']}
    active = packed['subcircuits'][-2]
    active_pins = packed['instances'][0]['nodes']
    connection = {pin: nodes[pin] for pin in active_pins if pin in nodes}
    magnetic_modules = {i['name'] for i in packed['subcircuits'][-1]['instances'] if i['role'] == 'subckt'}
    removed = {member for mod in spec['modules'] if mod['name'] in magnetic_modules for member in mod['members']}
    normalized = _path_normalizer(packed, spec)
    active_only = dict(packed, instances=packed['instances'][:1])
    active_only['instances'] = [dict(packed['instances'][0], nodes=dict(active_pins, **connection))]
    for path, device in flatten(active_only).items():
        name = normalized(path)
        raw = top.get(name)
        if raw and raw['role'] != 'subckt':
            for term, net in device['nodes'].items():
                # A scoped Active net retains the original electrical name.
                if net in connection.values():
                    raw['nodes'][term] = net

    raw_name = {name: old for old, name in spec.get('rename', {}).items()}
    flat_top = {i['name']: i for i in flat['instances']}
    for inst in active['instances']:
        raw = top.get(raw_name.get(inst['name'], inst['name']))
        if raw is None or raw['role'] != 'subckt':
            continue
        original = flat_top[inst['name']]['nodes']
        sub = subs[raw['master']]
        per_bit = {term: connection[pin] for term, pin in inst['nodes'].items()
                   if term not in original and pin in connection}
        if per_bit:
            sides = {term.rsplit('_', 1)[1] for term in per_bit}
            pilot_order = _pilot_bank_order(graph, raw, {term: inst['nodes'][term] for term in per_bit})
            if pilot_order is None:
                sub = copy.deepcopy(sub)
                sub['name'] += '_em_' + raw['name']
                raw['master'] = sub['name']
                realized['subcircuits'].append(sub)
            else:
                # The frozen Spectre deck orders ICT contacts by ascending bit, P then N.
                per_bit = {term: per_bit[term] for term in pilot_order}
            sub['ports'] = [p for p in sub['ports'] if p['name'] not in sides]
            sub['ports'].extend({'name': pin} for pin in per_bit)
            for child in sub['instances']:
                bit = hier.bit_of(child['name'], child.get('master', ''))
                if bit is not None:
                    child['nodes'] = {term: ('B%d_%s' % (bit, net) if net in sides else net)
                                      for term, net in child['nodes'].items()}
            raw['nodes'] = {term: net for term, net in raw['nodes'].items() if term not in sides}
            raw['nodes'].update(per_bit)
        for term, net in inst['nodes'].items():
            original_term = term if term in raw['nodes'] else 'N' if term == 'RTN' else None
            if term in original and net in connection and original_term in raw['nodes']:
                raw['nodes'][original_term] = connection[net]
    realized['instances'] = [inst for name, inst in top.items() if name not in removed]
    return realized


def select(project, interface, touchstone=None):
    """Make a project simulate with the whole Passive_TOP model of ``interface`` (in place, returned): writes
    ``simulation.passive_nport``, and drops the per-magnet models, which exclude it. ``touchstone``: the complete file, by
    default the one the interface records (``passive.em.touchstone``)."""
    interface = Path(interface).expanduser().resolve()
    document = read_json(interface)
    if touchstone is None:
        touchstone = ((document.get('passive') or {}).get('em') or {}).get('touchstone')
        if not touchstone:
            raise ValueError('The interface records no Touchstone file (passive.em.touchstone): name the file')
    path = Path(touchstone).expanduser()
    path = (path if path.is_absolute() else interface.parent / path).resolve()
    if not path.is_file():
        raise ValueError('Passive Touchstone file is missing: %s' % path)
    simulation = project.setdefault('simulation', {})
    simulation.pop('passive_model', None)
    simulation['passive_nport'] = {'interface': str(interface), 'touchstone': str(path), 'sha256': sha256(path)}
    return project


def attach(graph, source):
    """Partition contacts from the same graph and interface as native config_nport."""
    from .schematic import load_spec, package_variant

    if not supports_split(graph):
        raise ValueError('Passive nport simulation requires a naming-v2 graph with supported magnetic roles')
    structure = '%s/%s' % (graph['family'], graph['variant'])
    interface_path = Path(source['interface']).expanduser().resolve()
    path = Path(source['touchstone']).expanduser().resolve()
    if any(ch in str(path) for ch in ('"', '\\', '\r', '\n')):
        raise ValueError('Unsupported character in Passive Touchstone path')
    interface = read_json(interface_path)
    if (interface.get('schema') != 'vco.interface.v1' or interface['top']['structure'] != structure):
        raise ValueError('Passive nport interface must match the graph structure')
    validate_active_identity(interface)
    em_state = interface_v1.em_status(interface)
    identity = touchstone_identity(interface, path)
    # cross-tool rule (EM freshness is Flux's call): a warning in the identity record, never a refusal
    identity['em_status'] = em_state
    if em_state in ('stale', 'unknown'):
        identity.setdefault('warnings', []).append('Passive nport interface marks the EM model %s' % em_state)
    if identity['sha256'] != source['sha256']:
        raise ValueError('Passive nport differs from the project Touchstone SHA-256')

    points = {row['name']: row for row in
              interface['active']['connection_points'] + interface['top_assembly']['connection_points']}
    order = identity['port_order']
    nodes = {pin: points[pin]['top_net'] for pin in order}
    reference = identity['ring']['nport_reference']
    if reference and points[reference]['top_net'] != 'VSS':
        raise ValueError('Passive nport common-reference pin must use the VSS net')

    flat, spec = package_variant(graph, load_spec(graph['family'], graph['variant'], graph))
    # A legacy ideal half-winding tap can be hidden by its delivered geometry.
    by_name = {i['name']: i for i in flat['instances']}
    for magnet in interface['passive']['magnets']:
        inst = by_name[magnet['name']]
        if magnet['design']['parameters'].get('center_tap') is False:
            inst['nodes'].pop('CT', None)
    packed, _ = package(flat, interface)
    opened = passive_open_ports(packed, identity)
    # Preserve the original internal source/bias names used by existing probes.
    external = {p['name'] for p in graph['ports']}
    for pin in order:
        old_net, _, use = pin.partition('__')
        if (nodes[pin] == pin and old_net not in external and old_net not in nodes.values()
                and use in ('GM', 'GM_N', 'GM_P', 'ISRC')):
            nodes[pin] = old_net
    realized = _reattach_active(graph, flat, spec, packed, nodes)
    identity.update(touchstone=str(path), interface=str(interface_path), pin_nodes=nodes)
    reduction = freeze_open_model(path, identity, opened, legacy=source.get('open_optional_touchstone'))
    used_order = reduction['kept_ports']
    solver_path = reduction['touchstone']
    identity.update(reduction=reduction, open_ports=opened, solver_touchstone=solver_path,
                    solver_touchstone_sha256=reduction['reduced_sha256'], solver_port_order=used_order)
    realized['instances'].append({
        'name': 'EM', 'role': 'nport', 'parameters': {'file': str(solver_path)},
        'nodes': [node for pin in used_order for node in (nodes[pin], 'VSS' if reference else '0')],
    })
    return realized, identity


def check_files(identity, digest=sha256):
    for path_key, hash_key in (('touchstone', 'sha256'),
                               ('solver_touchstone', 'solver_touchstone_sha256')):
        path = identity.get(path_key)
        if path and digest(path) != identity[hash_key]:
            raise ValueError('Passive Touchstone changed after generation: ' + path)


def _read_ri(content, count):
    """Read the Flux Touchstone v1 Hz/S/RI/50 format in matrix order."""
    rows = [line.split('!', 1)[0].strip() for line in content.decode('utf-8', errors='replace').splitlines()]
    headers = [line.upper().split() for line in rows if line.startswith('#')]
    if headers != [['#', 'HZ', 'S', 'RI', 'R', '50']]:
        raise ValueError('Expected Flux Touchstone v1 in Hz S RI R 50 format')
    data = np.array(' '.join(row for row in rows if not row.startswith('#')).split(), dtype=float)
    data = data.reshape(-1, 1 + 2 * count ** 2)
    freqs = data[:, 0]
    if not len(freqs) or not np.isfinite(data).all() or freqs[0] < 0 or np.any(np.diff(freqs) <= 0):
        raise ValueError('Invalid or unordered Touchstone samples')
    matrices = (data[:, 1::2] + 1j * data[:, 2::2]).reshape(-1, count, count)
    # Touchstone v1 uses S11 S21 S12 S22 for two ports, and rows for larger matrices.
    return freqs, matrices.transpose(0, 2, 1) if count == 2 else matrices


def read_ri(path, count):
    return _read_ri(Path(path).read_bytes(), count)


def _reduce(matrices, order, open_ports):
    if len(set(open_ports)) != len(open_ports) or not set(open_ports) <= set(order):
        raise ValueError('Invalid open-port inventory')
    opened = [i for i, pin in enumerate(order) if pin in open_ports]
    kept = [i for i, pin in enumerate(order) if pin not in open_ports]
    if not kept:
        raise ValueError('Passive nport has no loaded terminals')
    if not opened:
        return matrices
    cc, co = np.ix_(kept, kept), np.ix_(kept, opened)
    oc, oo = np.ix_(opened, kept), np.ix_(opened, opened)
    unit = np.eye(len(opened))
    try:
        return np.array([s[cc] + s[co] @ np.linalg.solve(unit - s[oo], s[oc]) for s in matrices])
    except np.linalg.LinAlgError as exc:
        raise ValueError('Singular open termination in Passive Touchstone') from exc


def _passivity(freqs, matrices):
    """(receipt record, warning or None) of the passivity check of every sample (module constants)."""
    if not np.isfinite(matrices).all():
        raise ValueError('Non-finite Passive Touchstone response')
    shared = touchstone().passivity(matrices)
    maxima = shared['max_singular']
    worst = int(np.argmax(maxima))
    maximum = float(maxima[worst])
    if maximum > PASSIVITY_LIMIT:
        raise ValueError('Passive Touchstone failed passivity at %g Hz (sigma_max=%g)' %
                         (freqs[worst], maximum))
    warning = None
    if not shared['passive']:
        i = shared['worst_index']
        warning = ('Passive Touchstone is slightly non-passive at %g Hz: min eig(I - S^H S) = %.3g < -%g '
                   '(sigma_max=%.9g, within the %g refusal limit); check the EM model' %
                   (freqs[i], shared['min_eig'][i], PASSIVITY_TOL, shared['max_singular'][i], PASSIVITY_LIMIT))
    return {'samples': len(freqs), 'max_singular_value': maximum,
            'worst_frequency_hz': float(freqs[worst]), 'limit': PASSIVITY_LIMIT, 'passed': True}, warning


def open_response(path, order, open_ports):
    """Use a_open = b_open to eliminate unloaded ports at each sampled frequency."""
    freqs, matrices = read_ri(path, len(order))
    reduced = _reduce(matrices, order, open_ports)
    _, warning = _passivity(freqs, reduced)
    if warning:
        warnings.warn(warning, PassivityWarning, stacklevel=2)
    return freqs, reduced


def _touchstone_bytes(freqs, matrices, comments):
    stream = io.StringIO()
    for comment in comments:
        print('! ' + comment, file=stream)
    print('# Hz S RI R 50', file=stream)
    if matrices.shape[1] == 2:
        matrices = matrices.transpose(0, 2, 1)
    for frequency, matrix in zip(freqs, matrices):
        print(format(frequency, '.17g'), file=stream)
        for row in matrix:
            print(' '.join(f'{value.real:.17g} {value.imag:.17g}' for value in row), file=stream)
    return stream.getvalue().encode('ascii')


def _publish_model(path, content):
    """Publish complete bytes atomically and keep any earlier publisher's file."""
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.nport-') as staged:
        staged.write(content)
        staged.flush()
        from .common import _umask
        os.chmod(staged.name, 0o666 & ~_umask())   # readable by other users like a plain write (not 0600)
        try:
            os.link(staged.name, path)
        except FileExistsError:
            pass


def freeze_open_model(source, identity, open_ports, *, frozen=None, legacy=None):
    """Derive a canonical solver model or verify an existing reduction receipt."""
    source = Path(source)
    order = identity['port_order']
    content = source.read_bytes()
    source_sha = hashlib.sha256(content).hexdigest()
    if source_sha != identity['sha256']:
        raise ValueError('Passive Touchstone SHA-256 changed while deriving solver model')
    freqs, matrices = _read_ri(content, len(order))
    reduced = _reduce(matrices, order, open_ports)
    check, warning = _passivity(freqs, reduced)
    if warning and warning not in identity.setdefault('warnings', []):
        # kept out of the receipt: a receipt frozen before this check existed must still compare equal
        identity['warnings'].append(warning)
    opened = [pin for pin in order if pin in open_ports]
    kept = [pin for pin in order if pin not in open_ports]
    solver = source
    digest = source_sha
    if opened:
        content = _touchstone_bytes(freqs, reduced, (
            'Source SHA-256: ' + source_sha,
            'Open terminations: ' + ' '.join(opened),
            'Kept ports: ' + ' '.join(kept),
            'Formula: ' + OPEN_FORMULA,
        ))
        digest = hashlib.sha256(content).hexdigest()
        solver = source.with_name(f'{source.stem}.open-{digest[:16]}.s{len(kept)}p')
    receipt = {'source_sha256': source_sha, 'reduced_sha256': digest,
               'touchstone': str(solver), 'kept_ports': kept, 'eliminated_ports': opened,
               'formula': OPEN_FORMULA if opened else 'identity', 'passivity': check}
    if legacy and opened:
        # Accept the former input as a consistency check while using the canonical file for solving.
        legacy = Path(legacy).expanduser().resolve()
        if legacy.suffix.lower() != f'.s{len(kept)}p':
            raise ValueError('Reduced Touchstone port count differs from retained pins')
        old_freqs, old_matrices = read_ri(legacy, len(kept))
        if not (np.array_equal(freqs, old_freqs)
                and np.allclose(reduced, old_matrices, atol=2e-13, rtol=2e-13)):
            raise ValueError('Legacy reduced Touchstone differs from the open-port response')
    if frozen is not None and receipt != frozen:
        raise ValueError('Passive nport reduction receipt differs from the re-derived response')
    if opened and frozen is None and not solver.exists():
        _publish_model(solver, content)
    if not solver.is_file() or sha256(solver) != receipt['reduced_sha256']:
        raise ValueError('Reduced Touchstone missing or SHA-256 mismatch: ' + str(solver))
    return receipt


def write_open_model(interface, source, output):
    """Derive the legacy solver file for the interface's optional outputs."""
    identity = touchstone_identity(interface, source)
    points = interface['active']['connection_points'] + interface['top_assembly']['connection_points']
    open_ports = [row['name'] for row in points if row.get('optional')]
    freqs, matrices = open_response(source, identity['port_order'], open_ports)
    with output.open('xb') as stream:
        stream.write(_touchstone_bytes(freqs, matrices, ['Open terminations: ' + ' '.join(open_ports)]))


if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('interface', type=Path)
    parser.add_argument('source', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    write_open_model(read_json(args.interface), args.source, args.output)
