from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from amem.knowledge import _daily_question_date, answer


class DailyIntentTest(unittest.TestCase):
    def test_exact_daily_aliases_across_month_boundary(self):
        clock = Mock()
        clock.now.return_value.astimezone.return_value.date.return_value = date(2026, 1, 1)
        with patch("amem.knowledge.datetime", clock):
            for query, day in (
                ("今日日报", date(2026, 1, 1)),
                ("我是问我今日日报", date(2026, 1, 1)),
                ("2026年12月14日的日报", date(2026, 12, 14)),
                ("2024年2月29日的日报", date(2024, 2, 29)),
                ("2026年2月29日的日报", None),
                ("2026年13月1日的日报", None),
                ("2026年12月14日的日报导出故障", None),
                ("今天的日报？", date(2026, 1, 1)),
                ("昨天的工作日报", date(2025, 12, 31)),
                ("Yesterday", date(2025, 12, 31)),
                ("yesterday's daily report", date(2025, 12, 31)),
                ("2024-02-29 的日报", date(2024, 2, 29)),
                ("2026-02-29 的日报", None),
                ("今天的", None),
                ("查一下今天的日报导出故障", None),
                ("yesterday deployment failed", None),
                ("2026-01-01 至 2026-01-03", None),
            ):
                with self.subTest(query=query):
                    self.assertEqual(_daily_question_date(query), day)

    def test_explicit_date_read_never_calls_model_or_uses_neighbor_day(self):
        with TemporaryDirectory() as directory:
            repo = Path(directory)
            daily = repo / "daily"
            daily.mkdir()
            (daily / "2026-01-01.md").write_text("## 今日进展与里程碑\n- 目标日：完成烟雾测试\n", encoding="utf-8")
            (daily / "2026-01-02.md").write_text("## 今日进展与里程碑\n- 相邻日：其他事项\n", encoding="utf-8")
            with patch("amem.knowledge.model_configured", side_effect=AssertionError("unexpected model")):
                result = answer("2026年1月1日的日报", repo=repo, use_model=True, prefer_local_daily=True)
            self.assertEqual(result["date"], "2026-01-01")
            self.assertEqual({row["source"] for row in result["evidence"]}, {"daily/2026-01-01.md"})
            self.assertIn("完成烟雾测试", result["evidence"][0]["text"])
            self.assertFalse(result["acquisition"]["attempted"])
