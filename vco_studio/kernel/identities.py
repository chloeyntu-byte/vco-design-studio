"""Identity of a realized design and compatibility with saved generated artifacts.

Path independence (docs/NEW_PDK.md "Model identity"): the current form of ``binding_identity``,
``physical_identity`` and the manifest ``binding_hash`` contains no file system path. ``portable_view`` replaces
every model include by its logical reference (``include.id``, ``core:data/pdk_models/<file>`` for a program model,
else the file name) and section, and drops host fields (workspace, cds_lib, runtime profile, provenance, notes, the
``pdk`` registry block); ``physical_identity`` and ``binding_hash`` add each model file's content SHA-256 by reference.
Identities stored in the earlier path forms are still accepted (``graph_hashes``, ``matches_physical``).

Model closure: ``physical_identity`` and ``binding_hash`` of a new design also carry the
transitive include closure of the listed model files (``modeldeps.closure``: files a listed file+section includes,
by path relative to the listed file and content SHA-256), recorded in the manifest as ``model_closure``. Three
stored forms are accepted by ``matches_physical``: the path form, the first path-free form
(listed files only) and the closure form. ``binding_identity`` / ``graph_hash`` carry no
model content and are unchanged.
"""

import hashlib
import json
from pathlib import Path, PurePosixPath

from .common import electrical_hash, legacy_electrical_hash, read_json, sha256
from .fabrication import identity_view
from .prelayout import strip

# binding fields that describe the host or the record, not the realized devices
_HOST_FIELDS = {'workspace', 'cds_lib', 'profile', 'identity', 'pdk', 'limits_source', 'provenance', 'qualification',
                'status', 'unresolved', 'name', 'technology', 'cdf_limits'}
_ROLE_HOST_FIELDS = {'provenance', 'note', 'notes', 'source',
                     'oppoint_device', 'cdf_value'}


def _is_program_model(path):
    parts = PurePosixPath(str(path).replace('\\', '/')).parts
    return len(parts) >= 2 and parts[-3:-1] == ('data', 'pdk_models') or str(path).startswith('core:data/pdk_models/')


def model_ref(path, include=None):
    """Logical reference of a model file: include['id'] when the binding names it, ``core:data/pdk_models/<file>``
    for a program model, else the file name (the root it lives under is not identity)."""
    if include and include.get('id'):
        return str(include['id'])
    name = PurePosixPath(str(path).replace('\\', '/')).name
    return 'core:data/pdk_models/' + name if _is_program_model(path) else name


def _strip_notes(obj):
    if isinstance(obj, dict):
        return {k: _strip_notes(v) for k, v in obj.items()
                if not (k == 'note' or k == 'notes' or k.endswith('_note') or k == 'source' or k == 'provenance')}
    if isinstance(obj, list):
        return [_strip_notes(v) for v in obj]
    return obj


def portable_view(binding):
    """The binding without paths and host fields: what a realized design depends on (current identity form)."""
    if not isinstance(binding, dict):
        return binding
    # module_roles (modules.py) is not identity by itself: the devices it realizes enter as their derived roles
    # ('<role>@<module>') in roles, so a module entry that changes nothing changes no identity. The same for
    # pre_layout_models (prelayout.py): a design that uses it has its file in model_includes; and for metal_resistor,
    # whose device enters as the derived role of the resistor that uses it
    out = {k: v for k, v in binding.items() if k not in _HOST_FIELDS and k not in ('module_roles', 'layout', 'pre_layout_models',
                                                                        'metal_resistor')}
    out['model_includes'] = [{'model': model_ref(i.get('path'), i), 'section': i.get('section')}
                             for i in binding.get('model_includes') or []]
    if isinstance(binding.get('roles'), dict):
        out['roles'] = {r: ({k: v for k, v in b.items() if k not in _ROLE_HOST_FIELDS} if isinstance(b, dict) else b)
                        for r, b in binding['roles'].items()}
    sw = binding.get('bank_switch')
    if isinstance(sw, dict) and sw.get('include'):
        out['bank_switch'] = dict(sw, include=model_ref(sw['include']))
    return _strip_notes(out)


def model_identity(binding, model_files):
    """Ordered [{model, sha256}] of the model files ({path: sha256}) by logical reference (sections are in the
    binding view)."""
    refs = {}
    for inc in (binding or {}).get('model_includes') or [] if isinstance(binding, dict) else []:
        refs.setdefault(str(inc.get('path')), model_ref(inc.get('path'), inc))
    rows = {}
    for path, digest in (model_files or {}).items():
        ref = refs.get(str(path))
        if ref is None:
            ref = next((r for p, r in refs.items() if PurePosixPath(p).name == PurePosixPath(str(path)).name), None)
        rows[ref or model_ref(path)] = digest
    return [{'model': k, 'sha256': rows[k]} for k in sorted(rows)]


def binding_hash(binding, model_files, closure=None):
    """Manifest binding_hash: the portable binding view and the content of its model files (``closure``: the
    transitive include closure, modeldeps.closure; None gives the first path-free form)."""
    data = {'binding': portable_view(binding), 'models': model_identity(binding, model_files)}
    if closure is not None:
        data['model_closure'] = closure
    return electrical_hash(data)


def _without_registry(binding):
    # the registry block (pdkreg) is never identity, in any form
    return {k: v for k, v in binding.items() if k != 'pdk'} if isinstance(binding, dict) and 'pdk' in binding else binding

# Solver/validation constraints used to choose resistor geometry. The realized
# L, W, m and model coefficients remain part of the identity.
_RPO_RULES = {'rpo_min_area_m2', 'rpo_width_extension_m'}
_RESISTOR_FIT_RULES = _RPO_RULES | {'squares', 'grid_m'}


def _binding_without_fit_rules(binding, fields):
    roles = binding.get('roles', {})
    role = roles.get('res') or {}
    model = role.get('resistance_model') or {}
    if fields.isdisjoint(model):
        return binding
    return dict(binding, roles=dict(roles, res=dict(
        role, resistance_model={k: v for k, v in model.items() if k not in fields})),
    )


def binding_view(binding, graph):
    """Hash the binding of the realized devices, omitting upstream fit inputs."""
    view = _binding_without_fit_rules(binding, _RESISTOR_FIT_RULES)
    view = {k: v for k, v in view.items() if k != 'vdd_design'}
    fab = view.get('fabrication') or {}
    fixed = fab.get('fixed_cap') or {}
    if fixed.get('unified_mimflag') == 1:
        # Built-in density rollout. Keep the rule if layout still has an ideal
        # cap to realize, or a MIM whose effective flag differs from the rule.
        caps = (i for sub in [graph, *graph.get('subcircuits', ())]
                for i in sub['instances'] if i['role'] == 'cap')
        if all(not i.get('ideal') and i['parameters'].get('mimflag', 3) == 1
               for i in caps if i.get('ideal') or 'l' in i['parameters']):
            view['fabrication'] = dict(fab, fixed_cap={
                k: v for k, v in fixed.items() if k != 'unified_mimflag'})
    return view


def binding_identity(binding, graph):
    """graph['binding_identity']: the portable view (no paths) of the binding of the realized devices. The circuit is the
    same with and without the PDK's pre-layout model options: their file is no part of it (physical_identity has it)."""
    return electrical_hash(portable_view(binding_view(identity_view(_without_registry(strip(binding)), graph), graph)))


def path_binding_identity(binding, graph):
    """The earlier path form (absolute model paths and host fields included): accepted, never written."""
    return electrical_hash(binding_view(identity_view(_without_registry(binding), graph), graph))


def _legacy_bindings(binding):
    # The stored binding can include the legacy resistor binding fields even when a matching
    # saved interface/result was made before refresh_binding added those fields.
    yield binding
    without_rpo = _binding_without_fit_rules(binding, _RPO_RULES)
    if without_rpo is not binding:
        yield without_rpo


def _before_fabrication_receipts(graph):
    # older projects could carry a netlist-only binding and a default
    # replicate bank. The later generator records these two decisions even
    # though it neither expands the bank nor fabricates any device.
    fab = graph.get('fabrication') or {}
    banks = graph.get('bank_style') or {}
    if (graph.get('schema') == 'vco.graph.v1'
            and set(fab) == {'schema', 'options', 'status', 'reason'}
            and fab['status'] == 'skipped'
            and fab['options'] == {'snap_grid': True, 'fixed_caps': 'pdk'}
            and banks and all(entry == {'style': 'replicate'} for entry in banks.values())):
        return {k: v for k, v in graph.items() if k not in ('bank_style', 'fabrication')}
    return None


def _before_resistor_targets(graph):
    # Older graphs stored a template resistor stated by value as an ideal `resistor`. It is now the PDK resistor with
    # its nominal `r_ohm`; a binding without that resistor still netlists the same ideal value (target_model 'resistor',
    # r = r_ohm): same netlist, older graph form.
    changed = []

    def old(inst):
        if (inst.get('role') == 'res' and inst.get('target_model') == 'resistor' and inst.get('r_ohm') is not None
                and inst.get('parameters') == {'r': inst['r_ohm']}):
            changed.append((inst['name'], inst.get('source_model')))
            out = {k: v for k, v in inst.items() if k not in ('r_ohm', 'note', 'target_model')}
            out.update(source_model='resistor', ideal=True)
            return out
        return inst
    out = dict(graph, instances=[old(i) for i in graph['instances']],
               subcircuits=[dict(s, instances=[old(i) for i in s.get('instances', ())]) for s in graph.get('subcircuits', ())])
    if not changed:
        return None
    if 'migration' in graph:
        # the ideal resistor was not a model migration: drop the record the generator now writes for it
        out['migration'] = [m for m in graph['migration'] if not any(
            str(m.get('instance', '')).split('/')[-1] == name and m.get('from_model') == model and m.get('to_model') == 'resistor'
            for name, model in changed)]
    return out


def graph_hashes(graph, binding=None):
    """Only digests that can be reproduced from this graph and its binding: the current path-free form and the
    stored forms (absolute model paths in earlier forms, legacy hashes, older graph receipts)."""
    matches = {electrical_hash(graph), legacy_electrical_hash(graph)}
    if binding is not None and 'binding_identity' in graph:
        raw = binding
        binding = _without_registry(binding)
        canonical = binding_identity(binding, graph)
        path_form = path_binding_identity(binding, graph)
        historical = {legacy_electrical_hash(identity_view(b, graph))
                      for src in ((binding, raw) if raw is not binding else (binding,)) for b in _legacy_bindings(src)}
        if graph['binding_identity'] in historical | {canonical, path_form}:
            matches.update(legacy_electrical_hash(dict(graph, binding_identity=digest))
                           for digest in historical)
            for digest in (canonical, path_form):
                realized = dict(graph, binding_identity=digest)
                matches.add(electrical_hash(realized))
                if not binding.get('fabrication'):
                    old_res = _before_resistor_targets(realized)
                    for g in (realized, old_res) if old_res is not None else (realized,):
                        old_graph = _before_fabrication_receipts(g)
                        if old_graph is not None:
                            matches.add(electrical_hash(old_graph))
                    if old_res is not None:
                        matches.add(electrical_hash(old_res))
    return matches


def physical_hash(project, graph, binding, circuit, model_files, passive=None, *, legacy=False, paths=False, closure=None,
                  passive_model=None):
    """physical_identity. Current form: portable binding view + model files by logical reference and content
    SHA-256 (no path) + ``closure``, the transitive include closure of those files (modeldeps.closure; None gives the
    first path-free form, still accepted). ``paths``: the earlier path form (path-keyed model files, binding with
    paths);
    ``legacy``: the older form (raw binding, legacy hash). Both are accepted by matches_physical, never written."""
    binding = _without_registry(binding)
    table = project.get('bias_table')
    parameters = {key: value for key, value in project['parameters'].items()
                  if key != 'frequency_guess_ghz' and not (table and key == table['param'])}
    old = legacy or paths
    conditions = {'parameters': parameters,
                  'register_widths': {k: v['bits'] for k, v in project['registers'].items()},
                  'binding': binding if legacy else binding_view(binding, graph) if paths
                  else portable_view(binding_view(binding, graph))}
    if table:
        conditions['bias_table'] = table
    if project.get('register_rules'):
        # a register that follows another in a way the structure does not say itself (generator.RULES)
        conditions['register_rules'] = project['register_rules']
    if passive:
        conditions['passive_touchstone_sha256'] = passive['sha256']
    if passive_model:
        # per-magnet pre-simulation models (passive_model): only present when a magnet is not ideal
        conditions['passive_model_sha256'] = passive_model['sha256']
    digest = legacy_electrical_hash if legacy else electrical_hash
    models = model_files if old else model_identity(binding, model_files)
    data = {'circuit_sha256': circuit, 'conditions': conditions, 'model_files': models}
    if closure is not None and not old:
        data['model_closure'] = closure
    return digest(data)


def matches_physical(directory, manifest, expected):
    """Check an alternate physical digest against the same recorded inputs."""
    recorded = manifest.get('physical_identity')
    if expected == recorded:
        return True
    if not expected or manifest.get('qualification') != 'generated_not_simulation_qualified':
        return False
    try:
        files = manifest['files']
        if any(sha256(directory / name) != files[name]
               for name in ('project.json', 'graph.json', 'circuit.scs')):
            return False
        project = read_json(directory / 'project.json')
        graph = read_json(directory / 'graph.json')
        binding_file = directory / 'binding.json'
        if binding_file.is_file():
            if sha256(binding_file) != files['binding.json']:
                return False
            binding = read_json(binding_file)
        else:
            # The portable delivery copies project.json with its resolved
            # binding embedded. Require the exact same binding.json bytes.
            binding = project['binding']
            serialized = json.dumps(binding, ensure_ascii=False, indent=2, allow_nan=False) + '\n'
            if not isinstance(binding, dict) or hashlib.sha256(serialized.encode()).hexdigest() != files['binding.json']:
                return False
        args = (files['circuit.scs'], manifest['model_files'], manifest.get('passive_nport'))
        pmodel = manifest.get('passive_model')
        digests = {physical_hash(project, graph, binding, *args, passive_model=pmodel),
                   physical_hash(project, graph, binding, *args, paths=True, passive_model=pmodel)}
        closure = manifest.get('model_closure')
        if closure is None:
            # a design recorded before the closure form: its listed model files are verified by content above
            # (callers check manifest model_files); the closure form is computed from the files on disk now
            if all(Path(p).is_file() and sha256(p) == h for p, h in manifest['model_files'].items()):
                from .modeldeps import closure as model_closure
                closure = model_closure(binding)
        if closure is not None:
            digests.add(physical_hash(project, graph, binding, *args, closure=closure, passive_model=pmodel))
        digests.update(physical_hash(project, graph, b, *args, legacy=True)
                       for b in _legacy_bindings(binding))
        return recorded in digests and expected in digests
    except (OSError, KeyError, TypeError, ValueError):
        return False
