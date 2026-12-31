"""./measure stability: a start-up in a parasitic mode of the leads of a cross-coupled pair (offline: synthetic netlist and curves)."""
import json
import math
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from vco_studio.measure import points as P
from vco_studio.measure import stability as S

CIRCUIT = """simulator lang=spectre
subckt inv IN OUT VDD VSS
M0 (OUT IN VDD VDD) pch w=1u
ends inv

subckt VCO_X OUTN OUTP VDD VSS
MN1 (LP LN VSS VSS) nch w=1u
MN2 (LN LP VSS VSS) nch w=1u
MP1 (OUTP OUTN VDD VDD) pch w=2u
MP2 (OUTN OUTP VDD VDD) pch w=2u
MB (SN VB VSS VSS) nch w=9u
EM (LP VSS \\
    LN VSS) nport file="x.s2p"
ends VCO_X
"""
TB = """parameters VDD=1 VCO_F_GUESS=1e+10
""" + CIRCUIT + """
DUT (OUTN OUTP VDD 0) VCO_X
VDD_SRC (VDD 0) vsource dc=VDD type=dc
ic OUTP=0.5005 OUTN=0.4995 DUT.LP=0.5
simulatorOptions options reltol=1e-4
tran tran stop=3e-08 errpreset=liberal \\
    maxstep=4p
save OUTP OUTN
saveOptions options save=selected
"""
GRAPH = {'name': 'VCO_X', 'instances': [{'name': n, 'role': r} for n, r in (('MN1', 'nmos'), ('MN2', 'nmos'), ('MP1', 'pmos'), ('MP2', 'pmos'), ('MB', 'nmos'))]}
DGSB = ['d', 'g', 's', 'b']


def tank(freqs, *resonances):
    """Y of parallel tanks in series: [(f0, C, G)]."""
    out = []
    for f in freqs:
        w = 2 * math.pi * f
        out.append(1 / sum(1 / complex(g, w * c - c * (2 * math.pi * f0) ** 2 / w) for f0, c, g in resonances))
    return out


class StabilityTest(unittest.TestCase):
    def test_the_pairs_of_the_core(self):
        self.assertEqual(S.core_pairs(CIRCUIT, GRAPH, lambda i: DGSB), [('LP', 'LN'), ('OUTP', 'OUTN')])
        lim = CIRCUIT.replace('MN1 (LP LN', 'MN (DN OUTN').replace('MP1 (OUTP OUTN', 'MP (DP OUTP')
        graph = dict(GRAPH, instances=[{'name': 'MP', 'role': 'pmos'}, {'name': 'MN', 'role': 'nmos'}])
        self.assertEqual(S.core_pairs(lim, graph, lambda i: DGSB), [('DN', 'DP'), ('OUTN', 'OUTP')])
        with self.assertRaises(S.StabilityError):
            S.core_pairs(CIRCUIT, dict(GRAPH, instances=GRAPH['instances'][:1]), lambda i: DGSB)

    def test_the_decks(self):
        deck, nets = S.ac_deck(TB, 'VCO_X', [('LP', 'LN'), ('OUTP', 'OUTN')])
        self.assertEqual(nets, [('DUT.LP', 'DUT.LN'), ('OUTP', 'OUTN')])
        self.assertIn('HFPROBE1 (OUTN OUTP) isource dc=0 type=dc mag=0\nends VCO_X', deck)
        self.assertNotIn('tran tran', deck)
        self.assertNotIn('maxstep', deck)
        self.assertEqual((deck.count('isource'), deck.count('\nsave '), deck.count('nport file')), (2, 1, 1))
        self.assertLess(deck.index('hfoff0'), deck.index('hfon1'))
        fine = S.tran_deck(TB, 60e9, 7e9)
        self.assertIn('method=traponly', fine)
        self.assertIn('maxstep=8.33333e-13', fine)
        with self.assertRaises(S.StabilityError):
            S.ac_deck(TB, 'VCO_X', [('XP', 'XN')])

    def test_a_split_top_is_probed_at_the_contacts_of_the_pair(self):
        """A post-layout top has a net per contact: UP is UP__GM_P there, and only the output keeps its own name."""
        post = TB.replace('MN1 (LP LN', 'XA (LP__GM_N LN__GM_N LP__B3 LN__B3) ACTIVE\nXX (LP__GM_N LN__GM_N').replace(
            'MN2 (LN LP', 'XY (LN__GM_N LP__GM_N').replace('EM (LP VSS', 'EM (LP__GM_N VSS').replace('    LN VSS)', '    LN__GM_N VSS)')
        contacts = {'LP__B3': ['LP', 'CT_MAIN.B3_P'], 'LN__B3': ['LN', 'CT_MAIN.B3_N'], 'LP__GM_X': ['LP', 'GM_X.DP'],
                    'LP__GM_N': ['LP', 'GM_N.DP'], 'LN__GM_N': ['LN', 'GM_N.DN'], 'OUTP__GM_P': ['OUTP', 'GM_P.DP']}
        pairs = [('LP', 'LN'), ('OUTP', 'OUTN')]
        deck, nets = S.ac_deck(post, 'VCO_X', pairs, contacts=contacts)
        self.assertEqual(nets, [('DUT.LP__GM_N', 'DUT.LN__GM_N'), ('OUTP', 'OUTN')])
        self.assertIn('HFPROBE0 (LN__GM_N LP__GM_N) isource', deck)
        with self.assertRaisesRegex(S.StabilityError, 'net LN is not in the netlist and has no contact'):
            S.ac_deck(post, 'VCO_X', pairs, contacts={k: v for k, v in contacts.items() if k != 'LN__GM_N'})
        with self.assertRaisesRegex(S.StabilityError, 'net L[PN] is not in the netlist of VCO_X'):
            S.ac_deck(post, 'VCO_X', pairs)
        both = {'A__GM_N': ['A', 'GM_N.D'], 'A__GM_P': ['A', 'GM_P.G'], 'B__GM_P': ['B', 'GM_P.D']}
        self.assertEqual(S.at_contacts([('A', 'B')], lambda n: '__' in n, both), [('A__GM_P', 'B__GM_P')])

    def test_modes_of_a_curve(self):
        freqs = [1e9 + 0.05e9 * k for k in range(1780)]
        found = S.modes(freqs, tank(freqs, (7.3e9, 1e-12, -3e-3), (62e9, 0.2e-12, -5e-3)))
        self.assertEqual([round(m['f_hz'] / 1e9) for m in found], [7, 62])
        self.assertTrue(all(m['g_S'] < 0 for m in found))
        self.assertEqual(S.modes(freqs, tank(freqs, (7.3e9, 1e-12, 3e-3))), [])

    def test_what_a_transient_settles_at(self):
        times = [k * 1e-12 for k in range(10000)]
        got = S.settled(times, [0.1 + 0.4 * math.sin(2 * math.pi * 7.3e9 * t) for t in times])
        self.assertAlmostEqual(got['f_hz'] / 7.3e9, 1, places=3)
        self.assertAlmostEqual(got['amplitude_v'], 0.4, places=3)
        self.assertIsNone(S.settled(times, [0.0] * len(times))['f_hz'])

    def check(self, starts, high, fine_hz=7.3e9):
        """starts: {code: (osc, f0, flag)}; high: G of the 62 GHz mode in S (negative: a mode)."""
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(__import__('shutil').rmtree, str(folder), True)
        gen = folder / 'gen'
        gen.mkdir()
        (gen / 'circuit.scs').write_text(CIRCUIT)
        (gen / 'graph.json').write_text(json.dumps(GRAPH))
        (gen / 'project.json').write_text(json.dumps({'binding': {'roles': {}}}))
        facts = {'design_dir': str(gen), 'design_id': 'a' * 64, 'registers': {'main': {'bits': 4}}, 'f_guess_hz': 1e10}
        solved = []

        def run_tests(_design, test, points, **kw):
            rows, records = [], []
            for p in points:
                code = p['state']['main']
                run = Path(kw['out_dir']) / str(code)
                run.mkdir(parents=True)
                (run / 'input.scs').write_text(TB)
                osc, f0, flag = starts[code]
                rows += [{'metric': m, 'value': v, 'flags': flag, 'state': {'main': code}} for m, v in
                         (('start_osc', osc), ('start_f0', f0), ('start_amp', 0.4))]
                records.append({'status': 'measured', 'failure_class': None, 'run_dir': str(run)})
            return {'rows': rows, 'points': records}

        def solve(where, text):
            solved.append(where.name)
            where.mkdir(parents=True)
            freqs = [1e9 + 0.05e9 * k for k in range(1780)]
            if 'hfac0' in text:
                y = tank(freqs, (7.3e9, 1e-12, -3e-3), (62e9, 0.2e-12, high))
                for k, (p, n) in enumerate((('DUT.LP', 'DUT.LN'), ('OUTP', 'OUTN'))):
                    (where / ('hfac%d.ac' % k)).write_text('X\nVALUE\n' + ''.join('"freq" %r\n"%s" (%r %r)\n"%s" (0 0)\n' % (
                        f, p, (1 / v).real, (1 / v).imag, n) for f, v in zip(freqs, y)))
            else:
                (where / 'tran.tran.tran').write_text('X\nVALUE\n' + ''.join('"time" %r\n"OUTP" %r\n"OUTN" 0.0\n' % (
                    k * 2e-12, 0.4 * math.sin(2 * math.pi * fine_hz * k * 2e-12)) for k in range(5000)))
            return where
        with mock.patch.object(P, 'design_facts', lambda _d: facts):
            doc = S.check(gen, folder / 'out', codes=list(starts), solve=solve, run_tests=run_tests, parallel=1)
        self.assertEqual(json.loads((folder / 'out' / 'stability.json').read_text())['verdict'], doc['verdict'])
        return doc, solved

    def test_a_missing_sweep_is_not_a_pass(self):
        code = {'start': {'oscillates': True}, 'swept': False, 'high_modes': [], 'fine_start': None, 'f_tank_hz': 7.3e9}
        self.assertEqual(S.judge(code)[0], 'review')
        self.assertEqual(S.judge(dict(code, swept=True)), ('pass', None))

    def test_a_repeated_run_keeps_the_folder_before(self):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(__import__('shutil').rmtree, str(folder), True)
        (folder / 'ac').mkdir()
        (folder / 'ac' / 'kept').write_text('x')
        with mock.patch('vco_studio.kernel.runner.run_bounded', return_value={'exit_code': 1, 'stop_reason': None}):
            with self.assertRaises(RuntimeError):
                S._solve(folder / 'ac', 'x', 'spectre', {}, None, 10)
        self.assertEqual((folder / 'ac' / 'kept').read_text(), 'x')
        self.assertTrue((folder / 'ac-2' / 'input.scs').is_file())

    def test_concurrent_runs_into_one_folder_keep_every_record(self):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(__import__('shutil').rmtree, str(folder), True)
        with ThreadPoolExecutor(8) as pool:
            names = list(pool.map(lambda _k: S._take(folder / 'ac', lambda name: name.mkdir()).name, range(24)))
            for k in pool.map(lambda k: (S.keep_record(folder, {'run': k}), k)[1], range(24)):
                pass
        self.assertEqual(len(set(names)), 24)
        kept = [json.loads(p.read_text())['run'] for p in folder.glob('stability*.json')]
        self.assertEqual(sorted(kept), list(range(24)))

    def test_a_clean_design_passes_without_a_second_transient(self):
        doc, solved = self.check({0: (1.0, 7.3e9, None), 15: (1.0, 7.3e9, None)}, +5e-3)
        self.assertEqual((doc['verdict'], solved), ('pass', ['ac', 'ac']))
        self.assertEqual(doc['codes'][0]['high_modes'], [])

    def test_a_high_mode_is_reviewed_when_the_transients_start_at_the_tank(self):
        doc, solved = self.check({8: (1.0, 7.3e9, None)}, -5e-3)
        self.assertEqual((doc['verdict'], solved), ('review', ['ac', 'start']))
        self.assertEqual({round(m['f_hz'] / 1e9) for m in doc['codes'][0]['high_modes']}, {62})

    def test_a_start_in_the_high_mode_fails(self):
        doc, solved = self.check({0: (0.0, 60.7e9, 'other_mode'), 8: (1.0, 7.3e9, None)}, -5e-3)
        self.assertEqual((doc['verdict'], solved), ('fail', ['ac', 'ac', 'start']))
        self.assertEqual([c['verdict'] for c in doc['codes']], ['fail', 'review'])
        self.assertEqual(doc['codes'][0]['reason'], 'starts at 60.7 GHz, not at the tank frequency')
        self.assertAlmostEqual(doc['codes'][0]['f_tank_hz'] / 7.3e9, 1, places=2)
        doc, _ = self.check({0: (1.0, 7.3e9, None)}, -5e-3, fine_hz=61e9)
        self.assertEqual((doc['verdict'], doc['codes'][0]['reason'].split('; ')[1]), ('fail', 'the fine transient settles at 61.0 GHz'))


if __name__ == '__main__':
    unittest.main()
