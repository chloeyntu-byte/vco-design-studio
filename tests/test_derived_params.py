"""Callback-derived CDF totals (pdkparams.DERIVED), cap count parameters as second sizing parameter, grid-aware
splits and verified CDF limits.

Every CDF below is synthetic: invented cells and fields in the form Virtuoso reports them (a MOS whose simInfo
netlists the total width from a callback field, a MIM whose netlisted multiplier is the callback total of m and the
array counts), so no real PDK is involved."""
import fixture_env  # noqa: F401 - test bindings, no user site
import copy
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vco_studio.kernel import array_scaling, bank_device, cdfprobe, pdk, pdkparams


def P(default, prompt=None, units=None, typ='string'):
    out = {'type': typ, 'default': default}
    if prompt:
        out['prompt'] = prompt
    if units:
        out['units'] = units
    return out


def total_width_mos():
    """Per-finger ``w``, callback total ``wt_sum`` netlisted as Spectre ``w``, fingers and multiplier through
    propMapping."""
    return {'pins': [{'name': n} for n in ('D', 'G', 'S', 'B')],
            'cdf': {'model': P('demo_sw'), 'l': P('60n', 'l (M)', 'lengthMetric'), 'w': P('200n', 'w (M)', 'lengthMetric'),
                    'wt_sum': P('200n', 'total_width(M)', 'lengthMetric'), 'fingers': P('1', 'Number of Fingers'),
                    'simM': P('1', 'Multiplier'), 'm': P('iPar("simM")', 'm')},
            'spectre': {'componentName': 'demo_sw', 'termOrder': ['D', 'G', 'S', 'B'],
                        'instParameters': ['l', 'w', 'm', 'nf'], 'propMapping': '(nil m simM nf fingers w wt_sum)'}}


def total_m_mim():
    """MIM: lt / wt plates, m, array counts and the callback total ``tot_m`` netlisted as ``mf``."""
    return {'pins': [{'name': n} for n in ('PLUS', 'MINUS', 'BULK')],
            'cdf': {'model': P('demo_mim'), 'lt': P('10u', 'Length_(M)', 'lengthMetric'),
                    'wt': P('10u', 'Width_(M)', 'lengthMetric'), 'aryX': P('1', 'ArrayX'), 'aryY': P('1', 'ArrayY'),
                    'm': P('1', 'Multiplier'), 'tot_m': P('1', 'Total_m'), 'mf': P('iPar("tot_m")', 'mf'),
                    'c': P('200f', 'Capacitance@0V(F)', 'capacitance')},
            'spectre': {'componentName': 'demo_mim', 'termOrder': ['PLUS', 'MINUS'],
                        'instParameters': ['lt', 'wt', 'mf'], 'propMapping': '(nil mf tot_m)'}}


def resolve(role, meta):
    sel = {role: {'library': 'demolib', 'cell': 'demo_' + role.split('@')[0]}}
    with mock.patch.object(pdk, 'inspect_masters', return_value={role: meta}), \
            mock.patch.object(pdk, 'load_profile', return_value={}), \
            mock.patch.object(cdfprobe, 'resolve_fields', return_value=None):
        return pdk.resolve_binding('/nonexistent', sel, model_includes=[])


class DerivedTotalTests(unittest.TestCase):
    def test_netlist_names_drop_shadowed_identity(self):
        names = pdkparams.netlist_names(total_width_mos())
        self.assertEqual(names['wt_sum'], 'w')
        self.assertNotIn('w', names)            # CDF w is not what the netlist carries as w
        self.assertEqual(names['fingers'], 'nf')

    def test_resolve_maps_per_finger_width_and_netlists_the_total(self):
        b = resolve('switch@array', total_width_mos())
        e = b['module_roles']['array']['switch']
        self.assertEqual(e['parameter_map']['w'], 'w')
        self.assertEqual(e['parameter_map']['total_w'], 'wt_sum')
        self.assertEqual((e['parameter_map']['nf'], e['parameter_map']['m']), ('fingers', 'simM'))
        self.assertNotIn('w', e['netlist_parameter_map'])
        self.assertEqual(e['netlist_parameter_map']['total_w'], 'w')
        self.assertEqual(e['derived_parameters']['total_w'], {'cdf': 'wt_sum', 'netlist': 'w', 'product': ['w', 'nf']})
        self.assertFalse([u for u in b['unresolved'] if 'mapping for w' in u['reason']], b['unresolved'])
        self.assertIn('w', e['seed_parameters'])
        # the netlist value is the total; the CDF write is the per-finger width (never the derived field)
        values = bank_device.netlist_parameters({'parameters': {'l': 6e-8, 'w': 2.6e-6, 'nf': 6, 'm': 1}}, e)
        self.assertAlmostEqual(values['total_w'], 15.6e-6)
        self.assertNotIn('w', values)
        writes = cdfprobe.request('nmos', e, {'l': 6e-8, 'w': 2.6e-6, 'nf': 6, 'm': 1}).parameters
        self.assertEqual(dict(writes), {'l': '60n', 'w': '2.6u', 'fingers': '6', 'simM': '1'})
        self.assertTrue(pdkparams.netlisted(e, 'w'))

    def test_mim_total_multiplier_is_derived_and_counts_are_second_choices(self):
        b = resolve('cap', total_m_mim())
        e = b['roles']['cap']
        self.assertEqual(e['parameter_map']['m'], 'm')
        self.assertEqual(e['parameter_map']['mf'], 'tot_m')
        self.assertEqual((e['parameter_map']['nx'], e['parameter_map']['ny']), ('aryX', 'aryY'))
        self.assertEqual(e['derived_parameters']['mf']['product'], ['m', 'nx', 'ny'])
        self.assertNotIn('mf', e['seed_parameters'])          # the total is never written (no double counting)
        values = bank_device.netlist_parameters({'parameters': {'l': 1e-5, 'w': 1e-5, 'm': 3, 'nx': 2}}, e)
        self.assertEqual(values['mf'], 6)
        self.assertNotIn('m', values)
        inst = {'name': 'C0', 'role': 'cap', 'parameters': {'l': 1.2e-5, 'w': 1e-5, 'm': 1}}
        choices = array_scaling.device_options(inst, b, 'cap', 'array')
        self.assertIn('m', choices)
        self.assertIn('nx', choices)
        self.assertIn('m', array_scaling.second_choices(choices, 'l'))

    def test_repair_old_binding(self):
        b = resolve('switch@array', total_width_mos())
        e = b['module_roles']['array']['switch']
        old = copy.deepcopy(b)
        oe = old['module_roles']['array']['switch']
        oe.pop('derived_parameters')
        oe['parameter_map']['w'] = 'wt_sum'
        oe['parameter_map'].pop('total_w')
        oe['netlist_parameter_map'] = dict({k: v for k, v in oe['netlist_parameter_map'].items() if k != 'total_w'}, w='w')
        fixed = pdkparams.repair_derived(old)
        fe = fixed['module_roles']['array']['switch']
        self.assertEqual((fe['parameter_map'], fe['netlist_parameter_map'], fe['derived_parameters']),
                         (e['parameter_map'], e['netlist_parameter_map'], e['derived_parameters']))
        self.assertIs(pdkparams.repair_derived(fixed), fixed)
        # a user who confirmed w -> the total field keeps it
        oe['parameter_confirmed'] = {'w': True}
        self.assertIs(pdkparams.repair_derived(old), old)


def row(role, params, errors=()):
    """A probe readback row: {field: (requested, actual)}."""
    return {'role': role, 'callback_errors': list(errors), 'fields': {},
            'parameters': {k: {'requested': r, 'actual': a} for k, (r, a) in params.items()}}


class ProbeLimitTests(unittest.TestCase):
    def test_total_width_is_dependent_and_never_a_limit(self):
        # the per-finger width was written to the total field: its read value follows the fingers
        base = row('nmos', {'fingers': ('6', '6'), 'wt_sum': ('2.6e-06', '1.2u')})
        variants = [(row('nmos', {'fingers': ('12', '12'), 'wt_sum': ('2.6e-06', '2.4u')}), 'fingers'),
                    (row('nmos', {'fingers': ('3', '3'), 'wt_sum': ('2.6e-06', '600n')}), 'fingers'),
                    (row('nmos', {'fingers': ('6', '6'), 'wt_sum': ('5.2e-06', '1.2u')}), 'wt_sum'),
                    (row('nmos', {'fingers': ('6', '6'), 'wt_sum': ('1.3e-06', '1.2u')}), 'wt_sum')]
        self.assertEqual(cdfprobe.dependent_fields(base, variants), {'wt_sum': ['fingers']})
        self.assertNotIn('wt_sum', cdfprobe.observed_limits(base, variants, {'fingers', 'wt_sum'}))

    def test_length_raised_to_width_is_a_tie_not_a_minimum(self):
        # the request asked lt=10u with wt=48u; the callback raised lt to wt (lt >= wt)
        base = row('cap', {'lt': ('1e-05', '48.0u'), 'wt': ('4.8e-05', '48.0u')})
        variants = [(row('cap', {'lt': ('2e-05', '48.0u'), 'wt': ('4.8e-05', '48.0u')}), 'lt'),
                    (row('cap', {'lt': ('5e-06', '48.0u'), 'wt': ('4.8e-05', '48.0u')}), 'lt'),
                    (row('cap', {'lt': ('1e-05', '96.0u'), 'wt': ('9.6e-05', '96.0u')}), 'wt')]
        self.assertEqual(cdfprobe.observed_limits(base, variants, {'lt', 'wt'}), {})
        req = cdfprobe.Request('cap', 'demolib', 'demo_mim', 'symbol', ())
        result = {'limits': {}, 'dependent': cdfprobe.dependent_fields(base, variants),
                  'accepted': cdfprobe.accepted_values([base] + [v for v, _ in variants])}
        learned = cdfprobe.merge_limits({}, {req: result})
        self.assertEqual(learned['demolib/demo_mim/symbol']['_ties'], {'lt': ['wt']})
        # the plate order follows the tie: the larger side becomes the length, same area
        b = {'roles': {'cap': {'library': 'demolib', 'cell': 'demo_mim', 'parameter_map': {'l': 'lt', 'w': 'wt'}}},
             'cdf_limits': learned}
        inst = {'role': 'cap', 'parameters': {'l': 1e-5, 'w': 4.8e-5}}
        array_scaling.order_plates(inst, b)
        self.assertEqual(inst['parameters'], {'l': 4.8e-5, 'w': 1e-5})

    def test_contradicted_bounds_are_not_kept(self):
        req = cdfprobe.Request('nmos', 'demolib', 'demo_sw', 'symbol', ())
        stored = {'cdf_limits': {'demolib/demo_sw/symbol': {'wt_sum': {'min': 1.28e-5, 'max': 8e-7},
                                                            'l': {'min': 1.8e-7}}}}
        result = {'limits': {}, 'accepted': {'l': [1.8e-7, 3.6e-7]}, 'dependent': {}}
        self.assertEqual(cdfprobe.merge_limits(stored, {req: result}),
                         {'demolib/demo_sw/symbol': {'l': {'min': 1.8e-7}}})
        result = {'limits': {'l': {'min': 3.6e-7}}, 'accepted': {'l': [1.8e-7]}, 'dependent': {}}
        self.assertEqual(cdfprobe.merge_limits({}, {req: result}), {})

    def test_even_finger_step_and_grid(self):
        base = row('nmos', {'fingers': ('17', '2'), 'w': ('3.8e-06', '3.8u')})
        variants = [(row('nmos', {'fingers': ('34', '20'), 'w': ('3.8e-06', '3.8u')}), 'fingers'),
                    (row('nmos', {'fingers': ('8.5', '8.5'), 'w': ('3.8e-06', '3.8u')}), 'fingers'),
                    (row('nmos', {'fingers': ('18', '18'), 'w': ('3.8e-06', '3.8u')}), 'fingers'),
                    (row('nmos', {'fingers': ('16', '16'), 'w': ('3.8e-06', '3.8u')}), 'fingers')]
        limits = cdfprobe.observed_limits(base, variants, {'fingers', 'w'})
        self.assertEqual(limits, {'fingers': {'step': 2}})
        self.assertEqual(list(cdfprobe._variation({'fingers': '17'}, {}, ['fingers'], {'fingers'})),
                         [{'fingers': '34'}, {'fingers': '8.5'}, {'fingers': '18'}, {'fingers': '16'}])
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'values.tsv'
            path.write_text('GRID\tdemolib\t0.005\nINSTANCE\tprobe\t0\tnmos\n')
            self.assertAlmostEqual(cdfprobe.read_grid(path)['demolib'], 5e-9)
            self.assertIn(('probe', '0'), cdfprobe.read_rows(path))

    def test_snapped_length_within_half_grid(self):
        device = {'library': 'demolib', 'cell': 'demo_mim', 'parameter_map': {'l': 'lt', 'm': 'm'}}
        b = {'cdf_limits': {'demolib/demo_mim/symbol': {'_grid': {'mfg': 5e-9}}}}
        self.assertTrue(cdfprobe.snapped(b, device, 'lt', {'requested': '2.666666666666667e-05', 'actual': '26.665u'}))
        self.assertFalse(cdfprobe.snapped(b, device, 'lt', {'requested': '2.6e-05', 'actual': '26.665u'}))
        self.assertFalse(cdfprobe.snapped(b, device, 'm', {'requested': '1.0', 'actual': '2'}))
        self.assertTrue(cdfprobe.snapped({}, device, 'lt', {'requested': '4.861111e-06', 'actual': '4.86u'}))


def mim_binding(limits=None):
    b = resolve('cap', total_m_mim())
    b['roles']['cap']['limits'] = limits or {}
    return b


class SecondParameterTests(unittest.TestCase):
    def test_split_lands_on_the_grid(self):
        # 80 um over a 30 um maximum: 3 x 26.667 um is exact but off any grid; 4 x 20 um is exact and on it
        self.assertEqual(array_scaling._split(8e-5, 'l', (None, 3e-5), 'm', 1, (None, None), True, False),
                         (2e-05, 4))
        value, count = array_scaling._split(1.6e-4, 'l', (None, 3e-5), 'm', 1, (None, None), True, False, grid=5e-9)
        self.assertEqual((round(value, 12), count), (2e-05, 8))
        self.assertTrue(array_scaling.on_grid(2e-5, 5e-9))
        self.assertFalse(array_scaling.on_grid(2.6666666e-5, 5e-9))

    def test_mim_msb_splits_into_m_with_exact_bits(self):
        b = mim_binding({'lt': [None, 3e-5]})
        inst = {'name': 'C3', 'role': 'cap', 'parameters': {'l': 1e-5, 'w': 1e-5, 'm': 1}}
        array_scaling.set_unit(inst, b, 'array', 'cap', array_scaling.Setting('l', 2e-5, 'm'), 8, 'CT_R3B3_main', 3)
        p = inst['parameters']
        self.assertAlmostEqual(p['l'] * p['m'], 1.6e-4)
        self.assertTrue(array_scaling.on_grid(p['l']))
        self.assertLessEqual(p['l'], 3e-5)
        # without a second parameter the bit is clamped to the PDK maximum: a warning names the bit, the limit and
        # the bit-weight error; generation continues
        b['roles']['cap']['parameter_map'].pop('nx')
        inst = {'name': 'C3', 'role': 'cap', 'parameters': {'l': 1e-5, 'w': 1e-5}}
        b2 = copy.deepcopy(b)
        b2['roles']['cap']['derived_parameters'] = {}
        b2['roles']['cap']['parameter_map'] = {'l': 'lt', 'w': 'wt'}
        b2['roles']['cap']['netlist_parameter_map'] = {'l': 'lt', 'w': 'wt'}
        array_scaling.set_unit(inst, b2, 'array', 'cap', array_scaling.Setting('l', 2e-5), 8, 'CT_R3B3_main', 3)
        self.assertAlmostEqual(inst['parameters']['l'], 3e-5)
        record = inst['provenance']['array_sizing']
        self.assertRegex(record['warning'], r'bit 3 lt=0.00016 is above the PDK maximum 3e-05 and no second '
                                            r'parameter is mapped; closest legal lt=3e-05, bit weight error -81.2 %')
        self.assertAlmostEqual(record['weight_error_rel'], 3e-5 / 1.6e-4 - 1)

    def test_switch_fingers_on_even_step_keep_total_width(self):
        b = resolve('switch@array', total_width_mos())
        e = b['module_roles']['array']['switch']
        b['roles']['nmos@array'] = e
        b['cdf_limits'] = {'demolib/demo_switch/symbol': {'fingers': {'max': 20, 'step': 2}}}
        inst = {'name': 'M0', 'role': 'nmos', 'binding_role': 'nmos@array',
                'parameters': {'l': 1.8e-7, 'w': 3.8e-6, 'nf': 17, 'm': 1}}
        setting = array_scaling.automatic_setting(inst, b, 'array', 'switch', ('nf',), 'm')
        self.assertEqual(setting.param, 'nf')
        array_scaling.set_unit(inst, b, 'array', 'switch', setting, 1, 'CT_R3B0_main', 0)
        p = inst['parameters']
        self.assertEqual(p['nf'] % 2, 0)
        self.assertLessEqual(p['nf'], 20)
        self.assertAlmostEqual(p['w'] * p['nf'] * p['m'], 3.8e-6 * 17, delta=1e-9 * p['nf'] * p['m'])
        self.assertTrue(array_scaling.on_grid(p['w']))
        self.assertIn('width_traded', inst['provenance']['array_sizing'])
        # over the finger maximum: 136 fingers -> an even finger count, multiplier m, the same total width
        inst = {'name': 'M0', 'role': 'nmos', 'binding_role': 'nmos@array',
                'parameters': {'l': 1.8e-7, 'w': 3.8e-6, 'nf': 17, 'm': 1}}
        array_scaling.set_unit(inst, b, 'array', 'switch', array_scaling.Setting('nf', 17, 'm'), 8, 'CT_R3B3_main', 3)
        p = inst['parameters']
        self.assertEqual(p['nf'] % 2, 0)
        self.assertLessEqual(p['nf'], 20)
        self.assertAlmostEqual(p['w'] * p['nf'] * p['m'] / (3.8e-6 * 136), 1, delta=1e-3)


class ResolveKeepsUserMappingTests(unittest.TestCase):
    def test_confirmed_edit_and_fin_rule_survive(self):
        from vco_studio.kernel import worklib
        fresh = resolve('switch@array', total_width_mos())['module_roles']['array']['switch']
        old = copy.deepcopy(fresh)
        old['parameter_map']['l'] = 'l_custom'
        old['parameter_confirmed'] = {'l': True}
        old['limits'] = {'fingers': [1, 20]}
        entry = copy.deepcopy(fresh)
        worklib.keep_user_mapping(entry, old)
        self.assertEqual(entry['parameter_map']['l'], 'l_custom')
        self.assertEqual(entry['limits'], {'fingers': [1, 20]})
        self.assertTrue(entry['parameter_confirmed']['l'])
        # a user who maps w to the total field keeps it (and the derived total is dropped)
        old['parameter_map']['w'] = 'wt_sum'
        old['netlist_parameter_map']['w'] = 'w'
        old['parameter_confirmed']['w'] = True
        entry = copy.deepcopy(fresh)
        worklib.keep_user_mapping(entry, old)
        self.assertEqual(entry['parameter_map']['w'], 'wt_sum')
        self.assertNotIn('derived_parameters', entry)

    def test_confirmed_direct_field_wins_over_the_derived_total(self):
        """Review repro: the user confirmed Spectre ``w`` as the direct per-finger field; a fresh resolve also
        derives total_w -> ``w``. One source per Spectre field: the confirmed mapping wins and the user is told."""
        from vco_studio.kernel import worklib
        fresh = resolve('switch@array', total_width_mos())
        old = copy.deepcopy(fresh)
        sw = old['module_roles']['array']['switch']
        sw['netlist_parameter_map']['w'] = 'w'
        sw['parameter_confirmed'] = {'w': True}
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(pdk, 'resolve_binding', return_value=copy.deepcopy(fresh)), \
                mock.patch.object(pdk, 'site_lock', return_value=None):
            live = worklib.resolve_devices({'cds_lib': str(Path(d) / 'cds.lib'), 'workspace': d}, old,
                                           {'switch@array': {}}, {})
        e = live['module_roles']['array']['switch']
        self.assertEqual(e['netlist_parameter_map']['w'], 'w')
        self.assertNotIn('total_w', e['netlist_parameter_map'])
        self.assertNotIn('derived_parameters', e)
        fields = list(e['netlist_parameter_map'].values())
        self.assertEqual(len(fields), len(set(fields)))
        self.assertTrue(any('Spectre field w' in m and 'user-confirmed' in m for m in live['mapping_conflicts']))
        values = bank_device.netlist_parameters({'parameters': {'l': 6e-8, 'w': 1.2e-6, 'nf': 2, 'm': 1}}, e)
        self.assertAlmostEqual(values['w'], 1.2e-6)               # not the 2.4 um total
        self.assertNotIn('total_w', values)
        # without a confirmation the derived total keeps the field
        entry = copy.deepcopy(fresh['module_roles']['array']['switch'])
        entry['netlist_parameter_map']['w'] = 'w'
        self.assertTrue(worklib.one_source_per_field(entry))
        self.assertEqual(entry['netlist_parameter_map']['total_w'], 'w')
        self.assertNotIn('w', entry['netlist_parameter_map'])

    def test_resolve_devices_applies_override_file_and_edits(self):
        from vco_studio.kernel import worklib
        fresh = resolve('switch@array', total_width_mos())
        old = copy.deepcopy(fresh)
        old['module_roles']['array']['switch']['parameter_map']['l'] = 'l_custom'
        old['module_roles']['array']['switch']['parameter_confirmed'] = {'l': True}
        old['module_roles']['aux_array'] = {'cap': {'library': 'demolib', 'cell': 'aux_cap', 'model': 'x'}}
        with tempfile.TemporaryDirectory() as d:
            over = copy.deepcopy(fresh)
            over['module_roles']['array']['switch']['parameter_map']['nf'] = 'nf_custom'
            pdkparams.save_override(d, 'demo_pdk', over, roles=['switch@array'])
            with mock.patch.object(pdk, 'resolve_binding', return_value=copy.deepcopy(fresh)), \
                    mock.patch.object(pdk, 'site_lock', return_value=None):
                live = worklib.resolve_devices({'cds_lib': str(Path(d) / 'cds.lib'), 'workspace': d}, old,
                                               {'switch@array': {}}, {}, overrides=(d, 'demo_pdk'))
        e = live['module_roles']['array']['switch']
        self.assertEqual(e['parameter_map']['l'], 'l_custom')
        self.assertEqual(e['parameter_map']['nf'], 'nf_custom')
        self.assertIn('parameter_overrides', live)
        self.assertEqual(live['module_roles']['aux_array']['cap']['cell'], 'aux_cap')


if __name__ == '__main__':
    unittest.main()
