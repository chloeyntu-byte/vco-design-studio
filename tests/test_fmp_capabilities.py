"""fmp features come from the fmp CLI (`fmp info --json`, its CLI help as a warned fallback), never from fmp's
source files. The fmp below is a fake shell script."""
import fixture_env  # noqa: F401

import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock

from vco_studio.kernel import passive_model as pm
from vco_studio.kernel.common import ROOT

INFO = '''#!/bin/sh
if [ "$1" = info ]; then
  echo '{"schema": "fmp.info.v1", "version": "9.9", "commit": "abc1234",
         "capabilities": ["quick-model", "segleg-fit", "views", "views:--snp-ports", "views:--open-pin"]}'
  exit 0
fi
exit 2
'''

HELP_ONLY = '''#!/bin/sh
case "$1 $2" in
  "info --json") echo "fmp: error: argument cmd: invalid choice: 'info'" >&2; exit 2;;
  "--help ") echo "usage: fmp [-h] {describe,segleg-fit,segleg-cell,views,quick-cell} ...";;
  "views --help") echo "usage: fmp views [--snp SNP] [--snp-ports P] [--nport-read R]";;
  "segleg-fit --help") echo "usage: fmp segleg-fit [--flux-candidate F] [--ports P]";;
  "segleg-cell --help") echo "usage: fmp segleg-cell [--model M] [--open-pin P]";;
esac
'''


def fake_fmp(root, text):
    script = Path(root) / 'scripts' / 'fmp'
    script.parent.mkdir(parents=True)
    script.write_text(text)
    script.chmod(0o755)
    return script


class FmpCapabilities(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        pm._FMP_CAPS.clear()
        self.addCleanup(pm._FMP_CAPS.clear)

    def tool(self, text):
        script = fake_fmp(self.root / 'fmp', text)
        with mock.patch.dict(os.environ, {'VCO_FMP': str(script)}):
            return pm.fmp_tool()

    def test_info_json_is_the_capability_list(self):
        tool = self.tool(INFO)
        self.assertEqual(tool['capabilities']['source'], 'info')
        self.assertEqual(tool['capabilities']['commit'], 'abc1234')
        self.assertNotIn('warnings', tool)
        self.assertEqual({k for k in pm.FMP_FEATURES if tool[k]}, {'quick', 'segleg', 'views_snp', 'views_ref'})

    def test_without_info_the_cli_help_with_a_warning(self):
        tool = self.tool(HELP_ONLY)
        self.assertEqual(tool['capabilities']['source'], 'cli-help')
        self.assertIn('fmp info --json', tool['warnings'][0])
        self.assertEqual({k for k in pm.FMP_FEATURES if tool[k]},
                         {'segleg', 'flux_candidate', 'views_snp', 'nport_read', 'segleg_ref', 'quick_cell'})

    def test_broken_fmp_turns_features_off(self):
        tool = self.tool('#!/bin/sh\nexit 3\n')
        self.assertFalse(any(tool[k] for k in pm.FMP_FEATURES))
        self.assertTrue(tool['warnings'])

    def test_no_fmp_source_is_read(self):
        # the feature probe of fmp is its CLI: no path into fmp's package appears in the DS code
        hits = [str(f.relative_to(ROOT)) for f in (ROOT / 'vco_studio').rglob('*.py')
                if re.search(r'modelpack/|modelpack\.', f.read_text())]
        self.assertEqual(hits, [])


if __name__ == '__main__':
    unittest.main()
