import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from amem import knowledge, pipeline_log
from amem.llm import ModelError


class ExtractionResponseTest(unittest.TestCase):
    text = "测试项目的导入功能按订单号去重。"
    good = {"summary": text, "evidence": text, "keywords": ["订单号"]}

    def test_bad_items_do_not_discard_siblings(self):
        complete = Mock(return_value={"facts": [
            None, {}, dict(self.good, evidence=None), dict(self.good, evidence="无依据"),
            dict(self.good, keywords=[]), dict(self.good, keywords="订单号")
        ]})
        rows = knowledge._extract(self.text, completion=complete)
        self.assertEqual([r["summary"] for r in rows], [self.text])
        self.assertEqual(rows[0]["keywords"], "订单号")
        self.assertEqual([f["reason"] for f in rows.failures], [
            "invalid_fact", "invalid_summary", "invalid_evidence", "quote_not_found", "invalid_keywords"])
        complete.assert_called_once()

    def test_retry_only_invalid_chunk_and_revalidate(self):
        for invalid in ({}, {"facts": None}, {"facts": "[]"}, {"facts": [self.good]*31},
                        ModelError("模型响应必须是 JSON 对象"), ModelError("JSONDecodeError")):
            complete = Mock(side_effect=[invalid, {"facts": [self.good]}])
            rows = knowledge._extract(self.text, completion=complete)
            self.assertEqual(len(rows), 1)
            self.assertEqual(complete.call_count, 2)
            self.assertIn("上次响应未通过校验", complete.call_args.args[0])

    def test_invalid_then_empty_not_success(self):
        rows = knowledge._extract(self.text, completion=Mock(side_effect=[{}, {"facts": []}]))
        self.assertEqual(rows, [])
        self.assertEqual(rows.failures, [{"reason": "invalid_facts_array"}])

    def test_no_retries_on_empty_or_transport(self):
        complete = Mock(return_value={"facts": []})
        rows = knowledge._extract(self.text, completion=complete)
        self.assertFalse(rows or rows.failures)
        complete.assert_called_once()
        complete = Mock(side_effect=ModelError("timeout"))
        with self.assertRaises(ModelError):
            knowledge._extract(self.text, completion=complete)
        complete.assert_called_once()

    def test_empty_suggestion_prompt_is_not_knowledge(self):
        prompt = ('Your job is to predict what this user specifically needs to get done.\n'
                  'Recent Codex tasks in this project:\n## 助手\n{"suggestions": []}')
        self.assertEqual(knowledge._extract_chunk(prompt, None), ([], []))
        complete = Mock(return_value={"facts": [self.good]})
        rows = knowledge._extract(prompt + "\n" + self.text, completion=complete)
        self.assertEqual(len(rows), 1)

    def test_reasons_are_whitelisted_and_aggregated(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            reasons = pipeline_log.distill_reasons(ModelError("timeout secret"), [
                {"reason": "quote_not_found"}, {"reason": "untrusted"}])
            pipeline_log.record_event(repo, "distill", outcome="error", reasons=reasons + ["private"])
            raw = (repo / ".amem/distill-observations.jsonl").read_text()
            self.assertEqual(json.loads(raw)["reasons"], ["other", "quote_not_found", "timeout"])
            report = next(iter(pipeline_log.pipeline_report(repo)["observations"].values()))
            self.assertEqual(report["distill_reasons"], {"other": 1, "quote_not_found": 1, "timeout": 1})
