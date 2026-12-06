-- Sentient Morrowind IPC & Communication Layer for OpenMW 0.51+
local vfs     = require('openmw.vfs')
local timeAux = require('openmw_aux.time')

local RESPONSE_VFS    = "scripts/sentient_morrowind/ai_response.json"
local ACTOR_NAMES_VFS = "scripts/sentient_morrowind/actor_names.json"
local VOICE_STATUS_VFS = "scripts/sentient_morrowind/voice_status.json"

local ipc = {}

function ipc.escapeJSON(str)
    if not str then return "" end
    return str:gsub('\\', '\\\\'):gsub('"', '\\"'):gsub('\n', ' '):gsub('\r', '')
end

function ipc.toJSON(val)
    local t = type(val)
    if t == "nil" then
        return "null"
    elseif t == "boolean" then
        return tostring(val)
    elseif t == "number" then
        return tostring(val)
    elseif t == "string" then
        return '"' .. ipc.escapeJSON(val) .. '"'
    elseif t == "table" then
        local isArray = true
        local n = #val
        for k in pairs(val) do
            if type(k) ~= "number" or k < 1 or k > n or math.floor(k) ~= k then
                isArray = false
                break
            end
        end
        if isArray then
            local parts = {}
            for i = 1, n do
                table.insert(parts, ipc.toJSON(val[i]))
            end
            return "[" .. table.concat(parts, ",") .. "]"
        else
            local parts = {}
            for k, v in pairs(val) do
                if type(k) == "string" then
                    table.insert(parts, '"' .. ipc.escapeJSON(k) .. '":' .. ipc.toJSON(v))
                end
            end
            return "{" .. table.concat(parts, ",") .. "}"
        end
    end
    return "null"
end

-- Compact pure Lua 5.1 JSON decoder for IPC responses (streaming chunks, lines, items).
function ipc.decodeJSON(str)
    if type(str) ~= "string" or str == "" then return nil end
    local pos = 1
    local len = #str

    local function skipWS()
        while pos <= len do
            local b = str:byte(pos)
            if b == 32 or b == 9 or b == 10 or b == 13 then
                pos = pos + 1
            else
                break
            end
        end
    end

    local parseValue

    local function utf8FromCode(code)
        if code < 0x80 then
            return string.char(code)
        elseif code < 0x800 then
            return string.char(0xC0 + math.floor(code / 64), 0x80 + (code % 64))
        elseif code < 0x10000 then
            return string.char(
                0xE0 + math.floor(code / 4096),
                0x80 + (math.floor(code / 64) % 64),
                0x80 + (code % 64)
            )
        end
        return ""
    end

    local function parseString()
        pos = pos + 1
        local out = {}
        while pos <= len do
            local ch = str:sub(pos, pos)
            if ch == '"' then
                pos = pos + 1
                return table.concat(out)
            elseif ch == '\\' then
                local esc = str:sub(pos + 1, pos + 1)
                if esc == '"' or esc == '\\' or esc == '/' then
                    table.insert(out, esc); pos = pos + 2
                elseif esc == 'n' then
                    table.insert(out, '\n'); pos = pos + 2
                elseif esc == 'r' then
                    table.insert(out, '\r'); pos = pos + 2
                elseif esc == 't' then
                    table.insert(out, '\t'); pos = pos + 2
                elseif esc == 'b' then
                    table.insert(out, '\b'); pos = pos + 2
                elseif esc == 'f' then
                    table.insert(out, '\f'); pos = pos + 2
                elseif esc == 'u' then
                    local hex = str:sub(pos + 2, pos + 5)
                    local code = tonumber(hex, 16)
                    if code then
                        table.insert(out, utf8FromCode(code))
                        pos = pos + 6
                    else
                        table.insert(out, '\\u'); pos = pos + 2
                    end
                else
                    table.insert(out, esc); pos = pos + 2
                end
            else
                table.insert(out, ch)
                pos = pos + 1
            end
        end
        return nil
    end

    local function parseNumber()
        local s = pos
        local numStr = str:match("^-?%d+%.?%d*[eE]?[+-]?%d*", pos)
        if not numStr or numStr == "" or numStr == "-" then return nil end
        pos = s + #numStr
        return tonumber(numStr)
    end

    local function parseArray()
        pos = pos + 1
        local arr = {}
        skipWS()
        if str:sub(pos, pos) == ']' then
            pos = pos + 1
            return arr
        end
        while pos <= len do
            local val, ok = parseValue()
            if not ok then return nil end
            if val ~= nil then
                table.insert(arr, val)
            end
            skipWS()
            local sep = str:sub(pos, pos)
            if sep == ']' then
                pos = pos + 1
                return arr
            elseif sep == ',' then
                pos = pos + 1
            else
                return nil
            end
        end
        return nil
    end

    local function parseObject()
        pos = pos + 1
        local obj = {}
        skipWS()
        if str:sub(pos, pos) == '}' then
            pos = pos + 1
            return obj
        end
        while pos <= len do
            skipWS()
            if str:sub(pos, pos) ~= '"' then return nil end
            local key = parseString()
            if key == nil then return nil end
            skipWS()
            if str:sub(pos, pos) ~= ':' then return nil end
            pos = pos + 1
            local val, ok = parseValue()
            if not ok then return nil end
            obj[key] = val
            skipWS()
            local sep = str:sub(pos, pos)
            if sep == '}' then
                pos = pos + 1
                return obj
            elseif sep == ',' then
                pos = pos + 1
            else
                return nil
            end
        end
        return nil
    end

    parseValue = function()
        skipWS()
        if pos > len then return nil, false end
        local ch = str:sub(pos, pos)
        if ch == '"' then
            local s = parseString()
            return s, (s ~= nil)
        elseif ch == '{' then
            local o = parseObject()
            return o, (o ~= nil)
        elseif ch == '[' then
            local a = parseArray()
            return a, (a ~= nil)
        elseif str:sub(pos, pos + 3) == "true" then
            pos = pos + 4
            return true, true
        elseif str:sub(pos, pos + 4) == "false" then
            pos = pos + 5
            return false, true
        elseif str:sub(pos, pos + 3) == "null" then
            pos = pos + 4
            return nil, true
        else
            local n = parseNumber()
            return n, (n ~= nil)
        end
    end

    local ok, result, valid = pcall(parseValue)
    if ok and valid then return result end
    return nil
end

function ipc.extractReply(json)
    if not json then return nil end
    local decoded = ipc.decodeJSON(json)
    if decoded and type(decoded) == "table" then
        return decoded.reply or decoded.description or decoded.text
    end
    local s, e = json:find('"reply"%s*:%s*"')
    if not s then s, e = json:find('"description"%s*:%s*"') end
    if not s then s, e = json:find('"text"%s*:%s*"') end
    if not s then return nil end
    local vStart = e + 1
    local vEnd   = vStart
    local len    = #json
    while vEnd <= len do
        local ch = json:sub(vEnd, vEnd)
        if ch == "\\" then vEnd = vEnd + 2
        elseif ch == '"' then break
        else vEnd = vEnd + 1 end
    end
    if vEnd > len then return nil end
    return json:sub(vStart, vEnd - 1)
               :gsub("\\\\","\\"):gsub('\\"','"'):gsub("\\n","\n"):gsub("\\r","")
end

function ipc.extractItems(json, key)
    if not json or not key then return nil end
    local decoded = ipc.decodeJSON(json)
    if decoded and type(decoded) == "table" and type(decoded[key]) == "table" and #decoded[key] > 0 then
        return decoded[key]
    end
    return nil
end

function ipc.extractOfferedItems(json)
    return ipc.extractItems(json, "offered_items")
end

function ipc.extractRequestedItems(json)
    return ipc.extractItems(json, "requested_items")
end

function ipc.extractAudioFile(json)
    local decoded = ipc.decodeJSON(json)
    return decoded and decoded.audio_file or nil
end

function ipc.extractPlayerAudioFile(json)
    local decoded = ipc.decodeJSON(json)
    return decoded and decoded.player_audio_file or nil
end

function ipc.extractPlayerAudioDuration(json)
    local decoded = ipc.decodeJSON(json)
    return decoded and tonumber(decoded.player_audio_duration) or nil
end

function ipc.extractAudioDuration(json)
    local decoded = ipc.decodeJSON(json)
    return decoded and tonumber(decoded.audio_duration) or nil
end

function ipc.extractTranscript(json)
    local decoded = ipc.decodeJSON(json)
    return decoded and decoded.transcript or nil
end

function ipc.extractPlayerText(json)
    local decoded = ipc.decodeJSON(json)
    return decoded and decoded.player_text or nil
end

function ipc.extractDisplayName(json)
    local decoded = ipc.decodeJSON(json)
    return decoded and decoded.display_name or nil
end

function ipc.readResponseFile()
    local ok, data = pcall(function()
        local f = vfs.open(RESPONSE_VFS)
        if not f then return nil end
        local c = f:read("*all")
        f:close()
        return c
    end)
    if ok and data and #data > 5 then return data end
    return nil
end

function ipc.readActorNamesFile()
    local ok, data = pcall(function()
        local f = vfs.open(ACTOR_NAMES_VFS)
        if not f then return nil end
        local c = f:read("*all")
        f:close()
        return c
    end)
    if ok and data and #data > 1 then return data end
    return nil
end

-- What the NPC voices are doing (loading / ready), written by the daemon; see main.py _publish_voice_status.
function ipc.readVoiceStatusFile()
    local ok, data = pcall(function()
        local f = vfs.open(VOICE_STATUS_VFS)
        if not f then return nil end
        local c = f:read("*all")
        f:close()
        return c
    end)
    if ok and data and #data > 1 then return data end
    return nil
end

function ipc.emit(payload, reqId)
    local rId = tostring(reqId or "")
    if #payload <= 900 then
        print("[SENTIENT_IPC_REQ] " .. payload)
    else
        local chunkSize = 750
        local totalChunks = math.ceil(#payload / chunkSize)
        for i = 1, totalChunks do
            local startIdx = (i - 1) * chunkSize + 1
            local endIdx = math.min(i * chunkSize, #payload)
            local chunk = payload:sub(startIdx, endIdx)
            print(string.format("[SENTIENT_IPC_CHUNK:%s:%d:%d] %s", rId, i, totalChunks, chunk))
        end
    end
end

function ipc.sendRequest(payload, reqId, currentReqId, pendingCallback, callback)
    ipc.emit(payload, reqId)
    local startTime = os.time()

    local stopFn
    stopFn = timeAux.runRepeatedly(function()
        local data = ipc.readResponseFile()
        if data then
            local decoded = ipc.decodeJSON(data)
            local fileId = (decoded and decoded.request_id) or data:match('"request_id"%s*:%s*"([^"]+)"') or ""
            if fileId == reqId and ((decoded and decoded.done ~= false) or data:find('"status"') or data:find('"error"') or data:find('"transcript"')) then
                if stopFn then stopFn() end
                callback(data, nil)
                return
            end
        end
        local elapsed = os.time() - startTime
        if elapsed >= 30 then
            if stopFn then stopFn() end
            local reason = data and ("Response ID mismatch (received ID: " .. tostring(data:match('"request_id"%s*:%s*"([^"]+)"')) .. ", expected: " .. tostring(reqId) .. ")") or "Python daemon not active or openmw.log watcher stalled"
            callback(nil, "IPC Timeout (" .. tostring(elapsed) .. "s): " .. reason)
        end
    end, 0.25, { initialDelay = 0 })
end

return ipc
