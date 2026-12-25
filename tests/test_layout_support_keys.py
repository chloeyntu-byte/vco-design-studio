"""Layout-support project keys (docs/SCHEMATIC.md "Layout-support project keys"): capacitor_unit.scale_axis /
main_only / aux_nh, aux_capacitor_unit and layout.gm_src_decap. Absent (the default) they change nothing; set, they
shape the MOM bank units and add the CGMSRC decap that the column layouts of the external layout tool expect.

The MOM device and its rules are synthetic (demo_mom on the fictional demo binding); no real PDK is read."""
import fixture_env  # noqa: F401 - shipped demo binding, no user site
import copy
import unittest

from vco_studio.kernel import catalog, fabrication, generator
from vco_studio.kernel.common import ROOT, read_json


def mom_binding(hi=400):
    binding = read_json(ROOT / 'data/pdk_bindings/demo_a.json')
    params = {n: n for n in ('nv', 'nh', 'w', 's', 'stm', 'spm', 'm', 'mismatchflag')}
    binding['roles']['cap_mom'] = dict(binding['roles']['cap'], cell='demo_mom', model='demo_mom',
                                      parameter_map=params, netlist_parameter_map=params, limits={})
    binding['fabrication'] = {'mom': {'role': 'cap_mom', 'model': 'demo_mom', 'w': 1e-6, 's': 1e-6,
                                      'stm': 1, 'spm': 2, 'n_range': [2, hi], 'bank_unit_nh': 6},
                              'fixed_cap': {'models': {'3': {'a': 0, 'b': 2, 'c': 0, 'd': 0}}},
                              'decap_default': {'count': 0}}
    return binding


def project(family, variant, style='replicate_mcap', hi=400, **extra):
    p = catalog.default_project(family, variant, mom_binding(hi))
    p['bank_style'] = style
    p['fabrication'] = {'fixed_caps': 'ideal', 'snap_grid': False}
    p['overrides'] = {'CT_R3U_%s/%s' % (reg, c): {'mimflag': 3} for reg in p['registers'] for c in ('C2', 'C3')}
    p.update(copy.deepcopy(extra))
    for key in ('capacitor_unit', 'aux_capacitor_unit'):
        if key in p:
            p[key].setdefault('tol', 0.2)     # the synthetic MOM has a coarse finger grid
    return p


def graph(*args, **kw):
    return generator.make_graph(project(*args, **kw))[0]


def caps(g, reg):
    return [c for c in g['fabrication']['bank_caps']['caps'] if c['register'] == reg]


class CapacitorUnitKeys(unittest.TestCase):
    def test_parse_new_keys(self):
        cu = lambda raw: fabrication.capacitor_unit({'capacitor_unit': raw})
        self.assertEqual(cu({'nh': 8, 'scale_axis': 'nv', 'main_only': True}),
                         {'tol': fabrication.UNIT_TOL_DEFAULT, 'nh': 8, 'scale_axis': 'nv', 'main_only': True})
        self.assertEqual(cu({'nh': 8, 'aux_nh': 12})['aux_nh'], 12)
        for bad in ({'nh': 8, 'scale_axis': 'x'}, {'nh': 8, 'main_only': 1}, {'nh': 8, 'aux_nh': 5},
                    {'nh': 8, 'aux_nh': 0}, {'nh': 8, 'aux_nh': True}, {'nh': 8, 'aux_nh': 4, 'main_only': True},
                    {'nh': 8, 'other': 1}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                cu(bad)

    def test_default_values_generate_the_same_graph(self):
        for fam, var in (('class_b', 'nmos'), ('du', 'autotracking'), ('lim', 'inverse_f')):
            for style in ('replicate_mcap', 'scaled'):
                with self.subTest(fam=fam, style=style):
                    base = graph(fam, var, style)
                    self.assertEqual(graph(fam, var, style, layout={'gm_src_decap': False}), base)
                    self.assertNotIn('gm_src_decap', base['fabrication'])
                    self.assertFalse(any(i['name'] == 'CGMSRC' for i in base['instances']))
                    # an explicit default value builds the same devices (the unit record echoes the request)
                    unit = graph(fam, var, style, capacitor_unit={'nh': 4})['fabrication']['bank_caps']['caps']
                    for extra in ({'scale_axis': 'nh'}, {'main_only': False}):
                        g = graph(fam, var, style, capacitor_unit=dict(extra, nh=4))
                        self.assertEqual(g['fabrication']['bank_caps']['caps'], unit, extra)

    def test_main_only_keeps_aux_on_the_default_rule(self):
        base = graph('lim', 'inverse_f')
        g = graph('lim', 'inverse_f', capacitor_unit={'nh': 10, 'main_only': True})
        self.assertEqual(caps(g, 'aux'), caps(base, 'aux'))
        self.assertEqual({c['nh'] for c in caps(g, 'main')}, {10})
        self.assertEqual({u['register'] for u in g['fabrication']['bank_caps']['unit']}, {'main'})
        both = graph('lim', 'inverse_f', capacitor_unit={'nh': 10})
        self.assertEqual({c['nh'] for c in caps(both, 'aux')}, {10})

    def test_aux_nh_and_aux_capacitor_unit(self):
        g = graph('lim', 'inverse_f', capacitor_unit={'nh': 10, 'aux_nh': 14})
        self.assertEqual({c['nh'] for c in caps(g, 'main')}, {10})
        self.assertEqual({c['nh'] for c in caps(g, 'aux')}, {14})
        g = graph('lim', 'inverse_f', aux_capacitor_unit={'nh': 12})
        self.assertEqual(caps(g, 'main'), caps(graph('lim', 'inverse_f'), 'main'))
        self.assertEqual({c['nh'] for c in caps(g, 'aux')}, {12})
        self.assertEqual({u['register'] for u in g['fabrication']['bank_caps']['unit']}, {'aux'})
        with self.assertRaisesRegex(ValueError, 'auxiliary bank'):
            graph('du', 'autotracking', aux_capacitor_unit={'nh': 12})
        with self.assertRaisesRegex(ValueError, 'conflicts'):
            graph('lim', 'inverse_f', capacitor_unit={'nh': 10, 'main_only': True}, aux_capacitor_unit={'nh': 12})

    def test_scale_axis_nv_grows_scaled_bits_along_nv(self):
        g = graph('class_b', 'nmos', 'scaled', capacitor_unit={'nh': 4, 'scale_axis': 'nv'})
        main = caps(g, 'main')
        self.assertEqual({c['nh'] for c in main}, {4})
        self.assertGreater(max(c['nv'] for c in main), min(c['nv'] for c in main))
        default = caps(graph('class_b', 'nmos', 'scaled', capacitor_unit={'nh': 4}), 'main')
        self.assertGreater(max(c['nh'] for c in default), 4)


class GmSourceDecap(unittest.TestCase):
    def test_adds_one_generated_mom(self):
        for fam, var in (('du', 'autotracking'), ('lim', 'inverse_f')):
            with self.subTest(fam=fam):
                g = graph(fam, var, layout={'gm_src_decap': True})
                inst = [i for i in g['instances'] if i['name'] == 'CGMSRC']
                self.assertEqual(len(inst), 1)
                self.assertTrue(inst[0]['generated'])
                self.assertEqual(inst[0]['nodes'], {'p': 'VDD', 'n': 'VSS', 'b': 'VSS'})
                self.assertEqual((inst[0]['parameters']['nv'], inst[0]['parameters']['nh']),
                                 fabrication.GM_SRC_DECAP_FOOTPRINT)
                rec = g['fabrication']['gm_src_decap']
                self.assertEqual((rec['name'], rec['role']), ('CGMSRC', 'GM_SRC_DECAP'))
                self.assertGreater(rec['total_c_f'], 0)
        g = graph('du', 'autotracking', layout={'gm_src_decap': {'nv': 20, 'nh': 40}})
        inst = next(i for i in g['instances'] if i['name'] == 'CGMSRC')
        self.assertEqual((inst['parameters']['nv'], inst['parameters']['nh']), (20, 40))

    def test_rejects(self):
        for kw, msg in ((dict(fam=('class_b', 'nmos'), layout={'gm_src_decap': True}), 'requires'),
                        (dict(fam=('du', 'autotracking'), layout={'gm_src_decap': {'nv': 20}}), 'exactly nv and nh'),
                        (dict(fam=('du', 'autotracking'), layout={'gm_src_decap': {'nv': 21, 'nh': 40}}), 'even'),
                        (dict(fam=('du', 'autotracking'), layout={'gm_src_decap': 'yes'}), 'must be true'),
                        (dict(fam=('du', 'autotracking'), hi=100, layout={'gm_src_decap': True}), 'range')):
            with self.subTest(msg=msg), self.assertRaisesRegex(ValueError, msg):
                fam = kw.pop('fam')
                graph(*fam, **kw)


if __name__ == '__main__':
    unittest.main()
