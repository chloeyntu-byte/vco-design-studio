"""The layers of data/ownership.json: imports, the command registry, and Design Studio without its optional parts."""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = 'vco_studio'
FAMILY, VARIANT = 'hegazi', 'tail'

# run in a child: the modules of the given layers cannot be imported
ABSENT = '''
import importlib.abc, json, sys
sys.path.insert(0, %(root)r)
layers = json.load(open(%(root)r + '/data/ownership.json'))['layers']
rows = [layers[name] for name in sys.argv[1].split(',')]
gone = {'vco_studio.' + m for row in rows for m in row['modules'] + [row['folder']] * ('folder' in row)}
class Missing(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path, target=None):
        if name in gone:
            raise ModuleNotFoundError('No module named %%r' %% name, name=name)
sys.meta_path.insert(0, Missing())
''' % {'root': str(ROOT)}
CLI = ABSENT + 'from vco_studio import cli\nsys.exit(cli.main(sys.argv[2:]))\n'
GUI = ABSENT + '''
import tkinter as tk
from pathlib import Path
from vco_studio.studio.ui import StudioApp
root = tk.Tk()
app = StudioApp(root, runtime=Path(sys.argv[2]))
for page in app.pages.tabs():
    app.pages.select(page)
    root.update()
app.reload_families()
root.update()
print('families', len(app.families))
root.destroy()
'''
# the tank scan with the engine stubbed: everything around the Spectre runs as installed
SCAN = ABSENT + '''
sys.path.insert(0, %r)
import test_flow_records as TF
from vco_studio.kernel import catalog, tailres
from vco_studio.measure import pvtcond
from vco_studio.measure import scan, tank_command, tools
tools.identity = lambda tool: {'version': '1.3', 'root': '/nonexistent'}
seen = []
def run(design, codes, **kw):
    seen.append(kw['lock'])
    return {'codes': [TF.entry_of(TF.engine_point(8e9 + 1e8 * c), code=c) for c in codes], 'rows': [], 'cancelled': False, 'processes': 2, 'run_dir': None}
scan.scan = run
res = tank_command.tank_scan(catalog.default_project(%r, %r), sys.argv[2])
try:
    tailres.choose
except AttributeError as exc:
    print(json.dumps({'codes': len(res['codes']), 'evidence': res['evidence'], 'lock': seen, 'tailres': str(exc)}))
''' % (str(ROOT / 'tests'), FAMILY, VARIANT)
# automatic design present, delivery not installed: the delivery steps block, the binding check is skipped
NO_CHAIN = ABSENT + '''
from vco_studio.autodesign import cellflow
flow = object.__new__(cellflow.CellFlow)
flow.st = {'task': {}}
out = {'pdk': flow._s_pdk(), 'booked': flow.st['task']['chain_state']['pdk']['verdict'], 'blocked': []}
for step in (flow._s_regress, flow._s_deliver, lambda: flow._skip_tb('x')):
    try:
        step()
    except cellflow.StepBlocked as exc:
        out['blocked'].append(exc.diagnosis)
print(json.dumps(out))
'''
UPPER = 'autodesign,delivery'


# the table of `launch tank-scan` (schema vco.tankscan.v1): its readers find every key, null where a scan has no value
TANKSCAN_KEYS = ('schema', 'codes', 'f_lo_hz', 'f_hi_hz', 'center_hz', 'tr_pct', 'margin_lowest_code', 'gm_rp_lowest_code', 'gm_z21_min',
                 'evidence', 'engine', 'processes', 'runtime_s', 'detail', 'note')
TANKSCAN_CODE_KEYS = ('f_hz', 'Rp_diff_ohm', 'margin', 'gm_Rp_ext', 'gm_Z21_ext', 'Z21_ohm', 'gm_sum_ext_S', 'merged', 'dc_power_mw', 'valid',
                      'warning', 'breakdown')


def child(code, *args, gone=UPPER, env=None):
    return subprocess.run([sys.executable, '-c', code, gone, *map(str, args)], cwd=str(ROOT), stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, universal_newlines=True, timeout=600, env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1', **(env or {})))


class Layers(unittest.TestCase):
    def test_imports_follow_the_layers(self):
        out = subprocess.run([sys.executable, str(ROOT / 'tools' / 'check_imports.py')], stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(out.returncode, 0, out.stdout)

    def test_the_registry_names_the_commands_of_each_module(self):
        from vco_studio.kernel import cli_ext
        for name, module in cli_ext._modules():
            sub = argparse.ArgumentParser().add_subparsers()
            module.cli_register(sub)
            declared = set(dict(cli_ext.MODULES)[name])
            # postcal is registered for its help text only; cli.py hands it to the postcal module
            self.assertEqual(set(sub.choices) - {'postcal'}, declared, name)
        self.assertEqual({n for n, _ in cli_ext._modules()}, {n for n, _ in cli_ext.MODULES})

    def test_names_looked_up_at_run_time_are_the_present_ones(self):
        from vco_studio.kernel import cli_ext, toolrun
        names = [n for n, _ in cli_ext.MODULES + cli_ext.CORE] + [n for n, _ in (*toolrun.ADAPTERS.values(), *toolrun.SESSIONS.values())]
        for name in names:
            self.assertTrue((ROOT / 'vco_studio' / (name.replace('.', '/') + '.py')).is_file() and '.' in name, name)


class Solvers(unittest.TestCase):
    """The automatic design and the delivery measure through vco_studio/measure: no function of theirs starts a solver, builds
    a solver command or calls a measurement that does, except the ones listed here."""
    ALLOWED = {
        'autodesign/pvtdesign.py gain_at_z21_peak': 'the two-step loop gain a cell asks for with h1_no_osc_gain: z21_peak (measure/loopgain.py)',
        'delivery/chain.py _maestro_run': 'the delivery testbench on the Maestro back end of the TB Generator; run_tests drives its Spectre back end only',
        'delivery/postcal.py solve': 'the extracted netlist of the user is the DUT; run_tests builds its testbench from a generated design',
        'delivery/representative.py evaluate': 'the optional bank admittance for Cap Array Lab (measure/characterize.py) of the external optimizer',
        'delivery/stages.py _ModifiedExecutor.execute': 'post-layout simulation: the generated testbench with an extracted circuit.scs',
        'delivery/stages.py _execute_mc': 'Monte Carlo: one Spectre run holds every sample; a point of run_tests is one state',
        'delivery/stages.py _mc_worker': 'the bounded solver child of _execute_mc inside the simulation lock',
    }
    COMMANDS = {'simulate', 'loopgain', 'tank-scan', 'cm-test', 'cmr-design', 'bank-ac', 'representative'}

    @classmethod
    def markers(cls, node):
        """What in a function starts a solver itself."""
        import ast
        out = set()
        for x in ast.walk(node):
            if isinstance(x, ast.ImportFrom):
                module, names = x.module or '', {a.name for a in x.names}
                if module.endswith('kernel.simulator') and names & {'run', 'evaluate_candidate'}:
                    out.add('kernel.simulator')
                if module.endswith('measure.loopgain') or (module.endswith('measure.characterize') and 'bank_ac' in names):
                    out.add(module)
            elif isinstance(x, ast.Call):
                name = x.func.attr if isinstance(x.func, ast.Attribute) else getattr(x.func, 'id', None)
                if name == 'run_bounded' and any(k.arg == 'solver_kind' for k in x.keywords):
                    out.add('run_bounded')
            elif isinstance(x, ast.Constant) and x.value == 'psfascii':
                out.add('solver command')
            elif isinstance(x, ast.Attribute) and x.attr == 'run' and getattr(x.value, 'id', None) == 'tbgen':
                out.add('tbgen.run')
            elif isinstance(x, ast.List):
                words = {e.value for e in x.elts if isinstance(e, ast.Constant)}
                launch = any(isinstance(e, ast.Call) and getattr(e.func, 'attr', getattr(e.func, 'id', '')) == '_launch' for e in x.elts)
                if launch and words & cls.COMMANDS:
                    out.add('launch ' + ' '.join(sorted(words & cls.COMMANDS)))
        return out

    def survey(self, root, folders=('autodesign', 'delivery')):
        import ast
        found = {}
        for folder in folders:
            for path in sorted((root / folder).rglob('*.py')):
                tree = ast.parse(path.read_text(encoding='utf-8'))
                units = []
                for node in tree.body:
                    if isinstance(node, ast.ClassDef):
                        units += [('%s.%s' % (node.name, x.name) if hasattr(x, 'name') else node.name, x) for x in node.body]
                    else:
                        units.append((getattr(node, 'name', '<module>'), node))
                for name, node in units:
                    marks = self.markers(node)
                    if marks:
                        found.setdefault('%s %s' % (path.relative_to(root).as_posix(), name), set()).update(marks)
        return found

    def test_only_the_listed_functions_start_a_solver(self):
        found = self.survey(ROOT / 'vco_studio')
        self.assertEqual({k: sorted(v) for k, v in found.items() if k not in self.ALLOWED}, {},
                         'measure through vco_studio/measure (run_tests, scan), or list the function with its reason')
        self.assertEqual(sorted(set(self.ALLOWED) - set(found)), [], 'no longer needed: take it off the list')

    def test_the_survey_finds_a_solver_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'delivery' / 'x.py'
            path.parent.mkdir()
            path.write_text('def a():\n    from ..kernel.simulator import run\n    run(1)\n'
                            'def b(d):\n    run_bounded([_launch(), "simulate", d], d, 1, d)\n'
                            'class C:\n    def c(self):\n        return [x, "-format", "psfascii"]\n'
                            'def reads():\n    from ..kernel.simulator import psf_values\n    run_bounded(["virtuoso"], 1)\n')
            self.assertEqual(self.survey(Path(tmp), ('delivery',)),
                             {'delivery/x.py a': {'kernel.simulator'}, 'delivery/x.py b': {'launch simulate'}, 'delivery/x.py C.c': {'solver command'}})


class PublicNames(unittest.TestCase):
    def test_every_public_name_of_the_measure_layer_exists(self):
        from importlib import import_module
        from vco_studio import measure
        for name, items in measure.PUBLIC.items():
            module = import_module('vco_studio.measure.' + name)
            self.assertEqual([x for x in items if not hasattr(module, x)], [], name)


class Folders(unittest.TestCase):
    """A layer with a folder: its modules need no line in the table; old places forward."""
    FILES = {'__init__.py': '', 'base.py': 'X = 1\n', 'auto/__init__.py': '', 'auto/run.py': 'from .. import base\nY = 2\n'}

    def survey(self, **more):
        import importlib.util
        spec = importlib.util.spec_from_file_location('check_imports_under_test', str(ROOT / 'tools' / 'check_imports.py'))
        check = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(check)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        check.ROOT = Path(tmp.name)
        files = dict(self.FILES, **{'run.py': check.FORWARD % {'path': 'vco_studio/auto/run.py', 'package': '.auto', 'module': 'run'}})
        files.update(more)
        for name, text in files.items():
            path = check.ROOT / 'vco_studio' / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.package, self.check = check.ROOT / PACKAGE, check
        return check.survey({'layers': {'low': {'may_import': [], 'modules': ['base']},
                                        'high': {'may_import': ['low'], 'folder': 'auto', 'modules': []}}})

    def test_modules_of_the_folder_and_forwarding_files_need_no_line(self):
        self.assertEqual(self.survey(), ([], {}))

    def test_an_import_of_the_folder_counts_for_its_layer(self):
        for text in ('from .auto import run\n', 'from .auto.run import Y\n', 'import %s.auto.run\n' % PACKAGE):
            problems, edges = self.survey(**{'base.py': text})
            self.assertEqual((problems, list(edges)), ([], ['base -> auto.run']), text)
        self.assertEqual(self.survey(**{'base.py': "optional('auto.run')\n"}), ([], {}))

    def test_the_package_uses_the_new_place(self):
        for text in ('from . import run\n', 'from .run import Y\n', "optional('run')\n"):
            problems, _ = self.survey(**{'base.py': text})
            self.assertEqual(problems, ['base imports run by its old place, line 1'], text)

    def test_both_places_are_the_same_module(self):
        self.survey()
        code = ('import sys; sys.path.insert(0, {0!r}); import {1}.run as a; from {1} import run as b; from {1}.auto import run as c; '
                'from {1}.run import Y; assert a is b is c and Y == 2').format(str(self.package.parent), PACKAGE)
        subprocess.run([sys.executable, '-I', '-c', code], check=True)

    def test_the_rest_of_the_repository_uses_the_present_place(self):
        self.survey()
        root = self.package.parent
        old, new = 'by its old place', 'which does not exist'
        for text, found in (('from {0} import (base,\n    run as r)\n', old), ('import {0}.run\n', old), ('python -m {0}.run x\n', old),
                            ('see {0}/run.py:3\n', old), ("['-c', 'from {0} import run\\nrun.Y']\n", old), ('mock.patch("{0}.gone.Y")\n', new),
                            ('from {0} import base; import {0}.auto.run  # {0}/auto/run.py, other_{0}.run\n', None)):
            for name in ('tests/test_x.py', 'docs/X.md', 'CHANGELOG.md'):
                path = root / name
                path.parent.mkdir(exist_ok=True)
                path.write_text(text.format(PACKAGE))
                problems = self.check.old_places(root)
                self.assertEqual([p.split(' names ')[0] for p in problems], [name + ':1'] if found and name != 'CHANGELOG.md' else [], text)
                self.assertTrue(not problems or found in problems[0], problems)
                path.unlink()


class WithoutOptionalParts(unittest.TestCase):
    """Automatic design and delivery not installed: the manual flow is unchanged."""

    def test_design_files_are_the_same(self):
        from vco_studio.kernel import catalog, generator, packaged_file
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            project = catalog.default_project(FAMILY, VARIANT)
            (tmp / 'p.json').write_text(json.dumps(project))
            out = child(CLI, 'generate', tmp / 'p.json', '--output', tmp / 'g')
            self.assertEqual(out.returncode, 0, out.stderr[-2000:])
            generator.generate(project, tmp / 'full')
            for name in ('graph.json', 'packaged.json', 'circuit.scs'):
                self.assertEqual((tmp / 'g' / name).read_text(), (tmp / 'full' / name).read_text(), name)
            out = child(CLI, 'schematic', 'packaged', tmp / 'g', '--out', tmp / 'again.json')
            self.assertEqual(out.returncode, 0, out.stderr[-2000:])
            self.assertEqual((tmp / 'again.json').read_text(), (tmp / 'g' / 'packaged.json').read_text())

    def test_tank_scan_and_loopgain(self):
        for command in ('tank-scan', 'loopgain'):
            out = child(CLI, command, '--help')
            self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        with tempfile.TemporaryDirectory() as tmp:
            out = child(SCAN, tmp)
            self.assertEqual(out.returncode, 0, out.stderr[-2000:])
            d = json.loads(out.stdout.strip().splitlines()[-1])
            self.assertEqual((d['codes'], d['evidence']), (2, None))
            self.assertEqual(d['lock'], [False])                # the caller of the command holds the simulation lock
            self.assertIn('automatic design', d['tailres'])
            table = json.loads((Path(tmp) / 'tankscan.json').read_text())
            self.assertEqual((table['schema'], sorted(table['codes'])), ('vco.tankscan.v1', ['0', '15']))
            self.assertEqual(sorted(table), sorted(TANKSCAN_KEYS))
            self.assertEqual(sorted(table['codes']['0']), sorted(TANKSCAN_CODE_KEYS))

    def test_a_command_without_its_tool_says_so_before_it_writes(self):
        from vco_studio.kernel import catalog
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / 'p.json').write_text(json.dumps(catalog.default_project(FAMILY, VARIANT)))
            (tmp / 'site.json').write_text(json.dumps({'schema': 'vco.site.v1', 'kb': {'enabled': False}, 'tools': {}, 'sim_lock_command': []}))
            self.assertEqual(child(CLI, 'generate', tmp / 'p.json', '--output', tmp / 'g').returncode, 0)
            env = {'VCO_SITE': str(tmp / 'site.json')}
            for tool, argv, words in (
                    ('Tank Scan Lab 1.3', ('tank-scan', '--project', tmp / 'p.json'), '--at-z21-peak'),
                    ('VCO TB Generator 1.5', ('cm-test', '--project', tmp / 'p.json', '--codes', '0', '--f-ghz', '9'), 'tools.tbgen'),
                    ('VCO TB Generator 1.5', ('cmr-design', tmp / 'g', '--band-ghz', '17,20'), 'tools.tbgen')):
                out = child(CLI, *argv, '--output', tmp / 'out', env=env)
                self.assertEqual(out.returncode, 2, out.stderr[-2000:])
                error = json.loads(out.stderr.strip().splitlines()[-1])
                self.assertEqual(error['kind'], 'missing_dependency')
                self.assertIn(tool, error['message'])
                self.assertIn(words, error['message'])
                self.assertFalse((tmp / 'out').exists(), argv[0])
            out = child(CLI, 'tank-scan', '--project', tmp / 'p.json', '--output', tmp / 'out', '--engine', 'legacy', env=env)
            self.assertEqual(out.returncode, 2, out.stderr[-2000:])
            self.assertIn('was removed', out.stderr)
            self.assertFalse((tmp / 'out').exists())

    def test_delivery_steps_block_without_the_chain(self):
        out = child(NO_CHAIN, gone='delivery')
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        d = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertEqual((d['pdk'], d['booked']), ('skipped', 'skipped'))
        self.assertEqual(d['blocked'], [['NO_DELIVERY_CHAIN']] * 3)

    def test_describe_lists_only_what_can_run(self):
        out = child(CLI, 'describe', '--json')
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        d = json.loads(out.stdout)
        self.assertLess({'generate', 'native_export', 'schematic_packaged', 'tb'}, set(d['commands']))
        self.assertFalse({'run', 'autosize', 'deliver', 'postcal'} & set(d['commands']))
        self.assertLessEqual({s['command'] for s in d['stages']}, set(d['commands']))

    def test_a_missing_command_says_which_part(self):
        for command, part in (('run', 'autodesign'), ('kb', 'autodesign'), ('postcal', 'delivery'), ('flow-init', 'delivery')):
            out = child(CLI, command)
            self.assertEqual(out.returncode, 2, command)
            error = json.loads(out.stderr.strip().splitlines()[-1])
            self.assertEqual(error['kind'], 'missing_dependency')
            self.assertIn(part, error['message'])

    def test_without_the_automatic_design_only(self):
        """The delivery chain is built on the automatic design: what it cannot do then says so, the rest works."""
        out = child(CLI, 'describe', '--json', gone='autodesign')
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        commands = set(json.loads(out.stdout)['commands'])
        self.assertLess({'generate', 'native_export', 'postcal'}, commands)
        self.assertFalse({'run', 'autosize', 'deliver'} & commands)
        for command in ('run', 'deliver'):
            out = child(CLI, command, gone='autodesign')
            self.assertEqual(out.returncode, 2, out.stderr[-2000:])
            error = json.loads(out.stderr.strip().splitlines()[-1])
            self.assertEqual(error['kind'], 'missing_dependency')
            self.assertIn('needs the autodesign part', error['message'])

    @unittest.skipUnless(os.environ.get('DISPLAY'), 'needs an X display')
    def test_the_window_opens(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = child(GUI, Path(tmp) / 'runtime')
            self.assertEqual(out.returncode, 0, out.stderr[-3000:])
            self.assertNotIn('Traceback', out.stderr)


if __name__ == '__main__':
    unittest.main()
