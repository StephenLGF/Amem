import unittest

from amem.deliveries import collect_artifacts, render_artifacts


class DailyDeliveriesTest(unittest.TestCase):
    def test_private_gitee_pr_does_not_count_reference_as_creation(self):
        url = "https://example.gitee.work/example-team/_code/example-app/-/pull_requests/42"
        proof = "history/codex/2026-12-02-example"
        rows = collect_artifacts(f"正在核对 [旧 PR]({url})。\n已创建 [Example PR #42]({url})。", proof)
        self.assertEqual([row.action for row in rows], ["引用", "创建"])
        rendered = render_artifacts(rows)
        self.assertIn("PR 1 个", rendered)
        self.assertEqual(rendered.count(url), 1)

    def test_base_views_do_not_manufacture_another_table(self):
        base = "https://x.feishu.cn/base/abcd"
        text = (
            "已写入了你的飞书多维表格，并配套新建了 1 个总览仪表盘。\n"
            f"- **总览仪表盘**：\n  {base}?table=blk111\n"
            f"- **Apps 跟踪表**：\n  {base}?table=tbl111&view=vew1\n"
            f"- **总览视图**：\n  {base}?table=tbl111&view=vew2"
        )
        rendered = render_artifacts(collect_artifacts(text, "history/antigravity/example"))
        self.assertIn("表格 0 个 · 仪表盘 1 个", rendered)
        self.assertIn("明确更新** · 表格 1 个", rendered)

    def test_report_file_uri_is_an_artifact(self):
        text = "已生成 [报告](file:///Users/example/output/%E6%8A%A5%E5%91%8A.md)。"
        rows = collect_artifacts(text, "history/dsh/example")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].destination, "/Users/example/output/报告.md")
        self.assertEqual(rows[0].action, "创建")

    def test_third_party_only_reference_pending_and_failed_are_citations(self):
        url = "https://gitee.work/xly-poc/_code/apps/-/pull_requests/991"
        scenarios = (
            f"同事已经创建了 [PR 991]({url})，这次仅在报告中引用。",
            f"同事创建了 [PR 991]({url})。",
            f"仅引用 [PR 991]({url})。",
            f"待创建 [PR 991]({url})。",
            f"创建失败 [PR 991]({url})。",
            f"未能创建 [PR 991]({url})。",
        )
        for text in scenarios:
            with self.subTest(text=text):
                rows = collect_artifacts(text, "history/codex/example")
                self.assertEqual([row.action for row in rows], ["引用"])

    def test_explicit_own_creation_and_update_keep_default_summary(self):
        doc = "https://x.feishu.cn/docx/abc"
        base = "https://x.feishu.cn/base/abcd?table=tbl111"
        rows = collect_artifacts(
            f"我已创建 [设计文档]({doc})。\n我更新了 [跟踪表]({base})。",
            "history/codex/example",
        )
        self.assertEqual([row.action for row in rows], ["创建", "更新"])
        rendered = render_artifacts(rows)
        self.assertIn("**会话中明确记录创建且有地址**", rendered)
        self.assertIn("**明确更新** · 表格 1 个", rendered)

    def test_same_sentence_keeps_third_party_link_out_of_own_action(self):
        cited = "https://gitee.work/a/b/pull_requests/991"
        mine = "https://gitee.work/a/b/pull_requests/992"
        rows = collect_artifacts(
            f"同事创建了 [PR 991]({cited})，我创建了 [PR 992]({mine})。",
            "history/codex/example",
        )
        self.assertEqual([row.action for row in rows], ["引用", "创建"])

    def test_list_intro_does_not_leak_across_a_blank_line(self):
        base = "https://x.feishu.cn/base/abcd?table=blk999"
        rows = collect_artifacts(
            f"已新建了 1 个总览仪表盘。\n\n- **历史看板参考**：\n  {base}",
            "history/codex/example",
        )
        self.assertEqual([row.action for row in rows], ["引用"])

    def test_url_dedup_prefers_the_strongest_action(self):
        url = "https://gitee.work/a/b/pull_requests/991"
        rows = collect_artifacts(
            f"这次仅引用 [PR 991]({url})。\n我已创建 [同一个 PR]({url})。",
            "history/codex/example",
        )
        rendered = render_artifacts(rows)
        self.assertEqual(rendered.count(url), 1)
        self.assertIn("PR 1 个", rendered)
