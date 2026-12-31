"""The replaceable parts of a design in the automatic design: slots[] (vco_studio/autodesign/components.py), the strategies
of the slots `component:<role>` (strategies.py) and what the flow does with a part it cannot handle."""
import fixture_env  # noqa: F401 - test bindings, no user site
from fixture_env import needs_packs
import ast
import copy
import io
import json
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import test_autosize_synthetic as SA
from vco_studio import cli
from vco_studio.autodesign import (aux_bank_binary, autosize as A, bank_binary, cellflow, components as C, flowtable as T,
                                   gainmodel, steps, strategies as X, tail_r_binary)
from vco_studio.kernel import catalog, packaged_file
from vco_studio.kernel.generator import generate, make_graph

ROOT = Path(__file__).resolve().parents[1]
CELL = {'pdk': 'demo_a', 'family': 'class_b', 'variant': 'nmos', 'f0_hz': 10e9, 'p_cap_mw': 5.0, 'tr_min': 0.10, 'main_bits': 4,
        'q_target': 15, 'pvt': False}
SLOTS = C.slots                       # the real reader, for the tests that replace it


def folder(case):
    d = tempfile.mkdtemp(prefix='parts-')
    case.addCleanup(shutil.rmtree, d, True)
    return Path(d)


def with_impl(role, impl):
    """slots() of a design whose part `role` is another implementation (a kind of array a generator may bring)."""
    def slots(project, graph=None):
        found = copy.deepcopy(SLOTS(project, graph))
        for s in found:
            if s['role'] == role:
                s['impl'] = impl
        return found
    return mock.patch.object(C, 'slots', slots)


class DemoBank(X.Bank):
    """An array of another kind: its switches and bias resistors are fixed, nothing is measured."""
    name = 'bank.demo'
    doc = 'test array with fixed switches'

    def pretune(self, ex, project, cell, tag):
        project['parameters'][C.knob(project, C.BANK, 'switch_width')] = 0.8
        return {'chosen': {'bank_switch_scale': 0.8}, 'demo': tag}


class Registered(unittest.TestCase):
    """Undoes what a test registers or overrides."""
    def setUp(self):
        saved = {slot: dict(reg) for slot, reg in X._REG.items()}

        def back():
            X._USE.clear()
            for slot, reg in saved.items():
                X._REG[slot].clear()
                X._REG[slot].update(reg)
        self.addCleanup(back)


class Reader(unittest.TestCase):
    def test_a_project_gives_the_slots_of_its_packaged_design(self):
        """What an old design directory (no slots[]) or a project in memory is read as."""
        seen = set()
        for fam in catalog.list_studio_families():
            for v in fam['variants']:
                for style in (None, 'binary', 'thermometer'):
                    p = catalog.default_project(fam['id'], v['id'])
                    if style:
                        if C.find(p, C.TAIL) is None:
                            continue
                        p['tail_r'] = {'r_lsb_ohm': 8, 'style': style}
                    graph, resolved = make_graph(copy.deepcopy(p))
                    doc = packaged_file.build(graph, resolved['binding'], resolved)
                    want = [{k: x for k, x in s.items() if k not in ('modules', 'nets')} for s in doc['slots']
                            if s['role'] in (C.BANK, C.AUX, C.TAIL)]
                    got = [{k: x for k, x in s.items() if k not in ('modules', 'nets')} for s in C.slots(p)]
                    self.assertEqual(got, want, (fam['id'], v['id'], style))
                    seen |= {s['impl'] for s in got}
        aux = {'aux_bank.binary'} if len(catalog.list_studio_families()) > 1 else set()      # Class-B has no auxiliary bank
        self.assertEqual(seen, {'bank.binary', None, 'tail_r.binary', 'tail_r.thermometer'} | aux)

    def test_codes_follow_the_register(self):
        binary = {'name': 'main', 'bits': 4, 'encoding': 'binary', 'polarity': 'zero_all_on'}
        self.assertEqual((C.codes(binary), C.three(binary)), (list(range(16)), (0, 8, 15)))
        self.assertEqual(C.three(dict(binary, polarity='zero_all_off')), (15, 8, 0))
        lines = dict(binary, bits=64, encoding='thermometer')
        self.assertEqual((len(C.codes(lines)), C.three(lines)), (65, (0, 32, 64)))
        with self.assertRaisesRegex(C.Unsupported, 'gray'):
            C.codes(dict(binary, encoding='gray'))
        for bits in (3, 4, 5):
            p = catalog.default_project('class_b', 'nmos')
            p['registers']['main']['bits'] = bits
            self.assertEqual(X.bank(p).codes(p), (0, 2 ** (bits - 1), 2 ** bits - 1))

class Choice(Registered):
    def test_use_and_declaration(self):
        X.register('component:bank', DemoBank())
        p = catalog.default_project('class_b', 'nmos')
        use = X.parse_use(['component:bank=bank.demo', 'component:tail_r=none'])
        X.validate_use('class_b', 'nmos', use)
        X.activate('class_b', 'nmos', use)
        self.assertEqual(X.bank(p).name, 'bank.demo')
        self.assertIsNone(X.component(C.TAIL, p, open_slot=True))
        self.assertEqual(X.parts(p), {'main': 'bank.demo', 'tail_r': None})
        rec = X.recipe('class_b', 'nmos')
        self.assertEqual({k: v for k, v in X.record(rec).items() if k in X.COMPONENTS},
                         {'component:bank': 'bank.demo', 'component:tail_r': 'none'})
        X.activate('class_b', 'nmos', None)
        self.assertEqual(X.bank(p).name, 'bank.binary')
        for bad in ('component:bank=none', 'component:bank=bank.nope', 'component:tank=x'):
            with self.assertRaises(ValueError):
                X.validate_use('class_b', 'nmos', X.parse_use([bad]))
        r = X.normalize({'strategies': {'component:bank': 'bank.demo'}}, 'x', 'y')       # a recipe may state it as well
        self.assertEqual(r['strategies']['component:bank'], {'name': 'bank.demo', 'source': 'pack'})

    def test_a_pack_brings_the_strategy_of_its_array(self):
        """An implementation nothing in the process knows: the hooks module of the family's pack is imported once more."""
        p = catalog.default_project('class_b', 'nmos')
        with with_impl('bank', 'bank.demo'):
            with mock.patch.object(X, '_load_pack_code') as hooks, self.assertRaisesRegex(C.Unsupported, 'no component:bank strategy'):
                X.bank(p)
            hooks.assert_called_with('class_b')
            with mock.patch.object(X, '_load_pack_code', side_effect=lambda family: X.register('component:bank', DemoBank())):
                self.assertEqual(X.bank(p).name, 'bank.demo')

    def test_method_tables(self):
        class Half(X.Component):
            name = 'bank.half'
        with self.assertRaisesRegex(ValueError, 'lacks pretune'):
            X.register('component:bank', Half())
        self.assertEqual(T.COMPONENTS, X.COMPONENTS)
        row = X.describe_parts('component:tail_r')
        self.assertEqual((row['role'], row['none']), ('tail_r', True))
        self.assertEqual({x['impl'] for x in row['implementations']}, {'tail_r.binary', 'tail_r.thermometer'})
        text = (ROOT / 'docs' / 'PACKS.md').read_text(encoding='utf-8')
        for slot in X.COMPONENTS:
            for method in X.METHODS[slot]:
                self.assertIn('`%s' % method, text, (slot, method))

class Flow(Registered):
    """The flow on the synthetic oscillator (test_autosize_synthetic): another array without a change of the flow code."""
    def design(self, **kw):
        cells = SA.SyntheticAutosize()
        with mock.patch.object(bank_binary, '_bank_pretune', side_effect=AssertionError('the binary pre-tune')) as binary:
            # run_cell replaces the binary pre-tune itself; the demo array must not reach it
            rec, calls = cells.run_cell('class_b', 'nmos', cell_over=CELL, **kw)
        self.assertFalse(binary.called)
        return rec, calls

    def test_another_array_needs_a_registered_strategy_only(self):
        X.register('component:bank', DemoBank())
        with with_impl('bank', 'bank.demo'):
            rec, calls = self.design()
        self.assertIn(rec['status'], ('pass', 'constraint_fail'))
        self.assertTrue(calls)
        self.assertEqual(rec['components'], {'main': 'bank.demo', 'tail_r': 'tail_r.binary'})
        self.assertEqual(rec['design']['parameters']['bank_switch_scale'], 0.8)
        self.assertIn('demo', json.dumps(rec['bank_pretune'] if 'bank_pretune' in rec else rec))

    def test_a_part_without_a_strategy_stops_the_step_that_needs_it(self):
        out = folder(self) / 'cell'
        with with_impl('bank', 'bank.ft'):
            flow = cellflow.CellFlow.create(dict(CELL), out, log=lambda *a: None, lock_command=[])
            self.assertEqual(flow.run_step('seed')['status'], 'ok')            # the seed step does not design the bank
            before = (out / 'design' / 'state.json').read_bytes()
            with self.assertRaisesRegex(cellflow.StepRefused, 'step bank: bank main .*unsupported bank.ft, no component:bank strategy'):
                flow.run_step('bank')
        self.assertEqual((out / 'design' / 'state.json').read_bytes(), before)
        self.assertEqual([d.name for d in sorted((out / 'design' / 'steps').iterdir())], ['001-seed'])
        self.assertFalse((out / 'autosize.json').exists())
        # with the strategy registered the same state goes on
        X.register('component:bank', DemoBank(), 'bank.ft')
        with with_impl('bank', 'bank.ft'):
            flow = cellflow.CellFlow.load(out / 'design', log=lambda *a: None)
            self.assertEqual((flow.run_step('bank')['status'], flow.st['next']), ('ok', 'presize'))

    def test_exit_code_of_an_unsupported_part(self):
        out = folder(self) / 'cell'
        err = io.StringIO()
        argv = ['autosize', '--pdk', 'demo_a', '--family', 'class_b', '--variant', 'nmos', '--f0-ghz', '10', '--power-mw', '5',
                '--no-seed', '--output', str(out)]
        with with_impl('bank', 'bank.ft'), redirect_stderr(err), redirect_stdout(io.StringIO()):
            code = cli.main(argv)
        self.assertEqual(code, 2, err.getvalue())
        self.assertIn('no component:bank strategy', err.getvalue())
        self.assertFalse((out / 'autosize.json').exists())
        self.assertEqual(list(out.glob('b0*')) + list(out.glob('s0*')), [])
        with with_impl('bank', 'bank.ft'), redirect_stderr(io.StringIO()) as err, redirect_stdout(io.StringIO()):
            code = cli.main(['run', '--design', str(out / 'design')])           # the state stays at the refused step
        self.assertEqual((code, json.loads((out / 'design' / 'state.json').read_text())['next']), (2, 'bank'), err.getvalue())

    def test_the_recovery_runs_the_stage_of_the_chosen_strategy(self):
        seen = []

        class Stage(tail_r_binary.BinaryTail):
            name = 'tail_r.demo'

            def applicable(self, ctx):
                return None

            def stage(self, *args):
                seen.append(len(args))
                return None
        X.register('component:tail_r', Stage())
        for use, runs in ((['component:tail_r=tail_r.demo'], 1), (['component:tail_r=none'], 0)):
            seen.clear()
            X.activate('class_b', 'nmos', X.parse_use(use))
            (ev, p, cds, info), ex, calls, two_f = SA.GainRecovery().recovery()
            self.assertEqual(len(seen), runs, use)
            if not runs:
                self.assertIn('component:tail_r=none', json.dumps(info['knobs_not_applicable']))
                self.assertNotIn('stage_knobs', info)

class NoKindInTheFlow(unittest.TestCase):
    """The step code asks for a role: no register name decides what a part is, and no module of a binary array is called
    past its strategy."""
    FILES = ('autosize', 'cellflow', 'flowtable', 'steps', 'gainmodel', 'pvtdesign')
    MOVED = ('_bank_pretune', '_aux_calibrate', '_aux_size', '_aux_tracks_tank', '_aux_loads_tank', '_keep_aux_switch',
             '_tail_stage', '_tail_points', '_tail_plan', '_tail_verify')

    def test_register_names(self):
        bad = []
        for name in self.FILES:
            tree = ast.parse((ROOT / 'vco_studio' / 'autodesign' / (name + '.py')).read_text(encoding='utf-8'))
            for x in ast.walk(tree):
                if isinstance(x, ast.Compare) and any(isinstance(o, (ast.In, ast.NotIn, ast.Eq, ast.NotEq)) for o in x.ops):
                    words = {e.value for e in [x.left] + x.comparators if isinstance(e, ast.Constant)}
                    if words & {'main', 'aux', 'tail'} and 'chosen' not in ast.dump(x):
                        bad.append('%s.py:%d compares a register name' % (name, x.lineno))
                if isinstance(x, ast.Subscript) and isinstance(x.value, ast.Subscript) and isinstance(x.slice, ast.Constant) \
                        and isinstance(x.value.slice, ast.Constant) and x.value.slice.value == 'registers':
                    bad.append('%s.py:%d reads registers[%r]' % (name, x.lineno, x.slice.value))
                if isinstance(x, ast.Attribute) and x.attr in self.MOVED or isinstance(x, ast.Name) and x.id in self.MOVED:
                    bad.append('%s.py:%d calls a part past its strategy' % (name, x.lineno))
        self.assertEqual(bad, [])

if __name__ == '__main__':
    unittest.main()
