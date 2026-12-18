"""Read-only pcell probe: place a PDK's RF pcells on a parameter grid in a private scratch
library (never saved), record bBox, terminal pin figures and per-layer extents, and write
data/layout_rules/<pdk>.pcell.json. pcells.py formulas are checked against this file.

The parameter grid of each PDK is ``GRIDS[pdk]`` (cells, parameter sets, extra cases); the technology library
comes from ``technology_library`` in data/layout_rules/<pdk>.json. A ``str`` parameter value is passed to the
pcell as a string (demo_a CDF-style '2u'), a ``float`` / ``int`` as a float / int pcell parameter (demo_a
pcells take SI floats: w=5e-07)."""
import json
import re
from pathlib import Path

def _param(name, value):
    """dbCreateParamInstByMasterName parameter triple; str -> "string" (the demo_a form, unchanged)."""
    if isinstance(value, bool):
        return 'list("%s" "boolean" %s)' % (name, 't' if value else 'nil')
    if isinstance(value, int):
        return 'list("%s" "int" %d)' % (name, value)
    if isinstance(value, float):
        v = '%.10g' % value
        return 'list("%s" "float" %s)' % (name, v if ('.' in v or 'e' in v) else v + '.0')   # SKILL: 2 is an integer
    return 'list("%s" "string" "%s")' % (name, value)


def _tag_value(value):
    return ('%.10g' % value) if isinstance(value, float) else value


def script(scratch_lib, scratch_path, tech, grid=None, extra=None):
    grid = grid or {}
    extra = extra or []
    cases = [(c, p) for c, lst in grid.items() for p in lst] + extra
    L = ['procedure(dumpI(i tag) let((tb)',
         'printf("CASE %s %s %L\\n" tag i~>cellName i~>bBox)',
         'foreach(tm i~>master~>terminals foreach(pn tm~>pins printf("TERM %s %s %s %s %L\\n" tag tm~>name car(pn~>fig~>lpp) cadr(pn~>fig~>lpp) pn~>fig~>bBox)))',
         'tb=makeTable("b" nil)',
         'foreach(s i~>master~>shapes let((k b) k=sprintf(nil "%s/%s" s~>layerName s~>purpose) b=tb[k] '
         'tb[k]=if(b list(min(caar(b) caar(s~>bBox)):min(cadar(b) cadar(s~>bBox)) max(caadr(b) caadr(s~>bBox)):max(cadadr(b) cadadr(s~>bBox))) s~>bBox)))',
         'foreach(k tb printf("LPP %s %s %L\\n" tag k tb[k]))))',
         'procedure(runP() let((lib cv i)',
         'lib=ddCreateLib("%s" "%s")' % (scratch_lib, scratch_path),
         'techBindTechFile(lib "%s")' % tech,
         'cv=dbOpenCellViewByType("%s" "probe" "layout" "maskLayout" "w")' % scratch_lib]
    for k, (c, p) in enumerate(cases):
        ps = ' '.join(_param(a, b) for a, b in p.items() if a != 'm')
        extra = ('dbReplaceProp(i "m" "string" "%s")' % p['m']) if 'm' in p else ''
        tag = 'c%03d|%s' % (k, ';'.join('%s=%s' % (a, _tag_value(b)) for a, b in p.items()))
        L.append('i=dbCreateParamInstByMasterName(cv "%s" "%s" "layout" "c%03d" 0:0 "R0" 1 list(%s)) %s dumpI(i "%s")'
                 % (tech, c, k, ps, extra, tag))
    L += ['tf=techGetTechFile(lib)',
          'foreach(vd tf~>viaDefs printf("VIADEF %s %L %L %L %L\\n" vd~>name vd~>layer1~>name vd~>layer2~>name vd~>objType vd~>params))',
          'printf("MFG %L\\n" techGetMfgGridResolution(tf))', '))',
          'if(errset(runP() t) then printf("GEN_OK\\n") else printf("GEN_FAIL %L\\n" errset.errset))', 'exit()']
    return '\n'.join(L) + '\n'


def parse(log_text):
    cases, vias, mfg = {}, [], None
    nums = lambda s: [float(x) for x in re.findall(r'-?\d+\.?\d*(?:e-?\d+)?', s)]
    for line in log_text.splitlines():
        if not line.startswith('\\o '):
            continue
        t = line[3:].split(' ', 2)
        kind = t[0]
        if kind == 'VIADEF':
            vias.append(line[3:].split(' ', 1)[1])
            continue
        if kind == 'MFG':
            mfg = float(t[1])
            continue
        if kind not in ('CASE', 'TERM', 'LPP'):
            continue
        cid, pstr = t[1].split('|')
        c = cases.setdefault(cid, {'params': dict(kv.split('=') for kv in pstr.split(';')), 'terms': {}, 'lpp': {}})
        rest = t[2]
        if kind == 'CASE':
            cell, bb = rest.split(' ', 1)
            c['cell'], c['bbox'] = cell, nums(bb)
        elif kind == 'TERM':
            n, lay, purp, bb = rest.split(' ', 3)
            c['terms'].setdefault(n, []).append([lay] + nums(bb))
        else:
            n, bb = rest.split(' ', 1)
            c['lpp'][n] = nums(bb)
    return {'schema': 'vco.layout_pcell_probe.v1', 'manufacturing_grid': mfg, 'cases': [cases[k] for k in sorted(cases)], 'via_defs': vias}


def run(out_json, workdir, pdk='demo_a', profile=None):
    from .tools import Tools
    from .ctx import load_rules
    import datetime
    rules = load_rules(pdk)
    tech = rules['technology_library']
    probe = rules.get('probe') or {}
    grid, extra = probe.get('grid'), probe.get('extra')
    if not grid and not extra:
        raise ValueError('Specify the device parameter sweep in layout rules under probe.grid or probe.extra')
    tools = Tools(workdir, pdk, profile)
    scratch = Path(workdir).resolve() / 'probe_oa' / 'VCOL_PROBE'
    if scratch.exists():
        import shutil
        shutil.rmtree(str(scratch))
    scratch.parent.mkdir(parents=True, exist_ok=True)
    ok, log, lines = tools.skill(script('VCOL_PROBE', str(scratch), tech, grid, extra), 'probe')
    if not ok:
        raise RuntimeError('probe failed: %s' % lines[:5])
    data = parse(Path(log).read_text(errors='replace'))
    data['provenance'] = {'pdk': pdk, 'tool': 'virtuoso -nograph -replay (IC618)', 'date': datetime.date.today().isoformat(),
                          'scratch_library_saved': False}
    if pdk != 'demo_a':
        data['provenance']['technology_library'] = tech
    Path(out_json).write_text(json.dumps(data, indent=0))
    import shutil
    shutil.rmtree(str(scratch), ignore_errors=True)
    return data


def _probe_rules(data):
    """Rules stand-in naming the probe file's PDK (pcells resolve device roles / layer roles through it)."""
    return {'pdk': (data.get('provenance') or {}).get('pdk') or 'demo_a'}


def modelled(probe_json):
    """Probed cells whose PDK device role names a geometry model (data: roles ``geometry_model``)."""
    from . import pcells
    data = json.loads(Path(probe_json).read_text())
    rules = _probe_rules(data)
    out = set()
    for c in {c['cell'] for c in data['cases']}:
        hit = pcells.role_of_cell(c, rules)
        if hit and hit[1].get('geometry_model') in pcells.MODELS:
            out.add(c)
    return out


def unmodelled(probe_json):
    """Probed cells without a geometry model (not checked by :func:`check`)."""
    data = json.loads(Path(probe_json).read_text())
    return sorted({c['cell'] for c in data['cases']} - modelled(probe_json))


def check(probe_json):
    """Compare the geometry models (pcells.model, the model the PDK's device role names) with a probe file; returns
    the list of mismatches (cells without a model are skipped, see :func:`unmodelled`). A terminal with several pin
    figures is compared with the figure nearest the model's; terminals the model lists as unchecked are skipped;
    ``linear`` shapes that name a probe lpp are compared with that lpp's extent."""
    from . import pcells
    data = json.loads(Path(probe_json).read_text())
    rules = _probe_rules(data)
    cells = modelled(probe_json)
    bad = []
    for c in data['cases']:
        if c['cell'] not in cells:
            continue
        role, ent = pcells.role_of_cell(c['cell'], rules)
        unchecked = pcells.model_of(ent)[2]
        m = pcells.model(c['cell'], c['params'], rules)
        pairs = [('bbox', m['bbox'], c['bbox'])]
        for t, lst in c['terms'].items():
            if t in unchecked:
                continue
            mb = m['terms'][t][1]
            near = min(lst, key=lambda x: sum(abs(a - b) for a, b in zip(x[1:], mb)))
            pairs.append((t, mb, near[1:]))
        for k, lst in ((ent.get('geometry') or {}).get('shapes') or {}).items():
            for e, (lay, b) in zip(lst, m['shapes'][k]):
                if len(e) > 2 and e[2]:
                    pairs.append(('shape %s %s' % (k, e[2]), b, c['lpp'].get(e[2], (None,) * 4)))
        for what, a, b in pairs:
            if any(y is None or abs(x - y) > 1e-3 for x, y in zip(a, b)):
                bad.append((c['cell'], c['params'], what, a, b))
    return bad
