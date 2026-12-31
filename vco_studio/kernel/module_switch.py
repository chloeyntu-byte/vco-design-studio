"""Modules of a design that can be taken out or put in (docs/SCHEMATIC.md "Optional modules").

One switch per module, named as in ``packaged.json`` ``modules[].name``::

    launch project-edit P.json --set modules.C0=off --set modules.RTAIL_N=on --output Q.json

The circuit follows the switch, and with it the schematic, the Active / Passive split, the LVS source netlist and
``packaged.json``. The project key ``modules`` records only what differs from the structure's default, so switching a
module back removes the key and gives the original circuit. No key = the circuit as before.

What can be switched:

* the parts a structure pack declares in ``electrical.modules``: ``{"C0": {"can": ["remove"], "removed": "open",
  "with": ["C0B"]}}`` (``removed`` open: the nets stay, nothing is joined; ``with``: parts that go together);
* ``DECAP``, the supply decoupling;
* ``RTAIL_N`` / ``RTAIL_P``, the tail-resistor array (``electrical.tail_r``): the same as ``tail_r=on|off``, both sides
  together. Taken out, the core sources return to their rail;
* ``CGMSRC``, the supply decoupling beside the gm source: the same as ``layout.gm_src_decap``.
"""
from __future__ import annotations

import copy

KEY = 'modules'
DECAP = 'DECAP'
SOURCE_DECAP = 'CGMSRC'
TAIL = {'RTAIL_N': 'n', 'RTAIL_P': 'p'}
ON, OFF = 'on', 'off'
_WORDS = {'on': ON, 'true': ON, 'yes': ON, '1': ON, 'off': OFF, 'false': OFF, 'no': OFF, '0': OFF}


def state(value):
    """``on`` | ``off`` of a switch value (bool, 0 / 1 or the usual words)."""
    word = _WORDS.get(str(value).strip().lower())
    if word is None:
        raise ValueError('modules: a switch is on or off, got %r' % (value,))
    return word


def declared(family, variant):
    """The parts the structure pack lets a project take out: {name: {can, removed, with}}."""
    from .catalog import electrical
    return {name: dict({'can': ['remove'], 'removed': 'open', 'with': []}, **rec)
            for name, rec in electrical(family, variant)['modules'].items()}


def _family(project):
    return project.get('family'), project.get('variant')


def options(project):
    """Every switchable module of the project's structure: ``[{name, role, state, default, can, nets, removed, with}]``.
    ``nets``: {port: net} it connects to; ``removed``: ``open`` (its nets stay as they are) or {net: where it goes}."""
    from . import fabrication, tailres
    from .catalog import get_variant
    family, variant = _family(project)
    given = {name: state(value) for name, value in (project.get(KEY) or {}).items()}
    graph = get_variant(family, variant)['graph']
    nodes = {inst['name']: inst.get('nodes', {}) for inst in graph['instances']}
    out = []

    def add(name, role, now, default, can, nets, removed, together=()):
        out.append({'name': name, 'role': role, 'state': now, 'default': default, 'can': list(can), 'nets': nets,
                    'removed': removed, 'with': list(together)})
    partners = {}
    parts = declared(family, variant)
    for name, rec in parts.items():
        for other in rec['with']:
            partners[other] = name
    for name, rec in parts.items():
        group = [name] + list(rec['with'])
        for member in group:
            add(member, 'fixed_cap', given.get(name, ON), ON, rec['can'], _nets(project, nodes[member]), rec['removed'],
                [m for m in group if m != member])
    attach, _ = tailres.attachment(family, variant)
    names = [name for name, side in TAIL.items() if side in (attach or ())]
    for name in names:
        rec = tailres.sides(family, variant)[TAIL[name]]
        net, rail = rec.get('net', tailres.NETS[TAIL[name]]), 'VSS' if TAIL[name] == 'n' else 'VDD'
        add(name, 'tail_r', ON if project.get('tail_r') else OFF, OFF, ['add', 'remove'], {'S': net, 'R': rail},
            {net: rail}, [n for n in names if n != name])
    count = ((project.get('layout') or {}).get('decap') or {}).get('count')
    add(DECAP, 'decap', OFF if count == 0 else given.get(DECAP, ON), ON, ['remove'], {'VDD': 'VDD', 'VSS': 'VSS'}, 'open')
    if family in fabrication.GM_SRC_DECAP_FAMILIES:
        add(SOURCE_DECAP, 'decap', ON if (project.get('layout') or {}).get('gm_src_decap') else OFF, OFF,
            ['add', 'remove'], {'p': 'VDD', 'n': 'VSS'}, 'open')
    return out


def _nets(project, nodes):
    from . import naming
    if naming.version(project) != 'v2':
        return dict(nodes)
    return {port: naming.node_path(net, *_family(project)) for port, net in nodes.items()}


def _option(project, name):
    known = {row['name']: row for row in options(project)}
    if name not in known:
        raise ValueError('modules.%s: not a module that can be switched in %s/%s; it has %s'
                         % ((name,) + _family(project) + (', '.join(sorted(known)) or 'none',)))
    return known[name]


def set_module(project, name, value):
    """Switch one module of a project (in place) and return the project."""
    want = state(value)
    row = _option(project, name)
    layout = project.get('layout') if isinstance(project.get('layout'), dict) else None
    if name in TAIL:
        from . import tailres
        if want != row['state']:
            tailres.set_option(project, want)
    elif name == SOURCE_DECAP:
        if want == ON:
            if row['state'] == OFF:
                project['layout'] = dict(layout or {}, gm_src_decap=True)
        elif layout:
            layout.pop('gm_src_decap', None)
    else:
        if name == DECAP and want == ON and layout and (layout.get('decap') or {}).get('count') == 0:
            layout['decap'].pop('count')
            if not layout['decap']:
                layout.pop('decap')
        # one entry for parts that go together: the declared one
        parts = declared(*_family(project))
        key = name if name in parts or name == DECAP else next(k for k, rec in parts.items() if name in rec['with'])
        current = {k: v for k, v in (project.get(KEY) or {}).items() if k not in [name, key]}
        if want == OFF:
            current[key] = OFF
        project[KEY] = current
    if layout is not None and not project.get('layout'):
        project.pop('layout', None)
    if not project.get(KEY):
        project.pop(KEY, None)
    return project


def expand(project):
    """The project with its ``modules`` key checked and in its short form: a switch written by hand for a module that has
    its own key (``RTAIL_N``, ``CGMSRC``) becomes that key. The project itself is not changed; without the key it is
    returned as it is."""
    if KEY not in project:
        return project
    value = project[KEY]
    if value is not None and not isinstance(value, dict):
        raise ValueError('modules must be an object {"C0": "off"}, got %r' % (value,))
    out = copy.deepcopy({k: v for k, v in project.items() if k != KEY})
    switches = [(name, state(v)) for name, v in (value or {}).items()]
    for name, want in switches:
        partners = _option(out, name)['with']
        if any(other in partners and other_want != want for other, other_want in switches):
            raise ValueError('modules: %s and %s go together' % (name, ', '.join(partners)))
        set_module(out, name, want)
    return out


def is_off(project, name):
    return name in (project.get(KEY) or {}) and state(project[KEY][name]) == OFF


def remove(graph, project):
    """Take the fixed capacitors that are off out of the electrical graph (in place)."""
    parts = declared(*_family(project)) if project.get(KEY) else {}
    gone = [member for name, rec in parts.items() if is_off(project, name) for member in [name] + list(rec['with'])]
    if gone:
        graph['instances'] = [inst for inst in graph['instances'] if inst['name'] not in gone]
        graph['notes'].append('Taken out by the project: ' + ', '.join(sorted(gone)))
