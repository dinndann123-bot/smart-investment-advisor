from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import unittest

from scanner_core import market_timestamp_is_current

NY=ZoneInfo("America/New_York")


class SessionTimestampTests(unittest.TestCase):
    def test_previous_premarket_trade_not_regular_quote(self):
        now=datetime(2026,12,28,9,30,5,tzinfo=NY)
        self.assertFalse(market_timestamp_is_current((now-timedelta(seconds=10)).isoformat(),now,"iex"))
        self.assertTrue(market_timestamp_is_current((now-timedelta(seconds=2)).isoformat(),now,"iex"))

    def test_delayed_premarket_price_must_be_same_session_and_fresh(self):
        now=datetime(2026,12,28,8,45,tzinfo=NY)
        self.assertTrue(market_timestamp_is_current((now-timedelta(minutes=18)).isoformat(),now,"delayed_sip"))
        self.assertFalse(market_timestamp_is_current((now-timedelta(minutes=21)).isoformat(),now,"delayed_sip"))

    def test_delayed_afterhours_does_not_relabel_regular_trade(self):
        now=datetime(2026,12,28,16,10,tzinfo=NY)
        self.assertFalse(market_timestamp_is_current((now-timedelta(minutes=15)).isoformat(),now,"delayed_sip"))

    def test_invalid_or_future_timestamp(self):
        now=datetime(2026,12,28,9,45,tzinfo=NY)
        self.assertFalse(market_timestamp_is_current(None,now,"iex"))
        self.assertFalse(market_timestamp_is_current((now+timedelta(seconds=3)).isoformat(),now,"iex"))


class SessionScannerIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_opening_scan_excludes_premarket_price(self):
        import json
        import httpx
        from unittest.mock import patch
        from fastapi import FastAPI
        from scanner_core import install_local_scanner

        now=datetime(2026,12,28,9,30,30,tzinfo=NY)
        class FakeDateTime(datetime):
            @classmethod
            def now(cls,tz=None):
                return now.astimezone(tz) if tz else now.replace(tzinfo=None)

        def snapshot(stamp):
            return {"latestTrade":{"t":stamp.isoformat(),"p":10.2},
                    "latestQuote":{"t":stamp.isoformat(),"bp":10.19,"ap":10.21},
                    "dailyBar":{"o":10,"h":10.4,"l":10,"v":20000},
                    "prevDailyBar":{"c":10,"v":100000},
                    "minuteBar":{"t":stamp.isoformat(),"c":10.2,"v":500}}

        class Client:
            def __init__(self,**_):pass
            async def __aenter__(self):return self
            async def __aexit__(self,*_):pass
            async def get(self,url,**_):
                req=httpx.Request("GET",url)
                if url.endswith("/assets"):
                    return httpx.Response(200,request=req,json=[
                        {"symbol":s,"name":s+" Corporation","exchange":"NASDAQ","tradable":True}
                        for s in ("GOOD","OLD")
                    ])
                if url.endswith("/snapshots"):
                    return httpx.Response(200,request=req,json={
                        "GOOD":snapshot(now-timedelta(seconds=10)),
                        "OLD":snapshot(now-timedelta(seconds=40))
                    })
                if url.endswith("/bars"):
                    return httpx.Response(200,request=req,json={"bars":{},"next_page_token":None})
                if url.endswith("/news"):
                    return httpx.Response(200,request=req,json={"news":[]})
                raise AssertionError(url)
        with patch("scanner_core.httpx.AsyncClient",Client), patch("scanner_core.datetime",FakeDateTime), \
             patch("learning_store.load_by_type",return_value=[]), \
             patch("timing_signals.annotate_and_record",return_value=[]), \
             patch("timing_signals.monitor_active_positions",return_value=[]):
            scanner=install_local_scanner(FastAPI())
            payload=json.loads((await scanner(top=10,candidates=80)).body)
        self.assertEqual(payload["session"],"regular")
        self.assertEqual(payload["fresh_market_pool"],1)
        self.assertEqual(payload["stale_snapshots_filtered"],1)
        self.assertNotIn("OLD",[row["ticker"] for row in payload["results"]])
        self.assertEqual(payload["snapshot_failure_count"],0)
