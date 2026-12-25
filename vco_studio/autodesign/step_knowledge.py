"""Knowledge for the design steps: three pure-ish functions.

  spec_judgement  is this spec realistic?  (step `spec`, compared with the measured lookup table + envelope doc)
  context_pack    what should an agent read before step X?  (cards, KB hits, lookup rows, nearest designs, reference
                  tables, lessons, step docs, skills, commands)
  learn           turn a finished design into evidence digest / KB records / lessons-pending (step `learn`)

Nothing here runs a solver, rebuilds the lookup table or writes the knowledge base unless `learn(apply=True)` is
given a runner. Every section of a context pack degrades on its own (`{'error': ...}` / `{'skipped': ...}`).
All return values are JSON-serialisable (non-finite floats become null).
"""
from __future__ import annotations

import importlib.util
import json
import math
import re
import subprocess
import sys
import threading
from pathlib import Path

from ..kernel.common import ROOT

STEPS = ('spec', 'select', 'pdk', 'seed', 'bank', 'presize', 'realize', 'equalize', 'codes', 'gain', 'pvt', 'multistart', 'twof', 'recover',
         'alternatives', 'explore', 'regress', 'calibrate', 'converge', 'freeze', 'schematic', 'tb', 'maestro', 'verify',
         'deliver', 'tool', 'learn')
OFFSETS = ('10000', '100000', '1000000', '10000000')
NEAR_DIST = 0.4          # log-distance (select._dist) up to which a lookup cell counts as "same condition"
from ..kernel.overlay import path as _overlay_path

KNOW = _overlay_path('docs/knowledge')     # optional user knowledge directory (not shipped; the private overlay root's
                                          # docs/knowledge when present; absent files read as not found)
VERDICT_ORDER = {'ok': 0, 'tight': 1, 'unrealistic': 2}

# --------------------------------------------------------------------------------------------- helpers
def _clean(x):
    if isinstance(x, float):
        return x if math.isfinite(x) else None
    if isinstance(x, dict):
        return {str(k): _clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple, set)):
        return [_clean(v) for v in x]
    if isinstance(x, Path):
        return str(x)
    if x is None or isinstance(x, (str, int, bool)):
        return x
    return str(x)


def _rel(path):
    try:
        return str(Path(path).resolve().relative_to(ROOT))
    except ValueError:
        return str(path)


def _r(x, n=2):
    return round(x, n) if isinstance(x, (int, float)) and math.isfinite(x) else None


def _read(path):
    try:
        return Path(path).read_text(encoding='utf-8')
    except OSError:
        return None


def _md_tables(text):
    """Markdown tables -> [{'section': nearest '#' heading, 'header': [...], 'rows': [[cell, ...], ...]}]."""
    tables, section, cur, prev = [], '', None, None
    for line in (text or '').splitlines():
        s = line.strip()
        if s.startswith('#'):
            section = s.lstrip('#').strip()
        if s.startswith('|') and s.endswith('|'):
            cells = [c.strip() for c in s.strip('|').split('|')]
            if all(re.fullmatch(r':?-{2,}:?', c) or c == '' for c in cells) and prev is not None and cur is None:
                cur = {'section': section, 'header': prev, 'rows': []}
                tables.append(cur)
            elif cur is not None:
                cur['rows'].append(cells)
            prev = cells
        else:
            cur, prev = None, None
    return tables


def _num(text):
    m = re.search(r'[-+]?\d+(?:\.\d+)?', str(text))
    return float(m.group(0)) if m else None


# --------------------------------------------------------------------------------------------- 1. spec_judgement
def _spec_point(spec):
    band = spec.get('frequency_band_hz')
    lo = hi = None
    if isinstance(band, (list, tuple)) and len(band) == 2:
        lo, hi = float(band[0]), float(band[1])
    f0 = spec.get('center_hz') or ((lo + hi) / 2 if lo is not None else None)
    tr = spec.get('tr_min_pct')
    if tr is None and lo is not None and f0:
        tr = (hi - lo) / f0 * 100
    return {'f0_hz': float(f0) if f0 else None, 'band': (lo, hi) if lo is not None else None,
            'tr_pct': float(tr) if tr is not None else None, 'p_mw': float(spec['power_max_mw'])}


def _row_brief(r, d=None):
    from .select import _usable
    c = r['cell']
    ev = r.get('evaluation') or {}
    out = {'key': r.get('key'), 'family': c['family'], 'variant': c['variant'], 'f0_ghz': _r(c['f0_hz'] / 1e9, 3),
           'p_cap_mw': c['p_cap_mw'], 'status': r.get('status')}
    if d is not None:
        out['distance'] = _r(d, 3)
    if _usable(r):
        out.update(pn_1m_worst_dbc_hz=_r(ev.get('pn_1m_worst')), fom_1m_worst_db=_r(ev.get('fom_1m_worst')),
                   tr_pct=_r(ev.get('tr_pct'), 1), p_max_mw=_r(ev.get('p_max_mw'), 3), p_center_mw=_r(ev.get('p_center_mw'), 3),
                   band_ghz=[_r(ev['f_lo_hz'] / 1e9, 3), _r(ev['f_hi_hz'] / 1e9, 3)] if ev.get('f_lo_hz') else None)
    else:
        out['reason'] = (r.get('error') or ev.get('reason') or r.get('note') or '')[:160]
    return out


def _envelope(pdk, f0_hz, p_mw, limit=3):
    """Rows of the user knowledge file structures/envelope.md (KNOW; table 'f0/GHz | P cap/mW | ...') nearest to the request.

    The file is a hand-written summary of one PDK's lookup (its title names the PDK); for other PDKs only a note.
    """
    text = _read(KNOW / 'structures' / 'envelope.md')
    if text is None:
        return {'error': 'envelope.md not found'}
    covers = pdk.lower() in text[:400].lower()
    out = {'file': 'structures/envelope.md', 'covers_pdk': covers, 'rows': []}
    if not covers or not f0_hz:
        return out
    cand = []
    for t in _md_tables(text):
        if t['header'] and t['header'][0].lower().startswith('f0/ghz') and len(t['header']) > 3 and 'P cap' in t['header'][1]:
            for row in t['rows']:
                f, p = _num(row[0]), _num(row[1])
                if f and p:
                    d = abs(math.log(f * 1e9 / f0_hz)) + 0.5 * abs(math.log(p / p_mw))
                    cand.append((d, {'f0_ghz': f, 'p_cap_mw': p, 'best_fom_1m_text': row[3], 'second_best': row[4] if len(row) > 4 else None,
                                     'not_passed': row[7] if len(row) > 7 else None}))
    out['rows'] = [c for _, c in sorted(cand, key=lambda t: t[0])[:limit]]
    gh = '%g GHz' % (f0_hz / 1e9)
    out['lines'] = [l.strip()[:300] for l in text.splitlines() if l.strip().startswith('- ') and gh in l][:3]
    return out


def spec_judgement(spec, family=None, variant=None):
    """Is the spec realistic, judged against the measured lookup table (data/lookup/current.json)?

    Input: `spec` normalized by vco_studio.kernel.spec.validate(); optional `family` / `variant` restrict the comparison
    (default: every family of the PDK, the best one counts).

    Evidence: lookup cells of the same PDK whose log-distance to the request (select._dist: |ln f0 ratio| +
    0.5|ln P ratio|) is <= 0.4 are "same condition". The PN a cell would give at the requested f0/P is scaled with
    its worst-code FoM (FoM is roughly invariant in f0 and P; same law as select.rank):
        PN(off) = -(FoM - 20 log10(f0/off) + 10 log10(P_mW)).
    Cells with status pass are preferred; constraint_fail cells only count when no cell passed (noted).

    Criteria (also returned as `criteria`):
      pn_<offset>  shortfall = best_measured - asked (dB, positive = target is better than anything measured):
                   > 3 dB unrealistic; 0..3 dB tight; <= 0 ok.   margin_db = asked - best_measured.
      tr           asked TR (tr_min_pct, else from the band) vs best measured TR of the same-condition cells:
                   <= best ok; <= 1.3 x best tight; > 1.3 x best unrealistic. (The table covers only part of the TR range,
                   so its best TR is not a capability limit.)
      band / power f0 / power outside the table grid of the PDK (extrapolation) or farther than 0.4 from every
                   cell: tight ("no same-condition evidence: unknown != infeasible").
      overall      worst item; no same-PDK data at all -> tight.
    Output: {'verdict', 'items', 'basis_rows', 'notes', 'criteria', 'envelope', 'point'}.
    """
    from .select import table_results, _usable, _dist
    pt = _spec_point(spec)
    pdk, f0, p = spec['pdk'], pt['f0_hz'], pt['p_mw']
    notes, items = [], []
    crit = {'pn': 'shortfall = best_measured - asked: >3 dB unrealistic, 0-3 dB tight, <=0 ok (best_measured = lookup FoM scaled to the requested f0/P)',
            'tr': 'asked TR > best measured same-condition TR: tight; > 1.3 x: unrealistic',
            'band_power': 'f0/power outside the lookup grid of the PDK, or log-distance > %.1f from every cell: at least tight' % NEAR_DIST,
            'overall': 'worst item; no same-PDK data: tight'}
    out = {'verdict': 'tight', 'items': items, 'basis_rows': [], 'notes': notes, 'criteria': crit,
           'point': {'pdk': pdk, 'f0_ghz': _r(f0 / 1e9, 4) if f0 else None, 'p_mw': p, 'tr_pct': _r(pt['tr_pct'], 1), 'family': family, 'variant': variant}}
    out['envelope'] = _envelope(pdk, f0, p) if f0 else {'skipped': 'no centre frequency'}
    # known infeasible cells under the current standard (data/lookup/limits.json)
    from .select import known_limit, known_limits
    if f0:
        if family:
            lim = known_limit(pdk, family, variant, f0, p)
            if lim:
                items.append({'name': 'known_limit', 'asked': {'family': family, 'variant': variant, 'f0_ghz': _r(f0 / 1e9, 4), 'p_mw': p},
                              'best_measured': None, 'margin': None, 'verdict': 'unrealistic',
                              'basis': {k: lim.get(k) for k in ('f0_ghz', 'p_cap_mw', 'needs', 'evidence', 'alternatives', 'match')}})
                notes.append('known limit: %s/%s at %.3g GHz / %.3g mW is infeasible under the current standard (needs %s)'
                             % (family, lim.get('variant'), f0 / 1e9, p, (lim.get('needs') or {}).get('note') or lim.get('needs')))
        else:
            # one entry per structure (a structure can have several limit records at different conditions)
            structs = list(dict.fromkeys((x['family'], x['variant']) for x in known_limits()))
            hits = [known_limit(pdk, fam, var, f0, p) for fam, var in structs]
            hits = [h for h in hits if h]
            if hits:
                out['known_limits'] = [{k: h.get(k) for k in ('family', 'variant', 'f0_ghz', 'p_cap_mw', 'needs', 'alternatives')} for h in hits]
                notes.append('known limits at this point (not for every structure): %s infeasible'
                             % ', '.join('%s/%s' % (h['family'], h['variant']) for h in hits))
    allrows = [r for r in table_results() if r['cell']['pdk'] == pdk
               and (not family or r['cell']['family'] == family) and (not variant or r['cell']['variant'] == variant)]
    rows = [r for r in allrows if _usable(r)]
    if not rows or not f0:
        notes.append('no usable same-PDK%s lookup data%s: no evidence either way (unknown != infeasible); verdict tight'
                     % ('/family' if family else '', '' if f0 else ' (and no centre frequency)'))
        return _clean(out)
    dist = {id(r): _dist(r['cell'], f0, p) for r in rows}
    near_all = sorted(rows, key=lambda r: dist[id(r)])
    out['basis_rows'] = [_row_brief(r, dist[id(r)]) for r in near_all[:6]]
    failed = sorted([r for r in allrows if not _usable(r)], key=lambda r: _dist(r['cell'], f0, p))[:3]
    if failed:
        out['attempted_failed'] = [_row_brief(r) for r in failed]
    near = [r for r in near_all if dist[id(r)] <= NEAR_DIST]
    passed = [r for r in near if r.get('status') == 'pass']
    pool = passed or near
    if near and not passed:
        notes.append('same-condition cells exist but none passed the research constraints; their numbers are shown as-is')
    notes.append('lookup conditions: the conditions recorded with the lookup table in use (data/lookup/current.json and '
                 'its README): Q, TR, centre tolerance, bank width, power point, PVT design points and HB harmonics')

    # --- band / power: grid membership
    fs = [r['cell']['f0_hz'] for r in rows]
    ps = [r['cell']['p_cap_mw'] for r in rows]
    nearest = near_all[0]
    f_in = min(fs) * 0.999 <= f0 <= max(fs) * 1.001
    p_in = min(ps) * 0.999 <= p <= max(ps) * 1.001
    far = dist[id(nearest)] > NEAR_DIST
    ext = []
    if not f_in:
        ext.append('f0 %.3g GHz outside the table range %.3g-%.3g GHz' % (f0 / 1e9, min(fs) / 1e9, max(fs) / 1e9))
    if not p_in:
        ext.append('power %.3g mW outside the table range %.3g-%.3g mW' % (p, min(ps), max(ps)))
    if far:
        ext.append('nearest cell %s is %.2f away in log-distance' % (nearest.get('key'), dist[id(nearest)]))
    nb = {'nearest_cell': nearest.get('key'), 'distance': _r(dist[id(nearest)], 3), 'table_f0_ghz': [_r(min(fs) / 1e9, 3), _r(max(fs) / 1e9, 3)],
          'table_p_cap_mw': [min(ps), max(ps)]}
    items.append({'name': 'band', 'asked': {'band_hz': list(pt['band']) if pt['band'] else None, 'f0_ghz': _r(f0 / 1e9, 4)},
                  'best_measured': _row_brief(nearest).get('band_ghz'), 'margin': None,
                  'verdict': 'ok' if f_in and not far else 'tight', 'basis': dict(nb, extrapolated=not f_in)})
    items.append({'name': 'power', 'asked': p, 'best_measured': nearest['cell']['p_cap_mw'], 'margin': None,
                  'verdict': 'ok' if p_in and not far else 'tight', 'basis': dict(nb, extrapolated=not p_in)})
    if ext:
        notes.append('extrapolation / no same-condition evidence (%s): unknown != infeasible, verdict at least tight' % '; '.join(ext))

    # --- PN
    for off, target in sorted((spec.get('pn_targets_dbc_hz') or {}).items(), key=lambda kv: float(kv[0])):
        off = str(int(float(off)))
        best = None
        for r in pool:
            ev = r['evaluation']
            fom = (ev.get('fom_worst') or {}).get(off)
            if fom is None:
                continue
            pred = -(fom - 20 * math.log10(f0 / float(off)) + 10 * math.log10(p))
            if best is None or pred < best[0]:
                best = (pred, r, fom)
        it = {'name': 'pn_' + off, 'asked': target, 'best_measured': None, 'margin_db': None, 'verdict': 'tight', 'basis': None}
        if best is None:
            it['basis'] = 'no same-condition cell with FoM at this offset'
        else:
            pred, r, fom = best
            c = r['cell']
            margin = target - pred
            it.update(best_measured=_r(pred), margin_db=_r(margin),
                      verdict='unrealistic' if -margin > 3 else 'tight' if -margin > 0 else 'ok',
                      basis={'key': r.get('key'), 'family': c['family'], 'variant': c['variant'], 'cell_f0_ghz': c['f0_hz'] / 1e9,
                             'cell_p_cap_mw': c['p_cap_mw'], 'cell_status': r.get('status'), 'worst_code_fom_db': _r(fom),
                             'cell_worst_pn_dbc_hz': _r((r['evaluation'].get('pn_worst') or {}).get(off)),
                             'scaled_to': {'f0_ghz': _r(f0 / 1e9, 4), 'p_mw': p}})
        items.append(it)

    # --- TR
    if pt['tr_pct'] is not None:
        trs = [(r['evaluation']['tr_pct'], r) for r in pool if r['evaluation'].get('tr_pct') is not None]
        it = {'name': 'tr', 'asked': _r(pt['tr_pct'], 2), 'best_measured': None, 'margin': None, 'verdict': 'tight', 'basis': None}
        if trs:
            best_tr, r = max(trs, key=lambda t: t[0])
            ratio = pt['tr_pct'] / best_tr
            it.update(best_measured=_r(best_tr, 1), margin=_r(best_tr - pt['tr_pct'], 1),
                      verdict='ok' if ratio <= 1 else 'tight' if ratio <= 1.3 else 'unrealistic',
                      basis={'key': r.get('key'), 'family': r['cell']['family'], 'variant': r['cell']['variant'], 'ratio_asked_over_best': _r(ratio, 3),
                             'note': 'the lookup covers only part of the TR range: best measured TR is not a capability limit'})
        else:
            it['basis'] = 'no same-condition cell'
        items.append(it)
    if not near:
        notes.append('no cell within log-distance %.1f: PN/TR items have no same-condition evidence' % NEAR_DIST)
    out['verdict'] = max((i['verdict'] for i in items), key=VERDICT_ORDER.get) if items else 'tight'
    return _clean(out)


# --------------------------------------------------------------------------------------------- 2. context_pack
STEP_STAGE = {'spec': 'selection', 'select': 'selection', 'seed': 'selection', 'bank': 'tuning', 'presize': 'tuning',
              'realize': 'tuning', 'equalize': 'tuning', 'codes': 'characterization', 'multistart': 'tuning', 'twof': 'tuning', 'gain': 'tuning',
              'pvt': 'characterization', 'recover': 'tuning', 'alternatives': 'tuning', 'explore': 'tuning', 'learn': 'delivery',
              'pdk': 'selection', 'regress': 'characterization', 'calibrate': 'characterization', 'converge': 'delivery',
              'freeze': 'delivery', 'schematic': 'delivery', 'tb': 'delivery', 'maestro': 'delivery', 'deliver': 'delivery',
              'verify': 'delivery', 'tool': 'tuning'}
STEP_TOPIC = {'spec': 'VCO spec feasibility PN power tuning range', 'select': 'VCO structure selection lookup', 'seed': 'VCO template seed sizing',
              'bank': 'VCO cap bank switch Q Cmax/Cmin', 'presize': 'VCO tank scan presize tuning range L cap array',
              'realize': 'VCO realize center frequency power startup HB', 'equalize': 'VCO bias table equalize gain per code',
              'codes': 'VCO three code evaluation tuning range repair', 'multistart': 'VCO path dependence multi-start robustness presize',
              'twof': 'VCO 2f common-mode return CMR aux code',
              'gain': 'VCO startup loop gain gm Rp', 'pvt': 'VCO PVT corner band edge startup gain current mirror',
              'recover': 'VCO gain recovery', 'alternatives': 'VCO base redesign candidates VDD',
              'explore': 'VCO exploration variants', 'learn': 'VCO lessons lookup evidence',
              'pdk': 'PDK binding model limits bank switch low Vt native mapping', 'regress': 'VCO all main codes regression aux map',
              'calibrate': 'VCO code table LUT aux calibration max step monotonic', 'converge': 'HB independent convergence harmonics tstab',
              'freeze': 'VCO freeze qualification band coverage', 'schematic': 'Virtuoso schematic export symbol native netlist',
              'tb': 'Maestro testbench HB HBNOISE oscillator', 'maestro': 'Maestro RDB results Spectre comparison',
              'deliver': 'VCO delivery package report', 'verify': 'PVT Monte Carlo post-layout verification',
              'tool': 'VCO measurement tool bank-ac tank scan loop gain'}
STEP_DOC = {'spec': '01', 'select': '01', 'seed': '02', 'bank': '03', 'presize': '03', 'realize': '04', 'equalize': '05', 'codes': '06', 'multistart': '06b',
            'twof': '07', 'gain': '08', 'pvt': '08b', 'recover': '09', 'alternatives': '10', 'explore': '11', 'learn': '13',
            'pdk': '02', 'regress': '12', 'calibrate': '12', 'converge': '13', 'freeze': '13', 'schematic': '13', 'tb': '13',
            'maestro': '13', 'deliver': '13', 'verify': '13', 'tool': '03'}
BANK_STEPS = ('bank', 'presize', 'realize', 'codes', 'recover')
STEP_KEYWORDS = {
    'spec': ['spec', 'scope', 'power_scope', 'requirement'], 'select': ['selection', 'structure', 'ranking', 'lookup'],
    'seed': ['seed', 'template', 'legalize', 'presize'], 'bank': ['array', 'bank', 'switch', 'Ron', 'bias resistor'],
    'presize': ['presize', '_presize', 'array', 'TR', 'tank scan', 'scan'], 'realize': ['realize', '_realize', 'startup', 'centre', 'power target'],
    'equalize': ['bias table', 'per code', 'equalize', 'end code', 'gain'], 'codes': ['three codes', 'end code', 'all codes', 'TR', 'code'], 'multistart': ['path dependence', 'multi-start', 'review', 'robust', 'presize'],
    'twof': ['2f', 'CMR', 'aux code', 'common mode', 'second harmonic'], 'gain': ['gain', 'startup', 'gm', 'loop'],
    'pvt': ['PVT', 'corner', 'temperature', 'current mirror', 'band', 'TR margin'],
    'recover': ['recovery', 'gain', 'L up', 'TR margin', 'probe'], 'alternatives': ['candidate', 'redesign', 'VDD', 'lower VDD', 'template first'],
    'explore': ['explore', 'variant', 'default', 'candidate'], 'learn': ['intake', 'evidence', 'archive', 'scope', 'default'],
    'pdk': ['PDK', 'model', 'binding', 'switch', 'LVT', 'resistor'], 'regress': ['all codes', 'regression', 'aux', 'aux code', 'code'],
    'calibrate': ['code table', 'LUT', 'calibration', 'aux code', 'step'], 'converge': ['convergence', 'tstab', 'harmonics'],
    'freeze': ['freeze', 'coverage', 'power', 'acceptance'], 'schematic': ['schematic', 'Virtuoso', 'export', 'MODEL_OVERRIDES'],
    'tb': ['Maestro', 'testbench', 'tbgen'], 'maestro': ['Maestro', 'RDB', 'comparison'], 'deliver': ['delivery', 'report', 'scope'],
    'verify': ['PVT', 'MC', 'post-layout'], 'tool': ['bank-ac', 'tank scan', 'loopgain', 'tool']}
SYMPTOM_ALIAS = {'no_oscillation': 'NO_OSC', 'noosc': 'NO_OSC'}
STEP_SKILLS = {'spec': ['eda-vco-knowledge', 'eda-vco-architecture'], 'select': ['eda-vco-architecture', 'eda-vco-knowledge'],
               'seed': ['eda-vco-initial-sizing'], 'bank': ['eda-vco-cap-array'], 'presize': ['eda-vco-initial-sizing', 'eda-vco-cap-array'],
               'realize': ['eda-vco-gm-core', 'eda-vco-initial-sizing'], 'equalize': ['eda-vco-gm-core', 'eda-vco-calibration'],
               'codes': ['eda-vco-calibration', 'eda-vco-cap-array'],
               'multistart': ['eda-vco-initial-sizing', 'eda-vco-gm-core'], 'twof': ['eda-vco-cmr'], 'gain': ['eda-vco-gm-core'],
               'pvt': ['eda-vco-cap-array', 'eda-vco-gm-core'], 'recover': ['eda-vco-gm-core', 'eda-vco-cap-array'], 'alternatives': ['eda-vco-architecture'],
               'explore': ['eda-vco-architecture', 'eda-vco-noise-isf'], 'learn': ['eda-vco-knowledge', 'eda-vco-calibration'],
               'pdk': ['eda-vco-cap-array'], 'regress': ['eda-vco-calibration', 'eda-vco-cmr'],
               'calibrate': ['eda-vco-calibration', 'eda-vco-cmr'], 'converge': ['eda-vco-calibration', 'eda-sim-analysis-setup'],
               'freeze': ['eda-vco-calibration'], 'schematic': ['eda-schematic'],
               'tb': ['eda-maestro', 'eda-schematic'], 'maestro': ['eda-maestro', 'eda-sim-data-hygiene'],
               'deliver': ['eda-vco-calibration', 'eda-vco-knowledge'], 'verify': ['eda-sim-analysis-setup'],
               'tool': ['eda-vco-cap-array', 'eda-vco-gm-core', 'eda-vco-cmr', 'eda-isf-analysis']}
SYMPTOM_SKILLS = {'NO_OSC': 'eda-vco-gm-core', 'GAIN_LOW': 'eda-vco-gm-core', 'AMP_LOW': 'eda-vco-cap-array', 'TR_SHORT': 'eda-vco-cap-array',
                  'F_HIGH': 'eda-vco-cap-array', 'F_LOW': 'eda-vco-cap-array', 'PN_BANK': 'eda-vco-cap-array',
                  'PN_FLICKER': 'eda-vco-noise-isf', 'PN_THERMAL': 'eda-vco-noise-isf', 'PN_CORE': 'eda-vco-noise-isf',
                  'PN_TAIL': 'eda-vco-noise-isf', 'PN_TANK': 'eda-vco-noise-isf', '2F': 'eda-vco-cmr', 'CMR': 'eda-vco-cmr'}
L = './launch'
STEP_SCRIPTS = {
    'spec': [('%s spec-check <spec.json>' % L, 'normalize and validate the spec', False), ('%s select --spec <spec.json>' % L, 'rank families from the lookup table', False),
             ('%s plan --spec <spec.json> --family <family>' % L, 'hand-calculation chain (power -> gm -> Rp -> L -> C)', False)],
    'select': [('%s select --spec <spec.json> --pn-1m <dBc/Hz>' % L, 'structure ranking with PN margin', False), ('%s table --pdk <pdk> --format full' % L, 'full lookup table', False),
               ('%s evidence-query --pdk <pdk> --frequency-hz <f> --power-mw <P> --architecture <family>' % L, 'measured evidence points near the condition', False)],
    'seed': [('%s seed --family <family> --variant <variant> --spec <spec.json> --output <project.json>' % L, 'project from the nearest measured design', False),
             ('%s z11 <generated> --output <dir> --freq-ghz <f1,f2,..>' % L, 'fast passive tank impedance screen', True)],
    'bank': [('%s bank-ac <generated> --output <dir> --codes 0,15 --freq-ghz <f0>' % L, 'cap bank two-port AC (Cmax/Cmin, Q per code)', True)],
    'presize': [('%s tank-scan --project <project.json> --output <dir> --codes lowest,highest --f-ghz <f0>' % L, 'tank scan: band, TR, Rp, gm*Z21', True),
                ('%s bank-ac <generated> --output <dir> --codes 0,15 --freq-ghz <f0>' % L, 'cap bank check after resizing', True)],
    'realize': [('%s simulate <generated> --output <dir>' % L, 'one HB/PN run at the centre code', True),
                ('%s loopgain <generated> --output <dir> --f-ghz <f0>' % L, 'startup margin at the DC OP', True)],
    'equalize': [('%s loopgain <generated> --output <dir> --f-ghz <f0>' % L, 'per-code gain to equalize the bias table', True),
                 ('%s tank-scan --project <project.json> --output <dir> --codes all' % L, 'gm*Z21 per code', True)],
    'codes': [('%s representative <generated> --output <dir> --codes <states.json>' % L, 'worst-case FoM over explicit control states', True),
              ('%s tank-scan --project <project.json> --output <dir> --codes all' % L, 'TR / band over all codes', True)],
    'multistart': [('%s tank-scan --project <project.json> --output <dir> --codes lowest,highest' % L, 'scan a start before HB', True),
                   ('%s simulate <generated> --output <dir>' % L, 'HB/PN of an alternative start', True)],
    'twof': [('%s cm-test --project <project.json> --output <dir> --codes <c1,c2> --f-ghz <f1,f2>' % L, 'common-mode test of the 2f return path', True),
             ('%s z11 <generated> --output <dir> --port OUTP,OUTN --freq-ghz <2f band>' % L, 'passive Z11 at the tank port', True),
             ('%s cmr-design <generated> --band-ghz <lo,hi> --output <dir>' % L, 'design the 2f CMR network (Guo head)', True),
             ('%s ratio-design <generated...> --output <dir>' % L, '2f ratio design (Lim / Du), AC only', True),
             ('%s flow-calibrate <workspace> <candidate>' % L, 'joint main/aux LUT selection', True)],
    'gain': [('%s loopgain <generated> --output <dir> --f-ghz <f0>' % L, 'gm*Rp / gm*Z21 startup margin', True),
             ('%s tank-scan --project <project.json> --output <dir> --codes lowest' % L, 'Rp and gm at the lowest code', True)],
    'pvt': [('%s simulate <generated> --output <dir>' % L, 'one HB at a PVT point (project with the corner sections, temp_c, vdd, vdd_bank)', True),
            ('%s loopgain <generated> --output <dir> --f-ghz <f_H1>' % L, 'H1 loop gain at the H1 HB frequency', True),
            ('%s verify <task> --stage pvt --candidate <id> --codes <codes.json>' % L, 'the full 27-condition grid (final verification)', True)],
    'recover': [('%s tank-scan --project <project.json> --output <dir> --codes lowest,highest' % L, 'screen a probe before HB', True),
                ('%s optimize <generated> --output <dir> --variables <vars.json> --budget <N>' % L, 'external circuit optimizer bounded parameter search', True),
                ('%s bank-ac <generated> --output <dir> --codes 0,15 --freq-ghz <f0>' % L, 'bank loading after a probe', True)],
    'alternatives': [('%s select --spec <spec.json>' % L, 'other families / variants', False),
                     ('%s seed --family <family> --variant <variant> --spec <spec.json> --output <project.json>' % L, 'seed of the alternative', False)],
    'explore': [('%s optimize <generated> --output <dir> --variables <vars.json> --budget <N>' % L, 'bounded search around the base design', True),
                ('%s isf --project <project.json> --code main=<n> --output <dir>' % L, 'ISF analysis for the noise mechanism', True)],
    'learn': [('python tools/evidence_digest.py <out.jsonl> <cell_dir>', 'digest autosize records (what learn() runs)', False),
              ('%s kb check' % L, 'validate curated cards', False)],
    'pdk': [('%s bindings --pdk <pdk>' % L, 'the shipped binding with its scope and native mapping', False),
            ('%s project <family> --variant <variant> --binding <pdk> --output <project.json>' % L, 'template on the binding', False)],
    'regress': [('%s flow-status <task> --brief' % L, 'every measured code with violations', False),
                ('%s flow-sweep <task> <cand> --codes <codes.json>' % L, 'measure more codes', True)],
    'calibrate': [('%s flow-calibrate <task> <cand> --codes <mains.json>' % L, 'per-code aux calibration (CM bracket + PN)', True),
                  ('%s cm-test --project <project.json> --output <dir> --codes <c1,c2> --f-ghz <f1,f2>' % L, 'CM test at one code', True)],
    'converge': [('%s flow-converge <task> <cand> --results <picked.json>' % L, 're-check with other HB numerics', True)],
    'freeze': [('%s flow-freeze <task> <cand> --results <adopted.json> --convergence <conv.json>' % L, 'freeze by hand', False)],
    'schematic': [('%s schematic check <family> <variant>' % L, 'packaging equivalence and connectivity before OA', False),
                  ('%s schematic preview <family> <variant> --out <dir>' % L, 'schematic/symbol previews', False)],
    'tb': [('%s isf --project <project.json> --level L-c --output <dir>' % L, 'TB Generator L-c path with its own DUT export', False)],
    'maestro': [('%s deliver <task> --ui' % L, 'open the delivery UI on the package (site delivery_ui)', False)],
    'deliver': [('%s deliver <task> --provisional' % L, 'flow delivery package without the chain items', False),
                ('%s handoff <task> --output <dir>' % L, 'layout handoff package (frozen task)', False)],
    'verify': [('%s verify <task> --stage pvt --select representative --gain h1 --resume' % L, 'full PVT grid (what the step runs)', False),
               ('%s verify <task> --stage pvt --dry-run' % L, 'PVT preparation', False),
               ('%s verify <task> --stage mc --runs 100 --dry-run' % L, 'Monte Carlo preparation', False)],
    'tool': [('%s step tool bank-ac --task <task> -- {gen} --codes 0,15 --freq-ghz {f0_ghz}' % L, 'bank alone at f0 (managed)', True),
             ('%s step tool loopgain --task <task> -- {gen} --f-ghz {f0_ghz}' % L, 'startup gain of the current design', True),
             ('%s step tool tank-scan --task <task> -- --project {project} --codes lowest,highest' % L, 'tank scan of the current design', True)],
}


def _safe(fn):
    try:
        return fn()
    except Exception as exc:   # every section degrades alone
        return {'error': '%s: %s' % (type(exc).__name__, str(exc)[:300])}


def _near_rows(rows, f0, p, family, limit):
    from .select import _dist
    return sorted(rows, key=lambda r: (family is not None and r['cell']['family'] != family, _dist(r['cell'], f0, p)))[:limit]


def _sec_cards(step, cond, symptoms, limit):
    from . import knowledge
    ctx = {'stage': STEP_STAGE[step]}
    for k in ('family', 'pdk'):
        if cond.get(k):
            ctx[k] = cond[k]
    if cond.get('pdk'):
        from ..kernel.spec import canonical_pdk
        ctx['pdk'] = canonical_pdk(cond['pdk'])
    if cond.get('f0_hz'):
        ctx['frequency_ghz'] = cond['f0_hz'] / 1e9
    if cond.get('p_cap_mw'):
        ctx['power_mw'] = cond['p_cap_mw']
    if symptoms:
        ctx['symptoms'] = symptoms
    return knowledge.find_cards(limit=limit, **ctx)


def _sec_kb(step, cond, symptoms, limit, mode, timeout):
    from . import knowledge
    q = ' '.join(x for x in [STEP_TOPIC[step], cond.get('family') or '', cond.get('pdk') or ''] + list(symptoms or []) if x)
    box = {}

    def run():
        try:
            box['hits'] = knowledge.kb_search(q, mode=mode, limit=limit)
        except Exception as exc:
            box['err'] = '%s: %s' % (type(exc).__name__, str(exc)[:200])
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        return {'skipped': 'kb_search timed out after %gs' % timeout, 'query': q}
    if 'err' in box:
        return {'skipped': box['err'], 'query': q}
    return {'query': q, 'mode': mode, 'hits': box['hits']}


def _sec_lookup(step, cond, limit):
    from .select import table_results, rank, _usable
    pdk, f0, p = cond.get('pdk'), cond.get('f0_hz'), cond.get('p_cap_mw')
    if not pdk or not f0 or not p:
        return {'skipped': 'needs pdk, f0_hz and p_cap_mw'}
    from ..kernel.spec import canonical_pdk
    pdk = canonical_pdk(pdk)
    results = [r for r in table_results() if r['cell']['pdk'] == pdk]
    out = {'rows': [_row_brief(r, __import__('vco_studio.autodesign.select', fromlist=['_dist'])._dist(r['cell'], f0, p))
                    for r in _near_rows([r for r in results if _usable(r)], f0, p, cond.get('family'), limit)]}
    fams = rank(pdk, f0, p, results=results)[:3]
    out['rank_top'] = [{k: x.get(k) for k in ('family', 'variant', 'nearest_cell', 'cell_distance', 'cell_status', 'fom_1m_worst', 'predicted_pn_1m_at_request', 'tr_pct', 'p_max_mw')}
                       for x in fams]
    return out


def _sec_nearest(cond, limit):
    pdk, fam, var, f0, p = cond.get('pdk'), cond.get('family'), cond.get('variant'), cond.get('f0_hz'), cond.get('p_cap_mw')
    if not pdk or not f0 or not p:
        return {'skipped': 'needs pdk, f0_hz and p_cap_mw'}
    from ..kernel.spec import canonical_pdk
    pdk = canonical_pdk(pdk)
    out = {}
    if fam and var:
        def seed():
            from . import select
            s = select.seed(fam, var, pdk, f0, p)
            return None if not s else {'source': s.get('source'), 'parameters': s.get('parameters'), 'registers': s.get('registers')}
        out['seed'] = _safe(seed)

    def ev():
        from . import evidence
        o = evidence.query(evidence.default_indexes(), pdk=pdk, frequency_hz=f0, power_mw=p, frequency_tolerance=0.25, power_tolerance=0.5,
                           architecture=fam, variant=var)
        c = evidence.compact(o)
        return {'status': c.get('status'), 'counts': c.get('counts'), 'observed_peak': c.get('observed_peak'),
                'best_per_architecture': (c.get('best_per_architecture') or [])[:limit], 'near_misses': (c.get('near_misses') or [])[:limit],
                'attempted_failed_nearby': (c.get('attempted_failed_nearby') or [])[:limit], 'hint': c.get('hint')}
    out['evidence'] = _safe(ev)
    return out


def _sec_bank(cond, limit):
    text = _read(KNOW / 'sources' / 'bank-reference.md')
    if text is None:
        return {'error': 'bank-reference.md not found'}
    pdk, f0 = cond.get('pdk'), cond.get('f0_hz')
    cand = []
    for t in _md_tables(text):
        h = [x.lower() for x in t['header']]
        ip = next((i for i, x in enumerate(h) if x == 'pdk'), None)
        i0 = next((i for i, x in enumerate(h) if x.startswith('f0')), None)
        if ip is None or i0 is None:
            continue
        for row in t['rows']:
            if len(row) != len(h) or (pdk and row[ip].lower() != pdk.lower()):
                continue
            f = _num(row[i0])
            d = abs(math.log(f * 1e9 / f0)) if f and f0 else 0.0
            cand.append((d, dict(zip(t['header'], row))))
    return {'file': 'sources/bank-reference.md', 'rows': [c for _, c in sorted(cand, key=lambda t: t[0])[:limit]],
            'matched': len(cand)}


def _lessons(step, cond, symptoms, limit):
    text = _read(KNOW / 'lessons.md')
    if text is None:
        return {'error': 'lessons.md not found'}
    kws = STEP_KEYWORDS[step] + ([cond['family']] if cond.get('family') else []) + list(symptoms or [])
    entries = []
    for t in _md_tables(text):
        for row in t['rows']:
            entries.append((t['section'], row))
    for line in text.splitlines():
        if line.startswith('- '):
            entries.append(('bullets', [line[2:].strip()]))
    scored = []
    for sec, cells in entries:
        blob = ' '.join(cells).lower()
        s = sum(1 for k in kws if k.lower() in blob)
        if s:
            scored.append((-s, len(scored), {'section': sec, 'cells': [c[:240] for c in cells], 'hits': s}))
    scored.sort(key=lambda t: t[:2])
    return {'file': 'lessons.md', 'keywords': kws, 'entries': [e for _, _, e in scored[:limit]]}


def _step_doc(step, cond):
    out = {'step_file': None, 'structure_file': None, 'envelope': _rel(KNOW / 'structures' / 'envelope.md')}
    num = STEP_DOC.get(step)
    if num is None:
        return out
    for f in sorted((KNOW / 'steps').glob(num + '-*.md')):
        out['step_file'] = _rel(f)
    fam = (cond.get('family') or '').lower()
    if fam:
        # the structure notes: the design notes of the family's autodesign pack, else the notes of its structure pack
        # (pack.json provides.knowledge.structure)
        from ..kernel import packs
        from . import recipes
        f = None
        for pack in (_usable_pack(recipes, fam), packs.get(fam)):
            rel = (pack.provides.get('knowledge') or {}).get('structure') if pack is not None and pack.kind in ('schematic', recipes.KIND) else None
            if rel and pack.path(rel).is_file():
                f = pack.path(rel)
                break
        out['structure_file'] = _rel(f) if f is not None and f.is_file() else None
    return out


def _usable_pack(recipes, family):
    try:
        return recipes.pack(family, own_recipe=True)
    except (ValueError, OSError):
        return None


def _skills(step, symptoms):
    names = ['eda-vco-design'] + STEP_SKILLS[step]
    for s in symptoms or []:
        n = SYMPTOM_SKILLS.get(str(s).upper())
        if n:
            names.append(n)
    seen, out = set(), []
    shared = None
    try:
        from ..kernel import site
        d = site.load().get('shared_skills')
        shared = site.resolve(d) if d else None
    except Exception:  # noqa: BLE001
        shared = None
    for n in names:
        f = ROOT / 'skills' / n / 'SKILL.md'
        if n not in seen and f.is_file():
            seen.add(n)
            out.append({'name': n, 'path': _rel(f)})
        elif n not in seen and shared is not None and (Path(shared) / n / 'SKILL.md').is_file():
            seen.add(n)
            out.append({'name': n, 'path': str(Path(shared) / n / 'SKILL.md'), 'shared': True})
    return out


def _lock_prefix(key):
    """The site's lock wrapper (``sim_lock_command`` / ``kb_lock_command``, a command list) or [] when none is set."""
    from ..kernel import site
    try:
        v = site.load().get(key) or []
    except Exception:  # noqa: BLE001 - no site profile: no wrapper
        v = []
    return list(v) if isinstance(v, (list, tuple)) else str(v).split()


def _scripts(step):
    wrap = ' '.join(_lock_prefix('sim_lock_command'))
    return [{'cmd': c, 'purpose': p, 'solver': s, 'wrap': (wrap + ' ') if s and wrap else None} for c, p, s in STEP_SCRIPTS[step]]


def context_pack(step, cond, symptoms=None, kb=True, limit=5, *, kb_mode='hybrid', kb_timeout=30):
    """Pre-step context for an agent (`step context`).

    step: one of STEPS. cond: {'pdk','family','variant','f0_hz','p_cap_mw','tr_min'} (any may be missing).
    symptoms: diagnosis codes (NO_OSC, AMP_LOW, PN_FLICKER, ...; `no_oscillation` is an alias of NO_OSC).
    kb=False skips the shared KB; a failing/slow kb_search yields {'skipped': reason}. Every section is independent.
    Sections: cards, kb, lookup, nearest_designs, bank_reference (bank/presize/realize/codes/recover only),
    lessons, step_doc, skills, scripts.
    """
    if step not in STEPS:
        raise ValueError('unknown step %r (one of %s)' % (step, ', '.join(STEPS)))
    cond = dict(cond or {})
    if isinstance(symptoms, str):
        symptoms = [symptoms]
    symptoms = [SYMPTOM_ALIAS.get(str(s).lower(), str(s)) for s in (symptoms or [])]
    if 'GAIN_LOW' in symptoms and 'NO_OSC' not in symptoms:
        symptoms.append('NO_OSC')
    out = {'step': step, 'stage': STEP_STAGE[step], 'cond': cond, 'symptoms': symptoms,
           'cards': _safe(lambda: _sec_cards(step, cond, symptoms, limit)),
           'kb': _safe(lambda: _sec_kb(step, cond, symptoms, limit, kb_mode, kb_timeout)) if kb else {'skipped': 'kb=False'},
           'lookup': _safe(lambda: _sec_lookup(step, cond, limit)),
           'nearest_designs': _safe(lambda: _sec_nearest(cond, limit))}
    if step in BANK_STEPS:
        out['bank_reference'] = _safe(lambda: _sec_bank(cond, limit))
    out.update(lessons=_safe(lambda: _lessons(step, cond, symptoms, limit)), step_doc=_safe(lambda: _step_doc(step, cond)),
               skills=_safe(lambda: _skills(step, symptoms)), scripts=_safe(lambda: _scripts(step)))
    return _clean(out)


# --------------------------------------------------------------------------------------------- 3. learn
def _load_tool(name):
    spec = importlib.util.spec_from_file_location('vco_tool_' + name, ROOT / 'tools' / (name + '.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _default_runner(cmd):
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=1800)


def _run_result(cmd, runner):
    try:
        r = runner(cmd)
    except Exception as exc:
        return {'cmd': cmd, 'returncode': None, 'error': '%s: %s' % (type(exc).__name__, str(exc)[:300])}
    rc = r if isinstance(r, int) else getattr(r, 'returncode', None)
    res = {'cmd': cmd, 'returncode': rc}
    for k in ('stdout', 'stderr'):
        v = getattr(r, k, None)
        if v:
            res[k + '_tail'] = (v.decode(errors='replace') if isinstance(v, bytes) else str(v))[-500:]
    return res


def learn(task_dir, autosize_record=None, cell_dir=None, lesson=None, apply=False, runner=None):
    """Post-design intake (`learn`).

    Always (local files only, under <task_dir>/design/learn/): evidence digest of every autosize.json below
    `cell_dir` (+ `autosize_record`: a dict or an autosize.json path) via tools/evidence_digest.py; lookup-style KB
    records via tools/lookup_to_kb.py; `lessons-pending.md` when `lesson` is given (a maintainer merges it into
    the lessons file of the knowledge directory; this function never edits repository documents).
    `plan` lists the follow-up actions. KB writes are commands [<site kb_lock_command...>, <kb command...>];
    they run only with apply=True, through runner(cmd) (default subprocess.run); every return code is recorded.
    Returns {'digest', 'plan', 'applied', 'results', 'lessons_pending'} (+ 'errors' for steps that failed).
    """
    from ..kernel import site
    learn_dir = Path(task_dir) / 'design' / 'learn'
    learn_dir.mkdir(parents=True, exist_ok=True)
    out = {'digest': None, 'plan': [], 'applied': bool(apply), 'results': [], 'lessons_pending': None, 'errors': []}
    sources = []
    if cell_dir:
        sources += sorted(Path(cell_dir).rglob('autosize.json'))
    if autosize_record is not None:
        if isinstance(autosize_record, dict):
            p = learn_dir / 'autosize-record.json'
            p.write_text(json.dumps(autosize_record, ensure_ascii=False, indent=1), encoding='utf-8')
            sources.append(p)
        else:
            sources.append(Path(autosize_record))
    # --- digest
    if sources:
        try:
            dig = _load_tool('evidence_digest')
            rows = []
            for p in sources:
                try:
                    rows.append(dig.row(p))
                except (OSError, ValueError) as exc:
                    rows.append({'source': str(p), 'error': 'unreadable: %s' % exc})
            dpath = learn_dir / 'evidence-digest.jsonl'
            dpath.write_text(''.join(json.dumps(r, ensure_ascii=False, sort_keys=True) + '\n' for r in rows), encoding='utf-8')
            out['digest'] = {'path': str(dpath), 'records': len(rows), 'errors': sum(1 for r in rows if r.get('error')),
                             'cells': [(r.get('cell') or {}).get('f0_hz') and '%(pdk)s/%(family)s/%(variant)s %(f0_hz)g Hz %(p_cap_mw)g mW' % r['cell'] for r in rows if r.get('cell')]}
            out['plan'].append({'kind': 'archive-digest', 'cmd': None, 'path': str(dpath),
                                'note': 'maintainer: copy into data/evidence/ and index it (not done automatically)'})
        except Exception as exc:
            out['errors'].append('digest: %s: %s' % (type(exc).__name__, str(exc)[:300]))
        # --- KB records (lookup_to_kb on a one-table directory made from the autosize records)
        try:
            tdir = learn_dir / 'table'
            tdir.mkdir(exist_ok=True)
            lines = []
            for p in sources:
                rec = json.loads(Path(p).read_text(encoding='utf-8'))
                if not rec.get('key'):
                    c = rec.get('cell') or {}
                    rec['key'] = '%s_%s_%s_f%g_p%g' % (c.get('pdk'), c.get('family'), c.get('variant'), c.get('f0_hz', 0) / 1e9, c.get('p_cap_mw', 0))
                rec.setdefault('autosize_json', str(p))
                lines.append(json.dumps(rec, ensure_ascii=False))
            (tdir / 'results.jsonl').write_text('\n'.join(lines) + '\n', encoding='utf-8')
            recdir = learn_dir / 'kb-records'
            table = 'task-' + re.sub(r'[^a-z0-9]+', '-', Path(task_dir).name.lower()).strip('-')
            mod = _load_tool('lookup_to_kb')
            argv, sys.argv = sys.argv, ['lookup_to_kb.py', str(tdir), str(recdir), '--table', table]
            import contextlib
            import io
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    mod.main()
            finally:
                sys.argv = argv
            kb = site.kb_command()
            if kb:
                out['plan'].append({'kind': 'kb-ingest', 'records_dir': str(recdir), 'table': table,
                                    'cmd': _lock_prefix('kb_lock_command') + list(kb) + ['ingest', str(recdir), '--embed']})
            else:
                out['plan'].append({'kind': 'kb-ingest', 'records_dir': str(recdir), 'cmd': None, 'note': 'knowledge base not configured (site kb.command)'})
        except Exception as exc:
            out['errors'].append('kb-records: %s: %s' % (type(exc).__name__, str(exc)[:300]))
    else:
        out['errors'].append('no autosize.json found (give cell_dir or autosize_record): no digest / KB records')
    # --- lesson
    if lesson:
        lp = learn_dir / 'lessons-pending.md'
        with lp.open('a', encoding='utf-8') as f:
            f.write('## Lesson pending review (%s)\n\n%s\n\n' % (Path(task_dir).name, str(lesson).strip()))
        out['lessons_pending'] = str(lp)
        out['plan'].append({'kind': 'lesson-pending', 'cmd': None, 'path': str(lp),
                            'note': 'maintainer reviews, merges into lessons.md of the knowledge directory, then re-mirrors it into the knowledge base (site kb.command ingest)'})
    # --- apply
    if apply:
        run = runner or _default_runner
        for item in out['plan']:
            if item.get('cmd'):
                out['results'].append(_run_result(item['cmd'], run))
    if not out['errors']:
        del out['errors']
    return _clean(out)
