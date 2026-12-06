"""4.1: "* Chat *" in the native dialogue menu (OpenMW + MWSE) and the dialogue hotkey guard."""

import ctypes
import json
import os
import re
import struct
import tempfile
import unittest
import zipfile
from unittest import mock

import create_release_zip
import mw_ipc
from sentient_core import llm_client

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OPENMW_DIR = os.path.join(ROOT, "Data Files", "scripts", "sentient_morrowind")
MWSE_MAIN = os.path.join(ROOT, "Data Files", "MWSE", "mods", "core", "main.lua")
LUA_DLL = os.path.join(ROOT, "OpenMW 0.52.0 RC1", "lua51.dll")


def _read(path):
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


def _function_body(source, header):
    """Text of a Lua function from its header to the next top-level 'end'."""
    start = source.index(header)
    end = source.index("\nend\n", start)
    return source[start:end]


class DialogueRectTests(unittest.TestCase):
    def _settings(self, text):
        handle = tempfile.NamedTemporaryFile("w", suffix=".cfg", delete=False, encoding="utf-8")
        handle.write(text)
        handle.close()
        self.addCleanup(os.remove, handle.name)
        return handle.name

    def test_reads_dialogue_window_rectangle(self):
        path = self._settings("[Video]\nresolution x = 1920\n[Windows]\ndialogue x = 0.2\ndialogue y = 0.1\ndialogue w = 0.6\ndialogue h = 0.5\n")
        self.assertEqual(mw_ipc.read_dialogue_rect(path), {"x": 0.2, "y": 0.1, "w": 0.6, "h": 0.5})

    def test_maximized_window_uses_maximized_keys(self):
        path = self._settings("[Windows]\ndialogue x = 0.2\ndialogue maximized = true\ndialogue maximized x = 0\ndialogue maximized y = 0\ndialogue maximized w = 1\ndialogue maximized h = 0.9\n")
        self.assertEqual(mw_ipc.read_dialogue_rect(path), {"x": 0.0, "y": 0.0, "w": 1.0, "h": 0.9})

    def test_missing_bad_and_out_of_range_values_fall_back_or_clamp(self):
        path = self._settings("[Windows]\ndialogue x = banana\ndialogue y = 1.7\n")
        self.assertEqual(mw_ipc.read_dialogue_rect(path), {"x": 0.15, "y": 1.0, "w": 0.7, "h": 0.45})

    def test_update_writes_once_and_handles_missing_settings(self):
        settings = self._settings("[Windows]\ndialogue x = 0.3\ndialogue y = 0.2\ndialogue w = 0.5\ndialogue h = 0.4\n")
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "scripts", "chat_layout.json")
            self.assertEqual(mw_ipc.update_chat_layout(settings, out), {"x": 0.3, "y": 0.2, "w": 0.5, "h": 0.4})
            first = os.path.getmtime(out)
            self.assertEqual(json.loads(_read(out))["w"], 0.5)
            mw_ipc.update_chat_layout(settings, out)
            self.assertEqual(os.path.getmtime(out), first)  # unchanged content is not rewritten
            self.assertIsNone(mw_ipc.update_chat_layout(os.path.join(tmp, "missing.cfg"), out))


class ChatPluginTests(unittest.TestCase):
    def test_plugin_has_the_chat_topic_and_the_reply_both_engines_expect(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("build_chat_plugin", os.path.join(ROOT, "tools", "build_sentient_chat_plugin.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        data = module.build()
        self.assertTrue(data.startswith(b"TES3"))
        self.assertIn(b"DIAL", data)
        self.assertIn(b"NAME" + struct.pack("<I", len(module.TOPIC) + 1) + module.TOPIC.encode("latin-1") + b"\0", data)
        self.assertIn(module.RESPONSE.encode("latin-1"), data)
        with open(os.path.join(ROOT, "Data Files", "Sentient_Morrowind_Chat.esp"), "rb") as handle:
            self.assertEqual(handle.read(), data, "rebuild Sentient_Morrowind_Chat.esp with tools/build_sentient_chat_plugin.py")
        mwse = _read(MWSE_MAIN)
        self.assertIn('local MWSE_CHAT_TOPIC = "%s"' % module.TOPIC, mwse)
        self.assertIn('local MWSE_CHAT_TOPIC_RESPONSE = "%s"' % module.RESPONSE, mwse)
        self.assertIn('local CHAT_TOPIC = "%s"' % module.TOPIC, _read(os.path.join(OPENMW_DIR, "sent_dialogue_chat.lua")))


class OpenMWWiringTests(unittest.TestCase):
    def setUp(self):
        self.main = _read(os.path.join(OPENMW_DIR, "openmw_main.lua"))
        self.chat = _read(os.path.join(OPENMW_DIR, "sent_dialogue_chat.lua"))

    def test_chat_uses_sentients_single_request_path(self):
        self.assertNotIn("readResponseFile", self.chat, "the chat must not poll IPC on its own; replies come through sendAIRequest")
        self.assertNotIn("ipc.emit", self.chat)
        init = self.main[self.main.index("dialogueChat.init({"):]
        init = init[: init.index("})") + 2]
        for needed in ("sendAIRequest(text, false)", "handleAcceptOrGive()", "handleRefuseOrDecline()", "isThinking"):
            self.assertIn(needed, init)

    def test_every_spoken_line_reaches_the_history_hook(self):
        body = _function_body(self.main, "local function enqueueSubtitleLine(")
        self.assertIn("dialogueChat.showLine(speaker, text, isPlayer)", body)

    def test_input_guard_is_wired_into_all_handlers(self):
        self.assertIn("require('scripts.sentient_morrowind.sent_input_guard')", self.main)
        for call in ("inputGuard.onFrame()", "inputGuard.reset()", "inputGuard.onKeyPress(key)", "inputGuard.onUiModeChanged(data)"):
            self.assertIn(call, self.main)

    def test_chat_typing_has_a_native_text_edit_and_engine_fallback(self):
        self.assertIn("ui.TYPE.TextEdit", self.chat)
        self.assertIn("inputText = inputText .. sym", self.chat)
        self.assertIn("dialogueChat.onKeyPress(key)", self.main)

    def test_guard_only_blocks_inside_dialogue(self):
        guard = _read(os.path.join(OPENMW_DIR, "sent_input_guard.lua"))
        self.assertIn('setBlocked((data and data.newMode) == "Dialogue")', guard)


class MWSEWiringTests(unittest.TestCase):
    def setUp(self):
        self.main = _read(MWSE_MAIN)

    def test_history_lines_come_from_the_subtitle_hook_including_streamed_sentences(self):
        body = _function_body(self.main, "local function enqueueSubtitleLine(")
        self.assertIn("writeMWSEDialogueChatLine", body)
        self.assertNotIn("appendMWSEDialogueHistory", self.main)

    def test_history_uses_the_dialogue_message_api(self):
        self.assertIn("tes3ui.showDialogueMessage({ text = shown, style = 0 })", self.main)
        self.assertNotIn('createLabel({ text = toGameText("You: "', self.main)

    def test_chat_lines_are_not_recorded_again_as_vanilla_dialogue(self):
        self.assertIn("mwseChatHistoryTexts[clean]", self.main)
        self.assertIn("mwseChatHistoryTexts[trimText(shown)] = true", self.main)

    def test_topic_opens_the_docked_bar_with_the_typing_box_as_fallback(self):
        handler = self.main[self.main.index("event.register(tes3.event.dialogueFiltered"):]
        handler = handler[: handler.index("end)") + 4]
        self.assertIn("showMWSEDialogueChatBar()", handler)
        self.assertIn("openMWSETypingBox()", handler)

    def test_hotkey_guard_claims_keys_only_during_a_chat_session(self):
        self.assertRegex(self.main, r"event\.register\(tes3\.event\.keyDown, function\(e\)")
        self.assertIn("guardMWSEDialogueChatKeys(e)", self.main)
        guard = self.main[self.main.index("local function guardMWSEDialogueChatKeys"):]
        guard = guard[: guard.index("\nend\n")]
        self.assertIn("mwseDialogueChatActive and findMWSEDialogueMenu()", guard)

    def test_mwse_chat_uses_manual_typing_for_the_whole_line(self):
        self.assertIn('SX.chatTypingMode = "manual"', self.main)
        self.assertIn("tes3ui.acquireTextInput(nil)", self.main)
        self.assertIn("SX.chatApplyKey(input, code, e.isShiftDown)", self.main)
        self.assertIn("SX.typeBoxKeyDown(e)", self.main)

    def test_lines_are_sent_while_the_dialogue_menu_is_open(self):
        # The simulate event stops in menu mode; a real-time timer must send queued chat lines.
        timer_block = self.main[self.main.index("local mwseChatRealTimer = nil"):]
        timer_block = timer_block[: timer_block.index("\nend)\n")]
        self.assertIn("type = timer.real", timer_block)
        self.assertIn("pcall(flushQueuedMWSETypedText)", timer_block)

    def test_bar_is_built_after_the_topic_click_and_the_field_itself_takes_focus(self):
        handler = self.main[self.main.index("event.register(tes3.event.dialogueFiltered"):]
        self.assertIn("timer.delayOneFrame(function()", handler[: handler.index("\nend)\n")])
        bar = _function_body(self.main, "local function showMWSEDialogueChatBar()")
        self.assertIn("for _, element in ipairs({ input, border, label, row }) do", bar)
        self.assertLess(self.main.index("local function focusMWSEDialogueChatInput"), self.main.index("local function submitMWSEDialogueChat"))

    def test_offers_become_buttons_while_chatting(self):
        self.assertIn("pcall(refreshMWSEDialogueChatBar)  -- Accept / Decline buttons", self.main)
        self.assertIn("pcall(tickMWSEDialogueChat)", self.main)


class LLMMessageShapeTests(unittest.TestCase):
    class _Response:
        def __init__(self, body):
            self.body = body.encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return self.body

    def test_memory_transcript_is_closed_with_a_fresh_user_turn(self):
        captured = {}

        def fake_urlopen(request, timeout):
            captured["payload"] = json.loads(request.data.decode("utf-8"))
            return self._Response(json.dumps({"choices": [{"message": {"content": "A test reply."}}]}))

        with mock.patch.object(llm_client, "urlopen_local", side_effect=fake_urlopen):
            result = llm_client.call_openai_compatible_api(
                "http://127.0.0.1:1234/v1",
                "lm-studio",
                "test-model",
                "Speak in one short sentence.",
                [
                    {"role": "user", "text": "The player greeted you."},
                    {"role": "model", "text": "Welcome, traveler."},
                ],
                max_tokens=32,
            )

        self.assertEqual(result, "A test reply.")
        self.assertEqual(captured["payload"]["messages"][-1]["role"], "user")
        self.assertTrue(captured["payload"]["messages"][-1]["content"])


class OpenMWAmbientPriorityTests(unittest.TestCase):
    def test_nearby_group_is_probed_before_idle_bark(self):
        source = _read(os.path.join(OPENMW_DIR, "openmw_main.lua"))
        block = source[source.index("-- Automatic Ambient Barks & Radiant NPC-to-NPC conversation timers"):]
        self.assertLess(block.index("if radiantTimer >= nextRadiantInterval"), block.index("if barkTimer >= nextBarkInterval"))
        self.assertIn("if not radiantFired then", block)
        self.assertIn("nextRadiantInterval = 10 + math.random(0, 8)", block)


class DialogueChatVoiceSwitchTests(unittest.TestCase):
    """DIALOGUE_CHAT_VOICE=false keeps '* Chat *' text-only; everything else keeps its voice."""

    def test_switch_is_a_default_on_gameplay_setting_sent_to_both_engines(self):
        from sentient_core import gameplay

        meta = gameplay.GAMEPLAY_SETTINGS["DIALOGUE_CHAT_VOICE"]
        self.assertEqual((meta["default"], meta["kind"]), ("true", "bool"))
        with tempfile.TemporaryDirectory() as tmp:
            env = os.path.join(tmp, ".env")
            with open(env, "w", encoding="utf-8") as handle:
                handle.write("DIALOGUE_CHAT_VOICE=false\n")
            self.assertIs(gameplay.engine_config(env_path=env)["dialogue_chat_voice"], False)
            with open(env, "w", encoding="utf-8") as handle:
                handle.write("")
            self.assertIs(gameplay.engine_config(env_path=env)["dialogue_chat_voice"], True)
        self.assertIn("DIALOGUE_CHAT_VOICE=true", _read(os.path.join(ROOT, "env_template.txt")))

    def test_openmw_mutes_only_chat_topic_requests(self):
        main = _read(os.path.join(OPENMW_DIR, "openmw_main.lua"))
        self.assertIn("dialogue_chat_voice     = true,", main)
        self.assertIn("local chatMuted = dialogueChat.isActive() and gameplayCfg.dialogue_chat_voice == false", main)
        self.assertIn("(voiceEnabled and not chatMuted) and ',\"voice_enabled\":true'", main)

    def test_mwse_mutes_only_chat_topic_requests(self):
        main = _read(MWSE_MAIN)
        self.assertIn("dialogue_chat_voice     = true,", main)
        self.assertLess(main.index("local mwseDialogueChatActive"), main.index("sendConversationTurn = function("))
        body = _function_body(main, "sendConversationTurn = function(")
        self.assertIn('"target_data":%s%s}', body)
        self.assertIn("(mwseDialogueChatActive and gameplayCfgMWSE.dialogue_chat_voice == false) and ',\"voice_enabled\":false' or \"\"", body)

    def test_daemon_honours_the_request_voice_flag(self):
        daemon = _read(os.path.join(ROOT, "main.py"))
        self.assertGreaterEqual(daemon.count('request_data.get("voice_enabled", True)'), 3)


class ReleaseContentTests(unittest.TestCase):
    def test_release_ships_the_guard_and_a_clean_default_layout(self):
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.getcwd()
            old_dir, old_path = create_release_zip.OUTPUT_DIR, create_release_zip.OUTPUT_ZIP_PATH
            os.chdir(ROOT)
            try:
                create_release_zip.OUTPUT_DIR = tmp
                create_release_zip.OUTPUT_ZIP_PATH = os.path.join(tmp, "release.zip")
                path = create_release_zip.build_zip()
            finally:
                create_release_zip.OUTPUT_DIR, create_release_zip.OUTPUT_ZIP_PATH = old_dir, old_path
                os.chdir(previous)
            with zipfile.ZipFile(path) as archive:
                names = set(archive.namelist())
                self.assertIn("Data Files/scripts/sentient_morrowind/sent_input_guard.lua", names)
                self.assertIn("Data Files/Sentient_Morrowind_Chat.esp", names)
                layout = archive.read("Data Files/scripts/sentient_morrowind/chat_layout.json").decode("utf-8")
                self.assertEqual(json.loads(layout), {"x": 0.15, "y": 0.5, "w": 0.7, "h": 0.45})
                self.assertFalse(any(n.endswith((".env", ".log", ".dll", ".exe", ".cmd", ".bat", ".zip", ".7z", ".rar")) for n in names))
                # Control Panel & 5.0 files ship cleanly in pure-source Nexus archive.
                self.assertIn("sentient_core/panel.html", names)
                self.assertIn("sentient_core/game_assets.py", names)
                self.assertIn("sentient_core/presence.py", names)
                self.assertIn("sentient_morrowind_setup.pyw", names)
                self.assertIn("sentient_oneclick.py", names)
                self.assertIn("sentient_mo2.py", names)
        self.assertEqual(create_release_zip.RELEASE_VERSION, "5.0")


@unittest.skipUnless(os.path.isfile(LUA_DLL), "OpenMW's lua51.dll (LuaJIT) is needed for the Lua syntax check")
class LuaSyntaxTests(unittest.TestCase):
    def test_all_sentient_lua_files_compile(self):
        lua = ctypes.CDLL(LUA_DLL)
        lua.luaL_newstate.restype = ctypes.c_void_p
        lua.luaL_loadbuffer.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p]
        lua.lua_tolstring.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
        lua.lua_tolstring.restype = ctypes.c_char_p
        lua.lua_close.argtypes = [ctypes.c_void_p]
        files = [os.path.join(OPENMW_DIR, name) for name in sorted(os.listdir(OPENMW_DIR)) if name.endswith(".lua")] + [MWSE_MAIN]
        self.assertGreaterEqual(len(files), 8)
        for path in files:
            with open(path, "rb") as handle:
                data = handle.read()
            state = lua.luaL_newstate()
            try:
                status = lua.luaL_loadbuffer(state, data, len(data), ("@" + os.path.basename(path)).encode())
                message = lua.lua_tolstring(state, -1, None) if status else b""
            finally:
                lua.lua_close(state)
            self.assertEqual(status, 0, f"{os.path.basename(path)}: {message.decode('utf-8', 'replace')}")


if __name__ == "__main__":
    unittest.main()
