"""Elder Scrolls / Morrowind Lore Name Database & Procedural Generator.

Zero-token, standard-library-only (<1ms) identity generator for generic NPCs
and non-humanoid actors across both MWSE and OpenMW.

Key guarantees:
- Canon Exclusion Set lazily loaded from ``data/esm_npcs.csv`` (with fallback
  to ``data/esm_npc_canon.json`` and iconic TES III baseline) so generated
  names NEVER collide with real Morrowind.esm characters.
- Massive curated race + gender databases covering all 10 playable TES III
  races plus 6 non-humanoid categories (used strictly for non-humanoids).
- Procedural Tamrielic syllable generator fallback so exhausted pools NEVER
  degrade to ``"Name 2"``, ``"Name 3"`` suffixes.
- Clean generic detection, MWSE instance-number stripping, OpenMW per-instance
  entity keying, and ``"<Name> (<Role>)"`` display formatting.
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
import re
import threading
from pathlib import Path
from typing import Iterable


# ── Normalization & generic-actor detection ───────────────────────────────────

_INSTANCE_SUFFIX_RE = re.compile(r"(?:\s+#?\d+|#\d+)\s*$")
_TRAILING_ROLE_PAREN_RE = re.compile(r"\s*\([^()]+\)\s*$")
_NON_ALPHA_RE = re.compile(r"[^a-z]")

_GENERIC_ROLE_SUFFIXES = (
    " guard",
    " guardsman",
    " ordinator",
    " armiger",
    " legionnaire",
    " watchman",
    " sentry",
    " soldier",
    " patrol",
    " bandit",
    " smuggler",
    " pirate",
    " raider",
    " marauder",
    " outlaw",
    " brigand",
    " assassin",
    " mercenary",
    " sellsword",
    " cultist",
    " necromancer",
    " acolyte",
    " worshipper",
    " slave",
    " servant",
    " prisoner",
    " miner",
    " farmer",
    " fisherman",
    " hunter",
    " sailor",
    " pilgrim",
    " trader",
    " merchant",
    " beggar",
    " dreamer",
    " sleeper",
    " thug",
    " berserker",
    " reaver",
    " vampire",
    " battlemage",
    " commoner",
    " citizen",
    " villager",
    " laborer",
    " worker",
    " pauper",
    " archer",
    " scout",
    " warrior",
    " mage",
    " sorcerer",
    " warlock",
    " healer",
    " priest",
    " monk",
)

GENERIC_ACTOR_NAMES: frozenset[str] = frozenset({
    # Core Morrowind guards, law, and military
    "guard",
    "imperialguard",
    "redoranguard",
    "hlaaluguard",
    "telvanniguard",
    "dukesguard",
    "royalguard",
    "eliteguard",
    "companyguard",
    "guardcaptain",
    "ordinator",
    "highordinator",
    "ordinatorguard",
    "buoyantarmiger",
    "armiger",
    "skaalhonorguard",
    "hlaalusharpshooterguard",
    "sharpshooterredoranguard",
    "dreamerguard",
    "soldier",
    "legionnaire",
    "imperiallegionnaire",
    "watchman",
    "sentry",
    "bodyguard",
    # Civilians, townsfolk, and trades
    "citizen",
    "commoner",
    "pauper",
    "noble",
    "merchant",
    "trader",
    "shopkeeper",
    "smith",
    "blacksmith",
    "armorer",
    "clothier",
    "alchemist",
    "enchanter",
    "publican",
    "innkeeper",
    "tavernkeeper",
    "farmer",
    "worker",
    "thirskworker",
    "miner",
    "eggminer",
    "fisherman",
    "sailor",
    "hunter",
    "skaalhunter",
    "skaaltracker",
    "scout",
    "pilgrim",
    "traveler",
    "traveller",
    "prisoner",
    "slave",
    "servant",
    "beggar",
    "villager",
    "peasant",
    "laborer",
    "caravaner",
    "shipmaster",
    "gondolier",
    "savant",
    "bookseller",
    "pawnbroker",
    "apothecary",
    "courier",
    "messenger",
    "innocent",
    "femaleimperialinnocent",
    "femalenordinnocent",
    "cattle",
    # Temple, mages, and factions
    "acolyte",
    "priest",
    "monk",
    "healer",
    "mage",
    "witchhunter",
    "battlemage",
    "spellsword",
    "sorcerer",
    "warlock",
    "necromancer",
    "roguenecromancer",
    "necromancersapprentice",
    "worshipper",
    "ashlander",
    "herder",
    "mabrigash",
    # Underworld, hostile, and faction generic titles
    "bandit",
    "smuggler",
    "shadysmuggler",
    "smugglerboss",
    "thief",
    "rogue",
    "assassin",
    "marauder",
    "raider",
    "brigand",
    "outlaw",
    "pirate",
    "mercenary",
    "sellsword",
    "cultist",
    "dreamer",
    "dreamerprophet",
    "dreamerworker",
    "sleeper",
    "darkbrotherhoodassassin",
    "darkbrotherhoodapprentice",
    "darkbrotherhoodjourneyman",
    "darkbrotherhoodoperator",
    "darkbrotherhoodpunisher",
    "camonnatong",
    "camonnatongthug",
    "moragtong",
    "moragtongassassin",
    "berserker",
    "berserkerdenmother",
    "reaver",
    "frysehag",
    "vampire",
    "werewolf",
    "wanderinglunatic",
    "confusedlunatic",
    "gibberinglunatic",
    "insanewanderer",
    # Non-humanoid generic categories
    "creature",
    "ghost",
    "undead",
    "robot",
    "construct",
    "automaton",
    "daedra",
    # Morrowind / Tribunal / Bloodmoon generic creatures & monsters
    "alit",
    "ancestorghost",
    "ancestorguardian",
    "ascendedsleeper",
    "ashghoul",
    "ashslave",
    "ashzombie",
    "atronach",
    "bear",
    "bettynetch",
    "bonelord",
    "bonewalker",
    "bonewolf",
    "bristleback",
    "bullnetch",
    "centurion",
    "centurionarcher",
    "centurionsphere",
    "centurionspider",
    "clannfear",
    "cliffracer",
    "corprusstalker",
    "daedroth",
    "draugr",
    "dremora",
    "dremoralord",
    "dreugh",
    "dreughwarlord",
    "durzog",
    "dwarvenspectre",
    "fabricant",
    "flameatronach",
    "frostatronach",
    "gatewayhaunt",
    "goblin",
    "goblinbruiser",
    "goblinfotsoldier",
    "goblinfootsoldier",
    "goblinhandler",
    "goblinofficer",
    "goldensaint",
    "grahl",
    "grizzlybear",
    "guar",
    "horker",
    "hulkingfabricant",
    "hunger",
    "kagouti",
    "kwamaforager",
    "kwamaqueen",
    "kwamawarrior",
    "kwamaworker",
    "lamecorprus",
    "lich",
    "mudcrab",
    "netch",
    "nixhound",
    "ogrim",
    "ogrimtitan",
    "packguar",
    "packrat",
    "profaneacolyte",
    "rat",
    "riekling",
    "rieklingboarmaster",
    "rieklingraider",
    "scamp",
    "scrib",
    "shalk",
    "shockcenturion",
    "siltstrider",
    "skeleton",
    "skeletonarcher",
    "skeletonberserker",
    "skeletonchampion",
    "skeletonpirate",
    "skeletonpiratecaptain",
    "skeletonwarrior",
    "skeletonwarwizard",
    "slaughterfish",
    "spherecenturion",
    "spidercenturion",
    "spiritbear",
    "spriggan",
    "steamcenturion",
    "steamguardian",
    "stormatronach",
    "tuskedbristleback",
    "verminousfabricant",
    "werewolfinnocent",
    "wingedtwilight",
    "wolf",
    "wormlord",
})

# Named unique canon creatures/gods/bosses/pets from Morrowind/Tribunal/Bloodmoon.
# Protected BEFORE db_count > 1 so multi-record uniques (e.g. Dagoth Ur, Almalexia,
# Hircine, Ettiene of Glenmoril Wyrd) are NEVER treated as generic spawns.
_UNIQUE_CANON_CREATURE_NAMES: frozenset[str] = frozenset({
    "almalexia",
    "anhaedra",
    "barilzar",
    "beldoh the undying",
    "corky",
    "creeper",
    "dagoth ur",
    "dahrk mezalf",
    "draugr lord aesliip",
    "dulk",
    "ettiene of glenmoril wyrd",
    "gedna relvel",
    "ghost of galos heleran",
    "heart of lorkhan",
    "hircine",
    "hircine's aspect of guile",
    "hircine's aspect of speed",
    "hircine's aspect of strength",
    "hrelvesuu",
    "imperfect",
    "kanit ashurnisammis",
    "karstaag",
    "khash-ti dhrur",
    "krazzt",
    "krish",
    "lord dregas volar",
    "lustidrike",
    "mansilamat vabdas",
    "menta na",
    "molag grunda",
    "nomeg gwai",
    "old blue fin",
    "radac stungnthumz",
    "rollie the guar",
    "staada",
    "tarvyn's guar",
    "the good beast",
    "the swimmer",
    "the udyrfrykte",
    "the white guar",
    "vaba-amus",
    "valbrandr draugr",
    "variner's ghost",
    "vivec",
    "warchief durgoc",
    "warchief kurog",
    "wraith of sul-senipul",
    "yagrum bagarn",
})

# Modifier prefixes commonly prepended to generic creature names across vanilla ESMs & mods.
_CREATURE_MODIFIER_PREFIXES: tuple[str, ...] = (
    "advanced ",
    "blighted ",
    "caenlorn ",
    "cave ",
    "crippled ",
    "deadly ",
    "dire ",
    "diseased ",
    "fearsome ",
    "game ",
    "giant ",
    "greater ",
    "hive ",
    "infected ",
    "lesser ",
    "lightkeeper ",
    "mating ",
    "pack ",
    "plague ",
    "small ",
    "snow ",
    "spirit ",
    "telvanni sewer ",
    "tusked ",
    "war ",
    "wild ",
)

# Exact species / creature category terms eligible for prefix-modified generic creature matching.
_GENERIC_CREATURE_SPECIES: frozenset[str] = frozenset({
    "alit",
    "ancestorghost",
    "ancestorguardian",
    "ascendedsleeper",
    "ashghoul",
    "ashslave",
    "ashzombie",
    "atronach",
    "bear",
    "bettynetch",
    "bonelord",
    "bonewalker",
    "bonewolf",
    "bristleback",
    "bullnetch",
    "centurion",
    "centurionarcher",
    "centurionsphere",
    "centurionspider",
    "clannfear",
    "cliffracer",
    "corprusstalker",
    "daedroth",
    "draugr",
    "dremora",
    "dremoralord",
    "dreugh",
    "dreughwarlord",
    "durzog",
    "dwarvenspectre",
    "fabricant",
    "flameatronach",
    "frostatronach",
    "goblin",
    "goblinbruiser",
    "goblinfootsoldier",
    "goblinhandler",
    "goblinofficer",
    "goldensaint",
    "grahl",
    "grizzlybear",
    "guar",
    "horker",
    "hulkingfabricant",
    "hunger",
    "kagouti",
    "kwamaforager",
    "kwamaqueen",
    "kwamawarrior",
    "kwamaworker",
    "lamecorprus",
    "lich",
    "mudcrab",
    "netch",
    "nixhound",
    "ogrim",
    "ogrimtitan",
    "rat",
    "riekling",
    "rieklingboarmaster",
    "rieklingraider",
    "scamp",
    "scrib",
    "shalk",
    "shockcenturion",
    "siltstrider",
    "skeleton",
    "skeletonarcher",
    "skeletonberserker",
    "skeletonchampion",
    "skeletonpirate",
    "skeletonpiratecaptain",
    "skeletonwarrior",
    "skeletonwarwizard",
    "slaughterfish",
    "spherecenturion",
    "spidercenturion",
    "spriggan",
    "steamcenturion",
    "steamguardian",
    "stormatronach",
    "verminousfabricant",
    "werewolf",
    "werewolfinnocent",
    "wingedtwilight",
    "wolf",
    "wormlord",
})

_CREATURE_CATEGORY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "ghost",
        re.compile(
            r"\b(?:ghost|spectre|specter|wraith|haunt|spirit|phantom|shade|banshee|poltergeist|wisp|wispmother|ancestor\s+guardian|dwarven\s+ghost|ancestor_ghost|ancestor_guardian)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "robot",
        re.compile(
            r"\b(?:centurion|fabricant|steam\s+guardian|automaton|construct|clockwork|imperfect|golem|colossus|animunculi|battlebot|bbot\d*)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "undead",
        re.compile(
            r"\b(?:skeleton|skeletal|bonelord|bonewalker|bonewolf|lich|draugr|ash\s+zombie|ash\s+ghoul|ash\s+slave|ash_zombie|ash_ghoul|ash_slave|corprus|vampire|zombie|ghoul|mummy|revenant|thrall|worm\s+lord|profane\s+acolyte|undead)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "daedra",
        re.compile(
            r"\b(?:scamp|clannfear|daedroth|dremora|golden\s+saint|winged\s+twilight|hunger|ogrim|atronach|ascended\s+sleeper|ascended_sleeper|xivilai|seducer|vermai|auroran|daedra|hircine)\b",
            re.IGNORECASE,
        ),
    ),
)

# Broad Tamrielic / fantasy creature species terms used ONLY when the game engine
# confirms entity_type == "Creature" so custom/modded monsters (Tamriel Rebuilt,
# Project Cyrodiil, Skyrim: Home of the Nords, OAAB, creature packs) are picked up
# automatically without ever touching named humanoid NPCs or named unique bosses.
_MODDED_CREATURE_WORD_RE = re.compile(
    r"\b(?:"
    r"alit|ancestor|animunculi|atronach|auroran|automaton|abomination|alligator|"
    r"banshee|basilisk|bat|bear|beast|beetle|bird|boar|bonelord|bonewalker|bonewolf|bristleback|"
    r"cat|centaur|centurion|cephalomer|chaurus|chimera|clannfear|cockatrice|colossus|construct|"
    r"corprus|crab|crawler|creature|croc|crocodile|crow|cyclops|"
    r"daedra|daedroth|deer|demon|dog|dragon|drake|draugr|dremora|dreugh|durzog|"
    r"elk|fabricant|falmer|familiar|fiend|fish|frog|"
    r"gargoyle|ghost|ghoul|giant|goblin|golem|grahl|griffin|guar|"
    r"hagraven|harpy|haunt|hawk|horker|horror|hound|hunger|hydra|"
    r"imp|kagouti|kwama|lamia|lich|lion|lizard|lurker|"
    r"mammoth|manticore|minotaur|monster|moth|mudcrab|mummy|mutant|"
    r"netch|nix|nymph|ogre|ogrim|ooze|ornada|owl|"
    r"panther|parastylus|phantom|poltergeist|prowler|"
    r"racer|rat|raven|revenant|riekling|"
    r"saint|satyr|scamp|scorpion|scrib|seducer|serpent|shade|shalk|shark|"
    r"skeletal|skeleton|slaughterfish|sleeper|slime|sload|snake|spawn|specter|spectre|"
    r"spider|spirit|spriggan|stag|stalker|strider|summon|"
    r"thrall|toad|troll|twilight|undead|vampire|velk|vermai|viper|"
    r"wamasu|welwa|werewolf|wisp|wispmother|wolf|worm|wraith|wyvern|xivilai|zombie"
    r")\b",
    re.IGNORECASE,
)

# Iconic TES III canon names excluded even when data files are unavailable.
_BASELINE_CANON_EXCLUDED: frozenset[str] = frozenset({
    "fargoth",
    "caius cosades",
    "divayth fyr",
    "arrille",
    "jiub",
    "socucius ergalla",
    "sellus gravius",
    "crassius curio",
    "vivec",
    "almalexia",
    "sotha sil",
    "dagoth ur",
    "barenziah",
    "helseth",
    "m'aiq",
    "m'aiq the liar",
    "ra'virr",
    "ajira",
    "galbedir",
    "huleeya",
    "hasphat antabolis",
    "yagrum bagarn",
    "neloth",
    "aryon",
    "gothren",
    "therana",
    "dratha",
    "baladas demnevanni",
    "edwinna elbert",
    "ranis athrys",
    "skink-in-tree's-shade",
    "trebonius artorius",
    "percius mercius",
    "eydis fire-eye",
    "sjoring hard-heart",
    "gentleman jim stacey",
    "sugar-lips habasi",
    "aengoth the jeweler",
    "big helende",
    "ahnassi",
    "tarhiel",
    "gaenor",
    "umbra",
    "calvus horatius",
})


def strip_instance_number(name: str) -> str:
    """Strip trailing MWSE/OpenMW instance numbers (e.g. 'Guard 3' -> 'Guard')."""
    text = " ".join(str(name or "").strip().split())
    if not text:
        return ""
    cleaned = _INSTANCE_SUFFIX_RE.sub("", text).strip()
    return cleaned or text


def is_unique_canon_creature(name: str) -> bool:
    """Return True if *name* is a uniquely named canon creature/boss/pet."""
    cleaned = " ".join(strip_instance_number(name).casefold().split())
    if not cleaned:
        return False
    if cleaned in _UNIQUE_CANON_CREATURE_NAMES:
        return True
    if cleaned.startswith("dagoth ") and len(cleaned) > len("dagoth "):
        return True
    if cleaned.startswith(("ghost of ", "wraith of ", "hircine's ")):
        return True
    return False


def classify_creature_category(name_or_id: str, creature_type: str = "") -> str:
    """Map any vanilla or modded creature name/ID/creature_type to its naming pool.

    Returns one of ``'ghost'``, ``'undead'``, ``'robot'``, ``'daedra'``, or ``'creature'``.
    """
    probe = " ".join(str(name_or_id or "").replace("_", " ").replace("-", " ").split())
    if probe:
        for category, pattern in _CREATURE_CATEGORY_PATTERNS:
            if pattern.search(probe):
                return category
    ctype_low = str(creature_type or "").strip().lower()
    if "undead" in ctype_low or ctype_low == "2":
        return "undead"
    if "daedra" in ctype_low or ctype_low == "1":
        return "daedra"
    return "creature"


def _strip_role_suffix(name: str) -> str:
    """Remove a trailing ' (Role)' suffix when comparing base personal names."""
    text = str(name or "").strip()
    if not text:
        return ""
    return _TRAILING_ROLE_PAREN_RE.sub("", text).strip()


def _normalize_alpha(text: str) -> str:
    return _NON_ALPHA_RE.sub("", str(text or "").casefold())


def _smart_title(text: str) -> str:
    """Title-case a role string without corrupting apostrophes like Duke's."""
    cleaned = " ".join(str(text or "").strip().split())
    if not cleaned:
        return ""
    if any(ch.isupper() for ch in cleaned):
        return cleaned

    def _cap_token(token: str) -> str:
        if not token:
            return token
        parts = token.split("-")
        return "-".join((p[:1].upper() + p[1:]) if p else p for p in parts)

    return " ".join(_cap_token(tok) for tok in cleaned.split(" "))


def is_generic_actor_name(
    name: str,
    *,
    db_count: int = 0,
    entity_type: str = "",
    creature_type: str = "",
) -> bool:
    """Return True if *name* represents a generic NPC role or creature/monster species (vanilla or modded)."""
    raw = str(name or "").strip()
    if not raw:
        return False
    # Already-formatted display names like "Cassian Valerius (Guard)" are not raw generic titles.
    if _TRAILING_ROLE_PAREN_RE.search(raw):
        return False
    cleaned = strip_instance_number(raw)
    lowered = cleaned.casefold()
    # Never rename corpses or named unique canon creatures/bosses (even if db_count > 1,
    # e.g. Dagoth Ur, Almalexia, Hircine, Ettiene of Glenmoril Wyrd).
    if lowered.startswith("dead ") or lowered == "skeletal corpse":
        return False
    if is_unique_canon_creature(cleaned):
        return False
    if db_count > 1:
        return True
    norm = _normalize_alpha(cleaned)
    if norm in GENERIC_ACTOR_NAMES:
        return True
    if ":" in cleaned:
        category = cleaned.split(":", 1)[0].strip()
        if _normalize_alpha(category) in GENERIC_ACTOR_NAMES:
            return True
    if " the " not in lowered and " of " not in lowered and "'s " not in lowered:
        for suffix in _GENERIC_ROLE_SUFFIXES:
            if lowered.endswith(suffix):
                return True
    # Strip stacked creature modifiers ("Blighted Game Rat" -> "rat", "Advanced Steam Centurion" -> "steamcenturion")
    trimmed = lowered
    changed = True
    while changed:
        changed = False
        for prefix in _CREATURE_MODIFIER_PREFIXES:
            if trimmed.startswith(prefix):
                trimmed = trimmed[len(prefix):].strip()
                changed = True
                break
    if trimmed != lowered and _normalize_alpha(trimmed) in _GENERIC_CREATURE_SPECIES:
        return True
    # Modded creatures/monsters/undead/daedra/constructs confirmed as Creature by the game engine
    if "creature" in str(entity_type or "").strip().lower():
        # Preserve uniquely named modded pets/bosses ("Barenziah's Guar", "Malphas the Undying", "The Frost Terror")
        if (
            "'s " not in lowered
            and " the " not in lowered
            and " of " not in lowered
            and not lowered.startswith("the ")
        ):
            if _MODDED_CREATURE_WORD_RE.search(cleaned.replace("-", " ").replace("_", " ")):
                return True
            # Authoritative Undead/Daedra creature_type with a generic combat/rank suffix
            ctype_low = str(creature_type or "").strip().lower()
            if ctype_low in ("undead", "daedra", "1", "2") and any(
                lowered.endswith(sfx)
                for sfx in (" guardian", " sentinel", " warden", " brute", " grunt", " shaman", " knight", " champion", " lord")
            ):
                return True
    return False


def format_generic_display_name(
    custom_name: str,
    raw_base_name: str,
    role: str = "",
) -> str:
    """Format a generated personal name with its clean role in parentheses.

    Examples:
        ('Cassian Valerius', 'Guard 3') -> 'Cassian Valerius (Guard)'
        ('Darys Indoril', 'Ordinator 2') -> 'Darys Indoril (Ordinator)'
        ('Walks-in-Reeds', 'Slave') -> 'Walks-in-Reeds (Slave)'
    """
    personal = " ".join(str(custom_name or "").strip().split())
    if not personal:
        return strip_instance_number(raw_base_name) or str(raw_base_name or "").strip()
    if _TRAILING_ROLE_PAREN_RE.search(personal):
        return personal

    raw_clean = strip_instance_number(raw_base_name)
    if ":" in raw_clean:
        head, tail = [part.strip() for part in raw_clean.split(":", 1)]
        if _normalize_alpha(head) in GENERIC_ACTOR_NAMES:
            raw_clean = head
        elif tail:
            raw_clean = tail

    role_clean = strip_instance_number(role)
    chosen = raw_clean or role_clean
    if not chosen:
        return personal
    chosen_display = _smart_title(chosen)
    if not chosen_display or chosen_display.casefold() == personal.casefold():
        return personal
    return f"{personal} ({chosen_display})"


def canonical_generic_entity_key(
    entity_id: str,
    instance_id: str = "",
    *,
    is_generic: bool = False,
) -> str:
    """Return a per-instance storage key for generic actors (OpenMW & MWSE)."""
    eid = str(entity_id or "").strip()
    iid = str(instance_id or "").strip()
    if is_generic and eid and iid and "#" not in eid and eid.casefold() != iid.casefold():
        return f"{eid}#{iid}"
    return eid


# ── Lazy Canon Exclusion Set (data/esm_npcs.csv + esm_npc_canon.json) ─────────

_CANON_LOCK = threading.Lock()
_CANON_EXCLUDED_CACHE: frozenset[str] | None = None


def _candidate_data_dirs() -> tuple[Path, ...]:
    repo_data = Path(__file__).resolve().parent.parent / "data"
    cwd_data = Path.cwd() / "data"
    if cwd_data.resolve() == repo_data.resolve():
        return (repo_data,)
    return (repo_data, cwd_data)


def _load_canon_excluded_names() -> frozenset[str]:
    names: set[str] = set(_BASELINE_CANON_EXCLUDED) | set(_UNIQUE_CANON_CREATURE_NAMES)
    loaded_csv = False

    for data_dir in _candidate_data_dirs():
        csv_path = data_dir / "esm_npcs.csv"
        if csv_path.is_file():
            try:
                with csv_path.open("r", encoding="utf-8", errors="ignore", newline="") as handle:
                    for row in csv.DictReader(handle):
                        raw_name = " ".join(str(row.get("name") or "").strip().split())
                        if not raw_name or is_generic_actor_name(raw_name):
                            continue
                        names.add(raw_name.casefold())
                loaded_csv = True
                break
            except OSError:
                continue

    if not loaded_csv:
        for data_dir in _candidate_data_dirs():
            json_path = data_dir / "esm_npc_canon.json"
            if json_path.is_file():
                try:
                    payload = json.loads(json_path.read_text(encoding="utf-8", errors="ignore"))
                    if isinstance(payload, dict):
                        for entry in payload.values():
                            if not isinstance(entry, dict):
                                continue
                            raw_name = " ".join(str(entry.get("name") or "").strip().split())
                            if not raw_name or is_generic_actor_name(raw_name):
                                continue
                            names.add(raw_name.casefold())
                    break
                except (OSError, ValueError):
                    continue

    return frozenset(names)


def get_canon_excluded_names() -> frozenset[str]:
    """Lazily load and cache all canonical named Morrowind.esm NPC names."""
    global _CANON_EXCLUDED_CACHE
    cached = _CANON_EXCLUDED_CACHE
    if cached is not None:
        return cached
    with _CANON_LOCK:
        if _CANON_EXCLUDED_CACHE is None:
            _CANON_EXCLUDED_CACHE = _load_canon_excluded_names()
        return _CANON_EXCLUDED_CACHE


def is_canon_npc_name(name: str) -> bool:
    """Return True if *name* matches a canonical named Morrowind.esm NPC."""
    cleaned = " ".join(_strip_role_suffix(name).casefold().split())
    if not cleaned:
        return False
    return cleaned in get_canon_excluded_names()


# ── Race & gender normalization ───────────────────────────────────────────────

_RACE_ALIASES: dict[str, str] = {
    # 10 playable TES III races
    "dunmer": "dunmer",
    "darkelf": "dunmer",
    "ashlander": "dunmer",
    "imperial": "imperial",
    "cyrodiil": "imperial",
    "cyrodiilic": "imperial",
    "colovian": "imperial",
    "nibenese": "imperial",
    "nord": "nord",
    "nordic": "nord",
    "skaal": "nord",
    "altmer": "altmer",
    "highelf": "altmer",
    "bosmer": "bosmer",
    "woodelf": "bosmer",
    "breton": "breton",
    "reachman": "breton",
    "redguard": "redguard",
    "yokudan": "redguard",
    "orc": "orc",
    "orsimer": "orc",
    "orcs": "orc",
    "argonian": "argonian",
    "saxhleel": "argonian",
    "khajiit": "khajiit",
    "cathay": "khajiit",
    "suthay": "khajiit",
    "suthayraht": "khajiit",
    "ohmes": "khajiit",
    "ohmesraht": "khajiit",
    "dagi": "khajiit",
    "dagiraht": "khajiit",
    "pahmar": "khajiit",
    "senche": "khajiit",
    "alfiq": "khajiit",
    "maormer": "altmer",
    "ayleid": "altmer",
    "falmer": "altmer",
    "chimer": "dunmer",
    "dwemer": "dunmer",
    "tsaesci": "argonian",
    "atmoran": "nord",
    # Non-humanoid categories (ONLY used when actor race/type is actually non-humanoid)
    "creature": "creature",
    "beast": "creature",
    "animal": "creature",
    "monster": "creature",
    "guar": "creature",
    "kagouti": "creature",
    "alit": "creature",
    "nixhound": "creature",
    "cliffracer": "creature",
    "kwama": "creature",
    "netch": "creature",
    "shalk": "creature",
    "scrib": "creature",
    "mudcrab": "creature",
    "dreugh": "creature",
    "slaughterfish": "creature",
    "ghost": "ghost",
    "spirit": "ghost",
    "specter": "ghost",
    "spectre": "ghost",
    "wraith": "ghost",
    "phantom": "ghost",
    "ancestorghost": "ghost",
    "undead": "undead",
    "skeleton": "undead",
    "bonelord": "undead",
    "bonewalker": "undead",
    "lich": "undead",
    "draugr": "undead",
    "zombie": "undead",
    "robot": "robot",
    "automaton": "robot",
    "centurion": "robot",
    "animunculi": "robot",
    "fabricant": "robot",
    "dwemercenturion": "robot",
    "spidercenturion": "robot",
    "spherecenturion": "robot",
    "construct": "construct",
    "golem": "construct",
    "atronach": "construct",
    "daedra": "daedra",
    "daedroth": "daedra",
    "dremora": "daedra",
    "goldensaint": "daedra",
    "wingedtwilight": "daedra",
    "scamp": "daedra",
    "clannfear": "daedra",
    "ogrim": "daedra",
    "hunger": "daedra",
}

PLAYABLE_RACES: tuple[str, ...] = (
    "dunmer",
    "imperial",
    "nord",
    "altmer",
    "bosmer",
    "breton",
    "redguard",
    "orc",
    "argonian",
    "khajiit",
)

NON_HUMANOID_CATEGORIES: tuple[str, ...] = (
    "creature",
    "ghost",
    "undead",
    "robot",
    "construct",
    "daedra",
)


def normalize_race(race: str) -> str:
    """Map Morrowind / OpenMW / MWSE race names into a canonical generator key."""
    norm = _normalize_alpha(race)
    if not norm:
        return "dunmer"
    direct = _RACE_ALIASES.get(norm)
    if direct:
        return direct
    for alias, canonical in (
        ("darkelf", "dunmer"),
        ("highelf", "altmer"),
        ("woodelf", "bosmer"),
        ("imperial", "imperial"),
        ("redguard", "redguard"),
        ("argonian", "argonian"),
        ("khajiit", "khajiit"),
        ("breton", "breton"),
        ("orsimer", "orc"),
        ("dunmer", "dunmer"),
        ("altmer", "altmer"),
        ("bosmer", "bosmer"),
        ("nord", "nord"),
        ("automaton", "robot"),
        ("centurion", "robot"),
        ("construct", "construct"),
        ("atronach", "construct"),
        ("daedra", "daedra"),
        ("dremora", "daedra"),
        ("undead", "undead"),
        ("skeleton", "undead"),
        ("ghost", "ghost"),
        ("wraith", "ghost"),
        ("creature", "creature"),
    ):
        if alias in norm:
            return canonical
    return "dunmer"


def normalize_gender(gender: str) -> str:
    """Normalize gender input to 'male', 'female', or '' (unspecified)."""
    norm = _normalize_alpha(gender)
    if norm in {"m", "male", "man", "masculine"}:
        return "male"
    if norm in {"f", "female", "woman", "feminine"}:
        return "female"
    return ""


# ── Massive Curated Elder Scrolls / Morrowind Lore Name Database ──────────────

DUNMER_MALE_FIRST: tuple[str, ...] = (
    "Arvyn", "Darys", "Drelas", "Ralen", "Sovor", "Vevran", "Tervyn", "Bralen",
    "Fendryn", "Gavyn", "Hleran", "Lleris", "Mavos", "Nelyn", "Odris", "Relyn",
    "Saryn", "Thervam", "Uvenim", "Belvyn", "Dravos", "Elvas", "Foryn", "Galos",
    "Hlendis", "Ienas", "Jaren", "Keldryn", "Llavam", "Meral", "Naros", "Orvas",
    "Pevyn", "Rathis", "Seldryn", "Talen", "Ulvyn", "Bravos", "Darvyn", "Edris",
    "Gindas", "Morvyn", "Rethyn", "Voryn",
)

DUNMER_FEMALE_FIRST: tuple[str, ...] = (
    "Nerethi", "Vevrana", "Tolvise", "Alvura", "Bralyne", "Dralasa", "Edrisa", "Favena",
    "Golvyn", "Hlerisa", "Ilmeni", "Lleraya", "Marena", "Nelvyn", "Orvona", "Ralysa",
    "Seryne", "Thalysa", "Ulesa", "Velara", "Arvyna", "Beryna", "Darysa", "Elvysa",
    "Fendrysa", "Galyna", "Hlendra", "Ienasa", "Kelyna", "Llavysa", "Melvona", "Narysa",
    "Odrina", "Pevyna", "Rethysa", "Selvyna", "Talysa", "Ulvyna", "Valysa", "Voryna",
    "Brevona", "Dravysa", "Ferysa", "Morvyna",
)

DUNMER_SURNAMES: tuple[str, ...] = (
    "Sarethi", "Othril", "Indoril", "Andrano", "Sadri", "Arvel", "Rethandus", "Drenim",
    "Varys", "Gavyn", "Llervu", "Falas", "Nervion", "Morvayn", "Rethan", "Salen",
    "Ules", "Verenim", "Arys", "Baren", "Dralor", "Favel", "Girith", "Helvi",
    "Ienith", "Llethri", "Maren", "Norvayn", "Omayn", "Ramoran", "Sarys", "Therayn",
    "Uvirith", "Vando", "Daro", "Hlervu", "Sathis", "Velas", "Rethul", "Seran",
    "Tharys", "Vervyn", "Adren", "Beral", "Caren", "Hleran", "Othran", "Salvel",
    "Venim", "Varyon", "Telvayn", "Droran",
)

IMPERIAL_MALE_FIRST: tuple[str, ...] = (
    "Cassian", "Marcellus", "Lucan", "Quintus", "Marcus", "Gaius", "Lucius", "Titus",
    "Aulus", "Decimus", "Sextus", "Publius", "Cnaeus", "Servius", "Valerian", "Flavius",
    "Julian", "Aurelian", "Antonius", "Caelian", "Corvin", "Domitian", "Fabian", "Gratian",
    "Hadrian", "Ignatius", "Laurentius", "Maximus", "Nero", "Octavian", "Paulus", "Remus",
    "Sabinus", "Severin", "Tiber", "Valerius", "Vespasian", "Vitus", "Cyrus", "Albin",
)

IMPERIAL_FEMALE_FIRST: tuple[str, ...] = (
    "Livia", "Sabina", "Aurelia", "Camilla", "Claudia", "Cornelia", "Drusilla", "Flavia",
    "Fulvia", "Galla", "Helena", "Hortensia", "Julia", "Junia", "Laelia", "Lavinia",
    "Lucia", "Marcia", "Neria", "Octavia", "Paula", "Plautia", "Pompeia", "Porcia",
    "Prisca", "Quintia", "Rufina", "Secunda", "Sempronia", "Servilia", "Silvia", "Tertia",
    "Tullia", "Valeria", "Varia", "Vettia", "Vibia", "Vipsania", "Vita", "Cassia",
)

IMPERIAL_SURNAMES: tuple[str, ...] = (
    "Valerius", "Corvus", "Varro", "Amatius", "Varian", "Decimus", "Sextius", "Flavius",
    "Caelius", "Maro", "Tullius", "Aurelius", "Vitellius", "Plinius", "Cassius", "Rufus",
    "Octavius", "Gratian", "Severus", "Sabinus", "Matius", "Larius", "Calvus", "Draconis",
    "Pontius", "Albinus", "Cato", "Fabius", "Gellius", "Julius", "Lentulus", "Manlius",
    "Nerva", "Publius", "Rullus", "Scipio", "Tiberius", "Umbrius", "Vettius", "Vorenus",
    "Caro", "Carius", "Ostorius", "Sallustius",
)

NORD_MALE_FIRST: tuple[str, ...] = (
    "Hroldar", "Kjeld", "Orm", "Torvald", "Bjarne", "Eirik", "Gunnar", "Hakon",
    "Ivar", "Jorund", "Knut", "Leif", "Magnar", "Njal", "Olaf", "Ragnar",
    "Sigurd", "Skjold", "Stig", "Sven", "Thorek", "Ulf", "Viggo", "Wulfgar",
    "Asbjorn", "Brandr", "Dagfinn", "Eyvind", "Frode", "Geir", "Halvor", "Ingvar",
    "Kare", "Lodin", "Oddvar", "Trygve",
)

NORD_FEMALE_FIRST: tuple[str, ...] = (
    "Svala", "Ragna", "Yngvild", "Astrid", "Brynja", "Dagny", "Eira", "Freydis",
    "Gudrun", "Helga", "Ingrid", "Jorunn", "Kari", "Liv", "Magnhild", "Nanna",
    "Oda", "Ragnhild", "Sigrid", "Signe", "Solveig", "Thora", "Tove", "Ulla",
    "Vigdis", "Ylva", "Asta", "Bergljot", "Disa", "Eydis", "Frida", "Gerd",
    "Hilde", "Runa", "Skadi", "Torunn",
)

NORD_EPITHETS: tuple[str, ...] = (
    "Iron-Hand", "Frost-Beard", "Cold-Wind", "Storm-Blade", "Red-Snow", "Stone-Fist",
    "Sea-Wolf", "Hearth-Guard", "Ash-Walker", "White-Mane", "Oak-Shield", "Wolf-Blood",
    "Strong-Arm", "Bear-Claw", "Black-Briar", "Snow-Strider", "Grim-Eye", "Long-Blade",
    "Swift-Axe", "Grey-Wave", "Ice-Runner", "Shatter-Shield", "Bitter-Frost", "Wild-Mane",
    "Bronze-Helm", "Winter-Born", "Storm-Cloak", "Cold-Hearth", "Red-Axe", "Silver-Blood",
    "High-Crag", "Frost-Born", "Iron-Brow", "Dire-Wolf", "North-Wind", "Crag-Jumper",
    "Timber-Wolf", "Oar-Breaker", "Gale-Runner", "Raven-Wing",
)

ALTMER_MALE_FIRST: tuple[str, ...] = (
    "Caryarel", "Sanyon", "Erranil", "Camandil", "Minar", "Aelindor", "Calenion", "Elenar",
    "Faelor", "Galenwe", "Halion", "Ilendil", "Larethon", "Maelor", "Nelion", "Oloril",
    "Palanor", "Quendil", "Rilindor", "Sildorin", "Tauriel", "Uldoril", "Vaelion", "Aurendil",
    "Belenor", "Celendil", "Daelor", "Erandil", "Finaril", "Galdorin", "Halarion", "Istaril",
    "Lindor", "Morion", "Nolendil", "Orinil",
)

ALTMER_FEMALE_FIRST: tuple[str, ...] = (
    "Celria", "Alariel", "Calenwe", "Elenya", "Faelira", "Galadria", "Halira", "Ilwen",
    "Larethia", "Maelira", "Nelira", "Oloria", "Palenya", "Quenira", "Rilwen", "Sildra",
    "Taurwen", "Ulwen", "Vaelira", "Aurelia", "Belwen", "Celenya", "Daelira", "Eranwen",
    "Finwen", "Galdria", "Halwen", "Istarwen", "Lindria", "Moria", "Nolwen", "Orinya",
    "Silwen", "Thalira", "Valwen", "Aranya",
)

ALTMER_SURNAMES: tuple[str, ...] = (
    "Calenwe", "Aurelion", "Lareth", "Vaelor", "Taurion", "Sildor", "Meril", "Neloren",
    "Faelar", "Valen", "Celrion", "Olorin", "Alarion", "Ciryon", "Thalor", "Moril",
    "Rilind", "Elenor", "Calion", "Noldoril", "Silvaris", "Aerion", "Belanor", "Cirdan",
    "Faelion", "Galdor", "Lirion", "Maelor", "Orinor", "Vanyel", "Elenwe", "Tarion",
    "Nelorin", "Celerion", "Aelion", "Silarion",
)

BOSMER_MALE_FIRST: tuple[str, ...] = (
    "Mivon", "Palar", "Rendir", "Barenor", "Caelen", "Darinor", "Elrohir", "Faendalor",
    "Gaeldol", "Haldirin", "Indor", "Joril", "Kaelor", "Lirien", "Malborn", "Nedinor",
    "Orien", "Pelinor", "Quirion", "Rilnor", "Sildar", "Talinor", "Uthrin", "Valdir",
    "Wendir", "Aelwin", "Brondir", "Cirthor", "Dolin", "Erindir", "Fenril", "Gwindor",
    "Hurin", "Lendil", "Mirthor", "Noril",
)

BOSMER_FEMALE_FIRST: tuple[str, ...] = (
    "Cindiri", "Nivama", "Aranwen", "Berylwen", "Caelira", "Darina", "Elrisa", "Faendira",
    "Gaelira", "Haldra", "Indira", "Jorina", "Kaelin", "Lirina", "Malira", "Nedira",
    "Orina", "Pelina", "Quirina", "Rilina", "Sildira", "Talina", "Uthira", "Valira",
    "Wendira", "Aelira", "Brondira", "Cirtha", "Dolina", "Erina", "Fenrisa", "Gwinda",
    "Hurina", "Lendira", "Mirtha", "Norina",
)

BOSMER_SURNAMES: tuple[str, ...] = (
    "Green-Leaf", "Oak-Strider", "Swift-Bow", "Moss-Walker", "Bough-Dancer", "Fern-Shade",
    "Pine-Arrow", "Thorn-Runner", "Briar-Foot", "Wild-Root", "Bark-Skin", "Vine-Step",
    "Creek-Song", "Glade-Watcher", "Canopy-Eye", "Stag-Horn", "Wren-Wing", "Sap-Hand",
    "Acorn-Born", "Lichen-Cloak", "Alder-Branch", "Birch-Shaft", "Cedar-Bow", "Elm-Shade",
    "Hazel-Eye", "Holly-Thorn", "Ivy-Crest", "Maple-Leaf", "Rowan-Heart", "Willow-Bend",
    "Yew-String", "Sylvanor", "Moss-Heart", "Reed-Arrow", "Dew-Runner", "Fawn-Step",
)

BRETON_MALE_FIRST: tuple[str, ...] = (
    "Arnand", "Gaston", "Corbin", "Alain", "Bastien", "Cedric", "Damien", "Etienne",
    "Fabien", "Gilles", "Henri", "Isidore", "Jacques", "Laurent", "Marcel", "Nicolas",
    "Olivier", "Pascal", "Quentin", "Remy", "Sebastien", "Thierry", "Urbain", "Valentin",
    "Xavier", "Yves", "Armand", "Benoit", "Claude", "Didier", "Edouard", "Florent",
    "Gerard", "Hugues", "Julien", "Lucian",
)

BRETON_FEMALE_FIRST: tuple[str, ...] = (
    "Mertisi", "Simine", "Alarvyne", "Adeline", "Beatrice", "Camille", "Delphine", "Elodie",
    "Fleur", "Genevieve", "Helene", "Ines", "Jeanne", "Laure", "Margaux", "Nadine",
    "Odette", "Pauline", "Rosalie", "Solene", "Therese", "Valerie", "Yvette", "Amelie",
    "Blanche", "Celine", "Diane", "Estelle", "Fabienne", "Giselle", "Isabelle", "Josette",
    "Lisette", "Manon", "Noelle", "Sabine",
)

BRETON_SURNAMES: tuple[str, ...] = (
    "Liric", "Delacroix", "Montclair", "Benoit", "Vane", "Gaston", "Morel", "Renard",
    "Rielle", "Sorick", "Vielle", "Beauchamp", "Corbin", "Duvall", "Gervais", "Laurel",
    "Marnier", "Perrot", "Roche", "Valen", "Bouchard", "Chastain", "Dumont", "Fournier",
    "Girard", "Lambert", "Mercier", "Perrin", "Rousseau", "Vidal", "Beaumont", "Chevalier",
    "Delorme", "Fontaine", "Guillard", "Lefevre", "Marchand", "Navarre", "Pelletier", "Toussaint",
)

REDGUARD_MALE_FIRST: tuple[str, ...] = (
    "Garisa", "Hickim", "Alusaron", "Azzam", "Basir", "Darius", "Farid", "Ghassan",
    "Hakim", "Idris", "Jalal", "Kamal", "Latif", "Mazin", "Nabil", "Omar",
    "Qasim", "Rafiq", "Salim", "Tahir", "Umar", "Walid", "Yusuf", "Zayd",
    "Amir", "Bilal", "Dawud", "Faisal", "Hadi", "Imran", "Jawad", "Khalid",
    "Munir", "Nizam", "Rami", "Saeed",
)

REDGUARD_FEMALE_FIRST: tuple[str, ...] = (
    "Traldrisa", "Senyndie", "Amina", "Basma", "Dalia", "Farah", "Ghada", "Halima",
    "Iman", "Jamila", "Karima", "Layla", "Malika", "Nadia", "Qamar", "Rania",
    "Salma", "Tahira", "Wafa", "Yasmin", "Zahara", "Amira", "Bina", "Dina",
    "Fadia", "Hana", "Inaya", "Jannah", "Khadija", "Lina", "Mariam", "Naima",
    "Rasha", "Samira", "Soraya", "Zainab",
)

REDGUARD_SURNAMES: tuple[str, ...] = (
    "al-Rihad", "al-Sentinel", "al-Taneth", "at-Skaven", "at-Hegathe", "al-Bergama",
    "al-Elinhir", "at-Gilane", "al-Satakalaam", "at-Stros", "al-Hallin", "at-Abah",
    "Traldris", "Khamir", "Rashaad", "Jamil", "Sabir", "Karim", "Zahir", "Nadir",
    "Farouk", "Tariq", "Malik", "Rashid", "Samir", "Azzad", "Haddad", "Mansur",
    "Nassar", "Qadir", "al-Dragonstar", "at-Lainlyn", "al-Ska'vyn", "at-Tigonus",
    "al-Ykalon", "Bakir",
)

ORC_MALE_FIRST: tuple[str, ...] = (
    "Ghorgdum", "Lorzub", "Urzoth", "Azuk", "Bagrak", "Dushnamub", "Gadba", "Ghorbash",
    "Kharag", "Lurog", "Malkur", "Mugdul", "Oglub", "Olfin", "Rulfim", "Shagrol",
    "Shamar", "Ugorz", "Ulam", "Umog", "Urbul", "Yamarz", "Yargol", "Zulgro",
    "Borug", "Brogak", "Durgat", "Ghash", "Gorgak", "Krognak", "Morbak", "Nagrub",
)

ORC_FEMALE_FIRST: tuple[str, ...] = (
    "Bulfim", "Agrob", "Arob", "Atub", "Badbog", "Bashuk", "Batul", "Borba",
    "Bugharz", "Dura", "Gashna", "Ghak", "Glasha", "Grat", "Gulfim", "Kharza",
    "Lagakh", "Lambug", "Lazgar", "Mogra", "Murgak", "Nargol", "Rolfish", "Shagar",
    "Sharamph", "Shelur", "Uloth", "Urzul", "Yazgash", "Bagrakh", "Durgash", "Murzush",
)

ORC_CLAN_NAMES: tuple[str, ...] = (
    "Kash", "Shugarz", "Bogla", "Orkulg", "Bumph", "Dushnikh", "Khazgur", "Largash",
    "Muzgob", "Nagrub", "Othok", "Rimph", "Shagdub", "Snagarz", "Ushug", "Yarzol",
    "Zagh", "Bagrat", "Bolar", "Durgash", "Gharz", "Golkarr", "Khashnar", "Lurkul",
    "Malog", "Morbash", "Murtag", "Narzul", "Olur", "Rogh", "Shagrak", "Shub",
    "Skandar", "Ugdush", "Urgak", "Yashnarz",
)

ARGONIAN_CYRODIILIC_NAMES: tuple[str, ...] = (
    "Walks-in-Reeds", "Speaks-Softly", "Sees-Through-Mist", "Treads-on-Ash",
    "Waits-by-Water", "Watches-the-Tide", "Mends-the-Net", "Counts-the-Coins",
    "Keeps-the-Fire", "Bright-Scale", "Marsh-Walker", "Reed-in-Sun",
    "Still-Water", "Drinks-Deeply", "Listens-to-Rain", "Carries-the-Load",
    "Hides-in-Silt", "Basks-on-Stone", "Follows-the-Current", "Dives-in-Mud",
    "Weaves-the-Rush", "Hunts-in-Fog", "Tastes-the-Salt", "Swims-Against-Tide",
    "Steps-on-Moss", "Guards-the-Root", "Chases-the-Spark", "Breathes-in-Mire",
    "Rests-by-Willow", "Sings-to-Hist", "Sharpens-the-Blade", "Finds-the-Path",
    "Turns-the-Wheel", "Holds-the-Lantern", "Draws-the-Line", "Bends-with-Wind",
    "Counts-the-Stars", "Stands-in-Shallow", "Breaks-the-Shell", "Reads-the-Ripples",
    "Carves-the-Bone", "Sleeps-in-Sun", "Wades-in-Dusk", "Tends-the-Spore",
)

ARGONIAN_JEL_PREFIXES: tuple[str, ...] = (
    "Xul", "Haj", "Dar", "Vistha", "Beek", "Veez", "Tei", "Chuna",
    "Jaree", "Kesh", "Mee", "Nee", "Okan", "Padee", "Ree", "Shei",
    "Talen", "Uta", "Wuje", "Yal", "Zul", "An", "Deek", "Geel",
)

ARGONIAN_JEL_SUFFIXES: tuple[str, ...] = (
    "Tei", "Ei", "Ma", "Kai", "Ja", "Ra", "See", "Leel",
    "Na", "Kei", "Zei", "Vei", "Meen", "Dar", "Xul", "Nax",
    "Jei", "Shei", "Wus", "Taa", "Rei", "Lix", "Kaj", "Oka",
)

KHAJIIT_PREFIXES: tuple[str, ...] = (
    "J'", "Jo'", "M'", "Ra'", "S'", "Dar'",
    "Do'", "Ma'", "Ri'", "Kha'", "Dro'", "Qa'",
)

KHAJIIT_MALE_ROOTS: tuple[str, ...] = (
    "zargo", "dar", "zirr", "khar", "zhir", "daro", "margo", "jhar",
    "naro", "rigo", "vargo", "barri", "dath", "farro", "ghirr", "hargo",
    "jadro", "kargo", "largo", "marro", "nadirr", "pargo", "qarro", "radir",
    "sargo", "targo", "vadir", "zadir", "bargo", "darro", "gharo", "harro",
    "jirr", "karro", "marik", "razir", "sadir", "tazir",
)

KHAJIIT_FEMALE_ROOTS: tuple[str, ...] = (
    "jassa", "basi", "drassa", "nira", "sabi", "rasha", "vashi", "tasha",
    "kiri", "zari", "shira", "ahni", "basha", "dashi", "fara", "ghira",
    "hassi", "jassi", "kasha", "lashi", "mira", "nasha", "pashi", "qira",
    "rashi", "sashi", "tira", "vasha", "zasha", "arani", "bira", "daria",
    "fashi", "hira", "jaria", "karia", "masha", "zaria",
)

NON_HUMANOID_POOLS: dict[str, tuple[str, ...]] = {
    "creature": (
        "Ashwing", "Mire-Stalker", "Duskmaw", "Reef-Runner", "Emberhide",
        "Cinder-Claw", "Blight-Fang", "Silt-Back", "Crag-Horn", "Moss-Jaw",
        "Spore-Tail", "Foyada-Runner", "Shalk-Shell", "Bitter-Tooth", "Swamp-Crest",
        "Red-Carapace", "Thorn-Spine", "Ash-Prowler", "Gale-Wing", "Gloom-Scale",
        "Soot-Hound", "Salt-Fin", "Bristle-Maw", "Flint-Hide", "Tide-Snapper",
        "Dune-Tusk", "Bog-Treader", "Cairn-Beak",
    ),
    "ghost": (
        "Whispers-in-Dust", "Pale-Echo", "Cold-Ember", "Remembers-Dawn", "Veil-Walker",
        "Ash-Shade", "Silent-Mourner", "Lantern-Wisp", "Hollow-Sigh", "Grey-Memory",
        "Fading-Vow", "Mist-Shroud", "Tomb-Warden", "Distant-Chime", "Frost-Breath",
        "Twilight-Watch", "Sorrow-Veil", "Still-Shadow", "Dim-Remnant", "Crypt-Whisper",
        "Faint-Hearth", "Moon-Drift", "Quiet-Oath", "Sunken-Voice", "Pale-Witness",
        "Ashen-Memory", "Cold-Vigil", "Lost-Kin",
    ),
    "undead": (
        "Grave-Bound", "Bone-Caller", "Ashen-Hand", "Wakes-in-Darkness", "Dust-Warden",
        "Rattle-Rib", "Barrow-Walker", "Tomb-Keeper", "Dry-Marrow", "Cairn-Sentry",
        "Shroud-Bearer", "Crypt-Strider", "Bleached-Skull", "Ash-Relic", "Hollow-Knight",
        "Sepulcher-Watch", "Blight-Bone", "Wither-Claw", "Cold-Reliquary", "Charnel-Guard",
        "Oath-Corpse", "Soot-Marrow", "Ruin-Stalker", "Silent-Ossuary", "Grim-Remains",
        "Cinder-Husk", "Dusk-Revenant", "Pale-Barrow",
    ),
    "robot": (
        "Clockwork-7", "Brass-Thought", "Copper-Eye", "Steam-Warden", "Gear-Sentinel",
        "Piston-Hand", "Aether-Coil", "Tonal-Vigil", "Bronze-Strider", "Cog-Keeper",
        "Bellows-Core", "Valve-Watcher", "Spring-Herald", "Rivet-Shell", "Tonal-Axis",
        "Crank-Warden", "Brass-Pillar", "Steam-Scribe", "Copper-Vane", "Gilded-Spindle",
        "Dynamo-Ward", "Alloy-Sentry", "Chime-Engine", "Pendulum-Eye", "Cinder-Boiler",
        "Tonal-Frame", "Bronze-Arbiter", "Clockwork-12",
    ),
    "construct": (
        "Stone-That-Walks", "Dwemer-Remnant", "Iron-Shell", "Resonant-Core", "Hammer-Mind",
        "Basalt-Stride", "Obsidian-Ward", "Pillar-Born", "Quartz-Heart", "Anvil-Guard",
        "Rune-Vessel", "Slate-Watcher", "Carved-Oath", "Cinder-Monolith", "Granite-Vigil",
        "Forged-Silent", "Marble-Sentry", "Clay-Warden", "Gilded-Effigy", "Lodestone-Hand",
        "Kiln-Keeper", "Chisel-Form", "Aether-Slab", "Tempered-Husk", "Crag-Vessel",
        "Porphyry-Core", "Iron-Bulwark", "Runed-Cairn",
    ),
    "daedra": (
        "Ash-Tongue", "Ember-Claw", "Void-Whisper", "Cinder-Soul", "Red-Thought",
        "Brimstone-Oath", "Searing-Gaze", "Oblivion-Edge", "Pyre-Caller", "Dread-Brand",
        "Rift-Stalker", "Scorch-Vow", "Spite-Talon", "Crucible-Voice", "Bane-Herald",
        "Fury-Mantle", "Cinder-Crown", "Abyss-Warden", "Sable-Flame", "Hex-Strider",
        "Malice-Horn", "Ruin-Ember", "Vex-Blade", "Wrath-Spark", "Umbral-Fang",
        "Singe-Walker", "Smolder-Crest", "Vile-Beacon",
    ),
}

_NON_HUMANOID_PARTS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "creature": (
        ("Ash", "Blight", "Bog", "Cinder", "Crag", "Dune", "Dusk", "Ember", "Flint", "Gale", "Gloom", "Mire", "Moss", "Reef", "Salt", "Silt", "Soot", "Spore", "Swamp", "Thorn"),
        ("Back", "Beak", "Carapace", "Claw", "Crest", "Fang", "Fin", "Hide", "Horn", "Hound", "Jaw", "Maw", "Prowler", "Runner", "Scale", "Shell", "Spine", "Stalker", "Tail", "Wing"),
    ),
    "ghost": (
        ("Ashen", "Cold", "Crypt", "Dim", "Distant", "Fading", "Faint", "Frost", "Grey", "Hollow", "Lost", "Mist", "Moon", "Pale", "Quiet", "Silent", "Sorrow", "Still", "Sunken", "Twilight"),
        ("Breath", "Chime", "Drift", "Echo", "Ember", "Hearth", "Kin", "Memory", "Mourner", "Oath", "Remnant", "Shade", "Shadow", "Shroud", "Sigh", "Veil", "Vigil", "Voice", "Warden", "Wisp"),
    ),
    "undead": (
        ("Ash", "Barrow", "Bleached", "Blight", "Bone", "Cairn", "Charnel", "Cinder", "Cold", "Crypt", "Dry", "Dusk", "Grave", "Grim", "Hollow", "Oath", "Pale", "Ruin", "Shroud", "Soot"),
        ("Bearer", "Bone", "Caller", "Claw", "Corpse", "Guard", "Hand", "Husk", "Keeper", "Knight", "Marrow", "Relic", "Revenant", "Rib", "Sentry", "Skull", "Stalker", "Strider", "Walker", "Warden"),
    ),
    "robot": (
        ("Aether", "Alloy", "Bellows", "Brass", "Bronze", "Chime", "Cinder", "Clock", "Cog", "Copper", "Crank", "Dynamo", "Gear", "Gilded", "Pendulum", "Piston", "Rivet", "Spring", "Steam", "Tonal"),
        ("Arbiter", "Axis", "Boiler", "Coil", "Core", "Engine", "Eye", "Frame", "Hand", "Herald", "Keeper", "Pillar", "Scribe", "Sentinel", "Sentry", "Shell", "Spindle", "Strider", "Vane", "Warden"),
    ),
    "construct": (
        ("Aether", "Anvil", "Basalt", "Carved", "Chisel", "Cinder", "Clay", "Crag", "Forged", "Gilded", "Granite", "Hammer", "Iron", "Kiln", "Lodestone", "Marble", "Obsidian", "Pillar", "Quartz", "Rune"),
        ("Bulwark", "Cairn", "Core", "Effigy", "Form", "Guard", "Hand", "Heart", "Husk", "Keeper", "Mind", "Monolith", "Oath", "Remnant", "Sentry", "Shell", "Slab", "Stride", "Vessel", "Warden"),
    ),
    "daedra": (
        ("Abyss", "Ash", "Bane", "Brimstone", "Cinder", "Crucible", "Dread", "Ember", "Fury", "Hex", "Malice", "Oblivion", "Pyre", "Red", "Rift", "Ruin", "Sable", "Scorch", "Searing", "Umbral"),
        ("Beacon", "Blade", "Brand", "Caller", "Claw", "Crest", "Crown", "Edge", "Fang", "Flame", "Gaze", "Herald", "Horn", "Mantle", "Oath", "Soul", "Spark", "Stalker", "Talon", "Tongue"),
    ),
}

_PAIRED_HUMANOID_DB: dict[str, tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]] = {
    "dunmer": (DUNMER_MALE_FIRST, DUNMER_FEMALE_FIRST, DUNMER_SURNAMES),
    "imperial": (IMPERIAL_MALE_FIRST, IMPERIAL_FEMALE_FIRST, IMPERIAL_SURNAMES),
    "nord": (NORD_MALE_FIRST, NORD_FEMALE_FIRST, NORD_EPITHETS),
    "altmer": (ALTMER_MALE_FIRST, ALTMER_FEMALE_FIRST, ALTMER_SURNAMES),
    "bosmer": (BOSMER_MALE_FIRST, BOSMER_FEMALE_FIRST, BOSMER_SURNAMES),
    "breton": (BRETON_MALE_FIRST, BRETON_FEMALE_FIRST, BRETON_SURNAMES),
    "redguard": (REDGUARD_MALE_FIRST, REDGUARD_FEMALE_FIRST, REDGUARD_SURNAMES),
    "orc": (ORC_MALE_FIRST, ORC_FEMALE_FIRST, ORC_CLAN_NAMES),
}


# ── Procedural Tamrielic Syllable Generator (Zero Numeric Suffixes) ───────────

_SYLLABLE_BANK: dict[str, dict[str, tuple[str, ...]]] = {
    "dunmer": {
        "onset": ("Ar", "Bel", "Br", "Dar", "Dr", "El", "Fend", "Gal", "Hler", "Ien", "Kel", "Ller", "Mor", "Nel", "Odr", "Ral", "Reth", "Sar", "Sel", "Tal", "Thal", "Ul", "Uv", "Val", "Vel", "Vor"),
        "mid": ("a", "e", "i", "o", "av", "el", "en", "er", "ev", "in", "or", "yr"),
        "male_end": ("vyn", "ran", "las", "this", "ryn", "vos", "dis", "ris", "len", "nam", "dos", "syn"),
        "female_end": ("ysa", "ana", "ise", "eth", "ona", "yna", "ara", "ira", "ena", "aya", "ora", "ine"),
        "sur_onset": ("Andr", "Arv", "Bar", "Car", "Dral", "Dren", "Fal", "Gir", "Hel", "Hler", "Ind", "Lleth", "Mar", "Morv", "Nerv", "Norv", "Om", "Othr", "Ram", "Reth", "Sad", "Sal", "Sar", "Sath", "Ser", "Telv", "Ther", "Uvir", "Van", "Var", "Vel", "Ven", "Ver"),
        "sur_end": ("ano", "ayn", "el", "en", "im", "ion", "is", "ith", "or", "oth", "ril", "ri", "ul", "us", "vu", "yn"),
    },
    "imperial": {
        "onset": ("Alb", "Ant", "Aur", "Cael", "Cam", "Cass", "Claud", "Corv", "Dec", "Dom", "Fab", "Flav", "Gell", "Grat", "Hadr", "Jul", "Laur", "Liv", "Luc", "Marc", "Max", "Oct", "Paul", "Plin", "Pont", "Quint", "Ruf", "Sab", "Sev", "Tib", "Tull", "Val", "Var", "Vett"),
        "mid": ("a", "e", "i", "o", "an", "el", "en", "er", "il", "in", "or"),
        "male_end": ("ian", "ius", "us", "inus", "on", "or", "er", "ulus"),
        "female_end": ("ia", "ina", "illa", "a", "enia", "onia", "ula", "eria"),
        "sur_onset": ("Albin", "Amat", "Aurel", "Cael", "Calv", "Car", "Cass", "Corv", "Decim", "Drac", "Fab", "Flav", "Gell", "Grat", "Jul", "Lar", "Lent", "Manl", "Mat", "Octav", "Ostor", "Plin", "Pont", "Publ", "Ruf", "Sabin", "Sall", "Sever", "Sext", "Tiber", "Tull", "Umbr", "Valer", "Var", "Vett", "Vitel", "Vor"),
        "sur_end": ("ius", "us", "o", "is", "anus", "inus", "ulus", "enus"),
    },
    "nord": {
        "onset": ("As", "Bjar", "Bran", "Dag", "Eir", "Eyv", "Frey", "Frod", "Geir", "Gud", "Gunn", "Hak", "Halv", "Hild", "Hrol", "Ing", "Iv", "Jor", "Kar", "Kjeld", "Lod", "Magn", "Njal", "Odd", "Ol", "Ragn", "Run", "Sig", "Skjol", "Solv", "Sval", "Thor", "Tor", "Tryg", "Ulf", "Vig", "Wulf"),
        "mid": ("a", "e", "i", "o", "u", "ar", "el", "en", "ir", "or", "ul"),
        "male_end": ("dar", "gar", "mund", "nar", "rik", "var", "vald", "bjorn", "olf", "und", "ek", "ar"),
        "female_end": ("rid", "dis", "run", "hild", "ny", "la", "ga", "ve", "ra", "unn", "a", "ild"),
        "ep_left": ("Ash", "Bear", "Bitter", "Black", "Bronze", "Cold", "Crag", "Dire", "Frost", "Gale", "Grey", "Grim", "Hearth", "High", "Ice", "Iron", "Long", "North", "Oak", "Raven", "Red", "Sea", "Silver", "Snow", "Stone", "Storm", "Swift", "Timber", "White", "Wild", "Winter", "Wolf"),
        "ep_right": ("Arm", "Axe", "Blade", "Blood", "Born", "Breaker", "Brow", "Claw", "Cloak", "Eye", "Fist", "Guard", "Hand", "Hearth", "Helm", "Mane", "Runner", "Shield", "Snow", "Strider", "Walker", "Wave", "Wind", "Wing", "Wolf"),
    },
    "altmer": {
        "onset": ("Ael", "Aer", "Alar", "Aur", "Bel", "Cal", "Cam", "Car", "Cel", "Cir", "Dael", "El", "Eran", "Fael", "Fin", "Gal", "Hal", "Il", "Ist", "Lar", "Lind", "Mael", "Mer", "Mor", "Nel", "Nol", "Ol", "Or", "Pal", "Quen", "Ril", "Sil", "Tar", "Taur", "Thal", "Ul", "Vael", "Val"),
        "mid": ("a", "e", "i", "o", "en", "ar", "il", "in", "or", "an"),
        "male_end": ("ion", "or", "il", "dil", "nor", "rel", "we", "on", "ar", "dor"),
        "female_end": ("ia", "wen", "ira", "ya", "ra", "iel", "we", "enya", "ria", "ina"),
        "sur_onset": ("Ael", "Aer", "Alar", "Aur", "Bel", "Cal", "Cel", "Cir", "El", "Fael", "Gal", "Lar", "Lir", "Mael", "Mer", "Mor", "Nel", "Nold", "Ol", "Orin", "Ril", "Sil", "Tar", "Taur", "Thal", "Vael", "Val", "Van"),
        "sur_end": ("arion", "el", "enwe", "ion", "is", "on", "or", "orin", "oth", "ril", "varis", "yel"),
    },
    "bosmer": {
        "onset": ("Ael", "Aran", "Bar", "Ber", "Bron", "Cael", "Cind", "Cirth", "Dar", "Dol", "Elr", "Erin", "Faen", "Fen", "Gael", "Gwin", "Hald", "Hur", "Ind", "Jor", "Kael", "Lend", "Lir", "Mal", "Mir", "Miv", "Ned", "Niv", "Nor", "Or", "Pal", "Pel", "Quir", "Rend", "Ril", "Sild", "Tal", "Uth", "Val", "Wend"),
        "mid": ("a", "e", "i", "o", "an", "el", "in", "ir", "or"),
        "male_end": ("dir", "dol", "il", "in", "nor", "on", "or", "ril", "rin", "win"),
        "female_end": ("a", "ama", "ia", "ina", "ira", "iri", "isa", "ra", "tha", "wen"),
        "ep_left": ("Acorn", "Alder", "Bark", "Birch", "Bough", "Briar", "Canopy", "Cedar", "Creek", "Dew", "Elm", "Fawn", "Fern", "Glade", "Green", "Hazel", "Holly", "Ivy", "Lichen", "Maple", "Moss", "Oak", "Pine", "Reed", "Rowan", "Sap", "Stag", "Swift", "Thorn", "Vine", "Wild", "Willow", "Wren", "Yew"),
        "ep_right": ("Arrow", "Bend", "Born", "Bow", "Branch", "Cloak", "Crest", "Dancer", "Eye", "Foot", "Hand", "Heart", "Horn", "Leaf", "Root", "Runner", "Shade", "Shaft", "Skin", "Song", "Step", "Strider", "String", "Thorn", "Walker", "Watcher", "Wing"),
    },
    "breton": {
        "onset": ("Ad", "Al", "Am", "Arm", "Arn", "Bast", "Beat", "Ben", "Cam", "Ced", "Cel", "Claud", "Corb", "Dam", "Delph", "Did", "Ed", "Elod", "Est", "Et", "Fab", "Flor", "Gast", "Gen", "Ger", "Gill", "Gis", "Hel", "Hen", "Hug", "Isab", "Jacq", "Jea", "Jul", "Laur", "Luc", "Marc", "Marg", "Mert", "Nad", "Nic", "Od", "Oliv", "Pasc", "Paul", "Quent", "Rem", "Ros", "Sab", "Seb", "Sim", "Sol", "Ther", "Val", "Yv"),
        "mid": ("a", "e", "i", "o", "an", "el", "en", "er", "il", "in", "or"),
        "male_end": ("ain", "and", "ard", "aud", "en", "ert", "ien", "ier", "in", "on", "ric", "y"),
        "female_end": ("elle", "ene", "ette", "ie", "ine", "ise", "line", "ne", "rie", "vyne"),
        "sur_onset": ("Beau", "Ben", "Bouch", "Chast", "Chev", "Corb", "Dela", "Delor", "Du", "Font", "Fourn", "Gast", "Gerv", "Gir", "Guill", "Lamb", "Laur", "Lef", "Lir", "March", "Marn", "Merc", "Mont", "Mor", "Nav", "Pell", "Perr", "Ren", "Riel", "Roch", "Rouss", "Sor", "Touss", "Val", "Vid", "Viel"),
        "sur_end": ("ain", "ard", "arre", "aud", "champ", "clair", "croix", "eau", "ert", "evre", "ic", "ier", "in", "le", "me", "mont", "ois", "ot", "vall"),
    },
    "redguard": {
        "onset": ("Alus", "Am", "Azz", "Bas", "Bil", "Dal", "Dar", "Daw", "Fad", "Fais", "Far", "Gar", "Ghas", "Had", "Hak", "Hal", "Han", "Hick", "Idr", "Imr", "In", "Jal", "Jam", "Jaw", "Kam", "Kar", "Khad", "Khal", "Lat", "Lay", "Mal", "Mar", "Maz", "Mun", "Nab", "Nad", "Naim", "Niz", "Om", "Qam", "Qas", "Raf", "Ram", "Ran", "Rash", "Sae", "Sal", "Sam", "Sen", "Sor", "Tah", "Trald", "Um", "Waf", "Wal", "Yas", "Yus", "Zah", "Zain", "Zay"),
        "mid": ("a", "i", "u", "ar", "ir", "al", "am", "an", "id", "im"),
        "male_end": ("ad", "al", "am", "an", "ar", "id", "ik", "im", "iq", "ir", "is", "on", "ud", "uf"),
        "female_end": ("a", "ah", "ia", "ie", "ija", "ika", "ila", "ima", "ina", "ira", "isa", "ma", "na", "ya"),
        "sur_prefix": ("al-", "at-", ""),
        "sur_stem": ("Abah", "Azzad", "Bakir", "Bergama", "Dragonstar", "Elinhir", "Farouk", "Gilane", "Haddad", "Hallin", "Hegathe", "Jamil", "Karim", "Khamir", "Lainlyn", "Malik", "Mansur", "Nadir", "Nassar", "Qadir", "Rashaad", "Rashid", "Rihad", "Sabir", "Samir", "Satakalaam", "Sentinel", "Skaven", "Stros", "Taneth", "Tariq", "Tigonus", "Traldris", "Ykalon", "Zahir"),
    },
    "orc": {
        "onset": ("Agr", "Ar", "At", "Az", "Bad", "Bag", "Bash", "Bat", "Bor", "Brog", "Bugh", "Bulf", "Dur", "Dush", "Gad", "Gash", "Ghak", "Ghash", "Ghor", "Glash", "Gorg", "Grat", "Gulf", "Khar", "Krog", "Lag", "Lamb", "Laz", "Lorz", "Lur", "Malk", "Mogr", "Morb", "Mug", "Murg", "Murz", "Nagr", "Narg", "Ogl", "Olf", "Rolf", "Rulf", "Shag", "Sham", "Shar", "Shel", "Ugor", "Ulam", "Uloth", "Umog", "Urb", "Urz", "Yam", "Yarg", "Yaz", "Zul"),
        "mid": ("a", "o", "u", "ag", "ar", "og", "or", "ug", "ur"),
        "male_end": ("ak", "ash", "at", "bash", "bog", "dum", "gak", "gro", "im", "nak", "og", "ol", "oth", "rak", "rol", "ub", "uk", "ul", "urz", "zub"),
        "female_end": ("a", "akh", "amph", "arz", "ash", "ba", "bog", "fim", "gak", "gar", "gash", "gol", "im", "ish", "na", "ob", "oth", "uk", "ul", "ush", "za"),
        "clan_onset": ("Bag", "Bog", "Bol", "Bum", "Durg", "Dush", "Ghar", "Golk", "Kash", "Khash", "Khaz", "Larg", "Lurk", "Mal", "Morb", "Murt", "Muz", "Nagr", "Narz", "Ol", "Ork", "Oth", "Rim", "Rogh", "Shag", "Shug", "Skan", "Snag", "Ugd", "Urg", "Ush", "Yarz", "Yash", "Zagh"),
        "clan_end": ("ak", "ar", "arz", "ash", "at", "dar", "dub", "dush", "gob", "gur", "kul", "la", "nar", "narz", "og", "ok", "ph", "rak", "tag", "ub", "ug", "ul", "ulg", "ur", "zol"),
    },
    "argonian": {
        "syl": ("An", "Beek", "Chun", "Dar", "Deek", "Ei", "Geel", "Haj", "Ja", "Jare", "Jei", "Kai", "Kaj", "Kei", "Kesh", "Leel", "Lix", "Ma", "Mee", "Meen", "Na", "Nax", "Nee", "Oka", "Okan", "Pade", "Ra", "Ree", "Rei", "See", "Shei", "Taa", "Tal", "Tei", "Uta", "Veez", "Vei", "Vis", "Wuje", "Wus", "Xul", "Yal", "Zei", "Zul"),
    },
    "khajiit": {
        "onset": ("ah", "ar", "ba", "da", "dra", "fa", "gha", "ha", "ja", "jha", "ka", "kha", "la", "ma", "na", "pa", "qa", "ra", "sa", "sha", "ta", "va", "za", "zhi"),
        "mid": ("d", "g", "h", "j", "k", "l", "m", "n", "r", "s", "sh", "t", "v", "z"),
        "male_end": ("ar", "aro", "ath", "dar", "dir", "go", "ir", "irr", "ik", "or", "ro", "zir"),
        "female_end": ("ani", "ara", "ari", "asa", "asha", "asi", "assa", "ia", "ira", "iri", "ni", "ra", "sha", "shi", "ssa"),
    },
}


def _coprime_step(size: int, seed_int: int) -> int:
    """Return a deterministic stride coprime to *size* so probing visits every item."""
    if size <= 1:
        return 1
    candidate = (seed_int % size) | 1
    if candidate >= size:
        candidate = 1
    while math.gcd(candidate, size) != 1:
        candidate = (candidate + 1) % size or 1
    return candidate


def _hash_u32(seed: str, slot: int) -> int:
    digest = hashlib.sha256(f"{seed}|{slot}".encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big")


def _synthesize_procedural_name(race: str, gender: str, seed_key: str, attempt: int) -> str:
    """Synthesize a pronounceable race-matched Tamrielic name (never 'Name 2')."""
    seed = f"proc|{race}|{gender}|{seed_key}|{attempt}"
    pick = lambda seq, s: seq[_hash_u32(seed, s) % len(seq)]

    if race in NON_HUMANOID_POOLS:
        lefts, rights = _NON_HUMANOID_PARTS[race]
        a = pick(lefts, 1)
        b = pick(rights, 2)
        c = pick(rights, 3)
        if attempt < len(lefts) * len(rights):
            return f"{a}-{b}"
        if c == b:
            c = rights[(_hash_u32(seed, 4) + 1) % len(rights)]
        return f"{a}-{b}-{c}"

    if race == "argonian":
        syls = _SYLLABLE_BANK["argonian"]["syl"]
        p1 = pick(syls, 1)
        p2 = pick(syls, 2)
        p3 = pick(syls, 3)
        if p2 == p1:
            p2 = syls[(_hash_u32(seed, 4) + 1) % len(syls)]
        return f"{p1}-{p2}{p3.lower()}"

    if race == "khajiit":
        bank = _SYLLABLE_BANK["khajiit"]
        prefix = pick(KHAJIIT_PREFIXES, 1)
        onset = pick(bank["onset"], 2)
        mid = pick(bank["mid"], 3)
        end = pick(bank["male_end"] if gender == "male" else bank["female_end"], 4)
        return f"{prefix}{onset}{mid}{end}"

    if race == "orc":
        bank = _SYLLABLE_BANK["orc"]
        first = pick(bank["onset"], 1) + pick(bank["mid"], 2) + pick(
            bank["male_end"] if gender == "male" else bank["female_end"], 3
        )
        clan = pick(bank["clan_onset"], 4) + pick(bank["clan_end"], 5)
        link = "gro" if gender == "male" else "gra"
        return f"{first} {link}-{clan}"

    if race == "nord":
        bank = _SYLLABLE_BANK["nord"]
        first = pick(bank["onset"], 1) + pick(bank["mid"], 2) + pick(
            bank["male_end"] if gender == "male" else bank["female_end"], 3
        )
        left = pick(bank["ep_left"], 4)
        right = pick(bank["ep_right"], 5)
        if right.casefold() == left.casefold():
            right = bank["ep_right"][(_hash_u32(seed, 6) + 1) % len(bank["ep_right"])]
        return f"{first} {left}-{right}"

    if race == "bosmer":
        bank = _SYLLABLE_BANK["bosmer"]
        first = pick(bank["onset"], 1) + pick(bank["mid"], 2) + pick(
            bank["male_end"] if gender == "male" else bank["female_end"], 3
        )
        left = pick(bank["ep_left"], 4)
        right = pick(bank["ep_right"], 5)
        if right.casefold() == left.casefold():
            right = bank["ep_right"][(_hash_u32(seed, 6) + 1) % len(bank["ep_right"])]
        return f"{first} {left}-{right}"

    if race == "redguard":
        bank = _SYLLABLE_BANK["redguard"]
        first = pick(bank["onset"], 1) + pick(bank["mid"], 2) + pick(
            bank["male_end"] if gender == "male" else bank["female_end"], 3
        )
        spref = pick(bank["sur_prefix"], 4)
        sstem = pick(bank["sur_stem"], 5)
        return f"{first} {spref}{sstem}"

    # Dunmer, Imperial, Altmer, Breton
    bank = _SYLLABLE_BANK.get(race, _SYLLABLE_BANK["dunmer"])
    first = pick(bank["onset"], 1) + pick(bank["mid"], 2) + pick(
        bank["male_end"] if gender == "male" else bank["female_end"], 3
    )
    surname = pick(bank["sur_onset"], 4) + pick(bank["sur_end"], 5)
    return f"{first} {surname}"


# ── Core Name Generator ───────────────────────────────────────────────────────

def _iter_curated_candidates(
    race: str,
    gender: str,
    digest: bytes,
):
    """Yield curated race+gender names in deterministic pseudo-random order."""
    start_seed = int.from_bytes(digest[1:5], "big")
    step_seed = int.from_bytes(digest[5:9], "big")

    if race in _PAIRED_HUMANOID_DB:
        male_firsts, female_firsts, lasts = _PAIRED_HUMANOID_DB[race]
        firsts = male_firsts if gender == "male" else female_firsts
        total = len(firsts) * len(lasts)
        start = start_seed % total
        step = _coprime_step(total, step_seed)
        orc_link = "gro" if gender == "male" else "gra"
        for i in range(total):
            idx = (start + i * step) % total
            fi, li = divmod(idx, len(lasts))
            first = firsts[fi]
            last = lasts[li]
            if race == "orc":
                if first.casefold() == last.casefold():
                    continue
                yield f"{first} {orc_link}-{last}"
            else:
                if first[:4].casefold() == last[:4].casefold():
                    continue
                if race == "nord" and gender == "female" and "beard" in last.casefold():
                    continue
                yield f"{first} {last}"
        return

    if race == "khajiit":
        roots = KHAJIIT_MALE_ROOTS if gender == "male" else KHAJIIT_FEMALE_ROOTS
        total = len(KHAJIIT_PREFIXES) * len(roots)
        start = start_seed % total
        step = _coprime_step(total, step_seed)
        for i in range(total):
            idx = (start + i * step) % total
            pi, ri = divmod(idx, len(roots))
            yield f"{KHAJIIT_PREFIXES[pi]}{roots[ri]}"
        return

    if race == "argonian":
        cyro_total = len(ARGONIAN_CYRODIILIC_NAMES)
        cyro_start = start_seed % cyro_total
        cyro_step = _coprime_step(cyro_total, step_seed)

        jel_total = len(ARGONIAN_JEL_PREFIXES) * len(ARGONIAN_JEL_SUFFIXES)
        jel_start = int.from_bytes(digest[9:13], "big") % jel_total
        jel_step = _coprime_step(jel_total, int.from_bytes(digest[13:17], "big"))

        def _cyro_gen():
            for i in range(cyro_total):
                yield ARGONIAN_CYRODIILIC_NAMES[(cyro_start + i * cyro_step) % cyro_total]

        def _jel_gen():
            for i in range(jel_total):
                idx = (jel_start + i * jel_step) % jel_total
                pi, si = divmod(idx, len(ARGONIAN_JEL_SUFFIXES))
                pre = ARGONIAN_JEL_PREFIXES[pi]
                suf = ARGONIAN_JEL_SUFFIXES[si]
                if pre.casefold() == suf.casefold():
                    continue
                yield f"{pre}-{suf}"

        # Deterministic ~50/50 split between Cyrodiilic descriptive and Jel names.
        if (digest[17] & 1) == 0:
            yield from _cyro_gen()
            yield from _jel_gen()
        else:
            yield from _jel_gen()
            yield from _cyro_gen()
        return

    # Non-humanoid categories
    pool = NON_HUMANOID_POOLS.get(race, NON_HUMANOID_POOLS["creature"])
    pool_total = len(pool)
    pool_start = start_seed % pool_total
    pool_step = _coprime_step(pool_total, step_seed)
    for i in range(pool_total):
        yield pool[(pool_start + i * pool_step) % pool_total]

    lefts, rights = _NON_HUMANOID_PARTS.get(race, _NON_HUMANOID_PARTS["creature"])
    part_total = len(lefts) * len(rights)
    part_start = int.from_bytes(digest[9:13], "big") % part_total
    part_step = _coprime_step(part_total, int.from_bytes(digest[13:17], "big"))
    for i in range(part_total):
        idx = (part_start + i * part_step) % part_total
        li, ri = divmod(idx, len(rights))
        if lefts[li].casefold() == rights[ri].casefold():
            continue
        yield f"{lefts[li]}-{rights[ri]}"


def generate_lore_name(
    seed_key: str,
    *,
    race: str = "dunmer",
    gender: str = "",
    role: str = "",
    used_names: Iterable[str] | None = None,
    append_role: bool = True,
    base_name: str = "",
) -> str:
    """Generate a deterministic, lore-authentic, canon-safe TES III actor name.

    Args:
        seed_key: Stable deterministic seed (e.g. ``f"{world_id}|{entity_key}"``).
        race: Actor race (all 10 TES III races or non-humanoid category).
        gender: ``"male"``, ``"female"``, or ``""`` (deterministic 50/50).
        role: Fallback role title if ``base_name`` is empty.
        used_names: Already-assigned names in the current world to avoid collisions.
        append_role: When True, appends clean role as ``"<Name> (<Role>)"``.
        base_name: Raw actor display name from the engine (e.g. ``"Guard 3"``).
    """
    norm_race = normalize_race(race)
    norm_gender = normalize_gender(gender)
    digest = hashlib.sha256(
        f"{seed_key}|{norm_race}|{norm_gender}".encode("utf-8")
    ).digest()
    eff_gender = norm_gender or ("male" if (digest[0] & 1) == 0 else "female")

    canon_excluded = get_canon_excluded_names()
    used_norm: set[str] = set()
    if used_names:
        for entry in used_names:
            text = " ".join(str(entry or "").strip().split())
            if not text:
                continue
            used_norm.add(text.casefold())
            stripped = _strip_role_suffix(text)
            if stripped:
                used_norm.add(stripped.casefold())

    def _accept(candidate: str) -> str | None:
        cleaned = " ".join(candidate.strip().split())
        if not cleaned:
            return None
        cf = cleaned.casefold()
        if cf in canon_excluded or cf in used_norm:
            return None
        if append_role:
            formatted = format_generic_display_name(cleaned, base_name, role)
            if formatted.casefold() in used_norm:
                return None
            return formatted
        return cleaned

    for candidate in _iter_curated_candidates(norm_race, eff_gender, digest):
        accepted = _accept(candidate)
        if accepted is not None:
            return accepted

    # Curated combinations exhausted: synthesize pronounceable Tamrielic syllable names.
    for attempt in range(10000):
        candidate = _synthesize_procedural_name(norm_race, eff_gender, seed_key, attempt)
        accepted = _accept(candidate)
        if accepted is not None:
            return accepted

    # Absolute mathematical safeguard (unreachable in practice).
    fallback = _synthesize_procedural_name(norm_race, eff_gender, seed_key, 10001)
    return format_generic_display_name(fallback, base_name, role) if append_role else fallback


def get_pool_stats() -> dict[str, dict[str, int]]:
    """Return curated component counts and total combinations per race/category."""
    stats: dict[str, dict[str, int]] = {}
    for race, (males, females, surnames) in _PAIRED_HUMANOID_DB.items():
        stats[race] = {
            "male_first": len(males),
            "female_first": len(females),
            "surnames": len(surnames),
            "curated_combos": (len(males) + len(females)) * len(surnames),
        }
    stats["argonian"] = {
        "cyrodiilic": len(ARGONIAN_CYRODIILIC_NAMES),
        "jel_prefixes": len(ARGONIAN_JEL_PREFIXES),
        "jel_suffixes": len(ARGONIAN_JEL_SUFFIXES),
        "curated_combos": len(ARGONIAN_CYRODIILIC_NAMES) + len(ARGONIAN_JEL_PREFIXES) * len(ARGONIAN_JEL_SUFFIXES),
    }
    stats["khajiit"] = {
        "prefixes": len(KHAJIIT_PREFIXES),
        "male_roots": len(KHAJIIT_MALE_ROOTS),
        "female_roots": len(KHAJIIT_FEMALE_ROOTS),
        "curated_combos": len(KHAJIIT_PREFIXES) * (len(KHAJIIT_MALE_ROOTS) + len(KHAJIIT_FEMALE_ROOTS)),
    }
    for cat, pool in NON_HUMANOID_POOLS.items():
        lefts, rights = _NON_HUMANOID_PARTS[cat]
        stats[cat] = {
            "curated_direct": len(pool),
            "part_combos": len(lefts) * len(rights),
            "curated_combos": len(pool) + len(lefts) * len(rights),
        }
    return stats
