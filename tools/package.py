#!/usr/bin/env python3
"""一键打包可部署的 Rime 发行压缩包至 dist/ 目录（默认命名：Rime-日期-时间.zip）。

用法：
  python3 tools/package.py
  python3 tools/package.py --name Rime-custom
"""
from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path
import re
import sys
import tempfile
import zipfile

TOOLS_DIR = Path(__file__).resolve().parent
ROOT = TOOLS_DIR.parent
DIST_DIR = ROOT / "dist"

ROOT_FILES = (
    "custom_phrase.txt",
    "default.yaml",
    "extended.dict.yaml",
    "lufs_symbols.yaml",
    "lufs_pinyin.schema.yaml",
    "lufs_flypy.schema.yaml",
    "lufs_mspy.schema.yaml",
    "lufs_dpy.schema.yaml",
    "lufs_pyjj.schema.yaml",
    "squirrel.yaml",
    "weasel.yaml",
    "predict.db",
    "qwen-zh-hans.gram",
    "lua/sentence_rank.bin",
    "LICENSE",
    "README.md",
)


def collect_release_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for name in ROOT_FILES:
        path = root / name
        if not path.is_file() or path.stat().st_size == 0:
            raise FileNotFoundError(f"缺少或为空的必需文件: {name}")
        files.append(path)

    dict_files = sorted((root / "dicts").glob("*.dict.yaml"))
    if not dict_files:
        raise FileNotFoundError("dicts/ 下未找到任何 *.dict.yaml")
    files.extend(dict_files)

    # 校验 extended.dict.yaml 引用的分库均存在
    ext_txt = (root / "extended.dict.yaml").read_text(encoding="utf-8")
    in_tables = False
    dict_stems = {p.name[:-len(".dict.yaml")] for p in dict_files}
    for line in ext_txt.splitlines():
        s = line.strip()
        if s == "import_tables:":
            in_tables = True
            continue
        if in_tables:
            if s.startswith("- "):
                ref = s[2:].split("#", 1)[0].strip().removeprefix("dicts/")
                if ref not in dict_stems:
                    raise FileNotFoundError(f"extended.dict.yaml 引用了不存在的分库: {ref}")
            elif s and not s.startswith("#"):
                in_tables = False

    lua_files = sorted(p for p in (root / "lua").rglob("*.lua") if p.is_file())
    if not lua_files:
        raise FileNotFoundError("lua/ 下未找到任何 *.lua")
    files.extend(lua_files)

    # 校验所有 schema 引用的 *lua 模块均存在
    lua_modules = {p.relative_to(root / "lua").with_suffix("").as_posix().replace("/", ".") for p in lua_files}
    for schema_name in ROOT_FILES:
        if not schema_name.endswith(".schema.yaml"):
            continue
        txt = (root / schema_name).read_text(encoding="utf-8")
        for m in re.finditer(r"@\*([A-Za-z0-9_.]+)", txt):
            mod = m.group(1)
            if mod not in lua_modules:
                raise FileNotFoundError(f"{schema_name} 引用了不存在的 Lua 模块: *{mod}")

    opencc_files = sorted(
        p for p in (root / "opencc").iterdir()
        if p.is_file() and not p.name.startswith(".") and p.suffix in {".json", ".txt", ".ocd2", ".ocd"}
    )
    if not opencc_files:
        raise FileNotFoundError("opencc/ 下未找到配置文件")
    files.extend(opencc_files)

    # 安全断言：绝不混入个人覆写、用户词典或构建缓存
    for p in files:
        rel = p.relative_to(root).as_posix()
        if rel.endswith(".custom.yaml") or ".userdb" in rel or rel.startswith(("build/", "tools/", "dist/")):
            raise RuntimeError(f"禁止打包本地私有或缓存文件: {rel}")

    return files


def build_package(root: Path, out_path: Path, compresslevel: int = 6) -> tuple[int, int]:
    files = collect_release_files(root)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    dirs_added: set[str] = set()
    with tempfile.NamedTemporaryFile(prefix=".pkg-", suffix=".zip", dir=out_path.parent, delete=False) as tf:
        tmp_zip = Path(tf.name)

    try:
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=compresslevel) as zf:
            for path in files:
                rel = path.relative_to(root)
                parent = rel.parent
                chain = []
                while str(parent) != ".":
                    chain.append(parent.as_posix() + "/")
                    parent = parent.parent
                for d in reversed(chain):
                    if d not in dirs_added:
                        zf.writestr(d, b"")
                        dirs_added.add(d)
                zf.write(path, arcname=rel.as_posix())
        tmp_zip.replace(out_path)
    except Exception:
        tmp_zip.unlink(missing_ok=True)
        raise

    return len(files), out_path.stat().st_size


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--name",
        help="自定义包名（不含或含 .zip 均可；默认 Rime-YYYYMMDD-HHMMSS.zip）",
    )
    parser.add_argument(
        "-o",
        "--out-dir",
        type=Path,
        default=DIST_DIR,
        help="输出目录（默认 dist/）",
    )
    parser.add_argument(
        "--level",
        type=int,
        default=6,
        choices=range(0, 10),
        help="ZIP 压缩等级 0..9（默认 6）",
    )
    args = parser.parse_args()

    if args.name:
        filename = args.name if args.name.endswith(".zip") else f"{args.name}.zip"
    else:
        filename = f"Rime-{datetime.now().strftime('%Y%m%d-%H%M%S')}.zip"

    out_path = args.out_dir / filename
    count, size_bytes = build_package(ROOT, out_path, compresslevel=args.level)
    size_mib = size_bytes / (1024 * 1024)
    rel_out = out_path.relative_to(ROOT) if out_path.is_relative_to(ROOT) else out_path
    print(f"[package] {rel_out} ({count} files, {size_mib:.2f} MiB)", flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"[package] ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
