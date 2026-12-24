"""Results of the two measure-layer entries in the form the design flow read before them.

The flow code switches to the entries one measurement at a time (flow option ``measure_entry``,
autodesign/flowopts.py); while both paths exist, the code after a measurement keeps reading the record of the earlier
measurement.  These functions build that record from an entry result, with the definitions of the earlier code:

    bank_rows(out, bank, codes)     run_tests(BANK_AC)  -> the rows of ``characterize.bank_ac`` that bankpre.summarize reads
    bias_curve(out)                 run_tests(BIAS_DC)  -> [(gate voltage, |current|)] of ``pvtdesign.Mirror``
    scan_records(out, design_dir)   scan()              -> {main code: the vco.loopgain.v3 record of ``tankscan_lab.scan``}

They go when the flow reads the rows themselves.
"""
import math
from pathlib import Path

from ..kernel.common import read_json
from . import results as R

LOOPGAIN = 'vco.loopgain.v3'


class CompatError(RuntimeError):
    """An entry result does not hold what the earlier record needs."""


# ------------------------------------------------------------------------------------------------- bank

def bank_rows(out, bank='main', codes=None):
    """Rows of a BANK_AC result (several frequency points) as ``characterize.bank_ac`` returns them, for the given
    codes (default: every code measured): {'point', '<bank>_code', 'frequency_Hz', 'C_F', 'G_S', 'Q'}, by frequency
    then code.  A point that failed, or a requested code without a value, is an error."""
    failed = [p for p in out['points'] if p['status'] != 'measured']
    if failed:
        raise CompatError('BANK_AC failed (%s): %s' % (failed[0].get('failure_class'), failed[0].get('run_dir')))
    table = {}
    for row in out['rows']:
        if row['metric'] not in ('bank_c', 'bank_g', 'bank_q') or row['value'] is None or bank not in (row['state'] or {}):
            continue
        freq = (row.get('params') or {}).get('freq_hz')
        if freq is None:
            continue
        table.setdefault((float(freq), int(row['state'][bank])), {})[row['metric']] = row['value']
    wanted = None if codes is None else {int(c) for c in codes}
    rows = []
    for (freq, code), item in sorted(table.items()):
        if wanted is not None and code not in wanted:
            continue
        if not all(k in item for k in ('bank_c', 'bank_g', 'bank_q')):
            raise CompatError('BANK_AC: code %d at %g Hz has no C / G / Q' % (code, freq))
        rows.append({'point': code, bank + '_code': code, 'frequency_Hz': freq, 'C_F': item['bank_c'], 'G_S': item['bank_g'],
                     'Q': item['bank_q']})
    if wanted is not None:
        for freq in sorted({f for f, _c in table}):
            missing = sorted(wanted - {c for f, c in table if f == freq})
            if missing:
                raise CompatError('BANK_AC: no result for code(s) %s at %g Hz' % (missing, freq))
    if not rows:
        raise CompatError('BANK_AC: no per-code rows of the bank %s' % bank)
    return rows


# ------------------------------------------------------------------------------------------------- bias replica

def bias_curve(out):
    """The replica curve [(gate voltage, |current|)] of a BIAS_DC result of one point (``bias_iv`` attachment)."""
    point = out['points'][0]
    if point['status'] != 'measured':
        raise CompatError('BIAS_DC failed (%s): %s' % (point.get('failure_class'), point.get('run_dir')))
    row = next((r for r in out['rows'] if r['metric'] == 'bias_iv' and r.get('attachment')), None)
    if row is None:
        raise CompatError('BIAS_DC: no bias_iv curve in %s' % point.get('run_dir'))
    samples = read_json(Path(row['attachment']))['samples']
    return [(float(x), abs(complex(re, im))) for x, re, im in samples]


# ------------------------------------------------------------------------------------------------- tank scan

def _breakdown(modules, f0):
    """Per module at f0 as ``tankscan_lab._breakdown``: G, B, share, the in-circuit Q = |B|/G, C (B > 0) or L (B < 0)."""
    w = 2 * math.pi * f0 if f0 else None
    out = {}
    for name, c in (modules or {}).items():
        g, b = c.get('G_S'), c.get('B_S')
        item = {'role': c.get('role'), 'G_S': g, 'B_S': b, 'share_pct': c.get('share_pct'),
                'Q': (abs(b) / g) if (g and b is not None and g > 1e-9 * abs(b)) else None,
                'C_F': (b / w) if (w and b and b > 0) else None,
                'L_H': (-1 / (w * b)) if (w and b and b < 0) else None,
                'Q_single_port1': c.get('Q_single_port1'), 'Q_single_port2': c.get('Q_single_port2')}
        if c.get('role') == 'gm':
            item.update(G_neg_S=c.get('G_neg_S'), gm_S=c.get('gm_S'), gload_S=c.get('gload_S'))
        out[name] = item
    return out


def dc_power_mw(entry):
    """The DC power of a scanned code in mW by the design rule (the ``power_dc`` of its rows), or None."""
    record, info = entry.get('record') or {}, entry.get('dc') or {}
    values, names, roles = record.get('dc_sources') or {}, info.get('sources') or {}, info.get('roles') or {}
    power = {}
    for instance, item in values.items():
        name = names.get(instance)
        if name is not None and isinstance(item.get('p_W'), (int, float)):
            power[name] = power.get(name, 0.0) + float(item['p_W'])
    total = R.design_power(power, roles)
    return None if total is None else total * 1e3


def scan_record(entry, design_dir, roles=None):
    """The vco.loopgain.v3 record ``tankscan_lab.scan`` gave for one code, from one entry of ``scan()['codes']``
    (keys and definitions of ``tankscan_lab.compat``).  ``roles``: the electrical roles of the scan (the port and
    the AC ties; default: read from the hints of the run)."""
    record = entry.get('record') or {}
    res = dict(record.get('point') or {})
    for key in ('schema', 'code'):
        res.pop(key, None)
    point = entry['point']
    port2 = bool(((entry.get('scan') or {}).get('ports') or {}).get('P2'))
    ok = bool(record.get('available')) and entry.get('status') == 'measured'
    rp = res.get('Rp_loaded_ohm') if ok else None
    gm = res.get('gm_ref_S')
    if port2:
        z21, ratio = res.get('Z21_off_re_ohm'), res.get('gate_ratio')
    else:
        z21, ratio = rp, 1.0
    if roles is None:
        roles = {}
        hints = (entry.get('receipt') or {}).get('hints')
        if hints and Path(hints).is_file():
            hinted = read_json(hints)
            roles = {'port': hinted.get('port'), 'ties': hinted.get('ties') or [], 'source': hinted.get('source') or {}}
    state = point['state']
    modes = [{'f_hz': m.get('f0_Hz'), 'margin': m.get('margin')} for m in (res.get('modes') or [])]
    return {'schema': LOOPGAIN, 'engine': 'tank-scan-lab', 'entry': 'measure.scan', 'generated_dir': str(design_dir),
            'f_hz': res.get('f0_Hz'), 'port': list(roles.get('port') or []),
            'reference_pair': (roles.get('source') or {}).get('reference_pair'),
            'merged': [{'node': a, 'to': b, 'amp_ratio': 1.0, 'phase_deg': 0.0} for a, b in roles.get('ties') or []],
            'valid': ok and bool(rp), 'warning': record.get('warning') if ok else (record.get('reason') or 'tank scan unavailable'),
            'Rp_diff_ohm': rp, 'Zoff_at_f': [rp, 0.0] if rp else None, 'Zon_at_f': None,
            'G_loss_S': res.get('G_loss_S'), 'G_neg_S': res.get('G_neg_S'), 'margin': res.get('margin'),
            'evaluated_at': 'tank resonance (Im Z11 = 0, Tank Scan Lab)', 'modes': modes,
            'terminal_gm': {'core': {'gm_ext': gm, 'gmb_ext': 0.0}} if gm is not None else {},
            'dc_power_mw': dc_power_mw(entry), 'gate_drain_ratio': ratio,
            'gm_sum_ext_S': gm, 'gm_sum_op_S': 0,
            'gm_Rp_ext': (gm * rp) if (gm is not None and rp) else None,
            'Z21_ohm': z21, 'gm_Z21_ext': res.get('gain'), 'gm_Z21_op': None,
            'devices': {}, 'tsl': res, 'breakdown': _breakdown(record.get('modules'), res.get('f0_Hz')),
            'note': 'Tank Scan Lab through the measure-layer entry (measure.scan.scan) on the design testbench; '
                    'definitions in the Tank Scan Lab documentation.',
            'dc_sources': record.get('dc_sources'), 'tsl_api_version': (entry.get('scan') or {}).get('api_version'),
            'code': state.get('main'), 'codes': {k: v for k, v in state.items() if k != 'bias'},
            'bias': {'vdc': (state.get('bias') or {}).get('VDC'), 'vdd': point['condition']['supplies'].get('VDD')},
            'samples': None, 'receipt': entry.get('receipt_path')}


def scan_records(out, design_dir, roles=None):
    """{main code: record} of a ``scan()`` result (``scan_record``); a cancelled scan is an error."""
    if out.get('cancelled'):
        raise CompatError('the tank scan was cancelled')
    return {int(entry['point']['state']['main']): scan_record(entry, design_dir, roles) for entry in out['codes']}
