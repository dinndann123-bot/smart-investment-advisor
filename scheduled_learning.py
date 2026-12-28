import asyncio
import json
import math
import os
import statistics
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo


NY=ZoneInfo('America/New_York')

# Research checkpoints, deliberately separated so we can compare what the
# strategy knew before the open with a completed 09:30-09:45 opening window.
CHECKPOINTS={
    (8,0):'08:00_pre_market',
    (9,25):'09:25_pre_open',
    (9,45):'09:45_post_open',
    (10,15):'10:15_intraday_ignition',
    (11,0):'11:00_intraday_ignition',
    (13,30):'13:30_intraday_ignition',
}
CHECKPOINT_GRACE_MINUTES=3
HORIZONS=(1,3,5,10,15)
CONFIRMATION_WINDOWS=(3,5,10)
PERIODS={'day':24*60*60,'week':7*24*60*60,'month':30*24*60*60}
PERIOD_LABELS={'day':'יום','week':'שבוע','month':'חודש'}
MIN_VALIDATION_SAMPLES=50
# Measure the final completed minute at the fixed horizon, not a snapshot
# from whenever the service happened to wake up.
MEASUREMENT_VERSION='fixed-minute-bar-v1'
MEASUREMENT_SETTLE_MINUTES={'iex':2,'sip':17}
MEASUREMENT_RETRY_DAYS=60
MARKET_SAMPLE_SECONDS=300
DAY_CLOSE_GRACE_MINUTES=10


def _number(value):
    try:
        value=float(value)
        return value if math.isfinite(value) else None
    except (TypeError,ValueError):
        return None


def _criteria(row):
    rv=_number(row.get('rvol')); burst=_number(row.get('minute_volume_burst'))
    rp=_number(row.get('current_range_position')); used=_number(row.get('intraday_move_used_pct'))
    gap=_number(row.get('snapshot_gap_pct') if row.get('snapshot_gap_pct') is not None else row.get('premarket_gap_pct'))
    change=_number(row.get('change_pct')); volume=_number(row.get('day_volume')); baseline=_number(row.get('historical_baseline_volume'))
    return [
        {'key':'stage','label':'שלב המהלך','value':row.get('breakout_stage'),'passed':row.get('breakout_stage') in {'pre_breakout','early_breakout'}},
        {'key':'rvol','label':'מחזור יחסי','value':rv,'passed':bool(row.get('rvol_reliable') and rv is not None and rv>=1.5)},
        {'key':'volume_burst','label':'האצת מחזור בדקה','value':burst,'passed':burst is not None and burst>=1.5},
        {'key':'range_position','label':'מיקום בטווח','value':rp,'passed':rp is not None and .55<=rp<=.95},
        {'key':'move_used','label':'ניצול המהלך','value':used,'passed':used is not None and used<92},
        {'key':'gap','label':'פער','value':gap,'passed':gap is not None and abs(gap)<=8},
        {'key':'liquidity','label':'נזילות','value':volume,'passed':volume is not None and baseline is not None and volume>=1000 and baseline>=1000},
        {'key':'momentum','label':'מומנטום מוקדם','value':change,'passed':change is not None and -3<=change<=8},
    ]


def _shadow_profile(row):
    """Research-only split between opportunity and entry risk.

    It is deliberately not used by the production ranker.  The point is to
    learn whether unusual demand was present even when the exact breakout-stage
    gate was wrong, while separately measuring whether an entry was already
    stretched or collapsing.
    """
    rv=_number(row.get('rvol'));burst=_number(row.get('minute_volume_burst'))
    volume=_number(row.get('day_volume'));baseline=_number(row.get('historical_baseline_volume'))
    dollar_volume=_number(row.get('dollar_volume'));spread_bps=_number(row.get('spread_bps'));price=_number(row.get('price'))
    used=_number(row.get('intraday_move_used_pct'));position=_number(row.get('current_range_position'))
    gap=_number(row.get('snapshot_gap_pct') if row.get('snapshot_gap_pct') is not None else row.get('premarket_gap_pct'))
    change=_number(row.get('change_pct'))
    opportunity_checks={
        'reliable_rvol':bool(row.get('rvol_reliable') and rv is not None and rv>=1.5),
        'volume_acceleration':bool(burst is not None and burst>=1.5),
        'liquid_baseline':bool(volume is not None and baseline is not None and volume>=1000 and baseline>=1000),
        'liquid_dollar_volume':bool(dollar_volume is not None and dollar_volume>=1_000_000),
    }
    risk_flags={
        'move_exhausted':bool(used is not None and used>=92),
        'range_extreme':bool(position is not None and (position<.08 or position>.97)),
        'gap_extreme':bool(gap is not None and abs(gap)>8),
        'momentum_extreme':bool(change is not None and (change<-3 or change>8)),
        'unreliable_volume':not bool(row.get('rvol_reliable')),
        'wide_or_unknown_spread':spread_bps is None or spread_bps>75,
        'sub_dollar_price':price is None or price<1,
    }


    opportunity_score=round(100*sum(opportunity_checks.values())/len(opportunity_checks))
    entry_risk_score=round(100*sum(risk_flags.values())/len(risk_flags))
    # A high-volume anomaly is useful evidence that a stock deserves attention,
    # but it is not permission to enter after an exhausted or extreme move.
    # v1 averaged those hazards and could therefore label a +50%/+100% move as
    # research-eligible. v2 preserves the observation and explicitly vetoes entry.
    entry_veto_reasons=[key for key,value in risk_flags.items() if value]
    opportunity_detected=all(opportunity_checks.values())
    entry_window_ok=not entry_veto_reasons
    stage_confirmed=row.get('breakout_stage') in {'pre_breakout','early_breakout'}
    return {
        'version':'shadow-opportunity-entry-v3',
        'opportunity_score':opportunity_score,
        'entry_risk_score':entry_risk_score,
        'opportunity_checks':opportunity_checks,
        'entry_risk_flags':risk_flags,
        'opportunity_detected':opportunity_detected,
        'entry_window_ok':entry_window_ok,
        'entry_veto_reasons':entry_veto_reasons,
        'stage_confirmed':stage_confirmed,
        'research_eligible':opportunity_detected and entry_window_ok and stage_confirmed,
        'production_effect':False,
        'research_metrics_version':'entry-confirmation-v1',
    }


def _first_regular_top10(rows):
    """First regular-session Top-10 observation per ticker and trading day."""
    out=[];seen=set()
    for row in sorted(rows,key=lambda x:_number(x.get('epoch')) or 0):
        key=(row.get('trade_date'),row.get('ticker'))
        rank=_number(row.get('rank'))
        try:captured=datetime.fromtimestamp(float(row.get('epoch')),timezone.utc).astimezone(NY)
        except (TypeError,ValueError,OverflowError):continue
        if captured.weekday()>=5 or captured.date().isoformat()!=row.get('trade_date') or not (time(9,30)<=captured.time()<time(16,0)):continue
        if row.get('market_session') not in (None,'regular'):continue
        if not row.get('ticker') or not row.get('trade_date') or rank is None or not 1<=rank<=10 or key in seen:continue
        seen.add(key);out.append(row)
    return out


def _independent_top10_15m(rows):
    """Evaluated first Top-10 observations, all at a fixed 15-minute horizon."""
    return [(row,15,_number(row.get('ret15m_pct'))) for row in _first_regular_top10(rows) if _number(row.get('ret15m_pct')) is not None]


def _checkpoint_due(ny, captured_labels):
    """Return the checkpoint due now without fabricating a late snapshot.

    The old implementation required the scheduler to wake during one exact
    minute.  A normal event-loop delay could therefore lose a checkpoint.  A
    small grace window is safe because the real capture time is still stored;
    anything later is reported as missed instead of being backdated.
    """
    if ny.weekday()>=5:return None
    current=ny.hour*60+ny.minute
    for (hour,minute),label in CHECKPOINTS.items():
        target=hour*60+minute
        if label not in captured_labels and target<=current<=target+CHECKPOINT_GRACE_MINUTES:
            return label
    return None


def _session_close_utc(trade_date):
    day=date.fromisoformat(str(trade_date))
    return datetime.combine(day,time(16,0),NY).astimezone(timezone.utc)


async def _official_closes(symbols, trade_date, feed='iex'):
    """Fetch the completed regular-session daily close from Alpaca.

    This avoids evaluating a "day" with an overnight snapshot after a sleeping
    Render instance wakes up.  Missing coverage stays missing; it is never
    replaced with a current or synthetic price.
    """
    key=(os.getenv('ALPACA_API_KEY') or os.getenv('ALPACA_KEY') or '').strip()
    secret=(os.getenv('ALPACA_SECRET_KEY') or os.getenv('ALPACA_SECRET') or '').strip()
    if not key or not secret or not symbols:return {}
    import httpx
    day=date.fromisoformat(str(trade_date));start=datetime.combine(day,time(0,0),NY).astimezone(timezone.utc)
    end=start+timedelta(days=1)
    headers={'APCA-API-KEY-ID':key,'APCA-API-SECRET-KEY':secret}
    out={}
    async with httpx.AsyncClient(timeout=25) as client:
        for offset in range(0,len(symbols),100):
            chunk=symbols[offset:offset+100]
            params={'symbols':','.join(chunk),'timeframe':'1Day','start':start.isoformat(),'end':end.isoformat(),'feed':feed,'adjustment':'raw','limit':1000,'sort':'asc'}
            try:response=await client.get('https://data.alpaca.markets/v2/stocks/bars',headers=headers,params=params)
            except Exception:continue
            if response.status_code>=400:continue
            for symbol,bars in ((response.json() or {}).get('bars') or {}).items():
                for bar in bars:
                    stamp=str(bar.get('t',''))
                    try: bar_day=datetime.fromisoformat(stamp.replace('Z','+00:00')).astimezone(NY).date()
                    except (ValueError,TypeError): continue
                    if bar_day==day and (_number(bar.get('c')) or 0)>0:out[symbol]=_number(bar.get('c'))
    return out


def _target_bar(epoch, horizon):
    due=datetime.fromtimestamp(epoch,timezone.utc)+timedelta(minutes=horizon)
    return due.replace(second=0,microsecond=0)-timedelta(minutes=1)


def verified_15m_return(row):
    """Do not trust legacy snapshot returns that lack exact-bar provenance."""
    if row.get('measurement_version')!=MEASUREMENT_VERSION:return None
    ret=_number(row.get('ret15m_pct'))
    if ret is None or row.get('data_feed') not in MEASUREMENT_SETTLE_MINUTES:return None
    if row.get('bar15m_feed')!=row.get('data_feed'):return None
    try:
        stamp=datetime.fromisoformat(row['bar15m_at'].replace('Z','+00:00'))
        epoch=float(row['epoch'])
        if stamp!=_target_bar(epoch,15):return None
    except (KeyError,TypeError,ValueError,OverflowError):return None
    return ret


def _bar_jobs(rows, now):
    groups={}
    for rec in rows:
        if rec.get('measurement_version')!=MEASUREMENT_VERSION:continue
        feed=rec.get('data_feed')
        epoch=_number(rec.get('epoch'))
        if feed not in MEASUREMENT_SETTLE_MINUTES or epoch is None:continue
        if now.timestamp()-epoch>MEASUREMENT_RETRY_DAYS*86400:continue
        for horizon in HORIZONS:
            if (f'ret{horizon}m_pct' in rec and rec.get(f'bar{horizon}m_at') and rec.get(f'bar{horizon}m_feed')==feed) or rec.get(f'missed{horizon}m'):continue
            bar_at=_target_bar(epoch,horizon)
            if now<bar_at+timedelta(minutes=1+MEASUREMENT_SETTLE_MINUTES[feed]):continue
            try:close_at=datetime.fromisoformat(rec['measurement_session_close'])
            except (KeyError,TypeError,ValueError):continue
            if close_at.tzinfo is None or bar_at+timedelta(minutes=1)>close_at:continue
            groups.setdefault((feed,rec['trade_date'],rec['checkpoint']),[]).append((rec,horizon,bar_at))
    return groups


async def _historical_minute_closes(feed,symbols,start,end):
    # A failed request is not evidence that a trade did not occur.
    key=(os.getenv('ALPACA_API_KEY') or os.getenv('ALPACA_KEY') or '').strip()
    secret=(os.getenv('ALPACA_SECRET_KEY') or os.getenv('ALPACA_SECRET') or '').strip()
    if not key or not secret:raise RuntimeError('Alpaca market data is not configured')
    import httpx
    headers={'APCA-API-KEY-ID':key,'APCA-API-SECRET-KEY':secret}
    params={'symbols':','.join(symbols),'timeframe':'1Min','start':start.isoformat(),
            'end':(end+timedelta(seconds=1)).isoformat(),'feed':feed,'adjustment':'raw','limit':1000}
    prices={}
    async with httpx.AsyncClient(timeout=10) as client:
        for _ in range(4):
            response=await client.get('https://data.alpaca.markets/v2/stocks/bars',headers=headers,params=params)
            response.raise_for_status()
            doc=response.json()
            for ticker,bars in doc['bars'].items():
                for bar in bars:
                    stamp=datetime.fromisoformat(bar['t'].replace('Z','+00:00'))
                    close=_number(bar.get('c'))
                    if close is not None and close>0:prices[ticker,stamp]=close
            token=doc.get('next_page_token')
            if not token:return prices
            params['page_token']=token
    raise RuntimeError('Alpaca minute bars pagination did not complete')


def _apply_bar_jobs(jobs, prices, feed, now):
    changed={}
    for rec,horizon,bar_at in jobs:
        price=prices.get((rec['ticker'],bar_at))
        signal=_number(rec.get('signal_price'))
        if signal is None or signal<=0:continue
        if price is None:
            if now>=bar_at+timedelta(hours=1):
                rec[f'missed{horizon}m']=True
                rec[f'missed{horizon}m_reason']='no_exact_trade_bar'
                changed[id(rec)]=rec
            continue
        ret=round((price/signal-1)*100,3)
        if f'ret{horizon}m_pct' in rec and not rec.get(f'bar{horizon}m_at'):
            rec.setdefault(f'legacy_ret{horizon}m_pct',rec[f'ret{horizon}m_pct'])
        rec[f'p{horizon}m']=round(price,4)
        rec[f'ret{horizon}m_pct']=ret
        rec[f'bar{horizon}m_at']=bar_at.isoformat()
        rec[f'bar{horizon}m_feed']=feed
        if horizon in CONFIRMATION_WINDOWS:
            rec[f'confirmation_{horizon}m']={'return_pct':ret,'held_signal_price':ret>=0,'continuation_1pct':ret>=1,'gap_pct':_number(rec.get('gap_pct')),'entry_risk_score':_number((rec.get('shadow_profile') or {}).get('entry_risk_score')),'research_only':True}
        changed[id(rec)]=rec
    return list(changed.values())


def _market_stamp(row):
    try:stamp=datetime.fromisoformat(row['market_timestamp'].replace('Z','+00:00'))
    except (KeyError,TypeError,ValueError,AttributeError):return None
    return stamp if stamp.tzinfo is not None else None


def _capture_rejection(payload, label, now):
    rows=payload.get('results') or []
    expected='premarket' if label in ('08:00_pre_market','09:25_pre_open') else 'regular'
    if len(rows)<10:return 'fewer_than_ten_rows',None
    if payload.get('session')!=expected:return 'wrong_scan_session',None
    if payload.get('data_source')!='Alpaca':return 'wrong_data_source',None
    if payload.get('snapshot_failure_count'):return 'incomplete_market_universe',None
    if len({r.get('ticker') for r in rows[:10]})!=10:return 'duplicate_tickers',None
    for rank,r in enumerate(rows[:10],1):
        feed=r.get('data_feed')
        if not r.get('ticker') or (_number(r.get('price')) or 0)<=0:return 'invalid_price_or_ticker',rank
        if feed not in (('delayed_sip',) if expected=='premarket' else ('iex','sip')):return 'wrong_feed',rank
        stamp=_market_stamp(r)
        if stamp is None:return 'invalid_timestamp',rank
        age=(now-stamp).total_seconds()
        if stamp.astimezone(NY).date()!=now.astimezone(NY).date():return 'wrong_market_date',rank
        if not -2<=age<=(1200 if feed=='delayed_sip' else 180):return 'stale_market_timestamp' if age>0 else 'future_market_timestamp',rank
        if expected=='regular' and stamp.astimezone(NY).time()<time(9,30):return 'before_regular_open',rank
    return None,None


def _log_capture(label, payload, started, now, reason, rejected_rank=None, committed=0, error_type=None):
    payload=payload if isinstance(payload,dict) else {}
    rows=[]
    selected=payload.get('results')
    for rank,row in enumerate(selected[:10] if isinstance(selected,(list,tuple)) else (),1):
        if not isinstance(row,dict):continue
        stamp=_market_stamp(row)
        rows.append({'rank':rank,'ticker':row.get('ticker'),'data_feed':row.get('data_feed'),
                     'market_timestamp_source':row.get('market_timestamp_source'),
                     'market_timestamp':stamp.isoformat() if stamp else None,
                     'age_seconds':round((now-stamp).total_seconds(),3) if stamp else None})
    print('CHECKPOINT_CAPTURE_DIAG '+json.dumps({
          'checkpoint':label,'scan_id':payload.get('scan_id'),'started_at':started.isoformat(),
          'scan_completed_at':now.isoformat(),'reason':reason,'rejected_rank':rejected_rank,
          'committed':committed,'error_type':error_type,'rows':rows},separators=(',',':')),flush=True)


def install_scheduled_learning(app, scanner_engine, learning_store, strategy_version, price_fetcher=None, bar_fetcher=_historical_minute_closes, clock=None):
    utcnow=clock or (lambda:datetime.now(timezone.utc))
    state={'installed':True,'measurement_version':MEASUREMENT_VERSION,'strategy_version':strategy_version,'checkpoints':list(CHECKPOINTS.values()),'checkpoint_grace_minutes':CHECKPOINT_GRACE_MINUTES,'horizons_minutes':list(HORIZONS),'confirmation_windows_minutes':list(CONFIRMATION_WINDOWS),'periods':PERIOD_LABELS,'minimum_validation_samples':MIN_VALIDATION_SAMPLES,'last_capture':{},'missed_checkpoints':[],'last_evaluation':None,'last_market_sample_epoch':0,'last_error':None}

    def checkpoint_rows():
        loader=getattr(learning_store,'load_by_type',None)
        if callable(loader):
            since=(utcnow()-timedelta(days=60)).timestamp()
            return loader('scheduled_checkpoint',limit=6000,since_epoch=since)
        return [r for r in learning_store.load(1000000) if r.get('record_type')=='scheduled_checkpoint']

    def captured_for_day(day):
        scans={}
        for row in checkpoint_rows():
            if row.get('strategy_version')!=strategy_version or row.get('trade_date')!=day:continue
            rank=row.get('rank')
            if isinstance(rank,int) and 1<=rank<=10 and row.get('ticker'):
                scans.setdefault((row.get('checkpoint'),row.get('scan_id')),{})[rank]=row['ticker']
        return {label for (label,_),ranks in scans.items() if label and len(set(ranks.values()))==10}

    def refresh_checkpoint_state(ny):
        day=ny.date().isoformat();captured=captured_for_day(day)
        for label in captured:state['last_capture'][label]=day
        current=ny.hour*60+ny.minute;missed=[]
        close=calendar_today.get(ny.date())
        for (hour,minute),label in CHECKPOINTS.items():
            if close is False or (close and time(hour,minute)>=close):continue
            if ny.weekday()<5 and current>hour*60+minute+CHECKPOINT_GRACE_MINUTES and label not in captured:missed.append(label)
        state['missed_checkpoints']=missed
        return captured

    capture_lock=asyncio.Lock()

    async def capture(label):
        async with capture_lock:
            return await _capture_checkpoint(label)

    async def _capture_checkpoint(label):
        ny=utcnow().astimezone(NY);day=ny.date()
        if _checkpoint_due(ny,captured_for_day(day.isoformat()))!=label:return
        session_close=await capture_calendar_close(day)
        if session_close is None:
            state['last_error']='market_calendar_unavailable'
            return
        if not session_close or ny.time()>=session_close:return
        started=utcnow()
        try:
            response=await asyncio.wait_for(scanner_engine(top=10,candidates=120),timeout=75)
        except Exception as exc:
            state['last_error']=f'checkpoint_scanner_error:{type(exc).__name__}'
            _log_capture(label,{},started,utcnow(),'scanner_error',error_type=type(exc).__name__)
            return
        payload=json.loads(response.body.decode('utf-8')) if hasattr(response,'body') else response
        now=utcnow();ny=now.astimezone(NY)
        if ny.date()!=day or ny.time()>=session_close or _checkpoint_due(ny,set())!=label:
            reason,rejected_rank='capture_window_closed',None
        elif not isinstance(payload,dict):
            reason,rejected_rank='invalid_scan_payload',None
        else:
            reason,rejected_rank=_capture_rejection(payload,label,now)
        if reason:
            _log_capture(label,payload,started,now,reason,rejected_rank)
            state['last_error']=f'incomplete_or_stale_checkpoint:{label}'
            return
        key=f'{day.isoformat()}:{label}'
        scan_id=payload.get('scan_id') or key
        records=[]
        for rank,row in enumerate(payload['results'][:10],1):
            criteria=_criteria(row)
            rec={'record_type':'scheduled_checkpoint','checkpoint':label,'research_lane':'intraday_ignition' if 'intraday_ignition' in label else 'opening','trade_date':ny.date().isoformat(),'signal_time':now.isoformat(),'epoch':now.timestamp(),'scan_id':f'{key}:{scan_id}','strategy_version':strategy_version,'engine_strategy_version':(payload or {}).get('engine_strategy_version') or (payload or {}).get('strategy_version'),'ticker':row.get('ticker'),'rank':rank,'signal_price':row.get('price'),'score':row.get('score'),'stage':row.get('breakout_stage'),'quality_tier':row.get('quality_tier'),'is_predictive_signal':bool(row.get('is_predictive_signal')),'shadow_profile':_shadow_profile(row),'change_pct':row.get('change_pct'),'gap_pct':row.get('snapshot_gap_pct',row.get('premarket_gap_pct')),'rvol':row.get('rvol'),'dollar_volume':row.get('dollar_volume'),'spread_bps':row.get('spread_bps'),'catalyst_present':row.get('catalyst_present'),'catalyst_age_minutes':row.get('catalyst_age_minutes'),'catalyst_headline':row.get('catalyst_headline'),'catalyst_source':row.get('catalyst_source'),'premarket_volume':row.get('premarket_volume'),'premarket_high':row.get('premarket_high'),'premarket_low':row.get('premarket_low'),'premarket_vwap':row.get('premarket_vwap'),'distance_from_pm_high_pct':row.get('distance_from_pm_high_pct'),'distance_from_pm_vwap_pct':row.get('distance_from_pm_vwap_pct'),'minute_volume_burst':row.get('minute_volume_burst'),'move_used_pct':row.get('intraday_move_used_pct'),'range_position':row.get('current_range_position'),'gate_metrics':row.get('gate_metrics'),'criteria':criteria,'market_timestamp':row.get('market_timestamp'),'data_feed':row.get('data_feed'),'market_session':payload['session'],'observed_peak_price':row.get('price'),'observed_trough_price':row.get('price'),'minutes_to_peak':0,'minutes_to_trough':0,'peak_observed_at':now.isoformat(),'trough_observed_at':now.isoformat(),'capture_lateness_seconds':round(max(0,(now-datetime.combine(ny.date(),time(*next(k for k,v in CHECKPOINTS.items() if v==label)),NY).astimezone(timezone.utc)).total_seconds()),1)}
            for field in ('adaptive_policy_version','adaptive_policy_status','adaptive_policy_rule','adaptive_entry_candidate','market_regime'):
                rec[field]=row.get(field)
            if payload['session']=='regular':
                rec['measurement_version']=MEASUREMENT_VERSION
                rec['measurement_session_close']=datetime.combine(day,session_close,NY).astimezone(timezone.utc).isoformat()
            else:
                rec['minute_evaluation_excluded']='delayed_premarket_signal_price'
            records.append(rec)
        try:
            learning_store.upsert_many(records)
        except Exception as exc:
            _log_capture(label,payload,started,now,'store_write_failed',error_type=type(exc).__name__)
            raise
        _log_capture(label,payload,started,now,'committed',committed=len(records))
        state['last_capture'][label]=ny.date().isoformat();state['last_error']=None

    evaluation_lock=asyncio.Lock()
    attempted={}
    async def evaluate_due():
        if evaluation_lock.locked():return
        async with evaluation_lock:
            await _evaluate_due()

    async def _evaluate_due():
        now=utcnow()
        rows=[r for r in checkpoint_rows() if r.get('strategy_version')==strategy_version]
        for group,attempt in list(attempted.items()):
            if now-attempt>timedelta(minutes=5):attempted.pop(group,None)
        groups=_bar_jobs(rows,now)
        available=((g,j) for g,j in groups.items() if g not in attempted)
        for group,jobs in sorted(available,key=lambda item:item[0][1:],reverse=True)[:6]:
            attempted[group]=now
            feed=group[0];stamps=[at for _,_,at in jobs]
            try:
                prices=await bar_fetcher(feed,sorted({r['ticker'] for r,_,_ in jobs}),min(stamps),max(stamps))
            except Exception as exc:
                state['last_measurement_error']=type(exc).__name__
                continue
            updates=_apply_bar_jobs(jobs,prices,feed,now)
            if updates:
                learning_store.upsert_many(updates)
                state['last_bar_evaluation']=now.isoformat()
        # Evaluate stable history at the completed close on or before the
        # calendar horizon (7/30 days); never substitute a later live quote.
        active=[];due=[];calendar_cache={}
        for rec in rows:
            if rec.get('market_session')!='regular':continue
            try:
                trade_day=date.fromisoformat(rec['trade_date'])
                close_at=datetime.fromisoformat(rec['measurement_session_close'])
            except (KeyError,TypeError,ValueError):continue
            elapsed=now.timestamp()-float(rec.get('epoch') or 0)
            if 0<=elapsed and now<=close_at:active.append(rec)
            feed=rec.get('data_feed')
            if feed not in ('iex','sip'):continue
            for horizon,offset in (('day',0),('week',7),('month',30)):
                if rec.get(f'{horizon}_evaluation_source')=='fixed_calendar_close_v1':continue
                end_day=trade_day+timedelta(days=offset)
                # Wait until the target date is fully elapsed (except day).
                if (offset and now.astimezone(NY).date()<=end_day) or (not offset and now<close_at+timedelta(minutes=20)):continue
                if offset:
                    if end_day not in calendar_cache:
                        calendar_cache[end_day]=await fetch_market_calendar(end_day-timedelta(days=7),end_day)
                    calendar=calendar_cache[end_day]
                    if not calendar:continue
                    target=max(calendar)
                else:target=trade_day.isoformat()
                due.append((rec,horizon,target,feed))
        close_groups={}
        for rec,horizon,target,feed in due:
            close_groups.setdefault((target,feed),set()).add(rec['ticker'])
        official={}
        for (target,feed),symbols in sorted(close_groups.items(),reverse=True)[:12]:
            try:official[target,feed]=await _official_closes(sorted(symbols),target,feed)
            except Exception:continue
        changed={}
        for rec,horizon,target,feed in due:
            price=_number((official.get((target,feed)) or {}).get(rec['ticker']))
            signal=_number(rec.get('signal_price'))
            if price is None or signal is None or price<=0 or signal<=0:continue
            # Preserve old measurements for audit, whilst replacing unreliable
            # period values only once a fixed-date close is verified.
            if f'ret_{horizon}_pct' in rec:
                rec.setdefault(f'legacy_ret_{horizon}_pct',rec[f'ret_{horizon}_pct'])
            rec[f'p_{horizon}']=round(price,4)
            rec[f'ret_{horizon}_pct']=round((price/signal-1)*100,3)
            rec[f'evaluated_{horizon}_at']=now.isoformat()
            rec[f'{horizon}_evaluation_source']='fixed_calendar_close_v1'
            rec[f'{horizon}_evaluation_trade_date']=target
            changed[id(rec)]=rec
        sample_market=bool(price_fetcher and active) and now.timestamp()-state['last_market_sample_epoch']>=MARKET_SAMPLE_SECONDS
        targets=active if sample_market else []
        prices=await price_fetcher(sorted({r['ticker'] for r in targets})) if targets else {}
        if sample_market:
            for rec in targets:
                price=_number(prices.get(rec.get('ticker')));signal=_number(rec.get('signal_price'))
                if price is None or signal is None or signal<=0:continue
                elapsed_minutes=max(0,(now.timestamp()-float(rec.get('epoch') or now.timestamp()))/60)
                peak=_number(rec.get('observed_peak_price'));trough=_number(rec.get('observed_trough_price'))
                if peak is None or price>peak:
                    rec['observed_peak_price']=round(price,4);rec['minutes_to_peak']=round(elapsed_minutes,1);rec['peak_observed_at']=now.isoformat();changed[id(rec)]=rec
                if trough is None or price<trough:
                    rec['observed_trough_price']=round(price,4);rec['minutes_to_trough']=round(elapsed_minutes,1);rec['trough_observed_at']=now.isoformat();changed[id(rec)]=rec
                rec['observed_peak_return_pct']=round((float(rec.get('observed_peak_price'))/signal-1)*100,3)
                rec['observed_trough_return_pct']=round((float(rec.get('observed_trough_price'))/signal-1)*100,3)
            state['last_market_sample_epoch']=now.timestamp()
        if changed:learning_store.upsert_many(list(changed.values()))
        state['last_evaluation']=now.isoformat()

    def summary():
        all_rows=checkpoint_rows()
        rows=[r for r in all_rows if r.get('strategy_version')==strategy_version]
        evaluated=[]
        for r in rows:
            values=[(m,_number(r.get(f'ret{m}m_pct'))) for m in HORIZONS]
            values=[x for x in values if x[1] is not None]
            if values:evaluated.append((r,values[-1][0],values[-1][1]))
        # Repeated checkpoints can observe the same ticker several times in a
        # day. Use its first Top-10 observation and a fixed 15-minute horizon
        # for the headline success rate so frequent repeat scans do not inflate
        # the sample or change its measurement window.
        first_regular_top10=_first_regular_top10(rows)
        independent_top10=[(r,15,verified_15m_return(r)) for r in first_regular_top10 if verified_15m_return(r) is not None]
        features=[]
        for key,label in [(x['key'],x['label']) for x in _criteria({})]:
            vals=[ret for r,_,ret in independent_top10 if any(c.get('key')==key and c.get('passed') for c in r.get('criteria') or [])]
            features.append({'feature':key,'label':label,'signals':len(vals),'success_pct':round(100*sum(v>0 for v in vals)/len(vals),1) if vals else None,'avg_return_pct':round(sum(vals)/len(vals),3) if vals else None})
        n=len(independent_top10)
        fixed_top10=[x for x in independent_top10 if x[0].get('measurement_version')==MEASUREMENT_VERSION]
        ready=len(fixed_top10)>=MIN_VALIDATION_SAMPLES
        def cohort(items):
            vals=[ret for _,_,ret in items]
            return {'signals':len(vals),'positive_rate_pct':round(100*sum(v>0 for v in vals)/len(vals),1) if vals else None,'target1_rate_pct':round(100*sum(v>=1 for v in vals)/len(vals),1) if vals else None,'target2_rate_pct':round(100*sum(v>=2 for v in vals)/len(vals),1) if vals else None,'stop_rate_pct':round(100*sum(v<=-1 for v in vals)/len(vals),1) if vals else None,'avg_return_pct':round(sum(vals)/len(vals),3) if vals else None}
        predictive=[x for x in independent_top10 if x[0].get('is_predictive_signal') is True]
        fallback=[x for x in independent_top10 if x not in predictive]
        shadow_eligible=[x for x in evaluated if (x[0].get('shadow_profile') or {}).get('research_eligible')]
        shadow_other=[x for x in evaluated if x not in shadow_eligible]
        shadow_v3=[x for x in independent_top10 if (x[0].get('shadow_profile') or {}).get('version')=='shadow-opportunity-entry-v3']
        # Repeated scans of one ticker on one trading day are correlated.  The
        # precision target therefore uses only its first eligible observation.
        independent=[];seen_units=set()
        for x in sorted(shadow_v3,key=lambda z:float(z[0].get('epoch') or 0)):
            if not (x[0].get('shadow_profile') or {}).get('research_eligible'):continue
            unit=(x[0].get('trade_date'),x[0].get('ticker'))
            if unit in seen_units:continue
            seen_units.add(unit);independent.append(x)
        opening_v3=[x for x in shadow_v3 if x[0].get('research_lane')!='intraday_ignition']
        ignition_v3=[x for x in shadow_v3 if x[0].get('research_lane')=='intraday_ignition']
        recent=[]
        for r,m,ret in reversed(evaluated[-50:]):recent.append({'date':r.get('trade_date'),'symbol':r.get('ticker'),'checkpoint':r.get('checkpoint'),'score':r.get('score'),'close_return_pct':ret,'horizon_minutes':m,'scan_id':r.get('scan_id'),'criteria':r.get('criteria'),'day_return_pct':_number(r.get('ret_day_pct')),'week_return_pct':_number(r.get('ret_week_pct')),'month_return_pct':_number(r.get('ret_month_pct')),'minutes_to_peak':_number(r.get('minutes_to_peak')),'minutes_to_trough':_number(r.get('minutes_to_trough')),'mfe_pct':_number(r.get('observed_peak_return_pct')),'mae_pct':_number(r.get('observed_trough_return_pct')),'ret3m_pct':_number(r.get('ret3m_pct')),'ret5m_pct':_number(r.get('ret5m_pct')),'ret10m_pct':_number(r.get('ret10m_pct')),'confirmation_3m':r.get('confirmation_3m'),'confirmation_5m':r.get('confirmation_5m'),'confirmation_10m':r.get('confirmation_10m'),'entry_risk_score':_number((r.get('shadow_profile') or {}).get('entry_risk_score')),'opportunity_score':_number((r.get('shadow_profile') or {}).get('opportunity_score')),'gap_pct':_number(r.get('gap_pct')),'rvol':_number(r.get('rvol')),'premarket_volume':_number(r.get('premarket_volume')),'minute_volume_burst':_number(r.get('minute_volume_burst')),'remaining_move_proxy_pct':(round(max(0,100-_number(r.get('move_used_pct'))),2) if _number(r.get('move_used_pct')) is not None else None)})
        stock_performance=[]
        for symbol in sorted({r.get('ticker') for r in rows if r.get('ticker')}):
            own=[r for r in rows if r.get('ticker')==symbol];item={'symbol':symbol,'signals':len(own)}
            for period in PERIODS:
                vals=[_number(r.get(f'ret_{period}_pct')) for r in own if r.get(f'{period}_evaluation_source')=='fixed_calendar_close_v1'];vals=[v for v in vals if v is not None]
                item[period]={'samples':len(vals),'success_pct':round(100*sum(v>0 for v in vals)/len(vals),1) if vals else None,'avg_return_pct':round(sum(vals)/len(vals),3) if vals else None}
            peaks=[_number(r.get('minutes_to_peak')) for r in own];troughs=[_number(r.get('minutes_to_trough')) for r in own]
            peaks=[x for x in peaks if x is not None];troughs=[x for x in troughs if x is not None]
            item['median_minutes_to_peak']=round(statistics.median(peaks),1) if peaks else None;item['median_minutes_to_trough']=round(statistics.median(troughs),1) if troughs else None
            stock_performance.append(item)
        stock_performance.sort(key=lambda x:(x['signals'],x['day']['success_pct'] if x['day']['success_pct'] is not None else -1),reverse=True)
        missed=sum(sum(bool(r.get(f'missed{m}m')) for m in HORIZONS) for r in rows)
        independent_cohort=cohort(independent_top10)
        all_signal_cohort=cohort(evaluated)
        return {'has_data':bool(rows),'source':'scheduled_point_in_time_forward_validation','storage':learning_store.status(),'strategy_version':strategy_version,'signals':len(rows),'evaluated':n,'all_checkpoint_evaluated':len(evaluated),'pending':len(first_regular_top10)-n,'missed_measurement_windows':missed,'success_rate_pct':independent_cohort['positive_rate_pct'],'target1_rate_pct':independent_cohort['target1_rate_pct'],'target2_rate_pct':independent_cohort['target2_rate_pct'],'expectancy_r':independent_cohort['avg_return_pct'],'all_checkpoint_metrics':all_signal_cohort,'headline_metric':{'cohort':'first Top-10 observation per ticker per trade date during regular trading','horizon_minutes':15,'independent_samples':n,'positive_signals':sum(ret>0 for _,_,ret in independent_top10)},'cohorts':{'predictive':cohort(predictive),'watch_fallback':cohort(fallback),'shadow_entry_eligible':cohort(shadow_eligible),'shadow_other':cohort(shadow_other),'independent_top10_15m':independent_cohort,'fixed_minute_top10_15m':cohort(fixed_top10)},'precision_research':{'target_positive_rate_pct':70,'measurement_horizon_minutes':15,'minimum_independent_samples':MIN_VALIDATION_SAMPLES,'independent_entry_signals':cohort(independent),'with_fresh_catalyst':cohort([x for x in independent if x[0].get('catalyst_present')]),'without_fresh_catalyst':cohort([x for x in independent if not x[0].get('catalyst_present')]),'opening_lane':cohort(opening_v3),'intraday_ignition_lane':cohort(ignition_v3),'independence_rule':'first eligible signal per ticker per trade date','ready':len(independent)>=MIN_VALIDATION_SAMPLES},'shadow_research':{'version':'shadow-opportunity-entry-v3','production_effect':False,'hypothesis':'Require reliable acceleration, tradable dollar liquidity and acceptable spread; measure fresh catalyst separately; keep extreme conditions observable but veto entry.'},'universe_size':len({r.get('ticker') for r in rows}),'feature_learning':features,'recent_signals':recent,'stock_performance':stock_performance,'horizons_minutes':list(HORIZONS),'periods':PERIOD_LABELS,'checkpoint_health':{'captured':state.get('last_capture'),'missed':state.get('missed_checkpoints'),'grace_minutes':CHECKPOINT_GRACE_MINUTES},'validation':{'ready':ready,'minimum_samples':MIN_VALIDATION_SAMPLES,'chronological_point_in_time':True,'measurement_version':MEASUREMENT_VERSION,'fixed_minute_samples':len(fixed_top10),'legacy_snapshot_samples':sum(_number(r.get('ret15m_pct')) is not None and r.get('measurement_version')!=MEASUREMENT_VERSION for r in first_regular_top10),'weights_changed':False,'production_weights_unchanged':True,'legacy_records_excluded':len(all_rows)-len(rows)},'definitions':{'score':'התאמה לשיטה, לא הסתברות הצלחה','success_rate':'תשואה חיובית אחרי 15 דקות; האות הראשון לכל מניה בשעות המסחר','target1':'עלייה של 1% לפחות אחרי 15 דקות','target2':'עלייה של 2% לפחות אחרי 15 דקות','day':'מחיר סגירה רשמי של יום המסחר','timing':'זמן מהאות עד לשיא ולשפל שנצפו במהלך חלון המסחר'}}


    async def fetch_market_calendar(start_day,end_day):
        key=(os.getenv('ALPACA_API_KEY') or os.getenv('ALPACA_KEY') or '').strip()
        secret=(os.getenv('ALPACA_SECRET_KEY') or os.getenv('ALPACA_SECRET') or '').strip()
        if not key or not secret:return None
        try:
            import httpx
            headers={'APCA-API-KEY-ID':key,'APCA-API-SECRET-KEY':secret}
            async with httpx.AsyncClient(timeout=8) as client:
                response=await client.get('https://paper-api.alpaca.markets/v2/calendar',headers=headers,params={'start':start_day.isoformat(),'end':end_day.isoformat()})
            response.raise_for_status()
            return {row['date']:time.fromisoformat(row['close']) for row in response.json()}
        except Exception:
            return None

    calendar_today={}
    async def capture_calendar_close(day):
        if day not in calendar_today:
            result=await fetch_market_calendar(day,day)
            if result is None:return None
            calendar_today.clear()
            calendar_today[day]=result.get(day.isoformat(),False)
        return calendar_today[day]

    async def expected_market_dates(start_day,end_day):
        result=await fetch_market_calendar(start_day,end_day)
        return (sorted(result),'alpaca_calendar') if result is not None else ([], 'unavailable')


    async def weekly_report(week_start=None,week_end=None):
        today=utcnow().astimezone(NY).date()
        monday=today-timedelta(days=today.weekday())
        start_day=date.fromisoformat(week_start) if week_start else monday
        end_day=date.fromisoformat(week_end) if week_end else min(today,monday+timedelta(days=4))
        if end_day<start_day:
            return {'status':'invalid_window','week_start':start_day.isoformat(),'week_end':end_day.isoformat(),'success_rate_pct':None}
        sessions,calendar_source=await expected_market_dates(start_day,end_day)
        if calendar_source!='alpaca_calendar':
            return {'status':'calendar_unavailable','week_start':start_day.isoformat(),'week_end':end_day.isoformat(),'calendar_source':calendar_source,'success_rate_pct':None,'reason':'אין לוח מסחר מאומת; אחוז הצלחה לא חושב'}
        session_set=set(sessions)
        rows=[r for r in checkpoint_rows() if r.get('strategy_version')==strategy_version and r.get('trade_date') in session_set]
        first=_first_regular_top10(rows)
        per_day=[]
        evaluated=[]
        for day in sessions:
            day_rows=[r for r in first if r.get('trade_date')==day]
            day_eval=[r for r in day_rows if _number(r.get('ret15m_pct')) is not None]
            evaluated.extend(day_eval)
            positives=sum(_number(r.get('ret15m_pct'))>0 for r in day_eval)
            per_day.append({'trade_date':day,'regular_signals':len(day_rows),'evaluated_15m':len(day_eval),'fixed_minute_evaluated_15m':sum(r.get('measurement_version')==MEASUREMENT_VERSION for r in day_eval),'positive_15m':positives,'success_rate_pct':round(100*positives/len(day_eval),1) if day_eval else None,'checkpoints':sorted({r.get('checkpoint') for r in day_rows if r.get('checkpoint')})})
        expected=len(sessions)
        covered=sum(x['regular_signals']>=10 for x in per_day)
        fully_evaluated=sum(x['evaluated_15m']>=10 for x in per_day)
        samples=len(evaluated);positives=sum(_number(r.get('ret15m_pct'))>0 for r in evaluated)
        complete=expected>0 and covered==expected and fully_evaluated==expected
        ready=complete and samples>=MIN_VALIDATION_SAMPLES
        if not sessions:status='no_market_sessions'
        elif samples==0:status='no_regular_session_signals'
        elif not complete:status='partial_week_coverage'
        elif not ready:status='insufficient_samples'
        else:status='ready'
        return {'status':status,'week_start':start_day.isoformat(),'week_end':end_day.isoformat(),'calendar_source':calendar_source,'expected_sessions':expected,'covered_sessions':covered,'fully_evaluated_sessions':fully_evaluated,'coverage_pct':round(100*covered/expected,1) if expected else None,'signals':sum(x['regular_signals'] for x in per_day),'evaluated_15m':samples,'positive_15m':positives,'observed_positive_rate_pct':round(100*positives/samples,1) if samples else None,'success_rate_pct':round(100*positives/samples,1) if ready else None,'minimum_validation_samples':MIN_VALIDATION_SAMPLES,'per_session':per_day,'reason':None if ready else 'אין כיסוי מלא לכל ימי המסחר או שאין מספיק דגימות בלתי תלויות'}

    @app.get('/api/learning/session-audit')
    async def session_audit(trade_date:date):
        """Read-only calendar-verified audit of durable checkpoint batches."""
        now=utcnow().astimezone(NY)
        out={'trade_date':trade_date.isoformat(),'measurement_version':MEASUREMENT_VERSION}
        age_days=(now.date()-trade_date).days
        if age_days<0:return {**out,'status':'session_not_closed'}
        if age_days>=60:return {**out,'status':'outside_audit_retention'}
        calendar=await fetch_market_calendar(trade_date,trade_date)
        if calendar is None:return {**out,'status':'calendar_unavailable'}
        close=calendar.get(out['trade_date'])
        if close is None:return {**out,'status':'no_market_session','calendar_source':'alpaca_calendar'}
        close_at=datetime.combine(trade_date,close,NY)
        if now<close_at:return {**out,'status':'session_not_closed','market_close':close_at.isoformat()}
        labels=[label for (h,m),label in CHECKPOINTS.items() if time(h,m)<close]
        groups={}
        for row in checkpoint_rows():
            if row.get('trade_date')!=out['trade_date'] or row.get('strategy_version')!=strategy_version:continue
            label,scan=row.get('checkpoint'),row.get('scan_id')
            if label in labels and scan:groups.setdefault((label,scan),[]).append(row)
        full={}
        for (label,scan),rows in groups.items():
            if len(rows)!=10 or {r.get('rank') for r in rows}!=set(range(1,11)):continue
            tickers={r.get('ticker') for r in rows}
            if len(tickers)!=10 or not all(tickers):continue
            full.setdefault(label,[]).append((scan,rows))
        batches=[]
        all_complete_rows=[]
        for label in labels:
            if label not in full:continue
            _,rows=min(full[label],key=lambda pair:(min(_number(r.get('epoch')) or 0 for r in pair[1]),pair[0]))
            fixed=[r for r in rows if r.get('measurement_version')==MEASUREMENT_VERSION and r.get('market_session')=='regular']
            all_complete_rows.extend(rows)
            batches.append({'checkpoint':label,'rows':len(rows),'complete_scan_count':len(full[label]),
                            'fixed_minute_rows':len(fixed),
                            'evaluated_15m':sum(_number(r.get('ret15m_pct')) is not None for r in fixed),
                            'missing_exact_bar_15m':sum(r.get('missed15m_reason')=='no_exact_trade_bar' for r in fixed)})
        independent=sum(r.get('measurement_version')==MEASUREMENT_VERSION
                        for r,_,_ in _independent_top10_15m(all_complete_rows))
        return {**out,'status':'closed','calendar_source':'alpaca_calendar','market_close':close_at.isoformat(),
                'storage':learning_store.status(),'expected_checkpoints':labels,
                'missing_checkpoints':[label for label in labels if label not in full],'batches':batches,
                'fixed_minute_evaluated_15m':sum(b['evaluated_15m'] for b in batches),
                'independent_fixed_minute_evaluated_15m':independent}

    @app.post('/api/learning/capture-due')
    async def capture_due_checkpoint():
        ny=utcnow().astimezone(NY)
        close=await capture_calendar_close(ny.date()) if ny.weekday()<5 else False
        captured=refresh_checkpoint_state(ny)
        label=_checkpoint_due(ny,captured) if close is not False and (close is None or ny.time()<close) else None
        if label:
            await capture(label)
            captured=refresh_checkpoint_state(utcnow().astimezone(NY))
        saved=bool(label and state['last_capture'].get(label)==ny.date().isoformat())
        result={'checkpoint_due':bool(label),'checkpoint':label,'captured':saved,'last_capture':state.get('last_capture',{}),'missed_checkpoints':state.get('missed_checkpoints',[]),'last_error':state.get('last_error'),'strategy_version':strategy_version}
        print('CHECKPOINT_MONITOR '+json.dumps({'trade_date':ny.date().isoformat(),'calendar_available':close is not None,'trading_day':bool(close),'checkpoint_due':bool(label),'checkpoint':label,'captured':saved,'missed_checkpoints':result['missed_checkpoints'],'last_error':result['last_error']},separators=(',',':')),flush=True)
        return result

    @app.get('/api/learning/weekly-summary')
    async def scheduled_weekly_summary(week_start:str=None,week_end:str=None):
        await evaluate_due()
        return await weekly_report(week_start,week_end)

    async def loop():
        while True:
            try:
                ny=utcnow().astimezone(NY)
                if ny.weekday()<5:
                    captured=refresh_checkpoint_state(ny)
                    label=_checkpoint_due(ny,captured)
                    if label:await capture(label)
            except Exception as e:state['last_error']=f'{type(e).__name__}: {e}'
            await asyncio.sleep(20)

    async def evaluation_loop():
        while True:
            try:await evaluate_due()
            except Exception as exc:state['last_evaluation_error']=type(exc).__name__
            await asyncio.sleep(60)

    tasks=[]
    @app.on_event('startup')
    async def _start_learning_scheduler():
        tasks.extend(asyncio.create_task(job()) for job in (loop,evaluation_loop))

    @app.on_event('shutdown')
    async def _stop_learning_scheduler():
        for task in tasks:task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
        tasks.clear()

    @app.on_event('startup')
    async def audit_learning_store_on_startup():
        try:
            point_in_time = summary()
            stored = checkpoint_rows()
            by_horizon = {}
            for horizon, field in (("day", "ret_day_pct"), ("week", "ret_week_pct"), ("month", "ret_month_pct")):
                vals = [_number(row.get(field)) for row in stored
                        if row.get("record_type") == "scheduled_checkpoint"
                        and row.get("strategy_version") == strategy_version]
                vals = [value for value in vals if value is not None]
                by_horizon[horizon] = {
                    "samples": len(vals),
                    "positive": sum(value > 0 for value in vals),
                    "success_pct": round(100 * sum(value > 0 for value in vals) / len(vals), 1) if vals else None,
                    "mean_return_pct": round(sum(vals) / len(vals), 3) if vals else None,
                }

            long_loader = getattr(learning_store, "load_long_daily", None)
            long_rows = [row for row in (long_loader(10000) if long_loader else stored)
                         if row.get("record_type") == "long_daily_prediction"]
            by_day = {}
            for row in long_rows:
                by_day.setdefault(row.get("trade_date"), []).append(row)
            long_days = []
            for trade_date in sorted(day for day in by_day if day)[-30:]:
                records = by_day[trade_date]
                done = [row for row in records
                        if row.get("forecast_closed") and _number(row.get("actual_return_pct")) is not None]
                long_days.append({
                    "trade_date": trade_date,
                    "selected": len(records),
                    "evaluated": len(done),
                    "direction_correct": sum(bool(row.get("forecast_direction_correct")) for row in done),
                    "direction_accuracy_pct": round(100 * sum(bool(row.get("forecast_direction_correct")) for row in done) / len(done), 1) if done else None,
                    "mean_actual_return_pct": round(sum(_number(row.get("actual_return_pct")) for row in done) / len(done), 3) if done else None,
                })
            long_done = [row for row in long_rows
                         if row.get("forecast_closed") and _number(row.get("actual_return_pct")) is not None]
            snapshot = {
                "strategy_version": strategy_version,
                "storage": point_in_time.get("storage"),
                "saved_checkpoint_rows": point_in_time.get("signals"),
                "evaluated_independent_15m": point_in_time.get("headline_metric", {}).get("independent_samples"),
                "positive_independent_15m": point_in_time.get("headline_metric", {}).get("positive_signals"),
                "success_rate_15m_pct": point_in_time.get("success_rate_pct"),
                "target1_15m_pct": point_in_time.get("target1_rate_pct"),
                "target2_15m_pct": point_in_time.get("target2_rate_pct"),
                "scheduled_return_by_horizon": by_horizon,
                "long_daily_saved_rows": len(long_rows),
                "long_daily_evaluated_rows": len(long_done),
                "long_daily_direction_accuracy_pct": round(100 * sum(bool(row.get("forecast_direction_correct")) for row in long_done) / len(long_done), 1) if long_done else None,
                "long_daily_days": long_days,
                "missed_measurement_windows": point_in_time.get("missed_measurement_windows"),
                "checkpoint_health": point_in_time.get("checkpoint_health"),
            }
            print("LEARNING_AUDIT_SNAPSHOT " + json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")), flush=True)
        except Exception as exc:
            print(f"LEARNING_AUDIT_SNAPSHOT_ERROR {type(exc).__name__}", flush=True)

    @app.get('/api/learning/scheduled-status')
    async def scheduled_status():return state

    for route in list(app.routes):
        if getattr(route,'path',None) in {'/api/learning/summary','/api/learning/forward-validation','/api/learning/stock/{symbol}'}:
            app.router.routes.remove(route)

    @app.get('/api/learning/summary')
    async def scheduled_summary():
        await evaluate_due()
        result=summary()
        result['weekly_summary']=await weekly_report()
        return result

    @app.get('/api/learning/forward-validation')
    async def scheduled_forward_validation():
        await evaluate_due()
        return summary()

    @app.get('/api/learning/stock/{symbol}')
    async def scheduled_stock_learning(symbol:str):
        await evaluate_due();symbol=symbol.upper().strip();data=summary()
        rows=[r for r in checkpoint_rows() if r.get('strategy_version')==strategy_version and r.get('ticker')==symbol]
        profile=next((x for x in data.get('stock_performance') or [] if x.get('symbol')==symbol),None)
        return {'has_data':bool(rows),'symbol':symbol,'signals':len(rows),'profile':profile,'rows':[{'date':r.get('trade_date'),'score':r.get('score'),'gap_pct':r.get('gap_pct'),'rvol_open':r.get('rvol'),'day_return_pct':_number(r.get('ret_day_pct')),'week_return_pct':_number(r.get('ret_week_pct')),'month_return_pct':_number(r.get('ret_month_pct')),'minutes_to_peak':_number(r.get('minutes_to_peak')),'minutes_to_trough':_number(r.get('minutes_to_trough'))} for r in reversed(rows[-50:])],'validation':data.get('validation'),'definitions':data.get('definitions')}

    return state

