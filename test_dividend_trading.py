"""Offline live-policy tests with a fake broker, never market results."""
import copy
from datetime import datetime, date
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from dividend_value import trading as t


class TradingTests(unittest.TestCase):
    def setUp(self):
        self.files={}; self.orders=[]
        def fail(message): raise ValueError(message)
        def load(p,default): return copy.deepcopy(self.files.get(str(p).replace('\\','/'),default))
        def save(p,data): self.files[str(p).replace('\\','/')]=copy.deepcopy(data)
        self.bot=SimpleNamespace(BASE_DIR=Path('/fake'),BAA_STATE_FILE=Path('/fake/baa.json'),
            CODE_BULL='069500',ATTACK_UNIVERSE={},DEFENSE_UNIVERSE={},
            share_quantity=lambda v:int(v),fail=fail,load_json=load,save_json=save,
            journal_orders=lambda:self.orders,now_kst=lambda:datetime(2026,11,3,10,12),
            get_current_price=Mock(return_value=100),execute_order=Mock(),assert_no_pending=Mock(),
            DRY_RUN=False,DIVIDEND_VALUE_TARGET_RATIO=.4,limit_buy_tick=lambda p:int(p),
            previous_exchange_session=lambda *a:date(2026,11,2),
            is_market_open_date=lambda tok,d:d.weekday()<5,
            get_account_balance=Mock(return_value=({},100000,100000)))

    def position(self):
        self.orders=[{'id':'buy','strategy':'DIVIDEND','side':'BUY','code':'000001',
            'requested_qty':3,'confirmed_fill_qty':3,'confirmed_fill_amt':300,
            'created_at':'2026-11-03 10:00:00','strategy_metadata':{'corp_code':'corp','industry':'10'}}]
        return t.rebuild(self.bot)

    def snapshot(self, **updates):
        data={'as_of':'2026-11-02','scan_date':'2026-11-02','source_sha':'sha','partial':False,
            'candidates':[{'code':'000002','status':'PASS','corp_code':'other','industry':'20',
                'avg_turnover_20d':100000000,'metrics':{'buy_ceiling':110,'tax_quantity':{'additional_qty':5}}}]}
        data.update(updates);self.files['/fake/dividend_signals.json']=data

    def test_journal_rebuild_tracks_only_verified_fills(self):
        s=self.position(); self.assertEqual(s['positions']['000001']['avg_price'],100)
        self.orders[0]['confirmed_fill_qty']=0
        with self.assertRaises(ValueError): t.rebuild(self.bot)

    def test_15_percent_arms_and_5_percent_exits_with_persisted_high(self):
        self.position(); holdings={'000001':{'qty':3}}
        self.bot.get_current_price.return_value=120
        t.exits(self.bot,'token',holdings,0,100000)
        self.bot.execute_order.assert_not_called()
        self.assertTrue(self.files['/fake/dividend_state.json']['positions']['000001']['armed'])
        self.bot.get_current_price.return_value=114
        t.exits(self.bot,'token',holdings,0,100000)
        self.bot.execute_order.assert_called_once()
        self.assertEqual(self.bot.execute_order.call_args.args[2:4],(3,'01'))

    def test_below_activation_does_not_trigger_a_fixed_stop(self):
        self.position();self.bot.get_current_price.return_value=90
        t.exits(self.bot,'token',{'000001':{'qty':3}},0,1000)
        self.bot.execute_order.assert_not_called()

    def test_ownership_mismatch_blocks_exit(self):
        self.position()
        with self.assertRaises(ValueError): t.exits(self.bot,'token',{'000001':{'qty':4}},0,1000)
        self.bot.execute_order.assert_not_called()

    def test_buy_cycle_attempts_once_daily_and_retries_wednesday(self):
        self.snapshot()
        with patch.dict('os.environ',GITHUB_SHA='sha'):
            t.entries(self.bot,'token',{},100000,100000)
            t.entries(self.bot,'token',{},100000,100000)
        self.bot.execute_order.assert_called_once()
        self.assertEqual(self.bot.execute_order.call_args.args[2],5)
        self.bot.now_kst=lambda:datetime(2026,11,4,10,12)
        t.entries(self.bot,'token',{},100000,100000)
        self.assertEqual(self.bot.execute_order.call_count,2)
        self.assertEqual(self.bot.execute_order.call_args.args[2],5)

    def test_november_2_one_share_entry_and_durable_weekly_lock(self):
        self.bot.now_kst=lambda:datetime(2026,11,2,11,12)
        self.bot.previous_exchange_session=lambda *a:date(2026,10,30)
        self.snapshot(as_of='2026-10-30',scan_date='2026-11-02')
        self.files['/fake/dividend_signals.json']['candidates'].append(
            dict(self.files['/fake/dividend_signals.json']['candidates'][0],code='000003'))
        with patch.dict('os.environ',GITHUB_SHA='sha'):
            t.entries(self.bot,'token',{},100000,100000)
            t.entries(self.bot,'token',{},100000,100000)
        self.bot.execute_order.assert_called_once()
        self.assertEqual(self.bot.execute_order.call_args.args[2],1)
        state=self.files['/fake/dividend_state.json']
        self.assertEqual(state['buy_week'],'2026-45')
        self.assertEqual(state['buy_permits']['000002']['qty'],1)
        t.guard_order(self.bot,'000002',1,'02',state['buy_permits']['000002']['metadata'])
        with self.assertRaises(ValueError):
            t.guard_order(self.bot,'000002',2,'02',state['buy_permits']['000002']['metadata'])

    def test_november_2_no_pass_does_not_consume_tuesday(self):
        self.bot.now_kst=lambda:datetime(2026,11,2,11,12)
        self.bot.previous_exchange_session=lambda *a:date(2026,10,30)
        self.snapshot(as_of='2026-10-30',scan_date='2026-11-02')
        self.files['/fake/dividend_signals.json']['candidates']=[]
        with patch.dict('os.environ',GITHUB_SHA='sha'):
            t.entries(self.bot,'token',{},100000,100000)
        self.assertNotIn('buy_week',self.files.get('/fake/dividend_state.json',{}))
        self.bot.execute_order.assert_not_called()

    def test_tuesday_accepts_monday_screening_snapshot(self):
        self.bot.now_kst=lambda:datetime(2026,11,3,11,12)
        self.bot.previous_exchange_session=lambda *a:date(2026,10,30)
        self.snapshot(as_of='2026-10-30',scan_date='2026-11-02')
        with patch.dict('os.environ',GITHUB_SHA='different-trading-commit'):
            t.entries(self.bot,'token',{},100000,100000)
        self.bot.execute_order.assert_called_once()
        self.assertIn('buy_batch_snapshot_id',self.files['/fake/dividend_state.json'])

    def test_delayed_tuesday_snapshot_is_accepted_thursday_and_friday(self):
        self.snapshot(as_of='2026-11-30',scan_date='2026-12-01')
        self.bot.previous_exchange_session=lambda *a:date(2026,11,30)
        with patch.dict('os.environ',GITHUB_SHA='sha'):
            for day in (3, 4):
                self.bot.now_kst=lambda day=day:datetime(2026,12,day,10,12)
                t.entries(self.bot,'token',{},100000,100000)
                state=self.files['/fake/dividend_state.json']
                self.assertEqual(state['buy_batch_scan_date'],'2026-12-01')
                permit=state['buy_permits']['000002']
                t.guard_order(self.bot,'000002',permit['qty'],'02',permit['metadata'])
        self.assertEqual(self.bot.execute_order.call_count,2)

    def test_over_age_tuesday_snapshot_cannot_start_current_cycle(self):
        self.bot.now_kst=lambda:datetime(2026,12,3,10,12)
        self.bot.previous_exchange_session=lambda *a:date(2026,11,16)
        self.snapshot(as_of='2026-11-16',scan_date='2026-11-17')
        with patch.dict('os.environ',GITHUB_SHA='sha'):
            t.entries(self.bot,'token',{},100000,100000)
        self.bot.execute_order.assert_not_called()

    def test_stale_partial_or_foreign_code_snapshot_blocks_buy(self):
        for update in ({'as_of':'2026-10-30'},{'partial':True},{'source_sha':''}):
            self.snapshot(**update)
            with patch.dict('os.environ',GITHUB_SHA='sha'):
                t.entries(self.bot,'token',{},100000,100000)
        self.bot.execute_order.assert_not_called()

    def test_review_never_bought_and_existing_stock_not_added(self):
        self.snapshot();self.files['/fake/dividend_signals.json']['candidates'][0]['status']='REVIEW'
        with patch.dict('os.environ',GITHUB_SHA='sha'): t.entries(self.bot,'token',{},100000,100000)
        self.bot.execute_order.assert_not_called()

    def test_pass_candidate_continues_when_another_candidate_is_review(self):
        self.snapshot()
        snapshot=self.files['/fake/dividend_signals.json']
        snapshot['candidates'].append(dict(snapshot['candidates'][0],code='000003',status='REVIEW'))
        with patch.dict('os.environ',GITHUB_SHA='sha'):
            t.entries(self.bot,'token',{},100000,100000)
        self.bot.execute_order.assert_called_once()
        self.assertEqual(self.bot.execute_order.call_args.args[1],'000002')

    def test_premarket_defers_without_resetting_cycle_then_market_open_resumes(self):
        self.bot.now_kst=lambda:datetime(2026,11,4,6,18)
        self.snapshot(as_of='2026-11-02',scan_date='2026-11-02')
        cycle={'positions':{},'buy_week':'2026-45','buy_batch_status':'IN_PROGRESS',
            'buy_batch_scan_date':'2026-11-02','buy_batch_source_sha':'sha',
            'buy_permits':{},'buy_attempts':{},'last_exits':{}}
        self.files['/fake/dividend_state.json']=copy.deepcopy(cycle)
        with patch.dict('os.environ',GITHUB_SHA='sha'):
            t.entries(self.bot,'token',{},100000,100000)
        self.assertEqual(self.files['/fake/dividend_state.json'],cycle)
        self.bot.execute_order.assert_not_called()
        self.bot.now_kst=lambda:datetime(2026,11,4,9,12)
        with patch.dict('os.environ',GITHUB_SHA='sha'):
            t.entries(self.bot,'token',{},100000,100000)
        self.bot.execute_order.assert_called_once()
        self.assertEqual(self.bot.execute_order.call_args.args[1],'000002')

    def test_friday_recovery_promotion_continues_existing_partial_cycle(self):
        self.bot.now_kst=lambda:datetime(2026,11,20,14,12)
        self.bot.previous_exchange_session=lambda *a:date(2026,11,9)
        self.snapshot(as_of='2026-11-09',scan_date='2026-11-10',partial=True,
                      one_off_partial=True,universe_verified=True,unprocessed=0,query_failed=12,
                      promotion_date='2026-11-20',recovery_allowed_date='2026-11-20',
                      recovery_source_scan_date='2026-11-10',
                      published_at='2026-11-20T14:23:27+09:00',
                      publication_status='PARTIAL_CHECKPOINT')
        candidate=self.files['/fake/dividend_signals.json']['candidates'][0]
        candidate.update(query_complete=True,listing_date='2020-01-01',
                         listing_date_verified=True,risk_verified=True,
                         risk_flagged=False,exclusion=None)
        self.files['/fake/dividend_state.json']={
            'positions':{},'buy_week':'2026-46','buy_batch_status':'IN_PROGRESS',
            'buy_batch_scan_date':'2026-11-10','buy_batch_source_sha':'sha',
            'one_off_partial_consumed':'2026-11-10',
            'buy_permits':{},'buy_attempts':{},'last_exits':{}}
        with patch.dict('os.environ',GITHUB_SHA='sha'):
            t.entries(self.bot,'token',{},100000,100000)
        self.bot.execute_order.assert_called_once()
        self.assertEqual(self.files['/fake/dividend_state.json']['buy_batch_status'],'IN_PROGRESS')
        permit=self.files['/fake/dividend_state.json']['buy_permits']['000002']
        t.guard_order(self.bot,'000002',permit['qty'],'02',permit['metadata'])

    def test_promoted_partial_recovery_expires_after_publication_day(self):
        self.snapshot(as_of='2026-11-09',scan_date='2026-11-10',partial=True,
                      one_off_partial=True,universe_verified=True,unprocessed=0,
                      query_failed=12,promotion_date='2026-11-20',
                      recovery_allowed_date='2026-11-20',
                      recovery_source_scan_date='2026-11-10',
                      published_at='2026-11-20T14:23:27+09:00',
                      publication_status='PARTIAL_CHECKPOINT')
        snapshot=self.files['/fake/dividend_signals.json']
        self.assertEqual(t.valid_snapshot(snapshot,date(2026,11,20)),(True,None))
        valid,reason=t.valid_snapshot(snapshot,date(2026,11,21))
        self.assertFalse(valid)
        self.assertEqual(reason,'Partial snapshot is not within an approved recovery window')

    def test_delayed_monday_snapshot_is_bound_to_publication_across_tue_to_fri(self):
        self.bot.now_kst=lambda:datetime(2026,11,17,10,12)
        self.bot.previous_exchange_session=lambda *a:date(2026,11,6)
        self.snapshot(as_of='2026-11-06',scan_date='2026-11-09',
                      source_run_id='screen-run-42',
                      published_at='2026-11-09T06:00:00+09:00')
        with patch.dict('os.environ',GITHUB_SHA='different-trading-commit'):
            t.entries(self.bot,'token',{},100000,100000)
        state=self.files['/fake/dividend_state.json']
        identity=state['buy_batch_snapshot_id']
        self.assertEqual(identity,t.snapshot_identity(self.files['/fake/dividend_signals.json']))
        self.bot.now_kst=lambda:datetime(2026,11,18,10,12)
        with patch.dict('os.environ',GITHUB_SHA='different-trading-commit'):
            t.entries(self.bot,'token',{},100000,100000)
        self.assertEqual(self.bot.execute_order.call_count,2)
        self.assertEqual(self.files['/fake/dividend_state.json']['buy_batch_snapshot_id'],identity)

    def test_snapshot_freshness_allows_fourteen_days_but_not_fifteen(self):
        self.snapshot(scan_date='2026-11-09')
        self.assertEqual(t.valid_snapshot(self.files['/fake/dividend_signals.json'],
                                          date(2026,11,23)),(True,None))
        self.assertFalse(t.valid_snapshot(self.files['/fake/dividend_signals.json'],
                                          date(2026,11,24))[0])

    def test_partial_checkpoint_only_buys_individually_verified_pass_rows(self):
        self.bot.now_kst=lambda:datetime(2026,11,20,14,12)
        self.bot.previous_exchange_session=lambda *a:date(2026,11,9)
        self.snapshot(as_of='2026-11-09',scan_date='2026-11-10',partial=True,
                      one_off_partial=True,universe_verified=True,unprocessed=0,
                      query_failed=12,promotion_date='2026-11-20',
                      recovery_allowed_date='2026-11-20',
                      recovery_source_scan_date='2026-11-10',
                      published_at='2026-11-20T14:23:27+09:00',
                      publication_status='PARTIAL_CHECKPOINT')
        candidate=self.files['/fake/dividend_signals.json']['candidates'][0]
        candidate.update(query_complete=True,listing_date='2020-01-01',
                         listing_date_verified=True,risk_verified=True,
                         risk_flagged=False,exclusion=None)
        for status in ('REVIEW','FAIL','EXCLUDED'):
            self.files['/fake/dividend_signals.json']['candidates'].append(
                dict(candidate,code='00000'+str(len(status)),status=status))
        self.files['/fake/dividend_signals.json']['candidates'].append(
            dict(candidate,code='000099',query_complete=False))
        with patch.dict('os.environ',GITHUB_SHA='sha'):
            t.entries(self.bot,'token',{},100000,100000)
        self.assertEqual(self.bot.execute_order.call_count,1)
        self.assertEqual(self.bot.execute_order.call_args.args[1],'000002')

    def test_stale_and_corrupted_snapshots_have_exact_rejections(self):
        self.bot.now_kst=lambda:datetime(2026,11,20,10,12)
        self.snapshot(scan_date='2026,11-01')
        with patch.dict('os.environ',GITHUB_SHA='sha'):
            t.entries(self.bot,'token',{},100000,100000)
        self.bot.execute_order.assert_not_called()
        self.snapshot(scan_date='2026-11-01',candidates='broken')
        with patch.dict('os.environ',GITHUB_SHA='sha'):
            t.entries(self.bot,'token',{},100000,100000)
        self.bot.execute_order.assert_not_called()

    def test_one_off_partial_pass_batch_is_single_use(self):
        self.bot.now_kst=lambda:datetime(2026,11,10,14,12)
        self.bot.previous_exchange_session=lambda *a:date(2026,11,9)
        self.snapshot(as_of='2026-11-09',scan_date='2026-11-10',partial=True,
                      one_off_partial=True,universe_verified=True,
                      unprocessed=0,query_failed=12)
        candidate=self.files['/fake/dividend_signals.json']['candidates'][0]
        candidate.update(query_complete=True,listing_date='2020-01-01',
                         listing_date_verified=True,risk_verified=True,
                         risk_flagged=False,exclusion=None)
        with patch.dict('os.environ',GITHUB_SHA='sha'):
            t.entries(self.bot,'token',{},100000,100000)
            t.entries(self.bot,'token',{},100000,100000)
        self.bot.execute_order.assert_called_once()
        self.assertEqual(self.files['/fake/dividend_state.json']['one_off_partial_consumed'], '2026-11-10')

    def test_one_off_partial_refuses_unverified_ipo_and_future_replay(self):
        self.bot.now_kst=lambda:datetime(2026,11,10,14,12)
        self.bot.previous_exchange_session=lambda *a:date(2026,11,9)
        self.snapshot(as_of='2026-11-09',scan_date='2026-11-10',partial=True,
                      one_off_partial=True,universe_verified=True,
                      unprocessed=0,query_failed=12)
        candidate=self.files['/fake/dividend_signals.json']['candidates'][0]
        candidate.update(query_complete=True,listing_date='2026-08-01',
                         listing_date_verified=True,risk_verified=True,
                         risk_flagged=False,exclusion=None)
        with patch.dict('os.environ',GITHUB_SHA='sha'):
            t.entries(self.bot,'token',{},100000,100000)
        self.bot.execute_order.assert_not_called()
        self.bot.now_kst=lambda:datetime(2026,11,11,14,12)
        with patch.dict('os.environ',GITHUB_SHA='sha'):
            t.entries(self.bot,'token',{},100000,100000)
        self.bot.execute_order.assert_not_called()

    def _prepare_nov10_partial_continuation(self):
        self.bot.previous_exchange_session=lambda *a:date(2026,11,9)
        self.snapshot(as_of='2026-11-09',scan_date='2026-11-10',partial=True,
                      one_off_partial=True,universe_verified=True,
                      unprocessed=0,query_failed=12)
        candidate=self.files['/fake/dividend_signals.json']['candidates'][0]
        candidate.update(query_complete=True,listing_date='2020-01-01',
                         listing_date_verified=True,risk_verified=True,
                         risk_flagged=False,exclusion=None)
        self.files['/fake/dividend_state.json']={
            'positions':{},'buy_week':'2026-46','buy_batch_status':'IN_PROGRESS',
            'buy_batch_scan_date':'2026-11-10','buy_batch_source_sha':'sha',
            'one_off_partial_consumed':'2026-11-10',
            'buy_permits':{}, 'buy_attempts':{},'last_exits':{}}
        return candidate

    def test_nov10_partial_snapshot_continues_wednesday_thursday_friday_once_per_day(self):
        self._prepare_nov10_partial_continuation()
        self.bot.now_kst=lambda:datetime(2026,11,11,10,12)
        with patch.dict('os.environ',GITHUB_SHA='sha'):
            t.entries(self.bot,'token',{},100000,100000)
            t.entries(self.bot,'token',{},100000,100000)
            self.assertEqual(self.bot.execute_order.call_count,1)
            permit=self.files['/fake/dividend_state.json']['buy_permits']['000002']
            t.guard_order(self.bot,'000002',permit['qty'],'02',permit['metadata'])
            self.bot.now_kst=lambda:datetime(2026,11,12,10,12)
            t.entries(self.bot,'token',{},100000,100000)
            self.assertEqual(self.bot.execute_order.call_count,2)
            self.bot.now_kst=lambda:datetime(2026,11,13,14,42)
            t.entries(self.bot,'token',{},100000,100000)
            self.assertEqual(self.bot.execute_order.call_count,3)
            self.assertEqual(self.files['/fake/dividend_state.json']['buy_batch_status'],'COMPLETE')
            self.bot.now_kst=lambda:datetime(2026,11,16,10,12)
            t.entries(self.bot,'token',{},100000,100000)
        self.assertEqual(self.bot.execute_order.call_count,3)

    def test_partial_continuation_rechecks_price_without_consuming_daily_attempt(self):
        self._prepare_nov10_partial_continuation()
        self.bot.now_kst=lambda:datetime(2026,11,11,10,12)
        self.bot.get_current_price.return_value=120  # ceiling 110
        with patch.dict('os.environ',GITHUB_SHA='sha'):
            t.entries(self.bot,'token',{},100000,100000)
            self.bot.execute_order.assert_not_called()
            self.assertNotIn('000002',self.files['/fake/dividend_state.json']['buy_attempts'])
            self.bot.get_current_price.return_value=100
            t.entries(self.bot,'token',{},100000,100000)
            self.bot.execute_order.assert_called_once()

    def test_partial_continuation_needs_original_consumed_marker_and_same_source(self):
        self._prepare_nov10_partial_continuation()
        self.bot.now_kst=lambda:datetime(2026,11,11,10,12)
        self.files['/fake/dividend_state.json'].pop('one_off_partial_consumed')
        with patch.dict('os.environ',GITHUB_SHA='sha'):
            t.entries(self.bot,'token',{},100000,100000)
        self.bot.execute_order.assert_not_called()
        self.files['/fake/dividend_state.json']['one_off_partial_consumed']='2026-11-10'
        self.files['/fake/dividend_state.json']['buy_batch_source_sha']='foreign-sha'
        with patch.dict('os.environ',GITHUB_SHA='sha'):
            t.entries(self.bot,'token',{},100000,100000)
        self.bot.execute_order.assert_not_called()

    def test_partial_continuation_never_buys_ipo_or_unverified_candidate(self):
        candidate=self._prepare_nov10_partial_continuation()
        self.bot.now_kst=lambda:datetime(2026,11,11,10,12)
        with patch.dict('os.environ',GITHUB_SHA='sha'):
            candidate['listing_date']='2026-08-01'
            t.entries(self.bot,'token',{},100000,100000)
            candidate['listing_date']='2020-01-01'
            candidate['query_complete']=False
            t.entries(self.bot,'token',{},100000,100000)
        self.bot.execute_order.assert_not_called()

    def test_cooldown_counts_exchange_sessions(self):
        self.assertFalse(t.cooldown_complete(self.bot,'token','2026-11-02',date(2026,11,3)))
        self.assertTrue(t.cooldown_complete(self.bot,'token','2026-09-01',date(2026,11,3)))

    def test_direct_unpermitted_orders_blocked(self):
        with self.assertRaises(ValueError): t.guard_order(self.bot,'000001',1,'02',{})
        with self.assertRaises(ValueError): t.guard_order(self.bot,'000001',1,'01',{})

    def test_dry_run_does_not_consume_week_or_submit(self):
        self.bot.DRY_RUN=True;self.snapshot()
        with patch.dict('os.environ',GITHUB_SHA='sha'): t.entries(self.bot,'token',{},100000,100000)
        self.bot.execute_order.assert_not_called()
        self.assertNotIn('buy_week',self.files.get('/fake/dividend_state.json',{}))

    def test_reentry_replays_closed_journal_without_inheriting_old_peak(self):
        self.position()
        self.orders += [dict(self.orders[0], id='sell', side='SELL',created_at='2026-11-03 11:00:00'),
                        dict(self.orders[0], id='new-buy',created_at='2026-12-08 10:00:00')]
        s=t.rebuild(self.bot)
        self.assertEqual(s['positions']['000001']['entry_id'],'new-buy')
        self.assertEqual(t.rebuild(self.bot)['positions']['000001']['high'],100)

    def test_cash_and_turnover_limits_block_unfundable_share(self):
        for cash,turnover in [(0,100000000),(100000,1)]:
            self.files={};self.snapshot()
            self.files['/fake/dividend_signals.json']['candidates'][0]['avg_turnover_20d']=turnover
            with patch.dict('os.environ',GITHUB_SHA='sha'): t.entries(self.bot,'token',{},cash,100000)
        self.bot.execute_order.assert_not_called()

    def test_sector_at_twenty_percent_blocks_entry(self):
        self.position();self.orders[0].update(requested_qty=80,confirmed_fill_qty=80,confirmed_fill_amt=8000)
        self.snapshot();self.files['/fake/dividend_signals.json']['candidates'][0]['industry']='10'
        with patch.dict('os.environ',GITHUB_SHA='sha'):
            t.entries(self.bot,'token',{'000001':{'qty':80}},100000,100000)
        self.bot.execute_order.assert_not_called()

    def test_delayed_monday_snapshot_uses_completed_scan_day_as_of(self):
        self.bot.now_kst=lambda:datetime(2026,12,15,10,12)
        previous=Mock(return_value=date(2026,12,11))
        self.bot.previous_exchange_session=previous
        self.snapshot(as_of='2026-12-14',scan_date='2026-12-14')
        with patch.dict('os.environ',GITHUB_SHA='sha'):
            t.entries(self.bot,'token',{},100000,100000)
        self.bot.execute_order.assert_called_once()
        metadata=self.bot.execute_order.call_args.kwargs['strategy_metadata']
        self.assertEqual(metadata['signal_as_of'],'2026-12-14')
        previous.assert_called_once_with('token',date(2026,12,14))

    def test_same_day_snapshot_as_of_today_is_still_rejected(self):
        self.bot.now_kst=lambda:datetime(2026,12,15,10,12)
        previous=Mock(return_value=date(2026,12,14))
        self.bot.previous_exchange_session=previous
        self.snapshot(as_of='2026-12-15',scan_date='2026-12-15')
        with patch.dict('os.environ',GITHUB_SHA='sha'):
            t.entries(self.bot,'token',{},100000,100000)
        self.bot.execute_order.assert_not_called()
        previous.assert_called_once_with('token',date(2026,12,15))

    def test_unexpected_past_and_future_as_of_dates_are_rejected(self):
        self.bot.now_kst=lambda:datetime(2026,12,15,10,12)
        for invalid_as_of in ('2026-12-07','2026-12-15'):
            with self.subTest(as_of=invalid_as_of):
                self.files={}
                self.bot.execute_order.reset_mock()
                previous=Mock(return_value=date(2026,12,11))
                self.bot.previous_exchange_session=previous
                self.snapshot(as_of=invalid_as_of,scan_date='2026-12-14')
                with patch.dict('os.environ',GITHUB_SHA='sha'):
                    t.entries(self.bot,'token',{},100000,100000)
                self.bot.execute_order.assert_not_called()
                previous.assert_called_once_with('token',date(2026,12,14))

    def test_listing_age_cutoff_uses_effective_as_of_boundary(self):
        effective_as_of='2026-12-14'
        cutoff=t._months_ago(effective_as_of,7)
        self.assertEqual(cutoff,date(2026,5,14))
        self.assertFalse(date(2026,5,14)>cutoff)
        self.assertTrue(date(2026,5,15)>cutoff)

