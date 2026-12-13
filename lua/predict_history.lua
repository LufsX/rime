local is_han = require("lib.han")
local M = {}

local function han_text(text)
    local has_han = false
    for _, cp in utf8.codes(text) do
        if is_han(cp) then
            has_han = true
        elseif cp ~= 0x20 then
            return false
        end
    end
    return has_han
end

local function original_query(composition, candidate)
    local genuine = candidate:get_genuine()
    local text = genuine.text
    for index = composition.size - 2, 0, -1 do
        local segment = composition:get_at(index)
        if segment.status == "kConfirmed" then
            break
        end
        local previous = segment:get_selected_candidate()
        if not previous or not han_text(previous.text) then
            break
        end
        local original = previous:get_genuine()
        if original.type ~= genuine.type then
            break
        end
        text = original.text .. text
    end
    return text
end

local function capture(ctx)
    local record = ctx.commit_history:back()
    if not record or record.type == "raw" or record.type == "punct" then
        return
    end
    local composition = ctx.composition:toSegmentation()
    local segment = composition:back()
    if not segment then
        return
    end
    local text, kind = record.text, record.type
    if segment:has_tag("prediction") then
        -- OpenCC wraps converted candidates as "simplified". Keep the native iteration limit.
        kind = "prediction"
    elseif ctx:get_option("traditionalization") or ctx:get_option("auto_space") then
        local candidate = segment:get_selected_candidate()
        if candidate and han_text(candidate.text) then
            text = original_query(composition, candidate)
        end
    end
    if text ~= record.text or kind ~= record.type then
        return {display = record.text, display_type = record.type, query = text, query_type = kind}
    end
end

function M.init(env)
    local ctx = env.engine.context
    env.commit_conn = ctx.commit_notifier:connect(function(context)
        env.latest = capture(context)
    end)
    -- The grouped callback runs before librime-predict. The ungrouped callback
    -- runs after it because this processor is listed after predictor.
    env.before_conn = ctx.update_notifier:connect(function(context)
        local latest = env.latest
        if not latest or env.swapped or not context:get_option("prediction")
            or context:is_composing() then
            return
        end
        local record = context.commit_history:back()
        if record and record.text == latest.display and record.type == latest.display_type then
            record.text, record.type = latest.query, latest.query_type
            env.swapped = latest
        end
    end, -1)
    env.after_conn = ctx.update_notifier:connect(function(context)
        local swapped = env.swapped
        if swapped then
            local record = context.commit_history:back()
            if record and record.text == swapped.query and record.type == swapped.query_type then
                record.text, record.type = swapped.display, swapped.display_type
            end
            env.swapped = nil
        end
    end)
end

function M.func()
    return 2
end

function M.fini(env)
    env.after_conn:disconnect()
    env.before_conn:disconnect()
    env.commit_conn:disconnect()
end

return M
