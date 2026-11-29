#!/usr/bin/env python3
"""自动挖掘并补全词库缺失常用词与长词词根（如「澳洲包邮」缺「包邮」、「跨次元」缺「次元」）。

三阶段管线：
1. 多源候选挖掘（extract）：
   - Qwen3.8 单 BPE token 中文词表（2–4 字）
   - 现有词库 3–6 字复合词的前/后 2–3 字词根（经参考词库交叉验证或 ≥3 母词复用）
   - rime-ice / rime-frost 双高交叉 2 字词与 tools/predict/everyday.tsv 缺失词
2. 大模型成词质检与四层分库归类（classify）：
   - 并发调用本地 Qwen3.8-27B，剔除语法拼接短语与腰斩残片，只保留真正独立自然的词汇并归入目标分库
3. 注音校验与同源三语境标频（apply）：
   - pypinyin 注音 + 多音字上下文消歧 + base_chars 合法读音校验
   - 写入对应分库后直接调用 tools/freq/calibrate.py patch 完成三语境无偏标定与 weights.json.gz 同步
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import concurrent.futures as cf
import json
from pathlib import Path
import queue
import re
import sqlite3
import subprocess
import sys
import time
import urllib.request

from pypinyin import Style, pinyin

DICT_DIR = Path(__file__).resolve().parent
TOOLS = DICT_DIR.parent
ROOT = TOOLS.parent
for _p in (str(DICT_DIR), str(TOOLS / "freq")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import common as util
import scorer as fs

CACHE_DIR = TOOLS / ".cache" / "frequency"
CACHE_DIR.mkdir(parents=True, exist_ok=True)
BPE_CACHE = CACHE_DIR / "qwen_single_tokens.json"
AUDIT_DB = CACHE_DIR / "missing_words_audit.sqlite3"

HAN_RE = re.compile(r"^[\u3400-\u9fff]+$")
# 严格排除首尾粘连虚字/代词（这类组合属于句法搭配而非词典独立词）
GLUE_EDGE = set(
    "的了之于而以与和在是有为被把将从向由其该某此各每诸吗呢吧呀啊哦嘛着过得地个们也都很就才又还却只"
    "我你他她它这那谁哪么"
)
VALID_TIERS = {
    "base_core",
    "ext_common",
    "ext_idiom",
    "ext_place",
    "ext_person",
    "domain_tech",
    "domain_finance",
    "domain_medical",
    "domain_food",
    "domain_animal",
    "extra_net",
    "extra_acg",
    "extra_minecraft",
}
NON_PROPER_TIERS = (
    "base_core", "ext_common", "ext_idiom", "domain_tech",
    "domain_finance", "domain_medical", "domain_food", "domain_animal",
    "extra_net", "extra_acg", "extra_minecraft", "extra_emoji",
)

CLASSIFY_PROMPT = """你在为中文拼音输入法审查「2~4 字候选词」，判断每个候选是不是独立、完整、自然、常用的中文词，并**严格按领域边界**分配唯一目标分库。

必须剔除（输出 REJECT）：
1. 语法拼接/主谓/动宾短语或口语切片（如：我会、说我、你回、笑到、情况下、一定要、一部分、一个月、不需要、没想到）。
2. 腰斩残片、半截词头/词尾/成语半截（如：越来、女朋、脉瘤、波器、头鹰、进党、太上、精益、长方、万圣、蝠侠、同花）。
3. 纯时间/编号/无意义双字碎片或低俗情趣词（如：日至、年版、等多、跳蛋、房产网、路局）。
4. 繁体重复词或冷僻人名/日文姓氏片段（如：瞭解、蒐集、穿著、立花、天野）。

【严格分库规则——宁可归入 base_core / ext_common，绝不把无关学科硬塞进专业分库】：
- base_core：高频现代汉语日常通用词、职场/生活/教育/社会/法律/基础科普常用词（如：包邮、食材、私信、三观、长按、弹窗、入行、对标、具象、一线城市、丁克、增肌、国风、劳动仲裁、诈骗罪、摩擦力、锂离子、护盾、燃气灶）。
- ext_common：中低频通用词、书面/文言/历史/哲学/艺术/音乐/武术/物理/化学/数学/机械/土木/建筑/电力/汽车/军事/植物/法务等**不属于下列六个特定专业库**的一切词汇（如：傅里叶、丙烯、质谱、复调、形意、螺杆、球阀、碳钢、基坑、涡轮增压、施工方案、霰弹、云杉、红杉、月桂、门客、处刑、掩体、护罩、底妆、油皮、多肉、斋月）。
- ext_idiom：严格限固定成语/俗语/惯用语（如：眼前一亮、迎难而上、拉开序幕、不忘初心；非成语普通四字词归 base_core/ext_common）。
- ext_place：明确的地名/政区/地理名称（如：西京、川藏、藏南、沙县）。
- ext_person：明确的历史人物/知名人名。
- domain_tech：严格限计算机科学、AI/机器学习、算法数据结构、编程语言、互联网、软件工程、网络通信、数码硬件、消费电子与运维术语（如：算子、运行时、单链表、分类器、贝叶斯、似然、内联、单例、标准库、云服务器、云盘、万兆、转码、快充、掉帧、预发、埋点、谓词）。【禁入】：物理/化学/纯数学/音乐/武术/医疗/机械/土木/建筑施工/电力强电/汽车制造/武器装备/化工。
- domain_finance：严格限金融、证券、银行、会计、税务、保险、宏观经济、财报与商业投资（如：车贷、总资产、降准、资产负债、融资融券、配资、分录、实缴、重疾险、房产税、通缩、庞氏、折现、存贷）。【禁入】：刑法诉讼/公安/建筑设备/能源机械/军事。
- domain_medical：严格限临床医学、疾病症状、解剖生理、检验影像、药理中药与诊疗护理（如：脑梗、牙周、月经不调、甲流、种植牙、根管、弱视、斜视、彩超、多囊、磁共振、供血、降糖、狼疮、荨麻）。【禁入】：化工原料/环保污水/化妆品/宗教/情趣用品。
- domain_food：严格限食材、菜肴、饮品、调味料、零食、烹饪做法与餐饮品类（如：糖醋、鸡排、剁椒、蛤蜊、桂圆、腰果、腐乳、蚝油、香锅、蟹黄、味噌、生煎、烧卖、干煸）。【禁入】：厨电、化妆品、多肉植物。
- domain_animal：严格限真实动物物种、动物分类学与动物行为（如：斗鱼、比格、海葵、边牧、德牧、鬣狗、守宫、伯劳、树蛙、巨蜥、狐猴、鳞翅目）。【禁入】：植物（云杉/红杉/月桂/红树）、神话龙类、猫砂/猪场、汽车品牌（捷豹）。
- extra_net：严格限互联网社区流行语、网络热词/梗词、社交平台黑话（如：屌丝、饭圈、拉黑、踩雷、踩坑、谢邀、搬砖、三连、题主、答主、下头、躺赢、吊打、吃土、爆雷、破防）。普通现代词归 base_core/ext_common。
- extra_acg：严格限二次元/动漫/游戏/轻小说/网文/模玩核心专词（如：次元、国漫、筑基、元婴、师尊、宗门、快穿、箱庭、攻速、血条、连招、后摇、霸体、御魂、扎古、蒂法、画手、专武、野区）。【禁入】：常规历史/古装/日常词（宫斗/门客/处刑/弑君/大佐/亡者/杀生）。
- extra_minecraft：严格限 Minecraft 专属生物、方块、物品与机制（如：刷怪、刷怪蛋、怪物蛋、末影）。【禁入】：通用词（掩体/护盾/护罩）。

严格按行输出，每行仅两列用真实制表符分隔：词语	分库名或REJECT（不要输出字面量 <TAB>，禁止解释、序号或多余文字）。"""

POLYPHONE_PROMPT = """你在为中文拼音输入法核对含多音字的词条读音（无声调标准普通话全拼，ü 写为 v，lve/nve 规范化，音节空格分隔）。
每行输入格式为：`词语<TAB>候选拼音<TAB>多音字可选读音`。
请逐行输出该词在现代汉语中最常用、最标准的读音，严格按格式：`词语<TAB>正确拼音`，禁止输出任何解释或多余内容。"""

STANDALONE_PROMPT = """你在做中文输入法词库入库前的最后一道严格复核。
每行输入格式为：`词语` 或 `词语<TAB>母词示例`。
请严格判断该词是否能**脱离母词独立成词、被用户单独打出**（输出 `1`），还是只是更长词/专名/成语中被腰斩的半截前缀或后缀碎片（输出 `0`）：
- 输出 `0`（必须剔除）：
  - 词尾/词头截断碎片：进党（民进党）、脉瘤（动脉瘤）、波器（滤波器/示波器）、头鹰（猫头鹰）、酸钾（碳酸钾/高锰酸钾）、菌素（青霉素/抗菌素）、性肾病（慢性肾病）、式编程（函数式编程）、毛猫（短毛猫）、鸡尾（鸡尾酒）、角形（三角形）、鱼科、蛾科、家军、气娘、花娘；
  - 残缺成语/固定搭配半截：自相（自相矛盾）、满贯（大满贯）、杳无（杳无音信）、膏肓（病入膏肓）、二叉（二叉树）、卧虎（卧虎藏龙）；
  - 残缺外语/日文词片段或低价值机械组合：自社、荷物、株式、房网、招标网、金服。
- 输出 `1`（保留入库）：
  - 真正能单独使用和输入的完整中文词、常用简称或独立术语：包邮、食材、私信、三观、次元、下头、题主、答主、刷怪蛋、横条、竖条、对标、具象、跑调、书单、主图、归因、驯化、甄选、冷凝、选角、拉黑、吊打、爆雷、手残、斜视、弱视、隆鼻、供血、多囊、碳水、腐乳、干煸、蚝油、鸡排、香锅、蟹黄、椰汁、味噌、云服务器、制动器、实缴、配资、分录、鬣狗、守宫、德牧、国漫、御魂、似然、谓词、算子、运行时、护盾、末影。
严格按行输出：`词语<TAB>1` 或 `词语<TAB>0`，禁止输出任何解释。"""


def load_lexicon_state() -> tuple[dict[str, set[str]], set[str], dict[str, set[str]]]:
    char_pys: dict[str, set[str]] = defaultdict(set)
    words: set[str] = set()
    by_tier: dict[str, set[str]] = defaultdict(set)
    for p in sorted((ROOT / "dicts").glob("*.dict.yaml")):
        stem = p.name.removesuffix(".dict.yaml")
        for w, py, _ in util.read_dict(str(p))[1]:
            if stem == "base_chars":
                char_pys[w].add(py)
            else:
                words.add(w)
                by_tier[stem].add(w)
    return char_pys, words, by_tier


def load_qwen_single_tokens(char_set: set[str]) -> set[str]:
    if BPE_CACHE.is_file():
        return set(json.loads(BPE_CACHE.read_text(encoding="utf-8")))
    endpoints, api_key = fs.model_settings()
    base, model = endpoints[0]
    root = base.removesuffix("/v1")

    max_tid = 152_000
    for probe_id in (248_000, 152_000, 151_600):
        try:
            r = fs.post(root + "/detokenize", api_key, {"model": model, "tokens": [probe_id]}, retries=1)
            if r.get("prompt") is not None:
                max_tid = max(max_tid, probe_id + 1_000)
                break
        except Exception:
            pass

    sep_id = fs.post(
        root + "/tokenize", api_key,
        {"model": model, "prompt": "\n", "add_special_tokens": False}, retries=2,
    )["tokens"][0]

    def scan_chunk(start_id: int) -> list[str]:
        end_id = min(start_id + 256, max_tid)
        inter = []
        for idx, tid in enumerate(range(start_id, end_id)):
            if idx:
                inter.append(sep_id)
            inter.append(tid)
        try:
            txt = fs.post(root + "/detokenize", api_key, {"model": model, "tokens": inter}, retries=2)["prompt"]
        except Exception:
            return []
        out = []
        for s in txt.split("\n"):
            if 2 <= len(s) <= 4 and HAN_RE.fullmatch(s) and all(c in char_set for c in s):
                out.append(s)
        return out

    tokens: set[str] = set()
    with cf.ThreadPoolExecutor(max_workers=16) as pool:
        for res in pool.map(scan_chunk, range(0, max_tid, 256)):
            tokens.update(res)
    BPE_CACHE.write_text(json.dumps(sorted(tokens), ensure_ascii=False), encoding="utf-8")
    print(f"[mine] cached {len(tokens):,} Qwen single-token 2-4 char Han words -> {BPE_CACHE.name}", flush=True)
    return tokens


def extract_candidates(
    char_pys: dict[str, set[str]],
    existing_words: set[str],
    by_tier: dict[str, set[str]],
) -> dict[str, str]:
    """从三大互补源挖掘缺失候选词，返回 {word: provenance_tag}。"""
    char_set = set(char_pys)

    def ok_word(w: str) -> bool:
        return (
            2 <= len(w) <= 4
            and w not in existing_words
            and bool(HAN_RE.fullmatch(w))
            and all(c in char_set for c in w)
            and w[0] not in GLUE_EDGE
            and w[-1] not in GLUE_EDGE
        )

    # 参考词表：rime-ice & rime-frost（本地缓存存在时自动利用）
    ice: dict[str, int] = {}
    ice_path = CACHE_DIR / "rime-ice-base.dict.yaml"
    if ice_path.is_file():
        for w, _, wt in util.read_dict(str(ice_path))[1]:
            if 2 <= len(w) <= 4 and HAN_RE.fullmatch(w):
                ice[w] = max(ice.get(w, 0), wt or 0)

    frost: dict[str, int] = {}
    frost_dir = TOOLS / ".cache" / "predict" / "rime-frost"
    for fn in ("2字词频表.txt", "知频.txt"):
        p = frost_dir / fn
        if p.is_file():
            for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
                parts = line.strip().split()
                if len(parts) >= 2 and 2 <= len(parts[0]) <= 4 and HAN_RE.fullmatch(parts[0]):
                    try:
                        c = int(parts[1])
                    except ValueError:
                        continue
                    frost[parts[0]] = max(frost.get(parts[0], 0), c)

    candidates: dict[str, set[str]] = defaultdict(set)

    # 源 1：Qwen3.8 单 BPE token 中文词（全部 2 字 + 高频确认的 3-4 字）
    bpe_tokens = load_qwen_single_tokens(char_set)
    for w in bpe_tokens:
        if not ok_word(w):
            continue
        if len(w) == 2 or ice.get(w, 0) >= 500 or frost.get(w, 0) >= 500:
            candidates[w].add("qwen_bpe")

    # 源 2：现有词库 3–6 字长词的前/后 2–3 字词根（如 澳洲包邮 -> 包邮、跨次元 -> 次元、豹猫刷怪蛋 -> 刷怪蛋）
    sub_parents: dict[str, int] = Counter()
    for stem in NON_PROPER_TIERS:
        for w in by_tier.get(stem, ()):
            if not (3 <= len(w) <= 6) or not HAN_RE.fullmatch(w):
                continue
            subs = set()
            if len(w) >= 4:
                subs.add(w[:2])
                subs.add(w[-2:])
                if len(w) >= 5:
                    subs.add(w[:3])
                    subs.add(w[-3:])
            else:
                subs.add(w[:2])
                subs.add(w[1:])
            for s in subs:
                if ok_word(s):
                    sub_parents[s] += 1

    for s, pcnt in sub_parents.items():
        if (
            (s in bpe_tokens)
            or (ice.get(s, 0) >= 500 and frost.get(s, 0) >= 300)
            or (frost.get(s, 0) >= 1_500)
            or (pcnt >= 4 and (len(s) == 3 or frost.get(s, 0) >= 100 or ice.get(s, 0) >= 100))
            or (pcnt >= 8)
        ):
            candidates[s].add(f"subroot(p={pcnt})")

    # 源 3：rime-ice + rime-frost 双高 2 字词 & everyday.tsv / overrides.tsv 缺失词
    for w, iwt in ice.items():
        if len(w) == 2 and iwt >= 1_000 and frost.get(w, 0) >= 1_000 and ok_word(w):
            candidates[w].add("ice+frost")
    for w, fcnt in frost.items():
        if len(w) == 2 and fcnt >= 3_500 and ok_word(w):
            candidates[w].add("frost_hi")
    for p in (TOOLS / "predict" / "everyday.tsv", TOOLS / "predict" / "overrides.tsv"):
        if p.is_file():
            for line in p.read_text(encoding="utf-8").splitlines():
                if not line or line.startswith("#"):
                    continue
                for tok in line.split("\t"):
                    tok = tok.strip()
                    if ok_word(tok):
                        candidates[tok].add("everyday")

    return {w: ",".join(sorted(tags)) for w, tags in sorted(candidates.items())}


def init_audit_db(con: sqlite3.Connection) -> None:
    con.executescript(
        """
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS verdicts (
            word TEXT PRIMARY KEY,
            tier TEXT NOT NULL,
            source TEXT NOT NULL
        ) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS standalone (
            word TEXT PRIMARY KEY,
            keep INTEGER NOT NULL
        ) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS pinyins (
            word TEXT PRIMARY KEY,
            pinyin TEXT NOT NULL
        ) WITHOUT ROWID;
        """
    )
    con.commit()


def call_chat(endpoint: tuple[str, str], api_key: str, system_or_prompt: str, user_text: str, max_tokens: int = 1200) -> str:
    base, model = endpoint
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_or_prompt},
            {"role": "user", "content": user_text},
        ],
        "chat_template_kwargs": {"enable_thinking": False},
        "temperature": 0,
        "max_tokens": max_tokens,
    }
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    data = json.dumps(body, ensure_ascii=False).encode()
    for attempt in range(6):
        req = urllib.request.Request(base + "/chat/completions", data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                return json.load(resp)["choices"][0]["message"]["content"]
        except Exception:
            if attempt == 5:
                raise
            time.sleep(min(10.0, 1.0 * 2**attempt))
    raise AssertionError("unreachable")


def classify_candidates(
    candidates: dict[str, str],
    con: sqlite3.Connection,
    workers: int = 8,
    batch_size: int = 25,
) -> dict[str, str]:
    done = dict(con.execute("SELECT word, tier FROM verdicts"))
    endpoints, api_key = fs.model_settings()

    for attempt_pass in range(2):
        todo = [w for w in sorted(candidates) if w not in done]
        if attempt_pass == 0:
            print(f"[classify] total={len(candidates):,} cached={len(candidates) - len(todo):,} todo={len(todo):,}", flush=True)
        elif not todo:
            break
        else:
            print(f"[classify] retry pass {attempt_pass + 1}: todo={len(todo):,}", flush=True)
        if not todo:
            break

        avail: queue.Queue[tuple[str, str]] = queue.Queue()
        for ep in endpoints:
            for _ in range(workers):
                avail.put(ep)

        cur_bs = batch_size if attempt_pass == 0 else max(10, batch_size // 2)
        batches = [todo[i : i + cur_bs] for i in range(0, len(todo), cur_bs)]

        def run_batch(batch: list[str]) -> list[tuple[str, str, str]]:
            ep = avail.get()
            try:
                content = call_chat(ep, api_key, CLASSIFY_PROMPT, "\n".join(batch), max_tokens=1500)
                bset = set(batch)
                parsed: dict[str, str] = {}
                for line in content.splitlines():
                    s = line.replace("<TAB>", "\t").strip()
                    if not s:
                        continue
                    parts = s.split("\t") if "\t" in s else s.split()
                    if len(parts) >= 2 and parts[0] in bset:
                        tier = parts[-1].strip()
                        if tier == "REJECT" or tier in VALID_TIERS:
                            parsed[parts[0]] = tier
                return [(w, parsed[w], candidates[w]) for w in batch if w in parsed]
            finally:
                avail.put(ep)

        t0 = time.time()
        finished = 0
        with cf.ThreadPoolExecutor(max_workers=workers * len(endpoints)) as pool:
            for rows in pool.map(run_batch, batches):
                if rows:
                    con.executemany("INSERT OR REPLACE INTO verdicts VALUES (?, ?, ?)", rows)
                    con.commit()
                    for w, tier, _ in rows:
                        done[w] = tier
                finished += len(rows)
                if finished % 400 < cur_bs or finished >= len(todo):
                    dt = max(time.time() - t0, 0.1)
                    print(f"  [classify] {finished:,}/{len(todo):,} ({finished / dt:.0f} w/s)", flush=True)

    return {w: done[w] for w in candidates if w in done}


def verify_standalone(
    accepted: dict[str, str],
    existing_words: set[str],
    con: sqlite3.Connection,
    workers: int = 8,
    batch_size: int = 25,
) -> dict[str, str]:
    done = {w: bool(k) for w, k in con.execute("SELECT word, keep FROM standalone")}
    endpoints, api_key = fs.model_settings()

    for attempt_pass in range(2):
        todo = [w for w in sorted(accepted) if w not in done]
        if attempt_pass == 0:
            print(f"[standalone] accepted={len(accepted):,} cached={len(accepted) - len(todo):,} todo={len(todo):,}", flush=True)
        elif not todo:
            break
        else:
            print(f"[standalone] retry pass {attempt_pass + 1}: todo={len(todo):,}", flush=True)
        if not todo:
            break

        # Build parent word examples for each todo word so the LLM immediately spots chopped fragments
        todo_set = set(todo)
        parents: dict[str, list[str]] = defaultdict(list)
        for ew in existing_words:
            elen = len(ew)
            if not (3 <= elen <= 6):
                continue
            for n in (2, 3):
                if elen > n:
                    for sub in (ew[:n], ew[-n:]):
                        if sub in todo_set and len(parents[sub]) < 3:
                            parents[sub].append(ew)

        avail: queue.Queue[tuple[str, str]] = queue.Queue()
        for ep in endpoints:
            for _ in range(workers):
                avail.put(ep)

        cur_bs = batch_size if attempt_pass == 0 else max(10, batch_size // 2)
        batches = [todo[i : i + cur_bs] for i in range(0, len(todo), cur_bs)]

        def run_batch(batch: list[str]) -> list[tuple[str, int]]:
            ep = avail.get()
            try:
                lines = [
                    f"{w}\t{','.join(parents[w])}" if parents.get(w) else w
                    for w in batch
                ]
                content = call_chat(ep, api_key, STANDALONE_PROMPT, "\n".join(lines), max_tokens=1500)
                bset = set(batch)
                parsed: dict[str, int] = {}
                for line in content.splitlines():
                    s = line.replace("<TAB>", "\t").strip()
                    if not s:
                        continue
                    parts = s.split("\t") if "\t" in s else s.split()
                    if len(parts) >= 2 and parts[0] in bset and parts[-1].strip() in ("0", "1"):
                        parsed[parts[0]] = int(parts[-1].strip())
                return [(w, parsed[w]) for w in batch if w in parsed]
            finally:
                avail.put(ep)

        t0 = time.time()
        finished = 0
        with cf.ThreadPoolExecutor(max_workers=workers * len(endpoints)) as pool:
            for rows in pool.map(run_batch, batches):
                if rows:
                    con.executemany("INSERT OR REPLACE INTO standalone VALUES (?, ?)", rows)
                    con.commit()
                    for w, k in rows:
                        done[w] = bool(k)
                finished += len(rows)
                if finished % 400 < cur_bs or finished >= len(todo):
                    dt = max(time.time() - t0, 0.1)
                    print(f"  [standalone] {finished:,}/{len(todo):,} ({finished / dt:.0f} w/s)", flush=True)

    kept = {w: t for w, t in accepted.items() if done.get(w, False)}
    print(f"[standalone] verified={len(kept):,}/{len(accepted):,} kept (filtered {len(accepted) - len(kept):,} fragments)", flush=True)
    return kept


def resolve_pinyins(
    accepted: dict[str, str],
    char_pys: dict[str, set[str]],
    con: sqlite3.Connection,
    workers: int = 8,
    batch_size: int = 40,
) -> dict[str, str]:
    cached_py = dict(con.execute("SELECT word, pinyin FROM pinyins"))
    result: dict[str, str] = {}
    need_llm: list[tuple[str, str, str]] = []

    def is_valid_py(word: str, py: str) -> bool:
        syls = py.split()
        return len(syls) == len(word) and all(syl in char_pys.get(ch, ()) for ch, syl in zip(word, syls))

    for word in sorted(accepted):
        if word in cached_py and is_valid_py(word, cached_py[word]):
            result[word] = cached_py[word]
            continue
        guess = util.norm_pinyin(" ".join(p[0] for p in pinyin(word, style=Style.NORMAL, v_to_u=False)))
        poly_chars = [ch for ch in word if len(char_pys.get(ch, ())) > 1]
        if not poly_chars and is_valid_py(word, guess):
            result[word] = guess
            con.execute("INSERT OR REPLACE INTO pinyins VALUES (?, ?)", (word, guess))
        else:
            opts = " ".join(f"{ch}:{'/'.join(sorted(char_pys.get(ch, ())))}" for ch in word if len(char_pys.get(ch, ())) > 1)
            need_llm.append((word, guess, opts))
    con.commit()

    print(f"[pinyin] accepted={len(accepted):,} deterministic/cached={len(result):,} polyphone_verify={len(need_llm):,}", flush=True)
    if not need_llm:
        return result

    endpoints, api_key = fs.model_settings()
    avail: queue.Queue[tuple[str, str]] = queue.Queue()
    for ep in endpoints:
        for _ in range(workers):
            avail.put(ep)

    batches = [need_llm[i : i + batch_size] for i in range(0, len(need_llm), batch_size)]

    def run_batch(batch: list[tuple[str, str, str]]) -> list[tuple[str, str]]:
        ep = avail.get()
        try:
            prompt_lines = [f"{w}\t{g}\t{opts}" for w, g, opts in batch]
            content = call_chat(ep, api_key, POLYPHONE_PROMPT, "\n".join(prompt_lines), max_tokens=1200)
            bmap = {w: g for w, g, _ in batch}
            out = []
            seen = set()
            for line in content.splitlines():
                parts = line.replace("<TAB>", "\t").strip().split("\t")
                if len(parts) >= 2 and parts[0] in bmap:
                    w = parts[0]
                    py = util.norm_pinyin(parts[-1])
                    if is_valid_py(w, py):
                        out.append((w, py))
                        seen.add(w)
            # 对未返回但 pypinyin 本身合法的兜底
            for w, g, _ in batch:
                if w not in seen and is_valid_py(w, g):
                    out.append((w, g))
            return out
        finally:
            avail.put(ep)

    with cf.ThreadPoolExecutor(max_workers=workers * len(endpoints)) as pool:
        for rows in pool.map(run_batch, batches):
            if rows:
                con.executemany("INSERT OR REPLACE INTO pinyins VALUES (?, ?)", rows)
                con.commit()
                for w, py in rows:
                    result[w] = py
    return result


def apply_and_calibrate(
    accepted: dict[str, str],
    pinyins: dict[str, str],
    existing_words: set[str],
    workers: int = 4,
) -> list[str]:
    by_tier: dict[str, list[tuple[str, str, int | None]]] = defaultdict(list)
    added_words: list[str] = []
    for word, tier in sorted(accepted.items()):
        if word in existing_words or word not in pinyins or tier not in VALID_TIERS:
            continue
        by_tier[tier].append((word, pinyins[word], None))
        added_words.append(word)

    if not added_words:
        print("[apply] 0 new words to add.", flush=True)
        return []

    for tier, rows in sorted(by_tier.items()):
        path = ROOT / "dicts" / f"{tier}.dict.yaml"
        header, entries = util.read_dict(str(path))
        entries.extend(rows)
        util.write_dict(str(path), header, entries, sort=True)
        print(f"  [apply] +{len(rows):4d} -> dicts/{tier}.dict.yaml", flush=True)

    # 先规范化与四层去重，再用同源三语境 calibrate.py patch 精确标频
    util.process_all(str(ROOT / "dicts"))

    words_file = CACHE_DIR / "mined_added_words.txt"
    words_file.write_text("\n".join(added_words) + "\n", encoding="utf-8")
    subprocess.run(
        [
            sys.executable, str(TOOLS / "freq" / "calibrate.py"), "patch",
            "--words-file", str(words_file),
            "--workers", str(workers),
        ],
        cwd=ROOT, check=True,
    )
    print(f"[apply] added & calibrated {len(added_words):,} missing words.", flush=True)
    return added_words


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=8, help="每节点并发请求数（用于成词审核与注音）")
    parser.add_argument("--freq-workers", type=int, default=4, help="词频 patch 并发数")
    parser.add_argument("--dry-run", action="store_true", help="仅挖掘、审核并统计，不写回 dicts/")
    args = parser.parse_args()

    char_pys, existing_words, by_tier = load_lexicon_state()
    candidates = extract_candidates(char_pys, existing_words, by_tier)
    print(f"[mine] extracted {len(candidates):,} unique missing candidates (2-4 char)", flush=True)

    con = sqlite3.connect(AUDIT_DB, timeout=60)
    init_audit_db(con)
    verdicts = classify_candidates(candidates, con, workers=args.workers)
    accepted_raw = {w: t for w, t in verdicts.items() if t in VALID_TIERS and w not in existing_words}
    accepted = verify_standalone(accepted_raw, existing_words, con, workers=args.workers)
    tier_counts = Counter(accepted.values())
    print(
        f"[mine] final accepted {len(accepted):,}/{len(verdicts):,} "
        f"(rejected={len(verdicts) - len(accepted):,})",
        flush=True,
    )
    print("  by tier:", dict(tier_counts.most_common()), flush=True)
    for sample_w in ("包邮", "食材", "私信", "三观", "次元", "下头", "题主", "答主", "刷怪蛋", "脉瘤", "波器", "头鹰", "进党"):
        print(f"  check {sample_w}: tier={verdicts.get(sample_w)} keep={sample_w in accepted}", flush=True)

    if args.dry_run:
        con.close()
        return

    pinyins = resolve_pinyins(accepted, char_pys, con, workers=args.workers)
    con.close()
    apply_and_calibrate(accepted, pinyins, existing_words, workers=args.freq_workers)


if __name__ == "__main__":
    main()
