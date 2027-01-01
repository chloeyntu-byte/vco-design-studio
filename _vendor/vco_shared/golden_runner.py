"""Run every golden vector against the importable ``vco_shared`` and print a JSON report (used by check_vendor.py and
the test suite). ``python -B golden_runner.py GOLDEN_DIR``."""
import json
import os
import shutil
import sys
import tempfile
import zipfile

from goldenlib import golden_files, load_json, materialize

import vco_shared
from vco_shared import artifacts, packkit, roles, vcoif
from vco_shared.edautil import cdslib
from vco_shared.expr import evaluate_expression


def _call(fn, *a):
    try:
        return {'value': fn(*a)}
    except Exception as e:      # noqa: BLE001
        return {'error': type(e).__name__, 'message': str(e)}


def _same(got, exp, message=True):
    if 'error' in exp:
        return 'error' in got and got['error'] == exp['error'] and (not message or got['message'] == exp['message'])
    return 'value' in got and json.dumps(got['value'], sort_keys=True) == json.dumps(exp['value'], sort_keys=True)


def part_interface(golden):
    fails, n = [], 0
    for path in golden_files(golden, 'interface'):
        v = load_json(path)
        x, exp = v['input'], v['expected']
        n += 1
        checks = [('hash', _call(vcoif.section_hash, x), exp['hash'], False)]
        if 'sections' in exp:
            got = {k: _call(vcoif.section_hash, s) for k, s in sorted(x.items()) if isinstance(s, dict)}
            if json.dumps(got, sort_keys=True) != json.dumps(exp['sections'], sort_keys=True):
                fails.append('%s sections' % v['id'])
        if 'ring_hash' in exp:
            checks.append(('ring_hash', _call(vcoif.ring_hash, x), exp['ring_hash'], False))
        if 'normalize_shared' in exp:
            checks.append(('normalize_shared', _call(vcoif.normalize_shared,
                                                     x['passive']['options']['shared_ground_conductors']),
                           exp['normalize_shared'], True))
        if 'pin_mode' in exp:
            checks.append(('pin_mode', _call(vcoif.check_pin_mode, x), exp['pin_mode'], True))
        for name, got, want, msg in checks:
            if not _same(got, want, msg):
                fails.append('%s %s: got %s want %s' % (v['id'], name, json.dumps(got)[:120], json.dumps(want)[:120]))
    return {'ok': not fails and n > 0, 'checked': n, 'failures': fails}


def part_naming(golden):
    fails, n = [], 0
    d = os.path.join(golden, 'naming')
    for path in golden_files(golden, 'naming'):
        name = os.path.basename(path)
        if not name.startswith('split-'):
            continue
        v = load_json(path)
        n += 1
        i = v['input']
        try:
            graph, split = vcoif.split_packaged(i['packaged'], 'VCO_DUT', i['magnet_roles'], i['shielded_magnets'])
            got = {'graph': graph, 'split': split}
        except Exception as e:     # noqa: BLE001
            got = {'error': type(e).__name__, 'message': str(e)}
        if json.dumps(got, sort_keys=True) != json.dumps(v['expected'], sort_keys=True):
            fails.append('%s split_packaged differs' % v['id'])
    roles = load_json(os.path.join(d, 'magnet_roles.json'))
    passives = {}
    for path in golden_files(golden, 'interface'):
        v = load_json(path)
        if v['id'] in roles['expected']:
            passives[v['id']] = v['input']['passive']
    for iid, want in sorted(roles['expected'].items()):
        n += 1
        main, tails = vcoif.magnet_roles(passives[iid])
        got = {'main': main['name'] if main else None, 'tails': sorted(tails)}
        if got != want:
            fails.append('%s magnet_roles %s != %s' % (iid, got, want))
    scalar = load_json(os.path.join(d, 'scalar.json'))
    for nm in scalar['names']:
        n += 1
        got = {'use_of': vcoif.use_of(nm), 'bit_of': vcoif.bit_of(nm), 'bit_of_master': vcoif.bit_of('X', nm),
               'magnet_role': vcoif.magnet_role(nm), 'pin_name': vcoif.pin_name('OUTP', nm),
               'diff_use': vcoif.use_of(nm, True, 2) if nm.startswith('CT_') else None,
               'mode_of': vcoif.mode_of({'hierarchy': 'split'} if nm.startswith('C') else None)}
        if got != scalar['expected'][nm]:
            fails.append('scalar %s: %s != %s' % (nm, got, scalar['expected'][nm]))
    eff = {k: v for k, v in vcoif.USE_ALIAS.items() if k != v}
    for impl, table in scalar['use_alias'].items():
        if {k: v for k, v in table.items() if k != v} != eff:
            fails.append('USE_ALIAS differs from %s' % impl)
    return {'ok': not fails and n > 0, 'checked': n, 'failures': fails}


def part_cdslib(golden):
    doc = load_json(os.path.join(golden, 'cdslib', 'cases.json'))
    fails, n_fmp, n_ic = [], 0, 0
    tmp = tempfile.mkdtemp(prefix='vco-shared-cds-')
    try:
        for case in doc['cases']:
            root = os.path.join(tmp, case['name'])
            os.makedirs(root)
            entry, env = materialize(case, root)
            env = {k: v for k, v in dict(os.environ, **env).items() if k != 'VCO_SHARED_UNSET_VAR'}
            # fmp reference compatibility
            n_fmp += 1
            try:
                libs, warns = cdslib.parse_fmp(entry, env=env)
                got = {'libs': libs, 'warnings': warns}
            except Exception as e:     # noqa: BLE001
                got = {'error': type(e).__name__, 'message': str(e)}
            want = case['expected']['modelpack_rules']
            got = json.loads(json.dumps(got).replace(root, '<root>'))
            if 'error' in want:
                if got.get('error') not in (want['error'], 'CdsLibError') or got.get('message') != want['message']:
                    fails.append('%s fmp: %s != %s' % (case['name'], got, want))
            elif got != want:
                fails.append('%s fmp: %s != %s' % (case['name'], got, want))
            # Virtuoso IC618 behaviour (default options)
            if case.get('ic618'):
                n_ic += 1
                libs = cdslib.read(entry, env=env)['libs']
                for lib, rel in sorted(case['ic618'].items()):
                    have = libs.get(lib)
                    if rel is None:
                        if have is not None and os.path.isdir(have):
                            fails.append('%s ic618 %s: Virtuoso has no usable library, got %s' % (case['name'], lib,
                                                                                                    have))
                    elif have != os.path.join(root, rel):
                        fails.append('%s ic618 %s: %s != %s' % (case['name'], lib, have, os.path.join(root, rel)))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return {'ok': not fails, 'checked': n_fmp + n_ic, 'failures': fails,
            'note': '%d fmp cases, %d IC618 cases' % (n_fmp, n_ic)}


def part_touchstone(golden):
    try:
        import numpy as np
        from vco_shared import touchstone
    except ImportError:
        return {'ok': True, 'checked': 0, 'failures': [], 'note': 'skipped: numpy not available'}
    d = os.path.join(golden, 'touchstone')
    doc = load_json(os.path.join(d, 'expected.json'))
    fails, n = [], 0

    def as_lists(net):
        return {'freq_hz': [float(f) for f in net.freq_hz], 'z0': float(net.z0),
                's': [[[[float(v.real), float(v.imag)] for v in row] for row in m] for m in net.s]}

    def same(got, want, exact=True):
        if exact:
            return json.dumps(got, sort_keys=True) == json.dumps({k: want[k] for k in ('freq_hz', 'z0', 's')},
                                                                  sort_keys=True)
        # lenient mode is numpy arithmetic: the last bits of 10 ** (dB / 20) and exp(j phi) depend on the numpy build
        a, b = np.array(got['s']), np.array(want['s'])
        return got['freq_hz'] == want['freq_hz'] and got['z0'] == want['z0'] and a.shape == b.shape and \
            bool(np.all(np.abs(a - b) <= 1e-14 * np.maximum(1.0, np.abs(b))))
    for name, exp in sorted(doc['read'].items()):
        path = os.path.join(d, name)
        for mode, key in ((True, 'strict_flux'), (False, 'lenient_fmp')):
            n += 1
            want = exp[key]
            try:
                got = as_lists(touchstone.read(path, strict=mode))
            except Exception as e:     # noqa: BLE001
                got = {'error': type(e).__name__, 'message': str(e)}
            if 'error' in want:
                if not mode and 'error' not in got and 'error' not in exp['strict_flux'] and same(got, exp['strict_flux']):
                    continue          # extension: D exponents read leniently too
                if 'error' not in got:
                    fails.append('%s %s: accepted, reference raised %s' % (name, key, want['message'][:60]))
            elif 'error' in got or not same(got, want, exact=mode):
                fails.append('%s %s: %s' % (name, key, got.get('message', 'values differ') if isinstance(got, dict) else ''))
    tmp = tempfile.mkdtemp(prefix='vco-shared-snp-')
    try:
        for name, net in sorted(doc['flux_written'].items()):
            n += 1
            s = np.array([[[complex(*v) for v in row] for row in m] for m in net['s']])
            out = touchstone.write(os.path.join(tmp, name), net['freq_hz'], s, net['z0'], comment=net['comment'])
            with open(out, 'rb') as a, open(os.path.join(d, name), 'rb') as b:
                if a.read() != b.read():
                    fails.append('%s: write() differs from Flux bytes' % name)
            back = touchstone.read(out)
            if not np.array_equal(back.s, s) or list(back.freq_hz) != net['freq_hz']:
                fails.append('%s: round trip differs' % name)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return {'ok': not fails, 'checked': n, 'failures': fails}


def part_expr(golden):
    doc = load_json(os.path.join(golden, 'expr', 'cases.json'))
    fails = []
    for case in doc['cases']:
        got = _call(evaluate_expression, case['expr'], doc['parameters'].get(case['parameters'], {}))
        want = case['expected']
        # SyntaxError / TypeError texts are the interpreter's and change between Python versions
        if not _same(got, want, want.get('error') not in ('SyntaxError', 'TypeError')):
            fails.append('%r %s: %s != %s' % (case['expr'], case['parameters'] or '', got, want))
    return {'ok': not fails and bool(doc['cases']), 'checked': len(doc['cases']), 'failures': fails}


def _write_tree(root, files):
    for rel, text in files.items():
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w', encoding='utf-8') as fh:
            fh.write(text)


def _write_zip(path, case):
    members = {n: t.encode('utf-8') for n, t in case['members'].items()}
    sums = case['sums']
    if sums is not False:
        listed = {n: packkit._sha(b) for n, b in members.items()}
        listed.update(sums if isinstance(sums, dict) else {})
        members[packkit.SUMS] = ''.join('%s  %s\n' % (h, n) for n, h in sorted(listed.items())).encode()
    with zipfile.ZipFile(path, 'w') as z:
        for name, data in members.items():
            z.writestr(name, data)


def part_packs(golden):
    doc = load_json(os.path.join(golden, 'packs', 'cases.json'))
    fails, n = [], [0]

    def expect(what, got, want):
        n[0] += 1
        if got != want:
            fails.append('%s: %r != %r' % (what, got, want))

    def one_error(what, errors, text):          # text None: no error at all; else one of the errors holds it
        if text is None:
            expect(what, errors, [])
        else:
            expect(what + ' (%s in %s)' % (text, errors), any(text in e for e in errors), True)
    for have, spec, want in doc['versions']:
        got = _call(packkit.version_ok, have, spec)
        expect('version %s %r' % (have, spec), 'error' if 'error' in got else got['value'], want)
    for name, kind, id in doc['ids']:
        expect('id %s' % id, (packkit.pack_id(name, kind), packkit.split_id(id)), (id, (name, kind)))
    for ref, want in doc['refs']:
        got = _call(packkit.parse_ref, ref)
        expect('ref %s' % ref, list(got['value']) if 'value' in got else None, want)
    for i, case in enumerate(doc['manifests']):
        one_error('manifest %d' % i, packkit.validate(case['manifest'], case['folder']), case['error'])
    row = doc['requires']
    expect('requires', [r['ok'] for r in packkit.requires(row['manifest'], row['installed'])], row['ok'])
    tmp = tempfile.mkdtemp(prefix='vco-shared-packs-')
    try:
        tree = os.path.join(tmp, 'tree')
        _write_tree(tree, doc['files']['tree'])
        expect('files_sha256', packkit.file_manifest(tree), doc['files']['files_sha256'])
        expect('digest', packkit.files_digest(doc['files']), doc['files']['digest'])
        for i, case in enumerate(doc['zips']):
            path = os.path.join(tmp, '%d.zip' % i)
            _write_zip(path, case)
            got = _call(packkit.read_zip, path)
            if 'error' in case:
                one_error('zip %s' % case['name'], [got.get('message', '')], case['error'])
                continue
            packs = {p['manifest']['id']: p for p in got.get('value', [])}
            expect('zip %s packs' % case['name'], sorted(packs), sorted(case['packs']))
            for id, texts in case['packs'].items():
                errors = packs[id]['errors'] if id in packs else ['absent']
                expect('zip %s %s' % (case['name'], id), len(errors) >= len(texts) if texts else errors, True if texts else [])
                for text in texts:
                    one_error('zip %s %s' % (case['name'], id), errors, text)
            expect('zip %s code' % case['name'], sorted(c for p in packs.values() for c in p['code']), case['code'])
        scan, roots = doc['scan'], []
        for source, files in scan['roots']:
            _write_tree(os.path.join(tmp, source), files)
            roots.append((source, os.path.join(tmp, source)))
        got = packkit.scan(roots, scan['kinds'])
        expect('scan packs', [[p['id'], p['manifest'].get('version'), p['source'], p['foreign']] for p in got['packs']], scan['packs'])
        expect('scan shadowed', [[p['id'], p['manifest'].get('version'), p['source']] for p in got['shadowed']], scan['shadowed'])
        expect('scan errors', [os.path.relpath(e['path'], roots[0][1]) for e in got['errors']], scan['errors'])
        # build -> read: the same packs, whatever the order of the folders
        folders = [p['dir'] for p in packkit.scan(roots)['packs'] if p['manifest'].get('files_sha256')]
        made = [packkit.build_zip(f, os.path.join(tmp, 'out%d.zip' % i)) for i, f in enumerate((folders, folders[::-1]))]
        expect('build is reproducible', made[0]['sha256'], made[1]['sha256'])
        expect('build and read', sorted((p['manifest']['id'], p['prefix'], p['errors'] == []) for p in packkit.read_zip(made[0]['zip'])),
               [('coded.passive', 'passive/coded/', True), ('demo.layout', 'layout/demo/', True)])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return {'ok': not fails, 'checked': n[0], 'failures': fails}


def part_roles(golden):
    doc = load_json(os.path.join(golden, 'roles', 'cases.json'))
    fails = []
    for i, case in enumerate(doc['cases']):
        got = roles.check(case['packaged'])
        if len(got) != len(case['errors']) or not all(t in e for t, e in zip(case['errors'], got)):
            fails.append('case %d: %s != %s' % (i, got, case['errors']))
    return {'ok': not fails, 'checked': len(doc['cases']), 'failures': fails}


def part_artifacts(golden):
    doc = load_json(os.path.join(golden, 'artifacts', 'cases.json'))
    fails = []
    for i, case in enumerate(doc['lists']):
        try:
            got = artifacts.files_hash(case['files'])
        except ValueError as e:
            got = str(e)
        if got != case['hash'] if 'hash' in case else case['error'] not in got:
            fails.append('list %d: %s' % (i, got))
    for i, case in enumerate(doc['documents']):
        got = artifacts.check(case['doc'])
        if len(got) != len(case['errors']) or not all(t in e for t, e in zip(case['errors'], got)):
            fails.append('document %d: %s != %s' % (i, got, case['errors']))
    return {'ok': not fails, 'checked': len(doc['lists']) + len(doc['documents']), 'failures': fails}


def main():
    golden = sys.argv[1]
    parts = {}
    for name, fn in (('interface', part_interface), ('naming', part_naming), ('cdslib', part_cdslib),
                     ('touchstone', part_touchstone), ('expr', part_expr), ('packs', part_packs), ('roles', part_roles),
                     ('artifacts', part_artifacts)):
        try:
            parts[name] = fn(golden)
        except Exception as e:     # noqa: BLE001
            parts[name] = {'ok': False, 'checked': 0, 'failures': ['%s: %s' % (type(e).__name__, e)]}
    print(json.dumps({'ok': all(p['ok'] for p in parts.values()), 'version': vco_shared.__version__,
                      'python': sys.version.split()[0], 'parts': parts}, sort_keys=True))


if __name__ == '__main__':
    main()
