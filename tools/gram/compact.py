#!/usr/bin/env python3
"""量化 Rime 搭配权重，按 standard、lite 或 mini 档生成新 .gram。"""
from __future__ import annotations

import argparse
from bisect import bisect_left
from collections.abc import Iterable, Iterator
from itertools import chain, pairwise
from pathlib import Path
import subprocess
import tempfile

from build_gram import ROOT, ensure_builder
from sentence_rank import positive_triples


PROFILES = ("standard", "lite", "mini")
RANK_MODEL = ROOT / "lua/sentence_rank.bin"
STEP = 2_000
MINI_THRESHOLD = 150_000


def quantize(weight: int) -> int:
    rounded = (weight + STEP // 2) // STEP * STEP
    return min(2**31 - 1, max(1, rounded))


def supported(text: str, triples: memoryview) -> bool:
    """四字搭配的前、后三字均需在重排模型中有正分。"""
    for window in (text[:3], text[1:]):
        key = int.from_bytes(window.encode("utf-16-be"), "big")
        pos = bisect_left(triples, key)
        if pos == len(triples) or triples[pos] != key:
            return False
    return True


def retained(lines: Iterable[str], profile: str, rank_model: Path) -> Iterator[tuple[str, int]]:
    if profile not in PROFILES:
        raise ValueError(f"未知档位 {profile}")
    triples = memoryview(positive_triples(rank_model)) if profile == "mini" else None
    for line in lines:
        key, value = line.rstrip("\r\n").split("\t")
        weight = int(value)
        length = 0 if key.endswith("$") else len(key)
        if profile != "standard" and length > 4:
            continue
        if triples is not None and length == 4 and quantize(weight) < MINI_THRESHOLD:
            if not supported(key, triples):
                continue
        yield key, weight


def build(base: Path, output: Path, profile: str, rank_model: Path = RANK_MODEL) -> None:
    if output.exists() or output.is_symlink():
        raise FileExistsError(f"请指定新的模型输出路径 {output}")
    builder = ensure_builder()
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        source = Path(tmp) / "source.tsv"
        table = Path(tmp) / "compact.tsv"
        model = Path(tmp) / "compact.gram"
        subprocess.run([builder, "dump", base, source], check=True)
        count = changed = 0
        with source.open(encoding="utf-8") as stream, table.open("w", encoding="utf-8") as out:
            entries = retained(stream, profile, rank_model)
            # dump 按前缀深度优先导出。裁剪后再看下一个键，末项用空键收尾。
            for (key, weight), (following, _) in pairwise(chain(entries, [("", 0)])):
                score = weight if key.endswith("$") or following.startswith(key) else quantize(weight)
                out.write(f"{key}\t{score}\n")
                count += 1
                changed += score != weight
        subprocess.run([builder, "build", table, model], check=True)
        output.hardlink_to(model)
    print(f"{profile} 保留 {count:,} 条，量化 {changed:,} 条，{output.stat().st_size / 2**20:.2f} MiB")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, default=ROOT / "qwen-zh-hans.gram", help="完整版或标准版")
    parser.add_argument("--profile", choices=PROFILES, required=True)
    parser.add_argument("--rank-model", type=Path, default=RANK_MODEL, help="mini 档的三字搭配来源")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        build(args.base, args.output, args.profile, args.rank_model)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.error(str(error))
