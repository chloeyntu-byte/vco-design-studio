"""Design recipes: how the automatic design tunes each structure.

A structure is designed from two things. Its structure pack states what the circuit is (catalog.electrical: the power
knob, the CM test modes, the start-up rule, the winding scales, the attach point of the tail array). The design recipe
states how the flow designs it: the strategy of each slot with its parameters (2f design step, gain knobs, base
candidates), the oscillating-power model, the HB limit, whether the tail stage runs.

The recipe belongs to the automatic design. It comes from the pack ``<family>.autodesign`` (kind ``autodesign``,
``<pack root>/autodesign/<family>/``; docs/PACKS.md) and, for a structure pack written before that kind, from the
``design_recipe`` section of its topology file. A structure with neither has no recipe: Design Studio, the testbench
request and the measurements work for it, the automatic design answers with RecipeMissing, which names the pack.

    recipe(family, variant=None, profile=None, naming='v1')   the resolved recipe (facts + recipe + strategies)
    source(family, variant=None, profile=None)                (the recipe as written, where it comes from)
    require(family, variant=None)                             the check of a design command before it starts
    available(family, variant=None)                           whether the structure has a recipe
    structures()                                              [(family, variant)] the flow can design
    profiles(family, variant=None)                            the named recipes of a structure, the default first
    check(family, variant=None, profile=None)                 what the recipe names that the structure does not have
    verify(pack)                                              the content checks of `pack verify` (kernel packs.verify)
    listing()                                                 `autodesign pack list`: the packs of this kind in full

Layout of an autodesign pack::

    pack.json                    vco.pack.v2: id <family>.autodesign, kind autodesign, requires [{id: <family>, version}],
                                 provides.recipes [{variant, recipe, profiles {name: file}}]
    recipes/<variant>.json       {schema: vco.autodesign.recipe.v1, family, variant, recipe: {strategies, two_f, ...}}
    recipes/<variant>.<profile>.json   another recipe of the same structure, chosen by name (profile)

The pack is neutral to the technology: numbers measured on a PDK are not written in it (docs/OVERLAY.md).
"""
from __future__ import annotations

import copy
from pathlib import Path

from ..kernel import catalog, packs
from ..kernel.common import read_json
from ..kernel.exttools import ToolMissing
from . import components

KIND = 'autodesign'
RECIPE_SCHEMA = 'vco.autodesign.recipe.v1'
DEFAULT = 'default'              # the profile every structure of a pack has
LEGACY = 'design_recipe'         # the section of the topology file of a structure pack written before the kind
FROM_PACK, FROM_STRUCTURE = 'autodesign pack', 'structure pack'

TWO_F_STEPS = catalog.TWO_F_STEPS
POWER_KNOB = {'param': 'core_width_scale', 'sign': 1}
CM_MODE = {'name': 'cm', 'nodes': {'OUTP': .5, 'OUTN': .5}, 'ref': None}


class RecipeMissing(ToolMissing, packs.PackNotInstalled):
    """The structure has no design recipe: its automatic-design pack is not installed (or holds none for the variant).
    A PackNotInstalled, so every handler of an absent pack catches it; reported as a missing dependency."""

    def __init__(self, family, variant=None, detail=None):
        self.family, self.variant, self.kind = family, variant, KIND
        self.pack_id = packs.pack_id(family, KIND)
        name = '%s/%s' % (family, variant) if variant else str(family)
        text = 'no design recipe for %s: the automatic-design pack %s (kind %s) is not installed' % (name, self.pack_id, KIND)
        if detail:
            text = 'no design recipe for %s: %s' % (name, detail)
        text += ('. Design Studio, the testbench request and the measurements work without it; the automatic design '
                 'needs it. Install it with `launch pack install <dir|zip>` or add its pack root to $VCO_PACKS_PATH or '
                 'config/site.json packs_dirs; `launch pack list` shows what is installed.')
        ValueError.__init__(self, text)


# ------------------------------------------------------------------------------------------------ the pack
def pack(family, own_recipe=False):
    """The automatic-design pack of a family (``<family>.autodesign``) when it is installed and usable, else None.
    A pack that is installed but refused (manifest, requirement) raises ValueError with the reason, unless the
    structure pack carries its own recipe (``own_recipe``): an older structure pack beside a newer autodesign pack
    keeps reading its own, and `pack list` / `pack verify` say what is wrong with the other."""
    p = packs.get(packs.pack_id(family, KIND)) if family else None
    if p is None:
        return None
    errs = problems(p)
    if errs and own_recipe:
        return None
    if errs:
        raise ValueError('automatic-design pack %s is not usable: %s' % (p.id, '; '.join(errs)))
    return p


def problems(p):
    """Why an installed autodesign pack cannot be used ([] = usable): its manifest and what it requires. Cached until
    the installed pack set changes."""
    def build():
        errs = validate_manifest(p.manifest, p.dir)
        found = {q.id: q for q in packs.installed()}
        for req in p.manifest.get('requires') or []:
            unmet = packs.requirement_problem(req, found)
            if unmet:
                errs.append('requires %s' % unmet)
        return errs
    return list(packs.derived(('autodesign.problems', p.id, str(p.dir)), build))


def _rows(manifest):
    rows = (manifest.get('provides') or {}).get('recipes')
    return rows if isinstance(rows, list) else []


def validate_manifest(manifest, directory=None):
    """Errors of the pack.json of an autodesign pack ([] = valid): the rules every tool shares (packkit), then the
    sections of this kind."""
    from ..kernel.vendored import packkit
    errs = list(packkit.validate(manifest, directory))
    if errs:
        return errs
    if manifest['kind'] != KIND:
        return ['pack of kind %s is not an %s pack' % (manifest['kind'], KIND)]
    provides = manifest.get('provides') or {}
    if not any(r.get('id') == manifest['family'] for r in manifest.get('requires') or []):
        errs.append('requires must name the structure pack %s (with the version range the recipes were written for)' % manifest['family'])
    rows = provides.get('recipes')
    if not isinstance(rows, list):
        return errs + ['provides.recipes must be a list of {variant, recipe, profiles}']
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('variant'), str) or not isinstance(row.get('recipe'), str):
            errs.append('provides.recipes: each entry needs a variant and a recipe file, got %r' % (row,))
            continue
        if row['variant'] in seen:
            errs.append('provides.recipes: variant %s is listed twice' % row['variant'])
        seen.add(row['variant'])
        named = row.get('profiles') or {}
        if not isinstance(named, dict) or DEFAULT in named or not all(isinstance(x, str) for x in named.values()):
            errs.append('variant %s: profiles is {name: file}; %r is the recipe itself' % (row['variant'], DEFAULT))
            continue
        if directory is not None:
            for name, rel in [(DEFAULT, row['recipe'])] + sorted(named.items()):
                if not (Path(directory) / rel).is_file():
                    errs.append('variant %s: recipe file %s (%s) missing' % (row['variant'], rel, name))
    if 'variants' in provides:
        errs.append('provides.variants belongs to the structure pack')
    return errs


def _read(p, family, variant, profile):
    """The recipe one file of an autodesign pack holds, as written."""
    row = next((r for r in _rows(p.manifest) if r.get('variant') == variant), None)
    if row is None:
        raise RecipeMissing(family, variant, 'pack %s has no recipe for the variant (it has %s)'
                            % (p.id, ', '.join(r['variant'] for r in _rows(p.manifest)) or 'none'))
    if profile in (None, DEFAULT):
        rel = row['recipe']
    elif profile in (row.get('profiles') or {}):
        rel = row['profiles'][profile]
    else:
        raise ValueError('unknown recipe profile %r for %s/%s (pack %s has %s)'
                         % (profile, family, variant, p.id, ', '.join(profiles(family, variant))))
    doc = read_json(p.path(rel))
    if not isinstance(doc, dict) or doc.get('schema') != RECIPE_SCHEMA or not isinstance(doc.get('recipe'), dict):
        raise ValueError('%s: not a %s document with a recipe' % (p.ref(rel), RECIPE_SCHEMA))
    if (doc.get('family'), doc.get('variant')) != (family, variant):
        raise ValueError('%s is the recipe of %s/%s, listed for %s/%s'
                         % (p.ref(rel), doc.get('family'), doc.get('variant'), family, variant))
    return doc['recipe']


def listing():
    """`autodesign pack list`: the pack list of Design Studio (packs.listing(), where the packs of this kind are another
    tool's) with the autodesign packs in full: `ok`, or `error` with what keeps the pack from being used, or what
    keeps its private supplement from being merged (the design would then use the shared pack alone). The status of
    the list is `error` when one of them has such a problem."""
    out = packs.listing()
    notes = [w for w in out['warnings'] if str(w.get('warning', '')).startswith(('%s pack not listed' % KIND,
                                                                               '%s supplement not merged' % KIND))]
    rows, bad = [], [w['warning'] for w in notes]
    for row in out['packs']:
        if row.get('kind') == KIND:
            errs = problems(packs.get(row['id']))
            bad += errs
            errs += [w['warning'] for w in notes if 'supplement' in w['warning'] and Path(w['path']).name == row['family']]
            row = dict({k: v for k, v in row.items() if k != 'message'}, status='error' if errs else 'ok',
                       errors=list(row.get('errors') or []) + errs)
        rows.append(row)
    return dict(out, packs=rows, status='error' if bad or out['status'] != 'ok' else 'ok')


def record_provenance(record, family):
    """``record`` with ``packs``: the provenance of the family's structure pack (kernel packs.record_provenance) and of
    the autodesign pack the recipe came from. For records only, never part of a hash."""
    out = packs.record_provenance(record, family)
    try:
        p = pack(family, own_recipe=True) if family else None
    except ValueError:
        p = None
    if p is None or not isinstance(out, dict):
        return out
    return dict(out, packs=list(out.get('packs') or []) + [p.provenance()])


# ------------------------------------------------------------------------------------------------ reading
def source(family, variant=None, profile=None):
    """(the recipe as written, where it comes from): the autodesign pack's file (FROM_PACK), else the ``design_recipe``
    section of a structure pack written before the kind (FROM_STRUCTURE; it has the default profile only). With both,
    the autodesign pack decides. Raises RecipeMissing when the structure has neither. The dictionary is a copy."""
    v = catalog.get_variant(family, variant)
    p = pack(family, own_recipe=isinstance(v.get(LEGACY), dict))
    if p is not None:
        return copy.deepcopy(_read(p, family, v.get('id', variant), profile)), FROM_PACK
    if isinstance(v.get(LEGACY), dict):
        if profile not in (None, DEFAULT):
            raise ValueError('unknown recipe profile %r for %s/%s (a structure pack with its own design_recipe has the '
                             'default only)' % (profile, family, v.get('id', variant)))
        return copy.deepcopy(v[LEGACY]), FROM_STRUCTURE
    raise RecipeMissing(family, v.get('id', variant))


def require(family, variant=None):
    """The check a design command makes before it writes a file or starts a solver process: raises RecipeMissing (a
    missing dependency, exit code 2) when the structure has no design recipe, ValueError when its pack is refused."""
    source(family, variant)


def available(family, variant=None):
    """True when the structure has a design recipe (source() would answer)."""
    try:
        source(family, variant)
    except ValueError:               # RecipeMissing, or a pack that is installed and refused (`pack list` says why)
        return False
    return True


def structures():
    """[(family, variant)] of the installed structures that have a design recipe, in catalog order."""
    return [(f['id'], v['id']) for f in catalog.list_studio_families() for v in f['variants'] if available(f['id'], v['id'])]


def profiles(family, variant=None):
    """The names of the recipes of a structure, the default first."""
    v = catalog.get_variant(family, variant)
    p = pack(family, own_recipe=isinstance(v.get(LEGACY), dict))
    if p is None:
        if isinstance(v.get(LEGACY), dict):
            return [DEFAULT]
        raise RecipeMissing(family, v.get('id', variant))
    row = next((r for r in _rows(p.manifest) if r.get('variant') == v.get('id', variant)), None)
    if row is None:
        raise RecipeMissing(family, v.get('id', variant), 'pack %s has no recipe for the variant' % p.id)
    return [DEFAULT] + sorted(row.get('profiles') or {})


def _facts(v, family, variant, naming):
    """The circuit facts under the field names the recipe always had: what the structure pack writes (no defaults but
    the power knob, the CM mode and the winding scales), nets in the naming of the design. Records and checkpoints hold
    this form. The values come from catalog.electrical(), which checks them."""
    written = catalog.electrical_section(v)
    full = catalog.electrical(family, variant, naming)
    out = {key: full[key] for key in written}
    modes = written.get('cm_modes')
    for index, mode in enumerate(full['cm_modes']):
        if modes is None or 'role' not in modes[index]:
            mode.pop('role', None)                  # the default role is the reader's (electrical()), not the pack's
    return out, full


def recipe(family, variant=None, profile=None, naming='v1'):
    """The design recipe of a structure, resolved: the circuit facts of its structure pack (electrical: power_knob,
    cm_modes, ic_rule, output_dc, winding_scales, tail_r) and the recipe of its autodesign pack (``strategies`` with the
    fields `two_f`, `gain_knobs`, `base_candidates` in both forms, consistent, the overrides of the run applied;
    `osc_power`, `hb`, `tail_r.auto_stage`), with `family`, `variant`, `aux_register`, `aux_tracks`. ``profile``: a named
    recipe of the pack (profiles()); None is the default. Raises RecipeMissing without a recipe."""
    from . import strategies
    v = catalog.get_variant(family, variant)
    vid = v.get('id', variant)
    r, _ = source(family, variant, profile)
    facts, full = _facts(v, family, variant, naming)
    for key, value in facts.items():
        r[key] = dict(r.get(key) or {}, **value) if key == 'tail_r' else value
    strategies.normalize(r, family, vid)
    r.setdefault('power_knob', dict(POWER_KNOB))
    r.setdefault('cm_modes', full['cm_modes'])
    r.setdefault('two_f', {'step': 'none'})
    if r['two_f']['step'] not in TWO_F_STEPS:
        raise ValueError('unknown 2f step %r for %s/%s' % (r['two_f']['step'], family, variant))
    r.setdefault('winding_scales', {})
    for cand in r.get('base_candidates') or []:
        # ordered base redesign choices: VDD, winding scales and bank switch width only (the candidate VDD is checked
        # against the PDK's supply levels where it is used: cellflow, pdkreg.supply)
        if not isinstance(cand, dict) or not cand or any(k not in {'vdd', 'bank_switch_scale'} | set(r['winding_scales']) for k in cand) \
                or not 0 < float(cand.get('vdd', 1.0)) or any(float(x) <= 0 for x in cand.values()):
            raise ValueError('invalid base candidate %r for %s/%s' % (cand, family, variant))
    r.setdefault('gain_knobs', [])
    for probe in r['gain_knobs']:
        if probe.get('param') not in {'core_width_scale', 'core_length_scale'} | set(r['winding_scales']):
            raise ValueError('unknown gain knob %r' % probe.get('param'))
        if probe['param'] == r['power_knob']['param']:
            raise ValueError('gain knob must be independent of the power knob')
        if not probe.get('factors') or any(not 0 < float(x) < float('inf') for x in probe['factors']):
            raise ValueError('gain probe factors must be positive and finite')
    r['family'], r['variant'] = family, vid
    regs = v.get('defaults', {}).get('registers', {})
    second = components.template_register(v, components.AUX)
    r['aux_register'] = second is not None
    r['aux_tracks'] = (regs.get(second) or {}).get('track')
    return r


# ------------------------------------------------------------------------------------------------ checks
def check(family, variant=None, profile=None):
    """What a recipe names that its structure does not have ([] = consistent): parameters, instances, nodes, registers
    and the tail attach point are facts of the structure pack; the recipe may only refer to them."""
    v = catalog.get_variant(family, variant)
    try:
        r = recipe(family, variant, profile)
    except RecipeMissing:
        raise
    except (ValueError, KeyError, TypeError) as exc:
        return [str(exc)]
    errs = []
    params = set(catalog.parameter_names(family, variant))
    instances = {i['name']: i for i in v['graph']['instances']}
    nodes = {n for i in instances.values() for n in (i.get('nodes') or {}).values()}
    two_f = r['two_f']
    for knob in two_f.get('knobs') or []:
        if knob not in params and knob not in r['winding_scales']:
            errs.append('two_f.knobs: %s is not a parameter of the structure' % knob)
    fields = {}
    for name, spec in (two_f.get('vars') or {}).items():
        fields[name] = spec[0] if isinstance(spec, (list, tuple)) and spec else None
        if name not in instances or fields[name] not in (instances[name].get('parameters') or {}):
            errs.append('two_f.vars: the structure has no instance %s with a parameter %s' % (name, fields[name]))
        elif len(spec) != 3 or not float(spec[1]) < float(spec[2]):
            errs.append('two_f.vars: %s needs [parameter, low, high] with low < high' % name)
    for name, followers in (two_f.get('follow') or {}).items():
        for other in [name] + list(followers):
            if other not in instances:
                errs.append('two_f.follow: the structure has no instance %s' % other)
    if two_f.get('mode_nodes'):
        design = [set(m['nodes']) for m in catalog.electrical(family, variant)['cm_modes'] if m['role'] == 'design']
        if not set(two_f['mode_nodes']) <= nodes:
            errs.append('two_f.mode_nodes: %s are not nodes of the structure' % ', '.join(sorted(set(two_f['mode_nodes']) - nodes)))
        elif set(two_f['mode_nodes']) not in design:
            errs.append('two_f.mode_nodes %s is not the design CM mode of the structure (electrical.cm_modes)'
                        % ', '.join(two_f['mode_nodes']))
    if two_f['step'] == 'aux_per_code' and not r['aux_register']:
        errs.append('two_f.step aux_per_code needs an aux register, which the structure does not have')
    if (r.get('tail_r') or {}).get('auto_stage') is not None and not any(k in (r['tail_r'] or {}) for k in ('n', 'p')):
        errs.append('tail_r.auto_stage is set, but the structure has no attach point for a tail array (electrical.tail_r)')
    return errs


def verify(p):
    """The content checks of `pack verify` for an autodesign pack (kernel packs.verify does the ones every kind shares:
    manifest, files, api, requirements): every recipe, default and named, read, resolved and compared with the
    structure pack; no number of one technology. Returns {'checks': {...}, 'errors': [...]}."""
    bad, neutral = [], []
    structure = packs.get(packs.pack_id(p.family, 'schematic'))
    have = {x['id'] for x in structure.variants()} if structure is not None else set()
    for row in _rows(p.manifest):
        if row['variant'] not in have:
            bad.append('%s: the structure pack %s has no such variant' % (row['variant'], p.family))
            continue
        for name in [DEFAULT] + sorted(row.get('profiles') or {}):
            label = row['variant'] if name == DEFAULT else '%s (%s)' % (row['variant'], name)
            try:
                bad += ['%s: %s' % (label, e) for e in check(p.family, row['variant'], name)]
            except (ValueError, KeyError, TypeError, OSError) as exc:
                bad.append('%s: %s' % (label, exc))
    for pdk in p.coefficients():
        if pdk != packs.ANY_PDK and not pdk.startswith('_'):
            neutral.append('coefficients[%s]: numbers of one technology belong to the technology (docs/OVERLAY.md), '
                           'the pack keeps "*" only' % pdk)
    return {'checks': {'recipes': not bad, 'coefficients': not neutral}, 'errors': bad + neutral}


def api_versions():
    """The interfaces an autodesign pack may ask for in ``api``: the automatic design and Design Studio."""
    from ..kernel.site import version as studio_version
    from .describe import version
    return {'autodesign': version(), 'ds': studio_version()}
