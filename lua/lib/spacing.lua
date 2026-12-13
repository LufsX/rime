local is_han = require("lib.han")
local M = {}

local STATE_KEY = "auto_space_state"
local HISTORY_LENGTH = 128
local STALE_MS = 8000
local states = {}
local next_id = 0

local function now_ms()
    return rime_api and rime_api.get_time_ms and rime_api.get_time_ms() or nil
end

function M.is_alnum(cp)
    return cp and (
        (cp >= 0x30 and cp <= 0x39)
        or (cp >= 0x41 and cp <= 0x5A)
        or (cp >= 0x61 and cp <= 0x7A)
    )
end

local function codepoint(text, index)
    if not index or index > #text then
        return nil
    end
    local ok, cp = pcall(utf8.codepoint, text, index)
    return ok and cp or nil
end

local function ends_with_latin_unit(text)
    local before = codepoint(text, utf8.offset(text, -1))
    if M.is_alnum(before) then
        return true
    end
    -- 支持紧贴英文/数字后的常见技术或单位后缀（如 C++、C#、A+、50%）与 HTML 标签（如 <div>、</div>）
    return text:match("[A-Za-z0-9][%%+#]+$") ~= nil
        or text:match("</?[A-Za-z][A-Za-z0-9%-]*>$") ~= nil
end

local function starts_with_latin_unit(text)
    local after = codepoint(text, 1)
    if M.is_alnum(after) then
        return true
    end
    return text:match("^</?[A-Za-z][A-Za-z0-9%-]*>") ~= nil
end

function M.needs_space(left, right)
    if left == "" or right == "" then
        return false
    end
    local before = codepoint(left, utf8.offset(left, -1))
    local after = codepoint(right, 1)
    return (is_han(before) and starts_with_latin_unit(right))
        or (ends_with_latin_unit(left) and is_han(after))
end

function M.format(text, left, right)
    if M.needs_space(left, text) then
        text = " " .. text
    end
    -- 中文可以连续分词上屏，右侧英文前的分隔等光标离开时再补。
    if ends_with_latin_unit(text) and M.needs_space(text, right) then
        text = text .. " "
    end
    return text
end

function M.format_inside(text)
    if not text:find("[A-Za-z0-9]") or not text:find("[\128-\255]") then
        return text
    end
    local parts = {}
    local pos = 1
    while pos <= #text do
        local t_first, t_last = text:find("</?[A-Za-z][A-Za-z0-9%-]*>", pos)
        local w_first, w_last = text:find("[A-Za-z0-9][A-Za-z0-9%.%+_%-#%%]*", pos)
        if not t_first and not w_first then
            break
        end
        if t_first and (not w_first or t_first <= w_first) then
            local token = text:sub(t_first, t_last)
            local before = text:sub(pos, t_first - 1)
            parts[#parts + 1] = before
            if M.needs_space(before, token) then
                parts[#parts + 1] = " "
            end
            parts[#parts + 1] = token
            if is_han(codepoint(text, t_last + 1)) then
                parts[#parts + 1] = " "
            end
            pos = t_last + 1
        else
            local token = text:sub(w_first, w_last)
            local core = token:gsub("[%.%+_%-#%%]+$", "")
            local has_suffix = token:match("[A-Za-z0-9][%%+#]+$") ~= nil
            local before = text:sub(pos, w_first - 1)
            parts[#parts + 1] = before
            if #core >= 2 or core:match("^%d$") or has_suffix then
                if M.needs_space(before, core) then
                    parts[#parts + 1] = " "
                end
                parts[#parts + 1] = token
                if (core == token or has_suffix) and is_han(codepoint(text, w_last + 1)) then
                    parts[#parts + 1] = " "
                end
            else
                parts[#parts + 1] = token
            end
            pos = w_last + 1
        end
    end
    if pos == 1 then
        return text
    end
    parts[#parts + 1] = text:sub(pos)
    return table.concat(parts)
end

function M.attach(context)
    next_id = next_id + 1
    local id = tostring(next_id)
    states[id] = {left = "", right = "", updated_at = now_ms(), committing = false}
    context:set_property(STATE_KEY, id)
    return id
end

function M.detach(id)
    states[id] = nil
end

local function state_for(context)
    return states[context:get_property(STATE_KEY)]
end

function M.is_committing(context)
    local state = state_for(context)
    return state ~= nil and state.committing == true
end

function M.expire_if_stale(context)
    local state = state_for(context)
    if not state or (state.left == "" and state.right == "" and not state.repeat_space and not state.pending_separator) then
        return false
    end
    local now = now_ms()
    if now and state.updated_at and now - state.updated_at > STALE_MS then
        state.left = ""
        state.right = ""
        state.repeat_space = false
        state.pending_separator = false
        state.updated_at = now
        return true
    end
    return false
end

function M.neighbors(context)
    local state = state_for(context)
    if state then
        if not context:is_composing() then
            M.expire_if_stale(context)
        end
        return state.left, state.right
    end
    return "", ""
end

function M.set_neighbors(context, left, right)
    local state = state_for(context)
    if state then
        state.left = left:sub(utf8.offset(left, -HISTORY_LENGTH) or 1)
        local end_pos = utf8.offset(right, HISTORY_LENGTH + 1)
        state.right = end_pos and right:sub(1, end_pos - 1) or right
        state.repeat_space = false
        state.pending_separator = false
        state.updated_at = now_ms()
    end
end

function M.record(context, text)
    local state = state_for(context)
    if state then
        if not context:is_composing() then
            M.expire_if_stale(context)
        end
        local left = state.left .. text
        state.pending_separator = M.needs_space(left, state.right)
        state.repeat_space = false
        if text:sub(-1) == " " then
            local before = left:sub(1, -2)
            state.repeat_space = ends_with_latin_unit(before) or M.needs_space(before, state.right)
        end
        state.left = left:sub(utf8.offset(left, -HISTORY_LENGTH) or 1)
        state.updated_at = now_ms()
    end
end

function M.finish_separator(engine)
    local context = engine.context
    M.expire_if_stale(context)
    local state = state_for(context)
    if state and state.pending_separator then
        M.commit(engine, " ")
    end
end

function M.take_repeat_space(context)
    M.expire_if_stale(context)
    local state = state_for(context)
    if state and state.repeat_space then
        state.repeat_space = false
        return true
    end
    return false
end

function M.clear(context)
    local state = state_for(context)
    if state then
        state.committing = true
    end
    if context:is_composing() then
        context:clear()
    end
    if state then
        state.committing = false
    end
end

function M.commit(engine, text)
    local context = engine.context
    local state = state_for(context)
    if state then
        state.committing = true
    end
    engine:commit_text(text)
    if context:get_option("auto_space") then
        M.record(context, text)
    end
    if context:is_composing() then
        context:clear()
    end
    if state then
        state.committing = false
    end
end

function M.prefix(context, limit, confirmed_only)
    local parts, last_end = {}, 0
    for _, segment in ipairs(context.composition:toSegmentation():get_segments()) do
        if segment._end > limit or (confirmed_only and segment.status ~= "kSelected" and segment.status ~= "kConfirmed") then
            break
        end
        local candidate = segment:get_selected_candidate()
        if candidate then
            parts[#parts + 1] = candidate.text
            last_end = candidate._end
        else
            if not segment:has_tag("phony") then
                parts[#parts + 1] = context.input:sub(segment.start + 1, segment._end)
            end
            last_end = segment._end
        end
    end
    return table.concat(parts), last_end
end

return M
