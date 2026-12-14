import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from amem.backlog import BacklogConfig, history_budget
from amem.knowledge import queue_sources
from amem.maintenance import run


class CapacityBudgetTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / "repo"
        self.state = self.root / "workers" / "worker.state.json"
        self.state.parent.mkdir()
        self.config = BacklogConfig(
            max_per_run=8, max_per_day=20, max_concurrency=4,
            backoff_seconds=60, max_attempts=3,
        )

    def write_signal(self, payload):
        self.state.write_text(json.dumps(payload), encoding="utf-8")

    def decision(self):
        with (
            patch("amem.backlog._capacity_path", return_value=self.state),
            patch("amem.backlog.load_config", return_value=self.config),
        ):
            return history_budget(self.repo, date(2026, 12, 13))

    def assert_zero_budget(self, reason_fragment):
        decision = self.decision()
        self.assertEqual(
            (decision.status, decision.idle_slots, decision.budget, decision.concurrency),
            ("unknown", 0, 0, 0),
        )
        self.assertIn(reason_fragment, decision.reason)

    def test_invalid_status_types_and_explicit_unknown_are_zero_budget(self):
        for status in ([], {}, None, 7, "unknown"):
            with self.subTest(status=status):
                self.write_signal({"idle_slots": 3, "status": status})
                reason = "明确报告 unknown" if status == "unknown" else "状态字段无效"
                self.assert_zero_budget(reason)

    def test_invalid_utf8_is_unknown_zero_budget(self):
        self.state.write_bytes(b'{"idle_slots": 3, "status": "idle"}\xff')
        self.assert_zero_budget("UTF-8")

    def test_invalid_json_is_unknown_zero_budget(self):
        self.state.write_text("{not-json", encoding="utf-8")
        self.assert_zero_budget("JSON")

    def test_unreadable_file_is_unknown_zero_budget(self):
        self.write_signal({"idle_slots": 3, "status": "idle"})
        with patch("amem.backlog.Path.read_text", side_effect=PermissionError("permission denied")):
            self.assert_zero_budget("PermissionError")

    def test_missing_and_stale_files_are_unknown_zero_budget(self):
        self.assert_zero_budget("缺失")
        self.write_signal({
            "idle_slots": 3,
            "status": "idle",
            "heartbeat_at": "2020-01-01T00:00:00+00:00",
        })
        self.assert_zero_budget("过期")

    def test_idle_uses_free_slots_and_busy_has_zero_budget(self):
        self.write_signal({"idle_slots": 3, "status": "idle"})
        idle = self.decision()
        self.assertEqual((idle.status, idle.idle_slots, idle.budget), ("idle", 3, 3))
        self.assertEqual(idle.concurrency, 3)

        self.write_signal({"idle_slots": 0, "status": "busy"})
        busy = self.decision()
        self.assertEqual((busy.status, busy.idle_slots, busy.budget), ("busy", 0, 0))
        self.assertEqual(busy.concurrency, 0)


class MaintenanceCapacityFailureTest(unittest.TestCase):
    def test_unexpected_capacity_read_error_fails_closed_and_is_reported(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            since = date(2026, 12, 12)
            source = repo / "history" / "codex" / "2026-12-11-old.md"
            source.parent.mkdir(parents=True)
            source.write_text("old", encoding="utf-8")
            queue_sources(repo, [(source, "project")])

            with (
                patch("amem.maintenance.model_configured", return_value=True),
                patch("amem.backlog.read_capacity", side_effect=RuntimeError("worker state exploded")),
                patch("amem.knowledge._extract") as extract,
            ):
                result = run(repo, daily_since=since, today=since + timedelta(days=1))

            extract.assert_not_called()
            self.assertEqual(result["capacity_status"], "unknown")
            self.assertEqual((result["capacity_idle_slots"], result["historical_budget"]), (0, 0))
            self.assertEqual((result["historical_claimed"], result["historical_pending"]), (0, 1))
            self.assertIn("RuntimeError", result["capacity_reason"])
            self.assertTrue(any(
                error["source"] == "capacity" and "worker state exploded" in error["error"]
                for error in result["errors"]
            ))


if __name__ == "__main__":
    unittest.main()
