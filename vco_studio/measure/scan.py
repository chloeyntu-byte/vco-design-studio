"""Small-signal entry of the measure layer: the tank scan of Tank Scan Lab on the testbench of a generated design.

    out = scan(design_dir, [0, 8, 15], out_dir='runs/m')
    out['rows']       rows of the result long table (measure.results): per code f_res, rp, g_loss, g_neg, margin, gm,
                      gm_z21 ... and per module mod_g / mod_b / mod_c / mod_l / mod_q / mod_share
    out['codes']      per requested code: key, normalized point, run directory, receipt, status

The design's testbench netlist (``<design_dir>/tb.scs``) goes to ``caplab.api.scan`` together with role hints
(``tsl.hints.v1``): the tank port, port 2, common nodes, AC ties, the module of every instance, the testbench
parameters of every code and the condition.  Where those facts come from is one function (``design_roles``): today
the netlist analysis of ``tankscan_lab.design_model``; the ``electrical`` section and ``slots[]`` of packaged.json
replace it once Design Studio writes them.

A code is given as a main code or as a state ({'main': 0, 'aux': 11, 'bias': {'VDC': 0.61}}); what a state leaves
out is what the design itself netlists at that main code (measure.points).  The condition (process corner,
temperature, supplies) is the caller's; a process corner needs its model sections in ``pvt`` as for run_tests.

Results are reused per code (key: design identity + normalized point + evaluation frequency + Tank Scan Lab version);
only the codes without a result are simulated, together in one run.  A run whose solver crashed is repeated once.
"""
import hashlib
import json
import shlex
import shutil
import time
from pathlib import Path

from ..kernel.common import read_json, write_json
from . import points as P
from . import results as R
from . import tools
from .tb import CRASH_SIGNS, MeasureError, NOT_CACHED, _PointLock, process_models, site_lock

TEST = 'TANK_SCAN'
RECEIPT = 'vco.measure.receipt.v1'
CACHE_VERSION = 1
HINTS = 'tsl.hints.v1'
# categories of tankscan_lab.design_model -> categories of the hints
CATEGORY = {'tank_inductor': 'inductor', 'array_main': 'array_main', 'array_aux': 'array_aux', 'core': 'core',
            'bias': 'bias', 'fixed_cap': 'fixed_cap', 'other': 'other', 'cm_inductor': 'cm_inductor'}
SCALARS = ('f0_Hz', 'f0_LC_Hz', 'f_eval_Hz', 'Rp_LC_ohm', 'Rp_loaded_ohm', 'G_loss_S', 'G_neg_S', 'G_LC_S', 'G_core_load_S',
           'margin', 'gm_S', 'gm_Rp', 'gm_Z21', 'Z21_ohm', 'gate_ratio', 'Q_LC', 'Q_loaded', 'C_eff_F', 'L_eff_H',
           'module_sum_error')
MODULE_KEYS = ('G_S', 'B_S', 'C_F', 'L_H', 'Q', 'share_pct')
DEVICE_KEYS = ('gm_S', 'gds_S', 'id_A', 'vgs_V', 'vds_V', 'vth_V', 'vdsat_V')


# ------------------------------------------------------------------------------------------------- facts and hints

def design_roles(design_dir):
    """Electrical roles of a generated design for the scan: testbench instance of the DUT, tank port, port 2 (gates
    on another winding), common nodes, AC ties of a multi-core, the gm devices and the module of every top-level
    instance.  Source today: the netlist analysis ``tankscan_lab.design_model``."""
    from . import tankscan_lab
    model = tankscan_lab.design_model(Path(design_dir))
    nodes = model['port_nodes']
    modules = {}
    for category, names in model['groups'].items():
        if category == 'merge':
            continue                         # the merge wires are the ties
        modules[category] = {'category': CATEGORY[category], 'instances': list(names)}
    return {'dut': model['inst'], 'port': [nodes['CAL_P'], nodes['CAL_N']],
            'port2': [nodes['CAL_P2'], nodes['CAL_N2']] if model['port2'] else None,
            'common': [nodes[label] for label in model.get('extra_nets') or []],
            'ties': [[m['node'], m['to']] for m in model['merges']], 'modules': modules,
            'gm': list(modules.get('core', {}).get('instances', [])),
            'source': {'facts': 'tankscan_lab.design_model', 'reference_pair': model['reference_pair'],
                       'module_role': {g: r for g, r in model['module_role'].items() if g != 'merge'}}}


def code_parameters(project, mains):
    """{main code: testbench parameters} as the design netlists them (tankscan_lab.code_params); a code that changes
    the circuit, not only testbench parameters, cannot be scanned on the same netlist."""
    from . import tankscan_lab
    mains = sorted(set(int(m) for m in mains))
    per = tankscan_lab.code_params(project, mains)
    first = per[mains[0]]
    for main in mains[1:]:
        if per[main]['circuit'] != first['circuit']:
            raise MeasureError('code %d changes the circuit, not only testbench parameters' % main)
    return {main: {k: P._number(v) for k, v in per[main]['params'].items()} for main in mains}


def sections_map(nominal, corner):
    """{section of the nominal include: section at the corner} from two include lists of the same files in the same
    order ([{path, section}])."""
    if len(nominal) != len(corner):
        raise MeasureError('the corner has %d model includes, the design %d' % (len(corner), len(nominal)))
    out = {}
    for a, b in zip(nominal, corner):
        if str(a.get('path')) != str(b.get('path')):
            raise MeasureError('the corner changes a model file, not only its section: %s' % a.get('path'))
        if a.get('section') and a.get('section') != b.get('section'):
            if out.get(a['section'], b.get('section')) != b.get('section'):
                raise MeasureError('section %s maps to two sections' % a['section'])
            out[a['section']] = b['section']
    return out


def _same(a, b):
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return float(a) == float(b)
    return a == b


def point_parameters(point, facts, own):
    """Testbench parameters of one normalized point: what the design netlists at its main code (``own``) with the
    point's codes, bias and supplies."""
    params = dict(own)
    for name, row in facts['registers'].items():
        if row['variable'] in params or name in point['state']:
            params[row['variable']] = point['state'][name]
    params.update(point['state'].get('bias') or {})
    params.update(point['condition']['supplies'])
    params.update(point['params'])
    return params


def build_hints(roles, facts, code_points, per_code_params, *, f_eval=None, sections=None, frequency=None):
    """The ``tsl.hints.v1`` dictionary of a scan: the roles, the parameters of every code point (those that change
    with the code, and the main code), the parameters that are constant but differ from the design's testbench, the
    temperature when it differs, the section map of the process corner and the evaluation frequencies."""
    base = facts['parameters']
    names = sorted({k for params in per_code_params for k in params})
    vary = [k for k in names if any(not _same(params.get(k), per_code_params[0].get(k)) for params in per_code_params)]
    main = facts['registers'].get('main', {}).get('variable')
    keys = ([main] if main in names and main not in vary else []) + vary
    hints = {'schema': HINTS, 'dut': roles['dut'], 'gm': list(roles['gm']), 'port': list(roles['port']),
             'port2': list(roles['port2']) if roles.get('port2') else None, 'common': list(roles.get('common') or []),
             'ties': [list(t) for t in roles.get('ties') or []],
             'modules': {name: {'category': m['category'], 'instances': list(m['instances'])} for name, m in roles['modules'].items()},
             'per_code': [{k: params[k] for k in keys if k in params} for params in per_code_params],
             'source': dict(roles.get('source') or {}, tool='vco_studio.measure.scan', generated_dir=facts['design_dir'],
                            structure=facts['structure'])}
    cond = {}
    constant = {k: per_code_params[0][k] for k in names if k not in vary and k != main}
    changed = {k: v for k, v in constant.items() if k in base and not _same(base[k], v)}
    new = {k: v for k, v in constant.items() if k not in base}
    if new:
        raise MeasureError('the testbench has no parameter %s' % ', '.join(sorted(new)))
    if changed:
        cond['params'] = changed
    temps = {p['condition']['temp_c'] for p in code_points}
    if len(temps) != 1:
        raise MeasureError('one scan has one temperature')
    temp = temps.pop()
    if not _same(temp, facts['temp_c']):
        cond['temp'] = temp
    if sections:
        cond['sections'] = dict(sections)
    if cond:
        hints['conditions'] = cond
    if f_eval is not None:
        hints['f_eval'] = [float(x) for x in f_eval]
    if frequency:
        hints['frequency'] = dict(frequency)
    return hints


# ------------------------------------------------------------------------------------------------- rows

def rows_of(code, facts, point, *, fidelity='design', view='schematic', run_dir=None, tool=None, flags=(), stamp=None,
            failure=None):
    """Rows of one code record of a ``tsl.scan.v1`` result for one normalized point.  Returns (rows, names of numeric
    fields the vocabulary does not know)."""
    condition = point['condition']
    ok = bool(code.get('available')) and failure is None
    marks = list(flags) + (['warned'] if code.get('warning') else [])
    common = dict(design_id=facts['design_id'], block=facts.get('block'), structure=facts.get('structure'), pdk=facts.get('pdk'),
                  test=TEST, backend='tsl', view=view, fidelity=fidelity, state=point['state'], state_label=point['label'],
                  process=condition['process'], temp_c=condition['temp_c'], supplies=condition['supplies'],
                  corner=condition['corner'] or None, sample=condition.get('sample'), run_dir=str(run_dir) if run_dir else None,
                  tool=(tool or {}).get('tool'), tool_version=(tool or {}).get('version'), time=stamp,
                  flags=' '.join(marks) or None, qualified=ok,
                  # the frequency of a scan evaluated at a given frequency is a setting of the run, not of the DUT
                  params=dict(point['params'], **({'f_eval_hz': float(point['f_hz'])} if point.get('f_hz') is not None else {})))
    if not ok:
        return [R.row(metric='f_res', value=None, status='failed', failure_class=failure or 'no_resonance', **common)], []
    rows, unknown = [], []
    # a scan evaluated at a given frequency is told apart by params.f_eval_hz (the device operating points do not
    # depend on it and are left to the other scan)
    at = point.get('f_hz')
    for name in SCALARS:
        value = code.get(name)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or (at is not None and name == 'f_eval_Hz'):
            continue
        metric, factor, _qual = R.canonical(name, 'tankscan')
        rows.append(R.row(metric=metric, value=value * factor, **common))
    for name, record in sorted((code.get('modules') or {}).items()):
        module = R.module_name(name)
        for key in MODULE_KEYS:
            value = record.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            metric, factor, _qual = R.canonical(key, 'tankscan_module')
            rows.append(R.row(metric=metric, value=value * factor, module=module, **common))
        if record.get('role') == 'gm':
            for key, metric in (('G_neg_S', 'g_neg'), ('gm_S', 'gm')):
                if isinstance(record.get(key), (int, float)):
                    rows.append(R.row(metric=metric, value=record[key], module=module, **common))
    for path, record in sorted((code.get('devices') or {}).items() if at is None else []):
        for key in DEVICE_KEYS:
            value = record.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            metric, factor, _qual = R.canonical(key, 'tankscan_device')
            rows.append(R.row(metric=metric, value=value * factor, module='gm', qual={'device': path}, **common))
    known = set(SCALARS) | {'index', 'bracket_rel', 'gm_f0_S', 'f_ref_Hz', 'G_other_S'}
    unknown = sorted(k for k, v in code.items() if k not in known and isinstance(v, (int, float)) and not isinstance(v, bool))
    return rows, unknown


# ------------------------------------------------------------------------------------------------- execution

def crashed(run_dir):
    """True when a Spectre log below a Tank Scan Lab run directory shows a solver crash."""
    folder = Path(run_dir)
    if not folder.is_dir():
        return False
    for path in list(folder.rglob('spectre.log')) + list(folder.rglob('spectre.out')):
        try:
            text = path.read_text(errors='replace')
        except OSError:
            continue
        if any(sign in text for sign in CRASH_SIGNS):
            return True
    return False


def _prune(run_dir):
    for path in list(Path(run_dir).rglob('tsl.raw')):
        try:
            path.unlink()
        except OSError:
            pass
    for path in list(Path(run_dir).rglob('*.ahdlSimDB')):
        shutil.rmtree(path, ignore_errors=True)


def _lock_prefix(lock):
    """``lock`` as the lock prefix text of Tank Scan Lab: None = the site sim_lock_command (without one: the tool's
    own default), False or empty = none, a list = that prefix."""
    if lock is None:
        prefix = site_lock()
        return shlex.join(prefix) if prefix else 'auto'
    if lock is False or not lock:
        return 'none'
    return shlex.join(str(x) for x in lock)


def _site_solver():
    from ..kernel import site
    return site.spectre() or 'auto', site.cadence_env() or 'auto'


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _entry(folder, key):
    """The cached receipt of one code (None when there is none, it is another key or a result that is not kept)."""
    path = Path(folder) / 'receipt.json'
    if not path.is_file():
        return None
    try:
        receipt = read_json(path)
    except (OSError, ValueError):
        return None
    if receipt.get('schema') != RECEIPT or receipt.get('key') != key or receipt.get('failure_class') in NOT_CACHED:
        return None
    record = Path(folder) / 'code.json'
    if not record.is_file() or _sha256(record) != receipt.get('run_sha256'):
        return None
    return receipt


def scan(design_dir, codes, *, conditions=None, f_eval=None, out_dir, lock=None, pvt=None, fidelity='design',
         view='schematic', netlist=None, frequency=None, roles=None, cache=True, keep_raw=False, runner=None, log=None):
    """Tank scan of a generated design at several codes; see the module docstring.

    design_dir: generated directory of Design Studio.
    codes: main codes, or states ({'main': 0, 'aux': 11, 'bias': {'VDC': 0.61}}); one code point each.
    conditions: the condition of the whole scan: {'process', 'temp_c', 'supplies': {variable: volts}, 'corner'}.
    f_eval: evaluate at this frequency (Hz) instead of the resonance: one number, or one per code.
    out_dir: results and cache root (``<out_dir>/TANK_SCAN/...``).
    lock: lock prefix of the Spectre processes (argv list); None = the site sim_lock_command; False = none.  Tank Scan
        Lab takes the lock itself: do not wrap the call in the same lock.
    pvt: {'process': {corner: [{path, section}]}, 'nominal': {'corner': 'tt'}} for a process corner (as run_tests).
    netlist: another testbench netlist of the same design (default ``<design_dir>/tb.scs``).
    frequency: sweep options of the hints ({'start', 'stop', 'points', 'f_ref', ...}).
    roles: the electrical roles (default ``design_roles(design_dir)``).
    runner: replaces ``caplab.api.scan`` (tests).

    Returns {'rows': [...], 'codes': [...], 'tool': {...}, 'hints': path or None, 'run_dir': path or None}; ``codes``
    is in the order of the request, each with key, point, run_dir, receipt, receipt_path, status, failure_class,
    cached, retried."""
    if view not in R.VIEWS or fidelity not in R.FIDELITIES:
        raise MeasureError('unknown view or fidelity: %s / %s' % (view, fidelity))
    out_dir = Path(out_dir).resolve()
    root = out_dir / TEST
    root.mkdir(parents=True, exist_ok=True)
    facts = P.design_facts(design_dir)
    nominal = str(((pvt or {}).get('nominal') or {}).get('corner', P.NOMINAL)).lower()
    facts = dict(facts, process=nominal)
    identity = tools.identity('caplab')
    tool = {k: identity.get(k) for k in ('tool', 'version', 'commit', 'entry_sha256') if identity.get(k)}
    codes = list(codes)
    if not codes:
        raise MeasureError('no code to scan')
    if f_eval is not None and not isinstance(f_eval, (list, tuple)):
        f_eval = [f_eval] * len(codes)
    if f_eval is not None and len(f_eval) != len(codes):
        raise MeasureError('f_eval needs one frequency or one per code')
    code_points = []
    for index, code in enumerate(codes):
        state = dict(code) if isinstance(code, dict) else {'main': code}
        raw = {'state': state, 'condition': conditions or {}}
        if f_eval is not None:
            raw['f_hz'] = f_eval[index]
        point = P.normalize(raw, facts)
        if P.swept(point, facts):
            raise MeasureError('a scan code is one state: give one code point per code, not a list of codes')
        code_points.append(point)
    process = code_points[0]['condition']['process']
    models = process_models(pvt, process, nominal)
    sections = None
    if models is not None:
        binding = read_json(Path(facts['design_dir']) / 'binding.json')
        sections = sections_map(binding.get('model_includes') or [], models)
    netlist_path = Path(netlist).resolve() if netlist else Path(facts['design_dir']) / 'tb.scs'
    extra = {'sections': P.digest(sections) if sections else None, 'frequency': frequency or None,
             'netlist': _sha256(netlist_path) if netlist else None, 'roles': P.digest(roles) if roles else None}
    key_tool = dict(tool, measure=CACHE_VERSION)
    keys = [P.cache_key(facts, TEST, point, fidelity, key_tool, backend='tsl', view=view, extra=extra) for point in code_points]
    folders = {key: root / key[:24] for key in keys}
    run_key = P.digest(sorted(set(keys)))[:16]
    run_dir = hints_path = None
    with _PointLock(root / ('_run_' + run_key)):
        receipts = {key: (_entry(folders[key], key) if cache else None) for key in set(keys)}
        cached = {key for key, receipt in receipts.items() if receipt is not None}
        missing = [k for k in dict.fromkeys(keys) if k not in cached]
        if missing:
            todo = [code_points[keys.index(key)] for key in missing]
            mains = [p['state']['main'] for p in todo if 'main' in p['state']]
            own = code_parameters(facts['project'], mains) if mains else {}
            per_code = [point_parameters(p, facts, own.get(p['state'].get('main'), {})) for p in todo]
            roles = roles or design_roles(facts['design_dir'])
            f_list = [p['f_hz'] for p in todo] if f_eval is not None else None
            hints = build_hints(roles, facts, todo, per_code, f_eval=f_list, sections=sections, frequency=frequency)
            stamp = time.strftime('%Y%m%d-%H%M%S')
            (root / '_runs').mkdir(exist_ok=True)
            for serial in range(1000):
                base = root / '_runs' / ('%s-%s%s' % (run_key, stamp, '-%d' % serial if serial else ''))
                try:
                    base.mkdir()
                    break
                except FileExistsError:
                    continue
            else:
                raise MeasureError('no free run directory below %s' % (root / '_runs'))
            hints_path = base / 'hints.json'
            write_json(hints_path, hints)
            if runner is None:
                runner = tools.module('caplab', 'caplab.api').scan
            spectre, env_script = _site_solver()
            attempts, result = [], None
            for number in (1, 2):
                attempt = base / ('attempt%d' % number)
                t0 = time.time()
                error = None
                try:
                    result = runner(str(netlist_path), hints=hints, out=str(attempt), lock_prefix=_lock_prefix(lock),
                                    spectre=spectre, env_script=env_script, log=log)
                except (OSError, RuntimeError) as exc:
                    if type(exc).__name__ == 'ScanError':
                        raise MeasureError('Tank Scan Lab could not set up the scan: %s' % exc) from exc
                    result, error = None, '%s: %s' % (type(exc).__name__, exc)
                crash = crashed(attempt)
                ok = bool(result and result.get('ok'))
                attempts.append({'dir': attempt.name, 'status': 'completed' if ok else 'failed', 'crashed': crash,
                                 'error': error or (result or {}).get('error'), 'elapsed_s': round(time.time() - t0, 3)})
                if ok or not crash:
                    break
                if log:
                    log('TANK_SCAN %s: solver crash in %s, retrying once' % (run_key, attempt))
            last = attempts[-1]
            run_dir = base / last['dir']
            if not keep_raw:
                for row in attempts:
                    _prune(base / row['dir'])
            failure = None
            if not (result and result.get('ok')):
                failure = 'solver_crash' if last['crashed'] else ('infrastructure' if result is None else None)
            records = (result or {}).get('codes') or []
            shared = {k: (result or {}).get(k) for k in ('schema', 'api_version', 'mode', 'recognition', 'ports', 'modules',
                                                         'conditions', 'frequency', 'warnings', 'notes', 'error')}
            now = time.strftime('%Y-%m-%dT%H:%M:%S%z')
            for index, key in enumerate(missing):
                folder = folders[key]
                if folder.exists():
                    shutil.rmtree(folder, ignore_errors=True)
                record = dict(records[index]) if index < len(records) else {'available': False, 'reason': (result or {}).get('error') or last['error']}
                record.pop('point', None)          # the full engine record stays in the run directory
                write_json(folder / 'code.json', {'code': record, 'scan': shared})
                available = bool(record.get('available'))
                fclass = None if available else (failure or 'no_resonance')
                receipt = {'schema': RECEIPT, 'key': key, 'cache_version': CACHE_VERSION, 'test': TEST, 'backend': 'tsl', 'view': view,
                           'fidelity': fidelity, 'design': {k: facts[k] for k in ('design_id', 'graph_hash', 'design_dir', 'structure', 'pdk')},
                           'point': todo[index], 'tool': tool, 'attempts': attempts, 'retried': len(attempts) > 1,
                           'status': 'measured' if available else 'failed', 'failure_class': fclass,
                           'issues': [x for x in [record.get('reason')] if x], 'warnings': [x for x in [record.get('warning')] if x],
                           'degraded': bool(((result or {}).get('recognition') or {}).get('degraded')),
                           'scan_run': str(run_dir), 'hints': str(hints_path), 'index': index, 'netlist': str(netlist_path),
                           'run': 'code.json', 'run_sha256': _sha256(folder / 'code.json'), 'time': now}
                write_json(folder / 'receipt.json', receipt)
                receipts[key] = receipt
    rows, out_codes, seen = [], [], set()
    for key, point in zip(keys, code_points):
        receipt = receipts[key]
        folder = folders[key]
        record = read_json(folder / 'code.json')['code']
        flags = (['retried'] if receipt.get('retried') else []) + (['cached'] if key in cached else []) \
            + (['degraded'] if receipt.get('degraded') else [])
        failure = receipt['failure_class'] if receipt['status'] != 'measured' else None
        own, unknown = rows_of(record, facts, point, fidelity=fidelity, view=view, run_dir=receipt.get('scan_run'),
                               tool=receipt.get('tool'), flags=flags, stamp=receipt.get('time'), failure=failure)
        digest = _sha256(folder / 'receipt.json')
        for row in own:
            row['receipt_sha256'] = digest
        if key not in seen:
            rows += own
        seen.add(key)
        out_codes.append({'key': key, 'point': point, 'run_dir': receipt.get('scan_run'), 'receipt': receipt,
                          'receipt_path': str(folder / 'receipt.json'), 'receipt_sha256': digest, 'status': receipt['status'],
                          'failure_class': receipt['failure_class'], 'cached': key in cached, 'retried': bool(receipt.get('retried')),
                          'unmapped_fields': unknown, 'record': record})
    return {'rows': rows, 'codes': out_codes, 'tool': identity, 'fixtures': R._fixtures(rows), 'hints': str(hints_path) if hints_path else None,
            'run_dir': str(run_dir) if run_dir else None}
