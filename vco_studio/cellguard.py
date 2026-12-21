"""Safe writes into an existing work library: ask only about the cells an export really writes, after every
validation step; move replaced cells aside so a failed build leaves the library as it was; list the cells of an
earlier generation that the new design no longer uses."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import uuid

from .pdk import sq

USERS = ('maestro', 'adexl', 'config')        # views of a testbench / user of the design, never an orphan


class CellsKept(RuntimeError):
    """The user kept the existing cells; nothing was written."""


def _locks(path):
    return [str(p) for p in Path(path).rglob('*') if p.name.endswith(('.cdslck', '.oa-lock')) or '.cdslck.' in p.name
            or p.name.startswith('.oa-lock')]


def write_plan(lib, *texts):
    """Every cell / view the SKILL ``texts`` write into ``lib``: {'cells': [...], 'views': {cell: [views]},
    'configs': {cell: [config views]}} (``dbOpenCellViewByType(... "w")``, ``dbCopyCellView`` destinations,
    ``hdbOpen(... "w")``, CDF of a cell), in the order they appear. Generated SKILL names its cells literally (DS and
    the fmp writers alike), so the list is complete before anything is written."""
    q = re.escape(sq(lib))
    name = r'"([A-Za-z0-9_]+)"'
    patterns = (
        ('view', re.compile(r'dbOpenCellViewByType\(\s*' + q + r'\s+' + name + r'\s+' + name +
                            r'\s+(?:"[^"]*"|nil)\s+"[wa]"\s*\)')),
        ('view', re.compile(r'dbCopyCellView\(\s*\w+\s+' + q + r'\s+' + name + r'\s+' + name)),
        ('config', re.compile(r'hdbOpen\(\s*' + q + r'\s+' + name + r'\s+' + name + r'\s+"w"\s*\)')),
        ('cdf', re.compile(r'cdfCreateBaseCellCDF\(\s*ddGetObj\(\s*' + q + r'\s+' + name + r'\s*\)')),
    )
    found = []
    for text in texts:
        hits = [(m.start(), kind, m.group(1), m.group(2) if kind != 'cdf' else None)
                for kind, pat in patterns for m in pat.finditer(text or '')]
        found.extend(sorted(hits, key=lambda f: f[0]))
    cells, views, configs = [], {}, {}
    for _, kind, cell, view in found:
        if cell not in cells:
            cells.append(cell)
        if kind == 'view' and view not in views.setdefault(cell, []):
            views[cell].append(view)
        elif kind == 'config' and view not in configs.setdefault(cell, []):
            configs[cell].append(view)
    return {'cells': cells, 'views': views, 'configs': configs}


def merge_plans(*plans):
    out = {'cells': [], 'views': {}, 'configs': {}}
    for plan in plans:
        for cell in plan.get('cells', ()):
            if cell not in out['cells']:
                out['cells'].append(cell)
        for key in ('views', 'configs'):
            for cell, names in (plan.get(key) or {}).items():
                for v in names:
                    if v not in out[key].setdefault(cell, []):
                        out[key][cell].append(v)
    return out


def _identity(path):
    """(device, inode, ctime) of a cell folder: an inode number can be reused by a folder made again after a removal,
    its change time is new (it changes only when the folder's own entries change)."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return [st.st_dev, st.st_ino, st.st_ctime_ns]


class CellGuard:
    """``prepare()`` before the native build, ``stage()`` / ``claim()`` around every native run that writes,
    ``rollback()`` when it fails, ``receipt()`` for the record.

    ``cells``: every cell the export writes (the hierarchy and its auxiliaries: nport / fit / quick-model helpers,
    :func:`write_plan`). ``existing``: the target is a library of the user's workspace (else a fresh private library).
    ``overwrite``: replacement already agreed (CLI ``--overwrite``). Otherwise ``confirm(cells)`` decides; without
    a ``confirm`` existing cells are refused, as before.

    Ownership: each native run starts with a prologue (``stage``) that records which of the cells are absent at
    that moment; after the run (``claim``) a cell that was absent and now exists was created by this export, and its
    folder identity (device, inode, change time) is recorded. A rollback moves only those cells, and only while the
    folder is still the one recorded; a same-name cell made by anyone else is left where it is and listed."""

    def __init__(self, libpath, cells, folder, existing, overwrite=False, confirm=None):
        self.libpath, self.cells = Path(libpath), list(dict.fromkeys(cells))
        self.folder = Path(folder)
        self.existing, self.overwrite, self.confirm = existing, bool(overwrite), confirm
        self.backup = self.folder / 'replaced-cells'
        self.moved = []
        self.prepared = False                     # set when every replaced cell is aside
        self.transaction = uuid.uuid4().hex
        self.owned = {}                           # cell -> {'id': [dev, ino], 'stage': name}
        self.stages = []

    def present(self):
        return [cell for cell in self.cells if os.path.lexists(self.libpath / cell)]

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

    def stage(self, lib, name, refuse=()):
        """(SKILL prologue, record path) for a native run named ``name``: it records, before anything is written,
        which of the guarded cells exist. ``refuse``: cells this run creates; one that exists already (made by
        someone else after ``prepare``) stops the run before it writes."""
        out = self.folder / ('cell-transaction-%s.tsv' % name)
        names = ' '.join(sq(c) for c in self.cells)
        body = ('txnOut=outfile(%(out)s)\n'
                'unless(txnOut error("Cannot record the cell transaction"))\n'
                'fprintf(txnOut "TXN\\t%(txn)s\\n")\n'
                'foreach(txnCell list(%(names)s)\n'
                ' fprintf(txnOut "CELL\\t%%s\\t%%s\\n" txnCell if(ddGetObj(%(lib)s txnCell) "present" "absent")))\n'
                'close(txnOut)\n') % {'out': sq(str(out)), 'txn': self.transaction, 'names': names, 'lib': sq(lib)}
        for cell in refuse:
            body += 'when(ddGetObj(%s %s) error(%s))\n' % (
                sq(lib), sq(cell), sq('%s/%s exists although this export did not write it; nothing was written'
                                      % (lib, cell)))
        return body, out

    def claim(self, record):
        """After a native run (also a failed one): the cells it created become this export's (``owned``)."""
        record = Path(record)
        try:
            rows = [line.split('\t') for line in record.read_text().splitlines()]
        except OSError:
            return []
        if not rows or rows[0] != ['TXN', self.transaction]:
            return []
        claimed = []
        for row in rows[1:]:
            if len(row) != 3 or row[0] != 'CELL' or row[1] not in self.cells:
                continue
            cell, state = row[1], row[2]
            ident = _identity(self.libpath / cell)
            mine = self.owned.get(cell)
            if mine and ident and ident[:2] == mine['id'][:2] and state == 'present':
                mine['id'] = ident             # the same folder, given more views by this run
            elif state == 'absent' and ident and not mine:
                self.owned[cell] = {'id': ident, 'stage': record.stem}
                claimed.append(cell)
        self.stages.append(record.stem)
        return claimed

    def owns(self, cell):
        mine = self.owned.get(cell)
        return bool(mine) and _identity(self.libpath / cell) == mine['id'] and not (self.libpath / cell).is_symlink()

    def _restore(self):
        """Put back the cells this guard moved (only those) whose place in the library is free."""
        restored = []
        for cell in list(self.moved):
            if not os.path.lexists(self.libpath / cell) and (self.backup / cell).exists():
                (self.backup / cell).rename(self.libpath / cell)
                restored.append(cell)
                self.moved.remove(cell)
        return restored

    def rollback(self):
        """Move aside what this export wrote and put the replaced cells back. Only cells this transaction created
        (``owns``) are moved; any other cell of the same name is left where it is (``left_alone``, with the reason),
        and a replaced cell whose place it occupies stays in the backup (``not_restored``)."""
        removed, left = [], []
        failed = self.folder / 'failed-cells'
        for cell in self.cells if self.prepared else ():
            path = self.libpath / cell
            if not os.path.lexists(path):
                continue
            if not self.owns(cell):
                why = ('changed since this export wrote it' if cell in self.owned else
                       'not written by this export (it existed when the build started)')
                left.append({'cell': cell, 'reason': why})
            elif _locks(path):
                left.append({'cell': cell, 'reason': 'open in Virtuoso (lock files)'})
            else:
                failed.mkdir(parents=True, exist_ok=True)
                path.rename(failed / cell)
                removed.append(cell)
        restored = self._restore()
        result = {'removed_partial': removed, 'restored': restored,
                  'partial_cells': str(failed) if removed else None}
        if left:
            result['left_alone'] = left
        if self.moved:
            result['not_restored'] = {'cells': list(self.moved), 'backup': str(self.backup)}
        if left or self.moved:
            lines = ['%s left in the library: %s' % (r['cell'], r['reason']) for r in left]
            lines += ['%s stays in %s: its place in the library is taken' % (c, self.backup) for c in self.moved]
            (self.folder / 'rollback.log').write_text('\n'.join(lines) + '\n')
            result['log'] = str(self.folder / 'rollback.log')
        return result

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
