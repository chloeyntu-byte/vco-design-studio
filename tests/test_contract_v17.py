"""Tool contract v1.7: what a hand-off says about a design, where the freeze evidence is found, spelling of the commands."""
import fixture_env  # noqa: F401 - test bindings, no user site
from fixture_env import needs_packs

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import tkinter as tk
import unittest
from unittest.mock import patch

from vco_studio import cli
from vco_studio.kernel import catalog, generator, receiptio, schemacheck, toolstatus
from vco_studio.kernel.common import read_json, write_json
from vco_studio.kernel.vendored import artifacts, workflow
from vco_studio.measure import plan as PL
from vco_studio.studio import handoff


def launch(*argv):
    """(exit code, the JSON document the command prints)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main([str(a) for a in argv])
    return code, json.loads(out.getvalue() or err.getvalue().strip().splitlines()[-1])


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix='contract-'))
        self.addCleanup(shutil.rmtree, self.dir, True)

    def project(self, family='class_b', variant='nmos'):
        file = self.dir / 'project.json'
        write_json(file, catalog.default_project(family, variant, binding='demo_a'))
        return file

    def design(self, family='class_b', variant='nmos', at='design'):
        folder = self.dir / at
        folder.parent.mkdir(parents=True, exist_ok=True)
        return folder, generator.generate(read_json(self.project(family, variant)), folder)


class Spelling(Case):
    def test_generate_and_project_edit(self):
        project = self.project()
        self.assertEqual(launch('generate', '--project', project, '--out', self.dir / 'a')[0], 0)
        self.assertEqual(launch('generate', project, '--output', self.dir / 'b')[0], 0)
        ids = {read_json(self.dir / x / 'manifest.json')['physical_identity'] for x in 'ab'}
        self.assertEqual(len(ids), 1)
        for out, argv in (('p1.json', ('--project', project, '--out')), ('p2.json', (project, '--output'))):
            self.assertEqual(launch('project-edit', *argv, self.dir / out, '--set', 'registers.main.value=3')[0], 0)
            self.assertEqual(read_json(self.dir / out)['registers']['main']['value'], 3)
        for argv in ((), (project, '--project', project)):
            self.assertEqual(launch('generate', *argv, '--out', self.dir / 'c')[0], 2)
        self.assertFalse((self.dir / 'c').exists())

    def test_to_layout_only_writes_files(self):
        folder, _ = self.design()
        with patch.object(handoff, 'launch_rcopt', return_value={'pid': 1}) as start:
            for k, (extra, called) in enumerate((((), 0), (('--no-launch',), 0), (('--launch', '--no-launch'), 0), (('--launch',), 1))):
                code, out = launch('to-layout', '--design', folder, '--profile-out', self.dir / str(k) / 'profile.json',
                                   '--run-root', self.dir / str(k) / 'run', *extra)
                self.assertEqual((code, out['status'], start.call_count), (0, 'launched' if called else 'written', called), extra)
            _, out = launch('to-layout', '--design', folder, '--out-root', self.dir / 'o', '--no-drc', '--no-leg-caps')
        self.assertEqual((out['drc'], out['leg_caps']), (False, False))

    def test_to_layout_keeps_a_plan_of_the_user(self):
        folder, _ = self.design()
        for name, plan in (('profile.json', 'smoke-plan.json'), ('b.json', 'b.smoke-plan.json')):
            at = self.dir / name.split('.')[0]
            at.mkdir()
            for text in ('{"id": "mine"}', 'no JSON'):
                (at / plan).write_text(text)
                with self.subTest(plan=plan, text=text):
                    code, out = launch('to-layout', '--design', folder, '--profile-out', at / name)
                    self.assertEqual(code, 2)
                    self.assertIn(str(at / plan), out['message'])
                    self.assertEqual(([p.name for p in at.iterdir()], (at / plan).read_text()), ([plan], text))
            (at / plan).unlink()
            self.assertEqual(launch('to-layout', '--design', folder, '--profile-out', at / name)[0], 0)
            (at / name).unlink()                            # the same plan is no conflict
            self.assertEqual(launch('to-layout', '--design', folder, '--profile-out', at / name)[0], 0)

    def test_every_describe_says_what_is_typed(self):
        from vco_studio.autodesign import describe as autodesign
        from vco_studio.measure import describe as measure
        kinds = artifacts.registry()['kinds']
        for about in (handoff.describe(), autodesign.describe(), measure.describe()):
            with self.subTest(tool=about['tool']):
                self.assertEqual((about['contract'], about['contract_revision']), ('vco.tool.contract.v1.7', '1.7'))
                for key, row in about['commands'].items():
                    self.assertEqual(row['usage'].split()[1:][:len(key.split())], key.split())
                for row in about['stages']:
                    self.assertIn(row['role'], workflow.STAGE_ROLES)
                    self.assertIn(row['command'], about['commands'])
                for row in about['open']:
                    self.assertIn(row['kind'], kinds)
                    self.assertEqual((row['argv'].count('{path}'), row['argv'][0] in about['commands']), (1, True))
        self.assertIn({'kind': 'run_profile', 'argv': ['gui', '--profile', '{path}']}, handoff.describe()['open'])

    def test_a_stage_needs_a_role(self):
        with self.assertRaisesRegex(ValueError, 'role'):
            toolstatus.Run(self.dir / 'r', 'demo', stages=[('s', 'Stage', 'sim', 'other')])


class Profile(Case):
    def test_it_names_the_design_and_its_parts(self):
        words = {'class_b': ['tank_inductor']}
        for family in catalog.list_studio_families():
            variant = family['variants'][0]['id']
            folder, manifest = self.design(family['id'], variant, at=family['id'] + '/gen')
            path, profile = handoff.write_profile(folder, profile_out=self.dir / family['id'] / 'profile.json')
            with self.subTest(family=family['id']):
                self.assertEqual({k: profile['design'][k] for k in ('block', 'design_id', 'graph_hash', 'pdk')},
                                 {'block': 'vco', 'design_id': manifest['physical_identity'], 'graph_hash': manifest['graph_hash'], 'pdk': 'demo_a'})
                part = workflow.partition(profile)
                self.assertEqual((part['id'], part['cell'], part['chain']), ('top', profile['layout']['cell'], 'split'))
                modules = read_json(profile['design']['packaged']['path'])['modules']
                self.assertEqual(part['magnets'], words.get(family['id']) or list(dict.fromkeys(m['role'] for m in modules if m['kind'] == 'inductor')))
                self.assertTrue(part['magnets'])
                self.assertEqual((profile['layout']['drc'], profile['layout']['leg_caps']), (True, True))
                self.assertTrue(workflow.capabilities(profile)['leg_caps'])
                plan = PL.read(profile['design']['smoke_plan'])
                self.assertEqual((plan['purpose'], plan['design_id']), ('smoke', manifest['physical_identity']))
                self.assertEqual(Path(profile['design']['smoke_plan']).parent, path.parent)
                _, problem = handoff.record_profile(path, profile)
                self.assertIsNone(problem)
                self.assertNotIn('smoke', (path.parent / 'artifacts.json').read_text())

    def test_a_design_without_module_roles_gets_its_parts(self):
        folder, _ = self.design()
        doc = read_json(folder / 'packaged.json')
        for row in doc['modules']:
            row.pop('role')
        write_json(folder / 'packaged.json', doc)
        self.assertEqual(handoff.partition(handoff.design_facts(folder))['magnets'], ['tank_inductor'])

    @unittest.skipUnless(os.environ.get('DISPLAY'), 'needs a display')
    def test_the_window_has_the_same_defaults_and_opens_what_it_says(self):
        from vco_studio.studio.ui import StudioApp
        folder, manifest = self.design()
        root = tk.Tk()
        app = StudioApp(root, project=folder, runtime=self.dir / 'runtime')
        self.addCleanup(app.close)
        self.assertEqual(Path(app.generated_dir), folder.resolve())
        panel = app.handoff_panel
        panel.refresh()
        self.assertEqual((panel.drc.get(), panel.leg_caps.get()), (True, True))
        with patch('tkinter.filedialog.asksaveasfilename', return_value=str(self.dir / 'w' / 'profile.json')):
            panel.save()
        mine = read_json(self.dir / 'w' / 'profile.json')
        for name, plan in (('profile.json', 'smoke-plan.json'), ('b.json', 'b.smoke-plan.json')):      # a plan of the user is kept
            at = self.dir / ('kept-' + name)
            at.mkdir()
            (at / plan).write_text('{"id": "mine"}')
            with patch('tkinter.filedialog.asksaveasfilename', return_value=str(at / name)), patch.object(app, '_error') as error:
                panel.save()
            self.assertIn(str(at / plan), str(error.call_args[0][0]))
            self.assertEqual(([p.name for p in at.iterdir()], (at / plan).read_text()), ([plan], '{"id": "mine"}'))
        _, command = handoff.write_profile(folder, profile_out=self.dir / 'c' / 'profile.json', cell=app.target_cell.get())
        for key in ('partitions', 'layout', 'structure'):
            self.assertEqual(mine[key], command[key])
        mine['design']['design_id'] = 'another'
        write_json(self.dir / 'w' / 'profile.json', mine)
        with self.assertRaisesRegex(ValueError, 'design id differs'):
            handoff.apply_profile(app, self.dir / 'w' / 'profile.json')


class Freeze(Case):
    def task(self, name='task'):
        folder, manifest = self.design(at=name + '/candidates/candidate_001')
        task = self.dir / name
        write_json(task / 'task.json', {'schema': 'vco.task.v2', 'spec': {'center_hz': 9e9}, 'candidates': [
            {'id': 'candidate_001', 'directory': str(folder)}]})
        self.record = {'schema': 'vco.freeze.v1', 'candidate': 'candidate_001', 'block': 'vco', 'design_id': manifest['physical_identity'],
                       'physical_identity': manifest['physical_identity'], 'main_codes_complete': True, 'provisional': False,
                       'qualification': 'qualified_tt_nominal', 'frequency_range_hz': [8e9, 1e10]}
        write_json(task / 'freeze.json', self.record)
        write_json(task / 'verification' / 'status.json', {'pvt': {'status': 'done', 'summary': {'pass': True}}})
        return task

    def check(self, task):
        state = handoff.freeze_state(task / 'candidates' / 'candidate_001')
        self.assertEqual((state['file'], state['qualification'], state['provisional'], state['warnings']),
                         (str(task.resolve() / 'freeze.json'), 'qualified_tt_nominal', False, []))
        self.assertEqual(handoff.find_band(task / 'candidates' / 'candidate_001')[:4],
                         (1e10, 'lut', str(task.resolve() / 'freeze.json'), 8e9))

    def test_a_moved_task_stays_frozen(self):
        task = self.task()
        self.check(task)
        shutil.copytree(task, self.dir / 'copy')
        self.check(self.dir / 'copy')
        (task).rename(self.dir / 'moved')
        self.check(self.dir / 'moved')

    def test_a_record_of_before_is_read(self):
        task = self.task()
        write_json(task / 'freeze.json', {k: v for k, v in self.record.items() if k not in ('block', 'design_id')})
        self.check(task)

    def test_the_evidence_of_another_design_does_not_count(self):
        task = self.task()
        write_json(task / 'freeze.json', dict(self.record, design_id='other', physical_identity='other'))
        state = handoff.freeze_state(task / 'candidates' / 'candidate_001')
        self.assertIsNone(state['qualification'])
        self.assertIn('belongs to another design', state['warnings'][0])
        self.assertEqual(handoff.find_band(task / 'candidates' / 'candidate_001')[0], None)

    def test_two_different_names_are_an_error(self):
        self.assertEqual(receiptio.design_id({'physical_identity': 'a'}), 'a')
        self.assertEqual(receiptio.design_id({'physical_identity': 'a', 'design_id': 'a'}), 'a')
        with self.assertRaisesRegex(ValueError, 'two designs'):
            receiptio.design_id({'physical_identity': 'a', 'design_id': 'b'})
        task = self.task()
        write_json(task / 'freeze.json', dict(self.record, design_id='b'))
        with self.assertRaisesRegex(PL.PlanError, 'two designs'):
            PL.standard(task)
        self.assertIsNone(handoff.freeze_state(task / 'candidates' / 'candidate_001')['qualification'])


if __name__ == '__main__':
    unittest.main()
