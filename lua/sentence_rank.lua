local M = {}
local unpack = string.unpack
local char_count = 0xa001
local index = 19
local pair_map = index + 5 * char_count
local triple_map = pair_map + 2 * char_count
local tables = triple_map + 2 * char_count
local records = tables + 5 * 16384
local cache = setmetatable({}, {__mode = "v"})

-- 把 12 位查表范围内的附加位预先合并，低 5 位保存总码长。
local function lookup(data, index)
    local result = {}
    for code = 0, 4095 do
        local entry = unpack("<I4", data, tables + index * 16384 + code * 4)
        local width = entry & 31
        local extra = (entry >> 5) & 31
        local value = entry >> 10
        if width + extra <= 12 then
            value = value + ((code >> width) & ((1 << extra) - 1))
            result[code] = (value << 5) | (width + extra)
        else
            result[code] = -entry
        end
    end
    return result
end

local function expand(entry, bits)
    entry = -entry
    local width = entry & 31
    local extra = (entry >> 5) & 31
    local value = (entry >> 10) + ((bits >> width) & ((1 << extra) - 1))
    return (value << 5) | (width + extra)
end

local function reader(data, payload, pair_min, triple_min)
    local delta, points = lookup(data, 0), lookup(data, 1)
    local pair_delta, pair_points, lengths = lookup(data, 2), lookup(data, 3), lookup(data, 4)
    local function bits_at(pos)
        return unpack("<I8", data, payload + (pos >> 3)) >> (pos & 7)
    end

    local function pair(first, cp)
        local id = unpack("<I2", data, pair_map + cp * 2)
        local left, _, right = unpack("<I4bI4", data, index + first * 5)
        local limit = right
        while left < right do
            local mid = (left + right) // 2
            if unpack("<I2", data, records + mid * 6) < id then
                left = mid + 1
            else
                right = mid
            end
        end
        if left == limit then return false end
        local pos = unpack("<I4", data, records + left * 6 + 2)
        local current = -1
        for _ = 1, 8 do
            -- 一次读取同一二元记录的字差、分数和子表长度。
            local bits = bits_at(pos)
            local gap = pair_delta[bits & 4095]
            if gap < 0 then gap = expand(gap, bits) end
            current = current + 1 + (gap >> 5)
            if current > id then return false end
            bits = bits >> (gap & 31)
            local score = pair_points[bits & 4095]
            if score < 0 then score = expand(score, bits) end
            local used = (gap & 31) + (score & 31)
            -- 非字节对齐时至少有 57 位可读，长度字段最多占 26 位。
            if used > 31 then
                bits = bits_at(pos + used)
            else
                bits = bits >> (score & 31)
            end
            local length = lengths[bits & 4095]
            if length < 0 then length = expand(length, bits) end
            pos = pos + used + (length & 31)
            if current == id then return {(score >> 5) + pair_min, pos, length >> 5} end
            pos = pos + (length >> 6)
        end
        return false
    end

    local function triple(prefix, cp)
        local pos, len = prefix[2], prefix[3]
        local id = unpack("<I2", data, triple_map + cp * 2)
        local stop = pos + (len >> 1)
        if len & 1 == 1 then
            local count = bits_at(pos) & 255
            pos = pos + 8
            local start = pos + count * 32
            local left, right = 0, count
            local offset = 0
            while left < right do
                local mid = (left + right) // 2
                local block = bits_at(pos + mid * 32)
                if block & 65535 <= id then
                    offset = (block >> 16) & 65535
                    left = mid + 1
                else
                    stop = start + ((block >> 16) & 65535)
                    right = mid
                end
            end
            pos = start + offset
        end
        local current = -1
        for _ = 1, 16 do
            if pos >= stop then break end
            local bits = bits_at(pos)
            local gap = delta[bits & 4095]
            if gap < 0 then gap = expand(gap, bits) end
            current = current + 1 + (gap >> 5)
            if current > id then return 0 end
            bits = bits >> (gap & 31)
            local score = points[bits & 4095]
            if score < 0 then score = expand(score, bits) end
            if current == id then return (score >> 5) + triple_min end
            pos = pos + (gap & 31) + (score & 31)
        end
        return 0
    end

    -- 跨按键复用二元记录和最近一个后继。槽位冲突时按完整键校验。
    local keys, pairs = {}, {}
    return function(text)
        local previous, prefix, total = 1, nil, 0
        for _, cp in utf8.codes(text .. "\2") do
            if cp ~= 2 and (cp < 0x4e00 or cp >= 0xa000) then return end
            if prefix and prefix[3] > 0 then
                if prefix[4] ~= cp then
                    prefix[4], prefix[5] = cp, triple(prefix, cp)
                end
                total = total + prefix[5]
            end
            local key = (previous << 16) | cp
            local slot = ((previous * 251 + cp) & 1023) + 1
            if keys[slot] == key then
                prefix = pairs[slot]
            else
                prefix = pair(previous, cp)
                keys[slot], pairs[slot] = key, prefix
            end
            if prefix then total = total + prefix[1] end
            total = total + unpack("b", data, index + 4 + cp * 5)
            previous = cp
        end
        return total
    end
end

local function load_model()
    if not (io and io.open and unpack) then return end
    local file = io.open(rime_api.get_user_data_dir() .. "/lua/sentence_rank.bin", "rb")
    if not file then return end
    local data = file:read("*a")
    file:close()
    if not data or #data < index - 1 or data:sub(1, 8) ~= "LUFSRK02" then return end
    local count, size, pair_min, triple_min = unpack("<I4I4bb", data, 9)
    local payload = records + 6 * (count + 1)
    if size >= 3 and #data == payload - 1 + 4 * size then
        return reader(data, payload, pair_min, triple_min)
    end
end

function M.init(env)
    env.model = cache.model or load_model()
    cache.model = env.model
end

local function rank(model, candidate)
    if not candidate.to_sentence then
        return
    end
    local sentence = candidate:to_sentence()
    if not sentence then
        return
    end
    local context = model(candidate.text)
    if context then
        -- 上下文分以 1/20 为单位，保留引擎的词频、用户词和切词偏好。
        return 9 * sentence.weight + context
    end
end

function M.func(input, env)
    local best, best_score
    for candidate in input:iter() do
        if best and (candidate.type ~= "sentence" or candidate.start ~= best.start
            or candidate._end ~= best._end) then
            yield(best)
            best, best_score = nil, nil
        end
        if candidate.type ~= "sentence" then
            yield(candidate)
        elseif not best then
            best = candidate
        elseif env.model and #best.text >= 9 and #candidate.text == #best.text then
            -- 只对至少三个汉字的等长整句比较。给原首选保留 0.4 分的优势。
            if best_score == nil then
                best_score = false
                local first = rank(env.model, best)
                if first then
                    best_score = first + 8
                end
            end
            if best_score then
                local value = rank(env.model, candidate)
                if value and value > best_score then
                    best, best_score = candidate, value
                end
            end
        end
    end
    if best then
        yield(best)
    end
end

return M
