"""``artifacts.json`` of a Design Studio run (``ic.artifacts.v1``, vco-shared): the finished artifacts with their content
hashes and what each was made from. Written last, also for a failed or cancelled run; another program reads this file
instead of the folder layout. The hashes and the checks are vco-shared's."""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path

from . import receiptio
from .common import write_json
from .vendored import artifacts as shared

NAME = 'artifacts.json'
BLOCK = 'vco'


def design(record):
    """The ``design`` section from {family, variant, pdk, design_id, graph_hash}."""
    record = record or {}
    out = {'block': BLOCK, **{k: record.get(k) for k in ('pdk', 'design_id', 'graph_hash')}}
    if record.get('family'):
        out['structure'] = '%s/%s' % (record['family'], record['variant']) if record.get('variant') else record['family']
    return out


def relative(path, folder):
    """``path`` relative to ``folder`` when it is inside, else absolute."""
    path, folder = Path(path).resolve(), Path(folder).resolve()
    return path.relative_to(folder).as_posix() if folder in path.parents else str(path)


def source(kind, path, *, digest=None, **more):
    """One ``from`` entry: a file made by another run (``digest`` when its hash is not that of the file)."""
    return dict(kind=kind, hash=shared.tagged(digest) if digest else shared.file_hash(path), path=str(Path(path).resolve()), **more)


def design_source(generated):
    """``from`` entry of a generated design folder: the hash over the files its manifest lists. The manifest itself is
    left out (it names the folder). None when a listed file is missing."""
    generated = Path(generated)
    try:
        manifest = json.loads((generated / 'manifest.json').read_text())
        digest = shared.files_hash(shared.listing(generated, manifest['files']))
    except (OSError, ValueError, KeyError):
        return None
    return source('design_dir', generated, digest=digest)


def file_row(folder, ident, kind, path, *, made_from=(), **more):
    """An artifact that is one file. ``more``: schema or format, stage, facts, identity, verdict."""
    return dict(id=ident, kind=kind, path=relative(path, folder), hash=shared.file_hash(path), hash_of='file',
                **{'from': [s for s in made_from if s]}, **more)


def files_row(folder, ident, kind, directory, names, *, made_from=(), **more):
    """An artifact that is a folder: the ``names`` in it count, listed with their hashes in ``<directory>.files.json``."""
    files = shared.listing(directory, names)
    listed = Path(directory).with_name(Path(directory).name + '.files.json')
    write_json(listed, files)
    return dict(id=ident, kind=kind, path=relative(directory, folder), hash=shared.files_hash(files), hash_of='files',
                files=relative(listed, folder), **{'from': [s for s in made_from if s]}, **more)


def write(path, command, run_id, state, rows, *, about=None, result=None, tool=None):
    """Write the file at ``path``; ``about``: the design record; ``tool``: (name, version) of another tool of this checkout
    (default: Design Studio). Raises ValueError for a document the rules refuse."""
    who = receiptio.producer()
    if tool:
        who.update(tool=tool[0], version=tool[1])
    return shared.write(path, {
        'schema': shared.SCHEMA, 'tool': dict(name=who['tool'], **{k: who[k] for k in ('version', 'commit', 'dirty')}),
        'command': command, 'run_id': run_id, 'created': dt.datetime.now().astimezone().isoformat(timespec='seconds'),
        'state': state, 'result': result, 'design': design(about), 'artifacts': list(rows)})


class Recorder:
    """Collects the artifacts of a :class:`toolstatus.Run` and writes the file when the block ends, after the final
    status.json::

        with artifacts.Recorder(output) as made, Run(output, 'native netlist-post') as run:
            made.run = run
            made.rows.append(artifacts.file_row(...))

    A file that cannot be written is reported on standard error; it never replaces the error of the run."""

    def __init__(self, folder):
        self.folder, self.run, self.rows, self.about, self.result = Path(folder).resolve(), None, [], None, None

    def __enter__(self):
        return self

    def __exit__(self, kind, exc, tb):
        if self.run is None or not self.folder.is_dir():
            return False
        doc = self.run.doc
        try:
            write(self.folder / NAME, doc['command'], doc['run_id'], doc['state'], self.rows, about=self.about,
                  result=self.result, tool=(doc['tool'], doc['tool_version']))
        except (OSError, ValueError) as error:
            import sys
            print('artifacts.json was not written: %s' % error, file=sys.stderr)
        return False


def write_beside(target, command, rows, *, about=None):
    """The file of a command without a run folder, beside the one file it wrote (``artifacts.json``, or
    ``<stem>.artifacts.json`` for another name than ``profile.json``). A file of another command is left as it is:
    returns (path or None, warning or None)."""
    import uuid
    target = Path(target)
    path = target.with_name(NAME if target.name == 'profile.json' else target.stem + '.' + NAME)
    if os.path.lexists(str(path)):
        try:
            other = json.loads(path.read_text()).get('command')
        except (OSError, ValueError):
            other = 'unknown'
        if other != command:
            return None, 'artifacts.json was not written: %s belongs to another run (%s)' % (path, other)
    try:
        write(path, command, uuid.uuid4().hex[:12], 'done', rows, about=about)
    except (OSError, ValueError) as error:
        return None, 'artifacts.json was not written: %s' % error
    return path, None
