"""Work library: the existing Virtuoso library a project generates into (docs/WORK_LIBRARY.md).

A project binds one library of a complete Virtuoso workspace (its ``cds.lib``; INCLUDE / SOFTINCLUDE followed,
quotes removed). The library is attached to a technology library; that attachment identifies the PDK, so the
project's binding is locked to the registered binding of that PDK (``match_pdk``). The match uses only what the
registered bindings declare: their technology library (``technology``), ``pdk.aliases``, device libraries and id. Native exports then write new
cells into the work library (an existing cell is refused unless the user confirms / ``--overwrite``), so the
Library Manager of the workspace shows them; the Flux hand-off carries the same workspace and library.

Stored in the project as::

    "work_library": {"cds_lib": F, "workspace": D, "library": L, "library_path": P,
                     "tech_library": T, "tech_source": "virtuoso" | "static", "pdk": ID | null, "locked": true}

``project['workspace']`` / ``project['target_library']`` keep their meaning (workspace directory, export library) and
follow the work library. A site default may be given as ``work_library: {cds_lib, library}`` in the site profile.

Technology attachment, two readers (both recorded, docs/WORK_LIBRARY.md):
- ``probe_tech``: Virtuoso batch through the user's native runtime profile, read-only: ``techGetTechLibName(ddGetObj(L))``,
  ``techGetTechFile(ddGetObj(L))~>libName`` and the library's ``techLibName`` property; run under the site
  ``sim_lock_command`` prefix when one is configured;
- ``tech_static``: the ``techLibName`` attribute string in the library's ``data.dm`` (no Virtuoso; immediate).
"""
from __future__ import annotations

import copy
import json
import os
import re
import shlex
from pathlib import Path

from .common import read_json

SCHEMA = 'vco.worklib.v1'
STORED = ('cds_lib', 'workspace', 'library', 'library_path', 'tech_library', 'tech_source', 'pdk', 'pdk_match', 'locked')
FLUX_LIBRARY_ENV = 'TFGEN_LIBRARY'          # read by Flux Studio v1.3.1+; workspace / cds.lib: TFGEN_WORKSPACE / TFGEN_CDS_LIB


# ------------------------------------------------------------------------------------------------ cds.lib
def is_mapping_name(name):
    """A library mapping file name: ``cds.lib``, ``cds.lib.<x>`` or ``cds_<x>.lib`` (backup copies excluded)."""
    low = name.lower()
    if any(mark in low for mark in ('.bak', '~', '.orig', '.old', '.swp')):
        return False
    return low == 'cds.lib' or low.startswith('cds.lib.') or (low.startswith('cds_') and low.endswith('.lib'))


def mapping_files(folder):
    """The library mapping files of a folder: ``cds.lib`` first, then ``cds.lib.<x>``, then ``cds_<x>.lib``."""
    try:
        names = [e.name for e in os.scandir(str(folder)) if e.is_file() and is_mapping_name(e.name)]
    except OSError:
        return []
    rank = lambda n: (0 if n.lower() == 'cds.lib' else 1 if n.lower().startswith('cds.lib.') else 2, n.lower())
    return [Path(folder) / n for n in sorted(names, key=rank)]


def search_folders():
    """Where the Studio looks for the workspace mapping by itself: the folder holding the Studio folder, the Studio
    folder, the current directory."""
    root = Path(__file__).resolve().parents[1]
    return [root.parent, root, Path.cwd()]


def discover(folders=None):
    """The first library mapping file found (cds.lib, cds.lib.<x>, cds_<x>.lib), or None."""
    seen = set()
    for folder in folders or search_folders():
        key = os.path.realpath(str(folder))
        if key in seen:
            continue
        seen.add(key)
        found = mapping_files(folder)
        if found:
            return found[0]
    return None


def select(path):
    """{'workspace', 'cds_lib'} of a picked workspace directory or library mapping file (cds.lib, cds.lib.<x>,
    cds_<x>.lib)."""
    p = Path(os.path.expandvars(str(path))).expanduser()
    if p.is_dir():
        found = mapping_files(p)
        if not found:
            raise ValueError('no cds.lib (or cds.lib.<x> / cds_<x>.lib) found in %s' % p)
        cds = found[0]
    else:
        cds = p
    if not cds.is_file():
        raise ValueError('no library mapping file found: %s (choose a workspace directory or its cds.lib)' % p)
    cds = cds.resolve()
    return {'workspace': str(cds.parent), 'cds_lib': str(cds)}


def _is_file(p):
    try:
        return Path(p).is_file()
    except OSError:
        return False


def _is_dir(p):
    try:
        return Path(p).is_dir()
    except OSError:
        return False


def readable_dir(p):
    """A library folder this user can open (list and read)."""
    return _is_dir(p) and os.access(str(p), os.R_OK | os.X_OK)


def cds_entries(cds_lib, _seen=None, _depth=0):
    """[{'name', 'path', 'file', 'exists'}] of a cds.lib in definition order: DEFINE (quoted or not, $VARS, relative
    to the defining file), UNDEFINE, INCLUDE / SOFTINCLUDE followed (a missing SOFTINCLUDE is skipped; a missing
    INCLUDE is reported as an entry with name None). A later DEFINE of the same name replaces the earlier one."""
    path = Path(os.path.expandvars(str(cds_lib))).expanduser()
    seen = _seen if _seen is not None else set()
    out = []
    try:
        key = path.resolve()
    except OSError:
        return out
    if key in seen or _depth > 20:
        return out
    if not _is_file(path):
        return out
    seen.add(key)
    try:
        text = path.read_text(errors='replace')
    except OSError as error:
        # someone else's included mapping this user cannot read: its libraries are just not offered
        if _depth == 0:
            raise ValueError('cannot read %s (%s)' % (path, error.strerror or error))
        return [{'name': None, 'path': str(path), 'file': str(path), 'exists': False, 'unreadable': True}]

    def full(x):
        q = Path(os.path.expandvars(x)).expanduser()
        return q if q.is_absolute() else path.parent / q
    for raw in text.splitlines():
        line = raw.split('#', 1)[0].strip()
        if not line or line.startswith('--'):
            continue
        try:
            words = shlex.split(line)
        except ValueError:
            continue
        head = words[0].upper()
        if head == 'DEFINE' and len(words) >= 3:
            lib = full(words[2])
            out = [e for e in out if e['name'] != words[1]]
            try:
                libp = str(lib.resolve())
            except OSError:
                libp = str(lib)
            out.append({'name': words[1], 'path': libp, 'file': str(path), 'exists': _is_dir(lib)})
        elif head == 'UNDEFINE' and len(words) >= 2:
            out = [e for e in out if e['name'] != words[1]]
        elif head in ('INCLUDE', 'SOFTINCLUDE') and len(words) >= 2:
            inc = full(words[1])
            if not _is_file(inc):
                if head == 'INCLUDE':
                    out.append({'name': None, 'path': str(inc), 'file': str(path), 'exists': False, 'missing_include': True})
                continue
            sub = cds_entries(inc, seen, _depth + 1)
            names = {e['name'] for e in sub}
            out = [e for e in out if e['name'] not in names] + sub
    return out


def _cadence_root(path):
    # reference libraries of the Cadence installation itself (analogLib, basic, ...)
    return '/share/cdssetup' in path or '/tools/dfII/' in path or '/tools.lnx86/dfII/' in path


def libraries(cds_lib):
    """Libraries of a workspace for the work-library list: [{'name', 'path', 'kind', 'tech'}], design libraries first
    (kind 'design'), then PDK / technology libraries ('pdk') and Cadence reference libraries ('cadence')."""
    from . import pdkreg
    roles = set()
    for e in pdkreg.registry()['pdks'].values():
        try:
            b = read_json(e['file'])
        except (OSError, ValueError):
            continue
        roles |= {r.get('library') for r in (b.get('roles') or {}).values() if isinstance(r, dict)}
    rows = []
    sel_dir = Path(cds_lib).resolve().parent
    for e in cds_entries(cds_lib):
        if not e.get('name'):
            continue
        tech = tech_static(e['path'])
        foreign = Path(sel_dir) not in Path(e['path']).parents
        if _cadence_root(e['path']) or (tech == 'cdsDefTechLib' and foreign) or e['name'] in ('analogLib', 'basic', 'cdsDefTechLib', 'functional', 'US_8ths', 'ahdlLib', 'rfLib'):
            kind = 'cadence'
        elif e['name'] in roles or _is_file(Path(e['path']) / 'tech.db') or _is_file(Path(e['path']) / 'techfile.cds'):
            kind = 'pdk'
        else:
            kind = 'design'
        rows.append(dict(e, kind=kind, tech=tech))
    order = {'design': 0, 'pdk': 1, 'cadence': 2}
    return sorted(rows, key=lambda r: (order[r['kind']], r['name'].lower()))


def skipped(cds_lib):
    """Included mapping files that were missing or unreadable (they do not block; their libraries are not offered)."""
    return [e['path'] for e in cds_entries(cds_lib) if not e.get('name')]


def library_path(cds_lib, library):
    hit = next((e for e in cds_entries(cds_lib) if e.get('name') == library), None)
    return hit['path'] if hit else None


# ------------------------------------------------------------------------------------------------ technology
def tech_static(libpath):
    """Technology library a library is attached to, read from its OA ``data.dm`` (the 'techLibName' attribute
    string), else None. A library with its own technology database (tech.db) is its own technology library."""
    p = Path(libpath)
    dm = p / 'data.dm'
    if _is_file(dm):
        try:
            data = dm.read_bytes()[:1 << 20]
        except OSError:
            data = b''
        i = data.find(b'techLibName')
        if i >= 0:
            m = re.match(rb'[\x00-\x1f]*([A-Za-z_][A-Za-z0-9_.\-]*)', data[i + len(b'techLibName'):i + 200])
            if m:
                return m.group(1).decode('ascii', 'replace')
    if _is_file(p / 'tech.db'):
        return p.name
    return None


def probe_tech(workspace, library, profile=None, timeout=180, cancel_event=None, lock='site'):
    """Read-only Virtuoso batch (native runtime profile; site ``sim_lock_command`` prefix if configured): the
    technology library of ``library`` by three methods. Returns {'tech_library', 'methods': {name: value|None},
    'library_path', 'receipt'}."""
    from . import pdk
    from .pdk import sq
    prof = pdk.load_profile(profile)
    folder = pdk._folder(prof, 'worklib')
    out = folder / 'tech.tsv'
    body = '''o=outfile(%(out)s)
lib=ddGetObj(%(lib)s)
unless(lib error("Work library is not defined in the workspace cds.lib"))
fprintf(o "PATH\\t%%s\\n" lib~>readPath)
r=errset(techGetTechLibName(lib))
fprintf(o "techGetTechLibName\\t%%L\\n" if(r car(r) nil))
r=errset(techGetTechFile(lib))
fprintf(o "techGetTechFile\\t%%L\\n" if(r && car(r) car(r)~>libName nil))
r=errset(car(setof(p lib~>prop p~>name=="techLibName"))~>value)
fprintf(o "techLibName_prop\\t%%L\\n" if(r car(r) nil))
fprintf(o "CELLS\\t%%d\\n" length(lib~>cells))
close(o)''' % {'out': sq(out), 'lib': sq(library)}
    if lock == 'site':
        lock = pdk.site_lock()
    receipt = pdk.run_skill(workspace, body, folder, prof, timeout=timeout, cancel_event=cancel_event, lock=lock)
    methods, path, cells = {}, None, None
    for line in out.read_text().splitlines():
        k, _, v = line.partition('\t')
        if k == 'PATH':
            path = v
        elif k == 'CELLS':
            cells = int(v)
        else:
            v = v.strip()
            methods[k] = None if v in ('nil', '') else v.strip('"')
    tech = methods.get('techGetTechLibName') or methods.get('techGetTechFile') or methods.get('techLibName_prop')
    return {'tech_library': tech, 'methods': methods, 'library_path': path, 'cells': cells, 'receipt': receipt}


def _names_of(binding, pid, entry):
    """[(name, how)] a registered binding answers to: device libraries, technology library, id, aliases."""
    out = []
    for r in (binding.get('roles') or {}).values():
        lib = r.get('library') if isinstance(r, dict) else None
        if lib and lib not in ('analogLib', 'basic'):
            out.append((lib, 'device library'))
    tech = binding.get('technology')
    if isinstance(tech, str) and tech:
        out.append((tech, 'technology library'))
    elif isinstance(tech, dict) and tech.get('library'):
        out.append((tech['library'], 'technology library'))
    out.append((pid, 'pdk id'))
    out += [(a, 'alias') for a in (entry.get('aliases') or [])]
    return out


RANK = {'technology library': 0, 'device library': 1, 'alias': 2, 'pdk id': 3, 'fuzzy': 4}


def match_pdk(tech_library, library=None):
    """Registered binding of a technology library: {'pdk': id | None, 'how', 'name', 'candidates': [...]}.
    Exact (case/space-insensitive) names first: technology library, device library (roles.*.library), alias, id;
    then the fuzzy form (pdkreg._fuzzy). Several PDKs at the best rank are ambiguous (pdk None)."""
    from . import pdkreg
    names = [n for n in (tech_library, library) if n]
    cands = []
    for pid, e in pdkreg.registry()['pdks'].items():
        try:
            b = read_json(e['file'])
        except (OSError, ValueError):
            continue
        best = None
        for name, how in _names_of(b, pid, e):
            for probe in names:
                if pdkreg._norm(name) == pdkreg._norm(probe):
                    hit = (RANK[how] + (0 if probe == tech_library else 10), how, name)
                elif pdkreg._fuzzy(name) == pdkreg._fuzzy(probe) and len(pdkreg._fuzzy(probe)) >= 4:
                    hit = (RANK['fuzzy'] + (0 if probe == tech_library else 10), 'fuzzy', name)
                else:
                    continue
                if best is None or hit < best:
                    best = hit
        if best:
            cands.append({'pdk': pid, 'rank': best[0], 'how': best[1], 'name': best[2], 'file': e['file']})
    cands.sort(key=lambda c: (c['rank'], c['pdk']))
    if not cands:
        return {'pdk': None, 'how': None, 'name': None, 'candidates': [], 'tech_library': tech_library}
    top = [c for c in cands if c['rank'] == cands[0]['rank']]
    if len(top) > 1:
        return {'pdk': None, 'how': 'ambiguous', 'name': None, 'candidates': cands, 'tech_library': tech_library}
    return {'pdk': top[0]['pdk'], 'how': top[0]['how'], 'name': top[0]['name'], 'candidates': cands,
            'tech_library': tech_library}


# ------------------------------------------------------------------------------------------------ new PDK from a
# technology library: when no registered binding declares it, the technology library itself is the device library
ROLE_HINTS = {
    'nmos': (('nmos', 'nch', 'nfet'), ('rf',)),
    'pmos': (('pmos', 'pch', 'pfet'), ('rf',)),
    'cap': (('mim', 'mom', 'cap'), ('rf',)),
    'res': (('res', 'rpo', 'poly'), ()),
}
SKIP_CELL = ('dummy', 'dnw', 'esd', 'pad', 'bjt', 'diode', 'var', 'mvar', 'na', 'iso', '25', '33', 'hv', 'nw', 'pw')


def static_cells(libpath):
    """{cell: [views]} of an OA library read from its folders (no Virtuoso)."""
    out = {}
    try:
        entries = list(os.scandir(str(libpath)))
    except OSError:
        return out
    for e in entries:
        try:
            if not e.is_dir() or e.name.startswith('.'):
                continue
            views = sorted(v.name for v in os.scandir(e.path) if v.is_dir() and not v.name.startswith('.'))
        except OSError:
            continue
        if views:
            out[e.name] = views
    return out


def guess_roles(cells):
    """{role: cell} guessed from cell names (a symbol view required): the role keyword, RF devices preferred, plain
    names before variants. Only a starting point; the user checks it before resolving."""
    out = {}
    for role, (keys, prefer) in ROLE_HINTS.items():
        best = None
        for cell, views in cells.items():
            low = cell.lower()
            if 'symbol' not in views or not any(k in low for k in keys):
                continue
            if any(x in re.split(r'_+', low) for x in SKIP_CELL):
                continue
            score = (0 if any(p in low for p in prefer) else 1, len(cell), cell)
            if best is None or score < best[0]:
                best = (score, cell)
        if best:
            out[role] = best[1]
    return out


def model_candidates(libpath, limit=12):
    """Spectre model files near a technology library: ``models`` / ``model`` folders inside it and inside up to
    three folders above it (only those folders are searched), *.scs / *.lib files holding sections, a 'tt' section
    first. A starting point for the model include list."""
    here = Path(libpath).resolve()
    found = []
    for up in [here] + list(here.parents)[:3]:
        for d in _children(up):
            if d.name.lower() in ('models', 'model'):
                found += [f for f in _walk(d, depth=4) if f.suffix.lower() in ('.scs', '.lib')][:300]
    seen, out = set(), []
    for f in found:
        if str(f) in seen:
            continue
        seen.add(str(f))
        try:
            head = f.read_text(errors='replace')[:200000].lower()
        except OSError:
            continue
        if 'section' in head:
            out.append((0 if 'section tt' in head else 1, 0 if 'spectre' in str(f).lower() else 1, len(str(f)), str(f)))
    return [row[-1] for row in sorted(out)][:limit]


def _children(d):
    try:
        return [Path(e.path) for e in os.scandir(str(d)) if e.is_dir()]
    except OSError:
        return []


def _walk(d, depth):
    if depth < 0:
        return []
    out = []
    try:
        entries = list(os.scandir(str(d)))
    except OSError:
        return out
    for e in entries:
        try:
            if e.is_file():
                out.append(Path(e.path))
            elif e.is_dir() and not e.name.startswith('.'):
                out += _walk(e.path, depth - 1)
        except OSError:
            continue
    return out


def seed_binding(cds_lib, tech_library):
    """The starting point of a new PDK whose devices are in ``tech_library``: its folder, cells, guessed roles and
    model file candidates."""
    path = library_path(cds_lib, tech_library)
    if not path or not readable_dir(path):
        raise ValueError('technology library %s is not readable from %s' % (tech_library, cds_lib))
    cells = static_cells(path)
    return {'tech_library': tech_library, 'path': path, 'cells': cells, 'roles': guess_roles(cells),
            'models': model_candidates(path)}


def register_binding(binding, tech_library, folder=None):
    """Save a binding resolved for a new technology library as a registered PDK (id = the technology library) in
    the user binding folder; the work library then matches and locks it. Returns the file."""
    from . import pdkreg
    b = dict(binding)
    b.setdefault('schema', pdkreg.BINDING_SCHEMA)
    meta = dict(b.get('pdk') or {})
    pid = re.sub(r'[^a-z0-9_]+', '_', tech_library.lower()).strip('_') or 'pdk'
    meta['id'] = meta.get('id') or (pid if re.match(r'[a-z]', pid) else 'pdk_' + pid)
    meta['aliases'] = sorted(set(meta.get('aliases') or []) | {tech_library})
    b['pdk'] = meta
    b['technology'] = b.get('technology') or tech_library
    b.setdefault('name', tech_library)
    d = Path(folder) if folder else pdkreg.USER_DIR
    d.mkdir(parents=True, exist_ok=True)
    out = d / ('%s.json' % re.sub(r'[^A-Za-z0-9_.-]+', '_', meta['id']))
    out.write_text(json.dumps(b, indent=2, ensure_ascii=False) + '\n')
    pdkreg.reset_cache()
    return out


def describe(cds_lib, library, probe=True, profile=None, cancel_event=None, lock='site'):
    """The work-library record of (cds.lib, library): library path, technology library (Virtuoso probe when
    ``probe``, else / on failure the static reader), PDK match."""
    sel = select(cds_lib)
    path = library_path(sel['cds_lib'], library)
    if path is None:
        raise ValueError('library %s is not defined in %s (INCLUDE files followed)' % (library, sel['cds_lib']))
    if not readable_dir(path):
        raise ValueError('library %s cannot be opened: %s does not exist or this user cannot read it (only the chosen '
                         'work library has to be readable)' % (library, path))
    rec = dict(sel, schema=SCHEMA, library=library, library_path=path, exists=True)
    static = tech_static(path)
    rec['tech_static'] = static
    if probe:
        try:
            got = probe_tech(sel['workspace'], library, profile, cancel_event=cancel_event, lock=lock)
            rec['tech_probe'] = {k: got[k] for k in ('methods', 'cells')}
            rec['tech_probe']['log'] = got['receipt'].get('log')
            rec['tech_library'], rec['tech_source'] = got['tech_library'], 'virtuoso'
        except Exception as exc:  # noqa: BLE001 - recorded; the static reader stands in
            rec['tech_probe'] = {'error': str(exc)[-600:]}
            rec['tech_library'], rec['tech_source'] = static, 'static'
    else:
        rec['tech_library'], rec['tech_source'] = static, 'static'
    m = match_pdk(rec['tech_library'], library)
    rec['pdk'], rec['pdk_match'] = m['pdk'], {k: m[k] for k in ('how', 'name', 'candidates')}
    rec['locked'] = bool(m['pdk'])
    return rec


def stored(rec):
    return {k: copy.deepcopy(rec[k]) for k in STORED if k in rec}


# ------------------------------------------------------------------------------------------------ project
def site_default():
    from . import site
    d = site.load().get('work_library')
    if isinstance(d, dict) and d.get('cds_lib') and d.get('library'):
        sel = select(site.resolve(d['cds_lib']))
        return dict(sel, library=d['library'], library_path=library_path(sel['cds_lib'], d['library']), source='site')
    return None


def from_project(project, site_fallback=True):
    """The work library of a project (its own record), else the site default, else None."""
    wl = (project or {}).get('work_library')
    if isinstance(wl, dict) and wl.get('cds_lib') and wl.get('library'):
        out = copy.deepcopy(wl)
        out.setdefault('workspace', str(Path(out['cds_lib']).parent))
        return out
    if site_fallback:
        try:
            return site_default()
        except ValueError:
            return None
    return None


def project_pdk(project):
    from . import pdkreg
    if project.get('pdk'):
        pid = pdkreg.canonical(project['pdk'])
        if pid:
            return pid
    b = project.get('binding')
    if isinstance(b, dict):
        return pdkreg.binding_pdk_id(b)[0]
    if isinstance(b, str) and b:
        pid = pdkreg.canonical(b)
        if pid:
            return pid
        try:
            data = read_json(b)
        except (OSError, ValueError):
            return None
        return pdkreg.binding_pdk_id(data, b)[0]
    return None


def apply(project, rec, lock=True, rebind=False):
    """Project with the work library set (and its binding locked to the matched PDK). Raises ValueError when the
    project is bound to another PDK and ``rebind`` is not given."""
    from . import pdkreg
    out = copy.deepcopy(project)
    out['work_library'] = stored(rec)
    out['workspace'] = rec['workspace']
    out['target_library'] = rec['library']
    pid = rec.get('pdk')
    if lock and pid:
        cur = project_pdk(out)
        if cur and cur != pid and not rebind:
            raise ValueError('the project is bound to %s, but the technology of work library %s belongs to %s; '
                             'add --rebind to rebind the project' % (cur, rec['library'], pid))
        if cur != pid:
            out['binding'] = str(pdkreg.binding_file(pid))
            out['pdk'] = pid
        out['work_library']['locked'] = True
    else:
        out['work_library']['locked'] = False
    return out


def _write(path, value):
    import datetime as dt
    path = Path(path)
    if path.exists():
        backup = path.with_name(path.name + '.bak-' + dt.datetime.now().strftime('%Y%m%d-%H%M%S'))
        if not backup.exists():
            backup.write_bytes(path.read_bytes())
    tmp = path.with_name('.' + path.name + '.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    os.replace(tmp, path)
    return str(path)


# ------------------------------------------------------------------------------------------------ export / hand-off
def cell_conflicts(rec, cell):
    """Cells of the work library an export named ``cell`` would touch (the cell, its ``cell__*`` sub-cells and
    ``cell_*`` split cells) that already exist."""
    path = Path(rec.get('library_path') or library_path(rec['cds_lib'], rec['library']) or '')
    if not path.is_dir():
        return []
    return sorted(p.name for p in path.iterdir() if p.is_dir() and (p.name == cell or p.name.startswith(cell + '_')))


def native_target(rec, cell, overwrite=False):
    t = {'workspace': rec['workspace'], 'library': rec['library'], 'cell': cell, 'work_library': True}
    if overwrite:
        t['overwrite'] = True
    return t


def flux_env(rec):
    """TFGEN_WORKSPACE / TFGEN_CDS_LIB / TFGEN_LIBRARY of a work library (the user's own environment wins)."""
    env = {}
    if not rec:
        return env
    for key, value in (('TFGEN_WORKSPACE', rec.get('workspace')), ('TFGEN_CDS_LIB', rec.get('cds_lib')),
                       (FLUX_LIBRARY_ENV, rec.get('library'))):
        if value and not os.environ.get(key):
            env[key] = str(value)
    return env


def handoff_block(rec):
    if not rec:
        return None
    return {'workspace': rec.get('workspace'), 'cds_lib': rec.get('cds_lib'), 'library': rec.get('library'),
            'tech_library': rec.get('tech_library'), 'pdk': rec.get('pdk')}


# ------------------------------------------------------------------------------------------------ CLI
def cli_register(sub):
    c = sub.add_parser('worklib', help='work library: bind a project to a library of a Virtuoso workspace '
                       '(PDK locked from its technology attachment; native export writes into it)',
                       description='Work library of a project (docs/WORK_LIBRARY.md).')
    ws = c.add_subparsers(dest='worklib_command', metavar='<worklib command>')
    ws.required = True
    x = ws.add_parser('libs', help='libraries of a workspace cds.lib (INCLUDE / SOFTINCLUDE followed), design libraries first')
    x.add_argument('cds_lib', help='workspace directory or its cds.lib')
    x = ws.add_parser('set', help='set the work library of a project, read its technology library (Virtuoso, read-only) '
                      'and lock the project binding to the matching registered PDK')
    x.add_argument('project')
    x.add_argument('--cds-lib', required=True, help='workspace directory or its cds.lib')
    x.add_argument('--library', required=True)
    x.add_argument('--output', help='write the project here (default: in place, with a .bak-<time> copy)')
    x.add_argument('--no-probe', action='store_true', help='read the technology attachment from data.dm only (no Virtuoso)')
    x.add_argument('--no-lock', action='store_true', help='record the work library without locking the binding')
    x.add_argument('--rebind', action='store_true', help='the project is bound to another PDK: rebind it to the matched one')
    x.add_argument('--profile', help='native runtime profile JSON (default: $VCO_STUDIO_NATIVE_PROFILE or site native_profile)')
    x = ws.add_parser('show', help='work library of a project (or the site default) with its technology library and PDK')
    x.add_argument('project', nargs='?')
    x.add_argument('--probe', action='store_true', help='re-read the technology attachment with Virtuoso')


def cli_dispatch(args):
    if getattr(args, 'command', None) != 'worklib':
        return None
    c = args.worklib_command
    if c == 'libs':
        sel = select(args.cds_lib)
        return dict(sel, schema=SCHEMA, libraries=libraries(sel['cds_lib'])), 0
    if c == 'set':
        project = json.loads(Path(args.project).read_text(encoding='utf-8'))
        rec = describe(args.cds_lib, args.library, probe=not args.no_probe, profile=args.profile)
        out = apply(project, rec, lock=not args.no_lock, rebind=args.rebind)
        path = _write(args.output or args.project, out)
        return {'schema': SCHEMA, 'project': path, 'work_library': out['work_library'], 'binding': out.get('binding')
                if isinstance(out.get('binding'), str) else '(embedded binding)',
                'tech_probe': rec.get('tech_probe'), 'tech_static': rec.get('tech_static'),
                'pdk_match': rec.get('pdk_match'),
                'next': None if rec.get('pdk') else 'no registered PDK matches technology library %r: add it to the '
                'pdk.aliases of your binding, or launch pdk onboard --workspace %s (docs/NEW_PDK.md)'
                % (rec.get('tech_library'), rec['workspace'])}, 0
    if c == 'show':
        project = json.loads(Path(args.project).read_text(encoding='utf-8')) if args.project else {}
        wl = from_project(project)
        if not wl:
            return {'schema': SCHEMA, 'work_library': None,
                    'message': 'no work library: launch worklib set P --cds-lib F --library L (or site work_library)'}, 0
        rec = describe(wl['cds_lib'], wl['library'], probe=args.probe)
        return {'schema': SCHEMA, 'stored': wl, 'current': stored(rec), 'tech_static': rec.get('tech_static'),
                'tech_probe': rec.get('tech_probe'), 'pdk_match': rec.get('pdk_match'),
                'agrees': (wl.get('pdk') in (None, rec.get('pdk')))}, 0
    return None
