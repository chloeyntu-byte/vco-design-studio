"""PDK registry and binding capability validator (docs/NEW_PDK.md).

The set of PDKs the system accepts is the set of installed bindings, not a fixed table. A binding
(``vco.binding.v1``) is found in

1. the directories of ``$VCO_BINDINGS_PATH`` (``os.pathsep`` separated),
2. the site profile's ``binding_dirs`` (``config/site.json`` or ``$VCO_SITE``; relative to the repository),
3. the program's ``data/pdk_bindings/``,

in that order: a PDK id found first wins (a site binding can replace a shipped one; the shadowed file is reported).
A binding states its registration in an optional ``pdk`` block::

    "pdk": {"id": "my_pdk", "aliases": ["My PDK 180"], "node_nm": 180, "vdd_default": 1.8}

Without the block the id comes from ``fabrication.pdk``, the shipped catalog (data/pdk_bindings/index.json) or the
file name (reported as a warning by ``launch pdk check``). Supply values are top-level binding fields
(``vdd_nominal``, ``vdd_max``, optional ``vdd_min``, ``vdd_step``, ``vdd_design``, ``bank_logic_vdd``); ``supply()``
derives everything the flow needs from them.

``check(binding)`` is the capability validator behind ``launch pdk check``: per capability ``ok`` / ``missing`` /
``warning`` / ``n/a`` with what to fill. ``require(binding, purposes)`` raises ``BindingIncomplete`` with the same
text; generation and the native export call it before they start (instead of failing deep inside).
"""
from __future__ import annotations

import copy
import functools
import hashlib
import json
import os
import re
from pathlib import Path

from .common import ROOT, read_json, write_json

BINDING_SCHEMA = 'vco.binding.v1'
REPORT_SCHEMA = 'vco.pdk-check.v1'
REGISTRY_SCHEMA = 'vco.pdk-registry.v1'
IDS_SCHEMA = 'ic.pdk_ids.v1'
CORE_DIR = ROOT / 'data' / 'pdk_bindings'
ID_RE = re.compile(r'^[a-z][a-z0-9_]*$')
VDD_STEP_DEFAULT = 0.05

# purposes a capability is needed for (launch pdk check --purpose; require(binding, purposes))
PURPOSES = {
    'register': 'accepted as a spec / project PDK (registry id, supply)',
    'netlist': 'Spectre netlist and design graph of every structure (device roles, readable model files)',
    'simulate': 'Spectre simulation: the model files define device models (a placeholder include is not enough)',
    'fabrication': 'manufacturable graph: PDK grid, PDK fixed capacitors, DECAP, resistor geometry fit',
    'mom': 'MOM capacitor arrays (capacitor array = mom, the design-flow default) and MOM DECAP / fixed caps',
    'tail_r': 'switched tail-resistor array of the self-biased cores (tail_r)',
    'native': 'native Virtuoso schematic export (OA masters, workspace, runtime profile)',
    'cdl': 'LVS source netlist (CDL) of every device role',
    'lvs': 'Calibre LVS of the exported schematic',
}
DEVICE_ROLES = ('nmos', 'pmos', 'cap', 'res', 'ind')
MOS_KEYS = ('l', 'w', 'nf', 'm')


class BindingIncomplete(ValueError):
    """A binding lacks a capability the requested operation needs (message: what to fill, see launch pdk check)."""

    def __init__(self, message, report=None):
        super().__init__(message)
        self.report = report


# ------------------------------------------------------------------------------------------------ registry
def _norm(value):
    return ' '.join(str(value).strip().lower().split())


def _fuzzy(value):
    return str(value).lower().replace('nm', '').replace('_', '').replace('-', '').replace(' ', '')


USER_DIR = Path(os.environ.get('VCO_USER_BINDINGS') or '~/.vco-design-studio/bindings').expanduser()


def binding_dirs():
    """[(directory, source)] searched in order: $VCO_BINDINGS_PATH, site binding_dirs, the private overlay root's
    data/pdk_bindings (vco_studio.kernel.overlay), the user binding folder (~/.vco-design-studio/bindings or
    $VCO_USER_BINDINGS: PDKs created from a work library), data/pdk_bindings."""
    from . import site
    out = []
    for part in (os.environ.get('VCO_BINDINGS_PATH') or '').split(os.pathsep):
        if part.strip():
            out.append((Path(part.strip()).expanduser(), 'env'))
    for d in site.load().get('binding_dirs') or []:
        p = site.resolve(d)
        out.append((p if p.is_absolute() else ROOT / p, 'site'))
    from . import overlay
    r = overlay.root()
    if r is not None:
        out.append((r / 'data' / 'pdk_bindings', 'private'))
    out.append((USER_DIR, 'user'))
    out.append((CORE_DIR, 'core'))
    seen, uniq = set(), []
    for p, src in out:
        key = str(p.resolve()) if p.exists() else str(p)
        if key not in seen:
            seen.add(key)
            uniq.append((p, src))
    return uniq


def _core_catalog():
    f = CORE_DIR / 'index.json'
    try:
        rows = read_json(f).get('bindings') or []
    except (OSError, ValueError):
        rows = []
    return {Path(r['file']).name: r for r in rows if r.get('file') and r.get('pdk')}


def catalog_rows():
    """Rows of the binding catalogs (vco.binding-catalog.v1 ``bindings``): data/pdk_bindings/index.json, then the
    private overlay root's data/pdk_bindings/index.json; ``file`` resolved to an absolute path (site.resolve)."""
    from . import overlay, site
    rows = []
    for f in [CORE_DIR / 'index.json'] + [d / 'index.json' for d in overlay.dirs('data/pdk_bindings')[1:]]:
        try:
            data = read_json(f) or {}
        except (OSError, ValueError):
            continue
        for b in data.get('bindings') or []:
            b = dict(b)
            if b.get('file') and not Path(b['file']).is_absolute():
                p = site.resolve(b['file'])
                b['file'] = str((p if p.is_absolute() else ROOT / p).resolve())
            rows.append(b)
    return rows


def binding_pdk_id(data, path=None, catalog=None):
    """(id, how): the registry id a binding declares (pdk.id), else fabrication.pdk, else the shipped catalog entry,
    else the file name. ``how`` is 'declared' | 'fabrication' | 'catalog' | 'file_name'."""
    meta = data.get('pdk') if isinstance(data.get('pdk'), dict) else {}
    if meta.get('id'):
        return str(meta['id']), 'declared'
    fab = data.get('fabrication') if isinstance(data.get('fabrication'), dict) else {}
    if fab.get('pdk'):
        return str(fab['pdk']), 'fabrication'
    if path is not None:
        row = (catalog if catalog is not None else _core_catalog()).get(Path(path).name)
        if row and Path(path).resolve().parent == CORE_DIR.resolve():
            return row['pdk'], 'catalog'
        stem = re.sub(r'[^a-z0-9_]', '_', Path(path).stem.lower())
        return stem, 'file_name'
    return None, None


def _entry(path, data, source, catalog):
    pid, how = binding_pdk_id(data, path, catalog)
    meta = data.get('pdk') if isinstance(data.get('pdk'), dict) else {}
    sup = supply(data)
    return {'id': pid, 'id_source': how, 'file': str(path), 'source': source,
            'aliases': sorted({str(a) for a in (meta.get('aliases') or [])}),
            'node_nm': meta.get('node_nm'), 'foundry': meta.get('foundry'), 'name': data.get('name'),
            'vdd_default': sup['default'], 'vdd_nominal': sup['nominal'], 'vdd_max': sup['max'],
            'status': data.get('status'), 'note': meta.get('note')}


@functools.lru_cache(maxsize=4)
def _registry(key):
    catalog = _core_catalog()
    pdks, shadowed, errors, dirs = {}, [], [], []
    for d, source in binding_dirs():
        dirs.append({'path': str(d), 'source': source, 'exists': d.is_dir()})
        if not d.is_dir():
            continue
        for f in sorted(d.glob('*.json')):
            if f.name == 'index.json':
                continue
            try:
                data = read_json(f)
            except (OSError, ValueError) as exc:
                errors.append({'file': str(f), 'error': str(exc)[:200]})
                continue
            if not isinstance(data, dict) or data.get('schema') != BINDING_SCHEMA:
                continue                      # role fragments and other files
            e = _entry(f, data, source, catalog)
            if not e['id'] or not ID_RE.match(e['id']):
                errors.append({'file': str(f), 'error': 'pdk id %r is not [a-z][a-z0-9_]* (set pdk.id)' % e['id']})
                continue
            if e['id'] in pdks:
                shadowed.append({'id': e['id'], 'file': str(f), 'source': source, 'by': pdks[e['id']]['file']})
                continue
            e['aliases'] = sorted(set(e['aliases']))
            pdks[e['id']] = e
    warnings = []
    from . import site
    if site.load().get('bindings'):
        warnings.append('site key "bindings" is no longer read: put the binding files (with a pdk.id block) in a '
                        'folder listed in "binding_dirs" or $VCO_BINDINGS_PATH (docs/NEW_PDK.md)')
    return {'schema': REGISTRY_SCHEMA, 'pdks': pdks, 'shadowed': shadowed, 'errors': errors, 'dirs': dirs,
            'warnings': warnings}


def _cache_key():
    from . import site
    s = site.load()
    try:
        user_stamp = USER_DIR.stat().st_mtime_ns
    except OSError:
        user_stamp = None
    return (os.environ.get('VCO_BINDINGS_PATH') or '', json.dumps(s.get('binding_dirs') or []), s.get('_file'),
            str(USER_DIR), user_stamp)


def registry():
    """{'pdks': {id: entry}, 'shadowed': [...], 'errors': [...], 'dirs': [...]} of the installed bindings."""
    return copy.deepcopy(_registry(_cache_key()))


def reset_cache():
    _registry.cache_clear()
    _sections.cache_clear()
    _wrapper.cache_clear()
    _sha.cache_clear()


def ids():
    return tuple(sorted(_registry(_cache_key())['pdks']))


def canonical(value):
    """The registry id of a PDK name or alias (exact, case/space-insensitive), else None."""
    if value is None:
        return None
    reg = _registry(_cache_key())['pdks']
    key = _norm(value)
    if key in reg:
        return key
    for pid, e in reg.items():
        if key in {_norm(a) for a in e['aliases']} or (e.get('name') and e['name'] != 'binding' and key == _norm(e['name'])):
            return pid
    fz = _fuzzy(value)
    for pid, e in reg.items():
        if fz == _fuzzy(pid) or fz in {_fuzzy(a) for a in e['aliases']}:
            return pid
    return None


def entry(pdk):
    pid = canonical(pdk)
    return copy.deepcopy(_registry(_cache_key())['pdks'][pid]) if pid else None


def workspace_of(binding):
    """The Virtuoso workspace of a binding on this host: site ``pdk_workspaces.<pdk id>`` (the host profile) wins over
    the workspace a binding recorded when it was probed (registered bindings carry no host paths, docs/NEW_PDK.md)."""
    b = binding if isinstance(binding, dict) else {}
    pid = binding_pdk_id(b)[0]
    try:
        from . import site
        ws = (site.load().get('pdk_workspaces') or {}).get(pid) if pid else None
    except Exception:  # noqa: BLE001 - no site profile: the binding's own value
        ws = None
    if ws:
        return str(site.resolve(ws))
    return b.get('workspace') or None


def binding_file(pdk):
    """Path of the registered binding of a PDK id / alias, else None."""
    e = entry(pdk)
    return Path(e['file']) if e else None


def unknown_message(value):
    reg = _registry(_cache_key())
    return ('pdk %r is not registered (registered: %s). Register a PDK by installing its binding JSON (schema %s, '
            'with a "pdk": {"id": ...} block) in data/pdk_bindings/, a site binding_dirs directory or $VCO_BINDINGS_PATH; '
            'create one with `launch pdk onboard` and validate it with `launch pdk check` (docs/NEW_PDK.md)'
            % (value, ', '.join(sorted(reg['pdks'])) or 'none', BINDING_SCHEMA))


# ------------------------------------------------------------------------------------------------ supply
def _num(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x and x not in (float('inf'), float('-inf')) else None


def supply(binding):
    """Supply facts of a binding (docs/NEW_PDK.md "Supply"):

    nominal   vdd_nominal (core device rated supply)
    max       vdd_max (highest core supply any design step may use; default nominal)
    default   pdk.vdd_default, else nominal: the spec VDD when the spec leaves it open
    design    {min, max, step, bank_logic_v, derived}: the explicit vdd_design block, else derived from the binding
              (min = vdd_min or nominal, max = vdd_max, step = vdd_step or 0.05, bank_logic_v = bank_logic_vdd or
              nominal) -- never below the nominal unless vdd_min / vdd_design says so
    bank_logic  bank_logic_vdd, else design.bank_logic_v, else None (the core VDD)
    raise_max   highest supply a short H1 gain may raise a fixed-VDD design to: vdd_raise_max, else vdd_max
    design.levels  the supply grid: min + k * step for k = 0, 1, ... while <= max (+1e-6); the top level is the
                   last grid point not above max (1.80-1.98 V in 0.05 V steps: 1.80 ... 1.95; 1.98 is not a level)
    The design range never goes above vdd_max (vdd_design_excess, the same rule `pdk check` reports as missing): a
    vdd_design.max above it is clipped to vdd_max here, recorded as design['clipped'] = {'declared', 'limit'}.
    PVT conditions apply their supply offsets around a design level; they are test conditions, not design levels.
    """

    b = binding if isinstance(binding, dict) else {}
    meta = b.get('pdk') if isinstance(b.get('pdk'), dict) else {}
    nominal = _num(b.get('vdd_nominal'))
    vmax = _num(b.get('vdd_max'))
    default = _num(meta.get('vdd_default')) or nominal
    d = b.get('vdd_design')
    design = None
    if isinstance(d, dict) and _num(d.get('min')) and _num(d.get('max')):
        design = {'min': float(d['min']), 'max': float(d['max']), 'step': _num(d.get('step')) or VDD_STEP_DEFAULT,
                  'bank_logic_v': _num(d.get('bank_logic_v')), 'derived': False}
        over = vdd_design_excess(b)
        if over:
            design['max'] = over['limit']
            design['clipped'] = over
    elif nominal:
        top = vmax if vmax and vmax >= nominal else nominal
        design = {'min': _num(b.get('vdd_min')) or nominal, 'max': top, 'step': _num(b.get('vdd_step')) or VDD_STEP_DEFAULT,
                  'bank_logic_v': _num(b.get('bank_logic_vdd')) or nominal, 'derived': True}
    bank = _num(b.get('bank_logic_vdd')) or (design or {}).get('bank_logic_v')
    # PVT / supply-raise cap: vdd_raise_max when the binding states it, else vdd_max
    raise_max = _num(b.get('vdd_raise_max')) or vmax or (design or {}).get('max')
    if design:
        design['levels'] = levels(design)
    return {'nominal': nominal, 'max': vmax, 'default': default, 'design': design, 'bank_logic': bank,
            'raise_max': raise_max}


def vdd_design_excess(binding):
    """The one supply-range rule of registration and generation: a free-VDD design level never exceeds the binding's
    vdd_max. Returns {'declared', 'limit'} when vdd_design.max is above vdd_max (registration: missing; generation: the
    grid is clipped to vdd_max), else None."""
    b = binding if isinstance(binding, dict) else {}
    d = b.get('vdd_design') if isinstance(b.get('vdd_design'), dict) else {}
    hi, vmax = _num(d.get('max')), _num(b.get('vdd_max'))
    if hi and vmax and hi > vmax + 1e-9:
        return {'declared': float(hi), 'limit': float(vmax)}
    return None


# PDKs whose Passive magnetic fit (Flux technology + fmp model pack) is calibrated; a binding states it explicitly
# with "magnetics": {"fit_calibrated": true, "flux_technology": "<id>"}
FIT_CALIBRATED = ()   # PDK ids whose magnetic fit is calibrated without a binding declaration (none shipped)


def fit_calibration(binding):
    """(calibrated, reason): is the fmp magnetic schematic_fit valid on this binding's PDK?"""
    b = binding if isinstance(binding, dict) else {}
    mag = b.get('magnetics') if isinstance(b.get('magnetics'), dict) else {}
    if 'fit_calibrated' in mag:
        ok = bool(mag['fit_calibrated'])
        return ok, ('' if ok else 'the binding declares magnetics.fit_calibrated false')
    pid, how = binding_pdk_id(b)
    if pid in FIT_CALIBRATED and how in ('declared', 'fabrication', 'catalog'):
        return True, ''
    return False, ('no magnetic fit calibration for PDK %s (binding magnetics.fit_calibrated not declared)' % pid)


def levels(design, vmax=None):
    """Supply grid of a design range {min, max, step}: min + k*step up to max (and vmax), ascending; the top level
    is the last grid point not above max (docs/NEW_PDK.md "Supply"); every level lies within [min, max]."""
    import math
    lo, hi, st = float(design['min']), float(design['max']), float(design.get('step') or VDD_STEP_DEFAULT)
    if vmax is not None:
        hi = min(hi, float(vmax))
    n = int(math.floor((hi - lo) / st + 1e-6))
    out = []
    for i in range(n + 1):
        # 0.1 mV display rounding never leaves the range: each level is clamped into [min, max] after rounding, so a
        # quantized level cannot exceed the binding's limit (or fall below the declared minimum)
        v = min(max(round(lo + i * st, 4), lo), hi)
        if not out or v > out[-1]:
            out.append(v)
    return out


def default_vdd(pdk):
    """Spec start VDD of a registered PDK (pdk.vdd_default, else vdd_nominal), else None."""
    e = entry(pdk)
    return e['vdd_default'] if e else None


# ------------------------------------------------------------------------------------------------ validator
@functools.lru_cache(maxsize=64)
def _sections(path, size, mtime):
    names = set()
    with open(path, 'r', errors='replace') as f:
        for line in f:
            m = re.match(r'\s*\.?section\s+([A-Za-z0-9_.-]+)', line, re.I)
            if m:
                names.add(m.group(1))
    return frozenset(names)


@functools.lru_cache(maxsize=64)
def _sha(path, size, mtime):
    import hashlib
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def file_sha256(path):
    """SHA-256 of a file, cached by (path, size, mtime)."""
    p = Path(path)
    st = p.stat()
    return _sha(str(p.resolve()), st.st_size, st.st_mtime_ns)


_INCLUDE_SECTION = re.compile(r'^\s*\.?(?:include|lib)\s+["\']?([^"\'\s]+)["\']?\s+section\s*=\s*([A-Za-z0-9_.-]+)',
                              re.I)


def _strip_comments(text):
    text = re.sub(r'/\*.*?\*/', '', text, flags=re.S)
    return [line for line in text.splitlines() if not re.match(r'\s*(?://|\*|\$|;)', line)]


@functools.lru_cache(maxsize=64)
def _wrapper(path, size, mtime):
    """((included file, section), ...) of the active ``include "file" section=NAME`` lines of an entry file whose
    included file exists (relative paths from the entry file's folder, as Spectre resolves them)."""
    with open(path, 'r', errors='replace') as f:
        lines = _strip_comments(f.read())
    out = []
    for line in lines:
        m = _INCLUDE_SECTION.match(line)
        if not m:
            continue
        target = Path(m.group(1)).expanduser()
        target = target if target.is_absolute() else Path(path).parent / target
        try:
            if target.is_file():
                out.append((str(target.resolve()), m.group(2)))
        except OSError:
            continue
    return tuple(dict.fromkeys(out))


def wrapper_includes(path):
    """[(included file, section)] of an entry (wrapper) file that defines no section itself and only includes
    sectioned model files (``include "deck.scs" section=tt``); [] for a sectioned deck or a plain file."""
    p = Path(path)
    st = p.stat()
    key = str(p.resolve()), st.st_size, st.st_mtime_ns
    if _sections(*key):
        return []
    return list(_wrapper(*key))


NOMINAL_SECTIONS = ('tt', 'typical', 'typ', 'nom', 'nominal', 'tm', 'mos_tt')


def nominal_section(sections):
    """The nominal (typical) section of a set of section names: tt, then a name with a tt token (tt_lib,
    rf_tt), then typical / nom / nominal, else None."""
    names = sorted(sections, key=lambda s: (len(s), s))
    for want in NOMINAL_SECTIONS:
        hit = next((x for x in names if x.lower() == want), None)
        if hit:
            return hit
    hit = next((x for x in names if re.search(r'(?:^|[_-])tt(?:$|[_-])', x, re.I)), None)
    if hit:
        return hit
    return next((x for x in names if re.search(r'(?:^|[_-])(?:typ|typical|nom|nominal)(?:$|[_-])', x, re.I)), None)


def model_sections(path):
    """Sections a model file offers: the sections it defines, else (an entry file that only includes sectioned
    files) the sections it references."""
    p = Path(path)
    st = p.stat()
    key = str(p.resolve()), st.st_size, st.st_mtime_ns
    own = _sections(*key)
    if own:
        return own
    return frozenset(section for _, section in _wrapper(*key))


def _resolve_model_path(path):
    """Model include path as the generator resolves it (site.resolve: @tokens of the site path_map such as @repo/,
    pack: / core: references, legacy prefixes); a relative path is taken from the repository root."""
    from .site import resolve
    try:
        p = Path(str(resolve(str(path))))
    except ValueError:
        p = Path(str(path))
    return p if p.is_absolute() else ROOT / p


MODEL_STMT = re.compile(r'^\s*(?:model|subckt|inline\s+subckt|section|include|ahdl_include|library)\b', re.I)


@functools.lru_cache(maxsize=64)
def _defines_models(path, size, mtime):
    with open(path, 'r', errors='replace') as f:
        return any(MODEL_STMT.match(line) for line in f)


def model_statements(path):
    """True when a model file has at least one model / subckt / section / include statement (a comment-only
    placeholder has none)."""
    p = Path(path)
    st = p.stat()
    return _defines_models(str(p.resolve()), st.st_size, st.st_mtime_ns)


def _item(out, cap, purposes, status, detail, fill=''):
    out.append({'capability': cap, 'purposes': list(purposes), 'status': status, 'detail': detail, 'fill': fill})


def _role_params(b):
    return b.get('netlist_parameter_map') or b.get('parameter_map') or {}


def _is_ideal_res(b):
    return (b.get('library') == 'analogLib') or b.get('model') in ('resistor', None)


def check(binding, path=None, purposes=None, used_roles=None):
    """Capability report (schema vco.pdk-check.v1) of a binding dict or file: one item per capability with
    status ok | missing | warning | n/a, the purposes it serves and what to fill. ``purposes`` limits the verdict
    (default: every purpose); ``used_roles`` limits the role checks to the roles a design uses."""
    if not isinstance(binding, dict):
        path = Path(binding)
        binding = read_json(path)
    b = binding
    items = []
    # ---- registration
    if b.get('schema') != BINDING_SCHEMA:
        _item(items, 'schema', ['register'], 'missing', 'schema is %r' % b.get('schema'), 'set "schema": "%s"' % BINDING_SCHEMA)
    pid, how = binding_pdk_id(b, path)
    if how == 'declared' and ID_RE.match(pid or ''):
        _item(items, 'pdk.id', ['register'], 'ok', pid)
    elif pid and ID_RE.match(pid):
        _item(items, 'pdk.id', ['register'], 'warning', '%s (from %s)' % (pid, how),
              'declare "pdk": {"id": "%s", "aliases": [...], "node_nm": N}' % pid)
    else:
        _item(items, 'pdk.id', ['register'], 'missing', 'no usable id (%r)' % pid,
              'declare "pdk": {"id": "<lowercase id>", "aliases": [...], "node_nm": N}')
    meta = b.get('pdk') if isinstance(b.get('pdk'), dict) else {}
    _item(items, 'pdk.node_nm', ['register'], 'ok' if meta.get('node_nm') else 'warning',
          meta.get('node_nm') or 'not declared', '' if meta.get('node_nm') else 'pdk.node_nm (informational, e.g. 65 / 180)')
    sup = supply(b)
    if sup['nominal']:
        _item(items, 'supply.vdd_nominal', ['register'], 'ok', sup['nominal'])
    else:
        _item(items, 'supply.vdd_nominal', ['register'], 'missing', 'not declared',
              'vdd_nominal: core device rated supply (V); the spec default and the design supply grid derive from it')
    if sup['max'] and sup['nominal'] and sup['max'] >= sup['nominal']:
        _item(items, 'supply.vdd_max', ['register'], 'ok', sup['max'])
    else:
        _item(items, 'supply.vdd_max', ['register'], 'missing' if not sup['max'] else 'warning',
              'vdd_max %r (nominal %r)' % (sup['max'], sup['nominal']),
              'vdd_max >= vdd_nominal: the highest core supply (typically nominal +10 %)')
    dz = sup['design']
    over = vdd_design_excess(b)
    if over:
        _item(items, 'supply.vdd_design', ['register'], 'missing',
              'vdd_design.max %s V is above vdd_max %s V (free-VDD levels are clipped to vdd_max)' % (over['declared'], over['limit']),
              'vdd_design.max <= vdd_max; PVT supply offsets are separate test conditions')
    elif dz:
        _item(items, 'supply.vdd_design', ['register'], 'ok',
              'levels %s..%s V step %s (range %s..%s)%s; raise cap %s V' % (
                  dz['levels'][0], dz['levels'][-1], dz['step'], dz['min'], dz['max'],
                  ' derived from vdd_nominal / vdd_max' if dz['derived'] else '', sup['raise_max']))
    else:
        _item(items, 'supply.vdd_design', ['register'], 'missing', 'no supply levels', 'vdd_nominal and vdd_max (or a vdd_design block)')
    _item(items, 'supply.bank_logic_vdd', ['register'], 'ok' if b.get('bank_logic_vdd') or (dz and not dz['derived'] and dz.get('bank_logic_v')) else 'warning',
          sup['bank_logic'] if sup['bank_logic'] else 'not declared: bank logic at the core VDD',
          '' if b.get('bank_logic_vdd') else 'bank_logic_vdd: logic level of the bank switch drivers (the thin-oxide device rating)')
    # ---- device roles
    from . import modules
    # global roles and the per-module devices (module_roles, as 'slot@module'; derived 'role@module' entries of a
    # generated design are in roles)
    roles = dict(b.get('roles') or {})
    module_keys = {k for k, _e in modules.entries(b) if '@' in k and k not in roles}
    roles.update({k: e for k, e in modules.entries(b) if k in module_keys})
    ideal = b.get('ideal_roles') or {}
    want = sorted(set(used_roles) if used_roles is not None else set(DEVICE_ROLES) | module_keys)
    for role in want:
        r = roles.get(role)
        kind = modules.base_role(role)
        if r is None:
            if role == 'ind' or role in ideal:
                _item(items, 'roles.%s' % role, ['netlist'], 'ok', 'ideal (%s)' % (ideal.get(role) or {'library': 'analogLib'}).get('library', 'analogLib'))
                continue
            _item(items, 'roles.%s' % role, ['netlist'], 'missing', 'role not bound',
                  'roles.%s {model, netlist_terminal_order, netlist_parameter_map, limits}' % role)
            continue
        miss = []
        if not r.get('model'):
            miss.append('model')
        pm = _role_params(r)
        extra = r.get('extra_terminals') or {}
        if extra and not r.get('extra_confirmed'):
            miss.append('confirmation of the unmapped terminals %s (or a 4-terminal device)'
                        % ', '.join(v.get('pin', k) for k, v in sorted(extra.items())))
        if kind in ('nmos', 'pmos'):
            fin = r.get('fin') if isinstance(r.get('fin'), dict) else None
            finned = bool(fin and fin.get('w_per_fin') and fin.get('canonical', 'nfin') in pm)
            miss += ['netlist_parameter_map.%s' % k for k in MOS_KEYS if k not in pm and not (k == 'w' and 'total_w' in pm)
                     and not (k == 'w' and finned)]
            if fin and not finned:
                miss.append('fin.w_per_fin + netlist_parameter_map.%s (FinFET: fins and fingers are separate)'
                            % fin.get('canonical', 'nfin'))
            if not r.get('netlist_terminal_order'):
                _item(items, 'roles.%s.terminal_order' % role, ['netlist'], 'warning', 'no netlist_terminal_order: '
                      'the graph terminal order d g s b is netlisted', 'netlist_terminal_order (CDF Spectre termOrder)')
        elif kind == 'cap':
            if not ('c' in pm or ('l' in pm and ('w' in pm or 'nf' in pm)) or {'nv', 'nh'} <= set(pm)):
                miss.append('netlist_parameter_map c | l+w | l+nf (capacitance or geometry)')
        elif kind == 'res':
            if not ('r' in pm or {'l', 'w'} <= set(pm)):
                miss.append('netlist_parameter_map r | l+w')
        if miss:
            _item(items, 'roles.%s' % role, ['netlist'], 'missing', '%s: missing %s' % (r.get('model'), ', '.join(miss)),
                  'complete roles.%s (launch pdk onboard reads them from the CDF)' % role)
        else:
            _item(items, 'roles.%s' % role, ['netlist'], 'ok', r.get('model'))
        if kind in ('nmos', 'pmos', 'cap', 'res') and not (r.get('limits') or (b.get('limits') or {}).get(kind)):
            _item(items, 'limits.%s' % role, ['netlist'], 'warning', 'no model-domain limits',
                  'roles.%s.limits {l: [min,max], w: [...], nf: [...]} from the model file domain' % role)
    # bank switch device
    if 'nmos' in roles:
        sw = b.get('bank_switch')
        if sw:
            p = _resolve_model_path(sw.get('include', ''))
            st = 'ok' if sw.get('model') and p.is_file() else 'missing'
            _item(items, 'switch.bank', ['netlist'], st, 'bank_switch %s (%s)' % (sw.get('model'), sw.get('include')),
                  '' if st == 'ok' else 'bank_switch {model, include} with an existing model file, or drop the block (RF NMOS switch)')
        else:
            _item(items, 'switch.bank', ['netlist'], 'ok', 'RF NMOS of roles.nmos (no low-Vt bank_switch declared)')
    # ---- pre-layout model options (optional: a binding without them has no row)
    from . import prelayout
    if prelayout.available(b):
        p = prelayout.path(b)
        _item(items, 'models.pre_layout', ['netlist'], 'ok' if p.is_file() else 'missing', '%s (%s)' % (
              prelayout.KEY, b[prelayout.KEY]['include']), '' if p.is_file() else
              '%s {include} with an existing model file, or drop the block (docs/NEW_PDK.md)' % prelayout.KEY)
    # ---- model files
    incs = b.get('model_includes') or []
    if not incs:
        _item(items, 'models.includes', ['netlist'], 'missing', 'no model_includes', 'model_includes [{path, section}] of the PDK Spectre models')
    files = {}
    for inc in incs:
        files.setdefault(str(inc.get('path')), []).append(inc.get('section'))
    for f, secs in files.items():
        p = _resolve_model_path(f)
        if not p.is_file():
            _item(items, 'models.file', ['netlist'], 'missing', f, 'model file not readable on this host: fix the path (paths are for loading only, docs/NEW_PDK.md "Model identity")')
            continue
        try:
            have = model_sections(p)
        except OSError as exc:
            _item(items, 'models.file', ['netlist'], 'missing', '%s: %s' % (f, exc), 'readable model file')
            continue
        _item(items, 'models.file', ['netlist'], 'ok', '%s readable' % p.name)
        try:
            real = model_statements(p)
        except OSError:
            real = False
        _item(items, 'models.content', ['simulate'], 'ok' if real else 'missing',
              '%s: %s' % (p.name, 'defines models' if real else 'readable, but defines no device models (placeholder)'),
              '' if real else 'model_includes of the PDK Spectre models (the placeholder only allows netlist generation)')
        bad = sorted({s for s in secs if s and s not in have})
        if bad:
            _item(items, 'models.sections', ['netlist'], 'missing', '%s: sections not in file: %s' % (p.name, ', '.join(bad)),
                  'use sections the file defines (%s ...)' % ', '.join(sorted(have)[:8]))
        else:
            _item(items, 'models.sections', ['netlist'], 'ok', '%s: %d section(s)' % (p.name, len([s for s in secs if s])))
    # ---- fabrication
    fab = b.get('fabrication') if isinstance(b.get('fabrication'), dict) else None
    nat = b.get('native_capacitor') if isinstance(b.get('native_capacitor'), dict) else None
    if fab:
        grid = fab.get('grid') or {}
        gm = [r for r in ('nmos', 'pmos', 'cap', 'res') if r in roles and r not in grid]
        _item(items, 'fabrication.grid', ['fabrication'], 'missing' if gm else 'ok',
              'no grid for %s' % ', '.join(gm) if gm else 'grid for %s' % ', '.join(sorted(grid)),
              'fabrication.grid.<role>.<param> {grid, range} from the CDF callbacks' if gm else '')
        fc = fab.get('fixed_cap') or {}
        okfc = fc.get('model') and fc.get('models') and fc.get('range')
        _item(items, 'fabrication.fixed_cap', ['fabrication'], 'ok' if okfc else 'missing',
              fc.get('model') or 'not declared', '' if okfc else 'fabrication.fixed_cap {role, model, grid, range, layer, models{mimflag: {a,b,c,d}}}')
        dd = fab.get('decap_default')
        _item(items, 'fabrication.decap', ['fabrication'], 'ok' if dd else 'warning',
              dd or 'default 8 x MIM 20 x 20 um', '' if dd else 'fabrication.decap_default {lt_um, wt_um, count, mimflag}')
    else:
        for cap in ('fabrication.grid', 'fabrication.fixed_cap', 'fabrication.decap'):
            _item(items, cap, ['fabrication'], 'missing', 'binding has no fabrication section: geometry not snapped, fixed caps ideal, no DECAP (not an LVS source)',
                  'fabrication {pdk, grid, rails, fixed_cap, decap_default[, mom]} (docs/NEW_PDK.md "Fabrication")')
    mom = (fab or {}).get('mom')
    if mom and mom.get('role') in roles:
        _item(items, 'fabrication.mom', ['mom'], 'ok', '%s (role %s)' % (mom.get('model'), mom.get('role')))
    elif (fab or {}).get('mom_fallback') == 'mim' and (fab or {}).get('fixed_cap'):
        _item(items, 'fabrication.mom', ['mom'], 'warning', 'no MOM device: fabrication.mom_fallback = mim builds every '
              'MOM request (arrays, fixed caps, DECAP) with the PDK MIM %s, recorded in the receipt'
              % (fab.get('fixed_cap') or {}).get('model'), 'fabrication.mom when the PDK has a MOM device')
    elif nat and nat.get('array') == 'mom':
        _item(items, 'fabrication.mom', ['mom'], 'warning', 'native MOM bank capacitor only (native_capacitor): arrays are MOM, '
              'fixed caps and DECAP need fabrication.mom', 'fabrication.mom for MOM fixed capacitors and the MOM DECAP')
    else:
        _item(items, 'fabrication.mom', ['mom'], 'missing', 'no MOM device: capacitor arrays / DECAP stay MIM or ideal',
              'fabrication.mom {role, model, w, s, stm, spm, n_range, bank_unit_nh} and roles.<role> of the MOM cell')
    res = roles.get('res') or {}
    if res and ('r' in _role_params(res) or res.get('resistance_model')):
        _item(items, 'resistor.fit', ['fabrication'], 'ok', 'r parameter' if 'r' in _role_params(res) else 'resistance_model')
    else:
        _item(items, 'resistor.fit', ['fabrication'], 'missing', 'roles.res has neither an r parameter nor a resistance_model',
              'roles.res.resistance_model {sheet_ohm, end_ohm_m, dw_m, dl_m, grid_m, squares}')
    tail = roles.get('res_tail')
    if tail and tail.get('model'):
        _item(items, 'resistor.tail', ['tail_r'], 'ok', 'res_tail %s' % tail['model'])
    elif res and not _is_ideal_res(res):
        _item(items, 'resistor.tail', ['tail_r'], 'warning', 'no res_tail: the tail array uses roles.res %s' % res.get('model'),
              'roles.res_tail: a low-sheet PDK resistor for the few-ohm tail units')
    elif res:
        _item(items, 'resistor.tail', ['tail_r'], 'warning', 'no PDK resistor: a tail array is the ideal analogLib resistor '
              '(simulation only; generation records the notice, the array is not manufacturable)',
              'roles.res_tail (or a PDK roles.res) with model, netlist map and resistance_model')
    else:
        _item(items, 'resistor.tail', ['tail_r'], 'missing', 'no resistor role at all',
              'roles.res_tail or roles.res with model, netlist map and resistance_model')
    # ---- native export
    nm = [r for r in want if r in roles and not (roles[r].get('library') and roles[r].get('cell'))]
    _item(items, 'native.masters', ['native'], 'missing' if nm else 'ok',
          'no library/cell for %s' % ', '.join(nm) if nm else 'library/cell/view for %s' % ', '.join(r for r in want if r in roles),
          'roles.<role>.library / cell / view / terminals / parameter_map (launch pdk onboard --workspace)' if nm else '')
    ws = workspace_of(b)
    cds = Path((b.get('cds_lib') if ws == b.get('workspace') else None) or (Path(ws) / 'cds.lib' if ws else ''))
    okw = bool(ws) and cds.is_file()
    _item(items, 'native.workspace', ['native'], 'ok' if okw else 'missing', str(cds) if ws else 'no workspace',
          '' if okw else 'site pdk_workspaces.<pdk> (or the binding workspace / cds_lib) of a Virtuoso workspace that '
          'defines the PDK libraries')
    try:
        from .pdk import load_profile
        prof = load_profile(fallback=b.get('profile'))         # the host profile wins over a stored one
        bad = [k for k in ('virtuoso', 'ocean') if not prof.get(k) or not Path(prof[k]).is_file()]
        _item(items, 'native.profile', ['native'], 'missing' if bad else 'ok',
              '%s: %s' % (prof.get('name'), ', '.join('%s missing' % k for k in bad) or 'executables found'),
              'site native_profile / $VCO_STUDIO_NATIVE_PROFILE with virtuoso, ocean, environment_script' if bad else '')
    except Exception as exc:  # noqa: BLE001 - reported
        _item(items, 'native.profile', ['native'], 'missing', str(exc)[:200],
              'site native_profile / $VCO_STUDIO_NATIVE_PROFILE (native/profiles/*.json)')
    cap = roles.get('cap') or {}
    if cap and not fab and not nat and 'nf' in _role_params(cap) and 'w' not in _role_params(cap):
        _item(items, 'native.capacitor', ['native', 'mom'], 'warning', 'cap role %s looks like a finger MOM' % cap.get('model'),
              'native_capacitor {array: mom, mom: {...}} when the PDK has no MIM')
    ok_fit, why = fit_calibration(b)
    _item(items, 'magnetics.fit', ['native'], 'ok' if ok_fit else 'warning',
          'fmp magnetic fit calibrated' if ok_fit else why + ': native export builds no schematic_fit / config_fit '
          '(config_ideal, config_nport stay)', '' if ok_fit else 'magnetics {fit_calibrated: true, flux_technology} '
          'after a Flux technology file and an fmp calibration exist for this PDK')
    # ---- CDL / LVS
    for role in [r for r in want if r in roles]:
        if roles[role].get('library') == 'analogLib':
            continue                          # ideal analogLib element: not an LVS device
        c = roles[role].get('cdl') or {}
        okc = c.get('model') and c.get('terminal_order') and c.get('parameters') is not None
        _item(items, 'cdl.%s' % role, ['cdl', 'lvs'], 'ok' if okc else 'missing', c.get('model') or 'no cdl mapping',
              '' if okc else 'roles.%s.cdl {model, terminal_order, parameters{cdl: graph}, defaults} from the PDK auCdl / source.added' % role)
    lvs = b.get('lvs') if isinstance(b.get('lvs'), dict) else {}
    deck = lvs.get('deck')
    okd = bool(deck) and Path(deck).is_file()
    _item(items, 'lvs.deck', ['lvs'], 'ok' if okd else 'missing', deck or 'not declared',
          '' if okd else 'lvs.deck (Calibre LVS rule file) in the binding')
    return _report(b, path, pid, items, purposes)


def _repo_path(value):
    p = Path(str(value))
    if str(value).startswith('core:'):
        return ROOT / str(value)[5:]
    return p if p.is_absolute() else ROOT / p


def _report(b, path, pid, items, purposes):
    sel = list(purposes) if purposes else list(PURPOSES)
    byp = {}
    for p in PURPOSES:
        rel = [i for i in items if p in i['purposes']]
        byp[p] = ('missing' if any(i['status'] == 'missing' for i in rel) else
                  'warning' if any(i['status'] == 'warning' for i in rel) else 'ok' if rel else 'n/a')
    missing = [i for i in items if i['status'] == 'missing' and set(i['purposes']) & set(sel)]
    return {'schema': REPORT_SCHEMA, 'pdk': pid, 'file': str(path) if path else None, 'purposes_checked': sel,
            'purposes': byp, 'verdict': 'missing' if missing else 'ok', 'items': items,
            'missing': ['%s: %s -> fill: %s' % (i['capability'], i['detail'], i['fill']) for i in missing]}


def used_roles(graph):
    """Binding roles of the realized (non-ideal) devices of a design graph."""
    out = set()
    for sub in (graph.get('subcircuits') or []) + [graph]:
        for inst in sub.get('instances', []):
            if inst.get('ideal') or inst.get('role') in ('subckt', 'mutual', 'vsource', 'isource', 'nport'):
                continue
            out.add(inst.get('binding_role') or inst['role'])
    return out


def require(binding, purposes, used_roles=None, what='this operation'):
    """Raise BindingIncomplete when a capability of ``purposes`` is missing (the validator's text)."""
    rep = check(binding, purposes=purposes, used_roles=used_roles)
    if rep['verdict'] != 'ok':
        raise BindingIncomplete('PDK binding %s cannot be used for %s: %s. Run `launch pdk check <binding.json>` for the '
                                'full capability report (docs/NEW_PDK.md).' % (rep['pdk'], what, '; '.join(rep['missing'])), rep)
    return rep


def format_report(rep):
    """Human-readable table of a check report."""
    lines = ['PDK %s  %s  verdict %s' % (rep['pdk'], rep.get('file') or '', rep['verdict']),
             'purposes: ' + '  '.join('%s=%s' % (k, v) for k, v in rep['purposes'].items()), '']
    for i in rep['items']:
        lines.append('%-8s %-24s %-28s %s' % (i['status'], i['capability'], ','.join(i['purposes']), i['detail']))
        if i['fill'] and i['status'] != 'ok':
            lines.append('%8s %-24s fill: %s' % ('', '', i['fill']))
    return '\n'.join(lines)


# ------------------------------------------------------------------------------------------------ onboarding
# role fields read from the live OA master / CDF (pdk.resolve_binding); everything else in a role is engineered data
# (limits from the model domain, cdl, resistance_model, native_derived, geometry_policy, notes) and is kept
LIVE_ROLE_FIELDS = ('library', 'cell', 'view', 'model', 'terminals', 'netlist_terminal_order', 'parameter_map',
                    'netlist_parameter_map', 'netlist_defaults', 'defaults', 'provenance', 'bulk_terminal',
                    'extra_terminals', 'cdf_value')
# taken from the live CDF only when the base has none (a base seed value, e.g. the 12 kohm bias resistor, is engineered)
LIVE_ROLE_DEFAULTS = ('seed_parameters', 'limits')


def load_binding(ref, *, cds_lib=None):
    """(binding dict, path) of a binding file or a registered PDK id / alias."""
    if ref is None:
        return None, None
    path = Path(str(ref))
    if not path.is_file():
        path = binding_file(ref)
    if path is None:
        raise ValueError(unknown_message(ref))
    binding = read_json(path)
    if path.parent.resolve() == USER_DIR.resolve():
        from . import worklib
        repaired = worklib.repair_models(binding, cds_lib)
        if worklib.save_model_repair(path, binding, repaired):
            repaired = read_json(path)
        binding = repaired
    return binding, path


def relocate_models(binding, mapping):
    """Rewrite model include / bank switch paths by prefix (OLD=NEW): the same model files under another root.
    Paths are only for loading; the model identity (docs/NEW_PDK.md "Model identity") does not change."""
    out = copy.deepcopy(binding)
    pairs = sorted(mapping.items(), key=lambda kv: -len(kv[0]))

    def move(text):
        for old, new in pairs:
            o = old.rstrip('/')
            if text == o or text.startswith(o + '/'):
                return new.rstrip('/') + text[len(o):]
        return text
    for inc in out.get('model_includes') or []:
        inc['path'] = move(str(inc['path']))
    sw = out.get('bank_switch')
    if isinstance(sw, dict) and sw.get('include') and Path(str(sw['include'])).is_absolute():
        sw['include'] = move(str(sw['include']))
    options = out.get('pre_layout_models')
    if isinstance(options, dict) and options.get('include') and Path(str(options['include'])).is_absolute():
        options['include'] = move(str(options['include']))
    return out


KEPT_UNRESOLVED = 'kept: probe unresolved'          # diff action: probe role unresolved, --from value kept
KEPT_EMPTY = 'kept: probe empty'                 # diff action: probe field empty, --from value kept


def _empty(value):
    return value is None or value == '' or value == [] or value == {}


def _unresolved_roles(binding):
    return {u.get('role') for u in (binding or {}).get('unresolved') or [] if isinstance(u, dict)}


def _verified_roles(binding):
    """Roles of a binding without an unresolved entry of their own (a resolved / engineered role)."""
    bad = _unresolved_roles(binding)
    return {r for r in ((binding or {}).get('roles') or {}) if r not in bad}


def merge(base, live):
    """Merge a live (CDF-resolved) binding into an existing / engineering binding. Returns (merged, diff rows).

    A probe value replaces the --from value only when the probe role is resolved and the probe value is non-empty;
    otherwise the --from value is kept and the difference is reported as a diff row {path, action, kept, probe}
    (action 'kept: probe unresolved' for an unresolved probe role, 'kept: probe empty' for an empty probe value). The probe always
    fills fields the --from role lacks. An unresolved probe role never downgrades a resolved --from role: its
    unresolved entries are reported, not copied, and status is recomputed. Engineered fields of the base
    (bank_logic_vdd, native_capacitor, fabrication, supply, limits, cdl, resistance_model, bank_switch, pdk ...) are
    kept."""
    base = base or {}
    out = copy.deepcopy(base)
    out.setdefault('schema', BINDING_SCHEMA)
    kept = []
    for k in ('workspace', 'cds_lib', 'technology', 'profile'):
        if not _empty(live.get(k)):
            out[k] = copy.deepcopy(live[k])
    if live.get('model_includes') and not base.get('model_includes'):
        out['model_includes'] = copy.deepcopy(live['model_includes'])
    out.setdefault('ideal_roles', copy.deepcopy(live.get('ideal_roles') or {}))
    verified = _verified_roles(base)
    live_bad = _unresolved_roles(live)
    roles = out.setdefault('roles', {})
    kept_roles = set()
    for role, lr in (live.get('roles') or {}).items():
        br = roles.setdefault(role, {})
        probe_ok = role not in live_bad
        if role in verified and not probe_ok:
            kept_roles.add(role)
        for k in LIVE_ROLE_FIELDS:
            if k not in lr:
                continue
            new, old = lr[k], br.get(k)
            if _empty(old):
                if not _empty(new) or k not in br:
                    br[k] = copy.deepcopy(new)          # fill a gap
                continue
            if new == old:
                continue
            if probe_ok and not _empty(new):
                br[k] = copy.deepcopy(new)
                continue
            if k == 'provenance':
                br[k] = dict(old, live_probe={'source': (new or {}).get('source'), 'workspace': live.get('workspace'),
                                              'resolved': probe_ok})
                continue
            action = KEPT_UNRESOLVED if not probe_ok else KEPT_EMPTY
            kept.append({'path': 'roles.%s.%s' % (role, k), 'action': action, 'kept': old, 'probe': new})
        for k in LIVE_ROLE_DEFAULTS:
            if lr.get(k) and not br.get(k):
                br[k] = copy.deepcopy(lr[k])
        br.setdefault('limits', {})
    # per-module devices (module_roles): a probed module slot replaces the base's entry of that slot
    for module, slots in (live.get('module_roles') or {}).items():
        for slot, entry in (slots or {}).items():
            out.setdefault('module_roles', {}).setdefault(module, {})[slot] = copy.deepcopy(entry)
    # unresolved: the base's entries for roles the probe did not touch or could not resolve either, plus the probe's
    # entries except those of a resolved --from role it would downgrade (reported, not copied)
    probed = set(live.get('roles') or {})
    unresolved = [copy.deepcopy(u) for u in base.get('unresolved') or []
                  if u.get('role') not in probed or (u.get('role') not in verified and u.get('role') in live_bad)]
    for u in live.get('unresolved') or []:
        role = u.get('role')
        if role in kept_roles:
            kept.append({'path': 'unresolved', 'action': KEPT_UNRESOLVED, 'kept': None, 'probe': u})
        elif u not in unresolved:
            unresolved.append(copy.deepcopy(u))
    out['unresolved'] = unresolved
    out['status'] = 'unresolved' if unresolved else 'resolved'
    out['identity'] = hashlib.sha256(json.dumps({k: v for k, v in out.items() if k != 'identity'},
                                                sort_keys=True, default=str).encode()).hexdigest()
    return out, diff(base, out) + kept


def diff(a, b, prefix=''):
    """[(path, before, after)] of changed leaves (roles and top level; provenance metadata summarised)."""
    rows = []
    for k in sorted(set(a) | set(b)):
        x, y = a.get(k), b.get(k)
        path = prefix + k
        if x == y:
            continue
        if k == 'provenance' or k == 'profile':
            rows.append({'path': path, 'before': '<%d keys>' % len(x or {}), 'after': '<%d keys>' % len(y or {})})
        elif isinstance(x, dict) and isinstance(y, dict) and (prefix == '' or prefix.startswith('roles.') and prefix.count('.') <= 2):
            rows += diff(x, y, path + '.')
        else:
            rows.append({'path': path, 'before': x, 'after': y})
    return rows


def onboard(out, workspace=None, base=None, roles=None, model_includes=None, profile=None, pdk_id=None,
            aliases=None, node_nm=None, model_root=None, force=False, dry_run=False):
    """`launch pdk onboard`: discover + resolve a workspace's masters (pdk.resolve_binding; needs Virtuoso), merge
    them into an existing / engineering binding, show the diff, validate, write ``out``."""
    base_data, base_path = load_binding(base) if base else ({}, None)
    live, discovered = None, None
    if workspace:
        from . import pdk as P
        sel = roles
        if isinstance(sel, (str, Path)):
            sel = read_json(sel)
        if sel is None:
            sel = {r: {k: v for k, v in b.items() if k in ('library', 'cell', 'view')}
                   for r, b in (base_data.get('roles') or {}).items() if b.get('library') and b.get('cell')}
        if not sel:
            raise ValueError('onboard --workspace needs role selections: --roles roles.json '
                             '{"nmos": {"library": L, "cell": C}, ...} or --from a binding with library/cell per role')
        # an explicit command wrapper (contract v1.5) goes in front of each Virtuoso child; the site lock is left to
        # the caller as before (docs: wrap a --workspace run with it)
        from . import site
        lock = P.site_lock() if site.load().get('command_wrapper') else None
        discovered = P.discover(workspace, profile, lock=lock)
        libs = {x['name']: {c['name'] for c in x['cells']} for x in discovered['libraries']}
        bad = ['%s: %s/%s' % (r, s.get('library'), s.get('cell')) for r, s in sel.items()
               if s.get('cell') not in libs.get(s.get('library'), ())]
        if bad:
            raise ValueError('masters not in the workspace libraries: %s (libraries: %s)' % ('; '.join(bad), ', '.join(sorted(libs))))
        incs = read_json(model_includes) if isinstance(model_includes, (str, Path)) else model_includes
        live = P.resolve_binding(workspace, sel, name=base_data.get('name') or 'binding',
                                 model_includes=incs if incs is not None else (base_data.get('model_includes') or None),
                                 profile=profile, lock=lock)
    merged, rows = merge(base_data, live) if live else (copy.deepcopy(base_data), [])
    if not merged:
        raise ValueError('nothing to onboard: give --workspace (live CDF) and/or --from (existing binding)')
    if model_root:
        before = copy.deepcopy(merged)
        merged = relocate_models(merged, model_root)
        rows += diff(before, merged)
    meta = dict(merged.get('pdk') or {})
    pid0, _ = binding_pdk_id(merged, base_path)
    meta['id'] = pdk_id or meta.get('id') or pid0
    if aliases:
        meta['aliases'] = sorted(set(meta.get('aliases') or []) | set(aliases))
    if node_nm:
        meta['node_nm'] = node_nm
    if merged.get('pdk') != meta:
        rows.append({'path': 'pdk', 'before': merged.get('pdk'), 'after': meta})
    merged['pdk'] = meta
    merged.setdefault('schema', BINDING_SCHEMA)
    if workspace or Path(out).parent.resolve() == USER_DIR.resolve():
        from .worklib import repair_models
        repaired = repair_models(merged)
        rows += diff(merged, repaired)
        merged = repaired
    rep = check(merged, path=out)
    result = {'schema': 'vco.pdk-onboard.v1', 'out': str(out), 'from': str(base_path) if base_path else None,
              'workspace': workspace, 'diff': rows, 'check': {k: rep[k] for k in ('pdk', 'verdict', 'purposes', 'missing')},
              'live_unresolved': (live or {}).get('unresolved'), 'written': False}
    if not dry_run:
        o = Path(out)
        if o.exists() and not force:
            raise FileExistsError('%s exists (use --force to replace it)' % o)
        o.parent.mkdir(parents=True, exist_ok=True)
        o.write_text(json.dumps(merged, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
        result['written'] = True
        reset_cache()
    return result


# ------------------------------------------------------------------------------------------------ CLI
def cli_register(sub):
    c = sub.add_parser('pdk', help='PDK registry and bindings: list / ids / profile / check / onboard (docs/NEW_PDK.md)',
                       description='PDK registry (bindings in $VCO_BINDINGS_PATH, site binding_dirs, data/pdk_bindings), '
                                   'the binding capability validator and onboarding of a new PDK.')
    ps = c.add_subparsers(dest='pdk_command', metavar='<pdk command>')
    ps.required = True
    ps.add_parser('list', help='registered PDKs (id, aliases, supply, binding file, source) and shadowed bindings')
    x = ps.add_parser('ids', help='table of PDK ids and aliases for other tools (ic.pdk_ids.v1; no paths)')
    x.add_argument('--out', help='JSON file to write (default: print)')
    x = ps.add_parser('profile', help='the native runtime profile of this machine (Virtuoso, environment script, runtime '
                      'folder) as `native export --profile` takes it')
    x.add_argument('--profile', help='profile JSON to start from (default: $VCO_STUDIO_NATIVE_PROFILE, else the site '
                   'native_profile, else the Virtuoso on PATH)')
    x.add_argument('--runtime-root', metavar='DIR', help='folder for the native run files instead of the one in the profile')
    x.add_argument('--out', help='JSON file to write (default: print)')
    x = ps.add_parser('check', help='capability report of a binding: per capability ok / missing / warning with what to fill')
    x.add_argument('binding', help='binding JSON file or a registered PDK id / alias')
    x.add_argument('--purpose', action='append', choices=sorted(PURPOSES),
                   help='verdict only for these purposes (repeatable; default: all). Exit 2 when one is missing')
    x.add_argument('--text', action='store_true', help='table instead of JSON')
    x = ps.add_parser('onboard', help='discover a workspace (live CDF), merge with an existing binding, show the diff, '
                      'validate and write a new binding (wrap a --workspace run with the site sim_lock_command)')
    x.add_argument('--workspace', help='Virtuoso workspace directory (cds.lib) with the PDK libraries')
    x.add_argument('--from', dest='base', help='existing / engineering binding file or registered PDK id to merge into')
    x.add_argument('--roles', help='role selections JSON {"nmos": {"library": L, "cell": C, "view": "symbol"}, ...} '
                   '(default: library/cell of the --from binding)')
    x.add_argument('--model-includes', help='JSON list [{"path": P, "section": S}] (default: those of --from)')
    x.add_argument('--model-root', action='append', default=[], metavar='OLD=NEW',
                   help='move model file paths to another root (same files on another machine)')
    x.add_argument('--profile', help='native runtime profile JSON (default: site native_profile)')
    x.add_argument('--id', dest='pdk_id', help='registry id of the new binding (pdk.id)')
    x.add_argument('--alias', action='append', default=[], help='registry alias (repeatable)')
    x.add_argument('--node-nm', type=int)
    x.add_argument('--out', required=True, help='binding JSON to write (put it in a site binding_dirs directory to register it)')
    x.add_argument('--force', action='store_true', help='replace an existing --out file')
    x.add_argument('--dry-run', action='store_true', help='show diff and check, write nothing')


def listing():
    reg = registry()
    rows = [dict(e) for _, e in sorted(reg['pdks'].items())]
    return {'schema': REGISTRY_SCHEMA, 'status': 'ok' if not reg['errors'] else 'errors', 'pdks': rows,
            'shadowed': reg['shadowed'], 'errors': reg['errors'], 'dirs': reg['dirs'], 'warnings': reg['warnings']}


def id_table():
    """The PDK ids and the names :func:`canonical` accepts for each, for other tools (schema ``ic.pdk_ids.v1``): no
    paths and no binding content."""
    rows = []
    for pid, e in sorted(registry()['pdks'].items()):
        names = set(e['aliases']) | ({e['name']} if e.get('name') and e['name'] != 'binding' else set())
        rows.append({'id': pid, 'aliases': sorted(n for n in names if _norm(n) != pid), 'node_nm': e['node_nm']})
    return {'schema': IDS_SCHEMA, 'match': 'id or alias; case, spaces, "_", "-" and "nm" are ignored', 'pdks': rows}


def runtime_profile(profile=None, runtime_root=None):
    """The native runtime profile the exports of this machine use (``pdk.load_profile``), with another run folder when
    ``runtime_root`` is given (made absolute)."""
    from .pdk import load_profile
    out = load_profile(profile)
    if runtime_root:
        out['runtime_root'] = str(Path(runtime_root).expanduser().resolve())
    return out


def cli_dispatch(args):
    if getattr(args, 'command', None) != 'pdk':
        return None
    c = args.pdk_command
    if c == 'list':
        return listing(), 0
    if c == 'ids':
        table = id_table()
        if args.out:
            write_json(args.out, table)
            return {'status': 'written', 'path': str(args.out), 'pdks': len(table['pdks'])}, 0
        return table, 0
    if c == 'profile':
        profile = runtime_profile(args.profile, args.runtime_root)
        if args.out:
            write_json(args.out, profile)
            return {'status': 'written', 'path': str(args.out)}, 0
        return profile, 0
    if c == 'check':
        data, path = load_binding(args.binding)
        rep = check(data, path=path, purposes=args.purpose)
        return (format_report(rep) if args.text else rep), (0 if rep['verdict'] == 'ok' else 2)
    if c == 'onboard':
        mapping = {}
        for m in args.model_root:
            old, sep, new = m.partition('=')
            if not sep or not old or not new:
                raise ValueError('--model-root wants OLD=NEW, got %r' % m)
            mapping[old] = new
        out = onboard(args.out, workspace=args.workspace, base=args.base, roles=args.roles,
                      model_includes=args.model_includes, profile=args.profile, pdk_id=args.pdk_id,
                      aliases=args.alias, node_nm=args.node_nm, model_root=mapping or None, force=args.force,
                      dry_run=args.dry_run)
        return out, 0
    return None
