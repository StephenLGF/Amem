import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from amem.cli import _ask_uses_model
from amem.knowledge import _daily_question_date, answer


class DateQuestionTest(unittest.TestCase):
    def test_pronoun_first_forms_are_dated(self):
        with patch("amem.knowledge.datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 14, 12)
            cases = {
                "今天做了什么": "2026-12-14",
                "我今天做了什么": "2026-12-14",
                "请问我今天做了什么？": "2026-12-14",
                "昨天我都做了哪些事": "2026-12-13",
                "2026-12-14 做了什么": "2026-12-14",
            }
            for text, expected in cases.items():
                got = _daily_question_date(text)
                self.assertEqual(got.isoformat() if got else None, expected, text)

    def test_non_question_stays_undated(self):
        self.assertIsNone(_daily_question_date("写入锁是怎么实现的"))


class AskModelDefaultTest(unittest.TestCase):
    def test_default_uses_model_when_configured(self):
        with patch("amem.knowledge.model_configured", return_value=True):
            self.assertTrue(_ask_uses_model(False, False))
        with patch("amem.knowledge.model_configured", return_value=False):
            self.assertFalse(_ask_uses_model(False, False))

    def test_flags_win_over_configuration(self):
        self.assertTrue(_ask_uses_model(True, False))
        self.assertFalse(_ask_uses_model(False, True))


class LocalAnswerContractTest(unittest.TestCase):
    def test_local_mode_states_there_is_no_conclusion(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            result = answer("完全不存在的检索词 zzzqqq", repo=repo, use_model=False)
            self.assertEqual(result["mode"], "fallback")
            self.assertTrue(result["evidence_only"])
            self.assertEqual(result["evidence"], [])
            self.assertIn("未找到", result["answer"])

    def test_local_mode_marks_evidence_as_unanswered(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "daily").mkdir()
            (repo / "daily" / "2026-12-14.md").write_text(
                "## 今日进展与里程碑\n"
                "- [x] **[[projects/agent-memory]]** · ask 默认行为调整 — 完成本地回退契约 `[dsh · 18:40; key:ask-default]`\n",
                encoding="utf-8",
            )
            with patch("amem.knowledge.datetime") as clock:
                clock.now.return_value = datetime(2026, 12, 14, 12)
                result = answer("我今天做了什么", repo=repo, use_model=False)
            self.assertEqual(result.get("date"), "2026-12-14")
            self.assertIn("ask 默认行为调整", result.get("answer") or "")


if __name__ == "__main__":
    unittest.main()
