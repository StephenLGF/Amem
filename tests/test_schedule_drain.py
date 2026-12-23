import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from amem import backlog, knowledge, maintenance
from amem.llm import ModelError


class ScheduledDrainTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        for stub in (patch.dict(os.environ, {"AMEM_DISTILL_MAX_CHUNKS": "-1"}, clear=True),
                     patch("amem.maintenance.model_configured", return_value=True),
                     patch("amem.knowledge.model_configured", return_value=True),
                     patch("amem.knowledge._extract", return_value=[]),
                     patch("amem.backlog.read_capacity", return_value=backlog.CapacitySignal("idle", 4, "test"))):
            self.capacity = stub.start()
            self.addCleanup(stub.stop)

    def queue(self, folder, count):
        for i in range(count):
            p = self.repo / folder / f"{i}.md"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(f"fixture {folder} {i}")
            knowledge.queue_sources(self.repo, [(p, "demo", "2025-01-01")])

    def test_drain_more_than_daily_and_batch_limits(self):
        self.queue("sessions/inputs", 13)
        self.queue("history/test", 17)
        result = maintenance.run_scheduled(self.repo)
        self.assertEqual(result["sources_processed"], 30)
        self.assertEqual(result["historical_claimed"], 17)
        self.assertEqual(result["historical_pending"], 0)
        self.assertEqual(result["daily_pending"], 0)
        self.assertIsNone(knowledge._configured_chunk_budget())

    def test_busy_between_batches(self):
        self.queue("history/test", 9)
        self.capacity.side_effect = [backlog.CapacitySignal("idle", 3, "idle"),
                                     backlog.CapacitySignal("busy", 0, "busy")]
        result = maintenance.run_scheduled(self.repo)
        self.assertEqual(result["historical_claimed"], 3)
        self.assertEqual(result["historical_pending"], 6)

    def test_failed_lanes_resume_after_cooldown(self):
        self.queue("sessions/inputs", 1)
        self.queue("history/test", 1)
        with knowledge._index(self.repo) as db:
            db.execute("UPDATE source SET state='failed', attempts=3")
        with patch("amem.knowledge._extract", side_effect=ModelError("bad source")) as extract:
            maintenance.run_scheduled(self.repo)
            maintenance.run_scheduled(self.repo)
            self.assertEqual(extract.call_count, 2)
        with knowledge._index(self.repo) as db:
            db.execute("UPDATE retry_cooldown SET retry_after=0")
            db.execute("UPDATE backlog_retry SET retry_after=0")
        self.assertEqual(maintenance.run_scheduled(self.repo)["sources_processed"], 2)

    def test_retry_does_not_starve_normal_history(self):
        self.queue("history/test", 7)
        def extract(text):
            if text.endswith(" 0"):
                raise ModelError("unavailable")
            return []
        with patch("amem.knowledge._extract", side_effect=extract), patch.dict(
            os.environ, {"AMEM_BACKLOG_BACKOFF_SECONDS": "0"}
        ):
            result = maintenance.run_scheduled(self.repo)
        self.assertEqual(result["historical_processed"], 6)
        self.assertEqual(result["historical_claimed"], 7)
        self.assertEqual(result["historical_failure_queue_1"], 1)

    def test_fresh_arrival_preempts_history(self):
        self.queue("history/test", 6)
        original = backlog.distill_history
        def batch(*args, **kwargs):
            result = original(*args, **kwargs)
            if result["daily_used"] == 4:
                self.queue("sessions/inputs", 1)
            return result
        with patch("amem.backlog.distill_history", side_effect=batch), patch(
            "amem.knowledge._extract", return_value=[]) as extract:
            result = maintenance.run_scheduled(self.repo)
        self.assertEqual(result["sources_processed"], 7)
        self.assertIn("sessions/inputs", extract.call_args_list[4].args[0])
