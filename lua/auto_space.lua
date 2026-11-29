-- auto_space: 中英混输自动补空格（可通过方案菜单开关切换，状态持久化保存）
-- 1. 跨上屏边界：当上一条已上屏文本（8 秒内且未换行/移光标）与当前候选分别以汉字和 ASCII 字母/数字衔接时，
--    自动在当前候选前补一个空格；搭配 lua/auto_space_processor.lua 同时覆盖不在词库中的英文直接回车上屏。
-- 2. 候选内部：当单条候选内出现汉字与 ≥2 位 ASCII 字母/数字词紧邻时（避开 U盘/T恤/B站 等单字母缩略词），
--    自动补空格。

local STALE_SECONDS = 8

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

local function space_intra_candidate(text)
    -- 仅在包含 ASCII 字母/数字且包含多字节字符时处理，避免扫描纯中文候选
    if not text:find("[%w]") or not text:find("[\128-\255]") then
        return text
    end
    local cps = {}
    local ok = pcall(function()
        for _, cp in utf8.codes(text) do
            cps[#cps + 1] = cp
        end
    end)
    if not ok or #cps < 3 then
        return text
    end

    local out = {}
    local n = #cps
    local i = 1
    while i <= n do
        if is_ascii_alnum(cps[i]) then
            local j = i
            while j < n and (is_ascii_alnum(cps[j + 1]) or cps[j + 1] == 0x2D or cps[j + 1] == 0x2E or cps[j + 1] == 0x2B or cps[j + 1] == 0x5F) do
                j = j + 1
            end
            while j > i and not is_ascii_alnum(cps[j]) do
                j = j - 1
            end
            local token_len = j - i + 1
            if token_len >= 2 and i > 1 and is_cjk(cps[i - 1]) then
                out[#out + 1] = " "
            end
            for k = i, j do
                out[#out + 1] = utf8.char(cps[k])
            end
            if token_len >= 2 and j < n and is_cjk(cps[j + 1]) then
                out[#out + 1] = " "
            end
            i = j + 1
        else
            out[#out + 1] = utf8.char(cps[i])
            i = i + 1
        end
    end
    return table.concat(out)
end

local function needs_leading_space(prev_text, cand_text)
    local prev_cp = last_codepoint(prev_text)
    local curr_cp = first_codepoint(cand_text)
    if not prev_cp or not curr_cp then
        return false
    end
    return (is_cjk(prev_cp) and is_ascii_alnum(curr_cp))
        or (is_ascii_alnum(prev_cp) and is_cjk(curr_cp))
end

local M = {}

function M.init(env)
    env.commit_conn = env.engine.context.commit_notifier:connect(function(c)
        c:set_property("auto_space_ts", tostring(os.time()))
        c:set_property("auto_space_cleared", "0")
    end)
end

function M.fini(env)
    if env.commit_conn then
        env.commit_conn:disconnect()
        env.commit_conn = nil
    end
end

function M.func(input, env)
    local context = env.engine.context
    if not context:get_option("auto_space") then
        for cand in input:iter() do
            yield(cand)
        end
        return
    end

    local prev_text = nil
    if context:get_property("auto_space_cleared") ~= "1" then
        local last_t = tonumber(context:get_property("auto_space_ts") or "0") or 0
        if last_t > 0 and (os.time() - last_t) <= STALE_SECONDS then
            local history = context.commit_history
            if history and not history:empty() then
                local last = history:back()
                if last and last.text then
                    prev_text = last.text
                end
            end
        end
    end

    for cand in input:iter() do
        local text = cand.text
        local updated = space_intra_candidate(text)
        if prev_text and needs_leading_space(prev_text, updated) then
            updated = " " .. updated
        end
        if updated ~= text then
            local new_cand = Candidate(cand.type, cand.start, cand._end, updated, cand.comment)
            new_cand.preedit = cand.preedit
            new_cand.quality = cand.quality
            yield(new_cand)
        else
            yield(cand)
        end
    end
end

return M
