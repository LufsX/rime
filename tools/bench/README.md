# 端到端基准测试套件

这一套测试直接调用本机鼠须管的 `librime` 动态库，通过 18 个整句场景与 7 类专项共 491 条用例检验词库、词频、语言模型、联想和扩展脚本的实际表现，防止改一处坏一片。

## 文件说明

| 文件 | 做什么用 |
| --- | --- |
| `cases.tsv` | 491 条测试用例，包含 414 条分属 18 类场景的整句连打用例（含 56 条新闻/科技/文学/财经/生活/评论/长段文章节选），以及 77 条简拼、上屏上下文、联想和扩展功能用例 |
| `rime_probe.c` 与 `rime_api.h` | C 语言写的轻量探针，直接连 `librime` 测首选、前 4 候选、上屏后上下文接续、联想开关状态机与进程内解码耗时，首次运行时自动编译到 `tools/.cache/bench/rime_probe` |
| `run_bench.py` | 测试入口：先做词库去重排序检查和用例读音合法性检查，再在临时隔离目录部署方案（默认全拼，`--all-schemas` 时 5 套），跑完模糊音矩阵、A/B 对比并导出 JSON 报告 |

## 常用命令

```bash
# 默认只测全拼、前后鼻音模糊音、专项回归与静态检查
python3 tools/bench/run_bench.py

# 需要时再跑全部 5 套方案
python3 tools/bench/run_bench.py --all-schemas

# 测试多组模糊音配置下的退化幅度
python3 tools/bench/run_bench.py --gram-only \
  --fuzzy an-ang en-eng --fuzzy nasal --fuzzy retroflex --fuzzy nasal retroflex --fuzzy all

# 对比两个 .gram 的增减明细，把新退化或新修复的句子打印出来
python3 tools/bench/run_bench.py --gram-only --gram /path/to/new.gram \
  --compare-gram qwen-zh-hans.gram --show-misses --json tools/.cache/bench/ab.json
```

完整的测试指标说明和各版本实测成绩见 [tools/docs/benchmarks.md](../docs/benchmarks.md)。
