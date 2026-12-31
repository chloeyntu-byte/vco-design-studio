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

Power: every source of the request has its role (``supply_roles``: core | array_logic | bias | register_bit).  The
rows hold ``supply_power`` per source, ``power_supply`` (all supplies, as the TB Generator sums them), ``power`` (the
sources of the design rule, ``results.POWER_ROLES``), ``fom`` with ``power`` and ``fom_supply`` as the TB Generator
reports it.  ``power`` and ``fom`` need the outputs of the control sources and registers (TB Generator 1.5.2: an
older one is refused for OSC_HB / OSC_PN); when one is missing they are left out and the point record says
``power_missing``.  The role of a source comes from the design (``electrical.supplies`` of its packaged.json); a
directory generated before that section existed falls back to what the request declares.

Solver processes: ``before_run(kind, cwd)`` is called before each one starts (kind: ``hb_pn`` for OSC_HB / OSC_PN,
``probe`` for OSC_START, ``dc_ac`` for the others) and refuses it by raising; ``after_run(kind, cwd, record)`` is
called once for every process that was started, when the run it belongs to has ended (``process_record``: exit
status, elapsed time, how it stopped), also when the call is interrupted; ``cancel_event`` ends the running ones
and returns the points as ``cancelled``; ``timeout_s`` is the time limit of one process.  Neither a refused nor a
cancelled point leaves a result behind.

Diagnostics that no rule reads are not rows: the point record lists per result point the warnings of the solver log
(model warnings, steady state not confirmed), the message codes and the balance of the fundamental
(``diagnostics``); the noise attachment holds the per-instance table with its groups and classes
(``noise_summary``).
"""
import concurrent.futures
import copy
import fcntl
import hashlib
import inspect
import json
import math
import os
import re
import shutil
import threading
import time
from pathlib import Path

from ..kernel.common import read_json, write_json
from . import points as P
from . import postnet
from . import results as R
from . import tools

RECEIPT = 'vco.measure.receipt.v1'
CACHE_VERSION = 2
LEVEL = 'suite'
OFFSETS = (1e4, 1e5, 1e6, 1e7)
PRIMARY = {'OSC_HB': 'f0', 'OSC_PN': 'f0', 'OSC_START': 'start_osc', 'CM2F_AC': 'z2f_passive', 'BIAS_DC': 'bias_iref'}
BANK_TEST = 'BANK_AC'
# outputs that repeat a variable of the point or another output (the bank admittance is its C and G rows)
ECHOES = ('VCO_CM2F_EXC', 'VCO_BANK_F_Hz', 'VCO_BANK_Y_S')
# what a crashed solver leaves in its log or exit status (Spectre 18.1 ends at random with a segmentation fault)
CRASH_SIGNS = ('SIGSEGV', 'SPECTRE-18', 'Segmentation fault', 'Internal error found in spectre')
CRASH_CODES = (-11, 139)
NOT_CACHED = ('solver_crash', 'timeout', 'infrastructure')
PLACEHOLDER_LIBRARY = 'VCO_MEASURE'
# class of a solver process in the cell ledger (kernel.solver_budget.KINDS) by test; every other test is dc_ac
SOLVER_KINDS = {'OSC_HB': 'hb_pn', 'OSC_PN': 'hb_pn', 'OSC_START': 'probe'}
LOCK_WAIT_S = 3600                 # a lock prefix may queue this long on top of the time limit of the solver
TBGEN_POWER = '1.5.2'              # outputs of the bias sources and registers (power, fom)
TBGEN_CONTROL = '1.5.4'            # cancellable runs, the admission callback, log codes and all noise rows
TBGEN_DM = '1.5.6'                 # analysis.cm2f_dm
TBGEN_OVERSAMPLE = '1.5.8'         # analysis.profiles.<name>.oversample
TBGEN_POST = '1.5.9'               # a DUT netlist with its S-parameter file beside it
NOISE_TOP = 20
MODEL_WARNING = 'Model warning: inspect iterative recovery and final device stress'
STEADY_WARNING = 'Transient steady state not detected; HB alone does not prove startup'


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
    request = build_request(gen, workspace, classified, work, **extra)
    # The window's noise sweep and saved operating point are for the testbench a designer opens. A measurement states
    # its offsets itself; the placeholder keeps the identity (cache key) of the results measured so far.
    analysis = request['analysis']
    if analysis.pop('noise_sweep', None) is not None:
        analysis['offsets_hz'] = [10000.]
    analysis.pop('dc_operating_point', None)
    return request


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


def source_keys(spec):
    """{source instance: (name in the table, role)} of a request or spec: a supply or control source without its
    ``_SRC`` suffix (the supply name of the design: VDD, VDDB, VDC), a register under its instance name.  A supply of
    the domain ``bank`` is the separate array driver supply."""
    out = {}
    for row in spec.get('supplies') or []:
        out[row['name']] = (re.sub(r'_SRC$', '', row['name']), 'array_logic' if row.get('domain') == 'bank' else 'core')
    for row in spec.get('controls') or []:
        out[row['name']] = (re.sub(r'_SRC$', '', row['name']), 'bias')
    for row in spec.get('registers') or []:
        out[row['name']] = (row['name'], 'register_bit')
    return out


def supply_roles(spec):
    """{supply or source name: role} of a request or spec (the ``supply_roles`` of the table manifest)."""
    return {key: role for key, role in source_keys(spec).values()}


def design_supply_roles(spec, facts=None):
    """({source of the fixture: role}, where the roles come from): the roles the design states for its sources
    (``facts['supply_roles']``, the ``electrical.supplies`` of packaged.json) for the sources of the request; without
    that section, or for a source it does not list, what the request declares (``supply_roles``)."""
    own = supply_roles(spec)
    stated = (facts or {}).get('supply_roles')
    if not stated:
        return own, 'request'
    return {name: stated.get(name, role) for name, role in own.items()}, 'packaged'


def solver_kind(test):
    """Class of the solver processes of a test in the cell ledger: hb_pn, probe or dc_ac."""
    return SOLVER_KINDS.get(str(test), 'dc_ac')


def test_meta(spec, test, facts=None):
    """What the row conversion needs to know about a test of a suite spec (kept in the receipt)."""
    suite = spec['suite']
    row = next((t for t in suite['tests'] if t['name'] == test), None)
    if row is None:
        reason = next((x['reason'] for x in suite.get('excluded', []) if x['test'] == test), 'unknown test')
        raise MeasureError('test %s is not part of the testbench of this design: %s' % (test, reason))
    modes = (suite.get('structure') or {}).get('cm_modes') or []
    roles, source = design_supply_roles(spec, facts)
    meta = {'test': test, 'design_mode': modes[0]['name'] if modes else None,
            'sources': {name: key for name, (key, _role) in source_keys(spec).items()},
            'supply_roles': roles, 'supply_roles_source': source,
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


def _settings(item, meta, point):
    """``params`` of the rows of one result point: the parameter overrides of the point and the settings of the run
    that are not DUT state (the 2f reference frequency, the frequency of the bank test)."""
    out = dict(point['params'])
    variables = (item or {}).get('variables') or {}
    for kind, variable, name in (('excitations', 'VCO_F0_REF', 'f_ref_hz'), ('bank_register', 'VCO_BANK_F', 'freq_hz')):
        if kind in meta:
            value = variables.get(variable, point['f_hz'])
            if value is not None:
                out[name] = float(value)
    return out


def _primary_qual(metric):
    return {'qual': {'part': 'mag'}} if metric in R.COMPLEX else {}


def _source_output(name, meta):
    """(metric, supply name) of the DC current or power output of a source of the request, else None."""
    for source, key in (meta.get('sources') or {}).items():
        for suffix, metric in (('_IDC_A', 'supply_current'), ('_PDC_W', 'supply_power')):
            if name == 'VCO_HB_' + source + suffix:
                return metric, key
    return None


def _power_rows(rows, meta, base):
    """``power`` of the design rule and ``fom`` with it, from the rows of one completed point."""
    have = {r['qual']['supply']: r['value'] for r in rows if r['metric'] == 'supply_power'}
    power = R.design_power(have, meta.get('supply_roles'))
    if power is None:
        return []
    out = [R.row(metric='power', value=power, **base)]
    f0 = next((r['value'] for r in rows if r['metric'] == 'f0'), None)
    for r in rows:
        if r['metric'] == 'pn':
            fom = R.figure_of_merit(f0, r['qual']['offset_hz'], r['value'], power)
            if fom is not None:
                out.append(R.row(metric='fom', value=fom, qual=r['qual'], **base))
    return out


def noise_summary(table, top=NOISE_TOP):
    """Groups and classes of a per-instance noise table of the TB Generator (1.5.4: ``rows`` = [instance, total,
    flicker] in V^2/Hz for every noisy instance), by the grouping rule of ``kernel.noise`` (tail, core, bank,
    tank_loss, resistor ...): {'offset_hz', 'groups', 'classes', 'top_instances'} as ``noise.contributors`` gives
    them (every group, the ``top`` largest instances); None for a table without the rows (an older TB Generator)."""
    from ..kernel import noise
    try:
        rows = [(str(r[0]), float(r[1]), float(r[2])) for r in (table or {}).get('rows') or []]
    except (TypeError, ValueError, IndexError):
        return None                          # not the table of TB Generator 1.5.4: a diagnostic never fails a point
    try:
        return noise.summarize(rows, (table or {}).get('offset_hz'), top)
    except ValueError:
        return None                          # no rows, or no noise at the offset


def diagnostics(item):
    """What a result point of the TB Generator says beyond its outputs, for diagnosis (no rule reads it): the
    warnings of the solver log in the words of the result files (a model warning for a CMI message, steady
    state not confirmed for SPCRTRF-15310) followed by the warnings of the TB Generator, the message codes of the log
    with their counts (TB Generator 1.5.4) and the balance of the fundamental at the two outputs."""
    out = {'point_id': item.get('point_id'), 'warnings': []}
    codes = item.get('log_codes')
    if isinstance(codes, dict):
        out['log_codes'] = dict(codes)
        if any(str(code).startswith('CMI-') for code in codes):
            out['warnings'].append(MODEL_WARNING)
        if 'SPCRTRF-15310' in codes:
            out['warnings'].append(STEADY_WARNING)
    out['warnings'] += [str(w) for w in item.get('warnings') or []]
    carrier = [r for r in item.get('raw_samples') or [] if r.get('analysis') == 'hb_fd']
    if len(carrier) >= 2:
        try:
            vp, vn = (complex(r['real'], r['imag']) for r in carrier[:2])
            out['balance_1f'] = {'v1_pos': abs(vp), 'v1_neg': abs(vn), 'imbalance_pct': 200 * (abs(vp) - abs(vn)) / (abs(vp) + abs(vn)),
                                 'cm1_v': abs(vp + vn) / 2}
        except (KeyError, TypeError, ZeroDivisionError):
            pass
    return out


STEADY_UNCONFIRMED = 'SPCRTRF-15310'      # tstab ended, steady state not confirmed: a warning of the solver
STEADY_NOT_DETECTED = 'SPCRTRF-15311'     # no steady state within tstab; the HB goes on and usually converges


def steady_flags(item, failure_class=None):
    """Row flags of one result point for what its solver log says about the steady state (results.FLAG_WORDS):
    ``warned`` when the tstab transient ended without the confirmation (SPCRTRF-15310) and ``warned unsteady`` when it
    ended without a detected steady state (SPCRTRF-15311) and the test failed the point for it alone (failure class
    ``steady_state``: the HB converged, its outputs are in the rows).  Such a point must not look like a clean one in
    the table, whoever reads its values."""
    codes = item.get('log_codes') if isinstance(item.get('log_codes'), dict) else {}
    late = STEADY_NOT_DETECTED in codes or failure_class == 'steady_state'
    out = ['warned'] if (late or STEADY_UNCONFIRMED in codes) else []
    if late and failure_class == 'steady_state':
        out.append('unsteady')
    return out


START_RATIO = 3.0      # a start-up transient this far from the frequency guess runs in another mode


def start_verdict(rows, guess_hz):
    """The verdict of an OSC_START point (its rows, changed in place): the test asks only whether something oscillates, so a
    parasitic mode, such as the one of long leads of a cross-coupled pair at several times the tank frequency, passes it.
    ``start_osc`` becomes 0 with the flag ``other_mode`` when the frequency is more than START_RATIO from the guess."""
    by = {r['metric']: r for r in rows}
    osc, f0 = by.get('start_osc'), (by.get('start_f0') or {}).get('value')
    if not guess_hz or not f0 or osc is None or not osc['value'] or 1 / START_RATIO <= f0 / float(guess_hz) <= START_RATIO:
        return
    osc['value'] = 0.0
    for r in rows:
        r['flags'] = ' '.join(dict.fromkeys(str(r.get('flags') or '').split() + ['other_mode']))


def rows_of(result, facts, point, meta, *, fidelity, backend='spectre', view='schematic', run_dir=None, tool=None,
            flags=(), failure=None, stamp=None, attach=True):
    """Rows of one run result of the TB Generator (``vco-tbgen.run.v1``) for one normalized point.

    ``failure``: failure class of the run when it failed as a whole (a crash); ``attach``: write the curves and tables
    of the result below ``<run_dir>/curves`` and reference them (False: rows without attachments).  Outputs whose
    name the vocabulary does not know are listed in the second return value."""
    test = meta['test']
    condition = point['condition']
    common = dict(design_id=facts['design_id'], layout_id=facts.get('layout_id'), block=facts.get('block'),
                  structure=facts.get('structure'), pdk=facts.get('pdk'), test=test, backend=backend, view=view, fidelity=fidelity, process=condition['process'],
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
        base = dict(common, state=state, state_label=label, qualified=not failed, failure_class=fclass,
                    params=_settings(item, meta, point))
        marks = steady_flags(item, fclass)
        if marks:
            base['flags'] = ' '.join(dict.fromkeys(list(flags) + marks))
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
            qual = {} if prefix == 'dm' else {'mode': exc['mode']}
        for name in sorted(item.get('outputs') or {}):
            value = _value(item, name)
            if name.startswith('VCO_CODE_') or name in ECHOES:
                continue
            if prefix is not None:
                found = {'VCO_CM2F_Z2F_MAG_OHM': ('z2f_%s', 'mag'), 'VCO_CM2F_Z2F_PHASE_DEG': ('z2f_%s', 'phase'),
                         'VCO_CM2F_FRES_Hz': ('fres_%s', None), 'VCO_CM2F_ZRES_OHM': ('zres_%s', None),
                         'VCO_CM2F_Z_OHM': ('zcurve_%s', None)}.get(name)
                if found is None:
                    unmapped.append(name)
                    continue
                metric, part = found[0] % prefix, found[1]
                metric = {'z2f_dm': 'dm_z2f', 'fres_dm': 'dm_fres', 'zres_dm': 'dm_zres'}.get(metric, metric)
                factor, extra = 1.0, dict(qual, **({'part': part} if part else {}))
            elif _source_output(name, meta):
                metric, supply = _source_output(name, meta)
                factor, extra = 1.0, {'supply': supply}
            else:
                found = R.canonical(name, 'tbgen')
                if found is None:
                    unmapped.append(name)
                    continue
                metric, factor, extra = found[0], found[1], dict(found[2] or {})
                if metric == 'z2' and meta.get('design_mode'):
                    extra['mode'] = meta['design_mode']
            extra = {'qual': extra} if extra else {}
            samples = _samples(item, name)
            if samples is not None:
                if 'bank_register' in meta and metric in ('bank_c', 'bank_g', 'bank_q'):
                    register = meta['bank_register']
                    for sample in samples:
                        code = int(round(sample[0]))
                        st = {register: code}
                        rows.append(R.row(metric=metric, value=sample[1], **dict(
                            base, state=st, state_label=P.state_label({'main': code}, {'main': facts['registers'][register]})
                            if register in facts['registers'] else None, module=register)))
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
                extra = dict(extra, module=meta['bank_register'])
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
                # the table of the TB Generator with the groups and classes of the design system
                attachment = _attach(run_dir, name, item.get('point_id', 0), dict(table, **(noise_summary(table) or {})))
            rows.append(R.row(metric='noise_contrib', value=None, attachment=attachment,
                              qual={'offset_hz': float(match.group(1)) * 1e6}, **base))
        if test == 'OSC_START' and not failed:
            start_verdict(rows[produced:], (item.get('variables') or {}).get('VCO_F_GUESS') or point['f_hz'])
        if not failed:
            rows += _power_rows(rows[produced:], meta, base)
        if failed:
            primary = 'bank_c' if 'bank_register' in meta else PRIMARY.get(test, 'f0')
            have = {r['metric'] for r in rows[produced:] if r['value'] is not None}
            if primary not in have:
                rows.append(R.row(metric=primary, value=None, status='failed', **dict(base, **dict(
                    _primary_qual(primary), **({'module': meta['bank_register']} if 'bank_register' in meta else {})))))
            elif test == 'OSC_PN' and 'pn' not in have:
                # the steady state is there, the noise analysis after it is not: its values stay, the noise is failed
                rows += [R.row(metric='pn', value=None, status='failed', qual={'offset_hz': offset}, **base) for offset in OFFSETS]
    if not run_points:
        primary = 'bank_c' if 'bank_register' in meta else PRIMARY.get(test, 'f0')
        rows.append(R.row(metric=primary, value=None, status='failed', failure_class=failure or 'solver_error', qualified=False,
                          **_primary_qual(primary),
                          state=point['state'] if not swept else {}, state_label=point['label'],
                          params=_settings(None, meta, point), **common))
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


def version_for(project):
    """The VCO TB Generator version the measurements of a project need."""
    return TBGEN_OVERSAMPLE if (project.get('simulation') or {}).get('oversample', 1) != 1 else TBGEN_CONTROL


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


def process_record(cwd, admitted=None, interrupted=False):
    """How one solver process of the TB Generator ended, for ``after_run``: {'state': finished | failed, 'exit_code',
    'stop_reason': None | timeout | cancelled | interrupted, 'start_epoch', 'elapsed_s', 'pid'}, the fields the cell
    ledger keeps of a process (kernel.runner.run_bounded).  Read from the ``command.json`` the TB Generator leaves in
    the run directory of the process; without one the process was cut off with the call (``failed`` / ``interrupted``).
    ``pid`` is None unless the tool states it; with a lock prefix the elapsed time includes the wait for the lock."""
    try:
        own = json.loads((Path(cwd) / 'command.json').read_text())
    except (OSError, ValueError):
        own = None
    now = time.time()
    if not isinstance(own, dict):
        start = admitted or now
        return {'state': 'failed', 'exit_code': None, 'stop_reason': 'interrupted', 'start_epoch': start,
                'elapsed_s': max(0.0, now - start), 'pid': None}
    start = own.get('start') or admitted or now
    elapsed = own.get('elapsed_seconds')
    stop = 'timeout' if own.get('timeout') else 'cancelled' if own.get('cancelled') else (
        'interrupted' if interrupted and own.get('returncode') is None else None)
    return {'state': 'finished', 'exit_code': own.get('returncode'), 'stop_reason': stop, 'start_epoch': start,
            'elapsed_s': float(elapsed) if isinstance(elapsed, (int, float)) else max(0.0, now - start), 'pid': own.get('pid')}


def _settle(ctx, kind, admitted, settled, interrupted=False):
    """Tell ``after_run`` how the processes admitted so far ended (once each).  The callback keeps accounts: what it
    raises is logged and does not change the result of the point."""
    after = ctx.get('after_run')
    if after is None:
        return
    for cwd in sorted(admitted):
        if cwd in settled:
            continue
        settled.add(cwd)
        try:
            after(kind, cwd, process_record(cwd, admitted[cwd], interrupted))
        except Exception as exc:                # noqa: BLE001 - accounting never fails a measurement
            if ctx.get('log'):
                ctx['log']('after_run failed for %s: %s' % (cwd, str(exc)[:160]))


def _cancelled(job, attempts=()):
    """The record of a point that was cancelled: no rows, no receipt, nothing to reuse."""
    return {'supply_roles': {}, 'power_missing': False, 'key': job['key'], 'point': job['point'], 'run_dir': str(job['folder']),
            'receipt': None, 'receipt_path': None, 'receipt_sha256': None, 'status': 'cancelled', 'failure_class': 'cancelled',
            'cached': False, 'retried': len(attempts) > 1, 'unmapped_outputs': [], 'diagnostics': [], 'rows': []}


def _run_point(job, ctx):
    """Run (or reuse) one point; returns its record with rows."""
    facts, test, fidelity = ctx['facts'], ctx['test'], ctx['fidelity']
    folder, key, point = job['folder'], job['key'], job['point']
    cancel = ctx.get('cancel_event')
    with _PointLock(folder):
        receipt = _load_cached(folder, key) if ctx['cache'] else None
        cached = receipt is not None
        if receipt is None and cancel is not None and cancel.is_set():
            return _cancelled(job)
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
            if ctx.get('timeout_s') is not None:
                # the time limit of one solver process; a lock prefix queues inside it, so its wait is allowed for
                limit = float(ctx['timeout_s']) + (LOCK_WAIT_S if ctx['wrapper'] != [] else 0)
                request['runtime'] = dict(request.get('runtime') or {}, timeout_seconds=int(math.ceil(limit)))
            spec = ctx['to_spec'](request, completeness=LEVEL)
            meta = test_meta(spec, test, facts)
            write_json(folder / 'request.json', request)
            attempts, result, failure = [], None, None
            refused, control = [], {}
            if cancel is not None:
                control['cancel_event'] = cancel
            kind = solver_kind(test)
            admitted, settled = {}, set()               # run directory of a started process -> when it was admitted
            if ctx.get('before_run') is not None or ctx.get('after_run') is not None:
                def admit(cwd, _ask=ctx.get('before_run'), _kind=kind):
                    if _ask is not None:
                        try:
                            _ask(_kind, cwd)
                        except BaseException as error:      # the caller refuses this process (a spent budget)
                            refused.append(error)
                            raise
                    admitted[str(cwd)] = time.time()
                control['before_run'] = admit
            stopped = False
            for number in (1, 2):
                attempt = folder / ('attempt%d' % number)
                t0 = time.time()
                error = None
                try:
                    result = ctx['runner'](spec, test, corners=None, overrides=dict(overrides), profile=fidelity,
                                           output=str(attempt), parallel=ctx['inner_parallel'], wrapper=ctx['wrapper'],
                                           keep_raw=ctx['keep_raw'], **control)
                except (OSError, RuntimeError) as exc:
                    _settle(ctx, kind, admitted, settled)
                    if refused:
                        raise refused[0]                # not a result of the point: nothing is written, nothing kept
                    result, error = None, '%s: %s' % (type(exc).__name__, exc)
                except BaseException:
                    _settle(ctx, kind, admitted, settled, interrupted=True)     # the call was interrupted
                    raise
                _settle(ctx, kind, admitted, settled)
                if refused:
                    raise refused[0]
                stopped = bool((result or {}).get('cancelled')) or (
                    cancel is not None and cancel.is_set() and (result or {}).get('status') != 'completed')
                crash = crashed(attempt, result)
                status = (result or {}).get('status', 'failed')
                attempts.append({'dir': attempt.name, 'status': status, 'crashed': crash, 'error': error,
                                 'elapsed_s': round(time.time() - t0, 3), 'issues': list((result or {}).get('issues') or [])[:20]})
                if status == 'completed' or not crash or stopped:
                    break
                if ctx['log']:
                    ctx['log']('%s %s: solver crash in %s, retrying once' % (test, key[:12], attempt))
            if stopped:
                # cancelled: the attempt directories stay for inspection (the next request of the point clears them)
                if not ctx['keep_raw']:
                    for row in attempts:
                        _prune(folder / row['dir'])
                if ctx['log']:
                    ctx['log']('%s %s: cancelled' % (test, key[:12]))
                return _cancelled(job, attempts)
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
                       **({'post': postnet.summary(ctx['post'])} if ctx.get('post') else {}),
                       'point': point, 'overrides': overrides, 'tool': ctx['tool'], 'spec_hash': result.get('spec_hash'),
                       'meta': meta, 'attempts': attempts, 'retried': len(attempts) > 1,
                       'status': 'measured' if result.get('status') == 'completed' else 'failed',
                       'failure_class': None if result.get('status') == 'completed' else (failure or (classes[0] if classes else 'solver_error')),
                       'issues': list(result.get('issues') or [])[:50], 'warnings': list(result.get('warnings') or [])[:50],
                       'timeout_s': ctx.get('timeout_s'), 'solver_kind': solver_kind(test),
                       'run': '%s/run.json' % last['dir'], 'run_sha256': _sha256(run_file),
                       'time': time.strftime('%Y-%m-%dT%H:%M:%S%z')}
            write_json(folder / 'receipt.json', receipt)
        else:
            result = read_json(folder / receipt['run'])
        flags = (['retried'] if receipt.get('retried') else []) + (['cached'] if cached else []) \
            + (['warned'] if receipt.get('warnings') else [])
        # a failure of the run as a whole (crash, no solver, timeout) is the class of every failed row of the point
        failure = receipt['failure_class'] if receipt['failure_class'] in NOT_CACHED else None
        rows, unmapped = rows_of(result, facts, point, receipt['meta'], fidelity=fidelity, backend=ctx['backend'], view=ctx['view'],
                                 run_dir=folder, tool=receipt.get('tool'), flags=flags, failure=failure, stamp=receipt.get('time'),
                                 attach=True)
        digest = _sha256(folder / 'receipt.json')
        for row in rows:
            row['receipt_sha256'] = digest
    meta = receipt['meta']
    missing = bool(meta.get('supply_roles')) and any(r['metric'] == 'f0' and r['value'] is not None for r in rows) \
        and not any(r['metric'] == 'power' for r in rows) and test in ('OSC_HB', 'OSC_PN')
    return {'supply_roles': meta.get('supply_roles') or {}, 'power_missing': missing,
            'key': key, 'point': point, 'run_dir': str(folder), 'receipt': receipt, 'receipt_path': str(folder / 'receipt.json'),
            'receipt_sha256': digest, 'status': receipt['status'], 'failure_class': receipt['failure_class'], 'cached': cached,
            'retried': bool(receipt.get('retried')), 'unmapped_outputs': unmapped,
            'diagnostics': [diagnostics(item) for item in result.get('points') or []], 'rows': rows}


def _prepare(design_dir, test, points, *, backend, fidelity, lock, parallel, out_dir, pvt, work, hierarchy, request,
             offsets_hz, analysis, view, cache, keep_raw, runner, log, before_run, cancel_event, timeout_s, after_run, post):
    """What run_tests does before any point runs: the checks, the request of the design, the normalized points with
    their keys and directories.  Returns (ctx, jobs, order, identity, stopper)."""
    if backend != 'spectre':
        raise NotImplementedError('measure.run_tests drives the command-line Spectre back end; run the Maestro back end '
                                  'of a materialized testbench with the TB Generator (run --backend maestro)')
    if view not in R.VIEWS or fidelity not in R.FIDELITIES:
        raise MeasureError('unknown view or fidelity: %s / %s' % (view, fidelity))
    if timeout_s is not None and (isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not timeout_s > 0):
        raise MeasureError('timeout_s must be a positive number of seconds')
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    facts = P.design_facts(design_dir)
    package = postnet.load(post, facts) if post is not None else None
    if package:
        view, pvt, facts = 'extracted', package['pvt'], dict(facts, layout_id=package['layout_id'])
    for name, register in facts['registers'].items():
        if register.get('style'):
            raise MeasureError('register %s is %s coded: the testbench of the VCO TB Generator drives every register with the '
                               'binary digits of its code, so it would simulate another state (a tail array: '
                               'tail_r.style=binary)' % (name, register['style']))
    identity = tools.identity('tbgen')
    try:
        if str(test) in ('OSC_HB', 'OSC_PN'):
            tools.require('tbgen', TBGEN_POWER, 'power and fom of %s (DC outputs of the bias sources and registers)' % test,
                          found=identity)
        if before_run is not None or cancel_event is not None or after_run is not None:
            tools.require('tbgen', TBGEN_CONTROL, 'the admission callback and the cancellation of solver runs', found=identity)
        if (analysis or {}).get('cm2f_dm'):
            tools.require('tbgen', TBGEN_DM, 'the differential excitation of CM2F_AC', found=identity)
        if any('oversample' in row for row in ((analysis or {}).get('profiles') or {}).values()):
            tools.require('tbgen', TBGEN_OVERSAMPLE, 'the HB oversampling of a profile (simulation.oversample)', found=identity)
        if package:
            tools.require('tbgen', TBGEN_POST, 'a post-layout netlist as the device under test', found=identity)
    except tools.ToolTooOld as exc:
        raise MeasureError(str(exc)) from exc
    tool = {k: identity.get(k) for k in ('tool', 'version', 'commit', 'entry_sha256') if identity.get(k)}
    key_tool = dict(tool, measure=CACHE_VERSION)
    base = copy.deepcopy(request) if request is not None else base_request(design_dir, out_dir / '_request', work=work, hierarchy=hierarchy)
    if package:
        base = postnet.restate(base, package)
    nominal = str(((pvt or {}).get('nominal') or {}).get('corner', P.NOMINAL)).lower()
    request_module = tools.module('tbgen', 'vco_tbgen.request')
    stopper = cancel_event
    if runner is None:
        runner = tools.module('tbgen', 'vco_tbgen.spectre').run
        if stopper is None and tools.at_least(identity.get('version'), TBGEN_CONTROL):
            # the points run in worker threads: when the caller is interrupted (Ctrl-C, SIGTERM, a cancel file) this
            # event ends their solver processes, so none outlives the interrupted call
            stopper = threading.Event()
    fixture = request_identity(base)
    jobs, order = {}, []
    for raw in points:
        point = P.normalize(raw, dict(facts, process=nominal))
        if package:
            postnet.check_process(package, point['condition']['process'], nominal)
        models = process_models(pvt, point['condition']['process'], nominal)
        extra = {'offsets_hz': [float(x) for x in offsets_hz], 'analysis': analysis or {}, 'hierarchy': hierarchy,
                 'models': P.digest(models) if models is not None else None, 'request': fixture}
        if package:
            extra['post'] = {'files': package['files'], 'post.json': package['post_sha256']}
        key = P.cache_key(facts, test, point, fidelity, key_tool, backend=backend, view=view, extra=extra)
        if key not in jobs:
            jobs[key] = {'key': key, 'point': point, 'folder': out_dir / test / key[:24]}
        order.append((key, point))
    workers = max(1, int(parallel if parallel else site_parallel()))
    ctx = {'facts': facts, 'test': test, 'fidelity': fidelity, 'backend': backend, 'view': view, 'base': base, 'pvt': pvt,
           'offsets_hz': offsets_hz, 'analysis': analysis, 'to_spec': request_module.to_spec, 'runner': runner,
           'wrapper': _wrapper(lock), 'keep_raw': keep_raw, 'cache': cache, 'tool': tool, 'log': log,
           'inner_parallel': workers, 'before_run': before_run, 'after_run': after_run, 'cancel_event': stopper,
           'timeout_s': timeout_s, 'post': package}
    return ctx, jobs, order, identity, stopper


def plan(design_dir, test, points, *, backend='spectre', fidelity='design', out_dir, pvt=None, work=None, hierarchy=None,
         request=None, offsets_hz=OFFSETS, analysis=None, view='schematic', post=None):
    """Where ``run_tests`` with the same arguments keeps each point, without running anything: [{'key', 'folder',
    'point', 'cached'}] in the order of the request (``key``: the cache key of the point; ``folder``: its directory
    ``<out_dir>/<TEST>/<key>``, below which every solver process of the point runs; ``point``: the normalized point;
    ``cached``: a result of the point is there now, so ``run_tests`` would answer without a solver run).
    A caller that starts points ahead uses it to know the directory of a point before the point exists (the cell
    ledger of the design flow leaves out what runs below a directory until the result is taken)."""
    _ctx, jobs, order, _identity, _stopper = _prepare(
        design_dir, test, points, backend=backend, fidelity=fidelity, lock=False, parallel=1, out_dir=out_dir, pvt=pvt,
        work=work, hierarchy=hierarchy, request=request, offsets_hz=offsets_hz, analysis=analysis, view=view, cache=True,
        keep_raw=False, runner=_no_runner, log=None, before_run=None, cancel_event=None, timeout_s=None, after_run=None,
        post=post)
    return [{'key': key, 'folder': str(jobs[key]['folder']), 'point': point,
             'cached': _load_cached(jobs[key]['folder'], key) is not None} for key, point in order]


def _no_runner(*_args, **_kwargs):
    raise MeasureError('plan() runs nothing')


def load_point(folder, design_dir=None):
    """The result of a finished point read back from its directory alone (``<out_dir>/<TEST>/<key>``: receipt.json and
    the run file it names), as ``{'rows': [...], 'points': [record]}`` in the form of ``run_tests``: nothing runs and
    no tool is asked.  The audit of a stored result re-reads its numbers this way (metricrules._verify_result).  The
    rows carry no attachments (nothing is written).  MeasureError when the receipt is missing or is not a receipt of
    this entry, when the run file is not the file the receipt names (its hash), or when the design directory
    (``design_dir``, default: the one the receipt names) is not the design of the receipt."""
    folder = Path(folder)
    try:
        receipt = read_json(folder / 'receipt.json')
    except (OSError, ValueError) as exc:
        raise MeasureError('no receipt of the measure layer in %s: %s' % (folder, exc)) from exc
    if receipt.get('schema') != RECEIPT or not receipt.get('run') or not isinstance(receipt.get('meta'), dict):
        raise MeasureError('%s is not a receipt of the measure layer' % (folder / 'receipt.json'))
    run = folder / receipt['run']
    if not run.is_file() or _sha256(run) != receipt.get('run_sha256'):
        raise MeasureError('the run file of %s is not the one its receipt names (hash)' % folder)
    result = read_json(run)
    design = dict(receipt.get('design') or {})
    facts = P.design_facts(design_dir or design.get('design_dir'))
    if facts['design_id'] != design.get('design_id') or facts['graph_hash'] != design.get('graph_hash'):
        raise MeasureError('the design directory %s is not the design of the receipt in %s' % (facts['design_dir'], folder))
    layout = (receipt.get('post') or {}).get('layout_id')
    facts['layout_id'] = None if layout == postnet.UNKNOWN_LAYOUT else layout
    flags = (['retried'] if receipt.get('retried') else []) + ['cached'] + (['warned'] if receipt.get('warnings') else [])
    failure = receipt['failure_class'] if receipt.get('failure_class') in NOT_CACHED else None
    rows, unmapped = rows_of(result, facts, receipt['point'], receipt['meta'], fidelity=receipt['fidelity'],
                             backend=receipt.get('backend', 'spectre'), view=receipt.get('view', 'schematic'), run_dir=folder,
                             tool=receipt.get('tool'), flags=flags, failure=failure, stamp=receipt.get('time'), attach=False)
    digest = _sha256(folder / 'receipt.json')
    for row in rows:
        row['receipt_sha256'] = digest
    meta = receipt['meta']
    record = {'supply_roles': meta.get('supply_roles') or {}, 'power_missing': False, 'key': receipt.get('key'),
              'point': receipt['point'], 'run_dir': str(folder), 'receipt': receipt, 'receipt_path': str(folder / 'receipt.json'),
              'receipt_sha256': digest, 'status': receipt['status'], 'failure_class': receipt.get('failure_class'), 'cached': True,
              'retried': bool(receipt.get('retried')), 'unmapped_outputs': unmapped,
              'diagnostics': [diagnostics(item) for item in result.get('points') or []]}
    return {'rows': rows, 'points': [record], 'supply_roles': record['supply_roles'], 'fixtures': R._fixtures(rows),
            'cancelled': False}


def solver_files(record):
    """The solver processes of the attempt a point record rests on (the last one), in the order of their run
    directories: [{'cwd', 'log', 'netlist', 'returncode', 'timeout', 'cancelled'}] (``log``: the Spectre log
    ``psf/spectre.out``, ``netlist``: ``input.scs``; a path is None when the file does not exist).  Why a run did not start, a device
    outside the model range or a wrong frequency guess is read from these logs."""
    folder = Path(record.get('run_dir') or '')
    attempts = ((record.get('receipt') or {}).get('attempts') or [])
    if not attempts or not folder.is_dir():
        return []
    out = []
    for command in sorted((folder / attempts[-1]['dir']).rglob('command.json')):
        cwd = command.parent
        try:
            own = json.loads(command.read_text())
        except (OSError, ValueError):
            own = {}
        log, netlist = cwd / 'psf' / 'spectre.out', cwd / 'input.scs'
        out.append({'cwd': str(cwd), 'log': str(log) if log.is_file() else None, 'netlist': str(netlist) if netlist.is_file() else None,
                    'returncode': own.get('returncode'), 'timeout': bool(own.get('timeout')), 'cancelled': bool(own.get('cancelled'))})
    return out


def check_tests(design_dir, tests, *, out_dir, request=None, post=None):
    """Can the named tests be asked for on a design (and its post-layout netlist)?  Builds the request and the suite spec as
    ``run_tests`` does and starts nothing: MeasureError for a test the testbench of the design does not have, a tool that
    is missing or too old, a register that cannot be driven; postnet.PostError for the package."""
    for test in tests:
        ctx, _jobs, _order, _identity, _stopper = _prepare(
            design_dir, test, [{}], backend='spectre', fidelity='design', lock=False, parallel=1, out_dir=out_dir, pvt=None, work=None,
            hierarchy=None, request=request, offsets_hz=OFFSETS, analysis=None, view='schematic', cache=True, keep_raw=False, runner=_no_runner,
            log=None, before_run=None, cancel_event=None, timeout_s=None, after_run=None, post=post)
        test_meta(ctx['to_spec'](ctx['base'], completeness=LEVEL), test, ctx['facts'])


def not_applicable(design_dir, test, points, *, fidelity, post, backend='spectre', metric=None):
    """The answer of an entry for a test that a post-layout netlist does not allow, in the form of ``run_tests``: one row
    per point with the status ``skipped`` (its main metric, no value), nothing runs."""
    facts = P.design_facts(design_dir)
    package = postnet.load(post, facts)
    register = None
    if str(test).startswith(BANK_TEST):
        register, metric = 'main' if test == BANK_TEST else str(test)[len(BANK_TEST) + 1:].lower(), 'bank_c'
    metric = metric or PRIMARY.get(test, 'f0')
    rows, records = [], []
    for raw in points:
        point = P.normalize(raw, facts)
        condition = point['condition']
        rows.append(R.row(metric=metric, value=None, status='skipped', design_id=facts['design_id'], layout_id=package['layout_id'],
                          block=facts.get('block'), structure=facts.get('structure'), pdk=facts.get('pdk'), test=test, backend=backend,
                          view='extracted', fidelity=fidelity, state=point['state'], state_label=point['label'], params=point['params'],
                          process=condition['process'], temp_c=condition['temp_c'], supplies=condition['supplies'],
                          corner=condition['corner'] or None, sample=condition.get('sample'), module=register, **_primary_qual(metric)))
        records.append({'supply_roles': {}, 'power_missing': False, 'key': None, 'point': point, 'run_dir': None, 'receipt': None,
                        'receipt_path': None, 'receipt_sha256': None, 'status': 'skipped', 'failure_class': None, 'cached': False,
                        'retried': False, 'unmapped_outputs': [], 'diagnostics': []})
    return {'rows': rows, 'points': records, 'tool': None, 'supply_roles': {}, 'fixtures': R._fixtures(rows), 'cancelled': False}


def run_tests(design_dir, test, points, *, backend='spectre', fidelity='design', lock=None, parallel=None, out_dir,
              pvt=None, work=None, hierarchy=None, request=None, offsets_hz=OFFSETS, analysis=None, view='schematic',
              cache=True, keep_raw=False, runner=None, log=None, before_run=None, cancel_event=None, timeout_s=None,
              after_run=None, on_point=None, post=None):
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
    before_run: ``before_run(kind, cwd)`` is called before every solver process starts (kind: ``solver_kind(test)``,
        the classes of the cell ledger; cwd: the run directory of the process).  An exception it raises (a spent
        budget) keeps the process from starting and leaves ``run_tests``; the point gets no receipt and no result.
    after_run: ``after_run(kind, cwd, record)`` is called once for every solver process that started (the pair of
        ``before_run``: same kind and run directory), after the run of its point has ended or was interrupted;
        ``record`` is ``process_record``: state, exit_code, stop_reason, start_epoch, elapsed_s, pid.  A process that
        ``before_run`` refused, or a point taken from the cache, has none.  What the callback raises is logged only.
    on_point: ``on_point(record)`` is called as soon as a point has ended, measured, failed or cancelled (from the
        worker thread of the point; ``record['run_dir']`` names it), while other points may still run.  Its result is in
        the cache then: a caller that started several points ahead can take each one when it is there.
    cancel_event: a ``threading.Event``; once set, the running solver processes are ended, points that have not
        started do not start, and those points come back with status ``cancelled``, without rows and without a result
        to reuse.  Results that were already complete are returned as usual.
    timeout_s: time limit of one solver process in seconds (the request's ``runtime.timeout_seconds``; with a lock
        prefix another LOCK_WAIT_S for its queue); default: the limit of the TB Generator's site file, else 1800 s.
    post: folder of a post-layout netlist package of the design (measure.postnet): its circuit is the DUT, the view of the
        rows is ``extracted`` and their ``layout_id`` the one the package states; the model sections of every corner are the ones
        the package states (``pvt`` is not read).  A test that cannot be measured on it (all but ``postnet.TESTS``)
        starts nothing: its points have the status ``skipped``.

    Returns {'rows': [...], 'points': [...], 'tool': {...}, 'supply_roles': {...}, 'fixtures': {...}, 'cancelled'};
    ``points`` is in the order of the request, each with key, point (normalized), run_dir, receipt, receipt_path,
    status (measured | failed | cancelled | skipped), failure_class, cached, retried, power_missing, diagnostics.
    ``supply_roles`` and ``fixtures`` go to ``results.write`` / ``append`` with the rows."""
    if post is not None and str(test) not in postnet.TESTS:
        return not_applicable(design_dir, test, points, fidelity=fidelity, post=post)
    ctx, jobs, order, identity, stopper = _prepare(
        design_dir, test, points, backend=backend, fidelity=fidelity, lock=lock, parallel=parallel, out_dir=out_dir, pvt=pvt,
        work=work, hierarchy=hierarchy, request=request, offsets_hz=offsets_hz, analysis=analysis, view=view, cache=cache,
        keep_raw=keep_raw, runner=runner, log=log, before_run=before_run, cancel_event=cancel_event, timeout_s=timeout_s,
        after_run=after_run, post=post)
    todo = list(jobs.values())

    def one(job):
        record = _run_point(job, ctx)
        if on_point is not None:
            on_point(record)
        return record

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(ctx['inner_parallel'], len(todo) or 1)) as pool:
        try:
            done = dict(zip([job['key'] for job in todo], pool.map(one, todo)))
        except Exception:
            raise
        except BaseException:
            if stopper is not None:
                stopper.set()              # interrupted: the pool waits for its threads, which now stop their solvers
            raise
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
    roles = {}
    for record in records:
        roles.update(record['supply_roles'])
    return {'rows': rows, 'points': records, 'tool': identity, 'supply_roles': roles, 'fixtures': R._fixtures(rows),
            'cancelled': any(record['status'] == 'cancelled' for record in records)}
