#!/usr/bin/env python3
"""Mine competing Rime outputs, score them with a teacher, and build a candidate gram."""
from __future__ import annotations

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import statistics
import subprocess
import sys
import tempfile

import build_gram as bg

sys.path.insert(0, str(bg.TOOLS / "bench"))
import run_bench as bench

# Whole-sentence continuation prompts (avoid single-word quote-closing bias of frequency_scores.CONTEXTS)
SENTENCE_CONTEXTS: tuple[tuple[str, str], ...] = (
    ("neutral", "常见中文语句："),
    ("formal", "下面是一段规范的中文表述：\n"),
    ("chat", "平时说话的时候会说："),
)


@dataclass(frozen=True)
class Sample:
    source: str
    text: str
    pinyin: tuple[str, ...]


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def resolve_fuzzy_rules(selections: list[list[str]] | None) -> tuple[str, ...]:
    if not selections:
        return ()
    enabled = {
        pair
        for group in selections
        for name in group
        for pair in bench.FUZZY_GROUPS.get(name, (name,))
    }
    return tuple(pair for pair in bench.FUZZY_RULES if pair in enabled)


def read_corpus(path: Path, lex: bg.Lexicon) -> tuple[list[Sample], set[str]]:
    samples = []
    seen = set()
    sources = set()
    with path.open(encoding="utf-8") as corpus:
        for line_no, raw in enumerate(corpus, 1):
            line = raw.rstrip("\r\n")
            if not line or line.startswith("#"):
                continue
            columns = line.split("\t")
            if len(columns) != 3:
                raise ValueError(f"{path}:{line_no}: expected source, text and spaced pinyin")
            source, text, pinyin = columns
            syllables = tuple(pinyin.split())
            if (
                not source.strip()
                or not 3 <= len(text) <= 40
                or not bg.HAN_RE.fullmatch(text)
                or len(text) != len(syllables)
                or any(py not in lex.char_pys.get(char, ()) for char, py in zip(text, syllables))
            ):
                raise ValueError(f"{path}:{line_no}: invalid source, Han text or pinyin")
            sources.add(source.strip())
            if text not in seen:
                seen.add(text)
                samples.append(Sample(source.strip(), text, syllables))
    if not samples:
        raise ValueError(f"{path}: empty corpus")
    return samples, sources


def input_variants(sample: Sample, encode_syllable) -> list[tuple[str, str]]:
    full = tuple(map(encode_syllable, sample.pinyin))
    full_code = "".join(full)
    variants = [("full", full_code)]
    if len(full) >= 4:
        span = 2
        if len(full) == 4:
            start = 1
        else:
            start = 1 + int(digest(sample.text.encode())[:8], 16) % (len(full) - 3)
        mixed = tuple(code[:1] if start <= i < start + span else code for i, code in enumerate(full))
    else:
        # 3-char phrase: abbreviate 1 deterministically chosen syllable
        idx = int(digest(sample.text.encode())[:8], 16) % len(full)
        mixed = tuple(code[:1] if i == idx else code for i, code in enumerate(full))
    mixed_code = "".join(mixed)
    if mixed_code != full_code:
        variants.append(("mixed", mixed_code))
    return variants


def compile_fuzzy_transforms(schema: str, fuzzy_rules: tuple[str, ...]) -> list[tuple[re.Pattern[str], str]]:
    transforms: list[tuple[re.Pattern[str], str]] = []
    for pair in fuzzy_rules:
        if pair == "uan-uang" and schema != "lufs_pinyin":
            continue
        for rule in bench.FUZZY_RULES[pair]:
            match = re.match(r"derive/([^/]+)/([^/]*)/", rule)
            if match:
                pat, rep = match.group(1), re.sub(r"\$(\d)", r"\\g<\1>", match.group(2))
                transforms.append((re.compile(pat), rep))
    return transforms


def make_syllable_matcher(schema: str, encode_syllable, fuzzy_rules: tuple[str, ...]):
    """Return cached syllable -> tuple of accepted key strings (exact, fuzzy, optional abbrev)."""
    fuzzy_transforms = compile_fuzzy_transforms(schema, fuzzy_rules)
    is_full_pinyin = schema == "lufs_pinyin"
    cache: dict[tuple[str, bool], tuple[str, ...]] = {}

    def forms(syllable: str, allow_abbrev: bool) -> tuple[str, ...]:
        key = (syllable, allow_abbrev)
        cached = cache.get(key)
        if cached is not None:
            return cached
        pinyins = {syllable}
        if fuzzy_transforms:
            frontier = {syllable}
            for _ in range(2):
                nxt = set()
                for py in frontier:
                    for pat, rep in fuzzy_transforms:
                        derived = pat.sub(rep, py)
                        if derived != py and derived not in pinyins:
                            pinyins.add(derived)
                            nxt.add(derived)
                frontier = nxt
                if not frontier:
                    break
        codes = {encode_syllable(py) for py in pinyins}
        if allow_abbrev:
            abbrevs = set()
            for code in codes:
                if code:
                    abbrevs.add(code[:1])
                if is_full_pinyin and len(code) >= 2 and code[:2] in ("zh", "ch", "sh"):
                    abbrevs.add(code[:2])
            codes |= abbrevs
        result = tuple(sorted(codes, key=len, reverse=True))
        cache[key] = result
        return result

    return forms


def match_word_in_code(
    syllables: list[str],
    code: str,
    start_pos: int,
    allow_abbrev: bool,
    syllable_forms,
) -> set[int]:
    """Return all end positions in `code` reachable by matching `syllables` from `start_pos`."""
    positions = {start_pos}
    code_len = len(code)
    for syl in syllables:
        nxt: set[int] = set()
        opts = syllable_forms(syl, allow_abbrev)
        for pos in positions:
            for opt in opts:
                end = pos + len(opt)
                if end <= code_len and code.startswith(opt, pos):
                    nxt.add(end)
        if not nxt:
            return set()
        positions = nxt
    return positions


def lookup_octagram_keys(
    text: str,
    code: str,
    allow_abbrev: bool,
    syllable_forms,
    lex: bg.Lexicon,
    min_len: int = 3,
    max_len: int = 5,
) -> set[tuple[int, int, bool]]:
    """Enumerate exact (start, end, is_rear) spans that Rime Poet + Octagram queries on `text` for `code`.

    Matches concatenated `code` via 2D DP `(char_idx, code_idx)` so full-pinyin syllable re-merging,
    double-pinyin, mixed jianpin, and fuzzy pinyin are all handled faithfully.
    Every collocation span always terminates at a complete dictionary word boundary (`end == right`),
    matching `librime` `Poet::MakeSentenceWithStrategy` + `Octagram::Query`.
    """
    size = len(text)
    code_len = len(code)
    # Forward DP: reachable states (char_idx, code_idx) and word transitions
    transitions: dict[tuple[int, int], list[tuple[int, int]]] = defaultdict(list)
    reachable = {(0, 0)}
    by_char: list[set[int]] = [set() for _ in range(size + 1)]
    by_char[0].add(0)

    for start in range(size):
        code_positions = by_char[start]
        if not code_positions:
            continue
        max_end = min(start + 8, size)
        for end in range(start + 1, max_end + 1):
            word = text[start:end]
            pinyins = lex.word_pys.get(word)
            if not pinyins:
                continue
            syl_lists = [py.split() for py in pinyins if len(py.split()) == end - start]
            if not syl_lists:
                continue
            for cpos in tuple(code_positions):
                matched_ends: set[int] = set()
                for syls in syl_lists:
                    matched_ends.update(match_word_in_code(syls, code, cpos, allow_abbrev, syllable_forms))
                for cend in matched_ends:
                    nxt = (end, cend)
                    transitions[(start, cpos)].append(nxt)
                    if nxt not in reachable:
                        reachable.add(nxt)
                        by_char[end].add(cend)

    goal = (size, code_len)
    if goal not in reachable:
        return set()

    # Backward pruning to states that actually reach (size, code_len)
    reverse_edges: dict[tuple[int, int], list[tuple[int, int]]] = defaultdict(list)
    for src, dsts in transitions.items():
        for dst in dsts:
            reverse_edges[dst].append(src)

    live = {goal}
    stack = [goal]
    while stack:
        node = stack.pop()
        for prev in reverse_edges.get(node, ()):
            if prev not in live:
                live.add(prev)
                stack.append(prev)

    if (0, 0) not in live:
        return set()

    # Collapse live state edges into valid character-level word-graph edges,
    # keeping edges that lie on or near (within 4.0 nats of) the optimal dict-prior segmentation
    # so single-character splits of strong multi-character words (e.g. 常见 -> 常|见) do not pollute keys.
    char_edges: list[set[int]] = [set() for _ in range(size + 1)]
    for src, dsts in transitions.items():
        if src not in live:
            continue
        u = src[0]
        for dst in dsts:
            if dst in live:
                char_edges[u].add(dst[0])

    word_step_penalty = 18.420680743952367 + 6.0

    def edge_score(u: int, v: int) -> float:
        wt = max(lex.all_words.get(text[u:v], 1), 1)
        return math.log(wt) - word_step_penalty

    fwd = [-1e18] * (size + 1)
    fwd[0] = 0.0
    for u in range(size):
        if fwd[u] <= -1e17:
            continue
        for v in char_edges[u]:
            cand = fwd[u] + edge_score(u, v)
            if cand > fwd[v]:
                fwd[v] = cand

    bwd = [-1e18] * (size + 1)
    bwd[size] = 0.0
    for u in range(size - 1, -1, -1):
        for v in char_edges[u]:
            cand = edge_score(u, v) + bwd[v]
            if cand > bwd[u]:
                bwd[u] = cand

    best_total = fwd[size]
    outgoing: list[set[int]] = [set() for _ in range(size + 1)]
    incoming: list[set[int]] = [set() for _ in range(size + 1)]
    for u in range(size):
        for v in char_edges[u]:
            if fwd[u] + edge_score(u, v) + bwd[v] >= best_total - 4.0:
                outgoing[u].add(v)
                incoming[v].add(u)

    # Enumerate exact Octagram queries:
    # 1. Context (1 or 2 preceding words ending at boundary `u`) suffix + FULL word `text[u:v]`
    # 2. Rear `$` marker for final word `text[u:size]` (len 2..4)
    keys: set[tuple[int, int, bool]] = set()
    for u in range(size):
        if not outgoing[u]:
            continue
        left_starts = set(incoming[u])
        for prev in incoming[u]:
            left_starts.update(incoming[prev])
        for v in outgoing[u]:
            wlen = v - u
            if v == size and 2 <= wlen <= 4:
                keys.add((u, v, True))
            if u > 0 and left_starts:
                min_ctx_start = min(left_starts)
                s_lo = max(min_ctx_start, v - max_len)
                s_hi = min(u, v - min_len)
                for s in range(s_lo, s_hi + 1):
                    if s < u and min_len <= v - s <= max_len:
                        keys.add((s, v, False))
    return keys


def span_key_text(text: str, span: tuple[int, int, bool]) -> str:
    start, end, is_rear = span
    piece = text[start:end]
    return piece + "$" if is_rear else piece


def diff_clusters(wanted: str, rival: str) -> list[tuple[int, int]]:
    """Group differing positions into independent error spans (merging single-char gaps)."""
    diffs = [i for i, (a, b) in enumerate(zip(wanted, rival)) if a != b]
    if not diffs:
        return []
    clusters: list[tuple[int, int]] = []
    start = prev = diffs[0]
    for pos in diffs[1:]:
        if pos - prev <= 2:
            prev = pos
        else:
            clusters.append((start, prev + 1))
            start = prev = pos
    clusters.append((start, prev + 1))
    return clusters


def changed_span_keys(
    wanted: str,
    rival: str,
    wanted_spans: set[tuple[int, int, bool]],
    rival_spans: set[tuple[int, int, bool]],
    lex: bg.Lexicon,
) -> list[dict[str, list[str]]]:
    """Extract per-error-span asymmetric Octagram keys queried on `wanted` vs `rival`.

    Handles both aligned homophones and cross-segmentation rivals (where `wanted` and `rival`
    query different `(start, end)` intervals covering the same error span), as well as sentences
    with multiple independent errors.
    """
    clusters = diff_clusters(wanted, rival)
    if not clusters:
        return []
    wanted_all_keys = {span_key_text(wanted, sp) for sp in wanted_spans}
    rival_all_keys = {span_key_text(rival, sp) for sp in rival_spans}

    events: list[dict[str, list[str]]] = []
    for d_start, d_end in clusters:
        good = sorted({
            span_key_text(wanted, sp)
            for sp in wanted_spans
            if sp[0] < d_end and sp[1] > d_start
            and (sp[2] or (sp[1] - sp[0] >= 3 and (sp[0] < d_start or sp[1] > d_end or d_end - d_start >= 3)))
            and span_key_text(wanted, sp) not in rival_all_keys
            and not lex.is_broken_3char_prefix(span_key_text(wanted, sp))
        })
        bad = sorted({
            span_key_text(rival, sp)
            for sp in rival_spans
            if sp[0] < d_end and sp[1] > d_start
            and (sp[2] or (sp[1] - sp[0] >= 3 and (sp[0] < d_start or sp[1] > d_end or d_end - d_start >= 3)))
            and span_key_text(rival, sp) not in wanted_all_keys
        })
        if good or bad:
            events.append({"good": good, "bad": bad})
    return events


def replay(
    gram: Path,
    samples: list[Sample],
    top: int,
    schemas: tuple[str, ...] = bench.FUZZY_SCHEMAS,
    fuzzy_rules: tuple[str, ...] = (),
    procs: int = 8,
):
    probe = bench.ensure_probe()
    with tempfile.TemporaryDirectory(prefix="rime-contrastive-") as temp:
        user_dir = Path(temp)
        ready, prisms = bench.build_temp_user_dir(user_dir, gram, fuzzy_rules, schemas=schemas)
        if not ready:
            raise RuntimeError(f"Rime deployment failed for {gram}: {prisms}")
        for schema in schemas:
            encoder = bench.load_schema_encoder(schema)
            codes: dict[str, str] = {}

            def encode_syllable(pinyin: str) -> str:
                if pinyin not in codes:
                    codes[pinyin] = encoder(pinyin)
                return codes[pinyin]

            syllable_forms = make_syllable_matcher(schema, encode_syllable, fuzzy_rules)
            inputs = [
                (sample, kind, code)
                for sample in samples
                for kind, code in input_variants(sample, encode_syllable)
            ]
            commands = [f"TOP\t{top}\t{code}" for _, _, code in inputs]
            k = min(procs, max(1, (len(commands) + 199) // 200))
            if k <= 1:
                rows = bench.run_probe_session(probe, user_dir, schema, commands)
            else:
                chunk_size = (len(commands) + k - 1) // k
                chunks = [commands[i : i + chunk_size] for i in range(0, len(commands), chunk_size)]
                rows = []
                with ThreadPoolExecutor(max_workers=k) as pool:
                    for part in pool.map(lambda ch: bench.run_probe_session(probe, user_dir, schema, ch), chunks):
                        rows.extend(part)
            if len(rows) != len(inputs) or any(len(row) != 3 or row[0] != "TOP" for row in rows):
                raise RuntimeError(f"Invalid probe output for {schema}")
            yield schema, syllable_forms, [
                (*entry, row[2].split("|") if row[2] else [])
                for entry, row in zip(inputs, rows)
            ]


def collect(args) -> None:
    if args.output.exists() or args.output.is_symlink():
        raise ValueError(f"Manifest already exists: {args.output}")
    fuzzy_rules = resolve_fuzzy_rules(args.fuzzy)
    schemas = tuple(args.schemas)
    gram_hash = digest(args.gram.read_bytes())
    lex = bg.Lexicon()
    samples, sources = read_corpus(args.corpus, lex)
    pairs = {}
    for schema, syllable_forms, inputs in replay(args.gram, samples, args.top, schemas, fuzzy_rules):
        for sample, kind, code, candidates in inputs:
            wanted = sample.text
            cutoff = candidates.index(wanted) if wanted in candidates else None
            rivals = [
                rival for rival in candidates[:cutoff]
                if len(rival) == len(wanted) and bg.HAN_RE.fullmatch(rival)
            ]
            if not rivals:
                continue
            allow_abbrev = (kind != "full")
            wanted_spans = lookup_octagram_keys(wanted, code, allow_abbrev, syllable_forms, lex)
            if not wanted_spans:
                continue
            for rival in rivals:
                rival_spans = lookup_octagram_keys(rival, code, allow_abbrev, syllable_forms, lex)
                events = changed_span_keys(wanted, rival, wanted_spans, rival_spans, lex)
                if not events:
                    continue
                pair = pairs.setdefault((wanted, rival), {
                    "source": sample.source, "wanted": wanted, "rival": rival,
                    "events": [], "inputs": [],
                })
                existing = {(tuple(e["good"]), tuple(e["bad"])) for e in pair["events"]}
                for event in events:
                    sig = (tuple(event["good"]), tuple(event["bad"]))
                    if sig not in existing:
                        existing.add(sig)
                        pair["events"].append(event)
                pair["inputs"].append([schema, kind, code])
    if digest(args.gram.read_bytes()) != gram_hash:
        raise ValueError("Base gram changed during collection")
    manifest = {
        "schema_version": 2,
        "gram_sha256": gram_hash,
        "schemas": list(schemas),
        "fuzzy_rules": list(fuzzy_rules),
        "sources": sorted(sources),
        "texts": sorted(digest(sample.text.encode()) for sample in samples),
        "pairs": list(pairs.values()),
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(manifest, output, ensure_ascii=False, indent=2)
        output.write("\n")
    print(f"Collected {len(pairs):,} competing pairs from {len(samples):,} corpus lines -> {args.output}")


def score(args) -> None:
    pairs = json.loads(args.pairs.read_text(encoding="utf-8"))["pairs"]
    texts = {pair[field] for pair in pairs for field in ("wanted", "rival")}
    if not texts:
        raise ValueError("No competing pairs to score")
    fs = bg.fs
    endpoints, key = fs.model_settings(include_reviewers=True)
    matches = [endpoint for endpoint in endpoints if args.teacher is None or endpoint[1] == args.teacher]
    if not matches:
        raise ValueError("Teacher is missing from the configured vLLM endpoints")
    endpoint = matches[0]
    teacher_id = digest(json.dumps(endpoint).encode())
    args.scores.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(args.scores, timeout=45) as db, ThreadPoolExecutor(args.workers) as pool:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE IF NOT EXISTS teacher (id TEXT PRIMARY KEY, model TEXT NOT NULL)")
        db.execute("""
            CREATE TABLE IF NOT EXISTS scores (
                prompt TEXT, text TEXT, logp REAL,
                PRIMARY KEY (prompt, text)
            ) WITHOUT ROWID
        """)
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute("SELECT id FROM teacher").fetchall()
        if previous and previous != [(teacher_id,)]:
            raise ValueError("Use a separate score database for each teacher endpoint")
        db.execute("INSERT OR IGNORE INTO teacher VALUES (?, ?)", (teacher_id, endpoint[1]))
        db.commit()
        for label, prompt in SENTENCE_CONTEXTS:
            done = {text for (text,) in db.execute("SELECT text FROM scores WHERE prompt = ?", (prompt,))}
            missing = sorted(texts - done)
            if missing:
                prefix = fs.post(endpoint[0].removesuffix("/v1") + "/tokenize", key, {
                    "model": endpoint[1], "prompt": prompt, "add_special_tokens": False,
                }, retries=2)["tokens"]
                if not prefix:
                    raise RuntimeError(f"Teacher returned an empty tokenization for {label}")

                def score_batch(batch):
                    return fs.score_batch(endpoint, key, prefix, batch, context=prompt)

                for offset in range(0, len(missing), fs.BATCH_SIZE * args.workers):
                    chunk = missing[offset:offset + fs.BATCH_SIZE * args.workers]
                    batches = [chunk[index:index + fs.BATCH_SIZE] for index in range(0, len(chunk), fs.BATCH_SIZE)]
                    for rows in pool.map(score_batch, batches):
                        db.executemany("INSERT OR REPLACE INTO scores VALUES (?, ?, ?)", [
                            (prompt, text, logp) for text, logp, _, _ in rows
                        ])
                        db.commit()
                        done.update(text for text, _, _, _ in rows)
            print(f"{endpoint[1]} / {label}: {len(texts & done):,}/{len(texts):,} scored", flush=True)
    if not args.skip_ledger:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "docs"))
        import update_ledger
        update_ledger.refresh_ledger(quiet=True)


def gram_entries(path: Path) -> dict[str, int]:
    with tempfile.TemporaryDirectory(prefix="contrastive-gram-") as temp:
        tsv = Path(temp) / "model.tsv"
        subprocess.run([str(bg.ensure_builder()), "dump", str(path), str(tsv)], check=True)
        with tsv.open(encoding="utf-8") as stream:
            return {key: int(weight) for key, weight in (line.rstrip("\n").split("\t") for line in stream)}


def infer_gram_bounds(entries: dict[str, int]) -> tuple[int, int, int, int]:
    col_vals = sorted(v for k, v in entries.items() if not k.endswith("$"))
    rear_vals = sorted(v for k, v in entries.items() if k.endswith("$"))
    col_lo = col_vals[int(len(col_vals) * 0.01)] if col_vals else 108_000
    col_hi = col_vals[int(len(col_vals) * 0.995)] if col_vals else 176_000
    rear_lo = rear_vals[int(len(rear_vals) * 0.02)] if rear_vals else 144_000
    rear_hi = rear_vals[int(len(rear_vals) * 0.99)] if rear_vals else 178_000
    return col_lo, col_hi, rear_lo, rear_hi


def compute_changes(
    pairs: list[dict],
    scores: dict[tuple[str, str], float],
    entries: dict[str, int],
    lex: bg.Lexicon,
    min_margin: float,
    min_sources: int,
    max_delta: int,
    purge_margin: float = 2.5,
    step_scale: float = 5_000.0,
    review_scores: dict[tuple[str, str], float] | None = None,
    review_full_only: bool = False,
) -> tuple[int, dict[str, dict]]:
    col_lo, col_hi, rear_lo, rear_hi = infer_gram_bounds(entries)
    votes: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    disputed: set[str] = set()
    consensus = 0
    prompts = [prompt for _, prompt in SENTENCE_CONTEXTS]

    for pair in pairs:
        wanted, rival = pair["wanted"], pair["rival"]
        if not all((prompt, text) in scores for prompt in prompts for text in (wanted, rival)):
            continue
        margins = [scores[prompt, wanted] - scores[prompt, rival] for prompt in prompts]
        events = pair.get("events", [])
        if any(margin <= -min_margin for margin in margins):
            for ev in events:
                disputed.update(ev.get("good", ()))
                disputed.update(ev.get("bad", ()))
            continue
        if not all(math.isfinite(margin) and margin >= min_margin for margin in margins):
            continue
        strength = min(margins)
        src = pair["source"]
        inputs_list = pair.get("inputs", ())
        is_full = (not inputs_list) or any(len(inp) >= 2 and inp[1] == "full" for inp in inputs_list)
        demotion_strength = strength
        if is_full and review_scores is not None:
            # 复核只约束降权。缺分或有语境不支持时，放弃该票。
            for prompt in prompts:
                margin = review_scores.get((prompt, wanted), math.nan) - review_scores.get((prompt, rival), math.nan)
                if not math.isfinite(margin) or margin < min_margin:
                    demotion_strength = 0
                    break
                demotion_strength = min(demotion_strength, margin)
        if review_full_only and (not is_full or not demotion_strength):
            continue
        consensus += 1
        for ev in events:
            good_cands = [k for k in ev.get("good", ()) if not lex.is_broken_3char_prefix(k)]
            bad_cands = [k for k in ev.get("bad", ()) if k in entries]
            if good_cands:
                # Prefer non-rear, already-present entry, then shortest collocation to avoid vote fragmentation
                chosen_good = min(good_cands, key=lambda k: (k.endswith("$"), k not in entries, len(k), k))
                votes[chosen_good][src].append(demotion_strength if review_full_only else strength)
            # Only full-code homophone collisions may vote to demote/purge existing gram keys;
            # mixed jianpin collapses unrelated syllables onto valid high-frequency phrases.
            if is_full and bad_cands and demotion_strength:
                # Target the highest-weighted existing trap key in the rival path
                chosen_bad = max(bad_cands, key=lambda k: (entries.get(k, 0), -len(k), k))
                votes[chosen_bad][src].append(-demotion_strength)

    changes: dict[str, dict] = {}
    for key, by_source in sorted(votes.items()):
        evidence = [statistics.median(values) for values in by_source.values()]
        signs = {math.copysign(1, value) for values in by_source.values() for value in values}
        if key in disputed or len(evidence) < min_sources or len(signs) != 1:
            continue
        med = statistics.median(evidence)
        is_rear = key.endswith("$")
        lo, hi = (rear_lo, rear_hi) if is_rear else (col_lo, col_hi)
        before = entries.get(key, 0)

        if med > 0:
            if before > 0:
                delta = min(max_delta, round(med * step_scale))
                after = max(before, min(hi, max(lo, before + delta)))
            else:
                if lex.is_broken_3char_prefix(key):
                    continue
                # Calibrated insertion on the real Octagram scale [lo, hi], never sub-floor
                offset = min(max_delta, round(max(0.0, med - min_margin) * step_scale))
                insert_base = round(lo + 0.12 * (hi - lo))
                after = min(hi, max(lo, insert_base + offset))
        else:
            if before <= 0 or (review_scores is not None and len(evidence) < 2):
                continue
            strength_neg = abs(med)
            if strength_neg >= purge_margin and key not in lex.all_words:
                after = 0
            else:
                delta = min(max_delta, round(strength_neg * step_scale))
                after = before - delta
                if after < lo:
                    after = 0

        if after != before:
            changes[key] = {
                "before": before,
                "after": after,
                "sources": len(evidence),
                "median_margin": round(med, 4),
            }
    return consensus, changes


def read_scores(path: Path, texts: set[str]) -> tuple[str, dict[tuple[str, str], float]]:
    scores_uri = path.resolve().as_uri() + "?mode=ro"
    with sqlite3.connect(scores_uri, uri=True) as db:
        [(teacher,)] = db.execute("SELECT model FROM teacher")
        scores = {
            (prompt, text): logp
            for prompt, text, logp in db.execute("SELECT prompt, text, logp FROM scores")
            if text in texts
        }
    return teacher, scores


def build(args) -> None:
    manifest = json.loads(args.pairs.read_text(encoding="utf-8"))
    if manifest["gram_sha256"] != digest(args.gram.read_bytes()):
        raise ValueError("Base gram differs from the gram used to collect pairs")
    texts = {pair[field] for pair in manifest["pairs"] for field in ("wanted", "rival")}
    teacher, scores = read_scores(args.scores, texts)
    reviewer = review_scores = None
    if args.review_scores:
        reviewer, review_scores = read_scores(args.review_scores, texts)
        if reviewer == teacher:
            raise ValueError("Demotion review requires a different teacher model")
    lex = bg.Lexicon()
    entries = gram_entries(args.gram)
    consensus, changes = compute_changes(
        manifest["pairs"],
        scores,
        entries,
        lex,
        args.min_margin,
        args.min_sources,
        args.max_delta,
        purge_margin=args.purge_margin,
        step_scale=args.step_scale,
        review_scores=review_scores,
        review_full_only=args.review_full_only,
    )
    print(f"{consensus:,}/{len(manifest['pairs']):,} pairs passed teacher consensus; {len(changes):,} supported key changes")
    if not changes:
        raise ValueError("No keys passed the support threshold")
    output = bg.OUT_DIR / args.name
    for suffix in (".gram", ".tsv", ".contrastive.json"):
        destination = output.with_suffix(suffix)
        if destination.exists() or destination.is_symlink():
            raise ValueError(f"Candidate output already exists: {destination}")
    for key, change in changes.items():
        if change["after"]:
            entries[key] = change["after"]
        else:
            entries.pop(key, None)
    path = bg.compile_gram(args.name, entries)
    output.with_suffix(".contrastive.json").write_text(json.dumps({
        "base_sha256": manifest["gram_sha256"],
        "teacher": teacher,
        "reviewer": reviewer,
        "review_full_only": args.review_full_only,
        "consensus_pairs": consensus,
        "min_margin": args.min_margin,
        "min_sources": args.min_sources,
        "max_delta": args.max_delta,
        "purge_margin": args.purge_margin,
        "step_scale": args.step_scale,
        "changes": changes,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Compiled {path}")


def evaluate(args) -> None:
    training = json.loads(args.training.read_text(encoding="utf-8"))
    samples, sources = read_corpus(args.corpus, bg.Lexicon())
    if digest(args.baseline.read_bytes()) != training["gram_sha256"]:
        raise ValueError("Evaluation baseline differs from the gram used to collect pairs")
    if (
        sources & set(training["sources"])
        or {digest(sample.text.encode()) for sample in samples} & set(training["texts"])
    ):
        raise ValueError("Holdout overlaps the training corpus by source or text")

    fuzzy_rules = resolve_fuzzy_rules(args.fuzzy) if args.fuzzy is not None else tuple(training.get("fuzzy_rules", ()))
    schemas = tuple(training.get("schemas", bench.FUZZY_SCHEMAS))

    def measure(gram):
        stats = {}
        for schema, _, inputs in replay(gram, samples, 1, schemas, fuzzy_rules):
            for sample, kind, _, candidates in inputs:
                total, correct, edits, chars = stats.setdefault((schema, kind), [0, 0, 0, 0])
                first = candidates[0] if candidates else ""
                stats[schema, kind] = [
                    total + 1,
                    correct + (first == sample.text),
                    edits + bench.levenshtein(first, sample.text),
                    chars + len(sample.text),
                ]
        return stats

    baseline = measure(args.baseline)
    candidate = measure(args.gram)
    for (schema, kind), (total, hits, edits, chars) in candidate.items():
        _, old_hits, old_edits, _ = baseline[schema, kind]
        old_acc = (1.0 - old_edits / max(chars, 1)) * 100
        new_acc = (1.0 - edits / max(chars, 1)) * 100
        print(
            f"{schema} {kind}: Top-1 {old_hits}/{total} -> {hits}/{total}, "
            f"edits {old_edits} -> {edits} / {chars} chars (CharAcc {old_acc:.2f}% -> {new_acc:.2f}%)"
        )


def positive_int(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be positive")
    return parsed


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)

    mining = commands.add_parser("collect")
    mining.add_argument("--corpus", type=Path, required=True)
    mining.add_argument("--gram", type=Path, required=True)
    mining.add_argument("--output", type=Path, required=True)
    mining.add_argument("--top", type=positive_int, default=8)
    mining.add_argument("--schemas", nargs="+", choices=bench.ALL_SCHEMAS, default=list(bench.FUZZY_SCHEMAS))
    mining.add_argument("--fuzzy", nargs="+", action="append", choices=(*bench.FUZZY_GROUPS, *bench.FUZZY_RULES))
    mining.set_defaults(run=collect)

    scoring = commands.add_parser("score")
    scoring.add_argument("--pairs", type=Path, required=True)
    scoring.add_argument("--scores", type=Path, required=True)
    scoring.add_argument("--teacher", help="Configured vLLM model name (default: first configured model)")
    scoring.add_argument("--workers", type=positive_int, default=4)
    scoring.add_argument("--skip-ledger", action="store_true", help="Leave the repository resource ledger untouched")
    scoring.set_defaults(run=score)

    compiling = commands.add_parser("build")
    compiling.add_argument("--pairs", type=Path, required=True)
    compiling.add_argument("--scores", type=Path, required=True)
    compiling.add_argument("--review-scores", type=Path, help="Second teacher database for demotions and removals")
    compiling.add_argument("--review-full-only", action="store_true",
                           help="Require both teachers for promotions too and use only full-code pairs")
    compiling.add_argument("--gram", type=Path, required=True)
    compiling.add_argument("--name", required=True)
    compiling.add_argument("--min-margin", type=float, default=1.5)
    compiling.add_argument("--min-sources", type=positive_int, default=3)
    compiling.add_argument("--max-delta", type=positive_int, default=20_000)
    compiling.add_argument("--purge-margin", type=float, default=2.5)
    compiling.add_argument("--step-scale", type=float, default=5_000.0)
    compiling.set_defaults(run=build)

    validation = commands.add_parser("evaluate")
    validation.add_argument("--training", type=Path, required=True)
    validation.add_argument("--corpus", type=Path, required=True)
    validation.add_argument("--baseline", type=Path, required=True)
    validation.add_argument("--gram", type=Path, required=True)
    validation.add_argument("--fuzzy", nargs="+", action="append", choices=(*bench.FUZZY_GROUPS, *bench.FUZZY_RULES))
    validation.set_defaults(run=evaluate)

    args = parser.parse_args()
    if args.run == build:
        if args.review_full_only and not args.review_scores:
            parser.error("--review-full-only requires --review-scores")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", args.name):
            parser.error("--name must be a plain candidate name")
        if not math.isfinite(args.min_margin) or args.min_margin <= 0 or args.max_delta > 25_000:
            parser.error("--min-margin must be positive and --max-delta at most 25000")
        if not math.isfinite(args.purge_margin) or args.purge_margin < args.min_margin:
            parser.error("--purge-margin must be at least --min-margin")
        if not math.isfinite(args.step_scale) or args.step_scale <= 0:
            parser.error("--step-scale must be positive")
    try:
        args.run(args)
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
