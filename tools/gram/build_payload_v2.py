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
import math
from pathlib import Path
import sys

GRAM_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(GRAM_DIR))
import build_gram as bg

OUT_DIR = bg.CACHE_DIR / "qwen35_v2"


def build_increment(args, lex: bg.Lexicon) -> None:
    """按来源归一化文档频率，为未蒸馏的词和两词组合构造句中语境。"""
    from corpus_adjust import source_counts

    seen = set()
    for path in args.exclude_contexts:
        with path.open(encoding="utf-8") as stream:
            seen.update(line.split("\t")[1] for line in stream if line.strip())
    ranks = {}
    with args.corpus_components.open(encoding="utf-8") as stream:
        for line in stream:
            word, df, _ = line.split()
            if len(word) in (2, 3) and word in lex.all_words and word not in seen and int(df) >= 10:
                ranks[word] = math.log1p(int(df)) + 0.5
    with args.corpus_keys.open(encoding="utf-8") as stream:
        sizes, _ = source_counts(stream.readline())
        for line in stream:
            key, df, _, kind, *counts = line.split()
            if len(key) != 3 or key in seen or not (int(kind) & 1) or int(df) < 6:
                continue
            rates = [int(n) * 150_000 / size for n, size in zip(counts, sizes, strict=True) if n != "0"]
            if len(rates) >= 2:
                ranks[key] = sum(math.log1p(min(50, rate)) for rate in rates) + 0.25 * len(rates)
    contexts = sorted(ranks, key=lambda key: (-ranks[key], key))[:args.context_limit]

    # gram_distill 先写每个语境的单词元，再写双词元。单词元行数取自同次运行的 v1 日志。
    targets = {}
    with args.unigrams.open(encoding="utf-8") as stream:
        for _ in range(args.single_token_count):
            mode, word, _ = stream.readline().split()
            if mode != "0":
                raise ValueError("单词元行数超出首个语境")
            if len(word) <= 2 and word in lex.all_words:
                targets[word] = lex.all_words[word]
    if not contexts or not targets:
        raise ValueError("没有可蒸馏的新上下文或目标词")
    args.out_dir.mkdir(parents=True, exist_ok=True)
    with (args.out_dir / "lexicon.tsv").open("x", encoding="utf-8") as lexicon:
        for word, weight in targets.items():
            lexicon.write(f"{word}\t{len(word)}\t0\t{weight}\n")
    with (args.out_dir / "contexts.tsv").open("x", encoding="utf-8") as output:
        for key in contexts:
            output.write(f"2\t{key}\t{len(key)}\t0\n")
    print(f"新增上下文 {len(contexts):,}，单词元目标 {len(targets):,}")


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
    parser.add_argument("--dict-dir", type=Path, help="基线词典目录")
    increment = parser.add_argument_group("增量蒸馏")
    increment.add_argument("--corpus-keys", type=Path, help="带分来源文档频率的词边界搭配表")
    increment.add_argument("--corpus-components", type=Path, help="分词组件频率表")
    increment.add_argument("--exclude-contexts", type=Path, nargs="+", help="历次蒸馏上下文表")
    increment.add_argument("--unigrams", type=Path, help="同一底座的 unigrams.tsv")
    increment.add_argument("--single-token-count", type=int, help="对应日志中 [lexicon] v1 的值")
    increment.add_argument("--context-limit", type=int, help="最多保留的新增语境数，默认 120000")
    args = parser.parse_args()
    inputs = (args.corpus_keys, args.corpus_components, args.exclude_contexts, args.unigrams, args.single_token_count)
    if args.context_limit is not None or any(item is not None for item in inputs):
        if args.context_limit is None:
            args.context_limit = 120_000
        if not all(inputs) or args.single_token_count < 1 or args.context_limit < 1:
            parser.error("请提供完整的增量输入和正数的行数上限")
        if args.expanded or args.retain_lexicon or args.retain_contexts:
            parser.error("增量蒸馏仅生成未覆盖的上下文，请去掉全量扩展选项")
        if any((args.out_dir / name).exists() for name in ("lexicon.tsv", "contexts.tsv")):
            parser.error("请为增量蒸馏指定新的输出目录")
        build_increment(args, bg.Lexicon(args.dict_dir))
        return
    args.out_dir.mkdir(parents=True, exist_ok=True)
    lex = bg.Lexicon(args.dict_dir)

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
