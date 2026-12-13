from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

from amem import autosync
from amem.feishu import sync_feishu_chats


class FeishuSyncTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="amem-feishu-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "agent-memory"
        self.repo.mkdir()
        (self.repo / "MEMORY.md").write_text("# Memory\n\n## 索引\n", encoding="utf-8")
        self.state = self.root / "state.json"
        self.config = self.root / "chats.json"
        self.config.write_text(json.dumps({"chat_projects": {"oc_demo": "example-project"}}), encoding="utf-8")
        self.now = datetime(2026, 12, 11, 14, 20, tzinfo=timezone(timedelta(hours=8)))

    def _make_runner(self, chats: list[dict[str, Any]], messages_by_chat: dict[str, list[dict[str, Any]]]):
        def runner(args: list[str]) -> dict[str, Any]:
            if args[:2] == ["auth", "status"]:
                return {
                    "identities": {
                        "user": {
                            "available": True,
                            "openId": "ou_me",
                            "userName": "示例用户",
                        }
                    }
                }
            if args[:2] == ["im", "+chat-list"]:
                return {"ok": True, "data": {"chats": chats}}
            if args[:2] == ["im", "+chat-messages-list"]:
                cid = args[args.index("--chat-id") + 1]
                return {"ok": True, "data": {"messages": messages_by_chat.get(cid, [])}}
            raise AssertionError(f"unexpected lark-cli args: {args}")

        return runner

    def test_dry_run_then_incremental_sync_filters_noise_and_indexes_docs(self) -> None:
        chats = [
            {"chat_id": "oc_demo", "name": "示例项目交付群", "chat_status": "normal"},
            {"chat_id": "oc_noise", "name": "午饭闲聊群", "chat_status": "normal"},
        ]
        msgs = {
            "oc_demo": [
                {
                    "message_id": "om_1",
                    "create_time": "2026-12-11 10:00",
                    "msg_type": "text",
                    "deleted": False,
                    "sender": {"id": "ou_other", "name": "张同学"},
                    "content": "收到",
                },
                {
                    "message_id": "om_2",
                    "create_time": "2026-12-11 10:15",
                    "msg_type": "text",
                    "deleted": False,
                    "sender": {"id": "ou_other", "name": "张同学"},
                    "mentions": [{"id": "ou_me", "name": "示例用户"}],
                    "content": "@示例用户 看一下示例项目二期需求文档 https://example.feishu.cn/docx/PrdDemo999",
                    "message_app_link": "https://applink.feishu.cn/client/chat/open?openChatId=oc_demo&position=2",
                },
                {
                    "message_id": "om_3",
                    "create_time": "2026-12-11 10:30",
                    "msg_type": "text",
                    "deleted": False,
                    "sender": {"id": "ou_me", "name": "示例用户"},
                    "content": "看完了，目录删除接口需要兼容示例项目删除异常节点，今天下午出方案",
                },
                {
                    "message_id": "om_4",
                    "create_time": "2026-12-11 10:31",
                    "msg_type": "text",
                    "deleted": False,
                    "sender": {"id": "ou_me", "name": "示例用户"},
                    "content": "好的",
                },
            ],
            "oc_noise": [
                {
                    "message_id": "om_n1",
                    "create_time": "2026-12-11 11:00",
                    "msg_type": "text",
                    "deleted": False,
                    "sender": {"id": "ou_other", "name": "李同学"},
                    "content": "中午吃啥？",
                }
            ],
        }
        runner = self._make_runner(chats, msgs)

        # Dry run writes nothing and doesn't persist state.
        dry = sync_feishu_chats(
            since="7d",
            dry_run=True,
            memory_repo=self.repo,
            state_path=self.state,
            config_path=self.config,
            runner=runner,
            now=self.now,
        )
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["total_joined_chats"], 2)
        self.assertEqual(dry["signals_matched"], 2)  # om_2 (mention + doc_link) and om_3 (from_me)
        self.assertEqual(dry["docs_added_count"], 1)
        self.assertFalse(self.state.exists())
        self.assertFalse((self.repo / "docs" / "INDEX.md").exists())

        # Real sync persists inbox, daily, docs/INDEX.md, and cursor state.
        res = sync_feishu_chats(
            since="7d",
            dry_run=False,
            memory_repo=self.repo,
            state_path=self.state,
            config_path=self.config,
            runner=runner,
            now=self.now,
        )
        self.assertEqual(res["signals_matched"], 2)
        self.assertEqual(res["docs_added_count"], 1)
        self.assertTrue(self.state.is_file())

        docs_text = (self.repo / "docs" / "INDEX.md").read_text(encoding="utf-8")
        self.assertIn("## 需求文档与外部参考", docs_text)
        self.assertIn("PrdDemo999", docs_text)
        self.assertIn("[[projects/example-project]]", docs_text)

        inbox_text = (self.repo / "inbox" / "feishu" / "2026-12-11.md").read_text(encoding="utf-8")
        self.assertIn("## 示例项目交付群 (`oc_demo`)", inbox_text)
        self.assertIn("om_2", inbox_text)
        self.assertIn("om_3", inbox_text)
        self.assertNotIn("om_1", inbox_text)
        self.assertNotIn("om_4", inbox_text)

        daily_text = (self.repo / "daily" / "2026-12-11.md").read_text(encoding="utf-8")
        self.assertIn("## 飞书群动态与线索", daily_text)
        self.assertIn("示例项目交付群", daily_text)

        # Second incremental sync with same messages produces 0 duplicate signals.
        res2 = sync_feishu_chats(
            dry_run=False,
            memory_repo=self.repo,
            state_path=self.state,
            config_path=self.config,
            runner=runner,
            now=self.now,
        )
        self.assertEqual(res2["messages_scanned"], 5)
        self.assertEqual(res2["signals_matched"], 0)
        self.assertEqual(res2["docs_added_count"], 0)
        self.assertEqual(inbox_text.count("[msg:om_2]"), 1)
        self.assertEqual(inbox_text.count("[msg:om_3]"), 1)

    def test_new_discussion_rewrites_old_context_once_without_daily_duplicates(self) -> None:
        chats = [{"chat_id": "oc_demo", "name": "示例项目交付群", "chat_status": "normal"}]
        messages = [
            {"message_id": "om_context", "create_time": "2026-12-11 10:00", "msg_type": "text", "deleted": False, "sender": {"id": "ou_other", "name": "张同学"}, "content": "候选值是 pending 和 done。"},
            {"message_id": "om_signal", "create_time": "2026-12-11 10:01", "msg_type": "text", "deleted": False, "sender": {"id": "ou_other", "name": "张同学"}, "content": "决定采用这个接口方案，并补充回归测试。"},
        ]
        def runner(args: list[str]) -> dict[str, Any]:
            if args[:2] == ["im", "+chat-messages-list"]:
                return {"ok": True, "data": {"messages": messages[:1]}}
            return base_runner(args)
        base_runner = self._make_runner(chats, {"oc_demo": messages})
        kwargs = dict(memory_repo=self.repo, state_path=self.state, config_path=self.config, runner=runner, now=self.now)
        # A non-signal message is seen first; a later decision reuses it as context.
        first = sync_feishu_chats(since="7d", **kwargs)
        self.assertEqual(first["signals_matched"], 0)
        kwargs["runner"] = base_runner
        second = sync_feishu_chats(**kwargs)
        self.assertEqual(second["signals_matched"], 1)
        path = self.repo / "inbox" / "feishu" / "2026-12-11.md"
        text = path.read_text(encoding="utf-8")
        self.assertEqual(text.count("[msg:om_context]"), 1)
        self.assertIn("pending 和 done", text)
        self.assertIn("有效讨论", text)
        daily_path = self.repo / "daily" / "2026-12-11.md"
        daily = daily_path.read_text(encoding="utf-8")
        self.assertNotIn("候选值", daily)
        old_daily = daily
        third = sync_feishu_chats(**kwargs)
        self.assertEqual(third["signals_matched"], 0)
        self.assertEqual(third["daily_updates"], [])
        self.assertEqual(path.read_text(encoding="utf-8"), text)
        self.assertEqual(daily_path.read_text(encoding="utf-8"), old_daily)

    def test_full_message_update_replaces_old_quoted_body_and_redacts(self) -> None:
        from amem.feishu import _write_inbox_items

        def item(content: str) -> dict[str, Any]:
            return {"message_id": "om_long", "hm": "10:00", "sender_name": "张同学", "signals": ["discussion"], "app_link": "", "content": content, "snippet": content}

        path = self.repo / "inbox" / "feishu" / "2026-12-11.md"
        _write_inbox_items(self.repo, "2026-12-11", "示例项目交付群", "oc_demo", [item("旧第一行\n旧第二行")])
        from amem.redact import redact_text
        body = redact_text("新完整正文\n" + "甲" * 14000 + "\ntoken=fixture-secret-value\n最后一行")
        _write_inbox_items(self.repo, "2026-12-11", "示例项目交付群", "oc_demo", [item(body)])
        text = path.read_text(encoding="utf-8")
        self.assertEqual(text.count("[msg:om_long]"), 1)
        self.assertNotIn("旧第一行", text)
        self.assertNotIn("旧第二行", text)
        self.assertIn("最后一行", text)
        self.assertNotIn("fixture-secret-value", text)
        _write_inbox_items(self.repo, "2026-12-11", "示例项目交付群", "oc_demo", [item(body)])
        self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_links_only_mode_skips_inbox_and_daily(self) -> None:
        chats = [{"chat_id": "oc_apps", "name": "Apps 讨论群", "chat_status": "normal"}]
        msgs = {
            "oc_apps": [
                {
                    "message_id": "om_a1",
                    "create_time": "2026-11-20 09:00",
                    "msg_type": "text",
                    "deleted": False,
                    "sender": {"id": "ou_me", "name": "示例用户"},
                    "content": "这是一段普通讨论，没有文档链接，应该在 links_only 模式下跳过",
                },
                {
                    "message_id": "om_a2",
                    "create_time": "2026-11-20 09:10",
                    "msg_type": "text",
                    "deleted": False,
                    "sender": {"id": "ou_other", "name": "同事"},
                    "content": "方案见 https://example.feishu.cn/wiki/OldWiki123",
                },
            ]
        }
        res = sync_feishu_chats(
            since="90d",
            links_only=True,
            dry_run=False,
            memory_repo=self.repo,
            state_path=self.state,
            config_path=self.config,
            runner=self._make_runner(chats, msgs),
            now=self.now,
        )
        self.assertEqual(res["docs_added_count"], 1)
        self.assertEqual(res["inbox_files"], [])
        self.assertEqual(res["daily_updates"], [])
        self.assertFalse((self.repo / "inbox").exists())
        self.assertIn("OldWiki123", (self.repo / "docs" / "INDEX.md").read_text(encoding="utf-8"))

    def test_autosync_records_feishu_summary_and_isolates_errors(self) -> None:
        fake_history_result = {
            "counts": {"codex": 1, "antigravity": 0},
            "tb_transcripts": 0,
            "days_updated": ["2026-12-11"],
            "queued_for_extraction": 0,
        }
        chats = [{"chat_id": "oc_demo", "name": "示例项目交付群", "chat_status": "normal"}]
        msgs = {
            "oc_demo": [
                {
                    "message_id": "om_auto_1",
                    "create_time": "2026-12-11 10:15",
                    "msg_type": "text",
                    "deleted": False,
                    "sender": {"id": "ou_other", "name": "张同学"},
                    "mentions": [{"id": "ou_me", "name": "示例用户"}],
                    "content": "@示例用户 评审文档 https://example.feishu.cn/docx/AutoSyncDoc1",
                }
            ]
        }
        runner = self._make_runner(chats, msgs)
        state_file = self.root / "Library" / "Application Support" / "amem" / "archive-sync.json"

        env = {"HOME": str(self.root), "AMEM_LLM_AUTO": "0", "AMEM_FEISHU_SYNC": "1"}
        with patch.dict(os.environ, env, clear=False), patch(
            "amem.autosync.sync_history", return_value=fake_history_result
        ):
            # 1) Feishu sync succeeds -> concise summary written to archive-sync.json
            with patch(
                "amem.feishu.sync_feishu_chats",
                side_effect=lambda: sync_feishu_chats(
                    since="7d",
                    memory_repo=self.repo,
                    state_path=self.state,
                    config_path=self.config,
                    runner=runner,
                    now=self.now,
                ),
            ) as mock_feishu, contextlib.redirect_stdout(io.StringIO()):
                autosync.main()
                mock_feishu.assert_called_once_with()

            summary_ok = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(summary_ok["sources"], {"codex": 1, "antigravity": 0})
            self.assertEqual(
                summary_ok["feishu_sync"],
                {
                    "status": "success",
                    "chats_scanned": 1,
                    "messages_scanned": 1,
                    "signals_matched": 1,
                    "docs_added_count": 1,
                    "errors_count": 0,
                },
            )

            # 2) Feishu sync raises auth/network error -> isolated in summary["feishu_sync"], archive-sync.json still written
            with patch(
                "amem.feishu.sync_feishu_chats",
                side_effect=RuntimeError("lark-cli user 身份不可用"),
            ) as mock_feishu_err, contextlib.redirect_stdout(io.StringIO()):
                autosync.main()
                mock_feishu_err.assert_called_once_with()

            summary_err = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(summary_err["sources"], {"codex": 1, "antigravity": 0})
            self.assertEqual(
                summary_err["feishu_sync"],
                {"status": "failed", "errors_count": 0, "error": "feishu_sync_failed"},
            )
            self.assertNotIn("身份不可用", state_file.read_text(encoding="utf-8"))

        # 3) AMEM_FEISHU_SYNC=0 skips Feishu sync
        with patch.dict(
            os.environ, {**env, "AMEM_FEISHU_SYNC": "0"}, clear=False
        ), patch("amem.autosync.sync_history", return_value=fake_history_result), patch(
            "amem.feishu.sync_feishu_chats"
        ) as mock_feishu_skip, contextlib.redirect_stdout(io.StringIO()):
            autosync.main()
            mock_feishu_skip.assert_not_called()
            summary_skip = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertNotIn("feishu_sync", summary_skip)


if __name__ == "__main__":
    unittest.main()
