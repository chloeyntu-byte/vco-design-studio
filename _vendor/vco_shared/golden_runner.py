"""Run every golden vector against the importable ``vco_shared`` and print a JSON report (used by check_vendor.py and
the test suite). ``python -B golden_runner.py GOLDEN_DIR``."""
import json
import os
import shutil
import sys
import tempfile

from goldenlib import golden_files, load_json, materialize

import vco_shared
from vco_shared import vcoif
from vco_shared.edautil import cdslib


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
            # fmp 9323f88 compatibility
            n_fmp += 1
            try:
                libs, warns = cdslib.parse_fmp(entry, env=env)
                got = {'libs': libs, 'warnings': warns}
            except Exception as e:     # noqa: BLE001
                got = {'error': type(e).__name__, 'message': str(e)}
            want = case['expected']['fmp_9323f88']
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


def main():
    golden = sys.argv[1]
    parts = {}
    for name, fn in (('interface', part_interface), ('naming', part_naming), ('cdslib', part_cdslib),
                     ('touchstone', part_touchstone)):
        try:
            parts[name] = fn(golden)
        except Exception as e:     # noqa: BLE001
            parts[name] = {'ok': False, 'checked': 0, 'failures': ['%s: %s' % (type(e).__name__, e)]}
    print(json.dumps({'ok': all(p['ok'] for p in parts.values()), 'version': vco_shared.__version__,
                      'python': sys.version.split()[0], 'parts': parts}, sort_keys=True))


if __name__ == '__main__':
    main()
