"""Device parameter recognition (data/pdk_param_aliases.json, vco_studio/kernel/pdkparams.py) and the FinFET fin rule.

Every CDF below is synthetic: invented cell and parameter names with prompts and units in the form Virtuoso reports
them, so the recognition rules are exercised without any real PDK."""
import fixture_env  # noqa: F401 - test bindings, no user site
import copy
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vco_studio.kernel import catalog, generator, pdk, pdkparams, pdkreg
from vco_studio.kernel.common import ROOT


def binding(pid='demo_a'):
    return pdkreg.load_binding(pid)[0]


def P(default, prompt=None, units=None, typ='string'):
    out = {'type': typ, 'default': default}
    if prompt:
        out['prompt'] = prompt
    if units:
        out['units'] = units
    return out


def planar_metadata():
    """Synthetic planar MOS CDF: width per finger, fingers, multiplier, a derived total width and a switch."""
    return {'cdf': {'l': P('100n', 'Length (M)', 'lengthMetric'), 'w': P('1u', 'Finger Width (M)', 'lengthMetric'),
                    'fingers': P('2', 'Number of Fingers'), 'm': P('1', 'Multiplier'),
                    'totalW': P('2u', 'Total Width (M)', 'lengthMetric'), 'dummies': P('t', 'Poly dummies', typ='boolean')},
            'spectre': {'instParameters': ['l', 'w', 'nf', 'm'], 'propMapping': '(nil nf fingers)'}}


def finfet_metadata():
    """Synthetic FinFET MOS CDF: fins and fingers both present."""
    cdf = {
        'model': P('demo_finfet'),
        'l': P('20n', 'Length (M)', 'lengthMetric'),
        'nfin': P('2', 'Number of Fins'),
        'nf': P('1', 'Number of Fingers'),
        'multi': P('1', 'Multiplier'),
        'totalFins': P('2', 'Total Fins'),
        'dummyEnable': P('t', 'Poly dummies', typ='boolean'),
    }
    return {'pins': [{'name': n, 'direction': 'inputOutput'} for n in ('D', 'G', 'S', 'B')], 'cdf': cdf,
            'library_path': '/nonexistent/fin', 'receipt': {},
            'spectre': {'componentName': 'demo_finfet', 'termOrder': ['D', 'G', 'S', 'B'],
                        'instParameters': ['l', 'nfin', 'nf', 'multi'], 'propMapping': 'nil', 'netlistProcedure': 'nil'}}


def res_metadata():
    return {'cdf': {'l': P('10u', 'Segment Length (M)', 'lengthMetric'), 'w': P('2u', 'Segment Width (M)', 'lengthMetric'),
                    'nseg': P('3', 'Number of Segments'), 'r': P('1k', 'Resistance', 'resistance'), 'm': P('1')},
            'spectre': {}}


class RecognitionTests(unittest.TestCase):
    def test_table_loads_and_kinds(self):
        t = pdkparams.table()
        self.assertEqual(set(t['kinds']), {'mos', 'mom', 'mim', 'res'})
        self.assertIn('nfin', t['kinds']['mos']['params'])
        self.assertIn('nf', t['kinds']['mos']['params'])
        # nfin and nf never share a candidate name
        mos = t['kinds']['mos']['params']
        self.assertFalse({n.lower() for n in mos['nfin']['names']} & {n.lower() for n in mos['nf']['names']})

    def test_table_lists_plain_generic_names(self):
        # candidate names are plain lower-case words (letters and underscores), no cell or vendor spellings
        for kind, spec in pdkparams.table()['kinds'].items():
            for canonical, entry in spec['params'].items():
                for name in entry['names']:
                    self.assertRegex(name, r'^[a-z_]+$', (kind, canonical))

    def test_planar_mos(self):
        rec = pdkparams.recognize('nmos', planar_metadata())
        p = {k: (v['cdf'], v['netlist']) for k, v in rec['params'].items()}
        self.assertEqual({k: p[k] for k in ('l', 'w', 'nf', 'm')},
                         {'l': ('l', 'l'), 'w': ('w', 'w'), 'nf': ('fingers', 'nf'), 'm': ('m', 'm')})
        self.assertEqual(p['total_w'], ('totalW', None))
        self.assertFalse(rec['finfet'])
        self.assertIn('dummies', rec['unmatched'])

    def test_fin_and_finger_are_separate(self):
        rec = pdkparams.recognize('nmos', finfet_metadata())
        p = rec['params']
        self.assertTrue(rec['finfet'])
        self.assertEqual((p['nfin']['cdf'], p['nf']['cdf'], p['l']['cdf'], p['m']['cdf']), ('nfin', 'nf', 'l', 'multi'))
        self.assertNotIn('w', p)
        self.assertFalse(p['nfin']['confirm'] or p['nf']['confirm'])

    def test_prompt_contradicting_name_lowers_score(self):
        meta = finfet_metadata()
        # a PDK that calls the fin count "nf": the prompt decides, and the guess is flagged
        meta['cdf'] = {'l': meta['cdf']['l'], 'nf': P('2', 'Number of Fins'), 'fingers': P('1', 'Number of Fingers')}
        meta['spectre']['instParameters'] = ['l', 'nf', 'fingers']
        p = pdkparams.recognize('nmos', meta)['params']
        self.assertEqual(p['nf']['cdf'], 'fingers')
        self.assertEqual(p['nfin']['cdf'], 'nf')
        self.assertTrue(p['nfin']['confirm'])

    def test_prompt_only_is_flagged(self):
        meta = {'cdf': {'xq7': P('4', 'Number of fins')}, 'spectre': {}}
        p = pdkparams.recognize('nmos', meta)['params']
        self.assertEqual(p['nfin']['cdf'], 'xq7')
        self.assertTrue(p['nfin']['confirm'])

    def test_prompt_head_noun_decides(self):
        # "fingers Width" is a width, "fingers Space" a spacing: the last word of the prompt decides
        meta = {'cell': 'demo_mom', 'cdf': {
            'w': P('100n', 'fingers Width(M)', 'lengthMetric'), 'sp': P('100n', 'fingers Space(M)', 'lengthMetric'),
            'nh': P('32', 'Number of horizontal fingers'), 'nv': P('32', 'Number of vertical fingers'),
            'botLayer': P('3', 'Bottom Metal Layer'), 'topLayer': P('5', 'Top Metal Layer'),
            'area_L': P('7u', 'Capacitor_area_length(M)', 'lengthMetric')},
            'spectre': {'instParameters': ['nv', 'nh', 'w', 's', 'botLayer', 'topLayer'],
                        'propMapping': '(nil s sp)'}}
        p = pdkparams.recognize('cap_mom', meta)['params']
        self.assertEqual({k: p[k]['cdf'] for k in ('w', 's', 'nh', 'nv', 'stm', 'spm')},
                         {'w': 'w', 's': 'sp', 'nh': 'nh', 'nv': 'nv', 'stm': 'botLayer', 'spm': 'topLayer'})
        self.assertFalse(any(p[k]['confirm'] for k in ('w', 's', 'nh', 'nv', 'stm', 'spm')))
        self.assertEqual(p['s']['netlist'], 's')
        self.assertTrue(p['l']['confirm'])           # an area length is no finger length: prompt-only, flagged

    def test_mom_and_res_variants(self):
        mom = {'cell': 'demo_mom2', 'cdf': {
            'l': P('10u', 'Finger Length'), 'nf': P('20', 'Number of Fingers'), 'w': P('70n', 'Finger Width'),
            's': P('70n', 'Finger Spacing'), 'mbot': P('2', 'Bottom Metal'), 'mtop': P('5', 'Top Metal')}, 'spectre': {}}
        p = pdkparams.recognize('cap', mom)
        self.assertEqual(p['kind'], 'mom')           # a "cap" role whose master is a finger capacitor
        self.assertEqual({k: v['cdf'] for k, v in p['params'].items()},
                         {'l': 'l', 'nf': 'nf', 'w': 'w', 's': 's', 'stm': 'mbot', 'spm': 'mtop'})
        res = pdkparams.recognize('res', res_metadata())['params']
        self.assertEqual({k: res[k]['cdf'] for k in ('l', 'w', 'segments', 'r', 'm')},
                         {'l': 'l', 'w': 'w', 'segments': 'nseg', 'r': 'r', 'm': 'm'})
        q = pdkparams.recognize('res', {'cdf': {'segments': P('1', 'Number of segments'),
                                                'npar': P('1', 'Parallel_segments'),
                                                'srs': P('1', 'Series segments')}, 'spectre': {}})['params']
        self.assertEqual((q['segments']['cdf'], q['parallel']['cdf']), ('segments', 'npar'))


class FinRuleTests(unittest.TestCase):
    def test_netlist_values_untouched_without_fin(self):
        v = {'l': 6e-8, 'w': 2e-6, 'nf': 4, 'm': 1}
        self.assertIs(pdkparams.netlist_values(binding()['roles']['nmos'], v), v)
        out = pdkparams.netlist_values({'fin': {'w_per_fin': 1e-7, 'max': 16}}, v)
        self.assertEqual(out, {'l': 6e-8, 'nf': 4, 'm': 1, 'nfin': 16})
        out = pdkparams.netlist_values({'fin': {'w_per_fin': 3e-7, 'rounding': 'ceil', 'keep_w': True}}, v)
        self.assertEqual((out['nfin'], out['w']), (7, 2e-6))
        with self.assertRaises(ValueError):
            pdkparams.netlist_values({'fin': {'w_per_fin': 0}}, v)

    def test_resolve_finfet_binding(self):
        meta = finfet_metadata()
        sel = {'nmos': {'library': 'finlib', 'cell': 'demo_finfet'}}
        with mock.patch.object(pdk, 'inspect_masters', return_value={'nmos': meta}), \
                mock.patch.object(pdk, 'load_profile', return_value={}):
            b = pdk.resolve_binding('/nonexistent', sel, model_includes=[])
        role = b['roles']['nmos']
        self.assertEqual((role['netlist_parameter_map']['nfin'], role['netlist_parameter_map']['nf']), ('nfin', 'nf'))
        self.assertTrue(role['parameter_recognition']['finfet'])
        reasons = [u['reason'] for u in b['unresolved'] if u.get('role') == 'nmos']
        self.assertTrue(any('FinFET' in r for r in reasons), reasons)
        self.assertFalse(any('mapping for w' in r for r in reasons), reasons)
        sel['nmos']['fin'] = {'parameter': 'nfin', 'w_per_fin': 5e-8}
        with mock.patch.object(pdk, 'inspect_masters', return_value={'nmos': meta}), \
                mock.patch.object(pdk, 'load_profile', return_value={}):
            b = pdk.resolve_binding('/nonexistent', sel, model_includes=[])
        self.assertFalse([u for u in b['unresolved'] if u.get('role') == 'nmos' and 'FinFET' in u['reason']])
        rep = pdkreg.check(b, used_roles=['nmos'])
        row = next(i for i in rep['items'] if i['capability'] == 'roles.nmos')
        self.assertEqual(row['status'], 'ok', row)

    def test_generated_netlist_fins_and_fingers(self):
        b = copy.deepcopy(binding())
        for r in ('nmos', 'pmos'):
            rb = b['roles'][r]
            rb['fin'] = {'parameter': 'nfin', 'w_per_fin': 1e-7}
            rb['netlist_parameter_map'] = {k: v for k, v in rb['netlist_parameter_map'].items() if k != 'w'}
            rb['netlist_parameter_map']['nfin'] = 'nfin'
        with tempfile.TemporaryDirectory() as d:
            bp = Path(d) / 'fin.json'
            bp.write_text(json.dumps(b))
            p = catalog.default_project('class_b', 'nmos', binding=str(bp))
            generator.generate(p, Path(d) / 'gen')
            lines = [x for x in (Path(d) / 'gen/circuit.scs').read_text().splitlines() if ' demo_nmos ' in x]
        self.assertTrue(lines)
        for x in lines:
            self.assertRegex(x, r' nf=\d+')
            self.assertRegex(x, r' nfin=\d+')
            self.assertIsNone(re.search(r' w=', x))
        # the unchanged binding writes widths and no fins
        with tempfile.TemporaryDirectory() as d:
            generator.generate(catalog.default_project('class_b', 'nmos', binding='demo_a'), Path(d) / 'gen')
            plain = [x for x in (Path(d) / 'gen/circuit.scs').read_text().splitlines() if ' demo_nmos ' in x]
        self.assertTrue(all(' w=' in x and 'nfin' not in x for x in plain))

    def test_set_mapping_and_override_file(self):
        b = binding()
        edited = pdkparams.set_mapping(b, 'res', 'segments', 'nseg', 'nseg')
        self.assertEqual(edited['roles']['res']['parameter_map']['segments'], 'nseg')
        self.assertTrue(edited['roles']['res']['parameter_confirmed']['segments'])
        self.assertNotIn('segments', b['roles']['res']['parameter_map'])
        removed = pdkparams.set_mapping(edited, 'res', 'segments', '', '')
        self.assertNotIn('segments', removed['roles']['res']['parameter_map'])
        with tempfile.TemporaryDirectory() as d:
            path = pdkparams.save_override(d, 'demo_a', edited, roles=['res'])
            again, used = pdkparams.apply_overrides(b, d, 'demo_a')
            self.assertEqual(used, path)
            self.assertEqual(again['roles']['res']['netlist_parameter_map']['segments'], 'nseg')
            self.assertEqual(again['roles']['nmos'], b['roles']['nmos'])
            self.assertEqual(again['parameter_overrides'], str(path))
            same, none = pdkparams.apply_overrides(b, d, 'demo_b')
            self.assertIsNone(none)
            self.assertIs(same, b)

    def test_role_rows_flags(self):
        b = copy.deepcopy(binding())
        b['roles']['res']['provenance'] = {'metadata': res_metadata()}
        rows = pdkparams.role_rows(b)
        res = {r['canonical']: r for r in rows if r['role'] == 'res'}
        self.assertEqual(res['l']['source'], 'binding')
        self.assertFalse(res['l']['confirm'])           # the binding's own mapping agrees with the recognition
        self.assertEqual(res['segments']['source'], 'recognized')
        self.assertEqual(res['segments']['cdf'], 'nseg')


if __name__ == '__main__':
    unittest.main()
