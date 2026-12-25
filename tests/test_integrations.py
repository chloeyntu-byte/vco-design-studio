"""Real installed-tool contract tests; analytic inputs are explicitly fixtures."""
import fixture_env  # noqa: F401 - test bindings, no user site
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

from vco_studio.kernel import exttools, static_z, toolrun
from vco_studio.studio import integrations as api
from vco_studio.kernel.common import ROOT, electrical_hash


class RealToolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.generated = self.root / 'generated'
        self.generated.mkdir()
        self.graph = {'schema': 'vco.graph.v1', 'name': 'fixture', 'parameters': {'c': 1e-12, 'vdd': 1.0},
                      'registers': [], 'instances': [
            {'name': 'L1', 'role': 'ind', 'nodes': {'p': 'P', 'n': 'N'}, 'parameters': {'l': 1e-9}},
            {'name': 'C1', 'role': 'cap', 'nodes': {'p': 'P', 'n': 'N'}, 'parameters': {'c': 1e-12}},
            {'name': 'R1', 'role': 'res', 'nodes': {'p': 'P', 'n': 'N'}, 'parameters': {'r': 1000.0}}]}
        self.hash = electrical_hash(self.graph)
        for name, value in [('graph', self.graph), ('project', {'parameters': {'c': 1e-12}}), ('manifest', {'graph_hash': self.hash})]:
            (self.generated / (name + '.json')).write_text(json.dumps(value))

    def tearDown(self):
        self.temp.cleanup()

    def test_port_impedance_of_a_parallel_rlc(self):
        receipt = api.z11_analyze(self.generated, self.root / 'z11', ['P', 'N'], [1e9, 3e9, 8e9])
        self.assertTrue(Path(receipt['network']).is_file())
        for row in receipt['rows']:
            omega = 2 * math.pi * row['frequency_Hz']
            expected = 1 / (1 / 1000 + 1j * (omega * 1e-12 - 1 / (omega * 1e-9)))
            self.assertAlmostEqual(row['Z_real_ohm'], expected.real, places=8)
            self.assertAlmostEqual(row['Z_imag_ohm'], expected.imag, places=8)
        self.assertFalse(receipt['qualified'])
        self.assertEqual(receipt['ignored_component_count'], 0)

    def test_port_impedance_of_coupled_windings(self):
        import numpy as np
        f = np.array([1e9, 2e9])
        w = 2 * np.pi * f

        def coil(name, p, n):
            return {'id': name, 'kind': 'L', 'value': 1000., 'q': 'inf', 'nodes': {'p': p, 'n': n}}

        def k(name, a, b, value):
            return {'id': name, 'kind': 'K', 'value': value, 'l1': a, 'l2': b, 'q': 'inf', 'nodes': {}}

        def res(name, value, p, n):
            return {'id': name, 'kind': 'R', 'value': value, 'q': 'inf', 'nodes': {'p': p, 'n': n}}
        series = [coil('L1', 'P', 'M'), coil('L2', 'M', 'N')]
        for value, total in ((-.3, 1.4e-9), (.3, 2.6e-9)):
            z, ignored = static_z.solve(series + [k('K12', 'L1', 'L2', value)], ('P', 'N'), f)
            np.testing.assert_allclose(z, 1j * w * total, rtol=1e-12)
            self.assertEqual(ignored, 0)
        # a secondary that no net connects to the port is seen through the coupling; an unrelated part is left out
        parts = [coil('L1', 'P', 'N'), coil('L2', 'A', 'B'), k('K12', 'L1', 'L2', .5), res('R2', 50., 'A', 'B'), res('R9', 1., 'X', 'Y')]
        z, ignored = static_z.solve(parts, ('P', 'N'), f)
        np.testing.assert_allclose(z, 1j * w * 1e-9 + (w * .5e-9) ** 2 / (50 + 1j * w * 1e-9), rtol=1e-12)
        self.assertEqual(ignored, 1)
        with self.assertRaisesRegex(ValueError, 'semidefinite'):
            static_z.solve(series + [coil('L3', 'P', 'N'), k('K12', 'L1', 'L2', -.9), k('K13', 'L1', 'L3', -.9),
                                     k('K23', 'L2', 'L3', -.9)], ('P', 'N'), f)
        with self.assertRaisesRegex(ValueError, 'No passive path'):
            static_z.solve(parts, ('A', 'X'), f)

    @unittest.skipUnless(exttools.TOOL_ROOTS['z11'].is_dir(), 'Optional external z11 tool not configured')
    def test_z11_signed_coupling_dot_equivalence_and_psd(self):
        import copy
        import numpy as np
        graph = copy.deepcopy(self.graph)
        graph['instances'] = [
            {'name': 'L1', 'role': 'ind', 'nodes': {'p': 'P', 'n': 'MID'}, 'parameters': {'l': 1e-9}},
            {'name': 'L2', 'role': 'ind', 'nodes': {'p': 'MID', 'n': 'N'}, 'parameters': {'l': 1e-9}},
            {'name': 'K12', 'role': 'mutual', 'nodes': {'l1': 'L1', 'l2': 'L2'}, 'parameters': {'k': -.3}}]
        data = {'graph': graph, 'graph_hash': electrical_hash(graph)}
        parts, _ = static_z.passives(data, ['P', 'N'])
        document = static_z.document(parts, ['P', 'N'])
        model = exttools.module('z11', 'network_model_v2')
        frequencies = np.array([1., 2.])
        negative, _ = model.solve(document, frequencies)
        np.testing.assert_allclose(static_z.solve(parts, ['P', 'N'], frequencies * 1e9)[0], negative, rtol=1e-12)
        expected = 1j * 2 * np.pi * frequencies * 1e9 * 1.4e-9
        np.testing.assert_allclose(negative, expected, rtol=1e-12)
        dotted = copy.deepcopy(document)
        next(p for p in dotted['parts'] if p['kind'] == 'K')['value'] = .3
        next(p for p in dotted['parts'] if p['id'] == 'L2')['dot'] = 1
        np.testing.assert_allclose(model.solve(dotted, frequencies)[0], negative, rtol=1e-12)
        positive = copy.deepcopy(dotted)
        next(p for p in positive['parts'] if p['id'] == 'L2')['dot'] = 0
        np.testing.assert_allclose(model.solve(positive, frequencies)[0], 1j * 2 * np.pi * frequencies * 1e9 * 2.6e-9, rtol=1e-12)
        invalid = copy.deepcopy(document)
        invalid['parts'].append({'id': 'L3', 'kind': 'L', 'value': 1000, 'q': 'inf', 'x': 1900, 'y': 100, 'rotation': 0})
        next(p for p in invalid['parts'] if p['kind'] == 'K')['value'] = -.9
        for name, other in [('K13', 'L1'), ('K23', 'L2')]:
            invalid['parts'].append({'id': name, 'kind': 'K', 'value': -.9, 'l1': other, 'l2': 'L3', 'x': 0, 'y': 0, 'rotation': 0})
        with self.assertRaisesRegex(ValueError, '非正半定'):
            model.validate(invalid)

    @unittest.skipUnless(exttools.TOOL_ROOTS['z11'].is_dir(), 'Optional external z11 tool not configured')
    def test_z11_actual_gui_and_optimizer_accept_negative_k(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        import numpy as np
        studio = exttools.module('z11', 'studio_v2')
        optimizer = exttools.module('z11', 'optimizer')
        document = {'parts': [
            {'id': 'L1', 'kind': 'L', 'value': 1000., 'q': 30, 'dot': 0, 'x': 100, 'y': 100, 'rotation': 0},
            {'id': 'L2', 'kind': 'L', 'value': 1000., 'q': 30, 'dot': 0, 'x': 300, 'y': 100, 'rotation': 0},
            {'id': 'K12', 'kind': 'K', 'value': .3, 'l1': 'L1', 'l2': 'L2', 'x': 0, 'y': 0, 'rotation': 0},
            {'id': 'PORT1', 'kind': 'P', 'value': 0, 'q': 0, 'x': 500, 'y': 100, 'rotation': 0}], 'wires': []}
        def var(value):
            return SimpleNamespace(get=lambda: value)
        fake = SimpleNamespace(document=document, selection={'K12'}, value_var=var('-.4'),
                               q_var=var('0'), l1_var=var('L1'), l2_var=var('L2'),
                               _changed=lambda: None, _refresh_parameter_choices=lambda: None,
                               _update_inspector=lambda: None, redraw=lambda: None)
        with patch.object(studio.messagebox, 'showerror') as error:
            studio.Studio.apply_properties(fake)
            error.assert_not_called()
        self.assertEqual(document['parts'][2]['value'], -.4)
        settings = [{'enabled': True, 'parameter': 'K12.value', 'group': '独立',
                     'start': '-.6', 'stop': '.2', 'count': '5', 'scale': 'linear'}]
        fake._sweep_settings = lambda: settings
        curves = studio.Studio._sweep_curves(fake)
        self.assertEqual(len(curves), 5)
        self.assertAlmostEqual(curves[0]['K12.value'], -.6)
        settings[0]['scale'] = 'log'
        with self.assertRaisesRegex(ValueError, '对数'):
            studio.Studio._sweep_curves(fake)
        config = studio.default_optimization_settings()
        config.update(mode='peak', target='magnitude')
        config['variables'] = [{'parameter': 'K12.value', 'low': -.8, 'high': .5}]
        normalized = optimizer.validate_settings(document, np.array([1., 2., 3.]), config)
        self.assertEqual(normalized['variables'][0]['low'], -.8)
        config['variables'][0]['low'] = -1
        with self.assertRaisesRegex(ValueError, '范围'):
            optimizer.validate_settings(document, np.array([1., 2., 3.]), config)

    @unittest.skipUnless(exttools.TOOL_ROOTS['caplab'].is_dir(), 'Optional external caplab tool not configured')
    def test_caplab_real_matrix_postprocessor_and_workbook(self):
        samples = []
        for f, b in [(1e9, -.01), (2e9, .01)]:
            y = complex(.001, b)
            row = {'point': 0, 'frequency_Hz': f}
            for pair, value in [('11', y), ('12', -y), ('21', -y), ('22', y)]:
                row['Y' + pair + '_G_S'], row['Y' + pair + '_B_S'] = value.real, value.imag
            samples.append(row)
        receipt = api.caplab_analyze(self.generated, samples, self.root / 'caplab', ['P', 'N'],
                                    {'source_graph_hash': self.hash, 'port': ['P', 'N'], 'kind': 'analytic_fixture'})
        self.assertAlmostEqual(receipt['resonances']['0']['frequency_Hz'], 1.5e9)
        self.assertTrue(receipt['resonances']['0']['estimated'])
        workbook = exttools.module('caplab', 'caplab.workbook')
        book = workbook.workbook(json.loads(Path(receipt['workbook']).read_text()))
        self.assertEqual(len(workbook.cached_rows(book['pages'][0]['result'])), 2)
        self.assertEqual(receipt['workbook_scope']['kind'], 'static_passive_projection')
        self.assertEqual(receipt['measurement_scope']['kind'], 'analytic_fixture')
        self.assertFalse(receipt['measurement_scope']['derived_from_workbook_projection'])
        self.assertTrue(receipt['launch_action']['explicit_project'])
        self.assertIn('--runtime', receipt['launch_action']['argv'])

    def test_refuse_changed_source_and_output_overwrite(self):
        spec = api.action_spec('z11', self.generated, self.root / 'out', port=['P', 'N'], frequencies_hz=[1e9])
        self.graph['instances'][0]['parameters']['l'] = 2e-9
        (self.generated / 'graph.json').write_text(json.dumps(self.graph))
        with self.assertRaises(ValueError):
            api.execute_action(spec)

    def _optimizer_fixture(self):
        from vco_studio.kernel.catalog import default_project
        from vco_studio.kernel.generator import generate
        directory = self.root / 'real-generated'
        generate(default_project('class_b', 'nmos'), directory)
        return directory, [{'parameter_id': 'L_scale', 'minimum': .9, 'maximum': 1.1}]

    @unittest.skipUnless(exttools.TOOL_ROOTS['optimizer'].is_dir(), 'Optional external optimizer tool not configured')
    def test_optimizer_actual_failed_evaluator_never_becomes_feasible(self):
        import subprocess
        directory, variables = self._optimizer_fixture()
        def failed_evaluator(project, candidate_dir):
            failed = subprocess.run(['/bin/false'], check=False)
            return {'status': 'failed', 'feasible': False, 'total_violation': 0,
                    'evidence': {'kind': 'intentional_external_failure_fixture', 'returncode': failed.returncode}}
        receipt = api.optimize(directory, variables, failed_evaluator, self.root / 'failed-optimizer', budget=2, batch_size=1)
        self.assertEqual(receipt['status'], 'failed')
        self.assertIsNone(receipt['best'])
        self.assertIsNone(receipt['best_unqualified'])
        self.assertEqual(receipt['failed_evaluations'], 2)
        self.assertEqual(receipt['completed_evaluations'], 0)
        history = json.loads(Path(receipt['history']).read_text())
        self.assertTrue(all(row['evaluation_class'] == 'evaluation_failure' and not row['metrics']['feasible'] for row in history))
        self.assertTrue(all(row['metrics']['merit'] is None and row['evidence']['returncode'] != 0 for row in history))

    @unittest.skipUnless(exttools.TOOL_ROOTS['optimizer'].is_dir(), 'Optional external optimizer tool not configured')
    def test_optimizer_constraint_failure_is_evaluated_but_not_adoptable(self):
        directory, variables = self._optimizer_fixture()
        def evaluator(project, candidate_dir):
            return {'status': 'completed', 'feasible': False, 'total_violation': 2,
                    'merit': 10, 'objectives': [10], 'violations': ['frequency outside target']}
        receipt = api.optimize(directory, variables, evaluator, self.root / 'infeasible-optimizer', budget=2, batch_size=1)
        self.assertEqual(receipt['status'], 'completed')
        self.assertIsNone(receipt['best'])
        self.assertEqual(receipt['best_unqualified']['evaluation_class'], 'constraint_failure')
        self.assertEqual(receipt['completed_evaluations'], 2)
        self.assertEqual(receipt['feasible_evaluations'], 0)

    @unittest.skipUnless(exttools.TOOL_ROOTS['optimizer'].is_dir(), 'Optional external optimizer tool not configured')
    def test_optimizer_missing_feasibility_contract_rejected(self):
        directory, variables = self._optimizer_fixture()
        with self.assertRaisesRegex(ValueError, 'explicitly provide'):
            api.optimize(directory, variables, lambda project, path: {'merit': 0},
                         self.root / 'malformed-optimizer', budget=1, batch_size=1)

    def test_optimizer_requires_explicit_evaluator(self):
        with self.assertRaisesRegex(ValueError, 'explicit project evaluator'):
            api.optimize(self.generated, [{'parameter_id': 'c', 'minimum': .1e-12, 'maximum': 2e-12}], None, self.root / 'optimizer')
        self.assertFalse((self.root / 'optimizer').exists())

    def test_matrix_graph_identity_required(self):
        with self.assertRaisesRegex(ValueError, 'provenance'):
            api.caplab_analyze(self.generated, [], self.root / 'bad', ['P', 'N'], {'kind': 'native_ac'})


OPTIMIZER = """
ALGORITHMS = ('random',)
class PopulationGenerator:
    def __init__(self, variables, algorithm, seed, parameters):
        self.variables, self.told = variables, 0
        print('a tool may print')
    def ask(self, count):
        return [{v['parameter_id']: v['minimum'] + .01 * (self.told + i) for v in self.variables} for i in range(count)]
    def tell(self, rows):
        self.told += len(rows)
"""


class ToolProcess(unittest.TestCase):
    """The external tools run in a process of their own; a stand-in tool in a temporary folder."""

    def setUp(self):
        from vco_studio.kernel import site
        from vco_studio.kernel.catalog import default_project
        from vco_studio.kernel.generator import generate
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        package = self.root / 'tools' / 'circuit_optimizer'
        package.mkdir(parents=True)
        (package / '__init__.py').write_text("__version__ = '9.9'\n")
        (package / 'optimizers.py').write_text(OPTIMIZER)
        for name in ('metrics', 'engineering'):
            (package / (name + '.py')).write_text('')
        profile = self.root / 'site.json'
        profile.write_text(json.dumps({'tools': {'optimizer': str(self.root / 'tools')}}))
        patch = mock.patch.dict(os.environ, VCO_SITE=str(profile))
        patch.start()
        self.addCleanup(site.reset_cache)
        self.addCleanup(patch.stop)
        site.reset_cache()
        self.generated = self.root / 'generated'
        generate(default_project('class_b', 'nmos'), self.generated)

    def optimize(self, evaluate, name, **options):
        return api.optimize(self.generated, [{'parameter_id': 'L_scale', 'minimum': .9, 'maximum': 1.1}], evaluate,
                            self.root / name, **dict({'algorithm': 'random'}, **options))

    def test_the_optimizer_keeps_its_state_between_batches(self):
        seen = []

        def evaluate(project, folder):
            seen.append(round(project['parameters']['L_scale'], 4))
            return {'status': 'completed', 'feasible': True, 'total_violation': 0, 'merit': seen[-1], 'objectives': [seen[-1]]}
        receipt = self.optimize(evaluate, 'run', budget=4, batch_size=2)
        self.assertEqual(seen, [.9, .91, .92, .93])
        self.assertEqual((receipt['status'], receipt['engine_version'], receipt['best']['values']['L_scale']), ('completed', '9.9', .9))
        self.assertEqual(receipt['sources'][0]['module'], 'circuit_optimizer.optimizers')
        self.assertNotIn('circuit_optimizer', sys.modules)
        self.assertIn('a tool may print', (self.root / 'run' / toolrun.LOG).read_text())

    def test_errors_of_the_tool_reach_the_caller(self):
        with self.assertRaisesRegex(ValueError, 'Unsupported'):
            self.optimize(lambda *a: {}, 'bad', algorithm='nsga2')
        self.assertEqual(json.loads((self.root / 'bad' / 'receipt.json').read_text())['status'], 'failed')
        with self.assertRaisesRegex(exttools.ToolMissing, 'tools.caplab'):          # the tool is not configured here
            api.export_caplab(self.generated, self.root / 'cap', ['OUTP', 'OUTN'])
        self.assertFalse((self.root / 'cap').exists())

    def test_an_action_file_runs_by_hand_and_checks_its_input(self):
        output = self.root / 'hand'
        output.mkdir()
        spec = api.action_spec('caplab', self.generated, output, port=['OUTP', 'OUTN'])
        (output / 'action.json').write_text(json.dumps(dict(spec, source_graph_hash='0')))
        done = subprocess.run([sys.executable, '-m', 'vco_studio.kernel.toolrun', str(output / 'action.json')],
                              cwd=str(ROOT), stderr=subprocess.DEVNULL)
        self.assertEqual(done.returncode, 1)
        self.assertIn('changed after', json.loads((output / 'result.json').read_text())['error']['message'])

    def launch(self, *args):
        return subprocess.run([sys.executable, str(ROOT / 'run.py'), *map(str, args)], text=True,
                              capture_output=True)

    def test_a_missing_tool_is_refused_before_anything_is_written(self):
        project = self.root / 'project.json'
        project.write_text((self.generated / 'project.json').read_text())
        for args, key in ((('caplab-export', self.generated), 'tools.caplab'),
                          (('bank-ac', self.generated, '--codes', '0', '--freq-ghz', '5,10'), 'tools.caplab'),
                          (('isf', '--project', project), 'tools.isf')):
            output = self.root / ('missing-' + args[0])
            done = self.launch(*args, '--output', output)
            error = json.loads(done.stderr.strip().splitlines()[-1])
            self.assertEqual((done.returncode, error['kind']), (2, 'missing_dependency'), error)
            self.assertIn('tools.', error['message'])
            if args[0] != 'isf':                # a TB Generator beside the Studio may be found: then ISF Explorer is named
                self.assertIn(key, error['message'])
            self.assertFalse(output.exists())
        self.assertEqual(self.launch('z11', self.generated, '--output', self.root / 'z', '--freq-ghz', '10').returncode, 0)

    def test_action_and_result_files_follow_their_schemas(self):
        from vco_studio.kernel.schemacheck import validate
        with self.assertRaises(ValueError):
            self.optimize(lambda *a: {}, 'record', algorithm='nsga2')
        output = self.root / 'action'
        output.mkdir()
        (output / 'action.json').write_text(json.dumps(api.action_spec('caplab', self.generated, output, port=['OUTP', 'OUTN'])))
        done = self.launch('tool-run', output / 'action.json')
        self.assertEqual(done.returncode, 2)
        self.assertEqual(json.loads(done.stdout)['error']['type'], 'ToolMissing')
        for name, path in (('vco.tool-action.v1', self.root / 'record' / 'action.json'), ('vco.tool-action.v1', output / 'action.json'),
                           ('vco.tool-result.v1', output / 'result.json')):
            self.assertEqual(validate(json.loads(path.read_text()), name), [], path)

    def test_cancel_stops_the_tool_process(self):
        output = self.root / 'slow'
        output.mkdir()
        (output / 'action.json').write_text('{}')
        real, started, event = subprocess.Popen, [], threading.Event()

        def slow(argv, **options):
            started.append(real([argv[0], '-c', 'import time; time.sleep(60)'], **options))
            return started[0]
        threading.Timer(.5, event.set).start()
        with mock.patch.object(toolrun.subprocess, 'Popen', slow), self.assertRaises(InterruptedError):
            toolrun.run(output, event)
        self.assertIsNotNone(started[0].poll())



@unittest.skipUnless(os.environ.get('DISPLAY'), 'needs an X display')
class AdvancedPage(unittest.TestCase):
    def test_a_missing_tool_is_named_and_the_others_run(self):
        import tkinter as tk
        from vco_studio.kernel import site
        from vco_studio.studio import ui
        with tempfile.TemporaryDirectory() as temp:
            site.reset_cache()
            root = tk.Tk()
            self.addCleanup(root.destroy)
            app = ui.StudioApp(root, runtime=Path(temp) / 'runtime', page='tools')
            root.update()
            texts = []

            def walk(widget):
                for child in widget.winfo_children():
                    if child.winfo_class() == 'TLabel':
                        texts.append(str(child.cget('text')))
                    walk(child)
            walk(app.tools_page)
            self.assertEqual(sum('needs Cap Array Lab (not configured)' in t for t in texts), 2)
            self.assertEqual(sum('needs Circuit optimizer (not configured)' in t for t in texts), 1)
            started = []
            with mock.patch.object(ui.messagebox, 'showinfo') as shown, \
                    mock.patch.object(app, '_start', lambda label, work, done: started.append(label)):
                app.generated_dir, app.generated_revision = Path(temp), app.revision
                for tool in ('caplab', 'optimizer', 'bank_ac', 'z11', 'simulate'):
                    app.run_tool(tool)
            self.assertEqual(shown.call_count, 3)
            self.assertIn('tools.caplab', shown.call_args_list[0][0][1])
            self.assertEqual(started, ['z11', 'simulate'])
            self.assertTrue(all('disabled' not in b.state() for b in app.tool_buttons))

if __name__ == '__main__':
    unittest.main()
