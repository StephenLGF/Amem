"""Temporary-vault integration tests for the optional index and dimension CLI."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import subprocess
import threading
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from amem import chat, cli, evidence, index_service, knowledge, mcp_server, store


class IndexServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="amem-index-integration-")
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name).resolve() / "vault"
        self.repo.mkdir()
        environment = patch.dict(os.environ, {
            "AMEM_ES_URL": "",
            "AMEM_DIMENSION_GAP": "",
            "AMEM_EVALUATION_EXCLUDED_SOURCES": "",
            "AMEM_EVALUATION_DATASETS": "",
        })
        environment.start()
        self.addCleanup(environment.stop)

    def add_fact(self, name: str, *, project: str = "demo",
                 quote: str = "断线恢复沿用原游标。", summary: str = "断线恢复沿用原游标",
                 tags: str = "deploy backend", state: str = "extracted") -> str:
        relative = f"history/codex/{name}.md"
        path = self.repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# {name}\n\n{quote}\n", encoding="utf-8")
        fingerprint = hashlib.sha256(path.read_bytes()).hexdigest()
        with knowledge._index(self.repo) as db:
            db.execute(
                "INSERT INTO source(path,fingerprint,project,source_day,state) VALUES(?,?,?,?,?)",
                (relative, fingerprint, project, "2026-01-01", state),
            )
            db.execute(
                "INSERT INTO fact(path,summary,keywords,evidence) VALUES(?,?,?,?)",
                (relative, summary, tags, quote),
            )
        return relative

    def sync_evidence(self) -> None:
        index_service._prepare_documents(self.repo, seal=True)

    def documents(self) -> list[dict]:
        with knowledge._read_index(self.repo) as db:
            result = list(evidence.documents(db, self.repo))
        return [dict(item, source_day="2026-01-01") for item in result]

    def test_distilled_snippet_upsert_without_exam_and_stale_rejection(self):
        from amem.candidate_stage import stage_extracted
        quote = "断线恢复沿用原游标。"
        relative = self.add_fact("unchecked", quote=quote, state="awaiting_exam")
        with knowledge._index(self.repo) as db:
            row = db.execute("SELECT * FROM source WHERE path=?", (relative,)).fetchone()
            stage_extracted(db, row, {"summary": quote, "keywords": "恢复", "evidence": quote})
        with patch("amem.elastic.enabled", return_value=True), patch("amem.elastic.upsert") as upsert:
            self.assertEqual(index_service.sync_paths(self.repo, [relative]), 1)
        sent, = upsert.call_args.args[0]
        remote = dict(sent, match_field="fragment", es_score=1.)
        with patch("amem.elastic.enabled", return_value=True), patch(
                "amem.elastic.search_ranked", return_value=[dict(remote, quote="伪造"), remote]):
            match, = index_service.search_ranked_index(self.repo, "断线恢复", project="demo")
            self.assertFalse(match["certified"])
            self.assertEqual(match["quote"], quote)
            self.assertEqual(index_service.search_ranked_index(self.repo, "断线恢复", project="other"), [])
            (self.repo / relative).write_text("revised", encoding="utf-8")
            self.assertEqual(index_service.search_ranked_index(self.repo, "断线恢复", project="demo"), [])

    def test_rebuild_sync_and_status_share_real_evidence_documents(self) -> None:
        self.add_fact("UNPUBLISHED_FULL_SOURCE_MARKER")
        with (
            patch("amem.elastic.enabled", return_value=True),
            patch("amem.elastic.rebuild", return_value={"indexed": 1}) as remote_rebuild,
        ):
            rebuilt = index_service.rebuild(self.repo)
        self.assertTrue(rebuilt["remote_updated"])
        self.assertEqual(rebuilt["documents"], 1)
        self.assertEqual(rebuilt["evidence_sync"]["active"], 1)
        self.assertEqual(remote_rebuild.call_args.kwargs["alias"], index_service._vault_alias(self.repo))
        sent = remote_rebuild.call_args.args[0]
        self.assertEqual(sent, self.documents())
        self.assertNotIn("# UNPUBLISHED_FULL_SOURCE_MARKER", json.dumps(sent, ensure_ascii=False))
        self.assertEqual(set(sent[0]), {
            "id", "path", "project", "summary", "tags", "quote", "dimension",
            "version", "fingerprint", "start", "end", "knowledge_id", "source_day",
        })

        with (
            patch("amem.elastic.enabled", return_value=True),
            patch("amem.elastic.sync", return_value={"unchanged": 1}) as remote_sync,
        ):
            synchronized = index_service.sync(self.repo)
        self.assertTrue(synchronized["remote_updated"])
        self.assertEqual(synchronized["documents"], 1)
        remote_sync.assert_called_once()
        report = index_service.status(self.repo)
        self.assertEqual(report["documents"], 1)
        self.assertEqual(report["projects"], {"demo": 1})
        self.assertIn("document_dimensions", report)

        with patch("amem.elastic.rebuild") as disabled_rebuild:
            disabled = index_service.rebuild(self.repo)
        self.assertFalse(disabled["enabled"])
        self.assertFalse(disabled["remote_updated"])
        disabled_rebuild.assert_not_called()

    def test_remote_hits_are_candidates_and_never_override_local_fields(self) -> None:
        keep = self.add_fact("remote-valid")
        other = self.add_fact("remote-other", project="other", quote="另一项目恢复方式。",
                              summary="另一项目恢复方式")
        self.sync_evidence()
        local = next(item for item in self.documents() if item["path"] == keep)
        other_local = next(item for item in self.documents() if item["path"] == other)
        forged = dict(local, summary="伪造摘要", quote="伪造引文", project="other")
        stale = dict(local, fingerprint="0" * 64)
        prepared = dict(local, id="prepared-doc", path="sessions/prepared.md",
                        summary="预备库不能返回", quote="预备库不能返回")
        remote = [prepared, stale, other_local, forged, local, local]
        with (
            patch("amem.elastic.enabled", return_value=True),
            patch("amem.elastic.search", return_value=remote) as search,
        ):
            result = store.search_memory(
                query="断线恢复", workspace="demo", memory_repo=self.repo,
                tags=["deploy", "backend"], limit=10,
            )
        self.assertEqual(search.call_args.kwargs["project"], "demo")
        self.assertEqual(search.call_args.kwargs["tags"], ("deploy", "backend"))
        self.assertEqual(result["count"], 1)
        hit = result["entries"][0]
        self.assertEqual(hit["kind"], "fact")
        self.assertEqual(hit["source"], keep)
        self.assertEqual(hit["quote"], "断线恢复沿用原游标。")
        self.assertEqual(hit["entry"], "断线恢复沿用原游标")
        self.assertEqual(hit["project"], "demo")
        self.assertEqual(hit["tags"], ["deploy", "backend"])
        self.assertEqual(hit["retrieval"], "elasticsearch")

    def test_successful_indexed_search_and_ask_read_no_markdown(self) -> None:
        chosen = self.add_fact("chosen")
        self.add_fact("same-source-peer", quote="另一个文件。", summary="另一个文件")
        for index in range(30):
            self.add_fact(f"not-returned-{index}")
        self.sync_evidence()
        selected = next(item for item in self.documents() if item["path"] == chosen)
        remote = selected
        (self.repo / "MEMORY.md").write_text("- Unrelated raw text.\n")
        original = Path.read_text

        def no_markdown(path, *args, **kwargs):
            if path.suffix == ".md":
                raise AssertionError("unexpected Markdown read")
            return original(path, *args, **kwargs)
        with (
            patch("amem.evidence._read_source", side_effect=AssertionError("source verification on hot path")) as reads,
            patch.object(Path, "read_text", no_markdown),
            patch("amem.knowledge._prepared_answer", side_effect=AssertionError("prep consulted before formal")),
            patch("amem.elastic.enabled", return_value=True),
            patch("amem.elastic.search", return_value=[remote, remote]) as lookup,
        ):
            hits = index_service.search_formal(self.repo, "断线恢复", project="demo", limit=2)
            searched = store.search_memory(query="断线恢复", workspace="demo", memory_repo=self.repo)
            report = knowledge.answer("断线恢复", repo=self.repo, project="demo", use_model=False)
        self.assertEqual([row["source"] for row in hits], [chosen])
        self.assertEqual(hits[0]["quote"], "断线恢复沿用原游标。")
        reads.assert_not_called()
        self.assertEqual(searched["entries"][0]["retrieval"], "elasticsearch")
        self.assertEqual(report["evidence"][0]["source_day"], "2026-01-01")
        self.assertEqual(report["evidence"][0]["start"], selected["start"])
        self.assertEqual(lookup.call_args_list[0].kwargs["limit"], 6)
        alias = lookup.call_args.kwargs["alias"]
        self.assertEqual(alias, index_service._vault_alias(self.repo))
        self.assertNotEqual(alias, index_service._vault_alias(self.repo.parent / "other"))
        self.assertNotIn(str(self.repo), alias)

    def test_real_cli_process_returns_indexed_fragment_without_opening_markdown(self) -> None:
        from http.server import ThreadingHTTPServer
        from test_elastic import FakeElasticsearchHandler

        marker = "CLI_RAW_OUTSIDE_FRAGMENT_81"
        source = self.add_fact(marker)
        server = ThreadingHTTPServer(("127.0.0.1", 0), FakeElasticsearchHandler)
        server.indices, server.aliases, server.requests = {}, {}, []
        server.scrolls, server.scroll_sizes = {}, {}
        server.fail_aliases_once = server.disconnect_after_alias_once = False
        server.fail_bulk_once = server.fail_search_once = server.redirect_next = False
        server.fail_bulk_item_once = None
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        here = Path(__file__).resolve().parents[1]
        env = dict(os.environ, AMEM_ES_URL=f"http://127.0.0.1:{server.server_port}",
                   PYTHONDONTWRITEBYTECODE="1", AMEM_AGENT="")
        env.pop("AMEM_ES_API_KEY", None)
        command = [str(here / "bin" / "amem")]
        build = subprocess.run(
            command + ["index", "rebuild", "--memory-repo", str(self.repo), "--json"],
            env=env, check=True, text=True, capture_output=True,
        )
        self.assertEqual(json.loads(build.stdout)["documents"], 1)
        sent = next(row["raw"] for row in server.requests if row["path"].endswith("/_bulk"))
        self.assertNotIn(("# " + marker).encode(), sent)
        self.assertNotIn("raw_document", json.loads(sent.splitlines()[1]))
        guard = self.repo.parent / "guard"
        guard.mkdir()
        (guard / "sitecustomize.py").write_text(
            "from pathlib import Path\n"
            "orig = Path.open\n"
            "def guarded(self, *a, **kw):\n"
            "    if self.suffix.lower() == '.md': raise RuntimeError('fixture forbids Markdown opens')\n"
            "    return orig(self, *a, **kw)\n"
            "Path.open = guarded\n"
        )
        env["PYTHONPATH"] = str(guard)
        result = subprocess.run(
            command + ["ask", "断线恢复", "--project", "demo", "--no-llm", "--memory-repo", str(self.repo), "--json"],
            env=env, check=True, text=True, capture_output=True,
        )
        item = json.loads(result.stdout)["evidence"][0]
        self.assertEqual((item["source"], item["quote"], item["retrieval"]),
                         (source, "断线恢复沿用原游标。", "elasticsearch"))

    def test_agent_search_ranks_strict_tiers_and_checks_source_bindings(self) -> None:
        keyword = self.add_fact("kw", quote="新的方案按当前配置执行。", summary="按当前配置执行", tags="断线恢复")
        summary = self.add_fact("summary", quote="不清空缓存，沿用已记录的游标。",
                                summary="断线恢复不清空缓存", tags="cache")
        fragment = self.add_fact("quote", summary="保留游标", tags="cache")
        summary_second = self.add_fact("summary-second", quote="恢复时从检查点继续。", summary="断线恢复从检查点继续")
        other = self.add_fact("wrong-project", project="elsewhere", tags="断线恢复")
        stale = self.add_fact("stale-source", tags="断线恢复")
        self.sync_evidence()
        docs = {r["path"]: r for r in self.documents()}
        def hit(path, field, score):
            return dict(docs[path], match_field=field, es_score=score)
        batch = [hit(fragment, "fragment", 999), hit(summary, "summary", 6),
                 hit(keyword, "keyword", 0.2), hit(summary_second, "summary", 9),
                 hit(other, "keyword", 900), hit(stale, "keyword", 99),
                 dict(hit(fragment, "keyword", 500), tags=["断线恢复"]),
                 dict(hit(keyword, "keyword", 500), source_day="2026-01-02")]
        with knowledge._index(self.repo) as db:
            db.execute("UPDATE source SET fingerprint=? WHERE path=?", ("a" * 64, stale))
        with (patch("amem.elastic.enabled", return_value=True),
              patch("amem.elastic.search_ranked", return_value=batch) as lookup,
              patch("amem.evidence._read_source", side_effect=AssertionError("hot path read original"))):
            result = store.search_memory(query="断线恢复", workspace="demo", scope="memory",
                                         source_day="2026-01-01", ranked=True, memory_repo=self.repo)
        self.assertEqual([r["source"] for r in result["entries"]], [keyword, summary_second, summary, fragment])
        self.assertEqual([r["match_field"] for r in result["entries"]], ["keyword", "summary", "summary", "fragment"])
        self.assertEqual(lookup.call_args.kwargs["source_day"], "2026-01-01")
        self.assertEqual(result["entries"][0]["quote"], docs[keyword]["quote"])
        wrong = store.search_memory(query="断线恢复", source_day="2026-01-02", ranked=True, memory_repo=self.repo)
        self.assertEqual(wrong["count"], 0)
        with self.assertRaisesRegex(ValueError, "有效日期"):
            store.search_memory(query="断线恢复", source_day="2026-02-30", ranked=True, memory_repo=self.repo)
        with self.assertRaisesRegex(ValueError, "日期过滤"):
            store.search_memory(query="断线恢复", source_day="2026-01-01", scope="history",
                                ranked=True, memory_repo=self.repo)
        fallback = store.search_memory(query="断线恢复", workspace="demo", source_day="2026-01-01",
                                       ranked=True, memory_repo=self.repo)
        self.assertEqual(fallback["entries"][0]["source"], keyword)
        self.assertEqual(fallback["entries"][0]["retrieval"], "local_evidence")
        self.assertNotIn(stale, [r["source"] for r in fallback["entries"]])

    def test_fragment_date_matches_seal_and_scoped_filter(self) -> None:
        source = self.add_fact("dated-fragment")
        self.sync_evidence()
        item = next(row for row in self.documents() if row["path"] == source)
        with (
            patch("amem.elastic.enabled", return_value=True),
            patch("amem.elastic.search", return_value=[dict(item, source_day="2026-01-02"), item]),
            patch("amem.evidence._read_source", side_effect=AssertionError("unexpected source read")),
        ):
            right = index_service.search_indexed(self.repo, "断线恢复", source_day="2026-01-01")
            self.assertEqual(right[0]["source_day"], "2026-01-01")
            self.assertEqual(index_service.search_indexed(self.repo, "断线恢复", source_day="2026-01-02"), [])

    def test_document_filter_empty_and_literal_ids(self) -> None:
        self.add_fact("known")
        self.sync_evidence()
        with knowledge._read_index(self.repo) as db, patch("amem.evidence._read_source") as reads:
            self.assertEqual(list(evidence.documents(db, self.repo, document_ids=())), [])
            self.assertEqual(list(evidence.documents(db, self.repo, document_ids=("' OR 1=1 --",))), [])
        reads.assert_not_called()

    def test_remote_summary_match_cannot_bypass_quote_grounding(self) -> None:
        bad = self.add_fact("summary-hits", quote="这条实际只讲种植兰花。", summary="断线恢复沿用原游标")
        good = self.add_fact("locally-grounded")
        self.sync_evidence()
        candidate = next(item for item in self.documents() if item["path"] == bad)
        with (
            patch("amem.elastic.enabled", return_value=True),
            patch("amem.elastic.search", return_value=[candidate]),
        ):
            hits = index_service.search_formal(self.repo, "断线恢复", project="demo", limit=3)
        self.assertEqual([(row["source"], row["retrieval"]) for row in hits],
                         [(good, "local_evidence")])

    def test_stale_cross_project_and_prepared_only_hits_fall_back_safely(self) -> None:
        keep = self.add_fact("poison-fallback")
        other = self.add_fact("poison-other", project="other", quote="其他项目不能泄漏。",
                              summary="其他项目不能泄漏")
        self.sync_evidence()
        local = next(item for item in self.documents() if item["path"] == keep)
        other_local = next(item for item in self.documents() if item["path"] == other)
        remote = [dict(local, fingerprint="f" * 64), other_local,
                  dict(local, id="prepared-only", summary="预备内容", quote="预备内容")]
        with (
            patch("amem.elastic.enabled", return_value=True),
            patch("amem.elastic.search", return_value=remote),
        ):
            entries = store.search_memory(
                query="断线恢复", workspace="demo", memory_repo=self.repo,
                tags=["deploy", "backend"],
            )["entries"]
        self.assertEqual([item["source"] for item in entries], [keep])
        self.assertEqual(entries[0]["retrieval"], "local_evidence")

    def test_disconnection_searches_both_new_and_legacy_local_knowledge(self) -> None:
        new_source = self.add_fact("new-local", quote="维度恢复保留新游标。",
                                   summary="维度恢复保留新游标")
        self.sync_evidence()
        old_source = self.add_fact("old-local", project="legacy-only")
        # Remove only the second-generation rows: the old fact remains valid and
        # exercises the pre-existing SQLite retrieval path.
        with knowledge._index(self.repo) as db:
            for table in ("knowledge_evidence", "knowledge_batch", "legacy_fact_state",
                          "knowledge_version", "knowledge", "evidence"):
                db.execute(f"DELETE FROM {table}")
        (self.repo / "MEMORY.md").write_text("- 恢复保留旧 Markdown 知识\n", encoding="utf-8")
        with (
            patch("amem.elastic.enabled", side_effect=RuntimeError("offline")),
        ):
            new_entries = store.search_memory(
                query="维度恢复", workspace="demo", memory_repo=self.repo,
            )["entries"]
            old_entries = store.search_memory(
                query="断线恢复", workspace="legacy-only", memory_repo=self.repo,
            )["entries"]
            markdown_entries = store.search_memory(
                query="恢复 Markdown", workspace="", memory_repo=self.repo,
            )["entries"]
        self.assertIn(new_source, [item["source"] for item in new_entries])
        self.assertIn(old_source, [item["source"] for item in old_entries])
        self.assertIn("memory", [item["kind"] for item in markdown_entries])

    def test_offline_tag_and_and_tag_only_listing_do_not_return_untagged_notes(self) -> None:
        both = self.add_fact("tag-both")
        self.add_fact("tag-one", tags="deploy", quote="只有单标签的恢复记录。",
                      summary="只有单标签的恢复记录")
        self.sync_evidence()
        (self.repo / "MEMORY.md").write_text("- 恢复 deploy backend 普通笔记\n", encoding="utf-8")
        with patch("amem.elastic.enabled", side_effect=RuntimeError("offline")):
            filtered = store.search_memory(
                query="恢复", workspace="demo", memory_repo=self.repo,
                tags=["deploy", "backend"],
            )
            listing = store.search_memory(
                workspace="demo", memory_repo=self.repo, tags=["deploy,backend"],
            )
        self.assertEqual([item["source"] for item in filtered["entries"]], [both])
        self.assertEqual([item["source"] for item in listing["entries"]], [both])
        self.assertNotIn("memory", {item["kind"] for item in filtered["entries"]})

    def test_edited_or_isolated_sources_never_return_remote_content(self) -> None:
        source = self.add_fact("invalid-after-sync")
        self.sync_evidence()
        document = self.documents()[0]
        (self.repo / source).write_text("原文已经变化。\n", encoding="utf-8")
        with (
            patch("amem.elastic.enabled", return_value=True),
            patch("amem.elastic.sync", side_effect=RuntimeError("simulated partial update")) as failed,
        ):
            with self.assertRaises(RuntimeError):
                index_service.sync(self.repo)
            self.assertEqual(failed.call_args.args[0], [])
        with (
            patch("amem.elastic.enabled", return_value=True),
            patch("amem.elastic.search", return_value=[document]),
        ):
            stale_entries = store.search_memory(
                query="断线恢复", workspace="demo", memory_repo=self.repo,
            )["entries"]
        self.assertFalse(stale_entries)

        # Recreate a valid record, then isolate its exact source without syncing
        # away the now-stale remote candidate first.
        second = self.add_fact("isolated-source")
        self.sync_evidence()
        isolated = next(item for item in self.documents() if item["path"] == second)
        with (
            patch.dict(os.environ, {
                "AMEM_EVALUATION_ISOLATION": "1",
                "AMEM_EVALUATION_EXCLUDED_SOURCES": second,
            }),
            patch("amem.elastic.enabled", return_value=True),
            patch("amem.elastic.search", return_value=[isolated]),
        ):
            isolated_entries = store.search_memory(
                query="断线恢复", workspace="demo", memory_repo=self.repo,
            )["entries"]
        self.assertFalse(isolated_entries)

    def test_ask_chat_and_mcp_reuse_shared_index(self) -> None:
        source = self.add_fact("shared-query")
        self.sync_evidence()
        document = self.documents()[0]
        with (
            patch("amem.elastic.enabled", return_value=True),
            patch("amem.elastic.search", return_value=[document]),
            patch("amem.knowledge._prepared_answer", return_value=None),
        ):
            report = knowledge.answer(
                "断线如何恢复？", repo=self.repo, project="demo", use_model=False,
                tags=["deploy", "backend"],
            )
        self.assertEqual(report["evidence"][0]["source"], source)
        self.assertEqual(report["evidence"][0]["quote"], "断线恢复沿用原游标。")

        output = io.StringIO()
        with (
            patch("amem.elastic.enabled", return_value=True),
            patch("amem.elastic.search", return_value=[document]),
        ):
            chat.converse(
                repo=self.repo, project="demo", limit=5,
                stream=io.StringIO("断线如何恢复？\n"), output=output,
                json_output=True, use_model=False,
            )
        chat_report = json.loads(output.getvalue())
        self.assertEqual(chat_report["evidence"][0]["source"], source)

        with patch("amem.knowledge.answer", return_value={"answer": "local"}) as answer:
            payload, is_error = mcp_server.call_tool(
                "memory_query", {"query": "恢复", "tags": ["deploy", "backend"]}, self.repo,
            )
        self.assertFalse(is_error)
        self.assertEqual(payload, {"answer": "local"})
        self.assertEqual(answer.call_args.kwargs["tags"], ("deploy", "backend"))

        with patch("amem.mcp_server.search_memory", return_value={"count": 0, "entries": []}) as search:
            payload, is_error = mcp_server.call_tool(
                "memory_search", {"query": "恢复", "tags": ["deploy", "backend"]}, self.repo,
            )
        self.assertFalse(is_error)
        self.assertEqual(payload["count"], 0)
        self.assertEqual(search.call_args.kwargs["tags"], ("deploy", "backend"))

    def test_index_status_is_read_only_on_empty_vault(self) -> None:
        self.assertEqual(index_service.status(self.repo)["documents"], 0)
        self.assertFalse((self.repo / ".amem").exists())

    def test_index_cli_status_and_legacy_exam_help(self) -> None:
        self.add_fact("explicit-index")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["index", "rebuild", "--memory-repo", str(self.repo), "--json"]), 0)
        self.assertEqual(json.loads(output.getvalue())["documents"], 1)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["index", "status", "--memory-repo", str(self.repo), "--json"]), 0)
        self.assertEqual(json.loads(output.getvalue())["documents"], 1)

    def test_cli_ask_forwards_multi_tags_without_reading_model_config(self) -> None:
        with patch("amem.knowledge.answer", return_value={"answer": "local"}) as answer:
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                rc = cli.main([
                    "ask", "恢复", "--project", "demo", "--tag", "deploy,backend",
                    "--tag", "recovery", "--no-llm", "--memory-repo", str(self.repo),
                ])
        self.assertEqual(rc, 0)
        self.assertEqual(answer.call_args.kwargs["tags"], ["deploy,backend", "recovery"])
        self.assertFalse(answer.call_args.kwargs["use_model"])


if __name__ == "__main__":
    unittest.main()
