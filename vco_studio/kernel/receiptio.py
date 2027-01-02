"""Receipt files of the Studio (tool contract v1.5 item 6): ``producer`` {tool, version, commit, dirty} and
``relative_paths`` (RFC 6901 JSON pointers of the paths written relative to the receipt's folder). :func:`load` makes
the listed paths absolute again; read a receipt with it, never as plain JSON. Paths outside the folder stay absolute.
Written atomically (temporary file, then rename)."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path

_PRODUCER = {}


def producer():
    """{tool, version, commit, dirty} of this installation (git checkout, else the VERSION record)."""
    if not _PRODUCER:
        from .common import ROOT
        from .site import version
        from .vendored import gitid
        found = gitid.identity(ROOT)
        _PRODUCER.update(tool='ds', version=version(), commit=found.get('commit'), dirty=found.get('dirty'))
    return dict(_PRODUCER)


def _escape(key):
    return str(key).replace('~', '~0').replace('/', '~1')


def _unescape(token):
    return token.replace('~1', '/').replace('~0', '~')


def _relative(value, folder):
    if not isinstance(value, str) or not value.startswith('/') or '\n' in value:
        return None
    try:
        rel = os.path.relpath(os.path.normpath(value), folder)
    except ValueError:
        return None
    if rel == '.' or rel.startswith('..'):
        return None
    return rel


def _walk(node, folder, pointer, found):
    if isinstance(node, dict):
        for key in list(node):
            if key in ('relative_paths', 'producer'):
                continue
            here = pointer + '/' + _escape(key)
            rel = _relative(node[key], folder)
            if rel is not None:
                node[key] = rel
                found.append(here)
            else:
                _walk(node[key], folder, here, found)
    elif isinstance(node, list):
        for i, item in enumerate(node):
            here = '%s/%d' % (pointer, i)
            rel = _relative(item, folder)
            if rel is not None:
                node[i] = rel
                found.append(here)
            else:
                _walk(item, folder, here, found)


def dumps(receipt, path):
    """The text of ``receipt`` as written to ``path``: paths inside its folder relative, producer added."""
    folder = os.path.normpath(str(Path(path).resolve().parent))
    doc = copy.deepcopy(receipt)
    doc.pop('relative_paths', None)
    found = []
    _walk(doc, folder, '', found)
    doc.setdefault('producer', producer())
    doc['relative_paths'] = found
    return json.dumps(doc, indent=2, ensure_ascii=False) + '\n'


def dump(path, receipt):
    """Write ``receipt`` to ``path`` atomically (contract v1.5 receipt form)."""
    from .vendored import fileio
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fileio.atomic_write_text(path, dumps(receipt, path))


def restore(doc, folder):
    """``doc`` with the paths its ``relative_paths`` lists made absolute again (relative to ``folder``)."""
    for pointer in doc.get('relative_paths') or ():
        parts = [_unescape(t) for t in pointer.split('/')[1:]]
        node = doc
        try:
            for part in parts[:-1]:
                node = node[int(part)] if isinstance(node, list) else node[part]
            last = int(parts[-1]) if isinstance(node, list) else parts[-1]
            value = node[last]
        except (KeyError, IndexError, ValueError, TypeError):
            continue
        if isinstance(value, str) and not value.startswith('/'):
            node[last] = os.path.normpath(os.path.join(str(folder), value))
    return doc


def load(path):
    """A receipt read from ``path`` with absolute paths (older receipts without ``relative_paths`` unchanged)."""
    path = Path(path).resolve()
    doc = json.loads(path.read_text(encoding='utf-8'))
    if isinstance(doc, dict) and 'relative_paths' in doc:
        restore(doc, path.parent)['relative_paths'] = []           # absolute now
    return doc


def design_id(record):
    """``design_id`` of a freeze or delivery record. ``physical_identity`` is its former name and stays beside it; two
    different values are an error."""
    known = {record.get(k) for k in ('design_id', 'physical_identity')} - {None}
    if len(known) > 1:
        raise ValueError('the record names two designs: design_id %s, physical_identity %s' % (record['design_id'], record['physical_identity']))
    return known.pop() if known else None


def qualification(freeze):
    """Explicit qualification propagates everywhere; legacy unknown completeness is provisional."""
    provisional = (not freeze or freeze.get('main_codes_complete') is not True
                   or freeze.get('provisional') is True or freeze.get('qualification') == 'provisional')
    return {'provisional': provisional, 'qualification': 'provisional' if provisional else 'qualified_tt_nominal'}
