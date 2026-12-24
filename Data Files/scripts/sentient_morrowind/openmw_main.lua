-- Sentient Morrowind: OpenMW 0.51+ Hotkey, Subtitle, Voice & Telemetry Orchestrator
local self    = require('openmw.self')
local types   = require('openmw.types')
local nearby  = require('openmw.nearby')
local ui      = require('openmw.ui')
local input   = require('openmw.input')
local util    = require('openmw.util')
local core    = require('openmw.core')
local ambient = require('openmw.ambient')
local async   = require('openmw.async')
local vfs     = require('openmw.vfs')
local I       = require('openmw.interfaces')

local sentIPC = require('scripts.sentient_morrowind.sent_ipc')
local sentSer = require('scripts.sentient_morrowind.sent_serialize')
local dialogueChat = require('scripts.sentient_morrowind.sent_dialogue_chat')
local inputGuard = require('scripts.sentient_morrowind.sent_input_guard')

local UI = I.UI

-- ─── State ───────────────────────────────────────────────────────────────────
local activeNPC             = nil
local isListening           = false
local listeningNPCs         = {}
local activeRadiantNPCs     = {}
local lastHeardActor        = nil
local reqCounter            = 0
local currentReqId          = ""
local isThinking            = false
local lastRequestType       = nil
local pendingCallback       = nil
local thinkingStartTime     = nil
local shownStreamSentences  = 0
local streamSpeakerFallback = "NPC"
local streamTargetActor     = nil
local ipcPollAccum          = 0   -- real time of the last IPC poll (core.getRealTime)

local currentOfferedItems   = nil
local currentRequestedItems = nil
local currentPlayingVoice   = nil
local currentVoiceActor     = nil
local voiceEnabled          = true
local micRecording          = false
local micToggleActive       = false
local pendingVoiceCheck     = nil
local stageKeepAliveAccum   = 0
local stalePruneAccum       = 0
local startHandsFreeMicListen

local subtitleElement       = nil
local subtitleQueue         = {}
local activeSubtitleEnd     = 0
local statusIconElement     = nil
local currentStatusIconKey  = nil
local statusIconTextures    = {}
local nameplateElement      = nil
local currentNameplateText  = nil
local customActorNames      = {}
local actorNamesPollAccum   = 0
local nameplatePollAccum    = 0

local radiantTimer          = 0
local nextRadiantInterval   = 8
local barkTimer             = 0
local nextBarkInterval      = 11
local npcBarkCooldowns      = {}
local continuousListen      = false
local listenContinueTimer   = 0
local listenSceneRound      = 0

local lastInterfaceCloseTime = 0
local logActionEvent, sendAIRequest, sendMicrophoneToggle, startConversationWith, endConversation, tryTriggerAmbientBark

-- Mic-ready signal: true only once the daemon confirms the microphone is actually recording.
local micReady              = false
-- Typing box state
local typingElement         = nil
local typingText            = ""
local queuedTypedText       = nil
-- "Talking to: <name>" HUD label
local activeNpcLabelElement = nil
local activeNpcLabelText    = nil
local statusLabelElement    = nil

-- ─── Gameplay switches (config/gameplay.json, written by the daemon / Web Control Panel) ─────
-- Defaults match the mod's behaviour before these switches existed.
local gameplayCfg = {
    mic_target_mode         = "open",
    text_input_enabled      = true,
    dialogue_chat_voice     = true,
    mic_ready_icon          = true,
    show_active_npc_name    = true,
    generated_names_enabled = true,
    creature_speech         = "all",
}
local gameplayCfgAccum = 999
-- Creatures the daemon said may not talk (CREATURE_SPEECH), so the mic and K skip them.
local mutedActorIds = {}

local function refreshGameplayConfig(dt)
    gameplayCfgAccum = gameplayCfgAccum + (dt or 0)
    if gameplayCfgAccum < 2.0 then return end
    gameplayCfgAccum = 0
    pcall(function()
        local f = vfs.open("scripts/sentient_morrowind/config/gameplay.json")
        if not f then return end
        local raw = f:read("*all")
        f:close()
        local dec = sentIPC.decodeJSON(raw)
        if type(dec) ~= "table" then return end
        local prevCreatureMode = gameplayCfg.creature_speech
        for k, v in pairs(dec) do
            if gameplayCfg[k] ~= nil and type(v) == type(gameplayCfg[k]) then
                gameplayCfg[k] = v
            end
        end
        if gameplayCfg.creature_speech ~= prevCreatureMode then
            mutedActorIds = {}
        end
    end)
end

local function isMutedActor(actor)
    if not actor then return false end
    local muted = false
    pcall(function()
        if actor.type == types.Creature and gameplayCfg.creature_speech == "none" then
            muted = true
            return
        end
        local rid = tostring(actor.recordId or ""):lower()
        muted = (rid ~= "" and mutedActorIds[rid] == true)
    end)
    return muted
end

-- ─── Protected Quest Items (never spawn or take) ─────────────────────────────
local PROTECTED_QUEST_ITEMS = {
    ["bk_a1_1_caiuspackage"] = true,
    ["bk_a1_1_directionscaiuscosades"] = true,
    ["dwemer_puzzle_box"] = true,
    ["misc_dwrv_ark_cube00"] = true,
    ["skull_llevule"] = true,
    ["bk_sharn_necromancynotes"] = true,
    ["bk_huleeyanotes"] = true,
    ["bk_mehraamunotes"] = true,
    ["bk_hassournotes"] = true,
    ["corprus weepings_unique"] = true,
    ["misc_6th_ash_statue_01"] = true,
    ["wraithguard"] = true,
    ["misc_wraithguard_no_equip"] = true,
    ["wraithguard_jury_rig"] = true,
    ["keening"] = true,
    ["sunder"] = true,
    ["moon_and_star"] = true,
    ["shadow_shield"] = true,
    ["teeth_of_the_urshilaku"] = true,
    ["madstone"] = true,
    ["robe_hortator"] = true,
    ["ring_hortator"] = true,
    ["belt_hortator"] = true,
    ["amulet_hortator"] = true,
    ["bk_processus_tax"] = true,
    ["note to hrisskar"] = true,
    ["chargen captain's door"] = true,
    ["chargen door key"] = true,
    ["key_chargen_doors"] = true,
    ["key_chargen_cabinet"] = true,
    ["chargendoorjournal"] = true,
    ["artifact_azura_star"] = true,
    ["artifact_bittercup"] = true,
    ["claymore_chrysamere"] = true,
    ["katana_goldbrand_unique"] = true,
    ["volendrung"] = true,
    ["longsword_umbra_unique"] = true,
    ["boots_apostle_unique"] = true,
    ["boots_blind_unique"] = true,
    ["boots_speed_unique"] = true,
    ["cuirass_savior_unique"] = true,
    ["ebon_plate_cuirass_unique"] = true,
    ["cuirass_dragonbone_unique"] = true,
    ["helm_oreyn_bearclaw_unique"] = true,
    ["helm_clavicusvile"] = true,
    ["shield_auriel"] = true,
    ["shield_eleidon_unique"] = true,
    ["shield_spellbreaker"] = true,
    ["staff_magnus_unique"] = true,
    ["staff_hasedoki_unique"] = true,
    ["mace_molag_bal_unique"] = true,
    ["mace_slurring_unique"] = true,
    ["dagger_fang_unique"] = true,
    ["bow_of_shadows"] = true,
    ["blade_nornal"] = true,
    ["pyroil_tar"] = true,
}

local function filterProtectedItems(itemList)
    if not itemList then return nil end
    local safe = {}
    for _, it in ipairs(itemList) do
        local recId = (it.id or ""):lower():match("^%s*(.-)%s*$")
        local isProtected = PROTECTED_QUEST_ITEMS[recId]
            or recId:sub(1, 6) == "bk_a1_" or recId:sub(1, 6) == "bk_a2_"
            or recId:sub(1, 6) == "index_" or recId:sub(1, 11) == "key_chargen"
        if not isProtected then
            table.insert(safe, it)
        else
            print(string.format("[SENTIENT_UI SECURITY] Filtered protected quest item/artifact: '%s'", recId))
        end
    end
    if #safe > 0 then return safe end
    return nil
end

local function formatItemsDesc(items)
    local names = {}
    for _, it in ipairs(items or {}) do
        local dName = (sentSer.getItemDisplayName and sentSer.getItemDisplayName(it))
            or (it.name and it.name ~= "" and it.name)
            or (it.id or "item"):gsub("_", " ")
        local prefix = (it.count and it.count > 1) and (tostring(it.count) .. " ") or ""
        table.insert(names, prefix .. dName)
    end
    return table.concat(names, ", ")
end

-- ─── Helpers ─────────────────────────────────────────────────────────────────
local function showNotice(msg)
    if not msg or msg == "" then return end
    pcall(function()
        ui.showMessage(tostring(msg), { showInDialogue = false })
    end)
end

local function isPlayerActor(act)
    if not act then return false end
    if act == self then return true end
    local isPlr = false
    pcall(function()
        if act.recordId == "player" then
            isPlr = true
        elseif types.Player and types.Player.objectIsInstance and types.Player.objectIsInstance(act) then
            isPlr = true
        end
    end)
    return isPlr
end

local function isLivingActor(actor)
    if not actor or isPlayerActor(actor) then return false end
    local alive = false
    pcall(function()
        if actor.isValid and not actor:isValid() then return end
        if actor.type ~= types.NPC and actor.type ~= types.Creature then return end
        local hp = types.Actor.stats.dynamic.health(actor).current or 0
        alive = hp > 0
    end)
    return alive
end

local function isActorInCombat(actor)
    local inCombat = false
    pcall(function()
        local st = types.Actor.getStance(actor)
        inCombat = (st == types.Actor.STANCE.Weapon or st == types.Actor.STANCE.Spell)
    end)
    return inCombat
end

-- How far a conversation partner can drift before the mod lets go of them.
local CONVERSATION_RANGE = 1400
-- Queued lines from a speaker farther than this (or in another cell) are dropped, never voiced.
local SPEAKER_RANGE = 3000
-- 4.2 state and helpers live in this one table: the main chunk is two locals short of
-- Lua's limit of 200, so new code must not add top-level locals.
local SX = {
    -- Hearing distances (game units; about 70 per metre). NPC-to-NPC scenes used to be picked
    -- up to 1800 units away and voiced up to 3000, so the player saw subtitles from people
    -- they could not possibly hear (2026-11-30).
    HEAR_RANGE = 1000,   -- ambient/eavesdropped speech the player can actually hear
    PAIR_RANGE = 650,    -- NPCs must stand this close to each other to be talking together
    TALK_RANGE = 700,    -- who can answer the open mic or K
}

-- True when `actor` stands in the same space as the player. Every interior uses its own local
-- coordinates, so two different interiors can look "close" by raw distance (Clagius in his Balmora
-- shop vs. the player in a tradehouse elsewhere). Compare cells first; distance only means
-- something once both are in the same interior, or both are outside in the same worldspace.
local function sharesPlayerSpace(actor)
    local shares = false
    local ok = pcall(function()
        local aCell, pCell = actor.cell, self.cell
        if not aCell or not pCell then return end
        if pCell.isExterior or aCell.isExterior then
            if not (pCell.isExterior and aCell.isExterior) then return end
            if pCell.worldSpaceId ~= nil and aCell.worldSpaceId ~= nil then
                shares = (pCell.worldSpaceId == aCell.worldSpaceId)
            else
                shares = true
            end
            return
        end
        if pCell.id ~= nil and aCell.id ~= nil then
            shares = (pCell.id == aCell.id)
        else
            shares = (aCell == pCell) or (aCell.name ~= nil and aCell.name ~= "" and aCell.name == pCell.name)
        end
    end)
    return ok and shares
end

-- Alive, in the player's cell/worldspace, and within maxDist units.
local function isActorWithPlayer(actor, maxDist)
    if not isLivingActor(actor) or not sharesPlayerSpace(actor) then return false end
    local ok, d = pcall(function() return (actor.position - self.position):length() end)
    return ok and d <= (maxDist or CONVERSATION_RANGE)
end

local function filterActorsWithPlayer(list, maxDist)
    local kept = {}
    for _, a in ipairs(list or {}) do
        if isActorWithPlayer(a, maxDist) then table.insert(kept, a) end
    end
    return kept
end

local function actorHasLineOfSight(first, second)
    local ok, ray = pcall(function()
        local fromZ = (first.type == types.Creature) and 32 or 100
        local toZ   = (second.type == types.Creature) and 32 or 70
        local from = first.position + util.vector3(0, 0, fromZ)
        local to = second.position + util.vector3(0, 0, toZ)
        return nearby.castRay(from, to, { ignore = first })
    end)
    if not ok then return false end
    if (not ray) or (not ray.hit) then return true end
    if ray.hitObject == second then return true end
    if second == self and isPlayerActor(ray.hitObject) then return true end
    return false
end

local function findNearbyActorByNameOrId(nameOrId)
    if not nameOrId or nameOrId=="" or not nearby.actors then return nil end
    local wanted=tostring(nameOrId):lower()
    local base,inst=wanted:match("^(.-)#(.+)$")
    local exact,record,name=nil,nil,nil
    local exactCount,recordCount,nameCount=0,0,0
    for _,actor in ipairs(nearby.actors) do
        if isLivingActor(actor) and actor~=self then
            local native=tostring(actor.id or ""):lower()
            local rec=tostring(actor.recordId or ""):lower()
            if (inst and native==inst and rec==base) or (not inst and native==wanted) then
                exact=actor;exactCount=exactCount+1
            elseif not inst and rec==wanted then
                record=actor;recordCount=recordCount+1
            elseif not inst then
                local display=sentSer.getNPCName(actor)
                if display and display:lower()==wanted then name=actor;nameCount=nameCount+1 end
            end
        end
    end
    if exactCount==1 then return exact end
    if exactCount>1 or inst then return nil end
    if recordCount==1 then return record end
    if recordCount>1 then return nil end
    if nameCount==1 then return name end
    return nil
end

-- True when the player could plausibly hear `actor` talk: same space, within range, and either
-- in line of sight or close enough to hear around a corner.
function SX.canHear(actor, range)
    if not isActorWithPlayer(actor, range or SX.HEAR_RANGE) then return false end
    local d = (actor.position - self.position):length()
    if d <= 350 then return true end
    local ok, vis = pcall(function() return actorHasLineOfSight(self, actor) end)
    return (not ok) or vis == true
end

-- Angle-weighted distance: NPCs in front of the player score lower (better) than NPCs at
-- the side; NPCs behind the player score much worse.
function SX.facingScore(actor)
    local d = (actor.position - self.position):length()
    local okF, fwd = pcall(function() return self.rotation:apply(util.vector3(0, 1, 0)) end)
    if not okF or not fwd or d < 1 then return d end
    local dx, dy = actor.position.x - self.position.x, actor.position.y - self.position.y
    local len = math.sqrt(dx * dx + dy * dy)
    local flen = math.sqrt(fwd.x * fwd.x + fwd.y * fwd.y)
    if len < 1 or flen < 0.001 then return d end
    local cosA = (dx * fwd.x + dy * fwd.y) / (len * flen)
    return d * (1.0 + 1.6 * (1.0 - cosA))
end

-- Speaker range at playback: the conversation partner may follow the player; anyone else
-- (barks, overheard scenes) must still be within hearing distance when the line plays.
function SX.lineAudible(cand, partner)
    if cand.isPlayer or (not cand.actorRef) or isPlayerActor(cand.actorRef) then return true end
    if partner and cand.actorRef == partner then
        return isActorWithPlayer(cand.actorRef, CONVERSATION_RANGE)
    end
    return isActorWithPlayer(cand.actorRef, SX.HEAR_RANGE + 250)
end

local function findNearestConversableNPC(maxDist)
    local lookTarget = sentSer.performEyeRaycast and sentSer.performEyeRaycast()
    if lookTarget and isLivingActor(lookTarget) and not isMutedActor(lookTarget) then
        return lookTarget
    end
    local limit = maxDist or 650
    local bestActor = nil
    local bestDist = limit
    local bestCombatActor = nil
    local bestCombatDist = limit
    if not nearby.actors then return nil end
    for _, actor in ipairs(nearby.actors) do
        if isLivingActor(actor) and not isMutedActor(actor) then
            local d = (actor.position - self.position):length()
            if d <= limit and actorHasLineOfSight(self, actor) then
                if not isActorInCombat(actor) then
                    if d <= bestDist then
                        bestDist = d
                        bestActor = actor
                    end
                elseif d <= bestCombatDist then
                    bestCombatDist = d
                    bestCombatActor = actor
                end
            end
        end
    end
    return bestActor or bestCombatActor
end

-- ─── Frameless HUD Subtitles & Voice Playback Queue ──────────────────────────
local function wrapSubtitleText(fullText, maxCols)
    local lines = {}
    local limit = maxCols or 78
    for para in (tostring(fullText) .. "\n"):gmatch("([^\r\n]*)\r?\n") do
        if para == "" then
            table.insert(lines, "")
        else
            local cur = ""
            for word in para:gmatch("%S+") do
                if cur == "" then
                    cur = word
                elseif #cur + 1 + #word <= limit then
                    cur = cur .. " " .. word
                else
                    table.insert(lines, cur)
                    cur = word
                end
            end
            if cur ~= "" then table.insert(lines, cur) end
        end
    end
    return table.concat(lines, "\n")
end

local STATUS_ICON_PATHS = {
    mic_active = "textures/sentient_morrowind/smw_mic_active.tga",
    mic_armed  = "textures/sentient_morrowind/smw_mic_armed.tga",
    listen     = "textures/sentient_morrowind/smw_listen.tga",
    think      = "textures/sentient_morrowind/smw_think.tga",
}

local function destroyStatusIcon()
    if statusIconElement then
        pcall(function() statusIconElement:destroy() end)
        statusIconElement = nil
    end
    if statusLabelElement then
        pcall(function() statusLabelElement:destroy() end)
        statusLabelElement = nil
    end
    currentStatusIconKey = nil
end

local function updateStatusIcon(curUIMode)
    if curUIMode ~= nil then
        if statusIconElement then destroyStatusIcon() end
        return
    end
    local desired, label = nil, nil
    if micRecording then
        if gameplayCfg.mic_ready_icon then
            -- Only say "speak now" once the daemon confirms the mic is really recording,
            -- so the start of what you say is never cut off.
            if micReady then
                desired, label = "mic_active", "Speak now"
            else
                desired, label = "mic_armed", "Wait..."
            end
        else
            desired = "mic_active"
        end
    elseif continuousListen then
        desired = "listen"
    elseif isThinking and (activeNPC ~= nil or isListening) then
        desired = "think"
    elseif micToggleActive then
        desired = "mic_armed"
    end
    local key = desired and (desired .. "|" .. (label or "")) or nil
    if key == currentStatusIconKey then return end
    destroyStatusIcon()
    if not desired then return end
    local path = STATUS_ICON_PATHS[desired]
    if not path then return end
    if label then
        pcall(function()
            statusLabelElement = ui.create({
                layer = 'HUD',
                type  = ui.TYPE.Text,
                props = {
                    relativePosition = util.vector2(0.965, 0.055),
                    position         = util.vector2(0, 42),
                    anchor           = util.vector2(1.0, 0.0),
                    textSize         = 16,
                    textShadow       = true,
                    textColor        = (label == "Speak now") and util.color.rgb(0.45, 0.95, 0.45) or util.color.rgb(0.75, 0.72, 0.66),
                    text             = label,
                },
            }, { noWarnUnused = true })
        end)
    end
    local ok, el = pcall(function()
        if not statusIconTextures[desired] then
            statusIconTextures[desired] = ui.texture({ path = path })
        end
        return ui.create({
            layer = 'HUD',
            type  = ui.TYPE.Image,
            props = {
                resource         = statusIconTextures[desired],
                relativePosition = util.vector2(0.965, 0.055),
                anchor           = util.vector2(1.0, 0.0),
                size             = util.vector2(38, 38),
                alpha            = 0.92,
            },
        }, { noWarnUnused = true })
    end)
    if ok and el then
        statusIconElement = el
        currentStatusIconKey = key
    end
end

local function destroySubtitle()
    if subtitleElement then
        pcall(function() subtitleElement:destroy() end)
        subtitleElement = nil
    end
end

local function destroyNameplate()
    if nameplateElement then
        pcall(function() nameplateElement:destroy() end)
        nameplateElement = nil
    end
    currentNameplateText = nil
end

-- NPC voices take about a minute to load after launch. Each new message from the daemon is shown once
-- ("loading", time left, "ready"), so the player knows why NPCs are quiet. "Ready" only shows to a
-- player who saw them loading.
SX.voiceStatusShownKey = nil
SX.voiceStatusSawLoading = false
function SX.refreshVoiceStatusFromVFS()
    if not (sentIPC and sentIPC.readVoiceStatusFile) then return end
    local raw = sentIPC.readVoiceStatusFile()
    if not raw then return end
    local st = sentIPC.decodeJSON(raw)
    if type(st) ~= "table" then return end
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
    showNotice(msg)
end

local function refreshActorNamesFromVFS()
    if not (sentIPC and sentIPC.readActorNamesFile) then return end
    local raw = sentIPC.readActorNamesFile()
    if not raw then return end
    local dec = sentIPC.decodeJSON(raw)
    if type(dec) == "table" and type(dec.names) == "table" then
        customActorNames = dec.names
    end
end

local function rememberActorCustomName(actorRef, displayName, speakerId)
    if not displayName or displayName == "" then return end
    if speakerId and speakerId ~= "" then
        local low = tostring(speakerId):lower()
        customActorNames[low] = displayName
        local _, inst = low:match("^(.-)#(.*)$")
        if inst and inst ~= "" then
            customActorNames[inst] = displayName
        end
    end
    if actorRef and isLivingActor(actorRef) then
        local aInst = tostring(actorRef.id or ""):lower()
        local aRec  = tostring(actorRef.recordId or ""):lower()
        if aInst ~= "" then
            customActorNames[aInst] = displayName
            if aRec ~= "" then
                customActorNames[aRec .. "#" .. aInst] = displayName
            end
        end
    end
end

local function lookupCustomActorName(actorRef)
    if not actorRef or not isLivingActor(actorRef) then return nil end
    local aInst = tostring(actorRef.id or ""):lower()
    local aRec  = tostring(actorRef.recordId or ""):lower()
    if aRec ~= "" and aInst ~= "" then
        local exact = customActorNames[aRec .. "#" .. aInst]
        if exact and exact ~= "" then return exact end
    end
    if aInst ~= "" then
        local byInst = customActorNames[aInst]
        if byInst and byInst ~= "" then return byInst end
    end
    if aRec ~= "" then
        local byRec = customActorNames[aRec]
        if byRec and byRec ~= "" then return byRec end
    end
    return nil
end

local function updateCrosshairNameplate(curUIMode)
    if curUIMode ~= nil or not gameplayCfg.generated_names_enabled then
        if nameplateElement then destroyNameplate() end
        return
    end
    local target = sentSer.performEyeRaycast and sentSer.performEyeRaycast()
    if not (target and isLivingActor(target)) then
        if nameplateElement then destroyNameplate() end
        return
    end
    local dist = (target.position - self.position):length()
    if dist > 650 then
        if nameplateElement then destroyNameplate() end
        return
    end
    local customName = lookupCustomActorName(target)
    local vanillaName = sentSer.getNPCName(target) or ""
    if (not customName) or customName == "" or customName:lower() == vanillaName:lower() then
        if nameplateElement then destroyNameplate() end
        return
    end
    if currentNameplateText == customName and nameplateElement then
        return
    end
    destroyNameplate()
    local ok, el = pcall(function()
        return ui.create({
            layer = 'HUD',
            type  = ui.TYPE.Text,
            props = {
                relativePosition = util.vector2(0.5, 0.545),
                anchor           = util.vector2(0.5, 0.0),
                textAlignH       = ui.ALIGNMENT.Center,
                textSize         = 17,
                textColor        = util.color.rgb(0.87, 0.79, 0.62),
                textShadow       = true,
                text             = customName,
            },
        }, { noWarnUnused = true })
    end)
    if ok and el then
        nameplateElement = el
        currentNameplateText = customName
    end
end

local function stopCurrentAudio()
    pendingVoiceCheck = nil
    if currentPlayingVoice then
        pcall(function()
            if ambient and ambient.stopSay then
                ambient.stopSay()
            end
            if ambient and ambient.stopSoundFile then
                ambient.stopSoundFile(currentPlayingVoice)
            end
        end)
        currentPlayingVoice = nil
    end
    -- A line voiced in 3D on an NPC keeps playing unless that NPC's say is stopped too;
    -- without this, a cleared queue could still leave two NPCs talking over each other.
    if currentVoiceActor then
        local target = currentVoiceActor
        currentVoiceActor = nil
        pcall(function()
            core.sendGlobalEvent("Sentient_StopVoice", { target = target })
        end)
    end
end

local function stopActiveVoiceAndSubtitles()
    stopCurrentAudio()
    subtitleQueue = {}
    activeSubtitleEnd = 0
    SX.voiceHardEnd = 0
    destroySubtitle()
end

local function renderSubtitle(speaker, text, isPlayer)
    destroySubtitle()
    local line = tostring(speaker or "NPC") .. ": " .. tostring(text or "")
    local wrapped = wrapSubtitleText(line, 76)
    local textCol = isPlayer and util.color.rgb(0.96, 0.84, 0.45) or util.color.rgb(0.95, 0.90, 0.78)
    local ok, el = pcall(function()
        return ui.create({
            layer = 'HUD',
            type  = ui.TYPE.Text,
            props = {
                relativePosition = util.vector2(0.5, 0.88),
                anchor           = util.vector2(0.5, 1.0),
                multiline        = true,
                textAlignH       = ui.ALIGNMENT.Center,
                textSize         = 18,
                textColor        = textCol,
                textShadow       = true,
                text             = wrapped,
            },
        }, { noWarnUnused = true })
    end)
    if ok and el then
        subtitleElement = el
        return true
    end
    print("[SENTIENT PLAYBACK ERROR] HUD for " .. tostring(speaker) .. ": " .. tostring(el or "no UI element"))
    return false
end

local function isVoicePlaying(actor, file)
    local ok, playing = pcall(function()
        if actor then
            return core.sound.isSayActive(actor)
        end
        return ambient and (ambient.isSayActive() or ambient.isSoundFilePlaying(file))
    end)
    return ok and playing == true
end

local function playVoiceFile(actorRef, audioFile, speaker, isPlayer)
    if not voiceEnabled or not audioFile or audioFile == "" then return true end
    local target
    if not isPlayer then
        if not actorRef then
            print("[SENTIENT PLAYBACK ERROR] Missing NPC for voice: " .. tostring(speaker))
            return false
        end
        target = actorRef.object or actorRef
    end
    local ok, err = pcall(function()
        if target then
            core.sendGlobalEvent("Sentient_SayVoice", { target = target, file = audioFile })
        else
            ambient.say(audioFile)
        end
    end)
    if not ok then
        print("[SENTIENT PLAYBACK ERROR] " .. tostring(speaker) .. ": " .. tostring(err))
        return false
    end
    currentPlayingVoice = audioFile
    currentVoiceActor = target
    pendingVoiceCheck = {
        actor = target, file = audioFile, speaker = speaker, deadline = core.getRealTime() + 1.0,
    }
    return true
end

local function enqueueSubtitleLine(speaker, text, duration, audioFile, actorRef, isPlayer, noStage)
    if not text or text == "" then return end
    -- While the "* Chat *" bar is open, the NPC's lines also go into the dialogue history.
    pcall(function() dialogueChat.showLine(speaker, text, isPlayer) end)
    table.insert(subtitleQueue, {
        speaker   = speaker or "NPC",
        text      = tostring(text),
        duration  = tonumber(duration),
        audioFile = audioFile,
        actorRef  = actorRef,
        isPlayer  = isPlayer == true,
        noStage   = noStage == true,
    })
end

-- ─── Conversation & IPC Lifecycle ────────────────────────────────────────────
local function getStagedParticipants(extraActor)
    local list = {}
    local seen = {}
    local function add(a)
        if a and not seen[a] then
            seen[a] = true
            table.insert(list, a)
        end
    end
    if activeNPC then
        add(activeNPC)
        add(self.object or self)
    end
    for _, a in ipairs(activeRadiantNPCs or {}) do add(a) end
    for _, a in ipairs(listeningNPCs or {}) do add(a) end
    if extraActor then add(extraActor) end
    return list
end

local function stageConversationForSpeaker(speakerActor, duration)
    local participants = getStagedParticipants(speakerActor)
    if #participants == 0 then return end
    local isEavesdrop = (activeNPC == nil)
    pcall(function()
        core.sendGlobalEvent("Sentient_StageConversation", {
            participants = participants,
            speaker      = speakerActor or activeNPC or (listeningNPCs and listeningNPCs[1]) or (activeRadiantNPCs and activeRadiantNPCs[1]) or (self.object or self),
            player       = self.object or self,
            duration     = (tonumber(duration) or 4.0) + 0.75,
            isEavesdrop  = isEavesdrop,
        })
    end)
end

local function unstageConversationActors()
    local participants = getStagedParticipants(nil)
    if #participants == 0 then return end
    pcall(function()
        core.sendGlobalEvent("Sentient_UnstageConversation", {
            participants = participants,
        })
    end)
end

local function handleEngineActions(decoded, targetActor)
    if not decoded then return end
    local actList = decoded.actions or decoded.commands
    if type(actList) ~= "table" or #actList == 0 then return end
    local npcRef = targetActor or activeNPC
    local npcName = (npcRef and sentSer.getNPCName(npcRef)) or "NPC"
    for _, item in ipairs(actList) do
        if type(item) == "table" and item.action and SX.applyLocalAction(item, npcName) then
            -- Handled here: player stats can only change in the player's own script.
        elseif type(item) == "table" and item.action then
            local act = tostring(item.action):lower()
            local val = tonumber(item.value) or 0
            pcall(function()
                local guideTarget
                if act == "guide_to_actor" then
                    guideTarget = findNearbyActorByNameOrId(item.destination_ref)
                    if not guideTarget or guideTarget == npcRef or not isActorWithPlayer(guideTarget, 650)
                        or not isActorWithPlayer(npcRef, 500) or isActorInCombat(npcRef)
                        or guideTarget.cell ~= npcRef.cell then return end
                    unstageConversationActors()
                end
                core.sendGlobalEvent("Sentient_ExecuteAction", {
                    destination = guideTarget,
                    action     = act,
                    value      = val,
                    title      = item.title,
                    text       = item.text,
                    spell_id   = item.spell_id,
                    faction_id = item.faction_id,
                    objective  = item.objective,
                    target     = npcRef,
                    player     = self.object or self,
                })
            end)
            if act == "disposition" and val ~= 0 then
                showNotice(string.format("%s disposition %s%d", npcName, val > 0 and "+" or "", val))
            elseif act == "ai_follow" then
                showNotice(npcName .. " is now following you.")
            elseif act == "ai_stop_follow" then
                showNotice(npcName .. " stopped following you.")
            elseif act == "ai_flee" then
                showNotice(npcName .. " is fleeing!")
            elseif act == "ai_combat" then
                showNotice(npcName .. " attacks!")
            elseif act == "crime" then
                showNotice(string.format("Crime reported (+%d bounty)!", val > 0 and val or 25))
            elseif act == "create_note" then
                showNotice("Received written note: " .. tostring(item.title or "Note"))
            elseif act == "teach_spell" then
                showNotice("Learned spell: " .. tostring(item.spell_name or item.spell_id or "Spell"))
            elseif act == "faction_join" then
                showNotice("Joined the " .. tostring(item.faction_name or item.faction_id or "faction") .. ".")
            elseif act == "faction_promote" then
                showNotice("Promoted in the " .. tostring(item.faction_name or item.faction_id or "faction") .. "!")
            elseif act == "organic_quest" then
                pcall(function() ambient.playSound("skillraise") end)
                showNotice("Your journal has been updated: " .. tostring(item.title or "Quest"))
            elseif act == "complete_quest" then
                pcall(function() ambient.playSound("skillraise") end)
                showNotice("Quest completed: " .. tostring(item.title or "Quest"))
            end
        end
    end
end

local function cancelActiveMicListen()
    if not micRecording then return end
    micRecording = false
    micReady = false
    reqCounter = reqCounter + 1
    local cId = "mic_cancel_" .. tostring(os.time()) .. "_" .. tostring(reqCounter)
    sentIPC.emit(string.format('{"command":"cancel_microphone_listen","request_id":"%s"}', sentIPC.escapeJSON(cId)), cId)
end

endConversation = function(quiet)
    -- Ends the conversation, never the player's toggles: the mic (V) and listening (L) change only by their
    -- own key. A running listen or scene stops here and the toggle starts the next one by itself.
    cancelActiveMicListen()
    unstageConversationActors()
    activeNPC             = nil
    SX.lastPlayerChatAt   = nil
    isListening           = false
    listenContinueTimer   = 0
    listenSceneRound      = 0
    listeningNPCs         = {}
    activeRadiantNPCs     = {}
    lastHeardActor        = nil
    pcall(SX.clearOffer)
    isThinking            = false
    pendingCallback       = nil
    currentReqId          = ""
    shownStreamSentences  = 0
    stopActiveVoiceAndSubtitles()
    destroyStatusIcon()
    pcall(function() lastInterfaceCloseTime = core.getRealTime() end)
end

-- Let go of a conversation partner who is no longer with the player (left the cell, walked off,
-- died) without switching the open microphone off. Any reply still in flight for them is dropped
-- so it can't be voiced later as a "ghost" line.
local function releaseConversationPartner()
    if not activeNPC then return end
    local gone = activeNPC
    if isThinking and streamTargetActor == gone then
        isThinking = false
        pendingCallback = nil
        currentReqId = ""
        thinkingStartTime = nil
    end
    unstageConversationActors()
    activeNPC = nil
    SX.lastPlayerChatAt = nil
    if lastHeardActor == gone then lastHeardActor = nil end
    -- A pending offer is bound to its NPC and survives a partner switch (SX.setOffer).
end

-- Strict automatic scene delivery: a qualified reference must not fall back to a different actor.
function SX.findAutoTalkActor(wireId)
    local wanted = tostring(wireId or ""):lower()
    if wanted == "" then return nil end
    local base, inst = wanted:match("^(.-)#(.+)$")
    local exact, exactCount, records, recordCount = nil, 0, nil, 0
    for _,actor in ipairs(nearby.actors or {}) do
        if isLivingActor(actor) and actor ~= self then
            local native = tostring(actor.id or ""):lower()
            local record = tostring(actor.recordId or ""):lower()
            if (inst and native==inst and record==base) or (not inst and native==wanted) then
                exact=actor;exactCount=exactCount+1
            elseif not inst and record==wanted then
                records=actor;recordCount=recordCount+1
            end
        end
    end
    if exactCount==1 then return exact end
    if exactCount>1 or inst then return nil end
    if recordCount==1 then return records end
    return nil
end

function SX.validateAutoTalkLine(line,index,state)
    if type(line)~="table" or type(line.text)~="string" or not line.text:match("%S")
        or type(line.speaker)~="string" or not line.speaker:match("%S") or index<1 or index>6 then return nil end
    local playerLine=(index==1 or index==4)
    if line.is_player~=nil and line.is_player~=playerLine then return nil end
    if (line.speaker_id=="player")~=playerLine then return nil end
    local actor=playerLine and self or SX.findAutoTalkActor(line.speaker_id)
    if not actor or (not playerLine and not SX.canHear(actor,1000)) then return nil end
    if index==3 and actor==state.refs[2] then return nil end
    if index==5 and actor~=state.refs[2] then return nil end
    if index==6 and actor~=state.refs[3] then return nil end
    if state.refs[index] and (state.refs[index]~=actor or state.texts[index]~=line.text) then return nil end
    state.refs[index]=actor;state.texts[index]=line.text
    return actor
end

function SX.queueAutoTalkLine(line,index,state)
    local actor=SX.validateAutoTalkLine(line,index,state)
    if not actor then state.failed=true;return false end
    local playerLine=index==1 or index==4
    if not playerLine then rememberActorCustomName(actor,line.speaker,line.speaker_id) end
    enqueueSubtitleLine(line.speaker,line.text,line.audio_duration,line.audio_file,actor,playerLine,true)
    state.queued=index
    return true
end

function SX.finishAutoTalk(decoded)
    local state=SX.autoTalkStream or {refs={},texts={},queued=0}
    SX.autoTalkStream=nil;SX.autoTalkReqId=nil
    local lines=decoded.auto_talk_lines
    if decoded.notice then showNotice(decoded.notice);updateStatusIcon(nil);return end
    if state.failed or type(lines)~="table" or #lines~=6 then
        showNotice("Auto Talk did not return six valid lines.");updateStatusIcon(nil);return
    end
    -- Validate the whole final cast before displaying any unshown lines.
    for idx,line in ipairs(lines) do
        if not SX.validateAutoTalkLine(line,idx,state) then
            showNotice("Auto Talk: a speaker moved away or became ambiguous.");updateStatusIcon(nil);return
        end
    end
    for idx=state.queued+1,#lines do
        if not SX.queueAutoTalkLine(lines[idx],idx,state) then
            showNotice("Auto Talk: a speaker moved away.");updateStatusIcon(nil);return
        end
    end
    local partner=state.refs[2]
    if partner and SX.canHear(partner,1000) then
        if activeNPC and activeNPC~=partner then releaseConversationPartner() end
        activeNPC=partner;SX.lastPlayerChatAt=core.getRealTime();SX.lastPlayerLine=nil
    end
    radiantTimer=0;barkTimer=0;updateStatusIcon(nil)
end

local function sendIPCRequest(payload, callback, reqId, speakerFallback, targetActor)
    currentReqId          = reqId
    pendingCallback       = callback
    thinkingStartTime     = os.time()
    shownStreamSentences  = 0
    streamSpeakerFallback = speakerFallback or "NPC"
    streamTargetActor     = targetActor
    sentIPC.emit(payload, reqId)
end

logActionEvent = function(evtText)
    if not evtText or evtText == "" then return end
    local worldId = sentSer.getGameWorldID()
    local pData   = sentSer.getPlayerDataFull()
    local nearbyData = sentSer.getNearbyEntities() or {}
    local curCell = (pData and pData.cell) or (self.cell and self.cell.name) or "Unknown Cell"
    local curWeather = (pData and pData.weather) or (sentSer.getWeather and sentSer.getWeather()) or "Unknown"
    local curTime = (pData and pData.game_time) or (sentSer.getGameTimeInfo and sentSer.getGameTimeInfo()) or "Unknown"
    local evtPayload = string.format(
        '{"command":"record_event","event":"%s","world_id":"%s","active_cell":"%s","weather":"%s","game_time":"%s","player_data":%s,"nearby_entities":%s}',
        sentIPC.escapeJSON(evtText), sentIPC.escapeJSON(worldId),
        sentIPC.escapeJSON(curCell), sentIPC.escapeJSON(curWeather), sentIPC.escapeJSON(curTime),
        sentIPC.toJSON(pData),
        sentIPC.toJSON(nearbyData)
    )
    reqCounter = reqCounter + 1
    local evtReqId = "evt_" .. tostring(os.time()) .. "_" .. tostring(reqCounter)
    sentIPC.emit(evtPayload, evtReqId)
end

-- A reply WITH items sets (or replaces) the pending offer; a reply without items leaves it
-- alone. The offer stays until Y / N or walking away (SX.setOffer / SX.tickOffer).
local function handleTradePrompts(decoded, offerNpc)
    if not decoded then return end
    SX.setOffer(decoded, offerNpc or streamTargetActor or activeNPC)
end

sendAIRequest = function(promptText, isSystemMsg, tradeReceipt)
    if not promptText or promptText == "" then return end
    isThinking = true
    local reqType = lastRequestType

    local ok, err = pcall(function()
        local targetNPC = nil
        if reqType ~= "describe" and reqType ~= "thoughts" and reqType ~= "player_speak" then
            targetNPC = activeNPC or (sentSer.performEyeRaycast and sentSer.performEyeRaycast()) or (sentSer.getRaycastNPC and sentSer.getRaycastNPC())
        end

        local targetData = targetNPC and sentSer.serializeNPC(targetNPC) or {}
        local worldId, parentId = sentSer.getGameWorldID()
        local pDataFull  = sentSer.getPlayerDataFull()
        local nearbyData = sentSer.getNearbyEntities() or {}
        local parentClause = (parentId and parentId ~= "") and string.format(',"parent_world_id":"%s"', sentIPC.escapeJSON(parentId)) or ""

        local npcName = (targetNPC and targetNPC.recordId) or "Narrator"
        local npcId   = (targetNPC and targetNPC.recordId) or "Narrator"
        local entType = "NPC"
        if reqType == "player_speak" or reqType == "thoughts" then
            npcName = (pDataFull and pDataFull.name) or "Traveler"
            npcId   = "player"
            entType = "Player"
        else
            pcall(function()
                if targetNPC and targetNPC.type and targetNPC.type.record then
                    local r = targetNPC.type.record(targetNPC)
                    if r and r.name then npcName = r.name end
                end
                if targetNPC and targetNPC.type == types.Creature then
                    entType = "Creature"
                end
            end)
        end

        reqCounter = reqCounter + 1
        local reqId = tostring(os.time()) .. "_" .. tostring(reqCounter)
        local modeClause = (reqType == "player_speak" or reqType == "thoughts") and ',"mode":"player_speak"' or ''
        if reqType == "player_speak" and promptText == "__AUTO_SPEAK__" then
            modeClause = modeClause .. ',"auto_talk_turns":6'
            SX.autoTalkReqId=reqId;SX.autoTalkStream={refs={},texts={},queued=0}
        end
        if reqType == "player_speak" and SX.autoSpeakPartner and isLivingActor(SX.autoSpeakPartner) then
            local partnerId=tostring(SX.autoSpeakPartner.id or SX.autoSpeakPartner.recordId or "")
            modeClause = modeClause .. string.format(',"partner_id":"%s"', sentIPC.escapeJSON(partnerId))
        end
        SX.autoSpeakPartner = nil
        -- DIALOGUE_CHAT_VOICE=false keeps "* Chat *" in the dialogue menu text-only.
        local chatMuted = dialogueChat.isActive() and gameplayCfg.dialogue_chat_voice == false
        local voiceClause = (voiceEnabled and not chatMuted) and ',"voice_enabled":true' or ',"voice_enabled":false'
        local instId = ""
        if targetNPC and isLivingActor(targetNPC) then
            instId = (targetData and targetData.instance_id) or tostring(targetNPC.id or "")
        end
        local instClause = (instId ~= "") and string.format(',"instance_id":"%s"', sentIPC.escapeJSON(instId)) or ""
        if targetNPC and isLivingActor(targetNPC) then
            instClause = instClause .. ',"can_guide_actor":true'
            if isActorInCombat(targetNPC) then instClause = instClause .. ',"in_combat":true' end
        end

        local curCell = (pDataFull and pDataFull.cell) or (self.cell and self.cell.name) or "Unknown Cell"
        local curWeather = (pDataFull and pDataFull.weather) or (sentSer.getWeather and sentSer.getWeather()) or "Unknown"
        local curTime = (pDataFull and pDataFull.game_time) or (sentSer.getGameTimeInfo and sentSer.getGameTimeInfo()) or "Unknown"

        local payload = string.format(
            '{"command":"dialogue","prompt":"%s","npc":"%s","npc_id":"%s"%s,"world_id":"%s"%s%s%s,"active_cell":"%s","weather":"%s","game_time":"%s","entity_type":"%s","intelligence":"50","system_prompt":"","request_id":"%s","player_data":%s,"target_data":%s,"nearby_entities":%s}',
            sentIPC.escapeJSON(promptText), sentIPC.escapeJSON(npcName), sentIPC.escapeJSON(npcId), instClause,
            sentIPC.escapeJSON(worldId), parentClause, modeClause, voiceClause,
            sentIPC.escapeJSON(curCell), sentIPC.escapeJSON(curWeather), sentIPC.escapeJSON(curTime),
            entType, reqId,
            sentIPC.toJSON(pDataFull), sentIPC.toJSON(targetData or {}), sentIPC.toJSON(nearbyData)
        )

        if tradeReceipt then
            payload = payload:sub(1, -2) .. ',"trade_receipt":' .. sentIPC.toJSON(tradeReceipt) .. '}'
        end

        local fallbackSpeaker = (reqType == "describe") and "Scene" or npcName
        sendIPCRequest(payload, function(raw, reqErr, decoded)
            isThinking = false
            if raw then
                decoded = decoded or sentIPC.decodeJSON(raw) or {}
                if decoded.status == "voice_loading" then
                    -- NPC voices are still loading: say so plainly instead of a silent NPC, and let go
                    -- of the NPC so K works again once they are ready.
                    showNotice(decoded.notice or "NPC voices are still loading. Please wait a moment, then try again.")
                    if targetNPC and activeNPC == targetNPC then
                        if micToggleActive then releaseConversationPartner() else endConversation(true) end
                    end
                    updateStatusIcon(nil)
                    return
                end
                if decoded.status == "muted" then
                    -- CREATURE_SPEECH says this creature can't talk: remember it and let go of it.
                    local mutedId = tostring(decoded.muted_actor_id or (targetNPC and targetNPC.recordId) or ""):lower()
                    if mutedId ~= "" then mutedActorIds[mutedId] = true end
                    showNotice(decoded.notice or "It can't talk.")
                    if targetNPC and activeNPC == targetNPC then
                        if micToggleActive then releaseConversationPartner() else endConversation(true) end
                    end
                    updateStatusIcon(nil)
                    return
                end
                if reqType=="player_speak" and promptText=="__AUTO_SPEAK__" then
                    SX.finishAutoTalk(decoded)
                    return
                end
                local reply = decoded.reply or sentIPC.extractReply(raw) or raw
                local pName = (pDataFull and pDataFull.name) or "Player"
                local dispName = decoded.display_name or fallbackSpeaker
                local playerAudio = decoded.player_audio_file
                local playerDur   = decoded.player_audio_duration
                local audioFile   = decoded.audio_file
                local audioDur    = decoded.audio_duration

                -- A generated player line (O) is shown even without audio; a typed or spoken
                -- line is already on screen and is never shown twice.
                if reqType == "player_speak" and decoded.player_text and decoded.player_text ~= ""
                   and decoded.player_text ~= promptText and not decoded.player_streamed then
                    enqueueSubtitleLine(pName, decoded.player_text, playerDur, playerAudio, self, true)
                end
                if reqType == "player_speak" and dispName == pName and (reply == promptText or decoded.player_streamed) then
                    reply = nil
                end

                local targetActor = targetNPC
                if not targetActor and dispName and dispName ~= pName and dispName ~= "Scene" then
                    targetActor = findNearbyActorByNameOrId(decoded.speaker_id) or findNearbyActorByNameOrId(dispName)
                    if reqType == "player_speak" and targetActor then
                        -- A bystander answered the player: they become the conversation partner.
                        if activeNPC and activeNPC ~= targetActor then releaseConversationPartner() end
                        activeNPC = targetActor
                        SX.lastPlayerChatAt = core.getRealTime()
                        SX.lastPlayerLine = nil
                        stageConversationForSpeaker(targetActor, 20.0)
                    end
                end

                if type(decoded.sentences) == "table" and #decoded.sentences > 0 then
                    for idx = shownStreamSentences + 1, #decoded.sentences do
                        local s = decoded.sentences[idx]
                        if s and s.text and s.text ~= "" then
                            local sSpk = s.speaker or dispName
                            local lineActor = targetActor
                            if s.invited_companion then
                                lineActor = findNearbyActorByNameOrId(s.speaker_id)
                                if lineActor and (isActorInCombat(lineActor) or (lineActor.position - self.position):length() > 650) then
                                    lineActor = nil
                                end
                            end
                            if lineActor or not s.invited_companion then
                                rememberActorCustomName(lineActor, sSpk, s.speaker_id or decoded.speaker_id)
                                enqueueSubtitleLine(sSpk, s.text, s.audio_duration, s.audio_file, lineActor, false)
                            end
                        end
                    end
                elseif reply and reply ~= "" then
                    local actorForLine = (dispName == pName) and self or targetActor
                    if dispName ~= pName and dispName ~= "Scene" then
                        rememberActorCustomName(targetActor, dispName, decoded.speaker_id)
                    end
                    enqueueSubtitleLine(dispName, reply, audioDur, audioFile, actorForLine, dispName == pName)
                end

                handleTradePrompts(decoded, targetActor)
                handleEngineActions(decoded, targetActor)
                radiantTimer = 0
                barkTimer = 0
            else
                if SX.autoTalkReqId==reqId then SX.autoTalkReqId=nil;SX.autoTalkStream=nil end
                showNotice(tostring(reqErr or "AI provider unavailable."))
            end
        end, reqId, fallbackSpeaker, targetNPC)
    end)

    if not ok then
        isThinking = false
        showNotice("Error initiating request: " .. tostring(err))
    end
end

startConversationWith = function(target)
    if not target or not isLivingActor(target) then return end
    if isMutedActor(target) then
        showNotice(tostring(sentSer.getNPCName(target) or "It") .. " can't talk.")
        return
    end
    cancelActiveMicListen()
    stopActiveVoiceAndSubtitles()
    activeRadiantNPCs     = {}
    isListening           = false
    listenSceneRound      = 0
    listeningNPCs         = {}
    activeNPC             = target
    micToggleActive       = true
    lastRequestType       = "chat"
    stageConversationForSpeaker(target, 20.0)
    updateStatusIcon(nil)
    sendAIRequest("Greet the player.", true)
end

-- Send something the player said (spoken into the mic or typed) to the right listener.
-- MIC_TARGET_MODE "open": keep talking to the current partner (or whoever is nearest).
-- MIC_TARGET_MODE "look": whoever is under the crosshair right now becomes the partner.
local function routePlayerLine(text, pName)
    -- Every line picks its listener again: a named NPC, the one under the crosshair, or the
    -- best-placed NPC in front of the player (SX.pickListener).
    local listener, how = SX.pickListener(text, activeNPC)
    local lower = text:lower()
    if activeNPC and (lower:match("^ask .+ what ") or lower:match("^invite .+ join") or lower:match("^let .+ join")) then
        listener, how = activeNPC, "invitation"
    end
    if listener ~= activeNPC then
        if activeNPC then releaseConversationPartner() end
        activeNPC = listener
        if listener then
            print(string.format("[SENTIENT] Open mic routed to %s (%s)", tostring(sentSer.getNPCName(listener)), tostring(how)))
        end
    end
    enqueueSubtitleLine(pName, text, nil, nil, self, true)
    if activeNPC then
        stageConversationForSpeaker(activeNPC, 20.0)
        lastRequestType = "chat"
        SX.lastPlayerLine = nil
    else
        lastRequestType = "player_speak"
        -- Nobody was placed to answer: K can make someone answer this line.
        SX.lastPlayerLine = { text = text, at = core.getRealTime(), unanswered = true }
    end
    sendAIRequest(text, false)
end

-- The mic stays on through errors (only V turns it off): say what went wrong once, then retry quietly.
function SX.micRetryLater(reason)
    if not SX.micFailing then
        showNotice("Microphone problem: " .. tostring(reason or "no answer") .. ". Trying again...")
    end
    SX.micFailing = true
    SX.micRetryAt = core.getRealTime() + 5
end

startHandsFreeMicListen = function()
    if isThinking or micRecording or (not micToggleActive) then return end
    if SX.micRetryAt and core.getRealTime() < SX.micRetryAt then return end
    local pData = sentSer.getPlayerData()
    local pName = pData.name or "Player"
    if activeNPC and not isActorWithPlayer(activeNPC, CONVERSATION_RANGE) then
        releaseConversationPartner()
    end
    if activeNPC then
        stageConversationForSpeaker(activeNPC, 20.0)
    end

    -- Legacy commands ("record_microphone_start" / "record_microphone_stop") remain supported in backend;
    -- hands-free toggle uses "listen_for_speech" which auto-sends on speech silence.
    reqCounter = reqCounter + 1
    local reqId = "mic_" .. tostring(os.time()) .. "_" .. tostring(reqCounter)
    local worldId = sentSer.getGameWorldID()
    local payload = string.format(
        '{"command":"listen_for_speech","world_id":"%s","player_name":"%s","timeout":12,"request_id":"%s"}',
        sentIPC.escapeJSON(worldId), sentIPC.escapeJSON(pName), sentIPC.escapeJSON(reqId)
    )
    micRecording = true
    micReady = false
    isThinking = true
    updateStatusIcon(nil)

    sendIPCRequest(payload, function(data, err, decoded)
        isThinking = false
        micRecording = false
        micReady = false
        updateStatusIcon(nil)
        if not micToggleActive then
            return
        end
        local status = decoded and decoded.status
        if status == "no_speech" then
            SX.micFailing = false  -- nothing said; the mic stays on and listens again
            local nowT = core.getRealTime()
            if (not SX.ambientOff) and (activeNPC == nil) and (not isListening)
               and (#subtitleQueue == 0) and (subtitleElement == nil)
               and (not isActorInCombat(self))
               and (nowT - (SX.lastAmbientWithMicAt or 0)) >= 12 then
                local curUI = nil
                pcall(function() if UI.getMode then curUI = UI.getMode() end end)
                if curUI == nil and SX.tryStartRadiant and SX.tryStartRadiant() then
                    SX.lastAmbientWithMicAt = nowT
                end
            end
            return
        end
        local transcript = (decoded and decoded.transcript) or (data and sentIPC.extractTranscript(data))
        if transcript and transcript ~= "" then
            SX.micFailing = false
            routePlayerLine(transcript, pName)
        elseif err or (decoded and decoded.error) then
            SX.micRetryLater((decoded and decoded.error) or err)
        end
    end, reqId, pName, self)
end

sendMicrophoneToggle = function()
    if micToggleActive then
        micToggleActive = false
        if micRecording then
            cancelActiveMicListen()
            isThinking = false
            pendingCallback = nil
            currentReqId = ""
            thinkingStartTime = nil
        end
        if activeNPC and (not isThinking) then
            releaseConversationPartner()
        end
        updateStatusIcon(nil)
        return
    end

    micToggleActive = true
    local joiningOverheard = (activeNPC == nil) and (isListening or (#listeningNPCs > 0) or (#activeRadiantNPCs > 0))
    if joiningOverheard then
        local lookTarget = sentSer.performEyeRaycast and sentSer.performEyeRaycast()
        local joinTarget = (lookTarget and isLivingActor(lookTarget) and lookTarget)
            or (isActorWithPlayer(lastHeardActor, 900) and lastHeardActor)
            or (isActorWithPlayer(listeningNPCs[1], CONVERSATION_RANGE) and listeningNPCs[1])
            or (isActorWithPlayer(activeRadiantNPCs[1], CONVERSATION_RANGE) and activeRadiantNPCs[1])
            or findNearestConversableNPC(650)
        unstageConversationActors()
        isListening = false  -- the overheard scene pauses; listening (L) stays on and resumes after
        listenContinueTimer = 0
        listenSceneRound = 0
        listeningNPCs = {}
        activeRadiantNPCs = {}
        isThinking = false
        pendingCallback = nil
        currentReqId = ""
        thinkingStartTime = nil
        stopActiveVoiceAndSubtitles()
        if joinTarget then
            activeNPC = joinTarget
            stageConversationForSpeaker(activeNPC, 20.0)
        end
        updateStatusIcon(nil)
        startHandsFreeMicListen()
        return
    end
    if activeNPC and not isActorWithPlayer(activeNPC, CONVERSATION_RANGE) then
        releaseConversationPartner()
    end
    if isThinking and type(currentReqId) == "string" and currentReqId:sub(1, 5) == "bark_" then
        isThinking = false
        pendingCallback = nil
        currentReqId = ""
        thinkingStartTime = nil
    end
    if isThinking or (#subtitleQueue > 0) or (subtitleElement ~= nil) then
        updateStatusIcon(nil)
        return
    end
    stopActiveVoiceAndSubtitles()
    updateStatusIcon(nil)
    startHandsFreeMicListen()
end

local function triggerDescribeScene()
    lastRequestType = "describe"
    showNotice("Observing scene...")
    sendAIRequest("Describe what you observe in the immediate vicinity.", true)
end

local function isSameCellActor(actor)
    return sharesPlayerSpace(actor)
end

local collectListenGroup

local function getActorInstanceKey(actor)
    if not actor then return "" end
    local ok, key = pcall(function() return tostring(actor.id or actor) end)
    if ok and key and key ~= "" then return key end
    return tostring(actor)
end

local function getBarkActorKey(actor)
    if not actor then return "" end
    return tostring(actor.id or actor.recordId or actor)
end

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
    if not cell or cell.isExterior then return doors end
    for _, ref in ipairs(nearby.doors or {}) do
        local ok, entry = pcall(function()
            if not ref.enabled or not ref.cell or ref.cell.id ~= cell.id
               or (ref.position-pPos):length() > radius+250
               or types.Door.isTeleport(ref) then return nil end
            local locked = types.Lockable and types.Lockable.isLocked(ref)
            if not locked and not types.Door.isClosed(ref) then return nil end
            local box = ref:getBoundingBox()
            local c,h = box.center,box.halfSize
            if h.x <= 0 or h.y <= 0 or h.z < 17 then return nil end
            return {x=c.x,y=c.y,c=1,s=0,minX=-h.x,maxX=h.x,
                    minY=-h.y,maxY=h.y,minZ=c.z-h.z,maxZ=c.z+h.z}
        end)
        if ok and entry then doors[#doors+1]=entry end
    end
    return doors
end

local function collectAllListenGroups(maxRadius)
    local limitDist = maxRadius or 1800
    local pairDist = SX.PAIR_RANGE
    local interior = self.cell and not self.cell.isExterior
    local closedDoors = SX.castClosedDoors(self.cell, self.position, limitDist)
    local candidates, byKey = {}, {}
    for _, actor in ipairs(nearby.actors or {}) do
        if isLivingActor(actor) and isSameCellActor(actor) and not isActorInCombat(actor) then
            local dist = (actor.position - self.position):length()
            local key = getActorInstanceKey(actor)
            if dist <= limitDist and not byKey[key] then
                if (not interior or math.abs(actor.position.z - self.position.z) <= 160)
                   and not SX.castDoorSeparates(self.position, actor.position, closedDoors) then
                    local entry = {actor=actor,key=key,dist=dist}
                    candidates[#candidates + 1] = entry
                    byKey[key] = entry
                end
            end
        end
    end
    table.sort(candidates, function(a,b)
        if a.dist ~= b.dist then return a.dist < b.dist end
        return a.key < b.key
    end)
    local ranked, seen = {}, {}
    local function offer(group, dist)
        if #group < 2 then return end
        local keys = {}
        for _, actor in ipairs(group) do keys[#keys+1] = getActorInstanceKey(actor) end
        table.sort(keys)
        local key = table.concat(keys, "|")
        if not seen[key] then
            seen[key] = true
            ranked[#ranked+1] = {group=group,dist=dist,key=key}
        end
    end
    local active, used = {}, {}
    for _, actor in ipairs(listeningNPCs or {}) do
        local entry = byKey[getActorInstanceKey(actor)]
        if entry and not used[entry.key] and #active < 5 then
            used[entry.key] = true
            active[#active+1] = entry.actor
        end
    end
    offer(active, 0)
    for i = 1, math.min(#candidates, 20) do
        local seed = candidates[i]
        local neighbors = {}
            for _, other in ipairs(candidates) do
                if other ~= seed then
                    local d = (other.actor.position - seed.actor.position):length()
                    if interior or d <= pairDist then
                        neighbors[#neighbors+1] = {actor=other.actor,dist=d,key=other.key}
                    end
                end
            end
            table.sort(neighbors,function(a,b)
                if a.dist ~= b.dist then return a.dist < b.dist end
                return a.key < b.key
            end)
            local group = {seed.actor}
            for _, neighbor in ipairs(neighbors) do
                if #group >= 5 then break end
                group[#group+1] = neighbor.actor
            end
        offer(group, seed.dist)
    end
    table.sort(ranked,function(a,b)
        if #a.group ~= #b.group then return #a.group > #b.group end
        if a.dist ~= b.dist then return a.dist < b.dist end
        return a.key < b.key
    end)
    local groups = {}
    for i=1, math.min(#ranked,4) do groups[i] = ranked[i].group end
    return groups
end

collectListenGroup = function(maxRadius, minCount)
    local best = {}
    for _, group in ipairs(collectAllListenGroups(maxRadius)) do
        if #group > #best then best = group end
    end
    if #best < (minCount or 1) then return {} end
    return best
end

local function computeParticipantPlayerPerception(actor)
    local dist = math.floor((actor.position - self.position):length())
    local hasLOS = actorHasLineOfSight(actor, self)
    local detected = false
    if hasLOS then
        local sneaking = false
        pcall(function() sneaking = (self.controls and self.controls.sneak == true) end)
        local sneakSkill = 15
        pcall(function()
            if types.NPC.stats and types.NPC.stats.skills and types.NPC.stats.skills.sneak then
                local st = types.NPC.stats.skills.sneak(self)
                sneakSkill = math.floor(st.modified or st.base or st.current or 15)
            end
        end)
        local facingDot = 0
        pcall(function()
            local npcFwd = actor.rotation:apply(util.vector3(0, 1, 0))
            local toPlayer = self.position - actor.position
            local plen = toPlayer:length()
            if plen > 1 then
                facingDot = (npcFwd.x * toPlayer.x + npcFwd.y * toPlayer.y) / plen
            end
        end)
        if not sneaking then
            detected = (dist <= 900 and (facingDot > 0.15 or dist <= 260))
        else
            detected = (dist <= 220 and facingDot > 0.45 and sneakSkill < 45)
        end
    end
    return dist, hasLOS, detected
end

local function serializeParticipantsJSON(actors)
    local parts = {}
    for i = 1, math.min(#actors, 5) do
        local actor = actors[i]
        local d = sentSer.serializeNPC(actor)
        if d then
            local distP, losP, detP = computeParticipantPlayerPerception(actor)
            local instId = d.instance_id or tostring(actor.id or "")
            table.insert(parts, string.format(
                '{"id":"%s","instance_id":"%s","name":"%s","type":"%s","creature_type":"%s","race":"%s","gender":"%s","class":"%s","level":%d,"distance_to_player":%d,"los_to_player":%s,"detected_player":%s}',
                sentIPC.escapeJSON(d.id), sentIPC.escapeJSON(instId), sentIPC.escapeJSON(d.name), sentIPC.escapeJSON(d.entity_type or "NPC"),
                sentIPC.escapeJSON(d.creature_type or ""),
                sentIPC.escapeJSON(d.race or "Creature"), d.gender or "creature",
                sentIPC.escapeJSON(d.class or "Normal"), d.level or 1,
                distP, losP and "true" or "false", detP and "true" or "false"
            ))
        end
    end
    return "[" .. table.concat(parts, ",") .. "]"
end

local function serializeListenGroupsJSON(groups)
    local encodedGroups = {}
    for _, g in ipairs(groups or {}) do
        if type(g) == "table" and #g >= 2 then
            table.insert(encodedGroups, serializeParticipantsJSON(g))
        end
    end
    return "[" .. table.concat(encodedGroups, ",") .. "]"
end

local function serializeParticipantIdsJSON(actors)
    local ids = {}
    for _, actor in ipairs(actors or {}) do
        local recId = actor and actor.recordId
        if (not recId or recId == "") and actor then
            local d = sentSer.serializeNPC(actor)
            recId = d and d.id
        end
        if recId and recId ~= "" then
            table.insert(ids, '"' .. sentIPC.escapeJSON(recId) .. '"')
        end
    end
    return "[" .. table.concat(ids, ",") .. "]"
end

local function resolveSpeakerIdsToGroup(speakerIds, candidateGroups)
    if type(speakerIds) ~= "table" or #speakerIds == 0 then return {} end
    local wanted = {}
    local hasAnyInst = false
    for _, sid in ipairs(speakerIds) do
        local raw = tostring(sid or ""):lower()
        if raw ~= "" then
            local baseId, instId = raw:match("^(.-)#(.*)$")
            local recKey = (baseId and baseId ~= "") and baseId or raw
            local instKey = (instId and instId ~= "") and instId or nil
            if instKey then hasAnyInst = true end
            table.insert(wanted, {
                raw = raw,
                rec = recKey,
                inst = instKey,
            })
        end
    end

    local function matchCandidateGroup(grp, strictInstance)
        if type(grp) ~= "table" or #grp ~= #wanted then return false end
        local usedIdx = {}

        -- Match "#instance_id" entries first so unconstrained entries cannot steal them
        for _, w in ipairs(wanted) do
            if w.inst then
                local foundIdx = nil
                for idx, act in ipairs(grp) do
                    if not usedIdx[idx] then
                        local aInst = tostring(act.id or ""):lower()
                        if aInst ~= "" and aInst == w.inst then
                            foundIdx = idx
                            break
                        elseif not strictInstance then
                            local aRec = tostring(act.recordId or ""):lower()
                            if aRec ~= "" and aRec == w.rec then
                                foundIdx = idx
                                break
                            end
                        end
                    end
                end
                if not foundIdx then return false end
                usedIdx[foundIdx] = true
            end
        end

        -- Match remaining entries (exact actor.id first, then recordId)
        for _, w in ipairs(wanted) do
            if not w.inst then
                local foundIdx = nil
                for idx, act in ipairs(grp) do
                    if not usedIdx[idx] then
                        local aInst = tostring(act.id or ""):lower()
                        if aInst ~= "" and aInst == w.raw then
                            foundIdx = idx
                            break
                        end
                    end
                end
                if not foundIdx then
                    for idx, act in ipairs(grp) do
                        if not usedIdx[idx] then
                            local aRec = tostring(act.recordId or ""):lower()
                            if aRec ~= "" and aRec == w.rec then
                                foundIdx = idx
                                break
                            end
                        end
                    end
                end
                if not foundIdx then return false end
                usedIdx[foundIdx] = true
            end
        end

        return true
    end

    local function filterValidGroup(grp)
        local validGrp = {}
        for _, act in ipairs(grp) do
            if isLivingActor(act) and isSameCellActor(act) then
                table.insert(validGrp, act)
            end
        end
        return validGrp
    end

    -- Pass 1: exact match against candidateGroups (exact actor.id when "#instance_id" is present)
    if #wanted >= 2 and type(candidateGroups) == "table" then
        for _, grp in ipairs(candidateGroups) do
            if matchCandidateGroup(grp, true) then
                local validGrp = filterValidGroup(grp)
                if #validGrp >= 2 then return validGrp end
            end
        end
    end

    -- Pass 2: direct actor resolution (supports recordId#instance_id, plain actor.id, recordId, display name)
    local resolved = {}
    local seen = {}
    for _, sid in ipairs(speakerIds) do
        local act = findNearbyActorByNameOrId(sid)
        if act and isSameCellActor(act) then
            local k = getActorInstanceKey(act)
            if not seen[k] then
                seen[k] = true
                table.insert(resolved, act)
            end
        end
    end
    if #resolved >= 2 then
        return resolved
    end

    -- A missing explicit instance is not interchangeable with another reference.
    return resolved
end

local function enqueueMultiSpeakerLines(decoded, raw, fallbackActorList, alreadyShown)
    local startIdx = (tonumber(alreadyShown) or 0) + 1
    if decoded and type(decoded.lines) == "table" and #decoded.lines > 0 then
        for i = startIdx, #decoded.lines do
            local line = decoded.lines[i]
            if line and line.text and line.text ~= "" then
                local spk = line.speaker or (fallbackActorList[1] and sentSer.getNPCName(fallbackActorList[1])) or "Resident"
                local explicit = type(line.speaker_id)=="string" and line.speaker_id~=""
                local actorRef = explicit and findNearbyActorByNameOrId(line.speaker_id) or nil
                if not explicit then actorRef=findNearbyActorByNameOrId(spk) end
                if actorRef and isSameCellActor(actorRef) then
                    rememberActorCustomName(actorRef, spk, line.speaker_id)
                    enqueueSubtitleLine(spk, line.text, line.audio_duration, line.audio_file, actorRef, false)
                else
                    print("[SENTIENT SPEAKER REJECT] Listen speaker missing or ambiguous: "..tostring(line.speaker_id or spk))
                end
            end
        end
        return
    end
    if startIdx > 1 then return end
    local reply = (decoded and decoded.reply) or (raw and sentIPC.extractReply(raw))
    if reply and reply ~= "" then
        local spk = (decoded and decoded.subtitle and decoded.subtitle.speaker)
            or (fallbackActorList[1] and sentSer.getNPCName(fallbackActorList[1]))
            or "Resident"
        enqueueSubtitleLine(spk, reply, decoded and decoded.audio_duration, decoded and decoded.audio_file, fallbackActorList[1], false)
    end
end

local function triggerListenNearby(isAutoContinue)
    if SX.ambientOff then return end  -- L switched listening off
    if (not isAutoContinue) and continuousListen then
        continuousListen = false  -- L switches listening off (endConversation leaves the toggles alone)
        endConversation(true)
        return
    end
    if isThinking and type(currentReqId) == "string" and currentReqId:sub(1, 5) == "bark_" then
        isThinking = false
        pendingCallback = nil
        currentReqId = ""
        thinkingStartTime = nil
    end
    if isThinking then return end

    -- Pressing [L] activates BOTH Listening and Ambient Barks mode (ear icon ON)
    if not isAutoContinue then
        continuousListen = true
        listenContinueTimer = 0
        barkTimer = 0
        updateStatusIcon(nil)
    end

    if isListening then
        local valid = {}
        for _, a in ipairs(listeningNPCs) do
            if isLivingActor(a) and isSameCellActor(a) and (a.position - self.position):length() <= 1200 then
                table.insert(valid, a)
            end
        end
        if #valid < 2 then
            unstageConversationActors()
            isListening = false
            listeningNPCs = {}
            listenSceneRound = 0
            updateStatusIcon(nil)
        else
            listeningNPCs = valid
        end
    end

    local prevIdsJson = serializeParticipantIdsJSON(listeningNPCs)
    local isContinueFlag = isListening and (#listeningNPCs >= 2)
    local allGroups = nil
    if not isContinueFlag then
        local group = collectListenGroup(SX.HEAR_RANGE, 2, not isAutoContinue)
        if #group < 2 then
            allGroups = collectAllListenGroups(SX.HEAR_RANGE)
            if allGroups[1] and #allGroups[1] >= 2 then
                group = allGroups[1]
            end
        end
        if #group >= 2 then
            listeningNPCs = group
            listenSceneRound = 1
        else
            -- No 2+ NPC conversation group right now: trigger an ambient bark instead while keeping [L] mode active
            if tryTriggerAmbientBark and ((not isAutoContinue) or barkTimer >= 6.0) then
                if tryTriggerAmbientBark(not isAutoContinue) then
                    barkTimer = 0
                end
            end
            updateStatusIcon(nil)
            return
        end
    else
        listenSceneRound = (listenSceneRound or 1) + 1
    end
    if not allGroups then
        allGroups = collectAllListenGroups(SX.HEAR_RANGE)
    end

    lastRequestType = "listen_to_conversation"
    local worldId = sentSer.getGameWorldID()
    local pDataFull = sentSer.getPlayerDataFull()
    local curCell = (pDataFull and pDataFull.cell) or (self.cell and self.cell.name) or "Unknown Cell"
    local curWeather = (pDataFull and pDataFull.weather) or (sentSer.getWeather and sentSer.getWeather()) or "Unknown"
    local curTime = (pDataFull and pDataFull.game_time) or (sentSer.getGameTimeInfo and sentSer.getGameTimeInfo()) or "Unknown"
    local nearbyData = sentSer.getNearbyEntities() or {}
    reqCounter = reqCounter + 1
    local reqId = tostring(os.time()) .. "_" .. tostring(reqCounter)
    local candidateGroupsJson = serializeListenGroupsJSON(allGroups)
    local lisPayload = string.format(
        '{"command":"listen_to_conversation","world_id":"%s","active_cell":"%s","weather":"%s","game_time":"%s","is_continue":"%s","scene_round":%d,"participants":%s,"candidate_groups":%s,"previous_participants":%s,"player_data":%s,"nearby_entities":%s,"request_id":"%s"}',
        sentIPC.escapeJSON(worldId), sentIPC.escapeJSON(curCell), sentIPC.escapeJSON(curWeather), sentIPC.escapeJSON(curTime),
        isContinueFlag and "true" or "false",
        math.floor(tonumber(listenSceneRound) or 1),
        serializeParticipantsJSON(listeningNPCs),
        candidateGroupsJson,
        prevIdsJson,
        sentIPC.toJSON(pDataFull), sentIPC.toJSON(nearbyData), reqId
    )
    print(string.format(
        "[SENTIENT_LISTEN_DM] Dispatching listen req=%s continue=%s round=%d active=%d groups=%d",
        tostring(reqId), tostring(isContinueFlag), math.floor(tonumber(listenSceneRound) or 1), #listeningNPCs, #allGroups
    ))
    isListening = true
    continuousListen = true
    listenContinueTimer = 0
    isThinking  = true
    stageConversationForSpeaker(listeningNPCs[1], 20.0)
    updateStatusIcon(nil)
    sendIPCRequest(lisPayload, function(raw, err, decoded)
        isThinking = false
        if raw then
            decoded = decoded or sentIPC.decodeJSON(raw)
            if decoded and (decoded.error or decoded.status == "error") then
                -- the daemon could not write this conversation: say so and let the people go back to their day
                local why = tostring(decoded.error or decoded.reason or "the conversation failed")
                print("[SENTIENT_LISTEN_DM] Listen failed: " .. why)
                unstageConversationActors()
                isListening = false
                listeningNPCs = {}
                listenSceneRound = 0
                showNotice("Sentient: " .. why)
                updateStatusIcon(nil)
                return
            end
            if decoded and decoded.bark == true then
                local prevFirst = listeningNPCs[1]
                unstageConversationActors()
                isListening = false
                listeningNPCs = {}
                listenSceneRound = 0
                local explicit = type(decoded.speaker_id)=="string" and decoded.speaker_id~=""
                local barkActor = explicit and findNearbyActorByNameOrId(decoded.speaker_id) or nil
                if not explicit then
                    barkActor=findNearbyActorByNameOrId(decoded.speaker)
                    if not decoded.speaker then barkActor=prevFirst end
                end
                local barkReply = decoded.reply or sentIPC.extractReply(raw)
                if decoded.self_interlude then
                    local actor = findNearbyActorByNameOrId(decoded.speaker_id)
                    if SX.enqueueBarkInterlude(decoded, decoded.speaker or decoded.display_name or "Resident", actor) then
                        npcBarkCooldowns[getBarkActorKey(actor)] = core.getRealTime()
                        radiantTimer, barkTimer = 0, 0
                    end
                elseif barkReply and barkReply ~= "" and barkActor then
                    local barkSpk = decoded.speaker or decoded.display_name or (barkActor and sentSer.getNPCName(barkActor)) or "Resident"
                    rememberActorCustomName(barkActor, barkSpk, decoded.speaker_id)
                    print(string.format("[SENTIENT_LISTEN_DM] DM chose ambient bark from '%s': %s", tostring(barkSpk), tostring(barkReply)))
                    enqueueSubtitleLine(barkSpk, barkReply, decoded.audio_duration, decoded.audio_file, barkActor, false, true)
                    if barkActor then
                        npcBarkCooldowns[getBarkActorKey(barkActor)] = core.getRealTime()
                    end
                    radiantTimer = 0
                    barkTimer = 0
                end
                updateStatusIcon(nil)
                return
            end

            if decoded and type(decoded.active_speaker_ids) == "table" and #decoded.active_speaker_ids >= 2 then
                local resolvedActors = resolveSpeakerIdsToGroup(decoded.active_speaker_ids, allGroups)
                if decoded.scene_action == "switch_group" and #resolvedActors >= 2 then
                    print(string.format(
                        "[SENTIENT_LISTEN_DM] DM switched scene group (%d actors, round=%s)",
                        #resolvedActors, tostring(decoded.scene_round or 1)
                    ))
                    unstageConversationActors()
                    listeningNPCs = resolvedActors
                    isListening = true
                    listenSceneRound = tonumber(decoded.scene_round) or 1
                    lastHeardActor = listeningNPCs[1]
                    stageConversationForSpeaker(listeningNPCs[1], 20.0)
                elseif decoded.scene_round then
                    listenSceneRound = tonumber(decoded.scene_round) or listenSceneRound
                end
            elseif decoded and decoded.scene_round then
                listenSceneRound = tonumber(decoded.scene_round) or listenSceneRound
            end

            enqueueMultiSpeakerLines(decoded, raw, listeningNPCs, shownStreamSentences)
            radiantTimer = 0
            barkTimer = 0
        else
            isListening = false
            listeningNPCs = {}
            listenSceneRound = 0
            showNotice(tostring(err or "Listen failed."))
        end
        updateStatusIcon(nil)
    end, reqId, listeningNPCs[1] and sentSer.getNPCName(listeningNPCs[1]) or "Resident", listeningNPCs[1])
end

local function tryStartRadiantConversation()
    if SX.ambientOff then return false end  -- L switched listening off
    if (SX.completedRadiantScenes or 0) >= 2 then
        SX.completedRadiantScenes = 0
        if tryTriggerAmbientBark and tryTriggerAmbientBark(true, true) then return true end
    end
    local group = collectListenGroup(SX.HEAR_RANGE, 2, false)
    local allGroups = collectAllListenGroups(SX.HEAR_RANGE)
    if #group < 2 and allGroups[1] and #allGroups[1] >= 2 then
        group = allGroups[1]
    end
    if #group < 2 then return false end
    local worldId = sentSer.getGameWorldID()
    local pDataFull = sentSer.getPlayerDataFull()
    local nearbyData = sentSer.getNearbyEntities() or {}
    local curCell = (pDataFull and pDataFull.cell) or (self.cell and self.cell.name) or "Unknown Cell"
    local curWeather = (pDataFull and pDataFull.weather) or (sentSer.getWeather and sentSer.getWeather()) or "Unknown"
    local curTime = (pDataFull and pDataFull.game_time) or (sentSer.getGameTimeInfo and sentSer.getGameTimeInfo()) or "Unknown"
    reqCounter = reqCounter + 1
    local reqId = "rad_" .. tostring(os.time()) .. "_" .. tostring(reqCounter)
    local candidateGroupsJson = serializeListenGroupsJSON(allGroups)
    local payload = string.format(
        '{"command":"radiant_conversation","world_id":"%s","active_cell":"%s","weather":"%s","game_time":"%s","participants":%s,"candidate_groups":%s,"player_data":%s,"nearby_entities":%s,"request_id":"%s"}',
        sentIPC.escapeJSON(worldId), sentIPC.escapeJSON(curCell), sentIPC.escapeJSON(curWeather), sentIPC.escapeJSON(curTime),
        serializeParticipantsJSON(group), candidateGroupsJson, sentIPC.toJSON(pDataFull), sentIPC.toJSON(nearbyData), reqId
    )
    activeRadiantNPCs = {}
    isThinking = true
    barkTimer = 0
    sendIPCRequest(payload, function(raw, _err, decoded)
        isThinking = false
        barkTimer = 0
        if raw then
            decoded = decoded or sentIPC.decodeJSON(raw)
            if decoded and decoded.status == "skipped" then
                unstageConversationActors()
                activeRadiantNPCs = {}
                if decoded.reason == "player_busy" or decoded.reason == "already_running" then
                    nextRadiantInterval = 6
                    radiantTimer = 0
                    SX.lastAmbientWithMicAt = 0
                end
                return
            end
            if activeNPC == nil then
                local activeGroup = group
                if decoded and type(decoded.active_speaker_ids) == "table" and #decoded.active_speaker_ids >= 2 then
                    local resolvedActors = resolveSpeakerIdsToGroup(decoded.active_speaker_ids, allGroups)
                    if #resolvedActors >= 2 then
                        activeGroup = resolvedActors
                    end
                end
                if decoded and decoded.status == "ok" and type(decoded.lines) == "table" and #decoded.lines >= 2 then
                    activeRadiantNPCs = activeGroup
                    stageConversationForSpeaker(activeGroup[1], 20.0)
                    SX.completedRadiantScenes = (SX.completedRadiantScenes or 0) + 1
                end
                enqueueMultiSpeakerLines(decoded, raw, activeGroup, shownStreamSentences)
                radiantTimer = 0
                barkTimer = 0
            end
        else
            unstageConversationActors()
            activeRadiantNPCs = {}
        end
    end, reqId, sentSer.getNPCName(group[1]), group[1])
    return true
end
SX.tryStartRadiant = tryStartRadiantConversation

local function pickAmbientBarkCandidate(ignoreCooldown)
    if not nearby.actors then return nil end
    local now = core.getRealTime()
    local passByCandidates = {}
    local selfCandidates = {}

    for _, actor in ipairs(nearby.actors) do
        if isLivingActor(actor)
           and isSameCellActor(actor) then
            local d = (actor.position - self.position):length()
            if d <= 650 then
                local actorKey = getBarkActorKey(actor)
                if ignoreCooldown or (now - (npcBarkCooldowns[actorKey] or -999)) >= 120 then
                    local distP, losP, detP = computeParticipantPlayerPerception(actor)
                    local entry = {
                        actor = actor,
                        dist  = distP,
                        los   = losP,
                        det   = detP,
                    }
                    if losP and detP and distP <= 450 then
                        table.insert(passByCandidates, entry)
                    elseif losP or distP <= 300 then
                        table.insert(selfCandidates, entry)
                    end
                end
            end
        end
    end

    if #passByCandidates > 0 then
        table.sort(passByCandidates, function(a, b) return a.dist < b.dist end)
        local pool = { passByCandidates[1] }
        local minDist = passByCandidates[1].dist
        for i = 2, math.min(#passByCandidates, 3) do
            if (passByCandidates[i].dist - minDist) <= 90 then
                table.insert(pool, passByCandidates[i])
            end
        end
        local chosen = pool[math.random(#pool)]
        local barkMode = (math.random(100) <= 65) and "pass_by" or "self"
        return chosen.actor, barkMode, chosen.dist, chosen.los, chosen.det
    end

    if #selfCandidates > 0 then
        local chosen = selfCandidates[math.random(#selfCandidates)]
        return chosen.actor, "self", chosen.dist, chosen.los, chosen.det
    end

    return nil
end

function SX.enqueueBarkInterlude(packet, speaker, actor)
    local replies = packet.bark_lines
    if not actor or type(replies) ~= "table" or #replies ~= 3 then
        print("[Sentient bark ERROR] " .. tostring(speaker) .. ": missing speaker or expected three replies.")
        return false
    end
    local audioCount = 0
    for i = 1, 3 do
        local line = replies[i]
        if type(line) ~= "table" or type(line.text) ~= "string" or not line.text:find("%S") then
            print("[Sentient bark ERROR] " .. tostring(speaker) .. ": invalid reply " .. tostring(i) .. "/3.")
            return false
        end
        if line.audio_file ~= nil or line.audio_duration ~= nil then
            if type(line.audio_file) ~= "string" or line.audio_file == "" or
                not tonumber(line.audio_duration) or tonumber(line.audio_duration) <= 0 then
                print("[Sentient bark ERROR] " .. tostring(speaker) .. ": invalid audio for reply " .. tostring(i) .. "/3.")
                return false
            end
            audioCount = audioCount + 1
        end
    end
    if audioCount ~= 0 and audioCount ~= 3 then
        print("[Sentient bark ERROR] " .. tostring(speaker) .. ": incomplete three-reply audio.")
        return false
    end
    for i = 1, 3 do
        local line = replies[i]
        enqueueSubtitleLine(speaker, line.text, line.audio_duration, line.audio_file, actor, false, true)
    end
    return true
end

tryTriggerAmbientBark = function(forceImmediate, selfInterlude)
    if SX.ambientOff then return false end  -- L switched listening off
    local actor, barkMode, distP, losP, detP = pickAmbientBarkCandidate(false)
    if (not actor) and forceImmediate then
        actor, barkMode, distP, losP, detP = pickAmbientBarkCandidate(true)
    end
    if not actor then return false end

    local targetData = sentSer.serializeNPC(actor) or {}
    local pDataFull = sentSer.getPlayerDataFull()
    local nearbyData = sentSer.getNearbyEntities() or {}
    local worldId = sentSer.getGameWorldID()
    local curCell = (pDataFull and pDataFull.cell) or (self.cell and self.cell.name) or "Unknown Cell"
    local curWeather = (pDataFull and pDataFull.weather) or (sentSer.getWeather and sentSer.getWeather()) or "Unknown"
    local curTime = (pDataFull and pDataFull.game_time) or (sentSer.getGameTimeInfo and sentSer.getGameTimeInfo()) or "Unknown"
    local npcName = (targetData and targetData.name) or sentSer.getNPCName(actor) or actor.recordId or "Resident"
    local npcId = (targetData and targetData.id) or actor.recordId or npcName:lower()
    local instId = (targetData and targetData.instance_id) or tostring(actor.id or "")

    local entityType = (actor.type == types.Creature) and "Creature" or "NPC"
    reqCounter = reqCounter + 1
    local reqId = "bark_" .. tostring(os.time()) .. "_" .. tostring(reqCounter)
    selfInterlude = selfInterlude or barkMode == "self"
    local forceClause = (forceImmediate and ',"force_immediate":true' or '') .. (selfInterlude and ',"self_interlude":true' or '')
    if selfInterlude then barkMode = "self" end
    local payload = string.format(
        '{"command":"ambient_bark","world_id":"%s","active_cell":"%s","weather":"%s","game_time":"%s","npc":"%s","npc_id":"%s","instance_id":"%s","entity_type":"%s","bark_mode":"%s","distance_to_player":%d,"los_to_player":%s,"detected_player":%s,"voice_enabled":%s%s,"target_data":%s,"player_data":%s,"nearby_entities":%s,"request_id":"%s"}',
        sentIPC.escapeJSON(worldId),
        sentIPC.escapeJSON(curCell),
        sentIPC.escapeJSON(curWeather),
        sentIPC.escapeJSON(curTime),
        sentIPC.escapeJSON(npcName),
        sentIPC.escapeJSON(npcId),
        sentIPC.escapeJSON(instId),
        sentIPC.escapeJSON(entityType),
        sentIPC.escapeJSON(barkMode),
        math.floor(tonumber(distP) or 0),
        losP and "true" or "false",
        detP and "true" or "false",
        voiceEnabled and "true" or "false",
        forceClause,
        sentIPC.toJSON(targetData),
        sentIPC.toJSON(pDataFull),
        sentIPC.toJSON(nearbyData),
        sentIPC.escapeJSON(reqId)
    )

    local actorKey = getBarkActorKey(actor)
    isThinking = true
    print(string.format(
        "[SENTIENT_BARK] Triggering %s bark for '%s' (%s) dist=%d los=%s det=%s req=%s",
        tostring(barkMode), tostring(npcName), tostring(npcId),
        math.floor(tonumber(distP) or 0), tostring(losP), tostring(detP), tostring(reqId)
    ))
    sendIPCRequest(payload, function(raw, _err, decoded)
        isThinking = false
        if not raw then return end
        decoded = decoded or sentIPC.decodeJSON(raw)
        if not decoded or decoded.status == "skipped" or activeNPC ~= nil then
            return
        end
        if (not isLivingActor(actor)) or (not isSameCellActor(actor)) then
            return
        end
        local reply = decoded.reply or sentIPC.extractReply(raw)
        if decoded.status == "error" then
            print("[Sentient bark ERROR] " .. tostring(npcName) .. ": " .. tostring(decoded.reason))
            return
        end
        if selfInterlude then
            local spk = decoded.speaker or decoded.display_name or npcName
            if not SX.enqueueBarkInterlude(decoded, spk, actor) then return end
            npcBarkCooldowns[actorKey] = core.getRealTime()
            radiantTimer = math.max(0, nextRadiantInterval - 5)
        elseif reply and reply ~= "" then
            npcBarkCooldowns[actorKey] = core.getRealTime()
            local spk = decoded.speaker or decoded.display_name or npcName
            rememberActorCustomName(actor, spk, decoded.speaker_id)
            print(string.format("[SENTIENT_BARK] Enqueuing non-staged bark from '%s': %s", tostring(spk), tostring(reply)))
            enqueueSubtitleLine(spk, reply, decoded.audio_duration, decoded.audio_file, actor, false, true)
            radiantTimer = math.max(0, nextRadiantInterval - 5)
        end
    end, reqId, npcName, actor)
    return true
end

-- ─── Action, Environment & Vanilla Dialogue Trackers (Preserved) ─────────────
local trackerTimer             = 0
local lastCellName             = nil
local lastEquippedMap          = {}
local lastInvMap               = {}
local lastLivingActors         = {}
local lastMagicka              = nil
local lastActorMagicka         = {}
local lastUIMode               = nil
local lastLootSource           = nil
local isLootSourceCorpse       = false
local lastContainerTime        = 0
local lastContainerName        = nil
local lastBarterTime           = 0
local lastBarterMerchant       = nil
local lastDialogueTime         = 0
local containerLoggedForSession = false
local barterLoggedForSession    = false
local dialogueLoggedForSession  = false
local lastJournalCount         = nil
local lastTopicEntriesCount    = nil
local lastActiveSpells         = {}
local lastActorActiveSpells    = {}
local lastKnownPassives        = {}
local ambientDiscoveryTimer    = 0
local _dlgInfoDumpDone         = false

local pendingDialogueNPC     = nil
local pendingDialogueTime    = 0
local lastDialogueText       = nil
local lastDialogueActor      = nil
local recentDialogueTexts    = {}

local function isDuplicateDialogue(text)
    if not text or text == "" then return true end
    local now = core.getRealTime()
    for t, timestamp in pairs(recentDialogueTexts) do
        if now - timestamp > 15 then
            recentDialogueTexts[t] = nil
        end
    end
    if recentDialogueTexts[text] then
        return true
    end
    recentDialogueTexts[text] = now
    return false
end

local function getDialogueRecord(dType, recordId)
    if not core.dialogue or not dType or not core.dialogue[dType] or not core.dialogue[dType].records then
        return nil
    end
    local recs = core.dialogue[dType].records
    if recs[recordId] then return recs[recordId] end
    if type(recordId) == "string" then
        local lower = recordId:lower()
        if recs[lower] then return recs[lower] end
        for k, v in pairs(recs) do
            if tostring(k):lower() == lower then
                return v
            end
        end
    end
    return nil
end

local function detectChoiceCondition(info)
    if not info then return nil end
    local condList = info.conditions or info.filters or info.selects
    if not condList then return nil end
    local choiceNum = nil
    for _, c in pairs(condList) do
        pcall(function()
            local isChoiceCond = false
            local candidates = {
                c.type, c["function"], c.fn, c.func, c.functionName,
                c.functionId, c.conditionType, c.selectVar, c.mSelectVar,
                c.variable, c.name, c.argument, c.id, c.functionType,
            }
            for _, f in ipairs(candidates) do
                if f ~= nil then
                    local s = tostring(f):lower()
                    if s:find("choice") or s == "46" or s == "46.0" then
                        isChoiceCond = true
                        break
                    end
                end
            end
            if isChoiceCond then
                local val = c.value or c.val or c.comparisonValue
                            or c.compareValue or c.argument or c.mI or c.mF
                if val ~= nil then
                    choiceNum = tonumber(val)
                end
            end
        end)
        if choiceNum then break end
    end
    return choiceNum
end

local function lookupChoiceText(choiceIndex)
    if not choiceIndex then return nil end
    local label = nil
    pcall(function()
        local choiceDialogue = core.dialogue and (
            core.dialogue["choice"] or core.dialogue["Choice"]
        )
        if not choiceDialogue then return end
        local recs = choiceDialogue.records
        if not recs then return end
        for _, rec in pairs(recs) do
            if rec.infos then
                for _, info in pairs(rec.infos) do
                    local cn = detectChoiceCondition(info)
                    if cn and tonumber(cn) == tonumber(choiceIndex) then
                        local t = info.text or rec.id or ""
                        t = t:match("^%s*(.-)%s*$")
                        if #t > 0 and #t < 80 then
                            label = t
                            return
                        end
                    end
                end
            end
            if label then break end
        end
    end)
    return label
end

local function handleDialogueResponse(e)
    if not e then return end
    local pData = sentSer.getPlayerData()
    local pName = pData.name or "Player"
    local curCell = (self.cell and self.cell.name) or "Unknown Cell"
    local actor = e.actor or activeNPC
    local actorName = (actor and sentSer.getNPCName(actor)) or (activeNPC and sentSer.getNPCName(activeNPC)) or "an NPC"
    if not actorName or actorName == "" or actorName == "Unknown" then
        actorName = (actor and sentSer.getObjectName(actor)) or (actor and actor.recordId) or "an NPC"
    end

    local text = e.text
    local topicName = nil
    local choiceNum = nil

    pcall(function()
        local rec = getDialogueRecord(e.type, e.recordId)
        if rec then
            topicName = rec.id or rec.name
            if rec.infos then
                for _, info in pairs(rec.infos) do
                    if info.id == e.infoId or tostring(info.id) == tostring(e.infoId) then
                        if not text or text == "" then
                            text = info.text
                        end
                        if not _dlgInfoDumpDone and e.type == "topic" then
                            _dlgInfoDumpDone = true
                            local function sf(v)
                                local ok, s = pcall(tostring, v)
                                return ok and s or "<err>"
                            end
                            local function probe(obj, fname)
                                local ok, val = pcall(function() return obj[fname] end)
                                if ok then
                                    print("[SMW_DLG_DEBUG]   info." .. fname .. " = " .. sf(val) .. " (type=" .. type(val) .. ")")
                                    return val
                                else
                                    print("[SMW_DLG_DEBUG]   info." .. fname .. " = <access threw>")
                                    return nil
                                end
                            end
                            print("[SMW_DLG_DEBUG] info probe for infoId=" .. sf(e.infoId))
                            for _, fn in ipairs({"id","text","type","actor","race","class","cell",
                                                  "faction","rank","gender","npcRank","pcRank",
                                                  "conditions","filters","selects","filterConditions",
                                                  "infoConditions","selectStructs","selectors",
                                                  "questName","questFinished","questRestart",
                                                  "disposition","pcFaction","soundPath","resultScript"}) do
                                local val = probe(info, fn)
                                if val ~= nil and type(val) ~= "string" and type(val) ~= "number" and type(val) ~= "boolean" then
                                    pcall(function()
                                        for ci, cv in pairs(val) do
                                            print("[SMW_DLG_DEBUG]     [" .. sf(ci) .. "] = " .. sf(cv) .. " (type=" .. type(cv) .. ")")
                                            if type(cv) == "userdata" or type(cv) == "table" then
                                                pcall(function()
                                                    for ff, fv in pairs(cv) do
                                                        print("[SMW_DLG_DEBUG]       ." .. sf(ff) .. "=" .. sf(fv))
                                                    end
                                                end)
                                            end
                                            break
                                        end
                                    end)
                                end
                            end
                        end
                        choiceNum = detectChoiceCondition(info)
                        break
                    end
                end
            end
        end
    end)

    if not text or text == "" then
        if e.type == "topic" and e.recordId then
            topicName = tostring(e.recordId)
        end
        return
    end

    text = text:gsub("[\r\n]+", " "):match("^%s*(.-)%s*$")
    if #text == 0 or isDuplicateDialogue(text) then
        return
    end

    local choiceMade = nil
    if choiceNum then
        local optText = lookupChoiceText(choiceNum)
        if optText then
            choiceMade = "'" .. optText .. "'"
        else
            choiceMade = "option " .. tostring(choiceNum)
        end
    end

    local actionText = nil
    local promptText = nil
    -- lineKind marks NPC-initiated lines. Their dialogue-type label ("Voice", "Greeting")
    -- is never sent as the prompt: the daemon stored it as player speech, and NPCs then
    -- built a whole mystery around "the Voice" (fixed 2026-11-30).
    local lineKind = nil

    if e.type == "voice" then
        -- Automatic idle/hello barks are not conversation; MWSE never recorded them either.
        return
    end

    if pendingDialogueNPC then
        local n = pendingDialogueNPC
        actionText = pName .. " entered dialogue with " .. n .. " in " .. curCell .. ", who said: \"" .. text .. "\""
        promptText = ""
        lineKind = "greeting"
        pendingDialogueNPC = nil
    elseif choiceMade then
        actionText = pName .. " said " .. choiceMade .. " to " .. actorName .. " in " .. curCell .. ", who replied: \"" .. text .. "\""
        promptText = choiceMade
    elseif e.type == "topic" then
        local tDesc = topicName or tostring(e.recordId or "a topic")
        actionText = pName .. " asked " .. actorName .. " about '" .. tDesc .. "' in " .. curCell .. ", who replied: \"" .. text .. "\""
        promptText = tDesc
    elseif e.type == "persuasion" then
        local pType = tostring(e.recordId or "persuasion"):gsub("_", " ")
        actionText = pName .. " used " .. pType .. " on " .. actorName .. " in " .. curCell .. ", who responded: \"" .. text .. "\""
        promptText = pType
    elseif e.type == "greeting" then
        actionText = actorName .. " greeted " .. pName .. " in " .. curCell .. ": \"" .. text .. "\""
        promptText = ""
        lineKind = "greeting"
    else
        actionText = actorName .. " said to " .. pName .. " in " .. curCell .. ": \"" .. text .. "\""
        promptText = ""
        lineKind = "npc_line"
    end

    lastDialogueText = text
    lastDialogueActor = actorName
    lastDialogueTime = core.getRealTime()

    if actionText then
        logActionEvent(actionText)
        local worldId = sentSer.getGameWorldID()
        local npcId = (actor and actor.recordId) or actorName:lower()
        local dlgPayload = string.format(
            '{"command":"record_dialogue","world_id":"%s","npc":"%s","npc_id":"%s","prompt":"%s","kind":"%s","reply":"%s"}',
            sentIPC.escapeJSON(worldId), sentIPC.escapeJSON(actorName),
            sentIPC.escapeJSON(npcId), sentIPC.escapeJSON(promptText or ""),
            sentIPC.escapeJSON(lineKind or "topic"),
            sentIPC.escapeJSON(text)
        )
        reqCounter = reqCounter + 1
        local dlgReqId = "dlg_" .. tostring(os.time()) .. "_" .. tostring(reqCounter)
        sentIPC.emit(dlgPayload, dlgReqId)
    end
end

local function formatSpellInfo(spell)
    if not spell then return nil, "Self", "" end
    local name = spell.name or spell.id or "Spell"
    local rangeStr = nil
    local effDescriptions = {}
    pcall(function()
        if spell.effects then
            for _, eff in ipairs(spell.effects) do
                local r = eff.range
                if not rangeStr and r ~= nil then
                    if r == 0 then rangeStr = "Self"
                    elseif r == 1 then rangeStr = "Touch"
                    elseif r == 2 then rangeStr = "Target" end
                end
                local effName = (eff.effect and eff.effect.name) or eff.id or "Magic"
                local mag = ""
                local minM = eff.magnitudeMin or 0
                local maxM = eff.magnitudeMax or 0
                if minM > 0 or maxM > 0 then
                    if minM == maxM then
                        mag = " " .. tostring(minM) .. " pts"
                    else
                        mag = " " .. tostring(minM) .. "-" .. tostring(maxM) .. " pts"
                    end
                end
                local dur = (eff.duration and eff.duration > 0) and (" for " .. tostring(eff.duration) .. "s") or ""
                local area = (eff.area and eff.area > 0) and (" in " .. tostring(eff.area) .. "ft") or ""
                table.insert(effDescriptions, effName .. mag .. dur .. area)
            end
        end
    end)
    rangeStr = rangeStr or "Self"
    local cost = spell.cost or 0
    if cost > 0 then
        table.insert(effDescriptions, "cost " .. tostring(cost) .. " magicka")
    end
    local details = #effDescriptions > 0 and (" (" .. table.concat(effDescriptions, ", ") .. ")") or ""
    return name, rangeStr, details
end

local function isSpellPower(spell)
    if not spell then return false end
    local isPower = false
    pcall(function()
        if core.magic and core.magic.SPELL_TYPE and spell.type == core.magic.SPELL_TYPE.Power then
            isPower = true
        end
    end)
    if not isPower and (spell.type == 5 or spell.type == "Power" or spell.type == "power") then
        isPower = true
    end
    return isPower
end

local function isSpellAbility(spell)
    if not spell then return false end
    local isAbil = false
    pcall(function()
        if core.magic and core.magic.SPELL_TYPE and spell.type == core.magic.SPELL_TYPE.Ability then
            isAbil = true
        end
    end)
    if not isAbil and (spell.type == 1 or spell.type == "Ability" or spell.type == "ability") then
        isAbil = true
    end
    return isAbil
end

local function getSpellRecord(spellOrId)
    if not spellOrId then return nil end
    if type(spellOrId) == "table" and (spellOrId.effects or spellOrId.type) then
        return spellOrId
    end
    local rec = nil
    pcall(function()
        if types.Spell and types.Spell.record then
            rec = types.Spell.record(spellOrId)
        end
    end)
    if not rec then
        pcall(function()
            if core.magic and core.magic.spells and core.magic.spells.records then
                rec = core.magic.spells.records[spellOrId]
            end
        end)
    end
    return rec
end

local function formatContainerName(obj)
    if not obj then return "a container" end
    local name = nil
    pcall(function()
        if obj.type == types.Container and types.Container.record then
            local r = types.Container.record(obj)
            if r and r.name and r.name ~= "" then name = r.name end
        elseif (obj.type == types.NPC or obj.type == types.Creature) and obj.type.record then
            local r = obj.type.record(obj)
            if r and r.name and r.name ~= "" then name = r.name .. "'s corpse" end
        end
    end)
    if not name or name == "" then
        local rawId = (obj.recordId or ""):lower()
        if rawId:find("barrel") then name = "barrel"
        elseif rawId:find("chest") then name = "chest"
        elseif rawId:find("crate") then name = "crate"
        elseif rawId:find("sack") then name = "sack"
        elseif rawId:find("urn") then name = "urn"
        elseif rawId:find("basket") then name = "basket"
        elseif rawId:find("treestump") or rawId:find("stump") then name = "hollow tree stump"
        elseif rawId:find("corpse") or rawId:find("dead") then name = "corpse"
        elseif obj.type == types.NPC or obj.type == types.Creature then
            local nName = sentSer.getNPCName(obj)
            if nName and nName ~= "" and nName ~= "Unknown" and nName ~= "Narrator" then
                name = nName .. "'s corpse"
            else
                name = "corpse"
            end
        elseif rawId ~= "" then
            name = rawId:gsub("^contain_", ""):gsub("^chargen_", ""):gsub("^flora_", ""):gsub("_", " ")
        else
            name = "container"
        end
    end
    local lower = name:lower()
    if lower:find("^a ") or lower:find("^an ") or lower:find("^the ") or lower:find("'s") then
        return name
    end
    local firstLetter = lower:sub(1, 1)
    if firstLetter == "a" or firstLetter == "e" or firstLetter == "i" or firstLetter == "o" or firstLetter == "u" then
        return "an " .. name
    end
    return "a " .. name
end

local function findActiveContainerOrCorpse()
    local rayObj = sentSer.getRaycastObject and sentSer.getRaycastObject()
    if rayObj and rayObj.position and (rayObj.position - self.position):length() <= 350 then
        if rayObj.type == types.Container then
            return rayObj
        elseif (rayObj.type == types.NPC or rayObj.type == types.Creature) then
            local isDead = false
            pcall(function()
                if types.Actor.stats and types.Actor.stats.dynamic and types.Actor.stats.dynamic.health then
                    if types.Actor.stats.dynamic.health(rayObj).current <= 0 then isDead = true end
                end
            end)
            if isDead then return rayObj end
        end
    end
    local bestObj, bestDist = nil, 350
    if nearby.actors then
        for _, act in ipairs(nearby.actors) do
            if act ~= self then
                local isDead = false
                pcall(function()
                    if types.Actor.stats and types.Actor.stats.dynamic and types.Actor.stats.dynamic.health then
                        if types.Actor.stats.dynamic.health(act).current <= 0 then isDead = true end
                    end
                end)
                if isDead then
                    local d = (act.position - self.position):length()
                    if d < bestDist then bestDist = d; bestObj = act end
                end
            end
        end
    end
    if not bestObj and nearby.containers then
        for _, cont in ipairs(nearby.containers) do
            local d = (cont.position - self.position):length()
            if d < bestDist then bestDist = d; bestObj = cont end
        end
    end
    return bestObj
end

local function findActiveMerchant()
    if activeNPC then return activeNPC end
    local ray = sentSer.performEyeRaycast and sentSer.performEyeRaycast()
    if ray and (ray.type == types.NPC or ray.type == types.Creature) then return ray end
    local best, bestDist = nil, 450
    if nearby.actors then
        for _, act in ipairs(nearby.actors) do
            if isLivingActor(act) then
                local d = (act.position - self.position):length()
                if d < bestDist then bestDist = d; best = act end
            end
        end
    end
    return best
end

local function handleUiModeChanged(data)
    local newMode = data and data.newMode
    local oldMode = data and data.oldMode
    local targetObj = data and data.arg

    local pData = sentSer.getPlayerData()
    local pName = pData.name or "Player"
    local curCell = (self.cell and self.cell.name) or "Unknown Cell"
    local now = core.getRealTime()

    if newMode == "Container" then
        if not targetObj then targetObj = findActiveContainerOrCorpse() end
        local cName = formatContainerName(targetObj)
        lastLootSource = cName
        lastContainerName = cName
        lastContainerTime = now
        containerLoggedForSession = true
        local isCorpse = (targetObj and (targetObj.type == types.NPC or targetObj.type == types.Creature))
            or (cName:lower():find("corpse") ~= nil)
            or (cName:lower():find("dead") ~= nil)
        isLootSourceCorpse = isCorpse
        local verb = isCorpse and "searched " or "opened/searched "
        logActionEvent(pName .. " " .. verb .. cName .. " in " .. curCell .. ".")
    elseif newMode == "Barter" then
        if not targetObj then targetObj = findActiveMerchant() end
        local mName = targetObj and (sentSer.getNPCName(targetObj) or sentSer.getObjectName(targetObj)) or (activeNPC and sentSer.getNPCName(activeNPC)) or "a merchant"
        lastBarterMerchant = mName
        lastBarterTime = now
        barterLoggedForSession = true
        logActionEvent(pName .. " opened barter/trade window with " .. mName .. " in " .. curCell .. ".")
    elseif newMode == "Dialogue" then
        local nName = targetObj and (sentSer.getNPCName(targetObj) or sentSer.getObjectName(targetObj)) or (activeNPC and sentSer.getNPCName(activeNPC)) or "an NPC"
        if oldMode ~= "Dialogue" then
            -- Vanilla dialogue owns the scene: stop ambient AI lines and their voices.
            stopActiveVoiceAndSubtitles()
        end
        dialogueLoggedForSession = true
        pendingDialogueNPC = nName
        pendingDialogueTime = now
    end

    if oldMode == "Container" then
        lastContainerTime = now
        containerLoggedForSession = false
    elseif oldMode == "Barter" then
        lastBarterTime = now
        barterLoggedForSession = false
    elseif oldMode == "Dialogue" then
        lastDialogueTime = now
        dialogueLoggedForSession = false
        pendingDialogueNPC = nil
    end
end

local function checkActionEvents(dt)
    trackerTimer = trackerTimer + (dt or 0.05)
    if trackerTimer < 0.1 then return end
    local elapsed = trackerTimer
    trackerTimer = 0

    local pData = sentSer.getPlayerData()
    local pName = pData.name or "Player"
    local now = core.getRealTime()

    local curUIMode = nil
    pcall(function()
        if UI.getMode then curUIMode = UI.getMode() end
    end)

    if curUIMode == "Container" then
        lastContainerTime = now
        if not lastLootSource or lastLootSource == "a container" then
            local found = findActiveContainerOrCorpse()
            if found then
                lastLootSource = formatContainerName(found)
                lastContainerName = lastLootSource
                isLootSourceCorpse = (found.type == types.NPC or found.type == types.Creature)
                    or (lastLootSource:lower():find("corpse") ~= nil)
                    or (lastLootSource:lower():find("dead") ~= nil)
            end
        end
    elseif curUIMode == "Barter" then
        lastBarterTime = now
        if not lastBarterMerchant then
            local fMerchant = findActiveMerchant()
            lastBarterMerchant = fMerchant and (sentSer.getNPCName(fMerchant) or sentSer.getObjectName(fMerchant)) or (activeNPC and sentSer.getNPCName(activeNPC)) or "a merchant"
        end
    end

    -- 1. Cell / Location Transition Tracking
    local currentCell = "Unknown Cell"
    pcall(function()
        if self.cell then
            currentCell = self.cell.name
            if not currentCell or currentCell == "" then
                currentCell = string.format("Cell (%d, %d)", self.cell.gridX or 0, self.cell.gridY or 0)
            end
        end
    end)
    if lastCellName == nil then
        lastCellName = currentCell
    elseif lastCellName ~= currentCell then
        logActionEvent(pName .. " traveled from " .. lastCellName .. " to " .. currentCell .. ".")
        lastCellName = currentCell
        ambientDiscoveryTimer = 12.0
        local keepListenToggle = continuousListen and (activeNPC == nil)
        if activeNPC or isListening or (#activeRadiantNPCs > 0) then endConversation(true) end
        listenSceneRound = 0
        if keepListenToggle then
            continuousListen = true
            listenContinueTimer = 0
            updateStatusIcon(nil)
        end
        radiantTimer = 0
        nextRadiantInterval = 7 + math.random(0, 4)
        barkTimer = 0
        nextBarkInterval = 14 + math.random(0, 6)
    end

    -- 2. Equipped Gear Tracking
    local curEq = sentSer.getPlayerEquipment()
    local curEqMap = {}
    for _, item in ipairs(curEq) do
        if item.id then curEqMap[item.id] = item.name or item.id end
    end
    if next(lastEquippedMap) ~= nil then
        local equippedList, unequippedList = {}, {}
        for id, name in pairs(curEqMap) do
            if not lastEquippedMap[id] then table.insert(equippedList, name) end
        end
        for id, name in pairs(lastEquippedMap) do
            if not curEqMap[id] then table.insert(unequippedList, name) end
        end
        if #equippedList > 0 and #unequippedList > 0 then
            logActionEvent(pName .. " equipped " .. table.concat(equippedList, ", ") .. " (replacing " .. table.concat(unequippedList, ", ") .. ").")
        elseif #equippedList > 0 then
            logActionEvent(pName .. " equipped " .. table.concat(equippedList, ", ") .. ".")
        elseif #unequippedList > 0 then
            logActionEvent(pName .. " unequipped " .. table.concat(unequippedList, ", ") .. ".")
        end
    end
    lastEquippedMap = curEqMap

    -- 3. Batched Inventory Item Tracking
    local curInv = sentSer.getAllInventoryItems()
    local curInvMap = {}
    for _, item in ipairs(curInv) do
        local itemId = (item.id or ""):lower()
        if itemId ~= "" then
            if not curInvMap[itemId] then
                curInvMap[itemId] = { name = item.name or item.id, count = item.count or 1 }
            else
                curInvMap[itemId].count = curInvMap[itemId].count + (item.count or 1)
            end
        end
    end
    if next(lastInvMap) ~= nil then
        local isContainerActive = (curUIMode == "Container") or (lastContainerTime and (now - lastContainerTime <= 2.5))
        local isBarterActive    = (curUIMode == "Barter") or (lastBarterTime and (now - lastBarterTime <= 2.5))
        local isDialogueActive  = (curUIMode == "Dialogue") or (activeNPC ~= nil)
                                   or (lastDialogueTime and (now - lastDialogueTime <= 2.5))
                                   or (lastInterfaceCloseTime > 0 and (now - lastInterfaceCloseTime <= 3.0))
        local acquiredList, droppedList = {}, {}
        local goldGained, goldLost = 0, 0

        for id, data in pairs(curInvMap) do
            local oldCnt = (lastInvMap[id] and lastInvMap[id].count) or 0
            if data.count > oldCnt then
                local diff = data.count - oldCnt
                if id == "gold_001" or id:find("^gold_") then
                    goldGained = goldGained + diff
                else
                    table.insert(acquiredList, data.name .. (diff > 1 and (" (x" .. tostring(diff) .. ")") or ""))
                end
            end
        end
        for id, oldData in pairs(lastInvMap) do
            local newCnt = (curInvMap[id] and curInvMap[id].count) or 0
            if oldData.count and oldData.count > newCnt then
                local diff = oldData.count - newCnt
                if id == "gold_001" or id:find("^gold_") then
                    goldLost = goldLost + diff
                else
                    table.insert(droppedList, oldData.name .. (diff > 1 and (" (x" .. tostring(diff) .. ")") or ""))
                end
            end
        end

        if isBarterActive then
            local merchantName = lastBarterMerchant or (activeNPC and sentSer.getNPCName(activeNPC)) or "the merchant"
            local goodsAcquired, goodsSold = {}, {}
            for _, it in ipairs(acquiredList) do
                if not it:find("Gold$") then table.insert(goodsAcquired, it) end
            end
            for _, it in ipairs(droppedList) do
                if not it:find("Gold$") then table.insert(goodsSold, it) end
            end

            if #goodsAcquired > 0 and #goodsSold > 0 then
                local costPart = ""
                if goldLost > 0 then costPart = " paying " .. tostring(goldLost) .. " Gold" end
                if goldGained > 0 then costPart = " receiving " .. tostring(goldGained) .. " Gold" end
                logActionEvent(pName .. " traded with " .. merchantName .. ": bought " .. table.concat(goodsAcquired, ", ") .. " and sold " .. table.concat(goodsSold, ", ") .. costPart .. " in " .. currentCell .. ".")
            elseif #goodsAcquired > 0 then
                local priceClause = (goldLost > 0) and (" for " .. tostring(goldLost) .. " Gold") or ""
                logActionEvent(pName .. " bought " .. table.concat(goodsAcquired, ", ") .. " from " .. merchantName .. priceClause .. " in " .. currentCell .. ".")
            elseif #goodsSold > 0 then
                local priceClause = (goldGained > 0) and (" for " .. tostring(goldGained) .. " Gold") or ""
                logActionEvent(pName .. " sold " .. table.concat(goodsSold, ", ") .. " to " .. merchantName .. priceClause .. " in " .. currentCell .. ".")
            elseif goldGained > 0 then
                logActionEvent(pName .. " received " .. tostring(goldGained) .. " Gold from " .. merchantName .. " in " .. currentCell .. ".")
            elseif goldLost > 0 then
                logActionEvent(pName .. " paid " .. tostring(goldLost) .. " Gold to " .. merchantName .. " in " .. currentCell .. ".")
            end
            lastBarterTime = 0
        elseif isContainerActive then
            local contName = lastLootSource or lastContainerName or "a container"
            local isCorpse = isLootSourceCorpse
                or (contName:lower():find("corpse") ~= nil)
                or (contName:lower():find("dead") ~= nil)
                or (contName:lower():find("body") ~= nil)
                or (contName:lower():find("skeleton") ~= nil)
            local containerAcquired, containerStored = {}, {}
            for _, it in ipairs(acquiredList) do table.insert(containerAcquired, it) end
            if goldGained > 0 then table.insert(containerAcquired, tostring(goldGained) .. " Gold") end
            for _, it in ipairs(droppedList) do table.insert(containerStored, it) end
            if goldLost > 0 then table.insert(containerStored, tostring(goldLost) .. " Gold") end

            if #containerAcquired > 0 then
                logActionEvent(pName .. " looted " .. table.concat(containerAcquired, ", ") .. " from " .. contName .. " in " .. currentCell .. ".")
            end
            if #containerStored > 0 then
                local v = isCorpse and "placed " or "stored "
                local p = isCorpse and " on " or " inside "
                logActionEvent(pName .. " " .. v .. table.concat(containerStored, ", ") .. p .. contName .. " in " .. currentCell .. ".")
            end
            if curUIMode ~= "Container" then lastContainerTime = 0 end
        elseif not isDialogueActive then
            local groundAcquired, groundDropped = {}, {}
            for _, it in ipairs(acquiredList) do table.insert(groundAcquired, it) end
            if goldGained > 0 then table.insert(groundAcquired, tostring(goldGained) .. " Gold") end
            for _, it in ipairs(droppedList) do table.insert(groundDropped, it) end
            if goldLost > 0 then table.insert(groundDropped, tostring(goldLost) .. " Gold") end
            if #groundAcquired > 0 then
                logActionEvent(pName .. " picked up " .. table.concat(groundAcquired, ", ") .. " from the ground in " .. currentCell .. ".")
            end
            if #groundDropped > 0 then
                logActionEvent(pName .. " dropped " .. table.concat(groundDropped, ", ") .. " on the ground in " .. currentCell .. ".")
            end
        end
    end
    lastInvMap = curInvMap

    -- 4. Magic, Powers & Ability Tracking
    pcall(function()
        if types.Actor.activeSpells then
            local act = types.Actor.activeSpells(self)
            if act then
                local curAct = {}
                for id, params in pairs(act) do
                    local spellId = (params and params.id) or id
                    curAct[spellId] = true
                    if next(lastActiveSpells) ~= nil and not lastActiveSpells[spellId] then
                        local spRec = getSpellRecord(spellId)
                        if spRec then
                            local sName, sRange, sDetails = formatSpellInfo(spRec)
                            if isSpellPower(spRec) then
                                logActionEvent(pName .. " invoked power " .. sName .. " [" .. sRange .. "]" .. sDetails .. " in " .. currentCell .. ".")
                            elseif spRec.type == 2 or spRec.type == 3 or spRec.type == "Disease" or spRec.type == "Blight" then
                                logActionEvent(pName .. " contracted " .. sName .. sDetails .. " in " .. currentCell .. ".")
                            elseif spRec.type == 4 or spRec.type == "Curse" then
                                logActionEvent(pName .. " was afflicted by curse " .. sName .. sDetails .. " in " .. currentCell .. ".")
                            end
                        end
                    end
                end
                lastActiveSpells = curAct
            end
        end
    end)

    pcall(function()
        if types.Actor.spells then
            local mySpells = types.Actor.spells(self)
            if mySpells then
                local curPassives = {}
                for _, sp in pairs(mySpells) do
                    if sp and isSpellAbility(sp) then
                        local sId = sp.id or sp.name
                        curPassives[sId] = true
                        if next(lastKnownPassives) ~= nil and not lastKnownPassives[sId] then
                            local sName, _, sDetails = formatSpellInfo(sp)
                            logActionEvent(pName .. " gained passive/racial ability " .. sName .. sDetails .. " in " .. currentCell .. ".")
                        end
                    end
                end
                lastKnownPassives = curPassives
            end
        end
    end)

    local curMagicka = nil
    pcall(function()
        if types.Actor.stats and types.Actor.stats.dynamic and types.Actor.stats.dynamic.magicka then
            curMagicka = math.floor(types.Actor.stats.dynamic.magicka(self).current or 0)
        end
    end)
    if curMagicka and lastMagicka and (lastMagicka - curMagicka >= 1) then
        local spell = nil
        pcall(function()
            if types.Actor.getSelectedSpell then spell = types.Actor.getSelectedSpell(self) end
        end)
        if spell then
            local sName, sRange, sDetails = formatSpellInfo(spell)
            if isSpellPower(spell) then
                logActionEvent(pName .. " invoked power " .. sName .. " [" .. sRange .. "]" .. sDetails .. " in " .. currentCell .. ".")
            else
                logActionEvent(pName .. " cast " .. sName .. " [" .. sRange .. "]" .. sDetails .. " in " .. currentCell .. ".")
            end
        else
            local enchItem = nil
            pcall(function()
                if types.Actor.getSelectedEnchantedItem then enchItem = types.Actor.getSelectedEnchantedItem(self) end
            end)
            if enchItem then
                local eName = (enchItem.type and enchItem.type.record and enchItem.type.record(enchItem).name) or enchItem.recordId or "an enchanted item"
                logActionEvent(pName .. " cast magic from " .. tostring(eName) .. " in " .. currentCell .. ".")
            else
                logActionEvent(pName .. " cast a spell in " .. currentCell .. " (cost " .. tostring(lastMagicka - curMagicka) .. " magicka).")
            end
        end
    end
    lastMagicka = curMagicka

    if nearby.actors then
        for _, actor in ipairs(nearby.actors) do
            if not isPlayerActor(actor) then
                local aKey = tostring(actor)
                local aMag = nil
                local isAlive = false
                pcall(function()
                    local hp = types.Actor.stats.dynamic.health(actor).current or 0
                    if hp > 0 then
                        isAlive = true
                        aMag = math.floor(types.Actor.stats.dynamic.magicka(actor).current or 0)
                    end
                end)

                pcall(function()
                    if isAlive and types.Actor.activeSpells then
                        local act = types.Actor.activeSpells(actor)
                        if act then
                            local curAct = {}
                            for id, params in pairs(act) do
                                local spellId = (params and params.id) or id
                                curAct[spellId] = true
                                local oldAct = lastActorActiveSpells[aKey]
                                if oldAct and not oldAct[spellId] then
                                    local spRec = getSpellRecord(spellId)
                                    if spRec and isSpellPower(spRec) then
                                        local aName = sentSer.getNPCName(actor) or "An NPC"
                                        local sName, sRange, sDetails = formatSpellInfo(spRec)
                                        logActionEvent(aName .. " invoked power " .. sName .. " [" .. sRange .. "]" .. sDetails .. " in " .. currentCell .. ".")
                                    end
                                end
                            end
                            lastActorActiveSpells[aKey] = curAct
                        end
                    end
                end)

                if isAlive and aMag then
                    local oldAMag = lastActorMagicka[aKey]
                    if oldAMag and (oldAMag - aMag >= 1) then
                        local aName = sentSer.getNPCName(actor)
                        if not aName or aName == "" or aName == "Unknown" then
                            aName = sentSer.getObjectName(actor) or actor.recordId or "An NPC"
                        end
                        local aSpell = nil
                        pcall(function()
                            if types.Actor.getSelectedSpell then aSpell = types.Actor.getSelectedSpell(actor) end
                        end)
                        if aSpell then
                            local sName, sRange, sDetails = formatSpellInfo(aSpell)
                            if isSpellPower(aSpell) then
                                logActionEvent(aName .. " invoked power " .. sName .. " [" .. sRange .. "]" .. sDetails .. " in " .. currentCell .. ".")
                            else
                                logActionEvent(aName .. " cast " .. sName .. " [" .. sRange .. "]" .. sDetails .. " in " .. currentCell .. ".")
                            end
                        else
                            logActionEvent(aName .. " cast a spell in " .. currentCell .. " (cost " .. tostring(oldAMag - aMag) .. " magicka).")
                        end
                    end
                    lastActorMagicka[aKey] = aMag
                end
            end
        end
    end

    -- 5. Native Dialogue & UI Stance Tracking
    if pendingDialogueNPC and (now - pendingDialogueTime > 1.5) then
        logActionEvent(pName .. " entered dialogue with " .. pendingDialogueNPC .. " in " .. currentCell .. ".")
        pendingDialogueNPC = nil
    end

    if lastUIMode ~= curUIMode then
        if curUIMode == "Barter" and not barterLoggedForSession then
            local merchantName = activeNPC and sentSer.getNPCName(activeNPC) or lastBarterMerchant or "a merchant"
            logActionEvent(pName .. " opened barter/trade window with " .. merchantName .. " in " .. currentCell .. ".")
            barterLoggedForSession = true
        elseif curUIMode == "Container" and not containerLoggedForSession then
            local sourceName = lastLootSource or lastContainerName or "a container"
            local isCorpse = isLootSourceCorpse or (sourceName:lower():find("corpse") ~= nil) or (sourceName:lower():find("dead") ~= nil)
            local verb = isCorpse and "searched " or "opened/searched "
            logActionEvent(pName .. " " .. verb .. sourceName .. " in " .. currentCell .. ".")
            containerLoggedForSession = true
        end
        if curUIMode ~= "Container" then containerLoggedForSession = false end
        if curUIMode ~= "Barter" then barterLoggedForSession = false end
        if curUIMode ~= "Dialogue" then
            dialogueLoggedForSession = false
            pendingDialogueNPC = nil
        end
        lastUIMode = curUIMode
    end

    -- 6. Actor Kills & Death Tracking
    local curLiving = {}
    pcall(function()
        if nearby.actors then
            for _, actor in ipairs(nearby.actors) do
                if not isPlayerActor(actor) then
                    local recName = sentSer.getNPCName(actor)
                    if not recName or recName == "" or recName == "Unknown" then
                        recName = sentSer.getObjectName(actor) or actor.recordId or "A creature"
                    end
                    if recName and recName ~= "" then
                        local actKey = tostring(actor)
                        local ok, hp = pcall(function() return types.Actor.stats.dynamic.health(actor).current end)
                        if ok and hp then
                            if hp > 0 then
                                curLiving[actKey] = true
                            elseif lastLivingActors[actKey] == true then
                                local isPlrKill = false
                                local pDist = (actor.position - self.position):length()
                                local pHasWeapon = isActorInCombat(self)
                                local pRayHit = false
                                pcall(function() pRayHit = (sentSer.getRaycastObject and sentSer.getRaycastObject() == actor) end)

                                if pHasWeapon and (pDist <= 450 or pRayHit) then
                                    isPlrKill = true
                                end

                                local killer = nil
                                if not isPlrKill and nearby.actors then
                                    local bestKillerDist = 400
                                    for _, other in ipairs(nearby.actors) do
                                        if other ~= actor and not isPlayerActor(other) and isLivingActor(other) then
                                            local oDist = (other.position - actor.position):length()
                                            local inFight = isActorInCombat(other)
                                            if inFight and oDist < bestKillerDist then
                                                bestKillerDist = oDist; killer = other
                                            elseif not killer and oDist <= 220 then
                                                bestKillerDist = oDist; killer = other
                                            end
                                        end
                                    end
                                end

                                if isPlrKill then
                                    logActionEvent(recName .. " was killed by " .. pName .. " in " .. currentCell .. ".")
                                elseif killer then
                                    local kName = sentSer.getNPCName(killer)
                                    if not kName or kName == "" or kName == "Unknown" then
                                        kName = sentSer.getObjectName(killer) or killer.recordId or "a creature"
                                    end
                                    logActionEvent(recName .. " was killed by " .. kName .. " in " .. currentCell .. ".")
                                else
                                    local inWater = false
                                    pcall(function() inWater = types.Actor.isSwimming and types.Actor.isSwimming(actor) end)
                                    if inWater then
                                        logActionEvent(recName .. " drowned in " .. currentCell .. ".")
                                    else
                                        logActionEvent(recName .. " died from environmental damage in " .. currentCell .. ".")
                                    end
                                end
                                curLiving[actKey] = false
                            end
                        end
                    end
                end
            end
        end
    end)
    lastLivingActors = curLiving

    -- 7. Vanilla Dialogue & Journal Quest Tracking
    pcall(function()
        if types.Player.journal then
            local pj = types.Player.journal(self)
            if pj then
                local curJournalCount = #pj.journalTextEntries
                if lastJournalCount == nil then
                    lastJournalCount = curJournalCount
                elseif curJournalCount > lastJournalCount then
                    for idx = lastJournalCount + 1, curJournalCount do
                        local entry = pj.journalTextEntries[idx]
                        if entry and entry.text then
                            logActionEvent("Quest Journal Updated: " .. entry.text)
                        end
                    end
                    lastJournalCount = curJournalCount
                end

                if pj.topics then
                    if lastTopicEntriesCount == nil then
                        lastTopicEntriesCount = {}
                        for tName, top in pairs(pj.topics) do
                            lastTopicEntriesCount[tName] = #top.entries
                        end
                    else
                        for tName, top in pairs(pj.topics) do
                            local curCnt = #top.entries
                            local oldCnt = lastTopicEntriesCount[tName] or 0
                            if curCnt > oldCnt then
                                for eIdx = oldCnt + 1, curCnt do
                                    local e = top.entries[eIdx]
                                    if e and e.text and not isDuplicateDialogue(e.text) then
                                        local actorName = e.actor or "an NPC"
                                        local worldId = sentSer.getGameWorldID()
                                        local dlgPayload = string.format(
                                            '{"command":"record_dialogue","world_id":"%s","npc":"%s","npc_id":"%s","prompt":"%s","reply":"%s"}',
                                            sentIPC.escapeJSON(worldId), sentIPC.escapeJSON(actorName),
                                            sentIPC.escapeJSON(actorName:lower()), sentIPC.escapeJSON(top.name or tName),
                                            sentIPC.escapeJSON(e.text)
                                        )
                                        reqCounter = reqCounter + 1
                                        local dlgReqId = "dlg_" .. tostring(os.time()) .. "_" .. tostring(reqCounter)
                                        sentIPC.emit(dlgPayload, dlgReqId)
                                        logActionEvent(pName .. " spoke with " .. actorName .. " about " .. (top.name or tName) .. ", who replied: \"" .. e.text .. "\"")
                                    end
                                end
                                lastTopicEntriesCount[tName] = curCnt
                            end
                        end
                    end
                end
            end
        end
    end)

    -- 8. Periodic Ambient Discovery & Environment Sync (every 12 seconds or on cell change)
    ambientDiscoveryTimer = ambientDiscoveryTimer + elapsed
    if ambientDiscoveryTimer >= 12.0 then
        ambientDiscoveryTimer = 0
        pcall(function()
            local worldId = sentSer.getGameWorldID()
            local pDataFull = sentSer.getPlayerDataFull()
            local nearbyData = sentSer.getNearbyEntities() or {}
            local curCell = (pDataFull and pDataFull.cell) or currentCell
            local curWeather = (pDataFull and pDataFull.weather) or "Unknown"
            local curTime = (pDataFull and pDataFull.game_time) or "Unknown"
            local syncPayload = string.format(
                '{"command":"sync_environment","world_id":"%s","active_cell":"%s","weather":"%s","game_time":"%s","player_data":%s,"nearby_entities":%s}',
                sentIPC.escapeJSON(worldId),
                sentIPC.escapeJSON(curCell),
                sentIPC.escapeJSON(curWeather),
                sentIPC.escapeJSON(curTime),
                sentIPC.toJSON(pDataFull),
                sentIPC.toJSON(nearbyData)
            )
            reqCounter = reqCounter + 1
            local syncReqId = "sync_" .. tostring(os.time()) .. "_" .. tostring(reqCounter)
            sentIPC.emit(syncPayload, syncReqId)
        end)
    end
end

-- ─── Trade Hotkeys (Y / N) ───────────────────────────────────────────────────
local function handleAcceptOrGive()
    if SX.pendingTrade then showNotice("Waiting for inventory confirmation."); return true end
    if not SX.hasOffer() then return false end
    local npc, tooFar = SX.offerTargetInReach()
    if tooFar then return true end
    if not npc or not isLivingActor(npc) or not isActorWithPlayer(npc, SX.OFFER_RANGE) then
        showNotice("Trade target unavailable.")
        SX.clearOffer()
        return true
    end
    local requested = currentRequestedItems and #currentRequestedItems > 0
    local items = requested and currentRequestedItems or currentOfferedItems
    if not items or #items == 0 then return false end
    local direction = requested and "player_to_npc" or "npc_to_player"
    local player = self.object or self
    reqCounter = reqCounter + 1
    local nonce = "trade_" .. tostring(os.time()) .. "_" .. tostring(reqCounter)
    SX.pendingTrade = { nonce = nonce, direction = direction, npc = npc, items = items, sentAt = os.time() }
    SX.clearOffer()
    local ok, err = pcall(function()
        core.sendGlobalEvent(requested and "Sentient_TakeItem" or "Sentient_GiveItem",
            { source = requested and player or npc, target = requested and npc or player,
              items = items, nonce = nonce })
    end)
    if not ok then
        SX.pendingTrade = nil
        print("[SENTIENT TRADE ERROR] " .. tostring(err))
        showNotice("Trade could not be sent.")
    end
    return true
end

local function handleTradeResult(data)
    local pending = SX.pendingTrade
    if not pending or type(data) ~= "table" or data.nonce ~= pending.nonce
        or data.direction ~= pending.direction then return end
    SX.pendingTrade = nil
    local verified = {}
    local matched = {}
    for _, item in ipairs(type(data.items) == "table" and data.items or {}) do
        local key = tostring(item.id or ""):lower()
        for _, expected in ipairs(pending.items) do
            if not matched[key] and key == tostring(expected.id or ""):lower()
                and item.count == expected.count then
                verified[#verified + 1] = expected
                matched[key] = true
            end
        end
    end
    if #verified == 0 then
        showNotice("Trade not confirmed; check your inventory.")
        return
    end
    local itemDesc = formatItemsDesc(verified)
    local npc = pending.npc
    local sName = isLivingActor(npc) and sentSer.getNPCName(npc) or "NPC"
    local pName = sentSer.getPlayerData().name or "Player"
    local requested = pending.direction == "player_to_npc"
    local phrase = requested and ("Handed over " .. itemDesc .. " to " .. sName)
        or ("Accepted " .. itemDesc .. " from " .. sName)
    showNotice(phrase .. ".")
    if data.success ~= true or #verified ~= #pending.items then
        showNotice("Remaining trade items were not confirmed; check inventory.")
    end
    -- Record verified item movement only, never an attempted/declined mutation.
    pcall(function() logActionEvent(pName .. " " .. phrase:sub(1,1):lower() .. phrase:sub(2) .. ".") end)
    if #verified == 1 and data.success == true and #verified == #pending.items
        and isLivingActor(npc) and activeNPC == npc and not isThinking then
        local item = verified[1]
        local receipt = { npc = npc.recordId, direction = pending.direction, status = "moved",
                          id = item.id, count = item.count, name = item.name or item.id }
        lastRequestType = "chat"
        sendAIRequest("Trade completed.", true, receipt)
    end
end

local function handleRefuseOrDecline()
    if not SX.hasOffer() then return false end
    local _, tooFar = SX.offerTargetInReach()
    if tooFar then return true end
    if currentRequestedItems and #currentRequestedItems > 0 then
        local itemDesc = formatItemsDesc(currentRequestedItems)
        SX.clearOffer()
        local sName = activeNPC and sentSer.getNPCName(activeNPC) or "NPC"
        local pName = sentSer.getPlayerData().name or "Player"
        local curCell = (self.cell and self.cell.name) or "Unknown Cell"
        showNotice("Refused to give " .. itemDesc .. ".")
        pcall(function()
            logActionEvent(pName .. " refused to give " .. itemDesc .. " to " .. sName .. " in " .. curCell .. ".")
        end)
        if activeNPC then
            lastRequestType = "chat"
            sendAIRequest("The player refused to give you " .. itemDesc .. ".", true)
        end
        return true
    elseif currentOfferedItems and #currentOfferedItems > 0 then
        local itemDesc = formatItemsDesc(currentOfferedItems)
        SX.clearOffer()
        local sName = activeNPC and sentSer.getNPCName(activeNPC) or "NPC"
        local pName = sentSer.getPlayerData().name or "Player"
        local curCell = (self.cell and self.cell.name) or "Unknown Cell"
        showNotice("Declined " .. itemDesc .. ".")
        pcall(function()
            logActionEvent(pName .. " declined " .. itemDesc .. " offered by " .. sName .. " in " .. curCell .. ".")
        end)
        if activeNPC then
            lastRequestType = "chat"
            sendAIRequest("The player declined " .. itemDesc .. " offered by you.", true)
        end
        return true
    end
    return false
end

-- ─── Who answers the player (open mic, typed lines, K) ──────────────────────
-- The open mic used to stay locked on the first NPC for 1400 units, so in a crowded room the
-- next NPC the player walked up to never answered (2026-11-30). Each line is now routed:
--   1. an NPC the player names answers, even across the room;
--   2. otherwise the NPC under the crosshair;
--   3. otherwise the best-placed NPC in front of the player (distance weighted by facing);
--      the current partner gets a small bonus so a passer-by does not steal the conversation.
function SX.conversableActors(range)
    local out = {}
    for _, actor in ipairs(nearby.actors or {}) do
        if not isPlayerActor(actor) and isLivingActor(actor) and not isMutedActor(actor)
           and isActorWithPlayer(actor, range) then
            table.insert(out, actor)
        end
    end
    return out
end

function SX.nameTokens(actor)
    local toks = {}
    local function add(n)
        for w in tostring(n or ""):lower():gmatch("[%a']+") do
            if #w >= 3 then toks[w] = true end
        end
    end
    add(sentSer.getNPCName(actor))
    if gameplayCfg.generated_names_enabled then add(lookupCustomActorName(actor)) end
    return toks
end

function SX.lookTarget(range)
    local look = sentSer.performEyeRaycast and sentSer.performEyeRaycast()
    if look and isLivingActor(look) and not isMutedActor(look) and isActorWithPlayer(look, range or SX.TALK_RANGE) then
        return look
    end
    return nil
end

function SX.pickListener(text, current)
    if text and text ~= "" then
        local words = {}
        for w in tostring(text):lower():gmatch("[%a']+") do words[w] = true end
        local named, namedDist = nil, math.huge
        for _, actor in ipairs(SX.conversableActors(1200)) do
            for tok in pairs(SX.nameTokens(actor)) do
                if words[tok] then
                    local d = (actor.position - self.position):length()
                    if d < namedDist then named, namedDist = actor, d end
                    break
                end
            end
        end
        if named then return named, "named" end
    end
    if gameplayCfg.mic_target_mode == "look" or not current then
        local look = SX.lookTarget(SX.TALK_RANGE)
        if look then return look, "look" end
    end
    local best, bestScore = nil, math.huge
    for _, actor in ipairs(SX.conversableActors(SX.TALK_RANGE)) do
        if SX.canHear(actor, SX.TALK_RANGE) and not isActorInCombat(actor) then
            local sc = SX.facingScore(actor)
            if actor == current then sc = sc * 0.7 end
            if sc < bestScore then best, bestScore = actor, sc end
        end
    end
    local look = SX.lookTarget(SX.TALK_RANGE)
    if look and look ~= current and (not best or SX.facingScore(look) <= bestScore * 1.15) then
        return look, "look"
    end
    if best then return best, "nearest" end
    if current and isActorWithPlayer(current, CONVERSATION_RANGE) then return current, "partner" end
    return nil, "none"
end

-- Actions that change the player (validated by the daemon against the speaker and the game's
-- records). Returns true when handled here; anything else goes to the global script.
function SX.applyLocalAction(item, npcName)
    local act = tostring(item.action or ""):lower()
    if act == "heal" then
        pcall(function()
            for _, stat in ipairs({ "health", "fatigue" }) do
                local st = types.Actor.stats.dynamic[stat](self)
                st.current = st.base + (st.modifier or 0)
            end
            ambient.playSound("restoration hit")
        end)
        showNotice(tostring(npcName) .. " tends your wounds.")
        return true
    elseif act == "pardon" then
        local had = 0
        pcall(function()
            had = types.Player.getCrimeLevel(self) or 0
            types.Player.setCrimeLevel(self, 0)
        end)
        if had > 0 then
            showNotice(string.format("%s clears your bounty of %d gold.", tostring(npcName), had))
            pcall(function()
                logActionEvent(string.format("%s cleared %s's bounty of %d gold.", tostring(npcName), sentSer.getPlayerData().name or "the player", had))
            end)
        end
        return true
    elseif act == "train_skill" and item.skill then
        local sid = tostring(item.skill)
        local okT = pcall(function()
            local stat = types.NPC.stats.skills[sid](self)
            if stat.base >= 100 then
                showNotice("Your " .. tostring(item.skill_name or sid) .. " is already at its peak.")
                return
            end
            -- Counted toward level-up exactly like a vanilla trainer.
            I.SkillProgression.skillLevelUp(sid, I.SkillProgression.SKILL_INCREASE_SOURCES.Trainer)
            showNotice(string.format("%s trains your %s to %d.", tostring(npcName), tostring(item.skill_name or sid), stat.base))
        end)
        if not okT then print("[SENTIENT] train_skill failed for " .. sid) end
        return true
    elseif act == "teach_spell" and item.spell_id then
        -- Already known: nothing happens, so say nothing.
        local known = false
        pcall(function()
            for _, sp in pairs(types.Actor.spells(self)) do
                if tostring(sp.id):lower() == tostring(item.spell_id):lower() then known = true break end
            end
        end)
        return known
    elseif (act == "faction_join") and item.faction_id then
        local rank, expelled = 0, false
        pcall(function()
            rank = types.NPC.getFactionRank(self, tostring(item.faction_id):lower()) or 0
            expelled = types.NPC.isExpelled(self, tostring(item.faction_id):lower()) == true
        end)
        if expelled then
            showNotice("The " .. tostring(item.faction_name or item.faction_id) .. " will not take you back while you are expelled.")
            return true
        end
        return rank > 0  -- already a member: nothing to do
    end
    return false
end

-- Drop whatever request is in flight (a bark, an overheard scene) so the player's own wins.
function SX.yieldInFlight()
    isThinking = false
    pendingCallback = nil
    currentReqId = ""
    thinkingStartTime = nil
end

-- ─── K: make someone answer — the failsafe for crowded rooms ─────────────────
function SX.forceTalk()
    local rawLook = sentSer.performEyeRaycast and sentSer.performEyeRaycast()
    if rawLook and isLivingActor(rawLook) and isMutedActor(rawLook) and isActorWithPlayer(rawLook, SX.TALK_RANGE) then
        showNotice(tostring(sentSer.getNPCName(rawLook) or "It") .. " can't talk.")
        return
    end
    local target = SX.lookTarget(SX.TALK_RANGE) or SX.pickListener(nil, activeNPC)
    if not target then
        local best, bestD = nil, math.huge
        for _, actor in ipairs(SX.conversableActors(1200)) do
            local d = (actor.position - self.position):length()
            if d < bestD then best, bestD = actor, d end
        end
        target = best
    end
    if not target then
        if activeNPC or isListening or (#activeRadiantNPCs > 0) or (#subtitleQueue > 0) then
            endConversation(false)
        else
            showNotice("No one is close enough to talk to.")
        end
        return
    end
    if target == activeNPC then
        local partnerReplying = isThinking and streamTargetActor == target
        if partnerReplying or ((not isThinking) and (subtitleElement ~= nil or #subtitleQueue > 0)) then
            return  -- already answering; let the reply finish
        end
    end
    if isThinking then SX.yieldInFlight() end
    local recent = SX.lastPlayerLine
    SX.lastPlayerLine = nil
    if target ~= activeNPC and not (recent and recent.unanswered and (core.getRealTime() - recent.at) <= 25) then
        startConversationWith(target)
        return
    end
    cancelActiveMicListen()
    stopActiveVoiceAndSubtitles()
    activeRadiantNPCs = {}
    isListening = false
    listenSceneRound = 0
    listeningNPCs = {}
    if target ~= activeNPC and activeNPC then releaseConversationPartner() end
    activeNPC = target
    micToggleActive = true
    lastRequestType = "chat"
    stageConversationForSpeaker(target, 20.0)
    updateStatusIcon(nil)
    if recent and recent.unanswered and (core.getRealTime() - recent.at) <= 25 then
        sendAIRequest(recent.text, false)
    else
        sendAIRequest("The player turns to you and waits for you to speak.", true)
    end
end

-- ─── L: ambient listening on/off (on by default) ─────────────────────────────
function SX.toggleAmbient()
    SX.ambientOff = not SX.ambientOff
    if SX.ambientOff then
        if activeNPC == nil then
            if isThinking and not micRecording then SX.yieldInFlight() end
            stopActiveVoiceAndSubtitles()
            unstageConversationActors()
        end
        isListening = false
        listeningNPCs = {}
        activeRadiantNPCs = {}
        listenSceneRound = 0
        continuousListen = false
        showNotice("Listening off: NPCs won't chat among themselves or call out to you.")
    else
        barkTimer = 0
        radiantTimer = 0
        showNotice("Listening on: nearby NPCs chat and call out again.")
    end
    updateStatusIcon(nil)
end

-- ─── O: speak to NPCs ──────────────────────────────────────────────────────
-- The player says a line in their own voice, written from their race, class, bio, memories
-- and recent events; a nearby NPC who heard it may answer and becomes the partner. With
-- nobody around it is a line said aloud, like an ambient bark.
function SX.playerSpeak()
    if isThinking and type(currentReqId) == "string" and currentReqId:sub(1, 5) == "bark_" then
        SX.yieldInFlight()
    end
    if isThinking then return end
    lastRequestType = "player_speak"
    SX.autoSpeakPartner = activeNPC
    sendAIRequest("__AUTO_SPEAK__", false)
    if isThinking then
        SX.speakHintName = sentSer.getPlayerData().name or "Player"
        SX.speakHintSince = core.getRealTime()
    end
end

-- O feedback: from the key press until the line comes back, the subtitle spot shows
-- "<name>: ." with cycling dots in the player's colour (hidden while another subtitle or a
-- menu is up). Ticked per frame from updateGameplayFeatures.
function SX.hideSpeakHint()
    if SX.speakHint then pcall(function() SX.speakHint:destroy() end) end
    SX.speakHint = nil
end

function SX.tickSpeakHint(curUIMode)
    if not SX.speakHintSince then return end
    local now = core.getRealTime()
    if (not isThinking) or now - SX.speakHintSince > 50 then
        SX.speakHintSince = nil
        return SX.hideSpeakHint()
    end
    if subtitleElement ~= nil or curUIMode ~= nil then return SX.hideSpeakHint() end
    local text = SX.speakHintName .. ": " .. string.rep(".", 1 + math.floor((now - SX.speakHintSince) / 0.4) % 3)
    if SX.speakHint then
        if SX.speakHint.layout.props.text ~= text then
            SX.speakHint.layout.props.text = text
            SX.speakHint:update()
        end
        return
    end
    SX.speakHint = ui.create({
        layer = 'HUD',
        type  = ui.TYPE.Text,
        props = {
            relativePosition = util.vector2(0.5, 0.88),
            anchor           = util.vector2(0.5, 1.0),
            textSize         = 18,
            textShadow       = true,
            textColor        = util.color.rgb(0.96, 0.84, 0.45),
            text             = text,
        },
    })
end

-- ─── Item offers and requests (Y / N) ────────────────────────────────────────
-- An offer stays, bound to the NPC who made it, with a HUD prompt, until the player accepts,
-- declines or walks away; a reply without items no longer wipes it. Accepting needs the
-- player close to that NPC (2026-11-30).
SX.OFFER_RANGE = 300
SX.OFFER_WALKAWAY = 900

function SX.hasOffer()
    return (currentOfferedItems and #currentOfferedItems > 0) or (currentRequestedItems and #currentRequestedItems > 0)
end

function SX.offerText()
    local who = SX.offerName or (SX.offerNpc and sentSer.getNPCName(SX.offerNpc)) or "NPC"
    local y = (SX.hotkeys and SX.hotkeys.HOTKEY_ACCEPT or "y"):upper()
    local n = (SX.hotkeys and SX.hotkeys.HOTKEY_DECLINE or "n"):upper()
    local text
    if currentRequestedItems and #currentRequestedItems > 0 then
        text = who .. " asks for " .. formatItemsDesc(currentRequestedItems) .. "   [" .. y .. "] Give   [" .. n .. "] Refuse"
    elseif currentOfferedItems and #currentOfferedItems > 0 then
        text = who .. " offers " .. formatItemsDesc(currentOfferedItems) .. "   [" .. y .. "] Accept   [" .. n .. "] Decline"
    end
    if text and SX.offerNpc and not isActorWithPlayer(SX.offerNpc, SX.OFFER_RANGE) then
        text = text .. "   (step closer)"
    end
    return text
end

function SX.hideOfferPrompt()
    if SX.offerElement then
        pcall(function() SX.offerElement:destroy() end)
        SX.offerElement = nil
        SX.offerShownText = nil
    end
end

function SX.showOfferPrompt()
    local text = SX.hasOffer() and SX.offerText() or nil
    if not text then SX.hideOfferPrompt(); return end
    if SX.offerElement and SX.offerShownText == text then return end
    SX.hideOfferPrompt()
    local ok, el = pcall(function()
        return ui.create({
            layer = 'HUD',
            type  = ui.TYPE.Text,
            props = {
                relativePosition = util.vector2(0.5, 0.74),
                anchor           = util.vector2(0.5, 0.5),
                textAlignH       = ui.ALIGNMENT.Center,
                textSize         = 18,
                textColor        = util.color.rgb(0.96, 0.84, 0.45),
                textShadow       = true,
                text             = text,
            },
        }, { noWarnUnused = true })
    end)
    if ok and el then
        SX.offerElement = el
        SX.offerShownText = text
    end
end

function SX.clearOffer()
    currentOfferedItems = nil
    currentRequestedItems = nil
    SX.offerNpc = nil
    SX.offerName = nil
    SX.hideOfferPrompt()
end

function SX.setOffer(decoded, npc)
    local offered = filterProtectedItems(decoded.offered_items)
    local requested = filterProtectedItems(decoded.requested_items)
    if not ((offered and #offered > 0) or (requested and #requested > 0)) then return end
    currentOfferedItems = (offered and #offered > 0) and offered or nil
    currentRequestedItems = (requested and #requested > 0) and requested or nil
    SX.offerNpc = npc
    SX.offerName = decoded.display_name or (npc and sentSer.getNPCName(npc)) or nil
    SX.showOfferPrompt()
end

-- Per-frame (via updateGameplayFeatures): keep the prompt current, withdraw on walk-away.
function SX.tickOffer(dt, curUIMode)
    if SX.pendingTrade and os.time() - SX.pendingTrade.sentAt > 10 then
        SX.pendingTrade = nil
        showNotice("Trade confirmation timed out; check your inventory before another trade.")
        print("[SENTIENT TRADE ERROR] Native trade receipt timed out; no confirmed movement recorded.")
    end
    SX.offerAccum = (SX.offerAccum or 0) + (dt or 0.05)
    if SX.offerAccum < 0.4 then return end
    SX.offerAccum = 0
    if not SX.hasOffer() then SX.hideOfferPrompt(); return end
    local npc = SX.offerNpc
    if npc and not isActorWithPlayer(npc, SX.OFFER_WALKAWAY) then
        local who = SX.offerName or "the NPC"
        local summary = ((SX.offerText() or ""):gsub("%s+%[.*$", ""))
        SX.clearOffer()
        showNotice("You walked away from " .. who .. "'s offer.")
        pcall(function()
            local pName = sentSer.getPlayerData().name or "Player"
            logActionEvent(pName .. " walked away without answering " .. who .. "'s offer (" .. summary .. ").")
        end)
        return
    end
    if curUIMode ~= nil then SX.hideOfferPrompt() else SX.showOfferPrompt() end
end

-- ─── Faction changes ─────────────────────────────────────────────────────────
-- Joining, promotion, leaving and expulsion are announced as events (with a fresh player
-- snapshot), so NPCs and the Control Panel know right away (2026-11-30).
function SX.factionSnapshot()
    local snap = {}
    for _, f in ipairs(sentSer.getActorFactions(self) or {}) do
        local expelled = false
        pcall(function()
            if types.NPC.isExpelled then expelled = types.NPC.isExpelled(self, f.id) == true end
        end)
        snap[f.id] = { name = f.name, rank = (f.rank or 0) > 0 and f.rank or nil, rank_name = f.rank_name, expelled = expelled }
    end
    return snap
end

function SX.checkFactionChanges(dt)
    SX.factionAccum = (SX.factionAccum or 0) + (dt or 0.05)
    if SX.factionAccum < 2.0 then return end
    SX.factionAccum = 0
    local ok, now = pcall(SX.factionSnapshot)
    if not ok or type(now) ~= "table" then return end
    local prev = SX.factionsKnown
    SX.factionsKnown = now
    if not prev then return end
    local pName = sentSer.getPlayerData().name or "Player"
    for id, f in pairs(now) do
        local p = prev[id]
        if f.expelled and not (p and p.expelled) then
            logActionEvent(string.format("%s was expelled from the %s.", pName, f.name or id))
        elseif f.rank and not (p and p.rank) then
            logActionEvent(string.format("%s joined the %s as %s.", pName, f.name or id, f.rank_name or "a member"))
        elseif f.rank and p and p.rank and f.rank > p.rank then
            logActionEvent(string.format("%s was promoted to %s in the %s.", pName, f.rank_name or ("rank " .. f.rank), f.name or id))
        elseif f.rank and p and p.rank and f.rank < p.rank then
            logActionEvent(string.format("%s was demoted to %s in the %s.", pName, f.rank_name or ("rank " .. f.rank), f.name or id))
        end
    end
    for id, p in pairs(prev) do
        if p.rank and not (now[id] and (now[id].rank or now[id].expelled)) then
            logActionEvent(string.format("%s left the %s.", pName, p.name or id))
        end
    end
end

-- ─── Character sheet for the Control Panel ───────────────────────────────────
-- Sent (fire-and-forget) only when it changed, checked every 5 s. Health, magicka and fatigue
-- tick constantly and already reach the panel through environment.json, so they are left out,
-- and remaining effect time is rounded to 30 s, so openmw.log is not flooded.
function SX.sendCharacterSheet(dt)
    SX.sheetAccum = (SX.sheetAccum or 0) + (dt or 0.05)
    if SX.sheetAccum < 5 then return end
    SX.sheetAccum = 0
    local extra = {
        listening = not SX.ambientOff,
        mic_open = micToggleActive == true,
        talking_to = activeNPC and sentSer.getNPCName(activeNPC) or nil,
        offer = SX.hasOffer() and SX.offerText() or nil,
    }
    local ok, sheet = pcall(sentSer.buildCharacterSheet, extra)
    if not ok or type(sheet) ~= "table" then
        if not ok and not SX.sheetErrLogged then
            SX.sheetErrLogged = true
            print("[SENTIENT] Character sheet failed: " .. tostring(sheet))
        end
        return
    end
    sheet.health, sheet.magicka, sheet.fatigue = nil, nil, nil
    for _, e in ipairs(sheet.active_effects or {}) do
        if e.remaining then e.remaining = math.floor(e.remaining / 30 + 0.5) * 30 end
    end
    local text = sentIPC.toJSON(sheet)
    local wid = sentSer.getGameWorldID()
    if not text or (text == SX.sheetText and wid == SX.sheetWorld) then return end
    SX.sheetText = text
    SX.sheetWorld = wid
    reqCounter = reqCounter + 1
    local rid = "sheet_" .. tostring(os.time()) .. "_" .. tostring(reqCounter)
    sentIPC.emit(string.format('{"command":"character_sheet","world_id":"%s","request_id":"%s","sheet":%s}',
        sentIPC.escapeJSON(wid), rid, text), rid)
end

-- Y / N go to the NPC who made the offer; returns that NPC, or nil when the player is too far.
function SX.offerTargetInReach()
    local npc = SX.offerNpc or activeNPC
    if npc and not dialogueChat.isActive() and not isActorWithPlayer(npc, SX.OFFER_RANGE) then
        showNotice("Step closer to " .. tostring(SX.offerName or sentSer.getNPCName(npc) or "them") .. " to answer.")
        return nil, true
    end
    if npc and npc ~= activeNPC then
        if activeNPC then releaseConversationPartner() end
        activeNPC = npc
    end
    return npc, false
end

-- ─── Engine Handlers ─────────────────────────────────────────────────────────
local isInitialized = false
local lastRecordedGameTime = 0

-- ─── Typing box (TEXT_INPUT_ENABLED) ──────────────────────────────────────────
-- OpenMW 0.52 Lua cannot give a text box keyboard focus by itself, so the player clicks the box
-- once; Enter also sends from the game's own key handler, so the message goes even without that click.
local typingClosedAt = 0

local function closeTypingBox(leaveInterfaceMode)
    if typingElement then
        pcall(function() typingElement:destroy() end)
        typingElement = nil
        typingClosedAt = core.getRealTime()
    end
    if leaveInterfaceMode then
        pcall(function()
            if UI.getMode and UI.getMode() == "Interface" then UI.removeMode("Interface") end
        end)
    end
end

local function submitTypedText()
    local text = (tostring(typingText or ""):gsub("[\r\n]+", " ")):match("^%s*(.-)%s*$")
    typingText = ""
    closeTypingBox(true)
    if text and text ~= "" then
        queuedTypedText = text
    end
end

local function openTypingBox()
    if typingElement or not gameplayCfg.text_input_enabled then return end
    if micRecording then
        -- Don't record and type at the same time; the open mic resumes after the reply.
        cancelActiveMicListen()
        isThinking = false
        pendingCallback = nil
        currentReqId = ""
        thinkingStartTime = nil
    end
    typingText = ""
    local who = nil
    pcall(function()
        local look = sentSer.performEyeRaycast and sentSer.performEyeRaycast()
        local lookOk = look and isActorWithPlayer(look, 900) and not isMutedActor(look)
        local target = (gameplayCfg.mic_target_mode == "look" and lookOk and look) or activeNPC or (lookOk and look) or nil
        if target then
            who = (gameplayCfg.generated_names_enabled and lookupCustomActorName(target)) or sentSer.getNPCName(target)
        end
    end)
    local prompt = who and ("Say to " .. tostring(who) .. ":") or "Say aloud:"
    local ok, el = pcall(function()
        local templates = I.MWUI.templates
        return ui.create({
            layer    = 'Windows',
            template = templates.boxSolid,
            props    = {
                relativePosition = util.vector2(0.5, 0.78),
                anchor           = util.vector2(0.5, 0.5),
            },
            content = ui.content({
                {
                    template = templates.padding,
                    content  = ui.content({
                        {
                            type    = ui.TYPE.Flex,
                            props   = { horizontal = false },
                            content = ui.content({
                                { template = templates.textNormal, props = { text = prompt } },
                                {
                                    template = templates.textEditLine,
                                    props    = { size = util.vector2(620, 30), autoSize = false, textSize = 18, text = "" },
                                    events   = {
                                        textChanged = async:callback(function(newText) typingText = newText end),
                                        keyPress    = async:callback(function(e)
                                            if e and e.code == input.KEY.Enter then submitTypedText() end
                                        end),
                                    },
                                },
                                { template = templates.textNormal, props = { text = "Click the box and type.  Enter sends, Esc cancels.", textSize = 14 } },
                            }),
                        },
                    }),
                },
            }),
        })
    end)
    if not ok or not el then
        showNotice("Typing box unavailable: " .. tostring(el))
        return
    end
    typingElement = el
    pcall(function() UI.setMode('Interface', { windows = {} }) end)
    pcall(function()
        local size = ui.screenSize()
        ui.setCursorPosition(util.vector2(size.x * 0.5, size.y * 0.78))
    end)
end

-- Called from the UiModeChanged event: Esc (or anything else) leaving Interface mode closes the box.
local function onTypingUiModeChanged(data)
    if typingElement and (not data or data.newMode ~= "Interface") then
        typingText = ""
        closeTypingBox(false)
    end
end

-- Key handling while the typing box is open. Returns true when the key was consumed.
local function handleTypingKey(key)
    if not typingElement then return false end
    if key.code == input.KEY.Enter or key.code == input.KEY.NP_Enter then
        submitTypedText()
    end
    return true
end

-- A submitted player line takes over from the current reply.
local function flushQueuedTypedText()
    if not queuedTypedText or micRecording then return end
    if isThinking then SX.yieldInFlight() end
    stopActiveVoiceAndSubtitles()
    local text = queuedTypedText
    queuedTypedText = nil
    local pData = sentSer.getPlayerData()
    routePlayerLine(text, (pData and pData.name) or "Player")
end

-- ─── "Talking to: <name>" label (SHOW_ACTIVE_NPC_NAME) ───────────────────────
local function updateActiveNpcLabel(curUIMode)
    local text = nil
    if curUIMode == nil and gameplayCfg.show_active_npc_name and activeNPC and isLivingActor(activeNPC) then
        local nm = (gameplayCfg.generated_names_enabled and lookupCustomActorName(activeNPC)) or sentSer.getNPCName(activeNPC)
        if nm and nm ~= "" then text = "Talking to: " .. tostring(nm) end
    end
    if text == activeNpcLabelText and (text == nil or activeNpcLabelElement) then return end
    if activeNpcLabelElement then
        pcall(function() activeNpcLabelElement:destroy() end)
        activeNpcLabelElement = nil
    end
    activeNpcLabelText = text
    if not text then return end
    pcall(function()
        activeNpcLabelElement = ui.create({
            layer = 'HUD',
            type  = ui.TYPE.Text,
            props = {
                relativePosition = util.vector2(0.5, 0.03),
                anchor           = util.vector2(0.5, 0.0),
                textAlignH       = ui.ALIGNMENT.Center,
                textSize         = 17,
                textShadow       = true,
                textColor        = util.color.rgb(0.87, 0.79, 0.62),
                text             = text,
            },
        }, { noWarnUnused = true })
    end)
end

function SX.poseActors(playerPosition)
    local candidates = {}
    for _, actor in ipairs(nearby.actors or {}) do
        if actor:isValid() and not isPlayerActor(actor)
            and (actor.type == types.NPC or actor.type == types.Creature)
            and sharesPlayerSpace(actor) then
            local distance = (actor.position - playerPosition):length2()
            if distance <= 3000 * 3000 then
                candidates[#candidates + 1] = { actor = actor, distance = distance }
            end
        end
    end
    table.sort(candidates, function(a, b) return a.distance < b.distance end)
    local actors = {}
    for i = 1, math.min(24, #candidates) do
        local actor = candidates[i].actor
        local p = actor.position
        local dead = types.Actor.isDead(actor)
        actors[i] = {
            id = tostring(actor.id or actor.recordId),
            name = lookupCustomActorName(actor) or sentSer.getNPCName(actor),
            x = math.floor(p.x + 0.5), y = math.floor(p.y + 0.5), z = math.floor(p.z + 0.5),
            heading = actor.rotation:getYaw(),
            creature = actor.type == types.Creature,
            dead = dead,
            hostile = not dead and isActorInCombat(actor),
        }
    end
    return actors
end

function SX.tickPose()
    local now = core.getRealTime()
    if SX.poseCheckedAt and now - SX.poseCheckedAt < 1 then return end
    SX.poseCheckedAt = now
    local cell, pos = self.cell, self.position
    if not cell or not pos then return end
    local worldId = sentSer.getGameWorldID()
    local heading = self.rotation:getYaw()
    local last = SX.lastPose
    if last and cell.id == last.cell and worldId == last.world and now - last.at < 10 then
        local turn = (heading - last.heading + math.pi) % (2 * math.pi) - math.pi
        if (pos - last.pos):length2() <= 48 * 48 and math.abs(turn) <= 0.15 then return end
    end
    local interior = not cell.isExterior
    local region = cell.region and core.regions.records[cell.region]
    local name = region and region.name or ""
    local payload = sentIPC.toJSON({
        command = "player_pose",
        world_id = worldId,
        pose = {
            x = math.floor(pos.x + 0.5), y = math.floor(pos.y + 0.5), z = math.floor(pos.z + 0.5),
            heading = heading,
            interior = interior,
            cell_name = cell.name or "",
            world_id = "00000001",
            world_name = name ~= "" and name or "Vvardenfell",
            gx = interior and 0 or cell.gridX,
            gy = interior and 0 or cell.gridY,
        },
        actors = SX.poseActors(pos),
    })
    SX.poseSeq = (SX.poseSeq or 0) + 1
    sentIPC.emit(payload, "pose_" .. SX.poseSeq)
    SX.lastPose = { at = now, cell = cell.id, pos = pos, heading = heading, world = worldId }
end

-- Per-frame upkeep for the gameplay switches (kept out of onFrame for LuaJIT's 60-upvalue limit).
local function updateGameplayFeatures(dt, curUIMode)
    pcall(SX.tickPose)
    pcall(SX.tickOffer, dt, curUIMode)
    pcall(SX.checkFactionChanges, dt)
    pcall(SX.sendCharacterSheet, dt)
    pcall(SX.tickSpeakHint, curUIMode)
    refreshGameplayConfig(dt)
    updateActiveNpcLabel(curUIMode)
    flushQueuedTypedText()
end

-- Next queued subtitle whose speaker is still with the player. Lines from a speaker who left
-- the cell, died or unloaded are dropped instead of being voiced as a "ghost".
local function popNextAudibleSubtitle()
    -- A vanilla dialogue window owns the scene: lines outside a "* Chat *" session are
    -- dropped instead of being voiced under text they do not belong to (2026-11-30).
    local vanillaDialogueOpen = false
    pcall(function()
        vanillaDialogueOpen = UI.getMode and UI.getMode() == "Dialogue" and not dialogueChat.isActive()
    end)
    while #subtitleQueue > 0 do
        local cand = table.remove(subtitleQueue, 1)
        if vanillaDialogueOpen and not cand.isPlayer then
            print(string.format("[SENTIENT_UI] Dropped queued line from '%s' (vanilla dialogue open)", tostring(cand.speaker)))
        elseif SX.lineAudible(cand, activeNPC) then
            return cand
        else
            print(string.format("[SENTIENT_UI] Dropped queued line from out-of-earshot speaker '%s'", tostring(cand.speaker)))
        end
    end
    return nil
end

-- Forget remembered speakers who are no longer with the player (other cell, dead, far away),
-- so they can't keep answering or join a conversation they can't hear.
local function pruneAbsentSpeakers(dt)
    stalePruneAccum = stalePruneAccum + (dt or 0.05)
    if stalePruneAccum < 0.5 then return end
    stalePruneAccum = 0
    if lastHeardActor and not isActorWithPlayer(lastHeardActor, SPEAKER_RANGE) then
        lastHeardActor = nil
    end
    if #listeningNPCs > 0 then
        listeningNPCs = filterActorsWithPlayer(listeningNPCs, SPEAKER_RANGE)
        if #listeningNPCs == 0 then
            isListening = false
            listenSceneRound = 0
        end
    end
    if #activeRadiantNPCs > 0 then
        activeRadiantNPCs = filterActorsWithPlayer(activeRadiantNPCs, SPEAKER_RANGE)
    end
end

-- True while the conversation partner is still with the player. Otherwise lets go of them:
-- with the open mic on, the mic stays on and the next line goes to whoever is near you now;
-- with it off, the conversation ends as before.
local function keepConversationPartner()
    if not isActorWithPlayer(activeNPC, CONVERSATION_RANGE) then
        if micToggleActive then
            releaseConversationPartner()
            updateStatusIcon(nil)
        else
            endConversation(true)
        end
        return false
    end
    local now = core.getRealTime()
    if (not SX.lastPlayerChatAt) or (isThinking and not micRecording) or (subtitleElement ~= nil) or (#subtitleQueue > 0) then
        SX.lastPlayerChatAt = now
        return true
    end
    if (now - SX.lastPlayerChatAt) >= 25 then
        releaseConversationPartner()
        updateStatusIcon(nil)
        return false
    end
    return true
end

-- Per-frame: start the 2D fallback for a 3D voice that never began, expire the current
-- subtitle, then show/voice the next queued line. (Kept out of onFrame: LuaJIT caps a
-- function at 60 upvalues and onFrame was already at 59.)
local function advanceSubtitleQueue(now)
    local prevNow = SX.lastSubNow or now
    SX.lastSubNow = now
    local delta = math.max(0, now - prevNow)
    local curMode = nil
    pcall(function() if UI.getMode then curMode = UI.getMode() end end)
    if curMode ~= nil and curMode ~= "Dialogue" and not dialogueChat.isActive() then
        if activeSubtitleEnd > 0 then activeSubtitleEnd = activeSubtitleEnd + delta end
        if (SX.voiceHardEnd or 0) > 0 then SX.voiceHardEnd = SX.voiceHardEnd + delta end
        if pendingVoiceCheck then
            pendingVoiceCheck.deadline = pendingVoiceCheck.deadline + delta
        end
        return
    end

    if pendingVoiceCheck then
        local pvc = pendingVoiceCheck
        if isVoicePlaying(pvc.actor, pvc.file) then
            pendingVoiceCheck = nil
        elseif now >= pvc.deadline then
            print("[SENTIENT PLAYBACK ERROR] Native voice did not start for " .. tostring(pvc.speaker)
                .. ": " .. tostring(pvc.file))
            stopActiveVoiceAndSubtitles()
            return
        else
            return
        end
    end

    if now < activeSubtitleEnd then return end
    if currentPlayingVoice and isVoicePlaying(currentVoiceActor, currentPlayingVoice)
       and (not SX.voiceHardEnd or now < SX.voiceHardEnd) then
        return
    end
    currentPlayingVoice = nil
    currentVoiceActor = nil
    if activeSubtitleEnd > 0 then
        activeSubtitleEnd = 0
        SX.voiceHardEnd = 0
        destroySubtitle()
    end
    local item = popNextAudibleSubtitle()
    if item then
        if not renderSubtitle(item.speaker, item.text, item.isPlayer) then
            stopActiveVoiceAndSubtitles()
            return
        end
        if (not item.isPlayer) and item.actorRef and isLivingActor(item.actorRef) then
            lastHeardActor = item.actorRef
        end
        local dur = item.duration
        if (not dur) or dur <= 0 then
            local words = select(2, item.text:gsub("%S+", ""))
            dur = math.max(2.6, math.min(9.0, (words or 4) * 0.42 + 1.1))
        else
            dur = dur + 0.65
        end
        activeSubtitleEnd = now + dur
        SX.voiceHardEnd = activeSubtitleEnd + 5.0
        if not item.noStage then
            stageConversationForSpeaker(item.actorRef, dur + 4.0)
        end
        if item.audioFile and item.audioFile ~= "" then
            if not playVoiceFile(item.actorRef, item.audioFile, item.speaker, item.isPlayer) then
                stopActiveVoiceAndSubtitles()
            end
        end
    end
end

-- Per-frame: keep conversing NPCs standing still and facing the speaker (always on), and let go
-- of anyone who is no longer with the player.
local function holdConversationActors(dt)
    pruneAbsentSpeakers(dt)
    if activeNPC ~= nil then
        if not keepConversationPartner() then
            return
        end
        if not isActorInCombat(activeNPC) then
            stageKeepAliveAccum = stageKeepAliveAccum + (dt or 0.05)
            if stageKeepAliveAccum >= 0.75 then
                stageKeepAliveAccum = 0
                stageConversationForSpeaker(activeNPC, 6.0)
            end
        end
    elseif (#listeningNPCs > 0) or (#activeRadiantNPCs > 0) then
        if isThinking or (#subtitleQueue > 0) or (subtitleElement ~= nil) then
            stageKeepAliveAccum = stageKeepAliveAccum + (dt or 0.05)
            if stageKeepAliveAccum >= 0.75 then
                stageKeepAliveAccum = 0
                local focusActor = lastHeardActor or listeningNPCs[1] or activeRadiantNPCs[1]
                stageConversationForSpeaker(focusActor, 6.0)
            end
        elseif #activeRadiantNPCs > 0 then
            unstageConversationActors()
            activeRadiantNPCs = {}
        end
    end
end

-- "* Chat *" in the native dialogue menu: lines go through Sentient's normal
-- request path, so replies keep the cloned voice, actions, trades and memory.
dialogueChat.init({
    ser = sentSer,
    ipc = sentIPC,
    isBusy = function() return isThinking end,
    sendLine = function(actor, text)
        if isThinking or not actor or not isLivingActor(actor) then return false end
        activeNPC = actor
        lastRequestType = "chat"
        sendAIRequest(text, false)
        return true
    end,
    getOffers = function() return currentOfferedItems, currentRequestedItems end,
    acceptOffer = function() return handleAcceptOrGive() end,
    declineOffer = function() return handleRefuseOrDecline() end,
    describeItems = function(items) return formatItemsDesc(items) end,
})

return {
    engineHandlers = {
        onActive = function()
        end,
        onLoad = function(data)
            SX.pendingTrade = nil
            isInitialized = false
            npcBarkCooldowns = {}
            customActorNames = {}
            destroyNameplate()
            barkTimer = 0
            nextBarkInterval = 11
            listenSceneRound = 0
            endConversation(true)
            pcall(function() closeTypingBox(false) end)
            queuedTypedText = nil
            gameplayCfgAccum = 999
            SX.ambientOff = (type(data) == "table" and data.ambientOff == true) or false
            SX.lastPlayerLine = nil
            SX.factionsKnown = nil
            SX.sheetText = nil
            SX.sheetWorld = nil
            SX.sheetAccum = 5
            pcall(SX.clearOffer)
            pcall(function() sentSer.onLoadGame(data) end)
        end,
        onSave = function()
            local savePayloadData = nil
            pcall(function()
                local frozenSaveID, prevSessionID, newSessionID = sentSer.onSaveGame()
                savePayloadData = {
                    version = 1,
                    saveID  = frozenSaveID,
                    ambientOff = SX.ambientOff == true,
                }
                local pDataFull  = sentSer.getPlayerDataFull()
                local nearbyData = sentSer.getNearbyEntities()
                local curCell = (pDataFull and pDataFull.cell) or "Unknown Cell"
                local curWeather = (pDataFull and pDataFull.weather) or "Unknown"
                local curTime = (pDataFull and pDataFull.game_time) or "Unknown"
                local savePayload = string.format(
                    '{"command":"save_game","world_id":"%s","parent_world_id":"%s","new_session_id":"%s","save_id":"%s","active_cell":"%s","weather":"%s","game_time":"%s","player_data":%s,"nearby_entities":%s}',
                    sentIPC.escapeJSON(frozenSaveID), sentIPC.escapeJSON(prevSessionID), sentIPC.escapeJSON(newSessionID),
                    sentIPC.escapeJSON(frozenSaveID),
                    sentIPC.escapeJSON(curCell), sentIPC.escapeJSON(curWeather), sentIPC.escapeJSON(curTime),
                    sentIPC.toJSON(pDataFull), sentIPC.toJSON(nearbyData)
                )
                sentIPC.emit(savePayload, "save_" .. tostring(os.time()))
                SX.sheetText = nil
                SX.sheetWorld = nil
                SX.sheetAccum = 5
            end)
            return savePayloadData
        end,
        onFrame = function(dt)
            local curGT = core.getGameTime()
            if lastRecordedGameTime > 0 and curGT < (lastRecordedGameTime - 0.001) then
                isInitialized = false
                npcBarkCooldowns = {}
                customActorNames = {}
                destroyNameplate()
                barkTimer = 0
                nextBarkInterval = 11
                listenSceneRound = 0
                endConversation(true)
                pcall(function() sentSer.resetActiveSession() end)
            end
            lastRecordedGameTime = curGT

            if not isInitialized then
                isInitialized = true
                dialogueChat.reset()
                pcall(function() inputGuard.reset() end)
                pcall(function()
                    sentSer.resetActiveSession()
                    local activeSessionID, parentSaveID = sentSer.getGameWorldID()
                    local pDataFull  = sentSer.getPlayerDataFull()
                    local nearbyData = sentSer.getNearbyEntities()
                    local curCell = (pDataFull and pDataFull.cell) or "Unknown Cell"
                    local curWeather = (pDataFull and pDataFull.weather) or "Unknown"
                    local curTime = (pDataFull and pDataFull.game_time) or "Unknown"
                    local syncPayload = string.format(
                        '{"command":"load_game","world_id":"%s","parent_world_id":"%s","save_id":"%s","active_cell":"%s","weather":"%s","game_time":"%s","player_data":%s,"nearby_entities":%s}',
                        sentIPC.escapeJSON(activeSessionID), sentIPC.escapeJSON(parentSaveID or ""),
                        sentIPC.escapeJSON(parentSaveID or ""),
                        sentIPC.escapeJSON(curCell), sentIPC.escapeJSON(curWeather), sentIPC.escapeJSON(curTime),
                        sentIPC.toJSON(pDataFull), sentIPC.toJSON(nearbyData)
                    )
                    sentIPC.emit(syncPayload, "load_game_" .. tostring(os.time()))
                end)
            end

            pcall(function() checkActionEvents(dt) end)
            pcall(function() dialogueChat.onFrame() end)
            pcall(function() inputGuard.onFrame() end)

            -- Poll active IPC request (incremental sentence streaming + final reply)
            if isThinking and pendingCallback and currentReqId ~= "" then
                -- Real time, not dt: dt is 0 while the game is paused (dialogue menu), which
                -- held "* Chat *" replies until the dialogue closed.
                local pollNow = core.getRealTime()
                if pollNow - ipcPollAccum >= 0.10 then
                    ipcPollAccum = pollNow
                    local handledFinal = false
                    local data = sentIPC.readResponseFile()
                    if data then
                        local decoded = sentIPC.decodeJSON(data)
                        local fileId = (decoded and decoded.request_id) or data:match('"request_id"%s*:%s*"([^"]+)"') or ""
                        if fileId == currentReqId then
                            -- Interim "the microphone is recording now" frame from the daemon.
                            if decoded and decoded.listening == true and micRecording and not micReady then
                                micReady = true
                            end
                            if currentReqId:sub(1, 5) ~= "bark_" and decoded and decoded.bark ~= true and type(decoded.sentences) == "table" and #decoded.sentences > shownStreamSentences then
                                for idx = shownStreamSentences + 1, #decoded.sentences do
                                    local s = decoded.sentences[idx]
                                    if s and s.text and s.text ~= "" then
                                        if SX.autoTalkReqId==currentReqId then
                                            local scene=SX.autoTalkStream
                                            if scene and not scene.failed and not SX.queueAutoTalkLine(s,idx,scene) then
                                                showNotice("Auto Talk: a streamed speaker could not be verified.")
                                            end
                                        else
                                            local spk = s.speaker or decoded.display_name or streamSpeakerFallback
                                            local playerLine = s.speaker_id == "player"
                                            local explicit = type(s.speaker_id)=="string" and s.speaker_id~=""
                                            local spkActor=playerLine and self or nil
                                            if not playerLine then
                                                if explicit then spkActor=findNearbyActorByNameOrId(s.speaker_id)
                                                else spkActor=findNearbyActorByNameOrId(spk) or streamTargetActor end
                                            end
                                            if spkActor then
                                                if not playerLine then rememberActorCustomName(spkActor, spk, s.speaker_id) end
                                                enqueueSubtitleLine(spk, s.text, s.audio_duration, s.audio_file, spkActor, playerLine)
                                            else
                                                print("[SENTIENT SPEAKER REJECT] Stream speaker missing or ambiguous: "..tostring(s.speaker_id or spk))
                                            end
                                        end
                                    end
                                end
                                shownStreamSentences = #decoded.sentences
                                thinkingStartTime = os.time()
                            end
                            local isFinal = (not decoded) or (decoded.done ~= false) or (decoded.status ~= nil) or (decoded.transcript ~= nil) or (decoded.error ~= nil)
                            if isFinal then
                                handledFinal = true
                                local cb = pendingCallback
                                pendingCallback = nil
                                currentReqId = ""
                                thinkingStartTime = nil
                                cb(data, nil, decoded)
                            end
                        end
                    end
                    if (not handledFinal) and thinkingStartTime and (os.time() - thinkingStartTime > 45) then
                        local cb = pendingCallback
                        pendingCallback = nil
                        currentReqId = ""
                        thinkingStartTime = nil
                        cb(nil, "AI request timed out after 45s. Ensure Python daemon is running.")
                    end
                end
            end

            -- Advance frameless HUD subtitle & 3D voice queue (wall-clock time)
            local now = core.getRealTime()
            advanceSubtitleQueue(now)

            -- Continuous 3D conversation hold so active / overheard NPCs never wander away mid-conversation
            holdConversationActors(dt)

            local curUIMode = nil
            pcall(function() if UI.getMode then curUIMode = UI.getMode() end end)
            updateStatusIcon(curUIMode)
            pcall(updateGameplayFeatures, dt, curUIMode)

            actorNamesPollAccum = actorNamesPollAccum + (dt or 0.05)
            if actorNamesPollAccum >= 1.0 then
                actorNamesPollAccum = 0
                pcall(refreshActorNamesFromVFS)
                pcall(SX.refreshVoiceStatusFromVFS)
            end
            nameplatePollAccum = nameplatePollAccum + (dt or 0.05)
            if nameplatePollAccum >= 0.12 then
                nameplatePollAccum = 0
                pcall(updateCrosshairNameplate, curUIMode)
            end

            -- Hands-free microphone loop: when micToggleActive is ON and NPC finished speaking, listen automatically
            if micToggleActive
               and (not micRecording)
               and (not isThinking)
               and (#subtitleQueue == 0)
               and (subtitleElement == nil)
               and (curUIMode == nil)
               and (not isActorInCombat(self)) then
                pcall(startHandsFreeMicListen)
            end

            -- Continuous hands-free Listening + Ambient Barks toggle (when [L] toggle is ON)
            if continuousListen
               and (activeNPC == nil)
               and (not micRecording)
               and (not isThinking)
               and (curUIMode == nil)
               and (not isActorInCombat(self)) then
                -- Seamless pre-roll: while the final line of an overheard 2+ NPC conversation has <=2.5s left,
                -- start generating the next turn immediately so NPCs keep talking with zero dead air.
                if isListening
                   and (#listeningNPCs >= 2)
                   and (#subtitleQueue == 0)
                   and (subtitleElement ~= nil)
                   and ((activeSubtitleEnd - now) <= 2.5) then
                    listenContinueTimer = 0
                    pcall(triggerListenNearby, true)
                elseif (#subtitleQueue == 0) and (subtitleElement == nil) then
                    local stepDt = dt or 0.05
                    listenContinueTimer = listenContinueTimer + stepDt
                    barkTimer = barkTimer + stepDt
                    local listenWait = (isListening and (#listeningNPCs >= 2)) and 0.4 or 3.5
                    if listenContinueTimer >= listenWait then
                        listenContinueTimer = 0
                        pcall(triggerListenNearby, true)
                    end
                else
                    listenContinueTimer = 0
                end
            else
                listenContinueTimer = 0
            end

            -- Automatic Ambient Barks & Radiant NPC-to-NPC conversation timers (when [L] toggle is OFF)
            if not continuousListen then
                if (activeNPC == nil)
                   and (not isListening)
                   and (not micRecording)
                   and (not isThinking)
                   and (#subtitleQueue == 0)
                   and (subtitleElement == nil)
                   and (curUIMode == nil)
                   and (not isActorInCombat(self)) then
                    local stepDt = dt or 0.05
                    barkTimer = barkTimer + stepDt
                    radiantTimer = radiantTimer + stepDt
                    local radiantFired = false

                    -- Probe for a group before any idle bark.  When two or more
                    -- nearby actors are available, a short conversation is more
                    -- valuable to the player than another isolated callout.
                    if radiantTimer >= nextRadiantInterval then
                        radiantTimer = 0
                        nextRadiantInterval = 10 + math.random(0, 8)
                        local okRad, resRad = pcall(tryStartRadiantConversation)
                        if okRad and resRad then
                            barkTimer = 0
                            radiantFired = true
                        end
                    end

                    if barkTimer >= nextBarkInterval then
                        -- A group may have formed since the last radiant probe.
                        -- Check once more at the bark boundary so an available
                        -- conversation cannot be displaced by an idle bark.
                        if not radiantFired then
                            local okRad, resRad = pcall(tryStartRadiantConversation)
                            if okRad and resRad then
                                radiantTimer = 0
                                nextRadiantInterval = 10 + math.random(0, 8)
                                barkTimer = 0
                                radiantFired = true
                            end
                        end

                        if not radiantFired then
                            barkTimer = 0
                            nextBarkInterval = 16 + math.random(0, 12)
                            pcall(tryTriggerAmbientBark)
                        end
                    end
                else
                    radiantTimer = 0
                    barkTimer = 0
                end
            else
                radiantTimer = 0
            end
        end,
        onKeyPress = function(key)
            pcall(function() inputGuard.onKeyPress(key) end)
            -- "* Chat *" bar open: keys that reach Lua did not go into its text box; type them there.
            local chatTyped = false
            pcall(function() chatTyped = dialogueChat.onKeyPress(key) end)
            if chatTyped then return end
            -- While the typing box is open, Enter sends it and every other key is left to the box.
            if handleTypingKey(key) then return end
            local curUIMode = nil
            pcall(function() if UI.getMode then curUIMode = UI.getMode() end end)
            if curUIMode ~= nil then return end

            local hk = {
                HOTKEY_TALK = "k",
                MICROPHONE_HOTKEY = "v",
                HOTKEY_LISTEN = "l",
                HOTKEY_DESCRIBE = "o",
                HOTKEY_ACCEPT = "y",
                HOTKEY_DECLINE = "n",
                HOTKEY_TYPE = "enter",
            }
            pcall(function()
                local vfs = require('openmw.vfs')
                local f = vfs.open("scripts/sentient_morrowind/config/hotkeys.json")
                if f then
                    local raw = f:read("*all")
                    f:close()
                    local dec = sentIPC.decodeJSON(raw)
                    if type(dec) == "table" then
                        for k, v in pairs(dec) do
                            if type(v) == "string" and #v > 0 then
                                if v:upper() == "ENTER" then
                                    hk[k] = "enter"
                                else
                                    hk[k] = v:sub(1, 1):lower()
                                end
                            end
                        end
                    end
                end
            end)

            local sym  = key.symbol and key.symbol:lower() or ""
            local code = key.code
            local function isKey(kConst, kSym)
                return (kConst and code == kConst) or (kSym and kSym ~= "" and sym == kSym)
            end

            -- Typing box hotkey (default Enter). Ignored right after the box closes, so the Enter
            -- that sent a message doesn't immediately reopen it.
            local typeIsEnter = (hk.HOTKEY_TYPE == "enter")
            if isKey(typeIsEnter and input.KEY.Enter or nil, (not typeIsEnter) and hk.HOTKEY_TYPE or nil) then
                if gameplayCfg.text_input_enabled and (core.getRealTime() - typingClosedAt) > 0.35 then
                    openTypingBox()
                end
                return
            end

            SX.hotkeys = hk
            if isKey(input.KEY.K, hk.HOTKEY_TALK) then
                SX.forceTalk()
                return
            end

            if isKey(input.KEY.F7, "f7") or isKey(input.KEY.V, hk.MICROPHONE_HOTKEY) then
                if sendMicrophoneToggle then sendMicrophoneToggle() end
                return
            end

            if isKey(input.KEY.F8, "f8") or isKey(input.KEY.L, hk.HOTKEY_LISTEN) then
                SX.toggleAmbient()
                return
            end

            if isKey(input.KEY.O, hk.HOTKEY_DESCRIBE) then
                SX.playerSpeak()
                return
            end

            if isKey(input.KEY.Y, hk.HOTKEY_ACCEPT) then
                handleAcceptOrGive()
                return
            end

            if isKey(input.KEY.N, hk.HOTKEY_DECLINE) then
                handleRefuseOrDecline()
                return
            end
        end,
    },
    eventHandlers = {
        Sentient_TradeResult = handleTradeResult,
        UiModeChanged = function(data)
            pcall(function() dialogueChat.onUiModeChanged(data) end)
            pcall(function() inputGuard.onUiModeChanged(data) end)
            pcall(function() handleUiModeChanged(data) end)
            pcall(function() onTypingUiModeChanged(data) end)
        end,
        DialogueResponse = function(e)
            local handled = false
            pcall(function() handled = dialogueChat.onDialogueResponse(e) end)
            if not handled then
                pcall(function() handleDialogueResponse(e) end)
            end
        end,
    },
}
