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
gone = {'vco_studio.' + m for name in sys.argv[1].split(',') for m in layers[name]['modules']}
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
UPPER = 'autodesign,delivery'


def child(code, *args):
    return subprocess.run([sys.executable, '-c', code, UPPER, *map(str, args)], cwd=str(ROOT), stdout=subprocess.PIPE,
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

    @unittest.skipUnless(os.environ.get('DISPLAY'), 'needs an X display')
    def test_the_window_opens(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = child(GUI, Path(tmp) / 'runtime')
            self.assertEqual(out.returncode, 0, out.stderr[-3000:])
            self.assertNotIn('Traceback', out.stderr)


if __name__ == '__main__':
    unittest.main()
