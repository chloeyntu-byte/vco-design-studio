"""Offline tests of split hand-offs and binding-provided layout data."""
import fixture_env  # noqa: F401

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from vco_studio import catalog, generator, handoff, native, postcal
from vco_studio.common import electrical_hash, read_json, write_json
from vco_studio.layout import ctx, hier, layers, ringfit


class LayoutHandoffTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def test_profile_points_to_the_generated_design(self):
        design = self.root / 'design'
        manifest = generator.generate(catalog.default_project('class_b', 'cmos'), design)
        path, profile = handoff.write_profile(design, profile_out=self.root / 'profile.json', no_emx=True)
        self.assertEqual(handoff.read_profile(path), profile)
        self.assertEqual(profile['design']['graph_hash'], manifest['graph_hash'])
        self.assertEqual(profile['design']['control_ports']['MAIN<3:0>'], [f'MAIN<{k}>' for k in (3, 2, 1, 0)])
        self.assertEqual(profile['design']['control_bit_aliases']['MAIN_B0'], 'MAIN<0>')
        self.assertEqual(profile['passive']['emx'], 'none')
        self.assertEqual(profile['layout']['template'], 'pack:class_b.layout/templates/cmos.json')
        self.assertEqual(profile['run']['root_rel'], 'rcopt')

    def test_layout_rules_come_from_design_binding(self):
        generated = self.root / 'design'
        generated.mkdir()
        roles = ctx._layout_data('demo_a')['roles']
        roles['pdk'] = 'example_b'
        roles['layers']['metal9']['gds'] = [203, 4]
        rules = self.root / 'roles.json'
        write_json(rules, roles)
        project = catalog.default_project('class_b', 'nmos')
        path = self.root / 'binding.json'
        binding = read_json(project['binding'])
        binding['pdk']['id'] = 'example_b'
        binding['layout'] = {'roles': rules.name}
        write_json(path, binding)
        project['binding'] = str(path)
        project['pdk'] = 'example_b'
        generator.generate(project, generated)
        pdk = ctx.rules_pdk(generated, {})
        self.assertEqual(pdk, 'example_b')
        actual = ctx.load_rules(pdk, generated=generated)
        self.assertEqual(ringfit.magnetic_stream_layers(actual, 'coil_body'), ((203, 4),))
        self.assertEqual(layers.layer(actual, 'ground_route'), 'M2')
        self.assertEqual(layers.layer(actual, 'via_leg'), layers.via(actual, 'top-1', 'leg'))
        contact = actual['taps']['ptap']['via']
        self.assertEqual(layers.layer(actual, contact), 'TAP_CONTACT')
        self.assertIn('TAP_CONTACT', actual['vias'])
        with self.assertRaisesRegex(ctx.PdkMismatch, 'requires demo_a'):
            ctx.rules_pdk(generated, {'pdk': 'demo_a'})

    def test_viewer_uses_the_split_package(self):
        from vco_studio.graphview import package
        project = catalog.default_project('class_b', 'cmos')
        project['hierarchy'] = 'split'
        graph, resolved = generator.make_graph(project)
        design = package('class_b', 'cmos', graph, resolved['binding'])
        self.assertIsNone(design['error'])
        self.assertTrue({'Active_TOP', 'Passive_TOP'} <= {row[2] for row in design['tree']})

    def test_post_netlist_preflight_keeps_verified_receipt_guard(self):
        lib = self.root / 'oa'
        active = lib / 'TOP_ACTIVE' / 'av_extracted'
        active.mkdir(parents=True)
        (active / 'master.tag').touch()
        interface = {'top': {'cell': 'TOP'}, 'active': {}, 'passive': {'port_order': []}, 'top_assembly': {}}
        interface['active']['hash'] = hier.section_hash(interface['active'])
        interface['top_assembly']['hash'] = hier.section_hash(interface['top_assembly'])
        path = self.root / 'interface.json'
        write_json(path, interface)
        graph = {'name': 'TOP', 'instances': [], 'ports': []}
        write_json(self.root / 'packaged-graph.json', graph)
        receipt = {'status': 'prepared', 'hierarchy_mode': 'split', 'interface': str(path),
                   'packaged_graph_hash': electrical_hash(graph), 'post': {'snp': ''},
                   'target': {'library_path': str(lib)}, 'hierarchy': {'ACTIVE': 'TOP_ACTIVE'},
                   'configs': {'config_post': 'schematic_fit'}}
        receipt_path = self.root / 'native.json'
        write_json(receipt_path, receipt)
        output = self.root / 'netlist'
        with self.assertRaisesRegex(ValueError, 'verified split'):
            native.netlist_post(receipt_path, path, output, dry_run=True)
        receipt['status'] = 'verified'
        write_json(receipt_path, receipt)
        with patch.object(native, '_netlist_layout', side_effect=AssertionError('dry-run started netlisting')):
            self.assertEqual(native.netlist_post(receipt_path, path, output, dry_run=True)['status'], 'ready')
        self.assertFalse(output.exists())

    def test_postcal_dry_run_validates_fixture_ports_and_controls(self):
        deck = self.root / 'input.scs'
        (self.root / 'model.s2p').write_text('# Hz S RI R 50\n')
        deck.write_text('simulator lang=spectre\nActive_TOP (VDD VSS OUTP OUTN MAIN_B0) ACTIVE\n'
                        'Passive_TOP (OUTP OUTN VSS) PASSIVE\nEM (OUTP VSS OUTN VSS) nport file="model.s2p"\n')
        guesses = self.root / 'guesses.json'
        write_json(guesses, {'0': 10})
        output = self.root / 'results'
        message = io.StringIO()
        with contextlib.redirect_stdout(message):
            self.assertEqual(postcal.main(['--netlist', str(deck), '--frequency-guesses', str(guesses),
                                          '--main', '0', '--vdd', '1', '--dry-run', '--output', str(output)]), 0)
        self.assertEqual(json.loads(message.getvalue())['jobs'][0]['frequency_hz'], 1e10)
        self.assertFalse(output.exists())
