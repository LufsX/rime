"""词库公共读写、规范化、统一头部生成、跨库去重与固定排序（tools/dict/common.py）。

职责：
1. 为 16 个分库统一生成仓内自维护头部与来源说明（不沿用上游冗余注释，保留 version 日期）；
2. 读取 tools/dict/dict_fixes.tsv，补充基础单字（[char]），修正错词/异体字（[word]）与多音字错音（[pinyin]）；
3. 拼音规范化（ü -> v, lue -> lve, nue -> nve）与异常行过滤；
4. 按四层优先级（L1 base > L2 ext > L3 domain > L4 extra）执行跨库去重与字数限制；
5. 稳定固定排序：所有词库统一按 (规范化拼音, 词形 Unicode 码位) 排序，不依赖权重或追加顺序。
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
import datetime
import os
import re

DICT_TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
TOOLS_DIR = os.path.abspath(os.path.join(DICT_TOOLS_DIR, ".."))
ROOT = os.path.abspath(os.path.join(TOOLS_DIR, ".."))
DICTS_DIR = os.path.join(ROOT, "dicts")
FIXES_PATH = os.path.join(DICT_TOOLS_DIR, "dict_fixes.tsv")

# 统一结构不变量：单字仅限 base_chars（1..1），诗词名句 5..16，其余词库统一 2..16（仅兜底防异常长句，不做分库字长硬切）
# 第三方上游同步的字数过滤（防自动膨胀）由 fetch_upstream.py / fetch_sogou.py / gen_emoji.py 各自在入口把关。
PHRASE_MAX_LEN = 16

# (文件名不含 .dict.yaml, min_len, max_len, dedup_by_word)
TIER_RULES = [
    # L1 基础层
    ("base_chars",      1, 1, False),
    ("base_core",       2, PHRASE_MAX_LEN, False),
    # L2 扩展层
    ("ext_common",      2, PHRASE_MAX_LEN, False),
    ("ext_idiom",       2, PHRASE_MAX_LEN, False),
    ("ext_poem",        5, PHRASE_MAX_LEN, False),
    ("ext_place",       2, PHRASE_MAX_LEN, False),
    ("ext_person",      2, PHRASE_MAX_LEN, False),
    # L3 专业领域层
    ("domain_tech",     2, PHRASE_MAX_LEN, False),
    ("domain_finance",  2, PHRASE_MAX_LEN, False),
    ("domain_medical",  2, PHRASE_MAX_LEN, False),
    ("domain_food",     2, PHRASE_MAX_LEN, False),
    ("domain_animal",   2, PHRASE_MAX_LEN, False),
    # L4 流行 / 兴趣 / 补全层
    ("extra_net",       2, PHRASE_MAX_LEN, False),
    ("extra_acg",       2, PHRASE_MAX_LEN, False),
    ("extra_minecraft", 2, PHRASE_MAX_LEN, False),
    ("extra_emoji",     2, PHRASE_MAX_LEN, True),
]

# 各分库独立自维护头部说明：(分层标题, 词库范围, 来源与处理方式)
DICT_META: dict[str, tuple[str, str, str]] = {
    "base_chars": (
        "L1 基础层：通用规范汉字单字表",
        "全仓唯一单字源（1 字），覆盖《通用规范汉字表》及补充常用字与多音读音",
        "基础字表与初始字频参考 iDvel/rime-ice（8105），经本仓库 tools/dict/dict_fixes.tsv 补字纠音与 tools/freq/polyphone_weights.tsv 多音分权",
    ),
    "base_core": (
        "L1 基础层：现代汉语核心常用词",
        "现代汉语高频基础短词与核心词干（2–16 字）",
        "本仓库语料沉淀、缺词挖掘与提级归位整理，经本仓库三语境 LLM 标频（tools/freq/calibrate.py）与人工校订",
    ),
    "ext_common": (
        "L2 扩展层：现代汉语通用补充词",
        "通用书面语、日常扩展词与基础学科常用词（2–16 字）",
        "本仓库语料沉淀、缺词挖掘与提级归位整理，经本仓库三语境 LLM 标频与去重清洗",
    ),
    "ext_idiom": (
        "L2 扩展层：成语、俗语与惯用语",
        "常见成语、俗语、歇后语与固定短语（2–16 字）",
        "初始词目整理自 THUOCL（清华开放中文词库·成语），经本仓库拆词清洗、缺词补充、引擎实测长词回收与三语境 LLM 重标频",
    ),
    "ext_poem": (
        "L2 扩展层：精选古诗词名句",
        "常见五言、七言等古诗词名句（5–16 字）",
        "初始词目整理自 THUOCL（清华开放中文词库·诗词），经本仓库精选去重与三语境 LLM 重标频",
    ),
    "ext_place": (
        "L2 扩展层：地名与常见机构",
        "行政区划、地标、高校与常见机构名（2–16 字）",
        "初始词目整理自 THUOCL（清华开放中文词库·地名），经本仓库长词拆解、提级归位、实测回收与三语境 LLM 重标频",
    ),
    "ext_person": (
        "L2 扩展层：历史与常见人名",
        "历史人物、文学角色与常见公众人物名（2–16 字）",
        "初始词目整理自 THUOCL（清华开放中文词库·历史名人），经本仓库去重清洗、提级归位与三语境 LLM 重标频",
    ),
    "domain_tech": (
        "L3 专业领域：IT / CS / AI 与计算机工程术语",
        "软件工程、网络系统、人工智能与计算科学术语（2–16 字）",
        "合并整理自 THUOCL（IT 词库）与本仓库自建 CS/AI 术语表，经去重纠音、实测长词回收与三语境 LLM 标频",
    ),
    "domain_finance": (
        "L3 专业领域：财经与金融术语",
        "会计、证券、宏观经济与商法常用术语（2–16 字）",
        "初始词目整理自 THUOCL（清华开放中文词库·财经），经本仓库清洗补词与三语境 LLM 重标频",
    ),
    "domain_medical": (
        "L3 专业领域：医学、临床与药学术语",
        "疾病症状、临床检验、药物与解剖术语（2–16 字）",
        "初始词目整理自 THUOCL（清华开放中文词库·医学），经本仓库清洗、实测长词回收与三语境 LLM 重标频",
    ),
    "domain_food": (
        "L3 专业领域：饮食、菜品与食材",
        "常见菜肴、地方小吃、食材与饮品名（2–16 字）",
        "初始词目整理自 THUOCL（清华开放中文词库·饮食），经本仓库清洗、实测长词回收与三语境 LLM 重标频",
    ),
    "domain_animal": (
        "L3 专业领域：动物与生物物种名",
        "常见动物、水产与生物分类名称（2–16 字）",
        "初始词目整理自 THUOCL（清华开放中文词库·动物），经本仓库清洗与三语境 LLM 重标频",
    ),
    "extra_net": (
        "L4 流行/兴趣：网络热词与流行语",
        "网络新词、口语热梗与流行表达（本地同步 ≤5 字）",
        "本地增量同步自搜狗细胞词库「网络流行新词」（id=4），经本仓库噪声净化、提级分流与三语境 LLM 标频",
    ),
    "extra_acg": (
        "L4 流行/兴趣：ACG 与二次元词条",
        "动画、漫画、游戏与东方 Project 相关词条（本地同步 ≤4/5 字）",
        "本地增量同步自萌娘百科词库（outloudvi/mw2fcitx）与搜狗「东方 Project」（id=50826），经本仓库去重清洗与三语境 LLM 标频",
    ),
    "extra_minecraft": (
        "L4 流行/兴趣：Minecraft 词条",
        "Minecraft 物品、生物、方块与机制译名（本地同步 ≤6 字）",
        "本地增量同步自搜狗细胞词库「Minecraft」（id=124017），经本仓库去重清洗与三语境 LLM 标频",
    ),
    "extra_emoji": (
        "L4 流行/兴趣：Emoji 触发补全短词",
        "主库未覆盖的 Emoji 触发兜底短词（2–5 字，权重上限 2,000）",
        "由 opencc/emoji_word.txt（基础表源自 iDvel/rime-ice）经 tools/dict/gen_emoji.py 本地生成，按词形跨库去重并经三语境 LLM 标频",
    ),
}

_VERSION_RE = re.compile(r'^version:\s*["\']?([^"\'\r\n]+?)["\']?\s*$')


def extract_version(header: Iterable[str]) -> str:
    """从已有词典头部提取 version 字段；缺失时回退到当天日期。"""
    for line in header:
        m = _VERSION_RE.match(line.strip())
        if m:
            return m.group(1).strip()
    return datetime.date.today().isoformat()


def build_dict_header(stem: str, version: str | None = None) -> list[str]:
    """为分库生成统一的 LufsX/rime 独立头部注释与 YAML 元信息（不沿用上游注释）。"""
    ver = version or datetime.date.today().isoformat()
    meta = DICT_META.get(stem)
    lines = [
        "# Rime dictionary",
        "# encoding: utf-8",
        "#",
    ]
    if meta is not None:
        title, scope, source = meta
        lines.extend([
            f"# LufsX/rime 词库 — {title}",
            f"# 范围：{scope}",
            f"# 来源：{source}",
            "# 规范：拼音统一 ü→v、lue/nue→lve/nve；按 (拼音, 词形) 固定排序",
        ])
    else:
        lines.append(f"# LufsX/rime 词库 — {stem}")
    lines.extend([
        "",
        "---",
        f"name: {stem}",
        f'version: "{ver}"',
        "sort: by_weight",
        "...",
    ])
    return lines


def norm_pinyin(py: str) -> str:
    return " ".join(
        s.replace("ü", "v").replace("lue", "lve").replace("nue", "nve")
        for s in py.strip().split()
    )


def entry_sort_key(entry: tuple[str, str, int | None]) -> tuple[str, str]:
    """词库条目的固定排序键：(规范化拼音, 词形 Unicode 码位)。

    同库按 (词形, 拼音) 去重后构成严格全序，完全不依赖权重、上游顺序或追加顺序。
    因拼音音节仅含小写 ASCII 字母（>= 0x61）且空格为 0x20，字符串序与按音节逐段比较等价。
    """
    w, py, _ = entry
    return (py, w)


def sort_dict_entries(
    entries: Iterable[tuple[str, str, int | None]],
) -> list[tuple[str, str, int | None]]:
    """规范化拼音、按 (词形, 拼音) 去重（保留较大权重）并执行固定排序。"""
    deduped: dict[tuple[str, str], int | None] = {}
    for w, py, wt in entries:
        w = w.strip()
        py = norm_pinyin(py)
        if not w or not py:
            continue
        key = (w, py)
        if key in deduped:
            old_wt = deduped[key]
            if wt is not None and (old_wt is None or wt > old_wt):
                deduped[key] = wt
        else:
            deduped[key] = wt
    result = [(w, py, wt) for (w, py), wt in deduped.items()]
    result.sort(key=entry_sort_key)
    return result


def write_dict(
    path: str,
    header: list[str],
    entries: Iterable[tuple[str, str, int | None]],
    *,
    sort: bool = True,
) -> list[tuple[str, str, int | None]]:
    """按统一格式（LF 换行、头部后保留一个空行）写回 Rime 词典。"""
    out_entries = sort_dict_entries(entries) if sort else list(entries)
    out_header = [line.rstrip("\r\n") for line in header]
    while out_header and out_header[-1] == "":
        out_header.pop()
    out_header.append("")

    body_lines = [
        f"{w}\t{py}\t{wt}" if wt is not None else f"{w}\t{py}"
        for w, py, wt in out_entries
    ]
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(out_header + body_lines) + "\n")
    return out_entries


def sort_dict_file(path: str) -> int:
    """对单个词典文件执行去重与固定排序，返回条目数。"""
    header, entries = read_dict(path)
    out_entries = write_dict(path, header, entries, sort=True)
    return len(out_entries)


def load_dict_drops(path: str = FIXES_PATH) -> set[str]:
    """读取 tools/dict/dict_fixes.tsv 中的 [drop] 段，返回需永久剔除的半截/粘连伪词集合。"""
    drops: set[str] = set()
    if not os.path.exists(path):
        return drops
    in_drop = False
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            if s.startswith("[") and s.endswith("]"):
                in_drop = (s == "[drop]")
                continue
            if in_drop:
                w = s.split("\t", 1)[0].strip()
                if w:
                    drops.add(w)
    return drops


def load_dict_fixes(
    path: str = FIXES_PATH,
) -> tuple[dict[str, tuple[str, str | None]], dict[tuple[str, str], str], dict[tuple[str, str], int]]:
    """读取 tools/dict/dict_fixes.tsv，返回错词修正、错音修正和单字补充。"""
    word_fixes: dict[str, tuple[str, str | None]] = {}
    pinyin_fixes: dict[tuple[str, str], str] = {}
    char_additions: dict[tuple[str, str], int] = {}
    if not os.path.exists(path):
        return word_fixes, pinyin_fixes, char_additions

    section = "pinyin"
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            if s in {"[word]", "[pinyin]", "[char]", "[drop]"}:
                section = s[1:-1]
                continue
            parts = s.split("\t")
            if section == "word" and len(parts) >= 2:
                old_w, new_w = parts[0].strip(), parts[1].strip()
                opt_py = norm_pinyin(parts[2]) if len(parts) >= 3 and parts[2].strip() else None
                if old_w and new_w:
                    word_fixes[old_w] = (new_w, opt_py)
            elif section == "pinyin" and len(parts) >= 3:
                w, wrong, fixed = parts[0].strip(), norm_pinyin(parts[1]), norm_pinyin(parts[2])
                if w and wrong and fixed and len(fixed.split()) == len(w):
                    pinyin_fixes[(w, wrong)] = fixed
            elif section == "char" and len(parts) >= 3:
                w, py, weight = parts[0].strip(), norm_pinyin(parts[1]), parts[2].strip()
                if len(w) == 1 and py.isascii() and py.isalpha() and py.islower() and weight.isdecimal():
                    char_additions[(w, py)] = int(weight)
    return word_fixes, pinyin_fixes, char_additions


def read_dict(path: str):
    header: list[str] = []
    entries: list[tuple[str, str, int | None]] = []
    in_body = False
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            raw = line.rstrip("\r\n")
            if not in_body:
                header.append(raw)
                if raw == "...":
                    in_body = True
                continue
            if not raw or raw.startswith("#"):
                continue
            parts = raw.split("\t")
            if len(parts) < 2:
                continue
            w = parts[0].strip()
            py = norm_pinyin(parts[1])
            wt = int(parts[2].strip()) if len(parts) >= 3 and parts[2].strip().isdigit() else None
            if w and py:
                entries.append((w, py, wt))
    return header, entries


def process_all(
    dicts_dir: str = DICTS_DIR,
    weight_for: Callable[[str, str, str, int | None], int | None] | None = None,
) -> None:
    word_fixes, pinyin_fixes, char_additions = load_dict_fixes()
    word_drops = load_dict_drops()
    print(
        f"[Dict] Loaded {len(word_fixes)} word fixes + {len(pinyin_fixes)} pinyin fixes "
        f"+ {len(char_additions)} character readings + {len(word_drops)} drops "
        f"from {os.path.basename(FIXES_PATH)}"
    )

    known_names = {r[0] for r in TIER_RULES}
    extra_files = []
    for fn in sorted(os.listdir(dicts_dir)):
        if fn.endswith(".dict.yaml"):
            stem = fn[: -len(".dict.yaml")]
            if stem not in known_names:
                extra_files.append((stem, 2, PHRASE_MAX_LEN, False))

    rules = list(TIER_RULES) + extra_files
    seen_wp: set[tuple[str, str]] = set()
    seen_w: set[str] = set()
    total_kept = 0
    total_fixed_w = 0
    total_fixed_py = 0
    total_dropped_len = 0
    total_dropped_dup = 0

    for stem, min_len, max_len, dedup_by_word in rules:
        path = os.path.join(dicts_dir, f"{stem}.dict.yaml")
        if not os.path.exists(path):
            continue

        header, entries = read_dict(path)
        kept: list[tuple[str, str, int | None]] = []
        local_idx: dict[tuple[str, str], int] = {}
        fixed_w_here = 0
        fixed_py_here = 0
        drop_len = 0
        drop_dup = 0

        for w, py, wt in entries:
            if w in word_drops:
                drop_len += 1
                continue
            if w in word_fixes:
                new_w, opt_py = word_fixes[w]
                if new_w != w:
                    w = new_w
                    fixed_w_here += 1
                if opt_py and opt_py != py:
                    py = opt_py
                    fixed_py_here += 1

            if not (min_len <= len(w) <= max_len):
                drop_len += 1
                continue
            if len(py.split()) != len(w):
                drop_len += 1
                continue

            new_py = pinyin_fixes.get((w, py))
            if new_py and new_py != py:
                py = new_py
                fixed_py_here += 1

            if dedup_by_word and w in seen_w:
                drop_dup += 1
                continue
            if (w, py) in seen_wp:
                drop_dup += 1
                continue

            if (w, py) in local_idx:
                idx = local_idx[(w, py)]
                old_wt = kept[idx][2]
                if wt is not None and (old_wt is None or wt > old_wt):
                    kept[idx] = (w, py, wt)
                drop_dup += 1
                continue

            local_idx[(w, py)] = len(kept)
            kept.append((w, py, wt))

        if stem == "base_chars":
            # 补充缺失单字读音，或拉起上游字频严重失真的口语单字（如 俩 lia=198）。
            for (w, py), weight in char_additions.items():
                if (w, py) not in local_idx:
                    local_idx[(w, py)] = len(kept)
                    kept.append((w, py, weight))
                else:
                    idx = local_idx[(w, py)]
                    old_wt = kept[idx][2]
                    if old_wt is None or weight > old_wt:
                        kept[idx] = (w, py, weight)

        if weight_for is not None:
            kept = [(w, py, weight_for(stem, w, py, wt)) for w, py, wt in kept]

        for w, py, _ in kept:
            seen_wp.add((w, py))
            seen_w.add(w)

        kept.sort(key=entry_sort_key)
        canonical_header = build_dict_header(stem, extract_version(header)) if stem in DICT_META else header
        write_dict(path, canonical_header, kept, sort=False)

        total_kept += len(kept)
        total_fixed_w += fixed_w_here
        total_fixed_py += fixed_py_here
        total_dropped_len += drop_len
        total_dropped_dup += drop_dup
        print(
            f"[Dict] {stem:18s}: kept={len(kept):6d}  fixed_w={fixed_w_here:3d}  "
            f"fixed_py={fixed_py_here:4d}  drop_len={drop_len:5d}  drop_dup={drop_dup:5d}"
        )

    print(
        f"[Dict] All completed: total={total_kept:,}  fixed_w={total_fixed_w}  "
        f"fixed_py={total_fixed_py}  drop_len={total_dropped_len}  drop_dup={total_dropped_dup}"
    )


if __name__ == "__main__":
    process_all()
