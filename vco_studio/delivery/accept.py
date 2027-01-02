"""What a frozen task hands to its acceptance and to the measurements after layout: the folder ``T/accept/``.

    spec.json     the spec of the task
    results.csv   ``ic.results.v1``: what the delivery chain measured on the frozen design, one row per key (with
                  ``results.manifest.json``)
    bias.json     ``vco.measure.bias.v1``: the bias of every state and condition the chain measured
    plan.json     ``ic.measure.plan.v1``: the standard plan (measure.plan.standard) naming bias.json
    checks.json   ``ic.checks.v1``: the acceptance rule as limits, for the table before and after layout

``write(task)`` forms them from the records the chain left (the adopted results, the convergence checks, the PVT grid, the
start-up transient): nothing is simulated, the numbers are read back through the receipts of the measure layer.  The deliver
step calls it; ``autodesign step artifacts`` calls it for a task that was delivered without it.  ``artifact_rows`` lists the
task's finished artifacts for ``T/artifacts.json``.

The limits come from where the freeze and the PVT judgement take theirs: metricrules.band_limits, center_point and
GAIN_MIN_H1, the tolerances in freeze.json, the gain limit in the PVT judgement.  What has no row (the magnet Q, the design's
code rule, the evidence hashes) is covered by the attested freeze.json.

A task may have been copied: the paths in its records are read below the task's present folder.
"""
from __future__ import annotations

import glob
from pathlib import Path

from ..kernel import artifacts as A
from ..kernel.common import read_json, sha256, write_json
from ..kernel.receiptio import design_id
from ..measure import bias as B
from ..measure import execute as X
from ..measure import plan as PL
from ..measure import points as P
from ..measure import results as R
from ..measure import tb
from ..measure.metricrules import GAIN_MIN_H1, band_center_hz, band_limits, center_point

FOLDER = 'accept'
SPEC, RESULTS, BIAS, PLAN, CHECKS = 'spec.json', 'results.csv', 'bias.json', 'plan.json', 'checks.json'
CHECKS_SCHEMA = 'ic.checks.v1'
START, START_SCHEMA = ('verification', 'start'), 'vco.verification.start.v1'
POST_PN = (1e7, 3.0)          # default limit after layout: PN at 10 MHz at most 3 dB worse than before


class AcceptError(ValueError):
    """The task cannot be put into the acceptance form; the message names what is missing."""


class Task:
    """A frozen task: its records, read from where the task is now."""

    def __init__(self, task):
        self.root = Path(task).resolve()
        if not (self.root / 'freeze.json').is_file():
            raise AcceptError('%s is not a frozen task (no freeze.json)' % self.root)
        self.state, self.freeze = read_json(self.root / 'task.json'), read_json(self.root / 'freeze.json')
        self.spec = self.state['spec']
        row = next((c for c in self.state['candidates'] if c['id'] == self.freeze['candidate']), None)
        if row is None:
            raise AcceptError('the frozen candidate %s is not in task.json' % self.freeze['candidate'])
        recorded = Path(row['directory'])
        self.was = recorded.parents[1] if recorded.is_absolute() and recorded.parent.name == 'candidates' else self.root
        self.design = self.here(recorded)
        self.facts = P.design_facts(self.design)
        try:
            frozen = design_id(self.freeze)
        except ValueError as exc:
            raise AcceptError('%s: %s' % (self.root / 'freeze.json', exc)) from exc
        if self.facts['design_id'] != frozen:
            raise AcceptError('the design %s is not the frozen one (%s, not %s)' % (self.design, self.facts['design_id'], frozen))
        self.conditions = PL.conditions(self.spec.get('temp_c', 27))

    def here(self, path):
        """A path recorded in the task, where the task is now."""
        path = Path(path)
        if not path.is_absolute():
            return self.root / path
        return self.root / path.relative_to(self.was) if self.was in path.parents else path

    def condition(self, name):
        """The condition of a point under its name in the plan, as the plan forms it."""
        return PL.condition(name, self.conditions[name], self.facts)

    def table(self):
        """{main code: {'state', 'f_hz'}} of the delivered code table."""
        path = self.root / 'delivery' / 'lut.json'
        if not path.is_file():
            raise AcceptError('no code table at %s' % path)
        return PL.code_table(path, self.facts)

    def grid(self):
        """The summary of the PVT grid of the frozen candidate, {} without one."""
        path = self.root / 'verification' / 'pvt' / 'summary.json'
        doc = read_json(path) if path.is_file() else {}
        return doc if doc.get('schema') == 'vco.verification.pvt.v2' and doc.get('candidate') == self.freeze['candidate'] else {}

    def start(self):
        """The record of the start-up transient (``measure_start``) of the frozen design, None without one."""
        path = self.root.joinpath(*START) / 'start.json'
        doc = read_json(path) if path.is_file() else {}
        return doc if doc.get('schema') == START_SCHEMA and doc.get('design_id') == self.facts['design_id'] else None

    # ---------------------------------------------------------------- rows from the records
    def point(self, folder):
        """The rows of a finished point of the measure layer."""
        folder = self.here(folder)
        try:
            design = self.here(read_json(folder / 'receipt.json')['design']['design_dir'])
            out = tb.load_point(folder, design)
        except (OSError, KeyError, ValueError, tb.MeasureError) as exc:
            raise AcceptError('the measurement in %s cannot be read back: %s' % (folder, exc)) from exc
        found = {row['design_id'] for row in out['rows']}
        if found - {self.facts['design_id']}:
            raise AcceptError('the measurement in %s belongs to another design (%s)' % (folder, ', '.join(map(str, found))))
        return out

    def record(self, file, digest=None):
        """(point, rows) of a stored oscillator result (result.json), read as the acceptance reads it: a value the
        phase-noise recheck replaced comes from the recheck, a point without a detected steady state is failed."""
        file = self.here(file)
        if digest and sha256(file) != digest:
            raise AcceptError('%s is not the file the freeze recorded' % file)
        result = read_json(file)
        folder = (result.get('entry') or {}).get('run_dir')
        if not folder:
            raise AcceptError('%s was not measured through the measure layer' % file)
        out = self.point(folder)
        rows, info = out['rows'], result.get('pn_check') or {}
        if info.get('resolution') == 'merged':
            bad = {float(o) for o in info['replaced_offsets']}
            again = self.point(info['recheck']['path'])['rows']
            rows = [r for r in rows if r['qual'].get('offset_hz') not in bad] + [r for r in again if r['qual'].get('offset_hz') in bad]
        elif info.get('resolution') == 'failed':
            rows = X.fail(rows, 'extract_error', only=('pn', 'fom', 'fom_supply'))
        return out, X.read_strictly(rows)


def _named(rows, condition):
    """The rows under a condition name; the supplies as the plan forms them (the grid multiplies without rounding)."""
    for r in rows[:1]:
        same = (r['process'], r['temp_c']) == (condition['process'], condition['temp_c']) and all(
            abs(v - condition['supplies'][k]) < 1e-5 for k, v in r['supplies'].items())
        if not same:
            raise AcceptError('a measurement named %s was made at another condition (%s, %g C, %s)' % (
                condition['corner'], r['process'], r['temp_c'], r['supplies']))
    return [dict(r, corner=condition['corner'], process=condition['process'], temp_c=condition['temp_c'], supplies=dict(condition['supplies']))
            for r in rows]


def _grid_conditions(task, row):
    """The conditions of a grid point: its names in the plan (H1 and H2 are one condition), else a name of its own.  The
    grid's TT point is not the TT of the plan: that one is the design's own temperature, measured by the regress step."""
    here = (row['corner'], float(row['temp_c']), float(row['vdd_pct']))
    names = [n for n, c in task.conditions.items() if n != 'TT' and (c['process'], float(c['temp_c']), round(100 * c['vdd_rel'], 6)) == here]
    if names:
        return [task.condition(name) for name in names]
    name = '%s_%gC_%+gpct' % (row['corner'].upper(), row['temp_c'], row['vdd_pct'])
    return [PL.condition(name, {'process': here[0], 'temp_c': here[1], 'vdd_rel': here[2] / 100}, task.facts)]


def _gain_rows(task, point, base):
    """The loop gain of a grid point at H1 as the rows of the test STARTUP_GAIN: the number the PVT judgement read."""
    if 'gain' not in point:
        return []
    row = dict(next(r for r in base if r['metric'] == 'f0'), flags=None, failure_class=None, tool=None, tool_version=None)
    if point.get('gain_record'):
        file = task.here(point['gain_record'])
        row.update(run_dir=str(file.parent), receipt_sha256=sha256(file))
        for receipt in glob.glob(str(file.parent / 'measure' / '*' / '*' / 'receipt.json')):
            tool = read_json(receipt).get('tool') or {}
            row.update(tool=tool.get('tool'), tool_version=tool.get('version'))
    if not isinstance(point['gain'], (int, float)):
        return [X.gain_row(row, None, None, failure='no_resonance')]
    source = str(point.get('gain_f_source') or '')
    at = X.AT_F if source == 'H1 HB' else 'z21_peak' if source.startswith('Z21 peak') else X.AT_RES
    out = [X.gain_row(row, point['gain'], at)]
    if point.get('gain_f_hz'):
        out.append(X.gain_row(row, point['gain_f_hz'], at, metric='f_eval'))
    return out


def collect(task):
    """(rows, bias rows, supply roles) of everything the chain measured on the frozen design."""
    rows, bias, roles = [], [], {}

    def keep(out, found, conditions):
        point = out['points'][0]['point']
        roles.update(out['supply_roles'])
        for condition in conditions:
            rows.extend(_named(found, condition))
            if point['state'].get('bias'):
                bias.append(B.row(point['state'], condition, point['state']['bias'], 'delivery chain'))
    digests = {row['file']: row['result_sha256'] for row in task.freeze.get('verified_evidence') or []}
    for file in list(task.freeze['adopted_results']) + list(task.freeze.get('convergence_results') or []):
        keep(*task.record(file, digests.get(file)), [task.condition('TT')])
    for point in task.grid().get('points') or []:
        if not point.get('result'):
            continue
        out, found = task.record(point['result'])
        conditions = _grid_conditions(task, point)
        keep(out, found, conditions)
        for condition in conditions:
            if condition['corner'] == 'H1':
                rows.extend(_named(_gain_rows(task, point, found), condition))
    start = task.start()
    if start and start.get('run_dir'):
        out = task.point(start['run_dir'])
        keep(out, out['rows'], [task.condition('H1')])
    table = {}
    for row in rows:
        table.setdefault(R.row_key(row), row)
    return list(table.values()), bias, roles


# ------------------------------------------------------------------------------------------------- start-up at H1

def measure_start(root, design_dir, state, f_hz=None, *, models=None, log=None, **control):
    """The start-up transient of a design at H1: the test OSC_START at one state (register codes and the bias of that
    condition), as the standard plan asks for it.  Its record is ``<root>/verification/start/start.json``; asked again the point
    comes from the cache beside it.  ``models``: model sections of the H1 corner; control: lock, before_run, ... of
    measure.tb.run_tests.  A failure is recorded, not raised (a cancel is raised)."""
    from ..measure import flow_records as FR
    from ..measure.pvtcond import derive_corner
    facts, folder = P.design_facts(design_dir), Path(root).joinpath(*START)
    condition = PL.condition('H1', PL.conditions(27)['H1'], facts)
    doc = {'schema': START_SCHEMA, 'design_id': facts['design_id'], 'test': 'OSC_START', 'condition': condition, 'state': state,
           'status': 'failed', 'oscillates': None, 'run_dir': None, 'error': None}
    try:
        if models is None:
            found = derive_corner(B._resolved(facts['project'])['binding'], condition['process'])
            if found['status'] != 'supported':
                raise tb.MeasureError('the PDK binding has no model sections for the corner %s' % condition['process'])
            models = found['model_includes']
        out = tb.run_tests(facts['design_dir'], 'OSC_START', [{'state': state, 'condition': condition, 'f_hz': f_hz}], out_dir=folder,
                           fidelity='delivery', analysis=PL.settings(facts['project'], 'delivery'), log=log,
                           pvt={'process': {condition['process']: models}, 'nominal': {'corner': P.NOMINAL}}, **control)
        FR.ended(out)
        value = next((r['value'] for r in out['rows'] if r['metric'] == 'start_osc' and r['status'] == 'measured'), None)
        doc.update(status=out['points'][0]['status'], run_dir=out['points'][0]['run_dir'], error=out['points'][0]['failure_class'],
                   oscillates=None if value is None else bool(value),
                   **{k: next((r['value'] for r in out['rows'] if r['metric'] == m), None)
                      for k, m in (('frequency_hz', 'start_f0'), ('amplitude_v', 'start_amp'))})
    except tb.MeasureError as exc:
        doc['error'] = str(exc)[:300]
    write_json(folder / 'start.json', doc)
    return doc


def started(root):
    """Does the frozen design of a task oscillate in the start-up transient at H1? None when it was not measured."""
    try:
        return (Task(root).start() or {}).get('oscillates')
    except (OSError, KeyError, ValueError):
        return None


def measure_missing(task, log=None):
    """Measure what the acceptance needs and an earlier delivery did not measure: the start-up transient at H1 of the
    lowest code, with the bias the PVT grid used.  Returns the names of what was measured."""
    from ..measure import osc
    task = task if isinstance(task, Task) else Task(task)
    start = task.start()
    if start and start.get('oscillates') is not None:
        return []
    table = task.table()
    low, h1 = min(table), task.conditions['H1']
    point = next((p for p in task.grid().get('points') or [] if int(p['code']['main']) == low and p.get('result')
                  and (p['corner'], p['temp_c'], round(p['vdd_pct'] / 100, 6)) == (h1['process'], h1['temp_c'], h1['vdd_rel'])), None)
    if point is None:
        raise AcceptError('the PVT grid has no point of code %d at H1: run the verify step first' % low)
    state = task.record(point['result'])[0]['points'][0]['point']['state']
    done = measure_start(task.root, task.design, state, table[low]['f_hz'], log=log, **osc.process_hooks())
    if done['oscillates'] is None:
        raise AcceptError('the start-up transient at H1 was not measured: %s' % done['error'])
    return ['OSC_START at H1, code %d' % low]


# ------------------------------------------------------------------------------------------------- the acceptance checks

def _main(codes):
    return [{'main': int(c)} for c in codes]


def checks(task, plan):
    """The acceptance rule of the task as ``ic.checks.v1``.  A rule on every code is written once per view: before layout with
    every code of the table as an explicit state, after layout with the states the plan measures there."""
    spec, freeze, grid = task.spec, task.freeze, task.grid().get('judgement') or {}
    table = task.table()
    mains, by_f = sorted(table), sorted(table, key=lambda m: table[m]['f_hz'])
    codes = {'schematic': _main(mains)}
    states = next(g['states'] for g in plan['groups'] if g['id'] == 'codes_post')
    codes['extracted'] = list(states) if all(isinstance(s, str) for s in states) else _main(states)
    converge = _main(sorted({int(row['code']['main']['value']) for row in freeze['convergence_comparisons']}))
    at_tt = {'test': 'OSC_PN', 'corner': 'TT'}
    out = []

    def limit(ident, title, source, select, reduce, *, lo=None, hi=None, unit, **more):
        out.append(dict({'id': ident, 'title': title, 'kind': 'limit', 'select': select, 'reduce': reduce, 'lo': lo, 'hi': hi, 'unit': unit,
                         'source': source}, **more))

    def per_view(ident, title, source, column, reduce, *, before=(), **limits):
        for view, suffix in (('schematic', ''), ('extracted', '_post')):
            limit(ident + suffix, title, source, [dict(at_tt, states=codes[view], **column)] + (list(before) if view == 'schematic' else []),
                  reduce, views=[view], **limits)

    # the band, at TT and guaranteed over PVT: one rule (metricrules.band_limits)
    band = band_limits(spec)
    edges = [{'corner': 'H3', 'metric': 'f0', 'states': _main(by_f[:1])}, {'corner': 'H2', 'metric': 'f0', 'states': _main(by_f[-1:])}]
    where = 'docs/RULES.md "Tuning range"; spec '
    pvt = 'docs/RULES.md "PVT design points": lowest-frequency code at H3, highest-frequency code at H2; spec '
    if band['mode'] == 'center_tr':
        near = dict(lo=band['center_hz'] * (1 - band['tolerance']), hi=band['center_hz'] * (1 + band['tolerance']), unit='Hz')
        wide = dict(lo=band['tr'], unit='1')
        per_view('center_frequency', 'Band center', where + 'center_hz, center_tolerance', {'metric': 'f0'}, 'midpoint', **near)
        per_view('tuning_range', 'Tuning range', where + 'tr_min_pct', {'metric': 'f0'}, 'spread_rel', **wide)
        limit('pvt_center_frequency', 'Center of the guaranteed band', pvt + 'center_hz, center_tolerance', edges, 'midpoint', **near)
        limit('pvt_tuning_range', 'Guaranteed tuning range', pvt + 'tr_min_pct', edges, 'spread_rel', **wide)
    else:
        source = where + 'frequency_band_hz'
        for ident, title, which, k, limits in (('band_low', 'Lower band edge reached', 'min', 0, {'hi': band['low_hz']}),
                                               ('band_high', 'Upper band edge reached', 'max', 1, {'lo': band['high_hz']})):
            limit(ident, title, source, [dict(at_tt, metric='f0', states={'extreme': {'metric': 'f0', 'which': which}})], 'worst', unit='Hz', **limits)
            limit('pvt_' + ident, title + ' over PVT', pvt + 'frequency_band_hz', edges[k:k + 1], 'worst', unit='Hz', **limits)
    # power: at the code nearest the band center, or at every code
    power, rule = float(spec['power_max_mw']) * 1e-3, 'docs/RULES.md "Power"; spec power_max_mw'
    again = {'test': 'OSC_PN', 'corner': 'TT', 'fidelity': 'converge'}
    if spec.get('power_scope') == 'every_code':
        per_view('power', 'Power of every code', rule + ', power_scope every_code', {'metric': 'power'}, 'worst', hi=power, unit='W',
                 before=[dict(again, metric='power', states=converge)])
    else:
        nearest = {'nearest': {'metric': 'f0', 'target': float(band_center_hz(spec))}}
        limit('power_center', 'Power at the band center', rule, [dict(at_tt, metric='power', states=nearest)], 'worst', hi=power, unit='W')
        center = center_point([{'main': m, 'frequency_hz': table[m]['f_hz']} for m in mains], spec)
        if {'main': center['main']} in converge:
            limit('power_center_converge', 'Power at the band center in the convergence check', rule + '; docs/RULES.md "Qualification"',
                  [dict(again, metric='power', states=_main([center['main']]))], 'worst', hi=power, unit='W', views=['schematic'])
    # phase noise of every offset the spec limits
    for offset, value in sorted((spec.get('pn_targets_dbc_hz') or {}).items(), key=lambda kv: float(kv[0])):
        column = {'metric': 'pn', 'qual': {'offset_hz': float(offset)}}
        per_view('pn_%d' % int(float(offset)), 'Phase noise at %g Hz' % float(offset), 'spec pn_targets_dbc_hz', column, 'worst', hi=float(value),
                 unit='dBc/Hz', before=[dict(again, states=converge, **column)])
    # start-up at H1
    low = _main(mains[:1])
    limit('h1_gain', 'Loop gain of the lowest code at H1', 'docs/RULES.md "PVT design points", H1',
          [{'test': PL.GAIN_TEST, 'corner': 'H1', 'metric': 'startup_gain', 'states': low}], 'worst',
          lo=float((grid.get('h1') or {}).get('gain_min', GAIN_MIN_H1)), unit='1', views=['schematic'])
    limit('h1_start', 'The lowest code starts at H1', 'docs/RULES.md "PVT design points", H1',
          [{'test': 'OSC_START', 'corner': 'H1', 'metric': 'start_osc', 'states': low}], 'all', lo=1, unit='1')
    # the code table
    f0 = [dict(at_tt, metric='f0', states=codes['schematic'])]
    limit('code_monotonic', 'Frequency monotonic along the main code', 'docs/RULES.md "Code table (LUT) against the design"', f0, 'monotonic',
          order_by='state.main', lo=1, unit='1', views=['schematic'])
    if spec.get('max_step_hz') is not None:
        limit('code_step', 'Largest frequency step', 'spec max_step_hz', f0, 'max_step', order_by='state.main', hi=float(spec['max_step_hz']),
              unit='Hz', views=['schematic'])
    # independent convergence, with the tolerances the freeze used
    tolerance, rule = freeze['convergence_tolerances'], 'docs/RULES.md "Qualification"; freeze.json convergence_tolerances'
    offsets = sorted({int(k[3:-7]) for row in freeze['convergence_comparisons'] for k in row['pn_errors_db']})
    for ident, title, columns, diff, tol, unit in (
            ('converge_frequency', 'Frequency', [{'metric': 'f0'}], 'rel', tolerance['frequency_rel'], '1'),
            ('converge_power', 'Power', [{'metric': 'power'}], 'rel', tolerance['power_rel'], '1'),
            ('converge_pn', 'Phase noise', [{'metric': 'pn', 'qual': {'offset_hz': float(o)}} for o in offsets], 'abs', tolerance['pn_abs_db'], 'dB')):
        out.append({'id': ident, 'title': title + ' against the convergence check', 'kind': 'relative', 'views': ['schematic'],
                    'select': [dict(again, states=converge, **c) for c in columns], 'against': {'table': 'self', 'override': {'fidelity': 'delivery'}},
                    'diff': diff, 'reduce': 'all', 'lo': -float(tol), 'hi': float(tol), 'unit': unit, 'source': rule})
    offset, worse = POST_PN
    out.append({'id': 'post_pn_10m', 'title': 'Phase noise at 10 MHz after layout against before', 'kind': 'relative', 'views': ['extracted'],
                'select': [dict(at_tt, metric='pn', qual={'offset_hz': offset}, states=codes['extracted'])], 'against': {'table': 'baseline'},
                'diff': 'abs', 'reduce': 'worst', 'lo': None, 'hi': worse, 'unit': 'dB', 'source': 'default of the delivery chain',
                'note': 'a project may set its own limit: signoff check --config, overrides.post_pn_10m'})
    out.append({'id': 'freeze', 'title': 'Freeze record', 'kind': 'attest', 'file': '../freeze.json',
                'hash': A.shared.file_hash(task.root / 'freeze.json'), 'require': {'provisional': False},
                'source': 'docs/RULES.md "Qualification"',
                'note': 'covers what has no row: the magnet Q, the code rule of the design, the evidence hashes'})
    return {'schema': CHECKS_SCHEMA, 'id': 'vco.accept', 'block': 'vco', 'design_id': task.facts['design_id'],
            'defaults': {'fidelity': 'delivery', 'missing': 'incomplete', 'views': ['schematic', 'extracted']}, 'checks': out}


# ------------------------------------------------------------------------------------------------- the folder

def write(task):
    """Form ``T/accept/`` of a frozen, delivered task.  Returns {'folder', 'rows', 'points', 'missing'}: ``missing`` names what the
    checks need and the chain did not measure (signoff will answer ``incomplete``)."""
    task = task if isinstance(task, Task) else Task(task)
    folder = task.root / FOLDER
    rows, bias, roles = collect(task)
    folder.mkdir(exist_ok=True)
    _spec(task.root)
    B.Record(folder / BIAS, task.facts, bias).write()
    plan = PL.standard(task.root, folder=folder, bias=BIAS)
    write_json(folder / PLAN, plan)
    R.write(folder / RESULTS, rows, supply_roles=roles,
            about={'plan': {'id': plan['id'], 'path': PLAN}, 'views': ['schematic'], 'bias': BIAS,
                   'source': 'records of the delivery chain (regress, converge, verify)'})
    write_json(folder / CHECKS, checks(task, plan))
    tests = {row['test'] for row in rows}
    missing = [name for name, there in (('the PVT grid (verify step)', bool(task.grid())), ('the loop gain at H1', PL.GAIN_TEST in tests),
                                        ('the start-up transient at H1', 'OSC_START' in tests)) if not there]
    return {'folder': str(folder), 'rows': len(rows), 'points': len({X.point_key(row) for row in rows}), 'missing': missing}


def _spec(root):
    path = root / FOLDER / SPEC
    path.parent.mkdir(exist_ok=True)
    write_json(path, read_json(root / 'task.json')['spec'])
    return path


def _one(values):
    """One word when every register or group has the same, else {register: word}."""
    return next(iter(values.values())) if len(set(values.values())) == 1 else dict(values)


def _layout_estimate(root):
    """The band after layout the design was judged on (autodesign/layout_estimate.py), None when it was not."""
    from ..autodesign import layout_estimate
    path = root / 'design' / 'work' / 'autosize.json'
    return layout_estimate.summary(read_json(path).get('evaluation')) if path.is_file() else None


def artifact_rows(root):
    """(design record, rows of ``T/artifacts.json``): the finished artifacts of a task, with what each was made from."""
    from ..kernel.fabrication import capacitor_kinds
    from ..kernel.generator import bank_styles
    root = Path(root).resolve()
    rows = [A.file_row(root, 'spec', 'spec', _spec(root), format='json', stage='spec')]
    try:
        task = Task(root)
    except AcceptError:
        return None, rows
    facts, project = task.facts, task.facts['project']
    about = {k: facts[k] for k in ('family', 'variant', 'pdk', 'design_id', 'graph_hash')}
    identity = {'design_id': facts['design_id']}

    def made(*idents):
        return [{'kind': r['kind'], 'id': r['id'], 'hash': r['hash']} for r in rows if r['id'] in idents]

    def add(ident, kind, path, *idents, **more):
        if path.is_file():
            rows.append(A.file_row(root, ident, kind, path, made_from=made(*idents), identity=dict(identity, **more.pop('identity', {})), **more))
    layout = _layout_estimate(root)
    used = (layout or {}).get('file')
    rows.append(A.files_row(root, 'design_dir', 'design_dir', task.design, read_json(task.design / 'manifest.json')['files'],
                            made_from=made('spec') + ([A.source('layout_context', used['path'], digest=used['hash'])] if used else []), format='ds.generated', stage='regress', identity=dict(identity, graph_hash=facts['graph_hash']),
                            facts={'candidate': task.freeze['candidate'], 'bank_style': _one(bank_styles(project)),
                                   'capacitor': _one(capacitor_kinds(project)), **({'layout_estimate': layout} if layout else {})}))
    add('freeze', 'freeze', root / 'freeze.json', 'design_dir', schema='vco.freeze.v1', stage='freeze',
        facts={k: task.freeze.get(k) for k in ('provisional', 'qualification', 'candidate')})
    delivery = root / 'delivery'
    if (delivery / 'lut.json').is_file():
        table = [{'frequency_hz': row['f_hz']} for row in task.table().values()]
        f = [row['frequency_hz'] for row in table]
        known = all(f) and {'f_min_hz': min(f), 'f0_hz': center_point(table, task.spec)['frequency_hz'], 'f_max_hz': max(f)}
        add('lut', 'lut', delivery / 'lut.json', 'design_dir', 'freeze', schema=PL.TABLE_SCHEMA, stage='deliver', facts=known or {})
    folder = root / FOLDER
    if (folder / PLAN).is_file() and read_json(folder / PLAN).get('design_id') == facts['design_id']:
        add('bias', 'config', folder / BIAS, 'design_dir', schema=B.SCHEMA, stage='deliver')
        add('plan', 'plan', folder / PLAN, 'design_dir', 'lut', 'freeze', 'bias', schema=PL.SCHEMA, stage='deliver', facts={'bias': 'bias'})
        add('checks', 'checks', folder / CHECKS, 'spec', 'design_dir', 'lut', 'freeze', 'plan', schema=CHECKS_SCHEMA, stage='deliver')
        add('results', 'results', folder / RESULTS, 'design_dir', 'lut', 'freeze', schema=R.SCHEMA, stage='deliver', identity={'view': 'schematic'},
            facts={'role': 'accept', 'manifest': A.relative(R.manifest_path(folder / RESULTS), root)})
    if (delivery / 'evidence' / 'results.csv').is_file():
        # the rows of the design stage: many sizings, so no design identity
        rows.append(A.file_row(root, 'results-design', 'results', delivery / 'evidence' / 'results.csv', made_from=made('spec'), schema=R.SCHEMA,
                               stage='explore', identity={'view': 'schematic'}, facts={'role': 'design'}))
    if (delivery / 'delivery.json').is_file():
        doc = read_json(delivery / 'delivery.json')
        add('delivery', 'delivery', delivery / 'delivery.json', 'design_dir', 'freeze', 'lut', schema=doc['schema'], stage='deliver',
            facts={'provisional': doc.get('provisional'), 'missing': [m['item'] for m in doc.get('missing') or []]})
    return about, rows
