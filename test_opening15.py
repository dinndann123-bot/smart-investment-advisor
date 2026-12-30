import asyncio
import unittest
from datetime import timedelta
from fastapi import FastAPI
from opening15 import cohorts, features, measurement, metric, summarize, slot, install, MEASURE, CAPTURE, SIP_MEASURE

DAY="2026-12-28"

def batch(day=DAY,label="09:25_pre_open", minute=25, scan="pre", h=9):
    stamp=slot(day,minute) if h==9 else slot(day,30)-timedelta(minutes=90)
    return [{"record_type":"scheduled_checkpoint","trade_date":day,"checkpoint":label,
             "market_session":"premarket","ticker":"T"+str(i),"rank":i,"scan_id":scan,
             "signal_time":stamp.isoformat(),"epoch":stamp.timestamp(),"quality_tier":"watch_fallback"}
            for i in range(1,11)]

def bars(day=DAY, rising=True):
    return {slot(day,30)+timedelta(minutes=i):{"o":100+i*.1,"c":100+i*.1+(.1 if rising else -.1),"h":100+i*.1+.2,"l":100+i*.1-.2,"v":3000} for i in range(15)}

class Store:
    def __init__(self,r):self.rows=r
    def load_by_type(self,k,**kwargs):return [r for r in self.rows if r['record_type']==k]
    def upsert_many(self,rows):
        for r in rows:
            self.rows=[x for x in self.rows if not (x.get('record_type'),x.get('scan_id'),x.get('ticker'))==(r['record_type'],r['scan_id'],r['ticker'])]
            self.rows.append(r)

class Tests(unittest.TestCase):
    def test_freeze_and_reject_post_open(self):
        early=batch(label="08:00_pre_market",h=8,scan="early")
        late=batch(label="09:45_post_open",minute=45,scan="late")
        self.assertEqual(cohorts(early+batch()+late)[DAY][0]["scan_id"],"pre")
        self.assertEqual(cohorts(early+batch()[:9]+late)[DAY][0]["scan_id"],"early")
        self.assertEqual(cohorts(late),{})
        self.assertEqual(cohorts(batch(minute=30)),{})
    def test_exact_bars_only(self):
        b=bars();b[slot(DAY,45)]={"o":100,"c":900}
        r=measurement(batch()[0],b,DAY,slot(DAY,50))
        self.assertAlmostEqual(r["opening_return_pct"],1.5)
        b.pop(slot(DAY,44))
        self.assertIsNone(measurement(batch()[0],b,DAY,slot(DAY,50))["opening_return_pct"])
        b=bars();b.pop(slot(DAY,32));self.assertIsNone(features(b,slot(DAY,30)))
    def test_separate_sample_and_holdout(self):
        ds=["2026-12-21","2026-12-22","2026-12-23"]
        src={d:batch(d,scan=d) for d in ds}
        rows=[measurement(r,bars(d),d,slot(d,50)) for d in ds for r in src[d][:5]]
        s=summarize(src,rows,[])
        self.assertEqual(s["metric"]["samples"],15)
        self.assertEqual(s["metric"]["missing"],15)
        self.assertEqual(s["predictive"]["samples"],0)
        self.assertEqual(s["watch"]["wins"],15)
        self.assertEqual(s["research"]["train_days"],ds[:2])
        self.assertEqual(s["research"]["holdout_days"],ds[2:])
        self.assertFalse(s["research"]["production_effect"])
        self.assertIsNone(metric([None])["success_pct"])
    def test_dst(self):
        self.assertEqual(slot("2026-07-01",30).hour,13)
        self.assertEqual(slot(DAY,30).hour,14)
    def test_no_lookahead_live(self):
        b=bars()
        live={"signal_time":slot(DAY,38).isoformat(),"entry_at":slot(DAY,37).isoformat()}
        self.assertIsNone(measurement(batch()[0],b,DAY,slot(DAY,50),live)["live_return_pct"])

class Integration(unittest.IsolatedAsyncioTestCase):
    async def test_backfill_and_dedup(self):
        store=Store(batch())
        async def fetch(symbols,start,end):return {s:bars() for s in symbols}
        engine=install(FastAPI(),store,fetch,clock=lambda:slot(DAY,50))
        await engine["refresh"]();await engine["refresh"]()
        self.assertEqual(len(store.load_by_type(MEASURE)),10)
        self.assertFalse(store.load_by_type(CAPTURE))
        self.assertEqual(len(store.load_by_type("scheduled_checkpoint")),10)
    async def test_sip_is_separate_and_delayed(self):
        clock=[slot(DAY,50)]
        store=Store(batch())
        async def fetch(symbols,start,end):return {s:bars() for s in symbols}
        async def sip(symbols,start,end):
            return {s:{**bars(),slot(DAY,44):{"c":98}} for s in symbols}
        engine=install(FastAPI(),store,fetch,clock=lambda:clock[0],sip_fetch=sip)
        await engine["refresh"]()
        self.assertEqual(len(store.load_by_type(MEASURE)),10)
        self.assertEqual(len(store.load_by_type(SIP_MEASURE)),0)
        clock[0]=slot(DAY,45)+timedelta(minutes=18)
        await engine["refresh"]()
        self.assertEqual(len(store.load_by_type(SIP_MEASURE)),10)
        self.assertEqual(len(store.load_by_type(MEASURE)),10)
        result=await engine["dashboard"]()
        import json
        d=json.loads(result.body)
        self.assertEqual(d["metric"]["success_pct"],100)
        self.assertEqual(d["sip"]["metric"]["success_pct"],0)

    async def test_live_forward_capture(self):
        clock=[slot(DAY,37)+timedelta(seconds=5)]
        store=Store(batch())
        async def fetch(symbols,start,end):return {s:bars() for s in symbols}
        engine=install(FastAPI(),store,fetch,clock=lambda:clock[0])
        await engine["refresh"]()
        self.assertEqual(len(store.load_by_type(CAPTURE)),10)
        self.assertEqual(len(store.load_by_type(MEASURE)),0)
        clock[0]=slot(DAY,50)
        await engine["refresh"]()
        self.assertEqual(len(store.load_by_type(MEASURE)),10)
        self.assertTrue(all(x["live_return_pct"] is not None for x in store.load_by_type(MEASURE)))

if __name__=="__main__":unittest.main()
