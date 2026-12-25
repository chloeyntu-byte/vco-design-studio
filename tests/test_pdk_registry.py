"""PDK registry, supply from the binding, the capability validator, fit calibration and onboarding (docs/NEW_PDK.md).
Only fictional bindings are used: the shipped demo_a and the test-only demo_b..demo_d (tests/fixtures/bindings)."""
import fixture_env  # noqa: F401 - test bindings, no user site
import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from vco_studio.kernel import catalog, generator, pdkreg, spec as S
from vco_studio.kernel.common import ROOT, read_json

DEMO = ROOT / 'data/pdk_bindings/demo_a.json'


class Env:
    """Register the bindings of ``folder`` (plus the test fixtures) for the duration of a block."""

    def __init__(self, folder):
        paths = os.pathsep.join([str(folder), os.environ.get('VCO_BINDINGS_PATH', '')])
        self.p = mock.patch.dict(os.environ, {'VCO_BINDINGS_PATH': paths})

    def __enter__(self):
        self.p.start()
        pdkreg.reset_cache()

    def __exit__(self, *a):
        self.p.stop()
        pdkreg.reset_cache()


def _new_pdk(folder, pdk_id='newpdk40', **extra):
    """A new PDK: the demo devices registered under another id, aliases and supply."""
    b = read_json(DEMO)
    b['pdk'] = {'id': pdk_id, 'aliases': ['New Fab 40 RF'], 'node_nm': 40}
    b.update(vdd_nominal=1.1, vdd_max=1.21)
    b.pop('vdd_design', None)
    b.update(extra)
    f = Path(folder) / ('%s.json' % pdk_id)
    f.write_text(json.dumps(b, indent=1))
    return f


class Registry(unittest.TestCase):
    def test_shipped_and_test_ids_and_aliases(self):
        self.assertIn('demo_a', pdkreg.ids())
        self.assertEqual(S.canonical_pdk('Generic Demo'), 'demo_a')
        self.assertEqual(S.canonical_pdk('DEMO_A'), 'demo_a')
        self.assertIsNone(pdkreg.canonical('some other process'))
        self.assertEqual(Path(catalog.resolve_binding_ref('demo_a')), DEMO)

    def test_new_pdk_is_accepted_everywhere(self):
        with TemporaryDirectory() as tmp, Env(tmp):
            _new_pdk(tmp)
            self.assertIn('newpdk40', pdkreg.ids())
            s, _ = S.validate({'pdk': 'New Fab 40 RF', 'frequency_band_hz': [9e9, 11e9], 'power_max_mw': 3})
            self.assertEqual((s['pdk'], s['vdd_v']), ('newpdk40', 1.1))
            p = catalog.default_project('class_b', 'nmos', spec=s)
            self.assertEqual((p['pdk'], p['parameters']['vdd']), ('newpdk40', 1.1))
            self.assertEqual(Path(p['binding']).name, 'newpdk40.json')
            m = generator.generate(p, Path(tmp) / 'gen')
            self.assertIn('physical_identity', m)
            # PDK-specific data falls back cleanly: no lookup rows, no known limits
            from vco_studio.autodesign import select
            self.assertEqual(select.rank('newpdk40', 10e9, 3.0), [])
            self.assertIsNone(select.known_limit('newpdk40', 'class_b', 'nmos', 10e9, 3.0))

    def test_unknown_pdk_is_actionable(self):
        with self.assertRaisesRegex(ValueError, 'not registered .*launch pdk onboard.*NEW_PDK'):
            S.validate({'pdk': 'nosuch', 'frequency_band_hz': [9e9, 11e9], 'power_max_mw': 3})
        with self.assertRaisesRegex(ValueError, 'not registered'):
            catalog.default_project('class_b', 'nmos', 'nosuch')

    def test_env_binding_shadows_shipped(self):
        with TemporaryDirectory() as tmp, Env(tmp):
            b = read_json(DEMO)
            b['vdd_nominal'] = 1.05
            (Path(tmp) / 'mine.json').write_text(json.dumps(b))
            reg = pdkreg.registry()
            self.assertEqual(reg['pdks']['demo_a']['file'], str(Path(tmp) / 'mine.json'))
            self.assertEqual(reg['shadowed'][0]['id'], 'demo_a')

    def test_identity_does_not_depend_on_the_binding_location(self):
        with TemporaryDirectory() as tmp:
            a = generator.generate(catalog.default_project('class_b', 'nmos', 'demo_a'), Path(tmp) / 'a')
            moved = Path(tmp) / 'moved'
            moved.mkdir()
            b = read_json(DEMO)
            (moved / 'demo_a.json').write_text(json.dumps(b))
            with Env(moved):
                c = generator.generate(catalog.default_project('class_b', 'nmos', 'demo_a'), Path(tmp) / 'c')
            self.assertEqual(a['graph_hash'], c['graph_hash'])
            self.assertEqual(a['physical_identity'], c['physical_identity'])


class Supply(unittest.TestCase):
    def test_explicit_and_derived_levels(self):
        demo = pdkreg.supply(read_json(DEMO))
        self.assertEqual((demo['design']['min'], demo['design']['max'], demo['design']['derived']), (0.9, 1.1, False))
        self.assertEqual(demo['design']['levels'][-1], 1.1)
        self.assertEqual((demo['bank_logic'], demo['default']), (1.0, 1.0))
        with TemporaryDirectory() as tmp:
            derived = pdkreg.supply(read_json(_new_pdk(tmp)))           # no vdd_design: derived from nominal / max
        self.assertTrue(derived['design']['derived'])
        self.assertEqual(derived['design']['min'], 1.1)
        self.assertTrue(all(1.1 <= v <= 1.21 for v in derived['design']['levels']))
        self.assertEqual(pdkreg.levels({'min': 0.9, 'max': 1.2, 'step': 0.05})[-1], 1.2)

    def test_project_vdd_follows_the_binding(self):
        p = catalog.default_project('class_b', 'nmos', 'demo_c')
        self.assertEqual(p['parameters']['vdd'], 1.2)
        self.assertEqual(S.nominal_vdd('demo_a'), 1.0)


class SupplyLimit(unittest.TestCase):
    """One rule for registration and generation: a free-VDD design level never exceeds vdd_max."""

    def _over(self):
        b = read_json(DEMO)
        b['vdd_design'] = dict(b['vdd_design'], max=1.3)          # synthetic: above vdd_max 1.1
        return b

    def test_registration_rejects_a_range_above_vdd_max(self):
        rep = pdkreg.check(self._over(), purposes=['register'])
        self.assertEqual(rep['purposes']['register'], 'missing')
        self.assertTrue(any('supply.vdd_design' in m and 'above vdd_max' in m for m in rep['missing']))
        self.assertEqual(pdkreg.vdd_design_excess(self._over()), {'declared': 1.3, 'limit': 1.1})
        self.assertIsNone(pdkreg.vdd_design_excess(read_json(DEMO)))

    def test_generation_grid_is_clipped_to_vdd_max(self):
        sup = pdkreg.supply(self._over())
        self.assertEqual(sup['design']['max'], 1.1)
        self.assertEqual(sup['design']['clipped'], {'declared': 1.3, 'limit': 1.1})
        self.assertLessEqual(max(sup['design']['levels']), 1.1 + 1e-9)

    def test_quantized_levels_never_exceed_the_limit(self):
        # synthetic high-precision range: rounding to 0.1 mV must not lift the top level above vdd_max
        b = read_json(DEMO)
        b['vdd_max'] = 1.09997
        b['vdd_design'] = dict(b['vdd_design'], min=0.90003, max=1.09997, step=0.09997)
        self.assertEqual(pdkreg.check(b, purposes=['register'])['purposes']['register'], 'ok')
        lv = pdkreg.supply(b)['design']['levels']
        self.assertEqual(len(lv), 3)
        self.assertLessEqual(max(lv), 1.09997)
        self.assertGreaterEqual(min(lv), 0.90003)
        self.assertEqual(lv, sorted(set(lv)))
        for lo, hi, st in ((0.9, 1.1, 0.05), (0.8, 1.2, 0.033), (1.0, 1.0, 0.05), (0.90004, 1.00004, 0.00001)):
            lv = pdkreg.levels({'min': lo, 'max': hi, 'step': st})
            self.assertTrue(lv and lo <= lv[0] and lv[-1] <= hi, (lo, hi, st, lv[:3], lv[-3:]))

    def test_free_vdd_levels_of_the_demo_stay_within_vdd_max(self):
        from vco_studio.autodesign import gainmodel
        levels = gainmodel.vdd_levels(catalog.default_project('class_b', 'nmos', 'demo_a'))
        self.assertTrue(levels)
        self.assertLessEqual(max(levels), read_json(DEMO)['vdd_max'] + 1e-9)


class ModelPaths(unittest.TestCase):
    def test_check_resolves_site_tokens_like_the_generator(self):
        rep = pdkreg.check(DEMO, purposes=['netlist'])
        self.assertEqual(rep['purposes']['netlist'], 'ok')
        f = [i for i in rep['items'] if i['capability'] == 'models.file']
        self.assertTrue(f and all(i['status'] == 'ok' for i in f))

    def test_placeholder_is_readable_but_not_simulatable(self):
        rep = pdkreg.check(DEMO, purposes=['simulate'])
        c = [i for i in rep['items'] if i['capability'] == 'models.content']
        self.assertEqual([i['status'] for i in c], ['missing'])
        self.assertEqual(rep['verdict'], 'missing')
        with TemporaryDirectory() as tmp:
            m = Path(tmp) / 'models.scs'
            m.write_text('// synthetic\nsimulator lang=spectre\nmodel demo_nmos bsim4 type=n\n')
            b = read_json(DEMO)
            b['model_includes'] = [{'path': str(m)}]
            rep2 = pdkreg.check(b, purposes=['simulate'])
        self.assertEqual([i['status'] for i in rep2['items'] if i['capability'] == 'models.content'], ['ok'])


class Validator(unittest.TestCase):
    def test_demo_registers_and_netlists(self):
        rep = pdkreg.check(DEMO, purposes=['register', 'netlist'])
        self.assertEqual(rep['schema'], 'vco.pdk-check.v1')
        self.assertEqual(rep['purposes']['register'], 'ok')
        self.assertEqual(rep['purposes']['netlist'], 'ok')
        self.assertNotIn('layout', rep['purposes'])
        binding = read_json(DEMO)
        binding['layout'] = {'rules': 'external-rules.json'}
        self.assertEqual(rep['purposes'], pdkreg.check(binding, purposes=['register', 'netlist'])['purposes'])

    def test_incomplete_binding_lists_what_to_fill(self):
        b = read_json(DEMO)
        b.pop('vdd_max')
        del b['roles']['nmos']['netlist_parameter_map']['nf']
        b['model_includes'].append({'path': '/nonexistent/models.scs', 'section': 'tt'})
        rep = pdkreg.check(b)
        caps = {i['capability']: i['status'] for i in rep['items']}
        self.assertEqual(caps['supply.vdd_max'], 'missing')
        self.assertEqual(caps['roles.nmos'], 'missing')
        self.assertEqual(caps['models.file'], 'missing')
        self.assertEqual(rep['purposes']['netlist'], 'missing')
        self.assertTrue(any('netlist_parameter_map.nf' in m for m in rep['missing']))
        with self.assertRaises(pdkreg.BindingIncomplete) as ctx:
            pdkreg.require(b, ['netlist'])
        self.assertIn('launch pdk check', str(ctx.exception))

    def test_cli_list_and_check(self):
        env = dict(os.environ)
        r = subprocess.run([str(ROOT / 'launch'), 'pdk', 'list'], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           text=True, timeout=120, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('demo_a', [p['id'] for p in json.loads(r.stdout)['pdks']])
        r = subprocess.run([str(ROOT / 'launch'), 'pdk', 'check', 'demo_a', '--purpose', 'register'],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120, env=env)
        self.assertEqual(json.loads(r.stdout)['purposes']['register'], 'ok')


class MagneticFit(unittest.TestCase):
    def test_fit_calibration_is_declared_by_the_binding(self):
        ok, why = pdkreg.fit_calibration(read_json(DEMO))
        self.assertFalse(ok)
        self.assertIn('fit_calibrated', why)
        b = read_json(DEMO)
        b['magnetics'] = {'fit_calibrated': True}
        self.assertTrue(pdkreg.fit_calibration(b)[0])
        caps = {i['capability']: i['status'] for i in pdkreg.check(read_json(DEMO))['items']}
        self.assertEqual(caps['magnetics.fit'], 'warning')

    def test_quick_model_calibration_is_declared_by_the_binding(self):
        from vco_studio.kernel import passive_model as pm
        p = catalog.default_project('class_b', 'nmos', 'demo_a')
        self.assertFalse(pm.quick_calibration(p)[0])
        b = read_json(DEMO)
        b['magnetics'] = {'quick_calibrated': True}
        p['binding'] = b
        self.assertTrue(pm.quick_calibration(p)[0])


class IdTable(unittest.TestCase):
    def test_every_name_in_the_table_resolves_to_its_id(self):
        from vco_studio import cli
        with TemporaryDirectory() as tmp:
            out = Path(tmp) / 'ids.json'
            res, code = cli.dispatch(cli.build_parser().parse_args(['pdk', 'ids', '--out', str(out)]))
            self.assertEqual((code, res['status']), (0, 'written'))
            table = read_json(out)
        self.assertEqual(table, pdkreg.id_table())
        self.assertEqual(table['schema'], 'ic.pdk_ids.v1')
        self.assertEqual([r['id'] for r in table['pdks']], list(pdkreg.ids()))
        for row in table['pdks']:
            self.assertEqual(set(row), {'id', 'aliases', 'node_nm'})
            for name in [row['id']] + row['aliases']:
                self.assertEqual(pdkreg.canonical(name), row['id'], name)


class RuntimeProfile(unittest.TestCase):
    def test_profile_command_is_the_profile_the_export_loads(self):
        from vco_studio import cli
        from vco_studio.kernel.pdk import load_profile
        run = lambda *args: cli.dispatch(cli.build_parser().parse_args(['pdk', 'profile', *args]))
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / 'site-profile.json'
            source.write_text(json.dumps({'name': 'x', 'virtuoso': '/opt/virtuoso', 'runtime_root': '/old'}))
            with mock.patch.dict(os.environ, VCO_STUDIO_NATIVE_PROFILE=str(source)):
                self.assertEqual(run(), (load_profile(), 0))
                out = Path(tmp) / 'profile.json'
                res, code = run('--runtime-root', str(Path(tmp) / 'rt'), '--out', str(out))
            self.assertEqual((code, res['status']), (0, 'written'))
            self.assertEqual(load_profile(str(out)), {'name': 'x', 'virtuoso': '/opt/virtuoso',
                                                      'runtime_root': str((Path(tmp) / 'rt').resolve())})
            self.assertEqual(read_json(source)['runtime_root'], '/old')


class Onboard(unittest.TestCase):
    def test_merge_keeps_engineered_fields(self):
        base = read_json(DEMO)
        live = {'workspace': '/elsewhere/ws', 'cds_lib': '/elsewhere/ws/cds.lib',
                'roles': {'nmos': {'library': 'newlib', 'cell': 'n_rf', 'view': 'symbol', 'model': 'n_rf',
                                   'netlist_parameter_map': {'l': 'l', 'w': 'w', 'nf': 'nf', 'm': 'm'}}}}
        merged, rows = pdkreg.merge(base, live)
        self.assertEqual(merged['roles']['nmos']['cell'], 'n_rf')
        for k in ('vdd_design', 'vdd_nominal', 'magnetics'):
            self.assertEqual(merged[k], base[k], k)
        self.assertEqual(merged['roles']['nmos']['limits'], base['roles']['nmos']['limits'])
        paths = {r['path'] for r in rows}
        self.assertIn('roles.nmos.cell', paths)
        self.assertIn('workspace', paths)

    def test_onboard_from_registered_binding(self):
        with TemporaryDirectory() as tmp:
            out = Path(tmp) / 'copy.json'
            res = pdkreg.onboard(out, base='demo_a', pdk_id='democopy', aliases=['demo copy'])
            self.assertTrue(res['written'])
            b = read_json(out)
            self.assertEqual(b['pdk']['id'], 'democopy')
            from vco_studio.kernel.identities import portable_view
            strip = lambda v: {k: x for k, x in v.items() if k not in ('pdk', 'name')}
            self.assertEqual(strip(portable_view(b)), strip(portable_view(read_json(DEMO))))
            with self.assertRaises(FileExistsError):
                pdkreg.onboard(out, base='demo_a')


if __name__ == '__main__':
    unittest.main()
