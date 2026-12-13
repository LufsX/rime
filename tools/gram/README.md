# 语言模型蒸馏与审计工具

这一目录包含 `qwen-zh-hans.gram` 从生成词表载荷、全词表 PMI 蒸馏、同音陷阱清洗到对比调优和二进制编译的完整工具链。设计细节和历史实验对比见 [tools/docs/gram-distillation.md](../docs/gram-distillation.md)。

## 文件分工

| 文件 | 做什么用 |
| --- | --- |
| `build_payload_v2.py` | 从 16 个分库和 `tools/predict/` 导出词表 `lexicon.tsv` 与多语境前缀列表 `contexts.tsv` |
| `gram_distill.cc` | C++17 + OpenMP 编写的 `libllama` 蒸馏程序，不走 HTTP，直接在全词表上扫描单 token 和双 token 搭配并输出 `stage1`、`stage2`、`bigram2`、`rear`、`unigrams` |
| `build_gram.py` | 提供共享词典索引 `Lexicon`、同音疑点枚举，以及向本地 SQLite 批量写入句中对数概率 `phrase_lp` |
| `assemble_qwen35_v2.py` | 把原始蒸馏结果组装成 `.gram`：负责分层配额、合入增量池、筛选 2 字非词搭配、恢复条件虚词桥接、清洗同音残片与句尾 `$` 陷阱 |
| `contrastive.py` 与 `test_contrastive.py` | 在独立训练语料上回放真实错例，请教师模型在三种语境下判别优劣，达成多源共识后微调 `.gram` 权重，附带 8 项单元测试 |
| `corpus_adjust.py` | 按词边界、同音竞争和跨来源支持度计算动态权重，使用 `blend-corpus` 快照补偿蒸馏搭配的词频变化 |
| `rank_codec.py` | 编码分块索引和哈夫曼码流，向 `compact.py` 提供正分三元键 |
| `sentence_rank.py` | 统计分来源的单字、二元和三元文档频率，用已拟合的系数编译 `lua/sentence_rank.bin` |
| `compact.py` | 量化叶节点搭配权重，压缩编译后的 `.gram` 体积 |
| `reverse_audit.py` | `mine` 采集训练句的竞争候选，`score` 分教师缓存三语境评分，`apply` 按双教师共识和正确命中记录降权 |
| `gram_builder.cc` 与 `darts.h` | `Rime::Grammar/1.0` 格式的独立编译、导出与单键查询工具，底层双数组 Trie 使用 BSD-3-Clause 协议的 `darts.h` |

## 重建二字跨词搭配和整句重排模型

以下命令使用本地训练缓存与基础 `.gram`，输出路径须为新文件。`--boundary-pairs` 也可用 `--corpus` 直接读取多来源原文，替代 `--stats-keys` 和 `--stats-comp`。

```bash
gram_cache=tools/.cache/gram
python3 tools/gram/corpus_adjust.py --boundary-pairs \
  --base "$gram_cache/ceiling/base.gram" \
  --protect "$gram_cache/scale1m/a6_clean.audit.json" \
  --protect "$gram_cache/joint/reviewed.audit.json" \
  --stats-keys "$gram_cache/ceiling/pairs.tsv" --stats-comp "$gram_cache/ceiling/comp.tsv" \
  --bigram2 "$gram_cache/qwen35_v24_inc/bigram2.tsv" \
  --output "$gram_cache/out/candidate.gram"

python3 tools/gram/sentence_rank.py \
  "$gram_cache"/joint/parts/{finance,forum,it_blog,lccc,literature,medical,news,reviews,weibo,zhihu}.tsv.gz \
  --output "$gram_cache/out/sentence_rank.bin"
```

重排编译器依赖 NumPy。每个来源提供一份 UTF-8 TSV 或 TSV.GZ，每行一篇记录，第一列是来源名，其余列是独立的纯汉字片段。各来源从第 0 行开始计数，行号除以 13 余 3 的记录留给系数拟合。重建时需保留原始记录顺序。统计和拟合方法见[蒸馏记录](../docs/gram-distillation.md)。

## 基础模型蒸馏与对比审计

```bash
# 1. 导出词表与上下文列表
python3 tools/gram/build_payload_v2.py

# 2. 编译并运行全词表 PMI 蒸馏，需要 Qwen3.5-35B-A3B-Base 模型和 llama.cpp 动态库
g++ -O3 -std=c++17 -fopenmp -I/path/to/llama-inc tools/gram/gram_distill.cc \
  -L/path/to/llama-lib -Wl,-rpath,/path/to/llama-lib -lllama -lggml -lggml-base -o gram_distill
LD_LIBRARY_PATH=/path/to/llama-lib OMP_NUM_THREADS=8 \
  ./gram_distill distill Qwen3.5-35B-A3B-Base.i1-Q6_K.gguf lexicon.tsv contexts.tsv out_v2 128 /path/to/llama-lib

# 3. 读取本地缓存组装基础模型，大约 12 秒跑完
python3 tools/gram/assemble_qwen35_v2.py --name base_cand \
  --inc-dir tools/.cache/gram/qwen35_v24_inc --inc-cap 5 --inc-min-clp -4.8 --inc-min-pmi 3.8 \
  --cap-char 64 --rear-traps tools/.cache/gram/contrastive_v23/rear_traps.json --rear-trap-margin 0.8 \
  --enable-bigram2 --b2-min-plp -15.5 --b2-margin 0.0 --b2-hi 138000

# 4. 跑独立语料对比审计、评测并安装到仓库根目录
contrastive_dir=tools/.cache/gram/contrastive_v23
base_gram=tools/.cache/gram/out/base_cand.gram
python3 tools/gram/contrastive.py collect --corpus "$contrastive_dir/train_corpus.tsv" \
  --gram "$base_gram" --output "$contrastive_dir/pairs_exact.json" --fuzzy nasal
python3 tools/gram/contrastive.py score --pairs "$contrastive_dir/pairs_exact.json" \
  --teacher Qwen3.8-27B --scores "$contrastive_dir/scores.sqlite3"
python3 tools/gram/contrastive.py build --pairs "$contrastive_dir/pairs_exact.json" \
  --scores "$contrastive_dir/scores.sqlite3" --gram "$base_gram" --min-sources 2 --name release_cand
python3 tools/gram/assemble_qwen35_v2.py --name release_cand --eval
python3 tools/gram/assemble_qwen35_v2.py --name release_cand --install
```

## 注意事项

- 已完成的 `stage1.tsv`、`bigram2.tsv` 和句中概率缓存可离线重装配。`--enable-bigram2 --b2-boundary-min-contexts 2` 允许接纳少量低于常规 PMI/CLP 门槛的非词典双字键。候选必须符合 PMI ≥ 2.2、CLP ≥ -6 的蒸馏筛选底线，并在至少两个不同的「多字词 + 单字」中满足常规 PMI/CLP 门槛。这些更长的搭配须保留在清洗后的搭配池里。新增双字键沿用句中概率、词头残片与同音审计，权重最高取 `--col-lo` 与 `--b2-hi` 的中点。默认 `0` 关闭扩展。
- 不要针对评测集或盲测集写任何硬编码白名单，所有错误分析和对比样本采集都只能在独立训练语料或词库结构上进行。
- 开放候选蒸馏使用预训练底座 `Qwen3.5-35B-A3B-Base`，双教师闭集审计使用 `Qwen4-35B-A3B` 与 `Qwen3.8-27B`。
