"""`launch layout rcheck`: series-R self-check of a generated layout with rcannot (Calibre xRC, RC).

Flow: export + LVS (flow.export_and_lvs, same source as `layout lvs`) -> xRC -rcc on the PDK rcx deck
with the generator's black-box SVRF and hcells -> DSPF -> `rcannot summary` (R_access per terminal,
R_dc_max per net) -> criteria from rules ``r_limits`` (docs/LAYOUT.md "Series R"). Tool locations:
layout profile key ``rcannot`` {root, profile}. Every Calibre call runs under the profile lock.

Criteria (rcannot lessons, runs/rcannot-20261123; docs/LAYOUT.md):
  * tank nets (OUTP/OUTN): every terminal's access resistance R_access (terminal vs all others merged)
    compared with its branch reactance, Q = |X| / R_access >= q_min; inductor ports and pair drains/gates
    have no small-signal |X| of their own here, they use the absolute limit ``tank_r_access_max``;
  * DC nets (supplies, source nodes): path R between the current-path terminal groups (the post-layout annotation's
    r-path: port -> high-current terminals, current source -> gm side; m-split copies in one group) <= ``dc_r_max``
    (I x R budget: 20 mA x 1 ohm = 20 mV); the largest pair R is kept as ``R_dc_pairmax_ohm`` (audit I-7).
"""
import json
import math
import re
import subprocess
import sys
from pathlib import Path

from . import flow

ROOT = Path(__file__).resolve().parents[2]


def _rc_profile(tools):
    rc = tools.prof.get('rcannot') or {}
    if not rc.get('root') or not rc.get('profile'):
        raise ValueError('Configure rcannot.root and rcannot.profile in the layout tool profile')
    root = Path(rc['root'])
    prof = json.loads((root / rc['profile']).read_text())
    return root, prof


def extract(ctx, top_cell, lib, out, tools, log=None, rec=None):
    """Export + LVS, then xRC RC extraction to DSPF. Returns the record (paths, LVS verdicts).
    ``rec``: the record of an export + LVS already run on this layout (layout api verify): only xRC runs."""
    out = Path(out)
    rec = rec if rec is not None else flow.export_and_lvs(ctx, top_cell, lib, out, tools=tools, lvs=True, log=log)
    if not rec.get('gds') or (rec.get('lvs') or {}).get('verdict') != 'PASS':
        rec['rcheck'] = {'status': 'not run: export/LVS failed'}
        return rec
    root, prof = _rc_profile(tools)
    sys.path.insert(0, str(root))
    from rcannot import extract as rce   # pure Python (runset templating), no numpy needed here
    run = out / 'rcx'
    run.mkdir(parents=True, exist_ok=True)
    src = rec['source']
    extra = Path(src['svrf']).read_text() if src.get('svrf') else ''
    esc = lambda s: s.replace('{', '{{').replace('}', '}}')
    prof = dict(prof)
    prof['deck_edits'] = list(prof.get('deck_edits', [])) + [
        [r'\Z', esc('\n# vco_studio.layout: black boxes\ntvf::VERBATIM {\n%s\n}\n' % extra)]]
    cdl = run / 'source.cdl'
    cdl.write_text('.INCLUDE "%s"\n.INCLUDE "%s"\n' % (prof['cdl_include'], Path(rec['cdl']).resolve()))
    hc = run / 'hcells'
    hc.write_text(Path(src['hcells']).read_text() if src.get('hcells') and Path(src['hcells']).exists() else '')
    ddir = Path(prof['deck']).parent
    # magnetic black boxes (IND_*) as xcells too (rc-annot "black boxes"): their pins become DSPF terminals wired into the
    # net RC (legs, tap straps) instead of a bare node; LVS stays CORRECT (rc-annot 319c3c9, Hegazi)
    _, cells = flow.cdl_subset(ctx.phys, ctx.rules, top_cell.name)
    boxes = [n for n in cells if ctx.phys['cells'][n].get('black_box')]
    for name in prof.get('deck_links', []):
        d = run / name
        if name == 'xcell' and boxes:
            continue
        if not d.exists():
            d.symlink_to(ddir / name)
    if boxes:
        rce.write_xcell(prof, str(run), boxes)
    c = {'top': top_cell.name, 'gds': str(Path(rec['gds']).resolve()), 'cdl': str(cdl), 'ground': prof.get('ground', 'VSS'),
         'run': str(run)}
    runset = rce.make_runset(prof, str(run), dict(c), 'dspf')
    steps = []
    for i, st in enumerate(prof['steps']):
        argv = [a.format(runset=runset, **c) for a in st]
        if '-lvs' in argv:
            argv = argv[:-1] + ['-hcell', str(hc), argv[-1]]
        rc, dt = tools.run(argv, run, 7200, stdout=str(run / ('step%d.log' % i)))
        steps.append({'argv': argv, 'rc': rc, 'sec': round(dt, 1)})
        if rc != 0:
            rec['rcheck'] = {'status': 'xRC step %d failed (rc %s, %s)' % (i, rc, run / ('step%d.log' % i)), 'steps': steps}
            return rec
    argv = [a.format(runset=runset, **c) for a in prof['fmt_step']]
    rc, dt = tools.run(argv, run, 7200, stdout=str(run / 'fmt.log'))
    steps.append({'argv': argv, 'rc': rc, 'sec': round(dt, 1)})
    dspf = run / ('%s.dspf' % top_cell.name)
    rec['rcheck'] = {'status': 'extracted' if dspf.exists() else 'fmt failed', 'dspf': str(dspf), 'steps': steps,
                     'lvs_rcx': rce.lvs_status(str(run / prof.get('lvs_report', 'lvs.rep'))), 'xcell_add': boxes}
    if dspf.exists() and 'calview' in (prof.get('netlists') or {}):
        rec['rcheck']['calview'] = _calview(prof, rce, run, c, tools, steps, top_cell.name)
    return rec


def _calview(prof, rce, run, c, tools, steps, top):
    """Second fmt pass on the same PDB: CalibreView of the run (source names of the -xcell devices, which the DSPF
    only knows by layout name). It is moved to rcx/xref/, away from the DSPF: rcannot picks a sibling .calview up
    automatically, and the rcheck summary keeps the layout names its name map was built for (api annotate v2 links
    both files into its own directory). Returns the path or None (annotate v2 then reports noxref names)."""
    try:
        runset = rce.make_runset(prof, str(run), dict(c), 'calview')
    except Exception:   # noqa: BLE001 - a profile without a usable calview line: no xref, not an rcheck failure
        return None
    argv = [a.format(runset=runset, **c) for a in prof['fmt_step']]
    rc, dt = tools.run(argv, run, 7200, stdout=str(run / 'fmt_calview.log'))
    steps.append({'argv': argv, 'rc': rc, 'sec': round(dt, 1)})
    src = run / ('%s.calview' % top)
    if rc != 0 or not src.exists():
        return None
    dst = run / 'xref' / src.name
    dst.parent.mkdir(exist_ok=True)
    src.replace(dst)
    return str(dst)


def summarize(dspf, out, tools):
    root, _ = _rc_profile(tools)
    Path(out).mkdir(parents=True, exist_ok=True)
    wj = Path(out) / 'warnings.json'
    p = subprocess.run([str(root / 'bin' / 'rcannot'), 'summary', str(dspf), '--out', str(out), '--show', '0',
                        '--warnings-json', str(wj)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    s = Path(out) / 'rc_summary.json'
    if p.returncode != 0 or not s.exists():
        raise RuntimeError('rcannot summary failed: %s' % p.stdout.decode()[-600:])
    res = json.loads(s.read_text())
    try:
        res['rcannot_warnings'] = json.loads(wj.read_text())
    except (OSError, ValueError):
        res['rcannot_warnings'] = []
    return res


def _dev_of(phys, term):
    """Physical device behind a terminal key like 'CT_MAIN/U0_0/CP.PLUS' or 'GM/MN1.D' (None for ports)."""
    if '.' not in term or term.startswith('PORT:'):
        return None
    path = term.rsplit('.', 1)[0]
    parts = path.split('/')
    cell = phys['top']
    for p in parts[:-1]:
        sub = next((s for s in phys['cells'][cell]['subs'] if s['name'].upper() == p.upper()), None)
        if sub is None:
            return None
        cell = sub['cell']
    name = parts[-1].upper()
    return next((x for x in phys['cells'][cell]['devices'] if x['name'].upper() == name or
                 (x['m'] > 1 and name.startswith(x['name'].upper() + '_'))), None)


def _magnetic_pin(phys, term):
    """'L_TANK.P' (any case): a pin of a top-level magnetic black box (xcell terminal)."""
    if '.' not in term or term.startswith('PORT:') or '/' in term:
        return False
    inst, pin = term.rsplit('.', 1)
    sub = next((s for s in phys['cells'][phys['top']]['subs'] if s['name'].upper() == inst.upper()), None)
    return sub is not None and bool(phys['cells'][sub['cell']].get('black_box'))


def _cap_of(phys, rules, term):
    """Capacitance (F) of the MIM / MOM behind a terminal, else None. The terminal must carry the schematic device
    name: xRC numbers the -xcell devices, suggest.name_map maps them back (capacitor-unit cells are flattened, so a
    MOM fixed cap / BIAS CB / bank copy gets its device name, e.g. 'C0.PLUS', 'ISRC/CB.PLUS', 'CT_AUX/IB1/CP_0.PLUS')."""
    d = _dev_of(phys, term)
    if d is None or d['kind'] != 'cap':
        return None
    if d.get('cap') == 'mom':          # binding_device (capacitor = mom): the PDK model formula (fabrication.mom_c)
        from ..fabrication import mom_c
        return d.get('m', 1) * mom_c(d['nv'], d['nh'], d['w'] * 1e-6, d['s'] * 1e-6, d['stm'], d['spm'])
    m = rules['mim']
    from .design import mim_scale
    s = mim_scale(m, d.get('mimflag'))
    return (m['c_area_fF_um2'] * s * d['lt'] * d['wt'] + m['c_perim_fF_um'] * s * 2 * (d['lt'] + d['wt'])) * 1e-15


_GM_TERM = re.compile(r'^GM[^/]*/')


def dc_groups(terms, regex, phys=None):
    """(A, B, why) of a DC net's current path, generator names; the grouping of the post-layout annotation
    (annotate.dc_path): port -> high-current terminals; without a port the current-source side (bias drains, magnetic
    pins) -> the gm side (gm module terminals); else magnetic pins -> the rest. (None, None, why) without two groups.
    Parallel copies of an m-split device (MBP_0..3) are in one group, so their mutual R never counts (audit I-7)."""
    terms = list(terms or [])
    mag = lambda t: phys is not None and _magnetic_pin(phys, t)
    ports = [t for t in terms if t.startswith('PORT:')]
    hi = [t for t in terms if not t.startswith('PORT:') and ((regex and re.match(regex, t)) or mag(t))]
    if ports and hi:
        return ports, hi, 'port'
    if ports:
        return None, None, 'port but no high-current terminal'
    gm = [t for t in hi if _GM_TERM.match(t)]
    src = [t for t in hi if t not in gm]
    if gm and src:
        return src, gm, 'current source -> gm'
    m = [t for t in hi if mag(t)]
    rest = [t for t in hi if t not in m]
    if m and rest:
        return m, rest, 'magnetic -> rest'
    return None, None, 'one high-current group only'


def dc_path_r(rc_root, summary_file, dspf, paths, nmap, out):
    """Path R (rcannot ``values --r-path NET=A>B``, other terminals floating; the R the post-layout annotation
    puts on the net) for {net (rcannot name): (A, B)} with generator terminal names (mapped back to the DSPF names
    with ``nmap``). Returns {net: ohm}; nets that fail are left out."""
    if not paths:
        return {}
    inv = {v: k for k, v in (nmap or {}).items()}

    def back(t):
        if t.startswith('PORT:') or '.' not in t:
            return t
        a, b = t.rsplit('.', 1)
        return '%s.%s' % (inv.get(a, a), b)
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    tsv = out / 'dc_path.tsv'
    argv = [str(Path(rc_root) / 'bin' / 'rcannot'), 'values', str(summary_file), '--nets', ','.join(sorted(paths)),
            '--pair', 'none', '--mode', 'diff', '--pex', str(dspf), '--out', str(tsv)]
    for net, (a, b) in sorted(paths.items()):
        argv += ['--r-path', '%s=%s>%s' % (net, ','.join(back(t) for t in a), ','.join(back(t) for t in b))]
    p = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    (out / 'dc_path.log').write_text(' '.join(argv) + '\n' + p.stdout.decode(errors='replace'))
    if p.returncode != 0 or not tsv.exists():
        return {}
    res = {}
    for line in tsv.read_text().splitlines():
        f = line.split('\t')
        if len(f) >= 4 and f[0] == 'R' and f[1] in paths:
            res[f[1]] = res.get(f[1], 0.0) + float(f[3])
    return res


def attach_dc_paths(summary, raw_summary_file, dspf, rules, phys, rc_root, out):
    """Add ``R_dc_path`` / ``R_dc_groups`` to the DC nets (rules dc_nets) of a renamed summary (in place)."""
    lim = rules['r_limits']
    dc_nets = set(lim['dc_nets'])
    paths, why = {}, {}
    for n in summary['nets']:
        if n['sch_net'] not in dc_nets:
            continue
        a, b, w = dc_groups(n.get('terminals'), lim.get('dc_terminal_regex'), phys)
        if a is not None:
            paths[n['net']] = (a, b)
            why[n['net']] = w
    try:
        r = dc_path_r(rc_root, raw_summary_file, dspf, paths, (summary.get('meta') or {}).get('name_map'), out)
    except OSError:
        r = {}
    for n in summary['nets']:
        if n['net'] in r:
            a, b = paths[n['net']]
            n['R_dc_path'] = r[n['net']]
            n['R_dc_groups'] = {'a': a, 'b': b, 'why': why[n['net']]}
    return summary


def _dc_max(n, regex, phys=None):
    """DC R of a net. Path R between the current-path groups (``R_dc_path``, :func:`attach_dc_paths`; the same
    grouping and R as the post-layout annotation) when the summary carries it; else the largest R between the
    high-current terminals of a net (port, pair and source-row S/D: regex; magnetic black-box pins, DSPF terminals
    since they are xcells); bank inverters and decaps carry no DC and are left out. Falls back to rcannot's R_dc_max."""
    if n.get('R_dc_path') is not None and n.get('R_dc_groups'):
        g = n['R_dc_groups']
        return n['R_dc_path'], [','.join(g['a']), ','.join(g['b'])]
    return _dc_pair_max(n, regex, phys)


def _dc_pair_max(n, regex, phys=None):
    """Largest R between any two high-current terminals (rcheck <= 1.3; parallel m copies included)."""
    keys, M = n.get('terminals'), n.get('R_matrix')
    if regex and keys and M:
        idx = [i for i, k in enumerate(keys) if re.match(regex, k) or (phys is not None and _magnetic_pin(phys, k))]
        best, pair = None, None
        for a in idx:
            for b in idx:
                if b > a and M[a][b] is not None and (best is None or M[a][b] > best):
                    best, pair = M[a][b], [keys[a], keys[b]]
        return best, pair or []
    return n.get('R_dc_max'), n.get('R_dc_pair') or []


_BANK_DEV = re.compile(r'^(?P<bit>(?:[^/]+/)*CT_[^/]+/IB\d+)/C[PN](?:_\d+)?\.(?P<t>PLUS|MINUS)$')


def _bank_bits(summary, phys, rules, lim):
    """RULES "Layout acceptance": bank top (P/N -> cap top plate) <= bank_top_r_max, bank bottom (cap bottom plate ->
    switch) <= bank_bottom_r_max, per bit. Per bit = the m copies' R_access in parallel (each copy's own path).
    Listed, not refused (hard False): the refusal of a bank capacitor is its |X| / q_min budget per copy, which is the
    same Q per bit. Top = cap terminals on the tank nets, bottom = cap terminals on the bit's bottom nets."""
    top_lim, bot_lim = lim.get('bank_top_r_max'), lim.get('bank_bottom_r_max')
    if top_lim is None and bot_lim is None:
        return []
    tank = set(lim['tank_nets'])
    bits = {}
    for n in summary['nets']:
        net = n['sch_net']
        bottom = bool(re.search(lim.get('bank_bottom_net_regex', r'/BOT_[PN]$'), net))
        if net not in tank and not bottom:
            continue
        for t, r in (n.get('R_access') or {}).items():
            m = _BANK_DEV.match(t)
            if r is None or not m or _cap_of(phys, rules, t) is None:
                continue
            end = 'bottom' if bottom else 'top'
            side = t.split('/')[-1][:2]
            bits.setdefault((m.group('bit'), side, end, net), []).append(r)
    rows = []
    for (bit, side, end, net), rs in sorted(bits.items()):
        if not all(r > 0 for r in rs):
            continue
        rp = 1.0 / sum(1.0 / r for r in rs)
        allowed = top_lim if end == 'top' else bot_lim
        if allowed is None:
            continue
        rows.append({'net': net, 'terminal': '%s/%s* (%d in parallel)' % (bit, side, len(rs)), 'R_access_ohm': round(rp, 4),
                     'allowed_ohm': allowed, 'basis': 'bank %s per bit (RULES, listed)' % end, 'ok': rp <= allowed,
                     'hard': False})
    return rows


def evaluate(summary, phys, rules):
    lim = rules['r_limits']
    f = lim['f0_hz']
    tank = set(lim['tank_nets'])
    dc_nets = set(lim['dc_nets'])
    rows, viol = [], []
    for n in summary['nets']:
        net = n['sch_net']
        if net in tank:
            for t, r in sorted((n.get('R_access') or {}).items()):
                if r is None:
                    continue
                c = _cap_of(phys, rules, t)
                d = _dev_of(phys, t)
                hard = True
                if c:
                    x = 1.0 / (2 * math.pi * f * c)
                    allowed = x / lim['q_min']
                    kind = 'cap |X| %.0f ohm' % x
                elif _magnetic_pin(phys, t):
                    # black-box pin (xcell): the leg / strap from the coil lead to the first device, which the coil
                    # model (EMX: legs included in L) accounts for; reported against the limit, not a refusal
                    allowed, kind, hard = lim['tank_r_access_max'], 'magnetic pin (leg)', False
                elif d is not None and d['kind'] in ('nmos', 'pmos'):
                    # includes the pcell's own poly gate / diffusion R that xRC -rcc extracts (it scales 1/nf and is
                    # not a routing defect): reported against the limit, not a refusal
                    allowed, kind, hard = lim['mos_r_access_max'], 'mos (incl. pcell-internal)', False
                else:
                    allowed = lim['tank_r_access_max']
                    kind = 'abs'
                row = {'net': net, 'terminal': t, 'R_access_ohm': round(r, 4), 'allowed_ohm': round(allowed, 3), 'basis': kind,
                       'ok': r <= allowed, 'hard': hard}
                rows.append(row)
                if not row['ok'] and hard:
                    viol.append(row)
        if net in dc_nets:
            r_dc, pair = _dc_max(n, lim.get('dc_terminal_regex'), phys)
            if r_dc is None:
                continue
            # RULES: DC paths <= dc_r_max; up to dc_r_list_max (2 ohm) listed, not failed
            soft = lim.get('dc_r_list_max')
            row = {'net': net, 'terminal': (' > ' if n.get('R_dc_path') is not None else ' <-> ').join(pair),
                   'R_dc_max_ohm': round(r_dc, 4), 'allowed_ohm': lim['dc_r_max'],
                   'basis': 'I x R (path R)' if n.get('R_dc_path') is not None else 'I x R', 'ok': r_dc <= lim['dc_r_max'],
                   'hard': soft is None or r_dc > soft}
            if n.get('R_dc_path') is not None:
                pm, pp = _dc_pair_max(n, lim.get('dc_terminal_regex'), phys)
                row['R_dc_pairmax_ohm'] = round(pm, 4) if pm is not None else None
                row['R_dc_pairmax_terminals'] = pp
            rows.append(row)
            if not row['ok'] and row['hard']:
                viol.append(row)
    rows.extend(_bank_bits(summary, phys, rules, lim))
    return rows, viol


def bank_branch_rows(dspf, out=None):
    """api 1.20 bank report per switch copy (layout.branches, layout validation; 1.22 R_route / R_device / R_total): every bit, copy and side, cap MINUS -> that
    copy's S / D with the other copies floating, the copy-to-copy segments and the bottom net C. Listed, not judged;
    written to <out>/bank_branches.json / .md when ``out`` is given. Never raises (an unreadable DSPF gives [])."""
    from . import branches
    try:
        rows = branches.bank_branches(dspf)
    except Exception as e:      # noqa: BLE001 - a report, the check itself does not depend on it
        return [{'error': '%s: %s' % (type(e).__name__, e)}]
    if out is not None:
        import json
        from pathlib import Path
        Path(out).mkdir(parents=True, exist_ok=True)
        (Path(out) / 'bank_branches.json').write_text(json.dumps(rows, indent=1))
        (Path(out) / 'bank_branches.md').write_text(branches.table(rows) + '\n')
    return rows
