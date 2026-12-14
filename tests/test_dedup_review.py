import unittest
from dataclasses import replace
from amem.dedup_review import Claim, recommend

class DedupReviewTests(unittest.TestCase):
    def setUp(self):
        self.original = Claim("a", "demo", "pipeline", "gate", "approval", "affirmed",
                              "passed", "branch-x", "2026-01-01", "history/demo.md",
                              "original", "a"*64, "exact-ref")
        self.summary = replace(self.original, id="b", source_path="tasks/demo.md",
                               source_kind="summary", source_sha256="b"*64)

    def test_prioritize_original_and_repeat_deterministically(self):
        result = recommend(self.summary, self.original, .95)
        self.assertEqual((result.action, result.canonical_id, result.alias_id),
                         ("suggest_alias", "a", "b"))
        self.assertEqual(result, recommend(self.original, self.summary, .95))

    def test_status_negation_scope_and_time_never_alias(self):
        for k, value in [("state", "pending"), ("scope", "branch-y"),
                         ("polarity", "negated"), ("as_of", "2026-01-02"),
                         ("object", "migration")]:
            with self.subTest(field=k):
                self.assertEqual(recommend(self.original,
                                 replace(self.summary, **{k: value}), .99).action, "review")

    def test_independent_evidence_is_not_an_alias(self):
        for other in [replace(self.summary, evidence_id="different"),
                      replace(self.summary, source_kind="independent")]:
            self.assertEqual(recommend(self.original, other, .99).action, "review")

    def test_unknown_and_missing_source_guard(self):
        self.assertEqual(recommend(self.original, replace(self.summary, state="unknown"), .99).action, "review")
        self.assertEqual(recommend(self.original, replace(self.summary, source_sha256="bad"), .99).action, "review")

    def test_strict_similarity_threshold(self):
        other = replace(self.summary, project="other")
        self.assertEqual(recommend(self.original, other, .90).action, "keep")
        self.assertEqual(recommend(self.original, other, .9001).action, "review")

    def test_summary_only_requires_direct_source(self):
        first = replace(self.original, source_kind="summary")
        self.assertEqual(recommend(first, self.summary, .99).reason, "direct_source_not_present")

    def test_invalid_input(self):
        with self.assertRaises(ValueError):
            recommend(self.original, self.original, .99)
        with self.assertRaises(ValueError):
            recommend(self.original, self.summary, float("nan"))

if __name__ == "__main__":
    unittest.main()
