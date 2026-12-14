import tempfile
from pathlib import Path
import unittest

from amem.docs_index import search_docs


class DocsEvidenceOnlyTests(unittest.TestCase):
    def test_locator_only_kept_for_assets_but_not_knowledge_evidence(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            (root / "docs").mkdir()
            (root / "docs/INDEX.md").write_text(
                "- **还原索引** · `local-doc` · 路径：`a.md`\n"
                "- **还原验收** · `local-doc` · 路径：`b.md` — 核对父事项实际状态。\n"
            )
            raw = search_docs(query="还原", memory_repo=root, limit=1)
            evidence = search_docs(query="还原", memory_repo=root, limit=1, evidence_only=True)
            self.assertIn("还原索引", raw["entries"][0]["entry"])
            self.assertIn("还原验收", evidence["entries"][0]["entry"])
