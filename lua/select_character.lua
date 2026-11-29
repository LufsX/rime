-- select_character: 以词定字
-- 详见: https://github.com/BlindingDark/rime-lua-select-character
-- 2025-04-25: 优化单字提取逻辑，处理无候选的情况
-- 2025-04-27: 修正无法直接输入对应键的符号
local function extract_character(s, is_first)
    if not s or s == "" then
        return nil
    end
    local len = utf8.len(s)
    if not len or len == 0 then
        return nil
    end
    if len == 1 then
        return s
    end
    if is_first then
        local second = utf8.offset(s, 2)
        return second and s:sub(1, second - 1) or s
    end
    local last = utf8.offset(s, -1)
    return last and s:sub(last) or s
end

local function select_character(key, env)
    local engine = env.engine
    local context = engine.context
    local config = engine.schema.config

    -- 检查是否处于输入状态
    if key:release() or (not context:is_composing() and not context:has_menu()) then
        return 2 -- kNoop
    end

    -- 获取按键
    local first_key = config:get_string('key_binder/select_first_character')
    local last_key = config:get_string('key_binder/select_last_character')
    local key_repr = key:repr()

    -- 检查按键并给予 is_first 标记
    local is_first = (first_key and first_key ~= "" and key_repr == first_key)
    local is_last = (last_key and last_key ~= "" and key_repr == last_key)
    if not (is_first or is_last) then
        return 2 -- kNoop
    end

    local candidate = context:get_selected_candidate()
    -- 如果没有已选的词，直接上屏当前输入
    if not candidate then
        engine:commit_text(context:get_commit_text())
        context:clear()
        return 1 -- kAccepted
    end

    -- 提取首字或尾字，并安全保留多段输入中已确认的前半句
    local text = candidate.text
    local selected_char = extract_character(text, is_first)
    if not selected_char then
        return 2 -- kNoop
    end

    local commit_text = context:get_commit_text()
    local prefix = ""
    if #commit_text >= #text and commit_text:sub(-#text) == text then
        prefix = commit_text:sub(1, #commit_text - #text)
    elseif context.clear_non_confirmed_composition then
        context:clear_non_confirmed_composition()
        prefix = context:get_commit_text()
    end

    engine:commit_text(prefix .. selected_char)
    context:clear()
    return 1 -- kAccepted
end

return select_character
