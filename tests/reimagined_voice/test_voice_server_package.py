"""The optional voice server shipped in tools/voice-clone: GPU detection, text splitting, voice fallbacks."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
VOICE_DIR = next((p for p in (ROOT / "tools" / "voice-clone", ROOT.parent / "tools" / "voice-clone")
                  if (p / "clone_server.py").is_file()), None)
pytestmark = pytest.mark.skipif(VOICE_DIR is None, reason="voice server sources not present")


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"_voice_{name}", VOICE_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "names, expected",
    [
        (["AMD Radeon RX 9070 XT", "AMD Radeon(TM) Graphics"], ("amd", "gfx1201")),
        (["AMD Radeon(TM) Graphics", "AMD Radeon RX 7900 XTX"], ("amd", "gfx1100")),
        (["AMD Radeon RX 6700 XT"], ("amd", "gfx1031")),
        (["AMD Radeon(TM) Graphics"], ("cpu", None)),  # built-in graphics alone never count as a GPU
        (["Intel(R) UHD Graphics 770"], ("cpu", None)),
    ],
)
def test_setup_picks_the_right_pytorch_build(names, expected) -> None:
    setup = _load("setup_voice")
    assert setup.detect_device(names) == expected


def test_setup_uses_nvidia_only_when_its_driver_tool_exists(monkeypatch) -> None:
    setup = _load("setup_voice")
    monkeypatch.setattr(setup.shutil, "which", lambda name: "nvidia-smi.exe" if name == "nvidia-smi" else None)
    assert setup.detect_device(["NVIDIA GeForce RTX 5080"]) == ("nvidia", None)
    monkeypatch.setattr(setup.shutil, "which", lambda name: None)
    assert setup.detect_device(["NVIDIA GeForce RTX 5080"]) == ("cpu", None)


def test_long_lines_are_split_for_xtts_and_short_ones_are_not() -> None:
    server = _load("clone_server")
    assert server.split_text("  Well met,   outlander.  ") == ["Well met, outlander."]
    long_text = ("The Hlaalu council meets tonight in the manor district. " * 8).strip()
    parts = server.split_text(long_text)
    assert len(parts) > 1 and all(len(p) <= server.MAX_CHUNK_CHARS for p in parts)
    assert " ".join(parts).split() == long_text.split()


def test_missing_voices_fall_back_to_a_matching_race_voice(tmp_path: Path) -> None:
    server = _load("clone_server")
    for name in ("mw_dunmer_m", "mw_dunmer_f", "mw_nord_m"):
        (tmp_path / f"{name}.wav").write_bytes(b"RIFF")
    engine = server.VoiceEngine("cpu", tmp_path)
    assert engine.resolve_speaker("mw_dunmer_f").name == "mw_dunmer_f.wav"
    assert engine.resolve_speaker("mw_werewolf").name == "mw_nord_m.wav"
    assert engine.resolve_speaker("mw_npc_unknown_lady_f").name == "mw_dunmer_f.wav"
    assert engine.resolve_speaker("mw_npc_someone").name == "mw_dunmer_m.wav"
    assert engine.speakers() == ["mw_dunmer_f", "mw_dunmer_m", "mw_nord_m"]


def test_server_refuses_to_load_without_the_players_license_acceptance(tmp_path: Path, monkeypatch) -> None:
    server = _load("clone_server")
    monkeypatch.setattr(server, "LICENSE_MARKER", tmp_path / "LICENSE_ACCEPTED.txt")
    with pytest.raises(RuntimeError, match="license"):
        server.VoiceEngine("cpu", tmp_path).load()
