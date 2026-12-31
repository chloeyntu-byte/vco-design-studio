"""Electrical model of each magnet in the pre-simulation (docs/PASSIVE.md "Electrical model (pre-simulation)").

Project field ``simulation.passive_model`` (``vco.passive_model.v1``)::

    "simulation": {"passive_model": {
        "schema": "vco.passive_model.v1", "base": "/abs/folder/holding/passive-models",
        "magnets": {"L_TANK": {"kind": "quick", "legs": {"mode": "estimate", "length_um": {"P": 130, "N": 130}},
                               "quick": {...}, "handoff": {...}, "em": {...}, "fit": {...}}}}}

``kind`` per magnet: ``ideal`` (the graph, as before), ``quick`` (fmp quick model of the selected geometry, legs
included), ``em`` (a single-magnet Flux EMX Touchstone imported and checked by :mod:`passive_em`), ``em_fit`` (fmp
segmented-leg fit of that Touchstone). The generator replaces the magnet's ideal members by one instance with the
same terminals (a subckt for quick / em_fit, an nport for em); SUB and every port reference go to VSS. Every leg has
one port at its end; the other contacts of a leg (bank bits, C0, gm) are ideally tied.

Identity: ``graph_hash`` and ``binding_hash`` never change. ``physical_identity`` gains ``passive_model_sha256`` in
its conditions when a magnet is not ideal (circuit.scs changes too). Without the field, or with every magnet
ideal, generation and hashes are byte-identical to before. A model record carries the per-magnet selection digest,
the realized design digest and the legs: a changed selection or legs makes it stale (shown as a 'stale' warning).
Mutually exclusive with ``simulation.passive_nport`` (a whole-Passive EM model).

The realized design (:func:`realized_design`) is the default geometry DS knows for a magnet (quick model, native
views): the structure's stock / Flux default parameters with the selected port layout, PGS / ring switches and the
topology's taps -> leg length -> Flux ``check``. DS does not size magnets (no footprint fitting): the real geometry
is set in Flux, and the hand-off package carries no geometry.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import subprocess
from pathlib import Path

from .common import ROOT, read_json, sha256

SCHEMA = 'vco.passive_model.v1'
KINDS = ('ideal', 'quick', 'em', 'em_fit')
KIND_BLOCK = {'quick': 'quick', 'em': 'em', 'em_fit': 'fit'}
LEG_MODES = ('lead', 'estimate', 'plan')
DIR = 'passive-models'
STUB_UM = 5.0            # the quick coil model's ports sit at Flux's 5-um stubs (fmp quick legs)
FLUX_LEG_MIN = 5.0       # Flux leg_length range starts at 5 um
MAIN_LEGS = {'inductor': ['P', 'N'], 'transformer': ['P1', 'P2', 'S1', 'S2']}
ROLE_ORDER = {'inductor': ['P', 'N', 'CT'], 'transformer': ['P1', 'P2', 'S1', 'S2', 'PCT', 'SCT']}
REFERENCE_NET = 'VSS'
# quick statuses the user may confirm (--accept); ``proxy`` (the model pack's calibrated technology is not the
# requested one) is not calibrated: never enabled without a confirmation, never a native view
QUICK_ACCEPTABLE = ('fit_gate_failed', 'out_of_domain', 'proxy')
KIND_LABEL = {'ideal': 'ideal (graph)', 'quick': 'quick model', 'em': 'EM (nport)', 'em_fit': 'EM fit'}
LEG_LABEL = {'lead': 'lead only', 'estimate': 'estimate'}
USER_LEGS = 'user values'   # ``source`` of user-given leg lengths
INTERFACE_LEGS = 'interface legs + Flux lead'
STALE = 'stale'             # prefix of the warnings of an outdated model record


class ModelError(ValueError):
    pass


# ------------------------------------------------------------------------------------------------ small helpers
def canonical_sha(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(',', ':'), ensure_ascii=False,
                                     allow_nan=False).encode()).hexdigest()


def field(project):
    """The ``simulation.passive_model`` dict of a project or None."""
    return (project.get('simulation') or {}).get('passive_model')


def magnets_of(project):
    """{name: magnet info} (passive_select.magnets: cell, class, ports, role, taps)."""
    from .passive_select import magnets
    return {m['name']: m for m in magnets(project['family'], project['variant'], project.get('naming') or 'v1')}


def active(project):
    """{magnet: record} of the magnets whose kind is not ideal."""
    pm = field(project) or {}
    return {m: r for m, r in (pm.get('magnets') or {}).items() if isinstance(r, dict) and r.get('kind', 'ideal') != 'ideal'}


def base_dir(project, project_path=None):
    pm = field(project) or {}
    if pm.get('base'):
        return Path(pm['base'])
    if project_path is None:
        raise ModelError('simulation.passive_model.base is missing (the folder of the model files)')
    return Path(project_path).resolve().parent


def pdk_id(project):
    if project.get('pdk'):
        return str(project['pdk'])
    b = project.get('binding')
    if isinstance(b, str):
        from .catalog import resolve_binding_ref
        try:
            b = read_json(resolve_binding_ref(b))
        except (OSError, ValueError):
            return Path(b).stem
    pdk = (b or {}).get('pdk')
    return str(pdk.get('id') if isinstance(pdk, dict) else pdk or '') or None


def fit_ok(project):
    from .pdkreg import fit_calibration
    return fit_calibration(project_binding(project))[0]


def project_binding(project):
    """The project's binding as a dict ({} when it cannot be read)."""
    b = project.get('binding')
    if isinstance(b, dict):
        return b
    if isinstance(b, str):
        from .catalog import resolve_binding_ref
        try:
            return read_json(resolve_binding_ref(b))
        except (OSError, ValueError):
            return {}
    return {}


def quick_calibration(project):
    """(calibrated, reason) of the quick magnet model on the project's PDK: the binding declares it
    (``magnetics.quick_calibrated``, docs/NEW_PDK.md); without a declaration the PDK is not calibrated."""
    mag = project_binding(project).get('magnetics')
    if isinstance(mag, dict) and 'quick_calibrated' in mag:
        ok = bool(mag['quick_calibrated'])
        return ok, ('' if ok else 'the binding declares magnetics.quick_calibrated false')
    return False, 'the quick model is not calibrated for PDK %s (binding magnetics.quick_calibrated not declared)' % pdk_id(project)


def pdk_names(project):
    """Lower-case names that identify the project's PDK (id, aliases, technology libraries of the roles)."""
    pid = pdk_id(project)
    names = {pid.lower()} if pid else set()
    try:
        from . import pdkreg
        f = pdkreg.binding_file(pid) if pid else None
        data = read_json(f) if f else {}
    except (OSError, ValueError):
        data = {}
    names |= {str(a).lower() for a in (data.get('pdk') or {}).get('aliases') or []}
    names |= {str(r.get('library')).lower() for r in (data.get('roles') or {}).values()
              if isinstance(r, dict) and r.get('library') and r.get('library') != 'analogLib'}
    return names


def technology_file(project):
    """Flux technology snapshot of the project PDK: the binding's ``magnetics.flux_technology`` (a path, relative to the
    repository or a site token) when it names one; None otherwise (Flux's own nominal stack)."""
    b = project.get('binding')
    try:
        if isinstance(b, str):
            from .catalog import resolve_binding_ref
            b = read_json(resolve_binding_ref(b))
        elif not isinstance(b, dict):
            from . import pdkreg
            pid = pdk_id(project)
            f = pdkreg.binding_file(pid) if pid else None
            b = read_json(f) if f else None
    except (OSError, ValueError):
        b = None
    ref = ((b or {}).get('magnetics') or {}).get('flux_technology') if isinstance(b, dict) else None
    if not ref:
        return None
    from .site import resolve
    p = resolve(ref)
    p = p if p.is_absolute() else ROOT / p
    return str(p.resolve()) if p.is_file() else None


def design_band(project):
    """(f0, f_lo, f_hi) in Hz: spec centre / band, else parameters.frequency_guess_ghz."""
    spec = project.get('spec') or {}
    band = spec.get('frequency_band_hz')
    f0 = spec.get('center_hz') or ((spec.get('derived') or {}).get('center_hz'))
    if band and len(band) == 2:
        lo, hi = float(band[0]), float(band[1])
        return float(f0 or math.sqrt(lo * hi)), lo, hi
    if not f0:
        g = (project.get('parameters') or {}).get('frequency_guess_ghz')
        f0 = float(g) * 1e9 if g else None
    if not f0:
        raise ModelError('the project has no centre frequency (spec.center_hz / frequency_band_hz or parameters.frequency_guess_ghz)')
    return float(f0), float(f0), float(f0)


# ------------------------------------------------------------------------------------------------ fmp discovery
# DS feature -> the fmp CLI capability it needs: a subcommand ("quick-model") or a subcommand option
# ("views:--snp-ports"). fmp reports its capabilities with ``fmp info --json``; DS never reads fmp's source files.
FMP_FEATURES = {
    'quick': 'quick-model',
    'segleg': 'segleg-fit',
    'flux_candidate': 'segleg-fit:--flux-candidate',
    'views_snp': 'views:--snp-ports',
    # newer fmp: gnd! reference and open pins for owned cells, quick-cell
    'views_ref': 'views:--open-pin',
    'segleg_ref': 'segleg-cell:--open-pin',
    'quick_cell': 'quick-cell',
    # newer fmp: nport read parameters (the Spectre nport primitive for every port count)
    'nport_read': 'views:--nport-read',
}
FMP_INFO_TIMEOUT = 60
_FMP_CAPS = {}          # (script, mtime_ns) -> capability record: one probe per fmp script per process


def _fmp_cli(script, root, args):
    r = subprocess.run([str(script), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=FMP_INFO_TIMEOUT,
                       check=False, cwd=str(root), env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'))
    return r.returncode, r.stdout.decode(errors='replace'), r.stderr.decode(errors='replace')


def _caps_of_info(doc):
    """The capability names of an ``fmp info --json`` document: ``capabilities`` as a list of names or a
    {name: bool} map. None when the document has no capability list."""
    caps = doc.get('capabilities') if isinstance(doc, dict) else None
    if isinstance(caps, dict):
        return {str(k) for k, v in caps.items() if v}
    if isinstance(caps, list) and all(isinstance(c, str) for c in caps):
        return set(caps)
    return None


def _caps_of_help(script, root):
    """Fallback for an fmp without ``info``: the capabilities its public CLI help lists (subcommands and options)."""
    import re
    code, out, err = _fmp_cli(script, root, ['--help'])
    text = out + err
    m = re.search(r'\{([a-z0-9_,-]+)\}', text)
    if not m:
        return set()
    commands = set(m.group(1).split(','))
    caps = set(commands)
    for cmd in sorted({need.split(':')[0] for need in FMP_FEATURES.values() if ':' in need} & commands):
        code, out, err = _fmp_cli(script, root, [cmd, '--help'])
        caps.update('%s:%s' % (cmd, opt) for opt in re.findall(r'(?<![\w-])(--[a-z0-9][a-z0-9-]*)', out + err))
    return caps


def fmp_capabilities(script, root):
    """{'source': 'info' | 'cli-help' | 'none', 'capabilities': [...], 'version', 'commit', 'warnings': [...]} of
    the fmp CLI at ``script``. ``fmp info --json`` is the contract; an fmp without it is probed through its CLI help
    with a warning (update fmp for the capability list)."""
    try:
        key = (str(script), Path(script).stat().st_mtime_ns)
    except OSError:
        key = (str(script), None)
    if key in _FMP_CAPS:
        return _FMP_CAPS[key]
    rec = {'source': 'none', 'capabilities': [], 'warnings': []}
    try:
        code, out, err = _fmp_cli(script, root, ['info', '--json'])
        try:
            doc = json.loads(out) if code == 0 and out.strip() else None
        except ValueError:
            doc = None
        caps = _caps_of_info(doc)
        if caps is not None:
            rec.update(source='info', capabilities=sorted(caps),
                       **{k: doc[k] for k in ('version', 'commit') if doc.get(k) is not None})
        else:
            caps = _caps_of_help(script, root)
            rec.update(source='cli-help', capabilities=sorted(caps))
            rec['warnings'].append('fmp at %s has no `fmp info --json` capability list: its features were read from '
                                   'its CLI help (update fmp)' % root)
    except (OSError, subprocess.SubprocessError) as exc:
        rec['warnings'].append('fmp at %s could not report its capabilities (%s): its optional features are off'
                               % (root, exc))
    _FMP_CAPS[key] = rec
    return rec


def fmp_tool():
    """The fmp CLI DS calls: ``$VCO_FMP`` (scripts/fmp or the checkout) wins over site ``tools.fmp``. Returns
    {script, root, source, <feature>: bool for each FMP_FEATURES key, capabilities: {source, ...}, warnings} -- the
    features from ``fmp info --json`` (CLI help as a warned fallback) -- or {script: None, reason} when there is
    none."""
    from . import site
    env = os.environ.get('VCO_FMP')
    cand = [(env, 'env VCO_FMP')] if env else []
    tp = site.tool_path('fmp')
    if tp:
        cand.append((str(tp), 'site tools.fmp'))
    for value, source in cand:
        p = Path(value).expanduser()
        script = p / 'scripts' / 'fmp' if p.is_dir() else p
        root = script.resolve().parent.parent if script.is_file() else None
        if root is None:
            return {'script': None, 'source': source, 'reason': '%s=%s is not an fmp checkout' % (source, value)}
        caps = fmp_capabilities(script, root)
        have = set(caps['capabilities'])
        out = {'script': str(script), 'root': str(root), 'source': source,
               **{feature: need in have for feature, need in FMP_FEATURES.items()},
               'capabilities': {k: v for k, v in caps.items() if k != 'warnings'}}
        if caps['warnings']:
            out['warnings'] = list(caps['warnings'])
        return out
    return {'script': None, 'reason': 'no fmp (set $VCO_FMP or site tools.fmp)'}


def fmp_revision(root):
    from .fluxlink import _git
    rev = _git(root, 'rev-parse', 'HEAD')
    dirty = _git(root, 'status', '--porcelain', '--untracked-files=no')
    return {'commit': rev, 'dirty': bool(dirty) if dirty is not None else None}


def run_fmp(args, timeout=600):
    """(returncode, stdout JSON or None, stderr) of ``scripts/fmp <args>``."""
    tool = fmp_tool()
    if not tool.get('script'):
        raise ModelError('fmp unavailable: ' + tool.get('reason', ''))
    # cwd = the fmp checkout: ``python -m`` puts the working directory first on sys.path
    r = subprocess.run([tool['script'], *map(str, args)], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       timeout=timeout, check=False, cwd=tool['root'], env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'))
    out = r.stdout.decode(errors='replace')
    try:
        doc = json.loads(out) if out.strip() else None
    except ValueError:
        doc = None
    return r.returncode, doc, r.stderr.decode(errors='replace')


# ------------------------------------------------------------------------------------------------ selection
def selection_digest(project, name):
    """Digest of one magnet's selection (stock = the stock structure): a changed entry makes its models stale."""
    from . import passive_select as ps
    mags = magnets_of(project)
    if name not in mags:
        raise ModelError('%s/%s has no magnet %s' % (project['family'], project['variant'], name))
    cls = mags[name]['class']
    st = ps.stock(project['family'], project['variant'], name, cls)['structure']
    try:
        entry = ps.normalize(project, None, strict=False).get(name)
    except ps.SelectionError as exc:
        raise ModelError(str(exc))
    data = {'stock': st} if not entry or ps.is_stock(entry, st) else ps._clean(entry)
    return canonical_sha({name: data})


def _entry(project, name, lib):
    from . import passive_select as ps
    cls = magnets_of(project)[name]['class']
    try:
        sel = ps.normalize(project, lib, strict=lib is not None)
    except ps.SelectionError as exc:
        raise ModelError(str(exc))
    st = ps.stock(project['family'], project['variant'], name, cls, lib)
    e = sel.get(name) or {'class': cls, 'structure': st['structure']}
    return e, st, ps.is_stock(e, st['structure'])


def _stock_layers(project, name, structure):
    """Metal roles of the stock magnet (pack recipe) of the same structure, for a PDK with a calibrated magnet model
    (binding ``magnetics.quick_calibrated`` / ``fit_calibrated``)."""
    if not quick_calibration(project)[0] and not fit_ok(project):
        return {}
    from .passive_select import pilot_magnets
    rec = (pilot_magnets().get('%s/%s' % (project['family'], project['variant'])) or {}).get(name)
    return dict(rec['layers']) if rec and rec.get('model') == structure and rec.get('layers') else {}


# ------------------------------------------------------------------------------------------------ digest
def ds_canonical(design, lib):
    """DS implementation of Flux's canonical design (flux_api.canonical_design, FLUX_API 12.1): schema defaults
    under the given parameters, every model parameter typed (int / float, numeric strings converted, floats rounded
    to 1e-9), None dropped, unknown parameters and non-geometric keys left out, ``layers`` of the model's roles."""
    from .passive_select import normalize_value
    model = design['model']
    types = lib.types(model)
    params = {k: copy.deepcopy(v) for k, v in lib.defaults(model).items()}
    given = design.get('parameters') or {}
    params.update({k: copy.deepcopy(v) for k, v in given.items() if k in types})
    if model == 'coplanar_transformer' and 'leg_placement' not in given:
        tp, ts = params.get('primary_turns'), params.get('secondary_turns')
        params['leg_placement'] = 'opposite' if tp == ts else 'same_side_nested'
    params.pop('ring_gap', None)
    if not params.get('tap_lead_end'):
        params.pop('tap_lead_end', None)
    out = {}
    for k, v in params.items():
        if k not in types:
            continue
        v = normalize_value(v, types[k])
        if v is None:
            continue
        if isinstance(v, float):
            if not math.isfinite(v):
                raise ModelError('parameter %s is not finite' % k)
            v = round(v, 9)
            if types[k] == 'int' and v == int(v):
                v = int(v)
            elif types[k] == 'float':
                v = float(v)
        elif isinstance(v, int) and not isinstance(v, bool) and types[k] == 'float':
            v = float(v)
        out[k] = v
    roles = set(lib.catalog_entry(model).get('layer_roles') or [])
    layers = {r: m for r, m in (design.get('layers') or {}).items() if (not roles or r in roles) and isinstance(m, str) and m}
    doc = {'schema': 'flux.design_digest.v1', 'model': model, 'parameters': out, 'layers': layers}
    if design.get('leg_pins'):
        doc['leg_pins'] = copy.deepcopy(design['leg_pins'])
    return doc


def design_digest(design, lib):
    """(sha256, by, canonical): flux_api.design_digest when the Flux in use has it (Flux decides), else the DS
    implementation of the same rules."""
    res = lib.design_digest(design) if lib is not None and lib.has('design_digest') else None
    if res:
        return res['sha256'], 'flux_api.design_digest', res.get('canonical')
    doc = ds_canonical(design, lib)
    return canonical_sha(doc), 'ds (FLUX_API 12.1 rules)', doc


# ------------------------------------------------------------------------------------------------ legs
def _recipe_leg(project, name, structure):
    from .passive_select import pilot_magnets
    rec = (pilot_magnets().get('%s/%s' % (project['family'], project['variant'])) or {}).get(name)
    if rec and rec.get('model') == structure and isinstance((rec.get('parameters') or {}).get('leg_length'), (int, float)):
        return float(rec['parameters']['leg_length']), 'pack magnets.json %s leg_length (Flux lead + layout leg)' % rec.get('case')
    return None, None


def interface_legs(iface, name):
    """{main role: total length um} of a magnet in a vco.interface.v1 (Flux lead leg_length + layout leg)."""
    pin_role = {'L1': 'P', 'L2': 'N', 'CTAP': 'CT', 'TAP': 'CT'}
    for m in (iface.get('passive') or {}).get('magnets') or []:
        if m.get('name') != name:
            continue
        lead = float(((m.get('design') or {}).get('parameters') or {}).get('leg_length') or 0)
        out = {}
        for leg in m.get('legs') or []:
            pin = leg.get('leg') or leg.get('pin') or leg.get('name')
            role = (m.get('port_map') or {}).get(pin) or pin_role.get(pin) or leg.get('role') or pin
            if leg.get('length_um') is not None and role:
                out[str(role)] = lead + float(leg['length_um'])
        return out
    return {}


def parse_legs(text):
    """``--legs`` CLI value -> {mode, length_um?}: lead | plan | estimate | estimate:130 | estimate:P=130,N=120."""
    if text is None:
        return None
    mode, _, rest = str(text).partition(':')
    if mode not in LEG_MODES:
        raise ModelError('leg mode must be %s (got %s)' % (' | '.join(LEG_MODES), mode))
    out = {'mode': mode}
    if rest:
        if mode != 'estimate':
            raise ModelError('only the estimate mode takes leg lengths')
        if '=' in rest:
            out['length_um'] = {k.strip(): float(v) for k, v in (x.split('=', 1) for x in rest.split(','))}
        else:
            out['length_um'] = {'*': float(rest)}
    return out


def resolve_legs(project, name, cls, structure, design, request=None, generated=None, interface=None):
    """{mode, length_um: {main role: um}, source, warnings}: the total leg length from the coil edge to the leg end
    (one port at the leg end) per main leg. Modes: ``lead`` (only the Flux lead ``leg_length``), ``estimate`` (the
    user's values, else the pack recipe of the same structure, else a given interface; 0 with a warning when none),
    ``plan`` (the external interface leg lengths; falls back to
    estimate with a warning)."""
    req = dict(request or {})
    mode = req.get('mode') or 'lead'           # default: the magnet's own Flux lead (docs/PASSIVE.md "Legs")
    roles = MAIN_LEGS[cls]
    lead = float((design.get('parameters') or {}).get('leg_length') or 0)
    warnings = []
    given = req.get('length_um') or {}
    if mode == 'lead':
        return {'mode': mode, 'length_um': {r: lead for r in roles}, 'source': 'Flux lead leg_length', 'warnings': []}
    if mode == 'plan' and interface is None and generated is not None:
        candidate = Path(generated) / 'interface.json'
        if candidate.is_file():
            interface = read_json(candidate)
    if interface is not None and (mode == 'plan' or not given):
        legs = interface_legs(interface, name)
        if all(r in legs for r in roles):
            return {'mode': mode, 'length_um': {r: legs[r] for r in roles}, 'source': INTERFACE_LEGS,
                    'warnings': warnings}
    if given:
        vals = {r: float(given.get(r, given.get('*', 0.0))) for r in roles}
        missing = [r for r in roles if r not in given and '*' not in given]
        if missing:
            warnings.append('legs %s have no length: 0 used' % '/'.join(missing))
        source = req.get('source', USER_LEGS)
        return {'mode': mode, 'length_um': vals, 'source': source, 'warnings': warnings}
    if mode == 'plan':
        warnings.append('Supply vco.interface.v1 with leg lengths for %s from the external layout tool. Using an estimate.'
                        % name)
    val, src = _recipe_leg(project, name, structure)
    if val is not None:
        return {'mode': 'estimate', 'length_um': {r: val for r in roles}, 'source': src, 'warnings': warnings}
    warnings.append('no leg length of the same structure is known: 0 µm beyond the Flux lead is used; enter an estimate')
    return {'mode': 'estimate', 'length_um': {r: 0.0 for r in roles}, 'source': 'none (0)', 'warnings': warnings,
            'missing': True}



def _leg_value(legs, cls):
    """(Flux leg_length, warning): Flux draws equal legs; unequal main legs use their mean."""
    vals = [float(v) for r, v in (legs.get('length_um') or {}).items() if r in MAIN_LEGS[cls]]
    if not vals:
        return None, None
    mean = sum(vals) / len(vals)
    warn = None
    if max(vals) - min(vals) > 1e-6:
        warn = 'a single Flux magnet draws equal legs: %s use the mean %.3g µm (same in the quick model and the hand-off package)' % (
            '/'.join('%.4g' % v for v in vals), mean)
    if mean < FLUX_LEG_MIN:
        warn = (warn + '; ' if warn else '') + 'leg length %.3g µm is below the Flux minimum %g µm: %g used' % (mean, FLUX_LEG_MIN, FLUX_LEG_MIN)
        mean = FLUX_LEG_MIN
    return round(mean, 6), warn


# ------------------------------------------------------------------------------------------------ realized design
def realized_design(project, name, lib, legs_request=None, generated=None, interface=None):
    """The one geometry of a magnet used by quick, hand-off, import check and native views (docs/PASSIVE.md):
    {design, sha256, digest_by, canonical, how, legs, structure, class, errors, warnings, flux, selection_digest}."""
    from . import passive_select as ps
    if lib is None:
        raise ModelError('Flux structure library not found: the realized geometry cannot be determined')
    mags = magnets_of(project)
    if name not in mags:
        raise ModelError('%s/%s has no magnet %s (available: %s)' % (project['family'], project['variant'], name, ', '.join(mags)))
    cls = mags[name]['class']
    fam, var = project['family'], project['variant']
    entry, st, stock = _entry(project, name, lib)
    structure = entry['structure']
    warnings, errors = [], []
    tech = technology_file(project)
    design = ps.flux_design(fam, var, name, entry, lib)
    layers = _stock_layers(project, name, structure)
    # DS keeps no geometry (sizes are Flux's): a switched structure is its Flux default design with the selected
    # port layout and PGS / ring switches; no footprint / mean-diameter fitting
    how = 'stock' if stock else 'flux defaults'
    # the DS structure decides the taps (after the switch: passive_select.flux_design rule)
    policy = ps.tap_policy(fam, var, name, lib)
    for port in ('CT', 'PCT', 'SCT'):
        sw = ps._tap_switch(lib, design['model'], port)
        if sw and sw in design['parameters']:
            design['parameters'][sw] = bool(policy.get(port, {}).get('on', False))
    legs = resolve_legs(project, name, cls, design['model'], design, legs_request, generated, interface)
    warnings += legs.get('warnings') or []
    value, warn = _leg_value(legs, cls)
    if warn:
        warnings.append(warn)
    if value is not None and legs['mode'] != 'lead':
        design['parameters']['leg_length'] = value
    design['parameters'] = {k: v for k, v in ps.form_values(design['parameters'], None, lib.types(design['model'])).items()
                            if v is not None}
    # the metals Flux would add (default_layers, FLUX_API 12.1b) become part of the realized design, so the hand-off
    # names every metal and Flux's flux_design_sha256 can equal the realized digest
    # metals the selection names (magnetics.<M>.layers) win over the stock ones
    if entry.get('layers'):
        roles = set(lib.catalog_entry(design['model']).get('layer_roles') or entry['layers'])
        layers = dict(layers or {}, **{r: m for r, m in entry['layers'].items() if r in roles})
        unknown = sorted(set(entry['layers']) - roles)
        if unknown:
            warnings.append('magnetics.%s.layers names layer roles %s does not have: %s (ignored; available: %s)'
                            % (name, design['model'], ', '.join(unknown), ', '.join(sorted(roles))))
    overlay = lib.default_layers(design['model'], tech, design['parameters'], layers or {}) \
        if tech and lib.has('default_layers') else None
    if overlay:
        layers = {k: v for k, v in dict(layers or {}, **overlay).items() if v}
    if layers:
        design['layers'] = layers
    chk = lib.check(design)
    errors += ['%s: %s' % (e.get('code'), e.get('message') or e.get('reason') or '') for e in chk.get('errors') or []]
    warnings += ['%s: %s' % (w.get('code'), w.get('message') or '') for w in chk.get('warnings') or []]
    digest, by, canon = design_digest(design, lib)
    return {'design': design, 'sha256': digest, 'digest_by': by, 'canonical': canon, 'how': how, 'legs': legs,
            'structure': design['model'], 'class': cls, 'errors': errors, 'warnings': warnings,
            'flux': lib.provenance(), 'technology': tech, 'selection_digest': selection_digest(project, name),
            'stock_source': st.get('source')}


# ------------------------------------------------------------------------------------------------ quick model
def _leg_facts(lib, design, tech, cls):
    """{winding: {width_um, pitch_um, layer, estimated}} from the drawn pins (Flux generate) or the parameters."""
    p = design['parameters']
    pins = {}
    res = lib.pins(design, tech) if tech and lib is not None else None
    if res and res.get('ok'):
        pins = {q['name']: q for q in res.get('pins') or []}
    pairs = {'inductor': {'L': ('L1', 'L2', 'width')},
             'transformer': {'P': ('P1', 'P2', 'primary_width'), 'S': ('S1', 'S2', 'secondary_width')}}[cls]
    out = {}
    for w, (a, b, key) in pairs.items():
        pa, pb = pins.get(a), pins.get(b)
        if pa and pb and pa.get('bbox') and pa.get('center') and pb.get('center'):
            (x0, y0), (x1, y1) = pa['bbox']
            width = (x1 - x0) if pa.get('access_direction') in ('bottom', 'top') else (y1 - y0)
            pitch = math.hypot(pa['center'][0] - pb['center'][0], pa['center'][1] - pb['center'][1])
            out[w] = {'width_um': round(width, 6), 'pitch_um': round(pitch, 6), 'layer': pa.get('layer'),
                      'estimated': False}
        else:
            width = float(p.get(key, p.get('width', 8)) or 8)
            gap = float(p.get('terminal_gap', 12) or 12)
            out[w] = {'width_um': width, 'pitch_um': round(gap + width, 6),
                      'layer': (design.get('layers') or {}).get('body') or 'M9', 'estimated': True}
    return out


def _fmp_layer(layer):
    s = str(layer or 'M9').upper()
    return {'METAL9': 'M9', 'METAL8': 'M8'}.get(s, s if s in ('M9', 'M8', 'AP') else 'M9')


def quick_legs(cls, legs, facts):
    """fmp leg spec (api.evaluate) from the total lengths: each length minus the 5-um stub of the coil model."""
    L = {r: max(0.0, float(v) - STUB_UM) for r, v in (legs.get('length_um') or {}).items()}
    if cls == 'inductor':
        f = facts['L']
        lp, ln = L.get('P', 0.0), L.get('N', 0.0)
        return {'length': [lp, ln] if abs(lp - ln) > 1e-9 else lp, 'width': f['width_um'], 'pitch': f['pitch_um'],
                'layer': _fmp_layer(f['layer'])}
    out = {}
    for w, (a, b) in (('P', ('P1', 'P2')), ('S', ('S1', 'S2'))):
        f = facts[w]
        la, lb = L.get(a, 0.0), L.get(b, 0.0)
        out[w] = {'length': [la, lb] if abs(la - lb) > 1e-9 else la, 'width': f['width_um'], 'pitch': f['pitch_um'],
                  'layer': _fmp_layer(f['layer'])}
    return out


def _sense(lib, structure, params):
    from .passive_select import layout_of
    lay = layout_of(lib, structure, params) if lib is not None else None
    return -1 if (lay or {}).get('sense') == 'opposite' else 1


def quick_model(project, name, lib, rd, f0, timeout=300):
    """fmp quick model of the realized design ``rd`` at f0 / 2 f0 (flux_api.quick_model when the Flux in use has it,
    else ``scripts/fmp quick-model``). Returns the result (flux.quick_model.v1 or fmp.quick_model.v1) plus
    ``ds_call`` (how it was obtained)."""
    cls, design = rd['class'], rd['design']
    ok, why = quick_calibration(project)
    if not ok:
        return {'status': 'unsupported_technology', 'reasons': [why + ': use the EM model'], 'ds_call': None}
    subckt = 'fmpq_' + name
    tool = fmp_tool()
    f_hz = [f0, 2 * f0]
    env = {'FLUX_FMP_ROOT': tool['root']} if tool.get('quick') and not os.environ.get('FLUX_FMP_ROOT') else None
    if lib is not None and lib.has('quick_model'):
        roles = MAIN_LEGS[cls]
        legs = {r: {'length_um': max(0.0, float(rd['legs']['length_um'].get(r, 0)) - STUB_UM)} for r in roles}
        res = lib.quick_model(design, technology=rd.get('technology'), f_hz=f_hz, f0_hz=f0, legs=legs, name=subckt,
                              env=env)
        res = dict(res or {}, ds_call='flux_api.quick_model', legs_total_um=rd['legs']['length_um'])
        return res
    if not tool.get('quick'):
        return {'status': 'fmp_unavailable', 'reasons': ['fmp quick-model unavailable: %s' % (
            tool.get('reason') or 'the fmp at %s reports no quick-model (point $VCO_FMP at an fmp with the quick model)' % tool.get('root'))],
            'ds_call': None}
    facts = _leg_facts(lib, design, rd.get('technology'), cls)
    spec = {'structure': design['model'], 'params': design['parameters'], 'f_hz': f_hz, 'f0': f0,
            'legs': quick_legs(cls, rd['legs'], facts), 'name': subckt}
    if cls == 'transformer':
        spec['sense'] = _sense(lib, design['model'], design['parameters'])
    import tempfile
    with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as fh:
        json.dump(spec, fh)
        spec_path = fh.name
    try:
        code, doc, err = run_fmp(['quick-model', '--json', spec_path], timeout=timeout)
    finally:
        os.unlink(spec_path)
    if doc is None:
        return {'status': 'fmp_unavailable', 'reasons': ['fmp quick-model failed (exit %s): %s' % (code, err[-400:])],
                'ds_call': 'scripts/fmp quick-model'}
    if doc.get('status') == 'error':
        doc = dict(doc, status='invalid_input' if code == 2 else 'fmp_unavailable',
                   reasons=[(doc.get('error') or {}).get('message', '')])
    doc.update(ds_call='scripts/fmp quick-model', legs_used=facts, legs_spec=spec['legs'],
               legs_total_um=rd['legs']['length_um'], fmp=dict(doc.get('fmp') or {}, script=tool['script']))
    return doc


# ------------------------------------------------------------------------------------------------ project record
def ensure_field(project, project_path):
    sim = project.setdefault('simulation', {})
    pm = sim.get('passive_model')
    if not isinstance(pm, dict):
        pm = sim['passive_model'] = {'schema': SCHEMA, 'magnets': {}}
    pm.setdefault('schema', SCHEMA)
    pm.setdefault('magnets', {})
    pm.setdefault('base', str(Path(project_path).resolve().parent))
    return pm


def model_dir(base, name, digest):
    return Path(base) / DIR / name / digest[:8]


def rel(base, path):
    return os.path.relpath(str(Path(path).resolve()), str(Path(base).resolve()))


def file_entry(base, path):
    return {'file': rel(base, path), 'sha256': sha256(path)}


def write_unique(folder, stem, suffix, text):
    """``<folder>/<stem>-<sha256[:12]><suffix>`` holding ``text`` (written once; the same content = the same file)."""
    data = text.encode('utf-8')
    path = Path(folder) / ('%s-%s%s' % (stem, hashlib.sha256(data).hexdigest()[:12], suffix))
    if not path.is_file():
        tmp = path.with_name('.%s.tmp-%d' % (path.name, os.getpid()))
        tmp.write_bytes(data)
        os.replace(tmp, path)
    return path


def write_project(project, path):
    """Atomic in-place write of a project JSON."""
    path = Path(path)
    tmp = path.with_name('.%s.tmp-%d' % (path.name, os.getpid()))
    tmp.write_text(json.dumps(project, indent=2, ensure_ascii=False) + '\n')
    os.replace(tmp, path)


def targets(project, name, freqs):
    """Ideal graph metrics of a magnet (the electrical-graph target) at ``freqs``."""
    from .generator import make_graph
    from .passive_metrics import graph_metrics
    from .schematic import load_spec, package_variant
    graph, _ = make_graph(copy.deepcopy(project))
    _, spec = package_variant(graph, load_spec(project['family'], project['variant'], graph))
    mod = next(m for m in spec['modules'] if m['name'] == name)
    return graph_metrics(graph, mod, magnets_of(project)[name]['class'], freqs)


def compute_quick(project, project_path, name, lib, legs_request=None, generated=None, accept=False,
                  interface=None):
    """Compute the quick model of one magnet and store it (quick.json + quick.scs under passive-models). Returns
    the record block (also written into ``project``; the caller saves the project)."""
    from .passive_metrics import deviation, quick_metrics
    pm = ensure_field(project, project_path)
    base = Path(pm['base'])
    rec = pm['magnets'].setdefault(name, {'kind': 'ideal'})
    if legs_request is None:
        legs_request = stored_legs_request(rec)
    rd = realized_design(project, name, lib, legs_request, generated, interface)
    if rd['errors']:
        raise ModelError('the realized geometry of %s fails the Flux check: %s' % (name, '; '.join(rd['errors'])))
    f0, lo, hi = design_band(project)
    res = quick_model(project, name, lib, rd, f0)
    folder = model_dir(base, name, rd['sha256'])
    folder.mkdir(parents=True, exist_ok=True)
    # content-addressed names: another project or a recomputation never overwrites a file a record points to
    realized_path = write_unique(folder, 'realized', '.json', json.dumps(rd, indent=1, ensure_ascii=False) + '\n')
    quick_path = write_unique(folder, 'quick', '.json', json.dumps(res, indent=1, ensure_ascii=False, default=str) + '\n')
    blk = {'status': res.get('status'), 'reasons': list(res.get('reasons') or []), 'ds_call': res.get('ds_call'),
           'calibrated_technology': res.get('calibrated_technology'),
           'requested_technology': res.get('requested_technology') or pdk_id(project),
           'realized_design_sha256': rd['sha256'], 'digest_by': rd['digest_by'], 'selection_digest': rd['selection_digest'],
           'legs': _legs_record(rd['legs']), 'structure': rd['structure'], 'realized': file_entry(base, realized_path),
           'result': file_entry(base, quick_path), 'f0_hz': f0}
    net = res.get('network') or {}
    if net.get('spectre'):
        text = net['spectre'] if net['spectre'].endswith('\n') else net['spectre'] + '\n'
        blk['scs'] = file_entry(base, write_unique(folder, 'quick', '.scs', text))
        blk.update(subckt=net.get('subckt_name'), terminals=net.get('terminals'), topology=net.get('topology'),
                   prior_elements=list(net.get('prior_elements') or res.get('prior_elements') or []))
    blk['uncertainty'] = res.get('uncertainty') or {}
    blk['fit_error'] = {k: v for k, v in (res.get('fit_error') or {}).items() if k in ('L_max', 'Q_max', 'k_max_abs', 'gate_passed')}
    if res.get('f_hz'):
        q = quick_metrics(res, [f0, 2 * f0])
        try:
            t = targets(project, name, [f0, 2 * f0])
            blk['target'] = t['points']
            blk['deviation'] = deviation(q, t)
        except Exception as exc:  # noqa: BLE001 - the deviation is information only
            blk['target_error'] = str(exc)
        blk['metrics'] = q['points']
        blk['srf_hz'] = res.get('srf_hz')
    if res.get('warnings'):
        blk['warnings'] = [w.get('message', str(w)) if isinstance(w, dict) else str(w) for w in res['warnings']]
    if accept and blk['status'] in QUICK_ACCEPTABLE and blk.get('scs'):
        blk['accepted'] = {'by': 'user', 'status': blk['status']}
    rec['quick'] = blk
    rec['legs'] = _legs_record(rd['legs'])
    return blk


def stored_legs_request(rec):
    """The leg request a magnet record stands for: its mode, plus the lengths when the user gave them."""
    legs = (rec or {}).get('legs') or {}
    if not legs:
        return None
    out = {'mode': legs.get('mode', 'estimate')}
    if legs.get('source') in (USER_LEGS, INTERFACE_LEGS) and legs.get('length_um'):
        out['length_um'] = dict(legs['length_um'])
        out['source'] = legs['source']
    return out


def _legs_record(legs):
    return {k: legs[k] for k in ('mode', 'length_um', 'source') if k in legs}


# ------------------------------------------------------------------------------------------------ usability / stale
def problems(project, name, rec=None, kind=None, check_files=True):
    """Reasons why a magnet's model cannot be used now ([] = usable): a missing record, a quick model that is not
    calibrated or failed its gate without confirmation, an EM imported for reference only or whose geometry differs
    without confirmation, a fit above its gate without confirmation, a changed model file. A changed selection or
    changed legs never block: :func:`warnings` reports them (docs/PASSIVE.md "Identity and staleness")."""
    pm = field(project) or {}
    rec = rec if rec is not None else (pm.get('magnets') or {}).get(name) or {}
    kind = kind or rec.get('kind', 'ideal')
    if kind == 'ideal':
        return []
    if kind not in KINDS:
        return ['unknown model kind %s (%s)' % (kind, ' | '.join(KINDS))]
    out = []
    blk = rec.get(KIND_BLOCK[kind])
    if not blk:
        return ['%s has no %s record (run the matching command first)' % (name, KIND_LABEL[kind])]
    blocks = [blk] + ([rec.get('em')] if kind == 'em_fit' else [])
    if kind == 'em_fit' and not rec.get('em'):
        out.append('em_fit needs an EM record')
    if kind == 'quick':
        if not blk.get('scs'):
            out.append('the quick model has no element network (%s: %s)' % (blk.get('status'), '; '.join(blk.get('reasons') or [])))
        elif blk.get('status') != 'ok' and not blk.get('accepted'):
            out.append('quick model status %s (%s; needs a confirmation to be enabled)' % (blk.get('status'), _quick_tech_text(blk)))
        if blk.get('status') == 'unsupported_structure':
            out.append('the structure has no quick model (no proxy of the same class is used)')
    if kind in ('em', 'em_fit'):
        em = rec.get('em') or {}
        gm = em.get('geometry_match')
        if em.get('protocol_mismatch'):
            out.append('the EM run left %s floating (protocol mismatch): reference only until EMX is rerun with them '
                       'grounded' % ', '.join(em['protocol_mismatch'].get('floating') or []))
        elif gm == 'reference_only':
            out.append('the EM result was imported for reference only (import it again to enable it)')
        elif gm != 'exact' and em and not em.get('accepted'):
            out.append('EM geometry vs realized geometry: %s; usable after a confirmation (--accept / dialog)%s' % (
                'different' if gm == 'differs' else 'cannot be verified', (': ' + '; '.join((em.get('differences') or [])[:6]))
                if em.get('differences') else ''))
    if kind == 'em_fit':
        if not (blk.get('gate') or {}).get('passed') and not blk.get('accepted'):
            out.append('the fit missed its gate (needs a confirmation to be enabled): %s' % ((blk.get('gate') or {}).get('reason') or 'above the gate'))
    if check_files:
        base = Path(pm.get('base') or '.')
        for b in blocks:
            for key, ent in (b or {}).items():
                if isinstance(ent, dict) and 'file' in ent and 'sha256' in ent:
                    p = base / ent['file']
                    if not p.is_file():
                        out.append('model file missing: %s' % p)
                    elif sha256(p) != ent['sha256']:
                        out.append('model file changed (sha256): %s' % p)
    return list(dict.fromkeys(out))


def _quick_tech_text(blk):
    cal, req = blk.get('calibrated_technology'), blk.get('requested_technology')
    if cal or req:
        return 'calibrated technology %s, requested technology %s' % (cal or '-', req or '-')
    return 'not calibrated'


def warnings(project, name, rec=None, kind=None):
    """Non-blocking notes of a magnet's model: the selection or the legs changed since the record (stale), an EM whose
    differing geometry the user confirmed, a confirmed quick / fit outside its gate. Never starts Flux."""
    pm = field(project) or {}
    rec = rec if rec is not None else (pm.get('magnets') or {}).get(name) or {}
    kind = kind or rec.get('kind', 'ideal')
    if kind not in KIND_BLOCK:
        return []
    blk = rec.get(KIND_BLOCK[kind])
    if not blk:
        return []
    out = []
    try:
        sd = selection_digest(project, name)
    except ModelError as exc:
        return [str(exc)]
    for b in [blk] + ([rec.get('em')] if kind == 'em_fit' else []):
        if not b:
            continue
        if b.get('selection_digest') and b['selection_digest'] != sd:
            out.append(STALE + ': the selection changed after the record (selection digest differs); the model keeps the recorded geometry')
        if rec.get('legs') and b.get('legs') and _legs_record(b['legs']) != _legs_record(rec['legs']):
            out.append(STALE + ': the legs changed after the record (the model keeps the recorded legs %s µm)' % (b['legs'].get('length_um')))
    if kind in ('em', 'em_fit'):
        em = rec.get('em') or {}
        acc = em.get('accepted')
        if acc and em.get('geometry_match') != 'exact':
            out.append('EM geometry %s (%s)%s' % ('differs from the DS selection' if em.get('geometry_match') == 'differs' else 'not verified',
                                          'user declared' if acc.get('by') == 'user_declared' else 'confirmed by the user',
                                          (': ' + '; '.join((acc.get('differences') or [])[:6])) if acc.get('differences') else ''))
    if kind == 'quick' and blk.get('accepted'):
        out.append('quick model status %s confirmed by the user (%s)' % (blk.get('status'), _quick_tech_text(blk)))
    if kind == 'em_fit' and blk.get('accepted'):
        out.append('fit above its gate confirmed by the user: %s' % ((blk.get('gate') or {}).get('reason') or '-'))
    return list(dict.fromkeys(out))


def status(project, lib=None):
    """{magnet: {kind, ok, problems, warnings, summary}}; with Flux, a realized geometry that changed since the record
    is one more warning."""
    out = {}
    pm = field(project) or {}
    for name in magnets_of(project):
        rec = (pm.get('magnets') or {}).get(name) or {'kind': 'ideal'}
        kind = rec.get('kind', 'ideal')
        pr = problems(project, name, rec)
        wr = warnings(project, name, rec)
        row = {'kind': kind, 'ok': not pr, 'problems': pr, 'warnings': wr, 'legs': rec.get('legs')}
        blk = rec.get(KIND_BLOCK.get(kind, ''), {}) if kind != 'ideal' else {}
        if lib is not None and kind != 'ideal' and blk and not pr:
            try:
                req = {k: v for k, v in (blk.get('legs') or {}).items() if k in ('mode', 'length_um')}
                rd = realized_design(project, name, lib, req)
                row['realized_now'] = rd['sha256']
                if blk.get('realized_design_sha256') and rd['sha256'] != blk['realized_design_sha256']:
                    wr.append(STALE + ': Flux now gives a different geometry (realized digest changed)')
            except ModelError as exc:
                wr.append(str(exc))
        row['summary'] = summary_text(rec, pr, wr)
        out[name] = row
    return out


def summary_text(rec, prob=None, warn=None):
    """Short model state for the Studio header: ``ideal`` / ``quick ΔL −3 %`` / ``EM√`` / ``EM!(stale)`` (usable, with
    a warning) / ``EM×`` (cannot be used) / ``fit√``."""
    kind = (rec or {}).get('kind', 'ideal')
    prob, warn = prob or [], warn or []
    stale = any(p.startswith(STALE) for p in list(prob) + list(warn))
    if kind == 'ideal':
        return 'ideal'
    mark = '×' if prob else '!' if warn else '√'
    tail = '(stale)' if stale else ''
    if kind == 'quick':
        if prob or warn:
            return 'quick' + mark + tail
        dev = ((rec.get('quick') or {}).get('deviation') or [{}])[0]
        dl = dev.get('dL')
        return 'quick ΔL %+.0f %%' % (100 * dl) if isinstance(dl, (int, float)) else 'quick'
    return ('EM' if kind == 'em' else 'fit') + mark + tail


def set_kind(project, name, kind):
    """Switch a magnet's model kind (records stay). ``ideal`` on every magnet removes nothing: the field stays as a
    record and hashes as no field (only non-ideal magnets enter the identity)."""
    if kind not in KINDS:
        raise ModelError('model kind must be %s' % ' | '.join(KINDS))
    pm = field(project)
    if kind == 'ideal' and not pm:
        return project
    if not pm:
        raise ModelError('the project has no simulation.passive_model yet (run launch passive model quick / import-snp first)')
    rec = pm.setdefault('magnets', {}).setdefault(name, {'kind': 'ideal'})
    if kind != 'ideal':
        pr = problems(project, name, rec, kind)
        if pr:
            raise ModelError('%s cannot use %s: %s' % (name, KIND_LABEL[kind], '; '.join(pr)))
        if (project.get('simulation') or {}).get('passive_nport'):
            raise ModelError('simulation.passive_nport (whole-Passive EM) excludes per-magnet models')
    rec['kind'] = kind
    return project


def set_item(project, key, value):
    """``--set simulation.passive_model.magnets.<M>.kind=<kind>`` | ``...magnets.<M>=null`` | ``simulation.passive_model=null``."""
    parts = key.split('.')
    if parts[:2] != ['simulation', 'passive_model']:
        raise ModelError(key)
    if len(parts) == 2:
        if value is not None:
            raise ModelError('simulation.passive_model can only be set to null as a whole; model records are written by launch passive model / import-snp / fit')
        (project.get('simulation') or {}).pop('passive_model', None)
        return project
    if len(parts) == 4 and parts[2] == 'magnets':
        if value is not None:
            raise ModelError('simulation.passive_model.magnets.<M> can only be set to null')
        ((field(project) or {}).get('magnets') or {}).pop(parts[3], None)
        return project
    if len(parts) == 5 and parts[2] == 'magnets' and parts[4] == 'kind':
        if parts[3] not in magnets_of(project):
            raise ModelError('%s/%s has no magnet %s' % (project['family'], project['variant'], parts[3]))
        return set_kind(project, parts[3], value)
    raise ModelError('unknown %s (available: simulation.passive_model.magnets.<M>.kind, .magnets.<M>=null, simulation.passive_model=null)' % key)


# ------------------------------------------------------------------------------------------------ generation
def _model_text(path, subckt):
    text = Path(path).read_text()
    lines = [l for l in text.splitlines() if not l.strip().lower().startswith('simulator lang')]
    body = '\n'.join(lines).strip('\n')
    if ('subckt ' + subckt) not in body:
        raise ModelError('model file %s has no subckt %s' % (path, subckt))
    return body


def _scs_terminals(text, subckt):
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == 'subckt' and parts[1] == subckt:
            terms = ' '.join(parts[2:]).replace('(', ' ').replace(')', ' ').split()
            return [p[2:] if p.startswith('n_') else p for p in terms]
    raise ModelError('no subckt %s' % subckt)


def attach(graph, project):
    """(simulated graph, identity) with every non-ideal magnet replaced by its model; (graph, None) when every
    magnet is ideal. Raises ValueError when a model cannot be used (stale, missing, gate, passive_nport)."""
    act = active(project)
    if not act:
        return graph, None
    if (project.get('simulation') or {}).get('passive_nport'):
        raise ValueError('simulation.passive_model (per-magnet models) excludes simulation.passive_nport (whole-Passive EM)')
    for name in sorted(act):
        pr = problems(project, name, act[name])
        if pr:
            raise ValueError('the passive model of %s (%s) cannot be used: %s' % (name, act[name].get('kind'), '; '.join(pr)))
    from .schematic import load_spec, package_variant
    pm = field(project)
    base = Path(pm.get('base') or '.')
    _, spec = package_variant(graph, load_spec(project['family'], project['variant'], graph))
    modules = {m['name']: m for m in spec['modules']}
    mags = magnets_of(project)
    realized = copy.deepcopy(graph)
    texts, ident, removed = [], {}, set()
    for name in sorted(act):
        rec = act[name]
        pr = problems(project, name, rec)
        if pr:
            raise ValueError('the passive model of %s (%s) cannot be used: %s' % (name, rec.get('kind'), '; '.join(pr)))
        if name not in modules:
            raise ValueError('the packaged schematic has no magnet module %s' % name)
        mod = modules[name]
        ports = mod.get('ports') or {}
        kind = rec['kind']
        blk = rec[KIND_BLOCK[kind]]
        cls = mags[name]['class']
        entry = {'kind': kind, 'realized_design_sha256': blk['realized_design_sha256'],
                 'selection_digest': blk['selection_digest'], 'legs': _legs_record(blk.get('legs') or rec.get('legs') or {}),
                 'reference': REFERENCE_NET, 'members': list(mod['members'])}
        wr = warnings(project, name, rec)
        if wr:
            entry['warnings'] = wr                 # recorded (manifest), never part of the identity digest
        if kind in ('quick', 'em_fit'):
            path = base / blk['scs']['file']
            subckt = blk['subckt']
            text = _model_text(path, subckt)
            terms = _scs_terminals(text, subckt)
            nodes = []
            for t in terms:
                if t == 'SUB':
                    nodes.append(REFERENCE_NET)
                elif t in ports:
                    nodes.append(ports[t])
                else:
                    raise ValueError('%s model terminal %s is not a magnet port %s' % (name, t, sorted(ports)))
            texts.append('// %s model of %s (%s)\n%s' % (kind, name, blk['scs']['file'], text))
            inst = {'name': 'PM_' + name, 'role': 'model', 'master': subckt, 'nodes': nodes, 'parameters': {}}
            entry.update(subckt=subckt, terminals=terms, nets=dict(zip(terms, nodes)),
                         files={blk['scs']['file']: blk['scs']['sha256']})
            if kind == 'quick':
                entry.update(status=blk.get('status'), prior_elements=blk.get('prior_elements'), ds_call=blk.get('ds_call'))
            else:
                entry.update(gate=blk.get('gate'), accepted=blk.get('accepted'),
                             em_touchstone_sha256=(rec.get('em') or {}).get('touchstone', {}).get('sha256'))
        else:
            em = blk
            path = base / em['touchstone']['file']
            roles = em['port_roles']
            nodes = []
            for r in roles:
                if r not in ports:
                    raise ValueError('%s Touchstone port %s is not a magnet port %s' % (name, r, sorted(ports)))
                nodes += [ports[r], REFERENCE_NET]
            inst = {'name': 'PM_' + name, 'role': 'nport', 'nodes': nodes,
                    'parameters': {'file': str(path.resolve()), 'thermalnoise': 'yes'}}   # = the native magnet views
            entry.update(port_roles=roles, nets={r: ports[r] for r in roles}, touchstone=str(path.resolve()),
                         files={em['touchstone']['file']: em['touchstone']['sha256']},
                         proc_qualification=em.get('proc_qualification'), protocol=em.get('protocol'))
            if em.get('geometry_match') != 'exact':
                entry.update(geometry_match=em.get('geometry_match'), provenance=em.get('provenance'))
        entry['class'] = cls
        ident[name] = entry
        removed |= set(mod['members'])
        realized['instances'].append(inst)
    realized['instances'] = [i for i in realized['instances'] if i['name'] not in removed]
    realized['model_texts'] = texts
    core = {m: {k: e[k] for k in ('kind', 'realized_design_sha256', 'legs', 'files')} for m, e in ident.items()}
    identity = {'schema': SCHEMA, 'base': str(base), 'magnets': ident, 'sha256': canonical_sha(core),
                'note': 'single-magnet models (one port at each leg end, the other leg contacts ideally tied; reference '
                        'VSS; no coupling between magnets): not a post-layout result'}
    return realized, identity


def check_files(identity, digest=sha256):
    """Raise when a model file used by a generated design changed afterwards."""
    base = Path(identity.get('base') or '.')
    for name, e in (identity.get('magnets') or {}).items():
        for f, h in (e.get('files') or {}).items():
            p = base / f
            if not p.is_file() or digest(p) != h:
                raise ValueError('passive model file changed after generation: %s (%s)' % (p, name))


def report_line(identity):
    """One line for freeze / delivery reports."""
    if not identity:
        return None
    parts = []
    for name, e in sorted((identity.get('magnets') or {}).items()):
        legs = e.get('legs') or {}
        ls = '/'.join('%s %.4g' % (r, v) for r, v in sorted((legs.get('length_um') or {}).items()))
        txt = '%s=%s (legs %s µm, %s; reference VSS' % (name, {'quick': 'quick', 'em': 'single-magnet EM', 'em_fit': 'single-magnet EM fit'}[e['kind']],
                                             ls or '-', LEG_LABEL.get(legs.get('mode'), legs.get('mode') or '-'))
        if e.get('proc_qualification'):
            txt += ', process qualification %s' % e['proc_qualification']
        if e.get('geometry_match') and e['geometry_match'] != 'exact':
            txt += ', EM geometry %s (%s)' % (e['geometry_match'], 'user declared' if e.get('provenance') == 'user_declared' else 'confirmed by the user')
        parts.append(txt + ')')
    return 'passive models = ' + '; '.join(parts) + '. Not a post-layout result.'


# ------------------------------------------------------------------------------------------------ native views
def native_export_options(project):
    """Arguments of native.export_generated for the magnet models the project simulates with: the interface and Touchstone file
    of a whole-Passive EM model, or the views of the per-magnet models. {} with ideal magnets."""
    simulation = project.get('simulation') or {}
    whole = simulation.get('passive_nport')
    if whole:
        return {'interface': whole['interface'], 'snp': whole['touchstone']}
    kinds = {r.get('kind') for r in ((simulation.get('passive_model') or {}).get('magnets') or {}).values()} & set(NATIVE_VIEW)
    if not kinds:
        return {}
    return {'magnet_views': next(iter(kinds)) if len(kinds) == 1 else 'all' if 'quick' in kinds else 'both'}


# kind of a per-magnet model -> native view of the magnet cell
NATIVE_VIEW = {'em': 'schematic_nport', 'em_fit': 'schematic_fit', 'quick': 'schematic_quick'}


def native_models(project, which):
    """{magnet cell: {magnet, nport?: {...}, fit?: {...}}} for the per-magnet native views (``which``: nport | fit
    | both): ``nport`` from an exact EM import, ``fit`` from a usable em_fit record. Raises ModelError when none."""
    pmf = field(project) or {}
    base = Path(pmf.get('base') or '.')
    want = {'both': ('nport', 'fit'), 'all': ('nport', 'fit', 'quick')}.get(which, (which,))
    f0, _, _ = design_band(project)
    out, why = {}, []
    for name, info in magnets_of(project).items():
        rec = (pmf.get('magnets') or {}).get(name) or {}
        row = {'magnet': name, 'class': info['class']}
        em = rec.get('em') or {}
        if 'nport' in want:
            pr = problems(project, name, rec, 'em')
            if pr:
                why.append('%s nport: %s' % (name, '; '.join(pr)))
            else:
                ts = str((base / em['touchstone']['file']).resolve())
                from .passive_metrics import nearest_samples
                # the native check compares at the Touchstone's own samples nearest f0 / 2 f0 (no interpolation)
                row['nport'] = {'touchstone': ts, 'sha256': em['touchstone']['sha256'],
                                'port_roles': list(em['port_roles']), 'metrics': em.get('metrics'),
                                'freqs': nearest_samples(ts, [f0, 2 * f0])}
        if 'fit' in want:
            pr = problems(project, name, rec, 'em_fit')
            if pr:
                why.append('%s fit: %s' % (name, '; '.join(pr)))
            else:
                fit = rec['fit']
                row['fit'] = {'model_json': str((base / fit['model']['file']).resolve()),
                              'sha256': fit['model']['sha256'], 'subckt': fit['subckt'],
                              'terminals': list(fit['terminals']), 'port_roles': list(fit['terminals'][:-1]),
                              'metrics': em.get('metrics')}
        if 'quick' in want:
            pr = problems(project, name, rec, 'quick')
            q = rec.get('quick') or {}
            if not pr and q.get('status') != 'ok':
                pr = ['quick model status %s: native views take only ok (fit_gate_failed etc. stay out even when confirmed)' % q.get('status')]
            if pr:
                why.append('%s quick: %s' % (name, '; '.join(pr)))
            else:
                scs = base / q['scs']['file']
                mj = quick_segleg_model(scs, q['subckt'], q.get('topology'))
                row['quick'] = {'model_json': str(mj), 'scs': str(scs.resolve()), 'subckt': q['subckt'],
                                'result': str((base / q['result']['file']).resolve()) if q.get('result') else None,
                                'terminals': list(q['terminals']), 'port_roles': [t for t in q['terminals'] if t != 'SUB'],
                                'metrics': q.get('metrics')}
        if row.get('fit'):
            row['fit']['scs'] = str((base / rec['fit']['scs']['file']).resolve())
        if len(row) > 2:
            out[info['cell']] = row
    if not out:
        raise ModelError('no usable per-magnet model for native views (%s): %s' % (which, '; '.join(why) or 'the project has no passive_model'))
    return {'cells': out, 'freqs': [f0, 2 * f0], 'skipped': why}


_SPECTRE_KIND = {'inductor': ('L', 'l'), 'resistor': ('R', 'r'), 'capacitor': ('C', 'c'),
                 'mutual_inductor': ('K', 'coupling')}


def quick_segleg_model(scs, subckt, topology=None):
    """The quick subckt (the one circuit.scs uses) as an fmp segmented-leg model.json (``fmp.segleg.model.v1``
    element list), so ``fmp segleg-cell`` draws it as the helper cell of ``schematic_quick``. Written next to the
    subckt (``quick.model.json``); deterministic from the subckt text."""
    import re
    scs = Path(scs)
    text = scs.read_text().replace('\\\n', ' ')
    body = re.search(r'^subckt\s+%s\s*\(?([^)\n]*)\)?\s*\n(.*?)^ends\b' % re.escape(subckt), text, re.M | re.S)
    if body is None:
        raise ModelError('%s has no subckt %s' % (scs, subckt))

    def node(n):
        return 'SUB' if n in ('SUB', '0') else (n[2:] if n.startswith('n_') else n)
    terms = [node(t) for t in body.group(1).split()]
    elements, values = [], {}
    for line in body.group(2).splitlines():
        line = line.split('//', 1)[0].strip()
        if not line or line.startswith('*'):
            continue
        m = re.match(r'(\S+)\s*(?:\(([^)]*)\))?\s*(inductor|resistor|capacitor|mutual_inductor)\s+(.*)$', line)
        if m is None:
            raise ModelError('unrecognised line in the quick-model subckt: %s' % line)
        name, nodes, kind, rest = m.groups()
        par = dict(re.findall(r'(\w+)=(\S+)', rest))
        k, key = _SPECTRE_KIND[kind]
        if k == 'K':
            el = {'kind': 'K', 'name': name, 'a': par['ind1'], 'b': par['ind2'], 'value': name}
        else:
            a, b = nodes.split()
            el = {'kind': k, 'name': name, 'a': node(a), 'b': node(b), 'value': name}
        values[name] = float(par[key].replace('f', 'e-15')) if par[key].endswith('f') else float(par[key])
        elements.append(el)
    ports = [t for t in terms if t != 'SUB']
    model = {'schema': 'fmp.segleg.model.v1', 'subckt': subckt, 'snp': 'quick model (no SNP): %s' % scs.name,
             'z0': 50.0, 'ports': ports, 'terminals': ports + ['SUB'],
             'topology': {'name': 'quick_' + str(topology or 'network'),
                          'description': 'fmp quick-model element network %s (DS circuit.scs subckt %s)' % (topology, subckt),
                          'elements': elements},
             'values': values, 'windings': {}, 'source': {'kind': 'ds.quick_subckt', 'scs': str(scs.resolve()),
                                                           'scs_sha256': sha256(scs)}}
    out = scs.with_name(scs.stem + '.model.json')
    data = json.dumps(model, indent=1, sort_keys=True) + '\n'
    if not out.is_file() or out.read_text() != data:
        out.write_text(data)
    return out


# ------------------------------------------------------------------------------------------------ CLI
def cli_register(ps):
    """Subcommands of ``launch passive`` (registered by passive_select.cli_register)."""
    x = ps.add_parser('model', help='per-magnet electrical model of the pre-simulation: status | ideal | quick | em | '
                                    'em_fit (docs/PASSIVE.md "Electrical model")')
    x.add_argument('kind', choices=('status',) + KINDS)
    x.add_argument('project')
    x.add_argument('--magnet', action='append', help='magnet (repeatable; quick default: every magnet)')
    x.add_argument('--legs', help='lead | estimate[:L | :P=..,N=..] | plan (quick)')
    x.add_argument('--generated', help='Generated directory containing an external interface.json')
    x.add_argument('--interface', help='External vco.interface.v1 providing leg lengths')
    x.add_argument('--accept', action='store_true', help='quick: enable a quick model with status fit_gate_failed / '
                   'out_of_domain / proxy; em / em_fit: confirm an EM whose geometry differs from the selection or is '
                   'unverified (em_fit: also a fit above its gate)')
    x.add_argument('--no-enable', action='store_true', help='quick: compute and store only, keep the current kind')
    x = ps.add_parser('handoff', help='write the ds.flux_handoff.v1 package of a magnet (structure, switches, leg side, '
                                      'ports, work library, EM hint; no geometry) for a Flux single-magnet EMX; '
                                      '--open-flux starts the Flux GUI')
    x.add_argument('project')
    x.add_argument('--magnet', required=True)
    x.add_argument('--legs', help=argparse.SUPPRESS)          # old option: DS keeps no leg geometry
    x.add_argument('--interface')
    x.add_argument('--open-flux', action='store_true')
    x = ps.add_parser('import-snp', help='import and check a single-magnet Flux EMX Touchstone (docs/PASSIVE.md)')
    x.add_argument('project')
    x.add_argument('snp')
    x.add_argument('--magnet', required=True)
    x.add_argument('--interface', help='External vco.interface.v1 providing leg lengths')
    x.add_argument('--flux-meta', help='Flux c<id>-candidate.json (job.json beside it in c<id>/ is read too)')
    x.add_argument('--reference-only', action='store_true', help='import for reference only (never enabled)')
    x.add_argument('--ports', help='without --flux-meta: port roles in file column order, e.g. CT,N,P (user declared); '
                   'optional when the file names its ports (comment lines or an EMX command line beside it)')
    x.add_argument('--reference', help='without --flux-meta: the reference, must be stack_bottom')
    x.add_argument('--legs', help=argparse.SUPPRESS)          # old option: DS keeps no leg geometry
    x.add_argument('--accept', action='store_true', help='confirm an EM structure that differs from the selection or is '
                   'unverified (the differences are recorded); then --enable works')
    x.add_argument('--enable', action='store_true', help='switch the magnet to kind em (exact, confirmed or user '
                   'declared); exit 1 with the reasons when it cannot')
    x = ps.add_parser('fit', help='fmp segmented-leg fit of the imported EM Touchstone (em_fit)')
    x.add_argument('project')
    x.add_argument('--magnet', required=True)
    x.add_argument('--accept', action='store_true', help='enable a fit above the error gate')
    x.add_argument('--enable', action='store_true', help='switch the magnet to kind em_fit when usable')
    x = ps.add_parser('adopt', help='adopt Flux geometry: write the geometry of a Flux candidate / design JSON into '
                                    'magnetics.<M> (size mode exact, Flux lead legs)')
    x.add_argument('project')
    x.add_argument('--magnet', required=True)
    x.add_argument('--from', required=True, help='Flux c<id>-candidate.json (or a design JSON)')


def _lib(project=None):
    """The Flux library (None without Flux); its tap_capability probes run on the project PDK's technology."""
    from . import fluxlink
    try:
        return fluxlink.library(technology=technology_file(project) if project is not None else fluxlink.DEFAULT)
    except (fluxlink.FluxUnavailable, OSError):
        return None


def cli_dispatch(args):
    c = args.passive_command
    if c not in ('model', 'handoff', 'import-snp', 'fit', 'adopt'):
        return None
    path = Path(args.project)
    project = read_json(path)
    iface = read_json(args.interface) if getattr(args, 'interface', None) else None
    if c == 'model':
        names = args.magnet or list(magnets_of(project))
        if args.kind == 'status':
            return {'magnets': status(project, _lib(project)), 'fmp': fmp_tool(),
                    'report': report_line(_identity_preview(project))}, 0
        if args.kind == 'quick':
            lib = _lib(project)
            out = {}
            code = 0
            legs = parse_legs(args.legs)
            for name in names:
                blk = compute_quick(project, path, name, lib, legs, args.generated, args.accept, iface)
                rec = field(project)['magnets'][name]
                if args.accept and blk.get('status') not in ('ok',) + QUICK_ACCEPTABLE:
                    # --accept only confirms a gate / domain / proxy status; an unsupported technology or structure
                    # has no model at all
                    code = 2
                    blk = dict(blk, accept_ignored='--accept does not apply to status %s (%s)' % (
                        blk.get('status'), '; '.join(blk.get('reasons') or []) or 'no model'))
                if not args.no_enable:
                    pr = problems(project, name, rec, 'quick')
                    if pr:
                        code = max(code, 1)
                    else:
                        set_kind(project, name, 'quick')
                    blk = dict(blk, enable_problems=pr)
                out[name] = blk
            write_project(project, path)
            return {'magnets': out, 'project': str(path)}, code
        if args.accept and args.kind in ('em', 'em_fit'):
            from . import passive_em
            for name in names:
                passive_em.accept_em(project, name)
                if args.kind == 'em_fit':
                    passive_em.accept_fit(project, name)
        for name in names:
            set_kind(project, name, args.kind)
        write_project(project, path)
        return {'magnets': {n: field(project)['magnets'][n]['kind'] for n in names} if field(project) else {},
                'project': str(path)}, 0
    from . import passive_em
    return passive_em.cli(c, args, project, path, iface)


def _identity_preview(project):
    act = active(project)
    if not act:
        return None
    mags = {}
    for n, r in act.items():
        blk = r.get(KIND_BLOCK.get(r.get('kind'), ''), {}) or {}
        em = r.get('em') or {}
        mags[n] = {'kind': r['kind'], 'legs': blk.get('legs') or r.get('legs') or {},
                   'proc_qualification': em.get('proc_qualification')}
        if r['kind'] in ('em', 'em_fit') and em.get('geometry_match') != 'exact':
            mags[n].update(geometry_match=em.get('geometry_match'), provenance=em.get('provenance'))
    return {'magnets': mags}
