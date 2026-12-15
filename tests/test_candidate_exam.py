import copy
import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from amem.candidate_exam import (
    EXAM_RULES_VERSION,
    list_candidates,
    run_exam,
    valid_receipt,
)
from amem.candidate_stage import ensure_schema, stage_extracted
from amem.knowledge import _index


class CandidateExamTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.repo = self.root / "vault"
        self.repo.mkdir()
        self.db_path = self.repo / ".amem" / "knowledge.sqlite3"
        self.evidence = "蓝莓发布有 2 个阶段，仅适用于生产环境。"
        self.summary = "蓝莓发布包含 2 个阶段，且仅适用于生产环境。"
        self.source_text = "前置说明。\n" + self.evidence + "\n后续说明。\n"
        self.candidate = self._stage_candidate()

    def _stage_candidate(self, path="history/demo/release.md", summary=None, evidence=None,
                         text=None, project="demo"):
        source = self.repo / path
        source.parent.mkdir(parents=True, exist_ok=True)
        body = self.source_text if text is None else text
        source.write_text(body, encoding="utf-8")
        fingerprint = hashlib.sha256(source.read_bytes()).hexdigest()
        fact = {
            "summary": summary or self.summary,
            "keywords": "蓝莓 发布",
            "evidence": self.evidence if evidence is None else evidence,
        }
        with _index(self.repo) as db:
            ensure_schema(db)
            db.execute(
                "INSERT INTO source(path,fingerprint,project,source_day,state) VALUES(?,?,?,?,?)",
                (path, fingerprint, project, "2026-12-01", "awaiting_exam"),
            )
            row = db.execute("SELECT * FROM source WHERE path=?", (path,)).fetchone()
            stage_extracted(db, row, fact)
            saved = db.execute(
                "SELECT * FROM prepared_candidate WHERE source_path=?", (path,)
            ).fetchone()
            return {key: saved[key] for key in saved.keys()}

    def _completion(self, calls, *, question_patch=None, grading_patch=None,
                    on_grading=None, blind_error=None, blind_answer=None):
        question = {
            "id": "q1",
            "question": "蓝莓发布有几个阶段，适用于什么环境？",
            "answer": "2 个阶段，仅适用于生产环境",
            "evidence": self.evidence,
            "direction": "neutral",
            "number": "2 个阶段",
            "conditions": ["仅适用于生产环境"],
        }
        question.update(question_patch or {})
        grading = {
            "id": "q1",
            "answer_correct": True,
            "candidate_supported": True,
            "evidence": self.evidence,
            "direction": "neutral",
            "number": "2 个阶段",
            "conditions": ["仅适用于生产环境"],
            "reason": "",
        }
        grading.update(grading_patch or {})

        def complete(instruction, data):
            calls.append((instruction, copy.deepcopy(data)))
            if "独立命题人" in instruction:
                return {"questions": [dict(question)]}
            if "盲答考生" in instruction:
                if blind_error is not None:
                    raise blind_error
                return {"answers": [{"id": "q1", "answer": blind_answer or "2 个阶段，仅适用于生产环境"}]}
            if "独立判卷人" in instruction:
                if on_grading is not None:
                    on_grading()
                return {"passed": True, "results": [dict(grading)]}
            raise AssertionError("未知模型阶段")

        return complete

    def test_evolution_only_sends_scope_matching_trusted_evidence(self):
        from amem import evolution as evo
        other = self._stage_candidate(
            path="history/demo/chat.md",
            summary="蓝莓发布包含 99 个阶段，且仅适用于生产环境。",
            evidence="蓝莓发布有 99 个阶段，仅适用于生产环境。",
            text="聊天密标记：蓝莓发布有 99 个阶段，仅适用于生产环境。",
        )
        with _index(self.repo) as db:
            for row,value in ((self.candidate,"2"),(other,"99")):
                db.execute("INSERT INTO evolving_claim VALUES(?,?,?,?,?)",
                           (row["id"],"蓝莓发布","implementation:生产环境",value,0))
        calls = []
        refused = run_exam(self.repo,other["id"],completion=self._completion(calls))
        self.assertEqual(refused["outcome"],"pending_evidence")
        self.assertEqual(calls,[])
        with _index(self.repo) as db:
            db.execute("UPDATE source_trust SET kind='code', score=95 WHERE path=?",
                       (self.candidate["source_path"],))
        result = run_exam(self.repo,other["id"],completion=self._completion(calls))
        self.assertEqual(result["outcome"],"confirmed",result)
        self.assertEqual(calls,[])
        with _index(self.repo) as db:
            self.assertEqual(evo.bonus(db,"demo",other["id"]),0)
            self.assertEqual(evo.bonus(db,"demo",self.candidate["id"]),.05)

    def test_v2_rejects_wrong_blind_answers_despite_unanimous_grader(self):
        for answer in (
            "99 个阶段，仅适用于生产环境",
            "2 个步骤，仅适用于生产环境",
            "2 个阶段，仅适用于测试环境",
            "2 个阶段",
            "2 个阶段，不适用于生产环境",
        ):
            with self.subTest(answer=answer):
                result = run_exam(self.repo, self.candidate["id"], completion=self._completion([], blind_answer=answer))
                self.assertFalse(result["passed"])
                self.assertFalse(result["formal_written"])
                self.assertEqual(result["reason"], "invalid_grading_response")

    def test_v2_rejects_question_for_other_predicate_on_same_subject(self):
        for question in ("蓝莓发布允许谁审批？", "红豆回收有几个阶段，适用于什么环境？"):
            result = run_exam(self.repo, self.candidate["id"], completion=self._completion(
                [], question_patch={"question": question}
            ))
            self.assertFalse(result["passed"])
            self.assertEqual(result["reason"], "invalid_questioning_response")

    def test_v2_rejects_embedded_source_assertions_and_digit_fusion(self):
        from amem.candidate_exam import _claim_canonical, _claim_contract, _source_has_unique_claim
        observation = "蓝莓发布需要双人复核"
        contract = _claim_contract(observation, observation)
        for source in (
            "不是蓝莓发布需要双人复核，而是红豆回收需要双人复核。",
            "仅测试环境下，蓝莓发布需要双人复核。",
            "原文明确否定“蓝莓发布需要双人复核”这一说法。",
            "蓝莓发布需要双人复核？",
            "## 反例\n蓝莓发布需要双人复核",
            "```\n蓝莓发布需要双人复核\n```",
        ):
            self.assertFalse(_source_has_unique_claim(source, contract), source)
        self.assertNotEqual(_claim_canonical("1  2 个阶段"), _claim_canonical("12 个阶段"))

    def test_v2_unqualified_count_and_distinct_predicate(self):
        from amem.candidate_exam import _claim_contract
        claim = _claim_contract("发布流程有2个阶段", "发布流程有 2 个阶段。发布流程需要复核。")
        self.assertEqual(claim["question"], "发布流程有几个阶段？")
        self.assertEqual(claim["conditions"], [])

    def test_v2_cli_run_and_auto_batch_never_promote_wrong_blind_answer(self):
        import contextlib
        import io
        from unittest.mock import patch
        from amem.cli import main
        for verb in (["run", self.candidate["id"]], ["batch", "--auto-promote", "--limit", "1"]):
            with patch("amem.candidate_exam.complete_json", self._completion([], blind_answer="99 个阶段，仅适用于生产环境")):
                with contextlib.redirect_stdout(io.StringIO()):
                    main(["exam", *verb, "--memory-repo", str(self.repo), "--json"])
            with _index(self.repo) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM fact").fetchone()[0], 0)
            self.assertIsNone(self._valid_receipt())

    def _receipts(self, candidate_id=None):
        identifier = candidate_id or self.candidate["id"]
        with sqlite3.connect(self.db_path) as db:
            return db.execute(
                "SELECT id,outcome,reason,audit_json FROM candidate_exam_receipt "
                "WHERE candidate_id=? ORDER BY id", (identifier,)
            ).fetchall()

    def _valid_receipt(self, candidate=None):
        row = candidate or self.candidate
        with _index(self.repo) as db:
            current = db.execute(
                "SELECT * FROM prepared_candidate WHERE id=?", (row["id"],)
            ).fetchone()
            return valid_receipt(db, current, repo=self.repo)

    def test_empty_index_has_no_candidates(self):
        empty = self.root / "empty-vault"
        empty.mkdir()
        with _index(empty):
            pass
        self.assertEqual(list_candidates(empty), [])

    def test_three_independent_calls_pass_without_formal_writes(self):
        calls = []
        result = run_exam(
            self.repo, self.candidate["id"],
            completion=self._completion(calls, grading_patch={"reason": "api_key=unit-test-secret"}),
        )

        self.assertTrue(result["passed"], result)
        self.assertEqual(result["rules_version"], EXAM_RULES_VERSION)
        self.assertEqual(result["source_fingerprint"], self.candidate["fingerprint"])
        self.assertEqual(len(calls), 3)
        blind = calls[1][1]
        self.assertEqual(set(blind), {"questions", "source"})
        self.assertEqual(set(blind["questions"][0]), {"id", "question"})
        self.assertNotIn(self.candidate["summary"], json.dumps(blind, ensure_ascii=False))
        self.assertNotIn("answer", blind["questions"][0])
        self.assertNotIn("evidence", blind["questions"][0])
        self.assertIsNotNone(self._valid_receipt())
        self.assertFalse(result["promoted"])
        self.assertFalse(result["formal_written"])
        audit_text = json.dumps(result["audit"], ensure_ascii=False)
        self.assertNotIn(self.candidate["summary"], audit_text)
        self.assertNotIn(self.source_text, audit_text)
        self.assertNotIn("unit-test-secret", audit_text)
        self.assertIn("[REDACTED]", audit_text)
        self.assertEqual(result["audit"]["items"][0]["question"], "蓝莓发布有几个阶段，适用于什么环境？")
        self.assertIn("blind_answer", result["audit"]["items"][0])
        with sqlite3.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM fact").fetchone()[0], 0)
            self.assertEqual(db.execute(
                "SELECT status FROM prepared_candidate WHERE id=?", (self.candidate["id"],)
            ).fetchone()[0], "awaiting_exam")
        self.assertFalse((self.repo / "knowledge").exists())
        listed = list_candidates(self.repo, project="demo")
        self.assertEqual(len(listed), 1)
        self.assertTrue(listed[0]["valid_pass"])
        self.assertEqual(listed[0]["latest_outcome"], "passed")

    def test_submission_missing_citation_and_working_material_require_human_review(self):
        submission_id = "s" * 64
        with _index(self.repo) as db:
            ensure_schema(db)
            db.execute(
                """INSERT INTO prepared_candidate
                   (id,origin,identity_key,project,summary,evidence,payload,status,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (submission_id, "submission", "submission-key", "demo", "未核实提交", "[]", "{}",
                 "awaiting_exam", "2026-12-01T00:00:00+00:00"),
            )
        working = self._stage_candidate(path="tasks/work.md")
        missing = self._stage_candidate(path="history/demo/missing.md")
        with sqlite3.connect(self.db_path) as db:
            db.execute("UPDATE prepared_candidate SET evidence='' WHERE id=?", (missing["id"],))
        completion = Mock(side_effect=AssertionError("人工复核不得调用模型"))

        submission = run_exam(self.repo, submission_id, completion=completion)
        work = run_exam(self.repo, working["id"], completion=completion)
        absent = run_exam(self.repo, missing["id"], completion=completion)

        self.assertEqual(submission["outcome"], "manual_review")
        self.assertEqual(submission["reason"], "submission_requires_manual_review")
        self.assertEqual(work["reason"], "working_material_requires_manual_review")
        self.assertEqual(absent["reason"], "missing_verbatim_evidence")
        self.assertFalse(any(item["passed"] for item in (submission, work, absent)))
        self.assertEqual(completion.call_count, 0)
        reasons = {item["id"]: item["review_reason"] for item in list_candidates(self.repo)}
        self.assertEqual(reasons[submission_id], "submission_requires_manual_review")
        self.assertEqual(reasons[working["id"]], "working_material_requires_manual_review")

    def test_stale_source_and_symlink_are_neither_read_nor_passed(self):
        completion = Mock(side_effect=AssertionError("无效来源不得调用模型"))
        source = self.repo / self.candidate["source_path"]
        source.write_text("来源已经改变", encoding="utf-8")
        stale = run_exam(self.repo, self.candidate["id"], completion=completion)
        self.assertEqual(stale["reason"], "source_fingerprint_mismatch")
        self.assertFalse(stale["passed"])

        linked = self._stage_candidate(path="history/demo/linked.md")
        link = self.repo / linked["source_path"]
        original = self.root / "outside.md"
        original.write_text(self.source_text, encoding="utf-8")
        link.unlink()
        link.symlink_to(original)
        escaped = run_exam(self.repo, linked["id"], completion=completion)

        self.assertEqual(escaped["outcome"], "manual_review")
        self.assertEqual(escaped["reason"], "source_symlink")
        self.assertFalse(escaped["passed"])
        self.assertEqual(completion.call_count, 0)
        self.assertIsNone(self._valid_receipt(linked))

    def test_grading_requires_literal_evidence_matching_number_conditions_and_explicit_pass(self):
        variants = (
            {"evidence": "原文不存在的引文"},
            {"number": "3 个阶段"},
            {"conditions": []},
            {"answer_correct": "true"},
            {"candidate_supported": False},
        )
        for patch in variants:
            with self.subTest(patch=patch):
                calls = []
                result = run_exam(
                    self.repo, self.candidate["id"],
                    completion=self._completion(calls, grading_patch=patch),
                )
                self.assertFalse(result["passed"], result)
                self.assertEqual(len(calls), 3)
                self.assertIsNone(self._valid_receipt())

        calls = []
        negative = run_exam(
            self.repo, self.candidate["id"],
            completion=lambda instruction, data: dict(
                self._completion(calls)(instruction, data), passed=False
            ) if "独立判卷人" in instruction else self._completion(calls)(instruction, data),
        )
        self.assertFalse(negative["passed"])
        self.assertEqual(negative["reason"], "not_explicit_pass")

    def test_question_copying_answer_stops_before_blind_answer(self):
        calls = []
        result = run_exam(
            self.repo, self.candidate["id"],
            completion=self._completion(calls, question_patch={
                "question": "蓝莓发布有 2 个阶段，仅适用于生产环境吗？",
            }),
        )

        self.assertFalse(result["passed"])
        self.assertEqual(result["reason"], "invalid_questioning_response")
        self.assertEqual(len(calls), 1)
        self.assertIsNone(self._valid_receipt())

    def test_valid_receipt_rechecks_current_source_registration(self):
        result = run_exam(self.repo, self.candidate["id"], completion=self._completion([]))
        self.assertTrue(result["passed"])
        with sqlite3.connect(self.db_path) as db:
            db.execute("UPDATE source SET fingerprint=? WHERE path=?",
                       ("0" * 64, self.candidate["source_path"]))
        self.assertIsNone(self._valid_receipt())
        with sqlite3.connect(self.db_path) as db:
            db.execute("UPDATE source SET fingerprint=?,state='review_quarantined' WHERE path=?",
                       (self.candidate["fingerprint"], self.candidate["source_path"]))
        self.assertIsNone(self._valid_receipt())
        with sqlite3.connect(self.db_path) as db:
            db.execute("UPDATE source SET state='awaiting_exam' WHERE path=?",
                       (self.candidate["source_path"],))
        self.assertIsNotNone(self._valid_receipt())

    def test_latest_failure_supersedes_old_pass_and_promoted_candidate_can_reexam(self):
        first = run_exam(self.repo, self.candidate["id"], completion=self._completion([]))
        self.assertTrue(first["passed"])
        self.assertIsNotNone(self._valid_receipt())

        second = run_exam(
            self.repo, self.candidate["id"],
            completion=self._completion([], grading_patch={"answer_correct": False}),
        )
        self.assertFalse(second["passed"])
        self.assertIsNone(self._valid_receipt())
        self.assertEqual(len(self._receipts()), 2)

        with sqlite3.connect(self.db_path) as db:
            db.execute("UPDATE prepared_candidate SET status='promoted' WHERE id=?",
                       (self.candidate["id"],))
            db.execute("UPDATE source SET state='extracted' WHERE path=?",
                       (self.candidate["source_path"],))
        third = run_exam(self.repo, self.candidate["id"], completion=self._completion([]))

        self.assertTrue(third["passed"], third)
        current = dict(self.candidate, status="promoted")
        self.assertIsNotNone(self._valid_receipt(current))
        self.assertEqual([row[1] for row in self._receipts()], ["passed", "failed", "passed"])
        listed = list_candidates(self.repo, include_promoted=True)
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["status"], "promoted")
        self.assertTrue(listed[0]["valid_pass"])

    def test_writeback_recheck_rejects_candidate_changed_during_model_call(self):
        def change_candidate():
            with sqlite3.connect(self.db_path, timeout=0.2) as db:
                changed = db.execute(
                    "UPDATE prepared_candidate SET summary='考试期间被替换' WHERE id=?",
                    (self.candidate["id"],),
                ).rowcount
                self.assertEqual(changed, 1)

        result = run_exam(
            self.repo, self.candidate["id"],
            completion=self._completion([], on_grading=change_candidate),
        )

        self.assertFalse(result["passed"])
        self.assertEqual(result["reason"], "writeback_recheck_failed")
        self.assertFalse(result["audit"]["writeback_rechecked"])
        self.assertIsNone(self._valid_receipt())

    def test_timeout_is_failed_history_not_a_pass(self):
        calls = []
        result = run_exam(
            self.repo, self.candidate["id"],
            completion=self._completion(calls, blind_error=TimeoutError("synthetic timeout")),
        )

        self.assertFalse(result["passed"])
        self.assertEqual(result["reason"], "blind_answer_timeout")
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(self._receipts()), 1)
        self.assertIsNone(self._valid_receipt())


if __name__ == "__main__":
    unittest.main()
