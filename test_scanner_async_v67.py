import unittest
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import FastAPI

from scanner_async_v67 import install_async_scanner, cache_is_current, MAX_CACHE_AGE_SEC


class AsyncScannerHealthTests(unittest.TestCase):
    def test_closed_market_is_reported_as_closed_even_with_today_bar_data(self):
        scanner=install_async_scanner(FastAPI(),lambda **_:None)
        health=scanner["classify_market_data"]({
            "session":"closed",
            "diagnostic_sample":[{"todayBars":1,"market_session":"closed"}],
        })
        self.assertEqual(health["quality"],"market_closed")
        self.assertIn("סגור",health["message_he"])


class CacheSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_preopen_cache_is_rejected_at_open(self):
        ny=ZoneInfo("America/New_York")
        now=datetime(2026,12,28,9,30,tzinfo=ny)
        old={"session":"premarket","generated_at":(now-timedelta(seconds=30)).isoformat(),"results":[{"ticker":"TEST"}]}
        self.assertFalse(cache_is_current(old,now))
        async def scan(**_):
            return {"session":"regular","generated_at":now.isoformat(),"results":[]}
        scanner=install_async_scanner(FastAPI(),scan,clock=lambda:now)
        scanner["state"].update(status="complete",result=old)
        reply=await scanner["day"]()
        self.assertEqual(reply.status_code,202)
        data=json.loads(reply.body)
        self.assertEqual(data["results"],[])
        self.assertFalse(data["scanner_job"]["cache_valid"])

    async def test_cache_age_limit_and_date(self):
        now=datetime(2026,12,28,10,0,tzinfo=ZoneInfo("America/New_York"))
        payload={"session":"regular","generated_at":(now-timedelta(seconds=MAX_CACHE_AGE_SEC+1)).isoformat()}
        self.assertFalse(cache_is_current(payload,now))
        payload["generated_at"]=(now-timedelta(seconds=30)).isoformat()
        self.assertTrue(cache_is_current(payload,now))
        payload["generated_at"]=(now-timedelta(days=1)).isoformat()
        self.assertFalse(cache_is_current(payload,now))


if __name__=="__main__":
    unittest.main()

