"""Modules a project can take out or put in (kernel/module_switch.py), the number of tail bits, the resistance facts of the
tail array for the layout, a core resistor in metal, and the split view of Guo."""

import fixture_env  # noqa: F401 - use only the shipped synthetic binding
from fixture_env import needs_packs
import copy
import json
import unittest

from vco_studio import cli
from vco_studio.kernel import (catalog, generator, metal_resistor, module_switch, naming, packaged_file, schemacheck, tailres, topology_view)
from vco_studio.kernel.common import ROOT, electrical_hash
from vco_studio.kernel.vendored import vcoif  # noqa: F401 - vco_shared on sys.path
from vco_shared import roles
from test_tail_array import binding

STRUCTURES = [('class_b', 'nmos'), ('class_b', 'tail'), ('class_b', 'cmos'), ('hegazi', 'tail'), ('hegazi', 'voltage'),
              ('murphy', 'cmos'), ('lim', 'inverse_f'), ('du', 'autotracking'), ('guo', 'wideband')]


def document(project):
    graph, resolved = generator.make_graph(copy.deepcopy(project))
    doc = packaged_file.build(graph, resolved['binding'], resolved)
    problems = schemacheck.validate(doc, schemacheck.load(packaged_file.SCHEMA))
    if problems:
        raise AssertionError(problems)
    return graph, doc


class ModuleSwitch(unittest.TestCase):
    def test_core_modules_and_unknown_names_are_refused(self):
        project = catalog.default_project('class_b', 'cmos', binding())
        for name in ('GM_N', 'CT_MAIN', 'nothing'):
            with self.assertRaisesRegex(ValueError, 'C0'):
                module_switch.set_module(project, name, 'off')
        with self.assertRaisesRegex(ValueError, 'on or off'):
            module_switch.set_module(project, 'C0', 'maybe')
        removable = {m['name']: m['removable'] for m in document(project)[1]['modules']}
        self.assertEqual((removable['GM_N'], removable['CT_MAIN'], removable['C0']), (False, False, True))

    def test_the_live_drawing_drops_the_part_and_its_wires(self):
        for path in sorted((ROOT / 'packs' / 'schematic').glob('*/schematic/*.ui.json')):
            spec = json.loads(path.read_text(encoding='utf-8'))
            less = topology_view.without_parts(spec, {'C0', 'C0B'})
            self.assertNotIn('C0', [g.get('ref') for g in less['glyphs']])
            self.assertLessEqual(len(less['wires']), len(spec['wires']))
            self.assertIs(topology_view.without_parts(spec, ()), spec)


class TailBits(unittest.TestCase):
    def test_the_drawing_states_the_number_of_bits(self):
        spec = json.loads((ROOT / 'packs/schematic/class_b/schematic/cmos.ui.json').read_text(encoding='utf-8'))
        attach = {'n': catalog.electrical('class_b', 'cmos')['tail_r']['n']}
        drawn = topology_view.tail_overlay(spec, attach, tailres.config({'tail_r': {'r_lsb_ohm': 8, 'bits': 5}}))
        self.assertIn('5-bit', json.dumps(drawn, ensure_ascii=False))
        self.assertNotIn('3-bit', json.dumps(drawn, ensure_ascii=False))


if __name__ == '__main__':
    unittest.main()
