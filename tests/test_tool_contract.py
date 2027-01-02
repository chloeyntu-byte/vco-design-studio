"""Tool contract v1.6 of the Studio: describe --json, exit codes, status.json with cancel, command wrapper."""
import fixture_env  # noqa: F401

import contextlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from vco_studio.kernel import catalog, generator, native, runner, schemacheck, site, toolstatus
from vco_studio import cli
from vco_studio.studio import handoff
from vco_studio.kernel.common import write_json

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
    def test_describe_says_what_each_command_exchanges(self):
        from vco_studio.kernel import catalog, packs
        from vco_studio import cli
        from vco_studio.studio import tool_exchange as X
        d = handoff.describe()
        from vco_studio.kernel.vendored import artifacts
        tools = set(artifacts.registry()['tools'])
        self.assertEqual((d['kinds'], [b['block'] for b in d['blocks']]), ([packs.OWN], ['vco']))
        self.assertEqual(len(d['blocks'][0]['structures']), sum(len(f['variants']) for f in catalog.list_studio_families()))
        self.assertIn('demo_a', d['blocks'][0]['pdks'])
        for row in d['depends']:
            self.assertEqual(set(row), {'tool', 'version', 'commit', 'use', 'optional'})
        self.assertLessEqual(set(X.EXCHANGE), set(d['commands']))
        ui = ''.join(p.read_text(encoding='utf-8') for p in (cli.ROOT / 'vco_studio' / 'studio').glob('ui*.py'))
        for name, row in d['commands'].items():
            for key, where, who in (('consumes', 'arg', 'from'), ('produces', 'path', 'to')):
                for x in row[key]:
                    self.assertNotEqual('schema' in x, 'format' in x, name)
                    self.assertTrue(x[who] and set(x[who]) <= tools, (name, x))
                    self.assertNotEqual(bool(x[where]), 'via' in x, (name, x))       # run by the Studio: no argument
            argv = name.split()
            self.assertTrue(row['usage'].startswith('launch ' + name), name)
            text = subprocess.run([str(cli.ROOT / 'launch'), *argv, '--help'], capture_output=True, text=True).stdout if row['consumes'] else ''
            for x in row['consumes']:                 # the argument exists
                if x['arg'] is None:
                    continue
                if x['arg'].startswith('--') or ' ' not in x['arg']:
                    self.assertRegex(text, r'(?m)(^|[\s\[])%s\b' % re.escape(x['arg']), name)
            for label in (row.get('entry') or '').split(' > '):
                self.assertTrue(not label or "'%s" % label in ui, (name, label))

    def test_the_chaining_table_is_the_one_of_describe(self):
        from vco_studio.studio import tool_exchange as X
        text = X.DOC.read_text(encoding='utf-8')
        self.assertEqual(text.split(X.BEGIN)[1].split(X.END)[0].strip(), X.markdown(),
                         'run python -m vco_studio.studio.tool_exchange --write')

    def test_describe_lists_native_postcal_passive_commands_and_probes(self):
        d = handoff.describe()
        self.assertEqual((d['contract'], d['contract_revision']), ('vco.tool.contract.v1.7', '1.7'))
        self.assertIn('dirty', d)
        for name in ('native export', 'native netlist-post', 'postcal', 'passive handoff', 'passive import-snp',
                     'passive adopt', 'passive fit', 'to-layout', 'schematic cdl', 'schematic packaged'):
            self.assertIn(name, d['commands'])
            self.assertIn('inputs', d['commands'][name])
            self.assertIn('outputs', d['commands'][name])
        kinds = {s['id']: s['kind'] for s in d['stages'] if s['command'] != 'run'}
        self.assertEqual(kinds, {'native_export': 'schematic', 'netlist_post': 'sim', 'postcal': 'sim'})
        # the design flow: its stages are the flow table's, each with its steps (status.json of run / step run / autosize)
        flow = [s for s in d['stages'] if s['command'] == 'run']
        self.assertEqual([s['id'] for s in flow], ['prepare', 'tank', 'core', 'qualify', 'harmonic', 'review', 'deliver', 'learn'])
        self.assertTrue(all(s['kind'] == 'sim' and s['steps'] for s in flow))
        for name in ('run', 'step run', 'autosize'):
            self.assertTrue(d['commands'][name]['status'], name)
            self.assertTrue(any(o.endswith('status.json') or 'status.json' in o for o in d['commands'][name]['outputs']), name)
        tools = d['requires']['optional_tools']
        self.assertEqual(set(tools), {'flux', 'fmp', 'virtuoso', 'spectre', 'lrcopt'})
        self.assertFalse(tools['flux']['available'])            # the test environment has no Flux
        self.assertEqual(set(d['exit_codes']), {'0', '1', '2', '3'})
        self.assertTrue(d['exit_codes']['3'].startswith('cancelled'))
        for name, entry in d['commands'].items():
            self.assertIsInstance(entry['resources'], list, name)
            self.assertIs(entry['external_eda'], bool(entry['resources']), name)
            self.assertIs(entry['eda'], entry['external_eda'], name)
            self.assertTrue(set(entry['resources']) <= {'spectre', 'virtuoso'}, name)
        for name in ('simulate', 'flow-measure', 'autosize', 'postcal'):
            self.assertEqual(d['commands'][name]['resources'], ['spectre'], name)
        for name in ('native export', 'native netlist-post'):
            self.assertEqual(d['commands'][name]['resources'], ['virtuoso'], name)
        self.assertEqual(d['commands']['generate']['resources'], [])
        self.assertEqual(d['commands']['simulate']['wrapped_by'], 'caller')      # never locks by itself
        # the lock is not reentrant: a command that locks each solver process must not be wrapped again
        self.assertEqual({k: d['commands'][k]['wrapped_by'] for k in ('cm-test', 'flow-measure', 'flow-sweep', 'flow-converge',
                                                                      'flow-calibrate')},
                         {'cm-test': 'caller', 'flow-measure': 'tool', 'flow-sweep': 'tool', 'flow-converge': 'tool',
                          'flow-calibrate': 'tool'})
        self.assertEqual(d['commands']['native export']['wrapped_by'], 'tool')
        self.assertEqual(sorted(d['capabilities']['status_file']), ['autosize', 'native export', 'native netlist-post', 'postcal', 'run',
                                                                    'step run'])
        self.assertEqual(d['command_wrapper']['env'], 'VCO_COMMAND_WRAPPER')

    def test_describe_survives_a_failing_probe(self):
        with patch('vco_studio.kernel.fluxlink.discover', side_effect=OSError('broken')):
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
        self.assertEqual(cli.interrupt_code(KeyboardInterrupt()), 3)        # Ctrl-C cancels too
        self.assertEqual((cli.EXIT_TIMEOUT, cli.EXIT_INTERRUPTED), (1, 3))

    def test_help_names_only_contract_codes(self):
        self.assertNotIn('130', cli.QUICKSTART)
        self.assertNotIn('measurement failed', cli.QUICKSTART)
        self.assertIn('3 cancelled', cli.QUICKSTART)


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
        with toolstatus.Run(self.root / 'a', 'demo', stages=[('s', 'Stage', 'sim', 'measure')]) as run:
            first = json.loads((self.root / 'a' / 'status.json').read_text())
            run.stage('s', 'running')
            run.stage('s', 'done')
        doc = json.loads((self.root / 'a' / 'status.json').read_text())
        self.assertEqual((first['state'], doc['state'], doc['progress']), ('running', 'done', 1.0))
        self.assertEqual(doc['schema'], 'vco.tool.status.v1')
        self.assertEqual(doc['pid'], os.getpid())
        with self.assertRaises(KeyboardInterrupt):
            with toolstatus.Run(self.root / 'b', 'demo', stages=[('s', 'Stage', 'sim', 'measure')]) as run:
                run.stage('s', 'running')
                raise KeyboardInterrupt('SIGTERM')
        doc = json.loads((self.root / 'b' / 'status.json').read_text())
        self.assertEqual((doc['state'], doc['stages'][0]['state'], doc['stages'][0]['note']),
                         ('cancelled', 'failed', 'cancelled'))
        with self.assertRaises(RuntimeError):
            with toolstatus.Run(self.root / 'c', 'demo'):
                raise RuntimeError('boom')
        self.assertEqual(json.loads((self.root / 'c' / 'status.json').read_text())['error'], 'RuntimeError: boom')

    def test_cancel_file_of_an_earlier_run_is_dropped(self):
        started = toolstatus._process_start()
        self.assertLess(started, time.time())
        for name, age, cancels in (('old', -60, False), ('new', 1, True)):      # seconds from the start of this process
            cancel = self.root / name / 'control' / 'cancel'
            cancel.parent.mkdir(parents=True)
            cancel.touch()
            os.utime(str(cancel), (started + age,) * 2)
            with self.subTest(name):
                try:
                    with toolstatus.Run(self.root / name, 'demo', poll_s=.05):
                        self.assertEqual(cancel.exists(), cancels)
                        time.sleep(.6)
                except KeyboardInterrupt:
                    pass
                state = json.loads((self.root / name / 'status.json').read_text())['state']
                self.assertEqual(state, 'cancelled' if cancels else 'done')

    def test_window_environment_fills_what_is_missing(self):
        with patch.object(site, 'load', return_value={'ui_environment': {'HOLDER': 'me', 'KEPT': 'site', 'N': 3}}):
            self.assertEqual(site.fill_environment({'KEPT': 'shell'}), {'HOLDER': 'me', 'KEPT': 'shell', 'N': '3'})
        with patch.object(site, 'load', return_value={}):
            self.assertEqual(site.fill_environment({}), {})

    def test_solver_environment_fills_what_is_missing(self):
        with patch.object(site, 'load', return_value={'solver_environment': {'A': 5, 'KEPT': 'site'}, 'ui_environment': {'B': '1'}}):
            self.assertEqual(site.solver_environment({'KEPT': 'shell'}), {'A': '5', 'KEPT': 'shell'})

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


class FluxExplicitPathTests(unittest.TestCase):
    """An explicitly configured Flux folder is the only one used: invalid -> unavailable with source and path."""
    def _flux(self, root):
        root.mkdir(parents=True)
        (root / 'flux_api.py').write_text('')
        return root

    def test_invalid_env_path_does_not_fall_back_to_a_sibling(self):
        from vco_studio.kernel import fluxlink
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            ds = tmp / 'ds'
            ds.mkdir()
            sibling = self._flux(tmp / 'flux')
            missing = tmp / 'nowhere'
            with patch.object(fluxlink, 'is_flux', side_effect=lambda p: Path(p) == sibling), \
                    patch.dict(os.environ, {'VCO_FLUX_PATH': str(missing)}):
                found = fluxlink.discover(ds)
                self.assertIsNone(found['path'])
                self.assertEqual(found['source'], 'env VCO_FLUX_PATH')
                self.assertIn(str(missing), found['error'])
                self.assertIn(str(sibling), [c['path'] for c in found['candidates']])   # still listed for the UI
                probe = handoff._probe_flux()
                self.assertFalse(probe['available'])
                self.assertIn(str(missing), probe['reason'])
            with patch.object(fluxlink, 'is_flux', side_effect=lambda p: Path(p) == sibling), \
                    patch.object(fluxlink, '_site_entry', return_value=str(missing)), \
                    patch.dict(os.environ, {}, clear=False):
                os.environ.pop('VCO_FLUX_PATH', None)
                found = fluxlink.discover(ds)
                self.assertIsNone(found['path'])
                self.assertEqual(found['source'], 'site tools.flux')
            with patch.object(fluxlink, 'is_flux', side_effect=lambda p: Path(p) == sibling), \
                    patch.object(fluxlink, '_site_entry', return_value=None), patch.dict(os.environ, {}, clear=False):
                os.environ.pop('VCO_FLUX_PATH', None)
                found = fluxlink.discover(ds)            # nothing configured: automatic discovery
                self.assertEqual(found['path'], str(sibling))


class ToLayoutLaunchTests(unittest.TestCase):
    def test_rcopt_unavailable_writes_the_profile_and_exits_2(self):
        import argparse
        args = argparse.Namespace(command='to-layout', design='D', out_root=None, profile_out=None, run_root=None,
                                  layout_variant=None, interface=None, cell='VCO_DUT', force=False, no_emx=False,
                                  page='flow', launch=True, no_launch=False)
        profile = {'run': {'root': '/r'}, 'structure': {}, 'emx': {'f_max_hz': None, 'f_max_source': None},
                   'freeze': None, 'passive': {}, 'design': {'generated_dir': 'D'}, 'partitions': [], 'layout': {'drc': True, 'leg_caps': True}}
        with patch.object(handoff, 'write_profile', return_value=(Path('/p/profile.json'), profile)), \
                patch.object(handoff, 'handoff_notes', return_value=[]), \
                patch.object(handoff, 'record_profile', return_value=(None, None)), \
                patch.object(handoff, 'launch_rcopt', side_effect=handoff.NotConfigured('no lrcopt configured')):
            out, code = handoff.cli_dispatch(args)
            self.assertEqual(code, 2)
            self.assertEqual(out['status'], 'written_not_launched')
            self.assertIn('no lrcopt configured', out['error'])
            self.assertEqual(out['profile'], '/p/profile.json')
            args.no_launch = True
            out, code = handoff.cli_dispatch(args)
            self.assertEqual((code, out['status']), (0, 'written'))


class PreflightLayoutTests(unittest.TestCase):
    """A CDF preflight that changes only non-layout values keeps the layout interface of the generated design."""
    @staticmethod
    def _graph(**params):
        inst = {'name': 'M0', 'role': 'switch', 'master': 'nch', 'parameters': dict({'w': 2.6e-6, 'nf': 4.0,
                                                                                         'mismatchflag': 0.0}, **params)}
        return {'name': 'TOP', 'instances': [], 'subcircuits': [{'name': 'CT_R3B0_main', 'instances': [inst]}]}

    def test_statistics_switch_is_not_a_layout_change(self):
        layout, other = native.preflight_changes(self._graph(), self._graph(mismatchflag=1.0))
        self.assertEqual(layout, [])
        self.assertEqual(other, ['CT_R3B0_main/M0.mismatchflag 0.0 -> 1.0'])

    def test_geometry_change_is_named(self):
        layout, _ = native.preflight_changes(self._graph(), self._graph(nf=8.0))
        self.assertEqual(layout, ['CT_R3B0_main/M0.nf 4.0 -> 8.0'])
        self.assertIn('CT_R3B0_main/M0.nf 4.0 -> 8.0', native._preflight_reason(layout))


class ResourceWrapperTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(site.reset_cache)
        old = os.environ.get('VCO_COMMAND_WRAPPER')
        self.addCleanup(lambda: os.environ.pop('VCO_COMMAND_WRAPPER', None) if old is None
                        else os.environ.__setitem__('VCO_COMMAND_WRAPPER', old))

    def _set(self, value):
        os.environ['VCO_COMMAND_WRAPPER'] = value
        site.reset_cache()

    def test_resource_placeholder_per_tool(self):
        self._set('lockmap {resource} --')
        self.assertEqual(site.load()['sim_lock_command'], ['lockmap', 'spectre', '--'])
        self.assertEqual(runner.site_lock(), ['lockmap', 'virtuoso', '--'])
        self._set('["lk", "run", "eda:{resource}", "--"]')
        self.assertEqual(runner.site_lock(), ['lk', 'run', 'eda:virtuoso', '--'])

    def test_empty_wrapper_means_no_prefix(self):
        self._set('')
        self.assertIsNone(site.load()['sim_lock_command'])
        self.assertIsNone(runner.site_lock())

    def test_native_workers_run_under_the_virtuoso_wrapper(self):
        self._set('lockmap {resource} --')
        with patch('vco_studio.kernel.pdk.run_skill', return_value={}) as run:
            native.run_skill('ws', 'body', 'folder', None, timeout=5)
        self.assertEqual(run.call_args.kwargs['lock'], ['lockmap', 'virtuoso', '--'])


class NographDisplayTests(unittest.TestCase):
    """`virtuoso -nograph` children get their own display (CDS_NOGRAPH_DISPLAY), not Cadence's shared one."""
    def _child_env(self, **environ):
        from vco_studio.kernel import pdk
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            tool = _script(tmp / 'virtuoso', 'env > "$PWD/child.env"\nprintf OK > "$PWD/job.ok"\n')
            (tmp / 'cds.lib').write_text('')
            with patch.dict(os.environ, environ), \
                    patch.object(pdk, 'load_profile', return_value={'virtuoso': str(tool), 'ocean': str(tool)}), \
                    patch('vco_shared.edautil.nograph_display.display', return_value=':4242') as start:
                if 'VCO_NOGRAPH_DISPLAY' not in environ:
                    os.environ.pop('VCO_NOGRAPH_DISPLAY', None)
                pdk.run_skill(tmp, 't', tmp / 'job', timeout=20)
            lines = (tmp / 'job' / 'child.env').read_text().splitlines()
        return dict(x.split('=', 1) for x in lines if '=' in x).get('CDS_NOGRAPH_DISPLAY'), start.call_count

    def test_child_gets_a_private_display(self):
        self.assertEqual(self._child_env(), (':4242', 1))

    def test_a_display_the_caller_set_is_kept(self):
        self.assertEqual(self._child_env(CDS_NOGRAPH_DISPLAY=':77'), (':77', 0))


class PostInterfaceTests(unittest.TestCase):
    """netlist-post: the layout identity is geometry_hash (+ connection points); other section changes warn."""
    def _iface(self, **active):
        a = dict({'geometry_hash': 'g1', 'connection_points': [1], 'keepouts': [{'provisional': True}], 'hash': 'h1'},
                 **active)
        return {'top': {'cell': 'T'}, 'active': a, 'top_assembly': {'hash': 't1'},
                'passive': {'port_order': ['A', 'B']}}

    def test_keepout_flag_only_is_a_warning(self):
        new = self._iface(keepouts=[{'provisional': False}], hash='h2')
        changed, notes = native._post_interface_changes(new, self._iface())
        self.assertEqual(changed, [])
        self.assertIn('keepouts', notes[0])

    def test_geometry_or_ports_refuse(self):
        self.assertEqual(native._post_interface_changes(self._iface(geometry_hash='g2'), self._iface())[0],
                         ['active geometry_hash'])
        new = self._iface()
        new['passive']['port_order'] = ['B', 'A']
        self.assertEqual(native._post_interface_changes(new, self._iface())[0], [])
        self.assertEqual(native._post_interface_changes(new, self._iface(), touchstone=True)[0][0][:18],
                         'Passive port order')
        old = self._iface()
        del old['active']['geometry_hash']
        self.assertEqual(native._post_interface_changes(self._iface(hash='h2'), old)[0], ['active hash'])


class StopTreeTests(unittest.TestCase):
    def test_a_descendant_that_left_the_group_is_stopped(self):
        from vco_studio.kernel import pdk
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = Path(tmp) / 'pid'
            # the grandchild starts its own session (like a batch Virtuoso) and ignores SIGTERM
            script = ("import os, signal, subprocess, sys, time\n"
                      "p = subprocess.Popen([sys.executable, '-c', 'import signal, time; signal.signal(signal.SIGTERM, "
                      "signal.SIG_IGN); time.sleep(120)'], start_new_session=True)\n"
                      "open(%r, 'w').write(str(p.pid))\ntime.sleep(120)\n" % str(pidfile))
            proc = subprocess.Popen([sys.executable, '-c', script], start_new_session=True)
            deadline = time.time() + 20
            while not pidfile.exists() and time.time() < deadline:
                time.sleep(0.1)
            time.sleep(0.3)
            grandchild = int(pidfile.read_text())
            pdk.stop_tree(proc, grace=1.0)
            time.sleep(0.3)
            self.assertIsNone(pdk._proc_stat(grandchild))


class ReceiptFormTests(unittest.TestCase):
    def test_relative_paths_round_trip_and_producer(self):
        from vco_studio.kernel import receiptio
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve()
            receipt = {'interface': str(folder / 'interface.json'), 'target': {'library_path': str(folder / 'oa/L')},
                       'outside': '/opt/elsewhere/x', 'list': [str(folder / 'a b/c~1')]}
            receiptio.dump(folder / 'native-receipt.json', receipt)
            raw = json.loads((folder / 'native-receipt.json').read_text())
            self.assertEqual(raw['interface'], 'interface.json')
            self.assertEqual(raw['outside'], '/opt/elsewhere/x')
            self.assertEqual(sorted(raw['relative_paths']), ['/interface', '/list/0', '/target/library_path'])
            self.assertEqual(set(raw['producer']), {'tool', 'version', 'commit', 'dirty'})
            back = receiptio.load(folder / 'native-receipt.json')
            for key in ('interface', 'outside', 'list'):
                self.assertEqual(back[key], receipt[key])
            self.assertEqual(back['target'], receipt['target'])
            self.assertEqual(back['relative_paths'], [])
            # an older receipt (absolute paths, no list) reads unchanged
            (folder / 'old.json').write_text(json.dumps(receipt))
            self.assertEqual(receiptio.load(folder / 'old.json'), receipt)

    def test_status_records_exit_code_and_absolute_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                with toolstatus.Run(Path(tmp) / 'r', 'native export') as run:
                    run.output(receipt=Path(os.path.relpath(Path(tmp) / 'r' / 'x.json')))
                    raise ValueError('bad input')
            doc = json.loads((Path(tmp) / 'r' / 'status.json').read_text())
            self.assertEqual((doc['state'], doc['exit_code']), ('failed', 2))
            self.assertTrue(doc['outputs']['receipt'].startswith('/'))


class DesignIdentityTests(unittest.TestCase):
    """native-receipt.json names the design the caller passed and what the CDF preflight changed."""
    def _export(self, resolve):
        from vco_studio.kernel import cdfprobe, receiptio
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(__import__('shutil').rmtree, tmp, True)
        project = catalog.default_project('class_b', 'nmos')
        generator.generate(project, tmp / 'g')
        (tmp / 'n').mkdir()

        def preflight(graph, full, **kw):
            resolved = resolve(json.loads(json.dumps(full)))
            return (graph if resolved is None else dict(graph, name='revised')), resolved or full
        with patch.object(cdfprobe, 'array_cases', return_value=([object()], None)), \
                patch.object(cdfprobe, 'preflight_arrays', side_effect=preflight), \
                patch.object(native, 'load_profile', return_value={}), \
                patch.object(native, 'export', return_value={'status': 'stub'}):
            native.export_generated(tmp / 'g', {'library': 'L', 'cell': 'C', 'workspace': str(tmp)}, tmp / 'n',
                                    execute=True, flat=True)
        design = json.loads((tmp / 'g' / 'manifest.json').read_text())['graph_hash']
        receipt = receiptio.load(tmp / 'n' / 'native-receipt.json')
        self.assertEqual(receipt['design_graph_hash'], design)
        return receipt, design

    def test_unchanged_design_has_empty_lists(self):
        receipt, _ = self._export(lambda project: None)
        self.assertEqual(receipt['preflight_changes'], {'layout': [], 'other': []})
        self.assertNotIn('resolved_design', receipt)

    def test_regenerated_design_keeps_the_callers_hash(self):
        def scale(project):
            project['parameters']['core_w_scale' if 'core_w_scale' in project['parameters'] else 'bank_cap_scale'] *= 1.25
            return project
        receipt, design = self._export(scale)
        resolved = json.loads((Path(receipt['resolved_design']) / 'manifest.json').read_text())['graph_hash']
        self.assertNotEqual(resolved, design)
        self.assertTrue(receipt['preflight_changes']['layout'])


class SharedDisplayServerTests(unittest.TestCase):
    def test_stop_tree_spares_cdsxvnc(self):
        """A cdsXvnc the child started (same group, or its own session) may serve other jobs: it survives the cancel."""
        from vco_studio.kernel import pdk
        for session in (False, True):
            with self.subTest(own_session=session), tempfile.TemporaryDirectory() as tmp:
                server = Path(tmp) / 'cdsXvnc'
                server.symlink_to(os.path.realpath(sys.executable))     # not sleep: a multi-call binary refuses the name
                script = ("import subprocess, time\n"
                          "a = subprocess.Popen([%r, '-c', 'import time; time.sleep(60)'], start_new_session=%r)\n"
                          "b = subprocess.Popen(['/bin/sleep', '60'])\n"
                          "open(%r, 'w').write('%%d %%d.' %% (a.pid, b.pid))\ntime.sleep(60)\n"
                          % (str(server), session, str(Path(tmp) / 'pids')))
                proc = subprocess.Popen([sys.executable, '-c', script], start_new_session=True)
                deadline = time.time() + 20
                while time.time() < deadline and not (
                        (Path(tmp) / 'pids').exists() and (Path(tmp) / 'pids').read_text().endswith('.')):
                    time.sleep(0.05)
                shared, other = map(int, (Path(tmp) / 'pids').read_text()[:-1].split())
                try:
                    while time.time() < deadline and pdk._proc_stat(shared)[3] != 'cdsXvnc':
                        time.sleep(0.05)
                    pdk.stop_tree(proc, grace=1.0)
                    self.assertIsNotNone(pdk._proc_stat(shared))
                    self.assertIsNone(pdk._proc_stat(other))
                    self.assertIsNotNone(proc.returncode)
                finally:
                    os.kill(shared, 9)
