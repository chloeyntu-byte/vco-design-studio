from copy import deepcopy
from pathlib import Path
from .common import ROOT,read_json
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
    for key in v.get('design_recipe', {}).get('winding_scales', {}):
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
        switch_default = bank_device.project_default(read_json(bpath) if bpath.is_file() else None)
    except (OSError, ValueError, TypeError):
        switch_default = bank_device.RF
    out = {'schema': bank_device.PROJECT_SCHEMA, 'family': family, 'variant': v['id'], 'binding': ref,
           'switch_device': switch_default,
           'parameters': params, 'registers': regs,
           'simulation': deepcopy(v['defaults'].get('simulation', {})),
           'workspace': '', 'target_library': '', 'target_cell': 'VCO_' + family + '_' + v['id'],
           'bank_style': DEFAULT_BANK_STYLE, 'capacitor': DEFAULT_CAPACITOR}
    out['simulation']['harmonics'] = DEFAULT_HARMONICS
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


def recipe(family, variant=None, naming='v1'):
    """The structure's design recipe (packs/schematic/<family>/topologies/<variant>.json `design_recipe`): power knob, CM test
    modes, 2f design step and HB start-up rule. The single place where a structure's flow differs from the common one
    (`launch recipe --markdown` prints the flow from it)."""
    v = get_variant(family, variant)
    r = deepcopy(v.get('design_recipe') or {})
    r.setdefault('power_knob', {'param': 'core_width_scale', 'sign': 1})
    r.setdefault('cm_modes', [{'name': 'cm', 'nodes': {'OUTP': .5, 'OUTN': .5}, 'ref': None}])
    if naming == 'v2':
        from .naming import node_path
        def net(node):
            return node_path(node, family, v['id']) if node is not None else None
        for mode in r['cm_modes']:
            mode['nodes'] = {net(n): value for n, value in mode['nodes'].items()}
            if 'ref' in mode:
                mode['ref'] = net(mode['ref'])
        if 'ic_rule' in r:
            r['ic_rule'] = {net(n): value for n, value in r['ic_rule'].items()}
    r.setdefault('two_f', {'step': 'none'})
    if r['two_f']['step'] not in TWO_F_STEPS:
        raise ValueError('unknown 2f step %r for %s/%s' % (r['two_f']['step'], family, variant))
    r.setdefault('winding_scales', {})
    instances = {inst['name']: inst for inst in v['graph']['instances']}
    for key, names in r['winding_scales'].items():
        if not names or len(set(names)) != len(names):
            raise ValueError('winding scale targets must be nonempty and unique')
        for name in names:
            inst = instances.get(name)
            field = {'ind': 'l', 'res': 'r', 'mutual': 'coupling'}.get((inst or {}).get('role'))
            if field is None or field not in inst['parameters']:
                raise ValueError('winding scale %s has an invalid target %s' % (key, name))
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
