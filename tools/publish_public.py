#!/usr/bin/env python3
"""Export the public tree of this repository (docs/OVERLAY.md "Publishing without the overlay").

    python3.11 tools/publish_public.py --out DIR [--ref HEAD] [--packs all|none|a,b] [--pack-zips DIR]
                                       [--scan RELEASE_SCAN.py] [--compare CHECKOUT] [--commit-to CHECKOUT
                                       --message TEXT --author-name N --author-email E]

The export is the committed tree of --ref (git ls-files / git show; uncommitted edits are not exported) without
``private/`` and without the paths listed under ``exclude`` in ``private/publish.json``. --packs keeps all, none
or the listed structure packs (packs/<kind>/<family>), by default those under ``packs`` in ``private/publish.json``;
paths under ``with_packs`` there ({path: [families]}) go with the packs they are about, and a test marked
``@needs_packs(...)`` for a pack that is not kept is cut from its file. --pack-zips writes one zip per
structure of the repository, kept or not: its schematic pack and its autodesign pack. --scan runs a release
scan on the export (``python3 SCAN DIR [--allow DIR/.oss-allow]``; a non-zero exit fails the publish). --compare lists the files that differ
from another checkout (its working tree, .git ignored). --commit-to copies the export into another git checkout
(every tracked file replaced, files that are not exported removed) and commits there; nothing is pushed.
"""
import argparse
import ast
import fnmatch
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PRIVATE = 'private/'


def _git(*args, cwd=ROOT, binary=False):
    out = subprocess.run(['git'] + list(args), cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
    return out.stdout if binary else out.stdout.decode('utf-8')


def settings(ref='HEAD'):
    """private/publish.json at ``ref``; empty without the file."""
    try:
        return json.loads(_git('show', '%s:private/publish.json' % ref))
    except (subprocess.CalledProcessError, ValueError):
        return {}


def kept_packs(ref, packs=None):
    """The families to keep, or None for all. ``packs``: the --packs text; default: ``packs`` of publish.json."""
    chosen = settings(ref).get('packs') if packs is None else packs
    if chosen in (None, 'all'):
        return None
    names = chosen.split(',') if isinstance(chosen, str) else chosen
    return {x.strip() for x in names if x.strip()} - {'none'}


def excludes(ref='HEAD', packs=None):
    """Excluded path prefixes / globs: private/, the list in private/publish.json at ``ref`` and what goes with a
    pack that is not kept."""
    data, keep = settings(ref), kept_packs(ref, packs)
    out = [PRIVATE] + [str(x) for x in data.get('exclude') or []]
    if keep is not None:
        out += sorted(p for p, families in (data.get('with_packs') or {}).items() if not set(families) <= keep)
    return out


def excluded(rel, patterns):
    for p in patterns:
        if p.endswith('/') and (rel + '/').startswith(p):
            return True
        if rel == p or fnmatch.fnmatch(rel, p):
            return True
    return False


def cut_tests(source, keep):
    """The test file ``source`` without the classes and methods marked ``@needs_packs`` with a family outside ``keep``;
    None when no test is left in it."""
    tree, lines, cut = ast.parse(source), source.split('\n'), set()

    def about_others(node):
        return any(isinstance(d, ast.Call) and getattr(d.func, 'id', None) == 'needs_packs'
                   and not {a.value for a in d.args} <= keep for d in node.decorator_list)

    def drop(node):
        first = min([node.lineno] + [d.lineno for d in node.decorator_list])
        cut.update(range(first, node.end_lineno + 1))
        n = node.end_lineno + 1                      # and the blank lines after it
        while n <= len(lines) and not lines[n - 1].strip():
            cut.add(n)
            n += 1

    left = 0
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        methods = [m for m in node.body if isinstance(m, ast.FunctionDef)]
        tests = [m for m in methods if m.name.startswith('test')]
        gone = tests if about_others(node) else [m for m in tests if about_others(m)]
        if tests and len(gone) == len(tests):
            drop(node)
            continue
        for m in gone:
            drop(m)
        left += len(tests) - len(gone)
    if not cut:
        return source
    text = '\n'.join(l for n, l in enumerate(lines, 1) if n not in cut)
    return text.rstrip('\n') + '\n' if left else None


def pack_of(rel):
    parts = rel.split('/')
    return '/'.join(parts[:3]) if len(parts) > 3 and parts[0] == 'packs' else None


def select_files(ref, packs=None):
    patterns, keep = excludes(ref, packs), kept_packs(ref, packs)
    files = [f for f in _git('ls-tree', '-r', '--name-only', ref).splitlines() if f and not excluded(f, patterns)]
    if keep is not None:
        files = [f for f in files if pack_of(f) is None or pack_of(f).split('/')[-1] in keep]
    return files


def export(ref, out, packs):
    out = Path(out)
    if out.exists() and any(out.iterdir()):
        raise SystemExit('output folder %s is not empty' % out)
    out.mkdir(parents=True, exist_ok=True)
    files, keep, skipped = select_files(ref, packs), kept_packs(ref, packs), []
    modes = {}
    for line in _git('ls-tree', '-r', ref).splitlines():
        meta, _, name = line.partition('\t')
        modes[name] = meta.split()[0]
    for f in files:
        dest = out / f
        dest.parent.mkdir(parents=True, exist_ok=True)
        if modes.get(f) == '120000':
            os.symlink(_git('show', '%s:%s' % (ref, f)), str(dest))
            continue
        data = _git('show', '%s:%s' % (ref, f), binary=True)
        if keep is not None and f.startswith('tests/') and b'@needs_packs(' in data:
            text = cut_tests(data.decode('utf-8'), keep)
            if text is None:
                skipped.append(f)
                continue
            data = text.encode('utf-8')
        dest.write_bytes(data)
        if modes.get(f) == '100755':
            dest.chmod(0o755)
    return [f for f in files if f not in skipped]


def pack_zips(ref, zdir):
    """ds-pack-<family>-<version>.zip of every structure at ``ref``: its schematic pack and its autodesign pack."""
    zdir = Path(zdir)
    zdir.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from vco_studio.kernel.vendored import packkit
    made = []
    with tempfile.TemporaryDirectory() as tmp:
        for f in _git('ls-tree', '-r', '--name-only', ref, 'packs/').splitlines():
            dest = Path(tmp) / f
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(_git('show', '%s:%s' % (ref, f), binary=True))
        for main in sorted((Path(tmp) / 'packs' / 'schematic').iterdir()):
            version = json.loads((main / 'pack.json').read_text(encoding='utf-8'))['version']
            design = Path(tmp) / 'packs' / 'autodesign' / main.name
            z = zdir / ('ds-pack-%s-%s.zip' % (main.name, version))
            packkit.build_zip([main] + ([design] if (design / 'pack.json').is_file() else []), z)
            made.append(str(z))
    return made


def tree_files(d):
    d = Path(d)
    return {p.relative_to(d).as_posix() for p in d.rglob('*') if (p.is_file() or p.is_symlink()) and '.git' not in p.relative_to(d).parts}


def compare(out, other):
    a, b = tree_files(out), tree_files(other)
    changed = sorted(f for f in a & b if (Path(out) / f).read_bytes() != (Path(other) / f).read_bytes())
    return {'only_export': sorted(a - b), 'only_other': sorted(b - a), 'changed': changed}


def commit_to(out, target, message, name, email):
    target = Path(target)
    if not (target / '.git').exists():
        raise SystemExit('%s is not a git checkout' % target)
    for f in _git('ls-files', cwd=target).splitlines():
        p = target / f
        if p.is_file() or p.is_symlink():
            p.unlink()
    for f in sorted(tree_files(out)):
        dest = target / f
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(Path(out) / f), str(dest), follow_symlinks=False)
    _git('add', '-A', '.', cwd=target)
    if not _git('status', '--porcelain', cwd=target).strip():
        return None
    subprocess.run(['git', '-c', 'user.name=' + name, '-c', 'user.email=' + email, 'commit', '-q', '-m', message],
                   cwd=str(target), check=True)
    return _git('rev-parse', 'HEAD', cwd=target).strip()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--out', required=True)
    ap.add_argument('--ref', default='HEAD')
    ap.add_argument('--packs', help='all | none | comma-separated families (default: packs of private/publish.json, else all)')
    ap.add_argument('--pack-zips')
    ap.add_argument('--scan', help='release scan script run as: python3 SCAN OUT')
    ap.add_argument('--compare')
    ap.add_argument('--commit-to')
    ap.add_argument('--message', default='Publish')
    ap.add_argument('--author-name')
    ap.add_argument('--author-email')
    a = ap.parse_args(argv)
    report = {'ref': _git('rev-parse', a.ref).strip(), 'out': str(Path(a.out).resolve()), 'excluded': excludes(a.ref, a.packs)}
    report['files'] = len(export(a.ref, a.out, a.packs))
    if a.pack_zips:
        report['pack_zips'] = pack_zips(a.ref, a.pack_zips)
    status = 0
    if a.scan:
        cmd = [sys.executable, a.scan, a.out]
        if (Path(a.out) / '.oss-allow').is_file():       # reviewed false positives shipped with the tree
            cmd += ['--allow', str(Path(a.out) / '.oss-allow')]
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        report['scan'] = {'exit': r.returncode, 'tail': r.stdout.decode('utf-8', 'replace')[-2000:]}
        status = 1 if r.returncode else 0
    if a.compare:
        report['compare'] = compare(a.out, a.compare)
    if a.commit_to and status == 0:
        if not (a.author_name and a.author_email):
            raise SystemExit('--commit-to needs --author-name and --author-email')
        report['commit'] = commit_to(a.out, a.commit_to, a.message, a.author_name, a.author_email)
    print(json.dumps(report, indent=2))
    return status


if __name__ == '__main__':
    sys.exit(main())
