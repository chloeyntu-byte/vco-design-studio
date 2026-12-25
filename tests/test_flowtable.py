"""The flow table (vco_studio/autodesign/flowtable.py): the data table of the design steps (stage, skippable, strategy slots, decision
-> next step), the engine's lookup with the explicit return stack, skip requests, states written before the table."""
import fixture_env  # noqa: F401
import inspect
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vco_studio.autodesign import cellflow, flowtable as T, steps  # noqa: E402

PLAN = {'prepare': ['spec', 'select', 'pdk', 'seed'], 'tank': ['bank', 'presize'], 'core': ['realize', 'equalize', 'codes'],
        'qualify': ['gain', 'pvt', 'recover'], 'harmonic': ['twof'], 'review': ['multistart', 'alternatives', 'explore'],
        'deliver': ['regress', 'calibrate', 'converge', 'freeze', 'schematic', 'tb', 'maestro', 'verify', 'deliver'],
        'learn': ['learn']}


def flow(st):
    return cellflow.CellFlow(tempfile.gettempdir(), tempfile.gettempdir(), st, None, lambda *a: None)


class Table(unittest.TestCase):
    def test_table_is_consistent(self):
        self.assertEqual(T.check(), [])

    def test_stages_and_execution_order(self):
        self.assertEqual({s['id']: sorted(s['steps']) for s in T.stages('full')}, {k: sorted(v) for k, v in PLAN.items()})
        self.assertEqual([s['id'] for s in T.STAGES], list(PLAN))
        # the execution order: gain and pvt before the review and the 2f step (flow option checks_first)
        self.assertEqual(T.CELL, ('seed', 'bank', 'presize', 'realize', 'equalize', 'codes', 'gain', 'pvt', 'multistart', 'twof',
                                  'recover', 'alternatives', 'explore'))
        self.assertEqual(cellflow.ALL_STEPS, T.ORDER)
        self.assertEqual(T.CHAINS['design'], ('spec', 'select') + T.CELL + ('learn',))

    def test_every_row_has_its_step_function_and_labels(self):
        for r in T.TABLE + T.SIDE:
            self.assertTrue(callable(getattr(cellflow.CellFlow, '_s_' + r['id'], None)), r['id'])
            self.assertTrue(r['label']['zh'] and r['label']['en'], r['id'])
            self.assertIn(r['id'], steps.CONTRACTS)
            # no step function takes a skip option: skipping is the engine's (flow table `skippable`)
            self.assertNotIn('skip', inspect.signature(getattr(cellflow.CellFlow, '_s_' + r['id'])).parameters, r['id'])

    def test_every_step_declares_and_owns_its_judgement(self):
        for r in T.TABLE + T.SIDE:
            # the judgement of a step is its own method next to its step function; the engine only dispatches
            self.assertTrue(callable(getattr(cellflow.CellFlow, '_o_' + r['id'], None)), r['id'])
            self.assertTrue(r['verdicts'] and r['diagnosis'] is not None, r['id'])
        self.assertEqual(T.row('pvt')['verdicts'][:4], ('pass', 'band_short', 'gain_short', 'band_gain_short'))
        self.assertEqual(T.declared('pvt', 'pass', ['PVT_BAND_SHORT', 'PVT_TR_ROUNDS_EXHAUSTED']), [])
        self.assertEqual(T.declared('pvt', 'nope', ['GAIN_LOW']), ['verdict nope', 'code GAIN_LOW'])
        self.assertEqual(T.declared('codes', 'constraint_fail', ['TR_SHORT', 'P_HIGH', 'NO_START']), [])
        self.assertEqual(T.declared('regress', 'covers', ['ANYTHING']), [])      # chain steps: their module's own
        self.assertEqual(T.describe('gain')['verdicts'], ['pass', 'short', 'unchecked'])
        import inspect as _i
        src = _i.getsource(cellflow.outcome)
        self.assertNotIn("name ==", src)                                         # no per-step branch in the engine
        f = flow({'stage': 'candidate', 'cur': {}, 'record': {}})
        self.assertEqual(cellflow.outcome(f, 'bank'), {'verdict': 'skipped', 'diagnosis': [], 'output': {'bank_pretune': None, 'parameters': None}})
        self.assertEqual(cellflow.outcome(f, 'no_such_step'), {'verdict': None, 'diagnosis': [], 'output': {}})

    def test_skippable_steps(self):
        skippable = [n for n in T.ORDER if T.skippable(n)]
        self.assertEqual(skippable, ['select', 'pdk', 'bank', 'presize', 'equalize', 'pvt', 'multistart', 'twof', 'recover',
                                     'explore', 'schematic', 'tb', 'maestro', 'verify', 'learn'])
        self.assertEqual(T.check_skip(['twof', 'multistart']), ['multistart', 'twof'])
        for bad in (['seed'], ['codes'], ['gain'], ['nope'], ['twof', 'realize']):
            with self.assertRaises(ValueError):
                T.check_skip(bad)
        with self.assertRaises(steps.StepRefused):
            steps.skip_setting('twof,seed')
        self.assertEqual(steps.skip_setting('none'), {})
        s = steps.skip_setting('twof, multistart', reason='demo')
        self.assertEqual(sorted(s), ['multistart', 'twof'])
        self.assertEqual(s['twof'], {'by': 'user', 'source': 'launch run --skip', 'reason': 'demo'})

    def test_targets_and_chain(self):
        self.assertEqual(T.target('bank', 'tuned'), 'presize')
        self.assertEqual(T.target('presize', 'infeasible'), T.END)
        self.assertEqual(T.target('gain', 'points'), 'call:pvt')
        self.assertEqual(T.target('pvt', 'return'), T.RETURN)
        self.assertEqual(T.target('pvt', 'redesign'), 'bank')
        self.assertEqual(T.target('regress', 'covers'), T.NEXT)
        with self.assertRaises(T.FlowTableError):
            T.target('bank', 'no_such_decision')
        self.assertEqual(T.chain_next('full', 'select'), 'pdk')
        self.assertEqual(T.chain_next('design', 'select'), 'seed')
        self.assertEqual(T.chain_next('full', 'explore'), 'regress')
        self.assertEqual(T.chain_next('design', 'explore'), 'learn')
        self.assertIsNone(T.chain_next('cell', 'explore'))
        self.assertIsNone(T.chain_next('full', 'learn'))
        self.assertEqual(T.EARLY_END, {'full': 'learn', 'design': 'learn', 'cell': None})


class Routing(unittest.TestCase):
    """cellflow.CellFlow._route: the lookup, call / return through the return stack."""

    def test_plain_and_chain(self):
        f = flow({'stage': 'candidate'})
        self.assertEqual(f._route('bank', 'tuned'), 'presize')
        self.assertEqual(f._route('presize', 'infeasible'), cellflow.END)
        f = flow({'stage': 'task', 'task': {'chain': 'design'}})
        self.assertEqual(f._route('select', 'given'), 'seed')
        f = flow({'stage': 'task', 'task': {'chain': 'full'}})
        self.assertEqual(f._route('select', 'ranked'), 'pdk')
        self.assertEqual(f._route('deliver', 'complete'), 'learn')
        self.assertIsNone(f._route('learn', 'planned'))

    def test_call_and_return(self):
        f = flow({'stage': 'candidate'})
        f._r_gain = lambda frame: 'review' if frame['resume'] == 'review' else 'base_done'
        self.assertEqual(f._route('gain', ('points', {'resume': 'review'})), 'pvt')
        self.assertEqual(f.st['return_stack'], [{'resume': 'review', 'step': 'gain', 'called': 'pvt'}])
        self.assertEqual(f._frame('pvt')['resume'], 'review')
        self.assertEqual(f._route('pvt', 'return'), 'multistart')        # gain resumes: its row maps 'review'
        self.assertEqual(f.st['return_stack'], [])
        # recover calls pvt in both scopes
        self.assertEqual(f._route('recover', ('points', {'resume': 'candidate'})), 'pvt')
        self.assertEqual(f._route('pvt', 'return'), 'alternatives')
        f.st['stage'] = 'final'
        self.assertEqual(f._route('recover', ('points', {'resume': 'final'})), 'pvt')
        self.assertEqual(f._route('pvt', 'return'), 'explore')

    def test_a_called_step_that_goes_elsewhere_drops_its_frame(self):
        f = flow({'stage': 'candidate'})
        f._route('gain', ('points', {'resume': 'review'}))
        self.assertEqual(f._route('pvt', 'redesign'), 'bank')            # the candidate restarts: nothing to return to
        self.assertEqual(f.st['return_stack'], [])

    def test_return_without_a_frame_uses_the_scope_default(self):
        f = flow({'stage': 'final'})
        self.assertEqual(f._route('pvt', 'return'), 'explore')
        f = flow({'stage': 'candidate'})
        f._r_gain = lambda frame: {'post_base': 'base_short'}[frame['resume']]
        self.assertEqual(f._route('pvt', 'return'), 'recover')

    def test_legacy_state_registers_become_frames(self):
        for ret, frame in (('review', {'step': 'gain', 'resume': 'review'}), ('post_base', {'step': 'gain', 'resume': 'post_base'}),
                           ('alternatives', {'step': 'recover', 'resume': 'candidate'}),
                           ('explore', {'step': 'recover', 'resume': 'final'})):
            st = cellflow._migrate({'stage': 'candidate', 'next': 'pvt', 'pvt_return': ret, 'after_cell': 'regress'})
            self.assertEqual(st['return_stack'], [dict(frame, called='pvt')])
            self.assertNotIn('pvt_return', st)
            self.assertNotIn('after_cell', st)
        st = cellflow._migrate({'stage': 'candidate', 'next': 'gain', 'pvt_return': 'review'})      # a stale register
        self.assertEqual(st['return_stack'], [])
        st = cellflow._migrate({'stage': 'candidate', 'next': 'bank'})
        self.assertEqual(st['return_stack'], [])


class Cli(unittest.TestCase):
    def test_step_list_groups_by_stage(self):
        out = json.loads(subprocess.run([str(ROOT / 'launch'), 'step', 'list'], stdout=subprocess.PIPE, text=True, check=True).stdout)
        self.assertEqual([s['id'] for s in out['stages']], list(PLAN))
        self.assertEqual({s['id']: sorted(x['step'] for x in s['steps']) for s in out['stages']},
                         {k: sorted(v) for k, v in PLAN.items()})
        self.assertEqual(out['order'], list(T.ORDER))
        twof = next(x for s in out['stages'] for x in s['steps'] if x['step'] == 'twof')
        self.assertEqual((twof['stage'], twof['skippable'], twof['slots']), ('harmonic', True, ['harmonic_2f', 'component:bank', 'component:aux_bank']))
        self.assertEqual(twof['label'], {'zh': '2f 设计', 'en': '2f step'})
        out = json.loads(subprocess.run([str(ROOT / 'launch'), 'step', 'list', '--chain', 'design'], stdout=subprocess.PIPE,
                                        text=True, check=True).stdout)
        self.assertNotIn('deliver', [s['id'] for s in out['stages']])

    def test_step_show_has_the_flow_row(self):
        out = json.loads(subprocess.run([str(ROOT / 'launch'), 'step', 'show', 'pvt'], stdout=subprocess.PIPE, text=True,
                                        check=True).stdout)
        self.assertEqual(out['flow']['stage'], 'qualify')
        self.assertTrue(out['flow']['skippable'])
        self.assertEqual(out['flow']['next']['return'], '@return')
        self.assertEqual(out['flow']['next']['redesign'], 'bank')

    def test_run_refuses_a_step_that_cannot_be_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            p = subprocess.run([str(ROOT / 'launch'), 'run', '--design', d, '--skip', 'seed,twof'], stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True)
        self.assertEqual(p.returncode, 2)
        self.assertIn('cannot be skipped: seed', p.stderr)


if __name__ == '__main__':
    unittest.main()
