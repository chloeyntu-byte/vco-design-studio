"""Structure packs: the registry of installed structure families (docs/PACKS.md, schemas ``vco.pack.v2`` and ``v1``).

DS uses schematic packs (``<root>/schematic/<family>/``). Each pack holds a manifest and its topologies,
schematic and UI specs, paper figures and notes. Packs of the other registered kinds (``packkit.KINDS``) belong to other
tools: DS lists their metadata and never checks, loads or changes them.

Pack roots, searched in order (first hit wins per id; a pack shadowed from a lower-priority root is a warning listed by
``launch pack list`` with both roots; two packs with one id at the same priority level are an error):
  1. ``$VCO_PACKS_PATH`` (os.pathsep-separated),
  2. ``packs_dirs`` of the site profile (config/site.json or $VCO_SITE; relative entries are repo-relative),
  3. ``<repo>/packs`` (bundled; disabled with ``VCO_PACKS_BUNDLED=0``).

    packs.installed(kind=None)        -> [Pack] in UI order (order, id)
    packs.get(id)                     -> Pack or None
    packs.require(family, kind)       -> Pack, else PackNotInstalled(family, kind)
    packs.families(kind='schematic')  -> [Pack] ordered by ``order``
    packs.collect(resource, kind=None)-> [Contribution] core part first, then packs by id
    packs.resolve(ref)                -> Path of ``pack:<id>/<rel>``, ``core:<rel>`` or a legacy repo path
    packs.reload()                    -> drop the cache (tests, UI after install/remove)

The rules every tool shares (ids, version ranges, manifest check, files_sha256, zips, list rows) are the vendored
``vco_shared.packkit``; this module is the registry of DS.

Pack paths never enter a design identity (graph_hash, physical_identity, binding_identity, template hashes, job keys);
logical references use ``pack:<id>/<rel>``. ``Pack.provenance()`` is for records only (never hashed).
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
import zipfile
from collections import namedtuple
from pathlib import Path, PurePosixPath

from .vendored import packkit

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = packkit.SCHEMA          # written by ``pack new``; v1 manifests stay readable
SCHEMA_FILE = ROOT / 'data' / 'schemas' / 'vco.pack.v1.schema.json'     # the sections of a schematic pack (v1 and v2)
OWN = 'schematic'                # the kind DS checks and loads
KINDS = tuple(packkit.KINDS)
EXTERNAL_LAYOUT = 'Layout pack — used by the separate layout tool, not by DS.'
# A kind whose packs another part of this package checks: kind -> its module (a name for common.optional()), with
# ``validate_manifest(manifest, directory) -> [errors]``, ``verify(pack) -> {'checks': {...}, 'errors': [...]}`` and
# ``api_versions() -> {interface: version}``. With the module installed the commands that work on one pack (verify,
# install, remove, export, --write-manifest) accept the kind; without it they answer `external`. The registry itself
# (the list, its errors and warnings) treats the kind as another tool's either way.
HANDLERS = {'autodesign': 'autodesign.recipes'}
BUNDLED = ROOT / 'packs'
RESOLVE_SCHEMA = 'vco.pack.resolve.v1'
MANIFEST = packkit.MANIFEST

Contribution = namedtuple('Contribution', 'owner pack value path')


class PackNotInstalled(ValueError, LookupError):
    """A structure family (or one of its packs) is not installed. Subclass of ValueError so every existing
    `unknown family` handler (CLI invalid_request, audit scripts) keeps catching it."""

    def __init__(self, family, kind='schematic', detail=None):
        self.family, self.kind = family, kind
        self.pack_id = pack_id(family, kind)
        msg = ('Unknown topology family: %s; ' % family) if kind == 'schematic' else ''
        msg += 'structure pack %s (pack %r, kind %s) is not installed' % (family, self.pack_id, kind)
        if detail:
            msg += ': ' + detail
        msg += ('. Install it with `launch pack install <dir|zip>` or add its pack root to $VCO_PACKS_PATH or '
                'config/site.json packs_dirs; `launch pack list` shows what is installed.')
        super().__init__(msg)


def pack_id(family, kind='schematic'):
    suffix = packkit.KINDS[kind][0] if kind in packkit.KINDS else ''
    return family if str(family).endswith(suffix) else family + suffix


def kind_of(id):
    """The kind a pack id names by its suffix (``schematic`` without a registered one)."""
    return packkit.split_id(id)[1] or OWN


def external_message(kind):
    """Why DS does not handle a pack of this kind; None for the kind DS loads."""
    if kind == OWN:
        return None
    if kind == 'layout':
        return EXTERNAL_LAYOUT
    return 'Pack of kind %s — used by %s, not by DS.' % (kind, packkit.KINDS[kind][1] or 'other tools')


def handler(kind):
    """The module that checks the packs of ``kind`` for the pack commands (HANDLERS), when that part is installed; None
    for the kind DS loads itself and for every other kind."""
    name = HANDLERS.get(kind)
    if name is None:
        return None
    from .common import optional
    return optional(name)


def _external(id, handled=True):
    """The answer of the pack commands for a pack of another tool; None for a schematic pack id and, unless ``handled``
    is false (a command only schematic packs have), for a kind whose handler is installed."""
    kind = kind_of(id)
    message = external_message(kind)
    if message is None or (handled and handler(kind) is not None):
        return None
    return {'id': id, 'status': 'external', 'message': message}


def _not_installed(id):
    """The error of a pack command for an id no installed pack has (a schematic family, or ``<name>.<kind>``)."""
    name, kind = packkit.split_id(id)
    return PackNotInstalled(name if kind else id, kind or OWN)


def requirement_problem(req, found):
    """Why one ``requires`` entry is not met by the packs ``found`` ({id: Pack}); None when it is."""
    have = found.get(req['id'])
    if have is None:
        return '%s, which is not installed' % req['id']
    if packkit.version_ok(have.version, req.get('version')):
        return None
    return '%s %s, installed is %s' % (req['id'], req['version'], have.version)


# ------------------------------------------------------------------------------------------------ roots

def bundled_enabled():
    return os.environ.get('VCO_PACKS_BUNDLED', '1').strip().lower() not in ('0', 'no', 'false', 'off')


def roots():
    """[(label, Path)] in search order."""
    out = []
    for p in os.environ.get('VCO_PACKS_PATH', '').split(os.pathsep):
        if p.strip():
            out.append(('env', Path(p).expanduser()))
    try:
        from .site import load
        site_dirs = load().get('packs_dirs') or []
    except Exception:  # noqa: BLE001 - a broken site profile must not hide the bundled packs
        site_dirs = []
    for p in site_dirs:
        q = Path(str(p).replace('@repo', str(ROOT))).expanduser()
        out.append(('site', q if q.is_absolute() else ROOT / q))
    from . import overlay
    if overlay.root() is not None:
        out.append(('private', overlay.root() / 'packs'))
    if bundled_enabled():
        out.append(('bundled', BUNDLED))
    seen, uniq = set(), []
    for label, p in out:
        key = str(p.resolve()) if p.exists() else str(p)
        if key not in seen:
            seen.add(key)
            uniq.append((label, p))
    return uniq


# ------------------------------------------------------------------------------------------------ Pack

class Pack:
    def __init__(self, directory, manifest, root, source):
        self.dir = Path(directory)
        self.manifest = manifest
        self.root = Path(root)
        self.source = source
        self.id = manifest['id']
        self.kind = manifest['kind']
        self.family = manifest['family']
        self.version = manifest.get('version', '0.0.0')
        self.block = manifest.get('block') or packkit.DEFAULT_BLOCK
        self.order = manifest.get('order', 1000)
        self.provides = manifest.get('provides') or {}
        self._hooks = None
        self.supplements = []        # [(directory, supplement manifest)] merged by _load (docs/OVERLAY.md)

    def add_supplement(self, directory, data):
        """Merge a data supplement (``supplement.json``): its files overlay the pack's by relative path (not the
        variant files, not code) and its ``provides`` adds the resources / knowledge entries the pack does not
        declare. Never part of the pack identity (files_sha256)."""
        self.supplements.append((Path(directory), data))
        prov = dict(self.provides)
        for key, value in (data.get('provides') or {}).items():
            if key not in prov:
                prov[key] = value
            elif isinstance(prov[key], dict) and isinstance(value, dict):
                prov[key] = dict(value, **prov[key])
        self.provides = prov

    def _fixed(self, rel):
        if rel.endswith('.py') or rel == MANIFEST:
            return True
        if any(m.get('replace_variant_files') for _, m in self.supplements):
            return False             # the supplement carries its own (site-verified) variant files
        for v in self.manifest.get('provides', {}).get('variants') or []:
            if rel in [v.get(k) for k in ('topology', 'schematic', 'ui', 'template')]:
                return True
        return False

    def glob(self, pattern):
        """Files matching a pack-relative glob in the pack and its supplements (a supplement's file wins)."""
        rels = {f.relative_to(self.dir).as_posix() for f in self.dir.glob(pattern) if f.is_file()}
        for d, _ in self.supplements:
            rels |= {f.relative_to(d).as_posix() for f in d.glob(pattern) if f.is_file() and f.suffix != '.py'}
        return [self.path(r) for r in sorted(rels)]

    def __repr__(self):
        return 'Pack(%s %s @ %s)' % (self.id, self.version, self.dir)

    def text(self, key, lang='en'):
        v = self.manifest.get(key)
        if isinstance(v, dict):
            return v.get(lang) or v.get('en') or v.get('zh') or next((x for x in v.values() if x), '')
        return v or ''

    def path(self, rel):
        """Absolute path of a file inside the pack (no escape outside the pack folder)."""
        rel = str(rel)
        p = (self.dir / rel).resolve()
        base = self.dir.resolve()
        if p != base and base not in p.parents:
            raise ValueError('path %r escapes pack %s' % (rel, self.id))
        if self.supplements and not self._fixed(rel):
            for d, _ in reversed(self.supplements):
                q = (d / rel).resolve()
                if q.is_file() and d.resolve() in q.parents:
                    return q
        return p

    def ref(self, rel):
        return 'pack:%s/%s' % (self.id, str(rel).lstrip('/'))

    def variants(self):
        return list(self.provides.get('variants') or [])

    def variant(self, variant=None):
        """The variant entry (default: the first one); ValueError for an unknown variant."""
        vs = self.variants()
        if not vs:
            raise ValueError('pack %s declares no variants' % self.id)
        if variant is None:
            return vs[0]
        hit = next((v for v in vs if v['id'] == variant), None)
        if hit is None:
            raise ValueError('Unknown family variant: %s (pack %s has %s)' % (variant, self.id, ', '.join(v['id'] for v in vs)))
        return hit

    def file_for(self, variant, key):
        """Path of a variant's file (``topology``, ``schematic``, ``ui``, ``template``) or None when not declared."""
        rel = self.variant(variant).get(key)
        return self.path(rel) if rel else None

    def template(self, variant):
        """Layout template of a variant (layout packs): ``variants[].template`` or ``templates/<variant>.json``."""
        try:
            rel = self.variant(variant).get('template')
        except ValueError:
            rel = None
        p = self.path(rel or 'templates/%s.json' % variant)
        if not p.is_file():
            raise FileNotFoundError('pack %s has no layout template for variant %s (%s)' % (self.id, variant, p))
        return p

    def coefficients(self):
        """Per-PDK x structure numbers (``provides.coefficients`` -> coefficients.json); {} when absent (part B)."""
        rel = self.provides.get('coefficients')
        if not rel:
            return {}
        p = self.path(rel)
        return json.loads(p.read_text(encoding='utf-8')) if p.is_file() else {}

    def hook(self, name, default=None):
        """A named hook of this pack's Python module (``provides.hooks``), or ``default``."""
        mod = self._hook_module()
        return getattr(mod, name, default) if mod is not None else default

    def _hook_module(self):
        if self._hooks is not None:
            return self._hooks or None
        rel = self.provides.get('hooks')
        if not rel:
            self._hooks = False
            return None
        init = self.path(rel)
        if init.is_dir():
            init = init / '__init__.py'
        name = 'vco_packs.' + self.id.replace('.', '_')
        if 'vco_packs' not in sys.modules:
            import types
            pkg = types.ModuleType('vco_packs')
            pkg.__path__ = []
            sys.modules['vco_packs'] = pkg
        spec = importlib.util.spec_from_file_location(name, init, submodule_search_locations=[str(init.parent)])
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        self._hooks = mod
        return mod

    def has_code(self):
        return bool(self.provides.get('hooks')) or any(self.dir.rglob('*.py'))

    def manifest_digest(self):
        """sha256 of the files manifest (canonical JSON of files_sha256); None when the pack has none."""
        return packkit.files_digest(self.manifest)

    def provenance(self):
        """Record of the pack used (autosize.json, freeze.json, delivery.json, native receipts). Never hashed."""
        out = {'id': self.id, 'kind': self.kind, 'version': self.version, 'files_sha256': self.manifest_digest(),
               'root': str(self.root), 'source': self.source}
        if self.supplements:
            out['supplements'] = [{'path': str(d), 'version': m.get('version')} for d, m in self.supplements]
        return out

    def summary_row(self):
        row = {'id': self.id, 'kind': self.kind, 'family': self.family, 'version': self.version, 'order': self.order,
                'name': self.text('name'), 'variants': [v['id'] for v in self.variants()], 'root': str(self.root),
                'source': self.source, 'path': str(self.dir), 'hooks': bool(self.provides.get('hooks')),
                'schema': self.manifest['schema'], 'block': self.block, 'code': self.has_code(),
                'license': self.manifest.get('license'), 'provides': self.manifest.get('provides') or {}}

        if self.kind != OWN:
            row.update(status='external', message=external_message(self.kind))
        return row


# ------------------------------------------------------------------------------------------------ discovery + cache

_CACHE = {'sig': None, 'state': None}


def _scan_candidates():
    out = []
    for label, root in roots():
        for kind in KINDS:
            kdir = root / kind
            if not kdir.is_dir():
                continue
            for d in sorted(kdir.iterdir()):
                m = d / MANIFEST
                if m.is_file():
                    out.append((label, root, kind, d, m))
    return out


SUPPLEMENT = 'supplement.json'
SUPPLEMENT_SCHEMA = 'vco.pack.supplement.v1'


def _scan_supplements():
    out = []
    for label, root in roots():
        for kind in KINDS:
            kdir = root / kind
            if not kdir.is_dir():
                continue
            for d in sorted(kdir.iterdir()):
                m = d / SUPPLEMENT
                if m.is_file():
                    out.append((label, root, kind, d, m))
    return out


def _signature():
    sig = [os.environ.get('VCO_PACKS_PATH', ''), bundled_enabled()]
    for label, root in roots():
        sig.append(str(root))
        for kind in KINDS:
            kdir = root / kind
            try:
                sig.append(kdir.stat().st_mtime_ns)
            except OSError:
                sig.append(None)
                continue
            for d in sorted(kdir.iterdir()):
                for name in (MANIFEST, SUPPLEMENT):
                    try:
                        sig.append((d.name, name, (d / name).stat().st_mtime_ns))
                    except OSError:
                        pass
    return tuple(sig)


def _schema():
    return json.loads(SCHEMA_FILE.read_text(encoding='utf-8'))


def _foreign_problems(manifest, directory, kind):
    """What keeps DS from listing a pack of another tool: only the fields the list shows. That tool checks the rest."""
    if not isinstance(manifest, dict):
        return ['$: not an object']
    errs = ['no %s' % k for k in ('schema', 'id', 'kind', 'family') if not isinstance(manifest.get(k), str)]
    if not errs and (manifest['kind'] != kind or manifest['id'] != pack_id(manifest['family'], kind)
                     or Path(directory).name != manifest['family']):
        errs.append('id %s, kind %s, family %s do not match the folder %s/%s'
                    % (manifest['id'], manifest['kind'], manifest['family'], kind, Path(directory).name))
    return errs


def validate_manifest(manifest, directory=None, kind=None):
    """Errors of one pack.json of a schematic pack ([] = valid): the shared rules, DS's sections, declared files."""
    from .schemacheck import validate
    errs = packkit.validate(manifest, directory) or validate(dict(manifest, schema=packkit.SCHEMA_V1), _schema())
    if errs:
        return errs
    if kind is not None and manifest['kind'] != kind:
        errs.append('pack of kind %s found under %s/' % (manifest['kind'], kind))
    if directory is not None:
        for v in (manifest.get('provides') or {}).get('variants') or []:
            for key in ('topology', 'schematic', 'ui', 'template'):
                if v.get(key) and not (Path(directory) / v[key]).is_file():
                    errs.append('variant %s: %s file %s missing' % (v['id'], key, v[key]))
            for pdk, rel in (v.get('pdk_templates') or {}).items():
                if not (Path(directory) / rel).is_file():
                    errs.append('variant %s: pdk_templates.%s file %s missing' % (v['id'], pdk, rel))
    return errs


def _load():
    sig = _signature()
    if _CACHE['sig'] == sig and _CACHE['state'] is not None:
        return _CACHE['state']
    found, errors, duplicates, warnings = {}, [], [], []

    def problem(kind, d, text):
        """An error for a pack DS loads; a pack of another tool never makes the registry fail."""
        if kind == OWN:
            errors.append({'path': str(d), 'error': text})
        else:
            warnings.append({'path': str(d), 'warning': '%s pack not listed: %s' % (kind, text)})

    for label, root, kind, d, m in _scan_candidates():
        try:
            manifest = json.loads(m.read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            problem(kind, d, 'unreadable pack.json: %s' % exc)
            continue
        errs = validate_manifest(manifest, d, kind) if kind == OWN else _foreign_problems(manifest, d, kind)
        if errs:
            problem(kind, d, '; '.join(errs))
            continue
        if manifest['id'] in found:
            first = found[manifest['id']]
            # a pack in a higher-priority root (env before site before bundled) shadows the lower one: a warning, listed
            # with both roots; two packs with one id at the same priority level are an error
            same_level = first.source == label and kind == OWN
            duplicates.append({'id': manifest['id'], 'used': str(first.dir), 'used_root': str(first.root),
                               'used_source': first.source, 'shadowed': str(d), 'shadowed_root': str(root),
                               'shadowed_source': label, 'level': 'error' if same_level else 'warning'})
            if same_level:
                errors.append({'path': str(d), 'error': 'duplicate pack id %s at the same priority level (%s; used: %s)'
                               % (manifest['id'], label, first.dir)})
            else:
                warnings.append({'path': str(d), 'warning': 'pack %s (%s root %s) is shadowed by %s (%s root %s)'
                                 % (manifest['id'], label, root, first.dir, first.source, first.root)})
            continue
        found[manifest['id']] = Pack(d, manifest, root, label)
    # Data supplements of installed packs (private overlay data next to a shared pack; docs/OVERLAY.md).
    def refused(kind, d, text):
        """A supplement that is not merged: an error beside a pack DS loads, a warning beside a pack of another tool
        (that pack is still listed, without the supplement's data)."""
        if kind == OWN:
            errors.append({'path': str(d), 'error': text})
        else:
            warnings.append({'path': str(d), 'warning': '%s supplement not merged: %s' % (kind, text)})

    for label, root, kind, d, m in _scan_supplements():
        try:
            data = json.loads(m.read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            refused(kind, d, 'unreadable %s: %s' % (SUPPLEMENT, exc))
            continue
        sid = pack_id(d.name, kind)
        if not isinstance(data, dict) or data.get('schema') != SUPPLEMENT_SCHEMA or data.get('id') != sid:
            refused(kind, d, '%s must have schema %s and id %s' % (SUPPLEMENT, SUPPLEMENT_SCHEMA, sid))
            continue
        if any(d.rglob('*.py')):
            refused(kind, d, 'a pack supplement carries data only (no Python files)')
            continue
        if sid not in found:
            warnings.append({'path': str(d), 'warning': 'supplement for %s, which is not installed (ignored)' % sid})
            continue
        found[sid].add_supplement(d, data)
    # Check dependencies of the schematic packs DS loads.
    changed = True
    while changed:
        changed = False
        for p in list(found.values()):
            if p.kind != OWN:
                continue
            for req in p.manifest.get('requires') or []:
                unmet = requirement_problem(req, found)
                if unmet:
                    errors.append({'path': str(p.dir), 'error': 'pack %s requires %s (pack not loaded)' % (p.id, unmet)})
                    found.pop(p.id, None)
                    changed = True
                    break
    state = {'packs': found, 'errors': errors, 'duplicates': duplicates, 'warnings': warnings, 'derived': {}}
    _CACHE.update(sig=sig, state=state)
    return state


def reload():
    _CACHE.update(sig=None, state=None)
    from . import site
    site.reset_cache()


def _sorted(items):
    return sorted(items, key=lambda p: (p.order, p.id))


def installed(kind=None):
    return _sorted(p for p in _load()['packs'].values() if kind is None or p.kind == kind)


def get(id):
    return _load()['packs'].get(id)


def has(family, kind='schematic'):
    return get(pack_id(family, kind)) is not None


def require(family, kind='schematic'):
    p = get(pack_id(family, kind))
    if p is None:
        raise PackNotInstalled(family, kind)
    return p


def families(kind='schematic'):
    return installed(kind)


def errors():
    return list(_load()['errors'])


def warnings():
    """Non-fatal registry notes: packs shadowed by a pack of the same id in a higher-priority root."""
    return list(_load()['warnings'])


def derived(name, build):
    """``build()`` cached until the installed pack set changes (merged cards, coefficient tables ...)."""
    cache = _load()['derived']
    if name not in cache:
        cache[name] = build()
    return cache[name]


def drop_derived(name=None):
    st = _CACHE['state']
    if st is not None:
        if name is None:
            st['derived'].clear()
        else:
            st['derived'].pop(name, None)


def setting(family, section, key, default=None):
    """A per-family setting of the schematic pack manifest (``pack.json`` ``<section>.<key>``), ``default`` when the pack
    or the setting is absent. Sections: ``ui`` (UI flags), ``flags`` (flow flags), ``native`` (native export),
    ``guidance`` (mechanism proposal)."""
    pack = get(pack_id(family, 'schematic')) if family else None
    if pack is None:
        return default
    return (pack.manifest.get(section) or {}).get(key, default)


# ------------------------------------------------------------------------------------------------ shared resources

# Core part of each merged resource: name -> callable returning a list of (value, path). Part B registers cards,
# evidence, lookup, limits ...; layout registers regress_rows, net_vocab, modules.
CORE_RESOURCES = {}


def register_core(name, provider):
    CORE_RESOURCES[name] = provider


def _load_file(p):
    if p.suffix == '.jsonl':
        return [json.loads(line) for line in p.read_text(encoding='utf-8').splitlines() if line.strip()]
    if p.suffix == '.json':
        return json.loads(p.read_text(encoding='utf-8'))
    return p.read_text(encoding='utf-8')


def _expand(pack, spec):
    """Contributions of one ``provides`` entry: a relative file path (loaded), a glob (each file), a list of those, or
    inline data."""
    if isinstance(spec, str):
        if any(ch in spec for ch in '*?['):
            return [(_load_file(p), p) for p in pack.glob(spec)]
        p = pack.path(spec)
        if p.is_file():
            return [(_load_file(p), p)]
        if p.is_dir():
            return [(None, p)]
        return [(spec, None)]
    if isinstance(spec, list) and spec and all(isinstance(x, str) for x in spec):
        out = []
        for x in spec:
            out += _expand(pack, x)
        return out
    return [(spec, None)]


def collect(resource, kind=None):
    """Every contribution to a shared resource: the core part first, then each installed pack by id."""
    out = []
    provider = CORE_RESOURCES.get(resource)
    if provider is not None:
        for value, path in provider():
            out.append(Contribution('core', None, value, path))
    for p in sorted(installed('schematic') if kind in (None, 'schematic') else (), key=lambda p: p.id):
        if resource in p.provides:
            for value, path in _expand(p, p.provides[resource]):
                out.append(Contribution(p.id, p, value, path))
    return out


def _core_papers():
    from . import overlay
    p = overlay.path('data/papers/index.json')
    return [(json.loads(p.read_text(encoding='utf-8')), p)] if p.is_file() else []


register_core('papers', _core_papers)


def papers():
    """Merged paper records (vco.papers.v1 ``papers`` lists); each figure path is resolved to the owning pack."""
    out = []
    for c in collect('papers', 'schematic'):
        if not isinstance(c.value, dict):
            continue
        base = (c.path.parent if c.path else ROOT / 'data' / 'papers')
        for paper in c.value.get('papers') or []:
            out.append(dict(paper, _figures_dir=str(base / 'figures'), _owner=c.owner))
    return out


# ------------------------------------------------------------------------------------------------ coefficients / hooks

ANY_PDK = '*'


def coefficient_table(key):
    """{pdk: {'<family>/<variant>' | '<family>': value}} of one coefficient over the installed schematic packs (pack id
    order). ``coefficients.json`` schema: ``{pdk | "*": {"<family>/<variant>" | "family": {key: value}}}``; a pack's
    ``family`` entry is keyed by its family id, entries naming another family are ignored (``verify`` reports them);
    top-level keys starting with ``_`` are notes."""
    def build():
        out = {}
        # optional core table data/coefficients.json (same schema; may also hold a PDK-wide "default" entry),
        # read from the private overlay root when the repository has none (docs/OVERLAY.md)
        from . import overlay
        core = overlay.path('data/coefficients.json')
        for pdk, by in sorted((json.loads(core.read_text(encoding='utf-8')) if core.is_file() else {}).items()):
            if pdk.startswith('_') or not isinstance(by, dict):
                continue
            for struct, vals in by.items():
                if isinstance(vals, dict) and key in vals:
                    out.setdefault(pdk, {})[struct] = vals[key]
        for p in sorted(installed('schematic'), key=lambda p: p.id):
            for pdk, by in sorted(p.coefficients().items()):
                if pdk.startswith('_') or not isinstance(by, dict):
                    continue
                for struct, vals in by.items():
                    if not isinstance(vals, dict) or key not in vals:
                        continue
                    if struct != 'family' and struct.split('/')[0] != p.family:
                        continue
                    out.setdefault(pdk, {})[p.family if struct == 'family' else struct] = vals[key]
        return out
    return derived('coefficients:' + key, build)


def coefficient_errors(pack):
    errs = []
    for pdk, by in pack.coefficients().items():
        if pdk.startswith('_'):
            continue
        if not isinstance(by, dict):
            errs.append('coefficients[%s] must be an object' % pdk)
            continue
        for struct in by:
            if struct != 'family' and struct.split('/')[0] != pack.family:
                errs.append('coefficients[%s][%s] names another family than %s' % (pdk, struct, pack.family))
    return errs


try:
    from collections.abc import Mapping as _Mapping
except ImportError:  # pragma: no cover
    from collections import Mapping as _Mapping


class CoefficientTable(_Mapping):
    """Read-only, live view of one per-structure coefficient: the core values (defaults, the no-pack fallback) updated
    with the installed packs' values. ``pdk=None``: ``{pdk: {structure: value}}``; ``pdk='*'`` (PDK-independent):
    ``{structure: value}``. Re-read when the installed pack set changes."""

    def __init__(self, key, core=None, pdk=None):
        self.key, self.core, self.pdk = key, dict(core or {}), pdk

    def _data(self):
        def build():
            t = coefficient_table(self.key)
            if self.pdk is not None:
                return dict(self.core, **t.get(self.pdk, {}))
            out = {k: dict(v) if isinstance(v, dict) else v for k, v in self.core.items()}
            for pdk, by in t.items():
                if isinstance(out.get(pdk), dict):
                    out[pdk].update(by)
                else:
                    out[pdk] = dict(by)
            return out
        return derived(('coefficient-view', self.key, self.pdk, json.dumps(self.core, sort_keys=True)), build)

    def __getitem__(self, k):
        return self._data()[k]

    def __iter__(self):
        return iter(self._data())

    def __len__(self):
        return len(self._data())

    def __repr__(self):
        return 'CoefficientTable(%s: %r)' % (self.key, self._data())


def hook(family, name, default=None):
    """Hook point ``name`` of a family's schematic pack (``provides.hooks`` module attribute), else the core ``default``."""
    p = get(pack_id(family, 'schematic')) if family else None
    return p.hook(name, default) if p is not None else default


def ordered_rows(order, rows_by_owner):
    """Merge per-owner row lists back into one list: ``order`` is the owner of each row in the original sequence
    (core table descriptors keep it), so the merged list repeats the original order; rows of owners that are not
    installed are skipped, rows beyond ``order`` (new packs, new rows) follow in owner order."""
    its = {k: iter(v) for k, v in rows_by_owner.items()}
    out = []
    for owner in order or []:
        it = its.get(owner)
        if it is None:
            continue
        for row in it:
            out.append(row)
            break
    for owner in sorted(its):
        out.extend(its[owner])
    return out


# ------------------------------------------------------------------------------------------------ references

def resolve(ref):
    """Path of a logical reference ``pack:<id>/<rel>`` / ``core:<rel>``, or of a legacy repo path that moved into a pack
    (alias table built from each pack's ``legacy_paths``). Anything else is returned as a Path unchanged."""
    text = str(ref)
    if text.startswith('pack:'):
        pid, _, rel = text[5:].partition('/')
        p = get(pid)
        if p is None:
            fam, _, kind = pid.partition('.')
            raise PackNotInstalled(fam, kind or 'schematic', 'reference %s' % text)
        return p.path(rel)
    if text.startswith('core:'):
        return ROOT / text[5:]
    path = Path(text)
    if path.exists():
        return path
    alias = legacy_ref(text)
    return resolve(alias) if alias else path


def legacy_ref(path):
    """``pack:<id>/<rel>`` for an old repo path (absolute under the repo, or repo-relative) whose file moved into a pack,
    else None."""
    text = str(path)
    for base in (str(ROOT) + '/', '@repo/'):
        if text.startswith(base):
            text = text[len(base):]
            break
    else:
        if Path(text).is_absolute():
            # an old checkout elsewhere (…/vco-design-system/data/…): match on the repo-relative tail
            m = re.search(r'/((?:data|docs)/.*)$', text)
            if not m:
                return None
            text = m.group(1)
    text = text.lstrip('./') if text.startswith('./') else text
    for alias, target in alias_table().items():
        if text == alias or (alias.endswith('/') and text.startswith(alias)):
            return target + text[len(alias):] if alias.endswith('/') else target
    return None


def resolve_table(refs):
    """:func:`resolve` of several references for other tools: ``path`` (None with ``error`` when it cannot be resolved),
    whether it ``exists``, and for a path the pack reference its file moved to (``legacy_ref``, else None)."""
    rows = []
    for ref in map(str, refs):
        row = {'ref': ref, 'path': None, 'exists': False, 'legacy_ref': None, 'error': None}
        try:
            if not ref.startswith(('pack:', 'core:')):
                row['legacy_ref'] = legacy_ref(ref)
            path = resolve(ref)
            row.update(path=str(path), exists=path.exists())
        except (ValueError, LookupError, OSError) as exc:
            row['error'] = str(exc)
        rows.append(row)
    return {'schema': RESOLVE_SCHEMA, 'status': 'error' if any(r['error'] for r in rows) else 'ok', 'refs': rows}


def alias_table():
    """Old repo-relative path (or prefix ending in /) -> ``pack:<id>/<rel>`` of every installed pack."""
    out = {}
    for p in installed():
        for old, rel in (p.manifest.get('legacy_paths') or {}).items():
            out[old] = p.ref(rel)
        for _, sup in p.supplements:
            for old, rel in (sup.get('legacy_paths') or {}).items():
                out.setdefault(old, p.ref(rel))
    return dict(sorted(out.items(), key=lambda kv: -len(kv[0])))


def ref_of(path):
    """Logical reference of a file inside an installed pack (``pack:<id>/<rel>``) or the repo (``core:<rel>``)."""
    p = Path(path).resolve()
    for pack in installed():
        for base in [pack.dir.resolve()] + [d.resolve() for d, _ in pack.supplements]:
            if base in p.parents:
                return pack.ref(p.relative_to(base).as_posix())
    if ROOT in p.parents:
        return 'core:' + p.relative_to(ROOT).as_posix()
    return str(path)


def provenance(families_or_packs):
    """Provenance list for records (never hashed): one entry per pack id, sorted."""
    out = {}
    for item in families_or_packs:
        p = item if isinstance(item, Pack) else get(item)
        if p is not None:
            out[p.id] = p.provenance()
    return [out[k] for k in sorted(out)]


def record_provenance(record, family):
    """``record`` with ``packs``: provenance of the schematic pack of ``family`` (records only; never part of a
    hash). Unchanged when the family has no installed pack."""
    if not family or not isinstance(record, dict):
        return record
    pack = get(pack_id(family, 'schematic'))
    prov = [pack.provenance()] if pack is not None else []
    return dict(record, packs=prov) if prov else record


def provenance_for(family, kind='schematic'):
    p = get(pack_id(family, kind)) if family else None
    return [p.provenance()] if p is not None else []


# ------------------------------------------------------------------------------------------------ manifest / verify

file_manifest = packkit.file_manifest
check_files = packkit.check_files


def _api_ok(manifest):
    from .site import version
    module = handler(manifest.get('kind'))
    return packkit.api_errors(manifest, dict(module.api_versions() if module is not None else {}, ds=version()))


def _manifest_errors(manifest, directory=None, kind=None):
    """Errors of a pack.json the pack commands work on: a schematic pack's, or a handled kind's by its module."""
    module = handler(manifest.get('kind')) if isinstance(manifest, dict) else None
    if module is None:
        return validate_manifest(manifest, directory, kind)
    errs = list(module.validate_manifest(manifest, directory))
    if not errs and kind is not None and manifest['kind'] != kind:
        errs.append('pack of kind %s found under %s/' % (manifest['kind'], kind))
    return errs


def _verify_handled(p, module):
    """`pack verify` of a pack another part of the package checks: the checks every kind shares (manifest, files, api,
    requirements, supplements) here, the content by its module."""
    manifest, files, api = _manifest_errors(p.manifest, p.dir, p.kind), check_files(p.dir, p.manifest), _api_ok(p.manifest)
    found = _load()['packs']
    unmet = ['requires %s' % x for x in (requirement_problem(req, found) for req in p.manifest.get('requires') or []) if x]
    errs = manifest + files + api + unmet
    checks = {'schema': not manifest, 'files_sha256': not files, 'api': not api, 'requires': not unmet,
              'selftest': 'not_declared'}
    for d, sup in p.supplements:
        serr = ['supplement %s: %s' % (d, e) for e in check_files(d, sup)] if sup.get('files_sha256') else []
        errs += serr
        checks['supplements'] = checks.get('supplements', True) and not serr
    if not manifest and not unmet:
        own = module.verify(p)
        checks.update(own['checks'])
        errs += own['errors']
    return {'schema': 'vco.pack.verify.v1', 'id': p.id, 'status': 'ok' if not errs else 'failed', 'checks': checks,
            'errors': errs, 'pack': p.summary_row()}


def verify(id, selftest=True):
    """Verify the schematic pack and optionally regenerate its self-test projects."""
    p = get(id)
    if _external(id):
        return dict(_external(id), schema='vco.pack.verify.v1', checks={}, errors=[], pack=p.summary_row() if p else None)
    if p is None:
        raise _not_installed(id)
    if p.kind != OWN:
        return _verify_handled(p, handler(p.kind))
    errs = validate_manifest(p.manifest, p.dir, p.kind) + check_files(p.dir, p.manifest) + _api_ok(p.manifest)
    checks = {'schema': not validate_manifest(p.manifest, p.dir, p.kind), 'files_sha256': not check_files(p.dir, p.manifest),
              'api': not _api_ok(p.manifest), 'selftest': 'not_declared'}
    for d, sup in p.supplements:            # data supplements (docs/OVERLAY.md): their own file list
        serr = ['supplement %s: %s' % (d, e) for e in check_files(d, sup)] if sup.get('files_sha256') else []
        errs += serr
        checks['supplements'] = checks.get('supplements', True) and not serr
    from . import catalog
    bad = []
    own_recipe = False
    for v in p.variants():
        try:
            catalog.electrical(p.family, v['id'])
            if isinstance(catalog.get_variant(p.family, v['id']).get('design_recipe'), dict):
                # a pack written before the pack kind autodesign: the recipe it carries is still read, and checked
                own_recipe = True
                catalog.recipe(p.family, v['id'])
        except Exception as exc:  # noqa: BLE001 - reported
            bad.append('%s: %s' % (v['id'], exc))
    checks['electrical'] = not bad
    checks['recipes'] = (not bad) if own_recipe else 'not_declared'
    errs += bad
    cerr = coefficient_errors(p)
    checks['coefficients'] = not cerr
    errs += cerr
    out = {}
    if selftest and p.provides.get('selftest'):
        st = schematic_selftest(p)
        checks['selftest'] = st['status']
        out['selftest'] = st
        errs += st.get('errors', []) + ['selftest case %s differs' % c for c in st.get('failed') or []]
    elif p.provides.get('selftest'):
        checks['selftest'] = 'skipped'
    return dict({'schema': 'vco.pack.verify.v1', 'id': p.id, 'status': 'ok' if not errs else 'failed', 'checks': checks,
                 'errors': errs, 'pack': p.summary_row()}, **out)


SELFTEST_FILE = 'selftest.json'
SELFTEST_SCHEMA = 'vco.pack.schematic_selftest.v1'
NETLIST_FILES = ('circuit.scs', 'tb.scs')


def _selftest_errors(p, doc):
    """What is wrong with a selftest document ([] = nothing); checked before any case runs."""
    if not isinstance(doc, dict) or doc.get('schema') != SELFTEST_SCHEMA:
        return ['selftest: schema must be %s' % SELFTEST_SCHEMA]
    cases = doc.get('cases')
    if not isinstance(cases, list) or not cases or not all(isinstance(c, dict) for c in cases):
        return ['selftest: cases must be a list with at least one case']
    out, seen, known = [], set(), [v['id'] for v in p.variants()]
    for n, c in enumerate(cases):
        name = c.get('id')
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', name):    # it names a folder
            out.append('selftest case %d: id %r is not a file name' % (n + 1, name))
        elif name in seen:
            out.append('selftest case %d: id %s is used twice' % (n + 1, name))
        else:
            seen.add(name)
        if c.get('variant') not in known:
            out.append('selftest case %d: the pack has no variant %r' % (n + 1, c.get('variant')))
        if not isinstance(c.get('binding', ''), str):
            out.append('selftest case %d: binding must be a name' % (n + 1))
        out += ['selftest case %d: %s must be an object' % (n + 1, k) for k in ('project_overrides', 'expect')
                if not isinstance(c.get(k) or {}, dict)]
    return out


def _schematic_case(p, case, work):
    """Generate one selftest case (generator only, no simulation): graph_hash, physical_identity, netlist sha256."""
    from . import catalog, generator
    project = catalog.default_project(p.family, case['variant'], case.get('binding', _default_binding()))
    project['simulation'].pop('oversample', None)  # an analysis setting of new projects, no part of the structure: packs
                                                   # recorded before it verify as they did
    project.pop('magnetics', None)      # the choices of new projects, no part of the structure's circuit
    project.pop('pre_layout_models', None)
    project.pop('metal_resistor', None)
    for k, v in (case.get('project_overrides') or {}).items():
        project[k] = v
    binding = project.get('binding')
    data = json.loads(Path(binding).read_text(encoding='utf-8')) if isinstance(binding, str) else (binding or {})
    data = generator.expand_model_paths(data)      # site tokens such as @repo/ in model include paths
    missing = sorted({str(i['path']) for i in data.get('model_includes') or [] if not Path(str(i['path'])).is_file()})
    if missing:                                    # a host without this PDK's model files: cannot generate, not a failure
        return {'skipped': 'model files of binding %s not on this host: %s' % (case.get('binding', _default_binding()), missing[0])}
    dest = Path(work) / case['id']
    try:
        generator.generate(project, str(dest))
    except Exception as exc:  # noqa: BLE001 - reported as the case result
        return {'error': '%s: %s' % (type(exc).__name__, exc)}
    m = json.loads((dest / 'manifest.json').read_text(encoding='utf-8'))
    return {'graph_hash': m.get('graph_hash'), 'physical_identity': m.get('physical_identity'),
            'netlist_sha256': {n: hashlib.sha256((dest / n).read_bytes()).hexdigest() for n in NETLIST_FILES}}


def _default_binding():
    from .catalog import DEFAULT_BINDING
    return DEFAULT_BINDING


def schematic_selftest(p, write=False):
    """Selftest of a schematic pack (``provides.selftest``, schema ``vco.pack.schematic_selftest.v1``): regenerate each
    reference project (``catalog.default_project(family, variant, binding)``, generator only, no simulation) and compare
    graph_hash, physical_identity and the sha256 of circuit.scs / tb.scs with the recorded values. A case whose PDK model
    files are not on this host is ``skipped`` (never a failure). ``write``: record the values (creates the file with one
    case per variant on the default binding and declares it in pack.json when absent; maintainers, after a reviewed change)."""
    rel = p.provides.get('selftest')
    if not rel and not write:
        return {'status': 'not_declared', 'cases': []}
    f = p.path(rel or SELFTEST_FILE)
    if f.is_file():
        doc = json.loads(f.read_text(encoding='utf-8'))
    else:
        doc = {'schema': SELFTEST_SCHEMA,
               'note': 'launch pack verify %s: default project of each case (catalog.default_project(family, variant, '
                       'binding)), generator only (no simulation); graph_hash, physical_identity and sha256 of '
                       'circuit.scs / tb.scs. Record with `launch pack verify %s --write-selftest` only after a reviewed '
                       'structure / generator change.' % (p.id, p.id),
               'cases': [{'id': '%s-%s' % (v['id'], _default_binding()), 'variant': v['id'], 'binding': _default_binding()}
                         for v in p.variants()]}
    errors = _selftest_errors(p, doc)
    if errors:
        return {'status': 'failed', 'errors': errors, 'failed': [], 'skipped': [], 'cases': []}
    work = Path(tempfile.mkdtemp(prefix='vco-pack-selftest-'))
    rows, bad, skipped = [], [], []
    try:
        for case in doc.get('cases') or []:
            got = _schematic_case(p, case, work)
            want = case.get('expect') or {}
            if 'skipped' in got:
                rows.append({'id': case['id'], 'ok': None, 'skipped': got['skipped'], 'expect': want})
                skipped.append(case['id'])
                continue
            if write and 'error' not in got:
                case['expect'] = want = got
            ok = 'error' not in got and got == want
            rows.append({'id': case['id'], 'ok': ok, 'got': got, 'expect': want})
            if not ok:
                bad.append(case['id'])
    finally:
        shutil.rmtree(str(work), ignore_errors=True)
    if write:
        f.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
        if not rel:
            m = json.loads((p.dir / MANIFEST).read_text(encoding='utf-8'))
            m.setdefault('provides', {})['selftest'] = SELFTEST_FILE
            _write_manifest(p.dir / MANIFEST, m)
            reload()
    status = 'failed' if bad else ('skipped' if skipped and len(skipped) == len(rows) else 'ok')
    return {'status': status, 'failed': bad, 'skipped': skipped, 'cases': rows}


def write_selftest(id):
    """Regenerate schematic self-test values and refresh files_sha256."""
    if _external(id, handled=False):
        return _external(id, handled=False)
    errors = schematic_selftest(require(id), write=True).get('errors')
    if errors:
        raise ValueError('; '.join(errors))
    return write_manifest(id)


def write_manifest(id):
    """Refresh files_sha256 of a pack in place (maintainers, after editing pack files)."""
    if _external(id):
        return _external(id)
    p = require(id)
    m = json.loads((p.dir / MANIFEST).read_text(encoding='utf-8'))
    m['files_sha256'] = file_manifest(p.dir)
    _write_manifest(p.dir / MANIFEST, m)
    reload()
    return {'id': id, 'files': len(m['files_sha256'])}


def _write_manifest(path, m):
    Path(path).write_text(json.dumps(m, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


# ------------------------------------------------------------------------------------------------ install / remove / export

def _default_target_root():
    for label, root in roots():
        if label != 'bundled':
            return root
    return BUNDLED


def _read_sources(src, tmp):
    """[(folder, manifest)] of the packs of a folder or zip: the schematic ones, or all of them when it has none. A zip
    is checked and written to ``tmp``."""
    src = Path(src)
    if src.is_dir() and (src / MANIFEST).is_file():
        return [(src, json.loads((src / MANIFEST).read_text(encoding='utf-8')))]
    if not (src.is_file() and zipfile.is_zipfile(str(src))):
        raise ValueError('not a pack folder or zip (no pack.json): %s' % src)
    rows = packkit.read_zip(src)
    rows = [r for r in rows if _installs((r['manifest'] or {}).get('kind'))] or rows
    out = []
    for n, row in enumerate(rows):
        manifest = row['manifest'] or {}
        if row['errors'] and _installs(manifest.get('kind', OWN)):
            raise ValueError('pack %s failed checks: %s' % (manifest.get('id', row['prefix']), '; '.join(row['errors'])))
        folder = Path(tmp) / str(n) / PurePosixPath(row['prefix']).name
        inside = Path(tmp).resolve()
        places = {folder / rel: data for rel, data in row['files'].items()}
        for place in places:                                        # all of them before the first is written
            if inside not in place.resolve().parents:
                raise ValueError('pack %s refused: a file name leads out of the pack' % manifest.get('id', row['prefix']))
        for place, data in places.items():
            place.parent.mkdir(parents=True, exist_ok=True)
            place.write_bytes(data)
        out.append((folder, manifest))
    return out


def _installs(kind):
    """True for the kinds `pack install` copies: schematic packs, and a kind whose handler is installed."""
    return kind == OWN or handler(kind) is not None


def _code(d):
    return sorted(p.relative_to(d).as_posix() for p in Path(d).rglob('*.py'))


def source_info(src):
    """What a pack folder / zip is before installing it (UI confirmation): id, kind, family, version and the Python
    files it carries (installing those needs ``trust_code``). No checks beyond reading pack.json; ``install`` checks."""
    with tempfile.TemporaryDirectory(prefix='vco-pack-') as tmp:
        found = [(m, _code(d)) for d, m in _read_sources(src, tmp)]
    m = found[0][0]
    return {'id': ', '.join(str(x.get('id')) for x, _ in found), 'kind': m.get('kind'), 'family': m.get('family'),
            'version': m.get('version'), 'requires': [r.get('id') for x, _ in found for r in x.get('requires') or []],
            'code': [rel if len(found) == 1 else '%s: %s' % (x.get('id'), rel) for x, code in found for rel in code]}


def locations(id):
    """Every pack root holding a pack with this id (the used one first, then shadowed copies): [(source, root, dir)]."""
    st = _load()
    out = []
    p = st['packs'].get(id)
    if p is not None:
        out.append((p.source, str(p.root), str(p.dir)))
    for d in st['duplicates']:
        if d['id'] == id:
            out.append((d['shadowed_source'], d['shadowed_root'], d['shadowed']))
    return out


def install(src, to=None, trust_code=False, force=False):
    """Install the schematic packs of a folder or zip, and those of a kind whose handler is installed (HANDLERS). A zip
    may hold several packs; those of other tools are left to them. Every check runs before the first copy. Returns the
    record of the pack; for several, of the first, with all of them in ``packs``."""
    root = Path(to) if to else _default_target_root()
    with tempfile.TemporaryDirectory(prefix='vco-pack-') as tmp:
        sources = _read_sources(src, tmp)
        first = sources[0][1]
        if first.get('kind') in KINDS and not _installs(first['kind']):
            return {'id': first.get('id'), 'status': 'external', 'message': external_message(first['kind'])}
        available = dict(_load()['packs'], **{m['id']: Pack(d, m, root, 'source') for d, m in sources
                                              if m.get('id') and m.get('kind') and m.get('family')})
        for d, m in sources:
            _check_install(d, m, available, root, trust_code, force)
        for d, m in sources:
            dest = root / m['kind'] / m['family']
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(d, dest)
        rows = [{'status': 'installed', 'id': m['id'], 'version': m.get('version'),
                 'path': str(root / m['kind'] / m['family']), 'root': str(root), 'hooks': _code(d)} for d, m in sources]
    reload()
    in_path = any(Path(r).resolve() == root.resolve() for _, r in roots())
    out = dict(rows[0], root_searched=in_path,
               note=None if in_path else 'root %s is not searched: add it to $VCO_PACKS_PATH or site packs_dirs' % root)
    return dict(out, packs=rows) if len(rows) > 1 else out


def _check_install(d, m, available, root, trust_code, force):
    errs = _manifest_errors(m)
    if errs:
        raise ValueError('invalid pack.json: ' + '; '.join(errs))
    errs = check_files(d, m) + _api_ok(m)
    if errs:
        raise ValueError('pack %s failed checks: %s' % (m['id'], '; '.join(errs)))
    for req in m.get('requires') or []:
        unmet = requirement_problem(req, available)
        if unmet:
            raise ValueError('pack %s requires %s' % (m['id'], unmet))
    code = _code(d)
    if code and not trust_code:
        raise ValueError('pack %s carries Python code (%s): installing it runs that code; re-run with --trust-code '
                         'after reviewing it' % (m['id'], ', '.join(code)))
    existing = get(m['id'])
    if existing is not None and not force:
        raise FileExistsError('pack %s is already installed at %s (use pack remove first, or --force to shadow)'
                              % (m['id'], existing.dir))
    dest = root / m['kind'] / m['family']
    if dest.exists():
        raise FileExistsError('target exists: %s' % dest)


def dependents(id):
    return sorted(p.id for p in installed() if any(r['id'] == id for r in p.manifest.get('requires') or []))


def remove(id, root=None, force=False):
    if _external(id):
        return _external(id)
    if root is not None:
        cand = [(lbl, r) for lbl, r in roots() if Path(r).resolve() == Path(root).resolve()] or [('given', Path(root))]
        fam, _, kind = id.partition('.')
        kind = kind or 'schematic'
        if not re.fullmatch(r'\w+', fam) or not re.fullmatch(r'\w+', kind):
            raise ValueError('%r is not a pack id' % id)
        target = Path(cand[0][1]) / kind / fam
        if not (target / MANIFEST).is_file():
            raise PackNotInstalled(fam, kind, 'not found under %s' % root)
    else:
        p = get(id)
        if p is None:
            fam, _, kind = id.partition('.')
            raise PackNotInstalled(fam, kind or 'schematic')
        target = p.dir
    deps = dependents(id)
    if deps and not force:
        raise ValueError('pack %s is required by %s; remove those first or use --force' % (id, ', '.join(deps)))
    shutil.rmtree(target)
    reload()
    return {'status': 'removed', 'id': id, 'path': str(target), 'dependents_left': deps}


def export(id, out):
    if _external(id):
        return _external(id)
    p = require(id)
    out = Path(out)
    if out.exists():
        raise FileExistsError(str(out))
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='vco-pack-') as tmp:        # a refreshed manifest, the pack stays as it is
        copy = Path(tmp) / p.dir.name
        shutil.copytree(p.dir, copy, ignore=shutil.ignore_patterns('__pycache__', '*.pyc', SUPPLEMENT))
        m = json.loads((copy / MANIFEST).read_text(encoding='utf-8'))
        files = m['files_sha256'] = file_manifest(copy)
        _write_manifest(copy / MANIFEST, m)
        packkit.build_zip([copy], out)
    return {'status': 'exported', 'id': id, 'out': str(out), 'files': len(files),
            'files_sha256': packkit.files_digest(m)}


def new(family, kind='schematic', to=None):
    if kind != OWN:
        return _external(pack_id(family, kind), handled=False)
    if not re.match(r'^[a-z][a-z0-9_]*$', family):
        raise ValueError('family id must match [a-z][a-z0-9_]*')
    root = Path(to) if to else _default_target_root()
    dest = root / kind / family
    if dest.exists():
        raise FileExistsError(str(dest))
    pid = pack_id(family, kind)
    m = {'schema': SCHEMA, 'id': pid, 'kind': kind, 'family': family,
         'name': {'zh': family, 'en': family}, 'summary': {'zh': '', 'en': ''}, 'version': '0.1.0', 'order': 1000,
         'api': {'ds': '>=' + _ds_version()}, 'requires': [],
         'license': 'UNLICENSED', 'provides': {'variants': []}}
    (dest / 'topologies').mkdir(parents=True)
    (dest / 'schematic').mkdir()
    m['files_sha256'] = file_manifest(dest)
    _write_manifest(dest / MANIFEST, m)
    reload()
    return {'status': 'created', 'id': pid, 'path': str(dest),
            'next': 'add variants to provides.variants (topology/schematic/ui files), then `launch pack verify %s --write-manifest`' % pid}


def _ds_version():
    from .site import version
    return '.'.join(version().split('.')[:2] + ['0'])


def listing():
    st = _load()
    versions = {p.id: p.version for p in st['packs'].values()}
    return {'schema': 'vco.pack.list.v1', 'roots': [{'source': l, 'path': str(r), 'exists': r.is_dir()} for l, r in roots()],
            'packs': [dict(p.summary_row(), shadows=[d['shadowed'] for d in st['duplicates'] if d['id'] == p.id],
                           requires=packkit.requires(p.manifest, versions),
                           errors=[e['error'] for e in st['errors'] if e['path'] == str(p.dir)])
                      for p in installed()], 'duplicates': st['duplicates'], 'warnings': st['warnings'],
            'errors': st['errors'], 'status': 'ok' if not st['errors'] else 'error'}


def info(id):
    p = get(id)
    if p is None:
        if _external(id):
            return _external(id)
        raise _not_installed(id)
    out = dict(p.summary_row(), manifest={k: v for k, v in p.manifest.items() if k != 'files_sha256'},
               files=len(p.manifest.get('files_sha256') or {}), files_sha256=p.manifest_digest(),
               required_by=dependents(p.id))
    return out


# ------------------------------------------------------------------------------------------------ CLI

def cli_register(sub):
    c = sub.add_parser('pack', help='structure packs: list / info / resolve / verify / install / remove / export / new',
                       description='Schematic structure packs. Packs of other kinds are listed only: other tools use them.')
    ps = c.add_subparsers(dest='pack_command', metavar='<pack command>')
    ps.required = True
    x = ps.add_parser('list', help='installed packs, pack roots, duplicates and errors')
    x.add_argument('--json', action='store_true', help='accepted for the common tool command line; the output is always JSON')
    x = ps.add_parser('info', help='manifest of one pack')
    x.add_argument('id')
    x = ps.add_parser('resolve', help='paths of pack references (exit 1 when one cannot be resolved; the others are still given)')
    x.add_argument('ref', nargs='+', help='pack:<id>/<file>, core:<file>, or a path (also an old repository path whose '
                   'file moved into a pack)')
    x = ps.add_parser('verify', help='schema, file, API and recipe checks plus offline schematic self-test')
    x.add_argument('id')
    x.add_argument('--write-manifest', action='store_true', help='refresh files_sha256 first (maintainers)')
    x.add_argument('--no-selftest', action='store_true', help='skip regenerating the schematic reference projects')
    x.add_argument('--write-selftest', action='store_true', help='record the selftest values first, then refresh '
                   'files_sha256 (maintainers, after a reviewed structure / template / generator change)')
    x = ps.add_parser('selftest', help='Run the declared pack selftest')
    x.add_argument('id')
    x = ps.add_parser('install', help='install a pack folder or zip into a pack root')
    x.add_argument('source')
    x.add_argument('--to', help='pack root (default: first $VCO_PACKS_PATH / site packs_dirs root, else bundled)')
    x.add_argument('--trust-code', action='store_true', help='required when the pack carries Python hooks')
    x.add_argument('--force', action='store_true', help='install even when the id is installed elsewhere (shadowing)')
    x = ps.add_parser('remove', help='remove an installed pack')
    x.add_argument('id')
    x.add_argument('--from', dest='root', help='pack root to remove it from (default: where it is resolved)')
    x.add_argument('--force', action='store_true', help='remove even when another pack requires it')
    x = ps.add_parser('export', help='zip a pack (refreshed files_sha256, PACK_SHA256SUMS at the root)')
    x.add_argument('id')
    x.add_argument('--out', required=True)
    x = ps.add_parser('new', help='scaffold a new pack')
    x.add_argument('family')
    x.add_argument('--kind', choices=KINDS, default='schematic')
    x.add_argument('--to', help='pack root')


def cli_dispatch(args):
    if getattr(args, 'command', None) != 'pack':
        return None
    c = args.pack_command
    if c == 'list':
        out = listing()
        return out, (0 if out['status'] == 'ok' else 1)
    if c == 'info':
        return info(args.id), 0
    if c == 'resolve':
        out = resolve_table(args.ref)
        return out, (0 if out['status'] == 'ok' else 1)
    if c == 'verify':
        if getattr(args, 'write_selftest', False):
            write_selftest(args.id)
        elif args.write_manifest:
            write_manifest(args.id)
        out = verify(args.id, selftest=not getattr(args, 'no_selftest', False))
        return out, (0 if out['status'] in ('ok', 'external') else 1)
    if c == 'selftest':
        if _external(args.id, handled=False):
            return _external(args.id, handled=False), 0
        out = schematic_selftest(require(args.id))
        return out, (0 if out['status'] == 'ok' else 1)
    if c == 'install':
        return install(args.source, args.to, trust_code=args.trust_code, force=args.force), 0
    if c == 'remove':
        return remove(args.id, args.root, force=args.force), 0
    if c == 'export':
        return export(args.id, args.out), 0
    if c == 'new':
        return new(args.family, args.kind, args.to), 0
    raise ValueError('unknown pack command %s' % c)
