"""The window of the automatic design (./autodesign ui): its commands, what it reads, the parts it hides, and runs that go
on without it. No solver: the runs are a small stand-in that keeps a status file."""
import fixture_env  # noqa: F401 - test bindings, no user site

import ast
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from test_layers import ABSENT, child

from vco_studio.autodesign import flowtable as T, steps
from vco_studio.autodesign.ui import commands as C, jobs, model as M

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / 'vco_studio' / 'autodesign' / 'ui'
ENTRY = ABSENT + 'from vco_studio import autodesign_cli\nsys.exit(autodesign_cli.main(sys.argv[2:]))\n'
FORM = {'family': 'class_b', 'variant': 'nmos', 'pdk': 'demo_a', 'f0_ghz': 10.0, 'power_mw': 5.0, 'tr_pct': 30.0, 'tol_pct': 15.0}
# a run: status.json with a heartbeat until the cancel file comes (contract v1.5)
FAKE = '''
import datetime as dt, json, os, pathlib, sys, time
at = lambda: dt.datetime.now(dt.timezone.utc).isoformat()
root = pathlib.Path(sys.argv[sys.argv.index('--task') + 1])
cancel = root / 'control' / 'cancel'
doc = {'schema': 'vco.tool.status.v1', 'run_id': str(os.getpid()), 'pid': os.getpid(), 'started': at(), 'state': 'running',
       'progress': 0.1, 'current': {'step': 'seed'}, 'cancel': {'file': str(cancel)}, 'flow': {'next': 'seed', 'steps_run': 3, 'skip': ['twof']},
       'stages': [{'id': 'prepare', 'label': 'P', 'state': 'running', 'steps': [{'id': 'seed', 'label': 'S', 'state': 'running'}]}]}
for _ in range(600):
    doc['heartbeat'] = at()
    stop = cancel.exists()                 # once per round: it must not appear between the last write and the exit
    if stop:
        doc.update(state='cancelled', current=None)
    (root / 'status.tmp').write_text(json.dumps(doc))
    os.replace(root / 'status.tmp', root / 'status.json')
    if stop:
        sys.exit(3)
    time.sleep(0.05)
'''


def wait(ready, seconds=60, step=lambda: time.sleep(0.05)):
    end = time.time() + seconds
    while time.time() < end:
        if ready():
            return True
        step()
    return False


def write(path, doc):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding='utf-8')


def status(state='running', beat=0.0, alive=True, **more):
    now = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    doc = {'state': state, 'pid': 1, 'heartbeat': (now - dt.timedelta(seconds=beat)).isoformat()}
    return M.Status('/x/status.json', dict(doc, **more), now=now, alive=lambda pid: alive)


class Folder(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix='autodesign-ui-')).resolve()

    def task(self, nxt='spec', done=False):
        t = M.Task.new('task', self.dir / 't', FORM)
        write(t.root / 'task.json', {'schema': 'vco.task.v2', 'spec': C.spec(FORM), 'candidates': []})
        write(t.state_file, {'schema': 'vco.design.state.v1', 'next': nxt, 'done': done,
                             'summary': {'task': {'family': 'class_b', 'variant': 'nmos'}}})
        return t


class Commands(Folder):
    def test_new_task(self):
        t = M.Task.new('task', self.dir / 't', FORM)
        self.assertEqual(M.read(t.spec), {'pdk': 'demo_a', 'center_hz': 10e9, 'tr_min_pct': 30.0, 'center_tolerance': 0.15,
                                          'power_max_mw': 5.0})
        init, state = C.create(t, FORM)
        self.assertEqual(init, [C.LAUNCH, 'flow-init', '--spec', str(t.spec), '--workspace', str(t.root)])
        self.assertEqual(state, [C.TOOL, 'step', 'init', '--task', str(t.root), '--family', 'class_b', '--variant', 'nmos'])
        with self.assertRaisesRegex(ValueError, '不是空目录'):
            M.Task.new('task', self.dir / 't', FORM)

    def test_the_commands_make_a_task_the_flow_reads(self):
        t = M.Task.new('task', self.dir / 't', FORM)
        for argv in C.create(t, FORM):
            jobs.query(argv)
        self.assertEqual((t.structure(), M.read(t.state_file)['next']), (('class_b', 'nmos'), 'spec'))
        self.assertIn('class_b/nmos · demo_a · 10 GHz', t.spec_line())
        with self.assertRaisesRegex(RuntimeError, 'already exists'):       # the message of the command, not its JSON
            jobs.query(C.create(t, FORM)[0])

    def test_start_continue_and_settings(self):
        t = self.task()
        run = [C.TOOL, 'run', '--task', str(t.root)]
        self.assertEqual(C.start(t), run)
        self.assertEqual(C.start(t, 'explore', ['twof', 'multistart'], {'harmonic_2f': 'none'}),
                         run + ['--until', 'explore', '--skip', 'twof,multistart', '--use', 'harmonic_2f=none'])
        # what the design state has already is not repeated; what was taken back is taken back
        self.assertEqual(C.start(t, None, ['twof'], {'bias': 'self_biased'}, ('twof',), {'bias': 'self_biased'}), run)
        self.assertEqual(C.start(t, None, [], {}, ('twof',), {'bias': 'self_biased'}), run + ['--skip', 'none', '--use', 'bias=default'])

    def test_a_cell_without_the_delivery_chain(self):
        t = M.Task.new('cell', self.dir / 'c', FORM)
        self.assertEqual(C.create(t, FORM), [])
        self.assertEqual(C.start(t, None, ['twof']), [
            C.TOOL, 'autosize', '--pdk', 'demo_a', '--family', 'class_b', '--variant', 'nmos', '--f0-ghz', '10', '--power-mw', '5',
            '--tr', '0.3', '--output', str(t.root / 'cell'), '--skip', 'twof'])
        write(t.state_file, {'schema': 'vco.design.state.v1', 'next': 'gain'})
        self.assertEqual(C.start(t, 'pvt'), [C.TOOL, 'run', '--design', str(t.root / 'cell' / 'design'), '--until', 'pvt'])

    def test_the_options_are_those_of_the_commands(self):
        t, c = self.task(), M.Task.new('cell', self.dir / 'c', FORM)
        for argv in (C.start(t, 'explore', ['twof'], {'bias': 'x'}), C.start(c, None, ['twof'], {'bias': 'x'}), C.create(t, FORM)[0],
                     C.create(t, FORM)[1], C.steps('class_b', 'nmos'), C.open_studio('p'), C.open_delivery(t)):
            words = argv[:3] if argv[1] == 'step' else argv[:2]
            text = subprocess.run(words + ['--help'], stdout=subprocess.PIPE, timeout=120, env=jobs.environment()).stdout.decode()
            for option in argv[2:]:
                if option.startswith('--'):
                    self.assertRegex(text, r'(?m)(^|[\s\[(])%s\b' % option, argv)

    def test_delivery_buttons_stop_after_steps_of_the_table(self):
        order = list(T.CHAINS['full'])
        stops = [order.index(until) for _, until in C.DELIVERY]
        self.assertEqual(stops, sorted(stops))

    def test_name(self):
        self.assertEqual(C.name_of(FORM), 'demo_a_class_b_nmos_f10_p5')
        (self.dir / 'x').mkdir()
        self.assertEqual((M.free_name(self.dir, 'x'), M.free_name(self.dir, 'y')), ('x-2', 'y'))

    def test_form(self):
        self.assertEqual(M.check_form({k: str(v) for k, v in FORM.items()}), FORM)
        for bad, word in (({'family': ''}, '结构'), ({'pdk': ''}, 'PDK'), ({'f0_ghz': 'x'}, '中心频率'), ({'power_mw': '0'}, '功耗')):
            with self.assertRaisesRegex(ValueError, word):
                M.check_form(dict(FORM, **bad))


class Files(Folder):
    def test_open(self):
        t = self.task()
        for p in (t.root, t.root / 'design'):
            self.assertEqual((M.Task.open(p).kind, M.Task.open(p).root), ('task', t.root))
        c = M.Task.new('cell', self.dir / 'c', FORM)
        self.assertEqual((M.Task.open(c.root).output, M.Task.open(c.root).structure()), (c.root / 'cell', ('class_b', 'nmos')))
        write(c.state_file, {'next': 'gain'})
        for p in (c.root / 'cell', c.root / 'cell' / 'design'):
            self.assertEqual(M.Task.open(p).output, c.root / 'cell')
        write(self.dir / 'o' / 'design' / 'state.json', {'next': 'gain'})     # autosize started from the command line
        self.assertEqual((M.Task.open(self.dir / 'o').kind, M.Task.open(self.dir / 'o').record_file), ('cell', self.dir / 'o' / 'autosize.json'))
        with self.assertRaisesRegex(ValueError, '不是自动设计的任务目录'):
            M.Task.open(self.dir)

    def test_state_of_a_run(self):
        self.assertEqual([status(**k).state() for k in ({}, {'beat': 31}, {'alive': False}, {'state': 'done', 'alive': False},
                                                       {'state': 'waiting_lock'})], ['running', 'silent', 'lost', 'done', 'waiting_lock'])
        self.assertEqual([status(**k).live for k in ({}, {'beat': 31}, {'alive': False}, {'state': 'cancelled'})], [True, True, False, False])

    def test_the_newest_run_of_a_cell_counts(self):
        c = M.Task.new('cell', self.dir / 'c', FORM)
        for d, started, n in ((c.output, '2026-01-01T10:00:00+08:00', 'a'), (c.design, '2026-01-01T11:00:00+08:00', 'b')):
            write(d / 'status.json', {'schema': 'vco.tool.status.v1', 'run_id': n, 'started': started, 'state': 'done'})
        self.assertEqual(c.status().run_id, 'b')

    def test_a_status_file_of_the_flow(self):
        """The real writer (flowstatus.Tracker), read back: stages, current step, verdicts, solver processes, candidate, round."""
        from vco_studio.autodesign.flowstatus import Tracker

        class Flow:
            root, workdir = self.dir / 'd', self.dir / 'd' / 'work'
            st = {'next': 'gain', 'n': 9, 'status': None, 'skip': {'twof': {}}, 'use': {'bias': {'name': 'self_biased'}},
                  'cur': {'pvt_round': 1}, 'cell': {'family': 'class_b', 'variant': 'nmos'}}

            def _chain_name(self):
                return 'full'
        with Tracker(self.dir, 'run', Flow()) as tr:
            tr.finished({'step': 'bank', 'n': 5, 'status': 'ok', 'verdict': 'meets', 'solver_processes': 22, 'context': {'tag': 'base'}})
            tr.started({'step': 'gain', 'n': 10, 'context': {'stage': 'candidate', 'tag': 'base'}})
            s = M.Status(self.dir / 'status.json', M.read(self.dir / 'status.json'))
        self.assertEqual((len(s.stages()), s.live, s.solver_processes()), (8, True, 22))
        self.assertEqual(s.headline(), '运行中：「起振增益」，候选 base，第 1 轮')
        self.assertEqual((s.steps()['bank']['verdict'], M.verdict('meets')), ('meets', '满足 (meets)'))
        self.assertEqual((s.flow['skip'], s.flow['use']), (['twof'], {'bias': 'self_biased'}))
        s = M.Status(self.dir / 'status.json', M.read(self.dir / 'status.json'))
        self.assertEqual((s.state(), s.headline()), ('done', '已停在「起振增益」之前'))

    def test_headlines_of_ended_runs(self):
        stages = [{'steps': [{'id': 'gain', 'label': '起振增益'}]}]
        self.assertEqual(status('cancelled', stages=stages, flow={'next': 'gain'}).headline(), '已取消，可以从「起振增益」继续')
        self.assertIn('进程已经不在', status(alive=False, stages=stages, flow={'next': 'gain'}).headline())
        self.assertEqual(status('failed', error='E').headline(), '失败：E')
        self.assertEqual(status('done', flow={'done': True, 'status': 'pass'}).headline(), '流程走完，最终状态：通过 (pass)')

    def test_every_verdict_of_the_flow_has_words(self):
        words = {v for r in T.TABLE for v in r['verdicts'] if v != '*'}
        words |= {v for c in steps.CONTRACTS.values() if isinstance(c.get('verdicts'), dict) for v in c['verdicts'] if ' ' not in v}
        self.assertGreater(len(words), 40)
        self.assertEqual(sorted(w for w in words if w not in M.VERDICT_ZH), [])

    def test_passed(self):
        doc = {'order': T.CHAINS['full'], 'stages': [{'id': s['id'], 'steps': [{'step': x} for x in s['steps']]} for s in T.stages('full')]}
        self.assertTrue(M.passed('explore', 'regress', doc))
        self.assertTrue(M.passed('freeze', 'schematic', doc))
        self.assertFalse(M.passed('freeze', 'freeze', doc))
        self.assertFalse(M.passed('bank', 'recover', doc))                 # the design steps loop

    def test_results(self):
        rec = {'status': 'constraint_fail',
               'cell': {'f0_hz': 1e10, 'f_tol': 0.15, 'p_cap_mw': 5.0, 'tr_min': 0.48, 'tr_min_spec': 0.3, 'gain_min': 3.26},
               'evaluation': {'checks': {'center': True, 'tr': True, 'power': True, 'gain': False}, 'center_hz': 9.9e9, 'tr_pct': 49.7,
                              'p_center_mw': 4.279, 'fom_1m_worst': 191.51, 'gain_tt_ok': True,
                              'gain': {'per_code': {'0': 5.7, '8': 5.9}}},
               'pvt': {'enabled': True, 'gain_min_h1': 2.5, 'final': {'gain_h1': 2.4, 'gain_ok': False, 'tr_pct': 38.0, 'band_ok': True},
                       'final_points': {'H1': {'gain_f_source': 'H1 HB', 'gain_method': 'Tank Scan Lab through measure.scan at a given frequency'}}}}
        rows, note = M.results(rec)
        self.assertEqual([r[1] for r in rows], ['9.900 GHz', '49.70 %', '38.00 %', '191.51 dB', '4.279 mW', '5.700', '2.400'])
        self.assertEqual([r[3] for r in rows], ['good', 'good', 'good', '', 'good', 'good', 'bad'])
        self.assertIn('≥ 30 %', rows[1][2])
        self.assertEqual(note, 'H1 增益的取法：在 H1 条件的振荡频率上，Tank Scan Lab 扫描')
        head, why = M.reason(rec, None, {'summary': 'S'})
        self.assertEqual((head, why), ('有约束没满足 (constraint_fail)', ['没满足：起振增益', 'S']))
        self.assertEqual(M.gain_reading({}), '记录里没有写取法')
        self.assertEqual(len(M.results({'status': 'failed'})[0]), 7)           # a cell without an evaluation

    def test_paths_for_the_next_tool(self):
        from vco_studio.autodesign import describe
        t = self.task()
        about = {'commands': describe.COMMANDS}
        self.assertIsNone(t.generated())
        rows = {r[1]: r for r in M.exchange(about, t)}
        self.assertEqual(rows['vco.design.state.v1'][3:], (str(t.state_file), True))
        self.assertEqual(rows['vco.tool.status.v1'][3:], (str(t.root / 'status.json'), False))
        self.assertEqual(rows['vco.design.step.v1'][3], str(t.design / 'steps'))
        g = t.work / 'd001'
        write(g / 'project.json', {})
        write(t.record_file, {'design_summary': {'generated_dir': str(g)}})
        self.assertEqual((t.generated(), t.project()), (g, g / 'project.json'))
        write(t.design / 'chosen_project.json', {})
        self.assertEqual(t.project(), t.design / 'chosen_project.json')
        frozen = t.root / 'candidates' / 'candidate_001'
        write(frozen / 'project.json', {})
        write(t.root / 'task.json', {'schema': 'vco.task.v2', 'candidates': [{'id': 'candidate_001', 'directory': str(frozen)}]})
        write(t.root / 'freeze.json', {'candidate': 'candidate_001'})
        self.assertEqual((t.generated(), t.project()), (frozen, frozen / 'project.json'))


class Installed(unittest.TestCase):
    """The parts a host lacks: read from the commands, so a console sees the same."""

    def ask(self, *argv, gone):
        out = child(ENTRY, *argv, gone=gone)
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        return json.loads(out.stdout)

    def test_capabilities(self):
        for gone, want in (('studio', (True, False)), ('delivery', (False, True)), ('studio,delivery', (False, False))):
            c = self.ask('describe', '--json', gone=gone)['capabilities']
            self.assertEqual((c['delivery_chain']['installed'], c['design_studio']['installed']), want, gone)

    def test_structures(self):
        from vco_studio.autodesign import recipes
        rows = M.structures(jobs.query(C.packs()))
        self.assertEqual([r[:2] for r in rows], [tuple(r) for r in recipes.structures()])
        self.assertTrue(all(r[4].startswith(r[0] + '.autodesign ') for r in rows))

    def test_steps_and_slots(self):
        doc = jobs.query(C.steps('class_b', 'nmos'))
        self.assertEqual([s for s, _ in M.skippable(doc)], [s for s in T.CHAINS['full'] if T.skippable(s)])
        slots = M.slots(doc)
        self.assertEqual(set(slots), set(T.SLOTS) - {'component:aux_bank'})      # class_b has no aux bank
        self.assertTrue(all(s['name'] in s['registered'] for s in slots.values()))
        self.assertEqual(M.slots(jobs.query(C.steps())), {})                   # no structure chosen yet

    def test_without_a_display(self):
        env = {k: v for k, v in jobs.environment().items() if k != 'DISPLAY'}
        for more, word in ({}, 'DISPLAY is not set'), ({'DISPLAY': ':64999'}, 'cannot open the display'):
            out = subprocess.run([C.TOOL, 'ui'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60, env=dict(env, **more))
            error = json.loads(out.stderr.decode().splitlines()[-1])
            self.assertEqual((out.returncode, error['kind']), (2, 'missing_dependency'))
            self.assertIn(word, error['message'])


class Runs(Folder):
    def setUp(self):
        super().setUp()
        self.t = self.task()

    def fake(self):
        return [sys.executable, '-c', FAKE, '--task', str(self.t.root)]

    def test_a_run_goes_on_without_the_window_and_is_found_again(self):
        job = jobs.Job(self.fake(), self.t.logs, 'run')
        self.addCleanup(lambda: job.poll() is None and job.p.kill())
        self.assertNotEqual(os.getpgid(job.p.pid), os.getpgid(0))             # a session of its own: no signal of the window's
        self.assertTrue(wait(lambda: self.t.status() is not None))
        again = M.Task.open(self.t.root).status()                             # another window, which has no handle of the process
        self.assertEqual((again.state(), again.doc['pid']), ('running', job.p.pid))
        jobs.request_cancel(again)
        self.assertEqual(job.p.wait(timeout=30), 3)
        self.assertEqual(self.t.status().state(), 'cancelled')
        # the cancel file is still there: the next run would stop at once
        self.assertTrue((self.t.root / 'control' / 'cancel').is_file())
        jobs.clear_cancel(self.t.status_dirs)
        self.assertFalse((self.t.root / 'control' / 'cancel').is_file())

    def test_a_killed_run_is_lost(self):
        job = jobs.Job(self.fake(), self.t.logs, 'run')
        self.assertTrue(wait(lambda: self.t.status() is not None))
        job.p.kill()
        job.p.wait(timeout=30)
        self.assertEqual(self.t.status().state(), 'lost')

    def test_errors_and_environment(self):
        job = jobs.Job([C.TOOL, 'run', '--task', str(self.dir / 'none')], self.t.logs, 'run')
        self.assertEqual(job.p.wait(timeout=60), 2)
        self.assertTrue(job.error() and not job.error().startswith('{'))
        self.assertEqual(jobs.message('x\n{"message": "m"}\nlast'), 'm')
        self.assertEqual(jobs.message('x\nlast\n'), 'last')
        with mock.patch.object(jobs.site, 'load', lambda: {'ui_environment': {'VCO_UI_T1': 'a', 'HOME': 'b'}}):
            env = jobs.environment()
        self.assertEqual((env['VCO_UI_T1'], env['HOME']), ('a', os.environ['HOME']))


@unittest.skipUnless(os.environ.get('DISPLAY'), 'needs an X display')
class Window(Folder):
    answers = {}

    def setUp(self):
        super().setUp()
        from vco_studio.autodesign.ui.app import App
        self.App, self.roots = App, []
        patch = mock.patch.object(M, 'recent_file', lambda: self.dir / 'recent.json')
        patch.start()
        self.addCleanup(patch.stop)
        self.apps = []
        self.addCleanup(lambda: [(a.root.after_cancel(a.after), a.root.destroy()) for a in self.apps if a.root in self.roots])

    def open(self, missing=(), **kw):
        import tkinter as tk
        real = jobs.query

        def query(argv, timeout=180):
            key = tuple(argv)
            if key not in self.answers:                      # the installed parts do not change between the tests
                self.answers[key] = json.dumps(real(argv, timeout))
            doc = json.loads(self.answers[key])
            if argv[1] == 'describe':
                for part in missing:
                    doc['capabilities'][part]['installed'] = False
            return doc
        with mock.patch.object(jobs, 'query', query):
            root = tk.Tk()
            self.roots.append(root)
            app = self.App(root, **kw)
            self.apps.append(app)
            self.assertTrue(self.until(app, lambda: app.about))
        return app

    def until(self, app, ready):
        def step():
            app.pump()
            app.root.update()
            time.sleep(0.02)
        return wait(ready, step=step)

    def close(self, app, answer=True):
        with mock.patch('vco_studio.autodesign.ui.app.confirm', return_value=answer) as ask:
            app.close()
        if answer:
            self.roots.remove(app.root)
        return ask.called

    def tabs(self, app):
        return [app.nb.tab(t, 'text') for t in app.nb.tabs() if app.nb.tab(t, 'state') != 'hidden']

    def test_what_is_not_installed_is_not_shown(self):
        app = self.open()
        self.assertIn('交付', self.tabs(app))
        self.assertTrue(app.x_bar.b['studio'].winfo_manager())
        app = self.open(missing=('delivery_chain', 'design_studio'))
        self.assertNotIn('交付', self.tabs(app))
        self.assertFalse(app.x_bar.b['studio'].winfo_manager())
        self.assertTrue(app.entries['tol_pct'].instate(['disabled']))
        # a new task is then a cell of autosize
        app.f['parent'].set(str(self.dir))
        app.t_struct.selection_set('class_b/nmos')
        app.root.update()
        app.f['pdk'].set('demo_a')
        self.assertEqual(app.f['name'].get(), 'demo_a_class_b_nmos_f10_p5')
        app.create()
        self.assertTrue(self.until(app, lambda: app.listing))
        self.assertEqual((app.task.kind, app.first_cell_run()), ('cell', True))
        self.assertEqual({s['id'] for s in app.stages()}, {s['id'] for s in T.stages('design')})

    def test_new_task_run_close_reopen_cancel(self):
        app = self.open()
        app.f['parent'].set(str(self.dir))
        app.t_struct.selection_set('class_b/nmos')
        app.root.update()
        app.f['pdk'].set('demo_a')
        app.create()
        self.assertTrue(self.until(app, lambda: app.listing), app.form_msg.cget('text'))
        t = app.task
        self.assertEqual((t.kind, app.b_start.cget('text'), app.now.cget('text')), ('task', '开始运行', '还没有运行；检查右边的设置，然后开始'))
        self.assertFalse(app.d_buttons['freeze'].instate(['!disabled']))         # nothing to freeze yet
        app.skip_vars['twof'].set(True)
        fake = [sys.executable, '-c', FAKE, '--task', str(t.root)]
        with mock.patch.object(C, 'start', return_value=fake) as start:
            app.b_start.invoke()
        self.assertEqual(start.call_args[0], (t, 'explore', ['twof'], {}, (), {}))
        pid = app.job.p.pid
        self.assertTrue(self.until(app, lambda: (app.refresh(), app.status and app.status.live)[1]))
        self.assertTrue(app.b_start.instate(['disabled']) and app.b_cancel.instate(['!disabled']))
        self.assertTrue(self.close(app, answer=False))                         # the question, answered with no
        proc = app.job.p
        self.assertTrue(self.close(app))
        self.assertIsNone(proc.poll())
        app = self.open(task=str(t.root))
        self.assertTrue(self.until(app, lambda: app.listing))
        self.assertEqual((app.status.state(), app.status.doc['pid'], app.job), ('running', pid, None))
        self.assertTrue(app.skip_vars['twof'].get())                           # what the design state has
        app.b_cancel.invoke()
        self.assertEqual(app.now.cget('text'), '正在取消：等正在跑的求解器停下…')
        self.assertEqual(proc.wait(timeout=30), 3)
        app.refresh()
        self.assertEqual((app.status.state(), app.b_start.cget('text'), app.b_start.instate(['!disabled'])), ('cancelled', '继续运行', True))
        self.assertFalse(self.close(app))                                      # nothing runs: no question

    def test_a_run_that_does_not_begin(self):
        t = self.task()
        app = self.open(task=str(t.root))
        self.assertTrue(self.until(app, lambda: app.listing))
        with mock.patch.object(C, 'start', return_value=[sys.executable, '-c', 'import sys; sys.exit("no licence")']):
            app.start()
        self.assertTrue(self.until(app, lambda: (app.refresh(), app.start_error)[1]))
        self.assertEqual(app.now.cget('text'), '没有开始：no licence')
        self.assertTrue(app.b_start.instate(['!disabled']))

    def test_the_stop_that_is_behind_is_refused(self):
        t = self.task(nxt='regress')
        app = self.open(task=str(t.root))
        self.assertTrue(self.until(app, lambda: app.listing))
        with mock.patch.object(jobs, 'Job') as job:
            app.start()
        self.assertFalse(job.called)
        self.assertIn('已经做过', app.now.cget('text'))
        with mock.patch.object(C, 'start', return_value=[sys.executable, '-c', '']) as start:
            app.d_buttons['freeze'].invoke()
        self.assertEqual(start.call_args[0][1], 'freeze')

    def test_it_fits_a_small_screen(self):
        app = self.open()
        app.open_task(self.task().root)
        self.assertTrue(self.until(app, lambda: app.listing))
        app.root.geometry('1366x728')
        for key, page in app.pages.items():
            app.goto(key)
            app.root.update()
            self.assertLessEqual(page.winfo_reqwidth(), 1366 - 20, key)
            self.assertLessEqual(app.root.winfo_reqheight(), 728, key)


class Rules(unittest.TestCase):
    def sources(self):
        return {p.name: p.read_text(encoding='utf-8') for p in UI.glob('*.py')}

    def test_the_flow_does_not_know_the_window_and_the_window_only_the_kernel(self):
        for p in (ROOT / 'vco_studio').rglob('*.py'):
            if UI in p.parents or p.name == 'autodesign_cli.py':
                continue
            for node in ast.walk(ast.parse(p.read_text(encoding='utf-8'))):
                if isinstance(node, ast.ImportFrom):
                    names = [(node.module or '')] + ['%s.%s' % (node.module or '', a.name) for a in node.names]
                    self.assertFalse('autodesign.ui' in ' '.join(names) or p.parent == UI.parent and 'ui' in {n.strip('.') for n in names}, p)
        for name, text in self.sources().items():
            for node in ast.walk(ast.parse(text)):
                if isinstance(node, ast.ImportFrom) and node.level > 1:
                    self.assertTrue(node.level == 3 and node.module.split('.')[0] == 'kernel', (name, node.lineno))

    def test_texts(self):
        """No mark that a Tk without Xft draws wrong (app.apply_theme), and nothing of the option that goes away."""
        for name, text in self.sources().items():
            self.assertNotIn('measure_entry', text)
            for node in ast.walk(ast.parse(text)):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    self.assertNotRegex(node.value, '[。、（）]', (name, node.lineno))


if __name__ == '__main__':
    unittest.main()
