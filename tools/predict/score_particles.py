#!/usr/bin/env python3
"""Score BPE-safe conditional probabilities P(的/地/得 | ctx + key) via local vLLM.

Writes reusable SQLite cache `tools/.cache/predict/particles.sqlite3` so
`tools/predict/build.py` can selectively include grammatically natural 的/地/得
continuations offline without spamming greetings, dates, or plain nouns.
"""
from __future__ import annotations

import argparse
import concurrent.futures as futures
from pathlib import Path
import queue
import sqlite3
import sys
import time

HERE = Path(__file__).resolve().parent
TOOLS = HERE.parent
ROOT = TOOLS.parent
for _p in (str(HERE), str(TOOLS / "freq")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import build as pb
import scorer as fs

DEFAULT_DB = TOOLS / ".cache" / "predict" / "particles.sqlite3"
CONTEXTS = ("。", "，")
PARTICLES = ("的", "地", "得")
SKIP_ENDINGS = set("的地得了吗呢吧啊呀嘛哦着过")
BATCH_KEYS = 8  # 8 keys * 4 prompts = 32 prompts per HTTP request


def init_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    con.execute("PRAGMA journal_mode=WAL")
    con.execute(
        "CREATE TABLE IF NOT EXISTS particles ("
        "key TEXT PRIMARY KEY, "
        "lp_de REAL NOT NULL, "
        "lp_di REAL NOT NULL, "
        "lp_de2 REAL NOT NULL)"
    )
    con.commit()
    return con


def collect_target_keys() -> list[str]:
    chars = pb.read_dict("base_chars")
    core = pb.read_dict("base_core")
    ext_common = pb.read_dict("ext_common")
    domain_tech = pb.read_dict("domain_tech")
    overrides = pb.manual_rows(HERE / "overrides.tsv", chars)
    everyday = pb.manual_rows(HERE / "everyday.tsv", chars)
    legacy = pb.read_legacy(pb.LEGACY, chars)

    targets: set[str] = set()
    targets.update(everyday.keys())
    # Top core & common words + high-freq single chars
    for w, wt in core.items():
        if wt >= 15_000:
            targets.add(w)
    for w, wt in ext_common.items():
        if wt >= 25_000:
            targets.add(w)
    for w, wt in domain_tech.items():
        if wt >= 30_000:
            targets.add(w)
    for ch, wt in chars.items():
        if wt >= 200_000:
            targets.add(ch)
    # Any legacy key that actually had 的/地/得
    for k, counter in legacy.items():
        if any(p in counter for p in PARTICLES):
            targets.add(k)

    clean = [
        k for k in sorted(targets)
        if 1 <= len(k) <= pb.MAX_CONTEXT
        and k not in overrides
        and k not in pb.PLACE_KEYS
        and k[-1] not in SKIP_ENDINGS
        and pb.valid(k, chars, pb.MAX_CONTEXT)
    ]
    return clean


def prefix_token_lengths(endpoint: tuple[str, str], api_key: str) -> dict[str, int]:
    base, model = endpoint
    lengths: dict[str, int] = {}
    for ctx in CONTEXTS:
        res = fs.post(base + "/completions", api_key, {
            "model": model,
            "prompt": ctx,
            "max_tokens": 0,
            "echo": True,
            "prompt_logprobs": 0,
        })
        lengths[ctx] = len(res["choices"][0]["prompt_logprobs"])
    return lengths


def score_key_batch(
    endpoint: tuple[str, str],
    api_key: str,
    pref_lens: dict[str, int],
    keys: list[str],
) -> list[tuple[str, float, float, float]]:
    base, model = endpoint
    sums = {k: [0.0, 0.0, 0.0] for k in keys}
    for ctx in CONTEXTS:
        plen = pref_lens[ctx]
        prompts: list[str] = []
        for k in keys:
            prompts.append(ctx + k)
            for p in PARTICLES:
                prompts.append(ctx + k + p)
        res = fs.post(base + "/completions", api_key, {
            "model": model,
            "prompt": prompts,
            "max_tokens": 0,
            "echo": True,
            "prompt_logprobs": 0,
        })
        choices = sorted(res["choices"], key=lambda c: c["index"])
        for i, k in enumerate(keys):
            chunk = choices[i * 4 : (i + 1) * 4]
            lps = [
                sum(list(d.values())[0]["logprob"] for d in ch["prompt_logprobs"][plen:] if d)
                for ch in chunk
            ]
            base_lp = lps[0]
            for j in range(3):
                sums[k][j] += (lps[j + 1] - base_lp) / len(CONTEXTS)
    return [(k, sums[k][0], sums[k][1], sums[k][2]) for k in keys]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--workers", type=int, default=16, help="concurrent workers per vLLM endpoint")
    args = parser.parse_args()

    con = init_db(args.db)
    existing = {r[0] for r in con.execute("SELECT key FROM particles")}
    targets = collect_target_keys()
    todo = [k for k in targets if k not in existing]
    print(f"[particles] targets={len(targets):,}, cached={len(existing):,}, todo={len(todo):,}", flush=True)
    if not todo:
        return

    endpoints, api_key = fs.model_settings()
    pref_lens_by_ep = {ep: prefix_token_lengths(ep, api_key) for ep in endpoints}
    batches = [todo[i : i + BATCH_KEYS] for i in range(0, len(todo), BATCH_KEYS)]
    q: queue.Queue[list[str] | None] = queue.Queue()
    for b in batches:
        q.put(b)
    total_workers = len(endpoints) * args.workers
    for _ in range(total_workers):
        q.put(None)

    results_q: queue.Queue[list[tuple[str, float, float, float]]] = queue.Queue()
    t0 = time.monotonic()

    def worker(ep: tuple[str, str]) -> None:
        plens = pref_lens_by_ep[ep]
        while True:
            b = q.get()
            if b is None:
                return
            rows = score_key_batch(ep, api_key, plens, b)
            results_q.put(rows)

    with futures.ThreadPoolExecutor(max_workers=total_workers) as pool:
        futs = [pool.submit(worker, ep) for ep in endpoints for _ in range(args.workers)]
        done_batches = 0
        pending_rows: list[tuple[str, float, float, float]] = []
        while done_batches < len(batches):
            rows = results_q.get()
            pending_rows.extend(rows)
            done_batches += 1
            if len(pending_rows) >= 512 or done_batches == len(batches):
                con.executemany(
                    "INSERT OR REPLACE INTO particles (key, lp_de, lp_di, lp_de2) VALUES (?, ?, ?, ?)",
                    pending_rows,
                )
                con.commit()
                pending_rows.clear()
                if done_batches % 200 == 0 or done_batches == len(batches):
                    dt = time.monotonic() - t0
                    scored_keys = min(len(todo), done_batches * BATCH_KEYS)
                    print(
                        f"[particles] {scored_keys:,}/{len(todo):,} keys "
                        f"({done_batches * 2:,} reqs, {scored_keys / max(dt, 0.1):.0f} keys/s)",
                        flush=True,
                    )
        for f in futs:
            f.result()

    dt = time.monotonic() - t0
    print(
        f"[particles] DONE: scored={len(todo):,} keys ({len(batches) * 2:,} API reqs) in {dt:.1f}s -> {args.db}",
        flush=True,
    )
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "docs"))
    import update_ledger
    update_ledger.refresh_ledger(quiet=True)


if __name__ == "__main__":
    main()
