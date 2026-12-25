"""Structure packs (vco_studio/kernel/packs.py, docs/PACKS.md): registry, CLI, selftest, zero packs and external layout pack reporting.
The bundled packs and isolated pack installations are used."""
import fixture_env  # noqa: F401 - test bindings, no user site
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from vco_studio.kernel import catalog, packs
from vco_studio.kernel.common import ROOT
from vco_studio.kernel.vendored import packkit

FAMILIES = ['hegazi', 'murphy', 'lim', 'guo', 'du', 'class_b']


def _tmp():
    return Path(tempfile.mkdtemp(prefix='vco-packs-test-'))


class PackEnv:
    """Context: only the packs under ``root`` are installed (bundled root optional)."""

    def __init__(self, root, bundled=False):
        self.env = {'VCO_PACKS_PATH': str(root) if root else '', 'VCO_PACKS_BUNDLED': '1' if bundled else '0'}

    def __enter__(self):
        self.p = mock.patch.dict(os.environ, self.env)
        self.p.start()
        packs.reload()
        return self

    def __exit__(self, *exc):
        self.p.stop()
        packs.reload()


def launch(*argv, env=None):
    e = dict(os.environ, **(env or {}))
    r = subprocess.run([sys.executable, str(ROOT / 'run.py'), *argv], cwd=ROOT, stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, text=True, env=e)
    out = json.loads(r.stdout) if r.stdout.strip().startswith(('{', '[')) else r.stdout
    return r.returncode, out, r.stderr


class Registry(unittest.TestCase):
    def setUp(self):
        packs.reload()
        self.tmp = _tmp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_bundled_schematic_and_layout_packs(self):
        self.assertEqual([p.id for p in packs.families('schematic')], FAMILIES)
        self.assertEqual([f['id'] for f in catalog.list_studio_families()], FAMILIES)
        self.assertEqual(packs.installed('layout'), [])
        self.assertEqual(packs.errors(), [])
        p = packs.get('class_b')
        self.assertEqual(p.source, 'bundled')
        self.assertEqual([v['id'] for v in p.variants()], ['nmos', 'tail', 'cmos'])
        self.assertEqual(p.text('name'), 'Class-B')
        self.assertIn('LC tank', p.text('summary'))
        res = packs.verify('class_b', selftest=False)
        self.assertEqual(res['status'], 'ok', res['errors'])
        self.assertEqual(p.manifest['license'], 'MIT')
        self.assertIn('MIT License', p.path('LICENSE').read_text())
        self.assertIn('README.md', p.manifest['files_sha256'])

    def test_require_get_variant_path(self):
        p = packs.require('class_b', 'schematic')
        self.assertIs(packs.get('class_b'), p)
        self.assertEqual(p.variant()['id'], 'nmos')
        self.assertTrue(p.path('topologies/tail.json').is_file())
        with self.assertRaises(ValueError):
            p.path('../other/pack.json')
        with self.assertRaises(ValueError):
            p.variant('nope')
        with self.assertRaises(packs.PackNotInstalled) as cm:
            packs.require('nosuch')
        self.assertIsInstance(cm.exception, ValueError)
        self.assertIn('not installed', str(cm.exception))
        self.assertEqual(p.coefficients(), {})
        self.assertEqual(p.hook('anything', 5), 5)

    def test_references(self):
        self.assertEqual(packs.resolve('pack:class_b/topologies/nmos.json'), packs.get('class_b').path('topologies/nmos.json'))
        self.assertEqual(packs.resolve('core:data/schematic/naming.json'), ROOT / 'data/schematic/naming.json')
        self.assertEqual(packs.ref_of(packs.get('class_b').path('topologies/nmos.json')), 'pack:class_b/topologies/nmos.json')

    def test_resolve_command_gives_the_good_references_beside_a_bad_one(self):
        from vco_studio import cli
        run = lambda *refs: cli.dispatch(cli.build_parser().parse_args(['pack', 'resolve', *refs]))
        good = 'pack:class_b/topologies/nmos.json'
        out, code = run(good, 'core:VERSION')
        self.assertEqual((code, out['status'], out['schema']), (0, 'ok', 'vco.pack.resolve.v1'))
        self.assertEqual([(r['path'], r['exists']) for r in out['refs']],
                         [(str(packs.resolve(good)), True), (str(ROOT / 'VERSION'), True)])
        with mock.patch.object(packs, 'alias_table', lambda: {'data/old/': 'pack:class_b/topologies/'}):
            out, code = run('/elsewhere/ds/data/old/nmos.json', '/elsewhere/none.json')
        self.assertEqual(code, 0)
        self.assertEqual(out['refs'][0]['legacy_ref'], good)
        self.assertEqual(out['refs'][0]['path'], str(packs.resolve(good)))
        self.assertEqual((out['refs'][1]['path'], out['refs'][1]['exists']), ('/elsewhere/none.json', False))
        out, code = run('pack:nosuch/x.json', 'pack:class_b/../../x', good)
        self.assertEqual((code, out['status']), (1, 'error'))
        self.assertIn('not installed', out['refs'][0]['error'])
        self.assertIn('escapes', out['refs'][1]['error'])
        self.assertIsNone(out['refs'][2]['error'])
        self.assertTrue(out['refs'][2]['exists'])

    def test_collect_core_first_then_packs(self):
        packs.register_core('unit_test_rows', lambda: [([{'row': 'core'}], None)])
        self.addCleanup(packs.CORE_RESOURCES.pop, 'unit_test_rows', None)
        self.assertEqual([x.owner for x in packs.collect('unit_test_rows')], ['core'])
        magnets = [c.owner for c in packs.collect('magnets', 'schematic')]
        self.assertEqual(magnets, ['class_b', 'hegazi'])

    def test_duplicates_shadow_and_are_listed(self):
        (self.tmp / 'schematic').mkdir()
        shutil.copytree(packs.get('class_b').dir, self.tmp / 'schematic' / 'class_b')
        with PackEnv(self.tmp, bundled=True):
            self.assertEqual(packs.get('class_b').source, 'env')
            listing = packs.listing()
            self.assertEqual(listing['status'], 'ok')
            self.assertEqual([d['id'] for d in listing['duplicates']], ['class_b'])
            self.assertEqual(listing['duplicates'][0]['level'], 'warning')
            row = next(p for p in listing['packs'] if p['id'] == 'class_b')
            self.assertEqual(row['shadows'], [str(packs.BUNDLED / 'schematic' / 'class_b')])

    def test_duplicates_at_one_level_are_an_error(self):
        a, b = self.tmp / 'a', self.tmp / 'b'
        for r in (a, b):
            (r / 'schematic').mkdir(parents=True)
            shutil.copytree(packs.get('class_b').dir, r / 'schematic' / 'class_b')
        with mock.patch.dict(os.environ, {'VCO_PACKS_PATH': os.pathsep.join([str(a), str(b)]), 'VCO_PACKS_BUNDLED': '0'}):
            packs.reload()
            try:
                self.assertEqual(packs.get('class_b').root, a)
                self.assertEqual(packs.listing()['status'], 'error')
            finally:
                packs.reload()

    def test_invalid_pack_is_skipped_not_fatal(self):
        bad = self.tmp / 'schematic' / 'broken'
        bad.mkdir(parents=True)
        (bad / 'pack.json').write_text('{"schema": "vco.pack.v1", "id": "other"}')
        with PackEnv(self.tmp, bundled=True):
            self.assertIsNone(packs.get('broken'))
            self.assertEqual(len(packs.errors()), 1)
            self.assertEqual([p.id for p in packs.families()], FAMILIES)

    def test_pack_paths_never_enter_identities(self):
        from vco_studio.kernel import generator
        from vco_studio.kernel.common import electrical_hash
        g1, _ = generator.make_graph(catalog.default_project('class_b', 'tail', 'demo_a'))
        other = self.tmp / 'elsewhere'
        (other / 'schematic').mkdir(parents=True)
        shutil.copytree(packs.get('class_b').dir, other / 'schematic' / 'class_b')
        with PackEnv(other):
            self.assertEqual(packs.get('class_b').root, other)
            g2, _ = generator.make_graph(catalog.default_project('class_b', 'tail', 'demo_a'))
        self.assertEqual(electrical_hash(g1), electrical_hash(g2))
        self.assertNotIn('packs/schematic', json.dumps(g1))


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = _tmp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_list_info_verify(self):
        code, out, _ = launch('pack', 'list')
        self.assertEqual(code, 0)
        self.assertEqual({p['id'] for p in out['packs'] if p['kind'] == 'schematic'}, set(FAMILIES))
        self.assertEqual({p['id']: p['status'] for p in out['packs'] if p['kind'] != 'schematic'},
                         {f + '.autodesign': 'external' for f in FAMILIES})        # the design recipes: another part's packs
        self.assertEqual(out['roots'][-1]['source'], 'bundled')
        code, out, _ = launch('pack', 'info', 'class_b')
        self.assertEqual((code, out['manifest']['catalog']), (0, 'reference_baseline'))
        code, out, _ = launch('pack', 'verify', 'class_b')
        self.assertEqual((code, out['status'], out['checks']['selftest']), (0, 'ok', 'ok'))
        code, _, err = launch('pack', 'info', 'nosuch')
        self.assertEqual(code, 2)
        self.assertIn('not installed', err)

    def test_export_install_remove_new(self):
        root = self.tmp / 'root'
        env = {'VCO_PACKS_PATH': str(root), 'VCO_PACKS_BUNDLED': '0'}
        zp = self.tmp / 'class_b.zip'
        code, out, _ = launch('pack', 'export', 'class_b', '--out', str(zp))
        self.assertEqual(code, 0)
        with zipfile.ZipFile(zp) as z:
            for name in ('pack.json', 'topologies/tail.json', 'README.md', 'LICENSE', 'selftest.json'):
                self.assertIn('schematic/class_b/' + name, z.namelist())
        code, out, _ = launch('catalog', env=env)
        self.assertEqual((code, out), (0, []))
        code, out, _ = launch('pack', 'install', str(zp), '--to', str(root), env=env)
        self.assertEqual((code, out['id']), (0, 'class_b'))
        code, out, _ = launch('baselines', env=env)
        self.assertEqual([f['id'] for f in out], ['class_b'])
        code, out, err = launch('pack', 'install', str(zp), '--to', str(root), env=env)
        self.assertEqual(code, 2)                              # already installed
        code, out, _ = launch('pack', 'remove', 'class_b', '--from', str(root), env=env)
        self.assertEqual((code, out['status']), (0, 'removed'))
        self.assertFalse((root / 'schematic' / 'class_b').exists())
        # tampered pack -> refused
        bad = self.tmp / 'bad' / 'class_b'
        shutil.copytree(packs.get('class_b').dir, bad)
        (bad / 'schematic' / 'nmos.ui.json').write_text('{}')
        code, _, err = launch('pack', 'install', str(bad), '--to', str(root), env=env)
        self.assertEqual(code, 2)
        self.assertIn('sha256 mismatch', err)
        # code needs --trust-code
        hooked = self.tmp / 'hooked' / 'class_b'
        shutil.copytree(packs.get('class_b').dir, hooked)
        (hooked / 'hooks').mkdir()
        (hooked / 'hooks' / '__init__.py').write_text('VALUE = 7\n')
        mm = json.loads((hooked / 'pack.json').read_text())
        mm['provides']['hooks'] = 'hooks'
        mm['files_sha256'] = packs.file_manifest(hooked)
        (hooked / 'pack.json').write_text(json.dumps(mm))
        code, _, err = launch('pack', 'install', str(hooked), '--to', str(root), env=env)
        self.assertEqual(code, 2)
        self.assertIn('--trust-code', err)
        code, out, _ = launch('pack', 'install', str(hooked), '--to', str(root), '--trust-code', env=env)
        self.assertEqual((code, out['hooks']), (0, ['hooks/__init__.py']))
        with PackEnv(root):
            self.assertEqual(packs.get('class_b').hook('VALUE'), 7)
        # scaffold
        code, out, _ = launch('pack', 'new', 'newfam', '--to', str(root), env=env)
        self.assertEqual(code, 0)
        self.assertTrue((root / 'schematic' / 'newfam' / 'pack.json').is_file())

    def test_layout_pack_reports_external_tool(self):
        root = self.tmp / 'root'
        lay = root / 'layout' / 'class_b'
        (lay / 'templates').mkdir(parents=True)
        (lay / 'templates' / 'nmos.json').write_text('{}\n')
        m = {'schema': 'vco.pack.v1', 'id': 'class_b.layout', 'kind': 'layout', 'family': 'class_b',
             'name': {'en': 'layout'}, 'summary': {'en': ''}, 'version': '0.1.0', 'order': 1,
             'requires': [{'id': 'class_b'}], 'provides': {'variants': [{'id': 'nmos', 'template': 'templates/nmos.json'}]}}
        m['files_sha256'] = packs.file_manifest(lay)
        (lay / 'pack.json').write_text(json.dumps(m))
        with PackEnv(root, bundled=False):
            self.assertIsNotNone(packs.get('class_b.layout'), packs.errors())
            res = packs.verify('class_b.layout')
            self.assertEqual(res['status'], 'external')
            self.assertEqual(res['message'], packs.EXTERNAL_LAYOUT)
            self.assertEqual(packs.listing()['packs'][0]['status'], 'external')
            # the pack window says so as well and leaves the folder alone
            from vco_studio.studio import ui_packs
            window = mock.Mock()
            with mock.patch.object(ui_packs.messagebox, 'askyesno', return_value=True):
                self.assertEqual(ui_packs.PackDialog.remove(window, 'class_b.layout')['status'], 'external')
            window._show.assert_called_once_with(packs.EXTERNAL_LAYOUT)
            self.assertTrue((lay / 'pack.json').is_file())
            env = {'VCO_PACKS_PATH': str(root), 'VCO_PACKS_BUNDLED': '0'}
            code, result, _ = launch('pack', 'selftest', 'class_b.layout', env=env)
            self.assertEqual((code, result['status']), (0, 'external'))


    def test_v2_packs_of_other_tools_are_listed_only(self):
        root = self.tmp / 'root'

        def pack(kind, family, **extra):
            d = root / kind / family
            d.mkdir(parents=True)
            m = dict({'schema': 'vco.pack.v2', 'id': packs.pack_id(family, kind), 'kind': kind, 'family': family,
                      'version': '2.0.0', 'order': 1, 'license': 'MIT', 'name': {'en': kind}, 'summary': {'en': ''}}, **extra)
            (d / 'pack.json').write_text(json.dumps(m))
        # sections DS does not know, and no provides at all
        pack('layout', 'class_b', plugin={'api': 'vco.layout.plugin.v1'}, requires=[{'id': 'class_b', 'version': '>=1.0.0,<2'}])
        pack('layout', 'other', requires=[{'id': 'class_b', 'version': '>=9'}, {'id': 'absent'}, {'id': 'x.passive'}])
        pack('pdk', 'demo_a', provides={'structures': {'class_b.layout': {}}})
        pack('autodesign', 'class_b')
        (root / 'layout' / 'broken').mkdir()
        (root / 'layout' / 'broken' / 'pack.json').write_text('not json')
        with PackEnv(root, bundled=True):
            listing = packs.listing()
            self.assertEqual((listing['status'], listing['errors']), ('ok', []))
            rows = {p['id']: p for p in listing['packs']}
            for id in ('class_b.layout', 'demo_a.pdk', 'class_b.autodesign'):
                self.assertEqual((rows[id]['status'], rows[id]['block']), ('external', 'vco'))
            for id in ('class_b.layout', 'demo_a.pdk'):
                self.assertEqual(packs.verify(id)['status'], 'external')
                self.assertEqual(packs.remove(id)['status'], 'external')
            self.assertTrue((root / 'layout' / 'class_b' / 'pack.json').is_file())
            # a kind another part of the package checks (packs.HANDLERS): listed as another tool's, and the pack
            # commands work on it; this one has no recipes, which verify reports and the list does not
            out = packs.verify('class_b.autodesign')
            self.assertEqual((out['status'], out['checks']['schema']), ('failed', False))
            self.assertEqual(packs.remove('class_b.autodesign')['status'], 'removed')
            self.assertFalse((root / 'autodesign' / 'class_b').exists())
            self.assertEqual(rows['class_b.layout']['requires'], [{'id': 'class_b', 'version': '>=1.0.0,<2', 'ok': True}])
            self.assertEqual([r['ok'] for r in rows['other.layout']['requires']], [False, False, None])
            self.assertIn('broken', listing['warnings'][0]['path'])
            self.assertEqual([p.id for p in packs.families()], FAMILIES)

    def test_v2_schematic_pack(self):
        root = self.tmp / 'root'
        d = root / 'schematic' / 'class_b'
        d.parent.mkdir(parents=True)
        shutil.copytree(packs.get('class_b').dir, d)
        m = json.loads((d / 'pack.json').read_text())

        def write(**change):
            (d / 'pack.json').write_text(json.dumps({k: v for k, v in dict(m, **change).items() if v is not None}))
            packs.reload()
        with PackEnv(root, bundled=False):
            write(schema='vco.pack.v2', block='vco')
            self.assertEqual(packs.verify('class_b', selftest=False)['status'], 'ok')
            write(schema='vco.pack.v2', license=None)
            self.assertIn('license', packs.errors()[0]['error'])
            write(schema='vco.pack.v3')
            self.assertIn('vco.pack.v2', packs.errors()[0]['error'])
            write(schema='vco.pack.v2', requires=[{'id': 'class_b', 'version': '>=99'}])
            self.assertIn('installed is', packs.errors()[0]['error'])

    def test_zip_checksums_and_several_packs(self):
        root, src = self.tmp / 'root', self.tmp / 'src'
        for name in ('class_b', 'lim'):
            shutil.copytree(packs.get(name).dir, src / name)
        lay = src / 'layout'
        lay = lay / 'lim'
        lay.mkdir(parents=True)
        (lay / 'plugin.py').write_text('pass\n')
        (lay / 'pack.json').write_text(json.dumps(
            {'schema': 'vco.pack.v2', 'id': 'lim.layout', 'kind': 'layout', 'family': 'lim', 'version': '1.0.0', 'order': 1,
             'name': {'en': 'x'}, 'summary': {'en': 'x'}, 'license': 'MIT', 'provides': {},
             'files_sha256': packs.file_manifest(lay)}))
        zp = self.tmp / 'all.zip'
        packkit.build_zip([src / 'class_b', src / 'lim', lay], zp)
        with PackEnv(root, bundled=False):
            out = packs.install(zp, to=root)
            self.assertEqual([p['id'] for p in out['packs']], ['class_b', 'lim'])
            self.assertEqual([p.id for p in packs.installed()], ['lim', 'class_b'])
            self.assertFalse((root / 'layout').exists())
        # one changed member: refused before anything is copied
        bad = self.tmp / 'bad.zip'
        with zipfile.ZipFile(zp) as a, zipfile.ZipFile(bad, 'w') as b:
            for n in a.namelist():
                b.writestr(n, a.read(n) + (b' ' if n.endswith('lim/README.md') else b''))
        with PackEnv(self.tmp / 'root2', bundled=False), self.assertRaisesRegex(ValueError, 'PACK_SHA256SUMS'):
            packs.install(bad, to=self.tmp / 'root2')
        self.assertFalse((self.tmp / 'root2').exists())
        # a zip of an older version: no checksum file, <family>/ at the root
        old = self.tmp / 'old.zip'
        with zipfile.ZipFile(old, 'w') as z:
            for f in sorted((src / 'class_b').rglob('*')):
                if f.is_file():
                    z.write(f, 'class_b/' + f.relative_to(src / 'class_b').as_posix())
        with PackEnv(self.tmp / 'root3', bundled=False):
            self.assertEqual(packs.install(old, to=self.tmp / 'root3')['id'], 'class_b')


class SchematicSelftest(unittest.TestCase):
    def test_bundled_selftest_passes(self):
        st = packs.schematic_selftest(packs.get('class_b'))
        self.assertEqual(st['status'], 'ok', st)
        self.assertEqual([c['id'] for c in st['cases']], ['nmos-demo_a', 'tail-demo_a', 'cmos-demo_a',
                                                          'nmos-tail_r-demo_a', 'cmos-tail_r-demo_a'])

    def test_mismatch_is_reported(self):
        tmp = _tmp()
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / 'schematic').mkdir()
        shutil.copytree(packs.get('class_b').dir, tmp / 'schematic' / 'class_b')
        f = tmp / 'schematic' / 'class_b' / 'selftest.json'
        doc = json.loads(f.read_text())
        doc['cases'][0]['expect']['graph_hash'] = '0' * 64
        f.write_text(json.dumps(doc))
        with PackEnv(tmp):
            st = packs.schematic_selftest(packs.get('class_b'))
        self.assertEqual((st['status'], st['failed']), ('failed', ['nmos-demo_a']))


class ZeroPacks(unittest.TestCase):
    def test_core_without_any_pack(self):
        with PackEnv(None):
            self.assertEqual(packs.installed(), [])
            self.assertEqual(catalog.list_studio_families(), [])
            self.assertEqual(catalog.list_reference_baselines(), [])
            from vco_studio.autodesign import flows, guidance
            from vco_studio.kernel import topology_view, passive_select
            self.assertEqual(flows.structures(), [])
            self.assertEqual(topology_view.papers_for('class_b', 'nmos'), [])
            with self.assertRaises(packs.PackNotInstalled):
                catalog.recipe('class_b', 'nmos')
            self.assertEqual(passive_select.pilot_magnets(), {})
            self.assertEqual((dict(guidance.MECHANISMS), guidance.fallback_proposals(True)), ({}, []))
        env = {'VCO_PACKS_PATH': '', 'VCO_PACKS_BUNDLED': '0'}
        code, out, _ = launch('pack', 'list', env=env)
        self.assertEqual((code, out['packs']), (0, []))
        code, out, _ = launch('catalog', env=env)
        self.assertEqual((code, out), (0, []))
        r = subprocess.run([sys.executable, '-c', 'import vco_studio.cli, vco_studio.studio.ui, vco_studio.autodesign.autosize, '
                            'vco_studio.autodesign.steps; print("ok")'], cwd=ROOT, env=dict(os.environ, **env),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual(r.stdout.strip(), 'ok', r.stderr)


if __name__ == '__main__':
    unittest.main()
