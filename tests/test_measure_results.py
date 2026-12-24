"""Result long table of the measure layer (vco_studio/measure/results.py): the metric vocabulary and the aliases of the
existing outputs, rows, the CSV with its manifest (write, read, append) and the query by design, test, state, corner
and fidelity."""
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
            R.row(metric='pn', qual_name='offset_hz', qual_value=1e6, value=pn, **common),
            R.row(metric='fom', qual_name='offset_hz', qual_value=1e6, value=190.123456789012, **common)]


class Vocabulary(unittest.TestCase):
    def test_every_alias_names_a_metric_with_a_unit(self):
        table = R.alias_table()
        self.assertGreater(len(table), 120)
        for row in table:
            self.assertIn(row['metric'], R.METRICS, row)
            self.assertEqual(row['unit'], R.METRICS[row['metric']][0])
        for name in R.METRICS:
            self.assertRegex(name, r'^[a-z][a-z0-9_]*$')
            self.assertNotRegex(name, r'\d{3,}', 'a qualifier value in the metric name: ' + name)

    def test_aliases_of_the_existing_outputs(self):
        cases = [
            (('frequency_hz', 'result'), ('f0', 1.0, None, None)),
            (('power_mw', 'result'), ('power', 1e-3, None, None)),
            (('amplitude_diff_peak_v', 'result'), ('amp_diff_peak', 1.0, None, None)),
            (('pn_1000000_dbc_hz', 'result'), ('pn', 1.0, 'offset_hz', 1e6)),
            (('fom_10000_db', 'pvt_grid'), ('fom', 1.0, 'offset_hz', 1e4)),
            (('gain', 'pvt_grid'), ('gm_z21', 1.0, None, None)),
            (('f_hz', 'hb_csv'), ('f0', 1.0, None, None)),
            (('pn_10m', 'hb_csv'), ('pn', 1.0, 'offset_hz', 1e7)),
            (('fom_1m', 'hb_csv'), ('fom', 1.0, 'offset_hz', 1e6)),
            (('pn_100000', 'codes_csv'), ('pn', 1.0, 'offset_hz', 1e5)),
            (('kvco_hz_per_lsb', 'codes_csv'), ('kvco_lsb', 1.0, None, None)),
            (('power_supply_mw', 'codes_csv'), ('power_supply', 1e-3, None, None)),
            (('f_hz', 'loopgain'), ('f_eval', 1.0, None, None)),
            (('Rp_diff_ohm', 'loopgain'), ('rp', 1.0, None, None)),
            (('gm_Z21_ext', 'loopgain'), ('gm_z21', 1.0, None, None)),
            (('f0_Hz', 'tankscan'), ('f_res', 1.0, None, None)),
            (('rp_ohm', 'tankscan'), ('rp', 1.0, None, None)),
            (('Rp_loaded_ohm', 'tankscan'), ('rp', 1.0, None, None)),
            (('share_pct', 'tankscan_module'), ('mod_share', 1e-2, None, None)),
            (('gm_S', 'tankscan_device'), ('dev_gm', 1.0, None, None)),
            (('VCO_HB_F0_Hz', 'tbgen'), ('f0', 1.0, None, None)),
            (('VCO_HB_PDC_TOTAL_W', 'tbgen'), ('power_supply', 1.0, None, None)),
            (('VCO_HBNOISE_PN_10000000Hz_dBc_Hz', 'tbgen'), ('pn', 1.0, 'offset_hz', 1e7)),
            (('VCO_HBNOISE_FOM_12345p5Hz_dB', 'tbgen'), ('fom', 1.0, 'offset_hz', 12345.5)),
            (('VCO_HB_VDDB_SRC_PDC_W', 'tbgen'), ('supply_power', 1.0, 'supply', 'VDDB')),
            (('VCO_HB_VDD_SRC_IDC_A', 'tbgen'), ('supply_current', 1.0, 'supply', 'VDD')),
            (('VCO_BANK_DC_LSB_F', 'tbgen'), ('bank_dc_lsb', 1.0, None, None)),
            (('passive_z_ohm', 'cm'), ('z2f_passive_mag', 1.0, None, None)),
            (('C_F', 'bank'), ('bank_c', 1.0, None, None)),
        ]
        for (name, source), want in cases:
            self.assertEqual(R.canonical(name, source), want, (name, source))
        self.assertIsNone(R.canonical('no_such_field', 'result'))
        self.assertIsNone(R.canonical('f0_hz', 'result'))            # a name of another source
        with self.assertRaises(R.ResultsError):
            R.canonical('f0', 'no_such_source')

    def test_module_names_are_slot_roles_and_the_fixed_categories_are_aliases(self):
        nine = {'tank_inductor': 'tank_inductor', 'array_main': 'bank', 'array_aux': 'aux_bank', 'core': 'core', 'bias': 'bias',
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
        by = {(r['metric'], r['qual_value']): r for r in got}
        self.assertEqual(by[('f0', None)]['value'], 9e9)
        self.assertAlmostEqual(by[('power', None)]['value'], 2.5e-3)
        self.assertEqual(by[('power', None)]['unit'], 'W')
        self.assertEqual(by[('pn', 1e6)]['qual_name'], 'offset_hz')
        self.assertEqual(rest, {'noise_simulated': False, 'note': 'x'})


class Rows(unittest.TestCase):
    def test_row_checks_metric_unit_and_qualifier(self):
        row = R.row(metric='pn', qual_name='offset_hz', qual_value=1e6, value=-100, **BASE)
        self.assertEqual((row['unit'], row['status'], row['state'], row['module']), ('dBc/Hz', 'measured', {}, ''))
        self.assertEqual(set(row), set(R.COLUMNS))
        with self.assertRaises(R.ResultsError):
            R.row(metric='pn_1m', value=-100, **BASE)
        with self.assertRaises(R.ResultsError):
            R.row(metric='f0', unit='GHz', value=9, **BASE)
        with self.assertRaises(R.ResultsError):
            R.row(metric='pn', qual_name='freq_hz', qual_value=1e6, value=-100, **BASE)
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
                       corner='H1', flags='retried cached')
        data.append(R.row(metric='supply_power', qual_name='supply', qual_value='VDD', value=2.6719e-3, **dict(BASE, state={'main': 10})))
        data.append(R.row(metric='f0', value=None, status='failed', failure_class='no_oscillation', qualified=False,
                          **dict(BASE, state={'main': 0})))
        manifest = R.write(self.path, data)
        with open(self.path, newline='') as stream:
            header = next(csv.reader(stream))
        cut = header.index('state_label')
        self.assertEqual(header[cut + 1:cut + 3], ['state.aux', 'state.main'])
        self.assertEqual([c for c in header if not c.startswith('state.')], list(R.COLUMNS))
        self.assertEqual(manifest['table'], {'schema': 'ic.results.v1', 'file': 'results.csv', 'rows': 5})
        self.assertEqual(manifest['columns'], header)
        self.assertEqual(manifest['extension_columns'], ['flags'])
        self.assertEqual(manifest['vocabulary'], {'id': 'vco.metrics', 'version': 1})
        self.assertEqual(manifest['metrics']['pn'], {'unit': 'dBc/Hz', 'qualifier': 'offset_hz', 'meaning': R.METRICS['pn'][2]})
        self.assertEqual(json.loads(R.manifest_path(self.path).read_text()), manifest)
        back = R.read(self.path)
        self.assertEqual(len(back), 5)
        first = back[0]
        self.assertEqual(first['value'], 11509064921.76884)           # exact: repr round trip
        self.assertEqual(first['state'], {'main': 10, 'aux': 8, 'bias': {'VDC': 0.54}})
        self.assertEqual(first['supplies'], {'VDD': 1.0})
        self.assertEqual((first['run_dir'], first['attachment']), ('OSC_PN/abc', 'OSC_PN/abc/curves/x.json'))
        self.assertEqual(R.resolve(self.path, first['run_dir']), str(run.resolve()))
        self.assertEqual((first['qualified'], first['corner'], first['flags'], first['temp_c']), (True, 'H1', 'retried cached', 27.0))
        self.assertEqual(back[1]['value'], -114.87160115719739)
        self.assertEqual((back[1]['qual_name'], back[1]['qual_value']), ('offset_hz', 1e6))
        self.assertEqual(back[3]['qual_value'], 'VDD')
        self.assertEqual((back[4]['value'], back[4]['status'], back[4]['failure_class'], back[4]['qualified']),
                         (None, 'failed', 'no_oscillation', False))
        self.assertEqual(back[2]['layout_id'], None)

    def test_append_adds_rows_and_register_columns(self):
        R.append(self.path, rows({'main': 0}, 7e9, -110.0))
        R.append(self.path, rows({'main': 15, 'aux': 3}, 12e9, -112.0))
        with open(self.path, newline='') as stream:
            lines = list(csv.reader(stream))
        header = lines[0]
        self.assertIn('state.aux', header)
        self.assertEqual(lines[1][header.index('state.aux')], '')
        self.assertEqual(lines[4][header.index('state.aux')], '3')
        self.assertEqual(lines[4][header.index('state.main')], '15')
        back = R.read(self.path)
        self.assertEqual([r['state'] for r in back], [{'main': 0}] * 3 + [{'main': 15, 'aux': 3}] * 3)
        self.assertEqual(json.loads(R.manifest_path(self.path).read_text())['table']['rows'], 6)
        R.append(self.path, rows({'main': 8}, 9e9, -111.0))
        self.assertEqual(len(R.read(self.path)), 9)
        self.assertFalse(list(self.path.parent.glob('*.tmp')))

    def test_a_table_needs_its_manifest(self):
        R.write(self.path, rows({'main': 0}, 7e9, -110.0))
        R.manifest_path(self.path).unlink()
        with self.assertRaises(R.ResultsError):
            R.read(self.path)
        self.assertEqual(len(R.read(self.path, check=False)), 3)
        R.manifest_path(self.path).write_text(json.dumps({'table': {'schema': 'other.v1'}}))
        with self.assertRaises(R.ResultsError):
            R.read(self.path)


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
