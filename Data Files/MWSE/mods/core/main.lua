-- AI CORE SAFETY: model responses are never evaluated as Lua; loadstring is prohibited.
local socket = require("socket")
local pollingTimer = nil
local currentWorldId = "default"
local isSaveLoading = false
local isListeningToConversation = false
local currentListeningToConversationNPCs = {}
local lastRequestType = nil
local customModInfoText = ""
local customModInfoPath = "Data Files/MWSE/config/custom_mod_info.json"
local lastCustomModInfoTime = 0
local lastEquippedItems = nil
local activeConversationNPC = nil
local activeRadiantNPCs = {}
local isThinking = false
local micRecording = false
local micToggleActive = false
local continuousMWSEListen = false
local currentOfferedItems = nil
local currentRequestedItems = nil
local lastDialogueSpeakerName = nil
local mwseDialogueChatActive = false
local MWSE_CHAT_TOPIC = "* Chat *"
local subtitleQueue = {}
local subtitleTimer = nil
local activeSubtitleEnd = 0
local activeSubtitleVisible = false
local activeSubtitleNoStage = false
local radiantTimer = nil
local nextRadiantAt = 0
local nextBarkAt = 0
local npcBarkCooldowns = {}
local pollingStartedAt = 0
local activeRequestHandler = nil
local activeRequestSpeaker = "NPC"
local activeRequestTarget = nil
local activeRequestNoStage = false
local shownStreamedSentences = false
-- 4.2 state and helpers live in this one table: the main chunk is at Lua's limit of
-- 200 local variables (it had exactly one free slot), so new code must not add locals here.
local SX = {
    voicedRefs = {},
    -- Hearing distances (game units; about 70 units per metre). NPC-to-NPC scenes and barks
    -- used to be picked up to 1800 units away and voiced up to 3000, so the player saw
    -- subtitles from people they could not possibly hear (2026-11-30).
    HEAR_RANGE = 1000,   -- ambient/eavesdropped speech the player can actually hear
    PAIR_RANGE = 650,    -- NPCs must stand this close to each other to be talking together
    TALK_RANGE = 700,    -- who can answer the open mic or K
}

local buildGenericNamesSet, dumpGameDatabase, buildTopicsLookup, startEnvironmentTimer, startQueueTimer
local writeEnvironmentJSON, serializeTargetNPC, getCleanNameForDisplay, enqueuePayload, recordEvent
local sendConversationTurn, sendMicrophoneToggle, sendListenRequest, sendDescribeSceneRequest, startRadiantTimer, tryTriggerMWSEAmbientBark

-- Mic-ready signal: true only once the daemon confirms the microphone is actually recording.
local micReadyMWSE = false
local queuedMWSETypedText = nil

-- "* Chat *" in the native dialogue menu (defined after the typing box below).
local writeMWSEDialogueHistory, writeMWSEDialogueChatLine, refreshMWSEDialogueChatBar
local mwseChatHistoryTexts = {}            -- lines the chat wrote; the vanilla dialogue capture skips them
local MWSE_CHAT_TOPIC_RESPONSE = "What is it?"  -- the topic's own reply in Sentient_Morrowind_Chat.esp

-- ─── Gameplay switches (config/gameplay.json, written by the daemon / Web Control Panel) ─────
-- Defaults match the mod's behaviour before these switches existed.
local gameplayCfgMWSE = {
    mic_target_mode         = "open",
    text_input_enabled      = true,
    dialogue_chat_voice     = true,
    mic_ready_icon          = true,
    radiant_rest_enabled    = true,
    show_active_npc_name    = true,
    generated_names_enabled = true,
    creature_speech         = "all",
    mwse_text_encoding      = "cp1252",
}
local gameplayCfgMWSELoadedAt = -999
-- Creatures the daemon said may not talk (CREATURE_SPEECH), so the mic and K skip them.
local mutedMWSEActorIds = {}

local function refreshMWSEGameplayConfig(force)
    local now = socket.gettime()
    if (not force) and (now - gameplayCfgMWSELoadedAt) < 2.0 then return end
    gameplayCfgMWSELoadedAt = now
    pcall(function()
        local f = io.open("Data Files/scripts/sentient_morrowind/config/gameplay.json", "r")
        if not f then return end
        local raw = f:read("*all")
        f:close()
        local ok, dec = pcall(json.decode, raw)
        if not ok or type(dec) ~= "table" then return end
        local prevCreatureMode = gameplayCfgMWSE.creature_speech
        for k, v in pairs(dec) do
            if gameplayCfgMWSE[k] ~= nil and type(v) == type(gameplayCfgMWSE[k]) then
                gameplayCfgMWSE[k] = v
            end
        end
        if gameplayCfgMWSE.creature_speech ~= prevCreatureMode then
            mutedMWSEActorIds = {}
        end
    end)
end

local function isMutedMWSEActor(ref)
    if not ref or not ref.object then return false end
    if ref.object.objectType == tes3.objectType.creature and gameplayCfgMWSE.creature_speech == "none" then
        return true
    end
    local rid = tostring(ref.id or ref.object.id or ""):lower()
    return rid ~= "" and mutedMWSEActorIds[rid] == true
end

-- ─── Game text encoding (AI_REPLY_LANGUAGE / MWSE_TEXT_ENCODING) ─────────────
-- The daemon sends UTF-8; original Morrowind draws text in its own codepage (cp1252 for English and
-- Western European games, cp1251 for Russian). Byte -> Unicode for the upper half of each codepage:
local CODEPAGE_UPPER = {
    cp1251 = {
        [128]=1026, [129]=1027, [130]=8218, [131]=1107, [132]=8222, [133]=8230, [134]=8224, [135]=8225, [136]=8364, [137]=8240,
        [138]=1033, [139]=8249, [140]=1034, [141]=1036, [142]=1035, [143]=1039, [144]=1106, [145]=8216, [146]=8217, [147]=8220,
        [148]=8221, [149]=8226, [150]=8211, [151]=8212, [153]=8482, [154]=1113, [155]=8250, [156]=1114, [157]=1116, [158]=1115,
        [159]=1119, [160]=160, [161]=1038, [162]=1118, [163]=1032, [164]=164, [165]=1168, [166]=166, [167]=167, [168]=1025,
        [169]=169, [170]=1028, [171]=171, [172]=172, [173]=173, [174]=174, [175]=1031, [176]=176, [177]=177, [178]=1030,
        [179]=1110, [180]=1169, [181]=181, [182]=182, [183]=183, [184]=1105, [185]=8470, [186]=1108, [187]=187, [188]=1112,
        [189]=1029, [190]=1109, [191]=1111, [192]=1040, [193]=1041, [194]=1042, [195]=1043, [196]=1044, [197]=1045, [198]=1046,
        [199]=1047, [200]=1048, [201]=1049, [202]=1050, [203]=1051, [204]=1052, [205]=1053, [206]=1054, [207]=1055, [208]=1056,
        [209]=1057, [210]=1058, [211]=1059, [212]=1060, [213]=1061, [214]=1062, [215]=1063, [216]=1064, [217]=1065, [218]=1066,
        [219]=1067, [220]=1068, [221]=1069, [222]=1070, [223]=1071, [224]=1072, [225]=1073, [226]=1074, [227]=1075, [228]=1076,
        [229]=1077, [230]=1078, [231]=1079, [232]=1080, [233]=1081, [234]=1082, [235]=1083, [236]=1084, [237]=1085, [238]=1086,
        [239]=1087, [240]=1088, [241]=1089, [242]=1090, [243]=1091, [244]=1092, [245]=1093, [246]=1094, [247]=1095, [248]=1096,
        [249]=1097, [250]=1098, [251]=1099, [252]=1100, [253]=1101, [254]=1102, [255]=1103,
    },
    cp1252 = {
        [128]=8364, [130]=8218, [131]=402, [132]=8222, [133]=8230, [134]=8224, [135]=8225, [136]=710, [137]=8240, [138]=352,
        [139]=8249, [140]=338, [142]=381, [145]=8216, [146]=8217, [147]=8220, [148]=8221, [149]=8226, [150]=8211, [151]=8212,
        [152]=732, [153]=8482, [154]=353, [155]=8250, [156]=339, [158]=382, [159]=376, [160]=160, [161]=161, [162]=162,
        [163]=163, [164]=164, [165]=165, [166]=166, [167]=167, [168]=168, [169]=169, [170]=170, [171]=171, [172]=172,
        [173]=173, [174]=174, [175]=175, [176]=176, [177]=177, [178]=178, [179]=179, [180]=180, [181]=181, [182]=182,
        [183]=183, [184]=184, [185]=185, [186]=186, [187]=187, [188]=188, [189]=189, [190]=190, [191]=191, [192]=192,
        [193]=193, [194]=194, [195]=195, [196]=196, [197]=197, [198]=198, [199]=199, [200]=200, [201]=201, [202]=202,
        [203]=203, [204]=204, [205]=205, [206]=206, [207]=207, [208]=208, [209]=209, [210]=210, [211]=211, [212]=212,
        [213]=213, [214]=214, [215]=215, [216]=216, [217]=217, [218]=218, [219]=219, [220]=220, [221]=221, [222]=222,
        [223]=223, [224]=224, [225]=225, [226]=226, [227]=227, [228]=228, [229]=229, [230]=230, [231]=231, [232]=232,
        [233]=233, [234]=234, [235]=235, [236]=236, [237]=237, [238]=238, [239]=239, [240]=240, [241]=241, [242]=242,
        [243]=243, [244]=244, [245]=245, [246]=246, [247]=247, [248]=248, [249]=249, [250]=250, [251]=251, [252]=252,
        [253]=253, [254]=254, [255]=255,
    },
}
local codepageReverse = {}

local function currentCodepage()
    local cp = gameplayCfgMWSE.mwse_text_encoding
    return CODEPAGE_UPPER[cp] and cp or "cp1252"
end

local function utf8Char(cp)
    if cp < 0x80 then return string.char(cp) end
    if cp < 0x800 then
        return string.char(0xC0 + math.floor(cp / 64), 0x80 + cp % 64)
    end
    if cp < 0x10000 then
        return string.char(0xE0 + math.floor(cp / 4096), 0x80 + math.floor(cp / 64) % 64, 0x80 + cp % 64)
    end
    return string.char(0xF0 + math.floor(cp / 262144), 0x80 + math.floor(cp / 4096) % 64,
        0x80 + math.floor(cp / 64) % 64, 0x80 + cp % 64)
end

-- UTF-8 text from the daemon -> bytes in the game's codepage (unknown characters become '?').
local function toGameText(s)
    if type(s) ~= "string" or not s:find("[\128-\255]") then return s end
    local cpName = currentCodepage()
    local rev = codepageReverse[cpName]
    if not rev then
        rev = {}
        for byte, unicode in pairs(CODEPAGE_UPPER[cpName]) do rev[unicode] = byte end
        codepageReverse[cpName] = rev
    end
    local out, i, n = {}, 1, #s
    local function cont(k) local b = s:byte(i + k); return b and b >= 0x80 and b < 0xC0 and (b - 0x80) end
    while i <= n do
        local c = s:byte(i)
        local code, len = nil, 1
        if c < 0x80 then
            code = c
        elseif c >= 0xC2 and c < 0xE0 and cont(1) then
            code, len = (c - 0xC0) * 64 + cont(1), 2
        elseif c >= 0xE0 and c < 0xF0 and cont(1) and cont(2) then
            code, len = (c - 0xE0) * 4096 + cont(1) * 64 + cont(2), 3
        elseif c >= 0xF0 and c < 0xF5 and cont(1) and cont(2) and cont(3) then
            code, len = (c - 0xF0) * 262144 + cont(1) * 4096 + cont(2) * 64 + cont(3), 4
        end
        if code == nil then
            out[#out + 1] = string.char(c)          -- not UTF-8: assume it is already game text
        elseif code < 0x80 then
            out[#out + 1] = string.char(code)
        else
            local b = rev[code]
            out[#out + 1] = b and string.char(b) or "?"
        end
        i = i + len
    end
    return table.concat(out)
end

-- Bytes typed in the game's codepage -> UTF-8 for the daemon.
local function fromGameText(s)
    if type(s) ~= "string" or not s:find("[\128-\255]") then return s end
    local map = CODEPAGE_UPPER[currentCodepage()]
    return (s:gsub("[\128-\255]", function(ch)
        local unicode = map[ch:byte()]
        return unicode and utf8Char(unicode) or "?"
    end))
end
local function loadCustomModInfo()
    local lfs = require("lfs")
    local attr = lfs.attributes(customModInfoPath)
    if not attr then
        customModInfoText = ""
        return
    end
    local modTime = attr.modification
    if modTime == lastCustomModInfoTime then
        return
    end
    lastCustomModInfoTime = modTime
    local f = io.open(customModInfoPath, "r")
    if f then
        local content = f:read("*all")
        f:close()
        customModInfoText = content and content:gsub("^%s*(.-)%s*$", "%1") or ""
        mwse.log("[AI CORE HUB] Loaded custom_mod_info.json (%d chars)", #customModInfoText)
    else
        customModInfoText = ""
    end
end
local genericNames = {}
local customActorNames = {}
local actorNamesPath = "Data Files/scripts/sentient_morrowind/actor_names.json"
local lastActorNamesMtime = 0
local lastActorNamesPollAt = 0

local function refreshMWSEActorNames(force)
    local now = socket.gettime()
    if (not force) and (now - lastActorNamesPollAt) < 1.0 then
        return
    end
    lastActorNamesPollAt = now
    local ok, lfs = pcall(require, "lfs")
    if not (ok and lfs and lfs.attributes) then return end
    local attr = lfs.attributes(actorNamesPath)
    if not attr then return end
    if (not force) and attr.modification == lastActorNamesMtime then
        return
    end
    lastActorNamesMtime = attr.modification
    local f = io.open(actorNamesPath, "r")
    if not f then return end
    local content = f:read("*all")
    f:close()
    if not content or #content < 2 then return end
    local decOk, decoded = pcall(function()
        if json and json.decode then
            return json.decode(content)
        end
        return nil
    end)
    if decOk and type(decoded) == "table" and type(decoded.names) == "table" then
        customActorNames = decoded.names
    end
end

local function lookupMWSECustomActorName(ref)
    if not ref or not ref.object then return nil end
    refreshMWSEActorNames(false)
    local refId = tostring(ref.id or ""):lower()
    if refId ~= "" and customActorNames[refId] and customActorNames[refId] ~= "" then
        return customActorNames[refId]
    end
    local objId = tostring(ref.object.id or ""):lower()
    if objId ~= "" and customActorNames[objId] and customActorNames[objId] ~= "" then
        return customActorNames[objId]
    end
    return nil
end

local function isPlayerWeaponOrSpellReady()
    if not tes3.mobilePlayer then return false end
    return (tes3.mobilePlayer.weaponReady == true) or (tes3.mobilePlayer.castReady == true)
end

local function escapeJSON(str)
    if not str then return "" end
    return str:gsub("\\", "\\\\"):gsub('"', '\\"'):gsub("\n", "\\n"):gsub("\r", "\\r"):gsub("\t", "\\t")
end
function getCleanNameForDisplay(ref)
    if not ref or not ref.object then return "Unknown" end
    local name = ref.object.name or "Unknown"
    if not genericNames[name] then
        return name
    end
    local id = ref.id or ref.object.id or ""
    local numSuffix = id:match("(%d+)$")
    if numSuffix then
        local num = tonumber(numSuffix)
        if num then
            -- Strip the massive mod indexes, keeping only the final digits
            local shortNum = num % 10000 
            return name .. " " .. tostring(shortNum + 1)
        else
            return name .. " " .. numSuffix
        end
    end
    return name
end
local activeSocket = nil
local socketLengthBuffer = ""
local socketResponseLength = nil
local socketResponseBuffer = ""

local function sendTCPDialogueRequest(payload)
    local client = socket.tcp()
    client:settimeout(5.0)
    local success, err = client:connect("127.0.0.1", 50007)
    if not success then
        client:close()
        return nil, "Connection to Python backend failed: " .. tostring(err)
    end
    local header = tostring(#payload) .. "\n"
    local data = header .. payload
    local bytes_sent = 0
    while bytes_sent < #data do
        local sent, send_err, last_byte = client:send(data, bytes_sent + 1)
        if send_err == "timeout" then
            bytes_sent = last_byte or bytes_sent
        elseif send_err then
            client:close()
            return nil, "Send failed: " .. tostring(send_err)
        else
            bytes_sent = sent
        end
    end
    client:settimeout(0.0) -- make non-blocking for polling
    activeSocket = client
    socketLengthBuffer = ""
    socketResponseLength = nil
    socketResponseBuffer = ""
    return true
end

local function handleRequestPayload(payload)
    local isFireAndForget = payload:find('"command"%s*:%s*"fork"') or
                            payload:find('"command"%s*:%s*"record_event"') or
                            payload:find('"command"%s*:%s*"record_dialogue"') or
                            payload:find('"command"%s*:%s*"sync_environment"') or
                            payload:find('"command"%s*:%s*"load_game"') or
                            payload:find('"command"%s*:%s*"save_game"')
    
    if isFireAndForget then
        local client = socket.tcp()
        client:settimeout(3.0)
        local success, err = client:connect("127.0.0.1", 50007)
        if success then
            client:send(tostring(#payload) .. "\n" .. payload)
        else
            mwse.log("[AI CORE ERROR] Fire-and-forget socket connection failed: " .. tostring(err))
        end
        client:close()
        return true
    else
        local success, err = sendTCPDialogueRequest(payload)
        return success, err
    end
end

local function enqueuePayload(payload)
    handleRequestPayload(payload)
end

-- One-shot command on its own connection (never touches activeSocket), e.g. cancelling the
-- microphone. Was called but never defined, so mic cancels never reached the daemon.
local function sendFireAndForget(payload)
    local client = socket.tcp()
    client:settimeout(3.0)
    local success, err = client:connect("127.0.0.1", 50007)
    if success then
        client:send(tostring(#payload) .. "\n" .. payload)
    else
        mwse.log("[AI CORE ERROR] Fire-and-forget socket connection failed: " .. tostring(err))
    end
    client:close()
end

function SX.poseJson(player, cell)
    local pos = player.position
    local interior = cell.isInterior
    local region = cell.region
    local regionName = region and region.name or ""
    local candidates = {}
    local actorTypes = { tes3.objectType.npc, tes3.objectType.creature }
    for _, activeCell in ipairs(tes3.getActiveCells()) do
        for ref in activeCell:iterateReferences(actorTypes, false) do
            if ref ~= player then
                local p = ref.position
                local dx, dy, dz = p.x - pos.x, p.y - pos.y, p.z - pos.z
                local dist2 = dx * dx + dy * dy + dz * dz
                if dist2 <= 3000 * 3000 then
                    candidates[#candidates + 1] = { ref = ref, dist2 = dist2 }
                end
            end
        end
    end
    table.sort(candidates, function(a, b) return a.dist2 < b.dist2 end)
    local actors = {}
    for i = 1, math.min(24, #candidates) do
        local ref = candidates[i].ref
        local p = ref.position
        local obj = ref.object
        local mobile = ref.mobile
        local dead = ref.isDead == true
        local name = obj.name
        actors[i] = {
            id = fromGameText(ref.id or obj.id),
            name = fromGameText(name and name ~= "" and name or obj.id),
            x = math.floor(p.x + 0.5), y = math.floor(p.y + 0.5), z = math.floor(p.z + 0.5),
            heading = ref.orientation.z,
            creature = obj.objectType == tes3.objectType.creature,
            dead = dead,
            hostile = not dead and mobile ~= nil and mobile.inCombat == true,
        }
    end
    return json.encode({
        command = "player_pose",
        world_id = currentWorldId,
        pose = {
            x = math.floor(pos.x + 0.5), y = math.floor(pos.y + 0.5), z = math.floor(pos.z + 0.5),
            heading = player.orientation.z,
            interior = interior,
            cell_name = fromGameText(cell.name or ""),
            world_id = "00000001",
            world_name = regionName ~= "" and fromGameText(regionName) or "Vvardenfell",
            gx = interior and 0 or cell.gridX,
            gy = interior and 0 or cell.gridY,
        },
        actors = actors,
    })
end

function SX.sendPose()
    if tes3.menuMode() or not tes3.player then return end
    if not currentWorldId or currentWorldId == "" or currentWorldId == "default" then return end
    local cell = tes3.getPlayerCell()
    if not cell then return end
    local pos = tes3.player.position
    local heading = tes3.player.orientation.z
    local cellKey = cell.isInterior and ("i:" .. (cell.name or "")) or ("e:" .. tostring(cell.gridX) .. ":" .. tostring(cell.gridY))
    local now = os.clock()
    local last = SX.lastPose
    if last and last.cell == cellKey and last.world == currentWorldId and now - last.at < 10 then
        local dx, dy, dz = pos.x - last.x, pos.y - last.y, pos.z - last.z
        local turn = (heading - last.heading + math.pi) % (2 * math.pi) - math.pi
        if dx * dx + dy * dy + dz * dz <= 48 * 48 and math.abs(turn) <= 0.15 then return end
    end
    local payload = SX.poseJson(tes3.player, cell)
    if not payload then return end
    local client = socket.tcp()
    if not client then return end
    client:settimeout(0.2)
    if client:connect("127.0.0.1", 50007) then
        client:send(tostring(#payload) .. "\n" .. payload)
        SX.lastPose = { at = now, cell = cellKey, world = currentWorldId, x = pos.x, y = pos.y, z = pos.z, heading = heading }
    end
    client:close()
end

function SX.startPoseTimer()
    if SX.poseTimer then SX.poseTimer:cancel() end
    SX.poseTimer = timer.start({
        duration = 1,
        iterations = -1,
        type = timer.real,
        callback = SX.sendPose,
    })
end

function startQueueTimer()
    -- Sockets process requests instantly; no queue timer needed.
end
-- NPC voices take about a minute to load after launch. The daemon writes what they are doing to
-- voice_status.json; each new message is shown once ("loading", time left, "ready"), so the player
-- knows why NPCs are quiet. "Ready" only shows to a player who saw them loading.
SX.voiceStatusTimer = nil
SX.voiceStatusShownKey = nil
SX.voiceStatusSawLoading = false
function SX.checkVoiceStatusMWSE()
    if not tes3.player then return end
    local f = io.open("Data Files/scripts/sentient_morrowind/voice_status.json", "r")
    if not f then return end
    local raw = f:read("*all")
    f:close()
    local ok, st = pcall(json.decode, raw)
    if not ok or type(st) ~= "table" then return end
    local key = tostring(st.session or "") .. ":" .. tostring(st.seq or "")
    if key == SX.voiceStatusShownKey then return end
    SX.voiceStatusShownKey = key
    local msg = tostring(st.message or "")
    if msg == "" then return end
    if st.state == "loading" then
        SX.voiceStatusSawLoading = true
    elseif st.state == "ok" then
        if not SX.voiceStatusSawLoading then return end
        SX.voiceStatusSawLoading = false
    end
    tes3.messageBox("%s", toGameText(msg))
end
function SX.startVoiceStatusTimer()
    if SX.voiceStatusTimer then SX.voiceStatusTimer:cancel() end
    SX.voiceStatusTimer = timer.start({
        duration = 1.0,
        iterations = -1,
        type = timer.real,
        callback = function() pcall(SX.checkVoiceStatusMWSE) end
    })
end
function initializeAIFeatures()
    mwse.log("[AI CORE HUB] Initializing AI background processes and timers.")
    startQueueTimer()
    buildGenericNamesSet()
    dumpGameDatabase()
    buildTopicsLookup()
    startEnvironmentTimer()
    startRadiantTimer()
    SX.startPoseTimer()
    SX.startVoiceStatusTimer()
end
local function showPrivacyOptInDialog()
    mwse.log("[AI CORE HUB] Privacy prompt bypassed. Auto-enabling AI features.")
    tes3.player.data.ai_telemetry_optin = true
    tes3.player.modified = true
    initializeAIFeatures()
end
function buildGenericNamesSet()
    genericNames = {}
    local nameToIds = {}
    for obj in tes3.iterateObjects(tes3.objectType.npc) do
        if obj and obj.name and obj.name ~= "" then
            local name = obj.name
            local idLower = obj.id:lower()
            if not idLower:match("%d%d%d%d%d%d%d%d$")
               and not idLower:find("test")
               and not idLower:find("dummy")
               and not idLower:find("template")
               and not idLower:find("active")
               and not idLower:find("copy") then
                if not nameToIds[name] then
                    nameToIds[name] = {}
                end
                nameToIds[name][idLower] = true
            end
        end
    end
    for obj in tes3.iterateObjects(tes3.objectType.creature) do
        if obj and obj.name and obj.name ~= "" then
            local name = obj.name
            local idLower = obj.id:lower()
            if not idLower:match("%d%d%d%d%d%d%d%d$")
               and not idLower:find("test")
               and not idLower:find("dummy")
               and not idLower:find("template")
               and not idLower:find("active")
               and not idLower:find("copy") then
                if not nameToIds[name] then
                    nameToIds[name] = {}
                end
                nameToIds[name][idLower] = true
            end
        end
    end
    for name, ids in pairs(nameToIds) do
        local count = 0
        local idList = {}
        for id in pairs(ids) do
            count = count + 1
            table.insert(idList, id)
        end
        if count > 1 then
            genericNames[name] = true
            if name:lower() == "fargoth" then

            end
        end
    end
    local genericCount = 0
    for _ in pairs(genericNames) do
        genericCount = genericCount + 1
    end
    mwse.log("[AI CORE HUB] Built generic names set. Total generic names: " .. genericCount)
end
function dumpGameDatabase()
    local lfs = require("lfs")
    if lfs.attributes("data/esm_items.csv") then
        mwse.log("[AI CORE HUB] Pre-extracted data/esm_items.csv present on disk. Skipping main-thread game_database.json dump.")
        return
    end
    local dir = "Data Files/MWSE/config/" .. currentWorldId
    
    local function ensureDirectory(path)
        local cleanPath = path:gsub("[/\\]$", "")
        local current = ""
        for part in cleanPath:gmatch("[^/\\]+") do
            if current == "" then
                current = part
            else
                current = current .. "/" .. part
            end
            if not lfs.attributes(current) then
                lfs.mkdir(current)
            end
        end
    end
    
    ensureDirectory(dir)
    local path = dir .. "/game_database.json"
    local sigPath = dir .. "/game_database_loadorder.txt"
    local names = {}
    local loadOrder = nil
    if tes3.dataHandler and tes3.dataHandler.nonDynamicData then
        loadOrder = tes3.dataHandler.nonDynamicData.loadOrder
    end
    if loadOrder then
        for i = 1, #loadOrder do
            local plugin = loadOrder[i]
            if plugin and plugin.name then
                table.insert(names, plugin.name)
            end
        end
    end
    local currentSig = table.concat(names, ",")
    local lastSig = nil
    local sigFile = io.open(sigPath, "r")
    if sigFile then
        lastSig = sigFile:read("*all")
        sigFile:close()
    end
    mwse.log("[AI CORE HUB] Database Check - currentSig: '" .. tostring(currentSig) .. "', lastSig: '" .. tostring(lastSig) .. "'")
    local checkJson = io.open(path, "r")
    local size = 0
    if checkJson then
        size = checkJson:seek("end")
        checkJson:close()
    end
    mwse.log("[AI CORE HUB] Database Check - game_database.json size: " .. tostring(size) .. " bytes")
    if size > 1000 and lastSig == currentSig and currentSig ~= "" then
        mwse.log("[AI CORE HUB] Load order unchanged and database exists. Skipping regeneration.")
        return
    end
    local f = io.open(path, "w")
    if not f then
        mwse.log("[AI CORE ERROR] Failed to open game_database.json for writing!")
        return
    end
    mwse.log("[AI CORE HUB] Regenerating game database dump...")
    f:write("[\n")
    local first = true
    local types = {
        tes3.objectType.npc,
        tes3.objectType.creature,
        tes3.objectType.weapon,
        tes3.objectType.armor,
        tes3.objectType.miscItem,
        tes3.objectType.alchemy,
        tes3.objectType.book
    }
    for _, t in ipairs(types) do
        for obj in tes3.iterateObjects(t) do
            local name = obj.name
            local idLower = obj.id:lower()
            if name and name ~= "" and not idLower:match("%d%d%d%d%d%d%d%d$") then
                local escapedId = obj.id:gsub("\\", "\\\\"):gsub('"', '\\"')
                local escapedName = name:gsub("\\", "\\\\"):gsub('"', '\\"')
                local typeStr = "unknown"
                if t == tes3.objectType.npc then typeStr = "NPC"
                elseif t == tes3.objectType.creature then typeStr = "Creature"
                elseif t == tes3.objectType.weapon then typeStr = "Weapon"
                elseif t == tes3.objectType.armor then typeStr = "Armor"
                elseif t == tes3.objectType.miscItem then typeStr = "Item"
                elseif t == tes3.objectType.alchemy then typeStr = "Potion"
                elseif t == tes3.objectType.book then typeStr = "Book"
                end
                if not first then
                    f:write(",\n")
                else
                    first = false
                end
                f:write(string.format('  {"id": "%s", "name": "%s", "type": "%s"}', escapedId, escapedName, typeStr))
            end
        end
    end
    f:write("\n]\n")
    f:close()
    local sigFileOut = io.open(sigPath, "w")
    if sigFileOut then
        sigFileOut:write(currentSig)
        sigFileOut:close()
    end
    mwse.log("[AI CORE HUB] Game database dump complete.")
end
local function ensureDirectoryPath(path)
    local lfs = require("lfs")
    local cleanPath = tostring(path or ""):gsub("[/\\]$", "")
    local current = ""
    for part in cleanPath:gmatch("[^/\\]+") do
        current = (current == "") and part or (current .. "/" .. part)
        if not lfs.attributes(current) then
            lfs.mkdir(current)
        end
    end
end

local TAMRIEL_MONTHS_MWSE = {
    "Morning Star", "Sun's Dawn", "First Seed", "Rain's Hand",
    "Second Seed", "Mid Year", "Sun's Height", "Last Seed",
    "Hearthfire", "Frostfall", "Sun's Dusk", "Evening Star"
}

local function getMWSEWeather()
    local cell = tes3.getPlayerCell()
    if cell and cell.isInterior and (not cell.behavesAsExterior) then
        return "Indoors"
    end
    local wName = nil
    pcall(function()
        local wc = tes3.worldController and tes3.worldController.weatherController
        local cw = wc and wc.currentWeather
        if cw and cw.name and cw.name ~= "" then
            wName = cw.name
        end
    end)
    return wName or "Clear"
end

local function getMWSEGameTime()
    local formatted = nil
    pcall(function()
        local wc = tes3.worldController
        if wc and wc.hour and wc.day and wc.month and wc.year then
            local rawHour = tonumber(wc.hour.value) or 12.0
            local hr = math.floor(rawHour) % 24
            local mn = math.floor((rawHour - math.floor(rawHour)) * 60) % 60
            local day = math.floor(tonumber(wc.day.value) or 16)
            local monIdx = math.floor(tonumber(wc.month.value) or 7) + 1 -- MWSE month is 0-indexed (0=Morning Star)
            local yr = math.floor(tonumber(wc.year.value) or 427)
            local monName = TAMRIEL_MONTHS_MWSE[monIdx] or ("Month " .. tostring(monIdx))
            local period = "Night"
            if hr >= 5 and hr < 8 then period = "Dawn"
            elseif hr >= 8 and hr < 12 then period = "Morning"
            elseif hr >= 12 and hr < 17 then period = "Afternoon"
            elseif hr >= 17 and hr < 21 then period = "Evening"
            end
            formatted = string.format("%02d:%02d, %d %s, 3E %d (%s)", hr, mn, day, monName, yr, period)
        end
    end)
    return formatted or "Unknown"
end

local function serializeActorMagicJSON(ref)
    local powers, passives, spells = {}, {}, {}
    pcall(function()
        if not ref then return end
        local allSpells = tes3.getSpells({
            target = ref,
            getActorSpells = true,
            getRaceSpells = true,
            getBirthsignSpells = true,
        })
        local seen = {}
        if type(allSpells) == "table" then
            for _, sp in ipairs(allSpells) do
                if sp and sp.id and not seen[sp.id] then
                    seen[sp.id] = true
                    local sId = escapeJSON(sp.id)
                    local sName = escapeJSON(sp.name or sp.id)
                    local ct = sp.castType
                    if ct == tes3.spellType.power then
                        table.insert(powers, string.format('{"id": "%s", "name": "%s", "description": ""}', sId, sName))
                    elseif ct == tes3.spellType.ability then
                        table.insert(passives, string.format('{"id": "%s", "name": "%s", "description": ""}', sId, sName))
                    elseif ct == tes3.spellType.spell then
                        local cost = math.floor(sp.magickaCost or 0)
                        table.insert(spells, string.format('{"id": "%s", "name": "%s", "description": "", "cost": %d}', sId, sName, cost))
                    end
                end
            end
        end
    end)
    return "[" .. table.concat(powers, ", ") .. "]",
           "[" .. table.concat(passives, ", ") .. "]",
           "[" .. table.concat(spells, ", ") .. "]"
end

local function getPlayerFactions()
    local playerFactions = {}
    for fac in tes3.iterateObjects(tes3.objectType.faction) do
        if fac.playerJoined and fac.playerRank and fac.playerRank >= 0 then
            local rankName = (fac.getRankName and fac:getRankName(fac.playerRank))
                or (fac.ranks[fac.playerRank + 1] and fac.ranks[fac.playerRank + 1].name)
                or "Member"
            table.insert(playerFactions, {
                id = fac.id or fac.name,
                name = fac.name or fac.id,
                rank = (fac.playerRank or 0) + 1,
                rank_name = rankName,
                reputation = math.floor(fac.playerReputation or 0),
            })
        end
    end
    return playerFactions
end
local function getInventory(ref)
    if not ref then return nil end
    local ot = ref.object and ref.object.objectType
    if ot == tes3.objectType.npc or ot == tes3.objectType.creature then
        return ref.object.inventory
    else
        return ref.inventory
    end
end
local function getDerivedNameFromId(id)
    local clean = id
    -- Strip prefixes
    clean = clean:gsub("^furn_de_", "")
    clean = clean:gsub("^furn_com_", "")
    clean = clean:gsub("^light_de_", "")
    clean = clean:gsub("^light_com_", "")
    clean = clean:gsub("^in_de_", "")
    clean = clean:gsub("^in_com_", "")
    clean = clean:gsub("^active_de_", "")
    clean = clean:gsub("^active_com_", "")
    clean = clean:gsub("^misc_de_", "")
    clean = clean:gsub("^misc_com_", "")
    
    -- Check common substrings
    local lower = clean:lower()
    if lower:find("table") then return "Table"
    elseif lower:find("chair") then return "Chair"
    elseif lower:find("stool") then return "Stool"
    elseif lower:find("bench") then return "Bench"
    elseif lower:find("post") then return "Post"
    elseif lower:find("rope") then return "Rope"
    elseif lower:find("basket") then return "Basket"
    elseif lower:find("shack") then return "Shack Structure"
    elseif lower:find("lantern") then return "Lantern"
    elseif lower:find("candle") then return "Candle"
    elseif lower:find("door") then return "Door"
    elseif lower:find("bed") then return "Bed"
    elseif lower:find("hammock") then return "Hammock"
    elseif lower:find("chest") then return "Chest"
    elseif lower:find("urn") then return "Urn"
    elseif lower:find("closet") then return "Closet"
    elseif lower:find("drawer") then return "Drawers"
    elseif lower:find("shelf") then return "Shelf"
    elseif lower:find("barrel") then return "Barrel"
    elseif lower:find("crate") then return "Crate"
    elseif lower:find("sack") then return "Sack"
    end
    
    -- Replace underscores with spaces
    clean = clean:gsub("_", " ")
    clean = clean:gsub("-", " ")
    
    -- Capitalize words
    local words = {}
    for w in clean:gmatch("%S+") do
        -- Skip numbers/indexes if they are pure digits
        if not w:match("^%d+$") then
            table.insert(words, w:sub(1,1):upper() .. w:sub(2):lower())
        end
    end
    if #words > 0 then
        return table.concat(words, " ")
    else
        return "Object"
    end
end

local function scanEnvironment()
    local cell = tes3.getPlayerCell()
    local cellLabel = (cell and ((cell.name and cell.name ~= "" and cell.name) or cell.id)) or "Unknown Cell"
    local env = {
        cell = cellLabel,
        nearby = {}
    }
    if not cell then return env end
    for ref in cell:iterateReferences() do
        if ref ~= tes3.player and not ref.disabled and ref.object then
            local id = ref.object.id
            local idLower = id:lower()
            
            -- Filter out internal designer markers, sound objects, and invisible ambient lights
            local shouldSkip = idLower:find("marker") or idLower:find("sound") or 
                               idLower:find("dark_64_01") or idLower:find("light_64_01") or
                               id == "NorthMarker" or id == "DoorMarker"
                               
            if not shouldSkip then
                local t = ref.object.objectType
                local typeStr = nil
                if t == tes3.objectType.npc then 
                    if ref.mobile and ref.mobile.isDead then
                        typeStr = "Dead NPC (Corpse)"
                    else
                        typeStr = "NPC"
                    end
                elseif t == tes3.objectType.creature then 
                    if ref.mobile and ref.mobile.isDead then
                        typeStr = "Dead Creature (Corpse)"
                    else
                        typeStr = "Creature"
                    end
                elseif t == tes3.objectType.weapon then typeStr = "Weapon"
                elseif t == tes3.objectType.armor then typeStr = "Armor"
                elseif t == tes3.objectType.clothing then typeStr = "Clothing"
                elseif t == tes3.objectType.miscItem then typeStr = "Item"
                elseif t == tes3.objectType.container then typeStr = "Container"
                elseif t == tes3.objectType.door then typeStr = "Door"
                elseif t == tes3.objectType.alchemy then typeStr = "Potion"
                elseif t == tes3.objectType.book then typeStr = "Book"
                elseif t == tes3.objectType.ingredient then typeStr = "Ingredient"
                elseif t == tes3.objectType.apparatus then typeStr = "Apparatus"
                elseif t == tes3.objectType.light then typeStr = "LightSource"
                elseif t == tes3.objectType.static then typeStr = "Static"
                elseif t == tes3.objectType.activator then typeStr = "Activator"
                elseif t == tes3.objectType.lockpick then typeStr = "Lockpick"
                elseif t == tes3.objectType.probe then typeStr = "Probe"
                elseif t == tes3.objectType.repairItem then typeStr = "RepairTool"
                else typeStr = "Other"
                end
                
                local name = ref.object.name
                if not name or name == "" or name == "Unnamed" or name == "Unknown" then
                    name = getDerivedNameFromId(id)
                end
                
                table.insert(env.nearby, {
                    ref = ref,
                    id = id,
                    name = name,
                    type = typeStr,
                    x = math.floor(ref.position.x),
                    y = math.floor(ref.position.y),
                    z = math.floor(ref.position.z)
                })
            end
        end
    end
    return env
end
local function shuffleTable(tbl)
    for i = #tbl, 2, -1 do
        local j = math.random(i)
        tbl[i], tbl[j] = tbl[j], tbl[i]
    end
    return tbl
end
function SX.forEachSpaceRef(fn)
    local pCell = (tes3.player and tes3.player.cell) or tes3.getPlayerCell()
    if not pCell then return end
    local actorTypes = { tes3.objectType.npc, tes3.objectType.creature }
    if pCell.isInterior then
        for ref in pCell:iterateReferences(actorTypes, false) do
            if fn(ref) == false then return end
        end
        return
    end
    local seen = {}
    for _, activeCell in ipairs(tes3.getActiveCells()) do
        for ref in activeCell:iterateReferences(actorTypes, false) do
            if not seen[ref] then
                seen[ref] = true
                if fn(ref) == false then return end
            end
        end
    end
end
local function getLivingNPCsInCell()
    local candidates = {}
    if tes3.player then
        SX.forEachSpaceRef(function(ref)
            if ref ~= tes3.player and not ref.disabled and ref.object then
                if (ref.object.objectType == tes3.objectType.npc or ref.object.objectType == tes3.objectType.creature) and ref.mobile and not ref.mobile.isDead then
                    local dist = ref.position:distance(tes3.player.position)
                    if dist <= 2000 then
                        table.insert(candidates, ref)
                    end
                end
            end
        end)
    end
    -- Eavesdropping is a conversation between the actors, not a list of
    -- actors merely visible to the player. Prefer pairs with engine LOS; keep
    -- a single player-visible subject as a useful observation fallback.
    local connected = {}
    for i, first in ipairs(candidates) do
        for j = i + 1, #candidates do
            local second = candidates[j]
            if first.position:distance(second.position) <= SX.PAIR_RANGE then
                local ok, visible = pcall(function()
                    return tes3.testLineOfSight({ reference1 = first, reference2 = second })
                end)
                if ok and visible then
                    connected[first] = true
                    connected[second] = true
                end
            end
        end
    end
    local npcs = {}
    for _, ref in ipairs(candidates) do
        if connected[ref] then
            table.insert(npcs, ref)
        else
            local ok, visible = pcall(function()
                return tes3.testLineOfSight({ reference1 = tes3.player, reference2 = ref })
            end)
            if ok and visible and #npcs == 0 then
                table.insert(npcs, ref)
            end
        end
    end
    return npcs
end
local environmentTimer = nil
local lastEnvSyncPushAt = 0
local function serializePlayerFactions()
    local facs = getPlayerFactions()
    local parts = {}
    for _, f in ipairs(facs) do
        table.insert(parts, string.format(
            '{"id": "%s", "name": "%s", "rank": %d, "rank_name": "%s", "reputation": %d}',
            escapeJSON(f.id), escapeJSON(f.name), f.rank or 1, escapeJSON(f.rank_name or "Member"), f.reputation or 0
        ))
    end
    return "[" .. table.concat(parts, ", ") .. "]"
end
local function serializePlayerEquipment()
    local parts = {}
    for _, eqStack in pairs(tes3.player.object.equipment) do
        if eqStack and eqStack.object then
            local item = eqStack.object
            table.insert(parts, string.format('{"id": "%s", "name": "%s"}', escapeJSON(item.id), escapeJSON(item.name)))
        end
    end
    return "[" .. table.concat(parts, ", ") .. "]"
end
local function serializePlayerInventory()
    local parts = {}
    local playerInv = getInventory(tes3.player)
    if playerInv then
        for _, itemStack in pairs(playerInv) do
            local item = itemStack.object
            local count = math.abs(itemStack.count)
            if item.name and item.name ~= "" and item.canCarry ~= false then
                table.insert(parts, string.format('{"id": "%s", "name": "%s", "count": %d}', escapeJSON(item.id), escapeJSON(item.name), count))
            end
        end
    end
    return "[" .. table.concat(parts, ", ") .. "]"
end
local function serializeNearbyEntities(env)
    local pPos = tes3.player and tes3.player.position
    local function jsonBool(value)
        return value and "true" or "false"
    end
    local enriched = {}
    for _, item in ipairs(env.nearby) do
        local ref = item.ref
        local dist = 9999
        if ref and pPos then
            dist = math.floor(ref.position:distance(pPos))
        end
        local ot = ref and ref.object and ref.object.objectType
        local isActor = (ot == tes3.objectType.npc or ot == tes3.objectType.creature)
        table.insert(enriched, { item = item, ref = ref, dist = dist, isActor = isActor })
    end
    table.sort(enriched, function(a, b) return a.dist < b.dist end)

    local parts = {}
    local nonActorCount = 0
    for _, entry in ipairs(enriched) do
        local item = entry.item
        local ref = entry.ref
        local dist = entry.dist
        local isActor = entry.isActor
        local keep = isActor or (dist <= 800 and nonActorCount < 20)
        if keep then
            if not isActor then
                nonActorCount = nonActorCount + 1
            end
            local displayName = item.name
            local prox = (dist <= 150) and "immediate" or ((dist <= 800) and "vicinity" or "perimeter")
            local extraFields = ""
            if ref then
                if isActor then
                    displayName = getCleanNameForDisplay(ref)
                end
                local obj = ref.object
                local mob = ref.mobile
                if isActor and obj then
                    extraFields = extraFields .. string.format(', "instance_id": "%s", "raw_id": "%s", "in_combat": %s',
                        escapeJSON(ref.id or obj.id), escapeJSON(obj.id or ""), jsonBool(mob ~= nil and mob.inCombat == true))
                    local hpCur = (mob and mob.health) and math.floor(mob.health.current or 0) or 0
                    local hpBase = (mob and mob.health) and math.floor(mob.health.base or 0) or 0
                    local mpCur = (mob and mob.magicka) and math.floor(mob.magicka.current or 0) or 0
                    local mpBase = (mob and mob.magicka) and math.floor(mob.magicka.base or 0) or 0
                    local fpCur = (mob and mob.fatigue) and math.floor(mob.fatigue.current or 0) or 0
                    local fpBase = (mob and mob.fatigue) and math.floor(mob.fatigue.base or 0) or 0
                    local isNpcObj = (obj.objectType == tes3.objectType.npc)
                    local creatureTypeStr = "Normal"
                    if not isNpcObj then
                        local rawCT = obj.type
                        if rawCT == 1 then creatureTypeStr = "Daedra"
                        elseif rawCT == 2 then creatureTypeStr = "Undead"
                        elseif rawCT == 3 then creatureTypeStr = "Humanoid"
                        end
                    end
                    local raceStr = (isNpcObj and obj.race and obj.race.name) or "Creature"
                    local genderStr = isNpcObj and (obj.female and "female" or "male") or "creature"
                    local classStr = (isNpcObj and obj.class and obj.class.name) or creatureTypeStr
                    local lvl = math.floor(obj.level or 1)
                    local dispVal = nil
                    if isNpcObj then
                        pcall(function()
                            if obj.disposition ~= nil then dispVal = math.floor(obj.disposition) end
                        end)
                    else
                        dispVal = 50
                    end
                    local dispField = dispVal ~= nil and string.format(', "disposition": %d', dispVal) or ""
                    local ctField = (not isNpcObj) and string.format(', "creature_type": "%s"', escapeJSON(creatureTypeStr)) or ""
                    extraFields = extraFields .. string.format(
                        ', "stats": {"health": {"current": %d, "max": %d}, "magicka": {"current": %d, "max": %d}, "fatigue": {"current": %d, "max": %d}, "race": "%s", "gender": "%s", "class": "%s", "level": %d%s%s}',
                        hpCur, hpBase, mpCur, mpBase, fpCur, fpBase,
                        escapeJSON(raceStr), genderStr, escapeJSON(classStr), lvl, dispField, ctField
                    )
                    if mob then
                        local losAvailable, hasLOS = false, nil
                        local detectionAvailable, detected = false, nil
                        local okLOS, losValue = pcall(function()
                            return tes3.testLineOfSight({ reference1 = tes3.player, reference2 = ref })
                        end)
                        if okLOS and losValue ~= nil then
                            losAvailable, hasLOS = true, losValue == true
                        end
                        local okDetection, detectionValue = pcall(function()
                            return mob.isPlayerDetected
                        end)
                        if okDetection and detectionValue ~= nil then
                            detectionAvailable, detected = true, detectionValue == true
                        end
                        extraFields = extraFields .. string.format(
                            ', "line_of_sight": {"available": %s, "visible": %s, "source": "mwse_engine"}, "detection": {"available": %s, "detected": %s, "distance": %d, "source": "mwse_engine"}',
                            jsonBool(losAvailable), hasLOS == nil and "null" or jsonBool(hasLOS),
                            jsonBool(detectionAvailable), detected == nil and "null" or jsonBool(detected), dist
                        )
                    end
                end
            end
            table.insert(parts, string.format('{"id": "%s", "name": "%s", "type": "%s", "x": %d, "y": %d, "z": %d, "distance": %d, "proximity": "%s"%s}',
                escapeJSON(item.id), escapeJSON(displayName), escapeJSON(item.type), item.x, item.y, item.z, dist, prox, extraFields))
        end
    end
    return "[" .. table.concat(parts, ", ") .. "]"
end
function serializeTargetNPC(optionalRef)
    local ref = optionalRef or activeConversationNPC
    if not ref then return "null" end
    local obj = ref.object
    local mobile = ref.mobile
    if not obj then return "null" end
    local isNPC = (obj.objectType == tes3.objectType.npc)
    local creatureTypeStr = "Normal"
    if not isNPC then
        local rawCT = obj.type
        if rawCT == 1 then creatureTypeStr = "Daedra"
        elseif rawCT == 2 then creatureTypeStr = "Undead"
        elseif rawCT == 3 then creatureTypeStr = "Humanoid"
        end
    end
    local genderStr = isNPC and (obj.female and "female" or "male") or "creature"
    local raceStr = isNPC and (obj.race and obj.race.name or "Unknown") or "Creature"
    local classStr = isNPC and (obj.class and obj.class.name or "Commoner") or creatureTypeStr
    local factionStr = "None"
    local factionsArr = "[]"
    local dispVal = 50
    if isNPC then
        pcall(function()
            if obj.disposition ~= nil then dispVal = math.floor(obj.disposition) end
        end)
        if obj.faction then
            local factionObj = type(obj.faction) == "string" and tes3.getFaction(obj.faction) or obj.faction
            if factionObj then
                local rankIndex = obj.factionRank or 0
                local rankName = (factionObj.getRankName and factionObj:getRankName(rankIndex))
                    or (factionObj.ranks[rankIndex + 1] and factionObj.ranks[rankIndex + 1].name)
                    or "Member"
                factionStr = factionObj.name .. " (" .. rankName .. ")"
                factionsArr = string.format(
                    '[{"id": "%s", "name": "%s", "rank": %d, "rank_name": "%s"}]',
                    escapeJSON(factionObj.id or factionObj.name),
                    escapeJSON(factionObj.name or factionObj.id),
                    rankIndex + 1,
                    escapeJSON(rankName)
                )
            end
        end
    end
    local hpCur = (mobile and mobile.health) and math.floor(mobile.health.current or 0) or 100
    local hpBase = (mobile and mobile.health) and math.floor(mobile.health.base or 0) or 100
    local mpCur = (mobile and mobile.magicka) and math.floor(mobile.magicka.current or 0) or 100
    local mpBase = (mobile and mobile.magicka) and math.floor(mobile.magicka.base or 0) or 100
    local fpCur = (mobile and mobile.fatigue) and math.floor(mobile.fatigue.current or 0) or 100
    local fpBase = (mobile and mobile.fatigue) and math.floor(mobile.fatigue.base or 0) or 100
    local cellName = (ref.cell and ((ref.cell.name and ref.cell.name ~= "" and ref.cell.name) or ref.cell.id)) or "Unknown Cell"

    local attrs = {}
    local attrNames = { "Strength", "Intelligence", "Willpower", "Agility", "Speed", "Endurance", "Personality", "Luck" }
    if mobile and mobile.attributes then
        for i = 1, 8 do
            local val = math.floor(mobile.attributes[i].current)
            table.insert(attrs, string.format('"%s": %d', attrNames[i], val))
        end
    end
    local skillsList = {
        [0] = "Block", "Armorer", "Medium Armor", "Heavy Armor", "Blunt Weapon", "Long Blade", "Axe", "Spear", "Athletics",
        "Enchant", "Destruction", "Alteration", "Illusion", "Conjuration", "Mysticism", "Restoration", "Alchemy", "Unarmored",
        "Security", "Sneak", "Acrobatics", "Light Armor", "Short Blade", "Marksman", "Mercantile", "Speechcraft", "Hand-to-Hand"
    }
    local targetSkills = {}
    if isNPC and mobile and mobile.skills then
        for i = 0, 26 do
            local skillVal = math.floor(mobile.skills[i + 1].current)
            table.insert(targetSkills, string.format('"%s": %d', skillsList[i], skillVal))
        end
    end
    local invParts = {}
    local npcInv = getInventory(ref)
    if npcInv then
        for _, itemStack in pairs(npcInv) do
            local item = itemStack.object
            local count = math.abs(itemStack.count)
            if item.name and item.name ~= "" and item.canCarry ~= false then
                table.insert(invParts, string.format('{"id": "%s", "name": "%s", "count": %d}', escapeJSON(item.id), escapeJSON(item.name), count))
            end
        end
    end
    local powersJson, passivesJson, spellsJson = serializeActorMagicJSON(ref)
    return string.format([[
{
  "id": "%s",
  "name": "%s",
  "type": "%s",
  "entity_type": "%s",
  "creature_type": "%s",
  "race": "%s",
  "gender": "%s",
  "class": "%s",
  "cell": "%s",
  "disposition": %d,
  "faction": "%s",
  "factions": %s,
  "level": %d,
  "health": {"current": %d, "base": %d},
  "magicka": {"current": %d, "base": %d},
  "fatigue": {"current": %d, "base": %d},
  "attributes": {%s},
  "skills": {%s},
  "powers": %s,
  "passive_abilities": %s,
  "known_spells": %s,
  "inventory": [%s]
}
]],
        escapeJSON(ref.id or obj.id or ""),
        escapeJSON(getCleanNameForDisplay(ref)),
        isNPC and "NPC" or "Creature",
        isNPC and "NPC" or "Creature",
        escapeJSON(isNPC and "" or creatureTypeStr),
        escapeJSON(raceStr),
        genderStr,
        escapeJSON(classStr),
        escapeJSON(cellName),
        dispVal,
        escapeJSON(factionStr),
        factionsArr,
        math.floor(obj.level or 1),
        hpCur, hpBase, mpCur, mpBase, fpCur, fpBase,
        table.concat(attrs, ", "),
        table.concat(targetSkills, ", "),
        powersJson,
        passivesJson,
        spellsJson,
        table.concat(invParts, ", ")
    )
end
local function getEquippedItemsSet()
    local equipped = {}
    if tes3.player and tes3.player.object and tes3.player.object.equipment then
        for _, eqStack in pairs(tes3.player.object.equipment) do
            if eqStack and eqStack.object then
                equipped[eqStack.object.id] = eqStack.object.name
            end
        end
    end
    return equipped
end

local function checkEquipmentChanges()
    if not tes3.player then return end
    local currentEquipped = getEquippedItemsSet()
    
    if lastEquippedItems ~= nil then
        -- Find unequipped items
        for id, name in pairs(lastEquippedItems) do
            if not currentEquipped[id] then
                local eventText = string.format("%s unequipped %s.", tes3.player.object.name, name)
                mwse.log("[AI CORE HUB] Gear unequipped event (detected): %s", eventText)
                recordEvent(eventText)
            end
        end
        -- Find equipped items
        for id, name in pairs(currentEquipped) do
            if not lastEquippedItems[id] then
                local eventText = string.format("%s equipped %s.", tes3.player.object.name, name)
                mwse.log("[AI CORE HUB] Gear equipped event (detected): %s", eventText)
                recordEvent(eventText)
            end
        end
    end
    
    lastEquippedItems = currentEquipped
end

local function serializePlayerTelemetryJSON()
    local player = tes3.player
    local mobile = tes3.mobilePlayer
    if not player or not mobile then
        return '{"position":null,"facing":null,"water":{"available":false,"source":"mwse_player_cell"},"raycast":{"available":false,"source":"mwse_ray_test"}}'
    end

    local function numberJSON(value)
        local n = tonumber(value)
        return n and string.format("%.6f", n) or "null"
    end
    local function vectorJSON(value)
        if not value then return "null" end
        return string.format('{"x":%s,"y":%s,"z":%s}', numberJSON(value.x), numberJSON(value.y), numberJSON(value.z))
    end

    local position = player.position
    local eyeVector = nil
    pcall(function() eyeVector = tes3.getPlayerEyeVector() end)
    local cell = player.cell or tes3.getPlayerCell()
    local hasWater = nil
    local waterLevel = nil
    pcall(function()
        if cell then
            waterLevel = cell.waterLevel
            hasWater = waterLevel ~= nil
        end
    end)

    local rayAvailable = false
    local rayHit = nil
    local targetId = nil
    local targetName = nil
    pcall(function()
        local eyePosition = tes3.getPlayerEyePosition()
        local ray = tes3.rayTest({
            position = eyePosition,
            direction = eyeVector or { 0, 1, 0 },
            maxDistance = 450,
            root = tes3.game and tes3.game.worldRoot,
            ignore = { player },
        })
        rayAvailable = true
        local ref = ray and ray.reference
        rayHit = ref ~= nil
        if ref then
            targetId = tostring(ref.id or (ref.object and ref.object.id) or "")
            targetName = getCleanNameForDisplay(ref)
        end
    end)

    local waterJson = string.format(
        '{"available":%s,"has_water":%s,"level":%s,"is_swimming":%s,"submerged":%s,"source":"mwse_player_cell"}',
        cell and "true" or "false",
        hasWater == nil and "null" or (hasWater and "true" or "false"),
        numberJSON(waterLevel),
        mobile.isSwimming == nil and "null" or (mobile.isSwimming and "true" or "false"),
        mobile.underwater == nil and "null" or (mobile.underwater and "true" or "false")
    )
    local raycastJson = string.format(
        '{"available":%s,"hit":%s,"target_id":%s,"target_name":%s,"source":"mwse_ray_test"}',
        rayAvailable and "true" or "false",
        rayHit == nil and "null" or (rayHit and "true" or "false"),
        targetId and ('"' .. escapeJSON(targetId) .. '"') or "null",
        targetName and ('"' .. escapeJSON(targetName) .. '"') or "null"
    )
    return string.format(
        '{"position":%s,"facing":{"yaw":%s,"pitch":null,"vector":%s,"source":"mwse_player_orientation"},"water":%s,"raycast":%s}',
        vectorJSON(position), numberJSON(mobile.facing), vectorJSON(eyeVector), waterJson, raycastJson
    )
end

local function serializePlayerDataJSON(env)
    if not tes3.player or not tes3.mobilePlayer then return "{}" end
    local player = tes3.player
    local mobile = tes3.mobilePlayer
    local genderStr = player.object.female and "female" or "male"
    local raceName = (player.object.race and player.object.race.name) or "Unknown"
    local className = (player.object.class and player.object.class.name) or "Adventurer"
    local cellName = (env and env.cell) or "Unknown Cell"

    local attributes = {}
    local attrNames = { "Strength", "Intelligence", "Willpower", "Agility", "Speed", "Endurance", "Personality", "Luck" }
    for i = 1, 8 do
        local val = math.floor(mobile.attributes[i].current)
        table.insert(attributes, string.format('"%s": %d', attrNames[i], val))
    end
    local attrStr = "{" .. table.concat(attributes, ", ") .. "}"

    local skills = {}
    local skillNames = {
        [0] = "Block", "Armorer", "Medium Armor", "Heavy Armor", "Blunt Weapon", "Long Blade", "Axe", "Spear", "Athletics",
        "Enchant", "Destruction", "Alteration", "Illusion", "Conjuration", "Mysticism", "Restoration", "Alchemy", "Unarmored",
        "Security", "Sneak", "Acrobatics", "Light Armor", "Short Blade", "Marksman", "Mercantile", "Speechcraft", "Hand-to-Hand"
    }
    for i = 0, 26 do
        local skillVal = math.floor(mobile.skills[i + 1].current)
        table.insert(skills, string.format('"%s": %d', skillNames[i], skillVal))
    end
    local skillStr = "{" .. table.concat(skills, ", ") .. "}"

    local bounty = math.floor(mobile.bounty or 0)
    local reputation = math.floor(player.object.reputation or 0)
    local isSneaking = (mobile.isSneaking == true) and "true" or "false"
    local weatherStr = getMWSEWeather()
    local gameTimeStr = getMWSEGameTime()
    local curCellObj = tes3.getPlayerCell()
    local regionName = (curCellObj and curCellObj.region and (curCellObj.region.name or curCellObj.region.id)) or ""
    local powersJson, passivesJson, spellsJson = serializeActorMagicJSON(player)

    return string.format([[
{
  "name": "%s",
  "race": "%s",
  "gender": "%s",
  "class": "%s",
  "level": %d,
  "cell": "%s",
  "region": "%s",
  "bounty": %d,
  "reputation": %d,
  "is_sneaking": %s,
  "weather": "%s",
  "game_time": "%s",
  "health": {"current": %d, "base": %d},
  "magicka": {"current": %d, "base": %d},
  "fatigue": {"current": %d, "base": %d},
  "attributes": %s,
  "skills": %s,
  "factions": %s,
  "powers": %s,
  "passive_abilities": %s,
  "known_spells": %s,
  "equipped_gear": %s,
  "inventory": %s,
  "telemetry": %s
}]],
        escapeJSON(player.object.name or "Traveler"),
        escapeJSON(raceName),
        genderStr,
        escapeJSON(className),
        math.floor(player.object.level or 1),
        escapeJSON(cellName),
        escapeJSON(regionName),
        bounty,
        reputation,
        isSneaking,
        escapeJSON(weatherStr),
        escapeJSON(gameTimeStr),
        math.floor(mobile.health.current), math.floor(mobile.health.base),
        math.floor(mobile.magicka.current), math.floor(mobile.magicka.base),
        math.floor(mobile.fatigue.current), math.floor(mobile.fatigue.base),
        attrStr,
        skillStr,
        serializePlayerFactions(),
        powersJson,
        passivesJson,
        spellsJson,
        serializePlayerEquipment(),
        serializePlayerInventory(),
        serializePlayerTelemetryJSON()
    )
end

local function buildMWSEContextSnapshot()
    local env = scanEnvironment()
    local weatherStr = getMWSEWeather()
    local gameTimeStr = getMWSEGameTime()
    local playerJson = serializePlayerDataJSON(env)
    local nearbyJson = serializeNearbyEntities(env)
    local targetJson = serializeTargetNPC()
    return env, weatherStr, gameTimeStr, playerJson, nearbyJson, targetJson
end

-- ─── Faction changes ─────────────────────────────────────────────────────────
-- Joining, promotion, leaving and expulsion are announced as events and pushed at once, so
-- NPCs and the Control Panel know right away instead of on the next 6 s sync (2026-11-30).
function SX.factionSnapshot()
    local snap = {}
    for _, f in ipairs(getPlayerFactions()) do
        snap[f.id] = { name = f.name, rank = f.rank, rank_name = f.rank_name }
    end
    pcall(function()
        for fac in tes3.iterateObjects(tes3.objectType.faction) do
            if fac.playerExpelled then
                local id = fac.id or fac.name
                snap[id] = snap[id] or { name = fac.name }
                snap[id].expelled = true
            end
        end
    end)
    return snap
end

function SX.checkFactionChanges()
    if isSaveLoading or not tes3.player then return false end
    local ok, now = pcall(SX.factionSnapshot)
    if not ok or type(now) ~= "table" then return false end
    local prev = SX.factionsKnown
    SX.factionsKnown = now
    if not prev then return false end  -- first look after a load: nothing to announce
    local pName = tes3.player.object.name
    local changed = false
    for id, f in pairs(now) do
        local p = prev[id]
        if f.expelled and not (p and p.expelled) then
            recordEvent(string.format("%s was expelled from the %s.", pName, f.name or id)); changed = true
        elseif f.rank and not (p and p.rank) then
            recordEvent(string.format("%s joined the %s as %s.", pName, f.name or id, f.rank_name or "a member")); changed = true
        elseif f.rank and p and p.rank and f.rank > p.rank then
            recordEvent(string.format("%s was promoted to %s in the %s.", pName, f.rank_name or ("rank " .. f.rank), f.name or id)); changed = true
        elseif f.rank and p and p.rank and f.rank < p.rank then
            recordEvent(string.format("%s was demoted to %s in the %s.", pName, f.rank_name or ("rank " .. f.rank), f.name or id)); changed = true
        end
    end
    for id, p in pairs(prev) do
        if p.rank and not (now[id] and (now[id].rank or now[id].expelled)) then
            recordEvent(string.format("%s left the %s.", pName, p.name or id)); changed = true
        end
    end
    if changed then mwse.log("[AI CORE HUB] Player faction membership changed; pushing it now.") end
    return changed
end

-- ─── Character sheet + quest journal for the Control Panel ──────────────────
-- Everything the in-game stats menu shows (race, class, birthsign, level progress,
-- attributes, major/minor/misc skills, modded skills, factions), plus magic as the game
-- applies it: active effects with their source (ability, birthsign, equipment, potion,
-- spell), every equipped enchantment with its charge, and the vanilla quest journal.
-- Written beside environment.json every 6 s when it changed (2026-11-30).
SX.SPEC_NAMES = { [0] = "Combat", [1] = "Magic", [2] = "Stealth" }
SX.ENCH_TYPES = { [0] = "Cast once", [1] = "Cast when strikes", [2] = "Cast when used", [3] = "Constant effect" }
SX.RANGES = { [0] = "Self", [1] = "Touch", [2] = "Target" }
SX.ATTRS = { "Strength", "Intelligence", "Willpower", "Agility", "Speed", "Endurance", "Personality", "Luck" }
SX.SPELL_KINDS = { [0] = "Spell", [1] = "Ability", [2] = "Blight", [3] = "Disease", [4] = "Curse", [5] = "Power" }

function SX.T(s)
    if s == nil then return nil end
    local ok, out = pcall(fromGameText, tostring(s))
    return ok and out or tostring(s)
end

function SX.effectName(effectId, attrId, skillId)
    local eff = tes3.getMagicEffect(effectId)
    local name = (eff and eff.name) or ("Effect " .. tostring(effectId))
    if attrId and attrId >= 0 and SX.ATTRS[attrId + 1] and name:find("Attribute") then
        name = name:gsub("Attribute", SX.ATTRS[attrId + 1])
    end
    if skillId and skillId >= 0 and name:find("Skill") then
        local okS, sName = pcall(tes3.getSkillName, skillId)
        if okS and sName then name = name:gsub("Skill", sName) end
    end
    return SX.T(name), eff and eff.icon or nil
end

-- Readable effect list for a spell/enchantment/potion: "Fortify Strength 10 pts for 30 s on Self".
function SX.effectList(effects, constant)
    local out = {}
    for i = 1, 8 do
        local e = effects and effects[i]
        if e and e.id and e.id >= 0 then
            local name, icon = SX.effectName(e.id, e.attribute, e.skill)
            local mag = ""
            if (e.max or 0) > 0 then
                mag = (e.min == e.max) and string.format(" %d pts", e.min) or string.format(" %d-%d pts", e.min or 0, e.max)
            end
            local dur = ((not constant) and (e.duration or 0) > 1) and string.format(" for %d s", e.duration) or ""
            local area = ((e.radius or 0) > 0) and string.format(" in %d ft", e.radius) or ""
            local range = SX.RANGES[e.rangeType or 0] or ""
            table.insert(out, { name = name, icon = icon, text = name .. mag .. dur .. area .. (constant and "" or (" on " .. range)) })
        end
    end
    return out
end

function SX.buildQuests()
    local byName, order = {}, {}
    pcall(function()
        -- NI::IteratedList, iterated with ipairs as in MWSE's own core tests.
        for _, dlg in ipairs(tes3.dataHandler.nonDynamicData.dialogues) do
            if dlg.type == tes3.dialogueType.journal and (dlg.journalIndex or 0) > 0 then
                local qname, text, finished = nil, nil, false
                pcall(function() qname = dlg:loadQuestName() end)
                pcall(function()
                    local info = dlg:getJournalInfo()
                    if info then
                        text = info.text
                        finished = info.isQuestFinished == true
                    end
                end)
                qname = SX.T((qname and qname ~= "") and qname or dlg.id)
                local q = byName[qname]
                if not q then
                    q = { name = qname, ids = {}, entries = {}, finished = false }
                    byName[qname] = q
                    table.insert(order, q)
                end
                table.insert(q.ids, dlg.id)
                if text and text ~= "" then
                    local clean = SX.T(text):gsub("[@#]", ""):gsub("%s+", " ")
                    table.insert(q.entries, { topic = dlg.id, stage = dlg.journalIndex, text = clean:sub(1, 600) })
                end
                if finished then q.finished = true end
            end
        end
    end)
    for _, q in ipairs(order) do
        q.status = q.finished and "completed" or "active"
        q.latest = (q.entries[#q.entries] and q.entries[#q.entries].text) or ""
    end
    return order
end

-- Quest text can come off disk, so the list is rebuilt only after a journal update
-- (SX.questsDirty) or every two minutes.
function SX.cachedQuests()
    local now = socket.gettime()
    if SX.questsDirty or not SX.questsCache or (now - (SX.questsAt or 0)) > 120 then
        SX.questsDirty = false
        SX.questsAt = now
        local ok, list = pcall(SX.buildQuests)
        if ok and type(list) == "table" then
            if #list == 0 then
                pcall(function()
                    for _, q in ipairs(tes3.worldController.quests) do
                        table.insert(list, { name = SX.T(q.id), status = q.isFinished and "completed" or "active",
                            finished = q.isFinished == true, entries = {}, latest = "" })
                    end
                end)
            end
            SX.questsCache = list
        end
    end
    return SX.questsCache or {}
end

function SX.buildCharacterSheet()
    local mp, pl = tes3.mobilePlayer, tes3.player
    if not (mp and pl) then return nil end
    local obj = pl.object
    local sheet = {
        engine = "mwse", version = "4.2", updated = os.time(),
        name = SX.T(obj.name), level = obj.level, level_progress = mp.levelUpProgress,
        race = SX.T(obj.race and obj.race.name), gender = obj.female and "Female" or "Male",
        bounty = math.floor(mp.bounty or 0), reputation = math.floor(obj.reputation or 0),
        health = { current = math.floor(mp.health.current), base = math.floor(mp.health.base) },
        magicka = { current = math.floor(mp.magicka.current), base = math.floor(mp.magicka.base) },
        fatigue = { current = math.floor(mp.fatigue.current), base = math.floor(mp.fatigue.base) },
        attributes = {}, skills = {}, modded_skills = {}, factions = {},
        active_effects = {}, enchantments = {}, spells = {}, powers = {}, abilities = {},
        quests = SX.cachedQuests(),
        sentient = {
            listening = not SX.ambientOff, mic_open = micToggleActive == true,
            talking_to = activeConversationNPC and SX.T(getCleanNameForDisplay(activeConversationNPC)) or nil,
            offer = SX.hasOffer() and SX.offerText() or nil,
        },
    }
    local cls = obj.class
    local groupOf = {}
    if cls then
        sheet.class = { name = SX.T(cls.name), specialization = SX.SPEC_NAMES[cls.specialization] or "", major = {}, minor = {} }
        pcall(function() for _, sid in ipairs(cls.majorSkills) do groupOf[sid] = "major"; table.insert(sheet.class.major, tes3.getSkillName(sid)) end end)
        pcall(function() for _, sid in ipairs(cls.minorSkills) do groupOf[sid] = "minor"; table.insert(sheet.class.minor, tes3.getSkillName(sid)) end end)
    end
    pcall(function()
        local bs = mp.birthsign
        if bs then
            sheet.birthsign = { name = SX.T(bs.name), description = SX.T(bs.description), texture = bs.texturePath }
        end
    end)
    for i = 1, 8 do
        local st = mp.attributes[i]
        table.insert(sheet.attributes, { id = SX.ATTRS[i]:lower(), name = SX.ATTRS[i],
            base = math.floor(st.base), current = math.floor(st.current) })
    end
    for i = 0, 26 do
        local st = mp.skills[i + 1]
        local sk = tes3.getSkill(i)
        table.insert(sheet.skills, {
            id = i, name = SX.T(sk and sk.name or tes3.getSkillName(i)),
            base = math.floor(st.base), current = math.floor(st.current),
            progress = math.floor(st.progress or 0),
            group = groupOf[i] or "misc", icon = sk and sk.iconPath or nil,
            governing = sk and SX.ATTRS[(sk.attribute or -1) + 1] or nil,
        })
    end
    -- Skills added by mods through the Skills Module (new and old APIs), when installed.
    pcall(function()
        local sm = include("SkillsModule")
        if sm and sm.getSkills then
            for id, s in pairs(sm.getSkills()) do
                table.insert(sheet.modded_skills, { id = tostring(id), name = SX.T(s.name or id),
                    current = math.floor(tonumber(s.current or s.value or s.base or 0) or 0),
                    base = math.floor(tonumber(s.base or s.value or 0) or 0), icon = s.icon })
            end
        end
    end)
    if #sheet.modded_skills == 0 then
        pcall(function()
            local om = include("OtherSkills.skillModule")
            if om and om.skills then
                for id, s in pairs(om.skills) do
                    table.insert(sheet.modded_skills, { id = tostring(id), name = SX.T(s.name or id),
                        current = math.floor(tonumber(s.value or 0) or 0), base = math.floor(tonumber(s.value or 0) or 0), icon = s.icon })
                end
            end
        end)
    end
    for _, f in ipairs(getPlayerFactions()) do
        table.insert(sheet.factions, { id = f.id, name = SX.T(f.name), rank = f.rank, rank_name = SX.T(f.rank_name), reputation = f.reputation })
    end
    pcall(function()
        for fac in tes3.iterateObjects(tes3.objectType.faction) do
            if fac.playerExpelled then
                table.insert(sheet.factions, { id = fac.id, name = SX.T(fac.name), expelled = true })
            end
        end
    end)
    -- Spells, powers and abilities, with where they come from.
    local fromRace, fromSign = {}, {}
    -- tes3spellList iterates through its .iterator (TES3SpellListLua.cpp).
    pcall(function() for sp in tes3.iterate(obj.race.abilities.iterator) do fromRace[sp.id] = true end end)
    pcall(function() for sp in tes3.iterate(mp.birthsign.spells.iterator) do fromSign[sp.id] = true end end)
    pcall(function()
        local all = tes3.getSpells({ target = pl, getActorSpells = true, getRaceSpells = true, getBirthsignSpells = true })
        local seen = {}
        for _, sp in ipairs(all or {}) do
            if sp and sp.id and not seen[sp.id] then
                seen[sp.id] = true
                local kind = SX.SPELL_KINDS[sp.castType] or "Spell"
                local constant = (sp.castType == tes3.spellType.ability or sp.castType == tes3.spellType.disease
                    or sp.castType == tes3.spellType.blight or sp.castType == tes3.spellType.curse)
                local effects = SX.effectList(sp.effects, constant)
                local entry = { id = sp.id, name = SX.T(sp.name or sp.id), kind = kind,
                    cost = math.floor(sp.magickaCost or 0), effects = effects,
                    icon = effects[1] and effects[1].icon or nil,
                    source = fromRace[sp.id] and "Race" or (fromSign[sp.id] and "Birthsign" or "Learned") }
                if sp.castType == tes3.spellType.power then table.insert(sheet.powers, entry)
                elseif sp.castType == tes3.spellType.spell then table.insert(sheet.spells, entry)
                else table.insert(sheet.abilities, entry) end
            end
        end
    end)
    -- Equipment enchantments: what each worn item does, and how much charge is left.
    pcall(function()
        for _, stack in pairs(obj.equipment) do
            local item = stack.object
            local ench = item and item.enchantment
            if ench then
                local constant = ench.castType == tes3.enchantmentType.constant
                table.insert(sheet.enchantments, {
                    item = SX.T(item.name), item_id = item.id, icon = item.icon,
                    type = SX.ENCH_TYPES[ench.castType] or "Enchantment", constant = constant,
                    charge = stack.itemData and stack.itemData.charge and math.floor(stack.itemData.charge) or nil,
                    max_charge = math.floor(ench.maxCharge or 0), cost = math.floor(ench.chargeCost or 0),
                    effects = SX.effectList(ench.effects, constant),
                })
            end
        end
    end)
    -- Active effects exactly as the game applies them right now.
    pcall(function()
        for _, ame in ipairs(mp:getActiveMagicEffects() or {}) do
            local inst = ame.instance
            local src = inst and inst.source
            local srcName, srcKind = "Unknown", "Spell"
            if inst then
                if inst.sourceType == tes3.magicSourceType.enchantment then
                    srcName = SX.T((inst.item and inst.item.name) or (src and src.id) or "Enchanted item")
                    srcKind = (src and src.castType == tes3.enchantmentType.constant) and "Equipment" or "Enchantment"
                elseif inst.sourceType == tes3.magicSourceType.alchemy then
                    srcName, srcKind = SX.T(src and src.name or "Potion"), "Potion"
                else
                    srcName = SX.T(src and (src.name or src.id) or "Spell")
                    local ct = src and src.castType
                    srcKind = SX.SPELL_KINDS[ct] or "Spell"
                    if ct == tes3.spellType.ability then
                        srcKind = fromSign[src.id] and "Birthsign" or (fromRace[src.id] and "Race" or "Ability")
                    end
                end
            end
            local name, icon = SX.effectName(ame.effectId, ame.attributeId, ame.skillId)
            local left = nil
            local dur = ame.duration or 0
            if dur > 1 and ame.effectInstance then left = math.max(0, math.floor(dur - (ame.effectInstance.timeActive or 0))) end
            table.insert(sheet.active_effects, { name = name, icon = icon, magnitude = math.floor(ame.magnitude or 0),
                duration = (dur > 1) and math.floor(dur) or nil, remaining = left, source = srcName, source_kind = srcKind })
        end
    end)
    return sheet
end

function SX.cleanJSON(v, depth)
    if (depth or 0) > 12 or v == nil then return nil end
    local t = type(v)
    if t == "string" or t == "boolean" then return v end
    if t == "number" then
        if v ~= v or v == math.huge or v == -math.huge then return 0 end
        return v
    end
    if t == "table" then
        local out = {}
        local n = #v
        if n > 0 then
            for i = 1, n do
                local cv = SX.cleanJSON(v[i], (depth or 0) + 1)
                if cv ~= nil then out[#out + 1] = cv end
            end
        else
            for k, val in pairs(v) do
                if type(k) == "string" or type(k) == "number" then
                    local cv = SX.cleanJSON(val, (depth or 0) + 1)
                    if cv ~= nil then out[tostring(k)] = cv end
                end
            end
        end
        return out
    end
    local num = tonumber(v)
    if num then return num end
    local okS, s = pcall(tostring, v)
    return okS and s or nil
end

function SX.writeCharacterSheet(force)
    local now = socket.gettime()
    if (not force) and (SX.sheetWorld == currentWorldId) and (now - (SX.sheetAt or 0)) < 6 then return end
    SX.sheetAt = now
    if not currentWorldId or currentWorldId == "" or currentWorldId == "default" then return end
    local ok, sheet = pcall(SX.buildCharacterSheet)
    if not ok or not sheet then
        if not ok then mwse.log("[AI CORE HUB] Character sheet failed: %s", tostring(sheet)) end
        return
    end
    sheet.updated = nil
    local clean = SX.cleanJSON(sheet, 0)
    local okJ, text, errJ = pcall(json.encode, clean)
    if not okJ or not text then
        mwse.log("[AI CORE WARNING] Character sheet JSON encode failed: %s", tostring(errJ or text))
        return
    end
    if text == SX.sheetText and SX.sheetWorld == currentWorldId then return end
    SX.sheetText = text
    SX.sheetWorld = currentWorldId
    local safeWorld = tostring(currentWorldId):gsub("[^%w_]", "_")
    local dir = string.format("Data Files/scripts/sentient_morrowind/worlds/%s", safeWorld)
    ensureDirectoryPath(dir)
    local f = io.open(dir .. "/character_sheet.json", "w")
    if f then f:write(text); f:close() end
end

function writeEnvironmentJSON(pushToDaemon)
    if not tes3.player or not tes3.mobilePlayer then return end
    if not currentWorldId or currentWorldId == "" or currentWorldId == "default" then return end
    if SX.checkFactionChanges() then pushToDaemon = true end
    pcall(SX.writeCharacterSheet, pushToDaemon == true)
    checkEquipmentChanges()
    local env, weatherStr, gameTimeStr, playerJson, nearbyJson, targetJson = buildMWSEContextSnapshot()
    local jsonStr = string.format([[
{
  "active_cell": "%s",
  "weather": "%s",
  "game_time": "%s",
  "player": %s,
  "nearby_entities": %s,
  "target": %s,
  "custom_mod_info": "%s"
}
]],
        escapeJSON(env.cell),
        escapeJSON(weatherStr),
        escapeJSON(gameTimeStr),
        playerJson,
        nearbyJson,
        targetJson,
        escapeJSON(customModInfoText)
    )
    local safeWorld = tostring(currentWorldId or "world_Traveler"):gsub("[^%w_]", "_")
    local dir = string.format("Data Files/scripts/sentient_morrowind/worlds/%s", safeWorld)
    ensureDirectoryPath(dir)
    local path = dir .. "/environment.json"
    local f = io.open(path, "w")
    if f then
        f:write(jsonStr)
        f:close()
    else
        mwse.log("[AI CORE ERROR] Failed to write environment.json!")
    end

    local now = socket.gettime()
    if pushToDaemon == true or (now - lastEnvSyncPushAt >= 6.0) then
        lastEnvSyncPushAt = now
        local syncPayload = string.format(
            '{"command":"sync_environment","world_id":"%s","active_cell":"%s","weather":"%s","game_time":"%s","player_data":%s,"nearby_entities":%s,"target_data":%s}',
            escapeJSON(currentWorldId),
            escapeJSON(env.cell),
            escapeJSON(weatherStr),
            escapeJSON(gameTimeStr),
            playerJson,
            nearbyJson,
            targetJson
        )
        enqueuePayload(syncPayload)
    end
end
function startEnvironmentTimer()
    if environmentTimer then
        environmentTimer:cancel()
    end
    environmentTimer = timer.start({
        duration = 6.0,
        iterations = -1,
        type = timer.real,
        callback = function()
            loadCustomModInfo()
            writeEnvironmentJSON(true)
        end
    })
    mwse.log("[AI CORE HUB] Environment autosave timer started.")
    writeEnvironmentJSON(false)
end
local activeContainer = nil
local playerSnapshot = {}
local function snapshotInventory(ref)
    local snap = {}
    local inv = getInventory(ref)
    if inv then
        for _, itemStack in pairs(inv) do
            local item = itemStack.object
            if item then
                local count = math.abs(itemStack.count)
                snap[item.id] = { name = item.name, count = count }
            end
        end
    end
    return snap
end
local function sendSyncRequest(payload)
    local client = socket.tcp()
    client:settimeout(2.0)
    local success, err = client:connect("127.0.0.1", 50007)
    if not success then
        mwse.log("[AI CORE ERROR] Sync connection failed: " .. tostring(err))
        client:close()
        return nil
    end
    client:send(tostring(#payload) .. "\n" .. payload)
    
    local lenStr = ""
    while true do
        local char, readErr = client:receive(1)
        if char == "\n" then
            break
        elseif char then
            lenStr = lenStr .. char
        else
            mwse.log("[AI CORE ERROR] Sync receive length failed: " .. tostring(readErr))
            client:close()
            return nil
        end
    end
    
    local length = tonumber(lenStr)
    if not length then
        client:close()
        return nil
    end
    
    local response, readErr = client:receive(length)
    client:close()
    if not response then
        mwse.log("[AI CORE ERROR] Sync receive body failed: " .. tostring(readErr))
        return nil
    end
    return response
end



local SUB_BLOCK_ID = tes3ui.registerID("Sentient_Subtitle_Block")
local SUB_LABEL_ID = tes3ui.registerID("Sentient_Subtitle_Label")

local function isLivingNPCOrCreature(ref)
    if not ref or ref == tes3.player then return false end
    local ok, object = pcall(function() return ref.object end)
    if not ok or not object then return false end
    local ot = object.objectType
    if ot ~= tes3.objectType.npc and ot ~= tes3.objectType.creature then return false end
    local mobile = ref.mobile
    return mobile ~= nil and not mobile.isDead
end

-- How far a conversation partner can drift before the mod lets go of them.
local MWSE_CONVERSATION_RANGE = 1400
-- Queued lines from a speaker farther than this (or in another cell) are dropped, never voiced.
local MWSE_SPEAKER_RANGE = 3000

-- True when `ref` is in the same space as the player. Every interior uses its own local
-- coordinates, so raw distance can call an NPC in a different interior "close". Compare
-- cells first; distance only means something once both share a cell or are both outside.
local function sharesPlayerSpaceMWSE(ref)
    local ok, shares = pcall(function()
        local pCell = tes3.player and tes3.player.cell
        local rCell = ref.cell
        if not pCell or not rCell then return false end
        local pOutside, rOutside = (not pCell.isInterior), (not rCell.isInterior)
        if pOutside or rOutside then return pOutside and rOutside end
        return rCell == pCell or (rCell.id ~= nil and rCell.id == pCell.id)
    end)
    return ok and shares == true
end

-- Alive, in the player's cell (or both outside), and within maxDist units.
local function isActorWithPlayerMWSE(ref, maxDist)
    if not isLivingNPCOrCreature(ref) or not sharesPlayerSpaceMWSE(ref) then return false end
    local ok, d = pcall(function() return ref.position:distance(tes3.player.position) end)
    return ok and d <= (maxDist or MWSE_CONVERSATION_RANGE)
end

-- True when the player could plausibly hear `ref` talk: same space, within range, and either
-- in line of sight or close enough to hear through a doorway or around a corner.
function SX.canHear(ref, range)
    if not isActorWithPlayerMWSE(ref, range or SX.HEAR_RANGE) then return false end
    local d = ref.position:distance(tes3.player.position)
    if d <= 350 then return true end
    local ok, vis = pcall(function()
        return tes3.testLineOfSight({ reference1 = tes3.player, reference2 = ref })
    end)
    return (not ok) or vis == true
end

-- Angle-weighted distance from the player: NPCs in front of the player score lower (better)
-- than NPCs at the side, and NPCs behind the player score much worse.
function SX.facingScore(ref)
    local pPos = tes3.player.position
    local d = ref.position:distance(pPos)
    local okF, fwd = pcall(function() return tes3.getPlayerEyeVector() end)
    if not okF or not fwd or d < 1 then return d end
    local dx, dy = ref.position.x - pPos.x, ref.position.y - pPos.y
    local len = math.sqrt(dx * dx + dy * dy)
    local flen = math.sqrt(fwd.x * fwd.x + fwd.y * fwd.y)
    if len < 1 or flen < 0.001 then return d end
    local cosA = (dx * fwd.x + dy * fwd.y) / (len * flen)
    return d * (1.0 + 1.6 * (1.0 - cosA))
end

-- Speaker range at playback: the conversation partner may follow the player around; anyone
-- else (barks, overheard scenes) must still be within hearing distance when the line plays.
function SX.lineAudible(cand, partner)
    if cand.isPlayer or (not cand.actorRef) or cand.actorRef == tes3.player then return true end
    if partner and cand.actorRef == partner then
        return isActorWithPlayerMWSE(cand.actorRef, MWSE_CONVERSATION_RANGE)
    end
    return isActorWithPlayerMWSE(cand.actorRef, SX.HEAR_RANGE + 250)
end

local function findNearbyActorByNameOrId(nameOrId)
    if not nameOrId or nameOrId == "" then return nil end
    local targetLower = tostring(nameOrId):lower()
    local matched = nil
    SX.forEachSpaceRef(function(ref)
        if isLivingNPCOrCreature(ref) then
            local rId = (ref.id or (ref.object and ref.object.id) or ""):lower()
            local rName = (getCleanNameForDisplay(ref) or ""):lower()
            local baseName = (ref.object and ref.object.name or ""):lower()
            if rId == targetLower or rName == targetLower or baseName == targetLower then
                matched = ref
                return false
            end
        end
    end)
    return matched
end

local STATUS_LABEL_ID = tes3ui.registerID("Sentient_StatusLabel")
SX.statusBlockId = tes3ui.registerID("Sentient_StatusBlock")
SX.statusMenuId = tes3ui.registerID("MenuMulti")

local function destroyMWSEStatusIcon()
    SX.statusVisibleKey = nil
    local multi = tes3ui.findMenu(SX.statusMenuId)
    local block = multi and multi:findChild(SX.statusBlockId)
    if block then
        block:destroy()
        multi:updateLayout()
    end
end

function SX.statusText(now)
    if SX.statusError and now < (SX.statusErrorUntil or 0) then
        return SX.statusError, "error"
    end
    if micRecording then
        if micReadyMWSE then return "Listening", "mic" end
        return "Starting microphone...", "pending"
    end
    if isThinking and SX.statusForeground then
        return SX.statusPhase == "voicing" and "Voicing..." or "Thinking...", "pending"
    end
    if SX.statusNotice and now < (SX.statusNoticeUntil or 0) then
        return SX.statusNotice, "pending"
    end
end

function SX.setStatusNotice(message)
    SX.statusNotice = message
    SX.statusNoticeUntil = socket.gettime() + 2.5
end

function SX.recordStatusError(message, quiet)
    local clean = tostring(message or "Dialogue failed"):gsub("[%c]+", " ")
    mwse.log("[Sentient status] %s", clean)
    if quiet then return end
    local now = socket.gettime()
    if SX.statusError == clean and now - (SX.statusErrorAt or 0) < 10 then return end
    SX.statusError = clean
    SX.statusErrorAt = now
    SX.statusErrorUntil = now + 4.5
end

function SX.responseStatusError(response)
    if response.status == "provider_unavailable" then return "AI provider unavailable" end
    if response.status == "voice_loading" then return "NPC voices are loading" end
    if response.status ~= "error" then return nil end
    local reasons = {
        empty_reply = "AI returned no reply",
        no_usable_lines = "AI returned no usable lines",
        interlude_voice_failed = "NPC voice generation failed",
        invalid_interlude_reply = "AI returned an invalid bark",
        invalid_interlude_count = "AI did not return three bark replies",
        world_engine_failed = "Dialogue world data failed",
        dm_director_failed = "Dialogue director failed",
    }
    return reasons[response.reason] or "Dialogue request failed"
end

local function updateMWSEStatusIcon()
    local multi = tes3ui.findMenu(SX.statusMenuId)
    local text, kind = SX.statusText(socket.gettime())
    if not multi or not text or tes3.menuMode() then
        if SX.statusVisibleKey then destroyMWSEStatusIcon() end
        return
    end
    local key = kind .. "|" .. text
    if SX.statusVisibleKey == key and multi:findChild(SX.statusBlockId) then return end
    local ok, err = pcall(function()
        destroyMWSEStatusIcon()
        local block = multi:createRect({ id = SX.statusBlockId, color = { 0.05, 0.04, 0.03 } })
        block.alpha = 0.68
        block.autoWidth = true
        block.autoHeight = true
        block.paddingLeft = 10
        block.paddingRight = 10
        block.paddingTop = 4
        block.paddingBottom = 4
        block.absolutePosAlignX = 0.5
        block.absolutePosAlignY = 0.56
        block.consumeMouseEvents = false
        local label = block:createLabel({ id = STATUS_LABEL_ID, text = text })
        label.consumeMouseEvents = false
        label.color = kind == "error" and { 1.0, 0.63, 0.47 }
            or (kind == "mic" and { 0.69, 0.95, 0.72 } or { 0.96, 0.85, 0.62 })
        multi:updateLayout()
        SX.statusVisibleKey = key
    end)
    if not ok and not SX.statusLayoutReported then
        SX.statusLayoutReported = true
        mwse.log("[Sentient status ERROR] Failed to render indicator: %s", tostring(err))
    end
end

local function destroySubtitle()
    if activeSubtitleVisible and SX.lastSubtitleHadNpcVoice then
        SX.micEarliestCapture = socket.gettime() + 0.45
    end
    SX.lastSubtitleHadNpcVoice = false
    activeSubtitleVisible = false
    activeSubtitleNoStage = false
    local multi = tes3ui.findMenu(tes3ui.registerID("MenuMulti"))
    if multi then
        local existing = multi:findChild(SUB_BLOCK_ID)
        if existing then
            existing:destroy()
            multi:updateLayout()
        end
    end
end

local function wrapMWSESubtitleLines(fullText, maxCols)
    local out = {}
    local limit = maxCols or 76
    for para in (tostring(fullText) .. "\n"):gmatch("([^\r\n]*)\r?\n") do
        if para == "" then
            table.insert(out, "")
        else
            local cur = ""
            for word in para:gmatch("%S+") do
                if cur == "" then
                    cur = word
                elseif #cur + 1 + #word <= limit then
                    cur = cur .. " " .. word
                else
                    table.insert(out, cur)
                    cur = word
                end
            end
            if cur ~= "" then table.insert(out, cur) end
        end
    end
    if #out == 0 then table.insert(out, tostring(fullText)) end
    return out
end

local function renderSubtitle(speaker, text, isPlayer)
    destroySubtitle()
    -- Convert to the game's codepage so non-English (e.g. Cyrillic) replies display correctly.
    local line = toGameText(tostring(speaker or "NPC") .. ": " .. tostring(text or ""))
    local multi = tes3ui.findMenu(tes3ui.registerID("MenuMulti"))
    if not multi then error("cannot display subtitle: Morrowind HUD is missing", 0) end
    local block = multi:createRect({ id = SUB_BLOCK_ID, color = { 0.0, 0.0, 0.0 } })
    block.alpha = 0.58
    block.autoWidth = true
    block.autoHeight = true
    block.paddingLeft = 14
    block.paddingRight = 14
    block.paddingTop = 7
    block.paddingBottom = 7
    block.absolutePosAlignX = 0.5
    block.absolutePosAlignY = 0.86
    block.flowDirection = "top_to_bottom"
    block.childAlignX = 0.5
    block.consumeMouseEvents = false
    local textCol = isPlayer and { 0.96, 0.84, 0.45 } or { 0.95, 0.90, 0.78 }
    local wrappedLines = wrapMWSESubtitleLines(line, 76)
    for i, wLine in ipairs(wrappedLines) do
        local lbl = block:createLabel({
            id = (i == 1) and SUB_LABEL_ID or nil,
            text = wLine,
        })
        lbl.color = textCol
        lbl.consumeMouseEvents = false
    end
    block:updateLayout()
    multi:updateLayout()
    activeSubtitleVisible = true
end

-- References that are voicing a Sentient line right now. Clearing the subtitle queue must
-- also stop these, or the old audio keeps playing under the next speaker's subtitle
-- (the Mages Guild "voice doesn't match the subtitles" chaos, 2026-11-30).
-- tes3.removeSound with only a reference walks the engine's sound and temporary-voiceover
-- lists for that reference and resets lip sync (DataHandler::removeSound 0x48C0D0,
-- Morrowind 1.6.1820, functions_index high).
function SX.stopVoices()
    for ref, _ in pairs(SX.voicedRefs) do
        pcall(function() tes3.removeSound({ reference = ref }) end)
    end
    SX.voicedRefs = {}
end

-- Lip sync. Morrowind.exe builds lip data only for MP3 voices under a "\Vo\" folder
-- (AudioController::loadSoundFile 0x401DB0, a peak per 1152-sample frame); a WAV gets none and
-- GetSoundBufferLipSyncLevel (0x402EC0) returns a flat 0.5, so the mouth hangs half open.
-- The daemon writes a vanilla-format MP3 twin of each slot (Sound\Vo\sentient\voice_slot_NN.mp3).
-- Play it when it is at least as new as the slot's WAV; an older twin belongs to an earlier line.
function SX.lipVoicePath(relPath)
    local stem = relPath:match("^sentient_voice\\generated\\(voice_slot_%d+)%.wav$")
    local ok, lfs = pcall(require, "lfs")
    if not (stem and ok and lfs and lfs.attributes) then return relPath end
    local twin = "Vo\\sentient\\" .. stem .. ".mp3"
    local mp3 = lfs.attributes("Data Files\\Sound\\" .. twin, "modification")
    local wav = lfs.attributes("Data Files\\Sound\\" .. relPath, "modification")
    if mp3 and wav and mp3 >= wav then return twin end
    return relPath
end

-- In-game evidence for the lip fix: MWSE.log gets the range of the engine's lip level over the
-- first two seconds of each line (the old frozen mouth read a flat 0.50).
function SX.logLipLevels(ref, path)
    local lo, hi, n, ticks = 1, 0, 0, 0
    timer.start({ type = timer.real, duration = 0.1, iterations = 20, callback = function()
        ticks = ticks + 1
        local ok, lvl = pcall(function() return ref.animationData.lipsyncLevel end)
        if ok and type(lvl) == "number" and lvl >= 0 then
            n = n + 1
            if lvl < lo then lo = lvl end
            if lvl > hi then hi = lvl end
        end
        if ticks == 20 then
            mwse.log("[Sentient] lip sync %s: speaking in %d of 20 samples, level %.2f-%.2f",
                path, n, n > 0 and lo or 0, n > 0 and hi or 0)
        end
    end })
end

local function playMWSEVoice(speakerRef, audioFile)
    if not audioFile or audioFile == "" then return end
    local relPath = audioFile:gsub("^Sound[/\\]", ""):gsub("^sound[/\\]", ""):gsub("/", "\\")
    relPath = SX.lipVoicePath(relPath)
    if not speakerRef then error("cannot play voice: no speaker for " .. relPath, 0) end
    local params = { reference = speakerRef, soundPath = relPath }
    local result
    if speakerRef == tes3.player then
        result = tes3.playSound(params)
    else
        result = tes3.say(params)
    end
    if result == false then error("engine rejected voice " .. relPath, 0) end
    SX.voicedRefs[speakerRef] = true
    if speakerRef ~= tes3.player then
        SX.lastSubtitleHadNpcVoice = true
        local ok, err = pcall(SX.logLipLevels, speakerRef, relPath)
        if not ok then mwse.log("[Sentient lip-sync ERROR] %s: %s", relPath, tostring(err)) end
    end
end

local lastHeardMWSEActor = nil
local streamedSentenceCount = 0
-- continuousMWSEListen is declared at the top of the file (the status icon reads it earlier).
local nextListenContinueAt = 0
local listenSceneRound = 0

-- Temporary travel belongs only to ordinary wanderers, never a quest route.
SX.meet = {}
SX.staged = {}

-- One physical readiness check for both route arrival and radiant playback.
function SX.meetGroupPosition(ref, anchor)
    return ref and anchor and ref.cell == anchor.cell
        and math.abs(ref.position.z - anchor.position.z) <= 80
        and (ref.position - anchor.position):length() <= 300
end

function SX.atMeetDestination(ref, walk, anchor)
    return (ref.position - walk.dest):length() <= 48
        and (not anchor or SX.meetGroupPosition(ref, anchor))
end

function SX.meetDestination(ref, anchor, crowd, gap, dist, avoid)
    if not anchor or not ref.cell or ref.cell ~= anchor.cell or dist <= 1 then return end
    local center = anchor.position
    local wanted = center + gap * (155 / dist)
    local barriers = SX.castClosedDoors and SX.castClosedDoors(ref.cell, ref.position, dist + 300) or {}
    local function freeSpot(pos)
        if avoid and (pos - avoid):length() < 55 then return false end
        -- Keep automatic meeting spots in the existing playback envelope where
        -- a choice exists, without moving the anchor or increasing hearing range.
        local gather = SX.radiantGather
        if gather and gather.refs and anchor == gather.refs[1] and tes3.player
           and sharesPlayerSpaceMWSE(anchor) and (pos - tes3.player.position):length() > SX.HEAR_RANGE + 250 then
            return false
        end
        for _, member in ipairs(crowd or {}) do
            if member ~= ref then
                local pending = SX.meet[member]
                local occupied = pending and not pending.returning and pending.dest or member.position
                if occupied and (occupied - pos):length() < 100 then return false end
            end
        end
        return not (SX.castDoorSeparates and SX.castDoorSeparates(ref.position, pos, barriers))
    end
    local best, bestScore
    local grid = ref.cell.pathGrid
    if grid and grid.isLoaded then
        for _, node in ipairs(grid.nodes or {}) do
            local p = node.position
            local fromAnchor = (p - center):length()
            if fromAnchor >= 105 and fromAnchor <= 260 and math.abs(p.z-center.z) <= 80
               and node.connectedNodes and #node.connectedNodes > 0 and freeSpot(p) then
                local score = (wanted - p):length()
                if not bestScore or score < bestScore then best,bestScore = p,score end
            end
        end
    end
    if best then return best:copy(), "pathgrid" end
    if not avoid and freeSpot(wanted) then return wanted, "offset" end
end

function SX.meetBudget(distance)
    -- These are seconds of simulation, not wall time spent in menus or alt-tabbed.
    return math.max(22, math.min(60, 10 + distance / 30))
end

function SX.resetMeetLeg(walk, ref, now)
    local distance = (ref.position - walk.dest):length()
    walk.deadline = now + SX.meetBudget(distance)
    walk.progressAt = now
    walk.progressPos = ref.position:copy()
    walk.legStartPos = ref.position:copy()
    walk.stopReason = nil
end

function SX.meetLegFailure(walk, ref, now, arrived)
    if arrived then return nil end
    if (ref.position - walk.progressPos):length() >= 24 then
        walk.progressPos = ref.position:copy()
        walk.progressAt = now
    end
    if now >= walk.deadline then return "travel time exhausted" end
    if now - walk.progressAt >= 12 then return "no movement for 12 seconds" end
end

function SX.beginMeet(ref, anchor, crowd)
    if ref == anchor or not anchor or anchor == tes3.player or ref.cell ~= anchor.cell then return end
    local gap = ref.position - anchor.position
    local dist = gap:length()
    if dist <= 220 then return "already close", dist end
    local planner = ref.mobile.aiPlanner
    local package = planner and planner:getActivePackage()
    if not package or package.type ~= tes3.aiPackage.wander then return "AI package " .. tostring(package and package.type), dist end
    local packages = planner.packages
    for i = 1, 32 do
        if packages[i] and packages[i] ~= package then return "multiple AI packages", dist end
    end
    local idle = {}
    for i = 1, 8 do idle[i] = package.idles[i].chance end
    local dest, route = SX.meetDestination(ref, anchor, crowd, gap, dist)
    if not dest then return "no clear meeting spot", dist end
    local walk = { handle = tes3.makeSafeObjectHandle(ref), home = ref.position:copy(),
        cell = ref.cell, dest = dest,
        routine = {range = package.distance, duration = package.duration,
                   time = package.hourOfDay, idles = idle, reset = package.isReset} }
    local now = SX.meetClock or 0
    SX.resetMeetLeg(walk, ref, now)
    tes3.setAITravel{ reference = ref, destination = walk.dest }
    SX.meet[ref] = walk
    return string.format("travel issued (%s, %.0fs budget, %.0f/%.0f/%.0f)", route,
        walk.deadline - now, dest.x, dest.y, dest.z), dist
end

function SX.retryMeetLeg(walk, ref, now, gather, reason)
    local anchor = gather.refs[1]
    local gap = ref.position - anchor.position
    -- Look for another real node, never send the actor to an unverified offset on a retry.
    local dest, route = SX.meetDestination(ref, anchor, gather.refs, gap, gap:length(), walk.dest)
    walk.previousDest = walk.dest
    walk.dest = dest or walk.dest
    walk.started = false
    walk.gathered = false
    SX.resetMeetLeg(walk, ref, now)
    tes3.setAITravel{reference = ref, destination = walk.dest}
    mwse.log("[Sentient] Approach retry, same scene: %s (%s; %s; actor %.0f/%.0f/%.0f; destination %.0f/%.0f/%.0f; %.0f to group)",
        getCleanNameForDisplay(ref), reason, route or "same destination",
        ref.position.x, ref.position.y, ref.position.z, walk.dest.x, walk.dest.y, walk.dest.z, gap:length())
end

function SX.updateMeet(key, walk, present, saving)
    local ref = walk.handle:valid() and walk.handle:getObject()
    if not ref or not ref.mobile or ref.mobile.isDead then SX.meet[key] = nil return end
    local planner = ref.mobile.aiPlanner
    local pkg = planner and planner:getActivePackage()
    if pkg and pkg.type ~= tes3.aiPackage.travel and pkg.type ~= tes3.aiPackage.wander then
        SX.meet[key] = nil
        return
    end
    -- setAITravel submits a configuration. The planner can still report the
    -- previous package until it adopts that configuration on its AI update.
    if pkg and pkg.type == tes3.aiPackage.travel then
        if (pkg.destination - walk.dest):length() <= 1 then
            if not walk.started then
                mwse.log("[Sentient] Travel active: %s", getCleanNameForDisplay(ref))
                walk.started = true
                walk.previousDest = nil
            end
        elseif not walk.previousDest or (pkg.destination - walk.previousDest):length() > 1 then
            SX.meet[key] = nil -- another script owns the new destination
            return
        end
    end
    local remaining = (ref.position - walk.dest):length()
    local gather = SX.radiantGather
    local anchor = not walk.returning and present and gather and gather.refs and gather.refs[1] or nil
    local arrived = SX.atMeetDestination(ref, walk, anchor)
    local now = SX.meetClock or 0
    local failure
    if walk.returning or not walk.gathered then
        failure = SX.meetLegFailure(walk, ref, now, arrived)
    end
    local retrying = false
    if gather and gather.refs and not gather.started and present then
        for _, actor in ipairs(gather.refs) do
            if ref == actor then retrying = true; break end
        end
    end
    local travelEnded = walk.started and not arrived and (not pkg or pkg.type ~= tes3.aiPackage.travel)
    local lostSpot = retrying and walk.gathered and (remaining > 70 or not SX.meetGroupPosition(ref, anchor))
    local wrongSpot = retrying and remaining <= 48 and not arrived
    local retryReason = failure or (wrongSpot and "waypoint no longer near the group")
        or (travelEnded and "engine travel ended early") or (lostSpot and "left meeting spot")
    if retrying and retryReason and not walk.returning and not saving and ref.cell == walk.cell
       and not ref.mobile.inCombat and gather.refs[1].cell == walk.cell then
        SX.retryMeetLeg(walk, ref, now, gather, retryReason)
        return
    end
    if saving or ref.cell ~= walk.cell or ref.mobile.inCombat or (walk.returning and (arrived or failure)) then
        if walk.returning and arrived then
            mwse.log("[Sentient] Travel returned home: %s", getCleanNameForDisplay(ref))
        elseif walk.returning and failure then
            mwse.log("[Sentient] Return stopped; routine restored: %s (%s)", getCleanNameForDisplay(ref), failure)
        end
        walk.routine.reference = ref
        tes3.setAIWander(walk.routine)
        SX.meet[key] = nil
    elseif not walk.returning and (not present or failure
            or (walk.started and not arrived and (not pkg or pkg.type ~= tes3.aiPackage.travel))) then
        local reason = failure or (present and "engine travel ended early" or "scene ended")
        if present then
            mwse.log("[Sentient] Approach stopped: %s (%s, %.0f units left)", getCleanNameForDisplay(ref), reason, remaining)
        end
        if (ref.position - walk.home):length() <= 48 then
            walk.routine.reference = ref
            tes3.setAIWander(walk.routine)
            SX.meet[key] = nil
            return
        end
        walk.returning = true
        walk.started = false
        walk.previousDest = walk.dest
        walk.dest = walk.home
        SX.resetMeetLeg(walk, ref, now)
        walk.stopReason = reason
        tes3.setAITravel{reference = ref, destination = walk.home}
        mwse.log("[Sentient] Travel returning home: %s", getCleanNameForDisplay(ref))
    elseif arrived then
        if not walk.gathered then
            local movement = walk.legStartPos and (ref.position - walk.legStartPos):length() or 0
            local travelled = walk.home and (ref.position - walk.home):length() or movement
            local fromAnchor = anchor and (ref.position - anchor.position):length() or 0
            local status = movement >= 24 and "Travel arrived" or "Already in position"
            mwse.log("[Sentient] %s: %s (%.0f moved this leg, %.0f from start, %.0f from group, %.0f from waypoint)",
                status, getCleanNameForDisplay(ref), movement, travelled, fromAnchor, remaining)
        end
        walk.gathered = true
    end
end

-- Hold an automatic scene as a group: the first speaker being nearby is not
-- evidence that the other participants have reached their places.
function SX.radiantGatherReady(now)
    local gather = SX.radiantGather
    if not gather then return true end
    if gather.invalid then return false, "not all cast members resolved" end
    local refs = gather.refs
    if not refs then
        if now >= gather.deadline then return false, "no cast announced" end
        return false
    end
    local anchor = refs[1]
    for _, ref in ipairs(refs) do
        if not isLivingNPCOrCreature(ref) then
            return false, "cast member no longer alive: " .. getCleanNameForDisplay(ref)
        end
        -- A temporary interruption does not uncast the scene.
        if not sharesPlayerSpaceMWSE(ref) or ref.mobile.inCombat then return false end
        if ref ~= anchor and not gather.started then
            local walk = SX.meet[ref]
            local ready = SX.meetGroupPosition(ref, anchor)
                and ((walk and not walk.returning and walk.gathered and (ref.position - walk.dest):length() <= 70)
                or (not walk and (ref.position - anchor.position):length() <= 220))
            if not ready then return false end
        end
    end
    -- Use the exact same audibility rule as the per-line playback code. A listener
    -- stepping away pauses the existing queue, rather than discarding or re-generating it.
    for _, ref in ipairs(refs) do
        if not SX.lineAudible({actorRef = ref}, nil) then
            if not gather.waitingForEarshot then
                gather.waitingForEarshot = true
                mwse.log("[Sentient] Holding the same scene: %s is %.0f units from the listener.",
                    getCleanNameForDisplay(ref), (ref.position - tes3.player.position):length())
            end
            return false
        end
    end
    if gather.waitingForEarshot then
        gather.waitingForEarshot = nil
        mwse.log("[Sentient] Listener back in range; continuing the same queued scene.")
    end
    return true
end

function SX.finishMeetFrame(present, saving)
    for key, walk in pairs(SX.meet) do
        local ok, err = pcall(SX.updateMeet, key, walk, present[key], saving)
        if not ok then
            SX.meet[key] = nil
            mwse.log("[Sentient] Conversation travel: %s", tostring(err))
        end
    end
    SX.staged = present
end

-- Bearings follow MWSE's facing convention: zero points along +Y.
function SX.sceneYawArc(from, to)
    return (to - from + math.pi) % (2 * math.pi) - math.pi
end

function SX.groupAddressYaw(speaker, participants)
    local x,y,count = 0,0,0
    local nearest,nearestDist
    for _, other in ipairs(participants) do
        if other ~= speaker and other ~= tes3.player and other.cell == speaker.cell
           and isLivingNPCOrCreature(other) and not other.mobile.inCombat then
            local dx = other.position.x - speaker.position.x
            local dy = other.position.y - speaker.position.y
            local length = math.sqrt(dx * dx + dy * dy)
            if length > 10 then
                x,y,count = x + dx / length, y + dy / length, count + 1
                if not nearestDist or length < nearestDist then
                    nearest,nearestDist = math.atan2(dx,dy),length
                end
            end
        end
    end
    if count == 0 then return nil end
    if x*x + y*y < (count*0.25)^2 then return nearest end
    return math.atan2(x,y)
end

local function stageMWSEConversationActors(speakerRef, settleSpeaker)
    local isEavesdrop = (activeConversationNPC == nil)
    local participants = {}
    local seen = {}
    local function add(r)
        if r and not seen[r] then
            seen[r] = true
            table.insert(participants, r)
        end
    end
    if activeConversationNPC then
        add(activeConversationNPC)
        add(tes3.player)
    end
    local gather = isEavesdrop and not isListeningToConversation and SX.radiantGather or nil
    if gather and not gather.refs then return 0 end -- the director has not announced this cast
    local gathering = gather and not gather.started
    for _, r in ipairs((gather and gather.refs) or activeRadiantNPCs or {}) do add(r) end
    if gather then
        -- lastHeardMWSEActor can belong to the previous scene. It is a talk
        -- target hint, never authority to add a new actor to this cast.
        if not (speakerRef and seen[speakerRef]) then speakerRef = participants[1] end
    else
        for _, r in ipairs(currentListeningToConversationNPCs or {}) do add(r) end
        if speakerRef and ((not isEavesdrop) or speakerRef ~= tes3.player) then add(speakerRef) end
    end

    local previous = SX.staged
    SX.finishMeetFrame(seen, false)
    local speakerError = 0
    local groupYaw = gather and speakerRef and seen[speakerRef] and SX.groupAddressYaw(speakerRef, participants)
    for _, ref in ipairs(participants) do
        if ref ~= tes3.player and ref.mobile and not ref.mobile.isDead and not ref.mobile.inCombat then
            local canStage = isEavesdrop and not previous[ref]
            if gathering and ref ~= participants[1] and not SX.meet[ref]
               and ref.cell == participants[1].cell and (ref.position - participants[1].position):length() > 220 then
                local now = SX.meetClock or 0
                gather.nextRestage = gather.nextRestage or {}
                if now >= (gather.nextRestage[ref] or 0) then
                    canStage = true
                    gather.nextRestage[ref] = now + 4
                end
            end
            if canStage and not SX.meet[ref] then
                local ok, result, dist = pcall(SX.beginMeet, ref, participants[1], participants)
                if result then
                    mwse.log("[Sentient] Travel %s -> %s (%.0f): %s%s", getCleanNameForDisplay(ref),
                        getCleanNameForDisplay(participants[1]), dist or 0, ok and "" or "error ", tostring(result))
                end
            end
            local walk = SX.meet[ref]
            if not walk or (walk.gathered and not walk.returning) then
                -- Turn toward current speaker (during eavesdropping, NEVER turn to face the hidden/undetected player)
                local lookAt = speakerRef
                if isEavesdrop and lookAt == tes3.player then
                    lookAt = nil
                end
                if (not lookAt) or (lookAt == ref) then
                    for _, other in ipairs(participants) do
                        if other and other ~= ref and ((not isEavesdrop) or other ~= tes3.player) then
                            lookAt = other
                            break
                        end
                    end
                    if (not isEavesdrop) and ((not lookAt) or (lookAt == ref)) then
                        lookAt = tes3.player
                    end
                end
                local targetYaw = (ref == speakerRef) and groupYaw or nil
                if not targetYaw and lookAt and lookAt.position and ref.position and lookAt.cell == ref.cell then
                    local dx = lookAt.position.x - ref.position.x
                    local dy = lookAt.position.y - ref.position.y
                    if (dx * dx + dy * dy) > 100 then targetYaw = math.atan2(dx,dy) end
                end
                if targetYaw then
                    local yaw = ref.facing
                    local arc = SX.sceneYawArc(yaw, targetYaw)
                    local step = (SX.frameSeconds or 0) * math.pi * 1.5
                    if ref == speakerRef and groupYaw then
                        speakerError = math.abs(arc)
                        if settleSpeaker and speakerError > math.rad(24) then
                            ref.facing = targetYaw
                            speakerError = 0
                        end
                    end
                    if speakerError ~= 0 or not (ref == speakerRef and groupYaw and settleSpeaker) then
                        if math.abs(arc) > 0.01 and step > 0 then
                            ref.facing = SX.sceneYawArc(0, yaw + math.max(-step, math.min(step, arc)))
                        end
                    end
                end
            end
        end
    end
    return speakerError
end

-- Vanilla greeting / idle-voice mute while Sentient lines play. Morrowind only greets or plays idle
-- voice when the actor's Hello AI setting is above 0 (same gate as OpenMW actors.cpp 428/524), so it
-- is set to 0 for actors near the player and the exact old value is put back afterwards.
SX.chatterSaved = SX.chatterSaved or {}
function SX.muteChatter()
    local ok, err = pcall(function()
        for _, mob in pairs(tes3.findActorsInProximity({ reference = tes3.player, range = 3000 })) do
            local actorOk, actorErr = pcall(function()
                local ref = mob ~= tes3.mobilePlayer and mob.reference
                if ref and SX.chatterSaved[ref] == nil then
                    local hello = mob.hello
                    mob.hello = 0
                    SX.chatterSaved[ref] = hello
                end
            end)
            if not actorOk then mwse.log("[Sentient] chatter mute skipped an actor: %s", tostring(actorErr)) end
        end
    end)
    if not ok then mwse.log("[Sentient] chatter mute failed: %s", tostring(err)) end
end
function SX.restoreChatter()
    local saved = SX.chatterSaved
    SX.chatterSaved = {}
    for ref, hello in pairs(saved) do
        local ok, err = pcall(function()
            local mobile = ref.mobile
            if mobile then mobile.hello = hello end
        end)
        -- An expired MWSE reference can throw even when reading its ID.
        if not ok then mwse.log("[Sentient] chatter restore skipped an unloaded actor: %s", tostring(err)) end
    end
end

function SX.finishSubtitleTimer()
    local handle = subtitleTimer
    subtitleTimer = nil
    SX.lastSubNow = nil
    if handle then handle:cancel() end
    SX.restoreChatter()
end


-- All pages belong to the same queued line. Audio, staging and history still start once.
function SX.makeSubtitlePages(text, speaker)
    local pages, current, words = {}, "", 0
    local width = math.max(76, 116 - math.min(#tostring(speaker or ""), 40))
    local function flush()
        if current == "" then return end
        pages[#pages+1] = {text=current, weight=words}
        current, words = "", 0
    end
    for word in tostring(text or ""):gmatch("%S+") do
        if current ~= "" and #current + #word + 1 > width then flush() end
        current = current == "" and word or current .. " " .. word
        local punct = word:match("[.!?][\"']*$") ~= nil
        words = words + 1 + (punct and 0.65 or 0)
        if punct and #current >= 50 then flush() end
    end
    flush()
    if #pages == 0 then return {{text=tostring(text or ""), weight=1}} end
    return pages
end

function SX.startSubtitlePages(item, startAt, soundSpan)
    local pages = SX.makeSubtitlePages(item.text, item.speaker)
    local total, walked = 0, 0
    for _, page in ipairs(pages) do total = total + page.weight end
    for _, page in ipairs(pages) do
        page.at = walked * soundSpan / math.max(1, total)
        walked = walked + page.weight
    end
    SX.activeSubtitlePages = {pages=pages, at=startAt, current=1, speaker=item.speaker, isPlayer=item.isPlayer}
    return pages[1].text
end

function SX.advanceSubtitlePage(now)
    local state = SX.activeSubtitlePages
    if not state then return end
    local i = state.current
    while state.pages[i+1] and now - state.at >= state.pages[i+1].at do
        i = i + 1
    end
    if i ~= state.current then
        state.current = i
        local noStage = activeSubtitleNoStage
        renderSubtitle(state.speaker, state.pages[i].text, state.isPlayer)
        activeSubtitleNoStage = noStage
    end
end

function SX.subtitleTick()
    local now = socket.gettime()
    local prevNow = SX.lastSubNow or now
    SX.lastSubNow = now
    local delta = math.max(0, now - prevNow)
    local vanillaDialogueOpen = (not mwseDialogueChatActive)
        and tes3ui.findMenu(tes3ui.registerID("MenuDialog")) ~= nil
    if tes3.menuMode() and (not mwseDialogueChatActive) and (not vanillaDialogueOpen) then
        if activeSubtitleEnd > 0 then activeSubtitleEnd = activeSubtitleEnd + delta end
        if SX.activeSubtitlePages then SX.activeSubtitlePages.at = SX.activeSubtitlePages.at + delta end
        if (SX.voiceHardEnd or 0) > 0 then SX.voiceHardEnd = SX.voiceHardEnd + delta end
        return
    end
    if now >= activeSubtitleEnd then
        if not SX.voiceHardEnd or now < SX.voiceHardEnd then
            for ref in pairs(SX.voicedRefs) do
                local ok, speaking = pcall(function()
                    return ref.animationData and ref.animationData.lipsyncLevel >= 0
                end)
                if ok and speaking and ref ~= tes3.player then return end
            end
        end
        SX.voicedRefs = {}
        SX.voiceHardEnd = 0
        SX.activeSubtitlePages = nil
        SX.playbackSpeaker = nil
        destroySubtitle()
    elseif activeSubtitleVisible then
        SX.advanceSubtitlePage(now)
    end
    local item = nil
    -- A vanilla dialogue window owns the scene: lines that are not part of a "* Chat *"
    -- session are dropped instead of being voiced under text they do not belong to.
    while now >= activeSubtitleEnd and (#subtitleQueue > 0) and (item == nil) do
        local pending = subtitleQueue[1]
        -- Keep a solicited reply for after the vanilla menu; never silently
        -- drop it as stray ambient chatter. Cell exits still clear the queue.
        if vanillaDialogueOpen and pending.directReply then return end
        local automatic = SX.radiantGather and not pending.noStage and not vanillaDialogueOpen
            and not activeConversationNPC and not isListeningToConversation
        if automatic then
            local ready, problem = SX.radiantGatherReady(now)
            if not ready then
                if problem then SX.cancelRadiantGather(problem) end
                return
            end
        end
        local walk = not automatic and not pending.noStage and pending.actorRef and SX.meet[pending.actorRef]
        if not vanillaDialogueOpen and not activeConversationNPC and walk and not walk.gathered and not walk.returning
           and pending.actorRef.mobile and not pending.actorRef.mobile.inCombat then
            pending.walkWaitAt = pending.walkWaitAt or now
            if now - pending.walkWaitAt < 2.5 then return end
            mwse.log("[Sentient] Speaking before arrival: %s (%.0f from player)",
                tostring(pending.speaker), (pending.actorRef.position-tes3.player.position):length())
        end
        -- Recheck the actual first queued speaker before removing anything.
        if automatic and not SX.lineAudible(pending, activeConversationNPC) then return end
        if automatic and pending.actorRef then
            -- Give the next speaker a brief turn before the first audible word.
            -- This never cancels or changes the cast; if the vanilla idle fights
            -- the turn, settle the speaker's orientation at the handoff.
            pending.faceSince = pending.faceSince or (SX.meetClock or 0)
            SX.pendingFacingSpeaker = pending.actorRef
            local settle = ((SX.meetClock or 0) - pending.faceSince) >= 0.7
            local angle = stageMWSEConversationActors(pending.actorRef, settle)
            if angle > math.rad(24) and not settle then return end
        end
        SX.pendingFacingSpeaker = nil
        local cand = table.remove(subtitleQueue, 1)
        if vanillaDialogueOpen and not cand.isPlayer then
            mwse.log("[SENTIENT_UI] Dropped queued line from '%s' (vanilla dialogue open)", tostring(cand.speaker))
        elseif SX.lineAudible(cand, activeConversationNPC) then
            item = cand
            if automatic and not SX.radiantGather.started then
                SX.radiantGather.started = true
                mwse.log("[Sentient] Radiant gather complete: %d actors", #SX.radiantGather.refs)
            end
        else
            -- Speaker left, died, unloaded or is out of earshot: drop the line instead of
            -- showing a subtitle for speech the player could not hear.
            mwse.log("[SENTIENT_UI] Dropped queued line from out-of-earshot speaker '%s'", tostring(cand.speaker))
        end
    end
    if item then
        local soundSpan = item.duration
        local usesAudioTiming = soundSpan and soundSpan > 0 and item.audioFile and item.audioFile ~= ""
        if not usesAudioTiming then
            local _, words = item.text:gsub("%S+", "")
            soundSpan = math.max(2.6, words * 0.42 + 1.1)
        end
        local dur = soundSpan + (usesAudioTiming and 0.65 or 0)
        SX.playbackSpeaker = item.speaker
        if not item.noStage then stageMWSEConversationActors(item.actorRef) end
        local firstPage = SX.startSubtitlePages(item, now, soundSpan)
        renderSubtitle(item.speaker, firstPage, item.isPlayer)
        activeSubtitleNoStage = (item.noStage == true)
        if (not item.isPlayer) and item.actorRef and isLivingNPCOrCreature(item.actorRef) then
            lastHeardMWSEActor = item.actorRef
        end
        if item.audioFile and item.audioFile ~= "" then
            SX.muteChatter()
            playMWSEVoice(item.actorRef, item.audioFile)
        end
        local startAt = socket.gettime()
        SX.activeSubtitlePages.at = startAt
        activeSubtitleEnd = startAt + dur
        SX.voiceHardEnd = activeSubtitleEnd + 5.0
        mwse.log("[Sentient playback] subtitle queued on HUD: %s (direct=%s; has audio=%s)",
            tostring(item.speaker), tostring(item.directReply), tostring(usesAudioTiming == true))
    elseif activeSubtitleVisible then
        if not activeSubtitleNoStage then
            stageMWSEConversationActors(activeConversationNPC or lastHeardMWSEActor)
        end
    elseif (not activeSubtitleVisible) and (#subtitleQueue == 0) then
        SX.finishSubtitleTimer()
    end
end

local function stopSubtitlesAndVoice()
    subtitleQueue = {}
    SX.radiantGather = nil
    SX.pendingFacingSpeaker = nil
    activeSubtitleEnd = 0
    SX.activeSubtitlePages = nil
    SX.voiceHardEnd = 0
    activeSubtitleNoStage = false
    destroySubtitle()
    SX.stopVoices()
    SX.finishSubtitleTimer()
    SX.playbackSpeaker = nil
end

local function ensureSubtitleTimer()
    if subtitleTimer then return end
    subtitleTimer = timer.start({
        duration = 0.15,
        iterations = -1,
        type = timer.real,
        callback = function()
            local ok, err = xpcall(SX.subtitleTick, debug.traceback)
            if not ok then
                local speaker = SX.playbackSpeaker or (subtitleQueue[1] and subtitleQueue[1].speaker)
                mwse.log("[Sentient playback ERROR] %s; stopping this playback queue: %s",
                    tostring(speaker or "no active speaker"), tostring(err))
                stopSubtitlesAndVoice()
            end
        end,
    })
end

local function enqueueSubtitleLine(speaker, text, duration, audioFile, actorRef, isPlayer, noStage, directReply)
    if not text or text == "" then return end
    -- Every spoken line passes here (streamed sentences too), so while "* Chat *" is open
    -- the NPC side is also written into the dialogue history.
    if writeMWSEDialogueChatLine then pcall(writeMWSEDialogueChatLine, speaker, text, isPlayer) end
    table.insert(subtitleQueue, {
        speaker   = speaker or "NPC",
        text      = tostring(text),
        duration  = tonumber(duration),
        audioFile = audioFile,
        actorRef  = actorRef,
        isPlayer  = isPlayer == true,
        noStage   = noStage == true,
        directReply = directReply == true,
    })
    ensureSubtitleTimer()
end

local function formatItemListNames(itemList)
    local names = {}
    for _, itemData in ipairs(itemList or {}) do
        local iId = itemData.id
        local iCount = itemData.count or 1
        local obj = tes3.getObject(iId)
        local iName = (itemData.name and itemData.name ~= "" and itemData.name) or (obj and obj.name) or iId
        if iCount > 1 then
            table.insert(names, iCount .. " " .. iName)
        else
            table.insert(names, iName)
        end
    end
    return table.concat(names, ", ")
end

-- ─── Item offers and requests (Y / N) ────────────────────────────────────────
-- An offer used to vanish when the NPC said anything else, when the player turned to someone
-- else, or when its messageBox faded (2026-11-30). Now it stays, bound to the NPC who made it,
-- with a HUD prompt, until the player accepts, declines or walks away. Accepting needs the
-- player close to that NPC.
SX.OFFER_RANGE = 300        -- must be this close to accept or decline
SX.OFFER_WALKAWAY = 900     -- walking this far away withdraws the offer
SX.OFFER_LABEL_ID = tes3ui.registerID("Sentient_OfferPrompt")

function SX.hotkeyLabel(key, default)
    local now = socket.gettime()
    if (not SX.hkCache) or (now - (SX.hkCacheAt or 0)) > 5 then
        SX.hkCacheAt = now
        SX.hkCache = {}
        pcall(function()
            local f = io.open("Data Files/scripts/sentient_morrowind/config/hotkeys.json", "r")
            if not f then return end
            local raw = f:read("*all"); f:close()
            local ok, dec = pcall(json.decode, raw)
            if ok and type(dec) == "table" then SX.hkCache = dec end
        end)
    end
    local v = SX.hkCache[key]
    return (type(v) == "string" and v ~= "") and v:upper() or default
end

function SX.hasOffer()
    return (currentOfferedItems and #currentOfferedItems > 0) or (currentRequestedItems and #currentRequestedItems > 0)
end

function SX.offerText()
    local who = SX.offerName or (SX.offerNpc and getCleanNameForDisplay(SX.offerNpc)) or "NPC"
    local y, n = SX.hotkeyLabel("HOTKEY_ACCEPT", "Y"), SX.hotkeyLabel("HOTKEY_DECLINE", "N")
    local text
    if currentRequestedItems and #currentRequestedItems > 0 then
        text = string.format("%s asks for %s   [%s] Give   [%s] Refuse", who, formatItemListNames(currentRequestedItems), y, n)
    elseif currentOfferedItems and #currentOfferedItems > 0 then
        text = string.format("%s offers %s   [%s] Accept   [%s] Decline", who, formatItemListNames(currentOfferedItems), y, n)
    end
    if text and SX.offerNpc and not isActorWithPlayerMWSE(SX.offerNpc, SX.OFFER_RANGE) then
        text = text .. "   (step closer)"
    end
    return text
end

function SX.updateOfferPrompt()
    local multi = tes3ui.findMenu(tes3ui.registerID("MenuMulti"))
    if not multi then return end
    local text = SX.hasOffer() and SX.offerText() or nil
    local existing = multi:findChild(SX.OFFER_LABEL_ID)
    if existing and text and SX.offerShownText == text then return end
    if (not existing) and (not text) then return end
    if existing then existing:destroy() end
    SX.offerShownText = text
    if text then
        pcall(function()
            local block = multi:createRect({ id = SX.OFFER_LABEL_ID, color = { 0.0, 0.0, 0.0 } })
            block.alpha = 0.62
            block.autoWidth = true
            block.autoHeight = true
            block.paddingAllSides = 6
            block.absolutePosAlignX = 0.5
            block.absolutePosAlignY = 0.74
            block.consumeMouseEvents = false
            local lbl = block:createLabel({ text = toGameText(text) })
            lbl.color = { 0.96, 0.84, 0.45 }
            lbl.consumeMouseEvents = false
        end)
    end
    multi:updateLayout()
end

function SX.clearOffer()
    currentOfferedItems = nil
    currentRequestedItems = nil
    SX.pendingTrade = nil
    SX.offerNpc = nil
    SX.offerName = nil
    if SX.offerTimer then SX.offerTimer:cancel(); SX.offerTimer = nil end
    pcall(SX.updateOfferPrompt)
end

-- Called when a reply carries items. A reply without items leaves the pending offer alone.
function SX.setOffer(trade, npcRef, npcName)
    if type(trade) ~= "table" or type(trade.item) ~= "table" or not npcRef or npcRef == tes3.player then return end
    local item = trade.item
    if type(item.id) ~= "string" or item.id == "" or type(item.count) ~= "number"
        or item.count < 1 or item.count > 100000 or item.count ~= math.floor(item.count) then return end
    if trade.direction ~= "player_to_npc" and trade.direction ~= "npc_to_player" then return end
    SX.pendingTrade = { direction = trade.direction, item = item }
    currentRequestedItems = trade.direction == "player_to_npc" and { item } or nil
    currentOfferedItems = trade.direction == "npc_to_player" and { item } or nil
    SX.offerNpc = npcRef
    SX.offerName = npcName
    if SX.offerTimer then SX.offerTimer:cancel() end
    SX.offerTimer = timer.start({
        duration = 0.5, iterations = -1, type = timer.real,
        callback = function()
            if not SX.hasOffer() then SX.clearOffer(); return end
            local npc = SX.offerNpc
            if npc and not isActorWithPlayerMWSE(npc, SX.OFFER_WALKAWAY) then
                local what = SX.offerText() or "the offer"
                local who = SX.offerName or "the NPC"
                SX.clearOffer()
                tes3.messageBox("%s", toGameText("You walked away from " .. who .. "'s offer."))
                pcall(function()
                    local summary = (what:gsub("%s+%[.*$", ""))
                    recordEvent(string.format("%s walked away without answering %s's offer (%s).",
                        tes3.player.object.name, who, summary))
                end)
                return
            end
            if not tes3.menuMode() then pcall(SX.updateOfferPrompt) end
        end,
    })
    pcall(SX.updateOfferPrompt)
end

-- The NPC an answer goes to, or nil plus a reason when the player is too far away.
function SX.offerTargetInReach()
    local npc = SX.offerNpc
    if npc and not mwseDialogueChatActive and not isActorWithPlayerMWSE(npc, SX.OFFER_RANGE) then
        return nil, npc
    end
    return npc, nil
end

-- micToggleActive is declared at the top of the file (the status icon reads it earlier).
local startHandsFreeMWSEListen

local function findNearestConversableMWSE(maxDist)
    local ray = tes3.rayTest({ position = tes3.getPlayerEyePosition(), direction = tes3.getPlayerEyeVector(), useGeom = true })
    if ray and ray.reference and isLivingNPCOrCreature(ray.reference) and (not isMutedMWSEActor(ray.reference))
       and ray.reference.position:distance(tes3.player.position) <= (maxDist or 650) then
        return ray.reference
    end
    local limit = maxDist or 650
    local bestRef = nil
    local bestDist = limit
    local bestCombatRef = nil
    local bestCombatDist = limit
    for _, ref in ipairs(getLivingNPCsInCell()) do
        local d = ref.position:distance(tes3.player.position)
        if d <= limit and not isMutedMWSEActor(ref) then
            local ok, vis = pcall(function()
                return tes3.testLineOfSight({ reference1 = tes3.player, reference2 = ref })
            end)
            if not ok or vis then
                if not (ref.mobile and ref.mobile.inCombat) then
                    if d <= bestDist then
                        bestDist = d
                        bestRef = ref
                    end
                elseif d <= bestCombatDist then
                    bestCombatDist = d
                    bestCombatRef = ref
                end
            end
        end
    end
    return bestRef or bestCombatRef
end

-- ─── Who answers the player (open mic, typed lines, K) ──────────────────────
-- In a crowded room the open mic used to stay locked on the first NPC for 1400 units, so the
-- next NPC the player walked up to never answered (2026-11-30). Each line is now routed:
--   1. an NPC the player names ("Ranis, ...") answers, even across the room;
--   2. otherwise the NPC under the crosshair;
--   3. otherwise the best-placed NPC in front of the player (distance weighted by facing).
--      The current partner gets a small bonus so a passer-by does not steal the conversation.
function SX.conversableActors(range)
    local out = {}
    local ok, mobs = pcall(function()
        return tes3.findActorsInProximity({ reference = tes3.player, range = range })
    end)
    if not ok or type(mobs) ~= "table" then return out end
    for _, mob in ipairs(mobs) do
        local ref = mob and mob.reference
        if ref and ref ~= tes3.player and not ref.disabled and isLivingNPCOrCreature(ref)
           and not isMutedMWSEActor(ref) and isActorWithPlayerMWSE(ref, range) then
            table.insert(out, ref)
        end
    end
    return out
end

function SX.nameTokens(ref)
    local toks = {}
    local function add(n)
        for w in tostring(n or ""):lower():gmatch("[%a']+") do
            if #w >= 3 then toks[w] = true end
        end
    end
    add(getCleanNameForDisplay(ref))
    if gameplayCfgMWSE.generated_names_enabled then add(lookupMWSECustomActorName(ref)) end
    return toks
end

function SX.lookTarget(range)
    local ray = tes3.rayTest({ position = tes3.getPlayerEyePosition(), direction = tes3.getPlayerEyeVector(), useGeom = true })
    local look = ray and ray.reference
    if look and isLivingNPCOrCreature(look) and not isMutedMWSEActor(look)
       and isActorWithPlayerMWSE(look, range or SX.TALK_RANGE) then
        return look
    end
    return nil
end

-- Returns the listener for `text` (nil text = no name matching) and how it was chosen.
function SX.pickListener(text, current)
    local pPos = tes3.player.position
    if text and text ~= "" then
        local words = {}
        for w in tostring(text):lower():gmatch("[%a']+") do words[w] = true end
        local named, namedDist = nil, math.huge
        for _, ref in ipairs(SX.conversableActors(1200)) do
            for tok in pairs(SX.nameTokens(ref)) do
                if words[tok] then
                    local d = ref.position:distance(pPos)
                    if d < namedDist then named, namedDist = ref, d end
                    break
                end
            end
        end
        if named then return named, "named" end
    end
    if gameplayCfgMWSE.mic_target_mode == "look" or not current then
        local look = SX.lookTarget(SX.TALK_RANGE)
        if look then return look, "look" end
    end
    local best, bestScore = nil, math.huge
    for _, ref in ipairs(SX.conversableActors(SX.TALK_RANGE)) do
        if SX.canHear(ref, SX.TALK_RANGE) and not (ref.mobile and ref.mobile.inCombat) then
            local sc = SX.facingScore(ref)
            if ref == current then sc = sc * 0.7 end
            if sc < bestScore then best, bestScore = ref, sc end
        end
    end
    local look = SX.lookTarget(SX.TALK_RANGE)
    if look and look ~= current and (not best or SX.facingScore(look) <= bestScore * 1.15) then
        return look, "look"
    end
    if best then return best, "nearest" end
    if current and isActorWithPlayerMWSE(current, MWSE_CONVERSATION_RANGE) then return current, "partner" end
    return nil, "none"
end

local function cancelActiveMWSEMicListen()
    if not micRecording then return end
    micRecording = false
    micReadyMWSE = false
    pcall(function()
        sendFireAndForget('{"command":"cancel_microphone_listen"}')
    end)
end

local function endConversation(quiet)
    local hadActive = (activeConversationNPC ~= nil) or (#subtitleQueue > 0) or activeSubtitleVisible or micToggleActive
    -- Ends the conversation, never the player's toggles: the mic (V) and listening (L) change only by their
    -- own key. A running listen or scene stops here and the toggle starts the next one by itself.
    cancelActiveMWSEMicListen()
    if pollingTimer then
        pollingTimer:cancel()
        pollingTimer = nil
    end
    if activeSocket then
        activeSocket:close()
        activeSocket = nil
    end
    activeConversationNPC = nil
    SX.lastPlayerChatAt = nil
    mwseDialogueChatActive = false
    isThinking = false
    isListeningToConversation = false
    nextListenContinueAt = 0
    listenSceneRound = 0
    currentListeningToConversationNPCs = {}
    activeRadiantNPCs = {}
    lastHeardMWSEActor = nil
    pcall(SX.clearOffer)
    activeRequestHandler = nil
    activeRequestNoStage = false
    stopSubtitlesAndVoice()
    destroyMWSEStatusIcon()
    if not quiet then
        writeEnvironmentJSON(false)
    end
end

function SX.cancelRadiantGather(reason)
    local gather = SX.radiantGather
    if not gather then return end
    if not gather.started and gather.counted then
        SX.completedRadiantScenes = math.max(0, (SX.completedRadiantScenes or 0) - 1)
    end
    mwse.log("[Sentient] Radiant scene ended (%s): %s", gather.started and "during dialogue" or "before dialogue", reason)
    endConversation(true)
    SX.finishMeetFrame({}, false)
end

-- Let go of a conversation partner who is no longer with the player (left the cell, walked off,
-- died) without switching the open microphone off. Their queued lines are dropped by the
-- subtitle queue, so nothing they "say" later is voiced as a ghost.
local function releaseMWSEConversationPartner()
    if not activeConversationNPC then return end
    if lastHeardMWSEActor == activeConversationNPC then lastHeardMWSEActor = nil end
    activeConversationNPC = nil
    SX.directTalk = false
    SX.lastPlayerChatAt = nil
    -- A pending offer is bound to its NPC and survives a partner switch (see SX.setOffer).
    writeEnvironmentJSON()
end

-- Forget remembered speakers who are no longer with the player.
local function pruneAbsentMWSESpeakers()
    if lastHeardMWSEActor and not isActorWithPlayerMWSE(lastHeardMWSEActor, MWSE_SPEAKER_RANGE) then
        lastHeardMWSEActor = nil
    end
    local function keepPresent(list)
        local kept = {}
        for _, r in ipairs(list or {}) do
            if isActorWithPlayerMWSE(r, MWSE_SPEAKER_RANGE) then table.insert(kept, r) end
        end
        return kept
    end
    if currentListeningToConversationNPCs and #currentListeningToConversationNPCs > 0 then
        currentListeningToConversationNPCs = keepPresent(currentListeningToConversationNPCs)
        if #currentListeningToConversationNPCs == 0 then
            isListeningToConversation = false
            listenSceneRound = 0
        end
    end
    if activeRadiantNPCs and #activeRadiantNPCs > 0 then
        activeRadiantNPCs = keepPresent(activeRadiantNPCs)
    end
end

local function getJsonStringValue(rawJson, key)
    local keyPattern = '"' .. key .. '"%s*:%s*"'
    local startPos, endPos = rawJson:find(keyPattern)
    if not startPos then return nil end
    local valStart = endPos + 1
    local valEnd = valStart
    local len = #rawJson
    while valEnd <= len do
        local char = rawJson:sub(valEnd, valEnd)
        if char == "\\" then
            valEnd = valEnd + 2
        elseif char == '"' then
            break
        else
            valEnd = valEnd + 1
        end
    end
    if valEnd > len then return nil end
    local escapedVal = rawJson:sub(valStart, valEnd - 1)
    return escapedVal:gsub("\\\\", "\\"):gsub('\\"', '"'):gsub("\\n", "\n"):gsub("\\r", "\r"):gsub("\\t", "\t")
end

function SX.resetFailedMWSEMicPoll(reason)
    if not micRecording then return end
    cancelActiveMWSEMicListen()
    if micToggleActive and SX.micRetryLater then SX.micRetryLater(reason) end
    updateMWSEStatusIcon()
end

local function startPolling(onComplete, speakerFallback, targetRef, noStage, foreground)
    if pollingTimer then pollingTimer:cancel() end
    pollingStartedAt = socket.gettime()
    activeRequestHandler = onComplete
    activeRequestSpeaker = speakerFallback or "NPC"
    activeRequestTarget = targetRef
    activeRequestNoStage = (noStage == true)
    SX.statusForeground = foreground == true
    SX.statusPhase = nil
    if SX.statusForeground then SX.statusErrorUntil = 0 end
    updateMWSEStatusIcon()
    shownStreamedSentences = false
    streamedSentenceCount = 0

    pollingTimer = timer.start({
        duration = 0.05,
        iterations = -1,
        type = timer.real,
        callback = function()
            if not activeSocket then
                if pollingTimer then pollingTimer:cancel(); pollingTimer = nil end
                isThinking = false
                activeRequestHandler = nil
                activeRequestNoStage = false
                SX.resetFailedMWSEMicPoll("Response socket disappeared")
                SX.recordStatusError("Dialogue connection closed")
                updateMWSEStatusIcon()
                return
            end
            local waitLimit = (SX.statusForeground and not micRecording) and 65.0 or 45.0
            if (socket.gettime() - pollingStartedAt) > waitLimit then
                local wasNoStage = activeRequestNoStage
                activeSocket:close()
                activeSocket = nil
                if pollingTimer then pollingTimer:cancel(); pollingTimer = nil end
                isThinking = false
                activeRequestHandler = nil
                activeRequestNoStage = false
                SX.resetFailedMWSEMicPoll("Response timed out")
                SX.recordStatusError(wasNoStage and "Ambient dialogue timed out" or "Dialogue request timed out")
                updateMWSEStatusIcon()
                return
            end

            while activeSocket do
                if not socketResponseLength then
                    local gotHeader = false
                    while true do
                        local char, err = activeSocket:receive(1)
                        if char == "\n" then
                            socketResponseLength = tonumber(socketLengthBuffer)
                            socketResponseBuffer = ""
                            socketLengthBuffer = nil
                            gotHeader = true
                            break
                        elseif char then
                            socketLengthBuffer = (socketLengthBuffer or "") .. char
                        elseif err == "timeout" then
                            break
                        else
                            local wasNoStage = activeRequestNoStage
                            activeSocket:close()
                            activeSocket = nil
                            if pollingTimer then pollingTimer:cancel(); pollingTimer = nil end
                            isThinking = false
                            activeRequestHandler = nil
                            activeRequestNoStage = false
                            SX.resetFailedMWSEMicPoll("Response connection closed")
                            SX.recordStatusError(wasNoStage and "Ambient dialogue lost connection" or "Dialogue connection lost")
                            updateMWSEStatusIcon()
                            return
                        end
                    end
                    if not gotHeader then break end
                end

                if socketResponseLength then
                    local needed = socketResponseLength - #socketResponseBuffer
                    if needed > 0 then
                        local chunk, err, partial = activeSocket:receive(needed)
                        if chunk then
                            socketResponseBuffer = socketResponseBuffer .. chunk
                        elseif err == "timeout" then
                            if partial and #partial > 0 then
                                socketResponseBuffer = socketResponseBuffer .. partial
                            end
                            break
                        else
                            local wasNoStage = activeRequestNoStage
                            activeSocket:close()
                            activeSocket = nil
                            if pollingTimer then pollingTimer:cancel(); pollingTimer = nil end
                            isThinking = false
                            activeRequestHandler = nil
                            activeRequestNoStage = false
                            SX.resetFailedMWSEMicPoll("Response body was incomplete")
                            SX.recordStatusError(wasNoStage and "Ambient dialogue response incomplete" or "Dialogue response incomplete")
                            updateMWSEStatusIcon()
                            return
                        end
                    end

                    if #socketResponseBuffer >= socketResponseLength then
                        local content = socketResponseBuffer
                        socketResponseLength = nil
                        socketResponseBuffer = ""
                        local ok, resTable = pcall(json.decode, content)
                        if not ok or type(resTable) ~= "table" then
                            resTable = {
                                reply = getJsonStringValue(content, "reply"),
                                speaker = getJsonStringValue(content, "speaker"),
                                display_name = getJsonStringValue(content, "display_name"),
                                audio_file = getJsonStringValue(content, "audio_file"),
                                transcript = getJsonStringValue(content, "transcript"),
                                status = getJsonStringValue(content, "status"),
                                error = getJsonStringValue(content, "error"),
                                done = true,
                            }
                        end

                        if resTable.done == false and type(resTable.sentence) == "table" and resTable.sentence.text then
                            if activeRequestNoStage and (activeConversationNPC or isListeningToConversation) then
                                -- Player started conversing or eavesdropping mid-bark; ignore streamed bark sentence.
                            else
                                shownStreamedSentences = true
                                streamedSentenceCount = streamedSentenceCount + 1
                                pollingStartedAt = socket.gettime()
                                local s = resTable.sentence
                                local spkName = s.speaker or resTable.display_name or activeRequestSpeaker
                                local playerLine = lastRequestType == "player_speak" and s.speaker_id == "player"
                                local spkActor = playerLine and tes3.player or findNearbyActorByNameOrId(s.speaker_id) or findNearbyActorByNameOrId(spkName) or activeRequestTarget
                                enqueueSubtitleLine(
                                    spkName,
                                    s.text,
                                    s.audio_duration,
                                    s.audio_file,
                                    spkActor,
                                    playerLine,
                                    activeRequestNoStage or resTable.bark == true or s.bark == true,
                                    lastRequestType == "chat" and activeRequestTarget == activeConversationNPC and activeRequestTarget ~= nil
                                )
                            end
                        elseif resTable.done == false then
                            if type(resTable.mwse_cast) == "table" and not activeConversationNPC and not isListeningToConversation then
                                local selected, used = {}, {}
                                for _, actor in ipairs(resTable.mwse_cast) do
                                    local ref = findNearbyActorByNameOrId(actor.id) or findNearbyActorByNameOrId(actor.name)
                                    if ref and not used[ref] then
                                        used[ref] = true
                                        table.insert(selected, ref)
                                    end
                                end
                                mwse.log("[Sentient] Travel cast: %d/%d resolved", #selected, #resTable.mwse_cast)
                                local gather = SX.radiantGather
                                if gather and not gather.refs and not gather.invalid then
                                    if #selected < 2 or #selected ~= #resTable.mwse_cast then
                                        gather.invalid = true
                                    else
                                        gather.refs = selected
                                    end
                                end
                                if #selected >= 2 and (not gather or not gather.invalid) then
                                    activeRadiantNPCs = selected
                                    stageMWSEConversationActors(selected[1])
                                end
                            end
                            -- Interim status frame (e.g. "the microphone is recording now"), not the reply.
                            pollingStartedAt = socket.gettime()
                            if resTable.phase == "voicing" and SX.statusForeground then
                                SX.statusPhase = "voicing"
                                updateMWSEStatusIcon()
                            end
                            if resTable.listening == true and micRecording and not micReadyMWSE then
                                micReadyMWSE = true
                                updateMWSEStatusIcon()
                            end
                        else
                            activeSocket:close()
                            activeSocket = nil
                            if pollingTimer then pollingTimer:cancel(); pollingTimer = nil end
                            isThinking = false
                            local cb = activeRequestHandler
                            activeRequestHandler = nil
                            activeRequestNoStage = false
                            local statusError = SX.responseStatusError(resTable)
                            if statusError then
                                if resTable.error then
                                    mwse.log("[Sentient dialogue ERROR] %s", tostring(resTable.error))
                                end
                                SX.recordStatusError(statusError)
                                if tes3.menuMode() then tes3.messageBox("%s", statusError) end
                            end
                            if cb then cb(resTable) end
                            updateMWSEStatusIcon()
                            return
                        end
                    else
                        break
                    end
                end
            end
        end,
    })
end

local function cancelInFlightAmbientBark()
    if not (activeRequestNoStage and isThinking) then return end
    if pollingTimer then
        pollingTimer:cancel()
        pollingTimer = nil
    end
    if activeSocket then
        activeSocket:close()
        activeSocket = nil
    end
    isThinking = false
    activeRequestHandler = nil
    activeRequestNoStage = false
    mwse.log("[AI CORE HUB] Yielded in-flight ambient bark for player action.")
end

function SX.canParleyWith(ref)
    if not ref or not tes3.player or not ref.mobile or not ref.mobile.inCombat
        or ref.object.objectType ~= tes3.objectType.npc or not isActorWithPlayerMWSE(ref, 500)
        or isPlayerWeaponOrSpellReady() or (tes3.mobilePlayer.bounty or 0) > 0 then return false end
    local role = ((ref.object.name or "") .. " " .. ((ref.object.class and ref.object.class.name) or "")):lower()
    if role:find("guard", 1, true) then return false end
    for other in tes3.getPlayerCell():iterateReferences(tes3.objectType.npc) do
        if other ~= ref and other.mobile and other.mobile.inCombat and isActorWithPlayerMWSE(other, 1000) then
            return false
        end
    end
    return true
end

local function handleFinalDialogueResponse(resTable, targetRef, fallbackSpeaker)
    if not resTable then return end
    if resTable.status == "provider_unavailable" or resTable.status == "error" then return end
    if resTable.status == "voice_loading" then
        -- The notice was shown when the answer came in (startPolling); let go of the NPC so K works again.
        if targetRef and activeConversationNPC == targetRef then
            if micToggleActive then releaseMWSEConversationPartner() else endConversation(true) end
        end
        updateMWSEStatusIcon()
        return
    end
    if resTable.status == "muted" then
        -- CREATURE_SPEECH says this creature can't talk: remember it and let go of it.
        local mutedId = tostring(resTable.muted_actor_id or (targetRef and (targetRef.id or (targetRef.object and targetRef.object.id))) or ""):lower()
        if mutedId ~= "" then mutedMWSEActorIds[mutedId] = true end
        tes3.messageBox("%s", toGameText(resTable.notice or "It can't talk."))
        if targetRef and activeConversationNPC == targetRef then
            if micToggleActive then releaseMWSEConversationPartner() else endConversation(true) end
        end
        updateMWSEStatusIcon()
        return
    end
    local reply = resTable.reply
    if not reply then
        tes3.messageBox("Failed to read reply from AI backend.")
        return
    end
    local displayName = resTable.display_name or fallbackSpeaker or (targetRef and getCleanNameForDisplay(targetRef)) or "NPC"
    lastDialogueSpeakerName = displayName
    local directReply = targetRef ~= nil and targetRef == activeConversationNPC
    if directReply then
        mwse.log("[Sentient dialogue] received %s (streamed=%d, voice=%s)",
            tostring(displayName), streamedSentenceCount, tostring(resTable.audio_file ~= nil))
    end

    -- "* Chat *" history lines are written from enqueueSubtitleLine, which also covers
    -- sentences that were streamed before this final frame.
    if not shownStreamedSentences then
        local spkRef = targetRef or findNearbyActorByNameOrId(displayName)
        if type(resTable.sentences) == "table" and #resTable.sentences > 0 then
            for _, s in ipairs(resTable.sentences) do
                if s and s.text and s.text ~= "" then
                    local lineRef = spkRef
                    if s.invited_companion then
                        lineRef = findNearbyActorByNameOrId(s.speaker_id)
                        if not isActorWithPlayerMWSE(lineRef, 650) or lineRef.mobile.inCombat then lineRef = nil end
                    end
                    if lineRef or not s.invited_companion then
                        enqueueSubtitleLine(s.speaker or displayName, s.text, s.audio_duration, s.audio_file, lineRef, false, false, directReply)
                    end
                end
            end
        else
            enqueueSubtitleLine(displayName, reply, resTable.audio_duration, resTable.audio_file, spkRef, displayName == tes3.player.object.name, false, directReply)
        end
    end

    if resTable.trade then
        SX.setOffer(resTable.trade, targetRef, displayName)
    end
    if mwseDialogueChatActive and refreshMWSEDialogueChatBar then
        pcall(refreshMWSEDialogueChatBar)  -- Accept / Decline buttons in the dialogue menu instead of Y / N
    end

    local actList = resTable.actions or resTable.commands
    if type(actList) == "table" and #actList > 0 then
        local actorRef = targetRef or activeConversationNPC
        local actorName = (actorRef and getCleanNameForDisplay(actorRef)) or displayName or "NPC"
        for _, cmd in ipairs(actList) do
            if type(cmd) == "table" and cmd.action then
                local act = tostring(cmd.action):lower()
                local val = tonumber(cmd.value) or 0
                mwse.log("[AI CORE ACTION] Executing '%s' (val=%s) on '%s'", act, tostring(val), actorName)
                if act == "negotiated_truce" and actorRef and tostring(actorRef.id) == tostring(cmd.ref) then
                    if val >= 0 and val <= 999 and val == math.floor(val) and SX.canParleyWith(actorRef) then
                        local gold = tes3.getItemCount({ reference = tes3.player, item = "gold_001" })
                        if gold < val then
                            tes3.messageBox("You do not have the offered gold.")
                        else
                            mwscript.stopCombat({ reference = actorRef })
                            if not actorRef.mobile.inCombat then
                                if val > 0 then
                                    tes3.transferItem({ from = tes3.player, to = actorRef, item = "gold_001", count = val, playSound = false })
                                end
                                tes3.messageBox("%s stopped fighting.", actorName)
                            end
                        end
                    end
                elseif act == "guide_to_actor" and actorRef and not actorRef.mobile.inCombat then
                    local destination = findNearbyActorByNameOrId(cmd.destination_ref)
                    if destination and destination ~= actorRef and isActorWithPlayerMWSE(destination, 650)
                        and isActorWithPlayerMWSE(actorRef, 500) and destination.cell == actorRef.cell then
                        tes3.setAITravel({ reference = actorRef, destination = destination.position, reset = false })
                    end
                elseif act == "disposition" and actorRef and val ~= 0 then
                    pcall(function()
                        tes3.modDisposition({ reference = actorRef, value = val, temporary = false })
                    end)
                    tes3.messageBox("%s disposition %s%d", actorName, val > 0 and "+" or "", val)
                elseif act == "ai_follow" and actorRef then
                    pcall(function()
                        tes3.setAIFollow({ reference = actorRef, target = tes3.player, reset = true })
                    end)
                    tes3.messageBox("%s is now following you.", actorName)
                elseif act == "ai_stop_follow" and actorRef then
                    pcall(function()
                        tes3.setAIWander({ reference = actorRef, idles = { 60, 20, 10, 0, 0, 0, 0, 0 }, range = 256, duration = 12, reset = true })
                    end)
                    tes3.messageBox("%s stopped following you.", actorName)
                elseif act == "ai_flee" and actorRef then
                    -- Run AWAY from the player (a wander package used to keep them pacing nearby).
                    pcall(function()
                        if actorRef.mobile then
                            actorRef.mobile.flee = 100
                            actorRef.mobile.fight = 0
                        end
                        local from, at = tes3.player.position, actorRef.position
                        local dx, dy = at.x - from.x, at.y - from.y
                        local len = math.max(1, math.sqrt(dx * dx + dy * dy))
                        tes3.setAITravel({ reference = actorRef,
                            destination = tes3vector3.new(at.x + dx / len * 1600, at.y + dy / len * 1600, at.z), reset = true })
                    end)
                    tes3.messageBox("%s is fleeing!", actorName)
                elseif act == "heal" then
                    -- Validated by the daemon: only healers and priests send it.
                    local mp = tes3.mobilePlayer
                    pcall(function()
                        tes3.setStatistic({ reference = mp, name = "health", current = mp.health.base })
                        tes3.setStatistic({ reference = mp, name = "fatigue", current = mp.fatigue.base })
                        tes3.playSound({ sound = "restoration hit" })
                    end)
                    tes3.messageBox("%s", toGameText(actorName .. " tends your wounds."))
                elseif act == "pardon" then
                    -- Validated by the daemon: only the law (or the Thieves Guild) sends it.
                    local had = math.floor(tes3.mobilePlayer.bounty or 0)
                    pcall(function() tes3.mobilePlayer.bounty = 0 end)
                    if had > 0 then
                        tes3.messageBox("%s", toGameText(actorName .. " clears your bounty of " .. had .. " gold."))
                        recordEvent(string.format("%s cleared %s's bounty of %d gold.", actorName, tes3.player.object.name, had))
                    end
                elseif act == "train_skill" and cmd.skill_index then
                    -- One lesson, counted toward level-up like vanilla training.
                    local idx = tonumber(cmd.skill_index)
                    local before = tes3.mobilePlayer.skills[idx + 1].base
                    if before < 100 then
                        local okT, after = pcall(function() return tes3.mobilePlayer:progressSkillToNextLevel(idx) end)
                        if okT then
                            tes3.playSound({ sound = "skillraise" })
                            tes3.messageBox("%s", toGameText(actorName .. " trains your " .. tostring(cmd.skill_name or "skill") .. " to " .. tostring(after) .. "."))
                        end
                    else
                        tes3.messageBox("%s", toGameText("Your " .. tostring(cmd.skill_name or "skill") .. " is already at its peak."))
                    end
                elseif act == "ai_combat" and actorRef then
                    pcall(function()
                        if actorRef.mobile and tes3.mobilePlayer then
                            actorRef.mobile:startCombat(tes3.mobilePlayer)
                        end
                    end)
                    tes3.messageBox("%s attacks!", actorName)
                elseif act == "crime" then
                    local bounty = math.max(5, val > 0 and val or 25)
                    pcall(function()
                        tes3.triggerCrime({
                            type = tes3.crimeType.theft,
                            victim = (actorRef and actorRef.mobile) or tes3.mobilePlayer,
                            value = bounty,
                            forceDetection = true,
                        })
                    end)
                    tes3.messageBox("Crime reported (+%d bounty)!", bounty)
                elseif act == "create_note" then
                    local title = tostring(cmd.title or "Written Note")
                    local body  = tostring(cmd.text or "")
                    pcall(function()
                        local html = string.format(
                            '<DIV ALIGN="CENTER"><FONT COLOR="000000" SIZE="3" FACE="Magic Cards">%s<BR><BR></DIV>'
                            .. '<DIV ALIGN="LEFT"><FONT COLOR="000000" SIZE="3" FACE="Magic Cards">%s<BR></DIV>',
                            title, body:gsub("\n", "<BR>")
                        )
                        local noteObj = tes3.createObject({
                            objectType = tes3.objectType.book,
                            name       = title,
                            text       = html,
                            mesh       = "m\\Text_Note_01.nif",
                            icon       = "m\\Tx_note_01.tga",
                            weight     = 0.2,
                            value      = 5,
                            type       = tes3.bookType.scroll,
                        })
                        if noteObj and tes3.player then
                            mwscript.addItem({ reference = tes3.player, item = noteObj.id, count = 1 })
                            tes3.playSound({ sound = "Item Book Up" })
                        end
                    end)
                    tes3.messageBox("Received written note: %s", title)
                elseif act == "teach_spell" and cmd.spell_id then
                    -- The daemon resolved the id against Morrowind's spells; only announce what happened.
                    local spellId = tostring(cmd.spell_id)
                    local spellName = tostring(cmd.spell_name or spellId)
                    local learned = false
                    pcall(function()
                        local sp = tes3.getObject(spellId)
                        if sp and sp.objectType == tes3.objectType.spell then
                            learned = tes3.addSpell({ reference = tes3.player, spell = sp }) == true
                        end
                    end)
                    if learned then
                        tes3.playSound({ sound = "skillraise" })
                        tes3.messageBox("%s", toGameText("Learned spell: " .. spellName))
                    else
                        mwse.log("[AI CORE ACTION] teach_spell '%s' not applied (unknown or already known)", spellId)
                    end
                elseif act == "faction_join" and cmd.faction_id then
                    local facName = tostring(cmd.faction_name or cmd.faction_id)
                    local joined, blocked = false, false
                    pcall(function()
                        local fac = tes3.getFaction(tostring(cmd.faction_id))
                        if fac then
                            if fac.playerExpelled then
                                blocked = true
                            elseif not fac.playerJoined then
                                fac.playerJoined = true
                                if (fac.playerRank or -1) < 0 then fac.playerRank = 0 end
                                joined = true
                            end
                        end
                    end)
                    if joined then
                        tes3.playSound({ sound = "skillraise" })
                        tes3.messageBox("%s", toGameText("Joined the " .. facName .. "."))
                        pcall(function() if SX.checkFactionChanges() then writeEnvironmentJSON(true) end end)
                    elseif blocked then
                        tes3.messageBox("%s", toGameText("The " .. facName .. " will not take you back while you are expelled."))
                    end
                elseif act == "faction_promote" and cmd.faction_id then
                    local facName = tostring(cmd.faction_name or cmd.faction_id)
                    local newRank = nil
                    pcall(function()
                        local fac = tes3.getFaction(tostring(cmd.faction_id))
                        if fac and fac.playerJoined and not fac.playerExpelled and (fac.playerRank or 0) < 9 then
                            fac.playerRank = (fac.playerRank or 0) + 1
                            newRank = (fac.getRankName and fac:getRankName(fac.playerRank)) or ("rank " .. (fac.playerRank + 1))
                        end
                    end)
                    if newRank then
                        tes3.playSound({ sound = "skillraise" })
                        tes3.messageBox("%s", toGameText("Promoted to " .. tostring(newRank) .. " in the " .. facName .. "!"))
                        pcall(function() if SX.checkFactionChanges() then writeEnvironmentJSON(true) end end)
                    end
                elseif act == "organic_quest" then
                    local qTitle = tostring(cmd.title or "Quest")
                    pcall(function()
                        tes3.playSound({ sound = "skillraise" })
                    end)
                    tes3.messageBox("Your journal has been updated: %s", qTitle)
                elseif act == "complete_quest" then
                    local qTitle = tostring(cmd.title or "Quest")
                    pcall(function()
                        tes3.playSound({ sound = "skillraise" })
                    end)
                    tes3.messageBox("Quest completed: %s", qTitle)
                end
            else
                mwse.log("[AI CORE CMD] NPC command received: " .. tostring(cmd))
            end
        end
    end
end

sendConversationTurn = function(npcRef, promptText, isSystemMsg, receipt)
    cancelInFlightAmbientBark()
    if isThinking and isSystemMsg then return end
    if not isSystemMsg then
        if pollingTimer then pollingTimer:cancel(); pollingTimer = nil end
        if activeSocket then activeSocket:close(); activeSocket = nil end
        stopSubtitlesAndVoice()
    end
    activeConversationNPC = npcRef
    lastRequestType = "chat"
    isThinking = true
    local env, weatherStr, gameTimeStr, playerJson, nearbyJson, targetJson = buildMWSEContextSnapshot()
    writeEnvironmentJSON(false)

    local pName = (tes3.player and tes3.player.object and tes3.player.object.name) or "Player"
    local npcName = npcRef and getCleanNameForDisplay(npcRef) or "Narrator"
    local npcId = npcRef and npcRef.id or "Narrator"
    local entityType = (npcRef and npcRef.object.objectType == tes3.objectType.creature) and "Creature" or "NPC"
    local intelligence = (npcRef and npcRef.mobile) and math.floor(npcRef.mobile.attributes[2].current) or 50
    local payload = string.format(
        '{"command":"dialogue","prompt":"%s","npc":"%s","npc_id":"%s","player_name":"%s","world_id":"%s","active_cell":"%s","weather":"%s","game_time":"%s","entity_type":"%s","intelligence":"%s","system_prompt":"%s","player_data":%s,"nearby_entities":%s,"target_data":%s%s}',
        escapeJSON(promptText),
        escapeJSON(npcName),
        escapeJSON(npcId),
        escapeJSON(pName),
        escapeJSON(currentWorldId),
        escapeJSON(env.cell),
        escapeJSON(weatherStr),
        escapeJSON(gameTimeStr),
        entityType,
        tostring(intelligence),
        escapeJSON(customModInfoText),
        playerJson,
        nearbyJson,
        targetJson or "null",
        -- DIALOGUE_CHAT_VOICE=false keeps "* Chat *" in the dialogue menu text-only.
        (mwseDialogueChatActive and gameplayCfgMWSE.dialogue_chat_voice == false) and ',"voice_enabled":false' or ""
    )
    if npcRef then
        payload = payload:sub(1, -2) .. ',"instance_id":"' .. escapeJSON(npcId)
            .. '","can_parley":' .. (SX.canParleyWith(npcRef) and "true" or "false")
            .. ',"in_combat":' .. ((npcRef.mobile and npcRef.mobile.inCombat == true) and "true" or "false")
            .. ',"can_guide_actor":true}'
    end
    if receipt then
        payload = payload:sub(1, -2) .. string.format(
            ',"trade_receipt":{"npc":"%s","direction":"%s","status":"%s","id":"%s","name":"%s","count":%d}}',
            escapeJSON(npcId), receipt.direction, receipt.status, escapeJSON(receipt.item.id),
            escapeJSON(receipt.item.name or receipt.item.id), receipt.item.count)
    end
    local success, err = handleRequestPayload(payload)
    if not success then
        isThinking = false
        mwse.log("[Sentient connection ERROR] %s", tostring(err))
        SX.recordStatusError("Cannot reach the dialogue service")
        if tes3.menuMode() then tes3.messageBox("%s", "Cannot reach the dialogue service") end
        updateMWSEStatusIcon()
        return
    end
    startPolling(function(resTable)
        handleFinalDialogueResponse(resTable, npcRef, npcName)
        nextRadiantAt = socket.gettime() + math.random(10, 18)
        nextBarkAt = math.max(nextBarkAt, socket.gettime() + math.random(18, 28))
    end, npcName, npcRef, false, true)
end

sendDescribeSceneRequest = function()
    cancelInFlightAmbientBark()
    if isThinking then return end
    lastRequestType = "describe"
    isThinking = true
    local env, weatherStr, gameTimeStr, playerJson, nearbyJson = buildMWSEContextSnapshot()
    writeEnvironmentJSON(false)
    tes3.messageBox("Observing scene...")
    local payload = string.format(
        '{"command":"dialogue","prompt":"Describe what you observe in the immediate vicinity.","npc":"Narrator","npc_id":"Narrator","world_id":"%s","active_cell":"%s","weather":"%s","game_time":"%s","entity_type":"NPC","intelligence":"50","system_prompt":"%s","player_data":%s,"nearby_entities":%s}',
        escapeJSON(currentWorldId),
        escapeJSON(env.cell),
        escapeJSON(weatherStr),
        escapeJSON(gameTimeStr),
        escapeJSON(customModInfoText),
        playerJson,
        nearbyJson
    )
    local success, err = handleRequestPayload(payload)
    if not success then
        isThinking = false
        mwse.log("[Sentient connection ERROR] %s", tostring(err))
        SX.recordStatusError("Cannot reach the dialogue service")
        if tes3.menuMode() then tes3.messageBox("%s", "Cannot reach the dialogue service") end
        updateMWSEStatusIcon()
        return
    end
    startPolling(function(resTable)
        handleFinalDialogueResponse(resTable, nil, "Scene")
    end, "Scene", nil, false, true)
end

local collectMWSEListenGroup

-- Only door geometry is tested, not actors' or player's line of sight.
-- The three slabs form a finite 3D door volume; a nearby door off to the side is not a barrier.
function SX.castDoorSeparates(a, b, doors)
    for _, door in ipairs(doors) do
        local dx,dy = a.x-door.x,a.y-door.y
        local ex,ey = b.x-door.x,b.y-door.y
        local ax,ay = dx*door.c+dy*door.s,-dx*door.s+dy*door.c
        local bx,by = ex*door.c+ey*door.s,-ex*door.s+ey*door.c
        local enter,leave = 0,1
        local function clip(p0,p1,lo,hi)
            local delta=p1-p0
            if math.abs(delta) < 0.00001 then return p0 >= lo and p0 <= hi end
            local t0,t1=(lo-p0)/delta,(hi-p0)/delta
            if t0 > t1 then t0,t1=t1,t0 end
            enter,leave=math.max(enter,t0),math.min(leave,t1)
            return enter <= leave
        end
        -- Do not block an actor standing in the threshold from either side.
        if clip(ax,bx,door.minX,door.maxX) and clip(ay,by,door.minY,door.maxY)
           and clip(a.z+56,b.z+56,door.minZ,door.maxZ)
           and enter > 0.015 and leave < 0.985 then return true end
    end
    return false
end

function SX.castClosedDoors(cell, pPos, radius)
    local doors = {}
    if not cell or not cell.isInterior then return doors end
    for ref in cell:iterateReferences(tes3.objectType.door) do
        local ok, entry = pcall(function()
            if ref.disabled or ref.deleted or not ref.object or ref.object.isLocationMarker
               or ref.destination or ref.position:distance(pPos) > radius + 250 then return nil end
            local pos, closed = ref.position, ref.startingOrientation
            local lock = ref.lockNode
            local locked = lock and lock.locked == true
            local turn = ref.orientation.z - closed.z
            -- Standard MWSE swing doors expose their current and editor rotations.
            if not locked and math.cos(turn) < math.cos(math.rad(35)) then return nil end
            local box, scale = ref.object.boundingBox, ref.scale or 1
            local x0,x1 = box.min.x*scale,box.max.x*scale
            local y0,y1 = box.min.y*scale,box.max.y*scale
            local height=(box.max.z-box.min.z)*scale
            if height < 35 or x1 <= x0 or y1 <= y0 then return nil end
            return {x=pos.x,y=pos.y,c=math.cos(closed.z),s=math.sin(closed.z),
                    minX=x0,maxX=x1,minY=y0,maxY=y1,minZ=pos.z-12,maxZ=pos.z+height}
        end)
        if ok and entry then doors[#doors+1]=entry end
    end
    return doors
end

local function collectAllMWSEListenGroups(maxRadius)
    local cell = tes3.getPlayerCell()
    if not cell or not tes3.player then return {} end
    local pPos = tes3.player.position
    local limitDist = maxRadius or 1800
    local pairDist = SX.PAIR_RANGE
    local interior = cell.isInterior == true
    local closedDoors = SX.castClosedDoors(cell, pPos, limitDist)

    local candidates = {}
    SX.forEachSpaceRef(function(ref)
        if not ref.disabled and isActorWithPlayerMWSE(ref, limitDist)
           and not (ref.mobile and ref.mobile.inCombat) then
            if (not interior or math.abs(ref.position.z - pPos.z) <= 160)
               and not SX.castDoorSeparates(pPos, ref.position, closedDoors) then
                table.insert(candidates, {ref=ref, dist=ref.position:distance(pPos)})
            end
        end
    end)
    if #candidates < 2 then return {} end
    table.sort(candidates, function(a, b) return a.dist < b.dist end)

    -- Consider each nearby anchor independently. An early pair must not consume a possible third speaker.
    local groups, seen = {}, {}
    local order = {}
    for i, entry in ipairs(candidates) do order[entry.ref] = i end
    local function addGroup(group, minDist, ranked)
        if #group < 2 then return end
        local indices = {}
        for _, ref in ipairs(group) do indices[#indices + 1] = order[ref] end
        table.sort(indices)
        local key = table.concat(indices, ",")
        if seen[key] then return end
        seen[key] = true
        if ranked then ranked[#ranked + 1] = {group=group, minDist=minDist, order=#ranked+1}
        else groups[#groups + 1] = group end
    end
    local activeValid, activeSeen = {}, {}
    for _, ref in ipairs(currentListeningToConversationNPCs or {}) do
        if #activeValid >= 5 then break end
        if order[ref] and not activeSeen[ref] then
            activeSeen[ref] = true
            activeValid[#activeValid + 1] = ref
        end
    end
    addGroup(activeValid)

    local clusters = {}
    -- Existing hearing, spacing and LOS rules apply. This only changes the groups offered to the director.
    for i = 1, math.min(#candidates, 20) do
        local entry, neighbors = candidates[i], {}
        local anchor = entry.ref
        for _, otherEntry in ipairs(candidates) do
            local other = otherEntry.ref
            if other ~= anchor then
                local d = other.position:distance(anchor.position)
                -- Indoors, candidates are in the same cell, within earshot and on this level.
                -- Outdoors retain a tighter cluster so spread-out actors do not form a scene.
                if interior or d <= pairDist then
                    neighbors[#neighbors + 1] = {ref=other,dist=d,playerDist=otherEntry.dist}
                end
            end
        end
        table.sort(neighbors, function(a,b) return a.dist < b.dist end)
        local group, minDist = {anchor}, entry.dist
        for _, item in ipairs(neighbors) do
            if #group >= 5 then break end
            group[#group+1] = item.ref
            minDist = math.min(minDist,item.playerDist)
        end
        addGroup(group,minDist,clusters)
    end
    table.sort(clusters,function(a,b)
        if #a.group ~= #b.group then return #a.group > #b.group end
        if a.minDist ~= b.minDist then return a.minDist < b.minDist end
        return a.order < b.order
    end)
    for _, entry in ipairs(clusters) do
        if #groups >= 4 then break end
        groups[#groups + 1] = entry.group
    end
    local counts = {}
    for _, group in ipairs(groups) do counts[#counts + 1] = tostring(#group) end
    mwse.log("[Sentient] Cast scan: nearby=%d candidate sizes=%s", #candidates, table.concat(counts, ","))
    return groups
end

collectMWSEListenGroup = function(maxRadius, minCount)
    local best = {}
    for _, group in ipairs(collectAllMWSEListenGroups(maxRadius)) do
        if #group > #best then best = group end
    end
    if #best < (minCount or 1) then return {} end
    return best
end

local function serializeListenParticipants(npcs)
    local parts = {}
    for i = 1, math.min(#npcs, 5) do
        local ref = npcs[i]
        local obj = ref.object
        if obj then
            local raceStr = obj.race and obj.race.name or "None"
            local classStr = obj.class and obj.class.name or "None"
            local genderStr = obj.female and "Female" or "Male"
            local factionStr = "None"
            if obj.faction then
                local factionObj = type(obj.faction) == "string" and tes3.getFaction(obj.faction) or obj.faction
                if factionObj then
                    local rankIndex = obj.factionRank or 0
                    local rankName = factionObj.ranks[rankIndex + 1] and factionObj.ranks[rankIndex + 1].name or "Member"
                    factionStr = factionObj.name .. " (" .. rankName .. ")"
                end
            end
            local distP = math.floor(ref.position:distance(tes3.player.position))
            local losP = false
            pcall(function()
                losP = tes3.testLineOfSight({ reference1 = ref, reference2 = tes3.player }) == true
            end)
            local detP = false
            pcall(function()
                if losP and ref.mobile and ref.mobile.isPlayerDetected == true then
                    detP = true
                end
            end)
            table.insert(parts, string.format(
                '{"id":"%s","name":"%s","type":"%s","race":"%s","gender":"%s","class":"%s","faction":"%s","level":%d,"distance_to_player":%d,"los_to_player":%s,"detected_player":%s}',
                escapeJSON(ref.id),
                escapeJSON(getCleanNameForDisplay(ref)),
                (obj.objectType == tes3.objectType.npc) and "NPC" or "Creature",
                escapeJSON(raceStr),
                genderStr,
                escapeJSON(classStr),
                escapeJSON(factionStr),
                obj.level or 1,
                distP,
                losP and "true" or "false",
                detP and "true" or "false"
            ))
        end
    end
    return "[" .. table.concat(parts, ",") .. "]"
end

local function serializeListenGroupsJSON(groups)
    local parts = {}
    for _, g in ipairs(groups or {}) do
        if type(g) == "table" and #g >= 2 then
            table.insert(parts, serializeListenParticipants(g))
        end
    end
    return "[" .. table.concat(parts, ",") .. "]"
end

local function enqueueMultiSpeakerLines(resTable, fallbackList)
    if not resTable then return end
    local startIdx = (streamedSentenceCount or 0) + 1
    if type(resTable.lines) == "table" and #resTable.lines > 0 then
        for i = startIdx, #resTable.lines do
            local line = resTable.lines[i]
            if line and line.text and line.text ~= "" then
                local spk = line.speaker or (fallbackList[1] and getCleanNameForDisplay(fallbackList[1])) or "Resident"
                local spkRef = findNearbyActorByNameOrId(line.speaker_id) or findNearbyActorByNameOrId(spk) or fallbackList[1]
                enqueueSubtitleLine(spk, line.text, line.audio_duration, line.audio_file, spkRef, false)
            end
        end
        return
    end
    if startIdx > 1 then return end
    if resTable.reply and resTable.reply ~= "" then
        local spk = (resTable.subtitle and resTable.subtitle.speaker)
            or (fallbackList[1] and getCleanNameForDisplay(fallbackList[1]))
            or "Resident"
        enqueueSubtitleLine(spk, resTable.reply, resTable.audio_duration, resTable.audio_file, fallbackList[1], false)
    end
end

sendListenRequest = function(isAutoContinue)
    if (not isAutoContinue) and continuousMWSEListen then
        continuousMWSEListen = false  -- L switches listening off (endConversation leaves the toggles alone)
        endConversation(true)
        SX.setStatusNotice("Eavesdropping off")
        updateMWSEStatusIcon()
        return
    end
    cancelInFlightAmbientBark()
    if isThinking then return end

    -- L starts or stops eavesdropping; it does not open the microphone.
    if not isAutoContinue then
        continuousMWSEListen = true
        nextListenContinueAt = 0
        SX.setStatusNotice("Eavesdropping on")
        updateMWSEStatusIcon()
    end

    local prevIdParts = {}
    for _, ref in ipairs(currentListeningToConversationNPCs or {}) do
        local okId, rid = pcall(function()
            return ref and (ref.id or (ref.object and ref.object.id))
        end)
        if okId and rid and rid ~= "" then
            table.insert(prevIdParts, string.format('"%s"', escapeJSON(rid)))
        end
    end
    local prevIdsJson = "[" .. table.concat(prevIdParts, ",") .. "]"

    local npcs
    if isListeningToConversation then
        local valid = {}
        for _, ref in ipairs(currentListeningToConversationNPCs or {}) do
            if isLivingNPCOrCreature(ref) and ref.position:distance(tes3.player.position) <= 1200 then
                table.insert(valid, ref)
            end
        end
        if #valid < 2 then
            isListeningToConversation = false
            currentListeningToConversationNPCs = {}
            listenSceneRound = 0
            updateMWSEStatusIcon()
        else
            currentListeningToConversationNPCs = valid
        end
    end

    local isContinueFlag = isListeningToConversation and (#(currentListeningToConversationNPCs or {}) >= 2)
    local allGroups
    if not isContinueFlag then
        npcs = collectMWSEListenGroup(SX.HEAR_RANGE, 2, not isAutoContinue)
        if #npcs >= 2 then
            currentListeningToConversationNPCs = npcs
            listenSceneRound = 1
            allGroups = collectAllMWSEListenGroups(SX.HEAR_RANGE)
        else
            allGroups = collectAllMWSEListenGroups(SX.HEAR_RANGE)
            if allGroups[1] and #allGroups[1] >= 2 then
                npcs = allGroups[1]
                currentListeningToConversationNPCs = npcs
                listenSceneRound = 1
            else
                -- No 2+ NPC conversation group right now: trigger an ambient bark instead while keeping [L] mode active
                listenSceneRound = 0
                local nowT = socket.gettime()
                if tryTriggerMWSEAmbientBark and ((not isAutoContinue) or nowT >= nextBarkAt) then
                    if tryTriggerMWSEAmbientBark(not isAutoContinue, nil, not isAutoContinue) then
                        nextBarkAt = nowT + math.random(8, 14)
                    end
                end
                updateMWSEStatusIcon()
                return
            end
        end
    else
        npcs = currentListeningToConversationNPCs
        listenSceneRound = (listenSceneRound or 1) + 1
        allGroups = collectAllMWSEListenGroups(SX.HEAR_RANGE)
    end

    lastRequestType = "listen_to_conversation"
    isThinking = true
    local env, weatherStr, gameTimeStr, playerJson, nearbyJson = buildMWSEContextSnapshot()
    writeEnvironmentJSON(false)
    stageMWSEConversationActors(npcs[1])
    local cellName = env.cell or "Vvardenfell"
    local continueStr = isContinueFlag and "true" or "false"
    local payload = string.format(
        '{"command":"listen_to_conversation","world_id":"%s","active_cell":"%s","weather":"%s","game_time":"%s","is_continue":"%s","scene_round":%d,"participants":%s,"candidate_groups":%s,"previous_participants":%s,"player_data":%s,"nearby_entities":%s}',
        escapeJSON(currentWorldId),
        escapeJSON(cellName),
        escapeJSON(weatherStr),
        escapeJSON(gameTimeStr),
        continueStr,
        math.floor(tonumber(listenSceneRound) or 1),
        serializeListenParticipants(npcs),
        serializeListenGroupsJSON(allGroups),
        prevIdsJson,
        playerJson,
        nearbyJson
    )
    isListeningToConversation = true
    continuousMWSEListen = true
    nextListenContinueAt = 0
    updateMWSEStatusIcon()
    local success, err = handleRequestPayload(payload)
    if not success then
        isThinking = false
        isListeningToConversation = false
        currentListeningToConversationNPCs = {}
        listenSceneRound = 0
        updateMWSEStatusIcon()
        tes3.messageBox("Listen error: %s", tostring(err))
        return
    end
    startPolling(function(resTable)
        if resTable and resTable.bark == true then
            isListeningToConversation = false
            currentListeningToConversationNPCs = {}
            listenSceneRound = 0
            continuousMWSEListen = true
            local barkRef = findNearbyActorByNameOrId(resTable.speaker_id)
                or findNearbyActorByNameOrId(resTable.speaker)
                or npcs[1]
            if resTable.self_interlude then
                local speaker = resTable.speaker or resTable.display_name or "Resident"
                local actual = findNearbyActorByNameOrId(resTable.speaker_id)
                if not SX.enqueueBarkInterlude(resTable, speaker, actual) then return end
            elseif resTable.reply and resTable.reply ~= "" and not shownStreamedSentences then
                enqueueSubtitleLine(
                    resTable.speaker or resTable.display_name or (barkRef and getCleanNameForDisplay(barkRef)) or "Resident",
                    resTable.reply,
                    resTable.audio_duration,
                    resTable.audio_file,
                    barkRef,
                    false,
                    true
                )
            end
            if barkRef then
                local barkKey = tostring(barkRef.id or (barkRef.object and barkRef.object.id) or "")
                if barkKey ~= "" then
                    npcBarkCooldowns[barkKey] = socket.gettime()
                end
            end
            nextRadiantAt = socket.gettime() + math.random(10, 18)
            nextBarkAt = math.max(nextBarkAt, socket.gettime() + math.random(16, 24))
            mwse.log("[AI CORE HUB] DM listen director cast ambient bark: %s", tostring(resTable.speaker or resTable.display_name or resTable.speaker_id or "Resident"))
            updateMWSEStatusIcon()
            return
        end

        if resTable and type(resTable.active_speaker_ids) == "table" and #resTable.active_speaker_ids >= 2 then
            local resolvedRefs = {}
            local seenResolved = {}
            for _, spkId in ipairs(resTable.active_speaker_ids) do
                local ref = findNearbyActorByNameOrId(spkId)
                if ref and not seenResolved[ref] then
                    seenResolved[ref] = true
                    table.insert(resolvedRefs, ref)
                end
            end
            if resTable.scene_action == "switch_group" and #resolvedRefs >= 2 then
                currentListeningToConversationNPCs = resolvedRefs
                isListeningToConversation = true
                listenSceneRound = tonumber(resTable.scene_round) or 1
                mwse.log("[AI CORE HUB] DM listen director switched group (%d actors, round=%d).", #resolvedRefs, listenSceneRound)
                stageMWSEConversationActors(resolvedRefs[1])
            elseif resTable.scene_round then
                listenSceneRound = tonumber(resTable.scene_round) or listenSceneRound
            end
        elseif resTable and resTable.scene_round then
            listenSceneRound = tonumber(resTable.scene_round) or listenSceneRound
        end

        local activeGroup = (currentListeningToConversationNPCs and #currentListeningToConversationNPCs > 0) and currentListeningToConversationNPCs or npcs
        enqueueMultiSpeakerLines(resTable, activeGroup)
        nextRadiantAt = socket.gettime() + math.random(10, 18)
        nextBarkAt = math.max(nextBarkAt, socket.gettime() + math.random(16, 24))
        updateMWSEStatusIcon()
    end, npcs[1] and getCleanNameForDisplay(npcs[1]) or "Resident", npcs[1], false, not isAutoContinue)
end

-- Send something the player said (spoken into the mic or typed) to the right listener.
-- MIC_TARGET_MODE "open": keep talking to the current partner (or whoever is nearest).
-- MIC_TARGET_MODE "look": whoever is under the crosshair right now becomes the partner.
function SX.openMicGroupTurn(text, pName, first)
    if not first then return false end
    local group = nil
    local function consider(candidate)
        if not candidate or #candidate < 2 then return end
        local found, unique, ordered = false, {[first]=true}, {first}
        for _, ref in ipairs(candidate) do
            if ref == first then found = true end
            if not unique[ref] and SX.canHear(ref, SX.HEAR_RANGE) and isLivingNPCOrCreature(ref) and #ordered < 5 then
                unique[ref] = true
                ordered[#ordered+1] = ref
            end
        end
        if found and #ordered > 1 and (not group or #ordered > #group) then group = ordered end
    end
    consider(currentListeningToConversationNPCs)
    consider(activeRadiantNPCs)
    consider(collectMWSEListenGroup(SX.HEAR_RANGE, 2, true))
    for _, eligible in ipairs(collectAllMWSEListenGroups(SX.HEAR_RANGE)) do consider(eligible) end
    if not group then return false end
    cancelInFlightAmbientBark()
    stopSubtitlesAndVoice()
    if activeConversationNPC then releaseMWSEConversationPartner() end
    isListeningToConversation = false
    currentListeningToConversationNPCs = {}
    activeRadiantNPCs = group
    local env, weather, clock, playerJson, nearbyJson = buildMWSEContextSnapshot()
    local payload = string.format(
        '{"command":"listen_to_conversation","world_id":"%s","active_cell":"%s","weather":"%s","game_time":"%s","participants":%s,"player_utterance":"%s","open_mic_group":true,"player_data":%s,"nearby_entities":%s}',
        escapeJSON(currentWorldId),escapeJSON(env.cell),escapeJSON(weather),escapeJSON(clock),
        serializeListenParticipants(group),escapeJSON(text),playerJson,nearbyJson)
    isThinking = true
    if not handleRequestPayload(payload) then
        isThinking = false
        activeRadiantNPCs = {}
        return false
    end
    enqueueSubtitleLine(pName,text,nil,nil,tes3.player,true)
    startPolling(function(res)
        if not res or res.status ~= "ok" then
            activeRadiantNPCs = {}
            return
        end
        enqueueMultiSpeakerLines(res,group)
    end, getCleanNameForDisplay(first), first, false, true)
    return true
end

local function routeMWSEPlayerLine(text, pName, fromOpenMic)
    -- Every line picks its listener again: a named NPC, the one under the crosshair, or the
    -- best-placed NPC in front of the player (see SX.pickListener).
    local listener, how = SX.pickListener(text, activeConversationNPC)
    if SX.directTalk and activeConversationNPC and isActorWithPlayerMWSE(activeConversationNPC, MWSE_CONVERSATION_RANGE) then
        listener, how = activeConversationNPC, "direct key"
    end
    local lower = text:lower()
    if activeConversationNPC and (lower:match("^ask .+ what ") or lower:match("^invite .+ join") or lower:match("^let .+ join")) then
        listener, how = activeConversationNPC, "invitation"
    end
    if fromOpenMic and not SX.directTalk and SX.openMicGroupTurn(text,pName,listener) then return end
    if listener ~= activeConversationNPC then
        if activeConversationNPC then releaseMWSEConversationPartner() end
        activeConversationNPC = listener
        if listener then
            mwse.log("[AI CORE HUB] Open mic routed to %s (%s)", tostring(getCleanNameForDisplay(listener)), tostring(how))
        end
    end
    if activeConversationNPC then
        -- sendConversationTurn clears the old subtitles and voices first, so the player's own line is
        -- queued after it; queued before, that clear wiped it before it was ever shown.
        sendConversationTurn(activeConversationNPC, text, false)
        enqueueSubtitleLine(pName, text, nil, nil, tes3.player, true)
        return
    end
    enqueueSubtitleLine(pName, text, nil, nil, tes3.player, true)
    lastRequestType = "player_speak"
    isThinking = true
    local env, weatherStr, gameTimeStr, playerJson, nearbyJson = buildMWSEContextSnapshot()
    writeEnvironmentJSON(false)
    local spkPayload = string.format(
        '{"command":"player_speak","mode":"player_speak","prompt":"%s","npc":"%s","npc_id":"player","world_id":"%s","active_cell":"%s","weather":"%s","game_time":"%s","entity_type":"Player","player_data":%s,"nearby_entities":%s}',
        escapeJSON(text),
        escapeJSON(pName),
        escapeJSON(currentWorldId),
        escapeJSON(env.cell),
        escapeJSON(weatherStr),
        escapeJSON(gameTimeStr),
        playerJson,
        nearbyJson
    )
    local okSpk, spkErr = handleRequestPayload(spkPayload)
    if not okSpk then
        isThinking = false
        tes3.messageBox("Voice speak error: %s", tostring(spkErr))
    else
        -- Nobody was placed to answer: remember the line so K can make someone answer it.
        SX.lastPlayerLine = { text = text, at = socket.gettime(), unanswered = true }
        startPolling(function(spkRes)
            if spkRes and spkRes.display_name and spkRes.display_name ~= pName then
                -- A bystander answered: show the reply and make them the partner.
                handleFinalDialogueResponse(spkRes, nil, pName)
                local ref = findNearbyActorByNameOrId(spkRes.speaker_id) or findNearbyActorByNameOrId(spkRes.display_name)
                if ref then activeConversationNPC = ref end
                SX.lastPlayerLine = nil
            end
            -- When nobody answered, the reply is the player's own line, already on screen.
            nextRadiantAt = socket.gettime() + math.random(10, 18)
            nextBarkAt = math.max(nextBarkAt, socket.gettime() + math.random(18, 28))
        end, pName, nil, false, true)
    end
end

-- The mic stays on through errors (only V turns it off): say what went wrong once, then retry quietly.
function SX.micRetryLater(reason, statusMessage)
    local detail = tostring(reason or "no answer")
    if not SX.micFailing or detail ~= SX.micFailureReason then
        mwse.log("[Sentient microphone ERROR] %s", detail)
        SX.recordStatusError(statusMessage or "Microphone could not start")
    end
    SX.micFailureReason = detail
    SX.micFailing = true
    SX.micRetryAt = socket.gettime() + 5
end

startHandsFreeMWSEListen = function()
    if isThinking or micRecording or (not micToggleActive) then return end
    local now = socket.gettime()
    if now < (SX.micRetryAt or 0) or now < (SX.micEarliestCapture or 0) then return end
    local pName = (tes3.player and tes3.player.object and tes3.player.object.name) or "Player"
    if activeConversationNPC and not isActorWithPlayerMWSE(activeConversationNPC, MWSE_CONVERSATION_RANGE) then
        releaseMWSEConversationPartner()
    end

    -- Legacy commands ("record_microphone_start" / "record_microphone_stop") remain supported in backend;
    -- hands-free toggle uses "listen_for_speech" which auto-sends on speech silence.
    micRecording = true
    micReadyMWSE = false
    isThinking = true
    updateMWSEStatusIcon()

    local payload = string.format(
        '{"command":"listen_for_speech","world_id":"%s","player_name":"%s","timeout":12}',
        escapeJSON(currentWorldId),
        escapeJSON(pName)
    )
    local success, err = handleRequestPayload(payload)
    if not success then
        isThinking = false
        micRecording = false
        SX.micRetryLater(err)
        updateMWSEStatusIcon()
        return
    end
    startPolling(function(resTable)
        micRecording = false
        micReadyMWSE = false
        updateMWSEStatusIcon()
        if not micToggleActive then
            return
        end
        local status = resTable and resTable.status
        if status == "no_speech" then
            SX.micFailing = false  -- nothing said; the mic stays on and listens again
            local nowT = socket.gettime()
            if (not SX.ambientOff) and (activeConversationNPC == nil) and (not isListeningToConversation)
               and (#subtitleQueue == 0) and (not activeSubtitleVisible)
               and (not tes3.menuMode()) and (not isPlayerWeaponOrSpellReady())
               and (nowT - (SX.lastAmbientWithMicAt or 0)) >= 12 then
                if SX.tryStartRadiant and SX.tryStartRadiant(nowT) then
                    SX.lastAmbientWithMicAt = nowT
                elseif nowT >= nextBarkAt and SX.tryIdleSoloBark(nowT) then
                    SX.lastAmbientWithMicAt = nowT
                end
            end
            return
        end
        local transcript = resTable and resTable.transcript
        if transcript and transcript ~= "" then
            SX.micFailing = false
            routeMWSEPlayerLine(transcript, pName, true)
        elseif resTable and resTable.error then
            SX.micRetryLater(resTable.error, resTable.reply)
        end
    end, pName, tes3.player)
end

sendMicrophoneToggle = function()
    if micToggleActive then
        micToggleActive = false
        if micRecording then
            cancelActiveMWSEMicListen()
            if pollingTimer then
                pollingTimer:cancel()
                pollingTimer = nil
            end
            if activeSocket then
                activeSocket:close()
                activeSocket = nil
            end
            isThinking = false
        end
        if activeConversationNPC and (not isThinking) then
            releaseMWSEConversationPartner()
        end
        updateMWSEStatusIcon()
        return
    end

    cancelInFlightAmbientBark()
    SX.directTalk = false
    micToggleActive = true
    local joiningOverheard = (activeConversationNPC == nil) and (isListeningToConversation or (#currentListeningToConversationNPCs > 0) or (#activeRadiantNPCs > 0))
    if joiningOverheard then
        local ray = tes3.rayTest({ position = tes3.getPlayerEyePosition(), direction = tes3.getPlayerEyeVector(), useGeom = true })
        local lookTarget = (ray and ray.reference and isLivingNPCOrCreature(ray.reference) and ray.reference.position:distance(tes3.player.position) <= 650) and ray.reference or nil
        local joinTarget = lookTarget
            or (isActorWithPlayerMWSE(lastHeardMWSEActor, 900) and lastHeardMWSEActor)
            or (isActorWithPlayerMWSE(currentListeningToConversationNPCs[1], MWSE_CONVERSATION_RANGE) and currentListeningToConversationNPCs[1])
            or (isActorWithPlayerMWSE(activeRadiantNPCs[1], MWSE_CONVERSATION_RANGE) and activeRadiantNPCs[1])
            or findNearestConversableMWSE(650)
        if pollingTimer then pollingTimer:cancel(); pollingTimer = nil end
        if activeSocket then activeSocket:close(); activeSocket = nil end
        isThinking = false
        isListeningToConversation = false  -- the overheard scene pauses; listening (L) stays on and resumes after
        nextListenContinueAt = 0
        listenSceneRound = 0
        currentListeningToConversationNPCs = {}
        activeRadiantNPCs = {}
        stopSubtitlesAndVoice()
        if joinTarget then
            activeConversationNPC = joinTarget
            writeEnvironmentJSON()
            stageMWSEConversationActors(activeConversationNPC)
        end
        updateMWSEStatusIcon()
        startHandsFreeMWSEListen()
        return
    end
    if activeConversationNPC and not isActorWithPlayerMWSE(activeConversationNPC, MWSE_CONVERSATION_RANGE) then
        releaseMWSEConversationPartner()
    end
    if isThinking or (#subtitleQueue > 0) or activeSubtitleVisible then
        updateMWSEStatusIcon()
        return
    end
    stopSubtitlesAndVoice()
    updateMWSEStatusIcon()
    startHandsFreeMWSEListen()
end

-- Y / N answer the pending offer of the NPC who made it (not whoever the mic talks to now).
-- The player must be close to that NPC; the offer stays until answered or walked away from.
function SX.executeTrade(direction, item, player, npc)
    if not player or not npc or npc == player then return false, "The trading partner is no longer available." end
    local giver, receiver
    if direction == "player_to_npc" then giver, receiver = player, npc
    elseif direction == "npc_to_player" then giver, receiver = npc, player
    else return false, "Invalid trade direction." end
    local function count(ref)
        return tes3.getItemCount({ reference = ref, item = item.id })
    end
    local okG, had = pcall(count, giver)
    local okR, before = pcall(count, receiver)
    if not okG or not okR or type(had) ~= "number" or type(before) ~= "number" then
        return false, "Trade inventory could not be read."
    end
    if had < item.count then
        return false, direction == "player_to_npc" and "You no longer have the offered amount."
            or "They no longer have the offered amount."
    end
    local ok, result = pcall(tes3.transferItem,
        { from = giver, to = receiver, item = item.id, count = item.count, playSound = false })
    local okA, afterG = pcall(count, giver)
    local okB, afterR = pcall(count, receiver)
    if okA and okB and afterG == had - item.count and afterR == before + item.count then return true end
    mwse.log("[Sentient trade ERROR] %s, %s x%d: %s; inventories before %s/%s, after %s/%s.",
        direction, item.id, item.count, tostring(result), tostring(had), tostring(before), tostring(afterG), tostring(afterR))
    return false, "The game did not confirm the full transfer. Check your inventory before trying again."
end

function SX.resolveTrade(accept)
    local trade = SX.pendingTrade
    if not trade then return false end
    local target, tooFar = SX.offerTargetInReach()
    if tooFar then
        tes3.messageBox("%s", toGameText("Step closer to " .. tostring(SX.offerName or getCleanNameForDisplay(tooFar)) .. " to answer."))
        return true
    end
    if isThinking and not micRecording then
        tes3.messageBox("Wait until the current reply finishes, then answer the offer.")
        return true
    end
    local sender = SX.offerName or (target and getCleanNameForDisplay(target)) or "NPC"
    local itemName = formatItemListNames({trade.item})
    SX.clearOffer() -- consume once, even if the native engine refuses the transfer
    if not target then
        tes3.messageBox("The trading partner is no longer available.")
        return true
    end
    local outgoing = trade.direction == "player_to_npc"
    if accept then
        local success, why = SX.executeTrade(trade.direction, trade.item, tes3.player, target)
        if not success then
            tes3.messageBox("%s", toGameText(why))
            return true
        end
        tes3.playSound({ sound = trade.item.id == "gold_001" and "Item Gold Up" or "Item Misc Up" })
        tes3.messageBox("%s", toGameText(outgoing and ("You gave " .. itemName .. " to " .. sender .. ".")
            or ("You received " .. itemName .. " from " .. sender .. ".")))
    else
        tes3.messageBox("%s", toGameText(outgoing and ("You kept " .. itemName .. ".")
            or ("You declined " .. itemName .. " from " .. sender .. ".")))
    end
    trade.status = accept and "moved" or "declined"
    if micRecording then
        cancelActiveMWSEMicListen()
        if pollingTimer then pollingTimer:cancel(); pollingTimer = nil end
        if activeSocket then activeSocket:close(); activeSocket = nil end
        isThinking = false
    end
    sendConversationTurn(target, "[Trade receipt]", true, trade)
    return true
end

local function handleAcceptOrGive() return SX.resolveTrade(true) end
local function handleRefuseOrDecline() return SX.resolveTrade(false) end

local function pickMWSEBarkCandidate(ignoreCooldown)
    if not tes3.player then return nil end
    local cell = tes3.getPlayerCell()
    if not cell then return nil end

    local now = socket.gettime()
    local seenCandidates = {}
    local allCandidates = {}

    SX.forEachSpaceRef(function(ref)
        if ref ~= tes3.player
           and not ref.disabled
           and ref.object
           and isLivingNPCOrCreature(ref) then
            local dist = ref.position:distance(tes3.player.position)
            if dist <= 650 then
                local key = tostring(ref.id or ref.object.id or "")
                if ignoreCooldown or (now - (npcBarkCooldowns[key] or -999)) >= 120 then
                    local losP = false
                    pcall(function()
                        losP = tes3.testLineOfSight({ reference1 = ref, reference2 = tes3.player }) == true
                    end)
                    local detP = false
                    pcall(function()
                        if losP and ref.mobile and ref.mobile.isPlayerDetected == true then
                            detP = true
                        end
                    end)
                    local entry = {
                        ref = ref,
                        dist = dist,
                        losP = losP,
                        detP = detP,
                    }
                    -- Only someone the player can hear: in sight, or close by (not behind a wall).
                    if losP or dist <= 300 then
                        table.insert(allCandidates, entry)
                    end
                    if losP and detP and dist <= 450 then
                        table.insert(seenCandidates, entry)
                    end
                end
            end
        end
    end)

    if #seenCandidates > 0 then
        table.sort(seenCandidates, function(a, b) return a.dist < b.dist end)
        local chosen = seenCandidates[1]
        local barkMode = (math.random(100) <= 65) and "pass_by" or "self"
        return chosen.ref, barkMode, math.floor(chosen.dist), chosen.losP, chosen.detP
    end

    if #allCandidates > 0 then
        local chosen = allCandidates[math.random(#allCandidates)]
        return chosen.ref, "self", math.floor(chosen.dist), chosen.losP, chosen.detP
    end

    return nil
end

function SX.enqueueBarkInterlude(packet, speaker, actor)
    if packet.bark_streamed then return true end
    local replies = packet.bark_lines
    if not actor or type(replies) ~= "table" or #replies ~= 3 then
        mwse.log("[Sentient bark ERROR] " .. tostring(speaker) .. ": missing speaker or expected three replies.")
        return false
    end
    local audioCount = 0
    for i = 1, 3 do
        local line = replies[i]
        if type(line) ~= "table" or type(line.text) ~= "string" or not line.text:find("%S") then
            mwse.log("[Sentient bark ERROR] " .. tostring(speaker) .. ": invalid reply " .. tostring(i) .. "/3.")
            return false
        end
        if line.audio_file ~= nil or line.audio_duration ~= nil then
            if type(line.audio_file) ~= "string" or line.audio_file == "" or
                not tonumber(line.audio_duration) or tonumber(line.audio_duration) <= 0 then
                mwse.log("[Sentient bark ERROR] " .. tostring(speaker) .. ": invalid audio for reply " .. tostring(i) .. "/3.")
                return false
            end
            audioCount = audioCount + 1
        end
    end
    if audioCount ~= 0 and audioCount ~= 3 then
        mwse.log("[Sentient bark ERROR] " .. tostring(speaker) .. ": incomplete three-reply audio.")
        return false
    end
    for i = 1, 3 do
        local line = replies[i]
        enqueueSubtitleLine(speaker, line.text, line.audio_duration, line.audio_file, actor, false, true)
    end
    return true
end

tryTriggerMWSEAmbientBark = function(forceImmediate, selfInterlude, foreground)
    local chosenRef, barkMode, distInt, losP, detP = pickMWSEBarkCandidate(false)
    if (not chosenRef) and forceImmediate then
        chosenRef, barkMode, distInt, losP, detP = pickMWSEBarkCandidate(true)
    end
    if not chosenRef then return false end

    local npcName = getCleanNameForDisplay(chosenRef)
    local npcId = tostring(chosenRef.id or (chosenRef.object and chosenRef.object.id) or "")
    local actorKey = npcId

    isThinking = true
    local env, weatherStr, gameTimeStr, playerJson, nearbyJson = buildMWSEContextSnapshot()
    local targetJson = serializeTargetNPC(chosenRef)
    local cellName = (env and env.cell) or "Vvardenfell"
    selfInterlude = selfInterlude or barkMode == "self"
    local forceClause = (forceImmediate and ',"force_immediate":true' or '') .. (selfInterlude and ',"self_interlude":true' or '')
    if selfInterlude then barkMode = "self" end

    local entityType = (chosenRef.object and chosenRef.object.objectType == tes3.objectType.creature) and "Creature" or "NPC"
    local payload = string.format(
        '{"command":"ambient_bark","world_id":"%s","active_cell":"%s","weather":"%s","game_time":"%s","npc":"%s","npc_id":"%s","entity_type":"%s","bark_mode":"%s","distance_to_player":%d,"los_to_player":%s,"detected_player":%s%s,"target_data":%s,"player_data":%s,"nearby_entities":%s}',
        escapeJSON(currentWorldId),
        escapeJSON(cellName),
        escapeJSON(weatherStr),
        escapeJSON(gameTimeStr),
        escapeJSON(npcName),
        escapeJSON(npcId),
        escapeJSON(entityType),
        escapeJSON(barkMode),
        distInt or 0,
        losP and "true" or "false",
        detP and "true" or "false",
        forceClause,
        targetJson or "null",
        playerJson or "{}",
        nearbyJson or "[]"
    )

    mwse.log(
        "[AI CORE HUB] Triggering ambient bark (%s) for %s [%s] (dist=%d, los=%s, det=%s)",
        tostring(barkMode), tostring(npcName), tostring(npcId), distInt or 0, tostring(losP), tostring(detP)
    )

    local success, err = handleRequestPayload(payload)
    if not success then
        isThinking = false
        mwse.log("[AI CORE HUB] Ambient bark request failed: %s", tostring(err))
        return false
    end

    startPolling(function(resTable)
        if not resTable or resTable.status == "skipped" or activeConversationNPC then
            return
        end
        if isPlayerWeaponOrSpellReady() then
            return
        end
        local actorValid = false
        pcall(function()
            actorValid = isLivingNPCOrCreature(chosenRef)
        end)
        if not actorValid then
            return
        end
        if resTable.status == "error" then
            mwse.log("[Sentient bark ERROR] " .. tostring(npcName) .. ": " .. tostring(resTable.reason))
            return
        end
        if selfInterlude then
            if not SX.enqueueBarkInterlude(resTable, resTable.speaker or npcName, chosenRef) then return end
            npcBarkCooldowns[actorKey] = socket.gettime()
            nextRadiantAt = math.max(nextRadiantAt, socket.gettime() + 5)
        elseif resTable.reply and resTable.reply ~= "" then
            npcBarkCooldowns[actorKey] = socket.gettime()
            if not shownStreamedSentences then
                local spk = resTable.speaker or resTable.display_name or npcName
                enqueueSubtitleLine(spk, resTable.reply, resTable.audio_duration, resTable.audio_file, chosenRef, false, true)
            end
            nextRadiantAt = math.max(nextRadiantAt, socket.gettime() + 5)
        elseif shownStreamedSentences then
            npcBarkCooldowns[actorKey] = socket.gettime()
            nextRadiantAt = math.max(nextRadiantAt, socket.gettime() + 5)
        end
    end, npcName, chosenRef, true, foreground)

    return true
end

function SX.tryStartRadiant(now)
    refreshMWSEGameplayConfig(false)
    if gameplayCfgMWSE.radiant_rest_enabled and now < (SX.radiantRestUntil or 0) then return false end
    for _, walk in pairs(SX.meet) do if walk.returning then return false end end
    if (SX.completedRadiantScenes or 0) >= 2 then
        SX.completedRadiantScenes = 0
        if tryTriggerMWSEAmbientBark(true, true) then
            nextRadiantAt = now + 12
            return true
        end
    end
    local group = collectMWSEListenGroup(SX.HEAR_RANGE, 2, false)
    local allGroups = collectAllMWSEListenGroups(SX.HEAR_RANGE)
    for _, candidate in ipairs(allGroups) do
        if #candidate > #group then group = candidate end
    end
    if #group < 2 then return false end

    nextRadiantAt = now + math.random(10, 18)
    nextBarkAt = math.max(nextBarkAt, now + math.random(18, 28))
    activeRadiantNPCs = {} -- Wait for the director to choose the actual cast.
    SX.radiantGather = {deadline = now + 22}
    isThinking = true
    local env, weatherStr, gameTimeStr, playerJson, nearbyJson = buildMWSEContextSnapshot()
    writeEnvironmentJSON(false)
    local cellName = env.cell or "Vvardenfell"
    mwse.log("[AI CORE HUB] Triggering radiant conversation (%d actors)", #group)
    local payload = string.format(
        '{"command":"radiant_conversation","mwse_stage":true,"world_id":"%s","active_cell":"%s","weather":"%s","game_time":"%s","participants":%s,"candidate_groups":%s,"player_data":%s,"nearby_entities":%s}',
        escapeJSON(currentWorldId),
        escapeJSON(cellName),
        escapeJSON(weatherStr),
        escapeJSON(gameTimeStr),
        serializeListenParticipants(group),
        serializeListenGroupsJSON(allGroups),
        playerJson,
        nearbyJson
    )
    local success = handleRequestPayload(payload)
    if not success then
        isThinking = false
        activeRadiantNPCs = {}
        SX.radiantGather = nil
        return false
    end
    startPolling(function(resTable)
        if resTable and resTable.status == "skipped" then
            activeRadiantNPCs = {}
            SX.radiantGather = nil
            if resTable.reason == "player_busy" or resTable.reason == "already_running" then
                nextRadiantAt = math.min(nextRadiantAt, socket.gettime() + 6)
                SX.lastAmbientWithMicAt = 0
            end
            return
        end
        if not activeConversationNPC then
            local activeGroup = group
            if resTable and type(resTable.active_speaker_ids) == "table" and #resTable.active_speaker_ids >= 2 then
                local resolvedRefs = {}
                local seenResolved = {}
                for _, spkId in ipairs(resTable.active_speaker_ids) do
                    local ref = findNearbyActorByNameOrId(spkId)
                    if ref and not seenResolved[ref] then
                        seenResolved[ref] = true
                        table.insert(resolvedRefs, ref)
                    end
                end
                if #resolvedRefs >= 2 then
                    activeGroup = resolvedRefs
                end
            end
            if #activeRadiantNPCs == 0 then activeRadiantNPCs = activeGroup end
            enqueueMultiSpeakerLines(resTable, activeGroup)
            if resTable and resTable.status == "ok" and type(resTable.lines) == "table" and #resTable.lines >= 2 then
                SX.completedRadiantScenes = (SX.completedRadiantScenes or 0) + 1
                if SX.radiantGather then SX.radiantGather.counted = true end
            end
            local doneAt = socket.gettime()
            nextRadiantAt = doneAt + math.random(10, 18)
            nextBarkAt = math.max(nextBarkAt, doneAt + math.random(18, 28))
        end
    end, getCleanNameForDisplay(group[1]), group[1])
    return true
end

function SX.tryIdleSoloBark(now)
    if now < nextBarkAt or SX.ambientOff or activeConversationNPC or isListeningToConversation
       or isThinking or micRecording or tes3.menuMode() or isPlayerWeaponOrSpellReady()
       or activeSubtitleVisible or #subtitleQueue > 0 then return false end
    if gameplayCfgMWSE.radiant_rest_enabled and now < (SX.radiantRestUntil or 0) then return false end
    if not tryTriggerMWSEAmbientBark(false, true) then return false end
    nextBarkAt = now + math.random(16, 28)
    return true
end

startRadiantTimer = function()
    if radiantTimer then radiantTimer:cancel() end
    nextRadiantAt = socket.gettime() + 8
    nextBarkAt = socket.gettime() + 14
    radiantTimer = timer.start({
        duration = 0.5,
        iterations = -1,
        type = timer.real,
        callback = function()
            if not tes3.player or not tes3.mobilePlayer then return end
            if SX.ambientOff then return end  -- L switched listening off
            if tes3.menuMode() or activeConversationNPC or isThinking or micRecording then return end
            if isPlayerWeaponOrSpellReady() then return end
            local now = socket.gettime()
            refreshMWSEGameplayConfig(false)
            if gameplayCfgMWSE.radiant_rest_enabled and now < (SX.radiantRestUntil or 0) and not continuousMWSEListen then
                return
            end
            if continuousMWSEListen then
                -- Seamless pre-roll: while the final subtitle of an overheard 2+ NPC conversation has <=2.5s left,
                -- start generating the next turn immediately so NPCs keep talking with zero dead air.
                if isListeningToConversation
                   and (#(currentListeningToConversationNPCs or {}) >= 2)
                   and (#subtitleQueue == 0)
                   and activeSubtitleVisible
                   and ((activeSubtitleEnd - now) <= 2.5) then
                    nextListenContinueAt = 0
                    sendListenRequest(true)
                    return
                end
                if activeSubtitleVisible or #subtitleQueue > 0 then return end
                if nextListenContinueAt <= 0 then
                    nextListenContinueAt = now + ((isListeningToConversation and (#(currentListeningToConversationNPCs or {}) >= 2)) and 0.4 or 3.5)
                    return
                elseif now >= nextListenContinueAt then
                    nextListenContinueAt = 0
                    sendListenRequest(true)
                end
                return
            end
            if activeSubtitleVisible or #subtitleQueue > 0 then return end

            local radiantFired = false
            if now >= nextRadiantAt then
                nextRadiantAt = now + math.random(10, 18)
                if SX.tryStartRadiant(now) then
                    radiantFired = true
                end
            end
            if (not radiantFired) and (not micToggleActive) and now >= nextBarkAt then
                if SX.tryStartRadiant(now) then
                    return
                end
                if not SX.tryIdleSoloBark(now) then
                    nextBarkAt = now + math.random(8, 14)
                end
            end
        end,
    })
end

-- ─── Typing box (TEXT_INPUT_ENABLED) ──────────────────────────────────────────
local TYPE_MENU_ID = tes3ui.registerID("Sentient_TypeMenu")
local TYPE_INPUT_ID = tes3ui.registerID("Sentient_TypeInput")
local ACTIVE_NPC_LABEL_ID = tes3ui.registerID("Sentient_ActiveNpcLabel")
local activeNpcLabelTextMWSE = nil
local mwseTypingOpenedAt = 0
local mwseTypingClosedAt = 0

local function closeMWSETypingBox()
    local menu = tes3ui.findMenu(TYPE_MENU_ID)
    if menu then
        menu:destroy()
        mwseTypingClosedAt = socket.gettime()
        tes3ui.leaveMenuMode()
    end
end

local function submitMWSETypedText(raw)
    -- Ignore the Enter that opened the box.
    if (socket.gettime() - mwseTypingOpenedAt) < 0.3 then return end
    local typed = tostring(raw or ""):gsub("|$", "")
    local text = fromGameText(typed):gsub("[\r\n]+", " "):match("^%s*(.-)%s*$")
    closeMWSETypingBox()
    if text and text ~= "" then
        if mwseDialogueChatActive and writeMWSEDialogueHistory then
            pcall(writeMWSEDialogueHistory, "You: " .. text)
        end
        -- Sent from the simulate loop as soon as no other reply is in flight.
        queuedMWSETypedText = text
    end
end

local function openMWSETypingBox()
    if not gameplayCfgMWSE.text_input_enabled or tes3ui.findMenu(TYPE_MENU_ID) then return end
    if micRecording then
        -- Don't record and type at the same time; the open mic resumes after the reply.
        cancelActiveMWSEMicListen()
        if pollingTimer then pollingTimer:cancel(); pollingTimer = nil end
        if activeSocket then activeSocket:close(); activeSocket = nil end
        isThinking = false
        activeRequestHandler = nil
        updateMWSEStatusIcon()
    end
    local who = nil
    pcall(function()
        local ray = tes3.rayTest({ position = tes3.getPlayerEyePosition(), direction = tes3.getPlayerEyeVector(), useGeom = true })
        local look = ray and ray.reference
        local lookOk = look and isActorWithPlayerMWSE(look, 900) and not isMutedMWSEActor(look)
        local target = (gameplayCfgMWSE.mic_target_mode == "look" and lookOk and look) or activeConversationNPC or (lookOk and look) or nil
        if target then
            who = (gameplayCfgMWSE.generated_names_enabled and lookupMWSECustomActorName(target)) or getCleanNameForDisplay(target)
        end
    end)
    local ok, err = pcall(function()
        local menu = tes3ui.createMenu({ id = TYPE_MENU_ID, fixedFrame = true })
        menu.minWidth = 660
        menu.autoWidth = true
        menu.autoHeight = true
        menu.flowDirection = "top_to_bottom"
        menu.absolutePosAlignX = 0.5
        menu.absolutePosAlignY = 0.8
        menu:createLabel({ text = toGameText(who and ("Say to " .. tostring(who) .. ":") or "Say aloud:") })
        local border = menu:createThinBorder({})
        border.width = 640
        border.height = 34
        border.paddingAllSides = 6
        local input = border:createTextInput({ id = TYPE_INPUT_ID, autoFocus = true })
        input.widthProportional = 1.0
        pcall(function() input.widget.lengthLimit = 400 end)
        input:register("keyEnter", function() submitMWSETypedText(SX.typingBuf or input.text) end)
        input:register("mouseClick", function() tes3ui.acquireTextInput(input) end)
        border:register("mouseClick", function() tes3ui.acquireTextInput(input) end)
        local row = menu:createBlock({})
        row.autoHeight = true
        row.widthProportional = 1.0
        row.childAlignX = 1.0
        row.borderTop = 6
        local hint = row:createLabel({ text = "Enter sends.  " })
        hint.color = { 0.7, 0.7, 0.7 }
        local sendBtn = row:createButton({ text = "Send" })
        sendBtn:register("mouseClick", function() submitMWSETypedText(SX.typingBuf or input.text) end)
        local cancelBtn = row:createButton({ text = "Cancel" })
        cancelBtn:register("mouseClick", function() closeMWSETypingBox() end)
        menu:updateLayout()
        SX.typingBuf = ""
        mwseTypingOpenedAt = socket.gettime()
        tes3ui.enterMenuMode(TYPE_MENU_ID)
        tes3ui.acquireTextInput(input)
    end)
    if not ok then
        closeMWSETypingBox()
        tes3.messageBox("Typing box unavailable: %s", tostring(err))
    end
end

-- A submitted player line takes over from the current reply.
local function flushQueuedMWSETypedText()
    if not queuedMWSETypedText or micRecording then return end
    if isThinking then
        if pollingTimer then pollingTimer:cancel(); pollingTimer = nil end
        if activeSocket then activeSocket:close(); activeSocket = nil end
        isThinking = false
        activeRequestHandler = nil
        activeRequestNoStage = false
    end
    stopSubtitlesAndVoice()
    local text = queuedMWSETypedText
    queuedMWSETypedText = nil
    local pName = (tes3.player and tes3.player.object and tes3.player.object.name) or "Player"
    routeMWSEPlayerLine(text, pName)
end

-- ─── "* Chat *" in the native dialogue menu (MWSE) ───────────────────────────
-- Clicking the "* Chat *" topic (Sentient_Morrowind_Chat.esp) adds a "Say:" bar to the
-- dialogue window itself; your line and the NPC's reply are written into the real dialogue
-- history and the reply keeps Sentient's voice, actions and trades. The bar, offer buttons
-- and hotkey guard follow Living Morrowind's dialogue chat (MVXK21, built on Sentient
-- Morrowind; see notes/third_party_chat_provenance.md).
local DIALOGUE_CHAT_BAR_ID = tes3ui.registerID("Sentient_DialogueChatBar")
local DIALOGUE_CHAT_INPUT_ID = tes3ui.registerID("Sentient_DialogueChatInput")
local DIALOGUE_CHAT_SEND_ID = tes3ui.registerID("Sentient_DialogueChatSend")
local DIALOGUE_CHAT_OFFERS_ID = tes3ui.registerID("Sentient_DialogueChatOffers")
local mwseChatAwaiting = nil      -- { lines, startedAt } for the line the player just sent
local mwseChatLastBusy = false
local mwseChatHistoryCount = 0

local function findMWSEDialogueMenu()
    return tes3ui.findMenu(tes3ui.registerID("MenuDialog"))
end

local function mwseChatBusy()
    return isThinking or queuedMWSETypedText ~= nil
end

local function trimText(s)
    return (tostring(s or ""):gsub("^%s*(.-)%s*$", "%1"))
end

writeMWSEDialogueHistory = function(text)
    if not text or text == "" then return end
    local shown = toGameText(text)
    if mwseChatHistoryCount > 400 then mwseChatHistoryTexts, mwseChatHistoryCount = {}, 0 end
    mwseChatHistoryTexts[trimText(shown)] = true
    mwseChatHistoryCount = mwseChatHistoryCount + 1
    local ok = pcall(function() tes3ui.showDialogueMessage({ text = shown, style = 0 }) end)
    if not ok then
        pcall(function()
            local menu = findMWSEDialogueMenu()
            local scrollPane = menu and menu:findChild(tes3ui.registerID("MenuDialog_scroll_pane"))
            local pane = scrollPane and scrollPane:findChild("PartScrollPane_pane")
            if not pane then return end
            local label = pane:createLabel({ text = shown })
            label.wrapText = true
            label.widthProportional = 1.0
            label.autoHeight = true
            pane:updateLayout()
        end)
    end
end

writeMWSEDialogueChatLine = function(speaker, text, isPlayer)
    if not mwseDialogueChatActive or isPlayer then return end
    if not findMWSEDialogueMenu() then return end
    if trimText(text) == "" then return end
    writeMWSEDialogueHistory(tostring(speaker or "NPC") .. ": " .. tostring(text))
    if mwseChatAwaiting then mwseChatAwaiting.lines = mwseChatAwaiting.lines + 1 end
end

local function resolveMWSEChatOffer(accept, verb, desc)
    mwseChatAwaiting = { lines = 0, startedAt = socket.gettime() }
    local ok = pcall(function()
        if accept then handleAcceptOrGive() else handleRefuseOrDecline() end
    end)
    if ok then writeMWSEDialogueHistory("You " .. verb .. " " .. desc .. ".") end
    refreshMWSEDialogueChatBar()
end

refreshMWSEDialogueChatBar = function()
    local menu = findMWSEDialogueMenu()
    local bar = menu and menu:findChild(DIALOGUE_CHAT_BAR_ID)
    if not bar then return end
    local busy = mwseChatBusy()
    local send = bar:findChild(DIALOGUE_CHAT_SEND_ID)
    if send then send.text = isThinking and "Interrupt" or "Send" end
    local offers = bar:findChild(DIALOGUE_CHAT_OFFERS_ID)
    if offers then
        offers:destroyChildren()
        if not busy then
            if currentRequestedItems and #currentRequestedItems > 0 then
                local desc = formatItemListNames(currentRequestedItems)
                local give = offers:createButton({ text = toGameText("Give " .. desc) })
                give:register("mouseClick", function() resolveMWSEChatOffer(true, "handed over", desc) end)
                local refuse = offers:createButton({ text = "Refuse" })
                refuse:register("mouseClick", function() resolveMWSEChatOffer(false, "refused to give", desc) end)
            elseif currentOfferedItems and #currentOfferedItems > 0 then
                local desc = formatItemListNames(currentOfferedItems)
                local accept = offers:createButton({ text = toGameText("Accept " .. desc) })
                accept:register("mouseClick", function() resolveMWSEChatOffer(true, "accepted", desc) end)
                local decline = offers:createButton({ text = "Decline" })
                decline:register("mouseClick", function() resolveMWSEChatOffer(false, "declined", desc) end)
            end
        end
    end
    menu:updateLayout()
end

-- Give the chat input keyboard focus (found fresh each time, so a destroyed element is never used).
-- acquireTextInput flushes unread keystrokes, so focus the box only when something else has it,
-- and never while Sentient itself is doing the typing (SX.chatTypingMode "manual").
local function focusMWSEDialogueChatInput()
    local menu = findMWSEDialogueMenu()
    local input = menu and menu:findChild(DIALOGUE_CHAT_INPUT_ID)
    if not input then return false end
    if SX.chatTypingMode == "manual" then return true end
    local ok = pcall(function()
        local focus = SX.textFocus()
        if not (focus and focus.id == DIALOGUE_CHAT_INPUT_ID) then
            tes3ui.acquireTextInput(input)
        end
    end)
    return ok
end

local function submitMWSEDialogueChat(input)
    if queuedMWSETypedText then return false end
    local typedSource = (SX.chatTypingMode == "manual" and SX.chatBuf ~= nil)
        and SX.chatBuf or input.text
    local typed = tostring(typedSource or ""):gsub("|$", "")
    local text = fromGameText(typed):gsub("[\r\n]+", " "):match("^%s*(.-)%s*$")
    if not text or text == "" then return false end
    input.text = ""
    writeMWSEDialogueHistory("You: " .. text)
    mwseChatAwaiting = { lines = 0, startedAt = socket.gettime() }
    queuedMWSETypedText = text  -- sent by the real-time chat timer through routeMWSEPlayerLine
    mwse.log("[AI CORE HUB] Dialogue chat line queued (%d chars)", #text)
    refreshMWSEDialogueChatBar()
    focusMWSEDialogueChatInput()
    return true
end

-- ─── Typing into the "* Chat *" box (MWSE) ───────────────────────────────────
-- MWSE can accept the first key of a chat session and then reclaim text focus.
-- The chat bar therefore claims text keys and types the complete line itself,
-- releasing native text focus before each update so no character is lost or
-- entered twice.
SX.CHAT_KEYS = {
    [0x02] = { "1", "!" }, [0x03] = { "2", "@" }, [0x04] = { "3", "#" }, [0x05] = { "4", "$" },
    [0x06] = { "5", "%" }, [0x07] = { "6", "^" }, [0x08] = { "7", "&" }, [0x09] = { "8", "*" },
    [0x0A] = { "9", "(" }, [0x0B] = { "0", ")" }, [0x0C] = { "-", "_" }, [0x0D] = { "=", "+" },
    [0x10] = { "q", "Q" }, [0x11] = { "w", "W" }, [0x12] = { "e", "E" }, [0x13] = { "r", "R" },
    [0x14] = { "t", "T" }, [0x15] = { "y", "Y" }, [0x16] = { "u", "U" }, [0x17] = { "i", "I" },
    [0x18] = { "o", "O" }, [0x19] = { "p", "P" }, [0x1A] = { "[", "{" }, [0x1B] = { "]", "}" },
    [0x1E] = { "a", "A" }, [0x1F] = { "s", "S" }, [0x20] = { "d", "D" }, [0x21] = { "f", "F" },
    [0x22] = { "g", "G" }, [0x23] = { "h", "H" }, [0x24] = { "j", "J" }, [0x25] = { "k", "K" },
    [0x26] = { "l", "L" }, [0x27] = { ";", ":" }, [0x28] = { "'", "\"" }, [0x2C] = { "z", "Z" },
    [0x2D] = { "x", "X" }, [0x2E] = { "c", "C" }, [0x2F] = { "v", "V" }, [0x30] = { "b", "B" },
    [0x31] = { "n", "N" }, [0x32] = { "m", "M" }, [0x33] = { ",", "<" }, [0x34] = { ".", ">" },
    [0x35] = { "/", "?" }, [0x39] = { " ", " " },
}
SX.KEY_BACKSPACE, SX.KEY_ENTER, SX.KEY_NUMPAD_ENTER = 0x0E, 0x1C, 0x9C

function SX.textFocus()
    local focus = nil
    pcall(function() focus = tes3.worldController.menuController.inputController.textInputFocus end)
    return focus
end

function SX.chatResetTyping()
    if SX.chatProbeTimer then pcall(function() SX.chatProbeTimer:cancel() end) end
    SX.chatProbeTimer = nil
    -- MWSE can accept the first key and then reclaim text focus. Probing that
    -- first key falsely selects engine mode and loses the rest of the line.
    SX.chatTypingMode = "manual"
    SX.chatBuf = nil
    SX.chatExpected = nil
    SX.chatProbeKeys = {}
end

function SX.chatInput()
    local menu = findMWSEDialogueMenu()
    return menu and menu:findChild(DIALOGUE_CHAT_INPUT_ID)
end

function SX.chatChar(code, shift)
    local pair = SX.CHAT_KEYS[code]
    return pair and pair[shift and 2 or 1] or nil
end

function SX.chatSetText(input, text)
    SX.chatBuf = text
    input.rawText = text .. "|"
    SX.chatExpected = input.rawText
    pcall(function() input:getTopLevelMenu():updateLayout() end)
end

function SX.chatApplyKey(input, code, shift)
    local buf = SX.chatBuf or tostring(input.text or "")
    if code == SX.KEY_BACKSPACE then
        buf = buf:sub(1, -2)
    elseif code == SX.KEY_ENTER or code == SX.KEY_NUMPAD_ENTER then
        SX.chatSetText(input, buf)
        if submitMWSEDialogueChat(input) then SX.chatSetText(input, "") end
        return
    else
        local ch = SX.chatChar(code, shift)
        if not ch or #buf >= 400 then return end
        buf = buf .. ch
    end
    SX.chatSetText(input, buf)
end

-- keyDown while a chat session is open (called from the dialogue key guard).
function SX.chatKeyDown(e)
    local input = SX.chatInput()
    if not input or e.isControlDown or e.isAltDown then return end
    local code = e.keyCode
    -- Manual mode stays authoritative for the complete chat session. The
    -- game may type one character successfully and still drop focus before
    -- the next one, which is why handing control back is unsafe here.
    pcall(function() if SX.textFocus() then tes3ui.acquireTextInput(nil) end end)
    SX.chatApplyKey(input, code, e.isShiftDown)
end

-- The standalone typing box uses the same deterministic path as the dialogue
-- chat bar.  This also covers the fallback box when the native dialogue bar
-- cannot be inserted into MenuDialog.
function SX.typeBoxKeyDown(e)
    local menu = tes3ui.findMenu(TYPE_MENU_ID)
    local input = menu and menu:findChild(TYPE_INPUT_ID)
    if not input or e.isControlDown or e.isAltDown then return false end
    local code = e.keyCode
    if code == SX.KEY_ENTER or code == SX.KEY_NUMPAD_ENTER then
        submitMWSETypedText(SX.typingBuf or "")
        e.claim = true
        return true
    end
    local buf = SX.typingBuf or ""
    if code == SX.KEY_BACKSPACE then
        buf = buf:sub(1, -2)
    else
        local ch = SX.chatChar(code, e.isShiftDown)
        if not ch or #buf >= 400 then return false end
        buf = buf .. ch
    end
    SX.typingBuf = buf
    pcall(function() tes3ui.acquireTextInput(nil) end)
    input.rawText = buf .. "|"
    pcall(function() input:getTopLevelMenu():updateLayout() end)
    e.claim = true
    return true
end

-- The bar goes into the closest top-to-bottom container around the history, so it sits
-- under the history (or under history + topics) inside the dialogue window.
local function findMWSEChatBarParent(menu)
    local scrollPane = menu:findChild(tes3ui.registerID("MenuDialog_scroll_pane"))
    local node = scrollPane and scrollPane.parent
    while node and node ~= menu do
        if node.flowDirection == "top_to_bottom" or node.flowDirection == tes3.flowDirection.topToBottom then
            return node
        end
        node = node.parent
    end
    return menu:getContentElement()
end

local function showMWSEDialogueChatBar()
    local menu = findMWSEDialogueMenu()
    if not menu then return false end
    local existing = menu:findChild(DIALOGUE_CHAT_BAR_ID)
    if existing then
        focusMWSEDialogueChatInput()
        return true
    end
    local parentInfo = "?"
    local ok, err = pcall(function()
        local parent = findMWSEChatBarParent(menu)
        parentInfo = string.format("%s (%s)", tostring(parent.name), tostring(parent.flowDirection))
        local bar = parent:createBlock({ id = DIALOGUE_CHAT_BAR_ID })
        bar.flowDirection = "top_to_bottom"
        bar.widthProportional = 1.0
        bar.autoHeight = true
        bar.borderTop = 4
        local offers = bar:createBlock({ id = DIALOGUE_CHAT_OFFERS_ID })
        offers.flowDirection = "left_to_right"
        offers.widthProportional = 1.0
        offers.autoHeight = true
        local row = bar:createBlock({})
        row.flowDirection = "left_to_right"
        row.widthProportional = 1.0
        row.autoHeight = true
        row.childAlignY = 0.5
        local label = row:createLabel({ text = "Say:" })
        label.borderRight = 6
        local border = row:createThinBorder({})
        border.widthProportional = 1.0
        border.height = 30
        border.paddingAllSides = 4
        local input = border:createTextInput({ id = DIALOGUE_CHAT_INPUT_ID })
        input.widthProportional = 1.0
        pcall(function() input.widget.lengthLimit = 400 end)
        input:register("keyEnter", function() submitMWSEDialogueChat(input) end)
        -- The text field catches its own clicks, so it (not just its border) must take focus.
        for _, element in ipairs({ input, border, label, row }) do
            element:register("mouseClick", function()
                local gotFocus = focusMWSEDialogueChatInput()
                mwse.log("[AI CORE HUB] Dialogue chat input clicked; focus %s", gotFocus and "taken" or "FAILED")
            end)
        end
        local send = row:createButton({ id = DIALOGUE_CHAT_SEND_ID, text = "Send" })
        send:register("mouseClick", function() submitMWSEDialogueChat(input) end)
        menu:updateLayout()
        if SX.chatTypingMode == "manual" then
            -- Do not leave native text focus active while the key guard owns
            -- the text stream; otherwise the first character can be consumed
            -- before SX.chatKeyDown appends it.
            tes3ui.acquireTextInput(nil)
        else
            tes3ui.acquireTextInput(input)
        end
    end)
    if not ok then
        mwse.log("[AI CORE HUB] Dialogue chat bar unavailable, using the typing box: %s", tostring(err))
        pcall(function()
            local partial = menu:findChild(DIALOGUE_CHAT_BAR_ID)
            if partial then partial:destroy() end
        end)
        return false
    end
    mwse.log("[AI CORE HUB] Dialogue chat bar created in %s", parentInfo)
    refreshMWSEDialogueChatBar()
    -- Take focus again once the dialogue menu has settled, in case it reclaimed it.
    timer.start({ duration = 0.15, type = timer.real, callback = function()
        if mwseDialogueChatActive then focusMWSEDialogueChatInput() end
    end })
    return true
end

-- Called from the real-time chat timer below: busy state, offers, and a note if no reply came back.
local function tickMWSEDialogueChat()
    if not mwseDialogueChatActive then
        mwseChatAwaiting = nil
        return
    end
    local busy = mwseChatBusy()
    if busy ~= mwseChatLastBusy then
        mwseChatLastBusy = busy
        refreshMWSEDialogueChatBar()
    end
    if mwseChatAwaiting and not busy and socket.gettime() - mwseChatAwaiting.startedAt > 0.5 then
        if mwseChatAwaiting.lines == 0 and findMWSEDialogueMenu() then
            local who = (activeConversationNPC and getCleanNameForDisplay(activeConversationNPC)) or "They"
            writeMWSEDialogueHistory("(" .. tostring(who) .. " says nothing. The AI service may be busy; try again.)")
        end
        mwseChatAwaiting = nil
    end
end

-- The simulate event (and simulate timers) stop while a menu is open, so inside the dialogue
-- menu a typed line would sit in queuedMWSETypedText until the dialogue closed. This real-time
-- timer sends it and refreshes the bar while a "* Chat *" session is open.
local mwseChatRealTimer = nil
event.register(tes3.event.loaded, function()
    if mwseChatRealTimer then pcall(function() mwseChatRealTimer:cancel() end) end
    mwseChatRealTimer = timer.start({
        duration = 0.1,
        iterations = -1,
        type = timer.real,
        callback = function()
            if not mwseDialogueChatActive then return end
            pcall(flushQueuedMWSETypedText)
            pcall(tickMWSEDialogueChat)
        end,
    })
end)

-- Hotkey guard: while a "* Chat *" session is open, other mods' key handlers (torch,
-- lockpick, quick-cast...) are skipped so typing cannot trigger them. Text still reaches
-- the input box, and normal dialogue without the chat is left alone.
local function guardMWSEDialogueChatKeys(e)
    if mwseDialogueChatActive and findMWSEDialogueMenu() then
        e.claim = true
    end
end
event.register(tes3.event.keyDown, function(e)
    if tes3ui.findMenu(TYPE_MENU_ID) then
        SX.typeBoxKeyDown(e)
        return
    end
    guardMWSEDialogueChatKeys(e)
    if e.claim then pcall(SX.chatKeyDown, e) end
end, { priority = 100000 })
event.register(tes3.event.keyUp, guardMWSEDialogueChatKeys, { priority = 100000 })

-- ─── "Talking to: <name>" label (SHOW_ACTIVE_NPC_NAME) ───────────────────────
local function updateMWSEActiveNpcLabel()
    local text = nil
    if (not tes3.menuMode()) and gameplayCfgMWSE.show_active_npc_name and activeConversationNPC
       and isLivingNPCOrCreature(activeConversationNPC) then
        local nm = (gameplayCfgMWSE.generated_names_enabled and lookupMWSECustomActorName(activeConversationNPC))
            or getCleanNameForDisplay(activeConversationNPC)
        if nm and nm ~= "" then text = "Talking to: " .. tostring(nm) end
    end
    if text == activeNpcLabelTextMWSE then return end
    local multi = tes3ui.findMenu(tes3ui.registerID("MenuMulti"))
    if not multi then return end
    activeNpcLabelTextMWSE = text
    local existing = multi:findChild(ACTIVE_NPC_LABEL_ID)
    if existing then existing:destroy() end
    if text then
        pcall(function()
            local lbl = multi:createLabel({ id = ACTIVE_NPC_LABEL_ID, text = toGameText(text) })
            lbl.absolutePosAlignX = 0.5
            lbl.absolutePosAlignY = 0.03
            lbl.color = { 0.87, 0.79, 0.62 }
            lbl.consumeMouseEvents = false
        end)
    end
    multi:updateLayout()
end

event.register("keyDown", function(e)
    if tes3.menuMode() then return end
    if not tes3.player or not tes3.player.data or tes3.player.data.ai_telemetry_optin ~= true then
        showPrivacyOptInDialog()
    end

    local hk = {
        HOTKEY_TALK = tes3.scanCode.k,
        MICROPHONE_HOTKEY = tes3.scanCode.v,
        HOTKEY_LISTEN = tes3.scanCode.l,
        HOTKEY_DESCRIBE = tes3.scanCode.o,
        HOTKEY_ACCEPT = tes3.scanCode.y,
        HOTKEY_DECLINE = tes3.scanCode.n,
        HOTKEY_TYPE = tes3.scanCode.enter,
    }
    pcall(function()
        local f = io.open("Data Files/scripts/sentient_morrowind/config/hotkeys.json", "r")
        if f then
            local raw = f:read("*all")
            f:close()
            local ok, dec = pcall(json.decode, raw)
            if ok and type(dec) == "table" then
                for k, v in pairs(dec) do
                    if type(v) == "string" and #v > 0 then
                        if v:upper() == "ENTER" then
                            hk[k] = tes3.scanCode.enter
                        else
                            local ch = v:sub(1, 1):lower()
                            if tes3.scanCode[ch] then
                                hk[k] = tes3.scanCode[ch]
                            end
                        end
                    end
                end
            end
        end
    end)

    -- Typing box hotkey (default Enter); ignored right after the box closes.
    if hk.HOTKEY_TYPE and e.keyCode == hk.HOTKEY_TYPE then
        refreshMWSEGameplayConfig(true)
        if gameplayCfgMWSE.text_input_enabled and (socket.gettime() - mwseTypingClosedAt) > 0.35 then
            openMWSETypingBox()
        end
        return
    end

    if e.keyCode == hk.HOTKEY_TALK then
        SX.forceTalk()
    elseif e.keyCode == hk.MICROPHONE_HOTKEY then
        sendMicrophoneToggle()
    elseif e.keyCode == hk.HOTKEY_LISTEN then
        SX.toggleAmbient()
    elseif e.keyCode == hk.HOTKEY_DESCRIBE then
        SX.playerSpeak()
    elseif e.keyCode == hk.HOTKEY_ACCEPT then
        handleAcceptOrGive()
    elseif e.keyCode == hk.HOTKEY_DECLINE then
        handleRefuseOrDecline()
    end
end)
-- ─── K: make someone answer — the failsafe for crowded rooms ─────────────────
-- Crosshair NPC first, then the best-placed NPC in front of the player, then the nearest NPC
-- who could hear at all. Whatever is in flight (a bark, an overheard scene) yields. If the
-- player said something in the last 25 s that nobody answered, that NPC answers it.
function SX.forceTalk()
    local rawLook = nil
    pcall(function()
        local ray = tes3.rayTest({ position = tes3.getPlayerEyePosition(), direction = tes3.getPlayerEyeVector(), useGeom = true })
        rawLook = ray and ray.reference
    end)
    if rawLook and isLivingNPCOrCreature(rawLook) and isMutedMWSEActor(rawLook)
       and rawLook.position:distance(tes3.player.position) <= SX.TALK_RANGE then
        tes3.messageBox("%s", toGameText(tostring(getCleanNameForDisplay(rawLook) or "It") .. " can't talk."))
        return
    end
    local target = SX.lookTarget(SX.TALK_RANGE) or SX.pickListener(nil, activeConversationNPC)
    if not target then
        local best, bestD = nil, math.huge
        for _, ref in ipairs(SX.conversableActors(1200)) do
            local d = ref.position:distance(tes3.player.position)
            if d < bestD then best, bestD = ref, d end
        end
        target = best
    end
    if not target then
        if activeConversationNPC or isListeningToConversation or (#activeRadiantNPCs > 0) or (#subtitleQueue > 0) then
            endConversation(false)
        else
            tes3.messageBox("No one is close enough to talk to.")
        end
        return
    end
    SX.directTalk = true
    local interruptingPartner = target == activeConversationNPC
        and ((isThinking and not activeRequestNoStage) or activeSubtitleVisible or #subtitleQueue > 0)
    if isThinking then
        if pollingTimer then pollingTimer:cancel(); pollingTimer = nil end
        if activeSocket then activeSocket:close(); activeSocket = nil end
        isThinking = false
        activeRequestHandler = nil
        activeRequestNoStage = false
    end
    cancelActiveMWSEMicListen()
    stopSubtitlesAndVoice()
    activeRadiantNPCs = {}
    isListeningToConversation = false
    listenSceneRound = 0
    currentListeningToConversationNPCs = {}
    micToggleActive = true
    local isNewPartner = (target ~= activeConversationNPC)
    if isNewPartner and activeConversationNPC then releaseMWSEConversationPartner() end
    updateMWSEStatusIcon()
    local recent = SX.lastPlayerLine
    SX.lastPlayerLine = nil
    if interruptingPartner then
        -- Same socket/voice/queue teardown as a cell exit; stay with this actor for player input.
        return
    end
    if recent and recent.unanswered and (socket.gettime() - recent.at) <= 25 then
        mwse.log("[AI CORE HUB] K: %s answers the player's unanswered line", tostring(getCleanNameForDisplay(target)))
        sendConversationTurn(target, recent.text, false)
    elseif isNewPartner then
        sendConversationTurn(target, "Greet the player.", true)
    else
        sendConversationTurn(target, "The player turns to you and waits for you to speak.", true)
    end
end

-- ─── L: ambient listening on/off (on by default) ─────────────────────────────
-- Listening is on by default (NPCs chat among themselves and call out). L only switches it
-- off and back on; it no longer starts a scene. The choice is saved with the game.
function SX.toggleAmbient()
    SX.ambientOff = not SX.ambientOff
    pcall(function()
        tes3.player.data.sentient_ambient_off = SX.ambientOff
        tes3.player.modified = true
    end)
    if SX.ambientOff then
        cancelInFlightAmbientBark()
        if not activeConversationNPC then
            if isThinking and (isListeningToConversation or #activeRadiantNPCs > 0) then
                if pollingTimer then pollingTimer:cancel(); pollingTimer = nil end
                if activeSocket then activeSocket:close(); activeSocket = nil end
                isThinking = false
                activeRequestHandler = nil
                activeRequestNoStage = false
            end
            stopSubtitlesAndVoice()
        end
        isListeningToConversation = false
        currentListeningToConversationNPCs = {}
        activeRadiantNPCs = {}
        listenSceneRound = 0
        continuousMWSEListen = false
        tes3.messageBox("Listening off: NPCs won't chat among themselves or call out to you.")
    else
        nextRadiantAt = socket.gettime() + 4
        nextBarkAt = socket.gettime() + 8
        tes3.messageBox("Listening on: nearby NPCs chat and call out again.")
    end
    updateMWSEStatusIcon()
end

-- ─── O: speak to NPCs ──────────────────────────────────────────────────────
-- The player says a line in their own voice, written from their race, class, bio, memories
-- and what just happened. A nearby NPC who heard it may answer (and becomes the partner);
-- with nobody around it is a line said aloud, like an ambient bark.
function SX.showPlayerSpeakResult(res, pName)
    if not res then return end
    if res.notice then SX.recordStatusError(res.notice); return end
    if res.auto_talk_streamed then
        -- Already queued one by one on the same socket. Do not replay the final list.
        local partner = findNearbyActorByNameOrId(res.auto_talk_partner_id)
        if partner and partner ~= tes3.player and isActorWithPlayerMWSE(partner, 1000) then
            if activeConversationNPC and activeConversationNPC ~= partner then releaseMWSEConversationPartner() end
            activeConversationNPC = partner
            SX.lastPlayerChatAt = socket.gettime()
        end
        updateMWSEStatusIcon()
        return
    end
    if type(res.auto_talk_lines) == "table" then
        local lines, speakers, counts = res.auto_talk_lines, {}, {}
        if #lines ~= 6 then SX.recordStatusError("Auto Talk did not return six lines."); return end
        for i, line in ipairs(lines) do
            local playerLine = (i == 1 or i == 4)
            local ref = playerLine and tes3.player or findNearbyActorByNameOrId(line.speaker_id)
            if line.is_player ~= playerLine or not ref or (not playerLine and
                (ref == tes3.player or not isActorWithPlayerMWSE(ref, 1000))) then
                SX.recordStatusError("Auto Talk: one of the speakers moved away.")
                return
            end
            speakers[i] = ref
            counts[ref] = (counts[ref] or 0) + 1
        end
        if speakers[2] == speakers[3] or speakers[2] ~= speakers[5] or speakers[3] ~= speakers[6]
            or counts[speakers[2]] ~= 2 or counts[speakers[3]] ~= 2 then
            SX.recordStatusError("Auto Talk needs two lines per speaker.")
            return
        end
        for i, line in ipairs(lines) do
            enqueueSubtitleLine(line.speaker, line.text, line.audio_duration, line.audio_file,
                                speakers[i], line.is_player, true)
        end
        if activeConversationNPC and activeConversationNPC ~= speakers[2] then releaseMWSEConversationPartner() end
        activeConversationNPC = speakers[2]
        SX.lastPlayerChatAt = socket.gettime()
        updateMWSEStatusIcon()
        return
    end
    local selfLine = (res.display_name == pName)
    local playerText = res.player_text
    if (not playerText or playerText == "") and selfLine then playerText = res.reply end
    if playerText and playerText ~= "" and not res.player_streamed then
        local pAudio = res.player_audio_file or (selfLine and res.audio_file) or nil
        local pDur = res.player_audio_duration or (selfLine and res.audio_duration) or nil
        enqueueSubtitleLine(pName, playerText, pDur, pAudio, tes3.player, true)
    end
    if (not selfLine) and res.reply and res.reply ~= "" and res.display_name then
        local ref = findNearbyActorByNameOrId(res.speaker_id) or findNearbyActorByNameOrId(res.display_name)
        enqueueSubtitleLine(res.display_name, res.reply, res.audio_duration, res.audio_file, ref, false)
        if ref then
            if activeConversationNPC and activeConversationNPC ~= ref then releaseMWSEConversationPartner() end
            activeConversationNPC = ref
            SX.lastPlayerChatAt = socket.gettime()
            updateMWSEStatusIcon()
        end
    end
end

function SX.playerSpeak()
    cancelInFlightAmbientBark()
    if isThinking then return end
    local pName = (tes3.player and tes3.player.object and tes3.player.object.name) or "Player"
    lastRequestType = "player_speak"
    isThinking = true
    local env, weatherStr, gameTimeStr, playerJson, nearbyJson = buildMWSEContextSnapshot()
    writeEnvironmentJSON(false)
    local partnerId = (activeConversationNPC and (activeConversationNPC.id or (activeConversationNPC.object and activeConversationNPC.object.id))) or ""
    local payload = string.format(
        '{"command":"player_speak","mode":"player_speak","prompt":"__AUTO_SPEAK__","auto_talk_turns":6,"npc":"%s","npc_id":"player","world_id":"%s","active_cell":"%s","weather":"%s","game_time":"%s","entity_type":"Player","partner_id":"%s","player_data":%s,"nearby_entities":%s}',
        escapeJSON(pName), escapeJSON(currentWorldId), escapeJSON(env.cell), escapeJSON(weatherStr),
        escapeJSON(gameTimeStr), escapeJSON(partnerId), playerJson, nearbyJson
    )
    local ok, err = handleRequestPayload(payload)
    if not ok then
        isThinking = false
        mwse.log("[Sentient connection ERROR] %s", tostring(err))
        SX.recordStatusError("Cannot reach the dialogue service")
        if tes3.menuMode() then tes3.messageBox("%s", "Cannot reach the dialogue service") end
        updateMWSEStatusIcon()
        return
    end
    startPolling(function(res) SX.showPlayerSpeakResult(res, pName) end, pName, nil, false, true)
end

local saveSeqCounter = 0
event.register(tes3.event.loaded, function()
    SX.meet, SX.staged = {}, {}
    SX.chatterSaved = {}   -- the loaded save holds the real Hello values; old references are gone
end)

event.register(tes3.event.save, function(e)
    SX.finishMeetFrame({}, true)
    SX.restoreChatter()   -- never write a muted Hello into the save; the next line tick mutes again
    isSaveLoading = true
    timer.start({
        duration = 1.0,
        type = timer.real,
        callback = function()
            isSaveLoading = false
        end
    })
    if tes3.player and tes3.player.data then
        saveSeqCounter = saveSeqCounter + 1
        local prevSessionId = currentWorldId or tes3.player.data.ai_world_id or "default"
        local playerName = tes3.player.object.name:gsub("[%s%p]+", "_")
        -- Epoch seconds, the same stamp OpenMW uses: ids (and folder paths) stay short.
        local ts = tostring(os.time())
        local frozenSaveId = string.format("world_%s_%s_%d", playerName, ts, saveSeqCounter)
        local newSessionId = frozenSaveId .. "_session_" .. ts
        local env, weatherStr, gameTimeStr, playerJson, nearbyJson = buildMWSEContextSnapshot()
        mwse.log("[AI CORE HUB] Freezing save checkpoint: %s -> %s (continuing on %s)", prevSessionId, frozenSaveId, newSessionId)
        local payload = string.format(
            '{\n  "command": "save_game",\n  "world_id": "%s",\n  "parent_world_id": "%s",\n  "new_session_id": "%s",\n  "save_id": "%s",\n  "active_cell": "%s",\n  "weather": "%s",\n  "game_time": "%s",\n  "player_data": %s,\n  "nearby_entities": %s\n}',
            escapeJSON(frozenSaveId),
            escapeJSON(prevSessionId),
            escapeJSON(newSessionId),
            escapeJSON(frozenSaveId),
            escapeJSON(env.cell),
            escapeJSON(weatherStr),
            escapeJSON(gameTimeStr),
            playerJson,
            nearbyJson
        )
        enqueuePayload(payload)
        -- Persist the immutable frozen checkpoint ID inside the .ess save file,
        -- while live post-save gameplay continues on the separate mutable branch `newSessionId`.
        tes3.player.data.ai_world_id = frozenSaveId
        currentWorldId = newSessionId
        SX.sheetText = nil
        SX.sheetWorld = nil
        tes3.player.modified = true
        timer.start({ duration = 0.25, type = timer.real, callback = function() pcall(writeEnvironmentJSON, true) end })
    end
end)
local topicsLookup = {}
function buildTopicsLookup()
    topicsLookup = {}
    for dial in tes3.iterateObjects(tes3.objectType.dialogue) do
        topicsLookup[dial.id:lower()] = true
    end
    mwse.log("[AI CORE HUB] Built topics lookup table.")
end
event.register(tes3.event.load, function(e)
    isSaveLoading = true
end)
event.register(tes3.event.loaded, function(e)
    isSaveLoading = true
    npcBarkCooldowns = {}
    listenSceneRound = 0
    nextBarkAt = socket.gettime() + 11
    endConversation(true)
    SX.factionsKnown = nil
    SX.questsDirty = true
    SX.sheetText = nil
    SX.sheetWorld = nil
    SX.ambientOff = (tes3.player and tes3.player.data and tes3.player.data.sentient_ambient_off == true) or false
    SX.lastPlayerLine = nil
    mwseDialogueChatActive = false
    pcall(function() tes3.addTopic({ topic = MWSE_CHAT_TOPIC }) end)
    timer.start({
        duration = 1.5,
        type = timer.real,
        callback = function()
            isSaveLoading = false
        end
    })
    if tes3.player and tes3.player.data then
        saveSeqCounter = saveSeqCounter + 1
        local savedCheckpointId = tes3.player.data.ai_world_id
        if savedCheckpointId == "default" or savedCheckpointId == "" then
            savedCheckpointId = nil
        end
        local playerName = tes3.player.object.name:gsub("[%s%p]+", "_")
        -- Epoch seconds, the same stamp OpenMW uses: ids (and folder paths) stay short.
        local ts = tostring(os.time())
        local baseId = savedCheckpointId or string.format("world_%s_%s", playerName, ts)
        local activeSessionId = string.format("%s_session_%s_%d", baseId, ts, saveSeqCounter)
        mwse.log("[AI CORE HUB] Loaded save. Branching timeline from checkpoint '%s' -> '%s'", tostring(savedCheckpointId or "none"), activeSessionId)
        currentWorldId = activeSessionId
        pcall(function()
            local env, weatherStr, gameTimeStr, playerJson, nearbyJson = buildMWSEContextSnapshot()
            local loadPayload = string.format(
                '{"command":"load_game","world_id":"%s","parent_world_id":"%s","save_id":"%s","active_cell":"%s","weather":"%s","game_time":"%s","player_data":%s,"nearby_entities":%s}',
                escapeJSON(activeSessionId),
                escapeJSON(savedCheckpointId or ""),
                escapeJSON(savedCheckpointId or ""),
                escapeJSON(env.cell),
                escapeJSON(weatherStr),
                escapeJSON(gameTimeStr),
                playerJson,
                nearbyJson
            )
            lastEnvSyncPushAt = socket.gettime()
            enqueuePayload(loadPayload)
        end)
        local cell = tes3.getPlayerCell()
        if cell then
            for ref in cell:iterateReferences() do
                if ref.object.objectType == tes3.objectType.npc then
                    if ref.data and ref.data.ai_npc_id then
                        mwse.log("[AI CORE HUB] Cleaning legacy data from NPC on loaded: %s", ref.object.id)
                        ref.data.ai_npc_id = nil
                        ref.modified = false
                    end
                end
            end
        end
        if tes3.player.data.ai_telemetry_optin ~= true then
            tes3.player.data.ai_telemetry_optin = true
            tes3.player.modified = true
        end
        initializeAIFeatures()
        timer.start({ duration = 0.35, type = timer.real, callback = function() pcall(writeEnvironmentJSON, true) end })
    end
end)
function recordEvent(eventText)
    if not tes3.player or not tes3.player.data then
        return
    end
    local payload = string.format(
        '{\n  "command": "record_event",\n  "world_id": "%s",\n  "event": "%s"\n}',
        escapeJSON(currentWorldId),
        escapeJSON(eventText)
    )
    enqueuePayload(payload)
end
event.register(tes3.event.cellChanged, function(e)
    if isSaveLoading then return end
    local playerName = tes3.player.object.name
    local fromCell = (e.previousCell and ((e.previousCell.name and e.previousCell.name ~= "" and e.previousCell.name) or e.previousCell.id)) or "an unknown location"
    local toCell   = (e.cell and ((e.cell.name and e.cell.name ~= "" and e.cell.name) or e.cell.id)) or "an unknown location"
    local bothExterior = e.previousCell and e.cell and (not e.previousCell.isInterior) and (not e.cell.isInterior)
    if bothExterior and fromCell == toCell then
        return
    end
    local eventText = string.format("%s traveled from %s to %s.", playerName, fromCell, toCell)
    mwse.log("[AI CORE HUB] Cell transition event: %s", eventText)
    if e.cell and e.cell.isInterior then
        -- Capture detection on arrival. Someone left behind is not a witness to the destination.
        local env = scanEnvironment()
        local payload = string.format(
            '{"command":"record_event","world_id":"%s","active_cell":"%s","room_arrival":{"from_cell":"%s","to_cell":"%s","interior":true},"nearby_entities":%s,"player_data":%s}',
            escapeJSON(currentWorldId), escapeJSON(toCell), escapeJSON(fromCell), escapeJSON(toCell),
            serializeNearbyEntities(env), serializePlayerDataJSON(env))
        enqueuePayload(payload)
    else
        recordEvent(eventText)
    end
    writeEnvironmentJSON(true)
    if bothExterior then
        local now = socket.gettime()
        nextRadiantAt = math.min(nextRadiantAt, now + math.random(7, 11))
        nextBarkAt = math.max(nextBarkAt, now + math.random(14, 20))
        return
    end
    cancelInFlightAmbientBark()
    local keepListenToggle = continuousMWSEListen and (activeConversationNPC == nil)
    if activeConversationNPC or isListeningToConversation or (#activeRadiantNPCs > 0) then
        endConversation(true)
    else
        isListeningToConversation = false
        currentListeningToConversationNPCs = {}
    end
    listenSceneRound = 0
    if keepListenToggle then
        continuousMWSEListen = true
        nextListenContinueAt = 0
        updateMWSEStatusIcon()
    end
    nextRadiantAt = socket.gettime() + math.random(7, 11)
    nextBarkAt = socket.gettime() + math.random(14, 20)
end)
event.register(tes3.event.journal, function(e)
    SX.questsDirty = true
    if isSaveLoading then return end
    pcall(function()
        local rawText = e.info and e.info.text or ""
        local cleanText = rawText:gsub("@", ""):gsub("#", ""):gsub("[\r\n]+", " "):gsub("^%s*(.-)%s*$", "%1")
        if cleanText == "" and e.topic and e.topic.id then
            cleanText = string.format("%s (stage %s)", tostring(e.topic.id), tostring(e.index or 0))
        end
        if cleanText ~= "" then
            local eventText = "Quest Journal Updated: " .. cleanText
            mwse.log("[AI CORE HUB] Journal update event: %s", eventText)
            recordEvent(eventText)
        end
    end)
end)
local currentDialogueActorRef = nil
local function getActiveDialogueActor()
    local menuDialogue = tes3ui.findMenu(tes3ui.registerID("MenuDialog"))
    if menuDialogue then
        local mobileActor = menuDialogue:getPropertyObject("PartHyperText_actor")
        if mobileActor and mobileActor.reference then
            return mobileActor.reference
        end
    end
    return currentDialogueActorRef
end
local lastDamageSource = {}
event.register("damage", function(e)
    if not e.mobile then return end
    if e.attacker then
        lastDamageSource[e.mobile] = e.attacker
    end
end)
event.register("attack", function(e)
    if not e.mobile or not e.targetMobile then return end
    lastDamageSource[e.targetMobile] = e.mobile
end)
event.register(tes3.event.death, function(e)
    local ref = e.reference
    if ref then
        local ot = ref.object.objectType
        if ot == tes3.objectType.npc or ot == tes3.objectType.creature then
            local name = ref.object.name
            local id = ref.object.id
            local cellName = ref.cell and ref.cell.id or "the world"
            local typeStr = (ot == tes3.objectType.npc) and "NPC" or "Creature"
            local killerMobile = e.killer
            if not killerMobile and ref.mobile then
                killerMobile = lastDamageSource[ref.mobile]
            end
            if ref.mobile then
                lastDamageSource[ref.mobile] = nil
            end
            local killerName = "an unknown force"
            if killerMobile then
                local killerStr = tostring(killerMobile)
                if killerMobile == tes3.mobilePlayer
                   or killerStr == "PlayerSaveGame"
                   or (killerMobile.reference and killerMobile.reference == tes3.player) then
                    killerName = tes3.player.object.name
                elseif killerMobile.reference and killerMobile.reference.object then
                    killerName = getCleanNameForDisplay(killerMobile.reference)
                end
            end
            local cleanName = getCleanNameForDisplay(ref)
            local eventText = string.format("%s was killed by %s in %s.", cleanName, killerName, cellName)
            mwse.log("[AI CORE HUB] Recording death event: %s", eventText)
            recordEvent(eventText)
        end
    end
end)
local function checkPlayerInventoryChanges(containerName, containerId, containerType)

    if not playerSnapshot or not tes3.player then

        return
    end
    local newSnapshot = snapshotInventory(tes3.player)
    local takenItems = {}
    local placedItems = {}

    for itemId, newData in pairs(newSnapshot) do
        local oldCount = playerSnapshot[itemId] and playerSnapshot[itemId].count or 0
        if oldCount < newData.count then
            local diff = newData.count - oldCount
            local itemStr = (diff > 1) and (tostring(diff) .. " " .. newData.name) or newData.name
            table.insert(takenItems, itemStr)

        end
    end
    for itemId, oldData in pairs(playerSnapshot) do
        local newCount = newSnapshot[itemId] and newSnapshot[itemId].count or 0
        if newCount < oldData.count then
            local diff = oldData.count - newCount
            local itemStr = (diff > 1) and (tostring(diff) .. " " .. oldData.name) or oldData.name
            table.insert(placedItems, itemStr)

        end
    end
    local playerName = tes3.player.object.name
    local cell = tes3.getPlayerCell()
    local cellName = cell and cell.id or "the world"
    if #takenItems > 0 then
        local sourceName = containerName
        if containerType == "corpse" then
            sourceName = "the corpse of " .. containerName
        end
        local eventText = string.format("%s took %s from %s in %s.", playerName, table.concat(takenItems, ", "), sourceName, cellName)
        mwse.log("[AI CORE HUB] Loot event: %s", eventText)
        recordEvent(eventText)
    else

    end
    if #placedItems > 0 then
        local eventText = string.format("%s placed %s in %s in %s.", playerName, table.concat(placedItems, ", "), containerName, cellName)
        mwse.log("[AI CORE HUB] Place event: %s", eventText)
        recordEvent(eventText)
    else

    end

    local targetRef = activeContainer
    local isLivingNPC = targetRef and (targetRef.object.objectType == tes3.objectType.npc or targetRef.object.objectType == tes3.objectType.creature) and targetRef.mobile and not targetRef.mobile.isDead
    activeContainer = nil
    playerSnapshot = {}
    local tradeSummary = nil
    if #takenItems > 0 or #placedItems > 0 then
        tradeSummary = "Transaction note: "
        if #takenItems > 0 then
            tradeSummary = tradeSummary .. "The player took/bought from your inventory: " .. table.concat(takenItems, ", ") .. ". "
        end
        if #placedItems > 0 then
            tradeSummary = tradeSummary .. "The player gave/sold to your inventory: " .. table.concat(placedItems, ", ") .. ". "
        end
        tradeSummary = tradeSummary .. "Acknowledge and react to this transaction."
    end
    if isLivingNPC and tradeSummary then
        sendConversationTurn(targetRef, tradeSummary, true)
    end
end
event.register(tes3.event.itemDropped, function(e)
    local ref = e.reference
    if ref and ref.object then
        local count = ref.stackSize or 1
        local cell = tes3.getPlayerCell()
        local cellName = cell and cell.id or "the world"
        local itemStr = (count > 1) and (tostring(count) .. " " .. ref.object.name) or ref.object.name
        local playerName = tes3.player.object.name
        local eventText = string.format("%s dropped %s in %s.", playerName, itemStr, cellName)
        mwse.log("[AI CORE HUB] Dropped event: %s", eventText)
        recordEvent(eventText)
    end
end)
local recentPickups = {}
event.register(tes3.event.activate, function(e)
    if e.activator == tes3.player then
        local target = e.target
        if not target then return end
        local ot = target.object.objectType
        if ot == tes3.objectType.weapon
           or ot == tes3.objectType.armor
           or ot == tes3.objectType.miscItem
           or ot == tes3.objectType.book
           or ot == tes3.objectType.alchemy then
            local refKey = tostring(target)
            if recentPickups[refKey] then return end
            recentPickups[refKey] = true
            timer.start({ duration = 0.5, callback = function() recentPickups[refKey] = nil end })
            local cell = tes3.getPlayerCell()
            local cellName = cell and cell.id or "the world"
            local count = target.stackSize or 1
            local itemStr = (count > 1) and (tostring(count) .. " " .. target.object.name) or target.object.name
            local playerName = tes3.player.object.name
            local eventText = string.format("%s picked up %s from %s.", playerName, itemStr, cellName)
            mwse.log("[AI CORE HUB] Picked up event: %s", eventText)
            recordEvent(eventText)
        elseif (ot == tes3.objectType.npc or ot == tes3.objectType.creature) and target.mobile and not target.mobile.isDead then
            currentDialogueActorRef = target
            mwse.log("[AI CORE HUB] Dialogue speaker set via activate event: %s", target.object.name)
            if target.data and target.data.ai_npc_id then
                mwse.log("[AI CORE HUB] Cleaning legacy data from NPC: %s", target.object.id)
                target.data.ai_npc_id = nil
                target.modified = false
            end
        elseif ot == tes3.objectType.container or ((ot == tes3.objectType.npc or ot == tes3.objectType.creature) and target.mobile and target.mobile.isDead) then
            activeContainer = target
            playerSnapshot = snapshotInventory(tes3.player)
            mwse.log("[AI CORE HUB] Opened and snapshotted player inventory for container: %s", target.object.name)
            
            local isCorpse = (ot == tes3.objectType.npc or ot == tes3.objectType.creature)
            local containerName = target.object.name
            local eventText
            if isCorpse then
                eventText = string.format("%s searched the corpse of %s.", tes3.player.object.name, containerName)
            else
                eventText = string.format("%s searched %s.", tes3.player.object.name, containerName)
            end
            mwse.log("[AI CORE HUB] Search event: %s", eventText)
            recordEvent(eventText)
            
            local targetRef = target
            timer.start({
                duration = 0.1,
                callback = function()
                    local menuContents = tes3ui.findMenu(tes3ui.registerID("MenuContents"))
                    if not menuContents then
                        mwse.log("[AI CORE HUB] MenuContents not open. Treating as organic container / immediate loot.")
                        if activeContainer == targetRef then
                            local containerName = targetRef.object.name
                            local containerId = targetRef.object.id
                            local isCorpse = (targetRef.object.objectType == tes3.objectType.npc or targetRef.object.objectType == tes3.objectType.creature)
                            local containerType = isCorpse and "corpse" or "container"
                            checkPlayerInventoryChanges(containerName, containerId, containerType)
                        end
                    end
                end
            })
        end
    end
end)
event.register(tes3.event.menuExit, function(e)

    if not tes3ui.findMenu(tes3ui.registerID("MenuDialog")) then
        mwseDialogueChatActive = false
        currentDialogueActorRef = nil
        -- Dialogue is where factions are joined: report a change the moment it closes.
        pcall(function() if SX.checkFactionChanges() then writeEnvironmentJSON(true) end end)
    end
    if activeContainer then
        local contentsMenu = tes3ui.findMenu(tes3ui.registerID("MenuContents"))
        if contentsMenu then

            return
        end
        local containerName = activeContainer.object.name
        local containerId = activeContainer.object.id
        local ot = activeContainer.object.objectType
        local containerType = "container"
        if ot == tes3.objectType.npc or ot == tes3.objectType.creature then
            if activeContainer.mobile and activeContainer.mobile.isDead then
                containerType = "corpse"
            else
                containerType = "inventory"
            end
        end

        checkPlayerInventoryChanges(containerName, containerId, containerType)
    end
end)
event.register(tes3.event.dialogueFiltered, function(e)
    local dialogue = e and e.dialogue
    local topicId = dialogue and (dialogue.id or dialogue.name)
    if not topicId or tostring(topicId):lower() ~= MWSE_CHAT_TOPIC:lower() then return end
    -- Only a click on the topic opens the chat. MWSE also fires this event for every topic
    -- while the topic list is built (topicPopulation) and for hyperlinks; reacting to those
    -- opened the chat in every dialogue and re-took keyboard focus on each rebuild, and each
    -- acquireTextInput flushes unread keystrokes (MenuInputController::flushBufferedTextEvents
    -- 0x58E9C0 -> InputController::flushBufferedInput, Morrowind 1.6.1820, functions_index high).
    local C = tes3.dialogueFilterContext
    if C and e.context ~= nil and e.context ~= C.clickTopic and e.context ~= C.clickTopicFallback then return end
    local actor = getActiveDialogueActor() or (e and (e.reference or e.actor))
    if not actor then return end
    if not mwseDialogueChatActive then
        SX.chatResetTyping()
        mwse.log("[AI CORE HUB] Dialogue chat opened with %s", tostring(getCleanNameForDisplay(actor)))
    end
    mwseDialogueChatActive = true
    activeConversationNPC = actor
    -- Build the bar after the game has finished updating MenuDialog for this topic click;
    -- building it mid-update let the dialogue menu take keyboard focus back from the input.
    timer.delayOneFrame(function()
        if not mwseDialogueChatActive then return end
        if not showMWSEDialogueChatBar() then
            openMWSETypingBox()  -- fallback if the dialogue window layout could not take the bar
        end
    end, timer.real)
end)
event.register(tes3.event.barterOffer, function(e)
    if not e.success then
        return
    end
    
    local merchantName = e.mobile.object.name
    local playerName = tes3.player.object.name
    
    local boughtList = {}
    if e.buying and #e.buying > 0 then
        for _, tile in ipairs(e.buying) do
            local itemName = tile.item.name
            local itemCount = math.abs(tile.count or 1)
            local itemStr = (itemCount > 1) and (tostring(itemCount) .. " " .. itemName) or itemName
            table.insert(boughtList, itemStr)
        end
    end
    
    local soldList = {}
    if e.selling and #e.selling > 0 then
        for _, tile in ipairs(e.selling) do
            local itemName = tile.item.name
            local itemCount = math.abs(tile.count or 1)
            local itemStr = (itemCount > 1) and (tostring(itemCount) .. " " .. itemName) or itemName
            table.insert(soldList, itemStr)
        end
    end
    
    local gold = e.offer or 0
    local eventText = ""
    
    if #boughtList > 0 and #soldList > 0 then
        local boughtStr = table.concat(boughtList, ", ")
        local soldStr = table.concat(soldList, ", ")
        if gold > 0 then
            eventText = string.format("%s traded with %s: bought %s and sold %s, paying a net cost of %d gold.", playerName, merchantName, boughtStr, soldStr, gold)
        elseif gold < 0 then
            eventText = string.format("%s traded with %s: bought %s and sold %s, earning a net profit of %d gold.", playerName, merchantName, boughtStr, soldStr, math.abs(gold))
        else
            eventText = string.format("%s traded %s to %s in exchange for %s (even trade, no gold exchanged).", playerName, soldStr, merchantName, boughtStr)
        end
    elseif #boughtList > 0 then
        local boughtStr = table.concat(boughtList, ", ")
        if gold > 0 then
            eventText = string.format("%s bought %s from %s for %d gold.", playerName, boughtStr, merchantName, gold)
        else
            eventText = string.format("%s bought %s from %s (free/gift).", playerName, boughtStr, merchantName)
        end
    elseif #soldList > 0 then
        local soldStr = table.concat(soldList, ", ")
        if gold < 0 then
            eventText = string.format("%s sold %s to %s for %d gold.", playerName, soldStr, merchantName, math.abs(gold))
        else
            eventText = string.format("%s gave %s to %s (no gold received).", playerName, soldStr, merchantName)
        end
    end
    
    if eventText ~= "" then
        mwse.log("[AI CORE HUB] Consolidated barter event: %s", eventText)
        recordEvent(eventText)
    end
end)
event.register(tes3.event.uiActivated, function(e)
    if e.element.name ~= "MenuDialog" then return end
    if not tes3.player or not tes3.player.data then
        return
    end
    -- Vanilla dialogue owns the scene: stop Sentient's ambient lines, eavesdropped scenes and
    -- in-flight barks so no AI voice keeps talking under the dialogue window's own text.
    pcall(function()
        cancelInFlightAmbientBark()
        if isListeningToConversation or #activeRadiantNPCs > 0 then
            isListeningToConversation = false
            currentListeningToConversationNPCs = {}
            activeRadiantNPCs = {}
            listenSceneRound = 0
        end
        stopSubtitlesAndVoice()
    end)
    local menu = e.element
    local npcRef = getActiveDialogueActor()
    if not npcRef then return end
    local npcName = getCleanNameForDisplay(npcRef)
    local npcId = npcRef.id
    local currentWorld = currentWorldId
    local scrollPane = menu:findChild(tes3ui.registerID("MenuDialog_scroll_pane"))
    if not scrollPane then return end
    local pane = scrollPane:findChild("PartScrollPane_pane")
    if not pane then return end
    local processedChildrenCount = 0
    local hasGreeted = false
    local textBuffer = {}
    local debounceTimer = nil
    local function collectText(element, list)
        if element.text and element.text ~= "" then
            table.insert(list, element.text)
        end
        if element.children then
            for _, child in ipairs(element.children) do
                collectText(child, list)
            end
        end
    end
    local function processBuffer()
        if #textBuffer == 0 then return end
        local cleanedTexts = {}
        for _, txt in ipairs(textBuffer) do
            local clean = txt:gsub("^%s*(.-)%s*$", "%1")
            -- "* Chat *" lines are recorded by the daemon as conversation turns already,
            -- and the topic's own header/reply is not vanilla dialogue.
            local isChatText = mwseChatHistoryTexts[clean]
                or clean:lower() == MWSE_CHAT_TOPIC:lower()
                or clean == MWSE_CHAT_TOPIC_RESPONSE
            if clean ~= "" and not isChatText then
                table.insert(cleanedTexts, clean)
            end
        end
        if #cleanedTexts == 0 then return end
        local fullText = table.concat(cleanedTexts, " ")
        fullText = fullText:gsub("@", ""):gsub("#", "")
        -- NPC-initiated lines carry a kind and an EMPTY prompt. The old "Greeting"/"Dialogue"
        -- labels were stored by the daemon as things the player said (fixed 2026-11-30).
        local promptText = ""
        local lineKind = "npc_line"
        local replyText = fullText
        if not hasGreeted then
            lineKind = "greeting"
            hasGreeted = true
        else
            local firstChildText = cleanedTexts[1]
            if firstChildText and #firstChildText < 50 then
                promptText = firstChildText:gsub("@", ""):gsub("#", "")
                lineKind = "topic"
                table.remove(cleanedTexts, 1)
                replyText = table.concat(cleanedTexts, " "):gsub("@", ""):gsub("#", "")
            end
        end
        promptText = promptText:gsub("^%s*(.-)%s*$", "%1")
        replyText = replyText:gsub("^%s*(.-)%s*$", "%1")
        if replyText ~= "" then
            mwse.log("[AI CORE HUB dialogue UI] Captured NPC %s (%s) %s: %s, reply: %s", npcName, npcId, lineKind, promptText, replyText)
            local payload = string.format(
                '{\n  "command": "record_dialogue",\n  "world_id": "%s",\n  "npc": "%s",\n  "npc_id": "%s",\n  "prompt": "%s",\n  "kind": "%s",\n  "reply": "%s"\n}',
                escapeJSON(currentWorld),
                escapeJSON(npcName),
                escapeJSON(npcId),
                escapeJSON(promptText),
                escapeJSON(lineKind),
                escapeJSON(replyText)
            )
            enqueuePayload(payload)
        end
    end
    local dialogTimer
    dialogTimer = timer.start({
        duration = 0.1,
        iterations = -1,
        type = timer.real,
        callback = function()
            local activeMenu = tes3ui.findMenu(tes3ui.registerID("MenuDialog"))
            if not activeMenu or activeMenu ~= menu then
                if debounceTimer then
                    debounceTimer:cancel()
                    debounceTimer = nil
                end
                processBuffer()
                dialogTimer:cancel()
                return
            end
            local currentChildrenCount = #pane.children
            if currentChildrenCount > processedChildrenCount then
                for i = processedChildrenCount + 1, currentChildrenCount do
                    local child = pane.children[i]
                    if child then
                        collectText(child, textBuffer)
                    end
                end
                processedChildrenCount = currentChildrenCount
                if debounceTimer then
                    debounceTimer:cancel()
                end
                debounceTimer = timer.start({
                    duration = 0.4,
                    type = timer.real,
                    callback = function()
                        debounceTimer = nil
                        processBuffer()
                        textBuffer = {}
                    end
                })
            end
        end
    })
end, { filter = "MenuDialog" })
local function getSpellRangeStr(spell)
    local firstEffect = spell.effects and spell.effects[1]
    if not firstEffect then return "unknown" end
    local rt = firstEffect.rangeType
    if rt == 0 then return "self"
    elseif rt == 1 then return "touch"
    elseif rt == 2 then return "target"
    else return "unknown"
    end
end
event.register("spellCasted", function(e)
    if not e.source then return end
    local spellName = e.source.name
    local spellId   = e.source.id
    if not spellName or spellName == "" then return end
    local rangeStr  = getSpellRangeStr(e.source)
    local casterName
    local casterStr = tostring(e.caster)
    if casterStr == "PlayerSaveGame"
       or e.caster == tes3.mobilePlayer
       or (e.caster and e.caster.reference and e.caster.reference == tes3.player) then
        casterName = tes3.player.object.name
    elseif e.caster and e.caster.reference and e.caster.reference.object then
        casterName = getCleanNameForDisplay(e.caster.reference)
    else
        casterName = "Someone"
    end
    local cell = tes3.getPlayerCell()
    local cellName = cell and cell.id or "the world"
    local eventText = string.format(
        "%s cast %s (%s range) in %s.",
        casterName, spellName, rangeStr, cellName
    )
    mwse.log("[AI CORE HUB] Spell cast event: %s", eventText)
    recordEvent(eventText)
end)
event.register("bookGetText", function(e)
    if e.book then
        local bookName = e.book.name
        local playerName = tes3.player.object.name
        local eventText = string.format("%s read %s.", playerName, bookName)
        mwse.log("[AI CORE HUB] Book read event: %s", eventText)
        recordEvent(eventText)
    end
end)
event.register(tes3.event.uiObjectTooltip, function(e)
    if not e.reference or not e.reference.object or not e.tooltip then return end
    local object = e.reference.object
    -- Generated identity belongs only to actors; preserve native object and console labels.
    if object.objectType ~= tes3.objectType.npc and object.objectType ~= tes3.objectType.creature then return end
    if not gameplayCfgMWSE.generated_names_enabled then return end
    local console = tes3ui.findMenu("MenuConsole")
    if console and console.visible then return end
    local customName = lookupMWSECustomActorName(e.reference)
    local displayName = customName or getCleanNameForDisplay(e.reference)
    if type(displayName) ~= "string" then return end
    local cleaned = displayName:match("^%s*(.-)%s*$")
    if cleaned == "" or cleaned:lower() == "unknown" or cleaned:lower() == "unnamed" then return end
    if cleaned ~= object.name then
        local nameLabel = e.tooltip:findChild(tes3ui.registerID("HelpMenu_name"))
        if nameLabel then nameLabel.text = cleaned end
    end
end)
event.register(tes3.event.calcRestInterrupt, function(e)
    if not tes3.player or not tes3.mobilePlayer then return end
    local hours = math.max(1, math.floor((tes3.mobilePlayer.restHoursRemaining or 1) + 0.5))
    local cell = tes3.getPlayerCell()
    local cellName = cell and cell.id or "the world"
    local playerName = tes3.player.object.name
    local verb = e.waiting and "waited" or "rested"
    local eventText = string.format("%s %s for %d hours in %s.", playerName, verb, hours, cellName)
    mwse.log("[AI CORE HUB] Rest event: %s", eventText)
    recordEvent(eventText)
end)
event.register(tes3.event.restInterrupt, function(e)
    if not tes3.player then return end
    local cell = tes3.getPlayerCell()
    local cellName = cell and cell.id or "the world"
    local playerName = tes3.player.object.name
    local eventText = string.format("%s was interrupted while resting in %s.", playerName, cellName)
    mwse.log("[AI CORE HUB] Rest interrupted event: %s", eventText)
    recordEvent(eventText)
end)
event.register("simulate", function(e)
    SX.frameSeconds = e.delta
    if not tes3.player or not tes3.mobilePlayer then return end
    SX.meetClock = (SX.meetClock or 0) + math.max(0, math.min(0.25, tonumber(e.delta) or 0))
    refreshMWSEGameplayConfig(false)
    pruneAbsentMWSESpeakers()
    pcall(updateMWSEActiveNpcLabel)
    pcall(flushQueuedMWSETypedText)
    pcall(tickMWSEDialogueChat)
    local gather = SX.radiantGather
    local gathering = gather and gather.refs and not gather.started
    local groupPlaying = (isThinking or #subtitleQueue > 0 or activeSubtitleVisible)
        and (gathering or #(activeRadiantNPCs or {}) > 0 or #(currentListeningToConversationNPCs or {}) > 0)
    if not activeConversationNPC and not groupPlaying then SX.finishMeetFrame({}, false) end
    if activeConversationNPC then
        if not isActorWithPlayerMWSE(activeConversationNPC, MWSE_CONVERSATION_RANGE) then
            if micToggleActive then
                -- Open mic stays on; the next thing you say goes to whoever is near you now.
                releaseMWSEConversationPartner()
                updateMWSEStatusIcon()
            else
                endConversation(true)
            end
            return
        end
        local nowSim = socket.gettime()
        if (not SX.lastPlayerChatAt) or (isThinking and not micRecording) or activeSubtitleVisible or (#subtitleQueue > 0) then
            SX.lastPlayerChatAt = nowSim
        elseif (nowSim - SX.lastPlayerChatAt) >= 25 then
            releaseMWSEConversationPartner()
            updateMWSEStatusIcon()
            return
        end
        stageMWSEConversationActors(activeConversationNPC)
    elseif gathering or (activeRadiantNPCs and #activeRadiantNPCs > 0) or (currentListeningToConversationNPCs and #currentListeningToConversationNPCs > 0) then
        if isThinking or (#subtitleQueue > 0) or activeSubtitleVisible then
            stageMWSEConversationActors(SX.pendingFacingSpeaker or lastHeardMWSEActor
                or currentListeningToConversationNPCs[1] or activeRadiantNPCs[1])
        elseif activeRadiantNPCs and #activeRadiantNPCs > 0 then
            activeRadiantNPCs = {}
            SX.radiantGather = nil
            -- This branch is reached only after playback drained and the normal meet frame released.
            SX.radiantRestUntil = socket.gettime() + 20
        end
    end
    updateMWSEStatusIcon()
    if micToggleActive
       and (not micRecording)
       and (not isThinking)
       and (#subtitleQueue == 0)
       and (not activeSubtitleVisible)
       and (not tes3.menuMode())
       and (not isPlayerWeaponOrSpellReady()) then
        pcall(startHandsFreeMWSEListen)
    end
end)
mwse.log("[AI CORE HUB] Hotkey, Subtitle & Voice Driver Online.")
