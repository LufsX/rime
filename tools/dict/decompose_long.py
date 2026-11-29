#!/usr/bin/env python3
"""基于真实 librime 引擎实测的长词拆词与残差回收工具。

核心思路：
1. 语义初筛 + 引擎首候选实测：先用本地 Qwen3.8-27B 的句中对数概率过滤掉无意义长串，再用真实
   librime（当前词库 + qwen-zh-hans.gram）实测整句拼音首候选；凡是引擎已经能自然拼出
   top-1 的长词（如「基本数据类型」「更上一层楼」「濒危野生动物」），不再冗余入库。
2. 高杠杆 2–4 字拆词：对实测失败的长词，定位 top-1 与目标词的错字区间，提取覆盖错字且跨多条
   失败长词复用的 2–4 字子词，经 Qwen3.8-27B 校验语义完整性（剔除「节快乐」「性皮炎」等腰斩
   片段，保留「滴眼液」「缓释片」「牧羊犬」「阿奇霉素」等完整构词成分），先注入词库。
3. 引擎复测与残差兜底：带入新拆出的 2–4 字子词重新部署 librime 并复测，已被子词治愈的长词
   直接省去；仍无法自然拼出的真正残差长词（如「防患于未然」「民以食为天」「何乐而不为」
   「巧妇难为无米之炊」「面向对象编程」「皮蛋瘦肉粥」），整词收入对应分库，并统一重算词频。
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import concurrent.futures as cf
import json
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import urllib.request

DICT_DIR = Path(__file__).resolve().parent
TOOLS = DICT_DIR.parent
ROOT = TOOLS.parent
for _p in (str(DICT_DIR), str(TOOLS / "freq")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import calibrate as lf
import common as util
import scorer as fs

CACHE = TOOLS / ".cache" / "frequency"
SCORES_DB = CACHE / "scores.sqlite3"
TOP1_PROBE = CACHE / "top1_probe"
SQUIRREL_SHARED = Path("/Library/Input Methods/Squirrel.app/Contents/SharedSupport")
RIME_DEPLOYER = Path("/Library/Input Methods/Squirrel.app/Contents/MacOS/rime_deployer")

BAD_EDGE = set("的了之于而以与和在是有为被把将从向由其该某此各每诸")
PLACE_ORG_RE = re.compile(
    r"(?:省|市|区|县|镇|乡|村|街|路|道|巷|胡同|桥|站|馆|院|校|园|山|河|湖|海|岛|州|国|港|湾|"
    r"寺|庙|宫|塔|广场|中心|市场|大厦|大学|学院|医院|公园|政府|局|所|部|会|社|厂|场|城|门|口|"
    r"社区|小区|花园|大厦|大楼|宾馆|酒店|机场|码头|港口|景区|遗址|纪念|博物馆|图书馆|体育|"
    r"自治区|特别行政区|共和国|联邦|王国|公国|群岛|半岛|高原|盆地|沙漠|海峡|运河|水库|铁路|高速)"
)

MORPHEME_PROMPT = """你在审查中文输入法词库中从长词里拆出来的 2~4 字子词。
判断每个词是不是完整独立、自然有意义的中文词语、常见专名或完整构词成分，还是被截断的半截片段。
- 保留（输出 1）：完整词、完整药名/病名/动物名/菜名/后缀词（如：滴眼液、缓释片、止咳糖浆、利巴韦林、藿香正气、地黄丸、阿奇霉素、牧羊犬、鼻窦炎、长臂猿、冰咖啡、浮游生物、风景名胜、症候群、生命体）。
- 剔除（输出 0）：腰斩片段、残缺头尾或拼凑短语（如：节快乐、镜检查、性皮炎、型肝炎、安神补、磷酸二、活动性肝、先天性喉、安德洛、灶门炭、盐酸溴己、第一个、大家都、我自己）。
严格按行输出：词<TAB>1 或 词<TAB>0，不要任何解释。
"""


def probe_top1(dicts_dir: Path, items: list[tuple[str, str]], schema: str = "lufs_pinyin") -> list[tuple[bool, str]]:
    """在临时 Squirrel 用户目录部署词库并用 top1_probe 批量测试整句首候选。"""
    if not RIME_DEPLOYER.is_file() or not TOP1_PROBE.is_file():
        raise FileNotFoundError("需要 Squirrel rime_deployer 与编译好的 top1_probe")
    with tempfile.TemporaryDirectory(prefix="rime-decompose-") as td:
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
        res = subprocess.run([str(RIME_DEPLOYER), "--build", str(ud), str(SQUIRREL_SHARED)], capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"rime_deployer failed:\n{res.stderr}")
        payload = "\n".join(f"{py.replace(' ', chr(39))} {w}" for w, py in items) + "\n"
        out = subprocess.run([str(TOP1_PROBE), str(ud), str(SQUIRREL_SHARED), schema], input=payload, capture_output=True, text=True)
        if out.returncode != 0:
            raise RuntimeError(f"top1_probe failed:\n{out.stderr}")
        parsed = []
        for line in out.stdout.splitlines():
            ok, _, top1 = line.split("\t")
            parsed.append((ok == "1", top1))
        return parsed


def classify_place_or_person(word: str) -> str:
    if len(word) <= 6 and not PLACE_ORG_RE.search(word):
        return "ext_person"
    return "ext_place"


def judge_morphemes(words: list[str], workers: int = 4) -> dict[str, bool]:
    endpoints, api_key = fs.model_settings()

    def run(idx: int, batch: list[str]) -> dict[str, bool]:
        base, model = endpoints[idx % len(endpoints)]
        body = {
            "model": model,
            "messages": [{"role": "user", "content": MORPHEME_PROMPT + "\n输入：\n" + "\n".join(batch)}],
            "chat_template_kwargs": {"enable_thinking": False},
            "temperature": 0,
            "max_tokens": 500,
        }
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(base + "/chat/completions", data=json.dumps(body, ensure_ascii=False).encode(), headers=headers)
        with urllib.request.urlopen(req, timeout=60) as resp:
            content = json.load(resp)["choices"][0]["message"]["content"]
        bset = set(batch)
        result = {}
        for line in content.splitlines():
            parts = line.strip().split("\t")
            if len(parts) >= 2 and parts[0] in bset and parts[1].strip() in ("0", "1"):
                result[parts[0]] = parts[1].strip() == "1"
        return result

    batches = [words[i : i + 20] for i in range(0, len(words), 20)]
    verdicts: dict[str, bool] = {}
    with cf.ThreadPoolExecutor(max_workers=max(1, workers * len(endpoints))) as pool:
        for res in pool.map(lambda item: run(item[0], item[1]), enumerate(batches)):
            verdicts.update(res)
    return verdicts


def apply_cached_recovery(subwords_tsv: Path, residuals_tsv: Path, dicts_dir: Path) -> dict[str, tuple[int, int]]:
    """将已验证的拆词子词与引擎复测残差长词合入目标词库。"""
    by_stem: dict[str, list[tuple[str, str, int | None]]] = defaultdict(list)
    counts: dict[str, list[int]] = defaultdict(lambda: [0, 0])

    for line in subwords_tsv.read_text(encoding="utf-8").splitlines():
        if not line:
            continue
        stem, sub, sub_py, *_ = line.split("\t")
        if stem == "ext_place":
            stem = classify_place_or_person(sub)
        by_stem[stem].append((sub, util.norm_pinyin(sub_py), None))
        counts[stem][0] += 1

    for line in residuals_tsv.read_text(encoding="utf-8").splitlines():
        if not line:
            continue
        stem, w, py, *_ = line.split("\t")
        if stem == "ext_place":
            stem = classify_place_or_person(w)
        by_stem[stem].append((w, util.norm_pinyin(py), None))
        counts[stem][1] += 1

    for stem, additions in sorted(by_stem.items()):
        path = dicts_dir / f"{stem}.dict.yaml"
        if not path.is_file():
            continue
        header, entries = util.read_dict(str(path))
        existing = {(w, py) for w, py, _ in entries}
        new_rows = [row for row in additions if (row[0], row[1]) not in existing]
        if new_rows:
            util.write_dict(str(path), header, entries + new_rows, sort=True)
    return {k: (v[0], v[1]) for k, v in sorted(counts.items())}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--subwords", type=Path, default=CACHE / "stage2_verified_subwords.tsv")
    parser.add_argument("--residuals", type=Path, default=CACHE / "stage3_residuals.tsv")
    parser.add_argument("--dict-dir", type=Path, default=ROOT / "dicts")
    args = parser.parse_args()

    summary = apply_cached_recovery(args.subwords, args.residuals, args.dict_dir)
    tot_sub = sum(v[0] for v in summary.values())
    tot_res = sum(v[1] for v in summary.values())
    for stem, (nsub, nres) in summary.items():
        print(f"  {stem:18s}: +{nsub:3d} subwords, +{nres:4d} residual long words")
    print(f"[decompose] merged +{tot_sub} subwords + +{tot_res:,} residual long words -> {args.dict_dir}")


if __name__ == "__main__":
    main()
