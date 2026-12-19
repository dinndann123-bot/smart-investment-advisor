import copy
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI

from scheduled_learning import MEASUREMENT_VERSION, NY, _checkpoint_due, _target_bar, install_scheduled_learning


class Store:
    def __init__(self, rows=()):
        self.rows={self.key(r):copy.deepcopy(r) for r in rows}
    @staticmethod
    def key(r):
        return r['scan_id'],r['ticker'],r['rank']
    def load_by_type(self, kind, **kwargs):
        return copy.deepcopy([r for r in self.rows.values() if r['record_type']==kind])
    def load(self, limit):
        return copy.deepcopy(list(self.rows.values()))
    def upsert_many(self, rows):
        for r in rows:self.rows[self.key(r)]=copy.deepcopy(r)
    def status(self):
        return {'durable':True,'connected':True}


class CheckpointReliabilityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now=datetime(2026,12,7,14,45,9,tzinfo=timezone.utc)
        self.legacy={'scan_id':'legacy','ticker':'OLD','rank':1,'record_type':'scheduled_checkpoint',
                     'strategy_version':'test','trade_date':'2026-12-04','epoch':self.now.timestamp()-72*3600,
                     'market_session':'regular','checkpoint':'09:45_post_open','ret15m_pct':1.23,
                     'missed5m':True}
        self.store=Store([self.legacy])
        self.app=FastAPI()
        self.scanner=AsyncMock(side_effect=self.scan)
        self.bar_fetcher=AsyncMock(side_effect=self.fetch_bars)
        self.state=install_scheduled_learning(self.app,self.scanner,self.store,'test',
                                              bar_fetcher=self.bar_fetcher,clock=lambda:self.now)
        self.calendar=[{'date':'2026-12-07','open':'09:30','close':'16:00'}]
        req=httpx.Request('GET','https://paper-api.alpaca.markets/v2/calendar')
        self.provider=patch.object(httpx.AsyncClient,'get',new_callable=AsyncMock)
        self.get=self.provider.start()
        self.addCleanup(self.provider.stop)
        self.get.side_effect=lambda *a,**k:httpx.Response(200,json=self.calendar,request=req)
        self.env=patch.dict('os.environ',{'ALPACA_API_KEY':'test','ALPACA_SECRET_KEY':'test','NO_PROXY':'*','no_proxy':'*'})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.client=httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),base_url='http://local')
        self.addAsyncCleanup(self.client.aclose)

    async def scan(self, **kwargs):
        return {'session':'regular','data_source':'Alpaca','scan_id':'scan',
                'results':[{'ticker':f'T{i}','price':10,'data_feed':'iex',
                            'market_timestamp':self.now.isoformat()} for i in range(10)]}

    async def fetch_bars(self, feed, tickers, start, end):
        self.assertEqual(feed,'iex')
        target=_target_bar(datetime(2026,12,7,14,45,9,tzinfo=timezone.utc).timestamp(),15)
        return {(ticker,target):11 for ticker in tickers if ticker!='T9'} | {('T9',target+timedelta(minutes=1)):12}

    async def request(self, method, path):
        response=await self.client.request(method,'/api/learning/'+path)
        self.assertEqual(response.status_code,200,response.text)
        return response.json()

    async def test_capture_then_evaluate_late_using_exact_completed_bar_only(self):
        self.assertTrue((await self.request('POST','capture-due'))['captured'])
        self.assertFalse((await self.request('POST','capture-due'))['checkpoint_due'])
        self.assertEqual(self.scanner.await_count,1)
        self.assertEqual(len(self.store.rows),11)
        self.now+=timedelta(minutes=17)
        result=await self.request('GET','forward-validation')
        captured=[r for r in self.store.rows.values() if r.get('measurement_version')==MEASUREMENT_VERSION]
        self.assertEqual(len(captured),10)
        self.assertEqual(sum(r.get('ret15m_pct')==10 for r in captured),9)
        self.assertNotIn('ret15m_pct',next(r for r in captured if r['ticker']=='T9'))
        self.assertEqual(self.store.rows[self.store.key(self.legacy)],self.legacy)
        self.assertFalse(result['validation']['weights_changed'])
        self.assertEqual(result['validation']['fixed_minute_samples'],9)
        self.now+=timedelta(hours=1)
        await self.request('GET','forward-validation')
        missing=next(r for r in self.store.rows.values() if r['ticker']=='T9')
        self.assertEqual(missing['missed15m_reason'],'no_exact_trade_bar')

    async def test_provider_error_does_not_mark_measurements_missed(self):
        await self.request('POST','capture-due')
        self.now+=timedelta(hours=1,minutes=20)
        self.bar_fetcher.side_effect=RuntimeError('transient')
        await self.request('GET','forward-validation')
        self.assertTrue(all(not r.get('missed15m') for r in self.store.rows.values()))
        self.now+=timedelta(minutes=6)
        self.bar_fetcher.side_effect=self.fetch_bars
        await self.request('GET','forward-validation')
        self.assertEqual(sum(r.get('ret15m_pct')==10 for r in self.store.rows.values()),9)

    async def test_rejects_stale_scan_and_does_not_persist_partial_result(self):
        async def stale(**kwargs):
            result=await self.scan()
            result['results'][3]['market_timestamp']=(self.now-timedelta(minutes=4)).isoformat()
            return result
        self.scanner.side_effect=stale
        self.assertFalse((await self.request('POST','capture-due'))['captured'])
        self.assertEqual(len(self.store.rows),1)

    async def test_premarket_diagnostics_distinguish_stale_bar_from_commit(self):
        self.now=datetime(2026,12,7,14,25,0,tzinfo=timezone.utc)

        async def premarket(**kwargs):
            old=self.now.minute==25
            self.now+=timedelta(seconds=24)
            stamp=self.now.replace(minute=5 if old else 10,second=0)
            return {'session':'premarket','data_source':'Alpaca','scan_id':'late' if old else 'fresh',
                    'results':[{'ticker':f'T{i}','price':10,'data_feed':'delayed_sip',
                                'market_timestamp_source':'five_minute_bar_start',
                                'market_timestamp':stamp.isoformat()} for i in range(10)]}
        self.scanner.side_effect=premarket
        with patch('scheduled_learning.print') as log:
            self.assertFalse((await self.request('POST','capture-due'))['captured'])
            self.assertEqual(len(self.store.rows),1)
            self.now=self.now.replace(minute=26,second=0)
            self.assertTrue((await self.request('POST','capture-due'))['captured'])

        stale,committed=[json.loads(call.args[0].split(' ',1)[1]) for call in log.call_args_list
                         if call.args[0].startswith('CHECKPOINT_CAPTURE_DIAG ')]
        self.assertEqual((stale['scan_id'],stale['reason'],stale['rejected_rank'],stale['committed']),
                         ('late','stale_market_timestamp',1,0))
        self.assertEqual(len(stale['rows']),10)
        self.assertEqual(stale['rows'][0]['age_seconds'],1224)
        self.assertEqual(stale['rows'][0]['market_timestamp_source'],'five_minute_bar_start')
        self.assertEqual((committed['scan_id'],committed['reason'],committed['committed']),
                         ('fresh','committed',10))
        self.assertEqual(committed['rows'][0]['age_seconds'],984)
        self.assertEqual(len(self.store.rows),11)
        self.assertEqual(self.store.rows[self.store.key(self.legacy)],self.legacy)

    async def test_rejects_capture_that_finishes_outside_grace(self):
        async def late(**kwargs):
            self.now+=timedelta(minutes=4)
            return await self.scan()
        self.scanner.side_effect=late
        result=await self.request('POST','capture-due')
        self.assertFalse(result['captured'])
        self.assertIn('09:45_post_open',result['missed_checkpoints'])
        self.assertEqual(len(self.store.rows),1)

    async def test_holiday_has_no_due_or_missed_checkpoints(self):
        self.calendar=[]
        result=await self.request('POST','capture-due')
        self.assertFalse(result['checkpoint_due'])
        self.assertEqual(result['missed_checkpoints'],[])
        self.scanner.assert_not_awaited()

    async def test_early_close_does_not_expect_after_close_checkpoint(self):
        self.calendar[0]['close']='13:00'
        self.now=datetime(2026,12,7,18,32,tzinfo=timezone.utc)
        result=await self.request('POST','capture-due')
        self.assertFalse(result['checkpoint_due'])
        self.assertNotIn('13:30_intraday_ignition',result['missed_checkpoints'])
        self.scanner.assert_not_awaited()

    async def test_audit_does_not_fail_a_session_before_close(self):
        report=await self.request('GET','session-audit?trade_date=2026-12-07')
        self.assertEqual(report['status'],'session_not_closed')
        self.assertNotIn('missing_checkpoints',report)

    async def test_audit_uses_persisted_complete_ranked_batches(self):
        self.assertTrue((await self.request('POST','capture-due'))['captured'])
        self.now+=timedelta(minutes=17)
        await self.request('GET','forward-validation')
        self.now=datetime(2026,12,7,21,25,tzinfo=timezone.utc)
        report=await self.request('GET','session-audit?trade_date=2026-12-07')
        self.assertEqual(report['status'],'closed')
        self.assertEqual(len(report['expected_checkpoints']),6)
        self.assertIn('13:30_intraday_ignition',report['missing_checkpoints'])
        self.assertEqual(report['batches'][0]['rows'],10)
        self.assertEqual(report['fixed_minute_evaluated_15m'],9)
        self.assertEqual(report['independent_fixed_minute_evaluated_15m'],9)
        key=next(key for key in self.store.rows if key[1]=='T9')
        self.store.rows[key]['ticker']='T8'
        report=await self.request('GET','session-audit?trade_date=2026-12-07')
        self.assertEqual(report['batches'],[])
        self.assertEqual(len(report['missing_checkpoints']),6)

    async def test_audit_calendar_early_close_does_not_expect_1330(self):
        self.calendar[0]['close']='13:00'
        self.now=datetime(2026,12,7,18,23,tzinfo=timezone.utc)
        report=await self.request('GET','session-audit?trade_date=2026-12-07')
        self.assertEqual(report['status'],'closed')
        self.assertEqual(len(report['expected_checkpoints']),5)
        self.assertNotIn('13:30_intraday_ignition',report['expected_checkpoints'])

    async def test_audit_distinguishes_market_holiday(self):
        self.calendar=[]
        report=await self.request('GET','session-audit?trade_date=2026-12-07')
        self.assertEqual(report['status'],'no_market_session')

    def test_same_wall_clock_in_winter_and_summer(self):
        for stamp in [datetime(2026,12,7,14,45,tzinfo=timezone.utc),
                      datetime(2026,7,6,13,45,tzinfo=timezone.utc)]:
            self.assertEqual(_checkpoint_due(stamp.astimezone(NY),set()),'09:45_post_open')
