#!/usr/bin/env python3
"""Export the public tree of this repository (docs/OVERLAY.md "Publishing without the overlay").

    python3.11 tools/publish_public.py --out DIR [--ref HEAD] [--packs all|none|a,b] [--pack-zips DIR]
                                       [--scan RELEASE_SCAN.py] [--compare CHECKOUT] [--commit-to CHECKOUT
                                       --message TEXT --author-name N --author-email E]

The export is the committed tree of --ref (git ls-files / git show; uncommitted edits are not exported) without
``private/`` and without the paths listed under ``exclude`` in ``private/publish.json``. --packs keeps all, none
or the listed structure packs (packs/<kind>/<family>); --pack-zips writes one zip per kept pack. --scan runs a release
scan on the export (``python3 SCAN DIR [--allow DIR/.oss-allow]``; a non-zero exit fails the publish). --compare lists the files that differ
from another checkout (its working tree, .git ignored). --commit-to copies the export into another git checkout
(every tracked file replaced, files that are not exported removed) and commits there; nothing is pushed.
"""
import argparse
import fnmatch
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PRIVATE = 'private/'


def _git(*args, cwd=ROOT, binary=False):
    out = subprocess.run(['git'] + list(args), cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
    return out.stdout if binary else out.stdout.decode('utf-8')


def excludes(ref='HEAD'):
    """Excluded path prefixes / globs: private/ and the list in private/publish.json at ``ref``."""
    out = [PRIVATE]
    try:
        data = json.loads(_git('show', '%s:private/publish.json' % ref))
        out += [str(x) for x in data.get('exclude') or []]
    except (subprocess.CalledProcessError, ValueError):
        pass
    return out


def excluded(rel, patterns):
    for p in patterns:
        if p.endswith('/') and (rel + '/').startswith(p):
            return True
        if rel == p or fnmatch.fnmatch(rel, p):
            return True
    return False


def pack_of(rel):
    parts = rel.split('/')
    return '/'.join(parts[:3]) if len(parts) > 3 and parts[0] == 'packs' else None


def select_files(ref, packs):
    patterns = excludes(ref)
    files = [f for f in _git('ls-tree', '-r', '--name-only', ref).splitlines() if f and not excluded(f, patterns)]
    if packs != 'all':
        keep = set() if packs == 'none' else {x.strip() for x in packs.split(',') if x.strip()}
        files = [f for f in files if pack_of(f) is None or pack_of(f).split('/')[-1] in keep]
    return files


def export(ref, out, packs):
    out = Path(out)
    if out.exists() and any(out.iterdir()):
        raise SystemExit('output folder %s is not empty' % out)
    out.mkdir(parents=True, exist_ok=True)
    files = select_files(ref, packs)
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
        dest.write_bytes(_git('show', '%s:%s' % (ref, f), binary=True))
        if modes.get(f) == '100755':
            dest.chmod(0o755)
    return files


def pack_zips(out, zdir):
    zdir = Path(zdir)
    zdir.mkdir(parents=True, exist_ok=True)
    made = []
    for kind_dir in sorted((Path(out) / 'packs').glob('*')):
        for pack in sorted(p for p in kind_dir.iterdir() if (p / 'pack.json').is_file()):
            z = zdir / ('%s-%s.zip' % (kind_dir.name, pack.name))
            with zipfile.ZipFile(z, 'w', zipfile.ZIP_DEFLATED) as zf:
                for f in sorted(pack.rglob('*')):
                    if f.is_file():
                        zf.write(f, pack.name + '/' + f.relative_to(pack).as_posix())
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
    ap.add_argument('--packs', default='all', help='all | none | comma-separated families')
    ap.add_argument('--pack-zips')
    ap.add_argument('--scan', help='release scan script run as: python3 SCAN OUT')
    ap.add_argument('--compare')
    ap.add_argument('--commit-to')
    ap.add_argument('--message', default='Publish')
    ap.add_argument('--author-name')
    ap.add_argument('--author-email')
    a = ap.parse_args(argv)
    report = {'ref': _git('rev-parse', a.ref).strip(), 'out': str(Path(a.out).resolve()), 'excluded': excludes(a.ref)}
    report['files'] = len(export(a.ref, a.out, a.packs))
    if a.pack_zips:
        report['pack_zips'] = pack_zips(a.out, a.pack_zips)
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
