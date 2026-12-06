"""Tests for the local Web Control Panel on 127.0.0.1 (Vision §18 & §20)."""
from __future__ import annotations

import json
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from sentient_core.game_assets import _encode_png
from sentient_core.http_local import urlopen_local
from sentient_core.memory import MemoryStore
from sentient_core.models import EventEnvelope
from sentient_core.web_panel import WebControlPanelServer


def _http_json(url: str, payload: dict | None = None) -> dict:
    if payload is None:
        with urlopen_local(url, timeout=5.0) as resp:
            return json.loads(resp.read().decode("utf-8"))
    body = json.dumps(payload).encode("utf-8")
    req = Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    with urlopen_local(req, timeout=5.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def test_web_control_panel_serves_runtime_archive_art_route(tmp_path: Path) -> None:
    # The renderer reads game assets from this installed-game-shaped root and
    # doesn't need the actual Bethesda files in a test fixture.
    data = tmp_path / "Data Files"
    splash = data / "Splash"
    splash.mkdir(parents=True)
    (data / "Morrowind.esm").write_bytes(b"fixture master marker")
    png = _encode_png(2, 2, bytearray((180, 90, 40, 255) * 4))
    (splash / "splash_nixhound.tga").write_bytes(png)

    server = WebControlPanelServer(root=tmp_path, host="127.0.0.1", port=0)
    base_url = server.start()
    try:
        with urlopen_local(f"{base_url}/asset/splash/nixhound", timeout=5.0) as resp:
            assert resp.status == 200
            assert resp.headers["Content-Type"] == "image/png"
            assert resp.headers["X-Content-Type-Options"] == "nosniff"
            assert resp.read() == png

        try:
            urlopen_local(f"{base_url}/asset/%2e%2e%2foutside", timeout=5.0)
        except HTTPError as exc:
            assert exc.code == 404
        else:
            raise AssertionError("unsafe/unregistered artwork route should be rejected")
    finally:
        server.close()


def test_web_control_panel_serves_dashboard_and_manages_timelines_memories_world_settings_and_diagnostics(
    tmp_path: Path,
) -> None:
    # Seed a workspace structure with two save timelines, checkpoints, logs, and factions
    worlds_dir = tmp_path / "Data Files" / "scripts" / "sentient_morrowind" / "worlds"
    w1 = worlds_dir / "world_Booska_save1"
    w2 = worlds_dir / "world_Booska_save2"
    w1.mkdir(parents=True)
    w2.mkdir(parents=True)

    store1 = MemoryStore(str(w1 / "sentient_core.db"), timeline_id="world_Booska_save1")
    store1.append_event(
        EventEnvelope(
            event_id="evt-1",
            timeline_id="world_Booska_save1",
            event_type="dialogue.turn",
            payload={"speaker": "Fargoth", "text": "Seen my ring?"},
        )
    )
    store1.save(name="save_0001", metadata={"cell": "Seyda Neen"})
    store1.create_branch(branch_id="branch_after_ring", source_timeline_id="world_Booska_save1")
    store1.close()

    store2 = MemoryStore(str(w2 / "sentient_core.db"), timeline_id="world_Booska_save2")
    store2.save(name="save_0002", metadata={"cell": "Balmora"})
    store2.close()

    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / "esm_factions.csv").write_text(
        "faction_id,display_name,ranks\nThieves Guild,Thieves Guild,Toad|Wet Ear|Mastermind\n",
        encoding="utf-8",
    )
    (tmp_path / "daemon_debug.log").write_text(
        "[AI CORE HUB] Python Daemon starting...\n[AI CORE WARNING] Sample test warning line\n",
        encoding="utf-8",
    )
    # The panel's name badge comes from VERSION.txt in the install root.
    (tmp_path / "VERSION.txt").write_text("Sentient Morrowind 5.0\n", encoding="utf-8")

    server = WebControlPanelServer(root=tmp_path, host="127.0.0.1", port=0)
    base_url = server.start()
    try:
        # 1. Dashboard HTML renders with hidden-by-default diagnostics drawer and upgraded telemetry/DM/memory UI
        with urlopen_local(f"{base_url}/", timeout=5.0) as resp:
            html = resp.read().decode("utf-8")
        # 4.2 panel (sentient_core/panel.html): tabs, hidden-by-default diagnostics, character sheet,
        # quests, memories editor, DM director, game icons.
        assert "Sentient Morrowind <span class=\"ver\">5.0</span>" in html
        assert "<details id=\"diag-drawer\"" in html
        assert "Your character" in html
        assert "Permanent memories" in html
        assert "dm-form" in html
        for needed in ("offline-banner", "/api/feed", "/api/health", "id=\"view-world\"", "confirm(",
                       "/api/character", "/api/quests", "/api/quests/status", "/game-icon?p=", "data-tab=\"quests\""):
            assert needed in html, needed
        # The 4.1 page stays reachable as a fallback.
        with urlopen_local(f"{base_url}/classic", timeout=5.0) as resp:
            assert "Sentient Morrowind <span class=\"sub\">Control Panel</span>" in resp.read().decode("utf-8")
        # Character sheet and quest log answer even before the game wrote a sheet.
        character = _http_json(f"{base_url}/api/character")
        assert "faction_history" in character and character["has_sheet"] is False
        quests = _http_json(f"{base_url}/api/quests")
        assert {"journal_active", "organic_active", "organic_done"} <= set(quests)

        # 2. Status endpoint reports active timeline, provider, and 3,041+ canon NPC keys
        status = _http_json(f"{base_url}/api/status")
        assert status["connected"] is True
        assert status["canon_npc_count"] > 2000

        # 3. Saves & Timelines: list worlds/branches, restore a branch/checkpoint, delete a branch
        timelines = _http_json(f"{base_url}/api/timelines")
        world_ids = {w["world_id"] for w in timelines["worlds"]}
        assert {"world_Booska_save1", "world_Booska_save2"} <= world_ids

        restored = _http_json(
            f"{base_url}/api/timelines/restore",
            {
                "world_id": "world_Booska_save1",
                "checkpoint_name": "save_0001",
                "timeline_id": "world_Booska_save1",
                "branch_id": "restored_branch_01",
            },
        )
        assert restored["status"] == "restored"
        assert restored["active_world_id"] == "world_Booska_save1"
        assert restored["active_timeline_id"] == "restored_branch_01"

        deleted = _http_json(
            f"{base_url}/api/timelines/delete",
            {"world_id": "world_Booska_save2"},
        )
        assert deleted["status"] == "deleted_world"
        assert not w2.exists()

        # 4. Memories & Bios: search 3,041-NPC canon index and update/correct an NPC's bio & memory
        search_res = _http_json(f"{base_url}/api/memories?q=habasi")
        assert any(a["npc_id"] == "habasi" and a["voice_profile"] == "mw_k_f" for a in search_res["actors"])

        updated_mem = _http_json(
            f"{base_url}/api/memories/update",
            {
                "world_id": "world_Booska_save1",
                "npc_id": "fargoth",
                "personality_summary": "Brave wood elf ring-guardian.",
                "long_term_goals": "Stand up to Hrisskar.",
                "long_term_summary": "Booska returned his Engraved Ring of Healing.",
                "permanent_entries": ["Returned ring in Seyda Neen."],
            },
        )
        assert updated_mem["status"] == "updated"
        assert updated_mem["personality"]["personality_summary"] == "Brave wood elf ring-guardian."

        mem_after = _http_json(f"{base_url}/api/memories?world_id=world_Booska_save1&q=fargoth")
        fargoth_rec = next(a for a in mem_after["actors"] if a["npc_id"] == "fargoth")
        assert fargoth_rec["personality_summary"] == "Brave wood elf ring-guardian."
        assert fargoth_rec["long_term_summary"] == "Booska returned his Engraved Ring of Healing."
        assert "Returned ring in Seyda Neen." in fargoth_rec["permanent_entries"]

        # 5. World, DM Game Director & Organic Quests
        updated_dm = _http_json(
            f"{base_url}/api/dm",
            {
                "world_id": "world_Booska_save1",
                "archetype": "Ashland Fateweaver",
                "mood": "Tense & Mysterious",
                "notes": "Smugglers near Seyda Neen are moving moon sugar.",
            },
        )
        assert updated_dm["status"] == "updated"
        assert updated_dm["dm_state"]["archetype"] == "Ashland Fateweaver"

        created_q = _http_json(
            f"{base_url}/api/world/quest",
            {
                "world_id": "world_Booska_save1",
                "quest_id": "quest_smuggler_ring",
                "title": "The Smuggler's Ledger",
                "giver_entity_id": "habasi",
                "objectives": ["Recover the ledger from Addamasartus"],
                "faction_id": "Thieves Guild",
                "location": "Seyda Neen",
            },
        )
        assert created_q["status"] == "created"
        world_state = _http_json(f"{base_url}/api/world?world_id=world_Booska_save1")
        assert world_state["dm_state"]["archetype"] == "Ashland Fateweaver"
        assert world_state["dm_state"]["mood"] == "Tense & Mysterious"
        assert any(f["faction_id"] == "Thieves Guild" for f in world_state["factions"])
        assert any(q["quest_id"] == "quest_smuggler_ring" for q in world_state["organic_quests"])

        # 6. Settings & Hotkeys: edit provider, model, voices, hotkeys, and debug flag
        saved_settings = _http_json(
            f"{base_url}/api/settings",
            {
                "API_PROVIDER": "local",
                "LOCAL_LLM_MODEL": "google/gemma-4-12b-qat",
                "VOICE_OUTPUT_ENABLED": "true",
                "HOTKEY_TALK": "K",
                "MICROPHONE_HOTKEY": "V",
                "SENTIENT_DEBUG": "1",
            },
        )
        assert saved_settings["status"] == "ok"
        assert saved_settings["settings"]["VOICE_OUTPUT_ENABLED"] == "true"
        assert (tmp_path / "Data Files" / "scripts" / "sentient_morrowind" / "config" / "hotkeys.json").exists()

        # 7. Diagnostics endpoint returns recent warnings/errors and log tails
        diag = _http_json(f"{base_url}/api/diagnostics")
        assert any("WARNING" in line for line in diag["recent_errors"])
    finally:
        server.close()
