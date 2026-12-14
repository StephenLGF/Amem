import json
import os
import subprocess
import unittest
from unittest.mock import MagicMock, patch

from amem.tb_distill import (
    DEFAULT_TASK_TIMEOUT,
    DEFAULT_TASK_TIER,
    MAX_TASK_TIMEOUT,
    MIN_TASK_TIMEOUT,
    SUBPROCESS_TIMEOUT_GRACE_SECONDS,
    _task_settings,
    tb_task_pool,
)


class TaskSettingsTest(unittest.TestCase):
    def test_defaults_are_300_seconds_and_low_tier(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(_task_settings(), (300, "low"))
        self.assertEqual(DEFAULT_TASK_TIMEOUT, 300)
        self.assertEqual(DEFAULT_TASK_TIER, "low")

    def test_environment_overrides_timeout_and_tier(self):
        with patch.dict(os.environ, {
            "AMEM_TB_TASK_TIMEOUT": "480",
            "AMEM_TB_TASK_TIER": "high",
        }, clear=True):
            self.assertEqual(_task_settings(), (480, "high"))

        with patch.dict(os.environ, {"AMEM_TB_TASK_TIER": "mid"}, clear=True):
            self.assertEqual(_task_settings(), (300, "mid"))

    def test_timeout_is_clamped_to_both_bounds(self):
        for raw, expected in (("1", MIN_TASK_TIMEOUT), ("1801", MAX_TASK_TIMEOUT)):
            with self.subTest(raw=raw), patch.dict(
                os.environ, {"AMEM_TB_TASK_TIMEOUT": raw}, clear=True
            ), self.assertLogs("amem.tb_distill", level="WARNING"):
                timeout, tier = _task_settings()
                self.assertEqual(timeout, expected)
                self.assertEqual(tier, "low")
        self.assertEqual(MIN_TASK_TIMEOUT, 60)
        self.assertEqual(MAX_TASK_TIMEOUT, 1800)

    def test_invalid_values_fall_back_to_defaults_and_log_reasons(self):
        with patch.dict(os.environ, {
            "AMEM_TB_TASK_TIMEOUT": "not-a-number",
            "AMEM_TB_TASK_TIER": "ultra",
        }, clear=True), self.assertLogs("amem.tb_distill", level="WARNING") as logs:
            self.assertEqual(_task_settings(), (300, "low"))

        output = "\n".join(logs.output)
        self.assertIn("not-a-number", output)
        self.assertIn("必须是整数秒", output)
        self.assertIn("ultra", output)
        self.assertIn("只允许 high/mid/low", output)
        self.assertEqual(output.count("回退默认值"), 2)


class TaskPoolCommandTest(unittest.TestCase):
    def test_run_command_and_subprocess_share_configured_timeout(self):
        response = {
            "id": "job-1",
            "status": "done",
            "executor": "openai",
            "result": json.dumps({"facts": []}),
        }

        def complete(command, **_kwargs):
            stdout = json.dumps(response) if command[1] == "run" else ""
            return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

        server = MagicMock()
        server.server_port = 23456
        server.__enter__.return_value = server
        with patch.dict(os.environ, {
            "AMEM_TB_TASK_TIMEOUT": "480",
            "AMEM_TB_TASK_TIER": "mid",
        }, clear=True), patch(
            "amem.tb_distill.shutil.which", return_value="/usr/local/bin/tb"
        ), patch(
            "amem.tb_distill.ThreadingHTTPServer", return_value=server
        ), patch(
            "amem.tb_distill.Thread"
        ), patch(
            "amem.tb_distill.subprocess.run", side_effect=complete
        ) as run:
            with tb_task_pool(1) as submit:
                self.assertEqual(submit("extract", lambda: {"facts": []}), {"facts": []})

        run_call = next(call for call in run.call_args_list if call.args[0][1] == "run")
        command = run_call.args[0]
        configured_timeout = command[command.index("--timeout") + 1]
        self.assertEqual(configured_timeout, "480")
        self.assertEqual(command[command.index("--tier") + 1], "mid")
        self.assertEqual(
            run_call.kwargs["timeout"],
            int(configured_timeout) + SUBPROCESS_TIMEOUT_GRACE_SECONDS,
        )
        self.assertEqual(run_call.kwargs["timeout"], 495)


if __name__ == "__main__":
    unittest.main()
