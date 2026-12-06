"""Player-facing gameplay switches: creature speech, generated names, language, panel toggles, mic-ready signal."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import main as daemon
import morrowind_voice_adapter as voice
import mw_ipc
from sentient_core import gameplay
from sentient_core.web_panel import ControlPanelBackend


# ── Settings defaults ──────────────────────────────────────────────────────────────────────────────────
def test_defaults_keep_previous_behaviour(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("API_PROVIDER=local\n", encoding="utf-8")
    values = gameplay.all_values(env_path=env)
    assert values["CREATURE_SPEECH"] == "all"
    assert values["GENERATED_NAMES_ENABLED"] == "true"
    assert values["MIC_TARGET_MODE"] == "open"
    assert values["TEXT_INPUT_ENABLED"] == "true"
    assert values["AI_REPLY_LANGUAGE"] == "English"


def test_invalid_values_fall_back_to_defaults(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("CREATURE_SPEECH=sometimes\nMIC_READY_ICON=maybe\nMIC_TARGET_MODE=LOOK\n", encoding="utf-8")
    assert gameplay.get("CREATURE_SPEECH", env_path=env) == "all"
    assert gameplay.get("MIC_READY_ICON", env_path=env) == "true"
    assert gameplay.get("MIC_TARGET_MODE", env_path=env) == "look"  # case-insensitive choice


# ── Creature speech ────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "record_id, name, creature_type, expected",
    [
        ("mudcrab", "Mudcrab", "Normal", False),
        ("mudcrab_unique", "Mudcrab Merchant", "Normal", True),
        ("mudcrab_unique", "Mudcrab", "", True),
        ("scamp_creeper", "Creeper", "Daedra", True),
        ("scamp_creeper", "Creeper", "Normal", True),
        ("guar", "Guar", "Normal", False),
        ("cliff racer", "Cliff Racer", "Normal", False),
        ("dremora", "Dremora", "Daedra", True),
        ("golden saint", "Golden Saint", "Daedra", True),
        ("ancestor_ghost", "Ancestor Ghost", "Undead", True),
        ("skeleton", "Skeleton", "Undead", False),
        ("bonewalker", "Bonewalker", "Undead", False),
        ("lich_barilzar", "Lich", "Undead", True),
        ("ash_ghoul", "Ash Ghoul", "Humanoid", True),
        ("ash_zombie", "Ash Zombie", "Humanoid", False),
        ("centurion_spider", "Centurion Spider", "Normal", True),
        ("centurion_sphere", "Centurion Sphere", "Normal", True),
        ("centurion_steam", "Steam Centurion", "Normal", True),
        ("yagrum bagarn", "Yagrum Bagarn", "Humanoid", True),
        ("dagoth gares", "Dagoth Gares", "Humanoid", True),
        ("modded_lizardfolk", "Swamp Speaker", "Humanoid", True),
    ],
)
def test_sentient_mode_keeps_thinking_creatures_and_silences_beasts(record_id, name, creature_type, expected) -> None:
    assert gameplay.creature_can_talk(
        entity_type="Creature", record_id=record_id, name=name, creature_type=creature_type, mode="sentient"
    ) is expected


def test_npcs_always_talk_and_modes_all_none_cover_every_creature() -> None:
    assert gameplay.creature_can_talk(entity_type="NPC", record_id="fargoth", name="Fargoth", mode="none") is True
    assert gameplay.creature_can_talk(entity_type="Creature", record_id="mudcrab", name="Mudcrab", mode="all") is True
    assert gameplay.creature_can_talk(entity_type="Creature", record_id="dremora", name="Dremora", mode="none") is False


def test_filter_speaking_actors_drops_only_silenced_creatures(monkeypatch) -> None:
    monkeypatch.setenv("CREATURE_SPEECH", "sentient")
    actors = [
        {"id": "fargoth", "name": "Fargoth", "type": "NPC"},
        {"id": "mudcrab", "name": "Mudcrab", "type": "Creature", "creature_type": "Normal"},
        {"id": "dremora", "name": "Dremora", "type": "Creature", "creature_type": "Daedra"},
    ]
    kept = [a["id"] for a in gameplay.filter_speaking_actors(actors)]
    assert kept == ["fargoth", "dremora"]
    monkeypatch.setenv("CREATURE_SPEECH", "all")
    assert len(gameplay.filter_speaking_actors(actors)) == 3


def test_dialogue_with_silenced_creature_returns_muted_notice(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CREATURE_SPEECH", "none")
    # World folders are relative to the working directory: keep this test's out of the real game data.
    monkeypatch.chdir(tmp_path)
    resp = json.loads(daemon._process_request_impl("", "test-model", json.dumps({
        "command": "dialogue",
        "prompt": "Greet the player.",
        "npc": "Mudcrab",
        "npc_id": "mudcrab",
        "entity_type": "Creature",
        "world_id": "test_gameplay_switches",
        "target_data": {"creature_type": "Normal"},
    })))
    assert resp["status"] == "muted"
    assert resp["reply"] == ""
    assert resp["muted_actor_id"] == "mudcrab"
    assert "can't talk" in resp["notice"]


# ── Generated names ────────────────────────────────────────────────────────────────────────────────────
def test_generated_names_off_keeps_the_game_name(monkeypatch) -> None:
    monkeypatch.setenv("GENERATED_NAMES_ENABLED", "false")
    effective_id, display = daemon._resolve_actor_identity(
        "test_gameplay_switches", "imperial guard", "Guard 3", race="Imperial", gender="Male",
        role="Guard", entity_type="NPC", instance_id="0x1a2b",
    )
    assert display == "Guard"
    assert effective_id  # each guard still keeps its own memory slot


# ── Language ───────────────────────────────────────────────────────────────────────────────────────────
def test_english_still_strips_to_ascii_but_other_languages_keep_their_letters(monkeypatch) -> None:
    monkeypatch.setenv("AI_REPLY_LANGUAGE", "English")
    # Unchanged English behaviour: accents dropped, smart quotes/dashes made plain.
    assert daemon.clean_utf8_to_ansi("Café “hi” — ok") == 'Caf "hi"  -  ok'
    assert gameplay.language_instruction() == ""

    monkeypatch.setenv("AI_REPLY_LANGUAGE", "Russian")
    assert daemon.clean_utf8_to_ansi("Привет, путник! 🙂") == "Привет, путник! "
    assert "Russian" in gameplay.language_instruction()


# ── Web Control Panel ──────────────────────────────────────────────────────────────────────────────────
def test_panel_saves_switches_and_writes_gameplay_json(tmp_path: Path) -> None:
    (tmp_path / "env_template.txt").write_text("API_PROVIDER=local\n", encoding="utf-8")
    backend = ControlPanelBackend(root=tmp_path)
    result = backend.update_settings({
        "CREATURE_SPEECH": "sentient",
        "GENERATED_NAMES_ENABLED": "false",
        "MIC_TARGET_MODE": "look",
        "HOTKEY_TYPE": "enter",
    })
    assert result["status"] == "ok"
    settings = backend.get_settings()
    assert settings["settings"]["CREATURE_SPEECH"] == "sentient"
    assert settings["settings"]["HOTKEY_TYPE"] == "ENTER"
    assert settings["meta"]["CREATURE_SPEECH"]["kind"] == "choice"
    assert settings["meta"]["GENERATED_NAMES_ENABLED"]["kind"] == "bool"

    config_dir = tmp_path / "Data Files" / "scripts" / "sentient_morrowind" / "config"
    engine_cfg = json.loads((config_dir / "gameplay.json").read_text(encoding="utf-8"))
    assert engine_cfg["creature_speech"] == "sentient"
    assert engine_cfg["generated_names_enabled"] is False
    assert engine_cfg["mic_target_mode"] == "look"
    hotkeys = json.loads((config_dir / "hotkeys.json").read_text(encoding="utf-8"))
    assert hotkeys["HOTKEY_TYPE"] == "ENTER"
    assert hotkeys["HOTKEY_TALK"] == "K"


# ── Custom voices ──────────────────────────────────────────────────────────────────────────────────────
def test_player_supplied_voice_clips_are_picked_up(monkeypatch) -> None:
    monkeypatch.setattr(voice, "_available_speakers", lambda: frozenset({"mw_npc_julan", "mw_darkelfchild_m"}))
    assert voice.resolve_morrowind_speaker("Dark Elf", "male", npc_name="Julan") == "mw_npc_julan"
    assert voice.resolve_morrowind_speaker("Dark Elf Child", "male", npc_name="Little Rano") == "mw_darkelfchild_m"
    assert voice.resolve_morrowind_speaker("Dark Elf Child", "female", npc_name="Little Vena") != "mw_darkelfchild_m"
    monkeypatch.setattr(voice, "_available_speakers", lambda: frozenset())
    assert voice.resolve_morrowind_speaker("dunmer", "female", npc_name="Some Farmer") == "mw_dunmer_f"


# ── Mic-ready signal ───────────────────────────────────────────────────────────────────────────────────
def test_emit_status_reaches_the_active_sink_only() -> None:
    seen: list[dict] = []
    mw_ipc.emit_status({"listening": True})  # no sink: no-op
    mw_ipc.set_status_sink(seen.append)
    try:
        mw_ipc.emit_status({"listening": True})
    finally:
        mw_ipc.set_status_sink(None)
    mw_ipc.emit_status({"listening": True})
    assert seen == [{"listening": True}]


# ── Voice speed ────────────────────────────────────────────────────────────────────────────────────────
def test_voice_speed_defaults_to_natural_pace_and_is_sent_with_each_line(monkeypatch, tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("API_PROVIDER=local\n", encoding="utf-8")
    assert gameplay.voice_speed(env_path=env) == 1.15
    env.write_text("VOICE_SPEED=1.3\n", encoding="utf-8")
    assert gameplay.voice_speed(env_path=env) == 1.3
    env.write_text("VOICE_SPEED=warp\n", encoding="utf-8")
    assert gameplay.voice_speed(env_path=env) == 1.15

    sent: list[dict] = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"RIFF\x00\x00\x00\x00WAVE"

    def fake_urlopen(request, timeout=None):
        sent.append(json.loads(request.data))
        return _Resp()

    class _Cfg:
        class xtts:
            service_url = "http://127.0.0.1:8021"
            language = "en"
            timeout_seconds = 1.0

    monkeypatch.setenv("VOICE_SPEED", "1.2")
    monkeypatch.setattr(voice, "_config", _Cfg)
    monkeypatch.setattr(voice, "urlopen_local", fake_urlopen)
    monkeypatch.setattr(voice, "_xtts_down_until", 0.0)
    monkeypatch.setattr(voice, "ensure_voice_slots", lambda: tmp_path)
    voice._post_xtts("Keep moving, citizen.", "mw_imperial_m", "speed_test")
    assert sent[0]["speed"] == 1.2
    assert sent[0]["speaker_wav"] == "mw_imperial_m"
