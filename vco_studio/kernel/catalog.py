from copy import deepcopy
from pathlib import Path
from .common import ROOT, optional, read_json
from . import bank_device

def _listing(pack, baseline=False):
    """Catalog entry of a schematic pack, in the shape of the former data/catalog.json entries (reference baselines:
    the former literal: id, variants [{id}], qualification)."""
    if baseline:
        return {'id': pack.family, 'variants': [{'id': v['id']} for v in pack.variants()],
                'qualification': pack.manifest.get('qualification', '')}
    return {'id': pack.family, 'name': pack.text('name'), 'summary': pack.text('summary'),
            'variants': [{'id': v['id'], 'name': (v.get('name') or {}).get('en') or (v.get('name') or {}).get('zh') or v['id']} for v in pack.variants()]}


def _is_baseline(pack):
    return pack.manifest.get('catalog') == 'reference_baseline'


def list_families():
    """Structure families of the installed schematic packs (packs/schematic/<family>/pack.json, ``catalog: family``),
    in pack order."""
    from . import packs
    return [_listing(p) for p in packs.families('schematic') if not _is_baseline(p)]


def list_reference_baselines():
    """Reference baselines (Class-B): installed schematic packs with ``catalog: reference_baseline``."""
    from . import packs
    return [_listing(p, baseline=True) for p in packs.families('schematic') if _is_baseline(p)]


def list_studio_families():
    """Include the flow's reference baselines in the Studio structure picker."""
    from . import packs
    out = list_families()
    for p in packs.families('schematic'):
        if _is_baseline(p):
            out.append(dict(_listing(p, baseline=True), name=p.text('name'), summary=p.text('summary')))
    return out


def topology_path(family, variant=None):
    """Path of a structure's topology JSON inside its schematic pack (PackNotInstalled when the family is absent)."""
    from . import packs
    pack = packs.require(family, 'schematic')
    entry = pack.variant(variant)
    return pack.path(entry.get('topology') or 'topologies/%s.json' % entry['id'])


def with_performance_reference(value):
    value['performance_lookup']={'owner':'shared measured evidence index; no duplicated numeric table',
        'command':['./launch','evidence-query','--architecture',value['family'],'--variant',value['id'],'--pdk','<target-pdk>','--frequency-hz','<actual-f>','--power-mw','<actual-power>','--offset','<offset>'],
        'qualification':'conditional observed peak, never a global physical maximum; retain VDD/temp/bits and convergence'}
    return value

def get_variant(family,variant=None):
    return with_performance_reference(read_json(topology_path(family,variant)))

def new_project_hierarchy(family, variant, naming, binding=None):
    """Use the packaged hierarchy unless a project or export requests split."""
    return 'flat'


# PDK of a project created without a binding or spec: the fictional generic example binding (data/pdk_bindings)
DEFAULT_BINDING = 'demo_a'
try:                       # a site may name its own default binding (site key default_binding, docs/OVERLAY.md)
    from .site import load as _site_load
    DEFAULT_BINDING = str(_site_load().get('default_binding') or DEFAULT_BINDING)
except Exception:  # noqa: BLE001 - an unreadable site profile keeps the bundled default
    pass


def resolve_binding_ref(binding):
    """Accept a binding path or a PDK name; return a path string usable by the generator."""
    if binding is None or isinstance(binding, dict):
        return binding
    from . import pdkreg
    if not Path(str(binding)).is_file():
        f = pdkreg.binding_file(binding)          # a registered PDK id / alias (docs/NEW_PDK.md)
        if f is not None:
            return str(f)
    from .site import resolve
    out = resolve(binding)
    if not Path(str(out)).is_file() and not any(c in str(binding) for c in '/\\') and not str(binding).endswith('.json'):
        raise ValueError(pdkreg.unknown_message(binding))
    return str(out)


# Bank construction of a NEW project (default): replicate_mcap. A project / frozen design / lookup
# record without the key is read as LEGACY_BANK_STYLE (generator.resolve_project): its graph_hash and results stay.
DEFAULT_BANK_STYLE = 'replicate_mcap'
# HB harmonics of new projects (default: maxharms = hbnoise maxsideband = 7). Templates and
# frozen projects keep their stored value; a project without the key still reads as 15 (generator legacy default).
DEFAULT_HARMONICS = 7
# HB oversampling of new projects: with 7 harmonics and Spectre's default of 1 the time samples alias and a result can land
# on another solution. A project without the key keeps the testbench it was simulated with.
DEFAULT_OVERSAMPLE = 2
LEGACY_BANK_STYLE = 'replicate'
# capacitor kind (fabrication.capacitor_kinds, docs/SCHEMATIC.md "Capacitor kind"): new projects MOM, no key = MIM
from .fabrication import DEFAULT_CAPACITOR  # noqa: E402


def default_project(family, variant=None, binding=None, spec=None, naming='v2'):
    """Create a project. With a spec (or a PDK binding) the operating conditions are inherited:
    pdk binding, vdd, temp (27 C), HB frequency guess (band center), main/aux widths.
    Without spec/binding the reference template supplies electrical defaults.
    Every new project states ``bank_style`` explicitly (DEFAULT_BANK_STYLE, docs/SCHEMATIC.md "Bank styles")."""
    v = get_variant(family, variant)
    params = deepcopy(v['defaults']['parameters'])
    for key in electrical_section(v).get('winding_scales') or {}:
        params.setdefault(key, 1.0)
    regs = deepcopy(v['defaults']['registers'])
    inherited = []
    out_notes = []
    if spec is not None and binding is None:
        binding = spec.get('pdk')
    ref = resolve_binding_ref(binding)
    if ref is not None and (spec is not None or not isinstance(ref, dict)):
        from .spec import nominal_vdd, canonical_pdk
        pdk = (spec or {}).get('pdk') or _binding_pdk(ref)
        vdd = (spec or {}).get('vdd_v') or (nominal_vdd(canonical_pdk(pdk)) if pdk else None)
        if vdd is not None and params.get('vdd') != vdd:
            params['vdd'] = float(vdd)
            inherited.append('vdd')
            if any('VDC' in inst['nodes'].values() for inst in v['graph']['instances']):     # a device uses the bias
                out_notes.append('vdc (bias) kept from the template; it sets the current: retune it for the power target, or start from `launch seed`')
        temp = (spec or {}).get('temp_c', 27)
        if params.get('temp_c') != temp:
            params['temp_c'] = temp
            inherited.append('temp_c')
    if spec is not None:
        lo, hi = spec['frequency_band_hz']
        params['frequency_guess_ghz'] = round((lo + hi) / 2 / 1e9, 6)
        inherited.append('frequency_guess_ghz')
        for reg, key in (('main', 'main_bits'), ('aux', 'aux_bits')):
            if spec.get(key) and reg in regs:
                bits = int(spec[key])
                regs[reg]['bits'] = bits
                current = int(regs[reg].get('value', 0))
                regs[reg]['value'] = current if current < 2 ** bits else 2 ** (bits - 1)
                inherited.append(key)
    ref = ref or resolve_binding_ref(DEFAULT_BINDING)
    try:
        from .site import resolve as _resolve
        bpath = _resolve(ref)
        bpath = bpath if bpath.is_absolute() else ROOT / bpath
        chosen_binding = read_json(bpath) if bpath.is_file() else None
        switch_default = bank_device.project_default(chosen_binding)
    except (OSError, ValueError, TypeError):
        chosen_binding, switch_default = None, bank_device.RF
    out = {'schema': bank_device.PROJECT_SCHEMA, 'family': family, 'variant': v['id'], 'binding': ref,
           'switch_device': switch_default,
           'parameters': params, 'registers': regs,
           'simulation': deepcopy(v['defaults'].get('simulation', {})),
           'workspace': '', 'target_library': '', 'target_cell': 'VCO_' + family + '_' + v['id'],
           'bank_style': DEFAULT_BANK_STYLE, 'capacitor': DEFAULT_CAPACITOR, 'register_rules': {}}
    out['simulation']['harmonics'] = DEFAULT_HARMONICS
    out['simulation']['oversample'] = DEFAULT_OVERSAMPLE
    from .passive_select import KEY, new_project_selection
    chosen = new_project_selection(family, v['id'])
    if chosen:
        out[KEY] = chosen
    from . import prelayout
    if prelayout.available(chosen_binding):
        out[prelayout.KEY] = True
    from . import metal_resistor
    if metal_resistor.available(ref if isinstance(ref, dict) else chosen_binding) and metal_resistor.used_by(v['graph']):
        out[metal_resistor.KEY] = True
    from .naming import normalize_initial_conditions, version
    out['naming'] = version({'naming': naming})
    normalize_initial_conditions(out, warn=False)
    if inherited:
        out['inherited'] = inherited
    if out_notes:
        out['notes'] = out_notes
    if spec is not None:
        out['pdk'] = spec.get('pdk')
    elif ref is not None:
        out['pdk'] = _binding_pdk(ref)
    return out


def _binding_pdk(ref):
    if isinstance(ref, dict):
        return None
    from . import pdkreg
    p = Path(str(ref))
    if p.is_file():
        reg = pdkreg.registry()['pdks']
        hit = next((pid for pid, e in reg.items() if Path(e['file']).resolve() == p.resolve()), None)
        if hit:
            return hit
        try:
            pid, how = pdkreg.binding_pdk_id(read_json(p), p)
        except (OSError, ValueError):
            pid, how = None, None
        if how in ('declared', 'fabrication') and pid in reg:
            return pid
    from .spec import canonical_pdk
    key = canonical_pdk(p.stem)
    return key if key in pdkreg.ids() else None


TWO_F_STEPS = ('aux_per_code', 'ratio', 'cmr_z11', 'none')

# Project parameters the generator reads when a project has them (generator.make_graph, `par.get(...)`): a topology's
# defaults need not list them. The one list of their names.
OPTIONAL_SCALES = ('core_total_scale', 'core_length_scale', 'fixed_cap_scale', 'bank_switch_scale', 'aux_switch_scale',
                   'bank_bias_r_scale')


def parameter_names(family, variant=None):
    """The project parameters of a structure by name: those of its template (``defaults.parameters``), then the optional
    scales the generator reads (OPTIONAL_SCALES)."""
    names = list(get_variant(family, variant).get('defaults', {}).get('parameters') or {})
    return names + [name for name in OPTIONAL_SCALES if name not in names]


# Circuit facts of a structure: the topology file's top-level ``electrical`` section (docs/PACKS.md "Electrical facts").
# A pack written before the section keeps them in ``design_recipe``; both are read, the section first.
ELECTRICAL_KEYS = ('output_dc', 'ic_rule', 'cm_modes', 'winding_scales', 'power_knob', 'tail_r')
RECIPE_TAIL_KEYS = ('auto_stage',)      # the strategy part of tail_r: stays in design_recipe
OUTPUT_DC = ('vdd', 'half_vdd', 'vdc')
CM_ROLES = ('design', 'reported')        # tuned to 2 f0 by a network of the structure | only observed


def electrical_section(v):
    """The circuit facts one topology document declares, as written (no defaults): ``electrical``, and for each key it
    does not have the ``design_recipe`` field of the same name. Shares objects with ``v``: copy before changing."""
    old, new = v.get('design_recipe') or {}, v.get('electrical') or {}
    out = {k: new[k] if k in new else old[k] for k in ELECTRICAL_KEYS if k in new or k in old}
    if 'tail_r' in out and 'tail_r' not in new:
        out['tail_r'] = {k: x for k, x in out['tail_r'].items() if k not in RECIPE_TAIL_KEYS}
        if not out['tail_r']:
            del out['tail_r']
    return out


def _v2_nets(facts, family, variant):
    from .naming import node_path

    def net(node):
        return node_path(node, family, variant) if node is not None else None
    for mode in facts['cm_modes']:
        mode['nodes'] = {net(n): value for n, value in mode['nodes'].items()}
        if 'ref' in mode:
            mode['ref'] = net(mode['ref'])
    if 'ic_rule' in facts:
        facts['ic_rule'] = {net(n): value for n, value in facts['ic_rule'].items()}


def _check_winding_scales(scales, v):
    instances = {inst['name']: inst for inst in v['graph']['instances']}
    for key, names in scales.items():
        if not names or len(set(names)) != len(names):
            raise ValueError('winding scale targets must be nonempty and unique')
        for name in names:
            inst = instances.get(name)
            field = {'ind': 'l', 'res': 'r', 'mutual': 'coupling'}.get((inst or {}).get('role'))
            if field is None or field not in inst['parameters']:
                raise ValueError('winding scale %s has an invalid target %s' % (key, name))


def _removable_parts(v):
    """``electrical.modules`` of a topology: the parts a project may take out (kernel/module_switch.py), checked."""
    parts = deepcopy((v.get('electrical') or {}).get('modules') or {})
    caps = {inst['name'] for inst in v['graph']['instances'] if inst['role'] == 'cap'}
    named = [name for name, rec in parts.items() for name in [name] + list(rec.get('with') or [])]
    if len(named) != len(set(named)) or not set(named) <= caps:
        raise ValueError('electrical.modules must name fixed capacitors of the structure, each once: %s' % ', '.join(named))
    for name, rec in parts.items():
        if set(rec) - {'can', 'removed', 'with'} or rec.get('can', ['remove']) != ['remove'] or rec.get('removed', 'open') != 'open':
            raise ValueError('electrical.modules.%s: a fixed capacitor can be removed, leaving its nets open' % name)
    return parts


def electrical(family, variant=None, naming='v1'):
    """The circuit facts of a structure, with their defaults filled in: ``output_dc`` (DC level of the outputs),
    ``ic_rule`` (start-up kick; {} = the differential kick), ``cm_modes`` (common-mode test modes; role
    ``design``: a network of the structure is tuned to 2 f0 in this mode, ``reported``: only observed; default: the first
    is the design mode), ``winding_scales`` (project parameter -> magnet elements it scales), ``power_knob`` (the parameter that
    sets the current and its sign) and ``tail_r`` (attach point of the tail-resistor array, None without one),
    ``modules`` (the parts a project may take out). They hold
    whatever design flow is used; how the flow uses them is the recipe (recipe())."""
    v = get_variant(family, variant)
    e = deepcopy(electrical_section(v))
    e.setdefault('output_dc', 'vdd')
    if e['output_dc'] not in OUTPUT_DC:
        raise ValueError('unknown output_dc %r for %s/%s' % (e['output_dc'], family, variant))
    e.setdefault('ic_rule', {})
    e.setdefault('cm_modes', [{'name': 'cm', 'nodes': {'OUTP': .5, 'OUTN': .5}, 'ref': None}])
    for index, mode in enumerate(e['cm_modes']):
        mode.setdefault('role', 'reported' if index else 'design')
        if mode['role'] not in CM_ROLES:
            raise ValueError('unknown role %r of cm mode %s for %s/%s' % (mode['role'], mode['name'], family, variant))
    e.setdefault('winding_scales', {})
    e.setdefault('power_knob', {'param': 'core_width_scale', 'sign': 1})
    e.setdefault('tail_r', None)
    e['modules'] = _removable_parts(v)
    if naming == 'v2':
        _v2_nets(e, family, v['id'])
    _check_winding_scales(e['winding_scales'], v)
    return e


def recipe(family, variant=None, naming='v1'):
    """Former interface, kept for structure packs written before the pack kind ``autodesign`` and for callers outside
    the package. A topology file that still has ``design_recipe`` reads as it always did: the strategy of each slot
    (`strategies`: bias, harmonic_2f, gain_knobs, candidates) with their parameters (2f design step, gain knobs, base
    candidates), together with the circuit facts of electrical() (power knob, CM test modes, HB start-up rule). Without
    that section only the circuit facts are returned (`power_knob`, `cm_modes`, `winding_scales` and the other facts
    the pack writes), with `family`, `variant`, `aux_register` and `aux_tracks`. The automatic design reads
    autodesign.recipes.recipe(): the recipe of the pack ``<family>.autodesign``."""
    v = get_variant(family, variant)
    legacy = isinstance(v.get('design_recipe'), dict)
    r = deepcopy(v.get('design_recipe') or {})
    # the circuit facts (electrical()) are returned with the recipe, under the field names they always had
    for key, value in deepcopy(electrical_section(v)).items():
        r[key] = dict(r.get(key) or {}, **value) if key == 'tail_r' else value
    # the strategy slots (vco_studio/autodesign/strategies.py: bias, harmonic_2f, gain_knobs, candidates): the pack's
    # `strategies` line, else the fields of before (power_knob, two_f, gain_knobs, base_candidates); both forms are
    # returned, consistent; a run's `--use` overrides apply here
    strategies = optional('autodesign.strategies') if legacy else None    # without it the pack's own fields are returned
    if strategies is not None:
        strategies.normalize(r, family, v.get('id', variant))
    r.setdefault('power_knob', {'param': 'core_width_scale', 'sign': 1})
    r.setdefault('cm_modes', [{'name': 'cm', 'nodes': {'OUTP': .5, 'OUTN': .5}, 'ref': None}])
    if naming == 'v2':
        _v2_nets(r, family, v['id'])
    if legacy:
        r.setdefault('two_f', {'step': 'none'})
        if r['two_f']['step'] not in TWO_F_STEPS:
            raise ValueError('unknown 2f step %r for %s/%s' % (r['two_f']['step'], family, variant))
    r.setdefault('winding_scales', {})
    _check_winding_scales(r['winding_scales'], v)
    if legacy:
        for cand in r.get('base_candidates') or []:
            # ordered base redesign choices (Murphy NMOS, Guo, Du, Lim): VDD, winding scales and bank switch width only
            if not isinstance(cand, dict) or not cand or any(k not in {'vdd', 'bank_switch_scale'} | set(r['winding_scales']) for k in cand) \
                    or not 0 < float(cand.get('vdd', 1.0)) or any(float(v) <= 0 for v in cand.values()):
                # (the candidate VDD is checked against the PDK's supply levels where it is used: cellflow, pdkreg.supply)
                raise ValueError('invalid base candidate %r for %s/%s' % (cand, family, variant))
        r.setdefault('gain_knobs', [])
        for probe in r['gain_knobs']:
            if probe.get('param') not in {'core_width_scale', 'core_length_scale'} | set(r['winding_scales']):
                raise ValueError('unknown gain knob %r' % probe.get('param'))
            if probe['param'] == r['power_knob']['param']:
                raise ValueError('gain knob must be independent of the power knob')
            if not probe.get('factors') or any(not 0 < float(x) < float('inf') for x in probe['factors']):
                raise ValueError('gain probe factors must be positive and finite')
    r['family'], r['variant'] = family, v.get('id', variant)
    regs = v.get('defaults', {}).get('registers', {})
    r['aux_register'] = 'aux' in regs
    r['aux_tracks'] = (regs.get('aux') or {}).get('track')
    return r


def available_variants(allow_aux=True):
    """(family, variant) pairs of the installed structure packs (families and reference baselines), optionally without
    the variants that have an aux register."""
    out = set()
    for family in list_studio_families():
        for variant in family['variants']:
            if allow_aux or 'aux' not in get_variant(family['id'], variant['id'])['defaults']['registers']:
                out.add((family['id'], variant['id']))
    return out
