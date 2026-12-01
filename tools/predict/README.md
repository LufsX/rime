# 上屏联想库构建工具

根目录下的 `predict.db` 由官方 `librime-predict` 插件加载，五套方案共用，每次上屏后最多给出 4 个联想词且只联想一步。繁体模式通过 `lua/predict_history.lua` 用原始简体候选查库，联想候选沿用方案的 OpenCC 转换。目前共收录 **`47,831` 个触发键、`171,338` 条联想候选**，体积 `2.27 MiB`；单字候选占 `15.7%`，带 `的/地/得` 的键占 `6.6%`。

## 文件分工

| 文件 | 做什么用 |
| --- | --- |
| `everyday_keys.txt` 与 `everyday.tsv` | `5,044` 个高频单字、日常口语、热梗和技术词触发键，由 `generate.py` 生成后按真实条件概率重新排序 |
| `overrides.tsv` | `176` 条手工指定的优先联想词 |
| `legacy.tsv.gz` | `29,960` 键、`283,188` 条本地蒸馏出来的长尾兜底候选 |
| `score_particles.py` | 专门给 `35,566` 个核心与日常键计算接 `的/地/得` 的真实条件概率，规避分词跨词合并带来的偏差，结果存放在 `tools/.cache/predict/particles.sqlite3` |
| `build.py` | 按顺序合并手工优先项、日常核心表、920 万条全词表条件概率、长尾兜底快照与 `的/地/得` 门控结果，不对文言或书面单字设人工屏蔽表，最后调用 `build_predict` 编译出 `predict.db` |
| `validate.py` | 检查高频词覆盖率、单字与助词比例以及垃圾套话过滤情况，并用 `dump_predict` 把编译好的 `predict.db` 全量倒出来逐字节核对 |

## 常用命令

```bash
# 直接用本地缓存重新编译并全量校验 predict.db
python3 tools/predict/build.py
python3 tools/predict/validate.py

# 词表变动后增量补算 的/地/得 条件概率缓存，会读取 tools/.env 里的 vLLM 配置
python3 tools/predict/score_particles.py

# 往 everyday_keys.txt 加新词后，增量生成日常联想候选
python3 tools/predict/generate.py --output tools/predict/everyday.tsv
```

详细的分层合并逻辑见 [tools/docs/lexicon-and-freq.md](../docs/lexicon-and-freq.md)。
