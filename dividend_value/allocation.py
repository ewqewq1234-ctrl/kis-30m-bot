"""Dividend strategy allocation math shared by research and live sizing."""
import math

from .rules import DEFAULT_CONFIG


_WEIGHTS = (
    "initial_weight_of_strategy_nav",
    "max_company_weight",
    "max_sector_weight",
    "min_cash_weight",
    "max_order_to_daily_turnover",
)


def execution_limits(config=None):
    """Return validated execution weights and turnover cap from configuration."""
    rules = (config or DEFAULT_CONFIG).get("future_execution")
    if not isinstance(rules, dict):
        raise ValueError("future_execution configuration is missing")
    values = {}
    for key in _WEIGHTS:
        value = rules.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"future_execution.{key} must be numeric")
        value = float(value)
        if not math.isfinite(value) or not 0 < value <= 1:
            raise ValueError(f"future_execution.{key} must be in (0, 1]")
        values[key] = value
    return values


def calculate_purchase_budget(
    account_nav,
    account_cash,
    dividend_ratio,
    *,
    dividend_holdings=0,
    other_strategy_holdings=0,
    dividend_open_orders=0,
    other_open_orders=0,
    config=None,
):
    """Calculate spendable cash after strategy commitments and the dividend reserve.

    The configured cash reserve is a fraction of dividend strategy NAV. Other
    strategy uninvested NAV is protected before dividend cash is made available.
    """
    values = {
        "account_nav": account_nav,
        "account_cash": account_cash,
        "dividend_ratio": dividend_ratio,
        "dividend_holdings": dividend_holdings,
        "other_strategy_holdings": other_strategy_holdings,
        "dividend_open_orders": dividend_open_orders,
        "other_open_orders": other_open_orders,
    }
    for name, value in values.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{name} must be numeric")
        if not math.isfinite(value) or value < 0:
            raise ValueError(f"{name} must be finite and nonnegative")
    if account_nav <= 0 or not 0 < dividend_ratio < 1:
        raise ValueError("account NAV and dividend allocation are invalid")

    limits = execution_limits(config)
    dividend_nav = account_nav * dividend_ratio
    other_nav = account_nav - dividend_nav
    if dividend_holdings + dividend_open_orders > dividend_nav:
        raise ValueError("dividend commitments exceed strategy NAV")
    if other_strategy_holdings + other_open_orders > other_nav:
        raise ValueError("other strategy commitments exceed allocated NAV")

    reserve = dividend_nav * limits["min_cash_weight"]
    remaining_capacity = max(
        0, dividend_nav - dividend_holdings - dividend_open_orders - reserve
    )
    other_uninvested_allocation = max(
        0, other_nav - other_strategy_holdings - other_open_orders
    )
    spendable_cash = max(
        0, account_cash - other_uninvested_allocation
        - dividend_open_orders - other_open_orders - reserve
    )
    return {
        "dividend_strategy_nav": dividend_nav,
        "minimum_cash_reserve": reserve,
        "dividend_holdings": dividend_holdings,
        "dividend_open_orders": dividend_open_orders,
        "other_strategy_cash_commitment": other_uninvested_allocation,
        "remaining_dividend_capacity": remaining_capacity,
        "spendable_cash": spendable_cash,
        "purchase_budget": min(remaining_capacity, spendable_cash),
    }
