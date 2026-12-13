#!/usr/bin/env python3
"""重算 Rime 词频：多语境本地大模型无泄题打分 + 仓库单字频先验 + 分层软先验 + 多音字/多音词读音分权。"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import gzip
import json
import math
from pathlib import Path
import re
import sqlite3
import statistics
import sys
from tempfile import NamedTemporaryFile

FREQ_DIR = Path(__file__).resolve().parent
TOOLS = FREQ_DIR.parent
ROOT = TOOLS.parent
for _p in (str(FREQ_DIR), str(TOOLS / "dict")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from common import DICTS_DIR, TIER_RULES, load_dict_fixes, norm_pinyin, process_all, read_dict
from scorer import CONTEXTS, LEGACY_CONTEXT, load_cached_scores, score_cache_path, score_words

CACHE = TOOLS / ".cache" / "frequency"
REPORT = FREQ_DIR / "report.json"
POLYPHONE_PATH = FREQ_DIR / "polyphone_weights.tsv"
CALIBRATION_PATH = FREQ_DIR / "homophone_calibrations.tsv"
EVERYDAY_PATHS = (TOOLS / "predict" / "overrides.tsv", TOOLS / "predict" / "everyday.tsv")
SCHEMA = 4
MAX_WEIGHT = 100_000_000
HAN = re.compile(r"[\u3400-\u9fff\U00020000-\U000323af]")
REFERENCE_TIERS = ("base_core", "ext_common")
REFERENCE_MIN_WEIGHT = 10_000
REFERENCE_RATIO_LIMIT = 16.0
REFERENCE_MIX = 0.5

# 按字长（2–8 字独立分桶）对齐到 Rime 词典权重对数空间，保持单调平滑阶梯。
TARGET_MEDIAN = {"2": 10.2, "3": 9.4, "4": 9.2, "5": 6.2, "6": 5.7, "7": 5.3, "8": 4.9}
TARGET_SPREAD = {"2": 1.35, "3": 1.25, "4": 1.20, "5": 1.25, "6": 1.25, "7": 1.25, "8": 1.25}

# BPE 多 token 温和补偿与低权重单字频先验（避免 BPE 悬崖，同时防止 2-token 冷门词反超 1-token 日常词）
TOKEN_COMPENSATION = 0.20
MEAN_CF_COEF = 0.03
MIN_CF_COEF = 0.04

# 四层词库的对数软先验与上限：对低/中分长尾维持防污染压制，对高置信头部词逐步衰减惩罚。
TIER_PRIORS: dict[str, tuple[float, int]] = {
    "base_core":       (0.00, 20_000_000),
    "ext_common":      (-0.50, 3_000_000),
    "ext_idiom":       (-0.60, 1_500_000),
    "ext_place":       (-1.05,   500_000),
    "ext_person":      (-1.20,   350_000),
    "ext_poem":        (-1.05,   150_000),
    "domain_tech":     (-0.50, 1_200_000),
    "domain_finance":  (-0.65,   600_000),
    "domain_medical":  (-0.75,   500_000),
    "domain_food":     (-0.70,   500_000),
    "domain_animal":   (-1.20,   100_000),
    "extra_net":       (-0.90,   500_000),
    "extra_acg":       (-1.30,   200_000),
    "extra_minecraft": (-1.30,   100_000),
    "extra_emoji":     (-1.45,     2_000),
}
DEFAULT_TIER_PRIOR = (-1.00, 200_000)
# 温和的日常高频词提权（兼顾日常粘着词召回，且不在 base_core 同层内造成 2x 硬翻盘）
EVERYDAY_BOOST = 0.40
EVERYDAY_MIN_CEILING = 1_500_000


def bucket(word: str) -> str:
    return str(min(max(len(word), 2), 8))


def integer_weight(value: float, ceiling: int = MAX_WEIGHT) -> int:
    return max(1, min(ceiling, round(value)))


def load_everyday_words() -> set[str]:
    """读取仓库内日常高频与流行词清单（overrides.tsv + everyday.tsv）。"""
    words: set[str] = set()
    for path in EVERYDAY_PATHS:
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line or line.startswith("#"):
                continue
            key = line.split("\t", 1)[0].strip()
            if len(key) >= 2:
                words.add(key)
    return words


def load_polyphone_weights(
    path: Path = POLYPHONE_PATH,
) -> tuple[dict[tuple[str, str], float], dict[tuple[str, str], float]]:
    """读取 tools/polyphone_weights.tsv，返回单字读音占比与多字词读音倍率。"""
    char_ratios: dict[tuple[str, str], float] = {}
    word_multipliers: dict[tuple[str, str], float] = {}
    if not path.is_file():
        return char_ratios, word_multipliers
    section = ""
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line in {"[char]", "[word]"}:
            section = line[1:-1]
            continue
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        text, py, ratio_s = parts[0].strip(), norm_pinyin(parts[1]), parts[2].strip()
        try:
            ratio = float(ratio_s)
        except ValueError:
            continue
        if not text or not py or ratio <= 0:
            continue
        if section == "char" and len(text) == 1:
            char_ratios[(text, py)] = ratio
        elif section == "word" and len(text) >= 2:
            word_multipliers[(text, py)] = ratio
    return char_ratios, word_multipliers


def load_homophone_calibrations(path: Path = CALIBRATION_PATH) -> dict[tuple[str, str], float]:
    """读取 tools/homophone_calibrations.tsv，返回经独立语料复核的 (词, 拼音) 温和校准倍率。"""
    multipliers: dict[tuple[str, str], float] = {}
    if not path.is_file():
        return multipliers
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        word, py, ratio_s = parts[0].strip(), norm_pinyin(parts[1]), parts[2].strip()
        try:
            ratio = float(ratio_s)
        except ValueError:
            continue
        if len(word) >= 2 and py and ratio > 0:
            multipliers[(word, py)] = ratio
    return multipliers


def read_lexicon(directory: Path):
    word_fixes, pinyin_fixes, _ = load_dict_fixes()
    active: dict[str, tuple[str, int | None]] = {}
    word_pinyins: dict[str, set[str]] = defaultdict(set)
    py_groups: dict[str, list[tuple[str, str, int]]] = defaultdict(list)
    char_rows: list[tuple[str, str, int | None]] = []
    lengths = {name: (minimum, maximum) for name, minimum, maximum, *_ in TIER_RULES}
    paths = {path.name.removesuffix(".dict.yaml"): path for path in directory.glob("*.dict.yaml")}
    order = list(lengths) + sorted(paths.keys() - lengths.keys())
    for stem in order:
        if stem not in paths:
            continue
        minimum, maximum = lengths.get(stem, (2, 16))
        for word, pinyin, weight in read_dict(str(paths[stem]))[1]:
            word, override = word_fixes.get(word, (word, None))
            pinyin = override or pinyin
            if len(pinyin.split()) != len(word) or not minimum <= len(word) <= maximum:
                continue
            pinyin = pinyin_fixes.get((word, pinyin), pinyin)
            if stem == "base_chars":
                char_rows.append((word, pinyin, weight))
            else:
                active.setdefault(word, (stem, weight))
                word_pinyins[word].add(pinyin)
                py_groups[pinyin].append((stem, word, weight or 0))
    return active, char_rows, word_pinyins, py_groups


def build_char_weights(
    char_rows: list[tuple[str, str, int | None]],
    additions: dict[tuple[str, str], int],
    char_ratios: dict[tuple[str, str], float],
) -> tuple[dict[tuple[str, str], int], dict[str, int]]:
    """保留仓库 base_chars 的既有单字权重，补全缺字，并按 polyphone_weights.tsv 拆分高频等权多音字。"""
    weights: dict[tuple[str, str], int] = {}
    for word, py, current in char_rows:
        pair = (word, py)
        wt = current if current is not None and current > 0 else additions.get(pair, 1)
        weights[pair] = max(weights.get(pair, 0), integer_weight(wt))
    for pair, wt in additions.items():
        if pair not in weights:
            weights[pair] = integer_weight(wt)

    peaks: dict[str, int] = defaultdict(int)
    for (word, _), wt in weights.items():
        if wt > peaks[word]:
            peaks[word] = wt

    # 对 polyphone_weights.tsv [char] 中指定的等权/失衡多音字按相对主读音倍率缩放（归一化防二次衰减，保证幂等）
    max_ratio_by_char: dict[str, float] = defaultdict(float)
    for (ch, _), ratio in char_ratios.items():
        if ratio > max_ratio_by_char[ch]:
            max_ratio_by_char[ch] = ratio
    for (ch, py), ratio in char_ratios.items():
        if (ch, py) in weights and peaks.get(ch, 0) > 0:
            norm_ratio = ratio / max_ratio_by_char[ch]
            weights[(ch, py)] = integer_weight(peaks[ch] * norm_ratio)

    # 重新汇总峰值用于多字词的单字频先验
    peaks_after: dict[str, int] = defaultdict(int)
    for (word, _), wt in weights.items():
        if wt > peaks_after[word]:
            peaks_after[word] = wt
    return weights, dict(peaks_after)


def select_core_multi_context_words(
    active: dict[str, tuple[str, int | None]],
    py_groups: dict[str, list[tuple[str, str, int]]],
    everyday: set[str],
) -> set[str]:
    """圈选需要三语境精评的核心与同音竞争词集（按完整同音组纳入，保证组内 100% 同源对比）。"""
    target: set[str] = {w for w in everyday if w in active}
    # 1. 全部 base_core 2 字高频词 + 泄题敏感词
    for w, (stem, wt) in active.items():
        wi = wt or 0
        if stem == "base_core" and (wi >= 5_000 or len(w) == 2 and wi >= 2_500):
            target.add(w)
        elif wi >= 10_000:
            target.add(w)
        if wi >= 500 and any(k in w for k in ("常见", "常用", "这句话", "下面", "词语", "词汇", "句子", "用到")):
            target.add(w)
    # 2. 按同音组整组纳入：覆盖所有首屏竞争激烈（top1 >= 500）的同音组，避免前四附近混用不同评分来源
    for py, rows in py_groups.items():
        if " " not in py or len(rows) < 2:
            continue
        rows_s = sorted(rows, key=lambda x: -x[2])
        if rows_s[0][2] >= 500:
            r4_wt = rows_s[min(3, len(rows_s) - 1)][2]
            for idx, (_, w, wt) in enumerate(rows_s[:8]):
                if w in active and (idx < 6 or wt * 6 >= r4_wt):
                    target.add(w)
    return {w for w in target if HAN.search(w)}


def combine_context_scores(
    word: str,
    multi_scores: dict[str, dict[str, tuple[float, float, int]]],
) -> tuple[float, int] | None:
    """将多语境分数加权融合为无偏 (logp, tokens)。"""
    total_w = 0.0
    weighted_lp = 0.0
    toks_list: list[int] = []
    for _, ctx, weight in CONTEXTS:
        entry = multi_scores.get(ctx, {}).get(word)
        if entry is None:
            continue
        lp, _, toks = entry
        weighted_lp += weight * lp
        total_w += weight
        toks_list.append(toks)
    if total_w <= 0:
        return None
    # 使用各语境的加权 logp 与中位 token 数（通常完全一致）
    return weighted_lp / total_w, int(round(statistics.median(toks_list)))


def fit_legacy_alignment(
    active: dict[str, tuple[str, int | None]],
    multi_combined: dict[str, tuple[float, int]],
    legacy_scores: dict[str, tuple[float, float, int]],
) -> dict[str, dict[str, float]]:
    """按字长在重叠词上拟合 LEGACY_CONTEXT -> 三语境融合分 的稳健仿射对齐参数。"""
    by_b: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for w, (m_lp, _) in multi_combined.items():
        if w in legacy_scores and w in active:
            by_b[bucket(w)].append((legacy_scores[w][0], m_lp))

    all_pairs = [p for pairs in by_b.values() for p in pairs]
    alignment: dict[str, dict[str, float]] = {}
    for b in ("2", "3", "4", "5", "6", "7", "8"):
        pairs = by_b[b] if len(by_b[b]) >= 30 else all_pairs
        if not pairs:
            alignment[b] = {"old_med": 0.0, "new_med": 0.0, "scale": 1.0, "n": 0}
            continue
        olds = sorted(p[0] for p in pairs)
        news = sorted(p[1] for p in pairs)
        n = len(pairs)
        o_med = olds[n // 2]
        n_med = news[n // 2]
        o_iqr = max(olds[(3 * n) // 4] - olds[n // 4], 0.5)
        n_iqr = max(news[(3 * n) // 4] - news[n // 4], 0.5)
        scale = max(0.5, min(2.0, n_iqr / o_iqr))
        alignment[b] = {
            "old_med": round(o_med, 6),
            "new_med": round(n_med, 6),
            "scale": round(scale, 6),
            "n": n,
        }
    return alignment


def raw_word_score(
    word: str,
    logp: float,
    tokens: int,
    peaks: dict[str, int],
) -> float:
    """结合无泄题多语境对数概率、温和 BPE token 补偿与低权重单字频先验，计算连续对数词频分。"""
    char_freqs = [math.log1p(peaks.get(ch, 0)) for ch in word]
    mean_cf = statistics.mean(char_freqs)
    min_cf = min(char_freqs)
    tok_bonus = TOKEN_COMPENSATION * max(0, tokens - 1)
    return logp + tok_bonus + MEAN_CF_COEF * mean_cf + MIN_CF_COEF * min_cf


def fit_length_scales(
    active: dict[str, tuple[str, int | None]],
    raw_scores: dict[str, float],
) -> dict[str, dict[str, float]]:
    """使用仓库内参考层（2–4 字取 base_core，5–8 字取专业词库、熟语与地名）的分位数做稳健标准化。"""
    groups: dict[str, list[float]] = defaultdict(list)
    fallback: dict[str, list[float]] = defaultdict(list)
    long_ref_stems = {"domain_tech", "domain_medical", "domain_finance", "domain_food", "ext_idiom", "ext_place"}
    for word, (stem, _) in active.items():
        if word not in raw_scores:
            continue
        b = bucket(word)
        s = raw_scores[word]
        fallback[b].append(s)
        if (b in {"2", "3", "4"} and stem == "base_core") or (
            b in {"5", "6", "7", "8"} and stem in long_ref_stems
        ):
            groups[b].append(s)

    calibration: dict[str, dict[str, float]] = {}
    for b in ("2", "3", "4", "5", "6", "7", "8"):
        vals = sorted(groups[b] if len(groups[b]) >= 50 else fallback[b])
        if not vals:
            raise ValueError(f"字长 {b} 缺少可标定样本")
        n = len(vals)
        q25 = vals[n // 4]
        q50 = vals[n // 2]
        q75 = vals[(3 * n) // 4]
        iqr_sigma = max((q75 - q25) / 1.349, 0.5)
        calibration[b] = {
            "median": round(q50, 6),
            "sigma": round(iqr_sigma, 6),
            "target_median": TARGET_MEDIAN[b],
            "target_spread": TARGET_SPREAD[b],
            "reference_words": n,
        }
    return calibration


def compute_weight(
    word: str,
    stem: str,
    raw_score: float,
    calibration: dict[str, dict[str, float]],
    everyday: set[str],
) -> int:
    params = calibration[bucket(word)]
    z = (raw_score - params["median"]) / params["sigma"]
    z = max(-6.0, min(5.5, z))
    prior, ceiling = TIER_PRIORS.get(stem, DEFAULT_TIER_PRIOR)
    # 软先验：中低分长尾保持全部防污染压制，高置信头部词（z > 1.0）逐步衰减层级惩罚
    # extra_emoji 仅作 Emoji 触发补全兜底，不放宽上限以免劫持 L1–L3 同音常用词
    if prior < 0.0 and z > 1.0 and stem != "extra_emoji":
        decay = max(0.25, 1.0 - 0.25 * (z - 1.0))
        prior = prior * decay
        if z > 2.5:
            ceiling = max(ceiling, min(1_500_000, ceiling * 2))
    boost = EVERYDAY_BOOST if word in everyday else 0.0
    if word in everyday and stem != "extra_emoji":
        ceiling = max(ceiling, EVERYDAY_MIN_CEILING)
    log_weight = params["target_median"] + params["target_spread"] * z + prior + boost
    return integer_weight(math.exp(log_weight), ceiling=ceiling)


def save_json(path: Path, value: dict, compress: bool = False, indent: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        temporary_path = Path(temp.name)
    try:
        data = (json.dumps(value, ensure_ascii=False, indent=indent, separators=None if indent else (",", ":")) + "\n").encode()
        temporary_path.write_bytes(gzip.compress(data, mtime=0) if compress else data)
        temporary_path.chmod(0o644)
        temporary_path.replace(path)
    finally:
        temporary_path.unlink(missing_ok=True)


def load_weights(path: Path = CACHE / "weights.json.gz") -> dict:
    with gzip.open(path, "rt", encoding="utf-8") as source:
        data = json.load(source)
    if data.get("schema") != SCHEMA:
        raise ValueError("词频缓存格式已经更新，请先运行 build")
    return data


def snapshot_lexicon_weights(
    directory: Path,
    fallback_chars: dict[tuple[str, str], int],
    exclude_words: set[str] | None = None,
) -> tuple[dict[str, int], dict[str, int], dict[str, int]]:
    """首次建立权重缓存时，以当前词库为基线保留每条单字与多音词读音的现有权重（跳过本次未拿到评分的待标定词）。"""
    word_fixes, pinyin_fixes, _ = load_dict_fixes()
    lengths = {name: (minimum, maximum) for name, minimum, maximum, *_ in TIER_RULES}
    paths = {path.name.removesuffix(".dict.yaml"): path for path in directory.glob("*.dict.yaml")}
    order = list(lengths) + sorted(paths.keys() - lengths.keys())

    characters: dict[str, int] = {w + "\t" + py: n for (w, py), n in fallback_chars.items()}
    seen_wp: set[tuple[str, str]] = set()
    word_entries: dict[str, list[tuple[str, int]]] = defaultdict(list)

    for stem in order:
        if stem not in paths:
            continue
        minimum, maximum = lengths.get(stem, (2, 16))
        for word, pinyin, weight in read_dict(str(paths[stem]))[1]:
            word, override = word_fixes.get(word, (word, None))
            pinyin = override or pinyin
            if len(pinyin.split()) != len(word) or not minimum <= len(word) <= maximum:
                continue
            pinyin = pinyin_fixes.get((word, pinyin), pinyin)
            if stem == "base_chars":
                if weight is not None:
                    characters[word + "\t" + pinyin] = weight
                continue
            if (word, pinyin) in seen_wp:
                continue
            seen_wp.add((word, pinyin))
            if exclude_words and word in exclude_words:
                continue
            if weight is not None:
                word_entries[word].append((pinyin, weight))

    words: dict[str, int] = {}
    word_readings: dict[str, int] = {}
    for word, readings in word_entries.items():
        top_wt = max(wt for _, wt in readings)
        words[word] = top_wt
        if len(readings) > 1 and any(wt != top_wt for _, wt in readings):
            for py, wt in readings:
                word_readings[word + "\t" + py] = wt

    return dict(sorted(characters.items())), dict(sorted(words.items())), dict(sorted(word_readings.items()))


def apply_weights(
    directory: Path,
    data: dict,
    only_words: set[str] | None = None,
    floor_words: set[str] | None = None,
) -> None:
    chars = data["characters"]
    words = data["words"]
    word_readings = data.get("word_readings", {})

    def weight_for(stem, word, pinyin, current):
        if only_words is not None:
            if stem == "base_chars":
                return current
            if word in only_words:
                key = word + "\t" + pinyin
                if key in word_readings:
                    return word_readings[key]
                return words.get(word, current if current is not None else 1)
            if floor_words and word in floor_words and current is None:
                return 1
            return current
        if stem == "base_chars":
            return chars.get(word + "\t" + pinyin, current)
        key = word + "\t" + pinyin
        if key in word_readings:
            return word_readings[key]
        return words.get(word, current if current is not None else 1)

    process_all(str(directory), weight_for=weight_for)


def align_reference(args) -> None:
    """用参考词频离线校准已有通用词的权重。"""
    if args.base_weights.resolve() == args.weights_out.resolve():
        raise ValueError("基线缓存和输出缓存必须使用不同路径")
    data = load_weights(args.base_weights)
    if "reference_alignment" in data:
        raise ValueError("请使用未经参考词频校准的基线缓存")

    _, _, word_pinyins, py_groups = read_lexicon(args.dict_dir)
    protected = {word for word, _ in load_homophone_calibrations()}
    protected.update(word for word, _ in load_polyphone_weights()[1])
    eligible = {
        (word, pinyin): stem
        for pinyin, rows in py_groups.items()
        for stem, word, _ in rows
        if stem in REFERENCE_TIERS and 2 <= len(word) <= 4 and word not in protected
    }
    words = data["words"]
    readings = data.setdefault("word_readings", {})
    updates: dict[str, dict[str, int]] = defaultdict(dict)
    max_shift = math.log(REFERENCE_RATIO_LIMIT)
    for word, pinyin, reference_weight in read_dict(str(args.reference))[1]:
        if reference_weight is None or reference_weight < REFERENCE_MIN_WEIGHT:
            continue
        stem = eligible.pop((word, pinyin), None)
        if stem is None or word not in words:
            continue
        baseline = readings.get(f"{word}\t{pinyin}", words[word])
        if not 0 < baseline < reference_weight:
            continue
        shift = min(max_shift, math.log(reference_weight / baseline))
        ceiling = max(baseline, TIER_PRIORS[stem][1])
        weight = integer_weight(baseline * math.exp(REFERENCE_MIX * shift), ceiling)
        if weight != baseline:
            updates[word][pinyin] = weight

    if not updates:
        raise ValueError("参考词典与基线缓存没有需要校准的共有词条")
    for word, changed_readings in sorted(updates.items()):
        adjusted = {
            pinyin: changed_readings.get(pinyin, readings.get(f"{word}\t{pinyin}", words[word]))
            for pinyin in sorted(word_pinyins[word])
        }
        words[word] = max(adjusted.values())
        for pinyin, weight in adjusted.items():
            key = f"{word}\t{pinyin}"
            if weight == words[word]:
                readings.pop(key, None)
            else:
                readings[key] = weight

    data["reference_alignment"] = {
        "reference": args.reference.name,
        "tiers": REFERENCE_TIERS,
        "mix": REFERENCE_MIX,
        "ratio_limit": REFERENCE_RATIO_LIMIT,
        "min_reference": REFERENCE_MIN_WEIGHT,
        "boost_only": True,
    }
    save_json(args.weights_out, data, compress=True)
    apply_weights(args.dict_dir, data, only_words=set(updates))
    print(f"[frequency] aligned {len(updates):,} existing words using {args.reference.name}", flush=True)


BASE_UNIGRAM_BLEND_TIERS = (
    "base_core",
    "ext_common",
    "domain_tech",
    "domain_finance",
    "domain_medical",
    "domain_food",
    "ext_place",
    "ext_person",
)
NOISY_LOW_L2_TIERS = frozenset({"ext_place", "ext_person", "extra_net", "extra_acg", "extra_minecraft"})


def blend_base(args) -> None:
    """用预训练底座模型（Qwen3.5-35B-A3B-Base mode 0）分库分字长对齐融合词频，并压制噪声库超低权双字词。"""
    if args.base_weights.resolve() == args.weights_out.resolve():
        raise ValueError("基线缓存和输出缓存必须使用不同路径")
    data = load_weights(args.base_weights)
    if "base_unigram_blend" in data:
        raise ValueError("请使用未经底座融合的基线权重缓存")

    u0: dict[str, float] = {}
    used_sources: list[str] = []
    for path in args.unigrams:
        if not path.is_file():
            continue
        used_sources.append(str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path))
        with path.open(encoding="utf-8") as source:
            for line in source:
                parts = line.rstrip("\n").split("\t")
                if len(parts) == 3 and parts[0] == "0":
                    u0[parts[1]] = float(parts[2])
    if not u0:
        raise ValueError("未找到可用的 mode 0 底座 unigrams.tsv")

    active, _, word_pinyins, _ = read_lexicon(args.dict_dir)
    protected = {word for word, _ in load_homophone_calibrations()}
    words = data["words"]
    readings = data.setdefault("word_readings", {})

    # 按 (分库, 字长) 各自做稳健中位数/IQR 仿射对齐，防止跨库漂移影响简拼与实体召回
    aligned: dict[tuple[str, str], float] = {}
    for stem in BASE_UNIGRAM_BLEND_TIERS:
        by_len: dict[int, list[tuple[float, float]]] = defaultdict(list)
        for word, (word_stem, _) in active.items():
            if word_stem != stem or len(word) not in (2, 3, 4) or word not in u0 or word not in words:
                continue
            wt = words[word]
            if wt > 0:
                by_len[len(word)].append((u0[word], math.log(wt)))
        for length, pairs in by_len.items():
            if len(pairs) < 80:
                continue
            xs = sorted(p[0] for p in pairs)
            ys = sorted(p[1] for p in pairs)
            n = len(pairs)
            xm, ym = xs[n // 2], ys[n // 2]
            scale = max(ys[(3 * n) // 4] - ys[n // 4], 0.5) / max(xs[(3 * n) // 4] - xs[n // 4], 0.5)
            for word, (word_stem, _) in active.items():
                if word_stem == stem and len(word) == length and word in u0:
                    aligned[(stem, word)] = ym + (u0[word] - xm) * scale

    blended_count = 0
    damped_count = 0
    alpha = args.alpha
    clip = args.clip
    low_pen = args.low_l2_penalty
    low_thresh = args.low_l2_threshold

    for word, (stem, _) in active.items():
        if word not in words or words[word] <= 0:
            continue
        old_top = words[word]
        base_lw = math.log(old_top)
        changed = False
        if alpha > 0.0 and (stem, word) in aligned and word not in protected:
            delta = max(-clip, min(clip, aligned[(stem, word)] - base_lw))
            base_lw += alpha * delta
            blended_count += 1
            changed = True
        if low_pen != 0.0 and stem in NOISY_LOW_L2_TIERS and len(word) == 2 and old_top < low_thresh:
            base_lw += low_pen
            damped_count += 1
            changed = True
        if not changed:
            continue

        ceiling = max(old_top, TIER_PRIORS.get(stem, DEFAULT_TIER_PRIOR)[1])
        new_top = integer_weight(math.exp(base_lw), ceiling=ceiling)
        if new_top == old_top:
            continue
        ratio = new_top / old_top
        words[word] = new_top
        for py in word_pinyins.get(word, ()):
            key = f"{word}\t{py}"
            if key in readings:
                readings[key] = integer_weight(readings[key] * ratio, ceiling=ceiling)

    data["base_unigram_blend"] = {
        "sources": used_sources,
        "alpha": alpha,
        "clip": clip,
        "low_l2_penalty": low_pen,
        "low_l2_threshold": low_thresh,
        "tiers": list(BASE_UNIGRAM_BLEND_TIERS),
        "blended_words": blended_count,
        "damped_low_l2": damped_count,
    }
    save_json(args.weights_out, data, compress=True)
    if not args.no_apply:
        apply_weights(args.dict_dir, data)
    print(
        f"[frequency] blended {blended_count:,} words (alpha={alpha}, clip={clip}) "
        f"and damped {damped_count:,} low-wt L2 words -> {args.weights_out}",
        flush=True,
    )


def corpus_evidence(path: Path, source_docs: list[int]) -> dict[str, tuple[float, int, int]]:
    """汇总分词文档频率。单个来源的贡献最多为次高来源的两倍。"""
    if len(source_docs) < 4 or min(source_docs) <= 0:
        raise ValueError("需要至少四个非空来源的文档数")
    evidence = {}
    with path.open(encoding="utf-8") as stream:
        for number, line in enumerate(stream, 1):
            word, tf, *fields = line.rstrip("\n").split("\t")
            counts = list(map(int, fields))
            if len(counts) != len(source_docs) or any(
                count < 0 or count > size for count, size in zip(counts, source_docs)
            ) or sum(counts) > int(tf):
                raise ValueError(f"{path}:{number} 分来源文档频率与语料规模不符")
            df = sum(counts)
            support = sum(count >= 2 for count in counts)
            if df < 20 or support < 3:
                continue
            rates = sorted(count / max(70_000, size) for count, size in zip(counts, source_docs))
            rate = sum(rates[:-1]) + min(rates[-1], 2 * rates[-2])
            evidence[word] = rate, df, support
    return evidence


def blend_corpus(args) -> None:
    """按同音组对齐字词先验，把实际对数变化保存在快照内供跨词搭配补偿。"""
    if args.base_weights.resolve() == args.weights_out.resolve():
        raise ValueError("基线缓存和输出缓存必须使用不同路径")
    data = load_weights(args.base_weights)
    if "corpus_blend" in data:
        raise ValueError("请使用未经语料融合的基线权重缓存")
    evidence = corpus_evidence(args.frequency, args.source_docs)
    _, characters, readings, groups = read_lexicon(args.dict_dir)
    for word, py, weight in characters:
        readings[word].add(py)
        groups[py].append(("base_chars", word, weight))
    protected = {word for word, _ in load_homophone_calibrations()}
    protected.update(word for word, _ in load_polyphone_weights()[1])
    protected.update(word for word, _ in load_dict_fixes()[2])

    shifts = {}
    changes = Counter()
    for py, entries in groups.items():
        pool = [(tier, word, weight) for tier, word, weight in entries if weight and word in evidence]
        if len(pool) < 2:
            continue
        scale = sum(weight for _, _, weight in pool) / sum(evidence[word][0] for _, word, _ in pool)
        for tier, word, weight in pool:
            if tier not in ("base_chars", "base_core", "ext_common") or word in protected or len(readings[word]) != 1:
                continue
            rate, df, support = evidence[word]
            if df < 50 or support < 4:
                continue
            key = f"{word}\t{py}" if tier == "base_chars" else word
            target = data["characters"] if tier == "base_chars" else data["words"]
            if target.get(key) != weight:
                raise ValueError(f"词典与基线快照权重不一致，条目为 {word} {py}")
            delta = math.log(rate * scale / weight)
            if abs(delta) < 0.4:
                continue
            confidence = math.sqrt(df / (df + 120)) * min(1, support / 6)
            alpha = 0.35 if tier == "base_chars" else 0.50
            ceiling = MAX_WEIGHT if tier == "base_chars" else max(weight, TIER_PRIORS[tier][1])
            shift = max(-2.0, min(2.0, delta)) * confidence * alpha
            value = integer_weight(weight * math.exp(shift), ceiling)
            if value != weight:
                target[key] = value
                shifts[word] = math.log(value / weight)
                changes[tier] += 1
    data["corpus_blend"] = {"source_docs": args.source_docs, "log_shifts": shifts}
    save_json(args.weights_out, data, compress=True)
    print(f"[frequency] {dict(changes)} -> {args.weights_out}")


def require_offline_full_coverage(
    active: dict[str, tuple[str, int | None]],
    raw_scores: dict[str, float],
) -> None:
    missing_scores = sorted(word for word in active if word not in raw_scores)
    if missing_scores:
        sample = ", ".join(missing_scores[:10])
        raise RuntimeError(
            f"离线全量构建缺少 {len(missing_scores):,} 个词的评分"
            f"（示例：{sample}）；请补齐缓存或改用 patch"
        )


def build(args) -> None:
    active, char_rows, word_pinyins, py_groups = read_lexicon(args.dict_dir)
    if not active or not char_rows:
        raise ValueError("需要完整词库，包括 base_chars.dict.yaml")

    additions = load_dict_fixes()[2]
    char_ratios, poly_word_multipliers = load_polyphone_weights()
    homophone_calibrations = load_homophone_calibrations()
    word_multipliers = dict(poly_word_multipliers)
    for pair, mult in homophone_calibrations.items():
        word_multipliers[pair] = word_multipliers.get(pair, 1.0) * mult
    char_weights, peaks = build_char_weights(char_rows, additions, char_ratios)
    everyday = load_everyday_words()

    is_patch = args.command == "patch"
    old_report = json.loads(REPORT.read_text(encoding="utf-8")) if is_patch else {}
    if is_patch and old_report.get("schema") != SCHEMA:
        raise ValueError("词频标定版本已更新，请先运行 build")

    cached_data: dict | None = None
    previous: dict[str, int] = {}
    if is_patch and (CACHE / "weights.json.gz").is_file():
        cached_data = load_weights()
        previous = cached_data["words"]

    scorable = {word for word in active if HAN.search(word)}
    score_database = score_cache_path(CACHE)
    legacy_scores = load_cached_scores(score_database, [LEGACY_CONTEXT], scorable)[LEGACY_CONTEXT]

    if args.words_file is not None:
        to_score = scorable & {
            line.strip() for line in args.words_file.read_text(encoding="utf-8").splitlines() if line.strip()
        }
    elif args.words is not None:
        to_score = scorable & set(args.words)
    elif is_patch:
        unweighted = {word for word, (_, weight) in active.items() if weight is None or weight <= 10}
        to_score = (scorable - previous.keys()) | unweighted if previous else unweighted
    elif args.full_contexts:
        to_score = scorable
    else:
        # 核心与同音竞争词集全量三语境精评；任何无旧缓存的新词也自动三语境补齐
        core_set = select_core_multi_context_words(active, py_groups, everyday)
        uncached_anywhere = scorable - legacy_scores.keys()
        to_score = core_set | uncached_anywhere

    # patch 模式仅处理目标词，避免重算或覆盖未选中的词条
    eval_scope = to_score if is_patch else scorable

    if args.offline:
        ctx_list = [ctx for _, ctx, _ in CONTEXTS]
        multi_scores = load_cached_scores(score_database, ctx_list, eval_scope)
    else:
        scored_subset = score_words(to_score, score_database, args.workers)
        ctx_list = [ctx for _, ctx, _ in CONTEXTS]
        multi_scores = load_cached_scores(score_database, ctx_list, eval_scope)
        for ctx, sub in scored_subset.items():
            multi_scores[ctx].update(sub)

    # 融合多语境分数，并用重叠集拟合旧语境仿射对齐（用于长尾低频词无缝衔接）
    multi_combined: dict[str, tuple[float, int]] = {}
    for word in eval_scope:
        comb = combine_context_scores(word, multi_scores)
        if comb is not None:
            multi_combined[word] = comb

    legacy_alignment = (
        old_report.get("legacy_alignment", {})
        if is_patch and old_report.get("legacy_alignment")
        else fit_legacy_alignment(active, multi_combined, legacy_scores)
    )

    raw_scores: dict[str, float] = {}
    source_kind: dict[str, str] = {}
    for word in eval_scope:
        if word in multi_combined:
            lp, toks = multi_combined[word]
            raw_scores[word] = raw_word_score(word, lp, toks, peaks)
            source_kind[word] = "multi_context"
        elif word in legacy_scores:
            old_lp, _, toks = legacy_scores[word]
            al = legacy_alignment[bucket(word)]
            aligned_lp = al["new_med"] + (old_lp - al["old_med"]) * al["scale"]
            raw_scores[word] = raw_word_score(word, aligned_lp, toks, peaks)
            source_kind[word] = "legacy_aligned"

    if args.offline and not is_patch:
        require_offline_full_coverage(active, raw_scores)

    calibration = old_report["calibration"] if is_patch else fit_length_scales(active, raw_scores)

    if is_patch:
        # 增量模式：只更新拿到新评分的目标词及其多音读音；缺评分的目标词完整保留词库各读音原权重
        patched_words: dict[str, int] = {}
        patched_readings: dict[str, int] = {}
        floor_words: set[str] = set()
        provenance = Counter()
        for word in sorted(to_score):
            stem, current = active[word]
            if word in raw_scores:
                value = compute_weight(word, stem, raw_scores[word], calibration, everyday)
                provenance[source_kind[word]] += 1
                patched_words[word] = value
                for py in word_pinyins.get(word, ()):
                    mult = word_multipliers.get((word, py))
                    if mult is not None:
                        patched_readings[word + "\t" + py] = integer_weight(value * mult)
            else:
                # 缺评分时保留各读音在词库中的既有权重，仅对词库中原本缺失权重的条目兜底补 1
                floor_words.add(word)
                provenance["existing" if current is not None else "floor"] += 1

        if cached_data is not None:
            base_characters = cached_data["characters"]
            merged_words = dict(cached_data["words"])
            merged_readings = dict(cached_data.get("word_readings", {}))
        else:
            # 首次无缓存时，用当前词库建立完整基线并保留每条读音的既有权重；
            # 本次请求标定但缺评分的词不写入基线，以便补齐评分后可由默认 patch 自动补标。
            unscored_targets = to_score - patched_words.keys()
            base_characters, merged_words, merged_readings = snapshot_lexicon_weights(
                args.dict_dir, char_weights, exclude_words=unscored_targets,
            )
        merged_words.update(patched_words)
        for word in patched_words:
            for key in [k for k in merged_readings if k.startswith(word + "\t")]:
                del merged_readings[key]
        merged_readings.update(patched_readings)
        data = {
            "schema": SCHEMA,
            "characters": base_characters,
            "words": dict(sorted(merged_words.items())),
            "word_readings": dict(sorted(merged_readings.items())),
        }
        for field in ("reference_alignment", "base_unigram_blend", "corpus_blend"):
            if cached_data is not None and field in cached_data:
                data[field] = cached_data[field]
        if "corpus_blend" in data:
            for word in patched_words:
                data["corpus_blend"]["log_shifts"].pop(word, None)
        # 默认仅在操作仓库词库目录时更新本地缓存；显式指定 --weights-out 时写到指定路径供 sync.py 原子提交。
        # 首次无缓存且存在待标定词时，即使本次 0 个拿到评分，也保存排除待补标词的旧词基线，便于补齐评分后自动补标。
        weights_target = args.weights_out
        if weights_target is None and args.dict_dir.resolve() == Path(DICTS_DIR).resolve():
            weights_target = CACHE / "weights.json.gz"
        if weights_target is not None and (patched_words or cached_data is not None or (to_score and merged_words)):
            save_json(weights_target, data, compress=True)
        print(
            f"[frequency] patched {len(patched_words):,} target words "
            f"(polyphone_overrides={len(patched_readings)}), provenance={dict(provenance)}",
            flush=True,
        )
        if not args.no_apply:
            apply_weights(args.dict_dir, data, only_words=set(patched_words), floor_words=floor_words)
        return

    weights: dict[str, int] = {}
    word_readings: dict[str, int] = {}
    provenance = Counter()
    for word, (stem, current) in sorted(active.items()):
        if word in raw_scores:
            value = compute_weight(word, stem, raw_scores[word], calibration, everyday)
            provenance[source_kind[word]] += 1
        elif word in previous:
            value = previous[word]
            provenance["previous"] += 1
        else:
            value = 1
            provenance["floor"] += 1
        weights[word] = value
        # 对多音词应用 (word, pinyin) 读音分权倍率
        for py in word_pinyins.get(word, ()):
            mult = word_multipliers.get((word, py))
            if mult is not None:
                word_readings[word + "\t" + py] = integer_weight(value * mult)

    data = {
        "schema": SCHEMA,
        "characters": {w + "\t" + py: n for (w, py), n in sorted(char_weights.items())},
        "words": weights,
        "word_readings": dict(sorted(word_readings.items())),
    }
    save_json(CACHE / "weights.json.gz", data, compress=True)

    if not is_patch:
        models_set: set[str] = set()
        if score_database.is_file():
            with sqlite3.connect(score_database) as db:
                for _, ctx, _ in CONTEXTS:
                    row = db.execute("SELECT models FROM score_models WHERE context = ?", (ctx,)).fetchone()
                    if row:
                        models_set.update(json.loads(row[0]))
        report = {
            "schema": SCHEMA,
            "sources": {
                "base_chars": "dicts/base_chars.dict.yaml",
                "polyphone_weights": POLYPHONE_PATH.name if POLYPHONE_PATH.is_file() else None,
                "homophone_calibrations": CALIBRATION_PATH.name if CALIBRATION_PATH.is_file() else None,
                "everyday_lists": [str(p.relative_to(ROOT)) for p in EVERYDAY_PATHS if p.is_file()],
                "external_downloads": [],
            },
            "models": sorted(models_set),
            "contexts": [{"name": n, "prefix": c, "weight": w} for n, c, w in CONTEXTS],
            "formula": {
                "token_compensation": TOKEN_COMPENSATION,
                "mean_cf_coef": MEAN_CF_COEF,
                "min_cf_coef": MIN_CF_COEF,
                "everyday_boost": EVERYDAY_BOOST,
                "gram_bonus": 0.0,
            },
            "readings": len(char_weights),
            "words": len(weights),
            "polyphone_word_overrides": sum(1 for (w, py) in poly_word_multipliers if w in weights and py in word_pinyins.get(w, ())),
            "homophone_calibration_overrides": sum(1 for (w, py) in homophone_calibrations if w in weights and py in word_pinyins.get(w, ())),
            "polyphone_char_overrides": sum(1 for pair in char_ratios if pair in char_weights),
            "everyday_words": len(everyday & active.keys()),
            "coverage": dict(provenance),
            "legacy_alignment": legacy_alignment,
            "calibration": calibration,
        }
        save_json(REPORT, report, indent=2)

    print(
        f"[frequency] {len(weights):,} words, {len(char_weights):,} single-character readings, "
        f"polyphone_word_overrides={len(word_readings)}, provenance={dict(provenance)}",
        flush=True,
    )
    if not args.no_apply:
        apply_weights(args.dict_dir, data)


def show_status(args) -> None:
    active, char_rows, _, _ = read_lexicon(args.dict_dir)
    scorable = {word for word in active if HAN.search(word)}

    weights_cache = CACHE / "weights.json.gz"
    uncached: set[str] = set()
    cached_count = 0
    if weights_cache.is_file():
        wdata = load_weights()
        cached_words = wdata.get("words", {})
        cached_count = len(scorable & cached_words.keys())
        uncached = scorable - cached_words.keys()
    else:
        uncached = {w for w, (_, wt) in active.items() if wt is None or wt <= 10}

    score_db = score_cache_path(CACHE)
    scored_uncached = 0
    if uncached and score_db.is_file():
        ctx_list = [ctx for _, ctx, _ in CONTEXTS]
        ms = load_cached_scores(score_db, ctx_list, uncached)
        scored_uncached = sum(1 for w in uncached if combine_context_scores(w, ms) is not None)

    print(f"[status] dicts={len(active):,} words, {len(char_rows):,} char readings")
    if weights_cache.is_file():
        print(
            f"[status] local weights.json.gz: {cached_count:,} covered, "
            f"{len(uncached):,} uncached (cached_llm_scores={scored_uncached:,})"
        )
    else:
        print(f"[status] local weights.json.gz: absent (placeholder/unweighted words={len(uncached):,})")
    if uncached:
        by_stem = Counter(active[w][0] for w in uncached)
        print("  uncached by tier: " + ", ".join(f"{k}={v}" for k, v in by_stem.most_common()))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("build", "patch", "apply", "status"):
        command = commands.add_parser(name)
        command.add_argument("--dict-dir", type=Path, default=Path(DICTS_DIR), help=argparse.SUPPRESS)
        if name in ("build", "patch"):
            command.add_argument("--workers", type=int, default=2, help="每个 vLLM 节点的并发请求数")
            command.add_argument("--no-apply", action="store_true", help="生成标定结果后暂不写回词库")
            command.add_argument("--offline", action="store_true", help="仅用本地 SQLite 缓存重算，不请求 vLLM")
            command.add_argument("--full-contexts", action="store_true", help="全量词库均请求三语境 vLLM 评分")
            command.set_defaults(words=None, words_file=None, weights_out=None)
        if name == "patch":
            selection = command.add_mutually_exclusive_group()
            selection.add_argument("--words", nargs="+", help="仅给这些词请求模型分数")
            selection.add_argument("--words-file", type=Path, help=argparse.SUPPRESS)
            command.add_argument("--weights-out", type=Path, default=None, help=argparse.SUPPRESS)
        if name == "apply":
            command.add_argument("--weights-file", type=Path, default=CACHE / "weights.json.gz")
    alignment = commands.add_parser("align-reference", help="使用本地参考词频校准已有通用词")
    alignment.add_argument("--dict-dir", type=Path, default=Path(DICTS_DIR))
    alignment.add_argument("--reference", type=Path, required=True, help="提供数值权重的参考 Rime 词典")
    alignment.add_argument("--base-weights", type=Path, required=True, help="未经参考校准的基线权重缓存")
    alignment.add_argument("--weights-out", type=Path, required=True, help="校准后缓存的输出路径")
    blending = commands.add_parser("blend-base", help="按分库分字长融合预训练底座 mode 0 词频并压制噪声低权双字词")
    blending.add_argument("--dict-dir", type=Path, default=Path(DICTS_DIR))
    blending.add_argument("--base-weights", type=Path, required=True, help="融合前基线权重缓存")
    blending.add_argument("--weights-out", type=Path, required=True, help="融合后缓存的输出路径")
    blending.add_argument(
        "--unigrams", type=Path, nargs="+",
        default=[
            TOOLS / ".cache/gram/qwen35_v2/unigrams.tsv",
            TOOLS / ".cache/gram/qwen35_v24_inc/unigrams.tsv",
            TOOLS / ".cache/gram/lexicon_ab/fresh_main/unigrams.tsv",
        ],
    )
    blending.add_argument("--alpha", type=float, default=0.25)
    blending.add_argument("--clip", type=float, default=2.0)
    blending.add_argument("--low-l2-penalty", type=float, default=-2.0)
    blending.add_argument("--low-l2-threshold", type=int, default=3000)
    blending.add_argument("--no-apply", action="store_true")
    corpus = commands.add_parser("blend-corpus", help="用分来源文档频率校准同音字词，生成供 apply 使用的新快照")
    corpus.add_argument("--dict-dir", type=Path, default=Path(DICTS_DIR))
    corpus.add_argument("--base-weights", type=Path, required=True)
    corpus.add_argument("--weights-out", type=Path, required=True)
    corpus.add_argument("--frequency", type=Path, required=True, help="每行依次为词、总词频、各来源文档频率，以制表符分隔")
    corpus.add_argument("--source-docs", type=int, nargs="+", required=True, help="按频率表列顺序给出各来源文档数")
    args = parser.parse_args()
    if args.command == "apply":
        apply_weights(args.dict_dir, load_weights(args.weights_file))
    elif args.command == "align-reference":
        align_reference(args)
    elif args.command == "blend-base":
        blend_base(args)
    elif args.command == "blend-corpus":
        blend_corpus(args)
    elif args.command == "status":
        show_status(args)
    else:
        if args.workers < 1:
            parser.error("--workers 必须大于 0")
        build(args)
        if not args.offline:
            sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "docs"))
            import update_ledger
            update_ledger.refresh_ledger(quiet=True)


if __name__ == "__main__":
    main()
