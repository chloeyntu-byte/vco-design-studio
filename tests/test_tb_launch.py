import fixture_env  # noqa: F401
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from synthetic_topology import use_two_banks
from vco_studio import catalog, generator, tb_launch
from vco_studio.common import read_json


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
                ports = [dict(port, suggested_role='external') for port in read_json(generated/'graph.json')['ports']]
                work = dict(library='Work', library_path=str(root/'Work'), cds_lib=str(root/'cds.lib'))
                result = tb_launch.build_request(generated, root, ports, work)
                self.assertEqual(result['schema'], 'vco.tb-request.v1')
                self.assertEqual(result['dut']['lib'], result['maestro']['lib'])
                self.assertEqual(result['maestro']['cell'], 'DUT_TB')
                self.assertEqual(result['temperature_c'], 40)
                self.assertEqual({r['name'] for r in result['registers']}, {'REG_main', 'REG_aux'} if auxiliary else {'REG_main'})
                members = {pin for r in result['registers'] for pin in r['members_lsb_first']}
                self.assertEqual({row['name'] for row in result['ports'] if row['role'] == 'register'}, members)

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
