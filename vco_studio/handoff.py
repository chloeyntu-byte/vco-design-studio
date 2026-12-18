"""Hand a generated design over to the layout side (Layout RCopt) through the tool contract v1.

* :func:`build_profile` writes a run profile (schema ``vco.run.profile.v1``, data/schemas/) for one generated design:
  structure (family / variant / installed packs), design directory, layout inputs, EMX f_max, tool repositories and
  commits, run root. Paths are absolute; templates are logical ``pack:`` references when a layout pack is installed.
* :func:`launch_rcopt` starts ``lrcopt gui --profile P --page flow`` in its own session (setsid): it never blocks the
  caller and survives the Studio window.
* :func:`read_status` reads the ``vco.tool.status.v1`` file RCopt keeps in its run directory (read only).
* The Studio exposes the profile on the Design hand-off page.

Nothing here designs, simulates or hashes paths. The packs registry is only read. DS stays usable without RCopt:
when site ``tools.lrcopt`` is absent the button is disabled with the reason and the way to configure it.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
from pathlib import Path

from .common import ROOT

PROFILE_SCHEMA = 'vco.run.profile.v1'
STATUS_SCHEMA = 'vco.tool.status.v1'
CONTRACT = 'vco.tool.contract.v1'
CONTRACT_FIELDS = {'hierarchy': '§27.14', 'tool': 'v1'}
DEFAULT_CELL = 'VCO_DUT'
STALE_S = 30                      # contract v1.1: no heartbeat for 30 s = lost
PAGES = ('flow', 'passive', 'setup', 'hierarchy', 'verification')
CONFIG_HINT = ('In the site profile selected by $VCO_SITE, set '
               'tools.lrcopt.root to the Layout RCopt installation. You can also set tools.lrcopt.python.')


class NotConfigured(RuntimeError):
    """RCopt (or another tool of the hand-off) is not configured in the site profile."""


# ------------------------------------------------------------------------------------------------ site / tools

def _site():
    from . import site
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


def _layout_profile():
    s = _site()
    rel = s.get('layout_profile')
    if not rel:
        return {}
    p = Path(_abs(rel))
    try:
        return json.loads(p.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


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
    """The profile ``tools`` section: repositories with their commits (read-only git queries)."""
    from . import site
    s = site.load()
    lp = _layout_profile()
    tools = {'ds': _repo(ROOT), 'layout_gen': _repo(ROOT)}
    flux = lp.get('flux') or {}
    if flux.get('source'):
        # pinned by native/profiles/layout-*.json: the layout API runs a git-archive copy of exactly this revision
        tools['flux'] = {'root': str(flux['source']), 'commit': flux.get('revision'), 'pinned': True,
                         'pinned_by': s.get('layout_profile')}
    fmp = _tool_entry('fmp')
    if fmp.get('root'):
        script = Path(_abs(fmp['root']))
        root = fmp.get('repo') or _git(script if script.is_dir() else script.parent, 'rev-parse', '--show-toplevel')
        tools['fmp'] = _repo(root or str(script), script=str(script) if script.is_file() else None,
                             quick_pack=_abs(fmp.get('quick_pack') or (s.get('tools') or {}).get('fmp_quick_pack')))
    rc = _tool_entry('rcannot')
    pinned = lp.get('rcannot') or {}
    rc_root = _abs(rc.get('root')) if rc.get('root') else pinned.get('root')
    if rc_root:
        tools['rcannot'] = _repo(rc_root, pinned_revision=pinned.get('revision'), python=_abs(rc.get('python')))
    try:
        cfg = lrcopt_config()
        tools['lrcopt'] = _repo(cfg['root'], bin=cfg['bin'], python=cfg['python'])
    except NotConfigured:
        pass
    tools['python'] = site.python()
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
            'graph_hash': manifest.get('graph_hash'), 'project': project}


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
        freeze = d / 'freeze.json'
        if freeze.is_file():
            try:
                fz = _read(freeze)
                cand = next((c for c in state.get('candidates', []) if c.get('id') == fz.get('candidate')), {})
                cdir = Path(cand['directory']).resolve() if cand.get('directory') else None
                rng = fz.get('frequency_range_hz')
                if cdir is not None and (cdir == g or cdir in g.parents) and rng:
                    return float(max(rng)), 'lut', str(freeze), float(min(rng)), _center(state.get('spec'), rng)
            except (OSError, ValueError, TypeError, KeyError):
                pass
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
    layout pack has it, else the legacy repo path (source ``legacy_path``); (None, None, None) when there is none."""
    from . import packs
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
    for v in (variant, base_variant):
        if v:
            legacy = ROOT / 'data' / 'layout' / family / ('%s.json' % v)
            if legacy.is_file():
                return str(legacy), str(legacy), 'legacy_path'
    return None, None, None


def layout_variants(family, variant):
    """Layout variants selectable for a schematic variant: itself plus layout-only variants whose base is it."""
    from . import packs
    out = [variant]
    pack = packs.get(packs.pack_id(family, 'layout'))
    if pack is not None:
        out += [v['id'] for v in pack.variants() if v.get('base_variant') == variant and v['id'] != variant]
    else:
        base = ROOT / 'data' / 'layout' / family
        # an unpacked family with legacy data/layout/<family>/<variant>_*.json (no bundled family since layout api 1.29)
        if base.is_dir():
            schem = packs.get(packs.pack_id(family, 'schematic'))
            known = {v['id'] for v in schem.variants()} if schem is not None else set()
            for p in sorted(base.glob(variant + '_*.json')):
                if p.stem not in known:
                    out.append(p.stem)
    return out


def _base_variant(family, variant, schematic_variant):
    """base_variant when ``variant`` exists only on the layout side."""
    from . import packs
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
    from .layout.schemacheck import validate as check
    return check(profile, schema())


# Design features the layout generator does not implement yet (docs/LAYOUT_GAPS.md). Judged on the generated graph.json
# (what the layout API consumes): graph.tail_r = tail-resistor array (project key tail_r), a VDDB top port = separate bank
# logic supply (parameter bank_supply_separate = 1, or vdd_bank != vdd; every new design-flow cell has it).
GAP_TEXT = {'G63': 'switched tail resistor array', 'G64': 'separate VDDB supply'}


def layout_gaps(generated_dir):
    """[{'gap', 'what', 'field'}] of the unsupported layout features in a generated design ([] = supported)."""
    try:
        graph = _read(Path(generated_dir) / 'graph.json')
    except (OSError, ValueError):
        return []
    out = []
    if graph.get('tail_r'):
        out.append({'gap': 'G63', 'what': GAP_TEXT['G63'], 'field': 'graph.json tail_r'})
    if 'VDDB' in {p.get('name') for p in graph.get('ports') or [] if isinstance(p, dict)}:
        out.append({'gap': 'G64', 'what': GAP_TEXT['G64'], 'field': 'graph.json ports[VDDB]'})
    return out


def gap_reason(gaps):
    return 'Layout cannot implement %s (%s)' % ('/'.join(g['what'] for g in gaps), '/'.join(g['gap'] for g in gaps))


FORCE_HINT = '. Use --force for a development fixture. The profile records the reason.'


def design_pdk(project):
    """(registry id, binding dict) of a generated design: the id the design's binding declares (pdk.id /
    fabrication.pdk), else the project ``pdk`` field; (None, binding) when neither names a PDK."""
    from . import pdkreg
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


def layout_pdk(generated_dir):
    """{'pdk', 'ok', 'reason', 'missing'}: can the layout chain build this design's PDK? ``pdkreg.require(binding,
    ['layout'])`` on the design's binding (its ``layout`` block, else the registered binding's, else the defaults)."""
    from . import pdkreg
    try:
        project = _read(Path(generated_dir) / 'project.json')
    except (OSError, ValueError) as exc:
        return {'pdk': None, 'ok': False, 'reason': 'Cannot read project.json: %s' % exc, 'missing': []}
    pid, b = design_pdk(project)
    if not pid:
        return {'pdk': None, 'ok': False, 'missing': ['pdk: not recorded'],
                'reason': 'The project or binding must identify its technology before layout.'}
    b = dict(b)
    meta = dict(b.get('pdk') or {})
    meta['id'] = pid
    b['pdk'] = meta
    from .layout.ctx import generator_ready
    ok = generator_ready(pid, generated=generated_dir)
    return {'pdk': pid, 'ok': ok,
            'reason': '' if ok else 'No enabled layout rules for %s. Configure the binding.' % pid,
            'missing': [] if ok else ['layout.rules']}



def _refusal(generated_dir, gaps=None):
    """(gaps, pdk state, refusal text or None) shared by availability / build_profile / write_profile."""
    gaps = layout_gaps(generated_dir) if gaps is None else gaps
    state = layout_pdk(generated_dir)
    parts = ([gap_reason(gaps)] if gaps else []) + ([state['reason']] if not state['ok'] else [])
    return gaps, state, ('；'.join(parts) if parts else None)


def _refuse(text, state):
    from .pdkreg import BindingIncomplete
    if not state['ok']:
        raise BindingIncomplete(text + FORCE_HINT)
    raise ValueError(text + FORCE_HINT)


def freeze_state(generated_dir):
    """Freeze qualification and verification verdict of the task that holds the design (records only, never blocks):
    {'qualification', 'provisional', 'file', 'candidate', 'verification': {...} | None, 'warnings': [...]}."""
    g = Path(generated_dir).resolve()
    out = {'qualification': None, 'provisional': None, 'file': None, 'candidate': None, 'verification': None,
           'warnings': []}
    task_dir = state = None
    for d in [g, *g.parents][:6]:
        if (d / 'task.json').is_file():
            task_dir = d
            try:
                state = _read(d / 'task.json')
            except (OSError, ValueError):
                state = {}
            break
    freeze = None
    if task_dir is not None and (task_dir / 'freeze.json').is_file():
        try:
            fz = _read(task_dir / 'freeze.json')
            cand = next((c for c in (state or {}).get('candidates', []) if c.get('id') == fz.get('candidate')), {})
            cdir = Path(cand['directory']).resolve() if cand.get('directory') else None
            if cdir is not None and (cdir == g or cdir in g.parents):
                freeze = fz
        except (OSError, ValueError, TypeError):
            freeze = None
    if freeze is None:
        out['warnings'].append('The generated design has no recorded freeze evidence.')
    else:
        from .stages import qualification
        q = qualification(freeze)
        out.update(q, file=str(task_dir / 'freeze.json'), candidate=freeze.get('candidate'),
                   main_codes_complete=freeze.get('main_codes_complete'))
        if q['provisional']:
            out['warnings'].append('The freeze evidence is provisional.')
    if task_dir is not None and freeze is not None:
        vfile = task_dir / 'verification' / 'status.json'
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
    from . import fluxlink, passive_select
    try:
        lib = passive_select.library_for(project)
    except (fluxlink.FluxUnavailable, OSError):
        lib = None
    rec = passive_select.record(project, lib)
    if rec is None:
        return None
    return {'selection': rec, 'switch': passive_select.switch_specs(project, lib) or None}


def build_profile(generated_dir, run_root, variant=None, interface=None, cell=DEFAULT_CELL, created_by='ds',
                  force=False, no_emx=False):
    """The vco.run.profile.v1 document of one generated design (not written). A design with a feature the layout does
    not implement yet (:func:`layout_gaps`) is refused unless ``force`` (layout self-tests; recorded in ``forced``).
    ``no_emx``: ``passive.emx = "none"`` (RCopt lets Flux draw the Passive only, no EMX; em_status not_solved, layout
    / LVS / DRC / extraction only). By default the field is not written (RCopt solves the Passive as before)."""
    from . import packs
    facts = design_facts(generated_dir)
    gaps, pstate, refusal = _refusal(facts['generated_dir'])
    if refusal and not force:
        _refuse(refusal, pstate)
    family, schem_variant = facts['family'], facts['variant']
    variant = variant or schem_variant
    if variant not in layout_variants(family, schem_variant) and variant != schem_variant:
        raise ValueError('Layout variant %s is unavailable for %s/%s. Available variants: %s' % (variant, family, schem_variant,
                                                         ', '.join(layout_variants(family, schem_variant))))
    base = _base_variant(family, variant, schem_variant)
    ref, tpath, tsource = layout_template(family, variant, base)
    f_max, f_src, f_file, f_min, f0 = find_band(facts['generated_dir'])
    structure = {'family': family, 'variant': variant,
                 'packs': [p.provenance() for p in (packs.get(packs.pack_id(family, 'schematic')),
                                                    packs.get(packs.pack_id(family, 'layout'))) if p is not None]}
    if base:
        structure['base_variant'] = base
    iface = _abs(interface) if interface else find_interface(facts['generated_dir'])
    profile = {
        'schema': PROFILE_SCHEMA, 'created_by': created_by,
        'created': dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec='seconds'),
        'structure': structure,
        'design': {'generated_dir': facts['generated_dir'], 'graph_hash': facts['graph_hash'], 'pdk': pstate['pdk']},
        'layout': {'interface': iface, 'template': ref, 'template_source': tsource, 'template_path': tpath,
                   'options': None, 'cell': cell or DEFAULT_CELL, 'hierarchy': 'split',
                   'drc': True},                                   # contract v1.1: DS hand-off runs DRC in the ring
        'passive': dict({'reuse': None, 'tune': None}, **({'emx': 'none'} if no_emx else {})),
        'emx': {'f_max_hz': f_max, 'f_max_source': f_src, 'f_max_file': f_file, 'f_min_hz': f_min, 'f0_hz': f0,
                'options': None},
        'run': {'root': str(Path(run_root).expanduser().resolve()), 'name': '%s-%s' % (family, variant)},
        'tools': tools_section(),
        'contract': dict(CONTRACT_FIELDS),
        'freeze': freeze_state(facts['generated_dir']),
    }
    from .schematic_bus import control_ports, member_aliases

    graph_path = Path(facts['generated_dir']) / 'graph.json'
    if graph_path.is_file():
        graph = _read(graph_path)
        profile['design'].update(control_ports=control_ports(graph), control_bit_aliases=member_aliases(graph))
    sel = passive_selection(facts['project'])
    if sel:
        # docs/PASSIVE.md: the Studio's magnetic structure choice; ``switch`` is a ``--passive-switch`` document
        # (layout plan / api.session(passive_structures=)), ``pgs`` / ``ring`` entries are applied by layout-gen
        profile['passive'].update(sel)
    if refusal:
        profile['forced'] = {'forced': True, 'reason': refusal, 'gaps': gaps}
        if not pstate['ok']:
            profile['forced']['pdk'] = {'id': pstate['pdk'], 'missing': pstate['missing']}
    errors = validate(profile)
    if errors:
        raise ValueError('Profile does not satisfy %s: %s' % (PROFILE_SCHEMA, '; '.join(errors[:8])))
    return profile


def write_profile(generated_dir, out_root=None, profile_out=None, run_root=None, **kw):
    """Write the profile; returns (profile path, profile). Default location:
    ``<out_root>/handoff/<timestamp>-<family>-<variant>/profile.json`` with run root ``<that dir>/rcopt``."""
    facts = design_facts(generated_dir)
    _gaps, pstate, refusal = _refusal(facts['generated_dir'])
    if refusal and not kw.get('force'):              # refuse before any folder is created
        _refuse(refusal, pstate)
    if profile_out:
        path = Path(profile_out).expanduser().resolve()
        if path.exists():
            raise FileExistsError('Profile already exists at %s. Choose another --profile-out.' % path)
        path.parent.mkdir(parents=True, exist_ok=True)
    else:
        from . import site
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
    tmp = path.with_name('.' + path.name + '.tmp')
    tmp.write_text(json.dumps(profile, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    os.replace(tmp, path)
    return path, profile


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
        return False, '设计输入在生成后已改动：请重新生成，再Design hand-off。'
    gaps = layout_gaps(generated_dir)
    if gaps:
        return False, gap_reason(gaps) + '。'
    state = layout_pdk(generated_dir)
    if not state['ok']:
        return False, state['reason']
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
    profile = read_profile(profile_path)
    generated = Path(profile['design']['generated_dir'])
    facts = design_facts(generated)
    if profile['design'].get('graph_hash') not in (None, facts['graph_hash']):
        raise ValueError('The hand-off profile graph hash differs from the generated design')
    app.apply_project(facts['project'])
    app.generated_dir = generated
    app.generated_revision = app.revision
    app.handoff_panel.refresh()
    app.handoff_panel.follow(profile_path, profile)
    app.pages.select(app.handoff_page)
    return profile


# ------------------------------------------------------------------------------------------------ CLI

def describe():
    """``launch describe --json``: the tool self-description of the contract v1."""
    from .site import version
    try:
        lrcopt = lrcopt_config()
        rcopt = {'configured': True, 'bin': lrcopt['bin']}
    except NotConfigured as exc:
        rcopt = {'configured': False, 'reason': str(exc)}
    return {
        'tool': 'ds', 'name': 'VCO Design Studio', 'version': version(),
        'commit': _git(ROOT, 'rev-parse', 'HEAD'), 'contract': CONTRACT,
        'commands': {'gui': 'launch gui [--profile P] [--page %s] [--workspace W] [--project J] [--runtime R]' % '|'.join(GUI_PAGES),
                     'to_layout': 'launch to-layout --design D [--layout-variant V] [--interface I] '
                                  '[--out-root O | --profile-out P] [--run-root R] [--page P] [--no-launch] '
                                  '[--no-emx]',
                     'describe': 'launch describe --json'},
        'pages': list(GUI_PAGES),
        'stages': [],
        'requires': {'profile_fields': ['schema', 'design.generated_dir']},
        'profile_schema': PROFILE_SCHEMA,
        'handoff': {'rcopt': rcopt},
    }


GUI_PAGES = ('topology', 'viewer', 'devices', 'guide', 'tools', 'handoff')


TO_LAYOUT_HELP = ('write a vco.run.profile.v1 for a generated design and (unless --no-launch) open the Layout RCopt '
                  'Flow page on it (tool contract v1)')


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
    p.add_argument('--no-launch', action='store_true', help='only write the profile')
    p.add_argument('--no-emx', action='store_true', help='draw the Passive only: the profile gets passive.emx "none" (Flux '
                   'assembles Passive_TOP, no EMX; RCopt marks it em_status not_solved, never a trusted Passive)')
    p.add_argument('--force', action='store_true', help='layout self-tests only: hand over a design with a feature the '
                   'layout does not support yet (tail_r G63, VDDB G64) or whose PDK misses the layout capability '
                   '(launch pdk check <pdk> --purpose layout); the profile records forced + reason')
    return p


def cli_to_layout(args):
    from . import pdkreg
    if not args.force:                                # the validator's text, exit 2 (BindingIncomplete is a ValueError)
        state = layout_pdk(design_facts(args.design)['generated_dir'])
        if not state['ok']:
            raise pdkreg.BindingIncomplete(state['reason'] + FORCE_HINT)
    path, profile = write_profile(args.design, out_root=args.out_root, profile_out=args.profile_out,
                                  run_root=args.run_root, variant=args.layout_variant, interface=args.interface,
                                  cell=args.cell, force=args.force, no_emx=getattr(args, 'no_emx', False))
    out = {'status': 'written', 'profile': str(path), 'run_root': profile['run']['root'],
           'structure': profile['structure'], 'f_max_hz': profile['emx']['f_max_hz'],
           'f_max_source': profile['emx']['f_max_source'], 'freeze': profile['freeze'],
           'passive_emx': profile['passive'].get('emx', 'solve'),
           'warnings': handoff_notes(profile['design']['generated_dir'])}
    if profile.get('forced'):
        out['forced'] = profile['forced']
    if not args.no_launch:
        record = launch_rcopt(path, args.page)
        record.pop('process', None)
        out.update(status='launched', launch=record)
    return out


def cli_register(sub):
    add_to_layout_arguments(sub.add_parser('to-layout', help=TO_LAYOUT_HELP))
    post = sub.add_parser('postcal', help='Characterize the controls of an extracted circuit')
    post.add_argument('argv', nargs='*')


def cli_dispatch(args):
    return (cli_to_layout(args), 0) if args.command == 'to-layout' else None
