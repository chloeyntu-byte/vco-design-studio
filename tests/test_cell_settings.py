"""The cell settings of `autodesign run --set` (vco_studio/autodesign/cellsettings.py): keys and values are checked."""
import fixture_env  # noqa: F401
import unittest

from vco_studio.autodesign import cellsettings, flowopts, multistart, pvtdesign, steps


class Settings(unittest.TestCase):
    def test_what_is_taken(self):
        self.assertEqual(steps.cell_settings(['cell.bank_style=scaled', 'cell.capacitor=mom', 'cell.pvt=off', 'cell.gain_budget=12',
                                              'cell.bank_style={"main": "scaled", "aux": "replicate"}', 'cell.f_tol=0.1']),
                         {'bank_style': {'main': 'scaled', 'aux': 'replicate'}, 'capacitor': 'mom', 'pvt': False, 'gain_budget': 12, 'f_tol': 0.1})

    def test_what_is_refused(self):
        for item, message in (('cell.bankstyle=scaled', r'not a cell setting \(settings: .*bank_style'), ('cell.bank_style=scale', 'replicate . replicate_mcap . scaled'),
                              ('cell.capacitor=poly', 'mom . mim'), ('cell.capacitor={"arrays": "mom"}', 'unknown groups'), ('cell.pvt=maybe', 'true or false'),
                              ('cell.gain_budget=1.5', 'whole number'), ('cell.f_tol=wide', 'a number'), ('cell.f0_hz=1e10', 'not a cell setting'),
                              ('cell.h1_no_osc_gain=peak', 'resonance . z21_peak')):
            with self.subTest(item), self.assertRaisesRegex(steps.StepRefused, message):
                steps.cell_settings([item])

    def test_every_default_is_a_value_its_setting_takes(self):
        for table in (flowopts.DEFAULTS, multistart.DEFAULTS, pvtdesign.DEFAULTS):
            for key, value in table.items():
                self.assertEqual(cellsettings.check(key, value), value)


if __name__ == '__main__':
    unittest.main()
