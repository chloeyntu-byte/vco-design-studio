"""CDF callback sequence, clamping receipts and value recovery without a PDK install."""

import fixture_env  # noqa: F401
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from vco_studio.kernel import cdfprobe, identities, native, pdk


def device():
    return {'library': 'fixture_lib', 'cell': 'fixture_cap', 'view': 'symbol',
            'parameter_map': {'l': 'strip', 'm': 'mult'},
            'cdf': {'strip': {'units': 'lengthMetric', 'default': '1u'},
                    'c': {'prompt': 'Capacitance', 'default': '4f'},
                    'calc': {'prompt': 'Approximate capacitance', 'default': '4f'},
                    'mult': {'prompt': 'Multiplier', 'default': '1'}}}


def readback(label, wanted='8u', actual='6u', value='9f', error=False):
    rows = [f'INSTANCE\tprobe\t{label}\tcap',
            f'PARAM\tstrip\t"{wanted}"\t"{actual}"',
            f'FIELD\tstrip\t"Strip"\t"lengthMetric"\t"{actual}"\tt\t"1u"',
            'FIELD\tc\t"Capacitance"\tnil\t"4f"\tnil\t"4f"',
            f'FIELD\tcalc\t"Approximate capacitance"\tnil\t"{value}"\tt\t"4f"']
    if error:
        rows.append('ERROR\tcallback strip')
    return '\n'.join(rows) + '\n'


class CDFProbeTests(unittest.TestCase):
    def test_readback_metadata_is_portable_and_units_are_detected(self):
        raw = {'out': {'units': 'fF'}, 'density': {'prompt': 'Unit capacitance'}}
        self.assertEqual(cdfprobe.value_fields('cap', raw), ['out'])
        self.assertEqual(cdfprobe.value_fields('res', {'out': {'units': 'kΩ'}}), ['out'])
        base = {'roles': {'cap': device()}}
        with_probe = {'roles': {'cap': dict(device(), cdf_value={'field': 'c', 'status': 'verified'})}}
        self.assertEqual(identities.portable_view(base), identities.portable_view(with_probe))

    def test_order_and_no_callback_fallback(self):
        body = cdfprobe.write_sequence('cap', {'strip': '8u'}, 'probe', 'I0',
                                       fallback='dbReplaceProp(i "calc" "string" "9f")\n')
        order = [body.index(step) for step in ('dbReplaceProp(i "strip"', 'vcoCdfInvoke',
                                               'when(cdfRan && !car(cdfRan)', 'vcoCdfRead')]
        self.assertEqual(order, sorted(order))
        helper = cdfprobe.helpers()
        order = [helper.index(step) for step in ('cdfGetInstCDF(inst)', 'cdfgForm = nil',
                                                '%s(cdfgData)', 'foreach(p cdfgData~>parameters', '%s(inst)')]
        self.assertEqual(order, sorted(order))

    def test_readback_and_adopt_preserve_request_guard(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'readback.tsv'
            path.write_text(readback('I0') + readback('I1', error=True))
            d = device()
            rows, warnings = cdfprobe.receipt(path, {
                ('probe', f'I{i}'): (d, ['source', f'I{i}'], {'strip': 'l'}) for i in range(2)})
        self.assertEqual(rows[0]['value']['field'], 'calc')
        self.assertIn('PDK limit: probe/I0 strip 8u → 6u', warnings)
        self.assertIn('PDK callback: probe/I1 callback strip failed', warnings)
        edits = cdfprobe.adoptable(rows)
        self.assertEqual(set(edits), {'source/I0'})
        # the PDK writes the same value with six digits: nothing to adopt
        same = [dict(rows[0], parameters={'strip': dict(rows[0]['parameters']['strip'], requested='2.00320512821m', actual='2.00321m')})]
        self.assertEqual(cdfprobe.adoptable(same), {})
        graph = {'name': 'source', 'subcircuits': [], 'instances': [
            {'name': 'I0', 'role': 'cap', 'parameters': {'l': 9e-6}}]}
        binding = {'roles': {'cap': d}}
        cdfprobe.apply_adopted(graph, binding, edits)
        self.assertEqual(graph['instances'][0]['parameters']['l'], 9e-6)
        graph['instances'][0]['parameters']['l'] = 8e-6
        cdfprobe.apply_adopted(graph, binding, edits)
        self.assertEqual(graph['instances'][0]['parameters']['l'], 6e-6)
        self.assertTrue(cdfprobe.equal('6.000u', '6e-06'))

    def test_probe_requires_responsive_geometry_and_uses_site_lock(self):
        d = device()
        req = cdfprobe.request('cap', d, {'l': 8e-6})

        def batch(mapping, body, folder, profile, **opts):
            self.assertEqual(mapping, 'fixture-mapping')
            self.assertEqual(opts['lock'], ['lock-site'])
            self.assertIn('dbCreateParamInstByMasterName', body)
            self.assertIn('vcoCdfInvoke(i', body)
            folder.mkdir(parents=True)
            (folder / 'values.tsv').write_text(
                readback('0') + readback('0_1', '16u', '6u', '10f')
                + readback('0_2', '4u', '4u', '6f'))

        with tempfile.TemporaryDirectory() as temp, patch.object(pdk, 'run_skill', side_effect=batch), \
                patch.object(pdk, 'site_lock', return_value=['lock-site']):
            results = cdfprobe.probe_many({'cds_lib': 'fixture-mapping'}, [(req, d)],
                                         profile={'virtuoso': 'fixture-executable'}, runtime=temp,
                                         sizing={req: {'strip'}})
        self.assertEqual(results[req]['limits'], {'strip': {'max': 6e-6}})
        self.assertEqual(results[req]['field'], 'calc')
        self.assertEqual(results[req]['verified_by'], 'strip')
        self.assertAlmostEqual(results[req]['si'] * 1e15, 9)
        value, field = cdfprobe.value_for({'role': 'cap', 'parameters': {'l': 8e-6}}, d, results)
        self.assertEqual(field, 'calc')
        self.assertAlmostEqual(value * 1e15, 9)

    def test_native_netlist_compares_pdk_actual_and_still_checks_model_and_nets(self):
        d = dict(device(), model='fixture_model', terminals={'p': 'P', 'n': 'N'},
                 netlist_parameter_map={'l': 'length'})
        graph = {'name': 'probe', 'ports': [], 'instances': [
            {'name': 'I0', 'role': 'cap', 'nodes': {'p': 'p', 'n': 'n'}, 'parameters': {'l': 8e-6}}]}
        actual = {('Probe', 'I0'): {'parameters': {'strip': {'changed': True, 'actual': '6u'}}}}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'netlist'
            path.write_text('// Cell name: Probe\nI0 (p n) fixture_model length=6u\n')
            with self.assertRaisesRegex(RuntimeError, 'parameter differs'):
                native.verify_netlist(path, graph, {'roles': {'cap': d}}, {'probe': 'Probe'})
            result = native.verify_netlist(path, graph, {'roles': {'cap': d}}, {'probe': 'Probe'}, cdf_actual=actual)
            self.assertTrue(result['models_nodes_parameters_match'])
            path.write_text('// Cell name: Probe\nI0 (n p) fixture_model length=6u\n')
            with self.assertRaisesRegex(RuntimeError, 'model/nets mismatch'):
                native.verify_netlist(path, graph, {'roles': {'cap': d}}, {'probe': 'Probe'}, cdf_actual=actual)

    def test_native_netlist_skips_unmapped_canonical_values_like_the_studio_netlist(self):
        # 'layer' has no Spectre field of its own (the netlist map gives 'lay' to another canonical): the Studio
        # netlist does not write it, so the native check does not expect it either
        d = dict(device(), model='fixture_model', terminals={'p': 'P', 'n': 'N'},
                 netlist_parameter_map={'l': 'length', 'lay': 'lay'})
        graph = {'name': 'probe', 'ports': [], 'instances': [
            {'name': 'I0', 'role': 'cap', 'nodes': {'p': 'p', 'n': 'n'}, 'parameters': {'l': 6e-6, 'layer': 7.0}}]}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'netlist'
            path.write_text('// Cell name: Probe\nI0 (p n) fixture_model length=6u lay=7\n')
            result = native.verify_netlist(path, graph, {'roles': {'cap': d}}, {'probe': 'Probe'})
            self.assertTrue(result['models_nodes_parameters_match'])
            path.write_text('// Cell name: Probe\nI0 (p n) fixture_model lay=7\n')
            with self.assertRaisesRegex(RuntimeError, 'dropped parameter .*length'):
                native.verify_netlist(path, graph, {'roles': {'cap': d}}, {'probe': 'Probe'})
