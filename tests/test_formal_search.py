"""Read-only search over genuine SQLite formal facts, not staged candidates."""

import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from amem import knowledge, store

QUOTE = "监听断线之后使用原游标恢复，关联 DEMO-42。"
QUERY = "监听恢复"


class FormalSearchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name).resolve() / "vault"
        self.repo.mkdir()

    def fact(self, name, *, summary="监听恢复沿用原游标", quote=QUOTE, body=None,
             project="example", state="extracted", fingerprint=None):
        source = f"history/codex/{name}.md"
        path = self.repo / source
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = (quote if body is None else body).encode()
        path.write_bytes(raw)
        with knowledge._index(self.repo) as db:
            db.execute(
                "INSERT INTO source(path,fingerprint,project,source_day,state) VALUES(?,?,?,?,?)",
                (source, fingerprint or hashlib.sha256(raw).hexdigest(), project, "2026-12-14", state),
            )
            db.execute(
                "INSERT INTO fact(path,summary,keywords,evidence) VALUES(?,?,?,?)",
                (source, summary, QUERY, quote),
            )
        return source

    def search(self, query=QUERY, **kwargs):
        kwargs.setdefault("workspace", "example")
        return store.search_memory(query=query, memory_repo=self.repo, **kwargs)["entries"]

    def hits(self, query=QUERY, **kwargs):
        return [item for item in self.search(query, **kwargs) if item["kind"] == "fact"]

    def test_formal_exposes_source_quote_with_project_and_scope(self):
        name = self.fact("valid")
        self.fact("other-project", project="other")
        with patch("amem.knowledge._index", side_effect=AssertionError("query initialized writable index")):
            entries = self.hits(limit=1)
            self.assertEqual([item["source"] for item in entries], [name])
            self.assertEqual(entries[0]["quote"], QUOTE)
            self.assertEqual(entries[0]["project"], "example")
            self.assertEqual(entries[0]["knowledge_tier"], "formal")
            self.assertEqual([item["source"] for item in self.hits("上次监听怎么恢复？", scope="memory")], [name])
            self.assertFalse(self.hits(scope="history"))
            self.assertFalse(self.hits(scope="docs"))
            self.assertFalse(self.hits(include_formal=False))
            self.assertFalse(self.hits(query=""))
            self.assertFalse(self.hits(workspace="***"))
            self.assertEqual(len(self.hits(workspace="")), 2)

    def test_excluded_pending_stale_missing_quotes_and_title_only_are_not_facts(self):
        keep = self.fact("valid")
        self.fact("pending", state="pending")
        self.fact("staged", state="awaiting_exam")
        self.fact("skipped", state="skipped")
        excluded = self.fact("excluded")
        stale = self.fact("edited")
        (self.repo / stale).write_text(QUOTE + "追加内容", encoding="utf-8")
        missing = self.fact("deleted")
        (self.repo / missing).unlink()
        self.fact("unknown-digest", fingerprint="legacy")
        self.fact("quote-not-in-source", body="机柜处验收通过。")
        self.fact("title-only", quote="机柜处验收通过。")
        self.fact("across-topics", quote="监听在三楼，部署使用原游标恢复。")
        alias = self.fact("linked")
        (self.repo / alias).unlink()
        (self.repo / alias).symlink_to(self.repo / keep)
        with patch.dict("os.environ", {"AMEM_EVALUATION_ISOLATION": "1",
                                       "AMEM_EVALUATION_EXCLUDED_SOURCES": excluded}):
            self.assertEqual([item["source"] for item in self.hits()], [keep])

    def test_explicit_identifiers_not_prefixes(self):
        right = self.fact("right", quote="DEMO-42 监听从原游标恢复。")
        self.fact("wrong", quote="DEMO-420 监听从原游标恢复。")
        self.fact("detached", quote="卡片 DEMO-42. 监听从原游标恢复。")
        self.assertEqual([item["source"] for item in self.hits("监听恢复 DEMO-42")], [right])

    def test_missing_or_bad_index_keeps_read_only_markdown_search(self):
        (self.repo / "MEMORY.md").write_text("- 监听恢复：Markdown 记录\n", encoding="utf-8")
        entries = self.search(workspace="")
        self.assertEqual([item["kind"] for item in entries], ["memory"])
        self.assertFalse((self.repo / ".amem").exists())
        db = self.repo / ".amem" / "knowledge.sqlite3"
        db.parent.mkdir()
        db.write_bytes(b"not SQLite")
        entries = self.search(workspace="")
        self.assertEqual([item["kind"] for item in entries], ["memory"])
        self.assertEqual(db.read_bytes(), b"not SQLite")

    def test_ask_consumes_formal_evidence_once(self):
        name = self.fact("valid-ask")
        report = knowledge.answer(QUERY, repo=self.repo, project="example", use_model=False)
        cited = [d for d in report["evidence"] if d.get("quote") == QUOTE]
        self.assertEqual([d["source"] for d in cited], [name])
