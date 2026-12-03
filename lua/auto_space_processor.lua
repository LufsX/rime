local spacing = require("lib.spacing")
local M = {}

local RESET = {
    Tab = true, ISO_Left_Tab = true,
    Up = true, Down = true, Home = true, End = true, Page_Up = true, Page_Down = true,
    Escape = true, Insert = true,
}
local MODIFIER_SWITCHES = {Shift_L = true, Shift_R = true, Control_L = true, Control_R = true}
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
                for _, name in ipairs(bindings:keys()) do
                    if bindings:get_value(name):get_string() == "commit_code" then
                        switches[KeyEvent(name).keycode] = name
                    end
                end
            end
            return switches, not recognizer_seen
        end
    end
    return {}, false
end

local function printable(key)
    local code = key.keycode
    if code >= 0xFFB0 and code <= 0xFFB9 then
        return string.char(code - 0xFFB0 + 0x30)
    end
    if code >= 0x20 and code <= 0x7E then
        return string.char(code)
    end
end

local function unhandled(engine, context, key)
    if key:release() or not context:get_option("auto_space") then
        return
    end
    local name = key:repr():match("[^+]+$")
    if name:match("_[LR]$") or name == "Caps_Lock" or name == "Eisu_toggle" then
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
    if name == "Return" or name == "KP_Enter" then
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
    env.code_switches, env.ascii_before_recognizer = code_switches(env.engine.schema.config)
    env.spacing_id = spacing.attach(context)
    env.update_conn = context.update_notifier:connect(function(ctx)
        -- 前端清理会话也会触发空更新；只有正在处理的编辑键或上屏可以沿用邻字。
        if not env.editing and not ctx:is_composing() then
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
            unhandled(env.engine, ctx, key)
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
    local formatted = spacing.format(spacing.format_inside(raw), prefix ~= "" and prefix or left, right)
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
    if not context:get_option("auto_space") then
        env.switch_press = nil
        return 2
    end
    if key.keycode == NEUTRAL_KEYCODE then
        return 2
    end

    local switch_was_pressed = env.switch_press ~= nil
    if switches_with_code(key, env) and context.input ~= "" then
        env.editing = true
        if env.ascii_pending then
            flush_ascii(env)
        else
            raw_commit(engine)
        end
        return 2
    end
    env.editing = not key:release() and context:is_composing()
    if key:release() then
        return 2
    end

    local repr = key:repr()
    -- 鼠须管把 Command 快捷键交给应用，Rime 只能看到修饰键本身。
    if key:super() or repr == "Super_L" or repr == "Super_R" then
        spacing.set_neighbors(context, "", "")
    end
    if spacing.take_repeat_space(context) and repr == "space" and not context:is_composing() then
        return 1
    end
    local enter = repr == "Return" or repr == "KP_Enter"
    local modified = key:ctrl() or key:alt() or key:super()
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
                context:pop_input()
                if context.input == " " then
                    context:clear()
                end
                return 1
            elseif repr == "Escape" then
                env.ascii_pending = false
                context:clear()
                return 1
            elseif char == " " then
                env.ascii_pending = false
                spacing.commit(engine, context.input .. " ")
                return 1
            elseif char then
                context:push_input(char)
                return 1
            elseif enter or RESET[repr] or repr == "Left" or repr == "Right" or repr == "Delete" then
                flush_ascii(env, enter)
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

    if context.input ~= "" and (enter or (repr == "space" and not context:has_menu())) then
        return raw_commit(engine, not enter)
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
