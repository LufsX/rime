# Lua 扩展说明

五套输入方案都直接在各自的 `engine` 里挂载 `lua/` 下的脚本，不需要在仓库根目录额外放置 `rime.lua`。

| 脚本文件 | 组件类型 | 触发方式或开关 | 作用说明 |
| --- | --- | --- | --- |
| `auto_space.lua` | filter | 方案菜单 `auto_space`，默认关闭 | 中英混输时自动在中英文之间补空格，兼顾 8 秒内的连续上屏与单个候选词内部的中英衔接，同时跳过 `U盘`、`T恤`、`B站` 这类单字母缩略词 |
| `auto_space_processor.lua` | processor | 随 `auto_space` 联动 | 处理同一组合内「已选中文 + 后续纯英文」的段间空格；换行、退格或方向键移动光标时清空状态 |
| `date_translator.lua` | translator | 输入 `date`、`time`、`datetime`、`timestamp`、`week`、`month` | 快速输入当天日期、当前时间、ISO 时间、Unix 秒级时间戳、星期和英文月份 |
| `fcitx5_mobile.lua` | processor | 仅手机端补丁 `tools/patch/fcitx5_android.yaml` 启用 | 数字 0-9（含小键盘）直接上屏；联想候选时空格不选词 |
| `select_character.lua` | processor | 候选状态下按 `[` 或 `]` | 以词定字，`[` 上屏当前词第一个字，`]` 上屏最后一个字，长句分段选词时已选好的前半句会原样保留 |
| `unicode_input.lua` | translator | 输入 `U` 加十六进制码位，如 `U4e2d` | 按 Unicode 码位直接输入字符，同时给出后续前缀候选，自动跳过非法的 UTF-16 代理区码位 |
| `candidate_sorting/long_phrase_first.lua` | filter | 在 schema 中取消注释启用 | 把长词排到前面 |
| `candidate_sorting/single_char_first.lua` | filter | 在 schema 中取消注释启用 | 把单字排到前面 |
| `candidate_sorting/single_char_only.lua` | filter | 在 schema 中取消注释启用 | 候选栏只保留单字 |
