"""Ideal differential L from Cfix (ideal_passive.cfix_f): formula, port, units, and what stays the user's own."""
import fixture_env  # noqa: F401 - use only the shipped synthetic binding
from fixture_env import needs_packs
import json
import math
import os
import tempfile
import unittest
from pathlib import Path

from vco_studio.kernel import catalog, ideal_passive
from vco_studio.kernel.generator import make_graph

FAMILIES = ('class_b', 'hegazi', 'lim', 'guo')


def project(family='class_b', **passive):
    p = catalog.default_project(family)
    if passive:
        p['ideal_passive'] = passive
    return p


class CfixTests(unittest.TestCase):
    def estimate(self, p):
        graph, resolved = make_graph(p)
        return ideal_passive.estimate(graph, dict(resolved, ideal_passive=p.get('ideal_passive', {}))), graph

    def test_the_generated_inductor_is_that_value(self):
        graph, _ = make_graph(project(cfix_f=80e-15))
        expected = self.estimate(project(cfix_f=80e-15))[0]['inductance_h']
        given = make_graph(project(inductance_h=expected))[0]
        coils = lambda g: [i['parameters']['l'] for i in g['instances'] if i['role'] == 'ind']
        for a, b in zip(coils(graph), coils(given)):
            self.assertAlmostEqual(a / b, 1, places=6)

    def test_a_given_l_wins_over_cfix_and_nothing_changes_without_the_key(self):
        graph = lambda p: json.dumps(make_graph(p)[0]['instances'], sort_keys=True, default=str)
        self.assertEqual(graph(project(inductance_h=5e-10)), graph(project(inductance_h=5e-10, cfix_f=80e-15)))
        out, _ = self.estimate(project())
        self.assertNotIn('cfix_f', out)

    def test_settings(self):
        self.assertEqual(ideal_passive.settings({'ideal_passive': {'cfix_f': 0}}), {'cfix_f': 0.0})
        for bad in ({'cfix_f': -1e-15}, {'cfix_f': 'x'}, {'inductance_from': 'user'}, {'c': 1}):
            with self.assertRaises(ValueError):
                ideal_passive.settings({'ideal_passive': bad})

@unittest.skipUnless(os.environ.get('DISPLAY'), 'Requires actual X11 display')
class PanelTests(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        from vco_studio.studio.ui import StudioApp
        self.tmp = tempfile.TemporaryDirectory()
        self.root = tk.Tk()
        self.app = StudioApp(self.root, project=project(), runtime=Path(self.tmp.name) / 'runtime')
        self.panel = self.app.array_panel
        self.panel.refresh()

    def tearDown(self):
        self.root.destroy()
        self.tmp.cleanup()

    def expected(self, cfix):
        out = ideal_passive.estimate(*self.basis(cfix))
        return 1e9 * out['inductance_h']

    def basis(self, cfix):
        graph, resolved = make_graph(project(cfix_f=cfix))
        return graph, dict(resolved, ideal_passive={'cfix_f': cfix})

    def test_cfix_sets_l_and_a_typed_l_is_kept(self):
        panel = self.panel
        panel.cfix.set('80')
        panel.refresh()
        self.assertAlmostEqual(float(panel.l_h.get()), self.expected(80e-15), places=3)
        saved = self.app.collect_project()
        self.assertEqual(saved['ideal_passive']['inductance_from'], 'cfix')
        self.assertAlmostEqual(saved['ideal_passive']['cfix_f'], 80e-15)
        self.assertIn('design frequency', panel.l_note.get())
        panel.load(json.loads(json.dumps(saved)))                       # reload: still automatic
        panel.refresh()
        self.assertFalse(panel.manual_l)
        panel.l_h.set('0.9')
        panel.refresh()
        panel.cfix.set('120')
        panel.refresh()
        self.assertEqual(panel.l_h.get(), '0.9')
        kept = self.app.collect_project()['ideal_passive']
        self.assertNotIn('inductance_from', kept)
        self.assertAlmostEqual(kept['inductance_h'], 0.9e-9)
        self.assertIn('your own value', panel.l_note.get())
        panel.recompute()
        self.assertAlmostEqual(float(panel.l_h.get()), self.expected(120e-15), places=3)


if __name__ == '__main__':
    unittest.main()
