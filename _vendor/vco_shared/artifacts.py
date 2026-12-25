"""``artifacts.json`` of a run (``ic.artifacts.v1``): the finished artifacts with their content hashes and what each was
made from.  Every workbench and tool writes one when a run ends -- also a failed or cancelled one -- as its last step; a
scheduler reads only this file.

    files = artifacts.listing(folder, ['project.json', 'graph.json'])      # {relative path: sha256}
    artifacts.files_hash(files)                                            # 'sha256:...', the hash of a directory artifact
    artifacts.write(run_dir + '/artifacts.json', doc)                      # checked, atomic
    artifacts.check(doc)                                                   # problems as text; [] = fine

The rules (FRAMEWORK 12.1): ``hash`` covers content only -- no time, host or absolute path; a directory artifact lists
the files that count and is hashed over that list, never over a manifest it brings along; an OA view carries the hash of
the receipt that exported it.  ``kinds`` and tool names are registered in data/artifacts.json."""
import hashlib
import json
import os
import re

from .edautil.fileio import atomic_write_json, sha256_file

SCHEMA = 'ic.artifacts.v1'
STATES = ('done', 'failed', 'cancelled')
VERDICTS = ('pass', 'fail', None)
HASH = re.compile(r'^sha256:[0-9a-f]{64}$')
_HEX = re.compile(r'^[0-9a-f]{64}$')


def registry():
    """{'kinds': {word: meaning}, 'tools': {name: meaning}} (data/artifacts.json)."""
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'artifacts.json'), encoding='utf-8') as fh:
        doc = json.load(fh)
    return {k: dict(doc[k]) for k in ('kinds', 'tools')}


def schema():
    """The JSON schema of the file (data/ic.artifacts.v1.schema.json)."""
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'ic.artifacts.v1.schema.json'),
              encoding='utf-8') as fh:
        return json.load(fh)


# ------------------------------------------------------------------------------------------------ hashes
def tagged(digest):
    """``sha256:<hex>`` of a hex digest or an already tagged hash."""
    text = str(digest).lower()
    text = text if text.startswith('sha256:') else 'sha256:' + text
    if not HASH.match(text):
        raise ValueError('not a sha256: %r' % (digest,))
    return text


def file_hash(path):
    return tagged(sha256_file(str(path)))


def files_hash(files):
    """The hash of a directory artifact from its list ``{relative path: sha256}``: sha256 over the canonical JSON (keys
    sorted, no spaces, bare lower-case hex values, UTF-8).  The paths use ``/`` and stay inside the directory."""
    if not files:
        raise ValueError('a directory artifact lists at least one file')
    rows = {}
    for path, digest in files.items():
        name = str(path)
        if name.startswith('/') or '\\' in name or any(p in ('', '.', '..') for p in name.split('/')):
            raise ValueError('not a relative path inside the directory: %r' % name)
        rows[name] = tagged(digest)[7:]
    text = json.dumps(rows, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return tagged(hashlib.sha256(text.encode('utf-8')).hexdigest())


def listing(folder, names):
    """{relative path: sha256} of the ``names`` in ``folder``; a missing one raises OSError."""
    return {str(n): sha256_file(os.path.join(str(folder), str(n))) for n in sorted(map(str, names))}


# ------------------------------------------------------------------------------------------------ the document
def _row_errors(row, kinds, ids):
    if not isinstance(row, dict):
        return ['not an object']
    out = ['field %s missing' % f for f in ('id', 'kind', 'path', 'hash', 'hash_of') if not row.get(f)]
    if out:
        return out
    if row['kind'] not in kinds:
        out.append('kind %r is not registered' % row['kind'])
    if not HASH.match(str(row['hash'])):
        out.append('hash %r is not sha256:<hex>' % row['hash'])
    if row['hash_of'] not in ('file', 'files'):
        out.append('hash_of %r must be file or files' % row['hash_of'])
    if row['hash_of'] == 'files' and not row.get('files'):
        out.append('files (the list the hash is over) missing')
    if ('schema' in row) == ('format' in row):
        out.append('needs a schema or a format')
    if row.get('verdict') not in VERDICTS:
        out.append('verdict %r must be pass, fail or null' % row['verdict'])
    for src in row.get('from') or []:
        if not isinstance(src, dict) or not src.get('kind') or not HASH.match(str(src.get('hash'))):
            out.append('from: %r needs kind and hash' % (src,))
        elif src.get('id') is not None and not src.get('run_id') and ids.get(src['id']) != src['hash']:
            out.append('from: %s is not an artifact of this file with that hash' % src['id'])
    return out


def check(doc, kinds=None):
    """Problems of an ``ic.artifacts.v1`` document, as text.  ``kinds``: registered words (default: the registry)."""
    kinds = registry()['kinds'] if kinds is None else kinds
    if not isinstance(doc, dict) or doc.get('schema') != SCHEMA:
        return ['schema must be %s' % SCHEMA]
    out = ['field %s missing' % f for f in ('tool', 'command', 'run_id', 'created', 'state', 'result', 'design', 'artifacts')
           if f not in doc]
    if out:
        return out
    if doc['state'] not in STATES:
        out.append('state %r must be one of %s' % (doc['state'], ', '.join(STATES)))
    if not (doc['result'] is None or isinstance(doc['result'], str) and doc['result']):
        out.append('result %r must be a word of the tool, or null' % (doc['result'],))
    out += ['tool.%s missing' % f for f in ('name', 'version', 'commit', 'dirty') if f not in (doc['tool'] or {})]
    rows = doc['artifacts'] or []
    ids = {}
    for row in rows:
        if isinstance(row, dict) and row.get('id'):
            if row['id'] in ids:
                out.append('artifact %s appears twice' % row['id'])
            ids[row['id']] = row.get('hash')
    for row in rows:
        out += ['artifact %s: %s' % (row.get('id') if isinstance(row, dict) else '?', e) for e in _row_errors(row, kinds, ids)]
    return out


def verify(path):
    """Problems of the file at ``path`` against the disk: the shape, and every artifact whose content no longer has its
    hash.  An OA view (``facts.view``) is not read."""
    with open(str(path), encoding='utf-8') as fh:
        doc = json.load(fh)
    out = check(doc)
    if out:
        return out
    base = os.path.dirname(os.path.abspath(str(path)))
    for row in doc['artifacts']:
        if (row.get('facts') or {}).get('view'):
            continue
        target = os.path.join(base, row['path'])
        try:
            if row['hash_of'] == 'file':
                have = file_hash(target)
            else:
                with open(os.path.join(base, row['files']), encoding='utf-8') as fh:
                    listed = json.load(fh)
                have = files_hash(listing(target, listed))
        except (OSError, ValueError) as exc:
            out.append('artifact %s: %s' % (row['id'], exc))
            continue
        if have != row['hash']:
            out.append('artifact %s: content changed (%s)' % (row['id'], row['path']))
    return out


def write(path, doc):
    """Write the checked document atomically.  ValueError names what is wrong; nothing is written then."""
    problems = check(doc)
    if problems:
        raise ValueError('artifacts.json: ' + '; '.join(problems[:5]))
    atomic_write_json(str(path), doc)
    return str(path)
