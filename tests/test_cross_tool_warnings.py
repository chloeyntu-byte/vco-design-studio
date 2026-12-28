"""Cross-tool rules are warnings (docs/NATIVE.md "Cross-tool checks are warnings"): EM freshness in native export and
netlist-post (em_status + warning, `unknown` without Flux), magnet selection against the interface (applied:
mismatch), and the --no-cdf-preflight escape. The test environment has no Flux (fixture_env: VCO_FLUX_PATH empty)."""
import fixture_env  # noqa: F401

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from vco_studio.kernel import catalog, cdfprobe, generator, interface_v1, lvs_cdl, native, schematic, split_schematic
from vco_studio.kernel.common import electrical_hash, write_json


def em_interface(**em):
    record = dict({'assembly_hash': 'passive', 'ring_hash': 'ring', 'em_dep_hash': 'digest', 'em_dep_version': 2,
                   'port_order': [], 'touchstone': 'passive.s2p'}, **em)
    interface = {'schema': interface_v1.SCHEMA, 'top': {'cell': 'TOP', 'structure': 'class_b/cmos'}, 'active': {'legs': []},
                 'passive': {'assembly_hash': 'passive', 'port_order': [], 'em': record},
                 'top_assembly': {'ring_hash': 'ring'}}
    interface['active']['hash'] = interface_v1.section_hash(interface['active'])
    interface['top_assembly']['hash'] = interface_v1.section_hash(interface['top_assembly'])
    return interface


class EmFreshness(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def test_no_flux_is_unknown_and_a_warning(self):
        em = split_schematic.validate_active_identity(em_interface())
        self.assertEqual(em['em_status'], 'unknown')
        self.assertEqual(em['em_stale'], ['flux_unavailable'])
        self.assertTrue(any('Flux is unavailable' in w for w in em['warnings']))

    def test_stale_is_a_warning_and_own_hash_still_refused(self):
        interface = em_interface(assembly_hash='old')
        em = split_schematic.validate_active_identity(interface)
        self.assertEqual(em['em_status'], 'stale')
        self.assertTrue(any('stale for: assembly' in w for w in em['warnings']))
        with patch.object(interface_v1, 'flux_em_dependency',
                          return_value={'status': 'ok', 'em_dep_hash': 'other', 'em_dep_version': 2}):
            self.assertEqual(split_schematic.validate_active_identity(em_interface())['em_status'], 'stale')
        interface['active']['hash'] = 'tampered'
        with self.assertRaisesRegex(ValueError, 'active section hash'):
            split_schematic.validate_active_identity(interface)

    def test_current_has_no_warning(self):
        with patch.object(interface_v1, 'flux_em_dependency',
                          return_value={'status': 'ok', 'em_dep_hash': 'digest', 'em_dep_version': 2}):
            em = split_schematic.validate_active_identity(em_interface())
        self.assertEqual((em['em_status'], em['warnings']), ('current', []))
        self.assertEqual(split_schematic.em_check({'passive': {}})['em_status'], 'missing')

    def test_explicit_flux_interface_cross_check(self):
        interface, solved = em_interface(), em_interface()
        interface['active'] = {'legs': [{'leg': 'L1'}]}
        interface['active']['hash'] = interface_v1.section_hash(interface['active'])
        # Flux unavailable for the explicit cross-check: a warning, not a refusal
        em = split_schematic.validate_active_identity(interface, solved)
        self.assertTrue(any('--flux-interface' in w for w in em['warnings']))
        # Flux says the substituted Active changes the EM dependency: the user's explicit check refuses
        with patch.object(interface_v1, 'flux_em_dependency',
                          return_value={'status': 'ok', 'em_dep_hash': 'other', 'em_dep_version': 2}):
            with self.assertRaisesRegex(ValueError, 'EM dependency differs'):
                split_schematic.validate_active_identity(interface, solved)

    def test_post_status_reports_instead_of_refusing(self):
        (self.root / 'passive.s2p').write_text('# Hz S RI R 50\n')
        status = split_schematic.post_status(em_interface(), self.root, av_extracted=True)
        self.assertEqual(status['em_status'], 'unknown')
        self.assertTrue(status['warnings'])
        bad = em_interface(port_order=['P1'])
        with self.assertRaisesRegex(ValueError, 'port order'):
            split_schematic.post_status(bad, self.root, av_extracted=True)

    def test_netlist_post_without_flux_records_unknown(self):
        lib = self.root / 'oa'
        active = lib / 'TOP_ACTIVE' / 'av_extracted'
        active.mkdir(parents=True)
        (active / 'master.tag').touch()
        interface = em_interface(touchstone='')
        path = self.root / 'interface.json'
        write_json(path, interface)
        graph = {'name': 'TOP', 'instances': [], 'ports': []}
        write_json(self.root / 'packaged-graph.json', graph)
        receipt = {'status': 'verified', 'hierarchy_mode': 'split', 'interface': str(path),
                   'packaged_graph_hash': electrical_hash(graph), 'post': {'snp': ''},
                   'target': {'library_path': str(lib)}, 'hierarchy': {'ACTIVE': 'TOP_ACTIVE'},
                   'configs': {'config_post': 'schematic_fit'}}
        receipt_path = self.root / 'native.json'
        write_json(receipt_path, receipt)
        with patch.object(native, '_netlist_layout', side_effect=AssertionError('dry-run started netlisting')):
            result = native.netlist_post(receipt_path, path, self.root / 'netlist', dry_run=True)
        self.assertEqual(result['status'], 'ready')
        self.assertEqual(result['em_status'], 'unknown')
        self.assertTrue(any('Flux is unavailable' in w for w in result['warnings']))

    def test_native_export_receipt_records_em_status(self):
        design = self.root / 'design'
        generator.generate(catalog.default_project('class_b', 'cmos'), design)
        target = {'library': 'demo_lib', 'cell': 'VCO_DUT', 'workspace': str(self.root)}
        real_prepare = schematic.prepare
        em = {'em_status': 'unknown', 'em_stale': ['flux_unavailable'], 'warnings': ['EM freshness not checked']}

        def logical(*args, **kw):
            # the physical interface is a stand-in: package the logical split, keep the EM record path
            return real_prepare(*args, **dict(kw, split_interface=None, logical_split_cell=target['cell']))
        with patch.object(split_schematic, 'validate_interface', return_value=em), \
                patch.object(split_schematic, 'post_status', return_value={
                    'status': 'blocked', 'reason': 'stand-in', 'passive_view': 'schematic_fit', 'snp': ''}), \
                patch.object(lvs_cdl, 'decap_from', return_value=None), \
                patch.object(schematic, 'prepare', side_effect=logical):
            receipt = native.export_generated(design, target, self.root / 'out', hierarchy='split',
                                              interface=em_interface())
        self.assertEqual(receipt['status'], 'prepared')
        self.assertEqual(receipt['em_status'], 'unknown')
        manifest = json.loads((design / 'manifest.json').read_text())
        self.assertEqual({k: receipt['design'][k] for k in ('design_id', 'graph_hash', 'family', 'variant')},
                         {'design_id': manifest['physical_identity'], 'graph_hash': manifest['graph_hash'],
                          'family': 'class_b', 'variant': 'cmos'})
        self.assertIn('EM freshness not checked', receipt['warnings'])
        saved = json.loads((self.root / 'out' / 'native-request.json').read_text())
        self.assertEqual(saved['em_status'], 'unknown')


class SelectionMismatch(unittest.TestCase):
    def test_mismatch_is_recorded_not_refused(self):
        interface = {'passive': {'magnets': [{'name': 'L_TANK', 'structure': 'spiral_l'}]}}
        specs = {'L_TANK': {'structure': 'octagon_l'}}
        applied, notes = native._selection_applied(specs, interface, {})
        self.assertEqual(applied, 'mismatch')
        self.assertIn('L_TANK selected octagon_l / interface spiral_l', notes[0])
        self.assertEqual(native._selection_applied({}, interface, {}), ('stock', []))
        self.assertEqual(native._selection_applied(specs, None, {}), ('not_applied', []))


class CdfPreflightEscape(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        generator.generate(catalog.default_project('class_b', 'nmos', 'demo_a'), self.root / 'design')
        profile = self.root / 'profile.json'               # no Cadence installation needed: nothing is started
        profile.write_text(json.dumps({'virtuoso': '/bin/false'}))
        self.target = {'library': 'L', 'cell': 'C', 'workspace': str(self.root), 'profile': str(profile)}

    def run_export(self, **kw):
        out = self.root / 'out'
        out.mkdir(exist_ok=True)
        with patch.object(cdfprobe, 'array_cases', return_value=([object()], None)), \
                patch.object(cdfprobe, 'preflight_arrays', side_effect=RuntimeError('probe readback incomplete')) as pf, \
                patch.object(native, 'export', return_value={'status': 'stub'}):
            try:
                return native.export_generated(self.root / 'design', self.target, out, execute=True, flat=True, **kw), pf
            finally:
                self.calls = pf.call_count

    def test_failure_names_the_escape(self):
        with self.assertRaisesRegex(RuntimeError, 'probe readback incomplete.*--no-cdf-preflight'):
            self.run_export()
        failed = json.loads((self.root / 'out' / 'native-receipt.json').read_text())
        self.assertEqual((failed['status'], failed['escape']), ('failed', '--no-cdf-preflight'))

    def test_escape_skips_with_a_warning(self):
        res, _ = self.run_export(no_cdf_preflight=True)
        self.assertEqual(self.calls, 0)
        self.assertTrue(any('--no-cdf-preflight' in w for w in res['warnings']))
        saved = json.loads((self.root / 'out' / 'native-receipt.json').read_text())
        self.assertEqual(saved['warnings'], res['warnings'])

    def test_cli_flag(self):
        with patch.object(native, 'export_generated', return_value={'status': 'stub'}) as export:
            with patch('builtins.print'):
                native.main(['export', str(self.root / 'design'), '--library', 'L', '--cell', 'C', '--workspace',
                             str(self.root), '--output', str(self.root / 'o'), '--no-cdf-preflight'])
        self.assertTrue(export.call_args.kwargs['no_cdf_preflight'])


if __name__ == '__main__':
    unittest.main()
