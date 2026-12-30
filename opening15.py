"""Opening-window research, independent from rolling 15m forward validation.

The pre-open membership is frozen using complete existing scheduled batches.
Only exact same-day raw IEX trades are used for research. No order execution.
"""
import asyncio
import math
import json
import os
import statistics
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
from fastapi.responses import JSONResponse

NY = ZoneInfo("America/New_York")
MEASURE = "opening15_measurement_v1"
CAPTURE = "opening15_live_candidate_v1"
SIP_MEASURE = "opening15_sip_measurement_v1"
DAYS = 60
COST_PCT = 0.20  # illustrative round-trip friction, not an observed spread
RULES = ("all", "positive_momentum", "moderate_momentum", "momentum_liquid", "near_high")


def num(x):
    try:
        f = float(x)
        return f if math.isfinite(f) else None
    except (ValueError, TypeError):
        return None


def utcstamp(x):
    try:
        t = datetime.fromisoformat(str(x).replace("Z", "+00:00"))
        return t.astimezone(timezone.utc) if t.tzinfo else None
    except (TypeError, ValueError):
        return None


def slot(day, minute):
    return datetime.combine(datetime.fromisoformat(day).date(), time(9, minute), NY).astimezone(timezone.utc)


def cohorts(rows):
    """Earliest complete batch of each preopen label; prefer 09:25 over 08:00.
    Never use post-open rankings, incomplete batches or retrospective prices.
    """
    batches = {}
    for r in rows:
        day, label = r.get("trade_date"), r.get("checkpoint")
        stamp = utcstamp(r.get("signal_time"))
        rank = r.get("rank")
        if (label not in {"09:25_pre_open", "08:00_pre_market"} or not stamp
                or stamp.astimezone(NY).date().isoformat() != day
                or stamp.astimezone(NY).time() >= time(9, 30)
                or r.get("market_session") not in (None, "premarket")
                or not r.get("ticker") or not r.get("scan_id")
                or not isinstance(rank, int) or not 1 <= rank <= 10):
            continue
        local = stamp.astimezone(NY).time()
        if label == "09:25_pre_open" and not time(9,25) <= local < time(9,29): continue
        if label == "08:00_pre_market" and not time(8,0) <= local < time(8,4): continue
        batches.setdefault((day, label, r["scan_id"]), []).append(r)
    chosen = {}
    for (day, label, scan), batch in batches.items():
        if len(batch) != 10 or {r["rank"] for r in batch} != set(range(1,11)) or len({r["ticker"] for r in batch}) != 10:
            continue
        key = (label != "09:25_pre_open", max(utcstamp(r["signal_time"]) for r in batch), scan)
        if day not in chosen or key < chosen[day][0]:
            chosen[day] = (key, sorted(batch, key=lambda r:r["rank"]))
    return {day:v[1] for day,v in sorted(chosen.items())}


def ret(start, end):
    a,b = num(start),num(end)
    return round((b/a-1)*100,5) if a is not None and b is not None and a>0 and b>0 else None


def features(bars, start):
    """Only completed 09:30–09:34 candles; reject missing minutes."""
    first = [bars.get(start+timedelta(minutes=i)) for i in range(5)]
    if any(b is None for b in first): return None
    p = [num(b.get("c")) for b in first]
    highs = [num(b.get("h")) for b in first]
    lows = [num(b.get("l")) for b in first]
    volumes = [num(b.get("v")) for b in first]
    if any(x is None or x<=0 for x in p+highs+lows) or any(x is None or x<=0 for x in volumes): return None
    momentum = ret(first[0].get("o"), p[-1])
    if momentum is None: return None
    hi,lo = max(highs),min(lows)
    return {"momentum5_pct":momentum, "dollar_volume5":round(sum(c*v for c,v in zip(p,volumes)),2),
            "range_position5":round((p[-1]-lo)/(hi-lo),4) if hi>lo else .5}


def eligible(f, rule):
    if not f: return False
    m=f["momentum5_pct"]
    if rule=="all": return True
    if rule=="positive_momentum": return m>0
    if rule=="moderate_momentum": return .2<=m<=1.5
    if rule=="momentum_liquid": return .2<=m<=1.5 and f["dollar_volume5"]>=100000
    if rule=="near_high": return .2<=m<=1.5 and f["range_position5"]>=.75
    return False


def measurement(source, bars, day, now, live=None, feed="iex"):
    start,end = slot(day,30),slot(day,44)
    op,close = bars.get(start,{}).get("o"),bars.get(end,{}).get("c")
    f=features(bars,start)
    # 09:37 open intentionally leaves time for the 5-minute bar to settle.
    research_entry=bars.get(slot(day,37),{}).get("o")
    live_return=None
    if live:
        decision=utcstamp(live.get("signal_time"))
        entry=utcstamp(live.get("entry_at"))
        if decision and entry and slot(day,37)<=decision<slot(day,40) and decision<entry<=end:
            live_return=ret(bars.get(entry,{}).get("o"),close)
    kind=SIP_MEASURE if feed=="sip" else MEASURE
    return {"record_type":kind,"scan_id":kind+":"+source["scan_id"],"source_scan_id":source["scan_id"],
            "ticker":source["ticker"],"rank":source["rank"],"trade_date":day,
            "epoch":start.timestamp(),"signal_time":source["signal_time"],"checkpoint":source["checkpoint"],
            "quality_tier":source.get("quality_tier"),"is_predictive_signal":source.get("is_predictive_signal") is True,
            "feed":feed,"open_at":start.isoformat(),"close_bar_at":end.isoformat(),
            "open_price":num(op),"close_price":num(close),"opening_return_pct":ret(op,close),
            "features":f,"research_entry_at":slot(day,37).isoformat(),
            "research_return_pct":ret(research_entry,close) if f else None,
            "live_selected":bool(live),"live_return_pct":live_return,"evaluated_at":now.isoformat()}


def metric(values, cost=0):
    vals=[num(x) for x in values]
    good=[x-cost for x in vals if x is not None]
    n=len(good)
    return {"signals":len(vals),"samples":n,"wins":sum(v>0 for v in good),
            "missing":len(vals)-n,"success_pct":round(100*sum(v>0 for v in good)/n,1) if n else None,
            "mean_return_pct":round(statistics.mean(good),3) if n else None,
            "target1_hits":sum(v>=1 for v in good),"target1_pct":round(100*sum(v>=1 for v in good)/n,1) if n else None}


def summarize(selected, measured, live_records, feed="iex"):
    bykey={(r["trade_date"],r["ticker"],r["source_scan_id"]):r for r in measured if r.get("feed")==feed and r.get("source_scan_id") and r.get("trade_date") and r.get("ticker")}
    rows=[]
    for day,batch in selected.items():
        for src in batch:
            r=bykey.get((day,src["ticker"],src["scan_id"]),{})
            rows.append({**r,"trade_date":day,"ticker":src["ticker"],"rank":src["rank"],
                         "checkpoint":src["checkpoint"],"quality_tier":src.get("quality_tier"),
                         "is_predictive_signal":src.get("is_predictive_signal") is True})
    days=sorted({r["trade_date"] for r in rows if num(r.get("opening_return_pct")) is not None})
    # Chronological holdout by whole trading date, never by randomly sampled ticker.
    split=max(1,int(len(days)*2/3))
    training,holdout=set(days[:split]),set(days[split:])
    rules=[]
    for rule in RULES:
        group=[r for r in rows if eligible(r.get("features"),rule)]
        def evaluate(g): return metric([r.get("research_return_pct") for r in g], COST_PCT)
        rules.append({"rule":rule,"all":evaluate(group),
                      "train":evaluate([r for r in group if r["trade_date"] in training]),
                      "holdout":evaluate([r for r in group if r["trade_date"] in holdout])})
    daily=[]
    cumulative=[]
    for day in selected:
        dayrows=[r for r in rows if r["trade_date"]==day]
        values=[r.get("opening_return_pct") for r in dayrows]
        cumulative.extend(values)
        daily.append({"date":day,"checkpoint":dayrows[0]["checkpoint"],"daily":metric(values),
                      "cumulative":metric(cumulative)})
    winners=sorted([r for r in rows if (num(r.get("opening_return_pct")) or 0)>0],
                   key=lambda r:r["opening_return_pct"],reverse=True)[:10]
    return {"available":True,"window":"09:30–09:45 America/New_York","lookback_calendar_days":DAYS,
            "source":f"Alpaca {feed.upper()} exact 1-minute bars; saved preopen Top-10","feed":feed,
            "metric":metric([r.get("opening_return_pct") for r in rows]),
            "predictive":metric([r.get("opening_return_pct") for r in rows if r["is_predictive_signal"]]),
            "watch":metric([r.get("opening_return_pct") for r in rows if not r["is_predictive_signal"]]),
            "preopen_0925":metric([r.get("opening_return_pct") for r in rows if r["checkpoint"]=="09:25_pre_open"]),
            "fallback_0800":metric([r.get("opening_return_pct") for r in rows if r["checkpoint"]=="08:00_pre_market"]),
            "sessions":len(selected),"measured_sessions":len(days),"daily":daily,
            "pending_rows":sum(not r.get("evaluated_at") for r in rows),
            "missing_exact_rows":sum(bool(r.get("evaluated_at")) and num(r.get("opening_return_pct")) is None for r in rows),
            "research":{"entry":"09:37","exit":"09:45","friction_pct":COST_PCT,"rules":rules,
                        "train_days":sorted(training),"holdout_days":sorted(holdout),"production_effect":False,
                        "status":"exploratory" if len(holdout)<5 else "chronological_review",
                        "top_opening_gainers":[{k:r.get(k) for k in ("trade_date","ticker","opening_return_pct","features")} for r in winners]},
            "live":metric([r.get("live_return_pct") for r in rows if r.get("live_selected")],COST_PCT),
            "latest_candidates":sorted(live_records,key=lambda r:(r.get("trade_date",""),r.get("signal_time","")),reverse=True)[:10]}


async def fetch_bars(symbols, start, end, feed="iex"):
    key=(os.getenv("ALPACA_API_KEY") or os.getenv("ALPACA_KEY") or "").strip()
    secret=(os.getenv("ALPACA_SECRET_KEY") or os.getenv("ALPACA_SECRET") or "").strip()
    if not key or not secret: raise RuntimeError("missing market credentials")
    params={"symbols":",".join(sorted(set(symbols))),"timeframe":"1Min","start":start.isoformat(),
            "end":(end+timedelta(seconds=1)).isoformat(),"feed":feed,"adjustment":"raw","limit":1000}
    data={}
    async with httpx.AsyncClient(timeout=15) as client:
        for _ in range(4):
            resp=await client.get("https://data.alpaca.markets/v2/stocks/bars",params=params,
                                  headers={"APCA-API-KEY-ID":key,"APCA-API-SECRET-KEY":secret})
            resp.raise_for_status()
            doc=resp.json()
            for symbol,bs in doc["bars"].items():
                for b in bs:
                    stamp=utcstamp(b.get("t"))
                    if stamp and start<=stamp<=end:
                        data.setdefault(symbol,{})[stamp]=b
            if not doc.get("next_page_token"):return data
            params["page_token"]=doc["next_page_token"]
    raise RuntimeError("incomplete market-bar response")


def install(app, store, bar_fetch=fetch_bars, clock=None, sip_fetch=None):
    clock=clock or (lambda:datetime.now(timezone.utc))
    status={"last_run":None,"last_error":None,"sip_error":None,"processing":False}
    if sip_fetch is None and bar_fetch is fetch_bars:
        async def sip_fetch(symbols,start,end):return await fetch_bars(symbols,start,end,feed="sip")
    snapshot=None
    lock=asyncio.Lock()
    def load(kind,now):
        return store.load_by_type(kind,since_epoch=(now-timedelta(days=DAYS)).timestamp())
    def read(now):
        selected=cohorts(load("scheduled_checkpoint",now))
        return selected,load(MEASURE,now),load(CAPTURE,now)
    def aggregate(now):
        selected,measured,live=read(now)
        result=summarize(selected,measured,live)
        if sip_fetch:
            sip=summarize(selected,load(SIP_MEASURE,now),[],feed="sip")
            result["sip"]={k:sip[k] for k in ("metric","predictive","watch","preopen_0925","fallback_0800","daily",
                "sessions","measured_sessions","pending_rows","missing_exact_rows","research","feed")}
        return result
    async def refresh():
        nonlocal snapshot
        if lock.locked():return
        async with lock:
            status["processing"]=True
            try:
                now=clock()
                selected,measured,live=await asyncio.to_thread(read,now)
                existing={(r["trade_date"],r["ticker"],r.get("source_scan_id")):r for r in measured}
                live_keys={(r["trade_date"],r["ticker"],r.get("source_scan_id")):r for r in live}
                day=now.astimezone(NY).date().isoformat()
                batch=selected.get(day,[])
                # Freeze an informational candidate list only if features were
                # available in real time. Historical replay never becomes live.
                if batch and slot(day,37)<=now<slot(day,40) and not any(r["trade_date"]==day for r in live):
                    bars=await bar_fetch([r["ticker"] for r in batch],slot(day,30),slot(day,34))
                    decision=clock()
                    if slot(day,37)<=decision<slot(day,40):
                        candidates=[]
                        for r in batch:
                            f=features(bars.get(r["ticker"],{}),slot(day,30))
                            if eligible(f,"momentum_liquid"):
                                candidates.append({"record_type":CAPTURE,"scan_id":CAPTURE+":"+r["scan_id"],
                                    "source_scan_id":r["scan_id"],"ticker":r["ticker"],"rank":r["rank"],
                                    "trade_date":day,"epoch":decision.timestamp(),"signal_time":decision.isoformat(),
                                    "entry_at":(decision.replace(second=0,microsecond=0)+timedelta(minutes=1)).isoformat(),
                                    "features":f,"rule":"momentum_liquid"})
                        if candidates:
                            await asyncio.to_thread(store.upsert_many,candidates)
                            live_keys.update({(r["trade_date"],r["ticker"],r["source_scan_id"]):r for r in candidates})
                jobs=[]
                for d,batch in reversed(list(selected.items())):
                    if now<slot(d,45)+timedelta(minutes=2):continue
                    if any((d,r["ticker"],r["scan_id"]) not in existing for r in batch):jobs.append((d,batch))
                for d,batch in jobs[:8]:
                    bars=await bar_fetch([r["ticker"] for r in batch],slot(d,30),slot(d,44))
                    updates=[measurement(r,bars.get(r["ticker"],{}),d,clock(),
                                live_keys.get((d,r["ticker"],r["scan_id"]))) for r in batch]
                    await asyncio.to_thread(store.upsert_many,updates)
                    print("OPENING15_RESEARCH "+d+" "+str(metric([r["opening_return_pct"] for r in updates])),flush=True)
                sip_jobs=[]
                if sip_fetch:
                    srows=await asyncio.to_thread(load,SIP_MEASURE,now)
                    sids={(r["trade_date"],r["ticker"],r.get("source_scan_id")) for r in srows}
                    # SIP consolidated history requires delayed access on Basic.
                    for d,batch in reversed(list(selected.items())):
                        if now<slot(d,45)+timedelta(minutes=17):continue
                        if any((d,r["ticker"],r["scan_id"]) not in sids for r in batch):sip_jobs.append((d,batch))
                    for d,batch in sip_jobs[:8]:
                        try:
                            sbars=await sip_fetch([r["ticker"] for r in batch],slot(d,30),slot(d,44))
                            updates=[measurement(r,sbars.get(r["ticker"],{}),d,clock(),feed="sip") for r in batch]
                            await asyncio.to_thread(store.upsert_many,updates)
                            status["sip_error"]=None
                            print("OPENING15_SIP_RESEARCH "+d+" "+str(metric([r["opening_return_pct"] for r in updates])),flush=True)
                        except Exception as exc:
                            status["sip_error"]=type(exc).__name__
                            print("OPENING15_SIP_ERROR "+type(exc).__name__,flush=True)
                            break
                snapshot=await asyncio.to_thread(aggregate,clock())
                if jobs or sip_jobs:
                    result=snapshot
                    print("OPENING15_SUMMARY "+json.dumps({k:result[k] for k in (
                        "metric","predictive","watch","preopen_0925","fallback_0800","sessions",
                        "measured_sessions","pending_rows","missing_exact_rows","research","live","sip") if k in result},
                        separators=(",",":")),flush=True)
                status["last_error"]=None
                status["last_run"]=clock().isoformat()
            except Exception as exc:
                status["last_error"]=type(exc).__name__
                print("OPENING15_ERROR "+type(exc).__name__,flush=True)
            finally:status["processing"]=False

    async def dashboard():
        try:
            now=clock()
            data=dict(snapshot) if snapshot is not None else await asyncio.to_thread(aggregate,now)
            data["processing"]=dict(status)
            return JSONResponse(data,headers={"Cache-Control":"no-store"})
        except Exception as exc:
            return JSONResponse({"available":False,"error_type":type(exc).__name__},status_code=503,headers={"Cache-Control":"no-store"})
    app.add_api_route("/api/learning/opening15",dashboard,methods=["GET"])
    async def loop():
        while True:
            await refresh()
            await asyncio.sleep(35)
    tasks=[]
    @app.on_event("startup")
    async def start():
        tasks.append(asyncio.create_task(loop()))
    @app.on_event("shutdown")
    async def stop():
        for t in tasks:t.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
        tasks.clear()
    return {"refresh":refresh,"dashboard":dashboard}
