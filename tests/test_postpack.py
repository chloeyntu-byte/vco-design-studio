"""Post-layout netlist as a device under test (kernel/postpack.py)."""
import fixture_env  # noqa: F401 - test bindings, no user site
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from vco_studio.kernel import catalog, generator, native, postpack
from vco_studio.kernel.common import ROOT, electrical_hash, read_json, write_json
from vco_studio.kernel.vendored import artifacts

NETLIST = r'''
// Library name: LIB
// Cell name: TOP_ACTIVE
// View name: av_extracted
// Inherited view list: schematic_nport spectre schematic
//veriloga
subckt TOP_ACTIVE MAIN\<1\> MAIN\<0\> OUTP__B0 \
        OUTN VDD VSS
    R1 (OUTP__B0 VDD) resistor r=2*vdd k_scale=3
    M1 (OUTN MAIN\<0\> VSS VSS) nch w=1u
ends TOP_ACTIVE
// End of subcircuit definition.

// Cell name: TOP_PASSIVE
subckt TOP_PASSIVE OUTP OUTP__B0 OUTN PGS_GND
    EM (OUTP PGS_GND OUTP__B0 PGS_GND OUTN PGS_GND) nport \
        file=%s interp=linear causality=fmax
ends TOP_PASSIVE

// Cell name: TOP
Active_TOP (MAIN\<1\> MAIN\<0\> OUTP__B0 OUTN VDD VSS) \
        TOP_ACTIVE
Passive_TOP (OUTP OUTP__B0 OUTN VSS) TOP_PASSIVE
'''
GRAPH = {'name': 'VCO', 'instances': [], 'parameters': {'vdd': 1.0, 'vdc': 0.6},
         'ports': [{'name': n} for n in ('OUTN', 'OUTP', 'MAIN_B1', 'MAIN_B0', 'VDD', 'VSS')]}
SECTIONS = 'section tt\nendsection tt\nsection ss\nendsection ss\n'


class Package(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def netlist(self, name='run', text=None):
        folder = self.root / name
        folder.mkdir()
        snp, models = folder / 'em.s3p', self.root / 'models.scs'
        snp.write_text('# GHz S RI R 50\n')
        models.write_text(SECTIONS)
        (folder / 'netlist').write_text((text or NETLIST) % snp)
        (folder / 'input.scs').write_text('include "%s" section=tt\nparameters vdd=1.0\n' % models)
        return folder / 'netlist'

    def test_one_subcircuit_with_the_name_and_ports_of_the_design(self):
        out = self.root / 'post'
        record = postpack.write(self.netlist(), out, GRAPH, {'design_id': 'd'},
                                nport={'port_order': ['OUTP', 'OUTP__B0', 'OUTN'], 'reference': 'PGS_GND'})
        self.assertEqual(record, read_json(out / 'post.json'))
        text = (out / 'dut.scs').read_text()
        self.assertIn('\nsubckt VCO OUTN OUTP MAIN_B1 MAIN_B0 VDD VSS\n'
                      '    Active_TOP (MAIN_B1 MAIN_B0 OUTP__B0 OUTN VDD VSS) TOP_ACTIVE\n'
                      '    Passive_TOP (OUTP OUTP__B0 OUTN VSS) TOP_PASSIVE\nends VCO\n', text)
        self.assertNotIn('//', text)
        self.assertNotIn(str(self.root), text)
        self.assertIn('file="em.s3p" interp=linear', text)
        self.assertTrue((out / 'em.s3p').is_file())
        self.assertIn('parameters vdd=1.0\n', text)            # the one design parameter a cell uses, in that cell
        self.assertEqual(record['parameters_written'], {'vdd': 1.0})
        self.assertEqual(record['dut']['internal_nets'], ['OUTP__B0'])
        self.assertEqual(record['nport'][0]['port_order'], ['OUTP', 'OUTP__B0', 'OUTN'])
        self.assertIn('file="%s"' % (out / 'em.s3p'), postpack.absolute_files(text, out))

    def test_corner_sections_are_those_the_model_file_has(self):
        record = postpack.write(self.netlist(), self.root / 'post', GRAPH, {})
        models = str(self.root / 'models.scs')
        self.assertEqual(record['models'], [{'path': models, 'section': 'tt'}])
        self.assertEqual(record['pvt'], {'nominal': {'corner': 'tt'}, 'process': {'ss': [{'path': models, 'section': 'ss'}]}})
        self.assertEqual(set(record['corners_missing']), {'ff', 'sf', 'fs'})

    def test_the_same_netlist_from_another_folder_gives_the_same_file(self):
        a = postpack.write(self.netlist('a'), self.root / 'pa', GRAPH, {})
        b = postpack.write(self.netlist('b'), self.root / 'pb', GRAPH, {})
        self.assertEqual(a['dut']['sha256'], b['dut']['sha256'])
        self.assertEqual(a['layout_id'], b['layout_id'])
        text = NETLIST.replace('w=1u', 'w=2u')
        self.assertNotEqual(postpack.write(self.netlist('c', text), self.root / 'pc', GRAPH, {})['layout_id'], a['layout_id'])

    def test_the_parasitic_corner_is_that_of_the_active_extraction(self):
        path = self.root / 'list.json'
        typical = {'name': 'typical', 'source': 'log', 'rules_sha256': 'r'}
        mixed = {'name': None, 'source': 'scopes differ', 'rules_sha256': None}
        scopes = [{'cell': 'INV', 'corner': {'name': 'cworst'}}, {'cell': 'TOP_ACTIVE', 'corner': typical}]
        for data, corner in (({'corner': mixed, 'scopes': scopes}, typical), ({'corner': typical, 'scopes': []}, None),
                             ({'corner': typical, 'scopes': [{'cell': 'TOP_ACTIVE'}]}, None)):
            write_json(path, data)
            self.assertEqual(postpack.extraction_record(path, 'TOP_ACTIVE')['corner'], corner)

    def test_a_netlist_that_is_not_the_design_is_refused(self):
        graph = dict(GRAPH, ports=GRAPH['ports'] + [{'name': 'VDDB'}])
        with self.assertRaisesRegex(ValueError, 'no net for the design ports: VDDB'):
            postpack.write(self.netlist('a'), self.root / 'pa', graph, {})
        with self.assertRaisesRegex(ValueError, 'not an instance'):
            postpack.write(self.netlist('b', NETLIST + 'ahdl_include "x.va"\n'), self.root / 'pb', GRAPH, {})
        with self.assertRaisesRegex(ValueError, 'named like the design'):
            postpack.write(self.netlist('c'), self.root / 'pc', dict(GRAPH, name='TOP_ACTIVE'), {})
        self.assertFalse(any((self.root / p).exists() for p in ('pa', 'pb', 'pc')))


class Command(Package):
    """`native netlist-post` with a stand-in for the netlister."""

    def run_command(self, graph=GRAPH, output='out', models=None):
        """``models``: the model includes of the native receipt; the stand-in then writes what it is given to input.scs."""
        lib = self.root / 'oa'
        (lib / 'TOP_ACTIVE' / 'av_extracted').mkdir(parents=True, exist_ok=True)
        (lib / 'TOP_ACTIVE' / 'av_extracted' / 'master.tag').touch()
        write_json(self.root / 'packaged-graph.json', graph)
        write_json(self.root / 'interface.json', {'versions': {'physical_identity': 'from-interface'}})
        write_json(self.root / 'native.json', {
            'status': 'verified', 'hierarchy_mode': 'split', 'interface': str(self.root / 'interface.json'),
            'packaged_graph_hash': electrical_hash(graph), 'post': {'snp': ''}, 'profile': {},
            'design': {'design_id': 'design-1', 'family': 'f'}, 'target': {'library_path': str(lib), 'library': 'LIB', 'cell': 'TOP'},
            'hierarchy': {'ACTIVE': 'TOP_ACTIVE', 'PASSIVE': 'TOP_PASSIVE'}, 'configs': {'config_post': 'schematic_fit'},
            **({} if models is None else {'model_includes': models})})
        extraction = self.root / 'extract_list.json'
        write_json(extraction, {'producer': {'tool': 'rc-annot'}, 'scopes': [
            {'cell': 'TOP_ACTIVE', 'fingerprint': {'geometry': 'g', 'gds': '/x/y.gds'}}]})

        def netlister(folder, design, packaged, binding, *args, **kw):
            self.assertEqual(folder, self.root / output / 'netlist-worker')
            folder.mkdir()
            path = self.netlist(output + '/netlist-worker/netlist')
            if models is not None:
                path.with_name('input.scs').write_text(''.join('include "%s"%s\n' % (
                    m['path'], ' section=' + m['section'] if m.get('section') else '') for m in binding['model_includes']))
            return {'returncode': 0}, path
        with mock.patch.object(native, '_netlist_layout', side_effect=netlister), \
                mock.patch.object(native, '_post_interface_changes', return_value=([], [])), \
                mock.patch.object(native, '_recorded_workspace', return_value=str(self.root)), \
                mock.patch.object(native, '_require_views'), \
                mock.patch('vco_studio.kernel.split_schematic.validate_active_identity',
                           return_value={'em_status': 'missing', 'warnings': []}), \
                mock.patch('vco_studio.kernel.split_schematic.post_status',
                           return_value={'status': 'ready', 'passive_view': 'schematic_fit'}), \
                mock.patch('builtins.print'):
            native.main(['netlist-post', str(self.root / 'native.json'), '--interface', str(self.root / 'interface.json'),
                         '--output', str(self.root / output), '--extraction', str(extraction)])
        return self.root / output

    def test_status_receipt_and_package(self):
        out = self.run_command()
        status, receipt = read_json(out / 'status.json'), read_json(out / 'netlist-post.json')
        self.assertEqual(status['state'], 'done')
        self.assertEqual(Path(status['outputs']['post_netlist']), out / 'post_netlist')
        self.assertEqual(receipt['producer']['tool'], 'ds')
        self.assertEqual(receipt['package']['dut'], 'post_netlist/dut.scs')
        post = read_json(out / 'post_netlist' / 'post.json')
        self.assertEqual(post['design'], {'design_id': 'design-1', 'family': 'f'})
        self.assertEqual(post['extraction']['producer'], {'tool': 'rc-annot'})
        self.assertEqual(post['extraction']['fingerprint'], {'geometry': 'g'})
        self.assertIsNone(post['extraction']['corner'])
        listed = read_json(out / 'artifacts.json')
        self.assertEqual(artifacts.verify(out / 'artifacts.json'), [])
        self.assertEqual((listed['state'], listed['result'], listed['run_id']), ('done', None, status['run_id']))
        self.assertEqual(listed['design']['design_id'], 'design-1')
        row, = listed['artifacts']
        self.assertEqual((row['kind'], row['path']), ('post_netlist', 'post_netlist'))
        self.assertEqual(set(read_json(out / row['files'])), {'dut.scs', 'em.s3p'})
        self.assertEqual([s['kind'] for s in row['from']], ['native_export', 'layout_interface', 'extraction'])
        self.assertEqual(row['identity'], {'design_id': 'design-1', 'layout_id': row['hash']})
        self.assertEqual(post['layout_id'], row['hash'])
        with self.assertRaisesRegex(FileExistsError, 'not empty'):
            self.run_command()
        self.assertEqual(read_json(out / 'artifacts.json'), listed)

    def test_the_package_has_no_pre_layout_model_options(self):
        # from a design simulated with them (kernel/prelayout.py) through the split export to the package: a double count of
        # the parasitic is no error anywhere, it only moves the numbers
        models, options = self.root / 'models.scs', self.root / 'options.scs'
        models.write_text(SECTIONS)
        options.write_text('parameters flag=1\n')
        write_json(self.root / 'binding.json', dict(
            read_json(ROOT / 'data/pdk_bindings/demo_a.json'), model_includes=[{'path': str(models), 'section': 'tt'}],
            pre_layout_models={'include': str(options)}))
        project = catalog.default_project('class_b', 'cmos', str(self.root / 'binding.json'))
        self.assertIs(project['pre_layout_models'], True)
        design = self.root / 'design'
        self.assertTrue(generator.generate(project, design)['pre_layout_models']['applied'])
        self.assertIn(str(options), (design / 'models.scs').read_text())
        receipt = native.export_generated(design, {'library': 'Private', 'cell': 'VCO', 'workspace': str(self.root)},
                                          self.root / 'export', hierarchy='split')
        out = self.run_command(models=receipt['model_includes'])
        post = read_json(out / 'post_netlist' / 'post.json')
        self.assertEqual(post['models'], [{'path': str(models), 'section': 'tt'}])
        self.assertEqual(post['pvt']['process'], {'ss': [{'path': str(models), 'section': 'ss'}]})
        for file in out.rglob('*'):
            if file.is_file():
                self.assertNotIn(options.name, file.read_text(), file)

    def test_a_refused_run_leaves_a_list_without_artifacts(self):
        write_json(self.root / 'native.json', {'status': 'prepared'})
        out = self.root / 'out'
        with self.assertRaisesRegex(ValueError, 'verified split'):
            native.main(['netlist-post', str(self.root / 'native.json'), '--interface', str(self.root / 'interface.json'),
                         '--output', str(out)])
        listed = read_json(out / 'artifacts.json')
        self.assertEqual((listed['state'], listed['artifacts']), ('failed', []))
        self.assertEqual(read_json(out / 'status.json')['state'], 'failed')

    def test_a_netlist_without_package_is_still_given(self):
        out = self.run_command(dict(GRAPH, ports=GRAPH['ports'] + [{'name': 'VDDB'}]))
        receipt = json.loads((out / 'netlist-post.json').read_text())
        self.assertEqual((receipt['status'], receipt['package']['status']), ('verified', 'failed'))
        self.assertTrue(any('VDDB' in w for w in receipt['warnings']))
        listed = read_json(out / 'artifacts.json')
        self.assertEqual((listed['state'], listed['result'], listed['artifacts']), ('done', 'failed', []))


if __name__ == '__main__':
    unittest.main()
