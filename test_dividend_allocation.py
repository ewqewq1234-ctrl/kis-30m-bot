import copy
import unittest

from dividend_value.allocation import calculate_purchase_budget, execution_limits
from dividend_value.rules import DEFAULT_CONFIG


class DividendAllocationTests(unittest.TestCase):
    def test_cash_reserve_is_configured_fraction_of_strategy_nav(self):
        baseline = calculate_purchase_budget(
            1_000_000, 1_000_000, 0.4,
            other_strategy_holdings=600_000,
        )
        changed = copy.deepcopy(DEFAULT_CONFIG)
        changed["future_execution"]["min_cash_weight"] = 0.2
        larger_reserve = calculate_purchase_budget(
            1_000_000, 1_000_000, 0.4,
            other_strategy_holdings=600_000,
            config=changed,
        )
        self.assertEqual(baseline["minimum_cash_reserve"], 40_000)
        self.assertEqual(baseline["purchase_budget"], 360_000)
        self.assertEqual(larger_reserve["purchase_budget"], 320_000)

    def test_other_strategy_cash_and_open_orders_are_reserved(self):
        budget = calculate_purchase_budget(
            1_000_000, 1_000_000, 0.4,
            dividend_holdings=50_000,
            other_strategy_holdings=500_000,
            dividend_open_orders=100_000,
            other_open_orders=50_000,
        )
        self.assertEqual(budget["other_strategy_cash_commitment"], 50_000)
        self.assertEqual(budget["remaining_dividend_capacity"], 210_000)
        self.assertEqual(budget["purchase_budget"], 210_000)

    def test_strategy_overallocation_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "other strategy commitments"):
            calculate_purchase_budget(
                1_000_000, 1_000_000, 0.4,
                other_strategy_holdings=600_001,
            )

    def test_execution_limits_are_read_from_configuration(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["future_execution"].update(
            initial_weight_of_strategy_nav=0.02,
            max_company_weight=0.05,
            max_sector_weight=0.15,
            min_cash_weight=0.12,
            max_order_to_daily_turnover=0.005,
        )
        self.assertEqual(execution_limits(config), {
            "initial_weight_of_strategy_nav": 0.02,
            "max_company_weight": 0.05,
            "max_sector_weight": 0.15,
            "min_cash_weight": 0.12,
            "max_order_to_daily_turnover": 0.005,
        })

    def test_invalid_risk_limits_are_rejected(self):
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["future_execution"]["max_company_weight"] = 1.01
        with self.assertRaisesRegex(ValueError, "max_company_weight"):
            execution_limits(config)


if __name__ == "__main__":
    unittest.main()
