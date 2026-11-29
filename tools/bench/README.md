# 端到端基准测试套件

这一套测试直接调用本机鼠须管的 `librime` 动态库，通过 15 个维度共 435 条用例检验词库、词频、语言模型、联想和扩展脚本的实际表现，防止改一处坏一片。

## 文件说明

| 文件 | 做什么用 |
| --- | --- |
| `cases.tsv` | 435 条测试用例，包含 358 条分属 11 类场景的整句连打用例，以及 77 条简拼、上屏上下文、联想冒烟和扩展功能用例 |
| `rime_probe.c` 与 `rime_api.h` | C 语言写的轻量探针，直接连 `librime` 测首选、前 4 候选、上屏后上下文接续、联想开关状态机与进程内解码耗时，首次运行时自动编译到 `tools/.cache/bench/rime_probe` |
| `run_bench.py` | 测试入口：先做词库去重排序检查和用例读音合法性检查，再在临时隔离目录部署 5 套方案，跑完模糊音矩阵、A/B 对比并导出 JSON 报告 |

## 常用命令

```bash
# 跑完整套 5 方案、默认前后鼻音模糊音、专项回归与静态检查
python3 tools/bench/run_bench.py

# 日常改完快速验证，只测全拼和小鹤双拼
python3 tools/bench/run_bench.py --fast

# 测试 9 组不同模糊音配置下的退化幅度
python3 tools/bench/run_bench.py --gram-only --fast \
  --fuzzy an-ang en-eng --fuzzy nasal --fuzzy retroflex --fuzzy nasal retroflex --fuzzy all

# 对比两个 .gram 的增减明细，把新退化或新修复的句子打印出来
python3 tools/bench/run_bench.py --gram-only --fast --gram /path/to/new.gram \
  --compare-gram qwen-zh-hans.gram --show-misses --json tools/.cache/bench/ab.json
```

完整的测试指标说明和各版本实测成绩见 [tools/docs/benchmarks.md](../docs/benchmarks.md)。
