"""The hand-off page runs the file-exchange commands of ``launch`` from a form."""
import fixture_env  # noqa: F401 - test bindings, no user site
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from vco_studio.kernel import catalog, generator
from vco_studio import cli
from vco_studio.studio import ui_commands as U


class Commands(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)

    def test_the_arguments_of_a_form_exist_in_the_command(self):
        for command, (_, _, words, fields) in U.FORMS.items():
            text = subprocess.run([str(cli.ROOT / 'launch'), *words, '--help'], capture_output=True, text=True).stdout
            for argument, label, _, _, _ in fields:
                if argument:
                    self.assertRegex(text, r'(?m)(^|[\s\[])%s\b' % re.escape(argument), (command, label))

    def test_arguments(self):
        for name in ('n.scs', 'g.json'):
            (self.tmp / name).write_text('{}')
        values = {'--netlist': str(self.tmp / 'n.scs'), '--frequency-guesses': str(self.tmp / 'g.json'), '--main': '0, 7 15',
                  '--vdd': '1.0', '--output': 'out', '--dry-run': True, '--lut': ''}
        self.assertEqual(U.arguments('postcal', values),
                         ['postcal', '--netlist', values['--netlist'], '--frequency-guesses', values['--frequency-guesses'],
                          '--main', '0', '7', '15', '--vdd', '1.0', '--output', 'out', '--dry-run'])
        with self.assertRaisesRegex(ValueError, 'Main codes is required'):
            U.arguments('postcal', dict(values, **{'--main': ''}))
        with self.assertRaisesRegex(ValueError, 'Netlist not found'):
            U.arguments('postcal', dict(values, **{'--netlist': str(self.tmp / 'none')}))

    def test_run_gives_the_result_or_the_message_of_the_command(self):
        generator.generate(catalog.default_project('class_b', 'nmos'), self.tmp / 'g')
        result = U.run(['schematic', 'packaged', str(self.tmp / 'g'), '--out', str(self.tmp / 'p.json')], threading.Event(), print)
        self.assertEqual(result['exit_code'], 0)
        self.assertTrue((self.tmp / 'p.json').is_file())
        argv = U.arguments('schematic_cdl', {'': str(self.tmp / 'g'), '--out': str(self.tmp / 'a.cdl')})
        with self.assertRaisesRegex(RuntimeError, 'has no cdl mapping'):          # the test PDK has none
            U.run(argv, threading.Event(), lambda text: None)

    def test_the_rows_a_command_measured_are_shown(self):
        (self.tmp / 'e.csv').write_text('main,frequency_hz,error\n8,9e9,\n')
        (self.tmp / 'status.json').write_text(json.dumps({'outputs': {'evidence': str(self.tmp / 'e.csv')}}))
        self.assertEqual(U._outputs(self.tmp)['evidence'], [{'main': '8', 'frequency_hz': '9e9'}])
        self.assertEqual(U._outputs(self.tmp / 'none'), {})

    def test_cancel_lets_the_command_stop_by_itself(self):
        (self.tmp / 'run.py').write_text('import signal, sys, time\n'
                                         'def stop(*a):\n    open("stopped", "w").close(); sys.exit(143)\n'
                                         'signal.signal(signal.SIGTERM, stop)\nprint("ready", file=sys.stderr, flush=True)\ntime.sleep(60)\n')
        cancel, seen, start = threading.Event(), [], time.monotonic()
        with mock.patch.object(U, 'ROOT', self.tmp), self.assertRaises(InterruptedError):
            U.run(['x'], cancel, lambda text: (seen.append(text), cancel.set()))
        self.assertEqual(seen, ['ready'])
        self.assertTrue((self.tmp / 'stopped').is_file())
        self.assertLess(time.monotonic() - start, 30)

    @unittest.skipUnless(os.environ.get('DISPLAY'), 'needs an X display')
    def test_form_in_the_window(self):
        import tkinter as tk
        from vco_studio.studio.ui import StudioApp
        root = tk.Tk()
        self.addCleanup(root.destroy)
        app = StudioApp(root, runtime=self.tmp / 'runtime')
        app.load_example()
        root.update()
        self.assertEqual(set(app.command_buttons), set(U.FORMS))
        generator.generate(app.collect_project(), self.tmp / 'g')
        app.generated_dir, app.generated_revision = self.tmp / 'g', app.revision
        remembered = {}
        for command in U.FORMS:
            form = U.CommandForm(app, command, remembered)
            root.update()
            form.top.destroy()
        form = U.CommandForm(app, 'schematic_cdl', remembered)
        self.assertEqual(form.vars[''].get(), str(self.tmp / 'g'))
        form.vars['--decap-from'].set(str(self.tmp / 'absent.json'))
        form.run()
        self.assertIn('not found', form.message.get())
        form.vars['--decap-from'].set('')
        out = Path(form.vars['--out'].get())
        packaged = ['schematic', 'packaged', str(self.tmp / 'g'), '--out', str(out)]       # the test PDK has no CDL names
        with mock.patch.object(U, 'arguments', return_value=packaged):
            form.run()
        limit = time.monotonic() + 120
        while app.busy and time.monotonic() < limit:
            root.update()
            time.sleep(.05)
        self.assertTrue(out.is_file(), app.status.get())
        self.assertIn('done', app.status.get())
        self.assertEqual(json.loads(app.artifacts.get('1.0', 'end'))['exit_code'], 0)
        self.assertNotEqual(U._new(out.name)(app), str(out))


if __name__ == '__main__':
    unittest.main()
