import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from amem import autosync

HISTORY_RESULT = {
    "counts": {"codex": 0},
    "tb_transcripts": 0,
    "days_updated": [],
    "queued_for_extraction": 0,
}


class ArchiveStateTest(unittest.TestCase):
    def _prepare(self, directory: str) -> tuple[Path, Path]:
        home = Path(directory)
        state = home / "Library/Application Support/amem/archive-sync.json"
        state.parent.mkdir(parents=True)
        return home, state

    def _env(self, home: Path) -> dict[str, str]:
        return {
            "HOME": str(home),
            "AMEM_CLEANUP_BACKEND": "local",
            "AMEM_FEISHU_SYNC": "0",
        }

    def test_failure_preserves_checkpoint_and_sanitizes_error(self):
        with tempfile.TemporaryDirectory() as directory:
            home, state = self._prepare(directory)
            prior = {
                "last_success": "2026-12-11T20:00:00+08:00",
                "last_success_day": "2026-12-11",
                "last_attempt": "2026-12-12T09:00:00+08:00",
                "last_attempt_status": "success",
            }
            state.write_text(json.dumps(prior), encoding="utf-8")
            with patch.dict(os.environ, self._env(home), clear=True), patch(
                "amem.autosync.sync_history",
                side_effect=RuntimeError("fixture-secret /Users/private/token sk-live-123"),
            ):
                with self.assertRaises(RuntimeError):
                    autosync.main()
            result = json.loads(state.read_text(encoding="utf-8"))
            self.assertEqual(result["last_success"], prior["last_success"])
            self.assertEqual(result["last_success_day"], prior["last_success_day"])
            self.assertTrue(result["last_attempt"])
            self.assertEqual(result["last_attempt_status"], "failed")
            self.assertEqual(result["last_error"], "archive_sync_failed")
            encoded = json.dumps(result, ensure_ascii=False)
            for secret in ("fixture-secret", "/Users/private", "sk-live"):
                self.assertNotIn(secret, encoded)

    def test_success_clears_stale_failure_state(self):
        with tempfile.TemporaryDirectory() as directory:
            home, state = self._prepare(directory)
            state.write_text(
                json.dumps(
                    {
                        "last_success": "2026-12-11T20:00:00+08:00",
                        "last_success_day": "2026-12-11",
                        "last_attempt": "2026-12-12T09:00:00+08:00",
                        "last_attempt_status": "failed",
                        "last_error": "archive_sync_failed",
                    }
                ),
                encoding="utf-8",
            )
            with patch.dict(os.environ, self._env(home), clear=True), patch(
                "amem.autosync.sync_history", return_value=dict(HISTORY_RESULT)
            ):
                autosync.main()
            result = json.loads(state.read_text(encoding="utf-8"))
            self.assertEqual(result["last_attempt_status"], "success")
            self.assertTrue(result["last_attempt"])
            self.assertTrue(result["last_success"])
            self.assertNotIn("last_error", result)
            self.assertNotIn("last_attempt_error", result)

    def test_feishu_partial_keeps_checkpoint_and_cursor(self):
        with tempfile.TemporaryDirectory() as directory:
            home, state = self._prepare(directory)
            prior = {
                "last_success": "2026-12-11T20:00:00+08:00",
                "last_success_day": "2026-12-11",
            }
            state.write_text(json.dumps(prior), encoding="utf-8")
            feishu = {
                "status": "partial",
                "chats_scanned": 2,
                "messages_scanned": 5,
                "signals_matched": 1,
                "docs_added_count": 0,
                "errors_count": 1,
            }
            env = self._env(home)
            env.pop("AMEM_FEISHU_SYNC")
            with patch.dict(os.environ, env, clear=True), patch(
                "amem.autosync.sync_history", return_value=dict(HISTORY_RESULT)
            ), patch("amem.autosync._sync_feishu", return_value=feishu):
                autosync.main()
            result = json.loads(state.read_text(encoding="utf-8"))
            self.assertEqual(result["last_success"], prior["last_success"])
            self.assertEqual(result["last_success_day"], prior["last_success_day"])
            self.assertEqual(result["last_attempt_status"], "partial")
            self.assertEqual(result["last_error"], "feishu_partial")
            self.assertEqual(result["feishu_sync"]["status"], "partial")
            self.assertEqual(result["since"], "2026-12-11")

    def test_feishu_error_text_is_not_persisted(self):
        with tempfile.TemporaryDirectory() as directory:
            home, state = self._prepare(directory)
            state.write_text(
                json.dumps(
                    {
                        "last_success": "2026-12-11T20:00:00+08:00",
                        "last_success_day": "2026-12-11",
                    }
                ),
                encoding="utf-8",
            )
            env = self._env(home)
            env.pop("AMEM_FEISHU_SYNC")
            with patch.dict(os.environ, env, clear=True), patch(
                "amem.autosync.sync_history", return_value=dict(HISTORY_RESULT)
            ), patch(
                "amem.autosync.amem.feishu.sync_feishu_chats",
                side_effect=RuntimeError("fixture-secret /private/vault sk-live-123"),
            ):
                autosync.main()
            result = json.loads(state.read_text(encoding="utf-8"))
            self.assertEqual(result["last_success_day"], "2026-12-11")
            self.assertEqual(result["last_attempt_status"], "partial")
            self.assertEqual(result["feishu_sync"]["status"], "failed")
            encoded = json.dumps(result, ensure_ascii=False)
            for secret in ("fixture-secret", "/private/vault", "sk-live"):
                self.assertNotIn(secret, encoded)


if __name__ == "__main__":
    unittest.main()
