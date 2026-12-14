import hashlib
import io
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from amem import cli, knowledge
from amem.source_integrity import unresolved_sources


class GuardAndNoiseTest(unittest.TestCase):
    def test_unmerged_source_is_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "knowledge.py").write_text("<<<<<<< HEAD\nconflicted\n=======\nother\n>>>>>>> theirs\n")
            self.assertEqual(unresolved_sources(p), ["knowledge.py"])
        with patch("amem.source_integrity.assert_clean_code", side_effect=RuntimeError("未解决的 Git 合并冲突")):
            with redirect_stderr(io.StringIO()) as err:
                self.assertEqual(cli.main(["ask", "测试", "--no-llm"]), 1)
                self.assertIn("未解决的 Git 合并冲突", err.getvalue())

    def test_empty_summary_does_not_create_overwrite_or_delete(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d)
            path = "history/demo.md"
            db = sqlite3.connect(":memory:")
            self.addCleanup(db.close)
            db.row_factory = sqlite3.Row
            db.execute("CREATE TABLE fact(id int, path text, summary text, keywords text,evidence text)")
            knowledge._render_facts(db, repo, path)
            self.assertFalse((repo / "knowledge").exists())
            db.execute("INSERT INTO fact VALUES(1,?,?,?,?)", (path, "已有结论", "测试", "现有证据"))
            knowledge._render_facts(db, repo, path)
            written = next((repo / "knowledge/extracted").glob("*.md"))
            before = written.read_bytes()
            db.execute("DELETE FROM fact")
            knowledge._render_facts(db, repo, path)
            self.assertEqual(written.read_bytes(), before)

    def test_one_off_task_requirements_may_return_no_fact(self):
        def complete(instruction, payload):
            self.assertIn("仅适用于当前任务", instruction)
            self.assertIn("可跨任务复用", instruction)
            return {"facts": []}
        facts, errors = knowledge._extract_chunk("仅此次任务要求使用三列汇报。", complete)
        self.assertEqual((facts, errors), ([], []))
