import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from amem import submission


class SubmissionRoutingTest(unittest.TestCase):
    def setUp(self):
        self.repo = Path("/synthetic/memory")
        self.stage = Mock(return_value={
            "stage": "prepared", "candidate_id": "unit-test",
            "exam_required": True, "formal_written": False,
        })
        fake = SimpleNamespace(stage_submission=self.stage)
        patches = (
            patch.dict(sys.modules, {"amem.candidate_stage": fake}),
            patch.object(submission, "resolve_memory_repo", return_value=self.repo),
            patch.object(submission, "log_daily_progress", return_value={"path": "daily/example.md"}),
            patch("amem.docs_index.register_doc", return_value={"path": "docs/example.md"}),
        )
        self.mocks = []
        for patcher in patches:
            self.mocks.append(patcher.start())
            self.addCleanup(patcher.stop)

    def test_conclusions_are_prepared_without_formal_writes(self):
        for kind in ("learn", "remember"):
            self.stage.reset_mock()
            payload = dict(submission.example_for(kind), commit=True)
            result = submission.submit_memory(payload, memory_repo=self.repo)
            self.assertFalse(result["formal_written"])
            self.assertTrue(result["exam_required"])
            repo, normalized = self.stage.call_args.args
            self.assertEqual(repo, self.repo)
            self.assertEqual(normalized["kind"], kind)
            self.assertEqual(normalized["evidence"], payload["evidence"])
            self.assertNotIn("commit", normalized)
        self.mocks[2].assert_not_called()
        self.mocks[3].assert_not_called()

    def test_inferred_can_only_downgrade_structured_event_or_asset(self):
        for kind in ("daily", "doc"):
            self.stage.reset_mock()
            payload = dict(submission.example_for(kind), claim_kind="inferred")
            self.assertEqual(submission.submit_memory(payload)["stage"], "prepared")
            self.assertEqual(self.stage.call_args.args[1]["claim_kind"], "inferred")
        self.mocks[2].assert_not_called()
        self.mocks[3].assert_not_called()
        with self.assertRaises(submission.SubmissionError):
            submission.submit_memory(dict(submission.example_for("learn"), claim_kind="observed"))

    def test_existing_events_and_assets_still_use_legacy_writers(self):
        self.assertEqual(submission.submit_memory(submission.example_for("daily"))["path"],
                         "daily/example.md")
        self.assertEqual(submission.submit_memory(submission.example_for("doc"))["path"],
                         "docs/example.md")
        self.mocks[2].assert_called_once()
        self.mocks[3].assert_called_once()
        self.stage.assert_not_called()

    def test_existing_openclaw_confirmation_remains_formal(self):
        reference = "f" * 32
        payload = dict(submission.example_for("daily"), agent="openclaw", priority="high",
                       summary="新", evidence=[{"type": "session", "ref": "confirmation/" + reference}])
        with patch("amem.confirmations.apply_reply", return_value={"pending": False}) as confirm:
            result = submission.submit_memory(payload)
        confirm.assert_called_once_with(self.repo, {"id": reference, "choice": "new"})
        self.assertFalse(result["pending"])
        self.assertEqual(self.mocks[2].call_args.kwargs["summary"], "用户确认：新")
        self.stage.assert_not_called()
