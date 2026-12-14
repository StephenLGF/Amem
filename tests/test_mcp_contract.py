"""Contract tests for memory_query read-only declarations and legacy inputs."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from amem import knowledge, mcp_server


class MemoryQueryContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tool = next(tool for tool in mcp_server.TOOLS if tool["name"] == "memory_query")
        self.repo = Path("/tmp/amem-mcp-contract-test")

    def test_annotations_mark_read_only_with_optional_network_model(self) -> None:
        annotations = self.tool["annotations"]
        self.assertIs(annotations["readOnlyHint"], True)
        self.assertIs(annotations["openWorldHint"], True)
        self.assertIs(self.tool["inputSchema"]["additionalProperties"], False)

    def test_schema_exposes_inert_deprecated_compatibility_parameter(self) -> None:
        prop = self.tool["inputSchema"]["properties"]["auto_acquire"]
        self.assertEqual(prop["type"], "boolean")
        self.assertIs(prop["default"], False)
        self.assertIn("ignored", prop["description"])
        self.assertIn("no source acquisition or writes", prop["description"])

    def test_description_and_server_instructions_state_read_only(self) -> None:
        for text in (self.tool["description"], mcp_server.SERVER_INSTRUCTIONS):
            with self.subTest(text=text):
                self.assertIn("auto_acquire", text)
                self.assertIn("read-only", text.casefold())
                self.assertIn("PR/card/history", text)

    def test_auto_acquire_false_disables_automatic_acquisition(self) -> None:
        with (
            patch("amem.live_evidence.collect_live", side_effect=AssertionError("legacy lookup called")),
            patch("amem.knowledge.answer", return_value={"answer": "local"}) as answer,
        ):
            payload, is_error = mcp_server.call_tool(
                "memory_query",
                {"query": "local evidence", "use_model": True, "auto_acquire": False},
                self.repo,
            )

        self.assertFalse(is_error)
        self.assertEqual(payload, {"answer": "local"})
        self.assertTrue(answer.call_args.kwargs["use_model"])
        self.assertIs(answer.call_args.kwargs["auto_acquire"], False)

    def test_mcp_auto_acquire_false_has_no_database_or_hint_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "vault"
            repo.mkdir()
            projects = repo / "projects"
            projects.mkdir()
            (projects / "demo.md").write_text("# 发布门户\n- 发布门户在周四同步。\n", encoding="utf-8")

            def complete(_instruction, data):
                if not data["searches"]:
                    return {"actions": [{"tool": "search", "query": "发布门户", "scope": "memory"}]}
                hit = data["evidence"][0]["id"]
                return {"answer": "周四同步", "citations": [hit], "search_hints": [
                    {"alias": "发布台", "evidence_id": hit},
                ]}

            with (
                patch("amem.live_evidence.collect_live", side_effect=AssertionError("legacy lookup called")),
                patch("amem.knowledge.model_configured", return_value=True),
                patch("amem.knowledge.complete_json", side_effect=complete),
                patch("amem.knowledge._save_hints", wraps=knowledge._save_hints) as save_hints,
            ):
                payload, is_error = mcp_server.call_tool(
                    "memory_query",
                    {
                        "query": "发布台什么时候同步？", "project": "demo",
                        "use_model": True, "auto_acquire": False,
                    },
                    repo,
                )

            self.assertFalse(is_error)
            self.assertEqual(payload["mode"], "llm")
            save_hints.assert_not_called()
            self.assertFalse((repo / ".amem" / "knowledge.sqlite3").exists())

    def test_legacy_model_call_never_enables_acquisition(self) -> None:
        with (
            patch("amem.live_evidence.collect_live", side_effect=AssertionError("legacy lookup called")),
            patch("amem.knowledge.answer", return_value={"answer": "composed"}) as answer,
        ):
            _, is_error = mcp_server.call_tool(
                "memory_query",
                {"query": "compose an answer", "use_model": True},
                self.repo,
            )

        self.assertFalse(is_error)
        self.assertIs(answer.call_args.kwargs["auto_acquire"], False)

    def test_use_model_false_always_disables_automatic_acquisition(self) -> None:
        for arguments in (
            {"query": "local only", "use_model": False},
            {"query": "local only", "use_model": False, "auto_acquire": True},
        ):
            with self.subTest(arguments=arguments):
                with (
                    patch("amem.live_evidence.collect_live", side_effect=AssertionError("legacy lookup called")),
                    patch("amem.knowledge.answer", return_value={"answer": "local"}) as answer,
                ):
                    _, is_error = mcp_server.call_tool("memory_query", arguments, self.repo)

                self.assertFalse(is_error)
                self.assertIs(answer.call_args.kwargs["use_model"], False)
                self.assertIs(answer.call_args.kwargs["auto_acquire"], False)


if __name__ == "__main__":
    unittest.main()
