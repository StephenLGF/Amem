import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from amem import candidate_stage, knowledge
from amem.llm import ModelError


class RedistillVersioningTest(unittest.TestCase):

    def _seed_source(self, repo: Path, rel: str, text: str, *, project: str = "demo",
                     state: str = "awaiting_exam", source_day: str = "2026-12-23",
                     distilled_version: str = "v1-old") -> str:
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        fp = hashlib.sha256(text.encode("utf-8")).hexdigest()
        with knowledge._index(repo) as db:
            candidate_stage.ensure_schema(db)
            db.execute(
                """INSERT INTO source(path,fingerprint,project,state,attempts,source_day,next_offset,distilled_version)
                   VALUES(?,?,?,?,0,?,0,?)""",
                (rel, fp, project, state, source_day, distilled_version),
            )
        return fp

    def test_blue_green_atomic_swap_and_promoted_tag_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            rel = "sessions/inputs/turn.md"
            text = (
                "# turn.md\n\n来源日期：2026-12-23\n\n"
                "## 助手\n"
                "!6070 已合入，第一批 5 个安全 PR 全部清零。\n"
                "系统配置额外保留只读角色查看标题的能力。\n"
            )
            fp = self._seed_source(repo, rel, text, state="awaiting_exam", distilled_version="v1-old")
            with knowledge._index(repo) as db:
                row = {"path": rel, "fingerprint": fp, "project": "demo"}
                # Old awaiting_exam candidate from v1
                candidate_stage.stage_extracted(
                    db, row,
                    {"summary": "第一批 PR 收口", "keywords": "PR",
                     "evidence": "!6070 已合入，第一批 5 个安全 PR 全部清零。"},
                    extractor_version="v1-old",
                )
                # Promoted candidate whose status must be protected while tags merge
                candidate_stage.stage_extracted(
                    db, row,
                    {"summary": "系统配置保留只读查看标题", "keywords": "系统配置",
                     "evidence": "系统配置额外保留只读角色查看标题的能力。"},
                    extractor_version="v1-old",
                )
                db.execute(
                    "UPDATE prepared_candidate SET status='promoted' WHERE evidence=?",
                    ("系统配置额外保留只读角色查看标题的能力。",),
                )

            requeued = knowledge.requeue_sources(repo, outdated_only=True)
            self.assertEqual(requeued["requeued"], 1)

            # While queued for re-distill, source stays awaiting_exam and old candidate stays intact (zero downtime)
            with knowledge._read_index(repo) as db:
                src_mid = db.execute("SELECT state, redistill_requested FROM source WHERE path=?", (rel,)).fetchone()
                self.assertEqual(src_mid["state"], "awaiting_exam")
                self.assertEqual(src_mid["redistill_requested"], 1)
                active_before = db.execute(
                    "SELECT COUNT(*) FROM prepared_candidate WHERE source_path=? AND status='awaiting_exam'",
                    (rel,),
                ).fetchone()[0]
                self.assertEqual(active_before, 1)

            # Re-distill with v2 paragraph+tags output
            v2_complete = Mock(return_value={"facts": [
                {
                    "summary": "!6070 已合入，第一批 5 个安全 PR 全部清零。",
                    "keywords": ["!6070", "已合入", "合并", "PR", "安全整改"],
                    "evidence": "!6070 已合入，第一批 5 个安全 PR 全部清零。",
                },
                {
                    "summary": "系统配置额外保留只读角色查看标题的能力。",
                    "keywords": ["系统配置", "只读角色", "标题权限"],
                    "evidence": "系统配置额外保留只读角色查看标题的能力。",
                },
            ]})
            res = knowledge.distill(repo, limit=1, completion=v2_complete)
            self.assertEqual(res["processed"], 1)

            with knowledge._read_index(repo) as db:
                src = db.execute("SELECT state, distilled_version FROM source WHERE path=?", (rel,)).fetchone()
                self.assertEqual(src["state"], "awaiting_exam")
                self.assertEqual(src["distilled_version"], candidate_stage.CURRENT_EXTRACTOR_VERSION)

                rows = db.execute(
                    "SELECT summary, keywords, status, extractor_version FROM prepared_candidate WHERE source_path=?",
                    (rel,),
                ).fetchall()
                by_status = {}
                for r in rows:
                    by_status.setdefault(r["status"], []).append(dict(r))
                # Old v1 awaiting_exam retired to superseded
                self.assertEqual(len(by_status.get("superseded", [])), 1)
                self.assertEqual(by_status["superseded"][0]["extractor_version"], "v1-old")
                # New v2 awaiting_exam active
                self.assertEqual(len(by_status.get("awaiting_exam", [])), 1)
                self.assertEqual(by_status["awaiting_exam"][0]["extractor_version"],
                                 candidate_stage.CURRENT_EXTRACTOR_VERSION)
                # Promoted candidate preserved and tags merged
                self.assertEqual(len(by_status.get("promoted", [])), 1)
                self.assertIn("只读角色", by_status["promoted"][0]["keywords"])
                self.assertIn("系统配置", by_status["promoted"][0]["keywords"])

            # outdated_only now finds 0 sources to requeue
            self.assertEqual(knowledge.requeue_sources(repo, outdated_only=True)["requeued"], 0)

    def test_failed_redistill_preserves_old_candidates(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            rel = "sessions/inputs/fail.md"
            text = "# fail.md\n\n!6067 刚已合入。\n"
            fp = self._seed_source(repo, rel, text, state="awaiting_exam", distilled_version="v1-old")
            with knowledge._index(repo) as db:
                candidate_stage.stage_extracted(
                    db, {"path": rel, "fingerprint": fp, "project": "demo"},
                    {"summary": "!6067 已合入", "keywords": "PR", "evidence": "!6067 刚已合入。"},
                    extractor_version="v1-old",
                )
            knowledge.requeue_sources(repo, outdated_only=True)
            res = knowledge.distill(repo, limit=1, completion=Mock(side_effect=ModelError("timeout")))
            self.assertEqual(res["processed"], 0)
            with knowledge._read_index(repo) as db:
                kept = db.execute(
                    "SELECT status FROM prepared_candidate WHERE source_path=?", (rel,),
                ).fetchall()
                self.assertEqual([r["status"] for r in kept], ["awaiting_exam"])

    def test_brand_new_sessions_inputs_prioritized_over_redistill(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self._seed_source(repo, "sessions/inputs/old.md", "旧消息：!6068 已合入。",
                              state="pending", distilled_version="v1-old")
            self._seed_source(repo, "sessions/inputs/brand-new.md", "新消息：!6079 已通过。",
                              state="pending", distilled_version="")
            seen_chunks = []

            def complete(_inst, payload):
                seen_chunks.append(payload["source"])
                return {"facts": [{"summary": payload["source"], "keywords": ["PR"], "evidence": payload["source"]}]}

            knowledge.distill(repo, limit=1, completion=complete)
            self.assertEqual(len(seen_chunks), 1)
            self.assertIn("!6079", seen_chunks[0])

    def test_cli_distill_requeue_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self._seed_source(repo, "sessions/inputs/a.md", "内容 A。", state="awaiting_exam",
                              source_day="2026-12-23", distilled_version="v1-old")
            self._seed_source(repo, "sessions/inputs/skip.md", "跳过。", state="skipped",
                              source_day="2026-12-23", distilled_version="v1-old")
            out = subprocess.check_output(
                [sys.executable, "-m", "amem", "distill", "requeue", "--outdated-only",
                 "--since", "2026-12-23", "--memory-repo", str(repo), "--json"],
                cwd=str(Path(__file__).resolve().parents[1]),
                text=True,
            )
            payload = json.loads(out)
            self.assertEqual(payload["requeued"], 1)
            self.assertEqual(payload["extractor_version"], candidate_stage.CURRENT_EXTRACTOR_VERSION)


if __name__ == "__main__":
    unittest.main()
