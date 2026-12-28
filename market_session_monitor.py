"""Bounded GitHub Actions monitor for the existing market research service.

Cron starts are best-effort; once a runner starts, poll the real checkpoint API
at short intervals through the market session. Never invent a late checkpoint.
"""
import json
import sys
import time
from datetime import datetime, timezone
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

BASE = "https://smart-investment-advisor-yjtz.onrender.com"
NY = ZoneInfo("America/New_York")
POLL_SECONDS = 90
RUN_SECONDS = 315 * 60
START_MINUTE = 7 * 60 + 40
AUDIT_MINUTE = 16 * 60 + 23
END_MINUTE = 16 * 60 + 30


def minute(now):
    return now.hour * 60 + now.minute


def phase(now):
    """Stop outside weekdays and the bounded NY research window."""
    if now.weekday() >= 5:
        return "off"
    if START_MINUTE <= minute(now) < AUDIT_MINUTE:
        return "monitor"
    if AUDIT_MINUTE <= minute(now) < END_MINUTE:
        return "audit"
    return "off"


def request_json(path, method="GET"):
    req = Request(BASE + path, method=method, headers={"Accept": "application/json"})
    with urlopen(req, timeout=95) as response:
        data = json.load(response)
    if not isinstance(data, dict):
        raise ValueError("response was not a JSON object")
    return data


def check_capture():
    data = request_json("/api/learning/capture-due", "POST")
    print("CHECKPOINT", json.dumps({k: data.get(k) for k in (
        "checkpoint_due", "checkpoint", "captured", "missed_checkpoints", "last_error"
    )}), flush=True)
    if data.get("checkpoint_due") and data.get("captured") is not True:
        raise RuntimeError("Due checkpoint was not saved; retry within its original window")


def check_readiness():
    status = request_json("/api/status")
    storage = request_json("/api/learning/storage-status")
    if not status.get("ok") or not status.get("alpaca_configured"):
        raise RuntimeError("Alpaca or app not configured")
    if not storage.get("durable") or not storage.get("connected"):
        raise RuntimeError("Durable learning storage unavailable")
    scanner = request_json("/api/scanner/day?top=10&candidates=80")
    job = scanner.get("scanner_job") or {}
    health = scanner.get("market_data_health") or job.get("market_data_health") or {}
    print("READINESS", json.dumps({
        "status": job.get("status"), "session": scanner.get("session"),
        "quality": health.get("quality"), "rows": len(scanner.get("results") or []),
        "generated_at": scanner.get("generated_at"), "storage_connected": True,
        "durable": True,
    }), flush=True)
    if job.get("status") == "error" or health.get("quality") in {
        "feed_failure", "scanner_timeout", "scanner_error"
    }:
        raise RuntimeError("Scanner not healthy: " + str(job.get("error") or health.get("quality")))


def audit(now):
    day = now.date().isoformat()
    result = request_json("/api/learning/session-audit?trade_date=" + day)
    if result.get("trade_date") != day:
        raise RuntimeError("Incorrect audit date")
    if result.get("status") == "no_market_session" and result.get("calendar_source") == "alpaca_calendar":
        print("Confirmed market holiday", flush=True)
        return
    if result.get("status") != "closed":
        raise RuntimeError("Audit requires a confirmed closed market session")
    storage = result.get("storage") or {}
    if not storage.get("durable") or not storage.get("connected"):
        raise RuntimeError("Durable storage unavailable")
    expected = set(result.get("expected_checkpoints") or [])
    saved = {b["checkpoint"] for b in result.get("batches", []) if b.get("rows") == 10}
    print("SESSION_AUDIT", json.dumps({
        "trade_date": day, "expected": sorted(expected), "saved": sorted(saved),
        "missing": sorted(expected - saved),
        "independent_15m": result.get("independent_fixed_minute_evaluated_15m"),
    }), flush=True)
    if not expected or saved != expected:
        raise RuntimeError("Missing checkpoint batches: " + str(sorted(expected - saved)))
    if result.get("independent_fixed_minute_evaluated_15m", 0) < 10:
        raise RuntimeError("Fewer than ten independent 15-minute evaluations")


def main():
    deadline = time.monotonic() + RUN_SECONDS
    next_readiness = 0
    errors = 0
    while time.monotonic() < deadline:
        now = datetime.now(timezone.utc).astimezone(NY)
        mode = phase(now)
        if mode == "off":
            print("Outside research window; no capture verified:", now.isoformat(), flush=True)
            return 0
        if mode == "audit":
            audit(now)
            return 0
        start = time.monotonic()
        try:
            check_capture()
            if start >= next_readiness:
                check_readiness()
                next_readiness = start + 300
            errors = 0
        except Exception as exc:
            errors += 1
            print("MONITOR_ERROR", type(exc).__name__, str(exc), flush=True)
            if errors >= 5:
                raise
        time.sleep(max(1, POLL_SECONDS - (time.monotonic() - start)))
    print("Bounded monitor finished; follow-on scheduled job can resume.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
