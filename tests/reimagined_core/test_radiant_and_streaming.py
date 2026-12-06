from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from sentient_core.conversation import parse_multi_speaker_lines
from sentient_core.model_stream import StreamStopped, parse_engine_action_tags, stream_lines, stream_sentences

ROOT = Path(__file__).resolve().parents[2]


def _sse(text: str) -> bytes:
    return f"data: {json.dumps({'choices': [{'delta': {'content': text}}]})}\n".encode("utf-8")


def test_stream_sentences_splits_chunks_and_strips_think_and_item_tags() -> None:
    chunks = [
        _sse("<think>internal plan</think>"),
        _sse("Watch your "),
        _sse("step, sera. "),
        _sse("Take these drakes! "),
        _sse("[GIVE_ITEM: gold_001, 5] Safe "),
        _sse("travels. [DISP:+5] [AI:FOLLOW]"),
        b"data: [DONE]\n",
    ]
    emitted: list[str] = []
    raw = stream_sentences(chunks, emitted.append, max_chars=130)

    assert emitted == ["Watch your step, sera.", "Take these drakes!", "Safe travels."]
    assert "[GIVE_ITEM: gold_001, 5]" in raw
    assert "[DISP:+5]" in raw and "[AI:FOLLOW]" in raw


def test_parse_engine_action_tags_extracts_single_pass_actions() -> None:
    raw = "I will join you on the road, sera. [DISP:+8] [AI:FOLLOW] [CRIME:40]"
    cleaned, actions = parse_engine_action_tags(raw)

    assert cleaned == "I will join you on the road, sera."
    assert actions == [
        {"action": "disposition", "value": 8},
        {"action": "ai_follow"},
        {"action": "crime", "value": 40},
    ]

    cleaned2, actions2 = parse_engine_action_tags("Wait here? Fine. [AI:STOP_FOLLOW] [DISP:-12] [AI:FLEE] [AI:COMBAT]")
    assert cleaned2 == "Wait here? Fine."
    assert actions2 == [
        {"action": "ai_stop_follow"},
        {"action": "disposition", "value": -12},
        {"action": "ai_flee"},
        {"action": "ai_combat"},
    ]

    cleaned3, actions3 = parse_engine_action_tags(
        "Read this and report to Habasi. "
        "[NOTE: Smuggler's Cipher | Meet at Addamasartus at midnight.] "
        "[SPELL: hearth heal] [FACTION_JOIN: Thieves Guild] "
        "[FACTION_PROMOTE: Thieves Guild] [QUEST: The Addamasartus Drop | Deliver the cipher]"
    )
    assert cleaned3 == "Read this and report to Habasi."
    assert actions3 == [
        {"action": "create_note", "title": "Smuggler's Cipher", "text": "Meet at Addamasartus at midnight."},
        {"action": "teach_spell", "spell_id": "hearth heal"},
        {"action": "faction_join", "faction_id": "Thieves Guild"},
        {"action": "faction_promote", "faction_id": "Thieves Guild"},
        {"action": "organic_quest", "title": "The Addamasartus Drop", "objective": "Deliver the cipher"},
    ]


def test_stream_sentences_splits_long_text_and_respects_stop() -> None:
    emitted: list[str] = []
    stream_sentences([_sse("One two three four five six seven eight nine ten eleven twelve")], emitted.append, max_chars=30)
    assert len(emitted) >= 2
    assert all(len(s) <= 30 for s in emitted[:-1])

    with pytest.raises(StreamStopped):
        stream_sentences([_sse("First. "), _sse("Second.")], lambda _: None, should_stop=lambda: True)


def test_parse_multi_speaker_lines_never_uses_overheard() -> None:
    participants = [
        {"id": "fargoth", "name": "Fargoth", "race": "Wood Elf", "gender": "Male"},
        {"id": "arrille", "name": "Arrille", "race": "High Elf", "gender": "Male"},
    ]
    reply = "[Fargoth]: Hrisskar took my ring again.\n[Arrille]: Keep your voice down, Fargoth.\nSomeone might hear."
    lines = parse_multi_speaker_lines(reply, participants)

    assert [line["speaker"] for line in lines] == ["Fargoth", "Arrille", "Arrille"]
    assert lines[0]["speaker_id"] == "fargoth"
    assert lines[1]["text"] == "Keep your voice down, Fargoth."
    assert all(line["speaker"] != "OVERHEARD" for line in lines)


def test_stream_lines_emits_each_multi_speaker_line_and_strips_think() -> None:
    chunks = [
        _sse("<think>choose topic</think>"),
        _sse("[Arrille]: Prices on flin "),
        _sse("are rising.\n[Tolvise Othralen]: "),
        _sse("Blame the Imperial taxman.\n[Arrille]: Keep it quiet."),
        b"data: [DONE]\n",
    ]
    emitted: list[str] = []
    raw = stream_lines(chunks, emitted.append)

    assert emitted == [
        "[Arrille]: Prices on flin are rising.",
        "[Tolvise Othralen]: Blame the Imperial taxman.",
        "[Arrille]: Keep it quiet.",
    ]
    assert "Prices on flin" in raw


def test_listen_excludes_player_when_no_los_or_undetected_and_caps_at_five(tmp_path: Path) -> None:
    script = f"""
import json, os, sys
sys.path.insert(0, {str(ROOT)!r})
os.chdir({str(tmp_path)!r})
import main, mw_ipc

db = main.open_db("world_listen_test")
if db:
    db.close()

# 1. No LOS -> player strictly excluded even if detected flag were somehow true
p_no_los = main._evaluate_listen_player_perception(
    [{{"id": "arrille", "name": "Arrille", "distance_to_player": 180, "los_to_player": False, "detected_player": True}}],
    {{}},
    "world_listen_test",
)
assert p_no_los["player_can_be_included"] is False, p_no_los
assert "CANNOT be included" in p_no_los["stealth_context"], p_no_los

# 2. Has LOS but player is undetected (sneaking) -> player strictly excluded
p_undetected = main._evaluate_listen_player_perception(
    [{{"id": "arrille", "name": "Arrille", "distance_to_player": 180, "los_to_player": True, "detected_player": False}}],
    {{}},
    "world_listen_test",
)
assert p_undetected["player_can_be_included"] is False, p_undetected
assert "CANNOT be included" in p_undetected["stealth_context"], p_undetected

# 3. Both LOS and detected -> player can be noticed as an onlooker
p_seen = main._evaluate_listen_player_perception(
    [{{"id": "arrille", "name": "Arrille", "distance_to_player": 180, "los_to_player": True, "detected_player": True}}],
    {{}},
    "world_listen_test",
)
assert p_seen["player_can_be_included"] is True, p_seen

# 4. 6 participants passed -> capped to 5, live line streaming emits speaker_id per line
captured_stream = []
mw_ipc.set_stream_sink(lambda idx, spk, txt, af, ad, sid=None: captured_stream.append((idx, spk, sid, txt)))
captured_prompts = []
main.LLM_CONFIG["provider"] = "local"
def fake_llm(api_key, model, sys_p, hist, **kw):
    captured_prompts.append(sys_p)
    on_line = kw.get("on_line")
    assert on_line is not None, "expected live on_line callback for local provider"
    on_line("[Arrille]: Keep your voice down, Fargoth.")
    on_line("[Fargoth]: Did Hrisskar come back upstairs?")
    return "[Arrille]: Keep your voice down, Fargoth.\\n[Fargoth]: Did Hrisskar come back upstairs?"
main.call_gemini_api = fake_llm
main.sentient_voice.VOICE_CONFIG["tts_enabled"] = False

six_participants = [
    {{"id": "arrille", "name": "Arrille", "race": "High Elf", "gender": "Male", "distance_to_player": 350, "los_to_player": False, "detected_player": False}},
    {{"id": "fargoth", "name": "Fargoth", "race": "Wood Elf", "gender": "Male", "distance_to_player": 360, "los_to_player": False, "detected_player": False}},
    {{"id": "elone", "name": "Elone", "race": "Redguard", "gender": "Female", "distance_to_player": 400, "los_to_player": False, "detected_player": False}},
    {{"id": "hrisskar", "name": "Hrisskar Flat-Foot", "race": "Nord", "gender": "Male", "distance_to_player": 410, "los_to_player": False, "detected_player": False}},
    {{"id": "raflod", "name": "Raflod the Braggart", "race": "Nord", "gender": "Male", "distance_to_player": 420, "los_to_player": False, "detected_player": False}},
    {{"id": "sixth_npc", "name": "Sixth Intruder", "race": "Dark Elf", "gender": "Male", "distance_to_player": 430, "los_to_player": False, "detected_player": False}},
]
res = json.loads(main.process_request("k", "m", json.dumps({{
    "command": "listen_to_conversation",
    "world_id": "world_listen_test",
    "active_cell": "Seyda Neen, Arrille's Tradehouse",
    "participants": six_participants,
}})))
mw_ipc.set_stream_sink(None)
assert res["status"] == "ok" and res["player_can_be_included"] is False, res
assert res["player_has_los"] is False and res["player_detected"] is False, res
assert "Sixth Intruder" not in captured_prompts[0], "must cap at 5 NPCs"
assert "CANNOT be included" in captured_prompts[0], "must enforce privacy when no LOS / undetected"
assert [(x[1], x[2]) for x in captured_stream] == [("Arrille", "arrille"), ("Fargoth", "fargoth")], captured_stream
print("LISTEN_PERCEPTION_AND_STREAM_OK")
"""
    res = subprocess.run([sys.executable, "-B", "-c", script], cwd=ROOT, capture_output=True, text=True, timeout=180)
    assert res.returncode == 0, res.stderr[-2000:]
    assert res.stdout.strip().splitlines()[-1] == "LISTEN_PERCEPTION_AND_STREAM_OK"


def test_radiant_conversation_yields_when_player_busy_and_runs_when_idle(tmp_path: Path) -> None:
    script = f"""
import json, os, sys
sys.path.insert(0, {str(ROOT)!r})
os.chdir({str(tmp_path)!r})
import main
db = main.open_db("world_test")
if db:
    db.close()
main.begin_interactive_request()
busy = json.loads(main.process_request("k", "m", json.dumps({{
    "command": "radiant_conversation",
    "world_id": "world_test",
    "active_cell": "Seyda Neen",
    "participants": [
        {{"id": "fargoth", "name": "Fargoth", "race": "Wood Elf", "gender": "Male"}},
        {{"id": "arrille", "name": "Arrille", "race": "High Elf", "gender": "Male"}},
    ],
}})))
assert busy["status"] == "skipped" and busy["reason"] == "player_busy", busy
main.end_interactive_request()
main.CONVERSATION_QUIET_SECONDS = 0.0
main.call_gemini_api = lambda *a, **kw: "[Fargoth]: Did you see that mudcrab?\\n[Arrille]: Mind the counter, sera."
idle = json.loads(main.process_request("k", "m", json.dumps({{
    "command": "radiant_conversation",
    "world_id": "world_test",
    "active_cell": "Seyda Neen",
    "participants": [
        {{"id": "fargoth", "name": "Fargoth", "race": "Wood Elf", "gender": "Male"}},
        {{"id": "arrille", "name": "Arrille", "race": "High Elf", "gender": "Male"}},
    ],
    "nearby_entities": [
        {{"id": "vodunius", "name": "Vodunius Nuccius", "type": "NPC", "distance": 300}},
    ],
}})))
assert idle["status"] == "ok" and idle["mode"] == "radiant", idle
assert [x["speaker"] for x in idle["lines"]] == ["Fargoth", "Arrille"], idle
assert idle["subtitle"]["speaker"] == "Fargoth", idle
bystander_mem = main.load_memory("world_test", "vodunius")
assert any("Fargoth" in str(m) for m in bystander_mem.get("short_term", [])), bystander_mem
print("RADIANT_OK")
"""
    res = subprocess.run([sys.executable, "-B", "-c", script], cwd=ROOT, capture_output=True, text=True, timeout=180)
    assert res.returncode == 0, res.stderr[-2000:]
    assert res.stdout.strip().splitlines()[-1] == "RADIANT_OK"


def _strip_lua_comments_and_strings(src: str) -> str:
    """Strip Lua block/line comments and string literals accurately."""
    out: list[str] = []
    i, n = 0, len(src)
    while i < n:
        ch = src[i]
        if src.startswith("--[[", i):
            end = src.find("]]", i + 4)
            i = n if end == -1 else end + 2
        elif src.startswith("--", i):
            end = src.find("\n", i + 2)
            i = n if end == -1 else end
        elif src.startswith("[[", i):
            end = src.find("]]", i + 2)
            i = n if end == -1 else end + 2
            out.append(" '' ")
        elif ch in ('"', "'"):
            q = ch
            i += 1
            while i < n:
                if src[i] == "\\":
                    i += 2
                    continue
                if src[i] == q:
                    i += 1
                    break
                i += 1
            out.append(" '' ")
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _check_lua_balance(path: Path) -> None:
    cleaned = _strip_lua_comments_and_strings(path.read_text(encoding="utf-8"))
    assert cleaned.count("(") == cleaned.count(")"), f"unbalanced () in {path}"
    assert cleaned.count("{") == cleaned.count("}"), f"unbalanced {{}} in {path}"
    tokens = re.findall(r"\b(?:function|if|for|while|repeat|until|end|elseif)\b", cleaned)
    depth = 0
    for tok in tokens:
        if tok in {"function", "if", "for", "while", "repeat"}:
            depth += 1
        elif tok in {"end", "until"}:
            depth -= 1
        assert depth >= 0, f"unexpected {tok} in {path}"
    assert depth == 0, f"unclosed Lua blocks ({depth}) in {path}"


def test_openmw_and_mwse_scripts_use_hotkeys_only_and_have_balanced_syntax() -> None:
    openmw_dir = ROOT / "Data Files" / "scripts" / "sentient_morrowind"
    mwse_main = ROOT / "Data Files" / "MWSE" / "mods" / "core" / "main.lua"

    assert not (openmw_dir / "sent_ui.lua").exists()

    openmw_main = openmw_dir / "openmw_main.lua"
    openmw_src = openmw_main.read_text(encoding="utf-8")
    mwse_src = mwse_main.read_text(encoding="utf-8")

    assert "sent_ui" not in openmw_src
    assert "createUnifiedUI" not in mwse_src

    for required in (
        "radiant_conversation",
        "listen_to_conversation",
        "record_microphone_start",
        "record_microphone_stop",
        "los_to_player",
        "detected_player",
        "isEavesdrop",
    ):
        assert required in openmw_src
        assert required in mwse_src

    for k in ("input.KEY.K", "input.KEY.V", "input.KEY.L", "input.KEY.O", "input.KEY.Y", "input.KEY.N"):
        assert k in openmw_src
    for k in ("tes3.scanCode.k", "tes3.scanCode.v", "tes3.scanCode.l", "tes3.scanCode.o", "tes3.scanCode.y", "tes3.scanCode.n"):
        assert k in mwse_src

    sent_global = openmw_dir / "sent_global.lua"
    sent_actor = openmw_dir / "sent_actor.lua"
    omwscripts = (ROOT / "Data Files" / "sentient_morrowind.omwscripts").read_text(encoding="utf-8")
    assert "NPC, CREATURE: scripts/sentient_morrowind/sent_actor.lua" in omwscripts
    assert "Sentient_StageConversation" in openmw_src and "Sentient_ExecuteAction" in openmw_src
    assert "Sentient_StageActor" in sent_actor.read_text(encoding="utf-8")
    assert "modifyBaseDisposition" in sent_global.read_text(encoding="utf-8")
    assert "stageMWSEConversationActors" in mwse_src and "tes3.modDisposition" in mwse_src and "tes3.setAIFollow" in mwse_src

    for lua_file in (
        openmw_main,
        openmw_dir / "sent_ipc.lua",
        openmw_dir / "sent_serialize.lua",
        sent_global,
        sent_actor,
        mwse_main,
    ):
        _check_lua_balance(lua_file)
