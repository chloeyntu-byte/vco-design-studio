"""The measurement plan and its run (vco_studio/measure: plan, bias, postnet, execute, command) on a generated design
with the numbers of a fictional circuit: no tool installation and no solver."""
import fixture_env  # noqa: F401
import contextlib
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import measure_fakes as F
from test_layers import ABSENT, child

from vco_studio.kernel import catalog
from vco_studio import measure_cli
from vco_studio.kernel.common import read_json, sha256, write_json
from vco_studio.kernel.generator import generate
from vco_studio.kernel.vendored import artifacts as shared
from vco_studio.measure import bias as B, execute as X, plan as PL, points as P, postnet, results as R, tb

ROOT = Path(__file__).resolve().parents[1]
ENTRY = ABSENT + 'from vco_studio import measure_cli\nsys.exit(measure_cli.main(sys.argv[2:]))\n'
IDENTITY = {'tbgen': {'tool': 'vco-tb-generator', 'version': '9.9.0', 'commit': 'abc', 'root': '/nonexistent/tbgen'},
            'caplab': {'tool': 'tank-scan-lab', 'version': '9.9', 'commit': 'abc', 'root': '/nonexistent/caplab'}}
CONDITIONS = {'TT': {'process': 'tt', 'temp_c': 27, 'vdd_rel': 0}, 'H1': {'process': 'ss', 'temp_c': 80, 'vdd_rel': -0.05},
              'H3': {'process': 'ff', 'temp_c': -40, 'vdd_rel': 0.05}}
PAIR = ('state', 'params', 'process', 'temp_c', 'supplies', 'corner', 'metric', 'qual', 'module', 'unit', 'test')


def group(name='codes', test='OSC_PN', fidelity='delivery', states='all', conditions=('TT',), **more):
    return dict({'id': name, 'test': test, 'fidelity': fidelity, 'states': states, 'conditions': list(conditions)}, **more)


def document(*groups, **more):
    return dict({'schema': PL.SCHEMA, 'id': 'test', 'conditions': copy.deepcopy(CONDITIONS), 'code_table': 'lut.json',
                 'groups': list(groups) or [group()]}, **more)


def corner_models(binding, corner, inventory=None):
    """The model sections of a corner (the demo process has none of its own)."""
    if corner == 'sf':
        return {'corner': corner, 'status': 'unsupported', 'model_includes': [], 'fallbacks': [], 'missing': [{'original': 'tt'}]}
    return {'corner': corner, 'status': 'supported', 'fallbacks': [], 'missing': [],
            'model_includes': [{'path': str(ROOT / 'examples' / 'placeholder.scs'), 'section': corner}]}


def replica(cond, dest):
    """The curve of the bias replica: the slow corner needs more voltage for the same current."""
    shift = {'ss': 0.05, 'ff': -0.04}.get(cond['corner'], 0.0)
    return [(0.01 * k, max(0.0, 0.01 * k - 0.3 - shift) * 1e-3) for k in range(141)]


def pair(row):
    """What the two rows of a comparison share (the pairing key of ic.checks.v1, with test and unit)."""
    return tuple(R.object_text(row[k]) if k in R.OBJECTS else row[k] for k in PAIR)


class Design(unittest.TestCase):
    """hegazi/tail of the demo process: main and aux register, a bias voltage; a code table with aux = 15 - main // 2."""

    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix='measure-plan-'))
        cls.gen = cls.root / 'design'
        generate(catalog.default_project('hegazi', 'tail', 'demo_a'), cls.gen)
        cls.facts = P.design_facts(cls.gen)
        cls.bits = cls.facts['registers']['main']['bits']
        cls.top = 2 ** cls.bits - 1

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix='case-', dir=str(self.root)))
        self.table([(m, 15 - m // 2, 7e9 + 3e8 * m) for m in range(self.top + 1)])
        self.identity = copy.deepcopy(IDENTITY)
        fake = types.SimpleNamespace(to_spec=self.to_spec)
        for target, value in (('vco_studio.measure.tb.base_request', lambda *a, **k: F.request_of(P.design_facts(a[0]))),
                              ('vco_studio.measure.tools.identity', lambda tool: dict(self.identity[tool])),
                              ('vco_studio.measure.tools.module', lambda tool, name=None: fake),
                              ('vco_studio.measure.scan._site_solver', lambda: ('auto', 'auto')),
                              ('vco_studio.measure.scan.design_roles', lambda design: F.ROLES),
                              ('vco_studio.measure.pvtcond.derive_corner', corner_models)):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.backend, self.scanner = F.OscBackend(), F.Scanner()

    @staticmethod
    def to_spec(request, completeness='suite'):
        spec = F.to_spec(request, completeness)
        spec['suite']['tests'] = [t for t in spec['suite']['tests'] if t['name'] != 'BANK_AC_AUX']
        return spec

    def table(self, rows, name='lut.json'):
        write_json(self.dir / name, {'schema': 'vco.lut.v1', 'registers': {'main': self.bits, 'aux': self.facts['registers']['aux']['bits']},
                                     'rows': [dict(zip(('main', 'aux', 'f_hz'), row)) for row in rows]})

    def write(self, *groups, **more):
        write_json(self.dir / 'plan.json', document(*groups, **more))
        return PL.read(self.dir / 'plan.json')

    def package(self, name='post', *, layout=True, nport=True, **more):
        """A post-layout netlist package of the design, as kernel.postpack writes it."""
        folder = self.dir / name
        folder.mkdir()
        graph = read_json(self.gen / 'graph.json')
        ports = [p['name'] for p in graph['ports']]
        lines = ['subckt %s %s' % (graph['name'], ' '.join(ports))]
        files = []
        if nport:
            (folder / 'coil.s2p').write_text('! S\n')
            lines.append('NP (OUTP 0 OUTN 0) nport interp=bbspice file="coil.s2p"')
            files.append({'file': 'coil.s2p', 'sha256': sha256(folder / 'coil.s2p'), 'port_order': ['a', 'b'], 'reference': 'GND'})
        (folder / 'dut.scs').write_text('\n'.join(lines + ['ends ' + graph['name']]) + '\n')

        def models(corner):
            return [{'path': '/fixture/devices.inc', 'section': corner}]
        doc = {'schema': postnet.SCHEMA, 'dut': {'file': 'dut.scs', 'sha256': sha256(folder / 'dut.scs'), 'subckt': graph['name'],
                                                 'ports': ports, 'internal_nets': []},
               'design': {'design_id': self.facts['design_id']}, 'parameters_written': {'wtail': '4u'}, 'em_status': 'current', 'nport': files,
               'models': models('tt'), 'pvt': {'nominal': {'corner': 'tt'}, 'process': {'ss': models('ss')}},
               'corners_missing': {'ff': 'no section for tt_x'}, 'extraction': {'corner': None}}
        if layout:
            doc['layout_id'] = shared.files_hash(shared.listing(folder, ['dut.scs'] + [f['file'] for f in files]))
        doc.update(more)
        write_json(folder / 'post.json', doc)
        return folder

    def run_plan(self, plan, out='out', design=None, **kw):
        kw.setdefault('lock', False)
        kw.setdefault('parallel', 2)
        return X.Run(plan, design or self.gen, self.dir / out, runner=self.backend, scanner=self.scanner, replica=replica, **kw).run()

    def rows(self, out='out', **where):
        return R.select(R.read(self.dir / out / 'results.csv'), **where)

    def manifest(self, out='out'):
        return read_json(self.dir / out / 'results.manifest.json')


class Plan(Design):
    def test_a_bad_plan_names_the_place(self):
        tt = {'process': 'tt', 'temp_c': 27, 'vdd_rel': 0}
        cases = [(dict(document(), schema='x'), r'plan\.schema'), (dict(document(), extra=1), r'plan: unknown field\(s\) extra'),
                 (document(group(test='OSC')), r"groups\[0\] \(codes\)\.test: 'OSC'"), (document(group(fidelity='fine')), r'\.fidelity'),
                 (document(group(), group()), r'groups\[1\]\.id'), (document(group(states=[])), r'\.states'),
                 (document(group(states=['low'])), r"\.states\[0\]: 'low'"), (document(group(states=['min', True])), r'\.states\[1\]'),
                 (document(group(conditions=['H9'])), r"\.conditions\[0\]: 'H9'"), (document(group(views=['layout'])), r'\.views\[0\]'),
                 (document(conditions={}), r'plan\.conditions'), (document(conditions={'TT': {'process': 'tt', 'temp_c': 27}}), r'TT\.vdd_rel'),
                 (document(conditions={'TT': dict(tt, process='typ')}), r'TT\.process'),
                 (document(conditions={'TT': dict(tt, vdd_rel=5)}), r'TT\.vdd_rel'), (document(groups=[]), r'plan\.groups')]
        for doc, message in cases:
            with self.assertRaisesRegex(PL.PlanError, message):
                PL.check(doc)
        with self.assertRaisesRegex(PL.PlanError, 'no file at'):
            self.write(code_table='other.json')

    def test_states_and_the_code_table(self):
        lut = self.dir / 'lut.json'
        table = PL.code_table(lut, self.facts)
        self.assertEqual(table[4]['state'], {'main': 4, 'aux': 13})
        mid = 2 ** (self.bits - 1)
        self.assertEqual(PL.pick(['min', 'mid', 'max', 'f_max', 3, 'f_min'], table, self.facts), [0, mid, self.top, 3])
        self.assertEqual(PL.pick('all', table, self.facts), list(range(self.top + 1)))
        for rows, words, message in (([(0, 1, 7e9), (2, 1, 8e9)], ['max'], r'states\[0\]: main code %d \(max\) is not in' % self.top),
                                     ([(0, 1, 7e9), (2, 1, None)], ['min', 'f_min'], r'states\[1\]: f_min needs')):
            self.table(rows)
            with self.assertRaisesRegex(PL.PlanError, message):
                PL.pick(words, PL.code_table(lut, self.facts), self.facts)
        for rows, message in (([(0, 99, 7e9)], r'rows\[0\]\.aux'), ([(0, 1, 7e9), (0, 2, 7e9)], 'listed twice')):
            self.table(rows)
            with self.assertRaisesRegex(PL.PlanError, message):
                PL.code_table(lut, self.facts)
        self.assertEqual(len(PL.code_table(None, self.facts)), self.top + 1)

    def test_expansion(self):
        plan = self.write(group(), group('h', states=['f_min', 'min'], conditions=['TT', 'H1']), group('post', views=['extracted'], states=['mid']))
        calls = PL.expand(plan, self.facts)
        full = self.top + 1
        self.assertEqual([(c['view'], c['group'], c['condition'], len(c['points'])) for c in calls],
                         [('schematic', 'codes', 'TT', full), ('schematic', 'h', 'TT', 1), ('schematic', 'h', 'H1', 1),
                          ('extracted', 'codes', 'TT', full), ('extracted', 'h', 'TT', 1), ('extracted', 'h', 'H1', 1), ('extracted', 'post', 'TT', 1)])
        point = calls[2]['points'][0]
        self.assertEqual({k: point['state'][k] for k in ('main', 'aux')}, {'main': 0, 'aux': 15})
        self.assertEqual((point['condition']['process'], point['condition']['temp_c'], point['condition']['corner'], point['label'], point['f_hz']),
                         ('ss', 80.0, 'H1', 'min', 7e9))
        self.assertEqual(point['condition']['supplies']['VDD'], round(self.facts['supplies']['VDD'] * 0.95, 6))
        with self.assertRaisesRegex(PL.PlanError, 'is for the design other'):
            PL.expand(dict(plan, design_id='other'), self.facts)

    def test_the_settings_are_those_of_the_delivery_chain(self):
        from vco_studio.delivery import flow
        from vco_studio.measure import flow_records as FR
        for sim in ({'harmonics': 7, 'tstab_ns': 60, 'oversample': 2}, {'harmonics': 25, 'tstab_ns': 90}, {}):
            raised = flow.measurement_settings({'simulation': sim})[0]
            fidelity, analysis = FR.osc_settings(raised)
            self.assertEqual((fidelity, analysis), ('delivery', PL.settings({'simulation': sim}, 'delivery')))
            check = PL.settings(raised, 'converge')['profiles']['converge']
            self.assertEqual(check, {'harmonics': flow.converge_harmonics(analysis['profiles']['delivery']['harmonics']), 'tstab_ns': 120.0})
        self.assertEqual(PL.settings({'simulation': {'harmonics': 21, 'tstab_ns': 60}}, 'design')['profiles']['design'],
                         {'harmonics': 7, 'tstab_ns': 60, 'oversample': 2})

    def test_the_standard_plan(self):
        task = self.dir / 'task'
        (task / 'delivery').mkdir(parents=True)
        os.replace(str(self.dir / 'lut.json'), str(task / 'delivery' / 'lut.json'))
        write_json(task / 'task.json', {'schema': 'vco.task.v2', 'spec': {'temp_c': 27}})
        write_json(task / 'freeze.json', {'schema': 'vco.freeze.v1', 'candidate': 'c1', 'physical_identity': self.facts['design_id'],
                                          'convergence_comparisons': [{'code': {'main': {'bits': 4, 'value': m}}} for m in (10, 0, 10)]})
        doc = PL.standard(task, folder=task)
        self.assertEqual((doc['design_id'], doc['code_table']), (self.facts['design_id'], os.path.join('delivery', 'lut.json')))
        self.assertEqual(doc['conditions']['H1'], {'process': 'ss', 'temp_c': 80, 'vdd_rel': -0.05})
        by = {g['id']: g for g in doc['groups']}
        self.assertEqual((by['codes']['states'], by['converge']['states'], by['converge']['fidelity']), ('all', [0, 10], 'converge'))
        self.assertEqual([(by[k]['states'], by[k]['conditions']) for k in ('band_low', 'band_high', 'h1_gain', 'h1_start')],
                         [(['f_min'], ['H3']), (['f_max'], ['H2']), (['min'], ['H1']), (['min'], ['H1'])])
        write_json(task / 'plan.json', doc)
        self.assertTrue(PL.expand(PL.read(task / 'plan.json'), self.facts))
        (task / 'delivery' / 'lut.json').unlink()
        with self.assertRaisesRegex(PL.PlanError, 'no code table'):
            PL.standard(task)
        (task / 'freeze.json').unlink()
        with self.assertRaisesRegex(PL.PlanError, 'not a frozen task'):
            PL.standard(task)


class Execute(Design):
    def test_the_table_of_a_run(self):
        mid = 2 ** (self.bits - 1)
        plan = self.write(group(states=['min', 'mid', 'max', 3]), group('check', fidelity='converge', states=['min']))
        summary = self.run_plan(plan)
        self.assertEqual(summary['points'], {'measured': 5, 'failed': 0, 'skipped': 0, 'total': 5})
        self.assertEqual(len(self.backend.calls), 5)
        labels = {row['state']['main']: row['state_label'] for row in self.rows(metric='f0', fidelity='delivery', corner='TT')}
        self.assertEqual(labels, {0: 'min', mid: 'mid', self.top: 'max', 3: None})
        self.assertEqual({c['analysis']['profiles'][c['profile']]['harmonics'] for c in self.backend.calls}, {21, 32})
        rows = self.rows()
        self.assertEqual(len({R.row_key(row) for row in rows}), len(rows))
        # the rows of the convergence check pair with those of the delivery fidelity
        check = {pair(row) for row in rows if row['fidelity'] == 'converge'}
        self.assertTrue(check and check <= {pair(row) for row in rows if row['fidelity'] == 'delivery'})
        # asked again: everything from the cache, the same table
        again = self.run_plan(plan)
        self.assertEqual((len(self.backend.calls), again['rows']), (5, len(rows)))
        self.assertEqual({R.row_key(r): r['value'] for r in self.rows()}, {R.row_key(r): r['value'] for r in rows})
        run = self.manifest()
        self.assertEqual((run['run']['plan']['id'], run['run']['views'], run['table']['rows']), ('test', ['schematic'], len(rows)))

    def test_bias_of_a_condition(self):
        self.run_plan(self.write(group('h', 'OSC_HB', states=['min'], conditions=['TT', 'H1'])))
        own = P.normalize({'state': {'main': 0}}, self.facts)['state']['bias']['VDC']
        record = {row['corner']: row for row in read_json(self.dir / 'out' / 'bias.json')['rows']}
        self.assertEqual((record['TT']['bias']['VDC'], record['TT']['source']), (own, 'design'))
        self.assertAlmostEqual(record['H1']['bias']['VDC'], own + 0.05, places=6)
        self.assertEqual(record['H1']['source'], 'mirror')
        self.assertEqual({c['variables']['VDC'] for c in self.backend.calls}, {own, record['H1']['bias']['VDC']})
        self.assertIn(('ss', 80.0), {(c['models'][0].get('section'), c['temperature_c']) for c in self.backend.calls})
        # the design steps form the same value
        from vco_studio.autodesign import pvtdesign
        old = pvtdesign.Mirror(None, self.facts['project'], self.gen, workdir=self.dir / 'm', runner=replica)
        self.assertEqual(old.map(own, 'ss', 80, 0.95 * self.facts['supplies']['VDD']), record['H1']['bias']['VDC'])

    def test_bias_nothing_follows(self):
        with mock.patch.object(B, 'bias_device', lambda graph, binding=None: None):
            self.run_plan(self.write(group('h', 'OSC_HB', states=['min'], conditions=['H1'])))
        own = P.normalize({'state': {'main': 0}}, self.facts)['state']['bias']['VDC']
        row = read_json(self.dir / 'out' / 'bias.json')['rows'][0]
        self.assertEqual((row['bias']['VDC'], row['source'][:6]), (own, 'design'))

    def test_failed_points(self):
        what = {0: 'unsteady', 1: 'small', 2: 'no_osc'}
        self.backend.behave = lambda test, variables, request, n: what.get(int(variables['MAIN_CODE']))
        summary = self.run_plan(self.write(group(states=[0, 1, 2, 3]), group('design', fidelity='design', states=[0])))
        self.assertEqual(summary['points'], {'measured': 2, 'failed': 3, 'skipped': 0, 'total': 5})
        self.assertEqual({(f['main'], f['failure_class']) for f in summary['failed']}, {(0, 'steady_state'), (1, 'no_oscillation'), (2, 'solver_error')})
        for main in (0, 1, 2):
            self.assertEqual({r['status'] for r in self.rows(fidelity='delivery') if r['state']['main'] == main}, {'failed'}, main)
        self.assertEqual([(r['status'], r['flags']) for r in self.rows(fidelity='design', metric='f0')], [('measured', 'warned unsteady')])

    def test_an_implausible_curve_is_measured_again(self):
        self.backend.behave = lambda test, variables, request, n: 'pn_bad'
        self.run_plan(self.write(group(states=[4])))
        self.assertEqual(len(self.backend.calls), 2)
        self.assertEqual([r['status'] for r in self.rows(metric='pn')], ['measured'] * 4)
        with mock.patch.object(X, '_implausible', lambda rows: 9e9):
            self.run_plan(self.write(group(states=[5])), out='o2')
        self.assertEqual({(r['metric'], r['status']) for r in self.rows('o2') if r['metric'] in ('f0', 'pn', 'fom')},
                         {('f0', 'measured'), ('pn', 'failed'), ('fom', 'failed')})

    def test_loop_gain_at_start_up(self):
        self.run_plan(self.write(group('pn', states=['min'], conditions=['H1']), group('gain', PL.GAIN_TEST, states=['min', 'max'], conditions=['H1'])))
        gain = self.rows(metric='startup_gain')
        self.assertEqual(sorted(r['state']['main'] for r in gain), [0, self.top])
        self.assertEqual({(r['qual']['read_at'], r['test'], r['corner'], r['status'], r['value'], r['backend']) for r in gain},
                         {(X.AT_F, PL.GAIN_TEST, 'H1', 'measured', 3.84, 'tsl')})
        # the carrier of the measured point is used; the other one is a supporting HB run and no row of the table
        f0 = {r['state']['main']: r['value'] for r in self.rows(metric='f0', corner='H1')}
        self.assertEqual(list(f0), [0])
        read = self.scanner.calls[0]['hints']['f_eval']
        support = self.manifest()['run']['support']
        self.assertEqual([(s['main'], s['test'], s['f0_hz']) for s in support], [(self.top, 'OSC_HB', read[1])])
        self.assertEqual({r['state']['main']: r['value'] for r in self.rows(metric='f_eval')}, {0: f0[0], self.top: read[1]})
        self.assertFalse(self.rows(test='TANK_SCAN'))

    def test_loop_gain_without_oscillation(self):
        self.backend.behave = lambda test, variables, request, n: 'no_osc' if int(variables['MAIN_CODE']) == 0 else None
        plan = self.write(group('gain', PL.GAIN_TEST, states=['min'], conditions=['H1']))
        self.assertEqual(self.run_plan(plan)['points']['failed'], 0)
        row = self.rows(metric='startup_gain')[0]
        self.assertEqual((row['qual'], row['status']), ({'read_at': X.AT_RES}, 'measured'))
        # the window: the frequency of the code in the table times the shift of the highest code at the condition
        high = next(c for c in self.backend.calls if int(c['variables']['MAIN_CODE']) == self.top)
        f_top = F.osc_numbers(high['variables'], 80.0, high['models'])['f0']
        self.assertAlmostEqual(self.scanner.calls[0]['hints']['frequency']['start'], 7e9 * f_top / (7e9 + 3e8 * self.top) / 6, delta=1.0)
        # a crash is no reading of the design
        self.backend.behave = lambda *a: 'crash'
        self.assertEqual([f['failure_class'] for f in self.run_plan(plan, out='o2')['failed']], ['solver_crash'])

    def test_what_is_refused_before_a_solver_starts(self):
        sf = dict(CONDITIONS, X={'process': 'sf', 'temp_c': 27, 'vdd_rel': 0})
        for plan, message in ((self.write(group('b', 'BIAS_DC', states=['min'])), 'self-biased'),
                              (self.write(group(conditions=['X']), conditions=sf), 'no model sections')):
            with self.assertRaisesRegex((tb.MeasureError, X.ExecuteError), message):
                self.run_plan(plan)
        with self.assertRaisesRegex(X.ExecuteError, '--post'):
            self.run_plan(self.write(), views=('extracted',))
        self.assertFalse(self.backend.calls)

    def test_a_folder_holds_one_design(self):
        plan = self.write(group(states=['min']))
        self.run_plan(plan)
        other = self.dir / 'other'
        generate(catalog.default_project('hegazi', 'top', 'demo_a'), other)
        with self.assertRaisesRegex(X.ExecuteError, 'another design'):
            self.run_plan(plan, design=other)


class PostLayout(Design):
    def test_the_same_plan_before_and_after_layout(self):
        plan = self.write(group(states=['min', 'max']), group('gain', PL.GAIN_TEST, states=['min'], conditions=['H1']),
                          group('start', 'OSC_START', states=['min'], conditions=['H1']), group('z2', 'CM2F_AC', states=['min'], views=['extracted']),
                          group('bank', 'BANK_AC', states=['min'], views=['extracted']))
        folder = self.package()
        summary = self.run_plan(plan, post=folder)
        self.assertEqual((summary['points']['skipped'], summary['points']['failed']), (3, 0))
        layout = read_json(folder / 'post.json')['layout_id']
        post, pre = self.rows(view='extracted'), self.rows(view='schematic')
        self.assertEqual(({r['layout_id'] for r in post}, {r['layout_id'] for r in pre}), ({layout}, {None}))
        self.assertEqual({(r['test'], r['metric'], r['value'], r['failure_class']) for r in post if r['status'] == 'skipped'},
                         {(PL.GAIN_TEST, 'startup_gain', None, None), ('CM2F_AC', 'z2f_passive', None, None), ('BANK_AC', 'bank_c', None, None)})
        self.assertEqual({(r['test'], r['status']) for r in post if r['value'] is not None}, {('OSC_PN', 'measured'), ('OSC_START', 'measured')})
        # apart from view and layout_id the rows pair, the bias included
        mine = {pair(r) for r in post if r['status'] == 'measured'}
        self.assertTrue(mine and mine <= {pair(r) for r in pre})
        run = self.manifest()['run']['post']
        self.assertEqual((run['parasitic_corner']['name'], run['parameters_written'], run['layout_id']), ('not stated', {'wtail': '4u'}, layout))
        self.assertTrue(any('wtail=4u' in text for text in summary['warnings']))
        pre_gain = next(r for r in pre if r['metric'] == 'startup_gain')
        self.assertEqual(next(r for r in post if r['metric'] == 'startup_gain')['state'], pre_gain['state'])
        # the design again in the same folder: the rows of the layout stay
        self.run_plan(plan)
        self.assertEqual(len(self.rows(view='extracted')), len(post))
        self.assertEqual(self.manifest()['run']['post']['layout_id'], layout)

    def test_the_request_of_a_package(self):
        package = postnet.load(self.package(), self.facts)
        request = dict(F.request_of(self.facts), netlist={'generated_dir': str(self.gen), 'file': 'circuit.scs', 'subckt': 'X'},
                       structure={'family': 'f', 'cm_modes': [{'name': 'cm'}], 'core': [1], 'banks': [1], 'bias': {'scheme': 's', 'replica': {}}},
                       initial_conditions={'OUTP': 'VDD', 'DUT.TAP': 'VDD'})
        out = postnet.restate(request, package)
        self.assertEqual(out['netlist'], {'generated_dir': str(self.gen), 'file': package['dut'], 'subckt': package['subckt']})
        self.assertEqual(out['models'], [{'path': '/fixture/devices.inc', 'section': 'tt'}])
        self.assertEqual(out['structure'], {'family': 'f', 'cm_modes': [], 'two_f': {'sweep_register': None}, 'bias': {'scheme': 's'}})
        self.assertEqual(out['initial_conditions'], {'OUTP': 'VDD'})
        with self.assertRaisesRegex(postnet.PostError, 'start-up kick'):
            postnet.restate(dict(request, initial_conditions={'DUT.TAP': 'VDD'}), package)

    def test_a_package_that_does_not_fit_is_refused(self):
        def ports(folder):
            doc = read_json(folder / 'post.json')
            write_json(folder / 'post.json', dict(doc, dut=dict(doc['dut'], ports=['A'])))
        cases = [('a', {'design': {'design_id': 'other'}}, None, 'another design'),
                 ('b', {}, lambda f: (f / 'coil.s2p').unlink(), 'missing: .*coil.s2p'),
                 ('c', {}, lambda f: (f / 'coil.s2p').write_text('! T\n'), r'coil\.s2p is not the file'),
                 ('d', {}, ports, 'ports of the post-layout'),
                 ('e', {'layout_id': 'sha256:' + '0' * 64}, None, 'the package was changed'), ('f', {'schema': 'x'}, None, 'schema'),
                 ('g', {}, lambda f: (f / 'post.json').unlink(), 'post.json is missing')]
        plan = self.write(group(states=['min']))
        for name, more, change, message in cases:
            folder = self.package(name, **more)
            if change:
                change(folder)
            with self.assertRaisesRegex(postnet.PostError, message):
                self.run_plan(plan, post=folder)
        with self.assertRaisesRegex(postnet.PostError, 'process corner ff .no section for tt_x'):
            self.run_plan(self.write(group(states=['min'], conditions=['H3'])), post=self.package('h'))
        self.identity['tbgen']['version'] = '1.5.8'
        with self.assertRaisesRegex(tb.MeasureError, '1.5.9 or newer'):
            self.run_plan(self.write(group(states=['min'])), post=self.package('i'))
        self.assertFalse(self.backend.calls)

    def test_a_package_without_layout_id(self):
        plan = self.write(group(states=['min'], views=['extracted']))
        self.run_plan(plan, post=self.package(layout=False))
        self.assertEqual({r['layout_id'] for r in self.rows()}, {None})
        self.assertEqual(self.manifest()['run']['post']['layout_id'], 'unknown')
        with self.assertRaisesRegex(X.ExecuteError, 'another post-layout netlist'):
            self.run_plan(plan, post=self.package('p2', layout=False, nport=False))

    def test_the_key_follows_the_files(self):
        def key(post=None):
            return tb.plan(self.gen, 'OSC_HB', [{}], out_dir=self.dir / 'k', post=post)[0]['key']
        keys = {key(self.package(name, **more)) for name, more in (('a', {}), ('b', {}), ('c', {'nport': False}), ('d', {'em_status': 'stale'}))}
        self.assertEqual(len(keys), 3)                      # a and b are the same package in two folders
        folder = self.package('e')
        (folder / 'coil.s2p').write_text('! other\n')
        doc = read_json(folder / 'post.json')
        doc['nport'][0]['sha256'] = sha256(folder / 'coil.s2p')
        doc.pop('layout_id')
        write_json(folder / 'post.json', doc)
        self.assertEqual(len(keys | {key(folder), key()}), 5)

    def test_the_bias_comes_from_the_run_on_the_design(self):
        plan = self.write(group('start', 'OSC_START', states=['min'], conditions=['H1']))
        folder = self.package()
        with self.assertRaisesRegex(B.BiasError, 'no bias value for H1 .*--bias'):
            self.run_plan(plan, post=folder, views=('extracted',))
        self.assertFalse(self.backend.calls)
        self.run_plan(plan, out='pre')
        pre = self.dir / 'pre' / 'bias.json'
        self.run_plan(plan, out='post', post=folder, views=('extracted',), bias_file=pre)
        self.assertEqual(self.backend.calls[0]['variables'], self.backend.calls[1]['variables'])
        self.assertEqual(read_json(self.dir / 'post' / 'bias.json')['rows'], read_json(pre)['rows'])
        self.assertEqual({R.object_text(r['state']) for r in self.rows('post')}, {R.object_text(r['state']) for r in self.rows('pre')})
        write_json(self.dir / 'x.json', dict(read_json(pre), design_id='other'))
        with self.assertRaisesRegex(B.BiasError, 'another design'):
            self.run_plan(plan, out='p3', post=folder, views=('extracted',), bias_file=self.dir / 'x.json')

    def test_a_stored_point_is_read_back(self):
        out = tb.run_tests(self.gen, 'OSC_HB', [{}], out_dir=self.dir / 'k', post=self.package('q'), runner=self.backend, lock=False)
        back = tb.load_point(out['points'][0]['run_dir'], self.gen)
        self.assertEqual([(r['metric'], r['view'], r['layout_id'], r['value']) for r in back['rows']],
                         [(r['metric'], r['view'], r['layout_id'], r['value']) for r in out['rows']])


class Command(Design):
    def call(self, *argv):
        """(exit code, standard output as JSON or text, the last line of standard error)."""
        out, err = io.StringIO(), io.StringIO()
        make = X.Run

        def fake(*a, **k):
            return make(*a, runner=self.backend, scanner=self.scanner, replica=replica, lock=False, **k)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.object(X, 'Run', fake):
            code = measure_cli.main([str(a) for a in argv])
        text = out.getvalue()
        return code, json.loads(text) if text[:1] == '{' else text, (err.getvalue().strip().splitlines() or [''])[-1]

    def run_command(self, *more, out='out'):
        return self.call('run', '--plan', self.dir / 'plan.json', '--design', self.gen, '--out', self.dir / out, *more)

    def test_a_run_and_its_artifacts(self):
        self.write(group(states=['min', 'max']), group('gain', PL.GAIN_TEST, states=['min'], conditions=['H1']))
        folder = self.package()
        code, out, _err = self.run_command('--post', folder)
        self.assertEqual((code, out['status'], out['points']['total']), (0, 'done', 6))
        status = read_json(self.dir / 'out' / 'status.json')
        self.assertEqual((status['tool'], status['command'], status['state'], status['exit_code']), ('measure', 'measure run', 'done', 0))
        self.assertEqual({s['state'] for s in status['stages']}, {'done'})
        self.assertEqual(shared.verify(self.dir / 'out' / 'artifacts.json'), [])
        doc = read_json(self.dir / 'out' / 'artifacts.json')
        self.assertEqual((doc['tool']['name'], doc['state'], doc['design']['design_id']), ('measure', 'done', self.facts['design_id']))
        rows = {row['id']: row for row in doc['artifacts']}
        self.assertEqual(rows['results']['identity'], {'design_id': self.facts['design_id'], 'layout_id': read_json(folder / 'post.json')['layout_id']})
        self.assertEqual([s['kind'] for s in rows['results']['from']], ['design_dir', 'plan', 'lut', 'post_netlist', 'config'])

    def test_a_plan_that_brings_its_bias(self):
        """After layout: only the post-layout netlist is measured, with the values of the record."""
        groups = group(states=['min']), group('start', 'OSC_START', states=['min'], conditions=['H1'])
        self.write(*groups)
        self.assertEqual(self.run_command(out='pre')[0], 0)
        record = read_json(self.dir / 'pre' / 'bias.json')
        self.write(*groups, bias='pre/bias.json')
        folder, n = self.package(), len(self.backend.calls)
        code, out, err = self.run_command('--post', folder, out='post')
        self.assertEqual((code, out['points']['total'], len(self.backend.calls) - n), (0, 2, 2), err)
        self.assertEqual({r['view'] for r in self.rows('post')}, {'extracted'})
        self.assertEqual(read_json(self.dir / 'post' / 'bias.json')['rows'], record['rows'])
        rows = {row['id']: row for row in read_json(self.dir / 'post' / 'artifacts.json')['artifacts']}
        self.assertEqual([s['hash'] for s in rows['results']['from'] if s['kind'] == 'config'][0], shared.file_hash(self.dir / 'pre' / 'bias.json'))
        # asked for otherwise, the plan's record does not decide
        self.assertEqual(self.run_command('--post', folder, '--view', 'both', out='both')[1]['points']['total'], 4)
        self.assertEqual(self.run_command(out='design')[1]['points']['total'], 2)
        # a record without the value, a missing one
        write_json(self.dir / 'pre' / 'bias.json', dict(record, rows=[]))
        code, _out, err = self.run_command('--post', folder, out='p2')
        self.assertEqual((code, 'no bias value for H1' in err), (2, True))
        with self.assertRaisesRegex(PL.PlanError, r'plan.json.bias: no file at'):
            self.write(*groups, bias='gone.json')

    def test_exit_codes(self):
        self.write(group(states=['min']))
        self.backend.behave = lambda *a: 'no_osc'
        code, out, _err = self.run_command()
        self.assertEqual((code, out['points']['failed']), (1, 1))
        status = read_json(self.dir / 'out' / 'status.json')
        self.assertEqual((status['state'], status['exit_code'], status['last_failure']['kind']), ('failed', 1, 'measurement'))
        self.assertEqual(read_json(self.dir / 'out' / 'artifacts.json')['state'], 'failed')
        self.backend.behave = lambda *a: 'crash'
        self.assertEqual(self.run_command(out='o2')[0], 1)
        self.assertEqual(read_json(self.dir / 'o2' / 'status.json')['last_failure']['kind'], 'retryable')
        self.assertEqual((self.run_command('--view', 'extracted')[0], self.run_command('--post', self.dir)[0]), (2, 2))
        self.identity['tbgen']['version'] = '1.5.0'
        code, _out, err = self.run_command(out='o3')
        self.assertEqual((code, json.loads(err)['exit_code'], read_json(self.dir / 'o3' / 'status.json')['exit_code']), (2, 2, 2))
        (self.dir / 'plan.json').write_text('{}')
        self.assertEqual(self.run_command(out='o4')[0], 2)

    def test_cancel_and_resume(self):
        self.write(group(states=['min', 'mid', 'max']))

        def behave(test, variables, request, n):
            if n == 1:
                raise KeyboardInterrupt('SIGTERM')
        self.backend.behave = behave
        self.assertEqual(self.run_command('--parallel', '1')[0], 3)
        self.assertEqual([read_json(self.dir / 'out' / name)['state'] for name in ('status.json', 'artifacts.json')], ['cancelled', 'cancelled'])
        self.backend.behave = None
        self.assertEqual(self.run_command('--parallel', '1')[0], 0)
        codes = [int(c['variables']['MAIN_CODE']) for c in self.backend.calls]
        self.assertEqual((codes.count(0), codes.count(2 ** (self.bits - 1))), (1, 2))      # the finished point is not run again
        self.assertEqual(read_json(self.dir / 'out' / 'status.json')['state'], 'done')

    def test_dry_run_and_plan(self):
        self.write(group(states=['min']))
        code, out, _err = self.run_command('--dry-run')
        self.assertEqual((code, out['calls'][0]['codes']), (0, [0]))
        self.assertFalse((self.dir / 'out').exists() or self.backend.calls)
        self.assertEqual(self.call('plan', '--task', self.dir)[0], 2)


class Entry(unittest.TestCase):
    def test_describe(self):
        env = dict(os.environ)
        env.setdefault('VCO_STUDIO_PYTHON', sys.executable)
        outs = [subprocess.run(argv, cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=120) for argv in (
            ['./measure', 'describe', '--json'], ['./launch', 'measure', 'describe', '--json'],
            [sys.executable, '-B', '-m', 'vco_studio.measure', 'describe'])]
        self.assertEqual([o.returncode for o in outs], [0, 0, 0], outs[0].stderr)
        self.assertTrue(outs[0].stdout == outs[1].stdout == outs[2].stdout)
        d = json.loads(outs[0].stdout)
        self.assertEqual((d['tool'], d['contract'], d['contract_revision']), ('measure', 'vco.tool.contract.v1.6', '1.6'))
        self.assertIn('## ' + d['version'], (ROOT / 'vco_studio' / 'measure' / 'CHANGELOG.md').read_text(encoding='utf-8'))
        known = set(shared.registry()['tools'])
        for name, row in d['commands'].items():
            for key, where, who in (('consumes', 'arg', 'from'), ('produces', 'path', 'to')):
                for x in row[key]:
                    self.assertTrue(x[where] and x['schema'] and x[who] and set(x[who]) <= known, (name, x))

    def test_the_scripts_choose_python_the_same_way(self):
        def body(name, script):
            return [x.replace(script, 'RUN') for x in (ROOT / name).read_text().splitlines()[2:]]
        self.assertEqual(body('measure', 'run_measure.py'), body('launch', 'run.py'))

    def test_with_the_kernel_and_the_measure_layer_only(self):
        gone = 'studio,autodesign,delivery'
        for argv in (('describe', '--json'), ('--version',), ('--help',)):
            out = child(ENTRY, *argv, gone=gone)
            self.assertEqual(out.returncode, 0, (argv, out.stderr[-2000:]))
        out = child(ENTRY, 'describe', '--json', gone=gone)
        self.assertFalse(json.loads(out.stdout)['capabilities']['request_builder'])
        out = child(ENTRY, 'check', gone=gone)
        self.assertEqual((out.returncode, json.loads(out.stdout)['ready']), (2, False))


if __name__ == '__main__':
    unittest.main()
