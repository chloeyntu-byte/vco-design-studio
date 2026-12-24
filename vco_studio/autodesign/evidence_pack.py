"""Per-cell evidence pack: every tank scan, HB run, measured loop gain and CM test of an autosize cell (or of a single
launch command) as CSV under <run>/evidence/. The pack is the debugging record of a
design that did not pass: per code f0, Rp, G_loss and its split (inductor/transformer, main and aux bank, core, fixed
C, other), the in-circuit Q and C of every part, terminal gm/gds, G_neg, gm*Rp, gm*Z21, margin and DC power, without a
new simulation. tools/prune_run.py keeps the whole evidence/ directory.

Files (append-only, one header each; columns are fixed by this module, see SCHEMA):
  tank_scan.csv          one row per scanned code (Tank Scan Lab engine or the legacy loopgain scan)
  tank_scan_modules.csv  one row per code and module (long form of the split, every module the engine reports)
  tank_scan_devices.csv  one row per code and core device: DC operating point (gm, gds, id, vgs, vds, region)
  hb.csv                 one row per HB run (label, codes, parameters, f, P, swing, PN, FoM, status)
  loopgain.csv           one row per measured loop gain (launch loopgain at the HB f0)
  cm.csv                 one row per CM-test aux code (passive Z/phase at 2f, HB check when present)
  pvt_points.csv         one row per PVT design point H1/H2/H3 of a candidate and per verification point
  SCHEMA.json            the column lists, units and definitions
"""
from __future__ import annotations

import csv
import fcntl
import json
import math
import time
from pathlib import Path

PACK_SCHEMA = 'vco.evidence_pack.v1'
CATEGORIES = ('tank_inductor', 'array_main', 'array_aux', 'core', 'bias', 'fixed_cap', 'other', 'cm_inductor', 'merge')
PARAMS = ('L_scale', 'bank_cap_scale', 'aux_cap_scale', 'core_width_scale', 'core_length_scale', 'loss_scale', 'k_scale',
          'vdc', 'vdd', 'vdd_bank', 'frequency_guess_ghz')
CONTEXT = ['time', 'label', 'iteration', 'step', 'engine', 'family', 'variant', 'pdk', 'code_main', 'code_aux']

TANK = CONTEXT + ['p_' + k for k in PARAMS] + [
    'f_hint_hz', 'valid', 'f0_hz', 'f0_lc_hz', 'rp_lc_ohm', 'rp_ohm', 'g_loss_s', 'g_neg_s', 'g_core_load_s', 'margin',
    'margin_f0', 'gm_s', 'gds_s', 'gm_f0_s', 'gload_f0_s', 'gm_rp', 'gm_z21', 'gain_kind', 'z21_ohm', 'gate_drain_ratio',
    'q_lc', 'q_loaded', 'c_eff_f', 'l_eff_h', 'dc_power_mw', 'modes', 'module_sum_error', 'bracket_rel', 'samples'] + [
    '%s_%s' % (q, c) for c in CATEGORIES for q in ('g', 'share', 'q', 'c', 'l', 'qsp1', 'qsp2')] + ['warning', 'design_dir', 'record']
MODULES = CONTEXT + ['module', 'tsl_role', 'f0_hz', 'g_s', 'b_s', 'share_pct', 'q', 'c_f', 'l_h', 'g_neg_s', 'gm_s', 'gload_s',
                     'q_single_port1', 'q_single_port2']
DEVICES = CONTEXT + ['device', 'role', 'drain', 'gate', 'gm_s', 'gds_s', 'gmbs_s', 'id_a', 'vgs_v', 'vds_v', 'vbs_v', 'region']
HB = CONTEXT + ['p_' + k for k in PARAMS] + ['status', 'failure_class', 'f_hz', 'power_mw', 'amp_diff_peak_v',
                                             'pn_10k', 'pn_100k', 'pn_1m', 'pn_10m', 'fom_1m', 'dc_power_mw', 'error', 'result']
LOOPGAIN = CONTEXT + ['f_hz', 'gain_label', 'gm_loop', 'gm_rp', 'z21_ohm', 'n', 'margin', 'rp_ohm', 'valid', 'class',
                      'port', 'merged', 'error', 'path', 'method']
CM = CONTEXT + ['aux', 'f0_est_hz', 'passive_z_ohm', 'passive_phase_deg', 'row_json', 'table']
PVT = CONTEXT + ['code_tail', 'point', 'corner', 'temp_c', 'vdd_pct', 'vdd', 'vdd_bank', 'vdc', 'bias_table', 'status', 'failure_class',
                 'f_hz', 'f_tt_hz', 'power_mw', 'amp_diff_peak_v', 'gain', 'gain_tt0', 'ratio', 'gain_min', 'gain_f_source',
                 'tr_target', 'tt_tr_pct', 'band_tr_pct', 'band_ok', 'result', 'gain_record', 'aux_source', 'gain_f_hz', 'gain_f_estimate_hz',
                 'gain_method']

FILES = {'tank_scan.csv': TANK, 'tank_scan_modules.csv': MODULES, 'tank_scan_devices.csv': DEVICES, 'hb.csv': HB,
         'loopgain.csv': LOOPGAIN, 'cm.csv': CM, 'pvt_points.csv': PVT}

DEFINITIONS = {
    'units': 'SI (Hz, ohm, S, F, H, A, V); power in mW; PN in dBc/Hz; shares in % of G_loss',
    'engine': 'tank-scan-lab: Tank Scan Lab analysis (caplab.tank_scan) of native Spectre AC; legacy: vco_studio.loopgain gm-cancelled AC',
    'f0_hz': 'Im Z11 = 0 of the complete circuit (gm on, port 2 open), parallel resonance with the largest margin (legacy: peak |Z| of the gm-cancelled tank)',
    'rp_ohm': 'Rp(LC+loading) = 1/G_loss, differential, at f0',
    'rp_lc_ohm': 'Rp(LC) = 1/(G_inductor + G_bank) at f0 (banks on the port nets only)',
    'g_neg_s': 'conductance supplied by the core transconductance (low-frequency terminal gm cancelled at the f0 voltages)',
    'g_core_load_s': 'everything else the core absorbs at f0: gds, gate-input loss, gm roll-off',
    'margin': 'G_neg / G_loss (> 1 starts); margin_f0 = the split with the cross terms at f0',
    'gm_s': 'per-side differential terminal gm at f_ref = 10 MHz (core module, Tank Scan Lab); legacy: Re terminal gm at the frequency hint',
    'gm_z21': 'loop gain gm * Re Z21 (gates on a separate winding) or gm * Rp (gates on the opposite drains); the flow acceptance quantity',
    'g_<module>/share/q/c/l': 'per module at f0: conductance, share of G_loss, in-circuit Q = |B|/G under the differential drive of the complete circuit, C = B/w (B>0) or L = -1/(wB) (B<0). Coupled windings are one module (tank_inductor).',
    'modules': 'tank_inductor = tank inductor/transformer with its loss resistors and couplings; array_main / array_aux = switched banks of the main / aux register; core = cross-coupled core devices; bias = bias/tail current devices (MB*); fixed_cap = fixed capacitors; other = other R; cm_inductor = tail/2f/CM inductors not on the port nets; merge = ideal wires of a multi-core merge',
    'qsp1/qsp2': 'Tank Scan Lab API 1.x: the own differential Q of the module at port 1 (P/N, drains) / port 2 (P2/N2, gates) with the other side open, |Im Z|/Re Z (e.g. each side of a transformer); empty when a module terminal is on an internal net or the installed Tank Scan Lab has no API 1.x',
    'record': 'path of the loopgain-compatible JSON of the row',
    'pvt_points': 'PVT design points (docs/RULES.md PVT design points): H1 lowest code SS/80 C/VDD-5 % loop gain, H2 highest code '
                  'SS/80 C/VDD-5 % f_hi, H3 lowest code FF/-40 C/VDD+5 % f_lo; vdd_bank scales with VDD; vdc from the current '
                  'mirror (replica of the bias device at the TT/27 C reference current); ratio = H1 gain / TT lowest-code gain; '
                  'band_tr_pct = TR of [f_lo(H3), f_hi(H2)]; tr_target = the TT TR design target of the round; code_aux = the aux '
                  'code of the point, the TT code table at its main code (aux_source: tt_result / aux_map / project rule; '
                  'design rule: no re-tuning at a corner); code_tail = the tail-resistor code of the point (the table at its '
                  'main code, docs/RULES.md Tail resistor array; empty without the array; an older pack is '
                  'migrated in place on the next append); gain_f_hz = the loop-gain frequency (H1 HB, or the Re Z21 '
                  'peak around gain_f_estimate_hz when H1 does not oscillate)',
}


def _num(v):
    if v is None:
        return ''
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, float):
        return '' if not math.isfinite(v) else '%.9g' % v
    if isinstance(v, (list, dict)):
        return json.dumps(v, separators=(',', ':'), default=str)
    return v


def append(directory, name, rows):
    """Append rows (dicts) to <directory>/<name> with the module's fixed header; unknown keys are dropped."""
    if not rows:
        return None
    fields = FILES[name]
    d = Path(directory)
    d.mkdir(parents=True, exist_ok=True)
    path = d / name
    with open(path, 'a+', newline='', encoding='utf-8') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            new = f.tell() == 0
            if not new:
                fields = _migrate(f, d, name, fields)
            w = csv.DictWriter(f, fieldnames=fields, extrasaction='ignore')
            if new:
                w.writeheader()
            for r in rows:
                w.writerow({k: _num(r.get(k)) for k in fields})
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)
    schema = d / 'SCHEMA.json'
    if not schema.exists():
        schema.write_text(json.dumps({'schema': PACK_SCHEMA, 'files': {k: list(v) for k, v in FILES.items()},
                                      'definitions': DEFINITIONS}, indent=2, ensure_ascii=False) + '\n')
    return path


def _migrate(f, d, name, fields):
    """Header of an existing pack file (open in a+ mode, locked): a file written by an older version (a resumed run in an
    old directory) lacks the newer columns, and appending rows of the current width would shift every value after the
    first missing column (for pvt_points.csv: code_aux .. gain would be read as corner .. ratio). The file is
    rewritten in place with the current header, old rows keep their values under their own column names, new columns stay empty;
    columns the module no longer writes are kept at the end. Recorded in SCHEMA.json 'migrations'. Returns the header
    the new rows are written with."""
    f.seek(0)
    old_rows = list(csv.reader(f))
    if not old_rows:
        return fields
    head = old_rows[0]
    if head == list(fields):
        f.seek(0, 2)
        return fields
    out = list(fields) + [c for c in head if c not in fields]
    f.seek(0)
    f.truncate()
    w = csv.writer(f)
    w.writerow(out)
    for r in old_rows[1:]:
        m = dict(zip(head, r))
        w.writerow([m.get(c, '') for c in out])
    f.flush()
    rec = {'file': name, 'time': time.strftime('%Y-%m-%dT%H:%M:%S'), 'rows': len(old_rows) - 1,
           'added': [c for c in fields if c not in head], 'kept_old': [c for c in head if c not in fields],
           'reason': 'header of an older evidence pack (resumed run): rewritten with the current columns'}
    try:
        sch = d / 'SCHEMA.json'
        data = json.loads(sch.read_text()) if sch.exists() else {'schema': PACK_SCHEMA}
        data['files'] = {k: list(v) for k, v in FILES.items()}
        data['definitions'] = DEFINITIONS
        data.setdefault('migrations', []).append(rec)
        sch.write_text(json.dumps(data, indent=2, ensure_ascii=False) + '\n')
    except (OSError, ValueError):
        pass
    return out


def read(directory, name):
    path = Path(directory) / name
    if not path.is_file():
        return []
    with open(path, newline='', encoding='utf-8') as f:
        return list(csv.DictReader(f))


def context(project, label=None, iteration=None, step=None, engine=None):
    regs = project.get('registers') or {}
    c = {'time': time.strftime('%Y-%m-%dT%H:%M:%S'), 'label': label, 'iteration': iteration, 'step': step, 'engine': engine,
         'family': project.get('family'), 'variant': project.get('variant'), 'pdk': project.get('pdk') if isinstance(project.get('pdk'), str) else (project.get('pdk') or {}).get('name') if isinstance(project.get('pdk'), dict) else None,
         'code_main': (regs.get('main') or {}).get('value'), 'code_aux': (regs.get('aux') or {}).get('value')}
    p = project.get('parameters') or {}
    for k in PARAMS:
        c['p_' + k] = p.get(k)
    return c


def tank_rows(project, records, label=None, iteration=None, step='tank-scan', f_hint=None):
    """Rows of tank_scan.csv / _modules / _devices from loopgain-compatible records {code: record}."""
    import copy
    rows, mods, devs = [], [], []
    for code, r in sorted(records.items(), key=lambda t: int(t[0])):
        if not r:
            continue
        p = copy.deepcopy(project)
        if 'main' in p.get('registers', {}):
            p['registers']['main']['value'] = int(code)
        for k, v in (r.get('codes') or {}).items():
            if k in p.get('registers', {}):
                p['registers'][k]['value'] = v
        for k, v in (r.get('bias') or {}).items():
            if v is not None:
                p.setdefault('parameters', {})[k] = v
        ctx = context(p, label, iteration, step, r.get('engine', 'legacy'))
        t = r.get('tsl') or {}
        row = dict(ctx, f_hint_hz=f_hint, valid=r.get('valid'), f0_hz=r.get('f_hz'), f0_lc_hz=t.get('f0_LC_Hz'),
                   rp_lc_ohm=t.get('Rp_LC_ohm'), rp_ohm=r.get('Rp_diff_ohm'), g_loss_s=r.get('G_loss_S'),
                   g_neg_s=r.get('G_neg_S'), g_core_load_s=t.get('G_core_load_S'), margin=r.get('margin'),
                   margin_f0=t.get('margin_f0'), gm_s=r.get('gm_sum_ext_S'), gds_s=t.get('gds_ref_S'),
                   gm_f0_s=t.get('gm_f0_S'), gload_f0_s=t.get('gload_f0_S'), gm_rp=r.get('gm_Rp_ext'),
                   gm_z21=r.get('gm_Z21_ext'), gain_kind=t.get('gain_kind'), z21_ohm=r.get('Z21_ohm'),
                   gate_drain_ratio=r.get('gate_drain_ratio'), q_lc=t.get('Q_LC'), q_loaded=t.get('Q_loaded'),
                   c_eff_f=t.get('C_eff_F'), l_eff_h=t.get('L_eff_H'), dc_power_mw=r.get('dc_power_mw'),
                   modes=';'.join('%.6g:%s' % (m['f_hz'], '' if m.get('margin') is None else '%.4g' % m['margin'])
                                  for m in (r.get('modes') or []) if m.get('f_hz')),
                   module_sum_error=t.get('module_sum_error'), bracket_rel=t.get('bracket_rel'), samples=r.get('samples'),
                   warning=r.get('warning'), design_dir=r.get('generated_dir'), record=r.get('_path'))
        for name, b in (r.get('breakdown') or {}).items():
            if name in CATEGORIES:
                row.update({'g_' + name: b.get('G_S'), 'share_' + name: b.get('share_pct'), 'q_' + name: b.get('Q'),
                            'c_' + name: b.get('C_F'), 'l_' + name: b.get('L_H'),
                            'qsp1_' + name: b.get('Q_single_port1'), 'qsp2_' + name: b.get('Q_single_port2')})
            mods.append(dict(ctx, module=name, tsl_role=b.get('role'), f0_hz=r.get('f_hz'), g_s=b.get('G_S'), b_s=b.get('B_S'),
                             share_pct=b.get('share_pct'), q=b.get('Q'), c_f=b.get('C_F'), l_h=b.get('L_H'),
                             g_neg_s=b.get('G_neg_S'), gm_s=b.get('gm_S'), gload_s=b.get('gload_S'),
                             q_single_port1=b.get('Q_single_port1'), q_single_port2=b.get('Q_single_port2')))
        rows.append(row)
        for dev, o in (r.get('devices') or {}).items():
            devs.append(dict(ctx, device=dev, role=o.get('role'), drain=o.get('drain'), gate=o.get('gate'), gm_s=o.get('gm'),
                             gds_s=o.get('gds'), gmbs_s=o.get('gmbs'), id_a=o.get('id'), vgs_v=o.get('vgs'),
                             vds_v=o.get('vds'), vbs_v=o.get('vbs'), region=o.get('region')))
    return rows, mods, devs


def add_tank(directory, project, records, **kw):
    rows, mods, devs = tank_rows(project, records, **kw)
    append(directory, 'tank_scan.csv', rows)
    append(directory, 'tank_scan_modules.csv', mods)
    append(directory, 'tank_scan_devices.csv', devs)
    return len(rows)


def add_hb(directory, project, result, label=None, iteration=None, step='hb'):
    m = (result or {}).get('metrics') or {}
    p = dict(project)
    if result and result.get('registers'):
        p = dict(project, registers=result['registers'])
    row = dict(context(p, label, iteration, step, 'spectre-hb'), status=result.get('status'),
               failure_class=result.get('failure_class'), f_hz=m.get('frequency_hz'), power_mw=m.get('power_mw'),
               amp_diff_peak_v=m.get('amplitude_diff_peak_v'), pn_10k=m.get('pn_10000_dbc_hz'), pn_100k=m.get('pn_100000_dbc_hz'),
               pn_1m=m.get('pn_1000000_dbc_hz'), pn_10m=m.get('pn_10000000_dbc_hz'), fom_1m=m.get('fom_1000000_db'),
               dc_power_mw=result.get('dc_power_mw'), error=(result.get('error') or '')[:300] or None,
               result=str(Path(result['path']) / 'result.json') if result.get('path') else result.get('_generated'))
    append(directory, 'hb.csv', [row])


def add_loopgain(directory, project, gain, f_hz=None, label=None, step='loopgain'):
    if not gain:
        return
    row = dict(context(project, label, None, step, 'legacy'), f_hz=f_hz, gain_label=gain.get('gain_label'),
               gm_loop=gain.get('gm_loop'), gm_rp=gain.get('gm_rp'), z21_ohm=gain.get('z21_ohm'), n=gain.get('n'),
               margin=gain.get('margin'), rp_ohm=gain.get('rp_ohm'), valid=gain.get('valid'), **{'class': gain.get('class')},
               port=gain.get('port'), merged=gain.get('merged'), error=gain.get('error'), path=gain.get('path'),
               method=gain.get('method'))
    append(directory, 'loopgain.csv', [row])


def add_pvt(directory, project, rows):
    """Rows of pvt_points.csv (one per PVT point)."""
    base = context(project, step='pvt')
    # code_aux: the aux code the point was netlisted with (the TT code table at its main code), not the project's value
    return append(directory, 'pvt_points.csv', [dict(base, code_main=r.get('code'),
                                                     code_aux=r['aux'] if r.get('aux') is not None else base.get('code_aux'),
                                                     code_tail=r.get('tail'),
                                                     **{k: v for k, v in r.items() if k not in ('code', 'aux', 'tail')}) for r in rows])


def add_cm(directory, project, table, label=None, path=None):
    rows = []
    for r in (table or {}).get('rows') or []:
        pas = r.get('passive') or {}
        rows.append(dict(context(project, label, None, 'cm-test', 'cmtest'), aux=r.get('aux'), f0_est_hz=r.get('f0_est_hz'),
                         passive_z_ohm=pas.get('z_ohm'), passive_phase_deg=pas.get('phase_deg'),
                         row_json=r, table=path))
    append(directory, 'cm.csv', rows)
