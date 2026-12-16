"""Offline cross-platform tests for the native launcher and Windows storage."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from amem import local_es, query_history, setup
from amem.redact import stored_amem_llm_key

BIN = Path(__file__).resolve().parents[1] / "bin"


class NativeTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="amem 中文 ")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.repo = self.root / "知识 库"
        env = dict(HOME=str(self.root), USERPROFILE=str(self.root), LOCALAPPDATA=str(self.root),
                   AMEM_REPO=str(self.repo), AMEM_PYTHON=sys.executable, AMEM_NO_SEARCH_HISTORY="")
        context = patch.dict(os.environ, env)
        context.start()
        self.addCleanup(context.stop)

    def cli(self, *args, data=""):
        command = [sys.executable, "-I", "-X", "utf8", str(BIN / "amem_windows.py")]
        proc = subprocess.run(command + list(args), cwd=self.root, input=data,
                              capture_output=True, encoding="utf-8", timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def test_native_io(self):
        self.assertIn("amem", self.cli("--version"))
        source = self.root / "测试 笔记.md"
        source.write_text("# 本机测试\n\n原生检索。\n", encoding="utf-8")
        item = json.loads(self.cli("ingest", str(source), "--project", "demo",
                                   "--agent", "codex", "--json"))
        self.assertEqual(item["state"], "pending")
        self.assertIn("原生检索", Path(item["path"]).read_text(encoding="utf-8"))
        log = self.repo / ".amem" / "ingest-observations.jsonl"
        self.assertEqual(json.loads(log.read_bytes())["agent"], "codex")
        self.cli("distill", "list", "--pending", "--project", "demo")
        self.cli("search", "测试", "--scope", "memory", "--json")
        self.cli("status")
        message = dict(jsonrpc="2.0", id=1, method="tools/list", params={})
        tools = json.loads(self.cli("mcp", data=json.dumps(message) + "\n"))["result"]["tools"]
        self.assertIn("memory_search", {tool["name"] for tool in tools})

    def test_lock_and_daily(self):
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.cli("lock", "install", "--memory-repo", str(self.repo))
        try:
            for title in ("开始", "完成"):
                self.cli("daily", "log", "--agent", "codex", "--project", "demo",
                         "--key", "native-demo", "--title", title, "--summary", "中文摘要",
                         "--status", "done", "--memory-repo", str(self.repo))
            self.cli("lock", "check", "--memory-repo", str(self.repo))
            daily = next((self.repo / "daily").glob("*.md"))
            self.assertIn("完成", daily.read_text(encoding="utf-8"))
            subprocess.run(["git", "-C", str(self.repo), "add", "daily"], check=True)
            self.cli("lock", "verify-staged", "--memory-repo", str(self.repo))
            env = dict(os.environ, AMEM_BIN=(BIN / "amem").as_posix(),
                       AMEM_PYTHON=Path(sys.executable).as_posix())
            subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=Test",
                            "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false",
                            "commit", "-qm", "check staged content"], env=env, check=True)
        finally:
            self.cli("lock", "unlock", "--memory-repo", str(self.repo))

    def test_scheduled_modules(self):
        from amem import autosync, maintenance
        from amem.paths import state_dir
        self.assertTrue(callable(autosync.main) and callable(maintenance.main))
        if os.name == "nt":
            self.assertEqual(state_dir(), self.root / "amem")

    def test_private_storage(self):
        profile = self.root / ".config/amem/llm.json"
        config = {"api_key": "private-fixture-key"}
        setup._write_config(profile, None, config)
        self.assertEqual(stored_amem_llm_key(), config["api_key"])
        version, original = setup._load_owned_regular(profile)
        self.assertEqual(original, config)
        setup._write_config(profile, version, {"model": "本机"})
        self.assertEqual(stored_amem_llm_key(), "")
        es = {"url": local_es._ALLOWED_URL, "api_key": "local-test"}
        setup._write_config(self.root / ".local/share/amem-es/client.json", None, es)
        self.assertEqual(local_es._credential(self.root), es)
        query_history.record(self.repo, command="search", query="文本", hits=2)
        history = query_history.list_history(self.repo)
        self.assertEqual(history["entries"][0]["query"], "文本")
        os.link(profile, self.root / "duplicate")
        with self.assertRaises((ValueError, OSError)):
            setup._load_owned_regular(profile)

    @unittest.skipUnless(os.name == "nt", "Windows DACL")
    def test_unsafe_acl_rejected(self):
        from amem.win_private import check, ensure_dir
        path = self.root / "private"
        ensure_dir(path)
        subprocess.run(["icacls", str(path), "/grant", "*S-1-1-0:(R)"], check=True)
        with self.assertRaises(PermissionError):
            check(path, directory=True)
