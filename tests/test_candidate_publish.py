from amem.candidate_exam import _claim_contract
import copy
import hashlib
import json
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from amem.candidate_exam import run_exam
import amem.candidate_publish as publication
from amem.candidate_publish import promote_candidate, revoke_candidate_fact
from amem.candidate_stage import ensure_schema, stage_extracted
from amem.conflicts import decide
from amem.knowledge import _index, _render_facts, find_knowledge
from amem.prepared_lookup import find_prepared


class CandidatePublishTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name).resolve() / "vault"
        self.repo.mkdir()
        self.db_path = self.repo / ".amem" / "knowledge.sqlite3"
        self.evidence = "蓝莓发布有 2 个阶段，仅适用于生产环境。"
        self.summary = "蓝莓发布包含 2 个阶段，且仅适用于生产环境。"
        self.other_evidence = "红豆回收有 3 个步骤，仅适用于测试环境。"
        self.other_summary = "红豆回收包含 3 个步骤，且仅适用于测试环境。"
        self.source_text = "前置说明。\n" + self.evidence + "\n" + self.other_evidence + "\n"
        self.candidate = self._stage_candidate()
        self.manual_text = "# 人工笔记\n\n- 这条手工知识不得被候选晋级改动。\n"

    def _stage_candidate(self, path="history/demo/blueberry.md", summary=None,
                         evidence=None, text=None, project="demo"):
        source = self.repo / path
        source.parent.mkdir(parents=True, exist_ok=True)
        body = self.source_text if text is None else text
        if not source.exists() or text is not None:
            source.write_text(body, encoding="utf-8")
        fingerprint = hashlib.sha256(source.read_bytes()).hexdigest()
        fact = {
            "summary": summary or self.summary,
            "keywords": "红豆 回收" if summary == self.other_summary else "蓝莓 发布",
            "evidence": self.evidence if evidence is None else evidence,
        }
        if summary == self.other_summary:
            fact["keywords"] = "红豆 回收"
        elif path.endswith("policy.md"):
            fact["keywords"] = "导出 接口"
        with _index(self.repo) as db:
            ensure_schema(db)
            db.execute(
                """INSERT INTO source(path,fingerprint,project,source_day,state)
                   VALUES(?,?,?,?,?) ON CONFLICT(path) DO NOTHING""",
                (path, fingerprint, project, "2026-12-01", "awaiting_exam"),
            )
            row = db.execute("SELECT * FROM source WHERE path=?", (path,)).fetchone()
            self.assertEqual(row["fingerprint"], fingerprint)
            stage_extracted(db, row, fact)
            saved = db.execute(
                """SELECT * FROM prepared_candidate
                   WHERE source_path=? AND summary=? ORDER BY created_at DESC LIMIT 1""",
                (path, fact["summary"]),
            ).fetchone()
            return {key: saved[key] for key in saved.keys()}

    def _completion(self, candidate, *, passed=True):
        contract = _claim_contract(candidate["summary"], candidate["evidence"])
        question = {
            "id": "q1",
            "question": contract["question"],
            "answer": candidate["evidence"],
            "evidence": candidate["evidence"],
            "direction": contract["direction"],
            "number": contract["number_literal"],
            "conditions": contract["conditions"],
        }
        grading = {
            "id": "q1",
            "answer_correct": passed,
            "candidate_supported": True,
            "evidence": candidate["evidence"],
            "direction": contract["direction"],
            "number": contract["number_literal"],
            "conditions": contract["conditions"],
            "reason": "",
        }

        def complete(instruction, data):
            data = copy.deepcopy(data)
            if "独立命题人" in instruction:
                self.assertEqual(data["candidate_summary"], candidate["summary"])
                return {"questions": [question]}
            if "盲答考生" in instruction:
                self.assertEqual(set(data), {"questions", "source"})
                return {"answers": [{"id": "q1", "answer": candidate["evidence"]}]}
            if "独立判卷人" in instruction:
                return {"passed": passed, "results": [grading]}
            raise AssertionError("未知模型阶段")

        return complete

    def _pass_exam(self, candidate=None, *, passed=True):
        row = candidate or self.candidate
        result = run_exam(self.repo, row["id"], completion=self._completion(row, passed=passed))
        self.assertEqual(result["passed"], passed, result)
        return result

    def _partially_promoted(self):
        other = self._stage_candidate(summary=self.other_summary, evidence=self.other_evidence)
        self._pass_exam()
        first = promote_candidate(self.repo, self.candidate["id"])
        self.assertTrue(first["promoted"], first)
        self._pass_exam(other)
        return other, first

    def _two_promoted(self):
        other, first = self._partially_promoted()
        second = promote_candidate(self.repo, other["id"])
        self.assertTrue(second["promoted"], second)
        return first, second

    def test_search_legacy_pass_does_not_certify_without_new_adjudication(self):
        from amem import index_service, knowledge

        self._pass_exam()
        result = promote_candidate(self.repo, self.candidate["id"])
        self.assertTrue(result["promoted"], result)
        _, items = index_service._prepare_documents(self.repo, seal=True)
        item = next(row for row in items if row["path"] == self.candidate["source_path"])
        hit = dict(item, match_field="keyword", es_score=2.0)
        with (patch("amem.elastic.enabled", return_value=True),
              patch("amem.elastic.search_ranked", return_value=[hit]),
              patch("amem.candidate_exam._read_regular_source", side_effect=AssertionError("query opened original"))):
            result = index_service.search_ranked_index(self.repo, "蓝莓", project="demo")
            self.assertFalse(result[0]["certified"])
            self.assertAlmostEqual(result[0]["score"], 2.0)
            self.assertEqual(result[0]["es_score"], 2.0)
        self._pass_exam(passed=False)
        with knowledge._read_index(self.repo) as db:
            result = index_service._exam_certified_docs(db, (item["id"],))
        self.assertEqual(result, set())

    def test_only_latest_pass_and_current_original_can_publish(self):
        denied = promote_candidate(self.repo, self.candidate["id"])
        self.assertFalse(denied["promoted"])
        self.assertEqual(denied["reason"], "latest_exam_not_valid")
        with self.assertRaises(TypeError):
            promote_candidate(self.repo, self.candidate["id"], verdict="passed")

        self._pass_exam()
        source = self.repo / self.candidate["source_path"]
        original = source.read_bytes()
        source.write_bytes(original + "来源变更\n".encode("utf-8"))
        stale = promote_candidate(self.repo, self.candidate["id"])
        self.assertEqual(stale["reason"], "latest_exam_not_valid")
        source.write_bytes(original)
        self._pass_exam(passed=False)
        failed = promote_candidate(self.repo, self.candidate["id"])
        self.assertEqual(failed["latest_outcome"], "failed")
        self.assertFalse(failed["promoted"])
        with sqlite3.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM fact").fetchone()[0], 0)
            self.assertEqual(db.execute(
                "SELECT status FROM prepared_candidate WHERE id=?", (self.candidate["id"],)
            ).fetchone()[0], "awaiting_exam")
            self.assertEqual(db.execute("SELECT state FROM source").fetchone()[0], "awaiting_exam")
        self.assertFalse((self.repo / "knowledge").exists())

    def test_partial_publish_exam_continuation_fts_and_idempotency(self):
        other, first = self._partially_promoted()
        self.assertTrue(first["formal_written"])
        self.assertTrue(first["fts_indexed"])
        with sqlite3.connect(self.db_path) as db:
            facts = db.execute("SELECT id,summary FROM fact ORDER BY id").fetchall()
            self.assertEqual([(row[0], row[1]) for row in facts], [(first["fact_id"], self.summary)])
            fts = db.execute("SELECT rowid FROM fact_fts WHERE fact_fts MATCH '蓝莓发布'").fetchall()
            self.assertEqual([row[0] for row in fts], [first["fact_id"]])
            self.assertEqual(db.execute("SELECT state FROM source").fetchone()[0], "extracted")
            self.assertEqual(db.execute(
                "SELECT status FROM prepared_candidate WHERE id=?", (other["id"],)
            ).fetchone()[0], "awaiting_exam")
        projection = self.repo / first["note_path"]
        self.assertIn(self.summary, projection.read_text(encoding="utf-8"))
        self.assertNotIn(self.other_summary, projection.read_text(encoding="utf-8"))
        self.assertEqual(find_prepared(self.repo, "红豆回收", "demo", 5), [])
        self.assertEqual([row["summary"] for row in find_knowledge(
            self.repo, "蓝莓 发布", "demo", 5, read_only=True
        )], [self.summary])

        second = promote_candidate(self.repo, other["id"])
        self.assertTrue(second["promoted"], second)
        repeated = promote_candidate(self.repo, other["id"])
        self.assertTrue(repeated["promoted"])
        self.assertTrue(repeated["idempotent"])
        self.assertFalse(repeated["formal_written"])
        self.assertEqual(repeated["fact_id"], second["fact_id"])
        with sqlite3.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM fact").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM candidate_publication_audit").fetchone()[0], 2)

    def test_revoke_deletes_only_candidate_fact_and_records_audit(self):
        first, second = self._two_promoted()
        manual = self.repo / "projects" / "manual.md"
        manual.parent.mkdir(parents=True)
        manual.write_text(self.manual_text, encoding="utf-8")
        revoked = revoke_candidate_fact(
            self.repo, self.candidate["id"], operator="reviewer-test", reason="new_exam_failed"
        )
        self.assertTrue(revoked["revoked"], revoked)
        self.assertTrue(revoked["fact_deleted"])
        self.assertEqual(manual.read_text(encoding="utf-8"), self.manual_text)
        with sqlite3.connect(self.db_path) as db:
            remaining = db.execute("SELECT id,summary FROM fact").fetchall()
            self.assertEqual([(row[0], row[1]) for row in remaining], [(second["fact_id"], self.other_summary)])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM fact_fts WHERE fact_fts MATCH '蓝莓发布'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT state FROM source").fetchone()[0], "extracted")
            self.assertEqual(db.execute(
                "SELECT status FROM prepared_candidate WHERE id=?", (self.candidate["id"],)
            ).fetchone()[0], "awaiting_exam")
            audits = db.execute(
                "SELECT action,reason,audit_json FROM candidate_publication_audit ORDER BY id"
            ).fetchall()
            self.assertEqual([row[0] for row in audits], ["promoted", "promoted", "revoked"])
            self.assertEqual(audits[-1][1], "new_exam_failed")
            self.assertNotIn("unit-test-secret", audits[-1][2])
        projection = (self.repo / first["note_path"]).read_text(encoding="utf-8")
        self.assertNotIn(self.summary, projection)
        self.assertIn(self.other_summary, projection)

        repeated = revoke_candidate_fact(self.repo, self.candidate["id"])
        self.assertTrue(repeated["revoked"])
        self.assertTrue(repeated["idempotent"])
        with sqlite3.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM fact").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM candidate_publication_audit").fetchone()[0], 3)

    def test_concurrent_replay_has_one_fact_and_one_audit(self):
        self._pass_exam()
        barrier = threading.Barrier(2)

        def replay():
            barrier.wait(timeout=5)
            return promote_candidate(self.repo, self.candidate["id"])

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: replay(), range(2)))
        self.assertTrue(all(result["promoted"] for result in results), results)
        self.assertEqual(sum(result["formal_written"] for result in results), 1)
        self.assertEqual(sum(result["idempotent"] for result in results), 1)
        self.assertEqual(len({result["fact_id"] for result in results}), 1)
        with sqlite3.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM fact").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM candidate_publication_audit").fetchone()[0], 1)

    def test_source_change_before_commit_restores_projection_and_candidate(self):
        self._pass_exam()
        synchronize = publication._sync_notes

        def change_source_after_projection(db, repo, before, journal):
            changes = synchronize(db, repo, before, journal)
            (self.repo / self.candidate["source_path"]).write_text(
                "提交前发生来源变化。", encoding="utf-8"
            )
            return changes

        with patch("amem.candidate_publish._sync_notes", side_effect=change_source_after_projection):
            rejected = promote_candidate(self.repo, self.candidate["id"])
        self.assertFalse(rejected["promoted"])
        self.assertEqual(rejected["reason"], "writeback_recheck_failed")
        self.assertEqual(rejected["candidate_status"], "awaiting_exam")
        with sqlite3.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM fact").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM candidate_publication").fetchone()[0], 0)
            self.assertEqual(db.execute(
                "SELECT status FROM prepared_candidate WHERE id=?", (self.candidate["id"],)
            ).fetchone()[0], "awaiting_exam")
        self.assertEqual(list((self.repo / "knowledge").rglob("*.md")), [])

    def test_pending_dispute_stays_candidate_and_legacy_decision_cannot_bypass_exam(self):
        old_source = self.repo / "history/demo/old.md"
        old_text = "导出接口要求用户登录。"
        old_source.parent.mkdir(parents=True, exist_ok=True)
        old_source.write_text(old_text, encoding="utf-8")
        old_fingerprint = hashlib.sha256(old_source.read_bytes()).hexdigest()
        with _index(self.repo) as db:
            db.execute(
                "INSERT INTO source(path,fingerprint,project,source_day,state) VALUES(?,?,?,?,?)",
                ("history/demo/old.md", old_fingerprint, "demo", "2026-12-01", "extracted"),
            )
            db.execute(
                "INSERT INTO fact(path,summary,keywords,evidence) VALUES(?,?,?,?)",
                ("history/demo/old.md", old_text, "导出 接口", old_text),
            )
            _render_facts(db, self.repo, "history/demo/old.md")
        contested_text = "导出接口不要求用户登录。"
        candidate = self._stage_candidate(
            path="history/demo/policy.md", summary=contested_text,
            evidence=contested_text, text=contested_text,
        )
        self._pass_exam(candidate)
        held = promote_candidate(self.repo, candidate["id"])
        self.assertFalse(held["promoted"], held)
        self.assertEqual(held["reason"], "pending_consistency_review")
        self.assertTrue(held["review_case_ids"])
        case_id = held["review_case_ids"][0]
        with sqlite3.connect(self.db_path) as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM fact WHERE path=?", (candidate["source_path"],)
            ).fetchone()[0], 0)
            self.assertEqual(db.execute(
                "SELECT status FROM prepared_candidate WHERE id=?", (candidate["id"],)
            ).fetchone()[0], "awaiting_exam")
            db.execute("UPDATE fact_review SET state='human' WHERE id=?", (case_id,))
        with self.assertRaises(sqlite3.IntegrityError):
            decide(self.repo, case_id, "new")
        with sqlite3.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM fact").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT summary FROM fact").fetchone()[0], old_text)
            self.assertEqual(db.execute(
                "SELECT status FROM prepared_candidate WHERE id=?", (candidate["id"],)
            ).fetchone()[0], "awaiting_exam")

    def test_manually_edited_projection_blocks_then_allows_clean_retry(self):
        self._pass_exam()
        published = promote_candidate(self.repo, self.candidate["id"])
        note = self.repo / published["note_path"]
        original = note.read_bytes()
        edited = original + b"\n- keep this manual annotation\n"
        note.write_bytes(edited)
        refused = revoke_candidate_fact(self.repo, self.candidate["id"])
        self.assertFalse(refused["revoked"])
        self.assertEqual(refused["reason"], "managed_note_changed")
        self.assertEqual(note.read_bytes(), edited)
        with sqlite3.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM fact").fetchone()[0], 1)
            self.assertEqual(db.execute(
                "SELECT status FROM prepared_candidate WHERE id=?", (self.candidate["id"],)
            ).fetchone()[0], "promoted")
        note.write_bytes(original)
        retried = revoke_candidate_fact(self.repo, self.candidate["id"])
        self.assertTrue(retried["revoked"], retried)
        self.assertFalse(note.exists())

    def test_projection_failure_rolls_back_database_and_can_retry(self):
        self._pass_exam()
        with patch("amem.candidate_publish.atomic_write_text", side_effect=OSError("synthetic write failure")):
            failed = promote_candidate(self.repo, self.candidate["id"])
        self.assertFalse(failed["promoted"])
        self.assertEqual(failed["reason"], "publication_rollback")
        self.assertEqual(failed["candidate_status"], "awaiting_exam")
        with sqlite3.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM fact").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT state FROM source").fetchone()[0], "awaiting_exam")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM candidate_publication").fetchone()[0], 0)
        self.assertFalse((self.repo / "knowledge").exists())
        recovered = promote_candidate(self.repo, self.candidate["id"])
        self.assertTrue(recovered["promoted"], recovered)
        self.assertEqual((self.repo / recovered["note_path"]).is_file(), True)

    def test_new_failure_does_not_reauthorize_then_withdrawal_allows_reexam(self):
        self._pass_exam()
        published = promote_candidate(self.repo, self.candidate["id"])
        self.assertTrue(published["promoted"], published)
        self._pass_exam(passed=False)
        denied = promote_candidate(self.repo, self.candidate["id"])
        self.assertFalse(denied["promoted"])
        self.assertEqual(denied["reason"], "latest_exam_not_valid")
        self.assertTrue(denied["withdrawal_required"])
        with sqlite3.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM fact").fetchone()[0], 1)
        withdrawn = revoke_candidate_fact(self.repo, self.candidate["id"])
        self.assertTrue(withdrawn["revoked"], withdrawn)
        self._pass_exam()
        republished = promote_candidate(self.repo, self.candidate["id"])
        self.assertTrue(republished["promoted"], republished)
        with sqlite3.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM fact").fetchone()[0], 1)
            self.assertEqual(db.execute(
                "SELECT state FROM candidate_publication WHERE candidate_id=?", (self.candidate["id"],)
            ).fetchone()[0], "published")


if __name__ == "__main__":
    unittest.main()
