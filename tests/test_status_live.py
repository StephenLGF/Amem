"""amem status：真实 maintenance summary + 只读实时队列（daily/historical/awaiting_exam）。

定时维护入口 run_scheduled 写出的摘要没有 daily_since，队列按路径划分：
daily=顶层 sessions/inputs/*.md（ingest 新资料），historical=其余归档 pending。
这些测试只用临时 HOME 与临时记忆库，绝不读写真实状态或数据库。
"""

import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from amem.cli import main


class StatusLiveTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.home = Path(self.temporary.name)
        self.repo = self.home / "vault"
        self.repo.mkdir()
        self.cache = self.home / "Library" / "Application Support" / "amem"
        self.cache.mkdir(parents=True)
        self.env_patch = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()
        self.temporary.cleanup()

    def run_status(self, *extra: str):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = main(["status", "--memory-repo", str(self.repo), *extra])
        self.assertEqual(code, 0)
        return stdout.getvalue()

    def run_json(self):
        return json.loads(self.run_status("--json"))

    def write_maintenance(self, payload):
        (self.cache / "knowledge-maintenance.json").write_text(
            json.dumps(payload), encoding="utf-8")

    def write_archive(self):
        (self.cache / "archive-sync.json").write_text(json.dumps({
            "last_success": "2026-12-22T01:14:27+08:00",
            "cleanup_backend": "tb",
            "credential": "archive-secret",
        }), encoding="utf-8")

    def create_source(self, rows):
        (self.repo / ".amem").mkdir()
        with sqlite3.connect(self.repo / ".amem" / "knowledge.sqlite3") as connection:
            connection.execute("CREATE TABLE source (path TEXT, state TEXT, source_day TEXT)")
            connection.executemany("INSERT INTO source VALUES (?, ?, ?)", rows)

    def test_real_summary_shape_and_live_queue_counts(self):
        # run_scheduled 的真实摘要：无 daily_since，daily_pending 只是运行时的旧快照。
        self.write_archive()
        self.write_maintenance({
            "scope": "ingest+history",
            "distill_backend": "tb",
            "daily_pending": 0,
            "historical_pending": 999,
            "completed_at": "2026-12-22T13:50:27+08:00",
            "errors": [],
            "credential": "maintenance-secret",
        })
        self.create_source([
            ("sessions/inputs/a.md", "pending", "2026-12-22"),
            ("sessions/inputs/b.md", "pending", "2026-12-22"),
            ("sessions/inputs/nested/c.md", "pending", "2026-12-22"),
            ("history/claude/2026-12-01.md", "pending", "2026-12-01"),
            ("tasks/demo/task.md", "pending", "2026-12-20"),
            ("sessions/inputs/d.md", "awaiting_exam", "2026-12-22"),
            ("history/codex/e.md", "awaiting_exam", "2026-12-19"),
            ("sessions/inputs/f.md", "extracted", "2026-12-22"),
            ("history/claude/g.md", "failed", "2026-12-18"),
            ("history/claude/h.md", "skipped", "2026-12-18"),
        ])
        raw = self.run_status("--json")
        result = json.loads(raw)
        self.assertEqual(result["archive"], {
            "last_success": "2026-12-22T01:14:27+08:00",
            "cleanup_backend": "tb",
        })
        self.assertEqual(result["extraction"], {
            "distill_backend": "tb",
            "scope": "ingest+history",
            "completed_at": "2026-12-22T13:50:27+08:00",
            # 实时队列覆盖摘要里的旧快照：ingest 只含顶层 inputs，嵌套归档进历史。
            "daily_pending": 2,
            "historical_pending": 3,
            "awaiting_exam": 2,
            "error_count": 0,
        })
        self.assertNotIn("secret", raw)

    def test_ingest_only_summary_read_without_index(self):
        self.write_maintenance({
            "scope": "ingest",
            "distill_backend": "model",
            "daily_pending": 4,
            "errors": [{"error": "one"}, {"error": "two"}],
        })
        result = self.run_json()
        self.assertEqual(result["extraction"], {
            "distill_backend": "model",
            "scope": "ingest",
            "completed_at": None,
            "daily_pending": None,
            "historical_pending": None,
            "awaiting_exam": None,
            "error_count": 2,
        })
        # 缺少索引时保持 null，且不初始化数据库。
        self.assertFalse((self.repo / ".amem").exists())

    def test_legacy_daily_since_summary_uses_live_path_queues(self):
        # 旧摘要带 daily_since 也兼容：队列按 ingest/归档路径划分，而非日期窗口。
        self.write_maintenance({
            "daily_since": "2026-12-13",
            "distill_backend": "tb",
            "errors": [],
        })
        self.create_source([
            ("sessions/inputs/old.md", "pending", "2020-01-01"),
            ("history/claude/new.md", "pending", "2026-12-22"),
            ("history/claude/old.md", "pending", "2026-12-11"),
            ("tasks/demo/t.md", "awaiting_exam", "2026-12-22"),
        ])
        extraction = self.run_json()["extraction"]
        self.assertEqual(extraction["daily_pending"], 1)
        self.assertEqual(extraction["historical_pending"], 2)
        self.assertEqual(extraction["awaiting_exam"], 1)
        self.assertEqual(extraction["distill_backend"], "tb")

    def test_missing_state_and_index_are_null_without_initializing(self):
        self.assertEqual(self.run_json(), {
            "cli_usage_7d": {"queries": 0, "with_hits": 0},
            "archive": {"last_success": None, "cleanup_backend": None},
            "extraction": {
                "distill_backend": None,
                "scope": None,
                "completed_at": None,
                "daily_pending": None,
                "historical_pending": None,
                "awaiting_exam": None,
                "error_count": None,
            },
        })
        self.assertFalse((self.repo / ".amem").exists())
        text = self.run_status()
        self.assertIn("归档同步：", text)
        self.assertIn("每日待提炼：null", text)
        self.assertIn("旧状态）：null", text)

    def test_old_index_without_path_column_yields_null_counts(self):
        self.write_maintenance({"scope": "ingest", "distill_backend": "tb", "errors": []})
        (self.repo / ".amem").mkdir()
        with sqlite3.connect(self.repo / ".amem" / "knowledge.sqlite3") as connection:
            connection.execute("CREATE TABLE source (state TEXT)")
        extraction = self.run_json()["extraction"]
        self.assertIsNone(extraction["daily_pending"])
        self.assertIsNone(extraction["historical_pending"])
        self.assertIsNone(extraction["awaiting_exam"])
        self.assertEqual(extraction["scope"], "ingest")

    def test_corrupt_index_yields_null_counts(self):
        self.write_maintenance({"scope": "ingest+history", "distill_backend": "tb", "errors": []})
        (self.repo / ".amem").mkdir()
        (self.repo / ".amem" / "knowledge.sqlite3").write_bytes(b"not a sqlite database")
        extraction = self.run_json()["extraction"]
        self.assertIsNone(extraction["daily_pending"])
        self.assertIsNone(extraction["historical_pending"])
        self.assertIsNone(extraction["awaiting_exam"])

    def test_corrupt_summary_json_treated_as_missing(self):
        (self.cache / "knowledge-maintenance.json").write_text("{not json", encoding="utf-8")
        self.create_source([("sessions/inputs/a.md", "pending", "2026-12-22")])
        extraction = self.run_json()["extraction"]
        self.assertIsNone(extraction["scope"])
        self.assertIsNone(extraction["distill_backend"])
        self.assertIsNone(extraction["error_count"])
        self.assertEqual(extraction["daily_pending"], 1)
        self.assertEqual(extraction["awaiting_exam"], 0)

    def test_text_output_distinguishes_ingest_and_archive(self):
        self.write_maintenance({
            "scope": "ingest+history",
            "distill_backend": "tb",
            "completed_at": "2026-12-22T13:50:27+08:00",
            "errors": [{"error": "raw failure must not be exposed"}],
        })
        self.create_source([
            ("sessions/inputs/a.md", "pending", "2026-12-22"),
            ("history/claude/b.md", "pending", "2026-12-01"),
            ("tasks/demo/c.md", "pending", "2026-12-20"),
            ("history/codex/d.md", "awaiting_exam", "2026-12-19"),
        ])
        text = self.run_status()
        self.assertIn("归档同步：", text)
        self.assertIn("维护范围：ingest+history", text)
        self.assertIn("最近完成：2026-12-22T13:50:27+08:00", text)
        self.assertIn("每日待提炼：1（ingest 新资料）", text)
        self.assertIn("历史待提炼：2（归档 history/tasks）", text)
        self.assertIn("旧状态）：1", text)
        self.assertIn("上次失败数：1", text)
        self.assertNotIn("raw failure", text)


if __name__ == "__main__":
    unittest.main()
