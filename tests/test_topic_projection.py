from dataclasses import replace
import unittest

from amem.topic_projection import TopicFact, render_topics


BASE = TopicFact("tb", "a", "状态变化", "history/dsh/example.md", "a"*64, "a"*64, "admitted", "receipt:local")


class TopicProjectionTests(unittest.TestCase):
    def test_one_page_aliases_and_stable_output(self):
        other = replace(BASE, fact_id="b", summary="另一个事实", tier="legacy-formal")
        aliases = {"tb": ["任务板", "ＴＢ"]}
        result = render_topics([other, BASE, BASE], aliases)
        self.assertEqual(result, render_topics([BASE, other], aliases))
        self.assertEqual(result.aliases, {"tb": "tb", "任务板": "tb"})
        self.assertEqual(list(result.pages), ["knowledge/topics/tb.md"])
        page = next(iter(result.pages.values()))
        self.assertEqual(page.count("状态变化"), 1)
        self.assertIn("未据此认定通过新考试", page)
        self.assertIn("history/dsh/example.md", page)
        self.assertIn(BASE.source_sha256, page)

    def test_only_fresh_nonquarantined_formal_facts(self):
        def fact(i, **kw):
            return replace(BASE, fact_id=i, **kw)
        result = render_topics([
            fact("p", tier="prepared"),
            fact("q", quarantined=True),
            fact("s", current_source_sha256="b"*64),
            fact("x", project="other"),
            fact("d", source_path="../escape.md"),
            fact("h", source_path=".amem/private.md"),
            fact("m", provenance_ref=""),
        ], {"tb": []})
        self.assertFalse(result.pages)
        self.assertEqual(dict(result.skipped), {
            "p": "not_formal", "q": "quarantined", "s": "stale_or_invalid_source",
            "x": "unknown_project", "d": "invalid_provenance",
            "h": "invalid_provenance", "m": "invalid_provenance",
        })

    def test_alias_collision_and_unsafe_slug(self):
        with self.assertRaisesRegex(ValueError, "alias"):
            render_topics([], {"tb": ["任务板"], "another": ["任务板"]})
        with self.assertRaisesRegex(ValueError, "slug"):
            render_topics([], {"../evil": []})

    def test_conflicting_same_fact_identity(self):
        with self.assertRaisesRegex(ValueError, "identity"):
            render_topics([BASE, replace(BASE, summary="contradiction")], {"tb": []})

    def test_disables_markdown_from_source(self):
        raw = replace(BASE, summary="![beacon](https://example.invalid)\n# <img>",
                      provenance_ref="`proof`")
        page = next(iter(render_topics([raw], {"tb": []}).pages.values()))
        self.assertNotIn("![", page)
        self.assertNotIn("<img>", page)
        self.assertIn("receipt:local", next(iter(render_topics([BASE], {"tb": []}).pages.values())))
