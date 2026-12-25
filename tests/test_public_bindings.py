import fixture_env  # noqa: F401 - test bindings, no user site
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from vco_studio.kernel import site
from vco_studio.kernel.catalog import default_project
from vco_studio.kernel.generator import make_graph, validate_graph
from vco_studio.kernel.spec import validate


class UserBindingTests(unittest.TestCase):
    def test_user_identifier_resolves_without_technology_aliases(self):
        with tempfile.TemporaryDirectory() as folder:
            profile=Path(folder)/'site.json'
            bdir=Path(folder)/'bindings';bdir.mkdir()
            data=json.loads((Path(__file__).resolve().parents[1]/'data/pdk_bindings/demo_a.json').read_text())
            data['pdk']=dict(data['pdk'],id='my_devices',aliases=['My Devices'])
            data['name']='my_devices'
            (bdir/'my_devices.json').write_text(json.dumps(data))
            profile.write_text(json.dumps({'binding_dirs':[str(bdir)]}))
            from vco_studio.kernel import pdkreg
            with patch.dict(os.environ,{'VCO_SITE':str(profile)}):
                site.reset_cache();pdkreg.reset_cache()
                try:
                    spec,_=validate({'pdk':'my_devices','frequency_band_hz':[7e9,9e9],'power_max_mw':5,'vdd_v':1.1})
                    project=default_project('class_b','nmos',spec=spec)
                    graph,resolved=make_graph(project)
                    self.assertEqual(project['pdk'],'my_devices')
                    self.assertEqual(project['parameters']['vdd'],1.1)
                    self.assertTrue(validate_graph(graph,resolved['binding'])['valid'])
                    spec,_=validate({'pdk':'My Devices','frequency_band_hz':[7e9,9e9],'power_max_mw':5})
                    self.assertEqual(spec['pdk'],'my_devices')
                finally:
                    site.reset_cache();pdkreg.reset_cache()

    def test_unregistered_identifier_is_actionable(self):
        with self.assertRaisesRegex(ValueError,'not registered.*launch pdk onboard'):
            validate({'pdk':'nosuch','frequency_band_hz':[7e9,9e9],'power_max_mw':5})
