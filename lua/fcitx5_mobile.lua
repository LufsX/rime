-- fcitx5_mobile: 小企鹅手机端，数字直出 + 联想候选时空格不选词
local DIGITS = {}
for i = 0, 9 do
    DIGITS[tostring(i)] = tostring(i)
    DIGITS["KP_" .. i] = tostring(i)
end

local M = {}

local function is_prediction(ctx)
    if ctx.input == "" or ctx.input == nil then
        return true
    end
    local ok, cand = pcall(function() return ctx:get_selected_candidate() end)
    return ok and cand and cand.type and string.find(tostring(cand.type), "predict") ~= nil
end

function M.func(key, env)
    if key:release() then
        return 2
    end
    local repr = key:repr()
    local digit = DIGITS[repr]
    if digit then
        local ctx = env.engine.context
        env.engine:commit_text(digit)
        if ctx:is_composing() or ctx:has_menu() then
            ctx:clear()
        end
        return 1
    end
    if repr == "space" then
        local ctx = env.engine.context
        if ctx:has_menu() and is_prediction(ctx) then
            env.engine:commit_text(" ")
            ctx:clear()
            return 1
        end
    end
    return 2
end

return M
