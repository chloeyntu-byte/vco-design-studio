"""HB / PN measurements of generated states through the testbench entry, with the record `launch simulate` left.

The delivery chain (delivery/flow.py: flow-measure, flow-sweep, flow-converge; calibration; the model check) measures
states of one candidate: the main codes of the regress, the (main, aux) grid of the calibration, the convergence
checks.  With the cell option ``measure_entry`` naming ``chain`` these are points of ``measure.tb.run_tests`` on the
candidate directory instead of one `launch simulate` per state:

    results, outs = run_states(candidate_dir, [state_dir, ...], qualify_steady=True, timeout_s=300)

Every state still has its generated directory (the record of the state: project, manifest, netlists as `launch
simulate` would run them); ``run_states`` asks the entry for all of them in one call per design directory and writes
for each the record directory ``<state>/simulation-<time>/`` with result.json (``compat.osc_result``), receipt.json
and links to the Spectre log and netlist in the point directory of the entry.  The solver runs on the design
directory (``<design>/measure/<TEST>/<key>/``): a state whose circuit or model netlist is not that of the design is
its own design.  A point that is asked again (a resumed step) comes from the cache of the entry.

Also here, shared by the design flow (autodesign/autosize.py) and the delivery chain: the phase-noise plausibility
policy on a result of the entry (``pn_recheck``), the start-up probe (``probe``), and the callbacks that keep a
``solver-process.json`` beside every solver process the entry starts (``process_hooks``), which is what the task
budget of the delivery flow counts.
"""
import datetime
import json
import os
import shutil
import time
from pathlib import Path

from ..kernel.common import read_json, write_json
from ..kernel.runner import SolverInterrupted
from . import compat as MC
from . import points as MP
from . import tb as MT

ENTRY_DIR = 'measure'              # <design directory>/measure: the point cache of the entry
RECORD = MC.OSC_RESULT             # schema of the receipt of a record directory
PROBE_STOP_NS = 30                 # the window of the start-up probe (simulator.probe_frequency)
PROBE_TIMEOUT_S = 120              # its time limit
PROCESS = 'vco.solver.process.v1'


class Refused(RuntimeError):
    """A solver process was not admitted (the budget of the caller); the point leaves nothing behind."""


def same_circuit(design_dir, generated_dir):
    """Are the circuit and model netlists of two generated directories the same files (their manifest hashes)?  Then
    the state of one is a point of the other."""
    try:
        a = read_json(Path(design_dir) / 'manifest.json').get('files') or {}
        b = read_json(Path(generated_dir) / 'manifest.json').get('files') or {}
    except (OSError, ValueError):
        return False
    return bool(a.get('circuit.scs')) and all(a.get(name) == b.get(name) for name in ('circuit.scs', 'models.scs'))


def with_noise(project):
    """Does a project ask for the noise analysis (`simulation.noise` is not False), as simulator.parse_result reads it?"""
    return (project.get('simulation') or {}).get('noise') is not False


def request(design_dir, generated_dir, project=None):
    """What the entry is asked for the state a generated directory netlists: {'test', 'design', 'out', 'point',
    'fidelity', 'analysis', 'noise', 'keep_raw'}.  The design directory is ``design_dir`` when the state has its
    circuit (``same_circuit``), else the generated directory itself; the point is the state in full
    (``points.own_point``); fidelity and analysis restate the analysis settings of the state's project
    (``compat.osc_settings``)."""
    from ..kernel.simulator import keep_psf
    dest = Path(generated_dir).resolve()
    project = project or read_json(dest / 'project.json')
    design = Path(design_dir).resolve() if design_dir is not None and same_circuit(design_dir, dest) else dest
    fidelity, analysis = MC.osc_settings(project)
    noise = with_noise(project)
    return {'test': 'OSC_PN' if noise else 'OSC_HB', 'design': str(design), 'out': str(design / ENTRY_DIR), 'generated': str(dest),
            'point': MP.own_point(MP.design_facts(dest)), 'fidelity': fidelity, 'analysis': analysis, 'noise': noise,
            'keep_raw': keep_psf(project)}


def harmonics_of(receipt):
    """HB harmonics of a record of this module from its receipt (the analysis settings the entry was asked with), or
    None when the receipt is not one."""
    try:
        return int(receipt['analysis']['profiles'][receipt['fidelity']]['harmonics'])
    except (KeyError, TypeError, ValueError):
        return None


# ------------------------------------------------------------------------------------------------- solver processes

def process_hooks(admit=None):
    """``before_run`` / ``after_run`` of an entry call that keep the receipt of every solver process in its run
    directory, as ``kernel.runner.run_bounded`` does for a solver it starts itself: ``solver-process.json``
    (vco.solver.process.v1) is written before the process starts (state ``reserved``; through the cell ledger in
    effect when there is one, kernel.solver_budget, which may refuse it) and gets its terminal state when the run of
    its point has ended (state, exit_code, stop_reason, start_epoch, elapsed_s, pid as far as the tool states it).
    ``admit(kind, cwd)`` is asked first; what it raises keeps the process from starting and nothing is written."""
    from ..kernel import solver_budget as SB

    def before(kind, cwd):
        if admit is not None:
            admit(kind, cwd)
        ledger = SB.current_path()
        if ledger:
            SB.SolverBudget(ledger).reserve(kind, cwd, ['measure-entry', kind])
            return
        write_json(Path(cwd) / 'solver-process.json', {'schema': PROCESS, 'kind': kind, 'cwd': str(Path(cwd).resolve()),
                                                       'argv': ['measure-entry', kind], 'reserved_epoch': time.time(),
                                                       'state': 'reserved'})

    def after(kind, cwd, record):
        path = Path(cwd) / 'solver-process.json'
        try:
            receipt = read_json(path)
        except (OSError, ValueError):
            return
        if receipt.get('state') != 'reserved':
            return
        receipt.update({k: record.get(k) for k in ('pid', 'exit_code', 'start_epoch', 'elapsed_s')})
        receipt.update(state=record.get('state') or 'finished', stop_reason=record.get('stop_reason'))
        if record.get('state') == 'failed':
            receipt['error'] = record.get('error') or 'the measure-layer call was interrupted'
        write_json(path, receipt)
        ledger = receipt.get('ledger')
        if ledger and receipt.get('reservation') and Path(ledger).is_file():
            SB.SolverBudget(ledger).settle(receipt)

    return {'before_run': before, 'after_run': after}


def started(receipt):
    """Does a ``solver-process.json`` stand for a solver process that was started?  A process the runner started
    itself has its pid; a process of a measure-layer entry may have none (Tank Scan Lab states no pid), so the
    terminal state decides: ``finished`` (however it stopped), or ``failed`` because the call around a started
    process was interrupted.  ``reserved`` (not started yet, or its caller died before the end was written),
    ``denied`` and a failed launch do not count.  For the receipts of ``run_bounded`` this is the same set as "has a
    pid": it sets the pid exactly when it reaches one of these states."""
    if receipt.get('pid') is not None:
        return True
    return receipt.get('state') == 'finished' or (receipt.get('state') == 'failed' and receipt.get('stop_reason') == 'interrupted')


# ------------------------------------------------------------------------------------------------- records

def link_files(out_dir, result):
    """The solver log and netlist of an entry measurement under the names the earlier run directory had
    (``spectre.log``, ``input.scs`` in the record directory): what reads the log of a result keeps reading it there.
    A link into the point cache of the entry (a copy where links fail)."""
    entry = result.get('entry') or {}
    for name, src in (('spectre.log', entry.get('log')), ('input.scs', entry.get('netlist'))):
        dst = Path(out_dir) / name
        try:
            if dst.is_symlink() or dst.exists():
                dst.unlink()
        except OSError:
            pass
        if not src or not Path(src).is_file():
            continue
        try:
            os.symlink(os.path.relpath(src, str(out_dir)), str(dst))
        except OSError:
            try:
                shutil.copy2(src, dst)
            except OSError:
                pass


def _record_dir(generated):
    while True:
        dest = Path(generated) / ('simulation-' + datetime.datetime.now().strftime('%Y%m%d-%H%M%S-%f'))
        try:
            dest.mkdir(parents=True, exist_ok=False)
            return dest
        except FileExistsError:
            time.sleep(0.001)


def _receipt(req, result, timeout_s, out_dir):
    entry = result.get('entry') or {}
    procs = entry.get('processes') or []
    code = next((p.get('returncode') for p in reversed(procs) if p.get('returncode') is not None), None)
    stop = 'timeout' if any(p.get('timeout') for p in procs) else 'cancelled' if any(p.get('cancelled') for p in procs) else None
    return {'schema': RECORD, 'generated_dir': req['generated'], 'graph_hash': result.get('graph_hash'),
            'entry': 'measure.tb.run_tests', 'test': req['test'], 'design_dir': req['design'], 'point': req['point'],
            'fidelity': req['fidelity'], 'analysis': req['analysis'], 'timeout_s': None if timeout_s is None else float(timeout_s),
            'key': entry.get('key'), 'entry_receipt': entry.get('receipt'), 'entry_receipt_sha256': entry.get('receipt_sha256'),
            'cwd': str(out_dir), 'exit_code': code, 'stop_reason': stop, 'stopped': True}


def write_record(req, result, timeout_s=None, out_dir=None):
    """Write the record directory of one measured state: ``<generated>/simulation-<time>/`` (or ``out_dir``) with
    result.json, receipt.json (the same receipt as in the result) and the links to the log and netlist of the entry.
    Sets ``path`` and ``receipt`` of the result and returns the path of result.json."""
    out_dir = Path(out_dir) if out_dir is not None else _record_dir(req['generated'])
    out_dir.mkdir(parents=True, exist_ok=True)
    result['path'] = str(out_dir)
    result['receipt'] = _receipt(req, result, timeout_s, out_dir)
    link_files(out_dir, result)
    write_json(out_dir / 'receipt.json', result['receipt'])
    write_json(out_dir / 'result.json', result)
    return out_dir / 'result.json'


def _single(out, record):
    """The part of a run_tests result that belongs to one point record."""
    digest = record.get('receipt_sha256')
    rows = [r for r in out.get('rows') or [] if digest and r.get('receipt_sha256') == digest]
    return {'rows': rows, 'points': [record], 'supply_roles': record.get('supply_roles') or {}, 'tool': out.get('tool'),
            'fixtures': out.get('fixtures') or {}}


def run_requests(reqs, *, lock=None, parallel=None, timeout_s=None, before_run=None, after_run=None, cancel_event=None,
                 log=None, runner=None, tb_request=None, cache=True):
    """The entry results of several requests (``request``): one ``run_tests`` call per design directory, test and
    analysis settings with all its points (they run in parallel there), returned per request in the order given as
    ``{'rows', 'points': [record], ...}``."""
    groups = {}
    for i, req in enumerate(reqs):
        name = json.dumps([req['design'], req['test'], req['fidelity'], req['analysis'], bool(req['keep_raw'])], sort_keys=True)
        groups.setdefault(name, []).append(i)
    outs = [None] * len(reqs)
    for members in groups.values():
        first = reqs[members[0]]
        extra = {} if tb_request is None else {'request': tb_request}
        out = MT.run_tests(first['design'], first['test'], [reqs[i]['point'] for i in members], out_dir=first['out'],
                           fidelity=first['fidelity'], analysis=first['analysis'], lock=lock, parallel=parallel,
                           timeout_s=timeout_s, keep_raw=first['keep_raw'], cancel_event=cancel_event, before_run=before_run,
                           after_run=after_run, log=log, runner=runner, cache=cache, **extra)
        MC.ended(out)
        for i, record in zip(members, out['points']):
            outs[i] = _single(out, record)
    return outs


def run_states(design_dir, states, *, qualify_steady=False, lock=None, parallel=None, timeout_s=None, before_run=None,
               after_run=None, cancel_event=None, log=None, recheck=True, runner=None, tb_request=None, on_rows=None,
               record_name=None):
    """Measure the states of several generated directories as points of the design ``design_dir`` (module docstring).

    states: generated directories (each netlists one state: codes, bias, supplies, temperature, analysis settings).
    qualify_steady: the delivery rule for SPCRTRF-15311 (``compat.osc_result``).
    lock, parallel, timeout_s, before_run, after_run, cancel_event, runner: as ``measure.tb.run_tests``.
    recheck: apply the phase-noise plausibility policy (``pn_recheck``: one more point of the design when a curve is
        not consistent).
    on_rows(rows, out, req): called with the rows of every entry result (the long table of the caller).
    record_name: a fixed name of the record directory below each state (default: ``simulation-<time>``, a new one for
        every measurement of the state, as `launch simulate` names its run directory).

    Returns ([result, ...], [request, ...]) in the order of ``states``; every result is written to its record
    directory (``result['path']``)."""
    reqs = [request(design_dir, dest) for dest in states]
    control = dict(lock=lock, parallel=parallel, timeout_s=timeout_s, before_run=before_run, after_run=after_run,
                   cancel_event=cancel_event, log=log, runner=runner, tb_request=tb_request)
    outs = run_requests(reqs, **control)
    results = []
    for req, out in zip(reqs, outs):
        if on_rows is not None:
            on_rows(out['rows'], out, req)
        result = MC.osc_result(out, req['generated'], noise=req['noise'], timeout_s=timeout_s, qualify_steady=qualify_steady)
        out_dir = _record_dir(req['generated']) if record_name is None else Path(req['generated']) / record_name
        result['path'] = str(out_dir)
        result['receipt'] = _receipt(req, result, timeout_s, out_dir)
        if recheck and result.get('status') == 'measured' and req['noise']:
            def again(f_hz, _req=req):
                second = dict(_req, point=dict(_req['point'], f_hz=f_hz))
                out2 = run_requests([second], **dict(control, parallel=1))[0]
                if on_rows is not None:
                    on_rows(out2['rows'], out2, second)
                return (MC.osc_result(out2, _req['generated'], noise=True, timeout_s=timeout_s, qualify_steady=qualify_steady),
                        out2['points'][0].get('run_dir'))
            pn_recheck(result, again, log=log)
        write_record(req, result, timeout_s, out_dir)
        results.append(result)
    return results, reqs


# ------------------------------------------------------------------------------------------------- policies

def pn_recheck(result, rerun, log=None):
    """The phase-noise plausibility policy of the earlier measurement (kernel.simulator._pn_plausible, pn_check) on a
    result of the entry: an inconsistent curve is measured once more with the frequency guess at the measured
    carrier (``rerun(f_hz)`` -> (result, run directory): another point of the same design, one more hb_pn process).
    A consistent recheck replaces the measurement (its ``entry`` and ``evidence`` with it); else, per offset, the
    consistent value of either run when the merged curve is consistent; else the result fails with failure_class
    'pn_anomaly'.  The first curve is kept in result['pn_check'].  Returns True when a recheck was asked for."""
    from ..kernel import pn_check
    from ..kernel.simulator import PN_OFFSETS, fom_db
    m = result['metrics']
    pn = pn_check.from_metrics(m)
    if len(pn) < len(PN_OFFSETS):
        return False
    first = pn_check.check(pn, m.get('frequency_hz'), m.get('power_mw'))
    if first['ok']:
        return False
    info = {'first': {'pn': {str(o): round(v, 3) for o, v in pn.items()}, 'anomalies': first['anomalies']}}
    result['pn_check'] = info
    if log:
        log('PN anomaly %s: rechecking' % [a['offset'] for a in first['anomalies']])
    second = None
    try:
        r2, where = rerun(float('%.6g' % (float(m['frequency_hz']) / 1e9)) * 1e9)
        info['recheck'] = {'path': where, 'status': r2.get('status'), 'error': r2.get('error')}
        if r2.get('status') == 'measured':
            second = r2
    except SolverInterrupted:
        raise
    except Exception as exc:  # noqa: BLE001 - a refused or failed recheck leaves the anomaly standing
        info['recheck'] = dict(info.get('recheck') or {}, error=str(exc)[:200])
    if second is not None:
        m2 = second['metrics']
        pn2 = pn_check.from_metrics(m2)
        c2 = pn_check.check(pn2, m2.get('frequency_hz'), m2.get('power_mw'))
        info['recheck'].update(pn={str(o): round(v, 3) for o, v in pn2.items()}, anomalies=c2['anomalies'])
        if c2['ok']:
            keep = {k: result[k] for k in ('path', 'receipt', 'pn_check') if k in result}
            result.update({k: v for k, v in second.items() if k != 'status'})
            result.update(keep)
            info['resolution'] = 'recheck'
            result['warnings'] = list(result.get('warnings') or []) + [
                'PN anomaly in the first run at %s Hz; recheck used' % [a['offset'] for a in first['anomalies']]]
            return True
        bad1 = {a['offset'] for a in first['anomalies']}
        bad2 = {a['offset'] for a in c2['anomalies']}
        if not bad1 & bad2 and len(bad1) < len(PN_OFFSETS) and len(bad2) < len(PN_OFFSETS):
            merged = {o: (pn2[o] if o in bad1 else pn[o]) for o in PN_OFFSETS}
            if pn_check.check(merged, m.get('frequency_hz'), m.get('power_mw'))['ok']:
                for o in bad1:
                    m['pn_%d_dbc_hz' % o] = m2['pn_%d_dbc_hz' % o]
                    m['fom_%d_db' % o] = fom_db(m2['pn_%d_dbc_hz' % o], m['frequency_hz'], o, m['power_mw'])
                info['resolution'] = 'merged'
                info['replaced_offsets'] = sorted(bad1)
                result['warnings'] = list(result.get('warnings') or []) + ['PN anomaly at %s Hz replaced by the recheck' % sorted(bad1)]
                return True
    info['resolution'] = 'failed'
    result['metrics_suspect'] = {k: m.pop(k) for k in list(m) if k.startswith('pn_') or k.startswith('fom_')}
    result['failure_class'] = 'pn_anomaly'
    result['status'] = 'failed'
    result['error'] = 'PN anomaly at %s Hz in the measurement and its recheck (pn_check); not used' % sorted(
        a['offset'] for a in first['anomalies'])
    return True


def probe(generated_dir, out_dir=None, *, lock=None, before_run=None, after_run=None, cancel_event=None, runner=None,
          tb_request=None, stop_ns=PROBE_STOP_NS, timeout_s=PROBE_TIMEOUT_S, on_rows=None):
    """The start-up probe through the entry: the OSC_START test of a generated design at its own state (the transient
    of the earlier probe: 30 ns), one ``probe`` process; the record of ``simulator.probe_frequency``
    (``compat.probe_record``), also written to ``<out_dir>/probe.json`` (default ``<generated>/probe``).  A probe
    of the same directory asked again comes from the cache of the entry."""
    gen = Path(generated_dir)
    out_dir = Path(out_dir) if out_dir is not None else gen / 'probe'
    fidelity, analysis = MC.osc_settings(read_json(gen / 'project.json'))
    analysis = dict(analysis, start_stop_ns=stop_ns)
    extra = {} if tb_request is None else {'request': tb_request}
    try:
        out = MT.run_tests(gen, 'OSC_START', [{}], out_dir=out_dir / ENTRY_DIR, fidelity=fidelity, analysis=analysis, lock=lock,
                           timeout_s=timeout_s, before_run=before_run, after_run=after_run, cancel_event=cancel_event,
                           runner=runner, **extra)
        MC.ended(out)
        if on_rows is not None:
            on_rows(out['rows'], out, {'test': 'OSC_START', 'design': str(gen), 'generated': str(gen)})
        record = MC.probe_record(out)
    except MT.MeasureError as exc:
        record = {'status': 'failed', 'error': 'probe produced no result (%s)' % str(exc)[:160]}
    try:
        write_json(out_dir / 'probe.json', record)
    except OSError:
        pass
    return record
