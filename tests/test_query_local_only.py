"""Ask/chat/MCP may synthesize from local memory but must never acquire it."""

import contextlib
import io
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from amem import chat, cli, knowledge, mcp_server


class QueryLocalOnlyTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path("/__isolated_amem_query_policy_fixture__")
        self.assertFalse(self.repo.exists())
        self.stop = contextlib.ExitStack()
        self.addCleanup(self.stop.close)
        for name in ("amem.acquisition.acquire", "amem.live_evidence.collect_live",
                     "amem.knowledge._save_hints", "amem.knowledge._index"):
            self.stop.enter_context(patch(name, side_effect=AssertionError("disallowed query side effect: " + name)))
        self.stop.enter_context(patch.object(knowledge, "model_configured", return_value=True))
        self.stop.enter_context(patch.object(knowledge, "_load_hints", return_value=[]))
        self.stop.enter_context(patch.object(knowledge, "_prepared_answer", return_value=None))
        self.stop.enter_context(patch.object(knowledge, "_search_evidence", return_value=[]))
        self.stop.enter_context(patch.object(knowledge, "redact_text", side_effect=lambda text: text))
        self.stop.enter_context(patch.object(chat, "redact_text", side_effect=lambda text: text))

    def assert_gap(self, result):
        self.assertEqual(result["mode"], "fallback")
        self.assertTrue(result["knowledge_gap"])
        self.assertFalse(result["acquisition"]["attempted"])
        self.assertFalse(result["acquisition"]["saved"])
        self.assertEqual(result["live"], [])
        self.assertIn("Agent", result["hint"])
        self.assertFalse(self.repo.exists())

    @staticmethod
    def gap(_instruction, data):
        if data["evidence"]:
            raise AssertionError("External evidence bypassed the local store")
        return {"knowledge_gap": "未找到足以作答的库内资料"}

    def test_direct_answer_ignores_legacy_acquisition_and_live_arguments(self):
        with patch.object(knowledge, "complete_json", side_effect=self.gap):
            for args in ({}, {"auto_acquire": True, "live": [{"ok": True, "source": "outside"}]}):
                with self.subTest(args=args):
                    self.assert_gap(knowledge.answer("柜台迁移情况", repo=self.repo, **args))

    def test_cli_ask_ignores_legacy_remote_parameters(self):
        for flags in ([], ["--repo", "/unavailable", "--pr", "7", "--pr-repo", "demo",
                           "--card", "DEMO-42", "--commit", "abc123", "--profile", "example"]):
            out = io.StringIO()
            with self.subTest(flags=flags), contextlib.redirect_stdout(out), \
                    patch.object(knowledge, "complete_json", side_effect=self.gap):
                rc = cli.main(["ask", "柜台迁移情况", "--memory-repo", str(self.repo), "--llm", "--json", *flags])
            self.assertEqual(rc, 0)
            self.assert_gap(json.loads(out.getvalue()))

    def test_chat_daily_defaults_to_model_unless_disabled(self):
        for flags, expected in [([], True), (["--llm"], True), (["--no-llm"], False)]:
            output = io.StringIO()
            with self.subTest(flags=flags), patch("sys.stdin", io.StringIO("2026-12-14日报\n")), \
                    contextlib.redirect_stdout(output), patch.object(knowledge, "_daily_evidence", return_value=[]), \
                    patch.object(knowledge, "_model_answer", return_value={"mode": "llm"}) as model:
                self.assertEqual(chat.main(["--memory-repo", str(self.repo), "--json", *flags]), 0)
                self.assertEqual(model.called, expected)
                self.assertEqual(json.loads(output.getvalue())["mode"], "llm" if expected else "fallback")

    def test_chat_failure_does_not_suggest_enabling_model_again(self):
        with patch.object(knowledge, "_model_answer", side_effect=knowledge.ModelError("请求超时")), \
                patch.object(knowledge, "_search_evidence", return_value=[{"source": "projects/demo.md"}]):
            result = knowledge.answer("柜台迁移情况", repo=self.repo)
        self.assertEqual(result["errors"], ["请求超时"])
        self.assertNotIn("--llm", result["answer"] + result["hint"])

    def test_chat_queries_from_same_read_only_answer_path(self):
        out = io.StringIO()
        with patch.object(knowledge, "complete_json", side_effect=self.gap):
            chat.converse(repo=self.repo, project="", limit=5,
                          stream=io.StringIO("柜台迁移情况\n/exit\n"), output=out,
                          use_model=True, json_output=True)
        self.assert_gap(json.loads(out.getvalue()))

    def test_mcp_default_and_old_explicit_enabled_are_both_read_only(self):
        for flags in ({}, {"auto_acquire": True, "pr": "7", "pr_repo": "demo", "card": "DEMO-42"}):
            with self.subTest(flags=flags), patch.object(knowledge, "complete_json", side_effect=self.gap):
                result, error = mcp_server.call_tool(
                    "memory_query", {"query": "柜台迁移情况", "use_model": True, **flags}, self.repo,
                )
            self.assertFalse(error)
            self.assert_gap(result)

    def test_model_can_answer_with_existing_evidence_without_hint_writeback(self):
        evidence = {"source": "projects/demo.md", "text": "完成切换。", "quote": "完成切换。"}
        def model(_instruction, data):
            if not data["searches"]:
                return {"actions": [{"tool": "search", "scope": "memory", "query": "切换"}]}
            hit = data["evidence"][0]["id"]
            return {"answer": "已完成切换。", "citations": [hit],
                    "search_hints": [{"alias": "切换", "evidence_id": hit}]}
        with patch.object(knowledge, "complete_json", side_effect=model), \
                patch.object(knowledge, "_search_evidence", return_value=[evidence]):
            result, error = mcp_server.call_tool(
                "memory_query", {"query": "讲一下切换", "use_model": True, "auto_acquire": True}, self.repo,
            )
        self.assertFalse(error)
        self.assertEqual(result["mode"], "llm")
        self.assertEqual(result["citations"], [1])
        self.assertEqual(result["evidence"][0]["quote"], evidence["quote"])
        self.assertFalse(result["acquisition"]["attempted"])
        self.assertFalse(self.repo.exists())

    def test_daily_can_still_use_local_summary_without_model(self):
        with patch.object(knowledge, "complete_json", side_effect=AssertionError("model called")), \
                patch.object(knowledge, "_daily_evidence", return_value=[]) as daily:
            result, error = mcp_server.call_tool(
                "memory_query", {"query": "2026-12-14日报", "use_model": True}, self.repo,
            )
        self.assertFalse(error)
        daily.assert_called_once_with(self.repo, "2026-12-14")
        self.assertEqual(result["date"], "2026-12-14")
