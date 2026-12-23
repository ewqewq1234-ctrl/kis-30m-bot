"""Dividend-only account verification and explicitly gated live BUY execution.

Run with ``python -m dividend_value.execute --account-only`` for read-only
verification. Live execution requires ``DIVIDEND_LIVE_ORDERS=YES``,
``DRY_RUN=N``, and ``KIS_ENV=real``; global live-order enablement is untouched.
"""
import argparse
import csv
import os
import sys
from pathlib import Path

from . import account
from .allocation import calculate_purchase_budget, execution_limits
from .rules import DEFAULT_CONFIG


def _entry_window(now):
    return (
        now.weekday() in (1, 2, 3, 4)
        and "09:10:00" <= now.strftime("%H:%M:%S") <= "15:00:00"
    )


def _research_allowlist(bot, snapshot):
    ranking_path = Path(__file__).resolve().parents[1] / "reports" / "dividend-final-review" / "candidate_ranking.csv"
    try:
        with ranking_path.open(newline="", encoding="utf-8") as stream:
            rows = list(csv.DictReader(stream))
    except OSError:
        bot.fail("DIVIDEND 연구 순위 파일을 찾을 수 없습니다")
    codes = [row.get("code") for row in rows]
    dates = {row.get("data_as_of") for row in rows}
    if (len(rows) != 49 or len(set(codes)) != 49
            or dates != {snapshot.get("as_of")}):
        bot.fail("DIVIDEND 연구 순위와 현재 신호의 기준일/후보수가 일치하지 않습니다")
    return [row["code"] for row in rows if row.get("classification") == "INVESTABLE"]


def _write_csv(path, rows, fields):
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def _write_verified_reports(bot, snapshot, allocation=None, planned=None, reason=""):
    report_dir = Path(__file__).resolve().parents[1] / "reports" / "dividend-final-review"
    report_dir.mkdir(parents=True, exist_ok=True)
    planned = planned or []
    holdings_rows = [
        f"- `{code}`: {holding['qty']} shares, KRW "
        f"{snapshot['holding_market_values'][code]:,.0f}, strategy {holding['strategy']}"
        for code, holding in sorted(snapshot["holdings"].items())
    ]
    order_rows = [
        f"- {order['side']} `{order['code']}`: {order['remaining_qty']} remaining, "
        f"{order['status']}"
        for order in snapshot["open_orders"]
    ]
    account_lines = [
        "# Account snapshot", "",
        f"**Status: {snapshot['status']}** (verified at {snapshot['verified_at']}).",
        f"- Account NAV: KRW {snapshot['nav']:,.0f}",
        f"- Available cash: KRW {snapshot['available_cash']:,.0f}",
        f"- Stock evaluation: KRW {snapshot['stock_evaluation']:,.0f}",
        "- Aggregate orderable cash: unavailable; KIS no-loan buyable quantity is queried per symbol/limit immediately before each order.",
        "- Account number and credential values intentionally omitted.",
        "", "## Holdings", *(holdings_rows or ["- None."]),
        "", "## Outstanding orders", *(order_rows or ["- None at verification time."]),
    ]
    if snapshot.get("verification_issues"):
        account_lines.extend([
            "", "## Verification issues",
            *[f"- {issue}" for issue in snapshot["verification_issues"]],
        ])
    (report_dir / "account_snapshot.md").write_text("\n".join(account_lines) + "\n", encoding="utf-8")

    if allocation is not None:
        limits = execution_limits(DEFAULT_CONFIG)
        alloc_row = {
            "status": "PRE_ORDERABILITY_BUDGET_CEILING",
            "account_nav_krw": snapshot["nav"],
            "dividend_allocation_ratio": bot.DIVIDEND_VALUE_TARGET_RATIO,
            "dividend_strategy_target_nav_krw": allocation["dividend_strategy_nav"],
            "dividend_holdings_and_orders_krw": (
                allocation["dividend_holdings"] + allocation["dividend_open_orders"]
            ),
            "configured_cash_reserve_ratio": limits["min_cash_weight"],
            "minimum_cash_reserve_krw": allocation["minimum_cash_reserve"],
            "other_strategy_cash_commitments_krw": allocation["other_strategy_cash_commitment"],
            "remaining_purchase_budget_krw": allocation["purchase_budget"],
            "reason": reason,
        }
    else:
        alloc_row = {
            "status": "NOT_CALCULATED",
            "reason": reason or "Open orders prevent verified commitment calculation.",
        }
    _write_csv(report_dir / "allocation_calculation.csv", [alloc_row], [
        "status", "account_nav_krw", "dividend_allocation_ratio",
        "dividend_strategy_target_nav_krw", "dividend_holdings_and_orders_krw",
        "configured_cash_reserve_ratio", "minimum_cash_reserve_krw",
        "other_strategy_cash_commitments_krw", "remaining_purchase_budget_krw", "reason",
    ])
    _write_csv(report_dir / "actual_order_plan.csv", planned, [
        "code", "side", "order_type", "limit_price_krw", "quantity",
        "planned_amount_krw", "status", "reason",
    ])
    results = [row for row in planned if row.get("order_number") or row.get("status") in {
        "ACCEPTED", "PARTIAL", "FILLED", "REJECTED", "UNCERTAIN", "UNKNOWN",
    }]
    results = [dict(row, requested_quantity=row.get("quantity", "")) for row in results]
    _write_csv(report_dir / "actual_order_results.csv", results, [
        "code", "status", "order_number", "requested_quantity", "filled_quantity",
        "average_fill_price_krw", "broker_buyable_qty",
        "broker_buyable_amount_krw", "reason",
    ])
    sleeve_nav = snapshot["nav"] * bot.DIVIDEND_VALUE_TARGET_RATIO
    portfolio_rows = [
        {
            "code": code,
            "classification": "EXISTING",
            "score": "",
            "target_weight_of_strategy_nav": (
                snapshot["holding_market_values"][code] / sleeve_nav if sleeve_nav else ""
            ),
            "target_amount_krw": snapshot["holding_market_values"][code],
            "existing_position_value_krw": snapshot["holding_market_values"][code],
            "new_order_value_krw": 0,
            "reason": "Verified existing dividend strategy position.",
        }
        for code, holding in sorted(snapshot["holdings"].items())
        if holding["strategy"] == "DIVIDEND"
    ] + [
        {
            "code": row.get("code"),
            "classification": "INVESTABLE",
            "score": "",
            "target_weight_of_strategy_nav": (
                float(row.get("planned_amount_krw") or 0) / sleeve_nav if sleeve_nav else ""
            ),
            "target_amount_krw": row.get("planned_amount_krw", ""),
            "existing_position_value_krw": "",
            "new_order_value_krw": row.get("planned_amount_krw", ""),
            "reason": row.get("reason", ""),
        }
        for row in planned if row.get("quantity")
    ]
    _write_csv(report_dir / "final_portfolio.csv", portfolio_rows, [
        "code", "classification", "score", "target_weight_of_strategy_nav",
        "target_amount_krw", "existing_position_value_krw", "new_order_value_krw", "reason",
    ])
    (report_dir / "risk_audit.md").write_text(
        "# Risk audit\n\n"
        f"- Account NAV and cash were verified at {snapshot['verified_at']}.\n"
        f"- Configured dividend allocation: {bot.DIVIDEND_VALUE_TARGET_RATIO:.2%} of account NAV.\n"
        f"- Minimum reserve: {execution_limits(DEFAULT_CONFIG)['min_cash_weight']:.2%} of dividend strategy NAV.\n"
        "- Every reported holding was reconciled to exactly one BAA or DIVIDEND journal position.\n"
        "- Aggregate orderable cash is not represented as a scalar; each BUY is checked against KIS per-symbol no-loan buyable quantity immediately before submission.\n"
        f"- Outstanding orders: {len(snapshot['open_orders'])}.\n"
        f"- Unresolved execution note: {reason or 'none'}.\n",
        encoding="utf-8",
    )
    (report_dir / "final_investment_report.md").write_text(
        "# Final investment report\n\n"
        f"{snapshot['status']} account snapshot: NAV KRW {snapshot['nav']:,.0f}; available cash KRW "
        f"{snapshot['available_cash']:,.0f}. Strategy-owned holdings and current open orders "
        "are listed in account_snapshot.md. Aggregate orderable cash is unavailable; each "
        "submitted order is checked per symbol by KIS. Candidate analysis/ranking is in the corresponding CSVs. "
        f"Execution note: {reason or 'No unresolved issue recorded.'}\n",
        encoding="utf-8",
    )
    order_count = len(results)
    status_counts = {
        status: sum(row.get("status") == status for row in results)
        for status in ("ACCEPTED", "PARTIAL", "FILLED", "REJECTED", "UNCERTAIN", "UNKNOWN")
    }
    (report_dir / "execution_summary.md").write_text(
        "# Execution summary\n\n"
        f"- Account: {snapshot['status']}; aggregate orderable cash not available; sensitive identifiers omitted.\n"
        f"- Orders planned in this invocation: {len(planned)}.\n"
        f"- Orders with broker responses: {order_count} "
        f"(accepted {status_counts['ACCEPTED']}, partial {status_counts['PARTIAL']}, "
        f"filled {status_counts['FILLED']}, rejected {status_counts['REJECTED']}, "
        f"uncertain {status_counts['UNCERTAIN'] + status_counts['UNKNOWN']}).\n"
        f"- Orders not submitted or unresolved: {sum(row.get('status') in {'NOT_SUBMITTED', 'UNCERTAIN', 'UNKNOWN'} for row in planned)}.\n"
        f"- Execution note: {reason or 'none'}\n",
        encoding="utf-8",
    )


def _write_unavailable_reports(error_type):
    report_dir = Path(__file__).resolve().parents[1] / "reports" / "dividend-final-review"
    report_dir.mkdir(parents=True, exist_ok=True)
    reason = f"Read-only KIS verification did not complete ({error_type}); no account data was used."
    (report_dir / "account_snapshot.md").write_text(
        "# Account snapshot\n\n"
        "**Status: UNAVAILABLE.** No verified account snapshot is available.\n\n"
        f"{reason} Account identifiers and credential values are omitted.\n",
        encoding="utf-8",
    )
    _write_csv(report_dir / "allocation_calculation.csv", [{
        "status": "NOT_CALCULATED",
        "reason": "Account NAV and cash were not verified.",
    }], [
        "status", "account_nav_krw", "dividend_allocation_ratio",
        "dividend_strategy_target_nav_krw", "dividend_holdings_and_orders_krw",
        "configured_cash_reserve_ratio", "minimum_cash_reserve_krw",
        "other_strategy_cash_commitments_krw", "remaining_purchase_budget_krw", "reason",
    ])
    _write_csv(report_dir / "final_portfolio.csv", [], [
        "code", "classification", "score", "target_weight_of_strategy_nav",
        "target_amount_krw", "existing_position_value_krw", "new_order_value_krw", "reason",
    ])
    _write_csv(report_dir / "actual_order_plan.csv", [], [
        "code", "side", "order_type", "limit_price_krw", "quantity",
        "planned_amount_krw", "status", "reason",
    ])
    _write_csv(report_dir / "actual_order_results.csv", [{
        "code": "", "status": "NOT_SUBMITTED", "order_number": "",
        "requested_quantity": "", "filled_quantity": "",
        "average_fill_price_krw": "", "broker_buyable_qty": "",
        "broker_buyable_amount_krw": "", "reason": reason,
    }], [
        "code", "status", "order_number", "requested_quantity", "filled_quantity",
        "average_fill_price_krw", "broker_buyable_qty",
        "broker_buyable_amount_krw", "reason",
    ])
    (report_dir / "risk_audit.md").write_text(
        "# Risk audit\n\n"
        "- Account status: UNAVAILABLE; no investment sizing or order submission.\n"
        "- Screening results and ranking files were not changed.\n"
        f"- Verification issue: {reason}\n",
        encoding="utf-8",
    )
    (report_dir / "final_investment_report.md").write_text(
        "# Final investment report\n\n"
        "Portfolio finalization is blocked because the current KIS account snapshot is unavailable. "
        "The existing candidate analysis and ranking were left unchanged. No order was submitted.\n\n"
        f"{reason}\n",
        encoding="utf-8",
    )
    (report_dir / "execution_summary.md").write_text(
        "# Execution summary\n\n"
        "- Account: UNAVAILABLE.\n"
        "- Strategy allocation and portfolio: not calculated.\n"
        "- Orders planned: 0. Orders submitted: 0. Orders accepted: 0. Orders filled: 0.\n"
        "- Status: NOT_SUBMITTED; account verification failed before sizing.\n"
        f"- Reason: {reason}\n",
        encoding="utf-8",
    )


def _journal_execution_records(bot, initial_order_ids):
    result = []
    for order in bot.journal_orders():
        if order.get("id") in initial_order_ids:
            continue
        if order.get("strategy") != "DIVIDEND" or order.get("side") != "BUY":
            continue
        filled = bot.share_quantity(order.get("confirmed_fill_qty", 0))
        amount = float(order.get("confirmed_fill_amt") or 0)
        result.append({
            "code": order.get("code", ""),
            "side": "BUY",
            "order_type": "LIMIT",
            "limit_price_krw": order.get("limit_price", ""),
            "quantity": order.get("requested_qty", ""),
            "planned_amount_krw": (
                bot.share_quantity(order.get("requested_qty", 0))
                * float(order.get("limit_price") or 0)
            ),
            "status": order.get("status", "UNKNOWN"),
            "order_number": order.get("odno") or "",
            "filled_quantity": filled,
            "average_fill_price_krw": amount / filled if filled else "",
            "broker_buyable_qty": order.get("broker_buyable_qty", ""),
            "broker_buyable_amount_krw": order.get("broker_buyable_amount", ""),
            "reason": "",
        })
    return result


def run(*, account_only=False):
    missing = [name for name in ("KIS_APP_KEY", "KIS_APP_SECRET", "KIS_CANO")
               if not os.environ.get(name)]
    if missing:
        print("ACCOUNT_UNAVAILABLE: missing " + ", ".join(missing))
        return 2
    if not account_only and not account.dedicated_live_authorized(os.environ):
        print("LIVE_BLOCKED: dedicated live opt-in and DRY_RUN=N are required")
        return 2
    try:
        import bot_once as bot
    except ModuleNotFoundError as exc:
        if exc.name == "fcntl":
            print("ACCOUNT_UNAVAILABLE: bot runtime requires its Linux fcntl lock implementation")
            return 2
        raise
    from . import trading

    missing = account.missing_credentials(bot)
    if missing:
        print("ACCOUNT_UNAVAILABLE: missing " + ", ".join(missing))
        return 2
    if (bot.KIS_ENV != "real"
            or bot.KIS_URL != "https://openapi.koreainvestment.com:9443"):
        print("ACCOUNT_UNAVAILABLE: KIS REAL endpoint validation failed")
        return 2
    if len(bot.KIS_CANO) != 8 or not bot.KIS_CANO.isascii() or not bot.KIS_CANO.isdigit():
        print("ACCOUNT_UNAVAILABLE: KIS_CANO format validation failed")
        return 2
    now = bot.now_kst()
    if not account_only and not _entry_window(now):
        print("PRE_MARKET_DEFERRED: outside Tuesday-Friday 09:10-15:00 KST entry window")
        return 0

    if not account_only:
        snapshot = None
        allocation = None
        planned = []
        initial_order_ids = set()
        try:
            import fcntl
        except (ImportError, OSError):
            print("LIVE_BLOCKED: the bot account lock requires Linux fcntl")
            return 2
        lock_file = bot.LOCK_FILE.open("a+")
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            lock_file.close()
            print("LIVE_BLOCKED: another account workflow holds the trading lock")
            return 2
    else:
        lock_file = None

    snapshot = None
    allocation = None
    planned = []
    initial_order_ids = set()
    try:
        token = bot.get_access_token()
        if not account_only:
            if not bot.is_market_open_date(token, now.date()):
                print("MARKET_CLOSED: KRX reports no session today")
                return 0
            if not _entry_window(bot.now_kst()):
                print("PRE_MARKET_DEFERRED: entry window closed before account verification")
                return 0

        snapshot = account.verify_account(bot, token)
        if account_only:
            _write_verified_reports(
                bot, snapshot, reason="Read-only verification; orderability remains per-order."
            )
            if snapshot["status"] == "INVALID":
                print("ACCOUNT_INVALID: account balance values did not reconcile")
                return 1
            if snapshot["status"] != "VERIFIED":
                print(
                    f"ACCOUNT_PARTIALLY_VERIFIED: {snapshot['status']}; "
                    "aggregate orderable cash is unavailable."
                )
                return 2
            print(
                f"ACCOUNT_VERIFIED: {snapshot['status']}; "
                "NAV/cash/holdings/orders validated; "
                f"holdings={len(snapshot['holdings'])}; "
                f"open_orders={len(snapshot['open_orders'])}; "
                "orderable cash is rechecked per candidate immediately before order."
            )
            return 0
        if snapshot["status"] != "VERIFIED":
            reason = (
                "Account snapshot is " + snapshot["status"] + "; "
                + " ".join(snapshot.get("verification_issues", []))
            )
            _write_verified_reports(bot, snapshot, reason=reason)
            print("LIVE_BLOCKED: account snapshot is incomplete or inconsistent")
            return 2
        if snapshot["open_orders"]:
            _write_verified_reports(
                bot, snapshot, reason="Outstanding BUY/SELL orders require reconciliation."
            )
            print("LIVE_BLOCKED: outstanding BUY/SELL orders require reconciliation")
            return 2

        bot.assert_no_pending(token)
        # This path calls only dividend entries; it never invokes bot.main,
        # BAA, historical exits, or another strategy.
        signal_snapshot = bot.load_json(bot.BASE_DIR / "dividend_signals.json", {})
        eligible_codes = _research_allowlist(bot, signal_snapshot)
        div_value = sum(
            snapshot["holding_market_values"][code]
            for code, holding in snapshot["holdings"].items()
            if holding["strategy"] == "DIVIDEND"
        )
        other_value = sum(
            snapshot["holding_market_values"][code]
            for code, holding in snapshot["holdings"].items()
            if holding["strategy"] != "DIVIDEND"
        )
        allocation = calculate_purchase_budget(
            snapshot["nav"], snapshot["available_cash"],
            bot.DIVIDEND_VALUE_TARGET_RATIO,
            dividend_holdings=div_value,
            other_strategy_holdings=other_value,
            config=DEFAULT_CONFIG,
        )
        initial_order_ids = {order.get("id") for order in bot.journal_orders()}
        trading.entries(
            bot, token,
            {code: {"qty": value["qty"]} for code, value in snapshot["holdings"].items()},
            snapshot["available_cash"], snapshot["nav"],
            eligible_codes=eligible_codes,
            execution_records=planned,
        )
        journal_records = _journal_execution_records(bot, initial_order_ids)
        by_code = {row.get("code"): row for row in planned}
        by_code.update({row.get("code"): row for row in journal_records})
        planned = list(by_code.values())
        _write_verified_reports(bot, snapshot, allocation, planned)
        print("DIVIDEND_ONLY_COMPLETE: only ranked dividend BUY entry checks were run")
        return 0
    except (bot.TradeSafetyError, ValueError, OSError) as exc:
        # The bot's exception text is designed to suppress account identifiers/tokens.
        if snapshot is not None:
            journal_records = _journal_execution_records(bot, initial_order_ids)
            by_code = {row.get("code"): row for row in planned}
            by_code.update({row.get("code"): row for row in journal_records})
            _write_verified_reports(bot, snapshot, allocation, list(by_code.values()), str(exc))
        elif account_only:
            _write_unavailable_reports(type(exc).__name__)
            print(f"ACCOUNT_UNAVAILABLE: read-only verification failed ({type(exc).__name__})")
        else:
            print(f"DIVIDEND_ONLY_STOPPED: {exc}")
        return 1
    finally:
        if lock_file is not None:
            lock_file.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--account-only", action="store_true")
    mode.add_argument("--live", action="store_true")
    args = parser.parse_args(argv)
    return run(account_only=args.account_only)


if __name__ == "__main__":
    sys.exit(main())
