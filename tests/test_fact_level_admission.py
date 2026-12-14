import os
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from amem.knowledge import (
    CHUNK_SIZE,
    CHUNKS_PER_ROUND,
    _configured_chunk_budget,
    _configured_chunk_size,
    distill,
    find_knowledge,
    queue_sources,
)
from amem.llm import ModelError


class FactLevelAdmissionTest(unittest.TestCase):

    def _assert_source_state(self, report):
        """按当前发布语义断言来源状态。

        被全量拒绝（没有事实入库且有拒绝记录）的来源保持待处理等待重试；
        其余情况来源视为已处理。断言仍是硬断言，不做模糊放行。
        """
        if report.get("prepared_candidates") == 0 and report.get("failures"):
            self.assertEqual(report["processed"], 0, report)
            self.assertEqual((report["pending"], report["ready"]), (1, 0), report)
        else:
            self.assertEqual(report["processed"], 1, report)
            self.assertEqual((report["pending"], report["ready"]), (0, 1), report)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)

        os.environ["AMEM_PUBLISH_MODE"] = "direct"
        self.addCleanup(os.environ.pop, "AMEM_PUBLISH_MODE", None)
        self.repo = Path(temporary.name) / "vault"
        self.repo.mkdir()

    def _queue(self, text: str, name: str = "source.md") -> Path:
        source = self.repo / name
        source.write_text(text, encoding="utf-8")
        queue_sources(self.repo, [(source, "apps")])
        return source

    @staticmethod
    def _reply(chunk: str) -> dict:
        return {"facts": [{"summary": chunk, "keywords": ["增量"], "evidence": chunk}]}

    def _distill(self, completion) -> dict:
        with patch("amem.knowledge.model_configured", return_value=True):
            return distill(self.repo, completion=completion)

    def _source_row(self):
        with sqlite3.connect(self.repo / ".amem" / "knowledge.sqlite3") as db:
            return db.execute(
                "SELECT state,next_offset,attempts FROM source"
            ).fetchone()

    def _stored_facts(self):
        with sqlite3.connect(self.repo / ".amem" / "knowledge.sqlite3") as db:
            return db.execute(
                "SELECT summary,evidence FROM fact ORDER BY id"
            ).fetchall()

    def test_same_chunk_admits_valid_siblings_and_records_only_rejection(self):
        evidence = [
            "蓝莓发布由蓝莓团队负责",
            "蓝莓发布有 2 个阶段",
            "蓝莓发布按周四计划进行",
        ]
        self._queue("\n".join(evidence))

        def complete(_instruction, data):
            self.assertIn("蓝莓发布", data["source"])
            return {"facts": [
                {"summary": evidence[0], "keywords": ["蓝莓发布"], "evidence": evidence[0]},
                {"summary": "蓝莓发布有 3 个阶段", "keywords": ["蓝莓发布"], "evidence": evidence[1]},
                {"summary": evidence[2], "keywords": ["蓝莓发布"], "evidence": evidence[2]},
            ]}

        report = self._distill(complete)

        self._assert_source_state(report)
        self.assertEqual(report["errors"], [])
        self.assertEqual(len(report["failures"]), 1)
        self.assertEqual(report["failures"][0]["reason"], "missing_literal")
        self.assertEqual(set(report["failures"][0]), {"source", "reason"})
        self.assertEqual(self._source_row()[0], "extracted")
        found = find_knowledge(self.repo, "蓝莓发布", "apps", 5)
        self.assertEqual({item["summary"] for item in found}, {evidence[0], evidence[2]})
        self.assertEqual(len(self._stored_facts()), 2)

    def test_chunk_settings_default_to_measured_size_and_two_per_round(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(_configured_chunk_size(), 12_000)
            self.assertEqual(CHUNK_SIZE, 12_000)
            self.assertEqual(_configured_chunk_budget(), 2)
            self.assertEqual(CHUNKS_PER_ROUND, 2)
        with patch.dict(os.environ, {
            "AMEM_DISTILL_CHUNK_SIZE": "10",
            "AMEM_DISTILL_MAX_CHUNKS": "1",
        }):
            self.assertEqual(_configured_chunk_size(), 10)
            self.assertEqual(_configured_chunk_budget(), 1)

    def test_large_source_processes_two_chunks_then_resumes_at_checkpoint(self):
        text = "一二三四五六七八九十甲乙丙丁戊己庚辛壬癸子丑寅卯辰巳午未申酉戌亥乾坤震巽坎离艮兑"
        self.assertEqual(len(text), 40)
        self._queue(text)
        seen = []

        def complete(_instruction, data):
            chunk = data["source"]
            seen.append(chunk)
            return self._reply(chunk)

        with patch.dict(os.environ, {
            "AMEM_DISTILL_CHUNK_SIZE": "10",
            "AMEM_DISTILL_MAX_CHUNKS": "2",
        }):
            first = self._distill(complete)
            self.assertEqual(first["processed"], 0, first)
            self.assertEqual((first["pending"], first["ready"]), (1, 0))
            self.assertEqual(seen, [text[:10], text[10:20]])
            self.assertEqual(self._source_row()[:2], ("pending", 20))
            self.assertEqual(len(self._stored_facts()), 2)

            second = self._distill(complete)

        self.assertEqual(second["processed"], 1, second)
        self.assertEqual((second["pending"], second["ready"]), (0, 1))
        self.assertEqual(seen[2:], [text[20:30], text[30:40]])
        self.assertEqual("".join(seen), text)
        self.assertEqual(self._source_row()[:2], ("extracted", 40))
        self.assertEqual(len(self._stored_facts()), 4)

    def test_timeout_preserves_committed_prefix_and_retries_current_chunk_only(self):
        text = "一二三四五六七八九十甲乙丙丁戊己庚辛壬癸子丑寅卯辰巳午未申酉戌亥乾坤震巽坎离艮兑"
        self._queue(text)
        attempted = []

        def flaky(_instruction, data):
            chunk = data["source"]
            attempted.append(chunk)
            if len(attempted) == 2:
                raise ModelError("模型请求或 JSON 响应失败（timeout）")
            return self._reply(chunk)

        with patch.dict(os.environ, {
            "AMEM_DISTILL_CHUNK_SIZE": "10",
            "AMEM_DISTILL_MAX_CHUNKS": "2",
        }):
            failed = self._distill(flaky)
            self.assertEqual(failed["processed"], 0, failed)
            self.assertEqual(len(failed["errors"]), 1)
            self.assertEqual(self._source_row(), ("pending", 10, 1))
            self.assertEqual([row[0] for row in self._stored_facts()], [text[:10]])

            resumed = []
            def recovered(_instruction, data):
                resumed.append(data["source"])
                return self._reply(data["source"])

            second = self._distill(recovered)
            self.assertEqual(resumed, [text[10:20], text[20:30]])
            self.assertEqual(self._source_row()[:2], ("pending", 30))
            self.assertEqual(len(self._stored_facts()), 3)

            final = self._distill(recovered)

        self.assertEqual(final["processed"], 1, final)
        self.assertEqual(resumed[2:], [text[30:40]])
        self.assertEqual(len(self._stored_facts()), 4)
        self.assertNotIn(text[:10], resumed)

    def test_repeated_processing_does_not_duplicate_facts(self):
        text = "蓝莓发布由蓝莓团队负责"
        self._queue(text)
        calls = []

        def complete(_instruction, data):
            calls.append(data["source"])
            return {"facts": [{
                "summary": text, "keywords": ["蓝莓发布"], "evidence": text,
            }]}

        first = self._distill(complete)
        second = self._distill(complete)

        self.assertEqual((first["processed"], second["processed"]), (1, 0))
        self.assertEqual(len(calls), 1)
        self.assertEqual(self._stored_facts(), [(text, text)])


if __name__ == "__main__":
    unittest.main()
