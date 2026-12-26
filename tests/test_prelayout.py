"""Pre-layout model options of a PDK (kernel/prelayout.py): off without a project key or without the binding's block, the
last model include when on, recorded, and never in the native views the layout is extracted into."""
import fixture_env  # noqa: F401 - test bindings, no user site
import copy
import json
import tempfile
import unittest
from pathlib import Path

from vco_studio.kernel import catalog, generator, native, pdkreg, prelayout
from vco_studio.kernel.common import ROOT, read_json, write_json
from vco_studio.kernel.schematic_bus import interface_ports
from vco_studio.measure.pvtcond import derive_corner
from vco_studio.studio import tb_launch

KEY = prelayout.KEY
DESIGN = ('circuit.scs', 'tb.scs', 'models.scs', 'graph.json')
IDENTITIES = ('graph_hash', 'physical_identity', 'binding_hash', 'model_identity', 'model_files')


class PreLayoutModels(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.tmp = Path(tmp.name).resolve()
        cls.plain = read_json(ROOT / 'data/pdk_bindings/demo_a.json')
        cls.options = cls.tmp / 'options.scs'
        cls.options.write_text('simulator lang=spectre\no options redefinedparams=warning\n'
                               'parameters flag_a=1 // the first\n+ flag_b=0.5\n')
        cls.stated = dict(copy.deepcopy(cls.plain), **{KEY: {'include': str(cls.options), 'note': 'test'}})
        write_json(cls.tmp / 'plain.json', cls.plain)
        write_json(cls.tmp / 'stated.json', cls.stated)
        cls.made = {}

    def project(self, binding, **keys):
        project = catalog.default_project('class_b', 'cmos', str(self.tmp / (binding + '.json')))
        project.pop(KEY, None)
        return dict(project, **keys)

    def design(self, name, project):
        """(folder, manifest) of the generated project, made once."""
        if name not in self.made:
            generator.generate(project, self.tmp / name)
            self.made[name] = self.tmp / name
        return self.made[name], read_json(self.made[name] / 'manifest.json')

    def variants(self):
        return {'no_block': self.design('no_block', self.project('plain')),
                'no_key': self.design('no_key', self.project('stated')),
                'off': self.design('off', self.project('stated', **{KEY: False})),
                'no_block_on': self.design('no_block_on', self.project('plain', **{KEY: True})),
                'on': self.design('on', self.project('stated', **{KEY: True}))}

    def test_new_projects_state_it_only_when_the_pdk_has_it(self):
        self.assertIs(catalog.default_project('class_b', 'cmos', str(self.tmp / 'stated.json'))[KEY], True)
        self.assertNotIn(KEY, catalog.default_project('class_b', 'cmos', str(self.tmp / 'plain.json')))
        self.assertNotIn(KEY, catalog.default_project('class_b', 'cmos'))

    def test_off_is_the_design_without_the_option(self):
        made = self.variants()
        folder, manifest = made['no_block']
        for name in ('no_key', 'off', 'no_block_on'):
            other, record = made[name]
            for file in DESIGN:
                self.assertEqual((folder / file).read_bytes(), (other / file).read_bytes(), (name, file))
            for key in IDENTITIES:
                self.assertEqual(manifest[key], record[key], (name, key))
        self.assertNotIn(KEY, manifest)
        self.assertNotIn(KEY, made['no_key'][1])
        self.assertEqual(made['off'][1][KEY], {'applied': False, 'reason': 'off in the project'})
        self.assertEqual(made['no_block_on'][1][KEY], {'applied': False, 'reason': 'the PDK binding states none'})

    def test_on_adds_the_file_after_the_models_and_changes_the_identity(self):
        made = self.variants()
        (off, plain), (on, manifest) = made['off'], made['on']
        self.assertEqual((on / 'models.scs').read_text(), (off / 'models.scs').read_text() + 'include "%s"\n' % self.options)
        for file in ('circuit.scs', 'tb.scs', 'graph.json'):
            self.assertEqual((off / file).read_bytes(), (on / file).read_bytes(), file)
        self.assertEqual(manifest['graph_hash'], plain['graph_hash'])
        self.assertNotEqual(manifest['physical_identity'], plain['physical_identity'])
        self.assertNotEqual(manifest['binding_hash'], plain['binding_hash'])
        self.assertEqual({k: manifest[KEY][k] for k in ('applied', 'parameters')},
                         {'applied': True, 'parameters': {'flag_a': '1', 'flag_b': '0.5'}})

    def test_a_resolved_project_can_be_generated_again_and_turned_off(self):
        on, manifest = self.variants()['on']
        stored = read_json(on / 'project.json')
        _, again = self.design('again', stored)
        self.assertEqual(again['physical_identity'], manifest['physical_identity'])
        _, off = self.design('turned_off', dict(stored, **{KEY: False}))
        self.assertEqual(off['physical_identity'], self.variants()['off'][1]['physical_identity'])

    def test_corners_keep_it(self):
        binding = generator.resolve_project(self.project('stated', **{KEY: True}))['binding']
        found = derive_corner(dict(binding, model_includes=binding['model_includes'][-1:]), 'ss')
        self.assertEqual((found['status'], found['model_includes']), ('supported', [{'path': str(self.options)}]))

    def test_the_testbench_has_it_and_the_native_views_do_not(self):
        on = self.variants()['on'][0]
        graph = read_json(on / 'graph.json')
        ports = [dict(p, suggested_role={'VDD': 'supply', 'VDDB': 'supply', 'VDC': 'bias'}.get(p['name'], 'external'),
                      members=[p['name']]) for p in interface_ports(graph)]
        work = dict(library='Work', library_path=str(self.tmp / 'Work'), cds_lib=str(self.tmp / 'cds.lib'))
        try:
            models = tb_launch.build_request(on, self.tmp, ports, work)['models']
        except ValueError:                      # bus members are the TB Generator's to classify
            models = tb_launch._model_rows(read_json(on / 'binding.json'))
        self.assertEqual(models[-1], {'path': str(self.options)})
        requests = {}
        for name in ('on', 'off'):
            folder = self.variants()[name][0]
            native.export(read_json(folder / 'graph.json'), read_json(folder / 'binding.json'),
                          {'library': 'Private', 'cell': 'DUT'}, self.tmp / ('native_' + name))
            text = ''.join(f.read_text() for f in sorted((self.tmp / ('native_' + name)).iterdir()) if f.is_file())
            self.assertNotIn(str(self.options), text.replace(json.dumps({'include': str(self.options)})[1:-1], ''))
            requests[name] = text.replace('native_' + name, 'native')
        self.assertEqual(requests['on'], requests['off'])

    def test_a_missing_file_and_a_wrong_value_are_refused(self):
        lost = dict(copy.deepcopy(self.plain), **{KEY: {'include': str(self.tmp / 'lost.scs')}})
        project = dict(self.project('plain'), binding=lost)
        generator.resolve_project(project)                                   # not used: nothing to miss
        with self.assertRaisesRegex(FileNotFoundError, 'pre-layout model options'):
            generator.resolve_project(dict(project, **{KEY: True}))
        with self.assertRaisesRegex(ValueError, 'true or false'):
            generator.resolve_project(dict(project, **{KEY: 'on'}))

    def test_the_binding_check_names_it_only_when_stated(self):
        def rows(binding):
            return {i['capability']: i['status'] for i in pdkreg.check(binding)['items'] if i['capability'] == 'models.pre_layout'}
        self.assertEqual(rows(self.plain), {})
        self.assertEqual(rows(self.stated), {'models.pre_layout': 'ok'})
        self.assertEqual(rows(dict(self.stated, **{KEY: {'include': str(self.tmp / 'lost.scs')}})), {'models.pre_layout': 'missing'})


if __name__ == '__main__':
    unittest.main()
