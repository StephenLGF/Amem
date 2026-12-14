import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from amem.conflicts import begin_refresh, decide, end_refresh, notify, review, screen
from amem.knowledge import _index, _render_facts, distill, find_knowledge, queue_sources


class Admission(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.repo = Path(t.name)
        self.old = "导出接口要求用户登录"
        self.new = "导出接口不要求用户登录"
        self.add("old", self.old)
        self.add("new", self.new)
        self.case = self.rows()[0]["id"]

    def add(self, name, text, project="demo"):
        """Construct a legacy review fixture, not a default-staged promotion.

        Modern extraction prepares candidates; direct publication also skips
        the legacy conflict screen. Seed its historical state explicitly so
        these tests keep exercising the real review, decide and callback code.
        """
        src = self.repo / (name + ".md")
        src.write_text(text, encoding="utf-8")
        queue_sources(self.repo, [(src, project)])
        with _index(self.repo) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM source WHERE path=?", (src.name,)).fetchone()
            fact = {"summary": text, "keywords": "导出 接口", "evidence": text}
            begin_refresh(db, row)
            admitted = screen(db, row, fact)
            if admitted:
                db.execute("INSERT INTO fact(path,summary,keywords,evidence) VALUES(?,?,?,?)",
                           (src.name, fact["summary"], fact["keywords"], fact["evidence"]))
            # The legacy review path expects a completed, non-skipped source
            # even when the new claim is held for a decision.
            db.execute("UPDATE source SET state='extracted',next_offset=? WHERE path=?",
                       (len(text), src.name))
            end_refresh(db, row)
            if admitted:
                _render_facts(db, self.repo, src.name)

    def rows(self):
        with _index(self.repo) as db:
            return db.execute("select * from fact_review order by rowid").fetchall()

    def facts(self):
        return {f["summary"] for f in find_knowledge(self.repo, "导出接口", "demo", 20)}

    def dispute(self):
        model = Mock(return_value={"relation":"conflict","reason":"登录要求矛盾"})
        self.assertEqual(review(self.repo, model), {"human":1})
        self.assertEqual(model.call_count, 2)

    def test_held_and_replaced(self):
        self.assertEqual(self.facts(), {self.old})
        self.dispute()
        self.assertEqual(self.facts(), {self.old})
        decide(self.repo, self.case, "new")
        self.assertEqual(self.facts(), {self.new})
        self.assertEqual(self.rows()[0]["state"], "superseded")
        notes = "".join(p.read_text() for p in self.repo.glob("knowledge/extracted/*.md"))
        self.assertNotIn(self.old, notes)
        self.assertIn(self.new, notes)
        with self.assertRaises(ValueError):
            decide(self.repo, self.case, "old")

    def test_retirement_preserves_manually_edited_projection(self):
        old_note, = self.repo.glob("knowledge/extracted/*.md")
        edited = old_note.read_bytes() + b"\n- keep this manual annotation\n"
        old_note.write_bytes(edited)
        self.dispute()
        decide(self.repo, self.case, "new")
        self.assertEqual(self.facts(), {self.new})
        self.assertEqual(old_note.read_bytes(), edited)

    def test_both(self):
        self.dispute()
        decide(self.repo, self.case, "both")
        self.assertEqual(self.facts(), {self.old, self.new})

    def test_old(self):
        self.dispute()
        decide(self.repo, self.case, "old")
        self.assertEqual(self.facts(), {self.old})

    def test_scoped(self):
        self.assertEqual(review(self.repo, lambda *_: {"relation":"scoped","reason":"分支不同"}),
                         {"compatible":1})
        self.assertEqual(self.facts(), {self.old, self.new})
        self.assertEqual(notify(self.repo, self.fail), 0)

    def test_retry_and_single_notice(self):
        self.assertEqual(review(self.repo, lambda *_: {}), {"retry":1})
        self.assertEqual(notify(self.repo, self.fail), 0)
        self.dispute()
        with self.assertRaises(RuntimeError):
            notify(self.repo, Mock(side_effect=RuntimeError()))
        send = Mock()
        self.assertEqual(notify(self.repo, send), 1)
        self.assertEqual(notify(self.repo, send), 0)
        send.assert_called_once()
        self.assertIn(self.case, send.call_args.args[0]["items"][0]["text"])
        self.assertNotIn("old.md", send.call_args.args[0]["items"][0]["text"])

    def test_stale(self):
        self.dispute()
        src = self.repo / "new.md"
        src.write_text("replacement")
        queue_sources(self.repo, [(src, "demo")])
        self.assertEqual(decide(self.repo, self.case, "new"), "stale")
        self.assertEqual(self.facts(), {self.old})

    def test_other_project(self):
        self.add("other", self.new, "other")
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(len(find_knowledge(self.repo, "导出接口", "other", 20)), 1)

    def test_same_path_protected_on_refresh(self):
        self.add("old", self.new)
        self.assertEqual(self.facts(), {self.old})
        same = [r for r in self.rows() if r["path"] == "old.md"]
        self.assertEqual(len(same), 1)
        review(self.repo, lambda *_: {"relation":"conflict","reason":"规则相反"})
        decide(self.repo, same[0]["id"], "new")
        self.assertEqual(self.facts(), {self.new})

    def test_source_changed_on_disk_after_notice(self):
        self.dispute()
        (self.repo / "new.md").write_text("changed")
        self.assertEqual(decide(self.repo, self.case, "new"), "stale")
        self.assertEqual(self.facts(), {self.old})

    def test_repeated_refresh_reindexes_keywords(self):
        src = self.repo / "old.md"
        src.write_text(self.old + "。")
        queue_sources(self.repo, [(src, "demo")])
        with patch.dict(os.environ, {"AMEM_PUBLISH_MODE": "direct"}), \
                patch("amem.knowledge.model_configured", return_value=True):
            distill(self.repo, completion=lambda *_: {"facts": [
                dict(summary=self.old, keywords=["exporter"], evidence=self.old)]})
        self.assertEqual(len(find_knowledge(self.repo, "exporter", "demo", 5)), 1)
        self.assertEqual(self.facts(), {self.old})

    def test_contested_fact_waits_for_all_pairs(self):
        self.dispute()
        decide(self.repo, self.case, "both")
        third = "导出接口需要管理员登录"
        self.add("third", third)
        self.dispute()
        key = self.rows()[-1]["id"]
        self.assertEqual(decide(self.repo, key, "new"), "candidate")
        self.assertEqual(self.facts(), {self.old, self.new})
        self.dispute()
        decide(self.repo, self.rows()[-1]["id"], "new")
        self.assertEqual(self.facts(), {third})

    def test_outdated_old_evidence_cannot_be_retired(self):
        self.dispute()
        (self.repo / "old.md").write_text("changed")
        with self.assertRaisesRegex(ValueError, "旧证据"):
            decide(self.repo, self.case, "new")
        self.assertEqual(self.facts(), {self.old})

    def test_unrelated_timeouts_and_test_reports_do_not_queue(self):
        from amem.conflicts import _related
        self.assertFalse(_related(
            {"summary":"执行进程设置 30 秒超时", "keywords":"执行 30 秒"},
            {"summary":"下载链接的内容上限为 1MB 与 30 秒", "keywords":"链接 30 秒"}))
        self.assertFalse(_related(
            {"summary":"离线测试结果为 13 个测试全部通过，两个新增文件均通过 Python 3.9 语法检查。",
             "keywords":"测试结果 13 tests passed Python 3.9 语法检查"},
            {"summary":"相关 36 项测试全部通过。", "keywords":"测试 36 项测试 全部通过"}))
