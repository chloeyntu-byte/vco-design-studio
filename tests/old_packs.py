"""The six structure packs as they shipped before the pack kind ``autodesign`` (version 1.0.0, master 9568f4d): each
topology file carries its ``design_recipe`` and three packs a ``coefficients.json``. tests/fixtures/packs_1_0 keeps the
files that differ from the packs of today (pack.json, the topology files, the coefficients); the others are unchanged,
which the ``files_sha256`` of the old manifests confirms (packs.check_files)."""
import json
import shutil
from pathlib import Path

HERE = Path(__file__).resolve().parent
FIXTURE = HERE / 'fixtures' / 'packs_1_0'
FAMILIES = sorted(p.name for p in FIXTURE.iterdir())


def install(root):
    """Write ``root/schematic/<family>/`` for the six old packs; returns ``root``."""
    from vco_studio.kernel import packs
    for family in FAMILIES:
        dest = Path(root) / 'schematic' / family
        shutil.copytree(packs.BUNDLED / 'schematic' / family, dest)
        for src in sorted(p for p in (FIXTURE / family).rglob('*') if p.is_file()):
            target = dest / src.relative_to(FIXTURE / family)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, target)
    return Path(root)


def recipes():
    """{(family, variant, naming): text} of what catalog.recipe() returned for these packs (json.dumps text);
    empty where only Class-B is present."""
    path = HERE / 'fixtures' / 'recipes_1_0.json'
    rows = json.loads(path.read_text(encoding='utf-8'))['recipes'] if path.is_file() else {}
    return {tuple(key.split('/')): text for key, text in rows.items()}
