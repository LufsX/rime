"""通过 vLLM 在多语境下批量评估词语的出现概率，并在本地保存可续跑的原始分数。"""
from __future__ import annotations

import concurrent.futures as futures
import itertools
import json
import math
import os
from pathlib import Path
import queue
import sqlite3
import time
import urllib.error
import urllib.request
from urllib.parse import quote

ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
LEGACY_CONTEXT = "下面这句话里用到了一个常见词：「"
# 三语境无泄题组合：(简称, 前缀文本, 融合权重)
#   quote  : 纯中性语境，零元语言泄题
#   formal : 书面与资讯语境，准确评估虚词结构与书面高频词
#   chat   : 口语对话语境，拉起日常口语高频词
CONTEXTS: tuple[tuple[str, str, float], ...] = (
    ("quote", "这段文字中出现了「", 0.38),
    ("formal", "在中文书面表达与文章里，经常出现「", 0.34),
    ("chat", "平时聊天的时候经常会说到：", 0.28),
)
CONTEXT = CONTEXTS[0][1]
BATCH_SIZE = 16


def model_settings(*, include_reviewers: bool = False) -> tuple[list[tuple[str, str]], str]:
    settings = {}
    if ENV_FILE.is_file():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            name, sep, value = line.partition("=")
            if sep and name.strip().isidentifier():
                settings[name.strip()] = value.strip().strip("\"'")
    settings.update(os.environ)
    endpoints = []
    configured = settings.get("LLM_ENDPOINTS", "")
    if include_reviewers and settings.get("CONTRASTIVE_ENDPOINTS"):
        configured = settings["CONTRASTIVE_ENDPOINTS"]
    for entry in configured.split(","):
        if entry.strip():
            base, _, model = entry.partition("=")
            if not base.strip() or not model.strip():
                raise ValueError("LLM_ENDPOINTS 格式应为 base_url=model，多个节点用逗号分隔")
            endpoints.append((base.strip().rstrip("/"), model.strip()))
    if not endpoints:
        base = settings.get("LLM_API_BASE") or settings.get("OPENAI_BASE_URL") or settings.get("OPENAI_API_BASE")
        model = settings.get("LLM_MODEL") or settings.get("OPENAI_MODEL")
        if not base or not model:
            raise ValueError("请设置 LLM_ENDPOINTS 或 LLM_API_BASE 和 LLM_MODEL，见 tools/.env.example")
        endpoints.append((base.rstrip("/"), model))
    return endpoints, settings.get("LLM_API_KEY") or settings.get("OPENAI_API_KEY", "")


def score_cache_path(directory: Path) -> Path:
    """历史库沿用原模型，其他模型使用独立文件。"""
    legacy = directory / "scores.sqlite3"
    try:
        endpoints, _ = model_settings()
    except ValueError:
        # 无服务配置时仍可查看和离线使用原缓存。
        return legacy
    model = endpoints[0][1]
    if legacy.is_file():
        with sqlite3.connect(legacy.resolve().as_uri() + "?mode=ro", uri=True) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='score_models'").fetchone():
                recorded = dict(db.execute("SELECT context, models FROM score_models"))
                if all(model in json.loads(recorded.get(ctx, "[]")) for _, ctx, _ in CONTEXTS):
                    return legacy
    return directory / f"scores-{quote(model, safe='')}.sqlite3"


def post(url: str, key: str, payload: dict, retries: int = 10) -> dict:
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    data = json.dumps(payload, ensure_ascii=False).encode()
    for attempt in range(retries):
        request = urllib.request.Request(url, data, headers)
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code < 500 and exc.code != 429:
                message = exc.read(500).decode(errors="replace")
                raise RuntimeError(f"vLLM HTTP {exc.code}: {message}") from exc
            if attempt == retries - 1:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == retries - 1:
                raise
        time.sleep(min(15.0, 1.0 * 2**attempt))
    raise AssertionError("unreachable")


def score_batch(
    endpoint: tuple[str, str],
    key: str,
    prefix: list[int],
    words: list[str] | tuple[str, ...],
    context: str = CONTEXT,
) -> list[tuple[str, float, float, int]]:
    base, model = endpoint
    response = post(base + "/completions", key, {
        "model": model,
        "prompt": [context + word for word in words],
        "max_tokens": 0,
        "echo": True,
        "prompt_logprobs": 0,
        "return_token_ids": True,
    })
    choices = sorted(response["choices"], key=lambda choice: choice["index"])
    if [choice["index"] for choice in choices] != list(range(len(words))):
        raise RuntimeError(f"{model} returned an incomplete batch")

    rows = []
    size = len(prefix)
    for word, choice in zip(words, choices):
        token_ids = choice["prompt_token_ids"]
        logprobs = choice["prompt_logprobs"]
        if token_ids[:size] != prefix or len(token_ids) != len(logprobs) or len(token_ids) <= size:
            # 极罕见边界合并时跳过该词在该语境下的打分，由其余语境兜底，避免整批失败
            continue
        values = [logp[str(token)]["logprob"] for token, logp in zip(token_ids[size:], logprobs[size:])]
        if not all(map(math.isfinite, values)):
            continue
        rows.append((word, math.fsum(values), values[0], len(values)))
    return rows


def _ensure_tables(db: sqlite3.Connection) -> None:
    db.execute("CREATE TABLE IF NOT EXISTS score_models (context TEXT PRIMARY KEY, models TEXT NOT NULL)")
    db.execute("""CREATE TABLE IF NOT EXISTS scores (
        context TEXT, word TEXT, logp REAL, first REAL, tokens INTEGER,
        PRIMARY KEY (context, word)
    ) WITHOUT ROWID""")


def _load_context_rows(
    db: sqlite3.Connection,
    context: str,
    words: set[str] | None,
) -> list[tuple[str, float, float, int]]:
    if words is None:
        return list(db.execute(
            "SELECT word, logp, first, tokens FROM scores WHERE context = ?",
            (context,),
        ))
    rows: list[tuple[str, float, float, int]] = []
    for batch in itertools.batched(sorted(words), 900):
        placeholders = ",".join("?" for _ in batch)
        rows.extend(db.execute(
            f"SELECT word, logp, first, tokens FROM scores "
            f"WHERE context = ? AND word IN ({placeholders})",
            (context, *batch),
        ))
    return rows


def load_cached_scores(
    database: Path,
    contexts: list[str] | tuple[str, ...],
    words: set[str] | None = None,
) -> dict[str, dict[str, tuple[float, float, int]]]:
    """零网络读取本地 SQLite 缓存中指定语境的全部已有分数。"""
    result: dict[str, dict[str, tuple[float, float, int]]] = {ctx: {} for ctx in contexts}
    if not database.is_file():
        return result
    with sqlite3.connect(database, timeout=45) as db:
        _ensure_tables(db)
        for ctx in contexts:
            result[ctx] = {
                word: (logp, first, tokens)
                for word, logp, first, tokens in _load_context_rows(db, ctx, words)
            }
    return result


def score_words_for_context(
    words: set[str],
    database: Path,
    workers: int,
    context: str,
    label: str = "",
) -> dict[str, tuple[float, float, int]]:
    """为单个语境前缀增量补齐缺失词语的 vLLM 分数并实时落盘。"""
    database.parent.mkdir(parents=True, exist_ok=True)
    tag = f"[{label}] " if label else ""
    with sqlite3.connect(database, timeout=45) as db:
        _ensure_tables(db)
        endpoints_config, key = model_settings()
        model = endpoints_config[0][1]
        all_endpoints = [endpoint for endpoint in endpoints_config if endpoint[1] == model]
        db.execute("BEGIN IMMEDIATE")
        recorded = db.execute("SELECT models FROM score_models WHERE context = ?", (context,)).fetchone()
        if recorded:
            if model not in json.loads(recorded[0]):
                raise ValueError(f"{database.name} 的评分模型与 {model} 不匹配")
        else:
            if db.execute("SELECT 1 FROM scores WHERE context = ? LIMIT 1", (context,)).fetchone():
                raise ValueError(f"{database.name} 中已有评分缺少模型信息")
            db.execute("INSERT INTO score_models VALUES (?, ?)", (context, json.dumps([model])))
        db.commit()
        cached = {
            word: (logp, first, tokens)
            for word, logp, first, tokens in _load_context_rows(db, context, words)
        }
        missing = sorted(words - cached.keys())
        print(f"[frequency] {tag}vLLM scores: {len(cached):,} cached, {len(missing):,} to score", flush=True)
        if not missing:
            return cached

        # 探测在线节点：若双节点中某一节点暂时 503，自动使用在线健康节点继续运行
        endpoints: list[tuple[str, str]] = []
        prefixes: dict[tuple[str, str], list[int]] = {}
        for base, model in all_endpoints:
            root = base.removesuffix("/v1")
            try:
                prefixes[(base, model)] = post(root + "/tokenize", key, {
                    "model": model, "prompt": context, "add_special_tokens": False,
                }, retries=2)["tokens"]
                endpoints.append((base, model))
            except Exception as exc:
                print(f"[frequency] {tag}warning: skip unavailable endpoint {base} ({model}): {exc}", flush=True)
        if not endpoints:
            raise RuntimeError("没有可用的 vLLM 节点，请检查 tools/.env 与服务状态")

        models = sorted({model for _, model in endpoints})
        if len({tuple(prefix) for prefix in prefixes.values()}) != 1:
            raise ValueError("并发节点必须使用相同的分词器")
        print(f"[frequency] {tag}models: " + ", ".join(models), flush=True)

        available: queue.Queue[tuple[str, str]] = queue.Queue()
        for endpoint in endpoints:
            for _ in range(workers):
                available.put(endpoint)
        batches = iter(itertools.batched(missing, BATCH_SIZE))

        def run(batch: tuple[str, ...]) -> list[tuple[str, float, float, int]]:
            endpoint = available.get()
            try:
                return score_batch(endpoint, key, prefixes[endpoint], batch, context=context)
            except Exception:
                # 单个节点偶发 503 时回落到其他健康节点重试一次
                for alt in endpoints:
                    if alt != endpoint:
                        try:
                            return score_batch(alt, key, prefixes[alt], batch, context=context)
                        except Exception:
                            continue
                raise
            finally:
                available.put(endpoint)

        concurrency = workers * len(endpoints)
        done = 0
        t0 = time.time()
        with futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
            pending = {pool.submit(run, batch) for batch in itertools.islice(batches, concurrency)}
            while pending:
                completed, pending = futures.wait(pending, return_when=futures.FIRST_COMPLETED)
                previous_done = done
                for future in completed:
                    batch_rows = future.result()
                    for word, logp, first, tokens in batch_rows:
                        cached[word] = (logp, first, tokens)
                        db.execute(
                            "INSERT OR REPLACE INTO scores VALUES (?, ?, ?, ?, ?)",
                            (context, word, logp, first, tokens),
                        )
                        done += 1
                db.commit()
                if done // 4096 > previous_done // 4096 or done == len(missing):
                    rate = done / max(time.time() - t0, 1e-6)
                    print(f"[frequency] {tag}scored {done:,}/{len(missing):,} ({rate:.0f} w/s)", flush=True)
                for batch in itertools.islice(batches, len(completed)):
                    pending.add(pool.submit(run, batch))
        return cached


def score_words(
    words: set[str],
    database: Path,
    workers: int,
    contexts: tuple[tuple[str, str, float], ...] = CONTEXTS,
) -> dict[str, dict[str, tuple[float, float, int]]]:
    """为多语境集合批量补齐 vLLM 分数，返回 {context_text: {word: (logp, first, tokens)}}。"""
    results: dict[str, dict[str, tuple[float, float, int]]] = {}
    for label, ctx, _ in contexts:
        results[ctx] = score_words_for_context(words, database, workers, context=ctx, label=label)
    return results
