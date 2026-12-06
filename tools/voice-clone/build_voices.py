"""Build the voice-clone reference clips from the player's own Morrowind voice files.

Writes 6-9 s mono 22,050 Hz 16-bit WAVs into ./speakers, named the way morrowind_voice_adapter.py asks for them:
  mw_<race>_<m|f>     ten races x two genders, from Data Files/Sound/Vo/<race>/<m|f>/Hlo_*, Idl_*, Srv_*
  mw_ordinator        from Vo/ord
  mw_npc_<name>       NPCs and creatures with their own voiced lines (Morrowind/Tribunal/Bloodmoon .esm)
  mw_<unique>         Vivec, Almalexia, Dagoth Ur, Yagrum Bagarn, Azura... where the game has their lines

Clips the player already put in ./speakers are never overwritten unless --force is given.
Usage: venv\\Scripts\\python.exe build_voices.py [--game "C:\\...\\Morrowind"] [--force]
Without --game it finds the Morrowind folder this tools\\voice-clone folder sits in.
"""
from __future__ import annotations

import argparse
import struct
import sys
import wave
from pathlib import Path

import numpy as np
import soundfile as sf

HERE = Path(__file__).resolve().parent
OUT_SR = 22050
TARGET_SECONDS = 7.0
MAX_SECONDS = 9.5
GAP_SECONDS = 0.30

RACES = {"a": "argonian", "b": "breton", "d": "dunmer", "h": "altmer", "i": "imperial",
         "k": "khajiit", "n": "nord", "o": "orc", "r": "redguard", "w": "bosmer"}
SPEECH_PREFIXES = ("hlo_", "idl_", "srv_", "int_")
NON_SPEECH_PREFIXES = ("atk_", "cratk_", "hit_", "batk_", "tatk_", "bhit_", "thit_", "bcratk_", "tcratk_", "fle_")
# Display name in the game data -> voice name the adapter asks for (morrowind_voice_adapter._UNIQUE_SPEAKERS).
UNIQUE_VOICES = {
    "vivec": "mw_vivec", "almalexia": "mw_almalexia", "dagoth ur": "mw_dagoth_ur", "yagrum bagarn": "mw_yagrum",
    "jiub": "mw_jiub", "socucius ergalla": "mw_socucius_ergalla", "sellus gravius": "mw_sellus_gravius",
    "hircine": "mw_hircine", "sheogorath": "mw_sheogorath", "molag bal": "mw_molag_bal",
    "mehrunes dagon": "mw_mehrunes_dagon", "malacath": "mw_malacath", "boethiah": "mw_boethiah",
    "mephala": "mw_mephala", "uncle sweetshare": "mw_uncle_sweetshare",
}
# Unique characters whose lines live in Vo/Misc under their own names (lower-case filename prefixes).
MISC_VOICES = {
    "mw_dagoth_ur": ("dagoth",),
    "mw_vivec": ("viv_hlo", "viv_idl", "viv_alm"),
    "mw_almalexia": ("tr_almgreet", "tr_almaend"),
    "mw_azura": ("da_azura", "azura", "a2-6_azura", "tr_azuraend"),
    "mw_boethiah": ("da_boethiah",),
    "mw_malacath": ("da_malacath",),
    "mw_mehrunes_dagon": ("da_mehrunes",),
    "mw_mephala": ("da_mephala",),
    "mw_molag_bal": ("da_molagbal",),
    "mw_sheogorath": ("da_sheogorath",),
    "mw_hircine": ("bm_wildhunt",),
    "mw_ascended_sleeper": ("slpr",),
}
GENERIC_SKIP = {"guard", "imperialguard", "ordinator", "dreamer", "vampire", "bandit", "smuggler",
                "dialogplaceholder", "chargencaptain"}


def sanitize(name: str) -> str:
    return str(name or "").replace(" ", "").strip().lower()


def load_clip(path: Path) -> np.ndarray | None:
    """Mono float audio at OUT_SR with leading/trailing silence trimmed, or None if unreadable/too quiet."""
    try:
        data, sr = sf.read(str(path), dtype="float32", always_2d=True)
    except Exception:
        return None
    return prepare(data.mean(axis=1), int(sr))


def prepare(mono: np.ndarray, sr: int) -> np.ndarray | None:
    """Resample mono audio to OUT_SR and trim silence; None if too quiet to be speech."""
    if sr != OUT_SR and len(mono) > 1:
        from scipy.signal import resample_poly
        g = np.gcd(int(sr), OUT_SR)
        mono = resample_poly(mono, OUT_SR // g, int(sr) // g).astype(np.float32)
    level = np.abs(mono)
    if level.max() < 0.02:
        return None
    voiced = np.where(level > level.max() * 0.04)[0]
    pad = int(OUT_SR * 0.05)
    return mono[max(0, voiced[0] - pad): voiced[-1] + pad]


def assemble(paths: list[Path]) -> np.ndarray | None:
    """Join the longest clean lines (2-8 s each) into one ~7 s reference with short gaps."""
    return assemble_arrays([a for a in (load_clip(p) for p in paths) if a is not None])


def assemble_arrays(decoded: list[np.ndarray]) -> np.ndarray | None:
    """Same as assemble(), for clips that are already decoded (e.g. read from a BSA archive)."""
    clips = [a for a in decoded if 2.0 * OUT_SR <= len(a) <= 8.0 * OUT_SR]
    if not clips:  # nothing in the sweet spot: take whatever is speech-length at all
        clips = [a for a in decoded if len(a) >= 0.8 * OUT_SR]
    if not clips:
        return None
    clips.sort(key=len, reverse=True)
    gap = np.zeros(int(OUT_SR * GAP_SECONDS), dtype=np.float32)
    out, total = [], 0.0
    for clip in clips:
        if total >= TARGET_SECONDS or total + len(clip) / OUT_SR > MAX_SECONDS:
            continue
        if out:
            out.append(gap)
            total += GAP_SECONDS
        out.append(clip)
        total += len(clip) / OUT_SR
    if not out:  # every line is longer than the limit: use the start of the longest one
        out = [clips[0][: int(OUT_SR * MAX_SECONDS)]]
    joined = np.concatenate(out)
    return joined / max(float(np.abs(joined).max()), 1e-6) * 0.89  # peak about -1 dB


def write_wav(path: Path, audio: np.ndarray) -> None:
    pcm = (np.clip(audio, -1.0, 1.0) * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(OUT_SR)
        wf.writeframes(pcm.tobytes())


def scan_esm_voices(data_dir: Path) -> tuple[dict[str, list[Path]], dict[str, str]]:
    """Speaker id -> its voiced dialogue clips, and speaker id -> display name, from the three master files."""
    vo_dir = data_dir / "Sound" / "Vo"
    clips: dict[str, list[Path]] = {}
    names: dict[str, str] = {}
    for esm in ("Morrowind.esm", "Tribunal.esm", "Bloodmoon.esm"):
        p = data_dir / esm
        if not p.is_file():
            continue
        raw = p.read_bytes()
        pos, n = 0, len(raw)
        while pos + 16 <= n:
            rtype = raw[pos:pos + 4]
            size = struct.unpack_from("<I", raw, pos + 4)[0]
            pos += 16
            end = pos + size
            if rtype in (b"NPC_", b"CREA", b"INFO"):
                fields: dict[bytes, str] = {}
                q = pos
                while q + 8 <= end:
                    sub = raw[q:q + 4]
                    ssz = struct.unpack_from("<I", raw, q + 4)[0]
                    q += 8
                    if sub in (b"NAME", b"FNAM", b"ONAM", b"SNAM") and sub not in fields:
                        fields[sub] = raw[q:q + ssz].rstrip(b"\x00").decode("cp1252", "replace").strip()
                    q += ssz
                if rtype in (b"NPC_", b"CREA") and fields.get(b"NAME") and fields.get(b"FNAM"):
                    names[fields[b"NAME"].lower()] = fields[b"FNAM"]
                elif rtype == b"INFO" and fields.get(b"ONAM") and fields.get(b"SNAM"):
                    rel = fields[b"SNAM"].replace("/", "\\").lstrip("\\")
                    if rel.lower().startswith("vo\\"):
                        rel = rel[3:]
                    base = Path(rel).name.lower()
                    clip = vo_dir / rel
                    if not base.startswith(NON_SPEECH_PREFIXES) and clip.is_file():
                        clips.setdefault(fields[b"ONAM"].lower(), []).append(clip)
            pos = end
    return clips, names


def find_game_folder() -> Path | None:
    """The Morrowind folder (the one holding Data Files) that this tools\\voice-clone folder belongs to."""
    for cand in (HERE.parents[1], HERE.parents[1] / "Morrowind", HERE.parents[2]):
        if (cand / "Data Files" / "Sound" / "Vo").is_dir():
            return cand
    return None


def main() -> int:
    parser = argparse.ArgumentParser()
    found = find_game_folder()
    parser.add_argument("--game", default=str(found) if found else "", help="Morrowind folder (contains Data Files)")
    parser.add_argument("--out", default=str(HERE / "speakers"))
    parser.add_argument("--force", action="store_true", help="overwrite clips that already exist")
    args = parser.parse_args()

    data_dir = Path(args.game) / "Data Files"
    vo_dir = data_dir / "Sound" / "Vo"
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    if not vo_dir.is_dir():
        print(f"Morrowind voice files not found at {vo_dir}")
        return 1

    made, kept, missing = [], [], []

    def emit(voice: str, paths: list[Path]) -> None:
        target = out_dir / f"{voice}.wav"
        if target.exists() and not args.force:
            kept.append(voice)
            return
        audio = assemble(paths)
        if audio is None:
            missing.append(voice)
            return
        write_wav(target, audio)
        made.append(voice)

    def speech_files(folder: Path) -> list[Path]:
        return sorted(p for p in folder.glob("*.mp3") if p.name.lower().startswith(SPEECH_PREFIXES))

    for letter, race in RACES.items():
        for g in ("m", "f"):
            emit(f"mw_{race}_{g}", speech_files(vo_dir / letter / g))
    emit("mw_ordinator", speech_files(vo_dir / "ord"))
    misc = sorted((vo_dir / "Misc").glob("*.mp3"))
    for voice, prefixes in MISC_VOICES.items():
        files = [p for p in misc if p.name.lower().startswith(prefixes)]
        if files:
            emit(voice, files)

    clips, names = scan_esm_voices(data_dir)
    for speaker_id, files in sorted(clips.items()):
        display = names.get(speaker_id, "")
        if sanitize(speaker_id) in GENERIC_SKIP or sanitize(display) in GENERIC_SKIP:
            continue
        if sum(f.stat().st_size for f in files) < 20_000:  # too little voiced audio to clone from
            continue
        targets = {f"mw_npc_{sanitize(speaker_id)}"}
        if display:
            targets.add(f"mw_npc_{sanitize(display)}")
            unique = UNIQUE_VOICES.get(display.lower())
            if unique:
                targets.add(unique)
        for voice in sorted(targets):
            emit(voice, files)

    print(f"Made {len(made)} voice clips, kept {len(kept)} existing, {len(missing)} had no usable audio.")
    if missing:
        print("No usable audio for: " + ", ".join(missing))
    print(f"Clips are in {out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
