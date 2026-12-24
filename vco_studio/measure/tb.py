"""Testbench entry of the measure layer: named tests of the VCO TB Generator on a generated design.

    out = run_tests(design_dir, 'OSC_PN', [{'state': {'main': 0}}, {'state': {'main': 15}}], out_dir='runs/m')
    out['rows']       rows of the result long table (measure.results), one per measured quantity
    out['points']     per requested point: key, normalized point, run directory, receipt, status

``design_dir`` is a generated directory of Design Studio.  Every point becomes one run of one test of the suite
testbench (OSC_HB, OSC_PN, OSC_START, CM2F_AC, BIAS_DC, BANK_AC, BANK_AC_<REGISTER>): the request of the design
(``tb_launch.build_request``) is restated at the point (codes, per-code bias, supplies, temperature, the model
sections of a process corner, the frequency hint), the TB Generator turns it into the suite spec, and its command-line
Spectre back end runs the test at the test defaults.  The outputs keep the names of the TB Generator in the run
result; the rows carry the canonical metric names (measure.results).

A result is reused when the same point of the same design is requested again at the same fidelity: the key is the
design identity + test + normalized point + fidelity + the TB Generator version + the fixture the request describes
(measure.points.cache_key, request_identity), the result lives in ``<out_dir>/<TEST>/<key>/``.  A point whose solver crashed (segmentation fault, internal error) is
run once more in a fresh directory and its rows are marked ``retried``.
"""
import concurrent.futures
import copy
import fcntl
import hashlib
import inspect
import json
import os
import re
import shutil
import time
from pathlib import Path

from ..kernel.common import read_json, write_json
from . import points as P
from . import results as R
from . import tools

RECEIPT = 'vco.measure.receipt.v1'
CACHE_VERSION = 1
LEVEL = 'suite'
OFFSETS = (1e4, 1e5, 1e6, 1e7)
PRIMARY = {'OSC_HB': 'f0', 'OSC_PN': 'f0', 'OSC_START': 'start_osc', 'CM2F_AC': 'z2f_passive_mag', 'BIAS_DC': 'bias_iref'}
BANK_TEST = 'BANK_AC'
# outputs that repeat a variable of the point or another output (the bank admittance is its C and G rows)
ECHOES = ('VCO_CM2F_EXC', 'VCO_BANK_F_Hz', 'VCO_BANK_Y_S')
# what a crashed solver leaves in its log or exit status (Spectre 18.1 ends at random with a segmentation fault)
CRASH_SIGNS = ('SIGSEGV', 'SPECTRE-18', 'Segmentation fault', 'Internal error found in spectre')
CRASH_CODES = (-11, 139)
NOT_CACHED = ('solver_crash', 'timeout', 'infrastructure')
PLACEHOLDER_LIBRARY = 'VCO_MEASURE'


class MeasureError(RuntimeError):
    pass


# ------------------------------------------------------------------------------------------------- request and spec

def base_request(design_dir, workspace, *, work=None, hierarchy=None):
    """The TB request of a generated design (Design Studio's tb_launch.build_request) for the command-line back end.  ``work``: the
    work library of a native export ({library, cds_lib, library_path}); the Spectre back end touches no library, so a
    placeholder below ``workspace`` stands in when none is given."""
    from ..kernel.common import optional
    from ..kernel.schematic_bus import interface_ports
    # the request builder belongs to Design Studio (the layer above): used when it is installed, else the caller
    # passes the request (run_tests request=)
    studio = optional('studio.tb_launch')
    if studio is None:
        raise MeasureError('the TB request of a design is built by Design Studio (tb_launch), which is not installed: '
                           'pass the request of the design as request=')
    build_request = studio.build_request
    gen, workspace = Path(design_dir).resolve(), Path(workspace).resolve()
    tbgen = tools.module('tbgen')
    classified = tbgen.classify_ports({'ports': interface_ports(read_json(gen / 'graph.json'))})['ports']
    if work is None:
        work = {'library': PLACEHOLDER_LIBRARY, 'cds_lib': str(workspace / 'cds.lib'),
                'library_path': str(workspace / 'oa' / PLACEHOLDER_LIBRARY)}
    known = inspect.signature(build_request).parameters
    extra = {'hierarchy': hierarchy} if hierarchy is not None and 'hierarchy' in known else {}
    return build_request(gen, workspace, classified, work, **extra)


def request_identity(request):
    """Digest of what a request says about the fixture and the structure (ports, sources, registers, models, the
    structure section, the start-up kick, the analysis defaults): part of the cache key, so a result is not reused
    after the request builder or a structure pack changes what is simulated.  Paths of this run (workspace, work
    library, generated directory) are left out."""
    keys = ('ports', 'buses', 'supplies', 'controls', 'registers', 'models', 'structure', 'initial_conditions', 'analysis',
            'temperature_c', 'variables')
    return P.digest({key: request.get(key) for key in keys})


def process_models(pvt, process, nominal):
    """Model includes of a process corner from the caller's ``pvt`` section ({'process': {corner: [{path, section}]}});
    None for the nominal corner without an entry."""
    table = (pvt or {}).get('process') or {}
    if process in table:
        rows = table[process]
        if not isinstance(rows, list) or not rows or any(not isinstance(r, dict) or not r.get('path') for r in rows):
            raise MeasureError('pvt.process/%s: a list of {path, section} is required' % process)
        return [dict(path=str(r['path']), **({'section': str(r['section'])} if r.get('section') else {})) for r in rows]
    if process == nominal:
        return None
    raise MeasureError('process corner %s: the caller gives its model sections in pvt.process (known: %s)'
                       % (process, ', '.join(sorted(table)) or 'none'))


def point_request(base, point, facts, *, pvt=None, offsets_hz=OFFSETS, analysis=None, workspace=None):
    """(request, overrides) of one normalized point: the design's request with the point's codes, bias, supplies and
    temperature as its variables, the model sections of its process corner as its models and the frequency hint as
    its frequency; a swept register stays at its first code in the request and is swept by an override."""
    request = copy.deepcopy(base)
    variables = request['variables']
    overrides = {}
    for name, row in facts['registers'].items():
        code = point['state'].get(name)
        if row['variable'] not in variables:
            if code is not None and code != row['default']:
                raise MeasureError('register %s has no testbench variable %s' % (name, row['variable']))
            continue
        if isinstance(code, list):
            variables[row['variable']] = code[0]
            overrides[row['variable']] = ' '.join(str(c) for c in code)
        else:
            variables[row['variable']] = code
    for group in (point['state'].get('bias') or {}, point['condition']['supplies']):
        for name, value in group.items():
            if name not in variables:
                raise MeasureError('the testbench has no variable %s' % name)
            variables[name] = value
    request['temperature_c'] = point['condition']['temp_c']
    nominal = str(((pvt or {}).get('nominal') or {}).get('corner', P.NOMINAL)).lower()
    models = process_models(pvt, point['condition']['process'], nominal)
    if models is not None:
        request['models'] = models
    request['analysis'] = dict(request['analysis'], offsets_hz=[float(x) for x in offsets_hz], **(analysis or {}))
    if point['f_hz'] is not None:
        request['analysis']['frequency_hz'] = point['f_hz']
    if workspace is not None:
        request['workspace'] = str(workspace)
    overrides.update(point['params'])
    return request, overrides


def test_meta(spec, test):
    """What the row conversion needs to know about a test of a suite spec (kept in the receipt)."""
    suite = spec['suite']
    row = next((t for t in suite['tests'] if t['name'] == test), None)
    if row is None:
        reason = next((x['reason'] for x in suite.get('excluded', []) if x['test'] == test), 'unknown test')
        raise MeasureError('test %s is not part of the testbench of this design: %s' % (test, reason))
    modes = (suite.get('structure') or {}).get('cm_modes') or []
    meta = {'test': test, 'design_mode': modes[0]['name'] if modes else None,
            'registers': {r['code_variable']: r['name'].replace('REG_', '', 1) for r in spec.get('registers', [])}}
    if 'points' in row:
        meta['excitations'] = [{'index': p['index'], 'excitation': p['excitation'], 'mode': p['mode']} for p in row['points']]
        meta['sweep_register'] = row.get('sweep_register')
    if row.get('fixture') == 'bank':
        meta['bank_register'] = 'main' if test == BANK_TEST else test[len(BANK_TEST) + 1:].lower()
    return meta


# ------------------------------------------------------------------------------------------------- rows

def _value(point, name):
    item = (point.get('outputs') or {}).get(name) or {}
    value = item.get('value')
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _samples(point, name):
    curves = ((point.get('output_waveforms') or {}).get(name) or {}).get('curves') or []
    return curves[0].get('samples') if curves else None


def classify_failure(point, crashed=False):
    """Failure class of a failed result point of the TB Generator."""
    if crashed:
        return 'solver_crash'
    text = ' | '.join(point.get('issues') or [])
    if 'timed out' in text:
        return 'timeout'
    if 'no usable carrier' in text:
        return 'no_oscillation'
    if 'HB_STEADY_STATE' in text:
        return 'steady_state'
    if 'DISK_LOW' in text:
        return 'infrastructure'
    if 'required analysis missing' in text or 'terminal summary' in text:
        return 'solver_error'
    return 'extract_error' if text else 'solver_error'


def _attach(folder, name, index, data):
    path = Path(folder) / 'curves' / ('%s_%03d.json' % (name, index))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, allow_nan=False) + '\n')
    return str(path)


def rows_of(result, facts, point, meta, *, fidelity, backend='spectre', view='schematic', run_dir=None, tool=None,
            flags=(), failure=None, stamp=None, attach=True):
    """Rows of one run result of the TB Generator (``vco-tbgen.run.v1``) for one normalized point.

    ``failure``: failure class of the run when it failed as a whole (a crash); ``attach``: write the curves and tables
    of the result below ``<run_dir>/curves`` and reference them (False: rows without attachments).  Outputs whose
    name the vocabulary does not know are listed in the second return value."""
    test = meta['test']
    condition = point['condition']
    common = dict(design_id=facts['design_id'], block=facts.get('block'), structure=facts.get('structure'), pdk=facts.get('pdk'),
                  test=test, backend=backend, view=view, fidelity=fidelity, process=condition['process'],
                  temp_c=condition['temp_c'], supplies=condition['supplies'], corner=condition['corner'] or None,
                  sample=condition.get('sample'), run_dir=str(run_dir) if run_dir else None,
                  tool=(tool or {}).get('tool'), tool_version=(tool or {}).get('version'), time=stamp,
                  flags=' '.join(flags) or None)
    variables_of = meta.get('registers') or {}
    swept = [name for name, row in facts['registers'].items() if isinstance(point['state'].get(name), list)]
    rows, unmapped = [], []
    run_points = result.get('points') or []
    for item in run_points:
        state = dict(point['state'])
        for var, name in variables_of.items():
            if name in swept and isinstance((item.get('variables') or {}).get(var), (int, float)):
                state[name] = int(round(item['variables'][var]))
        failed = (item.get('completion') or {}).get('state') != 'completed'
        fclass = (failure or classify_failure(item)) if failed else None
        label = point['label'] if not swept else P.state_label(state, facts['registers'])
        base = dict(common, state=state, state_label=label, qualified=not failed, failure_class=fclass)
        produced = len(rows)
        qual = {}
        prefix = None
        if 'excitations' in meta:
            index = (item.get('variables') or {}).get('CM2F_EXC')
            exc = next((e for e in meta['excitations'] if index is not None and e['index'] == int(round(index))), None)
            if exc is None:
                unmapped.append('CM2F_EXC=%r' % (index,))
                continue
            prefix = exc['excitation']
            qual = {} if prefix == 'dm' else dict(qual_name='mode', qual_value=exc['mode'])
        for name in sorted(item.get('outputs') or {}):
            value = _value(item, name)
            if name.startswith('VCO_CODE_') or name in ECHOES:
                continue
            if prefix is not None:
                metric = {'VCO_CM2F_Z2F_MAG_OHM': 'z2f_%s_mag', 'VCO_CM2F_Z2F_PHASE_DEG': 'z2f_%s_phase',
                          'VCO_CM2F_FRES_Hz': 'fres_%s', 'VCO_CM2F_ZRES_OHM': 'zres_%s', 'VCO_CM2F_Z_OHM': 'zcurve_%s'}.get(name)
                if metric is None:
                    unmapped.append(name)
                    continue
                metric = metric % prefix
                if prefix == 'dm':
                    metric = {'z2f_dm_mag': 'dm_z2f_mag', 'z2f_dm_phase': 'dm_z2f_phase', 'fres_dm': 'dm_fres', 'zres_dm': 'dm_zres'}.get(metric, metric)
                found = (metric, 1.0) + ((qual['qual_name'], qual['qual_value']) if qual else (None, None))
            else:
                found = R.canonical(name, 'tbgen')
            if found is None:
                unmapped.append(name)
                continue
            metric, factor, qname, qvalue = found
            extra = dict(qual_name=qname, qual_value=qvalue) if qname else {}
            if metric in ('z2_mag', 'z2_phase') and meta.get('design_mode'):
                extra = dict(qual_name='mode', qual_value=meta['design_mode'])
            samples = _samples(item, name)
            if samples is not None:
                if 'bank_register' in meta and metric in ('bank_c', 'bank_g', 'bank_q'):
                    f = (item.get('variables') or {}).get('VCO_BANK_F')
                    register = meta['bank_register']
                    for sample in samples:
                        code = int(round(sample[0]))
                        st = {register: code}
                        rows.append(R.row(metric=metric, value=sample[1], **dict(
                            base, state=st, state_label=P.state_label({'main': code}, {'main': facts['registers'][register]})
                            if register in facts['registers'] else None, module=register, qual_name='freq_hz', qual_value=f)))
                    continue
                if metric not in ('bias_iv', 'zcurve_passive', 'zcurve_active', 'zcurve_dm'):
                    continue                 # a curve the scalar outputs already summarize (the bank admittance)
                attachment = None
                if attach and run_dir:
                    attachment = _attach(run_dir, name, item.get('point_id', 0), {
                        'output': name, 'columns': ['x', 'real', 'imag'], 'variables': item.get('variables'), 'samples': samples})
                rows.append(R.row(metric=metric, value=None, attachment=attachment, **dict(base, **extra)))
                continue
            if value is None:
                continue
            if 'bank_register' in meta:
                f = (item.get('variables') or {}).get('VCO_BANK_F')
                extra = dict(qual_name='freq_hz', qual_value=f, module=meta['bank_register'])
                base_bank = dict(base, state={}, state_label='all')
                rows.append(R.row(metric=metric, value=value * factor, **dict(base_bank, **extra)))
                continue
            rows.append(R.row(metric=metric, value=value * factor, **dict(base, **extra)))
        for name, table in sorted((item.get('tables') or {}).items()):
            match = re.fullmatch(r'VCO_HBNOISE_CONTRIB_(\d+)MHz', name)
            if match is None or not isinstance(table, dict) or table.get('error'):
                continue
            attachment = None
            if attach and run_dir:
                attachment = _attach(run_dir, name, item.get('point_id', 0), table)
            rows.append(R.row(metric='noise_contrib', value=None, attachment=attachment, qual_name='offset_hz',
                              qual_value=float(match.group(1)) * 1e6, **base))
        if failed:
            primary = 'bank_c' if 'bank_register' in meta else PRIMARY.get(test, 'f0')
            have = {r['metric'] for r in rows[produced:] if r['value'] is not None}
            if primary not in have:
                rows.append(R.row(metric=primary, value=None, status='failed', **dict(base, **(
                    dict(module=meta['bank_register']) if 'bank_register' in meta else {}))))
    if not run_points:
        primary = 'bank_c' if 'bank_register' in meta else PRIMARY.get(test, 'f0')
        rows.append(R.row(metric=primary, value=None, status='failed', failure_class=failure or 'solver_error', qualified=False,
                          state=point['state'] if not swept else {}, state_label=point['label'], **common))
    return rows, sorted(set(unmapped))


# ------------------------------------------------------------------------------------------------- execution

def crashed(run_dir, result=None):
    """True when a solver process of a run directory of the TB Generator crashed: a crash sign in a Spectre log or
    standard output, or the exit status of a segmentation fault."""
    folder = Path(run_dir)
    if not folder.is_dir():
        return False
    for path in list(folder.rglob('command.json')):
        try:
            if json.loads(path.read_text()).get('returncode') in CRASH_CODES:
                return True
        except (OSError, ValueError):
            pass
    for path in list(folder.rglob('spectre.out')) + list(folder.rglob('stdout.log')):
        try:
            text = path.read_text(errors='replace')
        except OSError:
            continue
        if any(sign in text for sign in CRASH_SIGNS):
            return True
    return False


def _prune(run_dir):
    """Drop the raw solver data of a finished attempt: the outputs are in run.json; logs and netlists stay."""
    for psf in Path(run_dir).rglob('psf'):
        if not psf.is_dir():
            continue
        for path in psf.iterdir():
            if path.name == 'spectre.out':
                continue
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                try:
                    path.unlink()
                except OSError:
                    pass
    for path in list(Path(run_dir).rglob('*.ahdlSimDB')):
        shutil.rmtree(path, ignore_errors=True)


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class _PointLock:
    """One process (and thread) at a time works on a point directory; a second request waits and then reuses."""

    def __init__(self, folder):
        self.path = Path(folder) / '.lock'

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.stream = open(self.path, 'w')
        fcntl.flock(self.stream, fcntl.LOCK_EX)
        return self

    def __exit__(self, *_exc):
        fcntl.flock(self.stream, fcntl.LOCK_UN)
        self.stream.close()


def site_lock():
    """Lock prefix of the solver runs from the site profile (``sim_lock_command``, the Spectre form), or None."""
    from ..kernel import site
    lock = site.load().get('sim_lock_command')
    return [str(x) for x in lock] if isinstance(lock, (list, tuple)) and lock else None


def site_parallel():
    from ..kernel import site
    try:
        return max(1, int(site.load().get('sim_parallel') or 1))
    except (TypeError, ValueError):
        return 1


def _wrapper(lock):
    """``lock`` as the wrapper of the TB Generator's Spectre runs: None = the site ``sim_lock_command`` (when the
    site has none: the TB Generator's own default prefix), False or an empty list = no prefix (the caller holds the
    lock), a list = that prefix."""
    if lock is None:
        return site_lock()
    if lock is False:
        return []
    return [str(x) for x in lock]


def _load_cached(folder, key):
    path = Path(folder) / 'receipt.json'
    if not path.is_file():
        return None
    try:
        receipt = read_json(path)
    except (OSError, ValueError):
        return None
    if receipt.get('schema') != RECEIPT or receipt.get('key') != key or receipt.get('failure_class') in NOT_CACHED:
        return None
    run = Path(folder) / receipt.get('run', '')
    if not receipt.get('run') or not run.is_file() or _sha256(run) != receipt.get('run_sha256'):
        return None
    return receipt


def _run_point(job, ctx):
    """Run (or reuse) one point; returns its record with rows."""
    facts, test, fidelity = ctx['facts'], ctx['test'], ctx['fidelity']
    folder, key, point = job['folder'], job['key'], job['point']
    with _PointLock(folder):
        receipt = _load_cached(folder, key) if ctx['cache'] else None
        cached = receipt is not None
        if receipt is None:
            for name in ('receipt.json', 'request.json', 'curves'):
                stale = folder / name
                if stale.is_dir():
                    shutil.rmtree(stale, ignore_errors=True)
                elif stale.exists():
                    stale.unlink()
            for stale in folder.glob('attempt*'):
                shutil.rmtree(stale, ignore_errors=True)
            request, overrides = point_request(ctx['base'], point, facts, pvt=ctx['pvt'], offsets_hz=ctx['offsets_hz'],
                                               analysis=ctx['analysis'], workspace=folder)
            spec = ctx['to_spec'](request, completeness=LEVEL)
            meta = test_meta(spec, test)
            write_json(folder / 'request.json', request)
            attempts, result, failure = [], None, None
            for number in (1, 2):
                attempt = folder / ('attempt%d' % number)
                t0 = time.time()
                error = None
                try:
                    result = ctx['runner'](spec, test, corners=None, overrides=dict(overrides), profile=fidelity,
                                           output=str(attempt), parallel=ctx['inner_parallel'], wrapper=ctx['wrapper'],
                                           keep_raw=ctx['keep_raw'])
                except (OSError, RuntimeError) as exc:
                    result, error = None, '%s: %s' % (type(exc).__name__, exc)
                crash = crashed(attempt, result)
                status = (result or {}).get('status', 'failed')
                attempts.append({'dir': attempt.name, 'status': status, 'crashed': crash, 'error': error,
                                 'elapsed_s': round(time.time() - t0, 3), 'issues': list((result or {}).get('issues') or [])[:20]})
                if status == 'completed' or not crash:
                    break
                if ctx['log']:
                    ctx['log']('%s %s: solver crash in %s, retrying once' % (test, key[:12], attempt))
            last = attempts[-1]
            if result is None:
                failure = 'solver_crash' if last['crashed'] else 'infrastructure'
                result = {'schema': 'vco-tbgen.run.v1', 'backend': 'spectre', 'status': 'failed', 'test': test, 'points': [],
                          'issues': [last['error'] or 'no result']}
            elif result.get('status') != 'completed' and last['crashed']:
                failure = 'solver_crash'
            run_file = folder / last['dir'] / 'run.json'
            if not run_file.is_file():
                run_file.parent.mkdir(parents=True, exist_ok=True)
                write_json(run_file, result)
            if not ctx['keep_raw']:
                for row in attempts:
                    _prune(folder / row['dir'])
            run_points = result.get('points') or []
            classes = [failure or classify_failure(p) for p in run_points if (p.get('completion') or {}).get('state') != 'completed']
            receipt = {'schema': RECEIPT, 'key': key, 'cache_version': CACHE_VERSION, 'test': test, 'backend': ctx['backend'],
                       'view': ctx['view'], 'fidelity': fidelity, 'design': {k: facts[k] for k in ('design_id', 'graph_hash', 'design_dir', 'structure', 'pdk')},
                       'point': point, 'overrides': overrides, 'tool': ctx['tool'], 'spec_hash': result.get('spec_hash'),
                       'meta': meta, 'attempts': attempts, 'retried': len(attempts) > 1,
                       'status': 'measured' if result.get('status') == 'completed' else 'failed',
                       'failure_class': None if result.get('status') == 'completed' else (failure or (classes[0] if classes else 'solver_error')),
                       'issues': list(result.get('issues') or [])[:50], 'warnings': list(result.get('warnings') or [])[:50],
                       'run': '%s/run.json' % last['dir'], 'run_sha256': _sha256(run_file),
                       'time': time.strftime('%Y-%m-%dT%H:%M:%S%z')}
            write_json(folder / 'receipt.json', receipt)
        else:
            result = read_json(folder / receipt['run'])
        flags = (['retried'] if receipt.get('retried') else []) + (['cached'] if cached else [])
        # a failure of the run as a whole (crash, no solver, timeout) is the class of every failed row of the point
        failure = receipt['failure_class'] if receipt['failure_class'] in NOT_CACHED else None
        rows, unmapped = rows_of(result, facts, point, receipt['meta'], fidelity=fidelity, backend=ctx['backend'], view=ctx['view'],
                                 run_dir=folder, tool=receipt.get('tool'), flags=flags, failure=failure, stamp=receipt.get('time'),
                                 attach=True)
        digest = _sha256(folder / 'receipt.json')
        for row in rows:
            row['receipt_sha256'] = digest
    return {'key': key, 'point': point, 'run_dir': str(folder), 'receipt': receipt, 'receipt_path': str(folder / 'receipt.json'),
            'receipt_sha256': digest, 'status': receipt['status'], 'failure_class': receipt['failure_class'], 'cached': cached,
            'retried': bool(receipt.get('retried')), 'unmapped_outputs': unmapped, 'rows': rows}


def run_tests(design_dir, test, points, *, backend='spectre', fidelity='design', lock=None, parallel=None, out_dir,
              pvt=None, work=None, hierarchy=None, request=None, offsets_hz=OFFSETS, analysis=None, view='schematic',
              cache=True, keep_raw=False, runner=None, log=None):
    """Run one named test of the suite testbench at several points; see the module docstring.

    design_dir: generated directory of Design Studio.
    test: OSC_HB | OSC_PN | OSC_START | CM2F_AC | BIAS_DC | BANK_AC | BANK_AC_<REGISTER>.
    points: list of points (measure.points): state, condition, params, f_hz, label.
    backend: 'spectre' (the command-line back end of the TB Generator; the Maestro back end runs a materialized
        testbench and is not driven from here yet).
    fidelity: analysis profile of the suite: design | delivery | converge.
    lock: lock prefix of every Spectre process (argv list); None = the site sim_lock_command; False = none.
    parallel: points running at the same time (default: the site sim_parallel).
    out_dir: results and cache root; one directory per point, ``<out_dir>/<TEST>/<key>``.
    pvt: the caller's condition data: {'process': {corner: [{path, section}]}, 'nominal': {'corner': 'tt'}}.  A point
        at a process corner other than the nominal one needs its model sections here.
    work: work library of a native export for the request (default: a placeholder; the Spectre back end needs none).
    request: the TB request of the design (vco.tb-request.v1) when the caller has it; default: built with Design
        Studio's tb_launch.build_request.
    offsets_hz: phase-noise offsets; analysis: further fields of the request's ``analysis`` section.
    cache: reuse existing results of ``out_dir``; keep_raw: keep the raw solver data of the runs.
    runner: replaces ``vco_tbgen.spectre.run`` (tests).

    Returns {'rows': [...], 'points': [...], 'tool': {...}}; ``points`` is in the order of the request, each with
    key, point (normalized), run_dir, receipt, receipt_path, status, failure_class, cached, retried."""
    if backend != 'spectre':
        raise NotImplementedError('measure.run_tests drives the command-line Spectre back end; run the Maestro back end '
                                  'of a materialized testbench with the TB Generator (run --backend maestro)')
    if view not in R.VIEWS or fidelity not in R.FIDELITIES:
        raise MeasureError('unknown view or fidelity: %s / %s' % (view, fidelity))
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    facts = P.design_facts(design_dir)
    identity = tools.identity('tbgen')
    tool = {k: identity.get(k) for k in ('tool', 'version', 'commit', 'entry_sha256') if identity.get(k)}
    key_tool = dict(tool, measure=CACHE_VERSION)
    base = copy.deepcopy(request) if request is not None else base_request(design_dir, out_dir / '_request', work=work, hierarchy=hierarchy)
    nominal = str(((pvt or {}).get('nominal') or {}).get('corner', P.NOMINAL)).lower()
    request_module = tools.module('tbgen', 'vco_tbgen.request')
    if runner is None:
        runner = tools.module('tbgen', 'vco_tbgen.spectre').run
    fixture = request_identity(base)
    jobs, order = {}, []
    for raw in points:
        point = P.normalize(raw, dict(facts, process=nominal))
        models = process_models(pvt, point['condition']['process'], nominal)
        extra = {'offsets_hz': [float(x) for x in offsets_hz], 'analysis': analysis or {}, 'hierarchy': hierarchy,
                 'models': P.digest(models) if models is not None else None, 'request': fixture}
        key = P.cache_key(facts, test, point, fidelity, key_tool, backend=backend, view=view, extra=extra)
        if key not in jobs:
            jobs[key] = {'key': key, 'point': point, 'folder': out_dir / test / key[:24]}
        order.append((key, point))
    workers = max(1, int(parallel if parallel else site_parallel()))
    ctx = {'facts': facts, 'test': test, 'fidelity': fidelity, 'backend': backend, 'view': view, 'base': base, 'pvt': pvt,
           'offsets_hz': offsets_hz, 'analysis': analysis, 'to_spec': request_module.to_spec, 'runner': runner,
           'wrapper': _wrapper(lock), 'keep_raw': keep_raw, 'cache': cache, 'tool': tool, 'log': log,
           'inner_parallel': workers}
    todo = list(jobs.values())
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(workers, len(todo) or 1)) as pool:
        done = dict(zip([job['key'] for job in todo], pool.map(lambda job: _run_point(job, ctx), todo)))
    rows, records, seen = [], [], set()
    for key, point in order:
        record = dict(done[key])
        label, corner = point['label'], point['condition']['corner']
        own = record.pop('rows')
        if (label, corner) != (record['point']['label'], record['point']['condition']['corner']):
            # the same simulated point under another name: the rows carry the name of this request
            own = [dict(r, corner=corner or None, state_label=label if r.get('state_label') == record['point']['label'] else r.get('state_label'))
                   for r in own]
            record['point'] = point
        elif key in seen:
            own = []                  # requested twice under the same name: one set of rows
        seen.add(key)
        rows += own
        records.append(record)
    return {'rows': rows, 'points': records, 'tool': identity}
