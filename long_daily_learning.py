"""Prospective daily validation for the app's displayed long-horizon list.

The daily forecast is a deliberately simple baseline: mean of the previous five
completed close-to-close returns, capped at +/-5%. It is kept separate from the
long-term score and from the day-trading scanner.
"""
from __future__ import annotations

import asyncio
import json
import math
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
from fastapi import HTTPException, Request

LONG_PICK_COUNT = 10
ET = ZoneInfo("America/New_York")


def _finite(value):
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _record_id(record):
    try:weekday=datetime.fromisoformat(record["trade_date"]).weekday()<5
    except (KeyError,ValueError,TypeError):weekday=False
    return weekday and record.get("record_type") == "long_daily_prediction"


def _forecast(bars):
    completed = [b for b in bars if _finite(b.get("c")) and _finite(b.get("c")) > 0]
    returns = [(b["c"] / a["c"] - 1) * 100 for a, b in zip(completed[-6:-1], completed[-5:])]
    if len(returns) != 5:
        return None
    raw = sum(returns) / len(returns)
    return round(max(-5.0, min(5.0, raw)), 3)


def install_long_daily_learning(app, store, market_module, quote_fetcher=None):
    async def _bars(client, ticker, headers, feed, target_day=None):
        url = f"https://data.alpaca.markets/v2/stocks/{ticker}/bars"
        now = datetime.now(timezone.utc)
        if target_day:
            end=datetime.fromisoformat(target_day).replace(tzinfo=ET)+timedelta(days=1)
            now=min(now,end.astimezone(timezone.utc))
        response = await client.get(
            url,
            headers=headers,
            params={"timeframe": "1Day", "start": (now.replace(hour=0, minute=0, second=0) - timedelta(days=25)).isoformat(),
                    "end": now.isoformat(), "limit": 20, "adjustment": "split", "feed": feed, "sort": "asc"},
        )
        if response.status_code >= 400:
            return []
        return (response.json() or {}).get("bars") or []

    def _all_records():
        loader = getattr(store, "load_long_daily", None)
        return [r for r in (loader() if loader else store.load(3000)) if _record_id(r)]

    def _save(record):
        saver = getattr(store, "upsert_long_daily", None)
        (saver or store.upsert)(record)

    def _save_first_snapshot(record):
        saver = getattr(store, "insert_long_daily_once", None)
        (saver or getattr(store, "upsert_long_daily", store.upsert))(record)

    async def _session_close(day):
        headers = {"APCA-API-KEY-ID": getattr(market_module,"ALPACA_KEY",""),
                   "APCA-API-SECRET-KEY": getattr(market_module,"ALPACA_SECRET","")}
        async with httpx.AsyncClient(timeout=8) as client:
            response=await client.get("https://paper-api.alpaca.markets/v2/calendar",
                                      headers=headers,params={"start":day,"end":day})
            response.raise_for_status()
        session=next((r for r in response.json() if r.get("date")==day),None)
        return datetime.fromisoformat(day+"T"+session["close"]).replace(tzinfo=ET) if session else None

    @app.post("/api/learning/long-daily/capture")
    async def capture_long_daily(request: Request):
        """Freeze today's ten displayed long-term picks and a daily baseline forecast."""
        if not (getattr(market_module, "ALPACA_KEY", None) and getattr(market_module, "ALPACA_SECRET", None)):
            raise HTTPException(503, "Alpaca data is not configured")
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        requested = payload.get("picks") if isinstance(payload, dict) else None
        if not isinstance(requested, list) or len(requested) != LONG_PICK_COUNT:
            raise HTTPException(422, "צריך להעביר בדיוק 10 בחירות מהדירוג הנוכחי")
        picks = []
        for rank, item in enumerate(requested, 1):
            if not isinstance(item, dict):
                raise HTTPException(422, "מבנה בחירה לא תקין")
            ticker = str(item.get("ticker") or "").strip().upper()
            score = _finite(item.get("score"))
            as_of = str(item.get("as_of_trade_date") or "").strip()
            if not re.fullmatch(r"[A-Z]{1,5}", ticker) or score is None or not 0 <= score <= 100 or not as_of:
                raise HTTPException(422, "סימול, ציון או תאריך שיטה לא תקינים")
            picks.append({"ticker": ticker, "score": round(score, 1), "as_of_trade_date": as_of, "rank": rank})
        ordered_tickers = [item["ticker"] for item in picks]
        if len(set(ordered_tickers)) != LONG_PICK_COUNT:
            raise HTTPException(422, "יש כפילות בסימולי הבחירות")
        try:
            from long_strategy import CORE_UNIVERSE, ETF_SYMBOLS
            eligible = set(CORE_UNIVERSE) - set(ETF_SYMBOLS)
            if any(ticker not in eligible for ticker in ordered_tickers):
                raise HTTPException(422, "הבחירות חייבות להיות מניות שהמודל מדרג")
        except ImportError:
            pass
        score_by_ticker = {item["ticker"]: item["score"] for item in picks}
        as_of_by_ticker = {item["ticker"]: item["as_of_trade_date"] for item in picks}
        now_utc = datetime.now(timezone.utc)
        now_et = now_utc.astimezone(ET)
        if now_et.weekday()>=5 or not (4 <= now_et.hour < 16):
            raise HTTPException(425, "צילום התחזית היומי פתוח רק במהלך הפרה־מרקט/יום המסחר (04:00–15:59 ניו יורק)")
        if now_et.hour == 4 and now_et.minute < 16:
            raise HTTPException(425, "ממתינים 15 דקות לעדכון SIP לפני צילום הבוקר")
        trade_date = now_utc.astimezone(ET).date().isoformat()
        try:
            close_at=await _session_close(trade_date)
        except Exception:
            raise HTTPException(503,"לוח המסחר אינו זמין")
        if close_at is None or now_et>=close_at:
            raise HTTPException(425,"אין חלון מסחר פעיל לצילום תחזית")
        existing = {r.get("ticker"): r for r in _all_records() if r.get("trade_date") == trade_date}
        if len(existing) == LONG_PICK_COUNT:
            saved_order = sorted(existing.values(), key=lambda r: int(_finite(r.get("rank")) or 999))
            matches_current = all(
                row.get("ticker") == pick["ticker"]
                and int(_finite(row.get("rank")) or 0) == pick["rank"]
                and row.get("strategy_version") == "long_strategy_point_in_time_v1"
                and row.get("long_strategy_as_of_trade_date") == pick["as_of_trade_date"]
                and _finite(row.get("long_term_score")) is not None
                and round(_finite(row.get("long_term_score")), 1) == pick["score"]
                for row, pick in zip(saved_order, picks)
            )
            if not matches_current:
                raise HTTPException(409, "התחזית היומית כבר ננעלה תחת רשימה או שיטה אחרת; היא נשמרה כהיסטוריה ולא תיוחס לבחירות העדכניות.")
            return {"ok": True, "created": 0, "already_captured": True, "trade_date": trade_date,
                    "records": [existing[t] for t in ordered_tickers if t in existing],
                    "message": "התחזית היומית כבר ננעלה; לא מחליפים תחזית קיימת."}

        if existing:
            # Never combine partially saved historical snapshots with later
            # rankings or prices; the incomplete cohort is not a valid forecast.
            raise HTTPException(409,"תחזית חלקית קודמת נשמרה כהיסטוריה ואינה ניתנת להשלמה בדיעבד")

        # Do not let arbitrary browser input define the future evaluation cohort.
        from long_strategy import _CACHE
        canonical=(_CACHE.get("value") or {}).get("current_candidates") or []
        expected=[(str(x.get("symbol")), round(float(x["score"])), str(x.get("date"))) for x in canonical[:10]]
        received=[(p["ticker"], round(p["score"]),p["as_of_trade_date"]) for p in picks]
        if len(expected)!=10 or received!=expected:
            raise HTTPException(409,"הבחירות אינן תואמות לדירוג השרת העדכני")
        headers = {"APCA-API-KEY-ID": market_module.ALPACA_KEY,
                   "APCA-API-SECRET-KEY": market_module.ALPACA_SECRET}
        feed = getattr(market_module, "ALPACA_FEED", "iex")
        if feed not in {"iex", "sip", "delayed_sip"}:
            feed = "iex"
        async with httpx.AsyncClient(timeout=25) as client:
            batches = await asyncio.gather(*[_bars(client, s, headers, feed) for s in ordered_tickers])
        if quote_fetcher:
            fetched_quotes = await asyncio.gather(*[quote_fetcher(s) for s in ordered_tickers], return_exceptions=True)
            quotes = {s:(q if not isinstance(q,Exception) else {}) for s,q in zip(ordered_tickers,fetched_quotes)}
        else:
            quotes = {}

        created = []
        for ticker, raw_bars in zip(ordered_tickers, batches):
            parsed = [{"d": str(b.get("t", ""))[:10], "c": _finite(b.get("c")),
                       "h": _finite(b.get("h")), "l": _finite(b.get("l"))}
                      for b in raw_bars if str(b.get("t", ""))[:10] < trade_date]
            closes = [b for b in parsed if b["c"] and b["c"] > 0]
            if len(closes) < 6:
                continue
            prediction = _forecast(closes)
            if prediction is None:
                continue
            prior_close = closes[-1]["c"]
            quote = quotes.get(ticker) or {}
            freshness = quote.get("freshness") or {}
            live_price = _finite(quote.get("price")) if freshness.get("usable_as_current_price") else None
            row = {
                "record_type": "long_daily_prediction",
                "scan_id": f"long-daily:{trade_date}", "ticker": ticker, "rank": ordered_tickers.index(ticker) + 1,
                "trade_date": trade_date, "epoch": now_utc.timestamp(), "captured_at": now_utc.isoformat(),
                "strategy_version": "long_strategy_point_in_time_v1", "long_strategy_as_of_trade_date": as_of_by_ticker[ticker], "long_term_score": score_by_ticker[ticker], "forecast_method": "mean_previous_5_completed_daily_returns_capped_5pct",
                "forecast_return_pct": prediction, "forecast_close": round(prior_close * (1 + prediction / 100), 4),
                "prior_close": round(prior_close, 4), "snapshot_price": round(live_price, 4) if live_price else None,
                "snapshot_price_source": quote.get("source") if live_price else None,
                "snapshot_price_timestamp": quote.get("price_timestamp") if live_price else None,
                "snapshot_price_session": quote.get("session"), "snapshot_price_feed": quote.get("feed"),
                "snapshot_price_freshness": freshness.get("state", "unavailable"),
                "data_feed": feed, "forecast_closed": False, "actual_return_pct": None,
                "actual_close": None, "forecast_error_pct_points": None,
                "data_quality": "historical_forecast_inputs_valid",
            }
            created.append(row)
        merged = dict(existing)
        merged.update({r["ticker"]: r for r in created})
        if len(merged) != LONG_PICK_COUNT or any(t not in merged for t in ordered_tickers):
            valid_count = sum(t in merged for t in ordered_tickers)
            raise HTTPException(503, f"נמצאו נתונים תקינים רק ל־{valid_count} מתוך 10 מניות שנבחרו; התחזית לא ננעלה")
        saver=getattr(store,"insert_long_daily_batch_once",None)
        if not callable(saver):
            raise HTTPException(503,"שמירה אטומית של תחזית יומית אינה זמינה")
        inserted=saver([merged[ticker] for ticker in ordered_tickers])
        saved = {r.get("ticker"): r for r in _all_records() if r.get("trade_date") == trade_date}
        if len(saved)!=LONG_PICK_COUNT or any(t not in saved or saved[t].get("rank")!=i
            or saved[t].get("strategy_version")!="long_strategy_point_in_time_v1"
            or saved[t].get("long_strategy_as_of_trade_date")!=as_of_by_ticker[t]
            or _finite(saved[t].get("long_term_score")) is None
            or round(_finite(saved[t].get("long_term_score")),1)!=score_by_ticker[t]
            for i,t in enumerate(ordered_tickers,1)):
            raise HTTPException(409,"התחזית נשמרה על ידי תהליך אחר; הרשימה לא השתנתה")
        return {"ok": True, "created": inserted, "already_captured": inserted==0, "trade_date": trade_date,
                "forecast_definition": "ממוצע תשואות הסגירה של 5 ימי המסחר המלאים הקודמים, מוגבל ל־±5%",
                "records": [saved[t] for t in ordered_tickers if t in saved]}

    async def _evaluate_trade_date(trade_date):
        if not (getattr(market_module, "ALPACA_KEY", None) and getattr(market_module, "ALPACA_SECRET", None)):
            raise HTTPException(503, "Alpaca data is not configured")
        records = [r for r in _all_records() if r.get("trade_date") == trade_date]
        if len(records) != LONG_PICK_COUNT:
            raise HTTPException(409, "לא נמצאה תחזית נעולה של 10 מניות להיום")
        if all(r.get("forecast_closed") for r in records):
            return {"ok": True, "trade_date": trade_date, "evaluated": LONG_PICK_COUNT, "pending": 0, "already_evaluated": True, "records": records}
        headers = {"APCA-API-KEY-ID": market_module.ALPACA_KEY,
                   "APCA-API-SECRET-KEY": market_module.ALPACA_SECRET}
        feed = records[0].get("data_feed", "iex")
        async with httpx.AsyncClient(timeout=25) as client:
            batches = await asyncio.gather(*[_bars(client, r["ticker"], headers, feed, target_day=trade_date) for r in records])
        updated = []
        for record, raw in zip(records, batches):
            if record.get("forecast_closed"):
                updated.append(record)
                continue
            candle = next((b for b in raw if str(b.get("t", ""))[:10] == trade_date), None)
            close = _finite((candle or {}).get("c"))
            previous = _finite(record.get("prior_close"))
            if not (candle and close and previous and close > 0 and previous > 0):
                updated.append(record)
                continue
            record.update({"actual_close": round(close, 4), "actual_high": _finite(candle.get("h")),
                           "actual_low": _finite(candle.get("l")),
                           "actual_return_pct": round((close / previous - 1) * 100, 3),
                           "forecast_error_pct_points": round((close / previous - 1) * 100 - record["forecast_return_pct"], 3),
                           "forecast_direction_correct": ((close / previous - 1) * record["forecast_return_pct"] > 0),
                           "evaluated_at": datetime.now(timezone.utc).isoformat(), "forecast_closed": True})
            _save(record)
            updated.append(record)
        valid = [r for r in updated if r.get("forecast_closed")]
        return {"ok": True, "trade_date": trade_date, "evaluated": len(valid), "pending": LONG_PICK_COUNT-len(valid),
                "direction_accuracy_pct": round(100 * sum(bool(r["forecast_direction_correct"]) for r in valid) / len(valid), 1) if valid else None,
                "mean_absolute_forecast_error_pct_points": round(sum(abs(r["forecast_error_pct_points"]) for r in valid)/len(valid), 3) if valid else None,
                "records": updated}

    @app.post("/api/learning/long-daily/evaluate")
    async def evaluate_long_daily():
        now_et = datetime.now(timezone.utc).astimezone(ET)
        if (now_et.hour, now_et.minute) < (16, 15):
            raise HTTPException(425, "הערכת יום תתבצע אחרי 16:15 שעון ניו יורק, כדי לא למדוד נר יומי חלקי")
        return await _evaluate_trade_date(now_et.date().isoformat())

    async def _auto_evaluate_long_daily():
        while True:
            try:
                now_et = datetime.now(timezone.utc).astimezone(ET)
                cutoff_date = now_et.date()
                if now_et.weekday() < 5 and (now_et.hour, now_et.minute) < (16, 25):
                    cutoff_date -= timedelta(days=1)
                pending_dates = sorted({r.get("trade_date") for r in _all_records()
                                        if r.get("trade_date") and not r.get("forecast_closed")
                                        and r.get("trade_date") <= cutoff_date.isoformat()})
                for trade_date in pending_dates:
                    try:
                        result = await _evaluate_trade_date(trade_date)
                        print("LONG_DAILY_AUTO_EVALUATED " + json.dumps({
                            "trade_date": trade_date,
                            "evaluated": result.get("evaluated"),
                            "pending": result.get("pending"),
                            "direction_accuracy_pct": result.get("direction_accuracy_pct"),
                            "mean_absolute_forecast_error_pct_points": result.get("mean_absolute_forecast_error_pct_points"),
                        }, separators=(",", ":")), flush=True)
                    except HTTPException as exc:
                        if exc.status_code not in (409, 425):
                            raise
            except Exception as exc:
                print(f"LONG_DAILY_AUTO_EVALUATE_ERROR {type(exc).__name__}: {exc}", flush=True)
            await asyncio.sleep(300)

    async def _auto_capture_long_daily():
        last_attempt=None
        while True:
            try:
                now=datetime.now(ET);day=now.date().isoformat()
                # Canonical capture starts during the normal premarket wake
                # window; avoid repeated heavy historical loads on failed requests.
                if (now.weekday()<5 and (8,0)<=(now.hour,now.minute)<(15,45)
                    and (last_attempt is None or now-last_attempt>=timedelta(minutes=30))
                    and not any(r.get("trade_date")==day for r in _all_records())
                    and getattr(market_module,"ALPACA_KEY",None) and getattr(market_module,"ALPACA_SECRET",None)):
                    last_attempt=now
                    close=await _session_close(day)
                    if close and now<close:
                        from long_strategy import CORE_UNIVERSE
                        endpoint=next((r.endpoint for r in app.routes if getattr(r,"path",None)=="/api/strategy/long/validate"),None)
                        if endpoint:
                            result=await endpoint(years=6,symbols=len(CORE_UNIVERSE),refresh=False)
                            picks=[{"ticker":x["symbol"],"score":round(x["score"]),"as_of_trade_date":x["date"]}
                                   for x in result.get("current_candidates",[])[:LONG_PICK_COUNT]]
                            if len(picks)==LONG_PICK_COUNT:
                                class ServerRequest:
                                    async def json(self):return {"picks":picks}
                                outcome=await capture_long_daily(ServerRequest())
                                print("LONG_DAILY_AUTO_CAPTURE "+json.dumps({"trade_date":day,"created":outcome.get("created")}),flush=True)
            except asyncio.CancelledError:raise
            except Exception as exc:print("LONG_DAILY_AUTO_CAPTURE_ERROR "+type(exc).__name__,flush=True)
            await asyncio.sleep(300)

    tasks=[]
    async def _start_long_daily_evaluator():
        tasks.extend(asyncio.create_task(job()) for job in (_auto_evaluate_long_daily,_auto_capture_long_daily))

    async def _stop_long_daily_evaluator():
        for task in tasks:task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
        tasks.clear()


    app.router.add_event_handler("startup", _start_long_daily_evaluator)
    app.router.add_event_handler("shutdown", _stop_long_daily_evaluator)

    @app.get("/api/learning/long-daily")
    async def long_daily_summary():
        records = _all_records()
        days = {}
        for record in records:
            days.setdefault(record.get("trade_date"), []).append(record)
        daily = []
        prior_symbols = set()
        for day in sorted(days):
            rows = days[day]
            symbols = {r.get("ticker") for r in rows if r.get("ticker")}
            done = [r for r in rows if r.get("forecast_closed") and r.get("actual_return_pct") is not None]
            daily.append({"trade_date": day, "selected": len(rows), "evaluated": len(done),
                          "direction_accuracy_pct": round(100 * sum(bool(r.get("forecast_direction_correct")) for r in done) / len(done), 1) if done else None,
                          "mean_actual_return_pct": round(sum(r["actual_return_pct"] for r in done)/len(done), 3) if done else None,
                          "mean_absolute_forecast_error_pct_points": round(sum(abs(r["forecast_error_pct_points"]) for r in done)/len(done), 3) if done else None,
                          "added_since_previous_capture": sorted(symbols - prior_symbols) if prior_symbols else [],
                          "removed_since_previous_capture": sorted(prior_symbols - symbols) if prior_symbols else []})
            prior_symbols = symbols
        evaluated = [r for r in records if r.get("forecast_closed") and r.get("actual_return_pct") is not None]
        total = len(evaluated)
        return {"ok": True, "scope": "daily outcomes of the app's displayed long-term ten; separate from DAY scanner and long-term success",
                "forecast_method": "mean_previous_5_completed_daily_returns_capped_5pct",
                "sample_size": total, "days": daily,
                "direction_accuracy_pct": round(100 * sum(bool(r.get("forecast_direction_correct")) for r in evaluated)/total, 1) if total else None,
                "mean_absolute_forecast_error_pct_points": round(sum(abs(r["forecast_error_pct_points"]) for r in evaluated)/total, 3) if total else None,
                "records": records}

    return {"installed": True, "ticker_count": LONG_PICK_COUNT, "forecast": "prior five completed daily returns", "captures_current_strategy_picks": True, "automatic_capture_after_sip_delay": True, "automatic_close_evaluation": True}

