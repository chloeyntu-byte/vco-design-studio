"""Pins of the generated cells as they are on disk now: check, and repair of dropped connections.

A build is verified when it is written (symcheck.py). Later a Virtuoso session that still holds a replaced symbol in
memory can damage the result: "Check and Save" of the parent schematic drops the connections to the pins the old symbol
does not have, and saves that. The drawing looks right (the wire is there, the symbol on disk has the pin), a new
session and a full netlist keep the short instance line, and Spectre stops with "requires 4 terminals, but has only 3".

``check`` reads the cells the last verified export recorded (cellguard.RECORD; other cells are never touched) in a new
Virtuoso process and compares every instance with the pins of its master. ``repair`` extracts the schematics that lost
connections again: the wires are still drawn, so the connections come back. A cell open for edit is reported, not
forced. Cells of others that use the design (a testbench) are only reported."""

from pathlib import Path

from . import cellguard, symcheck
from .pdk import sq


def _damaged(problems):
    """Schematic views named by instance problems, [(cell, view)]."""
    return sorted({tuple(p.split(' instance ', 1)[0].split('/', 1)) for p in problems if ' instance ' in p})


def _extract(lib, views):
    body = ''
    for cell, view in views:
        name = '%s/%s' % (cell, view)
        body += ('cv=dbOpenCellViewByType(%s %s %s "schematic" "a")\n' % (sq(lib), sq(cell), sq(view)) +
                 'unless(cv error(%s))\n' % sq('Cannot open %s for edit' % name) +
                 'schCheck(cv)\nunless(dbSave(cv) error(%s))\ndbClose(cv)\n' % sq('Cannot save ' + name))
    return body


def check(target, folder, *, repair=False, profile=None, cancel_event=None):
    """{'status': 'ok' | 'repaired' | 'mismatch' | 'not_generated', 'cells', 'problems', 'found', 'repaired',
    'users'} of the design ``target`` ({'workspace', 'library', 'library_path', 'cell'}). ``problems`` are the lines
    that remain, ``found`` those before a repair, ``users`` other cells whose instances no longer match."""
    from .native import _private_mapping, run_skill
    lib, top, libpath, folder = target['library'], target['cell'], Path(target['library_path']), Path(folder)
    cells = [c for c in cellguard.generated_cells(libpath, top) if (libpath / c).is_dir()]
    if top not in cells:
        return {'status': 'not_generated', 'cells': 0, 'problems': [], 'found': [], 'repaired': [], 'users': []}
    folder.mkdir(parents=True, exist_ok=True)

    def read(name, before=''):
        worker = folder / name
        _private_mapping(worker, target['workspace'], lib, libpath)
        pins, users = folder / (name + '-pins.tsv'), folder / (name + '-users.tsv')
        run_skill(target['workspace'], before + symcheck.script(lib, cells, pins) + symcheck.users_script(lib, cells, top, users),
                  worker, profile, cancel_event=cancel_event, timeout=600)
        return symcheck.check(pins, lib, cells)['problems'], symcheck.check_users(users)

    problems, users = read('check')
    out = {'status': 'mismatch' if problems else 'ok', 'cells': len(cells), 'problems': problems, 'found': problems,
           'repaired': [], 'users': symcheck.user_warnings(users)}
    views = _damaged(problems)
    if not repair or not views:
        return out
    locked = [lock for cell, view in views for lock in cellguard._locks(libpath / cell / view)]
    if locked:
        out['locked'] = locked
        return out
    out['problems'], users = read('repair', _extract(lib, views))
    out.update(status='mismatch' if out['problems'] else 'repaired', users=symcheck.user_warnings(users),
               repaired=['%s/%s' % v for v in views])
    return out


def lines(result):
    """Log lines [(level, text)] of a ``check`` result."""
    if result['status'] == 'not_generated':
        return [('INFO', 'Pin check skipped: this cell was not generated here')]
    out = [('WARN', 'Pins do not match: ' + p) for p in result['problems']]
    if result.get('locked'):
        out.append(('WARN', 'Not repaired, open in Virtuoso (close without saving, then check again): '
                    + ', '.join(result['locked'][:4])))
    if result['repaired']:
        out.append(('WARN', 'Connections restored in %s: they had been dropped, as a Check and Save does in a Virtuoso '
                    'session that still has the earlier symbols in memory. Reload that session (refresh script of the last '
                    'export, or restart it) before saving again. Was: %s' % (', '.join(result['repaired']),
                                                                            '; '.join(result['found']))))
    out += [('WARN', u) for u in result['users']]
    if result['status'] == 'ok':
        out.append(('INFO', 'Pins of %d generated cells match (read from the library on disk)' % result['cells']))
    return out
