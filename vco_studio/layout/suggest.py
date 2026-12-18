"""Closed loop layout -> extraction -> layout: map rcheck results to the layout parameters responsible for them.

``launch layout rcheck ... --suggest`` (or ``launch layout suggest <generated> --rcheck-dir DIR``) runs after the
rcannot summary:

1. ``name_map``: xRC names the devices of a hierarchical run by number (``GM/40.D``); the DSPF ``*|I`` lines carry
   the terminal coordinates, which are matched against the generator's own pcell placements, so every terminal gets
   its schematic device name back (``GM/MN1.D``). ``rcheck.evaluate`` then classifies MOS / MIM terminals as designed
   (MOS terminals are reported, not refused; MIM terminals use |X| / q_min).
2. For every violation (and the worst rows), ``rcannot hotspots`` gives the R segments of the path with their
   coordinates; each segment is attributed to the module instance whose placement box contains it (no coordinate =
   inside a pcell: device-level R, e.g. S/D diffusion, gate poly). The share of R per module decides which parameters
   are proposed.
3. Each proposal names a registry parameter, its current value and range, the direction (+ / -) and why, e.g.
   ``OUTP GM/MN1.D R_access 2.3 ohm: 78 % pcell-internal (device nf/w), 15 % in GM -> gm.strap_width +,
   gm.column_max_width +``.
4. Capacitance: for the tank nets the hotspot C regions (10 x 10 um boxes) are summed per module, with the module's
   C-relevant parameters (spacings to increase, widths to decrease).
"""
import json
import re
import subprocess
from pathlib import Path

from . import packreg as _packreg, params
from .geom import PCell, compose, xform_box, xform_pt

# (module, terminal kind) -> [(parameter, direction, why)]; kind: D G S B PLUS MINUS PORT DC
RULES = {
    ('gm', 'D'): [('gm.strap_width', '+', 'drain strap band (M7/M8) to the leg'), ('gm.column_max_width', '+', 'wider drain plate columns'),
                  ('gm.drain_strap_layers', 'thicker', 'M8/M9 instead of M7 for the drain straps')],
    ('gm', 'G'): [('gm.strap_width', '+', 'gate strap band to the leg'), ('gm.gate_finger_pitch', '-', 'more VIA3 fingers on the G bar'),
                  ('gm.gate_band_inset', '-', 'gate plate stack fills more of its band')],
    ('gm', 'S'): [('gm.source_plate', 'true', 'M5/M6 plate joining the A/B sources'), ('gm.source_plate_top', '+', 'taller source plate'),
                  ('gm.bus_width', '+', 'source / bulk bus'), ('gm.source_riser_min', '+', 'wider source risers')],
    ('sca', 'PLUS'): [('sca.rf_strap_width', '+', 'CP/CN PLUS -> leg strap'), ('legs.width', '+', 'leg (M9) width')],
    ('sca', 'MINUS'): [('sca.rf_strap_width', '+', 'CP/CN strap'), ('legs.width', '+', 'leg (M9) width')],
    ('sca', 'DC'): [('sca.supply_rail_width', '+', 'VDD/VSS M7 rails of the control strip')],
    ('fixed_caps', 'PLUS'): [('fixed_caps.strap_width', '+', 'fixed-cap straps to the legs'), ('legs.width', '+', 'leg (M9) width')],
    ('fixed_caps', 'MINUS'): [('fixed_caps.strap_width', '+', 'fixed-cap straps to the legs'), ('legs.width', '+', 'leg (M9) width')],
    ('legs', '*'): [('legs.width', '+', 'leg (M9) width: dR = 0.22 + 1.14 / w ohm per 100 um (EMX)'),
                    ('assembly.block_gap', '-', 'shorter legs (blocks closer)')],
    ('src_row', 'DC'): [('src_row.bus_width', '+', 'source-row D/S buses'), ('src_row.drain_riser_pitch', '-', 'more drain risers')],
    ('src_row', 'S'): [('src_row.bus_width', '+', 'source-row S bus')],
    ('src_row', 'D'): [('src_row.bus_width', '+', 'source-row D bus'), ('src_row.drain_riser_pitch', '-', 'more drain risers')],
    ('assembly', 'VSS'): [('assembly.vss_tie_max_width', '+', 'VSS tie columns to the ring'), ('assembly.vss_landing_width', '+', 'trunk landing'),
                          ('assembly.ring_width', '+', 'AP ground ring')],
    ('assembly', 'VDD'): [('assembly.vdd_bar_width', '+', 'VDD bar (M7/M8/M9)'), ('assembly.vdd_trunk_width', '+', 'right VDD trunk')],
    ('assembly', 'S'): [('assembly.tail_strap_width', '+', 'tail-current M5 straps'), ('assembly.head_sheet_stripe', '+', 'head-current M5 sheet')],
    ('assembly', '*'): [('assembly.ring_width', '+', 'AP ground ring')],
    ('xfmr', 'VDD'): [('xfmr.trunk_vdd_width', '+', 'left VDD trunk'), ('xfmr.gm_vdd_strap', '+', 'GM_P source -> trunk strap')],
    ('xfmr', 'VSS'): [('xfmr.trunk_vss_width', '+', 'left VSS trunk')],
    ('xfmr', '*'): [('xfmr.split_cap_line_width', '+', 'split-cap lines across the coil')],
    ('bias', '*'): [('bias.out_strap_width', '+', 'OUT strap (tail current)'), ('bias.supply_strip_width', '+', 'supply return strip')],
    ('tail', '*'): [('tail.lead_gap', '-', 'shorter S lead'), ('tail.x_clear', '-', 'coil closer to the legs')],
    ('decap', '*'): [('decap.vdd_strap_width', '+', 'DECAP VDD strap'), ('decap.vss_strap_extra', '+', 'DECAP VSS strap')],
}
C_RULES = {
    'sca': [('sca.switch_mim_gap', '+'), ('sca.rf_strap_width', '-'), ('legs.gap', 'H1 bound: wider gap = less leg-to-bank C')],
    'gm': [('gm.strap_width', '-'), ('gm.strap_gap', '+'), ('gm.gate_band_gap', '+')],
    'legs': [('legs.width', '-'), ('legs.gap', '+'), ('assembly.block_gap', '- (shorter legs)')],
    'fixed_caps': [('fixed_caps.strap_width', '-'), ('fixed_caps.row_gap', '+')],
    'assembly': [('assembly.ring_margin', '+')],
}
# cell-name prefix -> module: core vocabulary + the installed layout packs' net_vocab (layout.packreg; e.g. IND_TAIL / BIAS
# from hegazi.layout); live view, longest prefix first (first match = longest match)
CELL_MODULE = _packreg.PrefixTable()
LAYOUT_ONLY = ('SHIELD', 'XSIDE_P', 'XSIDE_S', 'SHIELD_TAIL')      # flattened by Calibre (not in DSPF paths)


def _flat(master_name, sfx):
    """Layout-only wrapper flattened by Calibre: the SHIELD / XSIDE cells, and every capacitor-unit cell
    (blocks.capunit: '<top>_CAPU_...', the fixed caps' 'FIXCAP_<dev>_..._CAPU_...', BIAS CB, DECAP units), which is no
    hcell: its MOM / MIM pcell is extracted one level up, where the schematic has the device (C0, ISRC/CB, ...). Every
    transformer side group (XSIDE_P / _S, Du's XSIDE_A / _B) is a layout-only wrapper too."""
    return sfx in LAYOUT_ONLY or sfx.startswith('XSIDE_') or '_CAPU_' in master_name
RE_I = re.compile(r'^\*\|I \((\S+):(\S+) (\S+) (\S+) \S+ \S+ ([-\d.eE+]+) ([-\d.eE+]+)\)')


def instance_lines(dspf):
    """The DSPF ``*|I`` lines with their ``*+`` continuation lines joined (xRC wraps a long instance path: the y
    coordinate of e.g. ``XCT_AUX_OUTP/XIB1/X12:PLUS`` lands on the next line, which RE_I would otherwise miss)."""
    cur = None
    with open(dspf, errors='replace') as fh:
        for line in fh:
            if cur is not None and line.startswith('*+'):
                cur = cur.rstrip('\n').rstrip() + ' ' + line[2:].strip()
                continue
            if cur is not None:
                yield cur
                cur = None
            if line.startswith('*|I'):
                cur = line
    if cur is not None:
        yield cur


def module_of_cell(cellname, top):
    sfx = cellname[len(top) + 1:] if cellname.startswith(top + '_') else cellname
    for pre, mod in CELL_MODULE:
        if sfx.startswith(pre):
            return mod
    return None


# ------------------------------------------------------------------------------------------- geometry index

def placements(top, top_devices=None):
    """[(dspf path, kind 'pcell'|'cell'|'wrapper', name, module, bbox)] of every instance below top (top coordinates).
    Layout-only wrappers are flattened (their children keep the parent's path). top_devices: {name: module} of the
    top-level pcells (fixed caps, source rows)."""
    out = []
    top_devices = top_devices or {}

    def walk(cell, path, t, mod):
        ox, oy, o = t
        for i in cell.insts:
            X, Y = xform_pt(i.x, i.y, ox, oy, o)
            ot = compose(o, i.orient)
            b = xform_box(i.master.bbox(), X, Y, ot)
            if isinstance(i.master, PCell):
                m2 = mod if mod else top_devices.get(i.name.rsplit('_', 1)[0] if i.name not in top_devices else i.name)
                out.append(('/'.join(path + [i.name]), 'pcell', i.name, m2, b))
                continue
            sfx = i.master.name[len(top.name) + 1:] if i.master.name.startswith(top.name + '_') else i.master.name
            m2 = module_of_cell(i.master.name, top.name) or mod
            flat = _flat(i.master.name, sfx)
            p = path if flat else (path + [i.name])
            out.append(('/'.join(p), 'wrapper' if flat else 'cell', i.name, m2, b))
            walk(i.master, p, (X, Y, ot), None if flat else m2)
    walk(top, [], (0.0, 0.0, 'R0'), None)
    return out


def top_device_modules(phys):
    out = {}
    for d in phys['cells'][phys['top']]['devices']:
        out[d['name']] = 'fixed_caps' if d.get('fixed') else ('src_row' if d['kind'] in ('nmos', 'pmos') else 'assembly')
    return out


def _contains(b, x, y, tol=0.02):
    return b[0] - tol <= x <= b[2] + tol and b[1] - tol <= y <= b[3] + tol


def name_map(dspf, top, pl=None):
    """{'GM/40': 'GM/MN1', '57': 'C0_R', ...}: xRC device numbers -> generator instance names.

    Every DSPF ``*|I`` line gives one terminal (name, x, y) of a device; a device is matched to the pcell placement
    under the same parent path whose terminal set fits (MOS D/G/S/B, MIM / resistor PLUS/MINUS) and whose box holds
    most of its terminal points (ties: smallest box); assignment is one-to-one, most certain first."""
    pl = pl or placements(top)
    pc = [p for p in pl if p[1] == 'pcell']
    masters = {}

    def walk(cell, path):
        for i in cell.insts:
            if isinstance(i.master, PCell):
                masters['/'.join(path + [i.name])] = i.master
            else:
                sfx = i.master.name[len(top.name) + 1:] if i.master.name.startswith(top.name + '_') else ''
                walk(i.master, path if _flat(i.master.name, sfx) else path + [i.name])
    walk(top, [])
    devs = {}
    for line in instance_lines(dspf):
        m = RE_I.match(line)
        if not m:
            continue
        key = '/'.join(s[1:] if s.startswith('X') else s for s in m.group(3).split('/'))
        devs.setdefault(key, []).append((m.group(4).upper(), float(m.group(5)), float(m.group(6))))
    scored = []
    for key, terms in devs.items():
        # numeric path parts are layout-only cells xRC kept as noxref instances (a capacitor unit cell placed several
        # times, '38/32'): the generator flattens them (_flat), so they are not part of the parent path
        parent = '/'.join(q for q in key.split('/')[:-1] if not q.isdigit())
        tset = {t for t, _, _ in terms}
        for p in pc:
            pp = p[0].rsplit('/', 1)[0] if '/' in p[0] else ''
            if pp.upper() != parent.upper():
                continue
            mt = set(k.upper() for k in (masters[p[0]].geo.get('terms') or {}))
            if mt and not tset <= mt | {'B', 'BULK'}:
                continue
            n = sum(_contains(p[4], x, y) for _, x, y in terms)
            if n:
                area = (p[4][2] - p[4][0]) * (p[4][3] - p[4][1])
                scored.append((-n / float(len(terms)), area, key, p[0]))
    out, used = {}, set()
    for _, _, key, path in sorted(scored):
        if key in out or path in used:
            continue
        out[key] = path
        used.add(path)
    return {k: v for k, v in out.items() if k.upper() != v.upper()}


def _rename(term, nmap):
    if '.' not in term or term.startswith('PORT:'):
        return term
    path, t = term.rsplit('.', 1)
    return '%s.%s' % (nmap.get(path, path), t)


def rename_summary(summary, nmap):
    """Apply name_map to every terminal key of an rcannot summary (in place); returns it."""
    if not nmap:
        return summary
    for n in summary.get('nets', []):
        if isinstance(n.get('R_access'), dict):
            n['R_access'] = {_rename(k, nmap): v for k, v in n['R_access'].items()}
        for key in ('terminals', 'gate_terminals'):
            if isinstance(n.get(key), list):
                n[key] = [_rename(k, nmap) for k in n[key]]
        for key in ('R_dc_pair', 'R_max_pair'):
            if isinstance(n.get(key), list):
                n[key] = [_rename(k, nmap) for k in n[key]]
        if isinstance(n.get('terminal_kinds'), dict):
            n['terminal_kinds'] = {_rename(k, nmap): v for k, v in n['terminal_kinds'].items()}
    summary.setdefault('meta', {})['name_map'] = nmap
    return summary


# ------------------------------------------------------------------------------------------- attribution

def locate(x, y, pl, legs=None):
    """Module (and instance path) of a point: smallest module cell / pcell box containing it, else legs / assembly."""
    if legs and legs[0] <= abs(x) <= legs[1]:
        return 'legs', 'legs'
    hit = [p for p in pl if p[1] in ('cell', 'pcell') and _contains(p[4], x, y, 0.0)]
    if hit:
        best = min(hit, key=lambda p: (p[4][2] - p[4][0]) * (p[4][3] - p[4][1]))
        if best[1] == 'pcell' and best[3] is None:
            return 'top-level device %s' % best[2], best[0]
        return best[3] or 'assembly', best[0]
    return 'assembly', 'top'


def hotspots(rc_root, dspf, net, frm, to, out):
    p = subprocess.run([str(Path(rc_root) / 'bin' / 'rcannot'), 'hotspots', str(dspf), '--net', net, '--from', frm, '--to', to,
                        '--out', str(out)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=900)
    if p.returncode != 0 or not Path(out).exists():
        return None
    return json.loads(Path(out).read_text())


def _kind(term, net):
    if term.startswith('PORT:'):
        return 'PORT'
    t = term.rsplit('.', 1)[-1].upper()
    return t if t in ('D', 'G', 'S', 'B', 'PLUS', 'MINUS') else '*'


def _mod_of_term(term, pl):
    if term.startswith('PORT:'):
        return 'legs'
    path = term.rsplit('.', 1)[0]
    for p in pl:
        if p[0].upper() == path.upper():
            return p[3] or 'top-level'
    first = path.split('/')[0]
    for p in pl:
        if p[0].upper() == first.upper():
            return p[3]
    return None


def proposals(module, kind, net, ps, dc=False):
    keys = [(module, kind)]
    if dc:
        keys = [(module, net)] + ([(module, 'DC')] if net in ('VDD', 'VSS') else []) + [(module, kind)]
    keys.append((module, '*'))
    out, seen = [], set()
    for k in keys:
        for path, d, why in RULES.get(k, []):
            if path in seen or path not in params.REGISTRY:
                continue
            seen.add(path)
            p = params.REGISTRY[path]
            out.append({'param': p.path, 'v1': p.v1, 'value': ps.values.get(path), 'direction': d, 'range': [p.lo, p.hi],
                        'sens': dict(p.sens), 'why': why})
    return out


def suggest(ctx, top, rows, viol, dspf, rc_root, workdir, max_rows=8):
    """[{net, terminal, R, allowed, share: {module: frac}, internal, params: [...]}] for the violations / worst rows."""
    ps = ctx.params
    pl = placements(top, top_device_modules(ctx.phys))
    legs = (ctx.report.get('inductor') or ctx.report.get('transformer') or {})
    lg = legs.get('leg_gap')
    legx = (lg / 2.0, lg / 2.0 + legs.get('leg_width', 0)) if lg else None
    picked = list(viol)
    for r in sorted(rows, key=lambda r: -((r.get('R_access_ohm') or r.get('R_dc_max_ohm') or 0) / max(r['allowed_ohm'], 1e-9))):
        if r not in picked and len(picked) < max_rows and ((r.get('R_access_ohm') or r.get('R_dc_max_ohm') or 0) > 0.5 * r['allowed_ohm']):
            picked.append(r)
    out = []
    Path(workdir).mkdir(parents=True, exist_ok=True)
    for k, r in enumerate(picked[:max_rows]):
        net = r['net']
        dc = 'R_dc_max_ohm' in r
        if dc:
            ends = r['terminal'].split(' <-> ')
            frm, to = (ends + [ends[0]])[:2]
        else:
            frm, to = 'PORT:%s' % net, r['terminal']
        # rcannot knows the DSPF names: translate generator names back
        inv = {v: k_ for k_, v in (ctx.report.get('rcheck_name_map') or {}).items()}
        f2, t2 = _rename(frm, inv), _rename(to, inv)
        hs = hotspots(rc_root, dspf, net, f2, t2, Path(workdir) / ('hs_%d.json' % k)) if rc_root else None
        share, internal, total = {}, 0.0, 0.0
        if hs and hs.get('R'):
            for seg in hs['R'].get('top', []):
                s = seg.get('share') or 0.0
                total += s
                if seg.get('xy'):
                    tank = net in set(ctx.rules['r_limits']['tank_nets'])        # only tank nets run on the legs
                    mod, _ = locate(seg['xy'][0], seg['xy'][1], pl, legx if tank else None)
                    share[mod] = share.get(mod, 0.0) + s
                else:
                    internal += s
        kind = _kind(r['terminal'] if not dc else to, net)
        tmod = _mod_of_term(to, pl)
        mods = sorted(share, key=lambda m: -share[m])
        props = []
        for m in ([tmod] if tmod else []) + mods:
            if m and share.get(m, 1.0) >= 0.05 or m == tmod:
                for pr in proposals(m, kind, net, ps, dc=dc):
                    if pr['param'] not in [q['param'] for q in props]:
                        props.append(pr)
        if dc:
            for pr in proposals('assembly', kind, net, ps, dc=True) + proposals('xfmr', kind, net, ps, dc=True):
                if pr['param'] not in [q['param'] for q in props] and ('xfmr' not in pr['param'] or ctx.report.get('transformer')):
                    props.append(pr)
        used = ps.used
        props = [p for p in props if p['param'] in used or params.REGISTRY[p['param']].alias]
        R = r.get('R_access_ohm', r.get('R_dc_max_ohm')) or 0.0
        for p in props:
            # upper bound of what the parameter can remove: the R share of the module it shapes (from the hotspots);
            # side effects from its categories (area: longer legs / more C)
            pm = params.REGISTRY[p['param']].v1module       # attribution modules are the v1 module names
            if share or internal:
                p['bound_ohm'] = round(R * share.get(pm, 0.0), 4)
            cats = params.REGISTRY[p['param']].cat
            if 'area' in cats and p['direction'] == '+':
                p['side_effect'] = 'more area (taller module -> longer legs, more tank C)'
        if share or internal:
            props.sort(key=lambda p: -p.get('bound_ohm', 0.0))
        item = {'net': net, 'terminal': r['terminal'], 'R_ohm': r.get('R_access_ohm', r.get('R_dc_max_ohm')),
                'allowed_ohm': r['allowed_ohm'], 'violation': r in viol, 'terminal_module': tmod,
                'share_by_module': {m: round(v, 3) for m, v in sorted(share.items(), key=lambda t: -t[1])},
                'pcell_internal_share': round(internal, 3), 'params': props}
        if internal > 0.5:
            item['note'] = ('%.0f %% of R has no layout coordinate (inside the pcell: S/D diffusion, contacts, gate poly): '
                            'device sizing (nf, w, m) rather than routing' % (100 * internal))
        out.append(item)
    return out


def cap_by_module(ctx, top, dspf, rc_root, workdir, nets=('OUTP', 'OUTN')):
    """{net: {module: fF}} from the hotspot C regions of the tank nets + the C parameters of the top modules."""
    pl = placements(top, top_device_modules(ctx.phys))
    legs = (ctx.report.get('inductor') or ctx.report.get('transformer') or {})
    lg = legs.get('leg_gap')
    legx = (lg / 2.0, lg / 2.0 + legs.get('leg_width', 0)) if lg else None
    res = {}
    for net in nets:
        hs = hotspots(rc_root, dspf, net, 'PORT:%s' % net, '*', Path(workdir) / ('hsC_%s.json' % net)) if rc_root else None
        if not hs or not hs.get('C'):
            continue
        cm = {}
        for reg in hs['C'].get('top', []):
            bb = reg.get('bbox')
            c = reg.get('C')
            if not bb or c is None:
                continue
            x, y = (bb[0][0] + bb[1][0]) / 2.0, (bb[0][1] + bb[1][1]) / 2.0
            mod, _ = locate(x, y, pl, legx)
            cm[mod] = cm.get(mod, 0.0) + float(c) * 1e15
        tot = float(hs['C'].get('C_total') or 0.0) * 1e15
        res[net] = {'C_total_fF': round(tot, 2), 'C_listed_fF': round(sum(cm.values()), 2),
                    'C_fF_by_module': {m: round(v, 2) for m, v in sorted(cm.items(), key=lambda t: -t[1])},
                    'params': {m: [{'param': params.resolve(p) or p, 'direction': d, 'value': ctx.params.values.get(p)} for p, d in C_RULES.get(m, [])]
                               for m in cm if m in C_RULES}}
    return res


def text(items, caps=None):
    L = []
    for it in items:
        L.append('%s %s R %.3f ohm (allowed %.3f)%s' % (it['net'], it['terminal'], it['R_ohm'], it['allowed_ohm'],
                                                        ' VIOLATION' if it['violation'] else ''))
        if it['share_by_module'] or it['pcell_internal_share']:
            L.append('   R share: ' + ', '.join(['%s %.0f%%' % (m, 100 * v) for m, v in it['share_by_module'].items()] +
                                                (['pcell-internal %.0f%%' % (100 * it['pcell_internal_share'])] if it['pcell_internal_share'] else [])))
        if it.get('note'):
            L.append('   note: ' + it['note'])
        for p in it['params']:
            L.append('   -> %s %s (now %s, range %s..%s): %s%s%s' % (
                p['param'], p['direction'], json.dumps(p['value']), p['range'][0], p['range'][1], p['why'],
                '; at most -%.3f ohm (module share)' % p['bound_ohm'] if 'bound_ohm' in p else '',
                '; side effect: %s' % p['side_effect'] if p.get('side_effect') else ''))
    for net, c in (caps or {}).items():
        L.append('%s C %.1f fF (hotspot regions %.1f fF) by module: %s' % (net, c['C_total_fF'], c['C_listed_fF'],
                                                                         ', '.join('%s %.1f' % kv for kv in c['C_fF_by_module'].items())))
        for m, ps_ in c['params'].items():
            L.append('   %s: %s' % (m, ', '.join('%s %s' % (p['param'], p['direction']) for p in ps_)))
    return '\n'.join(L)
