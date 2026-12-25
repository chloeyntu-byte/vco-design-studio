"""Results of the two measure-layer entries in the form the design flow read before them.

The flow code switches to the entries one measurement at a time (flow option ``measure_entry``,
autodesign/flowopts.py); while both paths exist, the code after a measurement keeps reading the record of the earlier
measurement.  These functions build that record from an entry result, with the definitions of the earlier code:

    bank_rows(out, bank, codes)     run_tests(BANK_AC)  -> the rows of ``characterize.bank_ac`` that bankpre.summarize reads
    bias_curve(out)                 run_tests(BIAS_DC)  -> [(gate voltage, |current|)] of ``pvtdesign.Mirror``
    scan_records(out, design_dir)   scan()              -> {main code: the vco.loopgain.v3 record of ``tankscan_lab.scan``}
    gain_record(entry, design_dir)  scan(f_eval=...)    -> the vco.loopgain.v3 record of ``launch loopgain`` (loop gain at the HB frequency)
    cm_curves(out)                  run_tests(CM2F_AC)  -> the impedance curves of ``cmtest.scan`` per excitation, mode and aux code
    z2_record(out)                  run_tests(OSC_HB)   -> the large-signal 2f impedance record of ``cmtest.z2_return``
    osc_result(out, generated_dir)  run_tests(OSC_HB / OSC_PN) -> the result.json record of ``launch simulate``
    probe_record(out)               run_tests(OSC_START) -> the record of ``simulator.probe_frequency``
    osc_settings(project)           the analysis settings of a project (harmonics, tstab, oversample, oscic) as
                                    ``fidelity`` / ``analysis``

They go when the flow reads the rows themselves.
"""
import math
from pathlib import Path

from ..kernel.common import read_json
from ..kernel.runner import SolverInterrupted
from . import results as R

LOOPGAIN = 'vco.loopgain.v3'


class CompatError(RuntimeError):
    """An entry result does not hold what the earlier record needs."""


def ended(out):
    """Raise SolverInterrupted when an entry call (run_tests, scan) was cancelled. The points it returns as ``cancelled`` are not
    failed measurements: the cancel has to reach the caller of the flow, which ends the step as interrupted."""
    if out.get('cancelled'):
        raise SolverInterrupted('the measurement was cancelled')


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


# ------------------------------------------------------------------------------------------------- 2f return path

def _complex_curve(path):
    return [(float(x), complex(re, im)) for x, re, im in read_json(Path(path))['samples']]


def cm_curves(out):
    """The impedance curves of a CM2F_AC result (one point, the aux register swept or not) as ``cmtest.scan`` returns
    them: ``{'passive': {mode: {aux: [(f_hz, Z)]}}, 'active': {mode: {aux: curve}}}``; the differential tank mode of
    a swept design is ``passive['dm']``.  ``aux`` is the code of a swept aux register, None without a sweep.  A
    failed point is an error."""
    point = out['points'][0]
    if point['status'] != 'measured':
        raise CompatError('CM2F_AC failed (%s): %s' % (point.get('failure_class'), point.get('run_dir')))
    swept = isinstance((point['point']['state'] or {}).get('aux'), list)
    res = {'passive': {}, 'active': {}}
    for row in out['rows']:
        metric = row['metric']
        if metric not in ('zcurve_passive', 'zcurve_active', 'zcurve_dm') or not row.get('attachment'):
            continue
        aux = int(row['state']['aux']) if swept else None
        curve = _complex_curve(row['attachment'])
        if metric == 'zcurve_dm':
            res['passive'].setdefault('dm', {})[aux] = curve
        else:
            res[metric[len('zcurve_'):]].setdefault((row.get('qual') or {}).get('mode'), {})[aux] = curve
    if not res['passive'] and not res['active']:
        raise CompatError('CM2F_AC: no impedance curve in %s' % point.get('run_dir'))
    return res


def z2_record(out, mode=None):
    """The large-signal 2f return impedance of an OSC_HB result (one point) as ``cmtest.z2_return`` returns it:
    {'mode', 'f0_hz', 'v1_dm_v', 'z2_ohm', 'z2_phase_deg', 'z2': [re, im]} (``z2`` None when the test has no value;
    the 2f voltage and current the earlier record also listed are not outputs of the test).  A failed point is an
    error."""
    point = out['points'][0]
    if point['status'] != 'measured' and not unsteady(point):
        raise CompatError('OSC_HB failed (%s): %s' % (point.get('failure_class'), point.get('run_dir')))
    values = {}
    for row in out['rows']:
        if row['value'] is None:
            continue
        qual = row.get('qual') or {}
        if row['metric'] == 'z2' and qual.get('part') in ('mag', 'phase'):
            values['z2_' + qual['part']] = float(row['value'])
            mode = qual.get('mode') or mode
        elif row['metric'] in ('f0', 'amp_diff_peak') and not qual:
            values[row['metric']] = float(row['value'])
    if 'f0' not in values:
        raise CompatError('OSC_HB: no oscillation frequency in %s' % point.get('run_dir'))
    mag, phase = values.get('z2_mag'), values.get('z2_phase')
    z = None
    if mag is not None and phase is not None:
        z = complex(mag * math.cos(math.radians(phase)), mag * math.sin(math.radians(phase)))
    return {'mode': mode, 'f0_hz': values['f0'], 'v1_dm_v': values.get('amp_diff_peak'), 'v2_mode_v': None, 'i2_core_a': None,
            'z2_ohm': mag if z is not None else None, 'z2_phase_deg': phase if z is not None else None,
            'z2': [z.real, z.imag] if z is not None else None, 'entry': 'measure.tb OSC_HB', 'receipt': point.get('receipt_path')}


# ------------------------------------------------------------------------------------------------- oscillator (HB, PN, start)

OSC_OFFSETS = (10000, 100000, 1000000, 10000000)
OSC_MIN_AMP_V = 0.05               # the earlier measurement took a smaller differential fundamental for no oscillation
OSC_RESULT = 'vco.measure.run.v1'
MODEL_RANGE_CODE = 'CMI-2440'
GUESS_SIGN = 'initial frequency is not close to osc frequency'
PROFILE_HARMONICS = {'design': 7, 'delivery': 21, 'converge': 31}     # the analysis profiles of the suite testbench


def osc_settings(project):
    """(fidelity, analysis) of ``run_tests(OSC_HB / OSC_PN / OSC_START)`` for the analysis settings a project states
    (``simulation``: harmonics, tstab_ns, oversample, oscic), so the entry simulates with the numerics `launch simulate` netlists
    for it.  The fidelity is the profile of the suite with that number of harmonics (7 design, 21 delivery, 31
    converge; another number: the next profile below it), restated with the project's harmonics, tstab and,
    from 2 on, its HB oversampling (the generated testbench writes it from 2 on too); ``oscic``
    is passed when it is not the default ``lin``."""
    sim = project.get('simulation') or {}
    harmonics = int(sim.get('harmonics', 15))
    fidelity = 'design'
    for name in ('design', 'delivery', 'converge'):
        if harmonics >= PROFILE_HARMONICS[name]:
            fidelity = name
    profile = {'harmonics': harmonics, 'tstab_ns': sim.get('tstab_ns', 60)}
    if sim.get('oversample', 1) != 1:
        profile['oversample'] = sim['oversample']
    analysis = {'profiles': {fidelity: profile}}
    if str(sim.get('oscic', 'lin')) != 'lin':
        analysis['oscic'] = str(sim['oscic'])
    return fidelity, analysis


def unsteady(point):
    """Did the test fail the point only because the tstab transient ended without a detected steady state
    (SPCRTRF-15311, failure class ``steady_state``) while the HB itself converged?  The TB Generator fails such a
    point (the rule of the delivery measurements); the earlier design measurements (`launch simulate`, the CM test)
    did not look for the message and read the converged HB, and so do the records built here: the outputs of the
    point are there, only not qualified."""
    return point.get('status') == 'failed' and point.get('failure_class') == 'steady_state'


def _row_value(rows, metric, **qual):
    for row in rows:
        if row['metric'] == metric and row['value'] is not None and (row.get('qual') or {}) == qual:
            return float(row['value'])
    return None


def _log_text(files):
    text = ''
    for item in files:
        if item.get('log'):
            try:
                text += Path(item['log']).read_text(errors='replace')
            except OSError:
                pass
    return text


def _osc_failure(point, files, timeout_s):
    """(failure_class, error) of a failed OSC_HB / OSC_PN point in the words of `launch simulate` (simulator.run): a
    time limit, a device outside the model range (CMI-2440), no start (the linear IC found no growing mode, with or
    without an onset in tstab), a solver that ended with an error, else what the entry says."""
    from . import tb as MT
    own = point.get('failure_class')
    text = _log_text(files)
    code = next((f['returncode'] for f in reversed(files) if f.get('returncode') is not None), None)
    log = next((f['log'] for f in reversed(files) if f.get('log')), None) or point.get('run_dir')
    if own == 'timeout' or any(f.get('timeout') for f in files):
        return 'timeout', 'Solver timeout after %.0f s (raise --timeout or simplify the analysis)' % float(timeout_s or 0)
    if own == 'cancelled':
        return 'cancelled', 'Solver cancelled'
    if own == 'infrastructure':
        issues = ((point.get('receipt') or {}).get('issues') or ['no result'])
        return 'infrastructure', 'no result (lock or launch failure): %s' % str(issues[0])[:200]
    if MODEL_RANGE_CODE in text:
        return 'model_range', 'Device geometry outside the PDK model range (CMI-2440); see %s' % log
    if own == 'solver_crash':
        # the entry ran the point once more in a fresh directory and it crashed again
        signs = [s for s in MT.CRASH_SIGNS if s in text]
        return 'solver_error', 'Solver exited %s (solver crash, also in the retry of the measure entry: %s); see %s' % (
            code, '; '.join(signs) or 'exit status', log)
    lin = 'Linear IC: Fail to find out initial frequency' in text
    if code:
        if lin and 'onset of oscillations has not been detected' in text:
            return 'no_oscillation', ('No oscillation: linear IC found no growing mode and tstab saw no onset (startup gain '
                                      'too low); see %s' % log)
        if lin:
            return 'no_growing_mode', ('No growing mode at the DC point (linear IC) and HB failed: likely no oscillation '
                                       '(startup gain too low); see %s' % log)
        return 'solver_error', 'Solver exited %s; see %s' % (code, log)
    if own == 'no_oscillation':
        return 'no_oscillation', 'No qualified nonzero oscillation or positive total power'
    if own == 'steady_state':
        return 'steady_state', 'HB steady state failed (SPCRTRF-15311) and the test has no carrier output; see %s' % log
    issues = (point.get('receipt') or {}).get('issues') or []
    return 'parse_error', 'no result of the test (%s): %s' % (own or 'failed', str(issues[0])[:200] if issues else log)


def osc_evidence(point, files=None):
    """Hashes of what a result record of ``osc_result`` rests on in the point directory of the entry, by path
    relative to that directory (``entry.run_dir``): the receipt of the point (``receipt.json``; it names the hash of
    the run file), the run file with the outputs of the TB Generator (``attempt<n>/run.json``), and the Spectre log
    and netlist of the last solver process (``.../psf/spectre.out``, ``.../input.scs``).  The audit of a stored result
    (metricrules._verify_result) hashes these files again and re-reads the numbers from the run file.  {} for a point
    without a result (cancelled, refused)."""
    from ..kernel.common import sha256
    from . import tb as MT
    folder = Path(point.get('run_dir') or '')
    receipt = point.get('receipt') or {}
    if not receipt or not (folder / 'receipt.json').is_file():
        return {}
    names = ['receipt.json']
    if receipt.get('run'):
        names.append(str(receipt['run']))
    files = MT.solver_files(point) if files is None else files
    for key in ('log', 'netlist'):
        path = next((f[key] for f in reversed(files) if f.get(key)), None)
        if path:
            try:
                names.append(str(Path(path).resolve().relative_to(folder.resolve())))
            except ValueError:
                pass
    return {name: sha256(folder / name) for name in names if (folder / name).is_file()}


def osc_result(out, generated_dir, *, noise=True, timeout_s=None, qualify_steady=False):
    """The result record `launch simulate` wrote for one measurement (result.json of ``simulator.run``), from an
    OSC_PN (noise) or OSC_HB (no noise) result of one point; ``generated_dir`` is the generated directory of the
    measured state (its project gives the registers and the conditions of the record, its manifest the identity).

    The flow reads: status, error, failure_class; metrics frequency_hz, power_mw (the power of the design rule),
    amplitude_diff_peak_v, power_bank_logic_mw, pn_<offset>_dbc_hz and fom_<offset>_db at 10 k / 100 k / 1 M / 10 MHz
    (noise_simulated False without noise); registers; warnings (model warning, steady state not confirmed, in the
    earlier words); balance_1f; noise_contributors_1m (classes, groups, top instances); graph_hash,
    physical_identity, conditions.  A point the test completed is still `failed` / `no_oscillation` when its
    differential fundamental is below 50 mV or its power is not positive, as before; a point the test failed only
    for SPCRTRF-15311 (``unsteady``) is measured, as before, with the note in ``entry_warnings``; with
    ``qualify_steady`` (the delivery chain: docs/RULES.md Delivery testbench, chain._steady_of) such a point is a
    failed record of failure class ``steady_state``, as the test says.  ``evidence``: the hashes of the entry's files
    the record rests on (``osc_evidence``).  Also kept: supply_power_mw per
    source of the fixture (the names of the entry), ``harmonics`` (h2_ratio, h3_ratio, se_h2_ratio, cm_h2_v) and
    ``z2`` of the test, ``entry`` (test, key, receipt, run directory, flags) and ``entry_warnings`` (what the TB
    Generator itself warned).  ``path`` and ``receipt`` are set by the caller that owns the record directory."""
    from . import tb as MT
    gen = Path(generated_dir)
    point, rows = out['points'][0], out['rows']
    project, manifest = read_json(gen / 'project.json'), read_json(gen / 'manifest.json')
    files = MT.solver_files(point)
    diag = (point.get('diagnostics') or [{}])[0]
    result = {'status': 'failed'}
    f0, amp, power = _row_value(rows, 'f0'), _row_value(rows, 'amp_diff_peak'), _row_value(rows, 'power')
    roles = point.get('supply_roles') or {}
    supplies = {(r.get('qual') or {}).get('supply'): float(r['value']) for r in rows
                if r['metric'] == 'supply_power' and r['value'] is not None}
    late = unsteady(point) and f0 is not None and amp is not None
    refused = late and qualify_steady
    if refused:
        late = False
    if late and power is None:
        power = R.design_power(supplies, roles)          # the rows of a point the test failed carry no power / fom
    try:
        if refused:
            result['failure_class'] = 'steady_state'
            raise ValueError('No steady state within tstab (SPCRTRF-15311): the HB converged, the delivery rule does not '
                             'qualify the point; see %s' % (next((f['log'] for f in reversed(files) if f.get('log')), None)
                                                            or point.get('run_dir')))
        if point['status'] != 'measured' and not late:
            result['failure_class'], error = _osc_failure(point, files, timeout_s)
            raise ValueError(error)
        if f0 is None or amp is None:
            raise KeyError('no oscillation frequency or amplitude in the result of the test')
        if power is None:
            raise ValueError('Missing actual supply current (the test has no DC output for a source of the power rule)')
        if amp < OSC_MIN_AMP_V or power <= 0:
            raise ValueError('No qualified nonzero oscillation or positive total power')
        metrics = {'frequency_hz': f0, 'power_mw': power * 1e3, 'amplitude_diff_peak_v': amp}
        logic = [name for name in supplies if roles.get(name) == 'array_logic']
        if logic:
            metrics['power_bank_logic_mw'] = sum(supplies[name] for name in logic) * 1e3
        if not noise:
            metrics['noise_simulated'] = False
        else:
            for offset in OSC_OFFSETS:
                pn, fom = _row_value(rows, 'pn', offset_hz=float(offset)), _row_value(rows, 'fom', offset_hz=float(offset))
                if fom is None and late:
                    fom = R.figure_of_merit(f0, float(offset), pn, power)
                if pn is None or fom is None:
                    raise ValueError('Missing required PN offset %d' % offset)
                metrics['pn_%d_dbc_hz' % offset] = pn
                metrics['fom_%d_db' % offset] = fom
        warnings = [w for w in diag.get('warnings') or [] if w in (MT.MODEL_WARNING, MT.STEADY_WARNING)]
        result = {'status': 'measured', 'qualification': 'periodic_sample_not_full_band', 'metrics': metrics,
                  'supply_power_mw': {name: value * 1e3 for name, value in sorted(supplies.items())},
                  'registers': project['registers'], 'warnings': warnings}
        if diag.get('balance_1f'):
            result['balance_1f'] = diag['balance_1f']
        harmonics = {name: _row_value(rows, metric) for name, metric in (
            ('h2_ratio', 'h2_ratio'), ('h3_ratio', 'h3_ratio'), ('se_h2_ratio', 'se_h2_ratio'), ('cm_h2_v', 'cm_h2'))}
        result['harmonics'] = {k: v for k, v in harmonics.items() if v is not None}
        z2 = {(r.get('qual') or {}).get('part'): float(r['value']) for r in rows if r['metric'] == 'z2' and r['value'] is not None}
        if z2:
            result['z2'] = {'mag_ohm': z2.get('mag'), 'phase_deg': z2.get('phase')}
        if noise:
            table = next((r for r in rows if r['metric'] == 'noise_contrib' and r.get('attachment')
                          and (r.get('qual') or {}).get('offset_hz') == 1e6), None)
            try:
                c = read_json(Path(table['attachment']))
                result['noise_contributors_1m'] = {'classes': c['classes'], 'groups': c['groups'][:6],
                                                   'top_instances': c['top_instances'], 'offset_hz': c['offset_hz']}
            except Exception as exc:  # noqa: BLE001 - diagnostic only; never fails a measurement
                result['noise_contributors_1m'] = {'error': str(exc)[:200] or 'no noise table at 1 MHz'}
    except (ValueError, KeyError) as exc:
        result = {'status': 'failed', 'error': str(exc) if isinstance(exc, ValueError) else str(exc.args[0]),
                  **({'failure_class': result['failure_class']} if 'failure_class' in result else {})}
        if 'failure_class' not in result:
            result['failure_class'] = 'no_oscillation' if 'oscillation' in result['error'] else 'parse_error'
    extra = [w for w in diag.get('warnings') or [] if w not in (MT.MODEL_WARNING, MT.STEADY_WARNING)]
    if late:
        extra.append('HB_STEADY_STATE_FAILED: no steady state within tstab (SPCRTRF-15311), the HB converged; the test does not '
                     'qualify the point, the record reads it as the earlier measurement did')
    if extra:
        result['entry_warnings'] = extra
    par = project['parameters']
    result['graph_hash'] = manifest['graph_hash']
    result['physical_identity'] = manifest.get('physical_identity')
    result['conditions'] = {'vdd': par['vdd'], 'vdc': par['vdc'], 'temp_c': par['temp_c']}
    receipt = point.get('receipt') or {}
    result['entry'] = {'schema': OSC_RESULT, 'test': receipt.get('test'), 'fidelity': receipt.get('fidelity'), 'key': point.get('key'),
                       'run_dir': point.get('run_dir'), 'receipt': point.get('receipt_path'),
                       'receipt_sha256': point.get('receipt_sha256'), 'point': point.get('point'),
                       'cached': bool(point.get('cached')), 'retried': bool(point.get('retried')),
                       'entry_failure_class': point.get('failure_class'), 'tool': receipt.get('tool'),
                       'processes': [{k: f.get(k) for k in ('cwd', 'returncode', 'timeout', 'cancelled')} for f in files],
                       'log': next((f['log'] for f in reversed(files) if f.get('log')), None),
                       'netlist': next((f['netlist'] for f in reversed(files) if f.get('netlist')), None)}
    result['evidence'] = osc_evidence(point, files)
    return result


def guess_failure(result, log_text=None):
    """``simulator.is_guess_failure`` for a record of ``osc_result``: the solver ended with an error and its log says
    the frequency guess was not close to the oscillation."""
    if 'Solver exited' not in (result.get('error') or ''):
        return False
    if log_text is None:
        log = (result.get('entry') or {}).get('log')
        try:
            log_text = Path(log).read_text(errors='replace') if log else ''
        except OSError:
            log_text = ''
    return GUESS_SIGN in log_text


def probe_record(out):
    """The record of ``simulator.probe_frequency`` (the short start-up transient) from an OSC_START result of one
    point: {'status': measured | failed, 'frequency_hz', 'amplitude_v', 'error'}; measured when the test says the
    late window oscillates (``start_osc``; the earlier probe: at least three crossings and 20 mV)."""
    point, rows = out['points'][0], out['rows']
    if point['status'] != 'measured':
        return {'status': 'failed', 'error': 'probe transient failed (%s)' % (point.get('failure_class') or 'failed'),
                'run_dir': point.get('run_dir')}
    osc, f0, amp = _row_value(rows, 'start_osc'), _row_value(rows, 'start_f0'), _row_value(rows, 'start_amp')
    if not osc or not f0:
        return {'status': 'failed', 'error': 'no sustained oscillation in the probe window (amp %.3g V)' % (amp or 0.0),
                'amplitude_v': amp, 'run_dir': point.get('run_dir')}
    return {'status': 'measured', 'frequency_hz': f0, 'amplitude_v': amp, 'run_dir': point.get('run_dir'),
            'receipt': point.get('receipt_path')}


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


def gain_record(entry, design_dir, roles=None):
    """The vco.loopgain.v3 record ``launch loopgain`` gave for one design state, from one entry of ``scan()['codes']``
    evaluated at a given frequency (``f_eval``) or at the resonance: ``scan_record`` with where it was evaluated
    (``evaluated_at``: 'given f' as the earlier loopgain says it, or the tank resonance) and the frequency of the
    evaluation as ``f_hz``.  The flow reads gm_Z21_ext, Z21_ohm, gate_drain_ratio, gm_Rp_ext, margin, Rp_diff_ohm,
    valid, port and merged of it (autosize._gain_record); ``gm_Rp_op`` (the operating-point gm of the earlier
    loopgain) has no counterpart and is absent."""
    record = scan_record(entry, design_dir, roles)
    given = (entry.get('point') or {}).get('f_hz')
    if given is not None:
        record['evaluated_at'] = 'given f'
        record['f_eval_hz'] = float(given)
    record['measurement'] = 'tank scan at a given frequency' if given is not None else 'tank scan at the tank resonance'
    return record


def scan_records(out, design_dir, roles=None):
    """{main code: record} of a ``scan()`` result (``scan_record``); a cancelled scan is an error."""
    if out.get('cancelled'):
        raise CompatError('the tank scan was cancelled')
    return {int(entry['point']['state']['main']): scan_record(entry, design_dir, roles) for entry in out['codes']}
