"""Calibration contract: the empirical coefficients of the oscillating-power model and the tail stage come from the
user's binding (calibration section); without it the prediction is off or falls back to a generic form. Every number
below is a synthetic test value, not a property of any process."""
import fixture_env  # noqa: F401 - test bindings, no user site
import copy
import unittest
from unittest import mock

from vco_studio.autodesign import autosize, oscpower
from vco_studio.kernel import tailres
from vco_studio.autodesign import tail_r_binary

SYNTH = {'calibration': {'osc_power': {'beta0': 1.0, 'beta_p': 1.0, 'smooth': 2.0}}}
SCAN_LO = {'margin': 2.0, 'Rp_diff_ohm': 400.0, 'dc_power_mw': 1.0, 'gm_sum_ext_S': 0.01}
SCAN_HI = {'margin': 1.6, 'Rp_diff_ohm': 300.0, 'dc_power_mw': 1.0, 'gm_sum_ext_S': 0.01}


class OscPowerCalibration(unittest.TestCase):
    def test_no_calibration_turns_the_model_off(self):
        self.assertIsNone(oscpower.calibration({}))
        self.assertIsNone(oscpower.calibration({'calibration': {'osc_power': {'beta0': 1.0}}}))
        self.assertIsNone(oscpower.from_scan(SCAN_LO, SCAN_HI, 1.0, 0.5, 15, cal=None))
        with self.assertRaises(ValueError):
            oscpower.point(1.0, 2.0, 400.0, 1.0, 0.3, 0.5, None)

    def test_synthetic_calibration_predicts(self):
        cal = oscpower.calibration(SYNTH)
        self.assertEqual((cal['beta0'], cal['beta_p'], cal['smooth'], cal['beta_scale']), (1.0, 1.0, 2.0, 1.0))
        self.assertEqual(cal['conflict_tol'], oscpower.CONFLICT_TOL)
        x = oscpower.from_scan(SCAN_LO, SCAN_HI, 1.0, 0.5, 15, cal=cal)
        p, p_cl, p_rail = oscpower.predict(x)
        self.assertGreater(p_cl, x['p_dc_mw'])          # oscillation draws more than the DC power
        self.assertLessEqual(p, min(p_cl, p_rail) + 1e-12)
        self.assertGreater(oscpower.predict(x, 2.0)[0], p)  # power rises with the width
        plan = oscpower.plan(x, p_target_mw=2.0, p_cap_mw=2.2)
        self.assertEqual(plan['cal'], cal)

    def test_project_without_calibration_has_no_model(self):
        with mock.patch.object(autosize, '_recipe', return_value={'osc_power': {'y_rail': 0.5}}):
            self.assertEqual(autosize._osc_model({'family': 'x', 'variant': 'y', 'pdk': 'demo_a'}), (None, None))
            self.assertTrue(autosize._osc_model_hint({'family': 'x', 'variant': 'y', 'pdk': 'demo_a'}))


class TailCalibration(unittest.TestCase):
    VIEW = {'h1': {0: 2.4, 8: 3.2, 15: 2.6}, 'p_center_mw': 2.0, 'power_code': 8, 'codes': [0, 8, 15]}

    def _cal(self, binding):
        with mock.patch('vco_studio.kernel.generator.resolve_project', return_value={'binding': binding}):
            return tail_r_binary._tail_calibration({'family': 'none', 'variant': 'x'})

    def test_uncalibrated_plans_no_wider_realization(self):
        cal = self._cal({})
        self.assertFalse(cal['calibrated'])
        self.assertEqual(cal['xs'], (1.0,))
        self.assertEqual(cal['exp_array'], tail_r_binary.TAIL_EXP_GENERIC)
        self.assertEqual(cal['p_frac'], tail_r_binary.TAIL_P_FRAC)
        plan = tail_r_binary._tail_plan(self.VIEW, 2.0, 2.575, 3.0, xs=cal['xs'], exp_width=cal['exp_width'],
                                   exp_array=cal['exp_array'])
        self.assertEqual(plan['x'], 1.0)
        self.assertEqual(plan['pred'], plan['base'])     # nothing to win at x = 1 within the power

    def test_synthetic_calibration_opens_the_grid(self):
        cal = self._cal({'calibration': {'tail_stage': {'exp_width': 1.0, 'exp_array': 0.5, 'x_max': 1.2,
                                                         'p_frac': 0.9}}})
        self.assertTrue(cal['calibrated'])
        self.assertEqual(cal['xs'], (1.0, 1.05, 1.1, 1.15, 1.2))
        self.assertEqual(cal['p_frac'], 0.9)
        plan = tail_r_binary._tail_plan(self.VIEW, 2.0, 2.575, 2.8, xs=cal['xs'], exp_width=cal['exp_width'],
                                   exp_array=cal['exp_array'])
        self.assertGreater(plan['x'], 1.0)
        self.assertGreaterEqual(plan["pred"], 2.8)

    def test_tail_stack_uses_resistors_only_at_every_condition(self):
        cfg = {'style': 'binary', 'r_lsb_ohm': 8, 'r_lsb_ohm_p': 10, 'sides': ['n', 'p'],
               'ron_frac': 0.8, 'ron_eff': {'TT': 0.5, 'H1': 0.25}}
        for cond in ('TT', 'H1'):
            self.assertEqual([tailres.stack_r(cfg, code, cond) for code in range(8)],
                             [18 * code for code in range(8)])


if __name__ == '__main__':
    unittest.main()
