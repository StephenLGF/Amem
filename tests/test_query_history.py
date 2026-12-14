"""Exercise history via the real CLI, isolated from the installed Vault and model."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from amem import query_history


ROOT = Path(__file__).resolve().parents[1]


class QueryHistoryCLITest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="amem-history-cli-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.vault = self.root / "vault"
        self.vault.mkdir()
        (self.vault / "MEMORY.md").write_text("- demo 蓝莓发布：这一行正文不能存入历史。\n", encoding="utf-8")
        self.state = self.home / ".amem-query-history"
        self.db = self.state / (hashlib.sha256(os.fsencode(self.vault)).hexdigest() + ".sqlite3")
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("AMEM_", "TB_MEMORY_")) and key != "MOARK_API_KEY"}
        self.env.update(HOME=str(self.home), PYTHON=sys.executable, PYTHONDONTWRITEBYTECODE="1")

    def cli(self, *args, repo=None, env=None):
        completed = subprocess.run(
            [str(ROOT / "bin" / "amem"), *args, "--memory-repo", str(repo or self.vault), "--json"],
            env={**self.env, **(env or {})}, cwd=ROOT, text=True, capture_output=True, timeout=20,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        return json.loads(completed.stdout)

    def test_cli_roundtrip_filter_no_self_logging_and_private_local_permissions(self):
        self.assertEqual(self.cli("search", "history"), {"count": 0, "entries": [], "available": True})
        self.assertFalse(self.state.exists())
        search = self.cli("search", "蓝莓发布", "--scope", "memory", "--workspace", "demo")
        self.assertGreater(search["count"], 0)
        ask = self.cli("ask", "找不到的术语xqz", "--project", "other", "--no-llm")
        self.assertEqual(len(ask["evidence"]), 0)
        selected = self.cli("search", "history", "--project", "demo")
        self.assertEqual(selected["count"], 1)
        self.assertEqual(selected["entries"][0]["query"], "蓝莓发布")
        self.assertEqual(selected["entries"][0]["scope"], "memory")
        self.assertEqual(selected["entries"][0]["hits"], search["count"])
        listed = self.cli("search", "history", "--limit", "2")
        self.assertEqual([row["command"] for row in listed["entries"]], ["ask", "search"])
        self.assertTrue(listed["entries"][0]["date"])
        self.assertNotIn("这一行正文", json.dumps(listed, ensure_ascii=False))
        self.assertNotIn(str(self.vault), json.dumps(listed, ensure_ascii=False))
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.db.stat().st_mode), 0o600)
        self.assertFalse((self.vault / ".amem").exists())
        other = self.root / "other-vault"
        other.mkdir()
        self.assertEqual(self.cli("search", "history", repo=other)["count"], 0)
        self.assertEqual(self.cli("search", "history")["count"], 2)
        self.assertEqual(self.cli("search", "找不到的术语xqz", "--no-history")["count"], 0)

    def test_no_history_and_literal_history_keyword(self):
        self.cli("search", "private-flag", "--no-history")
        self.cli("ask", "private-env", "--no-llm", env={"AMEM_NO_SEARCH_HISTORY": "1"})
        self.cli("search", "private-env-search", env={"AMEM_NO_SEARCH_HISTORY": "yes"})
        self.cli("ask", "private-ask-flag", "--no-llm", "--no-history")
        self.assertFalse(self.state.exists())
        completed = subprocess.run(
            [str(ROOT / "bin" / "amem"), "search", "--memory-repo", str(self.vault),
             "--json", "--", "history"], env=self.env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout)["scope"], "all")
        self.assertEqual(self.cli("search", "history")["entries"][0]["query"], "history")

    def test_quoted_credential_paths_and_long_query_are_redacted(self):
        self.cli("search", '排查 "api_key": "unit-private-key 空格" 失败')
        self.cli("search", "找 https://user:demo-password@example.invalid/private")
        self.cli("search", "打开 /Users/demo/Secret Folder/config.md")
        self.cli("search", "字" * 500)
        self.cli("search", "排查数据库密码：中文凭据不能被记录")
        entries = self.cli("search", "history")["entries"]
        serialized = json.dumps(entries, ensure_ascii=False)
        for forbidden in ("unit-private-key", "demo-password", "example.invalid", "Secret Folder", "中文凭据不能被记录"):
            self.assertNotIn(forbidden, serialized)
        self.assertEqual(entries[-1]["query"], "排查 [REDACTED] 失败")
        self.assertEqual(len(entries[1]["query"]), query_history._MAX_QUERY)
        self.assertNotIn(b"unit-private-key", self.db.read_bytes())

    def test_unsafe_log_is_not_followed_and_does_not_break_search(self):
        self.state.mkdir(mode=0o700)
        sentinel = self.root / "external"
        sentinel.write_bytes(b"test-only sentinel")
        self.db.symlink_to(sentinel)
        self.assertGreater(self.cli("search", "蓝莓发布")["count"], 0)
        self.assertFalse(self.cli("search", "history")["available"])
        self.assertEqual(sentinel.read_bytes(), b"test-only sentinel")
        self.db.unlink()
        self.db.write_bytes(b"malformed SQLite")
        self.db.chmod(0o600)
        self.assertGreater(self.cli("search", "蓝莓发布")["count"], 0)
        self.assertFalse(self.cli("search", "history")["available"])
        self.assertEqual(self.db.read_bytes(), b"malformed SQLite")
        self.db.unlink()
        self.state.rmdir()
        self.state.symlink_to(self.vault, target_is_directory=True)
        self.assertGreater(self.cli("search", "蓝莓发布")["count"], 0)
        self.assertFalse(self.cli("search", "history")["available"])
        self.assertEqual(list(self.vault.iterdir()), [self.vault / "MEMORY.md"])

    def test_parallel_cli_and_retention(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda number: self.cli("search", f"并发查询-{number}"), range(12)))
        all_rows = self.cli("search", "history")
        self.assertEqual({row["query"] for row in all_rows["entries"]},
                         {f"并发查询-{number}" for number in range(12)})
        with sqlite3.connect(self.db) as db:
            db.execute("INSERT INTO query_history(recorded_at,command,query,project,scope,hits)"
                       " SELECT recorded_at,command,query,project,scope,hits FROM query_history")
            for _ in range(5):
                db.execute("INSERT INTO query_history(recorded_at,command,query,project,scope,hits)"
                           " SELECT recorded_at,command,query,project,scope,hits FROM query_history")
        self.cli("search", "新的查询")
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM query_history").fetchone()[0], 500)
        self.assertEqual(self.cli("search", "history", "--limit", "1")["entries"][0]["query"], "新的查询")


if __name__ == "__main__":
    unittest.main()
