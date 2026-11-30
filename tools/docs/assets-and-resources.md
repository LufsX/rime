# 缓存资产与算力总账

本文档由 [`tools/docs/update_ledger.py`](update_ledger.py) 依据模板 [`templates/assets-and-resources.md`](templates/assets-and-resources.md) 生成。

## 核心数据

以下为重建模型所需的原始概率与语料数据，请勿删除：

| 路径 | 体积 | 内容 |
| --- | ---: | --- |
| `gram/qwen27b_clean.sqlite3` | 315 MiB | Qwen3.8-27B 句中对数概率 2,163,846 条、口语搭配 44,244 组，用于同音、残片与条件桥接审计 |
| `gram/qwen35_v2/*.tsv` | 285 MiB | Qwen3.5-35B 全词表主蒸馏：`stage1` 9,051,660、`stage2` 187,957、`rear` 70,382、`unigrams` 308,571 |
| `gram/qwen35_v24_inc/*.tsv` | 100 MiB | Qwen3.5-35B 增量蒸馏：`stage1` 2,869,960、`stage2` 72,596、`bigram2` 58,626、`rear` 44,040、`unigrams` 372,441 |
| `frequency/scores.sqlite3` | 75 MiB | 三语境词频对数概率 848,906 行，`tools/freq/` 与 `tools/gram/` 共用 |
| `gram/contrastive_v23/` | 8.6 MiB | 对比训练集 3,940 句、盲测留出集 758 句、教师打分 35,166 条、句尾陷阱 109 条 |
| `frequency/weights.json.gz` 等 | 5.3 MiB | 335,292 个多字词权重快照、单 token 词表、缺词审计 20,726 条、长词回收 12,059 条 |
| `predict/particles.sqlite3` | 2.0 MiB | 35,566 个核心键的 的/地/得 条件概率 |
| `gram/lexicon_tok_index.json` | 1.9 MiB | 分词索引缓存 |

## 离线重编

缓存齐全时，以下步骤均可在本机完成，无需请求推理服务：

```bash
# 重建语言模型基础包（v2.7 扩充召回池并剪裁弱 5 字搭配至 ~20 MiB）
python3 tools/gram/assemble_qwen35_v2.py --name candidate --inc-dir tools/.cache/gram/qwen35_v24_inc --inc-cap 14 --inc-min-clp -5.6 --inc-min-pmi 3.1 --cap-core 68 --cap-char 128 --cap-tech 56 --min-pmi 2.35 --min-clp -7.6 --rear-traps tools/.cache/gram/contrastive_v23/rear_traps.json --rear-trap-margin 0.8 --enable-bigram2 --b2-min-plp -15.5 --b2-margin 0.0 --b2-hi 138000 --len5-min-score 141500
# 融合预训练底座 mode 0 词频并从快照回写词库权重
python3 tools/freq/calibrate.py apply
# 重建并校验 predict.db
python3 tools/predict/build.py && python3 tools/predict/validate.py
```

## 算力总账

统计口径：跨库复用的打分已去重，HTTP 请求数按实际批大小折算。`Qwen3.8-27B-Fast` 与 `Qwen3.8-27B` 为同一模型的两个部署，合并计。

### 总体规模

| 模型 | 运行方式 | 主要用途 | 累计用量 |
| --- | --- | --- | --- |
| Qwen3.8-27B（含 Fast 部署） | vLLM 批量并发接口 | 三语境词频标定、词库清洗分类、同音与条件桥接审计、对比判别、联想生成与重排 | 正式管线 435.3 万条、约 13.9 万次请求；连同早期探索约 803 万条、31.6 万次 |
| Qwen3.5-35B-A3B-Base | `llama.cpp` HTTP 与 `libllama` C++ 批前向 | `.gram` 主蒸馏与增量蒸馏 | 208.6 万条前向序列，约 58.93 亿次词元条件概率 |
| 本机 librime | 原生 C 探针 `rime_probe` | 5 方案基准、9 组模糊音矩阵、758 句盲测 | 单轮全量约 45–55 秒 |
| 合计 | — | — | 正式管线约 61.0 万次 HTTP 请求、161.5 万条原生批前向，约 644 万条序列评估 |

### Qwen3.8-27B 分项明细

| 阶段 | 状态 | 数据表或产物 | 去重样本数 | 接口与批大小 | 折合请求数 |
| --- | --- | --- | ---: | --- | ---: |
| 首轮词频试跑 | 已归档 | 早期 `llm_freq_scores.jsonl`，已清理 | `3,593,359` | `/v1/completions`，batch 16–32 | `~168,000` |
| 词频标定与增量补标 | 在用 | `frequency/scores.sqlite3` | `848,906` | `/v1/completions`，batch 16 | **`53,057`** |
| 早期 `.gram` JSONL | 已归档 | `gram_qwen27b_{top20,unigrams}.jsonl` 净余项 | `146,818` | `/v1/completions`，batch 16–32 | `~6,900` |
| 早期 `.gram` 试跑库 | 已归档 | `qwen27b_scratch.sqlite3` 净余项 | `624,063` | `/v1/completions`，batch 32 | `19,502` |
| 句中蒸馏与 v2~v2.2 同音审计 | 在用 | `gram/qwen27b_clean.sqlite3` 中 `stage1/2` `286,705` 条与基础 `phrase_lp` `2,010,593` 条 | `2,297,298` | batch 32 与 batch 64 | **`40,376`** |
| v2.4~v2.6 增量、`bigram2` 与条件桥接审计 | 在用 | `gram/qwen27b_clean.sqlite3` 新增 `phrase_lp` | `153,253` | `/v1/completions`，batch 16–32 | **`5,503`** |
| 缺词挖掘、长词回收与领域审查 | 在用 | `missing_words_audit` `20,726` 条、`long_phrase_recovery` `12,059` 条与领域审查 | `36,277` | Chat 与 Completions 批量 | `~1,800` |
| 上屏联想生成、重排与虚词门控 | 在用 | `everyday.tsv`、重排与 `particles.sqlite3` `35,566` 键 / `142,264` 次评估 | `211,654` | 生成重排 `1,706` 次，虚词门控 `8,892` 次 | **`10,598`** |
| 对比蒸馏三语境教师判别 | 在用 | `contrastive_v23/scores.sqlite3` 与 `rear_traps.json` | `35,166` | 3 语境 `/v1/completions`，batch 16–32 | **`~1,146`** |
| 后训练模型开放续写试探 | 已中止 | 已清理 | `~81,000` | 上下文与句中评估 | `~9,600` |
| **正式管线小计** | 在用项汇总 | — | **`4,353,435`** | — | **`~138,882`** |

### Qwen3.5-35B-A3B-Base 蒸馏明细

| 阶段 | 状态 | 推理方式与产物 | 前向序列数 | 词元概率计算量 | 原始产出规模 |
| --- | --- | --- | ---: | ---: | --- |
| v1 HTTP 蒸馏 | 已归档 | `llama-server` `--parallel 128` | `470,851` 次 HTTP | 受 `n_probs=120` 截断 | 314.1 MiB SQLite，已清理 |
| v2 全词表主蒸馏 | 在用 | `gram_distill.cc` `batch=128` 输出至 `qwen35_v2/` | `1,010,604` 条序列 | 39.16 亿次，共 `3,916,283,265` | `stage1` 905.2 万、`stage2` 18.8 万、`rear` 7.0 万、`unigrams` 30.9 万 |
| v2.4 增量与 `bigram2` 蒸馏 | 在用 | `gram_distill.cc` `batch=128` 输出至 `qwen35_v24_inc/` | `604,493` 条序列 | 19.77 亿次，共 `1,977,000,000` | `stage1` 287.0 万、`stage2` 7.26 万、`bigram2` 5.86 万、`rear` 4.40 万、`unigrams` 37.24 万 |
| **合计** | — | — | **`2,085,948`** | **`58.93 亿次`** | **1,303.6 万条原生记录** |

### 临时验证轮次

以下两轮为模型改造的临时验证，均未发布，用量单列：

| 时间 | 内容 | Qwen3.8-27B 用量 | Qwen3.5-35B-A3B-Base 用量 |
| --- | --- | --- | --- |
| 2026-11-29 | 跨词搭配重蒸馏与对比审计 | 约 821 次请求、24,469 条打分 | 207,793 语境、956,688 次双 token 展开，1,664.6 万条产出 |
| 2026-11-30 | 定向扩词后的重蒸馏与对比审计 | 1,532 次请求、24,436 条打分 | 211,509 语境、972,954 次双 token 展开，1,707.9 万条产出 |

两轮合计：Qwen3.8-27B 约 2,353 次请求、48,905 条打分；Qwen3.5-35B 419,302 语境、1,929,642 次展开、3,372.5 万条产出。
