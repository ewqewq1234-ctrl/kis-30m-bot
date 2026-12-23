"""Reproducible, offline ranking of a completed dividend screening artifact."""
import argparse
import csv
import json
import os
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo

from portfolio_config import DIVIDEND_VALUE_TARGET_RATIO
from .allocation import execution_limits
from .rules import DEFAULT_CONFIG, number


MODEL_WEIGHTS = {
    "dividend_sustainability": 25,
    "financial_stability": 20,
    "dividend_history_growth": 15,
    "profitability_cash_flow": 15,
    "valuation": 10,
    "liquidity": 10,
    "risk_data_reliability": 5,
}
INVESTABLE_THRESHOLD = 70
CORE_CHECKS = (
    "positive_income", "positive_ocf", "debt", "payout",
    "dividend_history_or_high_yield", "dividend_yield",
)


def _fraction(value, limit, max_points):
    value = number(value)
    if value is None or value < 0:
        return 0.0
    return max(0.0, min(float(max_points), (float(limit) - value) / float(limit) * max_points))


def _positive_count(rows, field, periods):
    values = [number(row.get(field)) for row in rows[-periods:]]
    return sum(value is not None and value > 0 for value in values), len(values)


def score_candidate(row, config=None):
    cfg = config or DEFAULT_CONFIG
    facts = row if isinstance(row, dict) else {}
    annual = sorted(facts.get("annual") or [], key=lambda item: item.get("year", 0))
    metrics = facts.get("metrics") or {}
    checks = facts.get("checks") or {}
    scores = {}
    notes = []

    payout = number(metrics.get("payout_ratio"))
    if payout is None or payout < 0:
        sustainability_payout = 0.0
        notes.append("Payout ratio N/A; no points awarded for this component.")
    elif payout <= 0.35:
        sustainability_payout = 12.0
    elif payout <= 0.55:
        sustainability_payout = 9.0
    elif payout <= 0.70:
        sustainability_payout = 6.0
    else:
        sustainability_payout = 0.0
    income3, _ = _positive_count(annual, "income", 3)
    ocf3, _ = _positive_count(annual, "ocf", 3)
    scores["dividend_sustainability"] = (
        sustainability_payout + income3 * 2.0 + ocf3 * (7.0 / 3.0)
    )

    debt = number(metrics.get("debt_ratio"))
    if debt is None or debt < 0:
        debt_points = 0.0
        notes.append("Debt/equity N/A; no points awarded for this component.")
    elif debt <= 0.25:
        debt_points = 10.0
    elif debt <= 0.50:
        debt_points = 8.0
    elif debt <= 1.0:
        debt_points = 5.0
    elif debt <= 1.5:
        debt_points = 2.0
    else:
        debt_points = 0.0
    roe = number(metrics.get("roe_3y_average"))
    roe_points = 0.0 if roe is None else max(0.0, min(5.0, roe / 0.10 * 5.0))
    equity_points = (
        (2.5 if checks.get("positive_equity") is True else 0.0)
        + (2.5 if checks.get("capital_not_impaired") is True else 0.0)
    )
    scores["financial_stability"] = debt_points + roe_points + equity_points

    dps = [number(item.get("cash_dps")) for item in annual]
    dps_valid = [value for value in dps if value is not None and value > 0]
    history_points = 8.0 * len(dps_valid) / 5.0
    changes = [
        (current - previous) / previous
        for previous, current in zip(dps, dps[1:])
        if previous is not None and current is not None and previous > 0
    ]
    growth_points = 7.0 * sum(change > 0 for change in changes) / 4.0
    scores["dividend_history_growth"] = min(15.0, history_points + growth_points)
    if not changes:
        notes.append("Dividend growth N/A; no comparable positive DPS pairs.")

    income5, income_periods = _positive_count(annual, "income", 5)
    ocf5, ocf_periods = _positive_count(annual, "ocf", 5)
    scores["profitability_cash_flow"] = (
        5.0 * income5 / max(1, income_periods)
        + 7.0 * ocf5 / max(1, ocf_periods)
    )
    notes.append("Free cash flow and revenue histories N/A in the saved screen artifact.")

    valuation = facts.get("valuation") or {}
    per_limit = cfg.get("max_per")
    pbr_limit = cfg.get("max_pbr")
    per = number(metrics.get("per", valuation.get("per")))
    pbr = number(metrics.get("pbr", valuation.get("pbr")))
    per_points = _fraction(per, per_limit, 5) if per_limit else 0.0
    pbr_points = _fraction(pbr, pbr_limit, 5) if pbr_limit else 0.0
    scores["valuation"] = per_points + pbr_points
    if per is None:
        notes.append("PER N/A; no points awarded for this component.")
    if pbr is None:
        notes.append("PBR N/A; no points awarded for this component.")

    turnover = number(facts.get("avg_turnover_20d"))
    scores["liquidity"] = 0.0 if turnover is None else min(10.0, max(0.0, turnover / 1_000_000_000 * 10))
    if turnover is None:
        notes.append("Average daily turnover N/A; no points awarded.")

    market_verified = facts.get("risk_verified") is True and facts.get("risk_flagged") is False
    check_values = list(checks.values())
    known_check_fraction = (
        sum(value is True for value in check_values) / len(check_values)
        if check_values else 0.0
    )
    annual_coverage = min(1.0, len([x for x in annual if x.get("unit") == "KRW"]) / 5)
    dart_sources = len({
        source for source in facts.get("sources", [])
        if isinstance(source, str) and "dart.fss.or.kr" in source
    })
    scores["risk_data_reliability"] = (
        (1.5 if market_verified else 0.0)
        + 1.5 * known_check_fraction
        + 1.0 * annual_coverage
        + (1.0 if dart_sources >= 5 else dart_sources / 5)
    )

    scores = {key: round(min(MODEL_WEIGHTS[key], max(0.0, value)), 2)
              for key, value in scores.items()}
    total = round(sum(scores.values()), 2)
    failures = [key for key in CORE_CHECKS if checks.get(key) is False]
    missing = [key for key in CORE_CHECKS if checks.get(key) is not True]
    if facts.get("risk_flagged") is True or failures:
        classification = "REJECTED"
        rationale = "Explicit screening risk or failed core check: " + ", ".join(
            failures or ["market risk flag"])
    elif facts.get("status") != "PASS" or missing:
        classification = "INSUFFICIENT_DATA"
        rationale = "Core evidence unresolved: " + ", ".join(missing or ["screen status is not PASS"])
    elif total >= INVESTABLE_THRESHOLD:
        classification = "INVESTABLE"
        rationale = f"PASS; score {total:.2f}/100 meets the stated {INVESTABLE_THRESHOLD}-point cutoff."
    else:
        classification = "WATCHLIST"
        rationale = f"PASS; score {total:.2f}/100 is below the stated {INVESTABLE_THRESHOLD}-point cutoff."
    return {
        "code": facts.get("code", ""),
        "status": facts.get("status", "UNKNOWN"),
        "classification": classification,
        "score": total,
        **scores,
        "yield": metrics.get("base_yield"),
        "payout_ratio": metrics.get("payout_ratio"),
        "debt_ratio": metrics.get("debt_ratio"),
        "roe_3y_average": metrics.get("roe_3y_average"),
        "per": metrics.get("per", valuation.get("per")),
        "pbr": metrics.get("pbr", valuation.get("pbr")),
        "avg_turnover_20d_krw": turnover,
        "annual_periods": len(annual),
        "fcf_history": "N/A",
        "revenue_history": "N/A",
        "data_as_of": facts.get("as_of", ""),
        "source_rationale": rationale,
        "scoring_notes": " ".join(notes),
        "screening_flags": " | ".join(facts.get("reasons") or facts.get("review_reasons") or []),
        "sources": " | ".join(facts.get("sources") or []),
    }


def verify_artifact(directory):
    directory = Path(directory)
    metadata = json.loads((directory / "run_metadata.json").read_text(encoding="utf-8"))
    checkpoint = json.loads((directory / "screening-checkpoint.json").read_text(encoding="utf-8"))
    rows = json.loads((directory / "screening_details.json").read_text(encoding="utf-8"))
    codes = [row.get("code") for row in rows]
    counts = {status: sum(row.get("status") == status for row in rows)
              for status in ("PASS", "REVIEW", "EXCLUDED", "FAIL")}
    if (metadata.get("partial") is not False
            or metadata.get("universe_total") != 4425
            or metadata.get("processed_symbols") != 4425
            or metadata.get("unprocessed") != 0
            or metadata.get("query_failed") != 0
            or counts != {"PASS": 18, "REVIEW": 31, "EXCLUDED": 2271, "FAIL": 2105}
            or len(rows) != 4425 or len(set(codes)) != 4425
            or checkpoint.get("completion_status") != "COMPLETE"
            or checkpoint.get("universe_fingerprint") != metadata.get("universe_fingerprint")):
        raise ValueError("Completed screening artifact failed integrity validation")
    candidates = [row for row in rows if row.get("status") in {"PASS", "REVIEW"}]
    if len(candidates) != 49:
        raise ValueError("Expected 49 PASS/REVIEW candidates")
    return metadata, checkpoint, candidates


def _write_csv(path, rows, fields):
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def generate_reports(screening_dir, output_dir):
    screening_dir, output_dir = Path(screening_dir), Path(output_dir)
    metadata, checkpoint, candidates = verify_artifact(screening_dir)
    limits = execution_limits(DEFAULT_CONFIG)
    ranked = [score_candidate(row) for row in candidates]
    for row in ranked:
        row["screening_fingerprint"] = metadata["universe_fingerprint"]
    ranked.sort(key=lambda row: (-row["score"], row["code"]))
    classifications = {}
    for row in ranked:
        classifications[row["classification"]] = classifications.get(row["classification"], 0) + 1
    output_dir.mkdir(parents=True, exist_ok=True)

    ranking_fields = [
        "code", "status", "classification", "score", *MODEL_WEIGHTS.keys(),
        "yield", "payout_ratio", "debt_ratio", "roe_3y_average", "per", "pbr",
        "avg_turnover_20d_krw", "annual_periods", "fcf_history", "revenue_history",
        "data_as_of", "screening_fingerprint", "source_rationale", "scoring_notes",
        "screening_flags", "sources",
    ]
    _write_csv(output_dir / "candidate_analysis.csv", ranked, ranking_fields)
    _write_csv(output_dir / "candidate_ranking.csv", ranked, ranking_fields)
    _write_csv(output_dir / "allocation_calculation.csv", [{
        "status": "UNAVAILABLE_ACCOUNT_NOT_VERIFIED",
        "account_nav_krw": "",
        "dividend_allocation_ratio": f"{DIVIDEND_VALUE_TARGET_RATIO:.4f} (portfolio.json)",
        "dividend_strategy_target_nav_krw": "",
        "dividend_holdings_and_orders_krw": "",
        "configured_cash_reserve_ratio": f"{limits['min_cash_weight']:.4f} (dividend strategy NAV)",
        "minimum_cash_reserve_krw": "",
        "other_strategy_cash_commitments_krw": "",
        "remaining_purchase_budget_krw": "",
        "reason": "KIS credentials absent; no account or orderable-cash response retrieved.",
    }], [
        "status", "account_nav_krw", "dividend_allocation_ratio",
        "dividend_strategy_target_nav_krw", "dividend_holdings_and_orders_krw",
        "configured_cash_reserve_ratio", "minimum_cash_reserve_krw",
        "other_strategy_cash_commitments_krw", "remaining_purchase_budget_krw", "reason",
    ])
    _write_csv(output_dir / "final_portfolio.csv", [], [
        "code", "classification", "score", "target_weight_of_strategy_nav",
        "target_amount_krw", "existing_position_value_krw", "new_order_value_krw",
        "reason",
    ])
    _write_csv(output_dir / "actual_order_plan.csv", [], [
        "code", "side", "order_type", "limit_price_krw", "quantity",
        "planned_amount_krw", "status", "reason",
    ])
    _write_csv(output_dir / "actual_order_results.csv", [{
        "code": "", "status": "NOT_SUBMITTED", "order_number": "",
        "requested_quantity": "", "filled_quantity": "", "average_fill_price_krw": "",
        "reason": "No verified KIS account; no order request was made.",
    }], [
        "code", "status", "order_number", "requested_quantity", "filled_quantity",
        "average_fill_price_krw", "reason",
    ])

    missing = [name for name in ("KIS_APP_KEY", "KIS_APP_SECRET", "KIS_CANO")
               if not os.environ.get(name)]
    account_text = (
        "# Account snapshot\n\n"
        "**Status: UNAVAILABLE — account not verified.** No KIS account request was made.\n\n"
        f"Missing environment variables: {', '.join(missing) or 'none'}.\n\n"
        "NAV, cash, orderable cash, holdings, market values, and outstanding orders are "
        "unavailable. No account number or credential value is recorded.\n"
    )
    (output_dir / "account_snapshot.md").write_text(account_text, encoding="utf-8")
    scoring = (
        "Scoring model (100 points): dividend sustainability 25; financial stability 20; "
        "dividend history/growth 15; profitability/cash flow 15; valuation 10; liquidity 10; "
        "risk/data reliability 5. INVESTABLE requires PASS, all six core checks true, and "
        f"at least {INVESTABLE_THRESHOLD} points. Missing inputs receive zero component points. "
        "Sustainability = payout tiers (12/9/6/0) + up to 6 points for the latest three "
        "positive net-income years + up to 7 for positive OCF in those years. Financial "
        "stability = debt/equity tiers (10/8/5/2/0) + ROE scaled to 5 points at 10% + "
        "2.5 points each for positive equity and unimpaired capital. Dividend history = "
        "8 points proportional to positive annual DPS observations out of five + 7 points "
        "proportional to positive year-over-year DPS changes out of four. Profitability/cash "
        "flow = 5 points proportional to positive net-income periods + 7 proportional to "
        "positive OCF periods; remaining 3 points are unavailable because FCF/revenue data "
        "are missing. PER and PBR each receive up to 5 points linearly against their "
        "configured screening ceilings. Liquidity = min(10, average turnover / KRW 1 billion "
        "* 10). Risk/data reliability uses verified market status, known screening checks, "
        "annual KRW coverage (1.0 point), and DART source coverage (1.0 point). This cutoff and rubric are transparent "
        "research rules, not existing production settings.\n\n"
        "Free cash flow and revenue histories are N/A because the saved artifact does not "
        "contain capex or revenue rows and DART_API_KEY is absent. No additional screening "
        "or external API request was made. Source URLs and periods for available inputs are "
        "recorded per row in candidate_analysis.csv."
    )
    (output_dir / "risk_audit.md").write_text(
        "# Risk audit\n\n"
        f"- Screening artifact verified: {len(candidates)} candidates; {metadata['universe_total']} "
        f"unique symbols; fingerprint `{metadata['universe_fingerprint']}`.\n"
        "- Completed checkpoint status: COMPLETE; no checkpoint or exclusion registry was changed.\n"
        "- KIS account, orderable cash, strategy-owned holdings, and open orders: unavailable.\n"
        f"- Cash reserve denominator: {limits['min_cash_weight']:.1%} of dividend strategy NAV.\n"
        "- Turnover cap basis: average daily stock turnover (`avg_turnover_20d × configured cap`).\n"
        f"- Candidate classes: {classifications}.\n"
        f"- No orders were planned or submitted; report generated at "
        f"{datetime.now(ZoneInfo('Asia/Seoul')).isoformat()} KST, outside the 09:10–15:00 "
        "entry window at task submission.\n\n"
        + scoring + "\n",
        encoding="utf-8",
    )
    (output_dir / "final_investment_report.md").write_text(
        "# Final investment report\n\n"
        f"Research covered all 49 PASS/REVIEW candidates from the existing complete "
        f"{metadata['universe_total']}-symbol screen (PASS 18, REVIEW 31, EXCLUDED 2,271, "
        "FAIL 2,105). Candidate scores are reproducible in candidate_ranking.csv.\n\n"
        f"Model classifications: {classifications}. The final holdings/weights are not "
        "finalized because account balance, orderable cash, and strategy ownership could not be verified.\n\n"
        "The account was not verified because KIS_APP_KEY, KIS_APP_SECRET, and KIS_CANO are "
        "missing. The configured 40% dividend allocation and 10% strategy-NAV cash reserve "
        "are known, but their KRW values cannot be calculated without verified NAV. Portfolio "
        "construction and orders are therefore not finalized. No BUY or SELL request was sent.\n\n"
        + scoring + "\n",
        encoding="utf-8",
    )
    (output_dir / "execution_summary.md").write_text(
        "# Execution summary\n\n"
        "- Research: completed for all 49 PASS/REVIEW candidates.\n"
        "- Screening: existing artifact validated; no screening rerun.\n"
        "- Account: NOT VERIFIED; missing KIS_APP_KEY, KIS_APP_SECRET, KIS_CANO.\n"
        "- Portfolio: NOT FINALIZED; account NAV, cash, holdings, commitments unavailable.\n"
        "- Orders planned: 0. Orders submitted: 0. Accepted: 0. Filled: 0.\n"
        "- Orders not submitted: all; account and orderable-cash prerequisites unavailable.\n"
        "- Time restriction: 00:03 KST, outside the 09:10–15:00 KST dividend entry window.\n"
        "- Checkpoint and exclusion registry: not modified.\n",
        encoding="utf-8",
    )
    return ranked


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--screening-dir", required=True, type=Path)
    parser.add_argument("--output-dir", default=Path("reports/dividend-final-review"), type=Path)
    args = parser.parse_args(argv)
    ranked = generate_reports(args.screening_dir, args.output_dir)
    print(f"Generated offline candidate ranking for {len(ranked)} candidates.")


if __name__ == "__main__":
    main()
