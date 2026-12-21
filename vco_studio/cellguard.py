"""Safe writes into an existing work library: ask only about the cells an export really writes, after every
validation step; move replaced cells aside so a failed build leaves the library as it was; list the cells of an
earlier generation that the new design no longer uses."""
from __future__ import annotations

import json
from pathlib import Path
import shutil

from .pdk import sq

USERS = ('maestro', 'adexl', 'config')        # views of a testbench / user of the design, never an orphan


class CellsKept(RuntimeError):
    """The user kept the existing cells; nothing was written."""


def _locks(path):
    return [str(p) for p in Path(path).rglob('*') if p.name.endswith(('.cdslck', '.oa-lock')) or '.cdslck.' in p.name
            or p.name.startswith('.oa-lock')]


class CellGuard:
    """``prepare()`` before the native build, ``rollback()`` when it fails, ``receipt()`` for the record.

    ``existing``: the target is a library of the user's workspace (else a fresh private library, nothing to guard).
    ``overwrite``: replacement already agreed (CLI ``--overwrite``). Otherwise ``confirm(cells)`` decides; without
    a ``confirm`` existing cells are refused, as before."""

    def __init__(self, libpath, cells, folder, existing, overwrite=False, confirm=None):
        self.libpath, self.cells = Path(libpath), list(dict.fromkeys(cells))
        self.folder = Path(folder)
        self.existing, self.overwrite, self.confirm = existing, bool(overwrite), confirm
        self.backup = self.folder / 'replaced-cells'
        self.moved = []

    def present(self):
        return [cell for cell in self.cells if (self.libpath / cell).exists()]

    def prepare(self):
        if not self.existing:
            return []
        present = self.present()
        if not present:
            return []
        if not self.overwrite:
            if self.confirm is None:
                raise FileExistsError('Refusing existing target cell(s) %s (use --overwrite)' % ', '.join(present))
            if not self.confirm(present):
                raise CellsKept('existing cells were kept: ' + ', '.join(present))
        locked = [lock for cell in present for lock in _locks(self.libpath / cell)]
        if locked:
            raise FileExistsError('Close these cells in Virtuoso before replacing them: ' + ', '.join(locked[:6]))
        self.backup.mkdir(parents=True, exist_ok=False)
        for cell in present:
            (self.libpath / cell).rename(self.backup / cell)
            self.moved.append(cell)
        return present

    def rollback(self):
        """Remove what the failed build wrote and put the replaced cells back."""
        removed = []
        failed = self.folder / 'failed-cells'
        for cell in self.cells:
            path = self.libpath / cell
            if path.exists() and not _locks(path):
                failed.mkdir(parents=True, exist_ok=True)
                path.rename(failed / cell)
                removed.append(cell)
        restored = []
        for cell in self.moved:
            if not (self.libpath / cell).exists():
                (self.backup / cell).rename(self.libpath / cell)
                restored.append(cell)
        return {'removed_partial': removed, 'restored': restored,
                'partial_cells': str(failed) if removed else None}

    def receipt(self):
        return {'replaced': self.moved, 'backup': str(self.backup)} if self.moved else None


def reference_scan(lib, top, out, limit=400):
    """SKILL (appended to the build): views of the library's cells and the masters their schematic views use.
    Libraries larger than ``limit`` cells are scanned only for the cells named after ``top``."""
    return ('refOut=outfile(%(out)s)\nrefCells=ddGetObj(%(lib)s)~>cells\n'
            'foreach(c refCells when(length(refCells)<=%(limit)d || c~>name==%(top)s || '
            'strncmp(c~>name %(prefix)s %(n)d)==0\n'
            ' fprintf(refOut "CELL\\t%%s\\t%%s\\n" c~>name buildString(c~>views~>name ","))\n'
            ' foreach(v c~>views when(strncmp(v~>name "schematic" 9)==0\n'
            '  refCv=car(errset(dbOpenCellViewByType(%(lib)s c~>name v~>name nil "r")))\n'
            '  when(refCv foreach(h refCv~>instHeaders fprintf(refOut "REF\\t%%s\\t%%s\\t%%s\\n" c~>name h~>libName '
            'h~>cellName)))))))\nclose(refOut)\n'
            % {'out': sq(str(out)), 'lib': sq(lib), 'top': sq(top), 'prefix': sq(top + '_'), 'n': len(top) + 1,
               'limit': limit})


def orphan_cells(scan, lib, top, written):
    """Cells named after ``top`` (``top`` or ``top_*``) that the new design does not write and nothing live uses:
    live are the written cells, the cells not named after ``top`` and the users of the design (a cell with a
    maestro / adexl / config view or one that instantiates ``top``); everything they reach stays."""
    views, refs = {}, {}
    for row in Path(scan).read_text().splitlines():
        parts = row.split('\t')
        if parts[0] == 'CELL' and len(parts) == 3:
            views[parts[1]] = set(filter(None, parts[2].split(',')))
        elif parts[0] == 'REF' and len(parts) == 4:
            if parts[2] == lib:
                refs.setdefault(parts[1], set()).add(parts[3])
    named = {cell for cell in views if cell == top or cell.startswith(top + '_')}
    live = set(written) | (set(views) - named)
    live |= {cell for cell in named if views[cell] & set(USERS) or top in refs.get(cell, ())}
    stack = list(live)
    while stack:
        for used in refs.get(stack.pop(), ()):
            if used not in live:
                live.add(used)
                stack.append(used)
    return sorted(named - live)


def remove_cells(libpath, cells, destination):
    """Move ``cells`` out of the library into ``destination`` (recoverable); refuses cells open in Virtuoso."""
    libpath, destination = Path(libpath), Path(destination)
    locked = [lock for cell in cells for lock in _locks(libpath / cell)]
    if locked:
        raise FileExistsError('Close these cells in Virtuoso first: ' + ', '.join(locked[:6]))
    destination.mkdir(parents=True, exist_ok=True)
    moved = []
    for cell in cells:
        if (libpath / cell).is_dir() and not (libpath / cell).is_symlink():
            shutil.move(str(libpath / cell), str(destination / cell))
            moved.append(cell)
    (destination / 'removed-cells.json').write_text(json.dumps({'library_path': str(libpath), 'cells': moved},
                                                               indent=2))
    return moved
