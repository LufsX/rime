#!/usr/bin/env python3
"""基于多领域独立训练语料的 Viterbi 词边界提取与动态搭配权重构建工具。"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import gzip
import json
import math
from pathlib import Path
import subprocess
import tempfile

import build_gram as bg
from contrastive import gram_entries

STEP_PENALTY = 18.420680743952367 + 6.0


def build_lex_helpers(lex: bg.Lexicon):
    max_wt_by_py: dict[str, int] = {}
    second_wt_by_py: dict[str, int] = {}
    lex_word_by_py: dict[str, tuple[int, str]] = {}
    for w, wt in lex.all_words.items():
        if 1 <= len(w) <= 3:
            for py in lex.word_pys[w]:
                cur = max_wt_by_py.get(py, 0)
                if wt > cur:
                    second_wt_by_py[py] = cur
                    max_wt_by_py[py] = wt
                elif wt > second_wt_by_py.get(py, 0):
                    second_wt_by_py[py] = wt
        if len(w) in (3, 4):
            for py in lex.word_pys[w]:
                if wt > lex_word_by_py.get(py, (0, ""))[0]:
                    lex_word_by_py[py] = (wt, w)
    return max_wt_by_py, second_wt_by_py, lex_word_by_py


def viterbi_segment(phrase: str, lex: bg.Lexicon) -> list[str]:
    """按词典对数权重做精确 Viterbi 切词，与 librime Poet 词边界一致。"""
    n = len(phrase)
    dp = [-1e18] * (n + 1)
    prev = [0] * (n + 1)
    dp[0] = 0.0
    for i in range(n):
        base = dp[i]
        matched_1 = False
        for wlen in range(1, min(4, n - i) + 1):
            w = phrase[i : i + wlen]
            wt = lex.all_words.get(w)
            if wt is not None:
                if wlen == 1:
                    matched_1 = True
                cand = base + math.log(max(wt, 1)) - STEP_PENALTY
                if cand > dp[i + wlen]:
                    dp[i + wlen] = cand
                    prev[i + wlen] = i
        if not matched_1:
            cand = base - 35.0
            if cand > dp[i + 1]:
                dp[i + 1] = cand
                prev[i + 1] = i
    words: list[str] = []
    cur = n
    while cur > 0:
        p = prev[cur]
        words.append(phrase[p:cur])
        cur = p
    words.reverse()
    return words


def best_split(key: str, lex: bg.Lexicon) -> tuple[str, str] | None:
    n = len(key)
    cuts = (1, 2) if n == 3 else (1, 2, 3)
    best_pair = None
    best_score = -1e18
    for c in cuts:
        left, right = key[:c], key[c:]
        wl = lex.all_words.get(left)
        wr = lex.all_words.get(right)
        if wl and wr:
            sc = math.log(max(wl, 1)) + math.log(max(wr, 1))
            if n == 4 and c == 2:
                sc += 1.0
            if sc > best_score:
                best_score = sc
                best_pair = (left, right)
    return best_pair


def extract_viterbi_stats(
    corpus: Path, lex: bg.Lexicon, *, pair_word_df: Counter[str] | None = None,
) -> tuple[list[str], list[int], int, Counter[str], dict[str, tuple[int, int, tuple[int, ...]]]]:
    """直接从多来源 .tsv/.tsv.gz 训练文档做 Viterbi 词边界统计。"""
    source_ids: dict[str, int] = {}
    docs_per_src: list[int] = []
    per_src_df: list[Counter[str]] = []
    key_tf: Counter[str] = Counter()
    comp_tf: Counter[str] = Counter()
    total_words = 0

    opener = gzip.open if corpus.suffix == ".gz" else open
    with opener(corpus, "rt", encoding="utf-8") as stream:
        for number, line in enumerate(stream, 1):
            source, sep, text = line.rstrip("\r\n").partition("\t")
            if not source.strip() or not sep:
                raise ValueError(f"{corpus}:{number} 缺少来源或训练片段")
            sid = source_ids.get(source)
            if sid is None:
                sid = len(source_ids)
                source_ids[source] = sid
                docs_per_src.append(0)
                per_src_df.append(Counter())
            docs_per_src[sid] += 1
            doc_keys: set[str] = set()
            doc_words: set[str] = set()
            for phrase in text.split("\t"):
                if not bg.HAN_RE.fullmatch(phrase):
                    raise ValueError("训练片段须为纯汉字，多个片段用制表符分隔")
                if len(phrase) < 3:
                    continue
                words = viterbi_segment(phrase, lex)
                total_words += len(words)
                for w in words:
                    if len(w) <= 3:
                        comp_tf[w] += 1
                    if pair_word_df is not None and len(w) == 2:
                        doc_words.add(w)
                for t in range(1, len(words)):
                    k2 = words[t - 1] + words[t]
                    if pair_word_df is not None:
                        if len(k2) == 2:
                            doc_keys.add(k2)
                            key_tf[k2] += 1
                        continue
                    if 3 <= len(k2) <= 4:
                        doc_keys.add(k2)
                        key_tf[k2] += 1
                    if t >= 2:
                        k3 = words[t - 2] + k2
                        if 3 <= len(k3) <= 4:
                            doc_keys.add(k3)
                            key_tf[k3] += 1
            per_src_df[sid].update(doc_keys)
            if pair_word_df is not None:
                pair_word_df.update(doc_words)

    sources = [s for s, _ in sorted(source_ids.items(), key=lambda x: x[1])]
    n_src = len(sources)
    records: dict[str, tuple[int, int, tuple[int, ...]]] = {}
    for k, tf in key_tf.items():
        dfs = tuple(per_src_df[i][k] for i in range(n_src))
        records[k] = (sum(dfs), tf, dfs)
    return sources, docs_per_src, max(total_words, 1), comp_tf, records


def source_counts(header: str) -> tuple[list[int], int]:
    fields = dict(token.split("=", 1) for token in header.lstrip("# ").split())
    sizes = [int(fields[f"src{i}"]) for i in range(sum(k.startswith("src") for k in fields))]
    if not sizes or min(sizes) <= 0 or int(fields.get("total_docs", sum(sizes))) != sum(sizes):
        raise ValueError("来源文档数与统计表头不一致")
    return sizes, int(fields["total_positions"])


def load_precomputed_stats(
    keys_path: Path, comp_path: Path, source_names: list[str], *, min_df: int = 1, single_source_df: int = 1,
    pair_word_df: Counter[str] | None = None,
) -> tuple[list[str], list[int], int, dict[str, int], dict[str, tuple[int, int, tuple[int, ...]]]]:
    comp_tf: dict[str, int] = {}
    with comp_path.open(encoding="utf-8") as f:
        for line in f:
            w, df_s, tf_s = line.rstrip("\n").split("\t")
            comp_tf[w] = int(tf_s)
            if pair_word_df is not None and len(w) == 2:
                pair_word_df[w] = int(df_s)

    records: dict[str, tuple[int, int, tuple[int, ...]]] = {}
    with keys_path.open(encoding="utf-8") as f:
        docs_per_src, total_pos = source_counts(f.readline())
        n_src = len(docs_per_src)
        if source_names and (len(source_names) != n_src or len(set(source_names)) != n_src):
            raise ValueError("来源名须与统计表各列一一对应")
        sources = source_names or [f"src{i}" for i in range(n_src)]
        for line in f:
            key, df, tf, _, *counts = line.rstrip("\n").split("\t")
            if len(counts) != n_src:
                raise ValueError(f"{key} 来源列数与表头不符")
            total = int(df)
            if total < min_df or (total < single_source_df and counts.count("0") >= n_src - 1):
                continue
            records[key] = (total, int(tf), tuple(map(int, counts)))
    return sources, docs_per_src, max(total_pos, 1), comp_tf, records


def boundary_pairs(
    base: dict[str, int], lex: bg.Lexicon, total_words: int, comp_tf: dict[str, int],
    records: dict[str, tuple[int, int, tuple[int, ...]]], word_df: Counter[str],
    priors: list[Path], protected: set[str], *, min_df: int = 6, min_sources: int = 2,
    min_pmi: float = -0.8, max_new: int = 650_000,
) -> dict[str, int]:
    """仅补入被切成两个单字的搭配。完整双字词和同音搭配都参与竞争。"""
    supported = set()
    for path in priors:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                _, left, right, logp, pmi = line.split()
                if float(logp) >= -6 and float(pmi) >= 2.2:
                    supported.add(left + right)

    dominant: Counter[str] = Counter()
    for word, count in word_df.items():
        for reading in lex.word_pys.get(word, ()):
            dominant[reading] = max(dominant[reading], count)

    candidates = []
    for key, (df, tf, counts) in records.items():
        if len(key) != 2 or key in lex.all_words or key in base or key in protected:
            continue
        sources = sum(n > 0 for n in counts)
        if df < min_df or sources < min_sources:
            continue
        left, right = key
        if not lex.char_pys.get(left) or not lex.char_pys.get(right):
            continue
        reading = f"{lex.char_pys[left][0]} {lex.char_pys[right][0]}"
        dominant[reading] = max(dominant[reading], df)
        pmi = math.log(tf * total_words / (comp_tf[left] * comp_tf[right]))
        candidates.append((key, df, sources, pmi, reading))

    updates = {}
    for key, df, sources, pmi, reading in candidates:
        if df * 4 < dominant[reading] or pmi < min_pmi:
            continue
        score = (
            99_000 + 2_000 * min(pmi, 6) + 1_400 * min(sources, 6)
            + 1_300 * min(math.log2(df / 6), 6) + 2_000 * (key in supported)
        )
        updates[key] = round(min(127_000, score))
    if max_new > 0 and len(updates) > max_new:
        return dict(sorted(updates.items(), key=lambda item: (-item[1], item[0]))[:max_new])
    return updates


def compute_dynamic_updates(
    base: dict[str, int],
    sources: list[str],
    docs_per_src: list[int],
    total_words: int,
    comp_tf: dict[str, int],
    records: dict[str, tuple[int, int, tuple[int, ...]]],
    lex: bg.Lexicon,
    cross_only: set[str],
    *,
    min_sources: int = 2,
    min_df: int = 4,
    single_min_df: int = 20,
    min_pmi: float = 0.5,
    typo_ratio: float = 3.5,
    fuzzy_typo_ratio: float = 8.0,
    max_share_cap: float = 0.92,
    src_cap: float = 32.0,
    base_wt: float = 101_000.0,
    c_ev: float = 1_100.0,
    c_ent: float = 6_000.0,
    c_pmi: float = 1_800.0,
    c_flu: float = 1_200.0,
    c_comp: float = 1_200.0,
    c_freq: float = 600.0,
    c_dom: float = 2_500.0,
    min_wt: int = 100_000,
    max_wt: int = 133_000,
    max_new: int = 650_000,
    blend_existing: bool = True,
    blend_alpha: float = 0.25,
    blend_margin: int = 8_000,
) -> dict[str, int]:
    """按跨来源熵、经验 PMI、同音竞争与防错字门控计算动态搭配权重。"""
    if not sources or not cross_only.issubset(sources):
        raise ValueError("训练语料为空或缺少指定的来源")
    cross_only_idx = {sources.index(s) for s in cross_only}
    n_total_src = len(sources)
    log2_n = math.log2(max(n_total_src, 2))
    max_wt_by_py, second_wt_by_py, lex_word_by_py = build_lex_helpers(lex)

    # 第一遍：统计全量候选（含 base 已有项）的精确/模糊同音优势表，防止低频错字入库。
    exact_top: dict[str, list[tuple[int, str]]] = defaultdict(list)
    fuzzy_top: dict[str, list[tuple[int, str]]] = defaultdict(list)
    split_cache: dict[str, tuple[str, str, str, str]] = {}

    for key, (sum_df, _, _) in records.items():
        sp = best_split(key, lex)
        if sp is None:
            continue
        left, right = sp
        pl = lex.word_pys.get(left)
        pr = lex.word_pys.get(right)
        py = f"{pl[0]} {pr[0]}" if (pl and pr) else ""
        fpy = bg.fuzzy_py(py) if py else ""
        split_cache[key] = (left, right, py, fpy)
        for tbl, kpy in ((exact_top, py), (fuzzy_top, fpy)):
            if not kpy:
                continue
            lst = tbl[kpy]
            if len(lst) < 2:
                lst.append((sum_df, key))
                if len(lst) == 2 and lst[1][0] > lst[0][0]:
                    lst[0], lst[1] = lst[1], lst[0]
            elif sum_df > lst[0][0]:
                lst[1] = lst[0]
                lst[0] = (sum_df, key)
            elif sum_df > lst[1][0]:
                lst[1] = (sum_df, key)

    new_cands: list[tuple[float, str, int]] = []
    existing_updates: dict[str, int] = {}

    for key, (sum_df, tf, dfs) in records.items():
        in_base = key in base
        if in_base and not blend_existing:
            continue
        if lex.is_broken_3char_prefix(key):
            continue
        sp_info = split_cache.get(key)
        if sp_info is None:
            continue
        left, right, py, fpy = sp_info

        support = [i for i, d in enumerate(dfs) if d > 0]
        n_src = len(support)
        if n_src < min_sources or sum_df < min_df:
            continue
        if n_src == 1 and (sum_df < single_min_df or support[0] in cross_only_idx):
            continue

        rates = [dfs[i] * (150_000.0 / max(docs_per_src[i], 1)) for i in range(n_total_src)]
        rsum = sum(rates)
        ent = -sum((r / rsum) * math.log2(r / rsum) for r in rates if r > 0) / log2_n if rsum > 0 else 0.0
        max_share = (max(rates) / rsum) if rsum > 0 else 1.0
        if n_src >= 2 and max_share > max_share_cap and sum_df < 200:
            continue

        tf_l = max(comp_tf.get(left, 1), 1)
        tf_r = max(comp_tf.get(right, 1), 1)
        pmi = math.log((tf * total_words) / (tf_l * tf_r))
        clp = math.log(tf / tf_l)
        if pmi < min_pmi:
            continue

        is_strict_dom = True
        homo_ratio = 1.0
        if py and typo_ratio > 0:
            etop = exact_top.get(py, ())
            if etop:
                dom_df, dom_k = etop[0]
                if dom_k != key:
                    is_strict_dom = False
                    homo_ratio = sum_df / max(dom_df, 1)
                    if dom_df >= typo_ratio * sum_df:
                        continue
                elif len(etop) >= 2 and sum_df < 2.0 * etop[1][0]:
                    is_strict_dom = False
            ftop = fuzzy_top.get(fpy, ()) if fpy else ()
            if ftop and ftop[0][1] != key and ftop[0][0] >= fuzzy_typo_ratio * sum_df:
                continue
            if key not in lex.all_words:
                lw_wt, lw = lex_word_by_py.get(py, (0, ""))
                if lw and lw != key and lw_wt >= 25_000 and (not is_strict_dom or sum_df < 30):
                    continue

        ev_sum = sum(math.log2(1.0 + min(rates[i], src_cap)) for i in support)
        pmi_term = max(-1.5, min(5.0, pmi - 3.0))
        flu_term = max(-2.0, min(2.0, (clp + 6.0) * 0.5))

        r_wt = max(lex.all_words.get(right, 1), 1)
        r_comp = 0.0
        pr = lex.word_pys.get(right)
        if pr:
            r_max = max_wt_by_py.get(pr[0], r_wt)
            r_sec = second_wt_by_py.get(pr[0], 0)
            if r_max > r_wt:
                r_comp = min(3.0, math.log2(r_max / r_wt))
            elif r_sec > 0 and r_wt < r_sec * 3:
                r_comp = 0.5
        safe_comp = r_comp if (is_strict_dom and n_src >= 3) else 0.0
        freq_term = max(-1.5, min(1.0, (11.0 - math.log(r_wt)) * 0.2))
        dom_pen = 0.0 if homo_ratio >= 0.99 else max(-2.5, math.log2(max(homo_ratio, 0.05)))

        score = (
            base_wt
            + c_ev * ev_sum
            + c_ent * ent
            + c_pmi * pmi_term
            + c_flu * flu_term
            + c_comp * safe_comp
            + c_freq * freq_term
            + c_dom * dom_pen
        )
        weight = round(max(min_wt, min(max_wt, score)))

        if in_base:
            old_wt = base[key]
            if weight > old_wt + blend_margin and n_src >= 3 and is_strict_dom:
                new_wt = round(old_wt + blend_alpha * (weight - old_wt))
                if new_wt > old_wt:
                    existing_updates[key] = new_wt
        else:
            rank_val = ev_sum + 2.5 * ent + 0.5 * min(4.0, max(0.0, pmi)) + (0.5 if is_strict_dom else -1.0)
            new_cands.append((rank_val, key, weight))

    if max_new > 0 and len(new_cands) > max_new:
        new_cands.sort(key=lambda x: (-x[0], x[1]))
        new_cands = new_cands[:max_new]

    updates = dict(existing_updates)
    for _, k, w in new_cands:
        updates[k] = w
    return updates


def adjust(base: dict[str, int], corpus: Path, lex: bg.Lexicon, cross_only: set[str], **kwargs) -> dict[str, int]:
    sources, docs_per_src, total_words, comp_tf, records = extract_viterbi_stats(corpus, lex)
    return compute_dynamic_updates(base, sources, docs_per_src, total_words, comp_tf, records, lex, cross_only, **kwargs)


def merge_distilled(
    entries: dict[str, int], lex: bg.Lexicon, protected: set[str], docs_per_src: list[int],
    stage1: Path, continuations: Path, weights: Path,
) -> int:
    """合并 mode 2 单词元续接。跨来源证据不足时只保留高置信、低同音风险项。"""
    with gzip.open(weights, "rt", encoding="utf-8") as stream:
        calibration = json.load(stream)["corpus_blend"]
    if calibration["source_docs"] != docs_per_src:
        raise ValueError("词频标定与搭配统计的来源规模不一致")
    shifts = calibration["log_shifts"]
    support = {}
    with continuations.open(encoding="utf-8") as stream:
        if source_counts(stream.readline())[0] != docs_per_src:
            raise ValueError("续接统计与搭配统计的来源规模不一致")
        for line in stream:
            key, df, _, _, *counts = line.rstrip("\n").split("\t")
            if len(counts) != len(docs_per_src):
                raise ValueError(f"{key} 续接统计的来源列数与表头不符")
            sources = len(counts) - counts.count("0")
            if sources >= 2 or int(df) >= 4:
                support[key] = int(df), sources

    initial_count = len(entries)
    with stage1.open(encoding="utf-8") as stream:
        for line in stream:
            mode, context, word, logp, pmi = line.rstrip("\n").split("\t")
            key = context + word
            if mode != "2" or not 4 <= len(key) <= 5 or len(word) > 2:
                continue
            if key in entries or key in protected or key in lex.all_words:
                continue
            df, sources = support.get(key, (0, 0))
            logp, pmi = float(logp), float(pmi)
            if not math.isfinite(logp) or not math.isfinite(pmi):
                continue
            if sources < 2 and (logp < -4.5 or pmi < 3.2 or word in lex.dom_char or word in lex.dom_word2):
                continue
            # 词典已提高续接词先验时，减少搭配对同一个词的额外奖励。
            score = (
                101_000 + 2_800 * max(0, min(pmi - 2, 6)) + 2_000 * (logp + 5)
                + 1_400 * min(math.log2(max(1, df)), 5) + 1_500 * min(sources, 4)
                - 3_500 * shifts.get(word, 0)
            )
            ceiling = 135_000 if sources >= 2 else 117_000
            entries[key] = round(max(100_000, min(ceiling, score)))
    return len(entries) - initial_count


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, required=True)
    parser.add_argument("--dict-dir", type=Path, help="分词时使用的基线词典目录")
    parser.add_argument("--protect", type=Path, action="append", default=[], help="已审计的搭配键 JSON 列表或映射，可重复")
    parser.add_argument("--boundary-pairs", action="store_true", help="提取两个相邻单字构成的跨词搭配")
    parser.add_argument("--bigram2", type=Path, action="append", default=[], help="底座双字蒸馏先验，可重复")
    parser.add_argument("--stage1", type=Path, help="底座蒸馏的 stage1.tsv")
    parser.add_argument("--continuations", type=Path, help="完整词边界上的上下文与续接词文档频率表")
    parser.add_argument("--weights", type=Path, help="blend-corpus 生成的词频快照")
    parser.add_argument("--corpus", type=Path, help="每行一篇文档，来源与各纯汉字片段用制表符分隔（支持 .gz）")
    parser.add_argument("--stats-keys", type=Path, help="预统计的 Viterbi 键频表（可选，百万级语料加速入口）")
    parser.add_argument("--stats-comp", type=Path, help="预统计的组件词频表（与 --stats-keys 配套）")
    parser.add_argument("--sources", nargs="*", default=[], help="与 --stats-keys 列顺序对应的来源名")
    parser.add_argument("--cross-only", action="append", default=[], help="只采纳有其他来源共同支持的领域，可重复指定")
    parser.add_argument("--min-sources", type=int, default=2)
    parser.add_argument("--min-df", type=int, help="最少文档数，二字默认 6，其余默认 4")
    parser.add_argument("--min-pmi", type=float, help="PMI 下限，二字默认 -0.8，其余默认 0.5")
    parser.add_argument("--max-new", type=int, default=650_000)
    parser.add_argument("--no-blend-existing", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.min_df is None:
        args.min_df = 6 if args.boundary_pairs else 4
    if args.min_pmi is None:
        args.min_pmi = -0.8 if args.boundary_pairs else 0.5
    if args.output.exists() or args.output.is_symlink():
        parser.error("请指定新的模型输出路径")
    if bool(args.corpus) == bool(args.stats_keys):
        parser.error("请二选一指定 --corpus 或 --stats-keys + --stats-comp")
    distillation = (args.stage1, args.continuations, args.weights)
    if any(distillation) and not all(distillation):
        parser.error("--stage1、--continuations 和 --weights 需一起提供")
    if args.bigram2 and not args.boundary_pairs:
        parser.error("--bigram2 需要 --boundary-pairs")
    if args.boundary_pairs and (args.stage1 or args.cross_only):
        parser.error("二字搭配独立构建，所有来源均需要跨来源支持")

    lex = bg.Lexicon(args.dict_dir)
    entries = gram_entries(args.base)
    protected = {key for path in args.protect for key in json.loads(path.read_text(encoding="utf-8"))}
    pair_word_df = Counter() if args.boundary_pairs else None
    if args.stats_keys:
        if not args.stats_comp:
            parser.error("使用 --stats-keys 时必须同时指定 --stats-comp")
        sources, docs_per_src, total_words, comp_tf, records = load_precomputed_stats(
            args.stats_keys, args.stats_comp, args.sources,
            pair_word_df=pair_word_df,
            min_df=args.min_df if args.stage1 else 1,
            single_source_df=math.ceil(3.5 * args.min_df) if args.stage1 and args.min_sources >= 2 else 1,
        )
    else:
        sources, docs_per_src, total_words, comp_tf, records = extract_viterbi_stats(
            args.corpus, lex, pair_word_df=pair_word_df,
        )

    if pair_word_df is not None:
        updates = boundary_pairs(
            entries, lex, total_words, comp_tf, records, pair_word_df, args.bigram2, protected,
            min_sources=args.min_sources, min_df=args.min_df, min_pmi=args.min_pmi, max_new=args.max_new,
        )
    else:
        updates = compute_dynamic_updates(
            entries, sources, docs_per_src, total_words, comp_tf, records, lex, set(args.cross_only),
            min_sources=args.min_sources,
            min_df=args.min_df,
            min_pmi=args.min_pmi,
            max_new=args.max_new,
            blend_existing=not args.no_blend_existing,
        )
    del records, comp_tf
    for key in protected:
        updates.pop(key, None)
    new_cnt = sum(1 for k in updates if k not in entries)
    boost_cnt = len(updates) - new_cnt
    entries.update(updates)
    if args.stage1:
        added = merge_distilled(entries, lex, protected, docs_per_src, args.stage1, args.continuations, args.weights)
        print(f"底座蒸馏新增 {added:,} 条")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.output.parent) as tmp:
        table = Path(tmp) / "model.tsv"
        model = Path(tmp) / "model.gram"
        with table.open("w", encoding="utf-8") as out:
            for key, weight in entries.items():
                out.write(f"{key}\t{weight}\n")
        subprocess.run([str(bg.ensure_builder()), "build", str(table), str(model)], check=True)
        args.output.hardlink_to(model)
    print(f"语料新增 {new_cnt:,} 条，存量微调 {boost_cnt:,} 条，共 {len(entries):,} 条")


if __name__ == "__main__":
    main()
