"""What an NPC is told when the player talks to them.

Built on facts measured on 2026-11-19 with the local llama.cpp server and gemma-4-12b:

- The server reuses its earlier work only when a request starts with the whole previous
  request unchanged. So the system prompt built here stays fixed for a conversation, and
  whatever changes during it goes into that turn's message (see sentient_core.conversation).
- A first turn costs in proportion to its prompt. The prompt this replaced sent all 46
  rules and every object in the cell to every NPC: about 6,700 tokens.

So only what applies is sent:

- the rules that always apply, the NPC's card, what they remember, and a short brief of the
  scene, read from the canonical observation that both engine adapters produce;
- situation rules (trade, romance, travel, ...) only when this NPC, the scene or the words
  spoken call for them. Rules that become relevant mid-conversation go into that turn's
  message, once;
- changes during the conversation (items, disposition, who is nearby, new events) as short
  updates in the turn message.

Rule wording comes unchanged from the config files the player edits. A fact appears only
when the game sent it: OpenMW currently sends no bounty, reputation, faction or disposition.
Everything said is still recorded; an exchange repeated word for word (a vanilla topic
clicked twice) reaches the model once, so the NPC doesn't think it is being pestered.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

# --- npc-engine: Sentient NPC Engine hooks (stamped by "Sentient NPC Engine/stamp.py"; see npc_mind.py) ---
try:
    from . import npc_mind as _npc_mind
except Exception:  # the engine is optional: without it the prompt is built exactly as before
    _npc_mind = None


def _npc_mind_filter(rules):
    """Core config rules minus the tone rules the standard replaces (player-added rules stay).

    Only while the engine runs (main.py configures it): it is what puts the standard in their place. Before,
    the rules went even when it was off, and the prompt was left with no "spoken words only" rule at all.
    """
    if _npc_mind is None or _npc_mind.mind() is None:
        return rules
    return _npc_mind.filter_core(rules)


def _npc_mind_npc(speaker, observation):
    m = _npc_mind.mind() if _npc_mind else None
    if m is None:
        return None, None
    target = observation.get("target") or {}
    env = observation.get("environment") if isinstance(observation.get("environment"), Mapping) else {}
    npc = _npc_mind.safe(m.resolve, speaker.npc_id, speaker.name, target, _cell(observation), speaker.is_creature, env)
    return (m, npc) if npc is not None else (None, None)


def _npc_mind_shape(out, speaker, observation, memory, action_log):
    m, npc = _npc_mind_npc(speaker, observation)
    if m is None:
        return out
    entries = [str(e) for e in (action_log or {}).get("short_term") or []]
    return _npc_mind.safe(m.shape_prompt, out, npc, memory, entries, _cell(observation), default=out)


def _npc_mind_turn(speaker, observation, turn):
    m, npc = _npc_mind_npc(speaker, observation)
    if m is None or turn.greeting:
        return []
    facts = _npc_mind.safe(m.turn_knowledge, npc, turn.text, default=[]) or []
    return ["### What you know that bears on this (use only what fits; you may be unsure)"] + facts if facts else []
# --- end npc-engine ---

# --- world-engine: Sentient World Engine hook (stamped by "Sentient World Engine/stamp_world.py") ---

def _world_mind(speaker, observation):
    """World Engine: what is on this NPC's mind in the living world (stamped by stamp_world.py)."""
    from sentient_core import world_adapter as _world
    if speaker.is_creature or not speaker.name:
        return []
    target = observation.get("target") if isinstance(observation.get("target"), dict) else {}
    try:
        return _world.mind_block_active({**target, "name": speaker.name, "id": speaker.npc_id})
    except Exception as exc:
        _world.we.log_error(f"'on your mind' for {speaker.name}", exc)
        return []
# --- end world-engine ---

CORE = "core"

# Per-section limits, in characters or entries, so one long record can't crowd out the rest.
LIMITS: Dict[str, int] = {
    "summary_chars": 1600,  # what the NPC remembers about the player
    "chunk_chars": 500,     # each recent memory
    "chunks": 3,
    "permanent_chars": 220, # each unforgettable permanent memory bullet
    "permanent": 12,
    "event_chars": 300,     # each recent event
    "events": 6,
    "deeds_chars": 1000,    # what people say the player has done
    "journal_chars": 300,   # each quest journal entry
    "journal": 5,
    "people": 6,            # people within earshot
    "dead": 4,
    "gear": 8,
    "carried": 10,          # the NPC's own items, outside trade
    "items": 40,            # each inventory list during trade
}

HEARING_RANGE_UNITS = 1500.0  # the earshot the adapters derive when the engine reports none
CLOSE_UNITS = 400.0

OPENING = (
    "You play one character in The Elder Scrolls III: Morrowind, speaking aloud with the player. "
    "These rules apply to everything you say. Who you are, what you remember and where you are follow them."
)
CREATURE_OPENING = (
    "You play one creature in The Elder Scrolls III: Morrowind, reacting aloud to the player. "
    "These rules apply to everything you do and say. Who you are and where you are follow them."
)
EPISTEMIC_BOUNDARY = (
    "Your actor-specific memories, current observations, and attributed records are the evidence for your speech. "
    "Hearing a claim is not proof it happened. Never assume another actor's private memories, the player's journal, "
    "unwitnessed acts, private belongings, or hidden knowledge. Admit uncertainty instead."
)

DIALOGUE_GUIDANCE = (
    "Respond to the player's latest words or what just happened. Let your work, loyalties, and temperament shape "
    "your phrasing. When a specific route, item, or quest detail goes beyond what you know, admit uncertainty "
    "in character. Build on earlier answers instead of repeating them."
)
DEFAULT_NPC_BASE = (
    "You are the NPC {display_name} in the world of The Elder Scrolls III: Morrowind. Speak to the player directly."
)
DEFAULT_CREATURE_BASE = (
    "You are the creature/monster {display_name} in the world of The Elder Scrolls III: Morrowind. "
    "Speak to the player directly with your distinct monster twist."
)

GROUP_TITLES: Dict[str, str] = {
    "greeting": "Greeting the player",
    "memory": "Your history with the player",
    "dunmer": "Dunmer speech",
    "trade": "Trade, gifts and items",
    "romance": "Romance and flirting",
    "travel": "Travel",
    "factions": "Factions and the Great Houses",
    "religion": "Religion",
    "blight": "Ash, weather and the Blight",
    "crime": "Crime, violence and the law",
    "creatures": "Creatures",
    "alchemy": "Alchemy",
}

# Situation rules, matched on how a rule's label starts (the text before its first colon).
# A rule matched by none of these goes to every conversation, so a rule added to the config
# is never dropped.
LABEL_GROUPS: Tuple[Tuple[str, str], ...] = (
    ("MID-CONVERSATION RESUME", "greeting"),
    ("RELATIONSHIP & TRANSACTION CONSISTENCY", "memory"),
    ("DUNMER HONORIFICS", "dunmer"),
    ("GOLD & BARTER", "trade"),
    ("GIVING & REQUESTING ITEMS", "trade"),
    ("ITEM TRANSACTION", "trade"),
    ("RECEPTIVE TRADING", "trade"),
    ("MUTUAL CONSENT", "trade"),
    ("QUEST ITEM", "trade"),
    ("HUMAN LIMITS", "trade"),
    ("TAG MUTUAL EXCLUSIVITY", "trade"),
    ("MANDATORY ITEM TRANSFER", "trade"),
    ("SOCIAL & ROMANTIC", "romance"),
    ("TRAVEL MOTIVATIONS", "travel"),
    ("SILT STRIDER", "travel"),
    ("FACTION & GREAT HOUSE", "factions"),
    ("FACTION RANK", "factions"),
    ("TRIBUNAL VS. IMPERIAL", "religion"),
    ("EXISTENTIAL DREAD", "blight"),
    ("THE ASH AND THE SKY", "blight"),
    ("BLIGHT & SHADOWS", "blight"),
    ("GRITTY REALITY", "crime"),
    ("LAW ENFORCEMENT", "crime"),
    ("REALISTIC MONSTER", "creatures"),
    ("ALCHEMICAL LORE", "alchemy"),
)

# The item-tag rules the game's item exchange relies on that the config rules don't state.
ITEM_TAG_RULES: Tuple[str, ...] = (
    "- TAG MUTUAL EXCLUSIVITY: You are STRICTLY FORBIDDEN from using both '[REQUEST_ITEM: ...]' and "
    "'[GIVE_ITEM: ...]' in the exact same response! If you are requesting an item, ONLY output "
    "'[REQUEST_ITEM: ...]'. Do NOT attach '[GIVE_ITEM: ...]' until the next turn after the item is handed over.",
    "- MANDATORY ITEM TRANSFER EXECUTION (MULTIPLE ITEMS ALLOWED): If you claim or state in your dialogue that "
    "you are giving/handing items or gold to the player (e.g. 'Here, take this iron sword and 5 drakes...'), you "
    "MUST append '[GIVE_ITEM: item_id, count]' for EACH item given at the very end of your response (e.g. "
    "'[GIVE_ITEM: iron_sword, 1] [GIVE_ITEM: gold_001, 5]'). Without this tag, the engine cannot give the item.",
)


def _words(pattern: str) -> "re.Pattern[str]":
    return re.compile(rf"\b(?:{pattern})\b", re.IGNORECASE)


_PLACES = (
    r"balmora|vivec|ald'?ruhn|sadrith mora|caldera|gnisis|maar gan|molag mar|suran|pelagiad|ebonheart|"
    r"hla oad|gnaar mok|khuul|dagon fel|tel branora|tel aruhn|tel mora|tel vos|ald velothi|seyda neen|"
    r"ghostgate|mournhold|solstheim"
)

# Words in the conversation that make a situation group relevant.
GROUP_WORDS: Dict[str, "re.Pattern[str]"] = {
    "trade": _words(
        r"gold|drakes?|septims?|coins?|money|purse|pay|pays|paid|paying|payment|price[sd]?|costs?|"
        r"buy\w*|bought|sell\w*|sold|trade[sd]?|trading|barter\w*|merchants?|offer\w*|gifts?|brib\w*|"
        r"rewards?|give[sn]?|gave|giving|take (?:this|these|it|them)|hand\w* (?:it |them |this )?over|"
        r"here you go|accept\w*|declin\w*|refus\w*"
    ),
    "romance": _words(
        r"love[sdr]?|lovely|loving|lover\w*|kiss\w*|marr\w*|wedding|beautiful|pretty|handsome|cute|gorgeous|darling|"
        r"sweetheart|romanc\w*|romantic\w*|flirt\w*|desire\w*|attract\w*|embrac\w*|hug\w*|wife|husband|"
        r"courtship|court me|seduc\w*|sexy|sex|hot|bed|bedroom|sleep with|night together|company|lonely|"
        r"single|taken|touch\w*|lust\w*|passion\w*|intima\w*|affair\w*|charm\w*|babe"
    ),
    "travel": _words(
        r"travel\w*|journey\w*|roads?|routes?|strider\w*|silt|boats?|ships?|gondol\w*|caravan\w*|"
        r"teleport\w*|guild guide|propylon\w*|maps?|directions?|how (?:do|can) i get|way to|" + _PLACES
    ),
    "factions": _words(
        r"great houses?|hlaalu|redoran|telvanni|dres|indoril|guilds?|fighters|mages|thieves|legion\w*|"
        r"morag tong|camonna tong|blades|ashlanders?|ranks?|promot\w*|join\w*|members?|factions?|"
        r"councilors?|ordinators?"
    ),
    "religion": _words(
        r"tribunal|almsivi|almalexia|sotha sil|temples?|imperial cult|divines?|akatosh|talos|stendarr|mara|"
        r"arkay|dibella|julianos|kynareth|zenithar|pray\w*|gods?|faith\w*|bless\w*|shrines?|pilgrim\w*|"
        r"saints?|daedr\w*|azura|boethiah|mephala|molag bal|malacath|sheogorath|nerevar\w*|incarnate|"
        r"prophec\w*|heretic\w*|lord vivec"
    ),
    "blight": _words(
        r"blight\w*|ash|ashes|ashstorms?|storms?|red mountain|dagoth\w*|sixth house|corprus\w*|sleepers?|"
        r"dreams?|ghostfence|plagues?|diseas\w*|sick\w*|weather|rain\w*|heat|dust\w*"
    ),
    "crime": _words(
        r"steal\w*|stole\w*|theft|thief|thieves|thieving|rob|robs|robbed|robber\w*|murder\w*|kill\w*|"
        r"assassin\w*|smuggl\w*|skooma|moon sugar|contraband|bount(?:y|ies)|guards?|crimes?|criminals?|"
        r"jail\w*|prison\w*|fined|laws?|writs?|blood\w*|dead|death|corpses?|bod(?:y|ies)|fight\w*|"
        r"attack\w*|threat\w*|slaves?|slaver\w*"
    ),
    "creatures": _words(
        r"creatures?|monsters?|beasts?|animals?|hunt\w*|wilderness|caves?|cliff racers?|kagouti|alits?|"
        r"nix|guars?|scribs?|kwama|dreugh\w*|mudcrabs?|rats?|slaughterfish|netch\w*|wol(?:f|ves)|bears?|"
        r"dragons?|daedroths?|undead|ghosts?|skeletons?"
    ),
    "alchemy": _words(
        r"alchem\w*|potions?|ingredients?|herbs?|brew\w*|mortar|pestle|elixirs?|poisons?|cures?|"
        r"remed(?:y|ies)|flora|plants?|mushrooms?|trama|hackle-lo|bloat|fire petal|comberry|marshmerrow|saltrice"
    ),
}

# What the speaker's class or factions make relevant from the first word.
CLASS_GROUPS: Tuple[Tuple[Tuple[str, ...], str], ...] = (
    (("trader", "merchant", "pawnbroker", "smith", "armorer", "clothier", "alchemist", "apothecary",
      "enchanter", "bookseller", "publican"), "trade"),
    (("caravaner", "shipmaster", "gondolier", "guild guide"), "travel"),
    (("priest", "healer", "monk", "pilgrim", "crusader"), "religion"),
    (("guard", "ordinator"), "crime"),
    (("alchemist", "apothecary", "healer"), "alchemy"),
)
FACTION_GROUPS: Tuple[Tuple[Tuple[str, ...], str], ...] = (
    (("temple", "imperial cult"), "religion"),
    (("thieves", "morag tong", "camonna"), "crime"),
)
ASH_PLACES = (
    "ald'ruhn", "ald-ruhn", "maar gan", "ghostgate", "red mountain", "molag amur", "ashlands", "falasmaryon",
    "urshilaku", "ahemmusa", "zainab", "erabenimsun", "valenvaryon", "kogoruhn", "dagoth",
)

# Outdoor sensory grounding by region, matched on the cell name.
AMBIENCE: Tuple[Tuple[Tuple[str, ...], str], ...] = (
    (("seyda neen", "bitter coast", "gnaar mok", "hla oad"),
     "Bitter Coast swamp: choking humidity, sulfur marsh smell, buzz of swamp insects, damp clothes sticking to skin."),
    (("balmora", "caldera", "west gash"),
     "West Gash / Odai River: dry rocky breeze, sound of Odai river rapids, smell of blooming wickwheat and terrace soot."),
    (("ald'ruhn", "ghostgate", "maar gan", "ashlands"),
     "Ashlands / Red Mountain: stinging volcanic grit in the eyes, howling blight wind, sulfuric ash taste on lips."),
    (("vivec", "ebonheart", "ascadian isles", "suran"),
     "Ascadian Isles / canton city: canal breezes, massive multi-tier stone bridges, smell of salted fish, incense from Temple shrines."),
)

# Player renown by reputation; used only when the game reports reputation.
RENOWN: Tuple[Tuple[Optional[int], str], ...] = (
    (5, "UNREMARKABLE STRANGER (Reputation < 5). The player is an unfamiliar traveler in town. Treat them with "
        "natural resident curiosity—ranging from casual greeting, asking what brings them to town, or commenting "
        "on the roads. At neutral or warm disposition (50+), be welcoming, hospitable, and conversational; only "
        "show coldness if disposition is low (<50)."),
    (15, "LOCAL ADVENTURER (Reputation 5-14). The player has begun making a minor name for themselves in local "
         "settlements. Acknowledge them with mild familiarity if relevant to your area or faction."),
    (30, "RESPECTED HERO (Reputation 15-29). The player is well-known across Vvardenfell for significant deeds. "
         "Treat them with genuine respect, healthy professional caution, or faction pride."),
    (None, "RENOWNED CHAMPION / NEREVARINE CANDIDATE (Reputation 30+). The player is a legendary hero of song and "
           "prophecy. Speak with awe, deep deference, or profound historical weight."),
)

_RACE_WORDS: Dict[str, Tuple[str, ...]] = {
    "dunmer": ("dunmer", "dark elf", "dark elves"),
    "altmer": ("altmer", "high elf", "high elves"),
    "bosmer": ("bosmer", "wood elf", "wood elves"),
    "khajiit": ("khajiit",),
    "argonian": ("argonian", "argonians"),
    "nord": ("nord", "nords"),
    "breton": ("breton", "bretons"),
    "redguard": ("redguard", "redguards"),
    "imperial": ("imperial", "imperials"),
    "orc": ("orc", "orcs", "orsimer"),
}
_ITEM_NAME_STOPWORDS = {"common", "cheap", "expensive", "extravagant", "exquisite", "quality", "with", "from"}


@dataclass(frozen=True)
class Speaker:
    """The NPC or creature the player is talking to."""

    npc_id: str
    name: str
    is_creature: bool = False
    personality: Tuple[str, str] = ("", "")  # demeanor and voice; motivations and goals
    canon: Optional[Mapping[str, Any]] = None  # canonical residence and lore, when known


@dataclass(frozen=True)
class Turn:
    """What this turn's situation rules are chosen from."""

    text: str = ""  # the player's words, or the game's notice for this turn
    greeting: bool = False
    recent: Tuple[str, ...] = ()  # the lines just before it in this conversation


@dataclass
class DialogueContext:
    """A conversation's fixed system prompt, plus what has been told so far."""

    system_prompt: str
    groups: Set[str]
    facts: Dict[str, Any]


# --------------------------------------------------------------------------- rules


def rule_group(rule: str) -> str:
    """The situation group of a config rule, or CORE for rules that always apply."""
    head, sep, _ = str(rule).lstrip("-• ").partition(":")
    label = head.strip().upper() if sep else ""
    for prefix, group in LABEL_GROUPS:
        if label.startswith(prefix):
            return group
    return CORE


def _labelled(label: str, text: Any) -> str:
    text = str(text or "").strip()
    return f"- {label}: {text}" if text else ""


def rule_library(configs: Mapping[str, Any]) -> Dict[str, List[str]]:
    """Every NPC rule from the config files, by group, in config order, each once."""
    npc_cfg = configs.get("npc") or {}
    campaign = configs.get("rules") or {}
    library: Dict[str, List[str]] = {}

    def add(group: str, line: Any) -> None:
        line = str(line or "").strip()
        if line and line not in library.setdefault(group, []):
            library[group].append(line)

    add(CORE, _labelled("Dialogue & Tone", npc_cfg.get("dialogue_guidelines")))
    add(CORE, _labelled("General Formatting", campaign.get("strict_formatting")))
    for rule in (npc_cfg.get("system_templates") or {}).get("npc_constraints") or []:
        add(rule_group(rule), rule)
    for direction in (configs.get("mod") or {}).get("custom_directions") or []:
        add("romance" if GROUP_WORDS["romance"].search(str(direction)) else CORE, direction)
    add("romance", _labelled("Relationship Guidelines", npc_cfg.get("romance_guidelines")))
    for rule in ITEM_TAG_RULES:
        add("trade", rule)
    if CORE in library:  # npc-engine: the standard replaces the overlapping tone rules
        library[CORE] = _npc_mind_filter(library[CORE])
    return library


def _creature_rules(configs: Mapping[str, Any]) -> List[str]:
    creature = configs.get("creature") or {}
    lines = [
        _labelled("Dialogue Guidelines", creature.get("dialogue_guidelines")),
        _labelled("Behavior Rules", creature.get("creature_behaviors")),
        _labelled("Humor", (configs.get("rules") or {}).get("humor_profile")),
    ]
    lines += [str(rule).strip() for rule in (creature.get("system_templates") or {}).get("creature_constraints") or []]
    for direction in (configs.get("mod") or {}).get("custom_directions") or []:
        if not GROUP_WORDS["romance"].search(str(direction)):
            lines.append(str(direction).strip())
    return [line for line in lines if line]


def _races_in(text: str) -> Set[str]:
    lowered = str(text).lower().replace("_", " ")
    return {
        race for race, words in _RACE_WORDS.items()
        if any(re.search(rf"\b{re.escape(word)}\b", lowered) for word in words)
    }


def race_key(race: Any) -> Optional[str]:
    found = _races_in(str(race or ""))
    return next(iter(found)) if len(found) == 1 else None


def race_speech(guidelines: Any, race: Any) -> str:
    """The part of the pronunciation guidelines about this race. All of it when the text is not
    written race by race; nothing when it says nothing about this race."""
    text = str(guidelines or "").strip()
    key = race_key(race)
    pieces: List[str] = []
    by_race = False
    for sentence in re.split(r"(?<=[.!?])\s+(?=[A-Z])", text):
        parts = sentence.split(";") if len(_races_in(sentence)) > 1 else [sentence]
        for part in parts:
            part = part.strip()
            head, sep, tail = part.partition(":")
            if sep and not _races_in(head) and _races_in(tail):
                part = tail.strip()
            races = _races_in(part)
            if not races:
                continue
            by_race = True
            if key in races:
                pieces.append(part if part.endswith((".", "!", "?")) else part + ".")
    return " ".join(pieces) if by_race else text


# --------------------------------------------------------------------------- reading the observation


def _key(value: Any) -> str:
    return str(value or "").strip().lower()


def _int(value: Any) -> Optional[int]:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _float(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _clip(text: Any, limit: int) -> str:
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    return cut[: end + 1] if end > limit // 2 else cut.rstrip() + "..."


def _cell(observation: Mapping[str, Any]) -> str:
    location = observation.get("location") or {}
    player = observation.get("player") or {}
    return str(location.get("cell") or player.get("cell") or "").strip()


def _items(raw: Any) -> List[Mapping[str, Any]]:
    return [item for item in raw or [] if isinstance(item, Mapping)]


def _item_counts(raw: Any) -> Dict[str, Tuple[str, int, str]]:
    counts: Dict[str, Tuple[str, int, str]] = {}
    for item in _items(raw):
        item_id = str(item.get("id") or item.get("name") or "").strip()
        if not item_id:
            continue
        previous = counts.get(item_id.lower())
        count = _int(item.get("count"))
        count = 1 if count is None else count
        counts[item_id.lower()] = (
            str(item.get("name") or item_id),
            (previous[1] if previous else 0) + count,
            item_id,
        )
    return counts


def _item_lines(raw: Any) -> List[str]:
    entries = list(_item_counts(raw).values())
    lines = [f"- {name} x{count} (ID: {item_id})" for name, count, item_id in entries[: LIMITS["items"]]]
    if len(entries) > LIMITS["items"]:
        lines.append(f"- ...and {len(entries) - LIMITS['items']} more")
    return lines or ["- Empty"]


def _faction_names(raw: Any, *, with_rank: bool = False) -> List[str]:
    names = []
    for faction in raw or []:
        if not isinstance(faction, Mapping) or not faction.get("name"):
            continue
        rank = faction.get("rank_name")
        names.append(f"{faction['name']} ({rank})" if with_rank and rank else str(faction["name"]))
    return names


def _people(observation: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """NPCs, creatures and bodies near the speaker, nearest first, without the speaker or the player."""
    target = observation.get("target") or {}
    player = observation.get("player") or {}
    skip = {_key(target.get("id")), _key(target.get("name")), _key(player.get("id")), _key(player.get("name")), "player", ""}
    seen: Set[str] = set()
    people: List[Dict[str, Any]] = []
    for entity in observation.get("nearby_entities") or []:
        if not isinstance(entity, Mapping):
            continue
        dead = entity.get("alive") is False
        if entity.get("kind") not in ("npc", "creature") and not dead:
            continue
        name = str(entity.get("name") or entity.get("id") or "").strip()
        identity = _key(entity.get("id")) or _key(name)
        if _key(name) in skip or identity in skip or identity in seen:
            continue
        seen.add(identity)
        distance = _float(entity.get("distance"))
        hearing = entity.get("hearing") if isinstance(entity.get("hearing"), Mapping) else {}
        earshot = hearing.get("possible")
        if earshot is None:
            earshot = distance is not None and distance <= HEARING_RANGE_UNITS
        people.append({
            "name": name,
            "kind": entity.get("kind"),
            "dead": dead,
            "distance": distance,
            "earshot": bool(earshot),
        })
    people.sort(key=lambda person: (person["distance"] is None, person["distance"] or 0.0))
    return people


def disposition_label(value: int) -> str:
    if value <= 20:
        return "Hostile / Despises you"
    if value < 50:
        return "Guarded / Cautious"
    if value <= 74:
        return "Friendly / Warm & Receptive"
    if value <= 89:
        return "Very Warm / Fond & Highly Helpful"
    return "Adoring / Deeply Affectionate & Devoted"


def _a(words: str) -> str:
    return ("an " if words[:1].lower() in "aeiou" else "a ") + words


def _identity(entity: Mapping[str, Any]) -> str:
    race = str(entity.get("race") or "").strip()
    if race.islower():  # OpenMW sends the record ID, e.g. "dark elf"
        race = race.title()
    words = " ".join([str(entity.get("gender") or "").strip(), race, str(entity.get("class") or "").strip()]).split()
    if not words:
        return ""
    level = _int(entity.get("level"))
    return _a(" ".join(words)) + (f", level {level}" if level else "")


# --------------------------------------------------------------------------- choosing situation rules


def _mentions_an_item(text: str, *inventories: Any) -> bool:
    spoken = set(re.findall(r"[a-z']{4,}", text.lower()))
    for inventory in inventories:
        for item in _items(inventory):
            words = set(re.findall(r"[a-z']{4,}", str(item.get("name") or "").lower())) - _ITEM_NAME_STOPWORDS
            if words & spoken:
                return True
    return False


def _has_history(memory: Mapping[str, Any]) -> bool:
    return bool(memory.get("long_term_summary") or memory.get("intermediate_chunks") or memory.get("permanent_entries"))


def situation_groups(
    speaker: Speaker,
    observation: Mapping[str, Any],
    memory: Mapping[str, Any],
    turn: Turn,
) -> Set[str]:
    """The situation rule groups this NPC, this scene and these words call for."""
    if speaker.is_creature:
        return set()
    target = observation.get("target") or {}
    player = observation.get("player") or {}
    groups: Set[str] = set()

    spoken = " ".join([turn.text, *turn.recent])
    groups.update(group for group, words in GROUP_WORDS.items() if words.search(spoken))
    if _mentions_an_item(spoken, player.get("inventory"), target.get("inventory")):
        groups.add("trade")

    job = _key(target.get("class"))
    for words, group in CLASS_GROUPS:
        if any(word in job for word in words):
            groups.add(group)
    factions = " ".join(_faction_names(target.get("factions"))).lower()
    if factions:
        groups.add("factions")
        for words, group in FACTION_GROUPS:
            if any(word in factions for word in words):
                groups.add(group)
    if race_key(target.get("race")) == "dunmer":
        groups.add("dunmer")

    weather = _key((observation.get("environment") or {}).get("weather"))
    if any(place in _cell(observation).lower() for place in ASH_PLACES) or "ash" in weather or "blight" in weather:
        groups.add("blight")
    if (_int(player.get("bounty")) or 0) > 0:
        groups.add("crime")
    people = _people(observation)
    if any(person["dead"] for person in people):
        groups.add("crime")
    if any(person["kind"] == "creature" and person["earshot"] and not person["dead"] for person in people):
        groups.add("creatures")

    history = _has_history(memory)
    if history or turn.recent:
        groups.add("memory")
    if turn.greeting:
        groups.add("greeting")
    remembered = " ".join([str(memory.get("long_term_summary") or ""), *map(str, memory.get("intermediate_chunks") or [])])
    disposition = _int(target.get("disposition"))
    is_child = "child" in " ".join([_key(target.get("race")), _key(target.get("class")), _key((speaker.canon or {}).get("race"))])
    if is_child:
        groups.discard("romance")
    elif GROUP_WORDS["romance"].search(remembered) or (disposition is None or disposition >= 40):
        groups.add("romance")
    return groups


def _rule_blocks(library: Mapping[str, List[str]], groups: Iterable[str]) -> List[str]:
    wanted = set(groups)
    lines: List[str] = []
    for group, title in GROUP_TITLES.items():
        if group in wanted and library.get(group):
            lines += [f"### {title}"] + list(library[group])
    return lines


def _inventory_blocks(observation: Mapping[str, Any]) -> List[str]:
    player = observation.get("player") or {}
    target = observation.get("target") or {}
    lines: List[str] = []
    if player.get("inventory") is not None:
        lines += ["### Player Inventory"] + _item_lines(player.get("inventory"))
    if target.get("inventory") is not None:
        lines += ["### Target Inventory"] + _item_lines(target.get("inventory"))
    return lines


# --------------------------------------------------------------------------- the prompt sections


def _card(speaker: Speaker, target: Mapping[str, Any], configs: Mapping[str, Any], trade: bool) -> List[str]:
    if speaker.is_creature:
        base = ((configs.get("creature") or {}).get("system_templates") or {}).get("creature_base") or DEFAULT_CREATURE_BASE
    else:
        base = ((configs.get("npc") or {}).get("system_templates") or {}).get("npc_base") or DEFAULT_NPC_BASE
    lines = [str(base).replace("{display_name}", speaker.name)]
    identity = _identity(target)
    if identity:
        lines.append(f"- You are {identity}.")
    factions = _faction_names(target.get("factions"), with_rank=True)
    if factions:
        lines.append("- Your faction: " + ", ".join(factions) + ".")
    disposition = _int(target.get("disposition"))
    if disposition is not None:
        lines.append(f"- Your disposition toward the player: {disposition} ({disposition_label(disposition)}).")
    if not speaker.is_creature:
        speech = race_speech((configs.get("npc") or {}).get("accent_guidelines"), target.get("race"))
        if speech:
            lines.append(f"- Pronunciation & Dialects: {speech}")

    canon = speaker.canon or {}
    if canon.get("source_kind") == "tes3_dossier":
        lines.append("## Exact winning game records (not a live inventory, ownership claim, current activity or personal memory)")
        if canon.get("home_details"):
            lines.append(f"- {canon['home_details']}")
        if canon.get("recorded_place"):
            lines.append(f"- Recorded placement: {canon['recorded_place']}. Do not infer ownership, residence, or current presence from this alone.")
        if canon.get("services"):
            lines.append(f"- Base service flags: {canon['services']}. Not proof of current stock, price, willingness or a completed service.")
        if canon.get("canon_facts"):
            lines.append(f"- Actor-specific unconditional authored public dialogue (source evidence only): {canon['canon_facts']}")
    elif canon:
        lines.append("CANONICAL RESIDENCE & LORE (GROUND TRUTH - YOU MUST OBEY THIS):")
        if canon.get("home_details"):
            lines.append(f"- {canon['home_details']}")
        if canon.get("residence"):
            lines.append(f"- Permanent Residence: {canon['residence']}")
        if canon.get("implicit_home_rule"):
            lines.append(f"- Natural Spatial Speech: {canon['implicit_home_rule']}")
        if canon.get("neighborhood_matrix"):
            lines.append(f"- Local Social Matrix & Neighborhood Dynamics: {canon['neighborhood_matrix']}")
        if canon.get("material_desires"):
            lines.append(f"- Material Desires & Everyday Needs: {canon['material_desires']}")
        if canon.get("canon_facts"):
            lines.append(f"- Personal Canon & Vanilla Lore: {canon['canon_facts']}")
        if canon.get("cell") and canon.get("residence"):
            lines.append(
                f"- As an established resident of {canon['cell']}, recognize your home ({canon['residence']}) "
                "and town naturally. NEVER deny owning your home or living here!"
            )

    demeanor, goals = (str(part or "").strip() for part in speaker.personality)
    if demeanor or goals:
        lines.append("YOUR UNIQUE STICKY CHARACTER SHEET (You MUST play according to this profile):")
        if demeanor:
            lines.append(f"- Demeanor & Voice: {demeanor}")
        if goals:
            lines.append(f"- Motivations & Long-term Goals: {goals}")

    if not trade:
        carried = [name for name, _, _ in _item_counts(target.get("inventory")).values()][: LIMITS["carried"]]
        if carried:
            lines.append("- You carry: " + ", ".join(carried) + ".")
    return lines


def _memory_lines(memory: Mapping[str, Any]) -> List[str]:
    lines: List[str] = []
    permanent = [str(entry).strip() for entry in memory.get("permanent_entries") or [] if str(entry).strip()]
    if permanent:
        lines.append("### Permanent memories (unforgettable facts)")
        lines += [f"- {_clip(entry, LIMITS['permanent_chars'])}" for entry in permanent[-LIMITS["permanent"]:]]
    summary = str(memory.get("long_term_summary") or "").strip()
    if summary:
        lines += ["### What you remember about the player", _clip(summary, LIMITS["summary_chars"])]
    chunks = [str(chunk).strip() for chunk in memory.get("intermediate_chunks") or [] if str(chunk).strip()]
    if chunks:
        lines.append("### Recent events with the player")
        lines += [f"- {_clip(chunk, LIMITS['chunk_chars'])}" for chunk in chunks[-LIMITS["chunks"]:]]
    return lines


def _renown(reputation: Optional[int]) -> str:
    for ceiling, text in RENOWN:
        if ceiling is None or reputation < ceiling:
            return text
    return ""


def _scene(observation: Mapping[str, Any]) -> List[str]:
    lines: List[str] = []
    cell = _cell(observation)
    if cell:
        ambience = "" if "," in cell else next(
            (text for places, text in AMBIENCE if any(place in cell.lower() for place in places)), ""
        )
        lines.append(f"- Location: {cell}." + (f" {ambience}" if ambience else ""))

    env_info = observation.get("environment") if isinstance(observation.get("environment"), Mapping) else {}
    game_time = str(env_info.get("game_time") or "").strip()
    weather = str(env_info.get("weather") or "").strip()
    tw_bits = []
    if game_time and game_time.lower() != "unknown":
        tw_bits.append(game_time)
    if weather and weather.lower() != "unknown":
        tw_bits.append(weather)
    if tw_bits:
        lines.append("- Time & weather: " + ", ".join(tw_bits) + ".")

    player = observation.get("player") or {}
    identity = _identity({k: player.get(k) for k in ("race", "gender")})
    if identity:
        line = "- The person addressing you: " + identity + "."
        gear = [str(item.get("name") or item.get("id")) for item in _items(player.get("equipment"))][: LIMITS["gear"]]
        if gear:
            line += " Wearing: " + ", ".join(gear) + "."
        if player.get("is_sneaking") is True:
            line += " Currently sneaking."
        lines.append(line)
    # Player name, profession, faction rank, bounty and reputation are game-state
    # metadata, not automatically known to this actor; actor memory may supply them.

    if observation.get("nearby_entities"):
        people = _people(observation)
        within = [person for person in people if person["earshot"] and not person["dead"]][: LIMITS["people"]]
        if within:
            described = []
            for person in within:
                notes = ["creature"] if person["kind"] == "creature" else []
                if person["distance"] is not None and person["distance"] <= CLOSE_UNITS:
                    notes.append("close by")
                described.append(person["name"] + (f" ({', '.join(notes)})" if notes else ""))
            lines.append("- Within earshot: " + ", ".join(described) + ".")
        else:
            lines.append("- Nobody else is within earshot.")
        dead = [person["name"] for person in people if person["dead"] and person["earshot"]][: LIMITS["dead"]]
        if dead:
            lines.append("- Dead bodies here: " + ", ".join(dead) + ".")
    return lines


def _unique(entries: Iterable[str]) -> List[str]:
    """Entries in order, each once, keeping its latest position."""
    entries = [entry for entry in entries if entry]
    seen: Set[str] = set()
    kept: List[str] = []
    for entry in reversed(entries):
        if entry not in seen:
            seen.add(entry)
            kept.append(entry)
    return list(reversed(kept))


_CONVERSATION_MARKERS = ("spoke with", "handed over", "refused to give", "declined", " gave ")


def _recent_events(action_log: Mapping[str, Any], speaker_name: str) -> List[str]:
    """The latest action-log events, each once, without the records of this NPC's own
    conversation, which the NPC already has in its history."""
    name = _key(speaker_name)

    def own_conversation(entry: str) -> bool:
        lowered = entry.lower()
        return bool(name) and name in lowered and any(marker in lowered for marker in _CONVERSATION_MARKERS)

    entries = (str(entry).strip() for entry in action_log.get("short_term") or [])
    return [entry for entry in _unique(entries) if not own_conversation(entry)][-LIMITS["events"]:]


def _npc_action_evidence(action_log: Mapping[str, Any]) -> Dict[str, Any]:
    """Legacy action logs have neither per-event witnesses nor source provenance.
    Actor-specific world knowledge and memory are injected independently; no text
    similarity, current proximity, or name match can authorize these global logs.
    """
    return {}


def actor_turn_evidence(speaker, observation, turn):
    """Actor-scoped retrieval for the first as well as later dialogue turns."""
    return _npc_mind_turn(speaker, observation, turn)


def retrieve_turn_knowledge(world_id, prompt, narrator_mem, npc_mem, npc_id, *,
                            retrieve, recall, search_db, search_custom):
    """Scope retrieval before any text is considered for the provider payload."""
    lines = []
    if npc_id == "Narrator":
        for label, entries in (
            ("Relevant Global Knowledge", retrieve(prompt, narrator_mem.get("permanent_entries", []))),
            ("Game Database Factsheet (ESM/ESP Records Referenced)", search_db(world_id, prompt)),
            ("Custom Lore & Mod Information", search_custom(world_id, prompt)),
        ):
            if entries:
                lines.extend([f"### {label}", *(f"- {entry}" for entry in entries), ""])
        return lines
    recent = [str(m.get("text") or "") for m in (npc_mem.get("short_term") or [])[-4:]
              if isinstance(m, Mapping)]
    heard = recall(world_id, npc_id, text=prompt, exclude=recent)
    if heard:
        lines.extend(["### Things you remember hearing (word for word; these are claims, not proof)",
                      *(f"- {entry}" for entry in heard), ""])
    if npc_mem.get("permanent_entries"):
        remembered = retrieve(prompt, npc_mem["permanent_entries"])
        if remembered:
            lines.extend(["### Deep Memory of This Relationship", *(f"- {entry}" for entry in remembered), ""])
    return lines


# --------------------------------------------------------------------------- conversation


def _facts(observation: Mapping[str, Any], action_log: Mapping[str, Any], speaker_name: str) -> Dict[str, Any]:
    player = observation.get("player") or {}
    target = observation.get("target") or {}
    people = _people(observation)
    return {
        "player_items": _item_counts(player.get("inventory")),
        "npc_items": _item_counts(target.get("inventory")),
        "disposition": _int(target.get("disposition")),
        "bounty": None,  # engine-only numeric stat; actor knowledge is separate
        "earshot": sorted(person["name"] for person in people if person["earshot"] and not person["dead"]),
        "dead": sorted(person["name"] for person in people if person["dead"] and person["earshot"]),
        "events": _recent_events(_npc_action_evidence(action_log), speaker_name),
    }


def _item_changes(owner: str, before: Mapping[str, Tuple[str, int, str]], after: Mapping[str, Tuple[str, int, str]]) -> List[str]:
    gained, lost = [], []
    for key in sorted(set(before) | set(after)):
        old = before.get(key, ("", 0, key))
        new = after.get(key, ("", 0, key))
        change = new[1] - old[1]
        name, item_id = new[0] or old[0], new[2] or old[2]
        if change > 0:
            gained.append(f"{name} x{change} (ID: {item_id})")
        elif change < 0:
            lost.append(f"{name} x{-change} (ID: {item_id})")
    lines = []
    if gained:
        lines.append(f"- {owner} gained: " + ", ".join(gained) + ".")
    if lost:
        lines.append(f"- {owner} lost: " + ", ".join(lost) + ".")
    return lines


def _changes(before: Mapping[str, Any], after: Mapping[str, Any], *, items: bool) -> List[str]:
    lines: List[str] = []
    if items:
        lines += _item_changes("The player", before["player_items"], after["player_items"])
        lines += _item_changes("You", before["npc_items"], after["npc_items"])
    if after["disposition"] is not None and after["disposition"] != before["disposition"]:
        lines.append(f"- Your disposition toward the player is now {after['disposition']} ({disposition_label(after['disposition'])}).")
    if after["bounty"] is not None and after["bounty"] != before["bounty"]:
        lines.append(f"- The player's bounty is now {after['bounty']} septims.")
    arrived = [name for name in after["earshot"] if name not in before["earshot"]]
    left = [name for name in before["earshot"] if name not in after["earshot"]]
    died = [name for name in after["dead"] if name not in before["dead"]]
    if arrived:
        lines.append("- Now within earshot: " + ", ".join(arrived) + ".")
    if left:
        lines.append("- No longer within earshot: " + ", ".join(left) + ".")
    if died:
        lines.append("- Now dead: " + ", ".join(died) + ".")
    lines += [f"- Just happened: {_clip(event, LIMITS['event_chars'])}" for event in after["events"] if event not in before["events"]]
    return ["### What changed since you last spoke"] + lines if lines else []


def start_context(
    speaker: Speaker,
    observation: Mapping[str, Any],
    memory: Mapping[str, Any],
    action_log: Mapping[str, Any],
    quest_log: Mapping[str, Any],
    configs: Mapping[str, Any],
    turn: Turn,
    custom_prompt: str = "",
    dm_direction: str = "",
) -> DialogueContext:
    """The fixed system prompt for a new conversation."""
    target = observation.get("target") or {}
    groups = situation_groups(speaker, observation, memory, turn)
    trade = "trade" in groups
    library = {} if speaker.is_creature else rule_library(configs)
    out: List[str]
    if speaker.is_creature:
        out = [
            CREATURE_OPENING,
            DIALOGUE_GUIDANCE,
            EPISTEMIC_BOUNDARY,
            "",
            "## How you behave",
            *_creature_rules(configs),
            "- VOCAL EMOTION & DELIVERY: Speak aloud with vivid, felt emotion—snarling pride, sly amusement, ancient weariness, eerie dread, or sharp impatience—never flat monotone. Put all feeling directly into spoken rhythm, natural contractions, brief interjections ('Hah!', 'Listen...', 'Enough!'), and expressive punctuation ('!', '?', '...', commas) so the voice rises and pauses naturally.",
            "- Speak naturally. Brief greetings can stay brief. For a substantive question, give a coherent answer with a few clear sentences when you have real information; do not pad it for the sake of length.",
            "- ENGINE ACTION TAGS (OPTIONAL): Only when your spoken reply explicitly changes your attitude, agrees to follow/wait, flees, attacks, gives an item/gold you carry, or requests an item/gold the player carries, append one trailing tag at the very end: [DISP:+5], [DISP:-10], [AI:FOLLOW], [AI:STOP_FOLLOW], [AI:FLEE], [AI:COMBAT], [GIVE_ITEM: item_id, count], or [REQUEST_ITEM: item_id, count].",
        ]
    else:
        out = [
            OPENING,
            DIALOGUE_GUIDANCE,
            EPISTEMIC_BOUNDARY,
            "",
            "## How you speak",
            *library.get(CORE, []),
            "- VOCAL EMOTION & DELIVERY: Let genuine emotion color your voice—warmth, amusement, irritation, awe, dread, pride, or urgency matching your mood and disposition. Since stage directions are forbidden, put all feeling directly into spoken phrasing, natural contractions, brief human reactions ('Hah!', 'Wait,', 'Oh,', 'By the Three...', 'Tch,'), and expressive punctuation ('!', '?', '...', commas) so your voice rises, hesitates, and hits emphasis aloud instead of sounding flat.",
            "- Speak naturally. Brief greetings can stay brief. For a substantive question, give a coherent answer with a few clear sentences when you have real information; do not pad it for the sake of length.",
            "- ENGINE ACTION TAGS (OPTIONAL): Only when your spoken reply explicitly changes your attitude, agrees to follow/wait, flees, attacks, reports a crime, writes a note/letter/writ for the player, teaches a spell, inducts/promotes them in your faction, assigns a local task, or marks a task complete, append one trailing tag at the very end: [DISP:+5], [DISP:-10], [AI:FOLLOW], [AI:STOP_FOLLOW], [AI:FLEE], [AI:COMBAT], [CRIME:25], [NOTE: Title | Written text], [SPELL: spell name], [FACTION_JOIN: faction name], [FACTION_PROMOTE: faction name], [QUEST: Task Title | Objective], or [QUEST_COMPLETE: Task Title].",
            "- SERVICE TAGS (OPTIONAL, only what your station allows): [HEAL] when you, a healer or priest, actually tend the player's wounds; [PARDON] when you, a guard, accept their fine and drop the charges against them (ask for the gold first with [REQUEST_ITEM: gold_001, amount]); [TRAIN: skill name] when you, a trainer in that skill, teach them one lesson after they paid. Only induct or promote into a faction you belong to. The game checks every tag; one you cannot honestly perform simply does nothing.",
        ]
    if str(custom_prompt or "").strip():
        out += ["", "### Custom Mod Instructions", str(custom_prompt).strip()]
    if str(dm_direction or "").strip():
        out += ["", "## Game Master Direction (Hidden — stay in character; never mention a Game Master or DM)", str(dm_direction).strip()]
    lore = str((configs.get("lore") or {}).get("general_lore") or "").strip()
    if lore:
        out += ["", "## The world", lore]
    out += ["", "## Who you are"] + _card(speaker, target, configs, trade)
    remembered = _memory_lines(memory)
    if remembered:
        out += ["", "## What you remember"] + remembered
    out += ["", "## Where you are"] + _scene(observation)
    situation = _rule_blocks(library, groups)
    if trade:
        situation += _inventory_blocks(observation)
    if situation:
        out += ["", "## Also for this conversation"] + situation
    return DialogueContext(
        system_prompt="\n".join(_npc_mind_shape(out, speaker, observation, memory, _npc_action_evidence(action_log))
                                + _world_mind(speaker, observation)).strip(),  # npc-engine + world-engine
        groups=groups, facts=_facts(observation, action_log, speaker.name)
    )


def continue_context(
    context: DialogueContext,
    speaker: Speaker,
    observation: Mapping[str, Any],
    memory: Mapping[str, Any],
    action_log: Mapping[str, Any],
    configs: Mapping[str, Any],
    turn: Turn,
) -> List[str]:
    """Lines for this turn's message: rules that just became relevant and what changed since
    the last turn. Records them in ``context`` so nothing is told twice."""
    groups = situation_groups(speaker, observation, memory, turn)
    new_groups = groups - context.groups
    lines = _rule_blocks(rule_library(configs), new_groups) if new_groups and not speaker.is_creature else []
    if "trade" in new_groups:
        lines += _inventory_blocks(observation)
    facts = _facts(observation, action_log, speaker.name)
    lines += _changes(context.facts, facts, items="trade" in context.groups)
    lines += actor_turn_evidence(speaker, observation, turn)  # actor-specific facts for what was just asked
    context.groups |= groups
    context.facts = facts
    return lines


def conversation_messages(history: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """The conversation as the model reads it: every exchange, but one repeated word for word
    (a vanilla topic clicked twice) only once, at its latest position."""
    exchanges: List[Tuple[Dict[str, Any], ...]] = []
    index = 0
    while index < len(history):
        message = dict(history[index])
        following = history[index + 1] if index + 1 < len(history) else None
        if message.get("role") == "user" and isinstance(following, Mapping) and following.get("role") == "model":
            exchanges.append((message, dict(following)))
            index += 2
        else:
            exchanges.append((message,))
            index += 1
    seen: Set[Tuple[Tuple[str, str], ...]] = set()
    kept: List[Tuple[Dict[str, Any], ...]] = []
    for exchange in reversed(exchanges):
        key = tuple((str(m.get("role")), str(m.get("text", "")).strip()) for m in exchange)
        if len(exchange) == 2 and key in seen:
            continue
        seen.add(key)
        kept.append(exchange)
    return [message for exchange in reversed(kept) for message in exchange]


# --------------------------------------------------------------------------- listen, scene description & baseline personality

LISTEN_LIMITS: Dict[str, int] = {
    "participants": 6,
    "sheet_chars": 550,
    "relationships_chars": 700,
    "env_chars": 1500,
    "custom_chars": 1400,
    "mod_directions": 4,
    "mod_direction_chars": 180,
    "events": 4,
    "event_chars": 220,
    "deeds_chars": 450,
    "journal": 4,
    "journal_chars": 220,
    "db_refs": 4,
    "custom_lore": 3,
    "lore_chars": 180,
}

SCENE_DESC_LIMITS: Dict[str, int] = {
    "dm_chars": 900,
    "custom_chars": 600,
    "mod_directions": 4,
    "mod_direction_chars": 180,
    "env_chars": 1600,
    "events": 5,
    "event_chars": 220,
    "deeds_chars": 450,
    "journal": 4,
    "journal_chars": 220,
}

LISTEN_MULTI_RULES: Tuple[str, ...] = (
    "You write a short overheard conversation between residents of Third Era Vvardenfell "
    "(The Elder Scrolls III: Morrowind).",
    "- Format: Output ONLY spoken dialogue in the exact format 'Speaker Name: spoken line', "
    "one speaker per line, 3 to 6 total lines.",
    "- Subtitles: Keep every sentence under 16 words (1 to 2 short sentences per line) so HUD subtitles never clip.",
    "- Pure speech only: No stage directions, no *actions* or sound effects, no narrator commentary, "
    "no [TAGS], and no generic weather filler.",
    "- Strict grounding: ONLY the listed participants are present and allowed to speak. Never invent "
    "bystanders, guards, or unlisted objects. Let hearsay sound like hearsay.",
    "- Keep the thread: Respond to the preceding line and move the topic forward with a fresh detail or viewpoint.",
    "- Natural cadence & emotion: Vary speaker order organically (never mechanical A -> B -> C -> A -> B -> C). "
    "Deliver lines with vivid spoken feeling—banter, annoyance, dread, laughter, or urgency—using natural contractions, "
    "brief reactions ('Hah!', 'Wait,', 'By the Three...'), and expressive punctuation ('!', '?', '...', commas) so voices sound alive, never flat. "
    "Root dialogue in each speaker's race, class, faction, work, debts, local rumors, or immediate events—never "
    "unprovoked generic stranger or outlander small talk.",
    "- Creatures: If a listed speaker is a creature, undead, ghost, construct, or Daedra, output only pure spoken words matching its nature "
    "(no *hiss*, *click*, or sound effects).",
)

LISTEN_SOLO_RULES: Tuple[str, ...] = (
    "You write a brief private mutter by one resident of Third Era Vvardenfell "
    "(The Elder Scrolls III: Morrowind).",
    "- Format: Output ONLY 1 to 2 spoken lines in the exact format 'Speaker Name: spoken line'.",
    "- Subtitles: Keep every sentence under 16 words so HUD subtitles never clip.",
    "- Pure speech only: No stage directions, no *actions* or sound effects, no narrator commentary, "
    "no [TAGS], and no generic weather filler.",
    "- Expressive delivery: Put genuine mood into spoken phrasing, contractions, and expressive punctuation "
    "('!', '?', '...', commas) so the voice sounds alive and felt rather than flat.",
    "- Strict grounding: The speaker is alone. Never invent bystanders, guards, or unlisted characters.",
    "- Stay rooted in the speaker's race, class, faction, daily work, or immediate events—never generic outlander chatter.",
    "- Creatures: If the speaker is a creature, undead, ghost, construct, or Daedra, output only pure spoken words matching its nature "
    "(no *hiss*, *click*, or sound effects).",
)

SCENE_DESCRIPTION_RULES: Tuple[str, ...] = (
    "You are an atmospheric narrator for Third Era Vvardenfell (The Elder Scrolls III: Morrowind).",
    "- Length & voice: Write strictly 2 to 3 vivid, grounded sentences in plain third-person present tense.",
    "- Zero meta chatter: Never mention a Game Master, DM, prompt, interface, or yourself "
    "(no 'I', 'me', 'my', 'we', 'our'), and never break the fourth wall.",
    "- Plain prose only: No headings, bullet points, markdown, *asterisks*, or [TAGS].",
    "- Stay fresh: Never repeat prior scene descriptions—focus on immediate ambient sights, sounds, "
    "smells, lighting, weather, or subtle movement.",
    "- Strict grounding: Mention ONLY characters, creatures, gear, structures, and events explicitly "
    "present in the scene context, recent actions, or quests below. Never invent unlisted NPCs, guards, or objects.",
)


def _clip_block(text: Any, limit: int) -> str:
    """Compact multi-line text while keeping line structure and bounding character length."""
    lines = [" ".join(line.split()) for line in str(text or "").splitlines()]
    compact = "\n".join(line for line in lines if line)
    if len(compact) <= limit:
        return compact
    cut = compact[:limit]
    nl = cut.rfind("\n")
    if nl > limit // 2:
        return cut[:nl].rstrip()
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    return cut[: end + 1] if end > limit // 2 else cut.rstrip() + "..."


def _extract_recent_actions(
    action_log: Mapping[str, Any] | None,
    *,
    limit_count: int,
    limit_chars: int,
) -> List[str]:
    if not isinstance(action_log, Mapping):
        return []
    entries = [str(item).strip() for item in action_log.get("short_term") or [] if str(item).strip()]
    return [_clip(item, limit_chars) for item in _unique(entries)[-limit_count:]]


def _extract_journal_lines(
    quest_log: Mapping[str, Any] | None,
    *,
    limit_count: int,
    limit_chars: int,
) -> List[str]:
    if not isinstance(quest_log, Mapping):
        return []
    entries = [str(chunk).strip() for chunk in quest_log.get("intermediate_chunks") or [] if str(chunk).strip()]
    entries += [
        entry[8:].strip()
        for entry in quest_log.get("short_term") or []
        if isinstance(entry, str) and entry.startswith("Journal:") and entry[8:].strip()
    ]
    return [_clip(item, limit_chars) for item in _unique(entries)[-limit_count:]]


def _mod_directions(
    configs: Mapping[str, Any] | None,
    *,
    limit_count: int,
    limit_chars: int,
) -> List[str]:
    if not isinstance(configs, Mapping):
        return []
    mod_cfg = configs.get("mod")
    if not isinstance(mod_cfg, Mapping):
        return []
    out: List[str] = []
    for raw in mod_cfg.get("custom_directions") or []:
        text = str(raw or "").strip()
        if not text or GROUP_WORDS["romance"].search(text):
            continue
        cleaned = text.lstrip("-• ").strip()
        if cleaned:
            out.append(f"- {_clip(cleaned, limit_chars)}")
        if len(out) >= limit_count:
            break
    return out


def build_listen_scene_prompt(
    *,
    npc_names: Sequence[str],
    participant_sheets: Sequence[str],
    is_continue: bool = False,
    custom_sys_prompt: str = "",
    action_log: Mapping[str, Any] | None = None,
    quest_log: Mapping[str, Any] | None = None,
    env_context: str = "",
    db_ref_entries: Sequence[str] | None = None,
    custom_lore_entries: Sequence[str] | None = None,
    configs: Mapping[str, Any] | None = None,
    stealth_context: str | None = None,
    participant_relationships: str | None = None,
) -> str:
    """Lean, prefix-friendly Third Era Vvardenfell prompt for overheard and radiant NPC scenes."""
    # Untyped records/quest logs cannot establish shared audience knowledge. Actual
    # place observations and per-actor evidence are supplied through scoped context.
    action_log, quest_log, db_ref_entries, custom_lore_entries = {}, {}, [], []
    names = [str(name).strip() for name in (npc_names or ()) if str(name).strip()][: LISTEN_LIMITS["participants"]]
    solo = len(names) == 1

    # Static prefix first so local llama-server KV cache stays hot across listen turns.
    out: List[str] = list(LISTEN_SOLO_RULES if solo else LISTEN_MULTI_RULES)
    out.append(EPISTEMIC_BOUNDARY)
    out.append(
        "- PLACE & ROLE: The talk must fit where they are (the Location) and who they are (the role after each "
        "name). A guard on watch talks about the gate, the town, the watch and trouble nearby; a merchant about "
        "stock and customers. Mention only places, people and factions named in this prompt. Never move the scene "
        "elsewhere, never name distant regions, and never invent shipments, marches, deals or plots. Anyone not "
        "listed as a speaker, including whoever the player is looking at, is not the subject unless recent events involve them. Do NOT default to money, prices or debts; vary the subject. Speak TO each other: say 'you', never talk about the person you are addressing in the third person, and use first names only. Overheard NPCs do not know the player is listening: never name or mention the player."
    )

    out += ["", "## Privacy & Perception"]
    stealth_clean = str(stealth_context or "").strip()
    if stealth_clean:
        out.append(stealth_clean)
    else:
        out.append(
            "Speakers believe they have complete privacy and focus exclusively on their own affairs. "
            "Do not address, greet, or notice an unseen listener."
        )

    sheets = [
        _clip_block(sheet, LISTEN_LIMITS["sheet_chars"])
        for sheet in (participant_sheets or ())
        if str(sheet or "").strip()
    ][: LISTEN_LIMITS["participants"]]
    if names or sheets:
        out += ["", "## Participants"]
        if names:
            out.append("Speakers in scene: " + ", ".join(names) + ".")
        out.extend(sheets)

    rel_text = _clip_block(participant_relationships, LISTEN_LIMITS["relationships_chars"])
    if rel_text:
        out += ["", "## Relationships", rel_text]

    env_text = _clip_block(env_context, LISTEN_LIMITS["env_chars"])
    if env_text:
        out += ["", "## Scene & Environment", env_text]

    custom_text = _clip_block(custom_sys_prompt, LISTEN_LIMITS["custom_chars"])
    if custom_text:
        out += ["", "## Scene Direction", custom_text]

    mod_dirs = _mod_directions(
        configs,
        limit_count=LISTEN_LIMITS["mod_directions"],
        limit_chars=LISTEN_LIMITS["mod_direction_chars"],
    )
    if mod_dirs:
        out += ["", "## Mod Guidelines", *mod_dirs]

    # Global action and quest logs are not per-participant witnessed evidence.

    db_refs = [
        _clip(entry, LISTEN_LIMITS["lore_chars"])
        for entry in (db_ref_entries or ())
        if str(entry or "").strip()
    ][: LISTEN_LIMITS["db_refs"]]
    custom_lore = [
        _clip(entry, LISTEN_LIMITS["lore_chars"])
        for entry in (custom_lore_entries or ())
        if str(entry or "").strip()
    ][: LISTEN_LIMITS["custom_lore"]]
    if db_refs or custom_lore:
        out += ["", "## Local Lore"]
        out.extend(f"- {entry}" for entry in db_refs)
        out.extend(f"- {entry}" for entry in custom_lore)

    if is_continue:
        out += [
            "",
            "## Continuation",
            "Continue directly from what was just said: deepen the point, escalate tension, "
            "or pivot naturally to the next consequence. Never repeat or rephrase earlier lines.",
        ]

    return "\n".join(out).strip()


def build_scene_description_prompt(
    *,
    dm_prompt: str = "",
    custom_sys_prompt: str = "",
    env_context: str = "",
    action_log: Mapping[str, Any] | None = None,
    quest_log: Mapping[str, Any] | None = None,
    configs: Mapping[str, Any] | None = None,
) -> str:
    """Lean 2-3 sentence Third Era Vvardenfell narrator prompt for [O] Describe Scene."""
    out: List[str] = list(SCENE_DESCRIPTION_RULES)

    dm_text = _clip_block(dm_prompt, SCENE_DESC_LIMITS["dm_chars"])
    if dm_text:
        out += ["", "## Tone & Voice", dm_text]

    custom_text = _clip_block(custom_sys_prompt, SCENE_DESC_LIMITS["custom_chars"])
    if custom_text:
        out += ["", "## Custom Instructions", custom_text]

    mod_dirs = _mod_directions(
        configs,
        limit_count=SCENE_DESC_LIMITS["mod_directions"],
        limit_chars=SCENE_DESC_LIMITS["mod_direction_chars"],
    )
    if mod_dirs:
        out += ["", "## Mod Guidelines", *mod_dirs]

    env_text = _clip_block(env_context, SCENE_DESC_LIMITS["env_chars"])
    if env_text:
        out += ["", "## Scene & Player Context", env_text]

    recent_actions = _extract_recent_actions(
        action_log,
        limit_count=SCENE_DESC_LIMITS["events"],
        limit_chars=SCENE_DESC_LIMITS["event_chars"],
    )
    deeds = (
        _clip(action_log.get("long_term_summary"), SCENE_DESC_LIMITS["deeds_chars"])
        if isinstance(action_log, Mapping) and str(action_log.get("long_term_summary") or "").strip()
        else ""
    )
    if recent_actions or deeds:
        out += ["", "## Recent Actions"]
        out.extend(f"- {act}" for act in recent_actions)
        if deeds:
            out.append(f"- World chronicle: {deeds}")

    journal_lines = _extract_journal_lines(
        quest_log,
        limit_count=SCENE_DESC_LIMITS["journal"],
        limit_chars=SCENE_DESC_LIMITS["journal_chars"],
    )
    if journal_lines:
        out += ["", "## Quest Context"]
        out.extend(f"- {entry}" for entry in journal_lines)

    return "\n".join(out).strip()


# --------------------------------------------------------------------------- deterministic baseline personality

_ROLE_CLASS_PATTERNS: Tuple[Tuple[str, "re.Pattern[str]"], ...] = (
    ("law", _words(r"guards?|ordinators?|buoyant armigers?|legion\w*|watch(?:man|men)?|constables?|wardens?|soldiers?|census|tax\w*")),
    ("commerce", _words(r"merchants?|traders?|pawnbrokers?|publicans?|innkeepers?|barkeeps?|shopkeepers?|smiths?|armorers?|clothiers?|booksellers?|caravaners?|shipmasters?|gondoliers?|factors?")),
    ("arcane_clergy", _words(r"mages?|sorcerers?|battlemages?|spellswords?|enchanters?|alchemists?|apothecaries|apothecary|healers?|priests?|monks?|pilgrims?|savants?|scholars?|witchhunters?|wise wom[ae]n|shamans?|necromancers?|warlocks?|witches?")),
    ("underworld", _words(r"thie(?:f|ves)|smugglers?|bandits?|rogues?|assassins?|acrobats?|agents?|nightblades?|brigands?|raiders?|outlaws?|poachers?|pirates?")),
    ("martial", _words(r"warriors?|barbarians?|mercenar(?:y|ies)|scouts?|archers?|hunters?|gladiators?|knights?|crusaders?|sharpshooters?|rangers?|drillmasters?|master-at-arms|champions?|ashlanders?")),
    ("civic", _words(r"nobles?|councilors?|clerks?|stewards?|magistrates?|diplomats?|bards?|orators?|retainers?")),
    ("folk", _words(r"farmers?|miners?|fisher(?:man|men|folk)?|laborers?|herders?|bakers?|carpenters?|weavers?|tailors?|servants?|maids?")),
)

_ROLE_FACTION_PATTERNS: Tuple[Tuple[str, "re.Pattern[str]"], ...] = (
    ("law", _words(r"imperial legion|ordinators?|buoyant armigers?|census and excise|hlaalu guard|redoran guard|telvanni guard")),
    ("underworld", _words(r"thieves guild|camonna tong|morag tong|dark brotherhood")),
    ("arcane_clergy", _words(r"mages guild|tribunal temple|temple|imperial cult|house telvanni|telvanni")),
    ("commerce", _words(r"east empire")),
    ("martial", _words(r"fighters guild|house redoran|redoran|ashlanders?|blades")),
    ("civic", _words(r"house hlaalu|hlaalu|house dres|house indoril")),
)

_CREATURE_SUBTYPE_PATTERNS: Tuple[Tuple[str, "re.Pattern[str]"], ...] = (
    ("ghost", _words(r"ghosts?|spectres?|specters?|wraiths?|haunts?|spirits?|phantoms?|shades?|banshees?|ancestors?")),
    ("robot", _words(r"centurions?|fabricants?|steam guardians?|automatons?|constructs?|clockwork|imperfect|golems?|colossus|animunculi|robots?")),
    ("undead", _words(r"skeletons?|skeletal|bonewalkers?|bonelords?|bonewol(?:f|ves)|liches?|zombies?|ghouls?|mumm(?:y|ies)|corprus|draugr|vampires?|revenants?|thralls?|worm lords?|undead")),
    ("daedra", _words(r"scamps?|clannfears?|daedroths?|dremoras?|atronachs?|golden saints?|hungers?|ogrims?|twilights?|xivilai|seducers?|vermai|daedra|ascended sleepers?")),
    ("aquatic", _words(r"mudcrabs?|dreugh\w*|slaughterfish|horkers?|crabs?|sharks?")),
)

_RACE_TEMPERAMENT: Dict[str, Tuple[str, ...]] = {
    "dunmer": ("guarded with outlanders yet steeped in local Vvardenfell custom", "proud of ancestral tradition and blunt when tested"),
    "imperial": ("pragmatic, civic-minded, and attentive to trade law", "measured and practical, with an ear for Empire news"),
    "nord": ("blunt, hearty, and impatient with bureaucratic fuss", "plainspoken, sturdy, and quick to speak their mind"),
    "breton": ("articulate, observant, and mindful of leverage and etiquette", "composed, calculating, and quick to read a room"),
    "redguard": ("self-reliant, disciplined, and forthright in judgment", "steady, proud of personal skill, and direct in speech"),
    "altmer": ("exacting, formal, and particular about proper standards", "fastidious, crisp-spoken, and quick to spot sloppy work"),
    "bosmer": ("quick-eyed, nimble, and alert to every local rumor", "lively, observant, and conversational with familiar faces"),
    "khajiit": ("slyly observant, trade-savvy, and fond of dry third-person wit", "watchful, smooth-tongued, and attuned to hidden bargains"),
    "argonian": ("patient, watchful, and attuned to currents and unspoken motives", "calm, cautious, and hard to rattle"),
    "orc": ("stoic, direct, and respectful of grit and kept promises", "plainspoken, resolute, and proud of solid craft"),
}

_ROLE_PROFILES: Dict[str, Dict[str, Tuple[str, ...]]] = {
    "law": {
        "demeanors": (
            "disciplined and watchful",
            "stern and methodical",
            "alert and by-the-book",
            "gruff yet dutiful",
            "vigilant and steady",
        ),
        "preoccupations": (
            "maintaining patrol discipline along the gates and walkways of {cell}",
            "checking customs manifests and watching for smugglers around {cell}",
            "keeping order in the streets and logging shift reports for the watch captain",
            "inspecting unpaid bounties, contraband rumors, and unruly traffic near {cell}",
            "monitoring patrol posts and watching incoming arrivals for skooma runners",
        ),
        "goals": (
            "Uphold law and order in {cell}, deter smugglers, and maintain spotless patrol discipline.",
            "Keep the peace along the routes of {cell}, enforce customs regulations, and protect residents from trouble.",
            "Stand reliable watch in {cell}, report border threats promptly, and earn standing among superiors.",
        ),
    },
    "commerce": {
        "demeanors": (
            "sharp-eyed and businesslike",
            "welcoming yet shrewd",
            "brisk and ledger-minded",
            "genial and persuasive",
            "practical and calculating",
        ),
        "preoccupations": (
            "balancing trade ledgers and calculating customs tariffs on incoming crates",
            "waiting on overdue guar-pack supply shipments and tightening stock margins",
            "tending to regulars, settling tabs, and keeping dry goods properly tallied",
            "appraising local wares, weighing drakes, and tracking prices between {cell} and Balmora",
            "checking inventory sheets and watching the floor for light-fingered browsers",
        ),
        "goals": (
            "Keep ledgers solvent in {cell}, secure reliable supply shipments, and retain loyal regulars.",
            "Turn a steady profit in {cell} despite heavy tariffs and unpredictable caravan schedules.",
            "Maintain well-stocked wares, fair pricing, and a trusted name among customers in {cell}.",
        ),
    },
    "arcane_clergy": {
        "demeanors": (
            "contemplative and exacting",
            "serene yet incisive",
            "studious and reserved",
            "devout and deliberate",
            "curious and analytical",
        ),
        "preoccupations": (
            "sorting fresh alchemical reagents, testing tinctures, and calibrating glassware",
            "preparing daily Temple rites, tending shrine incense, and counseling local faithful",
            "cross-referencing arcane studies, soul-gem resonances, and spell geometry",
            "compounding blight curatives and restorative draughts for travelers passing {cell}",
            "cataloging esoteric treatises and checking wards against ash-borne maladies",
        ),
        "goals": (
            "Advance arcane studies and alchemical craft in {cell} without reckless disruption.",
            "Uphold sacred rites, tend the afflicted, and preserve disciplined scholarship in {cell}.",
            "Refine alchemical formulas, deepen magical mastery, and safeguard rare texts in {cell}.",
        ),
    },
    "underworld": {
        "demeanors": (
            "guarded and quick-witted",
            "sly and soft-spoken",
            "cynical and sharp-eyed",
            "restless and calculating",
            "unassuming yet streetwise",
        ),
        "preoccupations": (
            "timing guard patrol routes and noting blind spots along the alleys and docks of {cell}",
            "moving quiet contraband bundles before customs inspectors double the watch",
            "checking fence rates, dead-drop rumors, and loose purses around {cell}",
            "keeping a low profile while gauging which watchmen can be bribed or dodged",
            "watching rival crews and mapping clean exits out of {cell}",
        ),
        "goals": (
            "Outsmart patrol schedules in {cell}, move contraband profitably, and stay off the bounty rolls.",
            "Expand quiet fence contacts and local leverage around {cell} without drawing Legion scrutiny.",
            "Pull clean scores with airtight cover and reliable escape routes through {cell}.",
        ),
    },
    "martial": {
        "demeanors": (
            "steely and direct",
            "hardened and pragmatic",
            "proud and battle-ready",
            "vigilant and sparing with words",
            "restless and resolute",
        ),
        "preoccupations": (
            "honing steel edges, checking armor straps, and eyeing guild contract boards",
            "tracking cliff racer flocks, kagouti trails, and road hazards outside {cell}",
            "drilling stance work and sizing up anyone who enters {cell} carrying bare steel",
            "packing road rations and spare gear for the next escort job across the foyadas",
            "weighing clan honor, mercenary pay, and bandit rumors along the trade roads",
        ),
        "goals": (
            "Keep blade and instincts sharp in {cell}, honor sworn contracts, and survive the wilds.",
            "Earn steady coin and martial respect through escorts and beast-clearing bounties near {cell}.",
            "Defend hearth and guild standing around {cell} while preparing for harder roadwork.",
        ),
    },
    "civic": {
        "demeanors": (
            "poised and discerning",
            "dignified and politically alert",
            "courteous yet calculating",
            "composed and status-conscious",
        ),
        "preoccupations": (
            "reviewing Great House correspondence, land charters, and shifting alliances in {cell}",
            "auditing local excise records and navigating Imperial-Dunmer court protocol",
            "cultivating reliable patrons while watching rivals for political missteps in {cell}",
            "maintaining household prestige and staying ahead of Vvardenfell council rumors",
        ),
        "goals": (
            "Strengthen political influence, household standing, and charters in {cell}.",
            "Navigate Great House rivalries and Imperial bureaucracy without losing leverage in {cell}.",
            "Preserve dignity, safeguard estate interests, and command respect across {cell}.",
        ),
    },
    "folk": {
        "demeanors": (
            "down-to-earth and observant",
            "weathered and practical",
            "plainspoken and neighborly",
            "cautious and hardworking",
            "dry-humored and resilient",
        ),
        "preoccupations": (
            "checking saltrice and marshmerrow harvests while watching the sky for ash winds or rain",
            "grumbling about local guild taxes, steep market prices, and long shifts in {cell}",
            "hauling nets, sorting catch and kwama eggs, and keeping work tools in order",
            "tending pack guars, patching yard stone, and trading neighborhood news around {cell}",
            "watching weather shifts, mine quotas, and rising transport fares out of {cell}",
        ),
        "goals": (
            "Keep household stores steady in {cell}, cover local guild taxes, and weather the season in peace.",
            "Make an honest living in {cell}, protect crops and gear, and steer clear of faction quarrels.",
            "See the harvest and daily labor through in {cell} while putting a few drakes aside.",
        ),
    },
}

_CREATURE_PROFILES: Dict[str, Dict[str, Tuple[str, ...]]] = {
    "ghost": {
        "demeanors": ("haughty and ethereal", "solemn and accusing", "restless and ancestral"),
        "preoccupations": (
            "watching over sacred ash-urns and judging the manners of living trespassers in {cell}",
            "drifting along ancestral halls in {cell} while guarding family honor",
            "listening through the veil for intruders disturbing old resting places in {cell}",
        ),
        "goals": (
            "Preserve ancestral dignity in {cell} and rebuke mortals who trespass without reverence.",
            "Keep eternal vigil over {cell} and enforce Dunmer tomb etiquette.",
        ),
    },
    "robot": {
        "demeanors": ("methodical and unyielding", "precise and resonant", "tireless and mechanical"),
        "preoccupations": (
            "patrolling ancient gears, pressure pipes, and sealed corridors in {cell}",
            "executing centuries-old Dwemer security protocols across {cell}",
            "monitoring perimeter tolerances and unauthorized mortal intrusions in {cell}",
        ),
        "goals": (
            "Maintain perimeter security in {cell} and neutralize unauthorized intruders.",
            "Continue ceaseless mechanical patrol across {cell} according to original directives.",
        ),
    },
    "undead": {
        "demeanors": ("hollow and resentful", "restless and ancient", "bitter and tireless"),
        "preoccupations": (
            "guarding crumbling ancestral chambers and listening for living footsteps",
            "pacing old wards in {cell} with cold hatred for intruders",
            "clinging to bone-dry vigil over forgotten tombs in {cell}",
        ),
        "goals": (
            "Defend ancient tomb territory in {cell} and drive out living intruders.",
            "Keep restless vigil over {cell} and strike down trespassers who disturb the dead.",
        ),
    },
    "daedra": {
        "demeanors": ("mocking and predatory", "arrogant and volatile", "cruel and impatient"),
        "preoccupations": (
            "testing the edges of binding wards and hunting fragile mortal prey in {cell}",
            "sizing up mortal trespassers for sport, conflict, or tribute",
            "prowling {cell} with restless disdain for mundane flesh",
        ),
        "goals": (
            "Dominate territory in {cell}, hunt worthy prey, and resist mortal bindings.",
            "Assert Daedric pride across {cell} through terror, spoils, and conflict.",
        ),
    },
    "aquatic": {
        "demeanors": ("territorial and snapping", "stubborn and shoreline-wary", "grumpy and defensive"),
        "preoccupations": (
            "claiming tidal mudflats and defending nesting hollows in {cell}",
            "scavenging shoreline scraps while staying wary of fishermen's spears",
            "patrolling shallow water margins around {cell} for intruders and food",
        ),
        "goals": (
            "Defend coastal territory in {cell}, scavenge rich shallows, and survive predators.",
            "Hold feeding flats in {cell}, guard its shell, and avoid nets and boiling pots.",
        ),
    },
    "wild": {
        "demeanors": ("territorial and sharp-scented", "wary and opportunistic", "fierce and instinct-driven", "restless and alert"),
        "preoccupations": (
            "stalking scent trails for fresh prey across {cell}",
            "defending feeding grounds and nesting territory around {cell}",
            "foraging through scrub and ash while watching for rival predators in {cell}",
            "tracking movement along nearby trails and ridges in {cell}",
        ),
        "goals": (
            "Defend territory in {cell}, hunt or forage for food, and survive the wilds.",
            "Hold hunting grounds around {cell}, track prey by instinct, and drive off rivals.",
        ),
    },
}


def _classify_baseline_role(class_name: str, faction: str) -> str:
    for role, pattern in _ROLE_CLASS_PATTERNS:
        if pattern.search(class_name):
            return role
    if faction:
        for role, pattern in _ROLE_FACTION_PATTERNS:
            if pattern.search(faction):
                return role
    return "folk"


def _classify_creature_subtype(npc_name: str, class_name: str) -> str:
    combined = f"{npc_name} {class_name}"
    for subtype, pattern in _CREATURE_SUBTYPE_PATTERNS:
        if pattern.search(combined):
            return subtype
    return "wild"


def build_baseline_personality(
    npc_name: str,
    *,
    race: str = "Dunmer",
    class_name: str = "citizen",
    faction: str = "",
    cell: str = "Vvardenfell",
    entity_type: str = "NPC",
) -> Tuple[str, str]:
    """Deterministic SHA-256 baseline (personality_summary, long_term_goals) grounded in role, faction, race, and cell."""
    clean_name = str(npc_name or "Resident").strip() or "Resident"
    clean_race = str(race or "Dunmer").strip() or "Dunmer"
    if clean_race.islower():
        clean_race = clean_race.title()
    clean_class = str(class_name or "citizen").strip() or "citizen"
    clean_faction = str(faction or "").strip()
    if clean_faction.lower() in ("none", "null", "n/a", "unknown"):
        clean_faction = ""
    clean_cell = str(cell or "Vvardenfell").strip() or "Vvardenfell"

    seed_key = "\x1f".join((
        clean_name.lower(),
        clean_race.lower(),
        clean_class.lower(),
        clean_faction.lower(),
        clean_cell.lower(),
    ))
    digest = hashlib.sha256(seed_key.encode("utf-8")).digest()
    pick0 = int.from_bytes(digest[0:4], "big")
    pick1 = int.from_bytes(digest[4:8], "big")
    pick2 = int.from_bytes(digest[8:12], "big")
    pick3 = int.from_bytes(digest[12:16], "big")

    if str(entity_type or "NPC").strip().lower() == "creature":
        subtype = _classify_creature_subtype(clean_name, f"{clean_race} {clean_class}")
        profile = _CREATURE_PROFILES[subtype]
        demeanor = profile["demeanors"][pick0 % len(profile["demeanors"])]
        preoccupation = profile["preoccupations"][pick1 % len(profile["preoccupations"])].format(cell=clean_cell)
        goal = profile["goals"][pick2 % len(profile["goals"])].format(cell=clean_cell)
        intro = _a(f"{demeanor} {clean_name}")
        habitat_verb = {
            "ghost": "lingering in",
            "robot": "operating in",
            "undead": "haunting",
            "daedra": "prowling",
        }.get(subtype, "inhabiting")
        suffix = " by raw instinct" if subtype in ("wild", "aquatic") else ""
        summary = f"{intro[:1].upper()}{intro[1:]} {habitat_verb} {clean_cell}{suffix}, currently {preoccupation}."
        return summary, goal

    role = _classify_baseline_role(clean_class, clean_faction)
    profile = _ROLE_PROFILES[role]
    demeanor = profile["demeanors"][pick0 % len(profile["demeanors"])]
    preoccupation = profile["preoccupations"][pick1 % len(profile["preoccupations"])].format(cell=clean_cell)
    goal = profile["goals"][pick2 % len(profile["goals"])].format(cell=clean_cell)

    r_key = race_key(clean_race)
    race_pool = _RACE_TEMPERAMENT.get(r_key or "")
    race_note = race_pool[pick3 % len(race_pool)] if race_pool else ""

    faction_clause = f" of {clean_faction}" if clean_faction else ""
    intro = _a(f"{demeanor} {clean_race} {clean_class}{faction_clause}")
    summary = f"{intro[:1].upper()}{intro[1:]} in {clean_cell}"
    if race_note:
        summary += f"; {race_note}, currently {preoccupation}."
    else:
        summary += f", currently {preoccupation}."

    if clean_faction:
        goal = f"{goal.rstrip('.')} while honoring obligations to {clean_faction}."
    return summary, goal
