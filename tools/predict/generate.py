#!/usr/bin/env python3
"""Generate reviewable everyday continuations with OpenAI-compatible chat servers."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
from pathlib import Path
import re
import time
import urllib.request


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
ENV_FILE = ROOT / "tools" / ".env"
HAN = re.compile(r"[㐀-鿿]+")

# 单字纯结构虚词（非口语语气词），仅在单字上文或确有固定搭配时允许，默认过滤。
BARE_FORMAL_CHARS = set("的是在和与之于为中时性者地得而以对其将被从向由并且或即若虽却仍亦乃则所等某该此各每诸")

# 明显的百科/知乎/公文套话，日常输入联想中直接过滤。
WRITTEN_CLICHES = {
    "是指", "是一种", "的定义", "看待", "如何评价", "时间序列", "问题描述",
    "有限公司", "股份有限公司", "自治区", "人民政府", "新闻网", "研究院",
    "研究所", "出版社", "百度百科", "维基百科", "参考文献", "如下所示",
    "如下", "所示", "为例", "详见", "综述", "概述", "引言",
}

PROMPT = """你在为简体中文输入法制作「上屏后智能联想」候选词表（对标微信输入法/iOS原生键盘的联想体验）。
用户刚刚在日常聊天、工作沟通、文档写作、搜索或写代码时打完并上屏了给定词语（称为上文）。请预测**同一个人紧接着在同一句话里最可能顺手点选的下一个词**。

核心原则（追求真实打字高命中率，杜绝僵硬尬聊模板）：
1. **短小精悍、高复用、可拼接**：
   - 优先给 **1~3 个字** 的自然常用下一词（如 `今天 -> 晚上,下午,早上,天气,有空,怎么`；`觉得 -> 怎么样,不错,可以,有点,应该,挺好`；`问题 -> 不大,解决,原因,是什么,所在,排查`）。
   - 只有在口语中极其固定高频的表达（如 `怎么回事`、`不好意思`、`一起吃饭`）才用 4 个字；**严禁**强行编造 4~5 字的尴尬寒暄整句（如不要在 `今天` 后排 `天气怎么样`，不要在 `咖啡` 后排 `要加糖吗`，不要在 `觉得` 后写 `尴尬`，不要在 `问题` 后写 `先放放`）。
2. **严格语法连贯（同一说话人直接续写）**：
   - 「上文 + 候选」直接连读必须 100% 通顺自然！绝不能出现语病或语义断裂（如禁止 `知道+不好意思`、`喝酒+别`、`麻烦+别`、`游戏+厉害`）。
   - 绝不能写「对方的回复」（如上文 `不太舒服` 不能写 `多喝热水/注意休息`，应写 `想请假/有点/先睡了/了`；上文 `文件发你了` 不能写 `收到/好的`，应写 `看一下/你看看/查收/帮我`）。
   - 绝不能写同义词、绝不能重复上文、绝不能输出截断半截字（如 `新+加`、`看+了一`、`微信+公`）。
3. **全面覆盖真实场景、去除百科/公文套话**：
   - 兼顾日常交流、办公协作、生活服务与技术讨论；单字上文（如 `很`/`太`/`看`/`发`/`新`）必须给出最常用的真实后续词。
   - 严禁百科释义（是指/是一种）、知乎体（看待/评价/几点建议）、公文套话及裸结构虚词单字（的/是/在/和/与/之/于/时/中/性/者）。
4. **严格格式**：每个输入词占一行，用制表符分隔：
   上文<TAB>续写1,续写2,续写3,续写4,续写5,续写6<TAB>固定词组补全1,补全2
   - 「续写」给 5~6 个，按真实打字命中概率从高到低排序，兼顾不同常用语义方向，每项 1~4 个纯简体汉字（不含标点、数字、英文、空格）。
   - 「固定词组补全」仅在上文是专名/固定词前缀时填写（如 北京 -> 大学），否则留空。
   - 不要输出任何解释或多余内容，按原顺序输出每个输入词。

示例：
很	好,多,不错,快,重要,方便	
太	好了,多了,贵了,离谱,棒了,慢了	
看	一下,起来,不到,电影,清楚,着	
发	给你,一下,过来,消息,朋友圈,红包	
今天	晚上,下午,早上,有空,天气,怎么	
觉得	怎么样,不错,可以,有点,应该,挺好	
知道	了,吗,怎么,什么,了吧,不知道	
问题	不大,解决,原因,是什么,所在,排查	
其实	我觉得,还好,不是,挺好,也没,还行	
显存	占用,不足,不够,溢出,利用率,大小	
不太舒服	想请假,有点,先睡了,想去医院,了,头疼	
北京	地铁,天气,出差,旅游,这边,时间	大学
"""


def load_dotenv(path: Path = ENV_FILE) -> None:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def load_endpoints(api_base: str | None, model: str | None) -> list[tuple[str, str]]:
    load_dotenv()
    if api_base and model:
        return [(api_base.rstrip("/"), model)]
    raw = (os.environ.get("PREDICT_ENDPOINTS") or os.environ.get("LLM_ENDPOINTS") or "").strip()
    if raw:
        endpoints = []
        for item in raw.split(","):
            item = item.strip()
            if not item:
                continue
            base, sep, name = item.partition("=")
            if not sep or not base.strip() or not name.strip():
                raise ValueError(f"Invalid endpoint spec: {item}")
            endpoints.append((base.strip().rstrip("/"), name.strip()))
        if endpoints:
            return endpoints
    base = (api_base or os.environ.get("PREDICT_API_BASE") or os.environ.get("LLM_API_BASE") or "").strip().rstrip("/")
    name = (model or os.environ.get("PREDICT_MODEL") or os.environ.get("LLM_MODEL") or "").strip()
    if base and name:
        return [(base, name)]
    raise SystemExit("Provide --api-base/--model or configure LLM_ENDPOINTS in tools/.env")


def load_base_chars() -> set[str]:
    _, _, body = (ROOT / "dicts" / "base_chars.dict.yaml").read_text(encoding="utf-8").partition("\n...\n")
    return {
        line.split("\t", 1)[0].strip()
        for line in body.splitlines()
        if line and not line.startswith("#") and len(line.split("\t", 1)[0].strip()) == 1
    }


def request(base: str, model: str, keys: list[str], tries: int = 3) -> str:
    body = {
        "model": model,
        "messages": [{"role": "user", "content": PROMPT + "\n输入：\n" + "\n".join(keys)}],
        "chat_template_kwargs": {"enable_thinking": False},
        "temperature": 0,
        "max_tokens": 900,
    }
    headers = {"Content-Type": "application/json"}
    if key := os.environ.get("LLM_API_KEY"):
        headers["Authorization"] = f"Bearer {key}"
    last_err: Exception | None = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(
                base.rstrip("/") + "/chat/completions",
                data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers=headers,
            )
            with urllib.request.urlopen(req, timeout=90) as res:
                return json.load(res)["choices"][0]["message"].get("content") or ""
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            if attempt + 1 < tries:
                time.sleep(1.0 * (attempt + 1))
    raise RuntimeError(f"Request failed for {keys}: {last_err}") from last_err


def is_echo(key: str, text: str) -> bool:
    if text == key or text.startswith(key):
        return True
    if len(text) == 1 and len(key) >= 2 and text in key and text not in "哈嗯哦啊点下":
        return True
    if len(text) >= 2 and (key.startswith(text) or key.endswith(text)):
        return True
    return False


def parse(reply: str, keys: list[str], chars: set[str]) -> dict[str, tuple[list[str], list[str]]]:
    key_set = set(keys)
    rows: dict[str, tuple[list[str], list[str]]] = {}
    for line in reply.splitlines():
        fields = line.strip().split("\t")
        if len(fields) < 2 or fields[0] not in key_set:
            continue
        key = fields[0]
        groups = fields[1:3]
        if len(groups) < 2:
            groups.append("")
        seen = {key}
        options: list[list[str]] = []
        for idx, (group, limit) in enumerate(zip(groups, (6, 2))):
            candidates: list[str] = []
            for raw in re.split(r"[,，／、]", group):
                text = raw.strip()
                max_len = 4 if idx == 0 else 5
                if not (1 <= len(text) <= max_len) or not HAN.fullmatch(text):
                    continue
                if any(ch not in chars for ch in text):
                    continue
                if text in seen or is_echo(key, text):
                    continue
                if text in WRITTEN_CLICHES:
                    continue
                if idx == 0 and len(text) == 1 and text in BARE_FORMAL_CHARS:
                    continue
                if idx == 0 and any(text.startswith(prev) for prev in candidates if len(prev) > 1):
                    continue
                seen.add(text)
                candidates.append(text)
                if len(candidates) >= limit:
                    break
            options.append(candidates)
        if options[0]:
            rows[key] = (options[0], options[1])
    return rows


def stable_shuffle(keys: list[str]) -> list[str]:
    """Deterministically mix unrelated keys so batches never suffer template collapse."""
    return sorted(keys, key=lambda k: hashlib.blake2b(k.encode("utf-8"), digest_size=8).digest())


def read_key_list(path: Path) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        for key in line.partition("#")[0].split():
            if key not in seen:
                seen.add(key)
                ordered.append(key)
    return ordered


def read_existing(path: Path) -> dict[str, tuple[list[str], list[str]]]:
    rows: dict[str, tuple[list[str], list[str]]] = {}
    if not path.is_file():
        return rows
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        key = parts[0].strip()
        conts = [t for t in parts[1].split(",") if t]
        comps = [t for t in (parts[2].split(",") if len(parts) >= 3 else []) if t]
        if key and conts:
            rows[key] = (conts, comps)
    return rows


def write_rows(path: Path, ordered_keys: list[str], rows: dict[str, tuple[list[str], list[str]]]) -> None:
    lines = ["# key\tcontinuations\tcompletions"]
    emitted: set[str] = set()
    for key in ordered_keys:
        if key in rows:
            conts, comps = rows[key]
            lines.append(f"{key}\t{','.join(conts)}\t{','.join(comps)}")
            emitted.add(key)
    for key in sorted(rows.keys() - emitted):
        conts, comps = rows[key]
        lines.append(f"{key}\t{','.join(conts)}\t{','.join(comps)}")
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.replace(path)


def ordered_choices(response: dict, expected: int) -> list[dict]:
    choices = sorted(response.get("choices", ()), key=lambda choice: choice.get("index", -1))
    indices = [choice.get("index") for choice in choices]
    if indices != list(range(expected)):
        raise RuntimeError(f"incomplete or misindexed batch response: expected {expected}, got {indices}")
    return choices


def score_conditional_lps(
    endpoints: list[tuple[str, str]],
    rows: dict[str, tuple[list[str], list[str]]],
    batch_size: int = 64,
    workers: int = 6,
) -> dict[tuple[str, str], float]:
    """Compute true base-LM conditional log P(cand | prefix + key) via vLLM prompt_logprobs."""
    import math
    from queue import Queue

    headers = {"Content-Type": "application/json"}
    if key := os.environ.get("LLM_API_KEY"):
        headers["Authorization"] = f"Bearer {key}"

    def post(url: str, payload: dict) -> dict:
        req = urllib.request.Request(
            url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=headers
        )
        with urllib.request.urlopen(req, timeout=90) as res:
            return json.load(res)

    prefix = "今天聊到，"
    ep0 = endpoints[0]
    root0 = ep0[0][:-3] if ep0[0].endswith("/v1") else ep0[0]
    plen = len(post(root0 + "/tokenize", {"model": ep0[1], "prompt": prefix, "add_special_tokens": False})["tokens"])

    # Collect all unique keys and key+cand strings
    strings: set[str] = set()
    for k, (conts, _) in rows.items():
        strings.add(k)
        for c in conts:
            strings.add(k + c)
    all_str = sorted(strings)
    batches = [all_str[i : i + batch_size] for i in range(0, len(all_str), batch_size)]

    avail: Queue[tuple[str, str]] = Queue()
    for _ in range(workers):
        for ep in endpoints:
            avail.put(ep)

    def run_b(batch: list[str]) -> list[tuple[str, float]]:
        ep = avail.get()
        try:
            resp = post(
                ep[0] + "/completions",
                {
                    "model": ep[1],
                    "prompt": [prefix + s for s in batch],
                    "max_tokens": 0,
                    "echo": True,
                    "prompt_logprobs": 0,
                    "return_token_ids": True,
                },
            )
            choices = ordered_choices(resp, len(batch))
            out = []
            for s, ch in zip(batch, choices):
                tids, lps = ch["prompt_token_ids"], ch["prompt_logprobs"]
                vals = [lp[str(t)]["logprob"] for t, lp in zip(tids[plen:], lps[plen:]) if lp and str(t) in lp]
                out.append((s, math.fsum(vals) if vals else -30.0))
            return out
        finally:
            avail.put(ep)

    str_lp: dict[str, float] = {}
    t0 = time.time()
    done = 0
    with ThreadPoolExecutor(max_workers=workers * len(endpoints)) as pool:
        for fut in as_completed([pool.submit(run_b, b) for b in batches]):
            for s, lp in fut.result():
                str_lp[s] = lp
            done += batch_size
            if done % 4096 < batch_size:
                print(
                    f"  [predict-rerank] {min(done, len(all_str)):,}/{len(all_str):,} "
                    f"({min(done, len(all_str))/max(time.time()-t0, 0.1):.0f} s/s)",
                    flush=True,
                )

    clps: dict[tuple[str, str], float] = {}
    for k, (conts, _) in rows.items():
        klp = str_lp.get(k, -20.0)
        for c in conts:
            clps[(k, c)] = str_lp.get(k + c, -35.0) - klp
    return clps


def rerank_rows_with_lm(
    endpoints: list[tuple[str, str]],
    rows: dict[str, tuple[list[str], list[str]]],
) -> dict[str, tuple[list[str], list[str]]]:
    """Filter grammatically awkward candidates and re-rank by true conditional probability + modularity."""
    clps = score_conditional_lps(endpoints, rows)
    out: dict[str, tuple[list[str], list[str]]] = {}
    pruned_total = 0
    for k, (conts, comps) in rows.items():
        scored = []
        for idx, c in enumerate(conts):
            clp = clps.get((k, c), -15.0)
            # Mild length normalization so crisp 1-3 char words beat bloated 4-char templates
            per_char = clp / max(len(c), 1)
            # Drop clearly ungrammatical/awkward continuations unless it's the only one left
            if clp < -13.5 and per_char < -5.2 and len(conts) > 2:
                pruned_total += 1
                continue
            rank_bonus = (len(conts) - idx) * 0.45
            len_bonus = 0.55 if 2 <= len(c) <= 3 else (0.15 if len(c) == 1 else -0.45)
            # Combine true conditional log-prob (clamped) + per-char fluency + original rank prior
            score = 0.42 * max(-14.0, clp) + 0.35 * max(-6.0, per_char) + rank_bonus + len_bonus
            scored.append((-score, idx, c))
        if not scored:
            scored = [(0.0, i, c) for i, c in enumerate(conts)]
        scored.sort()
        new_conts = [c for _, _, c in scored[:6]]
        out[k] = (new_conts, comps)
    print(f"[predict-rerank] verified {len(out):,} keys, pruned {pruned_total:,} awkward candidates", flush=True)
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-base", default=None)
    parser.add_argument("--model", default=None)
    parser.add_argument("--keys", type=Path, default=HERE / "everyday_keys.txt")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--batch-size", type=int, default=8)
    parser.add_argument("--workers", type=int, default=6, help="concurrent requests per endpoint")
    parser.add_argument("--fresh", action="store_true", help="ignore existing output and regenerate all keys")
    parser.add_argument("--no-rerank", action="store_true", help="skip base-LM conditional log-prob verification")
    args = parser.parse_args()

    endpoints = load_endpoints(args.api_base, args.model)
    chars = load_base_chars()
    ordered_keys = read_key_list(args.keys)
    rows = {} if args.fresh else read_existing(args.output)
    todo = [key for key in ordered_keys if key not in rows]
    print(f"[predict-gen] total={len(ordered_keys)} done={len(rows)} todo={len(todo)} endpoints={len(endpoints)}", flush=True)

    if todo:
        mixed = stable_shuffle(todo)
        batches = [mixed[i : i + args.batch_size] for i in range(0, len(mixed), args.batch_size)]
        total_workers = max(1, args.workers * len(endpoints))
        t0 = time.time()
        completed_batches = 0

        def run_batch(index: int, batch: list[str]) -> dict[str, tuple[list[str], list[str]]]:
            base, model = endpoints[index % len(endpoints)]
            reply = request(base, model, batch)
            parsed = parse(reply, batch, chars)
            # Retry any missing keys individually once if a batch dropped one.
            missing = [k for k in batch if k not in parsed]
            if missing:
                retry_reply = request(base, model, missing)
                parsed.update(parse(retry_reply, missing, chars))
            return parsed

        with ThreadPoolExecutor(max_workers=total_workers) as pool:
            futures = {pool.submit(run_batch, idx, batch): batch for idx, batch in enumerate(batches)}
            for fut in as_completed(futures):
                parsed = fut.result()
                rows.update(parsed)
                completed_batches += 1
                if completed_batches % 25 == 0 or completed_batches == len(batches):
                    write_rows(args.output, ordered_keys, rows)
                    elapsed = time.time() - t0
                    done_now = sum(1 for k in todo if k in rows)
                    rate = done_now / max(elapsed, 0.1)
                    print(
                        f"  [{completed_batches}/{len(batches)}] {done_now}/{len(todo)} keys ({rate:.1f} key/s)",
                        flush=True,
                    )

    if not args.no_rerank and rows:
        rows = rerank_rows_with_lm(endpoints, rows)

    write_rows(args.output, ordered_keys, rows)
    missing = [k for k in ordered_keys if k not in rows]
    if missing:
        print(f"[predict-gen] warning: {len(missing)} keys skipped (will fall back to Qwen3.5/corpus): " + " ".join(missing[:20]), flush=True)
    print(f"[predict-gen] wrote {len(rows)} rows -> {args.output}", flush=True)


if __name__ == "__main__":
    main()
