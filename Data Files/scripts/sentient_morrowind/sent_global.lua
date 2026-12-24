-- Sentient Morrowind Global Engine Handler for OpenMW 0.51
local world = require('openmw.world')
local types = require('openmw.types')
local core  = require('openmw.core')
local I     = require('openmw.interfaces')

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

local function isProtectedQuestItem(recId)
    if not recId or recId == "" then return false end
    local lower = recId:lower():match("^%s*(.-)%s*$")
    if PROTECTED_QUEST_ITEMS[lower] then return true end
    if lower:sub(1, 6) == "bk_a1_" or lower:sub(1, 6) == "bk_a2_" then return true end
    if lower:sub(1, 6) == "index_" or lower:sub(1, 11) == "key_chargen" then return true end
    return false
end

-- A transfer is never an item-creation or destruction command. Validate the entire
-- proposal before mutation and acknowledge only native count deltas.
local completedTransfers = {}

local function transferInventory(data, direction)
    data = type(data) == "table" and data or {}
    local player = world.players and world.players[1]
    local nonce = data.nonce
    if not player or type(nonce) ~= "string" or nonce == "" or #nonce > 128 then
        print("[SENTIENT GLOBAL ERROR] Trade missing valid player or transaction nonce")
        return
    end
    if completedTransfers[nonce] then
        print("[SENTIENT GLOBAL ERROR] Duplicate trade transaction rejected")
        return
    end
    completedTransfers[nonce] = true
    local receipts = {}
    local ok, err = pcall(function()
        local source, target = data.source, data.target
        if not source or not target or source == target or not source:isValid() or not target:isValid()
            or types.Actor.isDead(source) or types.Actor.isDead(target) then
            error("missing, stale, dead or identical actor")
        end
        if (direction == "npc_to_player" and target ~= player)
            or (direction == "player_to_npc" and source ~= player) then error("invalid direction") end
        if not source.cell or not source.cell:isInSameSpace(target)
            or (source.position - target.position):length() > 300 then error("actor not within trade range") end
        local sourceInv, targetInv = types.Actor.inventory(source), types.Actor.inventory(target)
        if not sourceInv or not targetInv then error("inventory unavailable") end
        if type(data.items) ~= "table" or #data.items == 0 or #data.items > 32 then error("invalid item list") end
        local seen = {}
        local prepared = {}
        for _, it in ipairs(data.items) do
            if type(it) ~= "table" or type(it.id) ~= "string" then error("invalid item") end
            local id = it.id:lower():match("^%s*(.-)%s*$")
            local n = it.count
            if id == "" or isProtectedQuestItem(id) or seen[id] then error("protected, duplicate or empty item") end
            if type(n) ~= "number" or n ~= math.floor(n) or n < 1 or n > 100000 then error("invalid quantity") end
            seen[id] = true
            if sourceInv:countOf(id) < n then error("insufficient stock: " .. id) end
            table.insert(prepared, { id = id, count = n, name = it.name or id })
        end
        for _, item in ipairs(prepared) do
            local beforeSource = sourceInv:countOf(item.id)
            local beforeTarget = targetInv:countOf(item.id)
            local remaining = item.count
            -- Snapshot native stack references, then transfer exact units from each.
            local stacks = sourceInv:findAll(item.id)
            for _, stack in ipairs(stacks) do
                if remaining == 0 then break end
                local amount = math.min(remaining, stack.count)
                if amount > 0 then
                    local moving = amount < stack.count and stack:split(amount) or stack
                    moving:moveInto(targetInv)
                    remaining = remaining - amount
                end
            end
            if remaining ~= 0 or beforeSource - sourceInv:countOf(item.id) ~= item.count
                or targetInv:countOf(item.id) - beforeTarget ~= item.count then
                error("inventory delta not confirmed: " .. item.id)
            end
            table.insert(receipts, item)
        end
    end)
    if not ok then print("[SENTIENT GLOBAL ERROR] Trade not fully confirmed: " .. tostring(err)) end
    player:sendEvent("Sentient_TradeResult", {
        nonce = nonce, direction = direction, items = receipts,
        success = ok, reason = ok and "" or tostring(err),
    })
end

return {
    engineHandlers = {
        onLoad = function() completedTransfers = {} end,
    },
    eventHandlers = {
        Sentient_GiveItem = function(data)
            transferInventory(data, "npc_to_player")
        end,
        Sentient_TakeItem = function(data)
            transferInventory(data, "player_to_npc")
        end,

        Sentient_SayVoice = function(data)
            local target = data and data.target
            local file = data and data.file
            if not target or not file or file == "" then
                print("[SENTIENT PLAYBACK ERROR] 3D voice event missing target or file.")
                return
            end
            local ok, err = pcall(function() core.sound.say(file, target) end)
            if not ok then
                print("[SENTIENT PLAYBACK ERROR] 3D voice " .. tostring(file) .. ": " .. tostring(err))
            end
        end,

        Sentient_StopVoice = function(data)
            local target = data and data.target
            if target and core and core.sound and core.sound.stopSay then
                pcall(function()
                    core.sound.stopSay(target)
                end)
            end
        end,

        Sentient_StageConversation = function(data)
            if not data or type(data.participants) ~= "table" then return end
            local speaker     = data.speaker
            local player      = data.player or (world.players and world.players[1])
            local duration    = tonumber(data.duration) or 4.5
            local isEavesdrop = data.isEavesdrop == true
            if player then
                for _, other in ipairs(world.activeActors) do
                    if other ~= player and other.cell == player.cell
                        and (other.position - player.position):length() < 3000 then
                        local ok, err = pcall(function()
                            other:sendEvent("Sentient_ChatterMute", { seconds = duration + 2 })
                        end)
                        if not ok then
                            print("[SENTIENT_GLOBAL CHATTER] could not mute '" .. tostring(other.recordId) .. "': " .. tostring(err))
                        end
                    end
                end
            end
            -- Overheard / radiant scenes: partners standing apart walk over to the first participant
            -- (AI Travel), then hold and talk; they walk back to their posts when the scene unstages.
            if isEavesdrop then
                local anchor = nil
                for _, a in ipairs(data.participants) do
                    if a and a ~= player then anchor = a break end
                end
                if anchor then
                    local idx = 0
                    for _, actor in ipairs(data.participants) do
                        if actor and actor ~= player and actor ~= anchor and actor.cell == anchor.cell then
                            local gap = actor.position - anchor.position
                            local dist = gap:length()
                            if dist > 220 then
                                idx = idx + 1
                                local dest = anchor.position + gap * (95 / dist)
                                local ok, err = pcall(function()
                                    actor:sendEvent("Sentient_MeetAt", { dest = dest, anchor = anchor })
                                end)
                                if not ok then
                                    print("[SENTIENT_GLOBAL MEET] could not send walk-over to '" .. tostring(actor.recordId) .. "': " .. tostring(err))
                                end
                            end
                        end
                    end
                end
            end
            for _, actor in ipairs(data.participants) do
                if actor and actor ~= player then
                    pcall(function()
                        local lookAt = speaker
                        if isEavesdrop and lookAt == player then
                            lookAt = nil
                        end
                        if (not lookAt) or (lookAt == actor) then
                            for _, other in ipairs(data.participants) do
                                if other and other ~= actor and ((not isEavesdrop) or other ~= player) then
                                    lookAt = other
                                    break
                                end
                            end
                            if (not isEavesdrop) and ((not lookAt) or (lookAt == actor)) then
                                lookAt = player
                            end
                        end
                        actor:sendEvent("Sentient_StageActor", {
                            lookTarget = lookAt,
                            duration   = duration,
                        })
                    end)
                end
            end
        end,

        Sentient_UnstageConversation = function(data)
            if not data or type(data.participants) ~= "table" then return end
            for _, other in ipairs(world.activeActors) do
                local ok, err = pcall(function() other:sendEvent("Sentient_ChatterMute", { seconds = 0 }) end)
                if not ok then
                    print("[SENTIENT_GLOBAL CHATTER] could not restore '" .. tostring(other.recordId) .. "': " .. tostring(err))
                end
            end
            for _, actor in ipairs(data.participants) do
                if actor then
                    pcall(function()
                        actor:sendEvent("Sentient_UnstageActor", {})
                        actor:sendEvent("Sentient_ReturnHome", {})
                    end)
                end
            end
        end,

        Sentient_ExecuteAction = function(data)
            if not data or not data.action then return end
            local npc    = data.target
            local player = data.player or (world.players and world.players[1])
            local act    = tostring(data.action):lower()
            local val    = tonumber(data.value) or 0

            if act == "disposition" and npc and player then
                pcall(function()
                    if types.NPC and types.NPC.modifyBaseDisposition and types.NPC.objectIsInstance(npc) then
                        types.NPC.modifyBaseDisposition(npc, player, val)
                        print(string.format("[SENTIENT_GLOBAL ACTION] Modified disposition of '%s' by %d", tostring(npc.recordId), val))
                    end
                end)
            elseif act == "ai_follow" and npc and player then
                pcall(function()
                    npc:sendEvent("Sentient_UnstageActor", {})
                    npc:sendEvent("StartAIPackage", { type = "Follow", target = player, cancelOther = true })
                    print(string.format("[SENTIENT_GLOBAL ACTION] Started AI Follow on '%s'", tostring(npc.recordId)))
                end)
            elseif act == "ai_stop_follow" and npc then
                pcall(function()
                    npc:sendEvent("RemoveAIPackages", "Follow")
                    npc:sendEvent("StartAIPackage", { type = "Wander", distance = 256, duration = 12, isRepeat = true, cancelOther = false })
                    print(string.format("[SENTIENT_GLOBAL ACTION] Stopped AI Follow on '%s'", tostring(npc.recordId)))
                end)
            elseif act == "ai_flee" and npc then
                pcall(function()
                    npc:sendEvent("Sentient_UnstageActor", {})
                    npc:sendEvent("RemoveAIPackages", "Combat")
                    -- Run AWAY from the player (a wander package used to keep them pacing nearby).
                    local dest = nil
                    if player then
                        local away = npc.position - player.position
                        local len = math.max(1, away:length())
                        dest = npc.position + away * (1600 / len)
                    end
                    if dest then
                        npc:sendEvent("StartAIPackage", { type = "Travel", destPosition = dest, cancelOther = true })
                    else
                        npc:sendEvent("StartAIPackage", { type = "Wander", distance = 1200, duration = 2, isRepeat = false, cancelOther = true })
                    end
                    print(string.format("[SENTIENT_GLOBAL ACTION] Started AI Flee/Retreat on '%s'", tostring(npc.recordId)))
                end)
            elseif act == "guide_to_actor" and npc and player and data.destination then
                pcall(function()
                    local dest = data.destination
                    if dest.cell ~= npc.cell or (dest.position - player.position):length() > 650
                        or (npc.position - player.position):length() > 500 then return end
                    npc:sendEvent("Sentient_UnstageActor", {})
                    npc:sendEvent("StartAIPackage", { type = "Travel", destPosition = dest.position, cancelOther = false })
                end)
            elseif act == "ai_combat" and npc and player then
                pcall(function()
                    npc:sendEvent("Sentient_UnstageActor", {})
                    npc:sendEvent("StartAIPackage", { type = "Combat", target = player, cancelOther = true })
                    print(string.format("[SENTIENT_GLOBAL ACTION] Started AI Combat on '%s'", tostring(npc.recordId)))
                end)
            elseif act == "crime" and player then
                local bounty = math.max(5, val > 0 and val or 25)
                pcall(function()
                    if I and I.Crimes and I.Crimes.commitCrime and types.Player and types.Player.OFFENSE_TYPE then
                        I.Crimes.commitCrime(player, {
                            type        = types.Player.OFFENSE_TYPE.Theft,
                            arg         = bounty,
                            victim      = (npc and types.NPC.objectIsInstance(npc)) and npc or nil,
                            victimAware = true,
                        })
                    elseif types.Player and types.Player.getCrimeLevel and types.Player.setCrimeLevel then
                        local cur = types.Player.getCrimeLevel(player) or 0
                        types.Player.setCrimeLevel(player, cur + bounty)
                    end
                    print(string.format("[SENTIENT_GLOBAL ACTION] Triggered crime/bounty +%d", bounty))
                end)
            elseif act == "create_note" and player then
                local title = tostring(data.title or "Written Note")
                local body  = tostring(data.text or "")
                pcall(function()
                    if types.Book and types.Book.createRecordDraft and world.createRecord then
                        local html = string.format(
                            '<DIV ALIGN="CENTER"><FONT COLOR="000000" SIZE="3" FACE="Magic Cards">%s<BR><BR></DIV>'
                            .. '<DIV ALIGN="LEFT"><FONT COLOR="000000" SIZE="3" FACE="Magic Cards">%s<BR></DIV>',
                            title, body:gsub("\n", "<BR>")
                        )
                        local draft = types.Book.createRecordDraft({
                            name     = title,
                            text     = html,
                            model    = "m\\Text_Note_01.nif",
                            icon     = "m\\Tx_note_01.tga",
                            weight   = 0.2,
                            value    = 5,
                            isScroll = true,
                        })
                        local rec = world.createRecord(draft)
                        local obj = world.createObject(rec.id, 1)
                        local inv = types.Actor.inventory(player)
                        if inv then obj:moveInto(inv) end
                        print(string.format("[SENTIENT_GLOBAL ACTION] Created physical AI note '%s' (%s)", title, tostring(rec.id)))
                    end
                end)
            elseif act == "teach_spell" and player and data.spell_id then
                local spellId = tostring(data.spell_id):lower()
                pcall(function()
                    if types.Actor and types.Actor.spells then
                        types.Actor.spells(player):add(spellId)
                        print(string.format("[SENTIENT_GLOBAL ACTION] Taught spell '%s' to player", spellId))
                    end
                end)
            elseif act == "faction_join" and player and data.faction_id then
                local facId = tostring(data.faction_id):lower()
                pcall(function()
                    if types.NPC and types.NPC.joinFaction then
                        types.NPC.joinFaction(player, facId)
                        print(string.format("[SENTIENT_GLOBAL ACTION] Player joined faction '%s'", facId))
                    end
                end)
            elseif act == "faction_promote" and player and data.faction_id then
                local facId = tostring(data.faction_id):lower()
                pcall(function()
                    if types.NPC and types.NPC.modifyFactionRank then
                        types.NPC.modifyFactionRank(player, facId, 1)
                        print(string.format("[SENTIENT_GLOBAL ACTION] Player promoted in faction '%s'", facId))
                    end
                end)
            end
        end,
    }
}

