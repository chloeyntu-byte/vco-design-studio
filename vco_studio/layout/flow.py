"""Export (SKILL -> OA -> GDS) and verification (Calibre LVS/DRC) of generated layouts."""
import json
import time
from pathlib import Path

from . import design, skill
from .tools import Tools


def _stderr(msg):
    import sys
    print(msg, file=sys.stderr)



def add_pins(cell, names=None):
    """Label every routing port of a cell as a real pin (module-level LVS tops)."""
    for name, (layer, box) in sorted(cell.ports.items()):
        if names is None or name in names:
            if not any(p[0] == name for p in cell.pins):
                cell.pin(name, layer, box)


def cdl_subset(phys, rules, root):
    sub = dict(phys)
    keep, seen = [], set()

    def visit(n):
        if n in seen:
            return
        seen.add(n)
        for s in phys['cells'][n]['subs']:
            visit(s['cell'])
        keep.append(n)
    visit(root)
    sub['order'] = keep
    return design.cdl(sub, rules), keep


def black_box_svrf(phys, rules, cells):
    boxes = [n for n in cells if phys['cells'][n].get('black_box')]
    if not boxes:
        return ''
    L = []
    for lay, num in rules['lvs']['black_box_port_layers'].items():
        L.append('LAYER BBPIN_%s %d' % (lay, num))
    for b in boxes:
        L.append('LVS BOX BLACK %s' % b)
    met = rules['lvs']['black_box_port_metal']      # layout layer -> the deck's connectivity layer name (PDK data)
    for lay in rules['lvs']['black_box_port_layers']:
        L.append('LVS BLACK BOX PORT BBPIN_%s %d %s' % (lay, rules['lvs']['black_box_port_layers'][lay], met[lay]))
    return '\n'.join(L) + '\n'


def export_and_lvs(ctx, top_cell, lib, outdir, tools=None, lvs=True, drc=False, replace=True, log=None, source='official',
                   gds=None):
    """Write SKILL for top_cell (and children), run it, stream out, write the CDL subset and run LVS.
    ``gds``: an existing stream-out of this layout (layout api verify): skip SKILL and strmout, verify that file."""
    log = log or _stderr
    out = Path(outdir)
    out.mkdir(parents=True, exist_ok=True)
    tools = tools or Tools(out)
    libpath = out / 'oa' / lib
    libpath.parent.mkdir(parents=True, exist_ok=True)
    if gds is not None:
        rec = {'cell': top_cell.name, 'library': lib, 'library_path': str(libpath), 'skill_ok': True, 'reused_gds': True}
    else:
        il = skill.script(lib, str(libpath), top_cell, replace=replace)
        ok, logf, lines = tools.skill(il, 'gen_' + top_cell.name, libs={lib: str(libpath)})
        rec = {'cell': top_cell.name, 'library': lib, 'library_path': str(libpath), 'skill_ok': ok, 'skill_log': str(logf),
               'skill_errors': [l for l in lines if 'Error' in l or 'FAIL' in l][:10]}
        if not ok:
            rec['verdict'] = 'SKILL_FAIL'
            log('SKILL failed: %s' % rec['skill_errors'])
            return rec
        gds = tools.strmout(lib, top_cell.name, out / (top_cell.name + '.gds'), {lib: str(libpath)})
    rec['gds'] = str(gds)
    if lvs:
        text, cells = cdl_subset(ctx.phys, ctx.rules, top_cell.name)
        if source == 'official':
            # authoritative LVS source: the schematic-side CDL writer (vco_studio.lvs_cdl), whole design;
            # Calibre compares the subtree below SOURCE PRIMARY = this cell
            from .. import lvs_cdl
            src = lvs_cdl.write(ctx.phys['meta']['generated'], out / 'source' / (ctx.top + '.cdl'), cell=ctx.top,
                                decap=ctx.report.get('decap'))     # DECAP as drawn (engine/frame.decap)
            cdl = Path(src['cdl'])
            extra = Path(src['svrf']).read_text() if any(ctx.phys['cells'][n].get('black_box') for n in cells) else ''
            rec['source'] = {'writer': 'vco_studio.lvs_cdl', 'cdl': src['cdl'], 'svrf': src['svrf'], 'hcells': src['hcells'],
                             'graph_hash': src.get('graph_hash'), 'unused_ports': src.get('unused_ports'), 'decap': src.get('decap')}
        else:
            cdl = out / (top_cell.name + '.cdl')
            cdl.write_text(text)
            extra = black_box_svrf(ctx.phys, ctx.rules, cells)
            rec['source'] = {'writer': 'vco_studio.layout.design (transitional)', 'cdl': str(cdl)}
        rec['cdl'] = str(cdl)
        hc = [(n, n) for n in cells if n != top_cell.name]
        res = tools.lvs(gds, top_cell.name, cdl, out / 'lvs', extra_svrf=extra, hcells=hc)
        rec['lvs'] = res
        log('LVS %s %s (%s)' % (top_cell.name, res['verdict'], res['report']))
    if drc:
        sw = ctx.rules['drc']['module_switches_off']
        res = tools.drc(gds, top_cell.name, out / 'drc', switches_off=sw)
        rec['drc'] = res
    (out / 'receipt.json').write_text(json.dumps(rec, indent=1, default=str))
    return rec


# Active_TOP alone: its VDD / VSS pieces meet only on the TOP rings (contract 6: the rings belong to <TOP>)
ACTIVE_SVRF = ('// Active_TOP compared alone (hierarchy split): supply pieces join on the TOP rings\n'
               'VIRTUAL CONNECT NAME VDD VSS\n')


def publish_mos_models(src, out):
    """api 1.13: <out>/mos_models.json (vco.layout.mos_models.v1, written with the LVS source by lvs_cdl.write): every MOS
    with its full instance path, the PDK device of the layout / CDL (pdk_cell) and the design's simulation model
    (sim_model; is_constructed = a program-built model without a PDK device, e.g. demo_a binding_device)."""
    if not src.get('mos_models'):
        return None
    dst = Path(out) / 'mos_models.json'
    dst.write_text(Path(src['mos_models']).read_text())
    return str(dst)


def lvs_subcells(tools, gds, active, names, cdl, out):
    """Every schematic sub-cell of Active_TOP compared alone (contract 14): its pin texts are the ports of its CDL subckt,
    supply pieces meet only in the parent (virtual connect). {cell: {verdict, report, errors}}."""
    res = {}
    for c in active.children():
        if c.name not in names:
            continue
        below = [k.name for k in c.children() if k.name in names]
        r = tools.lvs(gds, c.name, cdl, Path(out) / 'lvs_cells' / c.name, extra_svrf=ACTIVE_SVRF,
                      hcells=[(n, n) for n in below], src_top=c.name)
        res[c.name] = {k: r.get(k) for k in ('verdict', 'report', 'errors')}
    return res


def assert_decap_cdl(cdl, decap):
    """api 1.12: the DECAP of a written source CDL must be the layout's (``decap``, vco.layout.decap.v1); returns
    {ok, problems} and raises ValueError when they differ (a delivery whose CDL disagrees with its own receipt is
    never verified, audit I-1). No configuration (design without DECAP): {ok: None}."""
    from .. import lvs_cdl
    if not isinstance(decap, dict):
        return {'ok': None, 'problems': []}
    probs = lvs_cdl.check_decap(Path(cdl), decap)
    if probs:
        raise ValueError('source CDL %s DECAP differs from the layout decap: %s' % (cdl, '; '.join(probs)))
    return {'ok': True, 'problems': []}


def export_split(ctx, sp, lib, outdir, tools=None, lvs=True, drc=False, replace=True, log=None, gds=None, lvs_scope='all',
                 previous=None):
    """hierarchy split (layout.hier): SKILL -> OA -> GDS of <TOP>; LVS of <TOP>_ACTIVE alone (source subckt
    <TOP>_ACTIVE) and of <TOP> with <TOP>_PASSIVE as a black box; DRC of <TOP>; vco.interface.v1 and the automatic pin
    check on the streamed GDS. ``gds``: reuse an existing stream-out. ``previous``: the interface the build continues
    (--interface), used for the revisions and the §27 memory when ``outdir`` has no interface.json yet."""
    from . import hier
    from .. import lvs_cdl
    log = log or _stderr
    out = Path(outdir)
    out.mkdir(parents=True, exist_ok=True)
    tools = tools or Tools(out)
    top = sp.top
    libpath = out / 'oa' / lib
    libpath.parent.mkdir(parents=True, exist_ok=True)
    rec = {'cell': top.name, 'library': lib, 'library_path': str(libpath), 'hierarchy': hier.SPLIT,
           'cells': {'top': top.name, 'active': sp.active.name, 'passive': sp.passive.name}}
    if gds is None:
        il = skill.script(lib, str(libpath), top, replace=replace)
        ok, logf, lines = tools.skill(il, 'gen_' + top.name, libs={lib: str(libpath)})
        rec.update(skill_ok=ok, skill_log=str(logf), skill_errors=[l for l in lines if 'Error' in l or 'FAIL' in l][:10])
        if not ok:
            rec['verdict'] = 'SKILL_FAIL'
            log('SKILL failed: %s' % rec['skill_errors'])
            return rec
        gds = tools.strmout(lib, top.name, out / (top.name + '.gds'), {lib: str(libpath)})
    else:
        rec.update(skill_ok=True, reused_gds=True)
    rec['gds'] = str(gds)
    iface = hier.continue_revision(hier.interface(sp, ctx, extra={'gds': str(gds), 'library': lib}), out / 'interface.json',
                                   previous)
    (out / 'interface.json').write_text(json.dumps(iface, indent=1, default=str))
    rec['interface'] = str(out / 'interface.json')
    gen_names = Path(ctx.phys['meta']['generated']) / 'names.json'
    names = json.loads(gen_names.read_text()) if gen_names.is_file() else {}
    (out / 'names.json').write_text(json.dumps(hier.names_record(names, sp, iface), indent=1, default=str))
    rec['names'] = str(out / 'names.json')
    rec['pin_check'] = hier.check_pins(gds, iface, sp=sp)
    rec['contact_strips'] = sp.report.get('contact_strips')      # api 1.18: §19 gap rule, one row per candidate
    # Flux Passive_TOP assembly on this interface (the profile's Flux, flux.revision): recorded; the temporary Passive_TOP stays
    # until it passes (contract 13.4)
    fa = hier.flux_assembly(iface, profile=getattr(tools, 'profile_path', None),
                            cache_dir=getattr(ctx, 'flux_cache', None))
    rec['flux_assembly'] = fa
    (out / 'flux_assembly.json').write_text(json.dumps(fa, indent=1, default=str))
    log('Flux Passive_TOP assembly %s %s' % (fa.get('status'), fa.get('codes') or fa.get('reason') or ''))
    log('pin check %s (%d pin boxes)' % (rec['pin_check']['status'], rec['pin_check']['checked']))
    rec['cells_list'] = {'active_hcells': sorted(c.name for c in sp.active.children()),
                         'passive_cells': sorted(c.name for c in sp.passive.children())}
    if lvs:
        src = lvs_cdl.write(ctx.phys['meta']['generated'], out / 'source' / (ctx.top + '.cdl'), cell=ctx.top,
                            decap=iface, hierarchy=hier.SPLIT)
        split = src['split']
        # one definition of the connection points: the CDL ports must be the layout pins
        lay_a = {p['name'] for p in sp.pins if p['kind'] == 'contact'}
        lay_p = {p['name'] for p in sp.pins}
        diff = {'active_only_in_cdl': sorted(set(n for n in split['active'] if '__' in n) - lay_a),
                'active_only_in_layout': sorted(lay_a - set(split['active'])),
                'passive_only_in_cdl': sorted(set(split['passive']) - lay_p),
                'passive_only_in_layout': sorted(lay_p - set(split['passive']))}
        rec['port_match'] = {'ok': not any(diff.values()), **diff}
        rec['source'] = {'writer': 'vco_studio.lvs_cdl (hierarchy split)', 'cdl': src['cdl'], 'svrf': src['svrf'],
                         'graph_hash': src.get('graph_hash'), 'decap': src.get('decap'), 'split': split}
        rec['decap_cdl'] = assert_decap_cdl(src['cdl'], ctx.report.get('decap'))
        rec['mos_models'] = publish_mos_models(src, out)
        cdl = Path(src['cdl'])
        names = set(src['hierarchy'].values())
        act_cells = [c.name for c in sp.active.children() if c.name in names]
        res = tools.lvs(gds, sp.active.name, cdl, out / 'lvs_active', extra_svrf=ACTIVE_SVRF,
                        hcells=[(n, n) for n in act_cells], src_top=sp.active.name)
        rec['lvs_active'] = res
        log('LVS %s %s (%s)' % (sp.active.name, res['verdict'], res['report']))
        # every schematic sub-cell of Active_TOP alone (contract 14: sub-module extraction): its pin texts are the
        # ports of its CDL subckt; supply pieces may meet only in the parent (virtual connect, as for Active_TOP)
        # api 1.24 lvs_scope: 'top' = the two-level LVS only (Active_TOP, <TOP>), no sub-cell runs (optimizer loops)
        rec['lvs_scope'] = lvs_scope
        if lvs_scope == 'top':
            rec['lvs_cells'] = 'skipped'
            log('LVS sub-cells of %s alone: skipped (lvs_scope top)' % sp.active.name)
        else:
            rec['lvs_cells'] = lvs_subcells(tools, gds, sp.active, names, cdl, out)
            bad = sorted(n for n, r in rec['lvs_cells'].items() if r['verdict'] != 'PASS')
            log('LVS sub-cells of %s alone: %d PASS%s' % (sp.active.name, len(rec['lvs_cells']) - len(bad),
                                                          (', not PASS: %s' % bad) if bad else ''))
        extra = Path(src['svrf']).read_text()
        hc = [(n, n) for n in act_cells + [sp.active.name, sp.passive.name]]
        res = tools.lvs(gds, top.name, cdl, out / 'lvs', extra_svrf=extra, hcells=hc)
        rec['lvs'] = res
        log('LVS %s (Passive black box) %s (%s)' % (top.name, res['verdict'], res['report']))
    if drc:
        sw = ctx.rules['drc']['module_switches_off']
        rec['drc'] = tools.drc(gds, top.name, out / 'drc', switches_off=sw)
    (out / 'receipt.json').write_text(json.dumps(rec, indent=1, default=str))
    return rec
