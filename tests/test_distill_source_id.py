from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from amem.cli import main
from amem.knowledge import _index
from amem.source_id import source_id


class DistillSourceIdTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.vault = Path(tmp.name)

    def add(self, path, native=None, project="demo", state="pending"):
        if native:
            file = self.vault / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(f'---\nid: "{native}"\n---\nsynthetic')
        with _index(self.vault) as db:
            db.execute("INSERT INTO source(path,fingerprint,project,source_day,state) VALUES(?,?,?,?,?)",
                       (path, "fingerprint", project, "2026-12-14", state))

    def run_cli(self, *args):
        out = StringIO()
        with redirect_stdout(out), redirect_stderr(StringIO()):
            main(["distill", *args, "--memory-repo", str(self.vault), "--json"])
        return json.loads(out.getvalue())

    def test_exact_id_stable_when_native_archive_date_and_prefix_change(self):
        old = "history/dsh/2026-12-14-aa.md"
        new = "history/dsh/2026-12-15-bb.md"
        self.add(old, "session-abc123")
        before = self.run_cli("list")["sources"][0]
        self.add(new, "abc123")
        with _index(self.vault) as db:
            db.execute("DELETE FROM source WHERE path=?", (old,))
        after = self.run_cli("list")["sources"][0]
        self.assertEqual(before["source_id"], after["source_id"])
        self.assertNotIn("abc123", after["source_id"])
        with patch("amem.knowledge.distill", return_value={"processed": 1}) as run:
            self.run_cli(after["source_id"])
        run.assert_called_once_with(self.vault.resolve(), 1, "", source_path=new, expected_fingerprint="fingerprint")

    def test_alias_global_even_when_project_filter_would_hide_it(self):
        one = "history/dsh/2026-12-14-one.md"
        two = "history/dsh/2026-12-15-two.md"
        self.add(one, "session-abc123")
        self.add(two, "abc123", project="other", state="extracted")
        with patch("amem.knowledge.distill") as run:
            with self.assertRaises(SystemExit):
                self.run_cli(source_id(self.vault, one), "--project", "demo")
            run.assert_not_called()

    def test_scope_non_native_and_agent_namespaces(self):
        ids = ["history/codex/2026-12-14-aa.md", "history/dsh/2026-12-14-aa.md", "tasks/tb-example.md"]
        self.add(ids[0], "session-abc123")
        self.add(ids[1], "session-abc123")
        self.add(ids[2])
        results = self.run_cli("--status")["sources"]
        self.assertEqual(len({x["source_id"] for x in results}), 3)

    def test_unreadable_native_header_has_no_path_fallback(self):
        old = "history/dsh/2026-12-14-old.md"
        self.add(old)
        self.assertIsNone(self.run_cli("list")["sources"][0]["source_id"])
