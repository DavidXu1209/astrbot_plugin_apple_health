import json
import sqlite3
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from apple_health import (  # noqa: E402
    Ingest,
    Ledger,
    build_records,
    parse_apple_time,
    patch_source,
    stamp,
    to_webhook,
    token_ok,
)


class ParseTests(unittest.TestCase):
    def test_daily_export(self):
        payload = {"data": {"metrics": [
            {"name": "heart_rate", "units": "bpm", "data": [
                {"date": "2026-09-11", "Avg": 71, "Min": 52, "Max": 148}]},
            {"name": "step_count", "units": "count", "data": [
                {"date": "2026-09-11", "qty": 8746}]},
            {"name": "sleep_analysis", "units": "h", "data": [
                {"date": "2026-09-11", "totalSleep": 7.2, "deep": 1.1,
                 "sleepEnd": "2026-09-11 07:02:00 +0800"}]},
            {"name": "body_mass", "units": "kg", "data": [
                {"date": "2026-09-11", "qty": 81.3}]},
            {"name": "oxygen_saturation", "units": "%", "data": [
                {"date": "2026-09-11 06:00:00 +0800", "qty": 0.97}]},
            {"name": "body_fat_percentage", "units": "%", "data": [
                {"date": "2026-09-11", "qty": 0.22}]},
            {"name": "weight", "units": "lb", "data": [
                {"date": "2026-09-10", "qty": 180}]},
        ]}}
        rows = build_records(payload)
        by_field = {}
        for row in rows:
            for field in ("heart_rate", "steps", "sleep_duration", "spo2", "weight", "body_fat"):
                if row.get(field) is not None:
                    by_field.setdefault(field, []).append(row)
        self.assertEqual(by_field["heart_rate"][0]["heart_rate"], 71)
        self.assertEqual(by_field["heart_rate"][0]["timestamp"], "2026-09-11T12:00:00")
        self.assertEqual(by_field["steps"][0]["steps"], 8746)
        self.assertEqual(by_field["sleep_duration"][0]["sleep_duration"], 432)
        self.assertEqual(by_field["sleep_duration"][0]["sleep_score"], 30)
        self.assertEqual(by_field["spo2"][0]["spo2"], 97)
        self.assertEqual(by_field["body_fat"][0]["body_fat"], 22)
        weights = {row["timestamp"][:10]: row["weight"] for row in by_field["weight"]}
        self.assertEqual(weights["2026-09-11"], 81.3)
        self.assertAlmostEqual(weights["2026-09-10"], 81.65, places=2)

    def test_raw_heart_rate_not_collapsed(self):
        payload = {"metrics": [{"name": "Heart Rate", "units": "count/min", "data": [
            {"date": "2026-11-09 08:00:00 +0800", "qty": 61},
            {"date": "2026-11-09 08:05:00 +0800", "qty": 70},
            {"date": "2026-11-09 08:10:00 +0800", "qty": 300},
        ]}]}
        rows = build_records(payload)
        self.assertEqual([row["heart_rate"] for row in rows], [61, 70])

    def test_hourly_steps_sum_and_resting_fallback(self):
        payload = {"data": {"metrics": [
            {"name": "step_count", "units": "count", "data": [
                {"date": "2026-11-09 08:00:00 +0800", "qty": 100},
                {"date": "2026-11-09 09:00:00 +0800", "qty": 250},
            ]},
            {"name": "resting_heart_rate", "units": "bpm", "data": [
                {"date": "2026-11-09", "qty": 58},
            ]},
        ]}}
        rows = build_records(payload)
        steps = [row for row in rows if row["steps"] is not None]
        hearts = [row for row in rows if row["heart_rate"] is not None]
        self.assertEqual(steps[0]["steps"], 350)
        self.assertEqual(hearts[0]["heart_rate"], 58)

    def test_stage_only_sleep_is_ignored(self):
        payload = {"metrics": [{"name": "sleep_analysis", "units": "hr", "data": [
            {"date": "2026-11-09 01:00:00 +0800", "qty": 1, "value": "CORE"},
        ]}]}
        self.assertEqual(build_records(payload), [])

    def test_offset_converts_to_beijing(self):
        parsed = parse_apple_time("2026-09-10 23:36:00 -0400")
        self.assertEqual(stamp(parsed), "2026-09-11T11:36:00")

    def test_webhook_keeps_deep_sleep_score(self):
        row = build_records({"metrics": [{"name": "sleep_analysis", "units": "h", "data": [
            {"date": "2026-09-11", "totalSleep": 7.2, "deep": 1.1}
        ]}]})[0]
        sleep = to_webhook(row)["sleep"][0]
        score = min(100, int((sleep["stages"][0]["duration_seconds"] / sleep["duration_seconds"]) * 200))
        self.assertEqual(score, row["sleep_score"])
        self.assertEqual(to_webhook(row)["recorded_at"], row["timestamp"])

    def test_token(self):
        headers = {"api-key": "secret"}
        self.assertTrue(token_ok("secret", headers))
        self.assertFalse(token_ok("", headers))
        self.assertFalse(token_ok("secret", {"Authorization": "Bearer other"}))
        self.assertTrue(token_ok("secret", {"Authorization": "Bearer secret"}))


class StoreTests(unittest.TestCase):
    def test_insert_and_skip_duplicate(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "body_monitor.db"
            connection = sqlite3.connect(db)
            connection.execute(
                """CREATE TABLE raw_data (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT, source TEXT, heart_rate REAL, steps INTEGER,
                    sleep_duration REAL, sleep_score REAL, spo2 REAL, stress REAL,
                    hrv REAL, calories REAL, distance REAL, weight REAL, body_fat REAL,
                    bmi REAL, muscle_mass REAL, water_rate REAL, bone_mass REAL,
                    basal_metabolism REAL, visceral_fat REAL, raw_json TEXT
                )"""
            )
            connection.commit()
            connection.close()
            ledger = Ledger(root / "sent.sqlite3")
            ingest = Ingest(ledger, lambda: db, "http://127.0.0.1:9/upload")
            payload = {"metrics": [{"name": "step_count", "units": "count", "data": [
                {"date": "2026-11-09", "qty": 100}
            ]}]}
            first = ingest.accept(payload)
            second = ingest.accept(payload)
            ledger.close()
            check = sqlite3.connect(db)
            saved = check.execute("SELECT steps, source FROM raw_data").fetchall()
            check.close()
            self.assertEqual(first["stored"], 1)
            self.assertEqual(second["stored"], 0)
            self.assertEqual(saved, [(100, "apple_health")])
            ledger2 = Ledger(root / "sent.sqlite3")
            updated = Ingest(ledger2, lambda: db, "http://127.0.0.1:9/upload").accept(
                {"metrics": [{"name": "step_count", "units": "count", "data": [
                    {"date": "2026-11-09", "qty": 250}
                ]}]}
            )
            ledger2.close()
            check = sqlite3.connect(db)
            saved = check.execute("SELECT steps FROM raw_data").fetchall()
            check.close()
            self.assertEqual(updated["stored"], 1)
            self.assertEqual(saved, [(250,)])

    def test_http_fallback_marks_each_row(self):
        import tempfile
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                seen.append(json.loads(self.rfile.read(length)))
                body = b'{"status":"success"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt, *args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_address[1]
        try:
            with tempfile.TemporaryDirectory() as tmp:
                ledger = Ledger(Path(tmp) / "sent.sqlite3")
                ingest = Ingest(ledger, lambda: None, f"http://127.0.0.1:{port}/upload")
                result = ingest.accept({"metrics": [{"name": "heart_rate", "units": "bpm", "data": [
                    {"date": "2026-11-09 08:00:00 +0800", "qty": 66},
                    {"date": "2026-11-09 08:05:00 +0800", "qty": 67},
                ]}]})
                again = ingest.accept({"metrics": [{"name": "heart_rate", "units": "bpm", "data": [
                    {"date": "2026-11-09 08:00:00 +0800", "qty": 66},
                ]}]})
                ledger.close()
            self.assertEqual(result["stored"], 2)
            self.assertEqual(again["stored"], 0)
            self.assertEqual([item["heart_rate"][0]["bpm"] for item in seen], [66, 67])
        finally:
            server.shutdown()
            server.server_close()


class PatchTests(unittest.TestCase):
    def test_patch_is_idempotent(self):
        source = '''
class BodyMonitorPlugin:
    def _calculate_baseline(self):
        rows = c.fetchall()
        conn.close()

        if len(rows) < 10:
            return None

        values = []
    def _is_baseline_ready(self):
        c.execute("SELECT COUNT(*) FROM raw_data")
        count = c.fetchone()[0]
        conn.close()

        min_records = self.baseline_days * 24 * 2
        return count >= min_records

    def _get_latest_metric_record(self):
        pass
            elif metric_type in ["bmi"] and value:
                result["bmi"] = float(value)

        return result
'''
        once = patch_source(source)
        twice = patch_source(once)
        self.assertIn("apple-health-baseline", once)
        self.assertIn("apple-health-recorded-at", once)
        self.assertEqual(once, twice)
        self.assertEqual(once.count("def _get_latest_metric_record"), 1)
        self.assertEqual(once.count("return result"), 1)


if __name__ == "__main__":
    unittest.main()
