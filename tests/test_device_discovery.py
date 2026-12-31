"""Background device discovery after the PDK lock: one worker per PDK and library mapping (repeated requests attach),
a bounded number of workers, a bounded wait for the site lock, cancel on window close with the Virtuoso child's
process group reaped (no orphan after the Studio exits), discovery on reopening a locked project, and the cache
keyed by the effective library mapping (cds.lib and its INCLUDE chain)."""
import fixture_env  # noqa: F401 - test bindings, no user site
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from vco_studio.kernel import pdk, worklib

ROOT = Path(__file__).resolve().parents[1]


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:                                        # a zombie still answers kill(0): it is not running
        return Path('/proc/%d/stat' % pid).read_text().split(') ', 1)[1][0] != 'Z'
    except OSError:
        return False


def wait_until(test, timeout=10):
    deadline = time.monotonic() + timeout
    while not test() and time.monotonic() < deadline:
        time.sleep(.05)
    return test()


class FakeLockMixin:
    """A fake site lock that never grants the lock: it records its pid and sleeps (a queued lock client)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        (root / 'ws').mkdir()
        (root / 'ws' / 'cds.lib').write_text('')
        self.ws = root / 'ws'
        self.pidfile = root / 'lock.pid'
        self.lock = ['/bin/bash', '-c', 'echo $$ > %s; exec sleep 60' % self.pidfile, 'fake-lock']
        self.profile = {'virtuoso': '/bin/true'}
        self.folders = iter(root / ('job%d' % i) for i in range(100))

    def pid(self):
        self.assertTrue(wait_until(lambda: self.pidfile.is_file() and self.pidfile.read_text().strip()))
        return int(self.pidfile.read_text())


class RunSkillLifetimeTests(FakeLockMixin, unittest.TestCase):
    def test_lock_wait_times_out_and_leaves_the_queue(self):
        t0 = time.monotonic()
        with self.assertRaises(pdk.LockTimeout):
            pdk.run_skill(self.ws, 't', next(self.folders), self.profile, lock=self.lock, lock_timeout=.6)
        self.assertLess(time.monotonic() - t0, 10)
        self.assertFalse(alive(self.pid()))
        self.assertFalse(pdk._CHILDREN)

    def test_cancel_kills_the_child_group(self):
        cancel, box = threading.Event(), {}

        def run():
            try:
                pdk.run_skill(self.ws, 't', next(self.folders), self.profile, lock=self.lock, cancel_event=cancel)
            except BaseException as exc:  # noqa: BLE001
                box['error'] = exc
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        pid = self.pid()
        self.assertTrue(alive(pid))
        cancel.set()
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertIn('cancelled', str(box['error']))
        self.assertFalse(alive(pid))

    def test_reap_children_kills_a_running_child(self):
        box = {}

        def run():
            try:
                pdk.run_skill(self.ws, 't', next(self.folders), self.profile, lock=self.lock)
            except BaseException as exc:  # noqa: BLE001
                box['error'] = exc
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        pid = self.pid()
        self.assertTrue(wait_until(lambda: len(pdk._CHILDREN) == 1))
        self.assertEqual(pdk.reap_children(grace=2), 1)
        thread.join(10)
        self.assertFalse(alive(pid))
        self.assertIsInstance(box.get('error'), pdk.NativeWorkerError)

    def test_no_orphan_after_the_process_exits(self):
        """A Studio process that exits with a discovery still queued: atexit reaps the child's process group."""
        code = '''
import sys, threading, time
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from vco_studio.kernel import pdk
threading.excepthook = lambda args: None    # its traceback can meet the closing stderr: Python then aborts
lock = ['/bin/bash', '-c', 'echo $$ > %s; exec sleep 60' % sys.argv[3], 'fake-lock']
threading.Thread(target=pdk.run_skill, args=(sys.argv[2], 't', Path(sys.argv[2]).parent / 'exitjob',
                 {'virtuoso': '/bin/true'}), kwargs={'lock': lock}, daemon=True).start()
while not Path(sys.argv[3]).is_file():
    time.sleep(.05)
time.sleep(.3)
'''
        subprocess.run([sys.executable, '-B', '-c', code, str(ROOT), str(self.ws), str(self.pidfile)], check=True,
                       timeout=60)
        pid = int(self.pidfile.read_text())
        self.assertTrue(wait_until(lambda: not alive(pid), 5), 'the queued child outlived its parent')


class MappingFingerprintTests(unittest.TestCase):
    def setUp(self):
        from test_worklib import Workspace
        self.ws = Workspace()
        self.addCleanup(self.ws.close)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        state = mock.patch.dict(os.environ, {'VCO_USER_STATE': str(Path(self.temp.name) / 'state')})
        state.start()
        self.addCleanup(state.stop)
        self.rec = {'pdk': 'demo_a', 'cds_lib': str(self.ws.cds)}
        self.found = {'workspace': str(self.ws.root / 'ws'), 'libraries': [{'name': 'example_tech', 'cells': []}]}

    def test_in_place_edits_of_the_chain_change_the_fingerprint(self):
        site = self.ws.root / 'site' / 'cds.lib'
        first = worklib.mapping_fingerprint(self.ws.cds)
        self.assertEqual(first, worklib.mapping_fingerprint(self.ws.cds))
        st = site.stat()
        site.write_text(site.read_text().replace('example_tech ../pdk', 'example_tecX ../pdk'))
        os.utime(site, ns=(st.st_atime_ns, st.st_mtime_ns))          # same mtime: the content still counts
        second = worklib.mapping_fingerprint(self.ws.cds)
        self.assertNotEqual(first, second)
        self.ws.cds.write_text(self.ws.cds.read_text() + 'DEFINE EXTRA ./OTHER\n')
        self.assertNotEqual(second, worklib.mapping_fingerprint(self.ws.cds))

    def test_cache_is_stale_after_an_in_place_cds_lib_edit(self):
        with mock.patch.object(pdk, 'discover', return_value=self.found) as discover:
            self.assertFalse(worklib.discover_devices(self.rec, {})['cached'])
            self.assertTrue(worklib.discover_devices(self.rec, {})['cached'])
            self.assertEqual(discover.call_count, 1)
            # the same path, a changed INCLUDE file: the cached discovery is no longer used
            site = self.ws.root / 'site' / 'cds.lib'
            site.write_text(site.read_text() + 'DEFINE added ../pdk/example_tech\n')
            self.assertIsNone(worklib.cached_discovery(self.rec))
            self.assertFalse(worklib.discover_devices(self.rec, {})['cached'])
            self.assertEqual(discover.call_count, 2)
            self.assertTrue(worklib.discover_devices(self.rec, {})['cached'])

    def test_cache_without_fingerprint_is_stale(self):
        import json
        with mock.patch.object(pdk, 'discover', return_value=self.found):
            worklib.discover_devices(self.rec, {})
        path = worklib.discovery_cache(self.rec)
        data = json.loads(path.read_text())
        data.pop('fingerprint')
        path.write_text(json.dumps(data))
        self.assertIsNone(worklib.cached_discovery(self.rec))

    def test_cancel_and_lock_timeout_reach_the_virtuoso_child(self):
        cancel = threading.Event()
        with mock.patch.object(pdk, 'discover', return_value=self.found) as discover:
            worklib.discover_devices(self.rec, {}, lock=['l'], refresh=True, cancel_event=cancel, lock_timeout=7)
        self.assertIs(discover.call_args.kwargs['cancel_event'], cancel)
        self.assertEqual(discover.call_args.kwargs['lock_timeout'], 7)


class FakeDiscovery:
    """Stands in for pdk.discover: blocks until released (or cancelled, unless ``stubborn``)."""

    def __init__(self, found, stubborn=False):
        self.found, self.stubborn = found, stubborn
        self.release = threading.Event()
        self.calls = []
        self.lock = threading.Lock()

    def __call__(self, workspace, profile=None, lock=None, cancel_event=None, lock_timeout=None):
        with self.lock:
            self.calls.append({'workspace': workspace, 'cancel_event': cancel_event, 'lock_timeout': lock_timeout})
        while not self.release.wait(.02):
            if cancel_event is not None and cancel_event.is_set() and not self.stubborn:
                raise RuntimeError('Native worker cancelled')
        return self.found


@unittest.skipUnless(os.environ.get('DISPLAY'), 'Requires actual X11 display')
class DiscoveryWorkerTests(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        from test_worklib import Workspace
        from vco_studio.studio.ui import StudioApp
        self.ws = Workspace()
        self.temp = tempfile.TemporaryDirectory()
        self.state = mock.patch.dict(os.environ, {'VCO_USER_STATE': str(Path(self.temp.name) / 'state')})
        self.state.start()
        self.root = tk.Tk()
        self.app = StudioApp(self.root, runtime=Path(self.temp.name) / 'runtime')
        self.root.update()
        self.found = {'workspace': str(self.ws.root / 'ws'), 'cds_lib': str(self.ws.cds), 'receipt': {},
                      'profile': {}, 'libraries': [{'name': 'example_tech', 'path': '/p', 'cells': [
                          {'name': 'nfet_rf', 'views': ['symbol']}]}]}
        self.profile = mock.patch.object(pdk, 'virtuoso_profile', side_effect=lambda *a, **k: {'virtuoso': 'virt'})
        self.profile.start()

    def tearDown(self):
        self.profile.stop()
        self.app.worklib.stop_discovery(timeout=5)
        try:
            self.root.destroy()
        except Exception:  # noqa: BLE001 - closed by the test
            pass
        self.state.stop()
        self.temp.cleanup()
        self.ws.close()

    def pump(self, test, timeout=10):
        deadline = time.monotonic() + timeout
        while not test() and time.monotonic() < deadline:
            try:
                self.root.update()
            except Exception:  # noqa: BLE001 - window closed
                pass
            time.sleep(.01)
        return test()

    def lock_pdk(self):
        panel = self.app.worklib
        panel.load_workspace(str(self.ws.cds))
        panel.choose_library('WORK', probe=False)
        self.assertTrue(panel.record.get('locked'))
        return panel

    def test_repeated_clicks_attach_to_the_running_worker(self):
        fake = FakeDiscovery(self.found)
        with mock.patch.object(pdk, 'discover', side_effect=fake):
            panel = self.lock_pdk()                                   # the automatic run
            self.assertTrue(self.pump(lambda: len(fake.calls) == 1))
            for _ in range(3):
                self.app.discover_button.invoke()
            self.root.update()
            self.assertEqual(len(panel._live_discoveries()), 1)
            self.assertEqual(fake.calls[0]['lock_timeout'], panel.DISCOVERY_LOCK_TIMEOUT)
            fake.release.set()
            self.assertTrue(self.pump(lambda: self.app.discovery is not None and panel.discovering is None))
        self.assertEqual(len(fake.calls), 1)

    def test_another_key_cancels_and_workers_are_bounded(self):
        fake = FakeDiscovery(self.found, stubborn=True)               # ignores cancel: stays alive
        with mock.patch.object(pdk, 'discover', side_effect=fake):
            panel = self.lock_pdk()
            self.assertTrue(self.pump(lambda: len(fake.calls) == 1))
            first = fake.calls[0]['cancel_event']
            panel.record['pdk'] = 'other_pdk'                         # another PDK: a new key
            self.assertTrue(panel.auto_discover())
            self.assertTrue(first.is_set())
            self.assertTrue(self.pump(lambda: len(fake.calls) == 2))
            panel.record['pdk'] = 'third_pdk'                         # two still alive: refused
            with mock.patch.object(self.app, '_log') as log:
                self.assertFalse(panel.auto_discover())
            self.assertIn('still stopping', log.call_args.args[1])
            self.assertTrue(fake.calls[1]['cancel_event'].is_set())
            self.assertEqual(len(fake.calls), 2)
            fake.release.set()
            self.assertTrue(self.pump(lambda: not panel._live_discoveries()))
            self.root.update()
        self.assertIsNone(self.app.discovery)                         # cancelled results are not applied

    def test_window_close_cancels_the_discovery(self):
        fake = FakeDiscovery(self.found)
        with mock.patch.object(pdk, 'discover', side_effect=fake), \
                mock.patch.object(pdk, 'reap_children', wraps=pdk.reap_children) as reap:
            panel = self.lock_pdk()
            self.assertTrue(self.pump(lambda: len(fake.calls) == 1))
            thread = panel._live_discoveries()[0]['thread']
            self.app.close()
            self.assertFalse(thread.is_alive())
            self.assertTrue(fake.calls[0]['cancel_event'].is_set())
            reap.assert_called_once()

    def test_reopened_locked_project_discovers(self):
        fake = FakeDiscovery(self.found)
        fake.release.set()
        with mock.patch.object(pdk, 'discover', side_effect=fake):
            panel = self.lock_pdk()
            self.assertTrue(self.pump(lambda: self.app.discovery is not None and panel.discovering is None))
            project = panel.to_project({})                             # what a saved project keeps
            self.assertTrue(project['work_library']['locked'])
            # no cache (another user state): reopening the project starts the discovery
            worklib.discovery_cache(panel.record).unlink()
            self.app.discovery = None
            panel.from_project(project)
            self.assertTrue(self.pump(lambda: len(fake.calls) == 2 and self.app.discovery is not None))
            self.assertFalse(self.app.discovery['cached'])
            # the cache matches the mapping: reopening uses it, no Virtuoso
            self.app.discovery = None
            panel.from_project(project)
            self.assertTrue(self.app.discovery['cached'])
            self.assertEqual(len(fake.calls), 2)
            # cds.lib edited in place (same path): stale, discovered again
            self.ws.cds.write_text(self.ws.cds.read_text() + 'DEFINE EXTRA ./OTHER\n')
            self.app.discovery = None
            panel.from_project(project)
            self.assertTrue(self.pump(lambda: len(fake.calls) == 3 and self.app.discovery is not None))
            self.assertFalse(self.app.discovery['cached'])


if __name__ == '__main__':
    unittest.main()
