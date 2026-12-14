import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from amem import evidence


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name) / "vault"
        self.repo.mkdir()
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE source (
                path TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, project TEXT NOT NULL,
                source_day TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'pending',
                attempts INTEGER NOT NULL DEFAULT 0, next_offset INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE fact (
                id INTEGER PRIMARY KEY, path TEXT NOT NULL, summary TEXT NOT NULL,
                keywords TEXT NOT NULL, evidence TEXT NOT NULL
            );
            CREATE TABLE evaluation_skip (
                path TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, project TEXT NOT NULL,
                reason TEXT NOT NULL, rule TEXT NOT NULL, skipped_at TEXT NOT NULL
            );
            CREATE TABLE manual_batch_disposition (
                path TEXT NOT NULL, fingerprint TEXT NOT NULL,
                applied_state TEXT NOT NULL, PRIMARY KEY(path,fingerprint)
            );
        """)
        evidence.ensure(self.db)
        environment = patch.dict(os.environ, {
            "AMEM_EVALUATION_ISOLATION": "1",
            "AMEM_EVALUATION_DATASETS": "",
            "AMEM_EVALUATION_EXCLUDED_SOURCES": "",
        })
        environment.start()
        self.addCleanup(environment.stop)

    def source(self, name="history/agent/source.md", quote="同步开关默认关闭。",
               body=None, project="demo", state="extracted"):
        relative = f"history/agent/{name}.md" if "/" not in name else name
        target = self.repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        raw = (quote if body is None else body).encode("utf-8")
        target.write_bytes(raw)
        fingerprint = hashlib.sha256(raw).hexdigest()
        self.db.execute(
            """INSERT INTO source(path,fingerprint,project,source_day,state)
               VALUES(?,?,?,?,?)
               ON CONFLICT(path) DO UPDATE SET fingerprint=excluded.fingerprint,
                   project=excluded.project,state=excluded.state""",
            (relative, fingerprint, project, "2026-12-14", state),
        )
        return relative, fingerprint, quote

    def fact(self, name="legacy", summary="旧正式结论", quote="旧事实的逐字证据。",
             keywords="旧事实 同步", project="demo", state="extracted"):
        source = self.source(name, quote, project=project, state=state)
        cursor = self.db.execute(
            "INSERT INTO fact(path,summary,keywords,evidence) VALUES(?,?,?,?)",
            (source[0], summary, keywords, quote),
        )
        return source + (cursor.lastrowid,)

    def publish(self, source, **overrides):
        options = {
            "path": source[0], "summary": "同步开关默认关闭。",
            "keywords": ["同步", "开关"], "evidence": source[2],
            "dimension": "configuration", "version": "rules-v1", "batch_id": "batch-1",
        }
        options.update(overrides)
        return evidence.publish(self.db, self.repo, **options)

    def documents(self):
        return list(evidence.documents(self.db, self.repo))

    def test_ensure_is_incremental_idempotent_and_preserves_legacy_fact(self):
        self.fact()
        old_fact = self.db.execute("SELECT * FROM fact").fetchone()
        names = lambda: {
            row[0] for row in self.db.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table','index')"
            )
        }
        before = names()
        evidence.ensure(self.db)
        evidence.ensure(self.db)
        self.assertEqual(names(), before)
        self.assertEqual(tuple(self.db.execute("SELECT * FROM fact").fetchone()), tuple(old_fact))

    def test_publish_returns_stable_id_and_verified_document_offsets(self):
        quote = "数据库检查点完成之后才恢复读取。"
        source = self.source("offsets", quote, body="前缀甲乙\n" + quote + "\n后缀")
        first = self.publish(source, summary=quote, evidence=quote)
        second = self.publish(
            source, path=self.repo / source[0], summary=quote, evidence=quote, batch_id="batch-2",
        )
        self.assertIsInstance(first, str)
        self.assertEqual(first, second)
        docs = self.documents()
        self.assertEqual(len(docs), 1)
        document = docs[0]
        self.assertEqual(set(document), {
            "id", "path", "project", "summary", "tags", "quote", "dimension",
            "version", "fingerprint", "start", "end", "knowledge_id",
        })
        self.assertEqual(document["path"], source[0])
        self.assertEqual(document["project"], "demo")
        self.assertEqual(document["summary"], quote)
        self.assertEqual(document["tags"], ["同步", "开关"])
        self.assertEqual(document["quote"], quote)
        self.assertEqual(document["dimension"], "configuration")
        self.assertEqual(document["version"], "rules-v1")
        self.assertEqual(document["fingerprint"], source[1])
        self.assertEqual(document["start"], len("前缀甲乙\n"))
        self.assertEqual(document["end"], len("前缀甲乙\n") + len(quote))
        self.assertEqual(document["knowledge_id"], first)
        self.assertEqual(self.db.execute("SELECT count(*) FROM evidence").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM knowledge_evidence").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM knowledge_batch").fetchone()[0], 2)

    def test_same_evidence_has_many_knowledge_and_knowledge_appends_cross_source(self):
        first_source = self.source("shared", "同一段原始证据支持两个结论。")
        first = self.publish(first_source, summary="同段第一结论")
        second = self.publish(first_source, summary="同段第二结论", knowledge_id=None)
        self.assertNotEqual(first, second)
        other_source = self.source("independent", "另一来源复核了同一结论。")
        appended = self.publish(
            other_source, summary="同段第一结论", evidence=other_source[2], knowledge_id=first,
        )
        self.assertEqual(appended, first)
        docs = self.documents()
        self.assertEqual(len(docs), 3)
        self.assertEqual({item["knowledge_id"] for item in docs}, {first, second})
        self.assertEqual(len([item for item in docs if item["knowledge_id"] == first]), 2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM evidence").fetchone()[0], 2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM knowledge_evidence").fetchone()[0], 3)

    def test_ambiguous_missing_or_stale_evidence_is_rejected_without_partial_knowledge(self):
        duplicate = self.source("duplicate", "重复摘录", body="重复摘录\n重复摘录")
        with self.assertRaisesRegex(ValueError, "唯一"):
            self.publish(duplicate, summary="摘要", evidence="重复摘录")
        self.assertEqual(self.db.execute("SELECT count(*) FROM knowledge").fetchone()[0], 0)
        with self.assertRaises(ValueError):
            self.publish(duplicate, summary="摘要", evidence="不存在的摘录")
        stale = self.source("stale", "原始证据")
        self.repo.joinpath(stale[0]).write_text("原始证据已经变化", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.publish(stale)
        self.assertEqual(self.documents(), [])

    def test_changed_version_waits_for_manual_new_and_keeps_superseded_history(self):
        source = self.source("versions", "版本一的原文证据。")
        knowledge_id = self.publish(source, summary="第一版本结论")
        candidate_id = self.publish(
            source, summary="第二版本结论", version="rules-v2", batch_id="batch-2",
            knowledge_id=knowledge_id,
        )
        self.assertEqual(candidate_id, knowledge_id)
        case = self.db.execute("SELECT * FROM knowledge_conflict").fetchone()
        self.assertEqual(case["state"], "candidate")
        self.assertEqual([item["summary"] for item in self.documents()], ["第一版本结论"])
        self.assertEqual(evidence.decide(self.db, case["case_id"], "new"), "new")
        self.assertEqual([item["summary"] for item in self.documents()], ["第二版本结论"])
        versions = self.db.execute(
            "SELECT state,superseded_by FROM knowledge_version ORDER BY rowid"
        ).fetchall()
        self.assertEqual([row["state"] for row in versions], ["superseded", "active"])
        self.assertEqual(versions[0]["superseded_by"], case["candidate_version_id"])
        with self.assertRaises(ValueError):
            evidence.decide(self.db, case["case_id"], "old")

    def test_manual_old_and_both_do_not_silently_replace_current(self):
        source = self.source("both", "同一证据")
        first = self.publish(source, summary="旧结论")
        self.publish(source, summary="候选结论", knowledge_id=first)
        case = self.db.execute("SELECT case_id FROM knowledge_conflict").fetchone()[0]
        evidence.decide(self.db, case, "both")
        self.assertEqual({item["summary"] for item in self.documents()}, {"旧结论", "候选结论"})
        self.publish(source, summary="不要候选", knowledge_id=first)
        next_case = self.db.execute(
            "SELECT case_id FROM knowledge_conflict WHERE state='candidate'"
        ).fetchone()[0]
        evidence.decide(self.db, next_case, "old")
        self.assertEqual({item["summary"] for item in self.documents()}, {"旧结论", "候选结论"})
        rejected = self.db.execute(
            "SELECT state FROM knowledge_version WHERE summary='不要候选'"
        ).fetchone()[0]
        self.assertEqual(rejected, "rejected")

    def test_publish_and_decision_leave_commit_to_caller(self):
        source = self.source("transaction", "事务外原文")
        evidence.ensure(self.db)
        self.db.commit()
        self.publish(source, summary="应该可以回滚")
        self.db.rollback()
        self.assertEqual(self.documents(), [])
        first = self.publish(source, summary="旧版本")
        self.publish(source, summary="候选版本", knowledge_id=first)
        self.db.commit()
        case = self.db.execute("SELECT case_id FROM knowledge_conflict").fetchone()[0]
        evidence.decide(self.db, case, "new")
        self.db.rollback()
        self.assertEqual([item["summary"] for item in self.documents()], ["旧版本"])

    def test_legacy_sync_is_idempotent_shared_evidence_and_never_calls_model(self):
        first = self.fact("legacy-a", "旧结论甲", "同段旧事实证据。")
        self.db.execute(
            "INSERT INTO fact(path,summary,keywords,evidence) VALUES(?,?,?,?)",
            (first[0], "旧结论乙", "旧事实 另一标签", first[2]),
        )
        with patch("amem.knowledge.complete_json", side_effect=AssertionError("model called")), \
             patch("amem.knowledge._extract", side_effect=AssertionError("extract called")):
            self.assertEqual(evidence.sync(self.db, self.repo), {"active": 2, "invalid": 0, "deleted": 0})
            initial = self.documents()
            evidence.sync(self.db, self.repo)
            self.assertEqual(self.documents(), initial)
        self.assertEqual(len(initial), 2)
        self.assertEqual({item["summary"] for item in initial}, {"旧结论甲", "旧结论乙"})
        self.assertIsInstance(initial[0]["tags"], list)
        self.assertEqual(self.db.execute("SELECT count(*) FROM evidence").fetchone()[0], 1)
        self.assertEqual(len({item["knowledge_id"] for item in initial}), 2)

    def test_legacy_edit_and_delete_isolate_immediately_without_erasing_history(self):
        fact = self.fact("mutable", "修改前结论", "持续存在的原文证据。")
        fact_id = fact[3]
        evidence.sync(self.db, self.repo)
        original_id = self.documents()[0]["knowledge_id"]
        self.db.execute("UPDATE fact SET summary='修改后结论' WHERE id=?", (fact_id,))
        self.assertEqual(self.documents(), [])
        evidence.sync(self.db, self.repo)
        changed = self.documents()
        self.assertEqual([item["summary"] for item in changed], ["修改后结论"])
        self.assertEqual(changed[0]["knowledge_id"], original_id)
        self.db.execute("DELETE FROM fact WHERE id=?", (fact_id,))
        self.assertEqual(self.documents(), [])
        evidence.sync(self.db, self.repo)
        self.assertEqual(self.documents(), [])
        self.assertEqual(
            self.db.execute("SELECT state FROM legacy_fact_state WHERE fact_id=?", (fact_id,)).fetchone()[0],
            "deleted",
        )
        self.assertEqual(self.db.execute("SELECT count(*) FROM knowledge_version").fetchone()[0], 2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM evidence").fetchone()[0], 1)

    def test_legacy_project_change_replaces_scope_without_changing_knowledge_id(self):
        fact = self.fact("project-change", "项目内结论", "项目内逐字证据。")
        evidence.sync(self.db, self.repo)
        original = self.documents()[0]
        self.db.execute(
            "UPDATE source SET project='other' WHERE path=?", (fact[0],),
        )
        self.assertEqual(self.documents(), [])
        evidence.sync(self.db, self.repo)
        moved = self.documents()
        self.assertEqual([item["project"] for item in moved], ["other"])
        self.assertEqual(moved[0]["knowledge_id"], original["knowledge_id"])
        states = self.db.execute(
            "SELECT state FROM knowledge_version WHERE knowledge_id=? ORDER BY rowid",
            (original["knowledge_id"],),
        ).fetchall()
        self.assertEqual([row[0] for row in states], ["superseded", "active"])

    def test_current_fingerprint_unique_quote_and_regular_file_are_rechecked_on_read(self):
        source = self.source("refresh", "原文没有改变时有效。")
        self.publish(source)
        self.repo.joinpath(source[0]).write_text("原文没有改变时有效。追加", encoding="utf-8")
        self.assertEqual(self.documents(), [])
        self.db.execute("UPDATE source SET fingerprint=? WHERE path=?", (
            hashlib.sha256(self.repo.joinpath(source[0]).read_bytes()).hexdigest(), source[0],
        ))
        evidence.sync(self.db, self.repo)
        self.assertEqual(self.documents(), [])
        safe = self.source("safe", "安全来源")
        alias = self.repo / "history/agent/alias.md"
        alias.symlink_to(self.repo / safe[0])
        self.db.execute(
            "INSERT INTO source(path,fingerprint,project,state) VALUES(?,?,?,'extracted')",
            ("history/agent/alias.md", safe[1], "demo"),
        )
        with self.assertRaises(ValueError):
            self.publish((alias.relative_to(self.repo).as_posix(), safe[1], safe[2]))

    def test_prepared_quarantined_evaluation_and_working_material_never_leak(self):
        pending = self.source("pending", "预备库来源", state="awaiting_exam")
        with self.assertRaises(ValueError):
            self.publish(pending)
        working = self.source("tasks/process.md", "任务材料")
        with self.assertRaises(ValueError):
            self.publish(working)
        source = self.source("guarded", "已经正式入库的结论。")
        self.publish(source)
        self.assertEqual(len(self.documents()), 1)
        self.db.execute("UPDATE source SET state='awaiting_exam' WHERE path=?", (source[0],))
        self.assertEqual(self.documents(), [])
        self.db.execute("UPDATE source SET state='extracted' WHERE path=?", (source[0],))
        with patch.dict(os.environ, {"AMEM_EVALUATION_EXCLUDED_SOURCES": source[0]}):
            self.assertEqual(self.documents(), [])
            with self.assertRaises(ValueError):
                self.publish(source)
        self.db.execute(
            "INSERT INTO evaluation_skip VALUES(?,?,?,?,?,datetime('now'))",
            (source[0], source[1], "demo", "evaluation_artifact", "evals/",),
        )
        self.assertEqual(self.documents(), [])
        self.db.execute("DELETE FROM evaluation_skip")
        self.db.execute(
            "INSERT INTO manual_batch_disposition VALUES(?,?,'review_quarantined')", source[:2],
        )
        self.assertEqual(self.documents(), [])

    def test_invalid_public_inputs_and_explicit_project_or_legacy_id_collision(self):
        source = self.source("validation", "合法原文")
        with self.assertRaises(ValueError):
            self.publish(source, keywords="同步")
        with self.assertRaises(ValueError):
            self.publish(source, evidence=["合法原文"])
        legacy = self.fact("reserved", "旧知识", "旧知识原文")
        evidence.sync(self.db, self.repo)
        legacy_id = self.db.execute(
            "SELECT knowledge_id FROM legacy_fact_state WHERE fact_id=?", (legacy[3],)
        ).fetchone()[0]
        with self.assertRaises(ValueError):
            self.publish(legacy, summary="手工覆盖", evidence=legacy[2], knowledge_id=legacy_id)
        other = self.source("other-project", "其他项目原文", project="other")
        published_id = self.publish(source)
        with self.assertRaises(ValueError):
            self.publish(other, evidence=other[2], knowledge_id=published_id)


if __name__ == "__main__":
    unittest.main()
