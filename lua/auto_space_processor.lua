local spacing = require("lib.spacing")
local M = {}

local RESET = {
    Tab = true, ISO_Left_Tab = true,
    Up = true, Down = true, Home = true, End = true, Page_Up = true, Page_Down = true,
    Escape = true, Insert = true,
}
local NEWLINE = {
    Return = true, KP_Enter = true, Linefeed = true,
}
local MODIFIER_SWITCHES = {Shift_L = true, Shift_R = true, Control_L = true, Control_R = true}
local KEYPAD_OPS = {
    [0xFFAA] = "*",
    [0xFFAB] = "+",
    [0xFFAD] = "-",
    [0xFFAE] = ".",
    [0xFFAF] = "/",
}
local NEUTRAL_KEYCODE = 0

local function code_switches(config)
    local path = "ascii_composer/switch_key"
    local processors = config:get_list("engine/processors")
    local recognizer_seen = false
    for index = 0, processors.size - 1 do
        local processor = processors:get_value_at(index)
        local name = processor and processor:get_string()
        if name == "recognizer" then
            recognizer_seen = true
        elseif name == "ascii_composer" then
            local bindings = config:get_map(path)
            if not bindings then
                bindings = Config(rime_api.get_user_data_dir() .. "/build/default.yaml"):get_map(path)
            end
            local switches = {}
            if bindings then
                for _, key_name in ipairs(bindings:keys()) do
                    if bindings:get_value(key_name):get_string() == "commit_code" then
                        switches[KeyEvent(key_name).keycode] = key_name
                    end
                end
            end
            return switches, not recognizer_seen, true
        end
    end
    return {}, false, false
end

local function printable(key)
    local code = key.keycode
    if code >= 0xFFB0 and code <= 0xFFB9 then
        return string.char(code - 0xFFB0 + 0x30)
    end
    if KEYPAD_OPS[code] then
        return KEYPAD_OPS[code]
    end
    if code >= 0x20 and code <= 0x7E then
        return string.char(code)
    end
end

local function unhandled(env, context, key)
    local engine = env.engine
    if key:release() or not context:get_option("auto_space") then
        return
    end
    if env.newline_recorded then
        env.newline_recorded = false
        return
    end
    local name = key:repr():match("[^+]+$")
    if name:match("_[LR]$") then
        return
    end
    if name == "Caps_Lock" or name == "Eisu_toggle" then
        -- 未启用 Rime ascii_composer 时，Caps_Lock / Eisu_toggle 会切向系统输入法，无法跟踪外部输入。
        if not env.has_ascii_composer then
            spacing.set_neighbors(context, "", "")
        end
        return
    end
    if (name == "Right" or name == "End") and not context:is_composing()
        and not (key:shift() or key:ctrl() or key:alt() or key:super()) then
        spacing.finish_separator(engine)
    end
    if RESET[name] or key:ctrl() or key:alt() or key:super()
        or (key:shift() and (name == "Left" or name == "Right" or name == "Delete" or name == "BackSpace")) then
        spacing.set_neighbors(context, "", "")
        return
    end
    if NEWLINE[name] then
        spacing.record(context, "\n")
        return
    end

    local left, right = spacing.neighbors(context)
    if name == "Left" or name == "BackSpace" then
        local last = utf8.offset(left, -1)
        if last then
            local char = left:sub(last)
            spacing.set_neighbors(context, left:sub(1, last - 1), name == "Left" and char .. right or right)
        else
            spacing.set_neighbors(context, "", "")
        end
    elseif name == "Right" or name == "Delete" then
        local next_pos = utf8.offset(right, 2)
        if next_pos then
            local char = right:sub(1, next_pos - 1)
            spacing.set_neighbors(context, name == "Right" and left .. char or left, right:sub(next_pos))
        elseif name == "Right" then
            spacing.set_neighbors(context, "", "")
        end
    else
        local char = printable(key)
        if char then
            if context.input == "" and spacing.needs_space(left, char) then
                engine:commit_text(" ")
                context.commit_history:pop_back()
                char = " " .. char
            end
            spacing.record(context, char)
        end
    end
end

local function flush_ascii(env, line_break)
    local engine = env.engine
    local context = engine.context
    env.ascii_pending = false
    local left, right = spacing.neighbors(context)
    spacing.commit(engine, spacing.format(context.input, left, line_break and "" or right))
end

function M.init(env)
    local context = env.engine.context
    env.code_switches, env.ascii_before_recognizer, env.has_ascii_composer = code_switches(env.engine.schema.config)
    env.spacing_id = spacing.attach(context)
    env.newline_recorded = false
    env.editing = false
    env.bare_shift = nil
    env.update_conn = context.update_notifier:connect(function(ctx)
        -- 前端清理会话也会触发空更新；只有内部上屏/清理或刚触发的删空/提交可以沿用邻字。
        if not env.editing and not spacing.is_committing(ctx) and not ctx:is_composing() then
            spacing.set_neighbors(ctx, "", "")
        end
        env.editing = false
    end)
    env.commit_conn = context.commit_notifier:connect(function(ctx)
        if ctx:get_option("auto_space") then
            env.editing = true
            spacing.record(ctx, ctx:get_commit_text())
            env.ascii_committed = env.ascii_pending
        end
    end)
    if context.unhandled_key_notifier then
        env.unhandled_conn = context.unhandled_key_notifier:connect(function(ctx, key)
            unhandled(env, ctx, key)
        end)
    end
    env.option_conn = context.option_update_notifier:connect(function(ctx, option)
        if option == "auto_space" and not ctx:get_option(option) then
            spacing.set_neighbors(ctx, "", "")
            env.ascii_pending = false
            env.ascii_committed = false
        elseif option == "ascii_mode" and not ctx:get_option(option) and env.ascii_pending then
            if ctx.input ~= "" then
                flush_ascii(env)
            elseif env.ascii_committed then
                local left, right = spacing.neighbors(ctx)
                if spacing.needs_space(left, right) then
                    spacing.commit(env.engine, " ")
                end
            end
            env.ascii_pending = false
            env.ascii_committed = false
        end
    end)
end

function M.fini(env)
    env.commit_conn:disconnect()
    env.update_conn:disconnect()
    env.option_conn:disconnect()
    if env.unhandled_conn then
        env.unhandled_conn:disconnect()
    end
    spacing.detach(env.spacing_id)
end

local function raw_commit(engine, keep_selection)
    local context = engine.context
    local input = context.input
    local left, right = spacing.neighbors(context)
    if keep_selection then
        local original = context:get_commit_text()
        local formatted = spacing.format(spacing.format_inside(original), left, right)
        if formatted == original then
            return 2
        end
        spacing.commit(engine, formatted)
        return 1
    end
    local prefix, consumed = spacing.prefix(context, #input, true)
    local raw = input:sub(consumed + 1)
    local formatted = spacing.format(spacing.format_inside(raw), left .. prefix, right)
    if raw == "" or formatted == raw then
        return 2
    end
    spacing.commit(engine, prefix .. formatted)
    return 1
end

local function switches_with_code(key, env)
    local name = env.code_switches[key.keycode]
    local release = key:release()
    if name == "Caps_Lock" or name == "Eisu_toggle" then
        env.switch_press = nil
        return not release and not key:caps()
    end

    local pressed = env.switch_press
    if not release then
        if name and MODIFIER_SWITCHES[name] and not key:alt() and not key:super() and not key:caps()
            and not (key:shift() and key:ctrl()) and rime_api.get_time_ms then
            if not pressed then
                env.switch_press = {code = key.keycode, time = rime_api.get_time_ms()}
            end
        else
            env.switch_press = nil
        end
    elseif pressed and (name or key.keycode >= 0xFFE1 and key.keycode <= 0xFFEE) then
        env.switch_press = nil
        return pressed.code == key.keycode and rime_api.get_time_ms() - pressed.time < 500
    end
    return false
end

function M.func(key, env)
    local engine = env.engine
    local context = engine.context
    env.newline_recorded = false
    env.editing = false
    if not context:get_option("auto_space") then
        env.switch_press = nil
        return 2
    end
    if key.keycode == NEUTRAL_KEYCODE then
        return 2
    end

    local switch_was_pressed = env.switch_press ~= nil
    if switches_with_code(key, env) and context.input ~= "" then
        if env.ascii_pending then
            flush_ascii(env)
        else
            raw_commit(engine)
        end
        return 2
    end
    local repr = key:repr()
    local base_name = repr:match("[^+]+$")
    local is_shift = base_name == "Shift_L" or base_name == "Shift_R"
    if key:release() then
        -- 聊天软件（如 Telegram）常在非编码态直接拦截 Shift+Return 换行而不转发 Return，
        -- 鼠须管仅能看到孤立的 Shift 按下与松开；非切换用途的孤立 Shift 释放时清空邻字。
        if env.bare_shift and key.keycode == env.bare_shift then
            env.bare_shift = nil
            if not context:is_composing() then
                spacing.set_neighbors(context, "", "")
            end
        end
        return 2
    end
    if is_shift then
        if not context:is_composing() and not env.code_switches[key.keycode]
            and not key:ctrl() and not key:alt() and not key:super() then
            env.bare_shift = key.keycode
        else
            env.bare_shift = nil
        end
    else
        env.bare_shift = nil
    end

    local modified = key:ctrl() or key:alt() or key:super()
    -- 仅在非编码态按键入口统一执行空闲过期检查，编码期间保留同一次输入的邻字。
    if not context:is_composing() then
        spacing.expire_if_stale(context)
    end
    -- 仅对确实会改变编码并可能删空输入的退格/删除/取消键开启一次性的 editing 保护，
    -- 避免 Right 或修饰键等不产生 update_notifier 的按键留下跨事件标志干扰前端 CLEAR。
    if context:is_composing() and not modified and (
        (base_name == "BackSpace" and context.caret_pos > 0)
        or (base_name == "Delete" and context.caret_pos < #context.input)
        or base_name == "Escape"
    ) then
        env.editing = true
    end

    -- 鼠须管会把 Command 及部分应用拦截的 Option / Control 快捷键交给应用，Rime 只能看到修饰键本身。
    if key:super() or base_name == "Super_L" or base_name == "Super_R"
        or base_name == "Alt_L" or base_name == "Alt_R"
        or ((base_name == "Control_L" or base_name == "Control_R") and not env.code_switches[key.keycode]) then
        spacing.set_neighbors(context, "", "")
    end
    -- 未启用 Rime ascii_composer 时，按 Caps_Lock / Eisu_toggle 切系统输入法必须清空邻字。
    if not env.has_ascii_composer and (base_name == "Caps_Lock" or base_name == "Eisu_toggle") then
        spacing.set_neighbors(context, "", "")
        return 2
    end
    if spacing.take_repeat_space(context) and repr == "space" and not context:is_composing() then
        return 1
    end
    local raw_enter = repr == "Return" or repr == "KP_Enter"
    local newline_key = NEWLINE[base_name] == true
    -- 非编码态下直接记录换行或清空快捷键上下文，避免依赖 unhandled_key_notifier 导致漏记。
    if not context:is_composing() then
        if newline_key then
            if modified then
                spacing.set_neighbors(context, "", "")
            else
                spacing.record(context, "\n")
                env.newline_recorded = true
            end
            return 2
        elseif modified and not base_name:match("_[LR]$") then
            spacing.set_neighbors(context, "", "")
            return 2
        end
    end

    local char = not modified and printable(key)
    if char and char:match("^%d$") and not context:is_composing()
        and not context:get_option("full_shape") and not context:get_option("ascii_mode") then
        local left = spacing.neighbors(context)
        spacing.commit(engine, spacing.format(char, left, ""))
        return 1
    end
    if context:get_option("ascii_mode") then
        if env.ascii_pending and context.input == "" then
            env.ascii_pending = false
            env.ascii_committed = false
        end
        if env.ascii_pending then
            if switch_was_pressed and (char or repr == "BackSpace" or repr == "Escape") then
                engine:process_key(KeyEvent(NEUTRAL_KEYCODE, 0))
            end
            if repr == "BackSpace" then
                local input = context.input
                if #input <= 1 or (#input == 2 and input:sub(1, 1) == " ") then
                    env.ascii_pending = false
                    env.ascii_committed = false
                    spacing.clear(context)
                else
                    context:pop_input(1)
                end
                return 1
            elseif repr == "Escape" then
                env.ascii_pending = false
                env.ascii_committed = false
                spacing.clear(context)
                return 1
            elseif char == " " then
                env.ascii_pending = false
                spacing.commit(engine, context.input .. " ")
                return 1
            elseif char then
                context:push_input(char)
                return 1
            elseif raw_enter or (newline_key and not modified) then
                flush_ascii(env, true)
                spacing.record(context, "\n")
                env.newline_recorded = true
            elseif newline_key and modified then
                flush_ascii(env, true)
                spacing.set_neighbors(context, "", "")
            elseif RESET[repr] or repr == "Left" or repr == "Right" or repr == "Delete" then
                flush_ascii(env, false)
            end
            return 2
        elseif context.input == "" and char then
            local left, right = spacing.neighbors(context)
            local leading = spacing.needs_space(left, char)
            local trailing = spacing.needs_space(char, right)
            if switch_was_pressed and (leading or trailing or not env.ascii_before_recognizer) then
                engine:process_key(KeyEvent(NEUTRAL_KEYCODE, 0))
            end
            if trailing then
                env.ascii_pending = true
                context:push_input(leading and " " .. char or char)
                return 1
            elseif leading then
                spacing.commit(engine, " " .. char)
                return 1
            elseif not env.ascii_before_recognizer then
                return 0
            end
        end
    end

    if context.input ~= "" and (raw_enter or (repr == "space" and not context:has_menu())) then
        return raw_commit(engine, not raw_enter)
    end
    return 2
end

function M.punctuation(key, env)
    local engine = env.engine
    local context = engine.context
    if key:release() or key:ctrl() or key:alt() or key:super() or context.input == ""
        or not context:get_option("auto_space") or context:get_option("ascii_punct") then
        return 2
    end
    local char = printable(key)
    local left, right = spacing.neighbors(context)
    if right == "" or not char or not char:match("%p") then
        return 2
    end
    local shape = context:get_option("full_shape") and "full_shape" or "half_shape"
    local mapping = engine.schema.config:get_map("punctuator/" .. shape)
    if mapping and mapping:has_key(char) and context:get_commit_text():sub(-1) == " " then
        spacing.set_neighbors(context, left, "")
        context:refresh_non_confirmed_composition()
        context:get_commit_text()
        spacing.set_neighbors(context, left, right)
    end
    return 2
end

return M
