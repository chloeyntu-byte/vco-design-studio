"""Packs: the rules every tool shares (contract v1.6; schema data/vco.pack.v2.schema.json).

Pure functions over manifests, folders and zips. A tool keeps its own registry, cache, resource lookup and self-tests.

    a pack        a folder <root>/<kind>/<name>/ with pack.json; its id is pack_id(name, kind)
    versions      ranges such as ">=1.2,<2" for ``requires`` and ``api``
    integrity     files_sha256 of the manifest; PACK_SHA256SUMS of a zip
    foreign kinds a tool loads only its own kinds and lists the others from their manifest (scan)"""
import hashlib
import json
import os
import re
import zipfile
from pathlib import Path, PurePosixPath

from .vcoif import schemacheck

SCHEMA = 'vco.pack.v2'
SCHEMA_V1 = 'vco.pack.v1'
MANIFEST = 'pack.json'
SUPPLEMENT = 'supplement.json'      # Design Studio's private data overlay: never part of a pack's files
SUMS = 'PACK_SHA256SUMS'
DEFAULT_BLOCK = 'vco'
# kind -> (id suffix, the tool that loads it). New kinds are registered here first.
KINDS = {
    'schematic': ('', 'ds'),
    'autodesign': ('.autodesign', 'autodesign'),
    'layout': ('.layout', 'layout-gen'),
    'passive': ('.passive', 'flux'),
    'pdk': ('.pdk', None),              # its sections belong to the tools that use them
    'block': ('.block', None),
    'solver': ('.solver', 'flux'),      # private to Flux
}
_NAME = re.compile(r'^[A-Za-z][A-Za-z0-9_]{0,63}$')


class PackError(ValueError):
    pass


# ------------------------------------------------------------------------------------------------ ids and references
def pack_id(name, kind):
    if kind not in KINDS:
        raise PackError('unknown pack kind %r (registered: %s)' % (kind, ', '.join(KINDS)))
    return name + KINDS[kind][0]


def split_id(id):
    """(name, kind) of a pack id; kind None for an unregistered suffix."""
    name, dot, suffix = str(id).partition('.')
    for kind, (ending, _tool) in KINDS.items():
        if ending == dot + suffix:
            return name, kind
    return name, None


def parse_ref(ref):
    """('class_b.layout', 'templates/cmos.json') of ``pack:class_b.layout/templates/cmos.json``."""
    text = str(ref)
    id, slash, rel = text[5:].partition('/') if text.startswith('pack:') else ('', '', '')
    path = PurePosixPath(rel)
    if not id or not rel or path.is_absolute() or '..' in path.parts or '\\' in rel:
        raise PackError('not a pack reference: %r' % text)
    return id, path.as_posix()


# ------------------------------------------------------------------------------------------------ versions
def parse_version(version):
    nums = [int(x) for x in re.findall(r'\d+', str(version))[:3]]
    return tuple(nums + [0] * (3 - len(nums)))


def version_ok(have, spec):
    """``have`` lies in the range ``spec``: comma-separated ``>=X``, ``>X``, ``<=X``, ``<X``, ``==X``, ``X`` (equal); empty
    or ``*``: any version."""
    if spec in (None, '', '*'):
        return True
    version = parse_version(have)
    for clause in str(spec).split(','):
        clause = clause.strip()
        if not clause or clause == '*':
            continue
        m = re.match(r'^(>=|<=|==|>|<|=)?\s*([0-9][0-9.]*)$', clause)
        if not m:
            raise PackError('unsupported version requirement %r' % spec)
        op, want = m.group(1) or '==', parse_version(m.group(2))
        if not {'>=': version >= want, '<=': version <= want, '>': version > want, '<': version < want,
                '==': version == want, '=': version == want}[op]:
            return False
    return True


def requires(manifest, installed):
    """``requires`` rows of ``packs list --json``: [{id, version, ok}]. ``installed``: {pack id: version} of the packs the
    tool can see; ok is None for a pack of a kind the tool may not see at all (no pack of that kind in ``installed``)."""
    kinds = {split_id(i)[1] for i in installed}
    out = []
    for row in manifest.get('requires') or []:
        have = installed.get(row['id'])
        if have is not None:
            ok = version_ok(have, row.get('version'))
        else:
            ok = False if split_id(row['id'])[1] in kinds else None
        out.append({'id': row['id'], 'version': row.get('version'), 'ok': ok})
    return out


def api_errors(manifest, versions):
    """Unmet ``api`` requirements among the names this tool answers for: ``versions`` {name: version}."""
    return ['needs %s %s, this is %s' % (name, spec, versions[name])
            for name, spec in sorted((manifest.get('api') or {}).items())
            if name in versions and not version_ok(versions[name], spec)]


# ------------------------------------------------------------------------------------------------ manifests and files
def _schema():
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', SCHEMA + '.schema.json'),
              encoding='utf-8') as fh:
        return json.load(fh)


def validate(manifest, folder=None):
    """Errors ([] = valid) of the shared part of a manifest. v1 manifests are read as data packs: no ``license`` needed.
    ``folder``: the pack folder, whose name must be the pack's."""
    if not isinstance(manifest, dict):
        return ['not an object']
    doc = dict(manifest)
    if doc.get('schema') == SCHEMA_V1:
        doc['schema'] = SCHEMA
        doc.setdefault('license', 'unstated')
        if 'plugin' in doc:
            return ['a %s manifest cannot carry plug-in code' % SCHEMA_V1]
    errors = schemacheck.check(doc, _schema())
    if errors:
        return errors
    if doc['kind'] not in KINDS:
        return ['unknown pack kind %r' % doc['kind']]
    if not _NAME.match(doc['family']):
        errors.append('family %r is not a pack name' % doc['family'])
    if doc['id'] != pack_id(doc['family'], doc['kind']):
        errors.append('id %r must be %r' % (doc['id'], pack_id(doc['family'], doc['kind'])))
    if folder is not None and os.path.basename(os.path.normpath(str(folder))) != doc['family']:
        errors.append('folder %s does not match family %s' % (os.path.basename(os.path.normpath(str(folder))), doc['family']))
    for spec in [r.get('version') for r in doc.get('requires') or []] + list((doc.get('api') or {}).values()):
        try:
            version_ok('0', spec)
        except PackError as exc:
            errors.append(str(exc))
    return errors


def _listed(rel):
    """Whether a file counts as pack content."""
    path = PurePosixPath(rel)
    return path.name not in (MANIFEST, SUPPLEMENT) and '__pycache__' not in path.parts and path.suffix != '.pyc'


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def file_manifest(folder):
    """{relative path: sha256}: the ``files_sha256`` of a pack folder."""
    folder = Path(str(folder))
    rows = ((p, p.relative_to(folder).as_posix()) for p in sorted(folder.rglob('*')) if p.is_file())
    return {rel: _sha(p.read_bytes()) for p, rel in rows if _listed(rel)}


def compare_files(listed, have):
    """Differences between ``files_sha256`` of a manifest and the files found."""
    if not listed:
        return ['files_sha256 missing']
    return (['missing file %s' % k for k in sorted(set(listed) - set(have))]
            + ['unlisted file %s' % k for k in sorted(set(have) - set(listed))]
            + ['sha256 mismatch %s' % k for k in sorted(set(listed) & set(have)) if listed[k] != have[k]])


def check_files(folder, manifest):
    return compare_files(manifest.get('files_sha256'), file_manifest(folder))


def files_digest(manifest):
    """sha256 of the canonical ``files_sha256`` (the content identity of a pack); None without the list."""
    files = manifest.get('files_sha256')
    return _sha(json.dumps(files, sort_keys=True, separators=(',', ':')).encode()) if files else None


# ------------------------------------------------------------------------------------------------ zips
def build_zip(folders, out):
    """One zip of one or more pack folders: ``<kind>/<name>/...`` and PACK_SHA256SUMS. Same input, same members."""
    members = {}
    for folder in folders:
        folder = Path(str(folder))
        manifest = json.loads((folder / MANIFEST).read_text(encoding='utf-8'))
        errors = validate(manifest, folder) + check_files(folder, manifest)
        if errors:
            raise PackError('%s: %s' % (folder, '; '.join(errors[:8])))
        prefix = '%s/%s/' % (manifest['kind'], manifest['family'])
        if prefix + MANIFEST in members:
            raise PackError('two packs %s' % manifest['id'])
        members[prefix + MANIFEST] = (folder / MANIFEST).read_bytes()
        members.update({prefix + rel: (folder / rel).read_bytes() for rel in manifest['files_sha256']})
    if not members:
        raise PackError('no pack given')
    sums = ''.join('%s  %s\n' % (_sha(members[n]), n) for n in sorted(members))
    out = Path(str(out))
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(str(out), 'w', zipfile.ZIP_DEFLATED) as z:
        for name, data in [(SUMS, sums.encode())] + [(n, members[n]) for n in sorted(members)]:
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.external_attr = 0o644 << 16
            z.writestr(info, data, zipfile.ZIP_DEFLATED)
    return {'zip': str(out), 'files': len(members), 'sha256': _sha(out.read_bytes())}


def _safe(name):
    # the plain form only: `a//b` or `./a` would read as another (even absolute) path once the pack folder is cut off
    path = PurePosixPath(name)
    return path.as_posix() == name and not (path.is_absolute() or '..' in path.parts or re.search(r'[\\:\x00-\x1f]', name))


def read_zip(path):
    """Packs of a zip: [{prefix, manifest, files {relative path: bytes}, errors, code}]. Every pack must be provable:
    listed in PACK_SHA256SUMS, or, in a zip without it (older exports, also ``<name>/`` at the top), by its own
    files_sha256. Raises PackError for a zip that cannot be trusted as a whole; ``errors`` is per pack."""
    with zipfile.ZipFile(str(path)) as z:
        infos = [i for i in z.infolist() if not i.filename.endswith('/')]
        names = [i.filename for i in infos]
        bad = [n for n in names if not _safe(n)] + [i.filename for i in infos if (i.external_attr >> 28) == 0o12]
        if bad or len(set(names)) != len(names):
            raise PackError('unsafe member in the zip: %s' % (bad or 'duplicate names'))
        data = {n: z.read(n) for n in names}
    if SUMS in data:
        want = {}
        for line in data.pop(SUMS).decode('utf-8').splitlines():
            if line.strip():
                digest, _, name = line.partition('  ')
                want[name.strip()] = digest.strip()
        errors = compare_files(want, {n: _sha(b) for n, b in data.items()})
        if errors:
            raise PackError('%s does not match: %s' % (SUMS, '; '.join(errors[:8])))
    heads = sorted(n[:-len(MANIFEST)] for n in data if n.endswith('/' + MANIFEST) and n.count('/') in (1, 2))
    heads = [h for h in heads if not any(h != o and h.startswith(o) for o in heads)]
    if not heads:
        raise PackError('no pack.json in the zip')
    out = []
    for head in heads:
        files = {n[len(head):]: b for n, b in data.items() if n.startswith(head)}
        try:
            manifest = json.loads(files[MANIFEST].decode('utf-8'))
        except ValueError as exc:
            out.append({'prefix': head, 'manifest': None, 'files': files, 'errors': ['pack.json: %s' % exc], 'code': []})
            continue
        errors = validate(manifest, head)
        if isinstance(manifest, dict):
            errors += compare_files(manifest.get('files_sha256'), {r: _sha(b) for r, b in files.items() if _listed(r)})
            if head.count('/') == 2 and head.split('/')[0] != manifest.get('kind'):
                errors.append('pack of kind %s under %s' % (manifest.get('kind'), head))
        out.append({'prefix': head, 'manifest': manifest, 'files': files, 'errors': errors,
                    'code': sorted(r for r in files if r.endswith('.py'))})
    return out


# ------------------------------------------------------------------------------------------------ discovery
def scan(roots, kinds=None):
    """Packs under ``roots`` ([(source, path)] in search order): {packs, shadowed, errors}. The first pack of an id is
    used, later ones are shadowed. ``kinds``: the kinds this tool loads (their manifests are validated); packs of other
    kinds are listed as ``foreign`` from their manifest and never give an error."""
    packs, shadowed, errors, seen = [], [], [], {}
    for source, root in roots:
        for kind in KINDS:
            base = Path(str(root)) / kind
            for folder in sorted(p for p in base.iterdir() if (p / MANIFEST).is_file()) if base.is_dir() else []:
                own = kinds is None or kind in kinds
                try:
                    manifest = json.loads((folder / MANIFEST).read_text(encoding='utf-8'))
                    problems = validate(manifest, folder) if own else []
                    if own and not problems and manifest['kind'] != kind:
                        problems = ['pack of kind %s under %s/' % (manifest['kind'], kind)]
                    if not isinstance(manifest, dict):
                        raise ValueError('not an object')
                except (OSError, ValueError) as exc:
                    manifest, problems = {}, ['pack.json: %s' % exc]
                if problems:
                    if own:
                        errors.append({'path': str(folder), 'errors': problems})
                    continue
                id = manifest.get('id') or pack_id(folder.name, kind)
                row = {'id': id, 'kind': kind, 'source': source, 'root': str(root), 'dir': str(folder),
                       'manifest': manifest, 'foreign': not own}
                if id in seen:
                    shadowed.append(dict(row, used=seen[id]))
                else:
                    seen[id] = str(folder)
                    packs.append(row)
    return {'packs': packs, 'shadowed': shadowed, 'errors': errors}


def list_row(row, installed, errors=()):
    """One row of ``packs list --json`` (contract v1.6) from a :func:`scan` row."""
    manifest = row['manifest']
    folder = Path(row['dir'])
    code = any(p.suffix == '.py' and '__pycache__' not in p.parts for p in folder.rglob('*.py'))
    return {'id': row['id'], 'kind': row['kind'], 'block': manifest.get('block', DEFAULT_BLOCK),
            'version': manifest.get('version'), 'root': row['root'], 'source': row['source'],
            'provides': manifest.get('provides') or {}, 'requires': requires(manifest, installed), 'code': code,
            'license': manifest.get('license'), 'errors': list(errors)}
