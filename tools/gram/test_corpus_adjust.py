#!/usr/bin/env python3
"""Unit tests for Viterbi corpus_adjust and dual-model reverse_audit (offline)."""
from __future__ import annotations

from collections import Counter
import gzip
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest

GRAM_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(GRAM_DIR))
import build_gram as bg
import contrastive as ct
import corpus_adjust as ca
import reverse_audit as ra
import calibrate


class CorpusAdjustAndAuditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.lex = bg.Lexicon()

    def test_viterbi_prevents_mid_word_fragments(self) -> None:
        # "如实反映" should segment into ["如实", "反映"], never emitting mid-word "实反映".
        words = ca.viterbi_segment("如实反映", self.lex)
        self.assertEqual(words, ["如实", "反映"])
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "docs.tsv"
            lines = [f"s{i % 3}\t如实反映\t在线下载\n" for i in range(18)]
            p.write_text("".join(lines), encoding="utf-8")
            _, _, _, _, recs = ca.extract_viterbi_stats(p, self.lex)
            self.assertIn("如实反映", recs)
            self.assertIn("在线下载", recs)
            self.assertNotIn("实反映", recs)
            self.assertNotIn("线下载", recs)

    def test_typo_dominance_blocks_rare_homophone(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "docs.tsv"
            # Dominant phrase "如实反映" (30 docs) vs rare homophone typo "如实反应" (4 docs)
            lines = [f"s{i % 3}\t如实反映\n" for i in range(30)] + [f"s{i % 2}\t如实反应\n" for i in range(4)]
            p.write_text("".join(lines), encoding="utf-8")
            updates = ca.adjust({}, p, self.lex, set(), min_sources=2, min_df=4, min_pmi=-10.0, typo_ratio=3.5)
            self.assertIn("如实反映", updates)
            self.assertNotIn("如实反应", updates)

    def test_boundary_pairs_require_independent_support_and_respect_homophones(self) -> None:
        lex = SimpleNamespace(
            char_pys={"我": ["wo"], "想": ["xiang"], "响": ["xiang"]},
            word_pys={"我响": ["wo xiang"]},
            all_words={"我": 100, "想": 90, "响": 50, "我响": 1000},
        )
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "samples.tsv"
            path.write_text("a\t我想我\t我想我\n" * 3 + "b\t我想我\n" * 3 + "b\t我响我\n", encoding="utf-8")
            words = Counter()
            _, _, total, freq, records = ca.extract_viterbi_stats(path, lex, pair_word_df=words)
        self.assertEqual(records["我想"], (6, 9, (3, 3)))
        self.assertEqual(words, {"我响": 1})
        self.assertNotIn("我响", records)
        self.assertIn("我想", ca.boundary_pairs({}, lex, total, freq, records, words, [], set()))
        self.assertNotIn("我想", ca.boundary_pairs({}, lex, total, freq, records, words, [], {"我想"}))
        words["我响"] = 25
        self.assertNotIn("我想", ca.boundary_pairs({}, lex, total, freq, records, words, [], set()))
        records["我想"] = (60, 60, (60, 0))
        self.assertNotIn("我想", ca.boundary_pairs({}, lex, total, freq, records, words, [], set()))

    def test_source_balance_caps_an_outlier_and_rejects_partial_rows(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "counts.tsv"
            path.write_text("甲\t1020\t990\t10\t10\t10\n乙\t50\t20\t10\t10\t10\n丙\t60\t60\t0\t0\t0\n")
            evidence = calibrate.corpus_evidence(path, [100_000] * 4)
            self.assertEqual(evidence["甲"][0], evidence["乙"][0])
            self.assertNotIn("丙", evidence)
            with self.assertRaises(ValueError):
                calibrate.corpus_evidence(path, [100_000] * 5)

    def test_distilled_prior_compensation_and_protection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            counts, scores, weights = [Path(td) / path for path in ("counts.tsv", "scores.tsv", "weights.gz")]
            counts.write_text(
                "# total_docs=200 total_positions=900 src0=100 src1=100\n"
                "甲乙丙你\t6\t6\t1\t3\t3\n甲乙丙他\t6\t6\t1\t3\t3\n"
            )
            scores.write_text(
                "2\t甲乙丙\t你\t-3\t5\n2\t甲乙丙\t他\t-3\t5\n2\t丙乙甲\t你\t-5\t6\n"
                "2\t乙丙甲\t你\t-3\t5\n2\t丙甲乙\t他\t-3\t5\n"
            )
            with gzip.open(weights, "wt") as stream:
                json.dump({"corpus_blend": {"source_docs": [100, 100], "log_shifts": {"你": 0.4}}}, stream)
            base = {"丙甲乙他": 123_000}
            added = ca.merge_distilled(base, self.lex, {"乙丙甲你"}, [100, 100], scores, counts, weights)
            self.assertEqual(added, 2)
            self.assertEqual(base["丙甲乙他"], 123_000)
            self.assertEqual(base["甲乙丙他"] - base["甲乙丙你"], 1_400)
            with self.assertRaises(ValueError):
                ca.merge_distilled(base, self.lex, set(), [50, 150], scores, counts, weights)

    def test_reverse_audit_counts_a_sentence_once_and_never_raises_low_scores(self) -> None:
        events = [{"good": [], "bad": ["甲乙丙", "乙丙丁"]}] * 2
        pairs = [
            {"source": src, "wanted": src + "甲", "rival": src + "乙", "events": events, "culprits": ["甲乙丙"]}
            for src in ("一", "二")
        ]
        scores = {}
        for _, prompt in ct.SENTENCE_CONTEXTS:
            for pair in pairs:
                scores[prompt, pair["wanted"]] = -2
                scores[prompt, pair["rival"]] = -9
        entries = {"甲乙丙": 100_000, "乙丙丁": 99_000}
        _, changes = ra.compute_demotions(pairs * 2, scores, scores, entries, self.lex, {}, {"甲乙丙": 2})
        self.assertEqual(changes, {})
        entries.update({str(i): 130_000 for i in range(300)})
        _, changes = ra.compute_demotions(pairs, scores, scores, entries, self.lex, {}, {}, purge_zero_df=False)
        self.assertEqual(changes, {})

    def test_reverse_audit_dual_consensus_and_rear_protection(self) -> None:
        entries = {
            "自回音": 170_000,   # non-word zero-df trap -> should purge
            "懂了$": 152_000,    # rear-$ -> should soft-demote, never purge
            "正常词": 110_000,
            "高分词": 176_000,
            "普通结尾$": 144_000,
            "高频结尾$": 178_000,
        }
        pairs = [
            {
                "source": f"src{i}",
                "wanted": f"测试{i}自然句",
                "rival": f"测试{i}自回音",
                "events": [{"good": ["自然句"], "bad": ["自回音"]}],
            }
            for i in range(2)
        ] + [
            {
                "source": f"src{i}",
                "wanted": f"测试{i}动了",
                "rival": f"测试{i}懂了",
                "events": [{"good": ["动了$"], "bad": ["懂了$"]}],
            }
            for i in range(2)
        ]
        s1 = {}
        s2 = {}
        for _, prompt in ct.SENTENCE_CONTEXTS:
            for pair in pairs:
                s1[(prompt, pair["wanted"])] = -8.0
                s1[(prompt, pair["rival"])] = -14.0
                s2[(prompt, pair["wanted"])] = -8.5
                s2[(prompt, pair["rival"])] = -14.5

        consensus, changes = ra.compute_demotions(
            pairs, s1, s2, entries, self.lex, corpus_df={}, good_cnt={},
            min_margin=2.0, min_sources=2, max_delta=20_000, step_scale=4_500.0, purge_margin=3.0,
        )
        self.assertEqual(consensus, 4)
        self.assertEqual(changes["自回音"]["after"], 0)
        self.assertGreater(changes["懂了$"]["after"], 0)
        self.assertLess(changes["懂了$"]["after"], 152_000)

        # If model 2 disagrees in one context, key must not be touched
        s2_disagree = dict(s2)
        s2_disagree[(ct.SENTENCE_CONTEXTS[0][1], "测试0自然句")] = -15.0
        _, changes2 = ra.compute_demotions(
            pairs, s1, s2_disagree, entries, self.lex, corpus_df={}, good_cnt={},
            min_margin=2.0, min_sources=2, max_delta=20_000, step_scale=4_500.0, purge_margin=3.0,
        )
        self.assertNotIn("自回音", changes2)


if __name__ == "__main__":
    unittest.main()
