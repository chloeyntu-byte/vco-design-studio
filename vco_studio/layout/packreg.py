"""Layout side of the structure-pack registry (docs/PACKS.md "Layout packs", docs/LAYOUT_API.md "Layout packs").

A layout pack (``<root>/layout/<family>/``, id ``<family>.layout``, requires the schematic pack ``<family>``) carries the
family's layout templates and data only: variants, templates (bases such as ``_v2.json`` and derived chains), the core
mechanisms and hook points they use, regression rows, the module-API support, net vocabulary additions, split fixtures
and a selftest (template hash + Python plan.il sha256 + split interface section hashes). Generators, hook
implementations and parameter definitions stay in core (vco_studio.layout, engine/hooks.py, params.REGISTRY).

Every bundled family with a layout is a pack (api 1.28: class_b, hegazi; api 1.29: murphy, lim, du); data/layout/ holds
only the template schema. Resolution order for a family's template:
  1. its installed layout pack (``Pack.template(variant)``, ``templates/<name>.json``),
  2. a legacy folder ``data/layout/<family>/`` holding templates (no bundled family; kept for an unpacked local family),
  3. else ``PackNotInstalled(<family>.layout)``.

References a template, an options file or a CLI argument may use:
  ``pack:<id>/<rel>``          a file of an installed pack (``pack:hegazi.layout/templates/tail_flux_tlA2.json``)
  ``core:<rel>``               a repo file (``core:data/layout/schema/layout_template.v2.json``; ``core:<family>/<name>`` is
                               the legacy template of an unpacked family)
  ``<family>/<name>``          (``extends`` only) the template ``<name>`` of the family, through 1.-3.
  a file path                  as given; an old repo path ``data/layout/<family>/<file>`` of a migrated family resolves
                               to the pack file (pack ``legacy_paths``)
No pack path or root enters a hash: options canonical forms use :func:`logical`, job keys the template content and
:func:`identity` (pack id + version + files_sha256).
"""
from __future__ import annotations

import copy
import hashlib
import importlib
import json
import re
from pathlib import Path

from .. import packs

ROOT = Path(__file__).resolve().parents[2]
LEGACY_DIR = ROOT / 'data' / 'layout'
_EXTENDS_ID = re.compile(r'^([a-z][a-z0-9_]*)/([A-Za-z0-9_.\-]+)$')
_LEGACY_TAIL = re.compile(r'(?:^|/)data/layout/([a-z][a-z0-9_]*)/([^/]+\.json)$')

# Core mechanism library: name -> module implementing it. A layout pack lists the names it uses (``mechanisms``); verify
# refuses a name core does not provide. The code is selected by template keys (engine, floorplan, leg_placement, hooks),
# never by structure name.
MECHANISMS = {
    'engine.v2': 'vco_studio.layout.engine.core',
    'engine.v1': 'vco_studio.layout.assembly',
    'stack': 'vco_studio.layout.floorplan',
    'floorplan_aux': 'vco_studio.layout.floorplan_aux',
    'aux_bank': 'vco_studio.layout.aux_bank',
    'tail': 'vco_studio.layout.tail',
    'inductor': 'vco_studio.layout.inductor',
    'xfmr': 'vco_studio.layout.xfmr',
    'xfmr_same': 'vco_studio.layout.xfmr_same',
    'gm': 'vco_studio.layout.gm',
    'gm_single': 'vco_studio.layout.blocks.gm_single',
    'sca': 'vco_studio.layout.sca',
    'bitbank': 'vco_studio.layout.bitbank',
    'bank.direct': 'vco_studio.layout.sca',
    'logic_switch': 'vco_studio.layout.pcells',
    'passive_class': 'vco_studio.layout.passive_class',
    'passive_switch': 'vco_studio.layout.passive_switch',
    'leg_geometry': 'vco_studio.layout.leg_geometry',
    'split': 'vco_studio.layout.hier',
    'modules': 'vco_studio.layout.modules',
    # template options of the round-3/5 transformer templates (murphy / lim / du; r5-merge): core code, opt-in by template
    'murphy_inner_rails': 'vco_studio.layout.hier',
    'gm.gate_strap_width': 'vco_studio.layout.gm',
    'gm.aligned_drains': 'vco_studio.layout.gm',
    'bitbank.bus8': 'vco_studio.layout.bitbank',
    'router.wide_space': 'vco_studio.layout.engine.router',
    'frame.decap_grow': 'vco_studio.layout.engine.frame',
}
GENERATOR_SCHEMA = 'vco.layout.template_generator.v1'
SELFTEST_SCHEMA = 'vco.layout.pack_selftest.v1'


# ------------------------------------------------------------------------------------------------ lookup

def pack(family):
    """The installed layout pack of ``family`` or None."""
    return packs.get(packs.pack_id(family, 'layout')) if family else None


def _legacy_dir(family):
    """data/layout/<family>/ when it holds templates (an empty leftover folder does not count)."""
    d = LEGACY_DIR / family
    return bool(family) and d.is_dir() and any(d.glob('*.json'))


def legacy(family):
    """True when ``family`` reads its templates from data/layout/<family>/ (no layout pack; no bundled family since
    api 1.29)."""
    return bool(family) and pack(family) is None and _legacy_dir(family)


def require(family):
    """Layout pack of ``family``; None for an unpacked family with legacy data/layout templates; else
    PackNotInstalled."""
    p = pack(family)
    if p is not None:
        return p
    if _legacy_dir(family):
        return None
    raise packs.PackNotInstalled(family or '?', 'layout')


def template_path(family, variant, pdk=None):
    """Path of a family's template ``variant`` (a variant id, a layout-only variant or a template name such as
    ``tail_flux_tlA2_r13fix`` / ``_v2``); may not exist (callers report it). ``pdk``: the design's PDK; a variant whose
    pack data names a template for it (``pdk_templates``, layout validation b3) gives that one, every other PDK the variant's own."""
    p = require(family)
    if p is None:
        return LEGACY_DIR / family / ('%s.json' % variant)
    rel = None
    try:
        v = p.variant(variant)
        rel = v.get('template')
        if pdk:
            rel = (v.get('pdk_templates') or {}).get(pdk) or rel
    except ValueError:
        pass
    return p.path(rel or 'templates/%s.json' % variant)


def _legacy_family(text):
    m = _LEGACY_TAIL.search(str(text))
    return m.group(1) if m else None


def resolve(ref):
    """Path of a template reference (``pack:``, ``core:``, a file path or an old data/layout path of a migrated family).
    An old path of a family whose layout pack is missing raises PackNotInstalled."""
    text = str(ref)
    if text.startswith('pack:'):
        return packs.resolve(text)
    if text.startswith('core:'):
        p = ROOT / text[5:]
        if not p.exists() and _EXTENDS_ID.match(text[5:]):
            fam, name = _EXTENDS_ID.match(text[5:]).groups()
            q = LEGACY_DIR / fam / (name if name.endswith('.json') else name + '.json')
            if q.exists():
                return q
        return p
    path = Path(text)
    if path.exists():
        return path
    alias = packs.legacy_ref(text)
    if alias:
        return packs.resolve(alias)
    fam = _legacy_family(text)
    if fam and not _legacy_dir(fam) and pack(fam) is None:
        raise packs.PackNotInstalled(fam, 'layout', 'template %s' % text)
    return path


def extends_path(ref):
    """Path of an ``extends`` reference: ``pack:`` / ``core:`` / a legacy id ``<family>/<name>`` / a path."""
    text = str(ref)
    if not text.startswith(('pack:', 'core:')):
        m = _EXTENDS_ID.match(text)
        if m and not text.endswith('.json'):
            return template_path(*m.groups())
    return resolve(text)


def logical(path):
    """Logical reference of a template file for records and options canonical forms: ``pack:<id>/<rel>`` inside an
    installed layout pack, else the repo-relative path (unchanged legacy spelling ``data/layout/<family>/<v>.json``),
    else the path as given."""
    try:
        p = resolve(path).resolve()
    except packs.PackNotInstalled:
        return str(path)
    for lp in packs.installed('layout'):
        base = lp.dir.resolve()
        if base in p.parents:
            return lp.ref(p.relative_to(base).as_posix())
    try:
        return str(p.relative_to(ROOT))
    except ValueError:
        return str(path)


def identity(family):
    """Job-key identity of the family's layout pack (id, version, files_sha256 digest); None for a legacy family.
    No path or root."""
    p = pack(family)
    if p is None:
        return None
    return {'id': p.id, 'version': p.version, 'files_sha256': p.manifest_digest()}


# ------------------------------------------------------------------------------------------------ merged resources

# Regression rows come from the layout packs only (api 1.29: the transition rows of murphy / lim / du, LEGACY_ROWS, moved
# into murphy.layout, lim.layout and du.layout). An unpacked legacy family contributes no rows.
def _core_rows():
    return []


# core vocabulary: generic names; packs add their structure-specific cells / aliases (``net_vocab``)
CORE_VOCAB = {
    # cell-name prefix -> module (layout.suggest); the longest matching prefix wins
    'CELL_MODULE': {'CT_': 'sca', 'CTU_': 'sca', 'CTB': 'sca', 'GM': 'gm', 'DECAP': 'decap', 'SHIELD': 'assembly',
                    'IND_': 'inductor', 'XSIDE_': 'xfmr'},
    # module cells checked one by one by `launch layout modules` (order kept)
    'MODULE_CELLS': ['CT_MAIN', 'GM', 'GM_N', 'GM_P', 'DECAP', 'INV', 'CTU_MAIN', 'CT_AUX', 'CTU_AUX'],
    # module cell -> params() block
    'MODULE_OF_CELL': {'CT_MAIN': 'sca', 'CT_AUX': 'sca', 'GM': 'gm', 'GM_N': 'gm', 'GM_P': 'gm', 'DECAP': 'decap'},
    # instance / device name -> connection-point use (NAMING.md 12.4)
    'USE_ALIAS': {'ISRC': 'ISRC'},
}
VOCAB_KEYS = tuple(CORE_VOCAB)


def _core_vocab():
    return [(copy.deepcopy(CORE_VOCAB), None)]


packs.register_core('regress_rows', _core_rows)
packs.register_core('net_vocab', _core_vocab)
packs.register_core('modules', lambda: [])


def _items(c):
    v = c.value
    if isinstance(v, dict) and 'rows' in v and isinstance(v['rows'], list):
        v = v['rows']
    return v if isinstance(v, list) else ([v] if isinstance(v, dict) else [])


def regress_rows():
    """Regression rows (tools/check_split_flow.py, lrcopt regress): every installed layout pack's ``regress_rows``,
    sorted by ``order``. Each row: ``row`` (``<family>/<name>``), ``family``,
    ``name``, ``template`` (Path), ``project_overrides``, ``checks``, ``lrcopt``, ``owner``."""
    out = []
    for c in packs.collect('regress_rows', 'layout'):
        for r in _items(c):
            fam, name = r['row'].split('/', 1)
            if c.pack is not None and fam != c.pack.family:
                continue                      # a pack only contributes its own family
            if c.pack is not None:
                tpl = c.pack.path(r['template']) if r.get('template') else template_path(fam, name)
            else:
                tpl = template_path(fam, name)
            out.append(dict(r, family=fam, name=name, template=tpl, owner=c.owner,
                            project_overrides=dict(r.get('project_overrides') or {}),
                            checks=list(r.get('checks') or ['split_flow']), lrcopt=bool(r.get('lrcopt'))))
    return sorted(out, key=lambda r: (r.get('order', 1000), r['row']))


def skipped_rows():
    """[{row, status: skipped, reason}] for every installed schematic family without layout rows (no layout pack and
    no legacy templates; e.g. Guo, or a family whose layout pack is removed)."""
    have = {r['family'] for r in regress_rows()}
    out = []
    for p in packs.installed('schematic'):
        if p.family in have:
            continue
        reason = 'PackNotInstalled: %s (no layout pack)' % packs.pack_id(p.family, 'layout')
        out.append({'row': '%s/*' % p.family, 'status': 'skipped', 'reason': reason})
    return out


def vocab(name):
    """Merged net vocabulary ``name`` (CELL_MODULE, MODULE_CELLS, MODULE_OF_CELL, USE_ALIAS): core first, then the
    installed layout packs by id. Dicts: first definition of a key wins (``verify`` reports a conflicting one); lists:
    order kept, duplicates dropped."""
    def build():
        acc = None
        for c in packs.collect('net_vocab', 'layout'):
            v = (c.value or {}).get(name) if isinstance(c.value, dict) else None
            if v is None:
                continue
            if isinstance(v, dict):
                acc = {} if acc is None else acc
                for k, x in v.items():
                    acc.setdefault(k, x)
            else:
                acc = [] if acc is None else acc
                for x in v:
                    if x not in acc:
                        acc.append(x)
        return acc if acc is not None else type(CORE_VOCAB[name])()
    return packs.derived(('layout-vocab', name), build)


def module_support():
    """{(family, variant): entry} of the module API (layout api 1.5) over the installed layout packs (``modules``)."""
    def build():
        out = {}
        for c in packs.collect('modules', 'layout'):
            fam = c.pack.family if c.pack is not None else None
            for e in _items(c):
                f = e.get('family') or fam
                if f and e.get('variant'):
                    out[(f, e['variant'])] = e
        return out
    return packs.derived('layout-modules', build)


try:
    from collections.abc import Mapping as _Mapping, Sequence as _Sequence, Set as _Set
except ImportError:  # pragma: no cover
    from collections import Mapping as _Mapping, Sequence as _Sequence, Set as _Set


class VocabDict(_Mapping):
    """Live read-only view of a merged dict vocabulary (re-read when the installed pack set changes)."""

    def __init__(self, name):
        self.name = name

    def __getitem__(self, k):
        return vocab(self.name)[k]

    def __iter__(self):
        return iter(vocab(self.name))

    def __len__(self):
        return len(vocab(self.name))

    def __repr__(self):
        return 'VocabDict(%s: %r)' % (self.name, vocab(self.name))


class VocabList(_Sequence):
    """Live read-only view of a merged list vocabulary."""

    def __init__(self, name):
        self.name = name

    def __getitem__(self, i):
        return vocab(self.name)[i]

    def __len__(self):
        return len(vocab(self.name))

    def __repr__(self):
        return 'VocabList(%s: %r)' % (self.name, vocab(self.name))


class PrefixTable(_Sequence):
    """Live (prefix, module) pairs of CELL_MODULE, longest prefix first (first match = longest match)."""

    def _rows(self):
        return sorted(vocab('CELL_MODULE').items(), key=lambda kv: -len(kv[0]))

    def __getitem__(self, i):
        return self._rows()[i]

    def __len__(self):
        return len(self._rows())

    def __repr__(self):
        return 'PrefixTable(%r)' % (self._rows(),)


class ModuleSupport(_Set):
    """Live set of (family, variant) with the module API (modules.SUPPORTED)."""

    def __contains__(self, x):
        return tuple(x) in module_support()

    def __iter__(self):
        return iter(sorted(module_support()))

    def __len__(self):
        return len(module_support())

    def __repr__(self):
        return 'ModuleSupport(%r)' % (sorted(module_support()),)


# ------------------------------------------------------------------------------------------------ verify / selftest

def _template_files(p):
    spec = p.provides.get('templates') or 'templates/*.json'
    specs = spec if isinstance(spec, list) else [spec]
    out = []
    for s in specs:
        out += sorted(x for x in p.dir.glob(s) if x.is_file()) if any(ch in s for ch in '*?[') else [p.path(s)]
    return out


def hook_names():
    from .engine import hooks
    importlib.import_module('vco_studio.layout.engine.core')      # registers xfmr_same's hooks too
    return set(hooks.REGISTRY)


def check(p):
    """Static errors of a layout pack: requires its schematic pack, mechanisms / hooks known to core, templates parse,
    extends stay inside the pack or core, variants have templates, params define nothing, modules / regress rows refer
    to own variants / templates, fixtures exist, vocabulary does not contradict core."""
    errs = []
    if not any(r.get('id') == p.family for r in p.manifest.get('requires') or []):
        errs.append('layout pack %s must require its schematic pack %s' % (p.id, p.family))
    sch = packs.get(p.family)
    pv = p.provides
    for m in pv.get('mechanisms') or []:
        if m not in MECHANISMS:
            errs.append('mechanism %s is not provided by core (%s)' % (m, ', '.join(sorted(MECHANISMS))))
    for v in p.variants():
        for m in v.get('mechanisms') or []:
            if m not in MECHANISMS:
                errs.append('variant %s: mechanism %s is not provided by core' % (v['id'], m))
        base = v.get('base_variant') or v['id']
        if sch is not None:
            try:
                sch.variant(base)
            except ValueError:
                errs.append('variant %s: schematic variant %s is not in pack %s' % (v['id'], base, sch.id))
    known = hook_names()
    for h in pv.get('hooks_used') or []:
        if h not in known:
            errs.append('hook %s is not a core hook point (%s)' % (h, ', '.join(sorted(known))))
    used_hooks = set()
    for f in _template_files(p):
        try:
            t = json.loads(f.read_text(encoding='utf-8'))
        except (OSError, ValueError) as e:
            errs.append('template %s: %s' % (f.name, e))
            continue
        ext = t.get('extends')
        if ext:
            if str(ext).startswith('pack:'):
                if not str(ext).startswith('pack:%s/' % p.id):
                    errs.append('template %s: extends %s crosses packs' % (f.name, ext))
            elif not str(ext).startswith('core:'):
                m = _EXTENDS_ID.match(str(ext))
                if m and m.group(1) != p.family:
                    errs.append('template %s: extends %s crosses packs' % (f.name, ext))
            try:
                if not extends_path(ext).is_file():
                    errs.append('template %s: extends %s not found' % (f.name, ext))
            except packs.PackNotInstalled as e:
                errs.append('template %s: %s' % (f.name, e))
        for h in t.get('hooks') or []:
            if isinstance(h, dict) and h.get('hook'):
                used_hooks.add(h['hook'])
    missing = used_hooks - set(pv.get('hooks_used') or [])
    if missing:
        errs.append('templates use hooks not declared in hooks_used: %s' % ', '.join(sorted(missing)))
    prm = pv.get('params')
    if isinstance(prm, dict) and prm.get('define'):
        errs.append('params.define is not supported (parameter definitions belong to core params.REGISTRY)')
    vids = {v['id'] for v in p.variants()}
    for e in pv.get('modules') or []:
        if isinstance(e, dict) and e.get('variant') not in vids:
            errs.append('modules: variant %s is not a variant of %s' % (e.get('variant'), p.id))
    rows = pv.get('regress_rows')
    rows = json.loads(p.path(rows).read_text(encoding='utf-8')) if isinstance(rows, str) else (rows or [])
    for r in rows:
        fam = str(r.get('row', '')).split('/')[0]
        if fam != p.family:
            errs.append('regress row %s is not of family %s' % (r.get('row'), p.family))
        if r.get('template') and not p.path(r['template']).is_file():
            errs.append('regress row %s: template %s missing' % (r.get('row'), r['template']))
    for f in list((pv.get('split') or {}).get('interface_fixtures') or []) + list(pv.get('fixtures') or []):
        if not p.path(f).is_file():
            errs.append('fixture %s missing' % f)
    errs += generator_errors(p)
    nv = pv.get('net_vocab') or {}
    for k, v in (nv.items() if isinstance(nv, dict) else []):
        if k.startswith('_'):
            continue                                   # a note
        if k not in VOCAB_KEYS:
            errs.append('net_vocab.%s is not a vocabulary (%s)' % (k, ', '.join(VOCAB_KEYS)))
        elif isinstance(v, dict):
            core = CORE_VOCAB[k]
            for kk, x in v.items():
                if kk in core and core[kk] != x:
                    errs.append('net_vocab.%s[%s] = %r contradicts core %r' % (k, kk, x, core[kk]))
    return errs


def _recipes(p):
    spec = p.provides.get('template_generators')
    if not spec:
        return []
    specs = spec if isinstance(spec, list) else [spec]
    out = []
    for x in specs:
        out += sorted(f for f in p.dir.glob(x) if f.is_file()) if any(ch in x for ch in '*?[') else [p.path(x)]
    return out


def generator_errors(p, keep=None):
    """Re-generate the pack's generated templates (``provides.template_generators``: recipes
    ``generators/<name>.json`` naming a core generator, its function, the template, an optional seed and the sha256)
    into a scratch copy and compare: generator output == recipe sha256 == the pack's template. Python only.
    ``keep``: directory to leave the scratch output in (debugging)."""
    import importlib.util
    import shutil
    import tempfile
    errs = []
    recipes = _recipes(p)
    if not recipes:
        return errs
    work = Path(keep) if keep else Path(tempfile.mkdtemp(prefix='vco-layout-gen-verify-'))
    try:
        mods = {}
        for f in recipes:
            try:
                doc = json.loads(f.read_text(encoding='utf-8'))
            except (OSError, ValueError) as e:
                errs.append('template_generators %s: %s' % (f.name, e))
                continue
            if doc.get('schema') != GENERATOR_SCHEMA:
                errs.append('template_generators %s: schema %r (want %s)' % (f.name, doc.get('schema'), GENERATOR_SCHEMA))
                continue
            gen = str(doc.get('generator') or '')
            if not gen.startswith('core:') or not (ROOT / gen[5:]).is_file():
                errs.append('template_generators %s: generator %s is not a core file' % (f.name, gen))
                continue
            if gen not in mods:
                spec = importlib.util.spec_from_file_location('_layout_generator_%d' % len(mods), str(ROOT / gen[5:]))
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                mods[gen] = mod
            mod = mods[gen]
            for o in doc.get('outputs') or []:
                tpl, fn = o.get('template') or '', o.get('function')
                rel = '%s/%s' % (p.family, Path(tpl).name)
                if getattr(mod, 'FUNCTIONS', {}).get(rel) != fn:
                    errs.append('template_generators %s: %s is not generated by %s()' % (f.name, tpl, fn))
                    continue
                dest = work / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                if dest.exists():
                    dest.unlink()
                if o.get('seed'):
                    shutil.copy2(str(p.path(o['seed'])), str(dest))
                try:
                    mod.generate(rel, work)
                except Exception as e:  # noqa: BLE001 - reported as a verify error
                    errs.append('template_generators %s: %s() failed: %s' % (f.name, fn, e))
                    continue
                got = hashlib.sha256(dest.read_bytes()).hexdigest()
                have = hashlib.sha256(p.path(tpl).read_bytes()).hexdigest() if p.path(tpl).is_file() else None
                if got != o.get('sha256'):
                    errs.append('template_generators %s: %s() output sha256 %s != recipe %s' % (f.name, fn, got[:12], o.get('sha256')))
                if have != got:
                    errs.append('template_generators %s: %s differs from the generator output (regenerate: python %s)'
                                % (f.name, tpl, gen[5:]))
    finally:
        if not keep:
            shutil.rmtree(str(work), ignore_errors=True)
    return errs


def template_sha(family, variant, template=None):
    from . import floorplan
    from .api import _sha_ordered
    return _sha_ordered(floorplan.load_template(family, variant, template))


def _plan(case, p, work, cache=None):
    """One selftest case: default design of the case, `layout plan` (Python only), normalised plan.il sha256 and the
    split interface section hashes."""
    import subprocess
    import sys
    from .. import catalog, generator
    from . import floorplan
    variant = case['variant']
    tpl = p.path(case['template']) if case.get('template') else None
    # the design of a layout-only variant / derived template is its base variant (template ``variant`` field)
    design_variant = floorplan.load_template(p.family, variant, str(tpl) if tpl else None).get('variant') or variant
    proj = catalog.default_project(p.family, design_variant, case.get('pdk', 'demo_a'), **(case.get('project_args') or {}))
    proj.update(case.get('project_overrides') or {})
    gen = work / ('gen-' + case['id'])
    generator.generate(proj, gen)
    from .ctx import design_pdk, load_rules
    rules = load_rules(design_pdk(gen), generated=gen)
    if rules.get('offline_example'):
        return _example_plan(case, p, gen, tpl, rules)
    out = work / ('plan-' + case['id'])
    argv = [sys.executable, str(ROOT / 'run.py'), 'layout', 'plan', str(gen), '--out', str(out)]
    if cache:
        argv += ['--cache', str(cache)]
    if tpl is not None:
        argv += ['--template', str(tpl)]
    if case.get('hierarchy') == 'flat':
        argv += ['--hierarchy', 'flat']
    elif case.get('hierarchy') == 'split':
        argv += ['--interface']
        if case.get('pin_mode'):
            argv += ['--pin-mode', case['pin_mode']]
    r = subprocess.run(argv, cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    if r.returncode:
        return {'error': (r.stderr or r.stdout)[-600:]}
    text = (out / 'plan.il').read_text().replace(str(out), '<OUT>')
    res = {'template_sha': template_sha(p.family, variant, str(tpl) if tpl else None),
           'plan_il_sha256': hashlib.sha256(text.encode()).hexdigest()}
    if case.get('hierarchy') == 'split':
        iface = json.loads((out / 'interface.json').read_text())
        res['sections'] = selftest_sections(iface)
    return res


def _example_plan(case, pack, generated, template_path, rules):
    """Check portable inputs with the demo stack. Physical coil drawing needs Flux."""
    from .. import native
    from . import design, floorplan
    from . import xfmr_same  # noqa: F401 - register transformer template hooks
    from .engine import template
    family, variant = pack.family, case['variant']
    path = str(template_path) if template_path else None
    tpl = floorplan.load_template(family, variant, path, pdk=rules['pdk'])
    top = 'VCO_DUT'
    phys = design.physical(generated, top, rules)
    expanded = template.expand(tpl, phys) if template.is_v2(tpl) else tpl
    problems = template.validate(expanded)
    if problems:
        return {'error': problems}
    from .api import _sha_ordered
    result = {'template_sha': template_sha(family, variant, path),
              'expanded_template_sha': _sha_ordered(expanded),
              'physical_cells_sha': _sha_ordered(phys['cells'])}
    if case.get('hierarchy') == 'split':
        target = {'library': 'DemoExport', 'cell': top, 'workspace': str(generated.parent)}
        receipt = native.export_generated(generated, target, generated / 'native', hierarchy='split', no_layout=True)
        result['logical_hierarchy'] = receipt['hierarchy']
    return result


def selftest_sections(iface):
    """Split section hashes recorded by the layout selftest: active and top_assembly as the interface states them;
    passive recomputed without the pinned Flux revision (``magnets[].flux_revision``), so a re-pin that leaves the
    geometry alone does not fail the selftest -- what a new Flux changes shows in the geometry and assembly hashes."""
    from .hier import section_hash
    out = {k: iface[k]['hash'] for k in ('active', 'top_assembly')}
    sec = {k: v for k, v in iface['passive'].items() if k != 'hash'}
    sec['magnets'] = [{k: v for k, v in m.items() if k != 'flux_revision'} if isinstance(m, dict) else m
                      for m in sec.get('magnets') or []]
    out['passive'] = section_hash(sec)
    return out


def selftest(p, write=False, cache=None, only=None):
    """Run the pack's selftest (``provides.selftest``): every case's template hash, Python plan.il sha256 (output
    directory replaced by <OUT>) and split section hashes (passive without the Flux revision, ``selftest_sections``)
    against the recorded values. ``write``: record them;
    ``only``: case ids to run (default all)."""
    import shutil
    import tempfile
    rel = p.provides.get('selftest')
    if not rel:
        return {'status': 'not_declared', 'cases': []}
    f = p.path(rel)
    doc = json.loads(f.read_text(encoding='utf-8'))
    work = Path(tempfile.mkdtemp(prefix='vco-layout-selftest-'))
    rows, bad = [], []
    try:
        for case in doc.get('cases') or []:
            if only is not None and case['id'] not in only:
                continue
            got = _plan(case, p, work, cache)
            want = case.get('expect') or {}
            if write and 'error' not in got:
                case['expect'] = got
                ok = True
            else:
                ok = 'error' not in got and got == want
            rows.append({'id': case['id'], 'ok': ok, 'got': got, 'expect': want})
            if not ok:
                bad.append(case['id'])
    finally:
        shutil.rmtree(str(work), ignore_errors=True)
    if write:
        f.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
    return {'status': 'ok' if not bad else 'failed', 'failed': bad, 'cases': rows}
