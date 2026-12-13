# 词频标定脚本

三语境前向对数概率配合仓内单字频计算多字词权重，并按多来源文档频率联合校准单字和多字词。具体公式和分位数参数见 [tools/docs/lexicon-and-freq.md](../docs/lexicon-and-freq.md)。

## 文件分工

| 文件 | 做什么用 |
| --- | --- |
| `calibrate.py` | 词频主入口，支持全量重算 `build`、增量补标 `patch`、离线快照回写 `apply`、覆盖率查看 `status`、参考词频对齐 `align-reference`、底座融合 `blend-base` 和多来源校准 `blend-corpus` |
| `scorer.py` | 读取 `tools/.env` 并发请求 vLLM，在中性引用、书面文章、日常聊天三种前缀下计算词语对数概率，结果实时写入 SQLite 方便断点续跑 |
| `polyphone_weights.tsv` | 处理多音权重：`[char]` 用来拆开原本同权的高频多音单字，`[word]` 用来压低多音词的次要读音，避免盖过同音常用词 |
| `homophone_calibrations.tsv` | 经独立语料核对的 33 组同音词温和倍率表，用来修正引号起首打分对后置副词和动补词的压制 |
| `report.json` | 最近一次全量标定的分字长统计量与覆盖率记录 |

## 常用命令

```bash
# 查看当前词库的缓存覆盖情况
python3 tools/freq/calibrate.py status

# 给新入库的词补算词频，也可以传 --words 只重算指定词；加 --offline 则只查本地 SQLite
python3 tools/freq/calibrate.py patch
python3 tools/freq/calibrate.py patch --offline --words 不止

# 直接把 weights.json.gz 里的权重幂等写回全部词库，不请求模型
python3 tools/freq/calibrate.py apply

# 全量重算整个词库并更新 report.json
python3 tools/freq/calibrate.py build --workers 4
```
