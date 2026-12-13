"""整句重排的分块前缀索引。低位在前，位偏移相对文件末尾的码流。"""
from __future__ import annotations

import heapq
from pathlib import Path
import struct

import numpy as np

MAGIC = b"LUFSRK02"
HEADER = struct.Struct("<8sIIbb")
INDEX_SIZE = 0xa001
INDEX_DTYPE = np.dtype([("offset", "<u4"), ("score", "i1")])
BLOCK_DTYPE = np.dtype([("last", "<u2"), ("bit", "<u4")])
TABLE_SIZE = 1 << 12


def huffman_widths(weights):
    """逐步提高稀有符号的最小权重，使所有前缀都能一次查表。"""
    floor = 1
    while True:
        heap = [(max(weight, floor), [j]) for j, weight in enumerate(weights) if weight]
        heapq.heapify(heap)
        widths = np.zeros(len(weights), dtype=np.int64)
        if len(heap) == 1:
            widths[heap[0][1]] = 1
        while len(heap) > 1:
            x, left = heapq.heappop(heap)
            y, right = heapq.heappop(heap)
            merged = left + right
            widths[merged] += 1
            heapq.heappush(heap, (x + y, merged))
        if widths.max(initial=0) <= 12:
            return widths
        floor *= 2


def encode(values):
    # 0..15 直接编码。较大的值保留高四位和数量级，低位原样附在前缀后。
    counts = np.bincount(values)
    raw = np.arange(len(counts))
    extra = np.maximum(0, np.frexp(raw)[1] - 4).astype(np.int64)
    group = (raw >> extra) + 8 * extra
    widths = huffman_widths(np.bincount(group, weights=counts))
    lookup = np.zeros(TABLE_SIZE, dtype="<u4")
    codes = np.zeros(len(widths), dtype=np.int64)
    cursor = 0
    for symbol in np.argsort(widths, kind="stable"):
        width = int(widths[symbol])
        if not width:
            continue
        code = int(f"{cursor:012b}"[::-1], 2)
        codes[symbol] = code
        suffix = max(0, symbol // 8 - 1)
        base = (symbol - 8 * suffix) << suffix
        lookup[code::1 << width] = (base << 10) | (suffix << 5) | width
        cursor += 1 << (12 - width)
    bits = widths[group]
    words = codes[group] | ((raw & ((1 << extra) - 1)) << bits)
    return lookup, words[values], (bits + extra)[values]


def order_children(chars, offsets, step):
    """按全局后继频率编号，再在每个前缀下排序。每块第一项存绝对编号。"""
    frequency = np.bincount(chars, minlength=INDEX_SIZE)
    ids = np.empty(INDEX_SIZE, dtype="<u2")
    ids[np.argsort(-frequency, kind="stable")] = np.arange(INDEX_SIZE)
    parents = np.repeat(np.arange(len(offsets) - 1), np.diff(offsets))
    order = np.argsort((parents << 16) | ids[chars], kind="stable")
    numbers = ids[chars[order]].astype(np.int64)
    starts = np.flatnonzero((np.arange(len(chars)) - offsets[parents]) % step == 0)
    gaps = np.diff(numbers, prepend=-1) - 1
    gaps[starts] = numbers[starts]
    return ids, order, parents, numbers, starts, gaps


def write_model(path: Path, keys: np.ndarray, scores: np.ndarray) -> None:
    pair_start, triple_start = keys.searchsorted([2**16, 2**32])
    pairs = keys[pair_start:triple_start]
    triples = keys[triple_start:]
    pair_offsets = np.searchsorted(pairs >> 16, np.arange(INDEX_SIZE))
    pair_map, order, _, pair_ids, starts, pair_gaps = order_children(pairs & 65535, pair_offsets, 8)

    # 三元组随所属二元组一起移动，然后在各自的子表内重新排序。
    old_offsets = np.searchsorted(triples >> 16, pairs)
    counts = np.diff(old_offsets, append=len(triples))[order]
    offsets = np.r_[0, counts.cumsum()]
    source = np.arange(len(triples)) + np.repeat(old_offsets[order] - offsets[:-1], counts)
    triple_map, perm, parents, ids, blocks, gaps = order_children(triples[source] & 65535, offsets, 16)
    pair_scores = scores[pair_start:triple_start].astype(np.int64)[order]
    triple_scores = scores[triple_start:][source[perm]].astype(np.int64)
    pair_min = int(pair_scores.min(initial=0))
    triple_min = int(triple_scores.min(initial=0))
    gap_table, gap_code, gap_bits = encode(gaps)
    score_table, score_code, score_bits = encode(triple_scores - triple_min)
    ends = np.r_[0, (gap_bits + score_bits).cumsum()]

    # 长子表用 8 位记录额外块数，每个额外块保存 16 位首字编号和 16 位相对位移。
    indexed = counts > 16
    extra_blocks = np.maximum(0, (counts - 1) // 16)
    header_bits = np.where(indexed, 8 + 32 * extra_blocks, 0)
    lengths = np.diff(ends[offsets]) + header_bits
    extra = blocks[blocks != offsets[parents[blocks]]]
    owners = parents[extra]
    relative = ends[extra] - ends[offsets[owners]]
    if np.any(extra_blocks > 255) or np.any(relative > 65535):
        raise ValueError("三元组子表超出分块索引范围")

    pair_gap_table, pair_gap_code, pair_gap_bits = encode(pair_gaps)
    pair_score_table, pair_score_code, pair_score_bits = encode(pair_scores - pair_min)
    length_table, length_code, length_bits = encode((lengths << 1) | indexed)
    pair_bits = pair_gap_bits + pair_score_bits + length_bits
    positions = np.r_[0, (pair_bits + lengths).cumsum()]
    if positions[-1] >= 2**32:
        raise ValueError("整句重排码流超出 32 位偏移范围")
    # 末尾留足 Lua 从任意位偏移读取一个 64 位窗口的空间。
    payload = np.zeros(positions[-1] // 32 + 3, dtype="<u4")

    def put(locations, words):
        indices = locations // 32
        shift = locations % 32
        np.bitwise_or.at(payload, indices, (words << shift).astype("<u4"))
        np.bitwise_or.at(payload, indices + 1, (words >> (32 - shift)).astype("<u4"))

    put(positions[:-1], pair_gap_code)
    put(positions[:-1] + pair_gap_bits, pair_score_code)
    put(positions[:-1] + pair_gap_bits + pair_score_bits, length_code)
    origins = positions[:-1] + pair_bits
    put(origins[indexed], extra_blocks[indexed])
    slot = (extra - offsets[owners]) // 16 - 1
    put(origins[owners] + 8 + 32 * slot, ids[extra] | (relative << 16))
    locations = ends[:-1] + (origins + header_bits - ends[offsets[:-1]])[parents]
    put(locations, gap_code)
    put(locations + gap_bits, score_code)

    index = np.zeros(INDEX_SIZE, dtype=INDEX_DTYPE)
    index["score"][keys[:pair_start]] = scores[:pair_start]
    index["offset"] = np.searchsorted(starts, pair_offsets)
    records = np.zeros(len(starts) + 1, dtype=BLOCK_DTYPE)
    boundaries = np.r_[starts, len(pairs)]
    records["last"][:-1] = pair_ids[boundaries[1:] - 1]
    records["bit"] = positions[boundaries]
    with path.open("xb") as output:
        output.write(HEADER.pack(MAGIC, len(starts), len(payload), pair_min, triple_min))
        for array in (index, pair_map, triple_map, gap_table, score_table, pair_gap_table,
                      pair_score_table, length_table, records, payload):
            array.tofile(output)
    print(f"单字 {pair_start:,}，二元 {len(pairs):,}，三元 {len(triples):,}")


def positive_triples(path: Path) -> np.ndarray:
    """按块遍历压缩索引，恢复 compact.py 所需的有序正分三元键。"""
    with path.open("rb") as stream:
        header = stream.read(HEADER.size)
        if len(header) != HEADER.size:
            raise ValueError(f"整句重排模型头无效 {path}")
        magic, count, size, _, triple_min = HEADER.unpack(header)
        expected = (HEADER.size + INDEX_SIZE * (INDEX_DTYPE.itemsize + 4) + 5 * TABLE_SIZE * 4
                    + (count + 1) * BLOCK_DTYPE.itemsize + size * 4)
        if magic != MAGIC or size < 3 or path.stat().st_size != expected:
            raise ValueError(f"整句重排模型长度无效 {path}")
        index = np.fromfile(stream, INDEX_DTYPE, INDEX_SIZE)
        maps = np.fromfile(stream, "<u2", 2 * INDEX_SIZE).reshape(2, INDEX_SIZE)
        tables = np.fromfile(stream, "<u4", 5 * TABLE_SIZE).reshape(5, TABLE_SIZE)
        records = np.fromfile(stream, BLOCK_DTYPE, count + 1)
        data = stream.read()

    offsets = index["offset"].astype(np.int64)
    positions = records["bit"].astype(np.int64)
    if (offsets[0] or offsets[-1] != count or np.any(np.diff(offsets) < 0)
            or positions[0] or positions[-1] // 32 + 3 != size or np.any(np.diff(positions) <= 0)
            or np.any(np.sort(maps) != np.arange(INDEX_SIZE))):
        raise ValueError(f"整句重排模型索引无效 {path}")
    second, third = np.argsort(maps).tolist()
    gap, score, pair_gap, pair_score, length = tables.tolist()
    read = struct.Struct("<I").unpack_from

    def decode(pos, table):
        bits = read(data, pos >> 3)[0] >> (pos & 7)
        entry = table[bits & 4095]
        width = entry & 31
        extra = (entry >> 5) & 31
        if not width:
            raise ValueError(f"整句重排模型码字无效 {path}")
        if width + extra > 25:
            bits = struct.unpack_from("<Q", data, pos >> 3)[0] >> (pos & 7)
        return pos + width + extra, (entry >> 10) + ((bits >> width) & ((1 << extra) - 1))

    def keys():
        first_chars = np.repeat(np.arange(INDEX_SIZE - 1), np.diff(offsets))
        for block, first in enumerate(first_chars):
            pos = int(positions[block])
            limit = int(positions[block + 1])
            pair_id = -1
            while pos < limit:
                pos, delta = decode(pos, pair_gap)
                pair_id += delta + 1
                prefix = (int(first) << 32) | (second[pair_id] << 16)
                pos, _ = decode(pos, pair_score)
                pos, encoded = decode(pos, length)
                end = pos + (encoded >> 1)
                if encoded & 1:
                    blocks = (read(data, pos >> 3)[0] >> (pos & 7)) & 255
                    pos += 8 + 32 * blocks
                if end > limit:
                    raise ValueError(f"整句重排模型子表越界 {path}")
                item = 0
                while pos < end:
                    if item % 16 == 0:
                        triple_id = -1
                    pos, delta = decode(pos, gap)
                    triple_id += delta + 1
                    pos, value = decode(pos, score)
                    if value + triple_min > 0:
                        yield prefix | third[triple_id]
                    item += 1
                if pos != end:
                    raise ValueError(f"整句重排模型子表长度无效 {path}")

    try:
        triples = np.fromiter(keys(), dtype=np.uint64)
    except (IndexError, struct.error) as exc:
        raise ValueError(f"整句重排模型数据无效 {path}") from exc
    triples.sort()
    return triples
