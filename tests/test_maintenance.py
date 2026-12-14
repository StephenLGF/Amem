import hashlib
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from amem.backlog import CapacitySignal
from amem.knowledge import queue_sources
from amem.llm import ModelError
from amem.maintenance import run


class MaintenanceTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        self.since = date(2026, 12, 12)
        self.next_day = self.since + timedelta(days=1)
        for name in ("amem.maintenance.model_configured", "amem.knowledge.model_configured"):
            patcher = patch(name, return_value=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        capacity = patch("amem.backlog.read_capacity", return_value=CapacitySignal("idle", 1, "synthetic idle"))
        capacity.start()
        self.addCleanup(capacity.stop)
        config = patch.dict("os.environ", {"AMEM_PUBLISH_MODE": "staged", "AMEM_BACKLOG_MAX_PER_RUN": "1",
                                         "AMEM_BACKLOG_MAX_PER_DAY": "12", "AMEM_DAILY_MAX_PER_RUN": "10"})
        config.start()
        self.addCleanup(config.stop)

    def source(self, day, name):
        path = self.repo / "history" / "codex" / f"{day}-{name}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name, encoding="utf-8")
        return path

    def test_manual_legacy_run_drains_daily_then_history_at_capacity(self):
        paths = [self.source(self.since, f"yesterday-{i}") for i in range(5)]
        paths.append(self.source(self.next_day, "today"))
        paths.extend(self.source(self.since - timedelta(days=1), f"history-{i}") for i in range(3))
        queue_sources(self.repo, [(path, "project") for path in paths])
        with patch("amem.knowledge._extract", return_value=[]):
            result = run(self.repo, daily_since=self.since, today=self.next_day)
            self.assertEqual((result["daily_processed"], result["daily_pending"]), (6, 0))
            self.assertEqual((result["historical_processed"], result["historical_pending"]), (1, 2))
            retry = run(self.repo, daily_since=self.since, today=self.next_day)
            self.assertEqual((retry["sources_processed"], retry["historical_pending"]), (1, 1))
            following = run(self.repo, daily_since=self.since, today=self.next_day + timedelta(days=1))
            self.assertEqual((following["historical_processed"], following["historical_pending"]), (1, 0))

    def test_daily_failure_is_retried_after_midnight_before_history(self):
        current = self.source(self.since, "retry")
        historical = self.source(self.since - timedelta(days=1), "historical")
        queue_sources(self.repo, [(current, "project"), (historical, "project")])
        with patch("amem.knowledge._extract", side_effect=ModelError("timeout")):
            result = run(self.repo, daily_since=self.since, today=self.since)
        self.assertEqual((result["daily_pending"], result["historical_pending"]), (1, 1))
        self.assertEqual(result["errors"][0]["source"], current.relative_to(self.repo).as_posix())
        with patch("amem.knowledge._extract", return_value=[]) as extract:
            result = run(self.repo, daily_since=self.since, today=self.next_day)
        self.assertEqual((result["daily_pending"], result["historical_pending"]), (0, 0))
        self.assertEqual([call.args[0] for call in extract.call_args_list], ["retry", "historical"])

    def test_existing_queue_gets_source_dates_without_resetting_completed_records(self):
        current = self.source(self.since, "daily")
        old = self.source(self.since - timedelta(days=1), "history")
        state_dir = self.repo / ".amem"
        state_dir.mkdir()
        with sqlite3.connect(state_dir / "knowledge.sqlite3") as db:
            db.execute("""CREATE TABLE source (
                path TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, project TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0
            )""")
            for path, state in [(current, "pending"), (old, "extracted")]:
                db.execute("INSERT INTO source VALUES (?,?,?,?,?)", (
                    path.relative_to(self.repo).as_posix(), hashlib.sha256(path.read_bytes()).hexdigest(),
                    "project", state, 0,
                ))
        with patch("amem.knowledge._extract", return_value=[]) as extract:
            result = run(self.repo, daily_since=self.since, today=self.since)
        extract.assert_called_once_with("daily")
        self.assertEqual((result["daily_processed"], result["historical_pending"], result["ready"]), (1, 0, 1))
        with sqlite3.connect(state_dir / "knowledge.sqlite3") as db:
            self.assertEqual(dict(db.execute("SELECT path,state FROM source")), {
                current.relative_to(self.repo).as_posix(): "skipped",
                old.relative_to(self.repo).as_posix(): "extracted",
            })

    def test_tb_backend_keeps_evidence_validation_and_pending_failures(self):
        paths = [self.source(self.since, name) for name in ("valid", "invalid")]
        queue_sources(self.repo, [(path, "project") for path in paths])

        @contextmanager
        def fake_pool(concurrency):
            self.assertEqual(concurrency, 3)

            def complete(_instruction, data):
                return {"facts": [{"summary": "valid fact", "evidence": "valid" if data["source"] == "valid" else "missing",
                                   "keywords": ["fixture"]}]}

            yield complete

        with patch("amem.maintenance.tb_completion_pool", fake_pool), patch("amem.maintenance._review", return_value=[]):
            result = run(self.repo, daily_since=self.since, today=self.since, use_tb=True)
        self.assertEqual(result["distill_backend"], "tb")
        self.assertEqual((result["daily_processed"], result["daily_pending"], result["facts_extracted"]), (1, 1, 0))
        self.assertEqual(result["prepared_candidates"], 1)
        with sqlite3.connect(self.repo / ".amem" / "knowledge.sqlite3") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM fact").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT status FROM prepared_candidate").fetchone()[0], "awaiting_exam")
        self.assertIn("invalid", result["errors"][0]["source"])
