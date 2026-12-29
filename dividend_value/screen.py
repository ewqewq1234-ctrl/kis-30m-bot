"""python -m dividend_value.screen --output results/dividend-value

Research only: does not import the bot, read account secrets, or submit orders.
"""
import argparse
from collections import Counter
import calendar
import csv
from datetime import date, datetime, timedelta
import hashlib
import html
import json
import os
from pathlib import Path
import time
from zoneinfo import ZoneInfo

from .checkpoint import (GitPublisher, make_checkpoint,
                         merge_checkpoints, validate_checkpoint)
from .data import (PublicData, DataError, atomic_json, normalize_dividend,
                   normalize_financial, disclosed, PRICE)
from .rules import DEFAULT_CONFIG, evaluate, number

ROOT = Path(__file__).resolve().parents[1]
MAX_FAILURE_RETRIES = 3
CHECKPOINT_PUBLISH_INTERVAL = 25


def months_ago(day, months):
    """Calendar-month cutoff, not a rough trading-session approximation."""
    month_index = day.year * 12 + day.month - 1 - months
    year, month_zero = divmod(month_index, 12)
    month = month_zero + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def financial_facts(api, facts, corp, as_of, cfg):
    company = api.dart('company.json', {'corp_code': corp}, version='company-profile-v1')
    industry = str(company.get('induty_code', ''))
    facts['industry'] = industry or None
    if industry[:2] in {'64','65','66'}:
        facts['exclusion'] = 'financial_company'
        return facts
    if not industry:
        facts['review_reasons'].append('UNVERIFIED:industry')
    if company.get('acc_mt') != '12':
        facts['review_reasons'].append('UNVERIFIED:non_December_fiscal_calendar')
        return facts
    year = date.fromisoformat(as_of).year - 1
    facts['expected_fiscal_year'] = year
    # Uncached list calls detect corrections; version fingerprint invalidates only
    # this company's cached annual/interim data. Pagination is mandatory.
    disclosures = []
    for page in range(1, 101):
        data = api.dart('list.json', {'corp_code': corp, 'bgn_de': f'{year-5}0101',
            'end_de': as_of.replace('-', ''), 'pblntf_ty': 'A', 'page_count': '100',
            'page_no': str(page), 'last_reprt_at': 'Y'})
        disclosures.extend(data.get('list', []))
        if page >= int(data.get('total_page') or 0):
            break
    else:
        raise DataError('disclosure list exceeded bounded pagination')
    version = hashlib.sha256(json.dumps(disclosures, sort_keys=True).encode()).hexdigest()
    facts['disclosure_fingerprint'] = version
    facts['annual'], facts['raw_dividend_reports'] = [], []
    # CFS is preferred. Only an explicit no-data response permits OFS fallback.
    latest_scope = None
    annual_count = max(cfg['dividend_years'], cfg['positive_income_years'],
                       cfg['roe_years'], cfg['positive_ocf_years'], 3)
    for fy in range(year - annual_count + 1, year + 1):
        params = {'corp_code': corp, 'bsns_year': str(fy), 'reprt_code': '11011'}
        financial = api.dart('fnlttSinglAcntAll.json', {**params, 'fs_div': 'CFS'}, version=version)
        scope = 'CFS'
        if financial.get('status') == '013':
            scope = 'OFS'
            financial = api.dart('fnlttSinglAcntAll.json', {**params, 'fs_div': scope}, version=version)
        rows = financial.get('list', [])
        normalized = normalize_financial(rows, scope, fy, '11011', as_of)
        if normalized:
            facts['annual'].append(normalized)
            if fy == year:
                facts['latest_balance'] = dict(normalized, latest_disclosure_verified=False)
                latest_scope = scope
            for r in normalized['rcept_nos']:
                facts['sources'].append('https://dart.fss.or.kr/dsaf001/main.do?rcpNo=' + r)
        dividend = api.dart('alotMatter.json', params, version=version)
        dividend_rows = dividend.get('list', [])
        if dividend_rows and not disclosed(dividend_rows, as_of):
            facts['review_reasons'].append('UNVERIFIED:dividend_report_after_cutoff')
            dividend_rows = []
        if normalized:
            normalized.update(normalize_dividend(dividend_rows, fy, as_of))
        facts['raw_dividend_reports'].append({'year': fy, 'data': dividend_rows})
    # Fetch the latest disclosed interim balance sheet without annualizing income.
    quarter_reports = [('11013', '분기보고서', '03'), ('11012', '반기보고서', '06'),
                       ('11014', '분기보고서', '09')]
    eligible = []
    for r in disclosures:
        name = r.get('report_nm', '')
        for report, label, month in quarter_reports:
            if label in name and f'({year+1}.{month})' in name:
                eligible.append((month, report))
    if eligible and latest_scope:
        _, report = max(eligible)
        raw = api.dart('fnlttSinglAcntAll.json', {'corp_code': corp, 'bsns_year': str(year+1),
            'reprt_code': report, 'fs_div': latest_scope}, version=version)
        latest = normalize_financial(raw.get('list', []), latest_scope, year+1, report, as_of)
        if latest:
            facts['latest_balance'] = dict(latest, latest_disclosure_verified=True)
    elif latest_scope and any('사업보고서' in r.get('report_nm','') and f'({year}.12)' in r.get('report_nm','') for r in disclosures):
        facts['latest_balance']['latest_disclosure_verified'] = True
    return facts


def exclusion_fingerprint(stock):
    fields = ('isin', 'master_group', 'share_class', 'exclusion', 'risk_verified', 'risk_flagged', 'listing_date')
    payload = {key: stock.get(key) for key in fields}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()

def load_exclusion_registry(path):
    try:
        value = json.loads(Path(path).read_text(encoding='utf-8'))
        return value if isinstance(value, dict) and value.get('version') == 1 else {'version': 1, 'items': {}}
    except (OSError, ValueError, TypeError):
        return {'version': 1, 'items': {}}

def preflight_exclusion(stock, as_of, registry):
    code = stock['code']
    fingerprint = exclusion_fingerprint(stock)
    today = date.fromisoformat(as_of)
    item = registry.setdefault('items', {}).get(code)
    if item and item.get('fingerprint') == fingerprint:
        until = item.get('recheck_after')
        if not until or today < date.fromisoformat(until):
            return item.get('reason')
    reason = stock.get('exclusion')
    if stock.get('share_class') == 'preferred':
        reason = reason or 'preferred_share'
    if stock.get('risk_flagged') is True:
        reason = 'suspended_liquidation_or_managed'
    if reason:
        registry['items'][code] = {'fingerprint': fingerprint, 'reason': reason,
            'kind': 'risk' if reason == 'suspended_liquidation_or_managed' else 'static', 'updated_as_of': as_of}
        return reason
    try:
        listing_day = date.fromisoformat(str(stock.get('listing_date') or ''))
    except ValueError:
        return None
    if listing_day > months_ago(today, 7):
        eligible = months_ago(listing_day, -7)
        registry['items'][code] = {'fingerprint': fingerprint, 'reason': 'listed_less_than_7_calendar_months',
            'kind': 'temporary', 'recheck_after': eligible.isoformat(), 'updated_as_of': as_of}
        return 'listed_less_than_7_calendar_months'
    registry['items'].pop(code, None)
    return None

def screen_stock(api, stock, corp_codes, as_of, cfg):
    f = dict(stock, as_of=as_of, review_reasons=list(stock.get('review_reasons', [])),
             sources=list(stock.get('sources', [])))
    f['corp_code'] = corp_codes.get(f['code'])
    if f.get('exclusion') or f.get('share_class') == 'preferred':
        f['exclusion'] = f.get('exclusion') or 'preferred_share'
        return f
    # Classify untradable stocks and IPOs BEFORE expensive KIS/DART queries.
    if f.get('risk_flagged') is True:
        f['exclusion'] = 'suspended_liquidation_or_managed'
        return f
    if f.get('risk_verified') is not True:
        f['review_reasons'].append('UNVERIFIED:market_risk_flags')
        return f
    try:
        listing_day = date.fromisoformat(str(f.get('listing_date') or ''))
    except ValueError:
        f['review_reasons'].append('UNVERIFIED:listing_date')
        return f
    if listing_day > months_ago(date.fromisoformat(as_of), 7):
        f['exclusion'] = 'listed_less_than_7_calendar_months'
        return f
    if not f.get('corp_code'):
        f['review_reasons'].append('UNVERIFIED:DART_corporate_mapping')
        return f
    profile = api.dart('company.json', {'corp_code': f['corp_code']}, version='company-profile-v1')
    f['industry'] = profile.get('induty_code')
    if str(f['industry'] or '')[:2] in {'64','65','66'}:
        f['exclusion'] = 'financial_company'
        return f
    if not f['industry']:
        f['review_reasons'].append('UNVERIFIED:industry')
        return f
    bars = api.daily(f['code'], date.fromisoformat(as_of))
    if len(bars) < cfg['turnover_sessions'] or bars[-1]['date'] != as_of:
        raise DataError('insufficient daily history or stale last trading session')
    f['close'] = bars[-1]['close']
    f['avg_turnover_20d'] = sum(b['turnover'] for b in bars[-cfg['turnover_sessions']:]) / cfg['turnover_sessions']
    f['sources'].append('KIS inquire-daily-itemchartprice: ' + as_of)
    quote = api.kis(PRICE, {'FID_COND_MRKT_DIV_CODE': 'J', 'FID_INPUT_ISCD': f['code']}).get('output', {})
    f['kis_indicative_valuation'] = {key: quote.get(key) for key in ('per', 'pbr', 'eps', 'bps', 'stac_month')}
    f['valuation'] = {key: number(quote.get(key)) for key in ('per', 'pbr', 'eps', 'bps')}
    indicative = [number(quote.get('per')), number(quote.get('pbr'))]
    if f['avg_turnover_20d'] < cfg['min_daily_turnover_krw']:
        return f  # Proven liquidity failure; avoid all historical requests.
    if ((indicative[0] is not None and indicative[0] > cfg['max_per']) or
            (indicative[1] is not None and indicative[1] > cfg['max_pbr'])):
        return f  # Automated KIS valuation failure; avoid historical requests.
    financial_facts(api, f, f['corp_code'], as_of, cfg)
    return f


def export(output, rows, meta):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    atomic_json(output / 'screening_details.json', rows)
    counts = Counter(r['status'] for r in rows)
    reasons = Counter(reason for r in rows for reason in r.get('reasons', []))
    completed_codes = {r['code'] for r in rows if r.get('code') and not r.get('query_failed')}
    failed_codes = {r['code'] for r in rows if r.get('code') and r.get('query_failed')}
    meta.update({'counts': {s: counts[s] for s in ('PASS','FAIL','REVIEW','EXCLUDED')},
        'queried_complete': sum(r.get('query_complete', False) for r in rows),
        'processed_symbols': len(completed_codes),
        'failed_symbols': sorted(failed_codes),
        'completed_symbols': sorted(completed_codes),
        'unprocessed': max(0, meta.get('universe_total', 0) - len(completed_codes)),
        'query_failed': sum(r.get('query_failed', False) for r in rows),
        'pass_unique_companies': len({r.get('corp_code') for r in rows if r['status'] == 'PASS'}),
        'pass_tax_one_share': sum(r['status'] == 'PASS' and (r['metrics'].get('tax_quantity') or {}).get('additional_qty', 0) >= 1 for r in rows),
        'failure_reasons': dict(reasons)})
    meta['partial'] = bool(meta.get('blocker') or meta['unprocessed'] or meta['query_failed'] or not meta.get('universe_verified'))
    meta['validation_incomplete'] = bool(counts['REVIEW'])
    fields = ['name','code','corp_code','market','share_class','industry','status','close','history_method',
        'base_dividend','base_yield','per','pbr','roe_3y_average','debt_ratio','payout_ratio','avg_turnover_20d',
        'buy_ceiling','tax_quantity','tax_assumption','initial_budget','estimated_buy_qty','as_of','reasons','sources']
    groups = {'screening_all.csv': rows, 'candidates.csv': [r for r in rows if r['status']=='PASS'],
        'review_required.csv': [r for r in rows if r['status']=='REVIEW'],
        'financial_excluded.csv': [r for r in rows if r['status']=='EXCLUDED']}
    for name, subset in groups.items():
        with (output / name).open('w', newline='', encoding='utf-8-sig') as stream:
            writer = csv.DictWriter(stream, fields, extrasaction='ignore')
            writer.writeheader()
            for row in subset:
                flat = {**row, **row.get('metrics', {})}
                for k in fields:
                    value = flat.get(k)
                    if isinstance(value, (list,dict)):
                        flat[k] = json.dumps(value, ensure_ascii=False)
                    elif isinstance(value, str) and value.startswith(('=','+','-','@')):
                        flat[k] = "'" + value
                writer.writerow(flat)
    atomic_json(output / 'run_metadata.json', meta)
    status = '부분 검색' if meta['partial'] else '전체 조회 완료'
    esc = lambda x: html.escape(str(x))
    items = ''.join(f'<tr><th>{esc(k)}</th><td>{esc(v)}</td></tr>' for k,v in meta.items())
    body = f'''<!doctype html><html lang="ko"><meta charset="utf-8"><title>배당·가치 조건검색</title>
<style>body{{font:16px sans-serif;max-width:1100px;margin:40px auto;padding:0 24px}}table{{border-collapse:collapse}}td,th{{border:1px solid #ccc;padding:9px;text-align:left;overflow-wrap:anywhere}}th{{min-width:180px}}</style>
<h1>배당·가치 조건검색 — {status}</h1><p>공격형 BAA 60% / 배당·가치 40%. 이 보고서는 검색 전용이며 주문은 봇에서 별도 수행합니다.</p>
<p>미확인 자료는 REVIEW입니다. PASS 0은 모든 기업의 부적격을 뜻하지 않습니다. 미조회·검증 미완료 수를 함께 확인하세요.</p>
<p>금액 KRW, 수익률·비율은 소수(0.04=4%). 빈 값은 누락, 0은 확인된 0. 비적용은 not_applicable.</p>
<table>{items}</table><h2>결과 파일</h2><ul>'''
    body += ''.join(f'<li><a href="{name}">{name}</a></li>' for name in [*groups, 'screening_details.json', 'run_metadata.json', 'execution.log'])
    body += '</ul><p>ROE=순이익/평균자본; 부채비율=부채/총자본; 배당성향=3년 DART 현금배당합/순이익합. 배당 D=min(최근 DART 현금배당,3년 중앙값). KIS 가치지표와 DART 배당은 기간·주식종류·특별배당·분할을 추가 검증하지 않습니다. 세액은 보고된 연간 현금배당×수량×14%의 절사 전 추정치입니다.</p></html>'
    (output / 'summary.html').write_text(body, encoding='utf-8')


def persist_checkpoint_progress(meta, rows, checkpoint_path, registry_path, registry,
                                output_dir, publish_dir, *, publisher=None,
                                publish_remote=False):
    output_dir = Path(output_dir)
    publish_dir = Path(publish_dir)
    counts = Counter(row.get('status') for row in rows)
    completed = sorted({row['code'] for row in rows
                        if row.get('code') and not row.get('query_failed')})
    failed = sorted({row['code'] for row in rows if row.get('code') and row.get('query_failed')})
    unprocessed = max(0, meta.get('universe_total', 0) - len(completed))
    query_failed = sum(row.get('query_failed', False) for row in rows)
    progress_meta = dict(meta)
    progress_meta.update({
        'counts': {status: counts[status] for status in ('PASS', 'FAIL', 'REVIEW', 'EXCLUDED')},
        'processed_symbols': len(completed),
        'failed_symbols': failed,
        'completed_symbols': completed,
        'unprocessed': unprocessed,
        'query_failed': query_failed,
        'partial': bool(meta.get('blocker') or unprocessed or query_failed
                        or not meta.get('universe_verified')),
        'validation_incomplete': bool(counts['REVIEW']),
        'newly_processed_symbols': max(
            0, len(completed) - meta.get('previously_processed_symbols', 0)),
        'checkpoint_updated_at': datetime.now(ZoneInfo('UTC')).isoformat(),
    })
    checkpoint = make_checkpoint(
        progress_meta, rows,
        created_at=meta.get('session_created_at'))
    atomic_json(checkpoint_path, checkpoint)
    atomic_json(registry_path, registry)
    atomic_json(output_dir / 'run_metadata.json', progress_meta)
    atomic_json(output_dir / 'screening-checkpoint.json', checkpoint)

    partial_snapshot = {
        'partial': True,
        'publication_status': 'PARTIAL_CHECKPOINT',
        'screening_session_id': meta['screening_session_id'],
        'as_of': meta['as_of'],
        'universe_verified': meta['universe_verified'],
        'universe_total': meta['universe_total'],
        'processed_total': len(rows),
        'unprocessed': unprocessed,
        'query_failed': query_failed,
        'counts': progress_meta['counts'],
        'candidates': [row for row in rows if row.get('status') == 'PASS'],
    }
    partial_path = publish_dir / 'partial-signals.json'
    published_checkpoint_path = publish_dir / 'screening-checkpoint.json'
    atomic_json(partial_path, partial_snapshot)
    atomic_json(published_checkpoint_path, checkpoint)

    if publish_remote and publisher is not None:
        status = publisher.publish('dividend-partial-signals', 'partial', {
            'partial-signals.json': partial_path,
            'screening-checkpoint.json': published_checkpoint_path,
        })
        registry_status = publisher.publish('dividend-screen-state', 'registry', {
            'exclusion-registry.json': registry_path,
        })
        print(f'Incremental durable checkpoint: {status}; exclusion registry: {registry_status}',
              flush=True)
    return progress_meta


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', default='results/dividend-value')
    parser.add_argument('--cache', default='.screen-cache')
    parser.add_argument('--config', default=str(Path(__file__).with_name('config.json')))
    parser.add_argument('--as-of', help='latest completed exchange session only; historical scans unsupported')
    parser.add_argument('--max-symbols', type=int, default=500, help='500=batch; 0=all')
    parser.add_argument('--continuation-count', type=int, default=0)
    parser.add_argument('--chain-started-at', default='')
    parser.add_argument('--chain-no-progress', type=int, default=0)
    parser.add_argument('--max-failure-retries', type=int, default=MAX_FAILURE_RETRIES)
    parser.add_argument('--max-chain-runtime-minutes', type=int, default=360)
    parser.add_argument('--max-chain-count', type=int, default=10)
    parser.add_argument('--max-no-progress-batches', type=int, default=2)
    parser.add_argument('--account-nav', type=float, help='total NAV; dividend strategy receives 40%%')
    parser.add_argument('--holdings', type=Path, help='optional local JSON code: existing quantity (never uploaded)')
    args = parser.parse_args(argv)
    if (args.max_symbols < 0 or args.continuation_count < 0 or args.max_failure_retries < 1
            or args.max_chain_runtime_minutes < 1 or args.max_chain_count < 1
            or args.max_no_progress_batches < 1 or args.chain_no_progress < 0
            or args.account_nav is not None and args.account_nav <= 0):
        parser.error('symbol limit must be >=0; retry, chain, no-progress and runtime limits must be positive; account NAV must be positive')
    now = datetime.now(ZoneInfo('Asia/Seoul'))
    checkpoint_now = now
    if checkpoint_now.tzinfo is None:
        checkpoint_now = checkpoint_now.replace(tzinfo=ZoneInfo('Asia/Seoul'))
    checkpoint_now = checkpoint_now.astimezone(ZoneInfo('UTC'))
    cfg = json.loads(Path(args.config).read_text(encoding='utf-8'))
    cfg_hash = hashlib.sha256(Path(args.config).read_bytes()).hexdigest()
    portfolio = json.loads((ROOT / 'portfolio.json').read_text())
    holdings = json.loads(args.holdings.read_text()) if args.holdings else {}
    strategy_nav = args.account_nav * portfolio['dividend_value_target_ratio'] if args.account_nav else None
    api = PublicData(args.cache)
    # Rebuildable cache; prune only files directly in this dedicated directory.
    files = sorted(Path(args.cache).glob('*.json'), key=lambda p:p.stat().st_mtime)
    total_cache = sum(p.stat().st_size for p in files)
    for path in files:
        if time.time() - path.stat().st_mtime > 45*86400 or total_cache > 512*1024*1024:
            size = path.stat().st_size
            path.unlink()
            total_cache -= size
    start, rows = time.monotonic(), []
    meta = {'executed_kst': now.isoformat(), 'as_of': None, 'universe_total': 0,
            'universe_verified': False, 'orders_enabled': False,
            'account_nav_provided': args.account_nav is not None,
            'continuation_count': args.continuation_count,
            'max_failure_retries': args.max_failure_retries,
            'max_chain_runtime_minutes': args.max_chain_runtime_minutes,
            'max_chain_count': args.max_chain_count,
            'max_no_progress_batches': args.max_no_progress_batches,
            'max_symbols': args.max_symbols,
            'chain_started_at': datetime.now(ZoneInfo('UTC')).isoformat(),
            'consecutive_no_progress_batches': args.chain_no_progress,
            'freshness': 'KIS completed daily bars; OpenDART annual reports limited to cutoff; automated fields only',
            'config_sha256': cfg_hash}
    if args.chain_started_at:
        try:
            chain_started = datetime.fromisoformat(args.chain_started_at.replace('Z', '+00:00'))
            if chain_started.tzinfo is None:
                raise ValueError
            meta['chain_started_at'] = chain_started.astimezone(ZoneInfo('UTC')).isoformat()
        except ValueError:
            parser.error('--chain-started-at must be an ISO-8601 timestamp with timezone')
    checkpoint_path = None
    checkpoint_publisher = None
    session_created_at = None
    previously_processed = 0
    previous_codes = set()
    previous_retries = {}
    checkpoint_source = 'none'
    try:
        missing = [n for n in ('KIS_APP_KEY','KIS_APP_SECRET','DART_API_KEY') if not os.getenv(n)]
        if missing:
            raise DataError('missing GitHub Actions Secrets: ' + ', '.join(missing))
        cutoff = now.date() if now.hour >= 16 else now.date() - timedelta(days=1)
        baseline = api.daily('069500', cutoff)
        if not baseline or (cutoff - date.fromisoformat(baseline[-1]['date'])).days > 10:
            raise DataError('unable to determine recent completed exchange session')
        as_of = baseline[-1]['date']
        if args.as_of and args.as_of != as_of:
            raise DataError('historical scans unsupported: master/quote snapshots are current')
        meta['as_of'] = as_of
        universe = api.market_master()
        meta['universe_total'], meta['universe_verified'] = len(universe), True
        meta['scope_target_total'] = sum(not s.get('exclusion') for s in universe)
        meta['total_eligible_symbols'] = len(universe)
        meta['screening_scope_eligible_symbols'] = meta['scope_target_total']
        corp_codes = api.corp_codes()
        universe_fingerprint = hashlib.sha256(json.dumps(
            universe, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        signature = hashlib.sha256(json.dumps(
            [as_of, cfg_hash, strategy_nav, holdings, universe],
            sort_keys=True).encode()).hexdigest()
        meta.update({'screening_session_id': signature,
            'universe_fingerprint': universe_fingerprint,
            'session_created_at': datetime.now(ZoneInfo('UTC')).isoformat(),
            'checkpoint_schema_version': 1})
        checkpoint_path = Path(args.cache) / ('checkpoint-' + signature + '.json')
        registry_path = Path(args.cache) / 'exclusion-registry.json'
        registry = load_exclusion_registry(registry_path)
        universe_codes = {stock['code'] for stock in universe}
        candidates = []
        local_value = None
        if checkpoint_path.exists():
            local_value = json.loads(checkpoint_path.read_text(encoding='utf-8'))
            if isinstance(local_value, list):
                local_codes = {r['code'] for r in local_value if isinstance(r, dict) and r.get('code')}
                failed_codes = {r['code'] for r in local_value
                                if isinstance(r, dict) and r.get('code') and r.get('query_failed')}
                completed_codes = local_codes - failed_codes
                complete = len(completed_codes) == len(universe) and not failed_codes
                local_value = {
                    'schema_version': 1, 'session_id': signature, 'as_of': as_of,
                    'universe_fingerprint': universe_fingerprint,
                    'universe_total': len(universe), 'created_at': datetime.fromtimestamp(
                        checkpoint_path.stat().st_mtime, ZoneInfo('UTC')).isoformat(),
                    'updated_at': datetime.fromtimestamp(
                        checkpoint_path.stat().st_mtime, ZoneInfo('UTC')).isoformat(),
                    'continuation_count': 0, 'rows': local_value,
                    'processed_symbols': len(completed_codes),
                    'remaining_symbols': len(universe) - len(completed_codes),
                    'completed_symbols': sorted(completed_codes),
                    'failed_symbols': sorted(failed_codes),
                    'completion_status': 'COMPLETE' if complete else 'INCOMPLETE',
                    'metadata': {},
                }
            local_value, reason = validate_checkpoint(
                local_value, session_id=signature, as_of=as_of,
                universe_fingerprint=universe_fingerprint, universe_codes=universe_codes,
                now=checkpoint_now)
            if local_value:
                candidates.append(('local cache', local_value))
            else:
                print(f'Ignoring local checkpoint: {reason}', flush=True)
        remote_path = Path(args.cache) / 'remote-screening-checkpoint.json'
        if remote_path.exists():
            try:
                remote_raw = json.loads(remote_path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                remote_raw = None
            remote_value, reason = validate_checkpoint(
                remote_raw, session_id=signature, as_of=as_of,
                universe_fingerprint=universe_fingerprint, universe_codes=universe_codes,
                now=checkpoint_now)
            if remote_value:
                candidates.append(('persistent partial branch', remote_value))
            else:
                print(f'Ignoring persistent checkpoint: {reason}', flush=True)
        if candidates:
            checkpoint_value = candidates[0][1]
            for _, value in candidates[1:]:
                checkpoint_value = merge_checkpoints(checkpoint_value, value)
            rows = checkpoint_value['rows']
            checkpoint_source = ' + '.join(source for source, _ in candidates)
            session_created_at = checkpoint_value.get('created_at')
            meta['session_created_at'] = session_created_at
            meta['checkpoint_updated_at'] = checkpoint_value.get('updated_at')
            meta['consecutive_no_progress_batches'] = checkpoint_value.get(
                'metadata', {}).get('consecutive_no_progress_batches', 0)
            if args.continuation_count > 0:
                meta['chain_started_at'] = checkpoint_value.get(
                    'metadata', {}).get('chain_started_at') or meta['chain_started_at']
        meta['continuation_count'] = args.continuation_count
        if args.continuation_count == 0:
            meta['consecutive_no_progress_batches'] = 0
            rows = [dict(row, retry_attempts=0) if row.get('query_failed') else row
                    for row in rows]
        previously_processed = len({r['code'] for r in rows
                                     if r.get('code') and not r.get('query_failed')})
        previous_codes = {r['code'] for r in rows if r.get('code')}
        previous_retries = {r['code']: r.get('retry_attempts', 0) for r in rows
                            if r.get('code') and r.get('query_failed')}
        if os.getenv('GITHUB_ACTIONS', '').lower() == 'true':
            checkpoint_publisher = GitPublisher(ROOT)
        done = {r['code'] for r in rows if r.get('code') and not r.get('query_failed')}
        rows_by_code = {r['code']: i for i, r in enumerate(rows) if r.get('code')}
        attempted = 0
        preflight_skipped = 0
        for stock in universe:
            if stock['code'] in done:
                continue
            existing_index = rows_by_code.get(stock['code'])
            previous_failure = rows[existing_index] if existing_index is not None else None
            retry_attempts = previous_failure.get('retry_attempts', 0) if previous_failure else 0
            if previous_failure and retry_attempts >= args.max_failure_retries:
                continue
            if args.max_symbols and attempted >= args.max_symbols:
                break
            attempted += 1
            try:
                exclusion = preflight_exclusion(stock, as_of, registry)
                if exclusion:
                    preflight_skipped += 1
                    facts = dict(stock, as_of=as_of, exclusion=exclusion,
                                 review_reasons=list(stock.get('review_reasons', [])),
                                 sources=list(stock.get('sources', [])))
                else:
                    facts = screen_stock(api, stock, corp_codes, as_of, cfg)
                    if facts.get('exclusion'):
                        registry['items'][stock['code']] = {
                            'fingerprint': exclusion_fingerprint(stock),
                            'reason': facts['exclusion'], 'kind': 'static', 'updated_as_of': as_of,
                            'recheck_after': ((date.fromisoformat(as_of) + timedelta(days=180)).isoformat()
                                if facts['exclusion'] == 'financial_company' else None)}
                row = evaluate(facts, cfg, strategy_nav=strategy_nav, existing_qty=holdings.get(stock['code'],0))
                row['query_complete'] = True
            except (DataError, ValueError, KeyError):
                row = {**stock, 'as_of': as_of, 'status':'REVIEW', 'metrics':{}, 'checks':{},
                       'reasons':['UNVERIFIED:official_query_or_evidence_failed'],
                       'query_failed':True, 'retry_attempts':retry_attempts + 1}
            else:
                row.pop('retry_attempts', None)
            # Existing holding quantities are intentionally not written to research artifacts.
            if row.get('metrics', {}).get('tax_quantity'):
                row['metrics']['tax_quantity'].pop('existing_qty', None)
            row['checkpoint_processed_at'] = datetime.now(ZoneInfo('UTC')).isoformat()
            if existing_index is None:
                rows_by_code[stock['code']] = len(rows)
                rows.append(row)
            else:
                rows[existing_index] = row
            meta['checkpoint_updated_at'] = row['checkpoint_processed_at']
            meta = persist_checkpoint_progress(
                meta, rows, checkpoint_path, registry_path, registry,
                args.output, 'signal-publish', publisher=checkpoint_publisher,
                publish_remote=(attempted % CHECKPOINT_PUBLISH_INTERVAL == 0))
            print(f"processed={len(rows)}/{len(universe)} status={row['status']}", flush=True)
    except (DataError, ValueError, KeyError) as exc:
        meta['blocker'] = str(exc) if isinstance(exc, DataError) else 'invalid official data or configuration'
        meta['blocker_kind'] = (
            'transient_transport'
            if isinstance(exc, DataError) and getattr(exc, 'kind', None) == 'transient_transport'
            else 'fatal')
        meta['retry_transient_initial'] = bool(
            meta['blocker_kind'] == 'transient_transport'
            and meta.get('universe_verified') is not True
            and api.calls > 0 and checkpoint_path is None)
    finally:
        meta.update({'batch_attempted': locals().get('attempted', 0),
            'preflight_excluded_skipped': locals().get('preflight_skipped', 0),
            'checkpoint_source': checkpoint_source,
            'previously_processed_symbols': previously_processed,
            'api_calls':api.calls, 'cache_hits':api.cache_hits,
            'download_bytes':api.bytes, 'runtime_seconds':round(time.monotonic()-start,2),
            'cache_bytes':sum(p.stat().st_size for p in Path(args.cache).glob('*.json'))})
        if checkpoint_path is not None:
            atomic_json(Path(args.cache) / 'exclusion-registry.json', registry)
        completed_now = {r['code'] for r in rows
                         if r.get('code') and not r.get('query_failed')}
        meta['processed_symbols'] = len(completed_now)
        meta['failed_symbols'] = sorted({r['code'] for r in rows
                                         if r.get('code') and r.get('query_failed')})
        meta['completed_symbols'] = sorted(completed_now)
        meta['unprocessed'] = max(0, meta.get('universe_total', 0) - len(completed_now))
        meta['newly_processed_symbols'] = max(0, len(completed_now) - previously_processed)
        current_codes = {r['code'] for r in rows if r.get('code')}
        meta['newly_attempted_symbols'] = len(current_codes - previous_codes)
        meta['retried_symbols'] = sum(
            bool(row.get('query_failed')
                 and row.get('retry_attempts', 0) > previous_retries.get(row['code'], 0))
            for row in rows
        )
        previous_no_progress = meta.get('consecutive_no_progress_batches', 0)
        meta['consecutive_no_progress_batches'] = (
            0 if (meta['newly_processed_symbols'] or meta['newly_attempted_symbols']
                  or meta['retried_symbols']) else previous_no_progress + 1)
        export(args.output, rows, meta)
        if checkpoint_path is not None:
            checkpoint_value = make_checkpoint(meta, rows,
                created_at=session_created_at or meta.get('session_created_at'))
            atomic_json(checkpoint_path, checkpoint_value)
            atomic_json(Path(args.output) / 'screening-checkpoint.json', checkpoint_value)
        Path(args.output, 'execution.log').write_text(json.dumps(meta, ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(meta, ensure_ascii=False))
    print(f"Screening session ID: {meta.get('screening_session_id', 'unavailable')}")
    print(f"Data reference date: {meta.get('as_of', 'unavailable')}")
    print(f"Continuation batch: {meta.get('continuation_count', 0) + 1}")
    print(f"Total eligible symbols: {meta.get('total_eligible_symbols', 0)}")
    print(f"Previously processed symbols: {meta.get('previously_processed_symbols', 0)}")
    print(f"Newly processed symbols: {meta.get('newly_processed_symbols', 0)}")
    print(f"Remaining symbols: {meta.get('unprocessed', 'unknown')}")
    print(f"Checkpoint source: {meta.get('checkpoint_source', 'unavailable')}")
    print(f"Screening status: {'partial' if meta.get('partial') else 'complete'}")
    return 2 if meta.get('blocker') else 0


if __name__ == '__main__':
    raise SystemExit(main())
