"""Public binding and offline export checks for tuning array sizing."""

import fixture_env  # noqa: F401 - use the shipped binding, no user site
import math
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from synthetic_topology import use_two_banks
from vco_studio.kernel import array_scaling, catalog, cdfprobe, generator, ideal_passive, native, pdkparams
from vco_studio.kernel.common import ROOT, read_json, si_text


def fixture_binding():
    binding = read_json(ROOT / 'data/pdk_bindings/demo_a.json')
    binding.update(read_json(Path(__file__).parent / 'fixtures/demo_capacitance_binding.json'))
    return binding


def project(style='replicate_mcap', binding=None):
    p = catalog.default_project('class_b', 'nmos', binding, naming='v1')
    p.update(bank_style=style, registers={'main': {'bits': 3, 'value': 0}})
    return p


def bit_cell(graph, bit=0, reg='main'):
    names = array_scaling.bank_cells(graph, reg)
    return next(sub for sub in graph['subcircuits'] if sub['name'] == names[min(bit, len(names) - 1)])


def device(cell, role):
    return next(i for i in cell['instances'] if i['role'] == role)


class ArrayScalingTests(unittest.TestCase):
    def test_replicates_complete_units_and_per_bit_styles_scale_different_fields(self):
        for style in generator.BANK_STYLES:
            with self.subTest(style=style):
                g, _ = generator.make_graph(project(style))
                zero, one = bit_cell(g), bit_cell(g, 1)
                pi = lambda cell, key: device(cell, key)['parameters']
                if style == 'replicate':
                    bank = next(sub for sub in g['subcircuits'] if sub['name'] == 'CT_R3_main')
                    self.assertEqual(len(bank['instances']), 7)
                    self.assertIs(zero, one)
                else:
                    self.assertEqual(pi(one, 'nmos')['nf'], 2 * pi(zero, 'nmos')['nf'])
                    r0, r1 = (pi(cell, 'res') for cell in (zero, one))
                    self.assertAlmostEqual(r1['l'] / (r1['w'] * r1['m']), r0['l'] / (2 * r0['w'] * r0['m']))
                    param = 'm' if style == 'replicate_mcap' else 'l'
                    self.assertAlmostEqual(pi(one, 'cap')[param], 2 * pi(zero, 'cap')[param])

    def test_explicit_choices_change_spectre_and_native(self):
        p = project(binding=fixture_binding())
        p['array_scaling'] = {'array': {'switch': {'param': 'm', 'value': 2},
                                        'cap': {'param': 'nf', 'value': 3},
                                        'res': {'param': 'm', 'value': 2}}}
        g, resolved = generator.make_graph(p)
        current = bit_cell(g, 1)
        self.assertEqual(device(current, 'nmos')['parameters']['m'], 4)
        self.assertEqual(device(current, 'nmos')['parameters']['nf'], 6)
        self.assertEqual(device(current, 'cap')['parameters']['nf'], 6)
        self.assertEqual(device(current, 'cap')['parameters']['m'], 1)
        self.assertEqual(device(current, 'res')['parameters']['m'], 4)
        binding = resolved['binding']
        self.assertEqual(array_scaling.device_options(device(bit_cell(g), 'cap'), binding, 'cap')['nf'], ('Fingers', 3))
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'generated'
            generator.generate(p, out)
            deck = (out / 'circuit.scs').read_text()
            self.assertRegex(deck, r'demo_cap .* m=1 nf=6\b')
            self.assertRegex(deck, r'demo_nmos .* nf=6 m=4\b')
            output = Path(tmp) / 'native'
            receipt = native.export_generated(out, {'library': 'example_output', 'cell': 'vco'}, output)
            self.assertEqual(receipt['status'], 'prepared')
            skill = (output / 'build.il').read_text()
            self.assertIn('dbReplaceProp(i "Fingers" "string" "6")', skill)

    def test_fins_use_separate_binding_mapping_and_width_rule(self):
        binding = fixture_binding()
        mos = deepcopy(binding['roles']['nmos'])
        mos['parameter_map'].update(nf='gateFingers', nfin='finsPerFinger')
        mos['netlist_parameter_map'].update(nf='ng', nfin='nfin')
        mos['fin'] = {'parameter': 'finsPerFinger', 'w_per_fin': 1e-6, 'max': 8}
        binding['module_roles']['array']['switch'] = mos
        p = project('scaled', binding)
        p['array_scaling'] = {'array': {'switch': {'param': 'nfin', 'value': 2}}}
        g, resolved = generator.make_graph(p)
        first = device(bit_cell(g), 'nmos')
        opts = array_scaling.device_options(first, resolved['binding'], 'switch')
        self.assertEqual(opts['nf'], ('gateFingers', 6))
        self.assertEqual(opts['nfin'], ('finsPerFinger', 2))
        deck = generator.emit_circuit(g, resolved['binding'])
        self.assertRegex(deck, r'demo_nmos .* ng=6 m=1 nfin=4\b')
        p['array_scaling']['array']['switch']['value'] = 3
        graph, resolved = generator.make_graph(p)
        high = device(bit_cell(graph, 2), 'nmos')
        self.assertEqual(array_scaling.device_options(high, resolved['binding'], 'switch')['nfin'][1], 6)
        self.assertEqual(high['parameters']['m'], 2)

    def test_clamp_probe_rebuilds_using_smallest_multiplier_and_persists_bounds(self):
        p = project(binding=fixture_binding())
        p['array_scaling'] = {'array': {'cap': {'param': 'l', 'value': '2u', 'second': {'param': 'm'}}}}
        g, resolved = generator.make_graph(p)

        def synthetic(binding, cases, **_):
            rows = {}
            for case in cases:
                params = {name: {'requested': value, 'actual': value} for name, value in case.parameters}
                limits = {}
                if case.role == 'cap' and pdkparams._number(params['l']['requested']) > 6.8e-6:
                    params['l']['actual'] = '6.8u'
                    limits['l'] = {'max': 6.8e-6}
                rows[case] = {'parameters': params, 'callback_errors': [], 'limits': limits}
            return rows

        with patch.object(cdfprobe, 'probe_many', side_effect=synthetic) as probe:
            graph, checked = cdfprobe.preflight_arrays(g, resolved, mapping='fake', profile={},
                                                       runtime='fake', cancel_event=None)
        self.assertEqual(probe.call_count, 2)
        self.assertEqual(checked['binding']['cdf_limits']['example_devices/demo_cap/symbol'], {'l': {'max': 6.8e-6}})
        for bit, (length, mult) in enumerate(((2e-6, 1), (4e-6, 1), (4e-6, 2))):
            cap = device(bit_cell(graph, bit), 'cap')
            self.assertAlmostEqual(cap['parameters']['l'], length)
            self.assertEqual(cap['parameters']['m'], mult)
            self.assertAlmostEqual(length * mult / 2e-6, 2**bit)
        self.assertEqual(generator.make_graph(checked)[0], graph)

    def test_integer_split_does_not_round_or_overrun_the_second_parameter(self):
        p = project(binding=fixture_binding())
        p['binding']['cdf_limits'] = {
            'example_devices/demo_cap/symbol': {'Fingers': {'max': 5}, 'multiplier': {'max': 4}}}
        p['array_scaling'] = {'array': {'cap': {'param': 'nf', 'value': 3}}}
        graph, _ = generator.make_graph(p)
        for bit, (fingers, mult) in enumerate(((3, 1), (3, 2), (4, 3))):
            actual = device(bit_cell(graph, bit), 'cap')['parameters']
            self.assertEqual((actual['nf'], actual['m']), (fingers, mult))
            self.assertEqual(fingers * mult, 3 * 2**bit)
        # no exact split: the closest legal one (5 fingers x 2) with its bit-weight error, a warning, no failure
        p['binding']['cdf_limits']['example_devices/demo_cap/symbol']['multiplier']['max'] = 2
        graph, _ = generator.make_graph(p)
        top = device(bit_cell(graph, 2), 'cap')
        self.assertEqual((top['parameters']['nf'], top['parameters']['m']), (5, 2))
        record = top['provenance']['array_sizing']
        self.assertAlmostEqual(record['weight_error_rel'], 10 / 12 - 1)
        self.assertIn('no exact split', record['warning'])
        self.assertIn('bit weight error -16.7 %', record['warning'])
        self.assertIn(record['warning'], generator.validate_graph(graph, p['binding'])['warnings'])

    def test_aux_bias_resistance_uses_second_parameter_when_length_hits_minimum(self):
        p = project(binding=fixture_binding())
        p['registers']['aux'] = {'bits': 3, 'value': 0}
        role = p['binding']['roles']['res']
        role['limits'] = dict(role.get('limits', {}), l=[2e-6, None])
        p['array_scaling'] = {'aux_array': {'res': {'param': 'l', 'value': '6u', 'second': {'param': 'm'}}}}
        with ExitStack() as stack:
            use_two_banks(stack)
            graph, _ = generator.make_graph(p)
        low = device(bit_cell(graph, 0, 'aux'), 'res')['parameters']
        high = device(bit_cell(graph, 2, 'aux'), 'res')['parameters']
        self.assertEqual(high['m'], 2 * low['m'])
        self.assertAlmostEqual(high['l'] / high['m'], low['l'] / low['m'] / 4)

    def test_converted_mom_override_scales_fingers_and_receipt(self):
        binding = read_json(ROOT / 'data/pdk_bindings/demo_a.json')
        params = {name: name for name in ('nv', 'nh', 'w', 's', 'stm', 'spm', 'm', 'mismatchflag')}
        binding['roles']['cap_mom'] = dict(binding['roles']['cap'], cell='demo_mom', model='demo_mom',
                                          parameter_map=params, netlist_parameter_map=params, limits={})
        binding['fabrication'] = {
            'mom': {'role': 'cap_mom', 'model': 'demo_mom', 'w': 1e-6, 's': 1e-6,
                    'stm': 1, 'spm': 2, 'n_range': [2, 100], 'bank_unit_nh': 6},
            'fixed_cap': {'models': {'3': {'a': 0, 'b': 2, 'c': 0, 'd': 0}}},
            'decap_default': {'count': 0},
        }
        p = project('scaled', binding)
        p['fabrication'] = {'fixed_caps': 'ideal', 'snap_grid': False}
        p['overrides'] = {'CT_R3U_main/' + name: {'mimflag': 3} for name in ('C2', 'C3')}
        p['array_scaling'] = {'array': {'cap': {'param': 'nh', 'value': 8}}}
        g, resolved = generator.make_graph(p)
        self.assertEqual(device(bit_cell(g, 1), 'cap')['parameters']['nh'], 16)
        self.assertEqual(g['fabrication']['bank_caps']['caps'][2]['nh'], 16)
        estimate = ideal_passive.estimate(g, resolved)
        self.assertEqual(estimate['banks']['main']['sources'], ['MOM textbook estimate'])
        self.assertRegex(generator.emit_circuit(g, resolved['binding']), r'demo_mom .* nh=16\b')

    def test_cap_master_without_multiplier_scales_its_value(self):
        binding = fixture_binding()
        cap = binding['module_roles']['array']['cap']
        cap.update(parameter_map={'c': 'Capacitance'}, netlist_parameter_map={'c': 'c'},
                   seed_parameters={'c': 24e-15}, geometry_policy='target_seed', limits={})
        p = project('replicate_mcap', binding)
        g, resolved = generator.make_graph(p)
        vals = device(bit_cell(g, 1), 'cap')['parameters']
        self.assertEqual(vals, {'c': 48e-15})
        self.assertRegex(generator.emit_circuit(g, resolved['binding']), r'demo_cap c=4.8e-14\b')

    def test_ideal_capacitor_without_multiplier_keeps_value_scaling(self):
        variant = catalog.get_variant('class_b', 'nmos')
        unit = next(cell for cell in variant['graph']['subcircuits'] if cell['name'] == 'CT_R3U_main')
        for inst in unit['instances']:
            if inst['role'] == 'cap':
                inst.update(ideal=True, parameters={'c': 24e-15})
                inst['nodes'].pop('b', None)
        p = project()
        with patch.object(generator, 'get_variant', return_value=variant):
            g, _ = generator.make_graph(p)
        self.assertEqual(device(bit_cell(g, 1), 'cap')['parameters'], {'c': 48e-15})

    def test_replicate_keeps_weights_with_explicit_unit_value(self):
        p = project('replicate', fixture_binding())
        p['array_scaling'] = {'array': {'cap': {'param': 'm', 'value': 2}}}
        g, resolved = generator.make_graph(p)
        self.assertEqual(device(bit_cell(g), 'cap')['parameters']['m'], 2)
        banks = ideal_passive.estimate(g, resolved)['banks']
        self.assertAlmostEqual(banks['main']['lsb_f'] / 1e-15, 24)
        self.assertAlmostEqual(banks['main']['all_on_f'] / 1e-15, 168)

    def test_removed_selector_defaults_and_legacy_field(self):
        p = project()
        del p['switch_device']
        no_field, _ = generator.make_graph(p)
        p['switch_device'] = 'nmos'
        legacy, _ = generator.make_graph(p)
        self.assertEqual(no_field, legacy)
        self.assertEqual(device(bit_cell(no_field), 'nmos').get('binding_role', 'nmos'), 'nmos')


class IdealPassiveTests(unittest.TestCase):
    def test_capacitance_aliases_units_and_prompt(self):
        for alias, raw, units in [('Capacitance', '24f', ''), ('total capacitance', '0.024 pF', ''),
                                  ('totalCap', 24, 'fF'), ('cToTaL', '24e-15', 'F'),
                                  ('C', '0.000024 nF', ''), ('cval', '24f', ''),
                                  ('capval', '+24 fF', ''), ('capacitanceValue', 24e-15, None)]:
            with self.subTest(alias=alias):
                device = {'cdf': {alias: {'default': raw, 'units': units}}}
                result, name = ideal_passive.binding_capacitance(device)
                self.assertEqual(name, alias)
                self.assertAlmostEqual(result / 1e-15, 24)
        result, name = ideal_passive.binding_capacitance(
            {'cdf': {'designValue': {'default': '24fF', 'prompt': 'Total capacitance'}}})
        self.assertEqual(name, 'designValue')
        self.assertAlmostEqual(result / 1e-15, 24)
        self.assertIsNone(ideal_passive.capacitance_f('5 V'))
        self.assertEqual(ideal_passive.capacitance_f('1 F'), 1)

    def test_all_on_main_plus_aux_and_inductance(self):
        with ExitStack() as stack:
            use_two_banks(stack)
            p = project(binding=fixture_binding())
            p['registers']['aux'] = {'bits': 2, 'value': 0}
            p['parameters']['fixed_parasitic_c_f'] = 10e-15
            g, resolved = generator.make_graph(p)
        estimate = ideal_passive.estimate(g, resolved)
        self.assertEqual(estimate['banks']['main']['sources'], ['Binding/CDF totalCap'])
        self.assertAlmostEqual(estimate['banks']['main']['lsb_f'] / 1e-15, 12)
        self.assertAlmostEqual(estimate['banks']['main']['all_on_f'] / 1e-15, 84)
        self.assertAlmostEqual(estimate['banks']['aux']['all_on_f'] / 1e-15, 36)
        # main 84 + aux 36 (both across the tank) + the fixed tank capacitor C0 50 + explicit parasitic 10
        self.assertAlmostEqual(estimate['fixed_caps_f']['C0'] / 1e-15, 50)
        self.assertAlmostEqual(estimate['total_f'] / 1e-15, 180)
        f = estimate['frequency_hz']
        self.assertAlmostEqual(f, 1e9 * float(resolved['parameters']['frequency_guess_ghz']))
        self.assertAlmostEqual(estimate['inductance_h'] * 1e9, 1e9 / ((math.tau * f)**2 * 180e-15))

    def test_tank_total_drops_arrays_off_the_tank(self):
        for family, variant in (('hegazi', 'tail'), ('murphy', 'nmos')):
            with self.subTest(family=family):
                g, resolved = generator.make_graph(catalog.default_project(family, variant))
                e = ideal_passive.estimate(g, resolved)
                main, aux = e['banks']['main']['all_on_f'], e['banks']['aux']['all_on_f']
                fixed = sum(e['fixed_caps_f'].values())
                # hegazi: aux sits on the tail node -> no tank load; murphy: one aux to ground per side -> aux/2
                expected = main + fixed + (0 if family == 'hegazi' else aux / 2)
                self.assertAlmostEqual(e['total_f'] / 1e-15, expected / 1e-15, places=6)

    def test_mom_textbook_fallback(self):
        cap = {'name': 'C0', 'role': 'cap', 'nodes': {'p': 'P', 'n': 'N'},
               'parameters': {'nv': 8, 'nh': 10, 'w': 1e-6, 's': 1e-6, 'stm': 1, 'spm': 2}}
        value, sources = ideal_passive._cell_capacitance({'instances': [cap]}, {}, {}, None)
        self.assertGreater(value, 0)
        self.assertEqual(sources, {'MOM textbook estimate'})

    def test_configured_differential_inductance_and_q_keep_loss_topology(self):
        for variant in ('nmos', 'tail'):
            with self.subTest(variant=variant):
                p = catalog.default_project('class_b', variant, naming='v1')
                p['ideal_passive'] = {'inductance_h': '4n', 'q': 20}
                g, resolved = generator.make_graph(p)
                parts = {i['name']: i for i in g['instances']}
                l_h = parts['LDA']['parameters']['l']
                coils = [i for i in g['instances'] if i['role'] == 'ind' and i.get('ideal')]
                series = [i for i in g['instances'] if i['role'] == 'res' and i.get('ideal') and i['name'].startswith('RSL')]
                self.assertAlmostEqual(ideal_passive._main_inductance(g, coils, series) / 1e-9, 4.0, places=6)
                rs = parts['RSLDA']['parameters']['r']
                rp = parts['RPLDA']['parameters']['r']
                x = math.tau * ideal_passive.frequency_hz(resolved) * l_h
                y = 1 / complex(rs, x) + 1 / rp
                self.assertAlmostEqual(-y.imag / y.real, 20)
                deck = generator.emit_circuit(g, resolved['binding'])
                self.assertIn('RSLDA (OUTP zLDA) resistor', deck)
                self.assertIn('RPLDA (OUTP VDD) resistor', deck)
                with tempfile.TemporaryDirectory() as tmp:
                    generated, output = Path(tmp) / 'generated', Path(tmp) / 'native'
                    generator.generate(p, generated)
                    native.export_generated(generated, {'library': 'example_output', 'cell': 'vco'}, output)
                    skill = (output / 'build.il').read_text()
                self.assertIn('dbOpenCellViewByType("analogLib" "ind"', skill)
                self.assertIn('dbReplaceProp(i "l" "string" "%s")' % si_text(l_h), skill)
                self.assertIn('dbReplaceProp(i "r" "string" "%s")' % si_text(rs), skill)
                self.assertIn('dbReplaceProp(i "r" "string" "%s")' % si_text(rp), skill)
