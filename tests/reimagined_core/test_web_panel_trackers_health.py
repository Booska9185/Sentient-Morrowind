"""4.1 control panel: save/session facts, trackers, live feed, health check, active-session delete guard."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from sentient_core.memory import MemoryStore
from sentient_core.web_panel import ControlPanelBackend, describe_world


def _worlds(tmp_path: Path) -> Path:
    root = tmp_path / "Data Files" / "scripts" / "sentient_morrowind" / "worlds"
    root.mkdir(parents=True)
    return root


def _legacy_db(folder: Path, world_id: str, memories: int = 1, foreign: int = 0) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(folder / "morrowind_ai.db")
    try:
        conn.execute("CREATE TABLE character_memory (world_id TEXT, npc_id TEXT, long_term_summary TEXT, "
                     "intermediate_chunks TEXT, short_term TEXT, permanent_entries TEXT)")
        conn.execute("CREATE TABLE quest_logs (world_id TEXT PRIMARY KEY, long_term_summary TEXT, "
                     "intermediate_chunks TEXT, short_term TEXT)")
        for i in range(memories):
            conn.execute("INSERT INTO character_memory VALUES (?, ?, '', '[]', '[]', '[]')", (world_id, f"npc{i}"))
        for i in range(foreign):
            conn.execute("INSERT INTO character_memory VALUES ('world_Other', ?, '', '[]', '[]', '[]')", (f"old{i}",))
        conn.execute("INSERT INTO quest_logs VALUES (?, '', '[]', ?)",
                     (world_id, json.dumps(["Journal: Fargoth thanked me for his ring."])))
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("world_id, expected", [
    ("world_Booska_1795920063_2", {"character": "Booska", "is_session": False, "parent_save": ""}),
    ("world_Booska_1795920063_2_session_1796046961_1",
     {"character": "Booska", "is_session": True, "parent_save": "world_Booska_1795920063_2"}),
    ("world_Booska_2026_11_28_20_26_23_2_session_2026_11_30_07_47_52_1",
     {"character": "Booska", "is_session": True, "parent_save": "world_Booska_2026_11_28_20_26_23_2"}),
    ("world_Mr_Smith_2026_11_30_10_00_00_1", {"character": "Mr Smith", "is_session": False, "parent_save": ""}),
    ("world_Traveler", {"character": "", "is_session": False, "parent_save": ""}),
])
def test_describe_world_reads_both_engines_id_schemes(world_id, expected):
    facts = describe_world(world_id)
    for key, value in expected.items():
        assert facts[key] == value, (world_id, key, facts)
    if expected["character"]:
        assert facts["created"].startswith("2026-11-"), facts


def test_mwse_session_time_is_the_session_stamp_not_the_save_stamp():
    facts = describe_world("world_Booska_2026_11_28_20_26_23_2_session_2026_11_30_07_47_52_1")
    assert facts["created"] == "2026-11-30T07:47:52"


def test_timelines_mark_saves_and_sessions_and_the_active_session_cannot_be_deleted(tmp_path):
    worlds = _worlds(tmp_path)
    save, session = "world_Booska_2026_11_28_20_26_23_2", "world_Booska_2026_11_28_20_26_23_2_session_2026_11_30_07_47_52_1"
    _legacy_db(worlds / save, save)
    (worlds / save / ".frozen").write_text("locked")
    _legacy_db(worlds / session, session)
    (worlds / ".active_world.json").write_text(json.dumps({"world_id": session}))
    panel = ControlPanelBackend(root=tmp_path)

    rows = {w["world_id"]: w for w in panel.get_timelines()["worlds"]}
    assert rows[save]["is_save"] and not rows[save]["is_session"]
    assert rows[session]["is_session"] and rows[session]["parent_save"] == save and rows[session]["is_active"]

    with pytest.raises(ValueError):
        panel.delete_timeline_branch(session)
    assert (worlds / session).is_dir()
    assert panel.delete_timeline_branch(save)["status"] == "deleted_world"


def test_world_view_includes_the_quest_journal_and_inventory_trackers(tmp_path):
    worlds = _worlds(tmp_path)
    wid = "world_Booska_1796000000_session_1796000000_1"
    _legacy_db(worlds / wid, wid)
    (worlds / wid / "environment.json").write_text(json.dumps({
        "active_cell": "Seyda Neen", "weather": "Clear", "game_time": "Day 16",
        "player": {"gold": 250, "bounty": 40, "level": 3,
                   "factions": [{"name": "Fighters Guild", "rank_name": "Apprentice"}],
                   "inventory": [{"name": "Iron Longsword", "count": 1}], "equipment": ["Iron Longsword"]},
    }))
    world = ControlPanelBackend(root=tmp_path).get_world(world_id=wid)
    assert world["journal"]["short_term"] == ["Journal: Fargoth thanked me for his ring."]
    assert world["tracked"]["gold"] == 250 and world["tracked"]["bounty"] == 40
    assert world["tracked"]["inventory"][0]["name"] == "Iron Longsword"
    assert world["tracked"]["equipment"] == ["Iron Longsword"]  # legacy key still read


def test_feed_returns_only_plain_feed_lines(tmp_path):
    _worlds(tmp_path)
    (tmp_path / "daemon_debug.log").write_text(
        "[AI CORE HUB] noise\n[FEED] 08:14:07  Booska: I found your ring.\n[SENTIENT CONTEXT] noise\n"
        "[FEED] 08:14:08  Fargoth: My ring! (1.2 s)\n", encoding="utf-8")
    lines = ControlPanelBackend(root=tmp_path).get_feed()["lines"]
    assert lines == ["08:14:07  Booska: I found your ring.", "08:14:08  Fargoth: My ring! (1.2 s)"]


def test_health_check_passes_clean_worlds_and_flags_real_problems(tmp_path):
    worlds = _worlds(tmp_path)
    good = "world_Booska_1796000100_2"
    _legacy_db(worlds / good, good, memories=3)
    (worlds / good / ".frozen").write_text("locked")
    (worlds / ".active_world.json").write_text(json.dumps({"world_id": good}))
    panel = ControlPanelBackend(root=tmp_path)
    clean = panel.get_health()
    assert clean["ok"] and clean["totals"]["saves"] == 1 and clean["totals"]["memories"] == 3
    assert not [f for f in clean["findings"] if f["level"] != "info"]

    # Memories labelled with another save, a stray folder, a damaged database, and a save written after saving.
    _legacy_db(worlds / "world_Booska_1796000200_3", "world_Booska_1796000200_3", foreign=2)
    (worlds / "w").mkdir()
    broken = worlds / "world_Booska_1796000300_4"
    broken.mkdir()
    (broken / "morrowind_ai.db").write_bytes(b"this is not a database" * 100)
    late = "world_Booska_1796000400_5"
    (worlds / late).mkdir()
    store = MemoryStore(str(worlds / late / "sentient_core.db"), timeline_id=late)
    try:
        store.append(event_type="request.save_game", payload={})
        store.save(name=late, metadata={})
        store.append(event_type="dialogue", payload={"text": "after the save"},
                     occurred_at="2099-01-01T00:00:00+00:00")  # Windows clock ticks can tie with the save
    finally:
        store.close()
    (worlds / late / ".frozen").write_text("locked")

    report = panel.get_health()
    texts = {(f["world_id"], f["level"]): f["text"] for f in report["findings"]}
    assert not report["ok"]
    assert "another save's id" in texts[("world_Booska_1796000200_3", "warn")]
    assert ("w", "warn") in texts
    assert report["totals"]["damaged"] == 1 and ("world_Booska_1796000300_4", "error") in texts
    assert "after it was saved" in texts[(late, "error")]
