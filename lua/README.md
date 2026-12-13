# Lua 扩展说明

五套输入方案都直接在各自的 `engine` 里挂载 `lua/` 下的脚本，不需要在仓库根目录额外放置 `rime.lua`。共享依赖放在 `lua/lib/`，由各组件通过 `require` 加载。

| 脚本文件 | 组件类型 | 触发方式或开关 | 作用说明 |
| --- | --- | --- | --- |
| `sentence_rank.lua` | filter | 五套方案默认开启，在 Emoji 和简繁转换前执行 | 加载同目录的 `sentence_rank.bin`（`LUFSRK02`），按需解码，为同一输入区间、至少三个汉字的等长整句重排。保留一条原生整句及后续词组和单字。模型缺失、格式不匹配或截断时保留原首选 |
| `auto_space.lua` | filter | 方案菜单 `auto_space`，默认关闭 | 按相邻字符补空格，保留候选内的 `U盘`、`T恤`、`B站` 等单字母缩略词 |
| `auto_space_processor.lua` | processor | 随 `auto_space` 联动 | 覆盖回车或空格上屏原码、Rime 西文模式和用左右键回到近期输入的文字中间 |
| `date_translator.lua` | translator | 输入 `date`、`time`、`datetime`、`timestamp`、`week`、`month` | 输出日期、时间、ISO 时间、Unix 秒级时间戳、星期和英文月份。无法取得时区偏移时，ISO 时间使用 `+08:00` |
| `fcitx5_mobile.lua` | processor | 仅手机端补丁 `tools/patch/fcitx5_android.yaml` 启用 | 数字 0-9 及小键盘直接上屏；联想候选时空格不选词 |
| `select_character.lua` | processor | 候选状态下按 `[` 或 `]` | 以词定字，`[` 上屏当前词第一个字，`]` 上屏最后一个字，长句分段选词时已选好的前半句会原样保留 |
| `unicode_input.lua` | translator | 输入 `U` 加十六进制码位，如 `U4e2d` | 按 Unicode 码位直接输入字符，同时给出后续前缀候选，自动跳过非法的 UTF-16 代理区码位 |
| `candidate_sorting/long_phrase_first.lua` | filter | 在 schema 中取消注释启用 | 把长词排到前面 |
| `candidate_sorting/single_char_first.lua` | filter | 在 schema 中取消注释启用 | 把单字排到前面 |
| `candidate_sorting/single_char_only.lua` | filter | 在 schema 中取消注释启用 | 候选栏只保留单字 |

自动空格依赖 Rime 收到的按键和上屏记录。鼠标跳到任意位置、粘贴和切到系统英文输入源时，Lua 无法读取应用中的光标两侧文字。`tools/patch/` 的西文补丁用 `engine/processors/@before 1` 把 `ascii_composer` 插到处理器首位；沿用旧版补丁的 `@before 4` 会落到 `recognizer` 之后，需要改成 `@before 1`。
