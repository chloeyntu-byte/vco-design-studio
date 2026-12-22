#!/usr/bin/env python3
"""Check a vendored copy of vco-shared: VERSION, SHA256SUMS, then every golden vector against that copy.

    python3 check_vendor.py VENDOR_DIR [--golden GOLDEN_DIR] [--expect-version 0.1.0] [--json]

VENDOR_DIR is the vendored package directory (the copy of ``vco_shared/``, e.g. ``<tool>/_vendor/vco_shared``) holding
``VERSION`` and ``SHA256SUMS`` as written by ``tools/vendor.py``. Golden vectors: ``--golden``, else
``VENDOR_DIR/golden``. The copy is imported from VENDOR_DIR under the name ``vco_shared`` in a child interpreter
(-B), so it never mixes with another installed copy. Touchstone vectors run only when numpy is importable.
Exit 0 = all checks passed, 1 = a check failed, 2 = bad arguments / files missing. Python 3.6+.

A tool's own test calls it with subprocess, e.g.
    subprocess.run([sys.executable, VENDOR + '/check_vendor.py', VENDOR], check=True)
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SUMS = 'SHA256SUMS'
SKIP = ('__pycache__',)


def _sha(path):
    h = hashlib.sha256()
    with open(path, 'rb') as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def listed_files(root):
    out = []
    for d, dirs, files in os.walk(root):
        dirs[:] = sorted(x for x in dirs if x not in SKIP)
        for f in sorted(files):
            if f.endswith('.pyc') or (d == root and f == SUMS):
                continue
            out.append(os.path.relpath(os.path.join(d, f), root))
    return sorted(out)


def write_sums(root):
    lines = ['%s  %s' % (_sha(os.path.join(root, rel)), rel) for rel in listed_files(root)]
    with open(os.path.join(root, SUMS), 'w') as fh:
        fh.write('\n'.join(lines) + '\n')
    return len(lines)


def check_sums(root):
    problems = []
    path = os.path.join(root, SUMS)
    if not os.path.isfile(path):
        return ['%s missing' % SUMS]
    listed = {}
    with open(path) as fh:
        for n, line in enumerate(fh, 1):
            line = line.rstrip('\n')
            if not line:
                continue
            digest, _, rel = line.partition('  ')
            if len(digest) != 64 or not rel:
                problems.append('%s:%d malformed' % (SUMS, n))
                continue
            listed[rel] = digest
    present = set(listed_files(root))
    for rel, digest in sorted(listed.items()):
        full = os.path.join(root, rel)
        if not os.path.isfile(full):
            problems.append('missing %s' % rel)
        elif _sha(full) != digest:
            problems.append('modified %s' % rel)
    for rel in sorted(present - set(listed)):
        problems.append('not listed %s' % rel)
    return problems


def check_version(root, expect=None):
    path = os.path.join(root, 'VERSION')
    if not os.path.isfile(path):
        return None, ['VERSION missing']
    with open(path) as fh:
        version = fh.read().strip()
    problems = []
    init = os.path.join(root, '__init__.py')
    if os.path.isfile(init):
        with open(init) as fh:
            text = fh.read()
        if "__version__ = '%s'" % version not in text:
            problems.append('VERSION %s differs from __init__.__version__' % version)
    if expect and version != expect:
        problems.append('VERSION %s, expected %s' % (version, expect))
    return version, problems


def run_golden(package_dir, golden_dir, python=None):
    """Run golden_runner.py in a child interpreter with ``package_dir`` importable as ``vco_shared``."""
    tmp = tempfile.mkdtemp(prefix='vco-shared-check-')
    try:
        os.symlink(os.path.abspath(package_dir), os.path.join(tmp, 'vco_shared'))
        runner = os.path.join(HERE, 'golden_runner.py')
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONPATH=tmp + os.pathsep + HERE)
        done = subprocess.run([python or sys.executable, '-B', runner, os.path.abspath(golden_dir)],
                              stdout=subprocess.PIPE, env=env, cwd=tmp)
        try:
            return json.loads(done.stdout.decode())
        except ValueError:
            return {'ok': False, 'error': 'runner failed (exit %d)' % done.returncode,
                    'output': done.stdout.decode()[-2000:]}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('vendor_dir')
    ap.add_argument('--golden')
    ap.add_argument('--expect-version')
    ap.add_argument('--no-sums', action='store_true', help='source checkout: skip SHA256SUMS')
    ap.add_argument('--json', action='store_true')
    a = ap.parse_args(argv)
    root = os.path.abspath(a.vendor_dir)
    golden = os.path.abspath(a.golden or os.path.join(root, 'golden'))
    if not os.path.isfile(os.path.join(root, '__init__.py')) or not os.path.isdir(golden):
        print('vendor dir must be the vco_shared package directory and golden vectors must exist (%s)' % golden)
        return 2
    report = {'vendor_dir': root, 'golden': golden}
    version_file = root if os.path.isfile(os.path.join(root, 'VERSION')) else os.path.dirname(root)
    report['version'], problems = check_version(version_file, a.expect_version)
    if not a.no_sums:
        problems += check_sums(root)
    report['file_problems'] = problems
    report['golden_result'] = run_golden(root, golden)
    report['ok'] = not problems and bool(report['golden_result'].get('ok'))
    if a.json:
        print(json.dumps(report, indent=1, sort_keys=True))
    else:
        g = report['golden_result']
        print('vco-shared %s at %s' % (report['version'], root))
        for p in problems:
            print('  FILE ', p)
        for name, part in sorted((g.get('parts') or {}).items()):
            print('  %-11s %s  checked=%s failures=%d%s' % (name, 'ok  ' if part['ok'] else 'FAIL', part['checked'],
                                                         len(part['failures']),
                                                         ('  (%s)' % part['note']) if part.get('note') else ''))
            for f in part['failures'][:10]:
                print('      ', f)
        if g.get('error'):
            print('  RUNNER', g['error'], g.get('output', ''))
        print('OK' if report['ok'] else 'FAILED')
    return 0 if report['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
