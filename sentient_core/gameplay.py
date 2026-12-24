"""Player-facing gameplay switches shared by the daemon, the Web Control Panel and both engine adapters.

Every switch lives in `.env` (editable from the Web Control Panel). The daemon reads them live on each
request; the engine scripts read the copy written to `config/gameplay.json`, which is refreshed when the
daemon starts and whenever settings are saved from the panel.

Defaults keep the mod behaving exactly as before, so a player who never opens the settings sees no change.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping, Optional, Union

from . import name_generator
from .settings import ENV_FILE, read_setting

_TRUE_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"0", "false", "no", "off"}

# key -> metadata used by the daemon (default), the panel (label/help/kind/options) and the engine config.
GAMEPLAY_SETTINGS: dict[str, dict[str, Any]] = {
    "MIC_TARGET_MODE": {
        "default": "open",
        "kind": "choice",
        "options": ["open", "look"],
        "label": "Microphone: who hears you",
        "help": "open = keep talking to your current partner (or whoever is nearest). "
                "look = whoever is under your crosshair when you speak becomes your partner.",
    },
    "TEXT_INPUT_ENABLED": {
        "default": "true",
        "kind": "bool",
        "label": "Typing box",
        "help": "Press the Type hotkey to type to NPCs. Works alongside the microphone.",
    },
    "DIALOGUE_CHAT_VOICE": {
        "default": "true",
        "kind": "bool",
        "label": "Voice in the dialogue menu",
        "help": "Speak replies aloud when you use the '* Chat *' topic in the normal dialogue menu. "
                "Turn off to keep the dialogue window text-only, like the original game.",
    },
    "RADIANT_REST_ENABLED": {
        "default": "true",
        "kind": "bool",
        "label": "Rest between NPC conversations",
        "help": "MWSE: after an automatic group conversation finishes, allow 20 seconds of normal behavior before another starts. Manual talk remains immediate.",
    },
    "MIC_READY_ICON": {
        "default": "true",
        "kind": "bool",
        "label": "Mic-ready icon",
        "help": "Show a clear 'speak now' microphone icon only while your voice is actually being recorded.",
    },
    "SHOW_ACTIVE_NPC_NAME": {
        "default": "true",
        "kind": "bool",
        "label": "Show who you're talking to",
        "help": "Show the name of your current conversation partner at the top of the screen.",
    },
    "GENERATED_NAMES_ENABLED": {
        "default": "true",
        "kind": "bool",
        "label": "Generated NPC names",
        "help": "Give generic guards, townsfolk and creatures their own lore-friendly names. "
                "Turn off to keep the original names (e.g. 'Guard'), for example with another naming mod.",
    },
    "CREATURE_SPEECH": {
        "default": "all",
        "kind": "choice",
        "options": ["all", "sentient", "none"],
        "label": "Which creatures can talk",
        "help": "all = every creature talks. sentient = Daedra, ghosts, Sixth House creatures, Dwemer "
                "constructs, humanoid creatures and unique talkers; animals, skeletons and zombies stay silent. "
                "none = no creature talks.",
    },
    "VOICE_SPEED": {
        "default": "1.15",
        "kind": "choice",
        "options": ["0.9", "1.0", "1.1", "1.15", "1.2", "1.3", "1.4"],
        "label": "Voice speed",
        "help": "How fast NPCs speak. 1.15 is natural conversation; 1.0 is the slower, dramatic pace of "
                "Morrowind's own voice actors.",
    },
    "AI_REPLY_LANGUAGE": {
        "default": "English",
        "kind": "text",
        "label": "Language NPCs speak",
        "help": "The language NPCs answer in, e.g. English, Russian, German, French, Polish.",
    },
    "MWSE_TEXT_ENCODING": {
        "default": "cp1252",
        "kind": "choice",
        "options": ["cp1252", "cp1251"],
        "label": "MWSE text encoding",
        "help": "Original Morrowind (MWSE) only. cp1252 = English/Western European game. "
                "cp1251 = Russian/Cyrillic game. OpenMW players can ignore this.",
    },
}

ENGINE_CONFIG_FILENAME = "gameplay.json"


def _raw(key: str, env_path: Union[str, Path, None]) -> Optional[str]:
    return read_setting(key, env_path=ENV_FILE if env_path is None else env_path)


def get(key: str, *, env_path: Union[str, Path, None] = None) -> str:
    """Normalized value of a gameplay setting, falling back to its default for missing or invalid values."""
    meta = GAMEPLAY_SETTINGS[key]
    default = str(meta["default"])
    raw = _raw(key, env_path)
    if raw is None or str(raw).strip() == "":
        return default
    value = str(raw).strip()
    if meta["kind"] == "bool":
        low = value.lower()
        if low in _TRUE_VALUES:
            return "true"
        if low in _FALSE_VALUES:
            return "false"
        return default
    if meta["kind"] == "choice":
        low = value.lower()
        return low if low in meta["options"] else default
    return value


def is_on(key: str, *, env_path: Union[str, Path, None] = None) -> bool:
    return get(key, env_path=env_path) == "true"


def all_values(*, env_path: Union[str, Path, None] = None) -> dict[str, str]:
    return {key: get(key, env_path=env_path) for key in GAMEPLAY_SETTINGS}


def engine_config(*, env_path: Union[str, Path, None] = None) -> dict[str, Any]:
    """The subset of switches the engine scripts need, as plain JSON types."""
    return {
        "mic_target_mode": get("MIC_TARGET_MODE", env_path=env_path),
        "text_input_enabled": is_on("TEXT_INPUT_ENABLED", env_path=env_path),
        "dialogue_chat_voice": is_on("DIALOGUE_CHAT_VOICE", env_path=env_path),
        "mic_ready_icon": is_on("MIC_READY_ICON", env_path=env_path),
        "radiant_rest_enabled": is_on("RADIANT_REST_ENABLED", env_path=env_path),
        "show_active_npc_name": is_on("SHOW_ACTIVE_NPC_NAME", env_path=env_path),
        "generated_names_enabled": is_on("GENERATED_NAMES_ENABLED", env_path=env_path),
        "creature_speech": get("CREATURE_SPEECH", env_path=env_path),
        "mwse_text_encoding": get("MWSE_TEXT_ENCODING", env_path=env_path),
    }


def write_engine_config(config_dir: Union[str, Path], *, env_path: Union[str, Path, None] = None) -> Path:
    target_dir = Path(config_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / ENGINE_CONFIG_FILENAME
    target.write_text(json.dumps(engine_config(env_path=env_path), indent=2), encoding="utf-8")
    return target


# ── Creature speech ────────────────────────────────────────────────────────────────────────────────────
# Undead that think and speak in Morrowind lore; every other undead (skeletons, bonewalkers, zombies,
# draugr, mummies...) counts as mindless.
_SPEAKING_UNDEAD_WORDS = ("lich", "vampire", "dagoth", "ascended sleeper", "ash ghoul", "ash slave")
_MINDLESS_HUMANOID_WORDS = ("ash zombie", "corprus", "ash_zombie")
# Unique creatures that talk in the vanilla game (the merchants), named outright so no category rule
# can ever silence them: the Mudcrab Merchant and Creeper, the scamp trader in Caldera.
_TALKING_CREATURE_IDS = {"mudcrab_unique", "scamp_creeper"}
_TALKING_CREATURE_NAMES = {"mudcrab merchant", "creeper"}


def _is_creature(entity_type: str) -> bool:
    return "creature" in str(entity_type or "").strip().lower()


def creature_can_talk(
    *,
    entity_type: str = "NPC",
    record_id: str = "",
    name: str = "",
    creature_type: str = "",
    mode: Optional[str] = None,
    env_path: Union[str, Path, None] = None,
) -> bool:
    """Whether an actor may speak under the CREATURE_SPEECH setting. NPCs always may."""
    if not _is_creature(entity_type):
        return True
    mode = (mode or get("CREATURE_SPEECH", env_path=env_path)).lower()
    if mode == "all":
        return True
    if mode == "none":
        return False

    rid = str(record_id or "").strip().lower()
    base_rid = rid.split("#", 1)[0]
    clean_name = name_generator.strip_instance_number(str(name or "")).strip().lower()
    probe = f"{clean_name} {base_rid.replace('_', ' ')}".strip()

    if base_rid in _TALKING_CREATURE_IDS or clean_name in _TALKING_CREATURE_NAMES:
        return True
    if name_generator.is_unique_canon_creature(clean_name):
        return True
    if any(word in probe for word in _MINDLESS_HUMANOID_WORDS):
        return False

    ctype = str(creature_type or "").strip().lower()
    category = name_generator.classify_creature_category(probe, creature_type)
    if category in ("ghost", "daedra"):
        return True
    if category == "undead":
        return any(word in probe for word in _SPEAKING_UNDEAD_WORDS)
    if category == "robot":
        return True  # Dwemer constructs are thinking machines, so they keep their voice.
    # Sixth House servants and other humanoid creatures speak; ordinary beasts do not.
    return "humanoid" in ctype or ctype == "3"


def filter_speaking_actors(actors: Any, *, env_path: Union[str, Path, None] = None) -> list:
    """Drop creatures that may not talk from a list of actor dicts (participants, candidates...)."""
    mode = get("CREATURE_SPEECH", env_path=env_path)
    if not isinstance(actors, list):
        return []
    if mode == "all":
        return list(actors)
    kept = []
    for actor in actors:
        if not isinstance(actor, Mapping):
            continue
        stats = actor.get("stats") if isinstance(actor.get("stats"), Mapping) else {}
        entity_type = str(actor.get("entity_type") or actor.get("type") or stats.get("entity_type") or "NPC")
        if creature_can_talk(
            entity_type=entity_type,
            record_id=str(actor.get("id") or actor.get("record_id") or ""),
            name=str(actor.get("name") or ""),
            creature_type=str(actor.get("creature_type") or stats.get("creature_type") or ""),
            mode=mode,
        ):
            kept.append(actor)
    return kept


def voice_speed(*, env_path: Union[str, Path, None] = None) -> float:
    """XTTS speaking speed for every voiced line (VOICE_SPEED)."""
    try:
        return min(max(float(get("VOICE_SPEED", env_path=env_path)), 0.5), 2.0)
    except ValueError:
        return float(GAMEPLAY_SETTINGS["VOICE_SPEED"]["default"])


# ── Language ──────────────────────────────────────────────────────────────────────────────────────────
def reply_language(*, env_path: Union[str, Path, None] = None) -> str:
    return get("AI_REPLY_LANGUAGE", env_path=env_path).strip() or "English"


def is_english(*, env_path: Union[str, Path, None] = None) -> bool:
    return reply_language(env_path=env_path).strip().lower() in {"english", "en", "en-us", "en-gb"}


def language_instruction(*, env_path: Union[str, Path, None] = None) -> str:
    """A prompt line asking for spoken text in the configured language, or '' for English."""
    if is_english(env_path=env_path):
        return ""
    lang = reply_language(env_path=env_path)
    return (
        f"\n\nLANGUAGE: Write every spoken line, reply and description in {lang}. Keep character names, "
        f"place names, and any required tags, labels or format keywords (such as [GIVE_ITEM: ...], "
        f"RESPONDING_NPC:, NONE, or JSON keys) exactly as instructed, untranslated."
    )
