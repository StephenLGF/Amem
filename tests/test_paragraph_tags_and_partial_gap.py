import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from amem import index_service, knowledge, store


class ParagraphTagsAndPartialGapTest(unittest.TestCase):

    def test_extract_accepts_up_to_32_rich_tags_and_uses_paragraph_prompt(self):
        text = "!6070 已合入，第一批 5 个安全 PR 全部清零。"
        tags = [f"tag{i}" for i in range(24)]
        complete = Mock(return_value={"facts": [{"summary": text, "evidence": text, "keywords": tags}]})
        rows = knowledge._extract(text, completion=complete)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows.failures, [])
        prompt = complete.call_args.args[0]
        self.assertIn("拆分为独立段落", prompt)
        self.assertIn("1 到 32", prompt)
        self.assertIn("黑名单降噪", prompt)

    def test_matches_field_supports_synonym_tags(self):
        doc = {
            "summary": "!6070 已合入",
            "quote": "刚检查了全部 OPEN PR（顺便 !6070 已合入，当前剩 8 个 OPEN PR）",
            "tags": ["pr", "合并", "已合入", "!6070", "proxima", "2026-12-23"],
        }
        exact, concepts, identifiers = store._formal_query("合并 pr")
        self.assertTrue(index_service._matches_field(doc, "keyword", exact, concepts, identifiers))

        exact2, concepts2, identifiers2 = store._formal_query("6070 合并")
        self.assertTrue(index_service._matches_field(doc, "keyword", exact2, concepts2, identifiers2))

        exact3, concepts3, identifiers3 = store._formal_query("9999 合并")
        self.assertFalse(index_service._matches_field(doc, "keyword", exact3, concepts3, identifiers3))

    def test_search_memory_includes_raw_sessions_inputs_excerpt(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            inputs = repo / "sessions" / "inputs"
            inputs.mkdir(parents=True)
            note = inputs / "turn1.md"
            note.write_text(
                "# antigravity-demo.md\n\n来源日期：2026-12-23\n\n## 助手\n`!6070` 已合入，当前剩 8 个 OPEN PR。\n",
                encoding="utf-8",
            )
            res = store.search_memory(query="6070 已合入", scope="sessions", memory_repo=repo)
            self.assertEqual(res["count"], 1)
            self.assertEqual(res["entries"][0]["source"], "sessions/inputs/turn1.md")
            self.assertIn("!6070", res["entries"][0]["entry"])

    def test_partial_grounded_answer_not_broken_into_knowledge_gap(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            daily = repo / "daily"
            daily.mkdir()
            (daily / "2026-12-23.md").write_text(
                "# 2026-12-23\n\n## 今日进展与里程碑\n- !6070 已合入。\n",
                encoding="utf-8",
            )
            calls = [
                {"actions": [{"tool": "daily", "date": "2026-12-23"}]},
                {
                    "answer": "今天已确认合入 1 个 PR（!6070）。漏洞修复总数无法从现有证据确认，缺少完整去重清单。",
                    "citations": [1],
                },
            ]
            with patch.object(knowledge, "model_configured", return_value=True), \
                    patch.object(knowledge, "complete_json", side_effect=calls):
                result = knowledge.answer("今天修了多少漏洞，合并了多少pr", repo=repo)
            self.assertEqual(result["mode"], "llm")
            self.assertIn("!6070", result["answer"])
            self.assertEqual(result["citations"], [1])
            self.assertNotIn("knowledge_gap", result)
            self.assertEqual(result["errors"], [])

    def test_pure_insufficiency_still_triggers_knowledge_gap(self):
        self.assertTrue(knowledge._is_pure_insufficiency("现有资料不足，需要发布窗口原文。"))
        self.assertFalse(
            knowledge._is_pure_insufficiency(
                "今天已确认合入 6 个 PR（!6060、!6067~!6071）。漏洞修复总数无法从现有证据确认。"
            )
        )


if __name__ == "__main__":
    unittest.main()
