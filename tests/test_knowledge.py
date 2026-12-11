import json
import os
import tempfile
import threading
import unittest
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from amem.chat import converse
from amem.knowledge import answer, distill, find_knowledge, ingest_file, status
from amem.llm import ModelError
from amem.mcp_server import handle_message


class StubModel(BaseHTTPRequestHandler):
    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        system = request["messages"][0]["content"]
        if "可复用事实" in system:
            value = {"facts": [{"summary": "目录迁移使用已激活的空间", "keywords": ["目录迁移", "空间"],
                                "evidence": "迁移总是使用已激活的空间。"}]}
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
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo = root / "vault"
        self.repo.mkdir()
        self.log = root / "sample.log"
        self.log.write_text("迁移总是使用已激活的空间。\n", encoding="utf-8")

    def test_archive_then_distill_and_answer_through_mcp(self):
        self.assertEqual(ingest_file(self.log, "apps", self.repo)["state"], "pending")
        self.assertEqual(ingest_file(self.log, "apps", self.repo)["state"], "unchanged")
        self.assertEqual(status(self.repo), {"pending": 1, "ready": 0})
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
            self.assertEqual(result["extracted"], 1, result)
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
        self.assertEqual(status(self.repo), {"pending": 1, "ready": 0})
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

    def test_search_hint_requires_cited_hit_and_is_reused(self):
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

        with patch("amem.knowledge.model_configured", return_value=True), patch(
            "amem.knowledge.complete_json", side_effect=complete
        ):
            self.assertEqual(answer("发布台什么时候同步？", repo=self.repo, project="demo")["mode"], "llm")
            self.assertEqual(answer("发布台是周几更新？", repo=self.repo, project="demo")["mode"], "llm")
            self.assertEqual(answer("发布台是周几更新？", repo=self.repo)["mode"], "llm")
        self.assertEqual(first_steps, [[], [{
            "alias": "发布台", "query": "发布门户", "scope": "memory", "source": "projects/demo.md",
        }], []])
        local = answer("发布台是周几更新？", repo=self.repo, project="demo", use_model=False)
        self.assertEqual(local["keywords"], "发布门户")
        self.assertIn("周四", local["evidence"][0]["text"])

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

    def test_bad_evidence_keeps_queue_pending(self):
        self.log.write_text("其他事实。", encoding="utf-8")
        ingest_file(self.log, "apps", self.repo)
        bad = {"facts": [{"summary": "完成", "keywords": ["状态"], "evidence": "不存在的原句"}]}
        with patch("amem.knowledge.model_configured", return_value=True), patch("amem.knowledge.complete_json", return_value=bad):
            report = distill(self.repo)
            self.assertEqual(report["pending"], 1)
            self.assertEqual(report["extracted"], 0)
            self.assertEqual(len(report["errors"]), 1)
