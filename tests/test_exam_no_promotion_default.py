import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from amem.maintenance import _scheduled_rechecks_enabled

ROOT = Path(__file__).resolve().parents[1]


class NoPromotionDefaultTest(unittest.TestCase):
    def test_operational_paths_cannot_publish_by_default(self):
        with tempfile.TemporaryDirectory() as temporary:
            missing = Path(temporary) / "vault"
            env = dict(os.environ, HOME=temporary)
            env.pop("AMEM_LEGACY_EXAM", None)
            for args in (("promote", "unknown"), ("batch", "--auto-promote"),
                         ("batch", "--due-only"), ("recheck", "unknown", "--every", "60")):
                proc = subprocess.run(
                    [str(ROOT / "bin/amem"), "exam", *args, "--json", "--memory-repo", str(missing)],
                    env=env, capture_output=True, text=True, check=False,
                )
                self.assertEqual(proc.returncode, 1, proc.stderr)
                result = json.loads(proc.stdout)
                self.assertEqual(result["outcome"], "legacy_disabled")
                self.assertFalse(result["formal_written"])
                self.assertFalse(missing.exists())

    def test_timer_requires_explicit_legacy_opt_in_as_well(self):
        with patch.dict(os.environ, {"AMEM_CANDIDATE_RECHECK": "1"}, clear=True):
            self.assertFalse(_scheduled_rechecks_enabled())
            with patch.dict(os.environ, {"AMEM_LEGACY_EXAM": "1"}):
                self.assertTrue(_scheduled_rechecks_enabled())
