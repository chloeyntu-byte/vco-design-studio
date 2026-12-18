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
        for c in ('nch_rf', 'nch_25', 'pch_rf', 'pch_dnw', 'mimcap_rf', 'rppoly', 'nch'):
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
        self.assertEqual(seed['roles'], {'nmos': 'nch_rf', 'pmos': 'pch_rf', 'cap': 'mimcap_rf', 'res': 'rppoly'})
        self.assertEqual([Path(p).name for p in seed['models']], ['acme18.scs'])
        roles = {r: {'library': 'acme18', 'cell': c, 'view': 'symbol'} for r, c in seed['roles'].items()}
        path = worklib.register_binding({'name': 'x', 'roles': roles}, 'acme18')
        self.assertEqual(path.parent, self.t / 'userbind')
        rec = worklib.describe(self.t / 'cds_abc.lib', 'MYLIB', probe=False)
        self.assertEqual(rec['pdk'], 'acme18')
        self.assertTrue(rec['locked'])


if __name__ == '__main__':
    unittest.main()
