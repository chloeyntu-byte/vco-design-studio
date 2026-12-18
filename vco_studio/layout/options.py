"""Advanced settings file ``vco.layout.options.v1`` (data/schemas/vco.layout.options.v1.schema.json).

One JSON file states every adjustable item of the layout generator; nothing here is a second mechanism, each
section is mapped onto what already exists:

    structure.family/variant/template  -> layout template (floorplan.load_template, --template); template = a path,
                                          ``pack:<id>/<rel>``, ``core:<rel>`` or an old data/layout path (layout.packreg);
                                          the canonical form writes the logical reference (``pack:...`` for a pack)
    design.bank_style/capacitor/naming -> project options of a derived design: the source design's project.json
                                          + these keys -> generator.generate (<workdir>/designs/<...>)
    flux.revision                      -> session Flux revision (a profile copy pinned to it, --flux-rev)
    engine                             -> template key ``engine`` (--set engine=v1)
    frame.*, frame.decap.*             -> registry parameters assembly.ring_* / decap.*.* (--set)
    control.place/gap                  -> sca.*.ctrl_place / sca.*.ctrl_gap (--set)
    params                             -> --set path=value (registry v2 path, alias, instance path, template key)
    verify                             -> api evaluate metrics / api verify checks
    annotate.backend                   -> annotate_backend
    output.lib/cell/workdir            -> --lib / --cell / --workdir (plan|export|...: --out <workdir>/<command>)

Precedence: explicit arguments and command-line ``--set`` win over the file (the file's items go first, the
command line's after them; the last value of a parameter wins).

The normalised form (``canonical``) holds only what changes the layout relative to the template / design / profile
defaults (an entry equal to the template value, ``launch layout options --emit`` defaults, the design's own
bank_style, ... drop out); it is part of the job identity and its hash is recorded in every receipt.

    opts = options.load('my.json')                 # schema check -> Options (OptionsError on errors)
    doc = options.emit('class_b', 'cmos')          # full default settings of a structure (values, ranges, docs)
    rep = options.check('my.json', generated)      # validation + the effective values
"""
import contextlib
import copy
import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import packreg, params, schemacheck

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = 'vco.layout.options.v1'
CHECK_SCHEMA = 'vco.layout.options_check.v1'
DESIGN_KEYS = ('bank_style', 'capacitor', 'naming', 'capacitor_unit', 'switch_unit', 'hierarchy')
# how a project file WITHOUT the key is read (generator.resolve_project; docs/SCHEMATIC.md)
LEGACY_DESIGN = {'bank_style': 'replicate', 'capacitor': 'mim', 'naming': 'v1', 'capacitor_unit': None, 'switch_unit': None,
                 'hierarchy': 'flat'}
FRAME_MAP = {'ring_width': 'assembly.ring_width', 'ring_coil_gap': 'assembly.ring_coil_gap',
             'ring_margin': 'assembly.ring_margin', 'symmetric': 'assembly.ring_symmetric',
             'vdd_ring_width': 'assembly.vdd_ring_width'}
DECAP_MAP = {'enable': 'decap.*.enable', 'kind': 'decap.*.kind', 'unit_sizes': 'decap.*.unit_sizes',
             'column_gap': 'decap.*.column_gap', 'clearance': 'decap.*.clearance'}
CONTROL_MAP = {'place': 'sca.*.ctrl_place', 'gap': 'sca.*.ctrl_gap'}
VERIFY = ('lvs', 'drc', 'rcheck', 'postsim')
DEFAULT_VERIFY = {'lvs': True, 'drc': False, 'rcheck': True, 'postsim': False}     # = api evaluate default
INT_FLAGS = ('assembly.ring_symmetric', 'decap.*.enable')


class OptionsError(ValueError):
    def __init__(self, message, errors=None):
        ValueError.__init__(self, message)
        self.errors = list(errors or [])


def _sha(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


def _rjson(p):
    try:
        return json.loads(Path(p).read_text())
    except (OSError, ValueError):
        return None


def _git_head():
    try:
        return subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=str(ROOT), stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=20).stdout.decode().strip() or 'unknown'
    except (OSError, subprocess.SubprocessError):
        return 'unknown'


def validate(doc):
    """[error] of a settings document: JSON schema + the parameter section's shape."""
    if not isinstance(doc, dict):
        return ['$: expected an object']
    errs = schemacheck.validate(doc, SCHEMA)
    for k, v in (doc.get('params') or {}).items():
        if not k.startswith('_') and '.' not in k and not isinstance(v, dict):
            errs.append('$.params.%s: a block group must be an object {name: value} (or use the full path "%s.<name>")' % (k, k))
    return errs


def _val(x):
    return x['value'] if isinstance(x, dict) and 'value' in x else x


def load(src, base=None):
    """Options from a file path, a dict or an Options (returned as is). Raises OptionsError on schema errors."""
    if isinstance(src, Options):
        return src
    path = None
    if isinstance(src, (str, os.PathLike)):
        path = Path(src).expanduser().resolve()
        try:
            doc = json.loads(path.read_text())
        except OSError as e:
            raise OptionsError('options file %s: %s' % (src, e))
        except ValueError as e:
            raise OptionsError('options file %s is not JSON: %s' % (src, e))
    elif isinstance(src, dict):
        doc = copy.deepcopy(src)
    else:
        raise OptionsError('options: expected a file path or a dict, got %s' % type(src).__name__)
    errs = validate(doc)
    if errs:
        raise OptionsError('options%s do not match %s: %s' % (' ' + str(path) if path else '', SCHEMA, '; '.join(errs[:12])),
                           errs)
    return Options(doc, path, base)


class Options(object):
    """A validated settings document and its mapping onto templates, project options, --set items and API arguments."""

    def __init__(self, doc, path=None, base=None):
        self.doc, self.path = doc, path
        self.base = Path(base) if base else (path.parent if path else Path.cwd())
        st = doc.get('structure') or {}
        self.family, self.variant = st.get('family'), st.get('variant')
        self.template_path = self._abs(st.get('template'))
        de = doc.get('design') or {}
        self.generated = self._abs(de.get('generated'))
        self.design = {k: de[k] for k in DESIGN_KEYS if de.get(k) is not None}
        self.flux_rev = (doc.get('flux') or {}).get('revision')
        self.engine = doc.get('engine')
        ver = doc.get('verify')
        self.metrics = [m for m in VERIFY if dict(DEFAULT_VERIFY, **ver).get(m)] if ver else None
        self.checks = [m for m in self.metrics if m != 'postsim'] if self.metrics else None
        self.annotate_backend = (doc.get('annotate') or {}).get('backend')
        self.by_style = {k: v for k, v in (doc.get('by_bank_style') or {}).items() if not k.startswith('_')}
        self.style = None             # bank_style of the design the items are bound to (bind_style)
        out = doc.get('output') or {}
        self.lib, self.cell = out.get('lib'), out.get('cell')
        self.workdir = self._abs(out.get('workdir'))
        self.items = self._items()

    def _abs(self, p):
        if not p:
            return None
        q = Path(p).expanduser()
        return str(q if q.is_absolute() else (self.base / q).resolve())

    # ------------------------------------------------------------------------------------- --set items
    def _items(self):
        """[(key, value, origin)] in application order: engine, frame, control, params. The same parameter from
        two sections with different values is an error (one file, one value)."""
        out = []
        if self.engine:
            out.append(('engine', self.engine, 'engine'))
        fr = self.doc.get('frame') or {}
        for k, path in FRAME_MAP.items():
            if fr.get(k) is not None:
                out.append((path, fr[k], 'frame.%s' % k))
        dc = fr.get('decap') or {}
        for k, path in DECAP_MAP.items():
            if dc.get(k) is not None:
                out.append((path, dc[k], 'frame.decap.%s' % k))
        co = self.doc.get('control') or {}
        for k, path in CONTROL_MAP.items():
            if co.get(k) is not None:
                out.append((path, co[k], 'control.%s' % k))
        groups = [('params', self.doc.get('params') or {})]
        if self.style and self.by_style.get(self.style):
            groups.append(('by_bank_style.%s' % self.style, self.by_style[self.style]))
        for origin, sec in groups:
            for k, v in sec.items():
                if k.startswith('_'):
                    continue
                if '.' in k:
                    out.append((k, _val(v), origin))
                else:
                    for name, x in v.items():
                        if not name.startswith('_'):
                            out.append(('%s.%s' % (k, name), _val(x), '%s.%s' % (origin, k)))
        conv = []
        seen = {}
        for k, v, origin in out:
            if params.resolve(k) in INT_FLAGS and isinstance(v, bool):
                v = int(v)
            if params.resolve(k) == 'decap.*.unit_sizes' and isinstance(v, list):
                v = ','.join(('%g' % x) for x in v)
            key = params.resolve(k) or k
            if key in seen and seen[key][0] != v and origin.startswith('by_bank_style') \
                    and not seen[key][1].startswith('by_bank_style'):
                # by_bank_style (api 1.6) specialises a params value for the design's bank style: it wins
                conv = [x for x in conv if (params.resolve(x[0]) or x[0]) != key]
            elif key in seen and seen[key][0] != v:
                raise OptionsError('options: %s set twice with different values (%s = %r, %s = %r)' % (
                    key, seen[key][1], seen[key][0], origin, v))
            seen[key] = (v, origin)
            conv.append((k, v, origin))
        return conv

    def bind_style(self, style):
        """Bind the items to a design's bank style (main register): by_bank_style.<style> is applied after params."""
        if style != self.style:
            self.style = style
            self.items = self._items()
        return self

    @property
    def sets(self):
        """launch-style --set items of the file (to be followed by the command line's own)."""
        return ['%s=%s' % (k, json.dumps(v)) for k, v, _ in self.items]

    # ------------------------------------------------------------------------------------- template
    def template_for(self, family, variant):
        """Template path the file asks for (None = the design's default template). family must match the design."""
        if self.family and family and self.family != family:
            raise OptionsError('options structure.family %s does not match the design (%s %s)' % (self.family, family, variant))
        if self.template_path:
            if Path(self.template_path).exists():
                return self.template_path
            p = packreg.resolve(self.template_path)    # pack:<id>/<rel>, core:<rel>, an old data/layout path (packs)
            if not p.exists():
                raise OptionsError('options structure.template %s does not exist' % self.template_path)
            return str(p)
        if self.variant and self.variant != variant:
            p = packreg.template_path(self.family or family, self.variant)
            if not p.exists():
                raise OptionsError('options structure.variant %s: no template %s' % (self.variant, p))
            return str(p)
        return None

    # ------------------------------------------------------------------------------------- design
    def design_changes(self, generated):
        """{key: value} of the design options that differ from the design's project.json (legacy reading of
        a missing key: bank_style replicate, capacitor mim, naming v1)."""
        if not self.design:
            return {}
        proj = _rjson(Path(generated) / 'project.json')
        if proj is None:
            raise OptionsError('options design.%s needs the design project (no project.json in %s)' % (
                '/'.join(sorted(self.design)), generated))
        return {k: v for k, v in sorted(self.design.items()) if proj.get(k, LEGACY_DESIGN[k]) != v}

    def derive_design(self, generated, base):
        """(generated dir to use, changes): the design keys of the file that differ from the design's project (derive)."""
        return derive(generated, self.design_changes(Path(generated).resolve()), base, self.path)

    # ------------------------------------------------------------------------------------- normalisation
    def changing(self, template):
        """[(key, value, canonical key)] of the items that change the layout relative to the template / registry
        values (a no-op entry, e.g. an --emit default, is dropped: the run equals one without it)."""
        tpl = template if isinstance(template, dict) else {}
        ps0 = params.ParamSet(tpl, [])
        base_vals = ps0.snapshot()['values']
        out = []
        for k, v, _ in self.items:
            if params.resolve(k) is None and _inst(k):
                parts = k.split('.')
                base = params.resolve('%s.*.%s' % (parts[0], parts[2]))
                if _baseline(ps0, base, parts[1]) == v:
                    continue
            if params.resolve(k) is not None or _inst(k):
                try:
                    snap = params.ParamSet(tpl, [(k, v)]).snapshot()
                except params.ParamError as e:
                    raise OptionsError(str(e))
                if snap['values'] != base_vals:
                    ck = snap['aliases_used'].get(k) or params.resolve(k) or k
                    # the grid-snapped value (api 1.5.1): two files whose values snap alike are one canonical form
                    out.append((k, snap['values'].get(ck, v), ck))
                continue
            cur, ok = params._getpath(tpl, k.split('.'))
            if not ok or cur != v:
                out.append((k, v, k))
        return out

    def effective_sets(self, template):
        """--set items of the file that change something (to be followed by the command line's own)."""
        return ['%s=%s' % (k, json.dumps(v)) for k, v, _ in self.changing(template)]

    def canonical(self, template, flux_default=None, source_generated=None):
        """What the file changes relative to the defaults (job identity): {structure, design, flux, sets}."""
        tpl = template if isinstance(template, dict) else {}
        sets = {ck: v for _, v, ck in self.changing(tpl)}
        out = {}
        if sets:
            out['sets'] = dict(sorted(sets.items()))
        design = self.design_changes(source_generated) if source_generated else dict(self.design)
        if design:
            out['design'] = design
        if self.flux_rev and self.flux_rev != flux_default:
            out['flux'] = {'revision': self.flux_rev}
        if self.template_path:
            out['structure'] = {'template': packreg.logical(self.template_path)}
        elif self.variant and self.family and tpl.get('variant') != self.variant:
            out['structure'] = {'template': packreg.logical(packreg.template_path(self.family, self.variant))}
        return out

    def record(self, template, flux_default=None, source_generated=None, generated=None, extra=None):
        """Receipt entry: file, hash of the canonical form, canonical, effective (every mapped value)."""
        can = self.canonical(template, flux_default, source_generated)
        eff = {'template': self.template_path, 'structure': {'family': self.family, 'variant': self.variant},
               'design': dict(self.design), 'flux_revision': self.flux_rev, 'engine': self.engine,
               'sets': [{'key': k, 'value': v, 'from': o} for k, v, o in self.items], 'bank_style': self.style,
               'metrics': self.metrics, 'annotate_backend': self.annotate_backend,
               'output': {'lib': self.lib, 'cell': self.cell, 'workdir': self.workdir}}
        if extra:
            eff.update(extra)
        rec = {'schema': SCHEMA, 'file': str(self.path) if self.path else None, 'hash': _sha(can) if can else None,
               'canonical': can, 'effective': eff}
        if source_generated and generated and str(source_generated) != str(generated):
            rec['derived_design'] = {'source': str(source_generated), 'generated': str(generated),
                                     'changes': self.design_changes(source_generated)}
        return rec


def derive(generated, changes, base, options_path=None):
    """(generated dir to use, changes): the source project + ``changes`` (design keys) generated once into
    ``<base>/designs/<family>_<variant>_<tag12>`` (tag = source graph hash, changes, code revision) and reused. Shared by
    the options file (design section) and the API's ``design.*`` overrides (api 1.6)."""
    gen = Path(generated).resolve()
    if not changes:
        return gen, {}
    proj = json.loads((gen / 'project.json').read_text())
    man = _rjson(gen / 'manifest.json') or {}
    tag = _sha({'source': man.get('graph_hash') or _sha(proj), 'changes': changes, 'code': _git_head()})[:12]
    root = Path(base) / 'designs'
    root.mkdir(parents=True, exist_ok=True)
    dest = root / ('%s_%s_%s' % (proj.get('family'), proj.get('variant'), tag))
    with _flock(root / '.lock'):
        if not (dest / 'graph.json').exists():
            from ..generator import generate
            new = copy.deepcopy(proj)
            for k, v in changes.items():
                if v is None:
                    new.pop(k, None)
                else:
                    new[k] = copy.deepcopy(v)
            tmp = Path(tempfile.mkdtemp(prefix='.derive-', dir=str(root)))
            try:
                generate(new, tmp / 'g')
                if dest.exists():
                    shutil.rmtree(str(dest))
                (tmp / 'g').rename(dest)
            finally:
                shutil.rmtree(str(tmp), ignore_errors=True)
            (root / ('%s.json' % dest.name)).write_text(json.dumps(
                {'schema': 'vco.layout.derived_design.v1', 'source': str(gen), 'changes': changes,
                 'options': str(options_path) if options_path else None}, indent=1))
    return dest, changes


def _inst(k):
    parts = k.split('.')
    return len(parts) == 3 and (params.resolve('%s.*.%s' % (parts[0], parts[2])) is not None)


def _rel(p):
    try:
        return str(Path(p).resolve().relative_to(ROOT))
    except ValueError:
        return str(p)


@contextlib.contextmanager
def _flock(path):
    with open(str(path), 'a+') as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def design_base(workdir=None):
    """Where derived designs go: <workdir>/designs, else <runs_root>/layout-api/designs."""
    if workdir:
        return Path(workdir).resolve()
    from .. import site
    return site.runs_root() / 'layout-api'


def flux_profile(flux_rev, workdir, profile=None):
    """Profile path pinned to ``flux_rev`` (a copy of the layout profile in ``workdir``), or ``profile`` unchanged
    when the revision is the profile's own / not given. Returns (profile path or None, revision)."""
    from .tools import load_profile
    prof = load_profile(profile)
    cur = (prof.get('flux') or {}).get('revision')
    if not flux_rev or flux_rev == cur:
        return profile, cur
    prof = dict(prof, flux=dict(prof['flux'], revision=flux_rev))
    prof.pop('_path', None)
    Path(workdir).mkdir(parents=True, exist_ok=True)
    pf = Path(workdir) / ('layout-profile.flux-%s.json' % flux_rev)
    pf.write_text(json.dumps(prof, indent=1))
    return str(pf), flux_rev


def default_flux_revision(profile=None):
    from .tools import load_profile
    try:
        return (load_profile(profile).get('flux') or {}).get('revision')
    except (OSError, RuntimeError, ValueError):
        return None


# ------------------------------------------------------------------------------------------------ prepare (CLI / API)

class Prepared(object):
    """Result of applying options to (generated, template, ...): what a session / command actually uses."""
    __slots__ = ('opts', 'source_generated', 'generated', 'template', 'family', 'variant', 'changes')


def prepare(opts, generated=None, template=None, workdir=None):
    """Resolve the design (derived if the file changes design options) and the template of a run."""
    pr = Prepared()
    pr.opts = opts
    gen = generated or opts.generated
    if not gen:
        raise OptionsError('no generated design: give the directory or design.generated in the options file')
    gen = Path(gen).resolve()
    graph = _rjson(gen / 'graph.json')
    if graph is None:
        raise OptionsError('not a generated design directory (no graph.json): %s' % gen)
    pr.family, pr.variant = graph.get('family'), graph.get('variant')
    packreg.require(pr.family)               # PackNotInstalled(<family>.layout) before any template is read
    pr.source_generated = gen
    pr.template = template or opts.template_for(pr.family, pr.variant)
    pr.generated, pr.changes = opts.derive_design(gen, design_base(workdir or opts.workdir))
    opts.bind_style(main_style(pr.generated))
    return pr


def main_style(generated):
    """bank_style of the main register of a generated design (graph bank_style), None when unknown."""
    g = _rjson(Path(generated) / 'graph.json') or {}
    return ((g.get('bank_style') or {}).get('main') or {}).get('style')


# ------------------------------------------------------------------------------------------------ emit / check

def _baseline(ps0, path, inst=None):
    if inst is not None and (path, inst) in ps0.inst:
        return ps0.inst[(path, inst)][0]
    return ps0.values[path]


def emit(family, variant=None, generated=None, template=None, cell='VCO_DUT', log=None):
    """Full default settings of a structure: every section with the template / profile defaults, and per block
    every tunable parameter this structure uses (value = template / registry value, default, unit, range, doc,
    category, R/C direction, resolved 'auto' value). Builds the layout once in Python (default project of the
    family / variant unless ``generated`` is given; seconds, no EDA)."""
    from . import cli, floorplan
    from .engine import template as tv2
    tpl_path = template
    if not tpl_path and variant:
        p = packreg.template_path(family, variant)
        if not p.exists():
            raise OptionsError('no layout template %s' % p)
        tpl_path = str(p)
    tpl = floorplan.load_template(family, variant, tpl_path) if tpl_path or variant else None
    design_variant = (tpl or {}).get('variant') or variant
    ps0 = params.ParamSet(tpl or {}, [])
    notes = []
    tree = None
    with tempfile.TemporaryDirectory(prefix='vco-layout-emit-') as td:
        gen = Path(generated) if generated else None
        if gen is None:
            from .api import default_design
            gen = default_design(family, design_variant, Path(td) / 'g')
        g = _rjson(gen / 'graph.json') or {}
        if g.get('family') != family:
            raise OptionsError('design %s is %s, not %s' % (gen, g.get('family'), family))
        if tpl is None:
            design_variant = g.get('variant')
            tpl = floorplan.load_template(family, design_variant, None)
            ps0 = params.ParamSet(tpl, [])
        try:
            ctx, _ = cli.build(gen, cell, tpl_path, [], log=log or (lambda m: None))
            tree = cli.params_tree(ctx, ctx.params, show_all=False)
        except Exception as e:      # noqa: BLE001 - fall back to the registry listing
            notes.append('layout build failed (%s: %s): every tunable registry parameter is listed, used unknown'
                         % (type(e).__name__, e))
    mapped = set(FRAME_MAP.values()) | set(DECAP_MAP.values()) | set(CONTROL_MAP.values())
    groups = {}
    rows = tree['modules'] if tree else None
    if rows is None:
        rows = {}
        for path, p in params.REGISTRY.items():
            if p.tunable:
                rows.setdefault(p.module, {'doc': params.MODULES.get(p.module, ''), 'params': {}})['params'][
                    path.split('.', 1)[1]] = {}
    for mod in sorted(rows):
        node = rows[mod]
        g = {'_doc': node.get('doc') or params.MODULES.get(mod, '')}
        if node.get('instances'):
            g['_instances'] = node['instances']
        for name in sorted(node['params']):
            full = '%s.%s' % (mod, name)
            base = params.resolve(full)
            inst = None
            if base is None and _inst(full):
                parts = full.split('.')
                base = params.resolve('%s.*.%s' % (parts[0], parts[2]))
                inst = parts[1]
            if base is None or base in mapped and inst is None:
                continue
            p = params.REGISTRY[base]
            if not p.tunable:
                continue
            r = node['params'][name]
            e = {'value': _baseline(ps0, base, inst), 'default': p.default, 'unit': p.unit, 'range': [p.lo, p.hi],
                 'cat': list(p.cat), 'doc': p.doc, 'source': ps0.source_of(base, inst)}
            if p.constraint:
                e['constraint'] = p.constraint
            if p.auto:
                e['auto'] = p.auto
            if r.get('source') == 'auto' and r.get('value') is not None:
                e['resolved'] = r['value']
            if p.sens:
                e['sens'] = dict(p.sens)
            g[name] = e
        if len([k for k in g if not k.startswith('_')]):
            groups[mod] = g
    b = lambda path: _baseline(ps0, path)        # noqa: E731
    doc = {
        'schema': SCHEMA,
        '_doc': ('Advanced layout settings of %s %s (launch layout options --emit). Edit a value; everything else is '
                 'information. Entries equal to the template value change nothing. null = keep the design / template '
                 'value. Command-line --set wins over this file. docs/LAYOUT_API.md "Advanced settings".'
                 % (family, (tpl or {}).get('variant') if variant is None else variant)),
        'structure': {'family': family, 'variant': variant or design_variant, 'template': None},
        'design': {'generated': None, 'bank_style': None, 'capacitor': None, 'naming': None, 'capacitor_unit': None,
                   'switch_unit': None, 'hierarchy': None,
                   '_choices': {'bank_style': 'replicate | replicate_mcap | scaled, or {register: style} (new projects: '
                                              'replicate_mcap)',
                                'capacitor': 'mom | mim, or {array, fixed, decap} (new projects: mom)',
                                'naming': 'v1 | v2 (new projects: v2)',
                                'capacitor_unit': '{nh: even N} | {aspect: body H/W}, optional tol (default 0.01): MOM bank LSB '
                                                  'unit (nv solved; absent: nh near fabrication.mom.bank_unit_nh)',
                                'switch_unit': '{nf_max: N}: per-bit bank switch split into m equal copies (absent: one '
                                               'device per bit up to the PDK nf limit)',
                                'hierarchy': 'flat | split (api 1.7: <TOP> = Active_TOP + Passive_TOP, needs naming v2; '
                                             'absent: flat)'}},
        'flux': {'revision': default_flux_revision()},
        'engine': tv2.engine_of(tpl or {}),
        'frame': {'ring_width': b('assembly.ring_width'), 'ring_coil_gap': b('assembly.ring_coil_gap'),
                  'ring_margin': b('assembly.ring_margin'), 'symmetric': bool(b('assembly.ring_symmetric')),
                  'vdd_ring_width': b('assembly.vdd_ring_width'),
                  'decap': {'enable': bool(b('decap.*.enable')), 'kind': b('decap.*.kind'),
                            'unit_sizes': b('decap.*.unit_sizes'), 'column_gap': b('decap.*.column_gap'),
                            'clearance': b('decap.*.clearance')}},
        'control': {'place': b('sca.*.ctrl_place'), 'gap': b('sca.*.ctrl_gap')},
        'params': groups,
        'verify': dict(DEFAULT_VERIFY),
        'annotate': {'backend': 'rcannot'},
        'output': {'lib': None, 'cell': cell, 'workdir': None},
    }
    if notes:
        doc['_notes'] = notes
    errs = validate(doc)
    if errs:                       # the emitter must always write a loadable file
        raise OptionsError('emitted settings do not validate: %s' % '; '.join(errs[:5]), errs)
    return doc


def check(src, generated=None, sets=None):
    """Validate a settings file and resolve the values it makes effective (no EDA, no build):
    {status ok|invalid, errors, hash, canonical, effective, params (path -> value, from), violations, design_changes}."""
    out = {'schema': CHECK_SCHEMA, 'status': 'ok', 'errors': []}
    try:
        opts = load(src)
    except OptionsError as e:
        out.update(status='invalid', errors=e.errors or [str(e)])
        return out
    from . import floorplan
    out['file'] = str(opts.path) if opts.path else None
    gen = generated or opts.generated
    family, variant = opts.family, opts.variant
    if gen:
        g = _rjson(Path(gen) / 'graph.json')
        if g is None:
            out.update(status='invalid', errors=['not a generated design directory: %s' % gen])
            return out
        family, variant = g.get('family'), g.get('variant')
        opts.bind_style(main_style(gen))
    if not family:
        out.update(status='invalid', errors=['structure.family (or a design: --generated / design.generated) is needed '
                                             'to resolve the parameters'])
        return out
    try:
        tpath = opts.template_for(family, variant)
        tpl = floorplan.load_template(family, opts.variant if not gen and not tpath else variant, tpath)
        cli_pairs = params.parse_sets(sets or [])
        pairs = params.parse_sets(opts.sets) + cli_pairs
        ps = params.ParamSet(tpl, pairs)
        rec = opts.record(tpl, default_flux_revision(), source_generated=gen)
    except (OptionsError, params.ParamError, OSError, ValueError) as e:
        out.update(status='invalid', errors=[str(e)])
        return out
    unknown = [k for k in ps.unknown if not params._getpath(tpl, k.split('.'))[1]]
    if unknown:
        out['errors'].append('unknown parameter(s): %s (launch layout schema / options --emit)' % ', '.join(unknown))
    eff = {}
    for k, v, o in opts.items:
        eff[k] = {'value': v, 'from': o}
    for k, v in cli_pairs:
        eff[k] = {'value': v, 'from': '--set'}
    viol = [{'where': w, 'text': t} for w, t in ps.violations()]
    out.update(hash=rec['hash'], canonical=rec['canonical'], effective=rec['effective'], params=eff, violations=viol,
               template=packreg.logical(tpath or packreg.template_path(family, variant)),
               family=family, variant=variant)
    if gen:
        out['design_changes'] = opts.design_changes(gen)
    if out['errors'] or viol:
        out['status'] = 'invalid'
    return out
