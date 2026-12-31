"""Test environment: the test-only fictional bindings demo_b..demo_d (tests/fixtures/bindings) are registered next to
the shipped demo_a, the user's site profile, packs and private overlay root are not read, and every temporary file of the run (this
process and the launch subprocesses it starts) goes to one folder that is removed when the run ends."""
import atexit
import os
import shutil
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
os.environ['VCO_BINDINGS_PATH'] = str(HERE / 'fixtures' / 'bindings')
os.environ['VCO_SITE'] = str(HERE / 'fixtures' / 'site.json')
os.environ['VCO_USER_BINDINGS'] = str(HERE / 'fixtures' / 'no_user_bindings')   # no ~/.vco-design-studio PDKs
os.environ['VCO_PACKS_PATH'] = ''
os.environ['VCO_PRIVATE_ROOT'] = ''       # no private overlay root (docs/OVERLAY.md)
os.environ['VCO_FLUX_PATH'] = ''          # no Flux unless a test points at its fake Flux
os.environ['VCO_NOGRAPH_DISPLAY'] = 'shared'   # fake Virtuoso children need no private X display

RUN_TMP = tempfile.mkdtemp(prefix='vco-tests-')
os.environ['VCO_USER_STATE'] = str(Path(RUN_TMP) / 'user-state')   # no remembered tool folders of the user
os.environ['TMPDIR'] = RUN_TMP
tempfile.tempdir = RUN_TMP
atexit.register(shutil.rmtree, RUN_TMP, True)


def needs_packs(*families):
    """Skip a test (or a test class) that is about structures whose packs this checkout does not hold: the public
    repository ships Class-B, the other structures are separate packs (docs/PACKS.md)."""
    bundled = HERE.parent / 'packs'
    absent = [f for f in families if not all((bundled / kind / f / 'pack.json').is_file() for kind in ('schematic', 'autodesign'))]
    return unittest.skipIf(absent, 'needs the structure pack ' + ', '.join(absent))
