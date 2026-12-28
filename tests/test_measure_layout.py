"""measure layout-context: the inductance between the contacts, the names, the element table, the command."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

import layout_fakes as F
from vco_studio.kernel import artifacts
from vco_studio.kernel.vendored import artifacts as shared
from vco_studio.measure import describe, elements, layoutctx, layoutfile

ROOT = Path(__file__).resolve().parents[1]


class Context(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.tmp = Path(tmp.name)
        cls.design = F.design(cls.tmp / 'gen')
        cls.post = F.package(cls.design, cls.tmp / 'post')
        cls.table = F.table(cls.tmp / 'elements.json')

    def test_matrix_and_mapping(self):
        doc, made = layoutctx.build(self.table, self.design, self.post)
        taps = doc['tank']['taps']
        self.assertEqual([t['net'] for t in taps], ['CT_MAIN/IB0', 'CT_MAIN/IB1', 'CT_MAIN/IB2', 'CT_MAIN/IB3', 'C0', 'GM_N', 'GM_P'])
        self.assertEqual([t['slot'] for t in taps], ['main'] * 4 + ['fixed_cap', 'gm', 'gm'])
        self.assertEqual([t.get('bit') for t in taps], [0, 1, 2, 3, None, None, None])
        np.testing.assert_allclose(doc['tank']['l_diff_h'], F.matrix(len(taps)), rtol=1e-5)
        self.assertEqual(doc['tank']['f_hz'], F.F)
        self.assertEqual((doc['structure'], doc['pdk']), ('class_b/cmos', made['facts']['pdk']))     # the site of the run
        given = json.loads(self.table.read_text())
        self.assertEqual((doc['elements'], doc['includes'], doc['kept']), (given['elements'], ['contact_gate'], 1))
        self.assertEqual(doc['design']['design_id'], made['facts']['design_id'])
        self.assertEqual(sorted(doc['from']), ['cdl', 'elements', 'passive_nport'])
        self.assertEqual(doc['from']['cdl'], given['from']['cdl'])
        between = layoutctx.build(self.table, self.design, self.post, f_ghz=9)[0]
        np.testing.assert_allclose(between['tank']['l_diff_h'], F.matrix(len(taps)), rtol=1e-5)

    def refused(self, words, table=None, post=None, **kw):
        with self.assertRaisesRegex(ValueError, words):
            layoutctx.build(table or self.table, self.design, post or self.post, **kw)

    def test_refusals(self):
        self.refused('outside the S-parameters', f_ghz=20)
        self.refused('no S-parameters', post=F.package(self.design, self.tmp / 'bare', nport=False))
        self.refused('for the structure', table=F.table(self.tmp / 's.json', structure='hegazi/tail'))
        self.refused('no element table', table=F.table(self.tmp / 'e.json', elements=[]))
        self.refused('schema', table=F.table(self.tmp / 'v.json', schema='other'))
        row = {'id': 'a', 'type': 'C', 'nodes': ['CT_MAIN/IB9/P', 'VSS'], 'value': 1e-15, 'source': 'annotated'}
        self.refused('CT_MAIN/IB9', table=F.table(self.tmp / 'n.json', elements=[row]))

    def test_notes_name_resistors_and_other_sizes(self):
        scale = {'instance': 'CT_MAIN/IB3/MSW', 'param': 'w', 'ref': 1.0, 'fixed': 0.0, 'per_unit': 1e-15}
        rows = [{'id': 'r', 'type': 'R', 'nodes': ['CT_MAIN/IB3/P', 'OUTP'], 'value': 1.0, 'source': 'annotated'},
                {'id': 'c', 'type': 'C', 'nodes': ['CT_MAIN/IB3/BOT_P', 'CT_MAIN/IB3/BOT_N'], 'value': 1e-15,
                 'source': 'annotated', 'scale': scale}]
        notes = ' | '.join(layoutctx.build(F.table(self.tmp / 'r.json', elements=rows), self.design, self.post)[0]['notes'])
        self.assertIn('resistor element', notes)
        self.assertIn('CT_MAIN/IB3/MSW: the design has w', notes)

    def measure(self, *argv):
        return subprocess.run([str(ROOT / 'measure'), 'layout-context', *map(str, argv)], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, universal_newlines=True, timeout=300,
                              env=dict(os.environ, VCO_STUDIO_PYTHON=sys.executable))

    def test_contact_ports_become_names_of_the_schematic(self):
        ports = ['OUTP__B3', 'OUTN__B0', 'OUTP__GM_N', 'OUTN__C0', 'VDD', 'MAIN<3>']
        rows = [{'id': 'e%d' % i, 'type': 'C', 'nodes': [n, 'VSS'], 'value': 1e-15, 'source': 'annotated'} for i, n in enumerate(ports)]
        doc = layoutctx.build(F.table(self.tmp / 'ports.json', elements=rows, ground='VSS', source='annotated'),
                              self.design, self.post)[0]
        self.assertEqual([r['nodes'][0] for r in doc['elements']],
                         ['CT_MAIN/IB3/P', 'CT_MAIN/IB0/N', 'GM_N/DP', 'C0/n', 'VDD', 'MAIN<3>'])
        self.assertEqual([r['id'] for r in doc['elements']], [r['id'] for r in rows])
        self.assertEqual((doc['ground'], doc['source']), ('VSS', 'annotated'))
        lost = [dict(rows[0], nodes=['OUTP__B9', 'NOWHERE'])]
        self.refused(r'2 node name\(s\).*NOWHERE.*OUTP__B9', table=F.table(self.tmp / 'lost.json', elements=lost))

    def test_fields_that_are_not_applied_are_refused(self):
        """Fields this side does not apply stop the command; empty ones say that there are none."""
        plain = json.loads(self.table.read_text())
        coupled = [dict(plain['elements'][0], coupled={'cell': 'X'})] + plain['elements'][1:]
        for name, more in (('coupled', dict(elements=coupled)), ('corrections', dict(corrections=[{'source': 'unshielded'}])),
                           ('devices', dict(devices=[{'instance': 'X', 'ad': 1e-13}]))):
            with self.subTest(name):
                given = F.table(self.tmp / (name + '.json'), **more)
                self.refused(name + '.*not support', table=given)
                done = self.measure('--elements', given, '--design', self.design, '--post', self.post, '-o', self.tmp / name / 'x.json')
                self.assertEqual(done.returncode, 2, done.stderr[-2000:])
                self.assertIn('coupled / corrections / devices', done.stderr)
                self.assertFalse((self.tmp / name).exists())
        with self.assertRaisesRegex(elements.ElementError, 'coupled'):
            elements.check(coupled)
        self.assertEqual(layoutctx.build(F.table(self.tmp / 'none.json', corrections=[], devices=[]), self.design, self.post)[0]['elements'],
                         layoutctx.build(self.table, self.design, self.post)[0]['elements'])

    def test_command_and_exit_codes(self):
        out = self.tmp / 'run' / 'ctx.json'
        done = self.measure('--elements', self.table, '--design', self.design, '--post', self.post, '-o', out)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        self.assertEqual(json.loads(out.read_text())['schema'], layoutfile.SCHEMA)
        status = json.loads((out.parent / 'status.json').read_text())
        self.assertEqual((status['state'], status['command']), ('done', 'measure layout-context'))
        listed = json.loads((out.parent / artifacts.NAME).read_text())
        self.assertEqual([r['kind'] for r in listed['artifacts']], ['layout_context'])
        self.assertEqual(shared.check(listed), [])
        bare = F.package(self.design, self.tmp / 'bare2', nport=False)
        refused = self.measure('--elements', self.table, '--design', self.design, '--post', bare, '-o', self.tmp / 'no' / 'x.json')
        self.assertEqual(refused.returncode, 2, refused.stderr[-2000:])
        self.assertIn('no S-parameters', refused.stderr)
        self.assertFalse((self.tmp / 'no').exists())
        other = self.tmp / 'other'
        other.mkdir()
        (other / 'status.json').write_text(json.dumps({'command': 'measure run'}))
        refused = self.measure('--elements', self.table, '--design', self.design, '--post', self.post, '-o', other / 'x.json')
        self.assertEqual(refused.returncode, 2, refused.stderr[-2000:])
        self.assertFalse((other / 'x.json').exists())

    def test_describe(self):
        row = describe.describe()['commands']['layout-context']
        self.assertEqual([x['arg'] for x in row['consumes']], ['--elements', '--design', '--post'])
        self.assertEqual((row['consumes'][0]['schema'], row['consumes'][0]['from']), (layoutfile.SCHEMA, ['rc-annot', 'lrcopt', 'user']))
        self.assertEqual((row['produces'][0]['schema'], row['produces'][0]['to']), (layoutfile.SCHEMA, ['autodesign', 'user']))
        self.assertEqual((row['eda'], row['wrapped_by'], row['status']), (False, None, True))


if __name__ == '__main__':
    unittest.main()
