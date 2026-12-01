-- fcitx5_mobile: 小企鹅手机端，数字直出 + 联想候选时空格不选词
local spacing = require("auto_space_common")
local DIGITS = {}
for i = 0, 9 do
    DIGITS[tostring(i)] = tostring(i)
    DIGITS["KP_" .. i] = tostring(i)
end

local M = {}

local function is_prediction(ctx)
    if ctx.input == "" then
        return true
    end
    local candidate = ctx:get_selected_candidate()
    return candidate and candidate.type:find("predict", 1, true)
end

function M.func(key, env)
    if key:release() or key:ctrl() or key:alt() or key:super() then
        return 2
    end
    local repr = key:repr()
    local digit = DIGITS[repr]
    local engine = env.engine
    local context = engine.context
    if digit then
        if context:get_option("auto_space") then
            local left, right = spacing.neighbors(context)
            digit = spacing.format(digit, left, right)
        end
        spacing.commit(engine, digit)
        return 1
    end
    if repr == "space" and context:has_menu() and is_prediction(context) then
        spacing.commit(engine, " ")
        return 1
    end
    return 2
end

return M
