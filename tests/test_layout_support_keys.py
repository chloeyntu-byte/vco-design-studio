"""Layout-support project keys (docs/SCHEMATIC.md "Layout-support project keys"): capacitor_unit.scale_axis /
main_only / aux_nh, aux_capacitor_unit and layout.gm_src_decap. Absent (the default) they change nothing; set, they
shape the MOM bank units and add the CGMSRC decap that the column layouts of the external layout tool expect.

The MOM device and its rules are synthetic (demo_mom on the fictional demo binding); no real PDK is read."""
import fixture_env  # noqa: F401 - shipped demo binding, no user site
from fixture_env import needs_packs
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

    def test_requested_nh_whose_narrowest_device_is_within_the_tolerance(self):
        mom = {'w': 1e-7, 's': 1e-7, 'stm': 1, 'spm': 7, 'n_range': [6, 288]}
        per = fabrication._mom_cap(dict(mom, nv=6, nh=30), mom) * .95      # a little below the narrowest device
        g, rec = fabrication.mom_unit(per, mom, {'nh': 30, 'tol': .12, 'scale_axis': 'nv'})
        self.assertEqual((g['nv'], g['nh'], g['m']), (6, 30, 1.0))
        self.assertAlmostEqual(rec['error_rel'], 1 / .95 - 1)
        with self.assertRaises(ValueError):
            fabrication.mom_unit(per, mom, {'nh': 30, 'tol': .02})

    def test_scale_axis_nv_grows_scaled_bits_along_nv(self):
        g = graph('class_b', 'nmos', 'scaled', capacitor_unit={'nh': 4, 'scale_axis': 'nv'})
        main = caps(g, 'main')
        self.assertEqual({c['nh'] for c in main}, {4})
        self.assertGreater(max(c['nv'] for c in main), min(c['nv'] for c in main))
        default = caps(graph('class_b', 'nmos', 'scaled', capacitor_unit={'nh': 4}), 'main')
        self.assertGreater(max(c['nh'] for c in default), 4)


if __name__ == '__main__':
    unittest.main()
