#!/usr/bin/env python3
"""Assemble, trap-audit, rescale, and evaluate 100% self-distilled Qwen3.5-35B-A3B-Base .gram (v2).

Zero upstream .gram weights (zero Qwen3-14B-Base). Combines:
  1. Native libllama C++ full-vocab PMI distillation of Qwen3.5-35B-A3B-Base (stage1/stage2/rear/unigrams)
  2. Core-context stratified quota + quantile rescaling onto Rime's calibrated Octagram scale
  3. Curated domain_tech compound cohesion + tech-prefix audit protection
  4. Spoken/grammatical exact-PMI pairs
  5. Bayesian char + 2-char exact/fuzzy + rear-$ homophone trap audit (Qwen3.8-27B ~2.01M phrase_lp)
"""
from __future__ import annotations

import argparse
import collections
import itertools
import json
import math
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile

GRAM_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(GRAM_DIR))
import build_gram as bg

V2_DIR_DEFAULT = bg.CACHE_DIR / "qwen35_v2"
MODAL_END = set("吗呢吧呀啊哦嘛")


def pmi_to_oct(clp: float, pmi: float, boost: float = 0.0) -> int:
    fluency_adj = max(-2.0, min(1.8, (clp + 4.8) * 0.55))
    eff_bonus = 1.4 + 0.72 * pmi + fluency_adj + boost
    return max(154_000, min(232_000, round((14.0 + eff_bonus) * 10_000.0)))


def rear_to_oct(eos_lp: float) -> int:
    return max(196_000, min(232_000, round((20.0 + (eos_lp + 2.6) * 1.45) * 10_000.0)))


def register_agreement(path: Path, minimums: tuple[float, ...]):
    spoken: dict[tuple[str, ...], tuple[float, ...]] = {}
    with path.open(encoding="utf-8") as source:
        for line in source:
            if not line.startswith(("3\t", "4\t")):
                continue
            columns = line.rstrip("\n").split("\t")
            split = len(columns) - len(minimums)
            scores = tuple(map(float, columns[split:]))
            if any(score < minimum for score, minimum in zip(scores, minimums)):
                continue
            key = tuple(columns[1:split])
            if columns[0] == "3":
                spoken[key] = scores
            elif key in spoken:
                yield key, tuple(map(min, zip(spoken.pop(key), scores)))


def build_v2_gram(
    v2_dir: Path,
    lex: bg.Lexicon,
    min_pmi: float = 2.68,
    min_clp: float = -7.2,
    max_len: int = 5,
    cap_core: int = 34,
    cap_char: int = 34,
    cap_tech: int = 32,
    cap_m2: int = 0,
    tail_min_wt: int = 5000,
    cs_floor: int = 160_000,
    it_floor: int = 148_000,
    trap_margin: float = 1.4,
    de_margin: float = 1.15,
    col_lo: int = 108_000,
    col_hi: int = 176_000,
    rear_lo: int = 144_000,
    rear_hi: int = 178_000,
    rear_traps_path: Path | None = None,
    rear_trap_margin: float = 0.5,
    culture_cohesion: bool = False,
    bridge_swap_margin: float = 1.2,
    enable_bridge_swap: bool = False,
    inc_dir: Path | None = None,
    inc_cap: int = 8,
    inc_min_clp: float = -5.4,
    inc_min_pmi: float = 3.5,
    enable_bigram2: bool = False,
    b2_min_pmi: float = 3.0,
    b2_min_clp: float = -4.8,
    b2_min_plp: float = -15.5,
    b2_margin: float = 0.0,
    b2_hi: int = 138_000,
    b2_boundary_min_contexts: int = 0,
    use_register_agreement: bool = False,
    b2_review_export: Path | None = None,
    b2_review_scores: Path | None = None,
    len5_min_score: int = 0,
) -> dict[str, int]:
    if b2_boundary_min_contexts < 0 or (b2_boundary_min_contexts and not enable_bigram2):
        raise ValueError("Boundary support must be nonnegative and requires bigram2")
    con27 = sqlite3.connect(str(bg.DB_PATH))
    plp = {w: float(lp) for w, lp in con27.execute("SELECT phrase, lp FROM phrase_lp")}
    pairs27 = list(con27.execute("SELECT a, b, clp, ulp FROM pairs"))
    con27.close()
    scores_lp = bg.load_scores_db(lex)

    # Mode 0 unbiased unigram baseline (used to de-bias mode 2 mid-sentence comma hits & bigram2 PMI)
    v2_dirs: list[Path] = [v2_dir]
    if inc_dir is not None and inc_dir.is_dir():
        v2_dirs.append(inc_dir)

    uni0: dict[str, float] = {}
    for d in v2_dirs:
        uni_path = d / "unigrams.tsv"
        if uni_path.is_file():
            with uni_path.open("r", encoding="utf-8") as f:
                for line in f:
                    m_s, w, lp_s = line.rstrip("\n").split("\t")
                    if m_s == "0":
                        uni0[w] = float(lp_s)

    # Extra spoken pairs scored via cached plp
    extra_ab = []
    sp_path = v2_dir / "spoken_pairs_ab.tsv"
    if sp_path.is_file():
        for line in sp_path.read_text(encoding="utf-8").splitlines()[len(pairs27):]:
            if line:
                a, b = line.split("\t")
                if a in plp and b in plp and (a + b) in plp:
                    extra_ab.append((a, b, plp[a + b] - plp[a], plp[b]))

    # Homophone tables (exact + fuzzy 2-char and char-level ratio>=2 gated by plp)
    exact_2: dict[str, tuple[int, str]] = {}
    fuzzy_2: dict[str, tuple[int, str]] = {}
    for w, wt in lex.all_words.items():
        if len(w) != 2:
            continue
        for py in lex.word_pys[w]:
            if wt > exact_2.get(py, (0, ""))[0]:
                exact_2[py] = (wt, w)
            fpy = bg.fuzzy_py(py)
            if wt > fuzzy_2.get(fpy, (0, ""))[0]:
                fuzzy_2[fpy] = (wt, w)

    dom_word2_med: dict[str, list[str]] = collections.defaultdict(list)
    dom_word2_rear: dict[str, list[str]] = collections.defaultdict(list)
    for w, wt in lex.all_words.items():
        if len(w) != 2:
            continue
        for py in lex.word_pys[w]:
            ew, ec = exact_2.get(py, (0, ""))
            if ec and ec != w and ew >= max(wt * 6, 70_000) and ec not in dom_word2_med[w]:
                dom_word2_med[w].append(ec)
            if ec and ec != w and ew >= max(int(wt * 2.2), 50_000) and ec not in dom_word2_rear[w]:
                dom_word2_rear[w].append(ec)
            fw, fc = fuzzy_2.get(bg.fuzzy_py(py), (0, ""))
            if fc and fc != w and fw >= max(wt * 15, 150_000) and fc not in dom_word2_med[w]:
                dom_word2_med[w].append(fc)
            if fc and fc != w and fw >= max(wt * 3, 60_000) and fc not in dom_word2_rear[w]:
                dom_word2_rear[w].append(fc)

    dom_char_plp: dict[str, str] = {}
    for c, pys in lex.char_pys.items():
        wt = lex.char_wt.get(c, 1)
        bw, bc = wt, c
        for py in pys:
            dw, dc = max(lex.char_by_py[py])
            if dw > bw:
                bw, bc = dw, dc
        if bc != c and bw >= max(wt * 2, 200_000):
            dom_char_plp[c] = bc

    # Core high-value context sets (only derive 2-char tech prefixes from non-base_core pure tech terms)
    base_core_all = {w for w, _ in lex.by_tier.get("base_core", [])}
    base_core_high = {w for w, wt in lex.by_tier.get("base_core", []) if wt >= 50_000}
    cs_ai_set = {w for w, _ in lex.by_tier.get("domain_tech", []) if 2 <= len(w) <= 5}
    core_ctx = (
        set(lex.ranked("base_chars", 2500, max_len=1))
        | set(lex.ranked("base_core", 32000, max_len=4))
        | set(lex.ranked("domain_tech", 9000, max_len=4))
    )
    for p in (bg.TOOLS / "predict/overrides.tsv", bg.TOOLS / "predict/everyday.tsv"):
        if p.is_file():
            for line in p.read_text(encoding="utf-8").splitlines():
                if line and not line.startswith("#"):
                    core_ctx.add(line.split("\t", 1)[0].strip())

    tech_exact = set(lex.ranked("domain_tech", 10000, max_len=4))
    for w in cs_ai_set:
        if len(w) >= 3:
            if w[:2] not in base_core_all:
                tech_exact.add(w[:2])
            if len(w) >= 4 and w[:3] not in base_core_all:
                tech_exact.add(w[:3])

    raw_col: dict[str, int] = {}
    inc_col: dict[str, int] = {}
    raw_rear: dict[str, int] = {}
    protected_tech: set[str] = set()
    b2_contexts: dict[str, set[str]] = collections.defaultdict(set)
    register_boundaries: dict[str, set[str]] = collections.defaultdict(set)

    # 1. TRUE EOS rear $ (no comma in eos_toks; symmetric 2-char homophone guard prevents
    #    subordinate non-modal homophones like 不熟$/超时$/亮点$/出戏$ from hijacking higher-freq
    #    dominant words 部署/超市/两点/出席 at uncollated sentence ends)
    cand_rear: dict[str, int] = {}
    for d in v2_dirs:
        r_path = d / "rear.tsv"
        if not r_path.is_file():
            continue
        with r_path.open("r", encoding="utf-8") as f:
            for line in f:
                m_s, k, eos_s = line.rstrip("\n").split("\t")
                if int(m_s) != 0:
                    continue
                eos = float(eos_s)
                if eos >= -2.65 and 2 <= len(k) <= 4 and k in core_ctx and lex.all_words.get(k, 0) >= 12_000:
                    if len(k) == 2 and k in lex.dom_word2:
                        continue
                    rv = rear_to_oct(eos)
                    if rv > cand_rear.get(k, 0):
                        cand_rear[k] = rv

    register_rear: set[str] = set()
    if use_register_agreement:
        for (k,), (eos,) in register_agreement(v2_dir / "rear.tsv", (-2.65,)):
            if k not in cand_rear and k in core_ctx and lex.all_words.get(k, 0) >= 12_000:
                if len(k) != 2 or k not in lex.dom_word2:
                    cand_rear[k] = rear_to_oct(eos)
                    register_rear.add(k + "$")

    for k, rv in cand_rear.items():
        if len(k) == 2 and k[-1] not in MODAL_END:
            capped = rv
            blocked = False
            for dom_sub in dom_word2_rear.get(k, ()):
                dom_rv = cand_rear.get(dom_sub)
                if dom_rv is None:
                    blocked = True
                    break
                if k in plp and dom_sub in plp and plp[dom_sub] > plp[k] + 0.8:
                    blocked = True
                    break
                if lex.all_words.get(dom_sub, 0) >= lex.all_words.get(k, 1) * 3:
                    blocked = True
                    break
                capped = min(capped, dom_rv)
            if blocked:
                continue
            rv = capped
        raw_rear[k + "$"] = rv

    # 2. Stage 1 full-vocab v1 hits (stratified core vs tail + de-biased mode 2 mid-sentence hits)
    per_ctx: dict[tuple[int, str], int] = collections.Counter()
    culture_ctx = (
        set(lex.ranked("ext_idiom", 5000, max_len=4))
        | set(lex.ranked("ext_place", 4000, max_len=4))
        | set(lex.ranked("ext_person", 3500, max_len=4))
        | set(lex.ranked("domain_medical", 5000, max_len=4))
        | set(lex.ranked("domain_finance", 2500, max_len=4))
    )
    for d in v2_dirs:
        s1_path = d / "stage1.tsv"
        if not s1_path.is_file():
            continue
        with s1_path.open("r", encoding="utf-8") as f:
            for line in f:
                m_s, k, w2, clp_s, pmi_s = line.rstrip("\n").split("\t")
                m = int(m_s)
                if m >= 3 or (m == 1 and k not in tech_exact):
                    continue
                clp, pmi = float(clp_s), float(pmi_s)
                is_rare_hom = len(k) == 2 and k in lex.dom_word2 and k not in tech_exact
                if m == 2:
                    if cap_m2 <= 0 or k not in core_ctx or w2 not in uni0:
                        continue
                    if is_rare_hom and clp < -3.5:
                        continue
                    pmi = clp - uni0[w2]
                    if clp < max(min_clp + 0.8, -6.4) or pmi < min_pmi + 0.35:
                        continue
                    cap = cap_m2
                else:
                    is_inc = (d != v2_dir)
                    is_core = (k in core_ctx) or (m == 1)
                    is_cult = is_inc and (k in culture_ctx)
                    if is_rare_hom and clp < -3.5:
                        continue
                    if is_inc:
                        # Incremental cultural/entity/new-word distillation uses tighter high-precision gating
                        if is_core:
                            if clp < max(min_clp, inc_min_clp - 0.6) or pmi < max(min_pmi, inc_min_pmi - 0.3):
                                continue
                            cap = inc_cap + 4
                        elif is_cult:
                            if clp < inc_min_clp or pmi < inc_min_pmi:
                                continue
                            cap = inc_cap
                        else:
                            if lex.all_words.get(k, 0) < max(tail_min_wt, 10_000) or clp < inc_min_clp + 0.4 or pmi < inc_min_pmi + 0.5:
                                continue
                            cap = 4
                    elif is_core:
                        if clp < min_clp or (pmi < min_pmi and not (clp >= -3.0 and pmi >= 1.5)):
                            continue
                        if m == 0:
                            cap = cap_char if (len(k) == 1 and k not in lex.dom_char) else cap_core
                        else:
                            cap = cap_tech
                    else:
                        if lex.all_words.get(k, 0) < tail_min_wt or clp < -5.0 or pmi < 3.5:
                            continue
                        cap = 8
                col = k + w2
                if not (3 <= len(col) <= max_len) or lex.is_broken_3char_prefix(col):
                    continue
                if (
                    b2_boundary_min_contexts
                    and m == 0
                    and len(k) >= 2
                    and len(w2) == 1
                    and clp >= b2_min_clp
                    and pmi >= b2_min_pmi
                    and lex.all_words.get(k, 0) >= tail_min_wt
                    and w2 in lex.char_wt
                    and col not in lex.all_words
                ):
                    b2_contexts[k[-1] + w2].add(col)
                if per_ctx[(m, k)] >= cap:
                    continue
                per_ctx[(m, k)] += 1
                boost = 0.75 if (m == 1 or k in cs_ai_set) else (0.45 if k in tech_exact else 0.0)
                gv = pmi_to_oct(clp, pmi, boost=boost)
                if len(col) == 3 and col[-1] in MODAL_END and col not in lex.all_words:
                    gv = min(gv, 182_000)
                target_map = inc_col if d != v2_dir else raw_col
                if gv > target_map.get(col, 0):
                    target_map[col] = gv
                if m == 1 and k in tech_exact and k not in base_core_high and clp >= -3.8 and pmi >= 3.2:
                    protected_tech.add(col)

    # 3. Stage 2 full-vocab 2-token expansion hits
    for d in v2_dirs:
        s2_path = d / "stage2.tsv"
        if not s2_path.is_file():
            continue
        with s2_path.open("r", encoding="utf-8") as f:
            for line in f:
                m_s, k, w2, clp_s, pmi_s = line.rstrip("\n").split("\t")
                m = int(m_s)
                if m >= 3 or (m == 1 and k not in tech_exact):
                    continue
                clp, pmi = float(clp_s), float(pmi_s)
                is_rare_hom = len(k) == 2 and k in lex.dom_word2 and k not in tech_exact
                if m == 2:
                    if cap_m2 <= 0 or k not in core_ctx or w2 not in uni0:
                        continue
                    if is_rare_hom and clp < -3.8:
                        continue
                    pmi = clp - uni0[w2]
                    if clp < max(min_clp + 0.4, -6.8) or pmi < min_pmi + 0.55:
                        continue
                else:
                    is_inc = (d != v2_dir)
                    is_core = (k in core_ctx) or (m == 1)
                    is_cult = is_inc and (k in culture_ctx)
                    if is_rare_hom and clp < -3.8:
                        continue
                    if is_inc:
                        if is_core or is_cult:
                            if clp < inc_min_clp - 0.4 or pmi < inc_min_pmi + 0.2:
                                continue
                        else:
                            if lex.all_words.get(k, 0) < max(tail_min_wt, 10_000) or clp < inc_min_clp or pmi < inc_min_pmi + 0.5:
                                continue
                    elif is_core:
                        if clp < min_clp - 0.4 or pmi < min_pmi + 0.2:
                            continue
                    else:
                        if lex.all_words.get(k, 0) < tail_min_wt or clp < -5.5 or pmi < 3.8:
                            continue
                col = k + w2
                if not (3 <= len(col) <= max_len) or lex.is_broken_3char_prefix(col):
                    continue
                boost = 0.75 if (m == 1 or k in cs_ai_set) else (0.45 if k in tech_exact else 0.0)
                gv = pmi_to_oct(clp, pmi, boost=boost)
                target_map = inc_col if d != v2_dir else raw_col
                if gv > target_map.get(col, 0):
                    target_map[col] = gv
                if m == 1 and k in cs_ai_set and k not in base_core_high and clp >= -5.0 and pmi >= 3.5:
                    protected_tech.add(col)

    # 4. Spoken/grammatical exact-PMI pairs
    for a, b, clp, ulp in pairs27 + extra_ab:
        col = a + b
        if not (3 <= len(col) <= max_len) or lex.is_broken_3char_prefix(col):
            continue
        pmi = float(clp) - float(ulp)
        if float(clp) >= -10.5 and (pmi >= 1.85 or float(clp) >= -2.8):
            gv = pmi_to_oct(float(clp), max(pmi, 2.6 if float(clp) >= -2.8 else 0.0), boost=0.35)
            if gv > raw_col.get(col, 0):
                raw_col[col] = gv

    # 5. Quantile rescale using primary pool [p01..p99.5] -> [col_lo..col_hi] (incremental pool mapped on the same scale so it never skews main quantiles)
    cvals = sorted(raw_col.values())
    c_lo, c_hi = cvals[int(len(cvals) * 0.01)], cvals[int(len(cvals) * 0.995)]
    register_col: set[str] = set()
    if use_register_agreement:
        register_cap = round(c_lo + 0.65 * (c_hi - c_lo))
        for stage, thresholds in (("stage1", (-5.0, 3.2)), ("stage2", (-5.4, 3.5))):
            for (left, right), (clp, pmi) in register_agreement(v2_dir / f"{stage}.tsv", thresholds):
                col = left + right
                if (
                    not 3 <= len(col) <= max_len
                    or lex.all_words.get(left, 0) < tail_min_wt
                    or lex.all_words.get(right, 0) < tail_min_wt
                    or lex.is_broken_3char_prefix(col)
                ):
                    continue
                if col not in lex.all_words:
                    register_boundaries[left[-1] + right[0]].add(col)
                    if col not in plp or plp[col] < -16.5:
                        continue
                if col in raw_col or (col in inc_col and col not in register_col):
                    continue
                register_col.add(col)
                score = min(register_cap, pmi_to_oct(clp, pmi))
                inc_col[col] = max(inc_col.get(col, 0), score)

    out: dict[str, int] = {}
    for k, v in raw_col.items():
        t = max(0.0, min(1.0, (v - c_lo) / max(c_hi - c_lo, 1)))
        out[k] = round(col_lo + t * (col_hi - col_lo))
    c_inc_added = 0
    for k, v in inc_col.items():
        t = max(0.0, min(1.0, (v - c_lo) / max(c_hi - c_lo, 1)))
        gv = round(col_lo + t * (col_hi - col_lo))
        if gv > out.get(k, 0):
            if k not in out:
                c_inc_added += 1
            out[k] = gv

    if raw_rear:
        rvals = sorted(value for key, value in raw_rear.items() if key not in register_rear) or sorted(raw_rear.values())
        r_lo, r_hi = rvals[int(len(rvals) * 0.02)], rvals[int(len(rvals) * 0.99)]
        for k, v in raw_rear.items():
            t = max(0.0, min(1.0, (v - r_lo) / max(r_hi - r_lo, 1)))
            out[k] = round(rear_lo + t * (rear_hi - rear_lo))

    for rk, rv in bg.SAFE_REAR1.items():
        t = max(0.0, min(1.0, (rv - 196_000) / 36_000.0))
        out[rk] = round(rear_lo + t * (rear_hi - rear_lo))

    # 6. Curated domain_tech 3..max_len char compound cohesion on final scale
    for w, wt in lex.by_tier.get("domain_tech", []):
        if 3 <= len(w) <= max_len and bg.HAN_RE.fullmatch(w) and wt >= 10:
            lp = scores_lp.get(w, -16.0)
            if lp >= -22.5:
                floor_val = cs_floor if wt >= 200 else it_floor
                gv = min(col_hi, max(floor_val, round(floor_val + (lp + 14.0) * 2800)))
                if gv > out.get(w, 0):
                    out[w] = gv
                if wt >= 200:
                    protected_tech.add(w)

    # 7. Bayesian char + 2-char exact/fuzzy + de/di/de2 + bridge-suffix + broken-3char homophone audit
    BRIDGE_SUF = set("的地得了到在是不着过上下中前后时吗呢吧啊嘛么个一有为与和以")
    frag_score_gate = round(col_lo + 0.55 * (col_hi - col_lo))
    by_py2_top: dict[str, list[str]] = collections.defaultdict(list)
    for w, wt in lex.all_words.items():
        if len(w) == 2 and wt >= 15_000:
            for py in lex.word_pys[w]:
                by_py2_top[py].append((wt, w))
    for py in by_py2_top:
        by_py2_top[py].sort(reverse=True)
        by_py2_top[py] = [w for _, w in by_py2_top[py][:3]]

    purged: set[str] = set()
    rescued: dict[str, int] = {}
    c_de = c_br = c_sw = c_fr = c_5c = 0
    SWAP_BRIDGE = {"是": "时", "时": "是", "在": "再", "再": "在"}
    for k in list(out):
        if k.endswith("$") or k in lex.all_words or len(k) > 5 or k in protected_tech:
            continue
        # 7a. de/di/de2 PMI-bias guard (len 3..5; require clear margin so legitimate adverb+地 / verb+得 survive)
        if 3 <= len(k) <= 5 and k[-1] in ("地", "得"):
            de_alt = k[:-1] + "的"
            if k in plp and de_alt in plp and plp[de_alt] > plp[k] + de_margin:
                purged.add(k)
                c_de += 1
                if de_alt not in out and plp[de_alt] >= -14.5:
                    rescued[de_alt] = max(rescued.get(de_alt, 0), out[k])
                continue
        # 7a2. symmetric homophonous bridge suffix audit (e.g. 安装时<->安装是, 推理是<->推理时, 在<->再)
        if enable_bridge_swap and len(k) == 3 and k[2] in SWAP_BRIDGE and k[:2] in lex.all_words:
            sw_alt = k[:2] + SWAP_BRIDGE[k[2]]
            if k in plp and sw_alt in plp and plp[sw_alt] > plp[k] + bridge_swap_margin:
                purged.add(k)
                c_sw += 1
                if sw_alt not in out and plp[sw_alt] >= -14.0:
                    rescued[sw_alt] = max(rescued.get(sw_alt, 0), out[k])
                continue
        # 7b. bridge-suffix near-tie 2-char exact homophone audit (e.g. 反应了->反映了, 截至到->截止到)
        if len(k) == 3 and k[2] in BRIDGE_SUF and k[:2] in lex.all_words and lex.all_words[k[:2]] >= 10_000:
            w2 = k[:2]
            hit_b = False
            for py in lex.word_pys[w2]:
                for alt in by_py2_top.get(py, ()):
                    if alt != w2:
                        alt_k = alt + k[2]
                        if k in plp and alt_k in plp and plp[alt_k] > plp[k] + 1.0:
                            purged.add(k)
                            c_br += 1
                            if alt_k not in out and plp[alt_k] >= -14.5:
                                rescued[alt_k] = max(rescued.get(alt_k, 0), out[k])
                            hit_b = True
                            break
                if hit_b:
                    break
            if hit_b:
                continue
        # 7c. broken 3-char high-score fragment traps (tight -16.5/-17.5 gates avoid killing natural spoken 3-grams)
        if len(k) == 3 and k in plp and out[k] >= frag_score_gate:
            is_extreme_frag = plp[k] < -17.5 and k[2] not in BRIDGE_SUF
            is_nonend_frag = (
                k[2] not in bg.COMMON_END_CHARS
                and k[2] not in BRIDGE_SUF
                and k[1:] not in lex.all_words
                and plp[k] < -16.5
            )
            if is_extreme_frag or is_nonend_frag:
                purged.add(k)
                c_fr += 1
                continue
        # 7d. dominant char + 2-char exact/fuzzy homophone trap audit (extended to len 3..5)
        comp = []
        if k[0] in dom_char_plp and (k[:2] not in lex.all_words or lex.all_words.get(k[:2], 0) < 30_000):
            comp.append(dom_char_plp[k[0]] + k[1:])
        if k[-1] in dom_char_plp and k[-2:] not in lex.all_words:
            comp.append(k[:-1] + dom_char_plp[k[-1]])
        for pos in (0, len(k) - 2):
            sub = k[pos : pos + 2]
            for dom_sub in dom_word2_med.get(sub, ()):
                w_dom = k[:pos] + dom_sub + k[pos + 2 :]
                if w_dom != k:
                    comp.append(w_dom)
        for w_dom in comp:
            if k in plp and w_dom in plp and plp[w_dom] > plp[k] + trap_margin:
                purged.add(k)
                if len(k) == 5:
                    c_5c += 1
                if w_dom not in out and plp[w_dom] >= -11.5:
                    rescued[w_dom] = max(rescued.get(w_dom, 0), out[k])
                break

    out = {k: v for k, v in out.items() if k not in purged}
    c_rear = 0
    if rear_traps_path is not None and rear_traps_path.is_file():
        import json as _json
        rdata = _json.loads(rear_traps_path.read_text(encoding="utf-8"))
        for item in rdata.get("details", ()):
            if len(item) >= 2 and float(item[0]) >= rear_trap_margin:
                rk = str(item[1]) + "$"
                if rk in out:
                    del out[rk]
                    c_rear += 1
    for k, v in rescued.items():
        if k not in out and not lex.is_broken_3char_prefix(k):
            out[k] = v

    # 7f. Closed-set conditional Bayesian homophone function-bridge recovery:
    #     Compare true transition log-odds P(b | sub_w) vs P(b | dom_w) (eliminating comma-initial
    #     prior bias on post-subject words like 不止 vs 不知) for high-frequency function bridges
    #     whose unigram prior suppressed raw PMI in stage1.
    c_hbr = 0
    BRIDGE_HOM_FN = "在是有到给从对被用让一这和"
    core_sub2 = {
        w
        for tier in ("base_core", "ext_common", "domain_tech")
        for w, wt in lex.by_tier.get(tier, [])
        if len(w) == 2 and wt >= 60_000 and bg.HAN_RE.fullmatch(w)
    }
    by_py2_all: dict[str, list[tuple[int, str]]] = collections.defaultdict(list)
    for w, wt in lex.all_words.items():
        if len(w) == 2 and wt >= 25_000 and bg.HAN_RE.fullmatch(w):
            for py in lex.word_pys[w]:
                by_py2_all[py].append((wt, w))
    for py in by_py2_all:
        by_py2_all[py].sort(reverse=True)
    top_char_hom = {py: max(items)[1] for py, items in lex.char_by_py.items() if items}

    for py, items in by_py2_all.items():
        if len(items) < 2:
            continue
        top_wt, _ = items[0]
        for sub_wt, sub_w in items[1:]:
            if sub_w not in core_sub2 or top_wt < sub_wt * 1.4 or sub_w not in plp:
                continue
            higher_alts = [dw for dwt, dw in items if dwt > sub_wt]
            if any(dw not in plp for dw in higher_alts):
                continue
            for b in BRIDGE_HOM_FN:
                cand = sub_w + b
                if cand in out or cand in purged or lex.is_broken_3char_prefix(cand) or cand not in plp:
                    continue
                if plp[cand] < -16.2:
                    continue
                clp_sub = plp[cand] - plp[sub_w]
                if clp_sub < -4.8:
                    continue
                margins: list[float] = []
                ok = True
                for dw in higher_alts:
                    alt = dw + b
                    if alt not in plp:
                        ok = False
                        break
                    clp_dom = plp[alt] - plp[dw]
                    if clp_sub - clp_dom < 1.1:
                        ok = False
                        break
                    margins.append(clp_sub - clp_dom)
                if not ok:
                    continue
                for pb in lex.char_pys.get(b, ()):
                    db = top_char_hom.get(pb)
                    if db and db != b:
                        c_alt = sub_w + db
                        if c_alt not in plp or plp[cand] - plp[c_alt] < 1.0:
                            ok = False
                            break
                if not ok:
                    continue
                boost_nats = min(min(margins) + 1.2, math.log(top_wt / max(sub_wt, 1)) + 1.3)
                gv = min(154_000, max(col_lo, round(rear_hi - 60_000 + boost_nats * 10_000)))
                out[cand] = gv
                c_hbr += 1

    # 7e. Prevent non-dictionary 3-4 char PMI artifacts from outscoring an exact-pinyin curated dictionary word
    #     (e.g. non-dict 梯度裁减=176k outscoring domain_tech 梯度裁剪=156k) unless plp proves non-dict is clearly better
    curated_by_py: dict[str, list[str]] = collections.defaultdict(list)
    for tier in ("base_core", "domain_tech", "ext_idiom"):
        for w, _ in lex.by_tier.get(tier, []):
            if 3 <= len(w) <= 4 and w in out:
                for py in lex.word_pys.get(w, ()):
                    curated_by_py[py].append(w)
    for k in list(out):
        if not (3 <= len(k) <= 4) or k.endswith("$") or k in lex.all_words:
            continue
        # Only inspect exact-pinyin matches when every char has an unambiguous or dictionary-indexed reading
        if not all(c in lex.char_pys for c in k):
            continue
        k_pys = (
            {" ".join(p) for p in itertools.product(*(lex.char_pys[c] for c in k))}
            if len(k) <= 4 and math.prod(len(lex.char_pys[c]) for c in k) <= 16
            else set()
        )
        for py in k_pys:
            for w in curated_by_py.get(py, ()):
                if out[k] > out[w] and not (k in plp and w in plp and plp[k] > plp[w] + 0.5):
                    out[k] = out[w]

    # 8. Curated domain_finance & domain_medical (and optional ext_idiom/ext_place/ext_person) 3..4 char compound cohesion
    c_dom = 0
    dom_floor = round(col_lo + 0.56 * (col_hi - col_lo))
    dom_ceil = round(col_lo + 0.88 * (col_hi - col_lo))
    cohesion_tiers: list[tuple[str, int, float]] = [
        ("domain_finance", 150, -17.5),
        ("domain_medical", 200, -17.5),
    ]
    if culture_cohesion:
        cohesion_tiers.extend([
            ("ext_idiom", 500, -17.5),
            ("ext_place", 1200, -17.0),
            ("ext_person", 1200, -17.0),
        ])
    for tier, min_w, min_lp in cohesion_tiers:
        for w, wt in lex.by_tier.get(tier, []):
            if 3 <= len(w) <= 4 and bg.HAN_RE.fullmatch(w) and wt >= min_w:
                lp = scores_lp.get(w, -16.0)
                if lp >= min_lp:
                    gv = min(dom_ceil, max(dom_floor, round(dom_floor + (lp + 14.0) * 2500)))
                    if gv > out.get(w, 0):
                        out[w] = gv
                        c_dom += 1

    # 9. Optional selective 2-char non-dictionary collocations from Qwen3.5-35B-A3B-Base bigram2.tsv
    c_b2 = 0
    c_b2_boundary = 0
    if enable_bigram2:
        by_exact2_b2: dict[str, list[tuple[int, str]]] = collections.defaultdict(list)
        by_fuzzy2_b2: dict[str, list[tuple[int, str]]] = collections.defaultdict(list)
        for w, wt in lex.all_words.items():
            if len(w) == 2 and wt >= 2000:
                for py in lex.word_pys[w]:
                    by_exact2_b2[py].append((wt, w))
                    by_fuzzy2_b2[bg.fuzzy_py(py)].append((wt, w))
        for mp in (by_exact2_b2, by_fuzzy2_b2):
            for py in mp:
                mp[py].sort(reverse=True)
        top_char_by_py = {py: max(items)[1] for py, items in lex.char_by_py.items() if items}
        # Block broken 2-char prefixes of common 3-4 char words/proper nouns (e.g. 加拿->加拿大, 俱乐->俱乐部)
        prefix2_broken = {
            w[:2]
            for w, wt in lex.all_words.items()
            if 3 <= len(w) <= 4 and wt >= 5000 and w[:2] not in lex.all_words
        }
        b2_scores: dict[str, float] = {}
        b2_boundary_scores: dict[str, float] = {}
        review: dict[str, list[str]] = {}
        register_plp = plp
        if b2_review_scores is not None:
            register_plp = plp | json.loads(b2_review_scores.read_text(encoding="utf-8"))
        supported_boundaries = {
            ab for ab, contexts in b2_contexts.items()
            if sum(col in out and col not in purged for col in contexts) >= b2_boundary_min_contexts
        }
        register_supported = {
            ab for ab, contexts in register_boundaries.items()
            if sum(col in out and col not in purged for col in contexts) >= 2
        }

        def bigram_observations():
            for directory in v2_dirs:
                path = directory / "bigram2.tsv"
                if not path.is_file():
                    continue
                with path.open(encoding="utf-8") as source:
                    for line in source:
                        mode, left, right, clp, pmi = line.rstrip("\n").split("\t")
                        if mode == "0":
                            cond, lift = float(clp), float(pmi)
                            yield left, right, cond, lift, False
                            if left + right in register_supported and cond >= -6.0 and lift >= 2.2:
                                yield left, right, cond, lift, True
            if use_register_agreement:
                for (left, right), (clp, pmi) in register_agreement(v2_dir / "bigram2.tsv", (-6.0, 2.2)):
                    if left + right in register_supported:
                        yield left, right, clp, pmi, True

        for a, b, clp, pmi, register_hit in bigram_observations():
            if len(a) != 1 or len(b) != 1:
                continue
            ab = a + b
            if ab in lex.all_words or ab in out or ab in prefix2_broken:
                continue
            passes_b2 = not register_hit and clp >= b2_min_clp and pmi >= b2_min_pmi
            if not passes_b2 and not register_hit and (
                ab not in supported_boundaries or a not in lex.char_wt or clp < -6.0 or pmi < 2.2
            ):
                continue
            phrase_scores = register_plp if register_hit else plp
            export_hit = register_hit and b2_review_export is not None
            if not export_hit and phrase_scores.get(ab, -math.inf) < b2_min_plp:
                continue
            comps: set[str] = set()
            for pa in lex.char_pys.get(a, ()):
                for pb in lex.char_pys.get(b, ()):
                    py2 = f"{pa} {pb}"
                    fpy2 = bg.fuzzy_py(py2)
                    for _, dw in by_exact2_b2.get(py2, ())[:3]:
                        comps.add(dw)
                    for _, fw in by_fuzzy2_b2.get(fpy2, ())[:2]:
                        comps.add(fw)
                da = top_char_by_py.get(pa)
                if da and da != a:
                    comps.add(da + b)
            for pb in lex.char_pys.get(b, ()):
                db = top_char_by_py.get(pb)
                if db and db != b:
                    comps.add(a + db)
            comps.discard(ab)
            if export_hit:
                review[ab] = sorted(comps)
            ab_lp = phrase_scores.get(ab, -math.inf)
            if ab_lp < b2_min_plp:
                continue
            blocked = False
            for cw in comps:
                if cw in phrase_scores and phrase_scores[cw] + b2_margin > ab_lp:
                    blocked = True
                    break
                if cw in lex.all_words and lex.all_words[cw] >= 30_000 and cw not in phrase_scores:
                    blocked = True
                    break
            if blocked:
                continue
            sc = pmi + 0.5 * (clp + 4.0)
            scores = b2_scores if passes_b2 else b2_boundary_scores
            if sc > scores.get(ab, -99.0):
                scores[ab] = sc
        if b2_scores:
            vals = sorted(b2_scores.values())
            v_lo = vals[0]
            v_hi = vals[min(len(vals) - 1, int(len(vals) * 0.98))]
            for ab, sc in b2_scores.items():
                t = max(0.0, min(1.0, (sc - v_lo) / max(v_hi - v_lo, 1e-6)))
                out[ab] = round(col_lo + t * (b2_hi - col_lo))
                c_b2 += 1
            for ab, sc in b2_boundary_scores.items():
                if ab not in b2_scores:
                    t = max(0.0, min(0.5, (sc - v_lo) / max(v_hi - v_lo, 1e-6)))
                    out[ab] = round(col_lo + t * (b2_hi - col_lo))
                    c_b2_boundary += 1
        if b2_review_export is not None:
            b2_review_export.write_text(json.dumps(review, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
            print(f"[v2-final] bigram2_review_pairs={len(review):,}", flush=True)

    if len5_min_score > 0:
        out = {
            k: v for k, v in out.items()
            if not (len(k) == 5 and not k.endswith("$") and v < len5_min_score)
        }

    print(
        f"[v2-final] keys={len(out):,} rear={sum(1 for k in out if k.endswith('$')):,} "
        f"inc_added={c_inc_added:,} protected_tech={len(protected_tech):,} purged={len(purged):,} "
        f"(de={c_de:,} swap={c_sw:,} bridge={c_br:,} frag={c_fr:,} len5={c_5c:,} rear={c_rear:,}) "
        f"rescued={len(rescued):,} dom_added={c_dom:,} hom_bridge={c_hbr:,} "
        f"bigram2={c_b2:,} bigram2_boundary={c_b2_boundary:,} "
        f"register_col={sum(key in out for key in register_col):,} "
        f"register_rear={sum(key in out for key in register_rear):,}",
        flush=True,
    )
    return out


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--v2-dir", default=str(V2_DIR_DEFAULT))
    p.add_argument("--name", default="qwen35_v2_final")
    p.add_argument("--min-pmi", type=float, default=2.68)
    p.add_argument("--min-clp", type=float, default=-7.2)
    p.add_argument("--max-len", type=int, default=5)
    p.add_argument("--cap-core", type=int, default=34)
    p.add_argument("--cap-char", type=int, default=34)
    p.add_argument("--cap-tech", type=int, default=32)
    p.add_argument("--cap-m2", type=int, default=0)
    p.add_argument("--tail-min-wt", type=int, default=5000)
    p.add_argument("--cs-floor", type=int, default=160_000)
    p.add_argument("--it-floor", type=int, default=148_000)
    p.add_argument("--trap-margin", type=float, default=1.4)
    p.add_argument("--de-margin", type=float, default=1.15)
    p.add_argument("--col-lo", type=int, default=108_000)
    p.add_argument("--col-hi", type=int, default=176_000)
    p.add_argument("--rear-lo", type=int, default=144_000)
    p.add_argument("--rear-hi", type=int, default=178_000)
    p.add_argument("--rear-traps", type=Path, help="Optional Bayesian rear ($) trap audit JSON")
    p.add_argument("--rear-trap-margin", type=float, default=0.5)
    p.add_argument("--culture-cohesion", action="store_true", help="Protect high-confidence 3..4 char ext_idiom/ext_place/ext_person compounds")
    p.add_argument("--enable-bridge-swap", action="store_true", help="Audit symmetric homophonous bridge suffixes (是/时, 在/再) using Qwen3.8-27B phrase_lp")
    p.add_argument("--bridge-swap-margin", type=float, default=1.2)
    p.add_argument("--inc-dir", type=Path, help="Optional incremental Qwen3.5-35B-A3B-Base distillation output directory")
    p.add_argument("--inc-cap", type=int, default=8)
    p.add_argument("--inc-min-clp", type=float, default=-5.4)
    p.add_argument("--inc-min-pmi", type=float, default=3.5)
    p.add_argument("--enable-bigram2", action="store_true", help="Include Bayesian-audited selective 2-char non-dictionary collocations from bigram2.tsv")
    p.add_argument("--b2-min-pmi", type=float, default=3.0)
    p.add_argument("--b2-min-clp", type=float, default=-4.8)
    p.add_argument("--b2-min-plp", type=float, default=-15.5)
    p.add_argument("--b2-margin", type=float, default=0.0)
    p.add_argument("--b2-hi", type=int, default=138_000)
    p.add_argument(
        "--b2-boundary-min-contexts", type=int, default=0,
        help="Minimum distinct audited stage1 left contexts to admit a weaker bigram2 hit (0 disables expansion)",
    )
    p.add_argument("--register-agreement", action="store_true", help="Use jointly supported spoken and written hits from --v2-dir")
    p.add_argument("--b2-review-export", type=Path, help="Export supported new bigrams and their homophone alternatives")
    p.add_argument("--b2-review-scores", type=Path, help="Read closed-set phrase log probabilities for those bigrams")
    p.add_argument("--len5-min-score", type=int, default=0, help="Optional floor to prune weak 5-char collocations (0 disables)")
    action = p.add_mutually_exclusive_group()
    action.add_argument("--eval", action="store_true", help="Evaluate the existing compiled gram")
    action.add_argument("--install", action="store_true", help="Install the existing compiled gram")
    p.add_argument("--compare-gram", type=Path, help="Baseline for --eval (default: released gram)")
    args = p.parse_args()
    if args.b2_boundary_min_contexts < 0 or (args.b2_boundary_min_contexts and not args.enable_bigram2):
        p.error("--b2-boundary-min-contexts must be nonnegative and requires --enable-bigram2 when positive")
    if (args.b2_review_export or args.b2_review_scores) and not (args.enable_bigram2 and args.register_agreement):
        p.error("bigram2 review requires --enable-bigram2 and --register-agreement")

    released = bg.ROOT / "qwen-zh-hans.gram"
    candidate = bg.OUT_DIR / f"{args.name}.gram"
    if args.compare_gram and not args.eval:
        p.error("--compare-gram requires --eval")
    if args.eval or args.install:
        if not candidate.is_file():
            p.error(f"compiled gram not found: {candidate}")
    if args.eval:
        baseline = (args.compare_gram or released).resolve()
        if not baseline.is_file():
            p.error(f"baseline gram not found: {baseline}")
        if candidate.samefile(baseline):
            p.error("the candidate must differ from the baseline gram")
        evaluation = subprocess.run([
            sys.executable, str(bg.TOOLS / "bench/run_bench.py"),
            "--gram", str(candidate),
            "--compare-gram", str(baseline),
            "--json", str(candidate.with_suffix(".bench.json")),
            "--gram-only",
        ])
        raise SystemExit(evaluation.returncode)

    if candidate.resolve() == released.resolve() or (candidate.is_file() and released.is_file() and candidate.samefile(released)):
        p.error("the candidate path must differ from the released gram")
    if args.install:
        with tempfile.TemporaryDirectory(prefix=".gram-release-", dir=released.parent) as temp:
            staged = Path(temp) / released.name
            shutil.copy2(candidate, staged)
            staged.replace(released)
        print(f"[v2-final] INSTALLED -> {released}", flush=True)
        return

    lex = bg.Lexicon()
    out = build_v2_gram(
        Path(args.v2_dir),
        lex,
        min_pmi=args.min_pmi,
        min_clp=args.min_clp,
        max_len=args.max_len,
        cap_core=args.cap_core,
        cap_char=args.cap_char,
        cap_tech=args.cap_tech,
        cap_m2=args.cap_m2,
        tail_min_wt=args.tail_min_wt,
        cs_floor=args.cs_floor,
        it_floor=args.it_floor,
        trap_margin=args.trap_margin,
        de_margin=args.de_margin,
        col_lo=args.col_lo,
        col_hi=args.col_hi,
        rear_lo=args.rear_lo,
        rear_hi=args.rear_hi,
        rear_traps_path=args.rear_traps,
        rear_trap_margin=args.rear_trap_margin,
        culture_cohesion=args.culture_cohesion,
        enable_bridge_swap=args.enable_bridge_swap,
        bridge_swap_margin=args.bridge_swap_margin,
        inc_dir=args.inc_dir,
        inc_cap=args.inc_cap,
        inc_min_clp=args.inc_min_clp,
        inc_min_pmi=args.inc_min_pmi,
        enable_bigram2=args.enable_bigram2,
        b2_min_pmi=args.b2_min_pmi,
        b2_min_clp=args.b2_min_clp,
        b2_min_plp=args.b2_min_plp,
        b2_margin=args.b2_margin,
        b2_boundary_min_contexts=args.b2_boundary_min_contexts,
        b2_hi=args.b2_hi,
        use_register_agreement=args.register_agreement,
        b2_review_export=args.b2_review_export,
        b2_review_scores=args.b2_review_scores,
        len5_min_score=args.len5_min_score,
    )
    gdb = bg.compile_gram(args.name, out)
    print(f"[v2-final] compiled {gdb} ({gdb.stat().st_size / (1024*1024):.2f} MiB)", flush=True)


if __name__ == "__main__":
    main()
