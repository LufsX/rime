#!/usr/bin/env python3
"""从分来源的训练文档编译离线整句重排模型。需要 NumPy。"""
from __future__ import annotations

import argparse
import gzip
import math
from pathlib import Path
import re
import struct
import tempfile

import numpy as np

import rank_codec
from rank_codec import INDEX_DTYPE, INDEX_SIZE, write_model


# 由独立训练句的候选列表拟合。列依次为单字、二元、首尾二元、三元、首尾三元。
# 各行对应 log(1 + 加权文档频率) 在 0、2、5、9 处的斜率增量。
SLOPES = np.array([
    [0.052579, 0.517243, 0.129175, 0.921140, 0.777648],
    [0.036610, -0.445758, 0.115408, -0.576287, -0.290369],
    [-0.324687, -0.233296, 0.102449, 0.108022, -0.059209],
    [-0.214490, -0.122861, -0.043337, 0.040756, 0.026394],
])
PHRASES = re.compile(r"[\u4e00-\u9fff]+(?:\t[\u4e00-\u9fff]+)*")
KEY_MASK = (1 << 48) - 1
LEGACY_MAGIC = b"LUFSRK01"
HEADER = struct.Struct("<8sII")
PAIR_DTYPE = np.dtype([("offset", "u1", 3), ("char", "<u2"), ("score", "i1")])
TRIPLE_DTYPE = np.dtype([("char", "<u2"), ("score", "i1")])


def document_keys(rows: list[str]) -> np.ndarray:
    """高 16 位标记文档，低 48 位保存至多三个码位。0 分隔文档，1 和 2 标记片段首尾。"""
    text = "\x02\x00\x01".join(rows).replace("\t", "\x02\x01")
    chars = np.frombuffer(("\x01" + text + "\x02").encode("utf-16le"), dtype="<u2").astype(np.uint64)
    docs = np.cumsum(chars == 0, dtype=np.uint64) << 48
    han = chars > 2
    pairs = (chars[:-1] << 16) | chars[1:]
    triples = (pairs[:-1] << 16) | chars[2:]
    keys = np.concatenate([
        (docs | chars)[han],
        (docs[:-1] | pairs)[(chars[:-1] == 1) | han[:-1]],
        (docs[:-2] | triples)[han[1:-1]],
    ])
    return np.unique(keys) & KEY_MASK


def source_keys(path: Path, scratch: Path) -> tuple[np.ndarray, float]:
    """每个来源单独排序，使用文件映射限制百万级语料的内存开销。"""
    opener = gzip.open if path.suffix == ".gz" else open
    chars = 0
    source = None
    rows = []
    with opener(path, "rt", encoding="utf-8") as stream, scratch.open("wb") as output:
        for index, line in enumerate(stream):
            name, _, text = line.rstrip("\r\n").partition("\t")
            if not name or not PHRASES.fullmatch(text) or (source and source != name):
                raise ValueError(f"{path}:{index + 1} 需要同一来源的制表符分隔汉字片段")
            source = name
            if index % 13 == 3:  # 留给重排系数拟合，整篇排除。
                continue
            chars += len(text) - text.count("\t")
            rows.append(text)
            if len(rows) == 2048:
                document_keys(rows).tofile(output)
                rows.clear()
        if rows:
            document_keys(rows).tofile(output)
    if not chars:
        raise ValueError(f"训练语料为空 {path}")
    keys = np.memmap(scratch, dtype=np.uint64, mode="r+")
    keys.sort()
    return keys, math.sqrt(10_000_000 / max(4_000_000, chars))


def merge_counts(sources: list[tuple[np.ndarray, float]]):
    """按键的范围分批汇总，完整统计每个键再过滤只出现于一篇文档的项。"""
    while sources:
        upper = min(keys[min(len(keys) - 1, 250_000)] for keys, _ in sources)
        blocks, totals, weighted, rest = [], [], [], []
        for keys, scale in sources:
            end = keys.searchsorted(upper, side="right")
            if end:
                block, counts = np.unique(keys[:end], return_counts=True)
                blocks.append(block)
                totals.append(counts)
                weighted.append(scale * counts)
            if end < len(keys):
                rest.append((keys[end:], scale))
        sources = rest
        values, ids = np.unique(np.concatenate(blocks), return_inverse=True)
        keep = np.bincount(ids, weights=np.concatenate(totals)) >= 2
        rates = np.bincount(ids, weights=np.concatenate(weighted))
        yield values[keep], rates[keep].astype(np.float32)


def score_keys(keys: np.ndarray, rates: np.ndarray) -> np.ndarray:
    log_df = np.minimum(255, np.rint(16 * np.log1p(rates))) / 16
    category = np.where(keys >= 2**32, 3, np.where(keys >= 2**16, 1, 0))
    category += ((keys & 65535) == 2) | ((keys >> 16) == 1) | ((keys >> 32) == 1)
    scores = np.zeros(len(keys), dtype=np.float32)
    for slopes, start in zip(SLOPES, (0, 2, 5, 9), strict=True):
        scores += np.maximum(log_df - start, 0) * slopes[category]
    return np.clip(np.rint(20 * scores), -128, 127).astype(np.int8)


def positive_triples(path: Path) -> np.ndarray:
    """从编译后的前缀索引还原按码位排序、得分为正的三元键。"""
    with path.open("rb") as stream:
        header = stream.read(HEADER.size)
        if header.startswith(rank_codec.MAGIC):
            return rank_codec.positive_triples(path)
        if len(header) != HEADER.size or not header.startswith(LEGACY_MAGIC):
            raise ValueError(f"整句重排模型头无效 {path}")
        _, pair_count, triple_count = HEADER.unpack(header)
        size = (HEADER.size + INDEX_SIZE * INDEX_DTYPE.itemsize
                + (pair_count + 1) * PAIR_DTYPE.itemsize + triple_count * TRIPLE_DTYPE.itemsize)
        if path.stat().st_size != size or triple_count >= 2**24:
            raise ValueError(f"整句重排模型长度无效 {path}")
        index = np.fromfile(stream, INDEX_DTYPE, INDEX_SIZE)
        second = np.fromfile(stream, PAIR_DTYPE, pair_count + 1)
        third = np.fromfile(stream, TRIPLE_DTYPE, triple_count)

    pair_offsets = index["offset"].astype(np.int64)
    triple_offsets = second["offset"] @ np.array([1, 256, 65536], dtype=np.int64)
    for offsets, count in ((pair_offsets, pair_count), (triple_offsets, triple_count)):
        if offsets[0] != 0 or offsets[-1] != count or np.any(offsets[1:] < offsets[:-1]):
            raise ValueError(f"整句重排模型偏移量无效 {path}")
    first = np.repeat(np.arange(INDEX_SIZE - 1, dtype=np.uint64), np.diff(pair_offsets))
    pairs = (first << 16) | second["char"][:-1]
    triples = (np.repeat(pairs, np.diff(triple_offsets)) << 16) | third["char"]
    if np.any(triples[1:] <= triples[:-1]):
        raise ValueError(f"整句重排模型三元键顺序无效 {path}")
    return triples[third["score"] > 0]


def build(paths: list[Path], output: Path) -> None:
    if not paths or len({p.resolve() for p in paths}) != len(paths):
        raise ValueError("请提供互不重复的训练来源")
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        scratch = Path(temp)
        sources = []
        for i, path in enumerate(paths):
            sources.append(source_keys(path, scratch / str(i)))
            print(f"{path.name} 统计完成", flush=True)
        chunks = [(keys, score_keys(keys, rates)) for keys, rates in merge_counts(sources)]
        sources.clear()
        keys, scores = zip(*chunks)
        model = scratch / "sentence_rank.bin"
        write_model(model, np.concatenate(keys), np.concatenate(scores))
        output.hardlink_to(model)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sources", nargs="+", type=Path, help="每个文件一个来源，每行一篇文档，支持 TSV 和 TSV.GZ")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    build(args.sources, args.output)
