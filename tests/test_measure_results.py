"""Result long table of the measure layer (vco_studio/measure/results.py, ic.results.v1 r2): the metric vocabulary
and the aliases of the existing outputs, rows and their key, the CSV with its manifest (write, read, append), the export
view, the power of the design rule and the query by design, test, state, corner and fidelity."""
import fixture_env  # noqa: F401
import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vco_studio.measure import results as R  # noqa: E402

BASE = dict(design_id='d' * 64, block='vco', structure='family/variant', pdk='demo_a', test='OSC_PN', backend='spectre',
            view='schematic', fidelity='design', process='tt', temp_c=27.0, supplies={'VDD': 1.0}, tool='tool', tool_version='1')


def rows(state, f0, pn):
    common = dict(BASE, state=state, state_label='mid')
    return [R.row(metric='f0', value=f0, **common),
            R.row(metric='pn', qual={'offset_hz': 1e6}, value=pn, **common),
            R.row(metric='fom', qual={'offset_hz': 1e6}, value=190.123456789012, **common)]


class Vocabulary(unittest.TestCase):
    def test_every_alias_names_a_metric_with_a_unit(self):
        table = R.alias_table()
        self.assertGreater(len(table), 120)
        for row in table:
            self.assertIn(row['metric'], R.METRICS, row)
            unit = 'deg' if row['qualifier'] == 'part=phase' else R.METRICS[row['metric']][0]
            self.assertEqual(row['unit'], unit, row)
        for name in R.METRICS:
            self.assertRegex(name, r'^[a-z][a-z0-9_]*$')
            self.assertNotRegex(name, r'\d{3,}', 'a qualifier value in the metric name: ' + name)

    def test_aliases_of_the_existing_outputs(self):
        cases = [
            (('frequency_hz', 'result'), ('f0', 1.0, None)),
            (('power_mw', 'result'), ('power', 1e-3, None)),
            (('amplitude_diff_peak_v', 'result'), ('amp_diff_peak', 1.0, None)),
            (('pn_1000000_dbc_hz', 'result'), ('pn', 1.0, {'offset_hz': 1e6})),
            (('fom_10000_db', 'pvt_grid'), ('fom', 1.0, {'offset_hz': 1e4})),
            (('gain', 'pvt_grid'), ('gm_z21', 1.0, None)),
            (('f_hz', 'hb_csv'), ('f0', 1.0, None)),
            (('pn_10m', 'hb_csv'), ('pn', 1.0, {'offset_hz': 1e7})),
            (('fom_1m', 'hb_csv'), ('fom', 1.0, {'offset_hz': 1e6})),
            (('pn_100000', 'codes_csv'), ('pn', 1.0, {'offset_hz': 1e5})),
            (('kvco_hz_per_lsb', 'codes_csv'), ('kvco_lsb', 1.0, None)),
            (('power_supply_mw', 'codes_csv'), ('power_supply', 1e-3, None)),
            (('f_hz', 'loopgain'), ('f_eval', 1.0, None)),
            (('Rp_diff_ohm', 'loopgain'), ('rp', 1.0, None)),
            (('gm_Z21_ext', 'loopgain'), ('gm_z21', 1.0, None)),
            (('f0_Hz', 'tankscan'), ('f_res', 1.0, None)),
            (('rp_ohm', 'tankscan'), ('rp', 1.0, None)),
            (('Rp_loaded_ohm', 'tankscan'), ('rp', 1.0, None)),
            (('share_pct', 'tankscan_module'), ('mod_share', 1e-2, None)),
            (('gm_S', 'tankscan_device'), ('dev_gm', 1.0, None)),
            (('VCO_HB_F0_Hz', 'tbgen'), ('f0', 1.0, None)),
            (('VCO_HB_PDC_TOTAL_W', 'tbgen'), ('power_supply', 1.0, None)),
            (('VCO_HBNOISE_PN_10000000Hz_dBc_Hz', 'tbgen'), ('pn', 1.0, {'offset_hz': 1e7})),
            (('VCO_HBNOISE_FOM_12345p5Hz_dB', 'tbgen'), ('fom_supply', 1.0, {'offset_hz': 12345.5})),
            (('VCO_HB_REG_main_PDC_W', 'tbgen'), ('supply_power', 1.0, {'supply': 'REG_main'})),
            (('VCO_HB_Z2_PHASE_DEG', 'tbgen'), ('z2', 1.0, {'part': 'phase'})),
            (('VCO_HB_VDDB_SRC_PDC_W', 'tbgen'), ('supply_power', 1.0, {'supply': 'VDDB'})),
            (('VCO_HB_VDD_SRC_IDC_A', 'tbgen'), ('supply_current', 1.0, {'supply': 'VDD'})),
            (('VCO_BANK_DC_LSB_F', 'tbgen'), ('bank_dc_lsb', 1.0, None)),
            (('passive_z_ohm', 'cm'), ('z2f_passive', 1.0, {'part': 'mag'})),
            (('C_F', 'bank'), ('bank_c', 1.0, None)),
        ]
        for (name, source), want in cases:
            self.assertEqual(R.canonical(name, source), want, (name, source))
        self.assertIsNone(R.canonical('no_such_field', 'result'))
        self.assertIsNone(R.canonical('f0_hz', 'result'))            # a name of another source
        with self.assertRaises(R.ResultsError):
            R.canonical('f0', 'no_such_source')

    def test_module_names_are_slot_roles_and_the_fixed_categories_are_aliases(self):
        from vco_shared import roles
        for word in roles.load()['slot_role']:
            self.assertIn(word, R.MODULES)
        nine = {'tank_inductor': 'tank_inductor', 'array_main': 'bank', 'array_aux': 'aux_bank', 'core': 'gm', 'bias': 'bias',
                'fixed_cap': 'fixed_cap', 'other': 'other', 'cm_inductor': 'tail_inductor', 'merge': 'tie'}
        for old, new in nine.items():
            self.assertEqual(R.module_name(old), new)
            self.assertIn(new, R.MODULES)
        self.assertEqual(R.module_name('inductor'), 'tank_inductor')      # category of the scan tool
        self.assertEqual(R.module_name('MAIN'), 'bank')
        self.assertEqual(R.module_name(None), '')
        self.assertEqual(R.module_name('ft_array'), 'ft_array')

    def test_rows_from_a_mapping_of_an_existing_output(self):
        got, rest = R.rows_from({'frequency_hz': 9e9, 'power_mw': 2.5, 'pn_1000000_dbc_hz': -115.0, 'noise_simulated': False,
                                 'note': 'x'}, 'result', **BASE)
        by = {r['metric']: r for r in got}
        self.assertEqual(by['f0']['value'], 9e9)
        self.assertAlmostEqual(by['power']['value'], 2.5e-3)
        self.assertEqual(by['power']['unit'], 'W')
        self.assertEqual(by['pn']['qual'], {'offset_hz': 1e6})
        got, _ = R.rows_from({'passive_z_ohm': 50.0, 'passive_phase_deg': -60.0}, 'cm', qual={'mode': 'cm'}, **BASE)
        self.assertEqual([(r['qual'], r['unit']) for r in got],
                         [({'mode': 'cm', 'part': 'mag'}, 'Ohm'), ({'mode': 'cm', 'part': 'phase'}, 'deg')])
        self.assertEqual(rest, {'noise_simulated': False, 'note': 'x'})


class Rows(unittest.TestCase):
    def test_row_checks_metric_unit_and_qualifier(self):
        row = R.row(metric='pn', qual={'offset_hz': 1e6}, value=-100, **BASE)
        self.assertEqual((row['unit'], row['status'], row['state'], row['params'], row['module'], row['kind']),
                         ('dBc/Hz', 'measured', {}, {}, '', 'scalar'))
        self.assertEqual(R.row(metric='start_osc', value=True, **BASE)['kind'], 'verdict')
        self.assertEqual(R.row(metric='zcurve_dm', value=None, **BASE)['kind'], 'attachment')
        self.assertEqual(R.row(metric='z2', qual={'part': 'phase', 'mode': 'cm'}, value=1, **BASE)['unit'], 'deg')
        for bad in (dict(metric='z2', qual={'mode': 'cm'}), dict(metric='f0', qual={'part': 'mag'}),
                    dict(metric='f0', failure_class='pn_anomaly'), dict(metric='f0', flags='slow'), dict(metric='f0', kind='curve')):
            with self.assertRaises(R.ResultsError):
                R.row(value=1, **dict(BASE, **bad))
        same = dict(metric='f0', value=1, **dict(BASE, state={'main': 1, 'aux': 2}, params='{"b": 1, "a": 2}'))
        self.assertEqual(R.row_key(R.row(**same)), R.row_key(R.row(**dict(same, state={'aux': 2, 'main': 1}, value=2, flags='cached'))))
        self.assertNotEqual(R.row_key(R.row(**same)), R.row_key(R.row(**dict(same, params={'a': 3}))))
        self.assertEqual(set(row), set(R.COLUMNS))
        with self.assertRaises(R.ResultsError):
            R.row(metric='pn_1m', value=-100, **BASE)
        with self.assertRaises(R.ResultsError):
            R.row(metric='f0', unit='GHz', value=9, **BASE)
        with self.assertRaises(R.ResultsError):
            R.row(metric='pn', qual={'freq_hz': 1e6}, value=-100, **BASE)
        with self.assertRaises(R.ResultsError):
            R.row(metric='f0', value=1, status='ok', **BASE)
        with self.assertRaises(R.ResultsError):
            R.row(metric='f0', value=1, **dict(BASE, backend='ngspice'))
        with self.assertRaises(R.ResultsError):
            R.row(metric='f0', value=1, no_such_column=1, **BASE)
        self.assertIsNone(R.row(metric='f0', value=float('nan'), **BASE)['value'])
        self.assertEqual(R.row(metric='mod_g', value=1e-3, module='array_main', **BASE)['module'], 'bank')


class Files(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='measure-results-'))
        self.path = self.tmp / 'out' / 'results.csv'

    def test_write_read_round_trip(self):
        run = self.tmp / 'out' / 'OSC_PN' / 'abc'
        data = rows({'main': 10, 'aux': 8, 'bias': {'VDC': 0.54}}, 11509064921.76884, -114.87160115719739)
        data[0].update(run_dir=str(run), attachment=str(run / 'curves' / 'x.json'), receipt_sha256='e' * 64, qualified=True,
                       corner='H1', flags='retried cached', params={'f_ref_hz': 9.2e9})
        data.append(R.row(metric='supply_power', qual={'supply': 'VDD'}, value=2.6719e-3, **dict(BASE, state={'main': 10})))
        data.append(R.row(metric='f0', value=None, status='failed', failure_class='no_oscillation', qualified=False,
                          **dict(BASE, state={'main': 0})))
        manifest = R.write(self.path, data, supply_roles={'VDD': 'core'})
        with open(self.path, newline='') as stream:
            header = next(csv.reader(stream))
        self.assertEqual(header, list(R.COLUMNS))
        self.assertEqual(manifest['table'], {'schema': 'ic.results.v1', 'file': 'results.csv', 'rows': 5})
        self.assertEqual(manifest['columns'], header)
        self.assertEqual(manifest['extension_columns'], [])
        self.assertEqual(manifest['vocabulary'], {'id': 'vco.metrics', 'version': 3})
        self.assertEqual(manifest['supply_roles'], {'VDD': 'core'})
        self.assertEqual(manifest['fixtures'], {'OSC_PN': {'type': 'dut'}})
        self.assertEqual(manifest['metrics']['pn'], {'unit': 'dBc/Hz', 'qualifier': 'offset_hz', 'meaning': R.METRICS['pn'][2]})
        self.assertEqual(json.loads(R.manifest_path(self.path).read_text()), manifest)
        back = R.read(self.path)
        self.assertEqual(len(back), 5)
        first = back[0]
        self.assertEqual(first['value'], 11509064921.76884)           # exact: repr round trip
        self.assertEqual(first['state'], {'main': 10, 'aux': 8, 'bias': {'VDC': 0.54}})
        self.assertEqual((first['supplies'], first['params'], first['qual']), ({'VDD': 1.0}, {'f_ref_hz': 9.2e9}, {}))
        self.assertEqual((first['run_dir'], first['attachment']), ('OSC_PN/abc', 'OSC_PN/abc/curves/x.json'))
        self.assertEqual(R.resolve(self.path, first['run_dir']), str(run.resolve()))
        self.assertEqual((first['qualified'], first['corner'], first['flags'], first['temp_c']), (True, 'H1', 'retried cached', 27.0))
        self.assertEqual((back[1]['value'], back[1]['qual']), (-114.87160115719739, {'offset_hz': 1e6}))
        self.assertEqual(back[3]['qual'], {'supply': 'VDD'})
        self.assertEqual((back[4]['value'], back[4]['status'], back[4]['failure_class'], back[4]['qualified']),
                         (None, 'failed', 'no_oscillation', False))
        self.assertEqual(back[2]['layout_id'], None)

    def test_append_keeps_the_header_and_the_rows_there(self):
        R.append(self.path, rows({'main': 0}, 7e9, -110.0), supply_roles={'VDD': 'core'})
        before = self.path.read_text().splitlines()
        R.append(self.path, rows({'main': 15, 'aux': 3}, 12e9, -112.0), supply_roles={'VDC': 'bias'})
        after = self.path.read_text().splitlines()
        self.assertEqual(after[:len(before)], before)                 # a new register changes nothing that was written
        self.assertEqual([r['state'] for r in R.read(self.path)], [{'main': 0}] * 3 + [{'aux': 3, 'main': 15}] * 3)
        manifest = json.loads(R.manifest_path(self.path).read_text())
        self.assertEqual((manifest['table']['rows'], manifest['supply_roles']), (6, {'VDC': 'bias', 'VDD': 'core'}))
        with self.assertRaises(R.ResultsError):
            R.append(self.path, rows({'main': 8}, 9e9, -111.0), supply_roles={'VDD': 'bias'})
        self.assertEqual(len(R.read(self.path)), 6)
        self.assertFalse(list(self.path.parent.glob('*.tmp')))

    def test_export_view_has_flat_columns(self):
        data = rows({'main': 10, 'bias': {'VDC': 0.54}}, 7e9, -110.0)
        flat = self.tmp / 'flat.csv'
        R.export_flat(flat, data)
        with open(flat, newline='') as stream:
            lines = list(csv.DictReader(stream))
        self.assertEqual((lines[0]['state.main'], lines[0]['state.bias.VDC'], lines[0]['supplies.VDD']), ('10', '0.54', '1.0'))
        self.assertEqual((lines[0]['qual.offset_hz'], lines[1]['qual.offset_hz']), ('', '1000000.0'))

    def test_bank_tests_are_component_fixtures(self):
        data = [R.row(metric='bank_c', value=1e-12, module=m, **dict(BASE, test=t, state={}))
                for t, m in (('BANK_AC', 'bank'), ('BANK_AC_AUX', 'aux_bank'))]
        self.assertEqual(R.write(self.path, data)['fixtures'], {'BANK_AC': {'type': 'component', 'slots': ['bank']},
                                                               'BANK_AC_AUX': {'type': 'component', 'slots': ['aux_bank']}})

    def test_a_table_needs_its_manifest(self):
        R.write(self.path, rows({'main': 0}, 7e9, -110.0))
        R.manifest_path(self.path).unlink()
        with self.assertRaises(R.ResultsError):
            R.read(self.path)
        self.assertEqual(len(R.read(self.path, check=False)), 3)
        R.manifest_path(self.path).write_text(json.dumps({'table': {'schema': 'other.v1'}}))
        with self.assertRaises(R.ResultsError):
            R.read(self.path)


class Power(unittest.TestCase):
    def test_power_of_the_design_rule(self):
        roles = {'VDD': 'core', 'VDDB': 'array_logic', 'VDC': 'bias', 'REG_main': 'register_bit'}
        have = {'VDD': 2e-3, 'VDDB': 5e-4, 'VDC': 3e-8, 'REG_main': 1e-6}
        self.assertEqual(R.design_power(have, roles), 2e-3 + 3e-8 + 1e-6)
        self.assertIsNone(R.design_power({'VDD': 2e-3}, roles))       # a source without a power: no power
        self.assertIsNone(R.design_power(have, {}))
        self.assertAlmostEqual(R.figure_of_merit(10e9, 1e6, -110.0, 1e-3), 190.0)


class Query(unittest.TestCase):
    def setUp(self):
        self.table = (rows({'main': 0}, 7e9, -110.0) + rows({'main': 15}, 12e9, -112.0)
                      + [R.row(metric='f0', value=7.1e9, **dict(BASE, state={'main': 0}, corner='H3', process='ff', temp_c=-40.0)),
                         R.row(metric='f0', value=7.05e9, **dict(BASE, state={'main': 0}, fidelity='delivery')),
                         R.row(metric='mod_g', value=1e-3, module='bank', **dict(BASE, state={'main': 0}, test='TANK_SCAN', backend='tsl')),
                         R.row(metric='g_loss', value=3e-3, **dict(BASE, state={'main': 0}, test='TANK_SCAN', backend='tsl')),
                         R.row(metric='f0', value=None, status='failed', failure_class='no_oscillation', **dict(BASE, state={'main': 3}))])

    def test_one_group_of_metrics(self):
        got = R.metrics(self.table, design_id='d' * 64, test='OSC_PN', state={'main': 0})
        self.assertEqual(got, {'f0': 7e9, ('pn', 1e6): -110.0, ('fom', 1e6): 190.123456789012})
        self.assertEqual(R.metrics(self.table, design_id='d' * 64, test='OSC_PN', state='{"main":15}')['f0'], 12e9)
        self.assertEqual(R.metrics(self.table, design_id='d' * 64, test='OSC_PN', state={'main': 0}, corner='H3'), {'f0': 7.1e9})
        self.assertEqual(R.metrics(self.table, design_id='d' * 64, test='OSC_PN', state={'main': 0}, fidelity='delivery'), {'f0': 7.05e9})
        self.assertEqual(R.metrics(self.table, design_id='x', test='OSC_PN', state={'main': 0}), {})

    def test_modules_and_failed_rows(self):
        q = dict(design_id='d' * 64, test='TANK_SCAN', state={'main': 0})
        self.assertEqual(R.metrics(self.table, **q), {'g_loss': 3e-3})
        self.assertEqual(R.metrics(self.table, module='array_main', **q), {'mod_g': 1e-3})
        q = dict(design_id='d' * 64, test='OSC_PN', state={'main': 3})
        self.assertEqual(R.metrics(self.table, **q), {})
        self.assertEqual(R.metrics(self.table, status=None, **q), {'f0': None})

    def test_an_ambiguous_group_is_an_error(self):
        table = self.table + [R.row(metric='f0', value=7.2e9, **dict(BASE, state={'main': 0}, process='ss'))]
        with self.assertRaises(R.ResultsError):
            R.metrics(table, design_id='d' * 64, test='OSC_PN', state={'main': 0})
        self.assertEqual(R.metrics(table, design_id='d' * 64, test='OSC_PN', state={'main': 0}, process='ss'), {'f0': 7.2e9})

    def test_query_of_a_table_read_from_disk(self):
        path = Path(tempfile.mkdtemp(prefix='measure-results-')) / 'results.csv'
        R.write(path, self.table)
        got = R.metrics(R.read(path), design_id='d' * 64, test='OSC_PN', state={'main': 0})
        self.assertEqual(got, {'f0': 7e9, ('pn', 1e6): -110.0, ('fom', 1e6): 190.123456789012})


if __name__ == '__main__':
    unittest.main()
