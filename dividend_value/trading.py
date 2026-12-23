"""Tuesday-Friday entries and sampled trailing exits, using the bot's durable journal.

No broker transport here: all orders go through execute_order/reconciliation.
"""
from datetime import date, timedelta
import math

from .rules import DEFAULT_CONFIG
from .allocation import calculate_purchase_budget, execution_limits

STRATEGY = 'DIVIDEND'
ONE_DAY_ENTRY_DATE = date(2026, 11, 2)
ONE_OFF_PARTIAL_DATE = date(2026, 11, 10)
MAX_SNAPSHOT_AGE_DAYS = 14


def is_one_off_partial_snapshot(snapshot, today):
    """Permit only the verified-PASS subset of the Nov 10 completed-universe scan."""
    return (today == ONE_OFF_PARTIAL_DATE
            and snapshot.get('one_off_partial') is True
            and snapshot.get('partial') is True
            and snapshot.get('scan_date') == today.isoformat()
            and snapshot.get('universe_verified') is True
            and snapshot.get('unprocessed') == 0
            and isinstance(snapshot.get('query_failed'), int)
            and snapshot.get('query_failed') > 0
            and not snapshot.get('blocker'))


def is_one_off_partial_continuation(snapshot, today):
    try:
        scan_day = date.fromisoformat(snapshot.get('scan_date'))
    except (TypeError, ValueError):
        return False
    return (
        snapshot.get('one_off_partial') is True
        and scan_day == ONE_OFF_PARTIAL_DATE
        and scan_day < today <= scan_day + timedelta(days=3)
        and snapshot.get('partial') is True
        and snapshot.get('universe_verified') is True
        and snapshot.get('unprocessed') == 0
        and isinstance(snapshot.get('query_failed'), int)
        and snapshot.get('query_failed') > 0
        and not snapshot.get('blocker')
    )


def is_promoted_recovery_snapshot(snapshot, today):
    published_at = snapshot.get('published_at')
    return (
        today == date(2026, 11, 20)
        and snapshot.get('recovery_allowed_date') == today.isoformat()
        and snapshot.get('promotion_date') == today.isoformat()
        and snapshot.get('recovery_source_scan_date') == snapshot.get('scan_date')
        and snapshot.get('one_off_partial') is True
        and snapshot.get('publication_status') == 'PARTIAL_CHECKPOINT'
        and snapshot.get('partial') is True
        and snapshot.get('universe_verified') is True
        and snapshot.get('unprocessed') == 0
        and isinstance(snapshot.get('query_failed'), int)
        and snapshot.get('query_failed') > 0
        and isinstance(published_at, str)
        and published_at[:10] == today.isoformat()
    )


def snapshot_identity(snapshot):
    """Identify one immutable signal publication, not just its screening date."""
    return '|'.join(str(snapshot.get(key) or '') for key in
                    ('scan_date', 'source_sha', 'source_run_id', 'published_at'))


def state_matches_snapshot(state, snapshot):
    identity = state.get('buy_batch_snapshot_id')
    if identity:
        return identity == snapshot_identity(snapshot)
    return (state.get('buy_batch_scan_date') == snapshot.get('scan_date')
            and state.get('buy_batch_source_sha') == snapshot.get('source_sha'))


def _months_ago(iso_date, months):
    import calendar
    as_of = date.fromisoformat(iso_date)
    month_idx = as_of.year * 12 + as_of.month - 1 - months
    year, zero_month = divmod(month_idx, 12)
    month = zero_month + 1
    return date(year, month, min(as_of.day, calendar.monthrange(year, month)[1]))


def entry_day(now):
    return now.weekday() == 1 or now.date() == ONE_DAY_ENTRY_DATE


def valid_snapshot(snapshot, today, max_age_days=MAX_SNAPSHOT_AGE_DAYS):
    if not isinstance(snapshot, dict):
        return False, 'No valid snapshot'
    try:
        scan_day = date.fromisoformat(snapshot.get('scan_date'))
        age = (today - scan_day).days
    except (TypeError, ValueError):
        return False, 'Invalid snapshot date'
    recovery_allowed = is_promoted_recovery_snapshot(snapshot, today)
    if age < 0 or (age > max_age_days and not recovery_allowed):
        return False, f'Snapshot stale or future-dated ({age} days)'
    if snapshot.get('partial') is True:
        if not (recovery_allowed or is_one_off_partial_snapshot(snapshot, today)
                or is_one_off_partial_continuation(snapshot, today)):
            return False, 'Partial snapshot is not within an approved recovery window'
    elif snapshot.get('partial') is not False:
        return False, 'Snapshot completeness is invalid'
    if not snapshot.get('source_sha'):
        return False, 'Snapshot source SHA is missing'
    if not isinstance(snapshot.get('candidates'), list):
        return False, 'Snapshot candidates are malformed'
    return True, None


def snapshot_readiness(bot, today):
    snapshot = bot.load_json(bot.BASE_DIR / 'dividend_signals.json', {})
    valid, reason = valid_snapshot(snapshot, today)
    if not valid:
        return f'not ready: {reason}'
    age = (today - date.fromisoformat(snapshot['scan_date'])).days
    snapshot_type = 'partial' if snapshot.get('partial') else 'complete'
    pass_count = sum(
        isinstance(row, dict) and row.get('status') == 'PASS'
        for row in snapshot['candidates']
    )
    return f'ready type={snapshot_type} scan_date={snapshot["scan_date"]} age_days={age} PASS={pass_count}'


def path(bot):
    return bot.BASE_DIR / 'dividend_state.json'


def rebuild(bot):
    state = bot.load_json(path(bot), {})
    previous = state.get('positions', {})
    positions, exits, ids, closed_ids = {}, {}, set(), set()
    for order in bot.journal_orders():
        if order.get('strategy') != STRATEGY:
            continue
        oid = order.get('id')
        if not oid or oid in ids:
            bot.fail('DIVIDEND journal identity missing/duplicate')
        ids.add(oid)
        qty = bot.share_quantity(order.get('confirmed_fill_qty', 0))
        if qty > bot.share_quantity(order.get('requested_qty')):
            bot.fail('DIVIDEND invalid fill quantity')
        if not qty:
            continue
        code = order.get('code')
        amount = float(order.get('confirmed_fill_amt') or 0)
        if not code or not math.isfinite(amount) or amount <= 0:
            bot.fail('DIVIDEND fill evidence missing')
        if order.get('side') == 'BUY':
            if code in positions:
                bot.fail('DIVIDEND additional buys prohibited')
            meta = order.get('strategy_metadata', {})
            if not meta.get('corp_code') or not meta.get('industry'):
                bot.fail('DIVIDEND ownership metadata missing')
            avg = amount / qty
            old = previous.get(code, {})
            if old and (not math.isfinite(float(old.get('high', avg))) or float(old.get('high', avg)) <= 0):
                bot.fail('DIVIDEND invalid persisted trailing peak')
            same = old.get('entry_id') == oid
            positions[code] = dict(meta, qty=qty, avg_price=avg, entry_id=oid,
                high=max(avg, float(old.get('high', avg))) if same else avg,
                armed=bool(old.get('armed')) if same else False,
                exit_intent=old.get('exit_intent') if same else None)
        elif order.get('side') == 'SELL':
            if code not in positions or qty > positions[code]['qty']:
                bot.fail('DIVIDEND sale exceeds verified ownership')
            positions[code]['qty'] -= qty
            if not positions[code]['qty']:
                closed_ids.add(positions[code]['entry_id'])
                del positions[code]
                exits[code] = order['created_at'][:10]
        else:
            bot.fail('DIVIDEND invalid journal side')
    if any(p.get('qty') and code not in positions and code not in exits for code,p in previous.items()):
        bot.fail('DIVIDEND position has no supporting journal')
    if any(p.get('qty') and code in positions and p.get('entry_id') != positions[code]['entry_id']
           and p.get('entry_id') not in closed_ids for code,p in previous.items()):
        bot.fail('DIVIDEND position identity mismatch')
    state.update(positions=positions, last_exits=exits)
    if ids or path(bot).exists():
        bot.save_json(path(bot), state)
    return state


def reconcile_ownership(bot, holdings):
    state = rebuild(bot)
    baa = bot.load_json(bot.BAA_STATE_FILE, {})
    for code,p in state['positions'].items():
        if (bot.share_quantity(holdings.get(code, {}).get('qty', 0)) != p['qty']
                or code == baa.get('target_code') or code == bot.CODE_BULL):
            bot.fail('DIVIDEND account/strategy ownership conflict')
    return state


def guard_order(bot, code, qty, side, metadata):
    state = bot.load_json(path(bot), {})
    if side == '01':
        p = state.get('positions', {}).get(code, {})
        if qty != p.get('qty') or not p.get('exit_intent'):
            bot.fail('DIVIDEND unverified exit intent/quantity')
    else:
        permit = state.get('buy_permits', {}).get(code, {})
        now = bot.now_kst()
        now_hms = now.strftime('%H:%M:%S')
        scan_date = metadata.get('signal_scan_date') if isinstance(metadata, dict) else None
        try:
            scan_day = date.fromisoformat(scan_date)
        except (TypeError, ValueError):
            bot.fail('DIVIDEND buy signal date is invalid')
        snapshot = bot.load_json(bot.BASE_DIR / 'dividend_signals.json', {})
        legacy = now.date() == ONE_DAY_ENTRY_DATE and scan_day == ONE_DAY_ENTRY_DATE
        recovery = is_promoted_recovery_snapshot(snapshot, now.date())
        partial_continuation = (
            is_one_off_partial_continuation(snapshot, now.date())
            and state.get('one_off_partial_consumed') == ONE_OFF_PARTIAL_DATE.isoformat()
            and scan_day == ONE_OFF_PARTIAL_DATE
        )
        cycle_day = (
            1 <= now.weekday() <= 4
            and scan_day.weekday() == 0
            and 0 <= (now.date() - scan_day).days <= MAX_SNAPSHOT_AGE_DAYS
        ) or recovery or partial_continuation
        exact_batch = (
            state.get('buy_batch_status') == 'IN_PROGRESS'
            and state_matches_snapshot(state, snapshot)
        )
        snapshot_metadata_matches = (
            legacy or (
                isinstance(metadata, dict)
                and metadata.get('snapshot_id') == snapshot_identity(snapshot)
                and metadata.get('source_sha') == snapshot.get('source_sha')
                and metadata.get('signal_scan_date') == scan_date
            )
        )
        if (not (legacy or (cycle_day and exact_batch))
                or not ('09:10:00' <= now_hms <= '15:00:00')
                or (legacy and qty != 1)
                or permit.get('date') != now.date().isoformat()
                or qty != permit.get('qty') or metadata != permit.get('metadata')
                or not snapshot_metadata_matches):
            bot.fail('DIVIDEND buy lacks valid dated permit or is outside Tue-Fri 09:10-15:00 cycle')


def exits(bot, token, holdings, deposit, nav):
    state = reconcile_ownership(bot, holdings)
    rules = DEFAULT_CONFIG['future_execution']
    snapshot = bot.load_json(bot.BASE_DIR / 'dividend_signals.json', {})
    stamp = snapshot.get('scan_date', '')
    if stamp and stamp <= bot.now_kst().date().isoformat():
        for code, reasons in snapshot.get('review_alerts', {}).items():
            key = stamp + ':' + code
            if code in state['positions'] and key not in state.get('review_alerted', []):
                bot.send_telegram(f'DIVIDEND {code}: 공시 매도 검토 / 신규매수 중지 {reasons}', is_alert=True)
                state.setdefault('review_alerted', []).append(key)
        bot.save_json(path(bot), state)
    for code in list(state['positions']):
        p = state['positions'][code]
        price = bot.get_current_price(token, code)
        p['high'] = max(p['high'], price)
        p['armed'] = p['armed'] or price >= p['avg_price'] * (1 + rules['trailing_activation_gain'])
        if p['armed'] and price <= p['high'] * (1 - rules['trailing_drawdown']):
            p['exit_intent'] = 'TRAILING_5_PERCENT'
        # Save observed peak/intent before submitting an order; a crash cannot
        # reset an activated trailing stop or forget an unexecuted exit.
        bot.save_json(path(bot), state)
        if p.get('exit_intent'):
            bot.execute_order(token, code, p['qty'], '01', strategy=STRATEGY,
                action_name='DIV exit', cost_basis=p['avg_price'])
            bot.assert_no_pending(token, allow_pending_dividend_buys=True)
            state = rebuild(bot)
            if not bot.DRY_RUN:
                holdings, deposit, nav = bot.get_account_balance(token)
    return holdings, deposit, nav


def cooldown_complete(bot, token, last_exit, today):
    if not last_exit:
        return True
    cursor, count = date.fromisoformat(last_exit), 0
    while cursor < today and count < 20:
        cursor += timedelta(days=1)
        if bot.is_market_open_date(token, cursor):
            count += 1
    return count >= 20


def entries(bot, token, holdings, deposit, nav, *, eligible_codes=None,
            execution_records=None):
    now = bot.now_kst()
    today = now.date()
    if not ('09:10:00' <= now.strftime('%H:%M:%S') <= '15:00:00'):
        return
    one_day_test = today == ONE_DAY_ENTRY_DATE
    if not one_day_test and not 1 <= now.weekday() <= 4:
        return
    state = reconcile_ownership(bot, holdings)
    week = f'{now.isocalendar().year}-{now.isocalendar().week}'
    snapshot = bot.load_json(bot.BASE_DIR / 'dividend_signals.json', {})
    snapshot_valid, snapshot_reason = valid_snapshot(snapshot, today)
    if not snapshot_valid:
        print(f'>> DIVIDEND: no purchase: {snapshot_reason}')
        return
    scan_date = snapshot.get('scan_date')
    try:
        scan_day = date.fromisoformat(scan_date)
    except (TypeError, ValueError):
        return
    recovery = is_promoted_recovery_snapshot(snapshot, today)
    regular = (
        (today == ONE_DAY_ENTRY_DATE and scan_day == today)
        or (
            1 <= now.weekday() <= 4
            and scan_day.weekday() == 0
            and 0 <= (today - scan_day).days <= MAX_SNAPSHOT_AGE_DAYS
        )
    )
    same_snapshot = state_matches_snapshot(state, snapshot)
    continuation = (
        regular
        and state.get('buy_week') == week
        and state.get('buy_batch_status') == 'IN_PROGRESS'
        and same_snapshot
    )
    partial_partial_continuation = (
        is_one_off_partial_snapshot(snapshot, scan_day)
        and state.get('buy_batch_status') == 'IN_PROGRESS'
        and same_snapshot
    )
    continuation = continuation or partial_partial_continuation
    recovery_continuation = (
        recovery
        and state.get('buy_batch_status') == 'IN_PROGRESS'
        and same_snapshot
    )
    partial_oneoff = is_one_off_partial_snapshot(snapshot, today)
    if not regular and not continuation and not recovery and not recovery_continuation and not partial_oneoff:
        return
    # The Nov 10 partial scan was approved ONCE as a new weekly batch.
    # After the Tuesday batch starts, allow its exact immutable snapshot to
    # continue Wednesday-Friday, just like a normal complete Tuesday scan.
    # Never let an arbitrary partial scan start a new batch or carry past Friday.
    partial_continuation = (
        continuation
        and ONE_OFF_PARTIAL_DATE < today <= ONE_OFF_PARTIAL_DATE + timedelta(days=3)
        and is_one_off_partial_snapshot(snapshot, ONE_OFF_PARTIAL_DATE)
        and state.get('one_off_partial_consumed') == ONE_OFF_PARTIAL_DATE.isoformat()
    )
    permitted_partial = partial_oneoff or partial_continuation or recovery_continuation
    if recovery and not recovery_continuation:
        permitted_partial = True
    if partial_oneoff and state.get('one_off_partial_consumed') == today.isoformat():
        return
    same_cycle = (
        state.get('buy_week') == week
        and same_snapshot
    )
    if regular and same_cycle and state.get('buy_batch_status') == 'COMPLETE':
        return
    prev = bot.previous_exchange_session(token, scan_day).isoformat()
    source_matches = (
        snapshot.get('source_sha') == state.get('buy_batch_source_sha')
        if continuation or recovery_continuation or partial_continuation
        else bool(snapshot.get('source_sha'))
    )
    if (not snapshot or snapshot.get('as_of') != prev
            or (snapshot.get('partial') and not permitted_partial)
            or not snapshot.get('source_sha') or not source_matches):
        print('>> DIVIDEND: waiting for a fresh Monday snapshot or an approved recovery snapshot')
        return
    rows = snapshot.get('candidates', [])
    if not isinstance(rows, list):
        bot.fail('DIVIDEND malformed candidate snapshot')
    if any(not isinstance(row, dict) or not isinstance(row.get('code'), str) for row in rows):
        bot.fail('DIVIDEND malformed candidate row')
    if not any(isinstance(row, dict) and row.get('status') == 'PASS' for row in rows):
        return
    if eligible_codes is not None:
        if not isinstance(eligible_codes, (list, tuple, set, frozenset)) or any(
                not isinstance(code, str) or len(code) != 6 or not code.isdigit()
                for code in eligible_codes):
            bot.fail('DIVIDEND research allowlist malformed')
        if len(set(eligible_codes)) != len(eligible_codes):
            bot.fail('DIVIDEND research allowlist contains duplicate codes')
        if not any(row.get('status') == 'PASS' and row.get('code') in eligible_codes
                   for row in rows):
            print('>> DIVIDEND: no current PASS candidate is INVESTABLE in the verified ranking')
            return
    # Only a single invocation can consume this incomplete, strictly scoped snapshot.
    if partial_oneoff and not bot.DRY_RUN:
        state['one_off_partial_consumed'] = today.isoformat()
        bot.save_json(path(bot), state)
    # Bind each Tue-Fri purchasing cycle to the exact published snapshot.
    if ((regular and not same_cycle) or (recovery and not recovery_continuation)) and not bot.DRY_RUN:
        state.update(buy_week=week, buy_batch_status='IN_PROGRESS',
                     buy_batch_scan_date=scan_date,
                     buy_batch_source_sha=snapshot['source_sha'],
                     buy_batch_snapshot_id=snapshot_identity(snapshot),
                     buy_permits={}, buy_attempts={})
        if not one_day_test:
            bot.save_json(path(bot), state)
    elif (continuation or recovery_continuation or partial_continuation) and not bot.DRY_RUN:
        state['buy_batch_snapshot_id'] = snapshot_identity(snapshot)
        bot.save_json(path(bot), state)
    state.setdefault('buy_permits', {})
    state.setdefault('buy_attempts', {})
    if (one_day_test
            and any(day == today.isoformat()
                    for day in state.get('buy_attempts', {}).values())):
        return
    rules = DEFAULT_CONFIG['future_execution']
    limits = execution_limits(DEFAULT_CONFIG)
    pending_buy_orders = [
        o for o in bot.journal_orders()
        if o.get('strategy') == STRATEGY and o.get('side') == 'BUY'
        and o.get('status') in {'INTENT', 'UNCERTAIN', 'ACCEPTED', 'PARTIAL', 'UNKNOWN'}
    ]
    if any(o.get('status') in {'INTENT', 'UNCERTAIN', 'UNKNOWN'}
           for o in pending_buy_orders):
        bot.fail('DIVIDEND 주문 상태 불명; 브로커 대조 전 신규 주문 중지')
    pending_codes = {
        str(o.get('code')) for o in pending_buy_orders
        if o.get('status') in {'ACCEPTED', 'PARTIAL'}
    }
    attempted_today = {
        str(code) for code, attempt_day in state.get('buy_attempts', {}).items()
        if attempt_day == today.isoformat()
    }
    attempted_today.update(
        str(o.get('code')) for o in bot.journal_orders()
        if o.get('strategy') == STRATEGY and o.get('side') == 'BUY'
        and str(o.get('created_at', ''))[:10] == today.isoformat()
    )
    pending_order_value = 0.0
    pending_sector_value = {}
    for order in pending_buy_orders:
        remaining = bot.share_quantity(order.get('requested_qty', 0)) - bot.share_quantity(
            order.get('confirmed_fill_qty', 0))
        order_price = order.get('limit_price')
        metadata = order.get('strategy_metadata') or {}
        sector = str(metadata.get('industry') or '')[:2]
        if remaining < 0 or not order_price or not sector:
            bot.fail('DIVIDEND 미체결 주문의 수량/가격/업종 자료 누락')
        amount = remaining * float(order_price)
        pending_order_value += amount
        pending_sector_value[sector] = pending_sector_value.get(sector, 0) + amount

    position_prices = {c:bot.get_current_price(token,c) for c in state['positions']}
    dividend_holdings_value = sum(
        p['qty'] * position_prices[code] for code, p in state['positions'].items()
    )
    other_holdings_value = 0.0
    baa_state = bot.load_json(bot.BAA_STATE_FILE, {})
    baa_code = baa_state.get('target_code')
    baa_qty = bot.share_quantity(baa_state.get('owned_qty', 0))
    for code, holding in holdings.items():
        qty = bot.share_quantity(holding.get('qty', 0))
        if code in state['positions']:
            if qty != state['positions'][code]['qty']:
                bot.fail('DIVIDEND 계좌/전략 보유 수량 불일치')
        elif code == baa_code and qty == baa_qty and qty > 0:
            other_holdings_value += qty * bot.get_current_price(token, code)
        else:
            bot.fail(f'DIVIDEND 계좌 보유 종목 소유전략 미확인: {code}')
    other_pending_orders = [
        o for o in bot.journal_orders()
        if o.get('strategy') != STRATEGY and o.get('side') == 'BUY'
        and o.get('status') in {'INTENT', 'UNCERTAIN', 'ACCEPTED', 'PARTIAL', 'UNKNOWN'}
    ]
    other_pending_value = 0.0
    for order in other_pending_orders:
        remaining = bot.share_quantity(order.get('requested_qty', 0)) - bot.share_quantity(
            order.get('confirmed_fill_qty', 0))
        order_price = order.get('limit_price')
        if remaining < 0 or not order_price:
            bot.fail('타 전략 미체결 주문의 수량/가격 자료 누락')
        other_pending_value += remaining * float(order_price)
    budget_state = calculate_purchase_budget(
        nav, deposit, bot.DIVIDEND_VALUE_TARGET_RATIO,
        dividend_holdings=dividend_holdings_value,
        other_strategy_holdings=other_holdings_value,
        dividend_open_orders=pending_order_value,
        other_open_orders=other_pending_value,
        config=DEFAULT_CONFIG,
    )
    remaining_budget = budget_state['purchase_budget']
    if remaining_budget <= 0:
        print('>> DIVIDEND: no purchase; strategy capacity/cash reserve is exhausted')
        return

    ranking_order = {code: index for index, code in enumerate(eligible_codes or [])}
    for candidate in sorted(
            rows, key=lambda row: (ranking_order.get(row['code'], len(ranking_order)), row['code'])):
        if candidate.get('status') != 'PASS':
            continue
        if eligible_codes is not None and candidate['code'] not in eligible_codes:
            continue
        if permitted_partial:
            # The full-universe scan may have failed for other symbols. Never
            # buy an unverified symbol, or one younger than 7 calendar months.
            try:
                listed = date.fromisoformat(candidate['listing_date'])
                if (not candidate.get('query_complete')
                        or not candidate.get('listing_date_verified')
                        or listed > _months_ago(prev, 7)
                        or candidate.get('risk_verified') is not True
                        or candidate.get('risk_flagged') is True
                        or candidate.get('query_failed')
                        or candidate.get('exclusion')):
                    continue
            except (ValueError, KeyError, TypeError):
                continue
        code = candidate['code']
        if code in pending_codes:
            print(f'>> DIVIDEND {code}: prior buy remains pending; skip duplicate and continue other candidates')
            continue
        if code in attempted_today:
            continue
        if code in holdings or code in bot.ATTACK_UNIVERSE or code in bot.DEFENSE_UNIVERSE or code == bot.CODE_BULL:
            continue
        if not cooldown_complete(bot, token, state.get('last_exits', {}).get(code), today):
            continue
        corp, sector = candidate.get('corp_code'), str(candidate.get('industry') or '')[:2]
        if not corp or not sector:
            continue
        positions = state['positions']
        if len(positions) >= rules['max_positions'] or any(p['corp_code'] == corp for p in positions.values()):
            continue
        prices = position_prices
        value = dividend_holdings_value
        sector_value = sum(p['qty']*prices[c] for c,p in positions.items()
                           if p['industry'] == sector)
        sector_value += pending_sector_value.get(sector, 0)
        sleeve = budget_state['dividend_strategy_nav']
        metrics = candidate.get('metrics', {})
        if hasattr(bot, 'get_current_quote'):
            price, best_ask = bot.get_current_quote(token, code)
        else:
            price, best_ask = bot.get_current_price(token, code), None
        ceiling = metrics.get('buy_ceiling')
        tax_qty = (metrics.get('tax_quantity') or {}).get('additional_qty')
        turnover = candidate.get('avg_turnover_20d')
        if not ceiling or tax_qty is None or not turnover:
            print(f'>> DIVIDEND {code}: 매수 필수 데이터 부족, 이번 실행 건너뜀 (화~금 재평가)')
            continue
        if price > ceiling:
            print(f'>> DIVIDEND {code}: 현재가 {price:,.0f}원 > 매수상한 {ceiling:,.0f}원, 건너뜀 (화~금 재평가)')
            continue
        # Submit a valuation-capped limit even if the live price moves above it.
        # The order may wait for a pullback; it is reconciled before the next day.
        limit = bot.limit_buy_tick(min(best_ask or price, ceiling))
        # All configured position, sector, reserve, cash, liquidity and tax
        # limits are hard caps; do not exceed them to force a one-share order.
        hard_capacity = min(
            max(0, sleeve*limits['max_sector_weight']-sector_value),
            max(0, sleeve-value-pending_order_value
                - budget_state['minimum_cash_reserve']),
            remaining_budget,
            turnover*limits['max_order_to_daily_turnover'],
        )
        budget = min(
            sleeve*limits['initial_weight_of_strategy_nav'],
            sleeve*limits['max_company_weight'],
            hard_capacity,
        )
        qty = min(max(0, int(budget//limit)), int(tax_qty)) if limit > 0 else 0
        if one_day_test:
            qty = min(qty, 1)
        if qty <= 0:
            print(f'>> DIVIDEND {code}: 주문 가능 수량 0주 (현금·업종·전략 한도 또는 배당세 제한), 화~금 재평가')
            if execution_records is not None:
                execution_records.append({
                    'code': code, 'side': 'BUY', 'order_type': 'LIMIT',
                    'limit_price_krw': limit, 'quantity': 0, 'planned_amount_krw': 0,
                    'status': 'NOT_SUBMITTED',
                    'reason': 'No whole-share quantity within configured limits.',
                })
            continue
        metadata = {'corp_code':corp,'industry':sector,'signal_as_of':prev,
                    'source_sha':snapshot['source_sha'],'signal_scan_date':scan_date,
                    'snapshot_id':snapshot_identity(snapshot)}
        if permitted_partial and recovery:
            metadata.update({
                'recovery_allowed_date': snapshot.get('recovery_allowed_date'),
                'recovery_source_scan_date': snapshot.get('recovery_source_scan_date'),
                'promotion_source_sha': snapshot.get('promotion_source_sha'),
            })
        state['buy_permits'][code] = {'date':today.isoformat(),'qty':qty,'metadata':metadata}
        if not bot.DRY_RUN:
            # Persist the per-day attempt before POST. A same-day rerun will
            # never duplicate it; an expired zero-fill can be recalculated tomorrow.
            state['buy_attempts'][code] = today.isoformat()
            bot.save_json(path(bot), state)
            bot.execute_order(token,code,qty,'02',ord_dvsn='00',price=limit,
                strategy=STRATEGY,action_name='DIV entry',strategy_metadata=metadata)
            bot.assert_no_pending(token, allow_pending_dividend_buys=True)
            state = rebuild(bot)
            state.setdefault('buy_attempts', {})[code] = today.isoformat()
            bot.save_json(path(bot), state)
            if execution_records is not None:
                order_id = (
                    bot.order_key(code, 'BUY', STRATEGY, 'DIV entry')
                    if hasattr(bot, 'order_key') else None
                )
                journal_matches = [
                    order for order in bot.journal_orders()
                    if order_id and order.get('id') == order_id
                ]
                order = journal_matches[0] if len(journal_matches) == 1 else {}
                execution_records.append({
                    'code': code, 'side': 'BUY', 'order_type': 'LIMIT',
                    'limit_price_krw': limit, 'quantity': qty,
                    'planned_amount_krw': qty * limit,
                    'status': order.get('status', 'NOT_SUBMITTED'),
                    'order_number': order.get('odno') or '',
                    'filled_quantity': order.get('confirmed_fill_qty', 0),
                    'broker_buyable_qty': order.get('broker_buyable_qty', ''),
                    'broker_buyable_amount_krw': order.get('broker_buyable_amount', ''),
                    'average_fill_price_krw': (
                        float(order.get('confirmed_fill_amt') or 0)
                        / max(1, bot.share_quantity(order.get('confirmed_fill_qty', 0)))
                        if bot.share_quantity(order.get('confirmed_fill_qty', 0)) else ''
                    ),
                    'reason': '' if order else 'No matching broker order journal record.',
                })
            pending_codes = {str(o.get('code')) for o in bot.journal_orders()
                             if o.get('strategy') == STRATEGY and o.get('side') == 'BUY'
                             and o.get('status') in {'ACCEPTED', 'PARTIAL'}}
            holdings, deposit, nav = bot.get_account_balance(token)
        else:
            print(f'>> [DIVIDEND DRY_RUN] eligible {code} qty={qty}; no order')
            if execution_records is not None:
                execution_records.append({
                    'code': code, 'side': 'BUY', 'order_type': 'LIMIT',
                    'limit_price_krw': limit, 'quantity': qty,
                    'planned_amount_krw': qty * limit, 'status': 'DRY_RUN',
                    'reason': 'No order POST in dry-run mode.',
                })
        remaining_budget = max(0, remaining_budget - qty * limit)
        pending_order_value += qty * limit
        pending_sector_value[sector] = pending_sector_value.get(sector, 0) + qty * limit
        if one_day_test:
            break
    # Friday's final scheduled entry check closes the weekly decision cycle.
    # Any accepted Friday limit remains a broker order for that session and is
    # reconciled on the next run, but it is not retried outside this cycle.
    if (not bot.DRY_RUN and now.weekday() == 4
            and now.strftime('%H:%M:%S') >= '14:42:00'
            and state.get('buy_batch_status') == 'IN_PROGRESS'):
        state.update(buy_batch_status='COMPLETE',
                     buy_batch_completed_at=now.isoformat())
        bot.save_json(path(bot), state)

