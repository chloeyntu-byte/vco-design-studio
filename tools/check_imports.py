"""Check the imports between the layers of vco_studio (data/ownership.json).

    python tools/check_imports.py            report; exit 1 for a new import against the rule, a module without a
                                             layer, or an entry of `known` that no longer exists
    python tools/check_imports.py --all      also list the known ones with their lines
    python tools/check_imports.py --write    rewrite `known` from the code (a longer list needs a reason in review)

Imports inside functions count too, and `importlib` calls with a literal module name. `optional('name')` (common.py)
is allowed from any layer: the caller works without that module.
"""
import ast
import collections
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
PACKAGE = 'vco_studio'
TABLE = ROOT / 'data' / 'ownership.json'


def _target(base, aliases):
    """Modules named by an import whose path inside the package is ``base`` ('' for the package itself)."""
    return [base.split('.')[0]] if base else [a.name for a in aliases]


def imports(path, names):
    """{module of the package: [lines]} imported by one file. A module is a file of the package or one of its folders."""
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
            found = _target(base, node.names)
        elif isinstance(node, ast.Import):
            found = [a.name.split('.')[1] for a in node.names if a.name.startswith(PACKAGE + '.')]
        elif isinstance(node, ast.Call) and getattr(node.func, 'attr', getattr(node.func, 'id', '')) == 'import_module':
            arg = node.args[0] if node.args else None
            if isinstance(arg, ast.Constant) and str(arg.value).startswith(PACKAGE + '.'):
                found = [arg.value.split('.')[1]]
        for name in found:
            if name in names:
                out[name].append(node.lineno)
    return out


def modules():
    """{module: its files}; a folder of the package with an __init__.py is one module."""
    base = ROOT / PACKAGE
    files = {p.stem: [p] for p in base.glob('*.py') if p.stem != '__init__'}
    files.update({p.parent.name: sorted(p.parent.rglob('*.py')) for p in base.glob('*/__init__.py')})
    return files


def survey(table):
    layer = {m: name for name, row in table['layers'].items() for m in row['modules']}
    files = modules()
    problems = ['module %s has no layer in data/ownership.json' % m for m in sorted(set(files) - set(layer))]
    problems += ['data/ownership.json names %s, which does not exist' % m for m in sorted(set(layer) - set(files))]
    twice = [m for m, n in collections.Counter(m for r in table['layers'].values() for m in r['modules']).items() if n > 1]
    problems += ['module %s is in two layers' % m for m in twice]
    edges = {}
    for name, paths in sorted(files.items()):
        mine = layer.get(name)
        allowed = {mine, *table['layers'].get(mine, {}).get('may_import', [])}
        for path in paths:
            for target, lines in imports(path, files).items():
                if mine and target != name and layer.get(target) not in allowed | {None}:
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
