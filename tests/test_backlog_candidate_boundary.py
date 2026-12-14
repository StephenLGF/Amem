import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from amem import backlog
from amem.llm import ModelError


class BacklogCandidateBoundaryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        self.path = "tasks/history.md"
        self.fact = {"summary": "Synthetic", "keywords": "test", "evidence": "fixture"}
        with backlog._index(self.repo) as db:
            db.execute("INSERT INTO source(path,fingerprint,project,source_day) VALUES(?,?,?,?)",
                       (self.path, "test-sha", "fixture", "2026-01-01"))

    def distill(self, facts, error=None, *, replace_claim=False):
        def backend(repo, rows, completion, workers):
            if replace_claim:
                with backlog._index(repo) as db:
                    db.execute("UPDATE backlog_claim SET claimed_at=claimed_at+1")
            yield rows[0], facts, error
        with patch.object(backlog, "_source_results", backend):
            return backlog.distill_history(
                self.repo, before="2026-01-02", day="2026-01-03", now=18000,
                config=backlog.BacklogConfig(),
                decision=backlog.CapacityDecision("ready", 1, 1, 1, "fixture"))

    def state(self):
        with backlog._index(self.repo) as db:
            return db.execute("SELECT state,attempts FROM source").fetchone()[:]

    def test_stages_all_candidates_without_creating_searchable_facts(self):
        with patch.object(backlog, "stage_extracted", return_value=True) as stage:
            report = self.distill([self.fact, {**self.fact, "summary": "Second"}])
        self.assertEqual(stage.call_count, 2)
        self.assertEqual(self.state(), ("awaiting_exam", 0))
        self.assertEqual((report["awaiting_exam"], report["extracted"]), (1, 0))
        with backlog._index(self.repo) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM fact").fetchone()[0], 0)
        self.assertFalse((self.repo / "knowledge" / "extracted").exists())

    def test_empty_result_is_skipped_without_staging(self):
        with patch.object(backlog, "stage_extracted") as stage:
            report = self.distill([])
        stage.assert_not_called()
        self.assertEqual(self.state(), ("skipped", 0))
        self.assertEqual(report["skipped"], 1)

    def test_prior_formal_fact_unchanged(self):
        with backlog._index(self.repo) as db:
            db.execute("INSERT INTO fact(path,summary,keywords,evidence) VALUES(?,?,?,?)",
                       (self.path, "published", "term", "old evidence"))
        with patch.object(backlog, "stage_extracted") as stage:
            self.distill([self.fact])
        stage.assert_not_called()
        self.assertEqual(self.state(), ("pending", 0))
        with backlog._index(self.repo) as db:
            self.assertEqual(db.execute("SELECT summary FROM fact").fetchone()[0], "published")

    def test_replaced_same_fingerprint_lease_is_neither_used_nor_deleted(self):
        with patch.object(backlog, "stage_extracted") as stage:
            self.distill([self.fact], replace_claim=True)
        stage.assert_not_called()
        self.assertEqual(self.state(), ("pending", 0))
        with backlog._index(self.repo) as db:
            self.assertEqual(db.execute("SELECT claimed_at FROM backlog_claim").fetchone()[0], 18001)

    def test_model_error_still_backs_off(self):
        self.distill([], ModelError("synthetic outage"))
        self.assertEqual(self.state(), ("pending", 1))
        with backlog._index(self.repo) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM backlog_retry").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM backlog_claim").fetchone()[0], 0)
