"""Full playthrough: every tracker across new game -> talk -> save -> continue -> load, on both engines.

Payloads use the exact shape and world-id scheme each engine sends (sent_serialize.lua for OpenMW,
core/main.lua for MWSE) and go through the same path as the live game: canonical recording
(mw_ipc._record_canonical -> main.ingest_live_payload) and then main.process_request. The model is a
local fake, so this runs offline and is deterministic.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

import main as daemon
import mw_ipc
import mw_memory
from sentient_core import dm_director
from sentient_core.compat import LegacyRuntimeBridge
from sentient_core.memory import MemoryStore
from sentient_core.web_panel import ControlPanelBackend

ROOT = Path(__file__).resolve().parents[2]
MODEL = "google/gemma-4-12b-qat"

# Each engine's world-id scheme, copied from its Lua.
ENGINES = {
    # OpenMW: new game -> world_<Name>_<now>_session_<now>_<n>; save -> world_<Name>_<now>_<n>
    "openmw": {
        "new": "world_Booska_1796000000_session_1796000000_1",
        "save1": "world_Booska_1796000100_2",
        "after_save1": "world_Booska_1796000100_2_session_1796000100_2",
        "save2": "world_Booska_1796000200_3",
        "after_save2": "world_Booska_1796000200_3_session_1796000200_3",
        "load1": "world_Booska_1796000100_2_session_1796000300_4",
        "load2": "world_Booska_1796000200_3_session_1796000400_5",
    },
    # MWSE: new game -> world_<Name>_<date>_session_<date>_<n>; save -> world_<Name>_<date>_<n>
    "mwse": {
        "new": "world_Booska_2026_11_30_10_00_00_session_2026_11_30_10_00_00_1",
        "save1": "world_Booska_2026_11_30_10_01_00_2",
        "after_save1": "world_Booska_2026_11_30_10_01_00_2_session_2026_11_30_10_01_00",
        "save2": "world_Booska_2026_11_30_10_02_00_3",
        "after_save2": "world_Booska_2026_11_30_10_02_00_3_session_2026_11_30_10_02_00",
        "load1": "world_Booska_2026_11_30_10_01_00_2_session_2026_11_30_10_03_00_4",
        "load2": "world_Booska_2026_11_30_10_02_00_3_session_2026_11_30_10_04_00_5",
    },
}

FARGOTH = {"id": "fargoth", "name": "Fargoth", "type": "NPC", "race": "Wood Elf", "gender": "male",
           "class": "Commoner", "distance": 150, "distance_to_player": 150, "los_to_player": True,
           "detected_player": True}
ARRILLE = {"id": "arrille", "name": "Arrille", "type": "NPC", "race": "High Elf", "gender": "male",
           "class": "Trader", "distance": 300, "distance_to_player": 300, "los_to_player": True,
           "detected_player": True}


def _player(cell="Seyda Neen", factions=None, gold=100, bounty=0):
    return {
        "name": "Booska", "race": "Dark Elf", "gender": "Male", "class": "Adventurer", "level": 3,
        "cell": cell, "health": 80, "magicka": 40, "fatigue": 120, "gold": gold, "bounty": bounty,
        "skills": {"Long Blade": 30, "Speechcraft": 25}, "attributes": {"Strength": 40},
        "factions": factions if factions is not None else [{"name": "Fighters Guild", "rank": 1, "rank_name": "Apprentice"}],
        "inventory": [{"id": "iron longsword", "name": "Iron Longsword", "count": 1}],
        "equipment": ["Iron Longsword"],
    }


def _base(world_id, **extra):
    req = {"world_id": world_id, "active_cell": "Seyda Neen", "weather": "Clear", "game_time": "Day 16, 9:00",
           "player_data": _player(), "nearby_entities": [FARGOTH, ARRILLE]}
    req.update(extra)
    return req


class Game:
    """Sends payloads the way mw_ipc does in the live daemon."""

    def __init__(self, engine):
        self.engine = engine
        self.counter = 0
        self.prompts: list[str] = []

    def send(self, payload):
        self.counter += 1
        payload = dict(payload)
        payload.setdefault("request_id", f"{self.engine}_{self.counter}")
        raw = json.dumps(payload)
        mw_ipc._record_canonical(raw, self.engine)
        out = daemon.process_request("", MODEL, raw)
        return json.loads(out) if out else {}

    def talk(self, world_id, npc, text):
        return self.send(_base(world_id, command="dialogue", prompt=text, npc=npc["name"], npc_id=npc["id"],
                               entity_type="NPC", intelligence="50", system_prompt="", target_data=npc))

    def save(self, frozen, prev_session, new_session, **extra):
        return self.send(_base(frozen, command="save_game", parent_world_id=prev_session,
                               new_session_id=new_session, save_id=frozen, **extra))

    def load(self, session, save_id, **extra):
        # The engine reports the loaded save's own character state (factions, gold...) with the load.
        return self.send(_base(session, command="load_game", parent_world_id=save_id or "", save_id=save_id or "", **extra))


def _memory_texts(world_id, npc_id):
    mem = daemon.load_memory(world_id, npc_id)
    texts = [e.get("text", "") if isinstance(e, dict) else str(e) for e in mem.get("short_term", [])]
    return " | ".join(texts + list(mem.get("permanent_entries", [])) + [mem.get("long_term_summary", "")])


def _quest_texts(world_id):
    ql = daemon.load_quest_log(world_id)
    return " | ".join(ql.get("short_term", []) + list(ql.get("intermediate_chunks", [])) + [ql.get("long_term_summary", "")])


def _action_texts(world_id):
    al = daemon.load_action_log(world_id)
    return " | ".join(al.get("short_term", []) + list(al.get("intermediate_chunks", [])) + [al.get("long_term_summary", "")])


def _env(worlds_root, world_id):
    return json.loads((worlds_root / world_id / "environment.json").read_text(encoding="utf-8"))


def _folder_fingerprint(folder: Path):
    """Content hash of a world folder, reading SQLite logically so WAL checkpoints don't count as changes."""
    digest = {}
    for path in sorted(folder.iterdir()):
        if path.name.endswith(("-wal", "-shm", "-journal")) or path.is_dir():
            continue
        if path.suffix == ".db":
            conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
            try:
                dump = "\n".join(conn.iterdump())
            finally:
                conn.close()
            digest[path.name] = hashlib.sha256(dump.encode("utf-8")).hexdigest()
        else:
            digest[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return digest


@pytest.fixture()
def worlds_root(tmp_path, monkeypatch):
    root = tmp_path / "Data Files" / "scripts" / "sentient_morrowind" / "worlds"
    root.mkdir(parents=True)
    wdir = lambda wid: str(root / daemon.sanitize_world_id(wid))
    monkeypatch.setattr(daemon, "get_world_dir", wdir)
    monkeypatch.setattr(mw_memory, "get_world_dir", wdir)

    class _Done:
        def result(self, timeout=None):
            return None

    def _inline(fn, *args, **kwargs):  # background compression runs now, so trackers are final on return
        fn(*args, **kwargs)
        return _Done()

    monkeypatch.setattr(daemon.bg_executor, "submit", _inline)
    monkeypatch.setattr(daemon, "_canonical_bridge", LegacyRuntimeBridge(root=tmp_path))
    monkeypatch.setattr(mw_ipc, "_ingest_payload", daemon.ingest_live_payload)
    monkeypatch.setitem(daemon.sentient_voice.VOICE_CONFIG, "tts_enabled", False)
    monkeypatch.setattr(mw_ipc, "update_chat_layout", lambda *a, **k: None)
    monkeypatch.chdir(tmp_path)  # anything that still writes relative paths lands in the sandbox

    def _reply(_key, _model, system_prompt, history, **_kw):
        last = ""
        if history:
            item = history[-1]
            if isinstance(item, dict):
                parts = item.get("parts") or [{"text": item.get("content") or item.get("text") or ""}]
                last = " ".join(str(p.get("text", "")) if isinstance(p, dict) else str(p) for p in parts)
        if "ring" in last.lower():
            return "Fargoth: My ring! You found it? Thank you, friend."
        if "fool" in last.lower():
            return "Fargoth: How dare you call me that. I will remember this."
        return "Fargoth: Greetings, outlander."

    def _single(_key, _model, prompt, **_kw):
        if "json" in prompt.lower():
            return json.dumps({"summary": "Booska dealt with Fargoth in Seyda Neen.", "action": "continue",
                               "group_index": 0, "npc_id": "", "direction": "Keep talking."})
        return "Booska dealt with Fargoth in Seyda Neen."

    monkeypatch.setattr(daemon, "call_gemini_api", _reply)
    monkeypatch.setattr(daemon, "call_openai_compatible_api", lambda _u, k, m, s, h, **kw: _reply(k, m, s, h, **kw))
    monkeypatch.setattr(daemon, "call_gemini_single_prompt", _single)
    daemon._conversations.clear()
    daemon.clear_recent_player_sightings()
    dm_director.reset_listen_scene_history()
    yield root
    daemon._conversations.clear()


@pytest.mark.parametrize("engine", sorted(ENGINES))
def test_full_playthrough_trackers_survive_save_continue_and_load(engine, worlds_root):
    ids = ENGINES[engine]
    game = Game(engine)

    # 1. New game (no parent save).
    assert game.load(ids["new"], "")["status"] == "ok"
    assert json.loads((worlds_root / ".active_world.json").read_text())["world_id"] == ids["new"]

    # 2. Talk to Fargoth: AI reply + NPC memory.
    reply = game.talk(ids["new"], FARGOTH, "I found your ring, Fargoth.")
    assert "ring" in json.dumps(reply).lower(), reply
    assert "I found your ring" in _memory_texts(ids["new"], "fargoth")

    # 3. Vanilla topic with Arrille -> NPC memory + action log.
    assert game.send({"command": "record_dialogue", "world_id": ids["new"], "npc": "Arrille", "npc_id": "arrille",
                      "prompt": "latest rumors", "reply": "They say a smuggler hides near the lighthouse."})["status"] == "ok"
    assert "smuggler hides near the lighthouse" in _memory_texts(ids["new"], "arrille")
    assert "Arrille" in _action_texts(ids["new"])

    # 4. Journal + kill events -> quest log, chronicle, legend.
    game.send(_base(ids["new"], command="record_event", event="Quest Journal Updated: Fargoth thanked me for his ring."))
    game.send(_base(ids["new"], command="record_event", event="Mudcrab was killed by Booska"))
    assert "Fargoth thanked me for his ring" in _quest_texts(ids["new"])
    snap = dm_director.load_dm_snapshot(ids["new"], npc_id="fargoth", active_cell="Seyda Neen")
    assert any("Mudcrab was killed by Booska" in c for c in snap["chronicle"])

    # 5. Environment tracker: cell, factions, gold.
    game.send(_base(ids["new"], command="sync_environment", active_cell="Seyda Neen, Arrille's Tradehouse",
                    player_data=_player(cell="Seyda Neen, Arrille's Tradehouse", gold=250)))
    env = _env(worlds_root, ids["new"])
    assert env["active_cell"] == "Seyda Neen, Arrille's Tradehouse"
    assert env["player"]["gold"] == 250
    assert env["player"]["factions"][0]["name"] == "Fighters Guild"

    # 6. SAVE 1 -> frozen save1, play continues on after_save1.
    assert game.save(ids["save1"], ids["new"], ids["after_save1"])["status"] == "ok"
    assert (worlds_root / ids["save1"] / ".frozen").exists()
    for wid in (ids["save1"], ids["after_save1"]):
        assert "I found your ring" in _memory_texts(wid, "fargoth"), wid
        assert "smuggler" in _memory_texts(wid, "arrille"), wid
        assert "Fargoth thanked me" in _quest_texts(wid), wid
        conn = sqlite3.connect(worlds_root / wid / "morrowind_ai.db")
        try:
            keyed = {r[0] for r in conn.execute("SELECT DISTINCT world_id FROM character_memory")}
        finally:
            conn.close()
        assert keyed == {wid}, (wid, keyed)  # rows rekeyed to their own folder
    save1_print = _folder_fingerprint(worlds_root / ids["save1"])

    # 7. Continue after save 1: insult Fargoth, new journal entry, join Mages Guild, lose gold.
    game.talk(ids["after_save1"], FARGOTH, "You are a fool, Fargoth.")
    game.send(_base(ids["after_save1"], command="record_event", event="Quest Journal Updated: Fargoth now hates me."))
    joined = [{"name": "Fighters Guild", "rank": 1, "rank_name": "Apprentice"},
              {"name": "Mages Guild", "rank": 0, "rank_name": "Associate"}]
    game.send(_base(ids["after_save1"], command="sync_environment", player_data=_player(factions=joined, gold=40)))
    assert "You are a fool" in _memory_texts(ids["after_save1"], "fargoth")

    # 8. SAVE 2.
    assert game.save(ids["save2"], ids["after_save1"], ids["after_save2"],
                     player_data=_player(factions=joined, gold=40))["status"] == "ok"
    save2_print = _folder_fingerprint(worlds_root / ids["save2"])
    assert _folder_fingerprint(worlds_root / ids["save1"]) == save1_print, "save 1 changed after it was frozen"

    # 9. LOAD save 1: everything after save 1 must be gone.
    assert game.load(ids["load1"], ids["save1"])["status"] == "ok"
    far = _memory_texts(ids["load1"], "fargoth")
    assert "I found your ring" in far and "You are a fool" not in far
    quests = _quest_texts(ids["load1"])
    assert "Fargoth thanked me" in quests and "Fargoth now hates me" not in quests
    env = _env(worlds_root, ids["load1"])
    assert [f["name"] for f in env["player"]["factions"]] == ["Fighters Guild"]
    assert json.loads((worlds_root / ".active_world.json").read_text())["world_id"] == ids["load1"]

    # 10. New play on the loaded branch must not leak into either save.
    game.talk(ids["load1"], FARGOTH, "Tell me about the ring again.")
    assert "Tell me about the ring again" in _memory_texts(ids["load1"], "fargoth")
    assert _folder_fingerprint(worlds_root / ids["save1"]) == save1_print, "save 1 changed by a later load"
    assert _folder_fingerprint(worlds_root / ids["save2"]) == save2_print, "save 2 changed by a later load"

    # 11. LOAD save 2: post-save-1 history is back, the load-1 branch is not.
    assert game.load(ids["load2"], ids["save2"], player_data=_player(factions=joined, gold=40))["status"] == "ok"
    far = _memory_texts(ids["load2"], "fargoth")
    assert "You are a fool" in far and "Tell me about the ring again" not in far
    assert "Fargoth now hates me" in _quest_texts(ids["load2"])
    env = _env(worlds_root, ids["load2"])
    assert [f["name"] for f in env["player"]["factions"]] == ["Fighters Guild", "Mages Guild"]
    assert env["player"]["gold"] == 40

    # 12. Canonical event store: each loaded branch is its own writable timeline in its own DB.
    for wid in (ids["load1"], ids["load2"]):
        store = MemoryStore(str(worlds_root / wid / "sentient_core.db"), timeline_id=wid)
        try:
            assert store.active_timeline_id == wid
            assert store.events(), wid
        finally:
            store.close()

    # 13. Web panel follows the active world and reads its memory.
    panel = ControlPanelBackend(root=str(worlds_root.parents[3]))
    assert panel.active_world_id() == ids["load2"]


@pytest.mark.parametrize("engine", sorted(ENGINES))
def test_memory_survives_a_daemon_restart(engine, worlds_root):
    """A fresh Python process (a daemon restart) reads the same memories from disk."""
    ids = ENGINES[engine]
    game = Game(engine)
    game.load(ids["new"], "")
    game.talk(ids["new"], FARGOTH, "I found your ring, Fargoth.")
    game.send(_base(ids["new"], command="record_event", event="Quest Journal Updated: Fargoth thanked me for his ring."))
    game.save(ids["save1"], ids["new"], ids["after_save1"])

    script = (
        "import json, sys, main, mw_memory\n"
        "root = sys.argv[1]\n"
        "w = lambda wid: root + '/' + main.sanitize_world_id(wid)\n"
        "main.get_world_dir = w; mw_memory.get_world_dir = w\n"
        "m = main.load_memory(sys.argv[2], 'fargoth'); q = main.load_quest_log(sys.argv[2])\n"
        "print(json.dumps({'mem': json.dumps(m), 'quest': json.dumps(q)}))\n"
    )
    env = dict(os.environ, PYTHONPATH=str(ROOT))
    out = subprocess.run([sys.executable, "-c", script, str(worlds_root), ids["save1"]], cwd=str(ROOT),
                         capture_output=True, text=True, timeout=120, env=env)
    assert out.returncode == 0, out.stderr[-2000:]
    data = json.loads(out.stdout.strip().splitlines()[-1])
    assert "I found your ring" in data["mem"]
    assert "Fargoth thanked me" in data["quest"]
