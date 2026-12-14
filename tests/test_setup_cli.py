import contextlib
import io
import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from amem.llm import _model_settings
from amem.setup import main


class SetupTest(unittest.TestCase):
    def test_create_preserve_and_no_credential_forwarding(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"HOME": directory}, clear=True):
            config = Path(directory) / ".config" / "amem" / "llm.json"
            with patch("sys.stdin.isatty", return_value=True), patch("sys.stderr.isatty", return_value=True):
                output = io.StringIO()
                with contextlib.redirect_stdout(output), patch(
                    "builtins.input", side_effect=["2", "https://models.example.invalid/v1", "fixture-model"]
                ), patch("getpass.getpass", return_value="synthetic-key") as hidden:
                    self.assertEqual(main([]), 0)
                hidden.assert_called_once()
                self.assertNotIn("synthetic-key", output.getvalue())
                self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)
                self.assertEqual(_model_settings(), ("https://models.example.invalid/v1", "fixture-model", "synthetic-key"))
                with patch.dict(os.environ, {"AMEM_LLM_BASE_URL": "https://other.example.invalid/v1"}):
                    self.assertEqual(_model_settings()[2], "")
                with patch.dict(os.environ, {"AMEM_LLM_API_KEY": "environment-wins"}):
                    self.assertEqual(_model_settings()[2], "environment-wins")
                before = config.read_bytes()
                with patch("builtins.input", return_value=""), patch("getpass.getpass") as hidden:
                    self.assertEqual(main([]), 0)
                hidden.assert_not_called()
                self.assertEqual(config.read_bytes(), before)
                with patch("builtins.input", side_effect=["y", "2", "https://other.example.invalid/v1", "new"]), patch(
                    "getpass.getpass", return_value=""
                ):
                    self.assertEqual(main([]), 0)
                self.assertNotIn("api_key", json.loads(config.read_text()))

    def test_help_and_no_tty_leave_home_unmodified(self):
        cli = Path(__file__).resolve().parents[1] / "bin" / "amem"
        with tempfile.TemporaryDirectory() as directory:
            env = dict(os.environ, HOME=directory, PYTHONDONTWRITEBYTECODE="1")
            help_result = subprocess.run([str(cli), "setup", "--help"], env=env, input="", text=True, capture_output=True)
            self.assertEqual(help_result.returncode, 0, help_result.stderr)
            self.assertIn("AMEM_LLM_", help_result.stdout)
            result = subprocess.run([str(cli), "setup"], env=env, input="", text=True, capture_output=True)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("AMEM_LLM_API_KEY", result.stderr)
            self.assertFalse((Path(directory) / ".config").exists())
