"""A batch Virtuoso that hangs: started again while its job has not begun, reported (and, for a netlister, run again in a new
folder) once it has. A shell script stands in for Virtuoso; every start does what the next word of its plan says."""
import fixture_env  # noqa: F401 - test bindings, no user site
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from vco_studio.kernel import native, pdk

FAKE = r'''#!/bin/bash
# the plan holds one word per start: hang (before the job), stuck (in the job, idle), busy (in the job, working, then done), ok
job=$(sed -n 's/.*load("\([^"]*\)").*/\1/p' "$6"); dir=$(dirname "$job"); plan=PLAN
word=$(head -1 $plan); sed -i 1d $plan; echo "$word $8" >> $plan.log
echo starting; echo log > "$8"; echo lock > "$8.cdslck"
[ "$word" = hang ] && { sleep 60 & echo $! > $plan.pid; wait; }
: > "$dir/job.started"
[ "$word" = stuck ] && exec sleep 60
[ "$word" = busy ] && { end=$((SECONDS + 4)); while [ $SECONDS -lt $end ]; do :; done; }
printf OK > "$dir/job.ok"
'''


class WorkerStallTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / 'cds.lib').write_text('')
        self.plan = self.root / 'plan'
        fake = self.root / 'virtuoso'
        fake.write_text(FAKE.replace('PLAN', str(self.plan)))
        fake.chmod(0o755)
        self.profile = {'virtuoso': str(fake), 'ocean': str(fake)}
        for name, value in (('START_SILENCE', 1.0), ('IDLE_CPU', 0.5)):
            patch = mock.patch.object(pdk, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def run_plan(self, *words, **options):
        self.plan.write_text('\n'.join(words) + '\n')
        return pdk.run_skill(self.root / 'cds.lib', 't', self.root / 'job', self.profile, **dict({'timeout': 20}, **options))

    def starts(self):
        return [line.split()[0] for line in Path(str(self.plan) + '.log').read_text().splitlines()]

    def test_a_silent_start_is_stopped_and_started_again(self):
        out = self.run_plan('hang', 'hang', 'ok')
        self.assertEqual((out['start_retries'], self.starts()), (2, ['hang', 'hang', 'ok']))
        names = {p.name for p in (self.root / 'job').iterdir()}
        self.assertLessEqual({'stdout.log', 'stdout-stalled-1.log', 'stdout-stalled-2.log', 'cadence.log', 'cadence-2.log',
                              'cadence-3.log', 'cadence.log.cdslck', 'cadence-2.log.cdslck'}, names)      # the locks stay
        self.assertFalse(pdk._CHILDREN)
        self.assertIsNone(pdk._proc_stat(int(Path(str(self.plan) + '.pid').read_text())))

    def test_a_start_that_works_says_nothing_of_retries(self):
        self.assertNotIn('start_retries', self.run_plan('ok'))

    def test_the_last_start_and_a_short_timeout_wait_for_the_timeout(self):
        with self.assertRaisesRegex(TimeoutError, 'no new output for 3 s'):
            self.run_plan('hang', 'hang', 'hang', 'ok', timeout=3)
        self.assertEqual(self.starts(), ['hang'] * 3)
        self.plan.write_text('hang\nok\n')
        with self.assertRaisesRegex(TimeoutError, 'no new output for 1 s'):
            pdk.run_skill(self.root / 'cds.lib', 't', self.root / 'job2', self.profile, timeout=1)

    def test_a_job_that_has_begun_is_never_repeated_here(self):
        with self.assertRaises(pdk.WorkerStalled) as caught:
            self.run_plan('stuck', 'ok', idle_stall=2)
        self.assertEqual((caught.exception.phase, self.starts()), ('job', ['stuck']))
        self.assertIsInstance(caught.exception, TimeoutError)

    def test_a_silent_job_that_works_goes_on(self):
        self.assertEqual(self.run_plan('busy', idle_stall=2)['returncode'], 0)

    def test_a_start_that_waits_for_the_lock_is_not_silent(self):
        lock = ['/bin/bash', '-c', 'sleep 2.5; exec "$@"', 'lock']
        self.assertNotIn('start_retries', self.run_plan('ok', lock=lock))
        self.assertEqual(self.starts(), ['ok'])

    def netlist(self, *words, cancel=None):
        self.plan.write_text('\n'.join(words) + '\n')
        with mock.patch.object(native, '_private_mapping', lambda folder, *_a: folder.mkdir(parents=True)), \
                mock.patch.object(native._pdk, 'site_lock', lambda *_a: None):
            return native._netlist_layout(self.root / 'net', 'config_post', {}, {}, {'workspace': str(self.root / 'cds.lib'),
                                          'library': 'L', 'cell': 'C'}, None, self.profile, cancel)

    def test_a_netlister_that_stalls_runs_again_in_a_new_folder(self):
        listing, path = self.netlist('stuck', 'stuck', 'ok')
        self.assertEqual(listing['retry'], {'reason': 'stalled', 'returncode': None, 'folder': str(self.root / 'net'), 'count': 2})
        self.assertEqual((Path(listing['folder']).name, path.relative_to(self.root).parts[0]), ('net-retry2', 'net-retry2'))

    def test_a_netlister_gives_up_after_the_retries(self):
        with self.assertRaises(pdk.WorkerStalled):
            self.netlist('stuck', 'stuck', 'stuck', 'ok')
        self.assertEqual(self.starts(), ['stuck'] * 3)

    def test_a_cancelled_start_is_not_repeated(self):
        cancel = threading.Event()
        threading.Timer(.5, cancel.set).start()
        t0 = time.monotonic()
        with self.assertRaisesRegex(RuntimeError, 'cancelled'):
            self.run_plan('hang', 'ok', cancel_event=cancel)
        self.assertEqual(self.starts(), ['hang'])
        self.assertLess(time.monotonic() - t0, 10)


if __name__ == '__main__':
    unittest.main()
