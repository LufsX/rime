-- select_character: 以词定字
-- 详见: https://github.com/BlindingDark/rime-lua-select-character
local spacing = require("auto_space_common")

local function extract_character(s, is_first)
    local len = utf8.len(s)
    if not len or len == 0 then
        return nil
    end
    if is_first then
        return s:sub(1, utf8.offset(s, 2) - 1)
    end
    return s:sub(utf8.offset(s, -1))
end

local function select_character(key, env)
    if key:release() then
        return 2
    end
    local engine = env.engine
    local context = engine.context
    local config = engine.schema.config
    local key_repr = key:repr()
    local is_first = key_repr == config:get_string("key_binder/select_first_character")
    if not is_first and key_repr ~= config:get_string("key_binder/select_last_character") then
        return 2
    end
    if not context:is_composing() then
        return 2
    end

    local candidate = context:get_selected_candidate()
    local auto_space = context:get_option("auto_space")
    local left, right = spacing.neighbors(context)
    if not candidate then
        local text = context:get_commit_text()
        spacing.commit(engine, auto_space and spacing.format(text, left, right) or text)
        return 1
    end

    local text = candidate.text
    local visible = auto_space and text:match("^ *(.-) *$") or text
    local selected_char = extract_character(visible ~= "" and visible or text, is_first)
    if not selected_char then
        return 2
    end

    local commit_text = context:get_commit_text()
    local prefix
    if commit_text:sub(-#text) == text then
        prefix = commit_text:sub(1, #commit_text - #text)
    else
        prefix = spacing.prefix(context, candidate.start, true)
    end

    if auto_space then
        selected_char = spacing.format(selected_char, prefix ~= "" and prefix or left, right)
    end
    spacing.commit(engine, prefix .. selected_char)
    return 1
end

return select_character
