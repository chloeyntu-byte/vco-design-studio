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
from vco_studio.ui import StudioApp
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
# the tank scan with the solver stubbed (legacy engine): everything around the AC runs as installed
SCAN = ABSENT + '''
from vco_studio import catalog, loopgain, pvtcond, tailres
def run(gdir, out, **kw):
    return {'f_hz': 5e9 + 1e8 * len(str(gdir)), 'margin': 1.0, 'gm_Rp_ext': 4.0, 'gm_Z21_ext': 4.0, 'valid': True}
loopgain.run = run
res = loopgain.tank_scan(catalog.default_project(%r, %r), sys.argv[2], engine='legacy')
try:
    tailres.choose
except AttributeError as exc:
    print(json.dumps({'codes': len(res['codes']), 'evidence': res['evidence'], 'tailres': str(exc)}))
''' % (FAMILY, VARIANT)
# automatic design present, delivery not installed: the delivery steps block, the binding check is skipped
NO_CHAIN = ABSENT + '''
from vco_studio import cellflow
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


def child(code, *args, gone=UPPER):
    return subprocess.run([sys.executable, '-c', code, gone, *map(str, args)], cwd=str(ROOT), stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, universal_newlines=True, timeout=600, env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'))


class Layers(unittest.TestCase):
    def test_imports_follow_the_layers(self):
        out = subprocess.run([sys.executable, str(ROOT / 'tools' / 'check_imports.py')], stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(out.returncode, 0, out.stdout)

    def test_the_registry_names_the_commands_of_each_module(self):
        from vco_studio import cli_ext
        for name, module in cli_ext._modules():
            sub = argparse.ArgumentParser().add_subparsers()
            module.cli_register(sub)
            declared = set(dict(cli_ext.MODULES)[name])
            # postcal is registered for its help text only; cli.py hands it to the postcal module
            self.assertEqual(set(sub.choices) - {'postcal'}, declared, name)
        self.assertEqual({n for n, _ in cli_ext._modules()}, {n for n, _ in cli_ext.MODULES})

    def test_names_looked_up_at_run_time_are_the_present_ones(self):
        from vco_studio import cli_ext, toolrun
        names = [n for n, _ in cli_ext.MODULES + cli_ext.CORE] + [n for n, _ in (*toolrun.ADAPTERS.values(), *toolrun.SESSIONS.values())]
        for name in names:
            self.assertTrue((ROOT / 'vco_studio' / (name.replace('.', '/') + '.py')).is_file() and '.' in name, name)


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
        self.package = check.ROOT / 'vco_studio'
        return check.survey({'layers': {'low': {'may_import': [], 'modules': ['base']},
                                        'high': {'may_import': ['low'], 'folder': 'auto', 'modules': []}}})

    def test_modules_of_the_folder_and_forwarding_files_need_no_line(self):
        self.assertEqual(self.survey(), ([], {}))

    def test_an_import_of_the_folder_counts_for_its_layer(self):
        for text in ('from .auto import run\n', 'from .auto.run import Y\n', 'import vco_studio.auto.run\n'):
            problems, edges = self.survey(**{'base.py': text})
            self.assertEqual((problems, list(edges)), ([], ['base -> auto.run']), text)
        self.assertEqual(self.survey(**{'base.py': "optional('auto.run')\n"}), ([], {}))

    def test_the_package_uses_the_new_place(self):
        for text in ('from . import run\n', 'from .run import Y\n', "optional('run')\n"):
            problems, _ = self.survey(**{'base.py': text})
            self.assertEqual(problems, ['base imports run by its old place, line 1'], text)

    def test_both_places_are_the_same_module(self):
        self.survey()
        code = ('import sys; sys.path.insert(0, %r); import vco_studio.run as a; from vco_studio import run as b; '
                'from vco_studio.auto import run as c; from vco_studio.run import Y; assert a is b is c and Y == 2') % str(self.package.parent)
        subprocess.run([sys.executable, '-I', '-c', code], check=True)


class WithoutOptionalParts(unittest.TestCase):
    """Automatic design and delivery not installed: the manual flow is unchanged."""

    def test_design_files_are_the_same(self):
        from vco_studio import catalog, generator, packaged_file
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
            self.assertIn('automatic design', d['tailres'])
            self.assertTrue((Path(tmp) / 'tankscan.json').is_file())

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
