"""Link to the Flux structure library (docs/PASSIVE.md): discovery, catalog + passive registry, offline check.

Discovery order (the first folder holding ``flux_api.py`` wins; :func:`discover` reports every candidate it looked at):

1. ``$VCO_FLUX_PATH`` (a Flux folder; set to an empty string to disable Flux for this process),
2. site ``tools.flux`` (``config/site.json`` or ``$VCO_SITE``; a string or ``{"root": ...}``, relative = repo-relative),
3. ``<DS root>/flux``  (Flux installed inside the design system),
4. ``<DS root>/../flux`` (Flux installed next to it),
5. other sibling folders of the DS root that hold ``flux_api.py`` (names starting with ``flux`` / ``transformer``
   first; versioned release folders such as ``flux-studio-1.3.3`` newest version first; then alphabetical; more
   than one is reported as ``ambiguous`` -- pin one with ``tools.flux``).

Flux is an optional external tool: without it the Studio keeps the structure pack's default magnets.

Flux is never imported into the Studio process: every call runs ``flux_api`` in a child interpreter (``-B -I``, Flux
folder first on ``sys.path``, no bytecode written). Results of :func:`library` are cached per (folder, revision stamp);
the cache entry records the catalog SHA-256, so a dirty working tree whose catalog changed is read again.

Feature detection (Flux adds these gradually; every one is optional): ``flux_api.version()`` (commit / dirty /
catalog_sha256), ``flux_api.form_rules()``, ``flux_api.sketch(design)``, catalog ``semantics``, parameter
``label`` / ``help`` / ``enabled_when`` / ``requires`` / ``excludes`` / ``group``. Without them the revision comes
from git, the catalog hash is computed here, the form uses ``applies`` + ``check()`` and the sketch is the symbol
shape outline (:mod:`passive_select`).

Provenance (folder, revision, dirty, catalog_sha256) is recorded in manifests and receipts, never hashed into an
identity.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
from pathlib import Path

from .common import ROOT

STATUS_SCHEMA = 'vco.fluxlink.v1'
NOT_FOUND = 'Flux structure library not found'
_LOCK = threading.Lock()
_CACHE = {}

# child: read {"ops": [...], "args": {...}} on stdin, print {op: result} (feature-detected entries are None when absent)
_CHILD = r'''
import json, sys
sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[1])
import flux_api
req = json.loads(sys.stdin.read())
out = {}
for op in req['ops']:
    a = req.get('args') or {}
    try:
        if op == 'library':
            out[op] = {'catalog': flux_api.catalog(),
                       'registry': flux_api.passive_registry() if hasattr(flux_api, 'passive_registry') else None,
                       'version': flux_api.version() if hasattr(flux_api, 'version') else None,
                       'form_rules': ({st['id']: flux_api.form_rules(st['id'])
                                       for st in (flux_api.catalog().get('structures') or [])}
                                      if hasattr(flux_api, 'form_rules') else None),
                       'features': sorted(n for n in ('version', 'sketch', 'form_rules', 'passive_registry',
                                                      'passive_space', 'passive_generate', 'switch_structure',
                                                      'tap_capability', 'compat', 'extent', 'feasible_layouts',
                                                      'form_values', 'eval_rule', 'design_digest',
                                                      'canonical_design', 'quick_model', 'generate',
                                                      'default_layers')
                                          if hasattr(flux_api, n)),
                       'compat': flux_api.compat() if hasattr(flux_api, 'compat') else None}
            if hasattr(flux_api, 'tap_capability'):
                try:
                    import inspect
                    # offsets=True bisects the stacked g_min (~20 s per case); the library (and the
                    # dialog's live check) never waits for it
                    kw = ({'offsets': False} if 'offsets' in inspect.signature(flux_api.tap_capability).parameters
                          else {})
                    out[op]['tap_capability'] = flux_api.tap_capability(technology=a.get('technology'), **kw)
                except Exception as exc:  # noqa: BLE001 - a missing probe never blocks the library
                    out[op]['tap_capability'] = {'error': '%s: %s' % (type(exc).__name__, exc)}
        elif op == 'tap_offsets':
            # on demand (the dialog's g_min button): the stacked min_offset bisection of one structure (~20 s)
            out[op] = flux_api.tap_capability(technology=a.get('technology'), structures=a.get('structures'),
                                              offsets=True)
        elif op == 'check':
            out[op] = [flux_api.check(d) for d in a['designs']]
        elif op == 'sketch':
            if not hasattr(flux_api, 'sketch'):
                out[op] = None
            elif a.get('technology'):
                import inspect
                kw = ({'technology': a['technology']} if 'technology' in inspect.signature(flux_api.sketch).parameters
                      else {})
                out[op] = flux_api.sketch(a['design'], **kw)
            else:
                out[op] = flux_api.sketch(a['design'])
        elif op == 'extent':
            out[op] = [flux_api.extent(d) for d in a['designs']] if hasattr(flux_api, 'extent') else None
        elif op == 'feasible':
            out[op] = flux_api.feasible_layouts(a['signature']) if hasattr(flux_api, 'feasible_layouts') else None
        elif op == 'space':
            out[op] = flux_api.passive_space(a['class'])
        elif op == 'switch':
            # flux_api.switch_structure without an interface (FLUX_API 12.5): the realized design of a stock
            # pseudo-magnet; ``layout`` only for a Flux that takes it
            import inspect
            kw = dict(technology=a.get('technology'), mode=a.get('mode') or 'footprint', memory=False,
                      overrides=a.get('overrides') or None)
            if a.get('layout') and 'layout' in inspect.signature(flux_api.switch_structure).parameters:
                kw['layout'] = a['layout']
            out[op] = flux_api.switch_structure(a['magnet'], a['structure'], **kw)
        elif op == 'em_dependency':
            import interface_v1
            out[op] = {'em_dep_hash': interface_v1.em_dependency_hash(a['interface']),
                       'em_dep_version': interface_v1.EM_DEP_VERSION}
        elif op == 'digest':
            out[op] = ({'sha256': flux_api.design_digest(a['design']),
                        'canonical': (flux_api.canonical_design(a['design'])
                                      if hasattr(flux_api, 'canonical_design') else None)}
                       if hasattr(flux_api, 'design_digest') else None)
        elif op == 'quick':
            out[op] = (flux_api.quick_model(a['design'], technology=a.get('technology'), f_hz=a.get('f_hz'),
                                            f0_hz=a.get('f0_hz'), legs=a.get('legs'), name=a.get('name'),
                                            gate=a.get('gate'))
                       if hasattr(flux_api, 'quick_model') else None)
        elif op == 'default_layers':
            out[op] = (flux_api.default_layers(a['model'], a['technology'], a.get('parameters'), a.get('layers'))
                       if hasattr(flux_api, 'default_layers') else None)
        elif op == 'pins':
            r = flux_api.generate(a['design'], a['technology'], include_geometry=False)
            out[op] = {'ok': r.get('ok', not r.get('errors')), 'errors': r.get('errors') or [],
                       'pins': r.get('pins') or []}
        else:
            out[op] = {'error': 'unknown op %s' % op}
    except Exception as exc:  # noqa: BLE001 - reported to the caller
        out[op] = {'error': '%s: %s' % (type(exc).__name__, exc)}
sys.stdout.write(json.dumps(out, default=str))
'''


class FluxUnavailable(RuntimeError):
    """No Flux folder was found (or it does not load)."""


# ------------------------------------------------------------------------------------------------ discovery
def _site_entry():
    from . import site
    value = (site.load().get('tools') or {}).get('flux')
    if isinstance(value, dict):
        value = value.get('root')
    return value or None


def _abs(text):
    p = Path(str(text).replace('@repo', str(ROOT))).expanduser()
    return (p if p.is_absolute() else ROOT / p).resolve()


def is_flux(folder):
    try:
        return folder is not None and (Path(folder) / 'flux_api.py').is_file()
    except OSError:
        return False


_VERSION = re.compile(r'[-_.]v?(\d+(?:\.\d+)+)(?=$|[-_])')


def _rank(name):
    """Sibling order: Flux-named folders first; of a versioned release folder (``flux-studio-1.3.3``) the newest
    version first (numeric, so 1.3.10 is newer than 1.3.9), before the unversioned folder of the same name; then
    alphabetical."""
    m = _VERSION.search(name)
    base = name[:m.start()] if m else name
    version = tuple(int(x) for x in m.group(1).split('.')) if m else ()
    return (not name.lower().startswith(('flux', 'transformer')), base.lower(), not version,
            tuple(-x for x in version), name)


def _siblings(root):
    parent = root.parent
    try:
        names = sorted(p.name for p in parent.iterdir() if p.is_dir() and p != root and p.name != 'flux')
    except OSError:
        return []
    ranked = sorted(names, key=_rank)
    return [parent / n for n in ranked if is_flux(parent / n)]


def discover(root=None):
    """{'path', 'source', 'candidates': [{path, source, ok}], 'ambiguous': [...], 'error'?} of the Flux folder; path
    None when nothing was found (``error`` names the configured source and path when an explicit one is invalid).
    ``root``: the DS installation root (default this repository)."""
    root = Path(root).resolve() if root else ROOT
    tried = []
    env = os.environ.get('VCO_FLUX_PATH')
    if env is not None and not env.strip():
        return {'path': None, 'source': 'disabled', 'candidates': [{'path': '', 'source': 'env VCO_FLUX_PATH', 'ok': False}],
                'ambiguous': []}
    ordered = []
    if env:
        ordered.append((_abs(env), 'env VCO_FLUX_PATH'))
    site_value = _site_entry()
    if site_value:
        ordered.append((_abs(site_value), 'site tools.flux'))
    # an explicitly configured folder ($VCO_FLUX_PATH, else site tools.flux) is the only one used: when it is not a
    # Flux folder, Flux is unavailable (with the source and path named) -- never silently another copy. Automatic
    # discovery only runs when nothing is configured; the other candidates are still listed for the UI.
    explicit = ordered[0] if ordered else None
    ordered += [(root / 'flux', '<DS root>/flux'), (root.parent / 'flux', '<DS root>/../flux')]
    sib = _siblings(root)
    ordered += [(p, 'sibling folder') for p in sib]
    found = None
    for path, source in ordered:
        ok = is_flux(path)
        tried.append({'path': str(path), 'source': source, 'ok': ok})
        if ok and found is None and (explicit is None or (path, source) == explicit):
            found = (path, source)
    out = {'path': str(found[0]) if found else None, 'source': found[1] if found else None, 'candidates': tried,
           'ambiguous': []}
    if explicit is not None and found is None:
        out['source'] = explicit[1]
        out['error'] = '%s points to %s, which is not a Flux folder (no other Flux copy is used when one is configured)' % (
            explicit[1], explicit[0])
        return out
    if found and found[1] == 'sibling folder' and len(sib) > 1:
        out['ambiguous'] = [str(p) for p in sib]
    return out


# ------------------------------------------------------------------------------------------------ revision / child
def _git(folder, *args):
    try:
        r = subprocess.run(['git', *args], cwd=str(folder), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           text=True, timeout=10)      # cwd=, not -C (git 1.8)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def _stamp(folder):
    """(revision, dirty, stamp): git commit (short) and working-tree state, else a digest of the Flux sources'
    size / mtime. ``stamp`` keys the cache (a dirty tree adds the mtimes of the tracked Python files)."""
    folder = Path(folder)
    rev = _git(folder, 'rev-parse', '--short=7', 'HEAD')
    files = sorted(folder.glob('*.py'))
    meta = hashlib.sha256(json.dumps([[p.name, p.stat().st_size, p.stat().st_mtime_ns] for p in files]).encode()).hexdigest()[:16]
    if rev:
        status = _git(folder, 'status', '--porcelain', '--untracked-files=no')
        dirty = bool(status)
        return rev, dirty, rev + ('+' + meta if dirty else '')
    return None, None, 'nogit-' + meta


def call(folder, ops, args=None, timeout=60, env=None):
    """Run ``ops`` of flux_api in a child interpreter on ``folder``; returns {op: result}. ``env``: extra
    environment variables of the child (e.g. FLUX_FMP_ROOT for quick_model)."""
    if not is_flux(folder):
        raise FluxUnavailable(NOT_FOUND)
    # the child runs in a DS-owned scratch folder (never the Flux installation: logs / temp files stay with DS)
    work = scratch_dir()
    r = subprocess.run([sys.executable, '-B', '-I', '-c', _CHILD, str(Path(folder).resolve())],
                       input=json.dumps({'ops': list(ops), 'args': args or {}}).encode(), stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, cwd=str(work), timeout=timeout, check=False,
                       env=dict(os.environ, TMPDIR=str(work), **(env or {})))
    if r.returncode != 0:
        raise FluxUnavailable('Flux (%s) failed to load: %s' % (folder, r.stderr.decode(errors='replace')[-600:]))
    return json.loads(r.stdout.decode())


def scratch_dir():
    """DS's own scratch folder for Flux child processes ($VCO_FLUX_SCRATCH, else <tmp>/vco-ds-flux-<uid>)."""
    import tempfile
    d = Path(os.environ.get('VCO_FLUX_SCRATCH') or Path(tempfile.gettempdir()) / ('vco-ds-flux-%d' % os.getuid()))
    d.mkdir(parents=True, exist_ok=True)
    return d


def catalog_sha(catalog):
    return hashlib.sha256(json.dumps(catalog, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


# ------------------------------------------------------------------------------------------------ library
class Library:
    """The structure library of one Flux folder: catalog, registry, provenance and feature flags."""

    def __init__(self, path, source, data, revision, dirty, technology=None):
        self.path, self.source = str(path), source
        self.technology = technology                           # the snapshot the tap_capability probes ran on
        self.catalog = data['catalog']
        self.registry = data.get('registry') or {}
        self.version = data.get('version') or (data['catalog'].get('version') or {})
        self.form_rules = data.get('form_rules')
        self.features = set(data.get('features') or ())
        self.compat = data.get('compat')                       # flux.compat.v1 (newer Flux versions) or None
        tc = data.get('tap_capability')
        self.tap_capability = tc if isinstance(tc, dict) and not tc.get('error') else None
        self.catalog_sha256 = self.version.get('catalog_sha256') or catalog_sha(self.catalog)
        self.revision = (self.version.get('commit') or '')[:12] or revision
        self.dirty = self.version.get('dirty', dirty)
        self._structures = {s['id']: s for s in self.catalog.get('structures') or []}
        self._registry = {s['id']: s for s in self.registry.get('structures') or []}

    # provenance (never hashed)
    def provenance(self):
        out = {'path': self.path, 'source': self.source, 'revision': self.revision, 'dirty': self.dirty,
               'catalog_schema': self.catalog.get('schema'), 'catalog_sha256': self.catalog_sha256,
               'registry_schema': self.registry.get('schema')}
        if self.tap_capability:
            out['tap_capability_technology'] = self.tap_capability.get('technology')
        if self.compat:
            out['compat_reference'] = self.compat.get('reference')
        if self.version:
            # flux.version.v1 (flux_api.version(), newer Flux versions): Flux's own record wins over DS's git query
            out['version'] = dict(self.version)
            out['catalog_sha256_by'] = 'flux_api.version'
        else:
            out['catalog_sha256_by'] = 'ds (sha256 of the sorted catalog JSON)'
        return {k: v for k, v in out.items() if v is not None}

    # registry
    def classes(self):
        return sorted((self.registry.get('classes') or {}).keys())

    def structures(self, cls=None):
        """Structure ids (registry order) of a class; without a registry every catalog structure (class from ports)."""
        if self._registry:
            return [s['id'] for s in self.registry['structures'] if cls is None or s.get('class') == cls]
        return [sid for sid in self._structures if cls is None or self.structure_class(sid) == cls]

    def structure_class(self, structure):
        row = self._registry.get(structure)
        if row:
            return row.get('class')
        cat = self._structures.get(structure)
        if not cat:
            return None
        ports = {p.get('winding_role') for c in cat.get('combinations') or [] for p in c.get('ports') or []}
        return 'transformer' if 'secondary' in ports else 'inductor'

    def entry(self, structure):
        return self._registry.get(structure) or {}

    def catalog_entry(self, structure):
        return self._structures.get(structure) or {}

    def title(self, structure):
        e = self.catalog_entry(structure)
        return e.get('title') or e.get('title_zh') or structure

    def description(self, structure):
        e = self.catalog_entry(structure)
        return e.get('description') or e.get('description_zh') or ''

    def exceptions(self, structure):
        sem = self.catalog_entry(structure).get('semantics') or {}
        return sem.get('exceptions') or sem.get('exceptions_zh') or []

    def symbol_shape(self, structure):
        return self.entry(structure).get('symbol_shape')

    def parameters(self, structure):
        return list(self.catalog_entry(structure).get('parameters') or [])

    def defaults(self, structure):
        return {p['name']: p.get('default') for p in self.parameters(structure)}

    def types(self, structure):
        """{parameter: 'int' | 'float' | 'bool' | 'enum'} (form_rules ``types`` when Flux has them, else the catalog)."""
        rules = self.rules(structure) or {}
        return dict(rules.get('types') or {p['name']: p.get('type') for p in self.parameters(structure)})

    def port_layouts(self, structure):
        return list(self.entry(structure).get('port_layouts') or [])

    def leg_fields(self, structure):
        return list(self.entry(structure).get('leg_fields') or [])

    def shared(self):
        """{'pgs': {short: flux name}, 'ring': {...}} (registry ``shared``; the Flux contract's field map)."""
        sh = self.registry.get('shared') or {}
        if sh:
            return {k: dict(v) for k, v in sh.items()}
        return {'pgs': {'enabled': 'pgs_enabled', 'extent': 'pgs_extent', 'width': 'pgs_width',
                        'spine_width': 'pgs_spine_width', 'spacing': 'pgs_spacing', 'shape': 'pgs_shape',
                        'connect_ring': 'pgs_connect_ring'},
                'ring': {'enabled': 'ring_enabled', 'extent': 'ring_extent', 'width': 'ring_width',
                         'shape': 'ring_shape', 'ground_route_width': 'ground_route_width'}}

    def default_structure(self, cls):
        """The class default: the first structure whose fmp model pack is available, else the first registered."""
        ids = self.structures(cls)
        for sid in ids:
            if (self.entry(sid).get('model_pack') or {}).get('status') == 'available':
                return sid
        return ids[0] if ids else None

    def reason_text(self, code):
        return (self.catalog.get('reason_codes') or {}).get(code)

    def reason_zh(self, code):
        return (self.catalog.get('reason_codes_zh') or {}).get(code)

    def form_groups(self):
        """[(id, label)] in display order: catalog ``form_groups`` when Flux has them, else the DS default."""
        rows = self.catalog.get('form_groups')
        if rows:
            return [(g['id'], g.get('label') or g['id'].capitalize()) for g in sorted(rows, key=lambda g: g.get('order', 0))]
        return [('body', 'Coil body'), ('legs', 'Legs'), ('tap', 'Centre tap'), ('pgs', 'PGS shield'), ('ring', 'GND ring'),
                ('advanced', 'Advanced')]

    def rules(self, structure):
        """flux.form_rules.v1 of a structure (newer Flux versions) or None."""
        return (self.form_rules or {}).get(structure)

    def semantics(self, structure=None):
        if structure is None:
            return self.catalog.get('semantics') or {}
        return self.catalog_entry(structure).get('semantics') or {}

    # offline validation
    def check(self, designs):
        """flux_api.check of each design (offline: types, ranges, combination rules); list of results."""
        single = isinstance(designs, dict)
        res = call(self.path, ['check'], {'designs': [designs] if single else list(designs)})['check']
        if isinstance(res, dict) and res.get('error'):
            raise FluxUnavailable(res['error'])
        return res[0] if single else res

    # ---------------------------------------------------------------- newer Flux versions (feature-detected)
    def tap_case(self, structure, ports):
        """tap_capability case of ``ports`` (['CT'] / ['PCT'] / ['SCT'] / ['PCT', 'SCT']) on the DS technology:
        {capable, at_defaults, condition, codes, technology} or None (this Flux has no tap_capability)."""
        tc = self.tap_capability
        if not tc:
            return None
        key = '+'.join(p for p in ('CT', 'PCT', 'SCT') if p in ports)
        row = ((tc.get('structures') or {}).get(structure) or {}).get(key)
        if row is None:
            return {'capable': False, 'at_defaults': False, 'condition': None, 'codes': ['no_tap_case'],
                    'technology': tc.get('technology')}
        return dict(row, technology=tc.get('technology'))

    def tap_offsets(self, structure, ports):
        """The tap case of ``ports`` with the stacked offset lower bound (``condition`` coupling_gap >= g_min), computed
        on demand (~20 s); None without tap_capability."""
        if 'tap_capability' not in self.features:
            return None
        key = (structure, tuple(ports))
        cache = self.__dict__.setdefault('_offsets', {})
        if key not in cache:
            res = call(self.path, ['tap_offsets'], {'technology': self.technology, 'structures': [structure]},
                       timeout=300).get('tap_offsets')
            if isinstance(res, dict) and res.get('error'):
                raise FluxUnavailable(res['error'])
            k = '+'.join(p for p in ('CT', 'PCT', 'SCT') if p in ports)
            cache[key] = dict(((res or {}).get('structures') or {}).get(structure, {}).get(k) or {},
                              technology=(res or {}).get('technology'))
        return cache[key]

    def ground_rule(self, structure):
        """Flux ``ground_ports.GND`` of a structure ({switch_any, pins, enabled_when, sides}) or None."""
        return (self.entry(structure).get('ground_ports') or {}).get('GND')

    def in_reference(self, structure, layout=None):
        """Is the structure (and layout) in the Flux revision the layout chain pins (compat ``in_reference``)? None
        when this Flux has no compat()."""
        if not self.compat:
            return None
        row = (self.compat.get('structures') or {}).get(structure)
        if row is None:
            return False
        if layout is not None:
            lay = (row.get('layouts') or {}).get(layout)
            return bool(lay and lay.get('in_reference'))
        return bool(row.get('in_reference'))

    def extent(self, designs):
        """flux_api.extent of each design (estimated boxes, ring / PGS warnings) or None without it."""
        if 'extent' not in self.features:
            return None
        res = call(self.path, ['extent'], {'designs': list(designs)}).get('extent')
        return None if isinstance(res, dict) and res.get('error') else res

    def feasible_layouts(self, signature):
        """flux_api.feasible_layouts(signature) or None without it."""
        if 'feasible_layouts' not in self.features:
            return None
        res = call(self.path, ['feasible'], {'signature': signature}).get('feasible')
        return None if isinstance(res, dict) and res.get('error') and 'layouts' not in res else res

    # ---------------------------------------------------------------- DS pre-simulation (Flux FLUX_API 12; detected)
    def has(self, feature):
        return feature in self.features

    def switch(self, magnet, structure, technology=None, mode='footprint', overrides=None, layout=None):
        """flux_api.switch_structure(stock pseudo-magnet, structure, mode, overrides) without an interface:
        flux.passive_switch result ({ok, magnet: {design}, errors, warnings}); None when this Flux has no switch."""
        if 'switch_structure' not in self.features:
            return None
        res = call(self.path, ['switch'], {'magnet': magnet, 'structure': structure, 'technology': technology,
                                           'mode': mode, 'overrides': overrides, 'layout': layout}).get('switch')
        if isinstance(res, dict) and res.get('error') and 'ok' not in res:
            return {'ok': False, 'errors': [{'code': 'switch_failed', 'message': res['error']}], 'warnings': []}
        return res

    def design_digest(self, design):
        """{'sha256', 'canonical'} of flux_api.design_digest / canonical_design, or None when this Flux has none."""
        if 'design_digest' not in self.features:
            return None
        res = call(self.path, ['digest'], {'design': design}).get('digest')
        if isinstance(res, dict) and res.get('error'):
            raise ValueError('flux_api.design_digest: ' + res['error'])
        return res

    def quick_model(self, design, technology=None, f_hz=None, f0_hz=None, legs=None, name=None, gate=None,
                    env=None):
        """flux_api.quick_model (flux.quick_model.v1) or None when this Flux has none."""
        if 'quick_model' not in self.features:
            return None
        res = call(self.path, ['quick'], {'design': design, 'technology': technology, 'f_hz': f_hz, 'f0_hz': f0_hz,
                                          'legs': legs, 'name': name, 'gate': gate}, timeout=180, env=env).get('quick')
        if isinstance(res, dict) and res.get('error') and 'status' not in res:
            return {'schema': 'flux.quick_model.v1', 'status': 'invalid_input', 'reasons': [res['error']]}
        return res

    def pins(self, design, technology):
        """Drawn pins of flux_api.generate(design, technology) ({ok, errors, pins}) or None."""
        if 'generate' not in self.features or not technology:
            return None
        res = call(self.path, ['pins'], {'design': design, 'technology': technology}, timeout=120).get('pins')
        return None if isinstance(res, dict) and res.get('error') else res

    def default_layers(self, model, technology, parameters=None, layers=None):
        """flux_api.default_layers (FLUX_API 12.1b): the metal overlay Flux lays over ``layers``; None without it."""
        if 'default_layers' not in self.features or not technology:
            return None
        res = call(self.path, ['default_layers'], {'model': model, 'technology': technology, 'parameters': parameters,
                                                   'layers': layers}).get('default_layers')
        return None if isinstance(res, dict) and res.get('error') and len(res) == 1 else res

    def app_design_arg(self):
        """Does this Flux GUI take ``--design FILE`` (FLUX_API 12.4)?"""
        try:
            text = (Path(self.path) / 'app.py').read_text(encoding='utf-8', errors='replace')
        except OSError:
            return False
        return "'--design'" in text or '"--design"' in text

    def sketch(self, design):
        """flux_api.sketch(design) on the library's technology (the project PDK's stack) when this Flux has it, else
        None (caller draws the symbol outline)."""
        if 'sketch' not in self.features:
            return None
        res = call(self.path, ['sketch'], {'design': design, 'technology': self.technology}).get('sketch')
        return None if isinstance(res, dict) and res.get('error') else res


DEFAULT = 'default'     # technology of library() without a project: Flux's own nominal stack


def library(path=None, refresh=False, technology=DEFAULT):
    """The :class:`Library` of ``path`` (default: :func:`discover`). ``technology``: the Flux technology snapshot the
    tap_capability probes run on -- the project PDK's (passive_model.technology_file; None = Flux's nominal stack);
    DEFAULT = Flux's nominal stack as well. Raises FluxUnavailable when none is found."""
    found = discover() if path is None else {'path': str(path), 'source': 'explicit'}
    if not found.get('path'):
        raise FluxUnavailable(found.get('error') or NOT_FOUND)
    folder = Path(found['path'])
    rev, dirty, stamp = _stamp(folder)
    if technology == DEFAULT:
        technology = None                     # Flux's own nominal stack (no technology snapshot ships)
    key = (str(folder.resolve()), stamp, technology)
    with _LOCK:
        if not refresh and key in _CACHE:
            return _CACHE[key]
    data = call(folder, ['library'], {'technology': technology})['library']
    if data.get('error'):
        raise FluxUnavailable('Flux (%s) structure library could not be read: %s' % (folder, data['error']))
    lib = Library(folder, found.get('source'), data, rev or stamp, dirty, technology)
    with _LOCK:
        _CACHE[key] = lib
    return lib


def status():
    """{'ok', 'message', 'discovery', 'provenance'?}: what the Studio shows (NOT_FOUND without Flux)."""
    found = discover()
    if not found.get('path'):
        return {'schema': STATUS_SCHEMA, 'ok': False,
                'message': (found.get('error') or NOT_FOUND) + ' (the structure pack default magnets are kept)',
                'discovery': found}
    try:
        lib = library(found['path'])
    except (FluxUnavailable, OSError, ValueError, subprocess.SubprocessError) as exc:
        return {'schema': STATUS_SCHEMA, 'ok': False, 'message': str(exc), 'discovery': found}
    prov = lib.provenance()
    prov['source'] = found['source']
    msg = 'Flux %s%s · %s · %d structures' % (prov.get('revision') or '?', ' (uncommitted changes)' if prov.get('dirty') else '',
                                         found['source'], len(lib.structures()))
    if found.get('ambiguous'):
        msg += ' · %d Flux folders next to it; the first is used (pin one with tools.flux)' % len(found['ambiguous'])
    return {'schema': STATUS_SCHEMA, 'ok': True, 'message': msg, 'discovery': found, 'provenance': prov}


def reset_cache():
    with _LOCK:
        _CACHE.clear()
