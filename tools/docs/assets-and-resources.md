# 缓存资产与算力总账

本文档由 [`tools/docs/update_ledger.py`](update_ledger.py) 依据模板 [`templates/assets-and-resources.md`](templates/assets-and-resources.md) 生成。

## 核心数据

以下为重建模型所需的原始概率与语料数据，请勿删除：

| 路径 | 体积 | 内容 |
| --- | ---: | --- |
| `gram/qwen27b_clean.sqlite3` | 315 MiB | Qwen3.8-27B 句中对数概率 2,163,846 条、口语搭配 44,244 组，用于同音、残片与条件桥接审计 |
| `gram/qwen35_v2/*.tsv` | 285 MiB | Qwen3.5-35B-A3B-Base 全词表主蒸馏：`stage1` 9,051,660、`stage2` 187,957、`rear` 70,382、`unigrams` 308,571 |
| `gram/qwen35_v24_inc/*.tsv` | 100 MiB | Qwen3.5-35B-A3B-Base 增量蒸馏：`stage1` 2,869,960、`stage2` 72,596、`bigram2` 58,626、`rear` 44,040、`unigrams` 372,441 |
| `gram/joint/` 与 `gram/scale1m/a6_clean.audit.json` | 863 MiB | 基线模型和词典快照、十组训练记录与词边界统计、增量载荷与原始概率、双教师审计和留出集 |
| `gram/ceiling/` 及 `gram/{lexicon_ab,a100_context_v2}/distilled/full/bigram2.tsv` | 84 MiB | 联合标定基线、二字搭配统计和底座先验、重排拟合样本、候选与系数、短输入开发集及外部评测集 |
| `gram/prune/blind.tsv` | 1.0 MiB | 十五组外部盲测样本，11,671 句 |
| `frequency/scores.sqlite3` | 75 MiB | 三语境词频对数概率 853,979 行，`tools/freq/` 与 `tools/gram/` 共用 |
| `gram/contrastive_v23/` | 8.6 MiB | 对比训练集 3,940 句、盲测留出集 758 句、教师打分 35,166 条、句尾陷阱 109 条 |
| `frequency/weights.json.gz` 等 | 5.4 MiB | 336,987 个多字词权重快照、单 token 词表、缺词审计 20,726 条、长词回收 12,059 条 |
| `predict/particles.sqlite3` | 2.0 MiB | 35,566 个核心键的 的/地/得 条件概率 |
| `predict/oral_scores.jsonl` | 3.66 MiB | 微信消息与朋友转述两种语境的 68,316 条对数概率 |
| `gram/lexicon_tok_index.json` | 1.9 MiB | 分词索引缓存 |

## 离线重编

二字跨词搭配、整句重排模型与叶节点权重量化均基于本地缓存离线完成，不新增模型 API 请求或 GPU 算力消耗。[离线重建命令](../gram/README.md)

缓存齐全时，以下步骤均可在本机完成，无需请求推理服务：

```bash
# 重建语言模型基础包
python3 tools/gram/assemble_qwen35_v2.py --name candidate --inc-dir tools/.cache/gram/qwen35_v24_inc --inc-cap 14 --inc-min-clp -5.6 --inc-min-pmi 3.1 --cap-core 68 --cap-char 128 --cap-tech 56 --min-pmi 2.35 --min-clp -7.6 --rear-traps tools/.cache/gram/contrastive_v23/rear_traps.json --rear-trap-margin 0.8 --enable-bigram2 --b2-min-plp -15.5 --b2-margin 0.0 --b2-hi 138000 --len5-min-score 141500
# 从快照回写词库权重
python3 tools/freq/calibrate.py apply
# 重建并校验 predict.db
python3 tools/predict/build.py && python3 tools/predict/validate.py
```

## 算力总账

统计口径：跨库复用的打分已去重，HTTP 请求数按实际批大小折算。

### 总体规模

| 模型 | 运行方式 | 主要用途 | 累计用量 |
| --- | --- | --- | --- |
| Qwen3.8-27B | vLLM 批量并发接口 | 三语境词频标定、词库清洗分类、同音与条件桥接审计、对比判别、反向审计、联想生成与重排 | 正式管线 448.6 万条、约 14.5 万次请求；连同早期探索约 816 万条、32.2 万次 |
| Qwen4-35B-A3B | vLLM 批量并发接口 | 全拼候选、完整编码复核和反向搭配审计 | 50,091 条打分，3,018 次请求 |
| Qwen3.5-35B-A3B-Base | `llama.cpp` HTTP 与 `libllama` C++ 批前向 | `.gram` 主蒸馏与增量蒸馏 | 220.6 万条前向序列，约 91.60 亿次词元条件概率 |
| 本机 librime | 原生 C 探针和批量回放 | 五套方案基准、模糊音、外部盲测及历史回归 | 10,200 句与 11,671 句外部盲测及逐键复核 |
| 合计 | — | — | 正式管线约 61.9 万次 HTTP 请求、173.5 万条原生批前向，约 674 万条序列评估 |

### Qwen3.8-27B 分项明细

| 阶段 | 状态 | 数据表或产物 | 去重样本数 | 接口与批大小 | 折合请求数 |
| --- | --- | --- | ---: | --- | ---: |
| 首轮词频试跑 | 已归档 | 早期 `llm_freq_scores.jsonl`，已清理 | `3,593,359` | `/v1/completions`，batch 16–32 | `~168,000` |
| 词频标定与增量补标 | 在用 | `frequency/scores.sqlite3` | `853,979` | `/v1/completions`，batch 16 | **`53,374`** |
| 早期 `.gram` JSONL | 已归档 | `gram_qwen27b_{top20,unigrams}.jsonl` 净余项 | `146,818` | `/v1/completions`，batch 16–32 | `~6,900` |
| 早期 `.gram` 试跑库 | 已归档 | `qwen27b_scratch.sqlite3` 净余项 | `624,063` | `/v1/completions`，batch 32 | `19,502` |
| 句中蒸馏与 v2~v2.2 同音审计 | 在用 | `gram/qwen27b_clean.sqlite3` 中 `stage1/2` `286,705` 条与基础 `phrase_lp` `2,010,593` 条 | `2,297,298` | batch 32 与 batch 64 | **`40,376`** |
| v2.4~v2.6 增量、`bigram2` 与条件桥接审计 | 在用 | `gram/qwen27b_clean.sqlite3` 新增 `phrase_lp` | `153,253` | `/v1/completions`，batch 16–32 | **`5,503`** |
| 缺词挖掘、长词回收与领域审查 | 在用 | `missing_words_audit` `20,726` 条、`long_phrase_recovery` `12,059` 条与领域审查 | `36,277` | Chat 与 Completions 批量 | `~1,800` |
| 上屏联想生成、重排与虚词门控 | 在用 | `everyday.tsv`、重排与 `particles.sqlite3` `35,566` 键 / `142,264` 次评估 | `211,654` | 生成重排 `1,706` 次，虚词门控 `8,892` 次 | **`10,598`** |
| 日常联想双语境重排 | 在用 | `Qwen3.8-27B-Fast` 对 4,790 个键及候选打分，共 478,108 个输入词元 | `68,316` | `/v1/completions`，batch 32 | **`2,135`** |
| 对比蒸馏三语境教师判别 | 在用 | `contrastive_v23/scores.sqlite3` 与 `rear_traps.json` | `35,166` | 3 语境 `/v1/completions`，batch 16–32 | **`~1,146`** |
| 闭集判别与双教师反向审计 | 在用 | 全拼候选对照、候选复核与两轮反向错误搭配审计 | `58,758` | 3 语境 `/v1/completions` | **`3,558`** |
| 后训练模型开放续写试探 | 已中止 | 已清理 | `~81,000` | 上下文与句中评估 | `~9,600` |
| **正式管线小计** | 在用项汇总 | — | **`4,485,582`** | — | **`~144,892`** |

### Qwen4-35B-A3B 分项明细

与 `Qwen3.8-27B` 并行承担三语境闭集复核与两轮反向搭配审计：

| 阶段 | 打分序列数 | 请求数 | 说明 |
| --- | ---: | ---: | --- |
| 全拼候选判别对照 | `4,194` | `135` | 699 对仅差一字的全拼候选三语境评分，共 58,842 tokens |
| 完整编码候选复核 | `12,498` | `786` | 2,090 对完整编码候选三语境复核 |
| 首轮反向错误搭配审计 | `19,608` | `1,230` | 8 领域 67,934 句回放挖掘的 3,383 对竞争句对 |
| 二轮反向错误搭配审计 | `13,791` | `867` | 10 领域 160,000 次回放挖掘的 2,355 对竞争句对，共 186,994 tokens |
| **合计** | **`50,091`** | **`3,018`** | — |

### Qwen3.5-35B-A3B-Base 蒸馏明细

| 阶段 | 状态 | 推理方式与产物 | 前向序列数 | 词元概率计算量 | 原始产出规模 |
| --- | --- | --- | ---: | ---: | --- |
| v1 HTTP 蒸馏 | 已归档 | `llama-server` `--parallel 128` | `470,851` 次 HTTP | 受 `n_probs=120` 截断 | 314.1 MiB SQLite，已清理 |
| v2 全词表主蒸馏 | 在用 | `gram_distill.cc` `batch=128` 输出至 `qwen35_v2/` | `1,010,604` 条序列 | 39.16 亿次，共 `3,916,283,265` | `stage1` 9,051,660、`stage2` 187,957、`rear` 70,382、`unigrams` 308,571 |
| v2.4 增量与 `bigram2` 蒸馏 | 在用 | `gram_distill.cc` `batch=128` 输出至 `qwen35_v24_inc/` | `604,493` 条序列 | 19.77 亿次，共 `1,977,000,000` | `stage1` 2,869,960、`stage2` 72,596、`bigram2` 58,626、`rear` 44,040、`unigrams` 372,441 |
| 跨词增量蒸馏 | 在用 | `gram/joint/full/`，A100 用时 360.9 秒 | `120,003` 条序列，含 3 个语境根节点 | 120,000 个新上下文 × 27,219 个目标，共 `3,266,280,000` | `stage1` 12,360,102、`rear` 30,908、`unigrams` 81,657 |
| **合计** | — | — | **`2,205,951`** | **`91.60 亿次`** | **25,508,900 条原生记录** |

### 临时验证轮次

以下两轮为模型改造的临时验证，均未发布，用量单列：

| 时间 | 内容 | Qwen3.8-27B 用量 | Qwen3.5-35B-A3B-Base 用量 |
| --- | --- | --- | --- |
| 2026-11-29 | 跨词搭配重蒸馏与对比审计 | 约 821 次请求、24,469 条打分 | 207,793 语境、956,688 次双 token 展开，1,664.6 万条产出 |
| 2026-11-30 | 定向扩词后的重蒸馏与对比审计 | 1,532 次请求、24,436 条打分 | 211,509 语境、972,954 次双 token 展开，1,707.9 万条产出 |

两轮合计：Qwen3.8-27B 约 2,353 次请求、48,905 条打分；Qwen3.5-35B-A3B-Base 419,302 语境、1,929,642 次展开、3,372.5 万条产出。
