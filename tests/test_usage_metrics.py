"""Cross-entry usage accounting with temporary HOME and Vault only."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from amem import __version__, chat, cli, mcp_server, usage_metrics
from amem.query_history import _history_db


class UsageMetricsTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="amem-usage-metrics-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.repo = self.root / "vault"
        self.repo.mkdir()
        (self.repo / "MEMORY.md").write_text("# Memory\n", encoding="utf-8")
        self.env = mock.patch.dict(os.environ, {
            "HOME": str(self.home),
            "AMEM_NO_SEARCH_HISTORY": "",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def db_path(self) -> Path:
        digest = hashlib.sha256(os.fsencode(self.repo.resolve())).hexdigest()
        return self.home / ".amem-query-history" / f"{digest}.sqlite3"

    def rows(self) -> list[tuple[str, str, int]]:
        path = self.db_path()
        if not path.exists():
            return []
        with sqlite3.connect(path) as db:
            return db.execute(
                "SELECT recorded_day, entrypoint, hits FROM usage_metrics ORDER BY id"
            ).fetchall()

    def run_cli_json(self, *args: str) -> dict:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = cli.main([*args, "--memory-repo", str(self.repo), "--json"])
        self.assertEqual(code, 0)
        return json.loads(output.getvalue())

    def test_schema_contains_only_date_entry_and_hits_and_status_aggregates(self) -> None:
        today = datetime.now().astimezone().date().isoformat()
        usage_metrics.record(self.repo, entrypoint=usage_metrics.ENTRY_CLI_SEARCH, hits=3)
        usage_metrics.record(self.repo, entrypoint=usage_metrics.ENTRY_CLI_ASK, hits=0)
        usage_metrics.record(self.repo, entrypoint=usage_metrics.ENTRY_CHAT, hits=-2)

        with sqlite3.connect(self.db_path()) as db:
            columns = [row[1] for row in db.execute("PRAGMA table_info(usage_metrics)")]
        self.assertEqual(columns, ["id", "recorded_at", "recorded_day", "entrypoint", "hits"])
        self.assertEqual(self.rows(), [
            (today, "cli.search", 3),
            (today, "cli.ask", 0),
            (today, "chat", 0),
        ])
        serialized = json.dumps(self.rows(), ensure_ascii=False)
        for forbidden in ("query", "answer", "project", "workspace", "path", str(self.repo)):
            self.assertNotIn(forbidden, serialized)

        report = usage_metrics.usage(self.repo)
        assert report is not None
        self.assertEqual(report["days"], 7)
        self.assertEqual(report["total_calls"], 3)
        self.assertEqual(report["total_hits"], 3)
        self.assertEqual(report["calls_with_hits"], 1)
        self.assertEqual(report["by_entrypoint"]["cli.search"], {
            "calls": 1, "hits": 3, "calls_with_hits": 1,
        })
        self.assertEqual(report["by_entrypoint"]["cli.ask"]["calls"], 1)
        self.assertEqual(report["daily"][-1]["date"], today)
        self.assertEqual(report["daily"][-1]["calls"], 3)

        status = self.run_cli_json("status")
        self.assertEqual(status["search_usage_7d"]["total_calls"], 3)
        self.assertEqual(status["search_usage_7d"]["total_hits"], 3)
        text_output = io.StringIO()
        with contextlib.redirect_stdout(text_output):
            self.assertEqual(cli.main(["status", "--memory-repo", str(self.repo)]), 0)
        self.assertIn("近七天跨入口检索 3 次，共命中 3 条", text_output.getvalue())
        self.assertIn("cli.search 1 次/3 条", text_output.getvalue())

    def test_each_top_level_entry_records_exactly_once(self) -> None:
        with mock.patch("amem.cli.search_memory", return_value={
            "memory_repo": str(self.repo), "scope": "all", "count": 2,
            "entries": [{"kind": "memory", "entry": "hit"}],
        }):
            self.run_cli_json("search", "敏感查询词")

        with mock.patch("amem.knowledge.answer", return_value={
            "answer": "ok", "evidence": [{"id": 1}, {"id": 2}, {"id": 3}],
        }):
            self.run_cli_json("ask", "敏感问题", "--no-llm")

        with mock.patch("amem.mcp_server.search_memory", return_value={
            "count": 4, "entries": [{}],
        }):
            payload, is_error = mcp_server.call_tool(
                "memory_search", {"query": "敏感 MCP 检索"}, self.repo,
            )
        self.assertFalse(is_error)
        self.assertEqual(payload["count"], 4)

        with mock.patch("amem.knowledge.answer", return_value={
            "answer": "ok", "evidence": [{"id": 1}],
        }):
            payload, is_error = mcp_server.call_tool(
                "memory_query", {"query": "敏感 MCP 问题"}, self.repo,
            )
        self.assertFalse(is_error)
        self.assertEqual(payload["answer"], "ok")

        output = io.StringIO()
        with mock.patch("amem.chat.answer", return_value={
            "answer": "ok", "evidence": [{"id": 1}, {"id": 2}],
        }):
            chat.converse(
                repo=self.repo, project="sensitive-project", limit=5,
                stream=io.StringIO("敏感聊天问题\n/exit\n"), output=output,
                json_output=True,
            )

        counts = Counter(entry for _day, entry, _hits in self.rows())
        self.assertEqual(counts, Counter({
            "cli.search": 1,
            "cli.ask": 1,
            "mcp.memory_search": 1,
            "mcp.memory_query": 1,
            "chat": 1,
        }))
        hits = {entry: hit for _day, entry, hit in self.rows()}
        self.assertEqual(hits, {
            "cli.search": 2,
            "cli.ask": 3,
            "mcp.memory_search": 4,
            "mcp.memory_query": 1,
            "chat": 2,
        })
        # 用量表没有任何查询、答案、项目、原文或路径字段。
        usage_serialized = json.dumps(self.rows(), ensure_ascii=False)
        for forbidden in (
            "敏感查询词", "敏感问题", "敏感 MCP", "敏感聊天", "sensitive-project", str(self.repo),
        ):
            self.assertNotIn(forbidden, usage_serialized)

    def test_no_history_flag_and_environment_disable_every_entry(self) -> None:
        usage_metrics.record(self.repo, entrypoint=usage_metrics.ENTRY_CLI_SEARCH, hits=1)
        self.assertEqual(len(self.rows()), 1)

        with mock.patch("amem.cli.search_memory", return_value={
            "memory_repo": str(self.repo), "scope": "all", "count": 2, "entries": [],
        }):
            self.run_cli_json("search", "not-recorded", "--no-history")

        with mock.patch("amem.knowledge.answer", return_value={"answer": "ok", "evidence": []}):
            self.run_cli_json("ask", "not-recorded", "--no-llm", "--no-history")

        output = io.StringIO()
        with mock.patch("amem.chat.answer", return_value={"answer": "ok", "evidence": [{}]}):
            chat.converse(
                repo=self.repo, project="", limit=5,
                stream=io.StringIO("not-recorded\n"), output=output,
                json_output=True, record_history=False,
            )

        with mock.patch.dict(os.environ, {"AMEM_NO_SEARCH_HISTORY": "yes"}), \
                mock.patch("amem.mcp_server.search_memory", return_value={"count": 1, "entries": []}):
            mcp_server.call_tool("memory_search", {"query": "not-recorded"}, self.repo)

        self.assertEqual(self.rows(), [
            (datetime.now().astimezone().date().isoformat(), "cli.search", 1),
        ])

    def test_metrics_storage_failure_never_changes_query_results(self) -> None:
        with mock.patch("amem.usage_metrics._history_db", side_effect=OSError("locked")):
            with mock.patch("amem.knowledge.answer", return_value={
                "answer": "仍然回答", "evidence": [{"id": 1}],
            }):
                result = self.run_cli_json("ask", "问题", "--no-llm")
            self.assertEqual(result["answer"], "仍然回答")

            with mock.patch("amem.mcp_server.search_memory", return_value={
                "count": 1, "entries": [],
            }):
                payload, is_error = mcp_server.call_tool("memory_search", {"query": "问题"}, self.repo)
            self.assertFalse(is_error)
            self.assertEqual(payload["count"], 1)

            output = io.StringIO()
            with mock.patch("amem.chat.answer", return_value={
                "answer": "仍然回答", "evidence": [],
            }):
                chat.converse(
                    repo=self.repo, project="", limit=5,
                    stream=io.StringIO("问题\n"), output=output, json_output=True,
                )
            self.assertEqual(json.loads(output.getvalue())["answer"], "仍然回答")
        # CLI 的旧 query_history 可以正常写入；失败的只是新用量表。
        self.assertIsNone(usage_metrics.usage(self.repo))

    def test_old_rows_are_excluded_and_empty_vault_status_shape_is_unchanged(self) -> None:
        usage_metrics.record(self.repo, entrypoint=usage_metrics.ENTRY_CHAT, hits=5)
        old_day = (datetime.now().astimezone().date() - timedelta(days=8)).isoformat()
        with _history_db(self.repo, write=True) as db:
            db.execute("UPDATE usage_metrics SET recorded_day=?, recorded_at=?", (old_day, old_day + "T00:00:00+00:00"))

        report = usage_metrics.usage(self.repo)
        assert report is not None
        self.assertEqual(report["total_calls"], 0)
        self.assertEqual(report["total_hits"], 0)
        self.assertEqual(len(report["daily"]), 7)

        empty_repo = self.root / "empty-vault"
        empty_repo.mkdir()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(cli.main(["status", "--memory-repo", str(empty_repo), "--json"]), 0)
        status = json.loads(output.getvalue())
        self.assertEqual(status["cli_usage_7d"], {"queries": 0, "with_hits": 0})
        self.assertNotIn("search_usage_7d", status)
        self.assertFalse((empty_repo / ".amem").exists())

    def test_mcp_info_reports_stamped_version_and_commit_without_paths(self) -> None:
        commit = "0123456789abcdef0123456789abcdef01234567"
        with mock.patch.dict(os.environ, {"AMEM_BUILD_COMMIT": commit}):
            payload, is_error = mcp_server.call_tool("amem_info", {}, self.repo)
            alias, alias_error = mcp_server.call_tool("server_info", {}, self.repo)
            initialized = mcp_server.handle_message(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize"}, self.repo,
            )
        self.assertFalse(is_error)
        self.assertFalse(alias_error)
        self.assertEqual(payload, {
            "name": "amem", "version": __version__, "build_commit": commit,
        })
        self.assertEqual(alias, payload)
        assert initialized is not None
        self.assertEqual(initialized["result"]["serverInfo"]["buildCommit"], commit)
        encoded = json.dumps({"payload": payload, "initialize": initialized}, ensure_ascii=False)
        self.assertNotIn(str(self.repo), encoded)
        self.assertNotIn(str(self.home), encoded)


if __name__ == "__main__":
    unittest.main()
