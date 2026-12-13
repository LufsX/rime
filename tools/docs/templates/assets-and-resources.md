# 缓存资产与算力总账

本文档由 [`tools/docs/update_ledger.py`](update_ledger.py) 依据模板 [`templates/assets-and-resources.md`](templates/assets-and-resources.md) 生成。

## 核心数据

以下为重建模型所需的原始概率与语料数据，请勿删除：

| 路径 | 体积 | 内容 |
| --- | ---: | --- |
| `gram/qwen27b_clean.sqlite3` | {{clean_db_mib}} | Qwen3.8-27B 句中对数概率 {{plp_total}} 条、口语搭配 {{pairs_27b}} 组，用于同音、残片与条件桥接审计 |
| `gram/qwen35_v2/*.tsv` | {{v2_dir_mib}} | Qwen3.5-35B-A3B-Base 全词表主蒸馏：`stage1` {{v2_s1}}、`stage2` {{v2_s2}}、`rear` {{v2_rear}}、`unigrams` {{v2_uni}} |
| `gram/qwen35_v24_inc/*.tsv` | {{v24_dir_mib}} | Qwen3.5-35B-A3B-Base 增量蒸馏：`stage1` {{v24_s1}}、`stage2` {{v24_s2}}、`bigram2` {{v24_b2}}、`rear` {{v24_rear}}、`unigrams` {{v24_uni}} |
| `gram/joint/` 与 `gram/scale1m/a6_clean.audit.json` | {{joint_mib}} | 基线模型和词典快照、十组训练记录与词边界统计、增量载荷与原始概率、双教师审计和留出集 |
| `gram/ceiling/` 及 `gram/{lexicon_ab,a100_context_v2}/distilled/full/bigram2.tsv` | {{ceiling_mib}} | 联合标定基线、二字搭配统计和底座先验、重排拟合样本、候选与系数、短输入开发集及外部评测集 |
| `gram/prune/blind.tsv` | {{prune_blind_mib}} | 十五组外部盲测样本，{{prune_blind_lines}} 句 |
| `frequency/scores.sqlite3` | {{freq_db_mib}} | 三语境词频对数概率 {{freq_rows}} 行，`tools/freq/` 与 `tools/gram/` 共用 |
| `gram/contrastive_v23/` | {{cont_dir_mib}} | 对比训练集 {{train_lines}} 句、盲测留出集 {{holdout_lines}} 句、教师打分 {{cont_rows}} 条、句尾陷阱 {{rear_traps_n}} 条 |
| `frequency/weights.json.gz` 等 | {{freq_aux_mib}} | {{calibrated_words}} 个多字词权重快照、单 token 词表、缺词审计 {{miss_rows}} 条、长词回收 {{rec_rows}} 条 |
| `predict/particles.sqlite3` | {{part_db_mib}} | {{part_keys}} 个核心键的 的/地/得 条件概率 |
| `gram/lexicon_tok_index.json` | {{tok_idx_mib}} | 分词索引缓存 |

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
| Qwen3.8-27B | vLLM 批量并发接口 | 三语境词频标定、词库清洗分类、同音与条件桥接审计、对比判别、反向审计、联想生成与重排 | 正式管线 {{active_27b_evals_wan}} 万条、约 {{active_27b_reqs_wan}} 万次请求；连同早期探索约 {{all_27b_evals_wan}} 万条、{{all_27b_reqs_wan}} 万次 |
| Qwen4-35B-A3B | vLLM 批量并发接口 | 全拼候选、完整编码复核和反向搭配审计 | {{qwen4_evals}} 条打分，{{qwen4_reqs}} 次请求 |
| Qwen3.5-35B-A3B-Base | `llama.cpp` HTTP 与 `libllama` C++ 批前向 | `.gram` 主蒸馏与增量蒸馏 | {{total_35b_seqs_wan}} 万条前向序列，约 {{total_tok_evals_yi}} 亿次词元条件概率 |
| 本机 librime | 原生 C 探针和批量回放 | 五套方案基准、模糊音、外部盲测及历史回归 | 10,200 句与 11,671 句外部盲测及逐键复核 |
| 合计 | — | — | 正式管线约 {{active_http_total_wan}} 万次 HTTP 请求、{{native_35b_seqs_wan}} 万条原生批前向，约 {{active_eval_total_wan}} 万条序列评估 |

### Qwen3.8-27B 分项明细

| 阶段 | 状态 | 数据表或产物 | 去重样本数 | 接口与批大小 | 折合请求数 |
| --- | --- | --- | ---: | --- | ---: |
| 首轮词频试跑 | 已归档 | 早期 `llm_freq_scores.jsonl`，已清理 | `{{archived_init_freq_rows}}` | `/v1/completions`，batch 16–32 | `~{{archived_init_freq_reqs}}` |
| 词频标定与增量补标 | 在用 | `frequency/scores.sqlite3` | `{{freq_rows}}` | `/v1/completions`，batch 16 | **`{{freq_reqs}}`** |
| 早期 `.gram` JSONL | 已归档 | `gram_qwen27b_{top20,unigrams}.jsonl` 净余项 | `{{archived_early_jsonl_rows}}` | `/v1/completions`，batch 16–32 | `~{{archived_early_jsonl_reqs}}` |
| 早期 `.gram` 试跑库 | 已归档 | `qwen27b_scratch.sqlite3` 净余项 | `{{archived_scratch_rows}}` | `/v1/completions`，batch 32 | `{{archived_scratch_reqs}}` |
| 句中蒸馏与 v2~v2.2 同音审计 | 在用 | `gram/qwen27b_clean.sqlite3` 中 `stage1/2` `{{s12_27b}}` 条与基础 `phrase_lp` `{{base_plp}}` 条 | `{{base_clean_rows}}` | batch 32 与 batch 64 | **`{{base_clean_reqs}}`** |
| v2.4~v2.6 增量、`bigram2` 与条件桥接审计 | 在用 | `gram/qwen27b_clean.sqlite3` 新增 `phrase_lp` | `{{inc_plp_total}}` | `/v1/completions`，batch 16–32 | **`{{inc_plp_reqs}}`** |
| 缺词挖掘、长词回收与领域审查 | 在用 | `missing_words_audit` `{{miss_rows}}` 条、`long_phrase_recovery` `{{rec_rows}}` 条与领域审查 | `{{dict_audit_rows}}` | Chat 与 Completions 批量 | `~{{dict_audit_reqs}}` |
| 上屏联想生成、重排与虚词门控 | 在用 | `everyday.tsv`、重排与 `particles.sqlite3` `{{part_keys}}` 键 / `{{part_evals}}` 次评估 | `{{pred_evals}}` | 生成重排 `{{pred_base_reqs}}` 次，虚词门控 `{{part_reqs}}` 次 | **`{{pred_reqs}}`** |
| 对比蒸馏三语境教师判别 | 在用 | `contrastive_v23/scores.sqlite3` 与 `rear_traps.json` | `{{cont_rows}}` | 3 语境 `/v1/completions`，batch 16–32 | **`~{{cont_reqs}}`** |
| 闭集判别与双教师反向审计 | 在用 | 全拼候选对照、候选复核与两轮反向错误搭配审计 | `{{audit_27b_evals}}` | 3 语境 `/v1/completions` | **`{{audit_27b_reqs}}`** |
| 后训练模型开放续写试探 | 已中止 | 已清理 | `~{{archived_open_trial_rows}}` | 上下文与句中评估 | `~{{archived_open_trial_reqs}}` |
| **正式管线小计** | 在用项汇总 | — | **`{{active_27b_evals}}`** | — | **`~{{active_27b_reqs}}`** |

### Qwen4-35B-A3B 分项明细

与 `Qwen3.8-27B` 并行承担三语境闭集复核与两轮反向搭配审计：

| 阶段 | 打分序列数 | 请求数 | 说明 |
| --- | ---: | ---: | --- |
{{qwen4_audit_rows}}
| **合计** | **`{{qwen4_evals}}`** | **`{{qwen4_reqs}}`** | — |

### Qwen3.5-35B-A3B-Base 蒸馏明细

| 阶段 | 状态 | 推理方式与产物 | 前向序列数 | 词元概率计算量 | 原始产出规模 |
| --- | --- | --- | ---: | ---: | --- |
| v1 HTTP 蒸馏 | 已归档 | `llama-server` `--parallel 128` | `{{archived_35b_http_v1}}` 次 HTTP | 受 `n_probs=120` 截断 | 314.1 MiB SQLite，已清理 |
| v2 全词表主蒸馏 | 在用 | `gram_distill.cc` `batch=128` 输出至 `qwen35_v2/` | `{{v2_seqs}}` 条序列 | {{v1_tok_evals_yi}} 亿次，共 `{{v1_tok_evals}}` | `stage1` {{v2_s1}}、`stage2` {{v2_s2}}、`rear` {{v2_rear}}、`unigrams` {{v2_uni}} |
| v2.4 增量与 `bigram2` 蒸馏 | 在用 | `gram_distill.cc` `batch=128` 输出至 `qwen35_v24_inc/` | `{{v24_seqs}}` 条序列 | {{v24_tok_evals_yi}} 亿次，共 `{{v24_tok_evals}}` | `stage1` {{v24_s1}}、`stage2` {{v24_s2}}、`bigram2` {{v24_b2}}、`rear` {{v24_rear}}、`unigrams` {{v24_uni}} |
| 跨词增量蒸馏 | 在用 | `gram/joint/full/`，A100 用时 360.9 秒 | `{{joint_seqs}}` 条序列，含 3 个语境根节点 | {{joint_contexts}} 个新上下文 × {{joint_targets}} 个目标，共 `{{joint_tok_evals}}` | `stage1` {{joint_s1}}、`rear` {{joint_rear}}、`unigrams` {{joint_uni}} |
| **合计** | — | — | **`{{total_35b_seqs}}`** | **`{{total_tok_evals_yi}} 亿次`** | **{{total_35b_native_records}} 条原生记录** |

### 临时验证轮次

以下两轮为模型改造的临时验证，均未发布，用量单列：

| 时间 | 内容 | Qwen3.8-27B 用量 | Qwen3.5-35B-A3B-Base 用量 |
| --- | --- | --- | --- |
| 2026-11-29 | 跨词搭配重蒸馏与对比审计 | 约 821 次请求、24,469 条打分 | 207,793 语境、956,688 次双 token 展开，1,664.6 万条产出 |
| 2026-11-30 | 定向扩词后的重蒸馏与对比审计 | 1,532 次请求、24,436 条打分 | 211,509 语境、972,954 次双 token 展开，1,707.9 万条产出 |

两轮合计：Qwen3.8-27B 约 2,353 次请求、48,905 条打分；Qwen3.5-35B-A3B-Base 419,302 语境、1,929,642 次展开、3,372.5 万条产出。
