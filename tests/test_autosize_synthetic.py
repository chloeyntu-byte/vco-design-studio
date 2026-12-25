"""Autosize control flow against a synthetic oscillator model (no Spectre): it must converge to a
passing design within budget, respect PDK legality, calibrate aux, and never crash. The structures are the bundled
synthetic Class-B pack; an aux bank comes from the test-only second bank of synthetic_topology."""
import fixture_env  # noqa: F401 - test bindings, no user site
from contextlib import ExitStack
import math
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vco_studio.autodesign import autosize  # noqa: E402
from vco_studio.autodesign import aux_bank_binary, bank_binary  # noqa: E402
from synthetic_topology import use_two_banks  # noqa: E402

import atexit as _atexit, shutil as _shutil


def _mkdtemp(**kw):
    """tempfile.mkdtemp that is removed when the test process exits."""
    d = tempfile.mkdtemp(**kw)
    _atexit.register(_shutil.rmtree, d, True)
    return d


def synthetic(project):
    p = project['parameters']
    regs = project['registers']
    bits = regs['main']['bits']
    code = regs['main']['value']
    frac = code / (2 ** bits - 1)
    c_fixed = 1.0
    c_bank = 3.0 * p['bank_cap_scale'] * (1 - 0.8 * frac)      # higher code -> less C -> higher f
    f = 30e9 / math.sqrt(p['L_scale'] * (c_fixed + c_bank))
    knob = p['vdc'] if 'tail' in project['variant'] else p['core_width_scale']
    power = 8.0 * max(knob - 0.3, 0.02) ** 1.5 if knob < 2 else 3.0 * knob
    aux_pen = 0.0
    if 'aux' in regs:
        aux_pen = 0.25 * abs(regs['aux']['value'] - (11 + 2 * frac))      # best aux depends on the main code
    pn = -110 - 10 * math.log10(max(power, 1e-3) / 3) + 20 * math.log10(f / 10e9) - 2 * math.log10(p['L_scale'] + 0.5) + aux_pen
    m = {'frequency_hz': f, 'power_mw': power, 'amplitude_diff_peak_v': 1.0}
    for off in (10000, 100000, 1000000, 10000000):
        pn_o = pn + 20 * math.log10(1e6 / off) + (10 if off == 10000 else 0)
        m['pn_%d_dbc_hz' % off] = pn_o
        m['fom_%d_db' % off] = -pn_o + 20 * math.log10(f / off) - 10 * math.log10(power)
    return {'status': 'measured', 'metrics': m, 'registers': regs, 'warnings': [], 'path': '/tmp/synthetic'}


class SyntheticAutosize(unittest.TestCase):
    def run_cell(self, family, variant, f0=10e9, p=5.0, budget=64, aux=False, cell_over=None):
        calls = []
        stack = ExitStack()
        if aux:
            use_two_banks(stack)        # class_b/tail with a test-only aux bank on the tank

        def fake_measure(self_ex, project, label):
            if self_ex.used >= self_ex.budget:
                raise autosize.BudgetExhausted('budget')
            if not autosize._legal(project):
                raise autosize.DesignInvalid('illegal geometry')
            self_ex.used += 1
            r = synthetic(project)
            r['_label'] = label
            calls.append(label)
            self_ex.history.append({'label': label})
            return r
        cell = {'pdk': 'demo_a', 'family': family, 'variant': variant, 'f0_hz': f0, 'p_cap_mw': p,
                'tr_min': 0.10, 'main_bits': 4, 'q_target': 15,
                'pvt': False}  # the TT flow; PVT design points: tests/test_pvtdesign.py
        cell.update(cell_over or {})
        def fake_measure2(self_ex, project, label, noise=True):
            r = fake_measure(self_ex, project, label)
            if not noise and r.get('metrics'):
                r['metrics'] = {k: v for k, v in r['metrics'].items() if not k.startswith(('pn_', 'fom_'))}
            return r
        def fake_gain(ex, r, label):          # unless a test patches _gain: a valid nominal startup gain
            return {'gm_rp': 4.5, 'valid': True, 'class': 'nominal'}
        patches = [mock.patch.object(autosize.Executor, 'measure', fake_measure2), mock.patch.object(autosize, '_scan', lambda *a, **k: None),
                   mock.patch.object(bank_binary, '_bank_pretune', lambda *a, **k: None)]
        if not isinstance(autosize._gain, mock.Mock) and getattr(autosize._gain, '__name__', '') == '_gain':
            patches.append(mock.patch.object(autosize, '_gain', fake_gain))
        for pt in patches:
            pt.start()
        try:
            with stack:
                rec = autosize.autosize(cell, _mkdtemp(prefix='synth-'), budget=budget, log=lambda *a: None)
        finally:
            for pt in patches:
                pt.stop()
        return rec, calls

    def test_tail_with_aux_bank_passes_with_aux_map(self):
        rec, calls = self.run_cell('class_b', 'tail', aux=True)
        self.assertEqual(rec['status'], 'pass', rec.get('error') or rec.get('evaluation'))
        self.assertLessEqual(rec['sims_used'], 64)
        ev = rec['evaluation']
        self.assertTrue(ev['checks']['center'] and ev['checks']['tr'] and ev['checks']['power'])
        self.assertIn('aux_map', ev)
        self.assertTrue(any(c.startswith('aux') for c in calls))

    def test_voltage_biased_family_uses_width_knob(self):
        rec, _ = self.run_cell('class_b', 'nmos', f0=20e9, p=10.0)
        self.assertEqual(rec['power_knob'], 'core_width_scale')
        self.assertIn(rec['status'], ('pass', 'constraint_fail'))

    def test_budget_is_respected(self):
        rec, calls = self.run_cell('class_b', 'nmos', budget=6)
        self.assertLessEqual(len(calls), 6)


if __name__ == '__main__':
    unittest.main()


class ReviewRegressions(unittest.TestCase):
    """Mixed parameters, lost best design, center_tr in stages."""

    def test_realize_returns_the_measured_project(self):
        cell = {'pdk': 'demo_a', 'family': 'class_b', 'variant': 'tail', 'f0_hz': 10e9, 'p_cap_mw': 5.0, 'tr_min': 0.1, 'main_bits': 4}

        class Ex:
            used, budget = 0, 99
            def measure(self, project, label, noise=True, condition=None):
                self.used += 1
                r = synthetic(project)
                r['metrics']['frequency_hz'] *= 1.2   # never converges -> loop exhausts max_iter
                r['_vdc'] = project['parameters']['vdc']
                return r
        p = autosize._project(cell)
        knob = autosize.PowerKnob(cell, p)
        r, proj = autosize._realize(Ex(), p, cell, knob, max_iter=3)
        self.assertEqual(r['_vdc'], proj['parameters']['vdc'])

    def test_budget_exhaustion_keeps_best(self):
        orig = aux_bank_binary._aux_calibrate

        def boom(*a, **k):
            raise autosize.BudgetExhausted('budget')
        # the order before the flow option checks_first: the 2f step runs before the loop gain is measured
        with mock.patch.object(aux_bank_binary, '_aux_calibrate', boom), mock.patch.object(autosize, '_gain', return_value=None):
            rec, _ = SyntheticAutosize.run_cell(self, 'class_b', 'tail', aux=True, cell_over={'checks_first': False})
        # the base stage stops at its budget (the reserve for the gain recovery stays) and keeps its best design
        self.assertTrue(rec.get('budget_exhausted') or rec.get('base_budget_stopped'))
        self.assertIsNotNone(rec.get('design'))
        self.assertEqual(rec['status'], 'constraint_fail')
        self.assertTrue(rec['evaluation']['gain_unchecked'])
        # default order (checks_first): the candidate passes its loop gain, then its 2f step stops at the budget; the
        # design measured before it is kept
        with mock.patch.object(aux_bank_binary, '_aux_calibrate', boom):
            rec, _ = SyntheticAutosize.run_cell(self, 'class_b', 'tail', aux=True)
        self.assertTrue(rec.get('budget_exhausted') or rec.get('base_budget_stopped'))
        self.assertIsNotNone(rec.get('design'))
        self.assertFalse(rec['evaluation'].get('gain_unchecked'))
        # ... and a candidate whose loop gain cannot be measured does not get the 2f step at all
        with mock.patch.object(aux_bank_binary, '_aux_calibrate', boom), mock.patch.object(autosize, '_gain', return_value=None):
            rec, _ = SyntheticAutosize.run_cell(self, 'class_b', 'tail', aux=True)
        self.assertFalse(rec.get('budget_exhausted') or rec.get('base_budget_stopped'))
        self.assertEqual(rec['status'], 'constraint_fail')
        self.assertIn('checks_first', rec['two_f']['skipped'])

    def test_stages_center_tr(self):
        from vco_studio.delivery.stages import band_ok
        spec = {'band_mode': 'center_tr', 'center_hz': 10e9, 'tr_min_pct': 20, 'frequency_band_hz': [9e9, 11e9]}
        self.assertTrue(band_ok([9.09e9, 11.11e9], spec))
        self.assertFalse(band_ok([9.09e9, 11.11e9], {'frequency_band_hz': [9e9, 11e9]}))


class GainVariants(unittest.TestCase):
    """docs/METHODS.md: gain measured by loopgain steers the variants; excess gain is explored, not forbidden."""

    def test_variant_choice(self):
        class K:
            kind = 'vdc'
        self.assertEqual([v[0] for v in autosize._gain_variants(K(), {'gm_rp': 8.0, 'valid': True})], ['gain_nominal_width'])
        # a low gain is the recovery's job (its probes include L up); variants explore accepted designs only
        self.assertEqual(autosize._gain_variants(K(), {'gm_rp': 3.5, 'valid': True}), [])
        self.assertEqual(autosize._gain_variants(K(), None), [])
        self.assertEqual(autosize._gain_variants(K(), {'gm_loop': 2.0, 'valid': True}), [])
        # low swing explores L up for any structure once the acceptance is met
        sw = {'min_amp_v': 0.5, 'limit_v': 1.0}
        self.assertEqual([v[0] for v in autosize._gain_variants(K(), {'gm_rp': 3.5, 'valid': True}, sw)], ['swing_L'])

    def test_gain_recorded_per_variant(self):
        seen = []

        def fake_gain(ex, r, label):
            seen.append(label)
            return {'gm_rp': 8.0 if label.startswith('base') else 4.2, 'valid': True, 'class': 'x'}
        with mock.patch.object(autosize, '_gain', fake_gain):
            rec, _ = SyntheticAutosize.run_cell(self, 'class_b', 'tail', budget=60, aux=True)
        self.assertTrue(seen[0].startswith('base'))   # gain is measured at every evaluated code (base-m0, ...)
        self.assertTrue(any(v['variant'].startswith('gain_nominal') for v in rec['variants']))
        self.assertTrue(all('gain' in v for v in rec['variants']))
        self.assertIn('swing', rec['evaluation'])


class Plan(unittest.TestCase):
    def test_plan_follows_flow(self):
        from vco_studio.autodesign.sizing import plan, gain_class
        spec = {'frequency_band_hz': [9.5e9, 10.5e9], 'power_max_mw': 5.0, 'vdd_v': 1.0, 'main_bits': 4}
        r = plan(spec, q=20, gain=4, gm_over_id=10)
        self.assertAlmostEqual(r['gm_single_s'], 0.025)
        self.assertAlmostEqual(r['rp_ohm'] * r['gm_single_s'], 4.0)
        self.assertAlmostEqual(r['l_differential_h'], r['rp_ohm'] / (20 * 2 * math.pi * r['f_center_hz']))
        self.assertEqual(gain_class(8), 'excess')
        self.assertEqual(gain_class(4), 'nominal')


class TableRows(unittest.TestCase):
    def test_rows_have_four_offsets_and_gain(self):
        from vco_studio.autodesign.select import table_rows, table_csv, table_markdown_full
        rec, _ = SyntheticAutosize.run_cell(self, 'class_b', 'tail', budget=40, aux=True)
        rec['key'] = 'k'
        rows = table_rows([rec])
        r = rows[0]
        for o in ('10000', '100000', '1000000', '10000000'):
            self.assertIsNotNone(r['fom_worst_%s' % o])
        self.assertEqual(sorted(r['codes']), [0, 8, 15])
        self.assertIn('fom_worst_10000', table_csv(rows).splitlines()[0])
        self.assertIn('class_b', table_markdown_full(rows))


class NoStartup(unittest.TestCase):
    def test_no_oscillation_raises_power_then_L(self):
        cell = {'pdk': 'demo_a', 'family': 'class_b', 'variant': 'tail', 'f0_hz': 10e9, 'p_cap_mw': 5.0, 'tr_min': 0.1, 'main_bits': 4}
        seen = []

        class Ex:
            used, budget = 0, 99
            def measure(self, project, label, noise=True, condition=None):
                self.used += 1
                seen.append((project['parameters']['vdc'], project['parameters']['L_scale']))
                if len(seen) <= 3:
                    return {'status': 'failed', 'failure_class': 'no_oscillation', 'error': 'No oscillation: ...',
                            'dc_power_mw': 3.0 if len(seen) == 1 else 4.6}
                return synthetic(project)
        p = autosize._project(cell)
        p['parameters']['vdc'] = 0.9
        autosize._realize(Ex(), p, cell, autosize.PowerKnob(cell, p), max_iter=3)
        self.assertGreater(seen[1][0], seen[0][0])          # headroom: power knob up
        self.assertEqual(seen[2][0], seen[1][0])            # at the cap: power unchanged (core wider instead)
        self.assertGreater(p['parameters']['core_width_scale'], 1.0)


class PresizeSolver(unittest.TestCase):
    """The tank-scan presize identifies fixed and bank capacitance and solves L and the bank for f0 and TR."""

    def test_converges_on_a_capacitor_model(self):
        cell = {'pdk': 'demo_a', 'family': 'class_b', 'variant': 'tail', 'f0_hz': 10e9, 'p_cap_mw': 5.0, 'tr_min': 0.30}
        p = autosize._project(cell)
        p['parameters']['L_scale'] = 1.0
        p['parameters']['bank_cap_scale'] = 0.4

        def fake_scan(ex, project, code, f_hint, label):
            L = project['parameters']['L_scale']
            s = project['parameters']['bank_cap_scale']
            c = 1.0 + s * (3.0 if code == 0 else 0.8)            # fixed C + bank (on/off states)
            return {'f_hz': 12e9 / math.sqrt(L * c), 'Rp_diff_ohm': 300.0, 'margin': 2.5, 'gm_Rp_ext': 5.0, 'terminal_gm': {}}

        class Ex:
            def log(self, *a):
                pass
        with mock.patch.object(autosize, '_scan', fake_scan), mock.patch.object(autosize, '_scale_param_legal',
                                                                               lambda prj, key, f, also=(): prj['parameters'].__setitem__(key, prj['parameters'][key] * f) or f):
            steps = autosize._presize(Ex(), p, cell)
        last = steps[-1]
        center = (last['f_lo_ghz'] + last['f_hi_ghz']) / 2
        self.assertLess(abs(center / 10 - 1), 0.03, steps)
        self.assertGreaterEqual(last['tr_pct'], 30 * 1.05 - 0.2, steps)
        self.assertLessEqual(len(steps), 4)


class JointAuxAndGainCheck(unittest.TestCase):
    """Joint aux choice counterexample and the startup-gain acceptance."""

    @staticmethod
    def _row(c, a, f, fo, power=5):
        m = dict(frequency_hz=f, power_mw=power, amplitude_diff_peak_v=1)
        for o in (10000, 100000, 1000000, 10000000):
            m['fom_%d_db' % o] = fo
            m['pn_%d_dbc_hz' % o] = -fo + 20 * math.log10(f / o) - 10 * math.log10(power)
        return dict(status='measured', physical_identity='same', path='/synthetic', metrics=m,
                    registers=dict(main=dict(value=c), aux=dict(value=a)))

    def test_aux_choice_keeps_the_band(self):
        row = self._row
        cell = dict(f0_hz=10e9, tr_min=.30, p_cap_mw=10)
        base = {c: row(c, 0, f, 170 if c == 8 else 180) for c, f in ((0, 8e9), (8, 10e9), (15, 12e9))}
        project = dict(parameters={}, registers=dict(main=dict(bits=4, value=8), aux=dict(bits=4, value=0)))

        class Ex:
            budget, used = 100, 0

            def measure(self, p, label):
                self.used += 1
                c, a = p['registers']['main']['value'], p['registers']['aux']['value']
                f = ({0: 8e9, 8: 10e9, 15: 12e9} if a == 0 else {0: 9.5e9, 8: 10e9, 15: 10.5e9})[c]
                return row(c, a, f, 185 if a else (170 if c == 8 else 180))
        ev = autosize._evaluate(base, cell)
        got, _, codes, info = aux_bank_binary._aux_calibrate(Ex(), project, cell, ev, base)
        self.assertEqual(got['status'], 'pass')
        self.assertAlmostEqual(got['fom_score_worst'], 180.0)
        self.assertGreater(codes[8]['registers']['aux']['value'], 0)
        self.assertEqual(codes[0]['registers']['aux']['value'], 0)

    def test_aux_choice_keeps_a_short_tr(self):
        # a design whose TR is below the target; another aux code per main code gives a little more FoM but pulls
        # the top code in. Every combination misses the target: the joint choice must keep
        # the TR the design has (TR_FLOOR_GIVE), not rank by FoM
        row = self._row
        cell = dict(f0_hz=10e9, tr_min=.4478, p_cap_mw=10)
        fa = {0: {0: 7.448e9, 8: 8.874e9, 15: 11.155e9}, 1: {0: 7.505e9, 8: 8.356e9, 15: 10.171e9}}
        base = {c: row(c, 0, fa[0][c], 184) for c in (0, 8, 15)}
        project = dict(parameters={}, registers=dict(main=dict(bits=4, value=8), aux=dict(bits=4, value=0)))

        class Ex:
            budget, used = 100, 0

            def measure(self, p, label):
                self.used += 1
                c, a = p['registers']['main']['value'], p['registers']['aux']['value']
                return row(c, a, fa[1 if a else 0][c], 186 if a else 184)
        ev = autosize._evaluate(base, cell)
        self.assertFalse(ev['checks']['tr'])
        self.assertAlmostEqual(autosize._tr_floor(ev), ev['tr_pct'] / 100 - autosize.TR_FLOOR_GIVE, 9)
        got, _, codes, info = aux_bank_binary._aux_calibrate(Ex(), project, cell, ev, base)
        self.assertGreaterEqual(got['tr_pct'], ev['tr_pct'] - 100 * autosize.TR_FLOOR_GIVE - 1e-9)
        self.assertEqual(codes[15]['registers']['aux']['value'], 0)
        self.assertIn('tr_floor_pct', info)
        # the old ranking (FoM alone among designs that all miss the TR) would give the TR away
        lost = autosize._evaluate({0: row(0, 1, fa[1][0], 186), 8: row(8, 1, fa[1][8], 186), 15: row(15, 1, fa[1][15], 186)}, cell)
        self.assertLess(lost['tr_pct'], 31)
        self.assertTrue(autosize._better(lost, ev))
        self.assertFalse(autosize._better_floor(lost, ev, autosize._tr_floor(ev)))
        # a design that meets its target has no floor (the target is the floor): unchanged behaviour
        self.assertIsNone(autosize._tr_floor(autosize._evaluate(base, dict(cell, tr_min=0.35))))

    def test_gain_is_part_of_the_acceptance(self):
        ev = {'status': 'pass', 'checks': {'center': True, 'tr': True, 'power': True}}
        ev['gain'] = {'gm_rp': 2.8, 'valid': True}
        autosize._gain_check(ev, {})
        self.assertEqual(ev['status'], 'constraint_fail')
        ev['gain'] = {'gm_rp': 4.2, 'valid': True}
        autosize._gain_check(ev, {})
        self.assertEqual(ev['status'], 'pass')
        ev['gain'] = {'error': 'x'}            # no valid measurement: fail closed
        autosize._gain_check(ev, {})
        self.assertEqual(ev['status'], 'constraint_fail')
        self.assertFalse(ev['checks']['gain'])
        self.assertTrue(ev['gain_unchecked'])


class GainRecovery(unittest.TestCase):
    """Deterministic HB/gain solver responses exercise the common recovery step."""

    def recovery(self, gains=(4.5, 4.5, 4.5), budget=48, factors=(1.5, 2.0), fail_2f=False, fom_penalty=0, limited_2f=False, base_gain=2.5,
                 opts=None):
        cell = {'pdk': 'demo_a', 'family': 'class_b', 'variant': 'nmos',
                'f0_hz': 10e9, 'p_cap_mw': 5.0, 'tr_min': .30, 'f_tol': .03}
        cell.update(opts or {})
        project = autosize._project(cell)
        rec = autosize._recipe('class_b', 'nmos')
        rec['gain_knobs'] = [{'param': 'core_length_scale', 'factors': list(factors)}]
        labels = []
        class Ex:
            used = 0
            lg_used = 0
            def __init__(self):
                self.budget = 80
            def log(self, msg):
                pass
            def measure(self, p, label, noise=True, condition=None):
                if self.used >= self.budget:
                    raise autosize.BudgetExhausted('mock budget')
                self.used += 1
                labels.append(label)
                r = synthetic(p)
                code = p['registers']['main']['value']
                r['metrics']['frequency_hz'] = {0: 8.4e9, 8: 10e9, 15: 11.6e9}[code]
                r['metrics']['power_mw'] = 4.8
                for key in list(r['metrics']):
                    if key.startswith('fom_'):
                        r['metrics'][key] = 190 - fom_penalty
                r['_gain'] = dict(zip((0, 8, 15), gains))[code]
                return r
        ex = Ex()
        base_codes = {c: ex.measure(autosize._set_code(project, main=c), 'base') for c in (0, 8, 15)}
        for r in base_codes.values():
            r['_gain'] = base_gain
            for k in list(r['metrics']):
                if k.startswith('fom_'):
                    r['metrics'][k] = 190
        ev = autosize._evaluate(base_codes, cell)
        ev['gain'] = {'gm_loop': base_gain, 'gm_rp': 8.0, 'valid': True}
        autosize._gain_check(ev, cell)
        ex.used = 0
        cell['gain_budget'] = budget
        def two_f(ex, p, cell, knob, e, cds, rec, label, **kw):
            if fail_2f:
                ex.used = ex.budget
                raise autosize.BudgetExhausted('2f budget')
            return e, p, cds, {'step': rec['two_f']['step'], 'budget_limited': limited_2f}
        screen = lambda ex, pr, cl, knob=None, **kw: [{'margin_governing': 2.0, 'tr_pct': 33.0, 'f_lo_ghz': 8.4, 'f_hi_ghz': 11.6, 'dc_power_mw': 4.6}]
        with mock.patch.object(autosize, '_gain', lambda ex, r, label: {'gm_loop': r['_gain'], 'valid': True}), \
                mock.patch.object(autosize, '_presize', screen), mock.patch.object(autosize, '_scan', lambda *a, **k: None), \
                mock.patch.object(autosize, '_design_2f', side_effect=two_f) as design_2f:
            result = autosize._gain_recover(ex, project, cell, ev, base_codes, rec)
        return result, ex, labels, design_2f

    def test_pushes_towards_target_but_keeps_better_fom(self):
        """Gain 3.5 passes the acceptance (3); recovery still tries the target 4 and keeps it only if it ranks better."""
        (ev, p, cds, info), ex, calls, two_f = self.recovery(base_gain=3.5, fom_penalty=2)
        self.assertEqual(ev['status'], 'pass')
        self.assertFalse(info.get('skipped'))
        self.assertFalse(info['adopted'])            # higher gain but lower FoM: not worth it
        self.assertEqual(ev['gain']['gm_loop'], 3.5)
        (ev, p, cds, info), ex, calls, two_f = self.recovery(base_gain=3.5, fom_penalty=-1)
        self.assertTrue(info['adopted'])             # higher gain and better FoM: kept

    def test_adopts_passing_gain_even_with_lower_fom(self):
        (ev, p, cds, info), ex, calls, two_f = self.recovery(fom_penalty=2)
        self.assertEqual(ev['status'], 'pass')
        self.assertTrue(info['adopted'])
        self.assertEqual(p['parameters']['core_length_scale'], 1.5)
        self.assertEqual(set(cds), {0, 8, 15})
        self.assertEqual(ev['gain']['per_code'], {'0': 4.5, '8': 4.5, '15': 4.5})
        self.assertEqual(two_f.call_count, 1)
        self.assertEqual(ex.budget, 80)

    def test_rejects_gain_loss_at_one_code(self):
        (ev, p, cds, info), ex, calls, two_f = self.recovery(gains=(4.5, 2.2, 4.5))
        self.assertEqual(ev['gain']['gm_loop'], 2.5)
        self.assertNotIn('core_length_scale', p['parameters'])
        self.assertFalse(info['adopted'])
        self.assertEqual(two_f.call_count, 0)          # gain first: no probe improved, no 2f step
        self.assertTrue(all(a['reason'] == 'gain did not improve' for a in info['attempts'] if a.get('status') not in ('skipped', 'screened')))

    def test_smaller_gain_shortfall_wins_over_fom(self):
        """Both below the acceptance: the smaller shortfall ranks first (_better), the FoM decides only at equal shortfall."""
        (ev, p, cds, info), ex, calls, two_f = self.recovery(gains=(2.8, 2.8, 2.8), fom_penalty=2)
        self.assertTrue(info['adopted'])
        self.assertEqual(ev['gain']['gm_loop'], 2.8)
        self.assertEqual(two_f.call_count, 1)

    def test_budget_skips_and_restores_executor(self):
        (ev, p, cds, info), ex, calls, two_f = self.recovery(budget=0)
        self.assertEqual(ex.used, 0)
        self.assertEqual(ex.budget, 80)
        self.assertEqual(info['attempts'][0]['reason'], 'gain recovery budget')
        self.assertFalse(info['adopted'])
        self.assertEqual(two_f.call_count, 0)

    def test_budget_during_2f_still_compares_the_probe(self):
        """Gain first, 2f after: a probe that meets the acceptance is not discarded because its 2f
        step ran out of budget; the incomplete 2f is recorded."""
        (ev, p, cds, info), ex, calls, two_f = self.recovery(budget=12, fail_2f=True)
        self.assertEqual(ev['gain']['gm_loop'], 4.5)
        self.assertTrue(info['adopted'])
        self.assertIn('budget', info['two_f']['skipped'])
        self.assertEqual(ex.budget, 80)

    def test_partial_2f_is_recorded_not_a_veto(self):
        """Gain first, 2f after: an incomplete 2f step of the chosen probe is reported, it does not discard the probe."""
        (ev, p, cds, info), ex, calls, two_f = self.recovery(limited_2f=True)
        self.assertTrue(info['adopted'])
        self.assertTrue(info['two_f']['budget_limited'])
        self.assertEqual(ev['gain']['gm_loop'], 4.5)

    def test_aux_search_reports_unmeasured_budget_points(self):
        cell = {'pdk': 'demo_a', 'family': 'class_b', 'variant': 'tail',
                'f0_hz': 10e9, 'p_cap_mw': 5.0, 'tr_min': .1}
        with ExitStack() as stack:
            use_two_banks(stack)
            project = autosize._project(cell)
            cds = {code: synthetic(autosize._set_code(project, main=code)) for code in (0, 8, 15)}
            ev = autosize._evaluate(cds, cell)
            class Ex:
                budget = used = 0
            with mock.patch.object(autosize, '_cm_table', return_value=None):
                e2, p2, c2, info = aux_bank_binary._aux_calibrate(Ex(), project, cell, ev, cds)
        self.assertTrue(info['budget_limited'])
        self.assertEqual(set(info['budget_skipped']), {'0', '8', '15'})

    def test_duplicates_and_illegal_geometry_are_logged(self):
        # every knob screened together (flow option recover_prune off)
        (ev, p, cds, info), ex, calls, two_f = self.recovery(gains=(2.5, 2.5, 2.5), factors=(1, 1.5, 1.5, 1000),
                                                             opts={'recover_prune': False})
        self.assertEqual([a.get('reason') for a in info['attempts']],
                         ['duplicate parameters', 'gain did not improve', 'duplicate parameters', 'outside PDK geometry limits',
                          'gain did not improve', 'same tank scan as the param probe',
                          'no aux bank on the differential tank', 'screened below the verified probes'])
        # then TR margin, bank C ratio (same scan), aux Q (Hegazi tail: aux on the tail node only) and L up
        self.assertEqual([a['kind'] for a in info['attempts'][-4:]], ['tr_margin', 'bank_ratio', 'aux_q', 'L'])
        self.assertEqual(two_f.call_count, 0)
        # default (recover_prune): the recipe knob, TR margin and bank C ratio first; they do not reach the acceptance,
        # so the second tier (L up, aux Q) is screened; L up does not rank in the best two of both tiers (as with one
        # tier above), so it is not verified
        (ev, p, cds, info), ex, calls, two_f = self.recovery(gains=(2.5, 2.5, 2.5), factors=(1, 1.5, 1.5, 1000))
        self.assertEqual([a.get('reason') for a in info['attempts']],
                         ['duplicate parameters', 'gain did not improve', 'duplicate parameters', 'outside PDK geometry limits',
                          'gain did not improve', 'same tank scan as the param probe',
                          'screened below the verified probes (both tiers)', 'no aux bank on the differential tank'])
        self.assertEqual([a['kind'] for a in info['attempts'][-4:]], ['tr_margin', 'bank_ratio', 'L', 'aux_q'])
        self.assertTrue(info['tier2']['screened'])
        self.assertEqual(info['tier2']['verified'], [])
        self.assertEqual(two_f.call_count, 0)

    def test_power_fit_resets_for_a_changed_network(self):
        cell = {'pdk': 'demo_a', 'family': 'class_b', 'variant': 'nmos',
                'f0_hz': 10e9, 'p_cap_mw': 5.0, 'local_power_fit': True}
        project = autosize._project(cell)
        knob = autosize.PowerKnob(cell, project)
        knob.record(1.0, 4.0, project=project)
        project['parameters']['core_width_scale'] = 1.1
        knob.record(1.1, 4.4, project=project)
        self.assertEqual(len(knob.points), 2)
        project['parameters']['L_scale'] *= 1.2
        knob.record(1.1, 5.0, project=project)
        self.assertEqual(knob.points, [(1.1, 5.0)])
        knob.step(project, 5.0, 4.8)
        self.assertLess(project['parameters']['core_width_scale'], 1.1)

    def test_recovery_power_window_actually_retunes_low_power(self):
        cell = {'pdk': 'demo_a', 'family': 'class_b', 'variant': 'nmos',
                'f0_hz': 10e9, 'p_cap_mw': 5.0, 'tr_min': .3,
                'p_target_frac': .97, 'p_floor_frac': .90}
        project = autosize._project(cell)
        class Ex:
            used = 0
            def measure(self, p, label, noise=True, condition=None):
                self.used += 1
                r = synthetic(p)
                r['metrics']['power_mw'] = 4.4 * p['parameters']['core_width_scale']
                r['metrics']['frequency_hz'] = 10e9
                return r
        ex = Ex()
        result, measured = autosize._realize(ex, project, cell, autosize.PowerKnob(cell, project))
        self.assertGreaterEqual(ex.used, 2)
        self.assertGreaterEqual(result['metrics']['power_mw'], 4.5)
        self.assertLessEqual(result['metrics']['power_mw'], 5.0)

    def test_missing_gain_at_any_code_fails_closed(self):
        cds = {0: {'status': 'measured'}, 8: {'status': 'measured'}, 15: {'status': 'measured'}}
        with mock.patch.object(autosize, '_gain', side_effect=[{'gm_loop': 5, 'valid': True}, None, {'gm_loop': 6, 'valid': True}]):
            gain = autosize._gain_min(None, cds, 'test')
        ev = {'status': 'pass', 'checks': {'power': True}, 'gain': gain}
        autosize._gain_check(ev, {})
        self.assertEqual(ev['status'], 'constraint_fail')
        self.assertFalse(gain['valid'])

    def test_nominal_gain_skips_recovery_at_normal_entry(self):
        rec, calls = SyntheticAutosize.run_cell(self, 'class_b', 'tail', aux=True)
        self.assertEqual(rec['gain_recovery']['skipped'], 'gain target already met')
        self.assertFalse(any(s.startswith('gain-recover') for s in calls))


class GainRecordOnDisk(unittest.TestCase):
    """autosize._gain and the record <generated>/gain/loopgain.json of the tank scan at the HB frequency."""

    def measure_cached(self, cached, replacement=None):
        import json
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            generated = Path(directory)
            (generated / 'project.json').write_text(json.dumps({'registers': {'main': {'bits': 4, 'value': 0}}}))
            path = generated / autosize.GAIN_DIR / 'loopgain.json'
            if cached is not None:
                path.parent.mkdir()
                path.write_text(json.dumps(cached))
            ex = SimpleNamespace(lock_command=None, lg_used=0, log=lambda message: None, workdir=generated)
            result = {'status': 'measured', '_generated': str(generated), 'metrics': {'frequency_hz': 10e9}}
            entry = {'status': 'measured' if replacement else 'failed', 'failure_class': None if replacement else 'no_oscillation'}
            with mock.patch('vco_studio.measure.scan.scan', return_value={'codes': [entry], 'rows': []}) as scan, \
                    mock.patch('vco_studio.measure.flow_records.gain_record', return_value=dict(replacement or {})):
                gain = autosize._gain(ex, result, 'cache')
                again = autosize._gain(ex, result, 'again')
            return gain, again, ex.lg_used, scan.call_count

    def test_a_record_is_measured_once(self):
        gain, again, runs, calls = self.measure_cached(None, {'gm_Rp_ext': 8.0, 'gm_Z21_ext': 2.5, 'valid': True})
        self.assertEqual((gain['gm_loop'], again['gm_loop'], runs, calls), (2.5, 2.5, 1, 1))
        ev = {'status': 'pass', 'checks': {'power': True}, 'gain': gain}
        autosize._gain_check(ev, {})
        self.assertEqual(ev['status'], 'constraint_fail')

    def test_a_scan_without_a_loop_gain_fails_closed(self):
        gain, _again, runs, _calls = self.measure_cached({'gm_Rp_ext': 8.0, 'valid': True})
        self.assertIn('the tank scan gave no loop gain', gain['error'])
        self.assertFalse(gain.get('valid'))
        ev = {'status': 'pass', 'checks': {'power': True}, 'gain': gain}
        autosize._gain_check(ev, {})
        self.assertEqual((ev['status'], ev['gain_unchecked']), ('constraint_fail', True))

    def test_a_record_with_a_loop_gain_is_reused(self):
        gain, _again, runs, calls = self.measure_cached({'gm_Rp_ext': 8.0, 'gm_Z21_ext': 4.2, 'valid': True})
        self.assertEqual((gain['gm_loop'], runs, calls), (4.2, 0, 0))


class PowerKnobRegression(unittest.TestCase):
    def project(self, family='class_b', variant='nmos'):
        cell = {'pdk': 'demo_a', 'family': family, 'variant': variant,
                'f0_hz': 10e9, 'p_cap_mw': 5.0}
        project = autosize._project(cell)
        return cell, project, autosize.PowerKnob(cell, project)

    def test_dc_points_do_not_drive_periodic_power_fit(self):
        _, p, knob = self.project()
        for width, power in ((1, .2232638), (2.5, .5581507)):
            p['parameters']['core_width_scale'] = width
            knob.record(width, power, project=p, mode='dc')
        p['parameters']['core_width_scale'] = 6.25
        knob.record(6.25, 12.8093451, project=p)
        self.assertEqual(knob.points, [(6.25, 12.8093451)])
        knob.step(p, 12.8093451, 4.6)
        self.assertLess(p['parameters']['core_width_scale'], 6.25)
        knob.record(knob.get(p), .5, project=p, mode='dc')
        self.assertEqual(len(knob.points), 1)

    def test_default_fit_is_local_to_network_and_controls(self):
        _, p, knob = self.project()
        knob.record(1, 2, project=p)
        p['parameters']['core_width_scale'] = 2
        knob.record(2, 4, project=p)
        self.assertEqual(len(knob.points), 2)
        p['parameters']['bank_cap_scale'] *= 1.2
        knob.record(2, 5, project=p)
        self.assertEqual(knob.points, [(2, 5)])
        p['registers']['main']['value'] = 0
        knob.record(2, 6, project=p)
        self.assertEqual(knob.points, [(2, 6)])

    def test_nonmonotonic_secant_respects_width_power_direction(self):
        _, p, knob = self.project()
        knob.record(1, 6, project=p)
        p['parameters']['core_width_scale'] = 2
        knob.record(2, 5, project=p)
        knob.step(p, 5, 4.6)
        self.assertLess(knob.get(p), 2)

    def test_realize_does_not_widen_after_dc_to_hb_transition(self):
        cell, p, knob = self.project()
        widths = []
        class Ex:
            def measure(self, project, label, noise=True, condition=None):
                width = project['parameters']['core_width_scale']
                widths.append(width)
                if width < 3:
                    return {'status': 'failed', 'failure_class': 'no_oscillation',
                            'dc_power_mw': .22326 * width, 'error': 'No oscillation'}
                return {'status': 'measured', 'metrics': {
                    'frequency_hz': 10e9, 'power_mw': 2.05 * width}}
        autosize._realize(Ex(), p, cell, knob)
        self.assertEqual(widths[:3], [1, 2.5, 6.25])
        # The reduced width repeats an earlier failed design, so _realize stops
        # before another solver call; the external working project keeps that step.
        self.assertLess(knob.get(p), widths[2])
        self.assertEqual(knob.power_mode, 'hb')
        self.assertLessEqual(max(widths), 6.25)


# The TR scan-offset measurement of the gain recovery runs tank scans (Spectre); unit tests never start the solver.
_TROFS = mock.patch.object(autosize, '_tr_scan_offset', lambda *a, **k: 0.0)


def setUpModule():
    _TROFS.start()


def tearDownModule():
    _TROFS.stop()
