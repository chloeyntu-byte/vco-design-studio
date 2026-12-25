"""Small-signal entry of the measure layer: the tank scan of Tank Scan Lab on the testbench of a generated design.

    out = scan(design_dir, [0, 8, 15], out_dir='runs/m')
    out['rows']       rows of the result long table (measure.results): per code f_res, rp, g_loss, g_neg, margin, gm,
                      gm_z21 ... and per module mod_g / mod_b / mod_c / mod_l / mod_q / mod_share
    out['codes']      per requested code: key, normalized point, run directory, receipt, status

The design's testbench netlist (``<design_dir>/tb.scs``) goes to ``caplab.api.scan`` together with role hints
(``tsl.hints.v1``): the tank port, port 2, common nodes, AC ties, the module of every instance, the testbench
parameters of every code and the condition.  Where those facts come from is one function (``design_roles``): today
the netlist analysis of ``tank_model.design_model``; the ``electrical`` section and ``slots[]`` of packaged.json
replace it once Design Studio writes them.

A code is given as a main code or as a state ({'main': 0, 'aux': 11, 'bias': {'VDC': 0.61}}); what a state leaves
out is what the design itself netlists at that main code (measure.points).  The condition (process corner,
temperature, supplies) is the caller's; a process corner needs its model sections in ``pvt`` as for run_tests.

Results are reused per code (key: design identity + normalized point + evaluation frequency + Tank Scan Lab version);
only the codes without a result are simulated, together in one run.  A run whose solver crashed is repeated once.

Sweep window: ``f_hint`` (default: the frequency guess of the design's testbench) gives the window
``f_hint / 6 .. f_hint x 6`` with 60
points per decade; ``frequency=`` overrides single items.

DC power: with Tank Scan Lab 1.3 every code carries the DC current and power of the testbench sources.  The rows
hold ``supply_power`` / ``supply_current`` per source and ``power_dc``, the sum over the sources of the design rule
(``results.POWER_ROLES``: core supply, bias source, register bit sources; not the array logic supply), with the
roles of the design (``points.supply_roles``).

Solver processes: ``before_run(kind, cwd)`` before each one (kind ``dc_ac``),
``after_run(kind, cwd, record)`` once each when it has ended, ``cancel_event`` and ``timeout_s`` as for ``run_tests``.  What no rule reads stays in the code record
(``<out_dir>/TANK_SCAN/<key>/code.json``, also ``codes[i]['record']``): the full engine record ``point`` with
``modes``, ``margin_f0``, ``gm_f0_S``, ``bracket_rel`` and the single-port Q of the modules.
"""
import hashlib
import json
import math
import shlex
import shutil
import time
from pathlib import Path

from ..kernel.common import read_json, write_json
from . import points as P
from . import results as R
from . import tools
from .tb import CRASH_SIGNS, LOCK_WAIT_S, MeasureError, NOT_CACHED, _PointLock, not_applicable, process_models, site_lock

TEST = 'TANK_SCAN'
RECEIPT = 'vco.measure.receipt.v1'
CACHE_VERSION = 2
HINTS = 'tsl.hints.v1'
SOLVER_KIND = 'dc_ac'                 # class of the scan's Spectre processes in the cell ledger
TSL_CONTROL = '1.3'                   # DC of the testbench sources, time limit, admission callback
WINDOW_SPAN = 6.0                     # the sweep runs from f_hint / 6 to f_hint x 6 ...
WINDOW_POINTS_PER_DECADE = 60         # ... with this many points per decade 
# categories of tank_model.design_model -> categories of the hints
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
    instance.  Source today: the netlist analysis ``tank_model.design_model``."""
    from . import tank_model
    try:
        model = tank_model.design_model(Path(design_dir))
    except tank_model.TankModelError as exc:
        raise MeasureError('tank scan: %s' % exc) from exc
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
            'source': {'facts': 'tank_model.design_model', 'reference_pair': model['reference_pair'],
                       'module_role': {g: r for g, r in model['module_role'].items() if g != 'merge'}}}


def code_parameters(project, mains):
    """{main code: testbench parameters} as the design netlists them (tank_model.code_params); a code that changes
    the circuit, not only testbench parameters, cannot be scanned on the same netlist."""
    from . import tank_model
    mains = sorted(set(int(m) for m in mains))
    per = tank_model.code_params(project, mains)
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


def window(f_hint):
    """Sweep options of a scan around a frequency hint: {'start', 'stop', 'points'}."""
    f_hint = float(f_hint)
    if not f_hint > 0 or not math.isfinite(f_hint):
        raise MeasureError('f_hint must be a positive frequency')
    start, stop = f_hint / WINDOW_SPAN, f_hint * WINDOW_SPAN
    return {'start': start, 'stop': stop, 'points': max(8, int(math.ceil(WINDOW_POINTS_PER_DECADE * math.log10(stop / start))))}


def sweep_options(facts, f_hint=None, frequency=None):
    """The ``frequency`` section of the hints: the window of ``f_hint`` (default: the frequency guess of the design's
    testbench; without either the tool's own default) with the caller's ``frequency`` items over it."""
    hint = f_hint if f_hint is not None else facts.get('f_guess_hz')
    out = window(hint) if hint else {}
    out.update(frequency or {})
    return out or None


def source_supplies(sources, facts):
    """{source instance of the testbench: supply name of the table} for the sources Tank Scan Lab reports
    ([{'name', 'nodes': [plus, minus]}]): a source on a supply or bias pin carries the name of that pin (VDD, VDDB,
    VDC), the bit sources of a register ``REG_<register>``; a source on any other net is left out."""
    pins = {}
    for name in list(facts.get('supplies') or {}) + list(facts.get('bias') or {}):
        pins[name] = name
    for name, row in (facts.get('registers') or {}).items():
        for pin in row.get('pins') or []:
            pins[pin] = 'REG_' + name
    out = {}
    for src in sources or []:
        nodes = src.get('nodes') or []
        if nodes and nodes[0] in pins:
            out[src['name']] = pins[nodes[0]]
    return out


def dc_rows(code, facts, common, sources):
    """Rows of the DC operating point of one code record: ``supply_power`` and ``supply_current`` per source (a
    register: the sum of its bit sources; the current counted positive into the design) and ``power_dc``, the power of
    the design rule.  Returns (rows, {'sources', 'roles_source', 'missing'}) - no rows without the DC values."""
    values = code.get('dc_sources')
    if not isinstance(values, dict) or not values:
        return [], None
    names = source_supplies(sources, facts)
    power, current = {}, {}
    for instance, item in sorted(values.items()):
        name = names.get(instance)
        if name is None or not isinstance(item.get('p_W'), (int, float)):
            continue
        power[name] = power.get(name, 0.0) + float(item['p_W'])
        current[name] = current.get(name, 0.0) - float(item.get('i_A') or 0.0)
    roles, origin = P.supply_roles(facts)
    rows = []
    for name in sorted(power):
        rows.append(R.row(metric='supply_power', value=power[name], qual={'supply': name}, **common))
        rows.append(R.row(metric='supply_current', value=current[name], qual={'supply': name}, **common))
    total = R.design_power(power, roles)
    if total is not None:
        rows.append(R.row(metric='power_dc', value=total, **common))
    missing = sorted(name for name, role in roles.items() if role in R.POWER_ROLES and name not in power)
    return rows, {'sources': names, 'roles': roles, 'roles_source': origin, 'missing': missing,
                  'unmapped': sorted(set(values) - set(names))}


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
            failure=None, sources=None):
    """Rows of one code record of a ``tsl.scan.v1`` result for one normalized point.  Returns (rows, names of numeric
    fields the vocabulary does not know).  ``sources``: the source table of the scan ([{'name', 'nodes'}]) for the
    rows of the DC operating point."""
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
    if at is None:
        # the DC operating point does not depend on the evaluation frequency either
        rows += dc_rows(code, facts, common, sources)[0]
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


RAW_FILES = ('tsl.raw', 'tank_scan_samples.json.gz')     # solver raw data and the samples Tank Scan Lab keeps for re-analysis


def _prune(run_dir):
    """Drop the raw data of a finished run (megabytes per scan): the results are in tsl_scan.json and the code
    records; netlists, logs and the plan stay."""
    for name in RAW_FILES:
        for path in list(Path(run_dir).rglob(name)):
            try:
                path.unlink()
            except OSError:
                pass
    for path in list(Path(run_dir).rglob('*.ahdlSimDB')):
        shutil.rmtree(path, ignore_errors=True)


def process_record(cwd, started, ended, seconds=None, result=None, last=False, interrupted=False):
    """How one Spectre process of a Tank Scan Lab run ended, for ``after_run`` (the fields of ``tb.process_record``).
    Tank Scan Lab keeps no exit status: a log that ends with zero errors is exit status 0, anything else None with
    ``ok`` False; the last process of a run that timed out or was stopped says so in ``stop_reason``.  ``seconds``: the
    time the tool measured for the process (its manifest), else the time between its admission and ``ended``."""
    try:
        clean = 'completes with 0 errors' in (Path(cwd) / 'spectre.log').read_text(errors='replace')
    except OSError:
        clean = False
    stop = None
    if not clean:
        if last and (result or {}).get('timed_out'):
            stop = 'timeout'
        elif last and (result or {}).get('stopped'):
            stop = 'cancelled'
        elif interrupted:
            stop = 'interrupted'
    return {'state': 'failed' if stop == 'interrupted' else 'finished', 'exit_code': 0 if clean else None, 'ok': clean,
            'stop_reason': stop, 'start_epoch': started, 'elapsed_s': float(seconds) if seconds is not None else max(0.0, ended - started),
            'pid': None}


def _lock_prefix(lock):
    """``lock`` as the lock prefix text of Tank Scan Lab: None = the site sim_lock_command (without one: the tool's
    own default), False or empty = none, a list = that prefix."""
    if lock is None:
        prefix = site_lock()
        return shlex.join(prefix) if prefix else 'auto'
    if lock is False or not lock:
        return 'none'
    return shlex.join(str(x) for x in lock)


def _manifest_runs(run_dir):
    """[{'folder', 'seconds', ...}] of the Spectre processes a finished Tank Scan Lab run lists in its manifest."""
    try:
        return list(read_json(Path(run_dir) / 'manifest.json').get('runs') or [])
    except (OSError, ValueError):
        return []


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
         view='schematic', netlist=None, frequency=None, roles=None, cache=True, keep_raw=False, runner=None, log=None,
         f_hint=None, before_run=None, cancel_event=None, timeout_s=None, after_run=None, post=None):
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
    f_hint: the frequency the resonances are expected around (Hz); the sweep is its window (``window``).  Default: the
        frequency guess of the design's testbench.
    frequency: sweep options of the hints ({'start', 'stop', 'points', 'f_ref', ...}); they override the window.
    roles: the electrical roles (default ``design_roles(design_dir)``).
    runner: replaces ``caplab.api.scan`` (tests).
    before_run: ``before_run(kind, cwd)`` is called before every Spectre process of the scan (kind ``dc_ac``; the
        scan and its refinement are one process each).  An exception it raises keeps the process from starting and
        leaves ``scan``; nothing is kept.
    after_run: ``after_run(kind, cwd, record)`` is called once for every Spectre process that started, when it has
        ended (``process_record``: state, exit_code, ok, stop_reason, start_epoch, elapsed_s, pid); what it raises is
        logged only.
    cancel_event: a ``threading.Event``; once set the running Spectre process is ended and the codes that were being
        simulated come back with status ``cancelled``, without rows and without a result to reuse.
    timeout_s: time limit of one Spectre process in seconds (with a lock prefix another LOCK_WAIT_S for its queue).
    post: a post-layout netlist package (measure.postnet).  The scan cancels the core of the generated circuit, which an
        extracted one does not have: every code comes back with the status ``skipped`` and nothing runs.

    Returns {'rows': [...], 'codes': [...], 'tool': {...}, 'hints': path or None, 'run_dir': path or None,
    'supply_roles': {...}, 'cancelled': bool, 'processes': n}; ``codes`` is in the order of the request, each with key,
    point, run_dir, receipt, receipt_path, status (measured | failed | cancelled), failure_class, cached, retried,
    record (the code record with the full engine record ``point``), dc (how the DC rows were formed)."""
    if post is not None:
        states = [dict(code) if isinstance(code, dict) else {'main': code} for code in codes]
        out = not_applicable(design_dir, TEST, [{'state': state, 'condition': conditions or {}} for state in states], fidelity=fidelity,
                             post=post, backend='tsl', metric='f_res')
        return dict(out, codes=out.pop('points'), hints=None, run_dir=None, processes=0)
    if view not in R.VIEWS or fidelity not in R.FIDELITIES:
        raise MeasureError('unknown view or fidelity: %s / %s' % (view, fidelity))
    if timeout_s is not None and (isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not timeout_s > 0):
        raise MeasureError('timeout_s must be a positive number of seconds')
    out_dir = Path(out_dir).resolve()
    root = out_dir / TEST
    root.mkdir(parents=True, exist_ok=True)
    facts = P.design_facts(design_dir)
    nominal = str(((pvt or {}).get('nominal') or {}).get('corner', P.NOMINAL)).lower()
    facts = dict(facts, process=nominal)
    identity = tools.identity('caplab')
    tool = {k: identity.get(k) for k in ('tool', 'version', 'commit', 'entry_sha256') if identity.get(k)}
    modern = tools.at_least(identity.get('version'), TSL_CONTROL)
    if (before_run is not None or timeout_s is not None or after_run is not None) and not modern:
        try:
            tools.require('caplab', TSL_CONTROL, 'the admission callback and the time limit of the scan', found=identity)
        except tools.ToolTooOld as exc:
            raise MeasureError(str(exc)) from exc
    frequency = sweep_options(facts, f_hint, frequency)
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
             'netlist': _sha256(netlist_path) if netlist else None, 'roles': P.digest(roles) if roles else None,
             'dc_sources': 'auto' if modern else None}
    key_tool = dict(tool, measure=CACHE_VERSION)
    keys = [P.cache_key(facts, TEST, point, fidelity, key_tool, backend='tsl', view=view, extra=extra) for point in code_points]
    folders = {key: root / key[:24] for key in keys}
    run_key = P.digest(sorted(set(keys)))[:16]
    run_dir = hints_path = None
    processes, stopped = 0, set()
    with _PointLock(root / ('_run_' + run_key)):
        receipts = {key: (_entry(folders[key], key) if cache else None) for key in set(keys)}
        cached = {key for key, receipt in receipts.items() if receipt is not None}
        missing = [k for k in dict.fromkeys(keys) if k not in cached]
        if missing and cancel_event is not None and cancel_event.is_set():
            stopped, missing = set(missing), []
        if missing:
            todo = [code_points[keys.index(key)] for key in missing]
            mains = [p['state']['main'] for p in todo if 'main' in p['state']]
            own = code_parameters(facts['project'], mains) if mains else {}
            per_code = [point_parameters(p, facts, own.get(p['state'].get('main'), {})) for p in todo]
            roles = roles or design_roles(facts['design_dir'])
            f_list = [p['f_hz'] for p in todo] if f_eval is not None else None
            hints = build_hints(roles, facts, todo, per_code, f_eval=f_list, sections=sections, frequency=frequency)
            if modern:
                hints['dc_sources'] = 'auto'           # DC current and power of every source of the testbench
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
            prefix = _lock_prefix(lock)
            refused, control = [], {}
            if cancel_event is not None:
                control['stop_event'] = cancel_event
            if timeout_s is not None:
                # a lock prefix queues inside the limit of Tank Scan Lab, so its wait is allowed for
                control['timeout'] = float(timeout_s) + (LOCK_WAIT_S if prefix != 'none' else 0)
            running = []                                # [run directory, admitted at] of the process that runs now

            def settle(ended=None, **how):
                # the processes of a scan run one after the other: the one before ends when the next is admitted
                runs = how.pop('runs', None) or []
                while running:
                    cwd, started = running.pop(0)
                    if after_run is None:
                        continue
                    seconds = next((row.get('seconds') for row in runs if str(row.get('folder')) == cwd), None)
                    try:
                        after_run(SOLVER_KIND, cwd, process_record(cwd, started, ended or time.time(), seconds, **how))
                    except Exception as exc:            # noqa: BLE001 - accounting never fails a measurement
                        if log:
                            log('after_run failed for %s: %s' % (cwd, str(exc)[:160]))
            if before_run is not None or after_run is not None:
                def admit(cwd):
                    settle()
                    if before_run is not None:
                        try:
                            before_run(SOLVER_KIND, cwd)
                        except BaseException as error:      # the caller refuses this process (a spent budget)
                            refused.append(error)
                            raise
                    running.append([str(cwd), time.time()])
                control['before_run'] = admit
            attempts, result = [], None
            halted = False
            for number in (1, 2):
                attempt = base / ('attempt%d' % number)
                t0 = time.time()
                error = None
                try:
                    result = runner(str(netlist_path), hints=hints, out=str(attempt), lock_prefix=prefix,
                                    spectre=spectre, env_script=env_script, log=log, **control)
                except (OSError, RuntimeError) as exc:
                    settle()
                    if refused:
                        raise refused[0]                # not a result of the scan: nothing is kept
                    if type(exc).__name__ == 'ScanError':
                        raise MeasureError('Tank Scan Lab could not set up the scan: %s' % exc) from exc
                    result, error = None, '%s: %s' % (type(exc).__name__, exc)
                except BaseException:
                    settle(interrupted=True)            # the call was interrupted
                    raise
                settle(result=result, last=True, runs=_manifest_runs(attempt))
                if refused:
                    raise refused[0]
                crash = crashed(attempt)
                ok = bool(result and result.get('ok'))
                processes += int((result or {}).get('processes') or 0)
                halted = bool((result or {}).get('stopped')) or (cancel_event is not None and cancel_event.is_set() and not ok)
                attempts.append({'dir': attempt.name, 'status': 'completed' if ok else 'failed', 'crashed': crash,
                                 'error': error or (result or {}).get('error'), 'elapsed_s': round(time.time() - t0, 3)})
                if ok or not crash or halted:
                    break
                if log:
                    log('TANK_SCAN %s: solver crash in %s, retrying once' % (run_key, attempt))
            last = attempts[-1]
            run_dir = base / last['dir']
            if not keep_raw:
                for row in attempts:
                    _prune(base / row['dir'])
            if halted:
                # cancelled: no receipt, nothing to reuse; the run directory stays for inspection
                stopped, missing = set(missing), []
                if log:
                    log('TANK_SCAN %s: cancelled' % run_key)
            failure = None
            if not (result and result.get('ok')):
                failure = 'solver_crash' if last['crashed'] else ('infrastructure' if result is None else
                                                                  'timeout' if result.get('timed_out') else None)
            records = (result or {}).get('codes') or []
            shared = {k: (result or {}).get(k) for k in ('schema', 'api_version', 'mode', 'recognition', 'ports', 'modules',
                                                         'conditions', 'frequency', 'warnings', 'notes', 'error',
                                                         'dc_sources', 'processes', 'runtime_s')}
            now = time.strftime('%Y-%m-%dT%H:%M:%S%z')
            for index, key in enumerate(missing):
                folder = folders[key]
                if folder.exists():
                    shutil.rmtree(folder, ignore_errors=True)
                record = dict(records[index]) if index < len(records) else {'available': False, 'reason': (result or {}).get('error') or last['error']}
                write_json(folder / 'code.json', {'code': record, 'scan': shared})
                available = bool(record.get('available'))
                fclass = None if available else (failure or 'no_resonance')
                receipt = {'schema': RECEIPT, 'key': key, 'cache_version': CACHE_VERSION, 'test': TEST, 'backend': 'tsl', 'view': view,
                           'fidelity': fidelity, 'design': {k: facts[k] for k in ('design_id', 'graph_hash', 'design_dir', 'structure', 'pdk')},
                           'point': todo[index], 'tool': tool, 'attempts': attempts, 'retried': len(attempts) > 1,
                           'timeout_s': timeout_s, 'solver_kind': SOLVER_KIND,
                           'status': 'measured' if available else 'failed', 'failure_class': fclass,
                           'issues': [x for x in [record.get('reason')] if x], 'warnings': [x for x in [record.get('warning')] if x],
                           'degraded': bool(((result or {}).get('recognition') or {}).get('degraded')),
                           'scan_run': str(run_dir), 'hints': str(hints_path), 'index': index, 'netlist': str(netlist_path),
                           'run': 'code.json', 'run_sha256': _sha256(folder / 'code.json'), 'time': now}
                write_json(folder / 'receipt.json', receipt)
                receipts[key] = receipt
    rows, out_codes, seen = [], [], set()
    for key, point in zip(keys, code_points):
        if key in stopped:
            out_codes.append({'key': key, 'point': point, 'run_dir': str(run_dir) if run_dir else None, 'receipt': None,
                              'receipt_path': None, 'receipt_sha256': None, 'status': 'cancelled', 'failure_class': 'cancelled',
                              'cached': False, 'retried': False, 'unmapped_fields': [], 'record': None, 'scan': None, 'dc': None})
            continue
        receipt = receipts[key]
        folder = folders[key]
        stored = read_json(folder / 'code.json')
        record, shared = stored['code'], stored.get('scan') or {}
        flags = (['retried'] if receipt.get('retried') else []) + (['cached'] if key in cached else []) \
            + (['degraded'] if receipt.get('degraded') else [])
        failure = receipt['failure_class'] if receipt['status'] != 'measured' else None
        own, unknown = rows_of(record, facts, point, fidelity=fidelity, view=view, run_dir=receipt.get('scan_run'),
                               tool=receipt.get('tool'), flags=flags, stamp=receipt.get('time'), failure=failure,
                               sources=shared.get('dc_sources'))
        digest = _sha256(folder / 'receipt.json')
        for row in own:
            row['receipt_sha256'] = digest
        if key not in seen:
            rows += own
        seen.add(key)
        out_codes.append({'key': key, 'point': point, 'run_dir': receipt.get('scan_run'), 'receipt': receipt,
                          'receipt_path': str(folder / 'receipt.json'), 'receipt_sha256': digest, 'status': receipt['status'],
                          'failure_class': receipt['failure_class'], 'cached': key in cached, 'retried': bool(receipt.get('retried')),
                          'unmapped_fields': unknown, 'record': record, 'scan': shared,
                          'dc': dc_rows(record, facts, {}, shared.get('dc_sources'))[1] if record.get('available') else None})
    return {'rows': rows, 'codes': out_codes, 'tool': identity, 'fixtures': R._fixtures(rows), 'hints': str(hints_path) if hints_path else None,
            'run_dir': str(run_dir) if run_dir else None, 'supply_roles': P.supply_roles(facts)[0],
            'cancelled': bool(stopped), 'processes': processes}
