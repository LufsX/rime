#!/usr/bin/env python3
"""从上游拉取基础单字表（8105）、Emoji 词表与萌娘百科词条至工作目录。"""
from __future__ import annotations

import os
import re

import requests

from common import ROOT, build_dict_header, extract_version, read_dict, write_dict

workDir = os.environ.get("RIME_UPDATE_ROOT") or ROOT

# iDvel/rime-ice 基础数据同步（词典头部由 common.build_dict_header 统一重写，不沿用上游注释）
update_url = {
    os.path.join("dicts", "base_chars.dict.yaml"): "https://github.com/iDvel/rime-ice/raw/main/cn_dicts/8105.dict.yaml",
    os.path.join("opencc", "emoji_word.txt"): "https://github.com/iDvel/rime-ice/raw/main/opencc/emoji.txt",
}

# 萌娘百科词库更新（写入 extra_acg.dict.yaml，随后由 fetch_sogou.py 增量并入东方词条）
moegirl_github_api = "https://api.github.com/repos/outloudvi/mw2fcitx/releases/latest"
acg_dict_path = os.path.join("dicts", "extra_acg.dict.yaml")


def _get(url: str, *, timeout: int) -> requests.Response:
    response = requests.get(url, timeout=timeout)
    response.raise_for_status()
    if not 200 <= response.status_code < 300:
        raise requests.HTTPError(f"unexpected HTTP status {response.status_code} for {url}")
    return response


def main() -> int:
    errors: list[str] = []

    for path, link in update_url.items():
        try:
            response = _get(link, timeout=30)
            out_path = os.path.join(workDir, path)
            with open(out_path, "wb") as f:
                f.write(response.content)
            if path.endswith(".dict.yaml"):
                stem = os.path.basename(path).removesuffix(".dict.yaml")
                hdr, entries = read_dict(out_path)
                write_dict(out_path, build_dict_header(stem, extract_version(hdr)), entries, sort=True)
            print(f"[Dict] Update {path} successful")
        except Exception as exc:
            message = f"[Dict] {path} error: {exc}"
            errors.append(message)
            print(message)

    try:
        response = _get(moegirl_github_api, timeout=30)
        asset = next(
            (item for item in response.json()["assets"] if item["name"] == "moegirl.dict.yaml"),
            None,
        )
        if asset is None:
            raise ValueError("release does not contain moegirl.dict.yaml")

        moegirl_response = _get(asset["browser_download_url"], timeout=60)
        body = moegirl_response.content.decode("utf-8", errors="ignore")
        out_path = os.path.join(workDir, acg_dict_path)
        existing_entries = read_dict(out_path)[1] if os.path.exists(out_path) else []
        # 仅从上游增量吸收 ≤4 字词条（萌娘百科 5 字词含大量未清洗条目名），同时保留仓内精选长词
        incoming_header: list[str] = []
        incoming_entries: list[tuple[str, str, int | None]] = []
        in_body = False
        for line in body.splitlines():
            if not in_body:
                incoming_header.append(line)
                if line.strip() == "...":
                    in_body = True
                continue
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) >= 2 and 2 <= len(parts[0].strip()) <= 4:
                wt = int(parts[2]) if len(parts) >= 3 and parts[2].strip().isdigit() else None
                incoming_entries.append((parts[0].strip(), parts[1].strip(), wt))
        header = build_dict_header("extra_acg", extract_version(incoming_header))
        write_dict(out_path, header, existing_entries + incoming_entries, sort=True)
        print(f"[Dict] Update {acg_dict_path} successful (incremental)")
    except Exception as exc:
        message = f"[Dict] {acg_dict_path} error: {exc}"
        errors.append(message)
        print(message)

    # 去除 opencc/emoji_word.txt 非中文字符
    pattern = re.compile(r"^[\u4e00-\u9fa5]+$")
    emoji_path = os.path.join(workDir, "opencc", "emoji_word.txt")
    try:
        with open(emoji_path, "r", encoding="utf-8") as f:
            text = f.read()

        with open(emoji_path, "w", encoding="utf-8", newline="\n") as out_file:
            for line in text.split("\n"):
                if line:
                    parts = line.split("\t")
                    if pattern.match(parts[0]):
                        out_file.write(line + "\n")
        print("[Emoji](OpenCC) Clear non-Chinese characters successfully")
    except Exception as exc:
        message = f"[Emoji](OpenCC) cleanup error: {exc}"
        errors.append(message)
        print(message)

    if errors:
        print(f"[Dict] Upstream update failed with {len(errors)} error(s)")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
