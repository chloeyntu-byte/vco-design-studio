"""Check the imports between the layers of vco_studio (data/ownership.json).

    python tools/check_imports.py            report; exit 1 for a new import against the rule, a module without a
                                             layer, or an entry of `known` that no longer exists
    python tools/check_imports.py --all      also list the known ones with their lines
    python tools/check_imports.py --write    rewrite `known` from the code (a longer list needs a reason in review)

A layer with a `folder` owns every module of vco_studio/<folder>/ (written `folder.module`); only the modules at the top
of the package are listed one by one. A moved module leaves a forwarding file at its old place (see FORWARD) for callers
outside the package: it needs no layer, and the package itself imports the new place.

The rest of the repository (tests, tools, documents, data) names a module by its present place too, as an import, in
`python -m` or as a path (`mentions`); only the records in RECORDS keep what was true when they were written.

Imports inside functions count too, and `importlib` calls with a literal module name. `optional('name')` (common.py)
is allowed from any layer: the caller works without that module.
"""
import ast
import collections
import json
import os
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
PACKAGE = 'vco_studio'
TABLE = ROOT / 'data' / 'ownership.json'
FORWARD = '''"""Moved to %(path)s; this file keeps the old import path."""
import sys
from %(package)s import %(module)s

sys.modules[__name__] = %(module)s
'''

# histories, archived evidence, published tables, dated source notes and test records: they describe the code of their day;
# so do the dated notes in the recipes of the packs, whose text tests/test_autodesign_recipes.py keeps
RECORDS = ('CHANGELOG.md', 'private/CHANGELOG.md', 'private/data/evidence/', 'private/data/lookup/tables/',
           'private/data/lookup/current.json', 'private/data/schematic/CROSS_VALIDATION.md', 'private/docs/knowledge/sources/',
           'private/docs/references/', 'tests/fixtures/', 'private/tests/fixtures/', '_vendor/')
TEXT = {'', '.csv', '.html', '.il', '.js', '.json', '.jsonl', '.md', '.py', '.sh', '.toml', '.txt', '.yaml', '.yml'}
NAMED = re.compile(r'(?<![\w.])%s(?:\.(\w+)|/(\w+)\.py\b)' % PACKAGE)
FROM = re.compile(r'(?<!\w)from[ \t]+%s[ \t]+import[ \t]+(\([^)]*\)|[^\n#;\'"]*(?:\\\n[^\n#;\'"]*)*)' % PACKAGE)


def _target(base, aliases, names):
    """Modules named by an import whose path inside the package is ``base`` ('' for the package itself)."""
    parts = base.split('.') if base else []
    if len(parts) > 1 and '.'.join(parts[:2]) in names:
        return ['.'.join(parts[:2])]
    inside = [n for n in ('.'.join(parts[:1] + [a.name]) for a in aliases) if n in names]
    return inside or parts[:1]


def forwards(path):
    """True for the forwarding file of a moved module."""
    return 'sys.modules[__name__] = ' in path.read_text(encoding='utf-8')


def imports(path, names):
    """{module of the package: [lines]} imported by one file. ``names``: the modules (see ``modules``)."""
    out = collections.defaultdict(list)
    folders = path.relative_to(ROOT / PACKAGE).parts[:-1]
    for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
        found = []
        if isinstance(node, ast.ImportFrom):
            base = node.module or ''
            if node.level == 0:
                if base.split('.')[0] != PACKAGE:
                    continue
                base = base[len(PACKAGE):].lstrip('.')
            else:
                up = node.level - 1
                if up > len(folders):
                    continue
                base = '.'.join(folders[:len(folders) - up] + ((base,) if base else ()))
            found = _target(base, node.names, names)
        elif isinstance(node, ast.Import):
            found = [n for a in node.names if a.name.startswith(PACKAGE + '.')
                     for n in _target(a.name[len(PACKAGE) + 1:], [], names)]
        elif isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant):
            called, arg = getattr(node.func, 'attr', getattr(node.func, 'id', '')), str(node.args[0].value)
            if called == 'import_module' and arg.startswith(PACKAGE + '.'):
                found = _target(arg[len(PACKAGE) + 1:], [], names)
            elif called == 'optional' and arg in names and forwards(names[arg][0]):
                found = [arg]                  # allowed from any layer, but by its present name
        for name in found:
            if name in names:
                out[name].append(node.lineno)
    return out


def modules(folders=()):
    """{module: its files}. A folder of the package with an __init__.py is one module, but every module of a layer's
    folder counts by itself (`folder.module`)."""
    base = ROOT / PACKAGE

    def inside(place, prefix):
        files = {prefix + p.stem: [p] for p in place.glob('*.py') if p.stem != '__init__'}
        files.update({prefix + p.parent.name: sorted(p.parent.rglob('*.py')) for p in place.glob('*/__init__.py')})
        return files
    files = inside(base, '')
    for folder in folders:
        if (base / folder).is_dir():
            files.update(inside(base / folder, folder + '.'))
            files[folder] = [base / folder / '__init__.py']
    return files


def mentions(text):
    """[(line, name)]: the modules at the top of the package a text names (dotted, as a path, or imported from it)."""
    out = [(m.start(), m[1] or m[2]) for m in NAMED.finditer(text)]
    for m in FROM.finditer(text):
        items = re.sub(r'#[^\n]*', '', m[1]).replace('\\\n', ' ').strip('() \t\n').split(',')
        out += [(m.start(), re.match(r'\w+', item.strip())[0]) for item in items if re.match(r'\w', item.strip())]
    return [(text.count('\n', 0, at) + 1, name) for at, name in sorted(out)]


def record(name):
    return name.startswith(RECORDS) or ('/recipes/' in name and name.endswith('.json'))


def old_places(root=None):
    """Lines of the repository that name a module at the top of the package that is not there: a forwarding file (it goes
    when the callers outside have moved) or a module that was removed."""
    root = pathlib.Path(root or ROOT)
    moved = {p.stem for p in (root / PACKAGE).glob('*.py') if forwards(p)}
    present = {p.stem for p in (root / PACKAGE).iterdir() if p.is_dir() or p.suffix == '.py'} - moved
    out = []
    for folder, below, files in os.walk(root):
        inside = pathlib.Path(folder).relative_to(root).as_posix() + '/'
        inside = '' if inside == './' else inside
        below[:] = sorted(d for d in below if d not in ('.git', '__pycache__') and not record(inside + d + '/'))
        for name in sorted(files):
            path = pathlib.Path(folder, name)
            if path.suffix not in TEXT or record(inside + name) or path.is_symlink():
                continue
            if inside == PACKAGE + '/' and path.stem in moved:
                continue
            try:
                text = path.read_text(encoding='utf-8')
            except (UnicodeDecodeError, OSError):
                continue
            if PACKAGE in text:
                out += ['%s:%d names %s.%s%s' % (inside + name, line, PACKAGE, module, ' by its old place' if module in moved else
                                                 ', which does not exist')
                        for line, module in mentions(text) if module not in present]
    return out


def survey(table):
    layer = {m: name for name, row in table['layers'].items() for m in row['modules']}
    folders = {row['folder']: name for name, row in table['layers'].items() if row.get('folder')}
    files = modules(folders)
    problems = ['vco_studio/%s has no __init__.py' % f for f in sorted(folders) if f in files and not files[f][0].is_file()]
    files = {m: [p for p in paths if p.is_file()] for m, paths in files.items()}
    moved = {m for m, paths in files.items() if len(paths) == 1 and forwards(paths[0])}
    placed = {m: folders[m.split('.')[0]] for m in files
              if m.split('.')[0] in folders and (ROOT / PACKAGE / m.split('.')[0]).is_dir()}
    problems += ['module %s is in the folder of its layer; data/ownership.json does not list it' % m
                 for m in sorted(set(layer) & set(placed))]
    problems += ['module %s has no layer in data/ownership.json' % m for m in sorted(set(files) - set(layer) - set(placed) - moved)]
    problems += ['data/ownership.json names %s, which does not exist' % m for m in sorted(set(layer) - (set(files) - moved))]
    twice = [m for m, n in collections.Counter(m for r in table['layers'].values() for m in r['modules']).items() if n > 1]
    problems += ['module %s is in two layers' % m for m in twice]
    layer.update(placed)
    edges = {}
    for name, paths in sorted(files.items()):
        if name in moved:
            continue
        mine = layer.get(name)
        allowed = {mine, *table['layers'].get(mine, {}).get('may_import', [])}
        for path in paths:
            for target, lines in imports(path, files).items():
                if target in moved:
                    problems.append('%s imports %s by its old place, line %s' % (name, target, ', '.join(map(str, lines))))
                elif mine and target != name and layer.get(target) not in allowed | {None}:
                    edges.setdefault('%s -> %s' % (name, target), (mine, layer[target], []))[2].extend(lines)
    return problems, edges


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    text = TABLE.read_text(encoding='utf-8')
    table = json.loads(text)
    problems, edges = survey(table)
    known = set(table['known'])
    if '--write' in args:
        head = text[:text.index('  "known"')]
        rows = ',\n'.join('    ' + json.dumps(e) for e in sorted(edges))
        TABLE.write_text(head + '  "known": [' + ('\n' + rows + '\n  ' if rows else '') + ']\n}\n', encoding='utf-8')
        known = set(edges)
    for edge in sorted(set(edges) - known):
        mine, other, lines = edges[edge]
        problems.append('new import against the layers: %s (%s -> %s), line %s' % (edge, mine, other, ', '.join(map(str, lines))))
    problems += old_places()
    problems += ['no longer needed in known: %s' % e for e in sorted(known - set(edges))]
    counts = collections.Counter('%s -> %s' % e[:2] for e in edges.values())
    if '--all' in args:
        for edge, (mine, other, lines) in sorted(edges.items(), key=lambda x: (x[1][:2], x[0])):
            print('  %-11s -> %-11s %s  lines %s' % (mine, other, edge, ', '.join(map(str, lines))))
    print('Imports against the layers: %d known%s' % (len(edges), ' (%s)' % ', '.join('%s: %d' % x for x in sorted(counts.items())) if counts else ''))
    if problems:
        print('\n'.join(problems))
    return 1 if problems else 0


if __name__ == '__main__':
    raise SystemExit(main())
