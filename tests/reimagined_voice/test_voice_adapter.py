from __future__ import annotations

import http.server
import importlib.util
import json
import subprocess
import sys
import threading
import types
from pathlib import Path

import pytest

import morrowind_voice_adapter as adapter

ROOT = Path(__file__).resolve().parents[2]
VOICE_LIBRARY_PATH = Path(__file__).resolve().parents[2] / "tools" / "voice-clone" / "voice_library.py"


class _MockVoiceHandler(http.server.BaseHTTPRequestHandler):
    seen_paths: list[str] = []
    seen_bodies: list[bytes] = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        body = self.rfile.read(length)
        self.__class__.seen_paths.append(self.path)
        self.__class__.seen_bodies.append(body)
        if self.path == "/inference":
            payload = json.dumps({"text": "  Hello   Fargoth!  "}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(payload)
        elif self.path == "/tts_to_audio/":
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.end_headers()
            self.wfile.write(b"RIFF\x24\x00\x00\x00WAVEfmt ")
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *args):
        pass


def test_mic_and_tts_switches_are_independent() -> None:
    adapter.init_voice_config({"MIC_ENABLED": "true", "VOICE_OUTPUT_ENABLED": "false"})

    assert adapter.VOICE_CONFIG["mic_enabled"] is True
    assert adapter.VOICE_CONFIG["tts_enabled"] is False
    assert adapter.VOICE_CONFIG["enabled"] is False
    assert adapter.generate_npc_speech("Hello", race="bosmer", gender="male", npc_name="Fargoth") is None


def test_morrowind_speaker_mapping_routes_wood_elf_to_bosmer() -> None:
    assert adapter.resolve_morrowind_speaker("wood elf", "male", npc_name="Fargoth") == "mw_bosmer_m"
    assert adapter.resolve_morrowind_speaker("dark elf", "female") == "mw_dunmer_f"
    assert adapter.resolve_morrowind_speaker("dunmer", "female", npc_name="Azura") == "mw_azura"
    assert adapter.resolve_morrowind_speaker("dunmer", "male", npc_name="Ordinator Guard") == "mw_ordinator"


def test_creature_and_modded_speaker_routing_and_tts_prosody() -> None:
    # Unique bosses & Sixth House
    assert adapter.resolve_morrowind_speaker("creature", "creature", npc_name="Dagoth Gares", creature_key="dagoth gares") == "mw_dagoth_ur"
    assert adapter.resolve_morrowind_speaker("creature", "creature", npc_name="Hircine's Aspect of Guile") == "mw_hircine"
    assert adapter.resolve_morrowind_speaker("undead", "creature", npc_name="Ash Ghoul", creature_key="ash_ghoul") == "mw_ascended_sleeper"
    # Undead, Ghosts, Constructs, Daedra, Wild Beasts (vanilla & modded)
    assert adapter.resolve_morrowind_speaker("ghost", "creature", npc_name="Wisp-Veil (Ancestor Ghost)", creature_key="ancestor_ghost", creature_type="Undead") == "mw_vampire"
    assert adapter.resolve_morrowind_speaker("undead", "creature", npc_name="Kragmor Hollow", creature_key="mod_kragmor", creature_type="Undead") == "mw_vampire"
    assert adapter.resolve_morrowind_speaker("robot", "creature", npc_name="Brass-Cairn (Steam Centurion)", creature_key="centurion_steam") == "mw_altmer_m"
    assert adapter.resolve_morrowind_speaker("daedra", "creature", npc_name="Aurelia (Golden Saint)", creature_key="golden saint", creature_type="Daedra") == "mw_dunmer_f"
    assert adapter.resolve_morrowind_speaker("daedra", "creature", npc_name="Kyn-Vex (Dremora)", creature_key="dremora", creature_type="Daedra") == "mw_orc_m"
    assert adapter.resolve_morrowind_speaker("creature", "creature", npc_name="Crag-Shell (Mudcrab)", creature_key="mudcrab", creature_type="Normal") == "mw_argonian_m"
    # Modded humanoid race families
    assert adapter.resolve_morrowind_speaker("Ohmes-raht", "female") == "mw_khajiit_f"
    assert adapter.resolve_morrowind_speaker("Maormer", "male") == "mw_altmer_m"
    # VITS-Evo prosody text preparation preserves clean sentences verbatim and turns spaced dashes into pause commas
    assert adapter._prepare_tts_prosody_text("Wealth beyond measure.") == "Wealth beyond measure."
    assert adapter._prepare_tts_prosody_text("Wait — don't step near that Nix-Hound!") == "Wait, don't step near that Nix-Hound!"
    assert adapter._prepare_tts_prosody_text("Hah!! Are you serious?!") == "Hah! Are you serious?"


def test_whisper_server_and_xtts_use_correct_routes_even_with_proxy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:9")
    _MockVoiceHandler.seen_paths = []
    _MockVoiceHandler.seen_bodies = []

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockVoiceHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    created_wav: Path | None = None
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        adapter.init_voice_config({
            "MIC_ENABLED": "true",
            "VOICE_OUTPUT_ENABLED": "true",
            "WHISPER_SERVER_URL": base,
            "XTTS_SERVICE_URL": base,
        })
        sample_wav = tmp_path / "mic.wav"
        sample_wav.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")

        transcript = adapter.transcribe_audio(str(sample_wav))
        assert transcript == "Hello Fargoth!"
        assert b'name="file"' in _MockVoiceHandler.seen_bodies[0]

        vfs_path = adapter.generate_npc_speech(
            "Wealth beyond measure.",
            race="wood elf",
            gender="male",
            npc_name="Fargoth",
            req_id="test_bosmer",
        )
        assert vfs_path is not None
        assert vfs_path.startswith("Sound/sentient_voice/generated/")
        created_wav = ROOT / "Data Files" / vfs_path.replace("/", "\\")
        assert created_wav.is_file()

        tts_req = json.loads(_MockVoiceHandler.seen_bodies[1].decode("utf-8"))
        assert isinstance(tts_req.pop("speed"), float)  # VOICE_SPEED rides along with every line
        assert tts_req == {
            "text": "Wealth beyond measure.",
            "speaker_wav": "mw_bosmer_m",
            "language": "en",
        }
        assert _MockVoiceHandler.seen_paths == ["/inference", "/tts_to_audio/"]
    finally:
        server.shutdown()
        if created_wav is not None and created_wav.exists():
            created_wav.unlink()


def test_shared_voice_library_resolves_morrowind_and_fo4_without_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    if not VOICE_LIBRARY_PATH.is_file():
        pytest.skip("shared voice_library.py is not installed")
    for mod_name in ("numpy", "soundfile"):
        if importlib.util.find_spec(mod_name) is None:
            monkeypatch.setitem(sys.modules, mod_name, types.ModuleType(mod_name))
    spec = importlib.util.spec_from_file_location("shared_voice_library_test", VOICE_LIBRARY_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "shared_voice_library_test", module)
    spec.loader.exec_module(module)

    mw_entries = list(module._morrowind_voice_files())
    if (ROOT / "Data Files" / "Sound" / "Vo" / "w" / "m").is_dir():
        assert any(vt == "mw_bosmer_m" and "\\w\\m\\" in rel for vt, _p, rel, _sz in mw_entries)
        assert any(vt == "mw_azura" for vt, _p, _rel, _sz in mw_entries)

    fake_index = {
        "npcmpaladindanse": [{"loose": "danse.fuz", "unpacked": 1000, "name": "danse.fuz"}],
        "mw_dunmer_m": [{"loose_audio": "d/m/Hlo_DM001.mp3", "unpacked": 25_000, "name": "morrowind\\d\\m\\Hlo_DM001.mp3"}],
        "mw_bosmer_m": [{"loose_audio": "w/m/Hlo_WM001.mp3", "unpacked": 25_000, "name": "morrowind\\w\\m\\Hlo_WM001.mp3"}],
        "mw_azura": [{"loose_audio": "Misc/A2-6_Azura_01.mp3", "unpacked": 50_000, "name": "morrowind\\Misc\\A2-6_Azura_01.mp3"}],
    }
    monkeypatch.setattr(module, "build_index", lambda force=False: fake_index)
    monkeypatch.setattr(module, "_parse_csv", lambda index=None: ({"danse": "npcmpaladindanse"}, {}))

    assert module.resolve("danse") == "npcmpaladindanse"
    assert module.resolve("mw_dunmer_m") == "mw_dunmer_m"
    assert module.resolve("mw_darkelf_m") == "mw_dunmer_m"
    assert module.resolve("mw_wood elf_m") == "mw_bosmer_m"
    assert module.resolve("mw_azura") == "mw_azura"
    assert module.MW_VOICE_DIRS["mw_bosmer_m"].replace("/", "\\") == r"w\m"

    venv_py = VOICE_LIBRARY_PATH.parent / "venv" / "Scripts" / "python.exe"
    if venv_py.is_file():
        probe = (
            f"import sys; sys.path.insert(0, {str(VOICE_LIBRARY_PATH.parent)!r}); "
            "import voice_library as vl; "
            "vl.build_index = lambda force=False: {'npcmpaladindanse': [], 'mw_bosmer_m': []}; "
            "vl._parse_csv = lambda index=None: ({'danse': 'npcmpaladindanse'}, {}); "
            "assert vl.resolve('danse') == 'npcmpaladindanse'; "
            "assert vl.resolve('mw_wood elf_m') == 'mw_bosmer_m'; "
            "print('VENV_OK')"
        )
        res = subprocess.run([str(venv_py), "-B", "-c", probe], capture_output=True, text=True, timeout=30)
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip().splitlines()[-1] == "VENV_OK"
