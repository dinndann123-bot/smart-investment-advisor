import unittest
from datetime import datetime,timedelta,timezone
from adaptive_learning import build_dashboard,fit_policy,annotate,metrics
from scheduled_learning import MEASUREMENT_VERSION, _target_bar

def row(day,i,ret=1,spread=20,version=MEASUREMENT_VERSION,quality='predictive'):
    epoch=datetime.fromisoformat(day+'T15:00:00+00:00').timestamp()
    return dict(record_type='scheduled_checkpoint',trade_date=day,ticker=f'T{i}',rank=i+1,
                epoch=epoch,market_session='regular',measurement_version=version,data_feed='iex',
                bar15m_at=_target_bar(epoch,15).isoformat(),bar15m_feed='iex',
                ret15m_pct=ret,spread_bps=spread,dollar_volume=3_000_000,gap_pct=2,
                quality_tier=quality,is_predictive_signal=quality=='predictive')

class AdaptiveTest(unittest.TestCase):
    def test_first_pending_not_replaced_and_legacy_excluded(self):
        r=row('2026-12-07',0,None);repeat={**r,'epoch':r['epoch']+60,'ret15m_pct':4}
        legacy=row('2026-12-07',1,1,version='legacy')
        good=row('2026-12-08',0,1)
        out=build_dashboard([r,repeat,legacy,good],[],{'connected':True})
        self.assertEqual(out['periods']['15m']['signals'],3)
        self.assertEqual(out['periods']['15m']['samples'],1)
        self.assertEqual(out['periods']['15m']['success_pct'],100)
        self.assertEqual(out['periods']['15m']['coverage_pct'],33.3)
        self.assertEqual(out['legacy_15m']['samples'],2)

    def test_snapshot_without_exact_bar_is_not_validated(self):
        bad=row('2026-12-07',0,10)
        bad.pop('bar15m_at')
        self.assertIsNone(metrics([bad])['success_pct'])

    def test_week_only_verified_close_and_zero_not_win(self):
        old={**row('2026-12-07',0,0),'ret_week_pct':50}
        valid={**row('2026-12-07',1,-1),'ret_week_pct':-3,'week_evaluation_source':'fixed_calendar_close_v1'}
        d=build_dashboard([old,valid],[],{'connected':True})
        self.assertEqual(d['periods']['week']['samples'],1)
        self.assertEqual(d['periods']['week']['success_pct'],0)
        self.assertEqual(d['periods']['15m']['success_pct'],0)

    def test_weekend_forecast_not_in_dashboard(self):
        d=build_dashboard([],[
            {"trade_date":"2026-12-26","ticker":"A","forecast_closed":False},
            {"trade_date":"2026-12-22","ticker":"B","forecast_closed":False},
        ],{"connected":True})
        self.assertEqual(d["long_daily"]["metrics"]["signals"],1)
        self.assertEqual(d["long_daily"]["invalid_session_rows_excluded"],1)

    def test_long_direction_separate(self):
        d=build_dashboard([],[
            {'trade_date':'2026-12-07','ticker':'A','forecast_return_pct':-1,'actual_return_pct':-2,'forecast_closed':True},
            {'trade_date':'2026-12-07','ticker':'B','forecast_return_pct':1,'actual_return_pct':-2,'forecast_closed':True},
            {'trade_date':'2026-12-07','ticker':'C','forecast_return_pct':1,'actual_return_pct':1,'forecast_closed':False},
        ],{'connected':True})
        self.assertEqual(d['long_daily']['metrics']['success_pct'],50)
        self.assertEqual(d['long_daily']['metrics']['samples'],2)
        self.assertIsNone(d['periods']['15m']['success_pct'])

    def dataset(self,fail_holdout=False):
        start=datetime(2026,10,1,tzinfo=timezone.utc)
        days=[(start+timedelta(days=i)).date().isoformat() for i in range(90)
              if (start+timedelta(days=i)).weekday()<5][:40]
        rows=[]
        for j,day in enumerate(days):
            for i in range(10):
                # Half high liquidity with positive net returns; other half negative.
                quality=i<6
                rt=1 if quality else -1
                if fail_holdout and j>=28:rt=-rt
                rows.append(row(day,i,rt,20 if quality else 200))
        return rows

    def test_chronological_policy_pass_and_annotate(self):
        now=datetime(2026,12,26,tzinfo=timezone.utc)
        policy=fit_policy(self.dataset(),now)
        self.assertEqual(policy['status'],'validated')
        self.assertGreaterEqual(policy['test']['samples'],30)
        good=row('2026-12-22',0,0,20)
        bad=row('2026-12-22',1,0,None)
        annotate([good,bad],policy)
        self.assertIs(good['adaptive_entry_candidate'],True)
        self.assertIs(bad['adaptive_entry_candidate'],False)

    def test_holdout_failure_and_insufficient_coverage_never_activate(self):
        now=datetime(2026,12,26,tzinfo=timezone.utc)
        p=fit_policy(self.dataset(True),now)
        self.assertEqual(p['status'],'holdout_failed')
        self.assertIsNone(p['rule'])
        sparse=[{**r,'ret15m_pct':None} if i%2 else r for i,r in enumerate(self.dataset())]
        p=fit_policy(sparse,now)
        self.assertEqual(p['status'],'collecting')
        self.assertIsNone(p['rule'])

    def test_same_day_excluded_from_learning(self):
        now=datetime(2026,12,7,18,tzinfo=timezone.utc)
        self.assertEqual(fit_policy([row('2026-12-07',i) for i in range(10)],now)['eligible_days'],0)

if __name__=='__main__':unittest.main()
