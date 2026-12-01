# 端到端基准测试套件

直接调用本机鼠须管的 `librime` 动态库，在隔离目录部署方案并跑完 `cases.tsv` 的用例。

## 文件说明

| 文件 | 做什么用 |
| --- | --- |
| `cases.tsv` | 整句、专项与文章节选用例 |
| `rime_probe.c` 与 `rime_api.h` | 直连 `librime` 的探针，首次运行时自动编译到 `tools/.cache/bench/rime_probe` |
| `run_bench.py` | 入口：先做静态检查，再部署并跑完用例，导出 JSON 报告；不通过时以非零码退出 |
| `test_auto_space.py` | 自动空格单测，默认只跑全拼 |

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
