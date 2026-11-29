# 缓存资产与算力总账

这份清单和统计由 [`tools/docs/update_ledger.py`](update_ledger.py) 根据模板 [`templates/assets-and-resources.md`](templates/assets-and-resources.md) 扫描 `tools/.cache/` 自动渲染生成。修改版式或说明文字请直接编辑模板文件，再执行 `python3 tools/docs/update_ledger.py` 刷新；跑完词频、联想或对比打分脚本后也会自动更新。

## 本地缓存清单

`tools/.cache/` 已加入 `.gitignore`，目前共占用 `{{total_cache_mib}}`。

### 模型蒸馏、打分与语料缓存

这部分共占 `{{core_data_mib}}`，保存着重编模型必需的原始概率数据，请勿删除：

| 路径 | 体积 | 内容与用途 |
| --- | ---: | --- |
| `tools/.cache/gram/qwen27b_clean.sqlite3` | {{clean_db_mib}} | `Qwen3.8-27B` 句中对数概率 `{{plp_total}}` 条与口语搭配 `{{pairs_27b}}` 组，用于 `.gram` 同音、残片和条件桥接审计 |
| `tools/.cache/gram/qwen35_v2/*.tsv` | {{v2_dir_mib}} | `Qwen3.5-35B-A3B-Base` 全词表主蒸馏结果，含 `stage1` `{{v2_s1}}`、`stage2` `{{v2_s2}}`、`rear` `{{v2_rear}}`、`unigrams` `{{v2_uni}}`，供 `.gram` 和 `predict.db` 共用 |
| `tools/.cache/gram/qwen35_v24_inc/*.tsv` | {{v24_dir_mib}} | `Qwen3.5-35B-A3B-Base` 增量蒸馏结果，含 `stage1` `{{v24_s1}}`、`stage2` `{{v24_s2}}`、`bigram2` `{{v24_b2}}`、`rear` `{{v24_rear}}`、`unigrams` `{{v24_uni}}` |
| `tools/.cache/frequency/scores.sqlite3` | {{freq_db_mib}} | 三语境词频对数概率缓存 `{{freq_rows}}` 行，`tools/freq/` 与 `tools/gram/` 共用 |
| `tools/.cache/gram/contrastive_v23/` | {{cont_dir_mib}} | 对比蒸馏训练集 `{{train_lines}}` 句、盲测留出集 `{{holdout_lines}}` 句、教师打分 `{{cont_rows}}` 条与句尾陷阱审计 `{{rear_traps_n}}` 条 |
| `tools/.cache/frequency/{weights.json.gz,...}` | {{freq_aux_mib}} | `{{calibrated_words}}` 个多字词的权重快照、单 token 词表、缺词审计 `{{miss_rows}}` 条与长词回收 `{{rec_rows}}` 条 |
| `tools/.cache/predict/particles.sqlite3` | {{part_db_mib}} | `{{part_keys}}` 个核心键的 `的/地/得` 条件概率缓存 |
| `tools/.cache/gram/lexicon_tok_index.json` | {{tok_idx_mib}} | 分词索引缓存 |

### 编译二进制与评测产物

这部分共占 `{{tooling_mib}}`，删掉后可由脚本重新编译或导出：

- `tools/.cache/native_predict/{build_predict, dump_predict, dump_predict.cc, lookup_predict}`：`predict.db` 编译和往返校验程序。
- `tools/.cache/predict/predict.tsv`：体积 `{{pred_tsv_mib}}`，供 `tools/predict/validate.py` 对照校验。
- `tools/.cache/bench/{{{bench_list}}}`：`librime` 评测探针与各轮基准测试报告。
- `tools/.cache/frequency/{top1_probe*, prediction-controls*, real_typing_audit.py, rime_api.h}`：词库拆词与联想状态机回归探针。

---

## 离线重编命令

只要本地缓存齐全，下面几步都可以在本机直接跑完，不需要再请求推理服务：

```bash
# 重编语言模型基础包
python3 tools/gram/assemble_qwen35_v2.py --name candidate \
  --inc-dir tools/.cache/gram/qwen35_v24_inc --inc-cap 5 --inc-min-clp -4.8 --inc-min-pmi 3.8 \
  --cap-char 64 --rear-traps tools/.cache/gram/contrastive_v23/rear_traps.json --rear-trap-margin 0.8 \
  --enable-bigram2 --b2-min-plp -15.5 --b2-margin 0.0 --b2-hi 138000

# 从快照回写全部词库权重
python3 tools/freq/calibrate.py apply

# 重建并校验 predict.db
python3 tools/predict/build.py
python3 tools/predict/validate.py
```

---

## 模型调用与计算总账

整个开发和迭代周期的模型用量，跨库复用的打分记录已经去重，HTTP 请求数按脚本运行时的实际批大小折算。

### 总体规模

| 模型或引擎 | 运行方式 | 主要用途 | 累计用量 |
| --- | --- | --- | --- |
| `Qwen3.8-27B` 与 `27B-Fast` | vLLM 批量并发接口 | 三语境词频标定、词库清洗分类、`.gram` 同音与条件桥接审计、对比判别、`predict.db` 生成重排与虚词门控 | 正式管线评估 **`{{active_27b_evals_wan}} 万` 条**，约 **`{{active_27b_reqs_wan}} 万次` 请求**；连同早期探索共约 **`{{all_27b_evals_wan}} 万` 条** / **`{{all_27b_reqs_wan}} 万次` 请求** |
| `Qwen3.5-35B-A3B-Base` | `llama.cpp` HTTP 与 `libllama` C++ 批前向 | v1 HTTP 蒸馏、v2 全词表主蒸馏、v2.4 增量与 `bigram2` 蒸馏 | 共 **`{{total_35b_seqs_wan}} 万` 条前向序列**，其中 HTTP `{{archived_35b_http_v1}}` 次、原生批前向 `{{native_35b_seqs}}` 条，累计计算 **`{{total_tok_evals_yi}} 亿次`** 词元条件概率 |
| 本机 `librime` | 原生 C 探针 `rime_probe` | 历史与消融 `.gram` 评测、5 方案 435 项基准、9 组模糊音矩阵、758 句盲测与同步首候选过滤 | 跑一轮 5 方案全量约 45–55s，9 组模糊音矩阵约 135s |
| **合计** | — | — | 正式管线共约 **`{{active_http_total_wan}} 万次` HTTP 请求**加 **`{{native_35b_seqs_wan}} 万` 条原生批前向**，合计约 **`{{active_eval_total_wan}} 万` 条序列评估**；连同探索阶段共约 **`{{all_http_total_wan}} 万次` HTTP 请求** / **`{{all_eval_total_wan}} 万` 条评估** |

### `Qwen3.8-27B` 与 `27B-Fast` 分项明细

| 阶段 | 状态 | 数据表或产物 | 去重样本数 | 接口与批大小 | 折合请求数 |
| --- | --- | --- | ---: | --- | ---: |
| 首轮词频试跑 | 已归档 | 早期 `llm_freq_scores.jsonl`，已清理 | `{{archived_init_freq_rows}}` | `/v1/completions`，batch 16–32 | `~{{archived_init_freq_reqs}}` |
| 词频标定与增量补标 | 在用 | `frequency/scores.sqlite3` | `{{freq_rows}}` | `/v1/completions`，batch 16 | **`{{freq_reqs}}`** |
| 早期 `.gram` JSONL | 已归档 | `gram_qwen27b_{top20,unigrams}.jsonl` 净余项 | `{{archived_early_jsonl_rows}}` | `/v1/completions`，batch 16–32 | `~{{archived_early_jsonl_reqs}}` |
| 早期 `.gram` 试跑库 | 已归档 | `qwen27b_scratch.sqlite3` 净余项 | `{{archived_scratch_rows}}` | `/v1/completions`，batch 32 | `{{archived_scratch_reqs}}` |
| 句中蒸馏与 v2~v2.2 同音审计 | 在用 | `gram/qwen27b_clean.sqlite3` 中 `stage1/2` `{{s12_27b}}` 条与基础 `phrase_lp` `{{base_plp}}` 条 | `{{base_clean_rows}}` | batch 32 与 batch 64 | **`{{base_clean_reqs}}`** |
| v2.4~v2.6 增量、`bigram2` 与条件桥接审计 | 在用 | `gram/qwen27b_clean.sqlite3` 新增 `phrase_lp` | `{{inc_plp_total}}` | `/v1/completions`，batch 16–32 | **`{{inc_plp_reqs}}`** |
| 缺词挖掘、长词回收与领域审查 | 在用 | `missing_words_audit` `{{miss_rows}}` 条、`long_phrase_recovery` `{{rec_rows}}` 条与领域审查 | `{{dict_audit_rows}}` | Chat 与 Completions 批量 | `~{{dict_audit_reqs}}` |
| 上屏联想生成、重排与虚词门控 | 在用 | `everyday.tsv`、重排与 `particles.sqlite3` `{{part_keys}}` 键 / `{{part_evals}}` 次评估 | `{{pred_evals}}` | 生成重排 `1,706` 次，虚词门控 `{{part_reqs}}` 次 | **`{{pred_reqs}}`** |
| 对比蒸馏三语境教师判别 | 在用 | `contrastive_v23/scores.sqlite3` 与 `rear_traps.json` | `{{cont_rows}}` | 3 语境 `/v1/completions`，batch 16–32 | **`~{{cont_reqs}}`** |
| 后训练模型开放续写试探 | 已中止 | 已清理 | `~{{archived_open_trial_rows}}` | 上下文与句中评估 | `~{{archived_open_trial_reqs}}` |
| **正式管线小计** | 在用项汇总 | — | **`{{active_27b_evals}}`** | — | **`~{{active_27b_reqs}}`** |

### `Qwen3.5-35B-A3B-Base` 蒸馏明细

| 阶段 | 状态 | 推理方式与产物 | 前向序列数 | 词元概率计算量 | 原始产出规模 | 推理耗时 |
| --- | --- | --- | ---: | ---: | --- | ---: |
| v1 HTTP 蒸馏 | 已归档 | `llama-server` `--parallel 128` | `{{archived_35b_http_v1}}` 次 HTTP | 受 `n_probs=120` 截断 | 314.1 MiB SQLite，已清理 | 约 45 min |
| v2 全词表主蒸馏 | 在用 | `gram_distill.cc` `batch=128` 输出至 `qwen35_v2/` | `{{v2_seqs}}` 条序列 | 39.16 亿次，共 `{{v1_tok_evals}}` | `stage1` 905.2 万、`stage2` 18.8 万、`rear` 7.0 万、`unigrams` 30.9 万 | 30.1 min |
| v2.4 增量与 `bigram2` 蒸馏 | 在用 | `gram_distill.cc` `batch=128` 输出至 `qwen35_v24_inc/` | `{{v24_seqs}}` 条序列 | 19.77 亿次，共 `{{v24_tok_evals}}` | `stage1` 287.0 万、`stage2` 7.26 万、`bigram2` 5.86 万、`rear` 4.40 万、`unigrams` 37.24 万 | 12.7 min |
| **合计** | — | — | **`{{total_35b_seqs}}`** | **`{{total_tok_evals_yi}} 亿次`** | **1,303.6 万条原生记录** | **有效推理 1.46 h** |
