from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from amem.self_exam import main, run_exam


class SelfExamTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = self.root / "vault"
        self.repo.mkdir()
        (self.repo / "MEMORY.md").write_text("# Memory\n\n- [[projects/alpha]]\n", encoding="utf-8")
        (self.repo / "projects").mkdir()
        (self.repo / "projects" / "alpha.md").write_text(
            "# Alpha\n\n- alpha 部署 使用蓝绿策略\n- 网关 默认走 Alpha\n", encoding="utf-8"
        )
        (self.repo / "projects" / "beta.md").write_text(
            "# Beta\n\n- 网关 默认走 Beta\n", encoding="utf-8"
        )
        (self.repo / "daily").mkdir()
        (self.repo / "daily" / "2026-01-02.md").write_text(
            "# 2026-01-02\n\n- alpha 缺失 的无关日报\n", encoding="utf-8"
        )
        (self.repo / "history" / "dsh").mkdir(parents=True)
        (self.repo / "history" / "business").mkdir(parents=True)
        (self.repo / "history" / "INDEX.md").write_text(
            "# History\n\n"
            "- `2026-01-03` · **dsh** · [[history/dsh/2026-01-03-self-exam]] · "
            "alpha 复盘 amem/self_exam.py · [[projects/alpha]]\n"
            "- `2026-01-03` · **codex** · [[history/business/2026-01-03-retro]] · "
            "alpha 复盘 真实业务结论 · [[projects/alpha]]\n",
            encoding="utf-8",
        )
        (self.repo / "history" / "dsh" / "2026-01-03-self-exam.md").write_text(
            "# alpha 复盘\n\namem/self_exam.py 评测对话\n", encoding="utf-8"
        )
        (self.repo / "history" / "business" / "2026-01-03-retro.md").write_text(
            "# alpha 复盘\n\n真实业务结论\n", encoding="utf-8"
        )
        self.evals = self.root / "evals"
        self.evals.mkdir()
        self.queries = self.evals / "retrieval_queries.json"
        self.baseline = self.evals / "retrieval_baseline.json"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def sample(
        self,
        sample_id: str,
        query: str,
        expected: list[str],
        *,
        project: str = "alpha",
        max_rank: int = 1,
        expect_empty: bool = False,
        tags: list[str] | None = None,
    ) -> dict:
        return {
            "id": sample_id,
            "query": query,
            "project": project,
            "tags": tags or ["synthetic"],
            "expected_sources": expected,
            "forbidden_sources": ["evals/", "tasks/"],
            "max_rank": max_rank,
            "expect_empty": expect_empty,
        }

    def dataset(self, samples: list[dict]) -> None:
        self.queries.write_text(json.dumps({
            "schema_version": 1,
            "evaluation_markers": ["知识自考试系统"],
            "queries": samples,
        }, ensure_ascii=False), encoding="utf-8")

    def cli(self, argv: list[str]) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def vault_fingerprint(self) -> dict[str, str]:
        return {
            path.relative_to(self.repo).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in self.repo.rglob("*") if path.is_file()
        }

    def args(self, command: str) -> list[str]:
        return [
            command,
            "--memory-repo", str(self.repo),
            "--baseline", str(self.baseline),
            "--queries", str(self.queries),
        ]

    def test_metrics_rank_diversity_dilution_and_self_pollution(self) -> None:
        self.dataset([
            self.sample("deploy", "alpha 部署", ["projects/alpha.md"]),
            self.sample("diluted", "alpha 缺失", ["projects/alpha.md"]),
            self.sample("negative", "火星备件", [], expect_empty=True, tags=["negative"]),
            self.sample(
                "pollution", "alpha 复盘", ["history/business/2026-01-03-retro"],
                max_rank=2, tags=["self-pollution"],
            ),
        ])
        report = run_exam(self.repo, self.queries)
        rows = {row["id"]: row for row in report["samples"]}
        self.assertTrue(rows["deploy"]["hit"])
        self.assertEqual(rows["deploy"]["rank"], 1)
        self.assertFalse(rows["diluted"]["hit"])
        self.assertTrue(rows["diluted"]["diluted"])
        self.assertEqual(rows["diluted"]["top_hits"][0]["source"], "daily/2026-01-02.md")
        self.assertTrue(rows["negative"]["negative_pass"])
        self.assertFalse(rows["negative"]["hit"])
        self.assertTrue(rows["pollution"]["hit"])
        self.assertEqual(rows["pollution"]["rank"], 2)
        self.assertTrue(rows["pollution"]["evaluation_dialog_top"])
        self.assertEqual(rows["pollution"]["evaluation_dialog_ranks"], [1])
        self.assertEqual(rows["pollution"]["unique_sources"], 2)

        metrics = report["metrics"]
        self.assertEqual(metrics["positive_total"], 3)
        self.assertEqual(metrics["negative_total"], 1)
        self.assertEqual(metrics["hit_count"], 2)
        self.assertEqual(metrics["hit_rate"], 0.666667)
        self.assertEqual(metrics["zero_hit_rate"], 0.333333)
        self.assertEqual(metrics["business_dilution_rate"], 0.333333)
        self.assertEqual(metrics["negative_pass_rate"], 1.0)
        self.assertEqual(metrics["evaluation_dialog_top_count"], 1)
        self.assertEqual(metrics["avg_rank"], 1.5)
        self.assertEqual(metrics["source_diversity"], 0.75)
        self.assertEqual(metrics["avg_unique_sources"], 1.0)
        self.assertEqual([row["id"] for row in report["projects"]["alpha"]["failures"]], ["diluted", "pollution"])

    def test_negative_with_noise_fails_without_lowering_positive_hit_rate(self) -> None:
        self.dataset([
            self.sample("negative-empty", "火星备件", [], expect_empty=True),
            self.sample("negative-noise", "alpha 缺失", [], expect_empty=True),
        ])
        report = run_exam(self.repo, self.queries)
        rows = {row["id"]: row for row in report["samples"]}
        self.assertTrue(rows["negative-empty"]["negative_pass"])
        self.assertFalse(rows["negative-noise"]["negative_pass"])
        self.assertIn("negative_returned_results", rows["negative-noise"]["failure_reasons"])
        self.assertEqual(report["metrics"]["positive_total"], 0)
        self.assertEqual(report["metrics"]["hit_rate"], 0.0)
        self.assertEqual(report["metrics"]["negative_pass_rate"], 0.5)
        self.assertEqual(report["metrics"]["negative_false_hit_count"], 1)

    def test_same_word_ambiguity_uses_project_evidence(self) -> None:
        self.dataset([
            self.sample("alpha-gateway", "网关", ["projects/alpha.md"], project="alpha"),
            self.sample("beta-gateway", "网关", ["projects/beta.md"], project="beta"),
        ])
        report = run_exam(self.repo, self.queries)
        rows = {row["id"]: row for row in report["samples"]}
        self.assertEqual(rows["alpha-gateway"]["top_hits"][0]["source"], "projects/alpha.md")
        self.assertEqual(rows["beta-gateway"]["top_hits"][0]["source"], "projects/beta.md")
        self.assertTrue(all(row["hit"] for row in rows.values()))

    def test_baseline_regression_is_nonzero_and_never_rewrites_baseline(self) -> None:
        self.dataset([self.sample("deploy", "alpha 部署", ["projects/alpha.md"])])
        code, _, _ = self.cli([*self.args("update-baseline"), "--reason", "首次合成基线"])
        self.assertEqual(code, 0)
        frozen = self.baseline.read_bytes()
        (self.repo / "projects" / "alpha.md").write_text("# Alpha\n\n- 其他内容\n", encoding="utf-8")
        with (self.repo / "daily" / "2026-01-02.md").open("a", encoding="utf-8") as handle:
            handle.write("- alpha 部署 的无关记录\n")
        code, _, stderr = self.cli(self.args("check"))
        self.assertEqual(code, 1)
        self.assertIn("SELF-EXAM REGRESSION", stderr)
        self.assertIn("overall.hit_rate: 1.0 -> 0.0", stderr)
        self.assertIn("sample.deploy.hit: True -> False", stderr)
        self.assertEqual(self.baseline.read_bytes(), frozen)

    def test_update_baseline_requires_explicit_reason_and_records_metadata(self) -> None:
        self.dataset([self.sample("deploy", "alpha 部署", ["projects/alpha.md"])])
        with self.assertRaises(SystemExit) as raised:
            self.cli(self.args("update-baseline"))
        self.assertEqual(raised.exception.code, 2)
        self.assertFalse(self.baseline.exists())
        with self.assertRaises(SystemExit) as blank_reason:
            self.cli([*self.args("update-baseline"), "--reason", "   "])
        self.assertEqual(blank_reason.exception.code, 2)
        self.assertFalse(self.baseline.exists())
        code, _, _ = self.cli([*self.args("update-baseline"), "--reason", "人工确认当前真实缺口"])
        self.assertEqual(code, 0)
        baseline = json.loads(self.baseline.read_text(encoding="utf-8"))
        self.assertEqual(baseline["reason"], "人工确认当前真实缺口")
        self.assertIn("+", baseline["updated_at"])
        self.assertIsInstance(baseline["current_gaps"], list)
        self.assertEqual(baseline["dataset_sha256"], baseline["report"]["dataset_sha256"])

    def test_repeated_run_is_stable_and_vault_is_unchanged(self) -> None:
        self.dataset([
            self.sample("deploy", "alpha 部署", ["projects/alpha.md"]),
            self.sample("negative", "火星备件", [], expect_empty=True),
        ])
        before = self.vault_fingerprint()
        first = run_exam(self.repo, self.queries)
        second = run_exam(self.repo, self.queries)
        self.assertEqual(first, second)
        self.assertEqual(self.vault_fingerprint(), before)
        output1 = self.root / "one.json"
        output2 = self.root / "two.json"
        code1, _, _ = self.cli([*self.args("run"), "--output", str(output1)])
        code2, _, _ = self.cli([*self.args("run"), "--output", str(output2)])
        self.assertEqual((code1, code2), (0, 0))
        self.assertEqual(output1.read_bytes(), output2.read_bytes())
        self.assertFalse(self.baseline.exists())
        current = self.vault_fingerprint()
        current.pop(".amem/exam-observations.jsonl")
        self.assertEqual(current, before)
        events = [json.loads(line) for line in (self.repo / ".amem/exam-observations.jsonl").read_text().splitlines()]
        self.assertEqual([(x["kind"], x["backend"], x["outcome"]) for x in events],
                         [("exam", "retrieval_regression", "complete")] * 2)

    def test_eval_files_and_output_cannot_live_inside_vault(self) -> None:
        self.dataset([self.sample("deploy", "alpha 部署", ["projects/alpha.md"])])
        code, _, stderr = self.cli([
            *self.args("run"), "--output", str(self.repo / "self-exam.json"),
        ])
        self.assertEqual(code, 2)
        self.assertIn("物理分离", stderr)
        self.assertFalse((self.repo / "self-exam.json").exists())


if __name__ == "__main__":
    unittest.main()
