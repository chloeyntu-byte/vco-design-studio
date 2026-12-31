import fixture_env  # noqa: F401
from fixture_env import needs_packs
from contextlib import ExitStack
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from synthetic_topology import use_two_banks
from vco_studio.kernel import catalog, generator, schematic_bus
from vco_studio.studio import tb_launch
from vco_studio.kernel.common import evaluate_expression, read_json
from vco_studio.measure import tb as measure_tb
from vco_studio.measure.tb import supply_roles
from vco_studio.kernel.schematic_bus import BIT, BUS, interface_ports


class HandoffTests(unittest.TestCase):
    def test_generated_class_b_and_aux_registers(self):
        for variant, auxiliary in (('nmos', False), ('tail', False), ('tail', True)):
            with self.subTest(variant=variant, aux=auxiliary), TemporaryDirectory() as tmp, ExitStack() as stack:
                if auxiliary:
                    use_two_banks(stack)
                root = Path(tmp)
                generated = root/'generated'
                project = catalog.default_project('class_b', variant)
                project.update(target_cell='DUT')
                project['parameters'].update(temp_c=40)
                generator.generate(project, generated)
                ports = [dict(port, suggested_role='external', members=[
                    f'{bus[1]}<{k}>' for k in reversed(range(int(bus[2]) + 1))] if (bus := BUS.fullmatch(port['name']))
                    else [port['name']]) for port in interface_ports(read_json(generated/'graph.json'))]
                work = dict(library='Work', library_path=str(root/'Work'), cds_lib=str(root/'cds.lib'))
                result = tb_launch.build_request(generated, root, ports, work)
                self.assertEqual(result['schema'], 'vco.tb-request.v1')
                self.assertEqual(result['dut']['lib'], result['maestro']['lib'])
                self.assertEqual(result['maestro']['cell'], 'DUT_TB')
                self.assertEqual(result['temperature_c'], 40)
                # what the window opens with; a measurement of the same design keeps the identity it had before
                self.assertEqual(result['analysis'], {'frequency_hz': result['analysis']['frequency_hz'], 'harmonics': 15,
                                                      'noise_sweep': {'start_hz': 1e5, 'stop_hz': 1e7, 'scale': 'log', 'points': 1},
                                                      'dc_operating_point': True})
                fake = Mock(classify_ports=lambda _: {'ports': ports})
                with patch('vco_studio.measure.tools.module', lambda tool, name=None: fake):
                    measured = measure_tb.base_request(generated, root, work=work)
                self.assertEqual(measured['analysis'], {'frequency_hz': result['analysis']['frequency_hz'], 'harmonics': 15,
                                                        'offsets_hz': [10000.]})
                self.assertEqual({r['name'] for r in result['registers']}, {'REG_main', 'REG_aux'} if auxiliary else {'REG_main'})
                members = {pin for r in result['registers'] for pin in r['members_lsb_first']}
                self.assertEqual({row['name'] for row in result['ports'] if row['role'] == 'register'}, members)
                self.assertTrue(all(BIT.fullmatch(member) for member in members))
                self.assertEqual(len(result['buses']), 2 if auxiliary else 1)
                for row in result['registers']:
                    prefix = row['name'][4:].upper()
                    self.assertEqual(row['members_lsb_first'], [f'{prefix}<{k}>' for k in range(row['width'])])
                    self.assertIn(f"{prefix}<{row['width'] - 1}:0>", result['buses'])

    def test_corners_follow_the_bias_table(self):
        table = {'param': 'vdc', 'register': 'main', 'points': {'15': 0.5, '0': 0.2, '8': 0.3}}
        request = {'variables': {'MAIN_CODE': 8, 'VDC': 0.3}}
        got = tb_launch.code_corners({'bias_table': table}, request)
        self.assertEqual([(c['name'], c['variables']) for c in got], [
            ('CODE_00', {'MAIN_CODE': 0, 'VDC': 0.2}), ('CODE_08', {'MAIN_CODE': 8, 'VDC': 0.3}),
            ('CODE_15', {'MAIN_CODE': 15, 'VDC': 0.5})])
        self.assertEqual(tb_launch.code_corners({}, request), [])
        self.assertEqual(tb_launch.code_corners({'bias_table': table}, {'variables': {'MAIN_CODE': 8}}), [])   # no VDC source

    def test_start_kick_is_that_of_the_generated_testbench(self):
        """Every structure, at the template supply and at another one: the same nodes at the same voltages."""
        with TemporaryDirectory() as tmp:
            for family in catalog.list_studio_families():
                for variant in family['variants']:
                    for vdd in (None, 1.1):
                        project = catalog.default_project(family['id'], variant['id'])
                        if vdd:
                            project['parameters']['vdd'] = vdd
                        out = Path(tmp)/('%s_%s_%s' % (family['id'], variant['id'], vdd))
                        generator.generate(project, out)
                        graph = read_json(out/'graph.json')
                        values = {'VDD': float(graph['parameters']['vdd']), 'VDC': float(graph['parameters']['vdc'])}
                        line = next(x for x in (out/'tb.scs').read_text().splitlines() if x.startswith('ic '))
                        stated = {k: float(v) for k, v in (part.split('=') for part in line.split()[1:])}
                        kick = tb_launch.start_kick(read_json(out/'project.json'), graph, values)
                        with self.subTest(family=family['id'], variant=variant['id'], vdd=vdd):
                            self.assertEqual(sorted(kick), sorted(stated))
                            for node, text in kick.items():
                                self.assertAlmostEqual(evaluate_expression(text, values), stated[node], delta=1e-7)

    def test_delivery_adapter_uses_native_receipt_aliases(self):
        spec = {'ports': [{'name': 'MAIN_B0', 'net': 'MAIN_B0'}, {'name': 'VSS', 'net': '0'}],
                'registers': [{'members_lsb_first': ['MAIN_B0', 'MAIN_B1']}], 'source': {}}
        schematic_bus.apply_native_control_ports(spec, {})
        self.assertEqual(spec['ports'][0]['name'], 'MAIN_B0')
        schematic_bus.apply_native_control_ports(spec, {'control_bit_aliases': {'MAIN_B0': 'MAIN<0>', 'MAIN_B1': 'MAIN<1>'},
                                                     'control_ports': {'MAIN<1:0>': ['MAIN<1>', 'MAIN<0>']}})
        self.assertEqual(spec['ports'], [{'name': 'MAIN<0>', 'net': 'MAIN<0>'}, {'name': 'VSS', 'net': '0'}])
        self.assertEqual(spec['registers'][0]['members_lsb_first'], ['MAIN<0>', 'MAIN<1>'])
        self.assertEqual(spec['source']['port_buses'], {'MAIN<1:0>': ['MAIN<1>', 'MAIN<0>']})

    def test_a_dut_of_an_earlier_design_is_reported(self):
        from vco_studio.kernel import cellguard, libcheck, schematic
        pins = {'status': 'ok', 'cells': 1, 'problems': [], 'found': [], 'repaired': [], 'users': []}
        with TemporaryDirectory() as tmp, patch.object(libcheck, 'check', side_effect=lambda *a, **k: pins) as check:
            root = Path(tmp)
            library, run = root/'Work', root/'run'
            (library/'DUT'/'schematic').mkdir(parents=True)
            (library/'DUT'/'symbol').mkdir()
            run.mkdir()
            designs = {}
            for name, bits, scale in (('first', 3, 1.0), ('sized', 3, 1.2), ('wider', 4, 1.0)):
                project = catalog.default_project('class_b', 'nmos')
                project['parameters'].update(bank_cap_scale=scale)
                project['registers'] = {'main': {'bits': bits, 'value': 1}}
                generator.generate(project, root/name)
                designs[name] = root/name
            dut = dict(lib='Work', cell='DUT', view='schematic', symbol_view='symbol')
            use = lambda name: tb_launch._export_locked(designs[name], root, dict(library_path=str(library), cds_lib=str(root/'cds.lib')), dut, None,
                                                        None, None, library/'DUT')
            self.assertIsNone(use('sized'))                     # the library does not say what it holds
            graph = read_json(designs['first']/'graph.json')
            prep = schematic.prepare('class_b', 'nmos', graph=graph, binding=read_json(designs['first']/'binding.json'))
            (run/'packaged-graph.json').write_text(json.dumps(prep['packaged']))
            (run/'native-receipt.json').write_text(json.dumps(
                {'design': {'graph_hash': read_json(designs['first']/'manifest.json')['graph_hash']}}))
            cellguard.record_generation(library, 'DUT', ['DUT'], run/'native-receipt.json')
            self.assertIsNone(use('first'))
            self.assertIn('earlier version of this design', use('sized'))
            with self.assertRaisesRegex(ValueError, 'other pins'):
                use('wider')
            # the pins are read from disk first, repaired where possible; what stays wrong stops the hand-off by name
            self.assertTrue(check.call_args.kwargs['repair'])
            pins.update(status='mismatch', problems=['DUT/schematic instance GM: terminals not connected: SP'])
            with self.assertRaisesRegex(ValueError, 'GM: terminals not connected: SP. Generate the design again'):
                use('first')
            pins.update(locked=['DUT/schematic'])
            with self.assertRaisesRegex(ValueError, 'Close it in Virtuoso without saving'):
                use('first')

    def test_em_views_of_the_design_reach_the_testbench(self):
        from vco_studio.kernel import cellguard
        with TemporaryDirectory() as tmp:
            library = Path(tmp)/'Work'
            library.mkdir()
            work = dict(library='Work', library_path=str(library))
            receipt = Path(tmp)/'native-receipt.json'
            def built(**values):
                receipt.write_text(json.dumps(dict(values, design={'graph_hash': '0' * 64})))
                cellguard.record_generation(library, 'DUT', ['DUT'], receipt)
            views = lambda **simulation: [(v['library'], v['cell'], v['view']) for v in
                                          tb_launch.design_cell_views({'target_cell': 'DUT', 'simulation': simulation}, work)]
            whole = dict(passive_nport={'interface': 'i.json', 'touchstone': 'p.s18p'})
            magnets = dict(passive_model={'magnets': {'L_TANK': {'kind': 'em'}, 'L_TAIL': {'kind': 'em_fit'},
                                                      'L_X': {'kind': 'ideal'}}})
            self.assertEqual(views(), [])
            with self.assertRaisesRegex(ValueError, 'Generate the design'):
                views(**whole)                                        # nothing built yet
            built(configs={'config': 'schematic'})
            with self.assertRaisesRegex(ValueError, 'Generate the design'):
                views(**whole)                                        # built with ideal magnets
            built(configs={'config_nport': 'schematic_nport_sim'}, nport_verification={'status': 'ok'})
            self.assertEqual(views(**whole), [('Work', 'DUT_PASSIVE', 'schematic_nport_sim')])
            built(magnet_models={'cells': {'DUT_LT': {'magnet': 'L_TANK'}, 'DUT_LS': {'magnet': 'L_TAIL'}}})
            self.assertEqual(views(**magnets), [('Work', 'DUT_LT', 'schematic_nport'), ('Work', 'DUT_LS', 'schematic_fit')])

    def test_local_discovery_precedes_configured_folder(self):
        with TemporaryDirectory() as tmp:
            parent = Path(tmp)
            studio = parent/'studio'
            studio.mkdir()
            local, fallback = parent/'vco-tb-generator', parent/'other'
            for folder in (local, fallback):
                (folder/'vco_tbgen').mkdir(parents=True)
                (folder/'vco_tbgen'/'__main__.py').touch()
                (folder/'vco-tbgen').touch()
            with patch.object(tb_launch.site, 'tool_path', return_value=fallback):
                self.assertEqual(tb_launch.discover(studio), local)
                (local/'vco-tbgen').unlink()
                self.assertEqual(tb_launch.discover(studio), fallback)
