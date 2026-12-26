"""The pre-layout model options of a PDK in the automatic design: which design uses them, what the records say, and that a
result measured with them is never taken for one measured without."""
import copy
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vco_studio.autodesign import autosize as A, layout_estimate as L
from vco_studio.kernel import prelayout
from vco_studio.kernel.common import ROOT, read_json, write_json
from vco_studio.kernel.generator import generate, resolve_project
from vco_studio.measure import points

KEY = prelayout.KEY


class Models(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.tmp = Path(tmp.name).resolve()
        plain = read_json(ROOT / 'data/pdk_bindings/demo_a.json')
        (cls.tmp / 'options.scs').write_text('simulator lang=spectre\nparameters flag=1\n')
        write_json(cls.tmp / 'plain.json', plain)
        write_json(cls.tmp / 'stated.json', dict(plain, **{KEY: {'include': str(cls.tmp / 'options.scs')}}))

        spec = A.cell_spec                              # these bindings are files, not registered PDKs
        patch = mock.patch.object(A, 'cell_spec', lambda cell: spec(dict(cell, pdk='demo_a')))
        patch.start()
        cls.addClassCleanup(patch.stop)

    def cell(self, binding='stated', view=None):
        cell = {'family': 'class_b', 'variant': 'cmos', 'pdk': str(self.tmp / (binding + '.json')), 'f0_hz': 1e10, 'p_cap_mw': 5.0, 'tr_min': .3,
                'bank_style': 'scaled', 'capacitor': 'mom'}
        return dict(cell, **({L.VIEW: view} if view else {}))

    def settled(self, *a, **k):
        cell = self.cell(*a, **k)
        project = A._project(cell)
        L.settle_models(cell, project)
        return project

    def test_a_new_design_uses_them(self):
        self.assertIs(self.settled()[KEY], True)                                   # with the layout estimate off as well
        self.assertIs(self.settled(view={'source': 'estimate'})[KEY], True)
        self.assertIs(self.settled(view={'source': 'annotated', 'includes': ['metal']})[KEY], True)

    def test_elements_that_hold_the_contacts_turn_them_off(self):
        view = {'source': 'annotated', 'includes': ['contact_gate']}
        self.assertIs(self.settled(view=view)[KEY], False)
        self.assertTrue(L.holds_contacts({L.VIEW: view}))
        self.assertFalse(L.holds_contacts({}))
        self.assertNotIn(KEY, self.settled('plain', view=view))                    # nothing is written for a PDK without them

    def test_a_design_keeps_its_choice(self):
        begun_before = {k: v for k, v in A._project(self.cell()).items() if k != KEY}
        self.assertEqual(A.with_models_of(A._project(self.cell()), begun_before), begun_before)
        for choice in (True, False):
            self.assertIs(A.with_models_of(A._project(self.cell()), {KEY: choice})[KEY], choice)

    def test_asked_for_and_not_applied_is_said(self):
        project = A._project(self.cell())
        self.assertIsNone(A.models_record({k: v for k, v in project.items() if k != KEY}))
        self.assertIs(A.models_record(project)['applied'], True)
        self.assertNotIn('hint', A.models_record(dict(project, **{KEY: False})))
        copied = dict(project, binding=copy.deepcopy(resolve_project(A._project(self.cell('plain')))['binding']))
        said = A.models_record(copied)
        self.assertEqual((said['applied'], said['reason']), (False, 'the PDK binding states none'))
        self.assertIn('earlier binding', said['hint'])
        results = []
        for name, p in (('copied', copied), ('new', project)):
            generate(p, self.tmp / name)
            results.append({'_generated': str(self.tmp / name)})
        self.assertIsNone(A._models_missing(results[1:]))
        self.assertEqual(A._models_missing(results), said)
        self.assertIsNone(A._models_missing([{}, {'_generated': str(self.tmp / 'none')}]))

    def test_results_with_and_without_them_are_never_exchanged(self):
        on = A._project(self.cell())
        off, before = dict(on, **{KEY: False}), {k: v for k, v in on.items() if k != KEY}
        self.assertEqual(len({A._tsl_key(p) for p in (on, off, before)}), 3)        # the tank-scan cache of the cell
        ids = {}
        for name, p in (('on', on), ('off', off), ('before', before)):
            generate(p, self.tmp / ('key-' + name))
            ids[name] = points.design_facts(self.tmp / ('key-' + name))['design_id']    # what a point of a test is keyed with
        self.assertNotEqual(ids['on'], ids['off'])
        self.assertEqual(ids['off'], ids['before'])                                # the same circuit and models as before the key
        self.assertNotIn(KEY, A._scan_key(before))


if __name__ == '__main__':
    unittest.main()
