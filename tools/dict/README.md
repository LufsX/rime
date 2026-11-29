# 词库维护脚本

这一组脚本负责 `dicts/` 下 16 个分库和 `opencc/emoji_word.txt` 的日常更新、格式统一、纠音去重与离线扩词。

## 脚本分工

| 文件 | 做什么用 |
| --- | --- |
| `sync.py` | 日常同步主入口。先在隔离目录拉取上游词表并去重，再用本机 `librime` 在全拼和小鹤双拼下试打一遍新增候选：引擎本来就能一次拼出首选的组合词直接跳过，只保留拼不出来的真新词送去算词频，防止删掉的冗余词反复回流 |
| `common.py` | 词库公共读写与规范化入口，统一生成 16 个分库的头部说明，执行 `dict_fixes.tsv` 规则、四层跨库去重、字长检查与固定排序 |
| `dict_fixes.tsv` | 手工维护的修正表，分 `[char]` 补字提权、`[word]` 改错词、`[pinyin]` 改错音、`[drop]` 永久剔除伪词四段 |
| `fetch_upstream.py` | 从 `iDvel/rime-ice` 同步 8105 单字表和 Emoji 词表，从 `outloudvi/mw2fcitx` 增量吸收 2–4 字萌娘百科词条 |
| `fetch_sogou.py` 与 `scel.py` | 下载并解析搜狗 `.scel` 细胞词库，更新网络热词、Minecraft 词库和东方 Project 词条 |
| `gen_emoji.py` | 根据 `opencc/emoji_word.txt` 生成 2–5 字的 `extra_emoji.dict.yaml` |
| `decompose_long.py` | 用真机首候选实测长词，能自然拼出的直接省去，拼不出的优先拆出可复用的 2–4 字完整子词 |
| `mine_missing.py` | 结合大模型单 token 中文词表和复合词词根挖掘缺词，并归入对应分库 |
| `recover_long.py` | 对历史长词先跑引擎实测，再筛回真正打不出来的固定成语、菜名、病名和技术术语 |

## 常用命令

```bash
# 拉取上游更新、过滤冗余组合词并给新词补标词频；加上 --offline 则只读本地缓存不调接口
python3 tools/dict/sync.py

# 不联网拉上游，只跑本地规范化和未标定词补标
python3 tools/dict/sync.py --skip-fetch

# 改完 dict_fixes.tsv 后重新应用规则、刷新头部并排序，不重算词频
python3 tools/dict/common.py
```

背后的词库分层思路与四轮清洗经过见 [tools/docs/lexicon-and-freq.md](../docs/lexicon-and-freq.md)。
