"""PDK device selection for the bank MSW.

Three choices (project ``switch_device``):

* ``nmos`` (default): the binding's ``nmos`` role;
* ``switch_lvt``: a dedicated low-Vt switch role the binding declares itself as ``bank_switch_role`` (a role entry like
  ``roles.nmos``; optional ``grid`` for the fabrication grid and ``junction`` {end_m, spacing_m} for macro CDF geometry);
* ``rf_lvt_constructed``: a binding ``bank_switch`` block naming a program-built model file (historical projects).
"""
import copy
import re
from pathlib import Path

from .common import ROOT, read_json

ROLE = 'bank_switch_lvt'
MODEL = 'switch_lvt'
RF = 'nmos'
LEGACY = 'rf_lvt_constructed'
LEGACY_SCHEMA = 'vco.project.v1'
PROJECT_SCHEMA = 'vco.project.v2'
DEVICES = (RF, MODEL, LEGACY)


def _site_aliases():
    """Site key ``switch_device_aliases`` {stored name: nmos|switch_lvt|...}: names older projects stored."""
    try:
        from .site import load
        return dict(load().get('switch_device_aliases') or {})
    except Exception:  # noqa: BLE001
        return {}


def project_default(binding):
    """switch_device of a new project: switch_lvt when the binding's bank_switch_role says ``default: true``."""
    role = binding.get('bank_switch_role') if isinstance(binding, dict) else None
    return MODEL if supports_logic_lvt(binding) and isinstance(role, dict) and role.get('default') else RF


def selection(project):
    device = project.get('switch_device')
    if device is not None and device not in DEVICES:
        device = _site_aliases().get(device, device)
    if 'switch_device' not in project and project.get('schema') == PROJECT_SCHEMA:
        return RF
    if device is None and project.get('schema') in (None, LEGACY_SCHEMA):
        return None
    if device not in DEVICES:
        raise ValueError('switch_device must be one of %s, got %r' % (', '.join(DEVICES), device))
    return device


def supports_logic_lvt(binding):
    """Does the binding declare a dedicated low-Vt bank switch role (``bank_switch_role``)?"""
    return isinstance(binding, dict) and isinstance(binding.get('bank_switch_role'), dict) \
        and bool(binding.get('fabrication'))


def resolve(project, binding):
    device = selection(project)
    if device is None:
        return binding
    if device == LEGACY:
        if not binding.get('bank_switch'):
            raise ValueError('switch_device=rf_lvt_constructed requires a historical RF-LVT binding')
        return binding
    if device == MODEL and not supports_logic_lvt(binding):
        lacks = ' and '.join(k for k in ('bank_switch_role', 'fabrication') if not binding.get(k))
        raise ValueError(
            'switch_device=%s needs a PDK binding with %s; the binding of this project has none, it may be an older copy '
            'stored in the project. Load the PDK again: in the window, Device binding > Registered PDK > Load, then save '
            'the project; in the project JSON, set "binding" to the registered PDK id (launch pdk list). With '
            'switch_device=%s the bank switch is the regular NMOS, which changes the circuit' % (MODEL, lacks, RF))
    out = copy.deepcopy(binding)
    legacy = out.pop('bank_switch', None) or {}
    legacy_name = Path(legacy.get('include', '')).name
    out['model_includes'] = [row for row in out.get('model_includes', [])
                             if Path(row['path']).name != legacy_name
                             and not Path(row['path']).name.endswith('_rf_lvt.scs')]
    if device == RF:
        out.get('roles', {}).pop(ROLE, None)
        (out.get('fabrication') or {}).get('grid', {}).pop(ROLE, None)
        return out
    data = copy.deepcopy(binding['bank_switch_role'])
    data.pop('default', None)
    grid = data.pop('grid', None)
    out['roles'][ROLE] = data
    if grid is not None:
        out['fabrication'].setdefault('grid', {})[ROLE] = grid
    return out


def select(project, graphs, migration):
    model = selection(project)
    if model != MODEL:
        return
    for graph in graphs:
        if not graph['name'].startswith('CT_R3U_'):
            continue
        for inst in graph['instances']:
            if inst['role'] != 'nmos' or inst.get('ideal') or inst.get('binding_role'):
                continue
            inst['binding_role'] = ROLE
            inst['target_model'] = model
            inst.pop('model_override', None)
            migration.append({
                'instance': graph['name'] + '/' + inst['name'],
                'policy': 'foundry_bank_switch', 'from_model': inst.get('source_model'), 'to_model': model,
            })


def add_cdf_geometry(graph, binding=None):
    """Fill a switch macro's explicit junction and layout-dependent parameters after snapping geometry, from the
    switch role's ``junction`` {end_m, spacing_m} (bank_switch_role); nothing without it."""
    junction = (((binding or {}).get('roles') or {}).get(ROLE) or {}).get('junction') if isinstance(binding, dict) else None
    if not junction:
        return
    end, spacing = float(junction['end_m']), float(junction['spacing_m'])
    for cell in graph.get('subcircuits', []):
        for inst in cell['instances']:
            if inst.get('binding_role') != ROLE:
                continue
            p = inst['parameters']
            # the binding's junction geometry, WPE off. The width in the junction equations is per finger.
            w, nf = p['w'], int(p['nf'])
            source_inner = (nf - 1) // 2
            drain_inner = nf // 2
            source_edges = 2 if nf % 2 == 0 else 1
            drain_edges = 2 - source_edges
            p.update(sa=end, sb=end, sd=spacing, sca=0, scb=0, scc=0)
            for suffix, inner, edges in (('s', source_inner, source_edges), ('d', drain_inner, drain_edges)):
                depth = inner * spacing + edges * end
                p['a' + suffix] = w * depth
                p['p' + suffix] = 2 * (depth + (inner + edges) * w)
                p['nr' + suffix] = spacing / (2 * nf * w)


def netlist_parameters(inst, b=None, values=None):
    """Spectre instance values of a device (canonical names): the bank switch macro's total width, or the derived
    totals of a role that netlists one (pdkparams.derived_values). ``values`` replaces the instance parameters (the
    CDF readback of a native export)."""
    p = inst.get('parameters', {}) if values is None else values
    if inst.get('binding_role') != ROLE:
        if b and b.get('derived_parameters'):
            from .pdkparams import derived_values
            return derived_values(b, p)
        return p
    values = {key: value for key, value in p.items() if key != 'w'}
    values['total_w'] = p['w'] * p['nf']
    return values


def cdl_parameters(inst):
    """Values of the CDL line. ``total_m`` (fingers x multiplier) is there for every MOS: a master that writes one
    finger's width with that multiplier may serve any module, not only the bank switches."""
    p = inst['parameters']
    if 'total_m' in p or 'nf' not in p or 'm' not in p:
        return p
    return dict(p, total_m=p['nf'] * p['m'])
