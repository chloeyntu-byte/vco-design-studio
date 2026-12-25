"""The automatic design's own entry (./autodesign): same commands as launch, its own describe, version and files."""
import fixture_env  # noqa: F401

import argparse
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_layers import ABSENT, CLI, child

from vco_studio import cli
from vco_studio.kernel import cli_ext
from vco_studio.studio import handoff
from vco_studio.autodesign import describe as about, flowtable as T, ui

ROOT = cli.ROOT
ENTRY = ABSENT + 'from vco_studio import autodesign_cli\nsys.exit(autodesign_cli.main(sys.argv[2:]))\n'
TOOLS = {'ds', 'autodesign', 'measure', 'layout-gen', 'flux', 'fmp', 'rc-annot', 'lrcopt', 'user', 'pdk', 'console', 'icx',
         'tb-gen', 'tank-scan', 'isf', 'crescendo', 'mco', 'signoff'}


def run(*argv):
    # the launchers look for a Python 3.11+: the one running the tests, unless the caller named another
    env = dict(os.environ)
    env.setdefault('VCO_STUDIO_PYTHON', sys.executable)
    return subprocess.run([str(x) for x in argv], cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
                          env=env)


def parser_commands():
    """{describe key: argv words} of every leaf command of the automatic design in the launch parser."""
    def leaves(parser, words):
        subs = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
        if not subs:
            yield '_'.join(words), words
            return
        for name, sub in subs[0].choices.items():
            yield from leaves(sub, words + [name])
    top = next(a for a in cli.build_parser()._actions if isinstance(a, argparse._SubParsersAction))
    out = {}
    for name in cli_ext.owned('autodesign'):
        out.update(leaves(top.choices[name], [name]))
    return out


class Describe(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        out = run(ROOT / 'autodesign', 'describe', '--json')
        assert out.returncode == 0, out.stderr
        cls.d = json.loads(out.stdout)

    def test_identity(self):
        d = self.d
        self.assertEqual((d['tool'], d['contract'], d['contract_revision'], d['kinds']),
                         ('autodesign', 'vco.tool.contract.v1.6', '1.6', ['autodesign']))
        self.assertEqual(d['version'], (ROOT / 'vco_studio' / 'autodesign' / 'VERSION').read_text().strip())
        self.assertIn('## ' + d['version'], (ROOT / 'vco_studio' / 'autodesign' / 'CHANGELOG.md').read_text(encoding='utf-8'))
        self.assertIn('dirty', d)
        self.assertEqual([b['block'] for b in d['blocks']], ['vco'])
        self.assertIn('demo_a', d['blocks'][0]['pdks'])
        self.assertIn('class_b/nmos', d['blocks'][0]['structures'])
        for row in d['depends']:
            self.assertEqual(set(row), {'tool', 'version', 'commit', 'use', 'optional'})
            self.assertIn(row['tool'], TOOLS | {'vco-shared'})
        self.assertEqual([(s['id'], s['steps']) for s in d['stages']], [(s['id'], list(s['steps'])) for s in T.stages('full')])
        self.assertEqual(len(d['stages']), 8)
        cap = d['capabilities']
        self.assertTrue(cap['measurement_backends']['spectre']['implemented'])
        self.assertFalse(cap['measurement_backends']['maestro']['implemented'])
        self.assertTrue(cap['delivery_chain']['installed'] and cap['design_studio']['installed'])
        self.assertEqual(d['pages'], list(ui.PAGES))
        self.assertEqual(set(cap['strategy_slots']), set(T.SLOTS))
        self.assertIn('cmr_z11', cap['strategy_slots']['harmonic_2f'])
        self.assertEqual(cap['component_slots']['component:bank']['implementations'][0]['impl'], 'bank.binary')
        tail = {x['impl']: x['unsupported'] for x in cap['component_slots']['component:tail_r']['implementations']}
        self.assertEqual(set(tail), {'tail_r.binary', 'tail_r.thermometer'})
        self.assertIsNone(tail['tail_r.binary'])
        self.assertIn('binary digits', tail['tail_r.thermometer'])
        self.assertEqual(set(d['exit_codes']), {'0', '1', '2', '3'})

    def test_commands_are_those_of_the_parser(self):
        words = parser_commands()
        words['ui'] = ['ui']                 # the window: a command of the entry only (autodesign_cli)
        self.assertEqual(set(self.d['commands']), set(words))
        for name, row in self.d['commands'].items():
            self.assertTrue(row['purpose'] and row['usage'].startswith('./autodesign ' + words[name][0]), name)
            self.assertIs(row['external_eda'], bool(row['resources']), name)
            if not row['consumes']:
                continue
            text = run(ROOT / 'autodesign', *words[name], '--help').stdout.decode()
            for x in row['consumes']:
                self.assertRegex(text, r'(?m)(^|[\s\[])%s\b' % x['arg'], name)

    def test_files_have_both_ends(self):
        read, written = set(), set()
        for name, row in self.d['commands'].items():
            for key, where, who in (('consumes', 'arg', 'from'), ('produces', 'path', 'to')):
                for x in row[key]:
                    self.assertNotEqual('schema' in x, 'format' in x, name)
                    self.assertTrue(x[where] and x[who] and set(x[who]) <= TOOLS, (name, x))
                    if 'autodesign' in x[who]:
                        (read if key == 'consumes' else written).add(x.get('schema') or x['format'])
        self.assertEqual(read, written)

    def test_the_chaining_table_is_the_one_of_describe(self):
        text = about.DOC.read_text(encoding='utf-8')
        self.assertEqual(text.split(about.BEGIN)[1].split(about.END)[0].strip(), about.markdown(),
                         'run python -m vco_studio.autodesign.describe --write')
        rows = about.markdown()
        for name, row in self.d['commands'].items():
            for x in row['consumes'] + row['produces']:
                if name != 'campaign-worker':
                    self.assertIn(x.get('schema') or x['format'], rows)

    def test_launch_describe_names_the_provider(self):
        studio = handoff.describe()['commands']
        owned = {k for k, v in studio.items() if v['usage'].split()[1] in cli_ext.owned('autodesign')}
        self.assertLessEqual({'run', 'step_run', 'step_list', 'autosize', 'campaign'}, owned)
        self.assertEqual({k for k, v in studio.items() if v.get('provided_by') == 'autodesign'}, owned)
        for name in owned:
            mine = self.d['commands'][name]
            for key in ('resources', 'external_eda', 'wrapped_by'):
                self.assertEqual(studio[name][key], mine[key], (name, key))
            self.assertEqual(bool(studio[name].get('status')), bool(mine.get('status')), name)


class SameAsLaunch(unittest.TestCase):
    CASES = (('step', 'list'), ('step', 'list', '--family', 'hegazi', '--variant', 'tail'), ('step', 'show', 'gain'),
             ('step', 'list', '--help'), ('table', '--format', 'json'), ('kb', 'check'), ('step', 'status', '--task', '/nonexistent'),
             ('select',), ('plan',), ('--command-wrapper', '', 'step', 'show', 'spec'))

    def test_bytes_and_exit_code(self):
        for argv in self.CASES:
            old, new = run(ROOT / 'launch', *argv), run(ROOT / 'autodesign', *argv)
            self.assertEqual((new.returncode, new.stdout, new.stderr), (old.returncode, old.stdout, old.stderr), argv)

    def test_python_m(self):
        old, new = run(ROOT / 'launch', 'step', 'list'), run(sys.executable, '-B', '-m', 'vco_studio.autodesign', 'step', 'list')
        self.assertEqual((new.returncode, new.stdout), (0, old.stdout), new.stderr)
        self.assertEqual(run(sys.executable, '-B', '-m', 'vco_studio.autodesign', '--version').stdout.decode().strip(), about.version())

    def test_version_and_other_commands(self):
        out = run(ROOT / 'autodesign', '--version')
        self.assertEqual((out.returncode, out.stdout.decode()), (0, about.version() + '\n'))
        for argv in (('generate',), ('deliver',), ()):
            out = run(ROOT / 'autodesign', *argv)
            self.assertEqual((out.returncode, json.loads(out.stderr.decode().splitlines()[-1])['kind']), (2, 'invalid_request'), argv)
        out = run(ROOT / 'autodesign', '--help')
        self.assertEqual(out.returncode, 0)
        self.assertNotIn('campaign-worker', out.stdout.decode())

    def test_the_two_scripts_choose_python_the_same_way(self):
        def body(name, script):
            return [x.replace(script, 'RUN') for x in (ROOT / name).read_text().splitlines()[2:]]
        self.assertEqual(body('autodesign', 'run_autodesign.py'), body('launch', 'run.py'))


class Layers(unittest.TestCase):
    def test_without_design_studio(self):
        for argv in (('--version',), ('describe', '--json'), ('step', 'list'), ('--help',)):
            out = child(ENTRY, *argv, gone='studio')
            self.assertEqual(out.returncode, 0, (argv, out.stderr[-2000:]))
        out = child(ENTRY, 'describe', '--json', gone='studio')
        self.assertEqual(set(json.loads(out.stdout)['commands']), set(about.COMMANDS))

    def test_without_the_delivery_chain(self):
        out = child(ENTRY, 'step', 'list', gone='delivery')
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        out = child(ENTRY, 'describe', '--json', gone='delivery')
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        self.assertFalse(json.loads(out.stdout)['capabilities']['delivery_chain']['installed'])

    def test_without_the_automatic_design(self):
        # the delivery chain stands on the automatic design (data/ownership.json): the two are absent together
        gone = 'autodesign,delivery'
        for code, argv in ((CLI, ('describe', '--json')), (CLI, ('generate', '--help'))):
            out = child(code, *argv, gone=gone)
            self.assertEqual(out.returncode, 0, (argv, out.stderr[-2000:]))
        for code in (CLI, ENTRY):
            out = child(code, 'run', gone=gone)
            error = json.loads(out.stderr.strip().splitlines()[-1])
            self.assertEqual((out.returncode, error['kind']), (2, 'missing_dependency'))
            self.assertIn('autodesign', error['message'])
        for argv in (('--version',), ('describe', '--json')):
            out = child(ENTRY, *argv, gone=gone)
            self.assertEqual(out.returncode, 2, argv)
            self.assertIn('automatic design', json.loads(out.stderr.strip().splitlines()[-1])['message'])


if __name__ == '__main__':
    unittest.main()
