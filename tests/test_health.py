import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from amem.health import read_status


class HealthStatusTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.home = Path(self.temporary.name)
        self.vault = self.home / "vault"
        self.vault.mkdir()
        self.cache = self.home / "Library" / "Application Support" / "amem"
        self.cache.mkdir(parents=True)
        self.home_patch = mock.patch("amem.health.Path.home", return_value=self.home)
        self.home_patch.start()

    def tearDown(self):
        self.home_patch.stop()
        self.temporary.cleanup()

    def write_states(self):
        (self.cache / "archive-sync.json").write_text(json.dumps({
            "last_success": "2026-12-12T01:14:27+08:00",
            "cleanup_backend": "tb",
            "credential": "archive-secret",
        }), encoding="utf-8")
        (self.cache / "knowledge-maintenance.json").write_text(json.dumps({
            "daily_since": "2026-12-12",
            "distill_backend": "model",
            "daily_pending": 99,
            "historical_pending": 88,
            "errors": [{"error": "raw failure must not be exposed"}],
            "credential": "maintenance-secret",
        }), encoding="utf-8")

    def test_missing_state_and_index_are_null_without_initializing(self):
        self.assertEqual(read_status(self.vault), {
            "archive": {"last_success": None, "cleanup_backend": None},
            "extraction": {
                "distill_backend": None,
                "daily_pending": None,
                "historical_pending": None,
                "error_count": None,
            },
        })
        self.assertFalse((self.vault / ".amem").exists())

    def test_live_counts_and_public_fields_only(self):
        self.write_states()
        (self.vault / ".amem").mkdir()
        with sqlite3.connect(self.vault / ".amem" / "knowledge.sqlite3") as connection:
            connection.execute("CREATE TABLE source (source_day TEXT, state TEXT)")
            connection.executemany("INSERT INTO source VALUES (?, ?)", [
                ("2026-12-12", "pending"),
                ("2026-12-13", "pending"),
                ("2026-12-11", "pending"),
                ("2026-12-12", "extracted"),
            ])
        result = read_status(self.vault)
        self.assertEqual(result, {
            "archive": {
                "last_success": "2026-12-12T01:14:27+08:00",
                "cleanup_backend": "tb",
            },
            "extraction": {
                "distill_backend": "model",
                "daily_pending": 2,
                "historical_pending": 1,
                "error_count": 1,
            },
        })
        rendered = str(result)
        self.assertNotIn("secret", rendered)
        self.assertNotIn("raw failure", rendered)

    def test_old_index_does_not_fall_back_to_stale_counts(self):
        self.write_states()
        (self.vault / ".amem").mkdir()
        with sqlite3.connect(self.vault / ".amem" / "knowledge.sqlite3") as connection:
            connection.execute("CREATE TABLE source (state TEXT)")
        result = read_status(self.vault)
        self.assertIsNone(result["extraction"]["daily_pending"])
        self.assertIsNone(result["extraction"]["historical_pending"])

    def test_cli_text_and_help_are_readable(self):
        env = dict(os.environ, HOME=str(self.home))
        text = subprocess.check_output([
            sys.executable, "-B", "-m", "amem", "status",
            "--memory-repo", str(self.vault),
        ], env=env, text=True)
        self.assertIn("归档同步", text)
        self.assertIn("每日待提炼：null", text)
        help_text = subprocess.check_output([
            sys.executable, "-B", "-m", "amem", "status", "--help",
        ], env=env, text=True)
        self.assertIn("--memory-repo", help_text)
        self.assertIn("不初始化数据库", help_text)
        self.assertFalse((self.vault / ".amem").exists())


if __name__ == "__main__":
    unittest.main()
