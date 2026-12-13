#!/usr/bin/env python3
"""Qwen3.8-27B Rime Octagram (.gram) 蒸馏、审计、量纲校准与评测管线。

关键设计（针对 post-trained Qwen3.8-27B）：
1. 中性句中续写前缀（`，`）+ 纯技术领域前缀（仅用于 domain_tech），彻底消除指令/教材主题污染；
2. 仅保留 librime-octagram 默认实际查询的 3~5 字搭配（不囤死重 6 字项），体积紧凑（~10~13 MB）；
3. 精确无偏 PMI：使用全量上下文的经验边缘分布 P_marginal(w2) 与 scores.sqlite3 无偏词频上界，彻底杜绝句首偏置；
4. 2-token 词 1 步展开 + 领域/高频 3~4 字复合词精确打分 + 4.4 万口语/语法搭配；
5. 字级 + 词级 + 前后鼻音模糊音贝叶斯同音陷阱审计（自动清理 在望山/映像到/缝隙的/好启示/握手机 等陷阱并反补正确搭配）。
"""
from __future__ import annotations

import argparse
import collections
import concurrent.futures as cf
import json
import math
from pathlib import Path
import queue
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

GRAM_DIR = Path(__file__).resolve().parent
TOOLS = GRAM_DIR.parent
ROOT = TOOLS.parent
for _p in (str(TOOLS / "dict"), str(TOOLS / "freq")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import common as util
import decompose_long as dl
import scorer as fs

CACHE_DIR = TOOLS / ".cache" / "gram"
CACHE_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = CACHE_DIR / "qwen27b_clean.sqlite3"
OUT_DIR = CACHE_DIR / "out"
OUT_DIR.mkdir(parents=True, exist_ok=True)
BUILDER_SRC = GRAM_DIR / "gram_builder.cc"
BUILDER_BIN = GRAM_DIR / "gram_builder"

LEGACY_FREQ_CACHE = TOOLS / ".cache" / "frequency"
LEGACY_PAIR_CACHE = LEGACY_FREQ_CACHE / "gram_qwen27b_pairs.jsonl"
LEGACY_TRAP_CACHE = LEGACY_FREQ_CACHE / "gram_qwen27b_trap_audit.jsonl"
SCORES_DB = LEGACY_FREQ_CACHE / "scores.sqlite3"

HAN_RE = re.compile(r"^[㐀-鿿]+$")
EOS_TOKENS = {"。", "！", "？", "，", "；", "\n", "\n\n", "……", "～", "」", "”", "!", "?", ","}

# Pure mid-sentence neutral prefix (zero topic/meta-instruction bias on post-trained Qwen3.8-27B!)
PREFIXES = {
    "gen": "，",
    "tech": "在计算机系统与人工智能中，",
}

COMMON_END_CHARS = set(
    "了的吗呢吧啊呀哦哈嘛着过得地之乎者也我你他她它这那谁哪么些个次遍下上里外"
    "前后大小多少好坏对错高低快慢早晚长短重轻难易新旧真假"
)
SAFE_REAR1 = {
    "了$": 198_000,
    "吗$": 204_000,
    "呢$": 202_000,
    "吧$": 202_000,
    "的$": 196_000,
    "我$": 196_000,
}


def fuzzy_py(py: str) -> str:
    out = []
    for s in py.split():
        if s.endswith(("ang", "eng", "ing")):
            s = s[:-1]
        out.append(s)
    return " ".join(out)


def ensure_builder() -> Path:
    last_edit = max(BUILDER_SRC.stat().st_mtime, (GRAM_DIR / "darts.h").stat().st_mtime)
    if BUILDER_BIN.is_file() and BUILDER_BIN.stat().st_mtime >= last_edit:
        return BUILDER_BIN
    print(f"[builder] compiling {BUILDER_SRC.name} -> {BUILDER_BIN.name}", flush=True)
    with tempfile.TemporaryDirectory(dir=GRAM_DIR) as tmp:
        binary = Path(tmp) / BUILDER_BIN.name
        subprocess.run(["c++", "-O3", "-std=c++17", BUILDER_SRC, "-o", binary], check=True)
        binary.replace(BUILDER_BIN)
    return BUILDER_BIN


class Lexicon:
    def __init__(self, directory: Path | None = None) -> None:
        self.char_wt: dict[str, int] = {}
        self.char_by_py: dict[str, list[tuple[int, str]]] = collections.defaultdict(list)
        self.char_pys: dict[str, list[str]] = collections.defaultdict(list)
        self.all_words: dict[str, int] = {}
        self.word_pys: dict[str, list[str]] = collections.defaultdict(list)
        self.by_tier: dict[str, list[tuple[str, int]]] = {}

        for p in sorted((directory or ROOT / "dicts").glob("*.dict.yaml")):
            tier = p.name.removesuffix(".dict.yaml")
            tier_best: dict[str, int] = {}
            for w, py, wt in util.read_dict(str(p))[1]:
                wt = wt or 1
                if not HAN_RE.fullmatch(w):
                    continue
                if wt > tier_best.get(w, 0):
                    tier_best[w] = wt
                if wt > self.all_words.get(w, 0):
                    self.all_words[w] = wt
                if py not in self.word_pys[w]:
                    self.word_pys[w].append(py)
                if tier == "base_chars":
                    self.char_wt[w] = max(self.char_wt.get(w, 0), wt)
                    self.char_by_py[py].append((wt, w))
                    if py not in self.char_pys[w]:
                        self.char_pys[w].append(py)
            self.by_tier[tier] = sorted(tier_best.items(), key=lambda x: (-x[1], x[0]))

        self.valid_chars: set[str] = set(self.char_wt)
        self.target_words: set[str] = set(self.valid_chars)
        for tier in (
            "base_core", "ext_common", "ext_idiom", "domain_tech",
            "domain_finance", "domain_medical", "domain_food", "domain_animal",
        ):
            for w, _ in self.by_tier.get(tier, []):
                if 2 <= len(w) <= 4:
                    self.target_words.add(w)
        for w, _ in self.by_tier.get("extra_net", [])[:12000]:
            if 2 <= len(w) <= 4:
                self.target_words.add(w)

        # High-risk char-level dominant homophones (wt_dom >= max(6 * wt, 500k))
        self.dom_char: dict[str, str] = {}
        for c, pys in self.char_pys.items():
            wt = self.char_wt.get(c, 1)
            bw, bc = wt, c
            for py in pys:
                dw, dc = max(self.char_by_py[py])
                if dw > bw:
                    bw, bc = dw, dc
            if bc != c and bw >= max(wt * 6, 500_000):
                self.dom_char[c] = bc

        # High-risk 2-char word exact & fuzzy dominant homophones (在望山->在晚上, 映像到->影响到, 缝隙的->分析的, 好启示->好其实!)
        exact_2: dict[str, tuple[int, str]] = {}
        fuzzy_2: dict[str, tuple[int, str]] = {}
        for w, wt in self.all_words.items():
            if len(w) != 2:
                continue
            for py in self.word_pys[w]:
                if wt > exact_2.get(py, (0, ""))[0]:
                    exact_2[py] = (wt, w)
                fpy = fuzzy_py(py)
                if wt > fuzzy_2.get(fpy, (0, ""))[0]:
                    fuzzy_2[fpy] = (wt, w)

        self.dom_word2: dict[str, list[str]] = {}
        for w, wt in self.all_words.items():
            if len(w) != 2:
                continue
            cands = []
            for py in self.word_pys[w]:
                ew, ec = exact_2.get(py, (0, ""))
                if ec and ec != w and ew >= max(wt * 8, 80_000) and ec not in cands:
                    cands.append(ec)
                fw, fc = fuzzy_2.get(fuzzy_py(py), (0, ""))
                if fc and fc != w and fw >= max(wt * 20, 200_000) and fc not in cands:
                    cands.append(fc)
            if cands:
                self.dom_word2[w] = cands

        self.four_prefixes: set[str] = {w[:3] for w in self.all_words if len(w) >= 4}

    def is_broken_3char_prefix(self, k: str) -> bool:
        if len(k) != 3 or k.endswith("$") or k in self.all_words:
            return False
        return (
            k[:2] in self.all_words
            and k in self.four_prefixes
            and k[2] not in COMMON_END_CHARS
            and k[1:] not in self.all_words
        )

    def ranked(self, tier: str, limit: int | None = None, max_len: int = 4) -> list[str]:
        items = [w for w, _ in self.by_tier.get(tier, []) if 1 <= len(w) <= max_len]
        return items[:limit] if limit else items

    def build_contexts(self) -> list[tuple[str, str]]:
        # Safe single-char contexts + core/ext/everyday under pure mid-sentence neutral prefix "，"
        safe_chars = [c for c in self.ranked("base_chars", 2200, max_len=1) if c not in self.dom_char]
        ev_keys = []
        for p in (TOOLS / "predict/overrides.tsv", TOOLS / "predict/everyday.tsv"):
            if p.is_file():
                for line in p.read_text(encoding="utf-8").splitlines():
                    if line and not line.startswith("#"):
                        k = line.split("\t", 1)[0].strip()
                        if 1 <= len(k) <= 4 and HAN_RE.fullmatch(k) and (len(k) > 1 or k not in self.dom_char):
                            ev_keys.append(k)

        gen_ctx = list(dict.fromkeys(
            safe_chars
            + ev_keys
            + self.ranked("base_core", 36000, max_len=3)
            + self.ranked("ext_common", 10000, max_len=3)
            + self.ranked("domain_food", 2000, max_len=3)
            + self.ranked("domain_finance", 1500, max_len=3)
            + self.ranked("domain_medical", 2000, max_len=3)
            + self.ranked("extra_net", 3000, max_len=3)
        ))
        # Pure tech contexts ONLY for domain_tech (zero topic bleed onto general words!)
        tech_ctx = list(dict.fromkeys(
            self.ranked("domain_tech", max_len=4)
        ))
        return [("gen", k) for k in gen_ctx] + [("tech", k) for k in tech_ctx]


def init_db(con: sqlite3.Connection) -> None:
    con.executescript(
        """
        PRAGMA journal_mode=WAL;
        PRAGMA synchronous=NORMAL;
        CREATE TABLE IF NOT EXISTS stage1_top (
            mode TEXT NOT NULL,
            ctx  TEXT NOT NULL,
            eos_lp REAL NOT NULL,
            hits_json TEXT NOT NULL,
            t1_json   TEXT NOT NULL,
            PRIMARY KEY (mode, ctx)
        ) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS stage2_ext (
            mode TEXT NOT NULL,
            ctx  TEXT NOT NULL,
            t1   TEXT NOT NULL,
            hits_json TEXT NOT NULL,
            PRIMARY KEY (mode, ctx, t1)
        ) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS pairs (
            a TEXT NOT NULL,
            b TEXT NOT NULL,
            clp REAL NOT NULL,
            ulp REAL NOT NULL,
            PRIMARY KEY (a, b)
        ) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS compound_lp (
            word TEXT PRIMARY KEY,
            lp REAL NOT NULL,
            pmi REAL NOT NULL
        ) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS phrase_lp (
            phrase TEXT PRIMARY KEY,
            lp REAL NOT NULL
        ) WITHOUT ROWID;
        """
    )
    con.commit()


def import_legacy_caches(con: sqlite3.Connection) -> None:
    if con.execute("SELECT COUNT(*) FROM pairs").fetchone()[0] == 0:
        # Import from previous scratch sqlite or jsonl
        old_db = CACHE_DIR / "qwen27b_scratch.sqlite3"
        if old_db.is_file():
            ocon = sqlite3.connect(str(old_db))
            rows = list(ocon.execute("SELECT a, b, clp, ulp FROM pairs"))
            ocon.close()
            con.executemany("INSERT OR IGNORE INTO pairs VALUES (?, ?, ?, ?)", rows)
            con.commit()
            print(f"[cache] imported {len(rows):,} pairs from qwen27b_scratch.sqlite3", flush=True)
        elif LEGACY_PAIR_CACHE.is_file():
            rows = []
            for line in LEGACY_PAIR_CACHE.read_text(encoding="utf-8").splitlines():
                if line:
                    try:
                        o = json.loads(line)
                        rows.append((o["a"], o["b"], float(o["clp"]), float(o["ulp"])))
                    except Exception:
                        pass
            con.executemany("INSERT OR IGNORE INTO pairs VALUES (?, ?, ?, ?)", rows)
            con.commit()
            print(f"[cache] imported {len(rows):,} pairs from legacy jsonl", flush=True)

    if con.execute("SELECT COUNT(*) FROM phrase_lp").fetchone()[0] == 0 and LEGACY_TRAP_CACHE.is_file():
        rows = []
        for line in LEGACY_TRAP_CACHE.read_text(encoding="utf-8").splitlines():
            if line:
                try:
                    o = json.loads(line)
                    rows.append((o["w"], float(o["lp"])))
                except Exception:
                    pass
        con.executemany("INSERT OR IGNORE INTO phrase_lp VALUES (?, ?)", rows)
        con.commit()
        print(f"[cache] imported {len(rows):,} phrase_lp scores", flush=True)


def load_scores_db(lex: Lexicon) -> dict[str, float]:
    ulp: dict[str, float] = {}
    if SCORES_DB.is_file():
        scon = sqlite3.connect(str(SCORES_DB))
        for w, lp in scon.execute("SELECT word, MAX(logp) FROM scores GROUP BY word"):
            ulp[w] = float(lp)
        scon.close()
    tot = sum(lex.char_wt.values()) or 1
    for c, wt in lex.char_wt.items():
        ulp.setdefault(c, math.log(max(wt, 1) / tot))
    return ulp


def build_two_token_index(lex: Lexicon, endpoints: list[tuple[str, str]], api_key: str) -> tuple[set[str], dict[str, list[tuple[str, str]]]]:
    cache_file = CACHE_DIR / "lexicon_tok_index.json"
    words_sorted = sorted(lex.target_words)
    if cache_file.is_file():
        obj = json.loads(cache_file.read_text(encoding="utf-8"))
        if obj.get("count") == len(words_sorted):
            return set(obj["v1"]), {k: [tuple(x) for x in v] for k, v in obj["v2"].items()}

    ep0 = endpoints[0]
    root0 = ep0[0].removesuffix("/v1")
    sep_str, sep_id = None, None
    for cand_sep in ("\n", "|", "\t", ","):
        sids = fs.post(root0 + "/tokenize", api_key, {"model": ep0[1], "prompt": cand_sep, "add_special_tokens": False})["tokens"]
        if len(sids) == 1:
            test_tids = fs.post(root0 + "/tokenize", api_key, {"model": ep0[1], "prompt": cand_sep.join(["数据库", "大模型", "你好"]), "add_special_tokens": False})["tokens"]
            if test_tids.count(sids[0]) == 2:
                sep_str, sep_id = cand_sep, sids[0]
                break
    assert sep_str is not None and sep_id is not None

    v1: list[str] = []
    v2_by_t1: dict[str, list[list[str]]] = collections.defaultdict(list)
    tok_id_to_str: dict[int, str] = {}
    two_tok_raw: list[tuple[str, int, int]] = []

    def tok_chunk(chunk: list[str]) -> list[tuple[str, list[int]]]:
        tids = fs.post(root0 + "/tokenize", api_key, {"model": ep0[1], "prompt": sep_str.join(chunk), "add_special_tokens": False})["tokens"]
        parts, cur = [], []
        for t in tids:
            if t == sep_id:
                parts.append(cur)
                cur = []
            else:
                cur.append(t)
        parts.append(cur)
        if len(parts) == len(chunk):
            return list(zip(chunk, parts))
        if len(chunk) == 1:
            return [(chunk[0], tids)]
        mid = len(chunk) // 2
        return tok_chunk(chunk[:mid]) + tok_chunk(chunk[mid:])

    chunks = [words_sorted[i : i + 512] for i in range(0, len(words_sorted), 512)]
    with cf.ThreadPoolExecutor(max_workers=8) as pool:
        for res in pool.map(tok_chunk, chunks):
            for w, tids in res:
                if len(tids) == 1:
                    v1.append(w)
                elif len(tids) == 2:
                    two_tok_raw.append((w, tids[0], tids[1]))

    uniq_ids = sorted({t for _, t1, t2 in two_tok_raw for t in (t1, t2)})

    def detok_chunk(id_chunk: list[int]) -> list[tuple[int, str]]:
        interleaved = []
        for idx_i, tid in enumerate(id_chunk):
            if idx_i:
                interleaved.append(sep_id)
            interleaved.append(tid)
        txt = fs.post(root0 + "/detokenize", api_key, {"model": ep0[1], "tokens": interleaved})["prompt"]
        parts = txt.split(sep_str)
        if len(parts) == len(id_chunk):
            return list(zip(id_chunk, parts))
        return [(tid, fs.post(root0 + "/detokenize", api_key, {"model": ep0[1], "tokens": [tid]})["prompt"]) for tid in id_chunk]

    with cf.ThreadPoolExecutor(max_workers=8) as pool:
        for pairs_chunk in pool.map(detok_chunk, [uniq_ids[i : i + 256] for i in range(0, len(uniq_ids), 256)]):
            for tid, s in pairs_chunk:
                tok_id_to_str[tid] = s

    for w, t1, t2 in two_tok_raw:
        s1, s2 = tok_id_to_str.get(t1, ""), tok_id_to_str.get(t2, "")
        if s1 and s2 and s1 + s2 == w and HAN_RE.fullmatch(s1) and HAN_RE.fullmatch(s2):
            v2_by_t1[s1].append([s2, w])

    cache_file.write_text(json.dumps({"count": len(words_sorted), "v1": v1, "v2": v2_by_t1}, ensure_ascii=False), encoding="utf-8")
    return set(v1), {k: [tuple(x) for x in v] for k, v in v2_by_t1.items()}


def build_domain_compounds(lex: Lexicon) -> list[str]:
    """3..5 char technical/domain/everyday compound words whose internal cohesion should be
    reflected in .gram (e.g. 词元化, 线程束, 合并访存, 显存碎片, 逃逸分析, 低秩自适应, 首字延迟, 重视程度)."""
    cands: list[str] = []
    for tier, lim in (
        ("domain_tech", 10000),
        ("base_core", 12000),
        ("ext_common", 4000),
    ):
        for w, _ in lex.by_tier.get(tier, [])[:lim]:
            if 3 <= len(w) <= 5 and HAN_RE.fullmatch(w):
                cands.append(w)
    return list(dict.fromkeys(cands))


def make_endpoint_pool(endpoints: list[tuple[str, str]], workers: int) -> queue.Queue[tuple[str, str]]:
    q: queue.Queue[tuple[str, str]] = queue.Queue()
    for ep in endpoints:
        for _ in range(workers):
            q.put(ep)
    return q


def ordered_choices(response: dict, expected: int) -> list[dict]:
    choices = sorted(response.get("choices", ()), key=lambda choice: choice.get("index", -1))
    indices = [choice.get("index") for choice in choices]
    if indices != list(range(expected)):
        raise RuntimeError(f"incomplete or misindexed batch response: expected {expected}, got {indices}")
    return choices


def score_and_save_phrases(
    con: sqlite3.Connection,
    phrases: list[str],
    endpoints: list[tuple[str, str]],
    api_key: str,
    plen: int,
    prefix: str,
    workers: int,
    batch_size: int,
    label: str,
) -> None:
    """Score phrases with prompt_logprobs and commit incrementally to phrase_lp every batch!"""
    avail = make_endpoint_pool(endpoints, workers)
    batches = [phrases[i : i + batch_size] for i in range(0, len(phrases), batch_size)]

    def run_b(batch: list[str]):
        ep = avail.get()
        try:
            resp = fs.post(ep[0] + "/completions", api_key, {
                "model": ep[1],
                "prompt": [prefix + w for w in batch],
                "max_tokens": 0, "echo": True,
                "prompt_logprobs": 0, "return_token_ids": True,
            })
            out = []
            for w, ch in zip(batch, ordered_choices(resp, len(batch))):
                tids, lps = ch["prompt_token_ids"], ch["prompt_logprobs"]
                vals = [lp[str(t)]["logprob"] for t, lp in zip(tids[plen:], lps[plen:]) if lp and str(t) in lp]
                out.append((w, round(math.fsum(vals) if vals else -30.0, 4)))
            return out
        finally:
            avail.put(ep)

    t0 = time.time()
    done = 0
    with cf.ThreadPoolExecutor(max_workers=workers * len(endpoints)) as pool:
        for fut in cf.as_completed([pool.submit(run_b, b) for b in batches]):
            rows = fut.result()
            con.executemany("INSERT OR REPLACE INTO phrase_lp VALUES (?, ?)", rows)
            con.commit()
            done += len(rows)
            if done % 2048 < batch_size or done == len(phrases):
                dt = max(time.time() - t0, 0.1)
                print(f"  [{label}] {done:,}/{len(phrases):,} ({done/dt:.0f} p/s)", flush=True)
    sys.path.insert(0, str(TOOLS / "docs"))
    import update_ledger
    update_ledger.refresh_ledger(quiet=True)


def cmd_check_api(logprobs: int) -> None:
    endpoints, api_key = fs.model_settings()
    for base, model in endpoints:
        resp = fs.post(base + "/completions", api_key, {
            "model": model, "prompt": [PREFIXES["gen"] + "数据库"],
            "max_tokens": 1, "logprobs": logprobs, "temperature": 0,
        })
        top = (resp["choices"][0].get("logprobs") or {}).get("top_logprobs", [{}])[0] or {}
        print(f"  OK {model}: {len(top)} logprobs (top: {list(top.keys())[:6]})", flush=True)
        if len(top) < min(logprobs, 80):
            raise RuntimeError(f"{model} returned only {len(top)} logprobs")


def cmd_plan(args) -> None:
    lex = Lexicon()
    ctxs = lex.build_contexts()
    by_m = collections.Counter(m for m, _ in ctxs)
    print("=== PURE Qwen3.8-27B v2 (NEUTRAL MID-SENTENCE) PLAN ===")
    print(f"  Stage 1 contexts : {len(ctxs):,} {dict(by_m)} (logprobs={args.logprobs}, len 3..5 target)")
    print(f"  Domain compounds : {len(build_domain_compounds(lex)):,}")
    print(f"  Guards           : {len(lex.dom_char):,} chars | {len(lex.dom_word2):,} 2-char exact/fuzzy words")
    print(f"  Concurrency      : {args.workers} x {args.batch_size} = {args.workers * args.batch_size} seqs/GPU (64 total across 2 GPUs)")
    ensure_builder()


def cmd_distill(args) -> None:
    if args.workers * args.batch_size > 32 and not args.allow_high_concurrency:
        raise SystemExit("Keep workers * batch_size <= 32 per GPU (default 2 x 16 = 32/GPU, 64 total).")
    lex = Lexicon()
    endpoints, api_key = fs.model_settings()
    con = sqlite3.connect(str(DB_PATH), timeout=60)
    init_db(con)
    import_legacy_caches(con)

    v1_words, v2_by_t1 = build_two_token_index(lex, endpoints, api_key)
    ep0 = endpoints[0]
    root0 = ep0[0].removesuffix("/v1")
    plen_gen = len(fs.post(root0 + "/tokenize", api_key, {"model": ep0[1], "prompt": PREFIXES["gen"], "add_special_tokens": False})["tokens"])

    # --- STAGE 1: Neutral mid-sentence ("，") + pure tech top-120 ---
    contexts = lex.build_contexts()
    done1 = set(con.execute("SELECT mode, ctx FROM stage1_top"))
    todo1 = [c for c in contexts if c not in done1]
    print(f"[stage1] total={len(contexts):,} cached={len(done1):,} todo={len(todo1):,} (logprobs={args.logprobs})", flush=True)
    if todo1:
        avail = make_endpoint_pool(endpoints, args.workers)
        batches = [todo1[i : i + args.batch_size] for i in range(0, len(todo1), args.batch_size)]

        def run_s1(batch):
            ep = avail.get()
            try:
                resp = fs.post(ep[0] + "/completions", api_key, {
                    "model": ep[1],
                    "prompt": [PREFIXES[m] + k for m, k in batch],
                    "max_tokens": 1, "logprobs": args.logprobs, "temperature": 0,
                })
                out = []
                for (m, k), ch in zip(batch, ordered_choices(resp, len(batch))):
                    top = (ch.get("logprobs") or {}).get("top_logprobs", [{}])[0] or {}
                    hits, t1s, eos_lps = [], [], []
                    for tok_txt, lp in top.items():
                        lp = float(lp)
                        if tok_txt in EOS_TOKENS or tok_txt.startswith("<|"):
                            eos_lps.append(lp)
                            continue
                        if not HAN_RE.fullmatch(tok_txt):
                            continue
                        # Avoid self-repetition (e.g. 线程束 + 线程)
                        if len(k) >= 2 and (tok_txt == k or k.startswith(tok_txt) and len(tok_txt) >= 2):
                            continue
                        if tok_txt in v1_words and 3 <= len(k) + len(tok_txt) <= 5 and lp >= -7.8:
                            hits.append([tok_txt, round(lp, 4)])
                        if tok_txt in v2_by_t1 and lp >= -5.6 and len(k) <= 3:
                            if any(3 <= len(k) + len(w) <= 5 for _, w in v2_by_t1[tok_txt]):
                                t1s.append([tok_txt, round(lp, 4)])
                    eos_lp = (max(eos_lps) + math.log(sum(math.exp(x - max(eos_lps)) for x in eos_lps))) if eos_lps else -20.0
                    t1s.sort(key=lambda x: -x[1])
                    out.append((m, k, round(eos_lp, 4), json.dumps(hits, ensure_ascii=False), json.dumps(t1s[:4], ensure_ascii=False)))
                return out
            finally:
                avail.put(ep)

        t0 = time.time()
        fin = 0
        with cf.ThreadPoolExecutor(max_workers=args.workers * len(endpoints)) as pool:
            for fut in cf.as_completed([pool.submit(run_s1, b) for b in batches]):
                rows = fut.result()
                con.executemany("INSERT OR REPLACE INTO stage1_top VALUES (?, ?, ?, ?, ?)", rows)
                con.commit()
                fin += len(rows)
                if fin % 2048 < args.batch_size or fin == len(todo1):
                    dt = max(time.time() - t0, 0.1)
                    print(f"  [stage1] {fin:,}/{len(todo1):,} ({fin/dt:.0f} ctx/s)", flush=True)

    # --- STAGE 2: 2-token 1-step expansion (len 3..5 ONLY) ---
    done2 = set(con.execute("SELECT mode, ctx, t1 FROM stage2_ext"))
    todo2 = []
    for m, k, t1_json in con.execute("SELECT mode, ctx, t1_json FROM stage1_top"):
        for t1, lp1 in json.loads(t1_json):
            if (m, k, t1) not in done2:
                todo2.append(((m, k, t1), float(lp1)))
    print(f"[stage2] 2-token expansion cached={len(done2):,} todo={len(todo2):,}", flush=True)
    if todo2:
        avail = make_endpoint_pool(endpoints, args.workers)
        batches = [todo2[i : i + args.batch_size] for i in range(0, len(todo2), args.batch_size)]

        def run_s2(batch):
            ep = avail.get()
            try:
                resp = fs.post(ep[0] + "/completions", api_key, {
                    "model": ep[1],
                    "prompt": [PREFIXES[m] + k + t1 for (m, k, t1), _ in batch],
                    "max_tokens": 1, "logprobs": args.logprobs, "temperature": 0,
                })
                out = []
                for ((m, k, t1), lp1), ch in zip(batch, ordered_choices(resp, len(batch))):
                    top = (ch.get("logprobs") or {}).get("top_logprobs", [{}])[0] or {}
                    hits = []
                    for t2, full_w in v2_by_t1.get(t1, ()):
                        if 3 <= len(k) + len(full_w) <= 5 and t2 in top:
                            if len(k) >= 2 and full_w == k:
                                continue
                            clp = lp1 + float(top[t2])
                            if clp >= -8.0:
                                hits.append([full_w, round(clp, 4)])
                    out.append((m, k, t1, json.dumps(hits, ensure_ascii=False)))
                return out
            finally:
                avail.put(ep)

        t0 = time.time()
        fin = 0
        with cf.ThreadPoolExecutor(max_workers=args.workers * len(endpoints)) as pool:
            for fut in cf.as_completed([pool.submit(run_s2, b) for b in batches]):
                rows = fut.result()
                con.executemany("INSERT OR REPLACE INTO stage2_ext VALUES (?, ?, ?, ?)", rows)
                con.commit()
                fin += len(rows)
                if fin % 2048 < args.batch_size or fin == len(todo2):
                    dt = max(time.time() - t0, 0.1)
                    print(f"  [stage2] {fin:,}/{len(todo2):,} ({fin/dt:.0f} ext/s)", flush=True)

    # --- STAGE 3: High-risk Bayesian Homophone-Context Trap Audit (on pruned entries ONLY!) ---
    raw = assemble_pure27b(con, lex, min_pmi=args.min_pmi, min_clp=args.min_clp, top_per_ctx=args.top_per_ctx)
    suspects = find_high_risk_suspects(raw, lex)
    done_plp = {w for (w,) in con.execute("SELECT phrase FROM phrase_lp")}
    need_phrases = sorted({p for pair in suspects for p in pair if p not in done_plp})
    print(f"[stage3-trap] raw={len(raw):,} high_risk_suspects={len(suspects):,} new_phrases_todo={len(need_phrases):,}", flush=True)
    if need_phrases:
        score_and_save_phrases(
            con, need_phrases, endpoints, api_key, plen_gen, PREFIXES["gen"],
            args.workers, args.batch_size, "stage3-trap",
        )

    con.close()
    print("[distill] ALL STAGES COMPLETE!", flush=True)


def pmi_scale(clp: float, pmi: float, boost: float = 0.0) -> int:
    fluency_adj = max(-2.0, min(1.8, (clp + 4.8) * 0.55))
    eff_bonus = 1.4 + 0.72 * pmi + fluency_adj + boost
    return max(154_000, min(232_000, round((14.0 + eff_bonus) * 10_000.0)))


def rear_scale(eos_lp: float) -> int:
    return max(196_000, min(232_000, round((20.0 + (eos_lp + 2.6) * 1.45) * 10_000.0)))


def assemble_pure27b(
    con: sqlite3.Connection,
    lex: Lexicon,
    min_pmi: float = 2.4,
    min_clp: float = -7.2,
    top_per_ctx: int = 24,
) -> dict[str, int]:
    scores_lp = load_scores_db(lex)
    # 1. Exact empirical marginal P_marginal(w2 | mode) directly from Stage 1 + Stage 2!
    mode_cnt = collections.Counter()
    prob_sum = collections.defaultdict(float)
    s1_rows = list(con.execute("SELECT mode, ctx, eos_lp, hits_json FROM stage1_top"))
    for m, k, eos_lp, hj in s1_rows:
        mode_cnt[m] += 1
        for w2, clp in json.loads(hj):
            prob_sum[(m, w2)] += math.exp(float(clp))
    s2_rows = list(con.execute("SELECT mode, ctx, hits_json FROM stage2_ext"))
    for m, k, hj in s2_rows:
        for w2, clp in json.loads(hj):
            prob_sum[(m, w2)] += math.exp(float(clp))

    emp_lp = {
        (m, w2): math.log((ps + 1e-6) / (mode_cnt[m] or 1))
        for (m, w2), ps in prob_sum.items()
    }

    out: dict[str, int] = {}
    for m, k, eos_lp, hj in s1_rows:
        if float(eos_lp) >= -2.85 and 2 <= len(k) <= 4:
            rk = k + "$"
            rv = rear_scale(float(eos_lp))
            if rv > out.get(rk, 0):
                out[rk] = rv
        boost = 0.65 if m == "tech" else 0.15
        scored = []
        for w2, clp in json.loads(hj):
            col = k + w2
            if not (3 <= len(col) <= 5) or lex.is_broken_3char_prefix(col):
                continue
            clp = float(clp)
            if clp < min_clp:
                continue
            # Conservative unbiased baseline (empirical marginal blended gently with unbiased scores.sqlite3)
            base_lp = max(emp_lp.get((m, w2), -14.0), scores_lp.get(w2, -14.0) - 2.2)
            pmi = clp - base_lp
            if pmi >= min_pmi:
                scored.append((clp + 0.65 * pmi, col, clp, pmi))
        scored.sort(reverse=True)
        for _, col, clp, pmi in scored[:top_per_ctx]:
            gv = pmi_scale(clp, pmi, boost=boost)
            if gv > out.get(col, 0):
                out[col] = gv

    for m, k, hj in s2_rows:
        boost = 0.65 if m == "tech" else 0.15
        for w2, clp in json.loads(hj):
            col = k + w2
            if not (3 <= len(col) <= 5) or lex.is_broken_3char_prefix(col):
                continue
            clp = float(clp)
            if clp < min_clp - 0.5:
                continue
            base_lp = max(emp_lp.get((m, w2), -14.0), scores_lp.get(w2, -14.0) - 2.2)
            pmi = clp - base_lp
            if pmi >= min_pmi + 0.2:
                gv = pmi_scale(clp, pmi, boost=boost)
                if gv > out.get(col, 0):
                    out[col] = gv

    # Spoken/grammatical exact-PMI pairs (keep exact pair ulp, NOT crushed by conservative shift!)
    for a, b, clp, ulp in con.execute("SELECT a, b, clp, ulp FROM pairs"):
        col = a + b
        if not (3 <= len(col) <= 5) or lex.is_broken_3char_prefix(col):
            continue
        pmi = float(clp) - float(ulp)
        if float(clp) >= -10.5 and (pmi >= 1.85 or float(clp) >= -2.8):
            gv = pmi_scale(float(clp), max(pmi, 2.6 if float(clp) >= -2.8 else 0.0), boost=0.35)
            if gv > out.get(col, 0):
                out[col] = gv

    # Cohesion boost for technical CS/AI/IT 3..5 char compound terms (so 词元化/合并访存/显存碎片/低秩自适应 win over split homophones!)
    for w, wt in lex.by_tier.get("domain_tech", []):
        if 3 <= len(w) <= 5 and HAN_RE.fullmatch(w) and wt >= 500:
            lp = scores_lp.get(w, -16.0)
            if lp >= -18.0:
                gv = min(215_000, max(176_000, round(176_000 + (lp + 14.0) * 3500)))
                if gv > out.get(w, 0):
                    out[w] = gv

    for rk, rv in SAFE_REAR1.items():
        out[rk] = rv
    return out


def find_high_risk_suspects(entries: dict[str, int], lex: Lexicon) -> list[tuple[str, str]]:
    """Targeted high-risk suspects ONLY (len 3..4 non-dict entries with a dominant char or 2-char exact/fuzzy homophone)."""
    suspects: list[tuple[str, str]] = []
    for k in entries:
        if k.endswith("$") or k in lex.all_words or len(k) > 4:
            continue
        if k[0] in lex.dom_char and (k[:2] not in lex.all_words or lex.all_words.get(k[:2], 0) < 20_000):
            suspects.append((k, lex.dom_char[k[0]] + k[1:]))
        if k[-1] in lex.dom_char and k[-2:] not in lex.all_words:
            suspects.append((k, k[:-1] + lex.dom_char[k[-1]]))
        for pos in (0, len(k) - 2):
            sub = k[pos : pos + 2]
            for dom_sub in lex.dom_word2.get(sub, ()):
                w_dom = k[:pos] + dom_sub + k[pos + 2 :]
                if w_dom != k:
                    suspects.append((k, w_dom))
    return suspects


def rescale_linear(kv: dict[str, int], col_lo: int, col_hi: int, rear_lo: int, rear_hi: int) -> dict[str, int]:
    out = {}
    for k, v in kv.items():
        if k.endswith("$"):
            t = max(0.0, min(1.0, (v - 196_000) / 36_000.0))
            out[k] = round(rear_lo + t * (rear_hi - rear_lo))
        else:
            t = max(0.0, min(1.0, (v - 154_000) / 78_000.0))
            out[k] = round(col_lo + t * (col_hi - col_lo))
    return out


def compile_gram(name: str, kv: dict[str, int]) -> Path:
    builder = ensure_builder()
    tsv = OUT_DIR / f"{name}.tsv"
    gdb = OUT_DIR / f"{name}.gram"
    tsv.write_text("\n".join(f"{k}\t{v}" for k, v in kv.items()) + "\n", encoding="utf-8")
    subprocess.run([str(builder), "build", str(tsv), str(gdb)], check=True)
    return gdb


def cmd_build(args) -> Path:
    if not DB_PATH.is_file():
        raise SystemExit(f"{DB_PATH} not found. Run `distill` first.")
    lex = Lexicon()
    con = sqlite3.connect(str(DB_PATH))
    raw = assemble_pure27b(con, lex, min_pmi=args.min_pmi, min_clp=args.min_clp, top_per_ctx=args.top_per_ctx)
    phrase_lp = {w: float(lp) for w, lp in con.execute("SELECT phrase, lp FROM phrase_lp")}
    con.close()

    suspects = find_high_risk_suspects(raw, lex)
    purged: set[str] = set()
    rescued: dict[str, int] = {}
    for w, w_dom in suspects:
        if w in phrase_lp and w_dom in phrase_lp and phrase_lp[w_dom] > phrase_lp[w] + args.trap_margin:
            purged.add(w)
            if w_dom not in raw and phrase_lp[w_dom] >= -12.0:
                rescued[w_dom] = max(rescued.get(w_dom, 0), raw[w])

    clean = {k: v for k, v in raw.items() if k not in purged}
    for k, v in rescued.items():
        if k not in clean and not lex.is_broken_3char_prefix(k):
            clean[k] = v

    print(f"[build] raw={len(raw):,} purged={len(purged):,} rescued={len(rescued):,} final={len(clean):,}", flush=True)
    scaled = rescale_linear(clean, args.col_lo, args.col_hi, args.rear_lo, args.rear_hi)
    gdb = compile_gram(args.name, scaled)
    if args.install:
        shutil.copy2(gdb, ROOT / "qwen-zh-hans.gram")
        print(f"[build] INSTALLED {gdb} -> {ROOT / 'qwen-zh-hans.gram'}", flush=True)
    return gdb


def cmd_eval(args) -> None:
    cand = Path(args.gram) if args.gram else (OUT_DIR / f"{args.name}.gram")
    if not cand.is_file():
        raise SystemExit(f"Candidate gram not found: {cand}")

    schema_txt = (ROOT / "lufs_flypy.schema.yaml").read_text(encoding="utf-8")
    transforms = [(p, re.sub(r"\$(\d)", r"\\g<\1>", r)) for p, r in re.findall(r"^    - xform/([^/]+)/([^/]*)/$", schema_txt, re.M)]
    src_t, dst_t = re.search(r"^    - xlit/([^/]+)/([^/]+)/$", schema_txt, re.M).groups()

    def to_flypy(py_spaced: str) -> str:
        out = []
        for syl in py_spaced.split():
            s = syl
            for pat, rep in transforms:
                s = re.sub(pat, rep, s)
            out.append(s.translate(str.maketrans(src_t, dst_t)))
        return "".join(out)

    ns = {}
    exec((LEGACY_FREQ_CACHE / "real_typing_audit.py").read_text(encoding="utf-8").split("# Test BOTH continuous")[0], ns)
    bench_a_sep = list(ns["items_sep"]) + [
        ("有些问题挺严重的", "you xie wen ti ting yan zhong de"),
        ("我再添把火加把油", "wo zai tian ba huo jia ba you"),
        ("这个日常的也打错了", "zhe ge ri chang de ye da cuo le"),
        ("既然是我们自己蒸馏的", "ji ran shi wo men zi ji zheng liu de"),
        ("然后你这个任务在晚上弄", "ran hou ni zhe ge ren wu zai wan shang nong"),
        ("白天会影响到别人", "bai tian hui ying xiang dao bie ren"),
        ("复制保存单独一行没必要", "fu zhi bao cun dan du yi hang mei bi yao"),
        ("然后不同缩放下的问题没有处理好", "ran hou bu tong suo fang xia de wen ti mei you chu li hao"),
        ("然后多次分析的也优化一下", "ran hou duo ci fen xi de ye you hua yi xia"),
        ("怎么让其只从最后多少多少行开始", "zen me rang qi zhi cong zui hou duo shao duo shao hang kai shi"),
        ("现在跑得怎么样了", "xian zai pao de zen me yang le"),
        ("还是小电池", "hai shi xiao dian chi"),
        ("还好其实", "hai hao qi shi"),
        ("好好准备下体现你对这个的重视程度", "hao hao zhun bei xia ti xian ni dui zhe ge de zhong shi cheng du"),
        ("已经改完你验收一下", "yi jing gai wan ni yan shou yi xia"),
        ("你俩加起来", "ni lia jia qi lai"),
        ("多次分析的", "duo ci fen xi de"),
        ("大哥怎么样了", "da ge zen me yang le"),
        ("好留作记录", "hao liu zuo ji lu"),
    ]
    bench_a_pin = [(s, py.replace(" ", "")) for s, py in bench_a_sep]
    bench_a_fly = [(s, to_flypy(py)) for s, py in bench_a_sep]
    bench_b = []
    for line in (TOOLS / "experiments/rime-qwen-freq/bench/bench_cases.tsv").read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        cat, mode, _, _, py, exp = line.split("\t")
        if mode in ("sentence", "phrase") and cat != "cs_mixed":
            bench_b.append((exp, py, cat))

    def run_one(label: str, gpath: Path, with_fuzzy: bool):
        with tempfile.TemporaryDirectory(prefix="rime-gram-eval-") as td:
            ud = Path(td)
            for name in (
                "default.yaml", "extended.dict.yaml", "lufs_symbols.yaml", "custom_phrase.txt",
                "lufs_flypy.schema.yaml", "lufs_pinyin.schema.yaml", "lufs_mspy.schema.yaml",
                "lufs_dpy.schema.yaml", "lufs_pyjj.schema.yaml", "predict.db",
            ):
                shutil.copy2(ROOT / name, ud / name)
            if with_fuzzy:
                for cf_name in ("lufs_pinyin.custom.yaml", "lufs_flypy.custom.yaml"):
                    if (ROOT / cf_name).is_file():
                        shutil.copy2(ROOT / cf_name, ud / cf_name)
            shutil.copy2(gpath, ud / "qwen-zh-hans.gram")
            for d in ("dicts", "lua", "opencc"):
                shutil.copytree(ROOT / d, ud / d)
            subprocess.run([str(dl.RIME_DEPLOYER), "--build", str(ud), str(dl.SQUIRREL_SHARED)], check=True, capture_output=True)

            def probe(items, schema):
                payload = "\n".join(f"{code} {w}" for w, code in items) + "\n"
                out = subprocess.run([str(dl.TOP1_PROBE), str(ud), str(dl.SQUIRREL_SHARED), schema],
                                     input=payload, capture_output=True, text=True, check=True)
                return [tuple(l.split("\t")) for l in out.stdout.splitlines()]

            ra_p = probe(bench_a_pin, "lufs_pinyin")
            ra_f = probe(bench_a_fly, "lufs_flypy")
            rb_p = probe([(w, py) for w, py, _ in bench_b], "lufs_pinyin")
            ok_ap = sum(1 for m, _, _ in ra_p if m == "1")
            ok_af = sum(1 for m, _, _ in ra_f if m == "1")
            ok_b = sum(1 for m, _, _ in rb_p if m == "1")
            by_cat = collections.Counter()
            for (m, _, _), (_, _, cat) in zip(rb_p, bench_b):
                if m == "1":
                    by_cat[cat] += 1
            sz = gpath.stat().st_size / (1024 * 1024)
            print(
                f"{label:32s} ({sz:4.1f}MB) | "
                f"A_pin={ok_ap:2d}/{len(ra_p)} ({ok_ap/len(ra_p):5.1%}) | "
                f"A_fly={ok_af:2d}/{len(ra_f)} ({ok_af/len(ra_f):5.1%}) | "
                f"B={ok_b:3d}/{len(rb_p)} ({ok_b/len(rb_p):5.1%}) "
                f"[cs={by_cat['cs_sentence']}/40 d={by_cat['daily_guard']}/15 t={by_cat['wiki_typo_trap']}/12]"
            )
            return ra_p

    print("\n=== HEAD-TO-HEAD EVALUATION ===")
    run_one("current qwen-zh-hans (exact)", ROOT / "qwen-zh-hans.gram", False)
    ra_new = run_one("NEW pure 27B v2 (exact)", cand, False)
    run_one("current qwen-zh-hans (FUZZY)", ROOT / "qwen-zh-hans.gram", True)
    ra_new_fz = run_one("NEW pure 27B v2 (FUZZY)", cand, True)
    print("\n--- NEW pure 27B v2 misses (FUZZY) ---")
    for m, exp, got in ra_new_fz:
        if m != "1":
            print(f"  EXP: {exp}\n  GOT: {got}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("plan", "check-api", "distill", "build", "eval", "all"):
        sp = sub.add_parser(name)
        sp.add_argument("--workers", type=int, default=2)
        sp.add_argument("--batch-size", type=int, default=16)
        sp.add_argument("--logprobs", type=int, default=120)
        sp.add_argument("--allow-high-concurrency", action="store_true")
        sp.add_argument("--name", default="qwen27b_v2_clean")
        sp.add_argument("--min-pmi", type=float, default=2.4)
        sp.add_argument("--min-clp", type=float, default=-7.2)
        sp.add_argument("--top-per-ctx", type=int, default=24)
        sp.add_argument("--trap-margin", type=float, default=0.9)
        sp.add_argument("--col-lo", type=int, default=108_000)
        sp.add_argument("--col-hi", type=int, default=176_000)
        sp.add_argument("--rear-lo", type=int, default=144_000)
        sp.add_argument("--rear-hi", type=int, default=184_000)
        sp.add_argument("--install", action="store_true")
        sp.add_argument("--gram", default="")
    args = p.parse_args()
    if args.cmd == "plan":
        cmd_plan(args)
    elif args.cmd == "check-api":
        cmd_check_api(args.logprobs)
    elif args.cmd == "distill":
        cmd_distill(args)
    elif args.cmd == "build":
        cmd_build(args)
    elif args.cmd == "eval":
        cmd_eval(args)
    elif args.cmd == "all":
        cmd_check_api(args.logprobs)
        cmd_distill(args)
        cmd_build(args)
        cmd_eval(args)


if __name__ == "__main__":
    main()
