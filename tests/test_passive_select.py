"""Magnetic structure selection (docs/PASSIVE.md): Flux discovery, catalog -> form, class filtering, offline check,
identity (graph_hash / physical_identity unchanged), records, CLI and the Studio dialog. Flux is the fake library below
(no real Flux is needed); the structure is the bundled synthetic Class-B pack."""
import fixture_env  # noqa: F401 - test bindings, no user site
from fixture_env import needs_packs
import copy
import json
import os
import shutil
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from vco_studio.kernel import catalog, fluxlink, passive_select as ps


FAKE_FLUX = textwrap.dedent('''
    """Fake Flux for the DS tests: two structures per class, reason codes, offline check."""
    def _p(name, part, typ, default, **kw):
        return dict(name=name, label=name, part=part, type=typ, default=default, **kw)

    BODY_L = [_p('inner_diameter', 'body', 'float', 100, min=30, max=1000, step=0.1, unit='um'),
              _p('width', 'body', 'float', 8, min=0.1, max=100, step=0.1, unit='um'),
              _p('turns', 'body', 'int', 2, min=1, max=8, step=1),
              _p('leg_length', 'body', 'float', 45, min=5, max=500, step=0.1),
              _p('terminal_gap', 'body', 'float', 12, min=0.1, max=200, step=0.1),
              _p('center_tap', 'body', 'bool', False),
              _p('tap_lead', 'body', 'enum', 'auto', options=['auto', 'routed', 'none']),
              _p('pgs_enabled', 'pgs', 'bool', True), _p('pgs_width', 'pgs', 'float', 0.4, min=0.1, max=2),
              _p('ring_enabled', 'ring', 'bool', True), _p('ring_width', 'ring', 'float', 5, min=0.1, max=100)]
    BODY_T = [_p('inner_diameter', 'body', 'float', 70, min=30, max=1000),
              _p('primary_turns', 'body', 'int', 2, min=1, max=8), _p('secondary_turns', 'body', 'int', 2, min=1, max=8),
              _p('leg_placement', 'body', 'enum', 'opposite', options=['opposite', 'same_side_nested']),
              _p('leg_pair_gap', 'body', 'float', 30, min=0.1, max=200, applies={'leg_placement': ['same_side_paired']}),
              _p('leg_length', 'body', 'float', 45, min=5, max=500),
              _p('primary_center_tap', 'body', 'bool', False), _p('secondary_center_tap', 'body', 'bool', False),
              _p('pgs_enabled', 'pgs', 'bool', True), _p('ring_enabled', 'ring', 'bool', True)]
    IDS = {'spiral_l': ('inductor', BODY_L, 'inductor_spiral'), 'sym_l': ('inductor', BODY_L, 'inductor_symmetric'),
           'flat_t': ('transformer', BODY_T, 'transformer_coplanar'), 'stack_t': ('transformer', BODY_T, 'transformer_stacked')}

    def catalog():
        return {'schema': 'flux.catalog.v1', 'reason_codes': {'opposite_requires_equal_turns': 'Opposite legs need equal turns.'},
                'structures': [dict(id=k, title=k, parameters=v[1], combinations=[]) for k, v in IDS.items()]}

    def passive_registry():
        lay_l = [dict(id='same_side', ports={'P': ['bottom', -1], 'N': ['bottom', 1]}, when=[], set={})]
        lay_t = [dict(id='opposite', ports={'P1': ['bottom', 1], 'P2': ['bottom', -1], 'S1': ['top', -1], 'S2': ['top', 1]},
                      when=[], set={'leg_placement': 'opposite'})]
        return {'schema': 'flux.passive.registry.v1',
                'classes': {'inductor': {'ports': ['P', 'N', 'CT']}, 'transformer': {'ports': ['P1', 'P2', 'S1', 'S2']}},
                'shared': {'pgs': {'enabled': 'pgs_enabled', 'width': 'pgs_width'},
                           'ring': {'enabled': 'ring_enabled', 'width': 'ring_width'}},
                'structures': [dict(id=k, **{'class': v[0]}, symbol_shape=v[2], leg_fields=['terminal_gap', 'leg_length'],
                                    ports=({'CT': {'switch': 'center_tap'}} if v[0] == 'inductor' else
                                           {'PCT': {'switch': 'primary_center_tap'}, 'SCT': {'switch': 'secondary_center_tap'}}),
                                    port_layouts=lay_l if v[0] == 'inductor' else lay_t,
                                    model_pack={'status': 'available' if k in ('sym_l', 'flat_t') else 'planned'})
                               for k, v in IDS.items()]}

    def check(design, technology=None):
        p = design.get('parameters') or {}
        errors = []
        if p.get('leg_placement') == 'opposite' and p.get('primary_turns') != p.get('secondary_turns'):
            errors.append({'part': 'body', 'code': 'opposite_requires_equal_turns', 'message': 'unequal turns',
                           'fields': ['leg_placement', 'primary_turns', 'secondary_turns']})
        if design.get('model') not in IDS:
            errors.append({'part': 'design', 'code': 'unknown_model', 'message': 'unknown', 'fields': []})
        return {'ok': not errors, 'errors': errors, 'warnings': []}
''')


def _fake(folder):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'flux_api.py').write_text(FAKE_FLUX)
    return folder


def _no_site():
    return mock.patch.object(fluxlink, '_site_entry', lambda: None)


def _display():
    if not os.environ.get('DISPLAY'):
        return False
    try:
        import tkinter as tk
        r = tk.Tk()
        r.destroy()
        return True
    except Exception:  # noqa: BLE001 - no usable display
        return False


class Discovery(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='fluxlink-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.ds = self.tmp / 'install' / 'vco-design-studio'
        self.ds.mkdir(parents=True)
        fluxlink.reset_cache()
        self.addCleanup(fluxlink.reset_cache)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('VCO_FLUX_PATH', None)

    def test_order_inside_next_to_sibling_env_disabled(self):
        with _no_site():
            self.assertIsNone(fluxlink.discover(self.ds)['path'])
            _fake(self.tmp / 'install' / 'transformer_generator')
            _fake(self.tmp / 'install' / 'zz_other')
            got = fluxlink.discover(self.ds)
            self.assertEqual((got['source'], Path(got['path']).name), ('sibling folder', 'transformer_generator'))
            self.assertEqual(len(got['ambiguous']), 2)
            _fake(self.tmp / 'install' / 'flux')
            self.assertEqual(fluxlink.discover(self.ds)['source'], '<DS root>/../flux')
            _fake(self.ds / 'flux')
            self.assertEqual(fluxlink.discover(self.ds)['source'], '<DS root>/flux')
            os.environ['VCO_FLUX_PATH'] = str(self.tmp / 'install' / 'zz_other')
            got = fluxlink.discover(self.ds)
            self.assertEqual((got['source'], Path(got['path']).name), ('env VCO_FLUX_PATH', 'zz_other'))
            os.environ['VCO_FLUX_PATH'] = ''
            self.assertEqual(fluxlink.discover(self.ds)['source'], 'disabled')
        with mock.patch.object(fluxlink, '_site_entry', lambda: str(self.tmp / 'install' / 'transformer_generator')):
            os.environ.pop('VCO_FLUX_PATH')
            self.assertEqual(fluxlink.discover(self.ds)['source'], 'site tools.flux')

    def test_status_without_flux(self):
        os.environ['VCO_FLUX_PATH'] = ''
        st = fluxlink.status()
        self.assertFalse(st['ok'])
        self.assertIn(fluxlink.NOT_FOUND, st['message'])
        with self.assertRaises(fluxlink.FluxUnavailable):
            fluxlink.library()

    def test_library_registry_form_classes_check(self):
        flux = _fake(self.tmp / 'flux')
        lib = fluxlink.library(flux)
        self.assertIs(fluxlink.library(flux), lib)                          # cached per revision stamp
        self.assertEqual(lib.structures('inductor'), ['spiral_l', 'sym_l'])
        self.assertEqual(lib.structures('transformer'), ['flat_t', 'stack_t'])
        self.assertEqual(lib.default_structure('inductor'), 'sym_l')
        self.assertEqual(lib.structure_class('stack_t'), 'transformer')
        prov = lib.provenance()
        self.assertEqual(prov['catalog_sha256'], fluxlink.catalog_sha(lib.catalog))
        self.assertTrue(prov['revision'].startswith('nogit-'))
        self.assertIsNone(lib.sketch({'model': 'spiral_l'}))
        form = ps.form(lib, 'spiral_l')
        self.assertEqual([r['name'] for r in form['legs']], ['leg_length', 'terminal_gap'])
        self.assertEqual([r['name'] for r in form['tap']], ['center_tap', 'tap_lead'])
        self.assertEqual([(r['store'], r['key']) for r in form['pgs']], [('pgs', 'enabled'), ('pgs', 'width')])
        t = ps.form(lib, 'flat_t')
        row = next(r for r in t['legs'] if r['name'] == 'leg_pair_gap')
        self.assertFalse(ps.applies(row, {'leg_placement': 'opposite'}))
        self.assertTrue(ps.applies(row, {'leg_placement': 'same_side_paired'}))
        bad = lib.check({'model': 'flat_t', 'parameters': {'leg_placement': 'opposite', 'primary_turns': 1,
                                                            'secondary_turns': 2}})
        self.assertEqual([e['code'] for e in bad['errors']], ['opposite_requires_equal_turns'])


class Selection(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='psel-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        fluxlink.reset_cache()
        self.lib = fluxlink.library(_fake(self.tmp / 'flux'))

    def test_magnets_and_classes_from_the_graph(self):
        for variant in ('nmos', 'tail'):
            got = ps.magnets('class_b', variant)
            self.assertEqual([(m['name'], m['class'], m['ports']) for m in got], [('L_TANK', 'inductor', ['P', 'N', 'CT'])])

    def test_stock_from_the_pack_recipe(self):
        st = ps.stock('class_b', 'nmos', 'L_TANK', 'inductor', self.lib)
        self.assertEqual(st['structure'], 'differential_inductor')
        self.assertEqual(st['source'], 'schematic winding role')

    def test_normalize_class_and_structure_rules(self):
        p = catalog.default_project('class_b', 'nmos', 'demo_a')
        p['magnetics'] = {'L_TANK': {'structure': 'sym_l', 'params': {'turns': 3}}}
        self.assertEqual(ps.normalize(p, self.lib)['L_TANK']['class'], 'inductor')
        for bad in ({'L_TANK': {'structure': 'flat_t'}},                                      # wrong class
                    {'L_TANK': {'structure': 'sym_l', 'class': 'transformer'}},               # class is the graph's
                    {'L_XFMR': {'structure': 'stack_t'}},                                      # no such magnet
                    {'L_TANK': {'structure': 'sym_l', 'legs': {'layout': 'nowhere'}}}):        # unknown port layout
            with self.subTest(bad=bad), self.assertRaises(ps.SelectionError):
                ps.normalize(dict(p, magnetics=bad), self.lib)

    def test_old_geometry_is_ignored(self):
        p = catalog.default_project('class_b', 'nmos', 'demo_a')
        old = {'L_TANK': {'structure': 'sym_l', 'mode': 'exact', 'params': {'turns': 3, 'nope': 1},
                          'legs': {'layout': 'same_side', 'leg_length': 20}, 'pgs': {'enabled': False, 'width': 1},
                          'ring': {'enabled': True, 'extent': 1}, 'layers': {'coil': 'M9'}}}
        got = ps.normalize(dict(p, magnetics=old), self.lib)
        self.assertEqual(got['L_TANK'], {'class': 'inductor', 'structure': 'sym_l', 'legs': {'layout': 'same_side'},
                                         'pgs': {'enabled': False}, 'ring': {'enabled': True}})
        self.assertEqual(ps.geometry_dropped(old), ['L_TANK.layers.coil', 'L_TANK.legs.leg_length', 'L_TANK.mode',
                                                    'L_TANK.params.nope', 'L_TANK.params.turns', 'L_TANK.pgs.width',
                                                    'L_TANK.ring.extent'])
        self.assertEqual(ps.geometry_dropped(got), [])

    def test_taps_fixed_by_the_topology(self):
        pol = ps.tap_policy('class_b', 'nmos', 'L_TANK', self.lib)
        self.assertEqual((pol['CT']['on'], pol['CT']['net']), (True, 'VDD'))
        self.assertIn('CT on (to VDD)', ps.summary({}, 'class_b', 'nmos'))
        d = ps.flux_design('class_b', 'nmos', 'L_TANK', {'class': 'inductor', 'structure': 'spiral_l'}, self.lib)
        self.assertIs(d['parameters']['center_tap'], True)
        p = catalog.default_project('class_b', 'nmos', 'demo_a')
        # a tap switch is no selection field (an old project's value is ignored): the topology keeps the tap
        got = ps.normalize(dict(p, magnetics={'L_TANK': {'structure': 'spiral_l', 'params': {'center_tap': False}}}), self.lib)
        self.assertIs(ps.flux_design('class_b', 'nmos', 'L_TANK', got['L_TANK'], self.lib)['parameters']['center_tap'], True)
        nocap = copy.copy(self.lib)
        nocap._registry = dict(self.lib._registry, spiral_l=dict(self.lib._registry['spiral_l'], ports={}))
        self.assertIn('cannot give the centre tap CT', ps.tap_problem(nocap, 'spiral_l', pol))
        with self.assertRaises(ps.SelectionError):
            ps.normalize(dict(p, magnetics={'L_TANK': {'structure': 'spiral_l'}}), nocap)

    def test_values_validated(self):
        p = catalog.default_project('class_b', 'nmos', 'demo_a')
        for bad in ({'L_TANK': {'structure': 'spiral_l', 'pgs': {'enabled': 'hello'}}},         # bool
                    {'L_TANK': {'structure': 'spiral_l', 'ring': {'enabled': 2}}}):
            with self.subTest(bad=bad), self.assertRaises(ps.SelectionError):
                ps.normalize(dict(p, magnetics=bad), self.lib)
        ok = ps.normalize(dict(p, magnetics={'L_TANK': {'structure': 'spiral_l', 'params': {'width': '9.5'},
                                                        'legs': {'center_tap': True}}}), self.lib)
        self.assertNotIn('params', ok['L_TANK'])

    def test_check_reasons(self):
        sel = {'L_TANK': {'class': 'inductor', 'structure': 'sym_l', 'params': {'turns': 2}}}
        res = ps.check('class_b', 'nmos', sel, self.lib)['L_TANK']
        self.assertTrue(res['ok'], res)

    def test_digest_records_and_specs(self):
        p = catalog.default_project('class_b', 'nmos', 'demo_a')
        self.assertIsNone(ps.record(p, self.lib))
        p['magnetics'] = {'L_TANK': {'structure': 'sym_l', 'pgs': {'enabled': False}, 'legs': {'layout': 'same_side'}}}
        rec = ps.record(p, self.lib)
        self.assertEqual(rec['switched'], ['L_TANK'])
        self.assertEqual(rec['digest'], ps.digest(copy.deepcopy(rec['magnets'])))
        self.assertEqual(rec['flux']['catalog_sha256'], self.lib.catalog_sha256)
        specs = ps.switch_specs(p, self.lib)
        self.assertEqual(specs['L_TANK']['structure'], 'sym_l')
        self.assertNotIn('overrides', specs['L_TANK'])          # no sizes: the layout set of same_side is empty
        self.assertEqual(specs['L_TANK']['layout_pref'], 'same_side')
        other = dict(p, magnetics={'L_TANK': {'structure': 'sym_l', 'pgs': {'enabled': True}}})
        self.assertNotEqual(ps.record(other, self.lib)['digest'], rec['digest'])

    def test_handoff_package_has_no_geometry(self):
        from vco_studio.kernel import passive_em as pe
        p = catalog.default_project('class_b', 'nmos', 'demo_a')
        p['magnetics'] = {'L_TANK': {'structure': 'spiral_l', 'mode': 'exact', 'params': {'turns': 3, 'width': 4},
                                     'pgs': {'enabled': False, 'width': 1.0}}}
        path = self.tmp / 'p.json'
        path.write_text(json.dumps(p))
        out, package, sel = pe.handoff(p, path, 'L_TANK', self.lib)
        self.assertEqual(package['schema'], 'ds.flux_handoff.v1')
        d, h = package['design'], package['ds_handoff']
        self.assertEqual(d['model'], 'spiral_l')
        self.assertEqual(d['parameters'], {'pgs_enabled': False, 'ring_enabled': True, 'center_tap': True})
        self.assertTrue(d['cell'].startswith('L_TANK_') and d['library'])
        self.assertEqual((h['structure'], h['pgs'], h['ring'], h['taps']), ('spiral_l', {'enabled': False},
                                                                           {'enabled': True}, {'CT': True}))
        self.assertEqual(h['legs']['layout'], 'same_side')
        self.assertEqual(h['legs']['ports'], {'P': ['bottom', -1], 'N': ['bottom', 1]})
        self.assertEqual(h['expected_ports']['roles'], ['P', 'N', 'CT'])
        self.assertEqual(h['expected_ports']['pins'], ['L1', 'L2', 'CTAP'])
        self.assertEqual(h['geometry'], 'none')          # Flux reads 'none' as a hand-off without geometry
        self.assertGreater(h['em_hint']['f_max_hz'], h['em_hint']['f0_hz'])
        text = json.dumps(package)
        for key in ('turns', 'width', 'inner_diameter', 'leg_length', 'realized_design_sha256', 'layers'):
            self.assertNotIn('"%s"' % key, text)
        self.assertEqual(json.loads(out.read_text()), package)
        rec = p['simulation']['passive_model']['magnets']['L_TANK']['handoff']
        self.assertEqual(rec['structure'], 'spiral_l')
        self.assertTrue(any('set the size' in line for line in pe.instructions(out, package)))

    def test_set_items(self):
        p = catalog.default_project('class_b', 'nmos', 'demo_a')
        ps.set_item(p, 'magnetics.L_TANK.structure', 'sym_l')
        ps.set_item(p, 'magnetics.L_TANK.ring.enabled', False)
        self.assertEqual(p['magnetics'], {'L_TANK': {'structure': 'sym_l', 'ring': {'enabled': False}}})
        for key in ('magnetics.L_TANK.params.turns', 'magnetics.L_TANK.mode', 'magnetics.L_TANK.pgs.width',
                    'magnetics.L_TANK.legs.leg_length', 'magnetics.L_TANK.layers.coil'):
            with self.subTest(key=key), self.assertRaisesRegex(ps.SelectionError, 'set in Flux'):
                ps.set_item(p, key, 1)
        ps.set_item(p, 'magnetics.L_TANK', None)
        self.assertNotIn('magnetics', p)
        with self.assertRaises(ps.SelectionError):
            ps.set_item(p, 'magnetics.L_TANK.colour', 'red')

    def test_outline_and_layout_compatibility(self):
        from vco_studio.studio import ui_passive
        lay = self.lib.port_layouts('sym_l')[0]
        prims = ui_passive.outline(self.lib, 'sym_l', {'inner_diameter': 100, 'width': 8, 'turns': 2,
                                                       'pgs_enabled': True, 'ring_enabled': True}, lay)
        self.assertEqual(sorted(p['text'] for p in prims if p['kind'] == 'text'), ['N', 'P'])
        self.assertEqual(sum(p['kind'] == 'poly' for p in prims), 4)                     # 2 turns + PGS + ring
        # an empty extent is the edge of the winding + 10 for the PGS, + 30 for the ring
        reach = [max(p[1] for p in q['points']) for q in prims if q['kind'] == 'poly']
        given = ui_passive.outline(self.lib, 'sym_l', {'inner_diameter': 100, 'width': 8, 'turns': 2, 'pgs_enabled': True,
                                                       'ring_enabled': True, 'pgs_extent': reach[2], 'ring_extent': reach[3]}, lay)
        self.assertEqual(given, prims)
        self.assertAlmostEqual(reach[3] - reach[2], 20)
        self.assertAlmostEqual(reach[2] - (reach[1] + 4), 10)
        a = {'ports': {'P': ['bottom', 1], 'N': ['bottom', -1]}}
        b = {'ports': {'P': ['bottom', -1], 'N': ['bottom', 1]}}
        c = {'ports': {'P': ['top', -1], 'N': ['bottom', -1]}}
        self.assertEqual(ps.compatible(a, a), 'R0')
        self.assertEqual(ps.compatible(a, b), 'MY')
        self.assertIsNone(ps.compatible(a, c))


class Identity(unittest.TestCase):
    """The structure choice never enters graph_hash / physical_identity; the manifest records it."""

    def test_generate_with_and_without_selection(self):
        from vco_studio.kernel import generator
        tmp = Path(tempfile.mkdtemp(prefix='psel-gen-'))
        self.addCleanup(shutil.rmtree, tmp, True)
        lib = fluxlink.library(_fake(tmp / 'flux'))
        p = catalog.default_project('class_b', 'tail', 'demo_a')
        base = generator.generate(copy.deepcopy(p), tmp / 'a')
        self.assertNotIn('passive_selection', base)
        q = dict(copy.deepcopy(p), magnetics={'L_TANK': {'structure': 'spiral_l', 'params': {'turns': 3}}})
        with mock.patch.object(fluxlink, 'library', return_value=lib):
            sel = generator.generate(q, tmp / 'b')
        for key in ('graph_hash', 'physical_identity', 'binding_hash'):
            self.assertEqual(sel[key], base[key], key)
        self.assertEqual(sel['files']['circuit.scs'], base['files']['circuit.scs'])
        self.assertEqual(sel['passive_selection']['switched'], ['L_TANK'])
        saved = json.loads((tmp / 'b' / 'project.json').read_text())
        self.assertEqual(saved['magnetics']['L_TANK']['structure'], 'spiral_l')
        # without Flux the selection is recorded structurally (flux null), the hashes do not move
        with mock.patch.object(fluxlink, 'library', side_effect=fluxlink.FluxUnavailable('x')):
            nf = generator.generate(copy.deepcopy(q), tmp / 'c')
        self.assertIsNone(nf['passive_selection']['flux'])
        self.assertEqual(nf['graph_hash'], base['graph_hash'])
        # native export records the selection; the magnet cells keep their ideal model
        from vco_studio.kernel import native
        with mock.patch.object(fluxlink, 'library', return_value=lib):
            r = native.export_generated(tmp / 'b', {'library': 'L', 'cell': 'C', 'workspace': str(tmp)}, tmp / 'n')
        self.assertEqual(r['status'], 'prepared')
        self.assertEqual(r['passive_selection']['applied'], 'not_applied')
        self.assertTrue(any('selection without a layout' in x for x in r['limitations']))

    def test_split_and_no_layout_export_the_logical_hierarchy(self):
        from vco_studio.kernel import generator, native
        from vco_studio.kernel.hierarchy import mode_of
        self.assertEqual(mode_of({'hierarchy': 'split'}), 'split')
        self.assertEqual(mode_of({}), 'flat')
        with tempfile.TemporaryDirectory() as out:
            out = Path(out)
            generator.generate(catalog.default_project('class_b', 'cmos', 'demo_a'), out / 'design')
            result = native.export_generated(out / 'design', {'library': 'L', 'cell': 'C', 'workspace': str(out)},
                                             out / 'native', hierarchy='split', no_layout=True)
            self.assertEqual(result['status'], 'prepared')
            self.assertEqual(result['hierarchy_mode'], 'split')
            self.assertTrue({'C_ACTIVE', 'C_PASSIVE'} <= set(result['hierarchy'].values()))
            with self.assertRaisesRegex(ValueError, 'logical split'):
                native.export_generated(out / 'design', {'library': 'L', 'cell': 'C', 'workspace': str(out)},
                                        out / 'invalid', hierarchy='flat', no_layout=True)

    def test_cli_set_and_passive_commands(self):
        from vco_studio import cli
        tmp = Path(tempfile.mkdtemp(prefix='psel-cli-'))
        self.addCleanup(shutil.rmtree, tmp, True)
        lib = fluxlink.library(_fake(tmp / 'flux'))
        p = catalog.default_project('class_b', 'nmos', 'demo_a')
        with mock.patch.object(fluxlink, 'library', return_value=lib):
            out = cli._set_overrides(copy.deepcopy(p), ['magnetics.L_TANK.structure=spiral_l',
                                                        'magnetics.L_TANK.pgs.enabled=false'])
            self.assertEqual(out['magnetics'], {'L_TANK': {'class': 'inductor', 'structure': 'spiral_l',
                                                           'pgs': {'enabled': False}}})
            with self.assertRaises(cli.InvalidRequest):
                cli._set_overrides(copy.deepcopy(p), ['magnetics.L_TANK.structure=flat_t'])
            path = tmp / 'p.json'
            path.write_text(json.dumps(out))
            res, code = cli.dispatch(cli.build_parser().parse_args(['passive', 'check', str(path)]))
            self.assertEqual(code, 0)
            self.assertTrue(res['magnets']['L_TANK']['ok'])
            res, code = cli.dispatch(cli.build_parser().parse_args(['passive', 'show', '--project', str(path)]))
            self.assertEqual([m['selected'] for m in res['magnets']], ['spiral_l'])
            res, code = cli.dispatch(cli.build_parser().parse_args(['passive', 'list', '--class', 'transformer']))
            self.assertEqual([s['id'] for s in res['structures']], ['flat_t', 'stack_t'])


class RuleExpressions(unittest.TestCase):
    """DS evaluator of flux.rule_expr.v1 (Flux docs/FLUX_API.md "Rule expressions")."""

    def test_semantics(self):
        ev = ps.eval_rule
        self.assertTrue(ev(True, {}))
        self.assertTrue(ev({'all': []}, {}))
        self.assertFalse(ev({'any': []}, {}))
        self.assertTrue(ev({'param': 'a', 'eq': 2}, {'a': 2.0}))
        self.assertFalse(ev({'param': 'a', 'eq': 1}, {'a': True}))            # booleans are not numbers
        self.assertTrue(ev({'param': 'a', 'eq': None}, {'a': ''}))            # blank = null
        self.assertTrue(ev({'param': 'a', 'eq': 5}, {}, {'a': 5}))            # defaults fill
        self.assertFalse(ev({'param': 'a', 'lt': 3}, {'a': 'x'}))
        self.assertTrue(ev({'param': 'a', 'in': ['x', 'y']}, {'a': 'y'}))
        self.assertTrue(ev({'not': {'param': 'a', 'not_in': ['x']}}, {'a': 'x'}))
        parity = {'term': {'mod': [{'min': [{'param': 'p'}, {'param': 's'}]}, 2]}, 'eq': 1}
        self.assertTrue(ev(parity, {'p': 3, 's': 4}))
        self.assertFalse(ev(parity, {'p': 2, 's': 4}))
        self.assertTrue(ev({'term': {'abs': {'sub': [{'param': 'p'}, {'param': 's'}]}}, 'eq': 1}, {'p': 1, 's': 2}))
        self.assertTrue(ev({'term': {'mod': [{'param': 'p'}, 0]}, 'eq': None}, {'p': 3}))
        for bad in ({'param': 'a', 'eq': 1, 'ne': 2}, {'all': 1}, {'param': 'a', 'in': 1}, {'bogus': 1}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ev(bad, {'a': 1})





class TypedValues(unittest.TestCase):
    def test_normalize_values(self):
        nv = ps.normalize_value
        self.assertEqual((nv('2', 'int'), nv('2.0', 'int'), nv('8.5', 'float'), nv('2.5', 'int')), (2, 2, 8.5, 2.5))
        self.assertIsInstance(nv('2', 'int'), int)
        self.assertEqual((nv('x', 'int'), nv(True, 'int'), nv('2', 'enum'), nv('', 'float')), ('x', True, '2', None))
        self.assertTrue(ps.eval_rule({'param': 't', 'eq': 2}, {'t': '2'}, types={'t': 'int'}))
        self.assertFalse(ps.eval_rule({'param': 't', 'eq': 2}, {'t': '2'}))
        vals = ps.form_values({'primary_turns': 1, 'secondary_turns': None},
                              {'primary_turns': 2, 'secondary_turns': 2, 'spacing': 8})
        self.assertEqual((vals['primary_turns'], vals['secondary_turns'], vals['spacing']), (1, None, 8))


@unittest.skipUnless(_display(), 'needs a display (Tk)')
class Dialog(unittest.TestCase):
    """Passive structures dialog: header button opens a Toplevel; OK writes ``magnetics`` and marks the design changed."""

    def _app(self, tmp):
        import tkinter as tk
        from vco_studio.studio.ui import StudioApp
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        return root, StudioApp(root, runtime=tmp / 'runtime')

    def _open(self, name='class_b', variant='nmos'):
        """The dialog on a fake Flux whose inductors have a second port layout."""
        tmp = Path(tempfile.mkdtemp(prefix='psel-ui-'))
        self.addCleanup(shutil.rmtree, tmp, True)
        folder = _fake(tmp / 'flux')
        text = (folder / 'flux_api.py').read_text()
        one = "lay_l = [dict(id='same_side', ports={'P': ['bottom', -1], 'N': ['bottom', 1]}, when=[], set={})"
        self.assertIn(one, text)
        (folder / 'flux_api.py').write_text(text.replace(
            one, one + ", dict(id='wide', ports={'P': ['bottom', -1], 'N': ['bottom', 1]}, when=[], "
                       "set={'terminal_gap': 20})"))
        lib = fluxlink.library(folder)
        status = {'ok': True, 'message': 'fake', 'discovery': {'path': lib.path, 'source': 'test'}}
        for target, value in (('status', status), ('library', lib)):
            p = mock.patch.object(fluxlink, target, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        root, app = self._app(tmp)
        app.apply_project(catalog.default_project(name, variant, 'demo_a'))
        return app, app.open_passive().wait_loaded()

    def test_a_selected_port_layout_survives_a_reopened_dialog(self):
        app, d = self._open()
        d.tabs['L_TANK']['structure'].set('sym_l')
        d._structure_changed('L_TANK')
        d.tabs['L_TANK']['layout'].set('wide')
        d._layout_changed('L_TANK')
        d.ok()
        wanted = {'class': 'inductor', 'structure': 'sym_l', 'legs': {'layout': 'wide'}}
        self.assertEqual(app.collect_project()['magnetics']['L_TANK'], wanted)
        d = app.open_passive().wait_loaded()
        self.assertEqual(d.tabs['L_TANK']['layout'].get(), 'wide')
        self.assertEqual(d.working_project()['magnetics']['L_TANK'], wanted)          # what a hand-off sends
        d.ok()
        self.assertEqual(app.collect_project()['magnetics']['L_TANK'], wanted)
        d = app.open_passive().wait_loaded()
        d.tabs['L_TANK']['layout'].set('same_side')                                  # back to the default: no entry
        d.ok()
        self.assertEqual(app.collect_project()['magnetics']['L_TANK'], {'class': 'inductor', 'structure': 'sym_l'})

    def test_whole_passive_model_from_the_window(self):
        """The EM result of the whole Passive_TOP: chosen in the dialog, kept by the project, exclusive with magnet models."""
        from vco_studio.kernel import nport_presim
        app, d = self._open()
        with tempfile.TemporaryDirectory() as tmp:
            snp, interface = Path(tmp) / 'response.s7p', Path(tmp) / 'interface.json'
            snp.write_text('# HZ S RI R 50\n')
            interface.write_text(json.dumps({'schema': 'vco.interface.v1', 'top': {'cell': 'DEMO_DUT'},
                                             'passive': {'em': {'touchstone': 'response.s7p'}}}))
            with mock.patch.object(nport_presim, 'attach', return_value=(None, None)) as attach:
                self.assertTrue(d.choose_whole(str(interface)))
                self.assertEqual(attach.call_args[0][1]['touchstone'], str(snp.resolve()))
            with mock.patch.object(nport_presim, 'attach', side_effect=ValueError('other structure')), \
                    mock.patch('tkinter.messagebox.showerror') as box:
                self.assertIsNone(d.choose_whole(str(interface)))
                self.assertIn('other structure', box.call_args[0][1])
            d.ok()
            project = app.collect_project()
            self.assertEqual(sorted(project['simulation']['passive_nport']), ['interface', 'sha256', 'touchstone'])
            self.assertEqual(project['target_cell'], 'DEMO_DUT')
        d = app.open_passive().wait_loaded()
        self.assertIn('response.s7p', d.whole_text.get())
        d.clear_whole()
        d.ok()
        self.assertNotIn('passive_nport', app.collect_project()['simulation'])

    def test_hand_off_and_adopt_say_what_does_not_match(self):
        from vco_studio.kernel import passive_em
        app, d = self._open()
        d.tabs['L_TANK']['structure'].set('sym_l')
        d._structure_changed('L_TANK')
        d.apply()
        group = d.models['L_TANK']
        opened = {'started': True, 'command': ['flux'], 'log': 'x', 'message': 'Flux opened', 'pid': 1}
        with mock.patch.object(passive_em, 'open_flux', return_value=opened) as launch, \
                mock.patch.object(group, '_watch_flux'), mock.patch('tkinter.messagebox.showinfo') as info, \
                mock.patch('tkinter.messagebox.showwarning') as warning, \
                mock.patch('tkinter.messagebox.askyesno', return_value=False) as ask:
            bad = {'L_TANK': {'ok': False, 'errors': [{'code': 'x', 'message': 'pack is not installed'}], 'warnings': []}}
            with mock.patch.object(d, 'validate', return_value=bad):
                group.run_handoff()
            self.assertIn('pack is not installed', ask.call_args[0][1])
            launch.assert_not_called()
            group.run_handoff()
            launch.assert_called_once()
            self.assertNotIn('not in the project yet', info.call_args[0][1])
            d.tabs['L_TANK']['structure'].set('spiral_l')
            d._structure_changed('L_TANK')
            with mock.patch.object(passive_em, 'running_flux', return_value=[7]):
                group.run_handoff()
            self.assertIn('1 Flux window opened before is still open and keeps the earlier design', info.call_args[0][1])
            self.assertIn('not in the project yet', info.call_args[0][1])
            source = Path(d.lib.path) / 'c1-candidate.json'
            source.write_text(json.dumps({'design': {'model': 'sym_l', 'parameters': dict(
                d.values('L_TANK'), center_tap=False)}}))
            with mock.patch('vco_studio.studio.ui_passive_model.filedialog.askopenfilename', return_value=str(source)):
                group.run_adopt()
            self.assertIn('center_tap', warning.call_args[0][1])

    def test_dialog_with_fake_flux(self):
        tmp = Path(tempfile.mkdtemp(prefix='psel-ui-'))
        self.addCleanup(shutil.rmtree, tmp, True)
        lib = fluxlink.library(_fake(tmp / 'flux'))
        status = {'ok': True, 'message': 'fake', 'discovery': {'path': lib.path, 'source': 'test'}}
        with mock.patch.object(fluxlink, 'status', return_value=status), \
                mock.patch.object(fluxlink, 'library', return_value=lib):
            root, app = self._app(tmp)
            app.apply_project(catalog.default_project('class_b', 'nmos', 'demo_a'))
            rev = app.revision
            d = app.open_passive().wait_loaded()
            root.update()
            self.assertEqual(list(d.tabs), ['L_TANK'])
            t = d.tabs['L_TANK']
            self.assertEqual(tuple(t['structure_box']['values']), ('spiral_l', 'sym_l'))      # class filtered
            t['structure'].set('spiral_l')
            d._structure_changed('L_TANK')
            # no geometry in the dialog: only the PGS / ring switches, the port layout and the read-only taps / ports
            self.assertEqual(sorted(t['vars']), ['pgs_enabled', 'ring_enabled'])
            self.assertNotIn('mode', t)
            self.assertIn('P = L1', t['ports_text'].get())
            self.assertIn('CT = CTAP', t['ports_text'].get())
            t['vars']['pgs_enabled'].set(False)
            self.assertTrue(d.validate()['L_TANK']['ok'])
            self.assertIs(d.values('L_TANK')['center_tap'], True)                            # taps: topology
            d.ok()
            self.assertEqual(app.extra_project['magnetics']['L_TANK']['structure'], 'spiral_l')
            self.assertEqual(app.collect_project()['magnetics']['L_TANK'],
                             {'class': 'inductor', 'structure': 'spiral_l', 'pgs': {'enabled': False}})
            self.assertGreater(app.revision, rev)
            self.assertIn('spiral_l', app.passive_summary.get())
            d = app.open_passive().wait_loaded()
            self.assertEqual(d.tabs['L_TANK']['structure'].get(), 'spiral_l')
            d.reset('L_TANK')
            d.ok()
            self.assertNotIn('magnetics', app.collect_project())

    def test_old_project_geometry_is_ignored_with_one_log_line(self):
        tmp = Path(tempfile.mkdtemp(prefix='psel-ui-'))
        self.addCleanup(shutil.rmtree, tmp, True)
        root, app = self._app(tmp)
        p = catalog.default_project('class_b', 'nmos', 'demo_a')
        p['magnetics'] = {'L_TANK': {'structure': 'differential_inductor', 'mode': 'exact',
                                     'params': {'turns': 3}, 'pgs': {'enabled': False, 'width': 2}}}
        logs = []
        with mock.patch.object(app, '_log', lambda level, text: logs.append((level, text))):
            app.apply_project(p)
        lines = [t for _, t in logs if 'Ignored magnet geometry' in t]
        self.assertEqual(len(lines), 1)
        self.assertIn('L_TANK.params.turns', lines[0])
        self.assertEqual(app.collect_project()['magnetics']['L_TANK'],
                         {'structure': 'differential_inductor', 'pgs': {'enabled': False}})

    def test_dialog_without_flux(self):
        tmp = Path(tempfile.mkdtemp(prefix='psel-ui-'))
        self.addCleanup(shutil.rmtree, tmp, True)
        with mock.patch.dict(os.environ, {'VCO_FLUX_PATH': ''}):
            root, app = self._app(tmp)
            app.apply_project(catalog.default_project('class_b', 'nmos', 'demo_a'))
            d = app.open_passive().wait_loaded()
            root.update()
            self.assertIn(fluxlink.NOT_FOUND, d.status.get())
            self.assertIn('L_TANK=differential_inductor', d.status.get())
            self.assertEqual(str(d.ok_button.cget('state')), 'disabled')
            d.cancel()


if __name__ == '__main__':
    unittest.main()
