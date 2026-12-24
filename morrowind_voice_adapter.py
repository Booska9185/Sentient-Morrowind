"""Strict Morrowind voice boundary: whisper-server input and cloned XTTS output only."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import urllib.error
import urllib.request
import uuid
import wave
from array import array
from pathlib import Path
from typing import Optional

from morrowind_voice_core import (
    VoiceConfigurationError,
    VoicePipelineConfig,
    VoiceServiceUnavailableError,
    normalize_transcript,
)
from sentient_core.http_local import urlopen_local

_ROOT = Path(os.environ.get("SENTIENT_GAME_ROOT") or Path(__file__).resolve().parent)
_vad_lib = _ROOT / "voice_core" / "_webrtc"
if _vad_lib.is_dir() and str(_vad_lib) not in sys.path:
    sys.path.append(str(_vad_lib))
_capture_context = threading.local()
VOICE_CONFIG: dict[str, object] = {
    "enabled": True,
    "mic_enabled": True,
    "tts_enabled": True,
    "provider": "xtts",
    "volume": 1.0,
}
_config: VoicePipelineConfig | None = None
_recording_lock = threading.RLock()
_recording_path: Path | None = None
_MCI_ALIAS = "sentientMic"
_VOICE_SLOT_COUNT = 64
_voice_slot_lock = threading.Lock()
_voice_slot_index = 0
_cancel_listen_event = threading.Event()


def _silent_wav_bytes(sample_rate: int = 24000, duration_ms: int = 40) -> bytes:
    import io
    num_samples = max(1, int(sample_rate * duration_ms / 1000))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * num_samples)
    return buf.getvalue()


_WAVE_FORMAT_PCM = 0x0001
_WAVE_FORMAT_IEEE_FLOAT = 0x0003
_WAVE_FORMAT_EXTENSIBLE = 0xFFFE


def _parse_wav_header(data: bytes) -> Optional[tuple[dict, int, int]]:
    """Read a RIFF/WAVE header of any sample format: (fmt, data_offset, data_length), or None."""
    if len(data) < 12 or data[0:4] != b"RIFF" or data[8:12] != b"WAVE":
        return None
    pos = 12
    fmt: Optional[dict] = None
    while pos + 8 <= len(data):
        chunk_id = data[pos:pos + 4]
        size = struct.unpack_from("<I", data, pos + 4)[0]
        body = pos + 8
        if chunk_id == b"fmt " and size >= 16 and body + 16 <= len(data):
            tag, channels, rate, _byte_rate, align, bits = struct.unpack_from("<HHIIHH", data, body)
            extensible = tag == _WAVE_FORMAT_EXTENSIBLE
            if extensible and size >= 40 and body + 26 <= len(data):
                # WAVE_FORMAT_EXTENSIBLE: the real format code opens the SubFormat GUID.
                tag = struct.unpack_from("<H", data, body + 24)[0]
            fmt = {"tag": tag, "channels": channels, "rate": rate, "align": align,
                   "bits": bits, "extensible": extensible}
        elif chunk_id == b"data":
            if fmt is None:
                return None
            remaining = len(data) - body
            # Streaming servers may write 0 or 0xFFFFFFFF as the data size.
            length = remaining if size in (0, 0xFFFFFFFF) else min(size, remaining)
            return fmt, body, max(length, 0)
        pos = body + size + (size & 1)
    return None


def _normalize_wav_to_pcm16(data: bytes) -> bytes:
    """Re-encode a WAV as 16-bit PCM, the only format every game audio path and Python's wave reader accept.

    Newer torchaudio builds make XTTS servers write 32-bit float WAVs (format 3), which made voice lines fail with
    "unknown format: 3" and cut off mid-sentence. Anything already 16-bit PCM, or not a WAV, is returned unchanged.
    """
    try:
        parsed = _parse_wav_header(data)
        if parsed is None:
            return data
        fmt, offset, length = parsed
        tag, bits, channels, rate = fmt["tag"], fmt["bits"], fmt["channels"], fmt["rate"]
        if tag == _WAVE_FORMAT_PCM and bits == 16 and not fmt["extensible"]:
            return data
        if channels < 1 or rate < 1:
            return data
        raw = data[offset:offset + length]
        if tag == _WAVE_FORMAT_PCM and bits == 16:
            pcm16 = array("h")
            pcm16.frombytes(raw[: len(raw) - (len(raw) % 2)])
            if sys.byteorder != "little":
                pcm16.byteswap()
        else:
            if tag == _WAVE_FORMAT_IEEE_FLOAT and bits in (32, 64):
                samples = array("f" if bits == 32 else "d")
                scale = 1.0
            elif tag == _WAVE_FORMAT_PCM and bits == 32 and array("i").itemsize == 4:
                samples = array("i")
                scale = 1.0 / 2147483648.0
            elif tag == _WAVE_FORMAT_PCM and bits == 24:
                count = len(raw) // 3
                samples = array("i", (
                    int.from_bytes(raw[i * 3:i * 3 + 3], "little", signed=True) for i in range(count)
                ))
                raw = b""
                scale = 1.0 / 8388608.0
            elif tag == _WAVE_FORMAT_PCM and bits == 8:
                samples = array("i", (b - 128 for b in raw))
                raw = b""
                scale = 1.0 / 128.0
            else:
                return data
            if raw:
                usable = len(raw) - (len(raw) % samples.itemsize)
                samples.frombytes(raw[:usable])
                if sys.byteorder != "little":
                    samples.byteswap()
            pcm16 = array("h", (
                32767 if v >= 1.0 else -32768 if v <= -1.0 else int(round(v * 32767.0))
                for v in (s * scale for s in samples)
            ))
            if sys.byteorder != "little":
                pcm16.byteswap()
        import io
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(channels)
            wf.setsampwidth(2)
            wf.setframerate(rate)
            wf.writeframes(pcm16.tobytes())
        return buf.getvalue()
    except Exception as exc:  # never lose a voice line over a conversion problem
        print(f"[SENTIENT_VOICE] WAV conversion skipped: {exc}")
        return data


def _level_dialogue_wav(data: bytes) -> bytes:
    """Bring soft Morrowind speech forward without boosting pauses or clipping peaks."""
    import io
    import math

    parsed = _parse_wav_header(data)
    if parsed is None:
        return data
    fmt, offset, length = parsed
    if fmt["tag"] != _WAVE_FORMAT_PCM or fmt["bits"] != 16 or length < 2:
        return data
    samples = array("h")
    samples.frombytes(data[offset:offset + length - length % 2])
    if sys.byteorder != "little":
        samples.byteswap()
    block = max(1, fmt["rate"] * fmt["channels"] // 50)
    levels = [math.sqrt(sum(v * v for v in samples[i:i+block]) / block)
              for i in range(0, len(samples) - block + 1, block)]
    if not levels or max(levels) < 96:
        return data
    # Use the stronger speech blocks, not whole-line silence, to set one gain per line.
    voiced = sorted(level for level in levels if level >= max(96, max(levels)*0.12))
    typical = voiced[int(0.72 * (len(voiced) - 1))]
    gain = min(2.0, max(0.75, 5300.0 / typical))
    if 0.94 <= gain <= 1.06 and max(abs(v) for v in samples) <= 31400:
        return data
    # A gentle peak knee keeps audio safely below full scale when boosting soft lines.
    knee, ceiling = 26200.0, 30600.0
    def leveled(v):
        a = abs(v) * gain
        if a > knee:
            over = a - knee
            a = knee + (ceiling - knee) * over / (over + ceiling - knee)
        return int(round(a if v >= 0 else -a))
    out = array("h", (leveled(v) for v in samples))
    if sys.byteorder != "little":
        out.byteswap()
    result = io.BytesIO()
    with wave.open(result, "wb") as dest:
        dest.setnchannels(fmt["channels"])
        dest.setsampwidth(2)
        dest.setframerate(fmt["rate"])
        dest.writeframes(out.tobytes())
    return result.getvalue()


def ensure_voice_slots() -> Path:
    """Pre-seed fixed VFS voice slot filenames before OpenMW boots so VFS indexes them at startup."""
    output_dir = _ROOT / "Data Files" / "Sound" / "sentient_voice" / "generated"
    output_dir.mkdir(parents=True, exist_ok=True)
    placeholder = _silent_wav_bytes()
    for idx in range(_VOICE_SLOT_COUNT):
        slot_file = output_dir / f"voice_slot_{idx:02d}.wav"
        if not slot_file.is_file() or slot_file.stat().st_size < 44:
            try:
                slot_file.write_bytes(placeholder)
            except OSError:
                pass
    return output_dir


# MWSE (the original engine) builds lip-sync data only for MP3 voices whose path holds "\Vo\":
# AudioController::loadSoundFile (Morrowind.exe 0x401DB0) stores each 1152-sample frame's peak, and a WAV
# gets none, so GetSoundBufferLipSyncLevel (0x402EC0) returns a flat 0.5 and the mouth hangs half open.
# Each slot therefore gets a vanilla-format MP3 twin (MPEG-1 Layer III, 44.1 kHz, mono, 64 kbps CBR, no
# ID3/Xing) under Sound\Vo\sentient\ that MWSE plays. OpenMW keeps playing the WAV.
_MWSE_LIP_DIR = _ROOT / "Data Files" / "Sound" / "Vo" / "sentient"
_FFMPEG_BUNDLED = Path(r"C:\Program Files\AMD\AI_Bundle\Amuse\ffmpeg.exe")
_mp3_encoder_cache: list = []


def _mp3_encoder() -> Optional[list]:
    """ffmpeg (PATH, then the AMD bundle) or lame.exe (PATH, then the game folder); None when neither exists."""
    if not _mp3_encoder_cache:
        ffmpeg = shutil.which("ffmpeg") or (str(_FFMPEG_BUNDLED) if _FFMPEG_BUNDLED.is_file() else "")
        lame = shutil.which("lame") or (str(_ROOT / "lame.exe") if (_ROOT / "lame.exe").is_file() else "")
        cmd = None
        if ffmpeg:
            cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", "{in}", "-af", "alimiter=limit=0.95",
                   "-ar", "44100", "-ac", "1", "-b:a", "64k", "-codec:a", "libmp3lame", "-map_metadata", "-1",
                   "-id3v2_version", "0", "-write_id3v1", "0", "-write_xing", "0", "-f", "mp3", "{out}"]
        elif lame:
            cmd = [lame, "--quiet", "-t", "-m", "m", "--resample", "44.1", "-b", "64", "{in}", "{out}"]
        _mp3_encoder_cache.append(cmd)
        print(f"[SENTIENT_VOICE] MWSE lip-sync MP3 encoder: {cmd[0] if cmd else 'none found, MWSE mouths will not move'}")
    return _mp3_encoder_cache[0]


def _write_mwse_lip_twin(wav_path: Path) -> None:
    """Write Sound/Vo/sentient/<slot>.mp3 from a fresh slot WAV. On any failure no twin is left (MWSE plays the WAV)."""
    if wav_path.parent != _MWSE_LIP_DIR.parent.parent / "sentient_voice" / "generated":
        return  # only the game's own slot folder gets twins (tests write their slots elsewhere)
    twin = _MWSE_LIP_DIR / (wav_path.stem + ".mp3")
    tmp = twin.with_suffix(".mp3tmp")
    try:
        twin.unlink(missing_ok=True)
    except OSError:
        pass  # MWSE only plays a twin that is newer than its WAV, so an old one is never heard
    cmd = _mp3_encoder()
    if not cmd:
        return
    try:
        _MWSE_LIP_DIR.mkdir(parents=True, exist_ok=True)
        args = [str(wav_path) if a == "{in}" else str(tmp) if a == "{out}" else a for a in cmd]
        run = subprocess.run(args, capture_output=True, timeout=20, check=False,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        head = tmp.read_bytes()[:4] if tmp.is_file() else b""
        # The engine slices the decoded voice by 1152-sample frames (MPEG-1 Layer III) into a mono buffer.
        if (run.returncode != 0 or len(head) < 4 or head[0] != 0xFF or (head[1] & 0xFE) != 0xFA
                or ((head[2] >> 2) & 3) != 0 or (head[3] >> 6) != 3):
            raise RuntimeError(f"exit {run.returncode}, header {head.hex()}, {run.stderr[-160:]!r}")
        tmp.replace(twin)
    except Exception as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        print(f"[SENTIENT_VOICE] MWSE lip-sync MP3 skipped for {wav_path.name}: {exc}")

_RACE_MAP = {
    "argonian": "argonian",
    "breton": "breton",
    "bosmer": "bosmer",
    "wood elf": "bosmer",
    "dunmer": "dunmer",
    "dark elf": "dunmer",
    "altmer": "altmer",
    "high elf": "altmer",
    "imperial": "imperial",
    "khajiit": "khajiit",
    "nord": "nord",
    "orc": "orc",
    "orsimer": "orc",
    "redguard": "redguard",
    "a": "argonian", "b": "breton", "d": "dunmer", "h": "altmer", "i": "imperial",
    "k": "khajiit", "n": "nord", "o": "orc", "r": "redguard", "w": "bosmer",
}
_RACE_KEYS = {re.sub(r"[^a-z0-9]", "", name): race for name, race in _RACE_MAP.items()}

_UNIQUE_SPEAKERS = {
    "azura": "mw_azura",
    "dagoth ur": "mw_dagoth_ur",
    "yagrum bagarn": "mw_yagrum",
    "vivec": "mw_vivec",
    "almalexia": "mw_almalexia",
    "jiub": "mw_jiub",
    "socucius ergalla": "mw_socucius_ergalla",
    "sellus gravius": "mw_sellus_gravius",
    "hircine": "mw_hircine",
    "hircine's aspect of guile": "mw_hircine",
    "hircine's aspect of speed": "mw_hircine",
    "hircine's aspect of strength": "mw_hircine",
    "sheogorath": "mw_sheogorath",
    "molag bal": "mw_molag_bal",
    "mehrunes dagon": "mw_mehrunes_dagon",
    "malacath": "mw_malacath",
    "boethiah": "mw_boethiah",
    "mephala": "mw_mephala",
    "uncle sweetshare": "mw_uncle_sweetshare",
    "ascended sleeper": "mw_ascended_sleeper",
    "ascended_sleeper": "mw_ascended_sleeper",
}

_CREATURE_VOICE_FEMALE_DAEDRA = ("golden saint", "winged twilight", "spriggan", "dark seducer", "seducer", "wispmother", "hagraven", "nymph", "lamia")
_CREATURE_VOICE_SIXTH_HOUSE = ("ascended sleeper", "ascended_sleeper", "ash ghoul", "ash_ghoul", "ash zombie", "ash_zombie", "ash slave", "ash_slave")
_CREATURE_VOICE_UNDEAD_GHOST = (
    "ghost", "spectre", "specter", "wraith", "haunt", "spirit", "phantom", "shade", "banshee",
    "skeleton", "skeletal", "bonelord", "bonewalker", "bonewolf", "lich", "draugr", "corprus",
    "vampire", "zombie", "ghoul", "mummy", "revenant", "thrall", "worm lord", "profane acolyte", "undead",
)
_CREATURE_VOICE_CONSTRUCT = ("centurion", "fabricant", "steam guardian", "automaton", "construct", "clockwork", "imperfect", "robot", "golem", "colossus", "animunculi")
_CREATURE_VOICE_DAEDRA = ("dremora", "daedroth", "scamp", "clannfear", "ogrim", "hunger", "atronach", "xivilai", "vermai", "auroran", "daedra")

_SPACED_DASH_RE = re.compile(r"\s+(?:--|—|–|-)\s+")
_MULTI_EXCLAIM_RE = re.compile(r"!{2,}")
_MULTI_QUEST_RE = re.compile(r"\?{2,}")
_MIXED_PUNCT_RE = re.compile(r"(?:\?!|!\?)+")


def _prepare_tts_prosody_text(text: str) -> str:
    """Shape text punctuation for VITS-Evo prosody without altering clean sentences.

    VITS-Evo's tokenizer turns dashes (``-``, ``–``, ``—``) into bare spaces,
    erasing dramatic breaks. Converting spaced dashes into commas preserves
    natural pauses while keeping hyphenated names (e.g. ``Nix-Hound``) intact.
    """
    cleaned = str(text or "").strip()
    if not cleaned:
        return ""
    cleaned = cleaned.replace("\u2026", "...")
    cleaned = _SPACED_DASH_RE.sub(", ", cleaned)
    cleaned = _MIXED_PUNCT_RE.sub("?", cleaned)
    cleaned = _MULTI_EXCLAIM_RE.sub("!", cleaned)
    cleaned = _MULTI_QUEST_RE.sub("?", cleaned)
    return cleaned

_ESM_NPC_VOICE_CACHE: dict[str, str] | None = None
_ESM_NPC_VOICE_LOCK = threading.Lock()
_GENERIC_ONAM_SKIP = {
    "guard",
    "imperialguard",
    "ordinator",
    "dreamer",
    "vampire",
    "bandit",
    "smuggler",
    "dialogplaceholder",
    "chargencaptain",
}
_NON_SPEECH_BASENAMES = {
    "idl_wm004.mp3",
    "idl_wm005.mp3",
    "bidl_km002.mp3",
    "intro1addb.mp3",
    "intro1ajon.mp3",
}


def _sanitize_voice_key(name: str) -> str:
    return str(name or "").replace(" ", "").strip().lower()


def _is_combat_or_nonspeech_vo(fname: str) -> bool:
    low = os.path.basename(str(fname or "")).lower()
    if low in _NON_SPEECH_BASENAMES:
        return True
    return low.startswith(("atk_", "cratk_", "hit_", "batk_", "tatk_", "bhit_", "thit_", "bcratk_", "tcratk_"))


def _get_esm_npc_voice_speakers() -> dict[str, str]:
    """Lazily scan Morrowind/Tribunal/Bloodmoon ESMs for NPCs with personal ONAM+SNAM voice clips."""
    global _ESM_NPC_VOICE_CACHE
    if _ESM_NPC_VOICE_CACHE is not None:
        return _ESM_NPC_VOICE_CACHE
    with _ESM_NPC_VOICE_LOCK:
        if _ESM_NPC_VOICE_CACHE is not None:
            return _ESM_NPC_VOICE_CACHE
        import struct

        data_dir = _ROOT / "Data Files"
        vo_dir = data_dir / "Sound" / "Vo"
        mapping: dict[str, str] = {}
        if not vo_dir.is_dir():
            _ESM_NPC_VOICE_CACHE = mapping
            return mapping
        npcs: dict[str, str] = {}
        clip_bytes: dict[str, dict[str, int]] = {}
        for esm_name in ("Morrowind.esm", "Tribunal.esm", "Bloodmoon.esm"):
            esm_path = data_dir / esm_name
            if not esm_path.is_file():
                continue
            try:
                raw = esm_path.read_bytes()
            except OSError:
                continue
            pos = 0
            n = len(raw)
            while pos + 16 <= n:
                rt = raw[pos : pos + 4]
                sz = struct.unpack("<I", raw[pos + 4 : pos + 8])[0]
                pos += 16
                end = pos + sz
                if rt == b"NPC_":
                    nid = fnm = None
                    p = pos
                    while p + 8 <= end:
                        st = raw[p : p + 4]
                        ssz = struct.unpack("<I", raw[p + 4 : p + 8])[0]
                        p += 8
                        if st == b"NAME":
                            nid = raw[p : p + ssz].rstrip(b"\x00").decode("cp1252", "replace").strip()
                        elif st == b"FNAM":
                            fnm = raw[p : p + ssz].rstrip(b"\x00").decode("cp1252", "replace").strip()
                        p += ssz
                    if nid and fnm:
                        npcs[nid.lower()] = fnm
                elif rt == b"INFO":
                    onam = snam = txt = None
                    p = pos
                    while p + 8 <= end:
                        st = raw[p : p + 4]
                        ssz = struct.unpack("<I", raw[p + 4 : p + 8])[0]
                        p += 8
                        if st == b"ONAM":
                            onam = raw[p : p + ssz].rstrip(b"\x00").decode("cp1252", "replace").strip()
                        elif st == b"SNAM":
                            snam = raw[p : p + ssz].rstrip(b"\x00").decode("cp1252", "replace").strip()
                        elif st == b"NAME":
                            txt = raw[p : p + ssz].rstrip(b"\x00").decode("cp1252", "replace").strip()
                        p += ssz
                    if onam and snam and not _is_combat_or_nonspeech_vo(snam):
                        if txt and len(txt) < 10 and txt.lower() in {"whistle.", "humm.", "arrgh!", "die!", "rarrh!"}:
                            pos = end
                            continue
                        rel_norm = snam.replace("/", "\\").lstrip("\\")
                        if rel_norm.lower().startswith("vo\\"):
                            rel_norm = rel_norm[3:]
                        full_path = vo_dir / rel_norm
                        if full_path.is_file():
                            clip_bytes.setdefault(onam.lower(), {})[str(full_path)] = full_path.stat().st_size
                pos = end

        for onam_low, paths in clip_bytes.items():
            onam_san = _sanitize_voice_key(onam_low)
            disp = npcs.get(onam_low, "")
            disp_san = _sanitize_voice_key(disp) if disp else ""
            if onam_san in _GENERIC_ONAM_SKIP or disp_san in _GENERIC_ONAM_SKIP:
                continue
            if sum(paths.values()) < 20_000:
                continue
            mapping[onam_low] = f"mw_npc_{onam_san}"
            mapping[onam_san] = f"mw_npc_{onam_san}"
            if disp:
                mapping[disp.lower()] = f"mw_npc_{disp_san}"
                mapping[disp_san] = f"mw_npc_{disp_san}"
        _ESM_NPC_VOICE_CACHE = mapping
        return mapping


def _flag(values: dict[str, str], key: str, default: bool) -> bool:
    raw = values.get(key)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


_SPEAKER_LIST_TTL_SECONDS = 60.0
_speaker_list_cache: Optional[tuple[float, frozenset[str]]] = None
_speaker_list_lock = threading.Lock()


def _voice_file_key(text: str) -> str:
    """'Dark Elf Child' -> 'darkelfchild': the form custom voice clip names use."""
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def _available_speakers() -> frozenset[str]:
    """Lower-case voice names the clone server offers (cached for a minute); empty when unknown.

    Asks the XTTS server's ``/speakers_list``; if that fails, lists XTTS_SPEAKERS_DIR when it is set.
    """
    global _speaker_list_cache
    import time

    now = time.monotonic()
    with _speaker_list_lock:
        if _speaker_list_cache is not None and now - _speaker_list_cache[0] < _SPEAKER_LIST_TTL_SECONDS:
            return _speaker_list_cache[1]
    names: set[str] = set()
    if _config is not None and VOICE_CONFIG.get("tts_enabled"):
        try:
            with urlopen_local(_config.xtts.service_url.rstrip("/") + "/speakers_list", timeout=1.5) as resp:
                listed = json.loads(resp.read().decode("utf-8", "replace") or "[]")
            for item in listed if isinstance(listed, list) else []:
                raw = item.get("name") if isinstance(item, dict) else item
                if raw:
                    names.add(Path(str(raw)).stem.lower())
        except Exception:
            pass
    if not names:
        try:
            from sentient_core.settings import read_setting
            speakers_dir = (read_setting("XTTS_SPEAKERS_DIR") or "").strip()
            if speakers_dir and Path(speakers_dir).is_dir():
                names.update(p.stem.lower() for p in Path(speakers_dir).glob("*.wav"))
        except Exception:
            pass
    result = frozenset(names)
    with _speaker_list_lock:
        _speaker_list_cache = (now, result)
    return result


def _custom_voice_for(low_name: str, low_race: str, gender: str) -> Optional[str]:
    """A player-supplied clip for this exact NPC (mw_npc_<name>) or custom race (mw_<raceid>_<m|f>)."""
    speakers = _available_speakers()
    if not speakers:
        return None
    if low_name:
        personal = f"mw_npc_{_voice_file_key(low_name)}"
        if personal in speakers:
            return personal
        # Stock reference builders also used literal punctuation in actor names.
        legacy = "mw_npc_" + "".join(low_name.split())
        if legacy in speakers:
            return legacy
        aliases = [name for name in speakers if name.startswith("mw_npc_") and "__" not in name
                   and _voice_file_key(name[len("mw_npc_"):]) == _voice_file_key(low_name)]
        if len(aliases) == 1:
            return aliases[0]
    race_key = _voice_file_key(low_race)
    if race_key:
        g_code = "f" if str(gender or "").strip().lower().startswith("f") else "m"
        for candidate in (f"mw_{race_key}_{g_code}", f"mw_{race_key}"):
            if candidate in speakers:
                return candidate
    return None


def resolve_morrowind_speaker(
    race: str = "dunmer",
    gender: str = "m",
    *,
    npc_name: Optional[str] = None,
    creature_key: Optional[str] = None,
    creature_type: Optional[str] = None,
) -> str:
    """Map a Morrowind character or creature (vanilla or modded) onto the clone server's ``mw_*`` voice."""
    low_name = str(npc_name or "").strip().lower()
    low_ckey = str(creature_key or "").strip().lower()
    low_race = str(race or "").strip().lower()
    low_ctype = str(creature_type or "").strip().lower()

    # Voice clips the player added themselves win: mw_npc_<name> for one NPC (e.g. a voiced
    # companion), or mw_<raceid>_<m|f> for a custom race. Vanilla behaviour is unchanged otherwise.
    custom_voice = _custom_voice_for(low_name, low_race, gender)
    if custom_voice:
        return custom_voice

    if low_name in _UNIQUE_SPEAKERS:
        return _UNIQUE_SPEAKERS[low_name]
    if low_name.startswith("hircine"):
        return "mw_hircine"
    if low_name.startswith("dagoth ") or low_ckey.startswith("dagoth "):
        return "mw_dagoth_ur"
    if low_name:
        esm_voices = _get_esm_npc_voice_speakers()
        personal = esm_voices.get(low_name) or esm_voices.get(_sanitize_voice_key(low_name))
        if personal:
            return personal
    if "ordinator" in low_name:
        return "mw_ordinator"

    creature_probe = " ".join(part for part in (low_ckey, low_name, low_race, low_ctype) if part).replace("_", " ")
    if "werewolf" in creature_probe:
        return "mw_werewolf"
    if any(tok in creature_probe for tok in _CREATURE_VOICE_SIXTH_HOUSE):
        return "mw_ascended_sleeper"
    if "vampire" in creature_probe:
        return "mw_vampire"

    is_creature_hint = bool(
        low_ckey
        or low_ctype in ("normal", "daedra", "undead", "humanoid", "creature")
        or low_race in ("creature", "ghost", "undead", "robot", "construct", "automaton", "daedra")
        or str(gender or "").strip().lower() == "creature"
    )
    if is_creature_hint:
        if any(tok in creature_probe for tok in _CREATURE_VOICE_FEMALE_DAEDRA):
            return "mw_dunmer_f"
        if any(tok in creature_probe for tok in _CREATURE_VOICE_CONSTRUCT):
            return "mw_altmer_m"
        if any(tok in creature_probe for tok in _CREATURE_VOICE_UNDEAD_GHOST) or "undead" in low_ctype:
            return "mw_vampire"
        if any(tok in creature_probe for tok in _CREATURE_VOICE_DAEDRA) or "daedra" in low_ctype:
            return "mw_orc_m"
        return "mw_argonian_m"

    race_clean = _RACE_MAP.get(low_race) or _RACE_KEYS.get(_voice_file_key(low_race))
    if not race_clean:
        # Modded humanoid race families (Tamriel Rebuilt / Project Tamriel / custom race mods)
        if any(tok in low_race for tok in ("khajiit", "ohmes", "suthay", "cathay", "dagi", "pahmar", "senche", "alfiq")):
            race_clean = "khajiit"
        elif any(tok in low_race for tok in ("argonian", "saxhleel", "tsaesci", "lizard")):
            race_clean = "argonian"
        elif any(tok in low_race for tok in ("chimer", "dwemer", "dunmer", "dark elf")):
            race_clean = "dunmer"
        elif any(tok in low_race for tok in ("bosmer", "wood elf")):
            race_clean = "bosmer"
        elif any(tok in low_race for tok in ("maormer", "ayleid", "falmer", "altmer", "high elf", "elf")):
            race_clean = "altmer"
        elif any(tok in low_race for tok in ("colovian", "nibenese", "imperial")):
            race_clean = "imperial"
        elif any(tok in low_race for tok in ("reach", "breton")):
            race_clean = "breton"
        elif any(tok in low_race for tok in ("skaal", "nord", "atmoran")):
            race_clean = "nord"
        elif any(tok in low_race for tok in ("orc", "orsimer", "goblin")):
            race_clean = "orc"
        elif any(tok in low_race for tok in ("redguard", "yokudan")):
            race_clean = "redguard"
        else:
            race_clean = "dunmer"
    g_code = "f" if str(gender or "").strip().lower().startswith("f") else "m"
    return f"mw_{race_clean}_{g_code}"


def init_voice_config(env_dict: dict) -> None:
    global _config
    values = {str(k): str(v) for k, v in env_dict.items()}
    _config = VoicePipelineConfig.from_mapping(values)
    issues = _config.diagnostics()
    if issues:
        raise VoiceConfigurationError("; ".join(issue.message for issue in issues))

    legacy_voice = _flag(values, "VOICE_ENABLED", True)
    mic_enabled = _flag(values, "MIC_ENABLED", legacy_voice)
    tts_enabled = _flag(values, "VOICE_OUTPUT_ENABLED", legacy_voice)

    VOICE_CONFIG.update(
        enabled=tts_enabled,
        mic_enabled=mic_enabled,
        tts_enabled=tts_enabled,
        provider="xtts",
        volume=float(values.get("VOICE_VOLUME", "1.0") or "1.0"),
    )
    ensure_voice_slots()
    print(
        f"[MW VOICE] Mic={'ON' if mic_enabled else 'OFF'} (whisper-server {_config.whisper.service_url}), "
        f"Voice output={'ON' if tts_enabled else 'OFF'} (XTTS {_config.xtts.service_url})."
    )


# When the voice server is confirmed down, skip voice for a while instead of stalling every sentence
# ~6 s on connection retries (that delay also held back the subtitles). Retried automatically after.
_XTTS_DOWN_BACKOFF_SECONDS = 30.0
_xtts_down_until = 0.0
_xtts_ready_seen = False


def _xtts_model_state() -> str:
    """The voice server's own state ("loading", "warming", "ok", "error"), or "" when it cannot be asked.

    tools/voice-clone/clone_server.py listens before its model has loaded (about a minute after launch) and
    holds every line until it is ready. Posting a line then blocked the caller for the full 30 s timeout: the O
    line waited 30 s and came back silent, and the timeout then marked the server down for 30 s more, so the
    NPC's answer was silent too, although the model was ready seconds later (daemon_debug.log 2026-12-05 21:56).
    """
    try:
        with urlopen_local(_config.xtts.service_url.rstrip("/") + "/status", timeout=1.5) as response:
            state = json.loads(response.read() or b"{}")
        return str(state.get("status") or "") if isinstance(state, dict) else ""
    except Exception:
        return ""


# The voice model takes about a minute after the daemon starts the voice server (2026-12-05 log: 53-59 s).
# Until it can speak, NPCs must not answer at all: a line without its voice is not acceptable, and the
# player is told what is happening instead (main.py: "please wait" notice + voice_status.json).
VOICE_LOAD_ESTIMATE_SECONDS = 60.0
_VOICE_START_GRACE_SECONDS = 180.0  # how long a server we launched may take to answer /status at all
_voice_started_at = 0.0
_voice_state_cache: tuple[str, float] = ("", -1.0)


def note_voice_server_started() -> None:
    """main.py launched the voice server just now: it counts as loading until it says it is ready."""
    global _voice_started_at, _xtts_ready_seen, _voice_state_cache
    import time as _time
    _voice_started_at = _time.monotonic()
    _xtts_ready_seen = False
    _voice_state_cache = ("", -1.0)


def voice_loading_seconds_left() -> int | None:
    """None when NPC voices can speak (or voice output is off); otherwise a rough count of seconds to wait."""
    global _xtts_ready_seen, _voice_state_cache
    import time as _time
    if not VOICE_CONFIG.get("tts_enabled", True) or _xtts_ready_seen:
        return None
    now = _time.monotonic()
    state, asked_at = _voice_state_cache
    if now - asked_at >= 1.0:
        state = _xtts_model_state()
        _voice_state_cache = (state, now)
    if state == "ok":
        _xtts_ready_seen = True
        return None
    since_start = now - _voice_started_at if _voice_started_at else None
    starting = since_start is not None and since_start < _VOICE_START_GRACE_SECONDS
    if state in ("loading", "warming") or (state == "" and starting):
        if since_start is None:
            return 30
        return max(5, int(VOICE_LOAD_ESTIMATE_SECONDS - since_start + 0.5))
    return None


def _xtts_audio(text: str, speaker_wav: str, req_id: str) -> bytes:
    global _xtts_down_until
    if _config is None:
        raise VoiceConfigurationError("voice is not initialized")
    import time as _time
    global _xtts_ready_seen
    if _time.monotonic() < _xtts_down_until:
        raise VoiceServiceUnavailableError(
            f"XTTS voice server is not running at {_config.xtts.service_url}; showing subtitles only"
        )
    if not _xtts_ready_seen:
        # main.py turns away every voiced request while the model loads (voice_loading_seconds_left) and the
        # game tells the player to wait, so no NPC line is generated then. This only stops a stray line from
        # blocking 30 s on a server that cannot speak yet.
        state = _xtts_model_state()
        if state in ("loading", "warming"):
            raise VoiceServiceUnavailableError("the voice model is still loading")
        _xtts_ready_seen = state == "ok"
    payload = {
        "text": text,
        "speaker_wav": speaker_wav,
        "language": _config.xtts.language,
    }
    try:
        from sentient_core import gameplay
        # VOICE_SPEED (default 1.15): XTTS copies the slow, dramatic pace of Morrowind's voice actors at 1.0.
        payload["speed"] = gameplay.voice_speed()
    except Exception:
        pass
    data = b""
    last_exc: Exception | None = None
    for attempt in range(8):
        request = urllib.request.Request(
            _config.xtts.service_url.rstrip("/") + "/tts_to_audio/",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Request-ID": req_id[:64]},
            method="POST",
        )
        try:
            with urlopen_local(request, timeout=_config.xtts.timeout_seconds) as response:
                data = response.read()
            last_exc = None
            break
        except (urllib.error.URLError, OSError) as exc:
            last_exc = exc
            is_refused = (
                isinstance(getattr(exc, "reason", None), ConnectionRefusedError)
                or "10061" in str(exc)
                or "connection refused" in str(exc).lower()
            )
            if is_refused and "127.0.0.1:8021" in _config.xtts.service_url and attempt < 7:
                _time.sleep(0.75)
                continue
            break
    if last_exc is not None:
        _xtts_ready_seen = False
        # 503 = the server is up but still loading its model (about a minute after launch): check again soon.
        # A timeout means a busy or loading server, not a dead one: never silence the next lines for 30 s over it.
        still_loading = isinstance(last_exc, urllib.error.HTTPError) and last_exc.code == 503
        timed_out = isinstance(last_exc, TimeoutError) or "timed out" in str(last_exc).lower()
        _xtts_down_until = _time.monotonic() + (5.0 if still_loading or timed_out else _XTTS_DOWN_BACKOFF_SECONDS)
        raise VoiceServiceUnavailableError(f"XTTS clone server failed: {last_exc}") from last_exc
    _xtts_down_until = 0.0
    return _normalize_wav_to_pcm16(data)


def _post_xtts(text: str, speaker_wav: str, req_id: str) -> str:
    # The clone server renders 220-character chunks serially before replying.
    # Give each chunk its own request, keeping one WAV and one lip track per turn.
    if len(text) <= 220:
        data = _xtts_audio(text, speaker_wav, req_id)
    else:
        import io
        output = io.BytesIO()
        remaining = text
        audio_format = None
        with wave.open(output, "wb") as dest:
            while remaining:
                cut = len(remaining)
                if cut > 220:
                    window = remaining[:221]
                    ends = [m.start() for m in re.finditer(r"""(?<=[.!?…])\s""", window)]
                    cut = ends[-1] if ends else window.rfind(" ")
                    if cut <= 0:
                        cut = 220
                part, remaining = remaining[:cut].strip(), remaining[cut:].lstrip()
                chunk = _xtts_audio(part, speaker_wav, req_id)
                with wave.open(io.BytesIO(chunk), "rb") as src:
                    fmt = src.getparams()[:3]
                    if audio_format is None:
                        audio_format = fmt
                        dest.setparams(src.getparams())
                    elif audio_format != fmt:
                        raise VoiceServiceUnavailableError("XTTS changed audio format during a turn")
                    dest.writeframesraw(src.readframes(src.getnframes()))
        data = output.getvalue()

    global _voice_slot_index
    output_dir = ensure_voice_slots()
    with _voice_slot_lock:
        slot_num = _voice_slot_index % _VOICE_SLOT_COUNT
        _voice_slot_index += 1
    target = output_dir / f"voice_slot_{slot_num:02d}.wav"
    target.write_bytes(_level_dialogue_wav(data))
    _write_mwse_lip_twin(target)  # written after the WAV, so a fresh twin is never older than it
    # The game sound APIs consume VFS paths relative to Data Files, not host paths.
    return f"Sound/sentient_voice/generated/{target.name}"


def generate_npc_speech(
    text: str,
    race_code: str = "d",
    gender: str = "m",
    output_path: Optional[str] = None,
    creature_key: Optional[str] = None,
    npc_name: Optional[str] = None,
    race: Optional[str] = None,
    req_id: str = "",
    creature_type: Optional[str] = None,
) -> Optional[str]:
    if not VOICE_CONFIG.get("tts_enabled") or not str(text or "").strip():
        return None
    race_name = race or race_code or "dunmer"
    speaker_wav = resolve_morrowind_speaker(
        race_name,
        gender,
        npc_name=npc_name,
        creature_key=creature_key,
        creature_type=creature_type,
    )
    tts_text = _prepare_tts_prosody_text(text)
    if not tts_text:
        return None
    return _post_xtts(tts_text, speaker_wav, req_id or speaker_wav)


def generate_npc_voice(*args, **kwargs) -> Optional[str]:
    return generate_npc_speech(*args, **kwargs)


def generate_multi_npc_speech(text: str, participants: list, req_id: str = "") -> Optional[str]:
    p = participants[0] if participants else {}
    if hasattr(p, "get"):
        return generate_npc_speech(
            text,
            p.get("race", p.get("race_code", "dunmer")),
            p.get("gender", "m"),
            npc_name=p.get("name", "speaker"),
            req_id=req_id,
        )
    return generate_npc_speech(
        text,
        getattr(p, "race", "dunmer"),
        getattr(p, "gender", "m"),
        npc_name=getattr(p, "display_name", "speaker"),
        req_id=req_id,
    )


def generate_player_speech(
    text: str,
    player_name: str = "",
    race_code: str = "dunmer",
    gender: str = "m",
    req_id: str = "",
) -> Optional[str]:
    return generate_npc_speech(text, race_code, gender, npc_name=player_name or "player", req_id=req_id)


def _encode_multipart(file_name: str, audio_bytes: bytes, fields: dict[str, str]) -> tuple[bytes, str]:
    boundary = f"----SentientBoundary{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for key, value in fields.items():
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )
    chunks.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{file_name}"\r\n'
            f"Content-Type: audio/wav\r\n\r\n"
        ).encode("utf-8")
        + audio_bytes
        + f"\r\n--{boundary}--\r\n".encode("utf-8")
    )
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def whisper_endpoint() -> str:
    return _config.whisper.service_url if _config is not None else ""


def _accepted_hands_free_transcript(parsed):
    """Only promote acoustic evidence to player dialogue; never blacklist the words themselves."""
    if not isinstance(parsed, dict) or not isinstance(parsed.get("segments"), list):
        raise VoiceServiceUnavailableError("Whisper response lacks speech-confidence segments")
    accepted = []
    for segment in parsed["segments"]:
        if not isinstance(segment, dict) or not str(segment.get("text") or "").strip():
            continue
        text = str(segment["text"]).strip()
        try:
            likelihood = float(segment["avg_logprob"])
            silence = float(segment["no_speech_prob"])
            duration = float(segment["end"]) - float(segment["start"])
        except (KeyError, ValueError, TypeError):
            raise VoiceServiceUnavailableError("Whisper response lacks usable speech confidence")
        short = len(re.findall(r"\w+", text)) <= 3
        verified = (duration >= .22 and 0 <= silence < (.38 if short else .55)
                    and 0 >= likelihood >= (-.65 if short else -1.0))
        if not verified:
            print(f"[WHISPER INPUT] Rejected unverified hands-free audio "
                  f"(logprob={likelihood:.3f}, silence={silence:.3f}, duration={duration:.2f}s).")
            return ""  # don't route a confidently spoken fragment of an uncertain player sentence
        accepted.append(text)
    return " ".join(accepted)


def transcribe_audio(audio_path: str, *, recover=None, hands_free=False) -> str:
    """Transcribe one finished toggle-to-talk recording via whisper-server HTTP."""
    if _config is None:
        raise VoiceConfigurationError("voice is not initialized")
    if not VOICE_CONFIG.get("mic_enabled"):
        raise VoiceConfigurationError("microphone input is disabled by configuration")
    _config.validate()
    source = Path(audio_path).expanduser().resolve()
    if not source.is_file():
        raise VoiceServiceUnavailableError(f"toggle-to-talk recording is unavailable: {source}")

    fields = {"language": _config.whisper.language, "response_format": "json"}
    if hands_free:
        fields.update(response_format="verbose_json", temperature_inc="0", token_timestamps="false")
    classified = getattr(_capture_context, "classified", None) == source
    _capture_context.classified = None
    if classified:
        # Whisper's second VAD can discard the entire WebRTC-approved utterance.
        # Leave server defaults intact for push-to-talk and RMS-only capture.
        fields["vad"] = "false"
    body, content_type = _encode_multipart(source.name, source.read_bytes(), fields)
    url = _config.whisper.service_url.rstrip("/") + "/inference"
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": content_type},
        method="POST",
    )
    for attempt in range(2 if recover is not None else 1):
        try:
            with urlopen_local(request, timeout=_config.whisper.timeout_seconds) as response:
                raw = response.read().decode("utf-8", errors="replace")
            break
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip() if exc.fp else str(exc)
            raise VoiceServiceUnavailableError(f"whisper-server HTTP {exc.code}: {detail[-300:]}") from exc
        except (urllib.error.URLError, OSError) as exc:
            cause = getattr(exc, "reason", exc)
            connection_lost = isinstance(cause, (ConnectionError,)) or getattr(cause, "winerror", None) in (10054, 10061)
            if not attempt and connection_lost and recover is not None:
                print(f"[WHISPER SERVICE ERROR] Lost connection: {exc}")
                if recover():
                    continue  # Same recorded audio, VAD settings, endpoint and model.
            raise VoiceServiceUnavailableError(f"whisper-server unavailable at {url}: {exc}") from exc

    text_raw = raw
    parsed = None
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            if "text" not in parsed:
                raise VoiceServiceUnavailableError("Whisper response lacks the text field")
            text_raw = str(parsed.get("text") or "")
    except ValueError:
        pass

    transcript = normalize_transcript(_accepted_hands_free_transcript(parsed) if hands_free else text_raw)
    if not transcript:
        gate = "local WebRTC" if classified else "server default"
        raise VoiceServiceUnavailableError(f"whisper-server returned an empty transcript (VAD={gate}, file={source.name})")
    return transcript


def _mci_command(command: str, *, ignore_errors: bool = False) -> None:
    """Run one Windows Media Control Interface command."""
    if sys.platform != "win32":
        raise VoiceServiceUnavailableError("native toggle-to-talk capture requires Windows")
    try:
        import ctypes

        winmm = ctypes.windll.winmm
        winmm.mciSendStringW.restype = ctypes.c_uint
        error_code = int(winmm.mciSendStringW(command, None, 0, None))
    except Exception as exc:
        if ignore_errors:
            return
        raise VoiceServiceUnavailableError(f"native microphone capture unavailable: {exc}") from exc
    if error_code and not ignore_errors:
        raise VoiceServiceUnavailableError(f"native microphone capture command failed ({error_code}): {command}")


def start_microphone_recording(req_id: str = "") -> str:
    """Start one native Windows microphone recording for toggle-to-talk."""
    global _recording_path
    if _config is None:
        raise VoiceConfigurationError("voice is not initialized")
    if not VOICE_CONFIG.get("mic_enabled"):
        raise VoiceConfigurationError("microphone input is disabled by configuration")
    _config.validate()
    with _recording_lock:
        if _recording_path is not None:
            return str(_recording_path)
        output_dir = _ROOT / "Data Files" / "Sound" / "sentient_voice" / "recordings"
        output_dir.mkdir(parents=True, exist_ok=True)
        safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", str(req_id or "toggle"))[:48] or "toggle"
        target = output_dir / f"mic_{safe_id}_{os.getpid()}.wav"
        _mci_command(f"close {_MCI_ALIAS}", ignore_errors=True)
        _mci_command(f"open new type waveaudio alias {_MCI_ALIAS}")
        _mci_command(
            f"set {_MCI_ALIAS} time format ms bitspersample 16 channels 1 samplespersec 16000 alignment 2 bytespersec 32000",
            ignore_errors=True,
        )
        try:
            _mci_command(f"record {_MCI_ALIAS}")
        except Exception:
            _mci_command(f"close {_MCI_ALIAS}", ignore_errors=True)
            raise
        _recording_path = target
        return str(target)


def stop_microphone_recording() -> str:
    """Stop and save the current native recording, returning its WAV path."""
    global _recording_path
    with _recording_lock:
        if _recording_path is None:
            raise VoiceServiceUnavailableError("no toggle-to-talk recording is active")
        target = _recording_path
        try:
            _mci_command(f"stop {_MCI_ALIAS}")
            escaped = str(target).replace('"', "")
            _mci_command(f'save {_MCI_ALIAS} "{escaped}"')
            _mci_command(f"close {_MCI_ALIAS}", ignore_errors=True)
        finally:
            _recording_path = None
        if not target.is_file():
            raise VoiceServiceUnavailableError(f"native microphone recording was not saved: {target}")
        return str(target)


def get_audio_duration_seconds(path: Optional[str]) -> float:
    if not path:
        return 0.0
    candidate = Path(path)
    if not candidate.is_file():
        candidate = _ROOT / "Data Files" / path.replace("/", "\\")
    if not candidate.is_file():
        return 0.0
    try:
        with wave.open(str(candidate), "rb") as wav:
            return wav.getnframes() / max(wav.getframerate(), 1)
    except (wave.Error, EOFError, OSError, struct.error):
        pass
    # Not 16-bit PCM (e.g. a 32-bit float WAV): read the length straight from the header.
    try:
        parsed = _parse_wav_header(candidate.read_bytes())
    except OSError:
        return 0.0
    if parsed is None:
        return 0.0
    fmt, _offset, length = parsed
    align = fmt["align"] or max(1, fmt["channels"] * max(fmt["bits"], 8) // 8)
    return (length // max(align, 1)) / max(fmt["rate"], 1)


def play_host_audio_async(path: Optional[str]) -> bool:
    """Fallback host audio player via Windows winsound if OpenMW VFS/OpenAL does not play a slot."""
    if not path or sys.platform != "win32":
        return False
    candidate = Path(path)
    if not candidate.is_file():
        candidate = _ROOT / "Data Files" / path.replace("/", "\\")
    if not candidate.is_file():
        return False
    try:
        import winsound
        winsound.PlaySound(str(candidate), winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
        return True
    except Exception as exc:
        print(f"[AI VOICE WARNING] Host winsound fallback failed for '{candidate}': {exc}")
        return False


def cancel_microphone_listen() -> None:
    """Signal any in-progress hands-free VAD microphone listen to stop immediately."""
    _cancel_listen_event.set()


def listen_for_speech_auto_vad(
    req_id: str = "",
    *,
    max_wait_for_speech_seconds: float = 12.0,
    silence_after_speech_seconds: float = 1.15,
    max_utterance_seconds: float = 22.0,
    on_listening=None,
) -> Optional[str]:
    """Hands-free microphone capture with automatic speech-start and silence-end detection.

    Records 16kHz 16-bit mono PCM chunks via Windows winmm waveInOpen, keeps a 0.5s pre-roll buffer,
    starts capturing when voice energy rises above the ambient noise floor, and automatically stops and
    returns the saved WAV path as soon as the speaker pauses for ``silence_after_speech_seconds``.
    Returns ``None`` if no speech occurred before timeout or if cancelled via ``cancel_microphone_listen()``.
    """
    if _config is None:
        raise VoiceConfigurationError("voice is not initialized")
    if not VOICE_CONFIG.get("mic_enabled"):
        raise VoiceConfigurationError("microphone input is disabled by configuration")
    if sys.platform != "win32":
        raise VoiceServiceUnavailableError("native hands-free microphone capture requires Windows")

    import ctypes
    import struct
    import time
    from collections import deque

    class WAVEFORMATEX(ctypes.Structure):
        _fields_ = [
            ("wFormatTag", ctypes.c_ushort),
            ("nChannels", ctypes.c_ushort),
            ("nSamplesPerSec", ctypes.c_uint),
            ("nAvgBytesPerSec", ctypes.c_uint),
            ("nBlockAlign", ctypes.c_ushort),
            ("wBitsPerSample", ctypes.c_ushort),
            ("cbSize", ctypes.c_ushort),
        ]

    class WAVEHDR(ctypes.Structure):
        _fields_ = [
            ("lpData", ctypes.c_char_p),
            ("dwBufferLength", ctypes.c_uint),
            ("dwBytesRecorded", ctypes.c_uint),
            ("dwUser", ctypes.c_size_t),
            ("dwFlags", ctypes.c_uint),
            ("dwLoops", ctypes.c_uint),
            ("lpNext", ctypes.c_void_p),
            ("reserved", ctypes.c_size_t),
        ]

    sample_rate = 16000
    # RMS measures loudness alone. Classify the PCM before reporting an interruption.
    _capture_context.classified = None
    try:
        import webrtcvad
        detector = webrtcvad.Vad(2)
    except (ImportError, OSError):
        detector = None
    frame_bytes = sample_rate // 50 * 2  # 20 ms, signed mono PCM16
    chunk_ms = 100  # 0.10s per buffer
    chunk_samples = (sample_rate * chunk_ms) // 1000
    chunk_bytes = chunk_samples * 2
    num_buffers = 8

    with _recording_lock:
        _cancel_listen_event.clear()
        winmm = ctypes.windll.winmm
        wfx = WAVEFORMATEX(1, 1, sample_rate, sample_rate * 2, 2, 16, 0)
        hwi = ctypes.c_void_p()
        rc = int(winmm.waveInOpen(ctypes.byref(hwi), 0xFFFFFFFF, ctypes.byref(wfx), 0, 0, 0))
        if rc != 0:
            raise VoiceServiceUnavailableError(f"waveInOpen failed with error code {rc}")

        buffers = [ctypes.create_string_buffer(chunk_bytes) for _ in range(num_buffers)]
        headers = [
            WAVEHDR(ctypes.cast(buf, ctypes.c_char_p), chunk_bytes, 0, 0, 0, 0, None, 0)
            for buf in buffers
        ]
        for hdr in headers:
            winmm.waveInPrepareHeader(hwi, ctypes.byref(hdr), ctypes.sizeof(hdr))
            winmm.waveInAddBuffer(hwi, ctypes.byref(hdr), ctypes.sizeof(hdr))

        winmm.waveInStart(hwi)
        # The microphone is really recording from here on: tell the game it's safe to speak.
        if on_listening is not None:
            try:
                on_listening()
            except Exception as exc:
                print(f"[SENTIENT_VOICE] mic-ready signal failed: {exc}")
        pre_roll: deque[bytes] = deque(maxlen=6)  # 0.6s lookback before speech trigger
        recorded_chunks: list[bytes] = []
        noise_samples: list[int] = []
        noise_floor = 120.0
        speech_started = False
        speech_trigger_count = 0
        silence_chunks = 0
        silence_chunks_needed = max(6, int(round(silence_after_speech_seconds / 0.10)))
        max_wait_chunks = max(20, int(round(max_wait_for_speech_seconds / 0.10)))
        max_speech_chunks = max(40, int(round(max_utterance_seconds / 0.10)))
        total_chunks = 0
        speech_chunks = 0
        buf_idx = 0

        try:
            while not _cancel_listen_event.is_set():
                hdr = headers[buf_idx]
                wait_loops = 0
                while not (hdr.dwFlags & 0x01):  # WHDR_DONE
                    if _cancel_listen_event.is_set():
                        break
                    time.sleep(0.01)
                    wait_loops += 1
                    if wait_loops > 150:
                        break
                if _cancel_listen_event.is_set():
                    break

                n_bytes = int(hdr.dwBytesRecorded)
                raw_pcm = buffers[buf_idx].raw[:n_bytes] if n_bytes > 0 else b""
                hdr.dwFlags &= ~0x01
                hdr.dwBytesRecorded = 0
                winmm.waveInAddBuffer(hwi, ctypes.byref(hdr), ctypes.sizeof(hdr))
                buf_idx = (buf_idx + 1) % num_buffers

                if len(raw_pcm) < 4:
                    continue

                n_short = len(raw_pcm) // 2
                samples = struct.unpack(f"<{n_short}h", raw_pcm[: n_short * 2])
                rms = (sum(s * s for s in samples) / max(1, n_short)) ** 0.5
                total_chunks += 1
                voiced = True
                if detector is not None:
                    votes = sum(detector.is_speech(raw_pcm[j:j + frame_bytes], sample_rate)
                                for j in range(0, len(raw_pcm) - frame_bytes + 1, frame_bytes))
                    voiced = votes >= 3


                if not speech_started:
                    pre_roll.append(raw_pcm)
                    if len(noise_samples) < 4 and rms < 550:
                        noise_samples.append(int(rms))
                        noise_floor = max(80.0, sum(noise_samples) / len(noise_samples))
                    threshold = max(340.0, min(1400.0, noise_floor * 2.6 + 140.0))
                    if voiced and rms >= threshold:
                        speech_trigger_count += 1
                        if speech_trigger_count >= 2:  # 0.20s of voice above threshold
                            speech_started = True
                            recorded_chunks.extend(pre_roll)
                            speech_chunks = len(recorded_chunks)
                            silence_chunks = 0
                    else:
                        speech_trigger_count = 0
                        if rms < noise_floor * 1.5:
                            noise_floor = 0.88 * noise_floor + 0.12 * max(70.0, rms)
                    if not speech_started and total_chunks >= max_wait_chunks:
                        break
                else:
                    recorded_chunks.append(raw_pcm)
                    speech_chunks += 1
                    end_threshold = max(250.0, min(1000.0, noise_floor * 1.9 + 90.0))
                    if not voiced or rms < end_threshold:
                        silence_chunks += 1
                        if silence_chunks >= silence_chunks_needed:
                            break
                    else:
                        silence_chunks = 0
                    if speech_chunks >= max_speech_chunks:
                        break
        finally:
            try:
                winmm.waveInReset(hwi)
                for hdr in headers:
                    winmm.waveInUnprepareHeader(hwi, ctypes.byref(hdr), ctypes.sizeof(hdr))
                winmm.waveInClose(hwi)
            except Exception:
                pass

        if _cancel_listen_event.is_set():
            return None
        if not speech_started or len(recorded_chunks) < 4:
            return None

        output_dir = _ROOT / "Data Files" / "Sound" / "sentient_voice" / "recordings"
        output_dir.mkdir(parents=True, exist_ok=True)
        safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", str(req_id or "vad"))[:48] or "vad"
        target = output_dir / f"mic_{safe_id}_{os.getpid()}.wav"
        with wave.open(str(target), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(b"".join(recorded_chunks))
        if detector is not None:
            _capture_context.classified = target.resolve()
        return str(target)


ensure_voice_slots()
