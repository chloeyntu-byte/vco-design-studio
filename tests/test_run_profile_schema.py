"""vco.run.profile.v1: a design with magnets says how they are solved (emx); a block without magnets says what is drawn instead."""
import copy
import unittest

from vco_studio.studio import handoff

BASE = {'schema': 'vco.run.profile.v1', 'created_by': 'ds', 'created': '', 'structure': {'family': 'f', 'variant': 'v', 'packs': []},
        'design': {'generated_dir': '/d'}, 'layout': {'interface': None, 'template': None, 'cell': 'C'}, 'run': {'root': '/r'},
        'tools': {'ds': {'root': '/host'}}, 'contract': {'tool': 'v1'}}
CORE = {'core_cell': 'CORE', 'core_instance': 'XCORE', 'generate': {'tool': 'layout-gen', 'command': 'c'},
        'extract': {'tool': 'rc-annot', 'form': 'rc', 'parasitics': 'rcc'}, 'cdl_command': ['/host/launch', '{design}', '{out}'],
        'netlist_post_command': ['/host/launch', '{design}', '{extraction}', '{out}']}


class RunProfile(unittest.TestCase):
    def profile(self, design=(), **sections):
        doc = dict(copy.deepcopy(BASE), **sections)
        doc['design'].update(copy.deepcopy(dict(design)))
        return handoff.validate(doc)

    def test_with_magnets(self):
        self.assertEqual(self.profile(emx={'f_max_hz': None, 'f_max_source': None}), [])
        self.assertTrue(self.profile())                       # neither emx nor a drawn cell: not a profile of either kind

    def test_without_magnets(self):
        self.assertEqual(self.profile(CORE), [])
        for key in CORE:
            self.assertTrue(self.profile({k: v for k, v in CORE.items() if k != key}), key)

    def test_a_command_is_an_argument_list(self):
        for bad in ('/host/launch {design}', [], ['/host/launch', 3]):
            self.assertTrue(self.profile(dict(CORE, cdl_command=bad)), bad)


if __name__ == '__main__':
    unittest.main()
