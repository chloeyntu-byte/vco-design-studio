import fixture_env  # noqa: F401
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from synthetic_topology import use_two_banks
from vco_studio import catalog, generator, tb_launch
from vco_studio.common import read_json
from vco_studio.schematic_bus import BIT, BUS, interface_ports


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
                self.assertEqual({r['name'] for r in result['registers']}, {'REG_main', 'REG_aux'} if auxiliary else {'REG_main'})
                members = {pin for r in result['registers'] for pin in r['members_lsb_first']}
                self.assertEqual({row['name'] for row in result['ports'] if row['role'] == 'register'}, members)
                self.assertTrue(all(BIT.fullmatch(member) for member in members))
                self.assertEqual(len(result['buses']), 2 if auxiliary else 1)
                for row in result['registers']:
                    prefix = row['name'][4:].upper()
                    self.assertEqual(row['members_lsb_first'], [f'{prefix}<{k}>' for k in range(row['width'])])
                    self.assertIn(f"{prefix}<{row['width'] - 1}:0>", result['buses'])

    def test_delivery_adapter_uses_native_receipt_aliases(self):
        spec = {'ports': [{'name': 'MAIN_B0', 'net': 'MAIN_B0'}, {'name': 'VSS', 'net': '0'}],
                'registers': [{'members_lsb_first': ['MAIN_B0', 'MAIN_B1']}], 'source': {}}
        tb_launch.apply_native_control_ports(spec, {})
        self.assertEqual(spec['ports'][0]['name'], 'MAIN_B0')
        tb_launch.apply_native_control_ports(spec, {'control_bit_aliases': {'MAIN_B0': 'MAIN<0>', 'MAIN_B1': 'MAIN<1>'},
                                                     'control_ports': {'MAIN<1:0>': ['MAIN<1>', 'MAIN<0>']}})
        self.assertEqual(spec['ports'], [{'name': 'MAIN<0>', 'net': 'MAIN<0>'}, {'name': 'VSS', 'net': '0'}])
        self.assertEqual(spec['registers'][0]['members_lsb_first'], ['MAIN<0>', 'MAIN<1>'])
        self.assertEqual(spec['source']['port_buses'], {'MAIN<1:0>': ['MAIN<1>', 'MAIN<0>']})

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
