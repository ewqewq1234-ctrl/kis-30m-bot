import os
import sys
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from dividend_value import account, execute, trading


class DividendExecutionTests(unittest.TestCase):
    def test_live_runner_invokes_dividend_entries_without_general_main(self):
        lock_file = SimpleNamespace(
            close=Mock(),
            fileno=Mock(return_value=10),
        )
        bot = SimpleNamespace(
            KIS_APP_KEY="test-key",
            KIS_APP_SECRET="test-secret",
            KIS_CANO="12345678",
            KIS_ENV="real",
            KIS_URL="https://openapi.koreainvestment.com:9443",
            LOCK_FILE=SimpleNamespace(open=Mock(return_value=lock_file)),
            BASE_DIR=Path("unused"),
            DIVIDEND_VALUE_TARGET_RATIO=0.4,
            TradeSafetyError=RuntimeError,
            assert_no_pending=Mock(),
            get_access_token=Mock(return_value="test-token"),
            is_market_open_date=Mock(return_value=True),
            journal_orders=Mock(return_value=[]),
            load_json=Mock(return_value={"as_of": "2026-12-22", "candidates": []}),
            main=Mock(),
            now_kst=Mock(return_value=datetime(
                2026, 12, 24, 9, 12, tzinfo=ZoneInfo("Asia/Seoul")
            )),
        )
        snapshot = {
            "status": "VERIFIED",
            "verification_issues": [],
            "verified_at": "2026-12-24T09:12:00+09:00",
            "nav": 1_000_000,
            "available_cash": 1_000_000,
            "stock_evaluation": 0,
            "holdings": {},
            "holding_market_values": {},
            "open_orders": [],
        }
        fcntl = SimpleNamespace(LOCK_EX=2, LOCK_NB=4, flock=Mock())
        live_environment = {
            "KIS_APP_KEY": "test-key",
            "KIS_APP_SECRET": "test-secret",
            "KIS_CANO": "12345678",
            "KIS_ENV": "real",
            "DIVIDEND_LIVE_ORDERS": "YES",
            "DRY_RUN": "N",
        }
        with (
            patch.dict(os.environ, live_environment, clear=True),
            patch.dict(sys.modules, {"bot_once": bot, "fcntl": fcntl}),
            patch.object(account, "verify_account", return_value=snapshot),
            patch.object(execute, "_research_allowlist", return_value=[]),
            patch.object(execute, "_write_verified_reports"),
            patch.object(execute, "_journal_execution_records", return_value=[]),
            patch.object(trading, "entries") as dividend_entries,
        ):
            result = execute.run()

        self.assertEqual(result, 0)
        dividend_entries.assert_called_once()
        bot.main.assert_not_called()
        bot.get_access_token.assert_called_once_with()
        lock_file.close.assert_called_once_with()

    def test_live_runner_blocks_partial_account_snapshot(self):
        lock_file = SimpleNamespace(close=Mock(), fileno=Mock(return_value=10))
        bot = SimpleNamespace(
            KIS_APP_KEY="test-key",
            KIS_APP_SECRET="test-secret",
            KIS_CANO="12345678",
            KIS_ENV="real",
            KIS_URL="https://openapi.koreainvestment.com:9443",
            LOCK_FILE=SimpleNamespace(open=Mock(return_value=lock_file)),
            TradeSafetyError=RuntimeError,
            get_access_token=Mock(return_value="test-token"),
            is_market_open_date=Mock(return_value=True),
            now_kst=Mock(return_value=datetime(
                2026, 12, 24, 9, 12, tzinfo=ZoneInfo("Asia/Seoul")
            )),
            main=Mock(),
        )
        snapshot = {
            "status": "PARTIAL_ORDERABILITY_NOT_AGGREGATED",
            "verification_issues": [],
            "verified_at": "2026-12-24T09:12:00+09:00",
            "nav": 1_000_000,
            "available_cash": 1_000_000,
            "stock_evaluation": 0,
            "holdings": {},
            "holding_market_values": {},
            "open_orders": [],
        }
        fcntl = SimpleNamespace(LOCK_EX=2, LOCK_NB=4, flock=Mock())
        live_environment = {
            "KIS_APP_KEY": "test-key",
            "KIS_APP_SECRET": "test-secret",
            "KIS_CANO": "12345678",
            "KIS_ENV": "real",
            "DIVIDEND_LIVE_ORDERS": "YES",
            "DRY_RUN": "N",
        }
        with (
            patch.dict(os.environ, live_environment, clear=True),
            patch.dict(sys.modules, {"bot_once": bot, "fcntl": fcntl}),
            patch.object(account, "verify_account", return_value=snapshot),
            patch.object(execute, "_write_verified_reports"),
            patch.object(trading, "entries") as dividend_entries,
        ):
            result = execute.run()

        self.assertEqual(result, 2)
        dividend_entries.assert_not_called()
        bot.main.assert_not_called()
        lock_file.close.assert_called_once_with()

    def test_account_only_failure_writes_unavailable_report_without_unbound_error(self):
        bot = SimpleNamespace(
            KIS_APP_KEY="test-key",
            KIS_APP_SECRET="test-secret",
            KIS_CANO="12345678",
            KIS_ENV="real",
            KIS_URL="https://openapi.koreainvestment.com:9443",
            TradeSafetyError=RuntimeError,
            get_access_token=Mock(return_value="test-token"),
            now_kst=Mock(return_value=datetime(
                2026, 12, 24, 0, 35, tzinfo=ZoneInfo("Asia/Seoul")
            )),
        )
        account_environment = {
            "KIS_APP_KEY": "test-key",
            "KIS_APP_SECRET": "test-secret",
            "KIS_CANO": "12345678",
            "KIS_ENV": "real",
        }
        with (
            patch.dict(os.environ, account_environment, clear=True),
            patch.dict(sys.modules, {"bot_once": bot}),
            patch.object(account, "verify_account", side_effect=RuntimeError("timeout")),
            patch.object(execute, "_write_unavailable_reports") as write_unavailable,
        ):
            result = execute.run(account_only=True)

        self.assertEqual(result, 1)
        write_unavailable.assert_called_once_with("RuntimeError")


if __name__ == "__main__":
    unittest.main()
