"""Symbol / schematic consistency of the generated cells, read back from OA after every native build, and the
reload script for Virtuoso sessions that still hold the replaced cells in memory (docs/NATIVE.md).

Check (``script`` + ``check``), per generated cell:
- the cell has a symbol view;
- every schematic view (``schematic``, ``schematic_ideal``, ``schematic_lvs``, the model views of a config build ...)
  has exactly the symbol's terminals: names, directions and bus widths;
- every instance (of any library, the ``basic`` pins / no-connects aside) connects every terminal of its master by
  name, each to a net that exists in the cell, with the master terminal's width.

A Virtuoso session that had a replaced cell open keeps the old cellview in memory (an instance master stays loaded
after its window is closed): a parent schematic opened again binds to the old symbol, so symbol terminals and
schematic pins disagree although the library on disk is consistent. ``refresh_script`` writes the SKILL that reloads
these cellviews (``dbRefreshCellView``) in such a session.
"""
from __future__ import annotations

from pathlib import Path

from .pdk import sq

SKIP_LIBS = ('basic',)


def script(lib, cells, out):
    """SKILL appended to a native batch: TERM / INST / MTERM / ITERM / NET rows of the symbol and every schematic
    view of ``cells`` of ``lib`` into ``out``."""
    names = ' '.join(sq(c) for c in cells)
    return '''symOut=outfile(%(out)s)
foreach(symCell list(%(names)s)
 symDd=ddGetObj(%(lib)s symCell)
 unless(symDd fprintf(symOut "CELL\\t%%s\\tmissing\\n" symCell))
 when(symDd
  fprintf(symOut "CELL\\t%%s\\tpresent\\n" symCell)
  foreach(symView sort(symDd~>views~>name nil) fprintf(symOut "HAS\\t%%s\\t%%s\\n" symCell symView))
  foreach(symView sort(symDd~>views~>name nil)
   when(symView=="symbol" || strncmp(symView "schematic" 9)==0
    symCv=car(errset(dbOpenCellViewByType(%(lib)s symCell symView nil "r")))
    unless(symCv fprintf(symOut "VIEW\\t%%s\\t%%s\\tunreadable\\n" symCell symView))
    when(symCv
     fprintf(symOut "VIEW\\t%%s\\t%%s\\t%%s\\n" symCell symView symCv~>cellViewType)
     foreach(symT symCv~>terminals
      fprintf(symOut "TERM\\t%%s\\t%%s\\t%%s\\t%%s\\t%%d\\n" symCell symView symT~>name symT~>direction symT~>numBits))
     when(symView!="symbol"
      foreach(symN symCv~>nets fprintf(symOut "NET\\t%%s\\t%%s\\t%%s\\t%%d\\n" symCell symView symN~>name symN~>numBits))
      foreach(symI symCv~>instances
       unless(member(symI~>libName '(%(skip)s))
        fprintf(symOut "INST\\t%%s\\t%%s\\t%%s\\t%%s\\t%%s\\t%%s\\t%%L\\n" symCell symView symI~>name symI~>libName
                symI~>cellName symI~>viewName if(symI~>master t nil))
        when(symI~>master
         foreach(symM symI~>master~>terminals
          fprintf(symOut "MTERM\\t%%s\\t%%s\\t%%s\\t%%s\\t%%d\\n" symCell symView symI~>name symM~>name symM~>numBits)))
        foreach(symIt symI~>instTerms
         fprintf(symOut "ITERM\\t%%s\\t%%s\\t%%s\\t%%s\\t%%s\\n" symCell symView symI~>name symIt~>name
                 if(symIt~>net symIt~>net~>name ""))))))
     dbClose(symCv))))))
close(symOut)
''' % {'out': sq(str(out)), 'names': names, 'lib': sq(lib), 'skip': ' '.join(sq(x) for x in SKIP_LIBS)}


def users_script(lib, cells, top, out, limit=400):
    """SKILL: the instances of ``cells`` in the schematic views of the library's other cells (a testbench, a hand-made
    cell, a cell of an earlier generation): master terminals and the instance's connections, rows UINST / UMTERM /
    UITERM. Libraries larger than ``limit`` cells are scanned only for the cells named after ``top``."""
    names = ' '.join(sq(c) for c in cells)
    return '''usrOut=outfile(%(out)s)
usrWritten=list(%(names)s)
usrCells=ddGetObj(%(lib)s)~>cells
foreach(usrC usrCells
 when(!member(usrC~>name usrWritten) && (length(usrCells)<=%(limit)d || strncmp(usrC~>name %(top)s %(n)d)==0)
  foreach(usrV usrC~>views
   when(strncmp(usrV~>name "schematic" 9)==0
    usrCv=car(errset(dbOpenCellViewByType(%(lib)s usrC~>name usrV~>name nil "r")))
    when(usrCv
     foreach(usrI usrCv~>instances
      when(usrI~>libName==%(lib)s && member(usrI~>cellName usrWritten)
       fprintf(usrOut "UINST\\t%%s\\t%%s\\t%%s\\t%%s\\n" usrC~>name usrV~>name usrI~>name usrI~>cellName)
       when(usrI~>master foreach(usrM usrI~>master~>terminals
        fprintf(usrOut "UMTERM\\t%%s\\t%%s\\t%%s\\t%%s\\n" usrC~>name usrV~>name usrI~>name usrM~>name)))
       foreach(usrIt usrI~>instTerms
        fprintf(usrOut "UITERM\\t%%s\\t%%s\\t%%s\\t%%s\\n" usrC~>name usrV~>name usrI~>name usrIt~>name))))
     dbClose(usrCv))))))
close(usrOut)
''' % {'out': sq(str(out)), 'names': names, 'lib': sq(lib), 'limit': limit, 'top': sq(top), 'n': len(top)}


def check_users(path, orphans=()):
    """[{'cell', 'view', 'instance', 'master', 'missing', 'extra', 'orphan'}]: instances of regenerated cells in other
    cells of the library whose connections no longer match the new terminals (``users_script``)."""
    insts, mterms, iterms = {}, {}, {}
    for r in _rows(path):
        key = tuple(r[1:4])
        if r[0] == 'UINST':
            insts[key] = r[4]
        elif r[0] == 'UMTERM':
            mterms.setdefault(key, set()).add(r[4])
        elif r[0] == 'UITERM':
            iterms.setdefault(key, set()).add(r[4])
    out = []
    for key, master in sorted(insts.items()):
        have, want = iterms.get(key, set()), mterms.get(key, set())
        if have != want:
            out.append({'cell': key[0], 'view': key[1], 'instance': key[2], 'master': master,
                        'missing': sorted(want - have), 'extra': sorted(have - want), 'orphan': key[0] in set(orphans)})
    return out


def user_warnings(stale):
    """One log line per stale user instance (``check_users``)."""
    lines = []
    for row in stale:
        what = '; '.join(x for x in ('new terminal(s) not connected: ' + ', '.join(row['missing']) if row['missing'] else '',
                                     'old connection(s): ' + ', '.join(row['extra']) if row['extra'] else '') if x)
        lines.append('%s/%s instance %s of the regenerated %s no longer matches its terminals (%s)%s'
                     % (row['cell'], row['view'], row['instance'], row['master'], what,
                        '; the cell is no longer used by the design' if row['orphan'] else
                        '; update that cell (for a testbench: generate it again)'))
    return lines


def _rows(path):
    return [line.split('\t') for line in Path(path).read_text().splitlines() if line.strip()]


def check(path, lib, cells, manifest=None, configs=None, pending=None):
    """Summary of a ``script`` readback: {'ok', 'cells', 'views', 'instances', 'terminals', 'problems', 'pending'}
    (problems: one plain sentence each).

    ``manifest`` (cellguard.write_plan of the generation): every view it lists for a cell must be there and
    readable, whether or not the cell has others; without a manifest a generated cell needs ``symbol`` and
    ``schematic``, or ``spectre`` for a primitive (a symbol alone is not a generated cell). ``configs`` (``read_configs``): each config view as
    saved, against what was written; a binding to a view that no native run of this export writes is a problem
    unless ``pending`` ({(cell, view): what produces it}) names it, then it is listed under ``pending``."""
    rows = _rows(path)
    cells = list(cells)
    have = {}
    for r in rows:
        if r[0] == 'HAS':
            have.setdefault(r[1], set()).add(r[2])
    present, views, terms, nets = {}, {}, {}, {}
    insts, mterms, iterms = {}, {}, {}
    for r in rows:
        kind = r[0]
        if kind == 'CELL':
            present[r[1]] = r[2] == 'present'
        elif kind == 'VIEW':
            views.setdefault(r[1], {})[r[2]] = r[3]
        elif kind == 'TERM':
            terms.setdefault((r[1], r[2]), {})[r[3]] = (r[4], int(r[5]))
        elif kind == 'NET':
            nets.setdefault((r[1], r[2]), {})[r[3]] = int(r[4])
        elif kind == 'INST':
            insts[(r[1], r[2], r[3])] = {'lib': r[4], 'cell': r[5], 'view': r[6], 'bound': r[7] == 't'}
        elif kind == 'MTERM':
            mterms.setdefault((r[1], r[2], r[3]), {})[r[4]] = int(r[5])
        elif kind == 'ITERM':
            iterms.setdefault((r[1], r[2], r[3]), {})[r[4]] = r[5]
    problems = []

    def fmt(t):
        return ', '.join('%s(%s%s)' % (n, d, '' if w == 1 else ' x%d' % w) for n, (d, w) in sorted(t.items()))
    planned = (manifest or {}).get('views') or {}
    for cell in cells:
        if not present.get(cell):
            problems.append('%s: cell missing from %s' % (cell, lib))
            continue
        cv = views.get(cell, {})
        exists = have.get(cell, set()) | set(cv)
        # a primitive (the Passive n-port cell) stops at its spectre view and never has a schematic
        required = planned.get(cell) or ['symbol', 'spectre' if 'spectre' in exists else 'schematic']
        missing = [v for v in required if v not in exists and v != 'symbol']
        if missing:
            problems.append('%s: required view(s) %s missing (written by this export)' % (cell, ', '.join(missing)))
        if 'symbol' not in cv:
            problems.append('%s: no symbol view' % cell)
            continue
        sym = terms.get((cell, 'symbol'), {})
        for view, kind in sorted(cv.items()):
            if kind == 'unreadable':
                problems.append('%s/%s: view cannot be opened' % (cell, view))
            elif view != 'symbol':
                sch = terms.get((cell, view), {})
                if sch != sym:
                    only_sym = {k: v for k, v in sym.items() if sch.get(k) != v}
                    only_sch = {k: v for k, v in sch.items() if sym.get(k) != v}
                    problems.append('%s: symbol terminals differ from %s pins: symbol has %s; %s has %s'
                                    % (cell, view, fmt(only_sym) or 'nothing else', view, fmt(only_sch) or 'nothing else'))
    for key, inst in sorted(insts.items()):
        cell, view, name = key
        where = '%s/%s instance %s (%s/%s)' % (cell, view, name, inst['lib'], inst['cell'])
        if not inst['bound']:
            problems.append(where + ': master %s cannot be opened' % inst['view'])
            continue
        master = mterms.get(key, {})
        got = iterms.get(key, {})
        if inst['lib'] == lib and (inst['cell'], 'symbol') in terms:
            disk = {n: w for n, (d, w) in terms[(inst['cell'], 'symbol')].items()}
            if inst['view'] == 'symbol' and disk != master:
                problems.append(where + ': master terminals %s differ from the symbol of %s (%s)'
                                % (sorted(master), inst['cell'], sorted(disk)))
        missing = sorted(set(master) - set(got))
        extra = sorted(set(got) - set(master))
        if missing:
            problems.append(where + ': terminal(s) %s not connected' % ', '.join(missing))
        if extra:
            problems.append(where + ': connection(s) %s name no terminal of the master' % ', '.join(extra))
        known = nets.get((cell, view), {})
        for term, net in sorted(got.items()):
            if term not in master:
                continue
            if not net or net not in known:
                problems.append(where + ': terminal %s is on net %r, which does not exist' % (term, net))
            elif known[net] != master[term]:
                problems.append(where + ': terminal %s is %d bit(s) wide, its net %s %d' % (term, master[term], net, known[net]))
    waiting = []
    for config, row in sorted((configs or {}).items()):
        want, got = row['expected'], row.get('saved')
        if got is None:
            problems.append('%s: config view missing or unreadable (%s)' % (config, row.get('path')))
            continue
        for key in ('top', 'view_list', 'stop_list'):
            if got.get(key) != want.get(key):
                problems.append('%s: %s is %s, written as %s' % (config, key.replace('_', ' '), got.get(key), want.get(key)))
        for cell, view in sorted(want['bindings'].items()):
            if got['bindings'].get(cell) != view:
                problems.append('%s: %s is bound to %s, written as %s' % (config, cell, got['bindings'].get(cell) or
                                                                         'nothing', view))
        for cell, view in sorted(got['bindings'].items()):
            if cell not in want['bindings']:
                problems.append('%s: unexpected binding %s -> %s' % (config, cell, view))
            elif (cell, view) in (pending or {}):
                waiting.append('%s: %s/%s awaits %s' % (config, cell, view, pending[(cell, view)]))
            elif present.get(cell) and view not in have.get(cell, set()) | set(views.get(cell, {})):
                problems.append('%s: binds %s/%s, which does not exist' % (config, cell, view))
    return {'ok': not problems, 'cells': len(cells), 'views': sum(len(v) for v in views.values()),
            'instances': len(insts), 'terminals': sum(len(v) for v in iterms.values()), 'problems': problems,
            'configs': sorted(configs or ()), 'pending': waiting}


def read_configs(libpath, top, expected):
    """The config views of ``top`` as saved on disk (``expand.cfg``: design, view list, stop list, cell bindings),
    beside what each was written with (native._config_expectations): {config: {'expected', 'saved', 'path'}}."""
    import re
    out = {}
    for config, want in (expected or {}).items():
        path = Path(libpath) / top / config / 'expand.cfg'
        try:
            text = path.read_text()
        except OSError:
            out[config] = {'expected': want, 'saved': None, 'path': str(path)}
            continue
        saved = {'top': None, 'view_list': None, 'stop_list': None, 'bindings': {}}
        for stmt in re.sub(r'//[^\n]*', '', text).split(';'):
            words = stmt.split(None, 1)
            if not words:
                continue
            key, rest = words[0], (words[1] if len(words) > 1 else '').strip()
            if key == 'design':
                m = re.match(r'([^.\s]+)\.([^:\s]+):(\S+)', rest)
                saved['top'] = list(m.groups()) if m else rest
            elif key in ('viewlist', 'stoplist'):
                saved['view_list' if key == 'viewlist' else 'stop_list'] = [v.strip() for v in rest.split(',') if v.strip()]
            elif key == 'cell':
                m = re.match(r'([^.\s]+)\.(\S+)\s+binding\s+(?:[^:\s]*):(\S+)', rest)
                if m:
                    saved['bindings'][m.group(2)] = m.group(3)
        out[config] = {'expected': want, 'saved': saved, 'path': str(path)}
    return out


def require(path, lib, cells, stage, manifest=None, configs=None, pending=None):
    """``check`` that raises a clear error when a generated cell's views, symbol / schematic or configs disagree
    with what this export wrote."""
    summary = dict(check(path, lib, cells, manifest, configs, pending), stage=stage, readback=str(path))
    if not summary['ok']:
        shown = summary['problems'][:8]
        more = len(summary['problems']) - len(shown)
        raise RuntimeError('Symbol / schematic consistency check failed after the %s (%d problem(s)):\n  %s%s'
                           % (stage, len(summary['problems']), '\n  '.join(shown),
                              '\n  ... %d more in %s' % (more, path) if more > 0 else ''))
    return summary


def pin_changes(old, new, mapping):
    """{cell: {'added', 'removed'}} of the cells two packaged graphs share and whose pins differ."""
    from .schematic_bus import interface_ports

    def ports(graph):
        return {g['name']: {p['name'] for p in interface_ports(g)} for g in [*graph.get('subcircuits', ()), graph]}
    before, after = ports(old), ports(new)
    return {mapping[name]: {'added': sorted(after[name] - before[name]), 'removed': sorted(before[name] - after[name])}
            for name in sorted(set(before) & set(after) & set(mapping)) if before[name] != after[name]}


def refresh_script(lib, views, path, libpath):
    """Write the SKILL that reloads, in an interactive Virtuoso session, the cellviews this export wrote (``views``:
    {cell: [views]}) that the session still holds from before the export (read-only and unmodified ones only), and
    redraws its windows. Nothing is reloaded when the session's library ``lib`` is another physical library than
    ``libpath`` (another workspace with a library of the same name). Returns the CIW command."""
    pairs = ' '.join('list(%s %s)' % (sq(c), sq(v)) for c in sorted(views) for v in sorted(set(views[c])))
    real = str(Path(libpath).resolve())
    text = (';; VCO Design Studio: reload the cellviews this export wrote into %(lib)s (%(path)s).\n'
            ';; A session that had them open keeps the previous symbols / schematics in memory.\n'
            'let((vcoViews vcoN vcoLib vcoHere vcoLeft)\n'
            ' vcoViews=list(%(pairs)s)\n'
            ' vcoN=0\n'
            ' vcoLib=ddGetObj(%(lib_q)s)\n'
            ' vcoHere=vcoLib && (vcoLib~>readPath==%(path_q)s || simplifyFilename(vcoLib~>readPath)==%(path_q)s)\n'
            ' if(vcoHere then\n'
            '  foreach(vcoCv dbGetOpenCellViews()\n'
            '   when(vcoCv~>libName==%(lib_q)s && member(list(vcoCv~>cellName vcoCv~>viewName) vcoViews)\n'
            '    if(vcoCv~>mode=="r" && !vcoCv~>modifiedButNotSaved then\n'
            '     when(car(errset(dbRefreshCellView(vcoCv))) vcoN=vcoN+1)\n'
            '    else vcoLeft=cons(strcat(vcoCv~>cellName "/" vcoCv~>viewName) vcoLeft))))\n'
            '  when(isCallable(\'hiGetWindowList) foreach(vcoW hiGetWindowList() errset(hiRedraw(vcoW))))\n'
            '  printf("VCO Design Studio: %%d open cellview(s) of %(lib)s reloaded\\n" vcoN)\n'
            '  when(vcoLeft printf("NOT reloaded, open for edit (close them without saving, then run this again): '
            '%%s\\n" buildString(vcoLeft " ")))\n'
            ' else\n'
            '  printf("VCO Design Studio: nothing reloaded: %(lib)s in this session is %%L, the export wrote %(path)s\\n"\n'
            '         vcoLib && vcoLib~>readPath))\n'
            ' vcoN)\n') % {'lib': lib, 'lib_q': sq(lib), 'pairs': pairs, 'path': real, 'path_q': sq(real)}
    Path(path).write_text(text)
    return 'load(%s)' % sq(str(path))
