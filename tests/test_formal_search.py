"""Read-only search over genuine SQLite formal facts, not staged candidates."""

import hashlib
import sqlite3
import sys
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

    def test_cli_ask_merges_and_bonus_requires_relevant_current_original(self):
        import json
        import subprocess

        old = self.fact("legacy")
        quote = "监听失败后用备用令牌恢复。"
        staged = self.fact("new", quote=quote, state="awaiting_exam")
        irrelevant = self.fact("wrong-topic", quote="计数器共有 99 个字段。", state="awaiting_exam")
        from amem.candidate_stage import ensure_schema
        from amem.evolution import schema
        with knowledge._index(self.repo) as db:
            ensure_schema(db)
            schema(db)
            for source, excerpt, name in ((staged, quote, "winner"),
                                          (irrelevant, "计数器共有 99 个字段。", "other")):
                fp = hashlib.sha256((self.repo / source).read_bytes()).hexdigest()
                db.execute("""INSERT INTO prepared_candidate
                    (id,origin,identity_key,source_path,fingerprint,project,summary,evidence,status,created_at)
                    VALUES(?,'distill',?,?,?,?,?,?,'awaiting_exam','2026-12-15')""",
                    (name, name, source, fp, "example", "监听恢复摘要", excerpt))
                db.execute("INSERT INTO evolution_review VALUES(?,?,?)", (name, name, "fixture"))
        cli = Path(__file__).resolve().parents[1] / "bin" / "amem"
        launcher = ([sys.executable, "-I", "-X", "utf8", str(cli.with_name("amem_windows.py"))]
                    if sys.platform == "win32" else [str(cli)])
        result = subprocess.run([*launcher, "ask", QUERY, "--project", "example", "--no-llm",
                                 "--memory-repo", str(self.repo), "--json"],
                                check=True, encoding="utf-8", capture_output=True)
        evidence = json.loads(result.stdout)["evidence"]
        self.assertEqual({r["source"] for r in evidence}, {old, staged})
        self.assertTrue(all(r["certification_bonus"] == 0 for r in evidence))
        with patch("amem.evolution.bonus", return_value=0.05):
            hits = self.hits()
            self.assertEqual([r["source"] for r in hits], [staged, old])
            self.assertEqual([r["certified"] for r in hits], [True, False])
            (self.repo / staged).write_text(quote + "\n新版本。")
            self.assertEqual([r["source"] for r in self.hits()], [old])

    def test_formal_exposes_source_quote_with_project_and_scope(self):
        name = self.fact("valid")
        self.fact("other-project", project="other")
        with patch("amem.knowledge._index", side_effect=AssertionError("query initialized writable index")):
            entries = self.hits(limit=1)
            self.assertEqual([item["source"] for item in entries], [name])
            self.assertEqual(entries[0]["quote"], QUOTE)
            self.assertEqual(entries[0]["project"], "example")
            self.assertNotIn("knowledge_tier", entries[0])
            self.assertFalse(entries[0]["certified"])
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
