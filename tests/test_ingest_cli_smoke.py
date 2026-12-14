import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path


CLI = Path(__file__).resolve().parents[1] / "bin" / "amem"


class IngestCliSmokeTest(unittest.TestCase):
    def run_cli(self, *args, agent="claude"):
        env = dict(os.environ, AMEM_AGENT=agent, PYTHONDONTWRITEBYTECODE="1")
        return subprocess.run(
            [str(CLI), *args], env=env, text=True, capture_output=True, check=True,
        ).stdout

    def test_ingest_help_and_submit_help(self):
        self.assertIn("--agent", self.run_cli("ingest", "--help"))
        self.assertIn("--file", self.run_cli("submit", "--help"))

    def test_agent_override_and_env_default_only_queue_local_input(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "vault"
            for name, extra in (("first", ("--agent", "codex")), ("second", ())):
                source = root / (name + ".md")
                source.write_text(f"# Synthetic {name}\n\nThis is a local CLI fixture.\n", encoding="utf-8")
                result = json.loads(self.run_cli(
                    "ingest", str(source), "--memory-repo", str(repo),
                    "--project", "smoke", "--json", *extra,
                ))
                self.assertEqual(result["state"], "pending")
                self.assertEqual(Path(result["path"]).resolve().parent, repo.resolve() / "sessions" / "inputs")

            observations = (repo / ".amem" / "ingest-observations.jsonl").read_text().splitlines()
            self.assertEqual([json.loads(row)["agent"] for row in observations], ["codex", "claude"])
            status = json.loads(self.run_cli("distill", "--status", "--memory-repo", str(repo),
                                             "--project", "smoke", "--json"))
            self.assertEqual((status["pending"], status["ready"], status["awaiting_exam"]), (2, 0, 0))
            self.assertEqual({item["state"] for item in status["sources"]}, {"pending"})
