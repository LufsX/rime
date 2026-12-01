-- Unicode 输入支持
-- -- @shewer
-- -- https://github.com/shewer/librime-lua-script/blob/main/lua/component/unicode.lua
local function is_valid_scalar(cp)
    return cp < 0xD800 or (cp > 0xDFFF and cp <= 0x10FFFF)
end

local function unicode_input(input, seg)
    if not seg:has_tag("unicode") then
        return
    end

    local digits = input:match("^U(%x+)$")
    if not digits then
        return
    end
    local significant = digits:gsub("^0+", "")
    local code = #significant <= 6 and (tonumber(significant, 16) or 0)
    if not code or code > 0x10FFFF then
        yield(Candidate("unicode", seg.start, seg._end, "undefined", "超出范围"))
        return
    end

    if is_valid_scalar(code) then
        local text = utf8.char(code)
        yield(Candidate("unicode", seg.start, seg._end, text, string.format("U%X", code)))
    else
        yield(Candidate("unicode", seg.start, seg._end, "", "UTF-16 代理区"))
    end

    if code < 0x10000 then
        for digit = 0, 15 do
            local extended_code = code * 16 + digit
            if is_valid_scalar(extended_code) then
                local extended_text = utf8.char(extended_code)
                yield(Candidate("unicode", seg.start, seg._end, extended_text, string.format("U%X~%X", code, digit)))
            end
        end
    end
end

return unicode_input
