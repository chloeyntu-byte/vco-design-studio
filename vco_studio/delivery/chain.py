"""The A-G chain steps around the cell design: PDK check before the design, the delivery
chain after it, and the managed side steps.

    pdk        C   resolve and check the PDK binding of the chosen structure (model files + hashes, device roles and
                   limits, bank switch model and logic level, supply limits, resistor model, native mapping)
    regress    G   the chosen design (design/chosen_project.json) becomes a flow candidate (flow-add, HB harmonics raised to
                   the delivery level flow.MEASURE_HARMONICS); every main code is measured (flow-sweep, aux from the design's per-code 2f map)
    calibrate  G   code table (LUT): aux structures by the existing per-code calibration (flow-calibrate, one main code
                   per call) and the joint selection (calibration.select_lut); other structures the main codes
    converge   G   independent convergence (flow-converge, more harmonics than measured) of the worst-PN codes and the
                   band-center code
    freeze     G   flow-freeze of the adopted LUT (refusal recorded, the chain continues provisional)
    schematic  G   native DUT schematic/symbol export of the candidate (native.export_generated, Virtuoso batch)
    tb         G   delivery testbench with VCO TB Generator (site tool tbgen; L-c: HB/HBNOISE, f0, PN, power)
    maestro    G   run the testbench (Maestro RDB) and compare every run code with the Spectre netlist result
    verify     G   full PVT grid (27 conditions x representative codes of the adopted table, loop gain at the H1
                   condition), judged by the acceptance rule (H1 gain, guaranteed band); never blocks; MC / post-layout
                   stay interfaces
    deliver    G   the delivery package task/delivery/ (vco_studio/delivery/package.py, schema vco.delivery.v1)
    tool       E   managed: a local measurement script between steps (bank-ac, tank-scan, loopgain, cm-test, z11, isf,
                   optimize, simulate), one step record (kind tool), output directory and summary into the evidence pack

Every function takes the CellFlow (vco_studio/autodesign/cellflow.py) and returns the name of the next step of the default
policy; the step's verdict, diagnosis and output go to task['chain_state'][<step>] (read by cellflow.outcome).
Conditions outside the program raise cellflow.StepBlocked: the record gets status 'blocked' and `launch run` stops.
Solver processes run as `launch flow-*` children under the site sim lock (one lock per solver call); native work
(Virtuoso, tbgen) takes its own locks. Progress is kept in the state after every child, so a stopped step resumes.
"""
from __future__ import annotations

import copy
import csv
import json
import math
import os
import re
import shutil
import signal
import subprocess
import time
import uuid
from pathlib import Path

from ..kernel.common import ROOT, read_json, sha256, write_json

OFFSETS = (10000, 100000, 1000000, 10000000)
MIN_FREE_BYTES = int(1.5 * 1024 ** 3)          # eda-sim-data-hygiene: no new simulation below 1.5 GB free
NATIVE_MIN_FREE_BYTES = 2 * 1024 ** 3          # VCO TB Generator / native exports: 2 GiB
TOOLS = {  # tool -> (takes the sim lock around the child, purpose)
    'bank-ac': (True, 'cap bank two-port AC (C ratio, Q per code)'),
    'tank-scan': (True, 'tank scan: band, TR, Rp, gm*Z21 per code'),
    'loopgain': (True, 'startup gain gm*Rp / gm*Z21 at the DC OP'),
    'cm-test': (True, 'common-mode test of the 2f return path'),
    'z11': (True, 'passive Z11 at a tank port'),
    'optimize': (True, 'external circuit optimizer bounded parameter search'),
    'simulate': (True, 'one HB/PN run'),
    'isf': (False, 'ISF Explorer / TB Generator preparation (native work takes its own locks)'),
}
TB_LEVELS = ('L-c',)       # the delivery testbench levels this chain knows; others are passed to tbgen as given


# ------------------------------------------------------------------------------------------ helpers
def _task(flow):
    return flow.st['task']


def _cs(flow):
    return _task(flow).setdefault('chain_state', {})


def _task_dir(flow):
    return Path(_task(flow)['dir'])


def _chain_dir(flow, name):
    d = Path(flow.root) / 'chain' / name
    d.mkdir(parents=True, exist_ok=True)
    return d


def _set(flow, name, verdict, output=None, diagnosis=(), solver_processes=None):
    _cs(flow)[name] = dict(_cs(flow).get(name) or {}, verdict=verdict, output=_clean(output or {}),
                           diagnosis=list(dict.fromkeys(diagnosis or [])))
    if solver_processes is not None:
        _cs(flow)[name]['solver_processes'] = solver_processes


def _verdict(flow, name):
    """What a chain step returns to the engine: its verdict. The next step is the flow table's (vco_studio/autodesign/flowtable.py:
    the chain steps follow the task chain in order, whatever the verdict)."""
    return (_cs(flow).get(name) or {}).get('verdict') or 'done'


def _flow_solvers(flow):
    """Solver processes of the task's flow candidates (receipts, flow.budget_usage): the children of the delivery steps
    run outside the cell's solver ledger, so the step records count them here."""
    from . import flow as F
    try:
        return F.budget_usage(read_json(_task_dir(flow) / 'task.json'))['solver_processes']
    except (OSError, ValueError, KeyError):
        return None


def _delta(a, b):
    return b - a if isinstance(a, int) and isinstance(b, int) else None


def _clean(x):
    if isinstance(x, float):
        return x if math.isfinite(x) else None
    if isinstance(x, dict):
        return {str(k): _clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_clean(v) for v in x]
    if isinstance(x, Path):
        return str(x)
    return x


def _launch():
    return str(ROOT / 'launch')


def _lock():
    from ..kernel.runner import site_lock
    return list(site_lock() or [])


def _free_bytes(path):
    p = Path(path)
    while not p.exists() and p != p.parent:
        p = p.parent
    return shutil.disk_usage(str(p)).free


def _disk_gate(flow, need=MIN_FREE_BYTES):
    free = _free_bytes(flow.root)
    if free < need:
        from ..autodesign.cellflow import StepBlocked
        raise StepBlocked('free disk space %.2f GB below %.2f GB (eda-sim-data-hygiene): free space, then run again'
                          % (free / 1e9, need / 1e9), verdict='blocked', diagnosis=['DISK_LOW'])
    return free


def _call(cmd, cwd, timeout_s, name, env_extra=None):
    """Run a child (`launch ...` under the sim lock, or a native tool); stdout (the JSON answer) and stderr go to
    <cwd>/<name>.out.json / .err.log. Returns {'cmd', 'returncode', 'data', 'stdout', 'stderr', 'elapsed_s'}."""
    cwd = Path(cwd)
    cwd.mkdir(parents=True, exist_ok=True)
    out, err = cwd / (name + '.out.json'), cwd / (name + '.err.log')
    env = dict(os.environ)
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    env.update(env_extra or {})
    t0 = time.time()
    with open(out, 'w') as fo, open(err, 'w') as fe:
        proc = subprocess.Popen([str(c) for c in cmd], cwd=str(cwd), stdout=fo, stderr=fe, stdin=subprocess.DEVNULL,
                                env=env, start_new_session=True)
        try:
            proc.wait(timeout=timeout_s)
        except BaseException:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=10)
            except Exception:  # noqa: BLE001
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:  # noqa: BLE001
                    pass
            raise
    text = out.read_text(errors='replace')
    try:
        data = json.loads(text) if text.strip() else None
    except ValueError:
        data = None
    return {'cmd': [str(c) for c in cmd], 'returncode': proc.returncode, 'data': data, 'stdout': str(out),
            'stderr': str(err), 'stderr_tail': err.read_text(errors='replace')[-600:], 'elapsed_s': round(time.time() - t0, 2)}


def _spec(flow):
    return read_json(_task_dir(flow) / 'task.json')['spec']


def _candidate(flow):
    """The flow candidate of the chosen design (set by regress)."""
    from ..autodesign.cellflow import StepBlocked
    cs = _cs(flow)
    if not cs.get('candidate'):
        raise StepBlocked('no delivery candidate: the regress step adds the chosen design to the task first',
                          verdict='blocked', diagnosis=['NO_CANDIDATE'])
    return cs['candidate'], Path(cs['candidate_dir'])


def _offsets(spec):
    pn = spec.get('pn_targets_dbc_hz') or {}
    return [int(o) for o in pn] if pn else list(OFFSETS)


def _metrics(result_file):
    try:
        r = read_json(result_file)
    except (OSError, ValueError):
        return None, {}
    return r, (r.get('metrics') or {}) if r.get('status') == 'measured' else {}


def _tail_map(cdir):
    """Main code -> tail-resistor code of a candidate (its project's tail_r table, tailres.code_map), None without the
    array."""
    from ..kernel import tailres
    try:
        rec = tailres.summary(read_json(Path(cdir) / 'project.json'))
    except (OSError, ValueError):
        return None
    return (rec or {}).get('code_map')


def _code_of(r):
    regs = (r or {}).get('registers') or {}
    return {k: (v.get('value') if isinstance(v, dict) else v) for k, v in regs.items()}


# ------------------------------------------------------------------------------------------ C: pdk
def pdk_check(pdk, family=None, variant=None, spec=None):
    """Binding of `pdk` for the structure: what the design and the native export need, with the missing items."""
    from ..kernel import bank_device
    from ..kernel.catalog import default_project
    from ..kernel.generator import bank_logic_vdd, make_graph
    from ..kernel.spec import canonical_pdk
    from ..kernel import pdkreg
    pdk = canonical_pdk(pdk)
    missing, warnings = [], []
    # the registered binding of the PDK (data/pdk_bindings, site binding_dirs, $VCO_BINDINGS_PATH; docs/NEW_PDK.md)
    path = pdkreg.binding_file(pdk)
    if path is None or path.resolve().parent == pdkreg.CORE_DIR.resolve():
        path = ROOT / 'data' / 'pdk_bindings' / ('%s.json' % pdk)
    out = {'pdk': pdk, 'binding_file': str(path), 'family': family, 'variant': variant}
    if not path.is_file():
        out.update(verdict='missing', missing=['binding file %s (%s)' % (path, pdkreg.unknown_message(pdk))], warnings=[])
        return out
    binding = read_json(path)
    index = next((b for b in pdkreg.catalog_rows() if b.get('pdk') == pdk
                  and Path(b.get('file', '')).resolve() == Path(path).resolve()), {})
    out['binding'] = {'status': binding.get('status'), 'identity': binding.get('identity'), 'scope': index.get('scope'),
                      'unresolved': binding.get('unresolved') or [], 'binding_sha256': sha256(path)}
    if binding.get('status') != 'resolved' or binding.get('unresolved'):
        missing.append('binding not resolved: %s' % (binding.get('unresolved') or binding.get('status')))
    # device roles the structure uses (graph of its template on this PDK)
    used, overrides, graph_error = set(), set(), None
    project = None
    if family:
        try:
            sp = dict(spec or {}, pdk=pdk)
            sp.setdefault('frequency_band_hz', [9e9, 11e9])
            g, project = make_graph(default_project(family, variant, str(path), spec=sp))
            binding = project['binding']
            for sub in g.get('subcircuits', []) + [g]:
                for inst in sub.get('instances', []):
                    if inst.get('role') not in ('subckt', 'mutual', 'vsource', 'isource'):
                        used.add(inst.get('binding_role') or inst['role'])
                    if inst.get('model_override'):
                        overrides.add(inst['model_override'])
        except Exception as exc:  # noqa: BLE001 - reported as a missing item
            graph_error = '%s: %s' % (type(exc).__name__, str(exc)[:300])
            missing.append('generator on this binding: ' + graph_error)
    roles = binding.get('roles') or {}
    ideal = binding.get('ideal_roles') or {}
    out['roles'] = {}
    for role in sorted(used or set(roles)):
        b = roles.get(role)
        if b is None:
            if role in ideal:
                out['roles'][role] = {'ideal': ideal[role]}
                continue
            missing.append('device role %r not bound' % role)
            continue
        out['roles'][role] = {k: b.get(k) for k in ('model', 'library', 'cell', 'view', 'limits')}
        if not b.get('model'):
            missing.append('device role %r has no model' % role)
    # model files (hash recorded: the delivery and the freeze refer to these exact files)
    models = {}
    for inc in binding.get('model_includes') or []:
        models.setdefault(str(inc['path']), []).append(inc.get('section'))
    sw = binding.get('bank_switch')
    if sw:
        from ..kernel import overlay
        models.setdefault(str(overlay.repo_file(sw['include'])), []).append(None)
    out['models'] = []
    for p, sections in sorted(models.items()):
        ok = Path(p).is_file()
        out['models'].append({'path': p, 'sections': [s for s in sections if s], 'exists': ok,
                              'sha256': sha256(p) if ok else None, 'bytes': Path(p).stat().st_size if ok else None})
        if not ok:
            missing.append('model file %s' % p)
    out['bank_switch'] = None
    if project:
        role = bank_device.ROLE if project['switch_device'] == bank_device.MODEL else 'nmos'
        out['bank_switch'] = {'selection': project['switch_device'], 'model': roles[role]['model'],
                              'used_by_structure': role in used}
    try:
        out['bank_logic_vdd'] = bank_logic_vdd(project) if project else binding.get('bank_logic_vdd')
    except (ValueError, TypeError):
        out['bank_logic_vdd'] = binding.get('bank_logic_vdd')
    out['supply'] = {k: binding.get(k) for k in ('vdd_nominal', 'vdd_max', 'vdd_note')}
    if binding.get('vdd_nominal') is None or binding.get('vdd_max') is None:
        warnings.append('vdd_nominal/vdd_max not declared: no higher-supply candidates for a template that does not start')
    res = roles.get('res') or {}
    out['resistor'] = {'model': res.get('model'), 'limits': res.get('limits'), 'source': (binding.get('limits_source') or {}).get('res')}
    out['limits_source'] = binding.get('limits_source')
    out['native'] = native_check(binding, used, index)
    if overrides:
        out['native']['model_overrides'] = sorted(overrides)
        warnings.append('program-built models %s have no PDK master: the native schematic uses the role device '
                        '(MODEL_OVERRIDES.txt next to the export)' % ', '.join(sorted(overrides)))
    # binding capability report (pdkreg.check, launch pdk check): per purpose ok / warning / missing
    try:
        cap = pdkreg.check(binding, path=path, used_roles=used or None)
        out['capabilities'] = cap['purposes']
        out['capability_missing'] = [m for m in cap['missing'] if not m.startswith(('cdl.', 'lvs.', 'native.'))][:12]
    except Exception as exc:  # noqa: BLE001 - reported, never blocks
        warnings.append('capability check failed: %s' % str(exc)[:200])
    out['missing'] = missing
    out['warnings'] = warnings
    out['verdict'] = 'missing' if missing else 'ok'
    return out


def native_check(binding, used=None, index=None):
    """Is a native (Virtuoso) export possible: mapped masters, workspace cds.lib, runtime profile executables."""
    from ..kernel.pdk import load_profile
    miss = []
    roles = binding.get('roles') or {}
    ideal = binding.get('ideal_roles') or {}
    for role in sorted(used or roles):
        b = roles.get(role) or {}
        if role in ideal and not b:
            continue
        if not (b.get('library') and b.get('cell')):
            miss.append('role %r has no native master (library/cell)' % role)
    if index is not None and index.get('native_mapping') is False:
        miss.append('binding catalog: native_mapping false (%s)' % index.get('note'))
    from ..kernel.pdkreg import workspace_of
    ws = workspace_of(binding)
    cds = Path((binding.get('cds_lib') if ws == binding.get('workspace') else None) or (Path(ws) / 'cds.lib' if ws else ''))
    if not ws or not cds.is_file():
        miss.append('PDK workspace cds.lib not readable: %s' % cds)
    prof = {}
    try:
        prof = load_profile(fallback=binding.get('profile'))
        for k in ('virtuoso', 'ocean'):
            if not prof.get(k) or not Path(prof[k]).is_file():
                miss.append('native profile %s executable missing: %s' % (k, prof.get(k)))
        if prof.get('environment_script') and not Path(prof['environment_script']).is_file():
            miss.append('native environment script missing: %s' % prof['environment_script'])
    except Exception as exc:  # noqa: BLE001
        miss.append('native profile: %s' % str(exc)[:200])
    return {'available': not miss, 'missing': miss, 'workspace': ws, 'cds_lib': str(cds),
            'profile': {k: prof.get(k) for k in ('name', 'virtuoso', 'ocean', 'environment_script')} if prof else None}


def pdk(flow):
    from ..autodesign.cellflow import StepBlocked
    task = _task(flow)
    spec = task.get('spec') or flow._task_spec()[0]
    ch = task.get('chosen') or {}
    check = pdk_check(spec['pdk'], ch.get('family') or task.get('family'), ch.get('variant') or task.get('variant'), spec)
    task['pdk_check'] = check
    diag = (['PDK_MISSING'] if check['verdict'] == 'missing' else []) + ([] if check['native']['available'] else ['PDK_NATIVE_UNAVAILABLE'])
    brief = {k: check.get(k) for k in ('pdk', 'binding_file', 'binding', 'roles', 'models', 'bank_switch', 'bank_logic_vdd',
                                       'supply', 'resistor', 'native', 'missing', 'warnings')}
    _set(flow, 'pdk', check['verdict'], brief, diag)
    if check['verdict'] == 'missing':
        raise StepBlocked('PDK binding incomplete for %s/%s on %s: %s' % (ch.get('family'), ch.get('variant'), spec['pdk'],
                          '; '.join(check['missing'])), verdict='missing', output=brief, diagnosis=diag)
    return _verdict(flow, 'pdk')


# ------------------------------------------------------------------------------------------ G: regress
def _key(code):
    return json.dumps({k: int(v) for k, v in sorted(code.items())}, sort_keys=True)


def _tag(code):
    return '-'.join('%s%d' % (k, int(v)) for k, v in sorted(code.items()))


def _interp(amap, m, amax):
    """Aux code of main code m from the design's per-code 2f map (linear between its measured codes, clamped)."""
    keys = sorted(amap)
    if m in amap:
        return int(amap[m])
    lo = max([k for k in keys if k < m], default=None)
    hi = min([k for k in keys if k > m], default=None)
    if lo is None:
        v = amap[hi]
    elif hi is None:
        v = amap[lo]
    else:
        v = amap[lo] + (amap[hi] - amap[lo]) * (m - lo) / (hi - lo)
    return int(min(amax, max(0, round(v))))


def regress_codes(project, record=None, mains=None):
    """Every main code (or `mains`); aux structures get the code-table candidate of the design: its per-code 2f map
    (record.evaluation.aux_map) interpolated; without a map the project's own aux rule (tracking / fixed) applies."""
    from ..autodesign.recipes import recipe
    regs = project['registers']
    bits = int(regs['main']['bits'])
    mains = list(range(2 ** bits)) if mains in (None, 'all') else [int(m) for m in mains]
    from ..autodesign import strategies
    # the code table is per main code when the structure's 2f strategy says so (strategies `per_code`)
    per_code = strategies.harmonic(recipe(project['family'], project.get('variant'))).per_code
    amap = {}
    if 'aux' in regs and per_code:
        raw = ((record or {}).get('evaluation') or {}).get('aux_map') or {}
        amap = {int(k): int(v) for k, v in raw.items() if v is not None}
    out = []
    for m in mains:
        c = {'main': m}
        if amap:
            c['aux'] = _interp(amap, m, 2 ** int(regs['aux']['bits']) - 1)
        out.append(c)
    return out, {'aux_source': 'design aux_map %s (linear between measured codes)' % {str(k): v for k, v in sorted(amap.items())}
                 if amap else ('project aux rule' if 'aux' in regs else None)}


def _adopt_supply(tdir, project):
    """flow-add inherits the spec supply. A spec supply that was only the PDK default (spec-check: 'vdd_v defaulted')
    is replaced by the design's supply (a recipe candidate), recorded in task.json events and
    DECISIONS.md; a supply the spec states is a requirement: a different design supply blocks the step."""
    from . import flow as F
    from ..autodesign.cellflow import StepBlocked
    from ..kernel.common import evaluate_expression
    doc = read_json(tdir / 'task.json')
    spec = doc['spec']
    want = spec.get('vdd', spec.get('vdd_v'))
    have = project.get('parameters', {}).get('vdd')
    if want is None or have is None or math.isclose(float(evaluate_expression(have)), float(want), rel_tol=1e-9):
        return None
    have = float(evaluate_expression(have))
    from ..autodesign.gainmodel import spec_supply
    if spec_supply(spec, doc.get('spec_warnings') or ())['mode'] == 'fixed':
        raise StepBlocked('the spec requires vdd_v %g V and the chosen design runs at %g V: flow-add refuses it (a managed '
                          'agent decides: confirm the supply with the user or redesign at %g V)' % (want, have, want),
                          verdict='blocked', diagnosis=['SUPPLY_CONFLICT'])
    with F._task_transaction(tdir, 'chain-supply'):
        doc = read_json(tdir / 'task.json')
        doc['spec']['vdd_v'] = have
        doc['spec'].pop('vdd', None)
        doc['spec_warnings'] = [w for w in doc.get('spec_warnings') or [] if 'vdd_v defaulted' not in str(w)] + [
            'vdd_v %g V from the chosen design (the PDK default %g V was not a requirement; launch run regress)' % (have, want)]
        row = {'action': 'spec_supply_from_design', 'from': want, 'to': have, 'time': time.time(),
               'reason': 'spec vdd_v was the PDK default; the design system chose the supply (recipe candidate)'}
        doc['events'].append(row)
        write_json(tdir / 'task.json', doc)
    if (tdir / 'DECISIONS.md').is_file():
        with open(tdir / 'DECISIONS.md', 'a', encoding='utf-8') as f:
            f.write('\n- %s regress (program): spec vdd_v %g V was the PDK default; the chosen design runs at %g V '
                    '(recipe candidate) -> the task supply is %g V\n' % (time.strftime('%Y-%m-%dT%H:%M:%S'), want, have, have))
    return {'from': want, 'to': have}


def _child_error(r):
    """The refusal message of a launch child (exit 2 prints {"status":"error","message":...} on stderr)."""
    tail = r.get('stderr_tail') or ''
    try:
        return json.loads(tail[tail.index('{'):]).get('message') or tail[-300:]
    except ValueError:
        return tail[-300:]


def measure_entry(flow):
    """The names of the cell option measure_entry of this flow (autodesign/flowopts.py; set with `launch run --set
    cell.measure_entry=...`): all of them by default, () when the value is not valid. Every delivery step reads the option
    here: regress, calibrate, converge and the model check follow the name `chain` (their HB/PN measurements become
    points of the measure-layer entry on the candidate directory, flow.by_entry); calibrate also follows `cm` for
    its CM table; verify hands all the names to `launch verify` (pvt, gain, bias)."""
    cell = flow.st.get('cell') or {}
    try:
        from ..autodesign import flowopts
        return flowopts.measure_entry(cell)
    except ValueError:
        return ()


def _entry_args(flow):
    """(the `--measure-entry` arguments of a `launch flow-*` child, does the step measure through the entry)."""
    names = measure_entry(flow)
    on = 'chain' in names
    return ['--measure-entry', ','.join(names) or 'none'], on


def _run_flow(flow, cmd_tail, d, name, timeout_s, attempts, lock=True):
    """One `launch flow-*` child under the sim lock. Refusals (exit 2: frozen task, budget, invalid) block the step;
    a missing answer twice in a row (lock or launch failure) raises (retryable: the state keeps the progress).
    lock=False: the child takes the sim lock itself for every solver process (a command that measures through the
    measure-layer entry runs its points in parallel, each under the lock)."""
    from ..autodesign.cellflow import StepBlocked
    for attempt in range(2):
        _disk_gate(flow)
        r = _call((_lock() if lock else []) + [_launch()] + [str(x) for x in cmd_tail], d, timeout_s + 7200, name + ('-retry' if attempt else ''))
        if r['returncode'] == 2 and not r['data']:
            raise StepBlocked('%s refused: %s' % (cmd_tail[0], _child_error(r)), verdict='blocked', diagnosis=['FLOW_REFUSED'],
                              output={'command': r['cmd'], 'stderr': r['stderr']})
        if r['data']:
            return r
        attempts[name] = attempts.get(name, 0) + 1
    raise RuntimeError('%s gave no answer twice (lock or launch failure): %s' % (cmd_tail[0], (r.get('stderr_tail') or '')[-300:]))


def _row(result_file, code=None):
    from . import flow as F
    row = F._row(result_file)
    row['code'] = code or _code_of(_metrics(result_file)[0])
    return row


def _hb_timeout(flow, timeout_s):
    """The cell's HB per-run limit (autosize.hb_timeout: 10 GHz/f0 scaling and the structure's recipe hb.timeout_scale),
    the same the design steps used; the step option is the lower bound."""
    cell = flow.st.get('cell') or {}
    try:
        from ..autodesign.autosize import hb_timeout
        return hb_timeout(cell['family'], cell['variant'], cell['f0_hz'], int(timeout_s))
    except (KeyError, TypeError, ValueError):
        return int(timeout_s)


def regress(flow, codes=None, evidence=None, timeout_s=300):
    timeout_s = _hb_timeout(flow, timeout_s)
    from . import flow as F
    from .calibration import constraints
    from ..autodesign.cellflow import StepBlocked
    task, cs, tdir = _task(flow), _cs(flow), _task_dir(flow)
    s0 = _flow_solvers(flow)
    record = flow.st.get('record') or {}
    path = task.get('chosen_project')
    if record.get('status') in (None, 'failed') or not path or not Path(path).is_file():
        raise StepBlocked('the cell design ended without a realized design (status %s): nothing to regress; a managed agent '
                          'decides (rerun a design step, another structure)' % record.get('status'), verdict='no_design',
                          diagnosis=['NO_DESIGN'])
    if not cs.get('candidate'):
        project = read_json(path)
        supply = _adopt_supply(tdir, project)
        if supply:
            cs['supply_from_design'] = supply          # kept if flow-add fails and the step runs again
            flow.save()
        try:
            row = F.add_candidate(tdir, project, reason='design flow (launch run): the design chosen by the explore step '
                                  '(%s)' % path, evidence_ids=list(evidence) if evidence else None)
        except ValueError as exc:
            raise StepBlocked('flow-add refused the chosen design: %s' % exc, verdict='blocked', diagnosis=['FLOW_ADD_REFUSED'])
        cs.update(candidate=row['id'], candidate_dir=row['directory'])
        if row.get('harmonics_raised'):
            cs['harmonics_raised'] = row['harmonics_raised']     # design 7 -> delivery measurement (flow.MEASURE_HARMONICS)
        flow.save()
    cand, cdir = _candidate(flow)
    proj = read_json(cdir / 'project.json')
    code_map, how = regress_codes(proj, record, codes)
    rg = cs.setdefault('regress_progress', {'results': {}, 'calls': []})
    d = _chain_dir(flow, 'regress')
    attempts = {}
    entry_args, by_entry = _entry_args(flow)
    todo = [code for code in code_map if _key(code) not in rg['results']]
    if by_entry and todo:
        # measure_entry `chain`: every code that has no result yet is a point of one flow-sweep call (one run_tests of
        # the measure-layer entry on the candidate directory, the points in parallel). A step that was stopped while
        # the call ran resumes with the same call: the points that finished are in the cache of the entry and are not
        # simulated again
        f = d / ('codes-%s.json' % ('all' if len(todo) == len(code_map) else 'rest-%d' % len(rg['calls'])))
        write_json(f, todo)
        r = _run_flow(flow, ['flow-sweep', tdir, cand, '--codes', f, '--timeout', timeout_s] + entry_args, d,
                      'sweep-entry-%d' % len(rg['calls']), timeout_s * len(todo), attempts, lock=False)
        found = r['data'].get('results') or []
        for code, res in zip(todo, found):
            rg['results'][_key(code)] = res
        rg['calls'].append({'codes': todo, 'results': found, 'returncode': r['returncode'], 'elapsed_s': r['elapsed_s'],
                            'entry': 'measure.tb.run_tests OSC_PN'})
        flow.save()
    for code in ([] if by_entry else code_map):
        k = _key(code)
        if k in rg['results']:
            continue
        f = d / ('codes-%s.json' % _tag(code))
        write_json(f, [code])
        r = _run_flow(flow, ['flow-sweep', tdir, cand, '--codes', f, '--timeout', timeout_s] + entry_args, d, 'sweep-' + _tag(code),
                      timeout_s, attempts)
        res = (r['data'].get('results') or [None])[0]
        rg['results'][k] = res
        rg['calls'].append({'code': code, 'result': res, 'returncode': r['returncode'], 'elapsed_s': r['elapsed_s']})
        flow.save()
    files = [rg['results'][_key(c)] for c in code_map if rg['results'].get(_key(c))]
    rows = [_row(f) for f in files]
    spec = _spec(flow)
    pts = [read_json(f) for f, r in zip(files, rows) if r.get('status') == 'measured']
    cons = constraints(pts, spec) if len(pts) >= 2 else {'spec_pass': False, 'violations': ['fewer than two measured codes']}
    failed = [r['code'] for r in rows if r.get('status') != 'measured']
    point_viol = {json.dumps(r['code'], sort_keys=True): F.assess_metrics(p.get('metrics', {}), spec) for r, p in
                  zip([r for r in rows if r.get('status') == 'measured'], pts) if F.assess_metrics(p.get('metrics', {}), spec)}
    verdict = 'incomplete' if failed or len(files) < len(code_map) else ('covers' if cons.get('spec_pass') else 'gaps')
    diag = (['CODE_FAILED'] if failed else []) + ['REGRESS_' + str(v).upper() for v in cons.get('violations') or []]
    cs['regress'] = {'results': files}
    _set(flow, 'regress', verdict, {'candidate': cand, 'candidate_dir': str(cdir), 'codes': len(code_map), 'aux': how,
                                    'supply_from_design': cs.get('supply_from_design'), 'table': rows, 'constraints': cons,
                                    'harmonics': int((proj.get('simulation') or {}).get('harmonics', 15)),
                                    'harmonics_raised': cs.get('harmonics_raised'),
                                    'failed_codes': failed, 'point_violations': point_viol,
                                    'solver_calls': len(rg['calls']),
                                    **({'measure_entry': 'chain: OSC_PN points of measure.tb.run_tests'} if by_entry else {})},
         diag, _delta(s0, _flow_solvers(flow)))
    return _verdict(flow, 'regress')


# ------------------------------------------------------------------------------------------ G: calibrate
def _pools(tdir, cand, cdir, base):
    """Audited measured results of the candidate at its own numerics, by main code (the calibration cache rule)."""
    from . import flow as F
    doc = read_json(tdir / 'task.json')
    c = F._candidate(doc, cand)
    manifest = read_json(cdir / 'manifest.json')
    circuit = sha256(cdir / 'circuit.scs')
    seen, cache = {}, {}
    for file in c.get('results', []):
        try:
            r = read_json(file)
            if r.get('status') != 'measured':
                continue
            p = read_json(Path(r['receipt']['generated_dir']) / 'project.json')
            if (p.get('simulation', {}) != base.get('simulation', {})
                    or p.get('parameters', {}).get('frequency_guess_ghz') != base.get('parameters', {}).get('frequency_guess_ghz')):
                continue
            F._verify_result(file, manifest['physical_identity'], circuit, hash_cache=cache)
        except (OSError, ValueError, KeyError):
            continue
        code = _code_of(r)
        seen[_key(code)] = dict(r, _result_file=str(file))
    pools = {}
    for r in seen.values():
        pools.setdefault(int(r['registers']['main']['value']), []).append(r)
    return pools


def lut_entries(points):
    """LUT rows sorted by main code with the frequency step to the next main code."""
    pts = sorted(points, key=lambda p: p['registers']['main']['value'])
    out = []
    for i, p in enumerate(pts):
        m = p.get('metrics') or {}
        nxt = (pts[i + 1].get('metrics') or {}).get('frequency_hz') if i + 1 < len(pts) else None
        out.append({'code': _code_of(p), 'main': p['registers']['main']['value'],
                    'aux': (p['registers'].get('aux') or {}).get('value'), 'frequency_hz': m.get('frequency_hz'),
                    'power_mw': m.get('power_mw'), 'step_to_next_main_hz': (nxt - m['frequency_hz']) if nxt and m.get('frequency_hz') else None,
                    'result': p.get('_result_file')})
    return out


def _calibrated_mains(cdir):
    """Complete per-code reports of earlier flow-calibrate runs of the candidate (calibration/cal_*/progress.json)."""
    out = {}
    for f in sorted(Path(cdir).glob('calibration/cal_*/progress.json')):
        try:
            per = read_json(f).get('per_code') or {}
        except (OSError, ValueError):
            continue
        for m, rep in per.items():
            if rep.get('complete'):
                out[str(m)] = {'complete': True, 'measured_best_aux': rep.get('measured_best_aux'),
                               'cm': {k: v for k, v in (rep.get('cm') or {}).items() if k != 'table'} or None,
                               'cm_error': rep.get('cm_error'), 'directory': str(f.parent),
                               'tried': {a: {k: t.get(k) for k in ('status', 'score', 'violations')} for a, t in (rep.get('tried') or {}).items()}}
    return out


def _shortfall(points, spec, design=None):
    """How far a code table misses the spec: (violated constraints, TR shortfall %, band shortfall Hz, -worst FoM)."""
    from .calibration import constraints, score
    c = constraints(points, spec, design)
    tr_short = max(0.0, float(spec.get('tr_min_pct') or 0) - (c.get('tr_pct') or 0)) if spec.get('band_mode') == 'center_tr' else 0.0
    band = spec.get('frequency_band_hz') or [0, 0]
    rng = c.get('frequency_range_hz') or [0, 0]
    band_short = 0.0 if spec.get('band_mode') == 'center_tr' else max(0.0, rng[0] - band[0]) + max(0.0, band[1] - rng[1])
    worst = min((score(p) for p in points), default=float('-inf'))
    return (len(c.get('violations') or []), round(tr_short, 6), band_short, -worst if math.isfinite(worst) else float('inf'))


def _tr_bound(pools, spec):
    """Upper bound of the tuning range over every measured candidate (a necessary condition of any table): with a
    center_tr spec, a bound below tr_min_pct proves that no table of the measured points meets the TR."""
    fs = [p['metrics']['frequency_hz'] for v in pools.values() for p in v if (p.get('metrics') or {}).get('frequency_hz')]
    if not fs:
        return None
    lo, hi = min(fs), max(fs)
    tr = (hi - lo) / ((hi + lo) / 2) * 100
    out = {'tr_upper_bound_pct': tr, 'f_min_hz': lo, 'f_max_hz': hi}
    if spec.get('band_mode') == 'center_tr' and spec.get('tr_min_pct'):
        out['tr_infeasible'] = tr < float(spec['tr_min_pct'])
    return out


def calibrate(flow, timeout_s=300, max_joint_states=200000):
    timeout_s = _hb_timeout(flow, timeout_s)
    from .calibration import constraints, design_reference, point_rank, select_lut
    from ..autodesign.recipes import recipe
    task, cs, tdir = _task(flow), _cs(flow), _task_dir(flow)
    cand, cdir = _candidate(flow)
    s0 = _flow_solvers(flow)
    base = read_json(cdir / 'project.json')
    spec = _spec(flow)
    regs = base['registers']
    mains = list(range(2 ** int(regs['main']['bits'])))
    from ..autodesign import strategies
    per_code = strategies.harmonic(recipe(base['family'], base.get('variant'))).per_code      # 2f strategy: calibrated per code
    aux_cal = per_code and 'aux' in regs and not (regs['aux'].get('track') and not regs['aux'].get('split'))
    cp = cs.setdefault('calibrate_progress', {'per_code': {}, 'calls': 0})
    d = _chain_dir(flow, 'calibrate')
    attempts = {}
    entry_args, by_entry = _entry_args(flow)
    if aux_cal:
        done = _calibrated_mains(cdir)
        for m in mains:
            if str(m) not in cp['per_code'] and str(m) in done:
                # calibrated by an earlier flow-calibrate run of this candidate (e.g. before a `run --from calibrate`):
                # its measured points are in the task; nothing is simulated again
                cp['per_code'][str(m)] = dict(done[str(m)], reused=True)
            if str(m) in cp['per_code']:
                continue
            f = d / ('main-%d.json' % m)
            write_json(f, [m])
            r = _run_flow(flow, ['flow-calibrate', tdir, cand, '--codes', f, '--timeout', timeout_s] + entry_args, d, 'cal-m%d' % m,
                          timeout_s * 20, attempts, lock=not by_entry)
            data = r['data']
            rep = (data.get('per_code') or {}).get(str(m)) or {}
            cp['per_code'][str(m)] = {
                'complete': rep.get('complete'), 'measured_best_aux': rep.get('measured_best_aux'),
                'cm': {k: v for k, v in (rep.get('cm') or {}).items() if k != 'table'} or None, 'cm_error': rep.get('cm_error'),
                'tried': {a: {k: t.get(k) for k in ('status', 'score', 'violations')} for a, t in (rep.get('tried') or {}).items()},
                'directory': data.get('directory'), 'stop_reason': data.get('stop_reason'), 'simulations': data.get('simulations')}
            cp['calls'] += 1
            flow.save()
        method = ('aux_per_code: launch flow-calibrate per main code (CM-test bracket, measured aux candidates) '
                  '+ calibration.select_lut over every audited point')
    else:
        method = 'main codes: the regress results (no independent aux)'
    pools = _pools(tdir, cand, cdir, base)
    # the design's own code rule (the regress points) is the reference of the table: end states, monotonic direction,
    # step limit, TT range (docs/RULES.md "Code table (LUT) against the design")
    reg_files = set((cs.get('regress') or {}).get('results') or [])
    design = design_reference([p for v in pools.values() for p in v if p['_result_file'] in reg_files])
    if design:
        write_json(d / 'design_ref.json', design)
    if not aux_cal:
        regress_files = set((cs.get('regress') or {}).get('results') or [])
        pools = {m: [p for p in v if p['_result_file'] in regress_files] or v for m, v in pools.items()}
    missing = [m for m in mains if not pools.get(m)]
    if missing:
        joint = {'spec_pass': False, 'selected': [], 'reason': 'main codes without a measured point: %s' % missing}
    elif aux_cal:
        joint = select_lut({m: pools[m] for m in mains}, spec, int(max_joint_states), design)
    else:
        # one point per main code: the table is the measured codes; the same constraints as select_lut / flow-freeze
        pick = [max(pools[m], key=lambda p: point_rank(p, spec)) for m in mains]
        c = constraints(pick, spec, design)
        joint = {'spec_pass': c['spec_pass'], 'selected': pick if c['spec_pass'] else [], 'summary': c,
                 'scope': 'main codes only (no independent aux)'}
    selected = joint.pop('selected')
    fallback = None
    if selected:
        adopted, verdict = selected, 'lut_ok'
    else:
        # no spec-feasible LUT (provisional; the freeze refuses it): of the design's own code rule (the regress points)
        # and the best measured point per main code, the table that misses the spec least (fewest violated
        # constraints, then the TR / band shortfall, then the worst-code FoM)
        regress_files = set((cs.get('regress') or {}).get('results') or [])
        options = {'regress (design code rule)': [next((p for p in pools.get(m, []) if p['_result_file'] in regress_files), None) for m in mains],
                   'best FoM per main code': [max(pools[m], key=lambda p: (point_rank(p, spec), -((p['registers'].get('aux') or {}).get('value') or 0)))
                                              if pools.get(m) else None for m in mains]}
        ranked = []
        for name, pts in options.items():
            pts = [x for x in pts if x is not None]
            if len(pts) >= 2:
                ranked.append((_shortfall(pts, spec, design), name, pts))
        ranked.sort(key=lambda t: t[0])
        adopted = ranked[0][2] if ranked else []
        fallback = {'chosen': ranked[0][1] if ranked else None,
                    'options': [{'name': n, 'violations': constraints(x, spec, design)['violations'], 'rank': list(k)} for k, n, x in ranked]}
        verdict = 'missing_codes' if missing else 'lut_infeasible'
    bound = _tr_bound(pools, spec)
    files = [p['_result_file'] for p in adopted]
    write_json(d / 'adopted.json', files)
    if verdict == 'lut_ok':
        write_json(tdir / 'adopted.json', files)
    cons = constraints(adopted, spec, design) if len(adopted) >= 2 else {'spec_pass': False, 'violations': ['fewer than two codes']}
    entries = lut_entries(adopted)
    cs['adopted'] = files
    cs['adopted_file'] = str(d / 'adopted.json')
    cs['lut'] = {'method': method, 'entries': entries, 'constraints': cons, 'joint': joint, 'verdict': verdict,
                 'fallback': fallback, 'tr_bound': bound, 'design_reference': design}
    diag = ['LUT_' + str(v).upper() for v in cons.get('violations') or []]
    if cons.get('main_frequency_nonmonotonic') and 'LUT_NONMONOTONIC' not in diag:
        diag.append('LUT_NONMONOTONIC')
    if (bound or {}).get('tr_infeasible'):
        diag.append('LUT_TR_BOUND_BELOW_SPEC')         # no table of the measured points can meet tr_min_pct
    _set(flow, 'calibrate', verdict, {'method': method, 'adopted_file': str(d / 'adopted.json'), 'lut': entries,
                                      'constraints': cons, 'joint': joint, 'missing_main_codes': missing,
                                      'design_reference': design,
                                      'fallback': fallback, 'tr_bound': bound,
                                      'per_code': cp['per_code'] if aux_cal else None, 'calls': cp['calls']}, diag,
         _delta(s0, _flow_solvers(flow)))
    return _verdict(flow, 'calibrate')


# ------------------------------------------------------------------------------------------ G: converge, freeze
def convergence_picks(points, spec):
    """Worst-PN code of every spec offset (all four without PN targets), the band-center code (power acceptance) and
    the highest-power code, deduplicated (convergence of the worst codes)."""
    from . import flow as F
    ok = [p for p in points if p.get('status') == 'measured']
    picks = []
    for o in _offsets(spec):
        k = 'pn_%d_dbc_hz' % o
        cand = [p for p in ok if isinstance((p.get('metrics') or {}).get(k), (int, float))]
        if cand:
            picks.append(max(cand, key=lambda p: p['metrics'][k]))
    c = F.center_point(ok, spec, lambda p: p.get('metrics', {}))
    if c is not None:
        picks.append(c)
    if ok:
        picks.append(max(ok, key=lambda p: p['metrics'].get('power_mw', 0)))
    seen, out = set(), []
    for p in picks:
        if p['_result_file'] not in seen:
            seen.add(p['_result_file'])
            out.append(p)
    return out


def _measured_harmonics(result_file):
    """HB harmonics a result was measured with: maxharms of its testbench (a result of `launch simulate`), or the
    analysis settings in its receipt (a result of the measure-layer entry, whose netlist states the harmonics as a
    testbench parameter); None when unreadable."""
    import re
    try:
        r = read_json(result_file)
    except (OSError, ValueError):
        return None
    from ..measure import osc as MO
    if (r.get('receipt') or {}).get('schema') == MO.RECORD:
        return MO.harmonics_of(r['receipt'])
    try:
        tb = (Path(r['path']) / 'tb.scs').read_text()
        return int(re.search(r'maxharms=\[(\d+)\]', tb).group(1))
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        return None


def converge(flow, harmonics=None, tstab_ns=120, timeout_s=300, picks=None):
    timeout_s = _hb_timeout(flow, timeout_s)
    from . import flow as F
    from ..autodesign.cellflow import StepBlocked
    cs, tdir = _cs(flow), _task_dir(flow)
    cand, cdir = _candidate(flow)
    if not cs.get('adopted'):
        raise StepBlocked('no adopted code table: run calibrate first', verdict='blocked', diagnosis=['NO_LUT'])
    s0 = _flow_solvers(flow)
    spec = _spec(flow)
    pts = [dict(read_json(f), _result_file=f) for f in cs['adopted']]
    chosen = ([p for p in pts if p['registers']['main']['value'] in {int(x) for x in picks}] if picks
              else convergence_picks(pts, spec))
    cv = cs.setdefault('converge_progress', {'pairs': {}})
    d = _chain_dir(flow, 'converge')
    attempts = {}
    entry_args, by_entry = _entry_args(flow)
    todo = [p for p in chosen if p['_result_file'] not in cv['pairs']]
    if by_entry and todo:
        # measure_entry `chain`: the checks that are still missing are the points of one flow-converge call
        f = d / ('picks-%d.json' % len(cv['pairs']))
        write_json(f, [p['_result_file'] for p in todo])
        r = _run_flow(flow, ['flow-converge', tdir, cand, '--results', f] + (['--harmonics', harmonics] if harmonics else [])
                      + ['--tstab-ns', tstab_ns, '--timeout', timeout_s] + entry_args, d, 'conv-entry-%d' % len(cv['pairs']),
                      timeout_s * 2 * len(todo), attempts, lock=False)
        pairs, table = r['data'].get('pairs') or [], r['data'].get('table') or []
        for i, p in enumerate(todo):
            pair = pairs[i] if i < len(pairs) else {}
            row = table[i] if i < len(table) else {}
            cv['pairs'][p['_result_file']] = {'check': pair.get('check'), 'status': row.get('status'), 'delta': row.get('delta'),
                                              'code': _code_of(p), 'harmonics': row.get('harmonics')}
        flow.save()
    for p in ([] if by_entry else chosen):
        f0 = p['_result_file']
        if f0 in cv['pairs']:
            continue
        tag = _tag(_code_of(p))
        f = d / ('pick-%s.json' % tag)
        write_json(f, [f0])
        r = _run_flow(flow, ['flow-converge', tdir, cand, '--results', f] + (['--harmonics', harmonics] if harmonics else [])
                      + ['--tstab-ns', tstab_ns, '--timeout', timeout_s] + entry_args, d, 'conv-' + tag, timeout_s * 2, attempts)
        pair = (r['data'].get('pairs') or [{}])[0]
        row = (r['data'].get('table') or [{}])[0]
        cv['pairs'][f0] = {'check': pair.get('check'), 'status': row.get('status'), 'delta': row.get('delta'), 'code': _code_of(p),
                           'harmonics': row.get('harmonics')}
        flow.save()
    tol = dict(F.CONVERGENCE_DEFAULTS)
    tol.update(spec.get('convergence_tolerances') or {})
    rows, bad, failed, low = [], [], [], []
    for p in chosen:
        x = cv['pairs'].get(p['_result_file']) or {}
        delta = x.get('delta') or {}
        over = [k for k, v in delta.items() if k in tol and isinstance(v, (int, float)) and v > tol[k]]
        if x.get('status') != 'measured':
            failed.append(x.get('code'))
        elif over:
            bad.append({'code': x.get('code'), 'over': over})
        h0 = (x.get('harmonics') or [None])[0] or _measured_harmonics(p['_result_file'])
        rows.append({'code': x.get('code'), 'original': p['_result_file'], 'check': x.get('check'), 'status': x.get('status'),
                     'delta': delta, 'over_tolerance': over, 'harmonics': x.get('harmonics') or [h0, None]})
        if over and h0 is not None and h0 < F.MEASURE_HARMONICS:
            low.append(x.get('code'))
    cs['convergence'] = [r['check'] for r in rows if r['status'] == 'measured']
    verdict = 'failed' if failed or not rows else ('outside_tolerance' if bad else 'within_tolerance')
    diag = (['CONVERGENCE_FAILED'] if failed else []) + (['CONVERGENCE_OUT_OF_TOLERANCE'] if bad else [])
    out = {'tolerances': tol, 'pairs': rows, 'harmonics': harmonics or 'auto (flow.converge_harmonics)', 'tstab_ns': tstab_ns}
    if low:
        # the adopted grid was measured below the delivery harmonics (a candidate added before the delivery harmonics rule): the
        # original is the unconverged side; re-measure the grid (docs/RULES.md "Qualification")
        diag.append('CONVERGENCE_LOW_HARMONICS')
        out['remedy'] = ('the adopted results of codes %s were measured with fewer than %d HB harmonics and are the '
                         'unconverged side: launch run --task %s --from regress (a new candidate measured with %d)'
                         % (low, F.MEASURE_HARMONICS, tdir, F.MEASURE_HARMONICS))
    _set(flow, 'converge', verdict, out, diag, _delta(s0, _flow_solvers(flow)))
    return _verdict(flow, 'converge')


def design_pvt_states(record):
    """The {main, aux} states the design stage measured its PVT band points at (autosize.json pvt.final_points H2 / H3);
    None without PVT design points."""
    pts = ((record or {}).get('pvt') or {}).get('final_points') or {}
    out = {}
    for name in ('H2', 'H3'):
        p = pts.get(name) or {}
        if p.get('code') is not None:
            out[name] = {'main': int(p['code']), 'aux': p.get('aux'), 'f_hz': p.get('f_hz'), 'f_tt_hz': p.get('f_tt_hz')}
    return out or None


def freeze(flow, partial=None):
    from . import flow as F
    cs, tdir = _cs(flow), _task_dir(flow)
    cand, cdir = _candidate(flow)
    reason, tried = None, []
    # the freeze judges the code table against the design's own code rule and its PVT band points (docs/RULES.md "Code
    # table (LUT) against the design"): the reference of the calibrate step plus the design stage's H2 / H3 states
    design = copy.deepcopy((cs.get('lut') or {}).get('design_reference'))
    if design:
        pv = design_pvt_states(flow.st.get('record'))
        if pv:
            design['pvt_points'] = pv
    if (tdir / 'freeze.json').is_file():
        fr = read_json(tdir / 'freeze.json')
    else:
        fr = None
        for part in ([False, True] if partial is None else [bool(partial)]):
            try:
                fr = F.freeze(tdir, cand, cs.get('adopted') or [], cs.get('convergence') or [], partial=part,
                              design_reference=design)
                tried.append({'partial': part, 'ok': True})
                break
            except (ValueError, StopIteration) as exc:
                reason = str(exc)
                tried.append({'partial': part, 'ok': False, 'reason': reason[:500]})
                if 'every main code' not in reason:
                    break
    if fr:
        verdict = 'frozen' if fr.get('qualification') == 'qualified_tt_nominal' else 'provisional'
        out = {k: fr.get(k) for k in ('qualification', 'provisional', 'frequency_range_hz', 'max_step_hz', 'scope', 'not_qualified',
                                       'main_codes_complete')}
        out['magnetic_q_ok'] = all(q.get('ok') for q in fr.get('magnetic_q_checks') or [])
        out['convergence_comparisons'] = len(fr.get('convergence_comparisons') or [])
        out['freeze_file'] = str(tdir / 'freeze.json')
        out['code_table_check'] = fr.get('code_table_check')
        diag = [] if verdict == 'frozen' else ['FREEZE_PROVISIONAL']
    else:
        verdict, out, diag = 'not_frozen', {'reason': reason}, ['FREEZE_REFUSED']
        if reason and reason.startswith('Code table does not keep the design band'):
            diag.append('FREEZE_LUT_DESIGN')
    out['design_reference'] = design
    out['attempts'] = tried
    cs['freeze'] = {'verdict': verdict, 'reason': reason}
    _set(flow, 'freeze', verdict, out, diag)
    return _verdict(flow, 'freeze')


# ------------------------------------------------------------------------------------------ G: schematic, tb, maestro
def _used_roles(cdir):
    g = read_json(cdir / 'graph.json')
    return {i['role'] for s in g.get('subcircuits', []) + [g] for i in s.get('instances', [])
            if i.get('role') not in ('subckt', 'mutual', 'vsource', 'isource')}


def schematic(flow, skip=False, timeout_s=1800):
    from ..kernel import site
    from ..autodesign.cellflow import StepBlocked
    cs = _cs(flow)
    if skip:
        _set(flow, 'schematic', 'skipped', {'note': 'managed skip: the delivery lists the schematic as missing'}, ['SKIPPED'])
        return _verdict(flow, 'schematic')
    cand, cdir = _candidate(flow)
    binding = read_json(cdir / 'binding.json')
    nat = native_check(binding, _used_roles(cdir))
    if not nat['available']:
        raise StepBlocked('native schematic export not available: %s' % '; '.join(nat['missing']), verdict='blocked',
                          output={'native': nat}, diagnosis=['NATIVE_UNAVAILABLE'])
    _disk_gate(flow, NATIVE_MIN_FREE_BYTES)
    sp = cs.setdefault('schematic_progress', {'attempts': []})
    token = uuid.uuid4().hex[:8]
    lib, cell = 'VCODS_' + token, 'VCO_DUT'
    d = _chain_dir(flow, 'schematic')
    out = d / ('export-' + token)
    cmd = _lock() + [site.python(), '-B', '-m', 'vco_studio.native', 'export', str(cdir), '--library', lib, '--cell', cell,
                     '--output', str(out), '--execute']
    r = _call(cmd, d, timeout_s + 7200, 'export-' + token,
              # the whole export runs under the lock above: its Virtuoso workers must not take it again
              env_extra={'PYTHONPATH': str(ROOT) + os.pathsep + os.environ.get('PYTHONPATH', ''),
                         'VCO_COMMAND_WRAPPER': ''})
    from ..kernel import receiptio
    receipt = receiptio.load(out / 'native-receipt.json') if (out / 'native-receipt.json').is_file() else (r['data'] or {})
    sp['attempts'].append({'token': token, 'returncode': r['returncode'], 'status': receipt.get('status'), 'output': str(out)})
    overrides = (out / 'MODEL_OVERRIDES.txt').read_text() if (out / 'MODEL_OVERRIDES.txt').is_file() else None
    if receipt.get('status') != 'verified':
        flow.save()
        raise StepBlocked('native schematic export failed (%s): %s' % (receipt.get('status') or 'no receipt',
                          (receipt.get('error') or r['stderr_tail'] or '')[-600:]), verdict='failed',
                          output={'output': str(out), 'stderr': r['stderr'], 'stdout': r['stdout']}, diagnosis=['NATIVE_EXPORT_FAILED'])
    tgt = receipt.get('target') or {}
    sr = {'library': tgt.get('library', lib), 'cell': tgt.get('cell', cell), 'library_path': tgt.get('library_path'),
          'workspace': tgt.get('workspace'), 'receipt': str(out / 'native-receipt.json'), 'output': str(out),
          'netlist_verification': receipt.get('netlist_verification'), 'readback': receipt.get('readback'),
          'check_markers': len(receipt.get('check_markers') or []), 'packaging': receipt.get('packaging'),
          'equivalence': (receipt.get('equivalence') or {}).get('equivalent'), 'hierarchy': receipt.get('hierarchy'),
          'open_command': (receipt.get('workspace_entry') or {}).get('open_command'),
          'model_overrides': overrides, 'warnings': receipt.get('warnings'),
          'elapsed_s': r['elapsed_s']}
    if 'control_ports' in receipt:
        sr.update(control_ports=receipt['control_ports'], control_bit_aliases=receipt['control_bit_aliases'])
    if receipt.get('measurement_points'):
        sr['measurement_points'] = receipt['measurement_points']
    cs['schematic_receipt'] = sr
    _set(flow, 'schematic', 'verified', sr, ['MODEL_OVERRIDES'] if overrides else [])
    return _verdict(flow, 'schematic')


def _tbgen():
    from ..autodesign.cellflow import StepBlocked
    from ..kernel import exttools
    try:
        return exttools.module('tbgen', 'vco_tbgen')
    except Exception as exc:  # noqa: BLE001
        raise StepBlocked('VCO TB Generator (site tool tbgen) not available: %s' % str(exc)[:300], verdict='blocked',
                          diagnosis=['TBGEN_UNAVAILABLE'])


SLOT_RETRIES = 6          # tbgen waits for a lib/sim slot (its lock default); the chain retries that many times
# the lock-failure marker tbgen writes into its transaction.log (an external tool's literal log text, matched as is)
TBGEN_NO_LOCK = '\u672a\u83b7\u5f97\u9501'


def _slot_retry(fn, *args, **kw):
    """A tbgen transaction that did not get its lib/sim lock ('transaction failed: <folder>
    rc=3' and TBGEN_NO_LOCK in its transaction.log) is retried; any other error is raised as it is."""
    import re
    for i in range(SLOT_RETRIES):
        try:
            return fn(*args, **kw)
        except RuntimeError as exc:
            m = re.search(r'transaction failed: (\S+) rc=', str(exc))
            log = Path(m.group(1)) / 'transaction.log' if m else None
            if not (log and log.is_file() and TBGEN_NO_LOCK in log.read_text(errors='replace')) or i == SLOT_RETRIES - 1:
                raise
            time.sleep(5)


def _tb_codes(adopted_points, spec, codes):
    from . import flow as F
    pts = sorted(adopted_points, key=lambda p: p['registers']['main']['value'])
    if codes == 'all':
        chosen = pts
    elif codes in (None, 'ends'):
        c = F.center_point(pts, spec, lambda p: p.get('metrics', {}))
        chosen = [pts[0]] + ([c] if c is not None else []) + [pts[-1]]
    else:
        want = {int(x) for x in codes}
        chosen = [p for p in pts if p['registers']['main']['value'] in want]
    seen, out = set(), []
    for p in chosen:
        if p['_result_file'] not in seen:
            seen.add(p['_result_file'])
            out.append(p)
    return out


def delivery_options(points, offsets, few=None, tail_map=None, frequency_guess_hz=None):
    """Code table of the chain as the options of the tbgen delivery level (L-e): every adopted main code with the codes
    of its other registers (lut), the CLI HB frequency guess when available, the PN offsets, and the pushing /
    temperature codes (lowest, band-center, highest adopted code; tbgen's VDD factors 0.95/1/1.05 and -40/27/125 C).
    tail_map (main code -> tail code, tailres.code_map of the candidate project): the tail-resistor register TAIL_CODE
    follows the main code in every corner (docs/RULES.md Tail resistor array)."""
    lut, hints = {}, {}
    for p in points:
        m = p['registers']['main']['value']
        others = {k: (v.get('value') if isinstance(v, dict) else v) for k, v in p['registers'].items() if k != 'main'}
        if tail_map and str(m) in tail_map:
            others['tail'] = int(tail_map[str(m)])
        if others:
            lut[str(m)] = others
        f = frequency_guess_hz or (p.get('metrics') or {}).get('frequency_hz')
        if f:
            hints[str(m)] = f
    out = {'codes': sorted(p['registers']['main']['value'] for p in points), 'frequency_hints_hz': hints,
           'offsets_hz': list(offsets), 'main_register': 'main'}
    if lut:
        out['lut'] = lut
    if few:
        out['push_codes'] = out['temp_codes'] = sorted(few)
    return out


def per_code_bias_variables(project, spec_tb):
    """Design variables of the delivery testbench that follow the main code: the per-code bias
    table of a vdc structure (project['bias_table'], gain equalization) becomes one expression of its code variable
    (generator.bias_expr), so every corner (CODE, PUSH, TEMP) runs each code at its designed bias, as the per-code
    netlists of the Spectre results do. The register codes that follow the main code (aux LUT, tail table) travel as
    corner variables (delivery_options). Without the table: {}."""
    from ..kernel.generator import bias_expr
    table = project.get('bias_table')
    if not table:
        return {}
    name = str(table['param']).upper()
    var = str(table.get('register', 'main')).upper() + '_CODE'
    if name not in (spec_tb.get('variables') or {}) or var not in spec_tb['variables']:
        raise ValueError('delivery testbench has no %s / %s variable for the per-code bias table' % (name, var))
    return {name: bias_expr(table, var)}


def match_delivery_hb(spec_tb, project, cdir):
    """The delivery Maestro test with the HB/HBNOISE numerics of the candidate's CLI netlists:
    one-tier HB with the candidate's harmonics (= hbnoise maxsideband; a flow candidate measures with at least
    flow.MEASURE_HARMONICS) and HB oversampling (a flow candidate has none: 1, not written), tstab / gear2only, oscic, reltol, and the CLI start-up kick in the oscillating mode as
    expressions of the testbench variables, so every code starts at its own bias (Guo: VDC is per code). The frequency
    guess is the CLI one (tb: delivery_options frequency_guess_hz). Returns the settings used."""
    from ..kernel import naming
    from ..kernel.catalog import electrical
    from ..kernel.generator import ic_rule

    settings = project.get('simulation') or {}
    harms = str(int(settings.get('harmonics', 15)))
    tstab = str(settings.get('tstab_ns', 60)) + 'n'
    oversample = int(settings.get('oversample', 1))
    for analysis in spec_tb.get('analyses') or []:
        params = analysis['parameters']
        if analysis['kind'] == 'hb':
            for name in ('pinnode', 'pinnodeminus', 'pinnoderank'):
                params.pop(name, None)
            params.update(HBHarm1=harms, maxharms=[harms], oscic=str(settings.get('oscic', 'lin')),
                          oscmethod='onetier', tstab=tstab, tstabmethod='gear2only', autosteady='yes',
                          errpreset='conservative', saveinit='yes' if settings.get('save_startup_waveform') else 'no')
            for name in ('HBSample1', 'oversample'):
                params.pop(name, None)
            if oversample > 1:
                params.update(HBSample1=str(oversample), oversample=[str(oversample)])
        elif analysis['kind'] == 'hbnoise':
            params['maxsideband'] = harms
    if 'simulator_options' in spec_tb:
        spec_tb['simulator_options']['reltol'] = str(settings.get('reltol', 1e-4))

    # the CLI kick (generator.emit_tb): the canonical netlist's ic line (template ICs), replaced by the expression form
    # of the structure's ic_rule or of the default differential kick around the output DC
    ic = next((line for line in (Path(cdir) / 'tb.scs').read_text().splitlines() if line.startswith('ic ')), '')
    if ic:
        spec_tb['initial_conditions'] = dict(part.split('=', 1) for part in ic.split()[1:])
    family, variant = project['family'], project.get('variant')
    version = naming.version(project)
    rule = ic_rule(family, variant, version)
    try:
        odc = electrical(family, variant, version)['output_dc']
    except (ValueError, KeyError, OSError):
        odc = None
    cm = {'vdc': 'VDC', 'half_vdd': 'VDD*0.5'}.get(odc, 'VDD')
    bases = {'cm': cm, 'vdd': 'VDD', 'vdc': 'VDC'}
    if rule:
        spec_tb['initial_conditions'] = {node: bases[base] + ('+0.0005' if sign > 0 else '-0.0005')
                                         for node, (base, sign) in rule.items()}
    elif not settings.get('initial_conditions'):
        spec_tb['initial_conditions'] = {'OUTP': cm + '+0.0005', 'OUTN': cm + '-0.0005'}
    return {'harmonics': int(harms), 'maxsideband': int(harms), 'oversample': oversample, 'oscmethod': 'onetier', 'tstab': tstab,
            'tstabmethod': 'gear2only', 'reltol': settings.get('reltol', 1e-4),
            'initial_conditions': spec_tb.get('initial_conditions')}


def _tb_level(tbgen, level):
    """'auto': the delivery level L-e when the site's tbgen has it (from_design_lab takes delivery options), else L-c."""
    if level not in (None, 'auto'):
        return level
    import inspect
    try:
        return 'L-e' if 'delivery' in inspect.signature(tbgen.from_design_lab).parameters else 'L-c'
    except (TypeError, ValueError):
        return 'L-c'


def tb(flow, skip=False, tb_level='auto', codes='ends', offsets=None):
    from ..autodesign.cellflow import StepBlocked
    from ..kernel.pdk import load_profile
    cs = _cs(flow)
    if skip:
        _set(flow, 'tb', 'skipped', {'note': 'managed skip: the delivery lists the testbench as missing'}, ['SKIPPED'])
        return _verdict(flow, 'tb')
    sr = cs.get('schematic_receipt')
    if not sr:
        raise StepBlocked('no exported DUT schematic (schematic step: %s): the testbench needs the native DUT'
                          % ((cs.get('schematic') or {}).get('verdict')), verdict='blocked', diagnosis=['NO_DUT'])
    if not cs.get('adopted'):
        raise StepBlocked('no adopted code table: run calibrate first', verdict='blocked', diagnosis=['NO_LUT'])
    tbgen = _tbgen()
    tb_level = _tb_level(tbgen, tb_level)
    _disk_gate(flow, NATIVE_MIN_FREE_BYTES)
    cand, cdir = _candidate(flow)
    spec = _spec(flow)
    pts = [dict(read_json(f), _result_file=f) for f in cs['adopted']]
    chosen = _tb_codes(pts, spec, codes)
    offsets = [float(o) for o in (offsets or _offsets(spec))]
    token = uuid.uuid4().hex[:8]
    ws = _chain_dir(flow, 'tb') / ('ws-' + token)
    ws.mkdir(parents=True)
    tblib = 'VCOTB_' + token
    binding = read_json(cdir / 'binding.json')
    project = read_json(cdir / 'project.json')
    guess_ghz = project['parameters']['frequency_guess_ghz']
    tail_map = _tail_map(cdir)
    from ..kernel.pdkreg import workspace_of
    ws_pdk = workspace_of(binding)
    src = Path((binding.get('cds_lib') if ws_pdk == binding.get('workspace') else None) or Path(ws_pdk) / 'cds.lib')
    cds = ws / 'source-cds.lib'
    cds.write_text('INCLUDE %s\nDEFINE %s %s\n' % (json.dumps(str(src)), sr['library'], json.dumps(str(sr['library_path']))))
    dut = {'lib': sr['library'], 'cell': sr['cell'], 'view': 'schematic'}
    maestro_lcv = {'lib': tblib, 'cell': 'VCO_TB', 'view': 'maestro', 'test': 'HB_OSCILLATOR'}
    common = dict(dut=dut, workspace=str(ws), cds_lib=str(cds), library_path=str(ws / 'oa' / tblib), maestro=maestro_lcv)
    try:
        # The native DUT exposes these measurement nets as output pins.
        measurement = sr.get('measurement_points') or {}
        output_nodes = [measurement.get(port, {}).get('testbench_node', '/' + port) for port in ('OUTP', 'OUTN')]
        if tb_level == 'L-c':
            spec_tb = tbgen.from_design_lab(str(cdir), completeness='L-b', **common)
            spec_tb = tbgen.install_oscillator(spec_tb, frequency='%sG' % guess_ghz, positive=output_nodes[0], negative=output_nodes[1],
                                               offsets_hz=tuple(offsets))
        else:
            # a delivery level of tbgen (code sweep, pushing, temperature, ...): the code table travels as its options
            import inspect
            kw = dict(common)
            if 'delivery' in inspect.signature(tbgen.from_design_lab).parameters:
                kw['delivery'] = delivery_options(pts, offsets, few=[p['registers']['main']['value'] for p in _tb_codes(pts, spec, 'ends')],
                                                  tail_map=tail_map, frequency_guess_hz=float(guess_ghz) * 1e9)
            spec_tb = tbgen.from_design_lab(str(cdir), completeness=tb_level, **kw)
        from ..kernel.schematic_bus import apply_native_control_ports
        apply_native_control_ports(spec_tb, sr)
        if measurement:
            spec_tb['source']['measurement_points'] = measurement
    except Exception as exc:  # noqa: BLE001 - a tbgen refusal is a blocked step with its message
        raise StepBlocked('tbgen refused the delivery testbench (%s): %s' % (tb_level, str(exc)[:500]), verdict='failed',
                          diagnosis=['TBGEN_REFUSED'])
    try:
        hb_settings = match_delivery_hb(spec_tb, project, cdir)
        per_code_bias = per_code_bias_variables(project, spec_tb)
    except ValueError as exc:
        raise StepBlocked('delivery testbench without the per-code bias: %s' % exc, verdict='failed', diagnosis=['TBGEN_REFUSED'])
    if per_code_bias:
        spec_tb['variables'].update(per_code_bias)
    variables = {r['name'][4:].lower() if r['name'].startswith('REG_') else r['name']: r['code_variable']
                 for r in spec_tb.get('registers') or []}
    def adopted_code(point):
        code = _code_of(point)
        tail = (tail_map or {}).get(str(code['main']))
        if tail is not None:
            code['tail'] = int(tail)
        return code

    corners, corner_codes = [], {}
    for p in chosen:
        code = adopted_code(p)
        name = 'C_' + '_'.join('%s%d' % (k, v) for k, v in sorted(code.items()))
        corners.append({'name': name, 'variables': {variables[k]: int(v) for k, v in code.items() if k in variables}})
        corner_codes[name] = {'code': code, 'result': p['_result_file']}
    if tb_level == 'L-c' or not spec_tb.get('corners'):
        spec_tb['corners'] = corners
    else:
        # the level's own corners: its points are matched to the adopted codes by their register variables
        corner_codes = {}
        for p in pts:
            code = adopted_code(p)
            corner_codes['_code_' + _tag(code)] = {'code': code, 'result': p['_result_file']}
    profile = load_profile(binding.get('profile'))
    runtime = {k: profile[k] for k in ('virtuoso', 'environment_script', 'timeout_seconds', 'min_free_bytes') if k in profile}
    runtime['min_free_bytes'] = max(NATIVE_MIN_FREE_BYTES, runtime.get('min_free_bytes', 0))
    spec_tb['runtime'] = runtime
    write_json(ws / 'tbgen-spec.json', spec_tb)
    try:
        prepared = _slot_retry(tbgen.materialize, spec_tb)
    except Exception as exc:  # noqa: BLE001
        prepared = {'status': 'failed', 'error': '%s: %s' % (type(exc).__name__, str(exc)[:500])}
    write_json(ws / 'tbgen-prepared.json', prepared)
    if prepared.get('status') != 'prepared':
        raise StepBlocked('tbgen materialization failed: %s' % str(prepared.get('error') or prepared.get('issues'))[:600],
                          verdict='failed', output={'workspace': str(ws), 'prepared': str(ws / 'tbgen-prepared.json')},
                          diagnosis=['TBGEN_FAILED'])
    tr = {'level': tb_level, 'workspace': str(ws), 'spec': str(ws / 'tbgen-spec.json'), 'prepared': str(ws / 'tbgen-prepared.json'),
          'library': tblib, 'cell': maestro_lcv['cell'], 'view': 'maestro', 'test': maestro_lcv['test'], 'dut': dut,
          'offsets_hz': offsets, 'corners': corner_codes, 'outputs': [o['name'] for o in spec_tb.get('outputs') or []],
          'delivery_plan': spec_tb.get('delivery'), 'per_code_variables': per_code_bias or None,
          'note': ('L-e of VCO TB Generator: one corner per adopted code (CODE_n), supply sweep (PUSH_n) and temperature '
                   'sweep (TEMP_n) at the lowest/center/highest code, power per supply, swing, harmonics, output DC'
                   if tb_level == 'L-e' else
                   'L-c of VCO TB Generator (f0, PN, supply power at the compared codes); the delivery level L-e adds the '
                   'code sweep, pushing, temperature drift and the other delivery outputs')}
    from . import flow as F
    tr['hb_settings'] = hb_settings
    diag = []
    if hb_settings['harmonics'] < F.MEASURE_HARMONICS:
        # the CLI side was measured below the delivery harmonics (a candidate added before the delivery harmonics rule): Maestro matches it,
        # both are unconverged; re-measure from regress (docs/RULES.md Qualification, Delivery testbench)
        diag.append('MAESTRO_LOW_HARMONICS')
        tr['remedy'] = ('the candidate was measured with %d HB harmonics (< %d): launch run --task %s --from regress'
                        % (hb_settings['harmonics'], F.MEASURE_HARMONICS, _task_dir(flow)))
    cs['tb_receipt'] = tr
    _set(flow, 'tb', 'prepared', tr, diag)
    return _verdict(flow, 'tb')


def _num(v):
    v = v.get('value') if isinstance(v, dict) else v
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _spectre_power(result):
    """CLI power split: supply sources (VDD_SRC, VDDB_SRC: what Maestro's supply PDC sums), bias and register drive
    sources (VBIAS_SRC, V_<reg>_<bit>: counted in the CLI total only)."""
    sp = result.get('supply_power_mw') or {}
    supply = sum(v for k, v in sp.items() if _is_supply(k))
    other = sum(v for k, v in sp.items() if not _is_supply(k))
    return (supply if sp else None), (other if sp else None), {k: v for k, v in sp.items() if abs(v) > 1e-6}


def _is_supply(name):
    """Is a key of a result's supply_power_mw a supply source (VDD, VDDB)? The CLI netlist names the saved currents
    (VDD_SRC:p, VDDB_SRC:p); a result of the measure-layer entry names the sources of the fixture (VDD, VDDB)."""
    return str(name).startswith(('VDD_SRC', 'VDDB_SRC')) or str(name) in ('VDD', 'VDDB')


def _maestro_power(outs):
    pw = [_num(v) for k, v in outs.items() if k.startswith('VCO_HB_') and k.endswith('_PDC_W') and k != 'VCO_HB_PDC_TOTAL_W']
    return sum(x for x in pw if x is not None) * 1e3 if pw and all(x is not None for x in pw) else None


BIAS_VARIABLES = ('VDD', 'VDC', 'VDDB')


def _cli_parameters(result):
    """Supply/bias parameters of a CLI result's netlist (its tb.scs `parameters` lines; for a result of the
    measure-layer entry the netlist the entry ran, input.scs in the record directory): {name: float}."""
    text = None
    for name in ('tb.scs', 'input.scs'):
        try:
            text = (Path(result['path']) / name).read_text()
            break
        except (OSError, KeyError, TypeError):
            continue
    if text is None:
        return {}
    out = {}
    for line in re.findall(r'^parameters (.*)$', text, re.M):
        for name, value in re.findall(r'(\w+)=(\S+)', line):
            v = _num(value)
            if name in BIAS_VARIABLES and v is not None:
                out[name] = v
    return out


def compare(points, corner_codes, offsets, tol_f_rel=0.01, tol_p_rel=0.05, tol_pn_db=1.0, reference=None):
    """Spectre netlist result vs Maestro point of the same code (CODE / L-c corners; PUSH and TEMP corners are not
    nominal): frequency, power (supply sources on both sides; the CLI total also counts the bias and register drive
    sources), PN per offset. `reference` {code json: result} adds the Spectre run with the native schematic's device
    models (model check) to separate MODEL_OVERRIDES from testbench differences."""
    rows = []
    by_code = {json.dumps(v['code'], sort_keys=True): v for v in corner_codes.values()}
    for p in points:
        if str(p.get('corner', '')).split('_')[0] in ('PUSH', 'TEMP'):
            continue
        cc = corner_codes.get(p.get('corner'))
        if not cc and by_code:
            var = p.get('variables') or {}
            codes = {k: _num(var.get(k.upper() + '_CODE')) for k in next(iter(corner_codes.values()))['code']}
            code = {k: int(v) for k, v in codes.items() if v is not None and v.is_integer()}
            cc = by_code.get(json.dumps(code, sort_keys=True))
        if not cc:
            continue
        outs = p.get('outputs') or {}
        sr = read_json(cc['result'])
        sm = sr.get('metrics') or {}
        f_m = _num(outs.get('VCO_HB_F0_Hz'))
        p_m = _maestro_power(outs)
        p_sup, p_oth, parts = _spectre_power(sr)
        row = {'corner': p.get('corner'), 'code': cc['code'], 'spectre_result': cc['result'], 'maestro_status': p.get('native_status'),
               'f_spectre_hz': sm.get('frequency_hz'), 'f_maestro_hz': f_m,
               'p_spectre_total_mw': sm.get('power_mw'), 'p_spectre_supply_mw': p_sup, 'p_spectre_bias_registers_mw': p_oth,
               'p_maestro_mw': p_m}
        row['df_ppm'] = (f_m / sm['frequency_hz'] - 1) * 1e6 if f_m and sm.get('frequency_hz') else None
        row['f_rel'] = abs(row['df_ppm']) / 1e6 if row['df_ppm'] is not None else None
        ref_p = p_sup if p_sup is not None else sm.get('power_mw')
        row['dp_supply_pct'] = (p_m / ref_p - 1) * 100 if p_m and ref_p else None
        row['dp_total_pct'] = (p_m / sm['power_mw'] - 1) * 100 if p_m and sm.get('power_mw') else None
        row['p_rel'] = abs(row['dp_supply_pct']) / 100 if row['dp_supply_pct'] is not None else None
        over, notes = [], []
        # the point ran at the CLI result's supplies and bias
        cli, var = _cli_parameters(sr), p.get('variables') or {}
        bias = {k: [cli[k], _num(var.get(k))] for k in BIAS_VARIABLES if k in cli and _num(var.get(k)) is not None}
        row['bias_checked'] = sorted(bias)
        off = {k: v for k, v in bias.items() if abs(v[0] - v[1]) > 1e-6 * max(1.0, abs(v[0]))}
        if off:
            over.append('bias')
            notes.append('Maestro bias differs from the CLI netlist: %s' % ', '.join('%s %.6g vs %.6g' % (k, v[1], v[0])
                                                                                    for k, v in sorted(off.items())))
        if row['f_rel'] is None or row['f_rel'] > tol_f_rel:
            over.append('frequency')
        if row['p_rel'] is None or row['p_rel'] > tol_p_rel:
            over.append('power')
        if p_oth:
            notes.append('CLI total includes %.4f mW of bias/register drive sources (%s), not in the Maestro supply PDC'
                         % (p_oth, ', '.join('%s %.4f' % (k, v) for k, v in parts.items() if not _is_supply(k))))
        for o in offsets:
            tok = format(float(o), '.15g').replace('.', 'p').replace('+', '')
            pm = _num(outs.get('VCO_HBNOISE_PN_%sHz_dBc_Hz' % tok))
            ps = sm.get('pn_%d_dbc_hz' % int(o))
            row['pn_%d_spectre' % int(o)] = ps
            row['pn_%d_maestro' % int(o)] = pm
            row['pn_%d_delta_db' % int(o)] = (pm - ps) if pm is not None and isinstance(ps, (int, float)) else None
            if row['pn_%d_delta_db' % int(o)] is None or abs(row['pn_%d_delta_db' % int(o)]) > tol_pn_db:
                over.append('pn_%d' % int(o))
        ref = (reference or {}).get(json.dumps(cc['code'], sort_keys=True))
        if ref and ref.get('status') == 'measured':
            rm = ref['metrics']
            r_sup = _spectre_power(ref)[0]
            row['f_spectre_native_models_hz'] = rm.get('frequency_hz')
            row['df_ppm_vs_native_models'] = (f_m / rm['frequency_hz'] - 1) * 1e6 if f_m and rm.get('frequency_hz') else None
            row['dp_supply_pct_vs_native_models'] = (p_m / r_sup - 1) * 100 if p_m and r_sup else None
            row['model_effect_f_ppm'] = (rm['frequency_hz'] / sm['frequency_hz'] - 1) * 1e6 if sm.get('frequency_hz') else None
            row['model_effect_p_supply_pct'] = (r_sup / p_sup - 1) * 100 if r_sup and p_sup else None
            for o in offsets:
                v = rm.get('pn_%d_dbc_hz' % int(o))
                pm = row['pn_%d_maestro' % int(o)]
                row['pn_%d_delta_db_vs_native_models' % int(o)] = (pm - v) if pm is not None and isinstance(v, (int, float)) else None
        elif ref:
            row['model_check'] = 'reference run failed: %s' % (ref.get('error') or ref.get('failure_class'))
        row['over_tolerance'] = over
        row['notes'] = '; '.join(notes)
        rows.append(row)
    return rows


def tb_differences(cdir, spec_tb, overrides=None, netlist=None):
    """What differs between the CLI testbench (generated tb.scs, the netlist results) and the delivery testbench (tbgen
    spec on the native schematic): listed with the comparison, so a deviation is never silently attributed.
    netlist: the netlist of a Spectre result that was measured through the measure-layer entry (input.scs of its
    record: the suite testbench of the TB Generator on the generated circuit); the Spectre side is then read from it."""
    import re
    tbs = (Path(cdir) / 'tb.scs').read_text()
    out = []
    regs = spec_tb.get('registers') or []
    rails = sorted({r.get('vdd') for r in regs})
    entry = None
    if netlist is not None:
        try:
            entry = Path(netlist).read_text()
        except OSError:
            entry = None
    maestro_reg = ('Verilog-A decimal register per register: (((CODE >> i) & 1) ^ invert) * V(%s, vss), invert %s'
                   % ('/'.join(str(x) for x in rails), sorted({r.get('invert', 0) for r in regs})))
    if entry is not None:
        # the Spectre results came through the measure entry: the testbench of both sides is built by the TB Generator
        names = re.findall(r'^(REG_\w+) \(.*\) (\S+) .*DEC_CODE=(\w+)', entry, re.M)
        params = dict(re.findall(r'(\w+)=(\S+)', ' '.join(re.findall(r'^parameters (.*)$', entry, re.M))))
        out.append({'item': 'register drive',
                    'spectre': 'Verilog-A decimal register per register (the suite testbench of the measure entry): %s'
                    % ', '.join('%s DEC_CODE=%s' % (n, v) for n, _m, v in names),
                    'maestro': maestro_reg,
                    'effect': 'the same register model on both sides; the Spectre power_mw counts the supply current of the '
                              'registers and the bias source by the design rule, Maestro compares the supply PDC'})
        hb = (re.search(r'^hb .*$', entry, re.M) or [''])[0]
        hb = re.sub(r'\b(VCO_\w+)\b', lambda m: '%s (%s)' % (params.get(m.group(1), '?'), m.group(1)), hb)
        tbs = entry
    else:
        out.append({'item': 'register drive', 'spectre': 'one vsource per bit, dc = %s*bit (bit = floor(CODE/2^i) mod 2)'
                    % ('VDD' if any('V_main_0 (%s 0) vsource dc=VDD*' % pin in tbs for pin in ('main_B0', 'MAIN_B0')) else 'VDDB'),
                    'maestro': maestro_reg,
                    'effect': 'same logic levels; the CLI counts the DC power of the bit sources in power_mw, Maestro does not '
                              '(ideal Verilog-A outputs; supply PDC only)'})
        hb = (re.search(r'^hb .*$', tbs, re.M) or [''])[0]
    mh = next((a['parameters'] for a in spec_tb.get('analyses', []) if a.get('kind') == 'hb'), {})
    out.append({'item': 'HB analysis', 'spectre': hb.split(' hb ', 1)[-1][:300],
                'maestro': ', '.join('%s=%s' % (k, mh.get(k)) for k in ('oscmethod', 'oscic', 'errpreset', 'maxharms', 'oversample', 'fundfreqs',
                                                                        'autosteady', 'tstab', 'tstabmethod') if k in mh),
                'effect': 'compare actual HB and HBNOISE settings in the point netlists'})
    ic = (re.search(r'^ic .*$', tbs, re.M) or [''])[0]
    out.append({'item': 'initial condition', 'spectre': ic, 'maestro': json.dumps(spec_tb.get('initial_conditions')),
                'effect': 'start state only'})
    out.append({'item': 'bias / supplies', 'spectre': ', '.join(re.findall(r'^(V\w*SRC) .*$', tbs, re.M)),
                'maestro': ', '.join('%s=%s' % (x['name'], x['value']) for x in (spec_tb.get('supplies') or []) + (spec_tb.get('controls') or []))
                + ''.join('; %s=%s' % (k, (spec_tb.get('variables') or {}).get(k)) for k in ('VDD', 'VDC', 'VDDB')
                          if k in (spec_tb.get('variables') or {})),
                'effect': 'same values at every code (a per-code bias table is an expression of the main code on the '
                          'Maestro side, the per-code netlist value on the Spectre side); power compared supply to supply'})
    out.append({'item': 'temperature', 'spectre': (re.search(r'temp=(\S+)', tbs) or [None, None])[1],
                'maestro': (spec_tb.get('simulator_options') or {}).get('temp'), 'effect': 'nominal points only'})
    if overrides:
        out.append({'item': 'device models (MODEL_OVERRIDES)', 'spectre': 'program-built models in the netlist: ' + overrides.strip().replace('\n', '; '),
                    'maestro': 'native schematic: the PDK master of the role',
                    'effect': 'the bank switch device differs; its share is measured by the model check (Spectre CLI with '
                              'the native models) when it runs'})
    return out


def model_check(flow, cdir, codes, timeout_s=300):
    """Spectre CLI runs of the candidate with the native schematic's device models (bank_switch_lvt=0: the PDK RF switch
    instead of the program-built low-Vt one) at the compared codes: a diagnostic outside the flow task, one locked
    `launch simulate` per code. Returns {code json: result}."""
    from ..kernel.generator import generate, set_codes
    d = _chain_dir(flow, 'maestro') / 'model-check'
    base = read_json(Path(cdir) / 'project.json')
    from ..kernel.bank_device import LEGACY, RF
    if base.get('switch_device') not in (None, LEGACY):
        return {}
    if 'bank_switch_lvt' not in (base.get('parameters') or {}) and not (read_json(Path(cdir) / 'binding.json').get('bank_switch')):
        return {}
    out = {}
    flow._model_check_runs = 0
    if 'chain' in measure_entry(flow):
        return _model_check_entry(flow, d, base, codes, timeout_s)
    for code in codes:
        tag = _tag(code)
        res = d / tag / 'sim' / 'result.json'
        if not res.is_file():
            flow._model_check_runs += 1
            p = copy.deepcopy(base)
            if p.get('switch_device') == LEGACY:
                p['switch_device'] = RF
            else:
                p['parameters']['bank_switch_lvt'] = 0
            # The generated tail array derives its code from main when it is absent from project.registers.
            set_codes(p, {k: v for k, v in code.items() if k != 'tail' or k in p['registers']})
            if not (d / tag).is_dir():
                generate(p, d / tag)
            _disk_gate(flow)
            _call(_lock() + [_launch(), 'simulate', str(d / tag), '--output', str(d / tag / 'sim'), '--timeout', str(timeout_s)],
                  d, timeout_s + 7200, 'simulate-' + tag)
        try:
            out[json.dumps(code, sort_keys=True)] = read_json(res)
        except (OSError, ValueError):
            out[json.dumps(code, sort_keys=True)] = {'status': 'failed', 'error': 'no result (%s)' % res}
    return out


def _model_check_entry(flow, d, base, codes, timeout_s):
    """model_check with the cell option measure_entry naming `chain`: the compared codes are points of one OSC_PN
    call of the measure-layer entry (delivery fidelity, the candidate's HB settings) on the first generated directory
    with the native device models; the record of each code is <code>/sim/result.json as before."""
    from ..kernel.bank_device import LEGACY, RF
    from ..kernel.generator import generate, set_codes
    from ..measure import osc as MO, tb as MT
    out, todo = {}, []
    for code in codes:
        tag = _tag(code)
        if not (d / tag / 'sim' / 'result.json').is_file():
            p = copy.deepcopy(base)
            if p.get('switch_device') == LEGACY:
                p['switch_device'] = RF
            else:
                p['parameters']['bank_switch_lvt'] = 0
            set_codes(p, {k: v for k, v in code.items() if k != 'tail' or k in p['registers']})
            if not (d / tag).is_dir():
                generate(p, d / tag)
            todo.append(d / tag)
    if todo:
        _disk_gate(flow)
        hooks = MO.process_hooks()
        counted = []
        try:
            MO.run_states(todo[0], todo, qualify_steady=True, timeout_s=timeout_s, lock=MT.site_lock() or False,
                          before_run=lambda kind, cwd: (counted.append(cwd), hooks['before_run'](kind, cwd)),
                          after_run=hooks['after_run'], record_name='sim')
        except MT.MeasureError as exc:
            for t in todo:
                write_json(t / 'sim' / 'result.json', {'status': 'failed', 'error': 'measure entry: %s' % str(exc)[:300],
                                                      'failure_class': 'infrastructure'})
        flow._model_check_runs = len(counted)
    for code in codes:
        res = d / _tag(code) / 'sim' / 'result.json'
        try:
            out[json.dumps(code, sort_keys=True)] = read_json(res)
        except (OSError, ValueError):
            out[json.dumps(code, sort_keys=True)] = {'status': 'failed', 'error': 'no result (%s)' % res}
    return out


def _attribution(rows, tol):
    """Why the Spectre netlist results and the Maestro points differ (or 'within tolerance'); 'to investigate' when the
    measured parts do not explain a deviation."""
    out = []
    for r in rows:
        if not r['over_tolerance']:
            continue
        causes = []
        if 'f_spectre_native_models_hz' in r:
            fx, px = r.get('df_ppm_vs_native_models'), r.get('dp_supply_pct_vs_native_models')
            pn_ok = all(r.get(k) is None or abs(r[k]) <= tol['pn_abs_db'] for k in r if k.endswith('_delta_db_vs_native_models'))
            if fx is not None and abs(fx) <= tol['frequency_rel'] * 1e6 and (px is None or abs(px) <= tol['power_rel'] * 100) and pn_ok:
                causes.append('device models (MODEL_OVERRIDES): with the native models the CLI agrees with Maestro '
                              '(df %.0f ppm, dP %s %%)' % (fx, None if px is None else round(px, 2)))
            else:
                causes.append('testbench differences remain with the native models (df %s ppm, dP %s %%): to investigate'
                              % (None if fx is None else round(fx), None if px is None else round(px, 2)))
        else:
            causes.append(None)                 # not re-simulated at this code: decided from the checked codes below
        out.append({'code': r['code'], 'over_tolerance': r['over_tolerance'], 'cause': '; '.join(c for c in causes if c),
                    'checked': 'f_spectre_native_models_hz' in r})
    checked = [a for a in out if a['checked']]
    explained = bool(checked) and all(a['cause'].startswith('device models') for a in checked)
    for a in out:
        if not a['checked']:
            a['cause'] = ('device models (MODEL_OVERRIDES) explain the deviation at the re-simulated codes %s; this code was '
                          'not re-simulated' % [x['code'] for x in checked]) if explained else 'to investigate (no model check at this code)'
    return out


STEADY_ISSUES = ('HB_STEADY_STATE_UNVERIFIED', 'HB_STEADY_STATE_NOT_DETECTED')
TERMINAL_ISSUE = 'missing zero-error Spectre terminal summary or native status is not done'
_STEADY_POSITIVE = re.compile(r'(?m)^\s*\d+(?:\.\d+)?% of the nodes have reached steady-state after ')
_POINT_MARK = re.compile(r'(?m)^-{3,}\s*Point\s+(\d+)\s*-{3,}\s*$')
_PSF_OPEN = re.compile(r'(?m)^Opening the PSF(?:ASCII)? file (\S+)/[^/\s]+ \.\.\.')
_ERROR_LINE = re.compile(r'(?m)^\s*ERROR \(')
_TERMINAL = re.compile(r'(?im)^spectre completes with (\d+) errors?[, .]')


def _log_segments(log_real, text):
    """Per-point segments of a Maestro Spectre log that several points share (the session runs the points one after the
    other in one Spectre process and every point's psf/spectre.out links to the first point's log):
    (preamble, [{'text', 'mark', 'dirs'}]) split at the `----- Point N -----` lines (else at each HB analysis header);
    'dirs' are the PSF directories the segment writes (`Opening the PSF file <dir>/...`, relative to the session's
    netlist directory). None when the log has no point structure."""
    marks = [(m.start(), m.group(1)) for m in _POINT_MARK.finditer(text)]
    if not marks:
        marks = [(m.start(), None) for m in re.finditer(r'Harmonic Balance Steady State Analysis', text)]
    if not marks:
        return None
    netlist = Path(log_real).parent.parent / 'netlist'
    bounds = [m[0] for m in marks] + [len(text)]
    segs = []
    for (start, mark), end in zip(marks, bounds[1:]):
        seg = text[start:end]
        segs.append({'text': seg, 'mark': mark,
                     'dirs': {os.path.realpath(os.path.join(str(netlist), m.group(1))) for m in _PSF_OPEN.finditer(seg)}})
    return text[:marks[0][0]], segs


def _steady_of(text):
    """Steady-state evidence of one point's one-tier HB log text (docs/RULES.md Delivery testbench, CLI parity):
    'failed' (SPCRTRF-15311), 'detected' (the tstab confirmation), 'not_detected' (the tstab ran to its stop without
    the confirmation -- SPCRTRF-15310 or no message, Spectre 18.1 does not always print it -- and the HB converged: a
    warning, as for the CLI measurement of the same netlist, simulator.py), 'unverified' (no converged HB)."""
    if 'SPCRTRF-15311' in text:
        return 'failed'
    if _STEADY_POSITIVE.search(text):
        return 'detected'
    if re.search(r'(?m)^Fundamental frequency is ', text):
        return 'not_detected'
    return 'unverified'


def qualify_maestro_steady(run):
    """Steady-state and error evidence of every point from its own log.
    tbgen reads each point's psf/spectre.out whole; Maestro may run all points in one Spectre session whose log every
    point links to, so one point's error could fail every point of the run. Here the points sharing a
    log (same real path) read only their segment (_log_segments, matched by the PSF directory it writes); a point whose
    segment cannot be located keeps 'uncertain' (no failure). The steady-state verdict (_steady_of) replaces tbgen's
    HB_STEADY_STATE_* issue; 'not_detected' is a warning (STEADY_WARN, the CLI rule), 'unverified'/'failed' fail the
    point. A shared log with a non-zero error count fails only the points whose segment holds an ERROR line (errors
    before the first point fail all its points; an unsegmented log keeps tbgen's verdict). Recomputes the point
    completion and the run status; records `steady_requalified` on the run."""
    points = run.get('points') or []
    issues = run.setdefault('issues', [])
    groups = {}
    for p in points:
        if p.get('native_status') == 'done' and p.get('psf_dir'):
            log = Path(p['psf_dir']) / 'spectre.out'
            if log.is_file():
                groups.setdefault(os.path.realpath(str(log)), []).append(p)
    counts = {}
    for real, pts in groups.items():
        try:
            text = Path(real).read_text(errors='replace')
        except OSError:
            continue
        shared = len(pts) > 1
        parsed = _log_segments(real, text) if shared else None
        term = _TERMINAL.search(text)
        n_err = int(term.group(1)) if term else None
        for p in pts:
            pi = p.setdefault('issues', [])
            steady = p.setdefault('steady_state', {})
            seg, where = text, 'own log'
            if shared:
                hit = [s for s in (parsed[1] if parsed else []) if os.path.realpath(p['psf_dir']) in s['dirs']]
                seg = hit[0]['text'] if len(hit) == 1 else None
                where = ('shared log (%d points), segment Point %s' % (len(pts), hit[0]['mark'])) if seg is not None \
                    else 'shared log (%d points), segment not located' % len(pts)
            status = _steady_of(seg) if seg is not None else 'uncertain'
            steady.update(status=status, detected=status == 'detected', transient_detected=status == 'detected',
                          basis='tstab' if status == 'detected' else None, evidence_scope=where,
                          warning={'not_detected': 'HB_STEADY_STATE_NOT_DETECTED', 'uncertain': 'HB_STEADY_STATE_UNCERTAIN'}.get(status),
                          qualification='CLI rule: tstab without the confirmation is a warning when the HB converged'
                          if status == 'not_detected' else None)
            counts[status] = counts.get(status, 0) + 1
            for x in [x for x in pi if x in STEADY_ISSUES]:
                pi.remove(x)
                if x in issues:
                    issues.remove(x)
            if status in ('failed', 'unverified'):
                x = 'HB_STEADY_STATE_NOT_DETECTED' if status == 'failed' else 'HB_STEADY_STATE_UNVERIFIED'
                pi.append(x)
                issues.append(x)
            # errors of a shared log belong to the segment that prints them
            if shared and TERMINAL_ISSUE in pi and parsed and n_err is not None:
                pre_err = bool(_ERROR_LINE.search(parsed[0]))
                own_err = bool(_ERROR_LINE.search(seg)) if seg is not None else None
                if n_err == 0 or (own_err is False and not pre_err):
                    pi.remove(TERMINAL_ISSUE)
                    if TERMINAL_ISSUE in issues:
                        issues.remove(TERMINAL_ISSUE)
                    p['error_evidence'] = 'shared log: no ERROR line in the point\'s segment (%s errors in the session)' % n_err
            comp = p.setdefault('completion', {})
            if not pi:
                comp['state'] = 'completed'
            elif comp.get('state') == 'completed':
                comp['state'] = 'failed'
    if counts:
        run['steady_requalified'] = {'counts': counts, 'shared_logs': sum(1 for v in groups.values() if len(v) > 1)}
    if points:
        ok = not issues and all((p.get('completion') or {}).get('state') == 'completed' for p in points)
        run['status'] = 'completed' if ok else 'failed'


qualify_maestro_onetier = qualify_maestro_steady      # the former name


MAESTRO_NATIVE_S_PER_POINT = 120     # native (Virtuoso) time allowed per Maestro point, + MAESTRO_NATIVE_BASE_S
MAESTRO_NATIVE_BASE_S = 900


def maestro_runtime(tbgen, prepared):
    """The prepared test with the native timeout scaled to its points (long multi-point runs on a loaded host can exceed
    tbgen's default 1800 s and are killed -- NATIVE_FAILED rc 124):
    timeout_seconds = max(the prepared value or 1800, BASE + PER_POINT x points), spec_hash recomputed with tbgen's
    digest (the runtime is not part of the Maestro setup). The prepared file itself is not changed. Returns the
    prepared dict (a copy when changed)."""
    try:
        import importlib
        spec = prepared['spec']
        n = len(importlib.import_module(tbgen.__name__ + '.effective').expected_conditions(spec))
        digest = importlib.import_module(tbgen.__name__ + '.spec').digest
        if digest(spec) != prepared.get('spec_hash'):
            return prepared                  # not ours to re-sign: tbgen refuses it as it is
    except Exception:  # noqa: BLE001 - an unknown tbgen keeps its own runtime
        return prepared
    rt = dict(spec.get('runtime') or {})
    want = MAESTRO_NATIVE_BASE_S + MAESTRO_NATIVE_S_PER_POINT * n
    if int(rt.get('timeout_seconds') or 1800) >= want:
        return prepared
    rt['timeout_seconds'] = int(want)
    spec = dict(spec, runtime=rt)
    return dict(prepared, spec=spec, spec_hash=digest(spec))


def _maestro_run(tbgen, prepared):
    try:
        run = _slot_retry(tbgen.run, prepared)
    except Exception as exc:  # noqa: BLE001
        run = {'schema': 'vco-tbgen.failure.v1', 'status': 'failed', 'error': '%s: %s' % (type(exc).__name__, str(exc)[:500])}
    if any(a.get('kind') == 'hb' and a['parameters'].get('oscmethod') == 'onetier'
           for a in (prepared.get('spec') or {}).get('analyses', [])):
        qualify_maestro_steady(run)
    return run, tbgen.results(run)


FLATTENING_CRASH = ('Internal error found in spectre', 'during hierarchy flattening', 'FATAL (SPECTRE-18)')
MAESTRO_CRASH_RETRIES = 2     # further Maestro runs while points end in the flattening SPECTRE-18 (docs/RULES.md Delivery testbench)


def _maestro_flattening_crashes(result):
    """spectre.out of the failed points that end in the Spectre 18.1 hierarchy-flattening SPECTRE-18 (point-local)."""
    logs = []
    for point in result.get('points') or []:
        if not point.get('psf_dir') or point.get('native_status') == 'done':
            continue
        log = Path(point['psf_dir']) / 'spectre.out'
        try:
            text = log.read_text(errors='replace')
        except OSError:
            continue
        if all(s in text for s in FLATTENING_CRASH):
            logs.append(str(log))
    return logs


def _point_key(point):
    return '%s|%s' % (point.get('test'), point.get('corner'))


def _point_ok(point):
    return point.get('native_status') == 'done' and (point.get('completion') or {}).get('state') == 'completed'


def merge_maestro_attempts(runs, coverage=None):
    """One run handle from repeated Maestro runs of the same prepared test: every point (test, corner) is taken from the
    first attempt where it completed, else from the last attempt; the run-level issues are the chosen points' issues
    plus the coverage of the merged points (`coverage(points) -> (coverage, issues)`, tbgen.effective.verify_coverage on
    the effective contract; without it the last attempt's non-point issues). The attempts stay on disk (their RDB
    histories); each point keeps its own rdb/history. Returns the merged handle or None when the attempts cannot be
    merged (a failure handle, or a (test, corner) that is not unique)."""
    runs = [r for r in runs if isinstance(r, dict)]
    if not runs or any(r.get('schema') != 'vco-tbgen.run.v1' for r in runs):
        return None
    order, chosen = [], {}
    for i, run in enumerate(runs):
        keys = [_point_key(p) for p in run.get('points') or []]
        if len(keys) != len(set(keys)):
            return None
        for p in run.get('points') or []:
            k = _point_key(p)
            if k not in chosen:
                order.append(k)
            if k not in chosen or not _point_ok(chosen[k][1]):
                chosen[k] = (i, p)
    points = [chosen[k][1] for k in order]
    issues = [x for p in points for x in (p.get('issues') or [])]
    last = runs[-1]
    out = dict(last, points=points, attempts=[{'history': r.get('history'), 'rdb': r.get('rdb'), 'status': r.get('status'),
                                                'manifest_path': r.get('manifest_path'),
                                                'points_completed': sum(1 for p in r.get('points') or [] if _point_ok(p))}
                                               for r in runs],
               point_attempt={k: chosen[k][0] for k in order})
    if coverage is not None:
        cov, cov_issues = coverage(points)
        out['coverage'] = cov
        issues += list(cov_issues)
    else:
        own = {x for p in last.get('points') or [] for x in (p.get('issues') or [])}
        issues += [x for x in last.get('issues') or [] if x not in own]
    if not points:
        issues.append('no result points')
    out['issues'] = issues
    out['status'] = 'completed' if not issues and all(_point_ok(p) for p in points) else 'failed'
    return out


def _coverage_of(tbgen, run):
    """verify_coverage of tbgen on the run's effective contract (None when unavailable)."""
    try:
        import importlib
        eff = importlib.import_module(tbgen.__name__ + '.effective')
        contract = read_json(run['effective_contract'])
        expected = eff.expected_conditions(contract)
        test = contract['maestro']['test']
        return lambda points: eff.verify_coverage(points, expected, test)
    except Exception:  # noqa: BLE001 - fall back to the last attempt's issues
        return None


def _maestro_unqualified(result):
    """(test|corner) keys of the points that ended without steady-state evidence or without the zero-error terminal
    summary and nothing else (no crash, no missing output): the ones another run of the same test can complete."""
    out = []
    for p in result.get('points') or []:
        if _point_ok(p):
            continue
        issues = p.get('issues') or []
        if issues and all(x in STEADY_ISSUES or x == TERMINAL_ISSUE for x in issues):
            out.append(_point_key(p))
    return out


def _maestro_retry_reason(res):
    if res.get('status') == 'completed':
        return [], []
    return _maestro_flattening_crashes(res), _maestro_unqualified(res)


def _maestro_with_retries(tbgen, prepared, d, retries=None):
    """Maestro run of the delivery test; while failed points end in the hierarchy-flattening SPECTRE-18 (random instance,
    a few percent of the points per run, not reproduced by a single replay) or ended without
    steady-state / terminal evidence only, the same prepared test runs again (at most
    `retries`, MAESTRO_CRASH_RETRIES) and the attempts are merged point by point. Every attempt stays on disk
    (maestro/attempt-N.json and its RDB history). Returns (run, results, record or None)."""
    retries = MAESTRO_CRASH_RETRIES if retries is None else retries
    run, res = _maestro_run(tbgen, prepared)
    runs, record = [run], None
    crashes, unq = _maestro_retry_reason(res)
    while (crashes or unq) and len(runs) <= retries:
        if record is None:
            record = {'max_retries': retries, 'attempts': []}
        record['attempts'].append({'attempt': len(runs), 'crash_logs': crashes, 'unqualified_points': unq})
        write_json(d / ('attempt-%d.json' % len(runs)), runs[-1])
        nxt, _ = _maestro_run(tbgen, prepared)
        runs.append(nxt)
        merged = merge_maestro_attempts(runs, _coverage_of(tbgen, nxt) if isinstance(nxt, dict) and nxt.get('effective_contract') else None)
        if merged is None:
            # not mergeable: the last attempt stands alone
            run, res = nxt, tbgen.results(nxt)
            record['merge'] = 'not mergeable (failure handle or duplicate corners): last attempt used'
        else:
            run, res = merged, tbgen.results(merged)
            record['merge'] = 'per point (test, corner): first completed attempt'
        crashes, unq = _maestro_retry_reason(res)
    if record is not None:
        write_json(d / ('attempt-%d.json' % len(runs)), runs[-1])
        record.update(runs=len(runs), retries=len(runs) - 1, remaining_crash_logs=crashes, remaining_unqualified=unq,
                      point_attempt=run.get('point_attempt') if isinstance(run, dict) else None)
        write_json(d / 'flattening-retry.json', record)
    return run, res, record


def _nominal(corner):
    """A CODE (nominal, compared) corner: not a PUSH/TEMP delivery-measurement corner."""
    return str(corner or '').split('_')[0] not in ('PUSH', 'TEMP')


def maestro_gaps(run, res):
    """The delivery-measurement points (PUSH/TEMP) without a result when every nominal (CODE) point the comparison needs
    completed: [{'corner', 'issues'}] -- the run-level
    issues must be those points' issues plus a coverage mismatch that misses PUSH/TEMP conditions only. None when the
    failure touches the comparison (a nominal point, no points, another run-level issue): the step stays blocked."""
    pts = res.get('points') or []
    if not pts:
        return None
    bad = [p for p in pts if not _point_ok(p)]
    if any(_nominal(p.get('corner')) for p in bad):
        return None
    rest = list(res.get('issues') or [])
    for p in bad:
        for x in p.get('issues') or []:
            if x in rest:
                rest.remove(x)
    cov = (run.get('coverage') if isinstance(run, dict) else None) or {}
    missing = cov.get('missing') or []
    for x in rest:
        if not str(x).startswith('point coverage mismatch'):
            return None
        if not missing or cov.get('unexpected') or any(_nominal(m.get('corner')) for m in missing):
            return None
    out = [{'corner': p.get('corner'), 'issues': p.get('issues') or [], 'steady_state': (p.get('steady_state') or {}).get('status')}
           for p in bad]
    out += [{'corner': m.get('corner'), 'issues': ['no result point'], 'variables': m.get('variables')} for m in missing]
    return out


def drop_duplicate_responses(workspace, run, results_file, res):
    """The tbgen transaction leaves response.json next to run.json in every run_* folder, byte for byte the same (4 MB per
    delivery run). Once results.json is written and reads back with the same status and point count, delete those
    duplicates (also the manifest_path of the run and its attempts); a response.json that differs from its run.json stays.
    Returns the deleted paths."""
    try:
        back = read_json(results_file)
        if back.get('status') != res.get('status') or len(back.get('points') or []) != len(res.get('points') or []):
            return []
    except (OSError, ValueError):
        return []
    import filecmp
    found = set()
    if workspace:
        found.update(Path(workspace).glob('run_*/response.json'))
    for r in [run] + list((run.get('attempts') or []) if isinstance(run, dict) else []):
        mp = r.get('manifest_path') if isinstance(r, dict) else None
        if mp and Path(mp).name == 'response.json':
            found.add(Path(mp))
    gone = []
    for f in sorted(found):
        sibling = f.with_name('run.json')
        try:
            if f.is_file() and sibling.is_file() and filecmp.cmp(str(f), str(sibling), shallow=False):
                f.unlink()
                gone.append(str(f))
        except OSError:
            continue
    return gone


def maestro(flow, skip=False, tol_f_rel=0.005, tol_p_rel=0.05, tol_pn_db=1.0, model_check_codes='ends'):
    from ..autodesign.cellflow import StepBlocked
    cs = _cs(flow)
    if skip:
        _set(flow, 'maestro', 'skipped', {'note': 'managed skip: the delivery lists the Maestro run and the comparison as missing'}, ['SKIPPED'])
        return _verdict(flow, 'maestro')
    tr = cs.get('tb_receipt')
    if not tr:
        raise StepBlocked('no delivery testbench (tb step: %s)' % ((cs.get('tb') or {}).get('verdict')), verdict='blocked',
                          diagnosis=['NO_TESTBENCH'])
    tbgen = _tbgen()
    _disk_gate(flow, NATIVE_MIN_FREE_BYTES)
    cand, cdir = _candidate(flow)
    prepared = maestro_runtime(tbgen, read_json(tr['prepared']))
    d = _chain_dir(flow, 'maestro')
    t0 = time.time()
    run, res, retry = _maestro_with_retries(tbgen, prepared, d)
    write_json(d / 'run.json', run)
    write_json(d / 'results.json', res)
    drop_duplicate_responses(tr.get('workspace'), run, d / 'results.json', res)
    gaps = None
    if res.get('status') != 'completed':
        gaps = maestro_gaps(run, res)
        if gaps is None:
            raise StepBlocked('Maestro run of the delivery testbench failed: %s' % '; '.join(str(x) for x in res.get('issues') or [])[:600],
                              verdict='failed', output={'run': str(d / 'run.json'), 'results': str(d / 'results.json'),
                                                        'flattening_retry': retry},
                              diagnosis=['MAESTRO_FAILED'] + (['MAESTRO_SPECTRE_CRASH'] if _maestro_flattening_crashes(res) else []))
    summary = None
    if tr.get('level') == 'L-e':
        try:
            import importlib
            mod = getattr(tbgen, 'delivery', None) or importlib.import_module(tbgen.__name__ + '.delivery')
            summarize = mod.summarize
            summary = summarize(run if run.get('points') else dict(run, points=res.get('points')), read_json(tr['spec']))
            write_json(d / 'delivery-summary.json', summary)
        except Exception as exc:  # noqa: BLE001 - the comparison does not need the summary
            summary = {'error': '%s: %s' % (type(exc).__name__, str(exc)[:300])}
    tol = {'frequency_rel': tol_f_rel, 'power_rel': tol_p_rel, 'pn_abs_db': tol_pn_db}
    sr = cs.get('schematic_receipt') or {}
    reference = {}
    if sr.get('model_overrides') and model_check_codes:
        adopted = [dict(read_json(f), _result_file=f) for f in cs.get('adopted') or []]
        pick = _tb_codes(adopted, _spec(flow), model_check_codes) if adopted else []
        by_result = {c['result']: c['code'] for c in tr['corners'].values()}
        reference = model_check(flow, cdir, [by_result.get(p['_result_file'], _code_of(p)) for p in pick])
    rows = compare(res.get('points') or [], tr['corners'], tr['offsets_hz'], tol_f_rel, tol_p_rel, tol_pn_db, reference)
    entry_netlist = None
    for f in cs.get('adopted') or []:
        try:
            first = read_json(f)
        except (OSError, ValueError):
            continue
        if (first.get('entry') or {}).get('schema'):
            entry_netlist = Path(first['path']) / 'input.scs'       # the Spectre side came through the measure entry
        break
    diffs = tb_differences(cdir, read_json(tr['spec']), sr.get('model_overrides'), netlist=entry_netlist)
    causes = _attribution(rows, tol)
    cols = list(dict.fromkeys(k for r in rows for k in r if k not in ('code', 'over_tolerance', 'notes')))
    for name in ('maestro_compare.csv', 'spectre_vs_maestro.csv'):
        with open(d / name, 'w', newline='') as f:
            w = csv.writer(f)
            regs = sorted({k for r in rows for k in r['code']})
            w.writerow(regs + cols + ['over_tolerance', 'notes'])
            for r in rows:
                w.writerow([r['code'].get(k) for k in regs] + [r.get(c) for c in cols] + [' '.join(r['over_tolerance']), r.get('notes')])
    write_json(d / 'tb_differences.json', diffs)
    expected = {json.dumps(c['code'], sort_keys=True) for c in tr['corners'].values()}
    compared = [json.dumps(r['code'], sort_keys=True) for r in rows]
    missing = [json.loads(c) for c in sorted(expected.difference(compared))]
    duplicate = len(compared) != len(set(compared))
    verdict = ('consistent' if rows and not missing and not duplicate and not any(r['over_tolerance'] for r in rows)
               else 'deviations')
    mr = {'history': res.get('history'), 'rdb': (run.get('rdb') if isinstance(run, dict) else None) or next(
          (p.get('rdb') for p in res.get('points') or [] if p.get('rdb')), None), 'run': str(d / 'run.json'),
          'results': str(d / 'results.json'), 'points': len(res.get('points') or []), 'elapsed_s': round(time.time() - t0, 1),
          'library': tr['library'], 'cell': tr['cell'], 'test': tr['test'], 'level': tr.get('level'),
          'delivery_summary': str(d / 'delivery-summary.json') if summary and 'error' not in summary else None}
    if retry:
        mr['flattening_retry'] = retry
    # the comparison (CODE corners) and the delivery-measurement coverage (PUSH/TEMP) are judged apart
    mr['coverage'] = {'verdict': 'incomplete' if gaps else 'complete', 'missing_points': gaps or [],
                      'steady_state': (run.get('steady_requalified') if isinstance(run, dict) else None)}
    if summary and 'error' not in summary:
        mr['summary'] = {k: summary.get(k) for k in ('summary', 'pushing', 'drift', 'issues')}
    cs['maestro_receipt'] = mr
    cs['comparison'] = {'file': str(d / 'maestro_compare.csv'), 'tolerances': tol, 'verdict': verdict, 'rows': rows,
                        'tb_differences': diffs, 'attribution': causes, 'missing_codes': missing,
                        'duplicate_codes': duplicate, 'model_check': {k: (v.get('metrics') or v.get('error'))
                                                                                      for k, v in reference.items()}}
    _set(flow, 'maestro', verdict, dict(mr, comparison=rows, tolerances=tol, attribution=causes, tb_differences=diffs,
                                        missing_codes=missing, duplicate_codes=duplicate, model_check_runs=getattr(flow, '_model_check_runs', 0)),
         (['MAESTRO_DEVIATION'] if verdict == 'deviations' else []) + (['MAESTRO_CAUSE_TO_INVESTIGATE'] if any('investigate' in c['cause'] for c in causes) else [])
         + (['MAESTRO_COVERAGE_INCOMPLETE'] if gaps else []),
         getattr(flow, '_model_check_runs', 0))        # CLI runs of the model check (the Maestro points run inside tbgen)
    return _verdict(flow, 'maestro')


# ------------------------------------------------------------------------------------------ G: deliver, verify
def deliver(flow, isf=False, ui=False):
    from . import package as delivery
    cs = _cs(flow)
    dest = _task_dir(flow) / 'delivery'
    if dest.exists() and any(dest.iterdir()):
        # a rerun of the step: the earlier package stays next to the new one (never deleted)
        old = dest.with_name('delivery.superseded-%s' % time.strftime('%Y%m%d-%H%M%S'))
        dest.rename(old)
        cs.setdefault('superseded_deliveries', []).append(str(old))
    out = delivery.build(_task_dir(flow), flow=flow, isf=bool(isf))
    cs['delivery'] = out['output']
    # the delivery UI's headless export (report, plots, CSV) next to the package, with the Maestro run attached
    run = Path(out['output']) / 'maestro' / 'run.json'
    out['ui_export'] = delivery.export_ui(out['output'], rdb=run if run.is_file() else None)
    man = read_json(out['manifest'])
    man['ui'] = dict(man.get('ui') or {}, export=out['ui_export'])
    write_json(out['manifest'], man)              # delivery.json is not in its own file hashes
    if ui:
        out['ui'] = delivery.open_ui(out['output'], rdb=run if run.is_file() else None)
    verdict = 'complete' if not out['missing'] else 'partial'
    _set(flow, 'deliver', verdict, out, ['DELIVERY_MISSING_' + m['item'].upper().replace('-', '_') for m in out['missing']])
    return _verdict(flow, 'deliver')


VERIFY_COMMANDS = {
    'pvt': 'launch verify <task> --stage pvt --select representative --gain h1 --resume',
    'mc': 'launch verify <task> --stage mc --runs 100 --dry-run',
    'postsim': 'launch verify <task> --stage postsim --netlist <extracted.scs>'}
VERIFY_DIAG = {'h1': 'PVT_H1_GAIN_LOW', 'band': 'PVT_BAND_SHORT'}


def verify(flow, stage='pvt', codes='representative', gain='h1', timeout_s=300, max_runs=1000, skip=False):
    """Full PVT grid of the delivered design (docs/RULES.md "PVT design points"):
    `launch verify <task> --stage pvt` on SS/TT/FF x -40/25/80 C x VDD -5/0/+5 % (27 conditions) for the chosen codes of
    the adopted code table (frozen: freeze.json; else the calibrate step's adopted states, provisional), each code with
    the aux and tail codes the TT table gives it, vdc through the current mirror (replica with the tail array), VDD and
    VDDB scaled together; the loop gain at the H1 condition of every measured code. The judgement of the acceptance rule
    (H1 gain at code 0 >= 2.5; guaranteed band [FF/-40/+5 at the table's TT lowest-frequency state, SS/80/-5 at its
    TT highest-frequency state; both states are always in the grid] meets the spec band rule) is the verdict; every other quantity is data. The child takes the sim lock per solver call itself. Never blocks: a
    failed or short grid is recorded and the delivery reports it. MC and post-layout stay interfaces (recorded todo)."""
    tdir = _task_dir(flow)
    cs = _cs(flow)
    cs.pop('verify_pvt', None)          # a rerun never reports an earlier grid
    if skip:
        _set(flow, 'verify', 'skipped', {'note': 'managed skip: the delivery lists the PVT grid as missing'}, ['SKIPPED'])
        return _verdict(flow, 'verify')
    if stage in ('mc', 'postsim'):
        _set(flow, 'verify', 'todo', {'stage': stage, 'command': VERIFY_COMMANDS[stage].replace('<task>', str(tdir)),
                                      'note': 'Monte Carlo and post-layout are interfaces only in this stage (RULES '
                                              '"Not qualified in this stage")'})
        return _verdict(flow, 'verify')
    if stage != 'pvt':
        from ..autodesign.cellflow import StepRefused
        raise StepRefused('verify stage must be pvt, mc or postsim')
    _disk_gate(flow)
    timeout_s = _hb_timeout(flow, timeout_s)
    d = _chain_dir(flow, 'verify')
    cmd = [_launch(), 'verify', str(tdir), '--stage', 'pvt', '--max-runs', int(max_runs), '--timeout', int(timeout_s),
           '--gain', gain, '--resume']
    # the cell option measure_entry of the design (flowopts): the grid is measured the way the design steps measured
    # (stages._pvt: pvt, gain, bias)
    cell = flow.st.get('cell') or {}
    names = measure_entry(flow)
    cmd += ['--measure-entry', ','.join(names) or 'none']
    if names and cell.get('h1_no_osc_gain'):
        cmd += ['--h1-no-osc-gain', str(cell['h1_no_osc_gain'])]
    frozen = (tdir / 'freeze.json').is_file()
    if isinstance(codes, (list, tuple)):
        how = 'adopted'
        want = {int(c) for c in codes}
    else:
        how, want = (codes or 'representative'), None
    source = 'freeze.json adopted control states'
    if not frozen or want is not None:
        # unfrozen (provisional) or an explicit list: the calibrate step's adopted states, the other registers as adopted
        cand, _ = _candidate(flow)
        rows = []
        for f in cs.get('adopted') or []:
            try:
                regs = read_json(f).get('registers') or {}
            except (OSError, ValueError):
                continue
            row = {k: (v.get('value') if isinstance(v, dict) else v) for k, v in regs.items()}
            if want is None or int(row.get('main', -1)) in want:
                rows.append(row)
        if not rows:
            _set(flow, 'verify', 'blocked', {'note': 'no adopted code states (calibrate step) to verify'}, ['NO_LUT'])
            return _verdict(flow, 'verify')
        write_json(d / 'codes.json', rows)
        cmd += ['--codes', d / 'codes.json'] + ([] if frozen else ['--candidate', cand])
        source = 'calibrate step adopted states (%s)' % ('explicit main codes %s' % sorted(want) if want is not None else 'provisional, not frozen')
    cmd += ['--select', how]
    # the grid (27 x codes HB+PN runs, the loop gains, the replica sweeps) is bounded by its per-run limits and
    # --max-runs; the child's wall limit only guards against a hang (a stopped step resumes: --resume)
    limit = 24 * 3600
    t0 = time.time()
    r = _call(cmd, d, limit, 'verify-pvt')
    status = read_json(tdir / 'verification/status.json') if (tdir / 'verification/status.json').is_file() else {}
    summary_path = (status.get('pvt') or {}).get('summary')
    data = None
    if isinstance(summary_path, str) and Path(summary_path).is_file():
        data = read_json(summary_path)
    if not data or data.get('schema') != 'vco.verification.pvt.v2':
        _set(flow, 'verify', 'failed', {'command': r['cmd'], 'returncode': r['returncode'], 'stderr_tail': r.get('stderr_tail'),
                                        'stdout': r['stdout'], 'elapsed_s': r['elapsed_s']}, ['PVT_VERIFY_FAILED'])
        return _verdict(flow, 'verify')
    j = data.get('judgement') or {}
    pts = data.get('points') or []
    failed = [p for p in pts if p.get('status') != 'measured']
    diag = [VERIFY_DIAG[k] for k in ('h1', 'band') if j.get('applicable') and not (j.get(k) or {}).get('pass')]
    if failed:
        diag.append('PVT_POINT_FAILED')
    if not j.get('applicable'):
        verdict = 'incomplete'
    else:
        verdict = 'pass' if j.get('pass') else 'fail'
    codes_measured = sorted({int(p['code']['main']) for p in pts})
    out = {'stage': 'pvt', 'judgement': j, 'summary': summary_path, 'files': data.get('files'),
           'codes': codes_measured, 'code_selection': how, 'code_source': source, 'gain': gain,
           'conditions': len({(p['corner'], p['temp_c'], p['vdd_pct']) for p in pts}), 'points': len(pts),
           'failed_points': [{'code': p['code'], 'condition': '%s/%s/%s' % (p['corner'], p['temp_c'], p['vdd_pct']),
                              'error': p.get('error')} for p in failed],
           'code_summary': data.get('code_summary'), 'solver': data.get('solver_processes'),
           'crash_retries': data.get('crash_retries') or [],
           'provisional': data.get('provisional'), 'mirror': {k: (data.get('mirror') or {}).get(k) for k in
                                                              ('device', 'model', 'replica_array', 'replica_devices')} if data.get('mirror') else None,
           'returncode': r['returncode'], 'elapsed_s': round(time.time() - t0, 1),
           'later': {s: VERIFY_COMMANDS[s].replace('<task>', str(tdir)) for s in ('mc', 'postsim')}}
    cs['verify_pvt'] = {'summary': summary_path, 'judgement': j, 'files': data.get('files')}
    _set(flow, 'verify', verdict, out, diag, (data.get('solver_processes') or {}).get('total'))
    return _verdict(flow, 'verify')


# ------------------------------------------------------------------------------------------ E: tool (managed)
def _current_project(flow):
    cs = _cs(flow)
    if cs.get('candidate_dir') and (Path(cs['candidate_dir']) / 'project.json').is_file():
        return read_json(Path(cs['candidate_dir']) / 'project.json')
    return flow._current_project()


def tool(flow, tool=None, argv=None, timeout_s=7200):
    from ..autodesign.cellflow import StepRefused
    if tool not in TOOLS:
        raise StepRefused('unknown tool %r (tools: %s)' % (tool, ', '.join(sorted(TOOLS))))
    argv = [str(a) for a in (argv or [])]
    n = int(flow.st.get('n', 0))
    d = Path(flow.root) / 'tools' / ('%03d-%s' % (n, tool))
    d.mkdir(parents=True, exist_ok=True)
    subst = {'{task}': str(_task_dir(flow)), '{design}': str(flow.root)}
    prj = _current_project(flow)
    cell = flow.st.get('cell') or {}
    f0 = cell.get('f0_hz')
    if f0 is None and (_task(flow).get('spec') or {}).get('frequency_band_hz'):
        f0 = sum(_task(flow)['spec']['frequency_band_hz']) / 2
    if f0:
        subst['{f0_ghz}'] = '%g' % (f0 / 1e9)
    if any('{project}' in a or '{gen}' in a for a in argv):
        if not prj:
            raise StepRefused('{project}/{gen} need a design (run the design steps first)')
        write_json(d / 'project.json', prj)
        subst['{project}'] = str(d / 'project.json')
        if any('{gen}' in a for a in argv):
            from ..kernel.generator import generate
            generate(copy.deepcopy(prj), d / 'gen')
            subst['{gen}'] = str(d / 'gen')
    for k, v in subst.items():
        argv = [a.replace(k, v) for a in argv]
    left = [a for a in argv if '{' in a and '}' in a]
    if left:
        raise StepRefused('unknown placeholder in %s (known: %s)' % (left, ', '.join(sorted(subst))))
    if '--output' not in argv:
        argv += ['--output', str(d / 'out')]
    locked, purpose = TOOLS[tool]
    if locked:
        _disk_gate(flow)
    cmd = (_lock() if locked else []) + [_launch(), tool] + argv
    r = _call(cmd, d, timeout_s, tool)
    data = r['data'] if isinstance(r['data'], dict) else {}
    brief = {k: v for k, v in data.items() if isinstance(v, (str, int, float, bool)) or v is None}
    out_dir = argv[argv.index('--output') + 1]
    verdict = 'ok' if r['returncode'] == 0 else 'failed'
    ev = Path(flow.workdir) / 'evidence'
    ev.mkdir(parents=True, exist_ok=True)
    f = ev / 'tool_runs.csv'
    new = not f.is_file()
    with open(f, 'a', newline='') as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(['n', 'tool', 'purpose', 'argv', 'output_dir', 'returncode', 'verdict', 'elapsed_s', 'summary'])
        w.writerow([n, tool, purpose, ' '.join(argv), out_dir, r['returncode'], verdict, r['elapsed_s'], json.dumps(brief)[:800]])
    out = {'kind': 'tool', 'tool': tool, 'purpose': purpose, 'command': r['cmd'], 'returncode': r['returncode'],
           'output_dir': out_dir, 'stdout': r['stdout'], 'stderr': r['stderr'], 'summary': brief,
           'evidence_row': str(f), 'locked': locked, 'elapsed_s': r['elapsed_s']}
    if verdict == 'failed':
        out['stderr_tail'] = r['stderr_tail']
    _set(flow, 'tool', verdict, out, [] if verdict == 'ok' else ['TOOL_FAILED'])
    return None
