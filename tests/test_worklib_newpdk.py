"""A work library whose technology library no registered binding declares: the technology library is the device
library of a new PDK (cells read from its folders, roles guessed, model files found near it), saved in the user
binding folder after resolving, then matched and locked."""
import fixture_env  # noqa: F401 - test bindings, no user site
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vco_studio import pdkreg, worklib


class NewPdkFromTechnology(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        t = self.t = Path(tmp.name)
        tech = t / 'acme18'
        tech.mkdir()
        (tech / 'tech.db').write_text('x')
        for c in ('nfet_rf', 'nfet_25', 'pfet_rf', 'pfet_dnw', 'platecap_rf', 'res_poly', 'nfet'):
            (tech / c / 'symbol').mkdir(parents=True)
        (t / 'models' / 'spectre').mkdir(parents=True)
        (t / 'models' / 'spectre' / 'acme18.scs').write_text('library x\nsection tt\nends tt\n')
        (t / 'MYLIB').mkdir()
        (t / 'MYLIB' / 'data.dm').write_bytes(b'\x00techLibName\x00acme18\x00')
        (t / 'cds_abc.lib').write_text('DEFINE acme18 acme18\nDEFINE MYLIB MYLIB\n')
        patcher = mock.patch.object(pdkreg, 'USER_DIR', t / 'userbind')
        patcher.start()
        self.addCleanup(patcher.stop)
        pdkreg.reset_cache()
        self.addCleanup(pdkreg.reset_cache)

    def test_seed_register_and_lock(self):
        rec = worklib.describe(self.t / 'cds_abc.lib', 'MYLIB', probe=False)
        self.assertEqual(rec['tech_library'], 'acme18')
        self.assertIsNone(rec['pdk'])
        seed = worklib.seed_binding(rec['cds_lib'], 'acme18')
        self.assertEqual(seed['roles'], {'nmos': 'nfet_rf', 'pmos': 'pfet_rf', 'cap': 'platecap_rf', 'res': 'res_poly'})
        self.assertEqual([Path(p).name for p in seed['models']], ['acme18.scs'])
        roles = {r: {'library': 'acme18', 'cell': c, 'view': 'symbol'} for r, c in seed['roles'].items()}
        path = worklib.register_binding({'name': 'x', 'roles': roles}, 'acme18')
        self.assertEqual(path.parent, self.t / 'userbind')
        rec = worklib.describe(self.t / 'cds_abc.lib', 'MYLIB', probe=False)
        self.assertEqual(rec['pdk'], 'acme18')
        self.assertTrue(rec['locked'])


if __name__ == '__main__':
    unittest.main()


class AutoRuntimeProfile(unittest.TestCase):
    """Without a configured runtime profile the Studio uses the virtuoso the user's shell finds."""

    def test_virtuoso_on_path_or_a_clear_error(self):
        from vco_studio import pdk
        with tempfile.TemporaryDirectory() as t:
            v = Path(t) / 'virtuoso'
            v.write_text('#!/bin/sh\n')
            v.chmod(0o755)
            env = {'PATH': t, 'VCO_STUDIO_NATIVE_PROFILE': ''}
            with mock.patch.dict(os.environ, env), mock.patch('vco_studio.site.load', return_value={}):
                prof = pdk.load_profile()
                self.assertEqual(prof['virtuoso'], str(v))
                self.assertEqual(prof['name'], 'auto')
            with mock.patch.dict(os.environ, {'PATH': '/nonexistent', 'VCO_STUDIO_NATIVE_PROFILE': '', 'CDSHOME': '',
                                              'CDS_INST_DIR': '', 'CDSDIR': ''}), \
                    mock.patch('vco_studio.site.load', return_value={}):
                with self.assertRaises(ValueError) as ctx:
                    pdk.load_profile()
                self.assertIn('Virtuoso was not found', str(ctx.exception))
