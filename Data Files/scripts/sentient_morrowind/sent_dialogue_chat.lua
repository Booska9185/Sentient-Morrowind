-- Sentient Morrowind: free-text chat inside the native dialogue menu (OpenMW).
--
-- Clicking the "* Chat *" topic (Sentient_Morrowind_Chat.esp) opens a slim
-- "Say:" bar docked to the dialogue window. What you say and what the NPC
-- answers are written into the real dialogue history.
--
-- The bar, docking, drag handle, item-offer buttons and sub-menu queue are
-- ported from Living Morrowind's dialogue chat (MVXK21, itself built on
-- Sentient Morrowind; see notes/third_party_chat_provenance.md). Unlike that
-- component, a line typed here goes through Sentient's normal request path
-- (openmw_main.lua sendAIRequest), so the reply keeps Sentient's streamed
-- cloned voice, actions, trades and memory. This module owns no IPC polling.
local self    = require('openmw.self')
local types   = require('openmw.types')
local ui      = require('openmw.ui')
local util    = require('openmw.util')
local core    = require('openmw.core')
local async   = require('openmw.async')
local input   = require('openmw.input')
local storage = require('openmw.storage')
local vfs     = require('openmw.vfs')
local I       = require('openmw.interfaces')

local CHAT_TOPIC = "* Chat *"
local LAYOUT_VFS = "scripts/sentient_morrowind/chat_layout.json"  -- written by the daemon from settings.cfg
local LAYER      = "Popup"
local BAR_H      = 34
local LABEL_W    = 52
local ACTION_W   = 116
local GAP        = 3

local barStorage = storage.playerSection('SentientDialogueChatBar')

local chat = {}
local deps = nil

-- Session
local active       = false   -- the player clicked Chat in this conversation
local inDialogue   = false
local sessionActor = nil
local sessionName  = "NPC"
local inputText    = ""
local queued       = {}      -- lines that arrived while a sub-menu (barter, ...) was open
local awaiting     = nil     -- { name, lines, startedAt } for the line the player just sent
local lastBusy     = false
local offersSig    = ""
local topicEnsured = false
local missingTopicWarned = false

-- Widgets
local labelEl, inputEl, actionEl, offerEl = nil, nil, nil, nil
local anchor   = nil
local dragX    = 0
local dragY    = 0
local dragFrom = nil

-- ─── Helpers ─────────────────────────────────────────────────────────────────

local function trim(s)
    return ((tostring(s or "")):match("^%s*(.-)%s*$"))
end

-- '#' starts MyGUI colour codes and #{...} localisation tags.
local function cleanForHistory(s)
    return (trim(s):gsub("#", ""):gsub("[\r\n]+", " "))
end

local function showInHistory(text)
    local value = cleanForHistory(text)
    if value == "" then return end
    pcall(function() ui.showMessage(value, { showInDialogue = true }) end)
end

-- History while the dialogue window is up; queued while a sub-menu covers it.
local function deliver(text)
    if inDialogue then
        showInHistory(text)
    elseif active then
        table.insert(queued, text)
    end
end

local function sameActor(a, b)
    if not a or not b then return false end
    local ok, same = pcall(function() return a.id == b.id end)
    return ok and same
end

local function busy()
    local ok, value = pcall(function() return deps and deps.isBusy() end)
    return ok and value or false
end

local function currentOffers()
    if not deps or not deps.getOffers then return nil, nil end
    local ok, offered, requested = pcall(deps.getOffers)
    if not ok then return nil, nil end
    if offered and #offered == 0 then offered = nil end
    if requested and #requested == 0 then requested = nil end
    return offered, requested
end

local function describeItems(items)
    if deps and deps.describeItems then
        local ok, text = pcall(deps.describeItems, items)
        if ok and text and text ~= "" then return text end
    end
    local names = {}
    for _, it in ipairs(items or {}) do
        local label = tostring(it.name or it.id or "item"):gsub("_", " ")
        if it.count and it.count > 1 then label = tostring(it.count) .. " " .. label end
        table.insert(names, label)
    end
    return table.concat(names, ", ")
end

-- ─── Placement ───────────────────────────────────────────────────────────────

local function readWindowRect()
    local rect = { x = 0.15, y = 0.5, w = 0.7, h = 0.45 }
    pcall(function()
        local f = vfs.open(LAYOUT_VFS)
        if not f then return end
        local data = f:read("*all")
        f:close()
        for _, key in ipairs({ "x", "y", "w", "h" }) do
            local v = tonumber(data:match('"' .. key .. '"%s*:%s*([%d%.]+)'))
            if v then rect[key] = v end
        end
    end)
    return rect
end

local function layerHeight()
    local h = nil
    pcall(function() h = ui.layers[ui.layers.indexOf(LAYER)].size.y end)
    return h or ui.screenSize().y
end

local function computeAnchor()
    local rect = readWindowRect()
    local height = layerHeight()
    local below = rect.y + rect.h
    local a = { x = rect.x, w = rect.w }
    if (1 - below) * height >= BAR_H + 2 then
        a.y, a.dy = below, 2                     -- directly under the window
    elseif rect.y * height >= BAR_H + 2 then
        a.y, a.dy = rect.y, -BAR_H - 2           -- directly above it
    else
        a.y, a.dy = below, -BAR_H - 8            -- no room: inside the bottom edge
    end
    a.sig = string.format("%.4f,%.4f,%.4f,%.4f", rect.x, rect.y, rect.w, rect.h)

    -- A position the player dragged to is kept until the window itself moves.
    dragX, dragY = 0, 0
    if barStorage:get('sig') == a.sig then
        dragX = barStorage:get('dragX') or 0
        dragY = barStorage:get('dragY') or 0
    end
    return a
end

local function placedProps(offsetX, size, relWidth)
    return {
        relativePosition = util.vector2(anchor.x, anchor.y),
        position = util.vector2(offsetX + dragX, anchor.dy + dragY),
        relativeSize = util.vector2(relWidth or 0, 0),
        size = size,
    }
end

-- ─── Layouts ─────────────────────────────────────────────────────────────────

local submit           -- forward declarations
local refreshPositions

local function templates()
    return I.MWUI.templates
end

local function centeredText(text)
    return {
        template = templates().textNormal,
        type = ui.TYPE.Text,
        props = {
            text = text,
            relativePosition = util.vector2(0.5, 0.5),
            anchor = util.vector2(0.5, 0.5),
        },
    }
end

-- MWUI box templates shrink to their content, so the bar uses fixed-size panels.
local panelTexture = nil
local function panelBackground()
    panelTexture = panelTexture or ui.texture({ path = 'white' })
    return {
        type = ui.TYPE.Image,
        props = {
            resource = panelTexture,
            color = util.color.rgb(0, 0, 0),
            alpha = 0.85,
            relativeSize = util.vector2(1, 1),
        },
    }
end

local function panel(props, events, child)
    return {
        layer = LAYER,
        type = ui.TYPE.Widget,
        template = templates().borders,
        props = props,
        events = events or {},
        content = ui.content({ panelBackground(), child }),
    }
end

local function button(text, width, onClick)
    return {
        type = ui.TYPE.Widget,
        template = templates().borders,
        props = { size = util.vector2(width, BAR_H) },
        events = { mouseClick = async:callback(function() onClick() end) },
        content = ui.content({ panelBackground(), centeredText(text) }),
    }
end

local function labelLayout()
    return panel(placedProps(0, util.vector2(LABEL_W, BAR_H)), {
        mousePress = async:callback(function(e) dragFrom = e.position end),
        mouseMove = async:callback(function(e)
            if dragFrom then
                local delta = e.position - dragFrom
                dragFrom = e.position
                dragX = dragX + delta.x
                dragY = dragY + delta.y
                refreshPositions()
            end
        end),
        mouseRelease = async:callback(function()
            if dragFrom then
                dragFrom = nil
                barStorage:set('sig', anchor.sig)
                barStorage:set('dragX', dragX)
                barStorage:set('dragY', dragY)
            end
        end),
    }, centeredText("Say:"))
end

local function inputLayout()
    return panel(placedProps(LABEL_W + GAP, util.vector2(-(LABEL_W + ACTION_W + 2 * GAP), BAR_H), anchor.w), nil, {
        template = templates().textEditLine,
        type = ui.TYPE.TextEdit,
        props = {
            text = inputText,
            position = util.vector2(5, 0),
            relativeSize = util.vector2(1, 1),
            size = util.vector2(-10, 0),
            autoSize = false,
            textAlignV = ui.ALIGNMENT.Center,
        },
        events = {
            textChanged = async:callback(function(text) inputText = text end),
            keyPress = async:callback(function(e)
                if e.code == input.KEY.Enter or (input.KEY.NP_Enter and e.code == input.KEY.NP_Enter) then
                    submit()
                end
            end),
        },
    })
end

local function actionLayout()
    local isBusy = busy()
    return panel({
        relativePosition = util.vector2(anchor.x + anchor.w, anchor.y),
        position = util.vector2(-ACTION_W + dragX, anchor.dy + dragY),
        size = util.vector2(ACTION_W, BAR_H),
    }, isBusy and {} or { mouseClick = async:callback(function() submit() end) },
    centeredText(isBusy and "Thinking..." or "Send"))
end

-- ─── Item offers (buttons, because Y/N hotkeys are off inside menus) ─────────

local refreshOffers

local function resolveOffer(accept, verb)
    local offered, requested = currentOffers()
    local desc = describeItems(offered or requested)
    local ok = pcall(function()
        if accept then deps.acceptOffer() else deps.declineOffer() end
    end)
    if ok then
        showInHistory("You " .. verb .. " " .. desc .. ".")
        if not awaiting then awaiting = { name = sessionName, lines = 0, startedAt = core.getRealTime() } end
    end
    refreshOffers()
end

local function offerLayout(offered, requested)
    local buttons = {}
    local spacer = { type = ui.TYPE.Widget, props = { size = util.vector2(GAP * 2, 0) } }
    if offered then
        local desc = describeItems(offered)
        table.insert(buttons, button("Accept " .. desc, math.max(160, 9 * #desc + 80), function() resolveOffer(true, "accepted") end))
        table.insert(buttons, spacer)
        table.insert(buttons, button("Decline", 110, function() resolveOffer(false, "declined") end))
    elseif requested then
        local desc = describeItems(requested)
        table.insert(buttons, button("Give " .. desc, math.max(160, 9 * #desc + 70), function() resolveOffer(true, "handed over") end))
        table.insert(buttons, spacer)
        table.insert(buttons, button("Refuse", 110, function() resolveOffer(false, "refused to give") end))
    end
    return {
        layer = LAYER,
        type = ui.TYPE.Flex,
        props = {
            horizontal = true,
            relativePosition = util.vector2(anchor.x, anchor.y),
            position = util.vector2(dragX, anchor.dy + dragY - BAR_H - 2),
        },
        content = ui.content(buttons),
    }
end

refreshOffers = function()
    local offered, requested = currentOffers()
    if busy() then offered, requested = nil, nil end
    if not inputEl or not (offered or requested) then
        if offerEl then offerEl:destroy(); offerEl = nil end
        return
    end
    local layout = offerLayout(offered, requested)
    if offerEl then
        offerEl.layout = layout
        offerEl:update()
    else
        offerEl = ui.create(layout)
    end
end

local function refreshAction()
    if actionEl then
        actionEl.layout = actionLayout()
        actionEl:update()
    end
end

refreshPositions = function()
    if not inputEl then return end
    labelEl.layout = labelLayout()
    labelEl:update()
    inputEl.layout = inputLayout()
    inputEl:update()
    refreshAction()
    refreshOffers()
end

local function hideBar()
    dragFrom = nil
    for _, el in ipairs({ labelEl, inputEl, actionEl, offerEl }) do
        if el then pcall(function() el:destroy() end) end
    end
    labelEl, inputEl, actionEl, offerEl = nil, nil, nil, nil
end

local function showBar()
    if inputEl then return end
    if not (I.MWUI and I.MWUI.templates) then return end
    local ok, err = pcall(function()
        anchor = computeAnchor()
        labelEl = ui.create(labelLayout())
        inputEl = ui.create(inputLayout())
        actionEl = ui.create(actionLayout())
        refreshOffers()
    end)
    if not ok then
        hideBar()
        print("[SENTIENT_CHAT ERROR] Could not create the dialogue chat bar: " .. tostring(err))
    end
end

-- ─── Sending ─────────────────────────────────────────────────────────────────

submit = function()
    if busy() or not sessionActor then return end
    local text = trim(inputText)
    if text == "" then return end
    inputText = ""
    if inputEl then
        inputEl.layout = inputLayout()
        inputEl:update()
    end
    showInHistory("You: " .. text)
    awaiting = { name = sessionName, lines = 0, startedAt = core.getRealTime() }
    local ok, sent = pcall(deps.sendLine, sessionActor, text)
    if not ok or not sent then
        awaiting = nil
        deliver("(Sentient could not send that line. See openmw.log.)")
        if not ok then print("[SENTIENT_CHAT ERROR] sendLine failed: " .. tostring(sent)) end
    end
    refreshAction()
    refreshOffers()
end

-- ─── Typing without keyboard focus ───────────────────────────────────────────
-- OpenMW passes a printable key to Lua only when SDL text input is OFF, i.e. when the
-- text box did not get that character (keyboardmanager.cpp: printable keys are consumed
-- while text input is active). OpenMW Lua cannot give a box focus, and the dialogue
-- window moves focus to Goodbye after each line, so players could not type at all
-- (2026-11-30). Keys that reach Lua while the bar is open are typed in here instead;
-- a key the box consumed never arrives, so nothing is typed twice.
local SHIFTED = {
    ["1"] = "!", ["2"] = "@", ["3"] = "#", ["4"] = "$", ["5"] = "%", ["6"] = "^", ["7"] = "&",
    ["8"] = "*", ["9"] = "(", ["0"] = ")", ["-"] = "_", ["="] = "+", ["["] = "{", ["]"] = "}",
    ["\\"] = "|", [";"] = ":", ["'"] = "\"", [","] = "<", ["."] = ">", ["/"] = "?", ["`"] = "~",
}

local function rerenderInput()
    if inputEl then
        inputEl.layout = inputLayout()
        inputEl:update()
    end
end

function chat.onKeyPress(key)
    if not (active and inDialogue and inputEl) or not key then return false end
    local code = key.code
    if code == input.KEY.Enter or (input.KEY.NP_Enter and code == input.KEY.NP_Enter) then
        submit()
        return true
    end
    if code == input.KEY.Backspace then
        if #inputText > 0 then
            inputText = inputText:gsub("[%z\1-\127\194-\244][\128-\191]*$", "")
            rerenderInput()
        end
        return true
    end
    local sym = key.symbol or ""
    if code == input.KEY.Space then sym = " " end
    if #sym ~= 1 then return false end
    if key.withShift then
        sym = SHIFTED[sym] or sym:upper()
    end
    if #inputText < 400 then
        inputText = inputText .. sym
        rerenderInput()
    end
    return true
end

-- ─── Hooks used by openmw_main.lua ───────────────────────────────────────────

function chat.init(dependencies)
    deps = dependencies
end

function chat.ensureTopic()
    if topicEnsured then return end
    local ok, err = pcall(function() types.Player.addTopic(self, CHAT_TOPIC) end)
    if ok then
        topicEnsured = true
    elseif not missingTopicWarned then
        missingTopicWarned = true
        print("[SENTIENT_CHAT WARNING] Chat topic unavailable; enable Sentient_Morrowind_Chat.esp. " .. tostring(err))
    end
end

function chat.isActive()
    return active
end

-- Every spoken line goes through enqueueSubtitleLine; while the chat is open the
-- NPC side is also written into the dialogue history. Returns true if written.
function chat.showLine(speaker, text, isPlayer)
    if not active or isPlayer then return false end
    if not text or trim(text) == "" then return false end
    deliver(tostring(speaker or sessionName) .. ": " .. tostring(text))
    if awaiting then awaiting.lines = awaiting.lines + 1 end
    return true
end

function chat.reset()
    hideBar()
    active, inDialogue, sessionActor, sessionName = false, false, nil, "NPC"
    inputText, queued, awaiting, lastBusy, offersSig = "", {}, nil, false, ""
    topicEnsured = false
end

-- Returns true when the response belongs to the Chat topic.
function chat.onDialogueResponse(e)
    if not e or e.type ~= "topic" then return false end
    local id = tostring(e.recordId or ""):lower()
    if not id:match("^%*%s*chat%s*%*$") then return false end
    if not sameActor(sessionActor, e.actor) then
        awaiting = nil
        hideBar()
    end
    active = true
    inDialogue = true
    sessionActor = e.actor
    sessionName = (deps and deps.ser and deps.ser.getNPCName(e.actor)) or "NPC"
    showBar()
    return true
end

function chat.onUiModeChanged(data)
    local newMode = data and data.newMode
    if newMode == "Dialogue" then
        inDialogue = true
        if active and data.arg and not sameActor(data.arg, sessionActor) then
            active, sessionActor, awaiting = false, nil, nil
            hideBar()
        end
        if active then
            showBar()
            for _, text in ipairs(queued) do showInHistory(text) end
            queued = {}
        end
        return
    end

    inDialogue = false
    hideBar()
    if newMode == nil then
        -- Conversation over: the reply still plays as voice and HUD subtitles.
        active, sessionActor, awaiting = false, nil, nil
        queued, inputText = {}, ""
    end
end

function chat.onFrame()
    chat.ensureTopic()
    if not active then return end
    local isBusy = busy()
    if isBusy ~= lastBusy then
        lastBusy = isBusy
        refreshAction()
        refreshOffers()
    end
    if awaiting and not isBusy and core.getRealTime() - awaiting.startedAt > 0.3 then
        if awaiting.lines == 0 then
            deliver("(" .. awaiting.name .. " says nothing. The AI service may be busy; try again.)")
        end
        awaiting = nil
    end
    local offered, requested = currentOffers()
    local sig = (offered and ("o" .. #offered) or "") .. (requested and ("r" .. #requested) or "")
    if sig ~= offersSig then
        offersSig = sig
        refreshOffers()
    end
end

return chat
