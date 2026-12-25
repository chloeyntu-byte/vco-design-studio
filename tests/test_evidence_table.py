"""The evidence pack as a view of the result long table (T5b-2c): a measurement of the measure-layer entries keeps its
rows in <workdir>/evidence/results.csv, and the seven pack files are formed from those rows and the request log
(evidence_pack.export_row / export).  With the same numbers the files are the ones the earlier path wrote; the columns
that differ are named in the tests.  Fake tools only; nothing here is measured evidence."""
import fixture_env  # noqa: F401 - test bindings, no user site
import copy
import csv
import math
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import measure_fakes as F  # noqa: E402
from test_measure_osc import Harness  # noqa: E402
from vco_studio import autosize as A  # noqa: E402
from vco_studio.autodesign import evidence_pack as E  # noqa: E402
from vco_studio.measure import compat as MC, points as P, results as R, scan as S  # noqa: E402

TSL = {'tool': 'tank-scan-lab', 'version': '1.3'}

# these tests cover the earlier measurement code (measure_entry: none)
def setUpModule():
    from vco_studio.autodesign import flowopts
    flowopts.MEASURE_DEFAULT = ()


def tearDownModule():
    from vco_studio.autodesign import flowopts
    flowopts.MEASURE_DEFAULT = flowopts.MEASURE_NAMES



def read(directory, name, drop=('time',)):
    with open(Path(directory) / name, newline='') as f:
        return [{k: v for k, v in row.items() if k not in drop} for row in csv.DictReader(f)]


def engine(code):
    """The analysis result of one code of a fictional tank, with the per-module C / L / Q the tool reports."""
    f0 = 8.6e9 + 4e8 * code
    w = 2 * math.pi * f0
    parts = [('tank_inductor', 'inductor', 2.31e-3, -0.0441), ('array_main', 'array', 5.77e-4, 0.04006 - 1e-3 * code),
             ('core', 'gm', 8.55e-4, 1.197e-3)]
    contributions = []
    for name, role, g, b in parts:
        c = {'module': name, 'role': role, 'G_S': g, 'B_S': b, 'share_pct': round(100 * g / sum(p[2] for p in parts), 6),
             'Q_in_circuit': abs(b) / g, 'C_F': b / w if b > 0 else None, 'L_H': -1 / (w * b) if b < 0 else None}
        if role == 'gm':
            c.update(G_neg_S=6.0e-3, gm_S=0.01201, gload_S=1.7e-3)
        contributions.append(c)
    return {'available': True, 'reason': None, 'warning': None, 'mode': 'active', 'f0_Hz': f0, 'f0_LC_Hz': 1.04 * f0, 'Rp_LC_ohm': 346.8,
            'Rp_loaded_ohm': 266.7 + code, 'G_loss_S': 1 / (266.7 + code), 'G_neg_S': 6.0e-3, 'G_core_load_S': 8.55e-4, 'G_LC_S': 2.88e-3,
            'margin': 1.6 + 0.01 * code, 'margin_f0': 1.604, 'gm_ref_S': 0.01203, 'gds_ref_S': 1.67e-3, 'f_ref_Hz': 1e7, 'gm_f0_S': 0.01201,
            'gload_f0_S': 1.7e-3, 'gain': 0.01203 * (266.7 + code), 'gain_kind': 'gm*Z11', 'gate_ratio': 1.0, 'Q_LC': 15.2, 'Q_loaded': 11.76,
            'C_eff_F': 8.16e-13 - 2e-14 * code, 'L_eff_H': 4.2e-10, 'module_sum_error': 2.9e-13, 'bracket_rel': 1e-3,
            'modes': [{'f0_Hz': f0, 'margin': 1.6 + 0.01 * code}], 'contributions': contributions}


def scan_out(codes, f_eval=None):
    """A result of measure.scan for the fictional design of measure_fakes.facts: the code entries the flow reads
    (compat.scan_record) and the rows of the long table (scan.rows_of), from the same code records."""
    facts = F.facts()
    table = [{'name': 'VDD_SRC', 'nodes': ['VDD', '0'], 'kind': 'vsource'}, {'name': 'VDC_SRC', 'nodes': ['VDC', '0'], 'kind': 'vsource'}]
    entries, rows = [], []
    for index, code in enumerate(codes):
        raw = {'state': {'main': code}}
        if f_eval is not None:
            raw['f_hz'] = f_eval
        point = P.normalize(raw, facts, F.defaults)
        record = F.api_code(engine(code), index=index)
        for m in record['modules'].values():
            m.update({k: v for k, v in next(c for c in engine(code)['contributions'] if c['role'] == m['role']).items() if k in ('C_F', 'L_H')})
        record['devices'] = {'DUT.MN1': {'gm_S': 6.1e-3, 'gds_S': 8.0e-4, 'id_A': 1.25e-3, 'vgs_V': 0.61, 'vds_V': 0.5, 'region': 2},
                             'DUT.MN2': {'gm_S': 6.0e-3, 'gds_S': 8.1e-4, 'id_A': 1.24e-3, 'vgs_V': 0.61, 'vds_V': 0.5, 'region': 2}}
        record['dc_sources'] = {'VDD_SRC': {'i_A': -2.5e-3, 'v_V': 1.0, 'p_W': 2.5e-3 + 1e-5 * code}, 'VDC_SRC': {'i_A': -1e-9, 'v_V': 0.5, 'p_W': 5e-10}}
        for name, row in facts['registers'].items():
            for k, pin in enumerate(reversed(row['pins'])):
                if index == 0:
                    table.append({'name': 'V_%s_%d' % (name, k), 'nodes': [pin, '0'], 'kind': 'vsource'})
                record['dc_sources']['V_%s_%d' % (name, k)] = {'i_A': 0.0, 'v_V': 0.0, 'p_W': 0.0}
        own, _unknown = S.rows_of(record, facts, point, tool=TSL, run_dir='/runs/scan', sources=table)
        rows += own
        entries.append({'key': 'k%d' % code, 'point': point, 'run_dir': '/runs/scan', 'receipt': {'hints': None}, 'receipt_path': None,
                        'status': 'measured', 'failure_class': None, 'cached': False, 'retried': False, 'record': record,
                        'scan': {'api_version': '1.3', 'ports': {'P': 'OUTP', 'N': 'OUTN', 'P2': None, 'N2': None}, 'dc_sources': table},
                        'dc': S.dc_rows(record, facts, {}, table)[1]})
    roles, _ = P.supply_roles(facts)
    return {'rows': rows, 'codes': entries, 'tool': TSL, 'supply_roles': roles, 'fixtures': R._fixtures(rows), 'cancelled': False}


class Pack(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='evidence-table-'))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.project = dict(F.facts()['project'], variant='variant', pdk='demo_a',
                            parameters={'L_scale': 1.0, 'vdc': 0.54, 'vdd': 1.0, 'frequency_guess_ghz': 9.0})


class TankScan(Pack):
    def records(self, out):
        roles = {'port': ['OUTP', 'OUTN'], 'ties': [], 'source': {}}
        recs = MC.scan_records(out, '/runs/scan/design', roles)
        return {c: dict(r, _path='/runs/scan/code%d/loopgain.json' % c) for c, r in recs.items()}

    def test_the_three_files_are_formed_from_the_rows_of_the_scan(self):
        out = scan_out([0, 8, 15])
        records = self.records(out)
        old, new = self.root / 'old', self.root / 'new'
        kw = dict(label='pre0-lo', iteration=0, step='presize', f_hint=8.6e9)
        E.add_tank(old, self.project, records, **kw)                             # the rows as the flow recorded them
        E.add_tank(new, self.project, records, table=E.table_of(out), **kw)      # formed from the long table
        self.assertEqual(read(new, 'tank_scan.csv'), read(old, 'tank_scan.csv'))
        self.assertEqual(read(new, 'tank_scan_modules.csv'), read(old, 'tank_scan_modules.csv'))
        row = read(new, 'tank_scan.csv')[2]
        self.assertEqual((row['code_main'], row['f0_hz'], row['rp_ohm'], row['dc_power_mw']), ('15', '1.46e+10', '281.7', '2.6500005'))
        self.assertEqual((row['g_array_main'], row['share_tank_inductor']), ('0.000577', '61.731694'))
        # the request log says which columns were read from the table: every number the vocabulary has a row for
        log = [q for q in E.requests(new) if q['file'] == 'tank_scan.csv']
        self.assertEqual(len(log), 3)
        taken = set(log[2]['taken'])
        self.assertTrue({'f0_hz', 'f0_lc_hz', 'rp_ohm', 'rp_lc_ohm', 'g_loss_s', 'g_neg_s', 'g_core_load_s', 'margin', 'gm_s', 'gm_rp', 'gm_z21',
                         'z21_ohm', 'gate_drain_ratio', 'q_lc', 'q_loaded', 'c_eff_f', 'l_eff_h', 'dc_power_mw', 'module_sum_error',
                         'g_tank_inductor', 'share_tank_inductor', 'q_tank_inductor', 'l_tank_inductor', 'g_array_main', 'c_array_main',
                         'g_core', 'share_core'} <= taken, sorted(taken))
        # ... and the columns no row holds stay as the flow recorded them
        self.assertFalse(taken & {'margin_f0', 'gds_s', 'gm_f0_s', 'gload_f0_s', 'gain_kind', 'modes', 'bracket_rel', 'samples', 'valid',
                                  'f_hint_hz', 'qsp1_tank_inductor', 'warning', 'design_dir', 'record', 'label'})
        self.assertEqual(row['margin_f0'], '1.604')
        # the operating points of the core devices: the device rows of the scan (the record of the entry lists none)
        self.assertFalse((old / 'tank_scan_devices.csv').exists())
        devices = read(new, 'tank_scan_devices.csv')
        self.assertEqual(len(devices), 6)
        self.assertEqual({k: devices[0][k] for k in ('code_main', 'device', 'gm_s', 'gds_s', 'id_a', 'vgs_v', 'vds_v')},
                         {'code_main': '0', 'device': 'DUT.MN1', 'gm_s': '0.0061', 'gds_s': '0.0008', 'id_a': '0.00125', 'vgs_v': '0.61', 'vds_v': '0.5'})
        self.assertEqual({devices[0][k] for k in ('role', 'drain', 'gate', 'gmbs_s', 'vbs_v', 'region')}, {''})   # not rows of the table
        # the long table holds every row of the scan, with its manifest
        table = R.read(new / E.TABLE)
        self.assertEqual(len(table), len(out['rows']))
        self.assertEqual({r['test'] for r in table}, {'TANK_SCAN'})

    def test_export_forms_the_same_files_from_the_table_alone(self):
        out = scan_out([0, 15])
        new = self.root / 'new'
        E.add_tank(new, self.project, self.records(out), table=E.table_of(out), label='pre0-lo', iteration=0, step='presize', f_hint=8.6e9)
        E.export(new, self.root / 'again')
        for name in ('tank_scan.csv', 'tank_scan_modules.csv', 'tank_scan_devices.csv'):
            self.assertEqual(read(self.root / 'again', name, drop=()), read(new, name, drop=()), name)
        # the table is the source: a value changed there changes the file formed from it
        lines = (new / E.TABLE).read_text().splitlines()
        at = next(i for i, line in enumerate(lines) if ',rp,' in line and '"main":15' in line.replace('""', '"'))
        lines[at] = lines[at].replace('281.7', '300.5')
        (new / E.TABLE).write_text('\n'.join(lines) + '\n')
        E.export(new, self.root / 'changed')
        self.assertEqual([r['rp_ohm'] for r in read(self.root / 'changed', 'tank_scan.csv')], ['266.7', '300.5'])

    def test_a_scan_of_the_earlier_code_appends_as_before(self):
        out = scan_out([0])
        d = self.root / 'old'
        E.add_tank(d, self.project, self.records(out), label='x')
        self.assertFalse((d / E.TABLE).exists() or (d / E.REQUESTS).exists())
        self.assertEqual(len(read(d, 'tank_scan.csv')), 1)


class LoopGainAndCm(Pack):
    def test_the_loop_gain_row_is_formed_from_the_rows_of_its_scan(self):
        out = scan_out([8], f_eval=1.18e10)
        res = engine(8)
        g = {'gm_loop': res['gain'], 'gain_label': 'gm*Rp', 'n': 1.0, 'gm_z21': res['gain'], 'z21_ohm': res['Rp_loaded_ohm'],
             'gm_rp': 0.01203 * res['Rp_loaded_ohm'], 'margin': res['margin'], 'rp_ohm': res['Rp_loaded_ohm'], 'valid': True, 'port': ['OUTP', 'OUTN'],
             'merged': [], 'class': 'ok', 'path': '/runs/d008/gain/loopgain.json', 'method': 'Tank Scan Lab through measure.scan at a given frequency'}
        old, new = self.root / 'old', self.root / 'new'
        E.add_loopgain(old, self.project, g, f_hz=1.18e10, label='base-m8')
        ref = E.table_add(new, out['rows'], out['supply_roles'], out['fixtures'])
        self.assertEqual(ref, [0, len(out['rows'])])
        E.add_loopgain(new, self.project, g, f_hz=1.18e10, label='base-m8', slices=[ref])
        self.assertEqual(read(new, 'loopgain.csv'), read(old, 'loopgain.csv'))
        log = E.requests(new)[-1]
        self.assertEqual((log['file'], log['key'], log['rows']), ('loopgain.csv', g['path'], [ref]))
        self.assertEqual(sorted(log['taken']), ['gm_loop', 'gm_rp', 'margin', 'n', 'rp_ohm', 'z21_ohm'])
        self.assertEqual(read(new, 'loopgain.csv')[0]['f_hz'], '1.18e+10')          # the evaluation frequency: a setting of the scan
        E.export(new, self.root / 'again')
        self.assertEqual(read(self.root / 'again', 'loopgain.csv', drop=()), read(new, 'loopgain.csv', drop=()))
        # asked again for the same record (a later step): another row from the same rows of the table
        E.add_loopgain(new, self.project, g, f_hz=1.18e10, label='pvt-m8', slices=[ref])
        self.assertEqual(len(R.read(new / E.TABLE)), len(out['rows']))
        self.assertEqual([r['gm_loop'] for r in read(new, 'loopgain.csv')], ['3.304641'] * 2)

    def test_the_cm_table_goes_to_the_long_table_and_the_file_is_formed_from_it(self):
        table = {'mode': 'cm', 'rows': [{'aux': a, 'f0_est_hz': 9.0e9 - 2e7 * a, 'passive': {'z_ohm': 40.0 + a, 'phase_deg': -80.0 + 10 * a, 'peaks': []}}
                                        for a in (6, 7, 8)]}
        old, new = self.root / 'old', self.root / 'new'
        E.add_cm(old, self.project, table, label='base-m10', path='/runs/d003/cmtest/cmtable.json')
        E.add_cm(new, self.project, table, label='base-m10', path='/runs/d003/cmtest/cmtable.json', facts=F.facts())
        self.assertEqual(read(new, 'cm.csv'), read(old, 'cm.csv'))
        rows = R.read(new / E.TABLE)
        self.assertEqual({r['test'] for r in rows}, {'CM2F_AC'})
        self.assertEqual(sorted({r['metric'] for r in rows}), ['f0_est', 'z2f_passive'])
        one = R.metrics(rows, design_id='a' * 64, test='CM2F_AC', state={'main': 10, 'aux': 7}, fidelity='design')
        self.assertEqual((one['f0_est'], one[('z2f_passive', 'cm', 'mag')], one[('z2f_passive', 'cm', 'phase')]), (8.86e9, 47.0, -10.0))
        self.assertEqual({r['params']['f_ref_hz'] for r in rows if r['state']['aux'] == 7}, {8.86e9})
        self.assertEqual([sorted(q['taken']) for q in E.requests(new)], [['f0_est_hz', 'passive_phase_deg', 'passive_z_ohm']] * 3)
        E.export(new, self.root / 'again')
        self.assertEqual(read(self.root / 'again', 'cm.csv', drop=()), read(new, 'cm.csv', drop=()))


class PvtPoints(Pack):
    def test_a_point_takes_its_numbers_from_the_rows_of_its_measurements(self):
        d = self.root / 'new'
        base = dict(design_id='a' * 64, structure='family/variant', pdk='demo_a', test='OSC_HB', backend='spectre', view='schematic',
                    fidelity='design', state={'main': 0, 'aux': 3}, process='ss', temp_c=80.0, supplies={'VDD': 0.95}, corner='H1')
        osc = [R.row(metric='f0', value=7.9e9, **base), R.row(metric='power', value=3.1e-3, **base),
               R.row(metric='amp_diff_peak', value=0.83, **base)]
        result = {'status': 'measured', 'path': '/runs/d011-pvt-H1/sim', 'registers': {'main': {'bits': 4, 'value': 0}, 'aux': {'bits': 4, 'value': 3}},
                  'metrics': {'frequency_hz': 7.9e9, 'power_mw': 3.1, 'amplitude_diff_peak_v': 0.83, 'noise_simulated': False}}
        E.add_hb(d, self.project, result, label='pvt-H1', step='pvt', table={'rows': osc, 'supply_roles': {'VDD': 'core'}, 'fixtures': {}})
        out = scan_out([0], f_eval=7.9e9)
        ref = E.table_add(d, out['rows'], out['supply_roles'], out['fixtures'])
        gain = engine(0)['gain']
        g = {'gm_loop': gain, 'gain_label': 'gm*Rp', 'n': 1.0, 'z21_ohm': 266.7, 'gm_rp': gain, 'margin': 1.6, 'rp_ohm': 266.7, 'valid': True,
             'class': 'ok', 'path': '/runs/d011-pvt-H1/gain/loopgain.json', 'method': 'Tank Scan Lab through measure.scan at a given frequency'}
        E.add_loopgain(d, self.project, g, f_hz=7.9e9, label='pvt-H1', slices=[ref])
        point = {'point': 'H1', 'code': 0, 'aux': 3, 'corner': 'ss', 'temp_c': 80, 'vdd_pct': -5, 'vdd': 0.95, 'vdc': 0.51, 'status': 'measured',
                 'f_hz': 7.9e9, 'f_tt_hz': 8.1e9, 'power_mw': 3.1, 'amp_diff_peak_v': 0.83, 'gain': gain, 'gain_tt0': 3.9, 'ratio': gain / 3.9,
                 'gain_min': 2.5, 'tr_target': 44.0, 'tt_tr_pct': 51.2, 'band_tr_pct': 38.5, 'band_ok': True,
                 'result': '/runs/d011-pvt-H1/sim/result.json', 'gain_record': g['path'], 'gain_method': g['method'], 'label': 'base'}
        old = self.root / 'old'
        E.add_pvt(old, self.project, [point])
        E.add_pvt(d, self.project, [point], table_dir=d)
        self.assertEqual(read(d, 'pvt_points.csv'), read(old, 'pvt_points.csv'))
        log = E.requests(d)[-1]
        self.assertEqual((log['file'], sorted(log['taken'])), ('pvt_points.csv', ['amp_diff_peak_v', 'f_hz', 'gain', 'power_mw']))
        self.assertEqual(log['refs'], [g['path'], '/runs/d011-pvt-H1/sim/result.json'])
        # the tuning ranges and the ratio of a PVT step are derived over its points by the flow: not rows of a measurement
        self.assertEqual({k: read(d, 'pvt_points.csv')[0][k] for k in ('tt_tr_pct', 'band_tr_pct', 'tr_target')},
                         {'tt_tr_pct': '51.2', 'band_tr_pct': '38.5', 'tr_target': '44'})
        E.export(d, self.root / 'again')
        for name in ('hb.csv', 'loopgain.csv', 'pvt_points.csv'):
            self.assertEqual(read(self.root / 'again', name, drop=()), read(d, name, drop=()), name)
        # a point measured by the earlier code (no request of that name): the row as the flow recorded it
        E.add_pvt(d, self.project, [dict(point, result='/runs/old/sim/result.json', gain_record=None, f_hz=8.0e9)], table_dir=d)
        self.assertEqual(read(d, 'pvt_points.csv')[1]['f_hz'], '8e+09')
        self.assertEqual(len(E.requests(d)), 3)


class HbThroughTheExecutor(Harness):
    """hb.csv of a cell: autosize.Executor on both paths (the harness of test_measure_osc)."""

    def run_both(self, requests, **plan):
        packs = {}
        for names in ('', 'osc'):
            self.plan = {int(k[1:]): v for k, v in plan.items()}
            ex = self.executor(names)
            results = [ex.measure(p, label, noise=noise) for p, label, noise in requests]
            packs[names] = (ex, results)
        return packs[''], packs['osc']

    def test_the_file_of_both_paths_is_the_same_and_is_a_view_of_the_table(self):
        requests = [(self.at(0, guess=7.0e9), 'code0', True), (self.at(15, aux=3, guess=12.1e9), 'code15', True),
                    (self.at(8), 'base-i0', False), (self.at(3), 'base-i1', True), (self.at(4), 'base-i2', True)]
        (old, _ro), (new, results) = self.run_both(requests, m3=['no_osc'], m4=['steady'])
        keep = lambda ex: [{k: (v.split('; see ')[0] if k == 'error' else v) for k, v in row.items() if k not in ('result', 'dc_power_mw')}
                           for row in read(ex.workdir / 'evidence', 'hb.csv')]
        self.assertEqual(keep(new), keep(old))
        self.assertFalse((old.workdir / 'evidence' / E.TABLE).exists())                 # the earlier path keeps no table
        d = new.workdir / 'evidence'
        table = R.read(d / E.TABLE)
        self.assertEqual({r['test'] for r in table}, {'OSC_PN', 'OSC_HB'})
        log = E.requests(d)
        self.assertEqual([q['file'] for q in log], ['hb.csv'] * 5)
        self.assertEqual(sorted(log[0]['taken']), ['amp_diff_peak_v', 'f_hz', 'fom_1m', 'pn_100k', 'pn_10k', 'pn_10m', 'pn_1m', 'power_mw'])
        self.assertEqual(sorted(log[2]['taken']), ['amp_diff_peak_v', 'f_hz', 'power_mw'])          # HB only
        self.assertEqual(log[3]['taken'], [])                                                       # a failed point has no numbers
        self.assertEqual(log[0]['key'], str(Path(results[0]['path']) / 'result.json'))
        # the rows of a point whose steady state was not confirmed (SPCRTRF-15310) are flagged
        rows = E.read_slices(d, log[4]['rows'], table)
        self.assertEqual({r['flags'] for r in rows}, {'warned'})
        self.assertEqual({r['flags'] for r in E.read_slices(d, log[0]['rows'], table)}, {None})
        E.export(d, self.root / 'again')
        self.assertEqual(read(self.root / 'again', 'hb.csv', drop=()), read(d, 'hb.csv', drop=()))

    def test_a_15311_point_is_measured_for_the_flow_and_flagged_in_the_table(self):
        requests = [(self.at(5, guess=8.7e9), 'code5', True), (self.at(6, guess=9.0e9), 'code6', True)]
        (old, old_results), (new, results) = self.run_both(requests, m5=['unsteady'])
        self.assertEqual([r['status'] for r in results], ['measured', 'measured'])       # as the earlier design measurement read it
        self.assertEqual([r['status'] for r in old_results], ['measured', 'measured'])
        d = new.workdir / 'evidence'
        log, table = E.requests(d), R.read(d / E.TABLE)
        late, clean = E.read_slices(d, log[0]['rows'], table), E.read_slices(d, log[1]['rows'], table)
        self.assertEqual({r['flags'] for r in late}, {'warned unsteady'})                # every row of the point, never a clean one
        self.assertEqual({(r['qualified'], r['failure_class']) for r in late}, {(False, 'steady_state')})
        self.assertEqual({r['flags'] for r in clean}, {None})
        self.assertEqual({(r['qualified'], r['failure_class']) for r in clean}, {(True, None)})
        # the power and the figures of merit the flow read are rows of the point too (the test leaves them out of a failed point)
        have = {(r['metric'], (r['qual'] or {}).get('offset_hz')) for r in late if r['value'] is not None}
        self.assertTrue({('power', None), ('fom', 1e6), ('fom', 1e4), ('f0', None), ('pn', 1e6)} <= have)
        m = results[0]['metrics']
        self.assertAlmostEqual(next(r['value'] for r in late if r['metric'] == 'power') * 1e3, m['power_mw'], places=12)
        self.assertAlmostEqual(next(r['value'] for r in late if r['metric'] == 'fom' and r['qual']['offset_hz'] == 1e6), m['fom_1000000_db'], places=9)
        # hb.csv: the same row on both paths, every number from the table
        self.assertEqual(sorted(log[0]['taken']), ['amp_diff_peak_v', 'f_hz', 'fom_1m', 'pn_100k', 'pn_10k', 'pn_10m', 'pn_1m', 'power_mw'])
        strip = lambda ex: [{k: v for k, v in row.items() if k not in ('result', 'dc_power_mw')} for row in read(ex.workdir / 'evidence', 'hb.csv')]
        self.assertEqual(strip(new), strip(old))
        self.assertIn('HB_STEADY_STATE_FAILED', ' '.join(results[0]['entry_warnings']))

    def test_the_dc_power_of_a_failed_point_completes_its_row(self):
        ex = self.executor('osc')
        self.plan = {3: ['no_osc']}
        r = ex.measure(self.at(3), 'base-i1', noise=True)
        self.assertEqual(r['status'], 'failed')
        d = ex.workdir / 'evidence'
        self.assertEqual(read(d, 'hb.csv')[0]['dc_power_mw'], '')
        facts = P.design_facts(r['_generated'])
        row = R.row(metric='power_dc', value=1.3927e-3, design_id=facts['design_id'], test='TANK_SCAN', backend='tsl', view='schematic',
                    fidelity='design', state={'main': 3})
        scan = {'rows': [row], 'codes': [{}], 'supply_roles': {}, 'fixtures': {'TANK_SCAN': {'type': 'dut'}}}
        with mock.patch('vco_studio.measure.scan.scan', lambda *a, **k: scan), mock.patch.object(MC, 'dc_power_mw', lambda entry: 1.3927), \
                mock.patch.object(A, '_entry_tools', lambda name: None):
            self.assertEqual(ex.dc_power(r), 1.3927)
        self.assertEqual(read(d, 'hb.csv')[0]['dc_power_mw'], '1.3927')                   # the power_dc row of the scan
        self.assertEqual(R.read(d / E.TABLE)[-1]['metric'], 'power_dc')
        self.assertEqual(E.requests(d)[-1]['update'], str(Path(r['path']) / 'result.json'))
        E.export(d, self.root / 'again')
        self.assertEqual(read(self.root / 'again', 'hb.csv', drop=()), read(d, 'hb.csv', drop=()))


class Columns(unittest.TestCase):
    def test_the_columns_read_from_the_table(self):
        got = {name: sorted(E.table_columns(name)) for name in E.FILES}
        self.assertEqual(got['hb.csv'], ['amp_diff_peak_v', 'dc_power_mw', 'f_hz', 'fom_1m', 'pn_100k', 'pn_10k', 'pn_10m', 'pn_1m', 'power_mw'])
        self.assertEqual(got['loopgain.csv'], ['gm_loop', 'gm_rp', 'margin', 'n', 'rp_ohm', 'z21_ohm'])
        self.assertEqual(got['cm.csv'], ['f0_est_hz', 'passive_phase_deg', 'passive_z_ohm'])
        self.assertEqual(got['pvt_points.csv'], ['amp_diff_peak_v', 'f_hz', 'gain', 'power_mw'])
        self.assertEqual(got['tank_scan_modules.csv'], ['b_s', 'c_f', 'g_s', 'l_h', 'q', 'share_pct'])
        self.assertEqual(got['tank_scan_devices.csv'], ['gds_s', 'gm_s', 'id_a', 'vds_v', 'vgs_v'])
        self.assertEqual(len(got['tank_scan.csv']), 19 + 5 * len(E.CATEGORIES))
        spec = E.table_columns('hb.csv')
        self.assertEqual((spec['power_mw']['metric'], spec['power_mw']['factor']), ('power', 1e-3))
        self.assertEqual((spec['dc_power_mw']['metric'], spec['fom_1m']['qual']), ('power_dc', {'offset_hz': 1e6}))
        self.assertEqual(E.table_columns('tank_scan.csv')['share_array_main'], {'metric': 'mod_share', 'factor': 1e-2, 'qual': {}, 'module': 'bank'})


if __name__ == '__main__':
    unittest.main()
