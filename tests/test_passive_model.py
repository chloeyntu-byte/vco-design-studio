"""Per-magnet pre-simulation models (docs/PASSIVE.md "Electrical model"): identity (every magnet ideal = byte-identical),
stale / mutual exclusion, the Touchstone import rules on synthetic s2p / s3p files with forged EM metadata, metrics,
CLI --set. No EDA tool, Flux or fitting tool is needed; the structure is the bundled synthetic Class-B pack."""
import fixture_env  # noqa: F401 - test bindings, no user site
import copy
import hashlib
import json
import math
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from vco_studio.kernel import catalog, generator, native, passive_em as pe, passive_metrics as mt, passive_model as pm
from vco_studio.kernel.common import read_json

# an installed fitting tool with its own owned-cell writers (optional; the test that needs it skips without it)
FMP_VIEWS = Path(os.environ['VCO_TEST_FMP_VIEWS']) if os.environ.get('VCO_TEST_FMP_VIEWS') else None


# ------------------------------------------------------------------------------------------------ fixtures
def _project(tmp, family='class_b', variant='tail'):
    p = catalog.default_project(family, variant, 'demo_a')
    path = tmp / ('%s_%s.json' % (family, variant))
    path.write_text(json.dumps(p))
    return p, path


def _y_rl(n_ports, pairs, f, r=1.0, l=1e-9, c=5e-15):
    """Nodal Y (reference = ground) of series R + L between port pairs, a small C from every port to ground."""
    w = 2 * math.pi * f
    y = np.zeros((n_ports, n_ports), complex)
    for a, b, scale in pairs:
        g = 1 / (r * scale + 1j * w * l * scale)
        y[a, a] += g
        y[b, b] += g
        y[a, b] -= g
        y[b, a] -= g
    y += np.eye(n_ports) * 1j * w * c
    return y


def synth_snp(path, n_ports, pairs, freqs=None):
    f = np.array(freqs if freqs is not None else [0.1e9] + list(np.linspace(1e9, 40e9, 40)))
    eye = np.eye(n_ports)
    s = np.array([(eye - 50 * y) @ np.linalg.inv(eye + 50 * y) for y in (_y_rl(n_ports, pairs, fk) for fk in f)])
    mt.write_touchstone(path, f, s, comments=['synthetic RL network (test)'])
    return f, s


def candidate(path, snp, design, labels, technology='demo_a', grounds=(), **over):
    sha = hashlib.sha256(Path(snp).read_bytes()).hexdigest()
    defs = [{'driven': True, 'label': l, 'pin': l, 'solver_name': 'P%03d' % i} for i, l in enumerate(labels)]
    defs += [{'driven': False, 'label': g, 'pin': g, 'solver_name': 'P%03d' % (len(labels) + j)} for j, g in enumerate(grounds)]
    ref = 'proc stack-bottom reference' + (' with selected ground contacts fixed to zero' if grounds else '; none')
    cand = {'id': 'c00001_t', 'status': 'completed', 'technology': technology, 'snp_path': str(snp), 'design': design,
            'network': {'snp_sha256': sha, 'snp_port_order': list(labels),
                        'ports': {'definitions': defs, 'included': ['P%03d' % i for i in range(len(labels))],
                                  'grounds': list(grounds), 'protocol': 'fixed_ground_pins', 'reference': ref,
                                  'signals': list(labels)}}}
    for k, v in over.items():
        cur = cand
        keys = k.split('__')
        for kk in keys[:-1]:
            cur = cur[kk]
        cur[keys[-1]] = v
    Path(path).write_text(json.dumps(cand))
    return path


class StubLib:
    """Flux library stand-in for the digest rules: catalog types / defaults of the design parameters."""

    def __init__(self, design):
        self.d = design

    def has(self, feature):
        return False

    def types(self, model):
        return {k: 'bool' if isinstance(v, bool) else 'int' if isinstance(v, int) else 'float'
                if isinstance(v, float) else 'enum' for k, v in self.d['parameters'].items()}

    def defaults(self, model):
        return {}

    def catalog_entry(self, model):
        return {'layer_roles': ['body', 'crossing', 'tap']}


def realized(design, project, name, legs=None):
    lib = StubLib(design)
    dig, by, canon = pm.design_digest(design, lib)
    cls = pm.magnets_of(project)[name]['class']
    legs = legs or {'mode': 'lead', 'length_um': {r: design['parameters']['leg_length'] for r in pm.MAIN_LEGS[cls]},
                    'source': 'Flux lead leg_length'}
    return {'design': copy.deepcopy(design), 'sha256': dig, 'digest_by': by, 'canonical': canon, 'legs': legs,
            'class': cls, 'structure': design['model'], 'errors': [], 'warnings': [],
            'selection_digest': pm.selection_digest(project, name), 'flux': {}, 'technology': None}


def sel_of(design):
    """passive_select.selection_flags stand-in: the structure and the switches of a design (no geometry)."""
    return {'structure': design['model'], 'layout': None, 'ports': None,
            'flags': {k: v for k, v in design['parameters'].items() if k in ('pgs_enabled', 'ring_enabled', 'center_tap')}}


IND = {'model': 'differential_inductor', 'parameters': {'inner_diameter': 150.0, 'width': 11.0, 'spacing': 8.0, 'turns': 1,
                                                        'leg_length': 30.0, 'center_tap': True, 'pgs_enabled': False}}


def write_quick(tmp, project, path, name, terminals, subckt=None, status='ok'):
    """A stored quick record with a hand-written subckt (no fmp needed)."""
    field = pm.ensure_field(project, path)
    base = Path(field['base'])
    subckt = subckt or 'fmpq_' + name
    folder = base / pm.DIR / name / 'abcdef12'
    folder.mkdir(parents=True, exist_ok=True)
    body = ['subckt %s (%s)' % (subckt, ' '.join('n_' + t if t != 'SUB' else t for t in terminals))]
    sigs = [t for t in terminals if t != 'SUB']
    for i, t in enumerate(sigs[1:], 1):
        body.append('L%d (n_%s n_%s) inductor l=1e-10' % (i, sigs[0], t))
    body.append('C0 (n_%s SUB) capacitor c=1f' % sigs[0])
    body.append('ends %s' % subckt)
    (folder / 'quick.scs').write_text('\n'.join(body) + '\n')
    legs = {'mode': 'estimate', 'length_um': {'P': 100.0, 'N': 100.0}, 'source': 'test'}
    field['magnets'][name] = {'kind': 'quick', 'legs': legs, 'quick': {
        'status': status, 'scs': pm.file_entry(base, folder / 'quick.scs'), 'subckt': subckt, 'terminals': terminals,
        'realized_design_sha256': 'r' * 64, 'selection_digest': pm.selection_digest(project, name), 'legs': legs}}
    return field['magnets'][name]


def _generate(p, dest):
    try:
        return generator.generate(copy.deepcopy(p), dest)
    except FileNotFoundError as exc:
        raise unittest.SkipTest('model files not on this host: %s' % exc)


# ------------------------------------------------------------------------------------------------ identity
class Identity(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='pm-id-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_absent_and_all_ideal_are_byte_identical(self):
        p, path = _project(self.tmp)
        base = _generate(p, self.tmp / 'a')
        self.assertNotIn('passive_model', base)
        q = copy.deepcopy(p)
        q.setdefault('simulation', {})['passive_model'] = {'schema': pm.SCHEMA, 'base': str(self.tmp),
                                                           'magnets': {'L_TANK': {'kind': 'ideal'}}}
        write_quick(self.tmp, q, path, 'L_TANK', ['P', 'N', 'CT', 'SUB'])
        q['simulation']['passive_model']['magnets']['L_TANK']['kind'] = 'ideal'      # a record, but ideal
        ideal = _generate(q, self.tmp / 'b')
        for key in ('graph_hash', 'physical_identity', 'binding_hash'):
            self.assertEqual(ideal[key], base[key], key)
        self.assertEqual((self.tmp / 'a' / 'circuit.scs').read_bytes(), (self.tmp / 'b' / 'circuit.scs').read_bytes())
        self.assertEqual((self.tmp / 'a' / 'tb.scs').read_bytes(), (self.tmp / 'b' / 'tb.scs').read_bytes())
        self.assertNotIn('passive_model', ideal)

    def test_quick_changes_physical_only_and_maps_terminals(self):
        p, path = _project(self.tmp)
        base = _generate(p, self.tmp / 'a')
        q = copy.deepcopy(p)
        write_quick(self.tmp, q, path, 'L_TANK', ['P', 'N', 'CT', 'SUB'])
        man = _generate(q, self.tmp / 'q')
        self.assertEqual(man['graph_hash'], base['graph_hash'])
        self.assertEqual(man['binding_hash'], base['binding_hash'])
        self.assertNotEqual(man['physical_identity'], base['physical_identity'])
        text = (self.tmp / 'q' / 'circuit.scs').read_text()
        self.assertIn('PM_L_TANK (OUTP OUTN VDD VSS) fmpq_L_TANK', text)
        self.assertNotIn('\nLDA ', text)
        self.assertNotIn('KDADB', text)
        ident = man['passive_model']
        self.assertEqual(ident['magnets']['L_TANK']['nets'], {'P': 'OUTP', 'N': 'OUTN', 'CT': 'VDD', 'SUB': 'VSS'})
        # physical identity recomputes from the recorded inputs (matches_physical)
        from vco_studio.kernel.identities import matches_physical
        self.assertTrue(matches_physical(self.tmp / 'q', man, man['physical_identity']))
        # a model file changed after generation is refused by the run checks
        f = Path(ident['base']) / list(ident['magnets']['L_TANK']['files'])[0]
        f.write_text(f.read_text() + '// edit\n')
        with self.assertRaises(ValueError):
            pm.check_files(ident)

    def test_stale_selection_and_mutual_exclusion(self):
        p, path = _project(self.tmp)
        q = copy.deepcopy(p)
        write_quick(self.tmp, q, path, 'L_TANK', ['P', 'N', 'CT', 'SUB'])
        self.assertEqual(pm.problems(q, 'L_TANK'), [])
        s = copy.deepcopy(q)
        s['magnetics'] = {'L_TANK': {'structure': 'differential_inductor', 'pgs': {'enabled': False}}}
        # a changed selection is a warning (stale), never a refusal; no Flux child is started for it
        with mock.patch.object(pm, 'realized_design', side_effect=AssertionError('no Flux in problems()')):
            self.assertEqual(pm.problems(s, 'L_TANK'), [])
            wr = pm.warnings(s, 'L_TANK')
        self.assertTrue(any(x.startswith(pm.STALE) for x in wr), wr)
        self.assertEqual(pm.summary_text(s['simulation']['passive_model']['magnets']['L_TANK'], [], wr), 'quick!(%s)' % pm.STALE)
        # changed legs: a warning too
        g = copy.deepcopy(q)
        g['simulation']['passive_model']['magnets']['L_TANK']['legs'] = {'mode': 'estimate', 'length_um': {'P': 50.0, 'N': 50.0}, 'source': 'x'}
        self.assertEqual(pm.problems(g, 'L_TANK'), [])
        self.assertTrue(any('leg' in x.lower() for x in pm.warnings(g, 'L_TANK')), pm.warnings(g, 'L_TANK'))
        # passive_nport and passive_model are exclusive
        n = copy.deepcopy(q)
        n['simulation']['passive_nport'] = {'interface': 'x', 'touchstone': 'y', 'sha256': 'z'}
        with self.assertRaises(ValueError):
            pm.attach({}, n)
        with self.assertRaisesRegex(ValueError, 'excludes simulation.passive_nport'):
            generator.generate(n, self.tmp / 'nport')
        with self.assertRaises(pm.ModelError):
            pm.set_kind(n, 'L_TANK', 'quick')
        # gate: a quick model whose status is not ok is refused unless accepted
        b = copy.deepcopy(q)
        b['simulation']['passive_model']['magnets']['L_TANK']['quick']['status'] = 'fit_gate_failed'
        self.assertTrue(pm.problems(b, 'L_TANK'))
        b['simulation']['passive_model']['magnets']['L_TANK']['quick']['accepted'] = {'by': 'user'}
        self.assertEqual(pm.problems(b, 'L_TANK'), [])


class ImportRules(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='pm-imp-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.p, self.path = _project(self.tmp)
        self.f0 = pm.design_band(self.p)[0]

    def _rd(self, project, name, design):
        return mock.patch.object(pe, '_selection', lambda *a, **k: sel_of(design))

    def _imp(self, name, n, labels, design=None, ref_only=False, cand_over=None, freqs=None, grounds=(),
             no_meta=False, ports=None, reference=None, project=None, selected=None, accept=False):
        """Import a synthetic n-port; ``design`` = the EM candidate's design, ``selected`` = the project's realized
        design (default IND)."""
        project = project if project is not None else copy.deepcopy(self.p)
        design = design or IND
        selected = selected or IND
        snp = self.tmp / ('t_%s.s%dp' % (name, n))
        pairs = [(0, 1, 1.0)] + ([(0, 2, 0.5)] if n > 2 else []) + ([(2, 3, 1.0)] if n > 3 else [])
        synth_snp(snp, n, pairs, freqs)
        cand = None if no_meta else candidate(self.tmp / 'c00001_t-candidate.json', snp, design, labels,
                                              grounds=grounds, **(cand_over or {}))
        with self._rd(project, name, selected):
            return pe.import_snp(project, self.path, name, snp, StubLib(selected), cand, ref_only, ports,
                                 reference, accept=accept), project

    def test_s3p_tank_exact_and_metrics(self):
        (blk, rows), q = self._imp('L_TANK', 3, ['L1', 'L2', 'CTAP'])
        self.assertEqual(blk['geometry_match'], 'exact')
        self.assertEqual(blk['port_roles'], ['P', 'N', 'CT'])
        self.assertTrue((Path(q['simulation']['passive_model']['base']) / blk['touchstone']['file']).is_file())
        # series 1 Ohm + 1 nH between P and N: L ~ 1 nH at f0
        self.assertAlmostEqual(blk['metrics'][0]['L_h'] / 1e-9, 1.0, delta=0.05)
        self.assertEqual(pm.problems(q, 'L_TANK', kind='em'), [])

    def test_port_count_and_role_rules(self):
        with self.assertRaises(pm.ModelError):           # the tank needs CT: two ports are refused
            self._imp('L_TANK', 2, ['L1', 'L2'])

    def test_reference_rules(self):
        with self.assertRaises(pm.ModelError):
            self._imp('L_TANK', 3, ['L1', 'L2', 'CTAP'], cand_over={'network__ports__protocol': 'local_returns'})
        with self.assertRaises(pm.ModelError):           # a ground pin that is not GND_PGS / GND_RING
            self._imp('L_TANK', 3, ['L1', 'L2', 'CTAP'], grounds=('GND_X',))
        (blk, _), _ = self._imp('L_TANK', 3, ['L1', 'L2', 'CTAP'], grounds=('GND_PGS', 'GND_RING'))
        self.assertEqual(blk['geometry_match'], 'exact')

    def test_sha_and_technology_and_band(self):
        with self.assertRaises(pm.ModelError):
            self._imp('L_TANK', 3, ['L1', 'L2', 'CTAP'], cand_over={'network__snp_sha256': '0' * 64})
        with self.assertRaises(pm.ModelError):
            self._imp('L_TANK', 3, ['L1', 'L2', 'CTAP'], cand_over={'technology': 'other_process'})
        with self.assertRaises(pm.ModelError):           # top frequency below 2 f0
            self._imp('L_TANK', 3, ['L1', 'L2', 'CTAP'], freqs=[1e8, 1e9, 1.5 * self.f0])
        (blk, rows), _ = self._imp('L_TANK', 3, ['L1', 'L2', 'CTAP'], freqs=[1e9, 2e9, 2.1 * self.f0])
        self.assertTrue([r for r in rows if r['check'] == 'band' and r['level'] == 'warning'])   # narrow: warning only

    def test_structure_difference_is_a_warning_and_accept_enables(self):
        """DS keeps no geometry: sizes set in Flux never differ. A structure or switch (PGS / ring / tap) that differs
        from the selection is imported with a warning and the differences; em is usable only after the user's
        confirmation (--accept / UI)."""
        sized = copy.deepcopy(IND)
        sized['parameters'].update(width=9.0, inner_diameter=185.0, leg_length=130.0)
        (blk, rows), q = self._imp('L_TANK', 3, ['L1', 'L2', 'CTAP'], design=dict(sized, layers={'body': 'METAL6'}))
        self.assertEqual(blk['geometry_match'], 'exact')
        self.assertEqual(pm.problems(q, 'L_TANK', kind='em'), [])
        other = copy.deepcopy(IND)
        other['parameters']['pgs_enabled'] = True
        (blk, rows), q = self._imp('L_TANK', 3, ['L1', 'L2', 'CTAP'], design=other)
        self.assertEqual(blk['geometry_match'], 'differs')
        self.assertTrue(any('pgs_enabled' in d for d in blk['differences']))
        self.assertTrue([r for r in rows if r['check'] == 'geometry' and r['level'] == 'warning' and not r['ok']])
        pr = pm.problems(q, 'L_TANK', kind='em')
        self.assertTrue(pr and 'confirm' in pr[0].lower(), pr)
        with self.assertRaises(pm.ModelError):
            pm.set_kind(q, 'L_TANK', 'em')
        pe.accept_em(q, 'L_TANK')
        self.assertEqual(pm.problems(q, 'L_TANK', kind='em'), [])
        pm.set_kind(q, 'L_TANK', 'em')
        self.assertTrue(any('pgs_enabled' in w for w in pm.warnings(q, 'L_TANK')))
        acc = q['simulation']['passive_model']['magnets']['L_TANK']['em']['accepted']
        self.assertEqual((acc['by'], acc['geometry_match']), ('user', 'differs'))
        # another structure: --accept at import time does the same
        octa = dict(IND, model='octagonal_inductor')
        (blk, _), q = self._imp('L_TANK', 3, ['L1', 'L2', 'CTAP'], design=octa, accept=True)
        self.assertEqual(blk['geometry_match'], 'differs')
        self.assertTrue(any('structure' in d for d in blk['differences']))
        self.assertEqual(pm.problems(q, 'L_TANK', kind='em'), [])
        # reference only: never enabled, and not together with --accept
        (blk, _), q = self._imp('L_TANK', 3, ['L1', 'L2', 'CTAP'], design=other, ref_only=True)
        self.assertEqual(blk['geometry_match'], 'reference_only')
        self.assertTrue(pm.problems(q, 'L_TANK', kind='em'))
        with self.assertRaises(pm.ModelError):
            pe.accept_em(q, 'L_TANK')
        with self.assertRaises(pm.ModelError):
            self._imp('L_TANK', 3, ['L1', 'L2', 'CTAP'], design=other, ref_only=True, accept=True)

    def test_handoff_records_and_sizes_changed_in_flux(self):
        """Flux hand-off records (old params_filled / modified, new given / flux_design_sha256) are information only;
        sizes changed in Flux keep the import exact (DS has no geometry to compare)."""
        wide = dict(IND, parameters=dict(IND['parameters'], inner_diameter=185.0))
        for case, extra in {'old': {'params_filled': {'inner_diameter': 185.0}, 'modified': True,
                                    'changed_keys': ['inner_diameter'], 'flux_design_sha256': '1' * 64},
                            'new': {'given': {'parameters': IND['parameters']}, 'flux_design_sha256': '2' * 64}}.items():
            with self.subTest(case=case):
                (blk, rows), qq = self._imp('L_TANK', 3, ['L1', 'L2', 'CTAP'], design=dict(wide, ds_handoff=extra))
                self.assertEqual(blk['geometry_match'], 'exact')
                self.assertEqual(pm.problems(qq, 'L_TANK', kind='em'), [])

    def test_without_metadata_user_declared(self):
        """Without EM metadata the user declares ports and reference; the import is usable
        (provenance user_declared, geometry unverified) -- the declaration is the confirmation."""
        (blk, rows), q = self._imp('L_TANK', 3, None, no_meta=True, ports='P,N,CT', reference='stack_bottom')
        self.assertEqual((blk['geometry_match'], blk['provenance']), ('unverified', 'user_declared'))
        self.assertEqual(blk['accepted']['by'], 'user_declared')
        self.assertEqual(pm.problems(q, 'L_TANK', kind='em'), [])
        pm.set_kind(q, 'L_TANK', 'em')
        self.assertTrue(pm.warnings(q, 'L_TANK'))
        self.assertTrue([r for r in rows if r['check'] == 'technology' and r['level'] == 'warning'])
        with self.assertRaises(pm.ModelError):            # ports and reference stay correctness checks
            self._imp('L_TANK', 3, None, no_meta=True, ports='P,N', reference='stack_bottom')
        with self.assertRaises(pm.ModelError):
            self._imp('L_TANK', 3, None, no_meta=True, ports='P,N,CT', reference='local')
        with self.assertRaises(pm.ModelError):
            self._imp('L_TANK', 3, None, no_meta=True, ports='P,P,CT', reference='stack_bottom')

    def test_reference_text_is_not_matched(self):
        """Only the structured reference fields decide; any reference wording passes."""
        (blk, _), _ = self._imp('L_TANK', 3, ['L1', 'L2', 'CTAP'], cand_over={'network__ports__reference': 'Bezug: Stapel unten'})
        self.assertEqual(blk['geometry_match'], 'exact')
        with self.assertRaises(pm.ModelError):
            self._imp('L_TANK', 3, ['L1', 'L2', 'CTAP'], cand_over={'network__ports__protocol': 'local_returns'})

    def test_job_technology_is_not_shadowed(self):
        """The candidate names the project PDK but the job's source technology another one: refused."""
        snp = self.tmp / 'j.s3p'
        synth_snp(snp, 3, [(0, 1, 1.0), (0, 2, 0.5)])
        cand = candidate(self.tmp / 'c00001_t-candidate.json', snp, IND, ['L1', 'L2', 'CTAP'])
        jdir = self.tmp / 'c00001_t'
        jdir.mkdir(exist_ok=True)
        job = {'output_sha256': {'touchstone': hashlib.sha256(snp.read_bytes()).hexdigest()},
               'source': {'technology': 'wrong_pdk'}, 'process_qualification': 'unverified process accuracy'}
        (jdir / 'job.json').write_text(json.dumps(job))
        q = copy.deepcopy(self.p)
        with self._rd(q, 'L_TANK', IND):
            with self.assertRaises(pm.ModelError) as ctx:
                pe.import_snp(q, self.path, 'L_TANK', snp, StubLib(IND), cand)
        self.assertIn('wrong_pdk', str(ctx.exception))
        job['source']['technology'] = 'demo_a'
        (jdir / 'job.json').write_text(json.dumps(job))
        with self._rd(q, 'L_TANK', IND):
            blk, _ = pe.import_snp(q, self.path, 'L_TANK', snp, StubLib(IND), cand)
        self.assertEqual(blk['geometry_match'], 'exact')

    def test_file_port_names_map_roles(self):
        """Without Flux metadata DS reads the Touchstone's port names (comment lines, an EMX command line in the file
        or beside it, an EMX log header) and maps them to P / N / CT; a declaration that contradicts the file is
        refused, and a file that says nothing needs a declaration (no P, N, CT default)."""
        snp = self.tmp / 'emx.s3p'
        f, s3 = synth_snp(snp, 3, [(0, 1, 1.0), (0, 2, 0.5)])
        # EMX --include-command-line: ports sorted by name -> CT, N, P
        mt.write_touchstone(snp, f, s3, comments=[
            'Touchstone simulation data from EMX version 5.7',
            '/opt/emx/emx cell.gds L_TANK x.proc --cadence-pins=1 --port=P=L1 --port=N=L2 --port=CT=CTAP '
            '-p G1=GND_PGS -p G2=GND_RING -i P -i N -i CT --format=touchstone --s-file=emx.s3p 1e8 2e10'])
        found = pe.touchstone_ports(snp)
        self.assertEqual(found['names'], ['CT', 'N', 'P'])
        self.assertEqual(found['grounded'], ['GND_PGS', 'GND_RING'])
        self.assertEqual(pe.file_roles(found, ['P', 'N', 'CT']), ['CT', 'N', 'P'])
        q = copy.deepcopy(self.p)
        with self._rd(q, 'L_TANK', IND):
            blk, rows = pe.import_snp(q, self.path, 'L_TANK', snp, None, None, ports=None, reference='stack_bottom')
        self.assertEqual(blk['port_roles'], ['CT', 'N', 'P'])
        self.assertTrue(any('file port order' in r['message'] for r in rows))
        with self._rd(q, 'L_TANK', IND), self.assertRaisesRegex(pm.ModelError, 'do not match the file port order'):
            pe.import_snp(copy.deepcopy(self.p), self.path, 'L_TANK', snp, None, None, ports='P,N,CT',
                          reference='stack_bottom')
        # numbered comment lines; pin labels as names
        mt.write_touchstone(snp, f, s3, comments=['Port 1 = L2', 'Port 2 = CTAP', 'Port 3 = L1'])
        self.assertEqual(pe.file_roles(pe.touchstone_ports(snp), ['P', 'N', 'CT']), ['N', 'CT', 'P'])
        # names that do not say the role (P1 P2 P3 from an EMX log beside the file): order shown, no roles
        mt.write_touchstone(snp, f, s3, comments=['Touchstone simulation data from EMX version 5.7'])
        (self.tmp / 'emx.log').write_text('emx cell.gds L_TANK x.proc --s-file=emx.s3p 1e8 2e10\n'
                                          'Frequency 1.000000e+08:\n   P1   P2   P3\n P1 1 2 3\n')
        found = pe.touchstone_ports(snp)
        self.assertEqual((found['names'], pe.file_roles(found, ['P', 'N', 'CT'])), (['P1', 'P2', 'P3'], None))
        with self._rd(q, 'L_TANK', IND), self.assertRaisesRegex(pm.ModelError, 'no Flux metadata: ports -'):
            pe.import_snp(copy.deepcopy(self.p), self.path, 'L_TANK', snp, None, None, ports=None,
                          reference='stack_bottom')
        # the run script beside the file gives the labels: P1=L1 ...
        (self.tmp / 'run_emx.sh').write_text('emx a.gds C x.proc -p P1=L1 -p P2=L2 -p P3=CTAP --s-file=emx.s3p 1e9\n')
        self.assertEqual(pe.file_roles(pe.touchstone_ports(snp), ['P', 'N', 'CT']), ['P', 'N', 'CT'])
        self.assertIsNone(pe.touchstone_ports(self.tmp / 'missing.s3p'))

    def test_unrelated_log_never_orders_the_ports(self):
        """Review repro: a generic emx.log beside the file (another run) must not decide the column order."""
        snp = self.tmp / 'tank.s3p'
        synth_snp(snp, 3, [(0, 1, 1.0), (0, 2, 0.5)])
        (self.tmp / 'emx.log').write_text('emx other.gds X x.proc --s-file=other.s3p 1e8 2e10\n'
                                          'Frequency 1.000000e+08:\n   N   P   CT\n N 1 2 3\n')
        self.assertIsNone(pe.touchstone_ports(snp))
        q = copy.deepcopy(self.p)
        with self._rd(q, 'L_TANK', IND), self.assertRaisesRegex(pm.ModelError, 'declare them'):
            pe.import_snp(q, self.path, 'L_TANK', snp, None, None, ports=None, reference='stack_bottom')
        # a log whose name matches only as a substring is not tied to the file either
        (self.tmp / 'emx.log').write_text('emx a.gds X x.proc --s-file=old_tank.s3p 1e8 2e10\n'
                                          'Frequency 1.000000e+08:\n   N   P   CT\n')
        self.assertIsNone(pe.touchstone_ports(snp))
        # the same log naming this very file on its EMX command line is trusted
        (self.tmp / 'emx.log').write_text('emx a.gds X x.proc --s-file=tank.s3p 1e8 2e10\n'
                                          'Frequency 1.000000e+08:\n   N   P   CT\n')
        self.assertEqual(pe.touchstone_ports(snp)['names'], ['N', 'P', 'CT'])

    def test_floating_shield_grounds_import_for_reference_only(self):
        """Review repro: the EMX command leaves GND_RING undefined (floating) while the selection has the ring on:
        protocol mismatch, kept for reference only and never enabled."""
        snp = self.tmp / 'emx.s3p'
        f, s3 = synth_snp(snp, 3, [(0, 1, 1.0), (0, 2, 0.5)])
        mt.write_touchstone(snp, f, s3, comments=[
            'emx cell.gds L_TANK x.proc --port=P=L1 --port=N=L2 --port=CT=CTAP -i P -i N -i CT '
            '--format=touchstone --s-file=emx.s3p 1e8 2e10'])
        q = copy.deepcopy(self.p)
        with self._rd(q, 'L_TANK', IND):                         # IND: PGS off, ring on (absent switch)
            blk, rows = pe.import_snp(q, self.path, 'L_TANK', snp, None, None, reference='stack_bottom')
        self.assertEqual(blk['geometry_match'], 'reference_only')
        self.assertEqual(blk['protocol_mismatch']['floating'], ['GND_RING'])
        self.assertIn('protocol mismatch', blk['protocol'])
        self.assertTrue([r for r in rows if r['check'] == 'reference' and not r['ok'] and 'mismatch' in r['message']])
        pr = pm.problems(q, 'L_TANK', kind='em')
        self.assertTrue(pr and 'protocol mismatch' in pr[0], pr)
        with self.assertRaises(pm.ModelError):
            pm.set_kind(q, 'L_TANK', 'em')
        with self.assertRaisesRegex(pm.ModelError, 'protocol mismatch'):
            pe.accept_em(q, 'L_TANK')
        # with the PGS and the ring switched off there is nothing to ground: the import is usable
        bare = copy.deepcopy(IND)
        bare['parameters'].update(pgs_enabled=False, ring_enabled=False)
        q = copy.deepcopy(self.p)
        with self._rd(q, 'L_TANK', bare):
            blk, _ = pe.import_snp(q, self.path, 'L_TANK', snp, None, None, reference='stack_bottom')
        self.assertNotIn('protocol_mismatch', blk)
        self.assertNotEqual(blk['geometry_match'], 'reference_only')

    def test_empty_touchstone_refused(self):
        snp = self.tmp / 'e.s3p'
        snp.write_text('# Hz S RI R 50\n')
        with self.assertRaises(pm.ModelError):
            pe.import_snp(copy.deepcopy(self.p), self.path, 'L_TANK', snp, None)


# ------------------------------------------------------------------------------------------------ metrics, legs, CLI
class Pieces(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='pm-pc-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_touchstone_roundtrip_and_two_port_order(self):
        f, s = synth_snp(self.tmp / 'a.s2p', 2, [(0, 1, 1.0)])
        f2, s2, z0 = mt.read_touchstone(self.tmp / 'a.s2p')
        np.testing.assert_allclose(s2, s, atol=1e-10)
        self.assertEqual(z0, 50.0)

    def test_graph_target_of_the_tank(self):
        p = catalog.default_project('class_b', 'tail', 'demo_a')
        t = pm.targets(p, 'L_TANK', [10e9])['points'][0]
        g, _ = generator.make_graph(copy.deepcopy(p))
        by = {i['name']: i['parameters'] for i in g['instances']}
        la, k = by['LDA']['l'], by['KDADB']['coupling']
        # both halves run OUTx -> VDD: the P-N loop sees 2 La (1 - k) (k is negative here) minus the loss / shunt effect
        self.assertAlmostEqual(t['L_h'] / (2 * la * (1 - k)), 1.0, delta=0.05)

    def test_quick_legs_subtract_the_stub(self):
        spec = pm.quick_legs('inductor', {'length_um': {'P': 130.0, 'N': 120.0}},
                             {'L': {'width_um': 9, 'pitch_um': 49, 'layer': 'M9'}})
        self.assertEqual(spec['length'], [125.0, 115.0])
        x = pm.quick_legs('transformer', {'length_um': {'P1': 20, 'P2': 20, 'S1': 3, 'S2': 3}},
                          {'P': {'width_um': 5, 'pitch_um': 20, 'layer': 'METAL9'}, 'S': {'width_um': 5, 'pitch_um': 20, 'layer': 'M8'}})
        self.assertEqual(x['P']['length'], 15.0)
        self.assertEqual(x['S']['length'], 0.0)
        self.assertEqual(x['P']['layer'], 'M9')

    def test_parse_legs_and_flux_leg_value(self):
        self.assertEqual(pm.parse_legs('estimate:130'), {'mode': 'estimate', 'length_um': {'*': 130.0}})
        self.assertEqual(pm.parse_legs('estimate:P=130,N=120')['length_um'], {'P': 130.0, 'N': 120.0})
        with self.assertRaises(pm.ModelError):
            pm.parse_legs('lead:5')
        v, w = pm._leg_value({'length_um': {'P': 130.0, 'N': 120.0}}, 'inductor')
        self.assertEqual(v, 125.0)
        self.assertIn('mean', w.lower())
        v, w = pm._leg_value({'length_um': {'P': 0.0, 'N': 0.0}}, 'inductor')
        self.assertEqual(v, pm.FLUX_LEG_MIN)

    def test_estimate_default_from_pack_recipe(self):
        p = catalog.default_project('class_b', 'cmos', 'demo_a')
        est = {'mode': 'estimate'}
        legs = pm.resolve_legs(p, 'L_TANK', 'inductor', 'differential_inductor', {'parameters': {'leg_length': 13}}, est)
        self.assertEqual(legs['length_um'], {side: pm._recipe_leg(p, 'L_TANK', 'differential_inductor')[0] for side in ('P', 'N')})
        self.assertGreater(legs['length_um']['P'], 0)
        none = pm.resolve_legs(p, 'L_TANK', 'inductor', 'octagonal_inductor', {'parameters': {'leg_length': 13}}, est)
        self.assertTrue(none.get('missing'))
        self.assertTrue(none['warnings'])
        lead = pm.resolve_legs(p, 'L_TANK', 'inductor', 'x', {'parameters': {'leg_length': 13}}, {'mode': 'lead'})
        self.assertEqual(lead['length_um'], {'P': 13.0, 'N': 13.0})
        # without a request the magnet's own Flux lead is used
        self.assertEqual(pm.resolve_legs(p, 'L_TANK', 'inductor', 'x', {'parameters': {'leg_length': 13}})['mode'], 'lead')

    def test_cli_set(self):
        p = catalog.default_project('class_b', 'tail', 'demo_a')
        with self.assertRaises(pm.ModelError):
            pm.set_item(copy.deepcopy(p), 'simulation.passive_model.magnets.L_TANK.kind', 'em')
        with self.assertRaises(pm.ModelError):           # no such magnet
            pm.set_item(copy.deepcopy(p), 'simulation.passive_model.magnets.L_XFMR.kind', 'ideal')
        q = copy.deepcopy(p)
        write_quick(self.tmp, q, self.tmp / 'p.json', 'L_TANK', ['P', 'N', 'CT', 'SUB'])
        pm.set_item(q, 'simulation.passive_model.magnets.L_TANK.kind', 'ideal')
        self.assertEqual(pm.active(q), {})
        pm.set_item(q, 'simulation.passive_model.magnets.L_TANK.kind', 'quick')
        self.assertEqual(list(pm.active(q)), ['L_TANK'])
        pm.set_item(q, 'simulation.passive_model', None)
        self.assertIsNone(pm.field(q))

    def test_summary_and_report(self):
        self.assertEqual(pm.summary_text({'kind': 'ideal'}), 'ideal')
        self.assertEqual(pm.summary_text({'kind': 'quick', 'quick': {'deviation': [{'dL': -0.03}]}}), 'quick ΔL -3 %')
        self.assertEqual(pm.summary_text({'kind': 'em'}), 'EM√')
        self.assertEqual(pm.summary_text({'kind': 'em'}, [pm.STALE + ': selection changed']), 'EM×(%s)' % pm.STALE)
        self.assertEqual(pm.summary_text({'kind': 'em'}, [], [pm.STALE + ': selection changed']), 'EM!(%s)' % pm.STALE)
        self.assertEqual(pm.summary_text({'kind': 'em_fit'}, [], ['EM geometry differs (confirmed)']), 'fit!')
        line = pm.report_line({'magnets': {'L_TANK': {'kind': 'em', 'legs': {'mode': 'estimate', 'length_um': {'P': 130}},
                                                       'proc_qualification': 'unverified process accuracy'}}})
        self.assertIn('single-magnet', line.lower())
        self.assertIn('post-layout', line.lower())

class FitGate(unittest.TestCase):
    """A missing focus error from the fitting tool (null: no valid point / beyond the self-resonance) fails the gate."""

    def test_null_errors_fail_the_gate(self):
        tmp = Path(tempfile.mkdtemp(prefix='pm-fg-'))
        self.addCleanup(shutil.rmtree, tmp, True)
        p, path = _project(tmp)
        q = copy.deepcopy(p)
        rec = write_quick(tmp, q, path, 'L_TANK', ['P', 'N', 'CT', 'SUB'])
        snp = tmp / 'e.s3p'
        synth_snp(snp, 3, [(0, 1, 1.0), (0, 2, 0.5)])
        rec['em'] = {'touchstone': pm.file_entry(tmp, snp), 'port_roles': ['P', 'N', 'CT'], 'geometry_match': 'exact',
                     'realized_design_sha256': 'r' * 64, 'selection_digest': rec['quick']['selection_digest'],
                     'legs': rec['legs']}

        def fake_fmp(windings):
            def run(args, timeout=600):
                out = Path(args[args.index('--out') + 1])
                (out / 'L_TANK_fit.scs').write_text('subckt L_TANK_fit n_P n_N n_CT SUB\nR1 (n_P n_N) resistor r=1\n'
                                                   'C1 (n_CT SUB) capacitor c=1f\nends L_TANK_fit\n')
                (out / 'model.json').write_text(json.dumps({'terminals': ['P', 'N', 'CT', 'SUB'],
                                                            'summary': {'windings': windings}}))
                return 0, {}, ''
            return run
        tool = {'script': '/x/fmp', 'root': '/x', 'segleg': True, 'flux_candidate': False}
        for windings, passed in (({'L': {'L_max_focus': None, 'Q_max_focus': None, 'srf_emx': 1.79e9, 'srf_model': 7.24e9},
                                   'H': {'L_max_focus': 0.01, 'Q_max_focus': 0.02}}, False),
                                 ({'L': {'Q_max_focus': 0.01}}, False),
                                 ({'L': {'L_max_focus': 0.01, 'Q_max_focus': 0.02}}, True)):
            with mock.patch.object(pm, 'fmp_tool', return_value=tool), mock.patch.object(pm, 'run_fmp', fake_fmp(windings)):
                blk = pe.fit(q, path, 'L_TANK')
            self.assertEqual(blk['gate']['passed'], passed, windings)
            if not passed:
                self.assertIsNone(blk['gate']['L_max'])
                self.assertIn('no valid fit error', blk['gate']['reason'])
                self.assertTrue(pm.problems(q, 'L_TANK', kind='em_fit'))
                with mock.patch.object(pm, 'fmp_tool', return_value=tool), \
                        mock.patch.object(pm, 'run_fmp', fake_fmp(windings)):
                    blk = pe.fit(q, path, 'L_TANK', accept=True)
                self.assertTrue(blk['accepted'])
                self.assertEqual(pm.problems(q, 'L_TANK', kind='em_fit'), [])


class Metrics(unittest.TestCase):
    def test_s_linear_interpolation_matches_spectre_rule(self):
        """Between sparse samples of a high-Q part, S (not Z) is interpolated linearly."""
        tmp = Path(tempfile.mkdtemp(prefix='pm-mi-'))
        self.addCleanup(shutil.rmtree, tmp, True)
        f = [1e8, 5e9, 10e9, 20e9]
        synth_snp(tmp / 'q.s2p', 2, [(0, 1, 0.02)], freqs=f)       # 20 mOhm + 20 pH: Q ~ 60 at 10 GHz
        fq = 7.5e9
        fs, ss, z0 = mt.read_touchstone(tmp / 'q.s2p')
        s_mid = 0.5 * (ss[1] + ss[2])
        y = mt._y_from_s(s_mid[None], z0)[0]
        z = mt._diff_z(y, {'P': 0, 'N': 1}, 'inductor')['Zd']
        got = mt.snp_metrics(tmp / 'q.s2p', ['P', 'N'], 'inductor', [fq])['points'][0]
        self.assertAlmostEqual(got['L_h'], z.imag / (2 * math.pi * fq), delta=1e-18)
        self.assertAlmostEqual(got['Q'], z.imag / z.real, places=6)
        self.assertEqual(mt.nearest_samples(tmp / 'q.s2p', [9e9, 19e9]), [10e9, 20e9])


class QuickLegs(unittest.TestCase):
    def test_flux_quick_model_gets_explicit_legs(self):
        """Flux fills legs=None with its own default; DS always sends explicit per-leg lengths."""
        seen = {}

        class Lib:
            def has(self, f):
                return f == 'quick_model'

            def quick_model(self, design, **kw):
                seen.update(kw)
                return {'status': 'ok'}
        p = catalog.default_project('class_b', 'tail', 'demo_a')
        p['binding'] = dict(read_json(catalog.resolve_binding_ref('demo_a')), magnetics={'quick_calibrated': True})
        rd = {'class': 'inductor', 'design': {'model': 'differential_inductor', 'parameters': {'leg_length': 130.0}},
              'legs': {'length_um': {'P': 130.0, 'N': 120.0}}, 'technology': None}
        res = pm.quick_model(p, 'L_TANK', Lib(), rd, 9e9)
        self.assertEqual(res['ds_call'], 'flux_api.quick_model')
        self.assertEqual(seen['legs'], {'P': {'length_um': 125.0}, 'N': {'length_um': 115.0}})


class NportRead(unittest.TestCase):
    def test_nport_read_thermalnoise_and_legacy_netlists(self):
        self.assertIn(('thermalnoise', 'yes'), native.NPORT_READ)
        # the DS pre-simulation: per-magnet nport reads like the native views, the Passive-level line is unchanged
        g = {'name': 'T', 'ports': [], 'subcircuits': [], 'instances': [
            {'name': 'EM', 'role': 'nport', 'parameters': {'file': '/x/a.s2p'}, 'nodes': ['A', '0', 'B', '0']},
            {'name': 'PM_L', 'role': 'nport', 'parameters': {'file': '/x/b.s2p', 'thermalnoise': 'yes'},
             'nodes': ['A', 'VSS', 'B', 'VSS']}]}
        text = generator.emit_circuit(g, {'roles': {}})
        self.assertIn('EM (A 0 B 0) nport file="/x/a.s2p" interp=linear causality=fmax\n', text)
        self.assertIn('PM_L (A VSS B VSS) nport file="/x/b.s2p" interp=linear causality=fmax thermalnoise=yes', text)


class NativePieces(unittest.TestCase):
    def test_config_bindings_and_unchanged_default(self):
        old = native._config_script('L', 'T', {'config_ideal': 'schematic_ideal'})
        same = native._config_script('L', 'T', {'config_ideal': 'schematic_ideal'}, cell_bindings={})
        self.assertEqual(old, same)
        body = native._config_script('L', 'T', {'config_magnet_nport': 'schematic_ideal'},
                                     cell_bindings={'config_magnet_nport': [('T_IND_TANK', 'schematic_nport')]})
        self.assertIn('"T_IND_TANK" nil nil)) list(\'hdbcBindingRule list(nil nil "schematic_nport"', body)
        flat = native._config_script('L', 'T', {'config_magnet_fit': 'schematic_ideal'},
                                     cell_bindings={'config_magnet_fit': [('T_IND_TANK', 'schematic_fit')]})
        self.assertIn('"T_IND_TANK"', flat)
        self.assertNotIn('T_PASSIVE', flat)

    def test_dry_export_flat(self):
        tmp = Path(tempfile.mkdtemp(prefix='pm-nat-'))
        self.addCleanup(shutil.rmtree, tmp, True)
        p, path = _project(tmp)
        q = copy.deepcopy(p)
        rec = write_quick(tmp, q, path, 'L_TANK', ['P', 'N', 'CT', 'SUB'])
        snp = tmp / 't.s3p'
        synth_snp(snp, 3, [(0, 1, 1.0), (0, 2, 0.5)])
        rec['em'] = {'touchstone': pm.file_entry(tmp, snp), 'port_roles': ['P', 'N', 'CT'], 'geometry_match': 'exact',
                     'realized_design_sha256': 'r' * 64, 'selection_digest': rec['quick']['selection_digest'],
                     'legs': rec['legs']}
        rec['kind'] = 'em'
        _generate(q, tmp / 'g')
        with self.assertRaises(pm.ModelError):        # no fit record: fit views are refused
            native.export_generated(tmp / 'g', {'library': 'L', 'cell': 'T', 'workspace': str(tmp)}, tmp / 'x',
                                    magnet_views='fit')
        r = native.export_generated(tmp / 'g', {'library': 'L', 'cell': 'T', 'workspace': str(tmp)}, tmp / 'flat',
                                    hierarchy='flat', magnet_views='nport')
        self.assertEqual(r['status'], 'prepared')
        cell = r['magnet_models']['cells']['T_IND_TANK']
        self.assertEqual(cell['nport']['port_roles'], ['P', 'N', 'CT'])
        self.assertEqual(r['magnet_models']['configs'], ['config_magnet_nport'])
        split = native.export_generated(tmp / 'g', {'library': 'L', 'cell': 'T', 'workspace': str(tmp)}, tmp / 'y',
                                        hierarchy='split', no_layout=True, magnet_views='em')
        self.assertEqual(split['hierarchy_mode'], 'split')
        self.assertIn('T_PASSIVE', split['hierarchy'].values())
        self.assertEqual(split['magnet_models']['configs'], ['config_magnet_nport'])

    def test_quick_native_model_and_gate(self):
        tmp = Path(tempfile.mkdtemp(prefix='pm-qn-'))
        self.addCleanup(shutil.rmtree, tmp, True)
        p, path = _project(tmp)
        q = copy.deepcopy(p)
        rec = write_quick(tmp, q, path, 'L_TANK', ['P', 'N', 'CT', 'SUB'])
        scs = tmp / rec['quick']['scs']['file']
        scs.write_text(scs.read_text().replace('ends fmpq_L_TANK', 'Kx mutual_inductor coupling=0.13 ind1=L1 ind2=L2\n'
                                                                    'ends fmpq_L_TANK'))
        rec['quick']['scs'] = pm.file_entry(tmp, scs)
        mj = pm.quick_segleg_model(scs, 'fmpq_L_TANK', 'sym_pi_skin_ct')
        m = json.loads(Path(mj).read_text())
        self.assertEqual(m['terminals'], ['P', 'N', 'CT', 'SUB'])
        kinds = {e['name']: (e['kind'], e['a'], e['b']) for e in m['topology']['elements']}
        self.assertEqual(kinds['L1'], ('L', 'P', 'N'))
        self.assertEqual(kinds['C0'], ('C', 'P', 'SUB'))
        self.assertEqual(kinds['Kx'], ('K', 'L1', 'L2'))
        self.assertAlmostEqual(m['values']['C0'], 1e-15)
        self.assertEqual(Path(pm.quick_segleg_model(scs, 'fmpq_L_TANK', 'sym_pi_skin_ct')), Path(mj))   # deterministic
        rows = pm.native_models(q, 'quick')['cells']['IND_TANK']['quick']
        self.assertEqual(rows['port_roles'], ['P', 'N', 'CT'])
        # fit_gate_failed never enters a native view, even when confirmed for the DS pre-simulation
        rec['quick']['status'] = 'fit_gate_failed'
        rec['quick']['accepted'] = {'by': 'user'}
        self.assertEqual(pm.problems(q, 'L_TANK', kind='quick'), [])
        with self.assertRaises(pm.ModelError):
            pm.native_models(q, 'quick')
        rec['quick']['status'] = 'ok'
        _generate(q, tmp / 'g')
        r = native.export_generated(tmp / 'g', {'library': 'L', 'cell': 'T', 'workspace': str(tmp)}, tmp / 'x',
                                    magnet_views='quick')
        self.assertEqual(r['magnet_models']['configs'], ['config_magnet_quick'])
        fmp = pm.fmp_tool()
        if fmp.get('segleg'):
            body = native._magnet_fit_script(fmp['script'], 'L', 'T_IND_TANK', rows, ['CT', 'N', 'P'], tmp / 'cds.lib',
                                             view='schematic_quick', suffix='_QM')
            self.assertIn('"T_IND_TANK" "schematic_quick" "schematic" "w"', body)
            self.assertIn('T_IND_TANK_QM', body)
            self.assertIn('fmpStub(cv i "SUB" "gnd!")', body)

    def test_recompute_never_overwrites_a_recorded_file(self):
        tmp = Path(tempfile.mkdtemp(prefix='pm-uq-'))
        self.addCleanup(shutil.rmtree, tmp, True)
        a = pm.write_unique(tmp, 'quick', '.scs', 'one\n')
        b = pm.write_unique(tmp, 'quick', '.scs', 'two\n')
        self.assertNotEqual(a, b)
        self.assertEqual(Path(a).read_text(), 'one\n')
        self.assertEqual(pm.write_unique(tmp, 'quick', '.scs', 'one\n'), a)

    def test_fmp_writer_fallback_to_ds(self):
        """An fmp without gnd! / open-pin writers: (None, None), the DS writers are used (nport primitive, wrapper)."""
        tool = {'script': '/nonexistent/fmp', 'root': '/nonexistent', 'views_ref': False, 'segleg_ref': False,
                'quick_cell': False}
        for which in ('nport', 'fit', 'quick'):
            self.assertEqual(native._fmp_magnet_view(tool, which, 'L', 'T_IND_TANK', {'port_roles': ['P', 'N']},
                                                     ['CT', 'N', 'P'], '/x/cds.lib', 'inductor'), (None, None))
        legacy = os.environ.get('VCO_TEST_FMP_LEGACY')       # an older fitting tool without its own view writers
        if legacy:
            with mock.patch.dict(os.environ, {'VCO_FMP': str(Path(legacy) / 'scripts' / 'fmp')}):
                tool = pm.fmp_tool()
            self.assertTrue(tool['quick'] and tool['segleg'])
            self.assertFalse(tool['views_ref'] or tool['segleg_ref'] or tool['quick_cell'])
            for which in ('nport', 'fit', 'quick'):
                self.assertEqual(native._fmp_magnet_view(tool, which, 'L', 'C', {'port_roles': ['P', 'N'], 'result': 'r'},
                                                         ['N', 'P'], '/x/cds.lib', 'inductor'), (None, None))

    @unittest.skipUnless(FMP_VIEWS, 'VCO_TEST_FMP_VIEWS not set')
    def test_fmp_writers(self):
        tmp = Path(tempfile.mkdtemp(prefix='pm-fw-'))
        self.addCleanup(shutil.rmtree, tmp, True)
        script = FMP_VIEWS / 'scripts' / 'fmp'
        with mock.patch.dict(os.environ, {'VCO_FMP': str(script)}):
            tool = pm.fmp_tool()
        self.assertTrue(tool['views_ref'] and tool['segleg_ref'] and tool['quick_cell'], tool)
        snp = tmp / 't.s3p'
        synth_snp(snp, 3, [(0, 1, 1.0), (0, 2, 0.5)])
        nport, w = native._fmp_magnet_view(tool, 'nport', 'L', 'T_IND_TANK',
                                           {'port_roles': ['P', 'N', 'CT'], 'touchstone': str(snp)},
                                           ['CT', 'GND', 'N', 'P'], tmp / 'cds.lib', 'inductor')
        self.assertTrue(w.startswith('fmp views --snp'), w)
        self.assertIn('schematic_nport', nport)
        if tool.get('nport_read'):                  # newer tool versions: the DS read parameters, thermalnoise too
            self.assertIn('--nport-read', w)
            self.assertIn('thermalnoise', nport)
        self.assertIn('"GND"', nport)
        synth_snp(tmp / 't2.s2p', 2, [(0, 1, 1.0)])
        bare, _ = native._fmp_magnet_view(tool, 'nport', 'L', 'T_IND_TANK',
                                          {'port_roles': ['P', 'N'], 'touchstone': str(tmp / 't2.s2p')}, ['CT', 'N', 'P'],
                                          tmp / 'cds.lib', 'inductor')
        self.assertIn('gnd!', bare)
        # transformer columns in another order than the cell order: --snp-ports follows the file, by name
        x6 = tmp / 'x.s6p'
        synth_snp(x6, 6, [(0, 2, 1.0), (1, 3, 2.0)])
        xf, w = native._fmp_magnet_view(tool, 'nport', 'L', 'T_IND_XFMR',
                                        {'port_roles': ['P1', 'S1', 'P2', 'S2', 'PCT', 'SCT'], 'touchstone': str(x6)},
                                        ['P1', 'P2', 'PCT', 'S1', 'S2', 'SCT'], tmp / 'cds.lib', 'transformer')
        if tool.get('nport_read'):
            self.assertIn('schematic_nport', xf)    # newer tool versions: a Spectre nport primitive for any port count
        else:
            self.assertIsNone(xf)                   # analogLib has n1port..n4port: the DS primitive takes 6 ports
            self.assertIn('n4port', w)
        x4 = tmp / 'x.s4p'
        synth_snp(x4, 4, [(0, 2, 1.0), (1, 3, 2.0)])
        xf, w = native._fmp_magnet_view(tool, 'nport', 'L', 'T_IND_XFMR',
                                        {'port_roles': ['P1', 'S1', 'P2', 'S2'], 'touchstone': str(x4)},
                                        ['P1', 'P2', 'S1', 'S2'], tmp / 'cds.lib', 'transformer')
        self.assertIn('schematic_nport', xf)        # columns P1 S1 P2 S2 (paired 1:1) handed over by name
        self.assertIn('"S1"', xf)
        # fit (segmented-leg element list) and quick (a real quick-model result)
        p, path = _project(tmp)
        q = copy.deepcopy(p)
        rec = write_quick(tmp, q, path, 'L_TANK', ['P', 'N', 'CT', 'SUB'])
        mj = pm.quick_segleg_model(tmp / rec['quick']['scs']['file'], 'fmpq_L_TANK')
        fit, w = native._fmp_magnet_view(tool, 'fit', 'L', 'T_IND_TANK',
                                         {'port_roles': ['P', 'N', 'CT'], 'model_json': str(mj)}, ['CT', 'GND', 'N', 'P'],
                                         tmp / 'cds.lib', 'inductor')
        self.assertEqual(w, 'fmp segleg-cell --view')
        self.assertIn('schematic_fit', fit)
        spec = tmp / 'spec.json'
        spec.write_text(json.dumps({'structure': 'differential_inductor', 'f0': 9e9, 'name': 'fmpq_L_TANK',
                                    'params': {'turns': 1, 'inner_diameter': 150, 'width': 11, 'spacing': 8,
                                               'center_tap': True}}))
        code, res, err = None, None, None
        with mock.patch.dict(os.environ, {'VCO_FMP': str(script)}):
            code, res, err = pm.run_fmp(['quick-model', '--json', spec])
        self.assertEqual(res['status'], 'ok', err)
        result = tmp / 'quick.json'
        result.write_text(json.dumps(res))
        quick, w = native._fmp_magnet_view(tool, 'quick', 'L', 'T_IND_TANK',
                                           {'port_roles': ['P', 'N', 'CT'], 'result': str(result)}, ['CT', 'N', 'P'],
                                           tmp / 'cds.lib', 'inductor')
        self.assertEqual(w, 'fmp quick-cell --view')
        self.assertIn('schematic_quick', quick)
        self.assertIn('gnd!', quick)

    def test_magnet_nport_view_pins_and_reference(self):
        shielded = native._magnet_nport_script('L', 'T_IND_TANK', {'port_roles': ['P', 'N', 'CT'], 'touchstone': '/x/t.s3p'},
                                               ['CT', 'GND', 'N', 'P'])
        self.assertIn('T_IND_TANK_SNP', shielded)
        self.assertIn('"GND"', shielded)
        bare = native._magnet_nport_script('L', 'T_IND_TANK', {'port_roles': ['P', 'N'], 'touchstone': '/x/t.s2p'},
                                           ['CT', 'N', 'P'])
        self.assertIn('"gnd!"', bare)
        self.assertIn('schCreatePin(cv pinm "CT"', bare)        # the cell's CT pin stays (open)


if __name__ == '__main__':
    unittest.main()
