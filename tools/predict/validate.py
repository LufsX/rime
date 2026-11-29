#!/usr/bin/env python3
"""Check predict.db / TSV invariants and report post-commit coverage."""

import argparse
from collections import defaultdict
import gzip
from pathlib import Path
import subprocess

from build import DEFAULT_TSV, HAN, LEGACY, MAX_CANDIDATES, MAX_CONTEXT, OUTPUT, ROOT, read_dict


DUMP_PREDICT = ROOT / "tools/.cache/native_predict/dump_predict"

DAILY = """
西安 今天 明天 你好 我们 到了 到家 我想 下班 地铁 不喜欢 快递 想吃 麻辣烫 按摩 嘉兴 网约车 拼多多
我喜欢 你真好 四级 早饭 螺蛳粉 早上好 你在哪 什么时候 我在西安 给我发个消息
""".split()
FOLLOWUPS = """
有机会 今天下午 感觉怎么样 需要帮忙 方便吗 最近怎么样 订机票 换个时间 线上会议 去机场 我没听清 火车晚点
微信支付 学习计划 拿到了 要迟到了 超市买菜 约个时间 我在楼下 坐高铁 到了跟我说 看一下文档 能不能改期 下载好了
手机没电 不太舒服 外卖还没到 忘记密码 路上小心 重新来一次 火锅店
""".split()
SLANG = """
笑死 笑死我了 叮咚鸡 大狗叫 破防 绷不住 抽象 救命 家人们 遥遥 汗流 哈基米 显眼包 情绪价值 班味 搭子
已读 摸鱼 摆烂 内卷 社死 上头 下头 真香 原神 尊嘟 已老实 主打一个
""".split()
EVERYDAY_EXTRA = "小红书 美团 喝水 洗澡 信号 发一下 好困 太好了 早点睡 晚饭 衣服 鞋子".split()
FORBIDDEN = {
    "昱": {"泉", "珩", "德"},
    "窣": {"堵", "都", "罗"},
    "侣": {"之间", "行"},
    "吗": {"啡"},
    "吧": {"友"},
    "呢": {"喃"},
    "怎么": {"看待", "评价"},
    "几点": {"建议", "思考"},
    "好的": {"人", "话", "地方"},
    "不太舒服": {"多喝热水", "注意休息"},
    "但是": {"不过", "可是", "然而"},
    "共享屏幕": {"共享"},
    "微信": {"公"},
    "火锅": {"底"},
}


def load_tsv(path: Path) -> dict[str, list[str]]:
    grouped: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        key, text, raw_weight = line.split("\t")
        assert HAN.fullmatch(key) and len(key) <= MAX_CONTEXT, line
        assert HAN.fullmatch(text) and len(text) <= 6, line
        grouped[key].append((int(raw_weight), text))
    rows: dict[str, list[str]] = {}
    for key, items in grouped.items():
        weights = [w for w, _ in items]
        assert weights == sorted(weights, reverse=True), (key, items)
        texts = [t for _, t in items]
        assert 1 <= len(texts) <= MAX_CANDIDATES, (key, texts)
        assert len(texts) == len(set(texts)), (key, texts)
        rows[key] = texts
    return rows


def verify_db_roundtrip(db_path: Path, tsv_path: Path, dump_bin: Path) -> None:
    expected = tsv_path.read_text(encoding="utf-8")
    keys = []
    seen = set()
    for line in expected.splitlines():
        key = line.split("\t", 1)[0]
        if key not in seen:
            seen.add(key)
            keys.append(key)
    proc = subprocess.run(
        [str(dump_bin), str(db_path)],
        input=("\n".join(keys) + "\n").encode("utf-8"),
        capture_output=True,
        check=True,
    )
    actual = proc.stdout.decode("utf-8")
    assert actual == expected, "predict.db round-trip mismatch against TSV"
    print(f"Binary predict.db round-trip verified ({len(keys):,} keys, {db_path.stat().st_size:,} bytes)")


def coverage(label, keys, rows, legacy):
    old = sum(key in legacy for key in keys)
    exact = sum(key in rows for key in keys)
    total = len(keys)
    print(f"{label}: legacy exact {old}/{total}, new exact {exact}/{total}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tsv", default=DEFAULT_TSV, type=Path)
    parser.add_argument("--db", default=OUTPUT, type=Path)
    parser.add_argument("--dump-predict", default=DUMP_PREDICT, type=Path)
    parser.add_argument("--report-only", action="store_true", help="report a source ablation without release assertions")
    args = parser.parse_args()

    with gzip.open(LEGACY, "rt", encoding="utf-8") as source:
        legacy = {line.split("\t", 1)[0] for line in source}
    rows = load_tsv(args.tsv)
    print(f"{len(rows):,} contexts, {sum(map(len, rows.values())):,} candidates")
    general = read_dict("base_core") + read_dict("ext_common")
    common = sorted(general, key=lambda word: (-general[word], word))
    for label, keys in (
        ("Daily", DAILY),
        ("Follow-ups", FOLLOWUPS),
        ("Trending / slang", SLANG),
        ("General top 1,000", common[:1000]),
        ("General top 5,000", common[:5000]),
        ("General top 10,000", common[:10000]),
    ):
        coverage(label, keys, rows, legacy)
    if args.report_only:
        return

    assert all(key in rows for key in DAILY + FOLLOWUPS + EVERYDAY_EXTRA + SLANG)
    assert sum(word in rows for word in common[:10000]) >= 9500
    assert rows["西安"] == ["旅游", "的天气", "地铁", "城墙"]
    assert "的" in rows["重要"] and "的" in rows["可爱"] and "的" in rows["不同"]
    assert "地" in rows["静静"] and "地" in rows["慢慢"]
    assert "得" in rows["觉"]
    assert "的" not in rows["你好"] and "的" not in rows["今天"] and "的" not in rows["下班"]
    assert rows["我在西安"][0] == "等你"
    assert rows["去西安"][0] == "旅游"
    assert rows["知识产"] == ["权"]
    assert rows["笑死"][0] == "我了"
    assert rows["叮咚鸡"][0] == "大狗叫"
    for key, blocked in FORBIDDEN.items():
        assert not blocked.intersection(rows.get(key, [])), (key, rows.get(key))
    total_cands = sum(len(v) for v in rows.values())
    single_cands = sum(1 for v in rows.values() for c in v if len(c) == 1)
    de_rows = sum(1 for v in rows.values() if "的" in v)
    di_rows = sum(1 for v in rows.values() if "地" in v)
    de2_rows = sum(1 for v in rows.values() if "得" in v)
    ddd_rows = sum(1 for v in rows.values() if any(p in v for p in ("的", "地", "得")))
    print(
        f"Quality stats: single-char={single_cands}/{total_cands} ({single_cands/total_cands:.1%}), "
        f"的={de_rows} 地={di_rows} 得={de2_rows} (any={ddd_rows}/{len(rows)} {ddd_rows/len(rows):.1%})"
    )
    assert 0.03 <= ddd_rows / len(rows) <= 0.35, f"Unbalanced 的/地/得 ratio: {ddd_rows}/{len(rows)}"
    assert single_cands / total_cands < 0.25, f"Too many single-char candidates: {single_cands}/{total_cands}"
    if args.db.is_file() and args.dump_predict.is_file():
        verify_db_roundtrip(args.db, args.tsv, args.dump_predict)
    print("Release assertions passed")


if __name__ == "__main__":
    main()
