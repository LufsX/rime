--- 过滤器：最长词组和单字在先
local function long_phrase_first(input)
    local phrases, characters = {}, {}
    local longest = 1
    for candidate in input:iter() do
        local length = utf8.len(candidate.text) or 0
        if length == 1 then
            characters[#characters + 1] = candidate
        else
            phrases[#phrases + 1] = {candidate = candidate, length = length}
            longest = math.max(longest, length)
        end
    end
    for _, phrase in ipairs(phrases) do
        if phrase.length == longest then
            yield(phrase.candidate)
        end
    end
    for _, candidate in ipairs(characters) do
        yield(candidate)
    end
    for _, phrase in ipairs(phrases) do
        if phrase.length ~= longest then
            yield(phrase.candidate)
        end
    end
end

return long_phrase_first
