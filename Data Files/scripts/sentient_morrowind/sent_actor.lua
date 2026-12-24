-- Sentient Morrowind: 0-Token 3D Physical Conversation Staging for OpenMW 0.51+
-- Holds conversing NPCs/Creatures in place and smoothly turns them toward the active speaker
-- without destroying their underlying Wander/Travel AI packages.
local self  = require('openmw.self')
local types = require('openmw.types')
local core  = require('openmw.core')
local I     = require('openmw.interfaces')

local stagedUntil = 0
local lookTarget  = nil
local aiPaused    = false
-- Walk-over / return (AI Travel). home = where this actor stood before walking to a conversation.
local home        = nil   -- saved position and cell before conversation travel
local walkDest    = nil
local walkUntil   = 0
local walkReason  = nil   -- "meet" | "return"
local WALK_ARRIVE = 110
local WALK_TIMEOUT = 25
-- Vanilla greeting / idle-voice mute while Sentient talks (Hello AI stat 0 = no greeting, no idle voice).
local chatterUntil = 0
local savedHelloModifier = nil

local function setChatterMuted(mute)
    local ok, err = pcall(function()
        local hello = types.Actor.stats.ai.hello(self)
        if mute and savedHelloModifier == nil then
            savedHelloModifier = hello.modifier
            hello.modifier = -hello.base
        elseif (not mute) and savedHelloModifier ~= nil then
            hello.modifier = savedHelloModifier
            savedHelloModifier = nil
        end
    end)
    if not ok then
        print("[SENTIENT_ACTOR CHATTER] Hello stat change failed for '" .. tostring(self.recordId) .. "': " .. tostring(err))
    end
end

local function startWalk(dest, reason)
    local ok, err = pcall(function()
        I.AI.startPackage({ type = "Travel", destPosition = dest, cancelOther = false })
    end)
    if not ok then
        print("[SENTIENT_ACTOR WALK] Travel package failed for '" .. tostring(self.recordId) .. "' (" .. reason .. "): " .. tostring(err))
        return false
    end
    walkDest, walkReason = dest, reason
    walkUntil = core.getRealTime() + WALK_TIMEOUT
    return true
end

local function stopWalk(why)
    local ok, err = pcall(function() I.AI.removePackages("Travel") end)
    if not ok then
        print("[SENTIENT_ACTOR WALK] could not remove Travel package for '" .. tostring(self.recordId) .. "': " .. tostring(err))
    end
    if why then
        print("[SENTIENT_ACTOR WALK] '" .. tostring(self.recordId) .. "' " .. tostring(walkReason) .. " walk ended: " .. why)
    end
    walkDest, walkReason, walkUntil = nil, nil, 0
end

-- Returns true while a walk is in progress (staging must not freeze the actor then).
local function walkTick()
    if not walkDest then return false end
    local now = core.getRealTime()
    if home and self.cell ~= home.cell then
        stopWalk("left the original cell")
        home = nil
        return false
    end
    if (self.position - walkDest):length() <= (walkReason == "return" and 48 or WALK_ARRIVE) then
        local reason = walkReason
        stopWalk(nil)
        if reason == "return" then home = nil end
        return false
    end
    if now >= walkUntil then
        local reason = walkReason
        stopWalk("timed out after " .. WALK_TIMEOUT .. " s")
        if reason == "return" then home = nil end
        return false
    end
    if aiPaused then
        pcall(function() if self.enableAI then self:enableAI(true) end end)
        aiPaused = false
    end
    return true
end

local function setStandardAIEnabled(enabled)
    pcall(function()
        if self.enableAI then
            self:enableAI(enabled)
        end
    end)
    aiPaused = not enabled
end

local function normalizeAngle(angle)
    while angle > math.pi do angle = angle - 2 * math.pi end
    while angle < -math.pi do angle = angle + 2 * math.pi end
    return angle
end

local function isInCombat()
    local inCombat = false
    pcall(function()
        local st = types.Actor.getStance(self)
        inCombat = (st == types.Actor.STANCE.Weapon or st == types.Actor.STANCE.Spell)
    end)
    return inCombat
end

return {
    engineHandlers = {
        -- A save made mid-scene stores the muted Hello stat; keep the original with it so it comes back.
        onSave = function()
            return { savedHelloModifier = savedHelloModifier }
        end,
        onLoad = function(saved)
            if saved and saved.savedHelloModifier ~= nil then
                savedHelloModifier = saved.savedHelloModifier
                chatterUntil = 0   -- restored on the first update after loading
            end
        end,
        onUpdate = function(dt)
            if savedHelloModifier ~= nil and core.getRealTime() >= chatterUntil then setChatterMuted(false) end
            if walkTick() then return end
            if stagedUntil <= 0 then
                if aiPaused then setStandardAIEnabled(true) end
                return
            end
            local now = core.getRealTime()
            if now >= stagedUntil or isInCombat() then
                stagedUntil = 0
                lookTarget = nil
                if aiPaused then setStandardAIEnabled(true) end
                return
            end

            if not aiPaused then
                setStandardAIEnabled(false)
            end

            -- Hold movement and face the active speaker while conversing
            pcall(function()
                if self.controls then
                    self.controls.movement = 0
                    self.controls.sideMovement = 0
                    self.controls.run = false
                    if lookTarget and lookTarget:isValid() and lookTarget ~= self.object then
                        local delta = lookTarget.position - self.position
                        if delta:length() > 10 then
                            local targetYaw = math.atan2(delta.x, delta.y)
                            local currentYaw = self.rotation:getYaw()
                            local diff = normalizeAngle(targetYaw - currentYaw)
                            if math.abs(diff) > 0.035 then
                                local step = math.max(-4.0 * (dt or 0.016), math.min(4.0 * (dt or 0.016), diff))
                                self.controls.yawChange = step
                            else
                                self.controls.yawChange = 0
                            end
                        end
                    else
                        self.controls.yawChange = 0
                    end
                end
            end)
        end,
    },
    eventHandlers = {
        Sentient_ChatterMute = function(data)
            local seconds = tonumber(data and data.seconds) or 0
            if seconds > 0 then
                chatterUntil = math.max(chatterUntil, core.getRealTime() + seconds)
                setChatterMuted(true)
            else
                chatterUntil = 0
                setChatterMuted(false)
            end
        end,
        Sentient_StageActor = function(data)
            if not data then return end
            local dur = tonumber(data.duration) or 8.0
            stagedUntil = core.getRealTime() + dur
            if data.lookTarget and data.lookTarget ~= self.object then
                lookTarget = data.lookTarget
            end
            if not isInCombat() then
                setStandardAIEnabled(false)
            end
        end,
        Sentient_MeetAt = function(data)
            if not data or not data.dest then return end
            if home or walkDest or isInCombat() then return end  -- already walked over / walking for this scene
            home = { pos = self.position, cell = self.cell }
            if not startWalk(data.dest, "meet") then home = nil end
        end,
        Sentient_ReturnHome = function()
            if walkReason == "meet" then stopWalk("scene ended before arrival") end
            if home and not walkDest then
                if self.cell == home.cell and not isInCombat() and (self.position - home.pos):length() > 48 then
                    if not startWalk(home.pos, "return") then home = nil end
                else
                    home = nil
                end
            end
        end,
        Sentient_UnstageActor = function()
            stagedUntil = 0
            lookTarget = nil
            if aiPaused then
                setStandardAIEnabled(true)
            end
        end,
    },
}
