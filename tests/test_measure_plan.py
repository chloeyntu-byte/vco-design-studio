"""The measurement plan and its run (vco_studio/measure: plan, bias, postnet, execute, command) on a generated design
with the numbers of a fictional circuit: no tool installation and no solver."""
import fixture_env  # noqa: F401
from fixture_env import needs_packs
import contextlib
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import measure_fakes as F
from test_layers import ABSENT, child

from vco_studio.kernel import catalog
from vco_studio import measure_cli
from vco_studio.kernel.common import read_json, sha256, write_json
from vco_studio.kernel.generator import generate
from vco_studio.kernel.vendored import artifacts as shared
from vco_studio.measure import bias as B, execute as X, plan as PL, points as P, postnet, results as R, tb

ROOT = Path(__file__).resolve().parents[1]
ENTRY = ABSENT + 'from vco_studio import measure_cli\nsys.exit(measure_cli.main(sys.argv[2:]))\n'
IDENTITY = {'tbgen': {'tool': 'vco-tb-generator', 'version': '9.9.0', 'commit': 'abc', 'root': '/nonexistent/tbgen'},
            'caplab': {'tool': 'tank-scan-lab', 'version': '9.9', 'commit': 'abc', 'root': '/nonexistent/caplab'}}
CONDITIONS = {'TT': {'process': 'tt', 'temp_c': 27, 'vdd_rel': 0}, 'H1': {'process': 'ss', 'temp_c': 80, 'vdd_rel': -0.05},
              'H3': {'process': 'ff', 'temp_c': -40, 'vdd_rel': 0.05}}
PAIR = ('state', 'params', 'process', 'temp_c', 'supplies', 'corner', 'metric', 'qual', 'module', 'unit', 'test')


def group(name='codes', test='OSC_PN', fidelity='delivery', states='all', conditions=('TT',), **more):
    return dict({'id': name, 'test': test, 'fidelity': fidelity, 'states': states, 'conditions': list(conditions)}, **more)


def document(*groups, **more):
    return dict({'schema': PL.SCHEMA, 'id': 'test', 'conditions': copy.deepcopy(CONDITIONS), 'code_table': 'lut.json',
                 'groups': list(groups) or [group()]}, **more)


def corner_models(binding, corner, inventory=None):
    """The model sections of a corner (the demo process has none of its own)."""
    if corner == 'sf':
        return {'corner': corner, 'status': 'unsupported', 'model_includes': [], 'fallbacks': [], 'missing': [{'original': 'tt'}]}
    return {'corner': corner, 'status': 'supported', 'fallbacks': [], 'missing': [],
            'model_includes': [{'path': str(ROOT / 'examples' / 'placeholder.scs'), 'section': corner}]}


def replica(cond, dest):
    """The curve of the bias replica: the slow corner needs more voltage for the same current."""
    shift = {'ss': 0.05, 'ff': -0.04}.get(cond['corner'], 0.0)
    return [(0.01 * k, max(0.0, 0.01 * k - 0.3 - shift) * 1e-3) for k in range(141)]


def pair(row):
    """What the two rows of a comparison share (the pairing key of ic.checks.v1, with test and unit)."""
    return tuple(R.object_text(row[k]) if k in R.OBJECTS else row[k] for k in PAIR)


class Design(unittest.TestCase):
    """hegazi/tail of the demo process: main and aux register, a bias voltage; a code table with aux = 15 - main // 2."""

    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix='measure-plan-'))
        cls.gen = cls.root / 'design'
        generate(catalog.default_project('hegazi', 'tail', 'demo_a'), cls.gen)
        cls.facts = P.design_facts(cls.gen)
        cls.bits = cls.facts['registers']['main']['bits']
        cls.top = 2 ** cls.bits - 1

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix='case-', dir=str(self.root)))
        self.table([(m, 15 - m // 2, 7e9 + 3e8 * m) for m in range(self.top + 1)])
        self.identity = copy.deepcopy(IDENTITY)
        fake = types.SimpleNamespace(to_spec=self.to_spec)
        for target, value in (('vco_studio.measure.tb.base_request', lambda *a, **k: F.request_of(P.design_facts(a[0]))),
                              ('vco_studio.measure.tools.identity', lambda tool: dict(self.identity[tool])),
                              ('vco_studio.measure.tools.module', lambda tool, name=None: fake),
                              ('vco_studio.measure.scan._site_solver', lambda: ('auto', 'auto')),
                              ('vco_studio.measure.scan.design_roles', lambda design: F.ROLES),
                              ('vco_studio.measure.pvtcond.derive_corner', corner_models)):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.backend, self.scanner = F.OscBackend(), F.Scanner()

    @staticmethod
    def to_spec(request, completeness='suite'):
        spec = F.to_spec(request, completeness)
        spec['suite']['tests'] = [t for t in spec['suite']['tests'] if t['name'] != 'BANK_AC_AUX']
        return spec

    def table(self, rows, name='lut.json'):
        write_json(self.dir / name, {'schema': 'vco.lut.v1', 'registers': {'main': self.bits, 'aux': self.facts['registers']['aux']['bits']},
                                     'rows': [dict(zip(('main', 'aux', 'f_hz'), row)) for row in rows]})

    def write(self, *groups, **more):
        write_json(self.dir / 'plan.json', document(*groups, **more))
        return PL.read(self.dir / 'plan.json')

    def package(self, name='post', *, layout=True, nport=True, **more):
        """A post-layout netlist package of the design, as kernel.postpack writes it."""
        folder = self.dir / name
        folder.mkdir()
        graph = read_json(self.gen / 'graph.json')
        ports = [p['name'] for p in graph['ports']]
        lines = ['subckt %s %s' % (graph['name'], ' '.join(ports))]
        files = []
        if nport:
            (folder / 'coil.s2p').write_text('! S\n')
            lines.append('NP (OUTP 0 OUTN 0) nport interp=bbspice file="coil.s2p"')
            files.append({'file': 'coil.s2p', 'sha256': sha256(folder / 'coil.s2p'), 'port_order': ['a', 'b'], 'reference': 'GND'})
        (folder / 'dut.scs').write_text('\n'.join(lines + ['ends ' + graph['name']]) + '\n')

        def models(corner):
            return [{'path': '/fixture/devices.inc', 'section': corner}]
        doc = {'schema': postnet.SCHEMA, 'dut': {'file': 'dut.scs', 'sha256': sha256(folder / 'dut.scs'), 'subckt': graph['name'],
                                                 'ports': ports, 'internal_nets': []},
               'design': {'design_id': self.facts['design_id']}, 'parameters_written': {'wtail': '4u'}, 'em_status': 'current', 'nport': files,
               'models': models('tt'), 'pvt': {'nominal': {'corner': 'tt'}, 'process': {'ss': models('ss')}},
               'corners_missing': {'ff': 'no section for tt_x'}, 'extraction': {'corner': None}}
        if layout:
            doc['layout_id'] = shared.files_hash(shared.listing(folder, ['dut.scs'] + [f['file'] for f in files]))
        doc.update(more)
        write_json(folder / 'post.json', doc)
        return folder

    def run_plan(self, plan, out='out', design=None, **kw):
        kw.setdefault('lock', False)
        kw.setdefault('parallel', 2)
        return X.Run(plan, design or self.gen, self.dir / out, runner=self.backend, scanner=self.scanner, replica=replica, **kw).run()

    def rows(self, out='out', **where):
        return R.select(R.read(self.dir / out / 'results.csv'), **where)

    def manifest(self, out='out'):
        return read_json(self.dir / out / 'results.manifest.json')


class Entry(unittest.TestCase):
    def test_describe(self):
        env = dict(os.environ)
        env.setdefault('VCO_STUDIO_PYTHON', sys.executable)
        outs = [subprocess.run(argv, cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=120) for argv in (
            ['./measure', 'describe', '--json'], ['./launch', 'measure', 'describe', '--json'],
            [sys.executable, '-B', '-m', 'vco_studio.measure', 'describe'])]
        self.assertEqual([o.returncode for o in outs], [0, 0, 0], outs[0].stderr)
        self.assertTrue(outs[0].stdout == outs[1].stdout == outs[2].stdout)
        d = json.loads(outs[0].stdout)
        self.assertEqual((d['tool'], d['contract'], d['contract_revision']), ('measure', 'vco.tool.contract.v1.7', '1.7'))
        self.assertIn('## ' + d['version'], (ROOT / 'vco_studio' / 'measure' / 'CHANGELOG.md').read_text(encoding='utf-8'))
        known = set(shared.registry()['tools'])
        for name, row in d['commands'].items():
            for key, where, who in (('consumes', 'arg', 'from'), ('produces', 'path', 'to')):
                for x in row[key]:
                    self.assertTrue(x[where] and x['schema'] and x[who] and set(x[who]) <= known, (name, x))

    def test_the_scripts_choose_python_the_same_way(self):
        def body(name, script):
            return [x.replace(script, 'RUN') for x in (ROOT / name).read_text().splitlines()[2:]]
        self.assertEqual(body('measure', 'run_measure.py'), body('launch', 'run.py'))

    def test_with_the_kernel_and_the_measure_layer_only(self):
        gone = 'studio,autodesign,delivery'
        for argv in (('describe', '--json'), ('--version',), ('--help',)):
            out = child(ENTRY, *argv, gone=gone)
            self.assertEqual(out.returncode, 0, (argv, out.stderr[-2000:]))
        out = child(ENTRY, 'describe', '--json', gone=gone)
        self.assertFalse(json.loads(out.stdout)['capabilities']['request_builder'])
        out = child(ENTRY, 'check', gone=gone)
        self.assertEqual((out.returncode, json.loads(out.stdout)['ready']), (2, False))


if __name__ == '__main__':
    unittest.main()
