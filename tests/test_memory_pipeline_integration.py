import pathlib
import tempfile
import unittest
from unittest.mock import patch

from amem import knowledge, backlog
from amem.pipeline_log import pipeline_report
from amem.submission import submit_memory
from amem.mcp_server import call_tool


class AdmissionLoggingTest(unittest.TestCase):
    def test_direct_fact_and_inference_split_with_audit(self):
        with tempfile.TemporaryDirectory() as work:
            repo = pathlib.Path(work) / "vault"
            base = dict(agent="codex", project="demo", key="case", title="事件", summary="有据的工作记录",
                        evidence=[{"type": "file", "ref": "fixture.md"}])
            direct = submit_memory(dict(base, kind="daily", status="done"), memory_repo=repo)
            self.assertTrue(pathlib.Path(direct["path"]).is_file())
            prepared, err = call_tool("memory_submit", dict(base, kind="remember", section="验收"), repo)
            self.assertFalse(err)
            self.assertEqual(prepared["stage"], "prepared")
            self.assertFalse(prepared["formal_written"])
            self.assertFalse((repo / "projects/demo.md").exists())
            with knowledge._index(repo) as db:
                self.assertEqual(db.execute("select count(*) from fact").fetchone()[0], 0)
                self.assertEqual(db.execute("select count(*) from prepared_candidate").fetchone()[0], 1)
            report = next(iter(pipeline_report(repo)["observations"].values()))
            self.assertEqual(report["admit"]["codex"]["direct_written"]["count"], 1)
            self.assertEqual(report["prepare"]["codex"]["staged"]["count"], 1)

    def test_both_backends_stage_and_report_without_formal_promotion(self):
        with tempfile.TemporaryDirectory() as work:
            root = pathlib.Path(work)
            repo = root / "vault"
            file1 = root / "fixture1.md"
            file2 = root / "fixture2.md"
            quote = "父事项还原请求被接受后，要回查实际状态。"
            for path in (file1, file2):
                path.write_text(quote)
                knowledge.ingest_file(path, "demo", repo, agent="codex")
            draft = {"summary": "父事项还原后核验实际状态", "keywords": "父事项还原", "evidence": quote}
            with patch.object(knowledge, "model_configured", return_value=True), patch.object(knowledge, "_extract", return_value=[draft]):
                daily = knowledge.distill(repo, limit=1)
            self.assertEqual((daily["processed"], daily["extracted"], daily["prepared_candidates"]), (1, 0, 1))
            # Historical workers must not take the remaining ingest source.
            old = repo / "history" / "codex" / "2026-01-01-fixture.md"
            old.parent.mkdir(parents=True, exist_ok=True)
            old.write_text(quote)
            knowledge.queue_sources(repo, [(old, "demo")])
            with patch("amem.index_service.sync_paths") as sync_es, patch.object(
                backlog, "_source_results", side_effect=lambda _repo, rows, _completion, _workers:
                [(row, [draft], None) for row in rows]
            ):
                past = backlog.distill_history(repo, before="2099-01-01", day="2099-01-02",
                    now=18000, decision=backlog.CapacityDecision("ready", 1, 1, 1, "fixture"),
                    completion=lambda *_: {})
            self.assertEqual((past["processed"], past["extracted"], past["awaiting_exam"]), (1, 0, 1))
            self.assertEqual(knowledge.ingested_pending(repo), 1)
            self.assertEqual(past["candidates"][0]["source"], old.relative_to(repo).as_posix())
            sync_es.assert_called_once_with(repo, [past["candidates"][0]["source"]])
            with knowledge._index(repo) as db:
                self.assertEqual(db.execute("select count(*) from fact").fetchone()[0], 0)
                self.assertEqual(db.execute("select count(*) from prepared_candidate").fetchone()[0], 2)
            self.assertFalse((repo / "knowledge/extracted").exists())
            found = knowledge.answer("父事项还原", repo=repo, use_model=False)
            self.assertTrue(any(row.get("quote") == quote and not row.get("certified", row.get("verified", False))
                                for row in found["evidence"]), found)
            r = next(iter(pipeline_report(repo, expected_agents=("codex", "tb"))["observations"].values()))
            self.assertEqual(r["ingest"]["codex"]["pending"]["events"], 2)
            self.assertEqual(r["expected_not_observed"], ["tb"])
            self.assertEqual(r["events"]["distill"], 2)
            self.assertEqual(r["events"]["prepare"], 2)
            self.assertEqual(r["events"]["exam"], 0)
            self.assertEqual(r["events"]["admit"], 0)
