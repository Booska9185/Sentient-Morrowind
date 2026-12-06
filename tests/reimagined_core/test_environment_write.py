"""environment.json is replaced in one step, so a reader never catches it empty or half-written."""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

import main as daemon


def test_readers_never_see_a_partial_environment_file(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)  # world folders are relative to the working directory
    world = "world_env_write_test"
    payload = {
        "world_id": world,
        "active_cell": "Seyda Neen",
        "player_data": {"name": "Booska", "cell": "Seyda Neen"},
        "nearby_entities": [{"id": f"npc_{i}", "name": f"Villager {i}", "type": "NPC", "distance": i} for i in range(40)],
    }
    daemon.update_environment_from_payload(world, dict(payload))
    env_path = Path(daemon.get_world_dir(world)) / "environment.json"
    assert env_path.is_file()

    errors: list[str] = []
    stop = threading.Event()

    def reader() -> None:
        while not stop.is_set():
            try:
                with open(env_path, encoding="utf-8") as f:
                    json.load(f)
            except json.JSONDecodeError as exc:
                errors.append(str(exc))
            except OSError:
                pass  # Windows may briefly lock the file during the swap; that is not a partial read

    t = threading.Thread(target=reader)
    t.start()
    try:
        for i in range(25):
            payload["active_cell"] = f"Seyda Neen {i}"
            daemon.update_environment_from_payload(world, dict(payload))
    finally:
        stop.set()
        t.join()

    assert errors == []
    assert json.loads(env_path.read_text(encoding="utf-8"))["active_cell"] == "Seyda Neen 24"
    assert not [p for p in os.listdir(env_path.parent) if ".tmp_" in p]  # no temp files left behind
