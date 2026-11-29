-- date_translator: 时间/日期快捷输入
local function tz_offset()
    local z = os.date("%z")
    if z and #z == 5 then
        return z:sub(1, 3) .. ":" .. z:sub(4, 5)
    end
    return "+00:00"
end

local function date_translator(input, seg)
    if (input == "date") then
        --- Candidate(type, start, end, text, comment)
        yield(Candidate("date", seg.start, seg._end, os.date("%Y-%m-%d"), ""))
        yield(Candidate("date", seg.start, seg._end, os.date("%Y年%m月%d日"), ""))
        yield(Candidate("date", seg.start, seg._end, os.date("%Y/%m/%d"), ""))
        yield(Candidate("date", seg.start, seg._end, os.date("%Y%m%d"), ""))
        yield(Candidate("date", seg.start, seg._end, string.upper(os.date("%d%b%y")), ""))
    elseif (input == "time") then
        --- Candidate(type, start, end, text, comment)
        yield(Candidate("time", seg.start, seg._end, os.date("%H:%M:%S"), ""))
        yield(Candidate("time", seg.start, seg._end, os.date("%H:%M"), ""))
        yield(Candidate("time", seg.start, seg._end, os.date("%H时%M分%S秒"), ""))
        yield(Candidate("time", seg.start, seg._end, os.date("%H%M%S"), ""))
    elseif (input == "timestamp") then
        --- Candidate(type, start, end, text, comment)
        yield(Candidate("time", seg.start, seg._end, string.format("%d", os.time()), ""))
    elseif (input == "datetime") then
        --- Candidate(type, start, end, text, comment)
        yield(Candidate("datetime", seg.start, seg._end, os.date("%Y-%m-%d %H:%M:%S"), ""))
        yield(Candidate("datetime", seg.start, seg._end, os.date("%Y-%m-%dT%H:%M:%S") .. tz_offset(), ""))
        yield(Candidate("datetime", seg.start, seg._end, os.date("%Y-%m-%d %H:%M"), ""))
        yield(Candidate("datetime", seg.start, seg._end, os.date("%Y%m%d%H%M"), ""))
    elseif (input == "week") then
        -- 输入星期
        -- @JiandanDream
        -- https://github.com/KyleBing/rime-wubi86-jidian/issues/54
        local weekTab = {'日', '一', '二', '三', '四', '五', '六'}
        local idx = tonumber(os.date("%w")) + 1
        yield(Candidate("week", seg.start, seg._end, "周" .. weekTab[idx], ""))
        yield(Candidate("week", seg.start, seg._end, "星期" .. weekTab[idx], ""))
        yield(Candidate("week", seg.start, seg._end, os.date("%A"), ""))
        yield(Candidate("week", seg.start, seg._end, os.date("%a"), ""))
        yield(Candidate("week", seg.start, seg._end, os.date("%W"), "周数"))
    elseif (input == "month") then
        -- 输入月份英文
        yield(Candidate("month", seg.start, seg._end, os.date("%B"), ""))
        yield(Candidate("month", seg.start, seg._end, os.date("%b"), ""))
    end
end

return date_translator
