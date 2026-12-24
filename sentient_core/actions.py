"""Pure, deterministic NPC action/item tag processing and regional cell rumors.

Replaces the legacy ``addon_manager.py`` + ``addons/morrowind_immersion_addon.py``
runtime hook registry without injecting prompt-bloating boilerplate into the
KV-cached system prompt.
"""
from __future__ import annotations

import csv
import os
import re
from pathlib import Path
from typing import Any

from .model_stream import parse_engine_action_tags


# --- LOCALIZED RUMORS ---
CELL_RUMORS: dict[str, list[str]] = {
    "seyda neen": [
        "Fargoth is looking for his missing ring. Some say the Seyda Neen guards took it, or he hid it near the lighthouse.",
        "Processus Vitellius, the Census and Excise tax collector, went missing recently. The locals are whispering about murder.",
        "Hrisskar Flat-Foot at the Arrille's Tradehouse is looking for someone to help him retrieve some hidden drakes.",
    ],
    "balmora": [
        "Caius Cosades lives in a small house near the eastern wall, but some say he's just an old sugar-tooth addict.",
        "The South Wall Cornerclub is the local hub for the Thieves Guild, and the Camonna Tong at the Council Club are looking for a fight.",
        "Larrius Varro at Fort Moonmoth is looking for a brave outlander to clean up some bad people in Balmora.",
    ],
    "vivec": [
        "The Ministry of Truth floats silently over the Temple Canton. The Ordinators watch everyone from beneath their golden masks.",
        "They say there are monsters or smugglers hiding in the canals under the Foreign Quarter and Arena cantons.",
        "Lord Vivec himself resides in his palace at the southern end of the city, but only the worthy may speak with him.",
    ],
    "sadrith mora": [
        "The Gateway Inn has been haunted by some strange conjured spirit, and the innkeeper is desperate for a spellwright to clean it up.",
        "Wolverine Hall is the Imperial stronghold here, but the Telvanni wizards look down on the Legion garrison.",
        "Master Neloth lives in the tower of Tel Naga, and his temper is as short as his spells are long.",
    ],
    "ald'ruhn": [
        "The Great House Redoran Council meets inside Under-Skar, a hollowed-out shell of a giant ancient Emperor Crab.",
        "The ashstorms blow hard against the city walls here, and the local temple is worried about Blight creatures attacking travelers.",
        "The Morag Tong guildhall is hidden somewhere in the underbelly of Ald'ruhn, executing legal honorable executions.",
    ],
}


QUEST_ITEM_BLACKLIST: set[str] = {
    # Main Quest Critical
    "bk_a1_1_caiuspackage", "bk_a1_1_directionscaiuscosades", "dwemer_puzzle_box",
    "misc_dwrv_ark_cube00", "skull_llevule", "bk_sharn_necromancynotes",
    "bk_huleeyanotes", "bk_mehraamunotes", "bk_hassournotes", "corprus weepings_unique",
    "misc_6th_ash_statue_01", "wraithguard", "misc_wraithguard_no_equip",
    "wraithguard_jury_rig", "keening", "sunder", "moon_and_star", "shadow_shield",
    "teeth_of_the_urshilaku", "madstone", "robe_hortator", "ring_hortator",
    "belt_hortator", "amulet_hortator",

    # Key Early & Side Quest Documents/Keys
    "bk_processus_tax", "note to hrisskar", "chargen captain's door",
    "chargen door key", "key_chargen_doors", "key_chargen_cabinet",
    "chargendoorjournal",

    # Major Artifacts & Sacred Relics
    "artifact_azura_star", "artifact_bittercup", "claymore_chrysamere",
    "katana_goldbrand_unique", "volendrung", "longsword_umbra_unique",
    "boots_apostle_unique", "boots_blind_unique", "boots_speed_unique",
    "cuirass_savior_unique", "ebon_plate_cuirass_unique", "cuirass_dragonbone_unique",
    "helm_oreyn_bearclaw_unique", "helm_clavicusvile", "shield_auriel",
    "shield_eleidon_unique", "shield_spellbreaker", "staff_magnus_unique",
    "staff_hasedoki_unique", "mace_molag_bal_unique", "mace_slurring_unique",
    "dagger_fang_unique", "bow_of_shadows", "ring_khajiit_unique",
    "ring_mentor_unique", "ring_wind_unique", "ring_vampiric_unique",
    "ring_phynaster_unique", "ring_warlock_unique", "ring_suran_unique",
    "ring_denstagmer_unique", "ring_marara", "ring_sheogorath",

    # Propylon Indices
    "index_valenvaryon", "index_falasmaryon", "index_tel_asur", "index_marandus",
    "index_indoranyon", "index_berandas", "index_telasero", "index_hhlormaren",
    "index_andalen", "index_rotheran",

    # Tribunal & Bloodmoon Critical
    "blade_nornal", "pyroil_tar", "karstaag_fang", "totem_claw",
}


_GIVE_TAG_PATTERN = r"GIVE_ITEM|GIVE|OFFER_ITEM"
_REQUEST_TAG_PATTERN = r"REQUEST_ITEM|REQUEST|TAKE_ITEM|DEMAND_ITEM"
_GIVE_TAG_RE = re.compile(r"\[\s*(?:" + _GIVE_TAG_PATTERN + r")\s*:\s*[^\]]*\]", re.IGNORECASE)
_REQUEST_TAG_RE = re.compile(r"\[\s*(?:" + _REQUEST_TAG_PATTERN + r")\s*:\s*[^\]]*\]", re.IGNORECASE)


def is_protected_quest_item(item_id: str) -> bool:
    """Return True if *item_id* is a protected main-quest item or major artifact."""
    if not item_id:
        return False
    item_lower = str(item_id).lower().strip()
    if item_lower in QUEST_ITEM_BLACKLIST:
        return True
    # Pattern-based protections for Morrowind quest prefixes
    if item_lower.startswith("bk_a1_") or item_lower.startswith("bk_a2_"):
        return True
    if item_lower.startswith("index_") or item_lower.startswith("key_chargen"):
        return True
    return False


def _normalize_item_id(item_id: str) -> str:
    clean = str(item_id).strip().strip("\"'").lower()
    if clean in ("gold", "drake", "drakes", "septim", "septims", "coin", "coins"):
        return "gold_001"
    return clean


def _parse_item_tags(tag_pattern: str, reply_text: str) -> list[tuple[str, int]]:
    """Parse ``[TAG: count item]``, ``[TAG: item, count]``, or ``[TAG: item]`` tags."""
    items: list[tuple[str, int]] = []
    raw_matches = re.findall(
        r"\[\s*(?:" + tag_pattern + r")\s*:\s*([^\]]+?)\s*\]",
        reply_text,
        re.IGNORECASE,
    )
    for raw_arg in raw_matches:
        arg = raw_arg.strip()
        if not arg:
            continue
        # Pattern 1: Count first: [TAG: 10 gold_001] or [TAG: 10, gold_001]
        m_count_first = re.match(r"^(\d+)[\s,:]+(.+)$", arg)
        if m_count_first:
            count = int(m_count_first.group(1))
            item_name = m_count_first.group(2)
        else:
            # Pattern 2: Item first: [TAG: item_id, count] / [TAG: item_id: count] / [TAG: item_id count] / [TAG: item_id]
            m_item_count = re.match(r"^(.+?)(?:\s*[,:]\s*|\s+)(\d+)$", arg)
            if m_item_count:
                item_name = m_item_count.group(1)
                count = int(m_item_count.group(2))
            else:
                item_name = arg
                count = 1
        norm_id = _normalize_item_id(item_name)
        if norm_id and count > 0 and not any(it[0] == norm_id for it in items):
            items.append((norm_id, count))
    return items


# --- ACTION VALIDATION (4.2) -------------------------------------------------
# The model picks spell and faction ids freely, and the game used to announce "Learned
# spell: X" / "Joined faction: X" even when X did not exist and nothing happened. Every
# action is now resolved against the game's own records before the engine sees it, and
# actions the speaker cannot plausibly take (inducting you into a faction they are not
# in, pardoning a bounty when they are not law or the Thieves Guild) are dropped.

def _data_dir() -> Path:
    root = os.environ.get("SENTIENT_GAME_ROOT")
    if root:
        return Path(root).resolve() / "data"
    return Path(__file__).resolve().parents[3] / "data"
_LOOKUPS: dict[str, tuple[dict[str, str], dict[str, str], dict[str, str]]] = {}

# MWSE skill index order (tes3.skill) with OpenMW skill ids and display names.
VANILLA_SKILLS: list[tuple[str, str]] = [
    ("block", "Block"), ("armorer", "Armorer"), ("mediumarmor", "Medium Armor"), ("heavyarmor", "Heavy Armor"),
    ("bluntweapon", "Blunt Weapon"), ("longblade", "Long Blade"), ("axe", "Axe"), ("spear", "Spear"),
    ("athletics", "Athletics"), ("enchant", "Enchant"), ("destruction", "Destruction"), ("alteration", "Alteration"),
    ("illusion", "Illusion"), ("conjuration", "Conjuration"), ("mysticism", "Mysticism"), ("restoration", "Restoration"),
    ("alchemy", "Alchemy"), ("unarmored", "Unarmored"), ("security", "Security"), ("sneak", "Sneak"),
    ("acrobatics", "Acrobatics"), ("lightarmor", "Light Armor"), ("shortblade", "Short Blade"), ("marksman", "Marksman"),
    ("mercantile", "Mercantile"), ("speechcraft", "Speechcraft"), ("handtohand", "Hand-to-Hand"),
]
_HEALER_HINTS = ("healer", "priest", "apothecary", "alchemist", "monk", "pilgrim", "mage", "sorcerer", "temple", "imperial cult")
_LAW_HINTS = ("guard", "imperial legion", "legion", "ordinator", "buoyant armiger", "thieves guild")


def _norm(text: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower().replace("the ", ""))


def _lookup(kind: str) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """(by normalized id, by normalized name, display name by id) from data/esm_*.csv."""
    if kind in _LOOKUPS:
        return _LOOKUPS[kind]
    by_id: dict[str, str] = {}
    by_name: dict[str, str] = {}
    display: dict[str, str] = {}
    path = _data_dir() / ("esm_spells_magic.csv" if kind == "spell" else "esm_factions.csv")
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for row in csv.DictReader(fh):
                if kind == "spell":
                    if str(row.get("record_type") or "").upper() != "SPEL":
                        continue
                    rid, name = row.get("id") or "", row.get("name") or ""
                else:
                    rid, name = row.get("faction_id") or "", row.get("display_name") or ""
                if rid:
                    by_id.setdefault(_norm(rid), rid)
                    display[rid] = name or rid
                if name:
                    by_name.setdefault(_norm(name), rid)
    except OSError as exc:
        raise ValueError(f"{kind} records unavailable: {path.name}: {exc}") from exc
    if not by_id:
        raise ValueError(f"{kind} records unavailable: {path.name} contains no valid IDs")
    _LOOKUPS[kind] = (by_id, by_name, display)
    return _LOOKUPS[kind]


def _resolve(kind: str, value: Any) -> tuple[str, str] | None:
    by_id, by_name, display = _lookup(kind)
    key = _norm(value)
    if not key:
        return None
    rid = by_id.get(key) or by_name.get(key)
    return (rid, display.get(rid, rid)) if rid else None


def resolve_skill(value: Any) -> tuple[int, str, str] | None:
    key = _norm(value).replace("weapon", "weapon")
    for idx, (sid, name) in enumerate(VANILLA_SKILLS):
        if key in (sid, _norm(name)):
            return idx, sid, name
    return None


def _speaker_traits(speaker: Any) -> str:
    if not isinstance(speaker, dict):
        return ""
    parts = [speaker.get("class"), speaker.get("faction"), speaker.get("name")]
    for fac in speaker.get("factions") or []:
        parts.append(fac.get("name") if isinstance(fac, dict) else fac)
    stats = speaker.get("stats") if isinstance(speaker.get("stats"), dict) else {}
    parts.append(stats.get("class"))
    return " ".join(str(p) for p in parts if p).lower()


def _speaker_factions(speaker: Any) -> set[str]:
    out: set[str] = set()
    if not isinstance(speaker, dict):
        return out
    raw = [speaker.get("faction")] + list(speaker.get("factions") or [])
    for fac in raw:
        if isinstance(fac, dict):
            fac = fac.get("id") or fac.get("name")
        name = re.sub(r"\s*\(.*\)\s*$", "", str(fac or "")).strip()
        if name and name.lower() != "none":
            out.add(_norm(name))
    return out


def validate_engine_actions(
    actions: list[dict[str, Any]],
    speaker: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Resolve ids against the game's records and drop actions the speaker cannot take.

    Returns ``(kept_actions, reasons_for_dropped)``.
    """
    kept: list[dict[str, Any]] = []
    dropped: list[str] = []
    traits = _speaker_traits(speaker)
    member_of = _speaker_factions(speaker)
    for act in actions or []:
        if not isinstance(act, dict):
            continue
        kind = str(act.get("action") or "").lower()
        act = dict(act)
        if kind == "teach_spell":
            try:
                hit = _resolve("spell", act.get("spell_id"))
            except ValueError as exc:
                dropped.append(f"{kind}: {exc}")
                continue
            if not hit:
                dropped.append(f"teach_spell: no spell '{act.get('spell_id')}' in the game")
                continue
            act["spell_id"], act["spell_name"] = hit[0], hit[1]
        elif kind in ("faction_join", "faction_promote"):
            try:
                hit = _resolve("faction", act.get("faction_id"))
            except ValueError as exc:
                dropped.append(f"{kind}: {exc}")
                continue
            if not hit:
                dropped.append(f"{kind}: no faction '{act.get('faction_id')}' in the game")
                continue
            if member_of and _norm(hit[0]) not in member_of and _norm(hit[1]) not in member_of:
                dropped.append(f"{kind}: the speaker is not in {hit[1]}")
                continue
            act["faction_id"], act["faction_name"] = hit[0], hit[1]
        elif kind == "train_skill":
            hit = resolve_skill(act.get("skill"))
            if not hit:
                dropped.append(f"train_skill: no skill '{act.get('skill')}'")
                continue
            act["skill_index"], act["skill"], act["skill_name"] = hit
        elif kind == "pardon":
            if speaker is not None and not any(h in traits for h in _LAW_HINTS):
                dropped.append("pardon: only the law (or the Thieves Guild) can clear a bounty")
                continue
        elif kind == "heal":
            if speaker is not None and traits and not any(h in traits for h in _HEALER_HINTS):
                dropped.append("heal: the speaker is not a healer")
                continue
        kept.append(act)
    return kept, dropped


def process_npc_action_tags(
    reply_text: str,
    npc_name: str = "",
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract item transfer tags and single-pass engine action tags from *reply_text*.

    Returns ``(cleaned_reply, engine_actions, requested_items, offered_items)``.
    Protected quest items and major artifacts are blocked and logged.
    """
    if not reply_text:
        return "", [], [], []

    cleaned = str(reply_text)
    speaker = npc_name or "NPC"

    offered_items: list[dict[str, Any]] = []
    parsed_give = _parse_item_tags(_GIVE_TAG_PATTERN, cleaned)
    for item_id, count in parsed_give:
        if is_protected_quest_item(item_id):
            print(
                f"[AI CORE SECURITY] Blocked attempt by {speaker} to give "
                f"protected quest item/artifact: {item_id}"
            )
            continue
        offered_items.append({"id": item_id, "count": count})
    cleaned = _GIVE_TAG_RE.sub("", cleaned).strip()

    requested_items: list[dict[str, Any]] = []
    parsed_request = _parse_item_tags(_REQUEST_TAG_PATTERN, cleaned)
    for item_id, count in parsed_request:
        if is_protected_quest_item(item_id):
            print(
                f"[AI CORE SECURITY] Blocked attempt by {speaker} to request "
                f"protected quest item/artifact: {item_id}"
            )
            continue
        requested_items.append({"id": item_id, "count": count})
    cleaned = _REQUEST_TAG_RE.sub("", cleaned).strip()

    cleaned, engine_actions = parse_engine_action_tags(cleaned)
    if engine_actions:
        print(f"[AI CORE ACTION TAGS] Extracted single-pass engine actions for {speaker}: {engine_actions}")

    return cleaned, engine_actions, requested_items, offered_items
