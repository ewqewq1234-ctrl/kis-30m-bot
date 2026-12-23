import unittest

from dividend_value.research import MODEL_WEIGHTS, score_candidate


def pass_candidate():
    checks = {
        "positive_income": True,
        "positive_ocf": True,
        "debt": True,
        "payout": True,
        "dividend_history_or_high_yield": True,
        "dividend_yield": True,
        "positive_equity": True,
        "capital_not_impaired": True,
        "annual_periods": True,
        "annual_krw_units": True,
        "market_status_verified": True,
        "market_status_safe": True,
        "no_30pct_cut": True,
        "per": True,
        "pbr": True,
        "turnover": True,
    }
    return {
        "code": "000001",
        "status": "PASS",
        "as_of": "2026-12-22",
        "risk_verified": True,
        "risk_flagged": False,
        "checks": checks,
        "metrics": {
            "payout_ratio": 0.3,
            "debt_ratio": 0.2,
            "roe_3y_average": 0.12,
            "per": 5,
            "pbr": 0.5,
            "base_yield": 0.05,
        },
        "avg_turnover_20d": 1_000_000_000,
        "annual": [
            {"year": year, "unit": "KRW", "income": 10, "ocf": 10, "cash_dps": year - 2010}
            for year in range(2021, 2026)
        ],
        "sources": [
            f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20260{i:02d}"
            for i in range(1, 6)
        ],
    }


class DividendResearchTests(unittest.TestCase):
    def test_scoring_caps_at_category_weights_and_marks_missing_data(self):
        candidate = pass_candidate()
        scored = score_candidate(candidate)
        self.assertEqual(sum(MODEL_WEIGHTS.values()), 100)
        self.assertEqual(scored["fcf_history"], "N/A")
        self.assertEqual(scored["revenue_history"], "N/A")
        self.assertLessEqual(scored["score"], 97)
        self.assertEqual(scored["classification"], "INVESTABLE")
        self.assertIn("Free cash flow and revenue histories N/A", scored["scoring_notes"])

    def test_missing_core_checks_are_not_investable(self):
        candidate = pass_candidate()
        candidate["status"] = "REVIEW"
        candidate["checks"]["payout"] = None
        scored = score_candidate(candidate)
        self.assertEqual(scored["classification"], "INSUFFICIENT_DATA")
        self.assertEqual(scored["score"], sum(scored[key] for key in MODEL_WEIGHTS))

    def test_explicit_risk_failure_is_rejected(self):
        candidate = pass_candidate()
        candidate["checks"]["debt"] = False
        scored = score_candidate(candidate)
        self.assertEqual(scored["classification"], "REJECTED")


if __name__ == "__main__":
    unittest.main()
