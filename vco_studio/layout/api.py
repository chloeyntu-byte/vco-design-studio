"""Layout flow and external interface (framework v2 L4/L5): one session per generated design.

    from vco_studio.layout import api
    s = api.session(generated_dir, template=None, pdk='demo_a', workdir=None)
    s.params()                         # parameter tree (registry v2): value, source, range, category, sensitivity
    p = s.plan({'gm.*.strap_width': 6})        # seconds, no EDA: feasibility, bbox, legs, estimates
    j = s.build({'gm.*.strap_width': 6})       # SKILL -> OA -> GDS in a fixed job directory, cached by key
    s.verify(j, ['lvs', 'rcheck'])             # Calibre LVS / DRC / xRC + rcannot series-R check
    s.parasitics(j)                    # per net R_access / R_dc / C, attributed to blocks and parameters
    s.suggest(j)                       # hotspot -> parameter, direction, bound, side effect
    s.annotate(j)                      # rcannot values (tank star R, DC path R, C on every net) + annotate-netlist
                                       # -> circuit.scs of the design with them (backend='legacy': 1.1 writer)
    s.evaluate(overrides, metrics=['lvs', 'rcheck', 'postsim'])   # optimizer entry point, cached by key
    s = api.session(generated_dir, options='my.json')            # advanced settings vco.layout.options.v1
                                       # (launch layout options --emit); method overrides win over the file

Every method returns a JSON-serialisable dict carrying ``schema`` (data/schemas/vco.layout.*.json) and ``status``
('ok' | 'fail' | 'error'). Classified failures never raise: ``error = {category, message, details}`` with category
``infeasible`` (plan / parameter violations), ``build_failed`` (SKILL / stream-out), ``lvs_incorrect``,
``tool_error`` (Calibre / rcannot / Spectre / environment) or ``invalid_request`` (API misuse: unknown job, ...).

Locks: every Cadence / Calibre call goes through ``Tools.run`` (layout profile ``lock_command`` = ``configured layout lock``); Spectre runs under the site ``sim_lock_command`` (``configured simulation lock``), because
``launch simulate`` does not lock by itself. rcannot summary / values / annotate-netlist are pure Python (no lock).
docs/LAYOUT_API.md is the user documentation (job directory, cache, versioning).
"""
import contextlib
import copy
import datetime
import fcntl
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from . import checks, cli, floorplan, packreg, params
from . import modules as _modules
from . import options as _options

ROOT = Path(__file__).resolve().parents[2]
API_VERSION = '1.29.0'
LVS_SCOPES = ('all', 'top')          # api 1.24: split LVS scope (verify / launch layout lvs / ring --lvs-scope)
SCHEMAS = {
    'params': 'vco.layout.params_tree.v1',        # params() response; the registry itself is params.SCHEMA
    'registry': params.SCHEMA,                    # vco.layout.params.v2 (launch layout schema)
    'plan': 'vco.layout.plan.v1',
    'job': 'vco.layout.job.v1',
    'parasitics': 'vco.layout.parasitics.v1',
    'evaluate': 'vco.layout.evaluate.v1',
    'suggest': 'vco.layout.suggest.v1',
    'annotate': 'vco.layout.annotate.v1',
    'sim': 'vco.layout.sim.v1',
    'options': 'vco.layout.options.v1',            # advanced settings file (options.py)
    'options_check': 'vco.layout.options_check.v1',  # options --check / check_options()
    'decap': 'vco.layout.decap.v1',                # layout-receipt.json `decap` (engine/frame.decap)
    'decap_config': 'vco.layout.decap_config.v1',  # decap_config() response
    'instance_map': 'vco.layout.instance_map.v1',  # layout-receipt.json `instance_map` (m-split copies)
    'modules': 'vco.layout.modules.v1',            # modules() (api 1.5)
    'module_evaluate': 'vco.layout.module_evaluate.v1',  # module_evaluate() (api 1.5)
    'interface': 'vco.interface.v1',               # hierarchy split interface file (api 1.7, docs/INTERFACE_V1.md)
}
CATEGORIES = ('infeasible', 'build_failed', 'lvs_incorrect', 'tool_error', 'invalid_request')
CHECKS = ('lvs', 'drc', 'rcheck')
METRICS = ('lvs', 'drc', 'rcheck', 'postsim')
DEFAULT_ANNOT_NETS = None          # None = rules r_limits tank_nets + dc_nets present in the extraction
# post-layout netlist backends: 'rcannot' (v2: rcannot values star / r-path / C + annotate-netlist, layout/annotate.py)
# and 'legacy' (1.0/1.1: rcannot values gate / r-term + the netlist writer of this module)
ANNOTATE_BACKENDS = ('rcannot', 'legacy')
DEFAULT_ANNOTATE_BACKEND = 'rcannot'
# files derived from one build of a job (removed when the job is rebuilt: a new generation)
DERIVED_FILES = ('evaluate_*.json', 'parasitics.json', 'rcheck.json', 'verify-*.json', 'verify-receipt.json',
                 'layout-receipt.json')
RETRYABLE = ('tool_error', 'invalid_request')    # never cached: the next call runs the step again
CHECK_DEPS = {'lvs': (), 'drc': (), 'rcheck': ('lvs',)}


class ApiError(Exception):
    def __init__(self, category, message, details=None):
        assert category in CATEGORIES, category
        self.category, self.message, self.details = category, message, details or {}
        super(ApiError, self).__init__('%s: %s' % (category, message))

    def as_dict(self):
        return {'category': self.category, 'message': self.message, 'details': _clean(self.details)}


def _status_of(err):
    """Response status of a classified error: 'error' for tool / API problems (retryable), 'fail' for results
    (infeasible, build_failed, lvs_incorrect). ``err``: ApiError or its dict."""
    cat = err.category if isinstance(err, ApiError) else (err or {}).get('category')
    return 'error' if cat in RETRYABLE or cat is None else 'fail'


def _retryable(stage):
    """True when a stage record must not be reused (missing, running, tool error)."""
    if not isinstance(stage, dict) or stage.get('status') not in ('ok', 'fail'):
        return True
    return (stage.get('error') or {}).get('category') in RETRYABLE


def _clean(x):
    """JSON-safe copy: inf / nan -> None, tuples -> lists, Paths -> str."""
    if isinstance(x, float):
        return x if math.isfinite(x) else None
    if isinstance(x, dict):
        return {str(k): _clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_clean(v) for v in x]
    if isinstance(x, Path):
        return str(x)
    if x is None or isinstance(x, (str, int, bool)):
        return x
    return str(x)


def _now():
    return datetime.datetime.now().isoformat(timespec='seconds')


def _wjson(path, obj):
    """Atomic write: a temp file private to this process / call (two writers never share a temp name), then rename."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name('.%s.%d.%s.tmp' % (path.name, os.getpid(), uuid.uuid4().hex[:12]))
    try:
        tmp.write_text(json.dumps(_clean(obj), indent=1, allow_nan=False))
        os.replace(str(tmp), str(path))
    finally:
        if tmp.exists():
            tmp.unlink()


def _rjson(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def _sha(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


def _sha_ordered(obj):
    """Hash that keeps dict key order (template sections whose order is meaning: connect, place)."""
    return hashlib.sha256(json.dumps(obj, default=str).encode()).hexdigest()


def _strip_notes(x):
    """Profile without what does not change a result: keys starting with '_' (notes, path), lock commands."""
    if isinstance(x, dict):
        return {k: _strip_notes(v) for k, v in x.items() if not str(k).startswith('_') and k not in ('lock_command',)}
    if isinstance(x, list):
        return [_strip_notes(v) for v in x]
    return x


def _stderr(msg):
    print(msg, file=sys.stderr)


def code_revision():
    """git HEAD of this checkout (+ '-dirty-<hash>' when the layout code or data differ from it); cache keys use it.
    (cwd= instead of git -C: the host git 1.8 has no -C.)"""
    try:
        rev = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=str(ROOT), stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, timeout=20).stdout.decode().strip()
        diff = subprocess.run(['git', 'diff', 'HEAD', '--', 'vco_studio/layout', 'vco_studio/lvs_cdl.py',
                               'data/layout', 'data/layout_rules', 'packs/layout'], cwd=str(ROOT), stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        rev, diff = '', b''
    if not rev:
        rev = 'version-' + (ROOT / 'VERSION').read_text().strip() if (ROOT / 'VERSION').exists() else 'unknown'
    return rev + ('-dirty-' + hashlib.sha256(diff).hexdigest()[:10] if diff else '')


def _flux_commit(prof, cache_dir=None):
    """Full commit of the profile's Flux revision (cache stamp, else git rev-parse in the read-only source)."""
    fl = prof.get('flux') or {}
    rev = fl.get('revision')
    if not rev:
        return None
    stamp = _rjson(Path(cli.flux_cache(prof, cache_dir)) / ('flux-%s' % rev) / '.flux-stamp.json')
    if stamp and stamp.get('commit'):
        return stamp['commit']
    try:
        out = subprocess.run(['git', 'rev-parse', rev], cwd=fl.get('source') or '.', stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, timeout=20).stdout.decode().strip()
    except (OSError, subprocess.SubprocessError):
        out = ''
    return out or rev


def overrides_to_sets(overrides):
    """{path: value} | ['path=value', ...] | None -> launch-style --set items."""
    if not overrides:
        return []
    if isinstance(overrides, dict):
        return ['%s=%s' % (k, json.dumps(v)) for k, v in sorted(overrides.items())]
    return [str(x) for x in overrides]


_HELD = threading.local()        # lock files this thread holds (re-entrant: evaluate -> build / verify / parasitics)


@contextlib.contextmanager
def _flock(path):
    """Exclusive job lock (flock on <job>/.lock), re-entrant per thread. Every read-modify-write of a job directory
    (build, verify, parasitics, suggest, annotate, postsim, evaluate) runs under it, so two processes or threads
    working on one key serialise and the second one sees the first one's results (cache re-checked inside)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    key = str(path.resolve())
    held = getattr(_HELD, 'paths', None)
    if held is None:
        held = _HELD.paths = {}
    if held.get(key):
        held[key] += 1
        try:
            yield
        finally:
            held[key] -= 1
        return
    with open(key, 'a+') as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        held[key] = 1
        try:
            yield
        finally:
            held.pop(key, None)
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _job_path(job):
    """Job directory of a job dict / directory / job.json path (None when it cannot be told)."""
    if isinstance(job, dict):
        return Path(job['dir']) if job.get('dir') else None
    if job is None:
        return None
    d = Path(job)
    return d.parent if d.name == 'job.json' else d


def _job_locked(fn):
    """Run a job method under the job lock (the whole read-modify-write of the job directory)."""
    import functools

    @functools.wraps(fn)
    def wrapper(self, job, *a, **kw):
        d = _job_path(job)
        if d is None or not d.is_dir():
            return fn(self, job, *a, **kw)
        with _flock(d / '.lock'):
            return fn(self, job, *a, **kw)
    return wrapper


def session(generated_dir=None, template=None, pdk='demo_a', workdir=None, cell=None, profile=None, cache_dir=None,
            log=None, flux_rev=None, annotate_backend=None, options=None, interface=None, pin_mode=None,
            passive_structures=None):
    """Session of one generated design. ``options``: advanced settings (vco.layout.options.v1 file path or dict,
    docs/LAYOUT_API.md "Advanced settings"); explicit arguments win over it, overrides given to the methods win
    over its parameter items. ``interface`` (api 1.11): a delivered interface.json (vco.interface.v1); every build of
    the session is a hierarchy split on Flux's coil designs from it (as ``launch layout plan --interface``).
    ``passive_structures`` (api 1.26, contract §27): {magnet name or role: structure | {structure, mode, overrides}}:
    those magnets are switched to another registered structure of their class first (``passive_switch``, as
    ``launch layout plan --passive-structure``; on ``interface`` when given, else on a plain split build) and every
    build of the session uses the switched interface; receipt ``session.passive_switch``."""
    return Session(generated_dir, template, pdk, workdir, cell, profile, cache_dir, log, flux_rev, annotate_backend,
                   options, interface, pin_mode, passive_structures)


def load_options(src):
    """Validated advanced settings (vco.layout.options.v1) from a file path or a dict (raises ApiError invalid_request)."""
    try:
        return _options.load(src)
    except _options.OptionsError as e:
        raise ApiError('invalid_request', str(e), {'errors': e.errors})


def emit_options(family, variant=None, generated=None, template=None):
    """Full default advanced settings of a structure (launch layout options --emit)."""
    return _options.emit(family, variant, generated, template)


def check_options(src, generated=None, sets=None):
    """Validation + effective values of a settings file (launch layout options --check)."""
    return _options.check(src, generated, sets)


def default_design(family, variant, out_dir):
    """Generate the demo_a RF MOS layout template example into ``out_dir`` (reused when it holds a design already).
    The template's bank PCells use the foundry RF switch. Real designs come from
    the design flow (launch generate / deliver)."""
    out = Path(out_dir).resolve()
    if not (out / 'graph.json').exists():
        from ..catalog import default_project
        from ..generator import generate
        project = default_project(family, variant, 'demo_a')
        project['switch_device'] = 'binding_device'
        generate(project, out)
    return out


def params_hash(registry_hash, flux_commit):
    """API parameter hash: registry v2 snapshot hash + the Flux commit the magnetic geometry comes from (the same
    values with another Flux revision are another layout)."""
    return _sha({'registry': registry_hash, 'flux': flux_commit})


DESIGN_PREFIX = 'design.'


def split_design_overrides(overrides):
    """(design items {key path: value}, the other overrides) of a request (api 1.6). Design keys: ``design.<key>`` or
    ``design.<key>.<field>`` with <key> one of the project options of a derived design (options.DESIGN_KEYS, e.g.
    ``design.capacitor_unit.nh``, ``design.switch_unit.nf_max``, ``design.bank_style``)."""
    if not overrides:
        return {}, overrides
    items = overrides.items() if isinstance(overrides, dict) else params.parse_sets(overrides_to_sets(overrides))
    des, rest = {}, {}
    for k, v in items:
        if isinstance(k, str) and k.startswith(DESIGN_PREFIX):
            des[k] = v
        else:
            rest[k] = v
    if not des:
        return {}, overrides
    return des, (rest if isinstance(overrides, dict) else overrides_to_sets(rest))


def design_changes(project, items):
    """{project key: new value} of design items (``design.<key>[.<field>]``) that differ from the project; raises
    ApiError(infeasible) for an unknown key."""
    out = {}
    for k, v in sorted(items.items()):
        parts = k[len(DESIGN_PREFIX):].split('.')
        key = parts[0]
        if key not in _options.DESIGN_KEYS:
            raise ApiError('infeasible', 'unknown design key %s (use design.<%s>[.<field>])' % (k, '|'.join(_options.DESIGN_KEYS)),
                           {'unknown': [k]})
        cur = out.get(key, project.get(key, _options.LEGACY_DESIGN.get(key)))
        if len(parts) == 1:
            new = v
        elif len(parts) == 2:
            new = dict(cur) if isinstance(cur, dict) else {}
            if key == 'capacitor_unit' and parts[1] in ('nh', 'aspect'):
                new.pop('aspect' if parts[1] == 'nh' else 'nh', None)        # one of nh / aspect
            if v is None:
                new.pop(parts[1], None)
            else:
                new[parts[1]] = v
            new = new or None
        else:
            raise ApiError('infeasible', 'design key %s: at most one field (design.<key>.<field>)' % k, {'unknown': [k]})
        out[key] = new
    return {k: v for k, v in out.items() if v != project.get(k, _options.LEGACY_DESIGN.get(k))}


def _derived_actual(gen):
    """What a derived design actually got: bank capacitor unit and per-bit nv / nh / m / C, switch copies."""
    fab = _rjson(Path(gen) / 'fabrication.json', {}) or {}
    bc = fab.get('bank_caps') or {}
    caps = [{'path': c['path'], 'bit': c.get('bit'), 'nv': c['nv'], 'nh': c['nh'], 'm': c['m'],
             'c_fF': round(c['c_eff_f'] * 1e15, 4)} for c in bc.get('caps') or [] if c['path'].rsplit('/', 1)[-1] in ('C3', 'CP')]
    g = _rjson(Path(gen) / 'graph.json', {}) or {}
    sw = {}
    for sub in g.get('subcircuits', []):
        if '_R3B' in sub['name'] or 'CTB' in sub['name']:
            for i in sub['instances']:
                if i.get('role') == 'nmos':
                    sw[sub['name']] = {'nf': int(i['parameters'].get('nf', 1)), 'm': int(i['parameters'].get('m', 1))}
    unit = bc.get('unit') or []
    return {'capacitor_unit': ({k: unit[0][k] for k in ('requested', 'nv', 'nh', 'c_target_f', 'c_eff_f', 'error_rel',
                                                         'tol', 'body_um', 'aspect')} if unit else None),
            'bank_caps': caps, 'switches': sw}


class Session(object):
    """One generated design (+ layout template, PDK, top cell name); jobs live under ``workdir/jobs/<key16>``."""

    def __init__(self, generated_dir=None, template=None, pdk='demo_a', workdir=None, cell=None, profile=None,
                 cache_dir=None, log=None, flux_rev=None, annotate_backend=None, options=None, interface=None, pin_mode=None,
                 passive_structures=None):
        self.options, self.options_record, self.source_generated, self._opt_sets = None, None, None, []
        self._derived, self.derived_rec = {}, None
        self.default_lib = None
        if options is not None:
            opts = self.options = load_options(options)
            try:
                pr = _options.prepare(opts, generated_dir, template, workdir)
            except _options.OptionsError as e:
                raise ApiError('invalid_request', str(e), {'errors': e.errors})
            generated_dir, template = pr.generated, pr.template
            self.source_generated = pr.source_generated
            workdir = workdir or opts.workdir
            cell = cell or opts.cell
            flux_rev = flux_rev or opts.flux_rev
            annotate_backend = annotate_backend or opts.annotate_backend
            self.default_lib = opts.lib
        cell = cell or 'VCO_DUT'
        if generated_dir is None:
            raise ApiError('invalid_request', 'no generated design directory (argument or options design.generated)')
        self.generated = Path(generated_dir).resolve()
        self.annotate_backend = annotate_backend or DEFAULT_ANNOTATE_BACKEND
        if self.annotate_backend not in ANNOTATE_BACKENDS:
            raise ApiError('invalid_request', 'unknown annotate_backend %r (use %s)' % (annotate_backend, list(ANNOTATE_BACKENDS)))
        if not (self.generated / 'graph.json').exists():
            raise ApiError('invalid_request', 'not a generated design directory (no graph.json): %s' % self.generated)
        self.graph = json.loads((self.generated / 'graph.json').read_text())
        self.family, self.variant = self.graph.get('family'), self.graph.get('variant')
        packreg.require(self.family)          # api 1.28: PackNotInstalled(<family>.layout) before any template is read
        # a template argument may be pack:<id>/<rel>, core:<rel> or an old data/layout path (resolved into its pack)
        self.template = str(packreg.resolve(template).resolve()) if template else None
        # api 1.11: delivered interface (ringfit.interface_inputs, as launch layout ring self mode)
        self.interface, self._iface_in = (str(Path(interface).resolve()) if interface else None), None
        self.pin_mode = pin_mode
        self.passive_switch = None
        if passive_structures:
            # api 1.26 (contract §27): switch magnets within their class, then use the switched interface
            from . import passive_switch
            try:
                specs = passive_switch.parse_specs(None, passive_structures)
                doc, self.passive_switch = passive_switch.prepare(self.generated, cell, specs, interface=self.interface,
                                                                  template=self.template, cache_dir=cache_dir,
                                                                  profile=profile, pin_mode=pin_mode)
            except passive_switch.PassiveSwitchError as e:
                raise ApiError('invalid_request', str(e), {'errors': e.errors, 'passive_switch': e.receipt})
            sw = Path(workdir or (self.generated.parent / 'passive-switch')).resolve() / 'passive-switch'
            sw.mkdir(parents=True, exist_ok=True)
            (sw / 'interface.json').write_text(json.dumps(doc, indent=1, default=str))
            (sw / 'passive-switch.json').write_text(json.dumps(self.passive_switch, indent=1, default=str))
            self.interface = str(sw / 'interface.json')
        if self.interface:
            from . import hier, ringfit
            try:
                doc = json.loads(Path(self.interface).read_text())
                from . import leg_geometry      # layout validation P1-2: leg compaction recorded with its gaps
                leg_geometry.check_layout_sets(doc, where='session interface')
                ov, pts, dfi = ringfit.interface_inputs(self.generated, doc, self.template)
                self.pin_mode = self.pin_mode or hier.interface_pin_mode(doc)
            except (OSError, ValueError, KeyError) as e:
                raise ApiError('invalid_request', 'interface %s: %s: %s' % (interface, type(e).__name__, e))
            self._iface_in = {'override': ov, 'points': pts, 'record': dfi}
        self.pdk, self.cell, self.profile, self.cache_dir = pdk, cell, profile, cache_dir
        self.log = log or _stderr
        man = _rjson(self.generated / 'manifest.json', {})
        self.graph_hash = man.get('graph_hash') or _sha(self.graph)
        if workdir is None:
            from .. import site
            workdir = site.runs_root() / 'layout-api' / ('%s_%s_%s' % (self.family, self.variant, self.graph_hash[:12]))
        self.workdir = Path(workdir).resolve()
        self.workdir.mkdir(parents=True, exist_ok=True)
        self._rev = None
        from .tools import load_profile
        prof = load_profile(profile)
        flux_default = (prof.get('flux') or {}).get('revision')
        if flux_rev and flux_rev != flux_default:
            # a session-private copy of the layout profile pinned to this Flux revision (cache: fluxcache/flux-<rev>)
            self.profile, _ = _options.flux_profile(flux_rev, self.workdir, profile)
            prof = load_profile(self.profile)
        self.flux_rev = (prof.get('flux') or {}).get('revision')
        self.flux_commit = _flux_commit(prof, self.cache_dir)
        if self.options is not None:
            try:
                tpl = self._template_obj()
                self._opt_sets = self.options.effective_sets(tpl)     # no-op entries (e.g. --emit defaults) dropped
                self.options_record = self.options.record(tpl, flux_default, self.source_generated, self.generated)
            except _options.OptionsError as e:
                raise ApiError('invalid_request', str(e), {'errors': e.errors})

    # ------------------------------------------------------------------------------------------------ helpers
    @property
    def rev(self):
        if self._rev is None:
            self._rev = code_revision()
        return self._rev

    def _template_obj(self):
        from .ctx import design_pdk
        return floorplan.load_template(self.family, self.variant, self.template, pdk=design_pdk(self.generated))

    # ------------------------------------------------------------------------------------------------ design overrides
    def _for_design(self, changes):
        """Session of the design derived from this one by ``changes`` (project keys; generated once under
        <workdir>/designs, options.derive). Same workdir, template, cell, options items and tools."""
        tag = _sha(changes)
        if tag in self._derived:
            return self._derived[tag]
        try:
            gen, _ = _options.derive(self.generated, changes, self.workdir)
        except ValueError as e:              # the generator refusing the design keys (capacitor_unit tolerance, ...)
            raise ApiError('infeasible', 'design overrides %s: %s' % (json.dumps(changes, sort_keys=True), e),
                           {'design_changes': changes, 'source': 'generator'})
        sub = copy.copy(self)
        sub._derived = {}
        sub.generated = Path(gen).resolve()
        sub.graph = json.loads((sub.generated / 'graph.json').read_text())
        sub.graph_hash = (_rjson(sub.generated / 'manifest.json', {}) or {}).get('graph_hash') or _sha(sub.graph)
        sub.source_generated = self.source_generated or self.generated
        if self.options is not None and self.options.by_style:
            # by_bank_style items follow the derived design's bank style (design.bank_style override)
            st = _options.main_style(sub.generated)
            if st != self.options.style:
                sub.options = copy.copy(self.options).bind_style(st)
                tpl = sub._template_obj()
                sub._opt_sets = sub.options.effective_sets(tpl)
                sub.options_record = sub.options.record(tpl, _options.default_flux_revision(self.profile),
                                                        sub.source_generated, sub.generated)
        sub.derived_rec = {'source': str(self.generated), 'generated': str(sub.generated), 'graph_hash': sub.graph_hash,
                           'changes': changes, 'actual': _derived_actual(sub.generated)}
        self._derived[tag] = sub
        return sub

    def _route(self, overrides):
        """(session, overrides without design keys): a request with ``design.*`` items (api 1.6) runs on the derived
        design's session; ``None`` session when it has none. Raises ApiError (infeasible) for a bad design key."""
        items, rest = split_design_overrides(overrides)
        if not items:
            return None, overrides
        proj = _rjson(self.generated / 'project.json', {}) or {}
        ch = design_changes(proj, items)
        if not ch:
            return None, rest
        return self._for_design(ch), rest

    def _ctx_any(self, overrides):
        """_ctx of a request that may carry design.* items (runs on the derived design's session)."""
        sub, rest = self._route(overrides)
        return (sub or self)._ctx(rest)

    def _route_job(self, job):
        """Session that built ``job`` (the derived design's when the job records one)."""
        try:
            j = self.load_job(job)
        except ApiError:
            return None
        dd = j.get('derived_design') or {}
        if dd.get('changes') and str(dd.get('generated')) != str(self.generated):
            return self._for_design(dd['changes'])
        return None

    def _route_fail(self, kind, e):
        """Result of a request refused at its design.* items (api 1.6), in the method's own schema."""
        err = dict(e.as_dict(), stage='design')
        st = _status_of(e)
        base = {'schema': SCHEMAS[kind], 'api': API_VERSION, 'status': st, 'error': err}
        if kind == 'params':
            base['kind'] = 'tree'
        elif kind == 'plan':
            base.update(feasible=False, design=self._design_rec(), violations=[])
        elif kind == 'job':
            base.update(key=None, dir=None, stages={'plan': {'status': 'fail', 'error': err, 'finished': _now()}}, stage='plan',
                        cached=False, design=self._design_rec())
        elif kind == 'evaluate':
            base.update(metrics=[], stages={}, objectives={}, design=self._design_rec(), cached=False)
        elif kind == 'modules':
            base.update(structure='%s/%s' % (self.family, self.variant), modules=[])
        elif kind == 'module_evaluate':
            base.update(module=None, structure='%s/%s' % (self.family, self.variant), key=None, job_dir=None, stages={},
                        objectives={}, metrics_def=[], params_hash=None, cached=False, elapsed_s=0.0, ignored_overrides=[])
        return _clean(base)

    def _with_derived(self, res):
        if isinstance(res, dict) and self.derived_rec is not None:
            res['derived_design'] = self.derived_rec
        return res

    def _check_keys(self, sets):
        """Unknown keys (neither registry path / alias nor an existing template key) are refused: a typo must not
        silently become a new template entry."""
        tpl = self._template_obj()
        try:
            unknown = params.ParamSet(tpl, params.parse_sets(sets)).unknown
        except params.ParamError as e:
            raise ApiError('infeasible', str(e))
        bad = []
        for k in unknown:
            k = k[0] if isinstance(k, (list, tuple)) else k
            _, ok = params._getpath(tpl, k.split('.'))
            if not ok:
                bad.append(k)
        if bad:
            raise ApiError('infeasible', 'unknown parameter(s): %s (see params() / launch layout schema)' % ', '.join(bad),
                           {'unknown': bad})

    def _snap_record(self, overrides):
        """{where: {requested, snapped, step, source}} of a request without building (api 1.5.1; params.SNAP_RULE): what
        the grid snap moves. {} when the request cannot be resolved (the build reports why)."""
        try:
            sets = list(self._opt_sets) + overrides_to_sets(overrides)
            ps, _ = cli.param_set(self._template_obj(), sets)
            return ps.snapshot().get('snapped') or {}
        except Exception:      # noqa: BLE001 - informative only: range / key errors come back from the build
            try:
                ps = params.ParamSet(self._template_obj(), params.parse_sets(list(self._opt_sets) + overrides_to_sets(overrides)))
                return ps.snapshot().get('snapped') or {}
            except Exception:  # noqa: BLE001
                return {}

    def _ctx(self, overrides):
        """(ctx, top, sets): the Python build (seconds, no EDA). Raises ApiError('infeasible') on plan violations."""
        sets = list(self._opt_sets) + overrides_to_sets(overrides)      # options first: overrides / --set win
        self._check_keys(sets)
        try:
            if self._iface_in is not None:
                from . import ringfit
                ctx, top, rf = ringfit.build_on_interface(self.generated, self.cell, self.template, sets, self.cache_dir,
                                                          self.profile, log=lambda m: None,
                                                          override=self._iface_in['override'], points=self._iface_in['points'],
                                                          record=self._iface_in['record'], pin_mode=self.pin_mode)
                ctx.report['ring_fit'] = rf
            else:
                ctx, top = cli.build(self.generated, self.cell, self.template, sets, self.cache_dir, self.profile,
                                     log=lambda m: None, pin_mode=self.pin_mode)
        except checks.LayoutCheckError as e:
            raise ApiError('infeasible', str(e), {'violations': e.violations})
        except params.ParamError as e:
            raise ApiError('infeasible', str(e))
        except RuntimeError as e:
            # Flux refusing the coil request (leg_gap_infeasible, tap_midpoint_shift, ...) is a property of the
            # parameters; anything else from the Flux child / tools is a tool failure
            msg = str(e)
            if msg.startswith('Flux rejected') or getattr(e, 'errors', None):
                raise ApiError('infeasible', msg, {'flux_errors': getattr(e, 'errors', None), 'source': 'flux'})
            raise ApiError('tool_error', msg, {'type': type(e).__name__})
        except (OSError, subprocess.SubprocessError) as e:
            raise ApiError('tool_error', str(e), {'type': type(e).__name__})
        except ValueError as e:
            # layout generators refusing geometry they cannot draw (PlaceError / RouteError / NetShort, leg gap too
            # small for a bank, ...): the parameter set is not drawable
            raise ApiError('infeasible', '%s: %s' % (type(e).__name__, e), {'type': type(e).__name__})
        return ctx, top, sets

    def _key(self, ctx, sets, lib=None):
        """(key, identity). Registry values enter through the snapshot hash (every alias already resolved to its v2
        path, so two spellings of one parameter give one key); only the plain template overrides that are not
        registry parameters are hashed as given (canonical JSON, last value wins). The template hash keeps the key
        order (``connect`` routes in insertion order: reordering nets is another layout). The tool configuration
        (layout profile without notes / lock command) and an explicit OA library name are part of the identity."""
        snap = ctx.params.snapshot()
        meta = ctx.phys['meta']
        unknown = set(getattr(ctx.params, 'unknown', None) or [])
        legacy = {}
        for k, v in params.parse_sets(sets):
            if k in unknown:
                legacy[k] = v
        ident = {'design': meta.get('physical_identity'), 'graph_hash': meta.get('graph_hash'),
                 'template': _sha_ordered(self._template_obj()), 'params': snap['hash'],
                 'legacy_sets': ['%s=%s' % (k, json.dumps(v, sort_keys=True)) for k, v in sorted(legacy.items())],
                 'cell': self.cell, 'pdk': self.pdk, 'layout_rules': _sha(ctx.rules),
                 'code': self.rev, 'flux': self.flux_commit, 'tools': self.tools_hash,
                 'lib': lib or self.default_lib or None}
        if getattr(ctx, 'split', None) is not None:
            ident['hierarchy'] = 'split'      # api 1.7; flat keys unchanged
            pin_mode = getattr(ctx.split, 'report', {}).get('pin_mode')
            if pin_mode:
                ident['pin_mode'] = pin_mode
        if self._iface_in is not None:        # api 1.11: what the delivered interface changes (keys without it unchanged)
            ident['interface'] = _sha({'override': self._iface_in['override'], 'points': self._iface_in['points']})
        pk = packreg.identity(self.family)
        if pk is not None:                    # api 1.28: layout pack id + version + files_sha256 (no path; legacy: none)
            ident['pack'] = pk
        can = (self.options_record or {}).get('canonical')
        if can:
            ident['options'] = can        # normalised settings (only what they change); none = key without options
        from .ctx import drc_overrides
        ov = ctx.rules.get('_applied_overrides', [])
        if ov:
            ident['drc_overrides'] = ov   # layout validation b2a: advanced DRC overrides applied (none = key unchanged)
        return _sha(ident), ident

    @property
    def tools_hash(self):
        """Hash of the tool configuration a job depends on (layout profile: tool env, PDK, Flux source, rcannot)."""
        if getattr(self, '_tools_hash', None) is None:
            from .tools import load_profile
            self._tools_hash = _sha(_strip_notes(load_profile(self.profile)))
        return self._tools_hash

    def job_dir(self, key):
        return self.workdir / 'jobs' / key[:16]

    def load_job(self, job):
        """Job dict | job directory | job.json path -> job dict (from disk, current state)."""
        if isinstance(job, dict):
            d = Path(job.get('dir') or '')
        else:
            d = Path(job)
            if d.name == 'job.json':
                d = d.parent
        j = _rjson(d / 'job.json')
        if not j:
            raise ApiError('invalid_request', 'no job at %s (build first)' % d)
        return j

    def _job_ctx(self, job):
        """Python rebuild of a job's layout; refuses a job whose full identity (design, template, parameters, cell,
        PDK, code, Flux, tools, library) differs from what this session would build for the same request."""
        ctx, top, sets = self._ctx(job['request']['overrides'])
        key, ident = self._key(ctx, sets, (job.get('identity') or {}).get('lib'))
        if key != job.get('key'):
            old = job.get('identity') or {}
            diff = sorted(k for k in set(ident) | set(old) if ident.get(k) != old.get(k))
            raise ApiError('invalid_request', 'job %s does not belong to this session (identity differs in %s: build again '
                           'or open the job with its own design / cell / template)' % (str(job.get('key'))[:16], ', '.join(diff) or 'key'),
                           {'differs': diff})
        return ctx, top

    def _tools(self, d):
        from .tools import Tools
        return Tools(Path(d) / 'work', pdk=self.pdk, profile=self.profile, log=self.log)

    # ------------------------------------------------------------------------------------------------ params
    def _geom_hash(self, top):
        """Hash of the drawn layout (SKILL replay with a fixed library name): equal = the same layout."""
        from . import skill
        return hashlib.sha256(skill.script('LIBX', '/x/oa/LIBX', top, replace=True).encode()).hexdigest()

    @staticmethod
    def _probe_values(p, v):
        """Up to two other in-range values of a numeric parameter (x1.25 / x0.8, ints +-1); a string parameter with a
        choice constraint (``v in (...)``): its other choices (api 1.6); else []."""
        if isinstance(v, str) and p.constraint and str(p.constraint).replace(' ', '').startswith('vin('):
            import ast
            try:
                ch = ast.literal_eval(str(p.constraint).split(' in ', 1)[1])
            except (ValueError, SyntaxError, IndexError):
                return []
            return [x for x in ch if x != v][:2]
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return []
        out = []
        for f in (1.25, 0.8, 1.5, 0.6):
            if isinstance(p.default, int) and not isinstance(p.default, bool):
                x = v + (1 if f > 1 else -1) if int(round(v * f)) == v else int(round(v * f))
            else:
                x = round(v * f, 3) if v else round(0.5 if p.lo is None else p.lo + 0.5, 3)
            x = max(x, p.lo) if p.lo is not None else x
            x = min(x, p.hi) if p.hi is not None else x
            if x != v and x not in out:
                out.append(x)
        return out[:2]

    def _probe(self, tree, overrides):
        """row['effective'] (api 1.4): does the value change the drawn layout? Every used numeric tunable row is
        rebuilt (Python, no EDA) with up to two other in-range values and the SKILL replay compared: true = some
        value changes the layout, false = every buildable value gives the same layout (a bound that does not bind
        here, a gap with nothing to separate, ...), null = not probed (not numeric, auto without a value, or no
        probe value buildable). Rows not read by this build are false."""
        ctx, top, _ = self._ctx(overrides)
        base = self._geom_hash(top)
        n = 0
        for m, node in tree['modules'].items():
            for name, row in node['params'].items():
                path = '%s.%s' % (m, name)
                if not row.get('used'):
                    row['effective'] = False
                    continue
                q = params.resolve(path)
                v = row.get('value')
                if v == 'auto':
                    v = row.get('resolved')
                if q is None or not row.get('tunable', True):
                    row['effective'] = None
                    continue
                vals = self._probe_values(params.REGISTRY[q], v)
                cond = row.get('requires') is not None and not row.get('requires_met')
                ov0, b0 = dict(overrides or {}), base
                if cond:            # api 1.6.1: probe on a design that meets the row's requires (requires_example)
                    ov0.update(row.get('requires_example') or {})
                    try:
                        b0 = self._geom_hash(self._ctx_any(ov0)[1])
                    except ApiError as e:
                        row['effective'], row['probe'] = None, [{'under': row.get('requires_example'), 'error': e.category}]
                        continue
                    row['probe_under'] = row.get('requires_example')
                eff, tried = None, []
                for x in vals:
                    try:
                        _c, t2, _s = self._ctx_any(dict(ov0, **{path: x}))
                    except ApiError as e:
                        tried.append({'value': x, 'error': e.category})
                        continue
                    n += 1
                    ch = self._geom_hash(t2) != b0
                    tried.append({'value': x, 'changed': ch})
                    eff = bool(eff) or ch
                    if ch:
                        break
                row['effective'] = ('conditional' if eff else eff) if cond else eff
                row['probe'] = tried
        tree['probe'] = {'builds': n, 'method': 'rebuild with another in-range value, compare the SKILL replay'}
        return tree

    def params(self, tunable_only=False, overrides=None, probe=False):
        """Parameter tree of this design: {modules: {block: {instances, doc, params: {name: row}}}}; a row holds
        value, source (default | template | --set | auto), unit, range, constraint, cat (R/C/area/DRC), tunable,
        sens (direction of R and C when the value grows), used (read by this build), doc. ``probe=True`` (api 1.4)
        adds ``effective`` / ``probe`` per row (:meth:`_probe`, about 0.5 s per used parameter)."""
        try:
            sub, overrides = self._route(overrides)
        except ApiError as e:
            return self._route_fail('params', e)
        if sub is not None:
            return sub._with_derived(sub.params(tunable_only, overrides, probe))
        t0 = time.time()
        try:
            ctx, top, _ = self._ctx(overrides)
        except ApiError as e:
            return _clean({'schema': SCHEMAS['params'], 'kind': 'tree', 'api': API_VERSION, 'status': 'error', 'error': e.as_dict()})
        tree = cli.params_tree(ctx, ctx.params, show_all=True)
        used = ctx.params.used
        conds = _modules.conditional_domains(ctx)
        n = 0
        for m in list(tree['modules']):
            node = tree['modules'][m]
            for name in list(node['params']):
                path = '%s.%s' % (m, name)
                row = node['params'][name]
                base = params.resolve(path) or path
                row['used'] = base in used or path in used
                c = conds.get(base) or conds.get(_star_path(path))
                if c:
                    row.update(copy.deepcopy(c))
                if tunable_only and not row.get('tunable', True):
                    del node['params'][name]
            if not node['params']:
                del tree['modules'][m]
            else:
                n += len(node['params'])
        tree['count'] = n
        if probe:
            try:
                tree = self._probe(tree, overrides)
            except ApiError as e:
                return _clean({'schema': SCHEMAS['params'], 'kind': 'tree', 'api': API_VERSION, 'status': 'error',
                               'error': e.as_dict()})
        return _clean(dict(tree, schema=SCHEMAS['params'], kind='tree', status='ok', api=API_VERSION,
                           registry_schema='data/schemas/vco.layout.params.v2.schema.json', elapsed_s=round(time.time() - t0, 3)))

    # ------------------------------------------------------------------------------------------------ plan
    def plan(self, overrides=None):
        """Seconds, no EDA: feasibility (violations), bbox, legs, modules, warnings, first-order R estimates."""
        try:
            sub, overrides = self._route(overrides)
        except ApiError as e:
            return self._route_fail('plan', e)
        if sub is not None:
            return sub._with_derived(sub.plan(overrides))
        t0 = time.time()
        out = self._opt_rec({'schema': SCHEMAS['plan'], 'api': API_VERSION, 'design': self._design_rec(),
                             'overrides': _clean(overrides or {})})
        try:
            ctx, top, sets = self._ctx(overrides)
        except ApiError as e:
            out.update(status=_status_of(e), feasible=False, error=e.as_dict(), violations=e.details.get('violations') or [],
                       snapped=self._snap_record(overrides), elapsed_s=round(time.time() - t0, 3))
            return _clean(out)
        key, ident = self._key(ctx, sets)
        rep = ctx.report
        snap = ctx.params.snapshot()
        t = rep.get('top') or {}
        bb = t.get('bbox')
        # series-R overruns the router could not fix by widening / changing layer (link, mirrored target, pair dR):
        # a plan with them is not feasible (the layout is still drawn and can be built: status stays ok)
        rviol = list(t.get('route_r_violations') or [])
        out.update(status='ok', feasible=not rviol, violations=[dict(v, rule='route_r', text='route R: %s.%s %.4g > %.4g ohm (%s)' % (
                       v.get('net'), v.get('link'), v.get('r_ohm') or 0, v.get('max_r_ohm') or 0, v.get('kind'))) for v in rviol],
                   route_r_violations=rviol, key=key, job_dir=str(self.job_dir(key)),
                   params_hash=params_hash(snap['hash'], self.flux_commit), registry_hash=snap['hash'],
                   flux={'revision': self.flux_rev, 'commit': self.flux_commit}, non_default=snap['non_default'], top_cell=top.name,
                   snapped=snap.get('snapped') or {}, grid=snap.get('grid'),
                   bbox_um=bb, width_um=t.get('width_um'), height_um=t.get('height_um'),
                   area_um2=round(t['width_um'] * t['height_um'], 1) if t.get('width_um') and t.get('height_um') else None,
                   legs=_legs(t, rep),
                   modules=_plan_modules(ctx), array_geometry=_modules.array_geometry(ctx),
                   ring=(rep.get('engine') or {}).get('ring'), plugin=(rep.get('assembly') or {}).get('plugin'),
                   warnings=list(rep.get('limits') or []) + list((rep.get('checks') or {}).get('warnings') or []),
                   checks=rep.get('checks'), estimates=self._estimates(ctx), elapsed_s=round(time.time() - t0, 3))
        if self.interface:
            out['designs_from_interface'] = self._iface_in['record']
            out['ring_fit'] = rep.get('ring_fit')
            if getattr(ctx, 'split', None) is not None:      # api 1.24: pre-assembly check, no EDA (RCopt layout validation)
                from . import hier, ringfit
                out['precheck'] = ringfit.precheck(json.loads(Path(self.interface).read_text()), hier.interface(ctx.split, ctx),
                                                   profile=self.profile, cache_dir=self.cache_dir)
        out['warnings'] = sorted(set(out['warnings']))
        return _clean(out)

    def _estimates(self, ctx):
        """First-order numbers from the geometry only (no extraction). Legs: EMX fit dR = 0.22 + 1.14 / w ohm per
        100 um of M9 (suggest.RULES 'legs'); C is left to the extraction."""
        t = ctx.report.get('top') or {}
        leg = ctx.report.get('inductor') or ctx.report.get('transformer') or {}
        L, w = t.get('leg_length_um'), leg.get('leg_width')
        est = {}
        if isinstance(w, dict):         # transformer: one lead width per winding
            w = min((float(v) for v in w.values() if isinstance(v, (int, float))), default=None)
        if isinstance(L, dict):         # transformer: leg length per winding -> the longest
            L = max((float(v) for v in L.values() if isinstance(v, (int, float))), default=None)
        if L and w:
            est['leg_R_ohm_each'] = round((0.22 + 1.14 / float(w)) * float(L) / 100.0, 4)
            est['leg_R_basis'] = 'EMX fit 0.22 + 1.14/w ohm per 100 um (M9), L = %.1f um, w = %.1f um' % (L, w)
        return est

    def _design_rec(self):
        rec = {'generated': str(self.generated), 'family': self.family, 'variant': self.variant, 'graph_hash': self.graph_hash,
               'cell': self.cell, 'pdk': self.pdk, 'template': self.template, 'flux_rev': self.flux_rev,
               'flux_commit': self.flux_commit}
        if self.interface:
            rec['interface'] = self.interface
        if self.source_generated is not None and str(self.source_generated) != str(self.generated):
            rec['source_generated'] = str(self.source_generated)
        return rec

    def _opt_rec(self, out):
        if self.options_record is not None:
            out['options'] = self.options_record
        return out

    # ------------------------------------------------------------------------------------------------ build
    def build(self, overrides=None, lib=None, cache=True):
        """SKILL -> virtuoso replay -> OA library -> GDS in ``jobs/<key16>`` (locked per tool call). Returns the job."""
        try:
            sub, overrides = self._route(overrides)
        except ApiError as e:
            return self._route_fail('job', e)
        if sub is not None:
            return sub._with_derived(sub.build(overrides, lib, cache))
        t0 = time.time()
        try:
            ctx, top, sets = self._ctx(overrides)
        except ApiError as e:
            return _clean({'schema': SCHEMAS['job'], 'api': API_VERSION, 'key': None, 'dir': None, 'status': _status_of(e),
                           'error': dict(e.as_dict(), stage='plan'), 'stage': 'plan', 'cached': False,
                           'stages': {'plan': {'status': 'fail', 'error': e.as_dict(), 'finished': _now()}},
                           'design': self._design_rec()})
        key, ident = self._key(ctx, sets, lib)
        d = self.job_dir(key)
        with _flock(d / '.lock'):
            old = _rjson(d / 'job.json')
            if cache and old and old.get('key') == key and (old.get('stages') or {}).get('build', {}).get('status') == 'ok' \
                    and Path(old['files']['gds']).exists():
                old['cached'] = True
                return old
            lib = lib or self.default_lib or ('VL_' + key[:10].upper())
            generation = int((old or {}).get('generation') or 0) + 1
            job = {'schema': SCHEMAS['job'], 'api': API_VERSION, 'key': key, 'identity': ident, 'dir': str(d),
                   'generation': generation,
                   'created': _now(), 'status': 'building', 'design': self._design_rec(), 'lib': lib, 'cell': top.name,
                   'request': {'overrides': overrides if isinstance(overrides, dict) else overrides_to_sets(overrides),
                               'sets': sets},
                   'params': {'hash': params_hash(ctx.params.snapshot()['hash'], self.flux_commit),
                              'registry_hash': ctx.params.snapshot()['hash'], 'flux_rev': self.flux_rev,
                              'flux_commit': self.flux_commit, 'non_default': ctx.params.snapshot()['non_default'],
                              'snapped': ctx.params.snapshot().get('snapped') or {}},
                   'flux': {'revision': self.flux_rev, 'commit': self.flux_commit},
                   'files': {}, 'stages': {}, 'cached': False}
            self._opt_rec(job)
            if self.derived_rec is not None:          # api 1.6: built from a design derived by design.* overrides
                job['derived_design'] = self.derived_rec
            # a rebuild invalidates everything derived from the previous build (generation): stage directories,
            # receipts, cached parasitics and every evaluate_<metrics>.json, not only the metric set asked now
            for sub in ('lvs', 'drc', 'rcx', 'rc', 'suggest', 'annotate', 'postsim', 'annotate-legacy', 'postsim-legacy', 'oa',
                        'work', 'source'):
                if (d / sub).exists():
                    shutil.rmtree(str(d / sub), ignore_errors=True)
            if d.exists():
                for pat in DERIVED_FILES:
                    for f in d.glob(pat):
                        f.unlink()
            d.mkdir(parents=True, exist_ok=True)
            _wjson(d / 'request.json', job['request'])
            if self.options is not None:      # the settings as given: `api ... --job` reopens the job with them
                _wjson(d / 'options.json', dict(self.options.doc, _base=str(self.options.base)))
            _wjson(d / 'params.json', ctx.params.snapshot())
            _wjson(d / 'plan.json', self.plan(overrides))
            from . import skill
            (d / 'plan.il').write_text(skill.script(lib, str(d / 'oa' / lib), top, replace=True))
            rep = dict(ctx.report)
            from .names import m_split_receipt
            sp_ = getattr(ctx, 'split', None)
            rep['instance_map'] = m_split_receipt(top if sp_ is None else sp_.active, ctx.phys)      # audit I-11
            if self.interface:
                rep['interface_in'] = self.interface
                rep['designs_from_interface'] = self._iface_in['record']
            stage = {'status': 'running', 'started': _now()}
            job['stages']['build'] = stage
            _wjson(d / 'job.json', job)
            try:
                from . import flow
                if getattr(ctx, 'split', None) is not None:      # api 1.7: hierarchy split (layout.hier)
                    rec = flow.export_split(ctx, ctx.split, lib, d, tools=self._tools(d), lvs=False, drc=False,
                                            replace=True, log=self.log, previous=self.interface)
                else:
                    rec = flow.export_and_lvs(ctx, top, lib, d, tools=self._tools(d), lvs=False, drc=False, replace=True,
                                              log=self.log)
            except (RuntimeError, OSError, subprocess.SubprocessError) as e:
                return self._fail(job, 'build', ApiError('tool_error', 'export failed: %s' % e))
            rep['export'] = rec
            rep['skill'] = str(d / 'plan.il')
            self._opt_rec(rep)
            _wjson(d / 'layout-receipt.json', rep)
            if not rec.get('skill_ok') or not rec.get('gds'):
                # a replay that reported SKILL errors is a result (build_failed, cached); one that died without any
                # (Virtuoso crash, X display / license loss, no GDS from strmout) is a tool failure: retried
                cat = 'build_failed' if rec.get('skill_errors') else 'tool_error'
                why = rec.get('skill_errors') or _skill_abort(rec.get('skill_log')) or rec.get('verdict')
                return self._fail(job, 'build', ApiError(cat, 'SKILL replay failed: %s' % (why,), {'skill_log': rec.get('skill_log')}))
            job['files'] = {'gds': rec['gds'], 'oa_lib': str(d / 'oa' / lib), 'skill': str(d / 'plan.il'),
                            'receipt': str(d / 'layout-receipt.json'), 'params': str(d / 'params.json'), 'plan': str(d / 'plan.json')}
            if rec.get('hierarchy') == 'split':
                job['hierarchy'] = 'split'
                job['files']['interface'] = rec['interface']
                job['cells'] = rec['cells']
                job['pin_check'] = {k: rec['pin_check'].get(k) for k in ('status', 'checked', 'errors')}
            stage.update(status='ok', elapsed_s=round(time.time() - t0, 1), finished=_now())
            job['status'] = 'built'
            _wjson(d / 'job.json', job)
            return _clean(job)

    def _fail(self, job, stage, err):
        st = job['stages'].setdefault(stage, {})
        st.update(status='fail', error=err.as_dict(), finished=_now())
        job['status'] = 'fail'
        job['error'] = dict(err.as_dict(), stage=stage)
        _wjson(Path(job['dir']) / 'job.json', job)
        return _clean(job)

    def _save(self, job):
        _wjson(Path(job['dir']) / 'job.json', job)
        return _clean(job)

    # ------------------------------------------------------------------------------------------------ verify
    def verify(self, job, checks_=None, cache=True, lvs_scope='all'):
        """LVS (official lvs_cdl source), DRC (module switches) and rcheck (xRC -xcell DSPF + rcannot summary +
        r_limits) on the job's GDS. rcheck needs LVS PASS (run first when needed). Each check keeps its own receipt
        (verify-lvs.json / verify-drc.json); the returned status covers the requested checks and their dependencies
        only (rcheck -> lvs). Stages with a tool error are never reused (retry on the next call). Returns the job."""
        sub = self._route_job(job)
        if sub is not None:
            return sub.verify(job, checks_, cache, lvs_scope)
        if lvs_scope not in LVS_SCOPES:
            return self._refuse(job, ApiError('invalid_request', 'lvs_scope %r (use %s)' % (lvs_scope, list(LVS_SCOPES))),
                                'verify')
        try:
            job = self.load_job(job)
        except ApiError as e:
            return {'schema': SCHEMAS['job'], 'api': API_VERSION, 'key': None, 'dir': None, 'stages': {}, 'status': 'error',
                    'error': e.as_dict()}
        if checks_ is None:          # options verify section, else every check
            checks_ = (self.options.checks if self.options is not None and self.options.checks else None) or CHECKS
        bad = [c for c in checks_ if c not in CHECKS]
        if bad:
            return self._refuse(job, ApiError('invalid_request', 'unknown check(s) %s (use %s)' % (bad, list(CHECKS)),
                                              {'unknown': bad}), 'verify')
        want = [c for c in CHECKS if c in checks_]
        scope = [c for c in CHECKS if c in want or any(c in CHECK_DEPS[w] for w in want)]
        d = Path(job['dir'])
        with _flock(d / '.lock'):
            job = self.load_job(job)
            if (job['stages'].get('build') or {}).get('status') != 'ok':
                return self._refuse(job, ApiError('invalid_request', 'job is not built'), 'verify')
            st = job['stages']
            need = [c for c in scope if not cache or _retryable(st.get(c))]
            # api 1.24: a cached two-level LVS (lvs_scope top) does not stand in for a full one
            if 'lvs' in scope and 'lvs' not in need and lvs_scope == 'all' and (st.get('lvs') or {}).get('lvs_scope') == 'top':
                need.insert(0, 'lvs')
            if 'rcheck' in need and 'lvs' not in need and not (d / 'verify-lvs.json').exists():
                need.insert(0, 'lvs')               # xRC reuses the LVS run of this build: its receipt must exist
            if not need:
                return _clean(dict(self._verify_status(job, scope), cached=True))
            try:
                ctx, top = self._job_ctx(job)
            except ApiError as e:
                return self._refuse(job, e, 'verify')
            tools = self._tools(d)
            gds = job['files']['gds']
            lvs_rec = None
            if 'lvs' in need or 'drc' in need:
                from . import flow
                t0 = time.time()
                try:
                    if getattr(ctx, 'split', None) is not None:
                        rec = flow.export_split(ctx, ctx.split, job['lib'], d, tools=tools, lvs='lvs' in need,
                                                drc='drc' in need, log=self.log, gds=gds, lvs_scope=lvs_scope,
                                                previous=self.interface)
                        if 'lvs' in need:
                            rec['lvs'] = _split_lvs(rec)
                    else:
                        rec = flow.export_and_lvs(ctx, top, job['lib'], d, tools=tools, lvs='lvs' in need, drc='drc' in need,
                                                  log=self.log, gds=gds)
                except (RuntimeError, OSError, subprocess.SubprocessError) as e:
                    err = ApiError('tool_error', '%s: %s' % ('/'.join(c for c in ('lvs', 'drc') if c in need), e)).as_dict()
                    for c in ('lvs', 'drc'):
                        if c in need:
                            st[c] = {'status': 'error', 'error': err, 'finished': _now()}
                    rec = None
                if rec is not None and 'lvs' in need:
                    _wjson(d / 'verify-lvs.json', rec)
                    lvs_rec = rec
                    lv = rec.get('lvs') or {}
                    r = {'status': 'ok' if lv.get('verdict') == 'PASS' else 'fail', 'verdict': lv.get('verdict'),
                         'report': lv.get('report'), 'errors': lv.get('errors'),
                         'incorrect_cells': [c for c in lv.get('cells') or [] if c.get('status') != 'CORRECT'],
                         'source': rec.get('source'), 'receipt': str(d / 'verify-lvs.json'),
                         'lvs_scope': rec.get('lvs_scope', 'all'), 'lvs_cells': 'skipped' if rec.get('lvs_cells') == 'skipped' else None,
                         'elapsed_s': round(time.time() - t0, 1), 'finished': _now()}
                    if r['status'] != 'ok':
                        cat = 'lvs_incorrect' if lv.get('verdict') == 'FAIL' and Path(lv.get('report') or '/').exists() else 'tool_error'
                        r['error'] = ApiError(cat, 'LVS %s (%s)' % (lv.get('verdict'), lv.get('report')),
                                              {'errors': lv.get('errors'), 'cells': r['incorrect_cells'][:10]}).as_dict()
                        if cat == 'tool_error':
                            r['status'] = 'error'
                    st['lvs'] = r
                    job['files']['lvs_report'] = lv.get('report')
                if rec is not None and 'drc' in need:
                    _wjson(d / 'verify-drc.json', rec)
                    dr = rec.get('drc') or {}
                    st['drc'] = {'status': 'ok' if dr.get('total') == 0 else ('fail' if dr.get('total') else 'error'),
                                 'total': dr.get('total'), 'rules': dr.get('rules'), 'report': dr.get('report'),
                                 **drc_split(dr.get('rules'), ctx.rules),
                                 'receipt': str(d / 'verify-drc.json'),
                                 'switches_off': ctx.rules['drc']['module_switches_off'], 'finished': _now()}
                    if dr.get('total') is None:
                        st['drc']['error'] = ApiError('tool_error', 'no DRC report (%s)' % dr.get('report')).as_dict()
                    job['files']['drc_report'] = dr.get('report')
                self._save(job)
            if 'rcheck' in need:
                lv = st.get('lvs') or {}
                if getattr(ctx, 'split', None) is not None:
                    st['rcheck'] = {'status': 'skipped', 'reason': 'hierarchy split: Active_TOP extraction is done by '
                                    'rc-annot (contract 3); use the job files interface / gds', 'finished': _now()}
                elif lv.get('status') != 'ok':
                    st['rcheck'] = {'status': 'skipped', 'reason': 'LVS not PASS', 'finished': _now()}
                else:
                    self._rcheck(job, ctx, top, tools, lvs_rec)
            for c in need:
                if isinstance(st.get(c), dict):
                    st[c]['generation'] = job.get('generation')
            job['cached'] = False
            self._cleanup(job)
            return self._save(self._verify_status(job, scope))

    def _verify_status(self, job, scope):
        """Job status from the stages of this request (+ dependencies): verified, or the first classified error."""
        st = job['stages']
        errs = [(c, st[c]['error']) for c in scope if isinstance(st.get(c), dict) and st[c].get('error')]
        job['checked'] = list(scope)
        if errs:
            job['status'] = _status_of(errs[0][1])
            job['error'] = dict(errs[0][1], stage=errs[0][0])
        else:
            job['status'] = 'verified'
            job.pop('error', None)
        return job

    def _refuse(self, job, err, stage):
        """API misuse / identity mismatch: an error response; the job on disk is not changed."""
        return _clean(dict(job, status=_status_of(err), error=dict(err.as_dict(), stage=stage), cached=False))

    def _rcheck(self, job, ctx, top, tools, lvs_rec):
        from . import rcheck
        d = Path(job['dir'])
        t0 = time.time()
        if lvs_rec is None:
            lvs_rec = _rjson(d / 'verify-lvs.json') or {}
        lvs_rec = dict(lvs_rec, gds=job['files']['gds'])
        try:
            r = rcheck.extract(ctx, top, job['lib'], d, tools, log=self.log, rec=lvs_rec)
            rc_ = r.get('rcheck') or {}
            if rc_.get('status') != 'extracted':
                raise ApiError('tool_error', 'xRC: %s' % rc_.get('status'), {'steps': rc_.get('steps')})
            s = rcheck.summarize(rc_['dspf'], d / 'rc', tools)
            rows, viol, nmap = cli._evaluate_named(ctx, top, s, rc_['dspf'], d, rcheck._rc_profile(tools)[0])
        except ApiError as e:
            job['stages']['rcheck'] = {'status': 'error', 'error': e.as_dict(), 'finished': _now()}
            return
        except (RuntimeError, OSError, subprocess.SubprocessError, KeyError) as e:
            job['stages']['rcheck'] = {'status': 'error', 'error': ApiError('tool_error', str(e)).as_dict(), 'finished': _now()}
            return
        _wjson(d / 'rcheck.json', {'rows': rows, 'violations': viol, 'lvs_rcx': rc_.get('lvs_rcx'), 'name_map': nmap,
                                   'limits': ctx.rules['r_limits'],
                                   'bank_branches': rcheck.bank_branch_rows(rc_['dspf'], d / 'rc')})   # api 1.20
        worst = sorted(rows, key=lambda x: -(x.get('R_access_ohm') or x.get('R_dc_max_ohm') or 0) / max(x['allowed_ohm'], 1e-9))
        job['stages']['rcheck'] = {'status': 'ok' if not viol else 'fail', 'violations': len(viol), 'lvs_rcx': rc_.get('lvs_rcx'),
                                   'worst': worst[:6], 'named_devices': len(nmap), 'elapsed_s': round(time.time() - t0, 1),
                                   'finished': _now()}
        # rcheck violations are a quality result, not an error: status 'fail' without error (evaluate reports them)
        if rc_.get('calview'):
            job['files']['calview'] = rc_['calview']
        else:
            job['files'].pop('calview', None)
        job['files'].update(dspf=rc_['dspf'], rc_summary=str(d / 'rc' / 'rc_summary.json'),
                            rc_summary_named=str(d / 'rc' / 'rc_summary.named.json'), rcheck=str(d / 'rcheck.json'))

    def _cleanup(self, job, keep='min'):
        """Disk hygiene: Calibre svdb databases and tool scratch are regenerable, not evidence."""
        if keep == 'all':
            return
        d = Path(job['dir'])
        for sub in ('lvs/svdb', 'rcx/svdb', 'work/tmp'):
            shutil.rmtree(str(d / sub), ignore_errors=True)

    # ------------------------------------------------------------------------------------------------ parasitics
    def _need_rc(self, job):
        job = self.load_job(job)
        if job.get('hierarchy') == 'split':
            raise ApiError('invalid_request', 'hierarchy split job: extraction / annotation / post-layout simulation of '
                           'Active_TOP is rc-annot\'s (contract 3); this job delivers gds, interface and the hcells')
        if (job['stages'].get('rcheck') or {}).get('status') not in ('ok', 'fail') or not Path(job['files'].get('rc_summary_named', '/')).exists():
            raise ApiError('invalid_request', 'job has no extraction: verify(job, ["lvs", "rcheck"]) first')
        return job

    @_job_locked
    def parasitics(self, job, nets=None):
        """Per net: C (total, to ground, coupling), R_access per terminal, R_dc (high-current terminal pair, rules
        dc_terminal_regex), terminal -> block attribution with the R parameters of that block, C by block for the
        tank nets (rcannot hotspot regions) and the rcheck rows of the net."""
        sub = self._route_job(job)
        if sub is not None:
            return sub.parasitics(job, nets)
        try:
            job = self._need_rc(job)
            ctx, top = self._job_ctx(job)
        except ApiError as e:
            return {'schema': SCHEMAS['parasitics'], 'status': 'error', 'error': e.as_dict()}
        d = Path(job['dir'])
        cached = _rjson(d / 'parasitics.json')
        if cached and nets is None and cached.get('key') == job['key'] and cached.get('generation') == job.get('generation'):
            return dict(cached, cached=True)
        from . import rcheck, suggest
        s = json.loads(Path(job['files']['rc_summary_named']).read_text())
        rc = _rjson(job['files']['rcheck'], {})
        rows = rc.get('rows') or []
        lim = ctx.rules['r_limits']
        pl = suggest.placements(top, suggest.top_device_modules(ctx.phys))
        nmap = (s.get('meta') or {}).get('name_map') or {}
        sel = [n for n in s['nets'] if (nets is None and '/' not in n['sch_net']) or (nets is not None and n['sch_net'].upper() in {x.upper() for x in nets})]
        out_nets = []
        for n in sel:
            name = n['sch_net']
            role = 'tank' if name in lim['tank_nets'] else ('dc' if name in lim['dc_nets'] else 'other')
            racc = {k: v for k, v in (n.get('R_access') or {}).items() if v is not None}
            blocks = {}
            for t in racc:
                m = suggest._mod_of_term(t, pl) or 'top'
                blocks.setdefault(m, []).append(t)
            r_dc, pair = rcheck._dc_max(n, lim.get('dc_terminal_regex'), ctx.phys) if role == 'dc' else (n.get('R_dc_max'), n.get('R_dc_pair') or [])
            attrib = []
            for m, terms in sorted(blocks.items()):
                worst = max(terms, key=lambda t: racc[t])
                kind = suggest._kind(worst, name)
                attrib.append({'block': m, 'terminals': len(terms), 'R_access_max_ohm': round(racc[worst], 4), 'worst_terminal': worst,
                               'params': [{'param': p['param'], 'direction': p['direction'], 'value': p['value'], 'why': p['why']}
                                          for p in suggest.proposals(m, kind, name, ctx.params, dc=role == 'dc')]})
            out_nets.append({
                'net': name, 'role': role, 'C_total_fF': round(n['C_total'] * 1e15, 3), 'C_gnd_fF': round(n['C_gnd'] * 1e15, 3),
                'C_cc_fF': {k: round(v * 1e15, 3) for k, v in sorted((n.get('C_cc') or {}).items(), key=lambda kv: -kv[1]) if v * 1e15 >= 0.05},
                'R_access_ohm': {k: round(v, 4) for k, v in sorted(racc.items(), key=lambda kv: -kv[1])},
                'R_access_max_ohm': round(max(racc.values()), 4) if racc else None,
                'R_dc_ohm': round(r_dc, 4) if r_dc is not None else None, 'R_dc_pair': pair,
                'R_dc_groups': n.get('R_dc_groups') if role == 'dc' else None,
                'R_dc_pairmax_ohm': (lambda v: round(v, 4) if v is not None else None)(
                    rcheck._dc_pair_max(n, lim.get('dc_terminal_regex'), ctx.phys)[0]) if role == 'dc' else None,
                'R_dc_max_rcannot_ohm': n.get('R_dc_max'), 'R_gate_vs_rest_ohm': n.get('R_gate_vs_rest'),
                'gate_terminals': n.get('gate_terminals'), 'by_block': attrib,
                'rcheck': [r for r in rows if r['net'] == name]})
        caps = {}
        rc_root = Path(self._rc_root())
        tank = [x['net'] for x in out_nets if x['role'] == 'tank']
        if tank:
            try:
                caps = suggest.cap_by_module(ctx, top, job['files']['dspf'], rc_root, d / 'suggest', nets=tuple(tank))
            except Exception as e:   # noqa: BLE001 - C attribution is optional
                caps = {'error': str(e)}
        res = {'schema': SCHEMAS['parasitics'], 'api': API_VERSION, 'status': 'ok', 'key': job['key'], 'job_dir': str(d),
               'generation': job.get('generation'),
               'params_hash': job['params']['hash'], 'extraction': {'dspf': job['files']['dspf'], 'profile': 'rcannot ' +
                                                                  str(self._rc_profile_name()), 'xcell': True,
                                                                  'ground': (s.get('meta') or {}).get('ground')},
               'limits': {k: lim[k] for k in ('tank_r_access_max', 'mos_r_access_max', 'dc_r_max', 'q_min', 'f0_hz')},
               'nets': out_nets, 'C_by_block': caps, 'name_map_size': len(nmap),
               'violations': rc.get('violations') or [], 'cached': False}
        if nets is None:
            _wjson(d / 'parasitics.json', res)
            job['files']['parasitics'] = str(d / 'parasitics.json')
            job['stages']['parasitics'] = {'status': 'ok', 'finished': _now()}
            self._save(job)
        return _clean(res)

    def _prof(self):
        from .tools import load_profile
        return load_profile(self.profile)

    def _rc_root(self):
        return (self._prof().get('rcannot') or {}).get('root')

    def _rc_version(self):
        """{revision (layout profile rcannot.revision), commit (git HEAD of the rc-annot root), match}."""
        rc = self._prof().get('rcannot') or {}
        root = rc.get('root')
        head = _git_head(root)
        want = rc.get('revision')
        return {'revision': want, 'commit': head, 'match': bool(want and head and head.startswith(want)) if want else None}

    def _rc_profile_name(self):
        return (self._prof().get('rcannot') or {}).get('profile')

    # ------------------------------------------------------------------------------------------------ suggest
    @_job_locked
    def suggest(self, job):
        """Hotspot -> parameter proposals (direction, value, range, removable-R bound, side effect) + C by block."""
        sub = self._route_job(job)
        if sub is not None:
            return sub.suggest(job)
        try:
            job = self._need_rc(job)
            ctx, top = self._job_ctx(job)
        except ApiError as e:
            return {'schema': SCHEMAS['suggest'], 'status': 'error', 'error': e.as_dict()}
        d = Path(job['dir'])
        from . import rcheck
        rc = _rjson(job['files']['rcheck'], {})
        s = json.loads(Path(job['files']['rc_summary_named']).read_text())
        ctx.report['rcheck_name_map'] = (s.get('meta') or {}).get('name_map') or rc.get('name_map') or {}
        try:
            r = cli._suggest(ctx, top, rc.get('rows') or [], rc.get('violations') or [], job['files']['dspf'], d,
                             prof=self._prof())
        except Exception as e:   # noqa: BLE001
            return {'schema': SCHEMAS['suggest'], 'status': 'error', 'error': ApiError('tool_error', 'suggest: %s' % e).as_dict()}
        full = _rjson(r['file'], {})
        job['files']['suggest'] = r['file']
        job['stages']['suggest'] = {'status': 'ok', 'n': r['n'], 'finished': _now()}
        self._save(job)
        return _clean({'schema': SCHEMAS['suggest'], 'api': API_VERSION, 'status': 'ok', 'key': job['key'], 'job_dir': str(d),
                       'params_hash': job['params']['hash'], 'items': full.get('items') or [], 'C_by_block': full.get('caps') or {},
                       'text': r['text'], 'file': r['file']})

    # ------------------------------------------------------------------------------------------------ annotate
    def _backend(self, backend):
        b = backend or self.annotate_backend
        if b not in ANNOTATE_BACKENDS:
            raise ApiError('invalid_request', 'unknown annotate_backend %r (use %s)' % (backend, list(ANNOTATE_BACKENDS)))
        return b

    @staticmethod
    def _adir(d, backend):
        return Path(d) / ('annotate' if backend == 'rcannot' else 'annotate-%s' % backend)

    @staticmethod
    def _pdir(d, backend):
        return Path(d) / ('postsim' if backend == 'rcannot' else 'postsim-%s' % backend)

    @_job_locked
    def annotate(self, job, nets=None, mode='diff', tank_r_rule='gate', backend=None):
        """Post-layout netlist of the job: circuit.scs of the design with the lumped parasitics of the extraction.
        backend 'rcannot' (default, v2, layout/annotate.py): tank nets star R (one per terminal) + shunt C, DC nets
        path R (port -> high-current terminals, or current source -> gm side) + C, every other net (array
        internals included) C only; names mapped to circuit.scs; ``rcannot annotate-netlist``. Files: annotate/.
        backend 'legacy' (1.0/1.1): tank one gate R + C, DC one R group-vs-rest, netlist writer of this module
        (``mode`` / ``tank_r_rule`` apply to it only). Files: annotate-legacy/."""
        sub = self._route_job(job)
        if sub is not None:
            return sub.annotate(job, nets, mode, tank_r_rule, backend)
        try:
            backend = self._backend(backend)
            job = self._need_rc(job)
            ctx, top = self._job_ctx(job)
        except ApiError as e:
            return {'schema': SCHEMAS['annotate'], 'status': 'error', 'error': e.as_dict()}
        if backend == 'legacy':
            return self._annotate_legacy(job, ctx, nets, mode, tank_r_rule)
        d = Path(job['dir'])
        out = self._adir(d, backend)
        from . import annotate as an
        rc = str(Path(self._rc_root()) / 'bin' / 'rcannot')
        try:
            r = an.run(rc, job['files']['dspf'], job['files'].get('calview'), self.generated, ctx.rules, out, nets=nets)
        except an.AnnotateError as e:
            return {'schema': SCHEMAS['annotate'], 'status': 'error', 'backend': backend,
                    'error': ApiError('tool_error', 'annotate v2: %s' % e).as_dict()}
        except (OSError, subprocess.SubprocessError, ValueError, KeyError) as e:
            return {'schema': SCHEMAS['annotate'], 'status': 'error', 'backend': backend,
                    'error': ApiError('tool_error', 'annotate v2: %s: %s' % (type(e).__name__, e)).as_dict()}
        res = {'schema': SCHEMAS['annotate'], 'api': API_VERSION, 'status': 'ok', 'key': job['key'], 'job_dir': str(d),
               'generation': job.get('generation'), 'backend': backend, 'nets': r['nets'], 'missing_nets': r['missing_nets'],
               'mode': 'diff', 'tank_r_rule': 'star', 'rules': r['rules'],
               'dc_groups': {k: v['why'] for k, v in r['rules']['dc'].items()},
               'items': r['items'], 'applied': r['applied'], 'cloned_subckts': r['cloned_subckts'],
               'verify': r.get('verify'), 'rcannot': self._rc_version(),
               'warnings': r['warnings'], 'subckt': r['subckt'],
               'files': dict(r['files'], annot=str(out / 'annot.json')), 'rcannot_calls': r['argv']}
        _wjson(out / 'annot.json', res)
        job['files']['annotate'] = str(out / 'annot.json')
        job['stages']['annotate'] = {'status': 'ok', 'backend': backend, 'items': len(r['items']), 'applied': len(r['applied']),
                                     'verify_ok': (r.get('verify') or {}).get('ok'),
                                     'verify_missing': (r.get('verify') or {}).get('missing'),
                                     'warnings': len(r['warnings']), 'finished': _now()}
        self._save(job)
        return _clean(res)

    def _annotate_legacy(self, job, ctx, nets, mode, tank_r_rule):
        d = Path(job['dir'])
        out = self._adir(d, 'legacy')
        out.mkdir(parents=True, exist_ok=True)
        named = json.loads(Path(job['files']['rc_summary_named']).read_text())
        nmap = (named.get('meta') or {}).get('name_map') or {}
        lim = ctx.rules['r_limits']
        present = {n['sch_net'].upper(): n for n in named['nets']}
        if nets is None:
            nets = [x for x in list(lim['tank_nets']) + list(lim['dc_nets']) if x.upper() in present]
        missing = [x for x in nets if x.upper() not in present]
        nets = [present[x.upper()]['sch_net'] for x in nets if x.upper() in present]
        rterms, notes = {}, {}
        for x in nets:
            if x in lim['dc_nets']:
                grp, why = dc_group(present[x.upper()], lim.get('dc_terminal_regex'))
                if grp:
                    rterms[x] = [_rename_back(t, nmap) for t in grp]
                    notes[x] = why
        argv = [str(Path(self._rc_root()) / 'bin' / 'rcannot'), 'values', job['files']['rc_summary'], '--nets', ','.join(nets),
                '--mode', mode, '--r-rule', tank_r_rule, '--pex', job['files']['dspf'], '--out', str(out / 'values.tsv')]
        for k, v in rterms.items():
            argv += ['--r-term', '%s=%s' % (k, ','.join(v))]
        p = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=1800)
        (out / 'rcannot_values.log').write_text(p.stdout.decode(errors='replace'))
        if p.returncode != 0 or not (out / 'values.tsv').exists():
            return {'schema': SCHEMAS['annotate'], 'status': 'error', 'backend': 'legacy',
                    'error': ApiError('tool_error', 'rcannot values failed: %s' % p.stdout.decode(errors='replace')[-800:],
                                      {'argv': argv}).as_dict()}
        items = read_values_tsv(out / 'values.tsv')
        for it in items:
            if it['kind'] == 'R':
                it['terminals_named'] = [suggest_rename(t, nmap) for t in it['terminals']]
        circ = (self.generated / 'circuit.scs').read_text()
        gname = ctx.phys['meta'].get('graph_name') or self.graph.get('name')
        try:
            new_text, applied, warn = annotate_netlist(circ, gname, items, ground=(named.get('meta') or {}).get('ground', 'VSS'))
        except ValueError as e:
            return {'schema': SCHEMAS['annotate'], 'status': 'error', 'backend': 'legacy',
                    'error': ApiError('tool_error', str(e)).as_dict()}
        (out / 'circuit_pex.scs').write_text(new_text)
        res = {'schema': SCHEMAS['annotate'], 'api': API_VERSION, 'status': 'ok', 'key': job['key'], 'job_dir': str(d),
               'generation': job.get('generation'), 'backend': 'legacy',
               'nets': nets, 'missing_nets': missing, 'mode': mode, 'tank_r_rule': tank_r_rule, 'dc_groups': notes,
               'rules': {'tank': {'nets': [x for x in nets if x in lim['tank_nets']], 'r_rule': tank_r_rule, 'mode': mode},
                         'dc': {k: {'a': v, 'b': ['rest'], 'why': notes[k]} for k, v in rterms.items()}},
               'items': items, 'applied': applied, 'warnings': warn, 'subckt': gname,
               'files': {'values': str(out / 'values.tsv'), 'netlist': str(out / 'circuit_pex.scs'), 'annot': str(out / 'annot.json')},
               'rcannot_argv': argv}
        _wjson(out / 'annot.json', res)
        job['files']['annotate_legacy'] = str(out / 'annot.json')
        job['stages']['annotate_legacy'] = {'status': 'ok', 'backend': 'legacy', 'items': len(items), 'applied': len(applied),
                                            'warnings': len(warn), 'finished': _now()}
        self._save(job)
        return _clean(res)

    # ------------------------------------------------------------------------------------------------ post-sim
    def presim(self, timeout_s=900):
        """Schematic (pre-layout) HB/PN of the generated design, once per design (cached under workdir/presim)."""
        d = self.workdir / 'presim' / self.graph_hash[:16]
        with _flock(self.workdir / 'presim' / '.lock'):
            r = _rjson(d / 'sim' / 'result.json')
            if r and r.get('failure_class') != 'tool_error':
                return _sim_metrics(r, cached=True)
            if d.exists():
                shutil.rmtree(str(d))
            gen = copy_generated(self.generated, d / 'gen')
            return _sim_metrics(run_simulate(gen, d / 'sim', timeout_s, d / 'simulate.log'), cached=False)

    @_job_locked
    def postsim(self, job, timeout_s=900, cache=True, backend=None):
        """Annotated netlist (annotate(), backend 'rcannot' -> postsim/, 'legacy' -> postsim-legacy/) in a copy of the
        generated design -> launch simulate under sim:slots. A cached result is reused only while its netlist is the
        current annotation of that backend."""
        sub = self._route_job(job)
        if sub is not None:
            return sub.postsim(job, timeout_s, cache, backend)
        try:
            backend = self._backend(backend)
            job = self.load_job(job)
        except ApiError as e:
            return {'schema': SCHEMAS['sim'], 'status': 'error', 'error': e.as_dict()}
        d = Path(job['dir'])
        pd = self._pdir(d, backend)
        a = _rjson(self._adir(d, backend) / 'annot.json')
        if not a or a.get('generation', job.get('generation')) != job.get('generation'):
            a = self.annotate(job, backend=backend)
            if a.get('status') != 'ok':
                return {'schema': SCHEMAS['sim'], 'status': 'error', 'error': a.get('error')}
        net = Path(a['files']['netlist'])
        r = _rjson(pd / 'sim' / 'result.json')
        same = (pd / 'gen' / 'circuit.scs').exists() and net.exists() and \
            (pd / 'gen' / 'circuit.scs').read_bytes() == net.read_bytes()
        if cache and r and r.get('failure_class') != 'tool_error' and same:
            return _sim_metrics(r, cached=True)
        if pd.exists():
            shutil.rmtree(str(pd))
        gen = copy_generated(self.generated, pd / 'gen', circuit=net)
        res = _sim_metrics(run_simulate(gen, pd / 'sim', timeout_s, pd / 'simulate.log'), cached=False)
        job = self.load_job(job)
        sk = 'postsim' if backend == 'rcannot' else 'postsim_%s' % backend
        job['stages'][sk] = {k: res.get(k) for k in ('status', 'failure_class', 'error', 'path')}
        job['stages'][sk].update(backend=backend, finished=_now())
        self._save(job)
        return res

    # ------------------------------------------------------------------------------------------------ evaluate
    def evaluate(self, overrides=None, metrics=None, cache=True, timeout_s=900, annotate_backend=None, progress=None):
        """Optimizer entry point: plan -> build -> verify -> parasitics (-> annotate + post-sim vs pre-sim). Cached by
        the job key (design, template, parameter hash, code revision, tools) and the build generation; one
        evaluate_<metrics>.json per job and metric set. Status: ok = the requested steps ran (quality results, e.g. DRC
        count, rcheck / route-R violations, in objectives); fail = infeasible / build_failed / lvs_incorrect (cached);
        error = tool_error / invalid_request (never cached: the next call retries). ``annotate_backend`` (postsim):
        'rcannot' (default of the session) or 'legacy'; a legacy post-sim result is evaluate_<metrics>_legacy.json.
        ``progress`` (api 1.4): callable(event dict) called at every stage start / end; the same events are kept in
        ``<job>/progress.json`` (:class:`Progress`)."""
        try:
            sub, overrides = self._route(overrides)
        except ApiError as e:
            return self._route_fail('evaluate', e)
        if sub is not None:
            return sub._with_derived(sub.evaluate(overrides, metrics, cache, timeout_s, annotate_backend, progress))
        t0 = time.time()
        if metrics is None:          # options verify section, else lvs + rcheck
            metrics = (self.options.metrics if self.options is not None and self.options.metrics else None) or ('lvs', 'rcheck')
        req = [str(m).rstrip('?') for m in metrics]
        bad = [m for m in req if m not in METRICS]
        good = [m for m in METRICS if m in req]
        res = {'schema': SCHEMAS['evaluate'], 'api': API_VERSION, 'overrides': _clean(overrides or {}), 'metrics': good,
               'design': self._design_rec(), 'stages': {}, 'objectives': {}, 'cached': False}
        self._opt_rec(res)
        backend = annotate_backend or self.annotate_backend
        if 'postsim' in good and backend in ANNOTATE_BACKENDS:
            res['annotate_backend'] = backend
        if backend not in ANNOTATE_BACKENDS:
            res.update(status='error', error=ApiError('invalid_request', 'unknown annotate_backend %r (use %s)' % (
                backend, list(ANNOTATE_BACKENDS)), {'annotate_backend': backend}).as_dict(), elapsed_s=round(time.time() - t0, 3))
            return _clean(res)
        if bad or not good:
            res.update(status='error', error=ApiError('invalid_request', 'unknown metric(s) %s (use %s)' % (bad, list(METRICS))
                                                      if bad else 'no metric requested (use %s)' % list(METRICS),
                                                      {'unknown': bad, 'requested': [str(m) for m in metrics]}).as_dict(),
                       elapsed_s=round(time.time() - t0, 3))
            return _clean(res)
        pl = self.plan(overrides)
        res['stages']['plan'] = {k: pl.get(k) for k in ('status', 'feasible', 'violations', 'route_r_violations', 'area_um2',
                                                        'width_um', 'height_um', 'legs', 'estimates', 'warnings', 'error')}
        if pl['status'] != 'ok':
            res.update(status=_status_of(pl['error']), error=pl['error'], elapsed_s=round(time.time() - t0, 1))
            return _clean(res)
        res.update(key=pl['key'], params_hash=pl['params_hash'], registry_hash=pl.get('registry_hash'), flux=pl.get('flux'),
                   job_dir=pl['job_dir'], snapped=pl.get('snapped') or {}, cache_source=None,
                   array_geometry=pl.get('array_geometry'))
        d = Path(pl['job_dir'])
        prog = Progress(d, progress, good)
        ev_file = d / ('evaluate_%s%s.json' % ('_'.join(sorted(good)), '_' + backend if 'postsim' in good and backend != 'rcannot' else ''))
        with _flock(d / '.lock'):
            prog.event('plan', 'ok')            # inside the lock: a waiting evaluate does not overwrite progress.json
            if cache:
                old = _rjson(ev_file)
                if _ev_reusable(old, _rjson(d / 'job.json'), pl['key']):
                    prog.finish('ok', cached=True)
                    return _cache_hit(old, res, ev_file, EV_REQUEST_FIELDS)
            out = self._evaluate(res, pl, overrides, good, cache, timeout_s, ev_file, t0, backend, prog)
            prog.finish(out.get('status'))
            return out

    def _evaluate(self, res, pl, overrides, metrics, cache, timeout_s, ev_file, t0, backend=None, prog=None):
        prog = prog or Progress(None)
        def done(status, error=None):
            res['status'] = status
            if error is not None:
                res['error'] = error
            res['elapsed_s'] = round(time.time() - t0, 1)
            return self._ev_done(res, ev_file)
        res['objectives'].update(area_um2=pl.get('area_um2'), leg_length_um=(pl.get('legs') or {}).get('length_um'),
                                 route_r_violations=len(pl.get('route_r_violations') or []))
        prog.event('build', 'running')
        job = self.build(overrides, cache=cache)
        prog.event('build', ((job.get('stages') or {}).get('build') or {}).get('status') or 'error', cached=job.get('cached'))
        res['generation'] = job.get('generation')
        res['stages']['build'] = {k: job.get(k) for k in ('status', 'cached', 'lib', 'error', 'generation')}
        res['stages']['build']['gds'] = (job.get('files') or {}).get('gds')
        res['files'] = {'gds': (job.get('files') or {}).get('gds')}
        if ((job.get('stages') or {}).get('build') or {}).get('status') != 'ok':
            err = job.get('error') or ApiError('tool_error', 'build did not finish').as_dict()
            return done(_status_of(err), err)
        want = [c for c in CHECKS if c in metrics or (c == 'lvs' and ('rcheck' in metrics or 'postsim' in metrics))
                or (c == 'rcheck' and 'postsim' in metrics)]
        prog.event('verify', 'running', checks=want)
        job = self.verify(job, want, cache=cache)
        for c in want:
            prog.event(c, ((job.get('stages') or {}).get(c) or {}).get('status') or 'error')
        prog.event('verify', 'ok' if job.get('status') == 'verified' else (job.get('status') or 'error'))
        if (job.get('error') or {}).get('stage') == 'verify':
            return done(_status_of(job['error']), job['error'])
        st = job.get('stages') or {}
        for c in want:
            res['stages'][c] = {k: v for k, v in (st.get(c) or {}).items() if k not in ('source',)}
        jf = job.get('files') or {}
        res['files'].update({k: jf[f] for k, f in (('lvs_report', 'lvs_report'), ('drc_report', 'drc_report'), ('dspf', 'dspf'),
                                                   ('summary', 'rc_summary_named')) if jf.get(f)})
        lv = st.get('lvs') or {}
        if 'lvs' in want:
            res['objectives']['lvs_pass'] = lv.get('status') == 'ok'
        dr = st.get('drc') or {}
        if 'drc' in want:
            res['objectives']['drc_total'] = dr.get('total')
            sp = drc_split(dr.get('rules'), None) if dr.get('total') is not None and 'structural' not in dr else dr
            res['objectives']['drc_structural'] = sp.get('structural')
            res['objectives']['drc_density'] = sp.get('density')
        if 'lvs' in want and lv.get('status') != 'ok':
            err = lv.get('error') or ApiError('tool_error', 'LVS stage did not run').as_dict()
            return done(_status_of(err), dict(err, stage='lvs'))
        later = None                    # a DRC tool error does not hide the other results, but the status is error
        if 'drc' in want and dr.get('status') not in ('ok', 'fail'):
            later = dict(dr.get('error') or ApiError('tool_error', 'DRC stage did not run').as_dict(), stage='drc')
        rc = st.get('rcheck') or {}
        if 'rcheck' in want:
            if rc.get('status') not in ('ok', 'fail'):
                err = rc.get('error') or ApiError('tool_error', 'rcheck %s' % rc.get('status')).as_dict()
                return done(_status_of(err), dict(err, stage='rcheck'))
            prog.event('parasitics', 'running')
            par = self.parasitics(job)
            prog.event('parasitics', par.get('status') or 'error')
            res['stages']['parasitics'] = {'status': par.get('status'), 'file': str(Path(job['dir']) / 'parasitics.json')}
            res['objectives'].update(rcheck_violations=rc.get('violations'), **_par_objectives(par))
            w = rc.get('worst') or []
            if w:
                res['objectives']['rcheck_worst_ratio'] = round(max((x.get('R_access_ohm') or x.get('R_dc_max_ohm') or 0) /
                                                                    max(x['allowed_ohm'], 1e-9) for x in w), 3)
            if _modules.supported(self.family, self.variant):
                prog.event('module_objectives', 'running')
                mo = self._module_objectives(job)
                res['module_objectives'] = mo['objectives']
                res['stages']['module_objectives'] = {k: v for k, v in mo.items() if k != 'objectives'}
                prog.event('module_objectives', mo['status'])
        if 'postsim' in metrics:
            prog.event('annotate', 'running')
            a = self.annotate(job, backend=backend)
            prog.event('annotate', a.get('status') or 'error')
            res['stages']['annotate'] = {k: a.get(k) for k in ('status', 'backend', 'nets', 'rules', 'warnings', 'error', 'dc_groups')}
            res['stages']['annotate']['items'] = [{k: it.get(k) for k in ('kind', 'net', 'other', 'value', 'terminals_named',
                                                                          'terminals_source')}
                                                  for it in a.get('items') or []]
            res['objectives']['annotate_warnings'] = len(a.get('warnings') or [])
            if a.get('status') != 'ok':
                err = a.get('error') or ApiError('tool_error', 'annotate failed').as_dict()
                return done(_status_of(err), dict(err, stage='annotate'))
            prog.event('presim', 'running')
            pre = self.presim(timeout_s)
            prog.event('presim', pre.get('status') or 'error')
            prog.event('postsim', 'running')
            post = self.postsim(job, timeout_s, cache=cache, backend=backend)
            prog.event('postsim', post.get('status') or 'error')
            res['stages']['presim'], res['stages']['postsim'] = pre, post
            res['objectives'].update(compare_sims(pre, post))
            if post.get('status') != 'measured':
                res['objectives']['postsim_failure'] = post.get('failure_class') or 'error'
                if post.get('failure_class') == 'tool_error' or post.get('status') == 'error':
                    later = later or dict(ApiError('tool_error', 'post-layout simulation: %s' % (post.get('error') or
                                                                                                 post.get('failure_class'))).as_dict(),
                                          stage='postsim')
        if later:
            return done('error', later)
        return done('ok')

    # ------------------------------------------------------------------------------------------------ modules (1.5)
    def _structure(self):
        proj = _rjson(self.generated / 'project.json', {}) or {}
        cap = proj.get('capacitor')
        return {'family': self.family, 'variant': self.variant, 'bank_style': proj.get('bank_style'),
                'capacitor': cap if isinstance(cap, (str, type(None))) else json.dumps(cap, sort_keys=True)}

    def _module_supported(self):
        if not _modules.supported(self.family, self.variant):
            raise ApiError('invalid_request', 'module API: %s/%s not supported (supported: %s)' % (
                self.family, self.variant, sorted('%s/%s' % tuple(x) for x in _modules.SUPPORTED)))

    def _module_hashes(self, ctx, top):
        """{module: geometry hash}: test cell (standalone modules) or the drawn top (decap, fixed_cap)."""
        out = {}
        top_h = None
        for name in _modules.NAMES:
            if name in _modules.STANDALONE:
                c = _modules.build_test_cell(ctx, top, name)['cell']
                out[name] = _modules.geom_hash(c)
            else:
                top_h = top_h or self._geom_hash(top)
                out[name] = top_h
        return out

    def _module_probe(self, rows_by_module, overrides):
        """effective per module row: some other in-range value changes that module's geometry (test cell; decap /
        fixed_cap: the top). One rebuild per (path, value) serves every module listing the path. Cached in
        workdir/modules/probe-<hash>.json."""
        f = self.workdir / 'modules' / ('probe-%s.json' % _sha({'api': API_VERSION, 'rev': self.rev, 'graph': self.graph_hash, 'tpl': _sha_ordered(
            self._template_obj()), 'ov': overrides or {}, 'opt': self._opt_sets, 'flux': self.flux_commit})[:16])
        old = _rjson(f)
        if old:
            return old
        ctx, top, _ = self._ctx(overrides)
        base = self._module_hashes(ctx, top)
        paths = {}
        for name, rows in rows_by_module.items():
            for r in rows:
                paths.setdefault(r['path'], []).append((name, r))
        res, n = {}, 0
        for path, users in sorted(paths.items()):
            r0 = users[0][1]
            q = params.resolve(path)
            if q is None and path.count('.') >= 2:          # instance scope (source_row.MBP.bus_width): its '*' row
                a, _, b = path.split('.', 2)
                q = params.resolve('%s.*.%s' % (a, b))
            v = r0.get('value')
            if v == 'auto':
                v = r0.get('resolved')
            if q is None or not r0.get('tunable', True):
                for name, _ in users:
                    res.setdefault(name, {})[path] = {'effective': None, 'probe': []}
                continue
            eff = {name: None for name, _ in users}
            tried = []
            cond = r0.get('requires') is not None and not r0.get('requires_met')
            ov0, b0 = dict(overrides or {}), base
            if cond:                # api 1.6.1: probe on a design that meets the row's requires (requires_example)
                ov0.update(r0.get('requires_example') or {})
                try:
                    b0 = self._module_hashes(*self._ctx_any(ov0)[:2])
                except (ApiError, _modules.ModuleError) as e:
                    for name, _ in users:
                        res.setdefault(name, {})[path] = {'effective': None, 'probe': [
                            {'under': r0.get('requires_example'), 'error': getattr(e, 'category', 'infeasible')}]}
                    continue
            # every row is probed, read by this build or not (an instance-scoped template value, e.g.
            # source_row.MBP.bus_width, can be listed as unused while it is what the drawing reads)
            for x in self._probe_values(params.REGISTRY[q], v):
                try:
                    c2, t2, _s = self._ctx_any(dict(ov0, **{path: x}))
                    h = self._module_hashes(c2, t2)
                except ApiError as e:
                    tried.append({'value': x, 'error': e.category})
                    continue
                except _modules.ModuleError as e:
                    tried.append({'value': x, 'error': 'infeasible', 'message': str(e)})
                    continue
                n += 1
                ch = {name: h[name] != b0[name] for name, _ in users}
                tried.append({'value': x, 'changed': sorted(k for k, c in ch.items() if c)})
                for name in eff:
                    eff[name] = bool(eff[name]) or ch[name]
                if all(eff.values()):
                    break
            for name, _ in users:
                e = ('conditional' if eff[name] else eff[name]) if cond else eff[name]
                res.setdefault(name, {})[path] = dict({'effective': e, 'probe': tried},
                                                      **({'probe_under': r0.get('requires_example')} if cond else {}))
        out = {'effective': res, 'builds': n}
        _wjson(f, out)
        return out

    def modules(self, tunable_only=False, overrides=None, probe=True):
        """Modules of the layout (api 1.5, docs/LAYOUT_API.md "Modules"): {schema vco.layout.modules.v1, structure,
        bank_style, capacitor, modules: [{name, standalone, cells, instances, test_cell, params: [{path, value,
        effective, range, unit}], metrics: [{key, desc, unit, kind, where, sense, target}]}]}. ``effective``: a
        rebuild with another in-range value changes the module's own geometry (``probe=False``: null)."""
        try:
            sub, overrides = self._route(overrides)
        except ApiError as e:
            return self._route_fail('modules', e)
        if sub is not None:
            return sub._with_derived(sub.modules(tunable_only, overrides, probe))
        t0 = time.time()
        st = self._structure()
        out = {'schema': SCHEMAS['modules'], 'api': API_VERSION, 'structure': '%s/%s' % (self.family, self.variant),
               'bank_style': st['bank_style'], 'capacitor': st['capacitor'], 'modules': []}
        try:
            self._module_supported()
            ctx, top, _ = self._ctx(overrides)
            tree = self.params(False, overrides)
            if tree.get('status') != 'ok':
                raise ApiError(tree['error']['category'], tree['error']['message'])
            rows = {name: _modules.param_rows(tree, name) for name in _modules.NAMES}
            pr = self._module_probe(rows, overrides) if probe else {'effective': {}, 'builds': 0}
            for name in _modules.NAMES:
                insts = _modules.instances(ctx, name)
                if not insts:
                    continue
                prs = []
                for r in rows[name]:
                    if tunable_only and not r.get('tunable', True):
                        continue
                    e = (pr['effective'].get(name) or {}).get(r['path']) or {}
                    prs.append({'path': r['path'], 'value': r['value'], 'value_snapped': r.get('value_snapped'),
                                'step': r.get('step'), 'effective': e.get('effective') if probe else None,
                                'range': r['range'], 'unit': r['unit']})
                    for k in _modules.COND_FIELDS:      # api 1.6.1: conditional parameter domain
                        if k in r and k != 'probe_under':
                            prs[-1][k] = r[k]
                    if probe and e.get('probe_under') is not None:
                        prs[-1]['probe_under'] = e['probe_under']
                std = name in _modules.STANDALONE
                item = {'name': name, 'standalone': std, 'cells': _modules.cells(ctx, name),
                        'instances': insts, 'test_cell': _modules.test_cell_name(ctx, name) if std else None,
                        'params': prs, 'metrics': _modules.definitions(ctx, name) if std else []}
                if name == 'array':
                    item['geometry'] = _modules.array_geometry(ctx)
                out['modules'].append(item)
            out.update(status='ok', probe={'builds': pr.get('builds', 0), 'method': 'rebuild with another in-range value, '
                                           'compare the module geometry (test cell SKILL replay)'} if probe else None)
        except ApiError as e:
            out.update(status=_status_of(e), error=e.as_dict())
        except _modules.ModuleError as e:
            out.update(status='error', error=ApiError('invalid_request', str(e)).as_dict())
        if out.get('probe') is None:
            out.pop('probe', None)
        out['elapsed_s'] = round(time.time() - t0, 3)
        return _clean(out)

    def module_evaluate(self, module, overrides=None, metrics=None, progress=None, cache=True):
        """Standalone module evaluation (api 1.5): test cell -> SKILL / GDS -> module LVS (official CDL + the test
        cell's subckt) -> xRC (DSPF + calview, -xcell, as rcheck) -> rcannot summary / r-path -> the module's small
        objectives (modules.objectives, the same function the top evaluate uses for ``module_objectives``). Overrides
        of other modules are not applied (``ignored_overrides``); cached in workdir/modules/<module>/<key16> by the
        key of what this module draws. Statuses, error categories and progress events as evaluate()."""
        try:
            sub, overrides = self._route(overrides)
        except ApiError as e:
            return dict(self._route_fail('module_evaluate', e), module=module)
        if sub is not None:
            return sub._with_derived(sub.module_evaluate(module, overrides, metrics, progress, cache))
        t0 = time.time()
        metrics = list(metrics) if metrics is not None else list(_modules.EVAL_METRICS)
        st = self._structure()
        ov = dict(overrides or {}) if isinstance(overrides, dict) else dict(params.parse_sets(overrides_to_sets(overrides)))
        mine = {k: v for k, v in ov.items() if _modules.owns(module, k)} if module in _modules.PARAM_BLOCKS else {}
        res = {'schema': SCHEMAS['module_evaluate'], 'api': API_VERSION, 'module': module,
               'structure': '%s/%s' % (self.family, self.variant), 'bank_style': st['bank_style'], 'capacitor': st['capacitor'],
               'key': None, 'job_dir': None, 'status': None, 'error': None, 'stages': {}, 'objectives': {}, 'metrics_def': [],
               'params_hash': None, 'cached': False, 'elapsed_s': None, 'metrics': metrics, 'overrides': _clean(mine),
               'ignored_overrides': sorted(k for k in ov if k not in mine), 'files': {}, 'warnings': [],
               'violations': [], 'snapped': {}, 'cache_source': None}

        def fin(status, err=None):
            res['status'] = status
            res['error'] = err
            res['elapsed_s'] = round(time.time() - t0, 1)
            return _clean(res)
        try:
            self._module_supported()
            if module not in _modules.STANDALONE:
                raise ApiError('invalid_request', 'module %r has no standalone evaluation (use %s)' % (module, list(_modules.STANDALONE)))
            bad = [m for m in metrics if m not in _modules.EVAL_METRICS]
            if bad or not metrics:
                raise ApiError('invalid_request', 'unknown metric(s) %s (use %s)' % (bad, list(_modules.EVAL_METRICS)) if bad
                               else 'no metric requested', {'unknown': bad})
            res['snapped'] = {k: v for k, v in self._snap_record(mine).items() if _modules.owns(module, k)}
            ctx, top, sets = self._ctx(mine)
        except ApiError as e:
            # the test cell is cut from the top build: a refused top plan is reported per scope (api 1.5.1)
            res['violations'] = _modules.scope_violations(module, e.details.get('violations') or [],
                                                          e.message if e.category == 'infeasible' else None)
            err = dict(e.as_dict(), stage='plan')
            if _modules.error_scope(res['violations']):
                err['scope'] = _modules.error_scope(res['violations'])
            return fin(_status_of(e), err)
        res['violations'] = _modules.scope_violations(module, [dict(v, rule='route_r') for v in (
            (ctx.report.get('top') or {}).get('route_r_violations') or [])], None)
        try:
            tc = _modules.build_test_cell(ctx, top, module)
        except _modules.ModuleError as e:
            res['violations'].append({'rule': 'test_cell', 'where': module, 'text': str(e), 'scope': 'module'})
            return fin('error', dict(ApiError('invalid_request', str(e)).as_dict(), stage='plan', scope='module'))
        res['metrics_def'] = _modules.definitions(ctx, module)
        if module == 'array':           # api 1.6.1: the geometry of this array (as plan modules.CT_MAIN.geometry)
            res['geometry'] = _modules.array_geometry(ctx)
        geo = _modules.geom_hash(tc['cell'])
        ident = {'module': module, 'test_cell': tc['name'], 'geometry': geo, 'design': ctx.phys['meta'].get('physical_identity'),
                 'graph_hash': ctx.phys['meta'].get('graph_hash'), 'pdk': self.pdk, 'cell': self.cell, 'code': self.rev,
                 'tools': self.tools_hash}
        key = _sha(ident)
        snap = ctx.params.snapshot()
        vals = getattr(ctx.params, 'values', {}) or {}
        res['params_hash'] = _sha({'module': module, 'values': {k: vals.get(k, src) for k, src in sorted(dict(
            snap.get('non_default') or {}).items()) if _modules.owns(module, k)}})
        d = self.workdir / 'modules' / module / key[:16]
        res.update(key=key, job_dir=str(d))
        want = [m for m in _modules.EVAL_METRICS if m in metrics or m == 'lvs']
        ev_file = d / ('module_evaluate_%s.json' % '_'.join(want))
        prog = Progress(d, progress, want)
        with _flock(d / '.lock'):
            prog.event('plan', 'ok')
            if cache:
                old = _rjson(ev_file)
                if old and old.get('key') == key and (old.get('status') == 'ok' or (
                        old.get('status') == 'fail' and (old.get('error') or {}).get('category') not in RETRYABLE)) \
                        and Path((old.get('files') or {}).get('gds') or '/nonexistent').exists():
                    prog.finish('ok', cached=True)
                    return _cache_hit(old, res, ev_file, MOD_REQUEST_FIELDS)
            out = self._module_run(res, ctx, tc, d, key, want, prog, fin)
            res['finished'] = _now()
            if res.get('key'):
                _wjson(ev_file, res)
            prog.finish(out.get('status'))
            return out

    def _module_run(self, res, ctx, tc, d, key, want, prog, fin):
        from . import flow, rcheck, suggest
        from .. import lvs_cdl
        cell = tc['cell']
        for sub in ('lvs', 'rcx', 'rc', 'metrics', 'source', 'oa', 'work'):
            if (d / sub).exists():
                shutil.rmtree(str(d / sub), ignore_errors=True)
        d.mkdir(parents=True, exist_ok=True)
        _wjson(d / 'identity.json', {'key': key, 'module': res['module'], 'test_cell': tc['name'], 'cells': tc['cells'],
                                     'instances': tc['insts'], 'overrides': res['overrides'],
                                     'ignored_overrides': res['ignored_overrides']})
        tools = self._tools(d)
        lib = 'VM_' + key[:10].upper()
        # ---- build
        t1 = time.time()
        prog.event('build', 'running')
        try:
            rec = flow.export_and_lvs(ctx, cell, lib, d, tools=tools, lvs=False, drc=False, replace=True, log=self.log)
        except (RuntimeError, OSError, subprocess.SubprocessError) as e:
            rec = {'skill_ok': False, 'verdict': str(e)}
        if not rec.get('skill_ok') or not rec.get('gds'):
            cat = 'build_failed' if rec.get('skill_errors') else 'tool_error'
            err = ApiError(cat, 'SKILL replay failed: %s' % (rec.get('skill_errors') or _skill_abort(rec.get('skill_log'))
                                                            or rec.get('verdict')), {'skill_log': rec.get('skill_log')}).as_dict()
            res['stages']['build'] = {'status': _status_of(err), 'error': err, 'elapsed_s': round(time.time() - t1, 1)}
            prog.event('build', res['stages']['build']['status'])
            return fin(_status_of(err), dict(err, stage='build'))
        res['files']['gds'] = rec['gds']
        res['stages']['build'] = {'status': 'ok', 'cell': cell.name, 'lib': lib, 'cells': tc['cells'], 'instances': tc['insts'],
                                  'gds': rec['gds'], 'elapsed_s': round(time.time() - t1, 1)}
        prog.event('build', 'ok')
        # ---- LVS (official CDL + the test cell's subckt)
        t1 = time.time()
        prog.event('verify', 'running', checks=['lvs'])
        prog.event('lvs', 'running')
        try:
            src = lvs_cdl.write(ctx.phys['meta']['generated'], d / 'source' / (ctx.top + '.cdl'), cell=ctx.top,
                                decap=ctx.report.get('decap'))
            cdl = Path(src['cdl'])
            text = cdl.read_text()
            text += _modules.wrapper_subckt(text, ctx.top, cell.name, tc['insts'], tc['ports'])
            cdl.write_text(text)
            sub = _modules.subtree(ctx.phys, cell.name)
            hc = [(n, n) for n in sub if n != cell.name]
            hfile = d / 'source' / 'module.hcells'
            hfile.write_text(''.join('%s %s\n' % x for x in hc))
            boxes = [n for n in sub if ctx.phys['cells'][n].get('black_box')]
            extra = Path(src['svrf']).read_text() if boxes else ''
            lv = tools.lvs(rec['gds'], cell.name, cdl, d / 'lvs', extra_svrf=extra, hcells=hc or None)
        except (RuntimeError, OSError, subprocess.SubprocessError, ValueError, KeyError) as e:
            err = ApiError('tool_error', 'module LVS: %s: %s' % (type(e).__name__, e)).as_dict()
            res['stages']['lvs'] = {'status': 'error', 'error': err, 'elapsed_s': round(time.time() - t1, 1)}
            prog.event('lvs', 'error')
            prog.event('verify', 'error')
            return fin('error', dict(err, stage='lvs'))
        res['files']['lvs_report'] = lv.get('report')
        r = {'status': 'ok' if lv.get('verdict') == 'PASS' else 'fail', 'verdict': lv.get('verdict'), 'report': lv.get('report'),
             'errors': lv.get('errors'), 'incorrect_cells': [c for c in lv.get('cells') or [] if c.get('status') != 'CORRECT'],
             'source_cdl': str(cdl), 'elapsed_s': round(time.time() - t1, 1)}
        if r['status'] != 'ok':
            cat = 'lvs_incorrect' if lv.get('verdict') == 'FAIL' and Path(lv.get('report') or '/').exists() else 'tool_error'
            r['error'] = ApiError(cat, 'module LVS %s (%s)' % (lv.get('verdict'), lv.get('report')),
                                  {'errors': lv.get('errors'), 'cells': r['incorrect_cells'][:10]}).as_dict()
            r['status'] = _status_of(r['error'])
        res['stages']['lvs'] = r
        prog.event('lvs', r['status'])
        prog.event('verify', 'verified' if r['status'] == 'ok' else r['status'])
        if r['status'] != 'ok':
            self._cleanup({'dir': str(d)})
            return fin(r['status'], dict(r['error'], stage='lvs'))
        if 'rcx' not in want:
            self._cleanup({'dir': str(d)})
            return fin('ok')
        # ---- xRC + rcannot + objectives
        t1 = time.time()
        prog.event('rcheck', 'running')
        lrec = {'gds': rec['gds'], 'cdl': str(cdl), 'lvs': lv,
                'source': {'svrf': src['svrf'] if boxes else None, 'hcells': str(hfile)}}
        try:
            x = rcheck.extract(ctx, cell, lib, d, tools, log=self.log, rec=lrec)
            rc_ = x.get('rcheck') or {}
            if rc_.get('status') != 'extracted':
                raise ApiError('tool_error', 'xRC: %s' % rc_.get('status'), {'steps': rc_.get('steps')})
            s = rcheck.summarize(rc_['dspf'], d / 'rc', tools)
            nmap = suggest.name_map(rc_['dspf'], cell)
            suggest.rename_summary(s, nmap)
            _wjson(d / 'rc' / 'rc_summary.named.json', s)
        except ApiError as e:
            res['stages']['rcx'] = {'status': 'error', 'error': e.as_dict(), 'elapsed_s': round(time.time() - t1, 1)}
            prog.event('rcheck', 'error')
            self._cleanup({'dir': str(d)})
            return fin('error', dict(e.as_dict(), stage='rcx'))
        except (RuntimeError, OSError, subprocess.SubprocessError, KeyError, ValueError) as e:
            err = ApiError('tool_error', 'xRC / rcannot: %s: %s' % (type(e).__name__, e)).as_dict()
            res['stages']['rcx'] = {'status': 'error', 'error': err, 'elapsed_s': round(time.time() - t1, 1)}
            prog.event('rcheck', 'error')
            self._cleanup({'dir': str(d)})
            return fin('error', dict(err, stage='rcx'))
        res['files'].update(dspf=rc_['dspf'], summary=str(d / 'rc' / 'rc_summary.named.json'))
        if rc_.get('calview'):
            res['files']['calview'] = rc_['calview']
        res['stages']['rcx'] = {'status': 'ok', 'dspf': rc_['dspf'], 'lvs_rcx': rc_.get('lvs_rcx'), 'named_devices': len(nmap),
                                'profile': 'rcannot ' + str(self._rc_profile_name()), 'xcell': True,
                                'elapsed_s': round(time.time() - t1, 1)}
        prog.event('rcheck', 'ok')
        prog.event('parasitics', 'running')
        t1 = time.time()
        obj, det, warn = _modules.objectives(ctx, res['module'], s, d / 'rc' / 'rc_summary.json', rc_['dspf'],
                                             self._rc_root(), d / 'metrics', {i.name: i.bbox() for i in cell.insts})
        res['objectives'], res['warnings'] = obj, warn
        res['stages']['rcx']['objectives_s'] = round(time.time() - t1, 1)
        _wjson(d / 'metrics' / 'objectives.json', {'objectives': obj, 'details': det, 'warnings': warn})
        res['files']['objectives'] = str(d / 'metrics' / 'objectives.json')
        prog.event('parasitics', 'ok')
        self._cleanup({'dir': str(d)})
        return fin('ok')

    def _module_objectives(self, job):
        """module_objectives of a top evaluate: modules.objectives on the top extraction (same function, names and
        rules as module_evaluate). Returns {status, objectives: {module: {...}}, warnings, file}."""
        d = Path(job['dir'])
        out = {'status': 'ok', 'objectives': {}, 'warnings': []}
        try:
            ctx, top = self._job_ctx(job)
            s = json.loads(Path(job['files']['rc_summary_named']).read_text())
            boxes = {i.name: i.bbox() for i in top.insts}
            det = {}
            for name in _modules.STANDALONE:
                o, dt, w = _modules.objectives(ctx, name, s, job['files']['rc_summary'], job['files']['dspf'],
                                               self._rc_root(), d / 'modules' / name, boxes)
                out['objectives'][name] = o
                det[name] = dt
                out['warnings'] += ['%s: %s' % (name, x) for x in w]
            _wjson(d / 'modules' / 'module_objectives.json', {'objectives': out['objectives'], 'details': det,
                                                              'warnings': out['warnings']})
            out['file'] = str(d / 'modules' / 'module_objectives.json')
        except Exception as e:   # noqa: BLE001 - an extra figure: never stops the evaluate
            out.update(status='error', error=ApiError('tool_error', 'module objectives: %s: %s' % (type(e).__name__, e)).as_dict())
        return out

    def _ev_done(self, res, ev_file):
        res['finished'] = _now()
        if res.get('key'):
            _wjson(ev_file, res)
        return _clean(res)


# ---------------------------------------------------------------------------------------------- helpers (pure)

def _scalar(v, agg=max):
    """(scalar, per-winding dict or None) of a leg figure that is a number or {winding: number}."""
    if isinstance(v, dict):
        nums = [float(x) for x in v.values() if isinstance(x, (int, float))]
        return (agg(nums) if nums else None), {str(k): x for k, x in v.items()}
    return v, None


def _split_lvs(rec):
    """One LVS verdict of a split verify: Active_TOP alone, <TOP> with Passive_TOP black, the CDL ports = the layout
    pins and the GDS pin check; the parts stay in the receipt (lvs_active, lvs, port_match, pin_check)."""
    top, act = rec.get('lvs') or {}, rec.get('lvs_active') or {}
    pm, pc = rec.get('port_match') or {}, rec.get('pin_check') or {}
    cells = rec.get('lvs_cells') if isinstance(rec.get('lvs_cells'), dict) else {}      # 'skipped': lvs_scope top
    cbad = sorted(n for n, r in cells.items() if (r or {}).get('verdict') != 'PASS')
    ok = top.get('verdict') == 'PASS' and act.get('verdict') == 'PASS' and pm.get('ok') and pc.get('status') == 'ok' \
        and not cbad
    out = dict(top)
    out['verdict'] = 'PASS' if ok else ('FAIL' if top.get('verdict') in ('PASS', 'FAIL') else top.get('verdict'))
    out['cells'] = (act.get('cells') or []) + (top.get('cells') or [])
    out['errors'] = (act.get('errors') or []) + (top.get('errors') or []) + \
        ([] if pm.get('ok') else ['CDL ports differ from the layout pins: %s' % pm]) + \
        ([] if pc.get('status') == 'ok' else ['pin check: %s' % (pc.get('errors') or [])[:5]]) + \
        ['sub-cell %s alone: %s' % (n, cells[n].get('verdict')) for n in cbad]
    out['parts'] = {'active': {k: act.get(k) for k in ('verdict', 'report')}, 'top': {k: top.get(k) for k in ('verdict', 'report')},
                    'port_match': pm.get('ok'), 'pin_check': pc.get('status'),
                    'cells': {n: (r or {}).get('verdict') for n, r in sorted(cells.items())} if isinstance(
                        rec.get('lvs_cells'), dict) else rec.get('lvs_cells')}
    out['lvs_scope'] = rec.get('lvs_scope', 'all')
    return out


def _legs(top, rep):
    """Plan legs: scalar length / gap / width (transformers: longest length, smallest gap and width over the
    windings) plus the per-winding values when the engine reports them per winding."""
    out = {}
    for key, val, agg in (('length_um', top.get('leg_length_um'), max), ('gap_um', top.get('leg_gap_um'), min),
                          ('width_um', (rep.get('inductor') or rep.get('transformer') or {}).get('leg_width'), min)):
        sc, by = _scalar(val, agg)
        out[key] = sc
        if by is not None:
            out[key.replace('_um', '_by_winding_um')] = by
    return out


def _skill_abort(log):
    """Last fatal / abort lines of a Virtuoso replay log (empty when none or no log)."""
    try:
        lines = Path(log).read_text(errors='replace').splitlines()
    except (OSError, TypeError):
        return ''
    hits = [l.strip() for l in lines if re.search(r'(fatal|Abort|SIGABRT|SIGSEGV|IO Error|license)', l, re.I)]
    return '; '.join(hits[-3:])


# fields that describe the request, not the cached result (api 1.5.1): on a cache hit they are this call's, and the
# cached run's own values move to ``cache_source``
def _star_path(path):
    """'sca.CT_MAIN.switch_arrange' -> 'sca.*.switch_arrange' (instance scope to its registry row)."""
    a = path.split('.')
    return '%s.*.%s' % (a[0], a[-1]) if len(a) >= 3 else path


def _plan_modules(ctx):
    """plan ``modules`` (the build report) with ``CT_MAIN.geometry`` (api 1.6.1): the array geometry of this build, the
    same record as the modules() array item ``geometry``, module_evaluate('array') ``geometry`` and evaluate
    ``array_geometry``."""
    mods = ctx.report.get('modules')
    g = _modules.array_geometry(ctx)
    if not isinstance(mods, dict) or g is None or 'CT_MAIN' not in mods:
        return mods
    return dict(mods, CT_MAIN=dict(mods['CT_MAIN'], geometry=g))


EV_REQUEST_FIELDS = ('overrides', 'params_hash', 'registry_hash', 'snapped', 'options', 'design', 'metrics', 'annotate_backend',
                     'array_geometry')
MOD_REQUEST_FIELDS = ('overrides', 'ignored_overrides', 'params_hash', 'snapped', 'metrics', 'violations', 'geometry')


def _cache_hit(old, cur, ev_file, fields):
    """Result of a cache hit: the cached result (stages, objectives, files) with this request's own ``fields``
    (overrides, ignored_overrides, params_hash, ...) and ``cache_source`` = the job that produced it: {file, key,
    finished, elapsed_s, + the cached run's values of ``fields``}."""
    out = dict(old)
    src = {'file': str(ev_file), 'key': old.get('key'), 'finished': old.get('finished'), 'elapsed_s': old.get('elapsed_s')}
    for f in fields:
        if f in old:
            src[f] = old.get(f)
        if f in cur:
            out[f] = cur[f]
        else:
            out.pop(f, None)
    out['cache_source'] = src
    out['cached'] = True
    return _clean(out)


def _ev_reusable(old, job, key):
    """A cached evaluate result is reused only for this key and build generation, and never when it records a
    retryable error (tool_error / invalid_request)."""
    if not old or not job or old.get('key') != key or job.get('key') != key:
        return False
    if old.get('generation') != job.get('generation'):
        return False
    if ((job.get('stages') or {}).get('build') or {}).get('status') != 'ok' and old.get('status') == 'ok':
        return False
    if old.get('status') == 'ok':
        return True
    return old.get('status') == 'fail' and (old.get('error') or {}).get('category') not in RETRYABLE


DRC_DENSITY_PATTERNS = (r'\.DN\.', r'\.DN[0-9]', r'DM[0-9]\.R\.1', r'DOD\.R\.1', r'DPO\.R\.1', r'CSR\.R\.1', r'ESD\.WARN')


class Progress(object):
    """Stage status of one evaluate (api 1.4): ``<job>/progress.json`` {schema vco.layout.progress.v1, pid, pgid,
    started, finished, status, stages: {name: {status, started, finished}}, events: [...]} rewritten at every event
    (atomic rename), and the optional callback called with each event {stage, status, time, job_dir, ...}. Stages:
    plan, build, verify, lvs, drc, rcheck, parasitics, annotate, presim, postsim; status running at the start, then
    the stage's own status (ok / fail / error / measured / verified / skipped). A file whose status is still
    ``running`` while its pid is gone was killed (see LAYOUT_API "Progress and cancel")."""

    def __init__(self, job_dir, callback=None, metrics=None):
        self.f = Path(job_dir) / 'progress.json' if job_dir else None
        self.cb = callback
        self.doc = {'schema': 'vco.layout.progress.v1', 'job_dir': str(job_dir) if job_dir else None, 'pid': os.getpid(),
                    'pgid': os.getpgid(0) if hasattr(os, 'getpgid') else None, 'metrics': list(metrics or []),
                    'started': _now(), 'finished': None, 'status': 'running', 'stages': {}, 'events': []}

    def _write(self):
        if self.f is not None:
            try:
                _wjson(self.f, self.doc)
            except OSError:
                pass

    def event(self, stage, status, **extra):
        ev = dict({'stage': stage, 'status': status, 'time': _now(), 'job_dir': self.doc['job_dir']}, **extra)
        st = self.doc['stages'].setdefault(stage, {})
        if status == 'running':
            st.update(status='running', started=ev['time'], finished=None)
        else:
            st.setdefault('started', ev['time'])
            st.update(status=status, finished=ev['time'], **{k: v for k, v in extra.items() if k == 'cached'})
        self.doc['events'].append(ev)
        self._write()
        if self.cb is not None:
            try:
                self.cb(dict(ev))
            except Exception:   # noqa: BLE001 - a failing progress callback never stops the flow
                pass

    def finish(self, status, **extra):
        self.doc.update(status=status or 'error', finished=_now(), **extra)
        self._write()
        if self.cb is not None:
            try:
                self.cb({'stage': 'evaluate', 'status': status, 'time': self.doc['finished'], 'job_dir': self.doc['job_dir']})
            except Exception:   # noqa: BLE001
                pass


def _git_head(root):
    """Commit of a git checkout read from .git (no subprocess), or None."""
    g = Path(root) / '.git'
    try:
        h = (g / 'HEAD').read_text().strip()
        if not h.startswith('ref: '):
            return h or None
        ref = h[5:]
        if (g / ref).exists():
            return (g / ref).read_text().strip() or None
        for line in (g / 'packed-refs').read_text().splitlines():
            if line.endswith(' ' + ref):
                return line.split()[0]
    except OSError:
        return None
    return None


def decap_config(source):
    """The DECAP configuration the layout drew, ready for a native schematic export (audit I-1).

    ``source``: a job directory, a job dict (``dir``), a ``layout-receipt.json`` path, a receipt dict or a
    ``vco.layout.decap.v1`` dict. Parsed by ``vco_studio.lvs_cdl.decap_from`` (the reader of ``schematic cdl
    --decap-from`` and of the LVS source), so the numbers are those the layout's LVS source uses. Returns
    ``vco.layout.decap_config.v1``: ``decap`` (the receipt section unchanged), ``present``, ``kind`` (mom / mim),
    ``cell``, ``rows`` (units per column = devices in the DECAP subcircuit, C0..C<rows-1>), ``columns`` / ``count``
    (rows x columns), ``instances`` (top-level DECAP instance names as drawn), ``nodes`` (PLUS / MINUS / BULK),
    ``unit`` (MOM: nv, nh, w_um, s_um, stm, spm, m = 1; MIM: lt_um, wt_um, mimflag), ``unit_si`` (the same in m, the
    CDF / netlist units), ``c_unit_f`` / ``c_total_f`` (MOM: PDK model formula, MIM: rules area / perimeter).
    Failures do not raise: ``status`` error with ``error`` {category invalid_request, message}."""
    from .. import lvs_cdl
    src = source
    if isinstance(src, dict) and src.get('schema') == SCHEMAS['job'] and src.get('dir'):
        src = src['dir']
    if isinstance(src, (str, Path)) and Path(src).is_dir():
        src = Path(src) / 'layout-receipt.json'
    try:                    # the PDK the layout was drawn with (receipt ``pdk``, layout validation b2a; older receipts: demo_a)
        rec = json.loads(Path(src).read_text()) if isinstance(src, (str, Path)) and Path(src).is_file() else src
        pdk = (rec.get('pdk') if isinstance(rec, dict) else None) or 'demo_a'
    except (ValueError, OSError):
        pdk = 'demo_a'
    out = {'schema': SCHEMAS['decap_config'], 'api': API_VERSION, 'status': 'ok',
           'source': str(src) if isinstance(src, (str, Path)) else None}
    try:
        dc = lvs_cdl.decap_from(src)
    except (ValueError, OSError) as e:
        return dict(out, status='error', error=ApiError('invalid_request', 'decap_config: %s' % e).as_dict())
    if not isinstance(dc, dict):
        return dict(out, status='error', error=ApiError('invalid_request', 'decap_config: no decap in %r' % (source,)).as_dict())
    cols = dc.get('instances') or []
    present = bool(dc.get('count')) and bool(cols)
    u = dict(dc.get('unit') or {})
    kind = u.get('kind')
    res = dict(out, decap=dc, present=present, kind=kind if present else None, cell=dc.get('cell'),
               rows=int(dc.get('rows') or 0) if present else 0, columns=len(cols) if present else 0,
               count=int(dc.get('count') or 0) if present else 0, instances=[c.get('name') for c in cols] if present else [],
               nodes=dc.get('nodes') or {'PLUS': 'VDD', 'MINUS': 'VSS', 'BULK': 'VSS'}, unit=None, unit_si=None,
               c_unit_f=None, c_total_f=None)
    if not present:
        return res
    if kind == 'mom':
        res['unit'] = {'nv': int(u['nv']), 'nh': int(u['nh']), 'w_um': u['w'], 's_um': u['s'], 'stm': int(u['stm']),
                       'spm': int(u['spm']), 'm': 1}
        res['unit_si'] = {'nv': int(u['nv']), 'nh': int(u['nh']), 'w': round(u['w'] * 1e-6, 12), 's': round(u['s'] * 1e-6, 12),
                          'stm': int(u['stm']), 'spm': int(u['spm']), 'm': 1}
        from ..fabrication import mom_c
        c = mom_c(int(u['nv']), int(u['nh']), u['w'] * 1e-6, u['s'] * 1e-6, int(u['stm']), int(u['spm']))
    else:
        res['unit'] = {'lt_um': u['lt'], 'wt_um': u['wt'], 'mimflag': u.get('mimflag'), 'm': 1}
        res['unit_si'] = {'l': round(max(u['lt'], u['wt']) * 1e-6, 12), 'w': round(min(u['lt'], u['wt']) * 1e-6, 12),
                          'mimflag': u.get('mimflag'), 'm': 1}
        from .ctx import load_rules
        m = load_rules(pdk)['mim']
        from .design import mim_scale
        sc = mim_scale(m, u.get('mimflag') or 1)
        c = (m['c_area_fF_um2'] * sc * u['lt'] * u['wt'] + m['c_perim_fF_um'] * sc * 2 * (u['lt'] + u['wt'])) * 1e-15
    res['c_unit_f'] = c
    res['c_total_f'] = c * res['count']
    return res


def drc_split(rules_count, rules=None):
    """{structural, density, structural_rules, density_rules}: DRC result counts split by rule name (rules
    ``drc.density_rule_patterns``: density, dummy-fill and warning rules, fixed at chip level / fill) (audit I-14).
    Every other rule counts as structural (RULES "Layout acceptance": zero structural violations)."""
    if rules_count is None:
        return {'structural': None, 'density': None, 'structural_rules': None, 'density_rules': None}
    pats = ((rules or {}).get('drc') or {}).get('density_rule_patterns') or DRC_DENSITY_PATTERNS
    dens = {k: v for k, v in rules_count.items() if any(re.search(p, k) for p in pats)}
    struct = {k: v for k, v in rules_count.items() if k not in dens}
    return {'structural': sum(struct.values()), 'density': sum(dens.values()), 'structural_rules': struct,
            'density_rules': dens}


def _rename_back(term, nmap):
    """Generator terminal name -> DSPF (rcannot) name (inverse of suggest.name_map)."""
    inv = {v: k for k, v in nmap.items()}
    if '.' not in term or term.startswith('PORT:'):
        return term
    path, t = term.rsplit('.', 1)
    return '%s.%s' % (inv.get(path, path), t)


def suggest_rename(term, nmap):
    if '.' not in term or term.startswith('PORT:'):
        return term
    path, t = term.rsplit('.', 1)
    return '%s.%s' % (nmap.get(path, path), t)


def dc_group(net, regex):
    """Terminal group carrying the series R of a DC net (generator names). With a supply port: every high-current
    device terminal (rules dc_terminal_regex, ports excluded) plus the other pins of those devices on this net (bulk
    ties sit at the device) -> R = devices vs (port + the no-current rest). Without a port (internal node like SP):
    the gm-side terminals -> R = gm side vs tail side. Returns (terminals, why)."""
    terms = list(net.get('terminals') or (net.get('R_access') or {}).keys())
    if not regex:
        return [], 'no dc_terminal_regex'
    hi = [t for t in terms if re.match(regex, t) and not t.startswith('PORT:')]
    if not hi:
        return [], 'no high-current terminal on %s' % net['sch_net']
    if any(t.startswith('PORT:') for t in terms):
        devs = {t.rsplit('.', 1)[0] for t in hi}
        grp = [t for t in terms if not t.startswith('PORT:') and t.rsplit('.', 1)[0] in devs]
        return sorted(grp), 'devices %s vs port + rest' % ', '.join(sorted(devs))
    gm = [t for t in hi if t.split('/')[0].upper().startswith('GM')]
    if gm and len(gm) < len(hi):
        devs = {t.rsplit('.', 1)[0] for t in gm}
        grp = [t for t in terms if t.rsplit('.', 1)[0] in devs]
        return sorted(grp), 'gm side %s vs the rest (no port)' % ', '.join(sorted(devs))
    return [], 'no port and no gm/other split on %s' % net['sch_net']


def read_values_tsv(path):
    items = []
    for line in Path(path).read_text().splitlines():
        if not line.strip() or line.startswith('#'):
            continue
        f = line.split('\t')
        kind, net, other, val = f[0], f[1], f[2], float(f[3])
        it = {'kind': kind, 'net': net, 'other': other, 'value': val, 'note': f[4] if len(f) > 4 else ''}
        if kind == 'R':
            it['terminals'] = other.split(',')
        items.append(it)
    return items


_MOS_PIN = {'D': 0, 'G': 1, 'S': 2, 'B': 3, 'BULK': 3}
_TWO_PIN = {'PLUS': 0, 'MINUS': 1, 'P': 0, 'N': 1}


def parse_subckts(text):
    """{name: {'ports': [...], 'insts': [{'name', 'nodes', 'master', 'line'}], 'start', 'end'}} of a spectre netlist
    (backslash continuations joined; line indices refer to the joined list)."""
    lines = []
    for raw in text.splitlines():
        if lines and lines[-1].endswith('\\'):
            lines[-1] = lines[-1][:-1] + ' ' + raw.strip()
        else:
            lines.append(raw)
    subs, cur = {}, None
    for i, l in enumerate(lines):
        s = l.strip()
        m = re.match(r'^(?:inline\s+)?subckt\s+(\S+)\s*\(?([^)]*)\)?\s*$', s)
        if m:
            cur = {'name': m.group(1), 'ports': m.group(2).split(), 'insts': [], 'start': i}
            subs[cur['name']] = cur
            continue
        if cur is not None and re.match(r'^ends\b', s):
            cur['end'] = i
            cur = None
            continue
        if cur is not None:
            m = re.match(r'^(\S+)\s+\(([^)]*)\)\s+(\S+)(.*)$', s)
            if m:
                cur['insts'].append({'name': m.group(1), 'nodes': m.group(2).split(), 'master': m.group(3), 'line': i,
                                     'rest': m.group(4)})
    return lines, subs


def _tokens(s):
    return {t for t in re.split(r'[^A-Za-z0-9]+', s.upper()) if t and not t.isdigit()}


def resolve_terminal(term, net, sub, subs):
    """Generator terminal ('GM_N/MN1.G', 'MBP_2.S', 'CT_MAIN/U0_0/CP.PLUS', 'PORT:OUTP') -> [(instance, position)] in
    the spectre subckt ``sub`` that touch ``net``; [] for ports / unresolvable."""
    if term.startswith('PORT:') or '.' not in term:
        return []
    path, pin = term.rsplit('.', 1)
    parts = path.split('/')
    by = {i['name'].upper(): i for i in sub['insts']}
    netu = net.upper()

    def on_net(inst):
        return [k for k, n in enumerate(inst['nodes']) if n.upper() == netu]

    def prim_pos(inst):
        hits = on_net(inst)
        pos = _MOS_PIN.get(pin.upper()) if len(inst['nodes']) >= 4 else _TWO_PIN.get(pin.upper())
        if pos is not None and pos < len(inst['nodes']) and inst['nodes'][pos].upper() == netu:
            return [pos]
        return hits
    # a layout sub-cell that is also a subckt instance in the netlist (DECAP/...): the whole instance
    if len(parts) > 1:
        for cand in (parts[0], 'I' + parts[0], 'X' + parts[0]):
            inst = by.get(cand.upper())
            if inst is not None and inst['master'] in subs and on_net(inst):
                return [(inst['name'], k) for k in on_net(inst)]
    # top-level device or a device of a layout-only grouping (GM_N/MN1 -> MN1, MBP_2 -> MBP with m=4)
    if len(parts) <= 2:
        leaf = parts[-1]
        for cand in (leaf, re.sub(r'_\d+$', '', leaf)):
            inst = by.get(cand.upper())
            if inst is not None and inst['master'] not in subs and on_net(inst):
                return [(inst['name'], k) for k in prim_pos(inst)]
    # a module the netlist keeps as a subckt under another name (CT_MAIN -> ICT): subckt instances on the net,
    # best name / master token overlap
    cands = [i for i in sub['insts'] if i['master'] in subs and on_net(i)]
    if cands and len(parts) > 1:
        want = _tokens(parts[0])
        score = sorted(((len(want & (_tokens(i['name']) | _tokens(i['master']))), i['name']) for i in cands), reverse=True)
        if score[0][0] == 0 or (len(score) > 1 and score[0][0] == score[1][0]):
            return []
        cands = [i for i in cands if i['name'] == score[0][1]]
    if len(cands) == 1 and len(parts) > 1:
        return [(cands[0]['name'], k) for k in on_net(cands[0])]
    return []


def annotate_netlist(text, subckt, items, ground='VSS'):
    """Apply lumped items (read_values_tsv + 'terminals_named') to subckt ``subckt`` of a spectre netlist.
    C -> capacitor net-ground (ground = the PEX ground net if it is a node of the subckt, else 0);
    CC -> capacitor between the pair; R -> the resolved instance pins move to <net>__pex, resistor net-<net>__pex.
    Returns (text, applied, warnings)."""
    lines, subs = parse_subckts(text)
    if subckt not in subs:
        raise ValueError('subckt %s not in the netlist (have %s)' % (subckt, ', '.join(subs)))
    sub = subs[subckt]
    nodes = {n.upper(): n for n in sub['ports']}
    for i in sub['insts']:
        for n in i['nodes']:
            nodes.setdefault(n.upper(), n)
    gnd = nodes.get(str(ground).upper(), '0')
    new_lines, applied, warn = [], [], []
    moved = {}                   # instance line index -> list of node positions renamed
    for k, it in enumerate(items):
        net = nodes.get(it['net'].upper())
        if net is None:
            warn.append('%s %s: net not in subckt %s (skipped)' % (it['kind'], it['net'], subckt))
            continue
        tag = re.sub(r'[^A-Za-z0-9_]', '_', net)
        if it['kind'] == 'C':
            new_lines.append('CPEX_%s (%s %s) capacitor c=%.6e' % (tag, net, gnd, it['value']))
            applied.append({'kind': 'C', 'net': net, 'to': gnd, 'value': it['value']})
        elif it['kind'] == 'CC':
            o = nodes.get(it['other'].upper())
            if o is None:
                warn.append('CC %s-%s: partner not in subckt (skipped)' % (it['net'], it['other']))
                continue
            new_lines.append('CCPEX_%s_%s (%s %s) capacitor c=%.6e' % (tag, re.sub(r'[^A-Za-z0-9_]', '_', o), net, o, it['value']))
            applied.append({'kind': 'CC', 'net': net, 'to': o, 'value': it['value']})
        elif it['kind'] == 'R':
            targets, unresolved = [], []
            for t in it.get('terminals_named') or it.get('terminals') or []:
                r = resolve_terminal(t, net, sub, subs)
                (targets.extend(r) if r else unresolved.append(t))
            targets = sorted(set(targets))
            if unresolved:
                warn.append('R %s: terminal(s) %s not mapped to the netlist' % (net, ', '.join(unresolved)))
            if not targets:
                warn.append('R %s: no netlist pin for the group (R skipped)' % net)
                continue
            inode = '%s__pex' % tag
            by = {i['name']: i for i in sub['insts']}
            for name, pos in targets:
                moved.setdefault(by[name]['line'], []).append((pos, inode))
            new_lines.append('RPEX_%s (%s %s) resistor r=%.6e' % (tag, net, inode, it['value']))
            applied.append({'kind': 'R', 'net': net, 'value': it['value'], 'pins': ['%s:%d' % t for t in targets],
                            'terminals': it.get('terminals_named')})
    out = list(lines)
    for li, chg in moved.items():
        inst = next(i for i in sub['insts'] if i['line'] == li)
        nodes_ = list(inst['nodes'])
        for pos, n in chg:
            nodes_[pos] = n
        indent = re.match(r'^\s*', lines[li]).group(0)
        out[li] = '%s%s (%s) %s%s' % (indent, inst['name'], ' '.join(nodes_), inst['master'], inst['rest'])
    end = sub['end']
    block = ['// post-layout lumped parasitics (vco_studio.layout.api annotate, rcannot values)'] + new_lines
    out = out[:end] + block + out[end:]
    return '\n'.join(out) + '\n', applied, warn


def copy_generated(src, dst, circuit=None):
    """Copy of a generated design for one simulation (manifest files only); ``circuit`` replaces circuit.scs and the
    manifest hash is updated, so ``launch simulate`` accepts it."""
    from ..common import sha256
    src, dst = Path(src), Path(dst)
    dst.mkdir(parents=True, exist_ok=True)
    man = json.loads((src / 'manifest.json').read_text())
    for fn in list(man.get('files', {})) + ['manifest.json', 'project.json']:
        if (src / fn).exists():
            (dst / fn).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(src / fn), str(dst / fn))
    if circuit is not None:
        shutil.copy2(str(circuit), str(dst / 'circuit.scs'))
        man['files']['circuit.scs'] = sha256(dst / 'circuit.scs')
        man['post_layout'] = {'circuit': str(circuit), 'original_graph_hash': man.get('graph_hash')}
        (dst / 'manifest.json').write_text(json.dumps(man, indent=1))
    return dst


def run_simulate(gen, out, timeout_s, logf):
    """``launch simulate`` (HB + HB-noise) under the site sim_lock_command (sim:slots)."""
    from .. import site
    lock = list(site.load().get('sim_lock_command') or [])
    out, logf = Path(out), Path(logf)
    if out.exists():
        shutil.rmtree(str(out))
    cmd = lock + [str(ROOT / 'launch'), 'simulate', str(gen), '--output', str(out), '--timeout', str(int(timeout_s))]
    env = dict(os.environ)

    logf.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(str(logf), 'w') as fh:
            p = subprocess.run(cmd, stdout=fh, stderr=subprocess.STDOUT, env=env, timeout=timeout_s + 7200 + 600)
    except (OSError, subprocess.SubprocessError) as e:
        return {'status': 'failed', 'failure_class': 'tool_error', 'error': str(e)}
    r = _rjson(out / 'result.json')
    if not r:
        return {'status': 'failed', 'failure_class': 'tool_error', 'error': 'no result.json (rc %s, %s)' % (p.returncode, logf)}
    return r


def _sim_metrics(r, cached=False):
    m = r.get('metrics') or {}
    return _clean({'schema': SCHEMAS['sim'], 'status': r.get('status'), 'failure_class': r.get('failure_class'), 'error': r.get('error'),
                   'path': r.get('path'), 'frequency_hz': m.get('frequency_hz'), 'amplitude_diff_peak_v': m.get('amplitude_diff_peak_v'),
                   'power_mw': m.get('power_mw'), 'pn_1m_dbc_hz': m.get('pn_1000000_dbc_hz'),
                   'fom_1m_db': m.get('fom_1000000_db'), 'warnings': r.get('warnings'), 'cached': cached})


def compare_sims(pre, post):
    o = {}
    for k, v in (('pre', pre), ('post', post)):
        for m in ('frequency_hz', 'amplitude_diff_peak_v', 'power_mw', 'pn_1m_dbc_hz'):
            o['%s_%s' % (k, m)] = v.get(m)
    for m in ('frequency_hz', 'amplitude_diff_peak_v', 'power_mw'):
        a, b = pre.get(m), post.get(m)
        o['delta_%s_pct' % m] = round(100.0 * (b - a) / a, 3) if a and b is not None else None
    a, b = pre.get('pn_1m_dbc_hz'), post.get('pn_1m_dbc_hz')
    o['delta_pn_1m_db'] = round(b - a, 3) if a is not None and b is not None else None
    return o


def _par_objectives(par):
    o = {}
    for n in par.get('nets') or []:
        if n['role'] == 'tank':
            o['C_%s_fF' % n['net']] = n['C_total_fF']
            o['R_access_max_%s_ohm' % n['net']] = n['R_access_max_ohm']
        elif n['role'] == 'dc':
            o['R_dc_%s_ohm' % n['net']] = n['R_dc_ohm']
            if n['net'] not in ('VDD', 'VSS'):
                o['C_%s_fF' % n['net']] = n['C_total_fF']
    return o


# ---------------------------------------------------------------------------------------------- CLI (launch layout api)

def cli_register(lsub):
    q = lsub.add_parser('api', help='layout API (JSON in/out): params|plan|build|verify|parasitics|suggest|annotate|postsim|evaluate|job'
                                    '|modules|module-evaluate')
    q.add_argument('api_command', choices=['params', 'plan', 'build', 'verify', 'parasitics', 'suggest', 'annotate', 'postsim',
                                           'presim', 'evaluate', 'job', 'schemas', 'decap', 'modules', 'module-evaluate'])
    q.add_argument('generated', nargs='?', help='generated design directory (graph.json); not needed for job/schemas with --job '
                                               'or with design.generated in --options')
    q.add_argument('--options', help='advanced settings file vco.layout.options.v1 (launch layout options --emit); '
                                     'explicit arguments and --set win over it')
    q.add_argument('--cell', default=None, help='top cell name (default: options output.cell, else VCO_DUT)')
    q.add_argument('--template', help='layout template JSON')
    q.add_argument('--pdk', default='demo_a')
    q.add_argument('--workdir', help='session work directory (default <runs_root>/layout-api/<family>_<variant>_<graph12>)')
    q.add_argument('--set', action='append', help='override path=value (registry v2 path, alias or template key)')
    q.add_argument('--overrides', help='JSON file {path: value}')
    q.add_argument('--job', help='job directory (verify/parasitics/suggest/annotate/postsim/job)')
    q.add_argument('--lvs-scope', choices=LVS_SCOPES, default=None,
                   help='verify (split): all = Active_TOP, <TOP> and every sub-cell alone (default); top = the two-level '
                        'LVS only, sub-cells skipped (receipt lvs_cells: skipped; api 1.24)')
    q.add_argument('--checks', default=None, help='verify: comma list of lvs,drc,rcheck (default: options verify, else all)')
    q.add_argument('--metrics', default=None, help='evaluate: comma list of lvs,drc,rcheck,postsim (default: options verify, '
                                                   'else lvs,rcheck)')
    q.add_argument('--nets', help='parasitics/annotate: comma list of nets')
    q.add_argument('--lib', help='build: OA library name')
    q.add_argument('--no-cache', action='store_true')
    q.add_argument('--tunable-only', action='store_true')
    q.add_argument('--probe', action='store_true', help='params: rebuild each used parameter with another value and mark '
                                                       'effective (does it change the drawn layout); ~0.5 s each')
    q.add_argument('--timeout', type=int, default=900, help='spectre timeout (s) per simulation')
    q.add_argument('--cache', dest='flux_cache', help='Flux source cache')
    q.add_argument('--flux-rev', help='Flux revision for the magnetic geometry (default: layout profile flux.revision)')
    q.add_argument('--interface', help='delivered interface.json: split build on the coil designs Flux wrote back '
                                       '(api.session(interface=), api 1.11)')
    q.add_argument('--annotate-backend', choices=list(ANNOTATE_BACKENDS), default=None,
                   help='annotate / postsim / evaluate postsim: rcannot (default, v2) or legacy (1.1 netlist writer)')
    q.add_argument('--module', help='module-evaluate: gm | array | source (api 1.5)')
    q.add_argument('--no-probe', action='store_true', help='modules: skip the effective probe (effective = null)')
    q.add_argument('--json', action='store_true', help='accepted for symmetry: the output is always JSON')


def _overrides(args):
    ov = {}
    if args.overrides:
        ov.update(json.loads(Path(args.overrides).read_text()))
    for k, v in params.parse_sets(args.set or []):
        ov[k] = v
    return ov


def cli_api(args):
    c = args.api_command
    if c == 'schemas':
        return {'status': 'ok', 'api': API_VERSION, 'schemas': SCHEMAS,
                'files': sorted(str(p.relative_to(ROOT)) for p in (ROOT / 'data' / 'schemas').glob('vco.layout.*.json'))}
    if c == 'decap':                 # layout DECAP for a native export: --job DIR (or a receipt file as the positional)
        src = args.job or args.generated
        if src is None:
            raise ValueError('launch layout api decap needs --job DIR (or a layout-receipt.json path)')
        return decap_config(src)
    gen = args.generated
    opts = load_options(args.options) if getattr(args, 'options', None) else None
    if opts is None and args.job and (Path(args.job) / 'options.json').exists():
        doc = _rjson(Path(args.job) / 'options.json')
        base = doc.pop('_base', None)
        try:
            opts = _options.load(doc, base)
        except _options.OptionsError as e:
            raise ApiError('invalid_request', str(e), {'errors': e.errors})
    if gen is None and args.job:
        d_ = (_rjson(Path(args.job) / 'job.json') or {}).get('design', {})
        gen = d_.get('generated')
    if gen is None and opts is None:
        raise ValueError('launch layout api %s needs the generated design directory (or --job / --options)' % c)
    if args.job and not args.cell:
        args.cell = (_rjson(Path(args.job) / 'job.json') or {}).get('cell') or args.cell
    if args.job and not args.template:
        args.template = ((_rjson(Path(args.job) / 'job.json') or {}).get('design') or {}).get('template')
    if args.job and not args.workdir:
        args.workdir = str(Path(args.job).resolve().parents[1])
    if args.job and not args.flux_rev:
        args.flux_rev = ((_rjson(Path(args.job) / 'job.json') or {}).get('design') or {}).get('flux_rev')
    if args.job and not args.interface:
        args.interface = ((_rjson(Path(args.job) / 'job.json') or {}).get('design') or {}).get('interface')
    s = session(gen, args.template, args.pdk, args.workdir, args.cell, cache_dir=args.flux_cache, flux_rev=args.flux_rev,
                annotate_backend=getattr(args, 'annotate_backend', None), options=opts, interface=args.interface)
    ov = _overrides(args)
    nets = args.nets.split(',') if args.nets else None
    cache = not args.no_cache
    job = args.job
    if c in ('verify', 'parasitics', 'suggest', 'annotate', 'postsim') and not job:
        b = s.build(ov, cache=True)
        job = b.get('dir')
        if not job:
            return b
    if c == 'params':
        return s.params(args.tunable_only, ov, probe=getattr(args, 'probe', False))
    if c == 'plan':
        return s.plan(ov)
    if c == 'build':
        return s.build(ov, args.lib, cache)
    if c == 'verify':
        return s.verify(job, args.checks.split(',') if args.checks else None, cache, getattr(args, 'lvs_scope', None) or 'all')
    if c == 'parasitics':
        return s.parasitics(job, nets)
    if c == 'suggest':
        return s.suggest(job)
    if c == 'annotate':
        return s.annotate(job, nets)
    if c == 'presim':
        return dict(s.presim(args.timeout), schema='vco.layout.sim.v1')
    if c == 'postsim':
        return dict(s.postsim(job, args.timeout, cache), schema='vco.layout.sim.v1')
    if c == 'evaluate':
        return s.evaluate(ov, args.metrics.split(',') if args.metrics else None, cache, args.timeout)
    if c == 'modules':
        return s.modules(args.tunable_only, ov or None, probe=not getattr(args, 'no_probe', False))
    if c == 'module-evaluate':
        if not getattr(args, 'module', None):
            raise ValueError('launch layout api module-evaluate needs --module gm|array|source')
        return s.module_evaluate(args.module, ov, args.metrics.split(',') if args.metrics else None, cache=cache)
    if c == 'job':
        return s.load_job(job) if job else s.load_job(s.job_dir(s.plan(ov)['key']))
    raise ValueError(c)


def exit_status(res):
    """'ok' for the CLI exit code: evaluate/verify/plan are 'ok' when the flow ran (quality results inside)."""
    st = res.get('status')
    return 'ok' if st in ('ok', 'built', 'verified', 'measured') else st
