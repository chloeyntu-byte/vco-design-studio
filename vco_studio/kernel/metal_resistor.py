"""A resistor of a few ohm as one metal strip (docs/NEW_PDK.md "Metal resistor").

A resistor of the core whose value is part of the circuit (a template device with ``r_ohm``, such as the 10 ohm between
the two coil taps of a dual core) needs tens of parallel strips in a poly resistor. A PDK that has metal resistors names
one in its binding, as a role entry like those of ``roles``::

    "metal_resistor": {"library": ..., "cell": ..., "model": ..., "resistance_model": {...}, "limits": {...}}

The project key ``metal_resistor`` (true / false) says whether this design uses it. No key means off (every project
written before the key existed), and so does a binding without the entry: nothing changes then. When on, the entry is the
resistor of the module ``fixed`` (modules.py), unless the binding already states one there."""
from __future__ import annotations

KEY = 'metal_resistor'


def available(binding):
    entry = binding.get(KEY) if isinstance(binding, dict) else None
    return isinstance(entry, dict) and bool(entry.get('model'))


def chosen(project):
    """The project's choice: True, False, or None when it states none (off)."""
    value = project.get(KEY)
    if value is not None and not isinstance(value, bool):
        raise ValueError('%s is true or false, not %r' % (KEY, value))
    return value


def used_by(graph):
    """Does the circuit have a top-level resistor stated by its value?"""
    return any(inst.get('role') == 'res' and not inst.get('ideal') and inst.get('r_ohm') is not None
               for inst in graph.get('instances', []))


def resolve_binding(project, binding):
    """The binding of a resolved project: the metal resistor on the slot ``res`` of the module ``fixed``."""
    if not chosen(project) or not available(binding):
        return binding
    roles = dict(binding.get('module_roles') or {})
    fixed = dict(roles.get('fixed') or {})
    if fixed.get('res'):
        return binding
    fixed['res'] = dict(binding[KEY])
    roles['fixed'] = fixed
    return dict(binding, module_roles=roles)
