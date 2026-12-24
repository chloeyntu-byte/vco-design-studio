"""Write the automatic-design packs of structure packs that still carry their design recipes.

A structure pack written before the pack kind ``autodesign`` keeps, in each topology file, a ``design_recipe`` section
and may keep technology-neutral coefficients (``coefficients.json`` under ``"*"``). This tool writes the same content as
the pack ``<family>.autodesign`` (docs/PACKS.md), and can take the section out of the topology files.

    python tools/split_recipes.py --to ROOT [--family F ...] [--requires RANGE] [--version V]
        write ROOT/autodesign/<family>/ for the installed structure packs (all, or the named ones); the structure
        packs are read, not changed. $VCO_PRIVATE_ROOT decides whether the overlay's variant files are the source.
    python tools/split_recipes.py --strip FILE [FILE ...]
        rewrite topology files without their design_recipe section (a maintainer step, with the files_sha256 refresh
        of `launch pack verify <id> --write-manifest` after it)

Nothing here is used at run time: vco_studio/autodesign/recipes.py reads the packs.
"""
import argparse
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vco_studio.autodesign import recipes  # noqa: E402
from vco_studio.kernel import packs  # noqa: E402

README = '''# %(name)s design recipes

How the automatic design tunes the %(name)s structures: the strategy of each slot of the design flow with its
parameters, per variant (`recipes/<variant>.json`). The circuit itself is the structure pack `%(family)s`, which
this pack requires.

Variants: %(variants)s.

The pack is neutral to the technology. Numbers measured on one PDK are not in it: per-PDK coefficients are in the
site's `data/coefficients.json` (docs/OVERLAY.md); lookup-table fragments, known limits and measured evidence stay in
the private supplement of the structure pack. A coefficient a recipe does carry for the structure as such
(`osc_power.y_rail`, `hb.timeout_scale`) has a `note` beside it that says where the value comes from.

Run `launch pack verify %(id)s` to check the pack against the installed structure pack.
'''


def dump(data):
    """The JSON text of a pack file (the form the shipped packs use)."""
    return json.dumps(data, indent=2, ensure_ascii=False) + '\n'


def split(document):
    """(topology document without its design recipe, the recipe or None) of one topology file. The circuit facts a
    structure pack of before kept in the recipe stay with the topology: they move to ``electrical``."""
    from vco_studio.kernel import catalog
    rest = {key: value for key, value in document.items() if key != recipes.LEGACY}
    recipe = document.get(recipes.LEGACY)
    if not isinstance(recipe, dict):
        return rest, None
    facts = catalog.electrical_section(document)
    recipe = {key: value for key, value in recipe.items() if key not in catalog.ELECTRICAL_KEYS or key == 'tail_r'}
    tail = {key: value for key, value in (recipe.pop('tail_r', None) or {}).items() if key in catalog.RECIPE_TAIL_KEYS}
    if tail:
        recipe['tail_r'] = tail
    if facts != (document.get('electrical') or {}):       # facts the recipe section held: now with the circuit
        rest['electrical'] = facts
    return rest, recipe


def neutral(coefficients, family):
    """The technology-neutral part of a structure pack's coefficient file: the ``"*"`` entries of the family."""
    rows = {name: values for name, values in (coefficients.get(packs.ANY_PDK) or {}).items()
            if name == 'family' or name.split('/')[0] == family}
    return {packs.ANY_PDK: rows} if rows else {}


def build(family, root, requires=None, version='1.0.0'):
    """Write ``root/autodesign/<family>/`` from the installed structure pack of ``family``; returns the folder, or None
    when no variant of the pack carries a recipe."""
    structure = packs.require(family, 'schematic')
    found = []
    for entry in structure.variants():
        _, recipe = split(json.loads(structure.file_for(entry['id'], 'topology').read_text(encoding='utf-8')))
        if recipe is not None:
            found.append((entry['id'], recipe))
    if not found:
        return None
    dest = pathlib.Path(root) / recipes.KIND / family
    if dest.exists():
        raise FileExistsError(str(dest))
    (dest / 'recipes').mkdir(parents=True)
    for variant, recipe in found:
        (dest / 'recipes' / (variant + '.json')).write_text(dump(
            {'schema': recipes.RECIPE_SCHEMA, 'family': family, 'variant': variant, 'recipe': recipe}), encoding='utf-8')
    provides = {'recipes': [{'variant': variant, 'recipe': 'recipes/%s.json' % variant} for variant, _ in found]}
    table = neutral(structure.coefficients(), family)
    if table:
        (dest / 'coefficients.json').write_text(dump(table), encoding='utf-8')
        provides['coefficients'] = 'coefficients.json'
    pid = packs.pack_id(family, recipes.KIND)
    name = structure.text('name')
    (dest / 'README.md').write_text(README % {'name': name, 'family': family, 'id': pid,
                                              'variants': ', '.join(variant for variant, _ in found)}, encoding='utf-8')
    if structure.path('LICENSE').is_file():
        (dest / 'LICENSE').write_bytes(structure.path('LICENSE').read_bytes())
    manifest = {'schema': packs.SCHEMA, 'id': pid, 'kind': recipes.KIND, 'family': family,
                'name': {'en': name + ' design recipes'},
                'summary': {'en': 'How the automatic design tunes the %s structures.' % name},
                'version': version, 'order': structure.order, 'api': {'autodesign': '>=' + recipes.api_versions()['autodesign']},
                'requires': [{'id': structure.id, 'version': requires or '>=' + structure.version}],
                'license': structure.manifest.get('license') or 'UNLICENSED', 'provides': provides}
    manifest['files_sha256'] = packs.file_manifest(dest)
    (dest / packs.MANIFEST).write_text(dump(manifest), encoding='utf-8')
    return dest


def strip(path):
    """Rewrite one topology file without its design recipe; True when it had one."""
    path = pathlib.Path(path)
    document = json.loads(path.read_text(encoding='utf-8'))
    rest, recipe = split(document)
    if recipe is None:
        return False
    path.write_text(dump(rest), encoding='utf-8')
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--to', help='pack root to write <root>/autodesign/<family>/ into')
    parser.add_argument('--family', action='append', help='structure family (default: every installed one)')
    parser.add_argument('--requires', help='version range of the structure pack (default: >= its version)')
    parser.add_argument('--version', default='1.0.0', help='version of the written packs')
    parser.add_argument('--strip', nargs='+', metavar='FILE', help='topology files to rewrite without design_recipe')
    args = parser.parse_args(argv)
    if bool(args.to) == bool(args.strip):
        parser.error('give --to ROOT or --strip FILE ...')
    if args.strip:
        print(json.dumps({'stripped': [f for f in args.strip if strip(f)]}, indent=1))
        return 0
    families = args.family or [p.family for p in packs.installed('schematic')]
    written = [str(d) for d in (build(f, args.to, args.requires, args.version) for f in families) if d is not None]
    print(json.dumps({'written': written}, indent=1))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
