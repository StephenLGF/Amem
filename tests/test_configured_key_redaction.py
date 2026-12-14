import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from amem.redact import redact_text, stored_amem_llm_key


class ConfiguredKeyRedactionTest(unittest.TestCase):
    def test_exact_nonstandard_key_and_rotation(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {"HOME": d}, clear=True):
            config = Path(d) / ".config" / "amem" / "llm.json"
            config.parent.mkdir(parents=True)
            for key in ("fixtureArbitraryValue65", "rotatedArbitraryValue73"):
                config.write_text(json.dumps({"api_key": key, "model": "fixture"}))
                config.chmod(0o600)
                self.assertEqual(redact_text(f"raw passage: {key}!"), "raw passage: [REDACTED]!")
            self.assertEqual(redact_text("ordinary text"), "ordinary text")

    def test_rejects_unsafe_configuration_without_reading_secret(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {"HOME": d}, clear=True):
            root = Path(d)
            cfg = root / ".config" / "amem" / "llm.json"
            cfg.parent.mkdir(parents=True)
            bad = root / "other.json"
            bad.write_text(json.dumps({"api_key": "fixtureNotToRead"}))
            bad.chmod(0o600)
            cfg.symlink_to(bad)
            self.assertEqual(stored_amem_llm_key(), "")
            cfg.unlink()
            os.link(bad, cfg)
            self.assertEqual(stored_amem_llm_key(), "")
            cfg.unlink()
            cfg.write_text(json.dumps({"api_key": "fixtureNotToRead"}))
            cfg.chmod(0o644)
            self.assertEqual(stored_amem_llm_key(), "")
            cfg.chmod(0o600)
            cfg.write_bytes(b" " * 65537)
            self.assertEqual(stored_amem_llm_key(), "")
