# 词库说明

`dicts/` 下共有 16 个词库文件，合计 `343,687` 条词、约 `8.98 MiB`。所有词库按四层前缀命名，由根目录的 [extended.dict.yaml](../extended.dict.yaml) 统一引入；平时用不上的领域库或兴趣库，直接在 `extended.dict.yaml` 里注释掉对应行再重新部署即可。

## 四层结构与规模

| 层级 | 建议 | 文件 | 条数 | 体积 | 内容说明 |
| --- | --- | --- | ---: | ---: | --- |
| **L1 基础** | 必开 | `base_chars.dict.yaml` | 8,910 | 114 KiB | 全仓唯一单字源，在 8105 字表基础上补齐常用缺字并做多音字分权 |
| | 必开 | `base_core.dict.yaml` | 52,350 | 1.21 MiB | 现代汉语高频核心词 |
| **L2 扩展** | 推荐开启 | `ext_common.dict.yaml` | 24,991 | 661 KiB | 通用书面语与基础学科常见词 |
| | 推荐开启 | `ext_idiom.dict.yaml` | 8,261 | 302 KiB | 成语、俗语与惯用短语 |
| | 推荐开启 | `ext_poem.dict.yaml` | 4,788 | 223 KiB | 5–16 字常见古诗词名句 |
| | 推荐开启 | `ext_place.dict.yaml` | 36,393 | 947 KiB | 行政区划、地标、高校与常见机构 |
| | 推荐开启 | `ext_person.dict.yaml` | 12,159 | 280 KiB | 历史人物与常见人名 |
| **L3 领域** | 按需开关 | `domain_tech.dict.yaml` | 14,659 | 476 KiB | IT、CS、AI 与软件工程术语 |
| | 按需开关 | `domain_finance.dict.yaml` | 2,144 | 59 KiB | 财经与金融术语 |
| | 按需开关 | `domain_medical.dict.yaml` | 14,377 | 452 KiB | 医学、临床检验与药学词汇 |
| | 按需开关 | `domain_food.dict.yaml` | 7,534 | 222 KiB | 菜名、地方小吃、食材与饮品 |
| | 按需开关 | `domain_animal.dict.yaml` | 6,382 | 184 KiB | 动物与生物物种名 |
| **L4 流行** | 按个人偏好 | `extra_net.dict.yaml` | 73,362 | 1.87 MiB | 搜狗网络热词与口语流行表达 |
| | 按个人偏好 | `extra_acg.dict.yaml` | 73,908 | 1.96 MiB | 萌娘百科与东方 Project 词条 |
| | 按个人偏好 | `extra_minecraft.dict.yaml` | 1,936 | 65 KiB | Minecraft 物品、方块与生物译名 |
| | 按个人偏好 | `extra_emoji.dict.yaml` | 1,533 | 43 KiB | 主词库未收录的 Emoji 触发兜底词，权重封顶 `2,000` |

## 整理规则与修改方式

- **优先级去重**：去重顺序固定为 `L1 > L2 > L3 > L4`。上层已经收录过的词和读音，下层不会重复保留。
- **为什么 `extra_emoji` 权重封顶 `2,000`**：OpenCC 的 Emoji 转换作用于最终打出来的汉字，主词库已有的常用词本来就能直接出 Emoji；留在 `extra_emoji` 里的都是主词库没收的生僻描述词，把权重压在 `2,000` 以内，能避免 `人猿`、`打板` 这类词抢走 `人员`、`打扮` 的首选。
- **拼音与排序**：单字只放在 `base_chars`，古诗词名句控制在 5–16 字，其余词库统一为 2–16 字。拼音统一转写为 `ü→v`、`lue/nue→lve/nve`，所有词库按拼音和词形固定排序，重算词频不会把文件顺序打乱。
- **如何改词或改音**：这些词库的文件头、排序和上游同步都由脚本统一维护，**不要直接手改 `.dict.yaml`**。补单字、改错词、调多音字读音或剔除粘连伪词请改 [tools/dict/dict_fixes.tsv](../tools/dict/dict_fixes.tsv)，多音字和多音词权重比例请改 [tools/freq/polyphone_weights.tsv](../tools/freq/polyphone_weights.tsv)，改完跑一遍 `python3 tools/dict/common.py` 即可生效。

词库清洗过程和词频计算方法见 [tools/docs/lexicon-and-freq.md](../tools/docs/lexicon-and-freq.md)。
