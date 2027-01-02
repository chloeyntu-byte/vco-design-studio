"""Carry out a measurement plan (measure/plan.py) on a design, and on its post-layout netlist.

    summary = run(plan, design_dir, out, post=DIR)

The plan becomes calls of the two entries, as few as possible: the points of one test at one fidelity in one view are one
``run_tests`` call and run side by side.  A point that was measured before comes from the point cache below ``out/points``,
so a stopped run asked again goes on where it was.  What is written to ``out``:

* ``results.csv`` with ``results.manifest.json`` (``ic.results.v1``): one row per key.  A point that is measured again
  replaces its rows; rows of other points stay.  One folder holds one design and at most one layout.
* ``bias.json`` (``vco.measure.bias.v1``, measure/bias.py): the bias of every point of the run on the design.  The run on
  the post-layout netlist reads it, so both have the same excitation; a value it does not find is an error.

Reading for acceptance: a point at the delivery or converge fidelity whose transient ended without a detected steady state
(SPCRTRF-15311) is written as ``failed`` (the rule of the delivery chain), as is an HB below 50 mV; at the design fidelity
it stays measured with its flag.  An implausible PN curve (kernel.pn_check) is measured once more with the measured
carrier as frequency guess.  What a post-layout netlist does not allow has the status ``skipped`` and is no failure.

``STARTUP_GAIN``: the loop gain gm*Z21 of Tank Scan Lab (docs/RULES.md "Startup gain"), one row ``startup_gain``.  A point
that oscillates is read at its HB frequency (the OSC_PN / OSC_HB point of the same state, condition and fidelity, measured
when the plan has none), one that does not at the tank resonance around the frequency of its code in the code table
times the shift of the highest code at the condition; ``qual.read_at`` says which, the row ``f_eval`` where."""
import tempfile
from pathlib import Path

from ..kernel import pn_check
from ..kernel.runner import SolverInterrupted
from . import bias as B
from . import flow_records as FR
from . import osc
from . import plan as PL
from . import points as P
from . import postnet
from . import pvtcond
from . import results as R
from . import scan as S
from . import tb

RESULTS, BIAS, CACHE = 'results.csv', 'bias.json', 'points'
OSCILLATOR = ('OSC_HB', 'OSC_PN')
TIMEOUT_S = {'schematic': 1800, 'extracted': 10800}        # one solver process; an extracted netlist is a hundred times larger
AT_F, AT_RES = 'hb_frequency', 'tank_resonance'
STRICT = ('delivery', 'converge')


class ExecuteError(ValueError):
    """The run cannot start as asked for (invalid input)."""


# ------------------------------------------------------------------------------------------------- rows

def point_key(row):
    """What the rows of one measured point share: the key of a row without metric, qual and module."""
    skip = {R.KEY_COLUMNS.index(name) for name in ('metric', 'qual', 'module')}
    return tuple(v for k, v in enumerate(R.row_key(row)) if k not in skip)


def merge(old, new):
    """The rows of a table after new ones: one row per key, a point measured again replaces all its rows."""
    done = {point_key(row) for row in new}
    out = {}
    for row in [r for r in old if point_key(r) not in done] + list(new):
        out[R.row_key(row)] = row
    return list(out.values())


def fail(rows, failure_class, only=None):
    return [dict(row, status='failed', failure_class=row.get('failure_class') or failure_class, qualified=False)
            if row['status'] == 'measured' and (only is None or row['metric'] in only) else row for row in rows]


def gain_row(row, value, at, metric='startup_gain', failure=None):
    """A row of the loop gain at start-up (or the frequency it was read at) from ``row``, one of the same point; ``at``: where
    the gain was read (``qual.read_at``)."""
    keep = {k: row.get(k) for k in R.COLUMNS if k not in ('unit', 'kind', 'module', 'attachment')}
    return R.row(**dict(keep, test=PL.GAIN_TEST, backend='tsl', metric=metric, value=value, params={},
                        qual={'read_at': at} if at and metric == 'startup_gain' else {},
                        status='failed' if failure else 'measured', failure_class=failure, qualified=not failure))


def read_strictly(rows):
    """The rows of one point as the acceptance reads them (module docstring)."""
    if not rows or rows[0]['test'] not in OSCILLATOR:
        return rows
    if rows[0]['fidelity'] in STRICT and any(row.get('failure_class') == 'steady_state' for row in rows):
        return fail(rows, 'steady_state')
    values = {row['metric']: row['value'] for row in rows if not row['qual'] and row['status'] == 'measured'}
    if values.get('amp_diff_peak') is not None and (values['amp_diff_peak'] < FR.OSC_MIN_AMP_V or values.get('power', 1) <= 0):
        return fail(rows, 'no_oscillation')
    return rows


def carrier(rows):
    """The oscillation frequency in the rows of one OSC_HB / OSC_PN point (one without a detected steady state included:
    its HB converged), None when it does not oscillate."""
    values = {row['metric']: row['value'] for row in rows if not row['qual'] and row['value'] is not None}
    if values.get('f0') and values.get('amp_diff_peak', 0) >= FR.OSC_MIN_AMP_V and values.get('power', 1) > 0:
        return values['f0']
    return None


def _implausible(rows):
    values = {row['metric']: row['value'] for row in rows if not row['qual'] and row['status'] == 'measured'}
    pn = {int(row['qual']['offset_hz']): row['value'] for row in rows if row['metric'] == 'pn' and row['status'] == 'measured'}
    if len(pn) < len(pn_check.OFFSETS) or not values.get('f0'):
        return None
    found = pn_check.check(pn, values['f0'], values['power'] * 1e3 if values.get('power') else None)
    return None if found['ok'] else values['f0']


# ------------------------------------------------------------------------------------------------- the run

class Run:
    def __init__(self, plan, design_dir, out, *, post=None, views=None, bias_file=None, timeout_s=None, parallel=None, lock=None,
                 log=None, status=None, request=None, runner=None, scanner=None, replica=None):
        self.plan, self.out, self.log, self.status = plan, Path(out).resolve(), log or (lambda text: None), status
        self.facts = P.design_facts(design_dir)
        self.design = self.facts['design_dir']
        views = tuple(views or (R.VIEWS if post is not None else ('schematic',)))
        if 'extracted' in views and post is None:
            raise ExecuteError('the view extracted needs the post-layout netlist of the design (--post)')
        self.views, self.post = views, str(Path(post).resolve()) if post is not None else None
        self.package = postnet.load(post, self.facts) if post is not None else None
        self.calls = PL.expand(plan, self.facts, views)
        self.control = {'lock': lock, 'request': request, 'runner': runner}
        self.parallel, self.timeout, self.scanner = parallel, timeout_s, scanner
        self.replica = replica
        self.bias_file = bias_file
        self.rows, self.records = [], {}
        self.supply_roles, self.fixtures, self.support = {}, {}, []
        self._preflight()

    # ---------------------------------------------------------------- before anything runs
    def _preflight(self):
        """Everything that can be refused without a solver: the corners, the tests of the design, the folder, the bias."""
        project = B._resolved(self.facts['project'])
        self.pvt, inventory = {'process': {}, 'nominal': {'corner': P.NOMINAL}}, {}
        for call in self.calls:
            process = call['points'][0]['condition']['process']
            if call['view'] == 'extracted':
                if call['test'] in postnet.TESTS:
                    postnet.check_process(self.package, process, P.NOMINAL)
            elif process != P.NOMINAL and process not in self.pvt['process']:
                found = pvtcond.derive_corner(project['binding'], process, inventory)
                if found['status'] != 'supported':
                    raise ExecuteError('condition %s: the PDK binding has no model sections for the process corner %s (%s)'
                                       % (call['condition'], process, ', '.join(sorted({str(m['original']) for m in found['missing']}))))
                self.pvt['process'][process] = found['model_includes']
        table = self.out / RESULTS
        if table.is_file():
            for row in R.read(table):
                if row['design_id'] != self.facts['design_id']:
                    raise ExecuteError('%s holds results of another design (%s): use another --out' % (table, row['design_id']))
            before = ((self._manifest().get('run') or {}).get('post') or {}).get('content')
            if self.package and before and before != self.package['content']:
                raise ExecuteError('%s holds results of another post-layout netlist (content %s): use another --out' % (table, before))
            self.rows = [dict(row, **{key: R.resolve(table, row[key]) for key in ('run_dir', 'attachment')}) for row in R.read(table)]
        tests = {call['test'] for call in self.calls if call['view'] == 'schematic'} - {S.TEST, PL.GAIN_TEST}
        if any(call['test'] == PL.GAIN_TEST and call['view'] == 'schematic' for call in self.calls):
            tests.add('OSC_HB')
        wanted = sorted({call['test'] for call in self.calls if call['view'] == 'extracted' and call['test'] in postnet.TESTS})
        with tempfile.TemporaryDirectory(prefix='measure-check-') as work:
            tb.check_tests(self.design, sorted(tests), out_dir=work, request=self.control['request'])
            tb.check_tests(self.design, wanted, out_dir=work, request=self.control['request'], post=self.post)
        # the bias: every value of the run on the design is measured now or recorded; a run on the post-layout netlist
        # alone only reads the record
        source = Path(self.bias_file).resolve() if self.bias_file else self.out / BIAS
        if self.bias_file or source.is_file():
            record = B.Record.read(source, self.facts)
            record.path = self.out / BIAS
        else:
            record = B.Record(self.out / BIAS, self.facts)
        self.bias = B.Bias(record, self.facts, self.out / CACHE / 'mirror', entry=self._replica, measure='schematic' in self.views,
                           runner=self.replica)
        if not self.bias.measure:
            for call in self._driven():
                for point in call['points']:
                    if record.get(point) is None:
                        record.path = source
                        self.bias.of(point)                    # raises: names the condition and the record

    def _driven(self):
        """The calls that start a solver (what is not applicable needs no bias)."""
        return [call for call in self.calls if call['view'] == 'schematic' or call['test'] in postnet.TESTS]

    def _hooks(self):
        return osc.process_hooks()

    def _limit(self, view):
        return self.timeout or TIMEOUT_S[view]

    def _replica(self, gen, point, out_dir, pvt, timeout_s):
        return B.run_replica(gen, point, out_dir, pvt, self.timeout or timeout_s, **dict(self.control, **self._hooks()))

    # ---------------------------------------------------------------- the calls
    def stages(self):
        """[(id, label)] of the run, for its status file: the bias, then one per call of an entry, the loop gain last."""
        out = [('bias', 'bias of every condition')]
        for view, test, fidelity, _calls in self.batches():
            out.append(('%s:%s:%s' % (view, test, fidelity), '%s, %s fidelity (%s)' % (test, fidelity, view)))
        return out

    def batches(self):
        """[(view, test, fidelity, calls)]: what one call of an entry can take together, in the order of the plan; the loop
        gain of a view after its oscillator tests."""
        found = {}
        for call in self.calls:
            found.setdefault((call['view'], call['test'], call['fidelity']), []).append(call)
        order = sorted(found, key=lambda k: (self.views.index(k[0]) if k[0] in self.views else 0, k[1] == PL.GAIN_TEST))
        return [key + (found[key],) for key in order]

    def run(self):
        """Carry out the plan; returns the summary (``summary``).  A cancel is raised (SolverInterrupted / KeyboardInterrupt)
        after the table of what was measured is written."""
        self.out.mkdir(parents=True, exist_ok=True)
        self.save()
        if self.bias.record.rows:
            self.bias.record.write()                 # the values of an earlier run stay with these results
        self._stage('bias', 'running')
        for call in self._driven():
            call['points'] = [self.bias.of(point) for point in call['points']]
        for call in [c for c in self.calls if c not in self._driven()]:
            # not applicable: no excitation is needed, the rows name the recorded one when there is one
            for k, point in enumerate(call['points']):
                known = self.bias.record.get(point)
                if known:
                    call['points'][k] = dict(point, state=dict(point['state'], bias=known))
        self._stage('bias', 'done')
        for view, test, fidelity, calls in self.batches():
            sid = '%s:%s:%s' % (view, test, fidelity)
            points = self._distinct(calls)
            self._stage(sid, 'running', note='%d point(s)' % len(points))
            self.log('%s %s %s: %d point(s)' % (view, test, fidelity, len(points)))
            if test == PL.GAIN_TEST:
                counts = self._gain(view, fidelity, points)
            elif test == S.TEST:
                counts = self._scan(view, fidelity, points)
            else:
                counts = self._test(view, test, fidelity, points)
            self.save()
            self._stage(sid, 'done', note=', '.join('%d %s' % (n, word) for word, n in sorted(counts.items())))
        return self.summary()

    def _stage(self, sid, state, **more):
        if self.status is not None:
            self.status.stage(sid, state, **more)

    @staticmethod
    def _distinct(calls):
        out = {}
        for call in calls:
            for point in call['points']:
                out.setdefault(P.digest(point), point)
        return list(out.values())

    def _tests(self, view, test, fidelity, points):
        """One run_tests call; returns its result, the rows of every point read strictly."""
        analysis = PL.settings(self.facts['project'], fidelity) if test in postnet.TESTS else None
        control = dict(self.control, out_dir=self.out / CACHE / view, fidelity=fidelity, analysis=analysis, timeout_s=self._limit(view),
                       log=self.log, **({'post': self.post} if view == 'extracted' else {'pvt': self.pvt}))
        out = tb.run_tests(self.design, test, points, parallel=self.parallel, on_point=self._point, **dict(control, **self._hooks()))
        FR.ended(out)
        self.supply_roles.update(out['supply_roles'])
        self.fixtures.update(out['fixtures'])
        groups = self._by_point(out)
        if test == 'OSC_PN':
            again = [(k, f0) for k, f0 in ((k, _implausible(rows)) for k, rows in enumerate(groups)) if f0]
            if again:
                self.log('implausible PN curve at %d point(s): measured again at the measured carrier' % len(again))
                second = tb.run_tests(self.design, test, [dict(points[k], f_hz=float('%.7g' % f0)) for k, f0 in again], parallel=self.parallel,
                                      **dict(control, **self._hooks()))
                FR.ended(second)
                for (k, _f0), rows in zip(again, self._by_point(second)):
                    groups[k] = fail(rows, 'extract_error', only=('pn', 'fom', 'fom_supply')) if _implausible(rows) else rows
        return out, [read_strictly(rows) for rows in groups]

    @staticmethod
    def _by_point(out):
        """The rows of an entry result, one list per requested point: those of its receipt under the name of its condition
        (one simulated point asked for under two names has rows under both)."""
        return [[row for row in out['rows'] if row['receipt_sha256'] == record['receipt_sha256']
                 and (_belongs(row, record['point']) if record['receipt_sha256'] is None
                      else (row['corner'] or '') == record['point']['condition']['corner'])] for record in out['points']]

    def _point(self, record):
        point, note = record['point'], 'cached' if record['cached'] else record['failure_class']
        self.log('  code %s at %s: %s%s' % (point['state'].get('main'), point['condition']['corner'], record['status'],
                                             ' (%s)' % note if note else ''))

    def _keep(self, rows):
        self.rows = merge(self.rows, PL.label(self.plan, rows))

    def _count(self, view, test, fidelity, points, groups):
        counts = {}
        for point, rows in zip(points, groups):
            states = {row['status'] for row in rows} or {'failed'}
            state = 'failed' if 'failed' in states else 'skipped' if states == {'skipped'} else 'measured'
            failure = next((row['failure_class'] for row in rows if row['status'] == 'failed'), None)
            counts[state] = counts.get(state, 0) + 1
            self.records[(view, test, fidelity, P.digest(point))] = {
                'view': view, 'test': test, 'fidelity': fidelity, 'condition': point['condition']['corner'], 'main': point['state'].get('main'),
                'status': state, 'failure_class': failure, 'rows': rows}
        return counts

    def _test(self, view, test, fidelity, points):
        _out, groups = self._tests(view, test, fidelity, points)
        for rows in groups:
            self._keep(rows)
        return self._count(view, test, fidelity, points, groups)

    def _scans(self, view, fidelity, points, *, f_eval=None, f_hint=None):
        """Tank scans of points, one call per condition; the rows of every point."""
        groups = [None] * len(points)
        by = {}
        for k, point in enumerate(points):
            by.setdefault(P.digest(point['condition']), []).append(k)
        for members in by.values():
            place = {'post': self.post} if view == 'extracted' else {'pvt': self.pvt, 'runner': self.scanner}
            out = S.scan(self.design, [points[k]['state'] for k in members], conditions=points[members[0]]['condition'], fidelity=fidelity,
                         out_dir=self.out / CACHE / view, lock=self.control['lock'], timeout_s=self._limit(view),
                         log=lambda text: self.log('  ' + str(text)[:160]),
                         f_eval=[f_eval[k] for k in members] if f_eval else None, f_hint=f_hint or None, **dict(place, **self._hooks()))
            FR.ended(out)
            self.supply_roles.update(out['supply_roles'])
            self.fixtures.update(out['fixtures'])
            for k, rows in zip(members, self._by_point({'rows': out['rows'], 'points': out['codes']})):
                groups[k] = rows
        return groups

    def _scan(self, view, fidelity, points):
        groups = self._scans(view, fidelity, points)
        for rows in groups:
            self._keep(rows)
        return self._count(view, S.TEST, fidelity, points, groups)

    # ---------------------------------------------------------------- loop gain at start-up
    def _gain(self, view, fidelity, points):
        test = PL.GAIN_TEST
        if view == 'extracted':
            out = tb.not_applicable(self.design, test, points, fidelity=fidelity, post=self.post, backend='tsl', metric='startup_gain')
            groups = self._by_point(out)
        else:
            groups = self._gain_rows(fidelity, points)
        for rows in groups:
            self._keep(rows)
        self.fixtures.update(R._fixtures([row for rows in groups for row in rows]))
        return self._count(view, test, fidelity, points, groups)

    def _oscillation(self, fidelity, points):
        """The rows of the oscillator test of every point: those of this run, else OSC_HB is measured (a supporting
        measurement: listed in the manifest, not in the table)."""
        def have(point):
            for test in OSCILLATOR:
                for (view, name, level, _key), record in self.records.items():
                    if (view, name, level) == ('schematic', test, fidelity) and record['rows'] and _belongs(record['rows'][0], point, named=False):
                        return record['rows']
            return None
        found = [have(point) for point in points]
        missing = [k for k, rows in enumerate(found) if rows is None]
        if missing:
            _out, groups = self._tests('schematic', 'OSC_HB', fidelity, [points[k] for k in missing])
            for k, rows in zip(missing, groups):
                found[k] = rows
                self.support.append({'for': PL.GAIN_TEST, 'test': 'OSC_HB', 'fidelity': fidelity, 'condition': points[k]['condition']['corner'],
                                     'main': points[k]['state'].get('main'), 'f0_hz': carrier(rows),
                                     'run_dir': rows[0]['run_dir'] if rows else None})
        return found

    def _gain_rows(self, fidelity, points):
        states = self._oscillation(fidelity, points)
        f0 = [carrier(rows) for rows in states]
        groups = [None] * len(points)
        for k, rows in enumerate(states):
            broken = next((row['failure_class'] for row in rows if row['failure_class'] in tb.NOT_CACHED), None) if rows else 'infrastructure'
            if f0[k] is None and broken:
                groups[k] = [gain_row(dict(rows[0] if rows else self._bare(points[k], fidelity)), None, None, failure=broken)]
        reads = [k for k in range(len(points)) if f0[k]]
        if reads:
            for k, rows in zip(reads, self._scans('schematic', fidelity, [points[k] for k in reads], f_eval=[f0[k] for k in reads],
                                                  f_hint=sum(f0[k] for k in reads) / len(reads))):
                groups[k] = self._gain_of(rows, AT_F)
        for k in range(len(points)):
            if groups[k] is None:
                hint = self._estimate(fidelity, points[k])
                rows = self._scans('schematic', fidelity, [points[k]], f_hint=hint)[0]
                groups[k] = self._gain_of(rows, AT_RES)
        return groups

    def _estimate(self, fidelity, point):
        """Frequency the window of a scan is centred on for a point that does not oscillate: that of its code in the code
        table times the shift of the highest code at the condition (docs/RULES.md "Startup gain")."""
        table = PL.code_table(self.plan['code_table'], self.facts)
        f_tt = table[point['state']['main']]['f_hz'] or self.facts.get('f_guess_hz')
        top = max(table)
        if table[top]['f_hz'] and top != point['state']['main']:
            cond = {k: v for k, v in point['condition'].items() if k != 'sample'}
            high = self.bias.of(P.normalize({'state': table[top]['state'], 'condition': cond, 'f_hz': table[top]['f_hz']}, self.facts))
            f_top = carrier(self._oscillation(fidelity, [high])[0])
            if f_top and f_tt:
                return f_tt * f_top / table[top]['f_hz']
        return f_tt

    def _bare(self, point, fidelity):
        condition = point['condition']
        return R.row(metric='startup_gain', design_id=self.facts['design_id'], block=self.facts.get('block'), structure=self.facts.get('structure'),
                     pdk=self.facts.get('pdk'), view='schematic', state=point['state'], state_label=point['label'], process=condition['process'],
                     temp_c=condition['temp_c'], supplies=condition['supplies'], corner=condition['corner'] or None, fidelity=fidelity)

    def _gain_of(self, rows, at):
        """The rows of the loop gain from those of its scan."""
        gain = next((r for r in rows if r['metric'] == 'gm_z21' and not r['module'] and r['value'] is not None), None)
        if gain is None:
            first = rows[0] if rows else {}
            return [gain_row(dict(first), None, at, failure=first.get('failure_class') or 'no_resonance')]
        out = [gain_row(gain, gain['value'], at)]
        where = gain['params'].get('f_eval_hz') or next((r['value'] for r in rows if r['metric'] in ('f_eval', 'f_res') and not r['module']), None)
        if where:
            out.append(gain_row(gain, where, at, metric='f_eval'))
        return out

    # ---------------------------------------------------------------- what is written
    def save(self):
        """The table with its manifest, as far as the run is."""
        about = {'plan': dict({'id': self.plan['id'], 'path': self.plan.get('path')}, **({'purpose': self.plan['purpose']} if self.plan.get('purpose') else {})), 'design_dir': self.design,
                 'views': list(self.views), 'bias': BIAS if self.bias.record.rows else None, 'support': self.support,
                 'power_rule': 'power of the core supply, bias and register bit sources'}
        if self.package or 'post' in (self._manifest().get('run') or {}):
            about['post'] = postnet.summary(self.package) if self.package else self._manifest()['run']['post']
        R.write(self.out / RESULTS, self.rows, supply_roles=self.supply_roles or self._roles_there(), fixtures=self._fixtures_there(), about=about)

    def _manifest(self):
        path = R.manifest_path(self.out / RESULTS)
        try:
            return P.read_json(path)
        except (OSError, ValueError):
            return {}

    def _roles_there(self):
        return dict(self._manifest().get('supply_roles') or {})

    def _fixtures_there(self):
        return dict(self._manifest().get('fixtures') or {}, **self.fixtures)

    def summary(self):
        counts = {'measured': 0, 'failed': 0, 'skipped': 0}
        for record in self.records.values():
            counts[record['status']] += 1
        failed = [{k: v for k, v in record.items() if k != 'rows'} for record in self.records.values() if record['status'] == 'failed']
        out = {'points': dict(counts, total=sum(counts.values())), 'failed': failed, 'rows': len(self.rows),
               'results': str(self.out / RESULTS), 'manifest': str(R.manifest_path(self.out / RESULTS)),
               'bias': str(self.out / BIAS) if self.bias.record.rows else None, 'design_id': self.facts['design_id'],
               'layout_id': self.package['layout_id'] if self.package else None, 'warnings': self.warnings()}
        return out

    def warnings(self):
        """What a reader of the post-layout results has to know about the package."""
        out = []
        if not self.package:
            return out
        if self.package['parameters_written']:
            out.append('design parameters written into the post-layout netlist, they do not move with the condition: '
                       + ', '.join('%s=%s' % kv for kv in sorted(self.package['parameters_written'].items())))
        if not self.package['layout_id']:
            out.append('the post-layout netlist states no layout_id: the column is empty in its rows')
        corner = self.package['parasitic_corner']
        out.append('parasitics of the post-layout netlist: corner %s at every condition' % corner['name'])
        if self.package['em_status'] != 'current':
            out.append('EM state of the passive part: %s' % self.package['em_status'])
        return out


def _belongs(row, point, named=True):
    """Is a row one of the state and condition of a normalized point (``named``: and of its condition name)?"""
    condition = point['condition']
    if named and (row['corner'] or '') != condition['corner']:
        return False
    if (row['process'], row['temp_c'], row['supplies']) != (condition['process'], condition['temp_c'], condition['supplies']):
        return False
    return R.state_text(row['state']) == R.state_text(point['state'])


def run(plan, design_dir, out, **kw):
    """Carry out a plan (``plan.read``) on a design; see the module docstring.

    post: folder of the post-layout netlist package; views: ('schematic',), ('extracted',) or both (default: both with
    ``post``, else the design only); bias_file: the bias record of an earlier run on the design; timeout_s: limit of one
    solver process; parallel, lock: as run_tests; log(text); status: a toolstatus.Run with ``stages``."""
    return Run(plan, design_dir, out, **kw).run()


__all__ = ['ExecuteError', 'Run', 'SolverInterrupted', 'carrier', 'fail', 'gain_row', 'merge', 'read_strictly', 'run']
