"""The file ``ic.layout_context.v1``: the one place that reads and writes it and names its fields (docs/MEASURE.md).

    schema, structure, pdk, design {design_id, layout_id, graph_hash}
    elements[]   the parasitic elements (elements.py), from the annotation of the extraction; only the node names of the
                 contacts are turned into the names of the schematic
    includes[]   what the values already contain (``contact_gate``), passed through
    tank         {f_hz, taps[{net, slot, bit}], l_diff_h}: the inductance between the points the inductor is contacted at
    from {name: {file, sha256}}   what the table was made from, plus ``elements`` (the table itself) and ``passive_nport``
    notes[]

Every other field of the table (``source``, ``ground``, ``cell``, ``width_forms``, ``fits``, ``warnings``) is kept."""
from __future__ import annotations

from pathlib import Path

from ..kernel.common import read_json, write_json
from .elements import SCHEMA
KIND = 'layout_context'
KIND_MEANING = 'extracted parasitics as elements, each fixed or a function of a device size (ic.layout_context.v1)'


def read_table(path):
    """The document of an element table: an object with ``elements``; ValueError otherwise."""
    try:
        doc = read_json(path)
    except (OSError, ValueError) as exc:
        raise ValueError('%s cannot be read: %s' % (path, exc)) from exc
    if not isinstance(doc, dict) or not isinstance(doc.get('elements'), list) or not doc['elements']:
        raise ValueError('%s holds no element table (elements[])' % path)
    if doc.get('schema', SCHEMA) != SCHEMA:
        raise ValueError('%s: schema %r, not %s' % (path, doc['schema'], SCHEMA))
    return doc


def tap(net, slot, bit=None):
    """A row of ``tank.taps``."""
    return dict({'net': net, 'slot': slot}, **({'bit': bit} if bit is not None else {}))


def tank(f_hz, taps, l_diff_h):
    return {'f_hz': float(f_hz), 'taps': taps, 'l_diff_h': [[float('%.6g' % x) for x in row] for row in l_diff_h]}


def document(table, *, elements, structure, pdk, design, tank_section, sources, notes):
    """The table with the identity of the design, the inductance and the record of where it came from (``sources``:
    {name: {file, sha256}}, added to the ``from`` of the table)."""
    given = table.get('from') or {}
    if not isinstance(given, dict):
        raise ValueError('from of the element table must be an object {name: {file, sha256}}')
    return dict(table, schema=SCHEMA, structure=structure, pdk=pdk, design=design, elements=elements, tank=tank_section,
                includes=list(table.get('includes') or []), notes=list(table.get('notes') or []) + notes,
                **{'from': dict(given, **sources)})


def write(path, doc):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, doc)
    return str(path)
