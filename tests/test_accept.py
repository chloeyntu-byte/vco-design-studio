"""The acceptance folder of a frozen task (vco_studio/delivery/accept.py): result table, bias record, plan and checks formed from the
records of a real sweep, convergence check, freeze and PVT grid; only the TB Generator and the tank scan are replaced by a
fictional circuit (measure_fakes).  Nothing here is measured evidence."""
import fixture_env  # noqa: F401 - test bindings, no user site
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_measure_chain import Harness

from vco_studio.delivery import flow, stages
from vco_studio.kernel.catalog import default_project
from vco_studio.kernel import artifacts as A
from vco_studio.kernel.common import ROOT, read_json, write_json
from vco_studio.delivery import accept
from vco_studio.measure import bias as B, execute as X, plan as PL, points as P, results as R

SPEC = {'center_hz': 9.5e9, 'tr_min_pct': 30, 'center_tolerance': 0.15, 'band_mode': 'center_tr', 'frequency_band_hz': [8.0e9, 11.0e9],
        'power_max_mw': 10, 'vdd': 1.0, 'main_bits': 4, 'pn_targets_dbc_hz': {'1000000': -100}, 'max_step_hz': 5e8, 'temp_c': 27}


class Frozen(Harness):
    """A frozen task with its PVT grid (four conditions, the end codes) and code table."""

    gain = 3.1
    shared = {}

    @classmethod
    def setUpClass(cls):
        cls.store = Path(tempfile.mkdtemp(prefix='accept-'))
        cls.shared = {}
        cls.addClassCleanup(shutil.rmtree, cls.store, True)

    def design(self):
        """(task folder, summary of the PVT grid) of a design made once for the class: a copy of the task (accept reads a
        copy where it is)."""
        if not self.shared:
            root, summary = self.build()
            shutil.copytree(root, self.store / 'task', symlinks=True)
            self.shared.update(summary=summary)
        shutil.copytree(self.store / 'task', self.root / 'copy', symlinks=True)
        return self.root / 'copy', self.shared['summary']

    def setUp(self):
        super().setUp()
        self.spec = dict(SPEC)
        model = self.store / 'model.scs'
        model.write_text('\n'.join('section %s\nendsection %s' % (s, s) for s in ('tt', 'ff', 'ss')) + '\n')
        self.project = default_project('hegazi', 'tail', 'demo_a')      # the same circuit at every site
        binding = read_json(ROOT / 'data' / 'pdk_bindings' / 'demo_a.json')
        binding['model_includes'] = [{'path': str(model), 'section': 'tt'}]
        self.project['binding'] = binding
        self.project.update(bank_style='scaled', capacitor='mom')
        self.project['parameters']['temp_c'] = 27

    def build(self, name='task'):
        """Sweep, convergence check, freeze, code table and PVT grid of a task."""
        root, cand, _dir = self.task(name)
        swept = flow.sweep(root, cand, [{'main': m} for m in range(16)])
        conv = flow.converge(root, cand, [swept['results'][k] for k in (0, 7, 15)])
        with mock.patch('vco_studio.kernel.magnetics.check_q', lambda graph, f: {'q_at_f0': 10.0, 'limit': 30.0, 'k_max': 0.0, 'ok': True}):
            flow.freeze(root, cand, swept['results'], [p['check'] for p in conv['pairs']])
        rows = [read_json(f) for f in swept['results']]
        write_json(root / 'delivery' / 'lut.json', {'schema': 'vco.lut.v1', 'registers': {k: v['bits'] for k, v in rows[0]['registers'].items()},
                                                    'rows': [dict({k: v['value'] for k, v in r['registers'].items()}, f_hz=r['metrics']['frequency_hz'])
                                                             for r in rows]})

        def gain(ex, A_, r1, h1, points, label):
            h1.update(gain=self.gain, gain_f_source='H1 HB', gain_f_hz=h1.get('f_hz'), gain_record=None)
        with mock.patch('vco_studio.autodesign.pvtdesign._h1_gain', gain), mock.patch('vco_studio.autodesign.autosize.prefetch_gain'):
            return root, stages.verify(root, 'pvt', corners=('ss', 'ff'), temps=(-40, 80), vdd_pct=(-5, 5), select='ends', gain='h1')


class Folder(Frozen):
    def test_the_table_is_formed_from_the_records(self):
        root, summary = self.design()
        self.assertEqual((summary['judgement']['pass'], summary['judgement']['start']['pass']), (True, True))
        before = len(self.backend.calls)
        out = accept.write(root)
        self.assertEqual((len(self.backend.calls), out['missing']), (before, []))              # nothing is simulated
        rows = R.read(root / 'accept' / 'results.csv')
        frozen = read_json(root / 'freeze.json')
        self.assertEqual({r['design_id'] for r in rows}, {frozen['physical_identity']})
        self.assertEqual(len({R.row_key(r) for r in rows}), len(rows))
        f0 = R.select(rows, metric='f0', test='OSC_PN')
        tt = [r for r in f0 if r['corner'] == 'TT']
        self.assertEqual(sorted(r['state']['main'] for r in tt if r['fidelity'] == 'delivery'), list(range(16)))
        self.assertEqual({r['state']['main']: r['state_label'] for r in tt if r['state_label']}, {0: 'min', 8: 'mid', 15: 'max'})
        for point in summary['points']:
            if (point['corner'], point['temp_c'], point['vdd_pct']) == ('ss', 80, -5):
                for name in ('H1', 'H2'):                    # one condition with two names in the plan
                    row, = [r for r in f0 if r['corner'] == name and r['state']['main'] == point['code']['main']]
                    self.assertEqual((row['value'], row['supplies']), (point['metrics']['frequency_hz'], {'VDD': 0.95}))
        self.assertEqual({r['corner'] for r in f0} - {'TT', 'H1', 'H2', 'H3'}, {
            'SS_-40C_-5pct', 'SS_-40C_+5pct', 'SS_80C_+5pct', 'FF_-40C_-5pct', 'FF_80C_-5pct', 'FF_80C_+5pct'})
        # a convergence check has its partner at the delivery fidelity: the same key but for the fidelity
        fidelity = R.KEY_COLUMNS.index('fidelity')
        keys = {R.row_key(r) for r in rows}
        for r in rows:
            if r['fidelity'] == 'converge':
                key = list(R.row_key(r))
                key[fidelity] = 'delivery'
                self.assertIn(tuple(key), keys)
        gain = R.select(rows, metric='startup_gain')
        self.assertEqual([(r['test'], r['corner'], r['value'], r['qual']) for r in gain], [('STARTUP_GAIN', 'H1', 3.1, {'read_at': 'hb_frequency'})] * 2)
        start, = R.select(rows, metric='start_osc')
        self.assertEqual((start['corner'], start['state']['main'], start['value'], start['kind']), ('H1', 0, 1.0, 'verdict'))

    def test_the_plan_reads_the_bias_of_the_chain(self):
        root, _summary = self.design()
        accept.write(root)
        plan = PL.read(root / 'accept' / 'plan.json')
        self.assertEqual([read_json(root / 'accept' / 'plan.json')[k] for k in ('code_table', 'bias')], ['../delivery/lut.json', 'bias.json'])
        facts = P.design_facts(accept.Task(root).design)
        record = B.Record.read(plan['bias'], facts)
        rows = {R.object_text(r['state']) for r in R.read(root / 'accept' / 'results.csv')}
        for call in PL.expand(plan, facts, ('extracted',)):
            for point in call['points']:
                bias = record.get(point)
                self.assertIsNotNone(bias, (call['group'], call['condition']))
                self.assertIn(R.object_text(dict(point['state'], bias=bias)), rows)

    def test_a_copy_of_the_task_is_read_where_it_is(self):
        root, _summary = self.design()
        first = accept.write(root)
        copy = self.root / 'elsewhere' / 'task'
        copy.parent.mkdir()
        root.rename(copy)
        second = accept.write(copy)
        self.assertEqual((first['rows'], second['missing']), (second['rows'], []))
        self.assertEqual(accept.artifact_rows(copy)[0]['design_id'], read_json(copy / 'freeze.json')['physical_identity'])
        self.assertNotIn(str(root), (copy / 'accept' / 'results.csv').read_text())

    def test_the_artifacts(self):
        root, _summary = self.design()
        accept.write(root)
        about, rows = accept.artifact_rows(root)
        A.write(root / 'artifacts.json', 'run', 'r1', 'done', rows, about=about, result='pass', tool=('autodesign', '1'))
        self.assertEqual(A.shared.verify(root / 'artifacts.json'), [])
        by = {r['id']: r for r in rows}
        self.assertEqual((by['design_dir']['facts']['bank_style'], by['design_dir']['facts']['capacitor']), ('scaled', 'mom'))
        lut = by['lut']['facts']
        table = [r['f_hz'] for r in read_json(root / 'delivery' / 'lut.json')['rows']]
        self.assertEqual((lut['f_min_hz'], lut['f_max_hz'], lut['f0_hz']), (min(table), max(table), min(table, key=lambda f: abs(f - 9.5e9))))
        self.assertEqual((by['results']['identity']['view'], by['results']['facts']['role'], by['freeze']['facts']['provisional']),
                         ('schematic', 'accept', False))
        made = {r['id']: {s['id'] for s in r['from']} for r in rows}
        self.assertEqual(made['checks'], {'spec', 'design_dir', 'lut', 'freeze', 'plan'})
        self.assertLessEqual({'design_dir', 'lut', 'bias'}, made['plan'])
        # an edited file is found
        (root / 'accept' / 'checks.json').write_text('{}')
        self.assertIn('checks', A.shared.verify(root / 'artifacts.json')[0])

    def test_before_the_freeze_only_the_spec_is_there(self):
        root, _cand, _dir = self.task('early')
        about, rows = accept.artifact_rows(root)
        self.assertEqual((about, [r['kind'] for r in rows]), (None, ['spec']))
        with self.assertRaisesRegex(accept.AcceptError, 'not a frozen task'):
            accept.write(root)

    def test_what_was_not_measured(self):
        root, _summary = self.design()
        shutil.rmtree(root / 'verification' / 'start')             # a task delivered before the start-up test was part of the grid
        self.assertEqual(accept.write(root)['missing'], ['the start-up transient at H1'])
        n = len(self.backend.calls)
        self.assertEqual(accept.measure_missing(root), ['OSC_START at H1, code 0'])
        self.assertEqual([c['test'] for c in self.backend.calls[n:]], ['OSC_START'])
        self.assertEqual((accept.measure_missing(root), accept.write(root)['missing'], accept.started(root)), ([], [], True))
        shutil.rmtree(root / 'verification')
        with self.assertRaisesRegex(accept.AcceptError, 'no point of code 0 at H1'):
            accept.measure_missing(root)

    def test_a_grid_point_without_a_steady_state_is_failed(self):
        behave = self.behave

        def unsteady(test, variables, request, n):
            slow = float(request.get('temperature_c')) == 80 and variables['MAIN_CODE'] == 15
            return 'unsteady' if slow and test == 'OSC_PN' else behave(test, variables, request, n)
        self.backend.behave = unsteady
        root, _summary = self.build()
        accept.write(root)
        row, = [r for r in R.read(root / 'accept' / 'results.csv') if (r['metric'], r['corner'], r['state']['main']) == ('f0', 'H2', 15)]
        self.assertEqual((row['status'], row['failure_class']), ('failed', 'steady_state'))

    def test_a_design_that_does_not_start(self):
        with mock.patch('vco_studio.delivery.accept.measure_start', lambda *a, **k: {'oscillates': False}):
            _root, summary = self.build()
        self.assertEqual([summary['judgement'][k] for k in ('pass',)] + [summary['judgement'][k]['pass'] for k in ('h1', 'band', 'start')],
                         [False, True, True, False])


class Checks(Frozen):
    def test_the_rules_as_numbers(self):
        root, _summary = self.design()
        accept.write(root)
        task, plan = accept.Task(root), read_json(root / 'accept' / 'plan.json')
        by = {c['id']: c for c in accept.checks(task, plan)['checks']}
        self.assertEqual((by['center_frequency']['lo'], by['center_frequency']['hi']), (9.5e9 * 0.85, 9.5e9 * 1.15))
        self.assertEqual((by['tuning_range']['lo'], by['pvt_tuning_range']['lo'], by['pvt_tuning_range']['reduce']), (0.3, 0.3, 'spread_rel'))
        every = [{'main': m} for m in range(16)]
        self.assertEqual([by[k]['select'][0]['states'] for k in ('center_frequency', 'center_frequency_post', 'code_monotonic', 'code_step')],
                         [every, ['min', 'mid', 'max'], every, every])
        self.assertEqual([by[k]['views'] for k in ('pn_1000000', 'pn_1000000_post', 'h1_gain', 'post_pn_10m')],
                         [['schematic'], ['extracted'], ['schematic'], ['extracted']])
        self.assertEqual([s['states'] for s in by['pvt_center_frequency']['select']], [[{'main': 0}], [{'main': 15}]])
        self.assertEqual((by['power_center']['hi'], by['power_center']['select'][0]['states']['nearest']['target']), (0.01, 9.5e9))
        self.assertEqual((by['h1_gain']['lo'], by['h1_start']['lo'], by['code_step']['hi']), (2.5, 1, 5e8))
        self.assertEqual([(by[k]['lo'], by[k]['hi'], by[k]['reduce']) for k in ('converge_frequency', 'converge_power', 'converge_pn')],
                         [(-0.001, 0.001, 'all'), (-0.01, 0.01, 'all'), (-0.5, 0.5, 'all')])
        self.assertEqual({R.object_text(s['states'][0]) for s in by['converge_pn']['select']}, {'{"main":0}'})
        self.assertEqual((by['freeze']['file'], by['freeze']['require']), ('../freeze.json', {'provisional': False}))
        # the center code is one of the convergence checks here: its power is checked there too
        self.assertEqual(by['power_center_converge']['select'][0]['states'], [{'main': 7}])

        task.spec = dict(SPEC, band_mode='cover', power_scope='every_code')
        del task.spec['pn_targets_dbc_hz'], task.spec['max_step_hz']
        by = {c['id']: c for c in accept.checks(task, plan)['checks']}
        self.assertEqual([(by[k]['lo'], by[k]['hi']) for k in ('band_low', 'band_high', 'pvt_band_low', 'pvt_band_high')],
                         [(None, 8e9), (11e9, None), (None, 8e9), (11e9, None)])
        self.assertEqual(by['band_low']['select'][0]['states'], {'extreme': {'metric': 'f0', 'which': 'min'}})
        self.assertEqual(by['power']['select'][0]['states'], every)
        self.assertFalse({'power_center', 'code_step', 'center_frequency', 'pn_1000000'} & set(by))


if __name__ == '__main__':
    unittest.main()
