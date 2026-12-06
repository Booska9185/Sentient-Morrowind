"""Cross-engine player sensory telemetry contract tests."""

from __future__ import annotations

from pathlib import Path

from morrowind_adapters import MWSEAdapter, OpenMWAdapter


def _payload(engine: str) -> dict:
    telemetry = {
        "position": {"x": 10.0, "y": 20.0, "z": 30.0},
        "facing": {
            "yaw": 1.25,
            "pitch": -0.1,
            "vector": {"x": 0.2, "y": 0.9, "z": -0.1},
            "source": f"{engine}_player_orientation",
        },
        "water": {
            "available": True,
            "has_water": True,
            "level": 15.0,
            "is_swimming": True,
            "submerged": engine == "mwse",
            "source": f"{engine}_player_cell",
        },
        "raycast": {
            "available": True,
            "hit": True,
            "target_id": "crate_01",
            "target_name": "Crate",
            "source": "openmw_focus_raycast" if engine == "openmw" else "mwse_ray_test",
        },
    }
    player = {"name": "Traveler", "cell": "Seyda Neen", "telemetry": telemetry}
    if engine == "openmw":
        return {"active_cell": "Seyda Neen", "player": player}
    return {"active_cell": "Seyda Neen", "player_data": player}


def test_openmw_and_mwse_normalize_the_same_telemetry_shape() -> None:
    openmw = OpenMWAdapter().normalize_observation(_payload("openmw"))["observations"]["player"]["telemetry"]
    mwse = MWSEAdapter().normalize_observation(_payload("mwse"))["observations"]["player"]["telemetry"]

    assert openmw["position"] == mwse["position"]
    assert openmw["facing"]["yaw"] == mwse["facing"]["yaw"]
    assert openmw["facing"]["vector"] == mwse["facing"]["vector"]
    assert openmw["water"]["has_water"] == mwse["water"]["has_water"]
    assert openmw["water"]["is_swimming"] == mwse["water"]["is_swimming"]
    assert openmw["raycast"]["target_id"] == mwse["raycast"]["target_id"]


def test_telemetry_is_optional_and_preserves_unknown_source_fields() -> None:
    raw = {"player": {"name": "Traveler"}}
    normalized = OpenMWAdapter().normalize_observation(raw)["observations"]["player"]
    assert normalized["telemetry"] is None

    raw["player"]["telemetry"] = {"water": {"available": False, "source": "unavailable"}, "future": 7}
    telemetry = OpenMWAdapter().normalize_observation(raw)["observations"]["player"]["telemetry"]
    assert telemetry["water"]["available"] is False
    assert telemetry["position"] is None
    assert telemetry["source_payload"]["future"] == 7


def test_both_adapters_advertise_player_telemetry() -> None:
    for adapter in (OpenMWAdapter(), MWSEAdapter()):
        assert "player_telemetry" in adapter.capabilities.observation_features


def test_lua_serializers_emit_the_optional_telemetry_block() -> None:
    root = Path(__file__).resolve().parents[2]
    openmw = (root / "Data Files" / "scripts" / "sentient_morrowind" / "sent_serialize.lua").read_text(encoding="utf-8")
    mwse = (root / "Data Files" / "MWSE" / "mods" / "core" / "main.lua").read_text(encoding="utf-8")

    assert "function serialize.getPlayerTelemetry()" in openmw
    assert "telemetry         = serialize.getPlayerTelemetry()" in openmw
    assert "local function serializePlayerTelemetryJSON()" in mwse
    assert '"telemetry": %s' in mwse
    for source in (openmw, mwse):
        for field in ("position", "facing", "water", "raycast"):
            assert field in source
