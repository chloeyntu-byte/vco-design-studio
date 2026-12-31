"""Capacitance between the coil legs and the metal of Active_TOP under them, added to a post-layout netlist
(``native netlist-post --leg-caps FILE``).

The extraction of the Active cell does not see the legs and the EM model does not see the Active metal. The layout generator
takes the difference of two extractions (``vco.layout.leg_over_active.v1``). Only ``by_contact`` is used: ``{contact:
{net: F}}`` with the contact names of Passive_TOP. ``ground`` is a correction of the leg-to-substrate capacitance the EM
model already has, so it may be negative and is added as it is.

The file belongs to one layout: its ``identity`` is compared with the interface of the run (the extraction it comes from is
not the one of the netlist, so no DSPF hash can be)."""
import json
import math
import re
from pathlib import Path

from .common import sha256

SCHEMA = 'vco.layout.leg_over_active.v1'
GROUND = 'ground'
SUBSTRATE = 'VSS'                 # the substrate net of the Active cell
PREFIX = 'CLEG_'
_TOKEN = re.compile(r'(?:\\.|[^\s()\\=])+')


def load(path):
    """The checked file: {'path', 'sha256', 'by_contact', 'identity'}; ValueError when it is not one."""
    path = Path(path).resolve()
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise ValueError('leg capacitance file cannot be read: %s (%s)' % (path, exc)) from exc
    if not isinstance(doc, dict) or doc.get('schema') != SCHEMA:
        raise ValueError('%s is not a %s file' % (path, SCHEMA))
    rows = doc.get('by_contact')
    if not isinstance(rows, dict) or not rows or not all(isinstance(r, dict) for r in rows.values()):
        raise ValueError('%s: by_contact must map every contact to {net: F}' % path)
    for contact, row in rows.items():
        for net, value in row.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError('%s: by_contact.%s.%s is not a capacitance' % (path, contact, net))
            if value < 0 and net != GROUND:
                raise ValueError('%s: by_contact.%s.%s is negative; only %s may be' % (path, contact, net, GROUND))
    return {'path': str(path), 'sha256': sha256(path), 'by_contact': rows, 'identity': doc.get('identity') or {}}


def check(given, interface):
    """ValueError unless the file was made from the layout of ``interface``. Returns what was compared."""
    identity, active = given['identity'], interface.get('active') or {}
    compared, wrong = {}, []
    for name, key in (('active_geometry_hash', 'geometry_hash'), ('active_hash', 'hash')):
        if identity.get(name) and active.get(key):
            compared[name] = identity[name]
            if identity[name] != active[key]:
                wrong.append('Active_TOP %s: %s in the file, %s in the interface' % (key, identity[name][:16], active[key][:16]))
            break
    else:
        raise ValueError('%s does not say which layout it belongs to (identity.active_geometry_hash or identity.active_hash): '
                         'write it again with the current layout generator' % given['path'])
    drawn = {m['name']: m.get('geometry_hash') for m in (interface.get('passive') or {}).get('magnets') or []}
    legs = identity.get('magnet_geometry_hash') or {}
    for name, value in sorted(legs.items()):
        if drawn.get(name) != value:
            wrong.append('magnet %s: %s in the file, %s in the interface' % (name, str(value)[:16], str(drawn.get(name))[:16]))
    if legs:
        compared['magnet_geometry_hash'] = dict(legs)
    if wrong:
        raise ValueError('the leg capacitances %s are of another layout (%s)' % (given['path'], '; '.join(wrong)))
    return compared


def _nodes(cell):
    return {token for row in cell for token in _TOKEN.findall(row.replace('\\\n', ' '))}


def _node(net, nodes):
    """The node of the extracted cell that stands for a net: hierarchy ``/`` is ``_`` there, a bus member ``MAIN\\<3\\>``."""
    flat = net.replace('/', '_')
    for name in (flat, re.sub(r'([<>])', r'\\\1', flat)):
        if name in nodes:
            return name
    parts = sorted((int(n[len(flat) + 1:]), n) for n in nodes if n.startswith(flat + '_') and n[len(flat) + 1:].isdigit())
    return parts[0][1] if parts else None


def tied(cells, top, active):
    """{port of another cell: port of ``active``} for the ports on the same net of the top level: a supply lead of a coil
    (``VDD__N``) is no pin of Active_TOP, its net is."""
    headers = {row[1]: row[2:] for row in (_TOKEN.findall(c[0].replace('\\\n', ' ')) for c in cells) if len(row) > 1}
    used = []
    for row in top:
        words = _TOKEN.findall(row.replace('\\\n', ' '))
        if len(words) > 2 and words[-1] in headers and len(headers[words[-1]]) == len(words) - 2:
            used.append((words[-1], dict(zip(headers[words[-1]], words[1:-1]))))
    own = {net: port for cell, nodes in used if cell == active for port, net in nodes.items()}
    return {port: own[net] for cell, nodes in used if cell != active for port, net in nodes.items() if net in own}


def add(cell, given, same=None):
    """``cell`` (statements of the Active subcircuit, the first its header, the last its ends) with one capacitor per entry, and
    the record for post.json. ``same``: ``tied()``, for a contact that is no port of the cell. ValueError names every contact and
    net the cell does not have."""
    ports = set(_TOKEN.findall(cell[0].replace('\\\n', ' '))[2:])
    nodes, rows, missing, total = _nodes(cell), [], [], 0.0
    if SUBSTRATE not in ports:
        missing.append(SUBSTRATE + ' (substrate)')
    for contact in sorted(given['by_contact']):
        port = contact if contact in ports else (same or {}).get(contact)
        if port not in ports:
            missing.append(contact)
            continue
        for net, value in sorted(given['by_contact'][contact].items()):
            node = SUBSTRATE if net == GROUND else _node(net, nodes)
            if node is None:
                missing.append('%s (at %s)' % (net, contact))
                continue
            total += value
            if node == port:
                continue              # both ends on the supply the lead belongs to
            rows.append('    %s%d (%s %s) capacitor c=%.9g' % (PREFIX, len(rows) + 1, port, node, value))
    if missing:
        raise ValueError('the leg capacitances %s name contacts or nets the extracted Active cell does not have: %s'
                         % (given['path'], ', '.join(missing)))
    if any(n.startswith(PREFIX) for n in nodes):
        raise ValueError('the extracted Active cell already has elements named %s*' % PREFIX)
    return cell[:-1] + rows + cell[-1:], {'file': given['path'], 'sha256': given['sha256'], 'capacitors': len(rows), 'total_f': total,
                                          'contacts': len(given['by_contact'])}
