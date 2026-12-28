import unittest
from datetime import datetime
from unittest.mock import patch

from market_session_monitor import NY, phase, check_capture, check_readiness, audit


class MonitorTests(unittest.TestCase):
    def test_trading_window_and_weekend(self):
        self.assertEqual(phase(datetime(2026, 12, 28, 7, 39, tzinfo=NY)), "off")
        self.assertEqual(phase(datetime(2026, 12, 28, 9, 25, tzinfo=NY)), "monitor")
        self.assertEqual(phase(datetime(2026, 12, 28, 16, 23, tzinfo=NY)), "audit")
        self.assertEqual(phase(datetime(2026, 12, 28, 16, 30, tzinfo=NY)), "off")
        self.assertEqual(phase(datetime(2026, 12, 27, 9, 25, tzinfo=NY)), "off")

    @patch("market_session_monitor.request_json", return_value={"checkpoint_due": True, "captured": False})
    def test_missing_due_capture_is_failure(self, request):
        with self.assertRaises(RuntimeError):
            check_capture()

    @patch("market_session_monitor.request_json", side_effect=[
        {"ok": True, "alpaca_configured": True},
        {"durable": True, "connected": False}
    ])
    def test_disconnected_storage_is_failure(self, request):
        with self.assertRaises(RuntimeError):
            check_readiness()

    @patch("market_session_monitor.request_json", return_value={
        "trade_date": "2026-12-28", "status": "closed", "storage": {"durable": True, "connected": True},
        "expected_checkpoints": ["09:45_post_open"], "batches": [], "independent_fixed_minute_evaluated_15m": 0
    })
    def test_audit_cannot_count_missing_checkpoint_as_success(self, request):
        with self.assertRaises(RuntimeError):
            audit(datetime(2026, 12, 28, 16, 23, tzinfo=NY))


if __name__ == "__main__":
    unittest.main()
