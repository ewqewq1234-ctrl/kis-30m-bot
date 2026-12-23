import unittest
from types import SimpleNamespace

from dividend_value import account


def fake_bot():
    def fail(message):
        raise ValueError(message)

    return SimpleNamespace(
        KIS_APP_KEY="",
        KIS_APP_SECRET="",
        KIS_CANO="",
        fail=fail,
        number=lambda value: int(value or 0),
        share_quantity=lambda value: int(value or 0),
        journal_orders=lambda: [],
    )


class DividendAccountTests(unittest.TestCase):
    def test_missing_credentials_names_are_reported_without_values(self):
        bot = fake_bot()
        self.assertEqual(
            account.missing_credentials(bot),
            ["KIS_APP_KEY", "KIS_APP_SECRET", "KIS_CANO"],
        )

    def test_journal_ownership_requires_exact_holding_quantity(self):
        bot = fake_bot()
        bot.journal_orders = lambda: [{
            "strategy": "DIVIDEND", "code": "000001", "side": "BUY",
            "confirmed_fill_qty": 3,
        }]
        self.assertEqual(
            account.verify_journal_ownership(bot, {"000001": {"qty": 3}}),
            {"000001": {"strategy": "DIVIDEND", "qty": 3}},
        )
        with self.assertRaisesRegex(ValueError, "소유 수량"):
            account.verify_journal_ownership(bot, {"000001": {"qty": 2}})

    def test_conflicting_strategy_ownership_fails_closed(self):
        bot = fake_bot()
        bot.journal_orders = lambda: [
            {"strategy": "BAA", "code": "000001", "side": "BUY", "confirmed_fill_qty": 2},
            {"strategy": "DIVIDEND", "code": "000001", "side": "BUY", "confirmed_fill_qty": 1},
        ]
        with self.assertRaisesRegex(ValueError, "전략 소유"):
            account.verify_journal_ownership(bot, {"000001": {"qty": 3}})

    def test_closed_historical_other_strategy_position_is_not_current_commitment(self):
        bot = fake_bot()
        bot.journal_orders = lambda: [
            {"strategy": "SWING", "code": "000001", "side": "BUY", "confirmed_fill_qty": 2},
            {"strategy": "SWING", "code": "000001", "side": "SELL", "confirmed_fill_qty": 2},
        ]
        self.assertEqual(account.verify_journal_ownership(bot, {}), {})

    def test_open_other_strategy_position_blocks_sizing(self):
        bot = fake_bot()
        bot.journal_orders = lambda: [
            {"strategy": "SWING", "code": "000001", "side": "BUY", "confirmed_fill_qty": 2},
        ]
        with self.assertRaisesRegex(ValueError, "미지원 전략"):
            account.verify_journal_ownership(bot, {"000001": {"qty": 2}})

    def test_account_snapshot_flags_inconsistent_holding_valuation(self):
        bot = fake_bot()
        bot.get_account_balance = lambda token, include_details: (
            {"000001": {"qty": 2}}, 1000, 5000, {"nass_amt": "6000"}
        )
        bot.get_current_price = lambda token, code: 2000
        bot.get_order_records = lambda token: []
        bot.now_kst = lambda: SimpleNamespace(isoformat=lambda: "2026-12-24T09:10:00+09:00")
        bot.journal_orders = lambda: [{
            "strategy": "DIVIDEND", "code": "000001", "side": "BUY",
            "confirmed_fill_qty": 2,
        }]
        result = account.verify_account(bot, "token")
        self.assertEqual(result["status"], "INVALID")
        self.assertIn("does not reconcile", result["verification_issues"][0])

    def test_open_orders_are_separated_by_side(self):
        bot = fake_bot()
        rows = [
            {"ord_qty": "5", "tot_ccld_qty": "1", "cncl_cfrm_qty": "0",
             "sll_buy_dvsn_cd": "02", "pdno": "000001", "odno": "123"},
            {"ord_qty": "2", "tot_ccld_qty": "0", "cncl_cfrm_qty": "0",
             "sll_buy_dvsn_cd": "01", "pdno": "000002", "odno": "456"},
        ]
        result = account.classify_orders(bot, rows)
        self.assertEqual([row["side"] for row in result], ["BUY", "SELL"])
        self.assertEqual([row["remaining_qty"] for row in result], [4, 2])

    def test_unrecognized_order_side_blocks_verification(self):
        bot = fake_bot()
        with self.assertRaisesRegex(ValueError, "구분을 검증"):
            account.classify_orders(bot, [{
                "ord_qty": "1", "tot_ccld_qty": "0", "cncl_cfrm_qty": "0",
                "sll_buy_dvsn_cd": "00",
            }])

    def test_dedicated_live_opt_in_is_independent_of_global_flag(self):
        self.assertTrue(account.dedicated_live_authorized({
            "DIVIDEND_LIVE_ORDERS": "YES", "DRY_RUN": "N", "KIS_ENV": "real",
            "ENABLE_LIVE_ORDERS": "NO",
        }))
        self.assertFalse(account.dedicated_live_authorized({
            "DRY_RUN": "N", "KIS_ENV": "real", "ENABLE_LIVE_ORDERS": "YES",
        }))


if __name__ == "__main__":
    unittest.main()
