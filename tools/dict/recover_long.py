#!/usr/bin/env python3
"""从历史清洗中按「引擎实测失败 + 大模型实用性精筛」回收真正有用的长词组（5–12 字）。

1. 候选提取 + 8 进程并行 Squirrel `top1_probe` 实测：
   - 从历史版本 `afd0010` 回收被截断/清洗的 5–12 字候选（THUOCL 成语/地名/IT/财经/医疗/美食/动物、东方、MC，以及搜狗网络/萌娘与 rime-ice 交叉的高频实体词组）。
   - 仅保留当前 Squirrel 引擎（最新词库 + qwen-zh-hans.gram）**无法自然拼出 Top-1** 的失败条目，避免冗余膨胀。
2. 大模型实用性精筛与零串台分库归类（Qwen3.8-27B）：
   - 剔除冷僻公司全称、通用「省/市/县+机关」、罕见化学/物种译名、重复 MC 盾徽/统计词条、异形错字词（如「欧几里德」「模版方法模式」）及普通口语句子；
   - 只保留真正高价值的固定成语/俗语/名句、常用专名/机构/菜名/病名/技术术语/知名二次元与 MC 实体，并归入严格分库。
3. 注音校验与同源三语境标频（tools/freq/calibrate.py patch）：
   - 写入对应分库、执行 common.process_all 规范化去重排序、调用 tools/freq/calibrate.py patch 统一标频并同步 weights.json.gz。
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import concurrent.futures as cf
import json
from pathlib import Path
import queue
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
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
RECOVER_DB = CACHE_DIR / "long_phrase_recovery.sqlite3"
TOP1_PROBE = CACHE_DIR / "top1_probe"
SQUIRREL_SHARED = Path("/Library/Input Methods/Squirrel.app/Contents/SharedSupport")
RIME_DEPLOYER = Path("/Library/Input Methods/Squirrel.app/Contents/MacOS/rime_deployer")

HAN_RE = re.compile(r"^[\u3400-\u9fff]+$")

VALID_TIERS = {
    "ext_idiom",
    "ext_poem",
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

MAX_PHRASE_LEN = 12

CURATE_PROMPT = """你在为中文拼音输入法精选「应当整词收录的 5~12 字高价值长词组」。
输入的每一行都是**当前输入法无法一次打对（首候选出错）**的候选长词，格式为：`词条	原来源	当前误出`。

请严格判断是否值得整词保留入库，并分配唯一准确分库：

【必须剔除（输出 REJECT）】：
1. 冷僻/地方性企业全称、工商名、具体路段/社区/分支机构（如：洛阳轴研科技股份有限公司、鲁泰纺织股份有限公司、红星路二段、县交警大队、省消防总队、市人民医院、省新闻出版局）。
2. 生僻动植物亚种/寄生虫/农药/化工添加剂/学术冷门长串（如：晶体敌百虫、胶姆糖基础剂、六偏磷酸钠、显著性影响、迟发型变态反应、呈味核苷酸二钠、南非波尔山羊）。
3. 错别字、异形非规范写法（如：欧几里德算法[应为欧几里得]、模版方法模式[应为模板]、扩展欧几里德、澳大利亚更）。
4. 机械拼接的普通口语句、泛化统计项、批量色卡/旗帜模板（如：黄绿色爬行者盾徽、黑色苦力怕盾徽、骑马移动距离、音符盒调音次数、一个好天气、我的朋友们、第一次接触）。
5. 极冷门生僻歇后语、冷门方言俗语或几乎没人打的偏僻地名/人名。

【应当保留并严格按领域归类（绝不串台）】：
- ext_idiom：真正耳熟能详、日常/写作常用的 5~12 字成语、俗语、谚语、惯用语、歇后语（如：心有余而力不足、捏了一把汗、一波未平一波又起、先下手为强、清官难断家务事、长江后浪推前浪、开门七件事、青出于蓝而胜于蓝、鲤鱼跳龙门、冰冻三尺非一日之寒、丈二和尚摸不着头脑、司马昭之心路人皆知、做一天和尚撞一天钟）。
- ext_poem：经典名篇古诗词/现代名句（如：大庇天下寒士俱欢颜、那人却在灯火阑珊处、天将降大任于斯人也、黑夜给了我黑色的眼睛、居庙堂之高则忧其民）。
- ext_place：知名国家/地区/地标/高校/国家机构/常见连锁或公共场所专名（如：中华人民共和国、内蒙古自治区、新疆维吾尔自治区、教育考试院、大润发超市、亚拉巴马州、特立尼达和多巴哥、最高人民法院、拜仁慕尼黑、皇家马德里）。
- ext_person：极知名历史/文艺/公众人物全名或尊称（如：观世音菩萨）。
- domain_tech：计算机科学/AI/算法/数据结构/设计模式/互联网/软件工程/网络安全/通信常用长术语（如：关系型数据库、复制构造函数、里氏替换原则、最长回文子串、拒绝服务攻击、分布式文件系统、内容分发网络）。
- domain_finance：知名金融机构/核心财经证券概念（如：中国人民银行、上海证券交易所、资产负债表、企业所得税）。
- domain_medical：常见疾病/临床诊断/公共卫生/常用药物与医学核心长术语（如：粉碎性骨折、精神分裂症、突发公共卫生事件、再生障碍性贫血、先天性疾病、亚硝酸盐中毒、慢性阻塞性肺疾病、低密度脂蛋白胆固醇）。
- domain_food：耳熟能详的家常菜/名菜/饮品/零食/经典餐饮名（如：番茄炒鸡蛋、老北京鸡肉卷、土豆烧排骨、海带排骨汤、陈麻婆豆腐、金枪鱼沙拉、新奥尔良烤鸡腿堡、清炖蟹粉狮子头）。
- domain_animal：知名度高的动物品种或保护动物名称（如：中华对角羚、中华白海豚、苏格兰折耳猫、英国古代牧羊犬）。
- extra_net：广为流传的网络流行语/热梗/公共热词（如：做人要厚道、南无阿弥陀佛、一个中国原则）。
- extra_acg：知名度高的二次元/动漫/游戏/东方 Project 经典角色、作品或招式名（如：爱丽丝玛格特罗伊德、铃仙优昙华院因幡、新世纪福音战士）。
- extra_minecraft：核心知名的 Minecraft 特色道具/实体/维度名称（剔除机械排列的各色旗帜/统计项）。

严格按行输出，每行仅两列用真实制表符分隔：词条	分库名或REJECT（不要输出字面量 <TAB>，禁止任何解释或序号）。"""


def load_lexicon_state() -> tuple[dict[str, set[str]], set[str]]:
    char_pys: dict[str, set[str]] = defaultdict(set)
    words: set[str] = set()
    for p in sorted((ROOT / "dicts").glob("*.dict.yaml")):
        stem = p.name.removesuffix(".dict.yaml")
        for w, py, _ in util.read_dict(str(p))[1]:
            if stem == "base_chars":
                char_pys[w].add(py)
            else:
                words.add(w)
    return char_pys, words


def extract_afd0010_candidates(
    char_pys: dict[str, set[str]],
    existing_words: set[str],
    commit: str = "afd0010",
) -> list[tuple[str, str, str, int]]:
    """提取 afd0010 中高价值缺失长词候选，返回 [(src_tag, word, pinyin, old_wt)]。"""
    char_set = set(char_pys)
    word_fixes, pinyin_fixes, _ = util.load_dict_fixes()

    # 加载 rime-ice 作为 sogou_net / moegirl 的高质量过滤网
    ice: dict[str, int] = {}
    ice_path = CACHE_DIR / "rime-ice-base.dict.yaml"
    if ice_path.is_file():
        for w, _, wt in util.read_dict(str(ice_path))[1]:
            if 5 <= len(w) <= 12 and HAN_RE.fullmatch(w):
                ice[w] = max(ice.get(w, 0), wt or 0)

    # (old_file, src_tag, max_len, min_wt, require_ice)
    sources = [
        ("dicts/thuocl_idiom.dict.yaml", "thuocl_idiom", 12, 0, False),
        ("dicts/thuocl_IT.dict.yaml", "thuocl_IT", 10, 0, False),
        ("dicts/thuocl_caijing.dict.yaml", "thuocl_caijing", 10, 0, False),
        ("dicts/thuocl_food.dict.yaml", "thuocl_food", 9, 2, False),
        ("dicts/thuocl_medical.dict.yaml", "thuocl_medical", 10, 2, False),
        ("dicts/thuocl_renmingdiming.dict.yaml", "thuocl_place", 10, 8, False),
        ("dicts/thuocl_animal.dict.yaml", "thuocl_animal", 9, 8, False),
        ("dicts/sogou_touhou.dict.yaml", "sogou_touhou", 10, 0, False),
        ("dicts/sogou_minecraft.dict.yaml", "sogou_minecraft", 8, 0, False),
        ("dicts/sogou_net.dict.yaml", "sogou_net", 10, 0, True),
        ("dicts/moegirl.dict.yaml", "moegirl", 10, 0, True),
    ]

    best: dict[str, tuple[str, str, int]] = {}
    for old_f, tag, max_l, min_wt, req_ice in sources:
        raw = subprocess.check_output(["git", "show", f"{commit}:{old_f}"], cwd=ROOT, text=True)
        in_body = False
        for line in raw.splitlines():
            if line == "...":
                in_body = True
                continue
            if not in_body or not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            w = parts[0].strip()
            py = util.norm_pinyin(parts[1])
            wt = int(parts[2]) if len(parts) >= 3 and parts[2].strip().isdigit() else 0

            w, override = word_fixes.get(w, (w, None))
            py = override or py
            py = pinyin_fixes.get((w, py), py)

            if not (5 <= len(w) <= max_l) or w in existing_words:
                continue
            if not HAN_RE.fullmatch(w) or not all(c in char_set for c in w):
                continue
            syls = py.split()
            if len(syls) != len(w) or not all(s in char_pys[c] for c, s in zip(w, syls)):
                continue
            if req_ice:
                if w not in ice:
                    continue
                wt = max(wt, ice[w])
            elif wt < min_wt:
                continue

            if w not in best or wt > best[w][2]:
                best[w] = (tag, py, wt)

    items = [(tag, w, py, wt) for w, (tag, py, wt) in best.items()]
    items.sort(key=lambda x: (-x[3], len(x[1]), x[1]))
    return items


def parallel_probe_top1(
    dicts_dir: Path,
    items: list[tuple[str, str]],
    *,
    procs: int = 8,
    schema: str = "lufs_pinyin",
) -> list[tuple[bool, str]]:
    """部署一次隔离 Squirrel 构建目录，多进程并行调用 top1_probe 实测整句首候选。"""
    if not RIME_DEPLOYER.is_file() or not TOP1_PROBE.is_file():
        raise FileNotFoundError("需要 Squirrel rime_deployer 与编译好的 top1_probe")

    with tempfile.TemporaryDirectory(prefix="rime-recover-long-") as td:
        ud = Path(td)
        for name in (
            "default.yaml", "extended.dict.yaml", "lufs_symbols.yaml", "custom_phrase.txt",
            "lufs_flypy.schema.yaml", "lufs_pinyin.schema.yaml", "lufs_mspy.schema.yaml",
            "lufs_dpy.schema.yaml", "lufs_pyjj.schema.yaml", "predict.db", "qwen-zh-hans.gram",
        ):
            src = ROOT / name
            if src.is_file():
                shutil.copy2(src, ud / name)
        shutil.copytree(dicts_dir, ud / "dicts")
        for folder in ("lua", "opencc"):
            shutil.copytree(ROOT / folder, ud / folder)
        res = subprocess.run(
            [str(RIME_DEPLOYER), "--build", str(ud), str(SQUIRREL_SHARED)],
            capture_output=True, text=True,
        )
        if res.returncode != 0:
            raise RuntimeError(f"rime_deployer failed:\n{res.stderr}")

        n = len(items)
        if n == 0:
            return []
        k = min(procs, max(1, (n + 199) // 200))
        chunk_size = (n + k - 1) // k
        chunks = [items[i : i + chunk_size] for i in range(0, n, chunk_size)]

        def run_chunk(chunk: list[tuple[str, str]]) -> list[tuple[bool, str]]:
            payload = "\n".join(f"{py.replace(' ', chr(39))} {w}" for w, py in chunk) + "\n"
            out = subprocess.run(
                [str(TOP1_PROBE), str(ud), str(SQUIRREL_SHARED), schema],
                input=payload, capture_output=True, text=True, check=True,
            )
            parsed = []
            for line in out.stdout.splitlines():
                ok, _, top1 = line.split("\t")
                parsed.append((ok == "1", top1))
            return parsed

        merged: list[tuple[bool, str]] = []
        with cf.ThreadPoolExecutor(max_workers=k) as pool:
            for part in pool.map(run_chunk, chunks):
                merged.extend(part)
        return merged


def init_db(con: sqlite3.Connection) -> None:
    con.executescript(
        """
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS probe_cache (
            word TEXT PRIMARY KEY,
            pinyin TEXT NOT NULL,
            ok INTEGER NOT NULL,
            got TEXT NOT NULL
        ) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS curate (
            word TEXT PRIMARY KEY,
            tier TEXT NOT NULL,
            source TEXT NOT NULL
        ) WITHOUT ROWID;
        """
    )
    con.commit()


def call_chat(endpoint: tuple[str, str], api_key: str, system_prompt: str, user_text: str, max_tokens: int = 1600) -> str:
    base, model = endpoint
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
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


def curate_failed_phrases(
    failed: list[tuple[str, str, str, int, str]],
    con: sqlite3.Connection,
    workers: int = 12,
    batch_size: int = 25,
) -> dict[str, str]:
    done = dict(con.execute("SELECT word, tier FROM curate"))
    endpoints, api_key = fs.model_settings()
    meta = {w: (tag, got) for tag, w, _, _, got in failed}

    for attempt_pass in range(2):
        todo = [w for _, w, _, _, _ in failed if w not in done]
        if attempt_pass == 0:
            print(f"[curate] failed={len(failed):,} cached={len(failed) - len(todo):,} todo={len(todo):,}", flush=True)
        elif not todo:
            break
        else:
            print(f"[curate] retry pass {attempt_pass + 1}: todo={len(todo):,}", flush=True)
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
                lines = [f"{w}\t{meta[w][0]}\t{meta[w][1]}" for w in batch]
                content = call_chat(ep, api_key, CURATE_PROMPT, "\n".join(lines), max_tokens=1600)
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
                return [(w, parsed[w], meta[w][0]) for w in batch if w in parsed]
            finally:
                avail.put(ep)

        t0 = time.time()
        finished = 0
        with cf.ThreadPoolExecutor(max_workers=workers * len(endpoints)) as pool:
            for rows in pool.map(run_batch, batches):
                if rows:
                    con.executemany("INSERT OR REPLACE INTO curate VALUES (?, ?, ?)", rows)
                    con.commit()
                    for w, tier, _ in rows:
                        done[w] = tier
                finished += len(rows)
                if finished % 400 < cur_bs or finished >= len(todo):
                    dt = max(time.time() - t0, 0.1)
                    print(f"  [curate] {finished:,}/{len(todo):,} ({finished / dt:.0f} w/s)", flush=True)

    return {w: done[w] for _, w, _, _, _ in failed if w in done}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--procs", type=int, default=8, help="Squirrel top1_probe 并行进程数")
    parser.add_argument("--workers", type=int, default=12, help="每节点大模型审查并发数")
    parser.add_argument("--freq-workers", type=int, default=4, help="词频 patch 并发数")
    parser.add_argument("--reprobe", action="store_true", help="忽略 probe 缓存重新实测")
    parser.add_argument("--dry-run", action="store_true", help="仅探测与精筛统计，不写回 dicts/")
    args = parser.parse_args()

    char_pys, existing_words = load_lexicon_state()
    candidates = extract_afd0010_candidates(char_pys, existing_words)
    print(f"[recover] extracted {len(candidates):,} filtered long candidates (len 5..12) from afd0010", flush=True)

    con = sqlite3.connect(RECOVER_DB, timeout=60)
    init_db(con)
    if args.reprobe:
        con.execute("DELETE FROM probe_cache")
        con.commit()

    cached_probe = {w: (bool(ok), got) for w, ok, got in con.execute("SELECT word, ok, got FROM probe_cache")}
    to_probe = [(w, py) for _, w, py, _ in candidates if w not in cached_probe]
    if to_probe:
        t0 = time.time()
        print(f"[probe] probing {len(to_probe):,} candidates across {args.procs} Squirrel workers...", flush=True)
        res = parallel_probe_top1(ROOT / "dicts", to_probe, procs=args.procs)
        rows = [(w, py, 1 if ok else 0, got) for (w, py), (ok, got) in zip(to_probe, res)]
        con.executemany("INSERT OR REPLACE INTO probe_cache VALUES (?, ?, ?, ?)", rows)
        con.commit()
        for w, _, ok, got in rows:
            cached_probe[w] = (bool(ok), got)
        print(f"[probe] done in {time.time() - t0:.1f}s", flush=True)

    failed = []
    pass_cnt = 0
    for tag, w, py, wt in candidates:
        ok, got = cached_probe[w]
        if ok:
            pass_cnt += 1
        else:
            failed.append((tag, w, py, wt, got))
    print(f"[probe] PASS={pass_cnt:,} (skipped, already Top-1), FAIL={len(failed):,} (to curate)", flush=True)

    verdicts = curate_failed_phrases(failed, con, workers=args.workers)
    con.close()

    py_map = {w: py for _, w, py, _, _ in failed}
    wt_map = {w: wt for _, w, _, wt, _ in failed}
    accepted: dict[str, list[tuple[str, str, int]]] = defaultdict(list)
    dropped_overlen = 0
    for w, tier in verdicts.items():
        if tier not in VALID_TIERS or w in existing_words:
            continue
        if len(w) > MAX_PHRASE_LEN:
            dropped_overlen += 1
            continue
        accepted[tier].append((w, py_map[w], wt_map[w]))

    total_acc = sum(len(v) for v in accepted.values())
    print(f"\n[recover] curated {total_acc:,}/{len(failed):,} failed long phrases (dropped_overlen={dropped_overlen})", flush=True)
    for tier in sorted(accepted):
        rows = sorted(accepted[tier], key=lambda x: (-x[2], len(x[0]), x[0]))
        lens = Counter(len(w) for w, _, _ in rows)
        print(f"  {tier:16s} (+{len(rows):4d}, lens={dict(sorted(lens.items()))}): {[w for w, _, _ in rows[:12]]}")

    if args.dry_run or total_acc == 0:
        return

    added_words: list[str] = []
    for tier, rows in sorted(accepted.items()):
        path = ROOT / "dicts" / f"{tier}.dict.yaml"
        header, entries = util.read_dict(str(path))
        entries.extend((w, py, None) for w, py, _ in rows)
        util.write_dict(str(path), header, entries, sort=True)
        added_words.extend(w for w, _, _ in rows)
        print(f"  [apply] +{len(rows):4d} -> dicts/{tier}.dict.yaml", flush=True)

    util.process_all(str(ROOT / "dicts"))

    words_file = CACHE_DIR / "recovered_long_words.txt"
    words_file.write_text("\n".join(sorted(added_words)) + "\n", encoding="utf-8")
    subprocess.run(
        [
            sys.executable, str(TOOLS / "freq" / "calibrate.py"), "patch",
            "--words-file", str(words_file),
            "--workers", str(args.freq_workers),
        ],
        cwd=ROOT, check=True,
    )
    print(f"[recover] added & calibrated {len(added_words):,} recovered long phrases.", flush=True)


if __name__ == "__main__":
    main()
