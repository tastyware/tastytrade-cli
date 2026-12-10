import math
import unittest
from datetime import date, timedelta

from ttcli.gamma import GammaOption, exposure_by_strike, gamma_profile


class GammaTests(unittest.TestCase):
    def setUp(self):
        self.today = date(2026, 1, 2)
        self.call = GammaOption(
            100, self.today + timedelta(days=30), 0.02, 0.2, 10, 100, True
        )
        self.put = GammaOption(
            100, self.today + timedelta(days=30), 0.03, 0.2, 5, 100, False
        )

    def test_exposure_uses_contract_multiplier_and_one_percent_move(self):
        calls, puts = exposure_by_strike([self.call, self.put], 100)[100]
        self.assertAlmostEqual(calls, 2000)
        self.assertAlmostEqual(puts, -1500)

    def test_profile_sign_and_scaling(self):
        call = gamma_profile([self.call], [100], self.today, 0.05)[0]
        put = gamma_profile([self.put], [100], self.today, 0.05)[0]
        self.assertGreater(call, 0)
        self.assertAlmostEqual(put, -call / 2)

    def test_zero_dte_is_finite(self):
        option = GammaOption(100, self.today, 0.02, 0.2, 10, 100, True)
        value = gamma_profile([option], [100], self.today, 0.05)[0]
        self.assertTrue(math.isfinite(value))
        self.assertGreater(value, 0)

    def test_empty_and_invalid_inputs(self):
        option = GammaOption(100, self.today, 0.02, 0, 10, 100, True)
        self.assertEqual(gamma_profile([option], [100], self.today, 0.05), [0])
        self.assertEqual(exposure_by_strike([], 100), {})


if __name__ == "__main__":
    unittest.main()
