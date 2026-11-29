#!/usr/bin/env python3
"""Generate lexicon.tsv and contexts.tsv for the native libllama C++ full-vocab PMI distiller.

Key improvements over the earlier HTTP n_probs=120 payload:
1. Includes full base_core (len 2..4, not capped at 3) and ext_common (len 2..4) so 3-4 char stems
   like 连接池 / 抓了个 / 默认情况 / 黑板上 / 打电话 get direct next-token PMI expansion.
2. Includes all 2-char prefixes of domain_tech 3..5 char terms in tech mode so
   逃逸->分析, 栈帧->与, 词元->化, 读写->锁, 显存->优化 all get full-vocab tech PMI expansion.
3. Adds top 8,000 high-frequency 3-char functional contexts (<2char> + 的/了/得/上/里/中/前/后/下/个/过/着)
   to recover multi-word grammatical collocations like 分析的也 / 处理得非常 / 黑板上写着 / 抓了个正着.
4. Uses 3 complementary natural modes:
   - mode 0 (frag):  "常见中文语句片段："  (full lexicon contexts; unbiased base-LM unigram prior!)
   - mode 1 (tech):  "计算机科学与人工智能技术讨论：" (CS/AI/IT terms + stems)
   - mode 2 (comma): "，"                 (top 15k high-freq general contexts; pure mid-sentence fluency)
"""
from __future__ import annotations

import argparse
import collections
from pathlib import Path
import sys

GRAM_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(GRAM_DIR))
import build_gram as bg

OUT_DIR = bg.CACHE_DIR / "qwen35_v2"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", type=Path, default=OUT_DIR)
    parser.add_argument(
        "--expanded", action="store_true",
        help="Include broader mode 0 dictionary coverage and paired spoken/written modes 3 and 4",
    )
    parser.add_argument("--retain-lexicon", type=Path, action="append", default=[],
                        help="Retain entries from a previous payload that still occur in the current dictionary")
    parser.add_argument("--retain-contexts", type=Path, action="append", default=[],
                        help="Retain mode 0 and 1 rows from a previous context payload")
    args = parser.parse_args()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    lex = bg.Lexicon()

    tech_set: set[str] = set()
    for w, _ in lex.by_tier.get("domain_tech", []):
        if 2 <= len(w) <= 5 and bg.HAN_RE.fullmatch(w):
            tech_set.add(w)

    # 1. Lexicon words (v1 + v2 candidate target words, len 1..4)
    target_words: set[str] = set(lex.target_words)
    for tier in ("base_core", "ext_common", "ext_idiom", "domain_tech", "domain_food", "domain_finance", "domain_medical"):
        for w, _ in lex.by_tier.get(tier, []):
            if 2 <= len(w) <= 4 and bg.HAN_RE.fullmatch(w):
                target_words.add(w)
    for p in (bg.TOOLS / "predict/overrides.tsv", bg.TOOLS / "predict/everyday.tsv"):
        if p.is_file():
            for line in p.read_text(encoding="utf-8").splitlines():
                if not line or line.startswith("#"):
                    continue
                for tok in line.split("\t"):
                    tok = tok.strip()
                    if 1 <= len(tok) <= 4 and bg.HAN_RE.fullmatch(tok):
                        target_words.add(tok)
    for path in args.retain_lexicon:
        with path.open(encoding="utf-8") as source:
            for line in source:
                word = line.split("\t", 1)[0]
                if 1 <= len(word) <= 4 and word in lex.all_words:
                    target_words.add(word)

    lex_path = args.out_dir / "lexicon.tsv"
    with lex_path.open("w", encoding="utf-8") as f:
        for w in sorted(target_words):
            wt = lex.all_words.get(w, 1)
            is_dom = 1 if w in tech_set else 0
            f.write(f"{w}\t{len(w)}\t{is_dom}\t{wt}\n")

    # 2. Build rich context lists for modes 0 (frag), 1 (tech), 2 (comma)
    # Top 3,000 safe single chars (never drop high-freq everyday chars like 挺/晒/没/先/不/在/再)
    top_chars = [c for c in lex.ranked("base_chars", 3200, max_len=1) if c not in lex.dom_char or lex.char_wt.get(c, 0) >= 80_000]
    ev_keys: list[str] = []
    for p in (bg.TOOLS / "predict/overrides.tsv", bg.TOOLS / "predict/everyday.tsv"):
        if p.is_file():
            for line in p.read_text(encoding="utf-8").splitlines():
                if line and not line.startswith("#"):
                    k = line.split("\t", 1)[0].strip()
                    if 1 <= len(k) <= 4 and bg.HAN_RE.fullmatch(k):
                        ev_keys.append(k)

    # High-frequency 3-char functional contexts (<common 2-char> + 的/了/得/上/里/中/前/后/下/个/过/着)
    func_3char: list[str] = []
    # Also harvest common 3-char stems already verified from our previous 35B sqlite (top clp >= -3.8 on 的/了/得/上/里/个/着)
    db35_prev = bg.CACHE_DIR / "qwen35_base.sqlite3"
    if db35_prev.is_file():
        import json, sqlite3
        con = sqlite3.connect(str(db35_prev))
        cand3: dict[str, float] = {}
        FUNC_END = set("的了得上里中前后下个过着不没也都在")
        for m, k, hj in con.execute("SELECT mode, ctx, hits_json FROM stage1 WHERE mode IN ('comma','period')"):
            if len(k) != 2 or lex.all_words.get(k, 0) < 30_000 or k in lex.dom_word2:
                continue
            for w2, clp in json.loads(hj):
                if len(w2) == 1 and w2 in FUNC_END and float(clp) >= -3.6:
                    c3 = k + w2
                    if c3 not in lex.all_words and float(clp) > cand3.get(c3, -99.0):
                        cand3[c3] = float(clp)
        con.close()
        func_3char = [c for c, _ in sorted(cand3.items(), key=lambda x: -x[1])[:8000]]

    frag_ctxs = list(dict.fromkeys(
        top_chars
        + ev_keys
        + lex.ranked("base_core", 46000, max_len=4)
        + lex.ranked("ext_common", 14000, max_len=4)
        + lex.ranked("ext_idiom", 4000, max_len=4)
        + lex.ranked("ext_place", 4000, max_len=4)
        + lex.ranked("ext_person", 3000, max_len=4)
        + lex.ranked("domain_food", 2500, max_len=3)
        + lex.ranked("domain_finance", 2000, max_len=3)
        + lex.ranked("domain_medical", 4000, max_len=4)
        + lex.ranked("extra_net", 3500, max_len=3)
        + func_3char
    ))
    # Keep only valid 1..4 char Han contexts
    frag_ctxs = [k for k in frag_ctxs if 1 <= len(k) <= 4 and bg.HAN_RE.fullmatch(k)]

    # Tech contexts: ALL domain_tech (len 2..4) + ALL 2-char prefixes of 3..5 char tech terms
    tech_prefixes = []
    for w, _ in lex.by_tier.get("domain_tech", []):
        if 3 <= len(w) <= 5 and bg.HAN_RE.fullmatch(w):
            tech_prefixes.append(w[:2])
            if len(w) >= 4:
                tech_prefixes.append(w[:3])
    tech_ctxs = list(dict.fromkeys(
        lex.ranked("domain_tech", max_len=4)
        + tech_prefixes
    ))
    tech_ctxs = [k for k in tech_ctxs if 2 <= len(k) <= 4 and bg.HAN_RE.fullmatch(k)]

    # Comma contexts: top 15,000 highest-frequency daily contexts for mid-sentence spoken fluency
    comma_ctxs = list(dict.fromkeys(
        top_chars[:1200]
        + ev_keys
        + lex.ranked("base_core", 13000, max_len=3)
    ))
    comma_ctxs = [k for k in comma_ctxs if 1 <= len(k) <= 3 and bg.HAN_RE.fullmatch(k)]

    modes = [(0, frag_ctxs), (1, tech_ctxs), (2, comma_ctxs)]
    if args.expanded:
        for tier in ("base_core", "ext_common", "ext_idiom", "ext_place", "ext_person",
                     "domain_finance", "domain_medical"):
            frag_ctxs.extend(word for word in lex.ranked(tier) if lex.all_words[word] >= 10_000)
        register_ctxs = list(dict.fromkeys(
            top_chars + lex.ranked("base_core", 16000, max_len=3)
            + lex.ranked("ext_common", 4000, max_len=3)
            + lex.ranked("domain_finance", 1200, max_len=3)
            + lex.ranked("domain_medical", 1200, max_len=3)
        ))
        modes = [(0, frag_ctxs), (1, tech_ctxs), (3, register_ctxs), (4, register_ctxs)]
    for path in args.retain_contexts:
        with path.open(encoding="utf-8") as source:
            for line in source:
                mode, word, _, _ = line.rstrip("\n").split("\t")
                if mode == "0":
                    frag_ctxs.append(word)
                elif mode == "1":
                    tech_ctxs.append(word)
    ctx_path = args.out_dir / "contexts.tsv"
    counts = collections.Counter()
    with ctx_path.open("w", encoding="utf-8") as f:
        for mid, arr in modes:
            for k in dict.fromkeys(arr):
                if not 1 <= len(k) <= 4 or not bg.HAN_RE.fullmatch(k):
                    continue
                is_dom = 1 if (mid == 1 or k in tech_set) else 0
                f.write(f"{mid}\t{k}\t{len(k)}\t{is_dom}\n")
                counts[mid] += 1

    print(
        f"[payload_v2] lexicon={len(target_words):,} | contexts={sum(counts.values()):,} "
        f"(frag={counts[0]:,}, tech={counts[1]:,}, comma={counts[2]:,}, "
        f"spoken={counts[3]:,}, written={counts[4]:,}, func3={len(func_3char):,})",
        flush=True,
    )


if __name__ == "__main__":
    main()
