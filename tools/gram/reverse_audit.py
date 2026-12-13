#!/usr/bin/env python3
"""双模型反向错误搭配审计：在多领域训练句上回放挖掘反复误抢的陷阱搭配，经双教师三语境一致确认后保守降权。"""
from __future__ import annotations

import argparse
import collections
from concurrent.futures import ThreadPoolExecutor
import json
import math
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time

GRAM_DIR = Path(__file__).resolve().parent
TOOLS_DIR = GRAM_DIR.parent
for _p in (str(GRAM_DIR), str(TOOLS_DIR / "bench")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import build_gram as bg
import contrastive as ct
import run_bench as bench


def load_corpora(paths: list[Path], lex: bg.Lexicon) -> list[ct.Sample]:
    samples: list[ct.Sample] = []
    seen: set[str] = set()
    for path in paths:
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line or line.startswith("#"):
                continue
            src, text, py = line.split("\t")
            syls = tuple(py.split())
            if text in seen or len(text) != len(syls):
                continue
            if any(s not in lex.char_pys.get(c, ()) for c, s in zip(text, syls)):
                continue
            seen.add(text)
            samples.append(ct.Sample(src.strip(), text, syls))
    return samples


def mine_traps(args) -> None:
    t0 = time.time()
    if args.output.exists() or args.output.is_symlink():
        raise FileExistsError(args.output)
    lex = bg.Lexicon(bench.ROOT / "dicts")
    entries = ct.gram_entries(args.gram)
    samples = load_corpora(args.corpus, lex)
    probe = args.probe or bench.ensure_probe()

    profiles: list[tuple[str, tuple[str, ...]]] = [("exact", ())]
    if args.include_nasal:
        profiles.append(("nasal", tuple(bench.FUZZY_GROUPS["nasal"])))

    key_bad_srcs: dict[str, set[str]] = collections.defaultdict(set)
    key_bad_cnt: collections.Counter[str] = collections.Counter()
    key_good_cnt: collections.Counter[str] = collections.Counter()
    all_pairs: dict[tuple[str, str], dict] = {}
    counted_bad: set[tuple[str, str]] = set()
    counted_good: set[tuple[str, str]] = set()
    correct: set[str] = set()

    for prof_name, frules in profiles:
        with tempfile.TemporaryDirectory(prefix="audit-mine-") as td:
            ok, prisms = bench.build_temp_user_dir(Path(td), args.gram, frules, schemas=("lufs_pinyin",))
            if not ok:
                raise RuntimeError(f"Deploy failed: {prisms}")
            cmds = [f"TOP\t1\t{''.join(s.pinyin)}" for s in samples]
            chunks = [cmds[i : i + 1000] for i in range(0, len(cmds), 1000)]
            with ThreadPoolExecutor(max_workers=6) as pool:
                rows = [
                    r
                    for part in pool.map(lambda ch: bench.run_probe_session(probe, Path(td), "lufs_pinyin", ch), chunks)
                    for r in part
                ]

        if len(rows) != len(samples) or any(len(row) < 3 or row[0] != "TOP" for row in rows):
            raise RuntimeError(f"{prof_name} 回放结果不完整")
        forms = ct.make_syllable_matcher("lufs_pinyin", lambda py: py, frules)
        for sample, row in zip(samples, rows, strict=True):
            wanted = sample.text
            rival = row[2]
            if rival == wanted:
                correct.add(wanted)
                continue
            if not rival or len(rival) != len(wanted) or not bg.HAN_RE.fullmatch(rival):
                continue
            code = "".join(sample.pinyin)
            w_spans = ct.lookup_octagram_keys(wanted, code, False, forms, lex)
            if not w_spans:
                continue
            r_spans = ct.lookup_octagram_keys(rival, code, False, forms, lex)
            events = ct.changed_span_keys(wanted, rival, w_spans, r_spans, lex)
            if not events:
                continue
            pair_bad_keys: set[str] = set()
            for ev in events:
                for gk in ev["good"]:
                    if gk in entries and (wanted, gk) not in counted_good:
                        counted_good.add((wanted, gk))
                        key_good_cnt[gk] += 1
                bad_existing = [bk for bk in ev["bad"] if bk in entries]
                if bad_existing:
                    culprit = max(bad_existing, key=lambda k: (entries[k], -len(k), k))
                    pair_bad_keys.add(culprit)
            # 同一句在全拼、模糊音或多个错误区间反复触发同一个键，只计一次。
            for bad in pair_bad_keys:
                if (wanted, bad) not in counted_bad:
                    counted_bad.add((wanted, bad))
                    key_bad_srcs[bad].add(sample.source)
                    key_bad_cnt[bad] += 1
            if pair_bad_keys:
                rec = all_pairs.setdefault(
                    (wanted, rival),
                    {
                        "source": sample.source,
                        "wanted": wanted,
                        "rival": rival,
                        "profiles": [],
                        "events": events,
                        "culprits": sorted(pair_bad_keys),
                    },
                )
                if prof_name not in rec["profiles"]:
                    rec["profiles"].append(prof_name)

    risky_keys = {
        k
        for k, cnt in key_bad_cnt.items()
        if len(key_bad_srcs[k]) >= args.min_bad_sources and cnt >= args.min_bad_cnt and cnt > key_good_cnt[k]
    }
    # 在首选正确的训练句中检查同一搭配，避免只从错误区间统计正例。
    exact_forms = ct.make_syllable_matcher("lufs_pinyin", lambda py: py, ())
    for sample in samples:
        if sample.text not in correct:
            continue
        text = sample.text
        substrings = {text[i:i + size] for size in (3, 4, 5) for i in range(len(text) - size + 1)}
        substrings.update(text[-size:] + "$" for size in (2, 3, 4))
        if risky_keys.isdisjoint(substrings):
            continue
        spans = ct.lookup_octagram_keys(text, "".join(sample.pinyin), False, exact_forms, lex)
        for span in spans:
            key = ct.span_key_text(text, span)
            if key in risky_keys and (text, key) not in counted_good:
                counted_good.add((text, key))
                key_good_cnt[key] += 1
    selected_pairs: list[dict] = []
    key_used: collections.Counter[str] = collections.Counter()
    ranked_pairs = sorted(
        all_pairs.values(),
        key=lambda p: (
            "exact" in p["profiles"],
            max((key_bad_cnt[k] for k in p["culprits"] if k in risky_keys), default=0),
            p["source"],
            p["wanted"],
        ),
        reverse=True,
    )
    for pair in ranked_pairs:
        hits = [k for k in pair["culprits"] if k in risky_keys and key_used[k] < args.max_pairs_per_key]
        if hits:
            pair["culprits"] = hits
            selected_pairs.append(pair)
            for k in hits:
                key_used[k] += 1
            if len(selected_pairs) >= args.max_pairs:
                break

    manifest = {
        "gram": str(args.gram),
        "gram_sha256": ct.digest(args.gram.read_bytes()),
        "total_samples": len(samples),
        "risky_key_count": len(risky_keys),
        "key_good_cnt": {k: key_good_cnt[k] for k in risky_keys},
        "key_bad_cnt": {k: key_bad_cnt[k] for k in risky_keys},
        "pairs": selected_pairs,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(manifest, stream, ensure_ascii=False)
    print(f"Mined {len(risky_keys):,} trap keys -> {len(selected_pairs):,} pairs ({time.time()-t0:.1f}s)", flush=True)


def compute_demotions(
    pairs: list[dict],
    s1: dict[tuple[str, str], float],
    s2: dict[tuple[str, str], float],
    entries: dict[str, int],
    lex: bg.Lexicon,
    corpus_df: dict[str, int],
    good_cnt: dict[str, int],
    *,
    min_margin: float = 2.0,
    min_sources: int = 2,
    bad_good_ratio: float = 2.0,
    max_delta: int = 20_000,
    step_scale: float = 4_500.0,
    purge_margin: float = 3.0,
    purge_zero_df: bool = True,
    allow_rear: bool = True,
) -> tuple[int, dict[str, dict]]:
    col_lo, _, rear_lo, _ = ct.infer_gram_bounds(entries)
    prompts = [p for _, p in ct.SENTENCE_CONTEXTS]
    bad_votes: dict[str, dict[str, list[float]]] = collections.defaultdict(lambda: collections.defaultdict(list))
    disputed: set[str] = set()
    voted: set[tuple[str, str]] = set()
    consensus_pairs = 0

    for pair in pairs:
        w, r = pair["wanted"], pair["rival"]
        if not all((p, w) in s1 and (p, r) in s1 and (p, w) in s2 and (p, r) in s2 for p in prompts):
            continue
        m1 = [s1[p, w] - s1[p, r] for p in prompts]
        m2 = [s2[p, w] - s2[p, r] for p in prompts]
        events = pair.get("events", [])
        if any(x <= -1.0 for x in m1) or any(x <= -1.0 for x in m2):
            for ev in events:
                disputed.update(ev.get("bad", ()))
                disputed.update(ev.get("good", ()))
            continue
        if not (
            all(math.isfinite(x) and x >= min_margin for x in m1)
            and all(math.isfinite(x) and x >= min_margin for x in m2)
        ):
            continue
        strength = min(min(m1), min(m2))
        src = pair["source"]
        consensus_pairs += 1
        for ev in events:
            bad_cands = [k for k in ev.get("bad", ()) if k in entries]
            if bad_cands:
                culprit = max(bad_cands, key=lambda k: (entries[k], -len(k), k))
                if "culprits" in pair and culprit not in pair["culprits"]:
                    continue
                if (w, culprit) in voted:
                    continue
                voted.add((w, culprit))
                bad_votes[culprit][src].append(strength)

    changes: dict[str, dict] = {}
    for k, by_src in sorted(bad_votes.items()):
        if k in disputed or len(by_src) < min_sources:
            continue
        if not allow_rear and k.endswith("$"):
            continue
        total_bad = sum(len(v) for v in by_src.values())
        if good_cnt.get(k, 0) > 0 and total_bad < bad_good_ratio * good_cnt[k]:
            continue
        cdf = corpus_df.get(k.rstrip("$"), 0)
        med = statistics.median([statistics.median(v) for v in by_src.values()])
        before = entries[k]
        lo = rear_lo if k.endswith("$") else col_lo
        if purge_zero_df and cdf == 0 and k not in lex.all_words and med >= purge_margin and not k.endswith("$"):
            after = 0
        else:
            delta = min(max_delta, round(med * step_scale))
            after = max(1, lo - 6_000, before - delta)
        if after < before:
            changes[k] = {"before": before, "after": after, "sources": len(by_src), "med": round(med, 3), "cdf": cdf}
    return consensus_pairs, changes


def apply_audit(args) -> None:
    manifest = json.loads(args.pairs.read_text(encoding="utf-8"))
    if manifest["gram_sha256"] != ct.digest(args.base.read_bytes()):
        raise ValueError("待审计模型与采集竞争句对的模型不一致")
    if args.output.exists() or args.output.is_symlink():
        raise FileExistsError(args.output)
    pairs = manifest["pairs"]
    texts = {pair[f] for pair in pairs for f in ("wanted", "rival")}
    t1, s1 = ct.read_scores(args.fast_scores, texts)
    t2, s2 = ct.read_scores(args.qwen4_scores, texts)
    if t1 == t2:
        raise ValueError("双模型审计要求两个不同教师模型")
    if any((prompt, text) not in scores for _, prompt in ct.SENTENCE_CONTEXTS for text in texts for scores in (s1, s2)):
        raise ValueError("双模型三语境评分不完整，请补齐评分后再审计")
    corpus_df: dict[str, int] = {}
    if args.purge_zero_df and not args.keys:
        raise ValueError("清除零频键需要提供文档频率表 --keys")
    if args.keys:
        relevant = {k.rstrip("$") for pair in pairs for event in pair["events"] for k in event["bad"]}
        with args.keys.open(encoding="utf-8") as f:
            for line in f:
                parts = line.split("\t", 2)
                if parts[0] in relevant:
                    corpus_df[parts[0]] = int(parts[1])

    lex = bg.Lexicon(bench.ROOT / "dicts")
    entries = ct.gram_entries(args.base)
    consensus, changes = compute_demotions(
        pairs,
        s1,
        s2,
        entries,
        lex,
        corpus_df,
        manifest.get("key_good_cnt", {}),
        min_margin=args.min_margin,
        min_sources=args.min_sources,
        max_delta=args.max_delta,
        step_scale=args.step_scale,
        purge_margin=args.purge_margin,
        purge_zero_df=args.purge_zero_df,
        allow_rear=not args.no_rear,
    )
    if args.protect:
        for key in json.loads(args.protect.read_text(encoding="utf-8")):
            changes.pop(key, None)
    demoted = sum(1 for v in changes.values() if v["after"] > 0)
    purged = sum(1 for v in changes.values() if v["after"] == 0)
    for k, v in changes.items():
        if v["after"] > 0:
            entries[k] = v["after"]
        else:
            entries.pop(k, None)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.output.parent) as tmp:
        tsv = Path(tmp) / "model.tsv"
        model = Path(tmp) / "model.gram"
        with tsv.open("w", encoding="utf-8") as out:
            for k, w in entries.items():
                out.write(f"{k}\t{w}\n")
        subprocess.run([str(bg.ensure_builder()), "build", str(tsv), str(model)], check=True)
        args.output.hardlink_to(model)
    print(f"双模型一致 {consensus:,}/{len(pairs):,} 对 | 降权 {demoted:,} 条，清除 {purged:,} 条，共 {len(entries):,} 条")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(required=True)

    m = sub.add_parser("mine")
    m.add_argument("--source-root", type=Path, default=bench.ROOT, help="待回放方案和 dicts 所在目录")
    m.add_argument("--gram", type=Path, required=True)
    m.add_argument("--corpus", type=Path, nargs="+", required=True)
    m.add_argument("--output", type=Path, required=True)
    m.add_argument("--probe", type=Path)
    m.add_argument("--include-nasal", action="store_true")
    m.add_argument("--min-bad-sources", type=int, default=2)
    m.add_argument("--min-bad-cnt", type=int, default=3)
    m.add_argument("--max-pairs-per-key", type=int, default=4)
    m.add_argument("--max-pairs", type=int, default=4500)
    m.set_defaults(func=mine_traps)

    s = sub.add_parser("score")
    s.add_argument("--pairs", type=Path, required=True)
    s.add_argument("--scores", type=Path, required=True)
    s.add_argument("--teacher", required=True)
    s.add_argument("--workers", type=int, default=8)
    s.set_defaults(func=ct.score, skip_ledger=True)

    a = sub.add_parser("apply")
    a.add_argument("--source-root", type=Path, default=bench.ROOT, help="采集竞争句对时使用的方案目录")
    a.add_argument("--base", type=Path, required=True)
    a.add_argument("--pairs", type=Path, required=True)
    a.add_argument("--fast-scores", type=Path, required=True)
    a.add_argument("--qwen4-scores", type=Path, required=True)
    a.add_argument("--keys", type=Path)
    a.add_argument("--protect", type=Path, help="已审计的搭配键 JSON 列表或映射，避免重复降权")
    a.add_argument("--output", type=Path, required=True)
    a.add_argument("--min-margin", type=float, default=2.0)
    a.add_argument("--min-sources", type=int, default=2)
    a.add_argument("--max-delta", type=int, default=20_000)
    a.add_argument("--step-scale", type=float, default=4_500.0)
    a.add_argument("--purge-margin", type=float, default=3.0)
    a.add_argument("--purge-zero-df", action=argparse.BooleanOptionalAction, default=False,
                   help="对完整频率表中缺少记录且两位教师均强烈反对的非词搭配执行删除，默认仅降权")
    a.add_argument("--no-rear", action="store_true")
    a.set_defaults(func=apply_audit)

    args = p.parse_args()
    if hasattr(args, "source_root"):
        bench.ROOT = args.source_root.resolve()
    args.func(args)


if __name__ == "__main__":
    main()
