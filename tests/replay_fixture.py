"""Synthetic receipt fixture; runs a file-copy executable, never an EDA solver."""
from pathlib import Path
import sys
from vco_studio.kernel.catalog import default_project
from vco_studio.kernel.generator import generate
from vco_studio.kernel.simulator import run


def create_result(folder, keep_psf=True, noise=True, project=None):
    """keep_psf=False: the point is purged after extraction like a normal run (psf deleted, result.json marked)."""
    root = Path(folder)
    source = Path(__file__).parent / 'fixtures/stages_psf'
    solver = root / 'replay-stub'
    solver.write_text('#!' + sys.executable + '\n' +
        'from pathlib import Path\nimport shutil\n' +
        'source=Path(' + repr(str(source)) + ')\n' +
        "Path('psf').mkdir()\n" +
        "shutil.copy2(source/'hb.txt', 'psf/hb.fd.pss_hb')\n" +
        ("shutil.copy2(source/'noise.txt', 'psf/hbnoise.pm.pnoise_hbnoise')\n" if noise else '') +
        "Path('spectre.log').write_text('Synthetic replay; no circuit solved.\\n')\n")
    solver.chmod(0o700)
    project = project or default_project('class_b', 'nmos')
    project['simulation'] = dict(project.get('simulation') or {}, keep_psf=bool(keep_psf))
    generate(project, root / 'generated')
    result = run(root / 'generated', root / 'replay', solver=str(solver), env_script='/nonexistent')
    if noise and result['status'] != 'measured':
        raise AssertionError(result)
    return root / 'replay/result.json'
