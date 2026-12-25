"""``launch tank-scan``: the tank scan of a project as a command of its own (measure.scan, Tank Scan Lab).

The command runs under the simulation lock of its caller (the site's lock command, the tool step of the
delivery chain): it takes no lock itself and runs one solver process at a time.
"""
from __future__ import annotations

import copy
import time
from pathlib import Path

from ..kernel.cliutil import InvalidRequest
from ..kernel.common import optional, write_json

NOTE = ('small-signal at the DC point: resonance within a few % of HB for tail-biased cores, further off on self-biased '
        'CMOS cores; accepted as the frequency estimate (band-center tolerance 15 %). The DC power '
        'is the DC-point power, not the oscillating power.')
WITHOUT_TOOL = ('without it the startup margin of one code can be estimated with `launch loopgain GENERATED --output DIR '
                '--f-ghz F --at-z21-peak`')
KEYS = ('f_hz', 'Rp_diff_ohm', 'margin', 'gm_Rp_ext', 'gm_Z21_ext', 'Z21_ohm', 'gm_sum_ext_S', 'merged', 'dc_power_mw',
        'valid', 'warning', 'breakdown')


def tank_scan(project, output_dir, codes=None, f_hint=None, timeout_s=300, engine=None):
    """Small-signal tank scan of a project: for the given main codes (default: lowest and highest; 'all' = every code),
    resonance, Rp, gm, margin and gm*Z21 at the DC operating point, all codes in one Spectre run. No HB, no oscillation
    needed. Writes tankscan.json (schema vco.tankscan.v1), <output>/code<c>/loopgain.json and, when the automatic design
    system is installed, the evidence pack <output>/evidence/tank_scan*.csv."""
    from ..kernel.generator import generate
    from . import flow_records as FR, scan as MS, tools
    if engine not in (None, 'tank-scan-lab'):
        raise InvalidRequest('--engine %s: the only engine is tank-scan-lab (the legacy gm-cancelled scan was removed; `launch '
                             'loopgain` keeps the gm-cancelled measurement of one code)' % engine)
    tools.require_command('tank-scan', caplab=MS.TSL_CONTROL, hint=WITHOUT_TOOL)
    dest = Path(output_dir).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    top = 2 ** int(project['registers']['main']['bits']) - 1
    codes = list(range(top + 1)) if codes == 'all' else [int(c) for c in (codes or [0, top])]
    f_hint = f_hint or float(project['parameters']['frequency_guess_ghz']) * 1e9
    t0 = time.time()
    first = copy.deepcopy(project)
    first['registers']['main']['value'] = codes[0]
    generate(first, dest / 'design')
    scanned = MS.scan(dest / 'design', codes, out_dir=dest / 'measure', lock=False, f_hint=f_hint, timeout_s=timeout_s)
    FR.ended(scanned)
    broken = next((c for c in scanned['codes'] if c['status'] != 'measured' and c['failure_class'] in MS.NOT_CACHED), None)
    if broken:
        raise MS.MeasureError('tank scan failed (%s) in %s' % (broken['failure_class'], broken.get('run_dir') or dest))
    out = {}
    for code, record in FR.scan_records(scanned, dest / 'design').items():
        path = dest / ('code%d' % code) / 'loopgain.json'
        write_json(path, record)
        out[code] = dict(record, _path=str(path))
    # the evidence CSV is an extra of automatic design; without it the scan writes tankscan.json only
    evidence_pack = optional('autodesign.evidence_pack')
    if evidence_pack:
        evidence_pack.add_tank(dest / 'evidence', project, out, label='tank-scan', step='tank-scan', f_hint=f_hint,
                               table=evidence_pack.table_of(scanned))
    ok = {c: v for c, v in out.items() if v.get('f_hz')}
    fs = [v['f_hz'] for v in ok.values()]
    lo, hi = (min(fs), max(fs)) if fs else (None, None)
    low_code = min(ok, key=lambda c: ok[c]['f_hz']) if ok else None
    res = {'schema': 'vco.tankscan.v1', 'codes': {c: {k: v.get(k) for k in KEYS} for c, v in out.items()},
           'f_lo_hz': lo, 'f_hi_hz': hi, 'center_hz': (lo + hi) / 2 if fs else None,
           'tr_pct': 100 * (hi - lo) / ((hi + lo) / 2) if fs else None,
           'margin_lowest_code': ok[low_code]['margin'] if ok else None,
           'gm_rp_lowest_code': ok[low_code]['gm_Rp_ext'] if ok else None,
           'gm_z21_min': min((v['gm_Z21_ext'] for v in ok.values() if v.get('gm_Z21_ext') is not None), default=None),
           'evidence': str(dest / 'evidence') if evidence_pack else None, 'engine': 'tank-scan-lab',
           'processes': scanned['processes'], 'runtime_s': time.time() - t0, 'detail': scanned.get('run_dir'), 'note': NOTE}
    write_json(dest / 'tankscan.json', res)
    return res
