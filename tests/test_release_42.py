"""Regression tests for the 4.2 fixes (2026-11-30 issue list).

Covers: the vanilla "Voice"/"Greeting" label feed and its one-time memory repair, action
validation and the new service tags, the game-icon reader (BSA + DDS/TGA -> PNG), and the
Control Panel's unique names, character sheet and quest log.
"""
from __future__ import annotations

import json
import sqlite3
import struct
import sys
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mw_memory  # noqa: E402
from sentient_core.actions import validate_engine_actions  # noqa: E402
from sentient_core.game_assets import GameAssets, Tes3Bsa, _decode_dds, _decode_tga, _encode_png  # noqa: E402
from sentient_core.model_stream import parse_engine_action_tags  # noqa: E402
from sentient_core.web_panel import ControlPanelBackend  # noqa: E402


# ── 1. "Voice" label feed ────────────────────────────────────────────────────

def test_vanilla_labels_are_not_player_speech():
    for label in ("Voice", "greeting", " Dialogue ", "'Voice'"):
        assert mw_memory.is_vanilla_prompt_label(label)
    for spoken in ("hello there", "Background", "join the Mages Guild", ""):
        assert not mw_memory.is_vanilla_prompt_label(spoken) or spoken == ""


def test_short_term_cleanup_drops_label_turns_and_idle_barks():
    turns = [
        {"role": "user", "text": "Voice"}, {"role": "model", "text": "Why walk when you can ride?"},
        {"role": "user", "text": "Greeting"}, {"role": "model", "text": "Hello, traveler."},
        {"role": "user", "text": "Tell me about the guild"}, {"role": "model", "text": "It is old."},
        {"role": "model", "text": "Valerian: The Voice is no mere myth, lady."},
    ]
    cleaned, removed = mw_memory.clean_short_term_turns(turns)
    texts = [t["text"] for t in cleaned]
    assert "Voice" not in texts and "Why walk when you can ride?" not in texts
    assert "Hello, traveler." in texts and "Tell me about the guild" in texts
    assert not any("Voice is no mere myth" in t for t in texts)
    assert removed == 4


def test_actor_names_export_retries_openmw_vfs_lock(tmp_path, monkeypatch):
    """OpenMW may hold actor_names.json open for a moment during its poll."""
    output = tmp_path / "actor_names.json"
    output.write_text('{"world_id":"old","names":{}}', encoding="utf-8")
    monkeypatch.setattr(mw_memory, "get_actor_names_export_path", lambda: str(output))

    real_replace = mw_memory.os.replace
    attempts = {"count": 0}

    def locked_replace(source, destination):
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise PermissionError(5, "file is temporarily locked", destination)
        return real_replace(source, destination)

    monkeypatch.setattr(mw_memory.os, "replace", locked_replace)
    assert mw_memory.export_active_actor_names("") == {}
    assert json.loads(output.read_text(encoding="utf-8"))["world_id"] == ""
    assert attempts["count"] == 3


def test_voice_sentences_are_stripped_but_real_words_survive():
    strip = mw_memory._strip_voice_sentences
    assert strip("He asked about the 'Voice'. Then he left.") == "Then he left."
    assert strip("Echoes of the Voice") == ""
    assert strip("While inquiring about the 'V...") == ""
    assert strip("Vivec's city is grand.") == "Vivec's city is grand."
    assert strip("She has a soft voice.") == "She has a soft voice."


def test_repair_runs_once_and_cleans_every_table(tmp_path):
    db = sqlite3.connect(tmp_path / "morrowind_ai.db")
    for stmt in mw_memory._SCHEMA_STMTS:
        db.execute(stmt)
    db.execute("INSERT INTO character_memory VALUES (?,?,?,?,?,?)", (
        "w", "fargoth", "He fears the Voice. He likes rings.", json.dumps(["Talk of the 'Voice' spread."]),
        json.dumps([{"role": "user", "text": "Voice"}, {"role": "model", "text": "Grumbles."}]), json.dumps([]),
    ))
    db.execute("INSERT INTO action_logs VALUES (?,?,?,?)", ("w", "", "[]", json.dumps([
        "Booska spoke with Fargoth about 'Voice', who responded: \"Grumbles.\"",
        "Booska spoke with Arrille about 'Greeting', who responded: \"Welcome.\"",
        "Guard voiced in Seyda Neen: \"What's this about?\"",
    ])))
    db.execute("INSERT INTO custom_quests (quest_id, world_id, title, description, status) VALUES (?,?,?,?,?)",
               ("q1", "w", "Echoes of the Voice", "Find out", "offered"))
    db.execute("INSERT INTO custom_quests (quest_id, world_id, title, description, status) VALUES (?,?,?,?,?)",
               ("q2", "w", "Fargoth's Ring", "Find the ring", "offered"))
    db.commit()

    stats = mw_memory.repair_vanilla_prompt_feed(db)
    assert stats["turns"] == 2 and stats["quests_removed"] == 1
    lt, chunks, st = db.execute("SELECT long_term_summary, intermediate_chunks, short_term FROM character_memory").fetchone()
    assert lt == "He likes rings." and json.loads(chunks) == [] and json.loads(st) == []
    log = json.loads(db.execute("SELECT short_term FROM action_logs").fetchone()[0])
    assert log == ["Arrille greeted Booska: \"Welcome.\"", "Guard called out in Seyda Neen: \"What's this about?\""]
    assert [r[0] for r in db.execute("SELECT quest_id FROM custom_quests")] == ["q2"]
    assert mw_memory.repair_vanilla_prompt_feed(db) == {"skipped": True}


# ── 2. Actions ───────────────────────────────────────────────────────────────

def test_new_service_tags_parse_and_leave_clean_speech():
    clean, acts = parse_engine_action_tags("Let me see to that. [HEAL] Pay the fine first. [PARDON] [TRAIN: Long Blade] [NOTE]")
    assert clean == "Let me see to that. Pay the fine first."
    assert {"action": "heal"} in acts and {"action": "pardon"} in acts
    assert {"action": "train_skill", "skill": "Long Blade"} in acts
    assert not any(a["action"] == "create_note" for a in acts)


def test_actions_are_resolved_and_bounded_by_the_speaker():
    acts = [
        {"action": "teach_spell", "spell_id": "Fireball"},
        {"action": "teach_spell", "spell_id": "Mega Death Ray"},
        {"action": "faction_join", "faction_id": "mages guild"},
        {"action": "train_skill", "skill": "long blade"},
        {"action": "pardon"}, {"action": "heal"},
    ]
    healer, why = validate_engine_actions(acts, {"class": "Healer", "faction": "Mages Guild (Associate)"})
    kinds = [a["action"] for a in healer]
    assert kinds.count("teach_spell") == 1 and "pardon" not in kinds and "heal" in kinds
    spell = next(a for a in healer if a["action"] == "teach_spell")
    assert spell["spell_id"] == "fireball" and spell["spell_name"] == "Fireball"
    join = next(a for a in healer if a["action"] == "faction_join")
    assert join["faction_id"] == "Mages Guild"
    train = next(a for a in healer if a["action"] == "train_skill")
    assert train["skill"] == "longblade" and train["skill_index"] == 5
    assert any("Mega Death Ray" in w for w in why)

    guard, _ = validate_engine_actions(acts, {"class": "Guard", "faction": "Imperial Legion (Trooper)"})
    kinds = [a["action"] for a in guard]
    assert "pardon" in kinds and "heal" not in kinds and "faction_join" not in kinds


# ── 3. Game icons from the player's own data ─────────────────────────────────

def _dxt1_4x4_red() -> bytes:
    header = bytearray(128)
    header[0:4] = b"DDS "
    struct.pack_into("<I", header, 4, 124)
    struct.pack_into("<II", header, 12, 4, 4)            # height, width
    struct.pack_into("<I", header, 80, 0x4)              # pixel format: FourCC
    header[84:88] = b"DXT1"
    block = struct.pack("<HHI", 0xF800, 0xF800, 0)       # both colours pure red, all texels colour 0
    return bytes(header) + block


def _tga_2x1() -> bytes:
    head = struct.pack("<BBBHHBHHHHBB", 0, 0, 2, 0, 0, 0, 0, 0, 2, 1, 24, 0x20)
    return head + bytes((255, 0, 0, 0, 255, 0))           # BGR: blue, green


def _make_bsa(path: Path, files: dict[str, bytes]) -> None:
    names = list(files)
    blob = b"".join(n.encode() + b"\x00" for n in names)
    name_offsets, off = [], 0
    for n in names:
        name_offsets.append(off)
        off += len(n) + 1
    count = len(names)
    hash_offset = 12 * count + len(blob)
    records, data, pos = [], b"", 0
    for n in names:
        records.append(struct.pack("<II", len(files[n]), pos))
        data += files[n]
        pos += len(files[n])
    with open(path, "wb") as fh:
        fh.write(struct.pack("<III", 0x100, hash_offset, count))
        fh.write(b"".join(records))
        fh.write(struct.pack(f"<{count}I", *name_offsets))
        fh.write(blob)
        fh.write(b"\x00" * 8 * count)
        fh.write(data)


def test_decoders_produce_correct_pixels_and_png():
    w, h, rgba = _decode_dds(_dxt1_4x4_red())
    assert (w, h) == (4, 4) and rgba[:4] == bytes((255, 0, 0, 255))
    w, h, rgba = _decode_tga(_tga_2x1())
    assert (w, h) == (2, 1) and rgba[:4] == bytes((0, 0, 255, 255)) and rgba[4:8] == bytes((0, 255, 0, 255))
    png = _encode_png(w, h, rgba)
    assert png.startswith(b"\x89PNG\r\n\x1a\n") and zlib.decompress(png[png.index(b"IDAT") + 4:-16])


def test_icons_are_read_from_bsa_and_loose_files(tmp_path):
    data = tmp_path / "Data Files"
    (data / "Icons" / "k").mkdir(parents=True)
    _make_bsa(data / "Morrowind.bsa", {"icons\\s\\tx_s_heal.dds": _dxt1_4x4_red()})
    (data / "Icons" / "k" / "combat_axe.tga").write_bytes(_tga_2x1())
    assert "icons\\s\\tx_s_heal.dds" in Tes3Bsa(data / "Morrowind.bsa").index
    assets = GameAssets(tmp_path)
    assert assets.png("s\\tx_s_heal.tga").startswith(b"\x89PNG")       # record path, .tga -> .dds in archive
    assert assets.png("Icons/k/combat_axe.dds").startswith(b"\x89PNG")  # loose file, other extension
    assert assets.png("icons/k/missing.dds") is None
    assert assets.png("..\\..\\secret.dds") is None


# ── 4. Control Panel ─────────────────────────────────────────────────────────

def _panel_world(tmp_path: Path) -> tuple[ControlPanelBackend, Path]:
    wid = "world_Booska_1796056654_1"
    wdir = tmp_path / "Data Files" / "scripts" / "sentient_morrowind" / "worlds" / wid
    wdir.mkdir(parents=True)
    db = sqlite3.connect(wdir / "morrowind_ai.db")
    for stmt in mw_memory._SCHEMA_STMTS:
        db.execute(stmt)
    db.execute("INSERT INTO character_names VALUES (?,?,?)", (wid, "hlaalu guard#0x1", "Favena Velas (Hlaalu Guard)"))
    db.execute("INSERT INTO character_memory VALUES (?,?,?,?,?,?)", (wid, "hlaalu guard#0x1", "", "[]", "[]", "[]"))
    db.execute("INSERT INTO character_memory VALUES (?,?,?,?,?,?)", (wid, "Narrator", "", "[]", "[]", "[]"))
    db.execute("INSERT INTO custom_quests (quest_id, world_id, title, description, giver_npc_id, status) VALUES (?,?,?,?,?,?)",
               ("organic_1", wid, "The Scent of Ash", "Find the source", "hlaalu guard#0x1", "offered"))
    db.commit()
    db.close()
    (wdir / "organic_quests.json").write_text(json.dumps([
        {"quest_id": "quest_9", "title": "The Scent of Ash", "giver_entity_id": "hlaalu guard#0x1", "objectives": ["Find the source"]},
    ]), encoding="utf-8")
    (wdir / "character_sheet.json").write_text(json.dumps({
        "name": "Booska", "attributes": [{"id": "strength", "name": "Strength", "base": 50, "current": 50}],
        "quests": [{"name": "Report to Caius Cosades", "finished": False, "latest": "Go to Balmora."}],
    }), encoding="utf-8")
    backend = ControlPanelBackend(tmp_path)
    backend._active_world_override = wid
    return backend, wdir


def test_memories_show_generated_unique_names_not_record_names(tmp_path):
    backend, _ = _panel_world(tmp_path)
    actors = backend.get_memories()["actors"]
    guard = next(a for a in actors if a["npc_id"] == "hlaalu guard#0x1")
    assert guard["display_name"] == "Favena Velas (Hlaalu Guard)" and guard["vanilla_name"] == "Hlaalu Guard"
    assert not any(a["npc_id"] == "Narrator" for a in actors)          # system slots are not people
    assert backend.get_memories(query="favena")["actors"][0]["npc_id"] == "hlaalu guard#0x1"


def test_quest_log_merges_journal_and_dedupes_organic_quests(tmp_path):
    backend, _ = _panel_world(tmp_path)
    quests = backend.get_quests()
    assert [q["name"] for q in quests["journal_active"]] == ["Report to Caius Cosades"]
    assert [q["title"] for q in quests["organic_active"]] == ["The Scent of Ash"]
    assert quests["organic_active"][0]["giver"] == "Favena Velas (Hlaalu Guard)"
    backend.update_quest_status("", "organic_1", "completed")
    assert [q["title"] for q in backend.get_quests()["organic_done"]] == ["The Scent of Ash"]


def test_character_sheet_adds_attribute_icons(tmp_path):
    backend, _ = _panel_world(tmp_path)
    sheet = backend.get_character()
    assert sheet["has_sheet"] is True
    assert sheet["attributes"][0]["icon"] == "icons\\k\\attribute_strength.dds"


def test_character_and_status_report_live_gold_bounty_and_reputation_over_stale_sheet(tmp_path):
    backend, wdir = _panel_world(tmp_path)
    (wdir / "character_sheet.json").write_text(json.dumps({
        "name": "Booska", "level": 1, "bounty": 0, "reputation": 0,
        "factions": [{"id": "blades", "name": "Blades", "rank": 0, "rank_name": "Novice"}],
    }), encoding="utf-8")
    (wdir / "environment.json").write_text(json.dumps({
        "active_cell": "Balmora",
        "player": {
            "name": "Booska", "level": 2, "bounty": 40, "reputation": 3,
            "inventory": [
                {"name": "Gold", "id": "gold_001", "count": 93},
                {"name": "Iron Dagger", "id": "chargen dagger", "count": 1},
            ],
            "factions": [
                {"id": "blades", "name": "Blades", "rank": 1, "rank_name": "Apprentice"},
                {"id": "mages guild", "name": "Mages Guild", "rank": 0, "rank_name": "Associate"},
            ],
        },
    }), encoding="utf-8")
    sheet = backend.get_character()
    assert sheet["gold"] == 93
    assert sheet["bounty"] == 40
    assert sheet["reputation"] == 3
    assert sheet["level"] == 2
    assert len(sheet["factions"]) == 2
    assert next(f for f in sheet["factions"] if f["id"] == "blades")["rank_name"] == "Apprentice"
    status = backend.get_status()
    assert status["player"]["gold"] == 93
    assert status["player"]["bounty"] == 40


def test_character_hydrates_birthsign_class_and_magic_from_environment_when_sheet_absent(tmp_path):
    wid = "world_Booska_mwse_session"
    wdir = tmp_path / "Data Files" / "scripts" / "sentient_morrowind" / "worlds" / wid
    wdir.mkdir(parents=True)
    (wdir / "environment.json").write_text(json.dumps({
        "active_cell": "Hawia Egg Mine",
        "player": {
            "name": "Booska", "race": "Dark Elf", "gender": "male", "class": "Acrobat", "level": 1,
            "bounty": 0, "reputation": 0,
            "skills": {"Acrobatics": 35, "Athletics": 35, "Marksman": 40, "Sneak": 35, "Unarmored": 30, "Block": 5},
            "powers": [{"id": "ancestor guardian", "name": "Ancestor Guardian", "description": ""}],
            "passive_abilities": [
                {"id": "resist fire_75", "name": "Resist Fire", "description": ""},
                {"id": "elfborn ability", "name": "Elfborn", "description": ""},
            ],
            "known_spells": [],
            "inventory": [{"id": "Gold_001", "name": "Gold", "count": 53}],
            "telemetry": {"facing": {"source": "mwse_player_orientation"}},
        },
    }), encoding="utf-8")
    backend = ControlPanelBackend(tmp_path)
    backend._active_world_override = wid
    sheet = backend.get_character()
    assert sheet["engine"] == "mwse"
    assert sheet["gold"] == 53
    assert sheet["has_sheet"] is True
    assert sheet["birthsign"]["name"] == "The Apprentice"
    assert sheet["class"]["specialization"] == "stealth"
    assert "Acrobatics" in sheet["class"]["major"] and "Light Armor" in sheet["class"]["minor"]
    assert any(s["name"] == "Acrobatics" and s["group"] == "major" and s["icon"] for s in sheet["skills"])
    assert [p["name"] for p in sheet["powers"]] == ["Ancestor Guardian"]
    assert {a["name"] for a in sheet["abilities"]} == {"Resist Fire", "Elfborn"}
    assert len(sheet["active_effects"]) == 3
