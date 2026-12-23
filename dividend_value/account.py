"""Read-only account verification helpers for the dividend-only runner."""


def missing_credentials(bot):
    return [
        name for name, value in (
            ("KIS_APP_KEY", bot.KIS_APP_KEY),
            ("KIS_APP_SECRET", bot.KIS_APP_SECRET),
            ("KIS_CANO", bot.KIS_CANO),
        )
        if not value
    ]


def classify_orders(bot, rows):
    """Validate daily broker orders and return sanitized open-order summaries."""
    open_orders = []
    for row in rows:
        if not isinstance(row, dict):
            bot.fail("계좌 주문조회 행 형식 오류")
        raw_quantities = [row.get(key) for key in ("ord_qty", "tot_ccld_qty", "cncl_cfrm_qty")]
        if any(value is None or not str(value).strip() for value in raw_quantities):
            bot.fail("계좌 주문조회 필수 수량 누락")
        requested, filled, canceled = (
            bot.share_quantity(value) for value in raw_quantities
        )
        if min(requested, filled, canceled) < 0 or filled + canceled > requested:
            bot.fail("계좌 주문조회 수량 불일치")
        side_code = str(row.get("sll_buy_dvsn_cd") or "")
        if side_code == "02":
            side = "BUY"
        elif side_code == "01":
            side = "SELL"
        else:
            bot.fail("계좌 주문 매수/매도 구분을 검증할 수 없습니다")
        if requested and filled + canceled < requested:
            code = str(row.get("pdno") or "")
            if len(code) != 6 or not code.isascii() or not code.isdigit() or not row.get("odno"):
                bot.fail("미체결 주문 종목/주문 식별 정보 누락")
            open_orders.append({
                "side": side,
                "code": code,
                "order_number_present": bool(row.get("odno")),
                "requested_qty": requested,
                "filled_qty": filled,
                "remaining_qty": requested - filled - canceled,
                "status": "PARTIAL" if filled else "OPEN",
            })
    return open_orders


def verify_journal_ownership(bot, holdings):
    """Require every live holding to map exactly to one durable strategy journal."""
    ownership = {}
    for order in bot.journal_orders():
        if not isinstance(order, dict):
            bot.fail("주문 원장 행 형식 오류")
        strategy = order.get("strategy")
        code = str(order.get("code") or "")
        if len(code) != 6 or not code.isdigit():
            bot.fail("주문 원장 종목코드 오류")
        filled = bot.share_quantity(order.get("confirmed_fill_qty", 0))
        if filled < 0:
            bot.fail("주문 원장 체결 수량 오류")
        if not filled:
            continue
        delta = filled if order.get("side") == "BUY" else -filled if order.get("side") == "SELL" else None
        if delta is None:
            bot.fail("주문 원장 매수/매도 구분 오류")
        ownership.setdefault(code, {}).setdefault(strategy, 0)
        ownership[code][strategy] += delta

    owned = {}
    for code, strategies in ownership.items():
        active = {name: qty for name, qty in strategies.items() if qty > 0}
        if any(qty < 0 for qty in strategies.values()) or len(active) > 1:
            bot.fail("종목별 전략 소유 수량이 모순됩니다")
        if active:
            strategy = next(iter(active))
            if strategy not in {"BAA", "DIVIDEND"}:
                bot.fail("현재 보유 종목에 미지원 전략 자본이 할당되어 있습니다")
            owned[code] = (strategy, next(iter(active.values())))

    normalized_holdings = {}
    for code, holding in holdings.items():
        qty = bot.share_quantity(holding.get("qty", 0))
        if qty <= 0 or code not in owned or owned[code][1] != qty:
            bot.fail("계좌 보유 수량과 전략 원장 소유 수량이 일치하지 않습니다")
        normalized_holdings[code] = {
            "strategy": owned[code][0],
            "qty": qty,
        }
    if set(normalized_holdings) != set(owned):
        bot.fail("전략 원장에만 존재하는 보유 종목이 있습니다")
    return normalized_holdings


def verify_account(bot, token):
    """Fetch account, positions, and outstanding orders without submitting orders."""
    holdings, cash, stock_eval, summary = bot.get_account_balance(token, include_details=True)
    nav = bot.number(summary.get("nass_amt"))
    if nav <= 0:
        bot.fail("KIS 순자산(nass_amt) 누락 또는 비정상; NAV 미검증")
    if cash < 0 or stock_eval < 0:
        bot.fail("KIS 계좌 잔액 또는 보유 평가액이 음수입니다")
    ownership = verify_journal_ownership(bot, holdings)
    market_values = {}
    for code, holding in holdings.items():
        price = bot.get_current_price(token, code)
        market_values[code] = price * holding["qty"]
    open_orders = classify_orders(bot, bot.get_order_records(token))
    verification_issues = []
    quoted_holdings_value = sum(market_values.values())
    if quoted_holdings_value != stock_eval:
        verification_issues.append(
            "KIS stock evaluation does not reconcile to the sum of current holding quotes."
        )
    return {
        "status": "INVALID" if verification_issues else "PARTIAL_ORDERABILITY_NOT_AGGREGATED",
        "verification_issues": verification_issues,
        "verified_at": bot.now_kst().isoformat(),
        "nav": nav,
        "available_cash": cash,
        "stock_evaluation": stock_eval,
        "holdings": ownership,
        "holding_market_values": market_values,
        "open_orders": open_orders,
        "orderable_cash": "PER_ORDER_RECHECK_REQUIRED",
    }


def dedicated_live_authorized(env):
    """A separate opt-in; does not depend on or mutate global live-order enablement."""
    return (
        env.get("DIVIDEND_LIVE_ORDERS") == "YES"
        and env.get("DRY_RUN", "Y").upper() == "N"
        and env.get("KIS_ENV", "real").strip().lower() == "real"
    )
