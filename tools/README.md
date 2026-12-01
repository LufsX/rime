# 维护与构建工具

`tools/` 下放着平时维护词库、重算词频、训练语言模型、生成联想库以及打包测试用的全部脚本。根目录只留一键打包入口 `package.py`、环境变量示例 `.env.example` 和 Python 依赖 `requirements.txt`，其余按用途分成 8 个子目录。

## 目录一览

| 目录 | 用途 | 详细说明 |
| --- | --- | --- |
| `tools/dict/` | 拉取上游词库、统一生成词典头部、纠音去重、过滤可自然拼出的冗余词 | [dict/README.md](dict/README.md) |
| `tools/freq/` | 三语境词频打分、多音字与多音词分权、同音微调与离线权重回写 | [freq/README.md](freq/README.md) |
| `tools/gram/` | `qwen-zh-hans.gram` 全词表 PMI 蒸馏、同音与对比审计、二进制编译 | [gram/README.md](gram/README.md) |
| `tools/predict/` | `predict.db` 联想候选生成、结构助词门控、编译与逐字节往返校验 | [predict/README.md](predict/README.md) |
| `tools/bench/` | 调用本机 `librime` 跑 18 个整句场景与 7 类专项共 491 项端到端回归测试 | [bench/README.md](bench/README.md) |
| `tools/docs/` | 设计原理、实验复盘、评测结果，以及总账渲染脚本 `update_ledger.py` 与 Markdown 模板目录 `templates/` | 见下方文档列表 |
| `tools/recipes/` | 东风破 plum 安装配方，包含 `install`、`update` 和 `enable_ascii` | — |
| `tools/patch/` | 开启西文输入的静态补丁示例 `enable_ascii.yaml` | — |
| `tools/.cache/` | 本地打分数据库、蒸馏原始结果和评测探针，已在 `.gitignore` 中忽略 | [.cache/README.md](.cache/README.md) |

## 常用命令

```bash
# 同步上游词库，自动跳过引擎本来就能拼出的冗余词，并给新词补标词频
python3 tools/dict/sync.py

# 只修改了 dict_fixes.tsv 等本地规则时，重新规范化并排序词库
python3 tools/dict/common.py

# 查看词频缓存状态、增量补标、从快照回写权重或全量重算
python3 tools/freq/calibrate.py status
python3 tools/freq/calibrate.py patch
python3 tools/freq/calibrate.py apply
python3 tools/freq/calibrate.py build --workers 4

# 利用本地缓存重建并校验上屏联想库 predict.db
python3 tools/predict/build.py
python3 tools/predict/validate.py

# 跑单测、快速基准回归与刷新模型算力总账
python3 -m unittest discover -s tools/bench -p 'test_*.py'
python3 -m unittest tools/gram/test_contrastive.py
python3 tools/bench/run_bench.py
python3 tools/docs/update_ledger.py

# 一键生成可发布的压缩包，默认输出到 dist/Rime-日期-时间.zip
python3 tools/package.py
```

## 技术记录

- [词库分层、词频标定与联想构建](docs/lexicon-and-freq.md)
- [语言模型蒸馏与同音审计记录](docs/gram-distillation.md)
- [端到端基准测试与各版本实测对比](docs/benchmarks.md)
- [本地缓存清单与模型调用总账](docs/assets-and-resources.md)
