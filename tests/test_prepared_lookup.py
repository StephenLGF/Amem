import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from amem.knowledge import STATE_SQL, answer
from amem.prepared_lookup import INDEX, find_prepared


class PreparedLookupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name).resolve()
        (self.repo / ".amem").mkdir()
        self.db = self.repo / ".amem/knowledge.sqlite3"
        with sqlite3.connect(self.db) as c:
            c.executescript(STATE_SQL)
        self.write("history/codex/local-test.md", "事项还原请求成功受理后仍要复查状态。")
        self.src = "history/codex/local-test.md"
        self.fp = hashlib.sha256((self.repo / self.src).read_bytes()).hexdigest()
        self.item = {"source": self.src, "fingerprint": self.fp, "project": "demo",
                     "text": "事项还原需要二次核验", "quote": "事项还原请求成功受理后仍要复查状态。",
                     "keywords": "事项还原", "status": "awaiting_exam"}
        with sqlite3.connect(self.db) as c:
            c.execute("INSERT INTO source(path,fingerprint,project,state,source_day) VALUES(?,?,?,?,'2026-12-01')", (self.src, self.fp, "demo", "awaiting_exam"))
        self.index(self.item)

    def write(self, rel, text):
        f = self.repo / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")

    def index(self, *items):
        self.write(INDEX, json.dumps({"schema": 1, "items": items}, ensure_ascii=False))

    def test_fallback_is_labeled_and_read_only(self):
        before = self.db.read_bytes()
        result = answer("事项还原", repo=self.repo, project="demo", use_model=False)
        self.assertEqual(result["mode"], "fallback")
        self.assertFalse(result["evidence"][0]["certified"])
        self.assertEqual(result["evidence"][0]["source"], self.src)
        self.assertEqual(self.db.read_bytes(), before)

    def test_formal_memory_wins(self):
        self.write("projects/demo.md", "- 正式知识：事项还原有专门的验收流程。")
        result = answer("事项还原", repo=self.repo, project="demo", use_model=False)
        self.assertNotEqual(result["mode"], "prepared_fallback")
        self.assertTrue(any(row.get("source") == self.src for row in result["evidence"]))
        self.assertTrue(any(row.get("source") == "projects/demo.md" for row in result["evidence"]))

    def test_quarantine_wrong_project_stale_and_nonliteral_are_hidden(self):
        self.assertEqual(find_prepared(self.repo, "事项还原", "other", 2), [])
        self.index(dict(self.item, quote="从未出现在原文中的结论"))
        self.assertEqual(find_prepared(self.repo, "事项还原", "demo", 2), [])
        self.index(self.item)
        with sqlite3.connect(self.db) as c:
            c.execute("UPDATE source SET state='review_quarantined'")
        self.assertEqual(find_prepared(self.repo, "事项还原", "demo", 2), [])
        with sqlite3.connect(self.db) as c:
            c.execute("UPDATE source SET state='awaiting_exam'")
        self.write(self.src, "事项还原材料已变化")
        self.assertEqual(find_prepared(self.repo, "事项还原", "demo", 2), [])

    def test_gap_checks_prepared_before_acquisition(self):
        with patch("amem.knowledge.model_configured", return_value=True), \
             patch("amem.knowledge._model_answer", return_value={"mode": "knowledge_gap"}), \
             patch("amem.acquisition.acquire") as acquire:
            result = answer("事项还原", repo=self.repo, project="demo", use_model=True)
        self.assertEqual(result["mode"], "fallback")
        acquire.assert_not_called()

    def test_current_pending_requires_exact_prior_staging_audit(self):
        batch = "f" * 64
        self.write(INDEX, json.dumps({"schema": 1, "review_batch": batch, "items": [self.item]}))
        with sqlite3.connect(self.db) as c:
            c.execute("UPDATE source SET state='pending'")
            c.execute("CREATE TABLE manual_batch_disposition(path,fingerprint,applied_state,ledger_sha256)")
        self.assertEqual(find_prepared(self.repo, "事项还原", "demo", 2), [])
        with sqlite3.connect(self.db) as c:
            c.execute("INSERT INTO manual_batch_disposition VALUES(?,?,?,?)",
                      (self.src, self.fp, "awaiting_exam", batch))
        self.assertEqual(len(find_prepared(self.repo, "事项还原", "demo", 2)), 1)
        with sqlite3.connect(self.db) as c:
            c.execute("UPDATE source SET state='extracted'")
        self.assertEqual(find_prepared(self.repo, "事项还原", "demo", 2), [])

    def test_mcp_query_shares_fallback_and_hides_manual_archive(self):
        from amem.mcp_server import call_tool, handle_message
        body, is_error = call_tool("memory_query", {"query": "事项还原", "project": "demo"}, self.repo)
        self.assertFalse(is_error)
        self.assertEqual(body["mode"], "fallback")
        response = handle_message({"jsonrpc": "2.0", "id": 42, "method": "tools/list"}, self.repo)
        self.assertNotIn("history_sync", [tool["name"] for tool in response["result"]["tools"]])
