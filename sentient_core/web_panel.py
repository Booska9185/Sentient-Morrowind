"""Local Web Control Panel on 127.0.0.1 (Sentient Morrowind Reimagined Vision §18).

Provides the single management interface for Sentient Morrowind while the game is
running or closed:
- Saves & Timelines: every world/save with its AI checkpoints, branches, active branch,
  restore branch, and delete branch.
- Memories & Bios: each NPC's and creature's memory, sticky bio, stable name, canon
  Morrowind.esm lore (3,041 NPCs), and voice profile, readable and correctable.
- World: factions (from data/esm_factions.csv), rumors, organic quests, and player history.
- Settings: local or cloud model, model address, voices, microphone, hotkeys, debug switch.
- Status: Sentient connected, current memory timeline, voice ready, mic ready, nearby actors.
- Diagnostics: recent errors and logs, hidden in the UI until deliberately opened.

Standard library only; bound strictly to 127.0.0.1.
"""
from __future__ import annotations

import csv
import gzip
import json
import os
import re
import shutil
import sqlite3
import threading
import time
from datetime import datetime, timezone
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# --- npc-engine: Sentient NPC Engine hooks (stamped by "Sentient NPC Engine/stamp.py"; the "Ask the DM" page at /dm) ---
try:
    from . import npc_dm_web as _npc_dm_web
except Exception:  # without the engine the panel is exactly as before
    _npc_dm_web = None
# --- end npc-engine ---
from pathlib import Path
from typing import Any, Mapping
from urllib.error import HTTPError
from urllib.parse import parse_qs, unquote, urlparse

import prompt_generator
from . import gameplay
from .http_local import urlopen_local
from .memory import MemoryStore
from .settings import debug_enabled, read_setting
from .worldbuilding import QuestSeed


DEFAULT_HOTKEYS = {
    "HOTKEY_TALK": "K",
    "MICROPHONE_HOTKEY": "V",
    "HOTKEY_LISTEN": "L",
    "HOTKEY_DESCRIBE": "O",
    "HOTKEY_ACCEPT": "Y",
    "HOTKEY_DECLINE": "N",
    "HOTKEY_TYPE": "ENTER",
}

# Hotkeys are single letters, except these named keys.
NAMED_HOTKEYS = {"ENTER"}

EDITABLE_SETTING_KEYS = (
    "API_PROVIDER",
    "OPENROUTER_MODEL",
    "LOCAL_LLM_URL",
    "LOCAL_LLM_MODEL",
    "PRIMARY_MODEL",
    "FALLBACK_MODEL",
    "LIGHTWEIGHT_MODEL",
    "MIC_ENABLED",
    "VOICE_OUTPUT_ENABLED",
    "AMBIENT_BARKS_ENABLED",
    *gameplay.GAMEPLAY_SETTINGS.keys(),
    "WHISPER_SERVER_URL",
    "WHISPER_LANGUAGE",
    "XTTS_SERVICE_URL",
    "XTTS_LANGUAGE",
    "SENTIENT_DEBUG",
    "HOTKEY_TALK",
    "MICROPHONE_HOTKEY",
    "HOTKEY_TYPE",
    "HOTKEY_LISTEN",
    "HOTKEY_DESCRIBE",
    "HOTKEY_ACCEPT",
    "HOTKEY_DECLINE",
)

# Friendly labels and input kinds for the Settings tab. Keys not listed show as plain text boxes.
# For "bool" kinds, on/off are the exact strings written to .env.
SETTING_META: dict[str, dict[str, Any]] = {
    "API_PROVIDER": {"label": "AI provider", "kind": "choice", "options": ["local", "gemini", "openrouter"],
                     "help": "local = your own model server. gemini / openrouter = cloud (needs an API key in .env)."},
    "OPENROUTER_MODEL": {"label": "OpenRouter model", "kind": "text"},
    "LOCAL_LLM_URL": {"label": "Local model address", "kind": "text"},
    "LOCAL_LLM_MODEL": {"label": "Local model name", "kind": "text"},
    "PRIMARY_MODEL": {"label": "Cloud model", "kind": "text"},
    "FALLBACK_MODEL": {"label": "Cloud fallback model", "kind": "text"},
    "LIGHTWEIGHT_MODEL": {"label": "Cloud lightweight model", "kind": "text"},
    "MIC_ENABLED": {"label": "Microphone input", "kind": "bool", "on": "true", "off": "false",
                    "help": "Talk with your voice (needs the whisper-server)."},
    "VOICE_OUTPUT_ENABLED": {"label": "Spoken NPC voices", "kind": "bool", "on": "true", "off": "false",
                             "help": "NPCs speak out loud (needs the XTTS voice-clone server)."},
    "AMBIENT_BARKS_ENABLED": {"label": "Ambient barks", "kind": "bool", "on": "true", "off": "false",
                              "help": "NPCs make passing remarks and mutter to themselves."},
    "WHISPER_SERVER_URL": {"label": "Whisper server address", "kind": "text"},
    "WHISPER_LANGUAGE": {"label": "Microphone language", "kind": "text",
                         "help": "Language code you speak in, e.g. en, ru, de, fr, pl."},
    "XTTS_SERVICE_URL": {"label": "Voice-clone server address", "kind": "text"},
    "XTTS_LANGUAGE": {"label": "Voice language", "kind": "text",
                      "help": "Language code NPC voices speak, e.g. en, ru, de, fr, pl. Match the NPC language."},
    "SENTIENT_DEBUG": {"label": "Debug logging", "kind": "bool", "on": "1", "off": "0",
                       "help": "Extra detail in the daemon window and logs, for bug reports."},
    "HOTKEY_TALK": {"label": "Hotkey: make someone answer", "kind": "text",
                    "help": "The failsafe for crowded rooms: the NPC you look at (or the best-placed one) answers you."},
    "MICROPHONE_HOTKEY": {"label": "Hotkey: microphone on/off", "kind": "text"},
    "HOTKEY_TYPE": {"label": "Hotkey: open typing box", "kind": "text",
                    "help": "A letter, or ENTER."},
    "HOTKEY_LISTEN": {"label": "Hotkey: listening on/off", "kind": "text",
                      "help": "Listening is on by default: NPCs chat among themselves and call out. This switches it off and on."},
    "HOTKEY_DESCRIBE": {"label": "Hotkey: speak to NPCs", "kind": "text",
                        "help": "Your character says something to the NPC you face or the one nearest you, in their own voice, and that NPC answers. With nobody near, it is said aloud."},
    "HOTKEY_ACCEPT": {"label": "Hotkey: accept / give", "kind": "text"},
    "HOTKEY_DECLINE": {"label": "Hotkey: decline / refuse", "kind": "text"},
}
for _gp_key, _gp_meta in gameplay.GAMEPLAY_SETTINGS.items():
    SETTING_META[_gp_key] = {
        "label": _gp_meta["label"],
        "kind": _gp_meta["kind"],
        "help": _gp_meta["help"],
        **({"options": list(_gp_meta["options"])} if _gp_meta["kind"] == "choice" else {}),
        **({"on": "true", "off": "false"} if _gp_meta["kind"] == "bool" else {}),
    }


def normalize_hotkey(key: str, value: str) -> str:
    """One upper-case letter, or a named key such as ENTER; anything else falls back to the default."""
    val = str(value or "").strip().upper()
    if val in ("RETURN",):
        val = "ENTER"
    if val in NAMED_HOTKEYS:
        return val
    return (val[:1] or DEFAULT_HOTKEYS.get(key, "K")).upper()


def _safe_id(value: object, default: str = "default") -> str:
    text = re.sub(r"[^A-Za-z0-9_.-]", "_", str(value or default).strip())
    return text[:96] or default


def _player_gold(player: Mapping[str, Any] | None) -> int | None:
    if not isinstance(player, Mapping):
        return None
    direct = player.get("gold")
    if direct not in (None, ""):
        try:
            return int(direct)
        except (TypeError, ValueError):
            pass
    inv = player.get("inventory")
    if isinstance(inv, list):
        total = 0
        for item in inv:
            if not isinstance(item, Mapping):
                continue
            iid = str(item.get("id") or "").strip().lower()
            if iid == "gold" or iid.startswith("gold_"):
                try:
                    total += int(item.get("count") or 0)
                except (TypeError, ValueError):
                    pass
        return total
    return None


_MW_SKILL_META: dict[str, tuple[str, str, str]] = {
    "block": ("Block", "icons/k/combat_block.dds", "agility"),
    "armorer": ("Armorer", "icons/k/combat_armor.dds", "strength"),
    "mediumarmor": ("Medium Armor", "icons/k/combat_mediumarmor.dds", "endurance"),
    "heavyarmor": ("Heavy Armor", "icons/k/combat_heavyarmor.dds", "endurance"),
    "bluntweapon": ("Blunt Weapon", "icons/k/combat_blunt.dds", "strength"),
    "longblade": ("Long Blade", "icons/k/combat_longblade.dds", "strength"),
    "axe": ("Axe", "icons/k/combat_axe.dds", "strength"),
    "spear": ("Spear", "icons/k/combat_spear.dds", "endurance"),
    "athletics": ("Athletics", "icons/k/combat_athletics.dds", "speed"),
    "enchant": ("Enchant", "icons/k/magic_enchant.dds", "intelligence"),
    "destruction": ("Destruction", "icons/k/magic_destruction.dds", "willpower"),
    "alteration": ("Alteration", "icons/k/magic_alteration.dds", "willpower"),
    "illusion": ("Illusion", "icons/k/magic_illusion.dds", "personality"),
    "conjuration": ("Conjuration", "icons/k/magic_conjuration.dds", "intelligence"),
    "mysticism": ("Mysticism", "icons/k/magic_mysticism.dds", "willpower"),
    "restoration": ("Restoration", "icons/k/magic_restoration.dds", "willpower"),
    "alchemy": ("Alchemy", "icons/k/magic_alchemy.dds", "intelligence"),
    "unarmored": ("Unarmored", "icons/k/magic_unarmored.dds", "speed"),
    "security": ("Security", "icons/k/stealth_security.dds", "intelligence"),
    "sneak": ("Sneak", "icons/k/stealth_sneak.dds", "agility"),
    "acrobatics": ("Acrobatics", "icons/k/stealth_acrobatics.dds", "strength"),
    "lightarmor": ("Light Armor", "icons/k/stealth_lightarmor.dds", "agility"),
    "shortblade": ("Short Blade", "icons/k/stealth_shortblade.dds", "speed"),
    "marksman": ("Marksman", "icons/k/stealth_marksman.dds", "agility"),
    "mercantile": ("Mercantile", "icons/k/stealth_mercantile.dds", "personality"),
    "speechcraft": ("Speechcraft", "icons/k/stealth_speechcraft.dds", "personality"),
    "handtohand": ("Hand-to-hand", "icons/k/stealth_handtohand.dds", "speed"),
}

_MW_CLASSES: dict[str, tuple[str, list[str], list[str]]] = {
    "acrobat": ("stealth", ["Acrobatics", "Athletics", "Marksman", "Sneak", "Unarmored"], ["Speechcraft", "Alteration", "Spear", "Hand-to-hand", "Light Armor"]),
    "agent": ("stealth", ["Speechcraft", "Sneak", "Acrobatics", "Light Armor", "Short Blade"], ["Mercantile", "Conjuration", "Block", "Unarmored", "Illusion"]),
    "archer": ("combat", ["Marksman", "Long Blade", "Block", "Athletics", "Light Armor"], ["Medium Armor", "Unarmored", "Spear", "Restoration", "Sneak"]),
    "assassin": ("stealth", ["Sneak", "Marksman", "Light Armor", "Short Blade", "Acrobatics"], ["Security", "Long Blade", "Alchemy", "Block", "Athletics"]),
    "barbarian": ("combat", ["Axe", "Medium Armor", "Blunt Weapon", "Athletics", "Block"], ["Acrobatics", "Light Armor", "Armorer", "Marksman", "Unarmored"]),
    "bard": ("stealth", ["Speechcraft", "Athletics", "Acrobatics", "Long Blade", "Alchemy"], ["Mercantile", "Illusion", "Medium Armor", "Enchant", "Security"]),
    "battlemage": ("magic", ["Alteration", "Destruction", "Conjuration", "Axe", "Heavy Armor"], ["Mysticism", "Long Blade", "Marksman", "Enchant", "Alchemy"]),
    "crusader": ("combat", ["Blunt Weapon", "Long Blade", "Destruction", "Heavy Armor", "Block"], ["Restoration", "Armorer", "Hand-to-hand", "Medium Armor", "Alchemy"]),
    "healer": ("magic", ["Restoration", "Mysticism", "Alteration", "Hand-to-hand", "Speechcraft"], ["Illusion", "Alchemy", "Unarmored", "Light Armor", "Blunt Weapon"]),
    "knight": ("combat", ["Long Blade", "Axe", "Speechcraft", "Heavy Armor", "Block"], ["Restoration", "Mercantile", "Medium Armor", "Enchant", "Armorer"]),
    "mage": ("magic", ["Mysticism", "Destruction", "Alteration", "Illusion", "Restoration"], ["Enchant", "Alchemy", "Unarmored", "Short Blade", "Conjuration"]),
    "monk": ("stealth", ["Hand-to-hand", "Unarmored", "Athletics", "Acrobatics", "Sneak"], ["Block", "Marksman", "Light Armor", "Restoration", "Blunt Weapon"]),
    "nightblade": ("magic", ["Mysticism", "Illusion", "Alteration", "Sneak", "Short Blade"], ["Light Armor", "Unarmored", "Destruction", "Marksman", "Security"]),
    "pilgrim": ("stealth", ["Speechcraft", "Mercantile", "Marksman", "Restoration", "Medium Armor"], ["Illusion", "Hand-to-hand", "Short Blade", "Block", "Alchemy"]),
    "rogue": ("combat", ["Short Blade", "Mercantile", "Axe", "Light Armor", "Hand-to-hand"], ["Block", "Medium Armor", "Speechcraft", "Athletics", "Long Blade"]),
    "scout": ("combat", ["Athletics", "Sneak", "Medium Armor", "Long Blade", "Block"], ["Marksman", "Alchemy", "Alteration", "Light Armor", "Unarmored"]),
    "sorcerer": ("magic", ["Enchant", "Conjuration", "Mysticism", "Destruction", "Alteration"], ["Illusion", "Medium Armor", "Heavy Armor", "Marksman", "Short Blade"]),
    "spellsword": ("magic", ["Block", "Restoration", "Long Blade", "Destruction", "Alteration"], ["Blunt Weapon", "Enchant", "Alchemy", "Medium Armor", "Axe"]),
    "thief": ("stealth", ["Security", "Sneak", "Acrobatics", "Light Armor", "Short Blade"], ["Marksman", "Speechcraft", "Hand-to-hand", "Mercantile", "Athletics"]),
    "warrior": ("combat", ["Long Blade", "Medium Armor", "Heavy Armor", "Athletics", "Block"], ["Armorer", "Spear", "Marksman", "Axe", "Blunt Weapon"]),
    "witchhunter": ("magic", ["Conjuration", "Enchant", "Alchemy", "Light Armor", "Marksman"], ["Unarmored", "Block", "Blunt Weapon", "Sneak", "Mysticism"]),
}

# Birthsigns identified from their granted spell / ability / power IDs in environment.json when character_sheet.json is absent.
_MW_BIRTHSIGN_BY_SPELL: dict[str, tuple[str, str, str]] = {
    "elfborn ability": ("The Apprentice", "textures/birthsigns/tx_birth_apprent.dds", "Constellation of The Apprentice with a Prime Aspect of Masser."),
    "wombburned": ("The Atronach", "textures/birthsigns/tx_birth_atronach.dds", "Constellation of The Atronach with a Prime Aspect of Masser."),
    "fay ability": ("The Mage", "textures/birthsigns/tx_birth_mage.dds", "Constellation of The Mage with a Prime Aspect of Masser."),
    "warwyrd ability": ("The Warrior", "textures/birthsigns/tx_birth_warrior.dds", "Constellation of The Warrior with a Prime Aspect of Masser."),
    "akaviri danger-sense": ("The Thief", "textures/birthsigns/tx_birth_thief.dds", "Constellation of The Thief with a Prime Aspect of Masser."),
    "charioteer ability": ("The Steed", "textures/birthsigns/tx_birth_steed.dds", "Constellation of The Steed with a Prime Aspect of Masser."),
    "lady's favor": ("The Lady", "textures/birthsigns/tx_birth_lady.dds", "Constellation of The Lady with a Prime Aspect of Masser."),
    "lady's grace": ("The Lady", "textures/birthsigns/tx_birth_lady.dds", "Constellation of The Lady with a Prime Aspect of Masser."),
    "blood of the north": ("The Lord", "textures/birthsigns/tx_birth_lord.dds", "Constellation of The Lord with a Prime Aspect of Masser."),
    "trollkin ability": ("The Lord", "textures/birthsigns/tx_birth_lord.dds", "Constellation of The Lord with a Prime Aspect of Masser."),
    "mooncalf ability": ("The Lover", "textures/birthsigns/tx_birth_lover.dds", "Constellation of The Lover with a Prime Aspect of Masser."),
    "lover's kiss": ("The Lover", "textures/birthsigns/tx_birth_lover.dds", "Constellation of The Lover with a Prime Aspect of Masser."),
    "mara's gift": ("The Ritual", "textures/birthsigns/tx_birth_ritual.dds", "Constellation of The Ritual with a Prime Aspect of Masser."),
    "blessed word": ("The Ritual", "textures/birthsigns/tx_birth_ritual.dds", "Constellation of The Ritual with a Prime Aspect of Masser."),
    "blessed touch": ("The Ritual", "textures/birthsigns/tx_birth_ritual.dds", "Constellation of The Ritual with a Prime Aspect of Masser."),
    "moonshadow": ("The Shadow", "textures/birthsigns/tx_birth_shadow.dds", "Constellation of The Shadow with a Prime Aspect of Masser."),
    "star-curse": ("The Serpent", "textures/birthsigns/tx_birth_serpent.dds", "Constellation of The Serpent with a Prime Aspect of Masser."),
    "beggar's nose spell": ("The Tower", "textures/birthsigns/tx_birth_tower.dds", "Constellation of The Tower with a Prime Aspect of Masser."),
    "tower key": ("The Tower", "textures/birthsigns/tx_birth_tower.dds", "Constellation of The Tower with a Prime Aspect of Masser."),
}

# Canonical icons & effect summaries for common racial/birthsign abilities and powers when environment.json omits effect details.
_MW_KNOWN_MAGIC: dict[str, tuple[str, str, list[tuple[str, str, int, str]]]] = {
    "ancestor guardian": ("Race", "icons/s/tx_s_sanctuary.dds", [("Sanctuary", "icons/s/tx_s_sanctuary.dds", 50, "Sanctuary 50 pts for 60 s on Self")]),
    "resist fire_75": ("Race", "icons/s/tx_s_rst_fire.dds", [("Resist Fire", "icons/s/tx_s_rst_fire.dds", 75, "Resist Fire 75 pts")]),
    "resist magicka_50": ("Race", "icons/s/tx_s_rst_magic.dds", [("Resist Magicka", "icons/s/tx_s_rst_magic.dds", 50, "Resist Magicka 50 pts")]),
    "resist magicka_25": ("Race", "icons/s/tx_s_rst_magic.dds", [("Resist Magicka", "icons/s/tx_s_rst_magic.dds", 25, "Resist Magicka 25 pts")]),
    "resist frost_75": ("Race", "icons/s/tx_s_rst_frost.dds", [("Resist Frost", "icons/s/tx_s_rst_frost.dds", 75, "Resist Frost 75 pts")]),
    "immune to frost": ("Race", "icons/s/tx_s_rst_frost.dds", [("Resist Frost", "icons/s/tx_s_rst_frost.dds", 100, "Resist Frost 100 pts")]),
    "resist shock_50": ("Race", "icons/s/tx_s_rst_lightning.dds", [("Resist Shock", "icons/s/tx_s_rst_lightning.dds", 50, "Resist Shock 50 pts")]),
    "resist disease_75": ("Race", "icons/s/tx_s_rst_cdisease.dds", [("Resist Common Disease", "icons/s/tx_s_rst_cdisease.dds", 75, "Resist Common Disease 75 pts")]),
    "immune to poison": ("Race", "icons/s/tx_s_rst_poison.dds", [("Resist Poison", "icons/s/tx_s_rst_poison.dds", 100, "Resist Poison 100 pts")]),
    "elfborn ability": ("Birthsign", "icons/s/tx_s_ftfy_mgcmtplr.dds", [
        ("Fortify Maximum Magicka", "icons/s/tx_s_ftfy_mgcmtplr.dds", 15, "Fortify Maximum Magicka 15 pts"),
        ("Weakness to Magicka", "icons/s/tx_s_wknstomagic.dds", 50, "Weakness to Magicka 50 pts"),
    ]),
    "wombburned": ("Birthsign", "icons/s/tx_s_spl_absorp.dds", [
        ("Spell Absorption", "icons/s/tx_s_spl_absorp.dds", 50, "Spell Absorption 50 pts"),
        ("Fortify Maximum Magicka", "icons/s/tx_s_ftfy_mgcmtplr.dds", 20, "Fortify Maximum Magicka 20 pts"),
        ("Stunted Magicka", "icons/s/tx_s_stunted_magicka.dds", 0, "Stunted Magicka"),
    ]),
    "fay ability": ("Birthsign", "icons/s/tx_s_ftfy_mgcmtplr.dds", [("Fortify Maximum Magicka", "icons/s/tx_s_ftfy_mgcmtplr.dds", 5, "Fortify Maximum Magicka 5 pts")]),
    "warwyrd ability": ("Birthsign", "icons/s/tx_s_ftfy_attack.dds", [("Fortify Attack", "icons/s/tx_s_ftfy_attack.dds", 10, "Fortify Attack 10 pts")]),
    "akaviri danger-sense": ("Birthsign", "icons/s/tx_s_sanctuary.dds", [("Sanctuary", "icons/s/tx_s_sanctuary.dds", 10, "Sanctuary 10 pts")]),
    "charioteer ability": ("Birthsign", "icons/s/tx_s_ftfy_attrib.dds", [("Fortify Speed", "icons/s/tx_s_ftfy_attrib.dds", 25, "Fortify Speed 25 pts")]),
    "lady's favor": ("Birthsign", "icons/s/tx_s_ftfy_attrib.dds", [("Fortify Personality", "icons/s/tx_s_ftfy_attrib.dds", 25, "Fortify Personality 25 pts")]),
    "lady's grace": ("Birthsign", "icons/s/tx_s_ftfy_attrib.dds", [("Fortify Endurance", "icons/s/tx_s_ftfy_attrib.dds", 25, "Fortify Endurance 25 pts")]),
    "trollkin ability": ("Birthsign", "icons/s/tx_s_wkns_fire.dds", [("Weakness to Fire", "icons/s/tx_s_wkns_fire.dds", 100, "Weakness to Fire 100 pts")]),
    "mooncalf ability": ("Birthsign", "icons/s/tx_s_ftfy_attrib.dds", [("Fortify Agility", "icons/s/tx_s_ftfy_attrib.dds", 25, "Fortify Agility 25 pts")]),
}


def _skill_key(name: object) -> str:
    return re.sub(r"[^a-z]", "", str(name or "").lower())


def _hydrate_magic_from_env(sheet: dict[str, Any], player: Mapping[str, Any]) -> None:
    """Fill birthsign, powers, abilities, spells, and constant active effects from environment.json when character_sheet.json is absent."""
    raw_powers = player.get("powers") if isinstance(player.get("powers"), list) else []
    raw_abilities = player.get("passive_abilities") if isinstance(player.get("passive_abilities"), list) else []
    raw_spells = player.get("known_spells") if isinstance(player.get("known_spells"), list) else []

    if not sheet.get("birthsign"):
        for item in [*raw_abilities, *raw_powers, *raw_spells]:
            if isinstance(item, Mapping):
                sid = str(item.get("id") or item.get("name") or "").strip().lower()
                hit = _MW_BIRTHSIGN_BY_SPELL.get(sid)
                if hit:
                    sheet["birthsign"] = {"name": hit[0], "texture": hit[1], "description": hit[2]}
                    break

    def build_entries(items: list[Any], kind: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, Mapping):
                continue
            sid = str(item.get("id") or "").strip()
            name = str(item.get("name") or sid or kind).strip()
            desc = str(item.get("description") or "").strip()
            known = _MW_KNOWN_MAGIC.get(sid.lower())
            source = known[0] if known else ("Birthsign" if sid.lower() in _MW_BIRTHSIGN_BY_SPELL else ("Learned" if kind == "Spell" else "Ability"))
            icon = known[1] if known else "icons/k/magic_mysticism.dds"
            if known:
                effects = [{"name": en, "icon": eic, "text": etxt} for en, eic, _mag, etxt in known[2]]
            elif desc:
                effects = [{"name": part.strip(), "icon": icon, "text": part.strip()} for part in desc.split(",") if part.strip()]
            else:
                effects = []
            entry: dict[str, Any] = {
                "id": sid or name.lower(),
                "name": name,
                "kind": kind,
                "cost": int(item.get("cost") or 0) if item.get("cost") is not None else 0,
                "icon": icon,
                "source": source,
                "effects": effects,
            }
            out.append(entry)
        return out

    if not sheet.get("powers") and raw_powers:
        sheet["powers"] = build_entries(raw_powers, "Power")
    if not sheet.get("abilities") and raw_abilities:
        sheet["abilities"] = build_entries(raw_abilities, "Ability")
    if not sheet.get("spells") and raw_spells:
        sheet["spells"] = build_entries(raw_spells, "Spell")
    if not sheet.get("active_effects") and raw_abilities:
        active: list[dict[str, Any]] = []
        for item in raw_abilities:
            if not isinstance(item, Mapping):
                continue
            sid = str(item.get("id") or "").strip()
            sname = str(item.get("name") or sid or "Ability").strip()
            known = _MW_KNOWN_MAGIC.get(sid.lower())
            if known:
                for en, eic, mag, _etxt in known[2]:
                    active.append({"name": en, "icon": eic, "magnitude": mag, "source": sname, "source_kind": known[0]})
            else:
                desc = str(item.get("description") or "").strip()
                for part in ([p.strip() for p in desc.split(",") if p.strip()] or [sname]):
                    m = re.search(r"(\d+)\s*pts", part, re.I)
                    ename = re.sub(r"\s+\d+\s*pts.*$", "", part, flags=re.I).strip() or sname
                    active.append({
                        "name": ename,
                        "icon": "icons/k/magic_mysticism.dds",
                        "magnitude": int(m.group(1)) if m else 0,
                        "source": sname,
                        "source_kind": "Birthsign" if sid.lower() in _MW_BIRTHSIGN_BY_SPELL else "Ability",
                    })
        if active:
            sheet["active_effects"] = active


_WORLD_NAME_RE = re.compile(r"^world_(.+?)_(?=\d{4}[_-]\d{2}[_-]\d{2}|\d{9,11}(?:_|$))")
_DATE_RE = re.compile(r"(\d{4})[_-](\d{2})[_-](\d{2})[_-](\d{2})[_-](\d{2})[_-](\d{2})")
_EPOCH_RE = re.compile(r"(?<!\d)(1[6-9]\d{8})(?!\d)")


def _id_time(text: str) -> str:
    """ISO local time encoded in a world id part (MWSE date stamp or OpenMW os.time()), or ""."""
    date = _DATE_RE.search(text)
    if date:
        try:
            return datetime(*(int(x) for x in date.groups())).isoformat()
        except ValueError:
            return ""
    epoch = _EPOCH_RE.search(text)
    if epoch:
        try:
            return datetime.fromtimestamp(int(epoch.group(1))).isoformat()
        except (OverflowError, OSError, ValueError):
            return ""
    return ""


def describe_world(world_id: str) -> dict[str, Any]:
    """Plain-language facts about a world folder name, for both engines' id schemes."""
    wid = str(world_id or "")
    base, _, session = wid.partition("_session_")
    name = _WORLD_NAME_RE.match(base + "_")
    return {
        "character": name.group(1).replace("_", " ") if name else "",
        "parent_save": base if session else "",
        "created": _id_time(session) if session else _id_time(base),
        "is_session": bool(session),
    }


def _voice_profile_for(race: str, gender: str, npc_id: str = "") -> str:
    low_id = str(npc_id or "").strip().lower()
    if "dagoth_ur" in low_id or low_id == "dagoth ur":
        return "mw_dagoth_ur"
    if "yagrum" in low_id:
        return "mw_yagrum"
    if "azura" in low_id:
        return "mw_azura"
    r = str(race or "").strip().lower()
    g = "f" if str(gender or "").strip().lower().startswith("f") else "m"
    race_map = {
        "argonian": "a",
        "breton": "b",
        "dark elf": "d",
        "dunmer": "d",
        "high elf": "h",
        "altmer": "h",
        "imperial": "i",
        "khajiit": "k",
        "nord": "n",
        "orc": "o",
        "redguard": "r",
        "wood elf": "w",
        "bosmer": "w",
    }
    code = race_map.get(r, "d")
    return f"mw_{code}_{g}"


class ControlPanelBackend:
    """Data & state operations backing the 127.0.0.1 Web Control Panel."""

    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root or Path.cwd()).resolve()
        self._lock = threading.RLock()
        self._active_world_override: str | None = None

    @property
    def worlds_dir(self) -> Path:
        return self.root / "Data Files" / "scripts" / "sentient_morrowind" / "worlds"

    @property
    def live_map(self):
        from . import live_map

        return live_map.service(self.root, self.worlds_dir.with_name("map_cache"))

    def _live_pose(self) -> dict[str, Any]:
        from . import live_map

        return live_map.read_pose(self.worlds_dir / ".live_pose.json")

    def get_map(self) -> dict[str, Any]:
        from . import live_map

        atlas = self.live_map
        feed = self._live_pose()
        pose = feed.get("pose") or {}
        at = feed.get("at")
        result = {
            "status": atlas.status(),
            "pose": pose or None,
            "actors": feed.get("actors") or [],
            "age": round(time.time() - float(at), 1) if at else None,
        }
        if atlas.ready():
            who = feed.get("who") or live_map.character_key(self.active_world_id())
            seen = self.worlds_dir / ".map_seen.json"
            atlas.load_seen(seen)
            if pose:
                atlas.note_pose(pose, who, seen)
            result["place"] = atlas.place_name(pose) if pose else None
            result["world"] = atlas.world_view(pose, who)
        return result

    def get_map_local(self) -> dict[str, Any]:
        atlas = self.live_map
        if not atlas.ready():
            return {"status": atlas.status()}
        pose = self._live_pose().get("pose") or {}
        return atlas.local_view(pose) or {"mode": "none"}

    @property
    def config_dir(self) -> Path:
        return self.root / "Data Files" / "scripts" / "sentient_morrowind" / "config"

    @property
    def env_path(self) -> Path:
        return self.root / ".env"

    @staticmethod
    def _world_last_activity(wdir: Path) -> float:
        latest = wdir.stat().st_mtime
        for fname in ("environment.json", "morrowind_ai.db", "sentient_core.db"):
            fp = wdir / fname
            if fp.exists():
                try:
                    latest = max(latest, fp.stat().st_mtime)
                except OSError:
                    pass
        return latest

    def _list_world_dirs(self) -> list[Path]:
        if not self.worlds_dir.exists():
            return []
        dirs = [
            p for p in self.worlds_dir.iterdir()
            if p.is_dir() and not p.name.startswith(".")
        ]
        dirs.sort(key=self._world_last_activity, reverse=True)
        return dirs

    def active_world_id(self) -> str:
        with self._lock:
            if self._active_world_override:
                return self._active_world_override
        marker_path = self.worlds_dir / ".active_world.json"
        if marker_path.exists():
            try:
                marker = json.loads(marker_path.read_text(encoding="utf-8"))
                wid = str(marker.get("world_id") or "").strip()
                if wid and (self.worlds_dir / wid).is_dir():
                    return wid
            except Exception:
                pass
        dirs = self._list_world_dirs()
        for d in dirs:
            if d.name != "default" and not (d / ".frozen").exists():
                return d.name
        for d in dirs:
            if d.name != "default":
                return d.name
        return dirs[0].name if dirs else "default"

    def _probe_url(self, url: str, timeout: float = 0.6) -> bool:
        if not url:
            return False
        try:
            with urlopen_local(url, timeout=timeout) as resp:
                return 200 <= getattr(resp, "status", 200) < 500
        except Exception:
            return False

    def _model_service_state(self, url: str) -> str:
        try:
            with urlopen_local(f"{url}/models", timeout=1.5):
                return "ready"
        except HTTPError as exc:
            return "starting" if exc.code == 503 else "unreachable"
        except (OSError, ValueError):
            return "unreachable"

    def _voice_service_state(self, url: str) -> str:
        try:
            with urlopen_local(f"{url}/status", timeout=1.5) as response:
                payload = json.loads(response.read(4096))
            status = payload.get("status") if isinstance(payload, dict) else None
            if status in ("loading", "warming"):
                return "starting"
            if status == "ok":
                return "ready"
            if status == "error":
                return "error"
        except HTTPError as exc:
            if exc.code == 503:
                return "starting"
            if exc.code != 404:
                return "unreachable"
        except (OSError, ValueError):
            return "unreachable"
        return "ready" if self._probe_url(f"{url}/speakers_list", timeout=1.5) else "unreachable"

    def get_settings(self) -> dict[str, Any]:
        env_file = self.env_path if self.env_path.exists() else (self.root / "env_template.txt")
        values: dict[str, str] = {}
        for key in EDITABLE_SETTING_KEYS:
            val = read_setting(key, environ={}, env_path=env_file)
            if val is not None:
                values[key] = val
        for hk, default_val in DEFAULT_HOTKEYS.items():
            values.setdefault(hk, default_val)
        values.setdefault("API_PROVIDER", "local")
        values.setdefault("OPENROUTER_MODEL", "nvidia/nemotron-3.5-super-vl:free")
        values.setdefault("LOCAL_LLM_URL", "http://127.0.0.1:1234/v1")
        values.setdefault("LOCAL_LLM_MODEL", "google/gemma-4-e2b")
        values.setdefault("MIC_ENABLED", "true")
        values.setdefault("VOICE_OUTPUT_ENABLED", "false")
        values.setdefault("AMBIENT_BARKS_ENABLED", "true")
        values.setdefault("WHISPER_SERVER_URL", "http://127.0.0.1:8080")
        values.setdefault("WHISPER_LANGUAGE", "en")
        values.setdefault("XTTS_SERVICE_URL", "http://127.0.0.1:8021")
        values.setdefault("XTTS_LANGUAGE", "en")
        values.setdefault("SENTIENT_DEBUG", "1" if debug_enabled(env_path=env_file) else "0")
        for gp_key in gameplay.GAMEPLAY_SETTINGS:
            values[gp_key] = gameplay.get(gp_key, env_path=env_file)
        return {"settings": values, "meta": SETTING_META}

    def sync_engine_config(self) -> None:
        """Write config/hotkeys.json and config/gameplay.json from the current .env for both engine scripts."""
        env_file = self.env_path if self.env_path.exists() else (self.root / "env_template.txt")
        settings = self.get_settings()["settings"]
        self.config_dir.mkdir(parents=True, exist_ok=True)
        hotkeys_payload = {
            hk: normalize_hotkey(hk, settings.get(hk, default_val)) for hk, default_val in DEFAULT_HOTKEYS.items()
        }
        (self.config_dir / "hotkeys.json").write_text(json.dumps(hotkeys_payload, indent=2), encoding="utf-8")
        gameplay.write_engine_config(self.config_dir, env_path=env_file)

    def update_settings(self, updates: Mapping[str, Any]) -> dict[str, Any]:
        with self._lock:
            clean_updates: dict[str, str] = {}
            for key in EDITABLE_SETTING_KEYS:
                if key in updates and updates[key] is not None:
                    val = str(updates[key]).strip().replace("\r", "").replace("\n", "")
                    if key.startswith("HOTKEY_") or key == "MICROPHONE_HOTKEY":
                        val = normalize_hotkey(key, val)
                    clean_updates[key] = val

            if not self.env_path.exists():
                template = self.root / "env_template.txt"
                if template.exists():
                    shutil.copyfile(template, self.env_path)
                else:
                    self.env_path.write_text("", encoding="utf-8")

            lines = self.env_path.read_text(encoding="utf-8", errors="ignore").splitlines()
            seen: set[str] = set()
            out_lines: list[str] = []
            for line in lines:
                stripped = line.strip()
                if stripped.startswith("#"):
                    # Uncomment if the commented line defines a key being updated
                    uncommented = stripped.lstrip("#").strip()
                    name, sep, _ = uncommented.partition("=")
                    k = name.strip()
                    if sep and k in clean_updates and k not in seen:
                        out_lines.append(f"{k}={clean_updates[k]}")
                        seen.add(k)
                        continue
                name, sep, _ = line.partition("=")
                k = name.strip()
                if sep and k in clean_updates:
                    out_lines.append(f"{k}={clean_updates[k]}")
                    seen.add(k)
                else:
                    out_lines.append(line)

            for k, v in clean_updates.items():
                if k not in seen:
                    out_lines.append(f"{k}={v}")

            self.env_path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")

            # Also persist hotkeys.json and gameplay.json for the engine adapters
            self.sync_engine_config()
            debug_enabled(env_path=self.env_path, refresh=True)
            return {"status": "ok", "settings": self.get_settings()["settings"]}

    def get_status(self, *, probe_services: bool = False) -> dict[str, Any]:
        settings = self.get_settings()["settings"]
        active_world = self.active_world_id()
        ready_file = self.root / "daemon_ready.json"
        sup_file = self.root / "supervisor_status.json"
        ready_data = {}
        sup_data = {}
        if ready_file.exists():
            try:
                ready_data = json.loads(ready_file.read_text(encoding="utf-8"))
            except Exception:
                pass
        if sup_file.exists():
            try:
                sup_data = json.loads(sup_file.read_text(encoding="utf-8"))
            except Exception:
                pass

        nearby_actors: list[dict[str, Any]] = []
        active_cell = "Unknown"
        weather = None
        game_time = None
        player_summary: dict[str, Any] = {}
        env_json = self.worlds_dir / active_world / "environment.json"
        if env_json.exists():
            try:
                env_data = json.loads(env_json.read_text(encoding="utf-8", errors="ignore"))
                p_obj = env_data.get("player") if isinstance(env_data.get("player"), Mapping) else {}
                active_cell = str(
                    env_data.get("active_cell")
                    or p_obj.get("cell")
                    or "Unknown"
                )
                weather = env_data.get("weather") or p_obj.get("weather")
                game_time = env_data.get("game_time") or p_obj.get("game_time")
                region = env_data.get("region") or p_obj.get("region")
                if p_obj:
                    player_summary = {
                        "name": p_obj.get("name"),
                        "race": p_obj.get("race"),
                        "gender": p_obj.get("gender"),
                        "class": p_obj.get("class"),
                        "level": p_obj.get("level"),
                        "gold": _player_gold(p_obj),
                        "bounty": p_obj.get("bounty"),
                        "reputation": p_obj.get("reputation"),
                        "region": region,
                        "is_sneaking": p_obj.get("is_sneaking"),
                        "health": p_obj.get("health"),
                        "magicka": p_obj.get("magicka"),
                        "fatigue": p_obj.get("fatigue"),
                        "factions": p_obj.get("factions"),
                        "skill_count": len(p_obj.get("skills") or {}) if isinstance(p_obj.get("skills"), Mapping) else 0,
                        "attribute_count": len(p_obj.get("attributes") or {}) if isinstance(p_obj.get("attributes"), Mapping) else 0,
                    }
                unique_names = self.actor_names(active_world)
                for ent in env_data.get("nearby_entities") or []:
                    if isinstance(ent, Mapping) and str(ent.get("type", "")).upper() in ("NPC", "CREATURE"):
                        rid = str(ent.get("id", "") or "").lower()
                        inst = str(ent.get("instance_id", "") or "").lower()
                        unique = unique_names.get(f"{rid}#{inst}") if inst else None
                        nearby_actors.append({
                            "id": ent.get("id", ""),
                            "name": unique or ent.get("name", "Unknown"),
                            "vanilla_name": ent.get("name", "Unknown"),
                            "type": ent.get("type", "NPC"),
                            "distance": ent.get("distance"),
                        })
            except Exception:
                pass

        llm_url = settings.get("LOCAL_LLM_URL", "http://127.0.0.1:1234/v1").rstrip("/")
        whisper_url = settings.get("WHISPER_SERVER_URL", "http://127.0.0.1:8080").rstrip("/")
        xtts_url = settings.get("XTTS_SERVICE_URL", "http://127.0.0.1:8021").rstrip("/")

        llm_state = self._model_service_state(llm_url) if probe_services else None
        voice_enabled = settings.get("VOICE_OUTPUT_ENABLED", "false").lower() == "true"
        voice_state = self._voice_service_state(xtts_url) if probe_services and voice_enabled else None
        mic_ready = (
            self._probe_url(whisper_url) if probe_services else (settings.get("MIC_ENABLED", "true").lower() == "true")
        )

        return {
            "connected": True,
            "daemon_ready": bool(ready_data),
            "daemon": ready_data,
            "supervisor": sup_data,
            "provider": settings.get("API_PROVIDER", "local"),
            "model": (
                settings.get("LOCAL_LLM_MODEL", "google/gemma-4-e2b")
                if settings.get("API_PROVIDER", "local") == "local"
                else settings.get("OPENROUTER_MODEL", "nvidia/nemotron-3.5-super-vl:free")
                if settings.get("API_PROVIDER") == "openrouter"
                else settings.get("PRIMARY_MODEL", "gemini-2.5-flash")
            ),
            "llm_ready": llm_state == "ready" if probe_services else True,
            "llm_service_state": llm_state,
            "mic_enabled": settings.get("MIC_ENABLED", "true").lower() == "true",
            "mic_ready": mic_ready,
            "voice_enabled": voice_enabled,
            "voice_ready": voice_state == "ready" if probe_services else voice_enabled,
            "voice_service_state": voice_state,
            "active_world_id": active_world,
            "snapshot_at": self._snapshot_at(env_json) if player_summary else None,
            "active_cell": active_cell,
            "weather": weather,
            "game_time": game_time,
            "player": player_summary,
            "nearby_actors": nearby_actors[:15],
            "canon_npc_count": len(prompt_generator.CANONICAL_NPC_LORE),
        }

    def get_timelines(self) -> dict[str, Any]:
        active_world = self.active_world_id()
        worlds_out: list[dict[str, Any]] = []

        for wdir in self._list_world_dirs():
            wid = wdir.name
            core_db = wdir / "sentient_core.db"
            legacy_db = wdir / "morrowind_ai.db"
            branches: list[dict[str, Any]] = []
            checkpoints: list[dict[str, Any]] = []
            event_count = 0
            active_timeline_id = wid

            if core_db.exists():
                try:
                    conn = sqlite3.connect(core_db, timeout=5.0)
                    conn.row_factory = sqlite3.Row
                    try:
                        t_rows = conn.execute(
                            "SELECT timeline_id, parent_timeline_id, fork_sequence, created_at FROM timelines ORDER BY created_at"
                        ).fetchall()
                        for r in t_rows:
                            branches.append({
                                "timeline_id": r["timeline_id"],
                                "parent_timeline_id": r["parent_timeline_id"],
                                "fork_sequence": r["fork_sequence"],
                                "created_at": r["created_at"],
                            })
                        if branches:
                            active_timeline_id = branches[-1]["timeline_id"]
                        c_rows = conn.execute(
                            "SELECT checkpoint_id, timeline_id, name, sequence, kind, created_at FROM checkpoints ORDER BY created_at DESC"
                        ).fetchall()
                        for r in c_rows:
                            checkpoints.append({
                                "checkpoint_id": r["checkpoint_id"],
                                "timeline_id": r["timeline_id"],
                                "name": r["name"],
                                "sequence": r["sequence"],
                                "kind": r["kind"],
                                "created_at": r["created_at"],
                            })
                        ev_row = conn.execute("SELECT COUNT(*) AS cnt FROM events").fetchone()
                        event_count = int(ev_row["cnt"] or 0) if ev_row else 0
                    finally:
                        conn.close()
                except Exception:
                    pass

            npc_count = 0
            if legacy_db.exists():
                try:
                    conn = sqlite3.connect(legacy_db, timeout=5.0)
                    try:
                        tables = {
                            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                        }
                        if "character_memory" in tables:
                            row = conn.execute("SELECT COUNT(DISTINCT npc_id) FROM character_memory").fetchone()
                            npc_count = int(row[0] or 0) if row else 0
                        if npc_count == 0 and "npc_memories" in tables:
                            row = conn.execute("SELECT COUNT(*) FROM npc_memories").fetchone()
                            npc_count = int(row[0] or 0) if row else 0
                    finally:
                        conn.close()
                except Exception:
                    pass
            elif (wdir / "NPCs").is_dir():
                npc_count = len(list((wdir / "NPCs").iterdir()))

            facts = describe_world(wid)
            worlds_out.append({
                "world_id": wid,
                "is_save": (wdir / ".frozen").exists(),
                "is_session": facts["is_session"],
                "parent_save": facts["parent_save"],
                "character": facts["character"],
                "created": facts["created"],
                "is_active": wid == active_world,
                "active_timeline_id": active_timeline_id,
                "updated_at": datetime.fromtimestamp(wdir.stat().st_mtime, tz=timezone.utc).isoformat(),
                "event_count": event_count,
                "npc_memory_count": npc_count,
                "branches": branches,
                "checkpoints": checkpoints,
            })

        return {
            "active_world_id": active_world,
            "worlds": worlds_out,
        }

    def restore_timeline_branch(
        self,
        world_id: str,
        checkpoint_name: str = "",
        timeline_id: str = "",
        branch_id: str = "",
    ) -> dict[str, Any]:
        wid = _safe_id(world_id)
        wdir = self.worlds_dir / wid
        if not wdir.exists():
            raise LookupError(f"World '{wid}' does not exist")

        core_db = wdir / "sentient_core.db"
        restored_timeline = timeline_id or wid
        restored_seq = 0

        if core_db.exists():
            store = MemoryStore(str(core_db), timeline_id=timeline_id or wid)
            try:
                if checkpoint_name:
                    new_branch = _safe_id(branch_id or f"{wid}.restored.{int(datetime.now().timestamp())}")
                    cp = store.restore_branch(
                        name=checkpoint_name,
                        branch_id=new_branch,
                        timeline_id=timeline_id or None,
                    )
                    restored_timeline = store.active_timeline_id
                    restored_seq = cp.sequence
                elif timeline_id:
                    store.load(timeline_id=timeline_id)
                    restored_timeline = store.active_timeline_id
                    restored_seq = store.active_sequence
            finally:
                store.close()

        with self._lock:
            self._active_world_override = wid

        return {
            "status": "restored",
            "active_world_id": wid,
            "active_timeline_id": restored_timeline,
            "sequence": restored_seq,
        }

    def delete_timeline_branch(self, world_id: str, timeline_id: str = "") -> dict[str, Any]:
        wid = _safe_id(world_id)
        if wid == "default" and not timeline_id:
            raise ValueError("Cannot delete the default root world directory")
        wdir = self.worlds_dir / wid
        if not wdir.exists():
            raise LookupError(f"World '{wid}' not found")
        if not timeline_id and wid == self.active_world_id():
            raise ValueError("This is the session your game is using right now. Load a different save first.")

        if timeline_id:
            core_db = wdir / "sentient_core.db"
            if core_db.exists():
                conn = sqlite3.connect(core_db, timeout=5.0)
                try:
                    conn.execute("PRAGMA foreign_keys = OFF")
                    conn.execute("DELETE FROM checkpoints WHERE timeline_id = ?", (timeline_id,))
                    conn.execute("DELETE FROM events WHERE timeline_id = ?", (timeline_id,))
                    conn.execute("DELETE FROM timelines WHERE timeline_id = ?", (timeline_id,))
                    conn.commit()
                finally:
                    conn.close()
            return {"status": "deleted_branch", "world_id": wid, "timeline_id": timeline_id}

        shutil.rmtree(wdir, ignore_errors=True)
        with self._lock:
            if self._active_world_override == wid:
                self._active_world_override = None
        return {"status": "deleted_world", "world_id": wid}

    def get_memories(self, world_id: str = "", query: str = "") -> dict[str, Any]:
        wid = _safe_id(world_id or self.active_world_id())
        wdir = self.worlds_dir / wid
        legacy_db = wdir / "morrowind_ai.db"
        records: dict[str, dict[str, Any]] = {}

        if legacy_db.exists():
            try:
                conn = sqlite3.connect(legacy_db, timeout=5.0)
                conn.row_factory = sqlite3.Row
                try:
                    tables = {
                        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                    }
                    if "character_memory" in tables:
                        for row in conn.execute(
                            "SELECT npc_id, long_term_summary, intermediate_chunks, short_term, permanent_entries FROM character_memory"
                        ).fetchall():
                            nid = str(row["npc_id"])
                            try:
                                st = json.loads(row["short_term"]) if row["short_term"] else []
                            except Exception:
                                st = []
                            try:
                                ic = json.loads(row["intermediate_chunks"]) if row["intermediate_chunks"] else []
                            except Exception:
                                ic = []
                            try:
                                pe = json.loads(row["permanent_entries"]) if row["permanent_entries"] else []
                            except Exception:
                                pe = []
                            records[nid] = {
                                "npc_id": nid,
                                "short_term": st,
                                "intermediate_chunks": ic,
                                "long_term_summary": str(row["long_term_summary"] or ""),
                                "permanent_entries": pe,
                                "personality_summary": "",
                                "long_term_goals": "",
                            }
                    if "character_personality" in tables:
                        for row in conn.execute(
                            "SELECT npc_id, personality_summary, long_term_goals FROM character_personality"
                        ).fetchall():
                            nid = str(row["npc_id"])
                            rec = records.setdefault(nid, {
                                "npc_id": nid,
                                "short_term": [],
                                "intermediate_chunks": [],
                                "long_term_summary": "",
                                "permanent_entries": [],
                            })
                            rec["personality_summary"] = str(row["personality_summary"] or "")
                            rec["long_term_goals"] = str(row["long_term_goals"] or "")
                    if "npc_memories" in tables:
                        for row in conn.execute("SELECT npc_id, data_json FROM npc_memories").fetchall():
                            nid = str(row["npc_id"])
                            if nid in records:
                                continue
                            try:
                                mem = json.loads(row["data_json"])
                            except Exception:
                                mem = {}
                            records[nid] = {
                                "npc_id": nid,
                                "short_term": mem.get("short_term") or [],
                                "intermediate_chunks": mem.get("intermediate_chunks") or [],
                                "long_term_summary": mem.get("long_term_summary") or "",
                                "permanent_entries": mem.get("permanent_entries") or [],
                                "personality_summary": "",
                                "long_term_goals": "",
                            }
                    if "npc_personalities" in tables:
                        for row in conn.execute("SELECT npc_id, summary, goals FROM npc_personalities").fetchall():
                            nid = str(row["npc_id"])
                            rec = records.setdefault(nid, {
                                "npc_id": nid,
                                "short_term": [],
                                "intermediate_chunks": [],
                                "long_term_summary": "",
                                "permanent_entries": [],
                            })
                            if not rec.get("personality_summary"):
                                rec["personality_summary"] = str(row["summary"] or "")
                            if not rec.get("long_term_goals"):
                                rec["long_term_goals"] = str(row["goals"] or "")
                finally:
                    conn.close()
            except Exception:
                pass

        npcs_dir = wdir / "NPCs"
        if npcs_dir.is_dir():
            for mf in npcs_dir.glob("*_memory.json"):
                nid = mf.name[: -len("_memory.json")]
                if nid not in records:
                    try:
                        mem = json.loads(mf.read_text(encoding="utf-8", errors="ignore"))
                    except Exception:
                        mem = {}
                    records[nid] = {
                        "npc_id": nid,
                        "short_term": mem.get("short_term") or [],
                        "intermediate_chunks": mem.get("intermediate_chunks") or [],
                        "long_term_summary": mem.get("long_term_summary") or "",
                        "permanent_entries": mem.get("permanent_entries") or [],
                        "personality_summary": "",
                        "long_term_goals": "",
                    }
            for pf in npcs_dir.glob("*_personality.json"):
                nid = pf.name[: -len("_personality.json")]
                try:
                    pers = json.loads(pf.read_text(encoding="utf-8", errors="ignore"))
                except Exception:
                    pers = {}
                rec = records.setdefault(nid, {
                    "npc_id": nid,
                    "short_term": [],
                    "intermediate_chunks": [],
                    "long_term_summary": "",
                    "permanent_entries": [],
                })
                if not rec.get("personality_summary"):
                    rec["personality_summary"] = str(pers.get("personality_summary") or "")
                if not rec.get("long_term_goals"):
                    rec["long_term_goals"] = str(pers.get("long_term_goals") or "")

        q_low = str(query or "").strip().lower()
        actors_out: list[dict[str, Any]] = []
        unique_names = self.actor_names(wid)

        internal = {"narrator", "listen_session", "eavesdrop_session"}
        for nid, rec in sorted(records.items()):
            # System memory slots (narrator, listen sessions, the player's own log) are not people;
            # they only show when searched for by name.
            low = nid.lower()
            if (low in internal or low.startswith("player_")) and (not q_low or q_low not in low):
                continue
            canon = prompt_generator.get_canonical_npc_lore(nid) or {}
            vanilla_name = self._vanilla_name(nid, canon)
            # Generic NPCs ("Hlaalu Guard") carry a generated unique name; show that, not the record name.
            display_name = unique_names.get(nid.lower()) or vanilla_name
            if q_low and q_low not in nid.lower() and q_low not in display_name.lower() and q_low not in vanilla_name.lower():
                continue
            rec = {**rec, "vanilla_name": vanilla_name, "has_unique_name": display_name != vanilla_name}
            race = "Dunmer"
            gender = "Male"
            details = str(canon.get("home_details") or "")
            for r_candidate in ("Dark Elf", "Wood Elf", "High Elf", "Imperial", "Khajiit", "Argonian", "Nord", "Breton", "Redguard", "Orc"):
                if r_candidate.lower() in details.lower():
                    race = r_candidate
                    break
            if "female" in details.lower():
                gender = "Female"
            actors_out.append({
                **rec,
                "display_name": display_name,
                "voice_profile": _voice_profile_for(race, gender, nid),
                "canon": canon,
            })

        # Also support searching the 3,041-NPC canon index even before first conversation
        if q_low and len(actors_out) < 25:
            seen_ids = {a["npc_id"].lower() for a in actors_out}
            for key, canon in prompt_generator.CANONICAL_NPC_LORE.items():
                nid = str(canon.get("npc_id") or key).lower()
                name = str(canon.get("name") or key)
                if nid in seen_ids:
                    continue
                if q_low in nid or q_low in name.lower() or q_low in str(canon.get("cell", "")).lower():
                    seen_ids.add(nid)
                    details = str(canon.get("home_details") or "")
                    gender = "Female" if "female" in details.lower() else "Male"
                    race = "Dunmer"
                    for r_candidate in ("Dark Elf", "Wood Elf", "High Elf", "Imperial", "Khajiit", "Argonian", "Nord", "Breton", "Redguard", "Orc"):
                        if r_candidate.lower() in details.lower():
                            race = r_candidate
                            break
                    actors_out.append({
                        "npc_id": nid,
                        "display_name": name,
                        "short_term": [],
                        "intermediate_chunks": [],
                        "long_term_summary": "",
                        "permanent_entries": [],
                        "personality_summary": str(canon.get("home_details") or ""),
                        "long_term_goals": f"Maintain station at {canon.get('residence') or canon.get('cell') or 'Vvardenfell'}.",
                        "voice_profile": _voice_profile_for(race, gender, nid),
                        "canon": canon,
                    })
                    if len(actors_out) >= 40:
                        break

        return {
            "world_id": wid,
            "actors": actors_out,
        }

    def update_memory(
        self,
        world_id: str,
        npc_id: str,
        *,
        personality_summary: str | None = None,
        long_term_goals: str | None = None,
        long_term_summary: str | None = None,
        permanent_entries: list[str] | None = None,
    ) -> dict[str, Any]:
        wid = _safe_id(world_id or self.active_world_id())
        nid = _safe_id(npc_id, "npc").lower()
        wdir = self.worlds_dir / wid
        npcs_dir = wdir / "NPCs"
        npcs_dir.mkdir(parents=True, exist_ok=True)
        legacy_db = wdir / "morrowind_ai.db"

        mem_file = npcs_dir / f"{nid}_memory.json"
        pers_file = npcs_dir / f"{nid}_personality.json"

        mem_data = {
            "short_term": [],
            "intermediate_chunks": [],
            "long_term_summary": "",
            "permanent_entries": [],
        }
        if mem_file.exists():
            try:
                mem_data.update(json.loads(mem_file.read_text(encoding="utf-8", errors="ignore")))
            except Exception:
                pass

        pers_data = {"personality_summary": "", "long_term_goals": ""}
        if pers_file.exists():
            try:
                pers_data.update(json.loads(pers_file.read_text(encoding="utf-8", errors="ignore")))
            except Exception:
                pass

        conn = sqlite3.connect(legacy_db, timeout=10.0)
        try:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS character_memory (
                    world_id TEXT, npc_id TEXT,
                    long_term_summary TEXT, intermediate_chunks TEXT,
                    short_term TEXT, permanent_entries TEXT,
                    PRIMARY KEY (world_id, npc_id))"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS character_personality (
                    world_id TEXT, npc_id TEXT,
                    personality_summary TEXT, long_term_goals TEXT,
                    initialized INTEGER DEFAULT 1,
                    PRIMARY KEY (world_id, npc_id))"""
            )
            conn.execute("CREATE TABLE IF NOT EXISTS npc_memories (npc_id TEXT PRIMARY KEY, data_json TEXT)")
            conn.execute("CREATE TABLE IF NOT EXISTS npc_personalities (npc_id TEXT PRIMARY KEY, summary TEXT, goals TEXT)")

            c_row = conn.execute(
                "SELECT long_term_summary, intermediate_chunks, short_term, permanent_entries FROM character_memory WHERE npc_id = ? ORDER BY (world_id = ?) DESC LIMIT 1",
                (nid, wid),
            ).fetchone()
            if c_row:
                mem_data["long_term_summary"] = str(c_row[0] or "")
                try:
                    mem_data["intermediate_chunks"] = json.loads(c_row[1]) if c_row[1] else []
                except Exception:
                    pass
                try:
                    mem_data["short_term"] = json.loads(c_row[2]) if c_row[2] else []
                except Exception:
                    pass
                try:
                    mem_data["permanent_entries"] = json.loads(c_row[3]) if c_row[3] else []
                except Exception:
                    pass
            else:
                row = conn.execute("SELECT data_json FROM npc_memories WHERE npc_id = ?", (nid,)).fetchone()
                if row and row[0]:
                    try:
                        mem_data.update(json.loads(row[0]))
                    except Exception:
                        pass

            cp_row = conn.execute(
                "SELECT personality_summary, long_term_goals FROM character_personality WHERE npc_id = ? ORDER BY (world_id = ?) DESC LIMIT 1",
                (nid, wid),
            ).fetchone()
            if cp_row:
                pers_data["personality_summary"] = str(cp_row[0] or pers_data["personality_summary"])
                pers_data["long_term_goals"] = str(cp_row[1] or pers_data["long_term_goals"])
            else:
                p_row = conn.execute("SELECT summary, goals FROM npc_personalities WHERE npc_id = ?", (nid,)).fetchone()
                if p_row:
                    pers_data["personality_summary"] = str(p_row[0] or pers_data["personality_summary"])
                    pers_data["long_term_goals"] = str(p_row[1] or pers_data["long_term_goals"])

            if long_term_summary is not None:
                mem_data["long_term_summary"] = str(long_term_summary).strip()
            if permanent_entries is not None:
                mem_data["permanent_entries"] = [str(x).strip() for x in permanent_entries if str(x).strip()]
            if personality_summary is not None:
                pers_data["personality_summary"] = str(personality_summary).strip()
            if long_term_goals is not None:
                pers_data["long_term_goals"] = str(long_term_goals).strip()

            conn.execute(
                """INSERT OR REPLACE INTO character_memory
                   (world_id, npc_id, long_term_summary, intermediate_chunks, short_term, permanent_entries)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    wid,
                    nid,
                    mem_data["long_term_summary"],
                    json.dumps(mem_data.get("intermediate_chunks") or [], ensure_ascii=False),
                    json.dumps(mem_data.get("short_term") or [], ensure_ascii=False),
                    json.dumps(mem_data.get("permanent_entries") or [], ensure_ascii=False),
                ),
            )
            conn.execute(
                """INSERT OR REPLACE INTO character_personality
                   (world_id, npc_id, personality_summary, long_term_goals, initialized)
                   VALUES (?, ?, ?, ?, 1)""",
                (wid, nid, pers_data["personality_summary"], pers_data["long_term_goals"]),
            )
            conn.execute(
                "INSERT OR REPLACE INTO npc_memories (npc_id, data_json) VALUES (?, ?)",
                (nid, json.dumps(mem_data, ensure_ascii=False)),
            )
            conn.execute(
                "INSERT OR REPLACE INTO npc_personalities (npc_id, summary, goals) VALUES (?, ?, ?)",
                (nid, pers_data["personality_summary"], pers_data["long_term_goals"]),
            )
            conn.commit()
        finally:
            conn.close()

        mem_file.write_text(json.dumps(mem_data, indent=2, ensure_ascii=False), encoding="utf-8")
        pers_file.write_text(json.dumps(pers_data, indent=2, ensure_ascii=False), encoding="utf-8")

        return {
            "status": "updated",
            "world_id": wid,
            "npc_id": nid,
            "personality": pers_data,
            "memory": mem_data,
        }

    def get_world(self, world_id: str = "") -> dict[str, Any]:
        wid = _safe_id(world_id or self.active_world_id())
        wdir = self.worlds_dir / wid

        factions: list[dict[str, Any]] = []
        factions_csv = self.root / "data" / "esm_factions.csv"
        if factions_csv.exists():
            try:
                with open(factions_csv, "r", encoding="utf-8") as f:
                    reader = csv.DictReader(f)
                    for row in reader:
                        factions.append({
                            "faction_id": row.get("faction_id", ""),
                            "display_name": row.get("display_name", ""),
                            "ranks": [r for r in (row.get("ranks") or "").split("|") if r],
                        })
            except Exception:
                pass

        action_history: dict[str, Any] = {"short_term": [], "intermediate_chunks": [], "long_term_summary": ""}
        action_file = wdir / "Global_Action_Tracker_memory.json"
        if action_file.exists():
            try:
                action_history.update(json.loads(action_file.read_text(encoding="utf-8", errors="ignore")))
            except Exception:
                pass

        organic_quests: list[dict[str, Any]] = []
        quests_file = wdir / "organic_quests.json"
        if quests_file.exists():
            try:
                loaded_q = json.loads(quests_file.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(loaded_q, list):
                    organic_quests = loaded_q
            except Exception:
                pass

        dm_state: dict[str, Any] = {
            "archetype": "The Vvardenfell Chronicler",
            "mood": "Grounded",
            "notes": "",
        }
        world_chronicle: list[dict[str, Any]] = []
        player_legend: dict[str, Any] = {}
        legacy_db = wdir / "morrowind_ai.db"
        if legacy_db.exists():
            try:
                conn = sqlite3.connect(legacy_db, timeout=5.0)
                conn.row_factory = sqlite3.Row
                try:
                    tables = {
                        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                    }
                    if "dm_campaign_state" in tables:
                        d_row = conn.execute(
                            "SELECT archetype, mood, notes FROM dm_campaign_state ORDER BY (world_id = ?) DESC LIMIT 1",
                            (wid,),
                        ).fetchone()
                        if d_row:
                            dm_state = {
                                "archetype": str(d_row["archetype"] or "The Vvardenfell Chronicler"),
                                "mood": str(d_row["mood"] or "Grounded"),
                                "notes": str(d_row["notes"] or ""),
                            }
                    if "world_chronicle" in tables:
                        for c_row in conn.execute(
                            "SELECT event_id, event_text, scope, generated_at FROM world_chronicle ORDER BY generated_at DESC LIMIT 20"
                        ).fetchall():
                            world_chronicle.append({
                                "event_id": str(c_row["event_id"]),
                                "event_text": str(c_row["event_text"]),
                                "scope": str(c_row["scope"] or "regional"),
                                "generated_at": str(c_row["generated_at"] or ""),
                            })
                    if "player_legend" in tables:
                        l_row = conn.execute(
                            "SELECT legend_json FROM player_legend ORDER BY (world_id = ?) DESC, updated_at DESC LIMIT 1",
                            (wid,),
                        ).fetchone()
                        if l_row and l_row["legend_json"]:
                            try:
                                parsed_leg = json.loads(l_row["legend_json"])
                                if isinstance(parsed_leg, dict):
                                    player_legend = parsed_leg
                            except Exception:
                                pass
                    if "custom_quests" in tables:
                        seen_qids = {str(q.get("quest_id") or "") for q in organic_quests if isinstance(q, dict)}
                        for q_row in conn.execute(
                            "SELECT quest_id, title, description, giver_npc_id, status, faction_id, location, stakes FROM custom_quests ORDER BY created_at DESC LIMIT 30"
                        ).fetchall():
                            qid = str(q_row["quest_id"] or "")
                            if qid and qid not in seen_qids:
                                seen_qids.add(qid)
                                organic_quests.append({
                                    "quest_id": qid,
                                    "title": str(q_row["title"] or ""),
                                    "giver_entity_id": str(q_row["giver_npc_id"] or ""),
                                    "objectives": [str(q_row["description"] or q_row["stakes"] or "")],
                                    "status": str(q_row["status"] or "offered"),
                                    "faction_id": str(q_row["faction_id"] or "") or None,
                                    "location": str(q_row["location"] or ""),
                                    "stakes": str(q_row["stakes"] or ""),
                                })
                    if "action_logs" in tables and not action_history.get("short_term"):
                        a_row = conn.execute(
                            "SELECT long_term_summary, intermediate_chunks, short_term FROM action_logs ORDER BY (world_id = ?) DESC LIMIT 1",
                            (wid,),
                        ).fetchone()
                        if a_row:
                            action_history["long_term_summary"] = str(a_row["long_term_summary"] or "")
                            try:
                                action_history["intermediate_chunks"] = json.loads(a_row["intermediate_chunks"]) if a_row["intermediate_chunks"] else []
                            except Exception:
                                pass
                            try:
                                action_history["short_term"] = json.loads(a_row["short_term"]) if a_row["short_term"] else []
                            except Exception:
                                pass
                finally:
                    conn.close()
            except Exception:
                pass

        journal: dict[str, Any] = {"short_term": [], "intermediate_chunks": [], "long_term_summary": ""}
        journal_db = wdir / "morrowind_ai.db"
        if journal_db.exists():
            try:
                conn = sqlite3.connect(journal_db, timeout=5.0)
                try:
                    row = conn.execute(
                        "SELECT long_term_summary, intermediate_chunks, short_term FROM quest_logs "
                        "ORDER BY (world_id = ?) DESC LIMIT 1", (wid,)
                    ).fetchone()
                    if row:
                        journal["long_term_summary"] = row[0] or ""
                        journal["intermediate_chunks"] = json.loads(row[1]) if row[1] else []
                        journal["short_term"] = json.loads(row[2]) if row[2] else []
                finally:
                    conn.close()
            except Exception:
                pass

        tracked: dict[str, Any] = {}
        env_json = wdir / "environment.json"
        if env_json.exists():
            try:
                env_data = json.loads(env_json.read_text(encoding="utf-8", errors="ignore"))
                player = env_data.get("player") if isinstance(env_data.get("player"), Mapping) else {}
                inventory = [i for i in (player.get("inventory") or []) if isinstance(i, Mapping)]
                gold = _player_gold(player)
                tracked = {
                    "cell": env_data.get("active_cell") or player.get("cell"),
                    "weather": env_data.get("weather") or player.get("weather"),
                    "game_time": env_data.get("game_time") or player.get("game_time"),
                    "gold": gold,
                    "bounty": player.get("bounty"),
                    "level": player.get("level"),
                    "factions": player.get("factions") or [],
                    "inventory": inventory,
                    "equipment": player.get("equipped_gear") or player.get("equipment") or [],
                    "spells": player.get("known_spells") or [],
                    "powers": player.get("powers") or [],
                    "abilities": player.get("passive_abilities") or [],
                }
            except Exception:
                pass

        from .actions import CELL_RUMORS
        return {
            "world_id": wid,
            "journal": journal,
            "tracked": tracked,
            "dm_state": dm_state,
            "world_chronicle": world_chronicle,
            "player_legend": player_legend,
            "factions": factions,
            "rumors": CELL_RUMORS,
            "organic_quests": organic_quests,
            "player_history": action_history,
        }

    # ── 4.2: unique names, character sheet, quests, game art ─────────────────

    ATTRIBUTE_ICONS = {
        "strength": "icons\\k\\attribute_strength.dds", "intelligence": "icons\\k\\attribute_int.dds",
        "willpower": "icons\\k\\attribute_wilpower.dds", "agility": "icons\\k\\attribute_agility.dds",
        "speed": "icons\\k\\attribute_speed.dds", "endurance": "icons\\k\\attribute_endurance.dds",
        "personality": "icons\\k\\attribute_personality.dds", "luck": "icons\\k\\attribute_luck.dds",
    }

    def _assets(self):
        if getattr(self, "_game_assets", None) is None:
            from .game_assets import GameAssets
            self._game_assets = GameAssets(self.root)
        return self._game_assets

    def game_icon(self, path: str) -> bytes | None:
        """PNG for an in-game icon/texture path, read from the player's own data files."""
        return self._assets().png(path)

    def actor_names(self, world_id: str = "") -> dict[str, str]:
        """Generated unique names ("Valerian Vitellius (Guard)") keyed by memory / record id."""
        wid = _safe_id(world_id or self.active_world_id())
        names: dict[str, str] = {}
        db = self.worlds_dir / wid / "morrowind_ai.db"
        if db.exists():
            try:
                conn = sqlite3.connect(db, timeout=5.0)
                try:
                    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    if "character_names" in tables:
                        for rid, name in conn.execute("SELECT id, name FROM character_names"):
                            if rid and name:
                                names[str(rid).lower()] = str(name)
                finally:
                    conn.close()
            except Exception:
                pass
        return names

    @staticmethod
    def _vanilla_name(npc_id: str, canon: Mapping[str, Any] | None = None) -> str:
        if canon and canon.get("name"):
            return str(canon["name"])
        base = str(npc_id or "").split("#", 1)[0]
        return base.replace("_", " ").strip().title() or "Unknown"

    @staticmethod
    def _read_json(path: Path) -> Any:
        try:
            return json.loads(path.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            return None

    @staticmethod
    def _snapshot_at(path: Path) -> str | None:
        try:
            return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat()
        except OSError:
            return None

    def get_character(self, world_id: str = "") -> dict[str, Any]:
        """The player's full character sheet (both engines write character_sheet.json)."""
        wid = _safe_id(world_id or self.active_world_id())
        wdir = self.worlds_dir / wid
        sheet_file = wdir / "character_sheet.json"
        sheet = self._read_json(sheet_file)
        if not isinstance(sheet, Mapping):
            parent = describe_world(wid).get("parent_save") or ""
            if parent and (self.worlds_dir / parent / "character_sheet.json").exists():
                sheet = self._read_json(self.worlds_dir / parent / "character_sheet.json")
        sheet = dict(sheet) if isinstance(sheet, Mapping) else {}
        env = self._read_json(wdir / "environment.json")
        player = (env or {}).get("player") if isinstance(env, Mapping) else {}
        player = player if isinstance(player, Mapping) else {}
        if not sheet.get("engine"):
            src = str((((player.get("telemetry") or {}).get("facing") or {}).get("source")) or "").lower()
            if src.startswith("mwse"):
                sheet["engine"] = "mwse"
            elif src.startswith("openmw"):
                sheet["engine"] = "openmw"
        # Live vitals and basics come from the environment snapshot (OpenMW's sheet leaves them out).
        for key in ("health", "magicka", "fatigue"):
            if isinstance(player.get(key), Mapping):
                sheet[key] = player[key]
        for key in ("name", "race", "gender"):
            if player.get(key) not in (None, ""):
                sheet[key] = player[key]
        for key in ("level", "bounty", "reputation"):
            if player.get(key) not in (None, ""):
                sheet[key] = player[key]
        gold = _player_gold(player)
        if gold is not None:
            sheet["gold"] = gold
        if not sheet.get("class") and player.get("class"):
            cname = str(player.get("class"))
            canon_cls = _MW_CLASSES.get(cname.strip().lower())
            if canon_cls:
                sheet["class"] = {"name": cname, "specialization": canon_cls[0], "major": list(canon_cls[1]), "minor": list(canon_cls[2])}
            else:
                sheet["class"] = {"name": cname, "major": [], "minor": []}
        elif isinstance(sheet.get("class"), Mapping):
            cls_obj = dict(sheet["class"])
            canon_cls = _MW_CLASSES.get(str(cls_obj.get("name") or "").strip().lower())
            if canon_cls:
                if not cls_obj.get("specialization"):
                    cls_obj["specialization"] = canon_cls[0]
                if not cls_obj.get("major"):
                    cls_obj["major"] = list(canon_cls[1])
                if not cls_obj.get("minor"):
                    cls_obj["minor"] = list(canon_cls[2])
            sheet["class"] = cls_obj
        cls_info = sheet.get("class") if isinstance(sheet.get("class"), Mapping) else {}
        major_keys = {_skill_key(x) for x in (cls_info.get("major") or [])}
        minor_keys = {_skill_key(x) for x in (cls_info.get("minor") or [])}
        if isinstance(player.get("attributes"), Mapping):
            sheet["attributes"] = [{"id": k.lower(), "name": k, "current": v}
                                   for k, v in player["attributes"].items()]
        if not sheet.get("skills") and isinstance(player.get("skills"), Mapping):
            built_skills: list[dict[str, Any]] = []
            for k, v in sorted(player["skills"].items()):
                sk = _skill_key(k)
                meta = _MW_SKILL_META.get(sk)
                grp = "major" if sk in major_keys else ("minor" if sk in minor_keys else "misc")
                built_skills.append({
                    "id": sk,
                    "name": meta[0] if meta else k,
                    "icon": meta[1] if meta else None,
                    "governing": meta[2] if meta else None,
                    "current": v,
                    "base": v,
                    "group": grp,
                })
            sheet["skills"] = built_skills
        _hydrate_magic_from_env(sheet, player)
        for attr in sheet.get("attributes") or []:
            if isinstance(attr, dict) and not attr.get("icon"):
                attr["icon"] = self.ATTRIBUTE_ICONS.get(str(attr.get("id") or attr.get("name") or "").lower())
        live_factions = player.get("factions")
        if isinstance(live_factions, list) and live_factions:
            if not sheet.get("factions"):
                sheet["factions"] = live_factions
            elif isinstance(sheet.get("factions"), list):
                by_key: dict[str, dict[str, Any]] = {}
                merged_factions: list[Any] = []
                for entry in sheet["factions"]:
                    if isinstance(entry, Mapping):
                        item = dict(entry)
                        fk = str(item.get("id") or item.get("name") or "").strip().lower()
                        if fk:
                            by_key[fk] = item
                        merged_factions.append(item)
                    else:
                        merged_factions.append(entry)
                for live in live_factions:
                    if isinstance(live, Mapping):
                        fk = str(live.get("id") or live.get("name") or "").strip().lower()
                        if fk and fk in by_key:
                            for field in ("rank", "rank_name", "reputation"):
                                if live.get(field) not in (None, ""):
                                    by_key[fk][field] = live[field]
                        elif fk:
                            item = dict(live)
                            by_key[fk] = item
                            merged_factions.append(item)
                    elif isinstance(live, str) and live.strip().lower() not in by_key:
                        merged_factions.append(live)
                sheet["factions"] = merged_factions
        # Faction history (joined / left / expelled) from the memory database.
        history: list[dict[str, Any]] = []
        db = wdir / "morrowind_ai.db"
        if db.exists():
            try:
                conn = sqlite3.connect(db, timeout=5.0)
                try:
                    for name, rank, status, joined in conn.execute(
                        "SELECT faction_name, rank_name, status, joined_at FROM player_factions ORDER BY joined_at"
                    ):
                        history.append({"name": name, "rank_name": rank, "status": status or "joined", "since": joined})
                finally:
                    conn.close()
            except Exception:
                pass
        sheet["faction_history"] = history
        inventory = player.get("inventory")
        sheet["inventory"] = [dict(i) for i in inventory if isinstance(i, Mapping)] if isinstance(inventory, list) else []
        sheet["inventory_reported"] = isinstance(inventory, list)
        sheet["snapshot_at"] = self._snapshot_at(wdir / "environment.json") if player else None
        sheet["equipment"] = player.get("equipped_gear") or player.get("equipment") or []
        sheet["cell"] = (env or {}).get("active_cell") if isinstance(env, Mapping) else None
        sheet["region"] = (env or {}).get("region") or player.get("region") if isinstance(env, Mapping) else None
        sheet["has_sheet"] = sheet_file.exists() or bool(sheet.get("birthsign") or sheet.get("powers") or sheet.get("abilities") or sheet.get("spells"))
        sheet["world_id"] = wid
        return sheet

    def get_quests(self, world_id: str = "") -> dict[str, Any]:
        """The game's own journal quests plus Sentient's organic quests, sorted for a quest log."""
        wid = _safe_id(world_id or self.active_world_id())
        wdir = self.worlds_dir / wid
        names = self.actor_names(wid)
        sheet = self._read_json(wdir / "character_sheet.json")
        journal = [q for q in ((sheet or {}).get("quests") or []) if isinstance(q, Mapping)] if isinstance(sheet, Mapping) else []
        organic: list[dict[str, Any]] = []
        seen: set[str] = set()
        db = wdir / "morrowind_ai.db"
        if db.exists():
            try:
                conn = sqlite3.connect(db, timeout=5.0)
                conn.row_factory = sqlite3.Row
                try:
                    cols = {r[1] for r in conn.execute("PRAGMA table_info('custom_quests')")}
                    if cols:
                        for row in conn.execute("SELECT * FROM custom_quests ORDER BY created_at DESC LIMIT 80"):
                            row = dict(row)
                            qid = str(row.get("quest_id") or "")
                            seen.add(qid)

                            def lst(key: str) -> list[str]:
                                try:
                                    val = json.loads(row.get(key) or "[]")
                                    return [str(x) for x in val] if isinstance(val, list) else []
                                except Exception:
                                    return []

                            giver = str(row.get("giver_npc_id") or "")
                            objectives = lst("objectives") or [x for x in [str(row.get("description") or "")] if x]
                            organic.append({
                                "quest_id": qid, "title": str(row.get("title") or "Untitled task"),
                                "description": str(row.get("description") or ""),
                                "status": str(row.get("status") or "offered"),
                                "giver_id": giver,
                                "giver": names.get(giver.lower()) or self._vanilla_name(giver, prompt_generator.get_canonical_npc_lore(giver) or {}),
                                "location": str(row.get("location") or ""),
                                "faction": str(row.get("faction_id") or ""),
                                "motivation": str(row.get("motivation") or ""),
                                "stakes": str(row.get("stakes") or ""),
                                "objectives": objectives,
                                "known_facts": lst("known_facts"), "unknown_facts": lst("unknown_facts"),
                                "possible_outcomes": lst("possible_outcomes"),
                                "created_at": str(row.get("created_at") or ""),
                            })
                finally:
                    conn.close()
            except Exception:
                pass
        # The daemon stores each organic quest twice (database + organic_quests.json, different ids).
        seen_titles = {str(q.get("title") or "").strip().lower() for q in organic}
        for q in (self._read_json(wdir / "organic_quests.json") or []):
            if (isinstance(q, Mapping) and str(q.get("quest_id") or "") not in seen
                    and str(q.get("title") or "").strip().lower() not in seen_titles):
                giver = str(q.get("giver_entity_id") or "")
                organic.append({
                    "quest_id": str(q.get("quest_id") or ""), "title": str(q.get("title") or "Untitled task"),
                    "description": "", "status": str(q.get("status") or "offered"), "giver_id": giver,
                    "giver": names.get(giver.lower()) or self._vanilla_name(giver),
                    "location": str(q.get("location") or ""), "faction": str(q.get("faction_id") or ""),
                    "objectives": [str(x) for x in (q.get("objectives") or [])], "stakes": "", "motivation": "",
                    "known_facts": [], "unknown_facts": [], "possible_outcomes": [], "created_at": "",
                })
        done = {"completed", "complete", "done", "finished"}
        failed = {"failed", "abandoned", "retired"}
        return {
            "world_id": wid,
            "snapshot_at": self._snapshot_at(self.worlds_dir / wid / "environment.json"),
            "journal_active": [q for q in journal if not q.get("finished")],
            "journal_done": [q for q in journal if q.get("finished")],
            "organic_active": [q for q in organic if q["status"].lower() not in done | failed],
            "organic_done": [q for q in organic if q["status"].lower() in done],
            "organic_failed": [q for q in organic if q["status"].lower() in failed],
            "has_journal": isinstance(sheet, Mapping),
        }

    QUEST_STATUSES = ("offered", "active", "completed", "failed", "abandoned")

    def update_quest_status(self, world_id: str, quest_id: str, status: str) -> dict[str, Any]:
        """Mark a Sentient (organic) quest active / completed / failed / abandoned from the panel."""
        wid = _safe_id(world_id or self.active_world_id())
        status = str(status or "").strip().lower()
        if status not in self.QUEST_STATUSES:
            raise ValueError(f"Unknown quest status '{status}'")
        qid = str(quest_id or "").strip()
        if not qid:
            raise ValueError("quest_id is required")
        changed = 0
        db = self.worlds_dir / wid / "morrowind_ai.db"
        if db.exists():
            conn = sqlite3.connect(db, timeout=10.0)
            try:
                cur = conn.execute("UPDATE custom_quests SET status = ? WHERE quest_id = ?", (status, qid))
                changed += cur.rowcount or 0
                conn.commit()
            finally:
                conn.close()
        qfile = self.worlds_dir / wid / "organic_quests.json"
        quests = self._read_json(qfile)
        if isinstance(quests, list):
            for q in quests:
                if isinstance(q, dict) and str(q.get("quest_id") or "") == qid:
                    q["status"] = status
                    changed += 1
            qfile.write_text(json.dumps(quests, indent=2, ensure_ascii=False), encoding="utf-8")
        if not changed:
            raise LookupError(f"Quest '{qid}' not found")
        return {"status": "ok", "quest_id": qid, "quest_status": status}

    def update_dm_state(
        self,
        world_id: str,
        *,
        archetype: str | None = None,
        mood: str | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        wid = _safe_id(world_id or self.active_world_id())
        wdir = self.worlds_dir / wid
        wdir.mkdir(parents=True, exist_ok=True)
        legacy_db = wdir / "morrowind_ai.db"
        state = {
            "archetype": "The Vvardenfell Chronicler",
            "mood": "Grounded",
            "notes": "",
        }
        conn = sqlite3.connect(legacy_db, timeout=10.0)
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS dm_campaign_state (world_id TEXT PRIMARY KEY, archetype TEXT, mood TEXT, notes TEXT)"
            )
            row = conn.execute(
                "SELECT archetype, mood, notes FROM dm_campaign_state ORDER BY (world_id = ?) DESC LIMIT 1",
                (wid,),
            ).fetchone()
            if row:
                state["archetype"] = str(row[0] or state["archetype"])
                state["mood"] = str(row[1] or state["mood"])
                state["notes"] = str(row[2] or "")
            if archetype is not None and str(archetype).strip():
                state["archetype"] = str(archetype).strip()
            if mood is not None and str(mood).strip():
                state["mood"] = str(mood).strip()
            if notes is not None:
                state["notes"] = str(notes).strip()
            conn.execute(
                """INSERT INTO dm_campaign_state (world_id, archetype, mood, notes) VALUES (?, ?, ?, ?)
                   ON CONFLICT(world_id) DO UPDATE SET archetype=excluded.archetype, mood=excluded.mood, notes=excluded.notes""",
                (wid, state["archetype"], state["mood"], state["notes"]),
            )
            conn.commit()
        finally:
            conn.close()
        return {"status": "updated", "world_id": wid, "dm_state": state}

    def create_organic_quest(self, world_id: str, quest_payload: Mapping[str, Any]) -> dict[str, Any]:
        wid = _safe_id(world_id or self.active_world_id())
        wdir = self.worlds_dir / wid
        wdir.mkdir(parents=True, exist_ok=True)
        seed = QuestSeed(
            quest_id=str(quest_payload.get("quest_id") or f"quest_{int(datetime.now().timestamp())}"),
            title=str(quest_payload.get("title") or "").strip(),
            giver_entity_id=str(quest_payload.get("giver_entity_id") or "").strip(),
            objectives=tuple(str(x).strip() for x in (quest_payload.get("objectives") or []) if str(x).strip()),
            faction_id=str(quest_payload.get("faction_id") or "").strip() or None,
            status=str(quest_payload.get("status") or "offered"),
            motivation=str(quest_payload.get("motivation") or ""),
            known_facts=tuple(str(x).strip() for x in (quest_payload.get("known_facts") or []) if str(x).strip()),
            unknown_facts=tuple(str(x).strip() for x in (quest_payload.get("unknown_facts") or []) if str(x).strip()),
            stakes=str(quest_payload.get("stakes") or ""),
            location=str(quest_payload.get("location") or ""),
            possible_outcomes=tuple(str(x).strip() for x in (quest_payload.get("possible_outcomes") or []) if str(x).strip()),
            player_involvement=str(quest_payload.get("player_involvement") or ""),
            memory_consequences=tuple(str(x).strip() for x in (quest_payload.get("memory_consequences") or []) if str(x).strip()),
        )
        quests_file = wdir / "organic_quests.json"
        existing: list[dict[str, Any]] = []
        if quests_file.exists():
            try:
                raw = json.loads(quests_file.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(raw, list):
                    existing = [q for q in raw if isinstance(q, dict) and q.get("quest_id") != seed.quest_id]
            except Exception:
                pass
        existing.append(seed.to_dict())
        quests_file.write_text(json.dumps(existing, indent=2, ensure_ascii=False), encoding="utf-8")
        return {"status": "created", "quest": seed.to_dict()}

    def get_feed(self, limit: int = 40) -> dict[str, Any]:
        """The last plain-language feed lines (who said what, saves, problems) from daemon_debug.log."""
        log = self.root / "daemon_debug.log"
        lines: list[str] = []
        if log.exists():
            try:
                with open(log, "rb") as handle:
                    handle.seek(0, os.SEEK_END)
                    size = handle.tell()
                    handle.seek(max(0, size - 256 * 1024))
                    tail = handle.read().decode("utf-8", errors="ignore").splitlines()
                lines = [line.split("[FEED]", 1)[1].strip() for line in tail if "[FEED]" in line]
            except OSError:
                pass
        return {"lines": lines[-limit:]}

    def get_health(self) -> dict[str, Any]:
        """Read-only integrity check of every save and session (databases are opened read-only)."""
        active = self.active_world_id()
        findings: list[dict[str, str]] = []
        totals = {"worlds": 0, "saves": 0, "sessions": 0, "memories": 0, "damaged": 0}

        def note(level: str, world: str, text: str) -> None:
            findings.append({"level": level, "world_id": world, "text": text})

        def open_ro(path: Path) -> sqlite3.Connection:
            return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)

        for wdir in self._list_world_dirs():
            wid = wdir.name
            totals["worlds"] += 1
            is_save = (wdir / ".frozen").exists()
            totals["saves" if is_save else "sessions"] += 1
            legacy, core = wdir / "morrowind_ai.db", wdir / "sentient_core.db"
            if wid != "default" and not wid.startswith("world_"):
                note("warn", wid, "Unexpected folder name; no save or session creates this. Safe to delete if it has no memories.")
            if wid == "world_Traveler":
                note("info", wid, "Holds requests that arrived before a character was loaded (new game or main menu).")
            if legacy.exists():
                try:
                    conn = open_ro(legacy)
                    try:
                        result = conn.execute("PRAGMA quick_check").fetchone()[0]
                        if result != "ok":
                            totals["damaged"] += 1
                            note("error", wid, f"Memory database is damaged: {result}")
                        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                        if "character_memory" in tables:
                            totals["memories"] += conn.execute("SELECT COUNT(*) FROM character_memory").fetchone()[0]
                            foreign = conn.execute(
                                "SELECT COUNT(*) FROM character_memory WHERE world_id != ?", (wid,)
                            ).fetchone()[0]
                            if foreign:
                                note("warn", wid, f"{foreign} memories carry another save's id (left by an older version; still readable).")
                    finally:
                        conn.close()
                except sqlite3.Error as exc:
                    totals["damaged"] += 1
                    note("error", wid, f"Memory database cannot be opened: {exc}")
            if core.exists():
                try:
                    conn = open_ro(core)
                    try:
                        result = conn.execute("PRAGMA quick_check").fetchone()[0]
                        if result != "ok":
                            totals["damaged"] += 1
                            note("error", wid, f"Event store is damaged: {result}")
                        elif is_save:
                            saved = conn.execute("SELECT MAX(created_at) FROM checkpoints").fetchone()[0]
                            newest = conn.execute("SELECT MAX(occurred_at) FROM events").fetchone()[0]
                            if saved and newest and newest > saved:
                                note("error", wid, "This save received new events after it was saved.")
                    finally:
                        conn.close()
                except sqlite3.Error as exc:
                    totals["damaged"] += 1
                    note("error", wid, f"Event store cannot be opened: {exc}")
            if not legacy.exists() and not core.exists() and not (wdir / "environment.json").exists():
                note("warn", wid, "Empty folder with no memories. Safe to delete.")

        if not (self.worlds_dir / active).is_dir():
            note("error", active, "The active game points at a folder that does not exist.")
        errors = sum(1 for f in findings if f["level"] == "error")
        return {
            "ok": errors == 0,
            "active_world_id": active,
            "daemon_running": (self.root / "daemon_ready.json").exists(),
            "totals": totals,
            "findings": findings,
            "checked_at": datetime.now().isoformat(timespec="seconds"),
        }

    def get_diagnostics(self, max_lines: int = 80) -> dict[str, Any]:
        def _tail(path: Path) -> list[str]:
            if not path.exists():
                return []
            try:
                lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
                return lines[-max_lines:]
            except Exception:
                return []

        daemon_lines = _tail(self.root / "daemon_debug.log")
        sup_lines = _tail(self.root / "supervisor_debug.log")
        errors = [
            line for line in (daemon_lines + sup_lines)
            if any(tok in line.upper() for tok in ("ERROR", "WARNING", "EXCEPTION", "TRACEBACK", "FAILED"))
        ]
        return {
            "recent_errors": errors[-40:],
            "daemon_log": daemon_lines,
            "supervisor_log": sup_lines,
        }


_DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Sentient Morrowind — Control Panel</title>
<style>
  :root {
    --bg: #12100e;
    --panel: #1c1814;
    --border: #5a482e;
    --gold: #d4af63;
    --text: #e8dec8;
    --muted: #9e9078;
    --ok: #5cb85c;
    --warn: #e09f3e;
  --bad: #d9534f;
  }
  h1 .sub { color: var(--muted); font-weight: normal; font-size: 16px; margin-left: 6px; }
  .head-right { display: flex; gap: 8px; align-items: center; }
  .badge.good { border-color: var(--ok); color: var(--ok); }
  .badge.bad { border-color: var(--bad); color: #ef8a87; }
  .badge.save { border-color: #7fa7d9; color: #a9c6ea; }
  .banner {
    display: none; padding: 12px 24px; background: #3a1d1b; color: #f3d6d4;
    border-bottom: 1px solid #7a3431; font-size: 14px;
  }
  body.offline .banner { display: block; }
  body.offline main { opacity: 0.55; }
  nav { align-items: center; flex-wrap: wrap; }
  nav .spacer { flex: 1; }
  nav .viewing { display: flex; align-items: center; gap: 8px; margin: 0; color: var(--muted); font-size: 13px; }
  nav .viewing select { width: auto; max-width: 340px; padding: 6px; }
  .muted { color: var(--muted); }
  .small { font-size: 12px; }
  .mono { font-family: Consolas, "Courier New", monospace; word-break: break-all; }
  .err { color: #ef8a87; }
  .ok { color: var(--ok); }
  .toolbar { display: flex; gap: 12px; align-items: center; margin: 10px 0 14px; }
  .toolbar input[type=text], .toolbar input:not([type]) { flex: 1; }
  .toolbar label.switch { margin: 0; white-space: nowrap; }
  .tl-row {
    display: grid; grid-template-columns: 1fr auto auto; gap: 12px; align-items: center;
    padding: 10px 12px; border: 1px solid var(--border); background: #17130f; margin-bottom: 6px;
  }
  .tl-row.child { margin-left: 28px; background: #141110; }
  .tl-row.active { border-color: var(--ok); }
  .tl-stats { color: var(--muted); font-size: 13px; white-space: nowrap; }
  .tl-actions { white-space: nowrap; }
  button.slim { padding: 5px 10px; margin-top: 0; margin-left: 6px; font-size: 13px; }
  .feed {
    max-height: 300px; overflow-y: auto; font-size: 14px; line-height: 1.5;
    background: #0d0b09; border: 1px solid var(--border); padding: 10px 12px;
  }
  .feed div { border-bottom: 1px dotted #2b241b; padding: 2px 0; }
  .lines { margin: 8px 0 0; padding: 8px 10px; background: #100e0b; border: 1px solid #2b241b; font-size: 13px; max-height: 180px; overflow-y: auto; }
  .lines div { padding: 2px 0; }
  .lines .who { color: var(--gold); }
  .stat { font-size: 26px; color: var(--gold); }
  .finding { padding: 8px 10px; border-left: 3px solid var(--warn); background: #17130f; margin-bottom: 6px; }
  .finding.error { border-left-color: var(--bad); }
  .finding.info { border-left-color: #7fa7d9; }
  ul.tight { margin: 6px 0; padding-left: 20px; }
  * { box-sizing: border-box; }
  body {
    margin: 0; font-family: Georgia, "Times New Roman", serif;
    background: var(--bg); color: var(--text);
  }
  header {
    padding: 16px 24px; border-bottom: 2px solid var(--border);
    display: flex; justify-content: space-between; align-items: center;
    background: #17130f;
  }
  h1 { margin: 0; font-size: 22px; color: var(--gold); letter-spacing: 0.5px; }
  nav {
    display: flex; gap: 8px; padding: 10px 24px;
    background: #17130f; border-bottom: 1px solid var(--border);
  }
  nav button {
    background: var(--panel); color: var(--text); border: 1px solid var(--border);
    padding: 8px 16px; cursor: pointer; font-family: inherit; font-size: 14px;
  }
  nav button.active { background: var(--gold); color: #12100e; font-weight: bold; }
  main { padding: 20px 24px; max-width: 1200px; margin: 0 auto; }
  .tab { display: none; }
  .tab.active { display: block; }
  .card {
    background: var(--panel); border: 1px solid var(--border);
    padding: 16px; margin-bottom: 16px; border-radius: 3px;
  }
  .card h2, .card h3 { margin-top: 0; color: var(--gold); }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 14px; }
  label { display: block; margin: 8px 0 4px; color: var(--gold); font-size: 13px; }
  input, select, textarea {
    width: 100%; padding: 8px; background: #100e0b; color: var(--text);
    border: 1px solid var(--border); font-family: inherit;
  }
  textarea { min-height: 76px; }
  button.action {
    background: var(--gold); color: #12100e; border: none;
    padding: 8px 14px; cursor: pointer; font-weight: bold; margin-top: 10px;
  }
  button.danger {
    background: #8c2f2f; color: #fff; border: none;
    padding: 6px 12px; cursor: pointer; margin-left: 8px;
  }
  pre {
    background: #0d0b09; padding: 12px; border: 1px solid var(--border);
    overflow-x: auto; font-size: 12px; color: #cfc3ad; max-height: 320px;
  }
  .badge {
    display: inline-block; padding: 2px 8px; font-size: 12px;
    border: 1px solid var(--gold); color: var(--gold); border-radius: 2px;
  }
  label.switch { display: flex; align-items: center; gap: 8px; color: var(--text); cursor: pointer; }
  label.switch input { width: auto; transform: scale(1.3); accent-color: var(--gold); }
  button.action:disabled { background: #4a443a; color: #8d8473; cursor: default; }
</style>
</head>
<body>
<header>
  <h1>Sentient Morrowind <span class="sub">Control Panel</span></h1>
  <div class="head-right">
    <div id="status-pill" class="badge">Connecting...</div>
  </div>
</header>
<div id="offline-banner" class="banner">
  <b>Sentient isn't running.</b> This page reconnects by itself: start the game through MO2
  (Run_Sentient_OpenMW or Run_Sentient_MWSE) and it comes back. What you see below is the last data loaded.
</div>
<nav>
  <a href="/journal" style="color:inherit;padding:.5rem">Memory Journal</a>
  <button class="active" data-tab="status" onclick="showTab('status')">Status</button>
  <button data-tab="timelines" onclick="showTab('timelines')">Saves &amp; Sessions</button>
  <button data-tab="memories" onclick="showTab('memories')">Memories &amp; Bios</button>
  <button data-tab="world" onclick="showTab('world')">World &amp; Trackers</button>
  <button data-tab="health" onclick="showTab('health')">Health Check</button>
  <button data-tab="settings" onclick="showTab('settings')">Settings &amp; Hotkeys</button>
  <button data-tab="diagnostics" onclick="showTab('diagnostics')">Diagnostics</button>
  <span class="spacer"></span>
  <label class="viewing">Viewing
    <select id="view-world" onchange="setViewWorld(this.value)"><option value="">Live game</option></select>
  </label>
</nav>
<main>
  <section id="tab-status" class="tab active">
    <div id="status-grid" class="grid"></div>
    <div class="card">
      <h3>Live conversation feed <span class="muted small">(updates every few seconds)</span></h3>
      <div id="feed" class="feed"><p class="muted">Loading...</p></div>
    </div>
  </section>

  <section id="tab-timelines" class="tab">
    <div class="card">
      <h2>Saves &amp; Sessions</h2>
      <p class="muted">Every game save keeps a frozen copy of all AI memories from that moment. Playing after a save or a
        load continues in a <b>session</b> listed under it, so loading an older save never brings later memories back.
        <b>Memories</b> and <b>Trackers</b> open that save's data (read-only browsing; the game is not affected).</p>
      <div class="toolbar">
        <input id="tl-filter" placeholder="Filter by character, date or id..." oninput="renderTimelines()">
        <label class="switch"><input type="checkbox" id="tl-empty" onchange="renderTimelines()"> <span>Show empty folders</span></label>
      </div>
      <div id="timelines-list"><p class="muted">Loading...</p></div>
    </div>
  </section>

  <section id="tab-memories" class="tab">
    <div class="card">
      <h2>NPC &amp; Creature Memories, Bios &amp; Canon <span class="muted small" id="mem-world"></span></h2>
      <input id="mem-search" placeholder="Search by NPC name, ID, or town (e.g. Fargoth, Divayth Fyr, Habasi, Balmora)..." oninput="loadMemories()">
      <div id="memories-list" style="margin-top:14px"></div>
    </div>
  </section>

  <section id="tab-world" class="tab">
    <div id="world-content"><p class="muted">Loading...</p></div>
  </section>

  <section id="tab-health" class="tab">
    <div class="card">
      <h2>Health Check</h2>
      <p class="muted">Checks every save and session: the databases open cleanly, memories carry the right save, and saved
        games were never written to after saving. Read-only: nothing is changed.</p>
      <button class="action" id="health-run" onclick="loadHealth()">Run health check</button>
      <div id="health-content" style="margin-top:14px"></div>
    </div>
  </section>

  <section id="tab-settings" class="tab">
    <div class="card">
      <h2>Provider, Voice &amp; In-Game Hotkey Settings (.env)</h2>
      <form id="settings-form" onsubmit="saveSettings(event)">
        <div class="grid" id="settings-fields"></div>
        <button type="submit" class="action" id="settings-save">Save Settings</button>
        <span id="settings-msg" style="margin-left:12px" class="muted"></span>
      </form>
    </div>
  </section>

  <section id="tab-diagnostics" class="tab">
    <div class="card">
      <h2>Diagnostics &amp; Recent Logs</h2>
      <details id="diag-drawer" ontoggle="if(this.open) loadDiagnostics()">
        <summary style="cursor:pointer; color:var(--gold); font-weight:bold;">
          Open recent errors and daemon/supervisor logs (hidden by default)
        </summary>
        <div id="diag-content" style="margin-top:14px;"></div>
      </details>
    </div>
  </section>
</main>
<script>
function esc(v) {
  return String(v ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

// ---- Connection: every request goes through api(), which tracks online/offline. ----
let online = null;
let currentTab = 'status';
let viewWorld = '';          // '' = the live game; otherwise a save/session folder to browse
let timelinesData = null;
let services = null;         // last probe of LLM / mic / voice servers
let memSeq = 0;

function setOnline(ok) {
  if (ok === online) return;
  const was = online;
  online = ok;
  document.body.classList.toggle('offline', !ok);
  const pill = document.getElementById('status-pill');
  pill.classList.toggle('bad', !ok);
  pill.classList.toggle('good', ok);
  if (!ok) pill.textContent = 'Offline: Sentient is not running';
  else if (!/^Online/.test(pill.textContent)) pill.textContent = 'Online';
  if (ok && was === false) {        // came back: refresh what is on screen
    services = null;
    loadTimelines(true);
    refreshTab(false);
  }
}

async function api(path, opts) {
  let r;
  try {
    r = await fetch(path, Object.assign({cache: 'no-store'}, opts || {}));
  } catch (e) {
    setOnline(false);
    throw new Error('Sentient is not running, so this could not be done. Start the game through MO2 and try again.');
  }
  setOnline(true);
  let d = {};
  try { d = await r.json(); } catch (e) {}
  if (!r.ok) throw new Error(d.error || ('Request failed (' + r.status + ')'));
  return d;
}

function post(path, body) {
  return api(path, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
}

function worldQS(prefix) {
  return viewWorld ? prefix + 'world_id=' + encodeURIComponent(viewWorld) : '';
}

function fail(id, err) {
  if (online === false) return;  // the banner already explains it; keep the last data on screen
  const el = document.getElementById(id);
  if (el) el.innerHTML = '<p class="err">' + esc(err.message || err) + '</p>';
}

function when(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  return isNaN(d) ? '' : d.toLocaleString([], {dateStyle: 'medium', timeStyle: 'short'});
}

function worldLabel(w) {
  const kind = w.is_save ? 'Save' : (w.is_session ? 'Session' : 'World');
  return kind + (w.character ? ' - ' + w.character : '') + (w.created ? ' - ' + when(w.created) : ' - ' + w.world_id);
}

// Unsaved edits on the current tab block automatic refreshes so typing is never lost.
document.addEventListener('input', ev => {
  if (ev.target.id === 'mem-search' || ev.target.id === 'tl-filter') return;
  const box = ev.target.closest('form, .card');
  if (box) box.dataset.dirty = '1';
});
function isDirty() {
  return !!document.querySelector('#tab-' + currentTab + ' [data-dirty="1"]');
}

function showTab(name) {
  currentTab = name;
  try { history.replaceState(null, '', '#' + name); } catch (e) {}   // a refresh stays on this tab
  document.querySelectorAll('.tab').forEach(el => el.classList.toggle('active', el.id === 'tab-' + name));
  document.querySelectorAll('nav button[data-tab]').forEach(el => el.classList.toggle('active', el.dataset.tab === name));
  refreshTab(true);
}

function refreshTab(force) {
  if (!force && isDirty()) return;
  const loaders = {
    status: () => loadStatus(true),
    timelines: () => loadTimelines(),
    memories: () => loadMemories(),
    world: () => loadWorld(),
    settings: () => loadSettings(),
    health: () => { if (!document.getElementById('health-content').innerHTML.trim()) return loadHealth(); },
    diagnostics: () => { if (document.getElementById('diag-drawer').open) return loadDiagnostics(); },
  };
  const run = loaders[currentTab];
  if (run) Promise.resolve(run()).catch(() => {});
}

function setViewWorld(wid) {
  viewWorld = wid || '';
  document.getElementById('view-world').value = viewWorld;
  refreshTab(true);
}

function viewSave(wid, tab) {
  setViewWorld(wid);
  showTab(tab);
}

// ---- Status ----
async function loadStatus(probe) {
  let d;
  try {
    d = await api('/api/status' + (probe ? '?probe=1' : ''));
  } catch (e) { fail('status-grid', e); return; }
  if (probe) services = {llm: d.llm_ready, mic: d.mic_ready, voice: d.voice_ready};
  const p = d.player || {};
  document.getElementById('status-pill').textContent =
    'Online' + (p.name ? ' - ' + p.name : '') + (d.active_cell && d.active_cell !== 'Unknown' ? ' - ' + d.active_cell : '');
  const actors = (d.nearby_actors || []).map(a => `${esc(a.name)} <span class="muted small">(${esc(a.type)})</span>`).join(', ') || 'None in current snapshot';
  const bar = v => (v && typeof v === 'object') ? `${v.current ?? '?'}/${v.base ?? '?'}` : (v ?? '?');
  const pFacs = Array.isArray(p.factions) && p.factions.length
    ? p.factions.map(f => typeof f === 'string' ? esc(f) : `${esc(f.name || f.id)} (${esc(f.rank_name || ('Rank ' + (f.rank ?? 0)))})`).join(', ')
    : 'None';
  const svc = (on, ready, offText) => !on ? `<span class="muted">${offText}</span>`
    : (services === null ? '<span class="muted">checking...</span>'
      : (ready ? '<span class="ok">Running</span>' : '<span class="err">Not reachable</span>'));
  const playerCard = p.name ? `
    <div class="card">
      <h3>Player</h3>
      <p><b>${esc(p.name)}</b> - Level ${esc(p.level ?? 1)} ${esc(p.race || '')} ${esc(p.class || '')}</p>
      <p>Health <b>${esc(bar(p.health))}</b> | Magicka <b>${esc(bar(p.magicka))}</b> | Fatigue <b>${esc(bar(p.fatigue))}</b></p>
      <p>Bounty <b>${esc(p.bounty ?? 0)}</b> | Reputation <b>${esc(p.reputation ?? 0)}</b> | Sneaking <b>${p.is_sneaking ? 'Yes' : 'No'}</b></p>
      <p>Factions: <b>${pFacs}</b></p>
    </div>` : '';
  const facts = timelinesData ? (timelinesData.worlds || []).find(w => w.world_id === d.active_world_id) : null;
  document.getElementById('status-grid').innerHTML = `
    <div class="card">
      <h3>Game</h3>
      <p>Daemon: <b class="${d.daemon_ready ? 'ok' : 'err'}">${d.daemon_ready ? 'Running' : 'Starting or stopped'}</b></p>
      <p>Playing: <b>${esc(facts ? worldLabel(facts) : d.active_world_id)}</b><br><span class="muted small mono">${esc(d.active_world_id)}</span></p>
      <p>Cell: <b>${esc(d.active_cell)}</b></p>
      <p>Weather: <b>${esc(d.weather || 'Unknown')}</b> | Time: <b>${esc(d.game_time || 'Unknown')}</b></p>
    </div>
    ${playerCard}
    <div class="card">
      <h3>Services</h3>
      <p>AI model (${esc(d.provider)}): ${svc(true, services && services.llm, '')}<br><span class="muted small">${esc(d.model)}</span></p>
      <p>Microphone (whisper): ${svc(d.mic_enabled, services && services.mic, 'Turned off')}</p>
      <p>Cloned voice (XTTS): ${svc(d.voice_enabled, services && services.voice, 'Turned off')}</p>
      <p class="muted small">Canon NPC index: ${esc(d.canon_npc_count)} entries</p>
    </div>
    <div class="card"><h3>Nearby AI Actors</h3><p>${actors}</p></div>
  `;
  loadFeed();
}

async function loadFeed() {
  let d;
  try { d = await api('/api/feed'); } catch (e) { return; }
  const el = document.getElementById('feed');
  const stick = el.scrollTop + el.clientHeight >= el.scrollHeight - 30;
  el.innerHTML = (d.lines || []).map(l => '<div>' + esc(l) + '</div>').join('')
    || '<p class="muted">Nothing yet. Talk to someone in game and it shows up here.</p>';
  if (stick) el.scrollTop = el.scrollHeight;
}

// ---- Saves & sessions ----
async function loadTimelines(quiet) {
  try {
    timelinesData = await api('/api/timelines');
  } catch (e) { if (!quiet) fail('timelines-list', e); return; }
  fillViewPicker();
  if (currentTab === 'timelines') renderTimelines();
}

function fillViewPicker() {
  const sel = document.getElementById('view-world');
  const worlds = (timelinesData && timelinesData.worlds) || [];
  const listed = worlds.filter(w => w.npc_memory_count > 0 || w.world_id === viewWorld);
  sel.innerHTML = '<option value="">Live game</option>' +
    listed.map(w => `<option value="${esc(w.world_id)}">${esc(worldLabel(w))}</option>`).join('');
  if (viewWorld && !worlds.some(w => w.world_id === viewWorld)) viewWorld = '';
  sel.value = viewWorld;
}

function renderTimelines() {
  const worlds = (timelinesData && timelinesData.worlds) || [];
  const q = (document.getElementById('tl-filter').value || '').toLowerCase();
  const showEmpty = document.getElementById('tl-empty').checked;
  const ids = new Set(worlds.map(w => w.world_id));
  const kids = {};
  worlds.forEach(w => {
    if (w.is_session && ids.has(w.parent_save)) (kids[w.parent_save] = kids[w.parent_save] || []).push(w);
  });
  const stamp = w => w.created || w.updated_at || '';
  const newest = (a, b) => (b.is_active - a.is_active) || stamp(b).localeCompare(stamp(a));
  Object.values(kids).forEach(list => list.sort(newest));
  const shown = w => (showEmpty || w.npc_memory_count > 0 || w.is_save || w.is_active)
    && (!q || (worldLabel(w) + ' ' + w.world_id).toLowerCase().includes(q));
  const row = (w, child) => `
    <div class="tl-row ${child ? 'child' : ''} ${w.is_active ? 'active' : ''}">
      <div>
        <span class="badge ${w.is_save ? 'save' : ''}">${w.is_save ? 'SAVE' : (w.is_session ? 'SESSION' : 'WORLD')}</span>
        ${w.is_active ? '<span class="badge good">PLAYING</span>' : ''}
        <b>${esc(w.character || w.world_id)}</b> <span class="muted">${esc(when(w.created))}</span>
        <div class="muted small mono">${esc(w.world_id)}</div>
      </div>
      <div class="tl-stats">${esc(w.npc_memory_count)} NPC memories - ${esc(w.event_count)} events</div>
      <div class="tl-actions">
        <button class="action slim" onclick="viewSave('${esc(w.world_id)}', 'memories')">Memories</button>
        <button class="action slim" onclick="viewSave('${esc(w.world_id)}', 'world')">Trackers</button>
        ${w.world_id !== 'default' && !w.is_active ? `<button class="danger slim" onclick="deleteWorld('${esc(w.world_id)}')">Delete</button>` : ''}
      </div>
    </div>`;
  const html = worlds
    .filter(w => !(w.is_session && ids.has(w.parent_save)))
    .sort((a, b) => {
      const latest = w => [w].concat(kids[w.world_id] || []).some(x => x.is_active) ? 1 : 0;
      return (latest(b) - latest(a)) || stamp(b).localeCompare(stamp(a));
    })
    .map(w => {
      const children = (kids[w.world_id] || []).filter(shown);
      if (!shown(w) && !children.length) return '';
      return row(w, false) + children.map(c => row(c, true)).join('');
    }).join('');
  document.getElementById('timelines-list').innerHTML = html || '<p class="muted">No saves yet. Save in game and it appears here.</p>';
}

async function deleteWorld(wid) {
  const w = ((timelinesData && timelinesData.worlds) || []).find(x => x.world_id === wid) || {world_id: wid};
  const what = w.is_save ? 'the AI memories stored with this SAVE' : 'this play session';
  const msg = `Delete ${what}?\\n\\n${worldLabel(w)}\\n${wid}\\n\\n${w.npc_memory_count || 0} NPC memories will be gone for good. ` +
    (w.is_save ? 'Loading this save in game afterwards starts its NPCs with no memories. ' : '') + 'This cannot be undone.';
  if (!confirm(msg)) return;
  try {
    await post('/api/timelines/delete', {world_id: wid});
  } catch (e) { alert(e.message); return; }
  if (viewWorld === wid) setViewWorld('');
  loadTimelines();
}

// ---- Memories ----
async function loadMemories() {
  const seq = ++memSeq;   // a slower, older search result never overwrites a newer one
  const q = document.getElementById('mem-search').value || '';
  let d;
  try {
    d = await api('/api/memories?q=' + encodeURIComponent(q) + worldQS('&'));
  } catch (e) { if (seq === memSeq) fail('memories-list', e); return; }
  if (seq !== memSeq) return;
  const w = timelinesData ? (timelinesData.worlds || []).find(x => x.world_id === d.world_id) : null;
  document.getElementById('mem-world').textContent = viewWorld ? '- viewing ' + (w ? worldLabel(w) : d.world_id) : '- live game';
  const html = (d.actors || []).slice(0, 25).map((a, idx) => {
    const permText = (a.permanent_entries || []).join('\\n');
    const recent = (a.short_term || []).slice(-8).map(e => {
      const role = (e && e.role) || '';
      const text = (e && typeof e === 'object') ? (e.text || '') : String(e || '');
      const who = role === 'user' ? 'Player' : (role === 'model' ? a.display_name : role || 'Note');
      return `<div><span class="who">${esc(who)}:</span> ${esc(text)}</div>`;
    }).join('');
    return `
    <div class="card">
      <h3>${esc(a.display_name)} <span class="badge">${esc(a.npc_id)}</span> <span class="badge">Voice: ${esc(a.voice_profile)}</span></h3>
      <p class="muted">${esc((a.canon && a.canon.home_details) || '')}</p>
      ${recent ? `<label>Recent conversation (${(a.short_term || []).length} lines kept before summarising)</label><div class="lines">${recent}</div>` : ''}
      <label>Demeanor &amp; Bio Summary</label>
      <textarea id="bio-${idx}">${esc(a.personality_summary || '')}</textarea>
      <label>Motivations &amp; Goals</label>
      <input id="goals-${idx}" value="${esc(a.long_term_goals || '')}">
      <label>Long-Term Memory of Player</label>
      <textarea id="mem-${idx}">${esc(a.long_term_summary || '')}</textarea>
      <label>Permanent Memories (one fact per line - survives compression &amp; saves)</label>
      <textarea id="perm-${idx}">${esc(permText)}</textarea>
      <button class="action" id="save-${idx}" disabled data-wid="${esc(d.world_id)}" data-nid="${esc(a.npc_id)}" onclick="saveMemory(this.dataset.wid, this.dataset.nid, ${idx})">Save Bio &amp; Memory</button>
      <span id="saved-${idx}" class="muted small" style="margin-left:10px">No unsaved changes</span>
    </div>`;
  }).join('');
  document.getElementById('memories-list').innerHTML = html
    || '<p class="muted">No memories match. Type a name above (e.g. Fargoth, Divayth Fyr, Habasi) to inspect or edit any NPC.</p>';
  (d.actors || []).slice(0, 25).forEach((a, idx) => {
    ['bio-', 'goals-', 'mem-', 'perm-'].forEach(prefix => {
      const el = document.getElementById(prefix + idx);
      if (el) el.addEventListener('input', () => {
        document.getElementById('save-' + idx).disabled = false;
        document.getElementById('saved-' + idx).textContent = 'Unsaved changes';
      });
    });
  });
}

async function saveMemory(wid, nid, idx) {
  const btn = document.getElementById('save-' + idx);
  const note = document.getElementById('saved-' + idx);
  if (btn) btn.disabled = true;
  const permRaw = document.getElementById('perm-' + idx).value || '';
  const permanent_entries = permRaw.split(/\\r?\\n/).map(s => s.trim()).filter(Boolean);
  try {
    await post('/api/memories/update', {
      world_id: wid,
      npc_id: nid,
      personality_summary: document.getElementById('bio-' + idx).value,
      long_term_goals: document.getElementById('goals-' + idx).value,
      long_term_summary: document.getElementById('mem-' + idx).value,
      permanent_entries
    });
    if (note) { note.textContent = 'Saved'; note.className = 'ok small'; }
    const card = btn && btn.closest('.card');
    if (card) delete card.dataset.dirty;
  } catch (e) {
    if (btn) btn.disabled = false;
    if (note) { note.textContent = 'Not saved: ' + e.message; note.className = 'err small'; }
  }
}

// ---- World & trackers ----
async function loadWorld() {
  let d;
  try { d = await api('/api/world' + worldQS('?')); } catch (e) { fail('world-content', e); return; }
  const w = timelinesData ? (timelinesData.worlds || []).find(x => x.world_id === d.world_id) : null;
  const dm = d.dm_state || {};
  const legend = d.player_legend || {};
  const t = d.tracked || {};
  const journal = d.journal || {};
  const li = (items, empty) => items.length ? items.map(x => `<li>${esc(x)}</li>`).join('') : `<li class="muted">${empty}</li>`;
  const itemName = x => typeof x === 'string' ? x : `${x.name || x.id || '?'}${x.count > 1 ? ' x' + x.count : ''}`;
  const facName = f => typeof f === 'string' ? f : `${f.name || f.id} (${f.rank_name || ('Rank ' + (f.rank ?? 0))})`;
  const deeds = (legend.notable_deeds || legend.deeds || []).slice(-10);
  const chron = (d.world_chronicle || []).slice(0, 15).map(c => `<li><span class="badge">${esc(c.scope || 'local')}</span> ${esc(c.event_text)}</li>`).join('') || '<li class="muted">No chronicle entries yet.</li>';
  const quests = (d.organic_quests || []).map(q => `<li><b>${esc(q.title || q.quest_id)}</b> <span class="badge">${esc(q.status || 'offered')}</span> - Giver: ${esc(q.giver_entity_id || 'Unknown')} ${q.location ? '(' + esc(q.location) + ')' : ''}${q.objectives && q.objectives.length ? '<br><span class="muted">' + esc(q.objectives.join('; ')) + '</span>' : ''}</li>`).join('') || '<li class="muted">No active organic quests yet.</li>';
  const facs = (d.factions || []).map(f => `<li><b>${esc(f.display_name)}</b> (${esc(f.faction_id)}): ${f.ranks.map(esc).join(' &rarr; ')}</li>`).join('');
  const history = ((d.player_history && d.player_history.short_term) || []).slice(-15);
  const journalLines = (journal.short_term || []).slice(-20);
  document.getElementById('world-content').innerHTML = `
    <div class="card">
      <h2>World &amp; Trackers <span class="muted small">${esc(viewWorld ? 'viewing ' + (w ? worldLabel(w) : d.world_id) : 'live game')}</span></h2>
      <div class="grid">
        <div><label>Location</label><b>${esc(t.cell || 'Unknown')}</b><div class="muted small">${esc(t.weather || '')} ${esc(t.game_time || '')}</div></div>
        <div><label>Gold / Bounty / Level</label><b>${esc(t.gold ?? '?')}</b> gold - bounty <b>${esc(t.bounty ?? 0)}</b> - level <b>${esc(t.level ?? '?')}</b></div>
        <div><label>Factions</label>${(t.factions || []).length ? (t.factions || []).map(f => esc(facName(f))).join(', ') : '<span class="muted">None</span>'}</div>
      </div>
    </div>
    <div class="grid">
      <div class="card"><h3>Quest Journal (${(journal.short_term || []).length})</h3>
        ${journal.long_term_summary ? `<p class="muted">${esc(journal.long_term_summary)}</p>` : ''}
        <ul class="tight">${li(journalLines, 'No journal entries recorded yet.')}</ul></div>
      <div class="card"><h3>Recent Deeds &amp; Events</h3><ul class="tight">${li(history, 'No recorded events yet.')}</ul></div>
    </div>
    <div class="grid">
      <div class="card"><h3>Equipped</h3><ul class="tight">${li((t.equipment || []).map(itemName), 'Nothing tracked.')}</ul></div>
      <div class="card"><h3>Inventory (${(t.inventory || []).length})</h3><ul class="tight">${li((t.inventory || []).slice(0, 40).map(itemName), 'Nothing tracked.')}</ul></div>
      <div class="card"><h3>Spells, Powers &amp; Abilities</h3><ul class="tight">${li(
        [].concat((t.powers || []).map(x => 'Power: ' + itemName(x)), (t.spells || []).map(x => 'Spell: ' + itemName(x)), (t.abilities || []).map(x => 'Ability: ' + itemName(x))),
        'Nothing tracked.')}</ul></div>
    </div>
    <div class="card">
      <h3>DM Game Director</h3>
      <form onsubmit="saveDMState(event, '${esc(d.world_id)}')">
        <div class="grid">
          <div><label>DM Archetype</label><input id="dm-archetype" value="${esc(dm.archetype || 'The Vvardenfell Chronicler')}"></div>
          <div><label>Campaign Mood</label><input id="dm-mood" value="${esc(dm.mood || 'Grounded')}"></div>
        </div>
        <label>DM Campaign Notes &amp; Active Threads</label>
        <textarea id="dm-notes">${esc(dm.notes || '')}</textarea>
        <button type="submit" class="action">Save DM Director State</button>
        <span id="dm-msg" style="margin-left:12px" class="muted small"></span>
      </form>
    </div>
    <div class="grid">
      <div class="card"><h3>Player Legend</h3>
        <p>Renown: <b>${esc(legend.renown_tier || legend.reputation || 'Unknown Outlander')}</b>${legend.epithet ? ' - "' + esc(legend.epithet) + '"' : ''}</p>
        <ul class="tight">${li(deeds, 'No legendary deeds recorded yet.')}</ul></div>
      <div class="card"><h3>World Chronicle</h3><ul class="tight">${chron}</ul></div>
    </div>
    <div class="card"><h3>Organic Quests (${(d.organic_quests || []).length})</h3><ul class="tight">${quests}</ul></div>
    <details class="card"><summary style="cursor:pointer; color:var(--gold)">Morrowind.esm factions and ranks (${(d.factions || []).length})</summary><ul class="tight">${facs}</ul></details>
  `;
}

async function saveDMState(ev, wid) {
  ev.preventDefault();
  const msg = document.getElementById('dm-msg');
  try {
    await post('/api/dm', {
      world_id: wid,
      archetype: document.getElementById('dm-archetype').value,
      mood: document.getElementById('dm-mood').value,
      notes: document.getElementById('dm-notes').value
    });
    msg.textContent = 'DM Director updated'; msg.className = 'ok small';
    delete ev.target.dataset.dirty;
  } catch (e) { msg.textContent = 'Not saved: ' + e.message; msg.className = 'err small'; }
}

// ---- Health check ----
async function loadHealth() {
  const btn = document.getElementById('health-run');
  const out = document.getElementById('health-content');
  btn.disabled = true; btn.textContent = 'Checking...';
  try {
    const d = await api('/api/health');
    const t = d.totals || {};
    const findings = (d.findings || []).map(f => `<div class="finding ${esc(f.level)}"><b>${esc(f.level.toUpperCase())}</b> ${esc(f.text)}<div class="muted small mono">${esc(f.world_id)}</div></div>`).join('');
    out.innerHTML = `
      <p class="${d.ok ? 'ok' : 'err'}"><b>${d.ok ? 'All saves and sessions are healthy.' : 'Problems found - see below.'}</b> <span class="muted small">Checked ${esc(when(d.checked_at))}</span></p>
      <div class="grid">
        <div class="card"><div class="stat">${esc(t.saves ?? 0)}</div>saves</div>
        <div class="card"><div class="stat">${esc(t.sessions ?? 0)}</div>sessions</div>
        <div class="card"><div class="stat">${esc(t.memories ?? 0)}</div>NPC memory records</div>
        <div class="card"><div class="stat ${t.damaged ? 'err' : ''}">${esc(t.damaged ?? 0)}</div>damaged databases</div>
      </div>
      ${findings || '<p class="muted">No warnings.</p>'}`;
  } catch (e) { fail('health-content', e); }
  btn.disabled = false; btn.textContent = 'Run health check again';
}

// ---- Settings ----
let settingsMeta = {};

function renderSettingField(k, value) {
  const m = settingsMeta[k] || {};
  const label = m.label ? `${esc(m.label)} <span style="color:var(--muted); font-size:11px">${esc(k)}</span>` : esc(k);
  const help = m.help ? `<div style="color:var(--muted); font-size:12px; margin-top:4px">${esc(m.help)}</div>` : '';
  const v = String(value ?? '');
  if (m.kind === 'bool') {
    const checked = v.toLowerCase() === String(m.on || 'true').toLowerCase() ? 'checked' : '';
    return `<div><label>${label}</label>
      <label class="switch"><input type="checkbox" data-key="${esc(k)}" data-on="${esc(m.on || 'true')}" data-off="${esc(m.off || 'false')}" ${checked}>
      <span>${checked ? 'On' : 'Off'}</span></label>${help}</div>`;
  }
  if (m.kind === 'choice') {
    const opts = (m.options || []).map(o => `<option value="${esc(o)}" ${o === v ? 'selected' : ''}>${esc(o)}</option>`).join('');
    return `<div><label>${label}</label><select data-key="${esc(k)}">${opts}</select>${help}</div>`;
  }
  return `<div><label>${label}</label><input data-key="${esc(k)}" value="${esc(v)}">${help}</div>`;
}

async function loadSettings() {
  let d;
  try { d = await api('/api/settings'); } catch (e) { fail('settings-fields', e); return; }
  const s = d.settings || {};
  settingsMeta = d.meta || {};
  document.getElementById('settings-fields').innerHTML = Object.keys(s).map(k => renderSettingField(k, s[k])).join('');
  delete document.getElementById('settings-form').dataset.dirty;
  document.querySelectorAll('#settings-fields input[type=checkbox]').forEach(cb => {
    cb.addEventListener('change', () => {
      cb.nextElementSibling.textContent = cb.checked ? 'On' : 'Off';
      document.getElementById('settings-form').dataset.dirty = '1';
    });
  });
}

async function saveSettings(ev) {
  ev.preventDefault();
  const payload = {};
  document.querySelectorAll('#settings-fields [data-key]').forEach(el => {
    if (el.type === 'checkbox') payload[el.dataset.key] = el.checked ? el.dataset.on : el.dataset.off;
    else payload[el.dataset.key] = el.value;
  });
  const msg = document.getElementById('settings-msg');
  try {
    await post('/api/settings', payload);
    msg.textContent = 'Saved. Changes apply in game within a few seconds.'; msg.className = 'ok';
    delete document.getElementById('settings-form').dataset.dirty;
  } catch (e) { msg.textContent = 'Not saved: ' + e.message; msg.className = 'err'; }
}

// ---- Diagnostics ----
async function loadDiagnostics() {
  let d;
  try { d = await api('/api/diagnostics'); } catch (e) { fail('diag-content', e); return; }
  document.getElementById('diag-content').innerHTML = `
    <h3>Recent Errors &amp; Warnings</h3>
    <pre>${esc((d.recent_errors || []).join('\\n') || 'No recent errors.')}</pre>
    <h3>daemon_debug.log (tail)</h3>
    <pre>${esc((d.daemon_log || []).join('\\n'))}</pre>
    <h3>supervisor_debug.log (tail)</h3>
    <pre>${esc((d.supervisor_log || []).join('\\n'))}</pre>
  `;
}

// ---- Heartbeat: live data every 4 s, service probe every 30 s, reconnect when Sentient comes back. ----
let beats = 0;
setInterval(() => {
  if (document.hidden) return;
  beats += 1;
  if (currentTab === 'status') {
    loadStatus(beats % 8 === 0).catch(() => {});
  } else {
    api('/api/feed').then(() => {}, () => {});   // keeps the online/offline indicator honest on every tab
  }
}, 4000);

loadTimelines(true).then(() => {
  const start = (location.hash || '').slice(1);
  if (start && start !== 'status' && document.getElementById('tab-' + start)) showTab(start);
  else loadStatus(true);
});
</script>
</body>
</html>
"""


class WebControlPanelServer:
    """Threaded HTTP control panel server bound strictly to 127.0.0.1."""

    def __init__(self, root: str | Path | None = None, host: str = "127.0.0.1", port: int = 50008) -> None:
        if host not in ("127.0.0.1", "localhost"):
            raise ValueError("Web Control Panel must bind to 127.0.0.1 only")
        self.backend = ControlPanelBackend(root=root)
        self.host = "127.0.0.1"
        self._requested_port = int(port)
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        if self._httpd is not None:
            return int(self._httpd.server_address[1])
        return self._requested_port

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> str:
        if self._httpd is not None:
            return self.url

        backend = self.backend
        # The artwork route reads the player's own loose files and BSAs. It never
        # extracts or bundles Bethesda assets, and stays independent of /game-icon,
        # which continues serving the existing in-game item and skill icons.
        from .panel_art import PanelArt
        panel_art = PanelArt(backend.root)
        self._panel_art = panel_art

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return  # Keep the console clear of per-request lines.

            def _send_json(self, payload: Any, status: int = 200) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _send_html(self, html: str, status: int = 200) -> None:
                body = html.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(body)

            def _send_bytes(self, body: bytes, content_type: str) -> None:
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(body)

            def _send_json_gz(self, payload: Any) -> None:
                encodings = self.headers.get("Accept-Encoding", "").lower().split(",")
                gzip_ok = any(
                    parts[0].strip() == "gzip" and not any(
                        p.strip() in ("q=0", "q=0.0", "q=0.00", "q=0.000") for p in parts[1:]
                    )
                    for parts in (value.split(";") for value in encodings)
                )
                body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Vary", "Accept-Encoding")
                self.send_header("Cache-Control", "no-cache")
                if gzip_ok:
                    body = gzip.compress(body, compresslevel=5)
                    self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0:
                    return {}
                raw = self.rfile.read(length).decode("utf-8", errors="replace")
                data = json.loads(raw)
                return dict(data) if isinstance(data, Mapping) else {}

            def do_GET(self) -> None:
                if _npc_dm_web is not None and _npc_dm_web.handle(self, "GET"):  # npc-engine: the DM page
                    return
                parsed = urlparse(self.path)
                path = parsed.path.rstrip("/") or "/"
                qs = parse_qs(parsed.query)

                try:
                    if path == "/":
                        panel_file = Path(__file__).with_name("panel.html")
                        try:
                            panel = panel_file.read_text(encoding="utf-8")
                        except OSError:
                            self._send_html(_DASHBOARD_HTML)
                        else:
                            try:
                                version = (backend.root / "VERSION.txt").read_text(encoding="utf-8").strip()
                            except (OSError, UnicodeError):
                                version = ""
                            version = version.removeprefix("Sentient Morrowind ")
                            badge = f'<span class="ver">{escape(version)}</span>' if version else ""
                            self._send_html(panel.replace("<!-- RELEASE_BADGE -->", badge).replace(
                                "<!-- RELEASE_TITLE_VERSION -->", f" {escape(version)}" if version else ""
                            ))
                    elif path == "/classic":
                        self._send_html(_DASHBOARD_HTML)
                    elif path.startswith("/asset/"):
                        asset_key = unquote(path[len("/asset/"):]).strip("/")
                        if asset_key.lower().startswith("raw/textures/"):
                            palette = backend.live_map._land_palette()
                            read_texture = palette.textures.read if palette else None
                            png = backend._assets().png(asset_key, read_texture=read_texture)
                        else:
                            png = panel_art.png(asset_key)
                        if png is None:
                            self.send_response(404)
                            self.send_header("Content-Type", "image/png")
                            self.send_header("Content-Length", "0")
                            self.send_header("Cache-Control", "public, max-age=300")
                            self.send_header("X-Content-Type-Options", "nosniff")
                            self.end_headers()
                            return
                        self.send_response(200)
                        self.send_header("Content-Type", "image/png")
                        self.send_header("Content-Length", str(len(png)))
                        self.send_header("Cache-Control", "public, max-age=86400")
                        self.send_header("X-Content-Type-Options", "nosniff")
                        self.end_headers()
                        self.wfile.write(png)
                    elif path == "/api/status":
                        probe = (qs.get("probe") or ["0"])[0] == "1"
                        self._send_json(backend.get_status(probe_services=probe))
                    elif path == "/api/timelines":
                        self._send_json(backend.get_timelines())
                    elif path == "/api/memories":
                        wid = (qs.get("world_id") or [""])[0]
                        q = (qs.get("q") or [""])[0]
                        self._send_json(backend.get_memories(world_id=wid, query=q))
                    elif path == "/api/world":
                        wid = (qs.get("world_id") or [""])[0]
                        self._send_json(backend.get_world(world_id=wid))
                    elif path == "/api/settings":
                        self._send_json(backend.get_settings())
                    elif path == "/api/diagnostics":
                        self._send_json(backend.get_diagnostics())
                    elif path == "/api/feed":
                        self._send_json(backend.get_feed())
                    elif path == "/api/health":
                        self._send_json(backend.get_health())
                    elif path == "/api/character":
                        wid = (qs.get("world_id") or [""])[0]
                        self._send_json(backend.get_character(world_id=wid))
                    elif path == "/api/quests":
                        wid = (qs.get("world_id") or [""])[0]
                        self._send_json(backend.get_quests(world_id=wid))
                    elif path == "/api/map":
                        self._send_json(backend.get_map())
                    elif path == "/api/map/local":
                        self._send_json_gz(backend.get_map_local())
                    elif path == "/api/map/shapes":
                        requested = (qs.get("ids") or [""])[0].split(",")
                        ids = []
                        for value in requested:
                            value = value.strip()
                            if value.isascii() and value.isdigit() and len(value) <= 10:
                                ids.append(int(value))
                                if len(ids) == 2000:
                                    break
                        atlas = backend.live_map
                        self._send_json_gz(atlas.shapes(ids) if atlas.ready() else {
                            "shapes": {}, "pending": len(ids),
                        })
                    elif path == "/api/map/ground":
                        try:
                            gx = int((qs.get("x") or [""])[0])
                            gy = int((qs.get("y") or [""])[0])
                        except ValueError:
                            blob = None
                        else:
                            blob = backend.live_map.ground((qs.get("w") or [""])[0], gx, gy)
                        if blob is None:
                            self._send_json({"error": "Ground tile not found"}, status=404)
                        else:
                            self._send_bytes(blob, "application/octet-stream")
                    elif path == "/api/map/terrain":
                        atlas = backend.live_map
                        world_id = (qs.get("w") or [""])[0]
                        blob = atlas.terrain(world_id) if atlas.ready() else None
                        if blob is None:
                            self._send_json({"error": "Map not ready"}, status=404)
                        else:
                            self._send_bytes(blob, "application/octet-stream")
                    elif path == "/game-icon":
                        # Real icons and textures, read from the player's own game data.
                        png = backend.game_icon((qs.get("p") or [""])[0])
                        if not png:
                            self.send_response(404)
                            self.send_header("Content-Length", "0")
                            self.send_header("Cache-Control", "max-age=300")
                            self.end_headers()
                            return
                        self.send_response(200)
                        self.send_header("Content-Type", "image/png")
                        self.send_header("Content-Length", str(len(png)))
                        self.send_header("Cache-Control", "max-age=86400")
                        self.end_headers()
                        self.wfile.write(png)
                    else:
                        self._send_json({"error": "Not found"}, status=404)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=500)

            def do_POST(self) -> None:
                if _npc_dm_web is not None and _npc_dm_web.handle(self, "POST"):  # npc-engine: the DM page
                    return
                parsed = urlparse(self.path)
                path = parsed.path.rstrip("/")
                try:
                    body = self._read_json()
                    if path == "/api/timelines/restore":
                        res = backend.restore_timeline_branch(
                            world_id=str(body.get("world_id") or ""),
                            checkpoint_name=str(body.get("checkpoint_name") or ""),
                            timeline_id=str(body.get("timeline_id") or ""),
                            branch_id=str(body.get("branch_id") or ""),
                        )
                        self._send_json(res)
                    elif path == "/api/timelines/delete":
                        res = backend.delete_timeline_branch(
                            world_id=str(body.get("world_id") or ""),
                            timeline_id=str(body.get("timeline_id") or ""),
                        )
                        self._send_json(res)
                    elif path == "/api/memories/update":
                        res = backend.update_memory(
                            world_id=str(body.get("world_id") or ""),
                            npc_id=str(body.get("npc_id") or ""),
                            personality_summary=body.get("personality_summary"),
                            long_term_goals=body.get("long_term_goals"),
                            long_term_summary=body.get("long_term_summary"),
                            permanent_entries=body.get("permanent_entries"),
                        )
                        self._send_json(res)
                    elif path == "/api/quests/status":
                        res = backend.update_quest_status(
                            world_id=str(body.get("world_id") or ""),
                            quest_id=str(body.get("quest_id") or ""),
                            status=str(body.get("status") or ""),
                        )
                        self._send_json(res)
                    elif path == "/api/world/quest":
                        res = backend.create_organic_quest(
                            world_id=str(body.get("world_id") or ""),
                            quest_payload=body,
                        )
                        self._send_json(res)
                    elif path == "/api/dm":
                        res = backend.update_dm_state(
                            world_id=str(body.get("world_id") or ""),
                            archetype=body.get("archetype"),
                            mood=body.get("mood"),
                            notes=body.get("notes"),
                        )
                        self._send_json(res)
                    elif path == "/api/settings":
                        res = backend.update_settings(body)
                        self._send_json(res)
                    else:
                        self._send_json({"error": "Not found"}, status=404)
                except LookupError as exc:
                    self._send_json({"error": str(exc)}, status=404)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=400)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=500)

        self._httpd = ThreadingHTTPServer((self.host, self._requested_port), Handler)
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name="Sentient-WebControlPanel",
            daemon=True,
        )
        self._thread.start()
        return self.url

    def close(self) -> None:
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            finally:
                self._httpd = None
                self._thread = None


def start_web_control_panel(root: str | Path | None = None, port: int = 50008) -> WebControlPanelServer | None:
    """Start the 127.0.0.1 Web Control Panel on ``port`` (falling back to an ephemeral port if busy)."""
    for candidate_port in (port, 0):
        try:
            server = WebControlPanelServer(root=root, host="127.0.0.1", port=candidate_port)
            server.start()
            return server
        except OSError:
            continue
    return None
