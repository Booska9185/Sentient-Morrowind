-- Sentient Morrowind: 0-Token 3D Physical Conversation Staging for OpenMW 0.51+
-- Holds conversing NPCs/Creatures in place and smoothly turns them toward the active speaker
-- without destroying their underlying Wander/Travel AI packages.
local self  = require('openmw.self')
local types = require('openmw.types')
local core  = require('openmw.core')

local stagedUntil = 0
local lookTarget  = nil
local aiPaused    = false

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
        onUpdate = function(dt)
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
        Sentient_UnstageActor = function()
            stagedUntil = 0
            lookTarget = nil
            if aiPaused then
                setStandardAIEnabled(true)
            end
        end,
        Sentient_ActorSayVoice = function(data)
            if data and data.file and core and core.sound and core.sound.say then
                pcall(function()
                    core.sound.say(data.file, self.object or self)
                end)
            end
        end,
    },
}
