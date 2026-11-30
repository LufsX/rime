-- auto_space_processor: 中文与英文之间补空格（同一组合内与跨上屏）。

local STALE_SECONDS = 8

local RESET_KEYS = {
    Return = true,
    KP_Enter = true,
    BackSpace = true,
    Delete = true,
    Escape = true,
    Home = true,
    End = true,
    Page_Up = true,
    Page_Down = true,
    Tab = true,
}

-- 光标移动后在文字中间插入英文时，右侧也要补空格
local CURSOR_KEYS = {
    Left = true,
    Right = true,
    Up = true,
    Down = true,
    Home = true,
    End = true,
    Page_Up = true,
    Page_Down = true,
}

local function is_cjk(cp)
    return cp and (
        (cp >= 0x4E00 and cp <= 0x9FFF)
        or (cp >= 0x3400 and cp <= 0x4DBF)
        or (cp >= 0x20000 and cp <= 0x2A6DF)
    )
end

local function is_ascii_alnum(cp)
    return cp and (
        (cp >= 0x30 and cp <= 0x39)
        or (cp >= 0x41 and cp <= 0x5A)
        or (cp >= 0x61 and cp <= 0x7A)
    )
end

local function first_codepoint(s)
    if not s or s == "" then
        return nil
    end
    local ok, cp = pcall(utf8.codepoint, s, 1)
    return ok and cp or nil
end

local function last_codepoint(s)
    if not s or s == "" then
        return nil
    end
    local pos = utf8.offset(s, -1)
    if not pos then
        return nil
    end
    local ok, cp = pcall(utf8.codepoint, s, pos)
    return ok and cp or nil
end

local function needs_space(prev_text, next_text)
    local prev_cp = last_codepoint(prev_text)
    local curr_cp = first_codepoint(next_text)
    if not prev_cp or not curr_cp then
        return false
    end
    return (is_cjk(prev_cp) and is_ascii_alnum(curr_cp))
        or (is_ascii_alnum(prev_cp) and is_cjk(curr_cp))
end

local function recent_prev_text(context)
    if context:get_property("auto_space_cleared") == "1" then
        return nil
    end
    local ts = tonumber(context:get_property("auto_space_ts") or "0") or 0
    if ts <= 0 or (os.time() - ts) > STALE_SECONDS then
        return nil
    end
    local history = context.commit_history
    if history and not history:empty() then
        local last = history:back()
        if last and last.text and last.text ~= "" then
            return last.text
        end
    end
    local cached = context:get_property("auto_space_last")
    if cached and cached ~= "" then
        return cached
    end
    return nil
end

local M = {}

function M.init(env)
    local ctx = env.engine.context
    env.commit_conn = ctx.commit_notifier:connect(function(c)
        c:set_property("auto_space_ts", tostring(os.time()))
        c:set_property("auto_space_cleared", "0")
        c:set_property("auto_space_cursor_moved", "0")
        if c.text and c.text ~= "" then
            c:set_property("auto_space_last", c.text)
        end
    end)
end

function M.fini(env)
    if env.commit_conn then
        env.commit_conn:disconnect()
        env.commit_conn = nil
    end
end

function M.func(key, env)
    if key:release() then
        return 2 -- kNoop
    end

    local engine = env.engine
    local context = engine.context
    local repr = key:repr()

    -- 非输入态下按换行/删除等：清空前文衔接状态，避免行首误加空格
    if not context:is_composing() then
        if RESET_KEYS[repr] then
            context:set_property("auto_space_cleared", "1")
        end
        if CURSOR_KEYS[repr] then
            context:set_property("auto_space_cursor_moved", "1")
        end
        return 2 -- kNoop
    end

    if not context:get_option("auto_space") then
        return 2 -- kNoop
    end

    local is_enter = (repr == "Return" or repr == "KP_Enter")
    local is_raw_space = (repr == "space" and not context:has_menu())
    if not (is_enter or is_raw_space) then
        return 2 -- kNoop
    end

    local raw_input = context.input
    if not raw_input or raw_input == "" then
        return 2 -- kNoop
    end

    local comp = context.composition
    local confirmed = ""
    local tail = raw_input
    if comp and not comp:empty() and context.clear_non_confirmed_composition then
        local seg = comp:back()
        if seg and seg.start > 0 and seg.start < #raw_input then
            tail = raw_input:sub(seg.start + 1)
            context:clear_non_confirmed_composition()
            confirmed = context:get_commit_text()
        end
    end

    local out
    if confirmed ~= "" then
        local sep = needs_space(confirmed, tail) and " " or ""
        out = confirmed .. sep .. tail
    else
        local prev = recent_prev_text(context)
        if not (prev and needs_space(prev, raw_input)) then
            return 2
        end
        local moved = context:get_property("auto_space_cursor_moved") == "1"
        out = " " .. raw_input .. ((moved or is_enter) and " " or "")
    end

    engine:commit_text(out)
    context:clear()
    return 1 -- kAccepted
end

return M
