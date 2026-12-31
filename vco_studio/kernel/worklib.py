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
import hashlib
import json
import os
import re
from pathlib import Path

from .common import read_json
from .vendored import cdslib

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
    root = Path(__file__).resolve().parents[2]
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


def _cds_statements(text):
    """(keyword, words) of each complete statement of a cds.lib text. The line grammar (quotes, '#' / '--' comments,
    keywords) is the vendored vco-shared ``cdslib.split_cadence`` (what Virtuoso IC 6.1.8 does): ``./#models``,
    ``DEFINE L #models``, ``./lib#1`` and quoted ``"./q # 1"`` are paths; ``./d #note`` and any word starting with
    ``--`` start a comment; single quotes are ordinary characters. Unparsable or incomplete lines are skipped."""
    for raw in text.splitlines():
        try:
            words = cdslib.split_cadence(raw)
        except ValueError:
            continue
        if words and len(words) > _CDS_ARGS.get(words[0].upper(), 99):
            yield words[0].upper(), words


_CDS_ARGS = {'DEFINE': 2, 'SOFTDEFINE': 2, 'UNDEFINE': 1, 'INCLUDE': 1, 'SOFTINCLUDE': 1}


def _cds_path(text, base):
    """A cds.lib path: $VARS (an unset one stays as written) and ~ expanded, relative to ``base`` (the directory of
    the cds.lib as named, links not resolved), normalised (vendored ``cdslib`` rules)."""
    q = os.path.expanduser(os.path.expandvars(text))
    return os.path.normpath(q if os.path.isabs(q) else os.path.join(base, q))


def cds_entries(cds_lib, _chain=(), _depth=0):
    """[{'name', 'path', 'file', 'exists'}] of a cds.lib in definition order: DEFINE / SOFTDEFINE (quoted or not,
    $VARS, relative to the defining file; SOFTDEFINE only for an existing directory), UNDEFINE, INCLUDE / SOFTINCLUDE
    followed (a missing SOFTINCLUDE is skipped; a missing INCLUDE is reported as an entry with name None, an
    unreadable included file as one with ``unreadable``; an INCLUDE cycle is cut). A later DEFINE of the same name
    replaces the earlier one. The library mapping equals the vendored ``cdslib.read`` (native.cds_libraries); the
    paths are resolved (realpath)."""
    path = Path(os.path.abspath(os.path.expanduser(os.path.expandvars(str(cds_lib)))))
    out = []
    try:
        key = path.resolve()
    except OSError:
        return out
    if key in _chain or _depth > 20:
        return out
    if not _is_file(path):
        return out
    try:
        text = path.read_text(errors='replace')
    except OSError as error:
        # someone else's included mapping this user cannot read: its libraries are just not offered
        if _depth == 0:
            raise ValueError('cannot read %s (%s)' % (path, error.strerror or error))
        return [{'name': None, 'path': str(path), 'file': str(path), 'exists': False, 'unreadable': True}]
    base = str(path.parent)
    for head, words in _cds_statements(text):
        if head in ('DEFINE', 'SOFTDEFINE'):
            lib = _cds_path(words[2], base)
            if head == 'SOFTDEFINE' and not _is_dir(lib):
                continue
            out = [e for e in out if e['name'] != words[1]]
            out.append({'name': words[1], 'path': os.path.realpath(lib), 'file': str(path), 'exists': _is_dir(lib)})
        elif head == 'UNDEFINE':
            out = [e for e in out if e['name'] != words[1]]
        elif head in ('INCLUDE', 'SOFTINCLUDE'):
            inc = _cds_path(words[1], base)
            if not _is_file(inc):
                if head == 'INCLUDE':
                    out.append({'name': None, 'path': inc, 'file': str(path), 'exists': False, 'missing_include': True})
                continue
            sub = cds_entries(inc, tuple(_chain) + (key,), _depth + 1)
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


def technology_path(cds_lib, technology):
    """Resolve a technology attachment even when its spelling differs in case from a DEFINE."""
    from .pdkreg import _norm
    entries = cds_entries(cds_lib)
    exact = [e['path'] for e in entries if e.get('name') == technology]
    matches = [e['path'] for e in entries if e.get('name') and _norm(e['name']) == _norm(technology)]
    return exact[0] if exact else matches[0] if len(matches) == 1 else None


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


def probe_tech(workspace, library, profile=None, timeout=180, cancel_event=None, lock='site', cds_lib=None):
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
        lock = pdk.site_lock(library)
    receipt = pdk.run_skill(cds_lib or workspace, body, folder, prof, timeout=timeout, cancel_event=cancel_event, lock=lock)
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
    """{role: cell} of the global roles guessed from cell names (a symbol view required): the gm core's nmos / pmos
    and the main array's capacitor / resistor of ``modules.guess``. Only a starting point; the user checks it before
    resolving."""
    from .modules import global_roles, guess
    return global_roles(guess(cells))


MODEL_FOLDERS = ('models', 'model', 'spectre', 'hspice')
MODEL_SEARCH_DEPTH = 5
MODEL_WALK_BUDGET = (60000, 4.0)    # directory entries, seconds of listing per model folder
MODEL_READ_BUDGET = (400, 6.0)      # files opened, seconds of reading over the whole search
_VERSION_DATE = re.compile(r'(?<!\d)((?:19|20)\d{2})[_.-]?(0[1-9]|1[0-2])[_.-]?(0[1-9]|[12]\d|3[01])(?!\d)')
_VERSION_NUMBER = re.compile(r'^(?:v|ver|version|rev|r)?[_.-]?(\d+(?:[._]\d+)*)$', re.I)


def _model_files(root, depth, budget):
    """Model-like files (.scs / .lib) under ``root`` up to ``depth`` folders deep, breadth first (shallow files
    first), within ``budget`` = (directory entries, seconds)."""
    import time
    entries_left, seconds = budget
    deadline = time.monotonic() + seconds
    out, level = [], [Path(root)]
    for _ in range(depth + 1):
        nxt = []
        for d in level:
            try:
                listing = list(os.scandir(str(d)))
            except OSError:
                continue
            entries_left -= len(listing)
            for e in listing:
                try:
                    if e.name.startswith('.'):
                        continue
                    if e.is_file():
                        if os.path.splitext(e.name)[1].lower() in ('.scs', '.lib'):
                            out.append(Path(e.path))
                    elif e.is_dir():
                        nxt.append(Path(e.path))
                except OSError:
                    continue
            if entries_left <= 0 or time.monotonic() > deadline:
                return out
        level = nxt
        if not level:
            break
    return out


def _version_of(parts):
    """Sort key of the newest version folder in a path: a date (YYYY_MM_DD, YYYYMMDD, YYYY-MM-DD) or a version
    (v1.2, 2_0); () when the path has none. Larger is newer."""
    best = ()
    for part in parts:
        m = _VERSION_DATE.search(part)
        if m:
            key = (2,) + tuple(int(x) for x in m.groups())
        else:
            m = _VERSION_NUMBER.match(part)
            if not m or not re.search(r'[._]|^[vV]', part):
                continue
            key = (1,) + tuple(int(x) for x in re.split(r'[._]', m.group(1)))
        best = max(best, key)
    return best


def _entry_name(stem, tech):
    """0 for an entry file name (toplevel*, top*, *_top*), 1 for a name with the technology's name, else 2."""
    s = stem.lower()
    if s.startswith(('toplevel', 'top')) or '_top' in s or '-top' in s:
        return 0
    return 1 if tech and len(tech) >= 3 and tech in re.sub(r'[^a-z0-9]', '', s) else 2


def _model_rank(path, root, tech):
    """Pre-read rank of a model file: Spectre folders first, hspice-only last; the newest dated / versioned folder;
    entry files (toplevel*, top*, *_top*, the technology's name); .scs before .lib; shallow first."""
    try:
        rel = path.relative_to(root)
    except ValueError:
        rel = path
    parts = [x.lower() for x in rel.parts[:-1]]
    spectre = 'spectre' in parts or 'spectre' in path.name.lower()
    hspice = not spectre and any('hspice' in x for x in parts + [path.name.lower()])
    version = _version_of(rel.parts[:-1])
    return (hspice, not spectre, tuple(-x for x in version) if version else (1,),
            _entry_name(path.stem, tech), path.suffix.lower() != '.scs', len(rel.parts), str(path))


def model_candidates(libpath, limit=12):
    """Find sectioned models near the real technology path, with nominal Spectre models first. Model folders
    (models / model, also spectre / hspice) of the technology folder and its parents are searched up to five
    levels deep; files are read in a preferred order (Spectre folders, the newest dated or versioned folder, entry
    files such as toplevel.scs, hspice-only files last) within a time / count budget, and an entry file that only
    includes sectioned decks counts with the sections it references."""
    import time
    from .pdkreg import model_sections, nominal_section
    here = Path(libpath).resolve()
    tech = re.sub(r'[^a-z0-9]', '', here.name.lower())
    seen, out = set(), []
    reads, seconds = MODEL_READ_BUDGET
    deadline = time.monotonic() + seconds
    nominal_hits = 0
    for depth, up in enumerate((here, *here.parents)):
        if up == up.parent:
            break
        roots = [d for d in _children(up) if d.name.lower() in MODEL_FOLDERS]
        if up.name.lower() in MODEL_FOLDERS:
            roots.append(up)
        roots.sort(key=lambda d: (d.name.lower() not in ('models', 'model'), d.name.lower() == 'hspice', str(d)))
        for d in roots:
            files = _model_files(d, MODEL_SEARCH_DEPTH, MODEL_WALK_BUDGET)
            ranked = sorted(files, key=lambda f: _model_rank(f, d, tech))
            tier = None
            for f in ranked:
                # a whole preference tier (folder kind, version, entry name) is read before stopping, so the result
                # does not depend on ``limit``
                current = _model_rank(f, d, tech)[:4]
                if reads <= 0 or time.monotonic() > deadline or (nominal_hits >= limit and current != tier):
                    break
                tier = current
                try:
                    path = f.resolve()
                except OSError:
                    continue
                if path in seen or studio_model(path):
                    continue
                seen.add(path)
                reads -= 1
                try:
                    sections = model_sections(path)
                except OSError:
                    continue
                if not sections:
                    continue
                nominal = nominal_section(sections) is not None
                nominal_hits += nominal
                hspice, other, version, plain, lib, parts, _ = _model_rank(f, d, tech)
                out.append((not nominal, hspice, other, depth, version, plain, lib, -len(sections), parts,
                            len(str(path)), str(path)))
        # A library mapping marks a package root. Otherwise keep the nearby search and accept a higher model tree.
        if (depth > 0 and (_is_file(up / 'cds.lib') or _is_file(up / 'lib.defs'))) or (depth >= 3 and roots):
            break
        if nominal_hits >= limit:
            break
    return [row[-1] for row in sorted(out)][:limit]


def model_includes_for(path, section=None):
    """The binding includes of a chosen model file: the file and its nominal section; for an entry (wrapper) file
    that only includes sectioned decks, each included deck with its nominal section (the generator writes
    ``include deck section=tt``, and corners derive from the deck's own sections)."""
    from .pdkreg import _resolve_model_path, model_sections, nominal_section, wrapper_includes
    if not path or studio_model(path):
        raise ValueError('Choose a PDK model file outside the Studio installation.')
    path = _resolve_model_path(path).resolve()
    wrapped = wrapper_includes(path)
    if not wrapped:
        return [model_include(path, section)]
    sections = model_sections(path)
    if section and section not in sections:
        raise ValueError('Model section %s is not in %s.' % (section, path.name))
    out = []
    for deck in dict.fromkeys(f for f, _ in wrapped):
        referenced = {s for f, s in wrapped if f == deck}
        offered = model_sections(deck) or frozenset(referenced)
        chosen = section if section in offered else (nominal_section(referenced) or nominal_section(offered)
                                                     or sorted(referenced)[0])
        out.append({'path': str(deck), 'section': chosen})
    return out


def model_include(path, section=None):
    """A readable user model and its nominal section, if the file declares sections (an entry file that only
    includes sectioned decks resolves to its first deck: model_includes_for gives all of them)."""
    from .pdkreg import _resolve_model_path, model_sections, nominal_section, wrapper_includes
    if not path or studio_model(path):
        raise ValueError('Choose a PDK model file outside the Studio installation.')
    path = _resolve_model_path(path).resolve()
    if wrapper_includes(path):
        return model_includes_for(path, section)[0]
    sections = sorted(model_sections(path))
    if section and section not in sections:
        raise ValueError('Model section %s is not in %s.' % (section, path.name))
    section = section or nominal_section(sections)
    section = section or next(iter(sections), None)
    return dict(path=str(path), **({'section': section} if section else {}))


def _discovered_includes(path, binding):
    from . import modeldeps, pdkreg
    from . import modules
    if pdkreg.wrapper_includes(_resolve_model_path_(path)):
        return model_includes_for(path)
    include = model_include(path)
    models = {role.get('model') for _, role in modules.entries(binding) if role.get('library') != 'analogLib'}
    if not models - {None}:
        return [include]
    sections = modeldeps.nominal_sections(path, pdkreg.model_sections(path), models)
    return [{'path': include['path'], 'section': section} for section in sections] or [include]


def _resolve_model_path_(path):
    from .pdkreg import _resolve_model_path
    return _resolve_model_path(path).resolve()


def studio_model(value):
    """Recognize shipped model paths, including paths persisted by an older installation."""
    from .common import ROOT
    from .pdkreg import _resolve_model_path
    if not value:
        return False
    raw = str(value)
    if raw == '@repo' or raw.startswith('@repo/'):
        return True
    path = _resolve_model_path(raw).resolve()
    if path == ROOT or ROOT in path.parents or path.name.lower() == 'placeholder.scs':
        return True
    for parent in path.parents:
        if parent.name.lower() != 'examples':
            continue
        install = parent.parent
        if (re.sub(r'[^a-z0-9]', '', install.name.lower()).startswith('vcodesignstudio')
                or (install / 'vco_studio').is_dir()):
            return True
    return False


def missing_models(binding):
    from .pdkreg import _resolve_model_path
    includes = binding.get('model_includes') or []
    return not includes or any(not x.get('path') or not _is_file(_resolve_model_path(x['path']))
                               or not os.access(_resolve_model_path(x['path']), os.R_OK) for x in includes)


MISSING_MODEL = 'Choose a readable PDK model file before generating.'


# ------------------------------------------------------------------------------------------------ the user's model
# choice per PDK: asked once, reused for every binding of that PDK while the files stay readable
def _choices_file():
    from .pdkreg import USER_DIR
    return Path(USER_DIR).parent / 'model-choices.json'


def _pdk_key(binding_or_id):
    from .pdkreg import binding_pdk_id, canonical
    pid = binding_or_id if isinstance(binding_or_id, str) else binding_pdk_id(binding_or_id or {})[0]
    return (canonical(pid) or pid) if pid else None


def remembered_models(binding_or_id):
    """The model includes the user chose for this PDK, or None (never chosen, or a file is no longer readable)."""
    key = _pdk_key(binding_or_id)
    if not key:
        return None
    try:
        rows = json.loads(_choices_file().read_text(encoding='utf-8')).get('pdks', {}).get(key)
    except (OSError, ValueError, AttributeError):
        return None
    includes = (rows or {}).get('model_includes') if isinstance(rows, dict) else None
    if (not includes or any(studio_model(x.get('path')) for x in includes)
            or missing_models({'model_includes': includes})):
        return None
    return [dict(x) for x in includes]


def remember_models(binding_or_id, includes):
    """Store the user's model choice of a PDK (model-choices.json next to the user binding folder)."""
    import datetime as dt
    key = _pdk_key(binding_or_id)
    if not key or not includes or missing_models({'model_includes': includes}):
        return False
    path = _choices_file()
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(data.get('pdks'), dict):
            raise ValueError
    except (OSError, ValueError, AttributeError):
        data = {'schema': 'vco.model-choices.v1', 'pdks': {}}
    data['pdks'][key] = {'model_includes': [dict(x) for x in includes],
                         'chosen': dt.datetime.now().isoformat(timespec='seconds')}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name('.' + path.name + '.tmp')
        temp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
        os.replace(temp, path)
    except OSError:
        return False
    return True


def restore_models(binding):
    """A binding whose model files are missing or unreadable gets the user's remembered choice for its PDK."""
    if not missing_models(binding):
        return binding
    chosen = remembered_models(binding)
    return with_models(binding, chosen) if chosen else binding


def with_models(binding, includes):
    """Replace the model list and clear diagnostics that referred to the old list."""
    out = dict(binding, model_includes=includes)
    unresolved = [row for row in binding.get('unresolved', []) if not isinstance(row, dict) or row.get('role') != 'models']
    out['unresolved'] = unresolved
    if includes and binding.get('status') == 'unresolved' and not unresolved and binding.get('unresolved'):
        if (binding.get('registration') or {}).get('cdf') != 'unresolved':
            out['status'] = 'resolved'
    return out


def repair_models(binding, cds_lib=None):
    """Drop leaked program includes and look for replacements in the PDK's workspace."""
    includes = binding.get('model_includes') or []
    safe = [x for x in includes if not studio_model(x.get('path'))]
    switch = binding.get('bank_switch') or {}
    bad_switch = studio_model(switch.get('include'))
    if len(safe) == len(includes) and not bad_switch:
        return binding
    if not safe and includes:
        safe = remembered_models(binding) or []
    if not safe and includes:
        technology = binding.get('technology')
        if isinstance(technology, dict):
            technology = technology.get('library')
        workspace = binding.get('workspace')
        mapping = cds_lib or binding.get('cds_lib') or (Path(workspace) / 'cds.lib' if workspace else None)
        if mapping:
            libraries = [technology] + [r.get('library') for r in (binding.get('roles') or {}).values()
                                         if isinstance(r, dict) and r.get('library') not in ('analogLib', 'basic')]
            for library in dict.fromkeys(n for n in libraries if n):
                location = technology_path(mapping, library)
                candidates = model_candidates(location, limit=1) if location else []
                if candidates:
                    safe = _discovered_includes(candidates[0], binding)
                    break
    out = with_models(binding, safe)
    if bad_switch:
        out.pop('bank_switch', None)
    return out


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
    """The starting point of a new PDK whose devices are in ``tech_library``: its folder, cells, guessed global roles,
    the per-module guess (``modules``: {module: {slot: cell}}, the aux array = the main array) and model file
    candidates."""
    path = technology_path(cds_lib, tech_library)
    if not path or not readable_dir(path):
        raise ValueError('technology library %s is not readable from %s' % (tech_library, cds_lib))
    from .modules import global_roles, guess
    cells = static_cells(path)
    modules = guess(cells)
    modules['aux_array'] = dict(modules.get('array') or {})
    return {'tech_library': tech_library, 'path': path, 'cells': cells, 'roles': global_roles(modules),
            'modules': modules, 'models': model_candidates(path)}


def _registration_hash(binding):
    from hashlib import sha256
    payload = {k: v for k, v in binding.items() if k != 'registration'}
    return sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _mark_auto(binding, cdf):
    return dict(binding, registration={'source': 'auto', 'cdf': cdf, 'hash': _registration_hash(binding)})


def pending_cdf(binding):
    reg = binding.get('registration') or {}
    return reg.get('source') == 'auto' and reg.get('cdf') == 'unresolved'


def _write_binding(path, binding, previous=None, backup=False):
    """Publish a complete file, checking the snapshot under a registry directory lock."""
    import datetime as dt
    import fcntl
    from tempfile import NamedTemporaryFile

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if previous is not None and (path.is_symlink() or not path.is_file() or read_json(path) != previous):
            return False
        with NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, prefix='.binding-', delete=False) as stream:
            temp = Path(stream.name)
            try:
                json.dump(binding, stream, indent=2, ensure_ascii=False)
                stream.write('\n')
                stream.flush()
                if previous is None:
                    try:
                        os.link(temp, path)
                    except FileExistsError:
                        return False
                else:
                    if backup:
                        stamp = dt.datetime.now()
                        while True:
                            saved = path.with_name(path.name + '.bak-' + stamp.strftime('%Y%m%d-%H%M%S'))
                            try:
                                os.link(path, saved)
                                break
                            except FileExistsError:
                                stamp += dt.timedelta(seconds=1)
                    os.replace(temp, path)
            finally:
                temp.unlink(missing_ok=True)
    finally:
        os.close(fd)
    from .pdkreg import reset_cache
    reset_cache()
    return True


def save_model_repair(path, previous, repaired):
    """Replace a user registry binding only when it still matches the loaded snapshot."""
    from . import pdkreg
    if (not path or Path(path).parent.resolve() != pdkreg.USER_DIR.resolve()
            or repaired is previous or missing_models(repaired)):
        return False
    if pending_cdf(previous) and previous['registration'].get('hash') == _registration_hash(previous):
        repaired = _mark_auto(repaired, 'unresolved')
    return _write_binding(path, repaired, previous=previous, backup=True)


def register_binding(binding, tech_library, folder=None, *, auto=False, cdf='unresolved'):
    """Create a PDK registration. Existing entries are never overwritten by discovery."""
    from . import pdkreg
    b = dict(repair_models(binding))
    b.setdefault('schema', pdkreg.BINDING_SCHEMA)
    meta = dict(b.get('pdk') or {})
    pid = re.sub(r'[^a-z0-9_]+', '_', tech_library.lower()).strip('_') or 'pdk'
    meta['id'] = meta.get('id') or (pid if re.match(r'[a-z]', pid) else 'pdk_' + pid)
    meta['aliases'] = sorted(set(meta.get('aliases') or []) | {tech_library})
    b['pdk'] = meta
    b['technology'] = b.get('technology') or tech_library
    b.setdefault('name', tech_library)
    if auto:
        b = _mark_auto(b, cdf)
    d = Path(folder) if folder else pdkreg.USER_DIR
    stem = re.sub(r'[^A-Za-z0-9_.-]+', '_', meta['id'])
    for suffix in range(1, 1000):
        pid = stem if suffix == 1 else '%s_%d' % (stem, suffix)
        path = d / (pid + '.json')
        match = match_pdk(tech_library)
        if match['pdk']:
            return Path(pdkreg.binding_file(match['pdk']))
        if pdkreg.entry(pid):
            continue
        b['pdk']['id'] = pid
        if auto:
            b = _mark_auto(b, cdf)
        if _write_binding(path, b):
            return path
        pdkreg.reset_cache()
    raise ValueError('No available registration name for %s.' % tech_library)


def _static_binding(cds_lib, tech_library):
    from . import modules
    seed = seed_binding(cds_lib, tech_library)
    views = lambda cells: {k: {'library': tech_library, 'cell': c, 'view': 'symbol'} for k, c in cells.items()}
    return {'workspace': str(Path(cds_lib).parent), 'cds_lib': str(cds_lib), 'technology': tech_library,
            'roles': views(seed['roles']), 'module_roles': {m: views(cells)
                                                             for m, cells in modules.module_overrides(seed['modules']).items()},
            'model_includes': model_includes_for(seed['models'][0]) if seed['models'] else [],
            'status': 'unresolved', 'unresolved': [{'reason': 'Device terminals and CDF have not been read.'}]}


def scan_registry(cds_lib, rows=None):
    """Statically pre-register technology libraries and leave CDF resolution until use."""
    from .pdkreg import _norm
    rows = libraries(cds_lib) if rows is None else rows
    attached = {_norm(r['tech']) for r in rows if r.get('tech') and r['kind'] == 'design'}
    added = []
    for row in rows:
        name, path = row['name'], Path(row['path'])
        if (row['kind'] == 'cadence' or not readable_dir(path)
                or not (_is_file(path / 'tech.db') or _norm(name) in attached)):
            continue
        if match_pdk(name)['how']:
            continue
        try:
            added.append(register_binding(_static_binding(cds_lib, name), name, auto=True))
        except (OSError, ValueError):
            continue
    return added


def cache_resolution(path, previous, binding, *, edited_rows=False):
    """Cache live CDF only for an unedited automatic registration."""
    from . import pdkreg
    reg = previous.get('registration') or {}
    if (Path(path).parent.resolve() == pdkreg.USER_DIR.resolve() and reg.get('source') == 'auto'
            and (edited_rows or pending_cdf(previous)) and reg.get('hash') == _registration_hash(previous)):
        value = _mark_auto(repair_models(binding), 'read')
        return _write_binding(path, value, previous=previous)
    return False


# what the user decided on a device entry; a fresh CDF read of the same master keeps it
USER_MAPPING = ('fin', 'limits')


def keep_user_mapping(entry, old):
    """Carry the user's edits of one device entry (same master) into its fresh resolution: the confirmed
    canonical -> CDF / Spectre mappings of the mapping table, a fin rule and declared limits."""
    confirmed = old.get('parameter_confirmed') or {}
    for canonical, ok in confirmed.items():
        if not ok:
            continue
        for key in ('parameter_map', 'netlist_parameter_map'):
            if canonical in (old.get(key) or {}):
                entry.setdefault(key, {})[canonical] = old[key][canonical]
            elif canonical in (entry.get(key) or {}):
                entry[key].pop(canonical)
        entry.setdefault('parameter_confirmed', {})[canonical] = True
        # a mapping the user set replaces a derived total the resolution found for the same field
        for total, rule in list((entry.get('derived_parameters') or {}).items()):
            if (old.get('parameter_map') or {}).get(canonical) == rule['cdf'] and canonical != total:
                entry['derived_parameters'].pop(total)
                entry['parameter_map'].pop(total, None)
                entry.get('netlist_parameter_map', {}).pop(total, None)
        if entry.get('derived_parameters') == {}:
            entry.pop('derived_parameters')
    for key in USER_MAPPING:
        if old.get(key) and not entry.get(key):
            entry[key] = copy.deepcopy(old[key])


def one_source_per_field(entry, label=''):
    """Enforce one canonical source per Spectre field of a device entry after the user's mappings were merged: a
    user-confirmed mapping wins over a derived total or another automatic mapping of the same Spectre name (else
    the derived total, else the first by name). The losers leave the netlist map (a derived total also its rule).
    Returns a message per resolved conflict, for the user."""
    key = 'netlist_parameter_map' if 'netlist_parameter_map' in entry else 'parameter_map'
    nm = entry.get(key) or {}
    derived = entry.get('derived_parameters') or {}
    confirmed = {k for k, ok in (entry.get('parameter_confirmed') or {}).items() if ok}
    owners = {}
    for canonical, field in nm.items():
        owners.setdefault(field, []).append(canonical)
    messages = []
    for field, sources in sorted(owners.items()):
        if len(sources) < 2:
            continue
        ranked = sorted(sources, key=lambda k: (k not in confirmed, k not in derived, k))
        winner, losers = ranked[0], ranked[1:]
        for loser in losers:
            nm.pop(loser, None)
            if loser in derived:
                derived.pop(loser)
                (entry.get('parameter_map') or {}).pop(loser, None)
        messages.append('%sSpectre field %s had %d sources (%s): kept %s%s, dropped %s' % (
            label + ': ' if label else '', field, len(sources), ', '.join(sorted(sources)), winner,
            ' (user-confirmed)' if winner in confirmed else '', ', '.join(losers)))
    if 'derived_parameters' in entry and not derived:
        entry.pop('derived_parameters')
    return messages


def resolve_devices(rec, binding, selections, profile, cancel_event=None, tail_slots=(), overrides=None):
    """Resolve the selected masters (pdk.resolve_binding) and merge the user's decisions into the result: mapping
    edits of the same master (keep_user_mapping), the user override file of the PDK (pdkparams.apply_overrides,
    ``overrides`` = (folder, pdk id)) and the module devices that were not re-read."""
    from . import modules
    from . import pdk
    mapping = Path(rec['cds_lib'])
    live = pdk.resolve_binding(rec['workspace'] if mapping.name == 'cds.lib' else mapping, selections,
                               model_includes=binding.get('model_includes') or [], profile=profile,
                               lock=pdk.site_lock(rec.get('library')), cancel_event=cancel_event)
    if overrides and overrides[0] and overrides[1]:
        # the saved override file first; the edits of this session (confirmed rows) on top of it
        from . import pdkparams
        live, _ = pdkparams.apply_overrides(live, *overrides)
    for key, entry in modules.entries(live):
        old = modules.entry(binding, key)
        if modules.same_master(old, entry) and old.get('native_derived'):
            entry['native_derived'] = copy.deepcopy(old['native_derived'])
        if modules.same_master(old, entry):
            keep_user_mapping(entry, old)
    conflicts = [m for key, entry in modules.entries(live) for m in one_source_per_field(entry, key)]
    if conflicts:
        live['mapping_conflicts'] = conflicts
    live['roles']['ind'] = copy.deepcopy(modules.IDEAL_IND)
    if 'res_tail' in binding.get('roles', {}):
        live['roles']['res_tail'] = copy.deepcopy(binding['roles']['res_tail'])
    previous = binding.get('module_roles') or {}
    main_switch = (previous.get('array') or {}).get('switch_p')
    if main_switch:
        live.setdefault('module_roles', {}).setdefault('array', {})['switch_p'] = copy.deepcopy(main_switch)
    tail = (live.get('module_roles') or {}).get('tail_array', {})
    for old_slot, entry in (previous.get('tail_array') or {}).items():
        slot = modules.slot_for('tail_array', old_slot) or old_slot
        if slot not in tail_slots:
            tail[slot] = copy.deepcopy(entry)
        elif slot in tail and modules.same_master(entry, tail[slot]):
            # Manual CDF resolution refreshes terminal/parameter data while retaining engineering constraints.
            for field in ('cdl', 'fin', 'geometry_policy', 'limits', 'native_derived', 'resistance_model', 'squares'):
                if field in entry and not tail[slot].get(field):
                    tail[slot][field] = copy.deepcopy(entry[field])
    if tail:
        live.setdefault('module_roles', {})['tail_array'] = tail
    for key in ('aux_array',):
        # a separate aux array whose devices were not re-read keeps its own entries
        for slot, entry in ((previous.get(key) or {}).items()):
            if '%s@%s' % (slot, key) not in selections and slot not in ((live.get('module_roles') or {}).get(key) or {}):
                live.setdefault('module_roles', {}).setdefault(key, {})[slot] = copy.deepcopy(entry)
    live.update({k: binding[k] for k in ('pdk', 'technology', 'name') if k in binding})
    keep_declared(live, binding)
    return live


def keep_declared(live, binding):
    """A CDF read answers terminals and parameters of the chosen masters only. What the binding declares besides (fabrication
    rules, supply, array switch and MOM roles, seeds and limits of a master that stays) is not in it and is kept."""
    from . import modules
    for key, value in binding.items():
        if key not in live and key not in ('unresolved', 'status', 'module_roles', 'mapping_conflicts', 'identity'):
            live[key] = copy.deepcopy(value)
    for role, entry in (binding.get('roles') or {}).items():
        live['roles'].setdefault(role, copy.deepcopy(entry))
    for key, entry in modules.entries(live):
        old = modules.entry(binding, key)
        if old and modules.same_master(old, entry):
            for field, value in old.items():
                if field not in ('derived_parameters', 'parameter_recognition'):    # this read's own conclusions
                    entry.setdefault(field, copy.deepcopy(value))


def bind(cds_lib, library, *, probe=True, profile=None, cancel_event=None, scan=False):
    """Recognize a work library, register an unknown PDK and resolve a pristine seed when Virtuoso is available."""
    from . import modules
    from . import pdk, pdkreg
    runtime = pdk.virtuoso_profile(profile) if probe else None
    rec = describe(cds_lib, library, probe=bool(runtime), profile=runtime, cancel_event=cancel_event)
    if scan:
        scan_registry(rec['cds_lib'])
    result = {'record': rec, 'binding': None, 'path': None}
    if cancel_event is not None and cancel_event.is_set():
        return result
    tech = rec.get('tech_library')
    if tech and not rec['pdk'] and rec['pdk_match']['how'] != 'ambiguous':
        try:
            register_binding(_static_binding(rec['cds_lib'], tech), tech, auto=True)
        except (OSError, ValueError) as exc:
            result['issue'] = str(exc)
            return result
        match = match_pdk(tech, library)
        rec.update(pdk=match['pdk'], pdk_match={k: match[k] for k in ('how', 'name', 'candidates')},
                   locked=bool(match['pdk']))
    if not rec['pdk']:
        return result
    try:
        binding, path = pdkreg.load_binding(rec['pdk'], cds_lib=rec['cds_lib'])
    except (OSError, ValueError) as exc:
        result['issue'] = str(exc)
        return result
    result.update(binding=binding, path=str(path))
    if not pending_cdf(binding):
        return result
    if binding['registration'].get('hash') != _registration_hash(binding):
        result['issue'] = 'This binding was edited; review its device rows and resolve CDF.'
        result['review'] = result['issue']
        return result
    if missing_models(binding):
        location = technology_path(rec['cds_lib'], tech) if tech else None
        chosen = remembered_models(binding)
        models = [] if chosen else model_candidates(location, limit=1) if location else []
        if chosen or models:
            repaired = with_models(binding, chosen or model_includes_for(models[0]))
            if save_model_repair(path, binding, repaired):
                binding, _ = pdkreg.load_binding(path)
                result['binding'] = binding
    if not {'nmos', 'cap', 'res'} <= binding['roles'].keys():
        result['issue'] = 'Choose devices for the empty binding rows, then resolve CDF.'
        result['review'] = result['issue']
        return result
    if not runtime:
        result['issue'] = 'CDF pending; Virtuoso is unavailable.'
        return result
    try:
        live = resolve_devices(rec, binding, dict(modules.entries(binding)), runtime, cancel_event)
        if live.get('mapping_conflicts'):
            result['mapping_conflicts'] = live.pop('mapping_conflicts')
        if len(live['model_includes']) == 1:
            model = live['model_includes'][0]['path']
            if _is_file(model):
                live = with_models(live, _discovered_includes(model, live))
        result['live'] = live
    except (OSError, ValueError, RuntimeError) as exc:
        result['issue'] = 'Virtuoso could not resolve CDF; see the log.'
        result['error'] = str(exc)
    return result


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
    if static == Path(path).name and _is_file(Path(path) / 'tech.db'):
        static = library
    rec['tech_static'] = static
    if probe:
        try:
            mapping = sel['cds_lib'] if Path(sel['cds_lib']).name != 'cds.lib' else None
            got = probe_tech(sel['workspace'], library, profile, cancel_event=cancel_event, lock=lock, cds_lib=mapping)
            rec['tech_probe'] = {k: got[k] for k in ('methods', 'cells')}
            rec['tech_probe']['log'] = got['receipt'].get('log')
            rec['tech_library'], rec['tech_source'] = (got['tech_library'], 'virtuoso') if got['tech_library'] else (static, 'static')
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


# ------------------------------------------------------------------------------------------------ device discovery
DISCOVERY_SCHEMA = 'vco.device-discovery.v1'


def mapping_fingerprint(cds_lib):
    """Fingerprint of the effective library mapping of a workspace: every file of the cds.lib INCLUDE / SOFTINCLUDE
    chain (path, size, mtime and content hash; a missing or unreadable file counts as such) and the libraries it
    resolves to (name, path, present). An in-place edit of any file of the chain, or a library folder appearing or
    disappearing, changes it."""
    digest = hashlib.sha256()
    seen = set()

    def walk(path, depth):
        path = Path(os.path.expandvars(str(path))).expanduser()
        try:
            key = path.resolve()
        except OSError:
            key = path
        if key in seen or depth > 20:
            return
        seen.add(key)
        try:
            st = key.stat()
            data = key.read_bytes()
        except OSError as error:
            digest.update(('FILE\t%s\tmissing:%s\n' % (key, getattr(error, 'errno', ''))).encode())
            return
        digest.update(('FILE\t%s\t%d\t%d\t%s\n' % (key, st.st_size, st.st_mtime_ns,
                                                     hashlib.sha256(data).hexdigest())).encode())
        for head, words in _cds_statements(data.decode(errors='replace')):
            if head in ('INCLUDE', 'SOFTINCLUDE'):
                walk(_cds_path(words[1], str(path.parent)), depth + 1)
    walk(cds_lib, 0)
    try:
        entries = cds_entries(cds_lib)
    except ValueError as error:
        entries = [{'name': None, 'path': str(error), 'exists': False}]
    for e in entries:
        digest.update(('LIB\t%s\t%s\t%s\n' % (e.get('name'), e.get('path'), bool(e.get('exists')))).encode())
    return digest.hexdigest()


def discovery_cache(rec):
    """Cache file of the device discovery of a work library's PDK and workspace mapping (one per PDK and cds.lib)."""
    import hashlib
    cds = str(Path(rec['cds_lib']).resolve())
    key = '%s-%s.json' % (re.sub(r'[^A-Za-z0-9_.-]', '_', rec.get('pdk') or 'unknown'),
                          hashlib.sha256(cds.encode()).hexdigest()[:12])
    return Path(os.environ.get('VCO_USER_STATE') or '~/.vco-design-studio').expanduser() / 'device-discovery' / key


def cached_discovery(rec):
    """The cached discovery ({'libraries': [...], ...}) of ``rec``'s PDK and cds.lib, or None when there is none or
    it is stale: the effective library mapping (``mapping_fingerprint``) changed since it was taken."""
    try:
        data = json.loads(discovery_cache(rec).read_text())
    except (OSError, ValueError):
        return None
    if data.get('schema') != DISCOVERY_SCHEMA or data.get('cds_lib') != str(Path(rec['cds_lib']).resolve()):
        return None
    if data.get('fingerprint') != mapping_fingerprint(rec['cds_lib']):
        return None
    return data


def discover_devices(rec, profile=None, lock=None, refresh=False, cancel_event=None, lock_timeout=None):
    """Libraries / cells / views of the work library's workspace (``pdk.discover``, a read-only Virtuoso batch),
    once per PDK and effective library mapping: a cached result is returned unless ``refresh`` or the mapping changed.
    ``cancel_event`` / ``lock_timeout`` go to the Virtuoso child (``pdk.run_skill``). Returns the discovery with
    ``cached: True|False``."""
    from . import pdk
    if not refresh:
        hit = cached_discovery(rec)
        if hit is not None:
            return dict(hit, cached=True)
    fingerprint = mapping_fingerprint(rec['cds_lib'])      # taken before: an edit during the run makes it stale
    found = pdk.discover(rec['cds_lib'], profile, lock=lock, cancel_event=cancel_event, lock_timeout=lock_timeout)
    data = {'schema': DISCOVERY_SCHEMA, 'pdk': rec.get('pdk'), 'cds_lib': str(Path(rec['cds_lib']).resolve()),
            'fingerprint': fingerprint, 'workspace': found.get('workspace'), 'libraries': found.get('libraries', [])}
    path = discovery_cache(rec)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + '.tmp')
        tmp.write_text(json.dumps(data))
        tmp.replace(path)
    except OSError:
        pass                                    # the result is still used in this window
    return dict(data, cached=False)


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
    if rec.get('cds_lib') and Path(rec['cds_lib']).name != 'cds.lib':
        t['cds_lib'] = rec['cds_lib']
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
    x = ws.add_parser('bind', help='recognize a work library, register its PDK and resolve device CDF when available')
    x.add_argument('--cds-lib', required=True, help='workspace directory or its cds.lib')
    x.add_argument('--library', required=True)
    x.add_argument('--profile', help='native runtime profile JSON')
    x.add_argument('--no-probe', action='store_true', help='use only static library and model discovery')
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
    if c == 'bind':
        result = bind(args.cds_lib, args.library, probe=not args.no_probe, profile=args.profile, scan=True)
        rec, binding, path = (result[k] for k in ('record', 'binding', 'path'))
        if 'live' in result:
            live = result['live']
            if cache_resolution(path, binding, live):
                binding = live
        issue = result.get('issue')
        if binding and missing_models(binding):
            issue = MISSING_MODEL + ' Update model_includes in the binding.'
        if not binding and not issue:
            issue = 'Select a registered PDK for the technology library.'
        return {'schema': SCHEMA, 'work_library': stored(rec), 'binding': path,
                'status': binding.get('status') if binding else 'unresolved',
                'unresolved': binding.get('unresolved', []) if binding else [],
                'mapping_conflicts': result.get('mapping_conflicts', []),
                'next': issue}, 0 if binding else 2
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
