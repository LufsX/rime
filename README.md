# [Rime](https://blog.isteed.cc/post/rime-2022/)

这是一套开箱即用的 Rime 简体中文输入法配置，覆盖全拼和常见双拼，自带整理好的四层词库、长句语言模型 `qwen-zh-hans.gram` 以及上屏联想库 `predict.db`。

## 预览

<img src="https://cdn.isteed.cc/img/rime-2022/pn1.png" width="50%" /><img src="https://cdn.isteed.cc/img/rime-2022/pn2.png" width="50%" />
<img src="https://cdn.isteed.cc/img/rime-2022/pn3.png" width="50%" /><img src="https://cdn.isteed.cc/img/rime-2022/pn4.png" width="50%" />

<img src="https://cdn.isteed.cc/img/rime-2022/fn1.png" width="50%" /><img src="https://cdn.isteed.cc/img/rime-2022/fn2.png" width="50%" />
<img src="https://cdn.isteed.cc/img/rime-2022/fn3.png" width="50%" /><img src="https://cdn.isteed.cc/img/rime-2022/fn4.png" width="50%" />

## 安装与定制

- **安装步骤**：参考 [仓库 Wiki 安装指南](https://github.com/LufsX/rime/wiki/安装输入法方案) 或博客文章 [我的 Rime 配置文件](https://blog.isteed.cc/post/rime-2022/#安装)
- **进阶定制**：参考 [仓库 Wiki 定制指南](https://github.com/LufsX/rime/wiki/定制指南) 与 [鼠须管配置使用](https://blog.isteed.cc/post/squirrel-customization-2022/)
- **皮肤与排序**：参考 [macOS 皮肤预览](<https://github.com/LufsX/rime/wiki/皮肤预览(macOS)>) 与 [候选排序说明](https://github.com/LufsX/rime/wiki/候选排序)

## 主要特性

### 输入方案与日常体验

- 提供朙月拼音全拼，以及小鹤、微软、自然码、拼音加加四套双拼；全拼额外开启了按键纠错与拼写容错
- 支持常见模糊音、Emoji 滤镜、按需简繁切换与 `custom_phrase.txt` 自定义短语
- 支持中英混输自动补空格，默认关闭，可在方案菜单开启 `auto_space`
- 内置日期 `date`、时间 `time`、星期 `week`、时间戳 `timestamp`、以词定字与 `U` 前缀 Unicode 输入，详见 [Lua 扩展说明](lua/README.md)

### 词库、语言模型与联想

- **四层词库**：共 16 个分库、`345,385` 条词，约 `9.00 MiB`。按基础、扩展、专业领域、流行兴趣拆分，可在 `extended.dict.yaml` 中注释掉不需要的词库。详见 [词库说明](dicts/README.md)
- **长句语言模型**：自带 `20.45 MiB`、`3,534,418` 条搭配的 `qwen-zh-hans.gram`。模型由 `Qwen3.5-35B-A3B-Base` 蒸馏并结合多领域语料联合标定，由 `Qwen4-35B-A3B` 与 `Qwen3.8-27B` 复核容易抢占首选的搭配。详见 [语言模型蒸馏记录](tools/docs/gram-distillation.md)
- **离线整句重排**：自带 `18.17 MiB` 的 `lua/sentence_rank.bin`，按上下文从最多 8 条整句候选中重排首选，详见 [基准测试与实测表现](tools/docs/benchmarks.md)
- **上屏联想**：自带 `2.38 MiB` 的 `predict.db`，使用 Rime 官方 `librime-predict` 插件。部署后按 <kbd>F2</kbd> 打开方案菜单勾选「联想」即可启用，推荐手机使用。联想候选跟随简繁开关。继续打字、敲标点或按 <kbd>Esc</kbd> 会自动收起候选

### 默认按键

候选栏默认每页展示 4 个候选词，常用按键如下：

<!--prettier-ignore-->
| 按键 | 平台或范围 | 作用 |
| --- | --- | --- |
| <kbd>;</kbd> | 除微软双拼外 | 二选；微软双拼中为韵母 ing |
| <kbd>Tab</kbd> 或 <kbd>=</kbd> | 通用 | 下一页 |
| <kbd>Shift</kbd> + <kbd>Tab</kbd> 或 <kbd>-</kbd> | 通用 | 上一页 |
| <kbd>[</kbd> / <kbd>]</kbd> | 通用 | 以词定字，分别上屏当前词的首字或尾字 |
| <kbd>Caps_Lock</kbd> | macOS | 切换系统英文输入法 |
| <kbd>Shift_R</kbd> | Windows | 切换中英文输入，需按安装说明取消对应注释 |

## 维护与文档

日常使用直接部署即可，不需要跑任何脚本。如果你打算自己同步词库、重算词频或折腾模型，相关脚本和记录都在 [tools/](tools/README.md) 下：

- [词库分层、词频标定与联想构建](tools/docs/lexicon-and-freq.md)
- [语言模型蒸馏与审计记录](tools/docs/gram-distillation.md)
- [基准测试与历史版本对比](tools/docs/benchmarks.md)
- [本地缓存与模型调用总账](tools/docs/assets-and-resources.md)

## 待办

- [x] 本地脚本按需同步搜狗与上游词库
- [x] 完善深色主题适配
- [x] 支持 Emoji 与模糊拼音
- [x] 适配小狼毫、fcitx5-rime 与 [fcitx5-android](https://github.com/fcitx5-android/fcitx5-android)，感谢 [@luminosara](https://github.com/LufsX/rime/pull/22) 与 [@fbewivpjsbsby](https://github.com/LufsX/rime/discussions/29)
- [x] 补齐主流双拼方案与 [东风破 /plum/](https://github.com/rime/plum) 配方
- [x] 重整四层词库、词频与语言模型
- [ ] 持续补全生僻单字缺字
- [ ] 反查支持

欢迎提 Issue、PR 或在 Discussions 交流～

## 致谢与参考

- [BlindingDark/rime-lua-select-character](https://github.com/BlindingDark/rime-lua-select-character)
- [KyleBing/rime-wubi86-jidian](https://github.com/KyleBing/rime-wubi86-jidian/)
- [iDvel/rime-ice](https://github.com/iDvel/rime-ice)
- [lotem/luna_pinyin.custom.yaml](https://gist.github.com/lotem/2320943)
- [mizorewww/rime-qwen-freq](https://github.com/mizorewww/rime-qwen-freq)
- [placeless/squirrel_config](https://github.com/placeless/squirrel_config)
- [rime/plum](https://github.com/rime/plum/issues/4)
- [rime/rime-prelude](https://github.com/rime/rime-prelude)
- [rime/squirrel](https://github.com/rime/squirrel)
- [rime/weasel](https://github.com/rime/weasel)
- [thunlp/THUOCL](https://github.com/thunlp/THUOCL)
- [搜狗词库](https://pinyin.sogou.com/dict/)
