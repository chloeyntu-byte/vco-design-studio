"""Delivery package of a task: the contract between the console (`launch run`, the deliver
step) and the VCO delivery UI (site tool delivery_ui, an optional external reader:
`vco_delivery.load` and `vco_delivery.py check`).

    task/delivery/
      delivery.json         manifest, schema vco.delivery.v1 (data/schemas/vco.delivery.v1.schema.json)
      report.md             the flow report (stages.deliver) + the chain sections + missing items
      codes.csv             one row per adopted code: main, aux, f_hz, power_mw, pn_<offset>, fom_<offset> (positive),
                            gm_z21 (design phase), amp_diff_peak_v, step_hz, kvco_hz_per_lsb, result
      lut.json              code table: rows [{main, aux, f_hz, ...}], constraints, monotonicity, method
      netlist/              circuit.scs, tb.scs, models.scs, project/graph/binding/registers/manifest, MODELS.json,
                            tb_lut.scs (tb.scs with the frozen code table: set MAIN_CODE, the other codes and the
                            per-code bias follow; lut_testbench)
      schematic/receipt.json + native-receipt.json, MODEL_OVERRIDES.txt           (missing if not exported)
      testbench/receipt.json + tbgen spec / materialized receipt (library/cell/test, history, RDB)
      maestro/              run.json, results.json, delivery-summary.json (L-e), tb_differences.json
      maestro_compare.csv   Spectre netlist vs Maestro per code (missing if not run)
      evidence/             the design evidence pack (bank_tune, tank_scan*, tool_runs, ...)
      isf/                  ISF products (only with the isf option)
      decisions.jsonl, DECISIONS.md, steps.json
    plus the files of stages.deliver (project.json, circuit.scs, ..., evidence.json, flow-status.json, verification/).

Section keys follow the UI reader (a path string, an object with path/dir/receipt, or inline). Missing items are listed
in `missing` ({item, reason}; items named like the UI checklist), never left out silently. `read()` validates a
manifest; `export_ui()` / `open_ui()` call the site's delivery UI (headless export / GUI).
"""
from __future__ import annotations

import csv
import gzip
import json
import os
import shutil
import subprocess
from pathlib import Path

from ..kernel.common import ROOT, read_json, sha256, write_json

SCHEMA = 'vco.delivery.v1'
SCHEMA_FILE = ROOT / 'data' / 'schemas' / 'vco.delivery.v1.schema.json'
OFFSETS = (10000, 100000, 1000000, 10000000)
# items of `missing`: the UI checklist keys (codes, lut, schematic, testbench, maestro_compare, evidence, isf) + freeze,
# maestro (the RDB) and verify
ITEMS = ('codes', 'lut', 'freeze', 'schematic', 'testbench', 'maestro', 'maestro_compare', 'evidence', 'isf', 'verify')


# ------------------------------------------------------------------------------------------ code-table testbench
def lut_testbench(tb_text, project, entries, tail_map=None):
    """The generated testbench (one code, every other code and the bias fixed at that code's value) turned into the
    delivery Spectre testbench of the frozen code table: MAIN_CODE is set first, every other
    register code that follows it (the adopted LUT: aux; a tracking register; the tail table) and the per-code bias
    (bias_table, e.g. VDC) are expressions of MAIN_CODE (generator.table_expr / bias_expr), the same values the
    per-code netlists of the Spectre results and the Maestro corners use. tb.scs itself stays the generated file (its
    hash is in manifest.json). Returns (text, {parameter: expression})."""
    import re
    from ..kernel.common import format_number
    from ..kernel.generator import bias_expr, table_expr, _tracked_value
    regs = project.get('registers') or {}
    m = re.search(r'^parameters MAIN_CODE=(\d+)\s*$', tb_text, re.M)
    if not m or not entries:
        return None, {}
    main_default = int(m.group(1))
    mains = sorted({int(e['main']) for e in entries})
    exprs = {}
    for reg, conf in regs.items():
        if reg == 'main':
            continue
        values = {}
        for e in entries:
            code = e.get('code') or {}
            if code.get(reg) is not None:
                values[int(e['main'])] = int(code[reg])
            elif conf.get('track') == 'main':
                rr = {k: dict(v) for k, v in regs.items()}
                rr['main']['value'] = int(e['main'])
                values[int(e['main'])] = _tracked_value(rr, conf)
        if values:
            exprs[reg.upper() + '_CODE'] = (values, int(conf.get('value', 0)))
    if tail_map:
        exprs['TAIL_CODE'] = ({c: int(tail_map[str(c)]) for c in mains if str(c) in tail_map},
                              int(tail_map.get(str(main_default), 0)))
    out = {}
    lines = tb_text.split('\n')
    for name, (values, default) in exprs.items():
        out[name] = table_expr(values, 'MAIN_CODE', values.get(main_default, default))
    table = project.get('bias_table')
    if table:
        out[str(table['param']).upper()] = bias_expr(table, str(table.get('register', 'main')).upper() + '_CODE')
    new = []
    for ln in lines:
        if ln == m.group(0):
            continue
        if ln.startswith('parameters '):
            toks = ln.split()[1:]
            toks = [t.split('=', 1)[0] + '=' + out[t.split('=', 1)[0]] if t.split('=', 1)[0] in out else t for t in toks]
            ln = 'parameters ' + ' '.join(toks)
        new.append(ln)
    last_inc = max(i for i, ln in enumerate(new) if ln.startswith('include ') or ln.startswith('global '))
    head = ['// Delivery testbench with the frozen code table (VCO design system, delivery.lut_testbench):',
            '// set MAIN_CODE; %s follow it (adopted codes %s).' % (', '.join(sorted(out)) or 'nothing else', mains),
            '// The initial condition and the HB frequency guess stay those of the generated tb.scs.',
            'parameters MAIN_CODE=%d' % main_default]
    new[last_inc + 1:last_inc + 1] = head
    return '\n'.join(new), out


# ------------------------------------------------------------------------------------------ schema
def _type_ok(value, kind):
    kinds = kind if isinstance(kind, list) else [kind]
    for k in kinds:
        if (k == 'object' and isinstance(value, dict)) or (k == 'array' and isinstance(value, list)) \
                or (k == 'string' and isinstance(value, str)) or (k == 'boolean' and isinstance(value, bool)) \
                or (k == 'null' and value is None) or (k == 'integer' and isinstance(value, int) and not isinstance(value, bool)) \
                or (k == 'number' and isinstance(value, (int, float)) and not isinstance(value, bool)):
            return True
    return False


def validate(doc, schema=None, path='$'):
    """The Draft-07 subset the schema uses (type, required, properties, items, enum, const); returns a list of errors."""
    schema = schema if schema is not None else read_json(SCHEMA_FILE)
    errors = []
    if 'type' in schema and not _type_ok(doc, schema['type']):
        return ['%s: expected %s' % (path, schema['type'])]
    if 'const' in schema and doc != schema['const']:
        errors.append('%s: expected %r' % (path, schema['const']))
    if 'enum' in schema and doc not in schema['enum']:
        errors.append('%s: %r not in %s' % (path, doc, schema['enum']))
    if isinstance(doc, dict):
        for k in schema.get('required', []):
            if k not in doc:
                errors.append('%s: missing %s' % (path, k))
        for k, sub in (schema.get('properties') or {}).items():
            if k in doc:
                errors += validate(doc[k], sub, '%s.%s' % (path, k))
    if isinstance(doc, list) and 'items' in schema:
        for i, x in enumerate(doc):
            errors += validate(x, schema['items'], '%s[%d]' % (path, i))
    return errors


def read(path):
    """Read and check a delivery manifest (a delivery.json file or its directory)."""
    p = Path(path)
    p = p / 'delivery.json' if p.is_dir() else p
    doc = read_json(p)
    errors = validate(doc)
    if errors:
        raise ValueError('not a %s manifest (%s): %s' % (SCHEMA, p, '; '.join(errors[:10])))
    return doc


# ------------------------------------------------------------------------------------------ helpers
def _copy(src, dest):
    src, dest = Path(src), Path(dest)
    if not src.exists():
        return None
    dest.parent.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        shutil.copytree(str(src), str(dest))
    else:
        shutil.copy2(str(src), str(dest))
    return str(dest)


def _link_or_copy(src, dest):
    """Delivery copy of a large result file: a hard link to the chain's file (writers replace files atomically, so a later
    rewrite of the source never changes the package); a copy when the link is impossible (other file system, no support)."""
    src, dest = Path(src), Path(dest)
    if not src.exists():
        return None
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(str(src), str(dest))
        return str(dest)
    except OSError:
        return _copy(src, dest)


def _state(design_root):
    from ..autodesign.cellflow import _decode, read_state
    doc = read_state(design_root)
    return doc, _decode(doc['graph'])


def _brief(r):
    """One line per step record for the UI's step table."""
    o = r.get('output') or {}
    parts = []
    for k in ('chosen', 'spec_judgement', 'evaluation', 'constraints', 'reason', 'library', 'level', 'missing'):
        v = o.get(k)
        if isinstance(v, dict):
            v = {kk: vv for kk, vv in v.items() if isinstance(vv, (str, int, float, bool)) and kk in (
                'family', 'variant', 'verdict', 'status', 'center_hz', 'tr_pct', 'p_center_mw', 'pn_1m_worst', 'spec_pass')}
        if v not in (None, {}, []):
            parts.append('%s=%s' % (k, json.dumps(v, default=str)[:160]))
    if r.get('error'):
        parts.append('error=' + str((r['error'] or {}).get('message'))[:160])
    return '; '.join(parts)


def _step_summary(design_root):
    rows = []
    d = Path(design_root) / 'steps'
    for f in sorted(d.glob('*/step.json')) if d.is_dir() else []:
        r = read_json(f)
        rows.append({k: r.get(k) for k in ('n', 'step', 'executor', 'mode', 'status', 'verdict', 'diagnosis', 'elapsed_s',
                                            'solver_processes', 'hb_runs', 'next')} | {
            'superseded': bool(r.get('superseded')), 'decisions': len(r.get('decisions') or []), 'summary': _brief(r),
            'record': str(f)})
    return rows


def _decision_rows(design_root):
    """decisions.jsonl in the UI's fields (time, step, decision, evidence, reason, executor) + kind, n."""
    p = Path(design_root) / 'decisions.jsonl'
    rows = [json.loads(x) for x in p.read_text(encoding='utf-8').splitlines() if x.strip()] if p.is_file() else []
    return [{'time': x.get('at'), 'step': x.get('step'), 'n': x.get('n'), 'kind': x.get('kind'),
             'decision': x.get('decision') or ('mode %s -> %s' % (x.get('from'), x.get('to')) if x.get('kind') == 'mode' else None),
             'evidence': x.get('evidence') or [], 'reason': x.get('why'), 'executor': x.get('executor')} for x in rows]


def _design_gain(record):
    """Loop gain per main code measured in the design phase (evaluation.gain.per_code)."""
    g = ((record or {}).get('evaluation') or {}).get('gain') or {}
    out = {}
    for k, v in (g.get('per_code') or {}).items():
        val = v.get('gain') if isinstance(v, dict) else v
        try:
            out[int(str(k).lstrip('m'))] = float(val)
        except (TypeError, ValueError):
            continue
    return out


CODES_COLUMNS = (['f_hz', 'power_mw'] + ['pn_%d' % o for o in OFFSETS] + ['fom_%d' % o for o in OFFSETS] +
                 ['gm_z21', 'amp_diff_peak_v', 'step_hz', 'kvco_hz_per_lsb', 'power_supply_mw', 'result'])


def _codes_csv(path, registers, entries, record):
    """codes.csv in the UI's columns: registers (main, aux...), f_hz, power_mw (the CLI total), PN/FoM per offset (FoM
    positive), gm_z21 (loop gain of the design phase, at its evaluated codes), swing, step from the previous main code and
    Kvco per LSB, supply-only power (what Maestro's supply PDC compares with), the result.json."""
    gains = _design_gain(record)
    rows, prev = [], None
    for e in sorted(entries, key=lambda e: e['main']):
        r = read_json(e['result']) if e.get('result') else {}
        m = r.get('metrics') or {}
        sp = r.get('supply_power_mw') or {}
        step = (m['frequency_hz'] - prev[1]) if prev and m.get('frequency_hz') is not None and prev[1] is not None else None
        row = {k: e['code'].get(k) for k in registers}
        row.update(f_hz=m.get('frequency_hz'), power_mw=m.get('power_mw'), gm_z21=gains.get(int(e['main'])),
                   amp_diff_peak_v=m.get('amplitude_diff_peak_v'), step_hz=step,
                   kvco_hz_per_lsb=(step / (e['main'] - prev[0])) if step is not None else None,
                   # supply sources: VDD_SRC / VDDB_SRC of the CLI netlist, VDD / VDDB of a measure-entry result
                   power_supply_mw=sum(v for k, v in sp.items() if k.startswith(('VDD_SRC', 'VDDB_SRC')) or k in ('VDD', 'VDDB')) if sp else None,
                   result=e.get('result'))
        for o in OFFSETS:
            row['pn_%d' % o] = m.get('pn_%d_dbc_hz' % o)
            row['fom_%d' % o] = m.get('fom_%d_db' % o)
        rows.append(row)
        prev = (e['main'], m.get('frequency_hz'))
    with open(path, 'w', newline='') as f:
        w = csv.writer(f)
        w.writerow(list(registers) + CODES_COLUMNS)
        for row in rows:
            w.writerow([row.get(k) for k in list(registers) + CODES_COLUMNS])
    return rows


def _report_sections(data, missing, steps=()):
    L = []
    if data.get('passive_model'):
        L += ['', '## Passive model of the pre-simulation', '', '- ' + data['passive_model']['note']]
    L += ['', '## Design system chain (launch run)', '']
    d = data.get('design') or {}
    L += ['- Structure: %s/%s on %s; candidate `%s`; frozen: %s' % (d.get('family'), d.get('variant'), d.get('pdk'),
                                                                  data.get('candidate'), d.get('frozen')),
          '- Spec verdict: %s' % ((data.get('spec_judgement') or {}).get('verdict')),
          '- Supply: %s V (%s)' % ((d.get('parameters') or {}).get('vdd'),
                                   'fixed by the spec' if (data.get('supply') or {}).get('mode') == 'fixed' else 'selected by the design')]
    if data.get('diagnosis'):
        L += ['- Cell diagnosis (`diagnosis.json`): %s' % data['diagnosis'].get('summary')]
    lut = data.get('lut') or {}
    if lut:
        c = lut.get('constraints') or {}
        L += ['- Code table: %d entries, method: %s; spec_pass %s; violations %s; max step %s Hz; main-code frequency '
              'nonmonotonic %s' % (len(lut.get('entries') or []), lut.get('method'), c.get('spec_pass'), c.get('violations'),
                                    c.get('max_step_hz'), c.get('main_frequency_nonmonotonic'))]
    L += ['', '| Step | Executor | Status | Verdict | Elapsed s | Solver processes |', '|---|---|---|---|---|---|']
    for s in steps:
        if not s.get('superseded'):
            L.append('| %s %s | %s | %s | %s | %s | %s |' % (s.get('n'), s.get('step'), s.get('executor'), s.get('status'),
                                                            s.get('verdict'), s.get('elapsed_s'), s.get('solver_processes')))
    sch = data.get('schematic') or {}
    L += ['', '## Schematic, testbench, Maestro', '',
          '- Schematic: %s %s' % (sch.get('status'), ('%s/%s' % (sch.get('library'), sch.get('cell'))) if sch.get('library') else '')]
    if sch.get('model_overrides'):
        L.append('- MODEL_OVERRIDES: ' + sch['model_overrides'].strip().replace('\n', '; '))
    tb = data.get('testbench') or {}
    L.append('- Testbench: %s %s' % (tb.get('status'), ('%s/%s/%s test %s (%s)' % (tb.get('library'), tb.get('cell'), tb.get('view'),
                                                                                  tb.get('test'), tb.get('level'))) if tb.get('library') else ''))
    ma = data.get('maestro') or {}
    L.append('- Maestro: %s history %s, RDB %s' % (ma.get('status'), ma.get('history'), ma.get('rdb')))
    sm = (ma.get('summary') or {})
    if sm.get('summary'):
        x = sm['summary']
        L.append('- Delivery testbench summary (tbgen %s): %s codes, %s-%s GHz, TR %s %%, monotonic %s, max step %s MHz, P max %s mW'
                 % (ma.get('level'), x.get('codes'), _g(x.get('f_lo_hz'), 1e9), _g(x.get('f_hi_hz'), 1e9), _g(x.get('tuning_range_pct')),
                    x.get('monotonic'), _g(x.get('max_step_hz'), 1e6), _g(x.get('p_max_w'), 1e-3)))
        for r in sm.get('pushing') or []:
            L.append('  - pushing at main %s: %s MHz/V' % (r.get('main'), _g(r.get('pushing_mhz_per_v'))))
        for r in sm.get('drift') or []:
            L.append('  - temperature drift at main %s: %s ppm/C' % (r.get('main'), _g(r.get('drift_ppm_per_c'))))
        if sm.get('issues'):
            L.append('  - tbgen issues: ' + '; '.join(map(str, sm['issues'])))
    cmpd = data.get('maestro_compare') or {}
    if cmpd.get('rows'):
        L += ['', 'Spectre netlist vs Maestro, `maestro_compare.csv` (tolerances %s): %s' % (cmpd.get('tolerances'), cmpd.get('verdict')), '',
              '| Code | f Spectre GHz | f Maestro GHz | df ppm | P Spectre total / supply mW | P Maestro mW | dP supply % | PN deltas dB | Over |',
              '|---|---|---|---|---|---|---|---|---|']
        for r in cmpd['rows']:
            deltas = ', '.join('%s:%s' % (k.split('_')[1], None if r.get(k) is None else round(r[k], 2)) for k in r
                               if k.startswith('pn_') and k.endswith('_delta_db'))
            L.append('| %s | %s | %s | %s | %s / %s | %s | %s | %s | %s |' % (
                json.dumps(r.get('code'), sort_keys=True), _g(r.get('f_spectre_hz'), 1e9), _g(r.get('f_maestro_hz'), 1e9),
                _g(r.get('df_ppm')), _g(r.get('p_spectre_total_mw')), _g(r.get('p_spectre_supply_mw')), _g(r.get('p_maestro_mw')),
                _g(r.get('dp_supply_pct')), deltas, ' '.join(r.get('over_tolerance') or []) or '-'))
        if any('f_spectre_native_models_hz' in r for r in cmpd['rows']):
            L += ['', 'Model check (Spectre CLI with the native schematic device models, MODEL_OVERRIDES): ', '',
                  '| Code | model effect df ppm | model effect dP supply % | Maestro vs native-model CLI df ppm | dP supply % |', '|---|---|---|---|---|']
            for r in cmpd['rows']:
                if 'f_spectre_native_models_hz' in r:
                    L.append('| %s | %s | %s | %s | %s |' % (json.dumps(r.get('code'), sort_keys=True), _g(r.get('model_effect_f_ppm')),
                             _g(r.get('model_effect_p_supply_pct')), _g(r.get('df_ppm_vs_native_models')), _g(r.get('dp_supply_pct_vs_native_models'))))
        notes = sorted({r.get('notes') for r in cmpd['rows'] if r.get('notes')})
        if notes:
            L += [''] + ['- ' + n for n in notes]
        for a in cmpd.get('attribution') or []:
            L.append('- deviation at %s (%s): %s' % (json.dumps(a['code'], sort_keys=True), ', '.join(a['over_tolerance']), a['cause']))
        if cmpd.get('tb_differences'):
            L += ['', 'Testbench differences (CLI netlist testbench vs delivery testbench):', '', '| Item | Spectre CLI | Maestro | Effect |', '|---|---|---|---|']
            for t in cmpd['tb_differences']:
                L.append('| %s | %s | %s | %s |' % tuple(str(t.get(k) or '').replace('|', '/')[:240] for k in ('item', 'spectre', 'maestro', 'effect')))
    layout = data.get('layout_estimate')
    if layout:
        L += ['', '## After layout (estimate)', '',
              'The design was judged on the band the layout will leave (%s%s); every table of this package is measured before layout.' % (
                  layout.get('source'), ': `%s`' % layout['file']['path'] if layout.get('file') else ', from the switch sizes: an order of magnitude')]
        for name, b in ((n, layout.get(n)) for n in ('typical', 'guaranteed')):
            if b:
                L.append('- %s band: %s to %s GHz, TR %s %% (before layout: %s to %s GHz, TR %s %%)' % (
                    name, *(_g(x.get(k), s) for x in (b, b['pre_layout']) for k, s in (('f_lo_hz', 1e9), ('f_hi_hz', 1e9), ('tr_pct', 1)))))
        L += ['- ' + n for n in layout.get('notes') or ()]
    pv = (data.get('verify') or {}).get('pvt') or {}
    if pv:
        j = pv.get('judgement') or {}
        h1, b = j.get('h1') or {}, j.get('band') or {}
        L += ['', '## Full PVT grid (verify step, `verification/`)', '',
              '- %d points, main codes %s; verdict %s (acceptance: H1 loop gain, start-up at H1 and the guaranteed band; the rest is data)'
              % (pv.get('points') or 0, pv.get('codes'), pv.get('verdict')),
              '- H1 %s code %s: loop gain %s (>= %s): %s; lowest over the measured codes at that condition %s; measured by: %s'
              % (h1.get('condition'), h1.get('code'), _g(h1.get('gain')), h1.get('gain_min'), h1.get('pass'), _g(h1.get('gain_min_over_codes')),
                 h1.get('gain_method') or 'loopgain two-step (DC operating point + AC), at the HB frequency, at the Re Z21 peak '
                                          'of its sweep when the point does not oscillate'),
              *(['- Start-up at H1, code %s (transient): %s, %s GHz, %s V' % (
                  j['start'].get('code'), {True: 'oscillates', False: 'does not oscillate'}.get(j['start'].get('pass'), 'not measured'),
                  _g(j['start'].get('frequency_hz'), 1e9), _g(j['start'].get('amplitude_v')))] if j.get('start') else []),
              '- Guaranteed band [%s, %s] = [%s, %s] GHz, center %s GHz, TR %s %% (spec %s %%): %s'
              % (b.get('f_lo_condition'), b.get('f_hi_condition'), _g(b.get('f_lo_hz'), 1e9), _g(b.get('f_hi_hz'), 1e9),
                 _g(b.get('center_hz'), 1e9), _g(b.get('tr_pct')), b.get('tr_spec_pct'), b.get('pass')), '',
              '| Main | f min GHz (at) | f max GHz (at) | gain min (at) | P max mW (at) | swing max V (at) | PN@1M worst (at) | FoM@1M worst (at) |',
              '|---|---|---|---|---|---|---|---|']
        for c in pv.get('code_summary') or []:
            L.append('| %s | %s (%s) | %s (%s) | %s (%s) | %s (%s) | %s (%s) | %s (%s) | %s (%s) |' % (
                c.get('main'), _g(c.get('f_min_hz'), 1e9), c.get('f_min_hz_at'), _g(c.get('f_max_hz'), 1e9), c.get('f_max_hz_at'),
                _g(c.get('gain_min')), c.get('gain_min_at'), _g(c.get('power_max_mw')), c.get('power_max_mw_at'),
                _g(c.get('swing_max_v')), c.get('swing_max_v_at'), _g(c.get('pn_1000000_dbc_hz_worst')), c.get('pn_1000000_dbc_hz_worst_at'),
                _g(c.get('fom_1000000_db_worst')), c.get('fom_1000000_db_worst_at')))
    L += ['', '## Missing items (delivery.json `missing`)', ''] + (['- %s: %s' % (m['item'], m['reason']) for m in missing] or ['- none'])
    return L


def _g(v, scale=1.0):
    return None if not isinstance(v, (int, float)) else round(v / scale, 4)


# ------------------------------------------------------------------------------------------ build
def _gain_min(g):
    try:
        from ..autodesign.autosize import _valid_loop
        return _valid_loop(g)
    except Exception:  # noqa: BLE001
        return None


def _verdict(record, tk, cs, frozen):
    ev = record.get('evaluation') or {}
    return {'status': record.get('status'), 'checks': ev.get('checks'),
            'values': {k: ev.get(k) for k in ('center_hz', 'tr_pct', 'p_center_mw', 'p_max_mw', 'pn_1m_worst', 'fom_1m_worst',
                                              'fom_score_worst') if ev.get(k) is not None},
            'swing': ev.get('swing'), 'gain': _gain_min(ev.get('gain')),
            'spec_judgement': (tk.get('spec_judgement') or {}).get('verdict'),
            'code_table': (cs.get('lut') or {}).get('verdict'), 'code_table_constraints': (cs.get('lut') or {}).get('constraints'),
            'freeze': 'frozen' if frozen else (cs.get('freeze') or {}).get('verdict'),
            'freeze_reason': None if frozen else (cs.get('freeze') or {}).get('reason'),
            'maestro_compare': (cs.get('comparison') or {}).get('verdict'),
            'pvt': ((cs.get('verify_pvt') or {}).get('judgement') or {}).get('pass'),
            'scope': 'design phase: lookup research acceptance on three codes; delivery: the adopted code table on every main code'}


def build(task, flow=None, isf=False, output=None):
    """Write the delivery package of a task on the A-G chain (the deliver step). Uses stages.deliver for the flow
    package (evidence hashes, report, verification), then adds the chain items in the UI's conventions. Returns a
    summary."""
    from . import stages
    root = Path(task).resolve()
    design_root = Path(flow.root) if flow is not None else root / 'design'
    if flow is not None:
        st = flow.st
    else:
        _, st = _state(design_root)
    tk = st.get('task') or {}
    cs = tk.get('chain_state') or {}
    record = st.get('record') or {}
    workdir = Path(flow.workdir) if flow is not None else design_root / 'work'
    frozen = (root / 'freeze.json').is_file()
    dest = Path(output).resolve() if output else root / 'delivery'
    base = stages.deliver(root, provisional=not frozen, output=dest, candidate=None if frozen else cs.get('candidate'))
    data = read_json(dest / 'delivery.json')
    missing = []
    # stages.deliver's control-state list and verified results keep their content under names that do not collide with
    # the UI's sections (codes -> codes.csv, evidence -> evidence/)
    data['control_states'] = data.pop('codes', [])
    data['verified_results'] = data.pop('evidence', [])
    cdir = Path(cs.get('candidate_dir') or data.get('source_directory'))
    project = read_json(cdir / 'project.json')
    registers = list(project['registers'])
    manifest = read_json(cdir / 'manifest.json')
    # tail-resistor array (docs/RULES.md Tail resistor array): one tail code per main code, a column of the code table
    from ..kernel import tailres
    tail = tailres.summary(project)
    if tail:
        data['tail_r'] = tail
    from ..autodesign import layout_estimate
    layout = layout_estimate.summary(record.get('evaluation'))
    if layout:
        data['layout_estimate'] = layout
    # netlist package
    nd = dest / 'netlist'
    nd.mkdir()
    for name in ('circuit.scs', 'tb.scs', 'models.scs', 'project.json', 'graph.json', 'binding.json', 'registers.json', 'manifest.json'):
        _copy(cdir / name, nd / name)
    lut_entries = (cs.get('lut') or {}).get('entries') or []
    tb_lut, tb_lut_vars = lut_testbench((cdir / 'tb.scs').read_text(), project, lut_entries, (tail or {}).get('code_map'))
    if tb_lut:
        (nd / 'tb_lut.scs').write_text(tb_lut)
    write_json(nd / 'MODELS.json', {'model_files': manifest.get('model_files', {}), 'note': 'model files are referenced by path '
                                    'and sha256, not redistributed'})
    data['netlist'] = {'dir': 'netlist', 'files': sorted(p.name for p in nd.iterdir()),
                       'physical_identity': manifest.get('physical_identity'), 'graph_hash': manifest.get('graph_hash'),
                       'lut_testbench': ({'file': 'tb_lut.scs', 'follow_main_code': tb_lut_vars} if tb_lut else None)}
    # code table
    lut = cs.get('lut') or {}
    entries = lut.get('entries') or []
    if entries:
        if tail:
            entries = [dict(e, code=dict(e.get('code') or {}, tail=tail['code_map'].get(str(e['main'])))) for e in entries]
            registers = registers + ['tail']
        rows = _codes_csv(dest / 'codes.csv', registers, entries, record)
        write_json(dest / 'lut.json', {
            'schema': 'vco.lut.v1', 'registers': {k: (project['registers'][k].get('bits') if k in project['registers'] else (tail or {}).get('bits', tailres.BITS))
                                                  for k in registers},
            **({'tail_r': tail} if tail else {}),
            'rows': [{k: r.get(k) for k in registers + ['f_hz', 'power_mw', 'step_hz', 'result']} for r in rows],
            'entries': entries, 'constraints': lut.get('constraints'), 'method': lut.get('method'), 'verdict': lut.get('verdict'),
            'joint': lut.get('joint'), 'adopted_file': cs.get('adopted_file'),
            'source': '%s (%s)' % (lut.get('method'), lut.get('verdict'))})
        data['lut'] = {'path': 'lut.json', 'rows': len(entries), 'constraints': lut.get('constraints'), 'method': lut.get('method'),
                       'verdict': lut.get('verdict')}
        data['codes'] = {'path': 'codes.csv', 'rows': len(entries), 'columns': registers + CODES_COLUMNS,
                         'source': 'adopted code table (calibrate step); fom positive; gm_z21 from the design phase at its codes'}
    else:
        reason = 'no adopted code table (calibrate step: %s)' % ((cs.get('calibrate') or {}).get('verdict'))
        missing += [{'item': 'lut', 'reason': reason}, {'item': 'codes', 'reason': reason}]
        data['codes'] = {'path': 'codes.csv', 'source': 'stages.deliver (measured codes of the candidate, flow columns)'}
        data['lut'] = {'path': 'lut.json'}
    if not frozen:
        missing.append({'item': 'freeze', 'reason': 'not frozen (freeze step: %s; %s)' % ((cs.get('freeze') or {}).get('verdict'),
                                                                                       ((cs.get('freeze') or {}).get('reason') or '')[:300])})
    # schematic
    sr = cs.get('schematic_receipt')
    if sr:
        sd = dest / 'schematic'
        sd.mkdir()
        if Path(sr['receipt']).is_file():
            from ..kernel import receiptio
            # the copy leaves the export folder: its paths are written absolute (as recorded)
            (sd / 'native-receipt.json').write_text(json.dumps(receiptio.load(sr['receipt']), indent=2) + '\n')
        if sr.get('model_overrides'):
            (sd / 'MODEL_OVERRIDES.txt').write_text(sr['model_overrides'])
        rec = dict({k: sr.get(k) for k in ('library', 'cell', 'library_path', 'workspace', 'open_command', 'netlist_verification',
                                           'readback', 'check_markers', 'packaging', 'equivalence', 'hierarchy', 'model_overrides',
                                           'warnings')}, status='verified', native_receipt='schematic/native-receipt.json')
        write_json(sd / 'receipt.json', rec)
        data['schematic'] = dict(rec, receipt='schematic/receipt.json')
    else:
        v = (cs.get('schematic') or {}).get('verdict')
        data['schematic'] = {'status': v or 'not_run', 'reason': ((cs.get('schematic') or {}).get('output') or {}).get('note')}
        missing.append({'item': 'schematic', 'reason': 'native schematic not exported (schematic step: %s)' % (v or 'not run')})
    # testbench (with the Maestro history/RDB), comparison
    tr, mr = cs.get('tb_receipt'), cs.get('maestro_receipt')
    if tr:
        td = dest / 'testbench'
        td.mkdir()
        _copy(tr['spec'], td / 'tbgen-spec.json')
        _copy(tr['prepared'], td / 'tbgen-prepared.json')
        rec = dict({k: tr.get(k) for k in ('level', 'library', 'cell', 'view', 'test', 'dut', 'offsets_hz', 'outputs', 'note',
                                           'workspace', 'delivery_plan')}, status='prepared',
                   corners={k: v['code'] for k, v in (tr.get('corners') or {}).items()},
                   spec='testbench/tbgen-spec.json', prepared='testbench/tbgen-prepared.json')
        if mr:
            rec.update(status='run', history=mr.get('history'), rdb=mr.get('rdb'), points=mr.get('points'),
                       run='maestro/run.json', results='maestro/results.json')
        write_json(td / 'receipt.json', rec)
        data['testbench'] = dict(rec, receipt='testbench/receipt.json')
    else:
        v = (cs.get('tb') or {}).get('verdict')
        data['testbench'] = {'status': v or 'not_run'}
        missing.append({'item': 'testbench', 'reason': 'delivery testbench not prepared (tb step: %s)' % (v or 'not run')})
    if mr:
        md = dest / 'maestro'
        md.mkdir()
        _link_or_copy(mr['run'], md / 'run.json')
        _link_or_copy(mr['results'], md / 'results.json')
        if mr.get('delivery_summary'):
            _link_or_copy(mr['delivery_summary'], md / 'delivery-summary.json')
        gaps = (mr.get('coverage') or {}).get('missing_points') or []
        data['maestro'] = dict({k: v for k, v in mr.items() if k not in ('run', 'results', 'delivery_summary')},
                               status='partial' if gaps else 'completed',
                               run='maestro/run.json', results='maestro/results.json',
                               delivery_summary='maestro/delivery-summary.json' if mr.get('delivery_summary') else None)
        if gaps:
            # the comparison had every CODE point; PUSH/TEMP delivery-measurement points without a result
            missing.append({'item': 'maestro', 'reason': 'Maestro PUSH/TEMP points without a result: %s'
                            % ', '.join('%s (%s)' % (g.get('corner'), '; '.join(map(str, g.get('issues') or []))) for g in gaps)[:600]})
    else:
        v = (cs.get('maestro') or {}).get('verdict')
        data['maestro'] = {'status': v or 'not_run'}
        missing.append({'item': 'maestro', 'reason': 'Maestro RDB not produced (maestro step: %s)' % (v or 'not run')})
    cmpd = cs.get('comparison')
    if cmpd:
        _copy(cmpd['file'], dest / 'maestro_compare.csv')
        (dest / 'maestro').mkdir(exist_ok=True)
        write_json(dest / 'maestro' / 'tb_differences.json', cmpd.get('tb_differences') or [])
        data['maestro_compare'] = {'path': 'maestro_compare.csv', 'verdict': cmpd.get('verdict'), 'tolerances': cmpd.get('tolerances'),
                                   'rows': cmpd.get('rows'), 'attribution': cmpd.get('attribution'),
                                   'tb_differences': cmpd.get('tb_differences'), 'model_check': cmpd.get('model_check')}
    else:
        data['maestro_compare'] = {'status': 'not_run'}
        missing.append({'item': 'maestro_compare', 'reason': 'no Spectre-Maestro comparison (needs the Maestro run)'})
    # evidence pack
    ev = workdir / 'evidence'
    if ev.is_dir() and any(ev.glob('*.csv')):
        _copy(ev, dest / 'evidence')
        data['evidence'] = {'dir': 'evidence', 'files': sorted(p.name for p in (dest / 'evidence').iterdir()),
                            'notes': {'source': 'design evidence pack of the cell (%s)' % ev}}
    else:
        data['evidence'] = {'dir': 'evidence', 'files': []}
        missing.append({'item': 'evidence', 'reason': 'no design evidence pack (%s)' % ev})
    # ISF (optional)
    isf_dir = root / 'isf'
    if isf:
        data['isf'] = {'included': True, 'dir': 'isf'}
        if isf_dir.is_dir():
            _copy(isf_dir, dest / 'isf')
        else:
            missing.append({'item': 'isf', 'reason': 'ISF products requested but %s does not exist' % isf_dir})
    else:
        data['isf'] = {'included': False, 'reason': 'not requested (deliver option isf)'}
    # verification: the full PVT grid of the verify step (judged by the acceptance rule, the rest data); Monte Carlo and
    # post-layout are not qualified in this stage (docs/RULES.md), listed as later stages, not as missing
    stages_status = {s: (data.get('verification') or {}).get(s, {}).get('status') for s in ('pvt', 'mc', 'postsim')}
    vp = cs.get('verify_pvt') or {}
    pvt = None
    if vp.get('summary') and Path(vp['summary']).is_file():
        pvt = read_json(vp['summary'])
    if pvt and pvt.get('schema') == 'vco.verification.pvt.v2':
        vd = dest / 'verification'
        vd.mkdir(exist_ok=True)
        files = {}
        for k, f in (pvt.get('files') or {}).items():
            if f and Path(f).is_file():
                _copy(f, vd / Path(f).name)
                files[k] = 'verification/' + Path(f).name
        j = pvt.get('judgement') or {}
        data['verify'] = {'status': 'done', 'stages': stages_status, 'pvt': {
            'verdict': (cs.get('verify') or {}).get('verdict'), 'judgement': j, 'files': files,
            'summary': 'verification/pvt.json', 'code_summary': pvt.get('code_summary'),
            'points': len(pvt.get('points') or []), 'codes': sorted({int(r['code']['main']) for r in pvt.get('points') or []}),
            'provisional': pvt.get('provisional'), 'solver': pvt.get('solver_processes')},
            'later': {'mc': 'not qualified in this stage (interface launch verify --stage mc)',
                      'postsim': 'not qualified in this stage (interface launch verify --stage postsim)'}}
        if not j.get('applicable'):
            missing.append({'item': 'verify', 'reason': 'PVT grid without the judged H1 / band points'})
    else:
        v = (cs.get('verify') or {}).get('verdict')
        data['verify'] = {'status': v if v in ('skipped', 'failed', 'blocked') else 'not_run', 'stages': stages_status,
                          'note': 'full PVT grid not run (verify step: %s)' % ((cs.get('verify') or {}).get('verdict') or 'not run')}
        missing.append({'item': 'verify', 'reason': 'full PVT grid not run (verify step: %s)' % ((cs.get('verify') or {}).get('verdict') or 'not run')})
    # decisions and steps
    decisions = _decision_rows(design_root)
    (dest / 'decisions.jsonl').write_text(''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in decisions), encoding='utf-8')
    _copy(root / 'DECISIONS.md', dest / 'DECISIONS.md')
    steps = _step_summary(design_root)
    write_json(dest / 'steps.json', steps)
    data['steps'] = {'path': 'steps.json', 'count': len(steps)}
    data['decisions'] = {'path': 'decisions.jsonl', 'count': len(decisions),
                         'agent_decisions': [x for x in decisions if x.get('kind') == 'decision']}
    # identity, spec, verdict
    data['schema'] = SCHEMA
    data['design'] = {'family': project.get('family'), 'variant': project.get('variant'), 'pdk': (tk.get('spec') or {}).get('pdk'),
                      'parameters': project.get('parameters'), 'registers': project.get('registers'),
                      'bias_table': project.get('bias_table'), 'summary': record.get('design_summary'), 'frozen': frozen,
                      'freeze_hash': sha256(root / 'freeze.json') if frozen else None,
                      'physical_identity': manifest.get('physical_identity'), 'graph_hash': manifest.get('graph_hash'),
                      'cell_status': record.get('status'), 'chosen_project': tk.get('chosen_project'), 'candidate': cs.get('candidate')}
    if manifest.get('passive_model'):
        from ..kernel.passive_model import report_line
        pmod = manifest['passive_model']
        data['passive_model'] = {'sha256': pmod.get('sha256'), 'note': report_line(pmod),
                                 'kinds': {m: e.get('kind') for m, e in (pmod.get('magnets') or {}).items()}}
    data['verdict'] = _verdict(record, tk, cs, frozen)
    data['spec_judgement'] = tk.get('spec_judgement')
    from ..autodesign.gainmodel import spec_supply, bank_logic_record
    data['supply'] = dict(spec_supply(tk.get('spec'), tk.get('spec_warnings') or ()),
                          design_vdd_v=(project.get('parameters') or {}).get('vdd'), cell=record.get('vdd'),
                          bank_logic=bank_logic_record(project))
    data['pdk_check'] = {k: (tk.get('pdk_check') or {}).get(k) for k in ('verdict', 'models', 'missing', 'warnings', 'native')}
    data['chain'] = {k: (cs.get(k) or {}).get('verdict') for k in ('pdk', 'regress', 'calibrate', 'converge', 'freeze', 'schematic', 'tb', 'maestro')}
    # the cell's failure diagnosis travels with a design that did not pass
    if (workdir / 'diagnosis.json').is_file() and record.get('status') != 'pass':
        _copy(workdir / 'diagnosis.json', dest / 'diagnosis.json')
        dg = read_json(dest / 'diagnosis.json')
        data['diagnosis'] = {'path': 'diagnosis.json', 'primary': dg.get('primary'), 'classes': dg.get('classes'),
                             'summary': dg.get('summary')}
    data['missing'] = missing
    data['report'] = 'report.md'
    data['ui'] = {'reads': ['delivery.json', 'codes.csv', 'lut.json', 'maestro_compare.csv', 'testbench/receipt.json',
                            'maestro/run.json', 'evidence/'], 'rdb': (data.get('maestro') or {}).get('rdb'),
                  'attach': 'maestro/run.json' if mr else None}
    with open(dest / 'report.md', 'a', encoding='utf-8') as f:
        f.write('\n'.join(_report_sections(data, missing, steps)) + '\n')
    data['files'] = {str(p.relative_to(dest)): sha256(p) for p in sorted(dest.rglob('*')) if p.is_file() and p.name != 'delivery.json'}
    from ..kernel.packs import record_provenance
    data = record_provenance(data, project.get('family'))
    errors = validate(data)
    if errors:
        raise ValueError('delivery manifest does not match %s: %s' % (SCHEMA_FILE, '; '.join(errors[:10])))
    write_json(dest / 'delivery.json', data)
    return {'output': str(dest), 'manifest': str(dest / 'delivery.json'), 'provisional': data.get('provisional'),
            'qualification': data.get('qualification'), 'missing': missing, 'files': len(data['files']),
            'base': {k: base.get(k) for k in ('status', 'provisional', 'qualification')}}


# ------------------------------------------------------------------------------------------ UI
def _ui_conf():
    from ..kernel import site
    s = site.load()
    conf = s.get('delivery_ui') if isinstance(s.get('delivery_ui'), dict) else {}
    tool = (s.get('tools') or {}).get('delivery_ui')
    if tool and not Path(str(tool)).is_absolute():
        tool = site.resolve(tool)
    return conf, (str(tool) if tool else None)


def ui_command(delivery_dir, kind='open', out=None, rdb=None):
    """The site's delivery UI command (site `delivery_ui`: `open` / `export` argument lists with {tool} {delivery}
    {out} {rdb}, `export_rdb` appended when an RDB/run is given; `tools.delivery_ui` is the UI checkout), or None."""
    conf, tool = _ui_conf()
    args = conf.get(kind)
    if not args or (tool is None and any('{tool}' in str(a) for a in args)):
        return None
    sub = {'{tool}': tool or '', '{delivery}': str(delivery_dir), '{out}': str(out or ''), '{rdb}': str(rdb or '')}

    def fill(a):
        a = str(a)
        for k, v in sub.items():
            a = a.replace(k, v)
        return a
    cmd = [fill(a) for a in args]
    if kind == 'export' and rdb and conf.get('export_rdb'):
        cmd += [fill(a) for a in conf['export_rdb']]
    return cmd


HINT = ('the delivery UI is not configured: config/site.json "tools": {"delivery_ui": <checkout>} and "delivery_ui": '
        '{"open": [...], "export": [...], "export_rdb": [...]}')


def export_ui(delivery_dir, out=None, rdb=None):
    """Headless export of the delivery UI (HTML report, PNG, CSV, export.json) next to the package. Exit 0: complete
    package, 3: report written with missing items; anything else is a failure (recorded, never fatal for the package)."""
    d = Path(delivery_dir).resolve()
    out = Path(out).resolve() if out else d.with_name(d.name + '-export')
    cmd = ui_command(d, 'export', out, rdb)
    if not cmd:
        return {'status': 'not_configured', 'message': HINT}
    conf, _ = _ui_conf()
    log = out.with_name(out.name + '.log')
    try:
        with open(log, 'w') as fh:
            p = subprocess.run(cmd, stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, timeout=float(conf.get('timeout_s', 600)))
        rc = p.returncode
    except subprocess.TimeoutExpired:
        rc = None
    summary = None
    if (out / 'export.json').is_file():
        try:
            e = read_json(out / 'export.json')
            summary = {k: e.get(k) for k in ('schema', 'missing', 'compare_status', 'code_summary', 'report', 'index') if k in e}
        except (OSError, ValueError):
            summary = None
    status = {0: 'exported', 3: 'exported_with_missing'}.get(rc, 'failed' if rc is not None else 'timeout')
    return {'status': status, 'returncode': rc, 'command': cmd, 'output': str(out), 'log': str(log), 'export': summary}


def open_ui(delivery_dir, rdb=None):
    """Open the delivery UI on a package (detached GUI). Not configured: a hint, nothing started."""
    d = Path(delivery_dir).resolve()
    if not (d / 'delivery.json').is_file():
        return {'status': 'no_package', 'message': 'no delivery.json in %s' % d}
    cmd = ui_command(d, 'open', rdb=rdb)
    if not cmd:
        return {'status': 'not_configured', 'message': HINT + '; the package is %s' % d}
    log = d.parent / 'delivery-ui.log'
    with open(log, 'a') as fh:
        p = subprocess.Popen(cmd, stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
    return {'status': 'started', 'pid': p.pid, 'command': cmd, 'log': str(log)}
