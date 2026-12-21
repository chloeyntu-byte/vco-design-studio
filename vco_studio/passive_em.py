"""Single-magnet EM for the pre-simulation (docs/PASSIVE.md "Electrical model"): DS -> Flux hand-off package
(``ds.flux_handoff.v1``), import of the Touchstone the user ran in Flux's own EMX flow with the import checks
(docs/PASSIVE.md), and the fmp segmented-leg fit (``em_fit``). The EMX itself runs in Flux (GUI or its backend
job); DS never starts it.
"""
from __future__ import annotations

import copy
import datetime
import json
import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path

from .common import ROOT, read_json, sha256
from . import passive_model as pm

HANDOFF_SCHEMA = 'ds.flux_handoff.v1'
PIN_ROLE = {'L1': 'P', 'L2': 'N', 'CTAP': 'CT', 'TAP': 'CT'}
XFMR_ROLES = ('P1', 'P2', 'S1', 'S2', 'PCT', 'SCT')
GROUND_PINS = ('GND_PGS', 'GND_RING')
LOW_F_HZ = 0.2e9
FIT_GATE = {'L': 0.02, 'Q': 0.10}       # f0 +- 50 %: L <= 2 %, Q <= 10 % (docs/PASSIVE.md)
MIN_SNP_BYTES = 65


def _ds_revision():
    from .fluxlink import _git
    rev = _git(ROOT, 'rev-parse', 'HEAD')
    dirty = _git(ROOT, 'status', '--porcelain', '--untracked-files=no')
    return {'commit': rev, 'dirty': bool(dirty) if dirty is not None else None}


def expected_roles(project, name, cls):
    """Port roles the magnet cell takes from an EM model: the main ports plus the taps the topology has on."""
    from .passive_select import tap_policy
    pol = tap_policy(project['family'], project['variant'], name)
    taps = [p for p in ('CT', 'PCT', 'SCT') if (pol.get(p) or {}).get('on')]
    return pm.MAIN_LEGS[cls] + taps


# ------------------------------------------------------------------------------------------------ hand-off
def em_hint(project):
    f0, lo, hi = pm.design_band(project)
    fmax = max(3 * hi, 2 * f0 * 1.5)
    return {'f_min_hz': 1e8, 'f_max_hz': fmax, 'f0_hz': f0, 'band_hz': [lo, hi], 'edge_um': 1.0,
            'note': 'frequencies from 0.5·f_min to >= 3·f_max with a point <= 0.2 GHz (or 0 Hz); a 2f0 structure (a tail inductor) must cover 2f0'}


def handoff(project, project_path, name, lib, legs_request=None, interface=None):
    """Write ``passive-models/<M>/handoff-<d8>.json`` (ds.flux_handoff.v1) and record it; returns (path, package)."""
    rec_field = pm.ensure_field(project, project_path)
    base = Path(rec_field['base'])
    rec = rec_field['magnets'].setdefault(name, {'kind': 'ideal'})
    if legs_request is None:
        legs_request = pm.stored_legs_request(rec)
    rd = pm.realized_design(project, name, lib, legs_request, interface=interface)
    if rd['errors']:
        raise pm.ModelError('the realized geometry of %s fails the Flux check: %s' % (name, '; '.join(rd['errors'])))
    cls = rd['class']
    d8 = rd['sha256'][:8]
    short = re.sub(r'[^A-Za-z0-9_]', '_', Path(project_path).stem)[:24] or 'P'
    from . import worklib
    wl = worklib.from_project(project, site_fallback=False)
    # with a work library Flux builds the EM cell in it (the Library Manager shows it next to the generated cells)
    design = dict(copy.deepcopy(rd['design']), library=wl['library'] if wl else 'DS_EM_' + short, cell='%s_%s' % (name, d8))
    pins = {'inductor': {'P': 'L1', 'N': 'L2', 'CT': 'CTAP'}}.get(cls, {r: r for r in XFMR_ROLES})
    roles = expected_roles(project, name, cls)
    package = {'schema': HANDOFF_SCHEMA, 'design': design, 'ds_handoff': {
        'id': str(uuid.uuid4()), 'created_utc': datetime.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ'),
        'project': str(Path(project_path).resolve()), 'family': project['family'], 'variant': project['variant'],
        'magnet': name, 'class': cls, 'selection_digest': rd['selection_digest'],
        'realized_design_sha256': rd['sha256'], 'realized_digest_by': rd['digest_by'],
        'legs': pm._legs_record(rd['legs']),
        'expected_ports': {'roles': roles, 'pins': [pins[r] for r in roles], 'protocol': 'fixed_ground_pins'},
        'em_hint': em_hint(project),
        'technology': {'id': pm.pdk_id(project), 'flux_technology': rd.get('technology'),
                       'flux_technology_sha256': sha256(rd['technology']) if rd.get('technology') else None},
        'workspace': worklib.handoff_block(wl),
        'ds': _ds_revision(), 'flux_seen': {'path': rd['flux'].get('path'), 'commit': rd['flux'].get('revision'),
                                            'dirty': rd['flux'].get('dirty')}}}
    folder = base / pm.DIR / name
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / ('handoff-%s.json' % d8)
    path.write_text(json.dumps(package, indent=1, ensure_ascii=False) + '\n')
    rec['handoff'] = dict(pm.file_entry(base, path), id=package['ds_handoff']['id'],
                          realized_design_sha256=rd['sha256'], selection_digest=rd['selection_digest'],
                          legs=pm._legs_record(rd['legs']))
    rec['legs'] = pm._legs_record(rd['legs'])
    return path, package, rd


def flux_env(project=None):
    """Environment for a Flux GUI started by DS: the workspace / cds.lib the project binding knows (TFGEN_WORKSPACE,
    TFGEN_CDS_LIB), unless the user set them. A project with a work library also passes the library
    (TFGEN_LIBRARY; read by Flux Studio v1.3.1 and later)."""
    env = {}
    if project is None:
        return env
    from . import worklib
    wl = worklib.from_project(project, site_fallback=False)
    if wl:
        # the project's work library (docs/WORK_LIBRARY.md): same workspace, cds.lib and library as the Studio
        return worklib.flux_env(wl)
    from .pdkreg import workspace_of
    b = project.get('binding')
    if isinstance(b, str):
        try:
            from .catalog import resolve_binding_ref
            b = read_json(resolve_binding_ref(b))
        except (OSError, ValueError):
            b = None
    ws = project.get('workspace') or workspace_of(b or {})
    if ws and not os.environ.get('TFGEN_WORKSPACE'):
        env['TFGEN_WORKSPACE'] = str(ws)
        cds = Path(ws) / 'cds.lib'
        if cds.is_file() and not os.environ.get('TFGEN_CDS_LIB'):
            env['TFGEN_CDS_LIB'] = str(cds)
    return env


def open_flux(lib, path, project=None):
    """Start the Flux GUI detached: ``launch.sh --design FILE`` when this Flux takes it, else plain (the user loads
    the package with the menu Load JSON). The binding's workspace goes along (TFGEN_WORKSPACE / TFGEN_CDS_LIB); site
    ``tools.flux.lock: true`` runs it under the site sim_lock_command. Returns {started, command, design_arg, env,
    message}."""
    from . import site
    folder = Path(lib.path)
    script = folder / 'launch.sh'
    takes = lib.app_design_arg()
    cmd = (['bash', str(script)] if script.is_file() else [os.environ.get('VCO_FLUX_PYTHON', 'python3'), str(folder / 'app.py')])
    if takes:
        cmd += ['--design', str(path)]
    entry = (site.load().get('tools') or {}).get('flux')
    from .runner import site_lock
    library = ((project or {}).get('work_library') or {}).get('library') if isinstance(project, dict) else None
    lock = site_lock(library) if isinstance(entry, dict) and entry.get('lock') else None
    if lock:
        cmd = list(lock) + cmd
    env = flux_env(project)
    msg = ('Flux opened with the hand-off package (--design)' if takes else
           'this Flux has no --design option: load %s with Load JSON once Flux is open' % path)
    if env.get('TFGEN_WORKSPACE'):
        msg += ' (workspace %s%s)' % (env['TFGEN_WORKSPACE'],
                                     ', work library ' + env['TFGEN_LIBRARY'] if env.get('TFGEN_LIBRARY') else '')
    if lock:
        msg += ('; Flux starts under the site sim_lock_command and may wait for a free slot before its window '
                'appears (%s)' % ' '.join(lock))
    try:
        subprocess.Popen(cmd, cwd=str(folder), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True, env=dict(os.environ, **env))
        started = True
    except OSError as exc:
        started, msg = False, 'Flux failed to start: %s' % exc
    return {'started': started, 'command': cmd, 'design_arg': takes, 'env': env, 'message': msg}


def instructions(path, package):
    hint = package['ds_handoff']['em_hint']
    return ['Load the hand-off package %s in Flux (opened with --design, or Load JSON) and check the target library and '
            'technology' % path,
            'Layout page Generate → Sweep page Sync → EMX Settings (%.3g–%.3g GHz, with a point <= 0.2 GHz) → Run single EMX'
            % (hint['f_min_hz'] / 1e9, hint['f_max_hz'] / 1e9),
            'Then click "Import EM result…" here and choose the .sNp and the c<id>-candidate.json next to it',
            'A geometry changed in Flux can be imported too: DS lists the differences and uses it after a confirmation; '
            'or "Adopt Flux geometry…" writes it back into the selection']


# ------------------------------------------------------------------------------------------------ import checks
def snp_port_order(ports):
    """Pin labels in Touchstone order (Flux emx_campaign.snp_port_order on candidate network.ports)."""
    ports = ports or {}
    defs = ports.get('definitions')
    if isinstance(defs, list) and defs:
        inc = ports.get('included')
        by = {d.get('solver_name'): d for d in defs if isinstance(d, dict)}
        if isinstance(inc, list) and inc and all(n in by for n in inc):
            chosen = [by[n] for n in inc]
        else:
            chosen = [d for d in defs if isinstance(d, dict) and d.get('driven', True)]
        return [str(d.get('label') or d.get('pin')) for d in chosen]
    return [str(n) for n in ports.get('signals') or []]


def label_role(label):
    base = str(label).split(':')[0]
    return PIN_ROLE.get(base, base)


class Checks:
    def __init__(self):
        self.rows = []

    def add(self, check, ok, level, message, **extra):
        self.rows.append(dict(check=check, ok=bool(ok), level='ok' if ok else level, message=message, **extra))
        return ok

    def failed(self, level):
        return [r for r in self.rows if not r['ok'] and r['level'] == level]


def _canon_diff(ccanon, rcanon):
    diff = []
    if ccanon and rcanon:
        if ccanon.get('model') != rcanon.get('model'):
            diff.append('model %s≠%s' % (ccanon.get('model'), rcanon.get('model')))
        a, b = ccanon.get('parameters') or {}, rcanon.get('parameters') or {}
        diff += ['%s: EM %r ≠ realized %r' % (k, a.get(k), b.get(k)) for k in sorted(set(a) | set(b)) if a.get(k) != b.get(k)]
        la, lb = ccanon.get('layers') or {}, rcanon.get('layers') or {}
        diff += ['layers.%s: EM %r ≠ realized %r' % (k, la.get(k), lb.get(k)) for k in sorted(set(la) | set(lb))
                 if la.get(k) != lb.get(k)]
        if ccanon.get('leg_pins') != rcanon.get('leg_pins'):
            diff.append('leg_pins differ')
    return diff


def _canon_cmp(design, rd, lib):
    """(same, candidate digest, differing keys, missing layer roles): the candidate's full design (every metal it
    names) against the realized design, by the digest rules. Metals the candidate names but the realized design
    does not (DS gave no layer information for them) leave the comparison unverified."""
    cand = {k: v for k, v in design.items() if k in ('model', 'parameters', 'layers', 'leg_pins')}
    try:
        cd, _, ccanon = pm.design_digest(cand, lib)
    except (ValueError, KeyError) as exc:
        return False, None, ['candidate design: %s' % exc], []
    rcanon = rd.get('canonical') or pm.ds_canonical(rd['design'], lib)
    missing = sorted(set((ccanon or {}).get('layers') or design.get('layers') or {}) -
                     set((rcanon or {}).get('layers') or rd['design'].get('layers') or {}))
    return cd == rd['sha256'], cd, _canon_diff(ccanon, rcanon), missing


def geometry_match(cand, job, rd, lib):
    """(``exact`` | ``differs`` | ``unverified``, differences, check rows) of an EM candidate against the realized
    design (docs/PASSIVE.md "EM"): the candidate's own design digest (else the recorded ``flux_design_sha256``) equals
    the current realized digest -> exact. Anything else is a warning that lists the differences; the user may enable
    the EM after confirming it (``--accept``). The hand-off record (``modified`` / ``changed_keys``) is shown only."""
    rows = []
    if cand is None:
        return 'unverified', [], [dict(check='geometry', ok=False, level='warning',
                                       message='no Flux metadata: the EM geometry cannot be verified (ports and reference declared by the user)')]
    if rd is None:
        return 'unverified', [], []
    design = cand.get('design') or {}
    hand = design.get('ds_handoff') or ((job or {}).get('inputs') or {}).get('ds_handoff') or {}
    same, cdig, diff, missing = _canon_cmp(design, rd, lib)
    recorded = hand.get('flux_design_sha256')
    if cdig is None and recorded:
        same = recorded == rd['sha256']
    if hand.get('modified') or hand.get('changed_keys'):
        rows.append(dict(check='geometry', ok=True, level='info', message='Flux record: modified=%s %s (information only)'
                         % (hand.get('modified'), hand.get('changed_keys') or '')))
    if same:
        rows.append(dict(check='geometry', ok=True, level='warning', message='EM geometry digest %s… = realized geometry (%s)'
                         % ((cdig or recorded or '-')[:12], rd['digest_by'])))
        return 'exact', [], rows
    if missing and not [d for d in diff if not any(d.startswith('layers.%s:' % m) for m in missing)]:
        rows.append(dict(check='geometry', ok=False, level='warning', differences=missing,
                         message='the EM geometry has metal layers %s the realized geometry lacks: cannot be verified, usable after a confirmation' % ', '.join(missing)))
        return 'unverified', ['layers.%s: not given by the realized geometry' % m for m in missing], rows
    rows.append(dict(check='geometry', ok=False, level='warning', differences=diff,
                     message='EM geometry digest %s… ≠ realized %s…%s: usable after a confirmation, or "Adopt Flux '
                             'geometry" writes it back into the selection' % (
                         (cdig or '-')[:12], rd['sha256'][:12], (': ' + '; '.join(diff[:8])) if diff else '')))
    return 'differs', diff, rows


def import_snp(project, project_path, name, snp, lib, flux_meta=None, reference_only=False, ports=None,
               reference=None, legs_request=None, accept=False, interface=None):
    """Check a single-magnet Touchstone (docs/PASSIVE.md), copy it with its Flux metadata to
    ``passive-models/<M>/<d8>/em-<sha12>/`` and record ``em``. Returns (block, checks). Raises ModelError when a
    correctness rule refuses the file (file, ports, reference, technology, band). A geometry that differs from the
    selected one, or cannot be verified, is a warning: ``geometry_match`` differs | unverified with the differences;
    ``accept`` records the user's confirmation (then em / em_fit can be enabled). Without Flux metadata the user
    declares the ports and the reference (``provenance: user_declared``; the declaration is the confirmation)."""
    from .passive_metrics import deviation, passivity, read_touchstone, snp_metrics
    if reference_only and accept:
        raise pm.ModelError('--reference-only and --accept exclude each other (a reference import cannot be enabled)')
    field = pm.ensure_field(project, project_path)
    base = Path(field['base'])
    rec = field['magnets'].setdefault(name, {'kind': 'ideal'})
    mags = pm.magnets_of(project)
    if name not in mags:
        raise pm.ModelError('no magnet %s' % name)
    cls = mags[name]['class']
    want = expected_roles(project, name, cls)
    ck = Checks()
    snp = Path(snp).resolve()
    cand = job = None
    cand_path = job_path = None
    if flux_meta:
        cand_path = Path(flux_meta).resolve()
        cand = read_json(cand_path)
        jp = cand_path.parent / cand_path.name.replace('-candidate.json', '') / 'job.json'
        if jp.is_file():
            job_path, job = jp, read_json(jp)
    # 1. file
    size = snp.stat().st_size if snp.is_file() else 0
    m = re.search(r'\.s(\d+)p$', snp.name, re.I)
    nports = int(m.group(1)) if m else None
    ck.add('file', snp.is_file() and size > MIN_SNP_BYTES and nports, 'error',
           'file %s: %d bytes, %s ports by its suffix' % (snp.name, size, nports))
    if ck.failed('error'):
        raise pm.ModelError('import refused: ' + '; '.join(r['message'] for r in ck.failed('error')))
    try:
        f, s, z0 = read_touchstone(snp, nports)
        ck.add('file', True, 'error', 'Touchstone %d ports, %d frequencies (%.4g–%.4g GHz)' % (nports, len(f), f[0] / 1e9, f[-1] / 1e9))
    except ValueError as exc:
        ck.add('file', False, 'error', 'Touchstone unreadable: %s' % exc)
        raise pm.ModelError('import refused: %s' % exc)
    digest = sha256(snp)
    if job:
        want_sha = (job.get('output_sha256') or {}).get('touchstone')
        ck.add('file', want_sha == digest, 'error', 'sha256 %s… vs job.json output_sha256.touchstone %s…'
               % (digest[:12], (want_sha or '-')[:12]))
    net = (cand or {}).get('network') or {}
    if net.get('snp_sha256'):
        ck.add('file', net['snp_sha256'] == digest, 'error', 'sha256 vs candidate network.snp_sha256: %s'
               % ('equal' if net['snp_sha256'] == digest else 'different'))
    if cand is not None:
        trusted = bool(net.get('snp_sha256')) or bool(((job or {}).get('output_sha256') or {}).get('touchstone'))
        ck.add('file', trusted, 'error', 'the Flux metadata needs at least one Touchstone digest (candidate snp_sha256 or job.json)')
    # 2. ports
    if cand is not None:
        nports_meta = net.get('ports') or {}
        order = snp_port_order(nports_meta)
        listed = net.get('snp_port_order')
        if listed is not None and [str(x) for x in listed] != order:
            ck.add('ports', False, 'error', 'network.snp_port_order %s differs from the port definitions %s' % (listed, order))
        roles = [label_role(x) for x in order]
        ok = len(roles) == nports and sorted(roles) == sorted(want) and len(set(roles)) == len(roles)
        ck.add('ports', ok, 'error', 'port order %s → roles %s; the magnet needs %s' % (order, roles, want), labels=order, roles=roles)
        defs = [d for d in nports_meta.get('definitions') or [] if isinstance(d, dict)]
        okd = (bool(defs) and all(str(d.get('label')) == str(d.get('pin')) for d in defs)
               and [d.get('solver_name') for d in defs if d.get('driven')] == list(nports_meta.get('included') or []))
        ck.add('ports', okd, 'error', 'port definitions: label = pin, included = the driven definitions in order%s' % ('' if okd else ' (not met)'))
        listed_roles = net.get('snp_port_roles')
        if listed_roles is not None:
            ck.add('ports', [str(x) for x in listed_roles] == roles, 'error',
                   'network.snp_port_roles %s; by label %s' % (listed_roles, roles))
        # 3. reference: the structured fields only (protocol fixed_ground_pins, grounds = the undriven GND_PGS /
        # GND_RING); the human-readable ``reference`` text is recorded, never matched
        proto = nports_meta.get('protocol')
        grounds = [str(g) for g in nports_meta.get('grounds') or []]
        undriven = [str(d.get('pin')) for d in defs if not d.get('driven')]
        ref = str(nports_meta.get('reference') or '')
        okref = (proto == 'fixed_ground_pins' and all(g in GROUND_PINS for g in grounds)
                 and sorted(grounds) == sorted(undriven) and not set(grounds) & set(order))
        ck.add('reference', okref, 'error', 'port protocol %s, ground pins %s (undriven definitions %s), reference %s' % (
            proto, grounds or 'none', undriven or 'none', ref or '-'))
        reference_text = ref
        provenance = 'flux_candidate'
    else:
        roles = [r.strip() for r in (ports or '').split(',') if r.strip()]
        ok = len(roles) == nports and sorted(roles) == sorted(want) and len(set(roles)) == len(roles)
        ck.add('ports', ok, 'error', 'no Flux metadata: --ports %s (the magnet needs %s, in file column order)' % (roles or '-', want),
               roles=roles)
        ck.add('reference', reference == 'stack_bottom', 'error',
               'no Flux metadata: --reference must be stack_bottom (reference at the stack bottom; GND_PGS / GND_RING grounded)')
        reference_text, proto = 'stack_bottom (user declared)', 'fixed_ground_pins (user declared)'
        provenance = 'user_declared'
    if ck.failed('error'):
        raise pm.ModelError('import refused: ' + '; '.join(r['message'] for r in ck.failed('error')))
    # 4. geometry (warning only)
    rd = None
    try:
        req = legs_request or pm.stored_legs_request(rec)
        rd = pm.realized_design(project, name, lib, req, interface=interface)
    except pm.ModelError as exc:
        ck.add('geometry', False, 'warning', 'no realized geometry to compare (%s)' % exc)
    geometry, differences, rows = geometry_match(cand, job, rd, lib)
    ck.rows += rows
    # 5. technology
    # every technology record must name the project PDK, and candidate and job must agree
    techs = {k: v for k, v in (('candidate', (cand or {}).get('technology')),
                               ('job', ((job or {}).get('source') or {}).get('technology'))) if v}
    names = pm.pdk_names(project)
    tech = techs.get('candidate') or techs.get('job')
    if len(techs) == 2:
        ck.add('technology', str(techs['candidate']).lower() == str(techs['job']).lower(), 'error',
               'candidate technology %s; job technology %s' % (techs['candidate'], techs['job']))
    for k, v in techs.items():
        ck.add('technology', str(v).lower() in names, 'error', '%s technology %s; project PDK %s' % (k, v, sorted(names)))
    if not techs:
        ck.add('technology', False, 'warning', 'no EM technology record (no Flux metadata): make sure the EM used the project PDK %s'
               % pm.pdk_id(project))
    qual = (job or {}).get('process_qualification')
    proc = ((job or {}).get('inputs') or {}).get('process_file') or {}
    ck.add('technology', True, 'info', 'process qualification %s; process file %s' % (qual or 'unknown', proc.get('path') or '-'))
    # 6. band
    f0, lo, hi = pm.design_band(project)
    ck.add('band', f[-1] >= 2 * f0, 'error', 'highest frequency %.4g GHz; at least 2·f0 = %.4g GHz is needed' % (f[-1] / 1e9, 2 * f0 / 1e9))
    ck.add('band', f[0] <= 0.5 * lo and f[-1] >= 3 * hi, 'warning', 'frequencies %.4g–%.4g GHz; %.4g–%.4g GHz recommended'
           % (f[0] / 1e9, f[-1] / 1e9, 0.5 * lo / 1e9, 3 * hi / 1e9))
    ck.add('band', f[0] <= LOW_F_HZ, 'warning', 'lowest frequency %.4g GHz (needs <= 0.2 GHz or 0 Hz)' % (f[0] / 1e9))
    # 7. passivity
    sv, i = passivity(s)
    ck.add('passivity', sv <= 1 + 1e-6, 'warning', 'largest singular value %.6g (%.4g GHz)' % (sv, f[i] / 1e9))
    # 8. status
    if cand is not None:
        st = cand.get('status')
        ck.add('status', st in ('ok', 'completed', None), 'warning', 'candidate status %s' % st)
        untrusted = [d for d in (net.get('ports') or {}).get('definitions') or [] if isinstance(d, dict) and d.get('untrusted')]
        ck.add('status', not untrusted, 'warning', 'ports marked untrusted: %s' % ([d.get('label') for d in untrusted] or 'none'))
    if ck.failed('error'):
        raise pm.ModelError('import refused: ' + '; '.join(r['message'] for r in ck.failed('error')))
    if reference_only:
        geometry = 'reference_only'
    # copy
    key = rd['sha256'] if rd is not None and geometry == 'exact' else digest
    folder = pm.model_dir(base, name, key) / ('em-' + digest[:12])   # per Touchstone: never overwritten
    folder.mkdir(parents=True, exist_ok=True)
    dst = folder / snp.name
    if dst.resolve() != snp:
        shutil.copyfile(str(snp), str(dst))
    blk = {'touchstone': pm.file_entry(base, dst), 'port_roles': roles, 'reference': reference_text,
           'protocol': proto, 'geometry_match': geometry, 'provenance': provenance, 'proc_qualification': qual,
           'proc': {'path': proc.get('path'), 'sha256': proc.get('sha256')} if proc else None,
           'technology': tech, 'frequencies': {'n': int(len(f)), 'min_hz': float(f[0]), 'max_hz': float(f[-1])},
           'passivity_max_sv': sv, 'checks': ck.rows, 'source': str(snp),
           'imported_utc': datetime.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ')}
    if differences:
        blk['differences'] = differences
    if geometry in ('differs', 'unverified') and (accept or provenance == 'user_declared'):
        blk['accepted'] = {'by': 'user' if accept else 'user_declared', 'geometry_match': geometry,
                           'differences': differences}
    if cand_path is not None:
        cdst = folder / cand_path.name
        shutil.copyfile(str(cand_path), str(cdst))
        blk['flux_meta'] = pm.file_entry(base, cdst)
        if job_path is not None:
            jdir = folder / job_path.parent.name
            jdir.mkdir(exist_ok=True)
            shutil.copyfile(str(job_path), str(jdir / 'job.json'))
            blk['job'] = pm.file_entry(base, jdir / 'job.json')
    if rd is not None:
        blk.update(realized_design_sha256=rd['sha256'], selection_digest=rd['selection_digest'],
                   legs=pm._legs_record(rd['legs']), digest_by=rd['digest_by'])
    else:
        blk.update(realized_design_sha256=None, selection_digest=pm.selection_digest(project, name), legs=None)
    try:
        em = snp_metrics(dst, roles, cls, [f0, 2 * f0])
        blk['metrics'] = em['points']
        blk['srf_hz'] = em['srf_hz']
        t = pm.targets(project, name, [f0, 2 * f0])
        blk['target'] = t['points']
        blk['deviation'] = deviation(em, t)
    except Exception as exc:  # noqa: BLE001 - information only
        blk['metrics_error'] = str(exc)
    rec['em'] = blk
    rec.pop('fit', None) if (rec.get('fit') or {}).get('em_touchstone_sha256') != blk['touchstone']['sha256'] else None
    if rd is not None:
        rec['legs'] = pm._legs_record(rd['legs'])
    return blk, ck.rows


def accept_em(project, name):
    """Record the user's confirmation of an EM whose geometry differs from the selection or is unverified
    (the UI confirm box, ``launch passive model em --accept``). A reference-only import cannot be accepted."""
    rec = ((pm.field(project) or {}).get('magnets') or {}).get(name) or {}
    em = rec.get('em')
    if not em:
        raise pm.ModelError('%s has no imported EM result yet' % name)
    if em.get('geometry_match') == 'reference_only':
        raise pm.ModelError('the EM result of %s was imported for reference only: import it again without --reference-only to enable it' % name)
    if em.get('geometry_match') != 'exact' and not em.get('accepted'):
        em['accepted'] = {'by': 'user', 'geometry_match': em.get('geometry_match'),
                          'differences': em.get('differences') or []}
    return em


def accept_fit(project, name):
    """Mark a fit above the error gate as accepted by the user (no second fmp run)."""
    rec = ((pm.field(project) or {}).get('magnets') or {}).get(name) or {}
    fit_blk = rec.get('fit')
    if not fit_blk:
        raise pm.ModelError('%s has no fit yet' % name)
    if not (fit_blk.get('gate') or {}).get('passed') and not fit_blk.get('accepted'):
        fit_blk['accepted'] = {'by': 'user', 'gate': fit_blk.get('gate')}
    return fit_blk


def adopt(project, project_path, name, source, lib):
    """Adopt Flux geometry: write the geometry of a Flux candidate (``c<id>-candidate.json``) or design JSON back into
    ``magnetics.<M>`` (size mode exact; only the values that differ from the structure's stock design are stored; the
    centre taps stay the topology's) and use the Flux lead as the leg length. An imported EM of the same candidate
    becomes exact. Returns {entry, realized_design_sha256, candidate_design_sha256, match, em_updated}."""
    from . import passive_select as ps
    if lib is None:
        raise pm.ModelError('Flux structure library not found: cannot adopt a Flux geometry')
    doc = read_json(source)
    design = doc.get('design') if isinstance(doc.get('design'), dict) else doc
    if not isinstance(design, dict) or not design.get('model') or not isinstance(design.get('parameters'), dict):
        raise pm.ModelError('%s holds no Flux design (design.model / design.parameters)' % source)
    mags = pm.magnets_of(project)
    if name not in mags:
        raise pm.ModelError('no magnet %s' % name)
    cls = mags[name]['class']
    model = design['model']
    if lib.structure_class(model) not in (None, cls):
        raise pm.ModelError('%s is a %s structure, %s needs a %s' % (model, lib.structure_class(model), name, cls))
    fam, var = project['family'], project['variant']
    basis = ps.flux_design(fam, var, name, {'class': cls, 'structure': model}, lib)['parameters']
    types = lib.types(model)
    taps = {ps._tap_switch(lib, model, p) for p in ('CT', 'PCT', 'SCT')} - {None}
    shared = {flux: (grp, short) for grp, rows in (lib.shared() or {}).items() for short, flux in rows.items()}
    groups = {'params': {}, 'legs': {}, 'pgs': {}, 'ring': {}}
    for k, v in design['parameters'].items():
        if k not in types or k in taps or v is None:
            continue
        if ps.normalize_value(v, types[k]) == ps.normalize_value(basis.get(k), types[k]):
            continue
        if k in shared and shared[k][0] in groups:
            groups[shared[k][0]][shared[k][1]] = v          # PGS / ring values under their registry short names
        else:
            groups['legs' if k in ps._LEG_NAMES else 'params'][k] = v
    entry = {'class': cls, 'structure': model, 'mode': 'exact'}
    entry.update({g: vals for g, vals in groups.items() if vals})
    if isinstance(design.get('layers'), dict) and design['layers']:
        entry['layers'] = dict(design['layers'])
    project.setdefault('magnetics', {})[name] = entry
    try:
        project['magnetics'] = ps.normalize(project, lib)
    except ps.SelectionError as exc:
        raise pm.ModelError(str(exc))
    field = pm.ensure_field(project, project_path)
    rec = field['magnets'].setdefault(name, {'kind': 'ideal'})
    rd = pm.realized_design(project, name, lib, {'mode': 'lead'})
    rec['legs'] = pm._legs_record(rd['legs'])
    cdig = None
    try:
        cdig = pm.design_digest({k: v for k, v in design.items() if k in ('model', 'parameters', 'layers', 'leg_pins')},
                                lib)[0]
    except (ValueError, KeyError):
        pass
    match = cdig == rd['sha256']
    em, updated = rec.get('em') or {}, False
    if em and match and em.get('flux_meta'):
        try:
            same = read_json(Path(field['base']) / em['flux_meta']['file']).get('design') == doc.get('design')
        except (OSError, ValueError):
            same = False
        if same:
            em.update(geometry_match='exact', realized_design_sha256=rd['sha256'],
                      selection_digest=rd['selection_digest'], legs=pm._legs_record(rd['legs']))
            em.pop('accepted', None)
            em.pop('differences', None)
            if rec.get('fit'):
                rec['fit'].update(realized_design_sha256=rd['sha256'], selection_digest=rd['selection_digest'],
                                  legs=pm._legs_record(rd['legs']))
                rec['fit'].pop('geometry_match', None)
            updated = True
    return {'entry': project['magnetics'].get(name), 'realized_design_sha256': rd['sha256'],
            'candidate_design_sha256': cdig, 'match': match, 'em_updated': updated,
            'warnings': rd['warnings'], 'errors': rd['errors']}


# ------------------------------------------------------------------------------------------------ fit
def fit(project, project_path, name, accept=False, timeout=900):
    """fmp segleg-fit of the imported Touchstone (``--flux-candidate`` when fmp and the import have it, else a DS
    ``fmp.segleg.ports.v1``); gate L <= 2 %, Q <= 10 % in f0 +- 50 %. Records ``fit``; returns the block."""
    field = pm.ensure_field(project, project_path)
    base = Path(field['base'])
    rec = field['magnets'].get(name) or {}
    em = rec.get('em')
    if not em:
        raise pm.ModelError('%s has no imported EM result yet (launch passive import-snp)' % name)
    tool = pm.fmp_tool()
    if not tool.get('segleg'):
        raise pm.ModelError('fmp segleg unavailable: %s' % (tool.get('reason') or tool.get('root')))
    snp = base / em['touchstone']['file']
    f0, _, _ = pm.design_band(project)
    if pm.magnets_of(project)[name]['role'] == 'tail':
        f0 = 2 * f0              # a tail / 2f magnet works at the second harmonic
    # a new folder per fit: a record of another project or an earlier fit keeps its files
    folder = snp.parent / ('fit-' + uuid.uuid4().hex[:12])
    folder.mkdir(parents=True)
    subckt = '%s_fit' % name
    args = ['segleg-fit', '--snp', snp, '--out', folder, '--name', subckt,
            '--band', '%.6g,%.6g' % (0.5 * f0 / 1e9, 1.5 * f0 / 1e9)]
    cls = pm.magnets_of(project)[name]['class']
    if em.get('flux_meta') and tool.get('flux_candidate'):
        args += ['--flux-candidate', base / em['flux_meta']['file'], '--magnet', name]
        how = 'segleg-fit --flux-candidate'
    else:
        ports = {'schema': 'fmp.segleg.ports.v1',
                 'ports': [{'name': r, 'magnet': name, 'leg': r, 'ratio': 0.0} for r in em['port_roles']],
                 'magnets': {name: {} if not tool.get('flux_candidate') else {'structure': em.get('structure')}}}
        pf = folder / 'ports.json'
        pf.write_text(json.dumps(ports, indent=1))
        args += ['--ports', pf]
        how = 'segleg-fit --ports (DS fmp.segleg.ports.v1)'
    code, doc, err = pm.run_fmp(args, timeout=timeout)
    model = folder / 'model.json'
    if code != 0 or not model.is_file():
        raise pm.ModelError('fmp segleg-fit failed (exit %s): %s' % (code, err[-600:]))
    mdl = read_json(model)
    if mdl.get('terminals') != list(em['port_roles']) + ['SUB']:
        raise pm.ModelError('fit model terminals %s differ from the EM ports %s + SUB' % (mdl.get('terminals'), em['port_roles']))
    scs = Path((mdl.get('files') or {}).get('netlist') or folder / (subckt + '.scs'))
    if not scs.is_file():
        scs = folder / (subckt + '.scs')
    wind = (mdl.get('summary') or {}).get('windings') or {}
    # a missing error (fmp null: no valid point in the focus band, e.g. beyond a self-resonance) is a failed gate,
    # never a zero
    missing = sorted('%s.%s' % (k, x) for k, w in wind.items() for x in ('L_max_focus', 'Q_max_focus')
                     if not isinstance(w.get(x), (int, float)))
    lvals = [w['L_max_focus'] for w in wind.values() if isinstance(w.get('L_max_focus'), (int, float))]
    qvals = [w['Q_max_focus'] for w in wind.values() if isinstance(w.get('Q_max_focus'), (int, float))]
    lmax = max(lvals) if lvals and not missing else None
    qmax = max(qvals) if qvals and not missing else None
    passed = bool(wind) and not missing and lmax <= FIT_GATE['L'] and qmax <= FIT_GATE['Q']
    gate_reason = None
    if not wind:
        gate_reason = 'fmp reported no winding errors'
    elif missing:
        srf = {k: (w.get('srf_emx'), w.get('srf_model')) for k, w in wind.items()}
        gate_reason = ('no valid fit error in the focus band %.4g–%.4g GHz (%s empty: no trusted point in the band, '
                       'or past self-resonance; SRF EM/model %s)' % (0.5 * f0 / 1e9, 1.5 * f0 / 1e9, ', '.join(missing),
                                          {k: tuple(None if v is None else round(v / 1e9, 3) for v in t)
                                           for k, t in srf.items()}))
    elif not passed:
        gate_reason = 'L %.2f %% / Q %.2f %% above the gate %g %% / %g %%' % (100 * lmax, 100 * qmax, 100 * FIT_GATE['L'],
                                                                   100 * FIT_GATE['Q'])
    blk = {'model': pm.file_entry(base, model), 'scs': pm.file_entry(base, scs),
           'errors': pm.file_entry(base, folder / 'errors.json') if (folder / 'errors.json').is_file() else None,
           'subckt': subckt, 'terminals': mdl['terminals'], 'how': how,
           'gate': {'L_max': lmax, 'Q_max': qmax, 'limit': FIT_GATE, 'band_hz': [0.5 * f0, 1.5 * f0], 'passed': passed,
                    'missing': missing, 'reason': gate_reason},
           'windings': {k: {x: v.get(x) for x in ('pins', 'L_max_focus', 'Q_max_focus', 'srf_emx', 'srf_model')}
                        for k, v in wind.items()},
           'em_touchstone_sha256': em['touchstone']['sha256'], 'realized_design_sha256': em.get('realized_design_sha256'),
           'selection_digest': em.get('selection_digest'), 'legs': em.get('legs'),
           'fmp': dict(pm.fmp_revision(tool['root']), script=tool['script']),
           'note': 'one port at each leg end: the leg contacts are ideally tied (as in the ideal graph)'}
    if accept and not passed:
        blk['accepted'] = {'by': 'user', 'gate': blk['gate']}
    if em.get('geometry_match') != 'exact':
        blk['geometry_match'] = em.get('geometry_match')
    rec['fit'] = blk
    return blk


# ------------------------------------------------------------------------------------------------ CLI
def cli(command, args, project, path, iface):
    lib = pm._lib(project)
    if command == 'handoff':
        p, package, rd = handoff(project, path, args.magnet, lib, pm.parse_legs(args.legs), iface)
        pm.write_project(project, path)
        out = {'handoff': str(p), 'realized_design_sha256': rd['sha256'], 'digest_by': rd['digest_by'],
               'design': package['design'], 'legs': rd['legs'], 'warnings': rd['warnings'],
               'instructions': instructions(p, package)}
        if args.open_flux:
            if lib is None:
                raise pm.ModelError('Flux not found: cannot open it')
            out['open_flux'] = open_flux(lib, p, project)
        return out, 0
    if command == 'import-snp':
        if args.reference_only and args.enable:
            raise pm.ModelError('--reference-only and --enable exclude each other: a reference import cannot be enabled '
                                '(drop --reference-only; add --accept when the geometry differs)')
        blk, rows = import_snp(project, path, args.magnet, args.snp, lib, args.flux_meta, args.reference_only,
                               args.ports, args.reference, pm.parse_legs(args.legs), accept=args.accept, interface=iface)
        out, code = {'em': blk, 'checks': rows, 'project': str(path)}, 0
        if args.enable:
            pr = pm.problems(project, args.magnet, None, 'em')
            if pr:
                code = 1
                out['enable_problems'] = pr
            else:
                pm.set_kind(project, args.magnet, 'em')
        out['enabled'] = pm.field(project)['magnets'][args.magnet].get('kind') == 'em'
        out['warnings'] = pm.warnings(project, args.magnet, None, 'em')
        pm.write_project(project, path)
        return out, code
    if command == 'fit':
        blk = fit(project, path, args.magnet, args.accept)
        code = 0
        if args.enable:
            pr = pm.problems(project, args.magnet, None, 'em_fit')
            if pr:
                code = 1
                blk = dict(blk, enable_problems=pr)
            else:
                pm.set_kind(project, args.magnet, 'em_fit')
        pm.write_project(project, path)
        return {'fit': blk, 'project': str(path)}, code
    if command == 'adopt':
        res = adopt(project, path, args.magnet, getattr(args, 'from'), lib)
        pm.write_project(project, path)
        return dict(res, project=str(path)), 0 if not res['errors'] else 1
    return None
