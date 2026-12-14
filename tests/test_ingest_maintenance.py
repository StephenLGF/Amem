import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from amem.knowledge import _index, ingested_pending, queue_sources
from amem.maintenance import run_ingest_only


class IngestMaintenanceTest(unittest.TestCase):
    def test_only_registered_ingest_and_not_twice(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            self.assertEqual(ingested_pending(repo), 0)
            paths = ["sessions/inputs/first.md", "sessions/inputs/second.md",
                     "history/codex/2025-01-01-old.md", "tasks/old.md",
                     "sessions/inputs/nested/other.md"]
            for name in paths:
                path = repo / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(f"synthetic text for {name}")
            queue_sources(repo, [(repo / item, "p", "2025-01-01") for item in paths])
            with patch("amem.knowledge._extract", return_value=[]) as extract:
                result = [run_ingest_only(repo, limit=1, completion=lambda *_: {}) for _ in range(3)]
            self.assertEqual([(r["sources_processed"], r["daily_pending"]) for r in result],
                             [(1, 1), (1, 0), (0, 0)])
            self.assertEqual(extract.call_count, 2)
            with _index(repo) as db:
                pending = {r[0] for r in db.execute("select path from source where state='pending'")}
            self.assertEqual(pending, set(paths[2:]))

    def test_ingest_worker_forces_staging_even_in_direct_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            target = repo / "sessions" / "inputs" / "sample.md"
            target.parent.mkdir(parents=True)
            target.write_text("合成架构设计采用单队列。")
            queue_sources(repo, [(target, "p", "2025-01-01")])
            fact = {"summary": "架构设计采用单队列", "keywords": "架构 队列",
                    "evidence": "合成架构设计采用单队列。"}
            with patch.dict(os.environ, {"AMEM_PUBLISH_MODE": "direct"}), patch(
                "amem.knowledge._extract", return_value=[fact]
            ):
                report = run_ingest_only(repo, limit=1, completion=lambda *_: {})
            self.assertEqual(report["prepared_candidates"], 1)
            with _index(repo) as db:
                self.assertEqual(db.execute("select count(*) from fact").fetchone()[0], 0)
                self.assertEqual(db.execute("select state from source").fetchone()[0], "awaiting_exam")

    def test_idle_ingest_worker_does_not_start_tb(self):
        with tempfile.TemporaryDirectory() as directory, patch("amem.maintenance.tb_completion_pool") as pool:
            self.assertEqual(run_ingest_only(Path(directory), limit=1, use_tb=True)["daily_pending"], 0)
            pool.assert_not_called()
