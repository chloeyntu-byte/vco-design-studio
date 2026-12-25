"""ds.packaged.v1: the packaged graph file of generate / to-layout, and the split source CDL of `schematic cdl`."""
import fixture_env  # noqa: F401

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from vco_studio.kernel import catalog, generator, lvs_cdl, packaged_file, packs, schemacheck, schematic, tailres
from vco_studio import cli
from vco_studio.studio import handoff


def _ports(cdl, cell):
    line = next(l for l in cdl.splitlines() if l.startswith('.SUBCKT %s ' % cell))
    return line.split()[2:]


class PackagedFileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        cls.design = cls.root / 'class_b_cmos'
        cls.manifest = generator.generate(catalog.default_project('class_b', 'cmos'), cls.design)
        cls.doc = json.loads((cls.design / 'packaged.json').read_text())

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_generate_writes_a_valid_packaged_file_listed_in_the_manifest(self):
        self.assertEqual(self.manifest['packaged'], 'packaged.json')
        self.assertIn('packaged.json', self.manifest['files'])
        self.assertEqual(schemacheck.validate(self.doc, schemacheck.load(packaged_file.SCHEMA)), [])
        self.assertEqual(self.doc['graph_hash'], self.manifest['graph_hash'])
        self.assertEqual((self.doc['family'], self.doc['variant'], self.doc['naming']), ('class_b', 'cmos', 'v2'))
        self.assertTrue(self.doc['equivalent'])
        self.assertIn('v1', self.doc['views'])
        self.assertTrue(self.doc['views']['v1']['equivalent'])

    def test_split_view_carries_naming_and_control_words(self):
        split = self.doc['split']
        self.assertEqual((split['status'], split['source']), ('ok', 'logical'))
        self.assertEqual(self.doc['control_ports'], {'MAIN<3:0>': ['MAIN<3>', 'MAIN<2>', 'MAIN<1>', 'MAIN<0>']})
        self.assertEqual(self.doc['control_bit_aliases']['MAIN_B0'], 'MAIN<0>')
        self.assertEqual(split['control_ports'], self.doc['control_ports'])
        self.assertIn('OUTP__GM_N', split['active_ports'])
        self.assertIn('MAIN<0>', split['active_ports'])
        self.assertEqual(split['passive_ports'][-1], 'PGS_GND')
        self.assertEqual([i['name'] for i in split['packaged']['instances']], ['Active_TOP', 'Passive_TOP'])
        self.assertEqual(split['cells']['ACTIVE'], 'VCO_DUT_ACTIVE')
        self.assertEqual(split['names']['hierarchy'], 'split')

    def test_split_cdl_matches_the_packaged_split_view(self):
        out = self.root / 'cdl' / 'split.cdl'
        args = cli.build_parser().parse_args(['schematic', 'cdl', str(self.design), '--out', str(out),
                                              '--hierarchy', 'split'])
        self.assertEqual(args.hierarchy, 'split')
        with patch.object(lvs_cdl, 'write', return_value={'hierarchy_mode': 'split'}) as write:
            self.assertEqual(cli.dispatch(args)[1], 0)
        self.assertEqual(write.call_args.kwargs['hierarchy'], 'split')
        self.assertIsNone(cli.build_parser().parse_args(['schematic', 'cdl', 'd', '--out', 'f']).hierarchy)
        # the demo binding has no CDL device mapping: write the connectivity with the ideal-device allowance
        res = lvs_cdl.write(self.design, out, hierarchy=args.hierarchy, allow_ideal=True)
        self.assertEqual(res['hierarchy_mode'], 'split')
        text = out.read_text()
        self.assertEqual(_ports(text, 'VCO_DUT_ACTIVE'), self.doc['split']['active_ports'])
        self.assertEqual(_ports(text, 'VCO_DUT_PASSIVE'), self.doc['split']['passive_ports'])
        flat = lvs_cdl.write(self.design, self.root / 'cdl' / 'flat.cdl', hierarchy='flat', allow_ideal=True)
        self.assertEqual(flat['hierarchy_mode'], 'flat')
        self.assertNotIn('VCO_DUT_ACTIVE', (self.root / 'cdl' / 'flat.cdl').read_text())

    def test_cli_writes_the_packaged_file_for_an_existing_design(self):
        out = self.root / 'cli' / 'packaged.json'
        res, code = cli.dispatch(cli.build_parser().parse_args(
            ['schematic', 'packaged', str(self.design), '--out', str(out), '--cell', 'MY_VCO']))
        self.assertEqual((code, res['split']), (0, 'ok'))
        doc = json.loads(out.read_text())
        self.assertEqual(doc['cell'], 'MY_VCO')
        self.assertEqual(doc['split']['cells']['ACTIVE'], 'MY_VCO_ACTIVE')
        self.assertEqual(doc['split']['active_ports'], self.doc['split']['active_ports'])

    def test_interface_shields_shape_the_split_view(self):
        interface = {'schema': 'vco.interface.v1', 'passive': {'magnets': [
            {'name': 'L_TANK', 'role': 'tank',
             'design': {'parameters': {'pgs_enabled': False, 'ring_enabled': False}}}]}}
        doc = packaged_file.from_generated(self.design, interface=interface)
        self.assertEqual(doc['split']['source'], 'interface')
        self.assertNotIn('PGS_GND', doc['split']['passive_ports'])

    def test_every_net_of_the_split_names_table_has_a_native_net(self):
        def graph_nets(sub):
            return {p['name'] for p in sub['ports']} | {net for i in sub['instances'] for net in i['nodes'].values()}

        seen = 0
        for pack in packs.installed('schematic'):
            for variant in (v['id'] for v in pack.variants()):
                for tail in (False, True):
                    project = catalog.default_project(pack.family, variant)
                    if tail and not tailres.supported(pack.family, variant)[0]:
                        continue
                    if tail:
                        tailres.set_option(project, 'on')
                    graph, resolved = generator.make_graph(project)
                    split = packaged_file.build(graph, resolved['binding'], project)['split']
                    if split['status'] == 'unsupported':
                        continue
                    seen += 1
                    native = schematic.prepare(pack.family, variant, graph=graph, binding=resolved['binding'],
                                               logical_split_cell='VCO_DUT')['packaged']
                    subs = {s['name']: s for s in native['subcircuits']}
                    aliases = split['names']['control_bit_aliases']      # cell -> {packaged name: OA name}
                    renamed = split['native_nets']
                    for row in split['names']['nets']:
                        sub, suffix = native, ''
                        for part in filter(None, row['path'].split('/')):
                            inst = next(i for i in sub['instances'] if i['name'] == part)
                            suffix = inst['master']
                            sub = subs[suffix]
                        have = graph_nets(sub)
                        names = renamed.get(row['path'], {}).get(row['name'])
                        with self.subTest(family=pack.family, variant=variant, tail_r=tail, path=row['path'], net=row['name']):
                            if names is None:
                                self.assertIn(row['name'], have | {aliases.get(suffix, {}).get(net) for net in have})
                            else:
                                self.assertNotIn(row['name'], have)
                                self.assertLessEqual(set(names), have)
        self.assertGreaterEqual(seen, 10)

    def test_a_winding_net_maps_to_the_contact_it_is_drawn_on(self):
        generator.generate(catalog.default_project('hegazi', 'tail'), self.root / 'hegazi')
        renamed = packaged_file.from_generated(self.root / 'hegazi')['split']['native_nets']
        self.assertEqual(renamed, {'Passive_TOP': {'OUTN': ['OUTN__OUT'], 'OUTP': ['OUTP__OUT'], 'SN': ['SN__GM'],
                                                   'TAIL': ['TAIL__ISRC'], 'VDD': ['VDD__CT']}})

    def test_a_terminal_without_a_native_pin_has_no_native_net(self):
        doc = self.doc
        graph, binding, project = (json.loads((self.design / f).read_text()) for f in ('graph.json', 'binding.json', 'project.json'))
        native = schematic.prepare('class_b', 'cmos', graph=graph, binding=binding, logical_split_cell='VCO_DUT')
        native['packaged']['subcircuits'][-1]['instances'][0]['nodes'].pop('CT')
        with patch.object(schematic, 'prepare', return_value=native):
            renamed = packaged_file.native_nets(doc['split']['packaged'], graph, binding, project, 'VCO_DUT')
        self.assertEqual(renamed['Passive_TOP']['TAP'], [])

    def test_native_nets_of_an_unusable_interface_are_null(self):
        with patch.object(packaged_file, 'native_nets', side_effect=ValueError('pin set differs')):
            doc = packaged_file.from_generated(self.design)
        self.assertEqual(doc['split']['status'], 'ok')
        self.assertIsNone(doc['split']['native_nets'])
        self.assertIn('pin set differs', doc['split']['native_nets_reason'])
        self.assertEqual(schemacheck.validate(doc, schemacheck.load(packaged_file.SCHEMA)), [])

    def test_structure_without_split_is_recorded_not_refused(self):
        manifest = generator.generate(catalog.default_project('guo', 'wideband'), self.root / 'guo')
        doc = json.loads((self.root / 'guo' / 'packaged.json').read_text())
        self.assertEqual(manifest['packaged'], 'packaged.json')
        self.assertEqual(doc['split']['status'], 'unsupported')
        self.assertEqual(schemacheck.validate(doc, schemacheck.load(packaged_file.SCHEMA)), [])

    def test_packaging_failure_never_refuses_generation(self):
        with patch.object(packaged_file, 'build', side_effect=ValueError('broken spec')):
            manifest = generator.generate(catalog.default_project('class_b', 'cmos'), self.root / 'broken')
        self.assertEqual(manifest['packaged'], {'error': 'ValueError: broken spec'})
        self.assertFalse((self.root / 'broken' / 'packaged.json').exists())
        self.assertNotIn('packaged.json', manifest['files'])

    def test_to_layout_writes_the_packaged_file_beside_the_profile(self):
        path, profile = handoff.write_profile(self.design, profile_out=self.root / 'handoff' / 'profile.json',
                                              no_emx=True)
        info = profile['design']['packaged']
        self.assertEqual(Path(info['path']), path.with_name('packaged.json'))
        self.assertEqual((info['split'], info['interface']), ('ok', False))
        self.assertEqual(json.loads(Path(info['path']).read_text())['graph_hash'], self.manifest['graph_hash'])
        other, profile = handoff.write_profile(self.design, profile_out=self.root / 'handoff' / 'b.json',
                                               interface=self.root / 'missing-interface.json')
        self.assertEqual(Path(profile['design']['packaged']['path']).name, 'b.packaged.json')
        self.assertEqual(handoff.validate(profile), [])


if __name__ == '__main__':
    unittest.main()
