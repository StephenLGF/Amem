from pathlib import Path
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
            with patch.object(backlog, "_source_results", side_effect=lambda _repo, rows, _completion, _workers:
                              [(row, [draft], None) for row in rows]):
                past = backlog.distill_history(repo, before="2099-01-01", day="2099-01-02",
                    now=18000, decision=backlog.CapacityDecision("ready", 1, 1, 1, "fixture"),
                    completion=lambda *_: {})
            self.assertEqual((past["processed"], past["extracted"], past["awaiting_exam"]), (1, 0, 1))
            with knowledge._index(repo) as db:
                self.assertEqual(db.execute("select count(*) from fact").fetchone()[0], 0)
                self.assertEqual(db.execute("select count(*) from prepared_candidate").fetchone()[0], 2)
            self.assertFalse((repo / "knowledge/extracted").exists())
            self.assertEqual(knowledge.answer("父事项还原", repo=repo, use_model=False)["mode"], "fallback")
            import json
            import subprocess
            from amem.mcp_server import call_tool
            cli = subprocess.run([str(Path(__file__).resolve().parents[1] / "bin" / "amem"),
                "search", "父事项还原", "--workspace", "demo", "--scope", "memory",
                "--memory-repo", str(repo), "--json"], check=True, capture_output=True, text=True)
            searched = json.loads(cli.stdout)["entries"]
            self.assertTrue(any(item.get("quote") == quote and item["certified"] is False for item in searched))
            mcp, is_error = call_tool("memory_search", {
                "query": "父事项还原", "workspace": "demo", "scope": "memory"}, repo)
            self.assertFalse(is_error)
            self.assertEqual(mcp["entries"], searched)
            wrong, _ = call_tool("memory_search", {
                "query": "父事项还原", "workspace": "not-demo", "scope": "memory"}, repo)
            self.assertFalse(wrong["entries"])
            for row in searched:
                (repo / row["source"]).write_text(quote + "\nA newer revision.")
            stale, _ = call_tool("memory_search", {
                "query": "父事项还原", "workspace": "demo", "scope": "memory"}, repo)
            self.assertFalse(stale["entries"])

            r = next(iter(pipeline_report(repo, expected_agents=("codex", "tb"))["observations"].values()))
            self.assertEqual(r["ingest"]["codex"]["pending"]["events"], 2)
            self.assertEqual(r["expected_not_observed"], ["tb"])
            self.assertEqual(r["events"]["distill"], 2)
            self.assertEqual(r["events"]["prepare"], 2)
            self.assertEqual(r["events"]["exam"], 0)
            self.assertEqual(r["events"]["admit"], 0)
