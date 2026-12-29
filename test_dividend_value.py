"""Synthetic rule tests; these fixtures are NOT market screening results."""
import copy
from datetime import date, datetime, timezone
import hashlib
import json
import os
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from dividend_value.data import (PublicData, DataError, KIS, DART, PRICE, normalize_dividend,
                                 normalize_financial, parse_master, WIDTHS)
from dividend_value.rules import evaluate, tax_quantity
from dividend_value.screen import (
    export, main, screen_stock, months_ago, preflight_exclusion,
    persist_checkpoint_progress,
)
from dividend_value.checkpoint import make_checkpoint, validate_checkpoint
from dividend_value.recover_oneoff import build_once


def fixture():
    return {'code':'000001', 'corp_code':'00000001', 'name':'synthetic',
        'share_class':'common', 'as_of':'2026-10-30', 'expected_fiscal_year':2025,
        'close':10000, 'risk_verified':True, 'risk_flagged':False,
        'annual':[{'year':y, 'scope':'CFS_PARENT', 'unit':'KRW', 'income':100,
            'equity_open':1000, 'equity':1000, 'ocf':120, 'cash_dps':500,
            'cash_dividends':50, 'total_taxable_annual_dps':500} for y in range(2021,2026)],
        'latest_balance':{'equity_total':1000,'liabilities':500,'capital':100,
                          'unit':'KRW','scope':'CFS_PARENT','latest_disclosure_verified':True},
        'valuation':{'per':6.67,'pbr':0.83,'eps':1500,'bps':12000},
        'avg_turnover_20d':100000000}


class RulesTests(unittest.TestCase):
    def test_all_rules_pass_with_verified_synthetic_evidence(self):
        r = evaluate(fixture(), strategy_nav=4000000)
        self.assertEqual(r['status'],'PASS')
        self.assertEqual(r['metrics']['initial_budget'],120000)
        self.assertEqual(r['metrics']['estimated_buy_qty'],12)
        self.assertEqual(r['metrics']['history_method'],'five_years')

    def test_history_or_high_yield_does_not_waive_other_rules(self):
        f=fixture()
        f['annual'][0]['cash_dps']=0
        for a in f['annual'][-3:]: a['cash_dps']=800
        r=evaluate(f)
        self.assertEqual(r['status'],'PASS')
        self.assertEqual(r['metrics']['history_method'],'high_yield')
        f['annual'][0]['income']=-1
        self.assertEqual(evaluate(f)['status'],'FAIL')

    def test_reported_cash_dividend_needs_no_manual_classification(self):
        f=fixture()
        for a in f['annual']:
            a['cash_dps']=300
            a['total_taxable_annual_dps']=1000
        r=evaluate(f)
        self.assertFalse(r['checks']['dividend_yield'])
        self.assertEqual(r['metrics']['tax_quantity']['max_total_qty'],7)
        f['annual'][-1].pop('cash_dps')
        self.assertIsNone(evaluate(f)['metrics']['base_dividend'])

    def test_clearly_corrupt_reported_dps_is_not_used(self):
        f=fixture()
        f['annual'][-1]['cash_dps']=1000000000
        f['annual'][-1]['total_taxable_annual_dps']=1000000000
        r=evaluate(f)
        self.assertEqual(r['status'],'REVIEW')
        self.assertIsNone(r['metrics']['base_dividend'])
        self.assertIsNone(r['metrics']['tax_quantity'])

    def test_exact_30_percent_cut_is_rejected(self):
        f=fixture()
        f['annual'][-2]['cash_dps']=1000
        f['annual'][-1]['cash_dps']=700
        self.assertFalse(evaluate(f)['checks']['no_30pct_cut'])
        f['annual'][-1]['cash_dps']=700.01
        self.assertTrue(evaluate(f)['checks']['no_30pct_cut'])

    def test_kis_valuation_threshold_fails_and_missing_is_review(self):
        f=fixture(); f['valuation']['per']=11
        self.assertEqual(evaluate(f)['status'],'FAIL')
        f=fixture(); f['valuation']['per']=None; f['valuation']['eps']=None
        self.assertEqual(evaluate(f)['status'],'REVIEW')

    def test_share_class_and_valuation_period_metadata_are_not_gates(self):
        f=fixture(); f['share_class']='preferred'
        f['valuation'].update(basis_verified=False, basis='unknown',
                              price_date='2099-01-01', share_class='common')
        self.assertEqual(evaluate(f)['status'],'PASS')

    def test_missing_risk_cannot_pass_but_audit_is_not_evaluated(self):
        f=fixture(); f.pop('risk_verified')
        self.assertEqual(evaluate(f)['status'],'REVIEW')
        r=evaluate(fixture())
        self.assertNotIn('audit',r['checks'])

    def test_mixed_accounting_scope_is_not_a_gate(self):
        f=fixture(); f['annual'][0]['scope']='OFS'
        self.assertEqual(evaluate(f)['status'],'PASS')

    def test_strict_tax_boundary_existing_holdings_and_no_float_rounding(self):
        self.assertEqual(tax_quantity(1000)['max_total_qty'],7)
        self.assertEqual(tax_quantity(500,14)['additional_qty'],0)
        self.assertEqual(tax_quantity(500)['max_total_qty'],14)
        self.assertEqual(tax_quantity(100)['max_total_qty'],71)
        self.assertIsNone(tax_quantity(None))
        with self.assertRaises(ValueError): tax_quantity(100,-1)

    def test_known_failure_remains_fail_when_other_data_missing(self):
        f=fixture(); f['annual']=[]; f['avg_turnover_20d']=0
        self.assertEqual(evaluate(f)['status'],'FAIL')


class DataTests(unittest.TestCase):
    def test_allowlist_blocks_all_order_and_account_requests(self):
        with tempfile.TemporaryDirectory() as d:
            session=Mock(); api=PublicData(d,session=session,interval=0)
            for method,path in [('POST','/uapi/domestic-stock/v1/trading/order-cash'),
                                ('GET','/uapi/domestic-stock/v1/trading/inquire-balance')]:
                with self.assertRaises(DataError):
                    api.request(method,'https://openapi.koreainvestment.com:9443'+path)
            session.request.assert_not_called()

    def test_token_post_retries_connect_timeout_once_then_returns_token(self):
        with tempfile.TemporaryDirectory() as d, patch.dict('os.environ', {
                'KIS_APP_KEY':'fake-key', 'KIS_APP_SECRET':'fake-secret'}), \
             patch('dividend_value.data.time.sleep'):
            import requests
            session = Mock()
            token = Mock(status_code=200, content=b'{}')
            token.json.return_value = {'access_token': 'fake-access-token'}
            quote = Mock(status_code=200, content=b'{}')
            quote.json.return_value = {'rt_cd': '0'}
            session.request.side_effect = [
                requests.exceptions.ConnectTimeout('connect'), token, quote]
            api = PublicData(d, session=session, interval=0)
            self.assertEqual(api.kis(PRICE, {}), {'rt_cd': '0'})
            self.assertEqual(session.request.call_count, 3)
            self.assertEqual(session.request.call_args_list[0].kwargs['timeout'], (20, 60))
            self.assertEqual(session.request.call_args_list[1].kwargs['timeout'], (20, 60))

    def test_token_post_read_timeout_http_errors_and_ambiguous_connection_are_not_retried(self):
        import requests
        failures = [
            requests.exceptions.ReadTimeout('read'),
            Mock(status_code=403, content=b''),
            Mock(status_code=500, content=b''),
            requests.exceptions.ConnectionError('ambiguous connection failure'),
        ]
        for failure in failures:
            with self.subTest(error=type(failure).__name__), \
                 tempfile.TemporaryDirectory() as d, \
                 patch('dividend_value.data.time.sleep'):
                session = Mock()
                if isinstance(failure, Mock):
                    session.request.return_value = failure
                else:
                    session.request.side_effect = failure
                api = PublicData(d, session=session, interval=0)
                with self.assertRaises(DataError) as caught:
                    api.request('POST', KIS + '/oauth2/tokenP', json={})
                self.assertEqual(session.request.call_count, 1)
                self.assertEqual(caught.exception.kind, 'fatal')

    def test_token_post_retries_explicit_new_connection_error(self):
        import requests
        from urllib3.exceptions import NewConnectionError
        with tempfile.TemporaryDirectory() as d, patch('dividend_value.data.time.sleep'):
            session = Mock()
            success = Mock(status_code=200, content=b'ok')
            failure = requests.exceptions.ConnectionError(
                NewConnectionError(None, 'connection was not established'))
            session.request.side_effect = [failure, success]
            api = PublicData(d, session=session, interval=0)
            self.assertIs(api.request('POST', KIS + '/oauth2/tokenP', json={}), success)
            self.assertEqual(session.request.call_count, 2)

    def test_token_post_invalid_json_is_fatal_and_not_retried(self):
        with tempfile.TemporaryDirectory() as d, patch('dividend_value.data.time.sleep'):
            session = Mock()
            response = Mock(status_code=200, content=b'not-json')
            response.json.side_effect = ValueError('response body omitted')
            session.request.return_value = response
            api = PublicData(d, session=session, interval=0)
            with self.assertRaises(DataError) as caught:
                api._json(api.request('POST', KIS + '/oauth2/tokenP', json={}), 'KIS_TOKEN')
            self.assertEqual(caught.exception.kind, 'fatal')
            self.assertIn('[KIS_TOKEN InvalidJSON]', str(caught.exception))
            self.assertEqual(session.request.call_count, 1)

    def test_get_kis_and_dart_retry_connect_timeout_429_and_502(self):
        import requests
        for url in (KIS + PRICE, DART + '/company.json'):
            with self.subTest(target='KIS_GET' if url.startswith(KIS) else 'DART_GET'), \
                 tempfile.TemporaryDirectory() as d, \
                 patch('dividend_value.data.time.sleep'):
                session = Mock()
                rate_limited = Mock(status_code=429, content=b'')
                server_error = Mock(status_code=502, content=b'')
                success = Mock(status_code=200, content=b'ok')
                session.request.side_effect = [
                    requests.exceptions.ConnectTimeout('connect'),
                    rate_limited, server_error, success]
                api = PublicData(d, session=session, interval=0)
                self.assertIs(api.request('GET', url), success)
                self.assertEqual(session.request.call_count, 4)
                self.assertEqual(session.request.call_args_list[0].kwargs['timeout'], (20, 60))

    def test_safe_transport_errors_never_include_url_query_or_dart_key(self):
        import requests
        secret = 'DART-VERY-SECRET-KEY'
        with tempfile.TemporaryDirectory() as d, \
             patch.dict('os.environ', {'DART_API_KEY':secret}), \
             patch('dividend_value.data.time.sleep'):
            session = Mock()
            session.request.side_effect = requests.exceptions.ConnectTimeout(
                'https://opendart.fss.or.kr/api/company.json?crtfc_key=' + secret)
            api = PublicData(d, session=session, interval=0)
            with self.assertRaises(DataError) as caught:
                api.request('GET', DART + '/company.json',
                            params={'corp_code':'0001', 'crtfc_key':secret})
            message = str(caught.exception)
            self.assertIn('[DART_GET ConnectTimeout]', message)
            self.assertNotIn(secret, message)
            self.assertNotIn('opendart', message.lower())
            self.assertNotIn('crtfc_key', message)
            self.assertEqual(session.request.call_count, 4)
            self.assertEqual(caught.exception.kind, 'transient_transport')

    def test_final_kis_token_transport_error_has_only_safe_label(self):
        import requests
        with tempfile.TemporaryDirectory() as d, \
             patch('dividend_value.data.time.sleep'), \
             patch.dict('os.environ', {'KIS_APP_KEY':'APP-SECRET','KIS_APP_SECRET':'APP-PRIVATE'}):
            session = Mock()
            session.request.side_effect = requests.exceptions.ConnectTimeout(
                'https://openapi.koreainvestment.com:9443/oauth2/tokenP')
            api = PublicData(d, session=session, interval=0)
            with self.assertRaises(DataError) as caught:
                api.request('POST', KIS + '/oauth2/tokenP',
                            json={'appkey':'APP-SECRET','appsecret':'APP-PRIVATE'})
            self.assertIn('[KIS_TOKEN ConnectTimeout]', str(caught.exception))
            self.assertNotIn('APP-SECRET', str(caught.exception))
            self.assertNotIn('APP-PRIVATE', str(caught.exception))
            self.assertEqual(session.request.call_count, 3)
            self.assertEqual(caught.exception.kind, 'transient_transport')

    def test_initial_transient_failure_marks_retry_without_replacing_restored_checkpoint(self):
        with tempfile.TemporaryDirectory() as d, patch.dict('os.environ', {
                'KIS_APP_KEY':'fake','KIS_APP_SECRET':'fake','DART_API_KEY':'fake'}):
            cache = Path(d, 'cache')
            cache.mkdir()
            remote_checkpoint = cache / 'remote-screening-checkpoint.json'
            original = b'{"session_id":"existing-session","completion_status":"INCOMPLETE"}'
            remote_checkpoint.write_bytes(original)
            client = Mock()
            client.calls, client.cache_hits, client.bytes = 1, 0, 0
            client.daily.side_effect = DataError(
                'official API transport failure [KIS_TOKEN ConnectTimeout]',
                kind='transient_transport')
            with patch('dividend_value.screen.PublicData', return_value=client):
                self.assertEqual(main(['--output', str(Path(d,'out')),
                                       '--cache', str(cache)]), 2)
            meta = json.loads(Path(d, 'out', 'run_metadata.json').read_text())
            self.assertEqual(meta['blocker_kind'], 'transient_transport')
            self.assertTrue(meta['retry_transient_initial'])
            self.assertFalse(meta['universe_verified'])
            self.assertEqual(meta['api_calls'], 1)
            self.assertEqual(remote_checkpoint.read_bytes(), original)
            self.assertFalse(Path(d, 'out', 'screening-checkpoint.json').exists())

    def test_financial_cutoff_and_interim_not_annualized(self):
        row={'rcept_no':'20260901000001','account_id':'ifrs-full_ProfitLossAttributableToOwnersOfParent',
             'sj_div':'IS','thstrm_amount':'30','thstrm_add_amount':'90',
             'bsns_year':'2026','reprt_code':'11014'}
        self.assertIsNone(normalize_financial([row],'CFS',2026,'11014','2026-08-31'))
        r=normalize_financial([row],'CFS',2026,'11014','2026-10-30')
        self.assertNotIn('income',r)

    def test_master_uses_share_class_and_official_exclusion_flags(self):
        for market in ('kospi','kosdaq'):
            values=[' ' * w for w in WIDTHS[market]]
            values[0]='ST'
            for i in ((34,35,36) if market=='kospi' else (29,30,31)): values[i]='N'
            values[54 if market=='kospi' else 49]='1'
            row='005935   KR7005931001삼성전자우'+''.join(values)
            stock=parse_master(row,market)[0]
            self.assertEqual(stock['code'],'005935')
            self.assertEqual(stock['share_class'],'preferred')
            self.assertTrue(stock['risk_verified'])
            values[0]='RT'
            self.assertEqual(parse_master('005935   KR7005931001삼성전자우'+''.join(values),market)[0]['exclusion'],'REIT')

    def test_failed_fetch_not_cached_and_success_versioned_without_key(self):
        with tempfile.TemporaryDirectory() as d, patch.dict('os.environ',{'DART_API_KEY':'super-secret'}):
            api=PublicData(d, interval=0)
            with patch.object(api,'request',side_effect=DataError('failed')):
                with self.assertRaises(DataError): api.dart('alotMatter.json',{'corp_code':'1'},version='v1')
            self.assertFalse(list(Path(d).glob('*.json')))
            response=Mock(); response.json.return_value={'status':'000','list':[]}
            with patch.object(api,'request',return_value=response) as req:
                api.dart('alotMatter.json',{'corp_code':'1'},version='v1')
                api.dart('alotMatter.json',{'corp_code':'1'},version='v1')
                self.assertEqual(req.call_count,1)
            self.assertNotIn('super-secret',''.join(p.read_text() for p in Path(d).glob('*.json')))

    def test_dividend_rows_are_automatic_and_class_agnostic(self):
        base={'rcept_no':'20260312000001','stlm_dt':'2025-12-31'}
        rows=[{**base,'se':'주당 현금배당금(원)','stock_knd':'보통주','thstrm':'500'},
              {**base,'se':'주당 현금배당금(원)','stock_knd':'우선주','thstrm':'550'},
              {**base,'se':'현금배당금총액(백만원)','stock_knd':'-','thstrm':'10'}]
        result=normalize_dividend(rows,2025,'2026-10-30')
        self.assertEqual(result['cash_dps'],500)
        self.assertEqual(result['total_taxable_annual_dps'],500)
        self.assertEqual(result['cash_dividends'],10000000)
        self.assertEqual(normalize_dividend(rows,2025,'2026-01-01'),{})

    def test_export_counts_no_thirty_stock_truncation_and_html_escape(self):
        with tempfile.TemporaryDirectory() as d:
            rows=[evaluate(dict(fixture(), code=str(i),name='<script>')) for i in range(31)]
            export(d,rows,{'universe_total':31,'universe_verified':True})
            meta=json.loads(Path(d,'run_metadata.json').read_text())
            self.assertEqual(meta['counts']['PASS'],31)
            self.assertFalse(meta['partial'])
            self.assertEqual(len(Path(d,'candidates.csv').read_text(encoding='utf-8-sig').splitlines()),32)

    def test_missing_secrets_produces_blocked_result_without_network(self):
        with tempfile.TemporaryDirectory() as d, patch.dict('os.environ',{},clear=True), \
             patch.object(PublicData,'request') as request:
            result=main(['--output',d,'--cache',str(Path(d,'cache'))])
            self.assertEqual(result,2)
            request.assert_not_called()
            meta=json.loads(Path(d,'run_metadata.json').read_text())
            self.assertTrue(meta['partial'])
            self.assertIn('DART_API_KEY',meta['blocker'])
            self.assertIsNone(meta['as_of'])

    def test_batch_resume_retries_failure_without_duplicate_successes(self):
        with tempfile.TemporaryDirectory() as d, patch.dict('os.environ',{
                'KIS_APP_KEY':'fake','KIS_APP_SECRET':'fake','DART_API_KEY':'fake'}):
            client=Mock()
            client.calls=client.cache_hits=client.bytes=0
            client.daily.return_value=[{'date':'2026-10-30','close':100,'turnover':100}]
            client.market_master.return_value=[{'code':'000001'},{'code':'000002'}]
            client.corp_codes.return_value={}
            args=['--output',d,'--cache',str(Path(d,'cache')),'--max-symbols','1']
            # Freeze the historical market clock: the fixture Oct-30
            # session must not expire simply as the real calendar advances.
            def frozen_now(tz=None):
                value=datetime(2026,11,3,17,0,tzinfo=ZoneInfo('Asia/Seoul'))
                return value.astimezone(tz) if tz else value.replace(tzinfo=None)
            with patch('dividend_value.screen.datetime') as fake_clock, \
                 patch('dividend_value.screen.PublicData',return_value=client), \
                 patch('dividend_value.screen.screen_stock',return_value=fixture()) as screen:
                fake_clock.now.side_effect = frozen_now
                main(args)
                self.assertEqual(screen.call_count,1)
                # Second stock fails, then the next resume retries exactly it.
                screen.side_effect=DataError('failure')
                main(args)
                screen.side_effect=None
                screen.return_value=dict(fixture(),code='000002')
                main(args)
                rows=json.loads(Path(d,'screening_details.json').read_text(encoding='utf-8'))
                self.assertEqual([r['code'] for r in rows],['000001','000002'])
                self.assertFalse(any(r.get('query_failed') for r in rows))
                self.assertEqual(screen.call_count,3)

    def test_persistent_checkpoint_resumes_remaining_symbols_to_completion(self):
        with tempfile.TemporaryDirectory() as d, patch.dict('os.environ', {
                'KIS_APP_KEY':'fake','KIS_APP_SECRET':'fake','DART_API_KEY':'fake'}):
            root=Path(d)
            cache=root/'cache'
            as_of='2026-10-30'
            universe=[{'code':f'{i:06d}'} for i in range(1,4)]
            config=Path(__file__).parent/'dividend_value'/'config.json'
            config_hash=hashlib.sha256(config.read_bytes()).hexdigest()
            universe_fingerprint=hashlib.sha256(
                json.dumps(universe,sort_keys=True,separators=(',',':')).encode()).hexdigest()
            signature=hashlib.sha256(json.dumps(
                [as_of,config_hash,None,{},universe],sort_keys=True).encode()).hexdigest()
            first=evaluate(dict(fixture(),code='000001'))
            first['query_complete']=True
            first['checkpoint_processed_at']='2026-11-03T08:00:00+00:00'
            created=datetime(2026,11,3,8,0,tzinfo=timezone.utc).isoformat()
            meta={'screening_session_id':signature,'as_of':as_of,
                'universe_fingerprint':universe_fingerprint,'universe_total':3,
                'scope_target_total':3,'continuation_count':10,
                'session_created_at':created,'consecutive_no_progress_batches':2}
            cache.mkdir()
            (cache/'remote-screening-checkpoint.json').write_text(json.dumps(
                make_checkpoint(meta,[first],created_at=created)))
            client=Mock()
            client.calls=client.cache_hits=client.bytes=0
            client.daily.return_value=[{'date':as_of,'close':100,'turnover':100}]
            client.market_master.return_value=universe
            client.corp_codes.return_value={}
            args=['--output',str(root/'out'),'--cache',str(cache),'--max-symbols','1']
            def frozen_now(tz=None):
                value=datetime(2026,11,3,17,0,tzinfo=ZoneInfo('Asia/Seoul'))
                return value.astimezone(tz) if tz else value.replace(tzinfo=None)
            with patch('dividend_value.screen.datetime') as fake_clock, \
                 patch('dividend_value.screen.PublicData',return_value=client), \
                 patch('dividend_value.screen.screen_stock',
                       side_effect=lambda api,stock,*rest: dict(fixture(),code=stock['code'])) as screen:
                fake_clock.now.side_effect=frozen_now
                self.assertEqual(main(args),0)
                partial=json.loads((root/'out'/'run_metadata.json').read_text())
                self.assertTrue(partial['partial'])
                self.assertEqual(partial['previously_processed_symbols'],1)
                self.assertEqual(partial['continuation_count'],0)
                self.assertEqual(partial['newly_processed_symbols'],1)
                self.assertEqual(partial['unprocessed'],1)
                self.assertEqual([call.args[1]['code'] for call in screen.call_args_list],
                                 ['000002'])
                self.assertEqual(main(args),0)
                complete=json.loads((root/'out'/'run_metadata.json').read_text())
                rows=json.loads((root/'out'/'screening_details.json').read_text())
                self.assertFalse(complete['partial'])
                self.assertEqual(complete['processed_symbols'],3)
                self.assertEqual(complete['unprocessed'],0)
                self.assertEqual([row['code'] for row in rows],
                                 ['000001','000002','000003'])
                self.assertEqual(screen.call_count,2)

    def test_exhausted_symbol_retries_do_not_starve_later_symbols(self):
        with tempfile.TemporaryDirectory() as d, patch.dict('os.environ', {
                'KIS_APP_KEY':'fake','KIS_APP_SECRET':'fake','DART_API_KEY':'fake'}):
            root=Path(d)
            cache=root/'cache'
            now=datetime.now(ZoneInfo('Asia/Seoul'))
            as_of=now.date().isoformat()
            universe=[{'code':f'{i:06d}'} for i in range(1,4)]
            config=Path(__file__).parent/'dividend_value'/'config.json'
            config_hash=hashlib.sha256(config.read_bytes()).hexdigest()
            universe_fingerprint=hashlib.sha256(
                json.dumps(universe,sort_keys=True,separators=(',',':')).encode()).hexdigest()
            signature=hashlib.sha256(json.dumps(
                [as_of,config_hash,None,{},universe],sort_keys=True).encode()).hexdigest()
            failed={'code':'000001','status':'REVIEW','query_failed':True,
                    'retry_attempts':3,'reasons':['UNVERIFIED:fixture']}
            created=now.astimezone(timezone.utc).isoformat()
            meta={'screening_session_id':signature,'as_of':as_of,
                'universe_fingerprint':universe_fingerprint,'universe_total':3,
                'scope_target_total':3,'continuation_count':1,
                'session_created_at':created,'partial':True,'unprocessed':3,
                'query_failed':1}
            cache.mkdir()
            (cache/'remote-screening-checkpoint.json').write_text(json.dumps(
                make_checkpoint(meta,[failed],created_at=created)))
            client=Mock()
            client.calls=client.cache_hits=client.bytes=0
            client.daily.return_value=[{'date':as_of,'close':100,'turnover':100}]
            client.market_master.return_value=universe
            client.corp_codes.return_value={}
            args=['--output',str(root/'out'),'--cache',str(cache),'--max-symbols','1',
                  '--continuation-count','1','--max-failure-retries','3']
            with patch('dividend_value.screen.PublicData',return_value=client), \
                 patch('dividend_value.screen.screen_stock',
                       side_effect=lambda api,stock,*rest: dict(fixture(),code=stock['code'])) as screen:
                self.assertEqual(main(args),0)
            rows=json.loads((root/'out'/'screening_details.json').read_text())
            meta=json.loads((root/'out'/'run_metadata.json').read_text())
            self.assertEqual([call.args[1]['code'] for call in screen.call_args_list],
                             ['000002'])
            self.assertEqual([row['code'] for row in rows],['000001','000002'])
            self.assertEqual(meta['failed_symbols'],['000001'])
            self.assertEqual(meta['unprocessed'],2)

    def test_master_extracts_official_listing_date(self):
        for market, listing_index in (('kospi', 49), ('kosdaq', 44)):
            values=[' ' * w for w in WIDTHS[market]]
            values[0]='ST'
            for index in ((34,35,36) if market == 'kospi' else (29,30,31)):
                values[index]='N'
            values[listing_index]='20260109'
            stock=parse_master('000001   KR7000001000가상주식'+''.join(values),market)[0]
            self.assertEqual(stock['listing_date'], '2026-01-09')
            self.assertTrue(stock['listing_date_verified'])

    def test_persistent_exclusion_registry_skips_unchanged_and_rechecks_changed_master(self):
        stock={'code':'000001','isin':'KR7000001000','master_group':'ST','share_class':'common',
            'exclusion':'ETF/ETN','risk_verified':True,'risk_flagged':False,'listing_date':'2020-01-01'}
        registry={'version':1,'items':{}}
        self.assertEqual(preflight_exclusion(stock,'2026-11-17',registry),'ETF/ETN')
        self.assertEqual(preflight_exclusion(stock,'2026-11-24',registry),'ETF/ETN')
        changed=dict(stock,exclusion=None,master_group='ST')
        self.assertIsNone(preflight_exclusion(changed,'2026-11-24',registry))

    def test_persistent_ipo_exclusion_expires_after_seven_calendar_months(self):
        stock={'code':'000002','isin':'KR7000002000','master_group':'ST','share_class':'common',
            'exclusion':None,'risk_verified':True,'risk_flagged':False,'listing_date':'2026-05-01'}
        registry={'version':1,'items':{}}
        self.assertEqual(preflight_exclusion(stock,'2026-11-17',registry),'listed_less_than_7_calendar_months')
        self.assertIsNone(preflight_exclusion(stock,'2026-12-01',registry))

    def test_screen_rejects_recent_and_risky_stocks_before_any_api_call(self):
        api=Mock()
        stock={'code':'000001','name':'synthetic','exclusion':None,
            'risk_verified':True,'risk_flagged':False, 'review_reasons':[],
            'sources':[], 'listing_date':'2026-05-01'}
        self.assertEqual(months_ago(date(2026,11,9),7),date(2026,4,9))
        young=screen_stock(api,stock,{},'2026-11-09',{})
        self.assertEqual(young['exclusion'],'listed_less_than_7_calendar_months')
        risky=screen_stock(api,dict(stock,listing_date='2020-01-01',risk_flagged=True),{},'2026-11-09',{})
        self.assertEqual(risky['exclusion'],'suspended_liquidation_or_managed')
        missing=screen_stock(api,dict(stock,listing_date=None),{},'2026-11-09',{})
        self.assertIn('UNVERIFIED:listing_date',missing['review_reasons'])
        api.daily.assert_not_called()
        api.kis.assert_not_called()
        api.dart.assert_not_called()

    def test_oneoff_reuses_immutable_complete_universe_but_checks_pass_age(self):
        with tempfile.TemporaryDirectory() as d, patch.dict('os.environ', {'GITHUB_SHA':'a'*40}):
            root=Path(d)
            rows=[]
            master=[]
            for i in range(4408):
                code=f'{i:06d}'
                rows.append({'code':code,'status':'PASS' if i < 23 else 'EXCLUDED',
                    'query_complete':True,'query_failed':False,
                    'risk_verified':True,'risk_flagged':False,'exclusion':None,
                    'checks':{},'metrics':{}})
                master.append({'code':code,'listing_date':'2026-05-01' if i == 0 else '2020-01-01',
                    'listing_date_verified':True,'risk_verified':True,
                    'risk_flagged':False,'exclusion':None})
            meta={'as_of':'2026-11-09','executed_kst':'2026-11-10T12:02:00+09:00',
                  'universe_verified':True,'unprocessed':0,'query_failed':12,
                  'universe_total':4408,'counts':{'PASS':23,'REVIEW':41},
                  'partial':True}
            (root/'run_metadata.json').write_text(json.dumps(meta))
            (root/'screening_details.json').write_text(json.dumps(rows))
            api=Mock();api.market_master.return_value=master
            result=build_once(root, now=datetime(2026,11,10,14,10), api=api)
            self.assertTrue(result['partial'])
            self.assertEqual(result['source_sha'],'a'*40)
            self.assertEqual(len(result['candidates']),22)
            self.assertEqual(result['excluded_by_age_or_risk']['000000'], 'IPO_AGE_OR_RISK_NOT_ELIGIBLE')
            api.market_master.assert_called_once()
            with self.assertRaises(SystemExit):
                build_once(root, now=datetime(2026,11,11,10,0), api=api)

    def test_unverified_risk_is_review(self):
        f=fixture(); f['risk_verified']=False
        self.assertEqual(evaluate(f)['status'],'REVIEW')


class PublicationTests(unittest.TestCase):
    def complete_meta(self):
        return {'as_of':'2026-11-13','universe_total':2,'universe_verified':True,
            'partial':False,'validation_incomplete':False,'blocker':None,
            'unprocessed':0,'query_failed':0,
            'counts':{'PASS':1,'FAIL':1,'REVIEW':0,'EXCLUDED':0}}

    def test_only_fully_validated_complete_universe_is_publishable(self):
        from dividend_value.publish import publication_block_reason
        rows=[{'code':'000001','status':'PASS'}, {'code':'000002','status':'FAIL'}]
        with patch.dict('os.environ', {'GITHUB_SHA':'a'*40}):
            self.assertIsNone(publication_block_reason(
                self.complete_meta(), rows, datetime(2026,11,17,6,0)))

    def test_review_rows_do_not_block_fully_scanned_pass_publication(self):
        from dividend_value.publish import publication_block_reason
        meta=self.complete_meta()
        meta['validation_incomplete']=True
        meta['counts']['REVIEW']=1
        meta['counts']['FAIL']=0
        rows=[{'code':'000001','status':'PASS'}, {'code':'000002','status':'REVIEW'}]
        with patch.dict('os.environ', {'GITHUB_SHA':'a'*40}):
            self.assertIsNone(publication_block_reason(
                meta, rows, datetime(2026,11,17,6,0)))

    def test_review_count_and_row_status_must_match_metadata(self):
        from dividend_value.publish import publication_block_reason
        meta=self.complete_meta()
        meta['validation_incomplete']=True
        meta['counts']['REVIEW']=1
        meta['counts']['FAIL']=0
        rows=[{'code':'000001','status':'PASS'}, {'code':'000002','status':'REVIEW'}]
        with patch.dict('os.environ', {'GITHUB_SHA':'a'*40}):
            bad=copy.deepcopy(meta)
            bad['validation_incomplete']=False
            self.assertIsNotNone(publication_block_reason(
                bad, rows, datetime(2026,11,17,6,0)))
            self.assertIsNotNone(publication_block_reason(
                meta, [rows[0], {'code':'000002','status':'FAIL'}],
                datetime(2026,11,17,6,0)))

    def test_partial_or_failed_or_unprocessed_scan_is_never_published(self):
        from dividend_value.publish import publication_block_reason
        rows=[{'code':'000001','status':'PASS'}, {'code':'000002','status':'FAIL'}]
        with patch.dict('os.environ', {'GITHUB_SHA':'a'*40}):
            for field, value in [('partial',True),('query_failed',1),('unprocessed',1),
                                 ('universe_verified',False),('blocker','API unavailable')]:
                meta=self.complete_meta()
                meta[field]=value
                self.assertIsNotNone(publication_block_reason(
                    meta, rows, datetime(2026,11,17,6,0)), field)

    def test_blocked_scan_does_not_publish_a_partial_checkpoint(self):
        from dividend_value.publish import main as publish_main
        with tempfile.TemporaryDirectory() as d, patch.dict(
                'os.environ', {'GITHUB_SHA':'a'*40}):
            previous=os.getcwd()
            try:
                os.chdir(d)
                root=Path('results/dividend-value')
                root.mkdir(parents=True)
                (root/'run_metadata.json').write_text(json.dumps({
                    'as_of':'2026-11-17',
                    'partial':True,'blocker':'official API unavailable',
                    'universe_verified':False,'universe_total':0,
                    'unprocessed':0,'query_failed':0,
                    'counts':{'PASS':0,'FAIL':0,'REVIEW':0,'EXCLUDED':0},
                }))
                (root/'screening_details.json').write_text('[]')
                with patch.object(sys, 'argv', ['publish']):
                    self.assertEqual(publish_main(),0)
                self.assertFalse(Path('signal-publish/partial-signals.json').exists())
            finally:
                os.chdir(previous)

    def test_existing_verified_partial_snapshot_can_be_promoted_for_recovery(self):
        from dividend_value.publish import promote_existing_snapshot
        existing = {
            'as_of':'2026-11-09','scan_date':'2026-11-10','source_sha':'oldsha',
            'partial':True,'one_off_partial':True,'universe_verified':True,'unprocessed':0,
            'query_failed':12,'candidates':[{'code':'000270','status':'PASS'},
                                           {'code':'000999','status':'REVIEW'}],
        }
        with tempfile.TemporaryDirectory() as d:
            path=Path(d,'signals.json')
            path.write_text(json.dumps(existing),encoding='utf-8')
            promoted=promote_existing_snapshot(path,datetime(2026,11,20,14,0),
                                               'newsha','run-id')
            self.assertEqual(promoted['scan_date'],'2026-11-10')
            self.assertEqual(promoted['promotion_date'],'2026-11-20')
            self.assertEqual(promoted['recovery_allowed_date'],'2026-11-20')
            self.assertEqual(promoted['source_sha'],'oldsha')
            self.assertEqual(promoted['promotion_source_sha'],'newsha')
            self.assertEqual([r['code'] for r in promoted['candidates']],['000270'])

    def test_universe_count_mismatch_and_wrong_day_are_blocked(self):
        from dividend_value.publish import publication_block_reason
        with patch.dict('os.environ', {'GITHUB_SHA':'a'*40}):
            self.assertIsNotNone(publication_block_reason(
                self.complete_meta(), [{'code':'000001','status':'PASS'}],
                datetime(2026,11,17,6,0)))
            self.assertIsNone(publication_block_reason(
                self.complete_meta(),
                [{'code':'000001','status':'PASS'},{'code':'000002','status':'FAIL'}],
                datetime(2026,11,18,6,0)))


class IncrementalCheckpointTests(unittest.TestCase):
    def test_progress_is_atomic_and_recoverable_before_final_export(self):
        class Publisher:
            def __init__(self):
                self.calls = []

            def publish(self, branch, strategy, files):
                self.calls.append((branch, strategy, files))
                return 'published'

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            cache = root / '.screen-cache'
            results = root / 'results'
            publication = root / 'signal-publish'
            checkpoint_path = cache / 'checkpoint-session.json'
            registry_path = cache / 'exclusion-registry.json'
            rows = [
                {'code': '000001', 'status': 'PASS', 'query_complete': True},
                {'code': '000002', 'status': 'FAIL', 'query_complete': True},
                {'code': '000003', 'status': 'EXCLUDED', 'query_complete': True},
                {'code': '000004', 'status': 'REVIEW', 'query_failed': True,
                 'retry_attempts': 1},
            ]
            meta = {
                'screening_session_id': 'session',
                'as_of': '2026-12-22',
                'universe_fingerprint': 'fingerprint',
                'universe_total': 5,
                'total_eligible_symbols': 5,
                'screening_scope_eligible_symbols': 5,
                'universe_verified': True,
                'session_created_at': '2026-12-22T00:00:00+00:00',
                'checkpoint_updated_at': '2026-12-22T01:00:00+00:00',
                'previously_processed_symbols': 0,
                'continuation_count': 0,
                'consecutive_no_progress_batches': 0,
                'max_failure_retries': 1,
                'max_chain_runtime_minutes': 60,
                'max_chain_count': 1,
                'max_no_progress_batches': 2,
                'max_symbols': 1,
                'chain_started_at': '2026-12-22T00:00:00+00:00',
            }
            registry = {'version': 1, 'items': {'000003': {
                'reason': 'known exclusion', 'updated_as_of': '2026-12-22'}}}
            publisher = Publisher()
            progress = persist_checkpoint_progress(
                meta, rows, checkpoint_path, registry_path, registry,
                results, publication, publisher=publisher, publish_remote=True)

            saved = json.loads(checkpoint_path.read_text(encoding='utf-8'))
            valid, reason = validate_checkpoint(
                saved, session_id='session', as_of='2026-12-22',
                universe_fingerprint='fingerprint',
                universe_codes={f'{i:06d}' for i in range(1, 6)},
                now=datetime(2026, 12, 23, tzinfo=timezone.utc))
            self.assertIsNone(reason)
            self.assertIsNotNone(valid)
            self.assertEqual(saved['processed_symbols'], 3)
            self.assertEqual(saved['remaining_symbols'], 2)
            self.assertEqual(saved['failed_symbols'], ['000004'])
            self.assertEqual(saved['metadata']['max_symbols'], 1)
            self.assertEqual(saved['metadata']['max_chain_count'], 1)
            self.assertEqual(saved['metadata']['max_no_progress_batches'], 2)
            self.assertEqual({row['status'] for row in saved['rows']},
                             {'PASS', 'FAIL', 'EXCLUDED', 'REVIEW'})
            self.assertEqual(progress['counts']['PASS'], 1)
            self.assertTrue(progress['partial'])
            self.assertTrue((results / 'run_metadata.json').is_file())
            self.assertTrue((publication / 'partial-signals.json').is_file())
            self.assertEqual(json.loads(registry_path.read_text())['items']['000003']['reason'],
                             'known exclusion')
            self.assertEqual([call[:2] for call in publisher.calls], [
                ('dividend-partial-signals', 'partial'),
                ('dividend-screen-state', 'registry'),
            ])
            self.assertFalse(checkpoint_path.with_suffix('.tmp').exists())

    def test_atomic_json_replaces_checkpoint_without_leaving_temp_files(self):
        from dividend_value.data import atomic_json
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, 'checkpoint.json')
            atomic_json(path, {'processed_symbols': 1})
            atomic_json(path, {'processed_symbols': 2})
            self.assertEqual(json.loads(path.read_text())['processed_symbols'], 2)
            self.assertFalse(path.with_suffix('.tmp').exists())


if __name__=='__main__':
    unittest.main()
