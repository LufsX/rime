local spacing = require("lib.spacing")
local RAW_TAGS = {"uppercase", "camel", "email", "html", "url", "url_plus"}

local function auto_space(input, env)
    local context = env.engine.context
    if not context:get_option("auto_space") then
        for candidate in input:iter() do
            yield(candidate)
        end
        return
    end

    local left, right = spacing.neighbors(context)
    local input_end = #context.input
    local previous_start, prefix
    for candidate in input:iter() do
        local start = candidate.start
        if start ~= previous_start then
            prefix = start == 0 and left or (left .. spacing.prefix(context, start))
            previous_start = start
        end
        local text = candidate.text
        local formatted = spacing.format(spacing.format_inside(text), prefix, candidate._end >= input_end and right or "")
        if formatted ~= text then
            yield(ShadowCandidate(candidate, candidate.type, formatted, candidate.comment))
        else
            yield(candidate)
        end
    end
end

local function translate_raw(input, segment, env)
    local context = env.engine.context
    if not context:get_option("auto_space") then
        return
    end
    for _, tag in ipairs(RAW_TAGS) do
        if segment:has_tag(tag) then
            local left, right = spacing.neighbors(context)
            if segment.start > 0 then
                left = left .. spacing.prefix(context, segment.start)
            end
            if segment._end < #context.input then
                right = ""
            end
            if spacing.needs_space(left, input) or spacing.needs_space(input, right) then
                yield(Candidate("raw", segment.start, segment._end, input, ""))
            end
            return
        end
    end
end

return {func = auto_space, raw = translate_raw}
