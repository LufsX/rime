#!/usr/bin/env python3
"""Unit tests for tools/gram/contrastive.py (offline, zero vLLM required)."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

GRAM_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(GRAM_DIR))
import build_gram as bg
import contrastive as ct


class ContrastiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.lex = bg.Lexicon()

    def test_short_and_long_input_variants(self) -> None:
        s3 = ct.Sample("doc1", "的国歌", ("de", "guo", "ge"))
        v3 = ct.input_variants(s3, lambda py: py)
        self.assertEqual(v3[0], ("full", "deguoge"))
        self.assertEqual(len(v3), 2)
        self.assertEqual(v3[1][0], "mixed")
        self.assertLess(len(v3[1][1]), len(v3[0][1]))

        s4 = ct.Sample("doc1", "覆盖常见", ("fu", "gai", "chang", "jian"))
        v4 = ct.input_variants(s4, lambda py: py)
        self.assertEqual(v4[0], ("full", "fugaichangjian"))
        self.assertEqual(v4[1], ("mixed", "fugcjian"))

    def test_octagram_keys_never_chop_target_word(self) -> None:
        # "的国歌" vs "德国个" for code "deguoge"
        forms = ct.make_syllable_matcher("lufs_pinyin", lambda py: py, ())
        wanted = "的国歌"
        rival = "德国个"
        w_spans = ct.lookup_octagram_keys(wanted, "deguoge", False, forms, self.lex)
        r_spans = ct.lookup_octagram_keys(rival, "deguoge", False, forms, self.lex)
        w_keys = {ct.span_key_text(wanted, sp) for sp in w_spans}
        r_keys = {ct.span_key_text(rival, sp) for sp in r_spans}
        self.assertIn("的国歌", w_keys)
        self.assertIn("国歌$", w_keys)
        self.assertIn("德国个", r_keys)
        # Ensure cross-segmentation event captures both sides
        events = ct.changed_span_keys(wanted, rival, w_spans, r_spans, self.lex)
        self.assertEqual(len(events), 1)
        self.assertIn("的国歌", events[0]["good"])
        self.assertIn("德国个", events[0]["bad"])

    def test_full_pinyin_mixed_jianpin_and_multi_error_sentence(self) -> None:
        # Multi-error sentence: two independent errors separated by >5 chars
        forms = ct.make_syllable_matcher("lufs_pinyin", lambda py: py, ())
        wanted = "别太晚睡了明天还要早起"
        rival = "别台湾睡了明天还要早期"
        code = "bietaiwanshuilemingtianhaiyaozaoqi"
        w_spans = ct.lookup_octagram_keys(wanted, code, False, forms, self.lex)
        r_spans = ct.lookup_octagram_keys(rival, code, False, forms, self.lex)
        events = ct.changed_span_keys(wanted, rival, w_spans, r_spans, self.lex)
        self.assertEqual(len(events), 2)
        all_good = {k for ev in events for k in ev["good"]}
        all_bad = {k for ev in events for k in ev["bad"]}
        self.assertTrue(any("太晚" in k for k in all_good))
        self.assertTrue(any("早起" in k for k in all_good))
        self.assertTrue(any("台湾" in k for k in all_bad))
        self.assertTrue(any("早期" in k for k in all_bad))

    def test_cross_segmentation_different_boundaries(self) -> None:
        forms = ct.make_syllable_matcher("lufs_pinyin", lambda py: py, ())
        wanted = "覆盖了常见的"
        rival = "覆盖乐昌见得"
        code = "fugailechangjiande"
        w_spans = ct.lookup_octagram_keys(wanted, code, False, forms, self.lex)
        r_spans = ct.lookup_octagram_keys(rival, code, False, forms, self.lex)
        events = ct.changed_span_keys(wanted, rival, w_spans, r_spans, self.lex)
        self.assertEqual(len(events), 1)
        self.assertIn("覆盖了", events[0]["good"])
        self.assertIn("常见的", events[0]["good"])
        self.assertIn("覆盖乐昌", events[0]["bad"])
        self.assertIn("乐昌见得", events[0]["bad"])

    def test_fuzzy_matcher_matches_nasal_confusion(self) -> None:
        forms = ct.make_syllable_matcher("lufs_pinyin", lambda py: py, ("an-ang", "en-eng", "in-ing"))
        # Input "zaiwanshang" should match rival "在望山" under an-ang fuzzy rule
        r_spans = ct.lookup_octagram_keys("在望山", "zaiwanshang", False, forms, self.lex)
        self.assertIn("在望山", {ct.span_key_text("在望山", sp) for sp in r_spans})

    def test_compute_changes_calibrated_insertion_and_trap_purge(self) -> None:
        entries = {
            "正常搭配": 140_000,
            "另一个词": 110_000,
            "高频搭配": 175_000,
            "测试结尾$": 150_000,
            "高分结尾$": 176_000,
            "假陷阱词": 152_000,
        }
        pairs = [
            {
                "source": f"doc{i}",
                "wanted": f"示例{i}好搭配",
                "rival": f"示例{i}假陷阱",
                "events": [{"good": ["新好搭配"], "bad": ["假陷阱词"]}],
            }
            for i in range(3)
        ]
        scores = {}
        for _, prompt in ct.SENTENCE_CONTEXTS:
            for i in range(3):
                scores[(prompt, f"示例{i}好搭配")] = -10.0
                scores[(prompt, f"示例{i}假陷阱")] = -13.5  # margin = 3.5 >= purge_margin 2.5

        consensus, changes = ct.compute_changes(
            pairs, scores, entries, self.lex,
            min_margin=1.5, min_sources=3, max_delta=20_000, purge_margin=2.5, step_scale=5_000.0,
        )
        self.assertEqual(consensus, 3)
        # Missing good key must be inserted on the real Octagram scale (>= col_lo), never 20,000!
        self.assertIn("新好搭配", changes)
        self.assertGreaterEqual(changes["新好搭配"]["after"], 110_000)
        self.assertLessEqual(changes["新好搭配"]["after"], 175_000)
        # Strong trap key must be purged cleanly (after == 0)
        self.assertIn("假陷阱词", changes)
        self.assertEqual(changes["假陷阱词"]["after"], 0)

        for missing in (True, False):
            review = scores.copy()
            key = (ct.SENTENCE_CONTEXTS[-1][1], "示例0好搭配")
            if missing:
                del review[key]
            else:
                review[key] = -16
            _, reviewed = ct.compute_changes(
                pairs, scores, entries, self.lex, min_margin=1.5,
                min_sources=3, max_delta=20_000, review_scores=review,
            )
            self.assertNotIn("假陷阱词", reviewed)
            self.assertEqual(changes["新好搭配"], reviewed["新好搭配"])

        _, single = ct.compute_changes(
            pairs[:1], scores, entries, self.lex, min_margin=1.5,
            min_sources=1, max_delta=10_000, review_scores=scores, review_full_only=True,
        )
        self.assertIn("新好搭配", single)
        self.assertNotIn("假陷阱词", single)
        _, double = ct.compute_changes(
            pairs[:2], scores, entries, self.lex, min_margin=1.5,
            min_sources=1, max_delta=10_000, review_scores=scores, review_full_only=True,
        )
        self.assertEqual(double["假陷阱词"]["after"], 0)

    def test_mixed_jianpin_cannot_purge_bad_keys(self) -> None:
        entries = {
            "正常搭配": 140_000,
            "另一个词": 110_000,
            "高频搭配": 175_000,
            "提出了": 176_000,
        }
        pairs = [
            {
                "source": f"doc{i}",
                "wanted": f"示例{i}太吵了",
                "rival": f"示例{i}提出了",
                "events": [{"good": ["新简拼词"], "bad": ["提出了"]}],
                "inputs": [["lufs_pinyin", "mixed", "tcl"]],
            }
            for i in range(3)
        ]
        scores = {}
        for _, prompt in ct.SENTENCE_CONTEXTS:
            for i in range(3):
                scores[(prompt, f"示例{i}太吵了")] = -10.0
                scores[(prompt, f"示例{i}提出了")] = -14.0

        _, changes = ct.compute_changes(
            pairs, scores, entries, self.lex,
            min_margin=1.5, min_sources=3, max_delta=20_000, purge_margin=2.5, step_scale=5_000.0,
        )
        # Mixed-jianpin may still add missing good keys, but must NOT purge/demote valid rival keys
        self.assertIn("新简拼词", changes)
        self.assertNotIn("提出了", changes)

    def test_compute_changes_prefers_existing_good_entry_to_consolidate_votes(self) -> None:
        entries = {"已有搭配": 135_000, "另一个词": 110_000, "高频搭配": 175_000}
        pairs = [
            {
                "source": f"doc{i}",
                "wanted": f"前文{i}已有搭配",
                "rival": f"前文{i}错误结果",
                "events": [{"good": [f"文{i}已有", "已有搭配"], "bad": []}],
            }
            for i in range(3)
        ]
        scores = {
            (prompt, txt): (-10.0 if "已有" in txt else -14.0)
            for _, prompt in ct.SENTENCE_CONTEXTS
            for i in range(3)
            for txt in (f"前文{i}已有搭配", f"前文{i}错误结果")
        }
        _, changes = ct.compute_changes(
            pairs, scores, entries, self.lex,
            min_margin=1.5, min_sources=3, max_delta=20_000,
        )
        self.assertIn("已有搭配", changes)
        self.assertGreater(changes["已有搭配"]["after"], 135_000)


if __name__ == "__main__":
    unittest.main()
