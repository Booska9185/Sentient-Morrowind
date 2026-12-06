-- Sentient Morrowind Serializer & Targeting Module for OpenMW 0.51
local self   = require('openmw.self')
local types  = require('openmw.types')
local nearby = require('openmw.nearby')
local camera = require('openmw.camera')
local util   = require('openmw.util')

local serialize = {}

function serialize.getNPCName(actor)
    if not actor then return "Narrator" end
    local name = nil
    pcall(function()
        if actor.type == types.NPC and types.NPC.record then
            local r = types.NPC.record(actor)
            if r and r.name then name = r.name end
        elseif actor.type == types.Creature and types.Creature.record then
            local r = types.Creature.record(actor)
            if r and r.name then name = r.name end
        end
        if not name and actor.recordId then
            name = actor.recordId
        end
    end)
    return name or "Unknown"
end

function serialize.getNPCDisposition(actor)
    if not actor then return nil end
    local ok, disp = pcall(function()
        if types.NPC and types.NPC.getDisposition then
            return types.NPC.getDisposition(actor, self)
        end
        if types.NPC.stats and types.NPC.stats.disposition then
            return types.NPC.stats.disposition(actor):current()
        end
        return nil
    end)
    if ok and disp then return math.floor(disp) end
    return nil
end

local core   = require('openmw.core')

local TAMRIEL_MONTHS = {
    "Morning Star", "Sun's Dawn", "First Seed", "Rain's Hand",
    "Second Seed", "Mid Year", "Sun's Height", "Last Seed",
    "Hearthfire", "Frostfall", "Sun's Dusk", "Evening Star"
}

local SKILL_PRETTY_NAMES = {
    block = "Block", armorer = "Armorer", mediumarmor = "Medium Armor",
    heavyarmor = "Heavy Armor", bluntweapon = "Blunt Weapon", longblade = "Long Blade",
    axe = "Axe", spear = "Spear", athletics = "Athletics",
    enchant = "Enchant", destruction = "Destruction", alteration = "Alteration",
    illusion = "Illusion", conjuration = "Conjuration", mysticism = "Mysticism",
    restoration = "Restoration", alchemy = "Alchemy", unarmored = "Unarmored",
    security = "Security", sneak = "Sneak", acrobatics = "Acrobatics",
    lightarmor = "Light Armor", shortblade = "Short Blade", marksman = "Marksman",
    mercantile = "Mercantile", speechcraft = "Speechcraft", handtohand = "Hand-to-Hand",
}

local SKILL_ORDER = {
    "block", "armorer", "mediumarmor", "heavyarmor", "bluntweapon", "longblade", "axe", "spear", "athletics",
    "enchant", "destruction", "alteration", "illusion", "conjuration", "mysticism", "restoration", "alchemy", "unarmored",
    "security", "sneak", "acrobatics", "lightarmor", "shortblade", "marksman", "mercantile", "speechcraft", "handtohand"
}

local ATTR_ORDER = { "strength", "intelligence", "willpower", "agility", "speed", "endurance", "personality", "luck" }

function serialize.getRaceName(raceId)
    if not raceId or raceId == "" then return "Unknown" end
    local resolved = nil
    pcall(function()
        if types.NPC and types.NPC.races then
            if types.NPC.races.record then
                local r = types.NPC.races.record(raceId)
                if r and r.name and r.name ~= "" then resolved = r.name end
            end
            if not resolved and types.NPC.races.records then
                local r = types.NPC.races.records[raceId]
                if r and r.name and r.name ~= "" then resolved = r.name end
            end
        end
    end)
    if resolved and resolved ~= "" then return resolved end
    local clean = tostring(raceId):gsub("_", " ")
    return clean:gsub("(%a)([%w']*)", function(a, b) return a:upper() .. b:lower() end)
end

function serialize.getActorLevel(actor, fallbackRec)
    local lvl = nil
    pcall(function()
        if actor and types.Actor and types.Actor.stats and types.Actor.stats.level then
            local st = types.Actor.stats.level(actor)
            if st and st.current then lvl = math.floor(st.current) end
        end
    end)
    if lvl and lvl > 0 then return lvl end
    if fallbackRec and fallbackRec.level then return math.floor(fallbackRec.level) end
    return 1
end

function serialize.getActorReputation(actor)
    local rep = 0
    pcall(function()
        if actor and types.NPC and types.NPC.stats and types.NPC.stats.reputation then
            local st = types.NPC.stats.reputation(actor)
            if st and st.current ~= nil then rep = math.floor(st.current) end
        end
    end)
    return rep
end

function serialize.getActorVitals(actor)
    local health  = { current = 100, base = 100 }
    local magicka = { current = 100, base = 100 }
    local fatigue = { current = 100, base = 100 }
    pcall(function()
        if actor and types.Actor.stats and types.Actor.stats.dynamic then
            local dyn = types.Actor.stats.dynamic
            if dyn.health then
                local h = dyn.health(actor)
                if h then health = { current = math.floor(h.current or 0), base = math.floor(h.base or 0) } end
            end
            if dyn.magicka then
                local m = dyn.magicka(actor)
                if m then magicka = { current = math.floor(m.current or 0), base = math.floor(m.base or 0) } end
            end
            if dyn.fatigue then
                local f = dyn.fatigue(actor)
                if f then fatigue = { current = math.floor(f.current or 0), base = math.floor(f.base or 0) } end
            end
        end
    end)
    return health, magicka, fatigue
end

function serialize.getActorAttributes(actor)
    local attrs = {}
    pcall(function()
        local att = actor and types.Actor.stats and types.Actor.stats.attributes
        if att then
            for _, a in ipairs(ATTR_ORDER) do
                if att[a] then
                    local stat = att[a](actor)
                    if stat then
                        attrs[a:sub(1,1):upper() .. a:sub(2)] = math.floor(stat.modified or stat.base or stat.current or 50)
                    end
                end
            end
        end
    end)
    return attrs
end

function serialize.getActorSkills(actor)
    local skills = {}
    pcall(function()
        local sk = actor and types.NPC and types.NPC.stats and types.NPC.stats.skills
        if sk then
            for _, s in ipairs(SKILL_ORDER) do
                pcall(function()
                    if sk[s] then
                        local stat = sk[s](actor)
                        if stat then
                            local val = math.floor(stat.modified or stat.base or stat.current or 15)
                            skills[SKILL_PRETTY_NAMES[s] or (s:sub(1,1):upper() .. s:sub(2))] = val
                        end
                    end
                end)
            end
        end
    end)
    return skills
end

function serialize.getWeather()
    local weatherName = nil
    pcall(function()
        if self.cell and (not self.cell.isExterior) then
            local isQuasi = false
            pcall(function()
                if self.cell.hasTag then isQuasi = self.cell:hasTag("QuasiExterior") end
            end)
            if not isQuasi then
                weatherName = "Indoors"
                return
            end
        end
        if core.weather and core.weather.getCurrent and self.cell then
            local w = core.weather.getCurrent(self.cell)
            if w then
                weatherName = w.name or w.recordId
            end
        end
    end)
    return weatherName or "Unknown"
end

function serialize.getGameTimeInfo()
    local formatted = nil
    pcall(function()
        local okCal, calendar = pcall(require, 'openmw_aux.calendar')
        if okCal and calendar and calendar.formatGameTime then
            local t = calendar.formatGameTime('*t')
            if type(t) == "table" and t.hour ~= nil then
                local hr = math.floor(t.hour or 0)
                local mn = math.floor(t.min or 0)
                local day = math.floor(t.day or 16)
                local monIdx = math.floor(t.month or 8)
                local yr = math.floor(t.year or 427)
                local monName = TAMRIEL_MONTHS[monIdx] or ("Month " .. tostring(monIdx))
                local period = "Night"
                if hr >= 5 and hr < 8 then period = "Dawn"
                elseif hr >= 8 and hr < 12 then period = "Morning"
                elseif hr >= 12 and hr < 17 then period = "Afternoon"
                elseif hr >= 17 and hr < 21 then period = "Evening"
                end
                formatted = string.format("%02d:%02d, %d %s, 3E %d (%s)", hr, mn, day, monName, yr, period)
            end
        end
    end)
    if not formatted then
        pcall(function()
            local gt = core.getGameTime() or 0
            local secOfDay = gt % 86400
            local hr = math.floor(secOfDay / 3600)
            local mn = math.floor((secOfDay % 3600) / 60)
            local period = (hr >= 5 and hr < 8) and "Dawn" or (hr >= 8 and hr < 12) and "Morning"
                or (hr >= 12 and hr < 17) and "Afternoon" or (hr >= 17 and hr < 21) and "Evening" or "Night"
            formatted = string.format("%02d:%02d (%s)", hr, mn, period)
        end)
    end
    return formatted or "Unknown"
end

function serialize.getActorFactions(actor)
    local factions = {}
    if not actor then return factions end
    pcall(function()
        if types.NPC and types.NPC.getFactions then
            local fIds = types.NPC.getFactions(actor)
            if fIds then
                for _, fId in ipairs(fIds) do
                    local fIdStr = tostring(fId)
                    local fName = fIdStr
                    local rank = 0
                    local rankName = nil
                    local fRep = 0
                    pcall(function()
                        if types.NPC.getFactionRank then
                            rank = types.NPC.getFactionRank(actor, fId) or 0
                        end
                    end)
                    pcall(function()
                        if types.NPC.getFactionReputation then
                            fRep = types.NPC.getFactionReputation(actor, fId) or 0
                        end
                    end)
                    pcall(function()
                        local fRec = core.factions and core.factions.records and core.factions.records[fId]
                        if fRec then
                            if fRec.name and fRec.name ~= "" then fName = fRec.name end
                            if rank > 0 and fRec.ranks and fRec.ranks[rank] and fRec.ranks[rank].name then
                                rankName = fRec.ranks[rank].name
                            end
                        end
                    end)
                    local entry = {
                        id = fIdStr,
                        name = fName,
                        rank = rank,
                        reputation = fRep,
                    }
                    if rankName and rankName ~= "" then
                        entry.rank_name = rankName
                    end
                    table.insert(factions, entry)
                end
            end
        end
    end)
    return factions
end

function serialize.getClassName(classId, fallback)
    local defFallback = fallback or "Adventurer"
    if not classId or classId == "" then return defFallback end
    local resolvedName = nil
    pcall(function()
        if types.NPC.classes then
            if types.NPC.classes.record then
                local cRec = types.NPC.classes.record(classId)
                if cRec and cRec.name and cRec.name ~= "" then
                    resolvedName = cRec.name
                end
            end
            if not resolvedName and types.NPC.classes.records then
                local cRec = types.NPC.classes.records[classId]
                if cRec and cRec.name and cRec.name ~= "" then
                    resolvedName = cRec.name
                end
            end
        end
    end)
    if not resolvedName or resolvedName == "" then
        resolvedName = classId
    end
    if resolvedName:find("^[Gg]enerated:") then
        return defFallback
    end
    return resolvedName
end

function serialize.getItemDisplayName(itemOrId)
    if not itemOrId then return "item" end
    local id = (type(itemOrId) == "table" and itemOrId.id) or tostring(itemOrId)
    local explicitName = (type(itemOrId) == "table" and itemOrId.name)
    if explicitName and explicitName ~= "" and explicitName ~= id then
        return explicitName
    end
    if id:lower() == "gold_001" or id:lower() == "gold" then
        return "Gold"
    end
    -- Try OpenMW type records
    local itemTypes = {
        types.Miscellaneous, types.Weapon, types.Armor, types.Clothing,
        types.Potion, types.Ingredient, types.Book, types.Apparatus,
        types.Lockpick, types.Probe, types.Repair, types.Light
    }
    for _, itType in ipairs(itemTypes) do
        local ok, r = pcall(function() return itType.record(id) end)
        if ok and r and r.name and r.name ~= "" then
            return r.name
        end
    end
    -- Formatted fallback: clean underscores and title-case words
    local clean = id:gsub("_", " ")
    return clean:gsub("(%a)([%w_']*)", function(first, rest) return first:upper() .. rest:lower() end)
end

function serialize.getGender(rec)
    if not rec then return "male" end
    -- In OpenMW Lua, NpcRecord and PlayerRecord use boolean isMale
    if rec.isMale == false then return "female" end
    if rec.isMale == true then return "male" end
    if rec.isFemale == true or rec.female == true then return "female" end
    local g = tostring(rec.gender or ""):lower()
    if g == "female" or g == "f" then return "female" end
    local h = tostring(rec.head or rec.model or ""):lower()
    if h:find("_f_") or h:find("[/\\]f[/\\]") or h:find("female") then return "female" end
    return "male"
end

function serialize.getPlayerData()
    local ok, rec = pcall(function() return types.Player.record(self) end)
    local rawClass = (ok and rec and rec.class) or "Adventurer"
    local className = serialize.getClassName(rawClass, "Adventurer")
    return {
        name   = (ok and rec and rec.name) or "Traveler",
        race   = serialize.getRaceName(ok and rec and rec.race),
        gender = (ok and rec and serialize.getGender(rec)) or "male",
        class  = className,
        level  = serialize.getActorLevel(self, ok and rec or nil),
    }
end

-- Optional player sensory telemetry.  Every signal is best-effort because
-- OpenMW exposes different pieces of camera/actor state in local scripts.
-- Keep the availability/source markers explicit so the daemon never treats a
-- missing API value as a negative observation.
function serialize.getPlayerTelemetry()
    local telemetry = {
        position = nil,
        facing = nil,
        water = {
            available = false,
            has_water = nil,
            level = nil,
            is_swimming = nil,
            submerged = nil,
            source = "openmw_cell_actor",
        },
        raycast = {
            available = false,
            hit = nil,
            target_id = nil,
            target_name = nil,
            source = "openmw_focus_raycast",
        },
    }

    pcall(function()
        if self.position then
            telemetry.position = {
                x = self.position.x,
                y = self.position.y,
                z = self.position.z,
            }
        end
    end)

    pcall(function()
        if self.rotation then
            local forward = self.rotation:apply(util.vector3(0, 1, 0))
            telemetry.facing = {
                yaw = self.rotation:getYaw(),
                pitch = self.rotation:getPitch(),
                vector = { x = forward.x, y = forward.y, z = forward.z },
                source = "openmw_player_rotation",
            }
        end
    end)

    pcall(function()
        if self.cell then
            telemetry.water.available = true
            telemetry.water.has_water = self.cell.hasWater == true
            telemetry.water.level = self.cell.waterLevel
        end
    end)
    pcall(function()
        if types.Actor and types.Actor.isSwimming then
            telemetry.water.available = true
            telemetry.water.is_swimming = types.Actor.isSwimming(self) == true
        end
    end)

    local focusRay = nil
    pcall(function()
        if camera and camera.getFocusRay then
            focusRay = camera.getFocusRay()
        end
    end)
    if not focusRay then
        pcall(function()
            local eyePos = camera.getPosition and camera.getPosition() or (self.position + util.vector3(0, 0, 110))
            local lookDir = camera.viewportToWorldVector and camera.viewportToWorldVector(util.vector2(0.5, 0.5))
                or self.rotation:apply(util.vector3(0, 1, 0))
            focusRay = nearby.castRay(eyePos, eyePos + (lookDir * 450), { ignore = self })
        end)
    end
    if focusRay then
        telemetry.raycast.available = true
        telemetry.raycast.hit = focusRay.hit == true
        pcall(function()
            local hit = focusRay.hitObject
            if hit then
                telemetry.raycast.target_id = hit.recordId
                telemetry.raycast.target_name = serialize.getObjectName(hit)
            end
        end)
    end
    return telemetry
end

local storage = require('openmw.storage')
local saveStorage = storage.playerSection('SentientSaveMapping')
pcall(function()
    saveStorage:set('activeSaveID', nil)
    saveStorage:set('isSavePointFrozen', nil)
end)

local currentLoadedSaveID = nil
local activeSessionID = nil
local lastPlayerName = nil
local saveSeqCounter = 0

function serialize.onLoadGame(data)
    activeSessionID = nil
    if data and type(data) == "table" and data.saveID and type(data.saveID) == "string" and data.saveID ~= "" then
        currentLoadedSaveID = data.saveID
    else
        currentLoadedSaveID = nil
    end
end

function serialize.resetActiveSession()
    activeSessionID = nil
end

function serialize.getGameWorldID()
    local pData = serialize.getPlayerData()
    local safeName = pData.name:gsub("%s+", "_"):gsub("[^%w_]", "")
    if safeName == "" then safeName = "Traveler" end

    if lastPlayerName and lastPlayerName ~= safeName then
        activeSessionID = nil
        currentLoadedSaveID = nil
    end
    lastPlayerName = safeName

    local parentSaveID = currentLoadedSaveID
    if parentSaveID and not parentSaveID:find("^world_" .. safeName) then
        parentSaveID = nil
        currentLoadedSaveID = nil
    end

    if not activeSessionID then
        saveSeqCounter = saveSeqCounter + 1
        local now = tostring(os.time())
        local baseID = parentSaveID or ("world_" .. safeName .. "_" .. now)
        activeSessionID = baseID .. "_session_" .. now .. "_" .. tostring(saveSeqCounter)
    end

    return activeSessionID, parentSaveID
end

function serialize.onSaveGame()
    local pData = serialize.getPlayerData()
    local safeName = pData.name:gsub("%s+", "_"):gsub("[^%w_]", "")
    if safeName == "" then safeName = "Traveler" end

    saveSeqCounter = saveSeqCounter + 1
    local now = tostring(os.time())
    local prevSessionID = activeSessionID or serialize.getGameWorldID()
    local frozenSaveID = "world_" .. safeName .. "_" .. now .. "_" .. tostring(saveSeqCounter)
    
    currentLoadedSaveID = frozenSaveID
    activeSessionID = frozenSaveID .. "_session_" .. now .. "_" .. tostring(saveSeqCounter)

    -- Wipe stale global storage keys so legacy cross-save contamination cannot occur
    pcall(function()
        saveStorage:set('activeSaveID', nil)
        saveStorage:set('isSavePointFrozen', nil)
    end)

    return frozenSaveID, prevSessionID, activeSessionID
end

function serialize.getActorInventory(actor)
    local invList = {}
    if not actor then return invList end
    pcall(function()
        local inv = types.Actor.inventory and types.Actor.inventory(actor)
        if inv and inv.getAll then
            local items = inv:getAll()
            for _, item in ipairs(items) do
                if item and item.recordId then
                    local recName = item.recordId
                    local cnt = item.count or 1
                    pcall(function()
                        if item.type and item.type.record then
                            local r = item.type.record(item)
                            if r and r.name then recName = r.name end
                        end
                    end)
                    if recName and recName ~= "" then
                        table.insert(invList, { id = item.recordId, name = recName, count = cnt })
                    end
                end
            end
        end
    end)
    return invList
end

function serialize.getActorMagic(actor)
    local powers = {}
    local passiveAbilities = {}
    local spells = {}

    if not actor then return powers, passiveAbilities, spells end

    pcall(function()
        local actorSpells = types.Actor.spells and types.Actor.spells(actor)
        if actorSpells then
            for _, spell in pairs(actorSpells) do
                local sId = nil
                local sName = nil
                local sCost = nil
                local sType = nil
                local rawEffects = nil

                if type(spell) == "string" then
                    sId = spell
                    sName = spell
                elseif spell and (spell.id or spell.name) then
                    sId = spell.id or spell.name
                    sName = spell.name or sId
                    sCost = spell.cost
                    sType = spell.type
                    rawEffects = spell.effects
                end

                if sId then
                    local spRec = nil
                    pcall(function()
                        if types.Spell and types.Spell.record then
                            spRec = types.Spell.record(sId)
                        end
                    end)
                    if not spRec then
                        pcall(function()
                            if core.magic and core.magic.spells and core.magic.spells.records then
                                spRec = core.magic.spells.records[sId]
                            end
                        end)
                    end
                    if spRec then
                        sName = spRec.name or sName
                        if sCost == nil then sCost = spRec.cost end
                        if sType == nil then sType = spRec.type end
                        if not rawEffects then rawEffects = spRec.effects end
                    end
                    sCost = sCost or 0

                    local isPower = false
                    local isAbility = false

                    pcall(function()
                        if core.magic and core.magic.SPELL_TYPE then
                            local ST = core.magic.SPELL_TYPE
                            if sType == ST.Power then isPower = true
                            elseif sType == ST.Ability then isAbility = true
                            end
                        end
                    end)
                    if not (isPower or isAbility) then
                        if sType == 5 or sType == "Power" or sType == "power" then isPower = true
                        elseif sType == 1 or sType == "Ability" or sType == "ability" then isAbility = true
                        elseif sCost == 0 and sType ~= 0 then isAbility = true
                        end
                    end

                    local effList = {}
                    pcall(function()
                        if rawEffects then
                            for _, eff in ipairs(rawEffects) do
                                local effName = eff.id or "Effect"
                                pcall(function()
                                    if core.magic and core.magic.effects and core.magic.effects.records then
                                        local r = core.magic.effects.records[eff.id]
                                        if r and r.name then effName = r.name end
                                    end
                                end)
                                local mag = ""
                                if eff.magnitudeMin and eff.magnitudeMax then
                                    if eff.magnitudeMin == eff.magnitudeMax then
                                        mag = " " .. tostring(eff.magnitudeMin) .. " pts"
                                    else
                                        mag = " " .. tostring(eff.magnitudeMin) .. "-" .. tostring(eff.magnitudeMax) .. " pts"
                                    end
                                end
                                -- Abilities are permanent: their stored duration (1) is not a time limit.
                                local dur = ((not isAbility) and eff.duration and eff.duration > 1) and (" for " .. tostring(eff.duration) .. "s") or ""
                                table.insert(effList, effName .. mag .. dur)
                            end
                        end
                    end)
                    local desc = #effList > 0 and table.concat(effList, ", ") or ""
                    local entry = { id = sId, name = sName, description = desc }

                    if isPower then
                        table.insert(powers, entry)
                    elseif isAbility then
                        table.insert(passiveAbilities, entry)
                    else
                        entry.cost = sCost
                        table.insert(spells, entry)
                    end
                end
            end
        end
    end)

    return powers, passiveAbilities, spells
end

local function formatCreatureTypeName(rawType)
    if rawType == 1 or rawType == "1" then return "Daedra" end
    if rawType == 2 or rawType == "2" then return "Undead" end
    if rawType == 3 or rawType == "3" then return "Humanoid" end
    if type(rawType) == "string" then
        local low = rawType:lower()
        if low:find("daedra", 1, true) then return "Daedra" end
        if low:find("undead", 1, true) then return "Undead" end
        if low:find("humanoid", 1, true) then return "Humanoid" end
    end
    return "Normal"
end

function serialize.serializeNPC(actor)
    if not actor then return nil end
    local health, magicka, fatigue = serialize.getActorVitals(actor)
    local attrs = serialize.getActorAttributes(actor)
    local cellName = nil
    pcall(function()
        if actor.cell then
            cellName = actor.cell.name
            if not cellName or cellName == "" then
                cellName = string.format("Cell (%d, %d)", actor.cell.gridX or 0, actor.cell.gridY or 0)
            end
        end
    end)
    if actor.type == types.Creature then
        local ok, rec = pcall(function() return types.Creature.record(actor) end)
        local cName = (ok and rec and rec.name) or actor.recordId or "Creature"
        local cType = formatCreatureTypeName(ok and rec and rec.type or nil)
        local cLevel = serialize.getActorLevel(actor, ok and rec or nil)
        local inv = serialize.getActorInventory(actor)
        local powers, passives, spells = serialize.getActorMagic(actor)
        return {
            id                = actor.recordId or "creature",
            instance_id       = tostring(actor.id or ""),
            name              = cName,
            race              = "Creature",
            gender            = "creature",
            class             = cType,
            level             = cLevel,
            entity_type       = "Creature",
            creature_type     = cType,
            cell              = cellName,
            disposition       = 50,
            health            = health,
            magicka           = magicka,
            fatigue           = fatigue,
            attributes        = attrs,
            powers            = #powers > 0 and powers or nil,
            passive_abilities = #passives > 0 and passives or nil,
            known_spells      = #spells > 0 and spells or nil,
            inventory         = inv,
        }
    end

    local ok, rec = pcall(function() return types.NPC.record(actor) end)
    if not ok or not rec then return nil end
    local disp = serialize.getNPCDisposition(actor)
    local inv = serialize.getActorInventory(actor)
    local factions = serialize.getActorFactions(actor)
    local factionSummary = "None"
    if #factions > 0 then
        local fp = {}
        for _, f in ipairs(factions) do
            if f.rank_name and f.rank_name ~= "" then
                table.insert(fp, tostring(f.name) .. " (" .. tostring(f.rank_name) .. ")")
            else
                table.insert(fp, tostring(f.name))
            end
        end
        factionSummary = table.concat(fp, ", ")
    end
    local rawClass = rec.class or "Commoner"
    local className = serialize.getClassName(rawClass, "Commoner")
    local powers, passives, spells = serialize.getActorMagic(actor)
    local skills = serialize.getActorSkills(actor)
    return {
        id                = actor.recordId or "unknown",
        instance_id       = tostring(actor.id or ""),
        name              = rec.name or "Unknown",
        race              = serialize.getRaceName(rec.race),
        gender            = serialize.getGender(rec),
        class             = className,
        faction           = factionSummary,
        factions          = #factions > 0 and factions or nil,
        level             = serialize.getActorLevel(actor, rec),
        entity_type       = "NPC",
        cell              = cellName,
        disposition       = disp,
        health            = health,
        magicka           = magicka,
        fatigue           = fatigue,
        attributes        = attrs,
        skills            = skills,
        powers            = #powers > 0 and powers or nil,
        passive_abilities = #passives > 0 and passives or nil,
        known_spells      = #spells > 0 and spells or nil,
        inventory         = inv,
    }
end

function serialize.getObjectName(ref)
    if not ref then return nil end
    local name = nil
    pcall(function()
        if ref.recordId then name = ref.recordId end
        if ref.type and ref.type.record then
            local r = ref.type.record(ref)
            if r and r.name then name = r.name end
        end
    end)
    return name
end

function serialize.getRaycastObject()
    local targetObj = nil
    pcall(function()
        local eyePos = self.position + util.vector3(0, 0, 110)
        local lookDir = self.rotation:apply(util.vector3(0, 1, 0))
        -- 1. Forward eye ray
        local res = nearby.castRay(eyePos, eyePos + (lookDir * 450), { ignore = self })
        if res and res.hitObject then
            targetObj = res.hitObject
            return
        end
        -- 2. Downward angled ray for floor chests, crates, urns, corpses
        local downDir = (lookDir - util.vector3(0, 0, 0.5)):normalize()
        local resDown = nearby.castRay(eyePos, eyePos + (downDir * 450), { ignore = self })
        if resDown and resDown.hitObject then
            targetObj = resDown.hitObject
            return
        end
        -- 3. Waist-level ray
        local waistPos = self.position + util.vector3(0, 0, 50)
        local resWaist = nearby.castRay(waistPos, waistPos + (downDir * 350), { ignore = self })
        if resWaist and resWaist.hitObject then
            targetObj = resWaist.hitObject
            return
        end
    end)
    return targetObj
end

function serialize.performEyeRaycast()
    local ok, res = pcall(function()
        local eyePos = nil
        local lookDir = nil

        -- Prefer true camera position and center crosshair vector
        pcall(function()
            if camera and camera.getPosition and camera.viewportToWorldVector then
                eyePos = camera.getPosition()
                lookDir = camera.viewportToWorldVector(util.vector2(0.5, 0.5))
            end
        end)

        if not eyePos or not lookDir then
            eyePos = self.position + util.vector3(0, 0, 110)
            lookDir = self.rotation:apply(util.vector3(0, 1, 0))
        end

        local rayEnd = eyePos + (lookDir * 450)

        -- 1. Direct raycast at crosshair
        local result = nearby.castRay(eyePos, rayEnd, { ignore = self })
        if result and result.hitObject and (result.hitObject.type == types.NPC or result.hitObject.type == types.Creature) then
            return result.hitObject
        end

        -- 2. Strict crosshairs focal check (must be aimed directly at actor, dot >= 0.96 within close range <= 350)
        local bestActor = nil
        local bestDist  = 999999
        for _, actor in ipairs(nearby.actors) do
            if actor ~= self and (actor.type == types.NPC or actor.type == types.Creature) then
                local toActor = (actor.position + util.vector3(0, 0, 70)) - eyePos
                local dist    = toActor:length()
                if dist <= 350 then
                    local dirTo = toActor:normalize()
                    local dot   = dirTo:dot(lookDir)
                    if dot >= 0.96 and dist < bestDist then
                        local losRay = nearby.castRay(eyePos, eyePos + (dirTo * dist), { ignore = self })
                        if losRay and (not losRay.hitObject or losRay.hitObject == actor) then
                            bestDist  = dist
                            bestActor = actor
                        end
                    end
                end
            end
        end
        return bestActor
    end)
    if ok then return res end
    return nil
end

serialize.getRaycastNPC = serialize.performEyeRaycast

function serialize.getPlayerEquipment()
    local equipped = {}
    pcall(function()
        local getEq = types.Actor.getEquipment or types.Actor.equipment
        if getEq then
            local eq = getEq(self)
            if eq then
                for slot, item in pairs(eq) do
                    if item and item.recordId then
                        local recName = item.recordId
                        pcall(function()
                            if item.type and item.type.record then
                                local r = item.type.record(item)
                                if r and r.name then recName = r.name end
                            end
                        end)
                        table.insert(equipped, { id = item.recordId, name = recName })
                    end
                end
            end
        end
    end)
    return equipped
end

function serialize.getAllInventoryItems()
    return serialize.getActorInventory(self)
end

function serialize.getPlayerInventory()
    local fullList = serialize.getAllInventoryItems()
    local capped = {}
    for i = 1, math.min(#fullList, 25) do
        table.insert(capped, fullList[i])
    end
    return capped
end

function serialize.getPlayerDataFull()
    local baseData = serialize.getPlayerData()
    local cellName = "Unknown Cell"
    pcall(function()
        if self.cell then
            cellName = self.cell.name
            if not cellName or cellName == "" then
                cellName = string.format("Cell (%d, %d)", self.cell.gridX or 0, self.cell.gridY or 0)
            end
        end
    end)

    local health, magicka, fatigue = serialize.getActorVitals(self)
    local attrs = serialize.getActorAttributes(self)
    local skills = serialize.getActorSkills(self)
    local powers, passives, spells = serialize.getActorMagic(self)
    local factions = serialize.getActorFactions(self)
    local bounty = 0
    pcall(function()
        if types.Player and types.Player.getCrimeLevel then
            bounty = math.floor(types.Player.getCrimeLevel(self) or 0)
        end
    end)
    local reputation = serialize.getActorReputation(self)
    local isSneaking = false
    pcall(function()
        isSneaking = (self.controls and self.controls.sneak == true) or false
    end)

    local regionName = ""
    pcall(function()
        local reg = self.cell and self.cell.region
        if reg and reg ~= "" then
            local rec = core.regions and core.regions.records and core.regions.records[reg]
            regionName = (rec and rec.name and rec.name ~= "" and rec.name) or tostring(reg)
        end
    end)

    return {
        name              = baseData.name,
        race              = baseData.race,
        gender            = baseData.gender,
        class             = baseData.class,
        level             = baseData.level,
        cell              = cellName,
        region            = regionName ~= "" and regionName or nil,
        bounty            = bounty,
        reputation        = reputation,
        is_sneaking       = isSneaking,
        weather           = serialize.getWeather(),
        game_time         = serialize.getGameTimeInfo(),
        factions          = factions,
        health            = health,
        magicka           = magicka,
        fatigue           = fatigue,
        attributes        = attrs,
        skills            = skills,
        powers            = powers,
        passive_abilities = passives,
        known_spells      = spells,
        equipped_gear     = serialize.getPlayerEquipment(),
        inventory         = serialize.getPlayerInventory(),
        telemetry         = serialize.getPlayerTelemetry()
    }
end

function serialize.getNearbyEntities()
    local entities = {}
    local pPos = self.position
    local pCell = self.cell

    -- OpenMW exposes collision raycasts, not the AI engine's internal awareness flag.
    -- Derive detection from LOS, distance, NPC facing angle, and player sneak state,
    -- and mark the field explicitly as derived.
    local function actorPerception(ref)
        local dist = (ref.position - pPos):length()
        local los = { available = false, visible = nil, source = "openmw_raycast" }
        local ok, ray = pcall(function()
            local from = self.position + util.vector3(0, 0, 110)
            local to = ref.position + util.vector3(0, 0, 70)
            return nearby.castRay(from, to, { ignore = self })
        end)
        if ok then
            los.available = true
            los.visible = (not ray) or (not ray.hit) or ray.hitObject == ref
        end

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
            local npcFwd = ref.rotation:apply(util.vector3(0, 1, 0))
            local toPlayer = self.position - ref.position
            if toPlayer:length() > 1 then
                facingDot = npcFwd:dot(toPlayer:normalize())
            else
                facingDot = 1
            end
        end)

        local detected = false
        if los.visible then
            if not sneaking then
                detected = (dist <= 900 and (facingDot > 0.15 or dist <= 260))
            else
                detected = (dist <= 220 and facingDot > 0.45 and sneakSkill < 45)
            end
        end
        local detection = {
            available = true,
            detected = detected,
            derived = true,
            source = "derived_openmw_proxy",
            distance = math.floor(dist),
        }
        return los, detection
    end

    local function isInPlayerCell(ref)
        if not ref then return false end
        local dist = (ref.position - pPos):length()
        if pCell and not pCell.isExterior then
            local ok, c = pcall(function() return ref.cell end)
            if ok and c then
                if c.name and pCell.name and c.name ~= "" and pCell.name ~= "" then
                    return c.name == pCell.name
                end
                if c.id and pCell.id then
                    return c.id == pCell.id
                end
                return c == pCell
            end
            return dist <= 5000
        else
            -- In exterior, strictly match active cell grid coordinates or exact cell name
            local ok, c = pcall(function() return ref.cell end)
            if ok and c then
                if c.gridX and pCell and pCell.gridX then
                    return (c.gridX == pCell.gridX and c.gridY == pCell.gridY)
                end
                if c.name and pCell and pCell.name and c.name ~= "" and pCell.name ~= "" then
                    return c.name == pCell.name
                end
            end
            return dist <= 3800
        end
    end

    local seenRefs = {}
    local function processRef(ref, fallbackType)
        if not ref or ref == self then return end
        if seenRefs[ref] then return end
        seenRefs[ref] = true
        if ref.id then seenRefs[ref.id] = true end

        local isPlr = false
        pcall(function()
            if types.Player.objectIsInstance(ref) then isPlr = true end
        end)
        if isPlr then return end

        local recId = (ref.recordId or ""):lower()
        if recId == "player" then return end

        pcall(function()
            if not isInPlayerCell(ref) then return end
            local dist = math.floor((ref.position - pPos):length())

            local recName = ref.recordId or "Unknown"
            local typeStr = fallbackType or "Object"
            local actorStats = nil

            if ref.type == types.NPC or ref.type == types.Creature then
                actorStats = {}
                pcall(function()
                    if types.Actor.stats and types.Actor.stats.dynamic then
                        local hp  = types.Actor.stats.dynamic.health(ref)
                        local mag = types.Actor.stats.dynamic.magicka(ref)
                        local fat = types.Actor.stats.dynamic.fatigue(ref)
                        if hp then actorStats.health = { current = math.floor(hp.current or 0), max = math.floor(hp.base or 0) } end
                        if mag then actorStats.magicka = { current = math.floor(mag.current or 0), max = math.floor(mag.base or 0) } end
                        if fat then actorStats.fatigue = { current = math.floor(fat.current or 0), max = math.floor(fat.base or 0) } end
                    end
                end)
            end

            if ref.type == types.NPC then
                local isDead = false
                pcall(function()
                    if types.Actor.stats and types.Actor.stats.dynamic and types.Actor.stats.dynamic.health then
                        if types.Actor.stats.dynamic.health(ref).current <= 0 then isDead = true end
                    end
                end)
                typeStr = isDead and "Dead NPC (Corpse)" or "NPC"
                pcall(function()
                    local r = types.NPC.record(ref)
                    if r then
                        if r.name then recName = r.name end
                        if actorStats then
                            actorStats.race   = serialize.getRaceName(r.race)
                            actorStats.gender = serialize.getGender(r)
                            actorStats.class  = serialize.getClassName(r.class, "Commoner")
                            actorStats.level  = serialize.getActorLevel(ref, r)
                        end
                    end
                    if actorStats then actorStats.disposition = serialize.getNPCDisposition(ref) end
                end)
            elseif ref.type == types.Creature then
                local isDead = false
                pcall(function()
                    if types.Actor.stats and types.Actor.stats.dynamic and types.Actor.stats.dynamic.health then
                        if types.Actor.stats.dynamic.health(ref).current <= 0 then isDead = true end
                    end
                end)
                typeStr = isDead and "Dead Creature (Corpse)" or "Creature"
                pcall(function()
                    local r = types.Creature.record(ref)
                    if r and r.name then recName = r.name end
                    if actorStats then
                        local cType = formatCreatureTypeName(r and r.type or nil)
                        actorStats.race = "Creature"
                        actorStats.gender = "creature"
                        actorStats.class = cType
                        actorStats.creature_type = cType
                        actorStats.level = serialize.getActorLevel(ref, r)
                    end
                end)
            elseif ref.type == types.Weapon then typeStr = "Weapon"
            elseif ref.type == types.Armor then typeStr = "Armor"
            elseif ref.type == types.Clothing then typeStr = "Clothing"
            elseif ref.type == types.Container then typeStr = "Container"
            elseif ref.type == types.Door then typeStr = "Door"
            elseif ref.type == types.Potion or ref.type == types.Book or ref.type == types.Ingredient then typeStr = "Item"
            elseif ref.type == types.Activator then typeStr = "Activator"
            elseif ref.type == types.Static then typeStr = "Static"
            else
                pcall(function()
                    if ref.type and ref.type.record then
                        local r = ref.type.record(ref)
                        if r and r.name then recName = r.name end
                    end
                end)
            end

            if not recName or recName == "" then return end

            local prox = (dist <= 150) and "immediate" or ((dist <= 800) and "vicinity" or "perimeter")
            local entry = {
                id = ref.recordId or "unknown",
                name = recName,
                type = typeStr,
                x = math.floor(ref.position.x),
                y = math.floor(ref.position.y),
                z = math.floor(ref.position.z),
                distance = dist,
                proximity = prox
            }
            if actorStats then
                entry.instance_id = tostring(ref.id or "")
                entry.stats = actorStats
                entry.line_of_sight, entry.detection = actorPerception(ref)
            end
            table.insert(entities, entry)
        end)
    end

    pcall(function()
        if nearby.actors then
            for _, actor in ipairs(nearby.actors) do processRef(actor, "Actor") end
        end
        -- Trim non-actor nearby objects to at most 10 close interactive containers/doors (<= 600 units)
        -- to keep OpenMW IPC payloads compact and fast.
        local nonActorCount = 0
        local function processCloseInteractive(list, label)
            if not list then return end
            for _, ref in ipairs(list) do
                if nonActorCount >= 10 then return end
                if ref and (ref.position - pPos):length() <= 600 then
                    nonActorCount = nonActorCount + 1
                    processRef(ref, label)
                end
            end
        end
        processCloseInteractive(nearby.containers, "Container")
        processCloseInteractive(nearby.doors, "Door")
    end)

    table.sort(entities, function(a, b) return a.distance < b.distance end)
    return entities
end

-- ─── Character sheet + quest journal for the Control Panel (4.2) ─────────────
-- Everything the in-game stats menu shows, magic as the game applies it right now (with its
-- source), every equipped enchantment with its charge, and the vanilla quest journal.
-- openmw_main.lua sends it as a fire-and-forget "character_sheet" command when it changes.
local SHEET = {
    ranges = { [0] = "Self", [1] = "Touch", [2] = "Target" },
    vanillaSkills = {
        block = true, armorer = true, mediumarmor = true, heavyarmor = true, bluntweapon = true,
        longblade = true, axe = true, spear = true, athletics = true, enchant = true,
        destruction = true, alteration = true, illusion = true, conjuration = true, mysticism = true,
        restoration = true, alchemy = true, unarmored = true, security = true, sneak = true,
        acrobatics = true, lightarmor = true, shortblade = true, marksman = true, mercantile = true,
        speechcraft = true, handtohand = true,
    },
}

function SHEET.effectName(eff)
    local name, icon = tostring(eff.id or "Effect"), nil
    pcall(function()
        local r = core.magic.effects.records[eff.id]
        if r then name = r.name or name; icon = r.icon end
    end)
    local attr = eff.affectedAttribute
    local skill = eff.affectedSkill
    pcall(function()
        if attr and attr ~= "" and name:find("Attribute") then
            local ar = core.stats.Attribute.records[attr]
            name = name:gsub("Attribute", (ar and ar.name) or attr)
        end
        if skill and skill ~= "" and name:find("Skill") then
            local sr = core.stats.Skill.records[skill]
            name = name:gsub("Skill", (sr and sr.name) or skill)
        end
    end)
    return name, icon
end

function SHEET.effectList(effects, constant)
    local out = {}
    for _, e in ipairs(effects or {}) do
        local name, icon = SHEET.effectName(e)
        local mag = ""
        if e.magnitudeMax and e.magnitudeMax > 0 then
            mag = (e.magnitudeMin == e.magnitudeMax) and string.format(" %d pts", e.magnitudeMin)
                or string.format(" %d-%d pts", e.magnitudeMin or 0, e.magnitudeMax)
        end
        local dur = ((not constant) and e.duration and e.duration > 1) and string.format(" for %d s", e.duration) or ""
        local area = (e.area and e.area > 0) and string.format(" in %d ft", e.area) or ""
        local range = constant and "" or (" on " .. (SHEET.ranges[e.range or 0] or "Self"))
        table.insert(out, { name = name, icon = icon, text = name .. mag .. dur .. area .. range })
    end
    return out
end

function serialize.buildQuests()
    local list = {}
    pcall(function()
        for qid, q in pairs(types.Player.quests(self)) do
            local id = q.id or qid
            local rec = core.dialogue.journal.records[id]
            local text = ""
            pcall(function()
                for _, info in ipairs(rec and rec.infos or {}) do
                    if info.questStage == q.stage and info.text and info.text ~= "" then
                        text = info.text
                    end
                end
            end)
            text = tostring(text):gsub("[@#]", ""):gsub("%s+", " ")
            table.insert(list, {
                name = (rec and rec.questName and rec.questName ~= "" and rec.questName) or tostring(id),
                ids = { tostring(id) },
                status = q.finished and "completed" or "active",
                finished = q.finished == true,
                stage = q.stage,
                latest = text:sub(1, 600),
                entries = { { topic = tostring(id), stage = q.stage, text = text:sub(1, 600) } },
            })
        end
    end)
    return list
end

function serialize.buildCharacterSheet(extra)
    local rec = types.NPC.record(self)
    local level = types.Actor.stats.level(self)
    local function dyn(name)
        local st = types.Actor.stats.dynamic[name](self)
        return { current = math.floor(st.current), base = math.floor(st.base + (st.modifier or 0)) }
    end
    local sheet = {
        engine = "openmw", version = "4.2",
        name = rec.name, level = level.current, level_progress = level.progress,
        race = serialize.getRaceName(rec.race), gender = rec.isMale and "Male" or "Female",
        health = dyn("health"), magicka = dyn("magicka"), fatigue = dyn("fatigue"),
        attributes = {}, skills = {}, modded_skills = {}, factions = {},
        active_effects = {}, enchantments = {}, spells = {}, powers = {}, abilities = {},
        quests = serialize.buildQuests(),
        sentient = extra or {},
    }
    pcall(function() sheet.bounty = types.Player.getCrimeLevel(self) end)
    pcall(function() sheet.reputation = serialize.getActorReputation(self) end)
    local groupOf = {}
    pcall(function()
        local cls = types.NPC.classes.records[rec.class]
        if cls then
            sheet.class = { name = cls.name, specialization = cls.specialization, major = {}, minor = {} }
            for _, sid in ipairs(cls.majorSkills or {}) do
                groupOf[sid] = "major"
                local sr = core.stats.Skill.records[sid]
                table.insert(sheet.class.major, (sr and sr.name) or sid)
            end
            for _, sid in ipairs(cls.minorSkills or {}) do
                groupOf[sid] = "minor"
                local sr = core.stats.Skill.records[sid]
                table.insert(sheet.class.minor, (sr and sr.name) or sid)
            end
        end
    end)
    local fromRace, fromSign = {}, {}
    pcall(function()
        local bsId = types.Player.getBirthSign(self)
        local bs = bsId and types.Player.birthSigns.records[bsId]
        if bs then
            sheet.birthsign = { name = bs.name, description = bs.description, texture = bs.texture }
            for _, sid in ipairs(bs.spells or {}) do fromSign[sid] = true end
        end
    end)
    pcall(function()
        local race = types.NPC.races.records[rec.race]
        for _, sid in ipairs(race and race.spells or {}) do fromRace[sid] = true end
    end)
    pcall(function()
        for _, ar in pairs(core.stats.Attribute.records) do
            local st = types.Actor.stats.attributes[ar.id](self)
            table.insert(sheet.attributes, { id = ar.id, name = ar.name, icon = ar.icon,
                base = math.floor(st.base), current = math.floor(st.modified) })
        end
    end)
    pcall(function()
        for _, sr in pairs(core.stats.Skill.records) do
            local st = types.NPC.stats.skills[sr.id](self)
            local entry = { id = sr.id, name = sr.name, icon = sr.icon,
                base = math.floor(st.base), current = math.floor(st.modified),
                progress = math.floor((st.progress or 0) * 100), group = groupOf[sr.id] or "misc",
                governing = sr.attribute }
            if SHEET.vanillaSkills[tostring(sr.id):lower()] then
                table.insert(sheet.skills, entry)
            else
                table.insert(sheet.modded_skills, entry)
            end
        end
    end)
    -- Skills added by Lua skill frameworks, when one is installed.
    pcall(function()
        local I = require('openmw.interfaces')
        local sf = I.SkillFramework
        if sf and sf.getSkillRecords then
            for id, r in pairs(sf.getSkillRecords()) do
                local stat = sf.getSkillStat and sf.getSkillStat(id) or {}
                table.insert(sheet.modded_skills, { id = tostring(id), name = r.name or tostring(id), icon = r.icon and r.icon.fgr or nil,
                    base = math.floor(stat.base or 0), current = math.floor(stat.modified or stat.base or 0) })
            end
        end
    end)
    for _, f in ipairs(serialize.getActorFactions(self) or {}) do
        local expelled = false
        pcall(function() expelled = types.NPC.isExpelled(self, f.id) == true end)
        table.insert(sheet.factions, { id = f.id, name = f.name, rank = f.rank, rank_name = f.rank_name,
            reputation = f.reputation, expelled = expelled })
    end
    pcall(function()
        for _, spell in pairs(types.Actor.spells(self)) do
            local constant = spell.type == core.magic.SPELL_TYPE.Ability or spell.type == core.magic.SPELL_TYPE.Disease
                or spell.type == core.magic.SPELL_TYPE.Blight or spell.type == core.magic.SPELL_TYPE.Curse
            local effects = SHEET.effectList(spell.effects, constant)
            local entry = { id = spell.id, name = spell.name, cost = spell.cost, effects = effects,
                icon = effects[1] and effects[1].icon or nil,
                source = fromRace[spell.id] and "Race" or (fromSign[spell.id] and "Birthsign" or "Learned") }
            if spell.type == core.magic.SPELL_TYPE.Power then
                entry.kind = "Power"; table.insert(sheet.powers, entry)
            elseif spell.type == core.magic.SPELL_TYPE.Spell then
                entry.kind = "Spell"; table.insert(sheet.spells, entry)
            else
                entry.kind = constant and "Ability" or "Spell"; table.insert(sheet.abilities, entry)
            end
        end
    end)
    pcall(function()
        local ET = core.magic.ENCHANTMENT_TYPE
        local names = { [ET.CastOnce] = "Cast once", [ET.CastOnStrike] = "Cast when strikes",
            [ET.CastOnUse] = "Cast when used", [ET.ConstantEffect] = "Constant effect" }
        for _, item in pairs(types.Actor.getEquipment(self)) do
            local irec = item.type.record(item)
            local ench = irec and irec.enchant and irec.enchant ~= "" and core.magic.enchantments.records[irec.enchant]
            if ench then
                local constant = ench.type == ET.ConstantEffect
                local charge = nil
                pcall(function() charge = math.floor(types.Item.itemData(item).enchantmentCharge) end)
                table.insert(sheet.enchantments, { item = irec.name, item_id = irec.id, icon = irec.icon,
                    type = names[ench.type] or "Enchantment", constant = constant,
                    charge = charge, max_charge = math.floor(ench.charge or 0), cost = math.floor(ench.cost or 0),
                    effects = SHEET.effectList(ench.effects, constant) })
            end
        end
    end)
    pcall(function()
        for _, active in pairs(types.Actor.activeSpells(self)) do
            local kind = "Spell"
            if active.fromEquipment then kind = "Equipment"
            elseif fromSign[active.id] then kind = "Birthsign"
            elseif fromRace[active.id] then kind = "Race"
            elseif active.item then kind = "Enchantment"
            else
                pcall(function()
                    local sp = core.magic.spells.records[active.id]
                    if sp then
                        if sp.type == core.magic.SPELL_TYPE.Ability then kind = "Ability"
                        elseif sp.type == core.magic.SPELL_TYPE.Power then kind = "Power"
                        elseif sp.type == core.magic.SPELL_TYPE.Disease or sp.type == core.magic.SPELL_TYPE.Blight then kind = "Disease"
                        elseif sp.type == core.magic.SPELL_TYPE.Curse then kind = "Curse" end
                    elseif active.temporary then kind = "Potion"
                    end
                end)
            end
            for _, e in ipairs(active.effects or {}) do
                local name, icon = SHEET.effectName(e)
                table.insert(sheet.active_effects, { name = name, icon = icon,
                    magnitude = math.floor(e.magnitudeThisFrame or e.maxMagnitude or 0),
                    duration = e.duration and math.floor(e.duration) or nil,
                    remaining = e.durationLeft and math.floor(e.durationLeft) or nil,
                    source = active.name or active.id, source_kind = kind })
            end
        end
    end)
    return sheet
end

return serialize
