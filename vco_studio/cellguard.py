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
        self.prepared = False                     # set when every replaced cell is aside

    def present(self):
        return [cell for cell in self.cells if (self.libpath / cell).exists()]

    def prepare(self):
        """Move the replaced cells aside. Transactional: every successful move is recorded (``moved``) and a
        failure part-way restores exactly those cells before it re-raises; ``rollback()`` may follow safely."""
        present = self.present() if self.existing else []
        if not present:
            self.prepared = True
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
        try:
            for cell in present:
                (self.libpath / cell).rename(self.backup / cell)
                self.moved.append(cell)
        except BaseException:
            self._restore()
            raise
        self.prepared = True
        return present

    def _restore(self):
        """Put back the cells this guard moved (only those) whose place in the library is free."""
        restored = []
        for cell in list(self.moved):
            if not (self.libpath / cell).exists() and (self.backup / cell).exists():
                (self.backup / cell).rename(self.libpath / cell)
                restored.append(cell)
                self.moved.remove(cell)
        return restored

    def rollback(self):
        """Remove what the failed build wrote and put the replaced cells back. Before ``prepare()`` completed
        nothing was built: only the cells already moved aside are restored, the others are left untouched."""
        removed = []
        failed = self.folder / 'failed-cells'
        for cell in self.cells if self.prepared else ():
            path = self.libpath / cell
            if path.exists() and not _locks(path):
                failed.mkdir(parents=True, exist_ok=True)
                path.rename(failed / cell)
                removed.append(cell)
        restored = self._restore()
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


RECORD = '.vco-studio-generated.json'       # beside the cells: what each verified export of a top cell wrote


def generated_cells(libpath, top):
    """Cells the previous verified export of ``top`` recorded in the library (``record_generation``); [] when
    there is no record. Only these are ever candidates for removal."""
    try:
        data = json.loads((Path(libpath) / RECORD).read_text())
    except (OSError, ValueError):
        return []
    cells = ((data.get('tops') or {}).get(top) or {}).get('cells') or []
    return [str(c) for c in cells if isinstance(c, str)]


def record_generation(libpath, top, cells, receipt=None):
    """Record the cells a verified export of ``top`` generated (plus earlier generated cells still in the library
    that the user has not removed yet), with the receipt that verified them."""
    path = Path(libpath) / RECORD
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        data = {}
    tops = data.setdefault('tops', {})
    tops[top] = {'cells': sorted(set(cells)), 'receipt': str(receipt) if receipt else None}
    data['schema'] = 'vco.generated-cells.v1'
    path.write_text(json.dumps(data, indent=2))
    return tops[top]


def forget_cells(libpath, top, cells):
    """Drop removed cells from the record of ``top``."""
    kept = [c for c in generated_cells(libpath, top) if c not in set(cells)]
    path = Path(libpath) / RECORD
    if path.is_file():
        data = json.loads(path.read_text())
        data.setdefault('tops', {}).setdefault(top, {})['cells'] = kept
        path.write_text(json.dumps(data, indent=2))


def orphan_cells(scan, lib, top, written, previous):
    """Cells the previous verified export recorded (``previous``, :func:`generated_cells`) that the new design
    does not write and nothing live uses. Every other cell is live (hand-made cells named like the design
    included); so are the users of the design (a cell with a maestro / adexl / config view or one that
    instantiates ``top``); everything they reach stays."""
    views, refs = {}, {}
    for row in Path(scan).read_text().splitlines():
        parts = row.split('\t')
        if parts[0] == 'CELL' and len(parts) == 3:
            views[parts[1]] = set(filter(None, parts[2].split(',')))
        elif parts[0] == 'REF' and len(parts) == 4:
            if parts[2] == lib:
                refs.setdefault(parts[1], set()).add(parts[3])
    candidates = {cell for cell in previous if cell in views} - set(written)
    live = set(written) | (set(views) - candidates)
    live |= {cell for cell in candidates if views[cell] & set(USERS) or top in refs.get(cell, ())}
    stack = list(live)
    while stack:
        for used in refs.get(stack.pop(), ()):
            if used not in live:
                live.add(used)
                stack.append(used)
    return sorted(candidates - live)


def referenced(libpath, cells):
    """Re-check on disk, right before a removal: {cell: [cells that still mention it]} for ``cells`` named in a
    non-layout view (schematic, symbol, config, maestro, ...) of any other cell of the library. Conservative: a
    name found anywhere keeps the cell."""
    import re
    libpath, cells = Path(libpath), list(cells)
    pats = {c: re.compile(rb'(?<![A-Za-z0-9_])' + re.escape(c.encode()) + rb'(?![A-Za-z0-9_])') for c in cells}
    hits = {}
    for other in sorted(libpath.iterdir()) if libpath.is_dir() else ():
        if other.name in cells or not other.is_dir():
            continue
        for view in other.iterdir():
            if not view.is_dir() or view.name.startswith('layout'):
                continue
            for f in view.rglob('*'):
                try:
                    if not f.is_file() or f.stat().st_size > 64 << 20:
                        continue
                    data = f.read_bytes()
                except OSError:
                    continue
                for cell, pat in pats.items():
                    if pat.search(data) and other.name not in hits.get(cell, []):
                        hits.setdefault(cell, []).append(other.name)
    return hits


def remove_cells(libpath, cells, destination, top=None):
    """Move ``cells`` out of the library into ``destination`` (recoverable); refuses cells open in Virtuoso.
    References are checked again first: a cell another cell still names is kept (``kept``). With ``top`` the
    moved cells leave its generation record."""
    libpath, destination = Path(libpath), Path(destination)
    locked = [lock for cell in cells for lock in _locks(libpath / cell)]
    if locked:
        raise FileExistsError('Close these cells in Virtuoso first: ' + ', '.join(locked[:6]))
    users = referenced(libpath, cells)
    destination.mkdir(parents=True, exist_ok=True)
    moved = []
    for cell in cells:
        if cell in users:
            continue
        if (libpath / cell).is_dir() and not (libpath / cell).is_symlink():
            shutil.move(str(libpath / cell), str(destination / cell))
            moved.append(cell)
    (destination / 'removed-cells.json').write_text(json.dumps({'library_path': str(libpath), 'cells': moved,
                                                                'kept': users}, indent=2))
    if top and moved:
        forget_cells(libpath, top, moved)
    return moved
