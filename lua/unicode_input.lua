-- Unicode 输入支持
-- -- @shewer
-- -- https://github.com/shewer/librime-lua-script/blob/main/lua/component/unicode.lua
local MAX_UNICODE = 0x10FFFF -- Unicode 最大编码
local SURROGATE_MIN = 0xD800
local SURROGATE_MAX = 0xDFFF
local TRIGGER_PREFIX = "U" -- 触发前缀

local function is_valid_scalar(cp)
    return cp >= 0 and cp <= MAX_UNICODE and not (cp >= SURROGATE_MIN and cp <= SURROGATE_MAX)
end

local function unicode_input(input, seg, env)
    -- 快速检查有效性
    if not seg:has_tag("unicode") or input == '' then
        return
    end

    -- 匹配 Unicode 编码（兼容大小写十六进制）
    local ucodestr = input:match("^" .. TRIGGER_PREFIX .. "(%x+)$")
    if not ucodestr then
        return
    end

    -- 转换为数值并检查范围
    local code = tonumber(ucodestr, 16)
    if not code then
        return
    end

    if code > MAX_UNICODE then
        yield(Candidate("unicode", seg.start, seg._end, "undefined", "超出范围"))
        return
    end

    -- 生成主候选项（跳过 UTF-16 代理区）
    if is_valid_scalar(code) then
        local text = utf8.char(code)
        yield(Candidate("unicode", seg.start, seg._end, text, string.format("U%X", code)))
    else
        yield(Candidate("unicode", seg.start, seg._end, "", "UTF-16 代理区"))
    end

    -- 对于较小的编码，生成附加候选项
    if code < 0x10000 then
        for i = 0, 15 do
            local extended_code = code * 16 + i
            if is_valid_scalar(extended_code) then
                local extended_text = utf8.char(extended_code)
                yield(Candidate("unicode", seg.start, seg._end, extended_text, string.format("U%X~%X", code, i)))
            end
        end
    end
end

return unicode_input
