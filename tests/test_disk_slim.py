"""Disk slimming (T-0846): purged psf, step snapshot pruning, Maestro result de-duplication. Synthetic replay only (a
file-copy stub stands in for Spectre); nothing here is measured evidence."""
import fixture_env  # noqa: F401
import gzip
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from replay_fixture import create_result
from vco_studio.delivery import chain, flow
from vco_studio.autodesign import evidence, steps
from vco_studio.kernel import simulator
from vco_studio.delivery import package as delivery
from vco_studio.kernel.common import read_json, sha256, write_json


def _verify(path):
    r = read_json(path)
    generated = Path(r['receipt']['generated_dir'])
    manifest = read_json(generated / 'manifest.json')
    return flow._verify_result(Path(path), manifest['physical_identity'], sha256(generated / 'circuit.scs'))


class PurgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()
        os.environ.pop('VCO_KEEP_PSF', None)

    def _purged(self, sub='p'):
        d = self.root / sub
        d.mkdir()
        return create_result(d, keep_psf=False)

    def test_measured_point_loses_psf_but_keeps_hashes_and_small_data(self):
        path = self._purged()
        run = path.parent
        self.assertFalse((run / 'psf').exists())
        self.assertTrue((run / 'spectre.log').is_file() and (run / 'tb.scs').is_file())
        r = read_json(path)
        self.assertEqual(r['status'], 'measured')
        self.assertIs(r['evidence_purged']['purged'], True)
        self.assertIn('at', r['evidence_purged'])
        self.assertEqual(r['evidence_purged']['files'], ['psf/hb.fd.pss_hb', 'psf/hbnoise.pm.pnoise_hbnoise'])
        for name in r['evidence_purged']['files']:
            self.assertEqual(len(r['evidence'][name]), 64)            # the sha256 of the deleted file stays
        nc = r['noise_contributors_1m']
        self.assertIn('classes', nc)
        self.assertGreaterEqual(len(nc['top_instances']), 1)
        self.assertLessEqual(len(nc['top_instances']), simulator.NOISE_TOP_INSTANCES)
        self.assertLessEqual(len(nc['groups']), 6)
        self.assertIn('imbalance_pct', r['balance_1f'])

    def test_freeze_verification_accepts_purged_psf_and_metrics_still_match(self):
        path = self._purged()
        kept = create_result(self._sub('k'), keep_psf=True)
        row = _verify(path)
        self.assertEqual(row['result']['status'], 'measured')
        # same metrics as the unpurged twin (the point was parsed before the purge)
        self.assertEqual(read_json(path)['metrics'], read_json(kept)['metrics'])
        self.assertEqual(set(row['raw_evidence_sha256']), set(read_json(kept)['evidence']))

    def _sub(self, name):
        d = self.root / name
        d.mkdir()
        return d

    def test_missing_psf_without_purged_mark_is_still_rejected(self):
        path = create_result(self._sub('m'), keep_psf=True)
        (path.parent / 'psf/hb.fd.pss_hb').unlink()
        with self.assertRaises((ValueError, OSError)):
            _verify(path)

    def test_purged_mark_does_not_excuse_a_changed_input_or_log(self):
        path = self._purged('t')
        log = path.parent / 'spectre.log'
        log.write_text(log.read_text() + 'tampered\n')
        with self.assertRaisesRegex(ValueError, 'Raw evidence hash changed'):
            _verify(path)

    def test_mark_cannot_be_claimed_for_a_file_that_is_present_and_changed(self):
        path = create_result(self._sub('c'), keep_psf=True)
        r = read_json(path)
        r['evidence_purged'] = {'purged': True, 'at': 'x', 'files': ['psf/hb.fd.pss_hb']}
        write_json(path, r)
        f = path.parent / 'psf/hb.fd.pss_hb'
        f.write_bytes(f.read_bytes() + b'\n// changed\n')
        with self.assertRaisesRegex(ValueError, 'Raw evidence hash changed'):
            _verify(path)

    def test_keep_switches(self):
        self.assertTrue((create_result(self._sub('a'), keep_psf=True).parent / 'psf').is_dir())
        os.environ['VCO_KEEP_PSF'] = '1'
        try:
            r = create_result(self._sub('b'), keep_psf=False)
            self.assertTrue((r.parent / 'psf/hb.fd.pss_hb').is_file())
            self.assertNotIn('evidence_purged', read_json(r))
        finally:
            os.environ.pop('VCO_KEEP_PSF')
        self.assertTrue(simulator.keep_psf({'simulation': {'keep_psf': True}}))
        self.assertTrue(simulator.keep_psf({'simulation': {'save_startup_waveform': True}}))
        self.assertFalse(simulator.keep_psf({'simulation': {}}))
        with mock.patch('vco_studio.kernel.site.load', return_value={'keep_psf': True}):
            self.assertTrue(simulator.keep_psf({}))

    def test_failed_point_keeps_its_psf(self):
        d = self._sub('f')
        res = create_result(d, keep_psf=False, noise=False)      # the stub writes no noise file: the parse fails
        r = read_json(res)
        self.assertEqual(r['status'], 'failed')
        self.assertTrue((res.parent / 'psf/hb.fd.pss_hb').is_file())
        self.assertNotIn('evidence_purged', r)

    def test_audit_point_accepts_purged_and_rejects_unmarked_missing(self):
        path = self._purged('a1')
        row = evidence.from_result(path, 'demo_a')
        evidence.audit_point(row)                                  # purged files are skipped, the rest is hashed
        kept = create_result(self._sub('a2'), keep_psf=True)
        row2 = evidence.from_result(kept, 'demo_a')
        (kept.parent / 'psf/hbnoise.pm.pnoise_hbnoise').unlink()
        with self.assertRaisesRegex(ValueError, 'Source hash mismatch'):
            evidence.audit_point(row2)

    def test_skill_scripts_say_the_point_must_be_rerun(self):
        path = self._purged('s')
        import importlib.util
        for base in ('skills', 'private/skills'):
            f = Path(__file__).resolve().parents[1] / base / 'eda-vco-noise-isf/scripts/pn_breakdown.py'
            if not f.is_file():
                continue
            spec = importlib.util.spec_from_file_location('pn_breakdown_' + base.replace('/', '_'), f)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            out = mod.analyse(path.parent / 'psf' / mod.PSF_NAME, path, path.parent, None)
            self.assertIn('purged', out['skipped'])
            self.assertIn('keep_psf', out['skipped'])
            self.assertTrue(out['stored_contributors_1m']['top_instances'])


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / 'design'
        names = ['spec', 'seed', 'explore', 'seed', 'explore', 'regress', 'calibrate', 'regress', 'deliver']
        for i, n in enumerate(names, 1):
            d = self.root / 'steps' / ('%03d-%s' % (i, n))
            d.mkdir(parents=True)
            with gzip.open(d / 'state_in.json.gz', 'wt') as f:
                f.write(json.dumps({'n': i}))
            write_json(d / 'step.json', {'n': i, 'step': n})
        write_json(self.root / 'state.json', {'n': len(names)})

    def tearDown(self):
        self.temp.cleanup()

    def _have(self):
        return sorted(d.name for d in (self.root / 'steps').iterdir() if (d / 'state_in.json.gz').is_file())

    def test_dry_run_changes_nothing_and_prune_keeps_first_last_and_latest_per_name(self):
        out = steps.prune_snapshots(self.root, dry_run=True)
        self.assertEqual(len(self._have()), 9)
        self.assertEqual(out['removed'], ['002-seed', '003-explore', '006-regress'])
        out = steps.prune_snapshots(self.root)
        self.assertGreater(out['bytes_freed'], 0)
        self.assertEqual(self._have(), ['001-spec', '004-seed', '005-explore', '007-calibrate', '008-regress', '009-deliver'])
        self.assertTrue((self.root / 'steps/002-seed/state_in.pruned').is_file())
        self.assertEqual(steps.prune_snapshots(self.root)['removed'], [])    # idempotent

    def test_rollback_of_kept_step_works_and_removed_step_gives_a_clear_error(self):
        steps.prune_snapshots(self.root)
        flow_ = SimpleNamespace(root=self.root, st={'mode': 'managed'})
        loaded = {}

        class Fake:
            st = {}

            def save(self):
                pass

        def fake_load(root, state=None):
            loaded['state'] = state
            return Fake()
        with mock.patch.object(steps.CellFlow, 'load', side_effect=fake_load):
            steps._rollback(flow_, 'regress')
        self.assertEqual(loaded['state'], {'n': 8})               # the latest call of regress
        # a name whose only snapshots were pruned: simulate by pruning an extra latest call
        (self.root / 'steps/005-explore/state_in.json.gz').unlink()
        (self.root / 'steps/005-explore/state_in.pruned').write_text('x')
        for d in (self.root / 'steps/003-explore',):
            (d / 'state_in.json.gz').unlink() if (d / 'state_in.json.gz').exists() else None
        with self.assertRaisesRegex(steps.StepRefused, 'removed by snapshot pruning'):
            steps._rollback(flow_, 'explore')
        with self.assertRaisesRegex(steps.StepRefused, 'no recorded input state'):
            steps._rollback(flow_, 'nonexistent')


class MaestroDedupTests(unittest.TestCase):
    def test_duplicate_response_json_is_removed_only_when_identical_and_results_read_back(self):
        with tempfile.TemporaryDirectory() as t:
            ws = Path(t) / 'ws'
            same, other = ws / 'run_a', ws / 'run_b'
            for d in (same, other):
                d.mkdir(parents=True)
                (d / 'run.json').write_text('{"x": 1}\n')
            (same / 'response.json').write_text('{"x": 1}\n')
            (other / 'response.json').write_text('{"x": 2}\n')
            res = {'status': 'completed', 'points': [{}, {}]}
            rf = Path(t) / 'results.json'
            write_json(rf, res)
            gone = chain.drop_duplicate_responses(str(ws), {'status': 'completed'}, rf, res)
            self.assertEqual(gone, [str(same / 'response.json')])
            self.assertTrue((other / 'response.json').is_file())
            self.assertTrue((same / 'run.json').is_file())
            # results.json does not read back like the result: nothing is deleted
            (other / 'response.json').write_text('{"x": 2}\n')
            (same / 'response.json').write_text('{"x": 1}\n')
            write_json(rf, {'status': 'completed', 'points': [{}]})
            self.assertEqual(chain.drop_duplicate_responses(str(ws), {}, rf, res), [])
            self.assertTrue((same / 'response.json').is_file())


class LinkTests(unittest.TestCase):
    def test_hard_link_and_copy_fallback(self):
        with tempfile.TemporaryDirectory() as t:
            src = Path(t) / 'chain' / 'results.json'
            write_json(src, {'a': 1})
            dest = Path(t) / 'delivery' / 'maestro' / 'results.json'
            delivery._link_or_copy(src, dest)
            self.assertEqual(os.stat(src).st_ino, os.stat(dest).st_ino)
            self.assertEqual(sha256(src), sha256(dest))
            write_json(src, {'a': 2})                              # atomic replace: the delivered copy is unchanged
            self.assertEqual(read_json(dest), {'a': 1})
            d2 = Path(t) / 'delivery' / 'maestro' / 'run.json'
            with mock.patch('os.link', side_effect=OSError('cross-device')):
                delivery._link_or_copy(src, d2)
            self.assertNotEqual(os.stat(src).st_ino, os.stat(d2).st_ino)
            self.assertEqual(read_json(d2), {'a': 2})
            self.assertIsNone(delivery._link_or_copy(Path(t) / 'missing', Path(t) / 'x' / 'y'))


if __name__ == '__main__':
    unittest.main()
