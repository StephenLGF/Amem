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
                    self.assertEqual(main(["llm"]), 0)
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
                    self.assertEqual(main(["llm"]), 0)
                hidden.assert_not_called()
                self.assertEqual(config.read_bytes(), before)
                with patch("builtins.input", side_effect=["y", "2", "https://other.example.invalid/v1", "new"]), patch(
                    "getpass.getpass", return_value=""
                ):
                    self.assertEqual(main(["llm"]), 0)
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

    def test_es_setup_uses_hidden_password_and_real_backend_profile(self):
        from amem import elastic, local_es
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"HOME": directory}, clear=True):
            home = Path(directory)
            path = home / ".local/share/amem-es/client.json"
            with patch("sys.stdin.isatty", return_value=True), patch("sys.stderr.isatty", return_value=True):
                output = io.StringIO()
                with contextlib.redirect_stdout(output), patch(
                    "builtins.input", side_effect=["2", "http://127.0.0.1:9201", "elastic"]
                ), patch("getpass.getpass", return_value="fixture-password") as hidden, patch(
                    "amem.elastic._ElasticClient._request", side_effect=AssertionError("setup cannot connect")
                ):
                    self.assertEqual(main([]), 0)
                hidden.assert_called_once()
                self.assertNotIn("fixture-password", output.getvalue())
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                before = path.read_bytes()
                with patch("builtins.input", side_effect=["", ""]), patch("getpass.getpass", return_value=""):
                    self.assertEqual(main(["es"]), 0)
                self.assertEqual(path.read_bytes(), before)
                with patch("builtins.input", side_effect=["http://127.0.0.1:9202", ""]), patch(
                    "getpass.getpass", return_value=""
                ), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(main(["es"]), 2)
                self.assertEqual(path.read_bytes(), before)
                with patch("builtins.input", return_value="https://example.invalid"), patch(
                    "getpass.getpass"
                ) as secret, contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(main(["es"]), 2)
                    secret.assert_not_called()
                backend = local_es.for_repo(home / "agent-memory", elastic)
                def see_client(client, *_args, **_kwargs):
                    self.assertEqual(client.base_url, "http://127.0.0.1:9201")
                    self.assertEqual(client._auth_headers()["Authorization"], "Basic ZWxhc3RpYzpmaXh0dXJlLXBhc3N3b3Jk")
                with patch.object(elastic._ElasticClient, "search", autospec=True, side_effect=see_client):
                    backend.search("fixture", alias="test")
                with patch.dict(os.environ, {"AMEM_ES_URL": ""}):
                    self.assertIs(local_es.for_repo(home / "agent-memory", elastic), elastic)

    def test_daily_help_hides_legacy_promote_and_exam(self):
        cli = Path(__file__).resolve().parents[1] / "bin/amem"
        env = {**os.environ, "AMEM_LEGACY_EXAM": "0"}
        def run(*args):
            return subprocess.check_output([str(cli), *args], env=env, text=True)
        help_text = run("--help")
        self.assertIn("amem certify ", help_text)
        for removed in ("amem exam ", "amem promote ", "等待考试", "待考试候选"):
            self.assertNotIn(removed, help_text)
        self.assertNotIn("promote", run("certify", "--help"))
        self.assertNotIn("--auto-promote", run("certify", "batch", "--help"))
        self.assertIn("只加分", run("exam", "--help"))

    def test_feishu_cli_is_removed_without_removing_scoped_doc_read(self):
        cli = Path(__file__).resolve().parents[1] / "bin/amem"
        for args in (("feishu", "chats"), ("feishu", "sync"), ("help", "feishu")):
            result = subprocess.run([str(cli), *args], capture_output=True, text=True)
            self.assertEqual(result.returncode, 2)
            self.assertNotIn("amem feishu", result.stdout)
        help_text = subprocess.check_output([str(cli), "--help"], text=True)
        self.assertNotIn("amem feishu", help_text)
        ask_help = subprocess.check_output([str(cli), "ask", "--help"], text=True)
        self.assertIn("--doc", ask_help)
