"""SKILL writer for geom.Cell hierarchies (virtuoso -nograph -replay)."""


def sq(s):
    return '"%s"' % str(s).replace('\\', '\\\\').replace('"', '\\"')


def _param(k, v):
    """dbCreateParamInstByMasterName parameter triple: a string stays "string" (demo_a CDF strings, unchanged); a float
    is "float" (demo_a pcells take SI floats, pcells.fmt_param), an int "int"."""
    if isinstance(v, float):
        t = '%.10g' % v
        return 'list(%s "float" %s)' % (sq(k), t if ('.' in t or 'e' in t) else t + '.0')
    if isinstance(v, int) and not isinstance(v, bool):
        return 'list(%s "int" %d)' % (sq(k), v)
    return 'list(%s "string" %s)' % (sq(k), sq(v))


def f(v):
    return ('%.4f' % v).rstrip('0').rstrip('.') if v != int(v) else '%d' % v


def box(b):
    return 'list(%s:%s %s:%s)' % (f(b[0]), f(b[1]), f(b[2]), f(b[3]))


def cell_body(lib, cell):
    L = ['cv=dbOpenCellViewByType(%s %s "layout" "maskLayout" "w")' % (sq(lib), sq(cell.name)),
         'unless(cv error("cannot open %s"))' % cell.name]
    for layer, purpose, b in cell.rects:
        L.append('dbCreateRect(cv list(%s %s) %s)' % (sq(layer), sq(purpose), box(b)))
    for layer, purpose, pts in cell.polys:
        L.append('dbCreatePolygon(cv list(%s %s) list(%s))' % (sq(layer), sq(purpose), ' '.join('%s:%s' % (f(x), f(y)) for x, y in pts)))
    for vdef, x, y, rows, cols, sp in cell.vias:
        L.append('vv=dbCreateVia(cv vd(%s) %s:%s "R0" list(list("cutRows" %d) list("cutColumns" %d) list("cutSpacing" list(%s %s))))'
                 % (sq(vdef), f(x), f(y), rows, cols, f(sp), f(sp)))
        L.append('unless(vv error("via %s failed"))' % vdef)
    for i in cell.insts:
        m = i.master
        if hasattr(m, 'params'):
            ps = ' '.join(_param(k, v) for k, v in m.params.items())
            L.append('ii=dbCreateParamInstByMasterName(cv %s %s "layout" %s %s:%s %s 1 list(%s))'
                     % (sq(m.lib), sq(m.cell), sq(i.name), f(i.x), f(i.y), sq(i.orient), ps))
        else:
            L.append('ii=dbCreateInst(cv dbOpenCellViewByType(%s %s "layout" "" "r") %s %s:%s %s)'
                     % (sq(lib), sq(m.name), sq(i.name), f(i.x), f(i.y), sq(i.orient)))
        L.append('unless(ii error("instance %s failed"))' % i.name)
    labels = (cell.rules.get('gds') or {}).get('label_layer') or {}
    for name, layer, b, label in cell.pins:
        L.append('nn=dbMakeNet(cv %s) tm=or(nn~>term dbCreateTerm(nn %s "inputOutput")) pf=dbCreateRect(cv list(%s "pin") %s) dbCreatePin(nn pf)'
                 % (sq(name), sq(name), sq(layer), box(b)))
        if label:
            lab = labels.get(layer)     # PDK data: a text layer (demo_a MxTXT drawing); default (<layer> pin)
            lpp = '%s %s' % (sq(lab[0]), sq(lab[1])) if lab else '%s "pin"' % sq(layer)
            L.append('dbCreateLabel(cv list(%s) %s:%s %s "centerCenter" "R0" "stick" 0.2)'
                     % (lpp, f((b[0] + b[2]) / 2.0), f((b[1] + b[3]) / 2.0), sq(name)))
    L += ['unless(dbSave(cv) error("save failed %s"))' % cell.name,
          'printf("GEN_CELL %s %%L\\n" cv~>bBox)' % cell.name, 'dbClose(cv)']
    return L


def script(lib, libpath, top, replace=False):
    """Whole script: (re)create the private library, write children first, then top."""
    cells = top.children() + [top]
    L = ['procedure(vd(n) or(techFindViaDefByName(tf n) error("no viaDef %s" n)))',
         'procedure(genLayout() let((lib tf cv ii vv nn tm pf)',
         'lib=ddGetObj(%s)' % sq(lib)]
    if replace:
        L.append('when(lib foreach(c lib~>cells when(member(c~>name list(%s)) ddDeleteObj(c))))'
                 % ' '.join(sq(c.name) for c in cells))
    else:
        L.append('when(lib foreach(c lib~>cells when(member(c~>name list(%s)) error("cell %%s exists (use --replace)" c~>name))))'
                 % ' '.join(sq(c.name) for c in cells))
    L += ['unless(lib lib=ddCreateLib(%s %s) techBindTechFile(lib %s))' % (sq(lib), sq(libpath), sq(top.rules['technology_library'])),
          'unless(lib error("cannot create library"))',
          'tf=techGetTechFile(lib)']
    for c in cells:
        L += cell_body(lib, c)
    L += ['t))',
          'if(errset(genLayout() t) then printf("GEN_OK\\n") else printf("GEN_FAIL %L\\n" errset.errset))',
          'exit()']
    return '\n'.join(L) + '\n'
