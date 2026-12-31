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
    """Write ``passive-models/<M>/handoff-<d8>.json`` (ds.flux_handoff.v1) and record it; returns (path, package,
    selection). The package carries no geometry (sizes are set in Flux): ``design`` = the structure (``model``) and
    only its switch parameters (PGS / GND ring, centre taps, the port layout's leg side / order), the work library
    and the cell; ``ds_handoff`` = structure, PGS / ring flags, port layout and port sides, expected ports and roles,
    work library, EM frequency hint, technology id, revisions. ``legs_request`` / ``interface`` are accepted for the
    old call form and ignored."""
    from . import passive_select as ps
    if lib is None:
        raise pm.ModelError('Flux structure library not found: cannot write a hand-off package for Flux')
    mags = pm.magnets_of(project)
    if name not in mags:
        raise pm.ModelError('no magnet %s' % name)
    cls = mags[name]['class']
    sel = _selection(project, name, lib)
    rec_field = pm.ensure_field(project, project_path)
    base = Path(rec_field['base'])
    rec = rec_field['magnets'].setdefault(name, {'kind': 'ideal'})
    sel_digest = pm.selection_digest(project, name)
    key = pm.canonical_sha({'magnet': name, 'structure': sel['structure'], 'layout': sel['layout'], 'flags': sel['flags']})
    d8 = key[:8]
    short = re.sub(r'[^A-Za-z0-9_]', '_', Path(project_path).stem)[:24] or 'P'
    from . import worklib
    wl = worklib.from_project(project, site_fallback=False)
    # with a work library Flux builds the EM cell in it (the Library Manager shows it next to the generated cells)
    design = {'model': sel['structure'], 'parameters': dict(sel['flags']),
              'library': wl['library'] if wl else 'DS_EM_' + short, 'cell': '%s_%s' % (name, d8)}
    pins = {'inductor': {'P': 'L1', 'N': 'L2', 'CT': 'CTAP'}}.get(cls, {r: r for r in XFMR_ROLES})
    roles = expected_roles(project, name, cls)
    shared = lib.shared() or {}
    flag_of = {flux: (grp, short) for grp, rows in shared.items() for short, flux in rows.items()}
    groups = {'pgs': {}, 'ring': {}}
    for flux_name, value in sel['flags'].items():
        grp, short_name = flag_of.get(flux_name, (None, None))
        if grp in groups:
            groups[grp][short_name] = value
    package = {'schema': HANDOFF_SCHEMA, 'design': design, 'ds_handoff': {
        'id': str(uuid.uuid4()), 'created_utc': datetime.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ'),
        'project': str(Path(project_path).resolve()), 'family': project['family'], 'variant': project['variant'],
        'magnet': name, 'class': cls, 'geometry': 'none',          # the value Flux reads as "no geometry"
        'geometry_note': 'DS sends no geometry: the structure defaults or your own sizes in Flux apply',
        'structure': sel['structure'], 'pgs': groups['pgs'], 'ring': groups['ring'],
        'taps': {p: bool(r['on']) for p, r in ps.tap_policy(project['family'], project['variant'], name, lib).items()},
        'legs': {'layout': sel['layout'], 'ports': sel['ports']},
        'selection_digest': sel_digest, 'handoff_digest': key,
        'expected_ports': {'roles': roles, 'pins': [pins[r] for r in roles], 'protocol': 'fixed_ground_pins',
                           'grounds': 'GND_PGS / GND_RING are ground pins, not ports (left undriven)'},
        'em_hint': em_hint(project),
        'technology': {'id': pm.pdk_id(project)},
        'workspace': worklib.handoff_block(wl),
        'ds': _ds_revision(), 'flux_seen': {'path': str(lib.path), 'commit': lib.provenance().get('revision'),
                                            'dirty': lib.provenance().get('dirty')}}}
    folder = base / pm.DIR / name
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / ('handoff-%s.json' % d8)
    path.write_text(json.dumps(package, indent=1, ensure_ascii=False) + '\n')
    rec['handoff'] = dict(pm.file_entry(base, path), id=package['ds_handoff']['id'], selection_digest=sel_digest,
                          handoff_digest=key, structure=sel['structure'])
    return path, package, sel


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


_LAUNCHED = {}          # pid -> Popen of the Flux GUIs this Studio started (launch_state polls them)
FLUX_LOG_LINE = re.compile(r'^Flux launch log:\s*(\S.*)$', re.M)


def flux_command(lib):
    """argv that starts the Flux GUI of ``lib``: its ``launch.sh`` (Flux picks its own Python), else ``app.py`` with
    $VCO_FLUX_PYTHON or the Studio's own interpreter (never a bare ``python3``: on an old system that is a Python
    Flux refuses, and the window never appears)."""
    import sys
    folder = Path(lib.path)
    script = folder / 'launch.sh'
    if script.is_file():
        return ['bash', str(script)]
    return [os.environ.get('VCO_FLUX_PYTHON') or sys.executable, '-B', str(folder / 'app.py')]


def open_flux(lib, path, project=None):
    """Start the Flux GUI detached: ``launch.sh --design FILE`` when this Flux takes it, else plain (the user loads
    the package with the menu Load JSON). The binding's workspace goes along (TFGEN_WORKSPACE / TFGEN_CDS_LIB); site
    ``tools.flux.lock: true`` runs it under the site sim_lock_command. Flux's output goes to a launch log (never
    discarded): :func:`launch_state` tells whether it is still running or failed, with the command and the tail of
    its stderr. Returns {started, command, design_arg, env, message, pid, log}."""
    from . import site
    from .fluxlink import scratch_dir
    folder = Path(lib.path)
    takes = lib.app_design_arg()
    cmd = flux_command(lib)
    if takes:
        # absolute: Flux's launcher changes into its own folder before it reads the file
        cmd += ['--design', str(Path(path).expanduser().resolve())]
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
    log = scratch_dir() / ('flux-launch-%s-%s.log' % (datetime.datetime.now().strftime('%Y%m%d-%H%M%S'),
                                                      uuid.uuid4().hex[:6]))
    out = {'command': cmd, 'design_arg': takes, 'env': env, 'log': str(log), 'folder': str(folder)}
    try:
        with log.open('wb') as handle:
            handle.write(('$ %s\n' % ' '.join(cmd)).encode())
            handle.flush()
            proc = subprocess.Popen(cmd, cwd=str(folder), stdin=subprocess.DEVNULL, stdout=handle,
                                    stderr=subprocess.STDOUT, start_new_session=True, env=dict(os.environ, **env))
    except OSError as exc:
        return dict(out, started=False, pid=None,
                    message='Flux failed to start: %s\ncommand: %s' % (exc, ' '.join(cmd)))
    _LAUNCHED[proc.pid] = proc
    return dict(out, started=True, pid=proc.pid, message=msg)


def running_flux():
    """Process ids of the Flux GUIs this Studio started that are still open."""
    return [pid for pid, proc in _LAUNCHED.items() if proc.poll() is None]


def _tail(path, lines=15):
    try:
        text = Path(path).read_text(encoding='utf-8', errors='replace')
    except OSError:
        return ''
    return '\n'.join(text.rstrip().splitlines()[-lines:])


def launch_state(opened, wait=0.0):
    """State of a Flux GUI started by :func:`open_flux` (``wait``: seconds to wait for it to exit): {running,
    returncode, failed, tail (its output), flux_log (Flux's own launch log) and flux_log_tail, message}. A Flux that
    exits with a non-zero code failed to open (wrong Python, Tk / display, configuration, missing files ...)."""
    import time
    proc = _LAUNCHED.get((opened or {}).get('pid'))
    if proc is None:
        return {'running': False, 'returncode': None, 'failed': not (opened or {}).get('started'),
                'message': (opened or {}).get('message', ''), 'tail': '', 'flux_log': None, 'flux_log_tail': ''}
    end = time.time() + max(0.0, wait)
    code = proc.poll()
    while code is None and time.time() < end:
        time.sleep(0.1)
        code = proc.poll()
    if code is not None:
        _LAUNCHED.pop(proc.pid, None)
    tail = _tail(opened['log'])
    found = FLUX_LOG_LINE.search(tail) or FLUX_LOG_LINE.search(_tail(opened['log'], 10000))
    flux_log = found.group(1).strip() if found else None
    state = {'running': code is None, 'returncode': code, 'failed': code not in (None, 0), 'tail': tail,
             'flux_log': flux_log, 'flux_log_tail': _tail(flux_log) if flux_log else ''}
    if state['failed']:
        state['message'] = failure_text(opened, state)
    elif code == 0:
        state['message'] = 'Flux exited (code 0)'
    else:
        state['message'] = 'Flux is running (pid %s)' % proc.pid
    return state


def failure_text(opened, state):
    """The text of a Flux launch failure: command, exit code, the tail of its output and of Flux's launch log."""
    parts = ['Flux did not open (exit code %s).' % state.get('returncode'),
             'Command: ' + ' '.join(opened.get('command') or []),
             'Folder: %s' % opened.get('folder')]
    if opened.get('env'):
        parts.append('Environment: ' + ', '.join('%s=%s' % kv for kv in sorted(opened['env'].items())))
    parts.append('Output (%s):\n%s' % (opened.get('log'), '\n'.join((state.get('tail') or '(none)').splitlines()[-12:])))
    if state.get('flux_log_tail'):
        parts.append('Flux launch log (%s), last lines:\n%s' % (state['flux_log'],
                                                                 '\n'.join(state['flux_log_tail'].splitlines()[-6:])))
    return '\n'.join(parts)


def instructions(path, package):
    hint = package['ds_handoff']['em_hint']
    exp = package['ds_handoff']['expected_ports']
    return ['Load the hand-off package %s in Flux (opened with --design, or Load JSON) and check the target library and '
            'technology' % path,
            'The package names the structure, its PGS / GND ring and centre-tap switches and the leg side only: set the '
            'size (turns, width, diameter, metals) in Flux',
            'Layout page Generate → Sweep page Sync → EMX Settings (%.3g–%.3g GHz, with a point <= 0.2 GHz) → Run single EMX'
            % (hint['f_min_hz'] / 1e9, hint['f_max_hz'] / 1e9),
            'EMX ports: %s (roles %s); GND_PGS / GND_RING are ground pins, left undriven (not ports)'
            % (', '.join(exp['pins']), ', '.join(exp['roles'])),
            'Then click "Import EM result…" here and choose the .sNp (and the c<id>-candidate.json next to it when '
            'there is one)']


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


# ------------------------------------------------------------------------------------------------ file port names
_PORT_LINE = re.compile(r'^port\s*\[?\s*(\d+)\s*\]?\s*[:=]?\s*([A-Za-z_][\w:]*)\s*$', re.I)
_PORT_LIST = re.compile(r'^port\s*(?:names?|order)\s*[:=]\s*(.+)$', re.I)


def emx_command_ports(text):
    """{'names': [...] in Touchstone order, 'labels': {name: label}, 'grounded': [...]} of an EMX command line
    (``emx ... -p P=L1 --port=N=L2 [-i P ...]``), or None. EMX writes the solved ports sorted by name (case
    insensitive): ``--port=P=L1 --port=N=L2 --port=CT=CTAP`` gives the columns CT, N, P. Defined ports that are not
    solved (``-x``, or left out of the ``-i`` list) are held at 0 V (the fixed-ground-pin protocol)."""
    import shlex
    try:
        toks = shlex.split(text)
    except ValueError:
        toks = text.split()
    if not any(Path(t).name.startswith('emx') for t in toks):
        return None
    defined, labels, inc, exc = [], {}, [], []
    i = 0
    while i < len(toks):
        t = toks[i]
        val = None
        for short, long_, bucket in (('-p', '--port', 'p'), ('-i', '--include', 'i'), ('-x', '--exclude', 'x')):
            if t in (short, long_) and i + 1 < len(toks):
                val, kind = toks[i + 1], bucket
                i += 1
                break
            if t.startswith(long_ + '='):
                val, kind = t[len(long_) + 1:], bucket
                break
            if t.startswith(short) and len(t) > 2 and not t.startswith('--'):
                val, kind = t[2:], bucket
                break
        i += 1
        if val is None:
            continue
        if kind == 'p':
            name, _, spec = val.partition('=')
            if name and name not in defined:
                defined.append(name)
                labels[name] = (spec.split(':')[0].split(',')[0] if spec else name)
        elif kind == 'i':
            inc.append(val)
        else:
            exc.append(val)
    if not defined:
        return None
    solved = [n for n in defined if (n in inc if inc else True) and n not in exc]
    return {'names': sorted(solved, key=lambda n: n.lower()), 'labels': {n: labels[n] for n in solved},
            'grounded': [labels[n] for n in defined if n not in solved]}


def _log_header(path, nports):
    """Port names of the first Y / S matrix print-out (column header after a ``Frequency ...:`` line) of an EMX log."""
    try:
        lines = path.read_text(errors='replace').splitlines()[:4000]
    except OSError:
        return None
    for k, line in enumerate(lines[:-1]):
        if line.strip().lower().startswith('frequency'):
            names = lines[k + 1].split()
            if len(names) == nports and all(re.fullmatch(r'[A-Za-z_][\w]*', n) for n in names):
                return names
    return None


def touchstone_ports(snp, nports=None):
    """Port names of a Touchstone file, in column order, and where they came from: comment lines in the file
    (``! Port 1 = P``, ``! Port names: P N CT``, or an EMX command line written with ``--include-command-line``),
    else an EMX command line (a ``*.sh`` / ``*.cmd`` / ``*.log`` beside the file that names it) or the column header
    of an EMX log beside the file whose EMX command line names it (else the user declares the order). Returns {'names', 'labels', 'grounded', 'source'} or None when the file does not
    say. ``labels`` maps a port name to its layout label (pin) when an EMX command line gives it."""
    snp = Path(snp)
    m = re.search(r'\.s(\d+)p$', snp.name, re.I)
    nports = nports or (int(m.group(1)) if m else None)
    try:
        text = snp.read_text(errors='replace')
    except OSError:
        return None
    numbered, listed, command = {}, None, None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith('#') or (line and not line.startswith('!')):
            if numbered or listed or command:
                break
            continue
        body = line.lstrip('!').strip()
        hit = _PORT_LINE.match(body)
        if hit:
            numbered[int(hit.group(1))] = hit.group(2)
            continue
        hit = _PORT_LIST.match(body)
        if hit:
            listed = [x for x in re.split(r'[\s,]+', hit.group(1).strip()) if x]
            continue
        if command is None and re.search(r'(^|[\s/])emx\S*\s', body + ' '):
            command = emx_command_ports(body)
    if numbered and sorted(numbered) in (list(range(1, len(numbered) + 1)), list(range(len(numbered)))):
        names = [numbered[k] for k in sorted(numbered)]
        if command:
            return dict(command, names=names, source='Touchstone comment (port list) + EMX command line')
        return {'names': names, 'labels': {}, 'grounded': [], 'source': 'Touchstone comment (port list)'}
    if listed:
        return {'names': listed, 'labels': (command or {}).get('labels', {}), 'grounded': (command or {}).get('grounded', []),
                'source': 'Touchstone comment (port names)'}
    if command:
        return dict(command, source='EMX command line in the Touchstone file')
    for side in sorted(snp.parent.glob('*')):
        if side == snp or side.suffix.lower() not in ('.sh', '.cmd', '.log', '.txt') or not side.is_file():
            continue
        try:
            body = side.read_text(errors='replace')[:200000]
        except OSError:
            continue
        for line in body.splitlines():
            if _writes(line, snp.name):
                cmd = emx_command_ports(line)
                if cmd and (nports is None or len(cmd['names']) == nports):
                    return dict(cmd, source='EMX command line in %s' % side.name)
    for side in [snp.with_suffix('.log'), snp.parent / 'emx.log']:
        # a log's column header counts only when the same log runs EMX on this very file (its name on the EMX
        # command line); a generic log beside it may belong to another run: then the user declares the order
        if side.is_file() and nports and _names_output(side, snp.name):
            names = _log_header(side, nports)
            if names:
                return {'names': names, 'labels': {}, 'grounded': [], 'source': 'column header of %s' % side.name}
    return None


def _names_output(log, name):
    """Does ``log`` hold an EMX command line that writes the Touchstone file ``name``?"""
    try:
        text = log.read_text(errors='replace')[:200000]
    except OSError:
        return False
    return any(_writes(line, name) for line in text.splitlines())


def _writes(line, name):
    """Is ``line`` an EMX command line that names the Touchstone file ``name`` (a whole path component)?"""
    return bool(re.search(r'(^|[\s/])emx\S*\s', line)
                and re.search(r'(^|[\s/=\'"])%s([\s\'"]|$)' % re.escape(name), line))


def file_roles(found, want):
    """Roles of the file's ports ({names, labels} of :func:`touchstone_ports`) for a magnet that needs ``want``:
    a port maps by its layout label (L1 -> P, L2 -> N, CTAP -> CT) or by its own name when that is a role. None when
    a port cannot be mapped or the roles are not exactly ``want``."""
    if not found:
        return None
    roles = []
    for name in found['names']:
        cands = [found.get('labels', {}).get(name), name]
        role = next((label_role(c) for c in cands if c and label_role(c) in want), None)
        if role is None:
            role = next((c.upper() for c in cands if c and c.upper() in want), None)
        roles.append(role)
    if None in roles or sorted(roles) != sorted(want) or len(set(roles)) != len(roles):
        return None
    return roles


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


def geometry_match(cand, job, sel):
    """(``exact`` | ``differs`` | ``unverified``, differences, check rows) of an EM candidate against the DS selection
    (docs/PASSIVE.md "EM"). DS keeps no geometry, so only what the selection fixes is compared: the structure, the PGS
    / GND ring switches, the centre-tap switches and the port layout's leg values (``sel`` from
    passive_select.selection_flags). Equal -> ``exact``; anything else is a warning that lists the differences; the
    user may enable the EM after confirming it (``--accept``). Sizes chosen in Flux never make a difference."""
    rows = []
    if cand is None:
        return 'unverified', [], [dict(check='geometry', ok=False, level='warning',
                                       message='no Flux metadata: the EM structure cannot be verified (ports and reference declared by the user)')]
    if sel is None:
        return 'unverified', [], []
    design = cand.get('design') or {}
    params = design.get('parameters') or {}
    diff = []
    if design.get('model') != sel['structure']:
        diff.append('structure: EM %s ≠ selected %s' % (design.get('model'), sel['structure']))
    else:
        for k, want in sorted(sel['flags'].items()):
            # an absent PGS / ring switch is on (magnetic port revision 2)
            got = params.get(k, True if k.endswith('_enabled') else None)
            if got is None:
                continue
            same = bool(got) == bool(want) if isinstance(want, bool) or isinstance(got, bool) else got == want
            if not same:
                diff.append('%s: EM %r ≠ selected %r' % (k, got, want))
    if not diff:
        rows.append(dict(check='geometry', ok=True, level='warning',
                         message='EM structure %s with the selected switches%s; sizes are Flux\'s' % (
                             sel['structure'], ' (%s)' % ', '.join('%s=%s' % kv for kv in sorted(sel['flags'].items()))
                             if sel['flags'] else '')))
        return 'exact', [], rows
    rows.append(dict(check='geometry', ok=False, level='warning', differences=diff,
                     message='EM structure / switches differ from the DS selection: %s; usable after a confirmation, or '
                             '"Adopt Flux structure" writes them into the selection' % '; '.join(diff[:8])))
    return 'differs', diff, rows


def _selection(project, name, lib):
    """passive_select.selection_flags of a magnet's current selection (structure, port layout, switches)."""
    from . import passive_select as ps
    entry, _st, _stock = pm._entry(project, name, lib)
    return ps.selection_flags(project['family'], project['variant'], name, entry, lib)


def _has_ground(project, name, lib):
    """True when the magnet cell has a GND pin (PGS or ring switched on; an absent switch is on)."""
    try:
        flags = _selection(project, name, lib)['flags']
    except (pm.ModelError, ValueError, KeyError):
        return True
    return bool(flags.get('pgs_enabled', True) or flags.get('ring_enabled', True))


def _enabled_grounds(project, name, lib):
    """Ground pins of the magnet cell by its selected switches: GND_PGS with the PGS on, GND_RING with the ring on
    (an absent switch is on; both when the selection cannot be read)."""
    try:
        flags = _selection(project, name, lib)['flags']
    except (pm.ModelError, ValueError, KeyError):
        return list(GROUND_PINS)
    return [pin for pin, key in zip(GROUND_PINS, ('pgs_enabled', 'ring_enabled')) if flags.get(key, True)]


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
    protocol_mismatch = None                  # shield / ring grounds left floating in the EMX run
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
        found = touchstone_ports(snp, nports)
        auto = file_roles(found, want)
        roles = [r.strip() for r in (ports or '').split(',') if r.strip()]
        if found:
            ck.add('ports', True, 'info', 'file port order %s (%s)%s' % (
                ', '.join('%s=%s' % (n, found['labels'][n]) if found.get('labels', {}).get(n) not in (None, n) else n
                          for n in found['names']), found['source'],
                (' → roles %s' % ', '.join(auto)) if auto else ': the roles cannot be read from the names'),
                   names=found['names'], file_roles=auto)
        if not roles and auto:
            roles = list(auto)                  # the file says which column is which
        ok = len(roles) == nports and sorted(roles) == sorted(want) and len(set(roles)) == len(roles)
        ck.add('ports', ok, 'error', 'no Flux metadata: ports %s (the magnet needs %s, in file column order%s)' % (
            roles or '-', want, '' if found else '; the file does not name its ports: declare them'), roles=roles)
        if ok and auto and roles != auto:
            ck.add('ports', False, 'error', 'the declared ports %s do not match the file port order %s (%s)'
                   % (', '.join(roles), ', '.join(auto), found['source']))
        ground_pins = [g for g in (found or {}).get('grounded') or []]
        if found and found.get('labels'):
            missing = [g for g in GROUND_PINS if g not in ground_pins and g not in found['labels'].values()]
            enabled = _enabled_grounds(project, name, lib)
            missing = [g for g in missing if g in enabled]
            floating = bool(missing)
            ck.add('reference', not floating, 'warning',
                   'shield / ring pins held at 0 V in the EM run: %s%s' % (
                       ', '.join(ground_pins) or 'none', ('; %s not defined as an EMX port (left floating) while the '
                                                          'PGS / ring is on: protocol mismatch, the result is kept for '
                                                          'reference only (rerun EMX with them grounded)'
                                                          % ', '.join(missing)) if floating else ''))
            if floating:
                protocol_mismatch = missing
        ck.add('reference', reference == 'stack_bottom', 'error',
               'no Flux metadata: --reference must be stack_bottom (reference at the stack bottom; GND_PGS / GND_RING '
               'held at 0 V, not S-parameter ports)')
        reference_text, proto = 'stack_bottom (user declared)', 'fixed_ground_pins (user declared)'
        provenance = 'user_declared'
    if ck.failed('error'):
        raise pm.ModelError('import refused: ' + '; '.join(r['message'] for r in ck.failed('error')))
    # 4. structure / switches (warning only; DS keeps no geometry)
    sel = None
    try:
        sel = _selection(project, name, lib)
    except (pm.ModelError, ValueError, KeyError) as exc:
        ck.add('geometry', False, 'warning', 'no DS selection to compare (%s)' % exc)
    geometry, differences, rows = geometry_match(cand, job, sel)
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
    pv = passivity(s)
    i = pv['worst_index']
    sv = float(max(pv['max_singular']))
    ck.add('passivity', pv['passive'], 'warning', 'min eig(I - S^H S) %.3g at %.4g GHz (passive at >= -%g); largest '
           'singular value %.9g' % (pv['min_eig'][i], f[i] / 1e9, pv['tolerance'], sv))
    # 8. status
    if cand is not None:
        st = cand.get('status')
        ck.add('status', st in ('ok', 'completed', None), 'warning', 'candidate status %s' % st)
        untrusted = [d for d in (net.get('ports') or {}).get('definitions') or [] if isinstance(d, dict) and d.get('untrusted')]
        ck.add('status', not untrusted, 'warning', 'ports marked untrusted: %s' % ([d.get('label') for d in untrusted] or 'none'))
    if ck.failed('error'):
        raise pm.ModelError('import refused: ' + '; '.join(r['message'] for r in ck.failed('error')))
    if reference_only or protocol_mismatch:
        geometry = 'reference_only'
    if protocol_mismatch:
        proto = 'protocol mismatch: %s floating in the EMX run' % ', '.join(protocol_mismatch)
    # copy
    key = digest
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
    if protocol_mismatch:
        blk['protocol_mismatch'] = {'floating': protocol_mismatch,
                                    'note': 'reference only: rerun EMX with the shield / ring pins grounded'}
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
    blk.update(realized_design_sha256=None, selection_digest=pm.selection_digest(project, name), legs=None,
               structure=(sel or {}).get('structure'))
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
    return blk, ck.rows


def accept_em(project, name):
    """Record the user's confirmation of an EM whose geometry differs from the selection or is unverified
    (the UI confirm box, ``launch passive model em --accept``). A reference-only import cannot be accepted."""
    rec = ((pm.field(project) or {}).get('magnets') or {}).get(name) or {}
    em = rec.get('em')
    if not em:
        raise pm.ModelError('%s has no imported EM result yet' % name)
    if em.get('protocol_mismatch'):
        raise pm.ModelError('the EM result of %s left %s floating (protocol mismatch): reference only; rerun EMX with '
                            'them grounded' % (name, ', '.join(em['protocol_mismatch'].get('floating') or [])))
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
    """Adopt the Flux structure: write the structure, PGS / GND ring switches and port layout of a Flux candidate
    (``c<id>-candidate.json``) or design JSON into ``magnetics.<M>`` (DS keeps no geometry: the sizes stay in Flux;
    the centre taps stay the topology's). An imported EM of the same candidate becomes exact. Returns {entry,
    selection, match, em_updated, errors}."""
    from . import passive_select as ps
    if lib is None:
        raise pm.ModelError('Flux structure library not found: cannot adopt a Flux structure')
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
    params = design['parameters']
    entry = {'class': cls, 'structure': model}
    for grp, keys in ps.TOPOLOGY_KEYS.items():
        if grp == 'legs':
            continue
        for short in keys:
            flux = (lib.shared() or {}).get(grp, {}).get(short)
            if flux and isinstance(params.get(flux), bool):
                entry.setdefault(grp, {})[short] = params[flux]
    full = ps.flux_design(fam, var, name, {'class': cls, 'structure': model}, lib)['parameters']
    lay = ps.layout_of(lib, model, dict(full, **params))
    if lay and lay.get('id'):
        entry['legs'] = {'layout': lay['id']}
    project.setdefault('magnetics', {})[name] = entry
    try:
        project['magnetics'] = ps.normalize(project, lib)
    except ps.SelectionError as exc:
        raise pm.ModelError(str(exc))
    field = pm.ensure_field(project, project_path)
    rec = field['magnets'].setdefault(name, {'kind': 'ideal'})
    sel = _selection(project, name, lib)
    match, diff, _rows = geometry_match({'design': design}, None, sel)
    em, updated = rec.get('em') or {}, False
    if em and match == 'exact' and em.get('flux_meta'):
        try:
            same = read_json(Path(field['base']) / em['flux_meta']['file']).get('design') == doc.get('design')
        except (OSError, ValueError):
            same = False
        if same:
            em.update(geometry_match='exact', selection_digest=pm.selection_digest(project, name))
            em.pop('accepted', None)
            em.pop('differences', None)
            if rec.get('fit'):
                rec['fit'].update(selection_digest=em['selection_digest'])
                rec['fit'].pop('geometry_match', None)
            updated = True
    return {'entry': project['magnetics'].get(name), 'selection': sel, 'match': match == 'exact',
            'differences': diff, 'em_updated': updated, 'errors': []}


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
        p, package, sel = handoff(project, path, args.magnet, lib)
        pm.write_project(project, path)
        out = {'handoff': str(p), 'design': package['design'], 'structure': sel['structure'],
               'layout': sel['layout'], 'geometry': 'set in Flux (the package carries no geometry)',
               'instructions': instructions(p, package)}
        if args.open_flux:
            if lib is None:
                raise pm.ModelError('Flux not found: cannot open it')
            opened = open_flux(lib, p, project)
            # a Flux that cannot start exits within seconds: report it (command, its output) instead of a silent
            # success
            state = launch_state(opened, wait=8.0) if opened['started'] else {'failed': True,
                                                                              'message': opened['message']}
            out['open_flux'] = dict(opened, state={k: v for k, v in state.items() if k != 'tail'},
                                    output_tail=state.get('tail'))
            if state.get('failed'):
                return out, 1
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
