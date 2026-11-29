#!/usr/bin/env python3
"""由 opencc/emoji_word.txt 本地生成 dicts/extra_emoji.dict.yaml 触发补全短词。"""
from __future__ import annotations

import datetime
import os
import re

from pypinyin import Style, pinyin

from common import ROOT, build_dict_header, entry_sort_key, norm_pinyin

workDir = os.environ.get("RIME_UPDATE_ROOT") or ROOT
pattern = re.compile(r"^[\u4e00-\u9fa5]{2,5}$")

with open(os.path.join(workDir, "opencc", "emoji_word.txt"), "r", encoding="utf-8") as f:
    lines = f.read().split("\n")


def _norm_py(py_list):
    return norm_pinyin(" ".join(p[0] for p in py_list))


def generate_dict_content() -> str:
    header = "\n".join(build_dict_header("extra_emoji", datetime.date.today().isoformat()))
    entries = []
    seen = set()
    for line in lines:
        if line:
            parts = line.split("\t")
            name = parts[0].strip().split(" ")[-1]
            if pattern.match(name) and name not in seen:
                seen.add(name)
                pinyin_name = _norm_py(pinyin(name, style=Style.NORMAL, v_to_u=False))
                entries.append((name, pinyin_name, None))
    entries.sort(key=entry_sort_key)
    return header + "\n\n" + "".join(f"{name}\t{py}\n" for name, py, _ in entries)


def _strip_version(s: str) -> str:
    return "\n".join(line for line in s.splitlines() if not line.startswith("version:"))


sorted_content = generate_dict_content()
dict_path = os.path.join(workDir, "dicts", "extra_emoji.dict.yaml")
existing_content = open(dict_path, "r", encoding="utf-8").read() if os.path.exists(dict_path) else ""

if _strip_version(sorted_content) != _strip_version(existing_content):
    with open(dict_path, "w", encoding="utf-8", newline="\n") as outFile:
        outFile.write(sorted_content)
    print("[Emoji] Emoji to dictionary successfully")
else:
    print("[Emoji] No changes detected, version not updated")
