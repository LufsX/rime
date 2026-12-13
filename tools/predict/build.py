#!/usr/bin/env python3
"""Build the Rime post-commit prediction table offline."""

import argparse
from collections import Counter, defaultdict
import gzip
import math
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
LEGACY = HERE / "legacy.tsv.gz"
CORPUS_FILES = ("知频.txt", "2字词频表.txt", "3字统计结果.txt")
OUTPUT = ROOT / "predict.db"
DEFAULT_TSV = ROOT / "tools/.cache/predict/predict.tsv"
DEFAULT_BUILD_PREDICT = ROOT / "tools/.cache/native_predict/build_predict"
DEFAULT_QWEN35_DIR = ROOT / "tools/.cache/gram/qwen35_v2"
DEFAULT_PARTICLES_DB = ROOT / "tools/.cache/predict/particles.sqlite3"
HAN = re.compile(r"[㐀-鿿]+")
MAX_CONTEXT = 8
MAX_CANDIDATES = 4
RARE_CHAR_WEIGHT = 80000
# 多字句尾回退只限语法延续虚词，与 lua/post_commit_predict.lua 保持一致。
PARTICLES = set("的了过着")
# 句末口语语气词：长尾单字续写时允许这类自然口语助词。
COLLOQUIAL_PARTICLES = set("吗呢吧啊呀啦嘛哦了没")
# 「的/地/得」因 BPE 常与前词合并（如 重要的/慢慢地/觉得），由 BPE-safe 条件概率门控统一注入。
STRUCT_PARTICLES = set("的地得")
PARTICLE_SKIP_ENDINGS = set("的地得了吗呢吧啊呀嘛哦着过")
# 百科释义、知乎提问体、公文套话：日常输入联想中直接剔除。
WRITTEN_CLICHES = {
    "是指", "是一种", "的定义", "看待", "如何评价", "评价", "时间序列", "问题描述",
    "之一", "所示", "如下", "如下所示", "为例", "详见", "点击", "转载", "原创",
    "参考文献", "百度百科", "维基百科", "有限公司", "股份有限公司", "自治区",
    "人民政府", "新闻网", "日报", "研究院", "研究所", "出版社", "综述", "概述",
    "引言", "摘要", "目录", "结论", "方法论", "示意图", "如下表", "编者",
}
WEAK = set("一二三四五六七八九十第等某其该")
NAME_ENDING = re.compile(r"(?:大学|学院|研究院|研究所|新闻网|日报|男篮|集团|有限公司|政府|自治区|高新区|博物院|事变|战役|交大)$")
FOOD_STEMS = set("饭粉茶烫锅馍啡")
PLACE_KEYS = set("""
西安 北京 上海 广州 深圳 杭州 成都 重庆 武汉 南京 苏州 长沙 郑州 昆明 贵阳
天津 合肥 福州 厦门 青岛 大连 沈阳 哈尔滨 长春 西宁 兰州 乌鲁木齐 拉萨 太原 济南
嘉兴 宁波 南宁 洛阳 徐州 常州 无锡 珠海 佛山 东莞 汕头 泉州 南昌 石家庄 呼和浩特
香港 澳门 台北 三亚 海口 中国 日本 韩国 泰国 新加坡 英国 法国 德国 美国
""".split())


def read_dict(filename):
    _, _, body = (ROOT / "dicts" / f"{filename}.dict.yaml").read_text(encoding="utf-8").partition("\n...\n")
    words = Counter()
    for row in body.splitlines():
        fields = row.split("\t")
        if len(fields) >= 2 and HAN.fullmatch(fields[0]):
            word = fields[0]
            weight = int(fields[2]) if len(fields) > 2 and fields[2].isdigit() else 1
            words[word] = max(words[word], weight)
    return words


def valid(text, chars, limit):
    return 0 < len(text) <= limit and all(c in chars for c in text)


def manual_rows(path, chars):
    rows = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line or line.startswith("#"):
            continue
        key, normal, *completion = line.split("\t")
        tails = (completion or [""])[0]
        texts = [text for group in (normal, tails) for text in group.split(",") if text]
        if not valid(key, chars, MAX_CONTEXT) or any(not valid(text, chars, 6) for text in texts):
            raise ValueError(f"{path}:{number}: invalid key or candidate")
        if key in rows or len(texts) != len(set(texts)):
            raise ValueError(f"{path}:{number}: duplicate key or candidate")
        rows[key] = (normal.split(",") if normal else [], tails.split(",") if tails else [])
    return rows


def read_legacy(path, chars):
    rows = defaultdict(Counter)
    if path is None:
        return rows
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as source:
        for line in source:
            key, text, weight = line.rstrip("\n").split("\t")
            if valid(key, chars, MAX_CONTEXT) and valid(text, chars, 6):
                rows[key][text] = max(rows[key][text], int(weight))
    return rows


def read_corpus(paths, keys, chars):
    """Count continuations in corpus n-grams (phrase<TAB>count)."""
    rows = defaultdict(Counter)
    for path in paths:
        with path.open(encoding="utf-8-sig") as source:
            for line in source:
                fields = line.split()
                if len(fields) < 2 or not fields[1].isdigit():
                    continue
                phrase, count = fields[0], int(fields[1])
                if count < 3 or not valid(phrase, chars, MAX_CONTEXT + 6):
                    continue
                for cut in range(max(1, len(phrase) - 6), min(len(phrase), MAX_CONTEXT + 1)):
                    key = phrase[:cut]
                    if key in keys:
                        tail = phrase[cut:]
                        rows[key][tail] = max(rows[key][tail], count)
    return rows


def read_qwen35(qwen35_dir: Path | None, keys, chars, lexicon, tech_keys):
    """Read Qwen3.5-35B-A3B-Base full-vocab conditional next-word probabilities (stage1+stage2)."""
    rows = defaultdict(dict)
    if qwen35_dir is None or not qwen35_dir.is_dir():
        return rows
    four_prefixes = {w[:3] for w in lexicon if len(w) == 4}
    for fname in ("stage1.tsv", "stage2.tsv"):
        path = qwen35_dir / fname
        if not path.is_file():
            continue
        with path.open("r", encoding="utf-8") as source:
            for line in source:
                parts = line.rstrip("\n").split("\t")
                if len(parts) != 5:
                    continue
                m_s, key, w2, clp_s, pmi_s = parts
                if key not in keys:
                    continue
                m = int(m_s)
                if m == 2 or (m == 1 and key not in tech_keys):
                    continue
                if not valid(w2, chars, 4):
                    continue
                clp = float(clp_s)
                if clp < -7.2:
                    continue
                pmi = float(pmi_s)
                if pmi < 0.8:
                    continue
                # Strict word-completeness guard: prevent truncated fragments like 新+加, 看+了一
                if w2 not in lexicon and (key + w2) not in lexicon:
                    continue
                comb = key + w2
                if len(comb) == 3 and len(w2) == 1 and comb not in lexicon and comb in four_prefixes and w2 not in COLLOQUIAL_PARTICLES:
                    continue
                # Conditional probability FIRST (true next-word hit rate) + gentle PMI tie-breaker
                score = clp + 0.14 * min(pmi, 7.0) + (0.35 if m == 1 else 0.0)
                prev = rows[key].get(w2)
                if prev is None or score > prev:
                    rows[key][w2] = score
    return rows


def is_echo(key, text):
    if text == key or text.startswith(key):
        return True
    if len(text) == 1 and len(key) >= 2 and text in key and text not in "哈嗯哦啊点下":
        return True
    if len(text) >= 2 and (key.startswith(text) or key.endswith(text)):
        return True
    return False


def candidate_kind(key, text, explicit, lexicon, places, proper):
    if text in explicit or key + text in proper:
        return True
    if key in places and (NAME_ENDING.search(text) or text in "市省区县镇乡"):
        return True
    # An attested compound split inside a word, e.g. 生 + 物学.
    return (key + text in lexicon and text not in lexicon and len(text) > 1
            and text[0] not in COLLOQUIAL_PARTICLES and text[0] not in PARTICLES)


def is_redundant(text, result):
    if text in result:
        return True
    for prev in result:
        if len(prev) > 1 and text.startswith(prev):
            return True
        if len(text) == 1 and len(prev) > 1 and prev.startswith(text):
            return True
    return False


def read_particles(path: Path | None) -> dict[str, tuple[float, float, float]]:
    if path is None or not path.is_file():
        return {}
    con = sqlite3.connect(str(path))
    rows = {k: (float(de), float(di), float(de2)) for k, de, di, de2 in con.execute("SELECT key, lp_de, lp_di, lp_de2 FROM particles")}
    con.close()
    return rows


def select_structural_particle(key: str, scores: tuple[float, float, float] | None) -> tuple[str, int] | None:
    """Return (particle, target_slot_index) when BPE-safe P(的/地/得 | key) is genuinely strong."""
    if scores is None or not key or key[-1] in PARTICLE_SKIP_ENDINGS or key in PLACE_KEYS:
        return None
    de, di, de2 = scores
    # Decide winner with unambiguous grammar margin (防止形容词/副词/补语互串)
    picked: tuple[str, float] | None = None
    if di >= -2.15 and di >= de - 0.25 and di >= de2 + 0.50:
        picked = ("地", di)
    elif de2 >= -2.20 and de2 >= de + 0.50 and de2 >= di + 0.50:
        picked = ("得", de2)
    elif de >= -2.45 and de >= di + 0.70 and de >= de2 + 0.70:
        picked = ("的", de)
    if picked is None:
        return None
    p, lp = picked
    if lp >= 1.50:
        slot = 0  # 强粘着词干（如 觉→得、舍不→得）
    elif lp >= 0.0:
        slot = 1  # 高频修饰/补语（如 非常多→的、可爱→的、静静→地、值→得）
    elif lp >= -1.20:
        slot = 2  # 常用修饰/状语（如 重要→的、漂亮→的、不同→的、慢慢→地）
    else:
        slot = 3  # 温和自然修饰（如 自己→的、所有→的、轻轻→地）
    return p, slot


def apply_structural_particle(key: str, result: list[str], preferred: list[str], particle_scores: tuple[float, float, float] | None) -> list[str]:
    if preferred or particle_scores is None:
        return result
    choice = select_structural_particle(key, particle_scores)
    if choice is None:
        return result
    p, slot = choice
    if p in result:
        return result
    # 「的人」等具体续写优先保留，有空位时仍可单独选「的」。
    if any(item.removeprefix("+").startswith(p) for item in result):
        return (result + [p])[:MAX_CANDIDATES]
    idx = min(slot, len(result))
    return (result[:idx] + [p] + result[idx:])[:MAX_CANDIDATES]


def rank(key, legacy, corpus, generated, manual, lexicon, core, places, proper, qwen35=None, particle_scores=None):
    generated_next, generated_completion = generated
    preferred, manual_completion = manual
    if manual_completion and not preferred:
        return ["+" + text for text in manual_completion[:MAX_CANDIDATES]]

    explicit = set(generated_completion + manual_completion)
    generated_set = set(generated_next)
    preferred_set = set(preferred)
    q35_map = qwen35 or {}

    # 1. 人工校订优先，其次 Qwen3.8-27B 生成并经条件对数概率重排的核心续写
    result = []
    for text in preferred:
        if len(result) >= MAX_CANDIDATES:
            break
        if not is_redundant(text, result):
            result.append(text)
    for text in generated_next:
        if len(result) >= MAX_CANDIDATES:
            break
        if is_echo(key, text) or text in WRITTEN_CLICHES or text in WEAK:
            continue
        if len(text) == 1 and text in STRUCT_PARTICLES:
            continue
        if candidate_kind(key, text, explicit, lexicon, places, proper):
            continue
        if not is_redundant(text, result):
            result.append(text)

    # 2. Qwen3.5-35B-A3B-Base 全词表条件概率（覆盖 7.7 万通用 + 2.6 万技术长尾，取代旧知乎/3字语料）
    rare_char = len(key) == 1 and lexicon[key] < RARE_CHAR_WEIGHT
    key_is_particle = len(key) == 1 and (key in PARTICLES or key in COLLOQUIAL_PARTICLES)
    if len(result) < MAX_CANDIDATES and q35_map and not rare_char:
        q35_ranked = []
        for text, raw_s in q35_map.items():
            if text in preferred_set or text in generated_set:
                continue
            if is_echo(key, text) or text in WEAK or text in WRITTEN_CLICHES:
                continue
            if len(text) == 1:
                if text in STRUCT_PARTICLES:
                    continue
                compound_weight = lexicon[key + text] if not key_is_particle else 0
                is_strong_char = lexicon[text] >= 300_000 and raw_s >= -3.4
                if text not in COLLOQUIAL_PARTICLES and not is_strong_char and compound_weight < 8000:
                    continue
                if key in places and text not in "人市吗呢啊的":
                    continue
            if key[-1] in FOOD_STEMS and text in "了吃去吧好":
                continue
            completion = candidate_kind(key, text, explicit, lexicon, places, proper)
            if completion:
                continue
            word_weight = lexicon[text]
            core_weight = core[text]
            known_bonus = 0.65 if core_weight >= 5000 else (0.30 if word_weight >= 1000 else 0.0)
            len_adj = 0.35 if 2 <= len(text) <= 3 else (-0.75 if len(text) == 1 else -0.25)
            # Mild corpus corroboration bonus without letting old Zhihu override Qwen3.5
            corp_bonus = min(0.45, math.log1p(corpus[text] / 20) * 0.15) if corpus[text] else 0.0
            q35_ranked.append((-(raw_s + known_bonus + len_adj + corp_bonus), text))
        q35_ranked.sort()
        single_count = sum(1 for item in result if len(item) == 1)
        for _, text in q35_ranked:
            if len(result) >= MAX_CANDIDATES:
                break
            if len(text) == 1 and single_count >= 1 and len(result) >= 1:
                continue
            if not is_redundant(text, result):
                result.append(text)
                if len(text) == 1:
                    single_count += 1

    if len(result) >= MAX_CANDIDATES:
        return apply_structural_particle(key, result, preferred, particle_scores)

    pool = set(legacy) | set(corpus) | explicit
    ranked = []

    for text in pool:
        if text in preferred_set or text in generated_set or text in result:
            continue
        if is_echo(key, text) or text in WEAK or text in WRITTEN_CLICHES:
            continue
        completion = candidate_kind(key, text, explicit, lexicon, places, proper)
        if rare_char and text not in explicit:
            if not lexicon[key + text] or corpus[text] < 20:
                continue
            completion = True
        if not completion and len(text) == 1:
            # 「的/地/得」由 BPE-safe 条件概率门控统一处理；其余单字凭概率/构词自然排序，不硬编码虚词黑名单。
            if text in STRUCT_PARTICLES:
                continue
            compound_weight = lexicon[key + text] if not key_is_particle else 0
            is_strong_char = lexicon[text] >= 300_000 and legacy[text] >= 15000
            if text not in COLLOQUIAL_PARTICLES and not is_strong_char and compound_weight < 8000:
                continue
            if key in places and text not in "人市吗呢啊":
                continue
        if key[-1] in FOOD_STEMS and text in "了吃去吧好":
            continue

        word_weight = lexicon[text]
        core_weight = core[text]
        compound_weight = lexicon[key + text]
        legacy_score = math.log1p(legacy[text] / 900)
        corpus_score = math.log1p(corpus[text] / 4)

        # 长尾多字候选要求本身是合法词、或拼成完整词、或同时有较强语料与模型证据，过滤半截片段（如「有一」）。
        if not completion and len(text) > 1 and not word_weight and not compound_weight:
            if corpus[text] < 15 or legacy[text] < 5000:
                continue

        if not completion and not word_weight and corpus[text] < 10:
            continue

        known_score = min(1.8, math.log1p(core_weight / 2000) / 3.8) if core_weight else min(1.0, math.log1p(word_weight / 5000) / 5)
        score = 0.80 * corpus_score + 0.72 * legacy_score + known_score
        if len(text) == 1:
            if text in COLLOQUIAL_PARTICLES:
                score -= 0.9
            else:
                score -= 1.5
        if not word_weight and len(text) > 1:
            score -= 0.9
        ranked.append((completion, -score, text))

    ranked.sort()
    single_count = sum(1 for item in result if len(item) == 1)
    for completion, _, text in ranked:
        if completion or len(result) >= MAX_CANDIDATES:
            break
        # 限制长尾单字占比，优先留位给多字自然续写。
        if len(text) == 1 and single_count >= 1 and len(result) >= 1:
            continue
        if not is_redundant(text, result):
            result.append(text)
            if len(text) == 1:
                single_count += 1

    # 如果多字候选不足，放宽单字上限补足（但仍遵守虚词/残片过滤）。
    if len(result) < MAX_CANDIDATES:
        for completion, _, text in ranked:
            if completion or len(result) >= MAX_CANDIDATES:
                break
            if len(text) == 1 and single_count >= 2:
                continue
            if not is_redundant(text, result):
                result.append(text)
                if len(text) == 1:
                    single_count += 1

    # Keep a completion-only row for genuine compounds. A completion never displaces a continuation.
    if len(result) < MAX_CANDIDATES:
        additions = manual_completion + generated_completion + [text for done, _, text in ranked if done]
        if addition := next((text for text in additions if text not in result), None):
            result.append("+" + addition)

    return apply_structural_particle(key, result, preferred, particle_scores)


def refine_tech_predictions(table, tech_keys, tech_words, core, curated):
    """四字术语缺少续写时，用末两字的联想与词典交叉验证。"""
    for key in tech_keys:
        if len(key) != 4 or key in curated:
            continue
        options = table.get(key, [])
        if options and (len(options) != 1 or len(options[0]) != 1):
            continue
        suffix = key[-2:]
        tails = [
            text for text in table.get(suffix, [])
            if len(text) >= 2 and not is_echo(key, text)
            and (suffix + text in tech_words or suffix + text in core)
        ]
        # 跨库去重会把「测试用例」等常用术语归入核心库，至少要有一个技术库搭配佐证。
        if not any(suffix + text in tech_words for text in tails):
            tails = []
        # 单独的并列连词不提供具体的术语续写。
        if options and options[0] in {"与", "和", "及"}:
            options = []
        if tails or options:
            table[key] = (options + tails)[:MAX_CANDIDATES]
        else:
            table.pop(key, None)


def find_build_predict(explicit: Path | None) -> Path:
    if explicit is not None:
        if not explicit.is_file():
            raise FileNotFoundError(f"build_predict not found: {explicit}")
        return explicit
    if found := shutil.which("build_predict"):
        return Path(found)
    if DEFAULT_BUILD_PREDICT.is_file():
        return DEFAULT_BUILD_PREDICT
    raise FileNotFoundError(
        "build_predict binary not found; pass --build-predict or compile librime-predict"
    )


def format_native_tsv(table: dict[str, list[str]]) -> str:
    """Format table as librime-predict stdin: key<TAB>candidate<TAB>weight."""
    lines = []
    for key, options in sorted(table.items()):
        clean = [opt.removeprefix("+") for opt in options]
        total = len(clean)
        for idx, text in enumerate(clean):
            lines.append(f"{key}\t{text}\t{total - idx}")
    return "\n".join(lines) + "\n"


def write_native_db(tsv_text: str, output: Path, build_predict: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=output.parent, prefix=".predict-", suffix=".db", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        tmp_path.unlink()
        subprocess.run(
            [str(build_predict), str(tmp_path)],
            input=tsv_text.encode("utf-8"),
            check=True,
        )
        tmp_path.chmod(0o644)
        tmp_path.replace(output)
    finally:
        tmp_path.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    legacy_source = parser.add_mutually_exclusive_group()
    legacy_source.add_argument("--legacy", type=Path, default=LEGACY, help="旧版预测候选 TSV 或 TSV.GZ")
    legacy_source.add_argument("--no-legacy", action="store_true", help="仅使用语料和日常样本")
    parser.add_argument("--corpus-dir", type=Path, help="可选：额外词组频率表目录")
    parser.add_argument("--corpus", type=Path, action="append", default=[], help="可选：可重复提供额外词组频率表")
    parser.add_argument("--generated", type=Path, default=HERE / "everyday.tsv")
    parser.add_argument("--qwen35-dir", type=Path, default=DEFAULT_QWEN35_DIR, help="Qwen3.5-35B-A3B-Base 蒸馏缓存目录（含 stage1.tsv/stage2.tsv）")
    parser.add_argument("--no-qwen35", action="store_true", help="禁用 Qwen3.5 长尾条件概率")
    parser.add_argument("--particles-db", type=Path, default=DEFAULT_PARTICLES_DB, help="BPE-safe 的/地/得 条件概率缓存 SQLite")
    parser.add_argument("--no-particles", action="store_true", help="禁用选择性 的/地/得 注入")
    parser.add_argument("--output", type=Path, default=OUTPUT, help="输出路径（.db 编译为 predict.db，.tsv 输出文本表）")
    parser.add_argument("--tsv-output", type=Path, default=DEFAULT_TSV, help="顺带输出的 librime-predict 三列 TSV（便于核对）")
    parser.add_argument("--build-predict", type=Path, default=None, help="librime-predict 的 build_predict 可执行文件路径")
    args = parser.parse_args()

    chars = read_dict("base_chars")
    core = read_dict("base_core")
    ext_common = read_dict("ext_common")
    dom_tech = read_dict("domain_tech")
    dom_fin = read_dict("domain_finance")
    dom_med = read_dict("domain_medical")
    dom_food = read_dict("domain_food")
    lexicon = chars + core + ext_common + dom_tech + dom_fin + dom_med + dom_food
    places = read_dict("ext_place")
    place_keys = places.keys() | PLACE_KEYS
    proper = places.keys() | read_dict("ext_person").keys() | read_dict("ext_idiom").keys()
    manual = manual_rows(HERE / "overrides.tsv", chars)
    generated = manual_rows(args.generated, chars)
    legacy = read_legacy(None if args.no_legacy else args.legacy, chars)
    keys = legacy.keys() | manual.keys() | generated.keys()
    keys.update(word for word, weight in core.items() if weight >= 8000 and len(word) <= 4)
    keys.update(word for word, weight in ext_common.items() if weight >= 15000 and len(word) <= 4)
    keys.update(word for word, weight in dom_tech.items() if weight >= 200 and len(word) <= 4)
    keys.update(word for word, weight in dom_fin.items() if weight >= 800 and len(word) <= 4)
    keys.update(word for word, weight in dom_med.items() if weight >= 800 and len(word) <= 4)
    keys.update(word for word, weight in places.items() if weight >= 30000 and len(word) <= 4)
    tech_keys = {w for w, wt in dom_tech.items() if wt >= 150}
    qwen35 = read_qwen35(None if args.no_qwen35 else args.qwen35_dir, keys, chars, lexicon, tech_keys)
    particles = {} if args.no_particles else read_particles(args.particles_db)
    corpus_paths = args.corpus
    if args.corpus_dir:
        corpus_paths = [args.corpus_dir / name for name in CORPUS_FILES if (args.corpus_dir / name).is_file()] + corpus_paths
    if not qwen35 and not legacy and not corpus_paths and args.output.resolve() == OUTPUT:
        parser.error("need qwen35_v2 cache, legacy.tsv.gz, or --corpus to regenerate the release table")
    corpus = read_corpus(corpus_paths, keys, chars)
    default = ([], [])
    table = {}
    for key in keys:
        options = rank(key, legacy[key], corpus[key], generated.get(key, default), manual.get(key, default),
                       lexicon, core, place_keys, proper, qwen35=qwen35.get(key), particle_scores=particles.get(key))
        if options:
            table[key] = options

    refine_tech_predictions(table, tech_keys & keys, dom_tech, core, manual.keys() | generated.keys())
    tsv_text = format_native_tsv(table)
    if args.output.suffix == ".db":
        build_predict = find_build_predict(args.build_predict)
        write_native_db(tsv_text, args.output, build_predict)
        if args.tsv_output:
            args.tsv_output.parent.mkdir(parents=True, exist_ok=True)
            args.tsv_output.write_text(tsv_text, encoding="utf-8")
    else:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=args.output.parent, delete=False) as out:
            out.write(tsv_text)
        temporary = Path(out.name)
        temporary.chmod(0o644)
        temporary.replace(args.output)
    print(f"{len(table):,}/{len(keys):,} contexts, {sum(map(len, table.values())):,} candidates -> {args.output}")


if __name__ == "__main__":
    main()
