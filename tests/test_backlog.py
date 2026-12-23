import json
import os
import tempfile
import unittest
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from amem.backlog import (
    BacklogConfig,
    CapacitySignal,
    history_budget,
    load_config,
    parse_capacity,
    read_capacity,
)
from amem.knowledge import _index, queue_sources
from amem.llm import ModelError
from amem.maintenance import run


class CapacityTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = self.root / "workers" / "worker.state.json"
        self.state.parent.mkdir()

    def write_state(self, payload):
        self.state.write_text(json.dumps(payload), encoding="utf-8")

    def test_busy_worker_and_queued_business_work_have_zero_idle_slots(self):
        self.write_state({"running": True, "concurrency": 2, "current_tasks": [{}, {}]})
        signal = read_capacity(self.state)
        self.assertEqual((signal.status, signal.idle_slots), ("busy", 0))

        self.write_state({"running": True, "concurrency": 4, "current_tasks": []})
        pending = self.root / "tasks" / "pending"
        pending.mkdir(parents=True)
        (pending / "business.json").write_text("{}", encoding="utf-8")
        signal = read_capacity(self.state)
        self.assertEqual((signal.status, signal.idle_slots), ("busy", 0))

    def test_idle_worker_reports_machine_parsed_free_slots(self):
        self.write_state({"running": True, "concurrency": 4, "current_tasks": [{}]})
        signal = read_capacity(self.state)
        self.assertEqual((signal.status, signal.idle_slots), ("idle", 3))
        self.assertEqual(parse_capacity({"idle_slots": 3}).idle_slots, 3)

    def test_missing_malformed_and_stale_signals_are_unknown(self):
        self.assertEqual(read_capacity(self.state).status, "unknown")
        self.state.write_text("not-json", encoding="utf-8")
        self.assertEqual(read_capacity(self.state).status, "unknown")
        self.write_state({"running": True, "concurrency": 3, "current_tasks": [],
                          "heartbeat_at": "2020-01-01T00:00:00+00:00"})
        self.assertEqual(read_capacity(self.state).status, "unknown")
        self.assertEqual(parse_capacity({"running": True, "concurrency": "many"}).status, "unknown")

    def test_default_history_has_no_daily_cap_but_explicit_caps_remain(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(load_config().max_per_day)
        for raw, expected in (("-1", None), ("", None), ("unlimited", None),
                              ("12", 12), ("0", 0), ("999", 256)):
            with self.subTest(raw=raw), patch.dict(
                os.environ, {"AMEM_BACKLOG_MAX_PER_DAY": raw}, clear=True
            ):
                self.assertEqual(load_config().max_per_day, expected)
        with patch.dict(os.environ, {"AMEM_BACKLOG_DAILY_LIMIT": "7"}, clear=True):
            self.assertEqual(load_config().max_per_day, 7)

    def test_daily_per_run_limit_defaults_and_clamps_to_safe_bounds(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(load_config().daily_max_per_run, 10)
        for raw, expected in (("0", 0), ("-1", 0), ("65", 64), ("invalid", 10)):
            with self.subTest(raw=raw), patch.dict(
                os.environ, {"AMEM_DAILY_MAX_PER_RUN": raw}, clear=True
            ):
                self.assertEqual(load_config().daily_max_per_run, expected)


class BacklogMaintenanceTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name)
        publish_mode = patch.dict(os.environ, {"AMEM_PUBLISH_MODE": "staged"})
        publish_mode.start()
        self.addCleanup(publish_mode.stop)
        self.since = date(2026, 12, 12)
        self.today = self.since + timedelta(days=1)
        self.clock = 1_700_000_000.0
        self.capacity = CapacitySignal("idle", 4, "模拟 TB 空闲槽位")
        self.config = BacklogConfig(
            max_per_run=4, max_per_day=20, max_concurrency=3,
            backoff_seconds=60, max_attempts=3,
        )
        for target in ("amem.maintenance.model_configured", "amem.knowledge.model_configured"):
            patcher = patch(target, return_value=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        for target, kwargs in (
            ("amem.backlog.read_capacity", {"side_effect": lambda **_: self.capacity}),
            ("amem.backlog.load_config", {"side_effect": lambda: self.config}),
            ("amem.backlog.time.time", {"side_effect": lambda: self.clock}),
            ("amem.maintenance._review", {"return_value": []}),
        ):
            patcher = patch(target, **kwargs)
            if target == "amem.backlog.read_capacity":
                self.capacity_reader = patcher.start()
            else:
                patcher.start()
            self.addCleanup(patcher.stop)

    def source(self, name, day=None):
        day = day or self.since - timedelta(days=1)
        path = self.repo / "history" / "codex" / f"{day.isoformat()}-{name}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name, encoding="utf-8")
        return path

    def queue(self, *names):
        paths = [self.source(name) for name in names]
        queue_sources(self.repo, [(path, "project") for path in paths])

    def run_maintenance(self):
        return run(self.repo, daily_since=self.since, today=self.today)

    def test_busy_tb_never_starts_a_history_pool(self):
        self.queue("old-1", "old-2")
        self.capacity = CapacitySignal("busy", 0, "TB 业务槽位已满")
        with patch("amem.maintenance.tb_completion_pool") as pool, patch("amem.knowledge._extract") as extract:
            result = run(self.repo, daily_since=self.since, today=self.today, use_tb=True)
        pool.assert_not_called()
        extract.assert_not_called()
        self.assertEqual(result["capacity_status"], "busy")
        self.assertEqual(result["historical_budget"], 0)
        self.assertEqual((result["historical_processed"], result["historical_pending"]), (0, 2))

    def test_unknown_capacity_is_conservative(self):
        self.queue("old-1")
        self.capacity = CapacitySignal("unknown", 0, "容量输出无法解析")
        with patch("amem.knowledge._extract") as extract:
            result = self.run_maintenance()
        extract.assert_not_called()
        self.assertEqual(result["capacity_status"], "unknown")
        self.assertEqual(result["historical_budget"], 0)
        self.assertEqual(result["historical_pending"], 1)

    def test_idle_tb_processes_multiple_unique_sources_and_scales_concurrency(self):
        self.queue("old-1", "old-2", "old-3", "old-4")
        with patch("amem.knowledge._extract", return_value=[]) as extract:
            result = self.run_maintenance()
        claimed = [call.args[0] for call in extract.call_args_list]
        self.assertGreater(result["historical_processed"], 1)
        self.assertEqual((result["historical_processed"], result["historical_pending"]), (4, 0))
        self.assertEqual(len(claimed), len(set(claimed)))
        self.assertEqual(result["historical_concurrency"], 3)
        self.assertEqual(result["capacity_status"], "idle")

        self.capacity = CapacitySignal("idle", 1, "一个槽位")
        self.assertEqual(history_budget(self.repo, self.today).concurrency, 1)
        self.capacity = CapacitySignal("idle", 5, "多个槽位")
        self.assertEqual(history_budget(self.repo, self.today).concurrency, 3)

    def test_daily_must_clear_before_history_is_claimed(self):
        current = self.source("daily", self.since)
        historical = self.source("historical")
        queue_sources(self.repo, [(current, "project"), (historical, "project")])
        with patch("amem.knowledge._extract", side_effect=ModelError("daily failed")):
            first = self.run_maintenance()
        self.assertEqual((first["daily_pending"], first["historical_claimed"]), (1, 0))
        self.capacity_reader.assert_not_called()

        with patch("amem.knowledge._extract", return_value=[]) as extract:
            second = self.run_maintenance()
        self.assertEqual([call.args[0] for call in extract.call_args_list], ["daily", "historical"])
        self.assertEqual((second["daily_pending"], second["daily_processed"]), (0, 1))
        self.assertEqual(second["historical_processed"], 1)

    def test_daily_backlog_within_cap_drains_then_uses_capacity_budget(self):
        daily = [self.source(f"daily-{i}", self.since) for i in range(5)]
        historical = [self.source(f"old-{i}") for i in range(4)]
        queue_sources(self.repo, [(path, "project") for path in daily + historical])
        with patch("amem.knowledge._extract", return_value=[]) as extract:
            result = self.run_maintenance()
        claimed = [call.args[0] for call in extract.call_args_list]
        self.assertEqual((result["daily_processed"], result["daily_pending"]), (5, 0))
        self.assertEqual(result["historical_budget"], 4)
        self.assertEqual((result["historical_processed"], result["historical_pending"]), (4, 0))
        self.assertTrue(all(name.startswith("daily-") for name in claimed[:5]))
        self.assertTrue(all(name.startswith("old-") for name in claimed[5:]))

    def test_zero_daily_cap_skips_daily_and_only_claims_history(self):
        daily = [self.source(f"daily-{i}", self.since) for i in range(5)]
        historical = [self.source("old-1"), self.source("old-2")]
        queue_sources(self.repo, [(path, "project") for path in daily + historical])
        self.config = replace(self.config, daily_max_per_run=0)
        with patch("amem.knowledge._extract", return_value=[]) as extract:
            result = self.run_maintenance()
        claimed = [call.args[0] for call in extract.call_args_list]
        self.assertEqual((result["daily_processed"], result["daily_pending"]), (0, 5))
        self.assertEqual((result["historical_processed"], result["historical_pending"]), (2, 0))
        self.assertEqual(result["historical_budget"], 4)
        self.assertEqual(len(claimed), 2)
        self.assertTrue(all(name.startswith("old-") for name in claimed))
        self.capacity_reader.assert_called_once_with(now=None)

    def test_daily_overflow_still_has_zero_history_budget_when_tb_is_busy(self):
        daily = [self.source(f"daily-{i}", self.since) for i in range(12)]
        historical = [self.source("old-1"), self.source("old-2")]
        queue_sources(self.repo, [(path, "project") for path in daily + historical])
        self.capacity = CapacitySignal("busy", 0, "TB 业务槽位已满")
        with patch("amem.knowledge._extract", return_value=[]) as extract:
            result = self.run_maintenance()
        claimed = [call.args[0] for call in extract.call_args_list]
        self.assertEqual((result["daily_processed"], result["daily_pending"]), (10, 2))
        self.assertEqual(result["historical_budget"], 0)
        self.assertEqual((result["historical_claimed"], result["historical_pending"]), (0, 2))
        self.assertEqual(len(claimed), 10)
        self.assertTrue(all(name.startswith("daily-") for name in claimed))
        self.capacity_reader.assert_called_once_with(now=None)

    def test_failure_backs_off_retries_and_stops_at_limit_without_blocking_good_rows(self):
        self.queue("bad", "good-1", "good-2")

        def extract(text):
            if text == "bad":
                raise ModelError("bad evidence")
            return []

        with patch("amem.knowledge._extract", side_effect=extract) as calls:
            first = self.run_maintenance()
            self.assertEqual((first["historical_processed"], first["historical_pending"]), (2, 1))
            self.assertEqual(len(first["errors"]), 1)

            deferred = self.run_maintenance()
            self.assertEqual(deferred["historical_claimed"], 0)
            self.assertEqual(deferred["historical_retry_backoff"], 1)
            self.assertEqual(sum(call.args[0] == "bad" for call in calls.call_args_list), 1)

            self.clock += 61
            self.run_maintenance()
            self.clock += 61
            self.run_maintenance()
            self.assertEqual(sum(call.args[0] == "bad" for call in calls.call_args_list), 3)

            self.clock += 61
            exhausted = self.run_maintenance()
            self.assertEqual(exhausted["historical_claimed"], 0)
            self.assertEqual(exhausted["historical_retry_exhausted"], 1)
            self.assertEqual(sum(call.args[0] == "bad" for call in calls.call_args_list), 3)
            self.assertEqual((exhausted["historical_pending"], exhausted["ready"]), (1, 0))
            with _index(self.repo) as db:
                states = dict(db.execute("SELECT state,count(*) FROM source GROUP BY state"))
                self.assertEqual(states, {"pending": 1, "skipped": 2})
                self.assertEqual(db.execute("SELECT count(*) FROM fact").fetchone()[0], 0)

    def test_default_history_keeps_draining_past_twelve_same_day(self):
        self.queue(*(f"old-{i}" for i in range(17)))
        self.config = BacklogConfig()
        self.capacity = CapacitySignal("idle", 8, "大量空闲槽位")
        reports = []
        with patch("amem.knowledge._extract", return_value=[]) as extract:
            for _ in range(5):
                reports.append(self.run_maintenance())
        self.assertEqual([r["historical_claimed"] for r in reports], [4, 4, 4, 4, 1])
        self.assertEqual(reports[3]["historical_daily_used"], 16)
        self.assertEqual(reports[-1]["historical_daily_used"], 17)
        self.assertEqual(reports[-1]["historical_pending"], 0)
        self.assertTrue(all(r["historical_daily_remaining"] is None for r in reports))
        self.assertTrue(all(r["historical_concurrency"] <= 2 for r in reports))
        self.assertEqual(len({c.args[0] for c in extract.call_args_list}), 17)

    def test_round_and_daily_budget_limits_survive_multiple_runs(self):
        self.queue("old-1", "old-2", "old-3", "old-4", "old-5")
        self.capacity = CapacitySignal("idle", 8, "大量空闲槽位")
        self.config = BacklogConfig(
            max_per_run=2, max_per_day=3, max_concurrency=2,
            backoff_seconds=60, max_attempts=3,
        )
        with patch("amem.knowledge._extract", return_value=[]):
            first = self.run_maintenance()
            second = self.run_maintenance()
            capped = self.run_maintenance()
        self.assertEqual((first["historical_budget"], first["historical_processed"]), (2, 2))
        self.assertEqual((second["historical_budget"], second["historical_processed"]), (1, 1))
        self.assertEqual((capped["historical_budget"], capped["historical_claimed"]), (0, 0))
        self.assertIn("每日上限", capped["capacity_reason"])
        self.assertEqual(capped["historical_daily_used"], 3)
        self.assertEqual(capped["historical_daily_remaining"], 0)

        self.today += timedelta(days=1)
        with patch("amem.knowledge._extract", return_value=[]):
            following = self.run_maintenance()
        self.assertEqual((following["historical_budget"], following["historical_processed"]), (2, 2))

    def test_history_still_enforces_evidence_and_keeps_bad_sample_pending(self):
        self.queue("valid", "invalid")

        def complete(_instruction, data):
            source = data["source"]
            return {"facts": [{"summary": f"{source} fact", "keywords": ["fixture"],
                               "evidence": source if source == "valid" else "missing"}]}

        with patch("amem.knowledge.complete_json", side_effect=complete):
            result = self.run_maintenance()
        self.assertEqual((result["historical_processed"], result["historical_pending"]), (1, 1))
        self.assertEqual(result["ready"], 0)
        self.assertEqual(result["prepared_candidates"], 1)
        with _index(self.repo) as db:
            self.assertEqual(dict(db.execute("SELECT state,count(*) FROM source GROUP BY state")),
                             {"awaiting_exam": 1, "pending": 1})
            self.assertEqual(db.execute("SELECT count(*) FROM fact").fetchone()[0], 0)
            candidate = db.execute("SELECT status,evidence FROM prepared_candidate").fetchone()
            self.assertEqual(tuple(candidate), ("awaiting_exam", "valid"))
        self.assertIn("invalid", result["errors"][0]["source"])


if __name__ == "__main__":
    unittest.main()
