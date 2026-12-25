import fixture_env  # noqa: F401
"""Vendored vco-shared (_vendor/vco_shared): the copy is intact, imported from _vendor only, and -- when golden
vectors are available (VCO_SHARED_GOLDEN, or a vco-shared checkout of the same version next to this repository) --
reproduces every golden vector. The public repository does not carry the golden data, so that check is skipped
without it. Also: DS's interface schema file is the vendored one, and the passivity rule of the Passive nport."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
import warnings
from pathlib import Path

import numpy as np

from vco_studio.kernel import hierarchy, interface_v1, lvs_cdl, nport_presim, passive_metrics, vendored
from vco_studio.kernel.common import ROOT, sha256

VENDOR = ROOT / '_vendor' / 'vco_shared'


def golden_dir():
    """Golden vectors of vco-shared VCO_SHARED_VERSION, or None."""
    env = os.environ.get('VCO_SHARED_GOLDEN')
    if env:
        return Path(env)
    sibling = ROOT.parent / 'vco-shared'
    try:
        same = (sibling / 'VERSION').read_text().strip() == vendored.VCO_SHARED_VERSION
    except OSError:
        return None
    return sibling / 'golden' if same and (sibling / 'golden').is_dir() else None


def _check_vendor_module():
    spec = importlib.util.spec_from_file_location('ds_check_vendor', str(VENDOR / 'check_vendor.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class VendoredCopy(unittest.TestCase):
    def test_version_and_origin(self):
        import vco_shared
        self.assertEqual(vco_shared.__version__, vendored.VCO_SHARED_VERSION)
        self.assertEqual((VENDOR / 'VERSION').read_text().strip(), vendored.VCO_SHARED_VERSION)
        self.assertEqual(Path(vco_shared.__file__).resolve().parent, VENDOR.resolve())
        self.assertEqual(sum(1 for p in sys.path if Path(p).name == '_vendor'), 1)

    def test_sha256sums(self):
        self.assertEqual(_check_vendor_module().check_sums(str(VENDOR)), [])

    def test_no_golden_data_in_the_repository(self):
        self.assertFalse((VENDOR / 'golden').exists())

    def test_golden_vectors(self):
        golden = golden_dir()
        if golden is None:
            self.skipTest('no vco-shared golden vectors (set VCO_SHARED_GOLDEN)')
        run = subprocess.run([sys.executable, '-B', str(VENDOR / 'check_vendor.py'), str(VENDOR), '--golden',
                              str(golden), '--expect-version', vendored.VCO_SHARED_VERSION],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(run.returncode, 0, run.stdout)
        for kind in ('artifacts', 'cdslib', 'interface', 'naming', 'packs', 'touchstone'):
            self.assertRegex(run.stdout, r'%s\s+ok' % kind)


class DsUsesTheVendoredRules(unittest.TestCase):
    def test_interface_and_naming_are_the_vendored_functions(self):
        from vco_shared import vcoif
        self.assertIs(interface_v1.section_hash, vcoif.section_hash)
        self.assertIs(interface_v1.canonical, vcoif.canonical)
        self.assertIs(interface_v1.normalize_shared, vcoif.normalize_shared)
        self.assertIs(hierarchy.split_packaged, vcoif.split_packaged)
        self.assertIs(hierarchy.use_of, vcoif.use_of)
        self.assertEqual(hierarchy.use_of('MB_1'), 'ISRC')
        self.assertEqual(hierarchy.use_of('BIAS'), 'ISRC')
        self.assertTrue(lvs_cdl.is_magnetic({'name': 'IND_X'}))

    def test_interface_schema_file_is_the_vendored_one(self):
        ds = json.loads((ROOT / 'data' / 'schemas' / 'vco.interface.v1.schema.json').read_text())
        self.assertEqual(ds, interface_v1.schema())


def _s2p(path, rows):
    path.write_text('# Hz S RI R 50\n' + ''.join('%g %s\n' % (f, ' '.join('%.17g 0' % v for v in vals))
                                                 for f, vals in rows))


class Passivity(unittest.TestCase):
    """Shared rule min eig(I - S^H S) >= -1e-6; the former sigma_max <= 1 + 1e-6 limit still refuses."""

    def test_borderline_model_warns_and_is_accepted(self):
        s11 = 1 + 7e-7                     # sigma_max 1 + 7e-7: lambda_min = -1.4e-6, below -1e-6
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / 'model.s2p'
            _s2p(src, [(0, (0.1, 0, 0, 0.4)), (1e9, (s11, 0, 0, 0.4))])
            identity = {'sha256': sha256(src), 'port_order': ['A', 'B']}
            receipt = nport_presim.freeze_open_model(src, identity, [])
            self.assertTrue(receipt['passivity']['passed'])
            self.assertNotIn('warning', receipt['passivity'])
            self.assertEqual(len(identity['warnings']), 1)
            self.assertIn('slightly non-passive at 1e+09 Hz', identity['warnings'][0])
            # the warning is not part of the receipt: a frozen receipt still compares equal
            self.assertEqual(nport_presim.freeze_open_model(src, identity, [], frozen=receipt), receipt)
            self.assertEqual(len(identity['warnings']), 1)
            with warnings.catch_warnings(record=True) as seen:
                warnings.simplefilter('always')
                nport_presim.open_response(src, ['A', 'B'], [])
            self.assertEqual([w.category for w in seen], [nport_presim.PassivityWarning])
            pv = passive_metrics.passivity(np.array([[[s11, 0], [0, 0.4]]]))
            self.assertFalse(pv['passive'])

    def test_passive_model_has_no_warning_and_gross_violation_refuses(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / 'model.s2p'
            _s2p(src, [(0, (0.1, 0, 0, 0.4)), (1e9, (1 + 4e-7, 0, 0, 0.4))])    # lambda_min -8e-7: passive
            identity = {'sha256': sha256(src), 'port_order': ['A', 'B']}
            nport_presim.freeze_open_model(src, identity, [])
            self.assertEqual(identity.get('warnings', []), [])
            _s2p(src, [(0, (0.1, 0, 0, 0.4)), (1e9, (1 + 2e-6, 0, 0, 0.4))])
            with self.assertRaisesRegex(ValueError, 'failed passivity at 1e\\+09 Hz'):
                nport_presim.open_response(src, ['A', 'B'], [])


if __name__ == '__main__':
    unittest.main()
