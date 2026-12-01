local FORMATS = {
    date = {"%Y-%m-%d", "%Y年%m月%d日", "%Y/%m/%d", "%Y%m%d", "%d%b%y"},
    time = {"%H:%M:%S", "%H:%M", "%H时%M分%S秒", "%H%M%S"},
    datetime = {"%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y%m%d%H%M"},
    month = {"%B", "%b"},
}
local WEEKDAYS = {"日", "一", "二", "三", "四", "五", "六"}

local function iso_datetime(now, format)
    local ok, offset = pcall(os.date, "%z", now)
    if ok and offset then
        local sign, hours, minutes = offset:match("^([+-])(%d%d):?(%d%d)$")
        if sign and tonumber(hours) <= 23 and tonumber(minutes) < 60 then
            return os.date(format, now) .. sign .. hours .. ":" .. minutes
        end
    end
    return os.date("!" .. format, now + 8 * 3600) .. "+08:00"
end

local function date_translator(input, segment)
    local formats = FORMATS[input]
    if not formats and input ~= "timestamp" and input ~= "week" then
        return
    end

    local now = os.time()
    if formats then
        for index, format in ipairs(formats) do
            local text
            if input == "datetime" and index == 2 then
                text = iso_datetime(now, format)
            else
                text = os.date(format, now)
                if input == "date" and index == 5 then
                    text = text:upper()
                end
            end
            yield(Candidate(input, segment.start, segment._end, text, ""))
        end
    elseif input == "timestamp" then
        yield(Candidate("time", segment.start, segment._end, tostring(now), ""))
    else
        local day = WEEKDAYS[os.date("*t", now).wday]
        yield(Candidate("week", segment.start, segment._end, "周" .. day, ""))
        yield(Candidate("week", segment.start, segment._end, "星期" .. day, ""))
        yield(Candidate("week", segment.start, segment._end, os.date("%A", now), ""))
        yield(Candidate("week", segment.start, segment._end, os.date("%a", now), ""))
        yield(Candidate("week", segment.start, segment._end, os.date("%W", now), "周数"))
    end
end

return date_translator
