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
