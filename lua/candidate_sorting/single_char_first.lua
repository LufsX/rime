--- 过滤器：单字在先
local function single_char_first(input)
    local phrases = {}
    for candidate in input:iter() do
        if utf8.len(candidate.text) == 1 then
            yield(candidate)
        else
            phrases[#phrases + 1] = candidate
        end
    end
    for _, candidate in ipairs(phrases) do
        yield(candidate)
    end
end

return single_char_first
