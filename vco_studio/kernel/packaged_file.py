"""``packaged.json``: the packaged graph of a generated design as a file (schema ``ds.packaged.v1``).

The external layout tool reads this file instead of importing the Studio's schematic packaging. It holds the packaged
hierarchy in the design's naming, its module table and names table, the Active_TOP / Passive_TOP split view with the
split interface naming (connection points, Passive ports, feeds), the control word mapping, and the circuit facts and
slots of the design (design_facts). With naming v2 it also holds the naming v1 view of the same design. Nothing here is hashed into a design identity; ``graph_hash`` ties the
file to its design. Field reference: docs/INTERFACE_V1.md "Packaged graph".
"""
from __future__ import annotations

import json
from pathlib import Path

SCHEMA = 'ds.packaged.v1'
FILENAME = 'packaged.json'


def _read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def _view(prep):
    return {'packaged': prep['packaged'], 'modules': prep['spec'].get('modules', []), 'names': prep['names'],
            'equivalent': bool(prep['equivalence'].get('equivalent'))}


def _nodes(packaged, suffix):
    """{(instance, terminal): net} of one cell of a packaged graph."""
    sub = next(s for s in packaged['subcircuits'] if s['name'] == suffix)
    return {(i['name'], term): net for i in sub['instances'] for term, net in i['nodes'].items()}


def native_nets(split_graph, graph, binding, project, cell, interface=None):
    """{instance path: {net of the split view: [nets of the native schematic]}} for the nets the native export renames.

    The split view describes the LVS source: a winding of Passive_TOP sits on its logical net (SN), next to the contact
    nets of the Passive pins (SN__GM, SN__AUX). The native schematic has no such net: it puts each winding leg on one
    contact net and joins the other contacts to it with ideal shorts. Two legs of one net can give two native nets; a
    centre tap without a pin has none (empty list)."""
    from .hierarchy import PASSIVE_INST, PASSIVE_SUFFIX
    from .schematic import prepare
    how = {'split_interface': interface} if (interface or {}).get('top_assembly') else {'logical_split_cell': cell}
    native = _nodes(prepare(project['family'], project['variant'], graph=graph, binding=binding, **how)['packaged'],
                    PASSIVE_SUFFIX)
    out = {}
    for pin, net in _nodes(split_graph, PASSIVE_SUFFIX).items():
        out.setdefault(net, set()).update({native[pin]} if pin in native else ())
    return {PASSIVE_INST: {net: sorted(names) for net, names in sorted(out.items()) if names != {net}}}


def _split(prep, graph, binding, project, cell, interface):
    from . import split_schematic
    from .lvs_cdl import split_view
    if not split_schematic.supports_split(graph):
        return {'status': 'unsupported',
                'reason': 'The structure has no Active_TOP / Passive_TOP split (naming v2 with magnets and a split-capable pack).'}
    pk, split, names, built = split_view(prep, graph, binding, project, cell, interface)
    try:
        native = {'native_nets': native_nets(pk, graph, binding, project, cell, interface)}
    except (ValueError, KeyError) as exc:       # an interface the native export would refuse; the split view stands
        native = {'native_nets': None, 'native_nets_reason': '%s: %s' % (type(exc).__name__, exc)}
    return {'status': 'ok', 'source': 'interface' if interface else 'logical', 'packaged': pk, 'names': names, **native,
            'cells': built['hierarchy'], 'active_ports': split['active'], 'passive_ports': split['passive'],
            'contacts': split['contacts'], 'outputs': split['outputs'], 'feeds': split['feeds'],
            **({'joined': split['joined']} if split.get('joined') else {}), 'port_points': split['port_points'], 'control_ports': split['control_ports']}


def build(graph, binding, project, cell='VCO_DUT', interface=None, graph_hash=None):
    """The ds.packaged.v1 document of one design (graph / binding / project as written to the generated directory).

    ``interface``: an optional vco.interface.v1 document whose magnet roles and shields shape the split view."""
    from . import design_facts, magnetics, module_switch, naming, tailres
    from .common import electrical_hash
    from .schematic import prepare
    from .schematic_bus import control_ports, member_aliases
    from .site import version
    family, variant = project['family'], project['variant']
    prep = prepare(family, variant, graph=graph, binding=binding)
    if not prep['equivalence'].get('equivalent'):
        raise ValueError('packaged hierarchy is not equivalent to the graph: ' + json.dumps(prep['equivalence'])[:300])
    doc = {'schema': SCHEMA, 'producer': {'tool': 'ds', 'version': version()}, 'block': 'vco',
           'family': family, 'variant': variant, 'naming': naming.version(graph), 'cell': cell,
           'graph_hash': graph_hash or electrical_hash(graph),
           'control_ports': control_ports(graph), 'control_bit_aliases': member_aliases(graph)}
    doc.update(_view(prep))
    try:
        doc['split'] = _split(prep, graph, binding, project, cell, interface)
    except ValueError as exc:
        doc['split'] = {'status': 'error', 'reason': str(exc)}
    design_facts.add(doc, project, graph, binding)
    if doc['split']['status'] == 'ok':
        doc['split']['magnet_dots'] = magnetics.magnet_dots(graph, doc['modules'])
    present = {row['name'] for row in doc['modules']}       # without fabrication rules there is no DECAP, for example
    doc['module_options'] = [dict(row, state='on' if row['name'] in present else 'off')
                             for row in module_switch.options(project)]
    arrays = tailres.layout_facts(graph, binding, doc['control_bit_aliases'])
    if arrays:
        doc['tail_arrays'] = arrays
    doc['views'] = {}
    if doc['naming'] == 'v2':
        v1 = naming.unrename_graph(graph, family, variant)
        doc['views']['v1'] = _view(prepare(family, variant, graph=v1, binding=binding))
    return doc


def from_generated(generated, cell='VCO_DUT', interface=None):
    """The document of a generated design directory (graph.json, binding.json, project.json, manifest.json)."""
    g = Path(generated)
    manifest = _read(g / 'manifest.json') if (g / 'manifest.json').is_file() else {}
    if isinstance(interface, (str, Path)):
        interface = _read(interface)
    return build(_read(g / 'graph.json'), _read(g / 'binding.json'), _read(g / 'project.json'), cell=cell,
                 interface=interface, graph_hash=manifest.get('graph_hash'))


def write(generated, out, cell='VCO_DUT', interface=None):
    """Write the document of a generated design to ``out``; returns {'path', 'sha256', 'split'}."""
    from .common import sha256, write_json
    doc = from_generated(generated, cell=cell, interface=interface)
    write_json(out, doc)
    return {'path': str(out), 'sha256': sha256(out), 'split': doc['split']['status'], 'graph_hash': doc['graph_hash']}
