from amem.candidate_exam import _claim_contract
import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from amem.candidate_exam import run_exam
from amem.candidate_publish import promote_candidate
from amem.candidate_recheck import (
    recheck_candidate,
    run_due_rechecks,
    run_exam_batch,
    schedule_recheck,
    show_candidate,
)
from amem.candidate_stage import ensure_schema, stage_extracted
from amem.exam_cli import main as exam_main
from amem.knowledge import _index
from amem.maintenance import run_scheduled_rechecks


class FakeExamCompletion:
    """Local deterministic three-phase model; never performs network I/O."""

    def __init__(self, *, passed=True, blind_error=None):
        self.passed = passed
        self.blind_error = blind_error
        self.calls = []

    def __call__(self, instruction, data):
        self.calls.append((instruction, data))
        if "独立命题人" in instruction:
            evidence = data["candidate_evidence"]
            contract = _claim_contract(data["candidate_summary"], evidence)
            return {"questions": [{
                "id": "q1",
                "question": contract["question"],
                "answer": evidence,
                "evidence": evidence,
                "direction": contract["direction"],
                "number": "",
                "conditions": [],
            }]}
        if "盲答考生" in instruction:
            if self.blind_error is not None:
                raise self.blind_error
            return {"answers": [
                {"id": item["id"], "answer": next(line.strip() for line in data["source"].splitlines() if line.strip() and item["question"].split("什么", 1)[0] in line)}
                for item in data["questions"]
            ]}
        if "独立判卷人" in instruction:
            evidence = data["candidate_evidence"]
            contract = _claim_contract(data["candidate_summary"], evidence)
            return {"passed": self.passed, "results": [{
                "id": "q1",
                "answer_correct": self.passed,
                "candidate_supported": self.passed,
                "evidence": evidence,
                "direction": contract["direction"],
                "number": "",
                "conditions": [],
                "reason": "" if self.passed else "synthetic definitive failure",
            }]}
        raise AssertionError("unexpected model phase")


class CandidateRecheckTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name).resolve() / "vault"
        self.repo.mkdir()
        self.db_path = self.repo / ".amem" / "knowledge.sqlite3"
        self.counter = 0

    def _stage(self, *, evidence=None, path=None, text=None):
        self.counter += 1
        samples = (
            "蓝莓发布需要双人复核。",
            "红豆回收需要保留回滚方案。",
            "青梅缓存需要定期清理。",
            "白梨构建需要校验产物。",
        )
        evidence = evidence or samples[(self.counter - 1) % len(samples)]
        path = path or f"history/demo/fact-{self.counter}.md"
        source = self.repo / path
        source.parent.mkdir(parents=True, exist_ok=True)
        if not source.exists():
            source.write_text(text or ("前置。\n" + evidence + "\n"), encoding="utf-8")
        fingerprint = hashlib.sha256(source.read_bytes()).hexdigest()
        fact = {"summary": evidence, "keywords": f"{evidence[:2]} 规则{self.counter}", "evidence": evidence}
        with _index(self.repo) as db:
            ensure_schema(db)
            db.execute(
                "INSERT INTO source(path,fingerprint,project,source_day,state) "
                "VALUES(?,?,?,?,?) ON CONFLICT(path) DO NOTHING",
                (path, fingerprint, "demo", "2026-12-01", "awaiting_exam"),
            )
            source_row = db.execute("SELECT * FROM source WHERE path=?", (path,)).fetchone()
            stage_extracted(db, source_row, fact)
            row = db.execute(
                "SELECT * FROM prepared_candidate WHERE source_path=? AND summary=?",
                (path, evidence),
            ).fetchone()
            return {key: row[key] for key in row.keys()}

    def _pass(self, candidate):
        result = run_exam(self.repo, candidate["id"], completion=FakeExamCompletion())
        self.assertTrue(result["passed"], result)
        return result

    def _publish(self, candidate):
        self._pass(candidate)
        result = promote_candidate(self.repo, candidate["id"])
        self.assertTrue(result["promoted"], result)
        return result

    def _facts(self):
        with sqlite3.connect(self.db_path) as db:
            return db.execute("SELECT id,path,summary FROM fact ORDER BY id").fetchall()

    def _receipts(self, candidate_id):
        with sqlite3.connect(self.db_path) as db:
            return db.execute(
                "SELECT id,outcome,reason FROM candidate_exam_receipt "
                "WHERE candidate_id=? ORDER BY id", (candidate_id,),
            ).fetchall()

    def _invoke(self, argv, completion=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = exam_main(
                [*argv, "--memory-repo", str(self.repo), "--json"],
                completion=completion,
            )
        self.assertEqual(stderr.getvalue(), "")
        return code, json.loads(stdout.getvalue())

    def test_cli_run_list_and_show_are_non_promoting_and_auditable(self):
        candidate = self._stage()
        code, run = self._invoke(["run", candidate["id"]], FakeExamCompletion())
        self.assertEqual(code, 0)
        self.assertTrue(run["passed"])
        self.assertFalse(run["formal_written"])
        self.assertEqual(self._facts(), [])

        code, listed = self._invoke(["list"])
        self.assertEqual(code, 0)
        self.assertEqual(listed["count"], 1)
        row = listed["candidates"][0]
        self.assertTrue(row["receipt_matches_metadata"])
        self.assertEqual(row["queue_state"], "pass_recorded_unverified")
        self.assertIsNone(row["valid_pass"])
        self.assertFalse(row["source_verified"])
        code, shown = self._invoke(["show", candidate["id"]])
        self.assertEqual(code, 0)
        self.assertEqual(len(shown["receipts"]), 1)
        self.assertTrue(shown["valid_pass"])
        self.assertIsNone(shown["publication"])

    @patch.dict("os.environ", {"AMEM_LEGACY_EXAM": "1"})
    def test_cli_accepts_global_options_and_explicit_promote(self):
        candidate = self._stage()
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = exam_main(["--memory-repo", str(self.repo), "--json", "list"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout.getvalue())["count"], 1)
        self.assertEqual(self._invoke(["run", candidate["id"]], FakeExamCompletion())[0], 0)
        code, promoted = self._invoke(["promote", candidate["id"]])
        self.assertEqual(code, 0)
        self.assertTrue(promoted["promoted"])
        self.assertEqual(len(self._facts()), 1)
        replay = self._invoke(["promote", candidate["id"]])
        self.assertEqual(replay[0], 0)
        self.assertTrue(replay[1]["idempotent"])
        self.assertEqual(len(self._facts()), 1)

    def test_exam_is_discoverable_through_the_existing_cli_dispatcher(self):
        from amem.cli import main as root_main

        with patch("amem.exam_cli.main", return_value=0) as handler:
            self.assertEqual(root_main(["exam", "list", "--json"]), 0)
        handler.assert_called_once_with(["list", "--json"])

    def test_batch_limit_defaults_to_exam_only(self):
        candidates = [self._stage() for _ in range(3)]
        model = FakeExamCompletion()
        result = run_exam_batch(self.repo, limit=2, completion=model)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["selected"], 2)
        self.assertEqual(result["processed"], 2)
        self.assertEqual(result["promoted"], 0)
        self.assertEqual(result["promotion_attempted"], 0)
        self.assertEqual(len(model.calls), 6)
        self.assertEqual(self._facts(), [])
        self.assertEqual(sum(len(self._receipts(item["id"])) for item in candidates), 2)

    def test_auto_promote_is_scoped_and_replay_is_idempotent(self):
        candidates = [self._stage() for _ in range(2)]
        first = run_exam_batch(
            self.repo, limit=2, auto_promote=True, completion=FakeExamCompletion(),
        )
        self.assertTrue(first["ok"], first)
        self.assertEqual(first["promoted"], 2)
        self.assertEqual(len(self._facts()), 2)
        receipt_counts = [len(self._receipts(item["id"])) for item in candidates]

        replay = run_exam_batch(
            self.repo, limit=2, auto_promote=True,
            completion=Mock(side_effect=AssertionError("no awaiting candidate remains")),
        )
        self.assertTrue(replay["ok"], replay)
        self.assertEqual(replay["selected"], 0)
        self.assertEqual(len(self._facts()), 2)
        self.assertEqual([len(self._receipts(item["id"])) for item in candidates], receipt_counts)
        with sqlite3.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM candidate_publication_audit").fetchone()[0], 2)

    def test_auto_promote_never_uses_a_failed_current_round(self):
        candidate = self._stage()
        result = run_exam_batch(
            self.repo, limit=1, auto_promote=True,
            completion=FakeExamCompletion(passed=False),
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["promotion_attempted"], 0)
        self.assertIsNone(result["results"][0]["promotion"])
        self.assertEqual(result["results"][0]["reason"], "not_explicit_pass")
        self.assertEqual(self._facts(), [])
        self.assertFalse(self._receipts(candidate["id"])[-1][1] == "passed")

    def test_auto_promote_preserves_the_consistency_gate(self):
        first = self._stage(evidence="蓝莓发布需要双人复核。")
        self._publish(first)
        second = self._stage(evidence="蓝莓发布禁止双人复核。")
        result = run_exam_batch(
            self.repo, limit=1, auto_promote=True, completion=FakeExamCompletion(),
        )
        self.assertFalse(result["ok"], result)
        entry = result["results"][0]
        self.assertTrue(entry["passed"])
        self.assertFalse(entry["promoted"])
        self.assertEqual(entry["reason"], "pending_consistency_review")
        self.assertEqual(len(self._facts()), 1)
        self.assertIsNone(show_candidate(self.repo, second["id"])["publication"])
        self.assertEqual(show_candidate(self.repo, second["id"])["latest_outcome"], "passed")

    def test_definitive_recheck_failure_quarantines_only_bound_fact(self):
        first_text = "蓝莓必须双人复核。"
        second_text = "红豆必须保留回滚方案。"
        source_text = first_text + "\n" + second_text + "\n"
        first = self._stage(evidence=first_text, path="history/demo/shared.md", text=source_text)
        second = self._stage(evidence=second_text, path="history/demo/shared.md")
        promoted_first = self._publish(first)
        promoted_second = self._publish(second)
        self.assertEqual(len(self._facts()), 2)

        result = recheck_candidate(
            self.repo, first["id"], completion=FakeExamCompletion(passed=False),
        )
        self.assertFalse(result["passed"])
        self.assertEqual(result["reason"], "not_explicit_pass")
        self.assertEqual(result["recheck_outcome"], "quarantined")
        self.assertTrue(result["isolated"])
        self.assertTrue(result["fact_deleted"])
        remaining = self._facts()
        self.assertEqual([row[0] for row in remaining], [promoted_second["fact_id"]])
        self.assertEqual(remaining[0][2], second_text)
        self.assertNotEqual(promoted_first["fact_id"], promoted_second["fact_id"])
        with sqlite3.connect(self.db_path) as db:
            audits = db.execute(
                "SELECT action,reason FROM candidate_publication_audit ORDER BY id"
            ).fetchall()
            self.assertEqual(audits[-1], ("revoked", "reexam_not_explicit_pass"))
            second_status = db.execute(
                "SELECT status FROM prepared_candidate WHERE id=?", (second["id"],)
            ).fetchone()[0]
            self.assertEqual(second_status, "promoted")

    def test_source_change_quarantines_without_calling_model(self):
        candidate = self._stage()
        self._publish(candidate)
        source = self.repo / candidate["source_path"]
        source.write_text("原文已经被替换，旧引文不再存在。\n", encoding="utf-8")
        model = Mock(side_effect=AssertionError("stale source must not reach a model"))

        result = recheck_candidate(self.repo, candidate["id"], completion=model)
        self.assertEqual(model.call_count, 0)
        self.assertEqual(result["reason"], "source_fingerprint_mismatch")
        self.assertTrue(result["isolated"])
        self.assertEqual(self._facts(), [])
        self.assertEqual(self._receipts(candidate["id"])[-1][1], "manual_review")

    def test_temporary_recheck_failure_is_pending_not_pass_or_withdrawal(self):
        candidate = self._stage()
        self._publish(candidate)
        result = recheck_candidate(
            self.repo, candidate["id"],
            completion=FakeExamCompletion(blind_error=TimeoutError("synthetic timeout")),
        )
        self.assertFalse(result["passed"])
        self.assertEqual(result["recheck_outcome"], "pending_review")
        self.assertTrue(result["temporary_model_failure"])
        self.assertTrue(result["review_pending"])
        self.assertFalse(result["isolated"])
        self.assertEqual(result["reason"], "blind_answer_timeout")
        self.assertEqual(len(self._facts()), 1)
        self.assertEqual(self._receipts(candidate["id"])[-1][1:], ("failed", "blind_answer_timeout"))
        self.assertFalse(show_candidate(self.repo, candidate["id"])["valid_pass"])

        recovered = recheck_candidate(
            self.repo, candidate["id"], completion=FakeExamCompletion(),
        )
        self.assertTrue(recovered["passed"])
        self.assertEqual(len(self._facts()), 1)
        with sqlite3.connect(self.db_path) as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM candidate_publication_audit WHERE action='revoked'"
            ).fetchone()[0], 0)

    def test_due_rechecks_default_off_and_do_not_enroll_old_candidates(self):
        candidate = self._stage()
        self._pass(candidate)
        model = Mock(side_effect=AssertionError("disabled or unenrolled recheck called model"))
        disabled = run_due_rechecks(self.repo, completion=model)
        self.assertEqual(disabled["reason"], "disabled")
        unenrolled = run_due_rechecks(self.repo, enabled=True, now=10_000, completion=model)
        self.assertEqual(unenrolled["selected"], 0)
        self.assertEqual(model.call_count, 0)
        self.assertEqual(len(self._receipts(candidate["id"])), 1)

    def test_due_rechecks_are_bounded_reentrant_and_never_promote(self):
        candidates = [self._stage() for _ in range(3)]
        for candidate in candidates:
            self._pass(candidate)
            scheduled = schedule_recheck(
                self.repo, candidate["id"], interval_seconds=60, now=100,
            )
            self.assertTrue(scheduled["enabled"])
        model = FakeExamCompletion()
        first = run_due_rechecks(
            self.repo, enabled=True, limit=2, now=200, completion=model,
        )
        self.assertTrue(first["ok"], first)
        self.assertEqual(first["selected"], 2)
        self.assertEqual(len(model.calls), 6)
        self.assertEqual(sum(len(self._receipts(item["id"])) for item in candidates), 5)
        self.assertEqual(self._facts(), [])

        claimed = {item["candidate_id"] for item in first["results"]}
        replay = run_due_rechecks(
            self.repo, enabled=True, limit=2, now=200, completion=model,
        )
        # Only the unclaimed remainder is due; already claimed IDs never repeat.
        self.assertEqual(replay["selected"], 1)
        self.assertNotIn(replay["results"][0]["candidate_id"], claimed)
        self.assertEqual(len(model.calls), 9)
        immediate = run_due_rechecks(
            self.repo, enabled=True, limit=2, now=200, completion=model,
        )
        self.assertEqual(immediate["selected"], 0)
        self.assertEqual(len(model.calls), 9)
        self.assertEqual(sum(len(self._receipts(item["id"])) for item in candidates), 6)
        later = run_due_rechecks(
            self.repo, enabled=True, limit=2, now=261, completion=model,
        )
        self.assertEqual(later["selected"], 2)
        self.assertEqual(len(model.calls), 15)
        self.assertEqual(self._facts(), [])

    def test_maintenance_default_off_does_not_create_or_touch_a_vault(self):
        missing = self.repo / "not-created"
        model = Mock(side_effect=AssertionError("disabled maintenance called model"))
        result = run_scheduled_rechecks(missing, completion=model)
        self.assertFalse(result["enabled"])
        self.assertEqual(result["processed"], 0)
        self.assertEqual(model.call_count, 0)
        self.assertFalse(missing.exists())

    def test_cli_failed_exam_and_missing_show_have_failure_exit_codes(self):
        candidate = self._stage()
        code, failed = self._invoke(
            ["run", candidate["id"]], FakeExamCompletion(passed=False),
        )
        self.assertEqual(code, 1)
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["reason"], "not_explicit_pass")
        code, missing = self._invoke(["show", "missing-candidate"])
        self.assertEqual(code, 1)
        self.assertFalse(missing["ok"])
        self.assertIn("候选不存在", missing["reason"])


if __name__ == "__main__":
    unittest.main()
