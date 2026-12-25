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

Measurements that go through the entries of the measure layer (cell option measure_entry, flowopts.py) are kept as
rows of the result long table as well (``results.csv`` with its manifest ``results.manifest.json``, schema
ic.results.v1, vco_studio/measure/results.py): every row the entry returned, in the order of the measurements.  For
those measurements the seven files above are a view of the long table: each row of a file is formed by ``export_row``
from the rows of its measurement (the numbers: the columns of ``table_columns``, by the alias table of the
vocabulary) and from the request the flow made (``results.requests.jsonl``: label, step, design parameters, the
status the flow read, texts, and the columns no row of the table holds).  ``export`` forms all seven files again from
the table and the request log alone.  A measurement of the earlier code appends its row directly, as before.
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


def add_tank(directory, project, records, table=None, **kw):
    """``table``: the result of the measure-layer scan the records come from (``table_of``): its rows go to the long
    table and the three files are formed from them (module docstring); the operating points of the core devices are
    then the device rows of the scan (the record of the entry lists no devices)."""
    rows, mods, devs = tank_rows(project, records, **kw)
    if table and table.get('rows'):
        ref = table_add(directory, table['rows'], table.get('supply_roles'), table.get('fixtures'))
        slices = [ref] if ref else []
        by_code = lambda items: [{'main': int(r['code_main'])} for r in items]
        if not devs:
            # one row per code and core device from the device rows of the scan
            seen = {}
            for r in table['rows']:
                device = (r.get('qual') or {}).get('device')
                code = (r.get('state') or {}).get('main')
                if device and code is not None and (code, device) not in seen:
                    base = next((x for x in rows if x.get('code_main') == code), None)
                    if base is not None:
                        seen[(code, device)] = dict({k: base.get(k) for k in CONTEXT}, device=device)
            devs = [seen[k] for k in sorted(seen)]
            fill_devices = True
        else:
            fill_devices = False
        _entry_rows(directory, 'tank_scan.csv', rows, None, select=by_code(rows), slices=slices,
                    key=[r.get('record') for r in rows])
        _entry_rows(directory, 'tank_scan_modules.csv', mods, None, select=by_code(mods), slices=slices)
        _entry_rows(directory, 'tank_scan_devices.csv', devs, None, select=by_code(devs), slices=slices, fill=fill_devices)
        return len(rows)
    append(directory, 'tank_scan.csv', rows)
    append(directory, 'tank_scan_modules.csv', mods)
    append(directory, 'tank_scan_devices.csv', devs)
    return len(rows)


def add_hb(directory, project, result, label=None, iteration=None, step='hb', table=None):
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
    if table and table.get('rows'):
        # a measurement of the measure-layer entry: its rows go to the long table and the row is formed from them
        _entry_rows(directory, 'hb.csv', [row], table, key=[row['result']])
        return
    append(directory, 'hb.csv', [row])


def add_hb_dc_power(directory, result_file, value_mw, table=None):
    """The DC power of a failed HB point that was measured after its row was written (a tank scan of the state through
    the measure-layer entry, ``table``): the ``power_dc`` row of the scan becomes ``dc_power_mw`` of the row."""
    return update_row(directory, 'hb.csv', 'result', str(result_file), {'dc_power_mw': value_mw}, table)


def add_loopgain(directory, project, gain, f_hz=None, label=None, step='loopgain', slices=None):
    """``slices``: where the rows of the scan that measured the gain are in the long table ([[first, count]], kept in
    the gain record of the measure-layer entry): the row is formed from them."""
    if not gain:
        return
    row = dict(context(project, label, None, step, 'legacy'), f_hz=f_hz, gain_label=gain.get('gain_label'),
               gm_loop=gain.get('gm_loop'), gm_rp=gain.get('gm_rp'), z21_ohm=gain.get('z21_ohm'), n=gain.get('n'),
               margin=gain.get('margin'), rp_ohm=gain.get('rp_ohm'), valid=gain.get('valid'), **{'class': gain.get('class')},
               port=gain.get('port'), merged=gain.get('merged'), error=gain.get('error'), path=gain.get('path'),
               method=gain.get('method'))
    if slices:
        _entry_rows(directory, 'loopgain.csv', [row], None, slices=slices, key=[row.get('path')])
        return
    append(directory, 'loopgain.csv', [row])


def add_pvt(directory, project, rows, table_dir=None):
    """Rows of pvt_points.csv (one per PVT point). ``table_dir``: the evidence directory whose long table holds the
    measurements of the points (the HB of a point by its ``result``, its loop gain by its ``gain_record``, as the
    requests of hb.csv / loopgain.csv name them): a point measured through the measure-layer entry takes its numbers
    from those rows."""
    base = context(project, step='pvt')
    # code_aux: the aux code the point was netlisted with (the TT code table at its main code), not the project's value
    out = [dict(base, code_main=r.get('code'), code_aux=r['aux'] if r.get('aux') is not None else base.get('code_aux'),
                code_tail=r.get('tail'), **{k: v for k, v in r.items() if k not in ('code', 'aux', 'tail')}) for r in rows]
    if table_dir is not None and (Path(table_dir) / REQUESTS).is_file():
        try:
            return _pvt_from_table(directory, table_dir, out)
        except Exception:  # noqa: BLE001 - the pack never fails for its view: the rows as the flow recorded them
            pass
    return append(directory, 'pvt_points.csv', out)


def _pvt_from_table(directory, table_dir, contexts):
    from ..measure import results as R
    log = requests(table_dir)
    known = {q.get('key') for q in log if q.get('key')}
    table = R.read(Path(table_dir) / TABLE) if (Path(table_dir) / TABLE).is_file() else []
    done = []
    for context in contexts:
        context = _clean(context)
        # the rows of the loop gain first: a column is taken from the first row that has it
        refs = [str(context[k]) for k in ('gain_record', 'result') if context.get(k) and str(context[k]) in known]
        own = referenced(table_dir, refs, log, table) if refs else []
        row, taken = export_row('pvt_points.csv', context, own)
        done.append(row)
        if refs:
            same = Path(table_dir).resolve() == Path(directory).resolve()
            _log_request(directory, {'file': 'pvt_points.csv', 'time': context.get('time'), 'rows': [], 'select': None, 'key': None,
                                     'refs': refs, 'table_dir': None if same else str(table_dir), 'fill': False, 'taken': taken,
                                     'context': context})
    return append(directory, 'pvt_points.csv', done)


def add_cm(directory, project, table, label=None, path=None, facts=None):
    """``facts``: the design facts of the generated directory (measure.points.design_facts) when the table was measured
    through the measure-layer entry: the values of the table (per aux code: the estimated fundamental and the mode
    impedance at twice that frequency, read from the curves of the CM2F_AC test) go to the long table as rows of that
    test and the file is formed from them."""
    rows = []
    for r in (table or {}).get('rows') or []:
        pas = r.get('passive') or {}
        rows.append(dict(context(project, label, None, 'cm-test', 'cmtest'), aux=r.get('aux'), f0_est_hz=r.get('f0_est_hz'),
                         passive_z_ohm=pas.get('z_ohm'), passive_phase_deg=pas.get('phase_deg'),
                         row_json=r, table=path))
    if facts and rows:
        try:
            derived = cm_rows(project, table, facts, path)
            select = [({'aux': int(r['aux'])} if r.get('aux') is not None else None) for r in rows]
            _entry_rows(directory, 'cm.csv', rows, {'rows': derived, 'supply_roles': {}, 'fixtures': {}}, select=select)
            return
        except Exception:  # noqa: BLE001 - the rows as the flow recorded them
            pass
    append(directory, 'cm.csv', rows)


def cm_rows(project, table, facts, path=None):
    """Long-table rows of a CM table (cmtest.code_table) measured through the measure-layer entry: per aux code the
    estimated fundamental (``f0_est``) and the passive mode impedance at twice that frequency (``z2f_passive``,
    magnitude and phase; ``params.f_ref_hz``: the estimated fundamental), test CM2F_AC of the design."""
    from ..measure import results as R
    regs = project.get('registers') or {}
    main = (regs.get('main') or {}).get('value')
    par = project.get('parameters') or {}
    supplies = {k: float(v) for k, v in (facts.get('supplies') or {}).items()}
    mode = (table or {}).get('mode') or (table or {}).get('design_mode')
    out = []
    for r in (table or {}).get('rows') or []:
        state = {'main': main}
        if r.get('aux') is not None:
            state['aux'] = int(r['aux'])
        params = {'f_ref_hz': float(r['f0_est_hz'])} if isinstance(r.get('f0_est_hz'), (int, float)) else {}
        common = dict(design_id=facts.get('design_id'), block=facts.get('block'), structure=facts.get('structure'), pdk=facts.get('pdk'),
                      test='CM2F_AC', backend='spectre', view='schematic', fidelity='design', state=state, params=params,
                      process=facts.get('process'), temp_c=par.get('temp_c', facts.get('temp_c')), supplies=supplies,
                      attachment=path, time=time.strftime('%Y-%m-%dT%H:%M:%S%z'))
        pas = r.get('passive') or {}
        flat = {'f0_est_hz': r.get('f0_est_hz'), 'passive_z_ohm': pas.get('z_ohm'), 'passive_phase_deg': pas.get('phase_deg')}
        for name, value in flat.items():
            if value is None:
                continue
            # the mode qualifies the impedance; the estimated fundamental is of the design
            got, _rest = R.rows_from({name: value}, 'cm', qual={'mode': mode} if (mode and name != 'f0_est_hz') else None,
                                     kind='scalar', **common)
            out += got
    return out


# ------------------------------------------------------------------------------------------------- the long table
TABLE = 'results.csv'
REQUESTS = 'results.requests.jsonl'
# alias source of the vocabulary (measure.results.ALIASES) that names the columns of each file
ALIAS = {'hb.csv': 'hb_csv', 'tank_scan.csv': 'tankscan', 'tank_scan_modules.csv': 'tankscan_module',
         'tank_scan_devices.csv': 'tankscan_device', 'loopgain.csv': 'loopgain', 'cm.csv': 'cm', 'pvt_points.csv': 'pvt_points'}
# columns the alias table knows that are not a row of the measurement: the frequency a loop gain was evaluated at is
# a setting of its scan (params.f_eval_hz), and the tuning ranges of a PVT step are derived over its points by the flow
NOT_ROWS = {'loopgain.csv': ('f_hz',), 'pvt_points.csv': ('tt_tr_pct', 'band_tr_pct')}
_MODULE_COLUMNS = (('g', 'mod_g', 1.0), ('share', 'mod_share', 1e-2), ('q', 'mod_q', 1.0), ('c', 'mod_c', 1.0), ('l', 'mod_l', 1.0))


def table_columns(name):
    """{column of the pack file: {'metric', 'factor', 'qual', 'module'}}: the columns whose number is a row of the long
    table (value of the row = column value x factor).  ``module``: '' for a row of the whole circuit, a module word
    for a per-module column of tank_scan.csv, None where the row of the file names the module or device itself
    (tank_scan_modules.csv, tank_scan_devices.csv)."""
    from ..measure import results as R
    out = {}
    for column in FILES[name]:
        if column in NOT_ROWS.get(name, ()):
            continue
        found = R.canonical(column, ALIAS[name])
        if found is not None:
            out[column] = {'metric': found[0], 'factor': found[1], 'qual': dict(found[2] or {}),
                           'module': None if name in ('tank_scan_modules.csv', 'tank_scan_devices.csv') else ''}
    if name == 'tank_scan.csv':
        for category in CATEGORIES:
            for prefix, metric, factor in _MODULE_COLUMNS:
                out['%s_%s' % (prefix, category)] = {'metric': metric, 'factor': factor, 'qual': {}, 'module': R.module_name(category)}
    return out


def _pick(rows, metric, qual, module):
    for r in rows:
        if r.get('metric') != metric or r.get('value') is None or (r.get('module') or '') != (module or ''):
            continue
        have = r.get('qual') or {}
        if all(have.get(k) == v for k, v in qual.items()):
            return float(r['value'])
    return None


def _subset(have, want):
    return all((have or {}).get(k) == v for k, v in (want or {}).items())


def export_row(name, context, rows, fill=False):
    """One row of a pack file from the request of the flow (``context``: every column as the flow recorded it) and the
    long-table rows of its measurement: a column of ``table_columns`` the flow read a value for takes the value of
    its row in the table (``fill``: also a column the context leaves empty); a column without a row in the table, and
    every other column, stays as the request has it.  Returns (row, the columns taken from the table)."""
    from ..measure import results as R
    row, taken = dict(context), []
    for column, spec in table_columns(name).items():
        if context.get(column) in (None, '') and not fill:
            continue
        module, qual = spec['module'], spec['qual']
        if module is None:
            if name == 'tank_scan_devices.csv':
                module, qual = 'gm', dict(qual, device=context.get('device'))
            else:
                module = R.module_name(context.get('module'))
        value = _pick(rows, spec['metric'], qual, module)
        if value is not None:
            row[column] = value / spec['factor']
            taken.append(column)
    return row, taken


def table_add(directory, rows, supply_roles=None, fixtures=None):
    """Append rows of an entry result to <directory>/results.csv; returns [first row, count] of them in the table (the
    reference a request keeps), None without rows."""
    from ..measure import results as R
    rows = list(rows or [])
    if not rows:
        return None
    manifest = R.append(Path(directory) / TABLE, rows, supply_roles=supply_roles, fixtures=fixtures)
    total = int(manifest['table']['rows'])
    return [total - len(rows), len(rows)]


def table_of(out):
    """The rows of an entry result (``run_tests`` / ``scan``: 'rows', 'supply_roles', 'fixtures') as the ``table``
    argument of the add_* functions."""
    return {'rows': list(out.get('rows') or []), 'supply_roles': out.get('supply_roles') or {}, 'fixtures': out.get('fixtures') or {}}


def _log_request(directory, record):
    d = Path(directory)
    d.mkdir(parents=True, exist_ok=True)
    with open(d / REQUESTS, 'a', encoding='utf-8') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            f.write(json.dumps(record, separators=(',', ':'), default=str) + '\n')
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _clean(row):
    out = {}
    for k, v in row.items():
        if isinstance(v, float) and not math.isfinite(v):
            v = None
        out[k] = v
    return out


def _entry_rows(directory, name, contexts, table, select=None, key=None, refs=None, fill=False, slices=None):
    """Append the rows of one measurement of an entry to a pack file: the long-table rows go to results.csv (``table``:
    ``table_of`` of the entry result, or ``slices``: rows that are in the table already), every row of the file is
    ``export_row`` of its context and of the rows ``select`` picks for it, and the request is logged.

    contexts: the rows of the file as the flow recorded them; select: per context a state subset ({'main': 3}) that
    picks its rows among the rows of the measurement (None: all of them); key: per context the name other requests
    refer to it by (the result path); refs: per context the keys of requests whose rows belong to it as well."""
    directory = Path(directory)
    slices = list(slices or [])
    rows = []
    if table and table.get('rows'):
        ref = table_add(directory, table['rows'], table.get('supply_roles'), table.get('fixtures'))
        if ref:
            slices.append(ref)
        rows = list(table['rows'])
    elif slices:
        rows = read_slices(directory, slices)
    out = []
    for i, context in enumerate(contexts):
        context = _clean(context)
        want = (select or [None] * len(contexts))[i]
        own = [r for r in rows if want is None or _subset(r.get('state'), want)]
        linked = (refs or [None] * len(contexts))[i] or []
        if linked:
            own = own + referenced(directory, linked)
        row, taken = export_row(name, context, own, fill=fill)
        out.append(row)
        _log_request(directory, {'file': name, 'time': context.get('time'), 'rows': slices, 'select': want,
                                 'key': (key or [None] * len(contexts))[i], 'refs': linked, 'fill': bool(fill),
                                 'taken': taken, 'context': context})
    append(directory, name, out)
    return out


def requests(directory):
    path = Path(directory) / REQUESTS
    if not path.is_file():
        return []
    out = []
    with open(path, encoding='utf-8') as f:
        for line in f:
            if line.strip():
                out.append(json.loads(line))
    return out


def read_slices(directory, slices, table=None):
    """The long-table rows of [first, count] references."""
    from ..measure import results as R
    table = R.read(Path(directory) / TABLE) if table is None else table
    out = []
    for first, count in slices or []:
        out += table[int(first):int(first) + int(count)]
    return out


def referenced(directory, keys, log=None, table=None):
    """The long-table rows of the requests named by ``keys`` (their last request of that key)."""
    log = requests(directory) if log is None else log
    slices = []
    for key in keys:
        hit = next((q for q in reversed(log) if q.get('key') == key and not q.get('update')), None)
        if hit:
            slices += hit.get('rows') or []
    return read_slices(directory, slices, table) if slices else []


def export(directory, dest):
    """Form the pack files again from the long table and the request log of ``directory`` alone, into ``dest``: for a
    cell whose measurements all went through the entries these are the files of the pack.  Returns {file: rows}."""
    from ..measure import results as R
    directory, dest = Path(directory), Path(dest)
    log = requests(directory)
    table = R.read(directory / TABLE) if (directory / TABLE).is_file() else []
    updates = {}
    for q in log:
        if q.get('update'):
            updates.setdefault((q['file'], q['update']), []).append(q)
    done = {}
    for q in log:
        if q.get('update'):
            continue
        rows = read_slices(directory, q.get('rows'), table)
        want = q.get('select')
        own = [r for r in rows if want is None or _subset(r.get('state'), want)]
        if q.get('refs'):
            own += (referenced(q['table_dir'], q['refs']) if q.get('table_dir') else referenced(directory, q['refs'], log, table))
        context = dict(q['context'])
        for u in updates.get((q['file'], q.get('key')), []) if q.get('key') else []:
            context.update(u.get('context') or {})
            own += read_slices(directory, u.get('rows'), table)
        row, _taken = export_row(q['file'], context, own, fill=bool(q.get('fill')))
        done.setdefault(q['file'], []).append(row)
    for name, rows in done.items():
        append(dest, name, rows)
    return done


def update_row(directory, name, key_column, key, values, table=None):
    """Set columns of the row of a pack file that a later measurement completes (the DC power of a failed HB point,
    measured when a step asks for it): the last row whose ``key_column`` is ``key``.  ``table``: the entry result with
    the rows the values come from (appended to the long table; the columns of ``table_columns`` take their value
    there).  The update is logged, so ``export`` forms the same row.  Returns the columns written."""
    directory = Path(directory)
    path = directory / name
    slices, rows = [], []
    if table and table.get('rows'):
        ref = table_add(directory, table['rows'], table.get('supply_roles'), table.get('fixtures'))
        if ref:
            slices.append(ref)
        rows = list(table['rows'])
    context = _clean(values)
    row, _taken = export_row(name, context, rows)
    _log_request(directory, {'file': name, 'update': key, 'rows': slices, 'context': context})
    if not path.is_file():
        return []
    with open(path, 'r+', newline='', encoding='utf-8') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            data = list(csv.reader(f))
            if not data or key_column not in data[0]:
                return []
            head = data[0]
            at = next((i for i in range(len(data) - 1, 0, -1) if dict(zip(head, data[i])).get(key_column) == str(key)), None)
            if at is None:
                return []
            line = dict(zip(head, data[at]))
            line.update({k: _num(v) for k, v in row.items() if k in head})
            data[at] = [line.get(c, '') for c in head]
            f.seek(0)
            f.truncate()
            csv.writer(f).writerows(data)
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)
    return sorted(k for k in row if k in head)
