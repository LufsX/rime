#!/usr/bin/env python3
"""Comprehensive multi-dimensional Rime IME benchmark & regression runner for LufsX/rime.

Covers:
  - Sentence/phrase categories (daily chat, homophones, fuzzy stress,
    polyphones, modern life, CS/AI tech, finance/law, medical, idioms/typos,
    poetry/culture, long sentences, plus multi-genre article passages)
  - Jianpin / retroflex-jianpin abbreviation (30 cases, Top-1 & Top-4 first-page recall)
  - Multi-turn contextual collocation (25 cases, real commit + follow-up decode)
  - Official librime-predict smoke (10 cases) & 6-point interactive controls regression
  - Lua (date/time/datetime/timestamp), Unicode (U4e2d), symbols (/xl), Emoji OpenCC, Traditionalization (s2t)
  - Defaults to lufs_pinyin only; --all-schemas runs all five schemas + Fuzzy Pinyin mode
  - Metrics: Sentence Top-1 Exact, Character Accuracy (1 - CER), dictionary word-hit rate,
    1-edit miss count, Mean & P95 decode latency (ms), optional A/B comparison (--compare-gram) and JSON export.
"""
from __future__ import annotations

import argparse
import collections
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

BENCH_DIR = Path(__file__).resolve().parent
TOOLS_DIR = BENCH_DIR.parent
ROOT = TOOLS_DIR.parent
sys.path.insert(0, str(TOOLS_DIR / "dict"))
import common as util

SQUIRREL_APP = Path("/Library/Input Methods/Squirrel.app")
RIME_DEPLOYER = SQUIRREL_APP / "Contents/MacOS/rime_deployer"
SQUIRREL_SHARED = SQUIRREL_APP / "Contents/SharedSupport"
LIBRIME_DIR = SQUIRREL_APP / "Contents/Frameworks"
LIBRIME_DYLIB = LIBRIME_DIR / "librime.1.dylib"

PROBE_SRC = BENCH_DIR / "rime_probe.c"
PROBE_BIN = TOOLS_DIR / ".cache/bench/rime_probe"
CASES_TSV = BENCH_DIR / "cases.tsv"

ALL_SCHEMAS = ("lufs_pinyin", "lufs_flypy", "lufs_mspy", "lufs_dpy", "lufs_pyjj")
DOUBLE_PINYIN_SCHEMAS = ("lufs_flypy", "lufs_mspy", "lufs_dpy", "lufs_pyjj")
FUZZY_SCHEMAS = ("lufs_pinyin", "lufs_flypy")
FUZZY_RULES = {
    "an-ang": ("derive/([^iu])([a])n$/$1$2ng/", "derive/([^iu])([a])ng$/$1$2n/"),
    "en-eng": ("derive/([e])n$/$1ng/", "derive/([e])ng$/$1n/"),
    "in-ing": ("derive/([i])n$/$1ng/", "derive/([i])ng$/$1n/"),
    "z-zh": ("derive/^([z])h/$1/", "derive/^([z])([^h])/$1h$2/"),
    "c-ch": ("derive/^([c])h/$1/", "derive/^([c])([^h])/$1h$2/"),
    "s-sh": ("derive/^([s])h/$1/", "derive/^([s])([^h])/$1h$2/"),
    "n-l": ("derive/^l/n/", "derive/^n/l/"),
    "l-r": ("derive/^r/l/",),
    "y-r": ("derive/^r/y/",),
    "hu-fu": ("derive/^hu$/fu/", "derive/^fu$/hu/"),
    "ian-iang": ("derive/([i])an$/$1ang/", "derive/([i])ang$/$1an/"),
    "uan-uang": ("derive/([u])an$/$1ang/", "derive/([u])ang$/$1an/"),
    "hui-fei": ("derive/^hui$/fei/", "derive/^fei$/hui/"),
    "huang-wang": ("derive/^huang$/wang/", "derive/^wang$/huang/"),
    "eng-ong": ("derive/^([bpmfw])eng$/$1ong/",),
}
FUZZY_GROUPS = {
    "nasal": ("an-ang", "en-eng", "in-ing"),
    "retroflex": ("z-zh", "c-ch", "s-sh"),
    "initials": ("n-l", "l-r", "y-r", "hu-fu"),
    "vowels": ("ian-iang", "uan-uang"),
    "regional": ("hui-fei", "huang-wang", "eng-ong"),
    "all": tuple(FUZZY_RULES),
}


@dataclass
class Case:
    category: str
    mode: str
    ctx_pinyin: str
    ctx_text: str
    pinyin: str
    expected: str
    line_no: int


def ensure_probe() -> Path:
    PROBE_BIN.parent.mkdir(parents=True, exist_ok=True)
    if PROBE_BIN.is_file() and PROBE_BIN.stat().st_mtime >= PROBE_SRC.stat().st_mtime:
        return PROBE_BIN
    if not LIBRIME_DYLIB.is_file():
        raise SystemExit(f"Squirrel librime not found at {LIBRIME_DYLIB}")
    cmd = [
        "cc", "-O2", "-Wall", "-Wextra",
        "-I", str(BENCH_DIR),
        str(PROBE_SRC),
        str(LIBRIME_DYLIB),
        f"-Wl,-rpath,{LIBRIME_DIR}",
        "-o", str(PROBE_BIN),
    ]
    subprocess.run(cmd, check=True)
    return PROBE_BIN


def load_cases(path: Path) -> list[Case]:
    cases: list[Case] = []
    for idx, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = raw.split("\t")
        if len(parts) != 6:
            raise SystemExit(f"{path}:{idx}: expected 6 tab-separated columns, got {len(parts)}: {raw!r}")
        cases.append(Case(*parts, line_no=idx))
    return cases


def validate_cases_pinyin(cases: list[Case]) -> list[str]:
    """Verify every Chinese character in sentence/phrase/contextual cases matches a valid reading in base_chars."""
    char_pys: dict[str, set[str]] = collections.defaultdict(set)
    for w, py, _ in util.read_dict(str(ROOT / "dicts/base_chars.dict.yaml"))[1]:
        char_pys[w].add(py)

    errors: list[str] = []
    for c in cases:
        pairs = []
        if c.mode in ("sentence", "phrase"):
            pairs.append((c.expected, c.pinyin))
        elif c.mode == "contextual":
            pairs.append((c.ctx_text, c.ctx_pinyin))
            pairs.append((c.expected, c.pinyin))
        for text, py_str in pairs:
            syls = py_str.split()
            if len(syls) != len(text):
                errors.append(f"L{c.line_no} [{c.category}] len mismatch: {text!r} ({len(text)}) vs {py_str!r} ({len(syls)})")
                continue
            for ch, syl in zip(text, syls):
                valid = char_pys.get(ch, set())
                if syl not in valid:
                    errors.append(f"L{c.line_no} [{c.category}] char {ch!r} reading {syl!r} not in base_chars {sorted(valid)} ({text})")
    return errors


def load_schema_encoder(schema_id: str):
    """Parse double-pinyin speller algebra directly from <schema_id>.schema.yaml."""
    if schema_id == "lufs_pinyin":
        return lambda py_spaced: py_spaced.replace(" ", "")

    txt = (ROOT / f"{schema_id}.schema.yaml").read_text(encoding="utf-8")
    # Parse only the speller.algebra section (up to translator:)
    m_alg = re.search(r"speller:\s*\n(.*?)(?:\ntranslator:|\Z)", txt, re.S)
    assert m_alg, f"No speller section found in {schema_id}.schema.yaml"
    alg = m_alg.group(1)

    rules: list[tuple[str, str, str]] = []
    for line in alg.splitlines():
        s = line.strip()
        if s.startswith("#") or not s.startswith("- "):
            continue
        # Include zero-initial doubling derive rules (e.g. mspy: an->aan->aj, ou->oou->ob)
        m_dr = re.match(r"-\s*derive/(\^\[aoe\][^/]+)/([^/]*)/", s)
        if m_dr:
            pat = m_dr.group(1)
            rep = re.sub(r"\$(\d)", r"\\g<\1>", m_dr.group(2))
            rules.append(("xform", pat, rep))
            continue
        m_xf = re.match(r"-\s*xform/([^/]+)/([^/]*)/", s)
        if m_xf:
            pat = m_xf.group(1)
            rep = re.sub(r"\$(\d)", r"\\g<\1>", m_xf.group(2))
            rules.append(("xform", pat, rep))
            continue
        m_xl = re.match(r"-\s*xlit/([^/]+)/([^/]+)/", s)
        if m_xl:
            rules.append(("xlit", m_xl.group(1), m_xl.group(2)))

    def encode(py_spaced: str) -> str:
        out = []
        for syl in py_spaced.split():
            cur = syl
            for kind, a, b in rules:
                if kind == "xform":
                    cur = re.sub(a, b, cur)
                else:
                    cur = cur.translate(str.maketrans(a, b))
            out.append(cur)
        return "".join(out)

    return encode


def levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * len(b)
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
        prev = cur
    return prev[-1]


def build_temp_user_dir(
    td: Path,
    gram_path: Path,
    fuzzy_rules: tuple[str, ...] = (),
    schemas: tuple[str, ...] = ("lufs_pinyin",),
) -> tuple[bool, list[str]]:
    for name in (
        "default.yaml", "extended.dict.yaml", "lufs_symbols.yaml", "custom_phrase.txt",
        "lufs_flypy.schema.yaml", "lufs_pinyin.schema.yaml", "lufs_mspy.schema.yaml",
        "lufs_dpy.schema.yaml", "lufs_pyjj.schema.yaml", "predict.db",
    ):
        shutil.copy2(ROOT / name, td / name)
    shutil.copy2(gram_path, td / "qwen-zh-hans.gram")
    for d in ("dicts", "lua", "opencc"):
        shutil.copytree(ROOT / d, td / d)

    # 只部署本次要评的方案，其余在临时 default.yaml 里注释掉，避免白编译棱镜
    dy = (td / "default.yaml").read_text(encoding="utf-8")
    for sid in ALL_SCHEMAS:
        if sid not in schemas:
            dy = dy.replace(f"- schema: {sid} ", f"# - schema: {sid} ")
    (td / "default.yaml").write_text(dy, encoding="utf-8")

    for schema in FUZZY_SCHEMAS:
        if schema not in schemas:
            continue
        rules = [
            derive
            for pair in fuzzy_rules
            if pair != "uan-uang" or schema == "lufs_pinyin"
            for derive in FUZZY_RULES[pair]
        ]
        if rules:
            patch = "patch:\n" + "".join(
                f"  speller/algebra/@before {index}: {derive}\n" for index, derive in enumerate(rules)
            )
            (td / f"{schema}.custom.yaml").write_text(patch, encoding="utf-8")

    res = subprocess.run(
        [str(RIME_DEPLOYER), "--build", str(td), str(SQUIRREL_SHARED)],
        capture_output=True, text=True,
    )
    prisms = sorted(p.name for p in (td / "build").glob("*.prism.bin")) if (td / "build").is_dir() else []
    return (res.returncode == 0 and len(prisms) >= len(schemas)), prisms


def run_probe_session(probe_bin: Path, ud: Path, schema_id: str, commands: list[str]) -> list[list[str]]:
    payload = "\n".join(commands) + "\n"
    res = subprocess.run(
        [str(probe_bin), str(ud), str(SQUIRREL_SHARED), schema_id],
        input=payload, capture_output=True, text=True, check=True,
    )
    return [line.split("\t") for line in res.stdout.splitlines()]


_WORD_SET = None
_SEG_CACHE: dict[str, list[str]] = {}


def load_word_set() -> set[str]:
    """Union of every multi-character word in dicts/, used for word-level scoring."""
    global _WORD_SET
    if _WORD_SET is None:
        words: set[str] = set()
        for p in sorted((ROOT / "dicts").glob("*.dict.yaml")):
            _, entries = util.read_dict(str(p))
            for w, _py, _wt in entries:
                if len(w) >= 2:
                    words.add(w)
        _WORD_SET = words
    return _WORD_SET


def segment_words(text: str) -> list[str]:
    """Greedy longest-match segmentation against the dictionary; returns multi-char words only."""
    if text in _SEG_CACHE:
        return _SEG_CACHE[text]
    words = load_word_set()
    max_len = min(8, max((len(w) for w in words), default=2))
    out: list[str] = []
    i = 0
    while i < len(text):
        take = 0
        for length in range(min(max_len, len(text) - i), 1, -1):
            if text[i:i + length] in words:
                take = length
                break
        if take:
            out.append(text[i:i + take])
            i += take
        else:
            i += 1
    _SEG_CACHE[text] = out
    return out


def eval_sentences(
    probe_bin: Path,
    ud: Path,
    schema_id: str,
    cases: list[Case],
    top_k: int = 4,
) -> dict:
    enc = load_schema_encoder(schema_id)
    cmds = [f"TOP\t{top_k}\t{enc(c.pinyin)}" for c in cases]
    rows = run_probe_session(probe_bin, ud, schema_id, cmds)
    assert len(rows) == len(cases)

    by_cat: dict[str, dict] = collections.defaultdict(lambda: {
        "n": 0, "top1": 0, "chars": 0, "edits": 0, "one_edit": 0,
        "word_hit": 0, "word_total": 0, "lat_us": [], "misses": [],
    })
    total_n = total_top1 = total_chars = total_edits = total_one_edit = 0
    total_word_hit = total_word_total = 0
    all_lat: list[int] = []
    all_misses: list[dict] = []

    for c, r in zip(cases, rows):
        lat = int(r[1])
        cands = r[2].split("|") if len(r) >= 3 and r[2] else []
        top1 = cands[0] if cands else ""
        hit1 = top1 == c.expected
        ed = levenshtein(top1, c.expected)
        clen = len(c.expected)
        words = segment_words(c.expected)
        wh = sum(1 for w in words if w in top1)

        st = by_cat[c.category]
        st["n"] += 1
        st["top1"] += int(hit1)
        st["chars"] += clen
        st["edits"] += ed
        st["one_edit"] += int(not hit1 and ed == 1)
        st["word_hit"] += wh
        st["word_total"] += len(words)
        st["lat_us"].append(lat)

        total_n += 1
        total_top1 += int(hit1)
        total_chars += clen
        total_edits += ed
        total_one_edit += int(not hit1 and ed == 1)
        total_word_hit += wh
        total_word_total += len(words)
        all_lat.append(lat)

        if not hit1:
            rec = {
                "line": c.line_no, "cat": c.category,
                "exp": c.expected, "got": top1, "edits": ed, "py": c.pinyin,
            }
            st["misses"].append(rec)
            all_misses.append(rec)

    all_lat.sort()
    cat_summary = {}
    for cat, st in by_cat.items():
        st_lat = sorted(st["lat_us"])
        cat_summary[cat] = {
            "n": st["n"],
            "top1": st["top1"],
            "top1_pct": st["top1"] / st["n"],
            "char_acc": max(0.0, 1.0 - st["edits"] / max(st["chars"], 1)),
            "word_hit": st["word_hit"],
            "word_total": st["word_total"],
            "word_pct": st["word_hit"] / st["word_total"] if st["word_total"] else 1.0,
            "one_edit": st["one_edit"],
            "avg_edits_miss": st["edits"] / max(st["n"] - st["top1"], 1),
            "mean_ms": (sum(st_lat) / len(st_lat)) / 1000.0,
        }

    return {
        "schema": schema_id,
        "n": total_n,
        "top1": total_top1,
        "top1_pct": total_top1 / max(total_n, 1),
        "char_acc": max(0.0, 1.0 - total_edits / max(total_chars, 1)),
        "word_hit": total_word_hit,
        "word_total": total_word_total,
        "word_pct": total_word_hit / total_word_total if total_word_total else 1.0,
        "one_edit": total_one_edit,
        "avg_edits_miss": total_edits / max(total_n - total_top1, 1),
        "mean_ms": (sum(all_lat) / max(len(all_lat), 1)) / 1000.0,
        "p95_ms": all_lat[int(len(all_lat) * 0.95)] / 1000.0 if all_lat else 0.0,
        "by_cat": cat_summary,
        "misses": all_misses,
    }


def eval_auxiliary(probe_bin: Path, ud: Path, cases: list[Case]) -> dict:
    jp_cases = [c for c in cases if c.mode == "jianpin"]
    ctx_cases = [c for c in cases if c.mode == "contextual"]
    pred_cases = [c for c in cases if c.mode == "predict"]
    feat_cases = [c for c in cases if c.mode == "feature"]

    cmds: list[str] = []
    # 1. Jianpin
    for c in jp_cases:
        cmds.append(f"TOP\t4\t{c.pinyin}")
    # 2. Contextual collocation
    for c in ctx_cases:
        cmds.append(f"CTX\t4\t{c.ctx_pinyin.replace(' ', '')}\t{c.ctx_text}\t{c.pinyin.replace(' ', '')}")
    # 3. Prediction smoke
    for c in pred_cases:
        cmds.append(f"PRED\t4\t{c.ctx_pinyin.replace(' ', '')}\t{c.ctx_text}")
    # 4. Prediction interactive controls (6/6)
    cmds.append("CONTROLS")
    # 5. Features
    for c in feat_cases:
        kind = c.ctx_pinyin
        if kind == "emoji_contains":
            cmds.append("OPT\temoji_suggestion\t1")
            cmds.append(f"TOP\t8\t{c.pinyin.replace(' ', '')}")
            cmds.append("OPT\temoji_suggestion\t0")
        elif kind == "trad_exact":
            cmds.append("OPT\ttraditionalization\t1")
            cmds.append(f"TOP\t4\t{c.pinyin.replace(' ', '')}")
            cmds.append("OPT\ttraditionalization\t0")
        else:
            cmds.append(f"TOP\t4\t{c.pinyin.replace(' ', '')}")

    rows = run_probe_session(probe_bin, ud, "lufs_pinyin", cmds)
    pos = 0

    # Parse Jianpin
    jp_top1 = jp_top4 = 0
    jp_misses = []
    for c in jp_cases:
        r = rows[pos]; pos += 1
        cands = r[2].split("|") if len(r) >= 3 and r[2] else []
        h1 = bool(cands and cands[0] == c.expected)
        h4 = c.expected in cands[:4]
        jp_top1 += int(h1)
        jp_top4 += int(h4)
        if not h4:
            jp_misses.append({"code": c.pinyin, "exp": c.expected, "top4": cands[:4]})

    # Parse Contextual
    ctx_top1 = ctx_top4 = ctx_ok_cnt = 0
    ctx_misses = []
    for c in ctx_cases:
        r = rows[pos]; pos += 1
        cok = int(r[2])
        cands = r[3].split("|") if len(r) >= 4 and r[3] else []
        ctx_ok_cnt += cok
        h1 = bool(cok and cands and cands[0] == c.expected)
        h4 = bool(cok and c.expected in cands[:4])
        ctx_top1 += int(h1)
        ctx_top4 += int(h4)
        if not h1:
            ctx_misses.append({"ctx": c.ctx_text, "exp": c.expected, "ctx_ok": cok, "top4": cands[:4]})

    # Parse Predict
    pred_hit4 = 0
    pred_misses = []
    for c in pred_cases:
        r = rows[pos]; pos += 1
        cok = int(r[1])
        cands = r[2].split("|") if len(r) >= 3 and r[2] else []
        ok = bool(cok and c.expected in cands[:4])
        pred_hit4 += int(ok)
        if not ok:
            pred_misses.append({"ctx": c.ctx_text, "exp": c.expected, "ctx_ok": cok, "top4": cands[:4]})

    # Parse Controls
    ctrl_row = rows[pos]; pos += 1
    ctrl_score = ctrl_row[1]
    ctrl_detail = ctrl_row[2] if len(ctrl_row) > 2 else ""

    # Parse Features
    feat_pass = 0
    feat_results = []
    for c in feat_cases:
        kind = c.ctx_pinyin
        if kind in ("emoji_contains", "trad_exact"):
            pos += 1  # OPT 1
            r = rows[pos]; pos += 1
            pos += 1  # OPT 0
        else:
            r = rows[pos]; pos += 1
        cands = r[2].split("|") if len(r) >= 3 and r[2] else []
        if kind.endswith("_regex"):
            ok = any(re.match(c.expected, x) for x in cands)
        elif kind == "emoji_contains":
            ok = any(c.expected in x for x in cands)
        else:
            ok = c.expected in cands
        feat_pass += int(ok)
        feat_results.append({"name": kind, "code": c.pinyin, "exp": c.expected, "ok": ok, "cands": cands[:4]})

    return {
        "jianpin": {"n": len(jp_cases), "top1": jp_top1, "top4": jp_top4, "misses": jp_misses},
        "contextual": {"n": len(ctx_cases), "ctx_ok": ctx_ok_cnt, "top1": ctx_top1, "top4": ctx_top4, "misses": ctx_misses},
        "predict": {"n": len(pred_cases), "hit4": pred_hit4, "misses": pred_misses},
        "controls": {"score": ctrl_score, "detail": ctrl_detail, "pass": ctrl_score == "6/6"},
        "features": {"n": len(feat_cases), "pass": feat_pass, "details": feat_results},
    }


def check_static_dicts() -> dict:
    """Verify all dicts are canonically sorted, valid UTF-8/LF, and zero malformed lines."""
    issues = []
    total_entries = 0
    dict_files = sorted((ROOT / "dicts").glob("*.dict.yaml"))
    for path in dict_files:
        try:
            raw = path.read_bytes()
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            issues.append(f"{path.name}: invalid UTF-8 at byte {exc.start}")
            continue
        if b"\r" in raw:
            issues.append(f"{path.name}: contains CR/CRLF line endings")

        in_body = False
        for line_no, line in enumerate(text.splitlines(), 1):
            if not in_body:
                in_body = line == "..."
                continue
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) not in (2, 3) or not parts[0].strip() or not parts[1].strip():
                issues.append(f"{path.name}:{line_no}: malformed dictionary row")
            elif len(parts) == 3 and not parts[2].strip().isdigit():
                issues.append(f"{path.name}:{line_no}: invalid integer weight")
        if not in_body:
            issues.append(f"{path.name}: missing YAML body delimiter (...)")

        header, entries = util.read_dict(str(path))
        total_entries += len(entries)
        keys = [util.entry_sort_key(e) for e in entries]
        if keys != sorted(keys):
            issues.append(f"{path.name}: not canonically sorted")
        if len(keys) != len(set((e[0], e[1]) for e in entries)):
            issues.append(f"{path.name}: duplicate (word, pinyin) entries")
    return {"dict_count": len(dict_files), "total_entries": total_entries, "issues": issues, "pass": len(issues) == 0}


def run_suite_for_gram(
    probe_bin: Path,
    gram_path: Path,
    cases: list[Case],
    schemas: tuple[str, ...],
    fuzzy_profiles: dict[str, tuple[str, ...]],
    *,
    gram_only: bool,
) -> dict:
    sent_cases = [c for c in cases if c.mode in ("sentence", "phrase")]
    result: dict = {
        "gram": str(gram_path),
        "gram_mb": round(gram_path.stat().st_size / (1024 * 1024), 2),
        "exact": {},
        "fuzzy": {},
        "fuzzy_rules": (),
    }
    with tempfile.TemporaryDirectory(prefix="rime-bench-exact-") as td:
        ud = Path(td)
        ok_deploy, prisms = build_temp_user_dir(ud, gram_path, schemas=schemas)
        result["deploy_ok"] = ok_deploy
        result["prisms"] = prisms
        result["deploy_expected"] = len(schemas)
        if not ok_deploy:
            raise RuntimeError(f"Deploy failed for {gram_path}")
        for sid in schemas:
            result["exact"][sid] = eval_sentences(probe_bin, ud, sid, sent_cases)
        if not gram_only:
            result["aux"] = eval_auxiliary(probe_bin, ud, cases)

    for label, rules in fuzzy_profiles.items():
        with tempfile.TemporaryDirectory(prefix="rime-bench-fuzzy-") as td:
            ud = Path(td)
            ok_deploy, _ = build_temp_user_dir(ud, gram_path, rules, schemas=schemas)
            if not ok_deploy:
                raise RuntimeError(f"Deploy failed for {gram_path} with fuzzy profile {label}")
            scores = {
                sid: eval_sentences(probe_bin, ud, sid, sent_cases)
                for sid in FUZZY_SCHEMAS if sid in schemas
            }
            if len(fuzzy_profiles) == 1:
                result.update(fuzzy=scores, fuzzy_rules=rules, fuzzy_label=label, fuzzy_deploy_ok=True)
            else:
                result.setdefault("fuzzy_profiles", {})[label] = {"rules": rules, "schemas": scores}
    return result


def sentence_results(res: dict) -> dict:
    modes = {"exact": res["exact"]}
    if res["fuzzy"]:
        modes["fuzzy"] = res["fuzzy"]
    modes.update({label: profile["schemas"] for label, profile in res.get("fuzzy_profiles", {}).items()})
    return modes


def compare_grams(candidate: dict, baseline: dict) -> dict:
    comparison = {"baseline": baseline["gram"], "exact": {}, "fuzzy": {}}
    baseline_modes = sentence_results(baseline)
    for mode, scores in sentence_results(candidate).items():
        mode_comparison = comparison.setdefault(mode, {})
        for schema, current in scores.items():
            previous = baseline_modes[mode][schema]
            previous_misses = {miss["line"]: miss for miss in previous["misses"]}
            regressions = []
            for miss in current["misses"]:
                old = previous_misses.get(miss["line"])
                previous_edits = old["edits"] if old else 0
                if miss["edits"] > previous_edits:
                    regressions.append({
                        **miss,
                        "baseline_got": old["got"] if old else miss["exp"],
                        "baseline_edits": previous_edits,
                    })
            mode_comparison[schema] = {
                "baseline_top1": previous["top1"], "top1": current["top1"],
                "baseline_char_acc": previous["char_acc"], "char_acc": current["char_acc"],
                "regressions": regressions,
            }
    return comparison


def print_report(res: dict) -> None:
    print(f"\n================ LufsX/rime COMPREHENSIVE BENCHMARK ================")
    expected = res.get("deploy_expected", len(ALL_SCHEMAS))
    print(
        f"Gram: {Path(res['gram']).name} ({res['gram_mb']:.2f} MiB) | "
        f"Deploy {len(res['prisms'])}/{expected}: {'PASS' if res['deploy_ok'] else 'FAIL'}"
    )

    pin = res["exact"]["lufs_pinyin"]
    print(f"\n--- 1. Overall Schema Matrix ({pin['n']} cases, {len(pin['by_cat'])} categories) ---")
    print(f"{'Schema':12s} | {'Fuzzy Profile':22s} | {'Top-1 Exact':>14s} | {'Char Acc':>8s} | {'Word Hit':>15s} | {'1-Edit':>6s} | {'Mean/P95 ms':>13s}")
    print("-" * 115)
    modes = sentence_results(res)
    labels = {"exact": "off", "fuzzy": res.get("fuzzy_label", "fuzzy")}
    for mode, scores in modes.items():
        label = labels.get(mode, mode)
        for sid, st in scores.items():
            print(f"{sid:12s} | {label:22s} | {st['top1']:3d}/{st['n']} ({st['top1_pct']:5.1%}) | "
                  f"{st['char_acc']:7.2%} | {st['word_hit']:4d}/{st['word_total']:<4d} ({st['word_pct']:5.1%}) | "
                  f"{st['one_edit']:6d} | {st['mean_ms']:5.2f} / {st['p95_ms']:5.2f}")

    if res.get("fuzzy_profiles"):
        per_category = {labels.get(mode, mode): scores["lufs_pinyin"]["by_cat"] for mode, scores in modes.items()}
        print("\n--- 2. Per-Category Top-1 (lufs_pinyin) ---")
        print(f"{'Category':18s} | {'N':>3s} | " + " | ".join(per_category))
        for cat, st in pin["by_cat"].items():
            counts = " | ".join(f"{categories[cat]['top1']:>{len(name)}}" for name, categories in per_category.items())
            print(f"{cat:18s} | {st['n']:3d} | {counts}")
    else:
        print_categories(pin, res["fuzzy"].get("lufs_pinyin"), res["exact"].get("lufs_flypy"))

    if "aux" in res:
        print_auxiliary(res["aux"])

    if comparison := res.get("comparison"):
        print(f"\n--- A/B Comparison vs {comparison['baseline']} ---")
        for mode in modes:
            label = labels.get(mode, mode)
            for schema, stats in comparison[mode].items():
                d1 = stats["top1"] - stats["baseline_top1"]
                dc = (stats["char_acc"] - stats["baseline_char_acc"]) * 100
                regressions = stats["regressions"]
                print(f"  {schema:11s} ({label}): Top-1 {stats['baseline_top1']} -> {stats['top1']} ({d1:+d}) | "
                      f"CharAcc {stats['baseline_char_acc']:.2%} -> {stats['char_acc']:.2%} ({dc:+.2f}pp) | "
                      f"{len(regressions)} regressions")
                for miss in regressions:
                    print(f"    [{miss['cat']}] {miss['exp']} | {miss['baseline_got']} -> {miss['got']}")


def print_categories(pin: dict, pin_fz: dict | None, fly: dict | None) -> None:
    print("\n--- 2. Per-Category Breakdown (lufs_pinyin exact vs FUZZY vs lufs_flypy) ---")
    print(f"{'Category':18s} | {'N':>3s} | {'Pin Top-1':>13s} | {'CharAcc':>7s} | {'WordHit':>7s} | {'1-Err':>5s} | {'Fuzzy Top-1':>13s} | {'Flypy Top-1':>13s}")
    print("-" * 108)
    for cat, st in pin["by_cat"].items():
        fz_s = f"{pin_fz['by_cat'][cat]['top1']:2d}/{st['n']} ({pin_fz['by_cat'][cat]['top1_pct']:5.1%})" if pin_fz else "—"
        fl_s = f"{fly['by_cat'][cat]['top1']:2d}/{st['n']} ({fly['by_cat'][cat]['top1_pct']:5.1%})" if fly else "—"
        print(f"{cat:18s} | {st['n']:3d} | {st['top1']:2d}/{st['n']} ({st['top1_pct']:5.1%}) | {st['char_acc']:6.2%} | {st['word_pct']:6.1%} | {st['one_edit']:5d} | {fz_s:>13s} | {fl_s:>13s}")


def print_auxiliary(aux: dict) -> None:
    print("\n--- 3. Auxiliary & Feature Regression Suite ---")
    jp = aux["jianpin"]
    ctx = aux["contextual"]
    pr = aux["predict"]
    ct = aux["controls"]
    ft = aux["features"]
    def pct(hit: int, total: int) -> str:
        return f"{hit / total:.1%}" if total else "—"

    print(f"  Jianpin / Retroflex Abbrev : Top-1={jp['top1']}/{jp['n']} ({pct(jp['top1'], jp['n'])}) | Top-4={jp['top4']}/{jp['n']} ({pct(jp['top4'], jp['n'])})")
    print(f"  Contextual Collocation     : Top-1={ctx['top1']}/{ctx['n']} ({pct(ctx['top1'], ctx['n'])}) | Top-4={ctx['top4']}/{ctx['n']} ({pct(ctx['top4'], ctx['n'])}) [ctx_commit={ctx['ctx_ok']}/{ctx['n']}]")
    print(f"  Prediction Smoke (Top-4)   : {pr['hit4']}/{pr['n']} ({pct(pr['hit4'], pr['n'])})")
    print(f"  Prediction Controls        : {ct['score']} ({ct['detail']})")
    print(f"  Features (Lua/U/Sym/Emoji) : {ft['pass']}/{ft['n']}")
    for d in ft["details"]:
        if not d["ok"]:
            print(f"    [FAIL] {d['name']} ({d['code']}): exp={d['exp']} got={d['cands']}")
    if ctx["misses"]:
        print("  Contextual Top-1 misses:")
        for m in ctx["misses"]:
            print(f"    {m['ctx']} + {m['exp']} -> {m['top4']}")
    if jp["misses"]:
        print("  Jianpin Top-4 misses:")
        for m in jp["misses"]:
            print(f"    {m['code']} ({m['exp']}) -> {m['top4']}")

def main() -> None:
    p = argparse.ArgumentParser(description="Run comprehensive LufsX/rime IME benchmark suite")
    p.add_argument("--gram", default=str(ROOT / "qwen-zh-hans.gram"))
    p.add_argument("--compare-gram", default="", help="Optional baseline .gram for A/B comparison")
    p.add_argument("--fail-on-regression", action="store_true",
                   help="Return nonzero when A/B comparison contains a worsened case")
    p.add_argument("--cases", default=str(CASES_TSV))
    p.add_argument("--all-schemas", action="store_true",
                   help="Evaluate all five schemas; default only lufs_pinyin")
    p.add_argument("--nice", type=int, default=10, help="Process niceness 0-19 (default 10, higher = lower priority)")
    p.add_argument("--gram-only", action="store_true", help="Evaluate sentence and phrase ranking only")
    fuzzy = p.add_mutually_exclusive_group()
    fuzzy.add_argument("--no-fuzzy", action="store_true")
    fuzzy.add_argument("--fuzzy", nargs="+", action="append", choices=(*FUZZY_GROUPS, *FUZZY_RULES),
                       help="Rule pairs or groups in one profile (repeat for a matrix, default: nasal)")
    p.add_argument("--show-misses", action="store_true", help="Print all Top-1 sentence misses for lufs_pinyin")
    p.add_argument("--json", default="", help="Write full JSON metrics report to path")
    args = p.parse_args()

    if args.nice > 0 and hasattr(os, "nice"):
        try:
            os.nice(args.nice)
        except OSError:
            pass

    t0 = time.time()
    cases = load_cases(Path(args.cases))
    if args.gram_only:
        cases = [case for case in cases if case.mode in ("sentence", "phrase")]
    errs = validate_cases_pinyin(cases)
    if errs:
        print(f"PINYIN VALIDATION FAILED ({len(errs)} errors):", file=sys.stderr)
        for e in errs[:40]:
            print("  " + e, file=sys.stderr)
        raise SystemExit(1)
    print(f"[validate] {len(cases)} cases validated against base_chars.dict.yaml (0 pinyin errors)", flush=True)

    static_res = None
    if not args.gram_only:
        static_res = check_static_dicts()
        print(
            f"[static] {static_res['dict_count']} dicts, {static_res['total_entries']:,} entries, "
            f"sort/dedup={'PASS' if static_res['pass'] else 'FAIL'}",
            flush=True,
        )
        for iss in static_res["issues"]:
            print("  [ISSUE]", iss, file=sys.stderr)
        if not static_res["pass"]:
            raise SystemExit(1)

    probe_bin = ensure_probe()
    schemas = ALL_SCHEMAS if args.all_schemas else ("lufs_pinyin",)
    selections = () if args.no_fuzzy else (args.fuzzy or (("nasal",),))
    profiles = {}
    for selection in selections:
        enabled = {pair for name in selection for pair in FUZZY_GROUPS.get(name, (name,))}
        profiles["+".join(selection)] = tuple(pair for pair in FUZZY_RULES if pair in enabled)

    res = run_suite_for_gram(probe_bin, Path(args.gram), cases, schemas, profiles, gram_only=args.gram_only)
    if static_res is not None:
        res["static_dicts"] = static_res
    if args.compare_gram:
        baseline = run_suite_for_gram(
            probe_bin, Path(args.compare_gram), cases, schemas, profiles, gram_only=args.gram_only
        )
        res["comparison"] = compare_grams(res, baseline)

    print_report(res)
    hard_failures = []
    if not res["deploy_ok"]:
        hard_failures.append("schema deployment")
    if aux := res.get("aux"):
        if aux["predict"]["hit4"] != aux["predict"]["n"]:
            hard_failures.append("prediction smoke")
        if not aux["controls"]["pass"]:
            hard_failures.append("prediction controls")
        if aux["features"]["pass"] != aux["features"]["n"]:
            hard_failures.append("feature regression")
    if hard_failures:
        print("[failed] " + ", ".join(hard_failures), file=sys.stderr)
        raise SystemExit(1)
    if args.fail_on_regression:
        if not args.compare_gram:
            p.error("--fail-on-regression requires --compare-gram")
        regressions = [
            miss
            for mode in sentence_results(res)
            for stats in res["comparison"][mode].values()
            for miss in stats["regressions"]
        ]
        if regressions:
            print(f"[regression] {len(regressions)} worsened cases", file=sys.stderr)
            raise SystemExit(1)
    if args.show_misses:
        print("\n--- Top-1 Misses (lufs_pinyin exact) ---")
        for m in res["exact"]["lufs_pinyin"]["misses"]:
            print(f"  [{m['cat']:16s}] edits={m['edits']} EXP={m['exp']} | GOT={m['got']}")

    if args.json:
        Path(args.json).write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n[json] saved -> {args.json}")
    print(f"\n[done] elapsed {time.time() - t0:.1f}s")


if __name__ == "__main__":
    main()
