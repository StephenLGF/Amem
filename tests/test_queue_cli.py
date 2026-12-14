import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from amem.candidate_exam import ensure_schema as ensure_exam
from amem.candidate_stage import ensure_schema as ensure_stage, stage_extracted
from amem.knowledge import _index


class QueueCliTest(unittest.TestCase):
    def run_cli(self, *args):
        command = Path(__file__).resolve().parents[1] / "bin" / "amem"
        env = dict(os.environ, HOME=str(self.temp), AMEM_REPO=str(self.repo),
                   PYTHONPATH=str(self.guard), PYTHONDONTWRITEBYTECODE="1")
        return json.loads(subprocess.check_output(
            [str(command), *args, "--memory-repo", str(self.repo), "--json"],
            text=True, env=env,
        ))

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.temp = Path(directory.name)
        self.repo = self.temp / "vault"
        self.guard = self.temp / "guard"
        self.guard.mkdir()
        (self.guard / "sitecustomize.py").write_text(
            "from pathlib import Path\n"
            "original = Path.open\n"
            "def guarded(self, *a, **kw):\n"
            "    if self.suffix == '.md': raise AssertionError('queue listing attempted Markdown access')\n"
            "    return original(self, *a, **kw)\n"
            "Path.open = guarded\n",
            encoding="utf-8",
        )

    def add_source(self, db, path, project, day, state):
        fingerprint = hashlib.sha256(path.encode()).hexdigest()
        db.execute("""INSERT INTO source(path,fingerprint,project,source_day,state,attempts,next_offset)
            VALUES(?,?,?,?,?,2,30)""", (path, fingerprint, project, day, state))
        return dict(path=path, fingerprint=fingerprint, project=project)

    def test_pending_and_exam_pages_are_only_metadata(self):
        with _index(self.repo) as db:
            ensure_stage(db)
            ensure_exam(db)
            for name in ("first", "second", "third"):
                self.add_source(db, f"history/demo/{name}.md", "alpha", "2026-12-14", "pending")
            self.add_source(db, "history/demo/other.md", "beta", "2026-12-15", "pending")
            self.add_source(db, "history/demo/older.md", "alpha", "2026-12-13", "pending")
            for name in ("a", "b"):
                row = self.add_source(db, f"history/demo/{name}.md", "alpha", "2026-12-14", "awaiting_exam")
                stage_extracted(db, row, dict(summary=f"{name} sample assertion", keywords=name, evidence="source snippet"))
            old = db.execute("SELECT * FROM prepared_candidate ORDER BY id LIMIT 1").fetchone()
            db.execute("""INSERT INTO candidate_exam_receipt
                (candidate_id,content_sha256,source_fingerprint,rules_version,outcome,
                 passed,reason,audit_json,created_at) VALUES(?,?,?,?,?,?,?,?,?)""",
                (old["id"], "obsolete", old["fingerprint"], "candidate-exam-v1",
                 "passed", 1, "passed", "{}", "2026-12-14"))
        database = self.repo / ".amem" / "knowledge.sqlite3"
        before = database.read_bytes()
        files_before = set(self.repo.rglob("*"))
        result = self.run_cli("distill", "list", "--pending", "--project", "alpha", "--date", "2026-12-14",
                              "--limit", "1", "--offset", "1")
        self.assertEqual((result["total"], result["count"], result["has_more"]), (3, 1, True))
        self.assertEqual(result["sources"][0]["path"], "history/demo/second.md")
        self.assertEqual(result["sources"][0]["attempts"], 2)
        self.assertEqual(result["sources"][0]["next_offset"], 30)
        self.assertEqual((result["source_total"], result["pending"]), (5, 3))
        listing = self.run_cli("distill", "list", "--project", "alpha", "--date", "2026-12-14")
        self.assertEqual((listing["total"], listing["source_total"], listing["pending"]), (5, 5, 3))

        first = self.run_cli("exam", "list", "--project", "alpha", "--limit", "1")
        second = self.run_cli("exam", "list", "--project", "alpha", "--limit", "1", "--offset", "1")
        self.assertEqual((first["total"], first["count"], first["has_more"]), (2, 1, True))
        self.assertEqual((second["total"], second["count"], second["has_more"]), (2, 1, False))
        rows = first["candidates"] + second["candidates"]
        self.assertEqual({row["queue_state"] for row in rows}, {"invalid_pass", "not_examined"})
        self.assertTrue(all(row["source_verified"] is False for row in rows))
        self.assertEqual(before, database.read_bytes())
        self.assertEqual(files_before, set(self.repo.rglob("*")))

    def test_empty_vault_does_not_create_storage(self):
        self.assertEqual(self.run_cli("distill", "list")["total"], 0)
        self.assertEqual(self.run_cli("exam", "list")["total"], 0)
        self.assertFalse(self.repo.exists())
