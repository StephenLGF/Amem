"""Only bounded explicitly authorized code/document reads may fill a query gap."""

import contextlib
import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from amem import cli, gap_evidence, knowledge, mcp_server


DOC = "https://testtenant.feishu.cn/wiki/FOO2026DEMO"
QUERY = "releaseWindow"
ROOT = Path("/__amem_gap_fixture__")


class ScopedGapTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        for name in ("amem.acquisition.acquire", "amem.live_evidence.collect_live",
                     "amem.knowledge._index", "amem.knowledge._save_hints"):
            stack.enter_context(patch(name, side_effect=AssertionError("unapproved operation attempted")))
        stack.enter_context(patch.object(knowledge, "_prepared_answer", return_value=None))
        stack.enter_context(patch.object(knowledge, "_load_hints", return_value=[]))
        self.local = stack.enter_context(patch.object(knowledge, "_search_evidence", return_value=[]))

    def test_chat_text_renders_read_only_excerpt(self):
        from amem.chat import _render
        out = io.StringIO()
        _render({"mode": "scoped_read_fallback", "answer": "只读参考",
                 "evidence": [{"id": 1, "source": "demo/app.py:5", "quote": "releaseWindow = 5"}]},
                out)
        self.assertIn("demo/app.py:5", out.getvalue())
        self.assertIn("releaseWindow = 5", out.getvalue())

    def test_cli_code_only_on_gap_with_no_write(self):
        def files(root, relative, budget):
            self.assertEqual(root, ROOT)
            self.assertEqual(relative, "src/index.ts")
            return b"export const releaseWindow = 'Thursday'\n"
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                patch.object(gap_evidence, "_approved_code_root", return_value=ROOT), \
                patch.object(gap_evidence, "_bounded_command",
                             return_value=b"src/index.ts\0.env\0private/password.ts\0docs/long.md\0../outside.ts\0") as cmd, \
                patch.object(gap_evidence, "_read_code_file", side_effect=files):
            self.assertEqual(cli.main(["ask", QUERY, "--memory-repo", str(ROOT / "vault"),
                                       "--repo", str(ROOT), "--no-llm", "--json"]), 0)
        args=cmd.call_args.args[0]
        self.assertIn("ls-files", args)
        self.assertNotIn("fetch", args)
        self.assertNotIn(QUERY, args)
        result=json.loads(out.getvalue())
        self.assertEqual(result["mode"], "scoped_read_fallback")
        self.assertEqual(result["evidence"][0]["source_kind"], "local_code")
        self.assertEqual(result["citations"], [1])
        self.assertFalse(result["acquisition"]["attempted"])
        self.assertFalse((ROOT / "vault").exists())

    def test_local_material_and_dates_do_not_call_supplement(self):
        self.local.return_value = [{"source": "projects/example.md", "text": "existing"}]
        with patch.object(gap_evidence, "code_evidence", side_effect=AssertionError("supplement on hit")), \
                patch.object(gap_evidence, "document_evidence", side_effect=AssertionError("supplement on daily")), \
                patch.object(knowledge, "_daily_evidence", return_value=[]):
            r = knowledge.answer(QUERY, repo=ROOT, use_model=False, code_repo=str(ROOT))
            self.assertEqual(r["evidence"][0]["source"], "projects/example.md")
            daily = knowledge.answer("2026-12-14日报", repo=ROOT, use_model=False, document=DOC)
            self.assertEqual(daily["date"], "2026-12-14")

    def test_explicit_code_does_not_forward_code_into_a_model_retry(self):
        row = {"source": "sample/test.py:1", "text": "code-reference", "quote": "code-reference"}
        with patch.object(gap_evidence, "code_evidence", return_value=[row]), \
                patch.object(knowledge, "model_configured", return_value=True), \
                patch.object(knowledge, "complete_json", return_value={"knowledge_gap": "没有本地证据"}) as model, \
                patch.object(knowledge, "redact_text", side_effect=lambda x: x):
            r = knowledge.answer(QUERY, repo=ROOT, use_model=True, code_repo=str(ROOT))
        self.assertEqual(r["mode"], "scoped_read_fallback")
        self.assertEqual(r["evidence"][0]["quote"], "code-reference")
        model.assert_called_once()
        self.assertEqual(model.call_args.args[1]["evidence"], [])

    def test_unapproved_docs_and_non_documents_never_touch_lark(self):
        for url in (DOC, "https://evil.example/wiki/FOO2026DEMO",
                    "https://testtenant.feishu.cn/chat/FOO2026DEMO",
                    "https://user@testtenant.feishu.cn/wiki/FOO2026DEMO",
                    "https://testtenant.feishu.cn.evil.example/wiki/FOO2026DEMO"):
            with self.subTest(url=url), patch.dict(os.environ, {"AMEM_QUERY_DOCUMENTS": ""}), \
                    patch.object(gap_evidence, "_bounded_command", side_effect=AssertionError("unapproved document")):
                r, error = mcp_server.call_tool("memory_query", {"query": QUERY, "document": url, "auto_acquire": True}, ROOT)
                self.assertFalse(error)
                self.assertNotEqual(r["mode"], "scoped_read_fallback")

    def test_one_exact_preapproved_doc_scope_with_mock_lark(self):
        raw = json.dumps({"ok": True, "data": {"document": {
            "content": "releaseWindow runs Thursday\ncredentials=secret-releaseWindow\nUnrelated private note",
        }}}).encode()
        with patch.dict(os.environ, {"AMEM_QUERY_DOCUMENTS": DOC}), \
                patch("amem.feishu.find_lark_cli", return_value="lark-cli"), \
                patch.object(gap_evidence, "_bounded_command", return_value=raw) as cmd:
            r, error = mcp_server.call_tool(
                "memory_query", {"query": QUERY, "document": DOC + "?from=chat#anchor", "pr": "42"}, ROOT,
            )
        self.assertFalse(error)
        cmd.assert_called_once()
        argv = cmd.call_args.args[0]
        self.assertEqual(argv[:3], ["lark-cli", "docs", "+fetch"])
        self.assertEqual(argv[argv.index("--doc") + 1], DOC)
        self.assertEqual(argv[argv.index("--scope") + 1], "keyword")
        self.assertEqual([row["quote"] for row in r["evidence"]], ["releaseWindow runs Thursday"])
        self.assertEqual(r["evidence"][0]["source"], DOC)
        self.assertFalse(r["acquisition"]["attempted"])

    def test_bounded_subprocess_discarded_large_stdout(self):
        result = gap_evidence._bounded_command(
            [sys.executable, "-B", "-c", "print('x' * 1000)"], maximum=64, timeout=2,
        )
        self.assertIsNone(result)
