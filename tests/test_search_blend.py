import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from amem.index_service import index_project
from amem.store import search_memory, _answer_hits, _blend_query


class BlendTests(unittest.TestCase):
    def test_pr_daily_beats_echo_and_prefix_collision(self):
        with tempfile.TemporaryDirectory() as root:
            day = Path(root) / "daily" / "2026-12-23.md"
            day.parent.mkdir()
            day.write_text("- alpha 安全 PR 60201\n- alpha PR 6020 已修复\n")
            echo = {"entry": "自考唯一未过题 alpha 安全 PR 6020", "quote": "PR 6020"}
            with patch("amem.index_service.search_ranked_index", return_value=[echo]), \
                 patch("amem.index_service.search_ranked_local", return_value=[]):
                rows = search_memory(memory_repo=root, query="alpha 安全 PR 6020", ranked=True)["entries"]
                self.assertEqual([r["entry"] for r in rows], ["- alpha PR 6020 已修复"])

    def test_question_and_measurement(self):
        self.assertFalse(_answer_hits([{"entry": "页面加载慢", "quote": "页面加载慢 为什么"}]))
        self.assertFalse(_blend_query("DSH 超过 500 秒"))
        self.assertTrue(_blend_query("issue #1234"))

    def test_natural_language(self):
        with tempfile.TemporaryDirectory() as root:
            day = Path(root) / "daily" / "2026-06-07.md"
            day.parent.mkdir()
            day.write_text("- 产品概览 的路由由插件注册\n")
            result = search_memory(memory_repo=root, query="产品概览页的路由和其他页面有明显差距 为什么")
            self.assertEqual(result["entries"][0]["kind"], "daily")

    def test_project_projection(self):
        for raw in ("", "ab123456", "h009", "h003-h005", "openclaw-couldn-t-finish-this-request"):
            self.assertEqual(index_project(raw), "unclassified")
        for raw in ("proxima", "feedback", "h038-service"):
            self.assertEqual(index_project(raw), raw)


class WindowTests(unittest.TestCase):
    def test_retry_not_double_counted(self):
        import json
        from datetime import datetime
        from amem.health import distill_window
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / ".amem" / "distill-observations.jsonl"
            path.parent.mkdir()
            path.write_text("broken\n" + "\n".join(json.dumps(dict(
                at=datetime.now().astimezone().isoformat(), source_id="one", outcome=state
            )) for state in ("error", "staged")))
            result = distill_window(Path(root))
            self.assertEqual(result["attempts"], {"error": 1, "staged": 1})
            self.assertEqual(result["latest_by_source"], {"staged": 1})
