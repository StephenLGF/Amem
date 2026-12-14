import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from amem.pipeline_log import pipeline_report, record_event


class PipelineLogTests(unittest.TestCase):
    def test_metadata_and_days_are_separate(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            self.assertTrue(record_event(repo, "ingest", agent="codex", project="tb",
                                         source="/tmp/private?token=abc", source_day="2020-01-02",
                                         outcome="archived", count=3))
            self.assertTrue(record_event(repo, "distill", agent="https://example.com",
                                         outcome="skipped_no_model", count=2))
            folder = repo / ".amem"
            data = (folder / "ingest-observations.jsonl").read_text()
            self.assertNotIn("/tmp/private", data)
            self.assertEqual(os.stat(folder / "ingest-observations.jsonl").st_mode & 0o777, 0o600)
            row = json.loads(data)
            self.assertTrue(row["at"].endswith("+08:00"))
            self.assertEqual(len(row["source_id"]), 64)
            with sqlite3.connect(folder / "knowledge.sqlite3") as db:
                db.execute("create table source(source_day text, state text)")
                db.executemany("insert into source values (?,?)", [
                    ("2020-01-02", "pending"), ("2020-01-02", "extracted")])
            report = pipeline_report(repo, expected_agents=("codex", "cursor"))
            obs = report["observations"][row["at"][:10]]
            self.assertEqual(obs["expected_not_observed"], ["cursor"])
            self.assertEqual(obs["ingest"]["codex"]["archived"]["count"], 3)
            self.assertEqual(obs["distill"]["unknown"]["skipped_no_model"]["count"], 2)
            self.assertEqual(report["queue_snapshot"]["pending_by_source_day"], {"2020-01-02": 1})
            self.assertNotIn("expected_not_observed",
                             pipeline_report(repo)["observations"][row["at"][:10]])

    def test_no_observations_does_not_invent_failure_or_create_database(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            report = pipeline_report(repo, expected_agents=("codex",))
            rows = list(report["observations"].values())
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["expected_not_observed"], ["codex"])
            self.assertEqual(rows[0]["events"]["ingest"], 0)
            self.assertEqual(rows[0]["events"]["distill"], 0)
            self.assertTrue(report["absence_is_not_failure"])
            self.assertEqual(report["queue_snapshot"]["status"], "unavailable")
            self.assertFalse((repo / ".amem").exists())
