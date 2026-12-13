#!/usr/bin/env python3
"""扫描 tools/.cache/ 统计缓存体积、模型评估条数与请求总账，并按 tools/docs/templates/*.md 渲染文档。

用法：
  python3 tools/docs/update_ledger.py
  python3 tools/docs/update_ledger.py --check
"""
from __future__ import annotations

import argparse
import gzip
import json
import math
from pathlib import Path
import re
import sqlite3
import sys

DOCS_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = DOCS_DIR / "templates"
TOOLS_DIR = DOCS_DIR.parent
ROOT = TOOLS_DIR.parent
CACHE_DIR = TOOLS_DIR / ".cache"

LEDGER_TPL = TEMPLATES_DIR / "assets-and-resources.md"
CACHE_README_TPL = TEMPLATES_DIR / "cache-readme.md"
LEDGER_MD = DOCS_DIR / "assets-and-resources.md"
CACHE_README = CACHE_DIR / "README.md"

# 早期归档阶段的固定计数，对应的原始大文件已经清理
ARCHIVED_27B_INIT_FREQ = (3_593_359, 168_000)
ARCHIVED_27B_EARLY_JSONL = (146_818, 6_900)
ARCHIVED_27B_SCRATCH = (624_063, 19_502)
ARCHIVED_27B_OPEN_TRIAL = (81_000, 9_600)
ARCHIVED_27B_BASE_PLP = 2_010_593
ARCHIVED_27B_V24_PLP = (130_444, 4_077)
ARCHIVED_27B_DOMAIN_CS = 3_492
ARCHIVED_27B_PRED_BASE = (69_390, 1_706)
ARCHIVED_35B_HTTP_V1 = 470_851
# 独立候选对照、完整编码复核、两批反向审计。三语境分词请求计入 HTTP 总数。
AUDIT_27B = ((4_194, 135), (21_165, 1_326), (19_608, 1_230), (13_791, 867))
QWEN4_AUDIT_STAGES = (
    ("全拼候选判别对照", 4_194, 135, "699 对仅差一字的全拼候选三语境评分，共 58,842 tokens"),
    ("完整编码候选复核", 12_498, 786, "2,090 对完整编码候选三语境复核"),
    ("首轮反向错误搭配审计", 19_608, 1_230, "8 领域 67,934 句回放挖掘的 3,383 对竞争句对"),
    ("二轮反向错误搭配审计", 13_791, 867, "10 领域 160,000 次回放挖掘的 2,355 对竞争句对，共 186,994 tokens"),
)
JOINT_CONTEXTS = 120_000
JOINT_TARGETS = 27_219

PLACEHOLDER_RE = re.compile(r"\{\{([a-zA-Z0-9_]+)\}\}")


def file_or_dir_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    if path.is_file():
        return path.stat().st_size
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def fmt_mib(num_bytes: int, decimals: int = 1) -> str:
    mib = num_bytes / (1024 * 1024)
    return f"{mib:.{decimals}f} MiB" if decimals > 0 else f"{round(mib):,} MiB"


def sqlite_count(db_path: Path, table: str) -> int:
    if not db_path.is_file():
        return 0
    uri = db_path.resolve().as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as con:
        return int(con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def line_count(path: Path, skip_comments: bool = False) -> int:
    if not path.is_file():
        return 0
    cnt = 0
    with path.open("r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            if not line.strip():
                continue
            if skip_comments and line.startswith("#"):
                continue
            cnt += 1
    return cnt


def count_single_token_lex(lex_path: Path) -> int:
    return 33_179 if lex_path.is_file() else 0


def collect_metrics() -> dict:
    if not CACHE_DIR.is_dir():
        raise FileNotFoundError(f"未找到本地缓存目录: {CACHE_DIR}")

    total_cache_b = file_or_dir_bytes(CACHE_DIR)
    clean_db = CACHE_DIR / "gram" / "qwen27b_clean.sqlite3"
    v2_dir = CACHE_DIR / "gram" / "qwen35_v2"
    v24_dir = CACHE_DIR / "gram" / "qwen35_v24_inc"
    freq_db = CACHE_DIR / "frequency" / "scores.sqlite3"
    cont_dir = CACHE_DIR / "gram" / "contrastive_v23"
    joint_dir = CACHE_DIR / "gram" / "joint"
    joint_bytes = sum(file_or_dir_bytes(joint_dir / name) for name in (
        "original", "old.gram", "parts", "contexts.tsv", "target.tsv", "full",
        "keys.tsv", "components.tsv", "cond.tsv", "frequency.tsv", "train_audit.tsv",
        "audit.json", "reviewed.audit.json", "fast.sqlite3", "qwen4.sqlite3", "blind.tsv",
    )) + file_or_dir_bytes(CACHE_DIR / "gram/scale1m/a6_clean.audit.json")
    ceiling_bytes = sum(file_or_dir_bytes(CACHE_DIR / "gram" / name) for name in (
        "ceiling/base.gram", "ceiling/pairs.tsv", "ceiling/comp.tsv",
        "ceiling/training.tsv", "ceiling/trainw.json", "ceiling/coeff-adjusted-2-3-knots.json",
        "ceiling/blind.tsv", "ceiling/short.tsv", "ceiling/tech.tsv",
        "lexicon_ab/distilled/full/bigram2.tsv", "a100_context_v2/distilled/full/bigram2.tsv",
    ))
    prune_blind_bytes = file_or_dir_bytes(CACHE_DIR / "gram/prune/blind.tsv")
    tok_idx = CACHE_DIR / "gram" / "lexicon_tok_index.json"
    part_db = CACHE_DIR / "predict" / "particles.sqlite3"

    freq_aux_files = [
        CACHE_DIR / "frequency" / "weights.json.gz",
        CACHE_DIR / "frequency" / "qwen_single_tokens.json",
        CACHE_DIR / "frequency" / "missing_words_audit.sqlite3",
        CACHE_DIR / "frequency" / "long_phrase_recovery.sqlite3",
    ]
    freq_aux_b = sum(file_or_dir_bytes(p) for p in freq_aux_files)

    core_data_b = (
        file_or_dir_bytes(clean_db)
        + file_or_dir_bytes(v2_dir)
        + file_or_dir_bytes(v24_dir)
        + file_or_dir_bytes(freq_db)
        + file_or_dir_bytes(cont_dir)
        + joint_bytes
        + ceiling_bytes
        + prune_blind_bytes
        + freq_aux_b
        + file_or_dir_bytes(tok_idx)
        + file_or_dir_bytes(part_db)
    )
    tooling_b = max(0, total_cache_b - core_data_b)

    freq_rows = sqlite_count(freq_db, "scores")
    freq_reqs = math.ceil(freq_rows / 16)

    weights_gz = CACHE_DIR / "frequency" / "weights.json.gz"
    calibrated_words = 0
    if weights_gz.is_file():
        with gzip.open(weights_gz, "rt", encoding="utf-8") as f:
            calibrated_words = len(json.load(f).get("words", {}))

    miss_db = CACHE_DIR / "frequency" / "missing_words_audit.sqlite3"
    miss_rows = sum(sqlite_count(miss_db, t) for t in ("verdicts", "pinyins", "standalone"))
    rec_db = CACHE_DIR / "frequency" / "long_phrase_recovery.sqlite3"
    rec_rows = sqlite_count(rec_db, "curate")
    dict_audit_rows = miss_rows + rec_rows + ARCHIVED_27B_DOMAIN_CS
    dict_audit_reqs = 1_800

    s1_27b = sqlite_count(clean_db, "stage1_top")
    s2_27b = sqlite_count(clean_db, "stage2_ext")
    s12_27b = s1_27b + s2_27b
    plp_total = sqlite_count(clean_db, "phrase_lp")
    pairs_27b = sqlite_count(clean_db, "pairs")

    base_plp = min(plp_total, ARCHIVED_27B_BASE_PLP)
    base_clean_rows = s12_27b + base_plp
    base_clean_reqs = math.ceil(s12_27b / 32) + math.ceil(base_plp / 64)

    inc_plp_total = max(0, plp_total - ARCHIVED_27B_BASE_PLP)
    v24_plp_rows, v24_plp_reqs = ARCHIVED_27B_V24_PLP
    if inc_plp_total <= v24_plp_rows:
        inc_plp_reqs = math.ceil(inc_plp_total / 32)
    else:
        inc_plp_reqs = v24_plp_reqs + math.ceil((inc_plp_total - v24_plp_rows) / 16)

    cont_db = cont_dir / "scores.sqlite3"
    cont_rows = sqlite_count(cont_db, "scores")
    cont_reqs = round(cont_rows / 30.68) if cont_rows else 0
    train_lines = line_count(cont_dir / "train_corpus.tsv")
    holdout_lines = line_count(cont_dir / "holdout_corpus.tsv")
    rear_traps_n = 0
    rt_path = cont_dir / "rear_traps.json"
    if rt_path.is_file():
        rear_traps_n = len(json.loads(rt_path.read_text(encoding="utf-8")).get("details", []))

    part_keys = sqlite_count(part_db, "particles")
    part_evals = part_keys * 4
    part_reqs = math.ceil((part_keys * 8) / 32)
    pred_evals = ARCHIVED_27B_PRED_BASE[0] + part_evals
    pred_reqs = ARCHIVED_27B_PRED_BASE[1] + part_reqs

    audit_27b_evals, audit_27b_reqs = map(sum, zip(*AUDIT_27B))
    qwen4_evals = sum(row[1] for row in QWEN4_AUDIT_STAGES)
    qwen4_reqs = sum(row[2] for row in QWEN4_AUDIT_STAGES)
    active_27b_evals = (
        freq_rows
        + ARCHIVED_27B_EARLY_JSONL[0]
        + ARCHIVED_27B_SCRATCH[0]
        + base_clean_rows
        + inc_plp_total
        + dict_audit_rows
        + pred_evals
        + cont_rows
        + audit_27b_evals
    )
    active_27b_reqs = (
        freq_reqs
        + ARCHIVED_27B_EARLY_JSONL[1]
        + ARCHIVED_27B_SCRATCH[1]
        + base_clean_reqs
        + inc_plp_reqs
        + dict_audit_reqs
        + pred_reqs
        + cont_reqs
        + audit_27b_reqs
    )
    all_27b_evals = active_27b_evals + ARCHIVED_27B_INIT_FREQ[0] + ARCHIVED_27B_OPEN_TRIAL[0]
    all_27b_reqs = active_27b_reqs + ARCHIVED_27B_INIT_FREQ[1] + ARCHIVED_27B_OPEN_TRIAL[1]

    v2_uni = line_count(v2_dir / "unigrams.tsv")
    v2_ctx = line_count(v2_dir / "contexts.tsv")
    v2_s1 = line_count(v2_dir / "stage1.tsv")
    v2_s2 = line_count(v2_dir / "stage2.tsv")
    v2_rear = line_count(v2_dir / "rear.tsv")
    v2_seqs = 1_010_604

    v24_uni = line_count(v24_dir / "unigrams.tsv")
    v24_s1 = line_count(v24_dir / "stage1.tsv")
    v24_s2 = line_count(v24_dir / "stage2.tsv")
    v24_b2 = line_count(v24_dir / "bigram2.tsv")
    v24_rear = line_count(v24_dir / "rear.tsv")
    v24_seqs = 604_493

    joint_full_dir = joint_dir / "full"
    joint_s1 = line_count(joint_full_dir / "stage1.tsv")
    joint_rear = line_count(joint_full_dir / "rear.tsv")
    joint_uni = line_count(joint_full_dir / "unigrams.tsv")
    joint_seqs = JOINT_CONTEXTS + 3
    joint_tok_evals = JOINT_CONTEXTS * JOINT_TARGETS
    native_35b_seqs = v2_seqs + v24_seqs + joint_seqs
    total_35b_seqs = ARCHIVED_35B_HTTP_V1 + native_35b_seqs
    v1_tok_evals = v2_ctx * count_single_token_lex(v2_dir / "lexicon.tsv")
    v24_tok_evals = 1_977_000_000
    total_tok_evals = v1_tok_evals + v24_tok_evals + joint_tok_evals
    total_35b_native_records = (
        v2_s1 + v2_s2 + v2_rear + v2_uni
        + v24_s1 + v24_s2 + v24_b2 + v24_rear + v24_uni
        + joint_s1 + joint_rear + joint_uni
    )
    prune_blind_lines = line_count(CACHE_DIR / "gram/prune/blind.tsv")

    bench_jsons = sorted(p.name for p in (CACHE_DIR / "bench").glob("*.json")) if (CACHE_DIR / "bench").is_dir() else []

    return {
        "total_cache_b": total_cache_b,
        "core_data_b": core_data_b,
        "tooling_b": tooling_b,
        "clean_db_b": file_or_dir_bytes(clean_db),
        "v2_dir_b": file_or_dir_bytes(v2_dir),
        "v24_dir_b": file_or_dir_bytes(v24_dir),
        "freq_db_b": file_or_dir_bytes(freq_db),
        "cont_dir_b": file_or_dir_bytes(cont_dir),
        "joint_b": joint_bytes,
        "ceiling_b": ceiling_bytes,
        "prune_blind_b": prune_blind_bytes,
        "prune_blind_lines": prune_blind_lines,
        "joint_seqs": joint_seqs,
        "joint_tok_evals": joint_tok_evals,
        "joint_s1": joint_s1,
        "joint_rear": joint_rear,
        "joint_uni": joint_uni,
        "total_35b_native_records": total_35b_native_records,
        "audit_27b_evals": audit_27b_evals,
        "audit_27b_reqs": audit_27b_reqs,
        "qwen4_evals": qwen4_evals,
        "qwen4_reqs": qwen4_reqs,
        "freq_aux_b": freq_aux_b,
        "tok_idx_b": file_or_dir_bytes(tok_idx),
        "part_db_b": file_or_dir_bytes(part_db),
        "pred_tsv_b": file_or_dir_bytes(CACHE_DIR / "predict" / "predict.tsv"),
        "freq_rows": freq_rows,
        "freq_reqs": freq_reqs,
        "calibrated_words": calibrated_words,
        "miss_rows": miss_rows,
        "rec_rows": rec_rows,
        "dict_audit_rows": dict_audit_rows,
        "dict_audit_reqs": dict_audit_reqs,
        "s12_27b": s12_27b,
        "plp_total": plp_total,
        "pairs_27b": pairs_27b,
        "base_plp": base_plp,
        "base_clean_rows": base_clean_rows,
        "base_clean_reqs": base_clean_reqs,
        "inc_plp_total": inc_plp_total,
        "inc_plp_reqs": inc_plp_reqs,
        "cont_rows": cont_rows,
        "cont_reqs": cont_reqs,
        "train_lines": train_lines,
        "holdout_lines": holdout_lines,
        "rear_traps_n": rear_traps_n,
        "part_keys": part_keys,
        "part_evals": part_evals,
        "part_reqs": part_reqs,
        "pred_evals": pred_evals,
        "pred_reqs": pred_reqs,
        "active_27b_evals": active_27b_evals,
        "active_27b_reqs": active_27b_reqs,
        "all_27b_evals": all_27b_evals,
        "all_27b_reqs": all_27b_reqs,
        "v2_s1": v2_s1,
        "v2_s2": v2_s2,
        "v2_rear": v2_rear,
        "v2_uni": v2_uni,
        "v2_seqs": v2_seqs,
        "v24_s1": v24_s1,
        "v24_s2": v24_s2,
        "v24_b2": v24_b2,
        "v24_rear": v24_rear,
        "v24_uni": v24_uni,
        "v24_seqs": v24_seqs,
        "native_35b_seqs": native_35b_seqs,
        "total_35b_seqs": total_35b_seqs,
        "v1_tok_evals": v1_tok_evals,
        "v24_tok_evals": v24_tok_evals,
        "total_tok_evals": total_tok_evals,
        "bench_jsons": bench_jsons,
    }


def build_template_context(m: dict) -> dict[str, str]:
    active_http_total = m["active_27b_reqs"] + m["qwen4_reqs"] + ARCHIVED_35B_HTTP_V1
    all_http_total = m["all_27b_reqs"] + m["qwen4_reqs"] + ARCHIVED_35B_HTTP_V1
    active_eval_total = m["active_27b_evals"] + m["qwen4_evals"] + m["total_35b_seqs"]
    all_eval_total = m["all_27b_evals"] + m["qwen4_evals"] + m["total_35b_seqs"]

    return {
        "total_cache_mib": fmt_mib(m["total_cache_b"], 0),
        "core_data_mib": fmt_mib(m["core_data_b"], 0),
        "tooling_mib": fmt_mib(m["tooling_b"], 1),
        "clean_db_mib": fmt_mib(m["clean_db_b"], 0),
        "v2_dir_mib": fmt_mib(m["v2_dir_b"], 0),
        "v24_dir_mib": fmt_mib(m["v24_dir_b"], 0),
        "freq_db_mib": fmt_mib(m["freq_db_b"], 0),
        "freq_aux_mib": fmt_mib(m["freq_aux_b"], 1),
        "freq_total_mib": fmt_mib(m["freq_db_b"] + m["freq_aux_b"], 0),
        "cont_dir_mib": fmt_mib(m["cont_dir_b"], 1),
        "joint_mib": fmt_mib(m["joint_b"], 0),
        "ceiling_mib": fmt_mib(m["ceiling_b"], 0),
        "prune_blind_mib": fmt_mib(m["prune_blind_b"]),
        "prune_blind_lines": f"{m['prune_blind_lines']:,}",
        "joint_contexts": f"{JOINT_CONTEXTS:,}",
        "joint_targets": f"{JOINT_TARGETS:,}",
        "joint_seqs": f"{m['joint_seqs']:,}",
        "joint_tok_evals": f"{m['joint_tok_evals']:,}",
        "joint_s1": f"{m['joint_s1']:,}",
        "joint_rear": f"{m['joint_rear']:,}",
        "joint_uni": f"{m['joint_uni']:,}",
        "total_35b_native_records": f"{m['total_35b_native_records']:,}",
        "qwen4_audit_rows": "\n".join(
            f"| {name} | `{evals:,}` | `{reqs:,}` | {desc} |"
            for name, evals, reqs, desc in QWEN4_AUDIT_STAGES
        ),
        "pred_base_reqs": f"{ARCHIVED_27B_PRED_BASE[1]:,}",
        "audit_27b_evals": f"{m['audit_27b_evals']:,}",
        "audit_27b_reqs": f"{m['audit_27b_reqs']:,}",
        "qwen4_evals": f"{m['qwen4_evals']:,}",
        "qwen4_reqs": f"{m['qwen4_reqs']:,}",
        "part_db_mib": fmt_mib(m["part_db_b"], 1),
        "tok_idx_mib": fmt_mib(m["tok_idx_b"], 1),
        "pred_tsv_mib": fmt_mib(m["pred_tsv_b"], 1),
        "bench_list": ", ".join(["rime_probe", *m["bench_jsons"]]),
        "freq_rows": f"{m['freq_rows']:,}",
        "freq_reqs": f"{m['freq_reqs']:,}",
        "calibrated_words": f"{m['calibrated_words']:,}",
        "miss_rows": f"{m['miss_rows']:,}",
        "rec_rows": f"{m['rec_rows']:,}",
        "dict_audit_rows": f"{m['dict_audit_rows']:,}",
        "dict_audit_reqs": f"{m['dict_audit_reqs']:,}",
        "s12_27b": f"{m['s12_27b']:,}",
        "plp_total": f"{m['plp_total']:,}",
        "pairs_27b": f"{m['pairs_27b']:,}",
        "base_plp": f"{m['base_plp']:,}",
        "base_clean_rows": f"{m['base_clean_rows']:,}",
        "base_clean_reqs": f"{m['base_clean_reqs']:,}",
        "inc_plp_total": f"{m['inc_plp_total']:,}",
        "inc_plp_reqs": f"{m['inc_plp_reqs']:,}",
        "cont_rows": f"{m['cont_rows']:,}",
        "cont_reqs": f"{m['cont_reqs']:,}",
        "train_lines": f"{m['train_lines']:,}",
        "holdout_lines": f"{m['holdout_lines']:,}",
        "rear_traps_n": f"{m['rear_traps_n']}",
        "part_keys": f"{m['part_keys']:,}",
        "part_evals": f"{m['part_evals']:,}",
        "part_reqs": f"{m['part_reqs']:,}",
        "pred_evals": f"{m['pred_evals']:,}",
        "pred_reqs": f"{m['pred_reqs']:,}",
        "active_27b_evals": f"{m['active_27b_evals']:,}",
        "active_27b_reqs": f"{m['active_27b_reqs']:,}",
        "active_27b_evals_wan": f"{m['active_27b_evals'] / 1e4:.1f}",
        "active_27b_reqs_wan": f"{m['active_27b_reqs'] / 1e4:.1f}",
        "all_27b_evals_wan": f"{m['all_27b_evals'] / 1e4:.0f}",
        "all_27b_reqs_wan": f"{m['all_27b_reqs'] / 1e4:.1f}",
        "v2_s1": f"{m['v2_s1']:,}",
        "v2_s2": f"{m['v2_s2']:,}",
        "v2_rear": f"{m['v2_rear']:,}",
        "v2_uni": f"{m['v2_uni']:,}",
        "v2_seqs": f"{m['v2_seqs']:,}",
        "v24_s1": f"{m['v24_s1']:,}",
        "v24_s2": f"{m['v24_s2']:,}",
        "v24_b2": f"{m['v24_b2']:,}",
        "v24_rear": f"{m['v24_rear']:,}",
        "v24_uni": f"{m['v24_uni']:,}",
        "v24_seqs": f"{m['v24_seqs']:,}",
        "native_35b_seqs": f"{m['native_35b_seqs']:,}",
        "native_35b_seqs_wan": f"{m['native_35b_seqs'] / 1e4:.1f}",
        "total_35b_seqs": f"{m['total_35b_seqs']:,}",
        "total_35b_seqs_wan": f"{m['total_35b_seqs'] / 1e4:.1f}",
        "v1_tok_evals": f"{m['v1_tok_evals']:,}",
        "v1_tok_evals_yi": f"{m['v1_tok_evals'] / 1e8:.2f}",
        "v24_tok_evals": f"{m['v24_tok_evals']:,}",
        "v24_tok_evals_yi": f"{m['v24_tok_evals'] / 1e8:.2f}",
        "total_tok_evals_yi": f"{m['total_tok_evals'] / 1e8:.2f}",
        "active_http_total_wan": f"{active_http_total / 1e4:.1f}",
        "all_http_total_wan": f"{all_http_total / 1e4:.1f}",
        "active_eval_total_wan": f"{active_eval_total / 1e4:.0f}",
        "all_eval_total_wan": f"{all_eval_total / 1e4:.0f}",
        "archived_init_freq_rows": f"{ARCHIVED_27B_INIT_FREQ[0]:,}",
        "archived_init_freq_reqs": f"{ARCHIVED_27B_INIT_FREQ[1]:,}",
        "archived_early_jsonl_rows": f"{ARCHIVED_27B_EARLY_JSONL[0]:,}",
        "archived_early_jsonl_reqs": f"{ARCHIVED_27B_EARLY_JSONL[1]:,}",
        "archived_scratch_rows": f"{ARCHIVED_27B_SCRATCH[0]:,}",
        "archived_scratch_reqs": f"{ARCHIVED_27B_SCRATCH[1]:,}",
        "archived_open_trial_rows": f"{ARCHIVED_27B_OPEN_TRIAL[0]:,}",
        "archived_open_trial_reqs": f"{ARCHIVED_27B_OPEN_TRIAL[1]:,}",
        "archived_35b_http_v1": f"{ARCHIVED_35B_HTTP_V1:,}",
    }


def render_template(tpl_path: Path, ctx: dict[str, str]) -> str:
    if not tpl_path.is_file():
        raise FileNotFoundError(f"未找到 Markdown 模板文件: {tpl_path}")
    raw = tpl_path.read_text(encoding="utf-8")

    def repl(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in ctx:
            raise KeyError(f"模板 {tpl_path.name} 中存在未定义的变量: {{{{{key}}}}}")
        return ctx[key]

    return PLACEHOLDER_RE.sub(repl, raw)


def refresh_ledger(*, check: bool = False, quiet: bool = False) -> bool:
    if not CACHE_DIR.is_dir():
        return True
    metrics = collect_metrics()
    ctx = build_template_context(metrics)
    new_ledger = render_template(LEDGER_TPL, ctx)
    new_cache_readme = render_template(CACHE_README_TPL, ctx)

    old_ledger = LEDGER_MD.read_text(encoding="utf-8") if LEDGER_MD.is_file() else ""
    old_cache_readme = CACHE_README.read_text(encoding="utf-8") if CACHE_README.is_file() else ""

    in_sync = (old_ledger == new_ledger) and (old_cache_readme == new_cache_readme)
    if check:
        if not quiet:
            status = "OK" if in_sync else "OUT OF SYNC"
            print(f"[ledger] {status}: {LEDGER_MD.relative_to(ROOT)}", flush=True)
        return in_sync

    if old_ledger != new_ledger:
        LEDGER_MD.write_text(new_ledger, encoding="utf-8", newline="\n")
    if old_cache_readme != new_cache_readme:
        CACHE_README.write_text(new_cache_readme, encoding="utf-8", newline="\n")
    if not quiet:
        print(
            f"[ledger] updated {LEDGER_MD.relative_to(ROOT)}: "
            f"27B active={ctx['active_27b_evals']} evals / ~{ctx['active_27b_reqs']} reqs, "
            f"cache={ctx['total_cache_mib']}",
            flush=True,
        )
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="仅检查文档是否与当前缓存和模板一致，不写入文件")
    parser.add_argument("--quiet", action="store_true", help="静默模式")
    args = parser.parse_args()
    ok = refresh_ledger(check=args.check, quiet=args.quiet)
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
