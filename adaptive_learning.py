"""Point-in-time learning metrics and conservative chronological policy validation.

Only exact 15-minute returns are eligible for training. A candidate policy is
selected on older dates, checked on untouched newer dates, and can only flag
existing predictive candidates; it does not place orders or fabricate returns.
"""
from datetime import datetime, timedelta, timezone
from collections import defaultdict
import math

from scheduled_learning import _first_regular_top10, MEASUREMENT_VERSION, verified_15m_return

POLICY_VERSION = "adaptive-entry-v1"
MIN_TRAIN, MIN_TEST = 50, 30
MIN_COVERAGE = .70
TARGET = 70.0


def number(v):
    try:
        x = float(v)
        return x if math.isfinite(x) and not isinstance(v, bool) else None
    except (TypeError, ValueError, OverflowError):
        return None


def fixed_return(row):
    return verified_15m_return(row)


def metrics(rows, getter=fixed_return):
    vals = [v for r in rows if (v := getter(r)) is not None]
    n = len(vals)
    return {"signals": len(rows), "samples": n, "positive": sum(v > 0 for v in vals),
            "success_pct": round(100 * sum(v > 0 for v in vals) / n, 1) if n else None,
            "mean_return_pct": round(sum(vals) / n, 3) if n else None,
            "coverage_pct": round(100 * n / len(rows), 1) if rows else None}


def spread_ok(r, max_spread=75, min_dollars=1_000_000):
    spread, volume = number(r.get("spread_bps")), number(r.get("dollar_volume"))
    return spread is not None and 0 <= spread <= max_spread and volume is not None and volume >= min_dollars


def _predictive(r):
    return r.get("is_predictive_signal") is True and r.get("quality_tier") == "predictive"


def _matches(r, rule):
    if not _predictive(r) or not spread_ok(r, rule["spread"], rule["dollars"]):
        return False
    if rule["catalyst"] and r.get("catalyst_present") is not True:
        return False
    if rule["max_gap"] is not None:
        gap = number(r.get("gap_pct", r.get("snapshot_gap_pct")))
        if gap is None or abs(gap) > rule["max_gap"]:
            return False
    if rule.get("later_session"):
        # Scheduled records have a checkpoint; live rows carry the true scan time.
        try:
            from scheduled_learning import NY
            stamp=datetime.fromtimestamp(float(r["epoch"]),timezone.utc) if r.get("epoch") is not None else datetime.fromisoformat(r["generated_at"])
            if (stamp.astimezone(NY).hour,stamp.astimezone(NY).minute)<(10,15):return False
        except (KeyError,TypeError,ValueError,OverflowError):return False
    return True


RULES = [
    {"id": "liquid75", "spread": 75, "dollars": 1_000_000, "catalyst": False, "max_gap": None},
    {"id": "liquid40", "spread": 40, "dollars": 1_000_000, "catalyst": False, "max_gap": None},
    {"id": "liquid75_gap4", "spread": 75, "dollars": 1_000_000, "catalyst": False, "max_gap": 4},
    {"id": "liquid75_news", "spread": 75, "dollars": 1_000_000, "catalyst": True, "max_gap": None},
    {"id": "liquid75_later_session", "spread": 75, "dollars": 1_000_000, "catalyst": False,
     "max_gap": None, "later_session": True, "prospective_test_from": "2026-12-28"},
]


def _net_proxy(r):
    gross, spread = fixed_return(r), number(r.get("spread_bps"))
    # Approximate one round-trip quoted spread, not a fill or realized profit.
    if gross is None or spread is None or not 0 <= spread <= 10000:
        return None
    return gross - spread / 100


def _eligible_stats(m, min_n):
    return m["samples"] >= min_n and (m["coverage_pct"] or 0) >= MIN_COVERAGE * 100


def fit_policy(rows, now=None):
    now = now or datetime.now(timezone.utc)
    # Exclude today's cohort to prevent leakage across intra-day decisions.
    from scheduled_learning import NY
    since = (now - timedelta(days=180)).date().isoformat()
    today = now.astimezone(NY).date().isoformat()
    first = _first_regular_top10([r for r in rows if since <= str(r.get("trade_date", "")) < today])
    all_rows = [r for r in first if r.get("measurement_version") == MEASUREMENT_VERSION and _predictive(r)]
    days = sorted({r["trade_date"] for r in all_rows})
    out = {"version": POLICY_VERSION, "status": "collecting", "rule": None,
           "target_pct": TARGET, "train_min": MIN_TRAIN, "test_min": MIN_TEST,
           "test": None, "baseline_test": None, "train": None, "split_date": None,
           "candidate_count": len(RULES), "eligible_days": len(days)}
    if len(days) < 10:
        return out
    boundary = days[min(len(days)-3, max(5, int(len(days)*.70)))]
    train = [r for r in all_rows if r["trade_date"] < boundary]
    test = [r for r in all_rows if r["trade_date"] >= boundary]
    baseline_train, baseline_test = metrics(train, _net_proxy), metrics(test, _net_proxy)
    out.update(split_date=boundary, baseline_test=baseline_test, baseline_train=baseline_train)
    if not _eligible_stats(baseline_train, MIN_TRAIN) or not _eligible_stats(baseline_test, MIN_TEST):
        return out
    choices = []
    for rule in RULES:
        m = metrics([r for r in train if _matches(r, rule)], _net_proxy)
        if _eligible_stats(m, MIN_TRAIN) and m["samples"] >= .30 * baseline_train["samples"]:
            choices.append((m["success_pct"], m["mean_return_pct"], rule, m))
    if not choices:
        return out
    _, _, rule, train_metrics = max(choices, key=lambda x: (x[0], x[1]))
    # A hypothesis proposed after reviewing the historic sample cannot use
    # that same sample as an untouched holdout.
    if rule.get("prospective_test_from") and boundary<rule["prospective_test_from"]:
        out.update(train=train_metrics,candidate=rule["id"],status="collecting")
        return out
    measured = metrics([r for r in test if _matches(r, rule)], _net_proxy)
    out.update(train=train_metrics, test=measured, candidate=rule["id"], status="holdout_failed")
    if (_eligible_stats(measured, MIN_TEST) and measured["samples"] >= .30 * baseline_test["samples"]
            and measured["success_pct"] >= TARGET and measured["success_pct"] >= baseline_test["success_pct"] + 5
            and measured["mean_return_pct"] > max(0, baseline_test["mean_return_pct"])):
        out.update(rule=rule, status="validated")
    return out


def annotate(rows, policy):
    rule = policy.get("rule") if policy.get("status") == "validated" else None
    for r in rows:
        r["adaptive_policy_version"] = POLICY_VERSION
        r["adaptive_policy_status"] = policy.get("status", "collecting")
        r["adaptive_policy_rule"] = rule["id"] if rule else None
        r["adaptive_entry_candidate"] = _matches(r, rule) if rule else None


def _period(row, horizon):
    if horizon == "15m":
        return fixed_return(row)
    # Do not mix old, late snapshots with fixed calendar-close measurements.
    if row.get(f"{horizon}_evaluation_source") != "fixed_calendar_close_v1":
        return None
    return number(row.get(f"ret_{horizon}_pct"))


def build_dashboard(rows, long_rows, storage, now=None):
    first = _first_regular_top10([r for r in rows if r.get("record_type") == "scheduled_checkpoint"])
    grouped = defaultdict(list)
    for r in first:
        grouped[r["trade_date"]].append(r)
    periods = ("15m", "day", "week", "month")
    series = []
    days = sorted(grouped)
    cumulative = []
    for i, day in enumerate(days):
        cumulative += grouped[day]
        rolling = [r for d in days[max(0, i-19):i+1] for r in grouped[d]]
        series.append({"date": day, "daily": metrics(grouped[day]),
                       "rolling": metrics(rolling), "cumulative": metrics(cumulative)})
    long_first = {}
    excluded_long=0
    for r in long_rows:
        try:valid_weekday=datetime.fromisoformat(r["trade_date"]).weekday()<5
        except (KeyError,ValueError,TypeError):valid_weekday=False
        if not valid_weekday:
            excluded_long+=1
            continue
        if r.get("trade_date") and r.get("ticker"):
            long_first.setdefault((r["trade_date"], r["ticker"]), r)
    long_grouped = defaultdict(list)
    for (day, _), r in long_first.items():
        long_grouped[day].append(r)

    def direction(r):
        actual, forecast = number(r.get("actual_return_pct")), number(r.get("forecast_return_pct"))
        if not r.get("forecast_closed") or actual is None or forecast is None:
            return None
        return 1.0 if actual * forecast > 0 else 0.0

    long_curve, cumulative_long = [], []
    for day in sorted(long_grouped):
        cumulative_long += long_grouped[day]
        long_curve.append({"date": day, "daily": metrics(long_grouped[day], direction),
                           "cumulative": metrics(cumulative_long, direction)})
    return {"available": bool(storage.get("connected")), "storage": storage,
            "target_pct": TARGET, "periods": {p: metrics(first, lambda r: _period(r, p)) for p in periods},
            "legacy_15m": metrics(first, lambda r: number(r.get("ret15m_pct"))),
            "curve": series, "long_daily": {"metrics": metrics(cumulative_long, direction), "curve": long_curve, "invalid_session_rows_excluded":excluded_long},
            "segments": {
                "predictive": metrics([r for r in first if _predictive(r)]),
                "watch": metrics([r for r in first if not _predictive(r)]),
                "liquid": metrics([r for r in first if spread_ok(r)]),
                "other_liquidity": metrics([r for r in first if not spread_ok(r)]),
                "opening": metrics([r for r in first if r.get("checkpoint") == "09:45_post_open"]),
                "intraday": metrics([r for r in first if r.get("checkpoint") != "09:45_post_open"]),
                "adaptive": metrics([r for r in first if r.get("adaptive_entry_candidate") is True]),
                "risk_on": metrics([r for r in first if r.get("market_regime")=="risk_on"]),
                "risk_off": metrics([r for r in first if r.get("market_regime")=="risk_off"]),
                "mixed_market": metrics([r for r in first if r.get("market_regime")=="mixed"]),
            },
            "policy": fit_policy(first, now),
            "method": "first ticker per NY trading day; fixed minute only; rolling 20 observed trading dates",
            "long_daily_scope": "daily direction forecast for long-list stocks, not long-term investment success"}
