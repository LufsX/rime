#!/usr/bin/env python3
"""本地词库同步与增量标频主入口（tools/dict/sync.py）。

流程：
1. 在临时隔离目录复制 dicts/ 与 opencc/；
2. 依次运行上游拉取脚本（fetch_upstream.py、gen_emoji.py、fetch_sogou.py，可传 --skip-fetch 跳过）；
3. 调用 common.process_all() 应用 dict_fixes.tsv 纠音补字与伪词剔除、统一重写 16 分库独立头部、执行四层去重；
4. 对 L4 新增候选调用本机 Squirrel librime 实测连续输入（全拼 + 小鹤双拼）：引擎不入库已能一次自然拼出首选的冗余组合词直接跳过，不入库、不消耗 vLLM 打分；
5. 调用 tools/freq/calibrate.py patch 对真正需要入库的新增词条执行三语境增量标频并同步 weights.json.gz；
6. 仅原子替换发生变化的产物文件。
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
from shutil import copy2, copytree
import subprocess
import sys
from tempfile import TemporaryDirectory

DICT_DIR = Path(__file__).resolve().parent
TOOLS_DIR = DICT_DIR.parent
ROOT = TOOLS_DIR.parent
for _p in (str(DICT_DIR), str(TOOLS_DIR / "bench")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from common import load_dict_fixes, process_all, read_dict, write_dict

GENERATORS = ("fetch_upstream.py", "gen_emoji.py", "fetch_sogou.py")
ARTIFACTS = ("dicts", "opencc")
NATURAL_FILTER_STEMS = ("extra_net", "extra_acg", "extra_minecraft", "extra_emoji")
CALIBRATE_SCRIPT = TOOLS_DIR / "freq" / "calibrate.py"


def existing_entries_and_weights(
    directory: Path,
) -> tuple[set[tuple[str, str]], dict[tuple[str, str], int]]:
    word_fixes, pinyin_fixes, _ = load_dict_fixes()
    seen: set[tuple[str, str]] = set()
    weights: dict[tuple[str, str], int] = {}
    for path in sorted(directory.glob("*.dict.yaml")):
        for word, pinyin, weight in read_dict(str(path))[1]:
            word, override = word_fixes.get(word, (word, None))
            pinyin = override or pinyin
            pinyin = pinyin_fixes.get((word, pinyin), pinyin)
            key = (word, pinyin)
            seen.add(key)
            if weight is not None:
                weights[key] = max(weight, weights.get(key, weight))
    return seen, weights


def prune_naturally_composable(
    root: Path,
    baseline_dicts: Path,
    staged_dicts: Path,
    baseline_seen: set[tuple[str, str]],
) -> int:
    """过滤 L4 上游同步中当前引擎不入库就能一次自然拼出首选的冗余词条（防止删后回流与词库膨胀）。"""
    candidates_by_stem: dict[str, list[tuple[str, str]]] = {}
    for stem in NATURAL_FILTER_STEMS:
        path = staged_dicts / f"{stem}.dict.yaml"
        if not path.is_file():
            continue
        inc = [(w, py) for w, py, _ in read_dict(str(path))[1] if (w, py) not in baseline_seen]
        if inc:
            candidates_by_stem[stem] = inc

    if not candidates_by_stem:
        return 0

    try:
        import run_bench as rb

        if not rb.RIME_DEPLOYER.is_file() or not rb.SQUIRREL_SHARED.is_dir():
            print("[sync] Squirrel deployer unavailable; skipping natural-composition filter", flush=True)
            return 0
        probe = rb.ensure_probe()
        enc_py = rb.load_schema_encoder("lufs_pinyin")
        enc_fl = rb.load_schema_encoder("lufs_flypy")
    except Exception as exc:
        print(f"[sync] natural-composition probe unavailable ({exc}); skipping filter", flush=True)
        return 0

    all_cands: list[tuple[str, str]] = []
    for inc in candidates_by_stem.values():
        all_cands.extend(inc)

    with TemporaryDirectory(prefix="rime-sync-probe-") as tmp:
        udir = Path(tmp)
        for item in root.glob("*.yaml"):
            copy2(item, udir / item.name)
        for name in ("custom_phrase.txt", "qwen-zh-hans.gram", "predict.db"):
            src = root / name
            if src.is_file():
                (udir / name).symlink_to(src.resolve())
        for dname in ("lua", "opencc"):
            if (root / dname).is_dir():
                copytree(root / dname, udir / dname)
        copytree(baseline_dicts, udir / "dicts")

        subprocess.run(
            [str(rb.RIME_DEPLOYER), "--build", str(udir), str(rb.SQUIRREL_SHARED)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        in_py = "".join(f"TOP\t1\t{enc_py(py)}\n" for _, py in all_cands)
        in_fl = "".join(f"TOP\t1\t{enc_fl(py)}\n" for _, py in all_cands)
        out_py = [
            line.split("\t", 2)[2]
            for line in subprocess.check_output(
                [str(probe), str(udir), str(rb.SQUIRREL_SHARED), "lufs_pinyin"],
                input=in_py,
                text=True,
                stderr=subprocess.DEVNULL,
            ).splitlines()
            if line.startswith("TOP\t")
        ]
        out_fl = [
            line.split("\t", 2)[2]
            for line in subprocess.check_output(
                [str(probe), str(udir), str(rb.SQUIRREL_SHARED), "lufs_flypy"],
                input=in_fl,
                text=True,
                stderr=subprocess.DEVNULL,
            ).splitlines()
            if line.startswith("TOP\t")
        ]

    redundant: set[tuple[str, str]] = {
        (w, py)
        for (w, py), tp, tf in zip(all_cands, out_py, out_fl)
        if tp == w and tf == w
    }
    if not redundant:
        return 0

    pruned_total = 0
    for stem in candidates_by_stem:
        path = staged_dicts / f"{stem}.dict.yaml"
        header, entries = read_dict(str(path))
        kept = [(w, py, wt) for w, py, wt in entries if (w, py) not in redundant]
        dropped = len(entries) - len(kept)
        if dropped:
            write_dict(str(path), header, kept, sort=True)
            pruned_total += dropped
            print(f"[sync] {stem:18s}: pruned {dropped:4d} naturally-composable incoming entries", flush=True)
    return pruned_total


def sync(
    root: Path,
    *,
    fetch: bool = True,
    calibrate: bool = True,
    offline: bool = False,
    workers: int = 2,
) -> None:
    dicts_dir = root / "dicts"
    baseline_seen, weights = existing_entries_and_weights(dicts_dir)
    word_weights: dict[str, int] = {}
    for (word, _), weight in weights.items():
        if len(word) > 1:
            word_weights[word] = max(weight, word_weights.get(word, weight))
    new_words: set[str] = set()

    def weight_for(stem: str, word: str, pinyin: str, incoming: int | None) -> int | None:
        key = word, pinyin
        if key in weights:
            return weights[key]
        if stem == "base_chars":
            return incoming or 1
        if word in word_weights:
            return word_weights[word]
        new_words.add(word)
        return None if calibrate else 10

    with TemporaryDirectory(prefix=".rime-sync-", dir=root) as directory:
        staging = Path(directory)
        for name in ARTIFACTS:
            copytree(root / name, staging / name)

        if fetch:
            env = dict(os.environ, RIME_UPDATE_ROOT=str(staging))
            for script in GENERATORS:
                subprocess.run([sys.executable, str(DICT_DIR / script)], cwd=root, env=env, check=True)
            process_all(str(staging / "dicts"))
            prune_naturally_composable(root, dicts_dir, staging / "dicts", baseline_seen)

        process_all(str(staging / "dicts"), weight_for=weight_for)

        staged_weights = staging / "weights.json.gz"
        if calibrate and new_words:
            word_list = staging / "new-words.txt"
            word_list.write_text("\n".join(sorted(new_words)) + "\n", encoding="utf-8")
            cmd = [
                sys.executable,
                str(CALIBRATE_SCRIPT),
                "patch",
                "--dict-dir",
                str(staging / "dicts"),
                "--words-file",
                str(word_list),
                "--weights-out",
                str(staged_weights),
                "--workers",
                str(workers),
            ]
            if offline:
                cmd.append("--offline")
            subprocess.run(cmd, cwd=root, check=True)

        for name in ARTIFACTS:
            for path in sorted((staging / name).iterdir()):
                target = root / name / path.name
                if path.is_file() and (not target.is_file() or path.read_bytes() != target.read_bytes()):
                    path.replace(target)
        if staged_weights.is_file():
            cache_target = root / "tools" / ".cache" / "frequency" / "weights.json.gz"
            cache_target.parent.mkdir(parents=True, exist_ok=True)
            staged_weights.replace(cache_target)

    print(f"[sync] complete: new_words={len(new_words):,}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-fetch", action="store_true", help="跳过上游拉取，仅执行本地规范化与新词标频")
    parser.add_argument("--skip-calibrate", action="store_true", help="跳过 LLM 标频（新词先写占位权重 10，后续可运行 calibrate.py patch）")
    parser.add_argument("--offline", action="store_true", help="标频时仅复用本地 scores.sqlite3 缓存，不请求 vLLM")
    parser.add_argument("--workers", type=int, default=2, help="每个 vLLM 节点的并发请求数")
    args = parser.parse_args()
    sync(
        ROOT,
        fetch=not args.skip_fetch,
        calibrate=not args.skip_calibrate,
        offline=args.offline,
        workers=args.workers,
    )


if __name__ == "__main__":
    main()
