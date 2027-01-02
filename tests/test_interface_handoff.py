"""Offline tests of split schematics and external hand-offs."""
import fixture_env  # noqa: F401

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from vco_studio.kernel import catalog, generator, interface_v1, native, passive_model
from vco_studio.studio import handoff
from vco_studio.delivery import postcal
from vco_studio.kernel.common import electrical_hash, write_json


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
        self.assertIsNone(profile['layout']['template'])
        self.assertNotIn('layout_gen', profile['tools'])
        self.assertEqual(profile['run']['root_rel'], 'rcopt')
        # design facts only: run policy and other tools' pins come from Layout RCopt
        self.assertNotIn('hierarchy', profile['layout'])
        self.assertEqual((profile['layout']['drc'], profile['layout']['leg_caps']), (True, True))      # unless switched off
        self.assertNotIn('name', profile['run'])
        self.assertLessEqual(set(profile['tools']), {'ds', 'python', 'site'})

    def test_profile_never_reads_other_tools_configuration(self):
        design = self.root / 'design'
        generator.generate(catalog.default_project('class_b', 'cmos'), design)
        layout_profile = self.root / 'layout-profile.json'
        write_json(layout_profile, {'flux': {'source': str(self.root / 'flux'), 'revision': 'abc1234'},
                                    'rcannot': {'root': str(self.root / 'rc'), 'revision': 'def5678'}})
        site = {'layout_profile': str(layout_profile), 'tools': {
            'flux': {'root': str(self.root / 'flux')}, 'rcannot': {'root': str(self.root / 'rc')},
            'layout_gen': {'root': str(self.root / 'layout')}, 'fmp': {'root': str(self.root / 'fmp')}}}
        with patch.object(handoff, '_site', return_value=site), \
                patch('vco_studio.kernel.site.load', return_value=site):
            profile = handoff.build_profile(design, self.root / 'run')
        self.assertEqual(set(profile['tools']) - {'python', 'site'}, {'ds'})
        self.assertNotIn('abc1234', json.dumps(profile))
        self.assertEqual(handoff.validate(profile), [])

    def test_profile_passes_external_layout_variant_and_interface(self):
        design = self.root / 'design'
        generator.generate(catalog.default_project('class_b', 'cmos'), design)
        interface = self.root / 'interface.json'
        profile = handoff.build_profile(design, self.root / 'run',
                                        variant='cmos_external', interface=interface)
        self.assertEqual(profile['structure']['base_variant'], 'cmos')
        self.assertEqual(profile['structure']['variant'], 'cmos_external')
        self.assertEqual(profile['layout']['interface'], str(interface))

    def test_external_leg_lengths_and_legacy_estimate_fallback(self):
        project = catalog.default_project('class_b', 'cmos')
        design = {'parameters': {'leg_length': 5}}
        interface = {'passive': {'magnets': [
            {'name': 'L_TANK', 'design': design,
             'legs': [{'leg': 'L1', 'length_um': 10}, {'leg': 'L2', 'length_um': 20}]}]}}
        args = (project, 'L_TANK', 'inductor', 'differential_inductor', design, {'mode': 'plan'})
        legs = passive_model.resolve_legs(*args, interface=interface)
        self.assertEqual(legs['length_um'], {'P': 15, 'N': 25})
        frozen = passive_model.stored_legs_request({'legs': legs})
        self.assertEqual(passive_model.resolve_legs(*args[:-1], frozen)['length_um'], legs['length_um'])
        fallback = passive_model.resolve_legs(*args)
        self.assertEqual(fallback['mode'], 'estimate')
        self.assertIn('external layout tool', fallback['warnings'][0])

    def test_em_dependency_state_preserves_external_flux_verification(self):
        interface = {'passive': {'assembly_hash': 'passive', 'em': {
            'assembly_hash': 'passive', 'ring_hash': 'ring', 'em_dep_hash': 'digest', 'em_dep_version': 2}},
            'top_assembly': {'ring_hash': 'ring'}}
        def flux(_document):
            return {'status': 'ok', 'em_dep_hash': 'digest', 'em_dep_version': 2}
        self.assertEqual(interface_v1.em_status(interface, flux=flux), 'current')
        self.assertEqual(interface_v1.em_status(interface, flux=lambda _: {'status': 'unavailable'}), 'unknown')
        interface['top_assembly']['ring_hash'] = 'changed'
        self.assertEqual(interface_v1.em_stale_sections(interface, flux=flux), ['ring'])
        self.assertTrue(interface_v1.validate(interface))

    def test_default_split_and_no_layout_prepare_the_same_graph(self):
        design = self.root / 'design'
        generator.generate(catalog.default_project('class_b', 'cmos'), design)
        target = {'library': 'demo_lib', 'cell': 'VCO_DUT', 'workspace': str(self.root)}
        implicit = native.export_generated(design, target, self.root / 'implicit', hierarchy='split')
        write_json(design / 'interface.json', {'schema': 'invalid'})
        explicit = native.export_generated(design, target, self.root / 'explicit', hierarchy='split', no_layout=True)
        self.assertEqual(implicit['packaged_graph_hash'], explicit['packaged_graph_hash'])
        self.assertEqual(implicit['configs'], explicit['configs'])
        with self.assertRaisesRegex(ValueError, 'vco.interface.v1'):
            native.export_generated(design, target, self.root / 'rejected', hierarchy='split')

    def test_viewer_uses_the_split_package(self):
        from vco_studio.studio.graphview import package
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
        interface['active']['hash'] = interface_v1.section_hash(interface['active'])
        interface['top_assembly']['hash'] = interface_v1.section_hash(interface['top_assembly'])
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
