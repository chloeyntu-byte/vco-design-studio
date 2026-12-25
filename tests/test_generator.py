import fixture_env  # noqa: F401 - test bindings, no user site
import copy,tempfile,unittest
from contextlib import ExitStack
from unittest.mock import patch
from pathlib import Path
from synthetic_topology import use_two_banks
from vco_studio.kernel.catalog import get_variant,list_studio_families,default_project
from vco_studio.kernel.generator import make_graph,validate_graph,generate
from vco_studio.measure.characterize import bank_ac

class GeneratorTests(unittest.TestCase):
 def test_all_variants_and_main_widths(self):
  for fam in list_studio_families():
   for v in fam['variants']:
    p=default_project(fam['id'],v['id']);p['registers']['main']={'bits':6,'value':43}
    g,p=make_graph(p);self.assertTrue(validate_graph(g,p['binding'])['valid'])
    self.assertEqual(sum(x['name'].upper().startswith('MAIN_B') for x in g['ports']),6)
    bank=next(x for x in g['subcircuits'] if x['name']=='CT_R3_main');self.assertEqual(len(bank['instances']),6)   # replicate_mcap: one cell per bit
    for name, register in p['registers'].items():
     bits = register['bits']
     ports = [x for x in g['ports'] if x['name'].upper().startswith(name.upper()+'_B')]
     self.assertEqual(len(ports), bits, (fam['id'], v['id'], name))
 def test_independent_register_widths_on_synthetic_graph(self):
  with ExitStack() as stack:
   use_two_banks(stack)
   p=default_project('class_b','tail')
   p['registers'].update(main={'bits':6,'value':43}, aux={'bits':3,'value':5})
   graph,project=make_graph(p)
  self.assertTrue(validate_graph(graph,project['binding'])['valid'])
  for register,bits in (('main',6),('aux',3)):
   self.assertEqual(sum(port['name'].upper().startswith(register.upper()+'_B') for port in graph['ports']),bits)
   bank=next(cell for cell in graph['subcircuits'] if cell['name']=='CT_R3_'+register)
   self.assertEqual(len(bank['instances']),bits)   # replicate_mcap: one cell per bit
 def test_fixed_cap_and_invalid_register_rejected(self):
  p=default_project('class_b','nmos')
  variant=get_variant('class_b','nmos')
  graph=variant['graph']
  inst=next(x for x in graph['instances'] if x['role']=='cap')
  inst['parameters']['c']=50e-15
  p['overrides']={graph['name']+'/'+inst['name']:{'c':60e-15}}
  with patch('vco_studio.kernel.generator.get_variant',return_value=variant):
   with self.assertRaisesRegex(ValueError,'50fF'):make_graph(p)
  p=default_project('class_b');p['registers']['aux']={'bits':4,'value':0}
  with self.assertRaisesRegex(ValueError,'no independent'):make_graph(p)
 def test_physical_identity_codes_settings_and_geometry(self):
  with tempfile.TemporaryDirectory() as t:
   root=Path(t);p=default_project('class_b','nmos');a=generate(p,root/'a')
   q=copy.deepcopy(p);q['registers']['main']['value']=5;q['parameters']['frequency_guess_ghz']=11;q['simulation']['harmonics']=21
   b=generate(q,root/'b');self.assertEqual(a['physical_identity'],b['physical_identity'])
   q['parameters']['vdd']=.9;c=generate(q,root/'c');self.assertNotEqual(a['physical_identity'],c['physical_identity'])
   (root/'a'/'circuit.scs').write_text('modified')
   from vco_studio.kernel.simulator import edited_inputs
   from vco_studio.kernel.common import read_json
   self.assertEqual(edited_inputs(root/'a',read_json(root/'a'/'manifest.json')),['circuit.scs'])
 def test_target_seed_then_scale_and_override(self):
  from vco_studio.kernel.fabrication import LEGACY_CAPACITOR
  p=default_project('class_b','nmos','demo_b');p['bank_style']='replicate';p['capacitor']=LEGACY_CAPACITOR   # unit-cell bank: the cap sits in CT_R3U_main
  g,_=make_graph(p);bank=next(x for x in g['subcircuits'] if x['name']=='CT_R3U_main');cap=next(x for x in bank['instances'] if x['role']=='cap');base=cap['parameters']['l']
  p['parameters']['bank_cap_scale']=1.1;h,r=make_graph(p);cap2=next(x for x in next(y for y in h['subcircuits'] if y['name']==bank['name'])['instances'] if x['name']==cap['name'])
  self.assertAlmostEqual(cap2['parameters']['l']/base,1.1)
  p['overrides']={bank['name']+'/'+cap['name']:{'l':14e-6}}
  h,r=make_graph(p);cap3=next(x for x in next(y for y in h['subcircuits'] if y['name']==bank['name'])['instances'] if x['name']==cap['name']);self.assertEqual(cap3['parameters']['l'],14e-6)
 def test_startup_waveform_save_switch(self):
  from vco_studio.kernel.generator import emit_tb
  g,p=make_graph(default_project('class_b','tail'))
  no=emit_tb(g,p);self.assertIn('saveinit=no',no)
  p['simulation']['save_startup_waveform']=True
  yes=emit_tb(g,p);self.assertEqual(no.replace('saveinit=no','saveinit=yes'),yes)
  p['simulation']['save_startup_waveform']='false'
  with self.assertRaisesRegex(ValueError,'must be a boolean'):emit_tb(g,p)
 def test_invalid_binding_and_missing_mutual(self):
  g,p=make_graph(default_project('class_b','tail'));b=copy.deepcopy(p['binding']);b['unresolved']=['cap'];self.assertFalse(validate_graph(g,b)['valid'])
  k=next(x for x in g['instances'] if x['role']=='mutual');k['parameters']['ind1']='absent';self.assertFalse(validate_graph(g,p['binding'])['valid'])

class BiasPortTests(unittest.TestCase):
    """The VDC bias pin exists only where a device uses it (a tail / top current source, a gate bias)."""

    def test_vdc_only_with_a_bias_user(self):
        from vco_studio.kernel import schematic as S, tailres
        from vco_studio.kernel.schematic_bus import interface_ports
        with_vdc = {('class_b', 'tail'), ('class_b', 'cmos'), ('hegazi', 'tail'), ('hegazi', 'top'), ('guo', 'wideband')}
        for fam in list_studio_families():
            for entry in fam['variants']:
                key = (fam['id'], entry['id'])
                with self.subTest(structure=key):
                    p = default_project(fam['id'], entry['id'], 'demo_a')
                    if tailres.supported(*key)[0]:
                        p['tail_r'] = {'r_lsb_ohm': 8}
                    g, _ = make_graph(p)
                    names = [x['name'] for x in g['ports']]
                    self.assertEqual('VDC' in names, key in with_vdc)
                    self.assertEqual(g.get('removed_ports', []), [] if key in with_vdc else ['VDC'])
                    self.assertEqual('VDC' in [x['name'] for x in interface_ports(g)], key in with_vdc)
        with tempfile.TemporaryDirectory() as tmp:
            for variant, has in (('nmos', False), ('tail', True)):
                generate(default_project('class_b', variant, 'demo_a'), Path(tmp) / variant)
                tb = (Path(tmp) / variant / 'tb.scs').read_text()
                circuit = (Path(tmp) / variant / 'circuit.scs').read_text()
                top = next(x for x in circuit.splitlines() if x.startswith('subckt VCO_'))
                self.assertEqual('VBIAS_SRC' in tb, has)
                self.assertEqual(' VDC ' in top + ' ', has)
        r = S.prepare('class_b', 'nmos')
        sym = r['layout']['cells'][r['packaged']['name']]['symbol']
        self.assertNotIn('VDC', sym['pins'])
        self.assertFalse([sh for sh in sym['shapes'] if sh.get('text') == 'VDC'])
        r = S.prepare('class_b', 'tail')
        self.assertIn('VDC', r['layout']['cells'][r['packaged']['name']]['symbol']['pins'])


class FomTests(unittest.TestCase):
    def test_fom_is_positive_and_in_the_hb_summary(self):
        from vco_studio.kernel.simulator import fom_db, summary_line
        self.assertAlmostEqual(fom_db(-100.0, 5e9, 1e6, 10.0), 100 + 20 * 3.69897 - 10, places=3)
        res = {'status': 'measured', 'metrics': {'frequency_hz': 4.069e9, 'power_mw': 39.84, 'amplitude_diff_peak_v': 1.2,
                                                 'pn_1000000_dbc_hz': -110.0, 'fom_1000000_db': fom_db(-110.0, 4.069e9, 1e6, 39.84)}}
        line = summary_line(res)
        self.assertIn('FoM 166.2 dB', line)
        self.assertIn('positive', line)
        self.assertIsNone(summary_line({'status': 'failed'}))


if __name__=='__main__':unittest.main()


class HbOversample(unittest.TestCase):
    def test_oversample_is_written_from_two_on_and_changes_nothing_else(self):
        with tempfile.TemporaryDirectory() as tmp:
            def files(name, **simulation):
                p = default_project('class_b', 'nmos')
                p['simulation'].pop('oversample', None)
                p['simulation'].update(simulation)
                manifest = generate(p, Path(tmp)/name)
                return (Path(tmp)/name/'tb.scs').read_text(), manifest
            plain, m0 = files('plain')
            self.assertNotIn('oversample', plain)
            self.assertEqual(files('one', oversample=1)[0], plain)
            two, m2 = files('two', oversample=2)
            self.assertEqual(two, plain.replace('] errpreset=', '] oversample=[2] errpreset=', 1))
            self.assertEqual((m2['graph_hash'], m2['physical_identity']), (m0['graph_hash'], m0['physical_identity']))
            for n, bad in enumerate((0, -1, 1.5, '2', True)):
                with self.assertRaisesRegex(ValueError, 'positive integer'):
                    files('bad%d' % n, oversample=bad)


class InitialConditionRules(unittest.TestCase):
    def test_default_startup_kick_follows_tank_supply(self):
        with tempfile.TemporaryDirectory() as folder:
            for variant in ('nmos', 'tail'):
                p = default_project('class_b', variant, 'demo_a')
                p['parameters'].update(vdd=0.83, vdc=0.4)
                dest = Path(folder) / variant
                generate(p, dest)
                ic = next(line for line in (dest / 'tb.scs').read_text().splitlines() if line.startswith('ic '))
                self.assertEqual(ic, 'ic OUTP=0.8305 OUTN=0.8295')

    def test_explicit_initial_conditions_override_default(self):
        from vco_studio.kernel.generator import emit_tb
        project = default_project('class_b', 'tail')
        project['simulation']['initial_conditions'] = {'OUTP': 0.9, 'I22.S': 0.2}
        graph, project = make_graph(project)
        self.assertIn('ic OUTP=0.9 DUT.SN=0.2', emit_tb(graph, project).splitlines())   # naming v2: S -> SN
