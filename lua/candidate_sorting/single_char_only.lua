--- 过滤器：只显示单字
local function single_char_only(input)
    for candidate in input:iter() do
        if utf8.len(candidate.text) == 1 then
            yield(candidate)
        end
    end
end

return single_char_only
