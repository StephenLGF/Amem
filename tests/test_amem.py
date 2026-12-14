from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from amem.history import sync_history
from amem.mcp_server import call_tool, handle_message
from amem.store import handle_agent_hook, log_daily_progress, promote_note, remember_fact, search_memory

AMEM_ROOT = Path(__file__).resolve().parents[1]


class AmemTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="amem-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.repo = self.root / "agent-memory"
        self.repo.mkdir()
        (self.repo / "MEMORY.md").write_text("# Memory\n\n## 索引\n", encoding="utf-8")
        self.ws = "/example/workspaces/demo-app"

    def test_incremental_sync_keeps_old_index_and_task_dialogue(self) -> None:
        import zstandard

        historical = self.repo / "history" / "INDEX.md"
        historical.parent.mkdir()
        historical.write_text(
            "- `2026-06-01` · **codex** · [[history/codex/2026-06-01-old00001]] · Old entry `[2 turns]`\n",
            encoding="utf-8",
        )
        datadir = self.root / "tb-data"
        completed = datadir / "tasks" / "done"
        completed.mkdir(parents=True)
        task_id = "tb-fixture"
        session_id = "session-existing-transcript"
        (completed / f"{task_id}.json").write_text(json.dumps({
            "id": task_id, "title": "Fixture task", "status": "done", "workspace": "/home/user/example",
            "finished_at": "2026-12-10T07:00:00+00:00", "execution": {"session_id": session_id},
        }), encoding="utf-8")
        session = self.home / ".dsh" / "sessions" / "--private-tmp-fixture--" / session_id
        session.mkdir(parents=True)
        events = [
            {"type": "session", "time": "2026-12-10T07:00:00+00:00", "id": session_id,
                "cwd": "/private/tmp/fixture", "delegationDepth": 1},
            {"type": "user/message", "time": "2026-12-10T07:00:01+00:00",
                "data": {"content": [{"type": "text", "text": "fixture question"}]}},
            {"type": "assistant/message", "time": "2026-12-10T07:00:02+00:00",
                "data": {"message": {"content": [{"type": "text", "text": "fixture reply"}]}}},
        ]
        compressed = zstandard.ZstdCompressor().compress("\n".join(map(json.dumps, events)).encode())
        (session / "session.v4.jsonl.zstd").write_bytes(compressed)

        for _ in range(2):
            result = sync_history(home=self.home, tb_data_dir=datadir, memory_repo=self.repo, since="2026-12-10")
            self.assertEqual(result["tb_transcripts"], 1)
        note, = (self.repo / "history" / "dsh").glob("*.md")
        self.assertIn("[[tasks/tb-fixture]]", note.read_text(encoding="utf-8"))
        daily = (self.repo / "daily" / "2026-12-10.md").read_text(encoding="utf-8")
        archive = (self.repo / "history" / "daily" / "2026-12-10.md").read_text(encoding="utf-8")
        self.assertIn("![[history/daily/2026-12-10]]", daily)
        self.assertIn("TB/dsh · AI", archive)
        self.assertEqual(archive.count("fixture reply"), 1)
        self.assertEqual(historical.read_text(encoding="utf-8").count("Old entry"), 1)

    def test_daily_three_sections_and_multi_turn_highlights_and_noise_filter(self) -> None:
        db_dir = self.home / ".gemini" / "antigravity"
        db_dir.mkdir(parents=True)
        conn = sqlite3.connect(db_dir / "conversation_summaries.db")
        conn.execute(
            "CREATE TABLE conversation_summaries ("
            "conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT, "
            "last_modified_time TEXT, workspace_uris TEXT, nesting_depth INTEGER)"
        )
        # Real multi-turn conversation (tb review + Feishu bitable + branch diff).
        conn.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
            ("1724d294-real", "", "", "2026-12-10 08:19:40+00:00", json.dumps([f"file://{self.ws}"]), 0),
        )
        # TB internal worker session that MUST be filtered out.
        conn.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
            ("tb-noise-01", "TB task rules:", "TB task rules:", "2026-12-10 03:35:00+00:00", json.dumps([f"file://{self.ws}"]), 0),
        )
        conn.commit()
        conn.close()

        tr = db_dir / "brain" / "1724d294-real" / ".system_generated" / "logs" / "transcript.jsonl"
        tr.parent.mkdir(parents=True)
        tr.write_text(
            "\n".join([
                json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-12-10T07:46:00Z", "content": "<USER_REQUEST>\ntb-20261209-194108-baf43c\n</USER_REQUEST>\n<ADDITIONAL_METADATA>x</ADDITIONAL_METADATA>"}),
                json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-12-10T07:47:00Z", "content": "终审结果为不通过：webtrigger 代理存在 P0 回归，需先修复。"}),
                json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-12-10T07:52:00Z", "content": "<USER_REQUEST>\n帮我整理成飞书多维表格\n</USER_REQUEST>"}),
                json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-12-10T07:57:00Z", "content": "已全部整理并写入你的飞书多维表格「第二轮示例检查清单」（共 示例记录和总览）。"}),
                json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-12-10T08:00:00Z", "content": "<USER_REQUEST>\n对比 origin/feature/demo-import\n</USER_REQUEST>"}),
                json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-12-10T08:01:00Z", "content": "已完成 origin/feature/demo-import 与本地 5 个 TB 改动文件的对账并给出分支整理方案。"}),
            ]) + "\n",
            encoding="utf-8",
        )

        # Also seed 1 TB task in home/.tb/tasks/done.
        tb_done = self.home / ".tb" / "tasks" / "done"
        tb_done.mkdir(parents=True)
        (tb_done / "tb-20000101-000000-000000.json").write_text(json.dumps({
            "id": "tb-20000101-000000-000000",
            "tier": "high",
            "title": "汇总 示例检查报告",
            "status": "done",
            "workspace": self.ws,
            "finished_at": "2026-12-10T12:00:00+08:00",
            "result": "38 条研判完毕，secret=sk-leak99999999",
        }), encoding="utf-8")

        res = sync_history(home=self.home, memory_repo=self.repo)
        self.assertEqual(res["counts"]["antigravity"], 1)  # TB internal noise skipped!
        self.assertEqual(res["counts"]["tb"], 1)

        daily_text = (self.repo / "daily" / "2026-12-10.md").read_text(encoding="utf-8")
        self.assertIn("## 今日进展与里程碑", daily_text)
        self.assertIn("## 代码改动与提交统计", daily_text)
        self.assertIn("## 人机对话与产物", daily_text)
        self.assertIn("## TB 子任务记录", daily_text)
        self.assertNotIn("TB task rules:", daily_text)
        self.assertNotIn("<USER_REQUEST>", daily_text)
        # Multi-turn deliverables ALL surface in the daily human-conversation summary + sub-bullets!
        self.assertIn("飞书多维表格", daily_text)
        self.assertIn("origin/feature/demo-import", daily_text)
        self.assertIn("webtrigger", daily_text)
        self.assertIn("  - 过程：", daily_text)
        self.assertIn("  - 产物：", daily_text)
        # Task note redacted.
        task_note = (self.repo / "tasks" / "tb-20000101-000000-000000.md").read_text(encoding="utf-8")
        self.assertNotIn("sk-leak99999999", task_note)
        self.assertIn("[REDACTED]", task_note)

    def test_git_report_collects_commits_and_uncommitted_diffstat(self) -> None:
        from datetime import datetime
        from amem.git_stats import collect_git_report, render_git_section

        repo = self.root / "sample-repo"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
        (repo / "a.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "a.py"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "feat: add a"], check=True, capture_output=True)
        (repo / "a.py").write_text("x = 10\ny = 2\nz = 3\n", encoding="utf-8")
        (repo / "b.py").write_text("new_file = True\n", encoding="utf-8")

        today = datetime.now().astimezone().strftime("%Y-%m-%d")
        reports = collect_git_report([repo], today, include_uncommitted=True)
        self.assertEqual(len(reports), 1)
        r = reports[0]
        self.assertEqual(r["commit_count"], 1)
        self.assertEqual(r["commit_added"], 2)
        self.assertEqual(r["commits"][0]["subject"], "feat: add a")
        self.assertEqual(r["uncommitted"]["files_count"], 2)
        self.assertGreaterEqual(r["uncommitted"]["added"], 3)
        rendered = render_git_section(reports)
        self.assertIn("1 commits / 1 文件 / +2 -0", rendered)
        self.assertIn("feat: add a", rendered)
        self.assertIn("未提交 2 文件", rendered)

    def test_remember_promote_daily_log_hook_and_mcp(self) -> None:
        log_daily_progress(
            "示例应用检查",
            summary="完成 38 条研判与飞书多维表格",
            project="demo-app",
            status="done",
            key="demo-app-sec",
            date="2026-12-10",
            memory_repo=self.repo,
        )
        rem = remember_fact(
            "统一 Vault 原则",
            "共享记忆独立于 TB，存放于 ~/agent-memory",
            topic="projects/memory",
            agent="antigravity",
            body="详细说明：amem 独立于 tb。",
            memory_repo=self.repo,
        )
        self.assertTrue(Path(rem["session_path"]).is_file())
        self.assertIn("[[projects/memory]]", (self.repo / "MEMORY.md").read_text(encoding="utf-8"))

        # Hook writes cleanly to human-conversation section and returns allow.
        hook_res = handle_agent_hook(
            "antigravity-stop",
            json.dumps({"conversationId": "abcd1234-rest", "workspacePaths": [self.ws], "lastUserInput": "更新日报"}),
            memory_repo=self.repo,
        )
        self.assertEqual(hook_res, {"decision": "allow"})

        # Promote from task note.
        (self.repo / "tasks").mkdir(exist_ok=True)
        (self.repo / "tasks" / "tb-1.md").write_text('# 测试\n\nworkspace: "/example/workspaces/demo-app"\n\n## Result\n\n结论 X\n', encoding="utf-8")
        promoted = promote_note("tb-1", memory_repo=self.repo)
        self.assertIn("[[tasks/tb-1]]", promoted["entry"])

        # Search across all scopes.
        found = search_memory(query="飞书多维表格", scope="all", memory_repo=self.repo)
        self.assertGreaterEqual(found["count"], 1)

        # MCP tools/list & call_tool work via standalone server.
        resp = handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, self.repo)
        assert resp is not None
        names = [t["name"] for t in resp["result"]["tools"]]
        self.assertEqual(
            names,
            [
                "memory_submit",
                "memory_search",
                "memory_query",
                "memory_save",
                "daily_log",
                "daily_show",
                "memory_promote",
                "git_report",
                "docs_register",
                "docs_search",
            ],
        )
        daily_out, is_err = call_tool("daily_show", {"date": "2026-12-10"}, self.repo)
        self.assertFalse(is_err)
        self.assertIn("示例应用检查", daily_out["content"])

        # Cross-project docs index: register, fuzzy Chinese search, and unified memory_search priority.
        reg, is_err = call_tool(
            "docs_register",
            {
                "title": "第二轮示例检查清单",
                "location": "https://example.feishu.cn/base/ExampleBaseToken123?table=tblExample123&view=vewExample123",
                "aliases": "二轮示例检查清单, 检查表",
                "project": "demo-app",
                "summary": "示例应用检查清单与分类视图",
                "key": "demo-check-register",
            },
            self.repo,
        )
        self.assertFalse(is_err)
        self.assertEqual(reg["kind"], "feishu-base")
        self.assertIn("[[docs/INDEX]]", (self.repo / "MEMORY.md").read_text(encoding="utf-8"))

        # Search without "第" still hits immediately.
        hit, is_err = call_tool("docs_search", {"query": "二轮示例检查清单"}, self.repo)
        self.assertFalse(is_err)
        self.assertEqual(hit["count"], 1)
        self.assertIn("ExampleBaseToken123", hit["entries"][0]["entry"])

        # Unified memory_search(scope="all") surfaces docs hits first.
        uni = search_memory(query="二轮示例检查清单", scope="all", memory_repo=self.repo)
        self.assertGreaterEqual(uni["count"], 1)
        self.assertEqual(uni["entries"][0]["kind"], "doc:feishu-base")

    def test_prd_ref_note_feature_section_and_learn_correction(self) -> None:
        from amem.cli import main as cli_main

        # 1. Option A: External PRD link + distilled structured brief under docs/refs/<slug>.md
        reg, is_err = call_tool(
            "docs_register",
            {
                "title": "五库目录删除需求 PRD",
                "location": "https://example.feishu.cn/docx/DemoPrdToken123",
                "role": "prd",
                "aliases": "目录删除PRD, folder-delete需求",
                "project": "example-project",
                "key": "prd-folder-delete",
                "summary": "统一五个目录库的删除/迁移规则与 示例接口 删除异常展示",
                "body": "## 核心需求\n- 空目录不显示勾选项\n- 携带 token=sk-secret999999 需脱敏\n## 待确认点\n- 迁移失败重试上限",
            },
            self.repo,
        )
        self.assertFalse(is_err)
        self.assertEqual(reg["role"], "prd")
        self.assertEqual(reg["section"], "## 需求文档与外部参考")
        note_path = Path(reg["note_path"])
        self.assertTrue(note_path.is_file())
        note_text = note_path.read_text(encoding="utf-8")
        self.assertIn("空目录不显示勾选项", note_text)
        self.assertNotIn("sk-secret999999", note_text)
        self.assertIn("[REDACTED]", note_text)
        self.assertNotIn("[[daily/", note_text)

        # Updating the same PRD key overwrites the same ref file in place (Git tracks history).
        reg2, is_err = call_tool(
            "docs_register",
            {
                "title": "五库目录删除需求 PRD",
                "location": "https://example.feishu.cn/docx/DemoPrdToken123",
                "role": "prd",
                "project": "example-project",
                "key": "prd-folder-delete",
                "summary": "更新：确认迁移失败重试上限为 3 次",
                "body": "## 核心需求\n- 空目录不显示勾选项\n- 迁移失败最多重试 3 次",
            },
            self.repo,
        )
        self.assertFalse(is_err)
        self.assertTrue(reg2["updated_existing"])
        self.assertEqual(reg2["note_path"], str(note_path))
        self.assertIn("最多重试 3 次", note_path.read_text(encoding="utf-8"))

        # Search penetrates docs/refs/<slug>.md body and supports role filtering.
        hit_body, is_err = call_tool("docs_search", {"query": "最多重试", "role": "prd"}, self.repo)
        self.assertFalse(is_err)
        self.assertEqual(hit_body["count"], 1)
        self.assertEqual(hit_body["entries"][0]["note_path"], str(note_path))

        hit_out, is_err = call_tool("docs_search", {"query": "最多重试", "role": "output"}, self.repo)
        self.assertFalse(is_err)
        self.assertEqual(hit_out["count"], 0)

        # 2. Feature-section project memory + nested feature sub-doc search (no daily/ link in sessions).
        rem = remember_fact(
            "空目录删除弹窗规则",
            "仅当所选目录及子目录存在事项时显示勾选项与进度条",
            topic="projects/example-project",
            section="测试用例库与目录树管理",
            body="详细说明：五个库统一规则。",
            memory_repo=self.repo,
        )
        ptm_text = Path(rem["topic_path"]).read_text(encoding="utf-8")
        self.assertIn("## 测试用例库与目录树管理", ptm_text)
        self.assertIn("空目录删除弹窗规则", ptm_text)
        session_text = Path(rem["session_path"]).read_text(encoding="utf-8")
        self.assertNotIn("[[daily/", session_text)

        # Nested feature sub-page under projects/<repo>/<feature>.md is also searchable.
        sub_dir = self.repo / "projects" / "example-project"
        sub_dir.mkdir(parents=True, exist_ok=True)
        (sub_dir / "sample-contract.md").write_text("# 示例接口 契约\n\n- **automationScriptText 受保护**：禁止改名\n", encoding="utf-8")
        sub_hit = search_memory(query="automationScriptText", scope="memory", memory_repo=self.repo)
        self.assertEqual(sub_hit["count"], 1)

        # 3. Personal learning / cognitive correction via `amem learn`.
        rc = cli_main([
            "learn",
            "--title", "项目知识库按功能组织",
            "--before", "把历史对话和日报链接堆在 projects/<repo>.md 里",
            "--summary", "按功能模块写常青文档，变更原地更新并由 Git 留痕",
            "--source", "2026-12-10 讨论",
            "--memory-repo", str(self.repo),
            "--json",
        ])
        self.assertEqual(rc, 0)
        self.assertFalse((self.repo / "learnings.md").exists())
        with sqlite3.connect(self.repo / ".amem" / "knowledge.sqlite3") as db:
            candidate = db.execute(
                "SELECT summary,status FROM prepared_candidate WHERE summary LIKE ?", ("按功能模块%",)
            ).fetchone()
            self.assertEqual(candidate, ("按功能模块写常青文档，变更原地更新并由 Git 留痕", "awaiting_exam"))
            self.assertEqual(db.execute(
                "SELECT count(*) FROM fact WHERE summary LIKE ?", ("按功能模块%",)
            ).fetchone()[0], 0)

        daily_text = Path(reg2["daily_path"]).read_text(encoding="utf-8")
        reading = daily_text.split("## 看了什么", 1)[1].split("\n## ", 1)[0]
        learning = daily_text.split("## 学会了什么", 1)[1].split("\n## ", 1)[0]
        self.assertEqual(reading.count("[read:key:prd-folder-delete]"), 1)
        self.assertIn("最多", note_path.read_text(encoding="utf-8"))
        self.assertIn("确认迁移失败重试上限为 3 次", reading)
        self.assertNotIn("[[learnings]]", learning)
        self.assertNotIn("原认知", learning)

        historic = remember_fact(
            "先核对目标视图", "写入后回读指定视图和真实链接",
            topic="learnings", section="工程实践与协作纠偏",
            date="2026-12-01", key="view-verification", memory_repo=self.repo,
        )
        history = Path(historic["daily_path"])
        self.assertEqual(history.name, "2026-12-01.md")
        self.assertIn("历史回填", history.read_text(encoding="utf-8"))

    def test_tb_pipeline_artifacts_staged_and_queued_for_distill(self) -> None:
        from amem.knowledge import queue_status

        pl_id = "pl-20261210-113005-demo01"
        pl_dir = self.home / ".tb" / "artifacts" / pl_id
        pl_dir.mkdir(parents=True)
        (pl_dir / "final-review.txt").write_text("终审结论：webtrigger 代理存在回归，token=sk-leak12345678", encoding="utf-8")
        (pl_dir / "temp_script.py").write_text("print('ignore me')\n", encoding="utf-8")
        (self.home / ".tb" / "artifacts" / "run_accept.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        pl_meta_dir = self.home / ".tb" / "pipelines"
        pl_meta_dir.mkdir(parents=True)
        (pl_meta_dir / f"{pl_id}.json").write_text(json.dumps({"id": pl_id, "workspace": self.ws}), encoding="utf-8")

        res = sync_history(sources=("tb",), since="2026-12-09", home=self.home, memory_repo=self.repo)
        self.assertEqual(res["tb_pipeline_artifacts"], 1)
        staged = self.repo / "tasks" / "artifacts" / pl_id / "final-review.md"
        self.assertTrue(staged.is_file())
        staged_text = staged.read_text(encoding="utf-8")
        self.assertIn("webtrigger 代理存在回归", staged_text)
        self.assertNotIn("sk-leak12345678", staged_text)
        self.assertIn("[REDACTED]", staged_text)
        self.assertFalse((self.repo / "tasks" / "artifacts" / pl_id / "temp_script.md").exists())

        qs = queue_status(self.repo, project="demo-app", limit=10)
        paths = [row["path"] for row in qs["sources"]]
        self.assertIn(f"tasks/artifacts/{pl_id}/final-review.md", paths)


if __name__ == "__main__":
    unittest.main()
