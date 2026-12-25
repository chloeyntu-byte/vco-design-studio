"""MCO variable profile (vco_studio/kernel/mco_profile.py, ds.mco_variables.v1) on two trimmed native exports of the
hegazi/tail structure: a split hierarchy (MOM caps, separate switch master) and a flat one (MIM caps, ideal fixed caps,
a binding without limits). Device and library names of the fixtures are placeholders."""
import copy
import json
import math
import shutil
import tempfile
import unittest
from pathlib import Path

import fixture_env  # noqa: F401 - no user site / packs

from vco_studio.kernel import mco_profile

FIX = Path(__file__).parent / 'fixtures' / 'mco_profile'
SPLIT, FLAT, REPLICATE = FIX / 'hegazi_tail_split', FIX / 'hegazi_tail_flat', FIX / 'hegazi_tail_replicate'


def by_id(doc):
    return {v['id']: v for v in doc['variables']}


def groups(doc):
    out = {}
    for v in doc['variables']:
        if v.get('link_group'):
            out.setdefault(v['link_group'], []).append(v)
    return out


def steps(v):
    lo, hi, st = float(v['min']), float(v['max']), float(v['step'])
    return (hi - lo) / st, (float(v['value']) - lo) / st


class SplitExport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.doc = mco_profile.build(SPLIT / 'native')
        cls.v = by_id(cls.doc)

    def test_schema_and_design(self):
        d = self.doc['design']
        self.assertEqual(self.doc['schema'], 'ds.mco_variables.v1')
        self.assertEqual((d['family'], d['variant'], d['layout']), ('hegazi', 'tail', 'split'))
        self.assertEqual((d['dut_library'], d['dut_cell']), ('PILOT_LIB', 'HZ_SPLIT'))
        self.assertEqual(d['path_aliases']['Active_TOP/GM/MN1'], 'GM/MN1')

    def test_expected_variable_set(self):
        devices = {(v['path'], v['param']) for v in self.doc['variables'] if v['kind'] == 'instance'}
        expected = {('/Active_TOP/GM/' + m, p) for m in ('MN1', 'MN2') for p in ('wr', 'nr', 'lr')}
        expected |= {('/Active_TOP/ISRC/MB', p) for p in ('wr', 'nr', 'lr')}
        expected |= {('/Active_TOP/ISRC/CB', p) for p in ('nv', 'nh')} | {('/Active_TOP/C0', p) for p in ('nv', 'nh')}
        for k in range(4):
            main, aux = '/Active_TOP/CT_MAIN/IB%d/' % k, '/Active_TOP/CT_AUX/IB%d/' % k
            expected |= {(main + c, p) for c in ('CP', 'CN') for p in ('nv', 'nh')}
            expected |= {(main + 'MSW', p) for p in ('w', 'fingers')} | {(main + r, 'w') for r in ('RBP', 'RBN')}
            expected |= {(aux + 'CP', p) for p in ('nv', 'nh')} | {(aux + 'MSW', p) for p in ('w', 'fingers')}
            expected |= {(aux + 'RBP', 'w')}
        self.assertEqual(devices, expected)
        self.assertFalse([v for v in self.doc['variables'] if '/INV' in v['id'] or 'DECAP' in v['id']
                          or 'Passive_TOP' in v['id']])
        skipped = ' '.join(s['what'] + ' ' + s['reason'] for s in self.doc['skipped'])
        for what in ('/Passive_TOP/L_TANK', '/Active_TOP/DECAP', '/Active_TOP/CT_MAIN/IB0/INV'):
            self.assertIn(what, skipped)

    def test_cdf_names_masters_and_derived(self):
        mn1 = self.v['/Active_TOP/GM/MN1:wr']
        self.assertEqual((mn1['master_library'], mn1['master_cell'], mn1['cell'], mn1['instance']),
                         ('pdklib', 'nmos_core', 'HZ_SPLIT_GM', 'MN1'))
        self.assertEqual((mn1['value'], mn1['unit'], mn1['canonical']), ('2e-06', 'm', 'w'))
        self.assertIn('totalW', mn1['derived'])
        sw = self.v['/Active_TOP/CT_MAIN/IB3/MSW:fingers']
        self.assertEqual((sw['master_cell'], sw['value'], sw['role']), ('nsw_lvt', '32', 'bank.main.switch'))
        self.assertIn('as', sw['derived'])
        self.assertEqual(self.v['/Active_TOP/CT_MAIN/IB0/RBP:w']['derived'], ['sumW'])

    def test_pairs_and_bit_links(self):
        g = groups(self.doc)
        self.assertEqual({v['instance'] for v in g['GM.MN1.wr']}, {'MN1', 'MN2'})
        self.assertEqual([v['link_ratio'] for v in g['GM.MN1.wr']], [1.0, 1.0])
        caps = g['main.CP.nv']
        self.assertEqual(len(caps), 8)                       # CP and CN of 4 bits (replicated unit, m = 2^k)
        self.assertEqual(caps[0]['path'], '/Active_TOP/CT_MAIN/IB0/CP')
        self.assertEqual({v['link_ratio'] for v in caps}, {1.0})
        self.assertEqual({v['bank']['bit'] for v in caps}, {0, 1, 2, 3})
        self.assertEqual(len(g['main.RBP.w']), 8)            # RBP / RBN mirrors and every bit
        aux = g['aux.MSW.fingers']
        self.assertEqual([v['link_ratio'] for v in aux], [1.0, 2.0, 4.0, 8.0])
        self.assertEqual([v['step'] for v in aux], ['1', '2', '4', '8'])
        self.assertEqual(len(g['aux.CP.nh']), 4)
        for name in ('ISRC/MB', 'ISRC/CB', 'C0'):
            self.assertTrue(all(v['link_group'] is None for v in self.doc['variables'] if name in v['id']))

    def test_ranges_on_grid_with_equal_steps(self):
        for name, members in groups(self.doc).items():
            counts = set()
            for v in members:
                if v['step'] is None:
                    continue
                n, at = steps(v)
                self.assertAlmostEqual(n, round(n), 6, v['id'])
                self.assertAlmostEqual(at, round(at), 6, v['id'])
                counts.add(round(n))
            self.assertLessEqual(len(counts), 1, name)
        for v in self.doc['variables']:
            self.assertLessEqual(float(v['min']), float(v['value']))
            self.assertLessEqual(float(v['value']), float(v['max']))
            if v.get('canonical') in ('nv', 'nh'):
                self.assertEqual(v['step'], '2')
                self.assertEqual(int(v['min']) % 2, 0)
                self.assertGreaterEqual(int(v['min']), 6)
                self.assertLessEqual(int(v['max']), 288)
        mn1 = self.v['/Active_TOP/GM/MN1:wr']
        self.assertEqual((mn1['min'], mn1['max'], mn1['step'], mn1['value_type']), ('1e-06', '4e-06', '1e-08', 'real'))
        lr = self.v['/Active_TOP/GM/MN1:lr']
        self.assertEqual((lr['min'], lr['max']), ('6e-08', '1.2e-07'))       # clipped to the binding limit
        nr = self.v['/Active_TOP/ISRC/MB:nr']
        self.assertEqual((nr['min'], nr['max'], nr['value_type']), ('14', '32', 'int'))
        # bit 3 is at the fingers limit: the shared base range cannot grow; non-integer ratios -> continuous
        sw = groups(self.doc)['main.MSW.fingers']
        self.assertTrue(all(v['step'] is None for v in sw))
        self.assertTrue(any('main.MSW.fingers' in w for w in self.doc['warnings']))
        self.assertLessEqual(max(float(v['max']) for v in sw), 32 + 1e-9)

    def test_default_selection_and_callback_note(self):
        for name, members in groups(self.doc).items():
            expected = not name.endswith('.fingers')
            self.assertEqual({v['default_selected'] for v in members}, {expected}, name)
        self.assertTrue(self.v['VDC']['default_selected'])
        self.assertTrue(self.v['/Active_TOP/ISRC/MB:wr']['default_selected'])
        self.assertIn('redundant', self.v['/Active_TOP/CT_MAIN/IB0/MSW:fingers']['reason'])
        self.assertIn('totalW', self.v['/Active_TOP/GM/MN1:wr']['note'])
        self.assertTrue(any('without the PDK CDF callbacks' in w for w in self.doc['warnings']))

    def test_vdc_and_effects(self):
        vdc = self.v['VDC']
        self.assertEqual((vdc['kind'], vdc['value'], vdc['min'], vdc['max']), ('design_variable', '0.54', '0.2', '1'))
        self.assertEqual(self.v['/Active_TOP/GM/MN1:wr']['role'], 'gm.mos')
        self.assertIn('loop_gain', self.v['/Active_TOP/GM/MN1:wr']['effects'])
        self.assertEqual(self.v['/Active_TOP/ISRC/MB:wr']['role'], 'bias.mos')
        self.assertIn('power', self.v['/Active_TOP/ISRC/MB:wr']['effects'])
        self.assertEqual(self.v['/Active_TOP/C0:nv']['role'], 'tank.cap')
        self.assertEqual(self.v['/Active_TOP/ISRC/CB:nv']['role'], 'bias.cap')
        self.assertIn('f0', self.v['/Active_TOP/CT_MAIN/IB0/CP:nv']['effects'])

    def test_registers(self):
        main, aux = self.doc['registers']
        self.assertEqual((main['variable'], main['bits'], main['all_caps_on_code'], main['all_caps_off_code'],
                          main['center_code']), ('MAIN_CODE', 4, 0, 15, 8))
        self.assertEqual(main['active_level'], 'low')
        self.assertIn('circuit', main['active_level_basis'])
        self.assertEqual((aux['variable'], aux['follows'], aux['all_caps_on_code'], aux['center_code']),
                         ('AUX_CODE', 'main', 0, 8))

    def test_spec_null_without_a_spec(self):
        spec = self.doc['spec']
        self.assertIsNone(spec['f_lo_hz'])
        self.assertIsNone(spec['fom_targets_db']['1000000'])
        self.assertIn('no spec', spec['source'])


class FlatExport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.doc = mco_profile.build(FLAT / 'native')
        cls.v = by_id(cls.doc)

    def test_bindings_differ(self):
        self.assertEqual(self.doc['design']['layout'], 'flat')
        c0 = self.v['/C0:c']                                 # ideal fixed capacitor of a binding without MOM
        self.assertEqual((c0['master_library'], c0['master_cell'], c0['step']), ('analogLib', 'cap', None))
        self.assertEqual(self.v['/ISRC/CB:c']['role'], 'bias.cap')
        cp = groups(self.doc)['main.CP.lt']
        self.assertEqual([v['link_ratio'] for v in cp], [1.0, 1.0, 2.0, 2.0, 4.0, 4.0, 4.0, 4.0])
        self.assertEqual(cp[0]['master_cell'], 'mim_cap')
        self.assertLessEqual(float(cp[-1]['max']), 1e-4 * (1 + 1e-9))       # bit 3 member inside the PDK lt maximum
        self.assertEqual(groups(self.doc)['main.MSW.fingers'][3]['value'], '48')
        self.assertEqual({v['instance'] for v in groups(self.doc)['GM.MN1.wr']}, {'MN1', 'MN2'})
        self.assertIn('/GM/MN1:wr', self.v)

    def test_missing_limits_warn(self):
        self.assertTrue(any('declares no limits' in w for w in self.doc['warnings']))

    def test_registers(self):
        main = self.doc['registers'][0]
        self.assertEqual((main['all_caps_on_code'], main['all_caps_off_code'], main['center_code'], main['default']),
                         (0, 15, 8, 5))


class Inputs(unittest.TestCase):
    def test_spec_lut_and_fom_targets(self):
        spec = {'pdk': 'x', 'frequency_band_hz': [9e9, 11e9], 'power_max_mw': 2,
                'pn_targets_dbc_hz': {'1000000': -110, '1e7': -132}}
        lut = {'schema': 'vco.lut.v1', 'registers': {'main': 4, 'aux': 4},
               'rows': [{'main': 0, 'aux': 7}, {'main': 8, 'aux': 3}, {'main': 15, 'aux': 1}]}
        doc = mco_profile.build(SPLIT / 'native', spec=spec, lut=lut)
        s = doc['spec']
        self.assertEqual((s['f_lo_hz'], s['f_hi_hz'], s['p_max_w']), (9e9, 11e9, 0.002))
        self.assertAlmostEqual(s['fom_targets_db']['1000000'], 110 + 20 * math.log10(1e10 / 1e6) - 10 * math.log10(2), 3)
        self.assertIsNotNone(s['fom_targets_db']['10000000'])
        self.assertIsNone(s['fom_targets_db']['100000'])
        self.assertIsNone(s['swing_min_v'])
        self.assertEqual(doc['registers'][0]['lut'], {'0': {'AUX_CODE': 7}, '8': {'AUX_CODE': 3}, '15': {'AUX_CODE': 1}})
        band = mco_profile.build(SPLIT / 'native', spec={'center_hz': 1e10, 'tr_min_pct': 20, 'power_max_mw': 1})['spec']
        self.assertAlmostEqual(band['f_lo_hz'], 9e9)
        self.assertAlmostEqual(band['f_hi_hz'], 11e9)

    def _copy(self, src):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        dst = tmp / src.name
        shutil.copytree(src, dst)
        return dst

    def test_bias_table_skips_vdc(self):
        d = self._copy(SPLIT)
        project = json.loads((d / 'project.json').read_text())
        project['bias_table'] = {'param': 'vdc', 'register': 'main', 'codes': [0, 8], 'values': [0.5, 0.55]}
        (d / 'project.json').write_text(json.dumps(project))
        doc = mco_profile.build(d / 'native')
        self.assertNotIn('VDC', by_id(doc))
        self.assertTrue(any(s['what'] == 'VDC' and 'MAIN_CODE' in s['reason'] for s in doc['skipped']))

    def test_active_high_bank_flips_codes(self):
        d = self._copy(SPLIT)
        path = d / 'native' / 'packaged-graph.json'
        graph = json.loads(path.read_text())
        for sub in graph['subcircuits']:
            for inst in sub['instances']:
                if inst['name'] == 'MSW':
                    inst['nodes']['g'] = 'SW'                # switch gate on the bit pin: no inverter
        path.write_text(json.dumps(graph))
        regs = mco_profile.build(d / 'native')
        main = regs['registers'][0]
        self.assertEqual((main['active_level'], main['all_caps_on_code'], main['all_caps_off_code']), ('high', 15, 0))
        self.assertTrue(any('differs from the declared' in w for w in regs['warnings']))

    def test_write_records_receipt_and_cli(self):
        d = self._copy(SPLIT)
        path, doc, entry = mco_profile.write(d / 'native')
        self.assertEqual(path, d / 'native' / mco_profile.FILE)
        from vco_studio.kernel import receiptio
        receipt = receiptio.load(d / 'native' / 'native-receipt.json')
        self.assertEqual(receipt['mco_variables']['path'], str(path))
        self.assertEqual(receipt['mco_variables']['variables'], len(doc['variables']))
        again = mco_profile.find_design(d / 'native', receipt)
        self.assertEqual(again, d)

    def test_attach_never_raises(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        receipt = {'status': 'verified'}
        mco_profile.attach(receipt, tmp, None)
        self.assertNotIn('mco_variables', receipt)
        self.assertTrue(any('mco-variables.json not written' in w for w in receipt['warnings']))

    def test_attach_with_in_memory_receipt(self):
        d = self._copy(SPLIT)
        receipt = json.loads((d / 'native' / 'native-receipt.json').read_text())
        on_disk = copy.deepcopy(receipt)
        mco_profile.attach(receipt, d / 'native', d)
        self.assertTrue((d / 'native' / mco_profile.FILE).is_file())
        self.assertEqual(receipt['mco_variables']['design_dir'], str(d))
        # attach leaves the receipt file to the exporter
        self.assertEqual(json.loads((d / 'native' / 'native-receipt.json').read_text()), on_disk)


class ReplicateExport(unittest.TestCase):
    """bank_style replicate: every bit instantiates one unit cell -> one master-scope row per unit parameter."""

    @classmethod
    def setUpClass(cls):
        cls.doc = mco_profile.build(REPLICATE / 'native')

    def test_master_scope_rows(self):
        self.assertEqual(self.doc['status'], 'complete')
        masters = [v for v in self.doc['variables'] if v['kind'] == 'master']
        got = {(v['implementation_cell'], v['implementation_instance'], v['name']) for v in masters}
        main, aux = 'HZ_REP_CTU_MAIN', 'HZ_REP_CTU_AUX'
        expected = {(main, i, p) for i in ('CP', 'CN') for p in ('nv', 'nh')}
        expected |= {(main, 'MSW', 'w'), (main, 'MSW', 'fingers'), (main, 'RBP', 'w'), (main, 'RBN', 'w')}
        expected |= {(aux, 'CP', 'nv'), (aux, 'CP', 'nh'), (aux, 'MSW', 'w'), (aux, 'MSW', 'fingers'), (aux, 'RBP', 'w')}
        self.assertEqual(got, expected)
        for v in masters:
            self.assertEqual((v['implementation_library'], v['implementation_view'], v['occurrences']),
                             ('PILOT_REP', 'schematic', 15))
            key = json.dumps(['master', 'PILOT_REP', v['implementation_cell'], 'schematic', v['implementation_instance'],
                              v['name']], separators=(',', ':'))
            self.assertEqual(v['parameter_id'], 'm_' + __import__('hashlib').sha1(key.encode()).hexdigest())
            self.assertEqual(v['id'], v['parameter_id'])
            self.assertTrue(v['bank']['unit_cell'])
        # no per-copy rows; P/N pairs inside the unit cell are linked, no cross-bit links
        self.assertFalse([v for v in self.doc['variables'] if v['kind'] == 'instance' and '/CT_' in v['path']])
        g = groups(self.doc)
        self.assertEqual({v['implementation_instance'] for v in g['main.CP.nv']}, {'CP', 'CN'})
        self.assertEqual({v['implementation_instance'] for v in g['main.RBP.w']}, {'RBP', 'RBN'})
        self.assertTrue(all(len(m) == 2 for name, m in g.items() if name.startswith(('main.', 'aux.'))))
        sw = {v['name']: v['default_selected'] for v in masters if v['implementation_cell'] == main
              and v['implementation_instance'] == 'MSW'}
        self.assertEqual(sw, {'w': True, 'fingers': False})

    def test_shared_helpers_still_skipped(self):
        inv = [s for s in self.doc['skipped'] if '_INV' in s['what']]
        self.assertEqual(len(inv), 1)                        # one entry for the shared driver cell
        self.assertIn('instantiated', inv[0]['reason'])
        self.assertTrue(any(s['what'] == 'VDC' for s in self.doc['skipped']))    # per-code bias table
        self.assertEqual(self.doc['registers'][0]['all_caps_on_code'], 0)


class MissingDesign(unittest.TestCase):
    def _native_only(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        shutil.copytree(REPLICATE / 'native', tmp / 'chain' / 'export')
        return tmp / 'chain' / 'export'

    def test_incomplete_status_and_cli_exit(self):
        import argparse
        from vco_studio.cli import EXIT_ERROR, EXIT_OK
        export = self._native_only()
        doc = mco_profile.build(export)
        self.assertEqual(doc['status'], 'incomplete')
        self.assertTrue(any('--design' in e for e in doc['errors']))
        args = argparse.Namespace(command='mco-variables', export_dir=str(export), design=None, spec=None, lut=None,
                                  output=None, no_receipt=True)
        out, code = mco_profile.cli_dispatch(args)
        self.assertEqual((out['status'], code), ('incomplete', EXIT_ERROR))
        args.design = str(REPLICATE)
        out, code = mco_profile.cli_dispatch(args)
        self.assertEqual((out['status'], code), ('ok', EXIT_OK))

    def test_hook_records_incomplete_without_blocking(self):
        export = self._native_only()
        receipt = json.loads((export / 'native-receipt.json').read_text())
        mco_profile.attach(receipt, export, None)
        self.assertEqual(receipt['mco_variables']['status'], 'incomplete')
        self.assertTrue(any('incomplete' in w for w in receipt['warnings']))
        self.assertEqual(json.loads((export / mco_profile.FILE).read_text())['status'], 'incomplete')


class ExportHook(unittest.TestCase):
    def test_native_export_writes_the_profile_for_another_family(self):
        from vco_studio.kernel import catalog, generator, native
        for style in ('scaled', 'replicate_mcap'):
            with self.subTest(style=style):
                p = catalog.default_project('class_b', 'nmos', None, naming='v1')
                p.update(bank_style=style, registers={'main': {'bits': 3, 'value': 0}})
                tmp = Path(tempfile.mkdtemp())
                self.addCleanup(shutil.rmtree, tmp, True)
                generator.generate(p, tmp / 'g')
                receipt = native.export_generated(tmp / 'g', {'library': 'example_output', 'cell': 'vco'}, tmp / 'n')
                self.assertEqual(receipt['status'], 'prepared')
                self.assertIn('mco_variables', receipt, receipt.get('warnings'))
                self.assertFalse((tmp / 'n' / 'native-receipt.json').exists())     # a dry export writes no receipt
                doc = json.loads((tmp / 'n' / mco_profile.FILE).read_text())
                self.assertEqual((doc['design']['family'], doc['design']['variant']), ('class_b', 'nmos'))
                roles = {v['role'] for v in doc['variables']}
                self.assertIn('gm.mos', roles)
                self.assertTrue({'bank.main.cap', 'bank.main.switch'} <= roles, roles)
                main = doc['registers'][0]
                self.assertEqual((main['bits'], main['center_code']), (3, 4))
                self.assertEqual({main['all_caps_on_code'], main['all_caps_off_code']}, {0, 7})
                for members in groups(doc).values():
                    counts = {round(steps(v)[0]) for v in members if v['step'] is not None}
                    self.assertLessEqual(len(counts), 1)


if __name__ == '__main__':
    unittest.main()
