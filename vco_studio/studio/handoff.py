"""Hand a generated design over to the layout side (Layout RCopt) through the tool contract v1.

* :func:`build_profile` writes a run profile (schema ``vco.run.profile.v1``, data/schemas/) for one generated design:
  design facts only - structure (family / variant / installed packs), design directory, layout inputs, EMX f_max,
  the Studio's own identity, run root. Run policy and other tools' pins are added by Layout RCopt. Paths are absolute; templates are logical ``pack:`` references when an external layout pack is registered.
* :func:`launch_rcopt` starts ``lrcopt gui --profile P --page flow`` in its own session (setsid): it never blocks the
  caller and survives the Studio window.
* :func:`read_status` reads the ``vco.tool.status.v1`` file RCopt keeps in its run directory (read only).
* The Studio exposes the profile on the Design hand-off page.

Nothing here designs, simulates or hashes paths. The packs registry is only read. DS stays usable without RCopt:
when site ``tools.lrcopt`` is absent the button is disabled with the reason and the way to configure it.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
from pathlib import Path

from ..kernel.common import ROOT, optional, write_json

PROFILE_SCHEMA = 'vco.run.profile.v1'
STATUS_SCHEMA = 'vco.tool.status.v1'
CONTRACT = 'vco.tool.contract.v1.7'
CONTRACT_FIELDS = {'hierarchy': '§27.14', 'tool': 'v1'}
DEFAULT_CELL = 'VCO_DUT'
BLOCK = 'vco'
STALE_S = 30                      # contract v1.1: no heartbeat for 30 s = lost
PAGES = ('flow', 'passive', 'setup', 'hierarchy', 'verification')
CONFIG_HINT = ('In the site profile selected by $VCO_SITE, set '
               'tools.lrcopt.root to the Layout RCopt installation. You can also set tools.lrcopt.python.')


class NotConfigured(RuntimeError):
    """RCopt (or another tool of the hand-off) is not configured in the site profile."""


# ------------------------------------------------------------------------------------------------ site / tools

def _site():
    from ..kernel import site
    return site.load()


def _tool_entry(name):
    """A site ``tools`` entry as a dict ({} when absent): a plain string is the tool root."""
    value = (_site().get('tools') or {}).get(name)
    if not value:
        return {}
    if isinstance(value, str):
        return {'root': value}
    return dict(value) if isinstance(value, dict) else {}


def _abs(value):
    if not value:
        return None
    text = str(value).replace('@repo', str(ROOT))
    p = Path(text).expanduser()
    return os.path.abspath(str(p if p.is_absolute() else ROOT / p))     # no symlink resolution (python links)


def _git(root, *args):
    try:
        # cwd=, not `git -C` (git 1.8 on CentOS 7 has no -C)
        out = subprocess.run(['git', *args], cwd=str(root), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() if out.returncode == 0 and out.stdout.strip() else None


def _repo(root, **extra):
    if not root:
        return None
    out = {'root': str(root), 'commit': _git(root, 'rev-parse', 'HEAD')}
    if out['commit']:
        out['dirty'] = bool(_git(root, 'status', '--porcelain', '--untracked-files=no'))
    out.update({k: v for k, v in extra.items() if v is not None})
    return out


def lrcopt_config():
    """{'root', 'bin', 'python'} of the configured Layout RCopt, or raise NotConfigured with the reason."""
    entry = _tool_entry('lrcopt')
    if not entry.get('root'):
        raise NotConfigured('Layout RCopt is missing from the site profile. ' + CONFIG_HINT)
    root = Path(_abs(entry['root']))
    exe = Path(_abs(entry['bin'])) if entry.get('bin') else root / 'bin' / 'lrcopt'
    if not (exe.is_file() and os.access(exe, os.X_OK)):
        raise NotConfigured('The command %s from tools.lrcopt is unavailable. %s' % (exe, CONFIG_HINT))
    python = _abs(entry.get('python')) if entry.get('python') else None
    return {'root': str(root), 'bin': str(exe), 'python': python}


def tools_section():
    """The profile ``tools`` section: the Studio's own identity only (repository and commit, Python, site file).

    Other tools' locations, pinned revisions and run policy are not design facts: Layout RCopt adds them
    (``lrcopt profile new --from-ds``), and each tool reports its own identity through ``describe``."""
    from ..kernel import site
    s = site.load()
    tools = {'ds': _repo(ROOT), 'python': site.python()}
    if s.get('_file'):
        tools['site'] = s['_file']
    return {k: v for k, v in tools.items() if v}


# ------------------------------------------------------------------------------------------------ design facts

def _read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def design_facts(generated_dir):
    """family, variant, graph_hash of a generated design directory (project.json + manifest.json)."""
    g = Path(generated_dir).expanduser().resolve()
    if not (g / 'manifest.json').is_file() or not (g / 'project.json').is_file():
        raise ValueError('Generated design needs project.json and manifest.json in %s' % g)
    project, manifest = _read(g / 'project.json'), _read(g / 'manifest.json')
    return {'generated_dir': str(g), 'family': project['family'], 'variant': project['variant'],
            'design_id': manifest.get('physical_identity'), 'graph_hash': manifest.get('graph_hash'), 'project': project}


def find_interface(generated_dir):
    """An existing split interface of the design (generated/interface.json, generated/native/interface.json)."""
    g = Path(generated_dir)
    for p in (g / 'interface.json', g / 'native' / 'interface.json'):
        if p.is_file():
            return str(p.resolve())
    return None


def find_f_max(generated_dir):
    """(f_max_hz, source, file) for EMX: the frozen code table of the task (``lut``) else the task spec band (``spec``),
    else a spec.json next to the design; (None, None, None) when none is found. Nothing is simulated."""
    return find_band(generated_dir)[:3]


def _center(spec, band):
    c = (spec or {}).get('center_hz')
    return float(c) if isinstance(c, (int, float)) else None


def find_band(generated_dir):
    """(f_max_hz, source, file, f_min_hz, f0_hz) from the same source as :func:`find_f_max` (contract v1.1: f_min / f0
    optional; f0 only when the spec states center_hz, else the reader takes it from the code table)."""
    g = Path(generated_dir).resolve()
    for d in [g, *g.parents][:6]:
        task = d / 'task.json'
        if not task.is_file():
            continue
        try:
            state = _read(task)
        except (OSError, ValueError):
            break
        freeze, fz, _other = freeze_record(g) if (g / 'manifest.json').is_file() else (None, None, None)
        rng = (fz or {}).get('frequency_range_hz')
        if rng and freeze.parent == d:
            return float(max(rng)), 'lut', str(freeze), float(min(rng)), _center(state.get('spec'), rng)
        band = (state.get('spec') or {}).get('frequency_band_hz')
        if band:
            return float(max(band)), 'spec', str(task), float(min(band)), _center(state.get('spec'), band)
        break
    for d in (g, g.parent):
        spec = d / 'spec.json'
        if spec.is_file():
            try:
                doc = _read(spec)
            except (OSError, ValueError):
                doc = {}
            band = doc.get('frequency_band_hz')
            if band:
                return float(max(band)), 'spec', str(spec), float(min(band)), _center(doc, band)
    return None, None, None, None, None


def layout_template(family, variant, base_variant=None):
    """(reference, absolute path, source) of the layout template; the reference is ``pack:<family>.layout/...`` when the
    layout pack has it, or (None, None, None) when the external tool resolves its own template."""
    from ..kernel import packs
    pack = packs.get(packs.pack_id(family, 'layout'))
    if pack is not None:
        for v in (variant, base_variant):
            if not v:
                continue
            try:
                path = pack.template(v)
            except (FileNotFoundError, ValueError):
                continue
            return pack.ref(path.relative_to(pack.dir.resolve()).as_posix()), str(path), 'pack'
    return None, None, None


def layout_variants(family, variant):
    """Layout variants selectable for a schematic variant: itself plus layout-only variants whose base is it."""
    from ..kernel import packs
    out = [variant]
    pack = packs.get(packs.pack_id(family, 'layout'))
    if pack is not None:
        out += [v['id'] for v in pack.variants() if v.get('base_variant') == variant and v['id'] != variant]
    return out


def _base_variant(family, variant, schematic_variant):
    """base_variant when ``variant`` exists only on the layout side."""
    from ..kernel import packs
    if variant == schematic_variant:
        return None
    pack = packs.get(packs.pack_id(family, 'layout'))
    if pack is not None:
        try:
            return pack.variant(variant).get('base_variant') or schematic_variant
        except ValueError:
            pass
    return schematic_variant


# ------------------------------------------------------------------------------------------------ profile

def schema():
    return _read(ROOT / 'data' / 'schemas' / (PROFILE_SCHEMA + '.schema.json'))


def validate(profile):
    """Errors of a profile ([] = valid) against data/schemas/vco.run.profile.v1.schema.json."""
    from ..kernel.schemacheck import validate as check
    return check(profile, schema())


def design_pdk(project):
    """(registry id, binding dict) of a generated design: the id the design's binding declares (pdk.id /
    fabrication.pdk), else the project ``pdk`` field; (None, binding) when neither names a PDK."""
    from ..kernel import pdkreg
    b = project.get('binding')
    if isinstance(b, str):
        try:
            b = _read(Path(b) if Path(b).is_absolute() else ROOT / b)
        except (OSError, ValueError):
            b = None
    b = b if isinstance(b, dict) else {}
    pid, how = pdkreg.binding_pdk_id(b)
    if how not in ('declared', 'fabrication'):
        pid = pdkreg.canonical(project.get('pdk')) or (str(project['pdk']).lower() if project.get('pdk') else None)
    return pid, b



def freeze_record(generated_dir):
    """(file, record, other) of the freeze evidence of a generated design: the ``freeze.json`` or ``delivery.json`` of a folder
    above it that names its design_id; (None, None, the first one of another design or None) without. Folders only tell
    where to look: a task copied or moved with its design keeps its evidence."""
    from ..kernel.identities import matches_physical
    from ..kernel.receiptio import design_id
    g = Path(generated_dir).resolve()
    manifest, other = _read(g / 'manifest.json'), None
    for folder in [g, *g.parents][:6]:
        for name in ('freeze.json', 'delivery.json'):
            file = folder / name
            if not file.is_file():
                continue
            try:
                doc = _read(file)
                known = design_id(doc) or (doc.get('netlist') or {}).get('physical_identity')
            except (OSError, ValueError, AttributeError):
                continue
            if name == 'delivery.json' and doc.get('schema') != 'vco.delivery.v1' or not known:
                continue
            if matches_physical(g, manifest, known):
                return file, doc, None
            other = other or file
    return None, None, other


def freeze_state(generated_dir):
    """Freeze qualification and verification verdict of the task that holds the design (records only, never blocks):
    {'qualification', 'provisional', 'file', 'candidate', 'verification': {...} | None, 'warnings': [...]}."""
    out = {'qualification': None, 'provisional': None, 'file': None, 'candidate': None, 'verification': None,
           'warnings': []}
    file, freeze, other = freeze_record(generated_dir)
    if freeze is None:
        out['warnings'].append('The generated design has no recorded freeze evidence%s.'
                               % (': %s belongs to another design' % other if other else ''))
        return out
    from ..kernel.receiptio import qualification
    q = ({k: freeze[k] for k in ('provisional', 'qualification')} if file.name == 'delivery.json' else qualification(freeze))
    out.update(q, file=str(file), candidate=freeze.get('candidate'), main_codes_complete=freeze.get('main_codes_complete'))
    if q['provisional']:
        out['warnings'].append('The freeze evidence is provisional.')
    task = file.parent if file.name == 'freeze.json' else file.parent.parent
    vfile = task / 'verification' / 'status.json'
    if vfile.is_file():
        try:
            vs = _read(vfile)
        except (OSError, ValueError):
            vs = {}
        stages = {k: (v or {}).get('status') for k, v in vs.items() if isinstance(v, dict)}
        failed = [k for k, v in vs.items() if isinstance(v, dict) and (v.get('status') == 'failed'
                  or (isinstance(v.get('summary'), dict) and v['summary'].get('pass') is False))]
        out['verification'] = {'file': str(vfile), 'stages': stages, 'failed': failed,
                               'passed': not failed and stages.get('pvt') == 'done'}
        if failed:
            out['warnings'].append('Verification failed (%s)' % ', '.join(failed))
        elif stages.get('pvt') != 'done':
            out['warnings'].append('Verification is incomplete (PVT: %s)' % stages.get('pvt'))
    else:
        out['warnings'].append('No verification status file is present.')
    return out


def handoff_notes(generated_dir):
    """Warnings shown next to the button (never block): freeze / verification state and the f_max source."""
    notes = list(freeze_state(generated_dir)['warnings'])
    src = find_band(generated_dir)[1]
    if src == 'spec':
        notes.append('The spec supplies the upper frequency bound.')
    elif src is None:
        notes.append('The maximum frequency is unknown. Provide a spec or a frozen code table.')
    return notes


def passive_selection(project):
    """{'selection': record, 'switch': {magnet: spec}} of a project's ``magnetics`` (None without)."""
    if not project.get('magnetics'):
        return None
    from ..kernel import fluxlink, passive_select
    try:
        lib = passive_select.library_for(project)
    except (fluxlink.FluxUnavailable, OSError):
        lib = None
    rec = passive_select.record(project, lib)
    if rec is None:
        return None
    return {'selection': rec, 'switch': passive_select.switch_specs(project, lib) or None}


def partition(facts, cell=DEFAULT_CELL):
    """The one part of the design that is drawn, in the form of an ``ic.block.v1`` partition (contract v1.7): Active_TOP and
    Passive_TOP of one cell (chain ``split``), with the roles of its magnets (words of vco_shared.roles, each once)."""
    from ..kernel.packaged_file import FILENAME, from_generated
    file = Path(facts['generated_dir']) / FILENAME
    modules = (_read(file) if file.is_file() else {}).get('modules') or []
    if not any('role' in m for m in modules):                # a design from before the module roles
        modules = from_generated(facts['generated_dir'])['modules']
    return {'id': 'top', 'cell': cell, 'chain': 'split',
            'magnets': list(dict.fromkeys(m['role'] for m in modules if m.get('kind') == 'inductor'))}


def defaults(part):
    """The checks of a hand-off nobody chose: DRC, and the capacitance under the coil legs when there are magnets."""
    return {'drc': True, 'leg_caps': bool(part['magnets'])}


def build_profile(generated_dir, run_root, variant=None, interface=None, cell=DEFAULT_CELL, created_by='ds',
                  force=False, no_emx=False, drc=True, leg_caps=None):
    """Build a vco.run.profile.v1 for the external layout tool and RCopt.
    ``drc`` / ``leg_caps`` ask the layout flow for DRC and for the capacitance between the coil legs and the devices under
    them; ``leg_caps`` None: when the design has magnets (:func:`defaults`).
    ``force`` is accepted for compatibility. Layout capability checks belong to the external tool."""
    from ..kernel import packs
    facts = design_facts(generated_dir)
    family, schem_variant = facts['family'], facts['variant']
    variant = variant or schem_variant
    base = _base_variant(family, variant, schem_variant)
    ref, tpath, tsource = layout_template(family, variant, base)
    f_max, f_src, f_file, f_min, f0 = find_band(facts['generated_dir'])
    structure = {'family': family, 'variant': variant,
                 'packs': [p.provenance() for p in (packs.get(packs.pack_id(family, 'schematic')),
                                                    packs.get(packs.pack_id(family, 'layout'))) if p is not None]}
    if base:
        structure['base_variant'] = base
    iface = _abs(interface) if interface else find_interface(facts['generated_dir'])
    part = partition(facts, cell or DEFAULT_CELL)
    if leg_caps is None:
        leg_caps = defaults(part)['leg_caps']
    profile = {
        'schema': PROFILE_SCHEMA, 'created_by': created_by,
        'created': dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec='seconds'),
        'structure': structure,
        'design': {'generated_dir': facts['generated_dir'], 'block': BLOCK, 'design_id': facts['design_id'],
                   'graph_hash': facts['graph_hash'], 'pdk': design_pdk(facts['project'])[0]},
        'partitions': [part],
        # design facts, and the two checks of the hand-off; other run policy (hierarchy, run name) and the tool pins
        # are added by Layout RCopt
        'layout': dict({'interface': iface, 'template': ref, 'template_source': tsource, 'template_path': tpath,
                   'options': None, 'cell': cell or DEFAULT_CELL},
                  drc=bool(drc), leg_caps=bool(leg_caps)),
        'passive': dict({'reuse': None, 'tune': None}, **({'emx': 'none'} if no_emx else {})),
        'emx': {'f_max_hz': f_max, 'f_max_source': f_src, 'f_max_file': f_file, 'f_min_hz': f_min, 'f0_hz': f0,
                'options': None},
        'run': {'root': str(Path(run_root).expanduser().resolve())},
        'tools': tools_section(),
        'contract': dict(CONTRACT_FIELDS),
        'freeze': freeze_state(facts['generated_dir']),
    }
    from ..kernel.schematic_bus import control_ports, member_aliases

    graph_path = Path(facts['generated_dir']) / 'graph.json'
    if graph_path.is_file():
        graph = _read(graph_path)
        profile['design'].update(control_ports=control_ports(graph), control_bit_aliases=member_aliases(graph))
    sel = passive_selection(facts['project'])
    if sel:
        # docs/PASSIVE.md: the Studio's magnetic structure choice; ``switch`` is a ``--passive-switch`` document
        # consumed by the external layout tool, including the ground shield and ring settings.
        profile['passive'].update(sel)
    errors = validate(profile)
    if errors:
        raise ValueError('Profile does not satisfy %s: %s' % (PROFILE_SCHEMA, '; '.join(errors[:8])))
    return profile


def write_profile(generated_dir, out_root=None, profile_out=None, run_root=None, **kw):
    """Write the profile; returns (profile path, profile). Default location:
    ``<out_root>/handoff/<timestamp>-<family>-<variant>/profile.json`` with run root ``<that dir>/rcopt``."""
    facts = design_facts(generated_dir)
    if profile_out:
        path = Path(profile_out).expanduser().resolve()
        if path.exists():
            raise FileExistsError('Profile already exists at %s. Choose another --profile-out.' % path)
        path.parent.mkdir(parents=True, exist_ok=True)
    else:
        from ..kernel import site
        base = Path(out_root).expanduser().resolve() if out_root else site.runs_root().resolve()
        stamp = dt.datetime.now().strftime('%Y%m%d-%H%M%S')
        name = '%s-%s-%s' % (stamp, facts['family'], kw.get('variant') or facts['variant'])
        folder = base / 'handoff' / name
        n = 1
        while True:
            try:
                folder.mkdir(parents=True, exist_ok=False)
                break
            except FileExistsError:
                n += 1
                folder = base / 'handoff' / ('%s-%d' % (name, n))
        path = folder / 'profile.json'
    run_root = run_root or (path.parent / 'rcopt' if path.name == 'profile.json' else path.with_suffix('.run'))
    profile = build_profile(facts['generated_dir'], run_root, **kw)
    try:
        # run root beside the profile: also as a relative path, so RCopt finds it after both moved together
        profile['run']['root_rel'] = Path(profile['run']['root']).relative_to(path.parent).as_posix()
    except ValueError:
        pass
    plan = smoke_plan(facts['generated_dir'], path)         # refuses before anything is written
    profile['design']['packaged'] = write_packaged(facts['generated_dir'], path, profile['layout']['cell'],
                                                   profile['layout']['interface'])
    if plan and not plan[0].exists():
        write_json(*plan)
    profile['design']['smoke_plan'] = str(plan[0]) if plan else None
    errors = validate(profile)
    if errors:
        raise ValueError('Profile does not satisfy %s: %s' % (PROFILE_SCHEMA, '; '.join(errors[:8])))
    tmp = path.with_name('.' + path.name + '.tmp')
    tmp.write_text(json.dumps(profile, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    os.replace(tmp, path)
    return path, profile


def smoke_plan(generated_dir, profile_path):
    """(path, document) of ``smoke-plan.json`` (``<stem>.smoke-plan.json``) beside the profile: the cheapest measurement that
    tells whether a netlist of the design works, before or after layout. None when the measure layer is not installed or refuses
    the design. Another file of that name is the user's: FileExistsError. The plan is no artifact of the design and is not listed
    in artifacts.json."""
    plan = optional('measure.plan')
    if plan is None:
        return None
    from ..measure.points import PointError
    profile_path = Path(profile_path)
    out = profile_path.with_name('smoke-plan.json' if profile_path.name == 'profile.json' else profile_path.stem + '.smoke-plan.json')
    try:
        doc = plan.smoke(generated_dir)
    except (plan.PlanError, PointError, KeyError) as exc:
        import warnings
        warnings.warn('no smoke plan: %s' % exc)
        return None
    if out.exists():
        try:
            same = _read(out) == doc
        except (OSError, ValueError):
            same = False
        if not same:
            raise FileExistsError('%s exists and is another file. Nothing was written. Choose another folder or name for the '
                                  'profile: its measurement plan goes beside it.' % out)
    return out, doc


def write_packaged(generated_dir, profile_path, cell, interface=None):
    """Write the design's ds.packaged.v1 file beside the profile (``packaged.json``, or ``<stem>.packaged.json`` next
    to a profile with another name) for the external layout tool: the split view follows ``interface`` when it can be
    read, else the logical split. Returns {'path', 'sha256', 'split'} or {'error'}; never blocks the hand-off."""
    from ..kernel import packaged_file
    profile_path = Path(profile_path)
    out = profile_path.with_name(packaged_file.FILENAME if profile_path.name == 'profile.json'
                                 else profile_path.stem + '.' + packaged_file.FILENAME)
    doc = None
    if interface:
        try:
            doc = _read(interface)
        except (OSError, ValueError):
            doc = None
    try:
        info = packaged_file.write(generated_dir, out, cell=cell, interface=doc)
    except Exception as exc:  # noqa: BLE001 - recorded in the profile, the hand-off goes on
        return {'error': '%s: %s' % (type(exc).__name__, exc)}
    return {'path': info['path'], 'sha256': info['sha256'], 'split': info['split'],
            'interface': bool(doc)}


def read_profile(path):
    p = Path(path).expanduser().resolve()
    doc = _read(p)
    if not isinstance(doc, dict) or doc.get('schema') != PROFILE_SCHEMA:
        raise ValueError('Expected a %s file at %s' % (PROFILE_SCHEMA, p))
    return doc


# ------------------------------------------------------------------------------------------------ launch

def rcopt_command(profile_path, page='flow'):
    """(argv, env) that opens the RCopt page for a profile."""
    if page not in PAGES:
        raise ValueError('Choose an RCopt page from %s' % ' | '.join(PAGES))
    cfg = lrcopt_config()
    env = dict(os.environ)
    if cfg['python']:
        env['LRCOPT_PYTHON'] = cfg['python']
    # compatibility with launchers that predate the profile (the profile carries the same facts)
    env['LRCOPT_VCO_ROOT'] = str(ROOT)
    site_file = _site().get('_file')
    if site_file:
        env['VCO_SITE'] = site_file
    return [cfg['bin'], 'gui', '--profile', str(Path(profile_path).resolve()), '--page', page], env


def launch_rcopt(profile_path, page='flow'):
    """Start RCopt in a new session (setsid, own process group, stdin closed, output to a log beside the profile).
    Returns a launch record (also written as launch-rcopt.json beside the profile); never waits for the GUI."""
    argv, env = rcopt_command(profile_path, page)
    folder = Path(profile_path).resolve().parent
    log = folder / 'lrcopt-gui.log'
    with open(log, 'ab') as stream:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT, env=env,
                                cwd=str(folder), start_new_session=True, close_fds=True)
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        pgid = proc.pid
    record = {'schema': 'vco.tool.launch.v1', 'tool': 'lrcopt', 'argv': argv, 'pid': proc.pid, 'pgid': pgid,
              'log': str(log), 'profile': str(Path(profile_path).resolve()), 'page': page,
              'started': dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec='seconds')}
    (folder / 'launch-rcopt.json').write_text(json.dumps(record, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    record['process'] = proc
    return record


def availability(generated_dir, stale=False):
    """(enabled, reason) of the Design hand-off button."""
    if not generated_dir or not (Path(generated_dir) / 'manifest.json').is_file():
        return False, 'Generate circuit files or open an existing profile.'
    if stale:
        return False, 'Generate the circuit files again to hand off the current design.'
    try:
        lrcopt_config()
    except NotConfigured as exc:
        return False, str(exc)
    return True, 'Save a run profile and open the Layout RCopt Flow page.'


# ------------------------------------------------------------------------------------------------ status (read only)

def status_file(run_root):
    """The newest status.json of a run root (run_root/status.json or run_root/*/status.json), or None."""
    root = Path(run_root)
    found = [p for p in [root / 'status.json', *root.glob('*/status.json')] if p.is_file()]
    return max(found, key=lambda p: p.stat().st_mtime) if found else None


def read_status(run_root):
    """Summary of the RCopt status file under a run root (``{'state': 'absent'}`` before RCopt has started)."""
    path = status_file(run_root) if run_root else None
    if path is None:
        return {'state': 'absent', 'text': 'Layout RCopt has not written its status file.', 'progress': None}
    try:
        doc = _read(path)
    except (OSError, ValueError) as exc:
        return {'state': 'unreadable', 'text': 'Cannot read the status file: %s' % exc, 'progress': None, 'file': str(path)}
    if doc.get('schema') != STATUS_SCHEMA:
        return {'state': 'unknown', 'text': 'Expected %s at %s' % (STATUS_SCHEMA, path), 'progress': None, 'file': str(path)}
    stages = doc.get('stages') or []
    current = next((s for s in stages if s.get('state') == 'running'), None)
    if current is None:
        current = next((s for s in stages if s.get('state') == 'failed'), None)
    done = sum(1 for s in stages if s.get('state') in ('done', 'cached', 'skipped'))
    stage_text = ('%s（%s）' % (current.get('label') or current.get('id'), current.get('id'))) if current else '—'
    progress = doc.get('progress')
    stale = False
    if doc.get('state') in ('running', 'waiting_lock', 'queued') and doc.get('heartbeat'):
        try:
            beat = dt.datetime.fromisoformat(str(doc['heartbeat']).replace('Z', '+00:00'))
            now = dt.datetime.now(beat.tzinfo) if beat.tzinfo else dt.datetime.now()
            stale = (now - beat).total_seconds() > STALE_S
        except ValueError:
            pass
    text = '%s · Stage %s · %d/%d complete%s' % (doc.get('state'), stage_text, done, len(stages),
                                              (' · %.0f%%' % (100 * progress)) if isinstance(progress, (int, float)) else '')
    if stale:
        text += ' · No update for %d seconds' % STALE_S
    if doc.get('message'):
        text += '\n' + str(doc['message'])
    if doc.get('error'):
        text += '\nError: ' + str(doc['error'])
    return {'state': doc.get('state'), 'stage': current.get('id') if current else None, 'done': done,
            'total': len(stages), 'progress': progress, 'heartbeat': doc.get('heartbeat'), 'stale': stale, 'text': text,
            'file': str(path)}


# ------------------------------------------------------------------------------------------------ Studio widget

def apply_profile(app, profile_path):
    """Open the design recorded by a validated run profile."""
    if app.busy:
        raise ValueError('A task is running: open the profile when it has ended, or cancel it')
    profile = read_profile(profile_path)
    generated = Path(profile['design']['generated_dir'])
    facts = design_facts(generated)
    for key, text in (('graph_hash', 'graph hash'), ('design_id', 'design id')):
        if profile['design'].get(key) not in (None, facts[key]):
            raise ValueError('The hand-off profile %s differs from the generated design' % text)
    app.apply_project(facts['project'])
    app.generated_dir = generated
    app.generated_revision = app.revision
    app.handoff_panel.refresh()
    app.handoff_panel.follow(profile_path, profile)
    app.pages.select(app.handoff_page)
    return profile


# ------------------------------------------------------------------------------------------------ CLI

def _probe(fn):
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 - a probe never fails describe
        return {'available': False, 'reason': '%s: %s' % (type(exc).__name__, exc)}


def _probe_flux():
    from ..kernel import fluxlink
    found = fluxlink.discover()
    if not found.get('path'):
        return {'available': False, 'reason': found.get('error') or fluxlink.NOT_FOUND, 'source': found.get('source'),
                'needed_by': ['passive handoff', 'passive adopt', 'passive quick']}
    return {'available': True, 'path': str(found['path']), 'source': found.get('source'),
            'commit': _git(found['path'], 'rev-parse', 'HEAD'),
            'needed_by': ['passive handoff', 'passive adopt', 'passive quick']}


def _probe_fmp():
    from ..kernel import site
    value = os.environ.get('VCO_FMP') or site.tool_path('fmp')
    if not value:
        return {'available': False, 'reason': 'no fmp (set $VCO_FMP or site tools.fmp)',
                'needed_by': ['passive fit', 'native export schematic_fit / config_fit']}
    return {'available': Path(value).expanduser().exists(), 'path': str(value),
            'needed_by': ['passive fit', 'native export schematic_fit / config_fit']}


def _probe_executable(name, finder, needed_by):
    path = finder()
    return {'available': bool(path), 'path': str(path) if path else None, 'needed_by': needed_by}


def _probe_rcopt():
    try:
        cfg = lrcopt_config()
    except NotConfigured as exc:
        return {'available': False, 'reason': str(exc), 'needed_by': ['to-layout --launch']}
    return {'available': True, 'bin': cfg['bin'], 'needed_by': ['to-layout --launch']}


def optional_tools():
    """Cheap probes of the optional tools (no tool is started): {name: {available, path | reason, needed_by}}."""
    from ..kernel import pdk, site
    return {'flux': _probe(_probe_flux), 'fmp': _probe(_probe_fmp),
            'virtuoso': _probe(lambda: _probe_executable('virtuoso', lambda: pdk._cadence_tool('virtuoso'),
                                                         ['native export --execute', 'native netlist-post'])),
            'spectre': _probe(lambda: _probe_executable('spectre', site.spectre,
                                                        ['simulate', 'postcal', 'flow-measure'])),
            'lrcopt': _probe(_probe_rcopt)}


COMMANDS = {
    'gui': {'usage': 'launch gui [--profile P] [--page %s] [--workspace W] [--project J] [--runtime R]',
            'inputs': ['profile (vco.run.profile.v1)'], 'outputs': []},
    'generate': {'usage': 'launch generate --project P --out DIR',
                 'inputs': ['project.json'], 'outputs': ['DIR/manifest.json', 'DIR/graph.json', 'DIR/packaged.json',
                                                         'DIR/circuit.scs']},
    'to-layout': {'usage': 'launch to-layout --design D (--profile-out P | --out-root O) [--run-root R] [--launch] [--page P] '
                           '[--layout-variant V] [--interface I] [--no-drc] [--no-leg-caps] [--no-emx]',
                  'inputs': ['generated design directory', 'interface.json (vco.interface.v1, optional)'],
                  'outputs': ['profile.json (vco.run.profile.v1)', 'packaged.json (ds.packaged.v1)',
                              'smoke-plan.json (ic.measure.plan.v1)', 'artifacts.json (ic.artifacts.v1)']},
    'project-edit': {'usage': 'launch project-edit --project P --out P2 [--set KEY=VALUE] [--override SUBCKT/INST:PARAM=VALUE]',
                     'inputs': ['project.json'], 'outputs': ['P2 (project.json)']},
    'schematic cdl': {'usage': 'launch schematic cdl GENERATED --out F [--cell C] [--hierarchy flat|split] [--decap-from R]',
                      'inputs': ['generated design directory', 'DECAP receipt or interface.json (optional)'],
                      'outputs': ['F (CDL)', 'F stem .lvsbox.svrf', '.hcells', '.names.json', '.mos_models.json']},
    'schematic packaged': {'usage': 'launch schematic packaged GENERATED --out F [--cell C] [--interface I]',
                           'inputs': ['generated design directory', 'interface.json (optional)'],
                           'outputs': ['F (ds.packaged.v1)']},
    'native export': {'usage': 'launch native export GENERATED --cell C --output O [--library L] [--workspace W] '
                               '[--hierarchy flat|split] [--interface I] [--snp S] [--segmented-fit M] '
                               '[--flux-interface F] [--decap-from R] [--magnet-views V] [--no-layout] [--execute]',
                      'inputs': ['generated design directory', 'interface.json (vco.interface.v1)', 'Touchstone',
                                 'segmented-fit model.json', 'DECAP receipt'],
                      'outputs': ['O/native-receipt.json', 'O/active-cells.json (split)', 'O/status.json',
                                  'O/artifacts.json (ic.artifacts.v1)'],
                      'status': True},
    'native netlist-post': {'usage': 'launch native netlist-post RECEIPT --interface I --output O [--extraction E] [--leg-caps C] [--dry-run]',
                            'inputs': ['native-receipt.json (verified split export)',
                                       'interface.json with the Active extraction and Passive nport',
                                       'Active_TOP av_extracted view (written by the extraction tool)',
                                       'extract_list.json of the extraction (optional)',
                                       'leg_over_active.json of the layout generator (optional)'],
                            'outputs': ['O/netlist-post.json', 'O/post_netlist/dut.scs',
                                        'O/post_netlist/post.json (vco.post_netlist.v1)', 'O/status.json',
                                        'O/artifacts.json (ic.artifacts.v1)'],
                            'status': True},
    'native workspace': {'usage': 'launch native workspace RECEIPT [--output O] [--workspace W] [--profile P]',
                         'inputs': ['native-receipt.json'], 'outputs': ['O (Virtuoso workspace entry)']},
    'postcal': {'usage': 'launch postcal --netlist N --frequency-guesses G --main K... --vdd V --output O '
                         '[--project J] [--lut L] [--vdc X | --bias-table B] [--spec S] [--workers W] [--dry-run]',
                'inputs': ['split Spectre deck', 'frequency guesses JSON', 'LUT JSON', 'project.json'],
                'outputs': ['O/evidence.csv', 'O/lut-delta.json', 'O/source.json', 'O/status.json'],
                'status': True},
    'passive handoff': {'usage': 'launch passive handoff PROJECT --magnet M [--interface I] [--open-flux]',
                        'inputs': ['project.json'], 'outputs': ['ds.flux_handoff.v1 package'], 'requires': ['flux']},
    'passive import-snp': {'usage': 'launch passive import-snp PROJECT SNP --magnet M [--flux-meta C | --ports P,N,CT --reference R] '
                                    '[--accept] [--enable]',
                           'inputs': ['Touchstone', 'Flux candidate JSON (optional)'], 'outputs': ['project.json']},
    'passive adopt': {'usage': 'launch passive adopt PROJECT --magnet M --from F',
                      'inputs': ['Flux candidate or design JSON'], 'outputs': ['project.json'], 'requires': ['flux']},
    'passive fit': {'usage': 'launch passive fit PROJECT --magnet M [--accept] [--enable]', 'inputs': ['Touchstone'], 'outputs': ['segmented model'],
                    'requires': ['fmp']},
    'describe': {'usage': 'launch describe --json', 'inputs': [], 'outputs': []},
    # commands that run external EDA tools (Spectre / Virtuoso)
    'simulate': {'usage': 'launch simulate GENERATED [--output O] [--timeout S]', 'inputs': ['generated design directory'],
                 'outputs': ['O/result.json', 'O/receipt.json']},
    'bank-ac': {'usage': 'launch bank-ac GENERATED --output O [--bank B] [--codes C] [--freq-ghz F]',
                'inputs': ['generated design directory'],
                'outputs': ['O/result.json', 'O/matrix_samples.json', 'O/provenance.json']},
    'representative': {'usage': 'launch representative GENERATED --output O --codes C',
                       'inputs': ['generated design directory', 'codes JSON'],
                       'outputs': ['O/representative-evaluation.json']},
    'optimize': {'usage': 'launch optimize GENERATED --output O --variables V [--budget N]',
                 'inputs': ['generated design directory', 'variables JSON'], 'outputs': ['O/receipt.json']},
    'flow-init': {'usage': 'launch flow-init --spec S --workspace TASK', 'inputs': ['spec JSON'], 'outputs': ['TASK/task.json (vco.task.v2)']},
    'flow-measure': {'usage': 'launch flow-measure TASK CANDIDATE [--timeout S]', 'inputs': ['design task'],
                     'outputs': ['TASK/task.json (paths of the result.json files)']},
    'flow-sweep': {'usage': 'launch flow-sweep TASK CANDIDATE --codes C [--timeout S]',
                   'inputs': ['design task', 'codes JSON'],
                   'outputs': ['TASK/task.json (paths of the result.json files)']},
    'flow-converge': {'usage': 'launch flow-converge TASK CANDIDATE --results R', 'inputs': ['design task', 'results JSON'],
                      'outputs': ['TASK/task.json (paths of the result.json files)']},
    'flow-calibrate': {'usage': 'launch flow-calibrate TASK CANDIDATE [--codes C]', 'inputs': ['design task'],
                       'outputs': ['TASK/calibration/cal_NNNN/calibration.json']},
    'loopgain': {'usage': 'launch loopgain GENERATED --output O', 'inputs': ['generated design directory'],
                 'outputs': ['O/loopgain.json']},
    'tank-scan': {'usage': 'launch tank-scan --project J --output O', 'inputs': ['project.json'],
                  'outputs': ['O/tankscan.json']},
    'cm-test': {'usage': 'launch cm-test --project J --output O --codes C --f-ghz F', 'inputs': ['project.json'],
                'outputs': ['O/cmtest.json']},
    'autosize': {'usage': 'launch autosize --pdk P --family F --f0-ghz F0 --power-mw P --output O [--skip STEP,...] [...]',
                 'inputs': ['PDK binding'],
                 'outputs': ['O/autosize.json', 'O/design/state.json', 'O/design/steps/NNN-<step>/step.json', 'O/status.json'],
                 'status': True},
    # the design flow (flow table: launch step list): the default policy over the steps, or one step
    'run': {'usage': 'launch run --task T | --design D [--until STEP] [--from STEP] [--skip STEP,...] [--use SLOT=STRATEGY] '
                     '[--set cell.KEY=VALUE]',
            'inputs': ['design task (launch flow-init) or design directory of a cell'],
            'outputs': ['T/design/state.json', 'T/design/steps/NNN-<step>/step.json', 'T/design/work/autosize.json',
                        'T/delivery/delivery.json (full chain)', 'T/status.json (--design: D/status.json)'],
            'status': True},
    'step run': {'usage': 'launch step run [STEP] --task T [--managed] [--set KEY=VALUE] [--skip] [--rerun]',
                 'inputs': ['design task or design directory'],
                 'outputs': ['T/design/state.json', 'T/design/steps/NNN-<step>/step.json', 'T/status.json'], 'status': True},
    'step list': {'usage': 'launch step list [--task T | --family F [--variant V]] [--chain full|design]',
                  'inputs': [], 'outputs': ['the flow table: stages, steps, skippable, strategy slots (stdout JSON)']},
    'campaign': {'usage': 'launch campaign GRID --outdir O', 'inputs': ['grid JSON'],
                 'outputs': ['O/results.jsonl', 'O/cells/<key>/autosize.json']},
    'verify': {'usage': 'launch verify --stage pvt|mc|postsim ...', 'inputs': ['design task'],
               'outputs': ['TASK/verification/status.json']},
    'pdk onboard': {'usage': 'launch pdk onboard --out B [--workspace W] [--from BASE] [--roles R]',
                    'inputs': ['Virtuoso workspace directory', 'role selections JSON'], 'outputs': ['B (PDK binding JSON)']},
    'worklib set': {'usage': 'launch worklib set PROJECT --cds-lib F --library L [--no-probe]',
                    'inputs': ['project.json', 'cds.lib'], 'outputs': ['project.json']},
    'tb': {'usage': 'launch tb --project J [--open-ui] [--output O]', 'inputs': ['project.json (bound work library)'],
           'outputs': ['O/generated', 'O/handoff (TB Generator request)']},
    'mco-variables': {'usage': 'launch mco-variables EXPORT_DIR [--design D] [--lut L] [--output F]',
                      'inputs': ['native export directory', 'generated design directory (optional)', 'LUT JSON (optional)'],
                      'outputs': ['F (ds.mco_variables.v1)']},
    'deliver': {'usage': 'launch deliver TASK [--candidate C] [--output O] [--provisional]', 'inputs': ['design task'],
                'outputs': ['O/delivery.json', 'O/lut.json']},
    'pack list': {'usage': 'launch pack list [--json]', 'inputs': [], 'outputs': ['pack rows (stdout JSON)']},
    'pack install': {'usage': 'launch pack install SOURCE [--to ROOT] [--trust-code]', 'inputs': ['pack zip or folder'], 'outputs': []},
    'pack export': {'usage': 'launch pack export ID --out ZIP', 'inputs': [], 'outputs': ['ZIP']},
    'caplab-export': {'usage': 'launch caplab-export GENERATED --output O [--port P,N]', 'inputs': ['generated design directory'],
                      'outputs': ['O/action.json', 'O/result.json', 'O/receipt.json', 'O/caplab-workbook.json']},
    'z11': {'usage': 'launch z11 GENERATED --output O --freq-ghz F [--port P,N]', 'inputs': ['generated design directory'],
            'outputs': ['O/action.json', 'O/receipt.json', 'O/impedance.json', 'O/network.json (Z11 Studio)']},
    'isf': {'usage': 'launch isf --project J [--level L-a|L-b|L-c|L-d] [--output O] [--gm I] [--open-ui]', 'inputs': ['project.json'],
            'outputs': ['O/generated', 'O/explorer/action.json', 'O/explorer/result.json']},
    'tool-run': {'usage': 'launch tool-run ACTION', 'inputs': ['action.json (vco.tool-action.v1; caplab, isf)'],
                 'outputs': ['result.json beside it (vco.tool-result.v1)']},
    'pdk ids': {'usage': 'launch pdk ids [--out F]', 'inputs': [], 'outputs': ['F (ic.pdk_ids.v1)']},
    'pdk profile': {'usage': 'launch pdk profile [--runtime-root DIR] [--out F]', 'inputs': [],
                    'outputs': ['F (native runtime profile for native export --profile)']},
    'pack resolve': {'usage': 'launch pack resolve REF [REF ...]', 'inputs': [],
                     'outputs': ['paths of the references (vco.pack.resolve.v1, stdout JSON)']},
}

# contract v1.5 items 1 and 4: the lock resource of the external tool a command runs, and who applies the command
# wrapper: 'tool' = the command puts it in front of each external process; 'caller' = one bounded solver command that
# never locks by itself (the caller runs the whole command under its lock; autosize and verify do so internally).
_RESOURCES = {'spectre': {'tool': ('postcal', 'autosize', 'campaign', 'verify', 'run', 'step run', 'flow-measure', 'flow-sweep',
                                   'flow-converge', 'flow-calibrate'),
                          'caller': ('simulate', 'bank-ac', 'representative', 'optimize', 'loopgain', 'tank-scan', 'cm-test')},
              'virtuoso': {'tool': ('native export', 'native netlist-post', 'pdk onboard', 'worklib set', 'tb', 'isf', 'tool-run'),
                           'caller': ()}}
for _entry in COMMANDS.values():
    _entry.update(external_eda=False, resources=[], wrapped_by=None)
for _resource, _users in _RESOURCES.items():
    for _who, _names in _users.items():
        for _name in _names:
            COMMANDS[_name].update(external_eda=True, resources=[_resource], wrapped_by=_who)
# the design flow also runs batch Virtuoso in its delivery steps (schematic, tb, maestro)
for _name in ('run', 'step run'):
    COMMANDS[_name]['resources'] = ['spectre', 'virtuoso']
for _entry in COMMANDS.values():
    _entry['eda'] = _entry['external_eda']          # former name, kept for callers that read it


def _flow_stages():
    """The stages of the design flow (flow table, vco_studio/autodesign/flowtable.py) as status.json of `launch run` / `step run` /
    `autosize` reports them; their steps are in each stage's `steps`."""
    T = optional('autodesign.flowtable')
    return [] if T is None else [{'id': s['id'], 'label': s['zh'], 'label_en': s['en'], 'kind': 'sim', 'role': s['role'], 'command': 'run', 'steps': list(s['steps'])}
            for s in T.stages('full')]


def describe():
    """``launch describe --json``: the tool self-description of the contract v1.7 (``consumes`` / ``produces`` of the
    commands: tool_exchange)."""
    from ..kernel import site
    from ..kernel.cliutil import COMMAND_WRAPPER_ENV
    from ..kernel.site import version
    from ..kernel import catalog, cli_ext, pdkreg
    from . import tool_exchange
    tools = optional_tools()
    commands = {k: dict(v, usage=v['usage'] % '|'.join(GUI_PAGES) if k == 'gui' else v['usage'], **tool_exchange.of(k))
                for k, v in COMMANDS.items() if cli_ext.missing(v['usage'].split()[1]) is None}
    # these also answer under the automatic design's own entry (./autodesign describe --json)
    for row in commands.values():
        if row['usage'].split()[1] in cli_ext.owned('autodesign'):
            row['provided_by'] = 'autodesign'
    wrapper = os.environ.get(COMMAND_WRAPPER_ENV)
    commit = _git(ROOT, 'rev-parse', 'HEAD')
    return {
        'tool': 'ds', 'name': 'VCO Design Studio', 'version': version(),
        'commit': commit,
        'dirty': bool(_git(ROOT, 'status', '--porcelain', '--untracked-files=no')) if commit else None,
        'contract': CONTRACT, 'contract_revision': '1.7',
        'blocks': [{'block': 'vco', 'pdks': pdkreg.ids(),
                    'structures': ['%s/%s' % (f['id'], v['id']) for f in catalog.list_studio_families() for v in f['variants']]}],
        'kinds': ['schematic'],
        'depends': tool_exchange.depends(),
        'commands': commands,
        'pages': list(GUI_PAGES),
        # the artifacts the window shows, and the command that opens it on one
        'open': [{'kind': 'run_profile', 'argv': ['gui', '--profile', '{path}']}, {'kind': 'design_dir', 'argv': ['gui', '--project', '{path}']}],
        # kind sim: started by the console or the user only; schematic: a native Virtuoso export, not a simulation
        'stages': [s for s in [{'id': 'native_export', 'label': 'Native schematic export', 'kind': 'schematic', 'role': 'export',
                    'command': 'native export'},
                   {'id': 'netlist_post', 'label': 'Post-layout netlist (config_post)', 'kind': 'sim', 'role': 'netlist',
                    'command': 'native netlist-post'},
                   {'id': 'postcal', 'label': 'Post-layout code calibration', 'kind': 'sim', 'role': 'measure', 'command': 'postcal'}]
                  + _flow_stages() if s['command'] in commands],
        'requires': {'profile_fields': ['schema', 'design.generated_dir'], 'optional_tools': tools},
        'capabilities': {'packaged_graph': 'ds.packaged.v1', 'cdl_hierarchy': ['flat', 'split'],
                         'flux_handoff': 'ds.flux_handoff.v1', 'active_cells': 'ds.active_cells.v1',
                         'status_file': [k for k, v in commands.items() if v.get('status')]},
        'exit_codes': {'0': 'done', '1': 'failed (including a failed measurement and a solver timeout)',
                       '2': 'invalid input or missing dependency', '3': 'cancelled (SIGTERM, control/cancel, Ctrl-C)'},
        'resources': sorted({r for v in commands.values() for r in v['resources']}),
        'status': {'schema': STATUS_SCHEMA, 'file': '<output>/status.json', 'heartbeat_s': 5,
                   'cancel': ['SIGTERM to pgid', '<output>/control/cancel']},
        'command_wrapper': {'option': '--command-wrapper', 'env': COMMAND_WRAPPER_ENV,
                            'site_fallback': 'sim_lock_command', 'wraps': ['virtuoso', 'spectre'],
                            'placeholders': ['{resource}', '{library}'],
                            'resources': {'virtuoso': 'batch Virtuoso / OCEAN / si (native export workers, CDF probe, '
                                                      'discovery, work library, TB export)',
                                          'spectre': 'Spectre runs'},
                            'active': 'option or env' if wrapper is not None else
                                      ('site' if site.load().get('sim_lock_command') else None)},
        'profile_schema': PROFILE_SCHEMA,
        'handoff': {'rcopt': {'configured': tools['lrcopt'].get('available', False),
                              **({'bin': tools['lrcopt']['bin']} if tools['lrcopt'].get('bin') else
                                 {'reason': tools['lrcopt'].get('reason')})}},
    }


GUI_PAGES = ('topology', 'viewer', 'devices', 'guide', 'tools', 'handoff')


TO_LAYOUT_HELP = ('write a vco.run.profile.v1 for a generated design; with --launch also open the Layout RCopt Flow page on '
                  'it (tool contract v1.7)')


def add_to_layout_arguments(p):
    """Arguments of ``launch to-layout`` (registered by cli.build_parser)."""
    p.add_argument('--design', required=True, help='generated design directory (project.json + manifest.json)')
    p.add_argument('--layout-variant', help='layout variant (default: the design variant; layout-only variants allowed)')
    p.add_argument('--interface', help='existing split interface.json (default: found in the design directory)')
    p.add_argument('--cell', default=DEFAULT_CELL)
    g = p.add_mutually_exclusive_group()
    g.add_argument('--out-root', help='profile goes to <out-root>/handoff/<time>-<family>-<variant>/ (default site runs_root)')
    g.add_argument('--profile-out', help='exact profile path (must not exist)')
    p.add_argument('--run-root', help='RCopt run root (default: rcopt/ beside the profile)')
    p.add_argument('--page', default='flow', choices=PAGES)
    p.add_argument('--launch', action='store_true', help='open Layout RCopt on the profile (default: only write the files)')
    p.add_argument('--no-launch', action='store_true', help='only write the files: the default, kept for callers that state it')
    p.add_argument('--drc', action=argparse.BooleanOptionalAction, default=True, help='ask the layout flow for DRC (profile layout.drc)')
    p.add_argument('--leg-caps', action=argparse.BooleanOptionalAction, default=None, help='ask the layout flow for the capacitance '
                   'between the coil legs and the devices under them (profile layout.leg_caps; default: when the design has magnets)')
    p.add_argument('--no-emx', action='store_true', help='draw the Passive only: the profile gets passive.emx "none" (Flux '
                   'assembles Passive_TOP, no EMX; RCopt marks it em_status not_solved, never a trusted Passive)')
    p.add_argument('--force', action='store_true', help='accepted for compatibility with earlier hand-off commands')
    return p


def record_profile(path, profile):
    """``artifacts.json`` beside the profile: (path or None, warning or None)."""
    from ..kernel import artifacts
    from ..kernel.common import read_json
    generated = Path(profile['design']['generated_dir'])
    manifest, structure = read_json(generated / 'manifest.json'), profile['structure']
    packaged = profile['design'].get('packaged') or {}
    try:
        row = artifacts.file_row(path.parent, 'run_profile', 'run_profile', path, schema=PROFILE_SCHEMA, stage='to_layout',
                                 made_from=[artifacts.design_source(generated)],
                                 facts={'packaged': {k: packaged.get(k) for k in ('path', 'sha256', 'error') if packaged.get(k)},
                                        'freeze': profile['freeze'], 'f_max_hz': profile['emx']['f_max_hz']})
    except (OSError, ValueError) as exc:
        return None, 'artifacts.json was not written: %s' % exc
    written, problem = artifacts.write_beside(path, 'to-layout', [row], about={
        'family': manifest.get('family'), 'variant': manifest.get('variant'), 'pdk': profile['design'].get('pdk'),
        'design_id': manifest.get('physical_identity'), 'graph_hash': manifest.get('graph_hash')})
    return str(written) if written else None, problem


def cli_to_layout(args):
    path, profile = write_profile(args.design, out_root=args.out_root, profile_out=args.profile_out,
                                  run_root=args.run_root, variant=args.layout_variant, interface=args.interface,
                                  cell=args.cell, force=args.force, no_emx=getattr(args, 'no_emx', False),
                                  drc=getattr(args, 'drc', True), leg_caps=getattr(args, 'leg_caps', None))
    out = {'status': 'written', 'profile': str(path), 'run_root': profile['run']['root'],
           'structure': profile['structure'], 'f_max_hz': profile['emx']['f_max_hz'],
           'f_max_source': profile['emx']['f_max_source'], 'freeze': profile['freeze'],
           'passive_emx': profile['passive'].get('emx', 'solve'),
           'packaged': profile['design'].get('packaged'), 'smoke_plan': profile['design'].get('smoke_plan'),
           'partitions': profile['partitions'], 'drc': profile['layout']['drc'], 'leg_caps': profile['layout']['leg_caps'],
           'warnings': handoff_notes(profile['design']['generated_dir'])}
    if (profile['design'].get('packaged') or {}).get('error'):
        out['warnings'].append('The packaged graph file was not written: %s' % profile['design']['packaged']['error'])
    if profile.get('forced'):
        out['forced'] = profile['forced']
    out['artifacts'], problem = record_profile(path, profile)
    if problem:
        out['warnings'].append(problem)
    if args.launch and not args.no_launch:
        try:
            record = launch_rcopt(path, args.page)
        except (NotConfigured, OSError) as exc:
            # the profile is written; RCopt could not be started -> exit 2 (missing dependency), the reason named
            out.update(status='written_not_launched', exit_code=2,
                       error='Layout RCopt could not be started: %s (the profile is written: %s; leave --launch out '
                             'to only write it)' % (exc, path))
        else:
            record.pop('process', None)
            out.update(status='launched', launch=record)
    return out


def cli_register(sub):
    add_to_layout_arguments(sub.add_parser('to-layout', help=TO_LAYOUT_HELP))
    post = sub.add_parser('postcal', help='Characterize the controls of an extracted circuit')
    post.add_argument('argv', nargs='*')


def cli_dispatch(args):
    if args.command != 'to-layout':
        return None
    out = cli_to_layout(args)
    return out, out.pop('exit_code', 0)
