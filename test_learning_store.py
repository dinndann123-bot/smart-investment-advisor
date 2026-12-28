import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import learning_store


class LearningStoreHistoryTests(unittest.TestCase):
    def test_checkpoint_batch_is_atomic_and_preserves_unrelated_history(self):
        with tempfile.TemporaryDirectory() as folder:
            previous_path=learning_store.SQLITE_PATH
            learning_store.SQLITE_PATH=Path(folder)/"learning.sqlite3"
            try:
                old={"scan_id":"old","ticker":"OLD","rank":1,"epoch":100}
                learning_store.upsert(old)
                def batch():
                    return [{"scan_id":"fixed","ticker":f"T{i}","rank":i+1,"epoch":200,
                             "record_type":"scheduled_checkpoint"} for i in range(10)]
                invalid=batch()
                invalid[-1]["ticker"]=None
                with self.assertRaises(sqlite3.IntegrityError):
                    learning_store.upsert_many(invalid)
                self.assertEqual(learning_store.load(),[old])
                learning_store.upsert_many(batch())
                learning_store.upsert_many(batch())
                self.assertEqual(learning_store.count("scheduled_checkpoint"),10)
                self.assertIn(old,learning_store.load())
            finally:
                learning_store.SQLITE_PATH=previous_path

    def test_long_daily_cohort_saves_all_or_none_and_preserves_first_capture(self):
        with tempfile.TemporaryDirectory() as folder:
            previous_path=learning_store.SQLITE_PATH
            previous_url=learning_store.DATABASE_URL
            learning_store.SQLITE_PATH=Path(folder)/"learning.sqlite3"
            learning_store.DATABASE_URL=""
            try:
                day="2026-12-28"
                rows=[{"trade_date":day,"ticker":f"T{i}","rank":i+1,"epoch":100} for i in range(10)]
                with self.assertRaises(ValueError):
                    learning_store.insert_long_daily_batch_once(rows[:-1])
                self.assertEqual(learning_store.count_long_daily(),0)
                self.assertEqual(learning_store.insert_long_daily_batch_once(rows),10)
                self.assertEqual(learning_store.insert_long_daily_batch_once([{**r,"epoch":200} for r in rows]),0)
                self.assertEqual(learning_store.load_long_daily(),sorted(rows,key=lambda r:r["ticker"]))
                partial={"trade_date":"2026-12-29","ticker":"T0","rank":1,"epoch":300}
                learning_store.insert_long_daily_once(partial)
                self.assertEqual(learning_store.insert_long_daily_batch_once([{**r,"trade_date":"2026-12-29"} for r in rows]),0)
                self.assertEqual(learning_store.count_long_daily(),11)
            finally:
                learning_store.SQLITE_PATH=previous_path
                learning_store.DATABASE_URL=previous_url

    def test_legacy_store_migrates_and_type_history_is_not_crowded_out(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/"learning.sqlite3"
            previous_path=learning_store.SQLITE_PATH
            learning_store.SQLITE_PATH=path
            try:
                with sqlite3.connect(path) as con:
                    con.execute("""CREATE TABLE strategy_learning_signals (
                        signal_id TEXT PRIMARY KEY, scan_id TEXT, ticker TEXT NOT NULL,
                        signal_epoch REAL NOT NULL, signal_time TEXT, payload TEXT NOT NULL,
                        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
                    for i in range(3205):
                        record_type="scheduled_checkpoint" if i%2==0 else "scanner_signal"
                        row={"record_type":record_type,"ticker":f"T{i%100}","rank":1,
                             "epoch":float(i),"signal_time":f"2026-09-{(i%28)+1:02d}T09:45:00Z"}
                        con.execute("INSERT INTO strategy_learning_signals(signal_id,scan_id,ticker,signal_epoch,signal_time,payload) VALUES(?,?,?,?,?,?)",
                                    (f"scan-{i}",f"scan-{i}",row["ticker"],row["epoch"],row["signal_time"],json.dumps(row)))

                learning_store.initialize()
                checkpoints=learning_store.load_by_type("scheduled_checkpoint")
                self.assertEqual(len(checkpoints),1603)
                self.assertEqual(checkpoints[0]["epoch"],0.0)
                self.assertEqual(checkpoints[-1]["epoch"],3204.0)
                self.assertEqual(len(learning_store.load_by_type("scheduled_checkpoint",since_epoch=3200)),3)
                self.assertEqual(learning_store.count(),3205)
                self.assertEqual(learning_store.count("scanner_signal"),1602)
                self.assertEqual(learning_store.status()["stored_signals"],3205)
                self.assertEqual(learning_store.status()["scheduled_checkpoints"],1603)
                learning_store.insert_long_daily_once({"trade_date":"2026-10-13","ticker":"AAA","epoch":4000})
                learning_store.insert_long_daily_once({"trade_date":"2026-10-13","ticker":"BBB","epoch":4001})
                self.assertEqual(learning_store.count_long_daily(),2)
            finally:
                learning_store.SQLITE_PATH=previous_path


if __name__=="__main__":
    unittest.main()

