import json
import os
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from amem import knowledge
from amem.chat import converse
from amem.knowledge import (
    _has_direction_mismatch, answer, distill, find_knowledge, ingest_file,
    search_memory_with_source_weights, status,
)
from amem.llm import ModelError
from amem.mcp_server import handle_message


class StubModel(BaseHTTPRequestHandler):

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        system = request["messages"][0]["content"]
        if "可复用事实" in system:
            value = {"facts": [{"summary": "目录迁移使用已激活的空间", "keywords": ["目录迁移", "空间"],
                                "evidence": "目录迁移总是使用已激活的空间。"}]}
        elif not json.loads(request["messages"][1]["content"])["searches"]:
            value = {"actions": [{"tool": "search", "query": "目录迁移"}]}
        else:
            value = {"answer": "目录迁移使用已激活的空间。", "citations": [1]}
        output = json.dumps({"choices": [{"message": {"content": json.dumps(value, ensure_ascii=False)}}]}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(output)

    def log_message(self, *_args):
        pass


class KnowledgeTest(unittest.TestCase):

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
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)

        os.environ["AMEM_PUBLISH_MODE"] = "direct"
        self.addCleanup(os.environ.pop, "AMEM_PUBLISH_MODE", None)
        root = Path(tmp.name)
        self.repo = root / "vault"
        self.repo.mkdir()
        self.log = root / "sample.log"
        # 引文需包含查询词且与源文件逐字一致，正式检索会核验这两点
        self.log.write_text("目录迁移总是使用已激活的空间。\n", encoding="utf-8")

    def test_archive_then_distill_and_answer_through_mcp(self):
        self.assertEqual(ingest_file(self.log, "apps", self.repo)["state"], "pending")
        self.assertEqual(ingest_file(self.log, "apps", self.repo)["state"], "unchanged")
        # 状态字典现在还带 awaiting_exam（预备库来源数），只断言关心���两项
        current = status(self.repo)
        self.assertEqual({k: current[k] for k in ("pending", "ready")}, {"pending": 1, "ready": 0})
        with patch.dict(os.environ, {"AMEM_LLM_BASE_URL": "", "AMEM_LLM_MODEL": ""}):
            self.assertEqual(distill(self.repo)["mode"], "fallback")
            self.assertEqual(answer("迁移", repo=self.repo, use_model=False)["mode"], "fallback")

        server = ThreadingHTTPServer(("127.0.0.1", 0), StubModel)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/v1"
        with patch.dict(os.environ, {"AMEM_LLM_BASE_URL": url, "AMEM_LLM_MODEL": "fixture"}):
            result = distill(self.repo)
            self.assertEqual(result["processed"], 1, result)
            self.assertTrue(list((self.repo / "knowledge" / "extracted").glob("*.md")))
            for keywords in ("目录迁移", "空间"):
                found = find_knowledge(self.repo, keywords, "apps", 2)
                self.assertEqual(len(found), 1)
            reply = handle_message({"id": 1, "method": "tools/call", "params": {
                "name": "memory_query", "arguments": {"query": "迁移时用哪个空间？", "project": "apps", "use_model": True},
            }}, self.repo)
            result = json.loads(reply["result"]["content"][0]["text"])
            self.assertEqual(result["mode"], "llm", result)
            self.assertEqual(result["citations"], [1])
            self.assertIn("已激活的空间", result["answer"])

        self.log.write_text("新的输入需要提炼。\n", encoding="utf-8")
        ingest_file(self.log, "apps", self.repo)
        current = status(self.repo)
        self.assertEqual({k: current[k] for k in ("pending", "ready")}, {"pending": 1, "ready": 0})
        self.assertEqual(find_knowledge(self.repo, "目录迁移", "apps", 2), [])

    def test_chat_forwards_context_and_reset_clears_it(self):
        project = self.repo / "projects"
        project.mkdir()
        (project / "demo.md").write_text("# 蓝莓发布台\n\n- 蓝莓发布台由周五改到周四。\n", encoding="utf-8")
        prompts = []

        def complete(instruction, data):
            if not data["searches"]:
                prompts.append(data)
                return {"actions": [{"tool": "search", "query": "蓝莓发布台"}]}
            if len(data["searches"]) == 1:
                return {"actions": [{"tool": "read_note", "path": data["evidence"][0]["source"]}]}
            self.assertIn("由周五改到周四", data["evidence"][-1]["text"])
            return {"answer": "周四", "citations": [data["evidence"][-1]["id"]]}

        stream = StringIO("蓝莓发布台哪天同步？\n那改到什么时候？\n/reset\n重新查\n/exit\n")
        output = StringIO()
        with patch("amem.knowledge.model_configured", return_value=True), patch("amem.knowledge.complete_json", side_effect=complete):
            converse(repo=self.repo, project="demo", limit=5, stream=stream, output=output, json_output=True)
        self.assertEqual(len(output.getvalue().splitlines()), 3)
        self.assertEqual(prompts[0]["recent_turns"], [])
        self.assertEqual(prompts[1]["recent_turns"][0]["question"], "蓝莓发布台哪天同步？")
        self.assertEqual(prompts[2]["recent_turns"], [])

    def test_chat_model_selects_dated_daily_note_and_local_fallback(self):
        daily = self.repo / "daily"
        daily.mkdir()
        (daily / "2026-12-10.md").write_text(
            "## 今日进展与里程碑\n- 修复发布流程\n"
            "## 代码改动与提交统计\n- 1 commit，2 文件，+5 -2，SHA abc123\n"
            "## 交付物清单\n- [发布记录](https://example.org/report)\n"
            "## 会话正文时间线\n仅用于归档的原文\n",
            encoding="utf-8",
        )
        (daily / "2026-12-11.md").write_text("## 今日进展与里程碑\n- 今天的其他工作\n", encoding="utf-8")
        output = StringIO()

        def complete(_instruction, data):
            self.assertEqual(data["local_date"], "2026-12-11")
            if not data["searches"]:
                self.assertEqual(data["evidence"], [])
                return {"actions": [{"tool": "daily", "date": "2026-12-10"}]}
            return {"answer": "修复发布流程", "citations": [1]}

        with patch("amem.knowledge.datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 11, 12)
            with patch("amem.knowledge.model_configured", return_value=True), patch(
                "amem.knowledge.complete_json", side_effect=complete
            ) as calls:
                converse(repo=self.repo, project="", limit=8, stream=StringIO("昨天做了什么\n"),
                         output=output, json_output=True, prefer_local_daily=False)
            with patch("amem.knowledge.model_configured", return_value=True), patch(
                "amem.knowledge.complete_json", side_effect=ModelError("请求超时")
            ):
                fallback = answer("昨天我都做了哪些事？", repo=self.repo)
            missing = answer("前天做了什么？", repo=self.repo, use_model=False)
        result = json.loads(output.getvalue())
        self.assertEqual((result["mode"], result["date"]), ("llm", "2026-12-10"))
        self.assertEqual(calls.call_count, 2)
        self.assertEqual(fallback["errors"], ["模型检索第 1 轮 · 请求超时"])
        for actual in (result, fallback):
            self.assertEqual({item["source"] for item in actual["evidence"]}, {"daily/2026-12-10.md"})
            evidence = "\n".join(item["text"] for item in actual["evidence"])
            self.assertIn("SHA abc123", evidence)
            self.assertIn("https://example.org/report", evidence)
            self.assertNotIn("仅用于归档的原文", evidence)
        self.assertEqual(missing["answer"], "2026-12-09 的日报暂无可用记录。")

    def test_default_chat_summarizes_daily_and_mcp_stays_local(self):
        daily = self.repo / "daily"
        daily.mkdir()
        (daily / "2026-12-10.md").write_text(
            "## 今日进展与里程碑\n- [x] **[[projects/apps]]** · 完善发布流程 — 正常跳转返回 302。\n"
            "- [!] **[[projects/apps]]** · 待回归 — 测试环境未就绪。\n"
            "## 代码改动与提交统计\n- **[[projects/apps]]**：1 commits / 2 文件 / +5 -2\n"
            "  - commit SHA-123 发布流程 · 用户 — 2 文件 +5 -2\n"
            "## 交付物清单\n- **创建 · 文档** [发布记录](<https://example.org/report>) · [[history/test|会话证据]]\n"
            "- **引用 · PR** [470](<https://example.org/470>)\n"
            "## 会话正文时间线\n仅用于归档的原文\n",
            encoding="utf-8",
        )
        output = StringIO()
        with patch("amem.knowledge.model_configured") as configured:
            converse(repo=self.repo, project="", limit=8, stream=StringIO("2026-12-10 做了什么\n"), output=output)
            reply = handle_message({"id": 1, "method": "tools/call", "params": {
                "name": "memory_query", "arguments": {"query": "2026-12-10 做了什么"},
            }}, self.repo)
        configured.assert_not_called()
        result = json.loads(reply["result"]["content"][0]["text"])
        self.assertIn("https://example.org/report", result["answer"])
        self.assertIn("引用 PR 1 个", result["answer"])
        display = output.getvalue()
        for expected in ("工作摘要", "正常跳转返回 302", "阻塞", "2 文件 / +5 -2", "SHA-123", "文档 1 个"):
            self.assertIn(expected, display)
        for raw in ("找到以下资料", "## 今日进展与里程碑", "仅用于归档的原文", "会话证据"):
            self.assertNotIn(raw, display)

    def test_model_note_reader_stays_in_vault(self):
        outside = self.repo.parent / "outside.md"
        outside.write_text("outside evidence", encoding="utf-8")
        (self.repo / "shortcut.md").symlink_to(outside)

        def complete(_instruction, data):
            if not data["searches"]:
                return {"actions": [
                    {"tool": "read_note", "path": "../outside.md"},
                    {"tool": "read_note", "path": "shortcut.md"},
                ]}
            self.assertEqual(data["evidence"], [])
            return {"answer": "没找到", "citations": []}

        with patch("amem.knowledge.model_configured", return_value=True), patch(
            "amem.knowledge.complete_json", side_effect=complete
        ):
            result = answer("外部笔记", repo=self.repo)
        self.assertEqual(result["mode"], "fallback")
        self.assertEqual(result["evidence"], [])

    def test_source_weights_only_rerank_the_same_recall_set(self):
        sources = [
            "history/codex/a", "history/codex/b", "history/codex/c",
            "history/codex/d", "history/codex/raw-expected",
            "projects/demo.md", "tasks/tb-20261214-demo",
        ]
        entries = [
            {"kind": "history", "source": source, "entry": f"candidate-{index}"}
            for index, source in enumerate(sources, 1)
        ]
        response = {"memory_repo": str(self.repo), "count": len(entries), "entries": entries}
        with patch("amem.knowledge.search_memory", return_value=response) as backend:
            result = search_memory_with_source_weights(
                query="demo", workspace="demo", scope="all", limit=7, memory_repo=self.repo,
            )

        backend.assert_called_once_with(
            query="demo", workspace="demo", scope="all", limit=7, memory_repo=self.repo,
        )
        self.assertEqual(result["count"], len(entries))
        self.assertEqual({item["entry"] for item in result["entries"]},
                         {item["entry"] for item in entries})
        self.assertEqual([item["source"] for item in result["entries"]], [
            "history/codex/a", "history/codex/b", "history/codex/c", "history/codex/d",
            "projects/demo.md", "history/codex/raw-expected", "tasks/tb-20261214-demo",
        ])
        self.assertEqual([item["source"] for item in entries], sources)

    def test_low_weight_expected_sources_remain_in_results(self):
        entries = [
            {"kind": "memory", "source": "projects/demo.md", "entry": "curated"},
            {"kind": "daily", "source": "daily/2026-12-14.md", "entry": "daily"},
            {"kind": "history", "source": "history/codex/raw-expected", "entry": "history"},
            {"kind": "task", "source": "tasks/INDEX.md", "path": str(self.repo / "tasks/raw.md"),
             "entry": "task"},
        ]
        response = {"memory_repo": str(self.repo), "count": 4, "entries": entries}
        with patch("amem.knowledge.search_memory", return_value=response):
            result = search_memory_with_source_weights(
                query="demo", workspace="demo", scope="all", limit=4, memory_repo=self.repo,
            )

        sources = {item["source"] for item in result["entries"]}
        self.assertIn("history/codex/raw-expected", sources)
        self.assertIn("tasks/INDEX.md", sources)
        self.assertEqual(len(result["entries"]), 4)

    def test_existing_search_hint_is_reused_without_writing_new_hints(self):
        projects = self.repo / "projects"
        projects.mkdir()
        (projects / "demo.md").write_text("# 发布门户\n- 发布门户在周四同步。\n", encoding="utf-8")
        first_steps = []

        def complete(_instruction, data):
            if not data["searches"]:
                first_steps.append(data["retrieval_hints"])
                return {"actions": [{"tool": "search", "query": "发布门户", "scope": "memory"}]}
            hit = data["evidence"][0]["id"]
            return {"answer": "周四同步", "citations": [hit], "search_hints": [
                {"alias": "发布台", "evidence_id": 999},
                {"alias": "不存在的别名", "evidence_id": hit},
                {"alias": "发布台", "evidence_id": hit},
            ]}

        with knowledge._index(self.repo) as db:
            db.execute("INSERT INTO retrieval_hint VALUES(?,?,?,?,?)", (
                "demo", "发布台", "发布门户", "memory", "projects/demo.md",
            ))
        with patch("amem.knowledge.model_configured", return_value=True), patch(
            "amem.knowledge.complete_json", side_effect=complete
        ):
            self.assertEqual(answer("发布台什么时候同步？", repo=self.repo, project="demo")["mode"], "llm")
            self.assertEqual(answer("发布台是周几更新？", repo=self.repo, project="demo")["mode"], "llm")
            self.assertEqual(answer("发布台是周几更新？", repo=self.repo)["mode"], "llm")
        existing = {
            "alias": "发布台", "query": "发布门户", "scope": "memory", "source": "projects/demo.md",
        }
        self.assertEqual(first_steps, [[existing], [existing], []])
        local = answer("发布台是周几更新？", repo=self.repo, project="demo", use_model=False)
        self.assertEqual(local["keywords"], "发布门户")
        self.assertIn("周四", local["evidence"][0]["text"])

    def _prepare_hint_question(self):
        projects = self.repo / "projects"
        projects.mkdir()
        (projects / "demo.md").write_text("# 发布门户\n- 发布门户在周四同步。\n", encoding="utf-8")

        def complete(_instruction, data):
            if not data["searches"]:
                return {"actions": [{"tool": "search", "query": "发布门户", "scope": "memory"}]}
            hit = data["evidence"][0]["id"]
            return {"answer": "周四同步", "citations": [hit], "search_hints": [
                {"alias": "发布台", "evidence_id": hit},
            ]}

        return complete

    def test_auto_acquire_false_answer_has_no_database_or_hint_writes(self):
        complete = self._prepare_hint_question()
        database = self.repo / ".amem" / "knowledge.sqlite3"
        with patch("amem.knowledge.model_configured", return_value=True), patch(
            "amem.knowledge.complete_json", side_effect=complete
        ), patch("amem.knowledge._save_hints", wraps=knowledge._save_hints) as save_hints:
            result = answer(
                "发布台什么时候同步？", repo=self.repo, project="demo", auto_acquire=False,
            )

        self.assertEqual(result["mode"], "llm")
        save_hints.assert_not_called()
        self.assertFalse(database.exists())

    def test_use_model_false_answer_has_no_database_or_hint_writes(self):
        complete = self._prepare_hint_question()
        database = self.repo / ".amem" / "knowledge.sqlite3"
        with patch("amem.knowledge.model_configured", return_value=True), patch(
            "amem.knowledge.complete_json", side_effect=complete
        ) as complete_json, patch("amem.knowledge._save_hints", wraps=knowledge._save_hints) as save_hints:
            result = answer("发布台什么时候同步？", repo=self.repo, project="demo", use_model=False)

        self.assertEqual(result["mode"], "fallback")
        complete_json.assert_not_called()
        save_hints.assert_not_called()
        self.assertFalse(database.exists())

    def test_default_answer_does_not_save_retrieval_hint(self):
        complete = self._prepare_hint_question()
        database = self.repo / ".amem" / "knowledge.sqlite3"
        with patch("amem.knowledge.model_configured", return_value=True), patch(
            "amem.knowledge.complete_json", side_effect=complete
        ), patch("amem.knowledge._save_hints", wraps=knowledge._save_hints) as save_hints:
            result = answer("发布台什么时候同步？", repo=self.repo, project="demo")

        self.assertEqual(result["mode"], "llm")
        save_hints.assert_not_called()
        self.assertFalse(database.exists())

    def test_moark_requires_real_key_before_request(self):
        from amem.llm import ModelError, complete_json, model_configured

        env = {"AMEM_LLM_BASE_URL": "https://api.moark.com/v1", "AMEM_LLM_MODEL": "auto",
               "AMEM_LLM_API_KEY": "", "MOARK_API_KEY": "XXXXXXXXXXXXXXXXXXXX"}
        with patch.dict(os.environ, env):
            self.assertFalse(model_configured())
            with self.assertRaisesRegex(ModelError, "Moark 需要有效 API Key"):
                complete_json("instruction", {"private": "never sent"})
        env["MOARK_API_KEY"] = "fixture-valid-key"
        with patch.dict(os.environ, env):
            self.assertTrue(model_configured())

    def _distill_fact(self, source: str, summary: str, evidence: str) -> dict:
        self.log.write_text(source, encoding="utf-8")
        ingest_file(self.log, "apps", self.repo)
        reply = {"facts": [{"summary": summary, "keywords": ["蓝莓发布"], "evidence": evidence}]}
        with patch("amem.knowledge.model_configured", return_value=True), patch(
            "amem.knowledge.complete_json", return_value=reply
        ):
            return distill(self.repo)

    def test_opposite_summary_is_rejected_and_never_searchable(self):
        evidence = "蓝莓发布已于 2026-03-01 成功上线，完成度 98%，由 OpenAI 负责"
        summary = "蓝莓发布已于 2026-03-01 取消上线，完成度 98%，由 OpenAI 负责"
        report = self._distill_fact(f"运维记录：{evidence}。\n", summary, evidence)

        distill_extracted = report["processed"]
        # 唯一候选被拒：来源保持待处理，不算完成
        self.assertEqual(distill_extracted, 0, report)
        self.assertEqual((report["pending"], report["ready"]), (1, 0))
        # 全量被拒时来源保持待处理，运行会记一条“候选未通过原文校验”的错误
        self.assertEqual(len(report["errors"]), 1)
        self.assertIn("未通过原文校验", report["errors"][0]["error"])
        self.assertEqual([item["reason"] for item in report["failures"]], ["unsupported_direction"])
        self.assertTrue(all(set(item) == {"source", "reason"} for item in report["failures"]))
        serialized_failures = json.dumps(report["failures"], ensure_ascii=False)
        self.assertNotIn(summary, serialized_failures)
        self.assertNotIn(evidence, serialized_failures)
        self.assertEqual(find_knowledge(self.repo, "蓝莓发布", "apps", 5), [])
        self.assertEqual(find_knowledge(self.repo, "取消上线", "apps", 5), [])

    def test_closed_evidence_with_open_summary_is_rejected_and_never_searchable(self):
        evidence = "蓝莓发布功能已关闭"
        summary = "蓝莓发布功能已开启"
        report = self._distill_fact(f"配置记录：{evidence}。\n", summary, evidence)

        self._assert_source_state(report)
        self.assertEqual([item["reason"] for item in report["failures"]], ["unsupported_direction"])
        self.assertEqual(find_knowledge(self.repo, "蓝莓发布", "apps", 5), [])
        self.assertEqual(find_knowledge(self.repo, "开启", "apps", 5), [])

    def test_open_evidence_with_closed_summary_is_rejected_and_never_searchable(self):
        evidence = "蓝莓发布功能已开启"
        summary = "蓝莓发布功能已关闭"
        report = self._distill_fact(f"配置记录：{evidence}。\n", summary, evidence)

        self._assert_source_state(report)
        self.assertEqual([item["reason"] for item in report["failures"]], ["unsupported_direction"])
        self.assertEqual(find_knowledge(self.repo, "蓝莓发布", "apps", 5), [])
        self.assertEqual(find_knowledge(self.repo, "关闭", "apps", 5), [])

    def test_open_evidence_with_open_summary_passes(self):
        evidence = "蓝莓发布功能已于今日开启"
        summary = "蓝莓发布功能已经开启"
        report = self._distill_fact(f"配置记录：{evidence}。\n", summary, evidence)

        self._assert_source_state(report)
        self.assertEqual(report["failures"], [])
        found = find_knowledge(self.repo, "蓝莓发布", "apps", 5)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["summary"], summary)
        self.assertEqual(found[0]["evidence"], evidence)

    def test_required_direction_pairs_and_common_variants(self):
        pairs = [
            ("开启", "关闭"), ("启用", "禁用"), ("允许", "禁止"),
            ("打开", "关闭"), ("上线", "下线"), ("打开中", "已关闭"),
            ("可用", "不可用"), ("启用", "停用"), ("恢复", "停止"),
            ("允许", "拒绝"), ("on", "OFF"), ("enable", "Disabling"),
            ("ENABLED", "disabled"), ("TRUE", "false"), ("YES", "no"),
            ("Active", "INACTIVE"), ("Opening", "CLOSED"), ("Allowed", "DENY"),
        ]
        for positive, negative in pairs:
            with self.subTest(positive=positive, negative=negative):
                self.assertTrue(_has_direction_mismatch(positive, negative))
                self.assertTrue(_has_direction_mismatch(negative, positive))
                self.assertFalse(_has_direction_mismatch(positive, positive))
                self.assertFalse(_has_direction_mismatch(negative, negative))

    def test_english_direction_pairs_distill_with_case_and_word_variants(self):
        cases = [
            ("Blueberry release is OFF", "Blueberry release is ON", False),
            ("Blueberry release is on", "Blueberry release is off", False),
            ("Blueberry release was DISABLING", "Blueberry release was ENABLED", False),
            ("Blueberry release was enabled", "Blueberry release was disabling", False),
            ("Blueberry release remains enabled", "Blueberry release remains ENABLING", True),
            ("Blueberry release remains off", "Blueberry release remains OFF", True),
        ]
        for evidence, summary, supported in cases:
            with self.subTest(evidence=evidence, summary=summary, supported=supported):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    repo = root / "vault"
                    repo.mkdir()
                    source = root / "sample.log"
                    source.write_text(evidence + "\n", encoding="utf-8")
                    ingest_file(source, "apps", repo)
                    reply = {"facts": [{"summary": summary, "keywords": ["Blueberry"], "evidence": evidence}]}
                    with patch("amem.knowledge.model_configured", return_value=True), patch(
                        "amem.knowledge.complete_json", return_value=reply
                    ):
                        report = distill(repo)

                    self._assert_source_state(report)
                    self.assertEqual([item["reason"] for item in report["failures"]],
                                     [] if supported else ["unsupported_direction"])
                    found = find_knowledge(repo, "Blueberry", "apps", 5)
                    self.assertEqual(len(found), int(supported))
                    if supported:
                        self.assertEqual(found[0]["summary"], summary)
                        self.assertEqual(found[0]["evidence"], evidence)

    def test_supported_summary_literals_and_direction_pass(self):
        evidence = "蓝莓发布流程已于 2026-03-01 恢复，完成度为 98%，负责人是 OpenAI"
        summary = "OpenAI 负责的蓝莓发布流程在 2026-03-01 恢复，完成度 98%"
        report = self._distill_fact(f"发布记录：{evidence}。\n", summary, evidence)

        self._assert_source_state(report)
        self.assertEqual(report["failures"], [])
        found = find_knowledge(self.repo, "蓝莓发布", "apps", 5)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["summary"], summary)
        self.assertEqual(found[0]["evidence"], evidence)

    def test_real_technical_paraphrases_pass_without_lowering_overlap(self):
        cases = [
            (
                "上游交付文件为 tb/step_baseline.py 和 tests/test_step_baseline.py，大小分别为 14671 字节和 11313 字节。",
                "交付文件：tb/step_baseline.py（14671 字节）、tests/test_step_baseline.py（11313 字节）",
            ),
            (
                "步骤记录采用 step_baseline、step_changes、scope_review 字段，分别保存基线、本步改动和审查结果；Git 调用仅使用 rev-parse、status、ls-files。",
                "开始采用以下记录格式：`step_baseline` 保存 Git 状态和 tracked 文件 SHA-256，`step_changes` 保存新增/修改/删除及 untracked 增减，`scope_review` 保存 pass/fail/inconclusive；所有 Git 调用仅使用 `rev-parse`、`status`、`ls-files`。",
            ),
            (
                "写步骤在任务从 pending 变为 running 之前采集基线。",
                "tb/store.py:595-604 在 write 任务 pending→running 前调用 capture_step_baseline",
            ),
        ]
        for summary, evidence in cases:
            with self.subTest(summary=summary):
                report = self._distill_fact(f"资料：{evidence}\n", summary, evidence)
                self._assert_source_state(report)
                self.assertEqual(report["failures"], [])

    def test_real_structured_status_and_verdict_renderings_pass(self):
        cases = [
            ("该任务状态为 done。", 'status: "done"'),
            ("该任务状态为 done", 'status: "done"'),
            ("任务状态为 done。", 'status: "done"'),
            ("独立审查结论为 pass", '"verdict":"pass"'),
        ]
        for index, (summary, evidence) in enumerate(cases):
            with self.subTest(summary=summary):
                report = self._distill_fact(f"任务记录：\n案例 {index}\n{evidence}\n", summary, evidence)
                self._assert_source_state(report)
                self.assertEqual(report["failures"], [])

    def test_structured_status_does_not_supply_missing_subject_or_value(self):
        cases = [
            ("方向词表补全任务状态为 done。", 'status: "done"'),
            ("任务状态为 pass。", 'status: "done"'),
            ("独立审查结论为 pass", '"verdict":"fail"'),
        ]
        for index, (summary, evidence) in enumerate(cases):
            with self.subTest(summary=summary):
                report = self._distill_fact(f"任务记录：\n案例 {index}\n{evidence}\n", summary, evidence)
                self._assert_source_state(report)
                self.assertEqual(find_knowledge(self.repo, "蓝莓发布", "apps", 5), [])

    def test_technical_paraphrase_still_rejects_ungrounded_clause(self):
        evidence = "交付文件：tb/step_baseline.py（14671 字节）、tests/test_step_baseline.py（11313 字节）"
        summary = (
            "上游交付文件为 tb/step_baseline.py 和 tests/test_step_baseline.py，大小分别为 14671 字节和 11313 字节；"
            "火星舰队已经抵达月球。"
        )
        report = self._distill_fact(f"资料：{evidence}\n", summary, evidence)

        self._assert_source_state(report)
        self.assertEqual([item["reason"] for item in report["failures"]], ["low_cjk_overlap"])
        self.assertEqual(find_knowledge(self.repo, "火星舰队", "apps", 5), [])

        evidence = "tb/store.py:595-604 在 write 任务 pending→running 前调用 capture_step_baseline"
        summary = "写步骤在任务从 pending 变为 running 之前删除全部数据。"
        report = self._distill_fact(f"资料：{evidence}\n", summary, evidence)
        self._assert_source_state(report)
        self.assertEqual([item["reason"] for item in report["failures"]], ["low_cjk_overlap"])
        self.assertEqual(find_knowledge(self.repo, "删除全部数据", "apps", 5), [])

    def test_real_only_allow_and_cross_language_failure_renderings_pass(self):
        cases = [
            (
                "amem/tb_distill.py 新增任务超时环境变量 AMEM_TB_TASK_TIMEOUT（默认 300，钳制 60–1800）和档位环境变量 AMEM_TB_TASK_TIER（默认 low，仅允许 high/mid/low），非法值回退默认并记录原因。",
                "- `amem/tb_distill.py`：新增 `AMEM_TB_TASK_TIMEOUT`（默认 300，钳制 60–1800）与 `AMEM_TB_TASK_TIER`（默认 low，仅 high/mid/low）；非法值回退默认并记录原因。",
            ),
            (
                "独立审查结论为 fail，存在两项实测失败：未覆盖的“关闭→开启”相反摘要成功入库，auto_acquire=false 仍写入 retrieval_hint。",
                "两项实测失败：未覆盖的“关闭→开启”相反摘要成功入库；auto_acquire=false 仍写入 retrieval_hint。",
            ),
            (
                "方向词覆盖开启/关闭、英文大小写及常见词形和否定极性；不支持方向抛 unsupported_direction，并保持待处理、记录 failures；测试验证中英文双向拒绝、不可检索、英文变体及同向正常入库",
                "amem/knowledge.py:367-396,:450-506 覆盖开启/关闭、大小写英文及常见词形和否定极性；:509-524 抛出 unsupported_direction，:636-642 保持待处理并记录 failures。tests/test_knowledge.py:313-412 验证中英文双向拒绝、不可检索、英文变体及同向正常入库。",
            ),
        ]
        for summary, evidence in cases:
            with self.subTest(summary=summary):
                report = self._distill_fact(f"资料：{evidence}\n", summary, evidence)
                self._assert_source_state(report)
                self.assertEqual(report["failures"], [])

    def test_equivalent_direction_renderings_keep_opposites_rejected(self):
        self.assertTrue(_has_direction_mismatch("仅允许 high/mid/low", "仅 high/mid"))
        self.assertTrue(_has_direction_mismatch("仅允许 high", "禁止 high"))
        self.assertTrue(_has_direction_mismatch("审查结论为 fail", "审查未失败"))
        self.assertTrue(_has_direction_mismatch("审查结论为 success", "审查失败"))
        self.assertTrue(_has_direction_mismatch("不支持方向", "supported_direction"))
        self.assertFalse(_has_direction_mismatch("审查结论为 Fail", "审查失败"))

    def test_summary_number_missing_from_evidence_is_rejected(self):
        evidence = "蓝莓发布流程已于周四恢复，完成度为九成"
        summary = "蓝莓发布流程已于周四恢复，完成度为 90%"
        report = self._distill_fact(f"发布记录：{evidence}。\n", summary, evidence)

        self._assert_source_state(report)
        self.assertEqual([item["reason"] for item in report["failures"]], ["missing_literal"])
        self.assertEqual(find_knowledge(self.repo, "蓝莓发布", "apps", 5), [])

    def test_summary_with_low_cjk_overlap_is_rejected(self):
        evidence = "仓库钥匙本周挂在门后"
        summary = "沙丘车队明年抵达港口"
        report = self._distill_fact(f"资料：{evidence}。\n", summary, evidence)

        self._assert_source_state(report)
        self.assertEqual([item["reason"] for item in report["failures"]], ["low_cjk_overlap"])
        self.assertEqual(find_knowledge(self.repo, "沙丘车队", "apps", 5), [])

    def test_bad_evidence_keeps_queue_pending(self):
        self.log.write_text("其他事实。", encoding="utf-8")
        ingest_file(self.log, "apps", self.repo)
        bad = {"facts": [{"summary": "完成", "keywords": ["状态"], "evidence": "不存在的原句"}]}
        with patch("amem.knowledge.model_configured", return_value=True), patch("amem.knowledge.complete_json", return_value=bad):
            report = distill(self.repo)
            self.assertEqual(report["pending"], 1)
            self.assertEqual(report["processed"], 0)
            self.assertEqual(len(report["errors"]), 1)
