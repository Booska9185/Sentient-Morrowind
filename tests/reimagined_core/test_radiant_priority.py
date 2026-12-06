"""Regression tests for radiant conversation priority, exterior grid-seam handling, and bio pregen recovery."""
from __future__ import annotations

import json
import re
from pathlib import Path

import main as daemon
import mw_memory


REPO_ROOT = Path(__file__).resolve().parents[2]


def _isolate_worlds(tmp_path: Path, monkeypatch) -> Path:
    worlds_root = tmp_path / "Data Files" / "scripts" / "sentient_morrowind" / "worlds"
    worlds_root.mkdir(parents=True, exist_ok=True)

    def _get_world_dir(world_id: str) -> str:
        safe = str(world_id or "world_Traveler")
        return str(worlds_root / safe)

    monkeypatch.setattr(mw_memory, "get_world_dir", _get_world_dir)
    monkeypatch.setattr(mw_memory, "get_actor_names_export_path", lambda: str(tmp_path / "actor_names.json"))
    monkeypatch.setattr(daemon, "get_world_dir", _get_world_dir)
    return worlds_root


def test_mwse_and_openmw_prioritize_radiant_over_bark_and_keep_creatures() -> None:
    mwse_src = (REPO_ROOT / "Data Files" / "MWSE" / "mods" / "core" / "main.lua").read_text(encoding="utf-8")
    openmw_src = (REPO_ROOT / "Data Files" / "scripts" / "sentient_morrowind" / "openmw_main.lua").read_text(encoding="utf-8")

    # 1. Both engines preserve wildlife/creature speech scanning and expand PAIR_RANGE to 650
    assert "tes3.objectType.creature" in mwse_src
    assert "PAIR_RANGE = 650" in mwse_src
    assert "PAIR_RANGE = 650" in openmw_src

    # 2. MWSE scans active exterior cells via SX.forEachSpaceRef and skips same-town grid-seam resets
    assert "function SX.forEachSpaceRef" in mwse_src
    assert "tes3.getActiveCells()" in mwse_src
    assert "bothExterior and fromCell == toCell" in mwse_src

    # 3. MWSE probes SX.tryStartRadiant before tryTriggerMWSEAmbientBark (including at bark boundary)
    start_m = re.search(r"startRadiantTimer\s*=\s*function\(\)(.*?)^end\b", mwse_src, re.DOTALL | re.MULTILINE)
    assert start_m is not None
    timer_body = start_m.group(1)
    assert "SX.tryStartRadiant(now)" in timer_body
    auto_idx = timer_body.index("local radiantFired = false")
    rad_idx = timer_body.index("SX.tryStartRadiant(now)", auto_idx)
    bark_idx = timer_body.index("tryTriggerMWSEAmbientBark()", auto_idx)
    assert rad_idx < bark_idx
    assert timer_body.count("SX.tryStartRadiant(now)") >= 2

    # Continuous [L] mode in both MWSE and OpenMW delegates directly to listen (not bark-first)
    listen_m = re.search(
        r"if continuousMWSEListen then(.*?)if activeSubtitleVisible or #subtitleQueue > 0 then return end\s+local radiantFired",
        timer_body,
        re.DOTALL,
    )
    assert listen_m is not None
    assert "tryTriggerMWSEAmbientBark" not in listen_m.group(1)
    assert "sendListenRequest(true)" in listen_m.group(1)

    openmw_listen_m = re.search(
        r"if listenContinueTimer >= listenWait then(.*?)-- Automatic Ambient Barks",
        openmw_src,
        re.DOTALL,
    )
    assert openmw_listen_m is not None
    assert "tryTriggerAmbientBark" not in openmw_listen_m.group(1)
    assert "triggerListenNearby" in openmw_listen_m.group(1)

    # 4. OpenMW isSameCellActor delegates to sharesPlayerSpace (exterior grid seams do not split towns)
    same_cell_m = re.search(r"local function isSameCellActor\(actor\)(.*?)^end\b", openmw_src, re.DOTALL | re.MULTILINE)
    assert same_cell_m is not None
    assert "sharesPlayerSpace(actor)" in same_cell_m.group(1)


def test_dm_director_never_barks_twice_in_a_row_when_group_waits(tmp_path: Path, monkeypatch) -> None:
    _isolate_worlds(tmp_path, monkeypatch)
    daemon.dm_director.reset_listen_scene_history()
    world_id = "world_no_back_to_back_bark"

    group = [
        {"id": "hul", "name": "Hul", "type": "NPC", "race": "Dark Elf", "gender": "female", "class": "Commoner", "distance_to_player": 240, "los_to_player": True, "detected_player": True},
        {"id": "dranas dradas", "name": "Dranas Dradas", "type": "NPC", "race": "Dark Elf", "gender": "male", "class": "Smith", "distance_to_player": 270, "los_to_player": True, "detected_player": True},
    ]
    solo = {"id": "tedryn brenur", "name": "Tedryn Brenur", "type": "NPC", "race": "Dark Elf", "gender": "male", "class": "Commoner", "distance_to_player": 190, "los_to_player": True, "detected_player": True}

    def _always_bark(_sys: str, _prompt: str) -> str:
        return json.dumps({"action": "bark", "group_index": 0, "npc_id": "tedryn brenur", "direction": "Mutter about the night air."})

    d1 = daemon.dm_director.direct_listen_scene(
        world_id,
        group,
        llm_call=_always_bark,
        candidate_groups=[group],
        nearby_entities=group + [solo],
        active_cell="Balmora",
        is_continue=False,
        scene_round=1,
        player_can_be_included=True,
    )
    assert d1["mode"] == "bark"

    # Second call with a waiting group must override LLM 'bark' and launch the group conversation
    d2 = daemon.dm_director.direct_listen_scene(
        world_id,
        group,
        llm_call=_always_bark,
        candidate_groups=[group],
        nearby_entities=group + [solo],
        active_cell="Balmora",
        is_continue=True,
        scene_round=1,
        player_can_be_included=True,
    )
    assert d2["mode"] == "conversation"
    assert len(d2["participants"]) == 2


def test_save_pregenerated_bios_recovers_truncated_json_for_creatures_and_npcs(tmp_path: Path, monkeypatch) -> None:
    _isolate_worlds(tmp_path, monkeypatch)
    world_id = "world_truncated_pregen"

    cand_list = [
        {"world_id": world_id, "id": "firefly_01", "name": "Firefly", "bio_revision": 0, "bio_fingerprint": "fp1"},
        {"world_id": world_id, "id": "hermit_crab_01", "name": "Ashwing (Hermit Crab)", "bio_revision": 0, "bio_fingerprint": "fp2"},
        {"world_id": world_id, "id": "hlaalu guard#1", "name": "Voryn Salen (Hlaalu Guard)", "bio_revision": 0, "bio_fingerprint": "fp3"},
    ]
    # Simulate a local LLM hitting max_tokens mid-way through the 3rd bio
    truncated = (
        '[\n'
        '  {"id": "firefly_01", "personality_summary": "A curious river-bank firefly drawn to lantern glow.", "long_term_goals": "Drift above the Odai reeds."},\n'
        '  {"id": "hermit_crab_01", "personality_summary": "A testy shore crab guarding a cracked chitin shell.", "long_term_goals": "Scavenge along the muddy bank."},\n'
        '  {"id": "hlaalu guard#1", "personality_summary": "A dutiful Hlaalu sentinel watching the'
    )

    saved = daemon._save_pregenerated_bios(world_id, cand_list, truncated)
    assert saved == 2

    db = mw_memory.open_db(world_id)
    assert db is not None
    try:
        rows = dict(db.execute("SELECT npc_id, initialized FROM character_personality").fetchall())
    finally:
        db.close()
    assert rows.get("firefly_01") == 1
    assert rows.get("hermit_crab_01") == 1


def test_silent_mic_poll_does_not_reset_quiet_lockout(tmp_path: Path, monkeypatch) -> None:
    _isolate_worlds(tmp_path, monkeypatch)
    monkeypatch.setattr(daemon.sentient_voice, "listen_for_speech_auto_vad", lambda *_a, **_kw: None)
    monkeypatch.setattr(daemon, "active_interactive_count", 0)
    monkeypatch.setattr(daemon, "last_interactive_end", 0.0)

    assert daemon.CONVERSATION_QUIET_SECONDS == 20.0
    assert daemon.background_should_wait() is False

    raw = daemon.process_request(
        "",
        "google/gemma-4-12b-qat",
        json.dumps({"command": "listen_for_speech", "world_id": "w_mic", "player_name": "Booska", "timeout": 12}),
    )
    res = json.loads(raw)
    assert res["status"] == "no_speech"
    assert daemon.active_interactive_count == 0
    assert daemon.last_interactive_end == 0.0
    assert daemon.background_should_wait() is False


def test_openmw_and_mwse_release_idle_partner_and_allow_radiant_with_mic_on() -> None:
    openmw_src = (REPO_ROOT / "Data Files" / "scripts" / "sentient_morrowind" / "openmw_main.lua").read_text(encoding="utf-8")
    mwse_src = (REPO_ROOT / "Data Files" / "MWSE" / "mods" / "core" / "main.lua").read_text(encoding="utf-8")

    for label, src in (("openmw_main.lua", openmw_src), ("MWSE main.lua", mwse_src)):
        # 1. Idle partner release via SX.lastPlayerChatAt (>= 25s) without touching micToggleActive
        assert "SX.lastPlayerChatAt" in src, label
        assert ">= 25" in src, label

        # 2. Triggers SX.tryStartRadiant during no_speech when idle with open mic
        no_sp_m = re.search(r'if status == "no_speech" then(.*?)\n\s*return\s*\n\s*end', src, re.DOTALL)
        assert no_sp_m is not None, label
        assert "SX.tryStartRadiant" in no_sp_m.group(1), label
        assert "SX.lastAmbientWithMicAt" in no_sp_m.group(1), label

        # 3. Pressing [V] OFF releases conversation partner
        mic_off_m = re.search(r"sendMicrophoneToggle\s*=\s*function\(\)\s*\r?\n\s*if micToggleActive then(.*?)\n\s*return\s*\r?\n\s*end", src, re.DOTALL)
        assert mic_off_m is not None, label
        assert "releaseConversationPartner" in mic_off_m.group(1) or "releaseMWSEConversationPartner" in mic_off_m.group(1), label

    # 4. [O] bystander reply handlers must NOT force micToggleActive = true behind the player's back
    openmw_o = re.search(r'if reqType == "player_speak" and targetActor then(.*?)end\r?\n\s*end', openmw_src, re.DOTALL)
    assert openmw_o is not None
    assert "micToggleActive = true" not in openmw_o.group(1)

    mwse_o = re.search(r"function SX\.showPlayerSpeakResult\(res, pName\)(.*?)^end\b", mwse_src, re.DOTALL | re.MULTILINE)
    assert mwse_o is not None
    assert "micToggleActive = true" not in mwse_o.group(1)
