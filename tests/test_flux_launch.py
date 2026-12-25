"""Hand off to Flux: the Flux GUI is found in a versioned release folder next to the Studio, started with an absolute
--design path and a usable Python, and a Flux that cannot start is reported (command + its stderr) instead of
being discarded."""
import fixture_env  # noqa: F401 - no user site, no Flux unless a test points at one
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from vco_studio.kernel import fluxlink, passive_em, site

APP = "import sys\nopen(sys.argv[0] + '.ran', 'w').write(' '.join(sys.argv[1:]))\nprint(\"'--design'\")\n"


def fake_flux(folder, launch=None):
    folder.mkdir(parents=True)
    (folder / 'flux_api.py').write_text('def catalog():\n    return {}\n')
    (folder / 'app.py').write_text(APP)
    if launch is not None:
        (folder / 'launch.sh').write_text(launch)
    return SimpleNamespace(path=str(folder), app_design_arg=lambda: True)


class FluxLaunch(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        patcher = mock.patch.object(site, 'load', return_value={'tools': {}})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_failing_launch_is_reported_with_command_and_stderr(self):
        lib = fake_flux(self.tmp / 'flux-studio-1.3.3', launch=(
            'echo "Flux launch log: %s/launch.log"\n'
            'echo "stage=python-probe" > "%s/launch.log"\n'
            'echo "RuntimeError: Python >=3.7 is required" >&2\nexit 3\n') % (self.tmp, self.tmp))
        opened = passive_em.open_flux(lib, self.tmp / 'h.json')
        self.assertTrue(opened['started'])
        state = passive_em.launch_state(opened, wait=10)
        self.assertTrue(state['failed'])
        self.assertEqual(state['returncode'], 3)
        self.assertIn('launch.sh', state['message'])                       # the command
        self.assertIn('Python >=3.7 is required', state['message'])        # Flux's stderr, not discarded
        self.assertIn('stage=python-probe', state['message'])              # Flux's own launch log
        self.assertEqual(state['flux_log'], str(self.tmp / 'launch.log'))

    def test_design_path_is_absolute_and_running_flux_is_not_a_failure(self):
        lib = fake_flux(self.tmp / 'flux', launch='sleep 2\n')
        cwd = os.getcwd()
        os.chdir(self.tmp)
        try:
            opened = passive_em.open_flux(lib, 'rel/h.json')
        finally:
            os.chdir(cwd)
        self.assertEqual(opened['command'][-2:], ['--design', str(self.tmp / 'rel' / 'h.json')])
        state = passive_em.launch_state(opened)
        self.assertTrue(state['running'])
        self.assertFalse(state['failed'])
        self.assertFalse(passive_em.launch_state(opened, wait=10)['failed'])     # exit 0

    def test_without_launch_script_the_studio_python_runs_app(self):
        lib = fake_flux(self.tmp / 'flux')
        with mock.patch.dict(os.environ, {'VCO_FLUX_PYTHON': ''}):
            opened = passive_em.open_flux(lib, self.tmp / 'h.json')
        self.assertEqual(opened['command'][0], sys.executable)      # never a bare python3 (an old system Python)
        state = passive_em.launch_state(opened, wait=10)
        self.assertEqual(state['returncode'], 0, state)
        self.assertIn('--design', (self.tmp / 'flux' / 'app.py.ran').read_text())

    def test_missing_executable_is_not_started(self):
        lib = fake_flux(self.tmp / 'flux')
        with mock.patch.dict(os.environ, {'VCO_FLUX_PYTHON': str(self.tmp / 'no-such-python')}):
            opened = passive_em.open_flux(lib, self.tmp / 'h.json')
        self.assertFalse(opened['started'])
        self.assertIn('no-such-python', opened['message'])
        self.assertTrue(passive_em.launch_state(opened)['failed'])


class VersionedDiscovery(unittest.TestCase):
    def test_newest_release_folder_next_to_the_studio(self):
        tmp = Path(tempfile.mkdtemp())
        studio = tmp / 'vco-design-studio-1.3.5'
        studio.mkdir()
        for name in ('flux-studio-1.3.9', 'flux-studio-1.3.10', 'transformer_generator'):
            fake_flux(tmp / name)
        with mock.patch.dict(os.environ, {'VCO_FLUX_PATH': 'x'}):
            os.environ.pop('VCO_FLUX_PATH')
            found = fluxlink.discover(studio)
        self.assertEqual(Path(found['path']).name, 'flux-studio-1.3.10')
        self.assertEqual(found['source'], 'sibling folder')
        self.assertEqual(len(found['ambiguous']), 3)


@unittest.skipUnless(os.environ.get('DISPLAY'), 'Requires actual X11 display')
class StudioShowsLaunchFailure(unittest.TestCase):
    def test_watch_shows_a_dialog_and_logs_the_failure(self):
        import tkinter as tk
        from vco_studio.studio.ui_passive_model import ModelGroup
        tmp = Path(tempfile.mkdtemp())
        with mock.patch.object(site, 'load', return_value={'tools': {}}):
            lib = fake_flux(tmp / 'flux', launch='echo "Tk: no display name" >&2\nexit 1\n')
            opened = passive_em.open_flux(lib, tmp / 'h.json')
        root = tk.Tk()
        self.addCleanup(root.destroy)
        logged = []
        group = SimpleNamespace(d=SimpleNamespace(app=SimpleNamespace(root=root, _log=lambda *a: logged.append(a)),
                                                  top=root))
        group._log = lambda level, text: ModelGroup._log(group, level, text)
        with mock.patch('tkinter.messagebox.showerror') as shown:
            ModelGroup._watch_flux(group, opened, tmp / 'h.json', period_ms=50, seconds=10)
            for _ in range(200):
                root.update()
                if shown.called:
                    break
                root.after(20)
                import time
                time.sleep(0.02)
        shown.assert_called_once()
        self.assertEqual(shown.call_args[0][0], 'Flux did not open')
        self.assertIn('Tk: no display name', shown.call_args[0][1])
        self.assertTrue(any(level == 'ERROR' and 'launch.sh' in text for level, text in logged))


if __name__ == '__main__':
    unittest.main()
