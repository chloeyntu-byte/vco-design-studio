"""Diagnosis and next-action state machine for a design task.

`diagnose()` turns one measured (or failed) result into symptom codes with numbers and concrete
parameter suggestions; `next_action()` looks at the whole task and returns the single next required
step, the exact commands, the diagnosis, and the knowledge cards that apply (pushed just-in-time and
recorded as a consult receipt in the task).
"""
from __future__ import annotations

import math
from pathlib import Path

from ..kernel.common import optional, read_json, sha256

OFFSETS = (10000, 100000, 1000000, 10000000)
AMP_LOW_FRAC = 0.4         # differential peak below 0.4*VDD -> current/loss limited
FLICKER_SLOPE = 25.0       # dB/dec between 100k and 1M above this -> 1/f^3 corner above ~100 kHz



def recipe_step(project):
    from ..kernel.catalog import recipe
    return recipe(project['family'], project.get('variant'))['two_f']['step']

def _pn(m, off):
    v = m.get('pn_%d_dbc_hz' % off)
    return v if isinstance(v, (int, float)) and math.isfinite(v) else None


def diagnose(result, spec, project=None, band=None, at_center=None):
    """Return a list of {code, detail, suggestion?} for one result dict (result.json content).
    band: sorted measured frequencies of the same candidate; with >= 2 codes the frequency check uses
    the measured band center instead of this single code (endpoints are not mistaken for centering errors)."""
    out = []
    status = result.get('status')
    if status != 'measured':
        fc = result.get('failure_class') or ''
        err = result.get('error') or ''
        if fc == 'timeout' or 'timeout' in err.lower():
            ti = result.get('timeout_info') or {}
            where = (' (stopped in %s at %s of %s ns, %s s/ns)' % (ti.get('phase'), ti.get('tstab_ns_reached'), ti.get('tstab_ns'), ti.get('s_per_ns'))) if ti else ''
            out.append({'code': 'TIMEOUT', 'detail': err + where, 'suggestion': 'in tstab with time advancing: a slow start (low margin) or a costly circuit, raise the limit for this structure or the startup gain; in the HB phase: convergence, check tstab_ns, harmonics and that frequency_guess_ghz is near the real oscillation'})
        elif fc == 'pn_anomaly':
            out.append({'code': 'PN_ANOMALY', 'detail': err, 'suggestion': 'hbnoise curve inconsistent across offsets in the run and its recheck (pn_check): numerical, not a design result; remeasure with another HB guess (frequency_guess_ghz) or harmonics'})
        elif fc == 'no_oscillation' or 'oscillation' in err:
            out.append({'code': 'NO_OSC', 'detail': err, 'suggestion': 'small-signal loop gain too low or wrong HB guess: raise core_width_scale / bias (vdc), check frequency_guess_ghz, check tank loss (loss_scale) and bank switch loading'})
        else:
            out.append({'code': 'SOLVER_ERROR', 'detail': err, 'suggestion': 'read spectre.log in the run directory; most often a model-domain error (device size outside model limits) or HB non-convergence'})
        return out
    m = result['metrics']
    p = (project or {}).get('parameters', {})
    lo, hi = spec['frequency_band_hz']
    fc = (lo + hi) / 2
    f = m['frequency_hz']
    basis = 'the current controls'
    if band and len(band) >= 2:
        f = (band[0] + band[-1]) / 2
        basis = 'the measured band center (%d codes)' % len(band)
    if spec.get('band_mode') == 'center_tr' and spec.get('center_hz'):
        fc = spec['center_hz']
    rel = (f - fc) / fc
    # Fixed-band acceptance is edge coverage, not symmetry around its midpoint.
    from ..measure.metricrules import band_ok
    frequency_bad = (abs(rel) > spec.get('center_tolerance', .02)) if spec.get('band_mode') == 'center_tr' else (
        not band_ok(band, spec) if band and len(band) >= 2 else not lo <= f <= hi)
    if frequency_bad and (spec.get('band_mode') == 'center_tr' or not band or len(band) < 2):
        ratio = (f / fc) ** 2
        sug = {'LC_product_scale': round(ratio, 4)}
        if isinstance(p.get('L_scale'), (int, float)):
            sug['L_scale_if_C_kept'] = round(p['L_scale'] * ratio, 4)
        if isinstance(p.get('bank_cap_scale'), (int, float)):
            sug['bank_cap_scale_if_L_kept'] = round(p['bank_cap_scale'] * ratio, 4)
        out.append({'code': 'F_HIGH' if rel > 0 else 'F_LOW',
                    'detail': 'f=%.4f GHz vs target center %.4f GHz (%+.1f %%), from %s' % (f / 1e9, fc / 1e9, rel * 100, basis),
                    'suggestion': sug, 'note': 'single-code check until endpoints are measured' if basis == 'the current controls' else 'band-center check'})
    pw = m['power_mw']
    pmax = spec['power_max_mw']
    # the power spec holds at the band-center point (docs/RULES.md Power): an end code may draw more (per-code bias
    # table). at_center comes from the caller's measured set (metricrules.center_point); a lone result is judged by itself.
    if at_center is None:
        at_center = True
    if pw > pmax and (spec.get('power_scope') == 'every_code' or at_center):
        out.append({'code': 'P_HIGH', 'detail': 'P=%.3f mW > %.3f mW' % (pw, pmax),
                    'suggestion': {'current_scale': round(pmax / pw * 0.97, 4), 'how': 'lower tail bias vdc or core width; power ~ VDD*I'}})
    vdd = float(p.get('vdd') or spec.get('vdd_v') or 1.0)
    amp = m.get('amplitude_diff_peak_v')
    ctype, vmax = 'single', 2 * vdd
    gen = (result.get('receipt') or {}).get('generated_dir')
    if gen and (Path(gen) / 'graph.json').is_file():
        try:
            from ..kernel.magnetics import core_type
            ctype = core_type(read_json(Path(gen) / 'graph.json'))
            vmax = vdd if ctype == 'cmos' else 2 * vdd
        except Exception:
            pass
    if isinstance(amp, (int, float)) and amp > 0.9 * vmax:
        out.append({'code': 'AMP_VLIMIT', 'detail': 'differential peak %.3f V >= 0.9*%.2f V (%s core limit: %s)' % (amp, vmax, ctype, 'VDD' if ctype == 'cmos' else '2*VDD'),
                    'suggestion': 'near the voltage-limited regime: check waveform compression, periodic losses and PN before adding current; compare a lower-current or higher-Rp candidate by measured PN'})
    if isinstance(amp, (int, float)) and amp < AMP_LOW_FRAC * vmax:
        out.append({'code': 'AMP_LOW', 'detail': 'differential peak %.3f V < %.1f*%.2f V (%s core)' % (amp, AMP_LOW_FRAC, vmax, ctype),
                    'suggestion': 'current-limited or lossy tank: check bank off-state loading (bias resistor, switch size) with bank-ac, raise current if power allows, raise L (higher tank R)'})
    targets = {int(float(k)): v for k, v in (spec.get('pn_targets_dbc_hz') or {}).items()}
    failed = [o for o, target in targets.items() if _pn(m, o) is not None and _pn(m, o) > target]
    if failed:
        gaps = {str(o): round(_pn(m, o) - targets[o], 2) for o in failed}
        pn100k, pn1m, pn10m = _pn(m, 100000), _pn(m, 1000000), _pn(m, 10000000)
        slope = (pn100k - pn1m) if (pn100k is not None and pn1m is not None) else None
        detail = {'gaps_db': gaps, 'slope_100k_1M_db_per_dec': None if slope is None else round(-slope, 2)}
        if slope is not None and (pn100k - pn1m) > FLICKER_SLOPE:
            out.append({'code': 'PN_FLICKER', 'detail': detail,
                        'suggestion': 'flicker up-conversion dominates near the failing offset (1/f^3 region extends past 100 kHz): check core and tail noise contributions and test longer channel lengths where the binding permits'})
        else:
            out.append({'code': 'PN_THERMAL', 'detail': detail,
                        'suggestion': 'thermal-noise limited (~20 dB/dec): raise tank Q / swing (higher L at same f, fewer lossy switches), spend available power or compare catalog variants at the same operating point (launch select)'})
        nc = (result.get('noise_contributors_1m') or {}).get('classes') or {}
        if nc:
            dom = max(nc.items(), key=lambda kv: kv[1]['share'])
            table = {k: '%.0f%% (flicker %.0f%%)' % (v['share'] * 100, v['flicker_share'] * 100) for k, v in sorted(nc.items(), key=lambda kv: -kv[1]['share'])}
            if dom[0] == 'tail' and dom[1]['share'] > 0.4:
                out.append({'code': 'PN_TAIL', 'detail': {'contributors_1m': table},
                            'suggestion': 'tail current source dominates PN@1MHz' + (' (mostly flicker)' if dom[1]['flicker_share'] > 0.5 else '') + ': test a longer tail device or compare the direct-source variant at matched frequency and power'})
            elif dom[0] == 'bank' and dom[1]['share'] > 0.3:
                out.append({'code': 'PN_BANK', 'detail': {'contributors_1m': table},
                            'suggestion': 'switched-bank devices/bias resistors dominate: larger bias resistors, smaller switch Ron*C, fewer active units (check with bank-ac)'})
            elif dom[0] == 'core' and dom[1]['share'] > 0.5:
                out.append({'code': 'PN_CORE', 'detail': {'contributors_1m': table},
                            'suggestion': 'core devices dominate' + (' with large flicker share: test longer channel lengths' if dom[1]['flicker_share'] > 0.4 else ': raise tank swing/Q (L up), avoid deep triode, check gm margin is not excessive')})
            elif dom[0] == 'tank_loss' and dom[1]['share'] > 0.4:
                out.append({'code': 'PN_TANK', 'detail': {'contributors_1m': table},
                            'suggestion': 'tank loss dominates: magnetics Q is the limit (Q <= 30 rule at f0); check whether swing can be increased within the power and voltage limits'})
        if pw < 0.7 * pmax:
            out.append({'code': 'P_HEADROOM', 'detail': 'P=%.3f mW uses only %.0f %% of the budget while PN fails' % (pw, pw / pmax * 100),
                        'suggestion': {'current_scale_up_to': round(pmax / pw * 0.95, 3)}})
    gen = (result.get('receipt') or {}).get('generated_dir')
    if gen and (Path(gen) / 'graph.json').is_file():
        try:
            from ..kernel.magnetics import check_q
            qc = check_q(read_json(Path(gen) / 'graph.json'), m['frequency_hz'])
            if not qc['ok']:
                out.append({'code': 'MAG_Q_HIGH', 'detail': 'magnetic mode Q %.1f at f0 (includes the 1+|k| enhancement, k=%.2f) exceeds %.0f' % (qc['q_at_f0'], qc['k_max'], qc['limit']),
                            'suggestion': 'raise loss_scale (Q ~ 1/loss_scale) until Q <= limit; results above the limit do not qualify'})
        except Exception:
            pass
    for w in result.get('warnings', []) or []:
        if 'steady state' in w.lower():
            out.append({'code': 'STEADY_WARN', 'detail': w, 'suggestion': 'startup not proven by HB; for delivery run one transient startup check (simulation.save_startup_waveform=true) on the worst code'})
        elif 'model warning' in w.lower():
            out.append({'code': 'MODEL_WARN', 'detail': w, 'suggestion': 'inspect spectre.log CMI warnings: device near/outside model domain'})
    return out


def _latest_results(candidate):
    rows = []
    for file in candidate.get('results', []):
        try:
            rows.append((file, read_json(file)))
        except (OSError, ValueError):
            continue
    return rows


def next_action(workspace, state, launch='launch'):
    """Decide the next step. Returns a dict with action, commands, why, diagnosis, knowledge."""
    flow = optional('delivery.flow')     # the solver budget is read from the task of the delivery chain
    root = Path(workspace).resolve()
    spec = state['spec']
    W = str(root)
    usage = flow.budget_usage(state) if flow else {}
    remaining = usage.get('solver_processes_remaining')
    lo, hi = spec['frequency_band_hz']
    ctx = {'pdk': spec.get('pdk'), 'frequency_ghz': (lo + hi) / 2e9, 'power_mw': spec.get('power_max_mw')}
    lock = ''
    if state.get('completed'):
        return _pack(root, 'deliver', 'task is frozen; build the delivery package',
                     ['%s deliver %s' % (launch, W)], [], dict(ctx, stage='delivery'), usage)
    if remaining is not None and remaining <= 1:
        return _pack(root, 'wrap_up', 'solver budget nearly exhausted (%s left): freeze what is qualified or deliver the gap report' % remaining,
                     ['%s flow-status %s --brief' % (launch, W), '%s deliver %s --provisional' % (launch, W)], [], dict(ctx, stage='delivery'), usage)
    active = [c for c in state['candidates'] if c.get('disposition') != 'rejected']
    if not spec.get('budget', {}).get('solver_processes'):
        ctx['budget_warning'] = True
    if not active:
        return _pack(root, 'select', 'no active candidate: rank structures from measured data, then create a project with --spec',
                     ['%s select --spec %s/spec.json' % (launch, W) if (root / 'spec.json').exists() else '%s select --pdk %s --frequency-ghz %.3f --power-mw %s' % (launch, spec.get('pdk'), (lo + hi) / 2e9, spec.get('power_max_mw')),
                      '%s seed --task %s --family <family> --output <proj.json>   # sizing from the nearest measured design' % (launch, W),
                      '%s flow-add %s --project <proj.json> --reason "<evidence -> hypothesis>" --evidence <card/evidence id>' % (launch, W)],
                     [], dict(ctx, stage='selection'), usage)
    cand = active[-1]
    rows = _latest_results(cand)
    calibration = next((e for e in reversed(state.get('events', []))
                        if e.get('action') == 'calibration' and e.get('id') == cand['id']), None)
    # A selected LUT is authoritative. Otherwise use the latest nominal result per
    # resolved control state, excluding independent numerical rechecks and failed
    # calibration search trials (which are not an adopted domain).
    events = state.get('events', [])
    independent = {e.get('result') for e in events if e.get('action') == 'convergence_check'}
    if calibration and calibration.get('spec_pass'):
        report = read_json(calibration['report'])
        adopted = set(report['adopted_results'])
        rows = [(f, r) for f, r in rows if f in adopted]
    else:
        trials = {e.get('result') for e in events if e.get('action') == 'code_point' and e.get('calibration') and e.get('id') == cand['id']}
        nominal = {}
        for f, r in rows:
            if f not in independent and f not in trials:
                nominal[_controls(r)] = (f, r)
        rows = list(nominal.values())
    project = read_json(Path(cand['directory']) / 'project.json')
    cctx = dict(ctx, family=cand.get('family'))
    if not rows and calibration and recipe_step(project) == 'aux_per_code':
        return _pack(root, 'regress_all_codes', 'no adopted LUT from calibration; continue per-code calibration',
                     [lock + '%s flow-calibrate %s %s --codes all' % (launch, W, cand['id'])],
                     [], dict(cctx, stage='coverage'), usage)
    if not rows:
        return _pack(root, 'measure', 'candidate %s has no measurement yet' % cand['id'],
                     [lock + '%s flow-measure %s %s' % (launch, W, cand['id'])], [], dict(cctx, stage='characterization'), usage)
    file, last = rows[-1]
    band = sorted(r['metrics']['frequency_hz'] for _, r in rows if r.get('status') == 'measured')
    from ..measure.metricrules import assess_metrics
    diag = []
    worst = {}
    from ..measure.metricrules import center_point
    center_row = center_point([r for _, r in rows if r.get('status') == 'measured'], spec, lambda r: r['metrics'])
    for file_path, row in rows:
        controls = {k: v.get('value') for k, v in (row.get('registers') or {}).items()}
        diag.extend(dict(d, controls=controls, result=file_path) for d in diagnose(row, spec, project, band=band, at_center=row is center_row))
        if row.get('status') == 'measured':
            violations = assess_metrics(row.get('metrics', {}), spec)
            if violations:
                diag.append(dict(code='METRIC_FAIL', detail=violations, controls=controls, result=file_path))
            for ofs in spec.get('pn_targets_dbc_hz', {}):
                value = _pn(row['metrics'], int(ofs))
                if ofs not in worst or value is None or (worst[ofs]['value'] is not None and value > worst[ofs]['value']):
                    worst[ofs] = dict(value=value, result=file_path, controls=controls)
    cctx['worst_per_offset'] = worst
    picks = {x['result'] for x in worst.values()}
    ok_rows = [(f, r) for f, r in rows if r.get('status') == 'measured']
    if ok_rows:
        # the power acceptance point: the band-center point (every_code: the maximum-power point)
        if spec.get('power_scope') == 'every_code':
            picks.add(max(ok_rows, key=lambda x: x[1]['metrics']['power_mw'])[0])
        elif center_row is not None:
            picks.add(next(f for f, r in ok_rows if r is center_row))
    cctx['convergence_results'] = sorted(picks)
    codes = [d['code'] for d in diag]
    measured = [r for _, r in rows if r.get('status') == 'measured']
    if last.get('status') != 'measured':
        return _pack(root, 'fix_failure', 'last run failed (%s)' % ', '.join(codes),
                     ['inspect %s' % str(Path(file).parent / 'spectre.log'),
                      '%s project %s --variant %s --spec <spec> --set <param>=<value> --output <new.json>  then flow-add' % (launch, cand['family'], cand.get('variant'))],
                     diag, dict(cctx, stage='characterization', symptoms=codes), usage)
    fs = sorted(r['metrics']['frequency_hz'] for r in measured)
    from ..measure.metricrules import band_ok
    covers = band_ok(fs, spec)
    # swing is diagnostic (no fixed swing acceptance, docs/RULES.md Swing) unless the spec states an amplitude minimum
    hard = [c for c in codes if c in ('F_HIGH', 'F_LOW', 'P_HIGH', 'PN_FLICKER', 'PN_THERMAL', 'METRIC_FAIL') or (c == 'AMP_LOW' and spec.get('amplitude_min_v'))]
    upgrade = _upgrade_hint(spec, cand, last) if any(c.startswith('PN_') for c in codes) else None
    if upgrade:
        diag = diag + [upgrade]
    if hard:
        return _pack(root, 'improve', 'measured violations: %s' % ', '.join(codes),
                     ['apply the suggestion numbers below in a NEW project (launch project ... --spec ... --set k=v), flow-add it with --reason, then measure',
                      '%s select --task %s   # if the PN gap is larger than tuning can close, compare structures' % (launch, W),
                      '%s flow-mark %s %s rejected --reason "<why>"   # when abandoning this candidate' % (launch, W, cand['id'])],
                     diag, dict(cctx, stage='tuning', symptoms=codes), usage)
    if not covers and calibration and recipe_step(project) == 'aux_per_code':
        # a partial per-code calibration that does not cover the band yet: continue the calibration
        return _pack(root, 'regress_all_codes', 'per-code aux calibration does not cover the band yet: calibrate every main code',
                     [lock + '%s flow-calibrate %s %s --codes all' % (launch, W, cand['id'])],
                     diag, dict(cctx, stage='coverage', symptoms=codes or ['REGRESS_ALL_CODES']), usage)
    if not covers:
        bits = project['registers'].get('main', {}).get('bits', 4)
        return _pack(root, 'sweep_endpoints', 'single-point pass; measure the band endpoints (main=0 and main=%d) to check coverage' % (2 ** bits - 1),
                     ['echo \'[{"main":0},{"main":%d}]\' > %s/ends.json' % (2 ** bits - 1, W),
                      lock + '%s flow-sweep %s %s --codes %s/ends.json' % (launch, W, cand['id'], W)],
                     diag, dict(cctx, stage='coverage', symptoms=codes or ['PASS_POINT']), usage)
    bits = project['registers'].get('main', {}).get('bits', 4)
    mains = {int(((r.get('registers') or {}).get('main') or {}).get('value', -1)) for r in measured}
    missing = sorted(set(range(2 ** bits)) - mains)
    from ..kernel.catalog import recipe
    per_code_aux = recipe(project['family'], project.get('variant'))['two_f']['step'] == 'aux_per_code'
    calibrated = calibration and calibration.get('spec_pass') and calibration.get('main_codes_complete')
    if per_code_aux and (missing or not calibrated):
        return _pack(root, 'regress_all_codes', 'delivery calibrates aux independently at every main code with CM test and measured PN; jointly enforce the task spec',
                     [lock + '%s flow-calibrate %s %s --codes all' % (launch, W, cand['id'])],
                     diag, dict(cctx, stage='coverage', symptoms=codes or ['REGRESS_ALL_CODES'], missing_main_codes=missing), usage)
    if missing:
        return _pack(root, 'regress_all_codes', 'band covered at the representative codes; delivery regresses every main code (missing %d of %d)' % (len(missing), 2 ** bits),
                     ['write [{"main":m} for every missing m] to %s/all.json (tracking registers follow the recipe)' % W,
                      lock + '%s flow-sweep %s %s --codes %s/all.json' % (launch, W, cand['id'], W)],
                     diag, dict(cctx, stage='coverage', symptoms=codes or ['REGRESS_ALL_CODES'], missing_main_codes=missing), usage)
    if not _matched_convergence(cand, rows, state, spec):
        return _pack(root, 'converge', 'band covered and constraints met at the measured codes; add an intermediate-code sweep if max_step matters, then re-check worst points with different HB settings',
                     ['write adopted paths to %s/adopted.json and the deduplicated worst-per-target-offset plus power-acceptance (band-center) paths (convergence_results) to %s/picked.json' % (W, W),
                      lock + '%s flow-converge %s %s --results %s/picked.json' % (launch, W, cand['id'], W)],
                     diag, dict(cctx, stage='convergence'), usage)
    return _pack(root, 'freeze', 'convergence evidence exists; qualify the adopted grid',
                 ['%s flow-freeze %s %s --results %s/adopted.json --convergence %s/conv.json' % (launch, W, cand['id'], W, W),
                  '%s deliver %s' % (launch, W)],
                 diag, dict(cctx, stage='delivery'), usage)


def _controls(row):
    import json
    return json.dumps(row.get('registers') or {}, sort_keys=True)


def _matched_convergence(candidate, rows, state, spec):
    """Use freeze's actual evidence/settings comparison, never event existence alone."""
    from ..measure import metricrules
    directory = Path(candidate['directory'])
    try:
        manifest = read_json(directory / 'manifest.json')
        physical = manifest['physical_identity']
        circuit_hash = sha256(directory / 'circuit.scs')
    except (OSError, ValueError, KeyError):
        return False
    adopted = {str(Path(f).resolve()): r for f, r in rows if r.get('status') == 'measured'}
    center = metricrules.center_point(list(adopted.values()), spec, lambda r: r['metrics'])
    tolerances = dict(metricrules.CONVERGENCE_DEFAULTS, **spec.get('convergence_tolerances', {}))
    for e in reversed(state.get('events', [])):
        if e.get('action') != 'convergence_check' or e.get('id') != candidate['id']: continue
        original = str(Path(e.get('original', '')).resolve())
        if original not in adopted: continue
        try:
            baseline = metricrules._verify_result(original, physical, circuit_hash)
            check = metricrules._verify_result(e['result'], physical, circuit_hash)
            if metricrules.assess_metrics(check['result']['metrics'], spec): continue
            if adopted[original] is center and check['result']['metrics']['power_mw'] > spec['power_max_mw']: continue
            metricrules._compare_convergence(baseline, check, tolerances, spec)
            return True
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return False


def _pack(root, action, why, commands, diagnosis, ctx, usage):
    from .knowledge import consult
    stage = ctx.pop('stage', action)
    warn = ctx.get('budget_warning')
    k = consult(root, stage, {kk: vv for kk, vv in ctx.items() if kk not in ('budget_warning', 'worst_per_offset', 'convergence_results')})
    ctx.pop('budget_warning', None)
    out_warn = ['no solver budget in the spec: add "budget": {"solver_processes": N} so the flow can pace the work'] if warn else []
    return {'action': action, 'why': why, 'commands': commands, 'diagnosis': diagnosis, 'warnings': out_warn,
            'worst_per_offset': ctx.get('worst_per_offset', {}), 'convergence_results': ctx.get('convergence_results', []),
            'knowledge': k['cards'], 'budget': {k2: usage.get(k2) for k2 in ('solver_processes', 'solver_processes_remaining')},
            'note': 'Cards are pushed for this stage/symptom and recorded in knowledge/consults.jsonl; cite the card ids you act on in flow-add --evidence and DECISIONS.md.'}


def _upgrade_hint(spec, cand, result):
    """Compare the measured FoM with the lookup table: tune further or change family?"""
    try:
        from .select import rank
    except Exception:
        return None
    m = result.get('metrics') or {}
    targets = {int(float(k)): v for k, v in (spec.get('pn_targets_dbc_hz') or {}).items()}
    if 1000000 not in targets or 'fom_1000000_db' not in m:
        return None
    lo, hi = spec['frequency_band_hz']
    f0, p = (lo + hi) / 2, spec['power_max_mw']
    need_fom = -targets[1000000] + 20 * math.log10(f0 / 1e6) - 10 * math.log10(p)
    ranking = [r for r in rank(spec.get('pdk'), f0, p, targets[1000000], allow_aux=spec.get('allow_aux', True)) if r.get('fom_1m_worst')]
    if not ranking:
        return {'code': 'UPGRADE_UNKNOWN', 'detail': 'no lookup-table cells for this PDK', 'suggestion': 'use evidence-query near_misses and the architecture cards'}
    current = (cand.get('family'), cand.get('variant'))
    mine = next((r for r in ranking if (r['family'], r['variant']) == current), None)
    best = ranking[0]
    detail = {'needed_fom_at_full_power': round(need_fom, 2), 'measured_fom': round(m['fom_1000000_db'], 2),
              'table_best': {k: best.get(k) for k in ('family', 'variant', 'fom_1m_worst', 'nearest_cell', 'margin_db')},
              'table_current_family': {k: mine.get(k) for k in ('family', 'variant', 'fom_1m_worst', 'nearest_cell', 'margin_db')} if mine else None}
    reach = lambda r: r['fom_1m_worst'] >= need_fom - 0.5
    if mine and reach(mine) and m['fom_1000000_db'] < mine['fom_1m_worst'] - 1.0:
        sug = 'seed the current variant (%.1f dB nearby, need %.1f, measured %.1f): launch seed --task <task> --family %s --variant %s' % (
            mine['fom_1m_worst'], need_fom, m['fom_1000000_db'], *current)
    elif reach(best) and (best['family'], best['variant']) != current:
        sug = 'compare %s/%s (%.1f dB nearby, need %.1f): launch seed --task <task> --family %s --variant %s' % (
            best['family'], best['variant'], best['fom_1m_worst'], need_fom, best['family'], best['variant'])
    elif mine and m['fom_1000000_db'] < mine['fom_1m_worst'] - 1.0:
        sug = 'tune toward the table design (%.1f dB possible vs measured %.1f), but no catalog variant reaches the needed %.1f dB near this cell: agree a relaxed PN/power with the requester or report the gap' % (mine['fom_1m_worst'], m['fom_1000000_db'], need_fom)
    else:
        sug = 'no catalog variant in the table reaches the needed FoM (%.1f dB) near this cell: relax PN or power with the requester, or spend budget on the best variant (%s/%s, %.1f dB) and report the gap' % (need_fom, best['family'], best['variant'], best['fom_1m_worst'])
    return {'code': 'UPGRADE_CHECK', 'detail': detail, 'suggestion': sug}
