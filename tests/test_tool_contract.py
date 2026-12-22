"""Tool contract v1.5 of the Studio: describe --json, exit codes, status.json with cancel, command wrapper."""
import fixture_env  # noqa: F401

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from vco_studio import catalog, cli, generator, handoff, native, runner, schemacheck, site, toolstatus
from vco_studio.common import write_json

LAUNCH = str(Path(__file__).resolve().parents[1] / 'launch')


def _deck(root):
    deck = root / 'input.scs'
    (root / 'model.s2p').write_text('# Hz S RI R 50\n')
    deck.write_text('simulator lang=spectre\nActive_TOP (VDD VSS OUTP OUTN MAIN_B0) ACTIVE\n'
                    'Passive_TOP (OUTP OUTN VSS) PASSIVE\nEM (OUTP VSS OUTN VSS) nport file="model.s2p"\n')
    guesses = root / 'guesses.json'
    write_json(guesses, {'0': 10})
    return deck, guesses


def _script(path, body):
    path.write_text('#!/bin/sh\n' + body)
    os.chmod(path, 0o755)
    return path


class DescribeTests(unittest.TestCase):
    def test_describe_lists_native_postcal_passive_commands_and_probes(self):
        d = handoff.describe()
        self.assertEqual((d['contract'], d['contract_revision']), ('vco.tool.contract.v1', 'v1.5'))
        for name in ('native_export', 'native_netlist_post', 'postcal', 'passive_handoff', 'passive_import_snp',
                     'passive_adopt', 'passive_fit', 'to_layout', 'schematic_cdl', 'schematic_packaged'):
            self.assertIn(name, d['commands'])
            self.assertIn('inputs', d['commands'][name])
            self.assertIn('outputs', d['commands'][name])
        kinds = {s['id']: s['kind'] for s in d['stages']}
        self.assertEqual(kinds, {'native_export': 'schematic', 'netlist_post': 'sim', 'postcal': 'sim'})
        tools = d['requires']['optional_tools']
        self.assertEqual(set(tools), {'flux', 'fmp', 'virtuoso', 'spectre', 'lrcopt'})
        self.assertFalse(tools['flux']['available'])            # the test environment has no Flux
        self.assertEqual(d['exit_codes']['3'], 'cancelled')
        self.assertEqual(d['capabilities']['status_file'], ['native_export', 'postcal'])
        self.assertEqual(d['command_wrapper']['env'], 'VCO_COMMAND_WRAPPER')

    def test_describe_survives_a_failing_probe(self):
        with patch('vco_studio.fluxlink.discover', side_effect=OSError('broken')):
            d = handoff.describe()
        self.assertEqual(d['requires']['optional_tools']['flux'], {'available': False, 'reason': 'OSError: broken'})

    def test_cli_describe_json(self):
        p = subprocess.run([LAUNCH, 'describe', '--json'], stdout=subprocess.PIPE, text=True, timeout=60)
        self.assertEqual(p.returncode, 0)
        self.assertIn('postcal', json.loads(p.stdout)['commands'])


class ExitCodeTests(unittest.TestCase):
    def test_codes(self):
        self.assertEqual((cli.EXIT_MEASURE_FAILED, cli.EXIT_CANCELLED), (1, 3))
        self.assertEqual(cli.interrupt_code(KeyboardInterrupt('SIGTERM')), 3)
        self.assertEqual(cli.interrupt_code(runner.SolverInterrupted('cancelled')), 3)
        self.assertEqual(cli.interrupt_code(KeyboardInterrupt()), 130)


class CommandWrapperTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(site.reset_cache)
        old = os.environ.pop('VCO_COMMAND_WRAPPER', None)
        self.addCleanup(lambda: os.environ.pop('VCO_COMMAND_WRAPPER', None) if old is None
                        else os.environ.__setitem__('VCO_COMMAND_WRAPPER', old))

    def test_option_is_taken_out_of_argv_and_replaces_the_site_lock(self):
        argv = cli.take_command_wrapper(['postcal', '--command-wrapper', 'my-lock run sim:slots --', '--main', '0'])
        self.assertEqual(argv, ['postcal', '--main', '0'])
        self.assertEqual(site.load()['sim_lock_command'], ['my-lock', 'run', 'sim:slots', '--'])
        self.assertEqual(runner.site_lock(), ['my-lock', 'run', 'sim:slots', '--'])
        self.assertEqual(cli.take_command_wrapper(['x', '--command-wrapper=', 'y']), ['x', 'y'])
        self.assertIsNone(site.load()['sim_lock_command'])
        self.assertEqual(cli.take_command_wrapper(['step', '--', '--command-wrapper', 'z']),
                         ['step', '--', '--command-wrapper', 'z'])

    def test_environment_variable_and_site_fallback(self):
        self.assertIsNone(site.load().get('command_wrapper'))
        os.environ['VCO_COMMAND_WRAPPER'] = 'lock --'
        site.reset_cache()
        self.assertEqual((site.load()['sim_lock_command'], site.load()['command_wrapper']),
                         (['lock', '--'], 'VCO_COMMAND_WRAPPER'))

    def test_missing_prefix_is_invalid(self):
        with self.assertRaises(cli.InvalidRequest):
            cli.take_command_wrapper(['postcal', '--command-wrapper'])


class StatusFileTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def test_run_states(self):
        with toolstatus.Run(self.root / 'a', 'demo', stages=[('s', 'Stage', 'sim')]) as run:
            first = json.loads((self.root / 'a' / 'status.json').read_text())
            run.stage('s', 'running')
            run.stage('s', 'done')
        doc = json.loads((self.root / 'a' / 'status.json').read_text())
        self.assertEqual((first['state'], doc['state'], doc['progress']), ('running', 'done', 1.0))
        self.assertEqual(doc['schema'], 'vco.tool.status.v1')
        self.assertEqual(doc['pid'], os.getpid())
        with self.assertRaises(KeyboardInterrupt):
            with toolstatus.Run(self.root / 'b', 'demo', stages=[('s', 'Stage', 'sim')]) as run:
                run.stage('s', 'running')
                raise KeyboardInterrupt('SIGTERM')
        doc = json.loads((self.root / 'b' / 'status.json').read_text())
        self.assertEqual((doc['state'], doc['stages'][0]['state'], doc['stages'][0]['note']),
                         ('cancelled', 'failed', 'cancelled'))
        with self.assertRaises(RuntimeError):
            with toolstatus.Run(self.root / 'c', 'demo'):
                raise RuntimeError('boom')
        self.assertEqual(json.loads((self.root / 'c' / 'status.json').read_text())['error'], 'RuntimeError: boom')

    def test_postcal_measurement_failure_exits_1_with_status(self):
        deck, guesses = _deck(self.root)
        fail = _script(self.root / 'fail.sh', 'echo stub > spectre.log\nexit 7\n')
        p = subprocess.run([LAUNCH, 'postcal', '--netlist', str(deck), '--frequency-guesses', str(guesses),
                            '--main', '0', '--vdd', '1', '--output', str(self.root / 'out')],
                           env=dict(os.environ, VCO_SPECTRE=str(fail), VCO_CADENCE_ENV='/nonexistent'),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120)
        self.assertEqual(p.returncode, 1, p.stderr)
        doc = json.loads((self.root / 'out' / 'status.json').read_text())
        self.assertEqual(doc['state'], 'failed')
        self.assertEqual([s['state'] for s in doc['stages']], ['done', 'done'])
        self.assertTrue(doc['outputs']['lut_delta'].endswith('lut-delta.json'))

    def test_postcal_cancel_file_stops_the_solver_and_exits_3(self):
        deck, guesses = _deck(self.root)
        slow = _script(self.root / 'slow.sh', 'echo $$ > "$PWD/solver.pid"\nexec sleep 60\n')
        out = self.root / 'out'
        proc = subprocess.Popen([LAUNCH, '--command-wrapper', '', 'postcal', '--netlist', str(deck),
                                 '--frequency-guesses', str(guesses), '--main', '0', '--vdd', '1', '--output', str(out)],
                                env=dict(os.environ, VCO_SPECTRE=str(slow), VCO_CADENCE_ENV='/nonexistent'),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        try:
            deadline = time.monotonic() + 60
            while not list(out.glob('*/solver.pid')) and time.monotonic() < deadline:
                time.sleep(.2)
            pid_file = list(out.glob('*/solver.pid'))
            self.assertTrue(pid_file, 'the stub solver did not start')
            (out / 'control').mkdir()
            (out / 'control' / 'cancel').write_text('')
            _, err = proc.communicate(timeout=60)
        finally:
            if proc.poll() is None:
                proc.kill()
        self.assertEqual(proc.returncode, 3, err)
        doc = json.loads((out / 'status.json').read_text())
        self.assertEqual(doc['state'], 'cancelled')
        solver = int(pid_file[0].read_text())
        time.sleep(.5)
        with self.assertRaises(ProcessLookupError):
            os.kill(solver, 0)

    def test_native_export_writes_status(self):
        design = self.root / 'design'
        generator.generate(catalog.default_project('class_b', 'cmos'), design)
        out = self.root / 'native'
        with contextlib.redirect_stdout(io.StringIO()):
            code = cli.main(['native', 'export', str(design), '--library', 'demo_lib', '--cell', 'VCO_DUT',
                             '--workspace', str(self.root), '--output', str(out), '--hierarchy', 'split'])
        self.assertEqual(code, 0)
        doc = json.loads((out / 'status.json').read_text())
        self.assertEqual((doc['state'], doc['command'], doc['stages'][0]['status']),
                         ('done', 'native export', 'prepared'))



class ActiveCellsTests(unittest.TestCase):
    def test_active_cells_file_follows_its_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            packaged = {'subcircuits': [
                {'name': 'GM', 'ports': [], 'instances': [{'name': 'M1', 'role': 'nmos'}]},
                {'name': 'ACTIVE', 'ports': [], 'instances': [{'name': 'XGM', 'role': 'subckt', 'master': 'GM'}]}]}
            mapping = {'ACTIVE': 'VCO_ACTIVE', 'GM': 'VCO_GM'}
            cdl = folder / 'native.cdl'
            cdl.write_text('.SUBCKT VCO_GM a b\nM1 a b b b n\n.ENDS\n.SUBCKT VCO_ACTIVE a b\nXGM a b VCO_GM\n.ENDS\n')
            index = Path(native._active_scopes(folder, {'library': 'demo_lib'}, packaged, mapping, cdl))
            doc = json.loads(index.read_text())
            self.assertEqual(schemacheck.validate(doc, schemacheck.load('ds.active_cells.v1')), [])
            self.assertEqual((doc['schema'], doc['top'], doc['sim_subckt']), ('ds.active_cells.v1', 'VCO_ACTIVE', 'VCO_ACTIVE'))
            self.assertEqual([m['scope'] for m in doc['modules']], ['active_top', 'module'])
            self.assertIn('.SUBCKT VCO_GM', Path(doc['cdl']).read_text())
            legacy = {k: v for k, v in doc.items() if k != 'schema'}       # files written before the schema field
            self.assertEqual(schemacheck.validate(legacy, schemacheck.load('ds.active_cells.v1')), [])


if __name__ == '__main__':
    unittest.main()
